"""Supplement run mode: detect and parse RealDataAnalyse Output Excel reports and compute Scheme 2 -> DieWarpStudio rigid base poses."""
import csv
import math
from pathlib import Path
import re

from .storage import sha256

_ERROR_REQUIRED_HEADERS = frozenset({'封装ID', '坐标', 'Cell', '各DIE偏移（μm / °）'})
_COMP_REQUIRED_HEADERS = frozenset({'cell', 'panel_x_um', 'panel_y_um', 'status', 'body', 'dx_um', 'dy_um'})
_COMP_ANGLE_HEADERS = ('rotation_deg_input_convention', 'angle_deg')

_NUM_PAT = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
_COORD_RE = re.compile(
    rf'^\s*[(\（]\s*(?P<x>{_NUM_PAT})\s*[,，]\s*(?P<y>{_NUM_PAT})\s*[)\）]\s*$'
)
_DIE_POSE_RE = re.compile(
    rf'^\s*(?P<label>[^:：]+?)\s*[:：]\s*'
    rf'ΔX\s*=\s*(?P<dx>{_NUM_PAT})\s*(?:μm|um)?\s*[,，]\s*'
    rf'ΔY\s*=\s*(?P<dy>{_NUM_PAT})\s*(?:μm|um)?\s*[,，]\s*'
    rf'θ\s*=\s*(?P<angle>{_NUM_PAT})\s*°?'
    rf'(?:\s*[,，]\s*中心\s*=\s*[\[\(]\s*(?P<rx>{_NUM_PAT})\s*[,，]\s*(?P<ry>{_NUM_PAT})\s*[\]\)]\s*(?:μm|um)?)?\s*$'
)
_DIE_LABEL_NUM_RE = re.compile(r'^DIE\s*(\d+)$', re.IGNORECASE)
_INITIAL_DIE_COL_RE = re.compile(r'^die(\d+)_initial_(dx_um|dy_um|dtheta_deg)$', re.IGNORECASE)
_BODY_RDL_RE = re.compile(r'^RDL(\d+)$', re.IGNORECASE)
_BODY_VIA_RE = re.compile(r'^V(\d+):(\d+)$', re.IGNORECASE)
_CELL_SAFE_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,128}$')


def _clean_header(value):
    return str(value).strip() if value is not None else ''


def _finite_float(value, field_name, *, limit=1e9):
    if isinstance(value, bool):
        raise ValueError(f'{field_name} 必须为有限数值，不能为布尔值')
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f'{field_name} 不能为空')
        if text.startswith('='):
            raise ValueError(f'{field_name} 包含公式，请粘贴为数值')
        value = float(text)
    elif isinstance(value, (int, float)):
        value = float(value)
    else:
        raise ValueError(f'{field_name} 必须为有限数值')
    if not math.isfinite(value) or abs(value) > limit:
        raise ValueError(f'{field_name} 超出有效范围 ±{limit:g}')
    return value


