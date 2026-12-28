"""Analyze real panel Mark positions and sizes from machine scan input files.

Zero-Qt, pure-Python module that discovers and interprets machine-exported Mark and
coordinate-conversion files inside a RealDataAnalyse project/measurement folder:

- ``Partition0_MoveMarkPos.csv`` (and optional ``Partition1..4_MoveMarkPos.csv`` / ``*_MoveMarkPos.csv``):
  Columns ``层名, 位置X, 位置Y`` in mm. ``Partition0_MoveMarkPos.csv`` is already in the unified
  panel board coordinate frame (X right, Y up, origin at ``RefZeroActualPosFlag``, rotated by
  ``RefAngle``) — identical to RealDataAnalyse's output OAS coordinate system after ``* 1000`` (μm).
  Non-empty ``Partition1..4_MoveMarkPos.csv`` files are aligned to the global board frame via
  ``TransRecord.csv`` (or ``TransInfo.txt`` ``RefAngle - Rotate_q``).
- ``TransInfo.txt``:
  Contains ``RefZeroActualPosFlag`` (0.1 μm), ``RefAngle`` (1e-6 rad), and per-partition
  ``Rotate`` (1e-6 rad), ``Mark`` (0.1 μm, already rotated by ``RefAngle``, Y-down), and
  ``MoveMark`` (``x1,y1,x2,y2,x3,y3;...;层名``, 0.1 μm, rotated by ``RefAngle``, Y-down).
  Converts to panel board μm via ``X = (x - rx) / 10``, ``Y = -(y - ry) / 10``.
  For 2-point closed circles (``p3 == p1, p2 != p1``), derives ``形状 = '圆形'`` and
  ``DX = DY = hypot(p2 - p1)``.
- ``OrigTransInfo.txt``:
  Contains raw unrotated machine-stage ``Mark`` (actual + theory), ``MoveMark`` (exact unrotated
  shape geometry without post-rotation 0.1 μm rounding jitter), ``RefZeroMarkActualPosFlag``,
  and ``Rotate`` (positive 1e-6 rad, opposite sign to ``TransInfo.RefAngle``).
- ``*_MarkPos.csv``:
  Columns ``位置X, 位置Y`` in raw unrotated machine-stage mm (X right, Y down). Converted to panel
  board μm using ``TransInfo.txt`` ``RefAngle`` & ``RefZeroActualPosFlag`` (0.01–0.16 μm verified
  against ``Partition0_MoveMarkPos.csv``), or fallback via ``OrigTransInfo.txt`` + ``TransRecord.csv``.
- ``TransRecord.csv``:
  Contains ``偏移, ox, oy`` (mm) and ``区域0..4旋转角度`` (deg).

Display-only in V177: does not perform any OAS/GDS drawing or modify downstream batch calculations.
Missing fields are strictly left empty (``''`` / ``None``).
"""
from __future__ import annotations

import csv
import math
from pathlib import Path
import re

from . import quadrants

MARK_TABLE_HEADERS = ('Mark名称', '形状', 'X (μm)', 'Y (μm)', 'DX (μm)', 'DY (μm)')

_SKIP_DIR_NAMES = frozenset({
    'output', 'cache', 'tasks', 'logs', 'template', 'layerdef', 'layer_def',
    'collectimage', '__pycache__',
})
_PARTITION_MOVE_RE = re.compile(r'^partition\s*([0-4])[\s_-]*movemarkpos$', re.IGNORECASE)
_ROT_LABEL_RE = re.compile(r'^区域\s*([0-4])\s*旋转角度$')
_TRANSINFO_SECTIONS = frozenset({
    'TransInfoType', 'DividerToFour', 'RefZeroActualPosFlag', 'RefAngle',
    'MoveMark', 'PartitionType', 'Mark', 'Rotate', 'ChipPos', 'TransInfo',
})
_ORIG_SECTIONS = frozenset({
    'TransInfoType', 'RefZeroTheoryPosFlag', 'PartitionType',
    'RefZeroMarkActualPosFlag', 'Rotate', 'Mark', 'MoveMark', 'ChipPos', 'TransInfo',
})
_DEDUP_TOL_UM = 50.0


def _decode_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        text = raw.decode('utf-16', errors='replace')
    else:
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('gb18030', errors='replace')
    return text.replace('\x00', '')


def _safe_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v if math.isfinite(v) else None
    text = str(value).strip()
    if not text:
        return None
    try:
        v = float(text)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def format_mark_number(value) -> str:
    """Format an optional numeric Mark value in μm with 3 decimals (blank if None)."""
    num = _safe_float(value)
    if num is None:
        return ''
    if abs(num) < 5e-4:
        num = 0.0
    return f'{num:.3f}'


def normalize_mark_record(raw: dict) -> dict:
    """Normalize one Mark table record dict into canonical serializable form."""
    if not isinstance(raw, dict):
        return dict(name='', shape='', x_um=None, y_um=None, dx_um=None, dy_um=None)
    name = str(raw.get('name', '') or '').strip()
    shape = str(raw.get('shape', '') or '').strip()
    x_um = _safe_float(raw.get('x_um'))
    y_um = _safe_float(raw.get('y_um'))
    dx_um = _safe_float(raw.get('dx_um'))
    dy_um = _safe_float(raw.get('dy_um'))
    if dx_um is not None and dx_um < 0:
        dx_um = None
    if dy_um is not None and dy_um < 0:
        dy_um = None
    rec = dict(
        name=name,
        shape=shape,
        x_um=round(x_um, 4) if x_um is not None else None,
        y_um=round(y_um, 4) if y_um is not None else None,
        dx_um=round(dx_um, 4) if dx_um is not None else None,
        dy_um=round(dy_um, 4) if dy_um is not None else None,
    )
    if raw.get('source'):
        rec['source'] = str(raw['source'])
    return rec


