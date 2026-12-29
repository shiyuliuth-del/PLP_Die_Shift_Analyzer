"""Line-width / line-spacing gate policy, per-package evaluation, and shared G_ORIGINAL cell builder."""
import json
import math
from pathlib import Path

STRATEGY_NONE = 'none'
STRATEGY_SPEC1_FILL_ORIGINAL = 'spec1_fill_original'

STRATEGY_ITEMS = (
    (STRATEGY_NONE, '无'),
    (STRATEGY_SPEC1_FILL_ORIGINAL, '超出规格1自动填充原始图形'),
)

_STRATEGY_ALIASES = {
    '': STRATEGY_NONE,
    'none': STRATEGY_NONE,
    '无': STRATEGY_NONE,
    'spec1_fill_original': STRATEGY_SPEC1_FILL_ORIGINAL,
    '超出规格1自动填充原始图形': STRATEGY_SPEC1_FILL_ORIGINAL,
}

ORIGINAL_CELL_NAME = 'G_ORIGINAL'
_WS_EPS_UM = 1e-6


def _nonneg_2dp(value, label):
    if value is None or value == '':
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{label}须为非负数值')
    num = float(value)
    if not math.isfinite(num) or num < 0.0 or num > 1e6:
        raise ValueError(f'{label}须为 0～1000000 μm 范围内的有限数值')
    return round(num, 2)


def normalize_ws_gate(raw=None):
    """Validate and normalize a W/S gate policy dictionary."""
    if raw is None:
        return dict(
            enabled=False,
            strategy=STRATEGY_NONE,
            width_um=0.0,
            spacing_um=0.0,
            spec1_width_um=0.0,
            spec1_spacing_um=0.0,
        )
    if not isinstance(raw, dict):
        raise ValueError('线宽/线距卡控策略配置须为对象')
    enabled = raw.get('enabled', False)
    if type(enabled) is not bool:
        raise ValueError('线宽/线距卡控策略开关须为布尔值')
    raw_strategy = str(raw.get('strategy', STRATEGY_NONE) or STRATEGY_NONE).strip()
    strategy = _STRATEGY_ALIASES.get(raw_strategy) or _STRATEGY_ALIASES.get(raw_strategy.lower())
    if strategy is None:
        raise ValueError(f'未知线宽/线距卡控应对策略：{raw_strategy}')
    return dict(
        enabled=enabled,
        strategy=strategy,
        width_um=_nonneg_2dp(raw.get('width_um', 0.0), '线宽阈值'),
        spacing_um=_nonneg_2dp(raw.get('spacing_um', 0.0), '线距阈值'),
        spec1_width_um=_nonneg_2dp(raw.get('spec1_width_um', 0.0), '规格1线宽阈值'),
        spec1_spacing_um=_nonneg_2dp(raw.get('spec1_spacing_um', 0.0), '规格1线距阈值'),
    )


def ws_gate_config_entry(policy):
    """Return canonical config entry for task ledger freezing, or None when disabled."""
    norm = normalize_ws_gate(policy)
    return norm if norm['enabled'] else None


def is_ws_gate_enabled(policy):
    return bool(isinstance(policy, dict) and policy.get('enabled'))


def is_spec1_strategy(policy):
    return is_ws_gate_enabled(policy) and policy.get('strategy') == STRATEGY_SPEC1_FILL_ORIGINAL


def ws_gate_search_limits(policy):
    """Return the active (max_w_limit, max_s_limit) thresholds requiring per-package detection."""
    if not is_ws_gate_enabled(policy):
        return 0.0, 0.0
    w_lim = float(policy.get('width_um') or 0.0)
    s_lim = float(policy.get('spacing_um') or 0.0)
    if is_spec1_strategy(policy):
        w_lim = max(w_lim, float(policy.get('spec1_width_um') or 0.0))
        s_lim = max(s_lim, float(policy.get('spec1_spacing_um') or 0.0))
    return w_lim, s_lim


def ws_gate_needs_per_package_ws(policy):
    w_lim, s_lim = ws_gate_search_limits(policy)
    return w_lim > 0.0 or s_lim > 0.0


def _finite_nonneg(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) and val >= 0.0 else None


