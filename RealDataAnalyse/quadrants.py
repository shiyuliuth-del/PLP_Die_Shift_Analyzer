"""Import the machine's four-quadrant panel coordinates and retain the board audit."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
from itertools import permutations
from math import cos, dist, radians, sin
from pathlib import Path
import re
import statistics

from .measurements import HEADINGS, infer_die_indices_from_grid, scalar, table_file, table_rows
from .storage import dumps, sha256

FORMAT = 'four_quadrants'
PARTITIONS_ONLY_FORMAT = 'partitions_only'
SECTIONS = ('TransInfoType', 'DividerToFour', 'RefZeroActualPosFlag', 'RefAngle',
            'MoveMark', 'PartitionType', 'Mark', 'Rotate', 'ChipPos', 'TransInfo')
TABLE = 'AllDieoffsetInfo.csv'
REGIONS = (1, 2, 3, 4)
_PARTITION_DIR_RE = re.compile(r'^partition\s*(\d+)$', re.IGNORECASE)
_EXCLUDED_SCAN_DIRS = frozenset({'cache', 'tasks', 'output', 'logs', 'template'})
_EXCLUDED_CHIP_DIRS = frozenset({'collectimage', 'cache', 'logs', 'output', 'tasks', 'template'})


def is_partitions_only_measurement(measurement) -> bool:
    return bool(
        isinstance(measurement, dict)
        and (
            measurement.get('format') == PARTITIONS_ONLY_FORMAT
            or measurement.get('no_layout_output') is True
        )
    )


def is_quadrant_measurement(measurement) -> bool:
    return bool(
        isinstance(measurement, dict)
        and measurement.get('format') in (FORMAT, PARTITIONS_ONLY_FORMAT)
    )


def _find_file_ci(folder: Path, filename: str) -> Path | None:
    exact = folder / filename
    if exact.is_file():
        return exact
    target = filename.casefold()
    try:
        for child in sorted(folder.iterdir()):
            if child.is_file() and child.name.casefold() == target:
                return child
    except OSError:
        return None
    return None


def _has_file_ci(folder: Path, filename: str) -> bool:
    return _find_file_ci(folder, filename) is not None


class _PartitionNotMatched(ValueError):
    """Candidate directory does not have a TransInfo-less multi-Partition layout."""


def _candidate_panel_dirs(project, workspace, *, deep_excel_unwrap: bool = False):
    locations = {project, workspace, workspace / 'Excel', project / 'Excel'}
    candidates = set()
    for folder in locations:
        if not folder.is_dir() or folder.is_symlink():
            continue
        candidates.add(folder)
        for child in folder.iterdir():
            if child.is_dir() and not child.is_symlink() and child.name.casefold() not in _EXCLUDED_SCAN_DIRS:
                candidates.add(child)
    if deep_excel_unwrap:
        for excel_dir in (workspace / 'Excel', project / 'Excel'):
            if not excel_dir.is_dir() or excel_dir.is_symlink():
                continue
            direct = [
                p for p in excel_dir.iterdir()
                if p.is_dir() and not p.is_symlink()
                and p.name.casefold() not in _EXCLUDED_SCAN_DIRS
                and not _PARTITION_DIR_RE.fullmatch(p.name.strip())
            ]
            if len(direct) == 1:
                for sub in direct[0].iterdir():
                    if sub.is_dir() and not sub.is_symlink() and sub.name.casefold() not in _EXCLUDED_SCAN_DIRS:
                        candidates.add(sub)
    deduped = []
    seen = set()
    for path in sorted(candidates):
        if not path.is_dir() or path.is_symlink():
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved not in seen:
            seen.add(resolved)
            deduped.append(path)
    return deduped


def discover(project, workspace):
    """Find exactly one panel, in the project or its enclosing export folder."""
    found = []
    for path in _candidate_panel_dirs(project, workspace):
        has_trans_info = _has_file_ci(path, 'TransInfo.txt')
        has_trans_rec = _has_file_ci(path, 'TransRecord.csv')
        if not has_trans_info and not has_trans_rec:
            continue
        if not has_trans_info:
            # Allow missing TransInfo.txt to fall through to partitions-only mode when
            # multiple Partition* folders exist instead of aborting project load.
            try:
                partition_only_inputs(path, project_root=project)
                continue
            except _PartitionNotMatched:
                pass
        configuration, _ = inputs(path)
        if any(not item.resolve().is_relative_to(project) for item in configuration):
            raise ValueError(f'四象限输入须位于所选项目中：{path}')
        found.append(path)
    if len(found) > 1:
        raise ValueError('同一项目检测到多组四象限数据，请只保留本次计算的一组')
    return found[0] if found else None


def partition_only_inputs(root, *, project_root=None):
    """Discover multiple Partition* folders containing chip measurement tables without TransInfo.txt."""
    from .mark_info import is_mark_sidecar_file
    from .theory_coords import is_theory_coords_excel

    root = Path(root)
    if not root.is_dir():
        raise _PartitionNotMatched(f'分区目录不存在：{root}')
    if _has_file_ci(root, 'TransInfo.txt'):
        raise _PartitionNotMatched(f'{root} 包含 TransInfo.txt，应走标准四象限流程')
    root_resolved = root.resolve()
    proj_resolved = Path(project_root).resolve() if project_root is not None else None
    part_dirs = {}
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        m = _PARTITION_DIR_RE.fullmatch(child.name.strip())
        if not m:
            continue
        if child.is_symlink():
            if not child.resolve().is_relative_to(proj_resolved or root_resolved):
                raise ValueError(f'分区输入须位于所选项目中：{child}')
            continue
        q = int(m.group(1))
        if q in part_dirs:
            raise ValueError(f'{root} 存在重复的分区目录：Partition{q}')
        part_dirs[q] = child
    if len(part_dirs) < 2:
        raise _PartitionNotMatched(f'{root} 缺少多个 Partition 分区目录')
    tables = {}
    for q, part_dir in sorted(part_dirs.items()):
        for chip_dir in sorted(part_dir.iterdir()):
            if not chip_dir.is_dir():
                continue
            cname = chip_dir.name
            if cname.startswith('.') or cname.casefold() in _EXCLUDED_CHIP_DIRS:
                continue
            if chip_dir.is_symlink():
                if not chip_dir.resolve().is_relative_to(proj_resolved or root_resolved):
                    raise ValueError(f'分区输入须位于所选项目中：{chip_dir}')
                continue
            exact_csv = [
                p for p in sorted(chip_dir.iterdir())
                if p.is_file() and p.name.casefold() == TABLE.casefold()
            ]
            picked = exact_csv
            if not picked:
                picked = [
                    p for p in sorted(chip_dir.iterdir())
                    if table_file(p)
                    and not is_theory_coords_excel(p)
                    and not is_mark_sidecar_file(p)
                    and 'tolerance' not in p.stem.casefold()
                ]
            if not picked:
                continue
            for p in picked:
                rp = p.resolve()
                if not rp.is_relative_to(root_resolved):
                    raise ValueError(f'测量表须位于当前分区目录内：{p}')
                if proj_resolved is not None and not rp.is_relative_to(proj_resolved):
                    raise ValueError(f'分区输入须位于所选项目中：{p}')
            tables[(q, cname)] = picked
    active_parts = sorted({q for q, _ in tables})
    positive_parts = [q for q in active_parts if q >= 1]
    if len(active_parts) < 2 or not positive_parts:
        raise _PartitionNotMatched(f'{root} 未检测到多个包含有效测量表的 Partition 分区目录')
    return positive_parts, tables


def discover_partitions_only(project, workspace):
    """Find exactly one TransInfo-less multi-Partition panel directory inside the project."""
    proj_resolved = Path(project).resolve()
    found = []
    for path in _candidate_panel_dirs(project, workspace, deep_excel_unwrap=True):
        if _has_file_ci(path, 'TransInfo.txt'):
            continue
        try:
            partition_only_inputs(path, project_root=proj_resolved)
        except _PartitionNotMatched:
            continue
        if not path.resolve().is_relative_to(proj_resolved):
            raise ValueError(f'分区输入须位于所选项目中：{path}')
        found.append(path)
    if len(found) > 1:
        raise ValueError('同一项目检测到多组缺少 TransInfo 的 Partition 分区数据，请只保留本次计算的一组')
    return found[0] if found else None


def selected_partition_tables(root, paths, die_count):
    """Validate selected measurement tables for TransInfo-less multi-Partition import."""
    _, tables = partition_only_inputs(root)
    by_path = {}
    for (q, chip), plist in tables.items():
        if q < 1:
            continue
        for p in plist:
            by_path[p.resolve()] = (q, chip)
    if not paths:
        raise ValueError('请至少选择一个 Partition 分区下的测量表')
    primary = {}
    for raw_path in paths:
        rp = Path(raw_path).resolve()
        key = by_path.get(rp)
        if key is None:
            raise ValueError(f'所选测量表不属于当前 Partition 分区目录：{raw_path}')
        primary.setdefault(key, []).append(rp)
    selected_qs = sorted({q for q, _ in primary})
    names = sorted({chip for _, chip in primary})
    if len(names) != die_count:
        raise ValueError('无 TransInfo 分区导入的芯片目录数量须与工程 DIE 数量一致')
    missing = [(q, chip) for q in selected_qs for chip in names if (q, chip) not in primary]
    if missing:
        q, chip = missing[0]
        raise ValueError(f'缺少 Partition{q}/{chip} 测量表')
    for key in primary:
        primary[key] = sorted(primary[key])
    return selected_qs, names, primary


def inputs(root):
    """Return coordinate sidecars and exact CSVs keyed by partition and device chip."""
    root = Path(root)
    trans_info = _find_file_ci(root, 'TransInfo.txt')
    if trans_info is None:
        raise ValueError(f'{root} 缺少 TransInfo.txt')
    trans_record = _find_file_ci(root, 'TransRecord.csv')
    if trans_record is None:
        if not (root / 'Partition0').is_dir():
            raise ValueError(f'{root} 缺少 TransRecord.csv 且无 Partition0 理论坐标可配准')
        sidecars = [trans_info]
    else:
        sidecars = [trans_record, trans_info]
    tables = {}
    for q in (0, *REGIONS):
        part = root / f'Partition{q}'
        if q and not part.is_dir():
            raise ValueError(f'缺少测量目录：{part}')
        if part.is_dir():
            for path in sorted(part.glob(f'*/{TABLE}')):
                if path.is_file():
                    if not path.resolve().is_relative_to(root.resolve()):
                        raise ValueError(f'测量表须位于当前四象限目录内：{path}')
                    tables[q, path.parent.name] = path
        if q and not any(partition == q for partition, _ in tables):
            raise ValueError(f'{part} 中没有 {TABLE}')
    return sidecars, tables


def selected_tables(root, paths, die_count):
    sidecars, tables = inputs(root)
    primary = {key: path.resolve() for key, path in tables.items() if key[0]}
    names = sorted({chip for _, chip in primary})
    if len(names) != die_count or set(paths) != set(primary.values()):
        raise ValueError('四象限导入须选中 Partition1～4 的全部原始测量表，且芯片数量须与工程一致')
    missing = [(q, chip) for q in REGIONS for chip in names if (q, chip) not in primary]
    if missing:
        q, chip = missing[0]
        raise ValueError(f'缺少 Partition{q}/{chip}/{TABLE}')
    reference = {chip: path.resolve() for (q, chip), path in tables.items() if q == 0}
    return names, primary, [*sidecars, *reference.values()], reference


def text_file(path):
    data = path.read_bytes()
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return data.decode('gb18030')


def read_trans_record(path):
    origin = None
    angles = {}
    for line, row in enumerate(csv.reader(text_file(path).splitlines()), 1):
        if not row:
            continue
        label = row[0].strip()
        try:
            if label == '偏移':
                point = tuple(scalar(value, label) for value in row[1:3])
                if len(point) != 2 or (origin is not None and origin != point):
                    raise ValueError('公共偏移缺失或冲突')
                origin = point
            match = re.fullmatch(r'区域\s*([1-4])\s*旋转角度', label)
            if match:
                q = int(match[1])
                angle = scalar(row[1], label)
                if abs(angle) > 360 or (q in angles and angles[q] != angle):
                    raise ValueError('分区旋转角冲突或超出 ±360°')
                angles[q] = angle
        except (IndexError, ValueError) as exc:
            raise ValueError(f'{path.name} 第{line}行：{exc}') from exc
    if origin is None or set(angles) != set(REGIONS):
        raise ValueError(f'{path.name} 缺少公共偏移或分区旋转角')
    return origin, angles


def read_trans_info(path, stop, warn):
    size = None
    q = 0
    section = None
    chips = {}
    sites = {}
    for line, text in enumerate(text_file(path).splitlines(), 1):
        if stop.is_set():
            raise InterruptedError('已停止读取四象限坐标参数')
        text = text.strip()
        if not text:
            continue
        if text in SECTIONS:
            section = text
            continue
        try:
            if section == 'DividerToFour':
                size = tuple(map(int, text.split(',')[2:4]))
                if len(size) != 2 or min(size) <= 0:
                    raise ValueError('分区行列数无效')
                section = None
            elif section == 'PartitionType':
                q = int(text)
                section = None
            elif section == 'ChipPos' and q in REGIONS:
                chip, x, y = (part.strip() for part in text.split(','))
                key = q, chip
                point = int(x) / 10000, int(y) / 10000
                if key in chips and chips[key] != point:
                    raise ValueError(f'芯片 {chip} 的 ChipPos 重复且冲突')
                chips[key] = point
            elif section == 'TransInfo' and q in REGIONS:
                if size is None:
                    raise ValueError('网格记录前缺少分区尺寸')
                main, _, details = text.partition(';')
                try:
                    r, c = parse_index(main.split(','), size)
                    key = q, r, c
                    listed = tuple(dict.fromkeys(part.split(',', 1)[0].strip()
                                                for part in details.split('|') if part.strip()))
                    if key in sites and sites[key] != listed:
                        raise ValueError(f'封装 {q}:{r}:{c} 的 TXT 芯片清单冲突')
                    sites[key] = listed
                except ValueError as exc:
                    warn(f'{path.name} 第{line}行：{exc}')
        except ValueError as exc:
            raise ValueError(f'{path.name} 第{line}行：{exc}') from exc
    if size is None:
        raise ValueError(f'{path.name} 缺少 DividerToFour')
    return size, chips, sites


def parse_index(values, size):
    row, col = map(int, values[:2])
    if not (0 <= row < size[0] and 0 <= col < size[1]):
        raise ValueError(f'区内行列越界：({row},{col})')
    return row, col


def point_to_board(point, origin, chip_offset, rotation):
    x, y = point
    ox, oy = origin
    cx, cy = chip_offset
    co, si = rotation[:2]
    hx, hy = x - ox - cx, -y - oy - cy
    x = co * hx - si * hy + ox
    y = si * hx + co * hy + oy
    if len(rotation) == 4:
        x += rotation[2]
        y -= rotation[3]
    return (x, -y), (x + cx, -(y + cy))


def offset_to_board_um(delta, rotation):
    x, y = delta
    co, si = rotation[:2]
    return (1000 * (co * x + si * y), 1000 * (-si * x + co * y))


def read_csv(path, profile, size, stop, *, reference=False):
    """Index rows by the machine grid, preserving line numbers and raw fields."""
    digest = sha256(path, stop)
    observations = {}
    diagnostics = []
    conflict = set()
    with table_rows(path, profile) as rows:
        headings = [str(value).strip() for value in (next(rows, ()) or ())]
        labels = HEADINGS if not reference else HEADINGS[:5]
        columns = []
        for label in labels:
            name = profile['columns'].get(label) or label
            if headings.count(name) != 1:
                raise ValueError(f'{path} 缺少唯一的列：{name}')
            columns.append(headings.index(name))
        for line, row in enumerate(rows, profile['header_row'] + 1):
            if stop.is_set():
                raise InterruptedError('已停止读取四象限测量表')
            if row == []:
                continue
            raw = [row[i] if row is not None and i < len(row) else '' for i in columns]
            try:
                key = parse_index(raw, size)
                if reference:
                    xy = tuple(scalar(value, label) for value, label in zip(raw[3:5], HEADINGS[3:5]))
                    observations.setdefault(key, []).append(xy)
                    continue
                if key in observations:
                    previous = observations[key][1]
                    if raw != previous:
                        conflict.add(key)
                        raise ValueError(f'封装 {key} 与第{observations[key][0]}行重复且冲突')
                    continue
                observations[key] = line, raw
            except ValueError as exc:
                diagnostics.append(f'{path.parent.parent.name}/{path.parent.name}/{path.name} 第{line}行：{exc}')
    if sha256(path, stop) != digest:
        raise ValueError(f'测量表在导入期间发生修改：{path}')
    return observations, conflict, diagnostics, digest


def apply_measurement(raw, origin, chip_offset, rotation, listed, skip_failed):
    def number(i):
        return scalar(raw[i], HEADINGS[i])

    center, nominal = point_to_board((number(3), number(4)), origin, chip_offset, rotation)
    result = dict(pkg_center_mm=center, nominal_xy_mm=nominal, actual_xy_mm=None,
                  dx_um=None, dy_um=None, angle_deg=None, source_success=None)
    if raw[2].strip() not in {'0', '1'}:
        return result, None, '成功标志须为0或1'
    success = raw[2].strip() == '1'
    result['source_success'] = success
    if success and not listed:
        return result, None, 'CSV测量成功，但 TXT 未列出该芯片'
    if not listed:
        return result, None, None
    try:
        if not success and skip_failed:
            return result, None, None
        dx, dy = offset_to_board_um((number(7), number(8)), rotation)
        angle = number(9)
        if abs(angle) > 360 or max(abs(dx), abs(dy)) > 1e9:
            raise ValueError('实测平移或旋转超出允许范围')
        if success:
            actual = point_to_board((number(5), number(6)), origin, chip_offset, rotation)[1]
            result.update(actual_xy_mm=actual, dx_um=dx, dy_um=dy, angle_deg=angle)
        pose = dict(dx_um=dx, dy_um=dy, angle_deg=angle)
        if not success:
            result['substitute_pose'] = pose
        return result, pose, None
    except ValueError as exc:
        return result, None, str(exc)


def reference_frames(grids, references, offsets, conflicts, tolerance, stop):
    """Fit one rigid transform per quadrant, using theoretical XY only.

    Partition0 can repeat the same row/column four times. Use unique closest
    matches, never file order or measured displacements. Fit in board XY after
    removing each chip offset. point_to_board uses the opposite Y convention.
    """
    import numpy as np
    frames = {}
    limit = max(.00025, min(float(tolerance) / 1000, .002))
    for q in REGIONS:
        pairs = []
        for (region, chip), grid in grids.items():
            if region != q:
                continue
            cx, cy = offsets[q, chip]
            for key, (_, raw) in grid.items():
                if stop.is_set():
                    raise InterruptedError('已停止分区配准')
                candidates = references.get(chip, {}).get(key)
                if not candidates or key in conflicts[q, chip]:
                    continue
                try:
                    x, y = (scalar(raw[i], HEADINGS[i]) for i in (3, 4))
                except ValueError:
                    continue
                ranked = sorted((dist((x, y), xy), xy) for xy in set(candidates))
                if len(ranked)>1 and ranked[1][0] - ranked[0][0] <= limit:
                    continue
                a, b = ranked[0][1]
                pairs.append((x-cx, y+cy, a-cx, b+cy))
        if len(pairs) < 3:
            raise ValueError(f'Partition{q} 缺少可唯一配对的 Partition0 理论坐标')
        xy = np.asarray(pairs)
        u, v = xy[:, :2], xy[:, 2:]
        def fit(a,b):
            m,n = a.mean(axis=0),b.mean(axis=0)
            a,b = a-m,b-n
            dot = np.sum(a*b)
            cross = np.sum(a[:,0]*b[:,1]-a[:,1]*b[:,0])
            length = np.hypot(dot,cross)
            if length < 1.e-8:
                raise ValueError(f'Partition{q} 配准点退化')
            co,si = dot/length,cross/length
            matrix = np.array([[co,si],[-si,co]])
            return matrix,n-m@matrix
        # Remove isolated bad references without accepting a different panel.
        delta = v-u
        mask = np.linalg.norm(delta-np.median(delta,axis=0),axis=1)
        keep = mask <= max(5*np.median(mask),limit)
        for _ in range(2):
            if keep.sum() < max(3,.98*len(u)):
                raise ValueError(f'Partition{q} 与 Partition0 的理论坐标不一致')
            matrix,shift = fit(u[keep],v[keep])
            keep = np.linalg.norm(u@matrix+shift-v,axis=1) <= limit
        if keep.sum() < max(3,.98*len(u)):
            raise ValueError(f'Partition{q} 对照误差过大，无法代替 TransRecord.csv')
        frames[q] = (matrix[0,0],matrix[1,0],*shift)
    return frames


def ingest(db, paths, names, primary, sidecars, reference, profiles, profile, geometry, tolerance,
           skip_failed, workers, stop, progress, warn):
    files = [p for p in sidecars if p not in reference.values()]
    digests = {path: sha256(path, stop) for path in files}
    size, offsets, listed_sites = read_trans_info(files[-1], stop, warn)
    if set(offsets) != set(primary):
        raise ValueError('TransInfo.txt 的 ChipPos 芯片清单与分区测量目录不一致')
    lookup = {path: key for key, path in primary.items()}
    grids = {}
    conflicts = {}
    sources = []
    references = {}
    rejected = 0
    with ThreadPoolExecutor(max_workers=min(workers, 8, len(paths))) as pool:
        futures = {path: pool.submit(read_csv, path, profiles.get(str(path), profile), size, stop)
                   for path in paths}
        for i, path in enumerate(paths, 1):
            grid, conflicts[lookup[path]], diagnostics, digest = futures[path].result()
            grids[lookup[path]] = grid
            for diagnostic in diagnostics:
                warn(diagnostic)
            sources.append(dict(path=str(path), die_name=path.parent.name, rows=len(grid), sha256=digest,
                                rejected_rows=len(diagnostics), repaired_rows=0))
            rejected += len(diagnostics)
            progress(dict(text=f'读取四象限测量 · {i}/{len(paths)}', current=i, total=len(paths)))
        for chip, path in reference.items():
            grid, _, diagnostics, digest = read_csv(path, dict(profile, header_row=1, columns={}),
                                                     size, stop, reference=True)
            references[chip] = grid
            digests[path] = digest
            for diagnostic in diagnostics:
                warn(diagnostic)

    if len(files)==2:
        origin, angles = read_trans_record(files[0])
        rotations = {q: (cos(radians(angle)), sin(radians(angle))) for q, angle in angles.items()}
    else:
        origin = (0.,0.)
        rotations = reference_frames(grids,references,offsets,conflicts,tolerance,stop)
        warn('未提供 TransRecord.csv，已按 Partition0 理论坐标独立配准四个分区')

    def observations():
        for q, r, c in sorted(listed_sites):
            records = []
            for i, chip in enumerate(names, 1):
                item = grids[q, chip].get((r, c))
                if item is None or (r, c) in conflicts[q, chip]:
                    continue
                try:
                    xy = tuple(scalar(value, label) for value, label in zip(item[1][3:5], HEADINGS[3:5]))
                except ValueError:
                    continue
                _, point = point_to_board(xy, origin, offsets[q, chip], rotations[q])
                records.append((q, c, i, *point))
            yield records

    centers = geometry['centers_um']
    mark_origin = None
    try:
        indices = infer_die_indices_from_grid(observations(), centers, 1000, tolerance, stop)
    except ValueError:
        # ChipPos can denote alignment marks inside a DIE, not DIE centres.
        # Only accept a unique, consistent mapping across all four quadrants.
        board=geometry.get('board_bounds_um')
        bounds=geometry.get('die_bounds_um')
        if not board or not bounds or not all(bounds):raise
        mark_origin=((board[2]-board[0])/2,(board[3]-board[1])/2)
        indices={}
        for i,name in enumerate(names,1):
            for q in REGIONS:
                cx,cy=offsets[q,name]
                x,y=board[0]+mark_origin[0]+1000*cx,board[1]+mark_origin[1]-1000*cy
                matched=[j for j,(a,b,c,d) in enumerate(bounds,1) if a<=x<=c and b<=y<=d]
                if len(matched)!=1 or indices.setdefault(i,matched[0])!=matched[0]:raise
        if len(set(indices.values()))!=len(names):raise
        warn('ChipPos 为芯片内标记，四分区均唯一匹配 DIE 边框，按封装中心定位')
    order = [name for _, name in sorted((indices[i], name) for i, name in enumerate(names, 1))]
    die_indices = dict(zip(names, (indices[i] for i in range(1, len(names) + 1))))
    for source in sources:
        source['die'] = die_indices[source['die_name']]
    local = {name: [value - start for value, start in zip(centers[i - 1], geometry['board_origin_um'])]
             for name, i in die_indices.items()}

    db.execute('create table board_sites(package text primary key, quadrant integer, region_row integer, '
               'region_col integer, board_row integer, board_col integer, pkg_center_mm text, listed_chips text, '
               'reference_chip text, skip_reason text, placement_um text)')
    db.execute('create table board_chips(package text, device_chip text, die integer, data text, '
               'source text, line integer, primary key(package,device_chip))')
    stats = Counter(grid_sites=0, sites_with_chips=0, sites_without_chips=0)
    success_counts = dict.fromkeys(names, 0)
    seq = 0
    height, width = size
    counts = {q: Counter() for q in REGIONS}
    center_difference = 0.
    theoretical = 0
    ref_expected = {}
    for q in REGIONS:
        for r in range(height):
            for c in range(width):
                if stop.is_set():
                    raise InterruptedError('已停止组合四象限封装')
                stats['grid_sites'] += 1
                package = f'{q}:{r}:{c}'
                listed = listed_sites.get((q, r, c), ())
                if (q, r, c) not in listed_sites:
                    warn(f'封装 {package}：TXT 缺少区内网格记录')
                for chip in set(listed) - set(names):
                    warn(f'封装 {package}：TXT 芯片 {chip} 缺少对应测量表')
                stats['sites_with_chips' if listed else 'sites_without_chips'] += 1
                package_centers, placements, poses, audits = {}, {}, {}, {}
                success = []
                for chip in names:
                    path = primary[q, chip]
                    record = grids[q, chip].get((r, c))
                    line, raw = record if record else (None, None)
                    data = dict(source_success=None, nominal_xy_mm=None, actual_xy_mm=None,
                                dx_um=None, dy_um=None, angle_deg=None)
                    pose = None
                    issue = None
                    if record is None:
                        issue = '缺少测量行'
                    elif (r, c) in conflicts[q, chip]:
                        issue = '测量行重复且冲突'
                    else:
                        try:
                            data, pose, issue = apply_measurement(raw, origin, offsets[q, chip],
                                                                 rotations[q], chip in listed, skip_failed)
                        except ValueError as exc:
                            issue = str(exc)
                    if issue:
                        where = f' 第{line}行' if line is not None else ''
                        warn(f'封装 {package} · Partition{q}/{chip}/{path.name}{where}：{issue}')
                        data['issue'] = issue
                    if data['source_success'] is True and chip in listed:
                        success.append(chip)
                        success_counts[chip] += 1
                    if data['nominal_xy_mm'] is not None:
                        nominal = data['nominal_xy_mm']
                        theoretical += 1
                        package_centers[chip] = data['pkg_center_mm']
                        base, local_xy = (data['pkg_center_mm'], mark_origin) if mark_origin else (nominal, local[chip])
                        placements[chip] = tuple(1000 * value - start for value, start in zip(base, local_xy))
                        if chip in references:
                            ref_expected.setdefault((r, c, chip), []).append(nominal)
                    die = die_indices[chip]
                    if pose is not None:
                        poses[chip] = dict(pose, die=die, rotation_center_um=centers[die - 1])
                        audits[chip] = dict(poses[chip], actual_center_um=(
                            [x * 1000 for x in data['actual_xy_mm']] if data['actual_xy_mm'] else None),
                            measurement_failure_ignored=data['source_success'] is False)
                    relative = f'Partition{q}/{chip}/{path.name}'
                    db.execute('insert into board_chips values(?,?,?,?,?,?)',
                               (package, chip, die, dumps(dict(data, raw=raw)), relative, line))
                if listed:
                    stats['successful_sites' if len(success) == len(names) else
                          'partially_successful_sites' if success else 'failed_sites'] += 1
                    if len(success) == 1:
                        stats[f'only_success:{success[0]}'] += 1
                ref = next((name for name in ('101', *names) if name in package_centers), None)
                center = package_centers.get(ref)
                if center:
                    center_difference = max(center_difference, *(abs(a - b) * 1000
                                            for value in package_centers.values() for a, b in zip(value, center)))
                reason = None
                if not listed:
                    reason = '无芯片子记录'
                elif len(poses) != len(names):
                    reason = '缺少可用姿态：' + '、'.join(chip for chip in names if chip not in poses)
                elif any(dist(a, b) > tolerance for a in placements.values() for b in placements.values()):
                    reason = '芯片反推的封装放置位置不一致'
                tally = counts[q]
                if listed:
                    tally['packages'] += 1
                    if reason or len(success) != len(names) or set(listed) != set(names):
                        tally['issues'] += 1
                        tally['partial' if success and len(success)<len(names) else
                              'failed' if not success else 'invalid'] += 1
                    else:
                        tally['normal'] += 1
                    tally['skipped' if reason else 'accepted'] += 1
                    if not reason and any(a['measurement_failure_ignored'] for a in audits.values()):
                        tally['substituted'] += 1
                else:
                    tally['empty' if (q,r,c) in listed_sites else 'missing'] += 1
                glob_r = r + (height if q in (3, 4) else 0)
                glob_c = c + (width if q in (1, 4) else 0)
                ref_placement = placements.get(ref) if ref is not None else None
                db.execute('insert into board_sites values(?,?,?,?,?,?,?,?,?,?,?)',
                           (package, q, r, c, glob_r, glob_c, dumps(center), dumps(listed), ref, reason,
                            dumps(list(ref_placement)) if ref_placement is not None else None))
                if reason:
                    if listed:
                        warn(f'已跳过封装 {package}：{reason}')
                    continue
                # Use the documented reference DIE once candidate origins agree.
                position = placements[ref]
                seq += 1
                cell = f'Package_{seq:09d}'
                selected = [poses[chip] for chip in order]
                maximum = [max(abs(pose[k]) for pose in selected) for k in ('dx_um', 'dy_um', 'angle_deg')]
                db.execute('insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                           (seq, package, cell, dumps(dict(cell=cell, position_um=position,
                                                        dies=selected, measured_max=maximum))))
                for chip in order:
                    die = die_indices[chip]
                    path = primary[q, chip]
                    line = grids[q, chip][r, c][0]
                    db.execute('insert into measurements values(?,?,?,?,?,?,?)',
                               (package, die, *position, dumps(audits[chip]), str(path), line))
                    if audits[chip]['measurement_failure_ignored']:
                        stats['substitute_chips'] += 1
                        warn(f'封装 {package} · Partition{q}/{chip}/{path.name} 第{line}行：已采用失败行偏移与旋转角')
            if r % 16 == 0:
                progress(dict(text='组合四象限封装', current=stats['grid_sites'], total=4 * height * width))
    ref_count = 0
    ref_max = 0.
    for (r, c, chip), points in ref_expected.items():
        candidates = references[chip].get((r, c), ())
        for point in points:
            if candidates:
                ref_count += 1
                ref_max = max(ref_max, min(dist(point, candidate) for candidate in candidates) * 1000)
            else:
                warn(f'Partition0/{chip} 无封装 ({r},{c}) 对照行')
    if ref_max > tolerance:
        warn(f'Partition0 理论位置最大对照差 {ref_max:.3f} μm，超过当前容差 {tolerance:g} μm')
    if rejected:
        stats['rejected_csv_rows'] = rejected
    for path in files:
        if sha256(path, stop) != digests[path]:
            raise ValueError(f'坐标文件在导入期间发生修改：{path}')
    fields=('packages','normal','issues','partial','failed','invalid','skipped','accepted','substituted','empty','missing')
    breakdown=[dict(quadrant=q,**{k:c[k] for k in fields}) for q,c in counts.items()]
    summary = dict(stats, quadrants=breakdown, successful_chips=success_counts, theoretical_chips=theoretical,
                   reference_points=ref_count, reference_max_um=ref_max, pkg_center_max_axis_delta_um=center_difference)
    metadata = [dict(path=str(path), sha256=digest) for path, digest in digests.items()]
    return sources, order, seq, stats['grid_sites'] - seq, summary, metadata


def _read_partition_table(path, profile, stop):
    """Read a Partition chip measurement CSV/XLSX without requiring TransInfo DividerToFour size."""
    digest = sha256(path, stop)
    observations = {}
    diagnostics = []
    conflict = set()
    with table_rows(path, profile) as rows:
        headings = [str(value).strip() for value in (next(rows, ()) or ())]
        columns = []
        for label in HEADINGS:
            name = profile['columns'].get(label) or label
            if name not in headings and label in ('偏移X', '偏移Y'):
                columns.append(None)
            elif headings.count(name) != 1:
                raise ValueError(f'{path} 缺少唯一的列：{name}')
            else:
                columns.append(headings.index(name))
        for line, row in enumerate(rows, profile['header_row'] + 1):
            if stop.is_set():
                raise InterruptedError('已停止读取分区测量表')
            if row is None:
                diagnostics.append(f'{path.parent.parent.name}/{path.parent.name}/{path.name} 第{line}行：已跳过行：CSV引号或字段结构损坏')
                continue
            if not any(v is not None and str(v).strip() for v in row):
                continue
            raw = [
                (str(row[i]).strip() if row[i] is not None else '') if (i is not None and i < len(row)) else ''
                for i in columns
            ]
            try:
                r_f = scalar(raw[0], HEADINGS[0])
                c_f = scalar(raw[1], HEADINGS[1])
                if not r_f.is_integer() or not c_f.is_integer() or r_f < 0 or c_f < 0:
                    raise ValueError(f'区内行列须为非负整数：({raw[0]},{raw[1]})')
                key = (int(r_f), int(c_f))
                if key in observations:
                    previous = observations[key][1]
                    if raw != previous:
                        conflict.add(key)
                        raise ValueError(f'封装 {key} 与第{observations[key][0]}行重复且冲突')
                    continue
                observations[key] = (line, raw, path)
            except ValueError as exc:
                diagnostics.append(f'{path.parent.parent.name}/{path.parent.name}/{path.name} 第{line}行：{exc}')
    if sha256(path, stop) != digest:
        raise ValueError(f'测量表在导入期间发生修改：{path}')
    return observations, conflict, diagnostics, digest


def _parse_success_flag(text) -> bool | None:
    try:
        val = scalar(text, HEADINGS[2])
    except ValueError:
        return None
    if val == 1.0:
        return True
    if val == 0.0:
        return False
    return None


def _row_has_direct_activity(raw) -> bool:
    """True if a Partition CSV/XLSX row indicates an active chip site (success=1 or non-zero offset/angle)."""
    if _parse_success_flag(raw[2]) is True:
        return True
    for idx in (7, 8, 9):
        text = raw[idx].strip()
        if not text:
            continue
        try:
            if abs(float(text)) > 1e-9:
                return True
        except ValueError:
            continue
    try:
        tx, ty, ax, ay = (float(raw[i]) for i in (3, 4, 5, 6))
        if abs(ax - tx) > 1e-9 or abs(ay - ty) > 1e-9:
            return True
    except ValueError:
        pass
    return False


def _apply_partition_measurement(raw, listed, skip_failed):
    """Parse one Partition CSV/XLSX row without global TransInfo rotation (identity stage frame)."""
    def number(i):
        return scalar(raw[i], HEADINGS[i])

    nominal = (number(3), number(4))
    result = dict(
        pkg_center_mm=None,
        nominal_xy_mm=nominal,
        actual_xy_mm=None,
        dx_um=None,
        dy_um=None,
        angle_deg=None,
        source_success=None,
    )
    success = _parse_success_flag(raw[2])
    if success is None:
        return result, None, '成功标志须为0或1'
    result['source_success'] = success
    if not listed:
        return result, None, None
    try:
        if not success and skip_failed:
            return result, None, None
        actual = None
        if success:
            actual = (number(5), number(6))
        if raw[7].strip() and raw[8].strip():
            dx_mm, dy_mm = number(7), number(8)
        elif actual is not None:
            dx_mm, dy_mm = actual[0] - nominal[0], actual[1] - nominal[1]
        else:
            dx_mm, dy_mm = number(7), number(8)
        dx_um, dy_um = 1000.0 * dx_mm, 1000.0 * dy_mm
        angle = number(9)
        if abs(angle) > 360 or max(abs(dx_um), abs(dy_um)) > 1e9:
            raise ValueError('实测平移或旋转超出允许范围')
        if success:
            result.update(actual_xy_mm=actual, dx_um=dx_um, dy_um=dy_um, angle_deg=angle)
        pose = dict(dx_um=dx_um, dy_um=dy_um, angle_deg=angle)
        if not success:
            result['substitute_pose'] = pose
        return result, pose, None
    except ValueError as exc:
        return result, None, str(exc)


def _infer_partition_die_indices(grids, conflicts, active_rcs_by_q, names, selected_qs, geometry, tolerance, stop, warn):
    """Map chip folder names to 1-based DIE indices without TransInfo.txt."""
    centers = geometry['centers_um']
    count = len(names)
    if count == 1:
        return {1: 1}

    def observations():
        for q in selected_qs:
            for r, c in sorted(active_rcs_by_q.get(q, ())):
                records = []
                for i, chip in enumerate(names, 1):
                    item = grids[q, chip].get((r, c))
                    if item is None or (r, c) in conflicts[q, chip]:
                        continue
                    try:
                        tx = scalar(item[1][3], HEADINGS[3])
                        ty = scalar(item[1][4], HEADINGS[4])
                    except ValueError:
                        continue
                    records.append((q, c, i, tx, ty))
                if len(records) == count:
                    yield records

    try:
        return infer_die_indices_from_grid(observations(), centers, 1000, tolerance, stop)
    except ValueError:
        pass

    # Level 2: Match median relative inter-chip vector against DIE center layout
    # (handles in-DIE alignment mark coordinates or mild stage rotation without TransInfo.txt).
    rel_x = {i: [] for i in range(1, count + 1)}
    rel_y = {i: [] for i in range(1, count + 1)}
    sampled = 0
    for q in selected_qs:
        for r, c in sorted(active_rcs_by_q.get(q, ())):
            if stop.is_set():
                raise InterruptedError('已停止分区芯片位置匹配')
            pts = {}
            for i, chip in enumerate(names, 1):
                item = grids[q, chip].get((r, c))
                if item is None or (r, c) in conflicts[q, chip]:
                    break
                try:
                    pts[i] = (scalar(item[1][3], HEADINGS[3]) * 1000.0,
                              scalar(item[1][4], HEADINGS[4]) * 1000.0)
                except ValueError:
                    break
            if len(pts) != count:
                continue
            mx = sum(p[0] for p in pts.values()) / count
            my = sum(p[1] for p in pts.values()) / count
            for i, (px, py) in pts.items():
                rel_x[i].append(px - mx)
                rel_y[i].append(py - my)
            sampled += 1
            if sampled >= 128:
                break
        if sampled >= 128:
            break

    if sampled > 0 and count <= 8:
        obs_rel = {i: (statistics.median(rel_x[i]), statistics.median(rel_y[i])) for i in range(1, count + 1)}
        cmx = sum(pt[0] for pt in centers) / count
        cmy = sum(pt[1] for pt in centers) / count
        die_rel = {j: (centers[j - 1][0] - cmx, centers[j - 1][1] - cmy) for j in range(1, count + 1)}
        scored = []
        for perm in permutations(range(1, count + 1)):
            err2 = sum(
                (obs_rel[i][0] - die_rel[perm[i - 1]][0]) ** 2
                + (obs_rel[i][1] - die_rel[perm[i - 1]][1]) ** 2
                for i in range(1, count + 1)
            )
            scored.append((err2, perm))
        scored.sort(key=lambda item: item[0])
        if len(scored) >= 2 and scored[1][0] > 1.0 and scored[0][0] < 0.25 * scored[1][0]:
            best_perm = scored[0][1]
            mapping = {i: best_perm[i - 1] for i in range(1, count + 1)}
            ordered = [name for _, name in sorted((mapping[i], name) for i, name in enumerate(names, 1))]
            warn(f'缺少 TransInfo.txt，已按各芯片相对理论位置推断对应顺序：{"、".join(ordered)}')
            return mapping

    warn(f'缺少 TransInfo.txt 且理论坐标无法唯一区分芯片位置，已按芯片目录名称顺序匹配：{"、".join(names)}')
    return {i: i for i in range(1, count + 1)}


def _separate_overlapping_quadrant_positions(quad_positions, board_w_um, board_h_um):
    """Keep disjoint approximate quadrant coordinates as-is; separate quadrants only if bboxes overlap."""
    bboxes = {}
    for q, pts in quad_positions.items():
        if not pts:
            continue
        xs = [p[0] for p in pts.values()]
        ys = [p[1] for p in pts.values()]
        bboxes[q] = (min(xs), min(ys), max(xs) + board_w_um, max(ys) + board_h_um)
    qs = sorted(bboxes)
    if len(qs) <= 1:
        return {}
    overlap = False
    for i, qa in enumerate(qs):
        ax0, ay0, ax1, ay1 = bboxes[qa]
        for qb in qs[i + 1:]:
            bx0, by0, bx1, by1 = bboxes[qb]
            ox = min(ax1, bx1) - max(ax0, bx0)
            oy = min(ay1, by1) - max(ay0, by0)
            if ox > 0.5 * board_w_um and oy > 0.5 * board_h_um:
                overlap = True
                break
        if overlap:
            break
    if not overlap:
        return {}
    max_span_x = max(b[2] - b[0] for b in bboxes.values())
    max_span_y = max(b[3] - b[1] for b in bboxes.values())
    gap_x = max(board_w_um * 3.0, max_span_x * 0.08)
    gap_y = max(board_h_um * 3.0, max_span_y * 0.08)
    shifts = {}
    standard_only = all(q in (1, 2, 3, 4) for q in qs)
    for idx, q in enumerate(qs):
        bx0, by0, bx1, by1 = bboxes[q]
        if standard_only and q == 1:
            tx, ty = gap_x * 0.5, gap_y * 0.5
        elif standard_only and q == 2:
            tx, ty = -(bx1 - bx0) - gap_x * 0.5, gap_y * 0.5
        elif standard_only and q == 3:
            tx, ty = -(bx1 - bx0) - gap_x * 0.5, -(by1 - by0) - gap_y * 0.5
        elif standard_only and q == 4:
            tx, ty = gap_x * 0.5, -(by1 - by0) - gap_y * 0.5
        else:
            col = idx % 2
            row = idx // 2
            tx = col * (max_span_x + gap_x)
            ty = -row * (max_span_y + gap_y)
        shifts[q] = (tx - bx0, ty - by0)
    return shifts


def _txt_map_valid_rcs_by_quadrant(panel_root: Path, selected_qs, q_grid_keys):
    """If machine-exported TXT map(s) exist alongside Partition folders, extract authoritative non-border sites."""
    try:
        from .panel_reports import CODE_BORDER, _infer_quadrant_from_txt_name, discover_input_txt_maps
        in_maps = discover_input_txt_maps([panel_root])
    except Exception:
        return {}
    if not in_maps:
        return {}
    by_q = {}
    for item in in_maps:
        iq, _ = _infer_quadrant_from_txt_name(item['name'])
        if iq in selected_qs and iq not in by_q:
            by_q[iq] = item
    valid_by_q = {}
    for q, item in by_q.items():
        grid = item.get('grid') or []
        keys = q_grid_keys.get(q) or []
        if not grid or not keys:
            continue
        rowct = len(grid)
        colct = len(grid[0])
        max_r = max(r for r, _ in keys)
        max_c = max(c for _, c in keys)
        if rowct == max_r + 1 and colct == max_c + 1:
            valid_by_q[q] = {
                (r, c)
                for r in range(rowct)
                for c in range(colct)
                if grid[r][c] != CODE_BORDER
            }
    return valid_by_q


def ingest_partitions_only(db, paths, selected_qs, names, primary, profiles, profile, geometry, tolerance,
                           skip_failed, workers, stop, progress, warn):
    """Import TransInfo-less Partition* folders for per-quadrant, per-package yield/failure analysis."""
    lookup = {}
    for key, plist in primary.items():
        for p in plist:
            lookup[p] = key
    grids = {key: {} for key in primary}
    conflicts = {key: set() for key in primary}
    sources = []
    rejected = 0
    ordered_paths = [Path(p).resolve() for p in paths]
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 8, len(ordered_paths)))) as pool:
        futures = {
            path: pool.submit(_read_partition_table, path, profiles.get(str(path), profile), stop)
            for path in ordered_paths
        }
        for i, path in enumerate(ordered_paths, 1):
            grid, conf, diagnostics, digest = futures[path].result()
            key = lookup[path]
            dest = grids[key]
            for rc, rec in grid.items():
                if rc in dest:
                    if dest[rc][1] != rec[1]:
                        conflicts[key].add(rc)
                        warn(f'Partition{key[0]}/{key[1]}/{path.name} 第{rec[0]}行：封装 {rc} 跨表重复且冲突')
                else:
                    dest[rc] = rec
            conflicts[key].update(conf)
            for diagnostic in diagnostics:
                warn(diagnostic)
            sources.append(dict(
                path=str(path), die_name=path.parent.name, rows=len(grid), sha256=digest,
                rejected_rows=len(diagnostics), repaired_rows=0,
            ))
            rejected += len(diagnostics)
            progress(dict(text=f'读取分区测量（无 TransInfo）· {i}/{len(ordered_paths)}',
                          current=i, total=len(ordered_paths)))

    warn('未检测到 TransInfo.txt 坐标换算文件，仅检测到 Partition 分区目录：'
         '已按逐象限、逐封装导入，计算将仅输出良率报表与失效分布，不输出正式 OAS 图纸')

    q_grid_keys = {}
    active_rcs_by_q = {}
    for q in selected_qs:
        keys = set()
        act = set()
        for chip in names:
            g = grids[q, chip]
            keys.update(g.keys())
            for rc, (_line, raw, _src) in g.items():
                if rc not in conflicts[q, chip] and _row_has_direct_activity(raw):
                    act.add(rc)
        q_grid_keys[q] = sorted(keys)
        active_rcs_by_q[q] = act
    union_active_rcs = set().union(*active_rcs_by_q.values()) if active_rcs_by_q else set()
    panel_root_cand = ordered_paths[0].parent.parent.parent if ordered_paths else None
    txt_valid_by_q = (
        _txt_map_valid_rcs_by_quadrant(panel_root_cand, selected_qs, q_grid_keys)
        if panel_root_cand and panel_root_cand.is_dir() else {}
    )

    centers = geometry['centers_um']
    board_bounds = geometry.get('board_bounds_um')
    board_origin = geometry['board_origin_um']
    if isinstance(board_bounds, (list, tuple)) and len(board_bounds) == 4:
        board_w_um = max(1.0, float(board_bounds[2]) - float(board_bounds[0]))
        board_h_um = max(1.0, float(board_bounds[3]) - float(board_bounds[1]))
    else:
        board_w_um = board_h_um = 1000.0
    half_w, half_h = board_w_um * 0.5, board_h_um * 0.5

    indices = _infer_partition_die_indices(
        grids, conflicts, active_rcs_by_q, names, selected_qs, geometry, tolerance, stop, warn,
    )
    order = [name for _, name in sorted((indices[i], name) for i, name in enumerate(names, 1))]
    die_indices = dict(zip(names, (indices[i] for i in range(1, len(names) + 1))))
    for source in sources:
        source['die'] = die_indices[source['die_name']]
    local = {
        name: [value - start for value, start in zip(centers[i - 1], board_origin)]
        for name, i in die_indices.items()
    }

    # Precompute approximate per-package placement per quadrant using ACTIVE sites only
    # (so dummy/sentinel border coords never distort bboxes or trigger spurious quadrant shifting).
    raw_quad_positions = {q: {} for q in selected_qs}
    for q in selected_qs:
        bbox_rcs = sorted(active_rcs_by_q.get(q) or txt_valid_by_q.get(q) or q_grid_keys[q])
        for r, c in bbox_rcs:
            pts = []
            for chip in names:
                rec = grids[q, chip].get((r, c))
                if rec is None or (r, c) in conflicts[q, chip]:
                    continue
                try:
                    tx = scalar(rec[1][3], HEADINGS[3])
                    ty = scalar(rec[1][4], HEADINGS[4])
                    pts.append((1000.0 * tx - local[chip][0], 1000.0 * ty - local[chip][1]))
                except ValueError:
                    continue
            if pts:
                raw_quad_positions[q][(r, c)] = (
                    sum(p[0] for p in pts) / len(pts),
                    sum(p[1] for p in pts) / len(pts),
                )
    quad_shifts = _separate_overlapping_quadrant_positions(raw_quad_positions, board_w_um, board_h_um)
    if quad_shifts:
        warn('检测到各 Partition 分区理论坐标存在重叠，已自动分象限排布用于实时/最终 Map 展示（不影响逐封装偏移计算）')

    db.execute('create table board_sites(package text primary key, quadrant integer, region_row integer, '
               'region_col integer, board_row integer, board_col integer, pkg_center_mm text, listed_chips text, '
               'reference_chip text, skip_reason text, placement_um text)')
    db.execute('create table board_chips(package text, device_chip text, die integer, data text, '
               'source text, line integer, primary key(package,device_chip))')

    stats = Counter(grid_sites=0, sites_with_chips=0, sites_without_chips=0)
    success_counts = dict.fromkeys(names, 0)
    seq = 0
    counts = {q: Counter() for q in selected_qs}
    theoretical = 0
    max_h = max((max((r for r, _ in keys), default=-1) + 1 for keys in q_grid_keys.values()), default=0)
    max_w = max((max((c for _, c in keys), default=-1) + 1 for keys in q_grid_keys.values()), default=0)
    total_sites = sum(len(keys) for keys in q_grid_keys.values())

    for q in selected_qs:
        sx, sy = quad_shifts.get(q, (0.0, 0.0))
        q_act = active_rcs_by_q.get(q, set())
        q_txt_valid = txt_valid_by_q.get(q)
        for idx_site, (r, c) in enumerate(q_grid_keys[q], 1):
            if stop.is_set():
                raise InterruptedError('已停止组合分区封装')
            stats['grid_sites'] += 1
            package = f'{q}:{r}:{c}'
            if q_txt_valid is not None:
                is_listed = ((r, c) in q_act) or ((r, c) in q_txt_valid)
            else:
                is_listed = ((r, c) in q_act) or ((r, c) in union_active_rcs)
            listed = tuple(names) if is_listed else ()
            stats['sites_with_chips' if listed else 'sites_without_chips'] += 1
            placements, poses, audits = {}, {}, {}
            success = []
            for chip in names:
                rec = grids[q, chip].get((r, c))
                line, raw, src_path = rec if rec else (None, None, primary[q, chip][0])
                data = dict(source_success=None, nominal_xy_mm=None, actual_xy_mm=None,
                            dx_um=None, dy_um=None, angle_deg=None)
                pose = None
                issue = None
                if rec is None:
                    issue = '缺少测量行'
                elif (r, c) in conflicts[q, chip]:
                    issue = '测量行重复且冲突'
                else:
                    try:
                        data, pose, issue = _apply_partition_measurement(raw, is_listed, skip_failed)
                    except ValueError as exc:
                        issue = str(exc)
                if issue:
                    where = f' 第{line}行' if line is not None else ''
                    warn(f'封装 {package} · Partition{q}/{chip}/{src_path.name}{where}：{issue}')
                    data['issue'] = issue
                if data['source_success'] is True and is_listed:
                    success.append(chip)
                    success_counts[chip] += 1
                if data['nominal_xy_mm'] is not None:
                    nominal = data['nominal_xy_mm']
                    theoretical += 1
                    px = 1000.0 * nominal[0] - local[chip][0] + sx
                    py = 1000.0 * nominal[1] - local[chip][1] + sy
                    placements[chip] = (px, py)
                    data['pkg_center_mm'] = ((px + half_w) / 1000.0, (py + half_h) / 1000.0)
                die = die_indices[chip]
                if pose is not None:
                    poses[chip] = dict(pose, die=die, rotation_center_um=centers[die - 1])
                    audits[chip] = dict(
                        poses[chip],
                        actual_center_um=(
                            [x * 1000.0 for x in data['actual_xy_mm']] if data['actual_xy_mm'] else None
                        ),
                        measurement_failure_ignored=data['source_success'] is False,
                    )
                relative = f'Partition{q}/{chip}/{src_path.name}'
                db.execute('insert into board_chips values(?,?,?,?,?,?)',
                           (package, chip, die, dumps(dict(data, raw=raw)), relative, line))

            if listed:
                stats['successful_sites' if len(success) == len(names) else
                      'partially_successful_sites' if success else 'failed_sites'] += 1
                if len(success) == 1:
                    stats[f'only_success:{success[0]}'] += 1

            ref = next((name for name in ('101', *names) if name in placements), None)
            if placements:
                position = (
                    sum(p[0] for p in placements.values()) / len(placements),
                    sum(p[1] for p in placements.values()) / len(placements),
                )
                center = ((position[0] + half_w) / 1000.0, (position[1] + half_h) / 1000.0)
            else:
                position = None
                center = None

            reason = None
            if not listed:
                reason = '无芯片子记录'
            elif len(poses) != len(names):
                reason = '缺少可用姿态：' + '、'.join(chip for chip in names if chip not in poses)
            elif position is None:
                reason = '缺少理论参考坐标'

            tally = counts[q]
            if listed:
                tally['packages'] += 1
                if reason or len(success) != len(names):
                    tally['issues'] += 1
                    tally['partial' if success and len(success) < len(names) else
                          'failed' if not success else 'invalid'] += 1
                else:
                    tally['normal'] += 1
                tally['skipped' if reason else 'accepted'] += 1
                if not reason and any(a['measurement_failure_ignored'] for a in audits.values()):
                    tally['substituted'] += 1
            else:
                tally['empty'] += 1

            if q in (1, 2, 3, 4):
                glob_r = r + (max_h if q in (3, 4) else 0)
                glob_c = c + (max_w if q in (1, 4) else 0)
            else:
                glob_r = r + ((q - 1) // 2) * max_h
                glob_c = c + ((q - 1) % 2) * max_w
            db.execute(
                'insert into board_sites values(?,?,?,?,?,?,?,?,?,?,?)',
                (package, q, r, c, glob_r, glob_c, dumps(center), dumps(listed), ref, reason,
                 dumps(list(position)) if position is not None else None),
            )
            if reason:
                if listed:
                    warn(f'已跳过封装 {package}：{reason}')
                continue

            seq += 1
            cell = f'Package_{seq:09d}'
            selected = [poses[chip] for chip in order]
            maximum = [max(abs(pose[k]) for pose in selected) for k in ('dx_um', 'dy_um', 'angle_deg')]
            db.execute(
                'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                (seq, package, cell, dumps(dict(
                    cell=cell, position_um=list(position), dies=selected, measured_max=maximum,
                ))),
            )
            for chip in order:
                die = die_indices[chip]
                line, _, src_path = grids[q, chip][r, c]
                db.execute(
                    'insert into measurements values(?,?,?,?,?,?,?)',
                    (package, die, *position, dumps(audits[chip]), str(src_path), line),
                )
                if audits[chip]['measurement_failure_ignored']:
                    stats['substitute_chips'] += 1
                    warn(f'封装 {package} · Partition{q}/{chip}/{src_path.name} 第{line}行：已采用失败行偏移与旋转角')
            if idx_site % 500 == 0 or idx_site == len(q_grid_keys[q]):
                progress(dict(text='组合分区封装（无 TransInfo）',
                              current=stats['grid_sites'], total=max(1, total_sites)))

    if rejected:
        stats['rejected_csv_rows'] = rejected
    fields = ('packages', 'normal', 'issues', 'partial', 'failed', 'invalid',
              'skipped', 'accepted', 'substituted', 'empty', 'missing')
    breakdown = [dict(quadrant=q, **{k: c[k] for k in fields}) for q, c in counts.items()]
    summary = dict(
        stats,
        no_transinfo=True,
        partitions=list(selected_qs),
        quadrants=breakdown,
        successful_chips=success_counts,
        theoretical_chips=theoretical,
        reference_points=0,
        reference_max_um=0.0,
        pkg_center_max_axis_delta_um=0.0,
    )
    return sources, order, seq, stats['grid_sites'] - seq, summary, []
