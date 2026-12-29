"""Replaceable Excel adapter: one workbook per DIE, join by package ID."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import tempfile
import time

from .storage import Ledger, dumps, sha256
from .ws_policy import format_ws_pair

HEADERS = ['package_id', 'die', 'dx_um', 'dy_um', 'angle_deg', 'package_x_um', 'package_y_um', 'center_x_um', 'center_y_um']
DEFAULT_PROFILE = {'sheet': 'Measurements', 'header_row': 1, 'columns': {name: name for name in HEADERS}}


def numeric(value, name, limit=1e9):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or abs(value) > limit:
        raise ValueError(f'{name} 必须为有限数值，范围 ±{limit:g}；空白不当作0')
    return float(value)


def _read_file(path, profile, scratch, stop, progress):
    from openpyxl import load_workbook
    if path.suffix.lower() != '.xlsx':
        raise ValueError(f'{path.name}: 当前适配器支持 .xlsx，请先将旧 .xls 另存为 .xlsx')
    progress(dict(text=f'Excel校验 · {path.name} · 计算输入摘要', current=0, total=1))
    before = sha256(path, stop)
    book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    db = sqlite3.connect(scratch)
    db.execute('create table rows(package text primary key, die integer, x real, y real, payload text, source text, row_number integer)')
    count = 0
    file_die = None
    try:
        sheet = book[profile['sheet']]
        sheet.reset_dimensions()  # don't trust stale worksheet dimension metadata
        rows = sheet.iter_rows(min_row=profile['header_row'], values_only=True)
        headings = next(rows, ())
        names = [str(x).strip() if x is not None else '' for x in headings]
        mapping = profile['columns']
        required = HEADERS[:7]
        positions = {}
        for key in HEADERS:
            name = mapping.get(key, key)
            if not name and key not in required:
                continue
            if names.count(name) > 1:
                raise ValueError(f'重复列名 {name}')
            if name in names:
                positions[key] = names.index(name)
            elif key in required:
                raise ValueError(f'缺少列 {name}；可修改列映射配置')
        if ('center_x_um' in positions) != ('center_y_um' in positions):
            raise ValueError('旋转中心X/Y必须成对提供')
        for row_number, row in enumerate(rows, profile['header_row'] + 1):
            if stop.is_set():
                raise InterruptedError('已停止Excel导入')
            if not any(v is not None for v in row):
                continue
            values = {key: row[i] if i < len(row) else None for key, i in positions.items()}
            if any(isinstance(v, str) and v.startswith('=') for v in values.values()):
                raise ValueError(f'第{row_number}行包含公式；请粘贴为明确的实测值')
            package = values['package_id']
            if not isinstance(package, str) or not package.strip() or len(package) > 240:
                raise ValueError(f'第{row_number}行 package_id 必须是非空文本（保留前导零）')
            package = package.strip()
            die = numeric(values['die'], 'die', 10000)
            if die < 1 or not die.is_integer():
                raise ValueError('die须为1起的整数')
            die = int(die)
            if file_die is not None and die != file_die:
                raise ValueError('一个Excel只能包含一颗DIE的数据')
            file_die = die
            pose = dict(die=die, dx_um=numeric(values['dx_um'], 'dx_um'), dy_um=numeric(values['dy_um'], 'dy_um'),
                        angle_deg=numeric(values['angle_deg'], 'angle_deg', 360))
            cx, cy = values.get('center_x_um'), values.get('center_y_um')
            if cx is not None or cy is not None:
                pose['rotation_center_um'] = [numeric(cx, 'center_x_um'), numeric(cy, 'center_y_um')]
            try:
                db.execute('insert into rows values(?,?,?,?,?,?,?)', (package, die, numeric(values['package_x_um'], 'package_x_um'),
                    numeric(values['package_y_um'], 'package_y_um'), dumps(pose), str(path), row_number))
            except sqlite3.IntegrityError:
                raise ValueError(f'第{row_number}行重复封装ID {package}') from None
            count += 1
            if count % 500 == 0:
                db.commit()
                progress(dict(text=f'Excel读取 · {path.name} · 已校验{count}行', current=0, total=1))
        db.commit()
        if not count:
            raise ValueError('没有实测数据')
        if before != sha256(path, stop):
            raise ValueError('读取过程中Excel已被修改，请关闭编辑后重新导入')
        return dict(path=str(path), sha256=before, die=file_die, rows=count, scratch=str(scratch))
    except Exception as exc:
        raise ValueError(f'{path.name}: {exc}') from exc
    finally:
        book.close()
        db.close()


def import_summary(board, accepted, skipped, substituted):
    """Measurement status and eligibility are separate, counted per package."""
    groups = board['quadrants'] if board else []
    lines = [f'量测导入统计 · 共 {len(groups)} 个象限' if groups else '量测导入统计 · 未分象限']
    def detail(name, row):
        return (f"{name}  封装 {row['packages']}，正常 {row['normal']}，有问题 {row['issues']}"
                f"（部分测量失败 {row['partial']}，全部测量失败 {row['failed']}，其他异常 {row['invalid']}）"
                f"，入队 {row['accepted']}，其中采用失败行 {row['substituted']}，跳过 {row['skipped']}"
                f"，空位 {row['empty']}，缺记录 {row['missing']}")
    for row in groups:
        lines.append(detail(f"象限 {row['quadrant']}", row))
    if groups:
        lines.append(detail('合计', {k:sum(r[k] for r in groups) for k in groups[0]}))
    else:
        lines.append(f'封装 {accepted+skipped}，正常 {accepted-substituted}，有问题 {skipped+substituted}，'
                     f'入队 {accepted}，其中采用失败行 {substituted}，跳过 {skipped}')
    return '\n'.join(lines)


def import_files(paths, database, die_count, workers, stop, progress=lambda _: None, profile=None, profiles=None,
                 measurement=None, project=None, endpoint=None, geometry=None, ignore_measurement_failure=None,
                 *, skip_failed_measurements=None, backend='DieShiftAnalyze', app_dir=None, supplement=None,
                 theory_coords=None):
    """Build a new journal atomically; errors never create a runnable partial run."""
    profile = profile or DEFAULT_PROFILE
    if ignore_measurement_failure is not None and type(ignore_measurement_failure) is not bool:
        raise ValueError('旧测量失败选项须为布尔值')
    if skip_failed_measurements is None:
        skip_failed_measurements = ignore_measurement_failure is False
    else:
        if type(skip_failed_measurements) is not bool:
            raise ValueError('忽略测量失败须为布尔值')
        if ignore_measurement_failure is not None:
            raise ValueError('请只指定一种测量失败处理选项')
    paths = [Path(p).resolve() for p in paths]
    profiles = {str(Path(path).resolve()): value for path, value in (profiles or {}).items()}
    if set(profiles) - {str(p) for p in paths}:
        raise ValueError('独立列映射包含未选择的Excel')
    if not isinstance(profile, dict):
        raise ValueError('共用列映射须为对象')

    from . import quadrants as _quadrants_mod
    is_partitions_only_early = _quadrants_mod.is_partitions_only_measurement(measurement)
    theory_coords_text = '' if is_partitions_only_early else (str(theory_coords).strip() if theory_coords else '')
    loaded_theory = None
    if theory_coords_text:
        from .theory_coords import load_theory_coords_excel
        loaded_theory = load_theory_coords_excel(theory_coords_text, stop=stop, progress=progress)

    # Detect Supplement Mode (explicit flag or Output ERROR/compensation tables in paths).
    from .supplement import build_supplement_packages, classify_supplement_table
    supp_kinds = [classify_supplement_table(p) for p in paths]
    is_supplement = bool(supplement) or (bool(paths) and any(k is not None for k in supp_kinds))
    if is_supplement:
        if len(set(paths)) != len(paths) or not paths:
            raise ValueError('补充模式文件不得重复或为空')
        if geometry is None and project:
            from .instances import connect
            from .measurements import nominal_geometry
            from .transport import adopt_linked_backend, default_endpoint
            t, info, _ = connect(project, endpoint or default_endpoint(backend), stop, progress,
                                 backend=backend, app_dir=app_dir)
            adopt_linked_backend(t, info)
            geometry = nominal_geometry(info)
        if geometry is not None and die_count and len(geometry.get('centers_um') or ()) != die_count:
            # Allow die_count from Excel to be checked against drawing centers when project has exact count.
            if geometry.get('centers_um'):
                die_count = len(geometry['centers_um'])
        database = Path(database).resolve()
        if database.exists():
            raise ValueError('新任务数据库已存在，请选择新名称或使用继续任务')
        database.parent.mkdir(parents=True, exist_ok=True)
        task_root = next((parent.parent for parent in database.parents if parent.name == 'Tasks'), database.parent)
        cache = task_root / 'Cache' / 'Imports'
        cache.mkdir(parents=True, exist_ok=True)
        built = build_supplement_packages(paths, die_count, geometry=geometry, stop=stop, progress=progress)
        theory_summary = None
        from die_shift_studio.worker_health import SafeTemporaryDirectory
        with SafeTemporaryDirectory(prefix='.rda-import-', dir=cache) as temp:
            stage = Path(temp) / 'run.sqlite'
            ledger = Ledger(stage)
            try:
                with ledger.db:
                    ledger.db.executemany(
                        'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                        [(seq, pkg, cell, dumps(payload)) for seq, pkg, cell, payload in built['packages']],
                    )
                if geometry is not None:
                    ledger.set('nominal_geometry', geometry)
                if built['die_names']:
                    ledger.set('die_names', built['die_names'])
                ledger.set('supplement', built['supplement'])
                ledger.set('sources', sorted(built['sources'], key=lambda x: x['path']))
                ledger.set('profile', profile)
                ledger.set('profiles', profiles)
                ledger.set('die_count', built['die_count'])
                ledger.set('count', len(built['packages']))
                ledger.set('state', 'imported')
                if loaded_theory is not None:
                    from .theory_coords import store_theory_coords_in_ledger
                    board_sz = None
                    bnds = (geometry or {}).get('board_bounds_um')
                    if isinstance(bnds, (list, tuple)) and len(bnds) == 4:
                        board_sz = (float(bnds[2]) - float(bnds[0]), float(bnds[3]) - float(bnds[1]))
                    theory_summary, _ = store_theory_coords_in_ledger(
                        ledger, loaded_theory, board_size_um=board_sz, snap_measured=False,
                    )
                    ledger.event(
                        f'已载入芯片理论位置坐标 Excel：{Path(theory_summary["path"]).name} · '
                        f'理论封装 {theory_summary["count"]} 颗，匹配待补充封装 {theory_summary["matched"]} 颗'
                    )
                comp_tag = '（含方案二补偿基底信息）' if built['supplement']['has_compensation_report'] else ''
                summary = f'补充运行模式导入完成：共 {len(built["packages"])} 个待补充 ERROR/FAIL 封装 · {built["die_count"]} DIE{comp_tag}'
                ledger.event(summary)
                ledger.db.execute('pragma wal_checkpoint(TRUNCATE)')
            finally:
                ledger.close()
            if stop.is_set():
                raise InterruptedError('已停止导入；未发布任务数据库')
            __import__('os').link(stage, database)
        seq = len(built['packages'])
        progress(dict(text=summary, import_summary=True, current=seq, total=seq))
        progress(dict(text=summary, current=seq, total=seq))
        res_supp = dict(
            packages=seq,
            dies=built['die_count'],
            database=str(database),
            supplement=built['supplement'],
            warnings=[],
        )
        if theory_summary is not None:
            res_supp['theory_coords'] = theory_summary
        return res_supp

    for current in [profiles.get(str(path), profile) for path in paths]:
        if not isinstance(current, dict) or type(current.get('header_row')) is not int or current['header_row'] < 1:
            raise ValueError('表头行号须为正整数')
        if not isinstance(current.get('sheet'), str) or not current['sheet'].strip() or not isinstance(current.get('columns'), dict):
            raise ValueError('请填写工作表与列映射')
        if any(not isinstance(value, str) for value in current['columns'].values()):
            raise ValueError('Excel列名须为文本')
    if len(set(paths)) != len(paths) or not 1 <= die_count <= 10000 or (not measurement and len(paths) != die_count):
        raise ValueError('应选择每颗DIE各一个Excel；文件不得重复，数量须与工程一致')
    if type(workers) is not int or not 0 <= workers <= 64:
        raise ValueError('导入并发线程须为0（自动）或1～64')
    if workers == 0:
        from die_shift_studio.resources import resource_profile
        workers = resource_profile()['workers']
    from . import quadrants
    four_quadrants = bool(measurement and measurement.get('format') == quadrants.FORMAT)
    partitions_only = bool(measurement and measurement.get('format') == quadrants.PARTITIONS_ONLY_FORMAT)
    quadrant_mode = four_quadrants or partitions_only
    if measurement:
        from .measurements import POSE_COLUMNS, folders, import_part, infer_die_indices, nominal_geometry, package_rows, table_file
        directory = Path(measurement['root']).resolve()
        if four_quadrants:
            names, primary, sidecars, reference = quadrants.selected_tables(directory, paths, die_count)
            scale = 1000
        elif partitions_only:
            selected_qs, names, primary = quadrants.selected_partition_tables(directory, paths, die_count)
            scale = 1000
        else:
            die_folders = folders(directory)
            order = [folder.name for folder in die_folders]
            if len(order) != die_count:
                raise ValueError('芯片目录数量与工程DIE数量不一致')
            path_dies = {folder: index + 1 for index, folder in enumerate(die_folders)}
            if {p.parent for p in paths} != set(path_dies) or not all(map(table_file, paths)):
                raise ValueError('请为每颗芯片选择其目录下的CSV或XLSX文件')
            scale = numeric(measurement.get('scale_um', 1000), '坐标到μm的比例')
        tolerance = numeric(measurement.get('match_tolerance_um', 2), '封装匹配容差')
        if scale <= 0 or tolerance <= 0:
            raise ValueError('坐标比例与匹配容差须为正数')
        if geometry is None:
            from .instances import connect
            from .transport import adopt_linked_backend, default_endpoint
            if not project:
                raise ValueError('生产导入须指定预演工程')
            t, info, _ = connect(project, endpoint or default_endpoint(backend), stop, progress,
                                 backend=backend, app_dir=app_dir)
            adopt_linked_backend(t, info)
            geometry = nominal_geometry(info)
        if len(geometry['centers_um']) != die_count:
            raise ValueError('芯片目录数量与图纸中的芯片边框数量不一致')
    else:
        geometry = None
    database = Path(database).resolve()
    if database.exists():
        raise ValueError('新任务数据库已存在，请选择新名称或使用继续任务')
    database.parent.mkdir(parents=True, exist_ok=True)
    task_root = next((parent.parent for parent in database.parents if parent.name == 'Tasks'), database.parent)
    cache = task_root / 'Cache' / 'Imports'
    cache.mkdir(parents=True, exist_ok=True)
    from die_shift_studio.worker_health import SafeTemporaryDirectory
    with SafeTemporaryDirectory(prefix='.rda-import-', dir=cache) as temp:
        stage = Path(temp) / 'run.sqlite'
        ledger = Ledger(stage)
        try:
            warning_preview = []
            warning_count = 0
            logger = logging.getLogger('RealDataAnalyse')

            def warn(message):
                nonlocal warning_count
                warning_count += 1
                if len(warning_preview) < 8:
                    warning_preview.append(message)
                    logger.warning('%s', message)
                ledger.db.execute('insert into events(created,level,message) values(?,?,?)',
                                  (time.time(), 'WARNING', message))

            counts = {'substituted':0}
            if four_quadrants:
                sources, order, seq, skipped, board, metadata = quadrants.ingest(
                    ledger.db, paths, names, primary, sidecars, reference, profiles, profile, geometry,
                    tolerance, skip_failed_measurements, workers, stop, progress, warn)
                ledger.set('board_summary', board)
                ledger.set('coordinate_sources', metadata)
            elif partitions_only:
                sources, order, seq, skipped, board, metadata = quadrants.ingest_partitions_only(
                    ledger.db, paths, selected_qs, names, primary, profiles, profile, geometry,
                    tolerance, skip_failed_measurements, workers, stop, progress, warn)
                ledger.set('board_summary', board)
                ledger.set('coordinate_sources', metadata)
                ledger.set('no_layout_output', True)
            else:
                if geometry:
                    ledger.db.execute(f'create table production({POSE_COLUMNS})')
                with ThreadPoolExecutor(max_workers=max(1, min(workers, len(paths), 16)), thread_name_prefix='excel') as pool:
                    futures = []
                    for i, path in enumerate(paths):
                        arguments = (profiles.get(str(path), profile), Path(temp) / f'{i}.sqlite', stop, progress)
                        futures.append(pool.submit(import_part, path, path_dies[path.parent], *arguments, not skip_failed_measurements) if geometry
                                       else pool.submit(_read_file, path, *arguments))
                    sources = []
                    for future in as_completed(futures):
                        info = future.result()
                        with closing(sqlite3.connect(info['scratch'])) as part:
                            try:
                                with ledger.db:
                                    if geometry:
                                        ledger.db.executemany('insert into production values(?,?,?,?,?,?,?,?,?,?,?,?,?)', part.execute('select * from poses'))
                                        path = Path(info['path'])
                                        for line, message in part.execute('select line,message from warnings order by rowid'):
                                            origin = f'{path.parent.name}/{path.name}'
                                            if line is not None:
                                                origin += f' 第{line}行'
                                            warn(f'{origin}：{message}')
                                    else:
                                        ledger.db.executemany('insert into measurements values(?,?,?,?,?,?,?)', part.execute('select * from rows'))
                            except sqlite3.IntegrityError:
                                raise ValueError('多个Excel重复同一DIE/封装记录') from None
                        sources.append({k: v for k, v in info.items() if k != 'scratch'})
                        progress(dict(text=f'Excel汇入 · {len(sources)}/{len(paths)}文件 · {info["path"]} · {info["rows"]}行', current=len(sources), total=len(paths)))
                if geometry:
                    progress(dict(text='匹配封装 · 读取理论中心及全局坐标', current=0, total=1))
                    indices = infer_die_indices(ledger.db, geometry['centers_um'], scale, tolerance, stop)
                    if any(i != j for i, j in indices.items()):
                        cases = ' '.join(f'when {i} then {j}' for i, j in indices.items())
                        ledger.db.execute(f'update production set die=case die {cases} end')
                        for item in sources:
                            item['die'] = indices[item['die']]
                        order = [name for _, name in sorted((indices[i], name) for i, name in enumerate(order, 1))]
                    old_order = measurement.get('die_order')
                    if old_order and old_order != order:
                        warn(f'机台理论中心与旧工程芯片顺序不同。按图纸DIE位置匹配为 {"、".join(order)}')
                    seq, skipped = package_rows(ledger.db, geometry, scale, tolerance, stop, progress, order, warn, counts)
            if geometry:
                skipped_packages = sum(row['skipped'] for row in board['quadrants']) if quadrant_mode else skipped
                if not seq:
                    progress(dict(text=import_summary(board if quadrant_mode else None,0,skipped_packages,0),import_summary=True))
                    raise ValueError(f'没有可运行的完整实测封装（跳过 {skipped_packages} 封装）')
                if not quadrant_mode:
                    ledger.db.execute('drop table production')
                ledger.db.commit()
                ledger.set('measurement', measurement)
                if partitions_only:
                    ledger.set('no_layout_output', True)
                ledger.set('skip_failed_measurements', skip_failed_measurements)
                ledger.set('measured_max_available', True)
                ledger.set('nominal_geometry', geometry)
                ledger.set('die_names', order)
                ledger.set('skipped_packages', skipped)
                ledger.set('import_warning_count', warning_count)
                if skipped_packages:
                    ledger.event(f'已跳过 {skipped_packages} 个无法形成完整实测记录的封装', 'WARNING')
                if warning_count:
                    ledger.event(f'导入记录有 {warning_count} 条警告，完整明细见任务数据库 events 表', 'WARNING')
            else:
                seq = join_legacy(ledger.db, sources, die_count, stop, progress)
            theory_summary = None
            if loaded_theory is not None and not partitions_only:
                from .theory_coords import format_alignment_note, store_theory_coords_in_ledger
                board_sz = None
                bnds = (geometry or {}).get('board_bounds_um')
                if isinstance(bnds, (list, tuple)) and len(bnds) == 4:
                    board_sz = (float(bnds[2]) - float(bnds[0]), float(bnds[3]) - float(bnds[1]))
                theory_summary, _ = store_theory_coords_in_ledger(
                    ledger, loaded_theory, board_size_um=board_sz, snap_measured=False,
                )
                if loaded_theory.get('die_count') and loaded_theory['die_count'] != die_count:
                    warn(
                        f'理论坐标 Excel 记录 die_count={loaded_theory["die_count"]}，与工程 DIE 数量 {die_count} 不同，'
                        '将以封装原点坐标匹配为准'
                    )
                if seq > 0 and theory_summary['matched'] == 0:
                    warn(
                        f'理论坐标 Excel 中 0 个封装位置与实测封装匹配（实测 {seq} 颗均未命中理论位），'
                        '请核对大板坐标系或是否选错了理论坐标文件'
                    )
                elif theory_summary['unmatched_measured'] > 0:
                    warn(
                        f'有 {theory_summary["unmatched_measured"]} 个实测封装未在理论坐标 Excel 中找到对应理论位'
                    )
                align_note = format_alignment_note(theory_summary)
                ledger.event(
                    f'芯片理论位置坐标 Excel：{Path(theory_summary["path"]).name} · '
                    f'理论总数 {theory_summary["count"]}，匹配实测 {theory_summary["matched"]}，'
                    f'无量测待摆原始封装 Cell {theory_summary["unmeasured"]}{align_note}'
                )
            summary = import_summary(board if quadrant_mode else None,seq,skipped if geometry else 0,counts['substituted'])
            if partitions_only:
                summary += '\n提示：未检测到 TransInfo 坐标换算信息，仅按 Partition 分区导入；计算将仅输出良率报表与失效分布，不输出正式 OAS 图纸'
            if theory_summary is not None:
                summary += (
                    f'\n理论坐标统计 · 理论封装 {theory_summary["count"]}，有量测匹配 {theory_summary["matched"]}，'
                    f'无量测（将摆放共享原始封装 Cell）{theory_summary["unmeasured"]}{format_alignment_note(theory_summary)}'
                )
            ledger.event(summary)
            ledger.set('sources', sorted(sources, key=lambda x: (x['die'], x['path'])))
            ledger.set('profile', profile)
            ledger.set('profiles', profiles)
            ledger.set('die_count', die_count)
            ledger.set('count', seq)
            ledger.set('state', 'imported')
            ledger.event(f'导入完成：{die_count} DIE，{seq} 封装；全部有效封装记录完整匹配')
            ledger.db.execute('pragma wal_checkpoint(TRUNCATE)')
        finally:
            ledger.close()
        # Exclusive file creation prevents two imports overwriting one another.
        if stop.is_set():
            raise InterruptedError('已停止导入；未发布任务数据库')
        __import__('os').link(stage, database)
    details = f' · 跳过 {skipped_packages} 封装 · {warning_count} 条警告' if geometry and (skipped_packages or warning_count) else ''
    if theory_summary is not None:
        details += f' · 理论位 {theory_summary["count"]}（无量测原图 {theory_summary["unmeasured"]}）'
    progress(dict(text=summary,import_summary=True,current=seq,total=seq))
    progress(dict(text=f'导入完成 · {len(paths)}文件 · {seq}封装 · {die_count} DIE{details}', current=seq, total=seq))
    result = dict(packages=seq, dies=die_count, database=str(database))
    if theory_summary is not None:
        result['theory_coords'] = theory_summary
        if not geometry and warning_preview:
            result['warnings'] = warning_preview
            result['warning_count'] = warning_count
    if geometry:
        result.update(die_names=order, skipped_packages=skipped, warning_count=warning_count,
                      warnings=warning_preview, repaired_rows=sum(source['repaired_rows'] for source in sources),
                      rejected_rows=sum(source['rejected_rows'] for source in sources))
    if quadrant_mode:
        result['board_summary'] = board
    if partitions_only:
        result['no_layout_output'] = True
    return result


def join_legacy(db, sources, die_count, stop, progress):
    if sorted(v['die'] for v in sources) != list(range(1, die_count + 1)):
        raise ValueError('DIE编号必须完整覆盖1至工程DIE数量，每个文件一颗')
    missing = db.execute('select package,count(*) from measurements group by package having count(*) != ? limit 20', (die_count,)).fetchall()
    if missing:
        raise ValueError(f'封装缺少部分DIE记录，拒绝遗漏：{missing}')
    conflict = db.execute('select package from measurements group by package having max(x)-min(x)>0.000001 or max(y)-min(y)>0.000001 limit 20').fetchall()
    if conflict:
        raise ValueError(f'同封装摆放坐标冲突：{conflict}')
    # Disk ordered join: only one package's DIE rows in memory.
    progress(dict(text='匹配封装 · 检查缺测、重复与摆放坐标', current=0, total=1))
    package_total = db.execute('select count(distinct package) from measurements').fetchone()[0]
    current = None
    poses = []
    seq = 0
    def save():
        nonlocal seq
        if current is None:
            return
        seq += 1
        if seq == 1 or seq % 500 == 0 or seq == package_total:
            progress(dict(text=f'封装匹配 · {seq}/{package_total} · {die_count} DIE/封装', current=seq, total=package_total))
        payload = dict(cell=f'Package_{seq:09d}', position_um=position, dies=poses)
        db.execute('insert into packages(seq,package,cell,payload) values(?,?,?,?)', (seq, current, payload['cell'], dumps(payload)))
    for package, x, y, pose in db.execute('select package,x,y,payload from measurements order by package,die'):
        if stop.is_set():
            raise InterruptedError('已停止封装匹配')
        if package != current:
            save()
            current, position, poses = package, [x, y], []
        poses.append(json.loads(pose))
    save()
    db.commit()
    return seq


def generate_example(folder, count=24, die_count=3, pitch=(12000., 12000.)):
    """Deterministic synthetic measurements; no claim of production data."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    if not 1 <= count <= 1_000_000 or not 1 <= die_count <= 100:
        raise ValueError('示例数量超出限制')
    outputs = []
    for die in range(1, die_count + 1):
        path = folder / f'GD55_SYNTHETIC_DIE{die}.xlsx'
        if path.exists():
            raise FileExistsError(f'示例文件已存在，不覆盖：{path}')
        book = Workbook()
        sheet = book.active
        sheet.title = 'Measurements'
        sheet.append(HEADERS)
        sheet.freeze_panes = 'C2'
        for cell in sheet[1]:
            cell.font = Font(name='Calibri', color='FFFFFF', bold=True)
            cell.fill = PatternFill('solid', fgColor='24476A')
            cell.alignment = Alignment(wrap_text=True)
        sheet.row_dimensions[1].height = 32
        for i in range(count):
            # First package is nominal. Remaining offsets are within ±1 µm/±.01°.
            k = 0 if i == 0 else ((i * (die + 2)) % 11 - 5) / 5
            sheet.append([f'GD55_P{i + 1:06d}', die, k, -k / 2, k / 100, (i % 6) * pitch[0], (i // 6) * pitch[1], None, None])
        for column in 'ABCDEFGHI':
            sheet.column_dimensions[column].width = 22 if column != 'A' else 26
        for row in sheet.iter_rows(min_row=2, min_col=3):
            for cell in row:
                cell.number_format = '0.000000'
        sheet.auto_filter.ref = f'A1:I{count + 1}'
        book.properties.description = 'GD55工作流的合成示例；不是实测或生产验收。坐标μm，角度degree，中心留空沿用工程。'
        book.save(path)
        book.close()
        outputs.append(str(path))
    return outputs


TASK_TABLE_HEADERS = ('封装ID', '坐标', 'Cell', '各DIE偏移（μm / °）', '状态', '计算结果/问题摘要')
ERROR_EXCEL_HEADERS = ('序号', *TASK_TABLE_HEADERS)

ERROR_FILTER_WHERE = (
    "state in ('computed_with_issues','sealing_with_issues','saved_with_issues','committed_with_issues') "
    "or (json_valid(result) and ("
    "coalesce(json_extract(result,'$.drc_count'),0)>0 "
    "or coalesce(json_extract(result,'$.connection_failure_count'),0)>0 "
    "or coalesce(json_extract(result,'$.failed_packages'),0)>0 "
    "or json_extract(result,'$.feasible')=0 "
    "or coalesce(json_extract(result,'$.ws_gate_violation'),0)>0 "
    "or coalesce(json_extract(result,'$.ws_spec1_filled'),0)>0))"
)

FAIL_FILTER_WHERE = (
    "json_valid(result) and coalesce(json_extract(result,'$.ws_spec1_filled'),0)=0 and ("
    "coalesce(json_extract(result,'$.failed_packages'),0)>0 "
    "or coalesce(json_extract(result,'$.connection_failure_count'),0)>0 "
    "or json_extract(result,'$.feasible')=0)"
)

SPEC1_FILTER_WHERE = (
    "json_valid(result) and coalesce(json_extract(result,'$.ws_spec1_filled'),0)>0"
)

_PACKAGE_STATE_LABELS = {
    'pending': '待计算',
    'running': '计算中',
    'computed': '已计算',
    'computed_with_issues': '已计算（含问题）',
    'sealing': '封存中',
    'sealing_with_issues': '封存中（含问题）',
    'saved_with_issues': '已封存（含问题）',
    'saved': '已封存',
    'committed_with_issues': '已输出（含问题）',
    'committed': '已输出',
}

_ILLEGAL_XLSX_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def package_center_offset(meta):
    bounds = (meta.get('nominal_geometry') or {}).get('board_bounds_um') or (meta.get('server_info') or {}).get('board_bounds_um')
    if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
        return (float(bounds[2]) - float(bounds[0])) / 2.0, (float(bounds[3]) - float(bounds[1])) / 2.0
    return 0.0, 0.0


def _format_fixed_num(value, decimals=6):
    """Format finite float with fixed decimal precision (never truncating >=1e6 via %g)."""
    num = round(float(value), decimals)
    if not math.isfinite(num):
        return str(value)
    text = f'{num:.{decimals}f}'.rstrip('0').rstrip('.')
    return '0' if text in ('', '-0') else text


def format_package_coord(payload_data, offset):
    pos = payload_data.get('position_um')
    if not isinstance(pos, (list, tuple)) or len(pos) != 2:
        return ''
    try:
        cx = float(pos[0]) + offset[0]
        cy = float(pos[1]) + offset[1]
    except (TypeError, ValueError):
        return ''
    if not (math.isfinite(cx) and math.isfinite(cy)):
        return ''
    return f'({_format_fixed_num(cx, 3)},{_format_fixed_num(cy, 3)})'


def format_die_pose(pose, names=()):
    die = pose.get('die')
    if isinstance(die, int) and not isinstance(die, bool) and 0 < die <= len(names):
        label = names[die - 1]
    else:
        label = f'DIE{die}'
    def _num(key):
        val = pose.get(key)
        try:
            return _format_fixed_num(val, 6)
        except (TypeError, ValueError):
            return '' if val is None else str(val)
    text = f'{label}: ΔX={_num("dx_um")} μm, ΔY={_num("dy_um")} μm, θ={_num("angle_deg")}°'
    if 'rotation_center_um' in pose:
        text += f', 中心={pose["rotation_center_um"]} μm'
    return text


def layer_result_text(receipt, state, angle_direction='ccw'):
    """Readable status and detail for the measured rigid-layer result table."""
    passed = receipt['feasible']
    published = state in ('committed', 'committed_with_issues')
    retained = receipt.get('retained_failed_geometry') is True
    status = (
        ('已输出（达标）' if passed else ('已输出（未达标候选）' if retained else '已输出 FAIL 标记'))
        if published else
        ('已计算（达标）' if passed else '已计算（未达标）')
    )
    ports, edges = receipt.get('bad_ports', 0), receipt.get('bad_edges', 0)
    summary = '全部达标' if passed else f'孔口未达标 {ports} 处 · 边距未达标 {edges} 处'
    min_actual = receipt.get('min_actual_um')
    min_edge = receipt.get('min_edge_um')
    if passed and not receipt.get('skip_drc') and not receipt.get('use_nominal') and min_actual is not None and min_edge is not None:
        summary += f' · 最小 overlap {float(min_actual):.3f} μm · 最小边距 {float(min_edge):.3f} μm'
    details = [summary]
    if not passed:
        details.append('当前搜索未找到全部达标方案，不代表数学上证明无解。')
        if retained:
            details.append('保留搜索到的最接近候选完整图形，并标注 FAIL / ERROR。')
        else:
            details.append('该历史封装仅输出 FAIL 标记，不输出制造铜皮。' if published else '该历史任务最终只保留 FAIL 标记。')
    if receipt.get('use_nominal'):
        status = '已输出（原图直出，未检查）' if published else '已计算（原图直出，未检查）'
        summary = '原图直出；未校核实际偏移下的 overlap / 边距。'
        details = [summary]
    elif receipt.get('skip_drc') and not receipt.get('failed_packages'):
        status = '已输出（已补偿，未查 DRC）' if published else '已计算（已补偿，未查 DRC）'
        summary = '保留实测姿态和分层补偿，按阈值跳过普通 DRC。'
        details = [summary]
    direction = -1 if angle_direction == 'ccw' else 1
    details.append('\n各层补偿（角度与测量输入方向一致）：')
    poses_map = receipt.get('poses') if isinstance(receipt.get('poses'), dict) else {}
    for name, p in sorted(poses_map.items()):
        if isinstance(p, dict):
            details.append(f'{name}：dx={p.get("dx", 0):g} μm，dy={p.get("dy", 0):g} μm，dθ={direction*p.get("angle", 0):g}°' + ('（禁用补偿）' if p.get('disabled') else ''))
    for r in (receipt.get('issues') or ()):
        if isinstance(r, dict):
            details.append(f'{r.get("port", "")} #{int(r.get("via_index", 0))+1}：实际 overlap {float(r.get("actual", 0)):.3f} μm / min {float(r.get("minimum", 0)):.3f} μm' + ('；未完整包围' if not r.get('inside') else ''))
    for e in (receipt.get('edge_issues') or ()):
        if isinstance(e, dict):
            details.append(f'{e.get("body", "")}：实际边距 {float(e.get("gap", 0)):.3f} μm' + ('；铜皮出框' if not e.get('inside') else ''))
    if receipt.get('ws_spec1_filled'):
        status = '已输出（超规格1·原始图形）' if published else '已计算（超规格1·原始图形）'
        mw = receipt.get('min_width_um')
        ms = receipt.get('min_spacing_um')
        lim = receipt.get('ws_spec1_limits') or (0.0, 0.0)
        ws_txt = format_ws_pair(mw, ms)
        summary = f'超规格1（实际 W/S:{ws_txt} μm，规格1:{float(lim[0]):.2f}/{float(lim[1]):.2f} μm）· 已填充共享原始图形 Cell'
        details = [summary, *details]
    elif receipt.get('ws_gate_violation'):
        mw = receipt.get('min_width_um')
        ms = receipt.get('min_spacing_um')
        lim = receipt.get('ws_gate_limits') or (0.0, 0.0)
        ws_txt = format_ws_pair(mw, ms)
        note = f'线宽/线距超卡控阈值（实际 W/S:{ws_txt} μm，阈值:{float(lim[0]):.2f}/{float(lim[1]):.2f} μm）'
        summary = f'{summary} · {note}'
        details.insert(0, note)
    return status, summary, '\n'.join(details)


def format_task_table_row(row, meta, center_offset, *, full_dies=False):
    """Format one ``packages`` row identically for both GUI task table and ERROR Excel export."""
    seq, package, cell, state, result, payload = row
    raw_state = state
    detail = None
    layer_pass = None
    try:
        payload_data = json.loads(payload) if payload else {}
        if not isinstance(payload_data, dict):
            payload_data = {}
    except (ValueError, TypeError):
        payload_data = {}
    coord = format_package_coord(payload_data, center_offset)
    names = tuple(meta.get('die_names') or ())
    raw_poses = payload_data.get('dies')
    poses = raw_poses if isinstance(raw_poses, list) else []
    lines = [format_die_pose(pose, names) for pose in poses if isinstance(pose, dict) and 'die' in pose]
    if full_dies:
        dies_text = '; '.join(lines)
    else:
        dies_text = '; '.join(lines[:20]) + (f' … 共{len(lines)}颗DIE，双击展开' if len(lines) > 20 else '')
    state_text = _PACKAGE_STATE_LABELS.get(state, state)
    summary = result
    try:
        receipt = json.loads(result) if isinstance(result, str) and result else None
        if isinstance(receipt, dict) and 'feasible' in receipt and 'bad_ports' in receipt:
            layer_cfg = meta.get('layer_compensation')
            layer_settings = layer_cfg.get('settings') if isinstance(layer_cfg, dict) and isinstance(layer_cfg.get('settings'), dict) else {}
            angle_direction = layer_settings.get('input_angle_direction', 'ccw')
            state_text, summary, detail = layer_result_text(receipt, raw_state, angle_direction)
            layer_pass = False if (receipt.get('ws_spec1_filled') or receipt.get('ws_gate_violation')) else (
                None if receipt.get('skip_drc') or receipt.get('use_nominal') else receipt['feasible']
            )
        elif isinstance(receipt, dict) and receipt.get('ws_spec1_filled'):
            mw = receipt.get('min_width_um')
            ms = receipt.get('min_spacing_um')
            lim = receipt.get('ws_spec1_limits') or (0.0, 0.0)
            ws_txt = format_ws_pair(mw, ms)
            state_text = (
                '已输出（超规格1·原始图形）' if raw_state in ('committed', 'committed_with_issues')
                else ('已封存（超规格1·原始图形）' if raw_state in ('saved', 'saved_with_issues') else '已计算（超规格1·原始图形）')
            )
            summary = f'超规格1（实际 W/S:{ws_txt} μm，规格1:{float(lim[0]):.2f}/{float(lim[1]):.2f} μm）· 已抛弃重构结果并填充共享原始图形 Cell'
        elif isinstance(receipt, dict) and receipt.get('skip_drc') and receipt.get('output_mode') == 'per_layer_cells':
            summary = '已按实测姿态补偿，跳过普通 DRC'
        elif isinstance(receipt, dict) and receipt.get('use_nominal'):
            summary = '原图直出 · 共享名义封装Cell'
        elif isinstance(receipt, dict) and ('drc_count' in receipt or receipt.get('connection_failure_count') or receipt.get('ws_gate_violation')):
            serious = receipt.get('error2_rectangles', 0)
            ordinary = receipt.get('error_rectangles', 0) - serious
            drc = '普通DRC已跳过' if receipt.get('skip_drc') else f'DRC {receipt.get("drc_count", 0)}项'
            summary = (
                f'{drc} · 连接失败 {receipt.get("connection_failure_count", 0)}项 · '
                f'ERROR矩形 {ordinary}个 · ERROR2矩形 {serious}个 · FAIL封装 {receipt.get("failed_packages", 0)}个'
                + ('。问题位置已移除，正常部分已保留。' if receipt.get('partial_output') else '')
            )
            if receipt.get('ws_gate_violation'):
                mw = receipt.get('min_width_um')
                ms = receipt.get('min_spacing_um')
                lim = receipt.get('ws_gate_limits') or (0.0, 0.0)
                ws_txt = format_ws_pair(mw, ms)
                summary += f' · 线宽/线距超卡控阈值（实际 W/S:{ws_txt} μm，阈值:{float(lim[0]):.2f}/{float(lim[1]):.2f} μm）'
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    return seq, package, coord, cell, dies_text, state_text, summary, detail, lines, layer_pass


def error_excel_path(output_path):
    """Return the companion ERROR-table Excel path placed in Output/ next to the final OAS."""
    out = Path(output_path)
    return out.with_name(f'{out.stem}_ERROR.xlsx')


def _clean_excel_text(value, max_len=32000):
    if value is None:
        return ''
    text = _ILLEGAL_XLSX_RE.sub('', str(value))
    if len(text) > max_len:
        return text[:max_len] + '…'
    return text


def _text_cell(sheet, WriteOnlyCell, value):
    cell = WriteOnlyCell(sheet, value=_clean_excel_text(value))
    cell.data_type = 's'
    return cell


def _seq_cell(sheet, WriteOnlyCell, value):
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(value) if value.is_integer() else value
    return _text_cell(sheet, WriteOnlyCell, value)


def export_error_excel(source, output_path, *, log=None):
    """Export all rows matching the GUI '筛选ERROR' filter to ``Output/<stem>_ERROR.xlsx``.

    Works across all backends (DieShiftAnalyze, DieWarpStudio, LayerCompensation, RigidRunner).
    Uses streaming ``Workbook(write_only=True)`` to stay low-memory on large panels.
    When zero rows match, writes a valid empty Excel workbook (headers only, 0 data rows).
    Returns ``(written_path, row_count)``.
    """
    import os
    import uuid
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from .storage import atomic_replace

    target = error_excel_path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    own_db = not hasattr(source, 'db')
    if own_db:
        db = sqlite3.connect(Path(source).resolve().as_uri() + '?mode=ro', uri=True, timeout=5.0)
    else:
        db = source.db

    try:
        meta = {
            k: json.loads(v)
            for k, v in db.execute(
                "select key,value from meta where key in "
                "('die_names','layer_compensation','nominal_geometry','server_info')"
            )
        }
        center_offset = package_center_offset(meta)
        total_rows = int(db.execute(f'select count(*) from packages where {ERROR_FILTER_WHERE}').fetchone()[0])

        book = Workbook(write_only=True)
        sheet = book.create_sheet(title='ERROR')
        sheet.freeze_panes = 'A2'
        for col, width in zip('ABCDEFG', (10, 22, 20, 22, 52, 20, 56)):
            sheet.column_dimensions[col].width = width
        if total_rows > 0:
            sheet.auto_filter.ref = f'A1:G{total_rows + 1}'

        header_font = Font(name='Calibri', color='FFFFFF', bold=True)
        header_fill = PatternFill('solid', fgColor='24476A')
        header_align = Alignment(vertical='center', wrap_text=True)
        header_cells = []
        for title in ERROR_EXCEL_HEADERS:
            cell_obj = WriteOnlyCell(sheet, value=title)
            cell_obj.data_type = 's'
            cell_obj.font = header_font
            cell_obj.fill = header_fill
            cell_obj.alignment = header_align
            header_cells.append(cell_obj)
        sheet.append(header_cells)

        row_count = 0
        cursor = db.execute(
            "select seq,package,cell,state,coalesce(result,task,''),payload from packages "
            f"where {ERROR_FILTER_WHERE} order by seq"
        )
        with closing(cursor):
            for raw in cursor:
                seq, package, coord, cell_name, dies_text, state_text, summary, _, _, _ = format_task_table_row(
                    raw, meta, center_offset, full_dies=True,
                )
                sheet.append([
                    _seq_cell(sheet, WriteOnlyCell, seq),
                    _text_cell(sheet, WriteOnlyCell, package),
                    _text_cell(sheet, WriteOnlyCell, coord),
                    _text_cell(sheet, WriteOnlyCell, cell_name),
                    _text_cell(sheet, WriteOnlyCell, dies_text),
                    _text_cell(sheet, WriteOnlyCell, state_text),
                    _text_cell(sheet, WriteOnlyCell, summary),
                ])
                row_count += 1

        tmp_path = target.parent / f'.error-{uuid.uuid4().hex}.xlsx'
        final_target = target
        try:
            book.save(tmp_path)
            book.close()
            if final_target.is_symlink() or (final_target.exists() and not final_target.is_file()):
                fallback = target.with_name(f'{Path(output_path).stem}_ERROR_{time.strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:6]}.xlsx')
                if log:
                    log(f'目标 ERROR Excel 路径被异常占用，已改存为：{fallback.name}', 'WARNING')
                final_target = fallback
            try:
                atomic_replace(tmp_path, final_target, None, replace_fn=os.replace, attempts=6)
            except OSError as exc:
                fallback = target.with_name(f'{Path(output_path).stem}_ERROR_{time.strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:6]}.xlsx')
                atomic_replace(tmp_path, fallback, None, replace_fn=os.replace, attempts=4)
                if log:
                    log(f'{target.name} 正被占用，ERROR 筛选表已改存为 {fallback.name}（{exc}）', 'WARNING')
                final_target = fallback
        finally:
            try:
                book.close()
            except Exception:
                pass
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return final_target, row_count
    finally:
        if own_db:
            db.close()
