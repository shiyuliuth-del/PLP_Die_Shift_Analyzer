"""Layer-definition resolution & G_COMMON injection for non-reconstructed via/route layers.

Ensures that every via (``过孔``) and route (``线路``) layer declared in the DieShiftWorkbench
Layer Definition (``plp_layer_definition.v1``) — even layers whose ``reconstruct`` attribute is
``不参与`` (not reconstructed by Scheme 1/2/3 backends) — is guaranteed to appear in the final
panel OAS inside the shared ``G_COMMON`` Cell (and in ``G_ORIGINAL`` for unmeasured / Spec-1
packages) with its configured signed layer compensation and layer name intact.

Resolution priority for ``layer_definition``:
  1. Explicit dict or ``.layerdef.json`` path (e.g. from ``RealDataAnalyse.startup.json``,
     CLI ``--layer-definition``, or headless JSON config),
  2. Discovered ``*.layerdef.json`` staged inside the project folder
     (``RealDataAnalyse/LayerDef/``, ``RealDataAnalyse/``, or project root),
  3. Embedded ``layer_definition`` inside the loaded project JSON
     (``.dshift.json`` / ``.dmethod.json`` / ``.re_gds.json`` / ``.lcomp.json`` / ``.dwarp.json``).
"""
from copy import deepcopy
import json
import math
from pathlib import Path
import re

import numpy as np

MAX_LAYERDEF_BYTES = 16 * 1024 * 1024
_LAYER_KEY_RE = re.compile(r'^\s*(\d+)\s*/\s*(\d+)\s*$')

_VIA_FUNCTIONS = frozenset({'过孔', 'via', 'vias', '固定过孔', '运动过孔'})
_ROUTE_FUNCTIONS = frozenset({'线路', 'rdl', 'trace', 'route', 'routing', 'metal', '固定rdl', '运动rdl'})
_RECONSTRUCT_VIA_ROLES = frozenset({'固定过孔', '运动过孔'})
_RECONSTRUCT_ROUTE_ROLES = frozenset({'固定RDL', '运动RDL', '固定rdl', '运动rdl'})
_BORDER_FUNCTIONS = frozenset({'封装边框', 'pkg_ref', 'package_border', 'package'})


def _parse_layer_pair(row):
    """Extract canonical ``(layer, datatype, 'layer/datatype')`` from a layer_definition row, or ``None``."""
    if not isinstance(row, dict):
        return None
    raw_key = row.get('layer_key')
    if isinstance(raw_key, str):
        m = _LAYER_KEY_RE.match(raw_key)
        if m:
            l_i, d_i = int(m.group(1)), int(m.group(2))
            if 0 <= l_i <= 65535 and 0 <= d_i <= 65535:
                return l_i, d_i, f'{l_i}/{d_i}'
    l_raw = row.get('layer')
    d_raw = row.get('datatype', 0)
    if (isinstance(l_raw, int) and not isinstance(l_raw, bool)
            and isinstance(d_raw, int) and not isinstance(d_raw, bool)
            and 0 <= l_raw <= 65535 and 0 <= d_raw <= 65535):
        return l_raw, d_raw, f'{l_raw}/{d_raw}'
    return None


def _safe_comp_um(value):
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(num) or not -1000.0 <= num <= 1000.0:
        return 0.0
    rounded = round(num, 3)
    return 0.0 if rounded == 0.0 else rounded


def _is_valid_layer_definition_dict(obj):
    if not isinstance(obj, dict):
        return False
    layers = obj.get('layers')
    return isinstance(layers, list) and any(isinstance(r, dict) for r in layers)


def load_layer_definition_file(path):
    """Read and validate a ``.layerdef.json`` (or JSON carrying ``layer_definition``) file."""
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f'图层定义文件不存在：{p}')
    if p.stat().st_size > MAX_LAYERDEF_BYTES:
        raise ValueError(f'图层定义文件体积过大：{p.name}')
    data = json.loads(p.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'图层定义文件顶层须为 JSON 对象：{p.name}')
    if _is_valid_layer_definition_dict(data):
        return deepcopy(data)
    nested = data.get('layer_definition')
    if _is_valid_layer_definition_dict(nested):
        return deepcopy(nested)
    raise ValueError(f'图层定义文件缺少有效的 layers 列表：{p.name}')