def format_ws_pair(min_width_um, min_spacing_um):
    """Format (width, spacing) independently to 2dp so a single missing side never masks the other."""
    mw = _finite_nonneg(min_width_um)
    ms = _finite_nonneg(min_spacing_um)
    w_txt = f'{mw:.2f}' if mw is not None else '--'
    s_txt = f'{ms:.2f}' if ms is not None else '--'
    return f'{w_txt}/{s_txt}'


def receipt_has_required_ws(policy, receipt):
    """Return True iff ``receipt`` provides finite non-negative W/S for every active gate dimension."""
    if not isinstance(receipt, dict):
        return False
    mw = _finite_nonneg(receipt.get('min_width_um'))
    ms = _finite_nonneg(receipt.get('min_spacing_um'))
    w_lim, s_lim = ws_gate_search_limits(policy)
    if w_lim <= 0.0 and s_lim <= 0.0:
        return mw is not None or ms is not None
    if w_lim > 0.0 and mw is None:
        return False
    if s_lim > 0.0 and ms is None:
        return False
    return True


def evaluate_package_ws(policy, receipt, *, min_width_um=None, min_spacing_um=None):
    """Apply W/S gate policy to a single package receipt idempotently (zero double counting).

    Semantics:
    - Primary ``(width_um, spacing_um)`` violation marks ``ws_gate_violation=True`` and counts
      the package once in ERROR (and ``*_ERROR.xlsx``) without changing FAIL count.
    - When strategy is ``超出规格1自动填充原始图形`` and ``(spec1_width_um, spec1_spacing_um)``
      is violated (on a reconstructed package, not already nominal-bypassed):
      marks ``ws_spec1_filled=True``, counts once in ``超规格1`` and once in ``ERROR``,
      does NOT count in ``FAIL``, and schedules replacement with the single shared
      ``G_ORIGINAL`` cell (with all reconstructed geometry and diagnostic markers cleared).
    """
    rec = dict(receipt) if isinstance(receipt, dict) else {}
    mw = _finite_nonneg(min_width_um)
    if mw is None:
        mw = _finite_nonneg(rec.get('min_width_um'))
    ms = _finite_nonneg(min_spacing_um)
    if ms is None:
        ms = _finite_nonneg(rec.get('min_spacing_um'))
    if mw is not None:
        rec['min_width_um'] = round(mw, 4)
    if ms is not None:
        rec['min_spacing_um'] = round(ms, 4)

    raw_failed = int(rec.get('ws_original_failed_packages', rec.get('failed_packages', 0)) or 0)
    raw_conn_fail = int(rec.get('ws_original_connection_failure_count', rec.get('connection_failure_count', 0)) or 0)
    raw_drc = int(rec.get('ws_original_drc_count', rec.get('drc_count', 0)) or 0)
    raw_feasible = rec.get('feasible')
    had_backend_fail = bool(raw_failed > 0 or raw_conn_fail > 0 or (raw_feasible is False))
    had_backend_issue = bool(raw_drc > 0 or had_backend_fail)

    primary_violated = False
    spec1_violated = False
    width_violated = False
    spacing_violated = False
    if is_ws_gate_enabled(policy) and not rec.get('use_nominal'):
        w_lim = float(policy.get('width_um') or 0.0)
        s_lim = float(policy.get('spacing_um') or 0.0)
        p_w_bad = bool(w_lim > 0.0 and mw is not None and mw + _WS_EPS_UM < w_lim)
        p_s_bad = bool(s_lim > 0.0 and ms is not None and ms + _WS_EPS_UM < s_lim)
        if p_w_bad or p_s_bad:
            primary_violated = True
        width_violated |= p_w_bad
        spacing_violated |= p_s_bad
        if is_spec1_strategy(policy):
            s1_w = float(policy.get('spec1_width_um') or 0.0)
            s1_s = float(policy.get('spec1_spacing_um') or 0.0)
            s1_w_bad = bool(s1_w > 0.0 and mw is not None and mw + _WS_EPS_UM < s1_w)
            s1_s_bad = bool(s1_s > 0.0 and ms is not None and ms + _WS_EPS_UM < s1_s)
            if s1_w_bad or s1_s_bad:
                spec1_violated = True
            width_violated |= s1_w_bad
            spacing_violated |= s1_s_bad

    if primary_violated:
        rec['ws_gate_violation'] = True
        rec['ws_gate_limits'] = [float(policy.get('width_um') or 0.0), float(policy.get('spacing_um') or 0.0)]
    else:
        rec.pop('ws_gate_violation', None)
        rec.pop('ws_gate_limits', None)

    if width_violated:
        rec['ws_width_violated'] = True
    else:
        rec.pop('ws_width_violated', None)
    if spacing_violated:
        rec['ws_spacing_violated'] = True
    else:
        rec.pop('ws_spacing_violated', None)

    if spec1_violated:
        rec['ws_spec1_filled'] = True
        rec['ws_spec1_limits'] = [
            float(policy.get('spec1_width_um') or 0.0),
            float(policy.get('spec1_spacing_um') or 0.0),
        ]
        rec['ws_original_failed_packages'] = raw_failed
        rec['ws_original_connection_failure_count'] = raw_conn_fail
        rec['ws_original_drc_count'] = raw_drc
    else:
        rec.pop('ws_spec1_filled', None)
        rec.pop('ws_spec1_limits', None)

    is_spec1 = bool(spec1_violated)
    is_fail = False if is_spec1 else bool(had_backend_fail)
    is_error = bool(had_backend_issue or primary_violated or is_spec1)
    return dict(
        receipt=rec,
        primary_violated=primary_violated,
        spec1_violated=spec1_violated,
        width_violated=width_violated,
        spacing_violated=spacing_violated,
        is_error=is_error,
        is_fail=is_fail,
        is_spec1=is_spec1,
        actual_width_um=mw,
        actual_spacing_um=ms,
    )


