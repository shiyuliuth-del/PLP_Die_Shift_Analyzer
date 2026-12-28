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
from .layer_def_common import extract_mark_layer_from_layer_def

MARK_TABLE_HEADERS = ('Mark名称', '形状', 'X (μm)', 'Y (μm)', 'DX (μm)', 'DY (μm)')
MARK_SHAPES = ('圆形', '矩形', '多边形')
DEFAULT_MARK_ARC_POINTS = 128
MIN_MARK_ARC_POINTS = 8
MAX_MARK_ARC_POINTS = 4096

_SHAPE_ALIASES = {
    '圆形': '圆形',
    '圆': '圆形',
    'circle': '圆形',
    'oval': '圆形',
    'ellipse': '圆形',
    '矩形': '矩形',
    '矩': '矩形',
    '方形': '矩形',
    '正方形': '矩形',
    '长方形': '矩形',
    'rect': '矩形',
    'rectangle': '矩形',
    'box': '矩形',
    'square': '矩形',
    '多边形': '多边形',
    'polygon': '多边形',
    'poly': '多边形',
    '十字': '多边形',
    '十字框': '多边形',
    'cross': '多边形',
    '任意多边形': '多边形',
}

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


def normalize_mark_shape(value) -> str:
    """Normalize Mark shape strictly to one of ``('圆形', '矩形', '多边形')``, or ``''`` if unset/unknown."""
    text = str(value or '').strip()
    if not text:
        return ''
    return _SHAPE_ALIASES.get(text.casefold(), '')


def normalize_mark_arc_points(value, default: int = DEFAULT_MARK_ARC_POINTS) -> int:
    """Normalize KLayout-style circle polygon vertex count (clamped to ``[8, 4096]``, default ``128``)."""
    if value is None or isinstance(value, bool):
        return int(default)
    try:
        num = int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return int(default)
    if num < MIN_MARK_ARC_POINTS:
        return MIN_MARK_ARC_POINTS
    if num > MAX_MARK_ARC_POINTS:
        return MAX_MARK_ARC_POINTS
    return num


def _normalize_vertices_um(raw_vertices) -> list[list[float]] | None:
    """Validate optional relative polygon vertices ``[[x_um, y_um], ...]`` (>= 3 finite points, non-zero bbox)."""
    if not isinstance(raw_vertices, (list, tuple)) or len(raw_vertices) < 3:
        return None
    pts: list[list[float]] = []
    for item in raw_vertices:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return None
        vx = _safe_float(item[0])
        vy = _safe_float(item[1])
        if vx is None or vy is None:
            return None
        pts.append([round(vx, 4), round(vy, 4)])
    if len(pts) > 3 and abs(pts[-1][0] - pts[0][0]) <= 1e-6 and abs(pts[-1][1] - pts[0][1]) <= 1e-6:
        pts.pop()
    if len(pts) < 3:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    if (max(xs) - min(xs)) <= 1e-6 or (max(ys) - min(ys)) <= 1e-6:
        return None
    # Reject degenerate collinear polygons (zero signed shoelace area).
    m = len(pts)
    area2 = sum(pts[i][0] * pts[(i + 1) % m][1] - pts[(i + 1) % m][0] * pts[i][1] for i in range(m))
    if abs(area2) <= 1e-6:
        return None
    return pts


def normalize_mark_record(raw: dict) -> dict:
    """Normalize one Mark table record dict into canonical serializable form."""
    if not isinstance(raw, dict):
        return dict(name='', shape='', x_um=None, y_um=None, dx_um=None, dy_um=None)
    name = str(raw.get('name', '') or '').strip()
    shape = normalize_mark_shape(raw.get('shape'))
    x_um = _safe_float(raw.get('x_um'))
    y_um = _safe_float(raw.get('y_um'))
    dx_um = _safe_float(raw.get('dx_um'))
    dy_um = _safe_float(raw.get('dy_um'))
    if dx_um is not None and dx_um < 0:
        dx_um = None
    if dy_um is not None and dy_um < 0:
        dy_um = None
    verts = _normalize_vertices_um(raw.get('vertices_um')) if shape == '多边形' else None
    if verts is not None:
        xs = [p[0] for p in verts]
        ys = [p[1] for p in verts]
        if dx_um is None:
            dx_um = max(xs) - min(xs)
        if dy_um is None:
            dy_um = max(ys) - min(ys)
    rec = dict(
        name=name,
        shape=shape,
        x_um=round(x_um, 4) if x_um is not None else None,
        y_um=round(y_um, 4) if y_um is not None else None,
        dx_um=round(dx_um, 4) if dx_um is not None else None,
        dy_um=round(dy_um, 4) if dy_um is not None else None,
    )
    if verts is not None:
        rec['vertices_um'] = verts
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