def discover_layer_definition_files(directories):
    """Find ``*.layerdef.json`` files across candidate directories (newest mtime first)."""
    found = []
    seen = set()
    for folder in directories:
        if not folder:
            continue
        d = Path(folder)
        if not d.is_dir():
            continue
        try:
            entries = sorted(d.iterdir(), key=lambda x: (x.name.casefold(), x.name))
        except OSError:
            continue
        for path in entries:
            if not path.is_file() or path.name.startswith('.'):
                continue
            if not path.name.casefold().endswith('.layerdef.json'):
                continue
            try:
                resolved = path.resolve()
                st = resolved.stat()
            except OSError:
                continue
            if resolved in seen or st.st_size <= 0 or st.st_size > MAX_LAYERDEF_BYTES:
                continue
            seen.add(resolved)
            found.append((st.st_mtime_ns, resolved))
    found.sort(key=lambda item: (-item[0], str(item[1])))
    return [p for _, p in found]


def resolve_layer_definition(
    project_path,
    *,
    explicit_layer_def=None,
    explicit_path=None,
    project_root=None,
):
    """Resolve active ``layer_definition`` dict for a project/run.

    Returns ``(layer_def_dict, source_label)`` or ``(None, '')``.
    Priority: explicit dict > explicit file path > discovered ``*.layerdef.json`` > project JSON.
    """
    if isinstance(explicit_layer_def, (str, Path)):
        text = str(explicit_layer_def).strip()
        if text:
            explicit_path = text
        explicit_layer_def = None

    if _is_valid_layer_definition_dict(explicit_layer_def):
        return deepcopy(explicit_layer_def), '启动配置/参数传入'

    if explicit_path:
        p = Path(str(explicit_path)).expanduser()
        if not p.is_absolute() and project_root is not None:
            p = Path(project_root) / p
        elif not p.is_absolute() and project_path:
            p = Path(project_path).resolve().parent / p
        try:
            loaded = load_layer_definition_file(p)
            return loaded, p.name
        except (OSError, ValueError):
            pass

    proj_file = Path(project_path).resolve() if project_path else None
    roots = []
    if project_root is not None:
        r = Path(project_root).resolve()
        roots.extend([r / 'RealDataAnalyse' / 'LayerDef', r / 'RealDataAnalyse', r])
    if proj_file is not None and proj_file.parent.is_dir():
        pdir = proj_file.parent
        roots.extend([pdir / 'RealDataAnalyse' / 'LayerDef', pdir / 'RealDataAnalyse', pdir])
    for cand in discover_layer_definition_files(roots):
        try:
            loaded = load_layer_definition_file(cand)
            return loaded, cand.name
        except (OSError, ValueError):
            continue

    if proj_file is not None and proj_file.is_file():
        try:
            if proj_file.stat().st_size <= 64 * 1024 * 1024:
                pdata = json.loads(proj_file.read_text(encoding='utf-8-sig'))
                if isinstance(pdata, dict):
                    embedded = pdata.get('layer_definition')
                    if _is_valid_layer_definition_dict(embedded):
                        return deepcopy(embedded), proj_file.name
                    nested_m = pdata.get('die_shift_method')
                    if isinstance(nested_m, dict) and _is_valid_layer_definition_dict(nested_m.get('layer_definition')):
                        return deepcopy(nested_m['layer_definition']), proj_file.name
        except (OSError, UnicodeError, ValueError):
            pass

    return None, ''