def _size_layer_polygons(polygons_xy, amount_um, dbu_um):
    """Apply signed output compensation to one layer's polygons (KLayout if available, else Shapely mitre)."""
    import numpy as np
    import shapely

    if not polygons_xy or abs(amount_um) < dbu_um * 0.5:
        return polygons_xy
    distance_dbu = int(round(amount_um / dbu_um))
    if not distance_dbu:
        return polygons_xy

    try:
        import klayout.db as kdb
    except Exception:
        kdb = None

    if kdb is not None:
        inv = 1.0 / dbu_um
        reg = kdb.Region()
        Point = kdb.Point
        Polygon = kdb.Polygon
        for pts in polygons_xy:
            arr = np.rint(np.asarray(pts, dtype=np.float64) * inv).astype(np.int64)
            if len(arr) >= 3:
                reg.insert(Polygon([Point(px, py) for px, py in arr.tolist()]))
        reg.merge()
        reg.size(distance_dbu, distance_dbu, 2)
        out = []
        for poly in reg.each():
            simple = poly.resolved_holes() if poly.holes() else poly
            pts = np.array([(pt.x * dbu_um, pt.y * dbu_um) for pt in simple.each_point_hull()], dtype=np.float64)
            if len(pts) >= 3:
                out.append(pts)
        return out

    from die_shift_studio.gds_merge import winding_outline

    geoms = []
    for pts in polygons_xy:
        if len(pts) < 3:
            continue
        g = shapely.Polygon(pts)
        if not g.is_valid:
            try:
                g = g.buffer(0)
            except shapely.GEOSException:
                continue
        if not g.is_empty:
            geoms.append(g)
    if not geoms:
        return []
    merged = shapely.union_all(geoms)
    sized = merged.buffer(amount_um, join_style='mitre', mitre_limit=2.0)
    if sized.is_empty:
        return []
    out = []
    for part in shapely.get_parts(sized):
        if part.is_empty or part.geom_type != 'Polygon':
            continue
        outline = winding_outline(part) if part.interiors else np.asarray(part.exterior.coords[:-1], dtype=np.float64)
        if len(outline) >= 3:
            out.append(outline)
    return out