def _optional_float(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    return None


def _parse_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().casefold() in ('1', 'true', 'yes', 'y', 'on', '是')
    return False


def _header_kind(headers):
    header_set = {_clean_header(h) for h in headers if _clean_header(h)}
    if _ERROR_REQUIRED_HEADERS.issubset(header_set):
        return 'error'
    if _COMP_REQUIRED_HEADERS.issubset(header_set) and any(h in header_set for h in _COMP_ANGLE_HEADERS):
        return 'compensation'
    return None


def _open_csv_text(path, *, max_bytes=None):
    """Open CSV supporting UTF-8-SIG, GB18030 and GBK (Windows Chinese Excel re-saves)."""
    if max_bytes is None:
        raw = Path(path).read_bytes()
    else:
        with Path(path).open('rb') as stream:
            raw = stream.read(int(max_bytes))
    for enc in ('utf-8-sig', 'gb18030', 'gbk'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8-sig', errors='replace')


def classify_supplement_table(path):
    """Identify whether ``path`` is a RealDataAnalyse Output ERROR Excel or Scheme 2 compensation report.

    Returns ``'error'``, ``'compensation'``, or ``None``.
    """
    p = Path(path)
    if not p.is_file() or p.name.startswith(('.', '~$')):
        return None
    suffix = p.suffix.lower()
    if suffix == '.csv':
        try:
            import io
            reader = csv.reader(io.StringIO(_open_csv_text(p, max_bytes=16384)))
            for row in reader:
                if any(cell.strip() for cell in row):
                    kind = _header_kind(row)
                    return kind if kind == 'compensation' else None
        except Exception:
            return None
        return None
    if suffix != '.xlsx':
        return None
    try:
        from openpyxl import load_workbook
        book = load_workbook(p, read_only=True, data_only=True, keep_links=False)
        try:
            candidates = []
            for preferred in ('ERROR', 'compensation'):
                if preferred in book.sheetnames:
                    candidates.append(preferred)
            if book.sheetnames and book.sheetnames[0] not in candidates:
                candidates.append(book.sheetnames[0])
            for name in candidates:
                sheet = book[name]
                sheet.reset_dimensions()
                for row in sheet.iter_rows(min_row=1, max_row=5, values_only=True):
                    if any(v is not None and str(v).strip() for v in row):
                        kind = _header_kind(row)
                        if kind is not None:
                            return kind
                        break
        finally:
            book.close()
    except Exception:
        return None
    return None


def discover_supplement_files(directories, *, excluded=()):
    """Scan ``directories`` (non-recursively) for Output ERROR / Scheme 2 compensation tables."""
    excluded_resolved = {Path(p).resolve() for p in excluded}
    error_files = []
    compensation_files = []
    seen = set()
    for directory in directories:
        folder = Path(directory)
        if not folder.is_dir():
            continue
        for entry in sorted(folder.iterdir()):
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if resolved in seen or resolved in excluded_resolved:
                continue
            kind = classify_supplement_table(resolved)
            if kind == 'error':
                seen.add(resolved)
                error_files.append(str(resolved))
            elif kind == 'compensation':
                seen.add(resolved)
                compensation_files.append(str(resolved))
    return dict(error_files=error_files, compensation_files=compensation_files)


_ERR_SUFFIX_RE = re.compile(r'(_error(?:_\d{8}_\d{6}(?:_[0-9a-f]+)?)?)$', re.IGNORECASE)
_COMP_SUFFIX_RE = re.compile(r'(_compensation(?:_\d{8}_\d{6}(?:_[0-9a-f]+)?)?)$', re.IGNORECASE)
_TIMESTAMP_TAG_RE = re.compile(r'_\d{8}_\d{6}(?:_[0-9a-f]+)?$', re.IGNORECASE)


def _strip_report_stem(path, kind):
    stem = Path(path).stem
    pat = _ERR_SUFFIX_RE if kind == 'error' else _COMP_SUFFIX_RE
    base = pat.sub('', stem).strip(' _-').casefold()
    is_timestamped = bool(_TIMESTAMP_TAG_RE.search(stem))
    return base, is_timestamped


def _safe_mtime_ns(path):
    try:
        return int(Path(path).stat().st_mtime_ns)
    except OSError:
        return 0


def select_active_supplement_files(error_files, compensation_files):
    """Choose at most one primary ERROR Excel and one matching Scheme 2 compensation table.

    When multiple compensation reports (e.g. ``*_compensation.xlsx`` plus a legacy
    ``compensation.csv`` or a stale duplicate ``*_compensation*.xlsx``) or multiple
    ERROR workbooks coexist in ``Excel/``, deterministically pick the single best
    pair and mark all extras in ``auto_disabled`` so Supplement Mode works out of
    the box without triggering a duplicate-table error.
    """
    err_list = list(dict.fromkeys(str(Path(p).resolve()) for p in error_files if p))
    comp_list = list(dict.fromkeys(str(Path(p).resolve()) for p in compensation_files if p))

    active_error = None
    auto_disabled = []
    if err_list:
        def _err_key(raw):
            p = Path(raw)
            _, is_ts = _strip_report_stem(p, 'error')
            in_ws = 1 if 'realdataanalyse' in str(p.parent).casefold() else 0
            return (
                1 if p.suffix.lower() == '.xlsx' else 0,
                _safe_mtime_ns(p),
                0 if is_ts else 1,
                in_ws,
                p.name.casefold(),
            )
        ranked_err = sorted(err_list, key=_err_key, reverse=True)
        active_error = ranked_err[0]
        auto_disabled.extend(ranked_err[1:])

    active_comp = None
    if comp_list:
        err_base = _strip_report_stem(active_error, 'error')[0] if active_error else ''

        def _comp_key(raw):
            p = Path(raw)
            comp_base, is_ts = _strip_report_stem(p, 'compensation')
            if err_base:
                if comp_base == err_base:
                    stem_match = 2
                elif comp_base and (comp_base.startswith(err_base) or err_base.startswith(comp_base)):
                    stem_match = 1
                else:
                    stem_match = 0
            else:
                stem_match = 0
            in_ws = 1 if 'realdataanalyse' in str(p.parent).casefold() else 0
            return (
                stem_match,
                1 if p.suffix.lower() == '.xlsx' else 0,
                _safe_mtime_ns(p),
                0 if is_ts else 1,
                in_ws,
                p.name.casefold(),
            )
        ranked_comp = sorted(comp_list, key=_comp_key, reverse=True)
        active_comp = ranked_comp[0]
        auto_disabled.extend(ranked_comp[1:])

    active_set = {p for p in (active_error, active_comp) if p}
    return dict(
        active_error=active_error,
        active_compensation=active_comp,
        active_set=active_set,
        auto_disabled=auto_disabled,
    )


def deduplicate_supplement_entries(entries, error_files=None, compensation_files=None):
    """Ensure at most 1 error table and 1 compensation table are enabled in ``entries``.

    Preserves a valid explicit user selection (when <= 1 error and <= 1 compensation
    are already enabled), and automatically unchecks redundant duplicates whenever
    multiple tables of the same kind are enabled.
    """
    err_set = {str(Path(p).resolve()) for p in (error_files or ())}
    comp_set = {str(Path(p).resolve()) for p in (compensation_files or ())}
    if error_files is None and compensation_files is None:
        for entry in entries:
            resolved = str(Path(entry['path']).resolve())
            kind = classify_supplement_table(resolved)
            if kind == 'error':
                err_set.add(resolved)
            elif kind == 'compensation':
                comp_set.add(resolved)

    enabled_err = []
    enabled_comp = []
    for entry in entries:
        if not entry.get('enabled', True):
            continue
        resolved = str(Path(entry['path']).resolve())
        if resolved in err_set:
            enabled_err.append(resolved)
        elif resolved in comp_set:
            enabled_comp.append(resolved)

    enabled_err = list(dict.fromkeys(enabled_err))
    enabled_comp = list(dict.fromkeys(enabled_comp))
    auto_disabled = []
    disable_set = set()
    chosen_err = enabled_err[0] if len(enabled_err) == 1 else None
    if len(enabled_err) > 1:
        picked = select_active_supplement_files(enabled_err, ())
        chosen_err = picked['active_error']
        for p in picked['auto_disabled']:
            disable_set.add(p)
            auto_disabled.append(p)
    if len(enabled_comp) > 1:
        picked = select_active_supplement_files([chosen_err] if chosen_err else (), enabled_comp)
        for p in picked['auto_disabled']:
            disable_set.add(p)
            auto_disabled.append(p)

    updated = []
    for entry in entries:
        resolved = str(Path(entry['path']).resolve())
        if resolved in disable_set:
            updated.append(dict(entry, enabled=False))
        else:
            updated.append(dict(entry))
    return updated, auto_disabled


def parse_coord(text):
    """Parse formatted package center coordinate ``'(cx,cy)'`` into ``(cx, cy)``."""
    if not isinstance(text, str):
        raise ValueError(f'坐标格式无效：{text!r}')
    m = _COORD_RE.match(text)
    if not m:
        raise ValueError(f'无法解析封装坐标：{text!r}（期望格式：(x,y)）')
    return _finite_float(m.group('x'), '坐标X'), _finite_float(m.group('y'), '坐标Y')


def parse_dies_text(text):
    """Parse ``各DIE偏移（μm / °）`` cell into ``(poses, die_names)``."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError('缺少各DIE偏移信息')
    if '双击展开' in text or '…' in text:
        raise ValueError('各DIE偏移内容被截断，请使用 RealDataAnalyse 自动导出的完整 *_ERROR.xlsx')
    parts = [seg.strip() for seg in re.split(r'[;；]', text) if seg.strip()]
    if not parts:
        raise ValueError('各DIE偏移内容为空')
    poses = []
    labels = []
    for idx, segment in enumerate(parts, 1):
        m = _DIE_POSE_RE.match(segment)
        if not m:
            raise ValueError(f'无法解析第 {idx} 颗 DIE 偏移：{segment!r}')
        label = m.group('label').strip()
        pose = dict(
            die=idx,
            dx_um=_finite_float(m.group('dx'), f'{label}.dx_um'),
            dy_um=_finite_float(m.group('dy'), f'{label}.dy_um'),
            angle_deg=_finite_float(m.group('angle'), f'{label}.angle_deg', limit=360.0),
        )
        if m.group('rx') is not None and m.group('ry') is not None:
            pose['rotation_center_um'] = [
                _finite_float(m.group('rx'), f'{label}.center_x_um'),
                _finite_float(m.group('ry'), f'{label}.center_y_um'),
            ]
        poses.append(pose)
        labels.append(label)
    canonical_default = [f'DIE{i}' for i in range(1, len(labels) + 1)]
    die_names = [] if [lbl.upper() for lbl in labels] == canonical_default else labels
    return poses, die_names


def parse_error_excel(path, stop=None):
    """Parse a RealDataAnalyse Output ``*_ERROR.xlsx`` workbook."""
    from openpyxl import load_workbook

    p = Path(path).resolve()
    if p.suffix.lower() != '.xlsx' or not p.is_file():
        raise ValueError(f'ERROR 表格必须为已存在的 .xlsx 文件：{p}')
    before = sha256(p, stop)
    book = load_workbook(p, read_only=True, data_only=False, keep_links=False)
    try:
        sheet = book['ERROR'] if 'ERROR' in book.sheetnames else book[book.sheetnames[0]]
        sheet.reset_dimensions()
        row_iter = sheet.iter_rows(min_row=1, values_only=True)
        headings = ()
        header_row_num = 1
        for header_row_num, candidate in enumerate(row_iter, 1):
            if any(v is not None and str(v).strip() for v in candidate):
                headings = candidate
                break
        names = [_clean_header(v) for v in headings]
        if _header_kind(names) != 'error':
            raise ValueError(f'{p.name} 不是有效的 RealDataAnalyse Output ERROR Excel')
        col = {name: i for i, name in enumerate(names) if name}
        rows = []
        seen_packages = set()
        seen_cells = set()
        die_count = None
        die_names = []
        for row_idx, raw in enumerate(row_iter, header_row_num + 1):
            if stop is not None and stop.is_set():
                raise InterruptedError('已停止读取 ERROR Excel')
            if not any(v is not None and str(v).strip() for v in raw):
                continue
            def _get(name):
                idx = col.get(name)
                return raw[idx] if idx is not None and idx < len(raw) else None
            raw_pkg = _get('封装ID')
            if raw_pkg is None or not str(raw_pkg).strip():
                raise ValueError(f'{p.name} 第 {row_idx} 行缺少封装ID')
            package = str(raw_pkg).strip()
            if package.startswith('='):
                raise ValueError(f'{p.name} 第 {row_idx} 行封装ID包含公式')
            raw_cell = _get('Cell')
            if raw_cell is None or not str(raw_cell).strip():
                raise ValueError(f'{p.name} 第 {row_idx} 行缺少 Cell 名称')
            cell = str(raw_cell).strip()
            if not _CELL_SAFE_RE.fullmatch(cell) or cell == 'TopCell' or cell.startswith('G_'):
                raise ValueError(f'{p.name} 第 {row_idx} 行 Cell 名称无效：{cell!r}')
            if package in seen_packages:
                raise ValueError(f'{p.name} 第 {row_idx} 行重复封装ID：{package}')
            if cell in seen_cells:
                raise ValueError(f'{p.name} 第 {row_idx} 行重复 Cell：{cell}')
            seen_packages.add(package)
            seen_cells.add(cell)
            coord = parse_coord(_get('坐标'))
            dies, row_die_names = parse_dies_text(_get('各DIE偏移（μm / °）'))
            if die_count is None:
                die_count = len(dies)
                die_names = row_die_names
            elif len(dies) != die_count:
                raise ValueError(f'{p.name} 第 {row_idx} 行 DIE 数量（{len(dies)}）与前文（{die_count}）不一致')
            raw_seq = _get('序号')
            seq = int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 1 else (row_idx - 1)
            rows.append(dict(
                seq=seq,
                package=package,
                coord_um=[coord[0], coord[1]],
                cell=cell,
                dies=dies,
                state=str(_get('状态') or '').strip(),
                summary=str(_get('计算结果/问题摘要') or '').strip(),
            ))
    finally:
        book.close()
    if before != sha256(p, stop):
        raise ValueError(f'读取过程中 {p.name} 已被修改，请关闭编辑后重试')
    if not rows:
        raise ValueError(f'{p.name} 中没有需要补充计算的 ERROR / FAIL 封装（0 行数据）')
    return dict(path=str(p), sha256=before, rows=rows, die_count=die_count, die_names=die_names)


def parse_compensation_report(path, stop=None):
    """Parse ``[方案二]DieShiftMethod`` compensation report (``.xlsx`` or legacy ``.csv``)."""
    p = Path(path).resolve()
    if not p.is_file() or p.suffix.lower() not in ('.xlsx', '.csv'):
        raise ValueError(f'方案二补偿报告须为 .xlsx 或 .csv 文件：{p}')
    before = sha256(p, stop)

    def _iter_rows():
        if p.suffix.lower() == '.csv':
            import io
            for row in csv.reader(io.StringIO(_open_csv_text(p))):
                yield row
        else:
            from openpyxl import load_workbook
            book = load_workbook(p, read_only=True, data_only=False, keep_links=False)
            try:
                sheet = book['compensation'] if 'compensation' in book.sheetnames else book[book.sheetnames[0]]
                sheet.reset_dimensions()
                for row in sheet.iter_rows(min_row=1, values_only=True):
                    yield row
            finally:
                book.close()

    rows_iter = _iter_rows()
    headings = None
    for row in rows_iter:
        if any(v is not None and str(v).strip() for v in row):
            headings = [_clean_header(v) for v in row]
            break
    if not headings or _header_kind(headings) != 'compensation':
        raise ValueError(f'{p.name} 不是有效的 [方案二]DieShiftMethod 补偿报告')
    col = {name: i for i, name in enumerate(headings) if name}
    angle_col = next(name for name in _COMP_ANGLE_HEADERS if name in col)

    # Detect die{k}_initial_{dx_um,dy_um,dtheta_deg} columns dynamically (supports 1..N DIEs).
    die_init_cols = {}
    for name, idx in col.items():
        m = _INITIAL_DIE_COL_RE.match(name)
        if m:
            die_init_cols.setdefault(int(m.group(1)), {})[m.group(2).lower()] = idx

    by_cell = {}
    inferred_die_count = None
    for row_idx, raw in enumerate(rows_iter, 2):
        if stop is not None and stop.is_set():
            raise InterruptedError('已停止读取方案二补偿报告')
        if not any(v is not None and str(v).strip() for v in raw):
            continue
        def _get(name):
            idx = col.get(name)
            return raw[idx] if idx is not None and idx < len(raw) else None

        raw_cell = _get('cell')
        if raw_cell is None or not str(raw_cell).strip():
            raise ValueError(f'{p.name} 第 {row_idx} 行缺少 cell 名称')
        cell = str(raw_cell).strip()
        if cell.startswith('=') or not _CELL_SAFE_RE.fullmatch(cell) or cell == 'TopCell' or cell.startswith('G_'):
            raise ValueError(f'{p.name} 第 {row_idx} 行 cell 名称无效：{cell!r}')
        px = _finite_float(_get('panel_x_um'), f'{p.name}:{row_idx}.panel_x_um')
        py = _finite_float(_get('panel_y_um'), f'{p.name}:{row_idx}.panel_y_um')
        status = str(_get('status') or '').strip()
        body = str(_get('body') or '').strip()
        if not body:
            raise ValueError(f'{p.name} 第 {row_idx} 行缺少 body（物理层名称）')
        dx = _finite_float(_get('dx_um'), f'{p.name}:{row_idx}.dx_um')
        dy = _finite_float(_get('dy_um'), f'{p.name}:{row_idx}.dy_um')
        ang = _finite_float(_get(angle_col), f'{p.name}:{row_idx}.{angle_col}', limit=360.0)
        disabled = _parse_bool(_get('disabled'))

        initial_dies = []
        for die_id in sorted(die_init_cols):
            cols_map = die_init_cols[die_id]
            if set(cols_map) != {'dx_um', 'dy_um', 'dtheta_deg'}:
                continue
            vals = [raw[cols_map[k]] if cols_map[k] < len(raw) else None for k in ('dx_um', 'dy_um', 'dtheta_deg')]
            if all(v is None or (isinstance(v, str) and not v.strip()) for v in vals):
                continue
            initial_dies.append(dict(
                die=die_id,
                dx_um=_finite_float(vals[0], f'{p.name}:{row_idx}.die{die_id}_initial_dx_um'),
                dy_um=_finite_float(vals[1], f'{p.name}:{row_idx}.die{die_id}_initial_dy_um'),
                angle_deg=_finite_float(vals[2], f'{p.name}:{row_idx}.die{die_id}_initial_dtheta_deg', limit=360.0),
            ))
        if initial_dies:
            found_ids = [d['die'] for d in initial_dies]
            if found_ids != list(range(1, len(initial_dies) + 1)):
                raise ValueError(f'{p.name} 第 {row_idx} 行初始 DIE 编号不连续：{found_ids}')
            if inferred_die_count is None:
                inferred_die_count = len(initial_dies)
            elif len(initial_dies) != inferred_die_count:
                raise ValueError(f'{p.name} 第 {row_idx} 行初始 DIE 数量不一致')

        entry = by_cell.get(cell)
        if entry is None:
            bad_ports = _optional_float(_get('bad_ports'))
            bad_edges = _optional_float(_get('bad_edges'))
            entry = dict(
                cell=cell,
                position_um=[px, py],
                status=status,
                initial_dies=initial_dies,
                bodies={},
                bad_ports=int(bad_ports) if bad_ports is not None else None,
                bad_edges=int(bad_edges) if bad_edges is not None else None,
                min_actual_um=_optional_float(_get('min_actual_um')),
                min_edge_um=_optional_float(_get('min_edge_um')),
                reason=str(_get('reason') or '').strip(),
            )
            by_cell[cell] = entry
        else:
            if math.hypot(entry['position_um'][0] - px, entry['position_um'][1] - py) > 1e-4:
                raise ValueError(f'{p.name} 中封装 {cell} 不同层的整板坐标不一致')
            if body in entry['bodies']:
                raise ValueError(f'{p.name} 中封装 {cell} 存在重复层记录：{body}')
        entry['bodies'][body] = dict(
            dx_um=0.0 if disabled else dx,
            dy_um=0.0 if disabled else dy,
            angle_deg=0.0 if disabled else ang,
            disabled=disabled,
            raw_dx_um=dx,
            raw_dy_um=dy,
            raw_angle_deg=ang,
        )

    if before != sha256(p, stop):
        raise ValueError(f'读取过程中 {p.name} 已被修改，请关闭编辑后重试')
    if not by_cell:
        raise ValueError(f'{p.name} 中没有有效的补偿数据')
    return dict(path=str(p), sha256=before, by_cell=by_cell, die_count=inferred_die_count, headers=headings)


def compose_inv_rigid(base_dx, base_dy, base_deg, base_pivot, tgt_dx, tgt_dy, tgt_deg, tgt_pivot):
    """Compute exact 2D rigid residual ``T_base^-1 o T_target`` expressed around ``tgt_pivot``.

    Both transforms use CCW positive rotation:
        T_base(X)   = p_b + t_b + R(theta_b) * (X - p_b)
        T_target(X) = p_t + t_t + R(theta_t) * (X - p_t)

    The returned ``(dx_res, dy_res, deg_res)`` satisfies:
        T_base(p_t + t_res + R(deg_res) * (X - p_t)) == T_target(X)
    identically for every point X in R^2.
    """
    bx, by = float(base_pivot[0]), float(base_pivot[1])
    tx, ty = float(tgt_pivot[0]), float(tgt_pivot[1])
    th = math.radians(-float(base_deg))
    c, s = math.cos(th), math.sin(th)
    vx = (tx - bx) + float(tgt_dx) - float(base_dx)
    vy = (ty - by) + float(tgt_dy) - float(base_dy)
    wx = c * vx - s * vy
    wy = s * vx + c * vy
    return (bx - tx + wx, by - ty + wy, float(tgt_deg) - float(base_deg))


def _select_primary_bodies(bodies):
    """Select the primary RDL body (preferring RDL1) and adjacent upper via body (preferring V1:2)."""
    rdl_candidates = []
    via_candidates = []
    for name in bodies:
        m_rdl = _BODY_RDL_RE.match(name)
        if m_rdl:
            rdl_candidates.append((int(m_rdl.group(1)), name))
            continue
        m_via = _BODY_VIA_RE.match(name)
        if m_via:
            via_candidates.append((int(m_via.group(1)), int(m_via.group(2)), name))
    rdl_candidates.sort()
    via_candidates.sort()
    rdl_body = rdl_candidates[0][1] if rdl_candidates else None
    fixed_via_body = None
    if rdl_candidates:
        k = rdl_candidates[0][0]
        wanted = f'V{k}:{k + 1}'.casefold()
        for _, _, name in via_candidates:
            if name.casefold() == wanted:
                fixed_via_body = name
                break
    if fixed_via_body is None and via_candidates:
        fixed_via_body = via_candidates[0][2]
    return rdl_body, fixed_via_body


def compute_scheme2_rigid_base(dies, comp_entry, board_bounds_um, die_centers_um):
    """Build the Scheme 2 -> DieWarpStudio ``rigid_base`` IPC payload from a Scheme 2 compensation record."""
    if not (isinstance(board_bounds_um, (list, tuple)) and len(board_bounds_um) == 4):
        raise ValueError('计算方案二刚体基底需要工程封装边框 board_bounds_um')
    if not isinstance(die_centers_um, (list, tuple)) or len(die_centers_um) < len(dies):
        raise ValueError('计算方案二刚体基底需要工程各 DIE 中心坐标')

    bx = (float(board_bounds_um[0]) + float(board_bounds_um[2])) / 2.0
    by = (float(board_bounds_um[1]) + float(board_bounds_um[3])) / 2.0
    pivot = [bx, by]

    bodies_raw = comp_entry.get('bodies') or {}
    bodies_clean = {}
    for name, pose in sorted(bodies_raw.items()):
        disabled = bool(pose.get('disabled', False))
        bodies_clean[name] = dict(
            dx_um=0.0 if disabled else float(pose.get('dx_um', 0.0)),
            dy_um=0.0 if disabled else float(pose.get('dy_um', 0.0)),
            angle_deg=0.0 if disabled else float(pose.get('angle_deg', 0.0)),
            disabled=disabled,
        )

    rdl_body, fixed_via_body = _select_primary_bodies(bodies_clean)
    rdl_pose = (
        dict(bodies_clean[rdl_body])
        if rdl_body is not None
        else dict(dx_um=0.0, dy_um=0.0, angle_deg=0.0, disabled=False)
    )
    fixed_via_pose = (
        dict(bodies_clean[fixed_via_body])
        if fixed_via_body is not None
        else dict(dx_um=0.0, dy_um=0.0, angle_deg=0.0, disabled=False)
    )

    base_dx, base_dy, base_deg = rdl_pose['dx_um'], rdl_pose['dy_um'], rdl_pose['angle_deg']
    residual_dies = []
    for die_row in sorted(dies, key=lambda item: int(item['die'])):
        d_idx = int(die_row['die'])
        d_pivot = die_row.get('rotation_center_um') or die_centers_um[d_idx - 1]
        rdx, rdy, rdeg = compose_inv_rigid(
            base_dx, base_dy, base_deg, pivot,
            die_row['dx_um'], die_row['dy_um'], die_row['angle_deg'], d_pivot,
        )
        residual_dies.append(dict(
            die=d_idx,
            dx_um=rdx,
            dy_um=rdy,
            angle_deg=rdeg,
            pivot_um=[float(d_pivot[0]), float(d_pivot[1])],
        ))

    v_rdx, v_rdy, v_rdeg = compose_inv_rigid(
        base_dx, base_dy, base_deg, pivot,
        fixed_via_pose['dx_um'], fixed_via_pose['dy_um'], fixed_via_pose['angle_deg'], pivot,
    )
    residual_fixed_via = dict(
        dx_um=v_rdx,
        dy_um=v_rdy,
        angle_deg=v_rdeg,
        pivot_um=list(pivot),
    )

    return dict(
        schema=1,
        source_backend='LayerCompensation',
        angle_convention='ccw',
        pivot_um=pivot,
        rdl_body=rdl_body,
        rdl_pose=rdl_pose,
        fixed_via_body=fixed_via_body,
        fixed_via_pose=fixed_via_pose,
        bodies=bodies_clean,
        residual_dies=residual_dies,
        residual_fixed_via=residual_fixed_via,
        scheme2_status=comp_entry.get('status', ''),
        scheme2_bad_ports=comp_entry.get('bad_ports'),
        scheme2_bad_edges=comp_entry.get('bad_edges'),
        scheme2_min_actual_um=comp_entry.get('min_actual_um'),
        scheme2_min_edge_um=comp_entry.get('min_edge_um'),
    )


def build_supplement_packages(
    paths,
    die_count,
    geometry=None,
    stop=None,
    progress=lambda _: None,
):
    """Parse supplement Output Excel file(s) into ordered ``packages`` records for Ledger import.

    Accepts 1 ERROR Excel (from any backend), 1 ERROR Excel + 1 Scheme 2 compensation Excel/CSV,
    or 1 Scheme 2 compensation Excel/CSV alone (filtering ``status != 'PASS'``).
    """
    error_paths = []
    comp_paths = []
    for raw in paths:
        p = Path(raw).resolve()
        kind = classify_supplement_table(p)
        if kind == 'error':
            error_paths.append(p)
        elif kind == 'compensation':
            comp_paths.append(p)
        else:
            raise ValueError(f'补充模式不能混入非输出表格文件：{p.name}（请只勾选输出 ERROR Excel 和可选的方案二补偿 Excel）')

    if not error_paths and not comp_paths:
        raise ValueError('补充模式至少需要一份 RealDataAnalyse 输出的 *_ERROR.xlsx 文件')
    if len(error_paths) > 1:
        raise ValueError('补充模式检测到多个 ERROR Excel，请仅保留或勾选目标运行输出的一份 *_ERROR.xlsx')
    if len(comp_paths) > 1:
        raise ValueError('补充模式检测到多个方案二补偿表格，请仅保留或勾选对应运行输出的一份 *_compensation.xlsx')

    progress(dict(text='补充模式 · 正在解析上一轮输出 Excel', current=0, total=1))
    error_data = parse_error_excel(error_paths[0], stop=stop) if error_paths else None
    comp_data = parse_compensation_report(comp_paths[0], stop=stop) if comp_paths else None

    board_bounds = (geometry or {}).get('board_bounds_um')
    die_centers = (geometry or {}).get('centers_um')
    center_offset = None
    if isinstance(board_bounds, (list, tuple)) and len(board_bounds) == 4:
        center_offset = (
            (float(board_bounds[2]) - float(board_bounds[0])) / 2.0,
            (float(board_bounds[3]) - float(board_bounds[1])) / 2.0,
        )

    sources = []
    if error_data is not None:
        sources.append(dict(path=error_data['path'], sha256=error_data['sha256'], kind='error', rows=len(error_data['rows'])))
    if comp_data is not None:
        sources.append(dict(path=comp_data['path'], sha256=comp_data['sha256'], kind='compensation', rows=len(comp_data['by_cell'])))

    packages = []
    inferred_dies = (error_data or {}).get('die_count') or (comp_data or {}).get('die_count')
    if inferred_dies is None:
        raise ValueError('无法从所选补充 Excel 确定 DIE 数量')
    if die_count and inferred_dies != die_count:
        raise ValueError(f'补充 Excel 中的 DIE 数量（{inferred_dies}）与工程设置（{die_count}）不一致')

    if error_data is not None:
        for seq, row in enumerate(error_data['rows'], 1):
            if stop is not None and stop.is_set():
                raise InterruptedError('已停止补充模式导入')
            cell = row['cell']
            dies = [dict(d) for d in row['dies']]
            comp_entry = None
            if comp_data is not None:
                comp_entry = comp_data['by_cell'].get(cell)
                if comp_entry is None:
                    raise ValueError(
                        f'ERROR Excel 中的封装 {cell}（{row["package"]}）未在补偿报告 {Path(comp_data["path"]).name} 中找到，'
                        '请确认两份 Excel 来自同一次 [方案二]DieShiftMethod 运行'
                    )
                pos = [float(comp_entry['position_um'][0]), float(comp_entry['position_um'][1])]
                if center_offset is not None:
                    exp_cx = pos[0] + center_offset[0]
                    exp_cy = pos[1] + center_offset[1]
                    rx, ry = row['coord_um']
                    matches_center = math.hypot(exp_cx - rx, exp_cy - ry) <= 0.05
                    # Compatibility with pre-V154 ERROR Excels that used 6-sig-fig {:g} or raw origin without server_info.
                    matches_legacy_g = (
                        abs(float(f'{round(exp_cx, 3):g}') - rx) <= 1e-6
                        and abs(float(f'{round(exp_cy, 3):g}') - ry) <= 1e-6
                    )
                    matches_legacy_origin = (
                        math.hypot(pos[0] - rx, pos[1] - ry) <= 0.05
                        or (
                            abs(float(f'{round(pos[0], 3):g}') - rx) <= 1e-6
                            and abs(float(f'{round(pos[1], 3):g}') - ry) <= 1e-6
                        )
                    )
                    if not (matches_center or matches_legacy_g or matches_legacy_origin):
                        raise ValueError(
                            f'封装 {cell} 在 ERROR Excel 中的坐标 ({rx:g},{ry:g}) '
                            f'与补偿报告换算中心 ({exp_cx:.3f},{exp_cy:.3f}) 不符，请确认两份文件来自同一次运行与同一工程'
                        )
                if comp_entry['initial_dies']:
                    if len(comp_entry['initial_dies']) != len(dies):
                        raise ValueError(f'封装 {cell} 在两份 Excel 中的 DIE 数量不一致')
                    by_id = {d['die']: d for d in comp_entry['initial_dies']}
                    merged_dies = []
                    for d_err in dies:
                        d_init = by_id.get(d_err['die'])
                        if d_init is None:
                            raise ValueError(f'封装 {cell} 在补偿报告中缺少 DIE{d_err["die"]} 初始偏移')
                        if (abs(d_init['dx_um'] - d_err['dx_um']) > 0.05
                                or abs(d_init['dy_um'] - d_err['dy_um']) > 0.05
                                or abs(d_init['angle_deg'] - d_err['angle_deg']) > 0.05):
                            raise ValueError(f'封装 {cell} DIE{d_err["die"]} 偏移在两份 Excel 中不一致，请确认文件配套')
                        exact = dict(d_init)
                        if 'rotation_center_um' in d_err:
                            exact['rotation_center_um'] = list(d_err['rotation_center_um'])
                        merged_dies.append(exact)
                    dies = merged_dies
            else:
                if center_offset is None:
                    raise ValueError('补充模式解析 ERROR Excel 坐标需要工程封装边框信息（请先连接或指定工程）')
                pos = [
                    round(row['coord_um'][0] - center_offset[0], 6),
                    round(row['coord_um'][1] - center_offset[1], 6),
                ]

            payload = dict(cell=cell, position_um=pos, dies=dies)
            if comp_entry is not None:
                payload['scheme2_compensation'] = dict(
                    status=comp_entry['status'],
                    bodies=comp_entry['bodies'],
                    bad_ports=comp_entry['bad_ports'],
                    bad_edges=comp_entry['bad_edges'],
                    min_actual_um=comp_entry['min_actual_um'],
                    min_edge_um=comp_entry['min_edge_um'],
                    reason=comp_entry['reason'],
                )
                if board_bounds is not None and die_centers is not None:
                    payload['rigid_base'] = compute_scheme2_rigid_base(dies, comp_entry, board_bounds, die_centers)
            packages.append((seq, row['package'], cell, payload))
    else:
        # Fallback: compensation report alone -> supplement only failed rows (exclude PASS/NOMINAL/UNCHECKED).
        failed_entries = [
            entry for entry in comp_data['by_cell'].values()
            if entry['status'].upper() not in ('PASS', 'NOMINAL', 'UNCHECKED')
        ]
        if not failed_entries:
            raise ValueError(f'{Path(comp_data["path"]).name} 中没有状态为 FAIL 的待补充封装')
        for seq, comp_entry in enumerate(failed_entries, 1):
            if stop is not None and stop.is_set():
                raise InterruptedError('已停止补充模式导入')
            if not comp_entry['initial_dies']:
                raise ValueError(f'补偿报告中封装 {comp_entry["cell"]} 缺少初始 DIE 偏移列（die1_initial_*）')
            dies = [dict(d) for d in comp_entry['initial_dies']]
            payload = dict(
                cell=comp_entry['cell'],
                position_um=[float(comp_entry['position_um'][0]), float(comp_entry['position_um'][1])],
                dies=dies,
                scheme2_compensation=dict(
                    status=comp_entry['status'],
                    bodies=comp_entry['bodies'],
                    bad_ports=comp_entry['bad_ports'],
                    bad_edges=comp_entry['bad_edges'],
                    min_actual_um=comp_entry['min_actual_um'],
                    min_edge_um=comp_entry['min_edge_um'],
                    reason=comp_entry['reason'],
                ),
            )
            if board_bounds is not None and die_centers is not None:
                payload['rigid_base'] = compute_scheme2_rigid_base(dies, comp_entry, board_bounds, die_centers)
            packages.append((seq, comp_entry['cell'], comp_entry['cell'], payload))

    supplement_meta = dict(
        mode='supplement',
        has_error_excel=error_data is not None,
        has_compensation_report=comp_data is not None,
        error_file=error_data['path'] if error_data else '',
        compensation_file=comp_data['path'] if comp_data else '',
        package_count=len(packages),
        package_cells=[cell for _, _, cell, _ in packages],
    )
    return dict(
        packages=packages,
        sources=sources,
        die_count=inferred_dies,
        die_names=(error_data or {}).get('die_names') or [],
        supplement=supplement_meta,
    )