def extract_required_via_route_layers(layer_def):
    """Return ordered deduplicated list of all via (``过孔``) & route (``线路``) rows from ``layer_def``."""
    if not _is_valid_layer_definition_dict(layer_def):
        return []
    out = []
    seen = set()
    for row in layer_def.get('layers') or ():
        parsed = _parse_layer_pair(row)
        if parsed is None:
            continue
        l_i, d_i, lk = parsed
        fn = str(row.get('function') or '').strip()
        rec = str(row.get('reconstruct') or '').strip()
        fn_cf = fn.casefold()
        rec_cf = rec.casefold()
        kind = ''
        if fn_cf in _VIA_FUNCTIONS or rec in _RECONSTRUCT_VIA_ROLES or rec_cf in _RECONSTRUCT_VIA_ROLES:
            kind = '过孔'
        elif fn_cf in _ROUTE_FUNCTIONS or rec in _RECONSTRUCT_ROUTE_ROLES or rec_cf in _RECONSTRUCT_ROUTE_ROLES:
            kind = '线路'
        if not kind:
            continue
        if (l_i, d_i) in seen:
            continue
        seen.add((l_i, d_i))
        out.append(dict(
            layer=l_i,
            datatype=d_i,
            layer_key=lk,
            name=str(row.get('name') or '').strip(),
            function=kind,
            reconstruct=rec or '不参与',
            compensation_um=_safe_comp_um(row.get('compensation_um', 0.0)),
        ))
    return out


def extract_border_layers_from_layer_def(layer_def):
    """Return set of ``(layer, datatype)`` pairs marked as ``封装边框`` in ``layer_def``."""
    if not _is_valid_layer_definition_dict(layer_def):
        return set()
    out = set()
    for row in layer_def.get('layers') or ():
        parsed = _parse_layer_pair(row)
        if parsed is None:
            continue
        fn_cf = str(row.get('function') or '').strip().casefold()
        if fn_cf in _BORDER_FUNCTIONS:
            out.add((parsed[0], parsed[1]))
    return out


def _is_g_common_name(name):
    return name == 'G_COMMON' or name.startswith('G_COMMON_S')


def _is_original_cell_name(name):
    return name == 'G_ORIGINAL' or name.startswith('G_ORIGINAL_')


def _is_template_or_orig_name(name):
    return (
        name == 'G_TEMPLATE'
        or name.startswith('G_TEMPLATE_')
        or name.startswith('G_TPL')
        or name.startswith('TEMPLATE_')
        or name.startswith('RDA_TEMPLATE_')
        or _is_original_cell_name(name)
    )


def has_likely_missing_via_route_layers(project_path, required_layers):
    """Fast pre-check estimating whether the backend will omit at least one required via/route layer.

    Used only as an optimization hint (e.g. choosing intermediate compression level before Stage 6
    postprocessing). Actual injection always inspects the real polygons inside the generated OAS.
    """
    if not required_layers:
        return False
    pdata = None
    if project_path:
        try:
            p = Path(project_path)
            if p.is_file() and p.stat().st_size <= 64 * 1024 * 1024:
                loaded = json.loads(p.read_text(encoding='utf-8-sig'))
                if isinstance(loaded, dict):
                    pdata = loaded
        except (OSError, UnicodeError, ValueError):
            pdata = None
    if pdata is None:
        return True
    exports = pdata.get('layer_exports') if isinstance(pdata.get('layer_exports'), dict) else None
    if not exports and isinstance(pdata.get('export_flags'), dict):
        exports = pdata.get('export_flags')
    roles = pdata.get('roles') if isinstance(pdata.get('roles'), dict) else None
    for row in required_layers:
        lk = row['layer_key']
        if exports:
            if exports.get(lk) is True:
                continue
            if exports.get(lk) is False:
                return True
        if str(row.get('reconstruct') or '').strip() in ('', '不参与'):
            return True
        if roles and str(roles.get(lk) or '').strip() in ('', '不参与'):
            return True
    return False


def _collect_present_measured_layers(out_lib):
    """Return set of ``(layer, datatype)`` present in non-template, non-G_ORIGINAL cells of ``out_lib``."""
    present = set()
    for cell in out_lib.cells:
        if _is_template_or_orig_name(cell.name):
            continue
        for poly in cell.polygons:
            present.add((int(poly.layer), int(poly.datatype)))
        for path_obj in cell.paths:
            present.add((int(path_obj.layer), int(path_obj.datatype)))
    return present