def _analyze_movemark_geometry(
    pts_um: list[tuple[float, float]], rot_rad: float = 0.0
) -> tuple[float, float, str, float | None, float | None, list[tuple[float, float]] | None]:
    """Derive (center_x_um, center_y_um, shape, dx_um, dy_um, raw_polygon_verts) from MoveMark vertices."""
    n = len(pts_um)
    if n == 0:
        raise ValueError('MoveMark 坐标为空')
    if n == 1:
        return pts_um[0][0], pts_um[0][1], '', None, None, None

    if n == 3 and abs(pts_um[2][0] - pts_um[0][0]) <= 1e-6 and abs(pts_um[2][1] - pts_um[0][1]) <= 1e-6:
        # Machine 2-point closed circle representation: p1 -> opposite p2 -> p1.
        cx = 0.5 * (pts_um[0][0] + pts_um[1][0])
        cy = 0.5 * (pts_um[0][1] + pts_um[1][1])
        diam = math.hypot(pts_um[1][0] - pts_um[0][0], pts_um[1][1] - pts_um[0][1])
        if diam > 1e-6:
            return cx, cy, '圆形', diam, diam, None
        return cx, cy, '', None, None, None

    if n == 2:
        cx = 0.5 * (pts_um[0][0] + pts_um[1][0])
        cy = 0.5 * (pts_um[0][1] + pts_um[1][1])
        vx = pts_um[1][0] - pts_um[0][0]
        vy = pts_um[1][1] - pts_um[0][1]
        co, si = math.cos(-rot_rad), math.sin(-rot_rad)
        du = abs(co * vx - si * vy)
        dv = abs(si * vx + co * vy)
        if du > 1e-3 and dv <= 1e-3:
            return cx, cy, '圆形', du, du, None
        if dv > 1e-3 and du <= 1e-3:
            return cx, cy, '圆形', dv, dv, None
        if du > 1e-3 and dv > 1e-3:
            return cx, cy, '', du, dv, None
        return cx, cy, '', None, None, None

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
    if len(verts) == 4 and dx > 1e-3 and dy > 1e-3:
        # Check if all 4 vertices sit on the de-rotated bounding box corners -> rectangle.
        tol = max(0.5, 1e-3 * max(dx, dy))
        if all((abs(u - u0) <= tol or abs(u - u1) <= tol) and (abs(v - v0) <= tol or abs(v - v1) <= tol)
               for u, v in zip(us, vs)):
            return cx, cy, '矩形', dx, dy, None
    # Non-rectangular polygon (>= 3 vertices with positive bbox): classify as '多边形' with bbox DX/DY.
    if len(verts) >= 3 and dx > 1e-6 and dy > 1e-6:
        raw_x0, raw_x1 = min(p[0] for p in verts), max(p[0] for p in verts)
        raw_y0, raw_y1 = min(p[1] for p in verts), max(p[1] for p in verts)
        return (
            0.5 * (raw_x0 + raw_x1),
            0.5 * (raw_y0 + raw_y1),
            '多边形',
            raw_x1 - raw_x0,
            raw_y1 - raw_y0,
            verts,
        )
    return cx, cy, '', (dx if dx > 1e-6 else None), (dy if dy > 1e-6 else None), None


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
    cx, cy, shape, dx, dy, raw_verts = _analyze_movemark_geometry(pts_um, rot_rad=rot_rad)
    layer_name = parts[2].strip() if len(parts) >= 3 else ''
    return dict(
        layer_name=layer_name,
        raw_x_um=cx,
        raw_y_um=cy,
        shape=shape,
        dx_um=dx,
        dy_um=dy,
        raw_vertices_um=raw_verts,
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
        except Exception as exc:
            warnings.append(f'读取 {discovered["trans_record"].name} 失败：{exc}')

    trans_info = None
    if discovered['trans_info'] is not None:
        try:
            trans_info = parse_trans_info_marks(discovered['trans_info'])
        except Exception as exc:
            warnings.append(f'读取 {discovered["trans_info"].name} 失败：{exc}')

    orig_info = None
    if discovered['orig_trans_info'] is not None:
        try:
            orig_info = parse_orig_trans_info_marks(discovered['orig_trans_info'])
        except Exception as exc:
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

    # Build geometry lookup pool (board x/y, shape, dx, dy, vertices_um, layer_name) from OrigTransInfo & TransInfo.
    # Prefer OrigTransInfo first for exact unrotated DX/DY (zero 0.1 μm rotation rounding jitter).
    def _convert_poly_board(raw_verts, *, rotated_machine: bool):
        if not raw_verts or len(raw_verts) < 3:
            return None, None, None, None, None
        if rotated_machine:
            bpts = [
                _rotate_machine_to_board_um(
                    vx, vy, angle_rad=raw_conv_angle, ref_zero_um=raw_conv_ref_zero_um,
                )
                for vx, vy in raw_verts
            ]
        else:
            rx0, ry0 = trans_info['ref_zero_um']
            bpts = [(vx - rx0, -(vy - ry0)) for vx, vy in raw_verts]
        xs = [p[0] for p in bpts]
        ys = [p[1] for p in bpts]
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        cx, cy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        rel = [[round(p[0] - cx, 4), round(p[1] - cy, 4)] for p in bpts]
        return cx, cy, (x1 - x0), (y1 - y0), rel

    geom_pool: list[dict] = []
    if orig_info and orig_info.get('moves') and raw_conv_angle is not None and raw_conv_ref_zero_um is not None:
        for mv in orig_info['moves']:
            bx, by = _rotate_machine_to_board_um(
                mv['raw_x_um'], mv['raw_y_um'],
                angle_rad=raw_conv_angle, ref_zero_um=raw_conv_ref_zero_um,
            )
            dx_use, dy_use, verts_use = mv['dx_um'], mv['dy_um'], None
            if mv['shape'] == '多边形' and mv.get('raw_vertices_um'):
                pcx, pcy, pdx, pdy, prel = _convert_poly_board(mv['raw_vertices_um'], rotated_machine=True)
                if prel is not None:
                    bx, by, dx_use, dy_use, verts_use = pcx, pcy, pdx, pdy, prel
            geom_pool.append(dict(
                bx=bx, by=by, layer_name=mv['layer_name'],
                shape=mv['shape'], dx_um=dx_use, dy_um=dy_use, vertices_um=verts_use,
                priority=0, source=discovered['orig_trans_info'].name,
            ))
    if trans_info and trans_info.get('ref_zero_um') is not None:
        rx, ry = trans_info['ref_zero_um']
        for q, mv_list in sorted((trans_info.get('moves_by_q') or {}).items()):
            for mv in mv_list:
                bx = mv['raw_x_um'] - rx
                by = -(mv['raw_y_um'] - ry)
                dx_use, dy_use, verts_use = mv['dx_um'], mv['dy_um'], None
                if mv['shape'] == '多边形' and mv.get('raw_vertices_um'):
                    pcx, pcy, pdx, pdy, prel = _convert_poly_board(mv['raw_vertices_um'], rotated_machine=False)
                    if prel is not None:
                        bx, by, dx_use, dy_use, verts_use = pcx, pcy, pdx, pdy, prel
                geom_pool.append(dict(
                    bx=bx, by=by, layer_name=mv['layer_name'],
                    shape=mv['shape'], dx_um=dx_use, dy_um=dy_use, vertices_um=verts_use,
                    priority=1, source=discovered['trans_info'].name,
                ))

    def _enrich_from_geom_pool(bx: float, by: float, layer_name: str, shape: str, dx_um, dy_um, vertices_um=None):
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
            return layer_name, shape, dx_um, dy_um, vertices_um, None
        out_name = layer_name or best_match['layer_name']
        out_shape = shape or best_match['shape']
        out_dx = dx_um if dx_um is not None else best_match['dx_um']
        out_dy = dy_um if dy_um is not None else best_match['dy_um']
        out_verts = vertices_um if vertices_um is not None else (best_match.get('vertices_um') if out_shape == '多边形' else None)
        return out_name, out_shape, out_dx, out_dy, out_verts, best_match['source']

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
        except Exception as exc:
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
            name, shape, dx_um, dy_um, verts_um, geom_src = _enrich_from_geom_pool(
                bx, by, r['layer_name'], r['shape'], r['dx_um'], r['dy_um'],
            )
            if geom_src:
                if discovered['orig_trans_info'] and geom_src == discovered['orig_trans_info'].name:
                    _mark_used(discovered['orig_trans_info'])
                elif discovered['trans_info'] and geom_src == discovered['trans_info'].name:
                    _mark_used(discovered['trans_info'])
            dup_i = _find_duplicate_idx(bx, by)
            if dup_i is None:
                rec = dict(
                    name=name, shape=shape, x_um=bx, y_um=by, dx_um=dx_um, dy_um=dy_um,
                    source=r['source'],
                )
                if verts_um is not None:
                    rec['vertices_um'] = verts_um
                records.append(rec)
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
                if not cur.get('vertices_um') and verts_um is not None:
                    cur['vertices_um'] = verts_um

    # 2. TransInfo.txt MoveMarks (covers panels without Partition*_MoveMarkPos.csv, e.g. SH22_四象限验证).
    if trans_info and trans_info.get('ref_zero_um') is not None:
        rx, ry = trans_info['ref_zero_um']
        ti_moves = [mv for _, mvs in sorted((trans_info.get('moves_by_q') or {}).items()) for mv in mvs]
        for mv in ti_moves:
            bx = mv['raw_x_um'] - rx
            by = -(mv['raw_y_um'] - ry)
            dx_use, dy_use, verts_use = mv['dx_um'], mv['dy_um'], None
            if mv['shape'] == '多边形' and mv.get('raw_vertices_um'):
                pcx, pcy, pdx, pdy, prel = _convert_poly_board(mv['raw_vertices_um'], rotated_machine=False)
                if prel is not None:
                    bx, by, dx_use, dy_use, verts_use = pcx, pcy, pdx, pdy, prel
            dup_i = _find_duplicate_idx(bx, by)
            if dup_i is not None:
                continue
            name, shape, dx_um, dy_um, verts_um, geom_src = _enrich_from_geom_pool(
                bx, by, mv['layer_name'], mv['shape'], dx_use, dy_use, verts_use,
            )
            _mark_used(discovered['trans_info'])
            if geom_src and discovered['orig_trans_info'] and geom_src == discovered['orig_trans_info'].name:
                _mark_used(discovered['orig_trans_info'])
            rec = dict(
                name=name, shape=shape, x_um=bx, y_um=by, dx_um=dx_um, dy_um=dy_um,
                source=discovered['trans_info'].name,
            )
            if verts_um is not None:
                rec['vertices_um'] = verts_um
            records.append(rec)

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
            dx_use, dy_use, verts_use = mv['dx_um'], mv['dy_um'], None
            if mv['shape'] == '多边形' and mv.get('raw_vertices_um'):
                pcx, pcy, pdx, pdy, prel = _convert_poly_board(mv['raw_vertices_um'], rotated_machine=True)
                if prel is not None:
                    bx, by, dx_use, dy_use, verts_use = pcx, pcy, pdx, pdy, prel
            if _find_duplicate_idx(bx, by) is None:
                rec = dict(
                    name=mv['layer_name'], shape=mv['shape'], x_um=bx, y_um=by,
                    dx_um=dx_use, dy_um=dy_use,
                    source=discovered['orig_trans_info'].name,
                )
                if verts_use is not None:
                    rec['vertices_um'] = verts_use
                records.append(rec)

    # 4. *_MarkPos.csv (raw machine coordinates -> panel board via TransInfo/OrigTransInfo/TransRecord).
    for mp_path in discovered['mark_pos_files']:
        try:
            mp_rows = parse_mark_pos_csv(mp_path)
        except Exception as exc:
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
            name, shape, dx_um, dy_um, verts_um, _ = _enrich_from_geom_pool(
                bx, by, r['layer_name'], r['shape'], r['dx_um'], r['dy_um'],
            )
            rec = dict(
                name=name, shape=shape, x_um=bx, y_um=by, dx_um=dx_um, dy_um=dy_um,
                source=mp_path.name,
            )
            if verts_um is not None:
                rec['vertices_um'] = verts_um
            records.append(rec)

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


def safe_analyze_panel_marks(search_dirs: list[Path], *, project_root: Path | None = None) -> dict:
    """Best-effort wrapper around :func:`analyze_panel_marks` that NEVER blocks project load or compute."""
    try:
        return analyze_panel_marks(search_dirs, project_root=project_root)
    except Exception as exc:
        return dict(
            marks=[],
            sources=[],
            warnings=[f'解析 Mark 文件异常，已跳过 Mark 环节（不影响正常计算）：{exc}'],
            directory='',
            summary='',
        )


# ---------------------------------------------------------------------------
# OAS G_MARK Hierarchical Cell Export (Zero-Qt, lazy gdstk)
# ---------------------------------------------------------------------------

_RESERVED_DIAG_NAMES = frozenset({'error', 'error2', 'fail'})
_RESERVED_DIAG_LAYERS = frozenset({900, 60000, 60001, 60002})
_STALE_GMARK_REF_RE = re.compile(r'^(?:G_TPL\d+_)?G_MARK$')


def drawable_marks(marks) -> tuple[list[dict], list[dict]]:
    """Split normalized Mark records into ``(drawable, skipped)``.

    A Mark is drawable iff it has a valid shape in ``MARK_SHAPES`` (``圆形``/``矩形``/``多边形``),
    finite ``x_um`` and ``y_um``, and strictly positive finite ``dx_um`` and ``dy_um``.
    """
    normalized = normalize_mark_list(marks)
    valid: list[dict] = []
    skipped: list[dict] = []
    for idx, rec in enumerate(normalized, start=1):
        missing = []
        if rec['shape'] not in MARK_SHAPES:
            missing.append('形状')
        if rec['x_um'] is None or rec['y_um'] is None:
            missing.append('X/Y坐标')
        if rec['dx_um'] is None or rec['dx_um'] <= 0 or rec['dy_um'] is None or rec['dy_um'] <= 0:
            missing.append('DX/DY尺寸')
        if missing:
            skipped.append(dict(index=idx, name=rec['name'] or f'第{idx}行', missing=missing))
        else:
            valid.append(rec)
    return valid, skipped


def has_drawable_marks(marks) -> bool:
    """Return True if at least one Mark record has complete shape, coordinates, and positive DX/DY."""
    valid, _ = drawable_marks(marks)
    return bool(valid)


def _format_dim_token(value: float) -> str:
    rounded = round(float(value), 3)
    if abs(rounded - round(rounded)) <= 1e-6:
        return str(int(round(rounded)))
    return f'{rounded:.3f}'.rstrip('0').rstrip('.').replace('.', 'p')


def _build_mark_polygon_points(mark: dict, arc_points: int):
    """Build centered ``(N, 2)`` float64 polygon coordinates + ``(shape_tag, dedup_key)`` for one Mark."""
    import numpy as np

    shape = mark['shape']
    dx = float(mark['dx_um'])
    dy = float(mark['dy_um'])
    hx = 0.5 * dx
    hy = 0.5 * dy

    if shape == '圆形':
        n_pts = normalize_mark_arc_points(arc_points)
        angles = np.linspace(0.0, 2.0 * np.pi, n_pts, endpoint=False, dtype=np.float64)
        pts = np.column_stack((hx * np.cos(angles), hy * np.sin(angles)))
        key = ('circle', round(dx, 4), round(dy, 4), n_pts)
        return pts, 'CIRCLE', key

    if shape == '矩形':
        pts = np.array([
            (-hx, -hy),
            (hx, -hy),
            (hx, hy),
            (-hx, hy),
        ], dtype=np.float64)
        key = ('rect', round(dx, 4), round(dy, 4))
        return pts, 'RECT', key

    # 多边形: preserve parsed vertices scaled to exact (DX, DY) bbox if available;
    # otherwise draw a clean regular chamfered octagon whose exact axis-aligned bbox is DX x DY.
    raw_verts = mark.get('vertices_um')
    if isinstance(raw_verts, (list, tuple)) and len(raw_verts) >= 3:
        arr = np.asarray(raw_verts, dtype=np.float64)
        x0, y0 = float(np.min(arr[:, 0])), float(np.min(arr[:, 1]))
        x1, y1 = float(np.max(arr[:, 0])), float(np.max(arr[:, 1]))
        vw, vh = x1 - x0, y1 - y0
        if vw > 1e-6 and vh > 1e-6:
            cx, cy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
            pts = np.column_stack(((arr[:, 0] - cx) * (dx / vw), (arr[:, 1] - cy) * (dy / vh)))
            q_verts = tuple((round(float(px), 3), round(float(py), 3)) for px, py in pts)
            return pts, 'POLY', ('poly', round(dx, 4), round(dy, 4), q_verts)

    c = math.sqrt(2.0) - 1.0
    pts = np.array([
        (-hx, -hy * c),
        (-hx * c, -hy),
        (hx * c, -hy),
        (hx, -hy * c),
        (hx, hy * c),
        (hx * c, hy),
        (-hx * c, hy),
        (-hx, hy * c),
    ], dtype=np.float64)
    q_verts = tuple((round(float(px), 3), round(float(py), 3)) for px, py in pts)
    return pts, 'POLY', ('poly', round(dx, 4), round(dy, 4), q_verts)


def _is_diag_layer_name(entry) -> bool:
    if isinstance(entry, str):
        return entry.strip().casefold() in _RESERVED_DIAG_NAMES
    if isinstance(entry, (tuple, list)):
        return any(isinstance(tok, str) and tok.strip().casefold() in _RESERVED_DIAG_NAMES for tok in entry)
    return False


def _allocate_separate_mark_layer(occupied_pairs: set[tuple[int, int]]) -> tuple[int, int]:
    """Allocate a brand-new unused ``(layer, 0)`` pair distinct from all existing layers and diagnostic layers."""
    used_layers = {int(l) for l, _d in occupied_pairs}
    low_layers = [l for l in used_layers if 0 <= l < 900]
    cand = (max(low_layers) + 1) if low_layers else 100
    while cand <= 65535:
        if cand not in _RESERVED_DIAG_LAYERS and cand not in used_layers:
            return cand, 0
        cand += 1
    for fallback in range(1, 65536):
        if fallback not in _RESERVED_DIAG_LAYERS and (fallback, 0) not in occupied_pairs:
            return fallback, 0
    return 50000, 0


def _extract_primary_layer_name(entry) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, (tuple, list)):
        for tok in entry:
            if isinstance(tok, str) and tok.strip():
                return tok.strip()
    return ''


