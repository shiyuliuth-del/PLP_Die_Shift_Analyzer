"""Single-side panel Yield Report Excel (.xlsx) and Chip Failure Check TXT Map (.txt) exporter.

Follows the DSM yield report & wafer/panel map template specification:
- Outputs strictly ONE side (Side A or Side B, matching the single-side panel currently run),
  saved directly into the same directory as the final output OAS file.
- Yield Report Excel (62 rows x 8 columns, Sheet1): exact header/merge/font/border/number-format
  structure with summary block (A1A2A3A4) and per-quadrant blocks (A1..A4). Missing factory-side
  metadata (e.g. Machine ID) is left blank.
- Chip Failure Check TXT Map(s): exact 12-line header + ``RowData:`` body with CRLF line endings.
  If machine-exported TXT map(s) exist in the measurement/project input directory, preserves their
  non-violating codes (``@@@``, ``___``, ``000``, etc.) and updates line-width violations to ``053``
  and line-spacing violations to ``054``. Otherwise synthesizes clean quadrant/panel map(s) directly
  from the task ledger ``board_sites`` / ``packages`` geometry.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import statistics
import time
import uuid

from .storage import archive_file, atomic_replace
from .ws_policy import is_spec1_strategy, is_ws_gate_enabled

CODE_PASS = '000'
CODE_WIDTH_FAIL = '053'
CODE_SPACE_FAIL = '054'
CODE_BORDER = '@@@'
CODE_EMPTY = '___'

_WS_EPS_UM = 1e-6
_ILLEGAL_XML_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_PKG_QUAD_RE = re.compile(r'^([1-4]):(\d+):(\d+)$')
_SIDE_SUFFIX_RE = re.compile(r'^(?P<base>.+?)[-_](?P<side>[ABab])$')
_SIDE_CN_RE = re.compile(r'^(?P<base>.+?)[-_]?(?:side\s*)?(?P<side>[ABab])面?$', re.IGNORECASE)
_LOT_TRAILING_0001_RE = re.compile(r'^(?P<prefix>.+?)0001$')
_COMPOUND_PROJECT_SUFFIXES = (
    '.dshift.json',
    '.dwarp.json',
    '.dmethod.json',
    '.re_gds.json',
    '.lcomp.json',
    '.json',
)
_GENERIC_DIR_NAMES = frozenset({
    'excel', 'realdataanalyse', 'tasks', 'output', 'cache', 'template',
    'logs', 'input', 'inputs', 'data', 'measurements', 'jobs', 'map', 'maps',
})
_COL_WIDTHS = {
    'A': 20.86, 'B': 22.43, 'C': 18.43, 'D': 15.0,
    'E': 25.29, 'F': 14.14, 'G': 14.57, 'H': 18.14,
}
_MERGE_RANGES = (
    'A1:H1', 'A2:B2', 'C2:H2',
    'C3:H3', 'C15:H15', 'C27:H27', 'C39:H39', 'C51:H51',
)
_BLOCK_DEFS = (
    (3, 'A1A2A3A4', ''),
    (15, 'A1', 'A1'),
    (27, 'A2', 'A2'),
    (39, 'A3', 'A3'),
    (51, 'A4', 'A4'),
)


def _clean_xml_text(value: str) -> str:
    return _ILLEGAL_XML_RE.sub('', str(value or '')).strip()


def _sanitize_filename_part(value: str) -> str:
    cleaned = _UNSAFE_FILENAME_RE.sub('_', str(value or '').strip()).strip(' .')
    return cleaned


def _strip_project_stem(path_value) -> str:
    if not path_value:
        return ''
    name = Path(str(path_value)).name
    low = name.lower()
    for suf in _COMPOUND_PROJECT_SUFFIXES:
        if low.endswith(suf) and len(name) > len(suf):
            return name[:-len(suf)]
    return Path(str(path_value)).stem


def _split_lot_and_side(text: str) -> tuple[str, str]:
    raw = str(text or '').strip()
    if not raw:
        return '', ''
    m = _SIDE_SUFFIX_RE.match(raw)
    if m:
        return m.group('base').strip(), m.group('side').upper()
    m_cn = re.match(r'^(?P<base>.+?)[-_]?(?P<side>[ABab])面$', raw)
    if m_cn:
        return m_cn.group('base').strip(), m_cn.group('side').upper()
    m_side = re.match(r'^(?P<base>.+?)[-_]side[-_]?(?P<side>[ABab])$', raw, re.IGNORECASE)
    if m_side:
        return m_side.group('base').strip(), m_side.group('side').upper()
    return raw, ''


def _format_step_mm(value) -> str:
    if value is None or isinstance(value, bool):
        return ''
    try:
        num = float(value)
    except (TypeError, ValueError):
        return ''
    if not math.isfinite(num) or num <= 0.0:
        return ''
    return f'{num:.4f}'.rstrip('0').rstrip('.')


def _pct(count: int, total: int) -> float:
    if not total or total <= 0:
        return 0.0
    return round(float(count) * 100.0 / float(total), 2)


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute("select 1 from sqlite_master where type='table' and name=?", (name,)).fetchone()
    return row is not None


def _safe_json(raw, default=None):
    if raw is None or raw == '':
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _finite_nonneg(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return v if math.isfinite(v) and v >= 0.0 else None


def _load_project_rules(project_path) -> tuple[float | None, float | None]:
    """Read optional (rule_width_um, rule_space_um) from project JSON without failing on absent/custom schemas."""
    if not project_path:
        return None, None
    p = Path(str(project_path))
    if not p.is_file():
        return None, None
    try:
        data = json.loads(p.read_text(encoding='utf-8-sig'))
    except Exception:
        return None, None
    if not isinstance(data, dict):
        return None, None
    params = data.get('parameters') if isinstance(data.get('parameters'), dict) else {}
    rules = data.get('rules') if isinstance(data.get('rules'), dict) else {}
    w_cands = [
        _finite_nonneg(params.get('line_width_um')),
        _finite_nonneg(rules.get('fixed_width_um')),
        _finite_nonneg(rules.get('moving_width_um')),
    ]
    s_cands = [
        _finite_nonneg(params.get('line_space_um')),
        _finite_nonneg(rules.get('fixed_space_um')),
        _finite_nonneg(rules.get('moving_space_um')),
    ]
    w_vals = [v for v in w_cands if v is not None and v > 0.0]
    s_vals = [v for v in s_cands if v is not None and v > 0.0]
    return (min(w_vals) if w_vals else None), (min(s_vals) if s_vals else None)


def parse_input_txt_map(path: Path) -> dict | None:
    """Parse a machine-exported wafer/panel TXT map file. Returns None if not a valid TXT map."""
    try:
        if not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw.startswith(b'DEVICE:') and not raw.startswith(b'\xef\xbb\xbfDEVICE:'):
        return None
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('gb18030', errors='replace')
    lines = text.splitlines()
    if len(lines) < 13:
        return None
    headers = {}
    body_start = None
    for idx, ln in enumerate(lines):
        if ln.startswith('RowData:'):
            body_start = idx
            break
        if ':' in ln:
            k, _, v = ln.partition(':')
            headers[k.strip().upper()] = v.strip()
    if body_start is None or 'ROWCT' not in headers or 'COLCT' not in headers:
        return None
    grid = []
    for ln in lines[body_start:]:
        if not ln.startswith('RowData:'):
            continue
        payload = ln[len('RowData:'):].strip()
        if not payload:
            continue
        grid.append(payload.split())
    if not grid:
        return None
    colct = len(grid[0])
    if any(len(row) != colct for row in grid):
        return None
    return dict(
        path=path,
        name=path.name,
        headers=headers,
        grid=grid,
        rowct=len(grid),
        colct=colct,
    )


def _infer_quadrant_from_txt_name(name: str) -> tuple[int | None, str]:
    """Infer (quadrant 1..4, side 'A'/'B'/'') from a TXT map filename like P26A1219001.txt or P26A1219014.txt."""
    stem = Path(name).stem
    m = re.search(r'(?P<sdigit>[01])(?P<q>[1-4])$', stem)
    if m:
        side = 'B' if m.group('sdigit') == '1' else 'A'
        return int(m.group('q')), side
    m2 = re.search(r'(?:^|[_-])(?:Q|A|P)?(?P<q>[1-4])$', stem, re.IGNORECASE)
    if m2:
        return int(m2.group('q')), ''
    return None, ''


def discover_input_txt_maps(search_dirs: list[Path], *, preferred_side: str = '',
                            preferred_lot: str = '') -> list[dict]:
    """Discover machine-exported TXT maps in measurement/project input directories (excluding Output/Cache).

    Stops at the first search directory yielding maps for the active side (so unrelated parent/project
    copies cannot bleed across lots or duplicate quadrants), deduplicates by filename, and NEVER falls
    back to the opposite side when ``preferred_side`` ('A' or 'B') is known.
    """
    skip_dirs = {'output', 'cache', 'tasks', 'logs', 'template'}
    pref_lot_cf = str(preferred_lot or '').strip().casefold()

    def _select_for_dir(items: list[dict]) -> list[dict]:
        if not items:
            return []
        by_side = {'A': [], 'B': [], '': []}
        for item in items:
            wafer = item['headers'].get('WAFER', '')
            _, w_side = _split_lot_and_side(wafer)
            if not w_side:
                _, w_side = _infer_quadrant_from_txt_name(item['name'])
            item['side'] = w_side
            by_side[w_side if w_side in ('A', 'B') else ''].append(item)
        if preferred_side in ('A', 'B'):
            chosen = by_side[preferred_side] or by_side['']
        elif by_side['A'] and by_side['B']:
            chosen = by_side['A']
        else:
            chosen = by_side['A'] or by_side['B'] or by_side['']
        if not chosen:
            return []
        if pref_lot_cf:
            lot_matched = [
                it for it in chosen
                if it['headers'].get('LOT', '').strip().casefold() == pref_lot_cf
                or _split_lot_and_side(it['headers'].get('WAFER', ''))[0].casefold() == pref_lot_cf
            ]
            if lot_matched:
                chosen = lot_matched
        deduped = []
        seen_names = set()
        for it in chosen:
            nk = it['name'].casefold()
            if nk not in seen_names:
                seen_names.add(nk)
                deduped.append(it)
        return deduped

    seen_dirs = set()
    for base in search_dirs:
        if not base or not base.is_dir():
            continue
        rb = base.resolve()
        if rb in seen_dirs:
            continue
        seen_dirs.add(rb)
        cand_dirs = [rb]
        for sub in sorted(rb.iterdir()):
            if sub.is_dir() and not sub.is_symlink() and sub.name.casefold() in {'map', 'maps', 'txtmap', 'txt_map'}:
                cand_dirs.append(sub.resolve())
        dir_items = []
        seen_files = set()
        for folder in cand_dirs:
            if folder.name.casefold() in skip_dirs:
                continue
            for p in sorted(folder.iterdir()):
                if not p.is_file() or p.suffix.lower() != '.txt' or p.name.startswith('.'):
                    continue
                low = p.name.casefold()
                if low in {'transinfo.txt', 'origtransinfo.txt'}:
                    continue
                rp = p.resolve()
                if rp in seen_files:
                    continue
                seen_files.add(rp)
                parsed = parse_input_txt_map(rp)
                if parsed is not None:
                    dir_items.append(parsed)
        selected = _select_for_dir(dir_items)
        if selected:
            return selected
    return []


def _classify_package(result_raw, ws_gate, rule_w_um, rule_s_um, state: str = '') -> dict:
    """Classify one computed package into (width_over, spacing_over, offset_over, is_error, is_fail).

    Reuses receipts already written into SQLite packages — zero redundant DRC computation!
    """
    rec = _safe_json(result_raw, {})
    if not isinstance(rec, dict):
        rec = {}
    use_nominal = bool(rec.get('use_nominal'))
    mw = _finite_nonneg(rec.get('min_width_um'))
    ms = _finite_nonneg(rec.get('min_spacing_um'))

    width_over = bool(rec.get('ws_width_violated'))
    spacing_over = bool(rec.get('ws_spacing_violated'))

    # Check ws_gate thresholds directly in case an older receipt didn't record explicit split flags.
    if is_ws_gate_enabled(ws_gate) and not use_nominal:
        w_lim = float(ws_gate.get('width_um') or 0.0)
        s_lim = float(ws_gate.get('spacing_um') or 0.0)
        if is_spec1_strategy(ws_gate):
            w_lim = max(w_lim, float(ws_gate.get('spec1_width_um') or 0.0))
            s_lim = max(s_lim, float(ws_gate.get('spec1_spacing_um') or 0.0))
        if w_lim > 0.0 and mw is not None and mw + _WS_EPS_UM < w_lim:
            width_over = True
        if s_lim > 0.0 and ms is not None and ms + _WS_EPS_UM < s_lim:
            spacing_over = True

    # Inspect backend DRC issues (Scheme 1 / Scheme 3) when embedded in receipt.
    drc_issues = rec.get('drc_issues')
    drc_kinds = rec.get('drc_kinds')
    non_ws_drc = False
    kind_list = []
    if isinstance(drc_issues, list) and drc_issues:
        for item in drc_issues:
            if isinstance(item, dict) and item.get('kind'):
                kind_list.append(str(item['kind']))
    if isinstance(drc_kinds, list) and drc_kinds:
        kind_list.extend(str(k) for k in drc_kinds if k)
    for raw_kind in kind_list:
        kind = raw_kind.lower()
        is_w = ('线宽' in kind) or ('width' in kind)
        is_s = (
            ('线距' in kind) or ('间距' in kind) or ('space' in kind) or ('spacing' in kind)
            or ('short' in kind) or ('短路' in kind) or ('短接' in kind) or ('接触' in kind)
        )
        if is_w:
            width_over = True
        if is_s:
            spacing_over = True
        if not is_w and not is_s:
            non_ws_drc = True

    raw_failed = int(rec.get('ws_original_failed_packages', rec.get('failed_packages', 0)) or 0)
    raw_conn_fail = int(rec.get('ws_original_connection_failure_count', rec.get('connection_failure_count', 0)) or 0)
    raw_drc = int(rec.get('ws_original_drc_count', rec.get('drc_count', 0)) or 0)
    feasible = rec.get('feasible')
    bad_ports = int(rec.get('bad_ports') or 0)
    bad_edges = int(rec.get('bad_edges') or 0)
    spec1_filled = bool(rec.get('ws_spec1_filled'))
    ws_gate_viol = bool(rec.get('ws_gate_violation'))

    # If backend flagged DRC issues without embedded drc_issues detail, compare measured W/S against project rules.
    if raw_drc > 0 and not kind_list:
        if rule_w_um and mw is not None and mw + _WS_EPS_UM < rule_w_um:
            width_over = True
        if rule_s_um and ms is not None and ms + _WS_EPS_UM < rule_s_um:
            spacing_over = True

    had_conn_or_shift_fail = bool(
        raw_failed > 0
        or raw_conn_fail > 0
        or (feasible is False)
        or bad_ports > 0
        or bad_edges > 0
    )
    has_any_issue = bool(
        had_conn_or_shift_fail
        or raw_drc > 0
        or ws_gate_viol
        or spec1_filled
        or width_over
        or spacing_over
        or state in ('computed_with_issues', 'saved_with_issues', 'committed_with_issues', 'error')
    )
    # Offset / shift-induced failure: connection/enclosure/edge failure, non-W/S DRC, or residual
    # issue not explained by W/S violation.
    offset_over = bool(
        had_conn_or_shift_fail
        or non_ws_drc
        or (has_any_issue and not width_over and not spacing_over)
    )
    compliant = not (offset_over or width_over or spacing_over)
    return dict(
        width_over=width_over,
        spacing_over=spacing_over,
        offset_over=offset_over,
        compliant=compliant,
        has_issue=has_any_issue,
    )


def _compute_block_metrics(scanned: int, unscanned: int, offset_over: int, width_over: int,
                           spacing_over: int, compliant: int) -> dict:
    total_valid = scanned + unscanned
    pass_count = compliant
    fail_count = max(0, total_valid - pass_count)
    return dict(
        scanned=scanned,
        unscanned=unscanned,
        total_valid=total_valid,
        offset_over=offset_over,
        offset_rate=_pct(offset_over, total_valid),
        width_over=width_over,
        width_rate=_pct(width_over, total_valid),
        spacing_over=spacing_over,
        spacing_rate=_pct(spacing_over, total_valid),
        compliant=compliant,
        compliant_rate=_pct(compliant, total_valid),
        pass_count=pass_count,
        fail_count=fail_count,
        yield_rate=_pct(pass_count, total_valid),
        defect_rate=_pct(fail_count, total_valid),
    )


def _infer_step_mm_from_board_sites(site_rows: list[tuple], nominal_geometry: dict | None) -> tuple[float | None, float | None]:
    """Compute (xdies_mm, ydies_mm) from board_sites pkg_center_mm adjacency, falling back to nominal board size."""
    dx_vals = []
    dy_vals = []
    by_q = {}
    for _pkg, q, r, c, center_raw, _listed, _skip in site_rows:
        pt = _safe_json(center_raw)
        if isinstance(pt, (list, tuple)) and len(pt) == 2:
            try:
                x, y = float(pt[0]), float(pt[1])
            except (TypeError, ValueError):
                continue
            if math.isfinite(x) and math.isfinite(y):
                by_q.setdefault(q, {})[(r, c)] = (x, y)
    for grid_pts in by_q.values():
        for (r, c), (x, y) in grid_pts.items():
            nxt_c = grid_pts.get((r, c + 1))
            if nxt_c is not None:
                d = math.hypot(nxt_c[0] - x, nxt_c[1] - y)
                if d > 1e-4:
                    dx_vals.append(d)
            nxt_r = grid_pts.get((r + 1, c))
            if nxt_r is not None:
                d = math.hypot(nxt_r[0] - x, nxt_r[1] - y)
                if d > 1e-4:
                    dy_vals.append(d)
    xd = round(statistics.median(dx_vals), 4) if dx_vals else None
    yd = round(statistics.median(dy_vals), 4) if dy_vals else None
    if (xd is None or yd is None) and isinstance(nominal_geometry, dict):
        bb = nominal_geometry.get('board_bounds_um')
        if isinstance(bb, (list, tuple)) and len(bb) == 4:
            bw = abs(float(bb[2]) - float(bb[0])) / 1000.0
            bh = abs(float(bb[3]) - float(bb[1])) / 1000.0
            if xd is None and bw > 0:
                xd = round(bw, 4)
            if yd is None and bh > 0:
                yd = round(bh, 4)
    return xd, yd


def _cluster_coords(values: list[float], tol_um: float = 10.0) -> list[float]:
    if not values:
        return []
    ordered = sorted(values)
    clusters = [[ordered[0]]]
    for v in ordered[1:]:
        if abs(v - clusters[-1][-1]) <= tol_um:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [sum(c) / len(c) for c in clusters]


def _infer_step_and_grid_from_packages(pkg_positions: list[tuple[str, float, float]],
                                       nominal_geometry: dict | None):
    """Infer (rowct, colct, xdies_mm, ydies_mm, {pkg: (r, c)}) from package placement positions."""
    if not pkg_positions:
        return 0, 0, None, None, {}
    xs = _cluster_coords([p[1] for p in pkg_positions])
    ys = _cluster_coords([p[2] for p in pkg_positions])
    dx_diffs = [xs[i + 1] - xs[i] for i in range(len(xs) - 1) if xs[i + 1] - xs[i] > 1e-3]
    dy_diffs = [ys[i + 1] - ys[i] for i in range(len(ys) - 1) if ys[i + 1] - ys[i] > 1e-3]
    step_x_um = statistics.median(dx_diffs) if dx_diffs else None
    step_y_um = statistics.median(dy_diffs) if dy_diffs else None

    if (step_x_um is None or step_y_um is None) and isinstance(nominal_geometry, dict):
        bb = nominal_geometry.get('board_bounds_um')
        if isinstance(bb, (list, tuple)) and len(bb) == 4:
            bw = abs(float(bb[2]) - float(bb[0]))
            bh = abs(float(bb[3]) - float(bb[1]))
            if step_x_um is None and bw > 0:
                step_x_um = bw
            if step_y_um is None and bh > 0:
                step_y_um = bh

    # Row 0 is top (largest Y), Col 0 is left (smallest X) to match machine map orientation.
    ys_desc = list(reversed(ys))
    if step_x_um and step_x_um > 1e-3 and len(xs) >= 2:
        x0 = xs[0]
        col_of = lambda x: max(0, int(round((x - x0) / step_x_um)))
    else:
        col_of = lambda x: min(range(len(xs)), key=lambda i: abs(xs[i] - x))
    if step_y_um and step_y_um > 1e-3 and len(ys_desc) >= 2:
        y_top = ys_desc[0]
        row_of = lambda y: max(0, int(round((y_top - y) / step_y_um)))
    else:
        row_of = lambda y: min(range(len(ys_desc)), key=lambda i: abs(ys_desc[i] - y))

    mapping = {}
    max_r = max_c = 0
    for pkg, x, y in pkg_positions:
        r = row_of(y)
        c = col_of(x)
        mapping[pkg] = (r, c)
        if r > max_r:
            max_r = r
        if c > max_c:
            max_c = c
    # Guard against sparse/non-uniform coordinates creating huge empty grids.
    if (max_r + 1) * (max_c + 1) > max(4096, len(pkg_positions) * 16):
        mapping = {}
        for pkg, x, y in pkg_positions:
            r = min(range(len(ys_desc)), key=lambda i: abs(ys_desc[i] - y))
            c = min(range(len(xs)), key=lambda i: abs(xs[i] - x))
            mapping[pkg] = (r, c)
        max_r = max(0, len(ys_desc) - 1)
        max_c = max(0, len(xs) - 1)

    xd_mm = round(step_x_um / 1000.0, 4) if step_x_um else None
    yd_mm = round(step_y_um / 1000.0, 4) if step_y_um else None
    return max_r + 1, max_c + 1, xd_mm, yd_mm, mapping


def _format_txt_map_content(headers: dict, grid: list[list[str]]) -> bytes:
    """Format one chip failure check TXT map matching exact 12-line header + RowData CRLF format."""
    rowct = len(grid)
    colct = len(grid[0]) if rowct else 0
    lines = [
        f"DEVICE:{headers.get('DEVICE', '')}",
        f"LOT:{headers.get('LOT', '')}",
        f"WAFER:{headers.get('WAFER', '')}",
        f"FNLOC:{headers.get('FNLOC', '180')}",
        f"ROWCT:{rowct}",
        f"COLCT:{colct}",
        f"BCEQU:{headers.get('BCEQU', '000')}",
        f"REFPX:{headers.get('REFPX', '0')}",
        f"REFPY:{headers.get('REFPY', '0')}",
        f"DUTMS:{headers.get('DUTMS', 'MM')}",
        f"XDIES:{headers.get('XDIES', '')}",
        f"YDIES:{headers.get('YDIES', '')}",
    ]
    for row in grid:
        lines.append('RowData:' + ' '.join(row))
    return ('\r\n'.join(lines) + '\r\n').encode('utf-8')


def _apply_ws_to_input_map(input_map: dict, pkg_status_by_rc: dict[tuple[int, int], dict],
                           active_rc_bounds: tuple[int, int, int, int] | None) -> list[list[str]]:
    """Overlay line-width (053) and line-spacing (054) violations onto an existing machine TXT map."""
    grid = [list(row) for row in input_map['grid']]
    rowct = len(grid)
    colct = len(grid[0]) if rowct else 0
    dr = dc = 0
    if active_rc_bounds is not None:
        br0, br1, bc0, bc1 = active_rc_bounds
        # Check whether input map has outer @@@ borders shifted relative to board_sites active bbox.
        non_border = [
            (r, c) for r in range(rowct) for c in range(colct)
            if grid[r][c] != CODE_BORDER
        ]
        if non_border:
            mr0 = min(r for r, _ in non_border)
            mr1 = max(r for r, _ in non_border)
            mc0 = min(c for _, c in non_border)
            mc1 = max(c for _, c in non_border)
            if (br1 - br0) == (mr1 - mr0) and (bc1 - bc0) == (mc1 - mc0):
                dr = mr0 - br0
                dc = mc0 - bc0
    for (r, c), info in pkg_status_by_rc.items():
        mr = r + dr
        mc = c + dc
        if not (0 <= mr < rowct and 0 <= mc < colct):
            continue
        if grid[mr][mc] == CODE_BORDER:
            continue
        if info['width_over']:
            grid[mr][mc] = CODE_WIDTH_FAIL
        elif info['spacing_over']:
            grid[mr][mc] = CODE_SPACE_FAIL
    return grid


def _synthesize_quadrant_grid(site_rows_q: list[tuple], pkg_status: dict[str, dict]) -> list[list[str]]:
    """Synthesize one quadrant's RowData grid matching template @@@/___/000/053/054 semantics."""
    if not site_rows_q:
        return []
    max_r = max(row[2] for row in site_rows_q)
    max_c = max(row[3] for row in site_rows_q)
    rowct, colct = max_r + 1, max_c + 1
    active_coords = []
    site_map = {}
    for pkg, _q, r, c, _center, listed_raw, skip_reason in site_rows_q:
        listed = _safe_json(listed_raw, [])
        has_chips = bool(listed)
        site_map[(r, c)] = (pkg, has_chips, skip_reason)
        if has_chips:
            active_coords.append((r, c))
    if active_coords:
        ar0 = min(r for r, _ in active_coords)
        ar1 = max(r for r, _ in active_coords)
        ac0 = min(c for _, c in active_coords)
        ac1 = max(c for _, c in active_coords)
    else:
        ar0, ar1, ac0, ac1 = 0, -1, 0, -1

    grid = []
    for r in range(rowct):
        row_tokens = []
        for c in range(colct):
            entry = site_map.get((r, c))
            in_active_box = (ar0 <= r <= ar1 and ac0 <= c <= ac1)
            if entry is None:
                row_tokens.append(CODE_EMPTY if in_active_box else CODE_BORDER)
                continue
            pkg, has_chips, _skip = entry
            if not has_chips:
                row_tokens.append(CODE_EMPTY if in_active_box else CODE_BORDER)
                continue
            st = pkg_status.get(pkg)
            if st is None:
                row_tokens.append(CODE_EMPTY)
            elif st['width_over']:
                row_tokens.append(CODE_WIDTH_FAIL)
            elif st['spacing_over']:
                row_tokens.append(CODE_SPACE_FAIL)
            else:
                row_tokens.append(CODE_PASS)
        grid.append(row_tokens)
    return grid