def _unique_cell_name(preferred, existing):
    if preferred not in existing:
        existing.add(preferred)
        return preferred
    seq = 1
    while f'{preferred}_{seq}' in existing:
        seq += 1
    final = f'{preferred}_{seq}'
    existing.add(final)
    return final


def _add_local_shapes_to_cell(cell, polys_by_layer, labels_list, shift_xy=(0.0, 0.0)):
    import gdstk

    sx, sy = float(shift_xy[0]), float(shift_xy[1])
    shift_vec = np.array([sx, sy], dtype=np.float64)
    count = 0
    for (layer, datatype), poly_list in sorted(polys_by_layer.items()):
        for pts in poly_list:
            pts_shifted = (pts + shift_vec) if (sx or sy) else pts
            cell.add(gdstk.Polygon(np.asarray(pts_shifted, dtype=np.float64), layer=layer, datatype=datatype))
            count += 1
    for label in labels_list:
        clone = label.copy()
        clone.origin = (float(clone.origin[0]) + sx, float(clone.origin[1]) + sy)
        cell.add(clone)
    return count


def _match_flat_g_common_refs(g_refs, positions, candidate_shifts, tol_um=0.05):
    """Match flattened TopCell ``G_COMMON*`` references to surviving package positions.

    Returns ``(shift_D, matched_pos_indices)`` where ``ref.origin ≈ pos + D``, or ``(None, set())``
    if no consistent constant shift maps every ``G_COMMON*`` ref onto a unique surviving position.
    """
    if not g_refs or not positions:
        return None, set()
    ref_xy = [(float(r.origin[0]), float(r.origin[1])) for r in g_refs]
    pos_xy = [(float(p[0]), float(p[1])) for p in positions]

    # Fast exact 1-to-1 check when counts match (the 99.9% case on large panels).
    if len(ref_xy) == len(pos_xy):
        r_sorted = sorted(ref_xy, key=lambda p: (p[0], p[1]))
        p_sorted = sorted(pos_xy, key=lambda p: (p[0], p[1]))
        dx = r_sorted[0][0] - p_sorted[0][0]
        dy = r_sorted[0][1] - p_sorted[0][1]
        if all(math.hypot((rx - px) - dx, (ry - py) - dy) <= tol_um for (rx, ry), (px, py) in zip(r_sorted, p_sorted)):
            return (dx, dy), set(range(len(pos_xy)))

    # Subset / partial-common case: verify against canonical backend shift candidates via O(N) spatial hash.
    step = max(tol_um * 4.0, 1.0)
    pos_grid = {}
    for idx, (px, py) in enumerate(pos_xy):
        pos_grid.setdefault((math.floor(px / step), math.floor(py / step)), []).append((idx, px, py))

    def _try_shift(dx, dy):
        used = set()
        for rx, ry in ref_xy:
            tx = rx - dx
            ty = ry - dy
            gx = math.floor(tx / step)
            gy = math.floor(ty / step)
            best = None
            best_d = tol_um
            for ox in (-1, 0, 1):
                for oy in (-1, 0, 1):
                    for idx, px, py in pos_grid.get((gx + ox, gy + oy), ()):
                        if idx in used:
                            continue
                        d = math.hypot(px - tx, py - ty)
                        if d <= best_d:
                            best_d = d
                            best = idx
            if best is None:
                return None
            used.add(best)
        return used

    for cand_dx, cand_dy in candidate_shifts:
        if not (math.isfinite(cand_dx) and math.isfinite(cand_dy)):
            continue
        matched = _try_shift(float(cand_dx), float(cand_dy))
        if matched is not None:
            return (float(cand_dx), float(cand_dy)), matched
    return None, set()


