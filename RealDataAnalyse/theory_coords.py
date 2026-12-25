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
import sqlite3
import threading

from .storage import dumps, sha256

THEORY_SHEET_NAME = 'PKG_Coords'
THEORY_REQUIRED_COLUMNS = ('package_id', 'package_x_um', 'package_y_um')
ALIGN_VERSION = 4
PLACEMENT_MODE_UNMEASURED_ALIGNED = 'unmeasured_aligned'
PLACEMENT_MODE_STRICT = 'strict_theory_coords'
PLACEMENT_MODE_WARPED = 'warped_fallback'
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
    return 0.0 if num == 0.0 else num


def _parse_xy_pair(val):
    """Safely parse a finite 2D coordinate ``(x, y)`` rejecting booleans, NaN/Inf, and normalizing ``-0.0``."""
    if not isinstance(val, (list, tuple)) or len(val) != 2:
        return None
    if isinstance(val[0], bool) or isinstance(val[1], bool):
        return None
    try:
        px = float(val[0])
        py = float(val[1])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(px) and math.isfinite(py)):
        return None
    return (0.0 if px == 0.0 else px, 0.0 if py == 0.0 else py)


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

    # Pass 2 (warp-assisted rescue): if a high-warp panel has small packages whose corner
    # shrinkage exceeds the initial tolerance, fit the smooth warp from Pass 1 matches and
    # rescue remaining unmatched sites without widening tolerance on unwarped grids.
    remaining_measured = [item for item in measured_items if int(item[0]) not in matched_seq_to_theory]
    if remaining_measured and len(matched_theory_to_seq) >= 6:
        remaining_theory = [rec for rec in theory_records if int(rec['idx']) not in matched_theory_to_seq]
        if remaining_theory:
            warp_models = _fit_panel_warp_models(theory_records, matched_theory_to_seq, measured_items)
            if warp_models is not None:
                w_grid = defaultdict(list)
                for rec in remaining_theory:
                    idx = int(rec['idx'])
                    wx, wy, _ = _predict_panel_warp(
                        warp_models, float(rec['package_x_um']), float(rec['package_y_um']),
                        int(rec.get('quadrant', 0) or 0),
                    )
                    w_grid[(math.floor(wx / cell_step), math.floor(wy / cell_step))].append((idx, wx, wy))
                rescue_cands = []
                for item in remaining_measured:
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
                            bucket = w_grid.get((gx + dx, gy + dy))
                            if not bucket:
                                continue
                            for tidx, wx, wy in bucket:
                                ddx = wx - px
                                ddy = wy - py
                                d2 = ddx * ddx + ddy * ddy
                                if d2 <= tol2:
                                    best_local.append((d2, tidx, seq))
                    if len(best_local) == 1:
                        rescue_cands.append(best_local[0])
                    elif best_local:
                        best_local.sort()
                        rescue_cands.extend(best_local[:4])
                rescue_cands.sort(key=lambda t: (t[0], t[1], t[2]))
                for _d2, tidx, seq in rescue_cands:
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