def _resolve_project_source_and_options(project_path, server_info=None, *, layer_definition=None, project_root=None):
    """Extract source GDS/OAS path, top cell, export layers, compensation, and board origin."""
    from pathlib import PureWindowsPath
    from die_shift_studio.jobs import stored_path
    from die_shift_studio.output_compensation import normalize as normalize_compensation
    from .layer_def_common import (
        extract_border_layers_from_layer_def,
        extract_required_via_route_layers,
        resolve_layer_definition,
    )

    proj_file = Path(project_path).resolve()
    proj = json.loads(proj_file.read_text(encoding='utf-8-sig')) if proj_file.is_file() else {}
    if not isinstance(proj, dict):
        proj = {}
    info = server_info if isinstance(server_info, dict) else {}

    resolved_ldef, _ = resolve_layer_definition(
        proj_file, explicit_layer_def=layer_definition, project_root=project_root,
    )
    required_vr = extract_required_via_route_layers(resolved_ldef) if resolved_ldef else []

    def _probe_drawing(raw_val):
        if not isinstance(raw_val, str) or not raw_val.strip() or '\x00' in raw_val:
            return None
        text = raw_val.strip()
        p = stored_path(text).expanduser()
        cands = [p] if p.is_absolute() else [proj_file.parent / p]
        if project_root is not None and not p.is_absolute():
            cands.append(Path(project_root) / p)
        # Relocated / cross-OS fallback (e.g. Windows absolute path in project JSON opened on Linux).
        base_name = PureWindowsPath(text).name if ('\\' in text or ':' in text) else p.name
        if base_name:
            cands.append(proj_file.parent / base_name)
            if project_root is not None:
                cands.append(Path(project_root) / base_name)
        for cand in cands:
            try:
                if cand.is_file() and cand.suffix.lower() in ('.gds', '.gdsii', '.oas', '.oasis'):
                    return cand.resolve()
            except OSError:
                continue
        return None

    source_path = None
    for cand in (info.get('source'), info.get('source_path')):
        source_path = _probe_drawing(cand)
        if source_path is not None:
            break
    if source_path is None:
        cfg_block = proj.get('config') if isinstance(proj.get('config'), dict) else {}
        for raw_gds in (
            proj.get('gds_path'), proj.get('source'), proj.get('gds'),
            proj.get('source_gds'), cfg_block.get('source'),
        ):
            source_path = _probe_drawing(raw_gds)
            if source_path is not None:
                break
    if source_path is None and isinstance(resolved_ldef, dict):
        for raw_ld_src in (resolved_ldef.get('source_drawing'), resolved_ldef.get('source_file'), resolved_ldef.get('drawing_path')):
            source_path = _probe_drawing(raw_ld_src)
            if source_path is not None:
                break
    if source_path is None or not source_path.is_file():
        raise FileNotFoundError(f'无法定位用于填充原始图形的源图纸：{proj_file}')

    top_name = proj.get('top_cell') or proj.get('top_name') or proj.get('top') or info.get('top_cell') or None

    export_layers = None
    if isinstance(proj.get('layer_exports'), dict) and proj['layer_exports']:
        export_layers = {str(k) for k, on in proj['layer_exports'].items() if on}
    elif isinstance(proj.get('export_flags'), dict) and proj['export_flags']:
        export_layers = {str(k) for k, on in proj['export_flags'].items() if on}
    elif isinstance(proj.get('roles'), dict) and proj['roles']:
        from die_shift_studio.layer_roles import EXPORT_ONLY, canonical_roles, default_export
        old_roles = proj['roles']
        roles_norm = canonical_roles(old_roles, proj.get('layer_motions') or proj.get('motions'))
        export_layers = {
            str(k) for k, role in roles_norm.items()
            if default_export(role) or old_roles.get(k) == EXPORT_ONLY
        }
    if required_vr and export_layers is not None:
        export_layers = set(export_layers) | {r['layer_key'] for r in required_vr}

    raw_comp = proj.get('layer_compensation')
    compensation = normalize_compensation(raw_comp) if isinstance(raw_comp, dict) and raw_comp else {}
    for r in required_vr:
        lk = r['layer_key']
        comp_v = float(r.get('compensation_um') or 0.0)
        if str(r.get('reconstruct') or '').strip() in ('', '不参与'):
            # Non-reconstructed layers are governed by layer_definition (allowing explicit override or 0.0).
            if comp_v:
                compensation[lk] = comp_v
            else:
                compensation.pop(lk, None)
        elif lk not in compensation and comp_v:
            compensation[lk] = comp_v
    if export_layers is not None:
        compensation = {k: v for k, v in compensation.items() if k in export_layers}

    board_origin = None
    bounds = info.get('board_bounds_um')
    if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
        board_origin = (float(bounds[0]), float(bounds[1]))

    border_layers = set()
    if resolved_ldef:
        border_layers.update(extract_border_layers_from_layer_def(resolved_ldef))
    roles = proj.get('roles')
    if isinstance(roles, dict):
        for k, role in roles.items():
            if role in ('封装边框', '封装边界'):
                parts = str(k).split('/')
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    border_layers.add((int(parts[0]), int(parts[1])))
    for pkg_layer in (
        proj.get('pkg_layer'),
        proj.get('package_layer'),
        (proj.get('settings') or {}).get('pkg_layer') if isinstance(proj.get('settings'), dict) else None,
        (proj.get('config') or {}).get('pkg_layer') if isinstance(proj.get('config'), dict) else None,
    ):
        if isinstance(pkg_layer, (list, tuple)) and len(pkg_layer) == 2:
            try:
                border_layers.add((int(pkg_layer[0]), int(pkg_layer[1])))
            except (TypeError, ValueError):
                pass
        elif isinstance(pkg_layer, str) and '/' in pkg_layer:
            parts = pkg_layer.split('/')
            if len(parts) == 2 and parts[0].strip().isdigit() and parts[1].strip().isdigit():
                border_layers.add((int(parts[0]), int(parts[1])))

    layer_def_names = {
        (int(r['layer']), int(r['datatype'])): str(r['name'])
        for r in required_vr
        if r.get('name')
    }

    return dict(
        source_path=source_path,
        top_name=top_name,
        export_layers=export_layers,
        compensation=compensation,
        board_origin=board_origin,
        border_layers=border_layers,
        layer_def_names=layer_def_names,
        resolved_layer_def=resolved_ldef,
        required_via_route=required_vr,
    )