def inject_missing_via_route_into_g_common(
    out_lib,
    out_top,
    project_path,
    server_info,
    required_layers,
    *,
    surviving_package_positions=None,
    layer_definition=None,
    project_root=None,
):
    """Inject all missing ``过孔`` / ``线路`` layers from ``required_layers`` into ``G_COMMON``.

    Works uniformly across Scheme 1 (``DieShiftAnalyze``), Scheme 2 (``DieShiftMethod`` /
    ``RigidRunner``), and Scheme 3 (``DieWarpStudio``), both with ``create_cells=True`` and
    already-flattened ``TopCell``, and both with and without an existing ``G_COMMON`` cell.

    Returns a summary dict:
        ``{injected_layers, injected_polygons, common_cell_name, empty_source_layers, modified}``.
    """
    import gdstk
    from .ws_policy import _resolve_project_source_and_options, _size_layer_polygons

    if not required_layers:
        return dict(injected_layers=[], injected_polygons=0, common_cell_name='', empty_source_layers=[], modified=False)

    present = _collect_present_measured_layers(out_lib)
    missing = [row for row in required_layers if (int(row['layer']), int(row['datatype'])) not in present]
    if not missing:
        return dict(injected_layers=[], injected_polygons=0, common_cell_name='', empty_source_layers=[], modified=False)

    spec = _resolve_project_source_and_options(
        project_path, server_info, layer_definition=layer_definition, project_root=project_root,
    )
    src_path = spec['source_path']
    reader = gdstk.read_gds if src_path.suffix.lower() in ('.gds', '.gdsii') else gdstk.read_oas
    src_lib = reader(str(src_path), unit=out_lib.unit)
    tops = src_lib.top_level()
    if not tops:
        raise ValueError(f'源图纸没有顶层单元：{src_path.name}')
    top = next((c for c in tops if spec['top_name'] and c.name == spec['top_name']), tops[0])

    raw_polys = top.get_polygons(apply_repetitions=True, include_paths=True, depth=None)
    raw_labels = top.get_labels(apply_repetitions=True, depth=None)

    origin = spec['board_origin']
    inferred_bounds = None
    if spec['border_layers']:
        min_xs, min_ys, max_xs, max_ys = [], [], [], []
        for poly in raw_polys:
            if (poly.layer, poly.datatype) in spec['border_layers'] and len(poly.points):
                min_xs.append(float(np.min(poly.points[:, 0])))
                min_ys.append(float(np.min(poly.points[:, 1])))
                max_xs.append(float(np.max(poly.points[:, 0])))
                max_ys.append(float(np.max(poly.points[:, 1])))
        if min_xs and min_ys:
            inferred_bounds = (min(min_xs), min(min_ys), max(max_xs), max(max_ys))
            if origin is None:
                origin = (inferred_bounds[0], inferred_bounds[1])
    if origin is None:
        origin = (0.0, 0.0)
    ox, oy = float(origin[0]), float(origin[1])
    origin_vec = np.array([ox, oy], dtype=np.float64)

    missing_map = {(int(r['layer']), int(r['datatype'])): r for r in missing}
    missing_pairs = set(missing_map)
    comp_map = spec['compensation']
    dbu_um = (out_lib.precision / out_lib.unit) if (out_lib.precision and out_lib.unit) else 1e-3

    polys_by_layer = {}
    for poly in raw_polys:
        pair = (int(poly.layer), int(poly.datatype))
        if pair not in missing_pairs:
            continue
        pts = np.asarray(poly.points, dtype=np.float64)
        if len(pts) < 3:
            continue
        polys_by_layer.setdefault(pair, []).append(pts - origin_vec)

    sized_by_layer = {}
    for pair, poly_list in sorted(polys_by_layer.items()):
        lk = f'{pair[0]}/{pair[1]}'
        amount = float(comp_map.get(lk, missing_map[pair].get('compensation_um', 0.0)) or 0.0)
        if amount:
            poly_list = _size_layer_polygons(poly_list, amount, dbu_um)
        if poly_list:
            sized_by_layer[pair] = [np.asarray(pts, dtype=np.float64) for pts in poly_list]

    local_labels = []
    for label in raw_labels:
        pair = (int(label.layer), int(label.texttype))
        if pair not in missing_pairs:
            continue
        clone = label.copy()
        clone.origin = (float(clone.origin[0]) - ox, float(clone.origin[1]) - oy)
        local_labels.append(clone)

    # Always register missing layer names on out_lib so OAS metadata preserves them cleanly.
    merged_names = dict(out_lib.layer_names)
    names_changed = False
    for pair, row in missing_map.items():
        src_name = (src_lib.layer_names or {}).get(pair)
        src_has_geom_name = (
            bool(src_name[0]) if isinstance(src_name, (tuple, list)) and len(src_name) >= 1
            else bool(src_name)
        )
        if src_has_geom_name and pair not in merged_names:
            merged_names[pair] = src_name
            names_changed = True
        elif row.get('name') and pair not in merged_names:
            text_part = (
                str(src_name[1])
                if isinstance(src_name, (tuple, list)) and len(src_name) >= 2 and src_name[1]
                else ''
            )
            merged_names[pair] = (str(row['name']), text_part)
            names_changed = True
    if names_changed:
        out_lib.layer_names = merged_names

    empty_source_layers = [
        missing_map[pair]['layer_key']
        for pair in sorted(missing_pairs)
        if pair not in sized_by_layer and not any((int(lb.layer), int(lb.texttype)) == pair for lb in local_labels)
    ]
    if not sized_by_layer and not local_labels:
        return dict(
            injected_layers=[],
            injected_polygons=0,
            common_cell_name='',
            empty_source_layers=empty_source_layers,
            modified=names_changed,
        )

    pos_by_cell = {}
    pos_list = []
    if isinstance(surviving_package_positions, dict):
        for cname, xy in surviving_package_positions.items():
            if xy is not None and len(xy) == 2:
                px, py = float(xy[0]), float(xy[1])
                if math.isfinite(px) and math.isfinite(py):
                    pos_by_cell[str(cname)] = (px, py)
                    pos_list.append((px, py))
    elif surviving_package_positions:
        for item in surviving_package_positions:
            if item is None:
                continue
            if (isinstance(item, (tuple, list)) and len(item) == 2
                    and isinstance(item[1], (tuple, list)) and len(item[1]) == 2):
                px, py = float(item[1][0]), float(item[1][1])
                if math.isfinite(px) and math.isfinite(py):
                    pos_by_cell[str(item[0])] = (px, py)
                    pos_list.append((px, py))
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                px, py = float(item[0]), float(item[1])
                if math.isfinite(px) and math.isfinite(py):
                    pos_list.append((px, py))

    # Inspect surviving package cells on out_top (before flatten_packages).
    by_name = {c.name: c for c in out_lib.cells}
    filter_by_dict = isinstance(surviving_package_positions, dict)
    if filter_by_dict:
        pkg_refs = [
            ref for ref in out_top.references
            if ref.cell_name in pos_by_cell and not _is_template_or_orig_name(ref.cell_name)
        ]
    else:
        pkg_refs = [
            ref for ref in out_top.references
            if (
                ref.cell_name.startswith('Package_')
                or ref.cell_name in pos_by_cell
            )
            and not _is_template_or_orig_name(ref.cell_name)
        ]

    existing_names = {c.name for c in out_lib.cells}
    injected_polygons = 0
    primary_common_name = ''
    touched_any_cell = False

    def _simple_ref(ref):
        return (
            not ref.rotation
            and not ref.x_reflection
            and (ref.magnification is None or abs(float(ref.magnification) - 1.0) <= 1e-12)
            and (ref.repetition is None or ref.repetition.size <= 1)
        )

    if pkg_refs:
        # Case A: Hierarchical Package_* cells exist on out_top.
        # Compute exact per-G_COMMON* offset from matched (Package_i, G_COMMON_ref) pairs.
        common_cell_offsets = {}  # id(cell) -> (cell, [offset_xy, ...])
        uncovered_pkgs = []       # [(pkg_cell, (pkg_local_origin_x, pkg_local_origin_y))]
        inferred_pkg_deltas = []

        for ref in pkg_refs:
            pkg_cell = ref.cell if isinstance(ref.cell, gdstk.Cell) else by_name.get(ref.cell_name)
            if pkg_cell is None:
                continue
            # A wrapper pointing to G_ORIGINAL already carries all via/route layers from layer_definition.
            if any(_is_original_cell_name(cr.cell_name) for cr in pkg_cell.references):
                continue
            rx, ry = float(ref.origin[0]), float(ref.origin[1])
            pos = pos_by_cell.get(ref.cell_name)
            if pos is not None:
                dx_pkg = pos[0] - rx
                dy_pkg = pos[1] - ry
                inferred_pkg_deltas.append((dx_pkg, dy_pkg))
            else:
                dx_pkg = dy_pkg = None

            crefs = [
                cr for cr in pkg_cell.references
                if _is_g_common_name(cr.cell_name) and _simple_ref(cr)
            ]
            if len(crefs) == 1:
                cr = crefs[0]
                c_cell = cr.cell if isinstance(cr.cell, gdstk.Cell) else by_name.get(cr.cell_name)
                if c_cell is not None:
                    cx, cy = float(cr.origin[0]), float(cr.origin[1])
                    entry = common_cell_offsets.setdefault(id(c_cell), [c_cell, [], []])
                    entry[1].append((dx_pkg, dy_pkg, cx, cy))
                    entry[2].append((pkg_cell, dx_pkg, dy_pkg))
                    continue
            uncovered_pkgs.append((pkg_cell, dx_pkg, dy_pkg))

        fallback_dx = 0.0
        fallback_dy = 0.0
        if inferred_pkg_deltas:
            xs_d = sorted(p[0] for p in inferred_pkg_deltas)
            ys_d = sorted(p[1] for p in inferred_pkg_deltas)
            fallback_dx = xs_d[len(xs_d) // 2]
            fallback_dy = ys_d[len(ys_d) // 2]

        for c_cell, items, owners in common_cell_offsets.values():
            valid_offsets = [
                ((dx_p if dx_p is not None else fallback_dx) - cx,
                 (dy_p if dy_p is not None else fallback_dy) - cy)
                for dx_p, dy_p, cx, cy in items
            ]
            off0 = valid_offsets[0]
            if all(math.hypot(ox_i - off0[0], oy_i - off0[1]) <= 0.05 for ox_i, oy_i in valid_offsets):
                injected_polygons += _add_local_shapes_to_cell(c_cell, sized_by_layer, local_labels, off0)
                touched_any_cell = True
                if not primary_common_name or c_cell.name == 'G_COMMON':
                    primary_common_name = c_cell.name
            else:
                # Inconsistent G_COMMON reference origin across packages: fall back to dedicated cell.
                for pkg_cell, dx_p, dy_p in owners:
                    uncovered_pkgs.append((pkg_cell, dx_p, dy_p))

        if uncovered_pkgs:
            # Prefer exact name 'G_COMMON' whenever not already taken by another cell.
            preferred = 'G_COMMON' if 'G_COMMON' not in existing_names else 'G_COMMON_STATIC'
            new_name = _unique_cell_name(preferred, existing_names)
            g_static = out_lib.new_cell(new_name)
            injected_polygons += _add_local_shapes_to_cell(g_static, sized_by_layer, local_labels, (0.0, 0.0))
            touched_any_cell = True
            if not primary_common_name or new_name == 'G_COMMON':
                primary_common_name = new_name
            seen_pkg_ids = set()
            for pkg_cell, dx_p, dy_p in uncovered_pkgs:
                if id(pkg_cell) in seen_pkg_ids:
                    continue
                seen_pkg_ids.add(id(pkg_cell))
                off_x = dx_p if dx_p is not None else fallback_dx
                off_y = dy_p if dy_p is not None else fallback_dy
                pkg_cell.add(gdstk.Reference(g_static, origin=(off_x, off_y)))

        # Legacy DieShiftAnalyze bypass packages may reference G_NOMINAL directly on out_top.
        nom_refs = [
            ref for ref in out_top.references
            if (ref.cell_name == 'G_NOMINAL' or ref.cell_name.startswith('G_NOMINAL_S')) and _simple_ref(ref)
        ]
        if nom_refs:
            seen_nom = set()
            for ref in nom_refs:
                n_cell = ref.cell if isinstance(ref.cell, gdstk.Cell) else by_name.get(ref.cell_name)
                if n_cell is not None and id(n_cell) not in seen_nom:
                    seen_nom.add(id(n_cell))
                    injected_polygons += _add_local_shapes_to_cell(n_cell, sized_by_layer, local_labels, (ox, oy))
                    touched_any_cell = True
                    if not primary_common_name:
                        primary_common_name = n_cell.name
    elif pos_list:
        # Case B: out_top is already flattened (no Package_* cells), with surviving measured positions.
        top_g_refs = [
            ref for ref in out_top.references
            if _is_g_common_name(ref.cell_name) and _simple_ref(ref)
        ]
        # Build canonical candidate shifts D = ref.origin - position_um for all 3 backends:
        #   - DieShiftAnalyze: package_center - board_origin = (bw/2, bh/2)
        #   - DieWarpStudio:   -board_origin
        #   - LayerRunner:     (0, 0)
        candidates = []
        bounds = (server_info or {}).get('board_bounds_um') or inferred_bounds
        if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
            bw = float(bounds[2]) - float(bounds[0])
            bh = float(bounds[3]) - float(bounds[1])
            candidates.append((0.5 * bw, 0.5 * bh))
            # DieShiftAnalyze rounds package_center to DBU before subtracting.
            if dbu_um > 0:
                cx_r = round((float(bounds[0]) + float(bounds[2])) / (2.0 * dbu_um)) * dbu_um
                cy_r = round((float(bounds[1]) + float(bounds[3])) / (2.0 * dbu_um)) * dbu_um
                candidates.append((cx_r - ox, cy_r - oy))
        candidates.append((-ox, -oy))
        candidates.append((0.0, 0.0))

        matched_shift, matched_pos_indices = (
            _match_flat_g_common_refs(top_g_refs, pos_list, candidates)
            if top_g_refs else (None, set())
        )
        if matched_shift is not None:
            dx_c, dy_c = matched_shift
            touched_cells = {}
            for ref in top_g_refs:
                c_cell = ref.cell if isinstance(ref.cell, gdstk.Cell) else by_name.get(ref.cell_name)
                if c_cell is not None and id(c_cell) not in touched_cells:
                    touched_cells[id(c_cell)] = c_cell
            for c_cell in touched_cells.values():
                injected_polygons += _add_local_shapes_to_cell(c_cell, sized_by_layer, local_labels, (-dx_c, -dy_c))
                touched_any_cell = True
                if not primary_common_name or c_cell.name == 'G_COMMON':
                    primary_common_name = c_cell.name
            uncovered_positions = [pos_list[i] for i in range(len(pos_list)) if i not in matched_pos_indices]
        else:
            uncovered_positions = list(pos_list)

        if uncovered_positions:
            preferred = 'G_COMMON' if 'G_COMMON' not in existing_names else 'G_COMMON_STATIC'
            new_name = _unique_cell_name(preferred, existing_names)
            g_static = out_lib.new_cell(new_name)
            injected_polygons += _add_local_shapes_to_cell(g_static, sized_by_layer, local_labels, (0.0, 0.0))
            touched_any_cell = True
            if not primary_common_name or new_name == 'G_COMMON':
                primary_common_name = new_name
            out_top.add(*(gdstk.Reference(g_static, origin=xy) for xy in uncovered_positions))

    injected_layers = (
        [
            missing_map[pair]['layer_key']
            for pair in sorted(missing_pairs)
            if pair in sized_by_layer or any((int(lb.layer), int(lb.texttype)) == pair for lb in local_labels)
        ]
        if touched_any_cell else []
    )
    return dict(
        injected_layers=injected_layers,
        injected_polygons=int(injected_polygons),
        common_cell_name=primary_common_name,
        empty_source_layers=empty_source_layers,
        modified=bool(injected_layers or names_changed),
    )