def _fit_group_warp(t_pts, m_pts):
    """Fit a safeguarded smooth displacement model D(tx, ty) = measured - theory (pure numpy).

    Hierarchy: identity ('raw') -> constant median shift ('shift') -> affine ('affine')
    -> 2nd-order quadratic ('quadratic'), with condition-number guards, 1-step IRLS outlier
    trimming, physical scale bounds, and safe per-point extrapolation limits.
    """
    import numpy as np

    n = len(t_pts)
    if n <= 0:
        return None
    T = np.asarray(t_pts, dtype=np.float64)
    M = np.asarray(m_pts, dtype=np.float64)
    D = M - T
    if not (np.all(np.isfinite(T)) and np.all(np.isfinite(D))):
        return None

    max_raw = float(np.max(np.abs(D)))
    if max_raw <= 1e-6:
        return dict(kind='raw', n=n, max_raw=max_raw, rms=0.0)

    med_d = np.median(D, axis=0)
    shift_res = np.linalg.norm(D - med_d, axis=1)
    shift_rms = float(np.sqrt(np.mean(shift_res ** 2)))
    shift_norm = float(np.linalg.norm(med_d))
    # Require >= 2 observations for a global shift so a single noisy/bad row cannot move the panel.
    use_shift = bool(
        n >= 2
        and shift_norm > 0.5
        and (
            shift_rms <= 0.35 * shift_norm
            or (n >= 4 and shift_norm >= 3.0 * shift_rms / math.sqrt(n))
        )
    )

    xmin, ymin = float(T[:, 0].min()), float(T[:, 1].min())
    xmax, ymax = float(T[:, 0].max()), float(T[:, 1].max())
    sx = xmax - xmin
    sy = ymax - ymin
    cx = 0.5 * (xmin + xmax)
    cy = 0.5 * (ymin + ymax)
    hx = 0.5 * sx if sx > 1.0 else 0.0
    hy = 0.5 * sy if sy > 1.0 else 0.0

    model = dict(
        kind='shift' if use_shift else 'raw',
        n=n,
        max_raw=max_raw,
        med_d=(float(med_d[0]), float(med_d[1])),
        use_shift=use_shift,
        cx=cx, cy=cy, hx=hx, hy=hy,
        aff_coef=None,
        quad_coef=None,
        rms=shift_rms if use_shift else float(np.sqrt(np.mean(np.sum(D * D, axis=1)))),
    )

    if n < 6 or hx <= 0.0 or hy <= 0.0:
        return model

    u = (T[:, 0] - cx) / hx
    v = (T[:, 1] - cy) / hy
    X_aff = np.column_stack([np.ones(n, dtype=np.float64), u, v])
    aff_ok = False
    c_aff = None
    try:
        if float(np.linalg.cond(X_aff)) < 1e3:
            c_aff, *_ = np.linalg.lstsq(X_aff, D, rcond=None)
            r_aff = np.linalg.norm(X_aff @ c_aff - D, axis=1)
            cand_inliers = r_aff <= max(5.0 * float(np.median(r_aff)), 2.0)
            min_aff_inliers = max(6, int(math.ceil(0.85 * n)))
            inliers_aff = np.ones(n, dtype=bool)
            if int(cand_inliers.sum()) >= min_aff_inliers and int(cand_inliers.sum()) < n:
                if float(np.linalg.cond(X_aff[cand_inliers])) < 1e3:
                    c_aff, *_ = np.linalg.lstsq(X_aff[cand_inliers], D[cand_inliers], rcond=None)
                    r_aff = np.linalg.norm(X_aff @ c_aff - D, axis=1)
                    inliers_aff = cand_inliers

            d_dx_x = float(c_aff[1, 0]) / hx
            d_dx_y = float(c_aff[2, 0]) / hy
            d_dy_x = float(c_aff[1, 1]) / hx
            d_dy_y = float(c_aff[2, 1]) / hy
            scale_x = math.hypot(1.0 + d_dx_x, d_dy_x)
            scale_y = math.hypot(d_dx_y, 1.0 + d_dy_y)
            shear = abs(d_dx_y + d_dy_x)
            # Compare affine RMS and shift RMS on the EXACT SAME inlier mask!
            med_inliers = np.median(D[inliers_aff], axis=0)
            shift_rms_inliers = float(np.sqrt(np.mean(np.linalg.norm(D[inliers_aff] - med_inliers, axis=1) ** 2)))
            aff_rms = float(np.sqrt(np.mean(r_aff[inliers_aff] ** 2)))

            if (0.95 <= scale_x <= 1.05 and 0.95 <= scale_y <= 1.05 and shear <= 0.05
                    and shift_rms_inliers > 1e-9
                    and aff_rms < 0.70 * shift_rms_inliers
                    and ((shift_rms_inliers - aff_rms) > 0.5 or aff_rms < 0.25 * shift_rms_inliers)):
                model['aff_coef'] = c_aff
                model['kind'] = 'affine'
                model['rms'] = aff_rms
                aff_ok = True
    except np.linalg.LinAlgError:
        c_aff = None

    if n < 20:
        return model

    X_quad = np.column_stack([np.ones(n, dtype=np.float64), u, v, u * u, u * v, v * v])
    try:
        if float(np.linalg.cond(X_quad)) >= 1e4:
            return model
        c_quad, *_ = np.linalg.lstsq(X_quad, D, rcond=None)
    except np.linalg.LinAlgError:
        return model

    r_quad = np.linalg.norm(X_quad @ c_quad - D, axis=1)
    cand_q = r_quad <= max(5.0 * float(np.median(r_quad)), 1.0)
    min_q_inliers = max(20, int(math.ceil(0.85 * n)))
    inliers_q = np.ones(n, dtype=bool)
    if int(cand_q.sum()) >= min_q_inliers and int(cand_q.sum()) < n:
        try:
            if float(np.linalg.cond(X_quad[cand_q])) < 1e4:
                c_quad, *_ = np.linalg.lstsq(X_quad[cand_q], D[cand_q], rcond=None)
                r_quad = np.linalg.norm(X_quad @ c_quad - D, axis=1)
                inliers_q = cand_q
        except np.linalg.LinAlgError:
            inliers_q = np.ones(n, dtype=bool)

    # Verify local Jacobian stays physically sane across all 4 domain corners (+/-1, +/-1).
    for cu, cv in ((-1.0, -1.0), (-1.0, 1.0), (1.0, -1.0), (1.0, 1.0)):
        ddx_x = float(c_quad[1, 0] + 2.0 * c_quad[3, 0] * cu + c_quad[4, 0] * cv) / hx
        ddx_y = float(c_quad[2, 0] + c_quad[4, 0] * cu + 2.0 * c_quad[5, 0] * cv) / hy
        ddy_x = float(c_quad[1, 1] + 2.0 * c_quad[3, 1] * cu + c_quad[4, 1] * cv) / hx
        ddy_y = float(c_quad[2, 1] + c_quad[4, 1] * cu + 2.0 * c_quad[5, 1] * cv) / hy
        q_sx = math.hypot(1.0 + ddx_x, ddy_x)
        q_sy = math.hypot(ddx_y, 1.0 + ddy_y)
        q_sh = abs(ddx_y + ddy_x)
        if not (0.90 <= q_sx <= 1.10 and 0.90 <= q_sy <= 1.10 and q_sh <= 0.10):
            return model

    # Compare quadratic RMS against the best lower-order baseline on the EXACT SAME inliers_q mask!
    quad_rms = float(np.sqrt(np.mean(r_quad[inliers_q] ** 2)))
    if aff_ok and model['aff_coef'] is not None:
        base_rms_q = float(np.sqrt(np.mean(np.linalg.norm(X_aff[inliers_q] @ model['aff_coef'] - D[inliers_q], axis=1) ** 2)))
    else:
        med_q = np.median(D[inliers_q], axis=0)
        base_rms_q = float(np.sqrt(np.mean(np.linalg.norm(D[inliers_q] - med_q, axis=1) ** 2)))

    if (base_rms_q > 1e-9
            and quad_rms < 0.75 * base_rms_q
            and quad_rms < 25.0
            and ((base_rms_q - quad_rms) > 0.05 or quad_rms < 0.25 * base_rms_q)):
        model['quad_coef'] = c_quad
        model['kind'] = 'quadratic'
        model['rms'] = quad_rms
    return model


def _eval_group_warp(model, tx, ty):
    """Evaluate a fitted group warp model at CAD origin ``(tx, ty)`` -> ``(px, py, source)``."""
    if model is None or model.get('kind') == 'raw':
        return float(tx), float(ty), 'raw'
    tx = float(tx)
    ty = float(ty)
    max_allowed = max(500.0, 3.0 * float(model['max_raw']) + 50.0)
    hx = float(model.get('hx', 0.0))
    hy = float(model.get('hy', 0.0))
    if hx > 0.0 and hy > 0.0:
        u = (tx - float(model['cx'])) / hx
        v = (ty - float(model['cy'])) / hy
        c_quad = model.get('quad_coef')
        if c_quad is not None and abs(u) <= 1.6 and abs(v) <= 1.6:
            dx = float(
                c_quad[0, 0] + c_quad[1, 0] * u + c_quad[2, 0] * v
                + c_quad[3, 0] * u * u + c_quad[4, 0] * u * v + c_quad[5, 0] * v * v
            )
            dy = float(
                c_quad[0, 1] + c_quad[1, 1] * u + c_quad[2, 1] * v
                + c_quad[3, 1] * u * u + c_quad[4, 1] * u * v + c_quad[5, 1] * v * v
            )
            if math.isfinite(dx) and math.isfinite(dy) and math.hypot(dx, dy) <= max_allowed:
                return tx + dx, ty + dy, 'quadratic'
        c_aff = model.get('aff_coef')
        if c_aff is not None and abs(u) <= 4.0 and abs(v) <= 4.0:
            dx = float(c_aff[0, 0] + c_aff[1, 0] * u + c_aff[2, 0] * v)
            dy = float(c_aff[0, 1] + c_aff[1, 1] * u + c_aff[2, 1] * v)
            if math.isfinite(dx) and math.isfinite(dy) and math.hypot(dx, dy) <= max_allowed:
                return tx + dx, ty + dy, 'affine'
    if model.get('use_shift'):
        dx, dy = model['med_d']
        return tx + dx, ty + dy, 'shift'
    return tx, ty, 'raw'