def _resolve_mark_output_layer(out_lib, layer_definition=None, *, reusable_stale_layers=()) -> dict:
    """Determine ``(layer, datatype, layer_name, collision_reallocated, requested_key)`` for ``G_MARK``."""
    shape_layers: set[tuple[int, int]] = set()
    for cell in out_lib.cells:
        if cell.name == 'G_MARK' or cell.name.startswith('G_MARK_'):
            continue
        for poly in cell.polygons:
            shape_layers.add((int(poly.layer), int(poly.datatype)))
        for path_obj in cell.paths:
            shape_layers.add((int(path_obj.layer), int(path_obj.datatype)))
        for label in cell.labels:
            shape_layers.add((int(label.layer), int(label.texttype)))

    existing_names = dict(out_lib.layer_names or {})
    mark_def = extract_mark_layer_from_layer_def(layer_definition)
    layer_name = (mark_def.get('name') or '').strip() if isinstance(mark_def, dict) else ''
    if not layer_name:
        layer_name = 'G_MARK'

    # Clean stale empty Mark layer_names left behind by pruned Supplement-mode G_MARK cells,
    # and remember them for reuse so repeated Supplement runs never creep layer numbers.
    accepted_mark_names = {layer_name.casefold(), 'g_mark'}
    reusable_candidates: list[tuple[int, int]] = []
    cleaned_names = dict(existing_names)
    for pair in reusable_stale_layers:
        if pair in shape_layers or int(pair[0]) in _RESERVED_DIAG_LAYERS:
            continue
        prev_name = _extract_primary_layer_name(existing_names.get(pair))
        if not prev_name or prev_name.casefold() in accepted_mark_names:
            cleaned_names.pop(pair, None)
            if pair not in reusable_candidates:
                reusable_candidates.append(pair)
    if cleaned_names != existing_names:
        out_lib.layer_names = cleaned_names
        existing_names = cleaned_names

    named_layers = {(int(k[0]), int(k[1])) for k in existing_names}
    diag_named_layers = {
        (int(k[0]), int(k[1])) for k, v in existing_names.items() if _is_diag_layer_name(v)
    }

    collision_reallocated = False
    requested_key = ''
    if isinstance(mark_def, dict) and mark_def.get('layer') is not None:
        req_l = int(mark_def['layer'])
        req_d = int(mark_def.get('datatype') or 0)
        requested_key = f'{req_l}/{req_d}'
        existing_req_name = _extract_primary_layer_name(existing_names.get((req_l, req_d)))
        name_conflict = bool(existing_req_name) and existing_req_name.casefold() not in accepted_mark_names
        if (
            (req_l, req_d) not in shape_layers
            and (req_l, req_d) not in diag_named_layers
            and req_l not in _RESERVED_DIAG_LAYERS
            and not name_conflict
        ):
            mark_layer, mark_datatype = req_l, req_d
        else:
            mark_layer, mark_datatype = _allocate_separate_mark_layer(shape_layers | named_layers)
            collision_reallocated = True
    elif reusable_candidates:
        mark_layer, mark_datatype = reusable_candidates[0]
    else:
        mark_layer, mark_datatype = _allocate_separate_mark_layer(shape_layers | named_layers)

    return dict(
        layer=mark_layer,
        datatype=mark_datatype,
        layer_key=f'{mark_layer}/{mark_datatype}',
        layer_name=layer_name,
        collision_reallocated=collision_reallocated,
        requested_key=requested_key,
        from_layer_def=bool(mark_def is not None),
    )