def normalize_mark_list(items) -> list[dict]:
    """Normalize a list of Mark records, skipping completely blank rows."""
    if not isinstance(items, (list, tuple)):
        return []
    out = []
    for item in items:
        rec = normalize_mark_record(item)
        if any(rec[k] not in ('', None) for k in ('name', 'shape', 'x_um', 'y_um', 'dx_um', 'dy_um')):
            out.append(rec)
    return out


def _is_move_mark_pos_file(path: Path) -> bool:
    if not path.is_file() or path.suffix.lower() != '.csv':
        return False
    stem = path.stem.casefold()
    return stem.endswith('_movemarkpos') or stem == 'movemarkpos'


def _is_mark_pos_file(path: Path) -> bool:
    if not path.is_file() or path.suffix.lower() != '.csv':
        return False
    stem = path.stem.casefold()
    if stem.endswith('_movemarkpos') or stem == 'movemarkpos':
        return False
    return stem.endswith('_markpos') or stem == 'markpos'


def is_mark_sidecar_file(path) -> bool:
    """Return True if ``path`` is a Mark/coordinate/statistics CSV sidecar (never a DIE measurement table)."""
    p = Path(path)
    if p.suffix.lower() != '.csv':
        return False
    stem = p.stem.casefold()
    return (
        stem.endswith('_movemarkpos')
        or stem == 'movemarkpos'
        or stem.endswith('_markpos')
        or stem == 'markpos'
        or stem == 'transrecord'
        or stem.endswith('_strstatisticalinfo')
    )


def _move_mark_partition_index(path: Path) -> int | None:
    m = _PARTITION_MOVE_RE.match(path.stem.strip())
    return int(m.group(1)) if m else None