def _fit_panel_warp_models(theory_records, matched_theory_to_seq, measured_items):
    """Build per-quadrant and panel-wide warp models from matched ``(theory -> measured)`` pairs."""
    if not matched_theory_to_seq:
        return None
    meas_by_seq = {int(item[0]): (float(item[2]), float(item[3])) for item in measured_items}
    by_quad_t = defaultdict(list)
    by_quad_m = defaultdict(list)
    all_t = []
    all_m = []
    for rec in theory_records:
        seq = matched_theory_to_seq.get(int(rec['idx']))
        if seq is None or seq not in meas_by_seq:
            continue
        tx, ty = float(rec['package_x_um']), float(rec['package_y_um'])
        mx, my = meas_by_seq[seq]
        all_t.append((tx, ty))
        all_m.append((mx, my))
        q = int(rec.get('quadrant', 0) or 0)
        if q in (1, 2, 3, 4):
            by_quad_t[q].append((tx, ty))
            by_quad_m[q].append((mx, my))
    if not all_t:
        return None
    global_model = _fit_group_warp(all_t, all_m)
    quad_models = {}
    for q in (1, 2, 3, 4):
        if len(by_quad_t[q]) >= 6:
            qm = _fit_group_warp(by_quad_t[q], by_quad_m[q])
            if qm is not None:
                quad_models[q] = qm
    if global_model is None and not quad_models:
        return None
    return dict(global_model=global_model, quad_models=quad_models)


_WARP_RANK = {'raw': 0, 'shift': 1, 'affine': 2, 'quadratic': 3}


def _predict_panel_warp(warp_models, tx, ty, quadrant=0):
    if warp_models is None:
        return float(tx), float(ty), 'raw'
    qm = warp_models['quad_models'].get(int(quadrant or 0))
    gm = warp_models.get('global_model')
    if qm is not None:
        qpx, qpy, qsrc = _eval_group_warp(qm, tx, ty)
        if qsrc in ('quadratic', 'affine') or float(qm.get('max_raw', 0.0)) <= 1e-6:
            return qpx, qpy, qsrc
        if gm is not None:
            gpx, gpy, gsrc = _eval_group_warp(gm, tx, ty)
            if _WARP_RANK.get(gsrc, 0) > _WARP_RANK.get(qsrc, 0):
                return gpx, gpy, gsrc
        return qpx, qpy, qsrc
    return _eval_group_warp(gm, tx, ty)


