"""Theoretical package panel coordinates Excel support (MapSplitStudio PKG_Coords format).

Provides fast header-only detection, streaming validation/parsing, O(N) spatial grid matching
against measured packages (zero scipy dependency), and SQLite ledger persistence so unmeasured
theoretical package sites can receive one shared unshifted original package Cell (G_ORIGINAL)
and the real-time panel map can display every theoretical package frame across the whole panel.
"""
from collections import defaultdict
import json
import math
from pathlib import Path
import threading

from .storage import dumps, sha256

THEORY_SHEET_NAME = 'PKG_Coords'
THEORY_REQUIRED_COLUMNS = ('package_id', 'package_x_um', 'package_y_um')
_THEORY_DISQUALIFYING_HEADERS = frozenset({
    'dx_um', 'dy_um', 'angle_deg', '是否成功', '封装ID', 'panel_x_um', 'panel_y_um',
    '理论坐标X', '实际坐标X', '各DIE偏移（μm / °）',
})

_DETECT_CACHE_LOCK = threading.Lock()
_DETECT_CACHE = {}
_DETECT_CACHE_MAX = 512


def _clean_text(value):
    return str(value).strip() if value is not None else ''


def _finite_float(value, field_name, *, limit=1e9):
    if isinstance(value, bool):
        raise ValueError(f'{field_name} 必须为有限数值，不能为布尔值')
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f'{field_name} 不能为空')
        if text.startswith('='):
            raise ValueError(f'{field_name} 包含公式，请导出为纯数值')
        try:
            num = float(text)
        except ValueError as exc:
            raise ValueError(f'{field_name} 不是有效数值：{value!r}') from exc
    elif isinstance(value, (int, float)):
        num = float(value)
    else:
        raise ValueError(f'{field_name} 必须为有限数值')
    if not math.isfinite(num) or abs(num) > limit:
        raise ValueError(f'{field_name} 超出有限坐标范围 ±{limit:g}')
    return num


def _optional_float(value, field_name, *, limit=1e9):
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return _finite_float(value, field_name, limit=limit)


def _optional_int(value, default=0):
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        return default
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            num = float(text)
            if math.isfinite(num) and num.is_integer():
                return int(num)
        except ValueError:
            pass
    return default


def _looks_like_theory_headers(sheet_name, headers):
    header_set = {_clean_text(h).casefold() for h in headers if _clean_text(h)}
    if not header_set:
        return False
    raw_set = {_clean_text(h) for h in headers if _clean_text(h)}
    if raw_set & _THEORY_DISQUALIFYING_HEADERS or header_set & {h.casefold() for h in _THEORY_DISQUALIFYING_HEADERS}:
        return False
    required_cf = {col.casefold() for col in THEORY_REQUIRED_COLUMNS}
    if not required_cf.issubset(header_set):
        return False
    if _clean_text(sheet_name).casefold() == THEORY_SHEET_NAME.casefold():
        return True
    # Also recognize renamed single-sheet exports carrying MapSplitStudio geometry columns.
    extra_markers = {'width_um', 'height_um', 'center_x_um', 'center_y_um', 'quadrant', 'is_pkg_ref'}
    return len(header_set & extra_markers) >= 2


