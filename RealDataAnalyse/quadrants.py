"""Import the machine's four-quadrant panel coordinates and retain the board audit."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
from math import cos, dist, radians, sin
from pathlib import Path
import re

from .measurements import HEADINGS, infer_die_indices_from_grid, scalar, table_rows
from .storage import dumps, sha256

FORMAT = 'four_quadrants'
SECTIONS = ('TransInfoType', 'DividerToFour', 'RefZeroActualPosFlag', 'RefAngle',
            'MoveMark', 'PartitionType', 'Mark', 'Rotate', 'ChipPos', 'TransInfo')
TABLE = 'AllDieoffsetInfo.csv'
REGIONS = (1, 2, 3, 4)


def discover(project, workspace):
    """Find exactly one panel, in the project or its enclosing export folder."""
    locations = {project, workspace, workspace / 'Excel', project / 'Excel'}
    candidates = locations | {p for folder in locations if folder.is_dir()
                              for p in folder.iterdir() if p.is_dir() and not p.is_symlink()
                              and p.name.casefold() not in {'cache', 'tasks', 'output', 'logs', 'template'}}
    found = []
    for path in sorted(candidates):
        if not any((path / name).is_file() for name in ('TransInfo.txt', 'TransRecord.csv')):
            continue
        configuration, _ = inputs(path)
        if any(not item.resolve().is_relative_to(project) for item in configuration):
            raise ValueError(f'四象限输入须位于所选项目中：{path}')
        found.append(path)
    if len(found) > 1:
        raise ValueError('同一项目检测到多组四象限数据，请只保留本次计算的一组')
    return found[0] if found else None


def inputs(root):
    """Return coordinate sidecars and exact CSVs keyed by partition and device chip."""
    root = Path(root)
    sidecars = [root / 'TransRecord.csv', root / 'TransInfo.txt']
    if not sidecars[1].is_file():
        raise ValueError(f'{root} 缺少 TransInfo.txt')
    if not sidecars[0].is_file():
        if not (root / 'Partition0').is_dir():
            raise ValueError(f'{root} 缺少 TransRecord.csv 且无 Partition0 理论坐标可配准')
        sidecars = sidecars[1:]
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