def _scan_dir_for_mark_files(directory: Path, *, boundary_root: Path | None = None) -> dict | None:
    if not directory.is_dir():
        return None
    try:
        resolved_dir = directory.resolve()
    except OSError:
        return None
    if boundary_root is not None:
        try:
            if not resolved_dir.is_relative_to(boundary_root):
                return None
        except OSError:
            return None

    move_files: list[Path] = []
    mark_files: list[Path] = []
    trans_info: Path | None = None
    orig_trans_info: Path | None = None
    trans_record: Path | None = None

    try:
        children = sorted(resolved_dir.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        return None

    for child in children:
        if child.name.startswith('.') or child.is_symlink() or not child.is_file():
            continue
        low = child.name.casefold()
        if low == 'transinfo.txt':
            trans_info = child
        elif low == 'origtransinfo.txt':
            orig_trans_info = child
        elif low == 'transrecord.csv':
            trans_record = child
        elif _is_move_mark_pos_file(child):
            move_files.append(child)
        elif _is_mark_pos_file(child):
            mark_files.append(child)

    if not (move_files or mark_files or trans_info or orig_trans_info or trans_record):
        return None

    def _move_sort_key(p: Path):
        q = _move_mark_partition_index(p)
        return (0 if q == 0 else (1 if q is not None else 2), q if q is not None else 99, p.name.casefold())

    move_files.sort(key=_move_sort_key)
    mark_files.sort(key=lambda p: p.name.casefold())
    return dict(
        directory=resolved_dir,
        move_mark_files=move_files,
        mark_pos_files=mark_files,
        trans_info=trans_info,
        orig_trans_info=orig_trans_info,
        trans_record=trans_record,
    )


def discover_mark_sources(search_dirs: list[Path], *, project_root: Path | None = None) -> dict | None:
    """Locate the primary input directory containing MarkPos / MoveMarkPos / TransInfo files."""
    boundary = None
    if project_root is not None:
        try:
            boundary = Path(project_root).resolve()
        except OSError:
            boundary = None

    seen: set[Path] = set()
    candidates: list[Path] = []

    def _push(d: Path):
        try:
            rd = Path(d).resolve()
        except OSError:
            return
        if rd in seen or not rd.is_dir():
            return
        if boundary is not None and not rd.is_relative_to(boundary):
            return
        seen.add(rd)
        candidates.append(rd)

    for raw in search_dirs:
        if not raw:
            continue
        p = Path(raw)
        if not p.is_dir():
            continue
        _push(p)
        try:
            subs = sorted(p.iterdir(), key=lambda c: c.name.casefold())
        except OSError:
            subs = []
        for sub in subs:
            if sub.name.startswith('.') or sub.is_symlink() or not sub.is_dir():
                continue
            if sub.name.casefold() in _SKIP_DIR_NAMES:
                continue
            _push(sub)

    best = None
    best_score = -1
    for cand in candidates:
        found = _scan_dir_for_mark_files(cand, boundary_root=boundary)
        if found is None:
            continue
        # Score richness so a folder containing actual MarkPos/MoveMarkPos/TransInfo beats a
        # bare TransRecord-only directory, while keeping earlier search_dirs priority on ties.
        score = (
            (4 if found['move_mark_files'] else 0)
            + (3 if found['mark_pos_files'] else 0)
            + (2 if found['trans_info'] else 0)
            + (1 if found['orig_trans_info'] else 0)
            + (1 if found['trans_record'] else 0)
        )
        if score > best_score:
            best = found
            best_score = score
            # Early exit if we already found MoveMarkPos or MarkPos alongside TransInfo.
            if found['move_mark_files'] and found['trans_info']:
                break
    return best


def parse_trans_record_full(path: Path) -> dict:
    """Parse TransRecord.csv returning optional origin (mm) and per-partition angles (deg)."""
    origin = None
    angles: dict[int, float] = {}
    for row in csv.reader(_decode_text(path).splitlines()):
        if not row:
            continue
        label = str(row[0]).strip()
        if label == '偏移' and len(row) >= 3:
            ox = _safe_float(row[1])
            oy = _safe_float(row[2])
            if ox is not None and oy is not None:
                origin = (ox, oy)
        else:
            m = _ROT_LABEL_RE.match(label)
            if m and len(row) >= 2:
                ang = _safe_float(row[1])
                if ang is not None and abs(ang) <= 360.0:
                    angles[int(m.group(1))] = ang
    return dict(origin=origin, angles=angles)


def _analyze_movemark_geometry(pts_um: list[tuple[float, float]], rot_rad: float = 0.0) -> tuple[float, float, str, float | None, float | None]:
    """Derive (center_x_um, center_y_um, shape, dx_um, dy_um) from MoveMark coordinate vertices."""
    n = len(pts_um)
    if n == 0:
        raise ValueError('MoveMark 坐标为空')
    if n == 1:
        return pts_um[0][0], pts_um[0][1], '', None, None

    if n == 3 and abs(pts_um[2][0] - pts_um[0][0]) <= 1e-6 and abs(pts_um[2][1] - pts_um[0][1]) <= 1e-6:
        # Machine 2-point closed circle representation: p1 -> opposite p2 -> p1.
        cx = 0.5 * (pts_um[0][0] + pts_um[1][0])
        cy = 0.5 * (pts_um[0][1] + pts_um[1][1])
        diam = math.hypot(pts_um[1][0] - pts_um[0][0], pts_um[1][1] - pts_um[0][1])
        if diam > 1e-6:
            return cx, cy, '圆形', diam, diam
        return cx, cy, '', None, None

    if n == 2:
        cx = 0.5 * (pts_um[0][0] + pts_um[1][0])
        cy = 0.5 * (pts_um[0][1] + pts_um[1][1])
        vx = pts_um[1][0] - pts_um[0][0]
        vy = pts_um[1][1] - pts_um[0][1]
        co, si = math.cos(-rot_rad), math.sin(-rot_rad)
        du = abs(co * vx - si * vy)
        dv = abs(si * vx + co * vy)
        if du > 1e-3 and dv <= 1e-3:
            return cx, cy, '圆形', du, du
        if dv > 1e-3 and du <= 1e-3:
            return cx, cy, '圆形', dv, dv
        if du > 1e-3 and dv > 1e-3:
            return cx, cy, '', du, dv
        return cx, cy, '', None, None

    # n >= 4 (or n == 3 non-closed): strip closing duplicate vertex if present.
    verts = list(pts_um)
    if len(verts) > 2 and abs(verts[-1][0] - verts[0][0]) <= 1e-6 and abs(verts[-1][1] - verts[0][1]) <= 1e-6:
        verts.pop()
    mx = sum(p[0] for p in verts) / len(verts)
    my = sum(p[1] for p in verts) / len(verts)
    co, si = math.cos(-rot_rad), math.sin(-rot_rad)
    us = [co * (p[0] - mx) - si * (p[1] - my) for p in verts]
    vs = [si * (p[0] - mx) + co * (p[1] - my) for p in verts]
    u0, u1 = min(us), max(us)
    v0, v1 = min(vs), max(vs)
    dx = u1 - u0
    dy = v1 - v0
    # Re-project bbox center back into rotated frame.
    cu, cv = 0.5 * (u0 + u1), 0.5 * (v0 + v1)
    co_f, si_f = math.cos(rot_rad), math.sin(rot_rad)
    cx = mx + co_f * cu - si_f * cv
    cy = my + si_f * cu + co_f * cv
    shape = ''
    if len(verts) == 4 and dx > 1e-3 and dy > 1e-3:
        # Check if all 4 vertices sit on the de-rotated bounding box corners -> rectangle.
        tol = max(0.5, 1e-3 * max(dx, dy))
        if all((abs(u - u0) <= tol or abs(u - u1) <= tol) and (abs(v - v0) <= tol or abs(v - v1) <= tol)
               for u, v in zip(us, vs)):
            shape = '矩形'
    return cx, cy, shape, (dx if dx > 1e-6 else None), (dy if dy > 1e-6 else None)


def _parse_movemark_line(line: str, rot_rad: float = 0.0) -> dict | None:
    parts = line.split(';')
    if not parts or not parts[0].strip():
        return None
    raw_nums = [tok.strip() for tok in parts[0].split(',') if tok.strip()]
    if len(raw_nums) < 2 or len(raw_nums) % 2 != 0:
        return None
    pts_um: list[tuple[float, float]] = []
    for i in range(0, len(raw_nums), 2):
        x = _safe_float(raw_nums[i])
        y = _safe_float(raw_nums[i + 1])
        if x is None or y is None:
            return None
        # TransInfo / OrigTransInfo integer coordinates are in 0.1 μm (1/10000 mm).
        pts_um.append((x / 10.0, y / 10.0))
    cx, cy, shape, dx, dy = _analyze_movemark_geometry(pts_um, rot_rad=rot_rad)
    layer_name = parts[2].strip() if len(parts) >= 3 else ''
    return dict(
        layer_name=layer_name,
        raw_x_um=cx,
        raw_y_um=cy,
        shape=shape,
        dx_um=dx,
        dy_um=dy,
    )


def parse_trans_info_marks(path: Path) -> dict:
    """Parse Mark, MoveMark, RefZeroActualPosFlag, RefAngle, and Rotate from TransInfo.txt."""
    ref_zero_um = None
    ref_angle_rad = None
    rotates_rad: dict[int, float] = {}
    marks_by_q: dict[int, list[tuple[float, float]]] = {}
    moves_by_q: dict[int, list[dict]] = {}

    section = None
    cur_q = 0
    for raw_line in _decode_text(path).splitlines():
        s = raw_line.strip()
        if not s:
            continue
        if s in _TRANSINFO_SECTIONS:
            section = s
            continue
        if section == 'TransInfo':
            # Skip bulk package rows quickly; header sections appear before/between TransInfo blocks.
            continue
        if section == 'RefZeroActualPosFlag':
            vals = s.split(',')
            if len(vals) >= 2:
                rx, ry = _safe_float(vals[0]), _safe_float(vals[1])
                if rx is not None and ry is not None:
                    ref_zero_um = (rx / 10.0, ry / 10.0)
            section = None
        elif section == 'RefAngle':
            ang = _safe_float(s)
            if ang is not None:
                ref_angle_rad = ang * 1e-6
            section = None
        elif section == 'PartitionType':
            qv = _safe_float(s)
            if qv is not None:
                cur_q = int(round(qv))
            section = None
        elif section == 'Rotate':
            rv = _safe_float(s)
            if rv is not None:
                rotates_rad[cur_q] = rv * 1e-6
            section = None
        elif section == 'Mark':
            vals = s.split(',')
            if len(vals) >= 2:
                mx, my = _safe_float(vals[0]), _safe_float(vals[1])
                if mx is not None and my is not None:
                    marks_by_q.setdefault(cur_q, []).append((mx / 10.0, my / 10.0))
        elif section == 'MoveMark':
            rot_use = ref_angle_rad if ref_angle_rad is not None else rotates_rad.get(cur_q, 0.0)
            parsed = _parse_movemark_line(s, rot_rad=rot_use)
            if parsed is not None:
                moves_by_q.setdefault(cur_q, []).append(parsed)

    return dict(
        ref_zero_um=ref_zero_um,
        ref_angle_rad=ref_angle_rad,
        rotates_rad=rotates_rad,
        marks_by_q=marks_by_q,
        moves_by_q=moves_by_q,
    )


def parse_orig_trans_info_marks(path: Path) -> dict:
    """Parse raw machine-frame Mark, MoveMark, RefZeroMarkActualPosFlag, and Rotate from OrigTransInfo.txt."""
    ref_zero_theory_um = None
    ref_zero_actual_um = None
    rotate_rad = None
    marks: list[tuple[float, float]] = []
    moves: list[dict] = []

    section = None
    cur_q = 0
    for raw_line in _decode_text(path).splitlines():
        s = raw_line.strip()
        if not s:
            continue
        if s in _ORIG_SECTIONS:
            section = s
            continue
        if section == 'TransInfo':
            continue
        if section == 'PartitionType':
            qv = _safe_float(s)
            if qv is not None:
                cur_q = int(round(qv))
            section = None
        elif section == 'RefZeroTheoryPosFlag':
            vals = s.split(',')
            if len(vals) >= 2:
                rx, ry = _safe_float(vals[0]), _safe_float(vals[1])
                if rx is not None and ry is not None:
                    ref_zero_theory_um = (rx / 10.0, ry / 10.0)
            section = None
        elif section == 'RefZeroMarkActualPosFlag':
            vals = s.split(',')
            if len(vals) >= 2:
                rx, ry = _safe_float(vals[0]), _safe_float(vals[1])
                if rx is not None and ry is not None:
                    ref_zero_actual_um = (rx / 10.0, ry / 10.0)
            section = None
        elif section == 'Rotate':
            rv = _safe_float(s)
            if rv is not None and (rotate_rad is None or cur_q == 0):
                rotate_rad = rv * 1e-6
            section = None
        elif section == 'Mark':
            vals = s.split(',')
            if len(vals) >= 2:
                mx, my = _safe_float(vals[0]), _safe_float(vals[1])
                if mx is not None and my is not None:
                    marks.append((mx / 10.0, my / 10.0))
        elif section == 'MoveMark':
            # OrigTransInfo MoveMarks are in unrotated axis-aligned machine coordinates.
            parsed = _parse_movemark_line(s, rot_rad=0.0)
            if parsed is not None:
                moves.append(parsed)

    return dict(
        ref_zero_theory_um=ref_zero_theory_um,
        ref_zero_actual_um=ref_zero_actual_um,
        rotate_rad=rotate_rad,
        marks=marks,
        moves=moves,
    )


def _find_csv_col(headers: list[str], candidates: tuple[str, ...], *, exclude_tokens: tuple[str, ...] = ()) -> int | None:
    norm = [h.strip().casefold() for h in headers]
    excl = tuple(e.casefold() for e in exclude_tokens)

    def _excluded(h: str) -> bool:
        if not excl:
            return False
        parts = [tok for tok in re.split(r'[^a-z0-9\u4e00-\u9fff]+', h) if tok]
        return any(e in parts or h == e for e in excl)

    for cand in candidates:
        c = cand.casefold()
        for idx, h in enumerate(norm):
            if h == c and not _excluded(h):
                return idx
    for cand in candidates:
        c = cand.casefold()
        if len(c) <= 1 and c.isascii():
            # Never substring-match single ASCII letters (e.g. 'x' in 'index'/'dx' or 'y' in 'layer'/'dy').
            continue
        for idx, h in enumerate(norm):
            if c in h and not _excluded(h):
                return idx
    # Token-boundary fallback for single-letter axes like 'x_mm', 'pos_x', 'center_x' (excluding dx/dy/index/layer).
    for cand in candidates:
        c = cand.casefold()
        if len(c) == 1 and c.isascii():
            pat = re.compile(rf'(?:^|[_\-\s(\[])({re.escape(c)})(?:$|[_\-\s)\]])|(?:pos|center|coord){re.escape(c)}$')
            for idx, h in enumerate(norm):
                if not _excluded(h) and pat.search(h):
                    return idx
    return None


def parse_move_mark_pos_csv(path: Path) -> list[dict]:
    """Parse ``Partition*_MoveMarkPos.csv`` (columns: ``层名, 位置X, 位置Y`` in mm)."""
    rows = list(csv.reader(_decode_text(path).splitlines()))
    if not rows:
        return []
    header = rows[0]
    col_name = _find_csv_col(header, ('层名', 'Mark名称', '名称', 'layer', 'name'))
    col_x = _find_csv_col(header, ('位置X', 'X', 'PosX', 'X(mm)', 'X (mm)'), exclude_tokens=('dx', 'width'))
    col_y = _find_csv_col(header, ('位置Y', 'Y', 'PosY', 'Y(mm)', 'Y (mm)'), exclude_tokens=('dy', 'height'))
    if col_x is None or col_y is None:
        return []
    col_shape = _find_csv_col(header, ('形状', 'shape'))
    col_dx = _find_csv_col(header, ('DX', '宽', 'width'))
    col_dy = _find_csv_col(header, ('DY', '高', 'height'))
    part_q = _move_mark_partition_index(path)

    out = []
    for row in rows[1:]:
        if not row or max(col_x, col_y) >= len(row):
            continue
        xv = _safe_float(row[col_x])
        yv = _safe_float(row[col_y])
        if xv is None or yv is None:
            continue
        name = row[col_name].strip() if (col_name is not None and col_name < len(row)) else ''
        shape = row[col_shape].strip() if (col_shape is not None and col_shape < len(row)) else ''
        dx = _safe_float(row[col_dx]) if (col_dx is not None and col_dx < len(row)) else None
        dy = _safe_float(row[col_dy]) if (col_dy is not None and col_dy < len(row)) else None
        out.append(dict(
            layer_name=name,
            shape=shape,
            x_mm=xv,
            y_mm=yv,
            dx_um=(dx * 1000.0 if (dx is not None and dx > 0 and 'mm' in header[col_dx].casefold()) else dx),
            dy_um=(dy * 1000.0 if (dy is not None and dy > 0 and 'mm' in header[col_dy].casefold()) else dy),
            partition=part_q,
            source=path.name,
        ))
    return out


def parse_mark_pos_csv(path: Path) -> list[dict]:
    """Parse ``*_MarkPos.csv`` (raw machine coordinates ``位置X, 位置Y`` in mm)."""
    rows = list(csv.reader(_decode_text(path).splitlines()))
    if not rows:
        return []
    header = rows[0]
    col_name = _find_csv_col(header, ('层名', 'Mark名称', '名称', 'layer', 'name'))
    col_x = _find_csv_col(header, ('位置X', 'X', 'PosX', 'X(mm)', 'X (mm)'), exclude_tokens=('dx', 'width'))
    col_y = _find_csv_col(header, ('位置Y', 'Y', 'PosY', 'Y(mm)', 'Y (mm)'), exclude_tokens=('dy', 'height'))
    if col_x is None or col_y is None:
        return []
    col_shape = _find_csv_col(header, ('形状', 'shape'))
    col_dx = _find_csv_col(header, ('DX', '宽', 'width'))
    col_dy = _find_csv_col(header, ('DY', '高', 'height'))

    out = []
    for row in rows[1:]:
        if not row or max(col_x, col_y) >= len(row):
            continue
        xv = _safe_float(row[col_x])
        yv = _safe_float(row[col_y])
        if xv is None or yv is None:
            continue
        name = row[col_name].strip() if (col_name is not None and col_name < len(row)) else ''
        shape = row[col_shape].strip() if (col_shape is not None and col_shape < len(row)) else ''
        dx = _safe_float(row[col_dx]) if (col_dx is not None and col_dx < len(row)) else None
        dy = _safe_float(row[col_dy]) if (col_dy is not None and col_dy < len(row)) else None
        out.append(dict(
            layer_name=name,
            shape=shape,
            x_mm=xv,
            y_mm=yv,
            dx_um=(dx * 1000.0 if (dx is not None and dx > 0 and 'mm' in header[col_dx].casefold()) else dx),
            dy_um=(dy * 1000.0 if (dy is not None and dy > 0 and 'mm' in header[col_dy].casefold()) else dy),
            source=path.name,
        ))
    return out


def _rotate_machine_to_board_um(
    x_um: float,
    y_um: float,
    *,
    angle_rad: float,
    ref_zero_um: tuple[float, float],
) -> tuple[float, float]:
    """Rotate raw machine-frame point (μm, Y-down) by ``angle_rad`` and shift to panel board μm (Y-up)."""
    co, si = math.cos(angle_rad), math.sin(angle_rad)
    rx = co * x_um - si * y_um
    ry = si * x_um + co * y_um
    return rx - ref_zero_um[0], -(ry - ref_zero_um[1])


def _partition_board_to_global_um(
    x_mm: float,
    y_mm: float,
    partition: int | None,
    *,
    trans_record: dict | None,
    trans_info: dict | None,
) -> tuple[float, float]:
    """Convert a MoveMarkPos point (mm) from Partition ``q`` into the unified global board frame (μm)."""
    if partition in (None, 0):
        return x_mm * 1000.0, y_mm * 1000.0

    # For Partition 1..4, align via TransRecord.csv if available, else TransInfo.txt (RefAngle - Rotate_q).
    origin = None
    angle_rad = None
    if trans_record and trans_record.get('origin') is not None and partition in (trans_record.get('angles') or {}):
        origin = trans_record['origin']
        angle_rad = math.radians(trans_record['angles'][partition])
    elif trans_info and trans_info.get('ref_zero_um') is not None:
        rx, ry = trans_info['ref_zero_um']
        origin = (-rx / 1000.0, -ry / 1000.0)
        ref_a = trans_info.get('ref_angle_rad')
        q_a = (trans_info.get('rotates_rad') or {}).get(partition)
        if ref_a is not None and q_a is not None:
            angle_rad = ref_a - q_a

    if origin is not None and angle_rad is not None and abs(angle_rad) > 1e-12:
        rot = (math.cos(angle_rad), math.sin(angle_rad))
        board_pt, _ = quadrants.point_to_board((x_mm, y_mm), origin, (0.0, 0.0), rot)
        return board_pt[0] * 1000.0, board_pt[1] * 1000.0
    return x_mm * 1000.0, y_mm * 1000.0


def _assign_display_names(rows: list[dict]) -> list[dict]:
    """Turn repeated layer names (e.g. 10x ``玻璃MARK``) into distinct ``玻璃MARK_1``..``玻璃MARK_10``."""
    base_counts: dict[str, int] = {}
    for row in rows:
        base = str(row.get('name') or '').strip()
        if base:
            base_counts[base] = base_counts.get(base, 0) + 1
    seen_idx: dict[str, int] = {}
    out = []
    for row in rows:
        rec = dict(row)
        base = str(rec.get('name') or '').strip()
        if base and base_counts.get(base, 0) > 1:
            idx = seen_idx.get(base, 0) + 1
            seen_idx[base] = idx
            rec['name'] = f'{base}_{idx}'
        out.append(normalize_mark_record(rec))
    return out


def analyze_panel_marks(search_dirs: list[Path], *, project_root: Path | None = None) -> dict:
    """Analyze Mark files & coordinate conversion files in ``search_dirs`` and return board-coordinate Marks.

    Returns a dict with:
    - ``marks``: list of normalized Mark dicts (``name``, ``shape``, ``x_um``, ``y_um``, ``dx_um``, ``dy_um``)
    - ``sources``: list of filenames that contributed to the analysis
    - ``warnings``: list of human-readable diagnostic warnings
    - ``directory``: resolved directory string where Mark files were found (or ``''``)
    - ``summary``: concise Chinese status line suitable for GUI display
    """
    discovered = discover_mark_sources(search_dirs, project_root=project_root)
    if discovered is None:
        return dict(marks=[], sources=[], warnings=[], directory='', summary='')

    warnings: list[str] = []
    used_sources: list[str] = []

    def _mark_used(p: Path | None):
        if p is not None and p.name not in used_sources:
            used_sources.append(p.name)

    trans_record = None
    if discovered['trans_record'] is not None:
        try:
            trans_record = parse_trans_record_full(discovered['trans_record'])
        except (OSError, ValueError, csv.Error) as exc:
            warnings.append(f'读取 {discovered["trans_record"].name} 失败：{exc}')

    trans_info = None
    if discovered['trans_info'] is not None:
        try:
            trans_info = parse_trans_info_marks(discovered['trans_info'])
        except (OSError, ValueError) as exc:
            warnings.append(f'读取 {discovered["trans_info"].name} 失败：{exc}')

    orig_info = None
    if discovered['orig_trans_info'] is not None:
        try:
            orig_info = parse_orig_trans_info_marks(discovered['orig_trans_info'])
        except (OSError, ValueError) as exc:
            warnings.append(f'读取 {discovered["orig_trans_info"].name} 失败：{exc}')

    # Resolve raw-machine -> panel-board converter for OrigTransInfo / *_MarkPos.csv.
    raw_conv_angle: float | None = None
    raw_conv_ref_zero_um: tuple[float, float] | None = None
    raw_conv_mode = ''
    if trans_info and trans_info.get('ref_zero_um') is not None and trans_info.get('ref_angle_rad') is not None:
        raw_conv_angle = trans_info['ref_angle_rad']
        raw_conv_ref_zero_um = trans_info['ref_zero_um']
        raw_conv_mode = 'trans_info'
    elif orig_info and orig_info.get('rotate_rad') is not None and trans_record and trans_record.get('origin') is not None:
        raw_conv_angle = -orig_info['rotate_rad']
        ox, oy = trans_record['origin']
        raw_conv_ref_zero_um = (-ox * 1000.0, -oy * 1000.0)
        raw_conv_mode = 'orig+trans_record'
    elif orig_info and orig_info.get('rotate_rad') is not None and orig_info.get('ref_zero_actual_um') is not None:
        raw_conv_angle = -orig_info['rotate_rad']
        acx, acy = orig_info['ref_zero_actual_um']
        co, si = math.cos(raw_conv_angle), math.sin(raw_conv_angle)
        raw_conv_ref_zero_um = (co * acx - si * acy, si * acx + co * acy)
        raw_conv_mode = 'orig_only'
    elif trans_record and trans_record.get('origin') is not None:
        ox, oy = trans_record['origin']
        raw_conv_angle = 0.0
        raw_conv_ref_zero_um = (-ox * 1000.0, -oy * 1000.0)
        raw_conv_mode = 'trans_record_only'

    # Build geometry lookup pool (board x/y, shape, dx, dy, layer_name) from OrigTransInfo & TransInfo MoveMarks.
    # Prefer OrigTransInfo first for exact unrotated DX/DY (zero 0.1 μm rotation rounding jitter).
    geom_pool: list[dict] = []
    if orig_info and orig_info.get('moves') and raw_conv_angle is not None and raw_conv_ref_zero_um is not None:
        for mv in orig_info['moves']:
            bx, by = _rotate_machine_to_board_um(
                mv['raw_x_um'], mv['raw_y_um'],
                angle_rad=raw_conv_angle, ref_zero_um=raw_conv_ref_zero_um,
            )
            geom_pool.append(dict(
                bx=bx, by=by, layer_name=mv['layer_name'],
                shape=mv['shape'], dx_um=mv['dx_um'], dy_um=mv['dy_um'],
                priority=0, source=discovered['orig_trans_info'].name,
            ))
    if trans_info and trans_info.get('ref_zero_um') is not None:
        rx, ry = trans_info['ref_zero_um']
        for q, mv_list in sorted((trans_info.get('moves_by_q') or {}).items()):
            for mv in mv_list:
                bx = mv['raw_x_um'] - rx
                by = -(mv['raw_y_um'] - ry)
                geom_pool.append(dict(
                    bx=bx, by=by, layer_name=mv['layer_name'],
                    shape=mv['shape'], dx_um=mv['dx_um'], dy_um=mv['dy_um'],
                    priority=1, source=discovered['trans_info'].name,
                ))

    def _enrich_from_geom_pool(bx: float, by: float, layer_name: str, shape: str, dx_um, dy_um):
        best_match = None
        best_key = None
        for g in geom_pool:
            dist_um = math.hypot(bx - g['bx'], by - g['by'])
            if dist_um > _DEDUP_TOL_UM:
                continue
            name_bonus = 0 if (layer_name and g['layer_name'] and layer_name == g['layer_name']) else 1
            key = (g['priority'], name_bonus, dist_um)
            if best_key is None or key < best_key:
                best_key = key
                best_match = g
        if best_match is None:
            return layer_name, shape, dx_um, dy_um, None
        out_name = layer_name or best_match['layer_name']
        out_shape = shape or best_match['shape']
        out_dx = dx_um if dx_um is not None else best_match['dx_um']
        out_dy = dy_um if dy_um is not None else best_match['dy_um']
        return out_name, out_shape, out_dx, out_dy, best_match['source']

    records: list[dict] = []

    def _find_duplicate_idx(bx: float, by: float) -> int | None:
        best_i = None
        best_d = _DEDUP_TOL_UM
        for i, rec in enumerate(records):
            rx, ry = rec.get('x_um'), rec.get('y_um')
            if rx is None or ry is None:
                continue
            d = math.hypot(bx - rx, by - ry)
            if d <= best_d:
                best_d = d
                best_i = i
        return best_i

    # 1. Primary source: *_MoveMarkPos.csv (already board-frame in mm; Partition0 first).
    for mv_path in discovered['move_mark_files']:
        try:
            mv_rows = parse_move_mark_pos_csv(mv_path)
        except (OSError, ValueError, csv.Error) as exc:
            warnings.append(f'读取 {mv_path.name} 失败：{exc}')
            continue
        if not mv_rows:
            continue
        _mark_used(mv_path)
        if any(r['partition'] not in (None, 0) for r in mv_rows):
            if trans_record is not None:
                _mark_used(discovered['trans_record'])
            elif trans_info is not None:
                _mark_used(discovered['trans_info'])
        for r in mv_rows:
            bx, by = _partition_board_to_global_um(
                r['x_mm'], r['y_mm'], r['partition'],
                trans_record=trans_record, trans_info=trans_info,
            )
            name, shape, dx_um, dy_um, geom_src = _enrich_from_geom_pool(
                bx, by, r['layer_name'], r['shape'], r['dx_um'], r['dy_um'],
            )
            if geom_src:
                if discovered['orig_trans_info'] and geom_src == discovered['orig_trans_info'].name:
                    _mark_used(discovered['orig_trans_info'])
                elif discovered['trans_info'] and geom_src == discovered['trans_info'].name:
                    _mark_used(discovered['trans_info'])
            dup_i = _find_duplicate_idx(bx, by)
            if dup_i is None:
                records.append(dict(
                    name=name, shape=shape, x_um=bx, y_um=by, dx_um=dx_um, dy_um=dy_um,
                    source=r['source'],
                ))
            else:
                cur = records[dup_i]
                if not cur['name'] and name:
                    cur['name'] = name
                if not cur['shape'] and shape:
                    cur['shape'] = shape
                if cur['dx_um'] is None and dx_um is not None:
                    cur['dx_um'] = dx_um
                if cur['dy_um'] is None and dy_um is not None:
                    cur['dy_um'] = dy_um

    # 2. TransInfo.txt MoveMarks (covers panels without Partition*_MoveMarkPos.csv, e.g. SH22_四象限验证).
    if trans_info and trans_info.get('ref_zero_um') is not None:
        rx, ry = trans_info['ref_zero_um']
        ti_moves = [mv for _, mvs in sorted((trans_info.get('moves_by_q') or {}).items()) for mv in mvs]
        for mv in ti_moves:
            bx = mv['raw_x_um'] - rx
            by = -(mv['raw_y_um'] - ry)
            dup_i = _find_duplicate_idx(bx, by)
            if dup_i is not None:
                continue
            name, shape, dx_um, dy_um, geom_src = _enrich_from_geom_pool(
                bx, by, mv['layer_name'], mv['shape'], mv['dx_um'], mv['dy_um'],
            )
            _mark_used(discovered['trans_info'])
            if geom_src and discovered['orig_trans_info'] and geom_src == discovered['orig_trans_info'].name:
                _mark_used(discovered['orig_trans_info'])
            records.append(dict(
                name=name, shape=shape, x_um=bx, y_um=by, dx_um=dx_um, dy_um=dy_um,
                source=discovered['trans_info'].name,
            ))

    # 3. OrigTransInfo.txt MoveMarks (fallback if neither MoveMarkPos.csv nor TransInfo.txt provided them).
    if not records and orig_info and orig_info.get('moves') and raw_conv_angle is not None and raw_conv_ref_zero_um is not None:
        _mark_used(discovered['orig_trans_info'])
        if raw_conv_mode == 'orig+trans_record':
            _mark_used(discovered['trans_record'])
        for mv in orig_info['moves']:
            bx, by = _rotate_machine_to_board_um(
                mv['raw_x_um'], mv['raw_y_um'],
                angle_rad=raw_conv_angle, ref_zero_um=raw_conv_ref_zero_um,
            )
            if _find_duplicate_idx(bx, by) is None:
                records.append(dict(
                    name=mv['layer_name'], shape=mv['shape'], x_um=bx, y_um=by,
                    dx_um=mv['dx_um'], dy_um=mv['dy_um'],
                    source=discovered['orig_trans_info'].name,
                ))

    # 4. *_MarkPos.csv (raw machine coordinates -> panel board via TransInfo/OrigTransInfo/TransRecord).
    for mp_path in discovered['mark_pos_files']:
        try:
            mp_rows = parse_mark_pos_csv(mp_path)
        except (OSError, ValueError, csv.Error) as exc:
            warnings.append(f'读取 {mp_path.name} 失败：{exc}')
            continue
        if not mp_rows:
            continue
        if raw_conv_angle is None or raw_conv_ref_zero_um is None:
            warnings.append(
                f'检测到 {mp_path.name} 但缺少坐标换算文件（TransInfo.txt / OrigTransInfo.txt / TransRecord.csv），无法将其换算至大板坐标'
            )
            continue
        _mark_used(mp_path)
        if raw_conv_mode == 'trans_info':
            _mark_used(discovered['trans_info'])
        elif raw_conv_mode == 'orig+trans_record':
            _mark_used(discovered['orig_trans_info'])
            _mark_used(discovered['trans_record'])
        elif raw_conv_mode == 'orig_only':
            _mark_used(discovered['orig_trans_info'])
        elif raw_conv_mode == 'trans_record_only':
            _mark_used(discovered['trans_record'])
            warnings.append(f'仅使用 {discovered["trans_record"].name} 偏移换算 {mp_path.name}（缺少 TransInfo.txt 旋转角）')

        for r in mp_rows:
            bx, by = _rotate_machine_to_board_um(
                r['x_mm'] * 1000.0, r['y_mm'] * 1000.0,
                angle_rad=raw_conv_angle, ref_zero_um=raw_conv_ref_zero_um,
            )
            dup_i = _find_duplicate_idx(bx, by)
            if dup_i is not None:
                # Same physical Mark already recorded (e.g. corner global alignment reading of a MoveMark).
                continue
            name, shape, dx_um, dy_um, _ = _enrich_from_geom_pool(
                bx, by, r['layer_name'], r['shape'], r['dx_um'], r['dy_um'],
            )
            records.append(dict(
                name=name, shape=shape, x_um=bx, y_um=by, dx_um=dx_um, dy_um=dy_um,
                source=mp_path.name,
            ))

    # 5. Global alignment Marks from TransInfo.txt / OrigTransInfo.txt (keep only distinct non-overlapping Marks).
    if trans_info and trans_info.get('ref_zero_um') is not None:
        rx, ry = trans_info['ref_zero_um']
        ti_marks = trans_info.get('marks_by_q', {}).get(0) or next(iter((trans_info.get('marks_by_q') or {}).values()), ())
        for mx_um, my_um in ti_marks:
            bx = mx_um - rx
            by = -(my_um - ry)
            if _find_duplicate_idx(bx, by) is None:
                _mark_used(discovered['trans_info'])
                records.append(dict(
                    name='', shape='', x_um=bx, y_um=by, dx_um=None, dy_um=None,
                    source=discovered['trans_info'].name,
                ))
    elif orig_info and orig_info.get('marks') and raw_conv_angle is not None and raw_conv_ref_zero_um is not None:
        for mx_um, my_um in orig_info['marks']:
            bx, by = _rotate_machine_to_board_um(
                mx_um, my_um, angle_rad=raw_conv_angle, ref_zero_um=raw_conv_ref_zero_um,
            )
            if _find_duplicate_idx(bx, by) is None:
                _mark_used(discovered['orig_trans_info'])
                records.append(dict(
                    name='', shape='', x_um=bx, y_um=by, dx_um=None, dy_um=None,
                    source=discovered['orig_trans_info'].name,
                ))

    final_marks = _assign_display_names(records)
    src_text = ' + '.join(used_sources)
    if final_marks:
        summary = f'已自动解析 {len(final_marks)} 个 Mark（大板坐标，单位 μm；来源：{src_text}）'
    elif warnings:
        summary = warnings[0]
    else:
        summary = ''

    return dict(
        marks=final_marks,
        sources=used_sources,
        warnings=warnings,
        directory=str(discovered['directory']),
        summary=summary,
    )