def inject_g_mark_into_oas(
    out_lib,
    out_top,
    marks,
    *,
    arc_points: int = DEFAULT_MARK_ARC_POINTS,
    layer_definition=None,
) -> dict:
    """Build hierarchical ``G_MARK`` Cell with deduplicated child Mark Cells on a separate new OAS layer.

    Hierarchy in final OAS:
    - ``TopCell`` references ``G_MARK`` at ``(0.0, 0.0)`` (never flattened even when ``create_cells=False``).
    - ``G_MARK`` references one shared child Cell per distinct ``(shape, size, geometry)`` Mark
      (e.g. ``G_MARK_CIRCLE_600x600``, ``G_MARK_RECT_800x400``, ``G_MARK_POLY_500x500``) placed at
      each Mark's panel board coordinate ``(x_um, y_um)``.
    - All Mark polygons reside on a separate new layer whose OASIS layer name comes from the
      ``DieShiftWorkbench`` layer definition row with ``function == "G_MARK"`` (default ``"G_MARK"``).
    """
    from collections import deque
    import gdstk

    eff_arc = normalize_mark_arc_points(arc_points)
    valid, skipped = drawable_marks(marks)
    prepared: list[tuple[dict, object, str, tuple]] = []
    for idx, rec in enumerate(valid, start=1):
        try:
            pts, shape_tag, key = _build_mark_polygon_points(rec, eff_arc)
            prepared.append((rec, pts, shape_tag, key))
        except Exception as exc:
            skipped.append(dict(index=idx, name=rec.get('name') or f'第{idx}行', missing=[f'几何构建失败({exc})']))

    if not prepared:
        return dict(
            modified=False,
            mark_count=0,
            sub_cell_count=0,
            sub_cell_names=[],
            cell_name='',
            layer=None,
            datatype=None,
            layer_key='',
            layer_name='',
            arc_points=eff_arc,
            skipped_count=len(skipped),
            skipped_details=skipped,
            collision_reallocated=False,
            requested_key='',
        )

    # Remove stale G_MARK / G_TPL*_G_MARK references on TopCell (e.g. merged from Supplement templates),
    # record their layers for reuse, and prune ONLY unreachable cells via full BFS from TopCell.
    stale_refs = [ref for ref in list(out_top.references) if _STALE_GMARK_REF_RE.match(ref.cell_name or '')]
    reusable_stale_layers: list[tuple[int, int]] = []
    if stale_refs:
        out_top.remove(*stale_refs)
        by_name = {c.name: c for c in out_lib.cells}
        reachable_ids = {id(out_top)}
        queue = deque([out_top])
        while queue:
            cur = queue.popleft()
            for ref in cur.references:
                target = ref.cell if isinstance(ref.cell, gdstk.Cell) else by_name.get(ref.cell_name)
                if target is not None and id(target) not in reachable_ids:
                    reachable_ids.add(id(target))
                    queue.append(target)
        dead_cells = [c for c in list(out_lib.cells) if id(c) not in reachable_ids]
        for cell in dead_cells:
            for poly in cell.polygons:
                pair = (int(poly.layer), int(poly.datatype))
                if pair not in reusable_stale_layers:
                    reusable_stale_layers.append(pair)
        if dead_cells:
            out_lib.remove(*dead_cells)

    layer_info = _resolve_mark_output_layer(
        out_lib, layer_definition=layer_definition, reusable_stale_layers=reusable_stale_layers,
    )
    mark_layer = int(layer_info['layer'])
    mark_datatype = int(layer_info['datatype'])
    mark_layer_name = str(layer_info['layer_name'])

    used_names = {c.name for c in out_lib.cells}
    g_mark_name = 'G_MARK'
    if g_mark_name in used_names:
        seq = 1
        while f'G_MARK_{seq}' in used_names:
            seq += 1
        g_mark_name = f'G_MARK_{seq}'
    used_names.add(g_mark_name)

    def _alloc_sub_name(shape_tag: str, dx_um: float, dy_um: float) -> str:
        base = f'G_MARK_{shape_tag}_{_format_dim_token(dx_um)}x{_format_dim_token(dy_um)}'
        if base not in used_names:
            used_names.add(base)
            return base
        seq = 2
        while f'{base}_{seq}' in used_names:
            seq += 1
        final = f'{base}_{seq}'
        used_names.add(final)
        return final

    created_cells: list = []
    g_mark_ref = None
    sub_cells_by_key: dict[tuple, object] = {}
    sub_cell_names: list[str] = []
    try:
        g_mark_cell = out_lib.new_cell(g_mark_name)
        created_cells.append(g_mark_cell)
        for rec, pts, shape_tag, key in prepared:
            sub_cell = sub_cells_by_key.get(key)
            if sub_cell is None:
                sub_name = _alloc_sub_name(shape_tag, float(rec['dx_um']), float(rec['dy_um']))
                sub_cell = out_lib.new_cell(sub_name)
                created_cells.append(sub_cell)
                sub_cell.add(gdstk.Polygon(pts, layer=mark_layer, datatype=mark_datatype))
                sub_cells_by_key[key] = sub_cell
                sub_cell_names.append(sub_name)
            g_mark_cell.add(gdstk.Reference(sub_cell, origin=(float(rec['x_um']), float(rec['y_um']))))

        g_mark_ref = gdstk.Reference(g_mark_cell, origin=(0.0, 0.0))
        out_top.add(g_mark_ref)
    except Exception:
        if g_mark_ref is not None:
            try:
                out_top.remove(g_mark_ref)
            except Exception:
                pass
        if created_cells:
            try:
                out_lib.remove(*created_cells)
            except Exception:
                pass
        raise

    # Reassign lib.layer_names dict (gdstk returns a copy from the property, so in-place mutation is lost!).
    updated_names = dict(out_lib.layer_names or {})
    updated_names[(mark_layer, mark_datatype)] = (mark_layer_name, '')
    out_lib.layer_names = updated_names

    return dict(
        modified=True,
        mark_count=len(prepared),
        sub_cell_count=len(sub_cells_by_key),
        sub_cell_names=sub_cell_names,
        cell_name=g_mark_name,
        layer=mark_layer,
        datatype=mark_datatype,
        layer_key=layer_info['layer_key'],
        layer_name=mark_layer_name,
        arc_points=eff_arc,
        skipped_count=len(skipped),
        skipped_details=skipped,
        collision_reallocated=bool(layer_info['collision_reallocated']),
        requested_key=str(layer_info['requested_key'] or ''),
    )