def _extract_unmeasured_board_sites(db, measured_items, *, board_size_um=None):
    """Return unmeasured four-quadrant ``board_sites`` placements ``[(pkg, quad, x_um, y_um), ...]``.

    Prefers the exact ``placement_um`` column recorded by ``quadrants.py`` (V168+), and
    recovers exact placement from ``pkg_center_mm`` + verified median frame offset on
    legacy pre-V168 ledgers.
    """
    if db is None:
        return []
    try:
        has_table = db.execute(
            "select 1 from sqlite_master where type='table' and name='board_sites'"
        ).fetchone()
        if not has_table:
            return []

        cols = {str(r[1]).lower() for r in db.execute('pragma table_info(board_sites)').fetchall()}
        has_placement_col = 'placement_um' in cols
        meas_by_pkg = {str(item[1]): (float(item[2]), float(item[3])) for item in measured_items}

        if has_placement_col:
            rows = db.execute(
                'select package, quadrant, pkg_center_mm, placement_um from board_sites'
            ).fetchall()
        else:
            rows = [
                (pkg, q, ctr, None)
                for pkg, q, ctr in db.execute('select package, quadrant, pkg_center_mm from board_sites').fetchall()
            ]
    except sqlite3.Error:
        return []
    if not rows:
        return []

    # Fast path: placement_um column is populated directly.
    direct_unmeasured = []
    missing_placement_rows = []
    frame_mismatch = False
    for pkg, q, ctr_s, place_s in rows:
        pkg_s = str(pkg)
        q_i = int(q or 0)
        if place_s:
            try:
                pos = _parse_xy_pair(json.loads(place_s))
                if pos is not None:
                    px, py = pos
                    mpos = meas_by_pkg.get(pkg_s)
                    if mpos is not None:
                        if math.hypot(px - mpos[0], py - mpos[1]) > 1.0:
                            frame_mismatch = True
                    else:
                        direct_unmeasured.append((pkg_s, q_i, px, py))
                    continue
            except (TypeError, ValueError):
                pass
        missing_placement_rows.append((pkg_s, q_i, ctr_s))

    if frame_mismatch:
        return []
    if not missing_placement_rows:
        return direct_unmeasured

    # Legacy recovery path (pre-V168 board_sites without placement_um):
    # derive exact paired frame offset between pkg_center_mm*1000 and measured position_um
    # (any constant half-board shift cancels algebraically, so board_size_um is not required).
    parsed_centers = []
    paired_offsets = []
    for pkg, q, ctr_s, _ in rows:
        if not ctr_s:
            continue
        try:
            ctr = json.loads(ctr_s)
            if not (isinstance(ctr, (list, tuple)) and len(ctr) == 2):
                continue
            rx = float(ctr[0]) * 1000.0
            ry = float(ctr[1]) * 1000.0
            if not (math.isfinite(rx) and math.isfinite(ry)):
                continue
        except (TypeError, ValueError):
            continue
        pkg_s = str(pkg)
        q_i = int(q or 0)
        parsed_centers.append((pkg_s, q_i, rx, ry))
        mpos = meas_by_pkg.get(pkg_s)
        if mpos is not None:
            paired_offsets.append((mpos[0] - rx, mpos[1] - ry))

    if not paired_offsets:
        return direct_unmeasured
    xs_sorted = sorted(dx for dx, _ in paired_offsets)
    ys_sorted = sorted(dy for _, dy in paired_offsets)
    ox = xs_sorted[len(xs_sorted) // 2]
    oy = ys_sorted[len(ys_sorted) // 2]
    max_res = max(math.hypot(dx - ox, dy - oy) for dx, dy in paired_offsets)
    if max_res > 1.0:
        # Inconsistent center-to-origin relationship; defer to fitted panel warp instead.
        return direct_unmeasured

    seen = {item[0] for item in direct_unmeasured}
    for pkg_s, q_i, rx, ry in parsed_centers:
        if pkg_s not in meas_by_pkg and pkg_s not in seen:
            seen.add(pkg_s)
            direct_unmeasured.append((pkg_s, q_i, rx + ox, ry + oy))
    return direct_unmeasured


def align_unmeasured_theory_positions(
    db, theory_records, matched_theory_to_seq, measured_items, *, board_size_um=None, tolerance_um=None,
):
    """Align theoretical CAD coordinates into the measured panel's coordinate frame.

    Returns ``(placements_by_idx, align_summary)`` where ``placements_by_idx`` maps
    ``int(idx) -> (place_x_um, place_y_um, align_source)`` for EVERY record in
    ``theory_records``:
      - Matched measured sites record their matched measured ``position_um`` (``'measured'``).
      - Unmeasured sites prefer:
          1. Exact machine-registered ``board_sites`` placement (``'board_sites'``) in
             four-quadrant datasets (0.000 um jump against measured neighbors),
          2. Safeguarded per-quadrant / global smooth warp fitted from matched pairs
             (``'quadratic'`` / ``'affine'`` / ``'shift'``),
          3. Raw CAD ``(package_x_um, package_y_um)`` (``'raw'``) when unwarped or no matches.
    """
    meas_by_seq = {int(item[0]): (float(item[2]), float(item[3])) for item in measured_items}
    tol = float(tolerance_um) if (tolerance_um is not None and tolerance_um > 0) else _infer_match_tolerance(
        theory_records, board_size_um=board_size_um,
    )
    tol2 = tol * tol
    cell_step = max(tol, 1.0)

    warp_models = _fit_panel_warp_models(theory_records, matched_theory_to_seq, measured_items)

    placements = {}
    unmeasured_preds = []  # (idx, quad, tx, ty, pred_x, pred_y, warp_src)
    for rec in theory_records:
        idx = int(rec['idx'])
        tx = float(rec['package_x_um'])
        ty = float(rec['package_y_um'])
        seq = matched_theory_to_seq.get(idx)
        if seq is not None and seq in meas_by_seq:
            mx, my = meas_by_seq[seq]
            placements[idx] = (mx, my, 'measured')
            continue
        q = int(rec.get('quadrant', 0) or 0)
        wx, wy, wsrc = _predict_panel_warp(warp_models, tx, ty, quadrant=q)
        placements[idx] = (wx, wy, wsrc)
        unmeasured_preds.append((idx, q, tx, ty, wx, wy, wsrc))

    # Tier 1: match unmeasured sites to exact machine-registered board_sites (four-quadrant mode).
    bs_unmeasured = _extract_unmeasured_board_sites(db, measured_items, board_size_um=board_size_um) if unmeasured_preds else []
    if bs_unmeasured:
        bs_grid = defaultdict(list)
        for bidx, (_pkg, bq, bx, by) in enumerate(bs_unmeasured):
            bs_grid[(math.floor(bx / cell_step), math.floor(by / cell_step))].append((bidx, bq, bx, by))
        cands = []
        for idx, tq, _tx, _ty, wx, wy, _wsrc in unmeasured_preds:
            gx = math.floor(wx / cell_step)
            gy = math.floor(wy / cell_step)
            best_local = []
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    bucket = bs_grid.get((gx + dx, gy + dy))
                    if not bucket:
                        continue
                    for bidx, bq, bx, by in bucket:
                        if tq in (1, 2, 3, 4) and bq in (1, 2, 3, 4) and bq != tq:
                            continue
                        ddx = bx - wx
                        ddy = by - wy
                        d2 = ddx * ddx + ddy * ddy
                        if d2 <= tol2:
                            best_local.append((d2, idx, bidx, bx, by))
            if len(best_local) == 1:
                cands.append(best_local[0])
            elif best_local:
                best_local.sort()
                cands.extend(best_local[:4])
        cands.sort(key=lambda t: (t[0], t[1], t[2]))
        used_t = set()
        used_b = set()
        for _d2, tidx, bidx, bx, by in cands:
            if tidx in used_t or bidx in used_b:
                continue
            used_t.add(tidx)
            used_b.add(bidx)
            placements[tidx] = (bx, by, 'board_sites')

    counts = defaultdict(int)
    max_correction_um = 0.0
    for rec in theory_records:
        idx = int(rec['idx'])
        if idx in matched_theory_to_seq:
            continue
        px, py, src = placements[idx]
        counts[src] += 1
        corr = math.hypot(px - float(rec['package_x_um']), py - float(rec['package_y_um']))
        if corr > max_correction_um:
            max_correction_um = corr

    max_model_rms = 0.0
    if warp_models is not None:
        qms = warp_models.get('quad_models') or {}
        if qms:
            for qm in qms.values():
                max_model_rms = max(max_model_rms, float(qm.get('rms', 0.0)))
        else:
            gm = warp_models.get('global_model')
            if gm is not None:
                max_model_rms = max(max_model_rms, float(gm.get('rms', 0.0)))

    align_summary = dict(
        board_sites_count=int(counts['board_sites']),
        quadratic_count=int(counts['quadratic']),
        affine_count=int(counts['affine']),
        shift_count=int(counts['shift']),
        raw_count=int(counts['raw']),
        max_correction_um=round(max_correction_um, 4),
        model_rms_um=round(max_model_rms, 4),
    )
    return placements, align_summary


def format_alignment_note(meta_summary):
    """Return a concise Chinese log suffix describing coordinate placement/alignment, or ''."""
    if not isinstance(meta_summary, dict):
        return ''
    info = meta_summary.get('align_summary')
    if not isinstance(info, dict):
        return ''
    mode = info.get('mode') or meta_summary.get('placement_mode')
    if mode == PLACEMENT_MODE_STRICT:
        snapped = int(info.get('snapped_measured_count') or 0)
        matched_cnt = int(meta_summary.get('matched') or info.get('matched_exact_count') or 0)
        max_snap = float(info.get('max_measured_snap_um') or info.get('max_correction_um') or 0.0)
        if matched_cnt == 0 and snapped == 0:
            return '（理论坐标 Excel 与实测封装 0 匹配，仅无量测理论位按 Excel 坐标摆放）'
        if snapped > 0 and max_snap > 0.01:
            return f'（沿用旧任务理论坐标模式：已校正 {snapped} 颗封装原点，最大偏差 {max_snap:.2f} μm）'
        return '（沿用旧任务理论坐标模式）'
    max_corr = float(info.get('max_correction_um') or 0.0)
    parts = []
    if info.get('board_sites_count'):
        parts.append(f'四象限实测网格精确对齐 {int(info["board_sites_count"])} 颗')
    fit_cnt = int(info.get('quadratic_count') or 0) + int(info.get('affine_count') or 0) + int(info.get('shift_count') or 0)
    if fit_cnt:
        parts.append(f'形变/平移对齐 {fit_cnt} 颗')
    if not parts or max_corr <= 0.01:
        return ''
    return f'（有量测封装保持原实测位置不变，无量测封装已对齐至实测大板坐标系：{"、".join(parts)}，最大位移 {max_corr:.2f} μm）'


def _ledger_has_computed_or_sealed(ledger):
    """Return True if the ledger already has sealed segments or any non-pending package."""
    if ledger.get('sealed_segments'):
        return True
    try:
        row = ledger.db.execute("select 1 from packages where state != 'pending' limit 1").fetchone()
        return bool(row)
    except sqlite3.Error:
        return False


def _extract_measured_positions(db, *, prefer_original=True):
    items = []
    for seq, pkg, raw_payload in db.execute('select seq, package, payload from packages order by seq'):
        if not raw_payload:
            continue
        try:
            payload = json.loads(raw_payload)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        pos = _parse_xy_pair(payload.get('measured_position_um')) if prefer_original else None
        if pos is None:
            pos = _parse_xy_pair(payload.get('position_um'))
        if pos is not None:
            items.append((int(seq), str(pkg), pos[0], pos[1]))
    return items


def _compute_strict_placements(records, matched_theory_to_seq, measured_items):
    """Build strict PKG_Coords Excel placements for ALL theoretical sites & matched measured packages.

    Pure / read-only: does not mutate the database.
    Returns ``(placements_by_idx, align_summary, seq_to_theory_xy)``.
    """
    meas_by_seq = {int(item[0]): (float(item[2]), float(item[3])) for item in measured_items}
    placements = {}
    seq_to_theory_xy = {}
    max_measured_snap_um = 0.0
    snapped_measured_count = 0

    for rec in records:
        r_idx = int(rec['idx'])
        tx = float(rec['package_x_um'])
        ty = float(rec['package_y_um'])
        tx = 0.0 if tx == 0.0 else tx
        ty = 0.0 if ty == 0.0 else ty
        placements[r_idx] = (tx, ty, 'theory_excel')
        seq = matched_theory_to_seq.get(r_idx)
        if seq is not None:
            seq_i = int(seq)
            seq_to_theory_xy[seq_i] = (tx, ty)
            mpos = meas_by_seq.get(seq_i)
            if mpos is not None:
                dist_um = math.hypot(tx - mpos[0], ty - mpos[1])
                if dist_um > max_measured_snap_um:
                    max_measured_snap_um = dist_um
                if dist_um > 1e-6:
                    snapped_measured_count += 1

    unmeasured_exact_count = len(records) - len(matched_theory_to_seq)
    align_summary = dict(
        mode=PLACEMENT_MODE_STRICT,
        snapped_measured_count=int(snapped_measured_count),
        matched_exact_count=int(len(matched_theory_to_seq)),
        unmeasured_exact_count=int(unmeasured_exact_count),
        max_measured_snap_um=round(max_measured_snap_um, 4),
        board_sites_count=0,
        quadratic_count=0,
        affine_count=0,
        shift_count=0,
        raw_count=int(unmeasured_exact_count),
        max_correction_um=round(max_measured_snap_um, 4),
        model_rms_um=0.0,
    )
    return placements, align_summary, seq_to_theory_xy


def _apply_measured_snap_updates_in_tx(db, seq_to_theory_xy):
    """Atomically snap matched measured ``packages.payload['position_um']`` to strict Excel coords.

    Must be invoked inside an active SQLite transaction. Preserves each package's original machine
    origin under ``measured_position_um`` (leaving local ``dies`` offsets untouched) and restores
    any previously-snapped package that is no longer matched in ``seq_to_theory_xy``.
    """
    updates = []
    for seq, raw_payload in db.execute('select seq, payload from packages order by seq').fetchall():
        if not raw_payload:
            continue
        try:
            payload = json.loads(raw_payload)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        seq_i = int(seq)
        cur_xy = _parse_xy_pair(payload.get('position_um'))
        if seq_i in seq_to_theory_xy:
            new_xy = _parse_xy_pair(seq_to_theory_xy[seq_i])
            if new_xy is None:
                continue
            new_pos = [new_xy[0], new_xy[1]]
            orig_xy = _parse_xy_pair(payload.get('measured_position_um'))
            if orig_xy is None:
                orig_xy = cur_xy
            orig_pos = [orig_xy[0], orig_xy[1]] if orig_xy is not None else None
            changed = False
            if orig_pos is not None and (
                abs(new_pos[0] - orig_pos[0]) > 1e-9 or abs(new_pos[1] - orig_pos[1]) > 1e-9
            ):
                if payload.get('measured_position_um') != orig_pos:
                    payload['measured_position_um'] = orig_pos
                    changed = True
            elif 'measured_position_um' in payload:
                payload.pop('measured_position_um', None)
                changed = True
            if cur_xy is None or abs(cur_xy[0] - new_pos[0]) > 1e-12 or abs(cur_xy[1] - new_pos[1]) > 1e-12:
                payload['position_um'] = new_pos
                changed = True
            if changed:
                updates.append((dumps(payload), seq_i))
        elif 'measured_position_um' in payload:
            orig_xy = _parse_xy_pair(payload.pop('measured_position_um'))
            if orig_xy is not None:
                payload['position_um'] = [orig_xy[0], orig_xy[1]]
            updates.append((dumps(payload), seq_i))
    if updates:
        db.executemany('update packages set payload=? where seq=?', updates)
    return len(updates)


def _restore_measured_positions_in_tx(db):
    """Restore ``position_um`` from ``measured_position_um`` for all packages inside an active tx."""
    updates = []
    for seq, raw_payload in db.execute(
        "select seq, payload from packages where instr(payload, 'measured_position_um') > 0 order by seq"
    ).fetchall():
        if not raw_payload:
            continue
        try:
            payload = json.loads(raw_payload)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and 'measured_position_um' in payload:
            orig_xy = _parse_xy_pair(payload.pop('measured_position_um'))
            if orig_xy is not None:
                payload['position_um'] = [orig_xy[0], orig_xy[1]]
            updates.append((dumps(payload), int(seq)))
    if updates:
        db.executemany('update packages set payload=? where seq=?', updates)
    return len(updates)


def _ledger_has_snapped_measured(db):
    try:
        return bool(
            db.execute("select 1 from packages where instr(payload, 'measured_position_um') > 0 limit 1").fetchone()
        )
    except sqlite3.Error:
        return False


def _decide_run_placement(
    ledger,
    records,
    matched_theory_to_seq,
    measured_anchor,
    *,
    is_supplement=False,
    allow_snap_when_computed=False,
    board_size_um=None,
    tolerance_um=None,
):
    """Keep all measured packages strictly untouched and align ONLY unmeasured sites to the measured panel frame.

    Pure / read-only: returns
        ``(placements, align_summary, placement_mode, snap_measured, seq_to_theory_xy, restore_measured)``.

    - Fresh / unstarted runs (including upgrading unstarted V169 ledgers): if any package carries
      legacy V169 ``measured_position_um``, schedules atomic restoration back to its original
      untouched measured coordinates (``restore_measured=True``) and aligns only unmeasured sites
      via ``align_unmeasured_theory_positions()`` (``board_sites`` -> ``quadratic``/``affine``/``shift`` -> ``raw``).
    - Mid-run resume of a V169 ledger that already sealed strict-snapped segments: preserves the
      already-sealed coordinate frame so segments never split mid-panel, and emits a warning.
    - Supplement Mode: never mutates measured packages; aligns theory preview against current positions.
    """
    has_snapped = _ledger_has_snapped_measured(ledger.db)
    if is_supplement:
        measured_cur = _extract_measured_positions(ledger.db, prefer_original=False)
        placements, align_summary = align_unmeasured_theory_positions(
            ledger.db, records, matched_theory_to_seq, measured_cur,
            board_size_um=board_size_um, tolerance_um=tolerance_um,
        )
        align_summary = dict(align_summary, mode=PLACEMENT_MODE_UNMEASURED_ALIGNED)
        return placements, align_summary, PLACEMENT_MODE_UNMEASURED_ALIGNED, False, None, False

    if (not allow_snap_when_computed) and _ledger_has_computed_or_sealed(ledger) and has_snapped:
        # Mid-run resume of a V169 task whose already-sealed segments used strict Excel coords:
        # keep remaining pending packages consistent with already-sealed segments!
        placements, align_summary, _ = _compute_strict_placements(
            records, matched_theory_to_seq, measured_anchor,
        )
        align_summary = dict(
            align_summary,
            mode=PLACEMENT_MODE_STRICT,
            warning=(
                '检测到该任务已有 V169 理论坐标封存分段，继续运行将沿用已封存分段坐标系以防前后错位；'
                '如需保持有量测封装原实测坐标不变并仅对齐无量测封装，请新建任务'
            ),
        )
        return placements, align_summary, PLACEMENT_MODE_STRICT, False, None, False

    # Default V171 behavior: NEVER move measured packages!
    # If upgrading an unstarted V169 ledger (or full-panel LayerRunner/RigidRunner re-run),
    # restore original measured positions from measured_position_um first.
    restore_measured = bool(has_snapped)
    ref_measured = measured_anchor if restore_measured else _extract_measured_positions(ledger.db, prefer_original=False)
    placements, align_summary = align_unmeasured_theory_positions(
        ledger.db, records, matched_theory_to_seq, ref_measured,
        board_size_um=board_size_um, tolerance_um=tolerance_um,
    )
    align_summary = dict(align_summary, mode=PLACEMENT_MODE_UNMEASURED_ALIGNED)
    if restore_measured:
        align_summary['restored_v169_measured'] = True
    return placements, align_summary, PLACEMENT_MODE_UNMEASURED_ALIGNED, False, None, restore_measured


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
            matched_seq integer,
            place_x_um real,
            place_y_um real,
            align_source text
        )
    ''')
    existing_cols = {str(r[1]).lower() for r in db.execute('pragma table_info(theory_packages)').fetchall()}
    if 'place_x_um' not in existing_cols:
        db.execute('alter table theory_packages add column place_x_um real')
    if 'place_y_um' not in existing_cols:
        db.execute('alter table theory_packages add column place_y_um real')
    if 'align_source' not in existing_cols:
        db.execute('alter table theory_packages add column align_source text')
    db.execute('create index if not exists theory_matched_seq on theory_packages(matched_seq)')


def _load_records_from_ledger(db):
    """Reconstruct theoretical record dicts from an existing ``theory_packages`` table."""
    has_table = db.execute(
        "select 1 from sqlite_master where type='table' and name='theory_packages'"
    ).fetchone()
    if not has_table:
        return []
    out = []
    for row in db.execute(
        'select idx,package_id,quadrant,row,col,quad_row,quad_col,'
        'package_x_um,package_y_um,center_x_um,center_y_um,width_um,height_um,'
        'is_pkg_ref,die_count from theory_packages order by idx'
    ):
        pxy = _parse_xy_pair((row[7], row[8]))
        if pxy is None:
            continue
        w_val = float(row[11] or 0.0) if (row[11] is not None and math.isfinite(float(row[11]))) else 0.0
        h_val = float(row[12] or 0.0) if (row[12] is not None and math.isfinite(float(row[12]))) else 0.0
        cxy = _parse_xy_pair((row[9], row[10]))
        if cxy is None:
            cxy = (pxy[0] + 0.5 * w_val, pxy[1] + 0.5 * h_val)
        out.append(dict(
            idx=int(row[0]),
            package_id=str(row[1]),
            quadrant=int(row[2] or 0),
            row=int(row[3] or 0),
            col=int(row[4] or 0),
            quad_row=int(row[5] or 0),
            quad_col=int(row[6] or 0),
            package_x_um=pxy[0],
            package_y_um=pxy[1],
            center_x_um=cxy[0],
            center_y_um=cxy[1],
            width_um=w_val,
            height_um=h_val,
            is_pkg_ref=int(row[13] or 0),
            die_count=int(row[14] or 0),
        ))
    return out


def _build_theory_rows(records, matched_t2s, placements):
    rows = []
    for r in records:
        r_idx = int(r['idx'])
        px_align, py_align, asrc = placements.get(r_idx, (float(r['package_x_um']), float(r['package_y_um']), 'raw'))
        rows.append((
            r_idx,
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
            matched_t2s.get(r_idx),
            float(px_align),
            float(py_align),
            str(asrc),
        ))
    return rows


def store_theory_coords_in_ledger(ledger, loaded, *, board_size_um=None, snap_measured=False):
    """Persist theoretical package sites and measured-site matching into SQLite ledger.

    Default (V171, ``snap_measured=False``): measured ``packages.payload['position_um']`` is
    NEVER modified (if an older V169 ledger carried ``measured_position_um``, original measured
    positions are restored cleanly when safe), and ONLY unmeasured theoretical sites (``G_ORIGINAL``)
    are displaced into the measured panel coordinate frame via ``align_unmeasured_theory_positions()``
    (``board_sites`` -> safeguarded per-quadrant/global ``quadratic``/``affine``/``shift`` -> ``raw``).

    Returns the compact metadata dict saved under ``meta['theory_coords']`` along with
    the list of unmeasured site records (each enriched with ``place_x_um``,
    ``place_y_um``, ``align_source``).
    """
    db = ledger.db
    ensure_theory_table(db)
    measured_anchor = _extract_measured_positions(db, prefer_original=True)
    if board_size_um is None:
        meta_part = {
            k: json.loads(v)
            for k, v in db.execute("select key, value from meta where key in ('nominal_geometry','server_info')")
        }
        board_size_um = _board_size_from_meta(meta_part)
    records = loaded['records']
    matched = match_theory_to_measured(records, measured_anchor, board_size_um=board_size_um)
    t2s = matched['matched_theory_to_seq']
    restore_measured = False
    if snap_measured:
        placements, align_summary, seq_to_theory_xy = _compute_strict_placements(records, t2s, measured_anchor)
        placement_mode = PLACEMENT_MODE_STRICT
    else:
        has_snapped = _ledger_has_snapped_measured(db)
        restore_measured = bool(has_snapped and not _ledger_has_computed_or_sealed(ledger))
        ref_measured = measured_anchor if restore_measured else _extract_measured_positions(db, prefer_original=False)
        placements, align_summary = align_unmeasured_theory_positions(
            db, records, t2s, ref_measured, board_size_um=board_size_um, tolerance_um=matched['tolerance_um'],
        )
        align_summary = dict(align_summary, mode=PLACEMENT_MODE_UNMEASURED_ALIGNED)
        seq_to_theory_xy = None
        placement_mode = PLACEMENT_MODE_UNMEASURED_ALIGNED

    rows = _build_theory_rows(records, t2s, placements)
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
        align_version=ALIGN_VERSION,
        placement_mode=placement_mode,
        align_summary=align_summary,
    )
    with db:
        if restore_measured:
            _restore_measured_positions_in_tx(db)
        elif snap_measured and seq_to_theory_xy is not None:
            _apply_measured_snap_updates_in_tx(db, seq_to_theory_xy)
        db.execute('delete from theory_packages')
        db.executemany(
            'insert into theory_packages('
            'idx,package_id,quadrant,row,col,quad_row,quad_col,'
            'package_x_um,package_y_um,center_x_um,center_y_um,width_um,height_um,'
            'is_pkg_ref,die_count,matched_seq,place_x_um,place_y_um,align_source) '
            'values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            rows,
        )
        db.execute('insert or replace into meta values(?,?)', ('theory_coords', dumps(summary)))
    unmeasured_enriched = []
    for r in matched['unmeasured_records']:
        r_idx = int(r['idx'])
        px_align, py_align, asrc = placements.get(r_idx, (float(r['package_x_um']), float(r['package_y_um']), 'raw'))
        unmeasured_enriched.append(dict(r, place_x_um=px_align, place_y_um=py_align, align_source=asrc))
    return summary, unmeasured_enriched


def read_unmeasured_theory_sites(db):
    """Return ``[(package_id, (place_x_um, place_y_um)), ...]`` for unmeasured theoretical sites."""
    has_table = db.execute(
        "select 1 from sqlite_master where type='table' and name='theory_packages'"
    ).fetchone()
    if not has_table:
        return []
    cols = {str(r[1]).lower() for r in db.execute('pragma table_info(theory_packages)').fetchall()}
    if 'place_x_um' in cols and 'place_y_um' in cols:
        sql = (
            'select package_id, coalesce(place_x_um, package_x_um), coalesce(place_y_um, package_y_um) '
            'from theory_packages where matched_seq is null order by idx'
        )
    else:
        sql = (
            'select package_id, package_x_um, package_y_um '
            'from theory_packages where matched_seq is null order by idx'
        )
    return [
        (str(pkg_id), (float(px), float(py)))
        for pkg_id, px, py in db.execute(sql)
    ]


def clear_theory_coords_in_ledger(ledger, *, restore_measured=True):
    """Remove persisted theoretical coordinates from SQLite ledger when explicitly cleared."""
    db = ledger.db
    has_table = db.execute(
        "select 1 from sqlite_master where type='table' and name='theory_packages'"
    ).fetchone()
    with db:
        if restore_measured:
            _restore_measured_positions_in_tx(db)
        if has_table:
            db.execute('delete from theory_packages')
        db.execute("delete from meta where key='theory_coords'")


def _build_realign_plan(ledger, stored, *, board_size_um=None, is_supplement=False, allow_snap_when_computed=False):
    """Read-only upgrade of a stored theory_packages table into V171 unmeasured-only alignment."""
    records = _load_records_from_ledger(ledger.db)
    if not records:
        return dict(action='keep', summary=stored, sites=[], loaded=None, board_size_um=board_size_um)
    measured_anchor = _extract_measured_positions(ledger.db, prefer_original=True)
    eff_board_sz = board_size_um
    if eff_board_sz is None:
        meta_part = {
            k: json.loads(v)
            for k, v in ledger.db.execute("select key, value from meta where key in ('nominal_geometry','server_info')")
        }
        eff_board_sz = _board_size_from_meta(meta_part)
    matched = match_theory_to_measured(records, measured_anchor, board_size_um=eff_board_sz)
    t2s = matched['matched_theory_to_seq']
    placements, align_summary, placement_mode, snap_measured, seq_to_theory_xy, restore_measured = _decide_run_placement(
        ledger, records, t2s, measured_anchor,
        is_supplement=is_supplement,
        allow_snap_when_computed=allow_snap_when_computed,
        board_size_um=eff_board_sz,
        tolerance_um=matched['tolerance_um'],
    )
    summary = dict(
        stored,
        count=len(records),
        matched=len(t2s),
        unmeasured=len(matched['unmeasured_records']),
        unmatched_measured=len(matched['unmatched_measured_seqs']),
        tolerance_um=matched['tolerance_um'],
        align_version=ALIGN_VERSION,
        placement_mode=placement_mode,
        align_summary=align_summary,
    )
    sites = []
    for r in matched['unmeasured_records']:
        px_align, py_align, _ = placements.get(int(r['idx']), (float(r['package_x_um']), float(r['package_y_um']), 'raw'))
        sites.append((str(r['package_id']), (float(px_align), float(py_align))))
    return dict(
        action='realign',
        summary=summary,
        sites=sites,
        loaded=None,
        board_size_um=eff_board_sz,
        matched_t2s=t2s,
        placements=placements,
        snap_measured=snap_measured,
        placement_mode=placement_mode,
        seq_to_theory_xy=seq_to_theory_xy,
        restore_measured=restore_measured,
    )


def _stored_needs_realign(ledger, stored, *, is_supplement=False, allow_snap_when_computed=False):
    try:
        stored_ver = int(stored.get('align_version') or 0)
    except (TypeError, ValueError):
        return True
    if stored_ver != ALIGN_VERSION:
        return True
    if (not is_supplement) and (allow_snap_when_computed or not _ledger_has_computed_or_sealed(ledger)):
        if _ledger_has_snapped_measured(ledger.db):
            return True
    return False


def prepare_run_theory_coords(
    ledger,
    theory_coords_arg,
    *,
    stop=None,
    progress=None,
    board_size_um=None,
    is_supplement=False,
    allow_snap_when_computed=False,
):
    """Read-only validation and matching of theoretical coordinates prior to ledger mutation.

    Returns a plan dict ``{action, summary, sites, loaded, board_size_um, ...}`` that can be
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
        has_rows = bool(
            ledger.db.execute(
                "select 1 from sqlite_master where type='table' and name='theory_packages'"
            ).fetchone()
            and ledger.db.execute('select 1 from theory_packages limit 1').fetchone()
        )
        if has_rows:
            if _stored_needs_realign(
                ledger, stored, is_supplement=is_supplement, allow_snap_when_computed=allow_snap_when_computed,
            ):
                return _build_realign_plan(
                    ledger, stored, board_size_um=board_size_um,
                    is_supplement=is_supplement, allow_snap_when_computed=allow_snap_when_computed,
                )
            return dict(
                action='keep',
                summary=stored,
                sites=read_unmeasured_theory_sites(ledger.db),
                loaded=None,
                board_size_um=board_size_um,
            )
        # Empty theory_packages table with valid path/sha256: fall through to reload from Excel.
        theory_coords_arg = str(path)

    text = str(theory_coords_arg).strip()
    if not text:
        has_table = bool(
            ledger.db.execute(
                "select 1 from sqlite_master where type='table' and name='theory_packages'"
            ).fetchone()
            and ledger.db.execute('select 1 from theory_packages limit 1').fetchone()
        )
        has_snapped = bool(
            ledger.db.execute(
                "select 1 from packages where instr(payload, 'measured_position_um') > 0 limit 1"
            ).fetchone()
        )
        action = 'clear' if (stored is not None or has_table or has_snapped) else 'none'
        restore_measured = (not is_supplement) and (
            allow_snap_when_computed or not _ledger_has_computed_or_sealed(ledger)
        )
        return dict(
            action=action, summary=None, sites=[], loaded=None,
            board_size_um=board_size_um, restore_measured=restore_measured,
        )

    path = Path(text).resolve()
    if not path.is_file():
        raise FileNotFoundError(f'理论坐标 Excel 不存在：{path}')
    current_sha = sha256(path, stop)
    if (isinstance(stored, dict)
            and stored.get('path') and Path(stored['path']).resolve() == path
            and stored.get('sha256') == current_sha):
        has_rows = bool(
            ledger.db.execute(
                "select 1 from sqlite_master where type='table' and name='theory_packages'"
            ).fetchone()
            and ledger.db.execute('select 1 from theory_packages limit 1').fetchone()
        )
        if has_rows:
            if _stored_needs_realign(
                ledger, stored, is_supplement=is_supplement, allow_snap_when_computed=allow_snap_when_computed,
            ):
                return _build_realign_plan(
                    ledger, stored, board_size_um=board_size_um,
                    is_supplement=is_supplement, allow_snap_when_computed=allow_snap_when_computed,
                )
            return dict(
                action='keep',
                summary=stored,
                sites=read_unmeasured_theory_sites(ledger.db),
                loaded=None,
                board_size_um=board_size_um,
            )

    loaded = load_theory_coords_excel(path, stop=stop, progress=progress)
    measured_anchor = _extract_measured_positions(ledger.db, prefer_original=True)
    eff_board_sz = board_size_um
    if eff_board_sz is None:
        meta_part = {
            k: json.loads(v)
            for k, v in ledger.db.execute("select key, value from meta where key in ('nominal_geometry','server_info')")
        }
        eff_board_sz = _board_size_from_meta(meta_part)
    matched = match_theory_to_measured(loaded['records'], measured_anchor, board_size_um=eff_board_sz)
    t2s = matched['matched_theory_to_seq']
    placements, align_summary, placement_mode, snap_measured, seq_to_theory_xy, restore_measured = _decide_run_placement(
        ledger, loaded['records'], t2s, measured_anchor,
        is_supplement=is_supplement,
        allow_snap_when_computed=allow_snap_when_computed,
        board_size_um=eff_board_sz,
        tolerance_um=matched['tolerance_um'],
    )
    summary = dict(
        path=loaded['path'],
        sha256=loaded['sha256'],
        count=len(loaded['records']),
        matched=len(t2s),
        unmeasured=len(matched['unmeasured_records']),
        unmatched_measured=len(matched['unmatched_measured_seqs']),
        die_count=loaded.get('die_count', 0),
        quadrants=loaded.get('quadrants', []),
        panel_bounds_um=loaded.get('panel_bounds_um', [0.0, 0.0, 0.0, 0.0]),
        median_size_um=loaded.get('median_size_um', [0.0, 0.0]),
        tolerance_um=matched['tolerance_um'],
        align_version=ALIGN_VERSION,
        placement_mode=placement_mode,
        align_summary=align_summary,
    )
    sites = []
    for r in matched['unmeasured_records']:
        px_align, py_align, _ = placements.get(int(r['idx']), (float(r['package_x_um']), float(r['package_y_um']), 'raw'))
        sites.append((str(r['package_id']), (float(px_align), float(py_align))))
    return dict(
        action='store',
        summary=summary,
        sites=sites,
        loaded=loaded,
        board_size_um=eff_board_sz,
        matched_t2s=t2s,
        placements=placements,
        snap_measured=snap_measured,
        placement_mode=placement_mode,
        seq_to_theory_xy=seq_to_theory_xy,
        restore_measured=restore_measured,
    )


def commit_run_theory_coords(ledger, plan):
    """Commit a previously prepared theoretical-coords plan into SQLite ledger atomically."""
    if not isinstance(plan, dict):
        return None, []
    action = plan.get('action')
    if action == 'store' and plan.get('loaded') is not None:
        if plan.get('placements') is not None and plan.get('summary') is not None:
            db = ledger.db
            ensure_theory_table(db)
            rows = _build_theory_rows(
                plan['loaded']['records'], plan.get('matched_t2s') or {}, plan['placements'],
            )
            summary = plan['summary']
            with db:
                if plan.get('restore_measured'):
                    _restore_measured_positions_in_tx(db)
                elif plan.get('snap_measured') and plan.get('seq_to_theory_xy') is not None:
                    _apply_measured_snap_updates_in_tx(db, plan['seq_to_theory_xy'])
                db.execute('delete from theory_packages')
                db.executemany(
                    'insert into theory_packages('
                    'idx,package_id,quadrant,row,col,quad_row,quad_col,'
                    'package_x_um,package_y_um,center_x_um,center_y_um,width_um,height_um,'
                    'is_pkg_ref,die_count,matched_seq,place_x_um,place_y_um,align_source) '
                    'values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    rows,
                )
                db.execute('insert or replace into meta values(?,?)', ('theory_coords', dumps(summary)))
            return summary, list(plan.get('sites') or ())
        summary, unmeasured = store_theory_coords_in_ledger(
            ledger, plan['loaded'],
            board_size_um=plan.get('board_size_um'),
            snap_measured=bool(plan.get('snap_measured', False)),
        )
        sites = [
            (str(r['package_id']), (float(r.get('place_x_um', r['package_x_um'])), float(r.get('place_y_um', r['package_y_um']))))
            for r in unmeasured
        ]
        return summary, sites
    if action == 'realign':
        ensure_theory_table(ledger.db)
        t2s = plan.get('matched_t2s') or {}
        placements = plan.get('placements') or {}
        updates = [
            (t2s.get(int(idx)), float(px), float(py), str(src), int(idx))
            for idx, (px, py, src) in placements.items()
        ]
        summary = plan.get('summary')
        with ledger.db:
            if plan.get('restore_measured'):
                _restore_measured_positions_in_tx(ledger.db)
            elif plan.get('snap_measured') and plan.get('seq_to_theory_xy') is not None:
                _apply_measured_snap_updates_in_tx(ledger.db, plan['seq_to_theory_xy'])
            ledger.db.executemany(
                'update theory_packages set matched_seq=?, place_x_um=?, place_y_um=?, align_source=? where idx=?',
                updates,
            )
            if summary is not None:
                ledger.db.execute('insert or replace into meta values(?,?)', ('theory_coords', dumps(summary)))
        return summary, list(plan.get('sites') or ())
    if action == 'clear':
        clear_theory_coords_in_ledger(ledger, restore_measured=bool(plan.get('restore_measured', True)))
        return None, []
    return plan.get('summary'), list(plan.get('sites') or ())


def resolve_run_theory_coords(
    ledger,
    theory_coords_arg,
    *,
    stop=None,
    progress=None,
    board_size_um=None,
    is_supplement=False,
    allow_snap_when_computed=False,
):
    """Verify/sync theoretical coordinates for a run and return ``(meta_summary, unmeasured_sites)``."""
    plan = prepare_run_theory_coords(
        ledger,
        theory_coords_arg,
        stop=stop,
        progress=progress,
        board_size_um=board_size_um,
        is_supplement=is_supplement,
        allow_snap_when_computed=allow_snap_when_computed,
    )
    return commit_run_theory_coords(ledger, plan)