def is_theory_coords_excel(path):
    """Fast, read-only check whether ``path`` is a MapSplitStudio PKG_Coords theoretical Excel."""
    p = Path(path)
    if p.suffix.lower() != '.xlsx' or p.name.startswith(('.', '~$')):
        return False
    try:
        resolved = p.resolve()
        st = resolved.stat()
    except OSError:
        return False
    if not resolved.is_file() or st.st_size <= 0:
        return False
    cache_key = (str(resolved), st.st_size, st.st_mtime_ns)
    with _DETECT_CACHE_LOCK:
        cached = _DETECT_CACHE.get(cache_key)
    if cached is not None:
        return cached

    detected = False
    book = None
    try:
        from openpyxl import load_workbook
        book = load_workbook(resolved, read_only=True, data_only=True, keep_links=False)
        target_sheet = None
        for name in book.sheetnames:
            if name.strip().casefold() == THEORY_SHEET_NAME.casefold():
                target_sheet = book[name]
                break
        if target_sheet is None and len(book.sheetnames) == 1:
            target_sheet = book.worksheets[0]
        if target_sheet is not None:
            target_sheet.reset_dimensions()
            first_row = next(target_sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
            detected = _looks_like_theory_headers(target_sheet.title, first_row)
    except Exception:
        detected = False
    finally:
        if book is not None:
            try:
                book.close()
            except Exception:
                pass
    with _DETECT_CACHE_LOCK:
        if len(_DETECT_CACHE) >= _DETECT_CACHE_MAX:
            _DETECT_CACHE.clear()
        _DETECT_CACHE[cache_key] = detected
    return detected


def discover_theory_coords_files(directories, *, excluded=()):
    """Discover theoretical package coordinates Excel files across candidate directories."""
    excluded_resolved = {Path(p).resolve() for p in (excluded or ()) if p}
    found = []
    seen = set()
    for folder in directories:
        d = Path(folder)
        if not d.is_dir():
            continue
        for path in sorted(d.iterdir(), key=lambda x: (x.name.casefold(), x.name)):
            if path.suffix.lower() != '.xlsx' or path.name.startswith(('.', '~$')) or not path.is_file():
                continue
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved in seen or resolved in excluded_resolved:
                continue
            if is_theory_coords_excel(resolved):
                seen.add(resolved)
                found.append(resolved)
    return found


def load_theory_coords_excel(path, *, stop=None, progress=None, verify_sha256=True):
    """Load and validate a theoretical package coordinates Excel workbook (PKG_Coords).

    Returns a dictionary containing metadata, panel bounds, median package dimensions,
    and the list of validated theoretical package records.
    """
    from openpyxl import load_workbook

    resolved = Path(path).resolve()
    if not resolved.is_file() or resolved.suffix.lower() != '.xlsx':
        raise ValueError(f'理论坐标 Excel 不存在或不是 .xlsx 文件：{resolved}')
    if verify_sha256:
        if progress is not None:
            progress(dict(text=f'读取芯片理论位置坐标 · {resolved.name} · 计算校验摘要', current=0, total=1))
        before = sha256(resolved, stop)
    else:
        before = ''

    book = load_workbook(resolved, read_only=True, data_only=False, keep_links=False)
    records = []
    seen_ids = set()
    quadrants = set()
    widths = []
    heights = []
    die_counts = set()
    min_x0 = math.inf
    min_y0 = math.inf
    max_x1 = -math.inf
    max_y1 = -math.inf
    try:
        sheet = None
        for name in book.sheetnames:
            if name.strip().casefold() == THEORY_SHEET_NAME.casefold():
                sheet = book[name]
                break
        if sheet is None and len(book.sheetnames) == 1:
            sheet = book.worksheets[0]
        if sheet is None:
            raise ValueError(f'缺少 {THEORY_SHEET_NAME} 工作表，请确认该文件由 MapSplitStudio 导出或符合理论坐标格式')
        sheet.reset_dimensions()
        rows_iter = sheet.iter_rows(min_row=1, values_only=True)
        raw_headers = next(rows_iter, ())
        if not _looks_like_theory_headers(sheet.title, raw_headers):
            raise ValueError(
                f'表头不符合芯片理论位置坐标格式（需包含 {", ".join(THEORY_REQUIRED_COLUMNS)} 且不能为实测偏移/ERROR表）'
            )
        col_map = {}
        for idx, name in enumerate(raw_headers):
            cleaned = _clean_text(name).casefold()
            if not cleaned:
                continue
            if cleaned in col_map:
                raise ValueError(f'理论坐标 Excel 存在重复列名：{name}')
            col_map[cleaned] = idx

        def _get(row_tuple, col_name):
            pos = col_map.get(col_name)
            return row_tuple[pos] if pos is not None and pos < len(row_tuple) else None

        seq_idx = 0
        for row_num, raw_row in enumerate(rows_iter, 2):
            if stop is not None and stop.is_set():
                raise InterruptedError('已停止读取理论坐标 Excel')
            if not any(v is not None and (not isinstance(v, str) or v.strip()) for v in raw_row):
                continue
            raw_pkg = _get(raw_row, 'package_id')
            if raw_pkg is None or isinstance(raw_pkg, bool):
                raise ValueError(f'第 {row_num} 行 package_id 不能为空')
            if isinstance(raw_pkg, str) and raw_pkg.strip().startswith('='):
                raise ValueError(f'第 {row_num} 行 package_id 包含公式，请导出为纯文本')
            pkg_id = str(raw_pkg).strip()
            if not pkg_id or len(pkg_id) > 240:
                raise ValueError(f'第 {row_num} 行 package_id 无效：{raw_pkg!r}')
            if pkg_id in seen_ids:
                raise ValueError(f'第 {row_num} 行存在重复理论封装编号：{pkg_id}')
            seen_ids.add(pkg_id)

            px = _finite_float(_get(raw_row, 'package_x_um'), f'第 {row_num} 行 package_x_um')
            py = _finite_float(_get(raw_row, 'package_y_um'), f'第 {row_num} 行 package_y_um')
            cx = _optional_float(_get(raw_row, 'center_x_um'), f'第 {row_num} 行 center_x_um')
            cy = _optional_float(_get(raw_row, 'center_y_um'), f'第 {row_num} 行 center_y_um')
            w = _optional_float(_get(raw_row, 'width_um'), f'第 {row_num} 行 width_um')
            h = _optional_float(_get(raw_row, 'height_um'), f'第 {row_num} 行 height_um')

            if (w is None or w <= 0) and cx is not None and cx > px:
                w = (cx - px) * 2.0
            if (h is None or h <= 0) and cy is not None and cy > py:
                h = (cy - py) * 2.0
            w_val = float(w) if (w is not None and w > 0) else 0.0
            h_val = float(h) if (h is not None and h > 0) else 0.0
            cx_val = float(cx) if cx is not None else (px + w_val * 0.5)
            cy_val = float(cy) if cy is not None else (py + h_val * 0.5)

            quad = _optional_int(_get(raw_row, 'quadrant'), 0)
            row_i = _optional_int(_get(raw_row, 'row'), -1)
            col_i = _optional_int(_get(raw_row, 'col'), -1)
            qrow_i = _optional_int(_get(raw_row, 'quad_row'), -1)
            qcol_i = _optional_int(_get(raw_row, 'quad_col'), -1)
            is_ref = 1 if _optional_int(_get(raw_row, 'is_pkg_ref'), 0) else 0
            d_cnt = max(0, _optional_int(_get(raw_row, 'die_count'), 0))

            seq_idx += 1
            records.append(dict(
                idx=seq_idx,
                package_id=pkg_id,
                quadrant=quad,
                row=row_i,
                col=col_i,
                quad_row=qrow_i,
                quad_col=qcol_i,
                package_x_um=px,
                package_y_um=py,
                center_x_um=cx_val,
                center_y_um=cy_val,
                width_um=w_val,
                height_um=h_val,
                is_pkg_ref=is_ref,
                die_count=d_cnt,
            ))
            quadrants.add(quad)
            if w_val > 0:
                widths.append(w_val)
            if h_val > 0:
                heights.append(h_val)
            if d_cnt > 0:
                die_counts.add(d_cnt)
            if px < min_x0:
                min_x0 = px
            if py < min_y0:
                min_y0 = py
            x1 = px + w_val
            y1 = py + h_val
            if x1 > max_x1:
                max_x1 = x1
            if y1 > max_y1:
                max_y1 = y1
            if progress is not None and seq_idx % 5000 == 0:
                progress(dict(text=f'读取芯片理论位置坐标 · {resolved.name} · 已解析 {seq_idx} 颗封装', current=0, total=1))

        if not records:
            raise ValueError('理论坐标 Excel 没有封装坐标记录')
        if verify_sha256 and before != sha256(resolved, stop):
            raise ValueError('读取过程中理论坐标 Excel 已被修改，请关闭编辑后重试')
    except InterruptedError:
        raise
    except ValueError as exc:
        raise ValueError(f'{resolved.name}: {exc}') from exc
    except Exception as exc:
        raise ValueError(f'{resolved.name}: 读取理论坐标 Excel 失败：{exc}') from exc
    finally:
        try:
            book.close()
        except Exception:
            pass

    def _median(vals):
        if not vals:
            return 0.0
        s = sorted(vals)
        mid = len(s) // 2
        return s[mid] if len(s) % 2 else 0.5 * (s[mid - 1] + s[mid])

    med_w = _median(widths)
    med_h = _median(heights)
    bounds = [min_x0, min_y0, max_x1, max_y1] if math.isfinite(min_x0) else [0.0, 0.0, 0.0, 0.0]
    inferred_dies = next(iter(die_counts)) if len(die_counts) == 1 else (max(die_counts) if die_counts else 0)
    return dict(
        path=str(resolved),
        sha256=before,
        count=len(records),
        die_count=inferred_dies,
        quadrants=sorted(quadrants),
        panel_bounds_um=bounds,
        median_size_um=[med_w, med_h],
        records=records,
    )


def _infer_match_tolerance(theory_records, board_size_um=None):
    """Compute a safe spatial matching tolerance (< half package pitch/size) without scipy."""
    size_candidates = []
    if board_size_um is not None and len(board_size_um) == 2:
        bw, bh = float(board_size_um[0]), float(board_size_um[1])
        if bw > 0 and bh > 0:
            size_candidates.append(min(bw, bh))
    ws = [r['width_um'] for r in theory_records[:2000] if r.get('width_um', 0) > 0]
    hs = [r['height_um'] for r in theory_records[:2000] if r.get('height_um', 0) > 0]
    if ws and hs:
        ws.sort()
        hs.sort()
        size_candidates.append(min(ws[len(ws) // 2], hs[len(hs) // 2]))
    if size_candidates:
        ref = min(size_candidates)
        # Strictly less than half the package dimension to prevent neighbor cross-matching,
        # while absorbing typical scan/registration offsets (e.g. 5~250 um on 2mm+ packages).
        return max(1.0, min(0.45 * ref, max(100.0, 0.25 * ref)))
    # Fallback if width/height unavailable: inspect sample spacing.
    if len(theory_records) >= 2:
        sample = sorted((r['package_x_um'], r['package_y_um']) for r in theory_records[:1000])
        min_gap = math.inf
        for i in range(1, len(sample)):
            d = math.hypot(sample[i][0] - sample[i - 1][0], sample[i][1] - sample[i - 1][1])
            if d > 1e-6 and d < min_gap:
                min_gap = d
        if math.isfinite(min_gap):
            return max(1.0, min(0.45 * min_gap, 200.0))
    return 100.0


def match_theory_to_measured(theory_records, measured_items, *, board_size_um=None, tolerance_um=None):
    """One-to-one nearest spatial match between theoretical package sites and measured packages.

    Parameters
    ----------
    theory_records:
        Sequence of dicts from ``load_theory_coords_excel`` (keys: ``idx``, ``package_x_um``,
        ``package_y_um``, ``width_um``, ``height_um``, ...).
    measured_items:
        Sequence of ``(seq, package_name, px_um, py_um)`` tuples from SQLite ``packages``.
    board_size_um:
        Optional ``(width_um, height_um)`` of nominal package board bounds.
    tolerance_um:
        Optional explicit match radius in µm; otherwise inferred safely from package size.

    Returns
    -------
    dict with keys:
        - ``matched_theory_to_seq``: ``{theory_idx: seq}``
        - ``matched_seq_to_theory``: ``{seq: theory_idx}``
        - ``unmeasured_records``: list of theoretical record dicts with no measured package
        - ``unmatched_measured_seqs``: list of measured ``seq`` not matching any theoretical site
        - ``tolerance_um``: effective matching tolerance used
    """
    if not theory_records:
        return dict(
            matched_theory_to_seq={},
            matched_seq_to_theory={},
            unmeasured_records=[],
            unmatched_measured_seqs=[int(item[0]) for item in measured_items],
            tolerance_um=float(tolerance_um or 0.0),
        )
    tol = float(tolerance_um) if (tolerance_um is not None and tolerance_um > 0) else _infer_match_tolerance(
        theory_records, board_size_um=board_size_um,
    )
    tol2 = tol * tol
    cell_step = max(tol, 1.0)

    grid = defaultdict(list)
    by_idx = {}
    for rec in theory_records:
        idx = int(rec['idx'])
        tx = float(rec['package_x_um'])
        ty = float(rec['package_y_um'])
        by_idx[idx] = rec
        gx = math.floor(tx / cell_step)
        gy = math.floor(ty / cell_step)
        grid[(gx, gy)].append((idx, tx, ty))

    # Collect candidate pairs within tolerance across 3x3 spatial grid neighborhood.
    candidates = []
    for item in measured_items:
        seq = int(item[0])
        px = float(item[2])
        py = float(item[3])
        if not (math.isfinite(px) and math.isfinite(py)):
            continue
        gx = math.floor(px / cell_step)
        gy = math.floor(py / cell_step)
        best_local = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                bucket = grid.get((gx + dx, gy + dy))
                if not bucket:
                    continue
                for tidx, tx, ty in bucket:
                    ddx = tx - px
                    ddy = ty - py
                    d2 = ddx * ddx + ddy * ddy
                    if d2 <= tol2:
                        best_local.append((d2, tidx, seq))
        if len(best_local) == 1:
            candidates.append(best_local[0])
        elif best_local:
            best_local.sort()
            candidates.extend(best_local[:4])

    candidates.sort(key=lambda t: (t[0], t[1], t[2]))
    matched_theory_to_seq = {}
    matched_seq_to_theory = {}
    for _d2, tidx, seq in candidates:
        if tidx in matched_theory_to_seq or seq in matched_seq_to_theory:
            continue
        matched_theory_to_seq[tidx] = seq
        matched_seq_to_theory[seq] = tidx

    unmeasured_records = [rec for rec in theory_records if int(rec['idx']) not in matched_theory_to_seq]
    unmatched_measured_seqs = [int(item[0]) for item in measured_items if int(item[0]) not in matched_seq_to_theory]
    return dict(
        matched_theory_to_seq=matched_theory_to_seq,
        matched_seq_to_theory=matched_seq_to_theory,
        unmeasured_records=unmeasured_records,
        unmatched_measured_seqs=unmatched_measured_seqs,
        tolerance_um=tol,
    )


def _extract_measured_positions(db):
    items = []
    for seq, pkg, raw_payload in db.execute('select seq, package, payload from packages order by seq'):
        try:
            payload = json.loads(raw_payload) if raw_payload else {}
            pos = payload.get('position_um')
            if isinstance(pos, (list, tuple)) and len(pos) == 2:
                items.append((int(seq), str(pkg), float(pos[0]), float(pos[1])))
        except (TypeError, ValueError):
            continue
    return items


def _board_size_from_meta(meta):
    bounds = (
        (meta.get('nominal_geometry') or {}).get('board_bounds_um')
        or (meta.get('server_info') or {}).get('board_bounds_um')
    )
    if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
        w = float(bounds[2]) - float(bounds[0])
        h = float(bounds[3]) - float(bounds[1])
        if w > 0 and h > 0:
            return (w, h)
    return None


def ensure_theory_table(db):
    db.execute('''
        create table if not exists theory_packages(
            idx integer primary key,
            package_id text unique,
            quadrant integer,
            row integer,
            col integer,
            quad_row integer,
            quad_col integer,
            package_x_um real,
            package_y_um real,
            center_x_um real,
            center_y_um real,
            width_um real,
            height_um real,
            is_pkg_ref integer default 0,
            die_count integer default 0,
            matched_seq integer
        )
    ''')
    db.execute('create index if not exists theory_matched_seq on theory_packages(matched_seq)')


def store_theory_coords_in_ledger(ledger, loaded, *, board_size_um=None):
    """Persist theoretical package sites and measured-site matching into SQLite ledger.

    Returns the compact metadata dict saved under ``meta['theory_coords']`` along with
    the list of unmeasured site records.
    """
    db = ledger.db
    ensure_theory_table(db)
    measured = _extract_measured_positions(db)
    if board_size_um is None:
        meta_part = {
            k: json.loads(v)
            for k, v in db.execute("select key, value from meta where key in ('nominal_geometry','server_info')")
        }
        board_size_um = _board_size_from_meta(meta_part)
    records = loaded['records']
    matched = match_theory_to_measured(records, measured, board_size_um=board_size_um)
    t2s = matched['matched_theory_to_seq']

    rows = [
        (
            int(r['idx']),
            str(r['package_id']),
            int(r['quadrant']),
            int(r['row']),
            int(r['col']),
            int(r['quad_row']),
            int(r['quad_col']),
            float(r['package_x_um']),
            float(r['package_y_um']),
            float(r['center_x_um']),
            float(r['center_y_um']),
            float(r['width_um']),
            float(r['height_um']),
            int(r['is_pkg_ref']),
            int(r['die_count']),
            t2s.get(int(r['idx'])),
        )
        for r in records
    ]
    summary = dict(
        path=loaded['path'],
        sha256=loaded['sha256'],
        count=len(records),
        matched=len(t2s),
        unmeasured=len(matched['unmeasured_records']),
        unmatched_measured=len(matched['unmatched_measured_seqs']),
        die_count=loaded.get('die_count', 0),
        quadrants=loaded.get('quadrants', []),
        panel_bounds_um=loaded.get('panel_bounds_um', [0.0, 0.0, 0.0, 0.0]),
        median_size_um=loaded.get('median_size_um', [0.0, 0.0]),
        tolerance_um=matched['tolerance_um'],
    )
    with db:
        db.execute('delete from theory_packages')
        db.executemany(
            'insert into theory_packages('
            'idx,package_id,quadrant,row,col,quad_row,quad_col,'
            'package_x_um,package_y_um,center_x_um,center_y_um,width_um,height_um,'
            'is_pkg_ref,die_count,matched_seq) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            rows,
        )
        db.execute('insert or replace into meta values(?,?)', ('theory_coords', dumps(summary)))
    return summary, matched['unmeasured_records']


def read_unmeasured_theory_sites(db):
    """Return ``[(package_id, (package_x_um, package_y_um)), ...]`` for unmeasured theoretical sites."""
    has_table = db.execute(
        "select 1 from sqlite_master where type='table' and name='theory_packages'"
    ).fetchone()
    if not has_table:
        return []
    return [
        (str(pkg_id), (float(px), float(py)))
        for pkg_id, px, py in db.execute(
            'select package_id, package_x_um, package_y_um from theory_packages '
            'where matched_seq is null order by idx'
        )
    ]


def clear_theory_coords_in_ledger(ledger):
    """Remove persisted theoretical coordinates from SQLite ledger when explicitly cleared."""
    db = ledger.db
    has_table = db.execute(
        "select 1 from sqlite_master where type='table' and name='theory_packages'"
    ).fetchone()
    with db:
        if has_table:
            db.execute('delete from theory_packages')
        db.execute("delete from meta where key='theory_coords'")


def prepare_run_theory_coords(ledger, theory_coords_arg, *, stop=None, progress=None, board_size_um=None):
    """Read-only validation and matching of theoretical coordinates prior to ledger mutation.

    Returns a plan dict ``{action, summary, sites, loaded, board_size_um}`` that can be
    committed via ``commit_run_theory_coords(ledger, plan)`` once frozen config checks pass.
    """
    stored = ledger.get('theory_coords')
    if theory_coords_arg is None:
        if not isinstance(stored, dict) or not stored.get('path'):
            return dict(action='none', summary=None, sites=[], loaded=None, board_size_um=board_size_um)
        path = Path(stored['path']).resolve()
        if not path.is_file():
            raise FileNotFoundError(f'理论坐标 Excel 不存在：{path}')
        if sha256(path, stop) != stored.get('sha256'):
            raise ValueError(f'理论坐标 Excel 已修改（{path.name}），请重新创建任务')
        return dict(
            action='keep',
            summary=stored,
            sites=read_unmeasured_theory_sites(ledger.db),
            loaded=None,
            board_size_um=board_size_um,
        )

    text = str(theory_coords_arg).strip()
    if not text:
        has_table = bool(
            ledger.db.execute(
                "select 1 from sqlite_master where type='table' and name='theory_packages'"
            ).fetchone()
            and ledger.db.execute('select 1 from theory_packages limit 1').fetchone()
        )
        action = 'clear' if (stored is not None or has_table) else 'none'
        return dict(action=action, summary=None, sites=[], loaded=None, board_size_um=board_size_um)

    path = Path(text).resolve()
    if not path.is_file():
        raise FileNotFoundError(f'理论坐标 Excel 不存在：{path}')
    current_sha = sha256(path, stop)
    if (isinstance(stored, dict)
            and stored.get('path') and Path(stored['path']).resolve() == path
            and stored.get('sha256') == current_sha):
        has_rows = ledger.db.execute(
            "select 1 from sqlite_master where type='table' and name='theory_packages'"
        ).fetchone()
        if has_rows:
            return dict(
                action='keep',
                summary=stored,
                sites=read_unmeasured_theory_sites(ledger.db),
                loaded=None,
                board_size_um=board_size_um,
            )

    loaded = load_theory_coords_excel(path, stop=stop, progress=progress)
    measured = _extract_measured_positions(ledger.db)
    eff_board_sz = board_size_um
    if eff_board_sz is None:
        meta_part = {
            k: json.loads(v)
            for k, v in ledger.db.execute("select key, value from meta where key in ('nominal_geometry','server_info')")
        }
        eff_board_sz = _board_size_from_meta(meta_part)
    matched = match_theory_to_measured(loaded['records'], measured, board_size_um=eff_board_sz)
    summary = dict(
        path=loaded['path'],
        sha256=loaded['sha256'],
        count=len(loaded['records']),
        matched=len(matched['matched_theory_to_seq']),
        unmeasured=len(matched['unmeasured_records']),
        unmatched_measured=len(matched['unmatched_measured_seqs']),
        die_count=loaded.get('die_count', 0),
        quadrants=loaded.get('quadrants', []),
        panel_bounds_um=loaded.get('panel_bounds_um', [0.0, 0.0, 0.0, 0.0]),
        median_size_um=loaded.get('median_size_um', [0.0, 0.0]),
        tolerance_um=matched['tolerance_um'],
    )
    sites = [
        (str(r['package_id']), (float(r['package_x_um']), float(r['package_y_um'])))
        for r in matched['unmeasured_records']
    ]
    return dict(action='store', summary=summary, sites=sites, loaded=loaded, board_size_um=eff_board_sz)


def commit_run_theory_coords(ledger, plan):
    """Commit a previously prepared theoretical-coords plan into SQLite ledger."""
    if not isinstance(plan, dict):
        return None, []
    action = plan.get('action')
    if action == 'store' and plan.get('loaded') is not None:
        summary, unmeasured = store_theory_coords_in_ledger(
            ledger, plan['loaded'], board_size_um=plan.get('board_size_um'),
        )
        sites = [(str(r['package_id']), (float(r['package_x_um']), float(r['package_y_um']))) for r in unmeasured]
        return summary, sites
    if action == 'clear':
        clear_theory_coords_in_ledger(ledger)
        return None, []
    return plan.get('summary'), list(plan.get('sites') or ())


def resolve_run_theory_coords(ledger, theory_coords_arg, *, stop=None, progress=None, board_size_um=None):
    """Verify/sync theoretical coordinates for a run and return ``(meta_summary, unmeasured_sites)``."""
    plan = prepare_run_theory_coords(
        ledger, theory_coords_arg, stop=stop, progress=progress, board_size_um=board_size_um,
    )
    return commit_run_theory_coords(ledger, plan)