def _txt_map_filename(base_stem: str, side: str, quadrant: int, *, lot_id: str = '') -> str:
    """Build exact single-side TXT map filename (e.g. P26A1219001..004.txt or P26A1219011..014.txt)."""
    s_digit = '1' if side == 'B' else '0'
    safe_lot = _sanitize_filename_part(lot_id)
    safe_base = _sanitize_filename_part(base_stem) or 'panel'
    if safe_lot:
        m = _LOT_TRAILING_0001_RE.match(safe_lot)
        if m:
            return f'{m.group("prefix")}0{s_digit}{quadrant}.txt'
        return f'{safe_lot}_0{s_digit}{quadrant}.txt'
    m = _LOT_TRAILING_0001_RE.match(safe_base)
    if m:
        return f'{m.group("prefix")}0{s_digit}{quadrant}.txt'
    return f'{safe_base}_0{s_digit}{quadrant}.txt'


def yield_excel_path(output_path, *, lot_id: str = '', side: str = '') -> Path:
    """Return the companion Yield Report Excel path in the same folder as ``output_path``."""
    out = Path(output_path)
    out_base, out_side = _split_lot_and_side(out.stem)
    eff_side = side if side in ('A', 'B') else out_side
    safe_lot = _sanitize_filename_part(lot_id)
    safe_base = _sanitize_filename_part(out_base) or _sanitize_filename_part(out.stem) or 'panel'
    if safe_lot and eff_side:
        name = f'{safe_lot}-{eff_side}.xlsx'
    elif safe_lot:
        name = f'{safe_lot}.xlsx'
    elif eff_side:
        name = f'{safe_base}-{eff_side}.xlsx'
    else:
        name = f'{_sanitize_filename_part(out.stem) or "panel"}.xlsx'
    target = out.with_name(name)
    # Guard against colliding with *_ERROR.xlsx or *_compensation.xlsx if output stem itself ends in them.
    if target.stem.lower().endswith(('_error', '_compensation')):
        target = out.with_name(f'{target.stem}_Yield.xlsx')
    return target