def build_original_cell_in_library(out_lib, project_path, server_info=None, *,
                                   cell_name=ORIGINAL_CELL_NAME, used_names=None,
                                   layer_definition=None, project_root=None,
                                   result_options=None):
    """Build ONE shared nominal original package Cell in ``out_lib`` with origin at (0, 0).

    Includes configured project export layers, all via/route layers declared in
    ``layer_definition``, and signed layer compensation (matching project nominal output),
    translated by ``-board_origin`` so placing the Cell at each package's ``position_um``
    aligns identically across all three backends.
    """
    import gdstk
    import numpy as np

    from .layer_def_common import (
        _extract_border_bounds_and_centroid,
        _infer_border_layers_from_lib_names,
        _resolve_secondary_layerdef_drawing,
        _select_source_top_cell,
    )

    spec = _resolve_project_source_and_options(
        project_path, server_info, layer_definition=layer_definition, project_root=project_root,
    )
    src_path = spec['source_path']
    reader = gdstk.read_gds if src_path.suffix.lower() in ('.gds', '.gdsii') else gdstk.read_oas
    src_lib = reader(str(src_path), unit=out_lib.unit)
    border_layers = set(spec['border_layers']) or _infer_border_layers_from_lib_names(src_lib)
    preferred = set(border_layers)
    if spec['export_layers']:
        for lk in spec['export_layers']:
            parts = str(lk).split('/')
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                preferred.add((int(parts[0]), int(parts[1])))
    top = _select_source_top_cell(src_lib, spec['top_name'], preferred_layers=preferred)
    if top is None:
        raise ValueError(f'源图纸没有顶层单元：{src_path.name}')

    raw_polys = top.get_polygons(apply_repetitions=True, include_paths=True, depth=None)
    raw_labels = top.get_labels(apply_repetitions=True, depth=None)

    origin = spec['board_origin']
    if origin is None and border_layers:
        xs, ys = [], []
        for poly in raw_polys:
            if (poly.layer, poly.datatype) in border_layers and len(poly.points):
                xs.append(float(np.min(poly.points[:, 0])))
                ys.append(float(np.min(poly.points[:, 1])))
        if xs and ys:
            origin = (min(xs), min(ys))
    if origin is None:
        origin = (0.0, 0.0)
    ox, oy = float(origin[0]), float(origin[1])

    export_layers = spec['export_layers']
    compensation = spec['compensation']
    dbu_um = (out_lib.precision / out_lib.unit) if (out_lib.precision and out_lib.unit) else 1e-3

    # Allocate a collision-free shared cell name starting with G_.
    existing = used_names if used_names is not None else {c.name for c in out_lib.cells}
    final_name = cell_name
    if final_name in existing:
        seq = 1
        while f'{cell_name}_{seq}' in existing:
            seq += 1
        final_name = f'{cell_name}_{seq}'
    existing.add(final_name)

    cell = out_lib.new_cell(final_name)
    origin_vec = np.array([ox, oy], dtype=np.float64)
    by_layer = {}
    for poly in raw_polys:
        key = f'{poly.layer}/{poly.datatype}'
        if export_layers is not None and key not in export_layers:
            continue
        pts = np.asarray(poly.points, dtype=np.float64)
        if len(pts) < 3:
            continue
        # Translate to local package origin (0, 0) BEFORE KLayout sizing to avoid 32-bit DBU overflow.
        by_layer.setdefault((poly.layer, poly.datatype), []).append(pts - origin_vec)

    # Secondary fallback: if primary Stage-2 drawing is layer-filtered and omits required
    # via/route layers from layer_definition, recover them from layer_definition['source_drawing'].
    req_pairs = {(int(r['layer']), int(r['datatype'])) for r in (spec.get('required_via_route') or ())}
    still_missing = req_pairs - set(by_layer)
    secondary_labels = []
    secondary_layer_names = {}
    if still_missing:
        sec_path = _resolve_secondary_layerdef_drawing(
            spec.get('resolved_layer_def'), src_path, project_root=project_root,
        )
        if sec_path is not None:
            try:
                sec_reader = gdstk.read_gds if sec_path.suffix.lower() in ('.gds', '.gdsii') else gdstk.read_oas
                sec_lib = sec_reader(str(sec_path), unit=out_lib.unit)
                sec_borders = set(border_layers) or _infer_border_layers_from_lib_names(sec_lib)
                sec_top = _select_source_top_cell(sec_lib, None, preferred_layers=sec_borders | still_missing)
                if sec_top is not None:
                    sec_polys = sec_top.get_polygons(apply_repetitions=True, include_paths=True, depth=None)
                    sec_labels = sec_top.get_labels(apply_repetitions=True, depth=None)
                    sec_bounds, _ = _extract_border_bounds_and_centroid(sec_polys, sec_borders)
                    sec_origin = (sec_bounds[0], sec_bounds[1]) if sec_bounds is not None else origin
                    sec_ox, sec_oy = float(sec_origin[0]), float(sec_origin[1])
                    sec_vec = np.array([sec_ox, sec_oy], dtype=np.float64)
                    for poly in sec_polys:
                        pair = (int(poly.layer), int(poly.datatype))
                        if pair not in still_missing:
                            continue
                        pts = np.asarray(poly.points, dtype=np.float64)
                        if len(pts) < 3:
                            continue
                        by_layer.setdefault(pair, []).append(pts - sec_vec)
                    for label in sec_labels:
                        pair = (int(label.layer), int(label.texttype))
                        if pair not in still_missing:
                            continue
                        clone = label.copy()
                        clone.origin = (float(clone.origin[0]) - sec_ox, float(clone.origin[1]) - sec_oy)
                        secondary_labels.append(clone)
                    secondary_layer_names = dict(sec_lib.layer_names or {})
            except Exception:
                pass

    for (layer, datatype), poly_list in sorted(by_layer.items()):
        key = f'{layer}/{datatype}'
        amount = float(compensation.get(key, 0.0) or 0.0)
        if amount:
            poly_list = _size_layer_polygons(poly_list, amount, dbu_um)
        for pts in poly_list:
            cell.add(gdstk.Polygon(np.asarray(pts, dtype=np.float64), layer=layer, datatype=datatype))

    for label in raw_labels:
        key = f'{label.layer}/{label.texttype}'
        if export_layers is not None and key not in export_layers:
            continue
        clone = label.copy()
        clone.origin = (float(clone.origin[0]) - ox, float(clone.origin[1]) - oy)
        cell.add(clone)
    for clone in secondary_labels:
        cell.add(clone)

    if isinstance(result_options, dict) and result_options.get('optimize_drawing') and cell.polygons:
        try:
            from .result_geometry import optimize_single_cell
            optimize_single_cell(cell, dbu_um, result_options)
        except Exception:
            pass

    def _has_gname(entry):
        if isinstance(entry, (tuple, list)):
            return bool(entry) and bool(entry[0])
        return bool(entry)

    merged_names = dict(out_lib.layer_names)
    for source_names in (src_lib.layer_names or {}, secondary_layer_names):
        for lk, names in source_names.items():
            if not _has_gname(merged_names.get(lk)) and _has_gname(names):
                merged_names[lk] = names
    for lk, lname in (spec.get('layer_def_names') or {}).items():
        if not _has_gname(merged_names.get(lk)):
            merged_names[lk] = (lname, '')
    if merged_names != out_lib.layer_names:
        out_lib.layer_names = merged_names

    return cell