def _write_yield_excel(target: Path, *, inspection_time: datetime, recipe: str, lot_id: str,
                       machine_id: str, total_metrics: dict,
                       quadrant_metrics: dict[int, dict] | None,
                       archive_dir: Path | None = None, stop=None, log=None) -> Path:
    """Write the 62x8 Yield Report Excel matching the exact DSM template structure and styling."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, Side

    target.parent.mkdir(parents=True, exist_ok=True)
    book = Workbook()
    ws = book.active
    ws.title = 'Sheet1'
    ws.sheet_format.defaultRowHeight = 14.25
    ws.sheet_format.defaultColWidth = 9.0

    for col, width in _COL_WIDTHS.items():
        ws.column_dimensions[col].width = width
    ws.row_dimensions[1].height = 18.75
    ws.row_dimensions[2].height = 18.75

    thin = Side(style='thin')
    border_all = Border(left=thin, right=thin, top=thin, bottom=thin)
    font_title = Font(name='宋体', size=14, bold=True)
    font_calibri = Font(name='Calibri', size=10.25, bold=False)
    font_body = Font(name='Microsoft YaHei UI', size=9, bold=False)
    align_title = Alignment(horizontal='center')
    align_center = Alignment(horizontal='center', vertical='center')

    # Apply base font, center alignment, and thin grid borders across A1:H62.
    for r in range(1, 63):
        for c in range(1, 9):
            cell = ws.cell(r, c)
            cell.font = font_body
            cell.border = border_all
            if c >= 3 or r <= 6 or (r >= 8 and r <= 14):
                cell.alignment = align_center

    for rng in _MERGE_RANGES:
        ws.merge_cells(rng)

    # Title rows
    ws['A1'] = '扫描良率'
    ws['A1'].font = font_title
    ws['A1'].alignment = align_title
    ws['A2'] = '扫描信息'
    ws['A2'].font = font_title
    ws['A2'].alignment = align_title
    ws['C2'] = '良率信息'
    ws['C2'].font = font_title
    ws['C2'].alignment = align_title

    # Left metadata panel (A3:B6) — leave missing fields blank (None), strip XML control chars,
    # force string data_type so leading '=' never becomes an Excel formula, and strip tzinfo.
    def _set_meta_text(coord: str, value: str, *, font=None):
        cell = ws[coord]
        if font is not None:
            cell.font = font
        clean = _clean_xml_text(value)
        if clean:
            cell.value = clean
            cell.data_type = 's'
        else:
            cell.value = None
        cell.number_format = '@'

    ws['A3'] = 'Inspection Date'
    ws['A3'].font = font_calibri
    ws['B3'] = (
        inspection_time.replace(tzinfo=None, microsecond=0)
        if isinstance(inspection_time, datetime) else None
    )
    ws['B3'].font = font_calibri
    ws['B3'].number_format = r'yyyy/m/d\ h:mm;@'

    ws['A4'] = 'Recipe'
    _set_meta_text('B4', recipe)

    ws['A5'] = 'Lotid'
    _set_meta_text('B5', lot_id, font=font_calibri)

    ws['A6'] = 'Machine ID'
    _set_meta_text('B6', machine_id)

    def _set_int(row_idx: int, col_letter: str, val):
        cell = ws[f'{col_letter}{row_idx}']
        cell.value = int(val) if val is not None else None
        cell.number_format = '0'
        cell.alignment = Alignment()

    def _set_pct(row_idx: int, col_letter: str, val):
        cell = ws[f'{col_letter}{row_idx}']
        cell.value = round(float(val), 2) if val is not None else None
        cell.number_format = '0.00'
        cell.alignment = Alignment()

    for block_idx, (start_r, header_label, pfx) in enumerate(_BLOCK_DEFS):
        if block_idx == 0:
            m = total_metrics
        else:
            m = quadrant_metrics.get(block_idx) if quadrant_metrics is not None else None

        ws[f'C{start_r}'] = header_label
        ws[f'C{start_r + 1}'] = '卡线宽线间距'
        ws[f'C{start_r + 2}'] = '扫描DIE数'
        ws[f'C{start_r + 3}'] = '未扫描Die数'

        ws[f'E{start_r + 4}'] = f'{pfx}偏移超规数'
        ws[f'G{start_r + 4}'] = f'{pfx}偏移超规率%'
        ws[f'E{start_r + 5}'] = f'{pfx}线宽超规数'
        ws[f'G{start_r + 5}'] = f'{pfx}线宽超规率%'
        ws[f'E{start_r + 6}'] = f'{pfx}线间距超规数'
        ws[f'G{start_r + 6}'] = f'{pfx}线间距超规率%'
        ws[f'E{start_r + 7}'] = f'{pfx}偏移+线宽+线间距合规数'
        ws[f'G{start_r + 7}'] = f'{pfx}合规率%'

        ws[f'C{start_r + 8}'] = f'{pfx}总成功数'
        ws[f'C{start_r + 9}'] = f'{pfx}总失败数'
        ws[f'C{start_r + 10}'] = '总良率%' if not pfx else f'{pfx}良率%'
        ws[f'C{start_r + 11}'] = '总不良率%' if not pfx else f'{pfx}不良率%'

        _set_int(start_r + 2, 'D', m['scanned'] if m is not None else None)
        _set_int(start_r + 3, 'D', m['unscanned'] if m is not None else None)
        _set_int(start_r + 4, 'F', m['offset_over'] if m is not None else None)
        _set_pct(start_r + 4, 'H', m['offset_rate'] if m is not None else None)
        _set_int(start_r + 5, 'F', m['width_over'] if m is not None else None)
        _set_pct(start_r + 5, 'H', m['width_rate'] if m is not None else None)
        _set_int(start_r + 6, 'F', m['spacing_over'] if m is not None else None)
        _set_pct(start_r + 6, 'H', m['spacing_rate'] if m is not None else None)
        _set_int(start_r + 7, 'F', m['compliant'] if m is not None else None)
        _set_pct(start_r + 7, 'H', m['compliant_rate'] if m is not None else None)
        _set_int(start_r + 8, 'D', m['pass_count'] if m is not None else None)
        _set_int(start_r + 9, 'D', m['fail_count'] if m is not None else None)
        _set_pct(start_r + 10, 'D', m['yield_rate'] if m is not None else None)
        _set_pct(start_r + 11, 'D', m['defect_rate'] if m is not None else None)

    if stop is not None and stop.is_set():
        raise InterruptedError('已停止导出良率报表 Excel')
    if archive_dir is not None and target.is_file():
        archive_dir.mkdir(parents=True, exist_ok=True)
        try:
            archive_file(target, archive_dir / target.name, stop)
        except InterruptedError:
            raise
        except OSError:
            pass

    tmp_path = target.parent / f'.yield-{uuid.uuid4().hex}.xlsx'
    final_target = target
    try:
        book.save(tmp_path)
        book.close()
        if final_target.is_symlink() or (final_target.exists() and not final_target.is_file()):
            fallback = target.with_name(f'{target.stem}_{time.strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:6]}.xlsx')
            if log:
                log(f'目标良率报表 Excel 路径被异常占用，已改存为：{fallback.name}', 'WARNING')
            final_target = fallback
        try:
            atomic_replace(tmp_path, final_target, stop, replace_fn=os.replace, attempts=6)
        except InterruptedError:
            raise
        except OSError as exc:
            fallback = target.with_name(f'{target.stem}_{time.strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:6]}.xlsx')
            atomic_replace(tmp_path, fallback, stop, replace_fn=os.replace, attempts=4)
            if log:
                log(f'{target.name} 正被占用，良率报表已改存为 {fallback.name}（{exc}）', 'WARNING')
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
    return final_target


def _write_txt_atomic(target: Path, payload: bytes, *, archive_dir: Path | None = None,
                      stop=None, log=None) -> Path:
    if stop is not None and stop.is_set():
        raise InterruptedError('已停止导出芯片失效检查 Map')
    target.parent.mkdir(parents=True, exist_ok=True)
    if stop is not None and stop.is_set():
        raise InterruptedError('已停止导出良率报表 Excel')
    if archive_dir is not None and target.is_file():
        archive_dir.mkdir(parents=True, exist_ok=True)
        try:
            archive_file(target, archive_dir / target.name, stop)
        except InterruptedError:
            raise
        except OSError:
            pass
    tmp_path = target.parent / f'.map-{uuid.uuid4().hex}.txt'
    final_target = target
    try:
        tmp_path.write_bytes(payload)
        if final_target.is_symlink() or (final_target.exists() and not final_target.is_file()):
            fallback = target.with_name(f'{target.stem}_{time.strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:6]}.txt')
            if log:
                log(f'目标芯片失效检查 Map 路径被异常占用，已改存为：{fallback.name}', 'WARNING')
            final_target = fallback
        try:
            atomic_replace(tmp_path, final_target, stop, replace_fn=os.replace, attempts=6)
        except InterruptedError:
            raise
        except OSError as exc:
            fallback = target.with_name(f'{target.stem}_{time.strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:6]}.txt')
            atomic_replace(tmp_path, fallback, stop, replace_fn=os.replace, attempts=4)
            if log:
                log(f'{target.name} 正被占用，芯片失效检查 Map 已改存为 {fallback.name}（{exc}）', 'WARNING')
            final_target = fallback
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    return final_target


def export_panel_reports(source, output_path, *, project_path=None, inspection_time=None,
                         archive_dir=None, stop=None, log=None) -> dict:
    """Export single-side Yield Report Excel and Chip Failure Check TXT Map(s) beside ``output_path``.

    Works across all backends (DieShiftAnalyze, DieShiftMethod / LayerCompensation, DieWarpStudio,
    RigidRunner) and all measurement formats (four-quadrants, per-DIE folders, flat Excel, Supplement).
    """
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    ts = inspection_time if isinstance(inspection_time, datetime) else datetime.now()
    arch = Path(archive_dir) if archive_dir is not None else None

    own_db = not hasattr(source, 'db')
    if own_db:
        db = sqlite3.connect(Path(source).resolve().as_uri() + '?mode=ro', uri=True, timeout=5.0)
    else:
        db = source.db

    try:
        meta = {}
        for k, v in db.execute(
            "select key,value from meta where key in "
            "('measurement','nominal_geometry','ws_gate','skipped_packages','server_info',"
            "'board_summary','panel_side','lot_id','recipe','machine_id')"
        ):
            meta[k] = _safe_json(v)

        ws_gate = meta.get('ws_gate') if isinstance(meta.get('ws_gate'), dict) else None
        measurement = meta.get('measurement') if isinstance(meta.get('measurement'), dict) else {}
        nominal_geom = meta.get('nominal_geometry') if isinstance(meta.get('nominal_geometry'), dict) else None
        rule_w_um, rule_s_um = _load_project_rules(project_path)

        # Resolve candidate directories for optional machine-exported TXT maps.
        search_dirs = []
        meas_root = Path(measurement['root']).resolve() if measurement.get('root') else None
        if meas_root is not None and meas_root.is_dir():
            search_dirs.append(meas_root)
            if meas_root.parent.is_dir():
                search_dirs.append(meas_root.parent)
        proj_dir = Path(str(project_path)).resolve().parent if project_path else None
        if proj_dir is not None and proj_dir.is_dir():
            if (proj_dir / 'RealDataAnalyse' / 'Excel').is_dir():
                search_dirs.append(proj_dir / 'RealDataAnalyse' / 'Excel')
            if (proj_dir / 'Excel').is_dir():
                search_dirs.append(proj_dir / 'Excel')
            search_dirs.append(proj_dir)

        # Infer Lot ID, Recipe, Machine ID, and Side (A or B) from inputs + output stem.
        out_base, out_side = _split_lot_and_side(out.stem)
        meas_lot, meas_side = '', ''
        if meas_root is not None:
            mname = meas_root.name
            if mname.casefold() not in _GENERIC_DIR_NAMES and (proj_dir is None or mname != proj_dir.name):
                meas_lot, meas_side = _split_lot_and_side(mname)
        preferred_side = str(meta.get('panel_side') or '').strip().upper()
        if preferred_side not in ('A', 'B'):
            preferred_side = meas_side or out_side

        preferred_lot = str(meta.get('lot_id') or '').strip() or meas_lot or (out_base if out_side else '')
        input_maps = discover_input_txt_maps(
            search_dirs, preferred_side=preferred_side, preferred_lot=preferred_lot,
        )

        txt_recipe = ''
        txt_lot = ''
        txt_side = ''
        txt_xdies = ''
        txt_ydies = ''
        if input_maps:
            first_hdr = input_maps[0]['headers']
            txt_recipe = first_hdr.get('DEVICE', '').strip()
            txt_lot = first_hdr.get('LOT', '').strip()
            wafer_val = first_hdr.get('WAFER', '').strip()
            w_lot, w_side = _split_lot_and_side(wafer_val)
            if not txt_lot and w_lot:
                txt_lot = w_lot
            txt_side = w_side or input_maps[0].get('side', '')
            txt_xdies = first_hdr.get('XDIES', '').strip()
            txt_ydies = first_hdr.get('YDIES', '').strip()

        recipe = (
            str(meta.get('recipe') or '').strip()
            or txt_recipe
            or _strip_project_stem(project_path)
        )
        side = preferred_side or txt_side
        lot_id = (
            str(meta.get('lot_id') or '').strip()
            or txt_lot
            or meas_lot
            or (out_base if out_side else '')
        )
        machine_id = str(meta.get('machine_id') or '').strip()

        # Classify every computed package from SQLite packages table (single scan, zero redundant DRC).
        pkg_status = {}
        pkg_positions = []
        pkg_quad_rc = {}
        with closing(db.execute('select package, state, result, payload from packages order by seq')) as cur:
            for pkg_id, state, res_raw, payload_raw in cur:
                st = _classify_package(res_raw, ws_gate, rule_w_um, rule_s_um, state=state or '')
                pkg_status[pkg_id] = st
                pl = _safe_json(payload_raw, {})
                pos = pl.get('position_um') if isinstance(pl, dict) else None
                if isinstance(pos, (list, tuple)) and len(pos) == 2:
                    try:
                        px, py = float(pos[0]), float(pos[1])
                        if math.isfinite(px) and math.isfinite(py):
                            pkg_positions.append((pkg_id, px, py))
                    except (TypeError, ValueError):
                        pass
                qm = _PKG_QUAD_RE.match(str(pkg_id))
                if qm:
                    pkg_quad_rc[pkg_id] = (int(qm.group(1)), int(qm.group(2)), int(qm.group(3)))

        has_board_sites = _table_exists(db, 'board_sites')
        site_rows = []
        if has_board_sites:
            with closing(db.execute(
                'select package, quadrant, region_row, region_col, pkg_center_mm, listed_chips, skip_reason '
                'from board_sites order by quadrant, region_row, region_col'
            )) as cur:
                site_rows = cur.fetchall()
            if not site_rows:
                has_board_sites = False

        # Compute Yield Report metrics (Total + per-quadrant A1..A4 when quadrant-scoped).
        quadrant_metrics = None
        if has_board_sites:
            quadrant_metrics = {}
            by_q_sites = {}
            for row in site_rows:
                q = int(row[1])
                by_q_sites.setdefault(q, []).append(row)
            all_qs = sorted(by_q_sites)
            tot_sc = tot_un = tot_off = tot_w = tot_s = tot_ok = 0
            for q in all_qs:
                q_sc = q_un = q_off = q_w = q_s = q_ok = 0
                for pkg, _q, _r, _c, _ctr, listed_raw, _skip in by_q_sites[q]:
                    listed = _safe_json(listed_raw, [])
                    if not listed:
                        continue
                    st = pkg_status.get(pkg)
                    if st is None:
                        q_un += 1
                    else:
                        q_sc += 1
                        q_off += int(st['offset_over'])
                        q_w += int(st['width_over'])
                        q_s += int(st['spacing_over'])
                        q_ok += int(st['compliant'])
                q_metrics = _compute_block_metrics(q_sc, q_un, q_off, q_w, q_s, q_ok)
                if q in (1, 2, 3, 4):
                    quadrant_metrics[q] = q_metrics
                tot_sc += q_sc; tot_un += q_un; tot_off += q_off
                tot_w += q_w; tot_s += q_s; tot_ok += q_ok
            for q in (1, 2, 3, 4):
                quadrant_metrics.setdefault(q, None)
            total_metrics = _compute_block_metrics(tot_sc, tot_un, tot_off, tot_w, tot_s, tot_ok)
        elif pkg_quad_rc and len(pkg_quad_rc) == len(pkg_status):
            # Supplement Mode from a four-quadrant run: package IDs carry q:r:c.
            quadrant_metrics = {}
            tot_sc = tot_off = tot_w = tot_s = tot_ok = 0
            for q in (1, 2, 3, 4):
                q_pkgs = [p for p, (pq, _, _) in pkg_quad_rc.items() if pq == q]
                q_sc = len(q_pkgs)
                q_off = sum(int(pkg_status[p]['offset_over']) for p in q_pkgs)
                q_w = sum(int(pkg_status[p]['width_over']) for p in q_pkgs)
                q_s = sum(int(pkg_status[p]['spacing_over']) for p in q_pkgs)
                q_ok = sum(int(pkg_status[p]['compliant']) for p in q_pkgs)
                quadrant_metrics[q] = _compute_block_metrics(q_sc, 0, q_off, q_w, q_s, q_ok)
                tot_sc += q_sc; tot_off += q_off; tot_w += q_w; tot_s += q_s; tot_ok += q_ok
            skipped_total = int(meta.get('skipped_packages') or 0)
            total_metrics = _compute_block_metrics(tot_sc, skipped_total, tot_off, tot_w, tot_s, tot_ok)
        else:
            tot_sc = len(pkg_status)
            skipped_total = int(meta.get('skipped_packages') or 0)
            tot_off = sum(int(st['offset_over']) for st in pkg_status.values())
            tot_w = sum(int(st['width_over']) for st in pkg_status.values())
            tot_s = sum(int(st['spacing_over']) for st in pkg_status.values())
            tot_ok = sum(int(st['compliant']) for st in pkg_status.values())
            total_metrics = _compute_block_metrics(tot_sc, skipped_total, tot_off, tot_w, tot_s, tot_ok)

        # 1. Write Yield Report Excel directly beside output OAS.
        excel_target = yield_excel_path(out, lot_id=lot_id, side=side)
        excel_written = _write_yield_excel(
            excel_target,
            inspection_time=ts,
            recipe=recipe,
            lot_id=lot_id,
            machine_id=machine_id,
            total_metrics=total_metrics,
            quadrant_metrics=quadrant_metrics,
            archive_dir=arch,
            stop=stop,
            log=log,
        )

        # 2. Write Chip Failure Check TXT Map(s) for THIS single side directly beside output OAS.
        wafer_str = f'{lot_id}-{side}' if (lot_id and side) else lot_id
        written_maps = []
        if has_board_sites:
            xd_mm, yd_mm = _infer_step_mm_from_board_sites(site_rows, nominal_geom)
            xd_str = txt_xdies or _format_step_mm(xd_mm)
            yd_str = txt_ydies or _format_step_mm(yd_mm)
            by_q_sites = {}
            for row in site_rows:
                q = int(row[1])
                by_q_sites.setdefault(q, []).append(row)

            # Match discovered input TXT maps to quadrants 1..4 if present.
            # Only entries without an inferred quadrant index may fill remaining slots (never duplicate Q1 into Q2).
            in_maps_by_q = {}
            unassigned = []
            for item in input_maps:
                iq, _ = _infer_quadrant_from_txt_name(item['name'])
                if iq in (1, 2, 3, 4):
                    if iq not in in_maps_by_q:
                        in_maps_by_q[iq] = item
                else:
                    unassigned.append(item)
            if len(in_maps_by_q) < 4 and unassigned:
                for q in (1, 2, 3, 4):
                    if q not in in_maps_by_q and unassigned:
                        in_maps_by_q[q] = unassigned.pop(0)

            for q in sorted(by_q_sites):
                q_rows = by_q_sites.get(q, [])
                if not q_rows and q not in in_maps_by_q:
                    continue
                rc_status = {}
                active_rcs = []
                for pkg, _q, r, c, _ctr, listed_raw, _skip in q_rows:
                    if _safe_json(listed_raw, []):
                        active_rcs.append((r, c))
                    st = pkg_status.get(pkg)
                    if st is not None:
                        rc_status[(r, c)] = st
                active_bounds = (
                    (min(r for r, _ in active_rcs), max(r for r, _ in active_rcs),
                     min(c for _, c in active_rcs), max(c for _, c in active_rcs))
                    if active_rcs else None
                )
                in_map = in_maps_by_q.get(q)
                if in_map is not None:
                    grid = _apply_ws_to_input_map(in_map, rc_status, active_bounds)
                    hdr = dict(in_map['headers'])
                    hdr.setdefault('DEVICE', recipe)
                    hdr.setdefault('LOT', lot_id)
                    hdr.setdefault('WAFER', wafer_str)
                    hdr.setdefault('FNLOC', '180')
                    hdr.setdefault('BCEQU', '000')
                    hdr.setdefault('REFPX', '0')
                    hdr.setdefault('REFPY', '0')
                    hdr.setdefault('DUTMS', 'MM')
                    hdr.setdefault('XDIES', xd_str)
                    hdr.setdefault('YDIES', yd_str)
                    fname = _sanitize_filename_part(Path(in_map['name']).name) or _txt_map_filename(
                        out_base or out.stem, side, q, lot_id=lot_id,
                    )
                else:
                    grid = _synthesize_quadrant_grid(q_rows, pkg_status)
                    hdr = dict(
                        DEVICE=recipe, LOT=lot_id, WAFER=wafer_str, FNLOC='180',
                        BCEQU='000', REFPX='0', REFPY='0', DUTMS='MM',
                        XDIES=xd_str, YDIES=yd_str,
                    )
                    fname = _txt_map_filename(out_base or out.stem, side, q, lot_id=lot_id)
                if grid:
                    payload = _format_txt_map_content(hdr, grid)
                    written_maps.append(_write_txt_atomic(
                        out.with_name(fname), payload, archive_dir=arch, stop=stop, log=log,
                    ))
        elif pkg_quad_rc and len(pkg_quad_rc) == len(pkg_status):
            # Supplement Mode from four-quadrant run: build map for each populated quadrant.
            _, _, xd_mm, yd_mm, _ = _infer_step_and_grid_from_packages(pkg_positions, nominal_geom)
            xd_str = txt_xdies or _format_step_mm(xd_mm)
            yd_str = txt_ydies or _format_step_mm(yd_mm)
            in_maps_by_q = {}
            for item in input_maps:
                iq, _ = _infer_quadrant_from_txt_name(item['name'])
                if iq in (1, 2, 3, 4) and iq not in in_maps_by_q:
                    in_maps_by_q[iq] = item
            for q in sorted({pq for pq, _, _ in pkg_quad_rc.values()} | set(in_maps_by_q)):
                rc_status = {
                    (r, c): pkg_status[p]
                    for p, (pq, r, c) in pkg_quad_rc.items()
                    if pq == q
                }
                in_map = in_maps_by_q.get(q)
                if in_map is not None:
                    grid = _apply_ws_to_input_map(in_map, rc_status, None)
                    hdr = dict(in_map['headers'])
                    hdr.setdefault('DEVICE', recipe)
                    hdr.setdefault('LOT', lot_id)
                    hdr.setdefault('WAFER', wafer_str)
                    hdr.setdefault('FNLOC', '180')
                    hdr.setdefault('BCEQU', '000')
                    hdr.setdefault('REFPX', '0')
                    hdr.setdefault('REFPY', '0')
                    hdr.setdefault('DUTMS', 'MM')
                    hdr.setdefault('XDIES', xd_str)
                    hdr.setdefault('YDIES', yd_str)
                    fname = _sanitize_filename_part(Path(in_map['name']).name) or _txt_map_filename(
                        out_base or out.stem, side, q, lot_id=lot_id,
                    )
                else:
                    max_r = max((r for r, _ in rc_status), default=-1)
                    max_c = max((c for _, c in rc_status), default=-1)
                    if max_r < 0 or max_c < 0:
                        continue
                    grid = [[CODE_EMPTY for _ in range(max_c + 1)] for _ in range(max_r + 1)]
                    for (r, c), st in rc_status.items():
                        grid[r][c] = (
                            CODE_WIDTH_FAIL if st['width_over']
                            else (CODE_SPACE_FAIL if st['spacing_over'] else CODE_PASS)
                        )
                    hdr = dict(
                        DEVICE=recipe, LOT=lot_id, WAFER=wafer_str, FNLOC='180',
                        BCEQU='000', REFPX='0', REFPY='0', DUTMS='MM',
                        XDIES=xd_str, YDIES=yd_str,
                    )
                    fname = _txt_map_filename(out_base or out.stem, side, q, lot_id=lot_id)
                if grid:
                    payload = _format_txt_map_content(hdr, grid)
                    written_maps.append(_write_txt_atomic(
                        out.with_name(fname), payload, archive_dir=arch, stop=stop, log=log,
                    ))
        else:
            # Non-quadrant panel run: single panel TXT map.
            rowct, colct, xd_mm, yd_mm, rc_map = _infer_step_and_grid_from_packages(pkg_positions, nominal_geom)
            xd_str = txt_xdies or _format_step_mm(xd_mm)
            yd_str = txt_ydies or _format_step_mm(yd_mm)
            if input_maps:
                in_map = input_maps[0]
                rc_status = {rc: pkg_status[p] for p, rc in rc_map.items() if p in pkg_status}
                non_q_bounds = (0, rowct - 1, 0, colct - 1) if (rowct > 0 and colct > 0) else None
                grid = _apply_ws_to_input_map(in_map, rc_status, non_q_bounds)
                hdr = dict(in_map['headers'])
                hdr.setdefault('DEVICE', recipe)
                hdr.setdefault('LOT', lot_id)
                hdr.setdefault('WAFER', wafer_str)
                hdr.setdefault('FNLOC', '180')
                hdr.setdefault('BCEQU', '000')
                hdr.setdefault('REFPX', '0')
                hdr.setdefault('REFPY', '0')
                hdr.setdefault('DUTMS', 'MM')
                hdr.setdefault('XDIES', xd_str)
                hdr.setdefault('YDIES', yd_str)
                fname = _sanitize_filename_part(Path(in_map['name']).name) or _txt_map_filename(
                    out_base or out.stem, side, 1, lot_id=lot_id,
                )
            else:
                if rowct > 0 and colct > 0:
                    grid = [[CODE_EMPTY for _ in range(colct)] for _ in range(rowct)]
                    for pkg_id, (r, c) in rc_map.items():
                        st = pkg_status.get(pkg_id)
                        if st is None:
                            continue
                        grid[r][c] = (
                            CODE_WIDTH_FAIL if st['width_over']
                            else (CODE_SPACE_FAIL if st['spacing_over'] else CODE_PASS)
                        )
                else:
                    grid = []
                hdr = dict(
                    DEVICE=recipe, LOT=lot_id, WAFER=wafer_str, FNLOC='180',
                    BCEQU='000', REFPX='0', REFPY='0', DUTMS='MM',
                    XDIES=xd_str, YDIES=yd_str,
                )
                fname = _txt_map_filename(out_base or out.stem, side, 1, lot_id=lot_id)
            if grid:
                payload = _format_txt_map_content(hdr, grid)
                written_maps.append(_write_txt_atomic(
                    out.with_name(fname), payload, archive_dir=arch, stop=stop, log=log,
                ))

        return dict(
            yield_excel=str(excel_written),
            txt_maps=[str(p) for p in written_maps],
            side=side,
            lot_id=lot_id,
            recipe=recipe,
            machine_id=machine_id,
            summary=total_metrics,
            quadrants=quadrant_metrics,
        )
    finally:
        if own_db:
            db.close()
