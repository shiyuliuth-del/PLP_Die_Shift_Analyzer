"""Optimize emitted polygons on the writer's integer grid."""
import gc
from functools import lru_cache
import math
import struct

import gdstk
import numpy as np
import shapely


def _optimize_ring_chunk(grid, opt_tol_dbu, corner_angle_deg, enable_arc_uniform, enable_curve_uniform, raw_list):
    """Worker-process batch optimization of unique relative rings (pickles only pure-NumPy tuples)."""
    out = []
    for raw_rel in raw_list:
        res = _cached_optimize_rel_ring(
            grid, opt_tol_dbu, corner_angle_deg, enable_arc_uniform, enable_curve_uniform, raw_rel
        )
        out.append((raw_rel, res))
    return out


def _as_valid_poly(pts, is_simple):
    try:
        poly = shapely.polygons(pts)
        if not is_simple and not shapely.is_valid(poly):
            poly = poly.buffer(0)
        return poly
    except shapely.GEOSException:
        return None


def _changed_edge_component_bboxes(before_rel, after_rel):
    """Return tuple of tight DBU bboxes enclosing each connected component of E(before) Δ E(after).

    Because ∂(E(B) - E(A)) == 0 at every vertex for matching-winding simple polygons, every
    connected component C_k of the changed edges (E(B) \\ E(A)) ∪ (E(A) \\ E(B)) is a closed
    1-cycle whose axis-aligned bounding box strictly encloses its local slivers, so
    (B Δ A) ⊆ ⋃_k bbox(C_k). Splitting distant changed arcs into separate tiny boxes avoids
    false neighbor overlaps across the unchanged middle of long traces.
    Returns None when E(before) == E(after).
    """
    nb = len(before_rel)
    na = len(after_rel)
    if nb < 3 or na < 3:
        return None
    bl = before_rel.tolist()
    al = after_rel.tolist()
    b0 = bl[-1]
    b_edges = []
    for p in bl:
        b_edges.append((b0[0], b0[1], p[0], p[1]))
        b0 = p
    a0 = al[-1]
    a_edges = []
    for p in al:
        a_edges.append((a0[0], a0[1], p[0], p[1]))
        a0 = p
    b_set = set(b_edges)
    a_set = set(a_edges)
    diff = [e for e in b_edges if e not in a_set]
    diff.extend(e for e in a_edges if e not in b_set)
    if not diff:
        return None
    if len(diff) <= 6:
        xs = [e[0] for e in diff] + [e[2] for e in diff]
        ys = [e[1] for e in diff] + [e[3] for e in diff]
        return ((min(xs), min(ys), max(xs), max(ys)),)

    parent = {}
    boxes = {}
    for x1, y1, x2, y2 in diff:
        u = (x1, y1)
        v = (x2, y2)
        if u not in parent:
            parent[u] = u
            boxes[u] = [x1, y1, x1, y1]
        if v not in parent:
            parent[v] = v
            boxes[v] = [x2, y2, x2, y2]
        ru = u
        while parent[ru] != ru:
            parent[ru] = parent[parent[ru]]
            ru = parent[ru]
        rv = v
        while parent[rv] != rv:
            parent[rv] = parent[parent[rv]]
            rv = parent[rv]
        if ru != rv:
            parent[rv] = ru
            bu = boxes[ru]
            bv_b = boxes.pop(rv)
            if bv_b[0] < bu[0]:
                bu[0] = bv_b[0]
            if bv_b[1] < bu[1]:
                bu[1] = bv_b[1]
            if bv_b[2] > bu[2]:
                bu[2] = bv_b[2]
            if bv_b[3] > bu[3]:
                bu[3] = bv_b[3]
    return tuple(tuple(b) for b in boxes.values())


def _changed_edges_bbox(before_rel, after_rel):
    """Backward-compatible single enclosing bbox helper."""
    comps = _changed_edge_component_bboxes(before_rel, after_rel)
    if not comps:
        return None
    if len(comps) == 1:
        return comps[0]
    return (
        min(b[0] for b in comps),
        min(b[1] for b in comps),
        max(b[2] for b in comps),
        max(b[3] for b in comps),
    )


@lru_cache(maxsize=8192)
def _cached_rel_delta_dbu(raw_rel, after_raw_rel, is_simple):
    """Lazily compute and cache translation-invariant (before Δ after) in integer DBU once per unique shape."""
    rel = np.frombuffer(raw_rel, dtype=np.int64).reshape(-1, 2).astype(np.float64)
    aft = np.frombuffer(after_raw_rel, dtype=np.int64).reshape(-1, 2).astype(np.float64)
    bp = _as_valid_poly(rel, is_simple)
    ap = _as_valid_poly(aft, is_simple)
    if bp is None or ap is None:
        return None
    try:
        return bp.symmetric_difference(ap)
    except shapely.GEOSException:
        try:
            return bp.buffer(0).symmetric_difference(ap.buffer(0))
        except shapely.GEOSException:
            return None


def _shift_scale_delta(rel_delta_dbu, base, grid):
    """Map DBU relative delta to global µm in one step: (c + base) * grid (zero float64 ULP drift)."""
    bx = float(base[0])
    by = float(base[1])
    g = float(grid)
    if bx or by:
        return shapely.transform(rel_delta_dbu, lambda c, _bx=bx, _by=by, _g=g: (c + (_bx, _by)) * _g)
    return shapely.transform(rel_delta_dbu, lambda c, _g=g: c * _g)


def _fast_hausdorff_le(fb, fa, bound_um):
    """O((N+M) log(N+M)) bounded Hausdorff check avoiding GEOS's O(N*M) brute-force scan."""
    def _boundary_data(poly):
        rings = [shapely.get_coordinates(poly.exterior)]
        for r in poly.interiors:
            rings.append(shapely.get_coordinates(r))
        a_parts = [c[:-1] for c in rings if len(c) >= 2]
        b_parts = [c[1:] for c in rings if len(c) >= 2]
        pts = np.concatenate(a_parts, axis=0)
        b_pts = np.concatenate(b_parts, axis=0)
        return pts, b_pts

    try:
        pts_b, b_b = _boundary_data(fb)
        pts_a, b_a = _boundary_data(fa)
        # Fast O(N) exclusion of identical vertices (distance == 0).
        pt_dt = np.dtype((np.void, 16))
        bv = np.ascontiguousarray(pts_b, dtype=np.float64).view(pt_dt).ravel()
        av = np.ascontiguousarray(pts_a, dtype=np.float64).view(pt_dt).ravel()
        diff_b = pts_b[~np.isin(bv, av)]
        diff_a = pts_a[~np.isin(av, bv)]
        if len(diff_b):
            segs_a = shapely.linestrings(np.stack([pts_a, b_a], axis=1))
            tree_a = shapely.STRtree(segs_a)
            hits_b = tree_a.query(shapely.points(diff_b), predicate='dwithin', distance=bound_um)
            if len(np.unique(hits_b[0])) != len(diff_b):
                return False
        if len(diff_a):
            segs_b = shapely.linestrings(np.stack([pts_b, b_b], axis=1))
            tree_b = shapely.STRtree(segs_b)
            hits_a = tree_b.query(shapely.points(diff_a), predicate='dwithin', distance=bound_um)
            if len(np.unique(hits_a[0])) != len(diff_a):
                return False
        return True
    except Exception:
        return bool(shapely.hausdorff_distance(fb, fa) <= bound_um)


@lru_cache(maxsize=32768)
def _cached_optimize_rel_ring(grid, opt_tol_dbu, corner_angle_deg, enable_arc_uniform, enable_curve_uniform, raw_rel):
    """Persistent process-local cache across segments for translation-invariant ring optimization.

    Returns (optimized_rel_pts, max_dev_um, is_simple_valid, rel_changed_bbox) without eagerly
    computing symmetric_difference; exact symmetric_difference is computed lazily ONLY for the
    rare polygons whose changed-edge bbox actually overlaps a same-layer neighbor.
    """
    from .boundary_optimizer import OptimizeConfig, optimize_ring

    rel = np.frombuffer(raw_rel, dtype=np.int64).reshape(-1, 2)
    cfg = OptimizeConfig(
        tolerance_um=float(opt_tol_dbu) * float(grid),
        corner_angle_deg=float(corner_angle_deg),
        enable_arc_uniform=bool(enable_arc_uniform),
        enable_curve_uniform=bool(enable_curve_uniform),
    )
    res = optimize_ring(rel, opt_tol_dbu, cfg)
    if not res.changed:
        return None
    before = shapely.polygons(rel)
    if shapely.is_valid(before):
        if res.max_offset_dbu == 0.0 and res.method == 'cleanup':
            return res.pts, 0.0, True, None
        after = shapely.polygons(res.pts)
        if not shapely.is_valid(after):
            return None
        rel_cboxes = _changed_edge_component_bboxes(rel, res.pts)
        if rel_cboxes is None:
            return res.pts, 0.0, True, None
        # Safe guaranteed upper bound on Hausdorff(before, after) for screening.
        bound_um = (float(opt_tol_dbu) + 1.5) * float(grid)
        return res.pts, bound_um, True, rel_cboxes
    # Support valid GDSII keyhole (hole-bridge) polygons when topology and Hausdorff bound hold.
    try:
        fb = shapely.polygons(rel.astype(np.float64) * grid).buffer(0)
        fa = shapely.polygons(res.pts.astype(np.float64) * grid).buffer(0)
        bound_um = (float(opt_tol_dbu) + 1.5) * float(grid)
        if not (shapely.is_valid(fb) and shapely.is_valid(fa) and not fb.is_empty and not fa.is_empty
                and fb.geom_type == fa.geom_type == 'Polygon'
                and len(fb.interiors) == len(fa.interiors)
                and _fast_hausdorff_le(fb, fa, bound_um)):
            return None
        return res.pts, bound_um, False, None
    except shapely.GEOSException:
        return None


def settings(angle=.1, edge=False, area=1., compact=False, level=9, share_fixed_rdl=True,
             optimize_drawing=False, tolerance_um=0.05, corner_angle_deg=20.0,
             enable_arc_uniform=True, enable_curve_uniform=True):
    if (type(angle) not in (int, float) or not 0 <= angle < 180
            or type(area) not in (int, float) or not math.isfinite(area) or area < 0
            or type(edge) is not bool or type(compact) is not bool
            or type(share_fixed_rdl) is not bool
            or type(optimize_drawing) is not bool
            or type(tolerance_um) not in (int, float) or not math.isfinite(tolerance_um) or not 0 < tolerance_um <= 100
            or type(corner_angle_deg) not in (int, float) or not math.isfinite(corner_angle_deg) or not 0 < corner_angle_deg < 180
            or type(enable_arc_uniform) is not bool
            or type(enable_curve_uniform) is not bool
            or type(level) is not int or not 1 <= level <= 9):
        raise ValueError('精简角或图纸优化参数须在有效范围内，面积容差须非负，编码等级须为 1～9')
    result = dict(angle=angle, edge=edge, area=area, compact=compact, level=level)
    if not share_fixed_rdl:
        result['share_fixed_rdl'] = False
    if optimize_drawing:
        result['optimize_drawing'] = True
        if float(tolerance_um) != 0.05:
            result['tolerance_um'] = float(tolerance_um)
        if float(corner_angle_deg) != 20.0:
            result['corner_angle_deg'] = float(corner_angle_deg)
        if not enable_arc_uniform:
            result['enable_arc_uniform'] = False
        if not enable_curve_uniform:
            result['enable_curve_uniform'] = False
    return result


def ring(points, grid, options):
    """Keep extrema and corners. Only accept simple rings with the original winding."""
    xy = np.rint(points / grid)
    xy = xy[np.any(xy != np.roll(xy, 1, axis=0), axis=1)]
    if len(xy) < 4:
        return xy*grid if len(xy)==3 and shapely.Polygon(xy).area>0 else points
    def turns(vertices):
        a = vertices - np.roll(vertices, 1, axis=0)
        b = np.roll(vertices, -1, axis=0) - vertices
        return np.degrees(np.arctan2(abs(a[:,0]*b[:,1]-a[:,1]*b[:,0]), (a*b).sum(axis=1)))
    limit = options['angle']
    locked_vertices = turns(xy) >= 15.
    locked_vertices[xy[:, 0].argmin()] = True
    locked_vertices[xy[:, 0].argmax()] = True
    locked_vertices[xy[:, 1].argmin()] = True
    locked_vertices[xy[:, 1].argmax()] = True
    # When every vertex is already locked (e.g., orthogonal/45-deg polygons),
    # neither vertex removal nor edge relaxation can modify any coordinate.
    if locked_vertices.all():
        return points
    original = shapely.Polygon(xy)
    if not original.is_valid or original.area == 0:
        return points  # Hole bridges and point contacts are structural vertices.
    winding = original.exterior.is_ccw
    # Remove independent vertices in each sweep. Re-evaluate the resulting
    # angles until no further removal satisfies the threshold.
    for close_only in (True, False):
        while len(xy) > 3:
            if locked_vertices.all():
                break
            candidates = (np.linalg.norm(xy-np.roll(xy,1,axis=0),axis=1) <= 1 if close_only
                          else turns(xy) <= limit)
            eligible = np.flatnonzero(candidates & ~locked_vertices)
            if not len(eligible):
                break
            remove = np.zeros(len(xy), dtype=bool)
            n = len(xy)
            for i in eligible:
                if not remove[i-1] and not remove[(i+1) % n]:
                    remove[i] = True
            if not remove.any() or n - remove.sum() < 3:
                break
            trial = xy[~remove]
            shape = shapely.Polygon(trial)
            while (not shape.is_valid or shape.exterior.is_ccw != winding
                   or options['edge'] and shape.symmetric_difference(original).area * grid**2 > options['area']):
                selected = np.flatnonzero(remove)
                if len(selected) < 2:
                    break
                remove[selected[1::2]] = False
                trial = xy[~remove]
                shape = shapely.Polygon(trial)
            else:
                locked_vertices = locked_vertices[~remove]
                xy = trial
                continue
            break
    if options['edge'] and options['area'] and len(xy) > 3 and not locked_vertices.all():
        baseline = shapely.Polygon(xy)
        lengths = lambda v: np.linalg.norm(v-np.roll(v,1,axis=0), axis=1)
        for _ in range(12):
            prev, nxt = np.roll(xy,1,axis=0), np.roll(xy,-1,axis=0)
            left = lengths(xy)
            right = np.roll(left,-1)
            longer = np.where((left>right)[:,None], prev-xy, nxt-xy)
            step = .5*abs(left-right)/np.maximum(left,right)
            step[locked_vertices] = 0
            accepted = False
            for factor in (1., .5, .25, .125):
                trial = np.rint(xy + longer*(factor*step[:,None]))
                if np.array_equal(trial,xy) or np.min(lengths(trial)) == 0:
                    continue
                shape = shapely.Polygon(trial)
                if (shape.is_valid and shape.exterior.is_ccw == baseline.exterior.is_ccw
                        and np.var(lengths(trial)) < np.var(left)
                        and shape.symmetric_difference(baseline).area * grid**2 < options['area']
                        and shape.symmetric_difference(original).area * grid**2 < options['area']):
                    xy = trial
                    accepted = True
                    break
            if not accepted:
                break
    return xy * grid


def _optimize_config(options):
    from .boundary_optimizer import OptimizeConfig
    return OptimizeConfig(
        tolerance_um=float(options.get('tolerance_um', 0.05)),
        corner_angle_deg=float(options.get('corner_angle_deg', 20.0)),
        enable_arc_uniform=bool(options.get('enable_arc_uniform', True)),
        enable_curve_uniform=bool(options.get('enable_curve_uniform', True)),
    )


def contour_change(original, grid, options):
    if options.get('optimize_drawing'):
        from .boundary_optimizer import optimize_ring
        xy = np.rint(original / grid).astype(np.int64)
        cfg = _optimize_config(options)
        res = optimize_ring(xy, cfg.tolerance_um / grid, cfg)
        if not res.changed:
            return None
        points = res.pts.astype(np.float64) * grid
        if points.shape == original.shape and np.allclose(points, original, rtol=0, atol=grid * 1e-5):
            return None
        before, after = shapely.Polygon(original), shapely.Polygon(points)
        if not before.is_valid or not after.is_valid:
            return None
        return points, before.symmetric_difference(after)
    points = ring(original, grid, options)
    if points.shape == original.shape and np.allclose(points, original, rtol=0, atol=grid*1e-5):
        return None
    before, after = shapely.Polygon(original), shapely.Polygon(points)
    if not before.is_valid or not after.is_valid:
        return None
    return points, before.symmetric_difference(after)


def _poly_bboxes(polygons):
    count = len(polygons)
    boxes = np.empty((count, 4), dtype=np.float64)
    for idx, shape in enumerate(polygons):
        bb = shape.bounding_box()
        if bb is not None:
            boxes[idx, 0], boxes[idx, 1] = bb[0]
            boxes[idx, 2], boxes[idx, 3] = bb[1]
        else:
            boxes[idx] = (math.inf, math.inf, -math.inf, -math.inf)
    return boxes


def _ring_boundary(shape):
    pts = shape.points
    return shapely.LinearRing(pts) if len(pts) >= 3 else shapely.Polygon(pts).boundary


def _transformed_bbox(minx, miny, maxx, maxy, ref):
    if not ref.rotation and ref.magnification == 1 and not ref.x_reflection:
        ox, oy = ref.origin
        return minx + ox, miny + oy, maxx + ox, maxy + oy
    corners = np.array([[minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy]], dtype=np.float64)
    if ref.x_reflection:
        corners[:, 1] = -corners[:, 1]
    if ref.magnification != 1:
        corners *= ref.magnification
    if ref.rotation:
        c, s = math.cos(ref.rotation), math.sin(ref.rotation)
        x = corners[:, 0] * c - corners[:, 1] * s
        y = corners[:, 0] * s + corners[:, 1] * c
        corners[:, 0] = x
        corners[:, 1] = y
    corners[:, 0] += ref.origin[0]
    corners[:, 1] += ref.origin[1]
    return float(corners[:, 0].min()), float(corners[:, 1].min()), float(corners[:, 0].max()), float(corners[:, 1].max())


def _symmetric_delta(original, points):
    before, after = shapely.Polygon(original), shapely.Polygon(points)
    if not before.is_valid:
        before = before.buffer(0)
    if not after.is_valid:
        after = after.buffer(0)
    return before.symmetric_difference(after)


def _bbox_overlap_pairs(q_boxes, t_boxes):
    """Return (q_idx, t_idx) pairs whose axis-aligned bounding boxes overlap (inclusive)."""
    nq, nt = len(q_boxes), len(t_boxes)
    if not nq or not nt:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int64)
    # Vectorized NumPy broadcast for moderate layers avoids GEOS object creation completely.
    if nq * nt <= 2_000_000:
        hit = (
            (q_boxes[:, 0:1] <= t_boxes[None, :, 2])
            & (q_boxes[:, 2:3] >= t_boxes[None, :, 0])
            & (q_boxes[:, 1:2] <= t_boxes[None, :, 3])
            & (q_boxes[:, 3:4] >= t_boxes[None, :, 1])
        )
        qi, ti = np.nonzero(hit)
        return qi.astype(np.int64, copy=False), ti.astype(np.int64, copy=False)
    # Large layer fallback: sweep on sorted x-min with binary search on x-max.
    order = np.argsort(t_boxes[:, 0])
    t_sorted = t_boxes[order]
    t_minx = t_sorted[:, 0]
    t_maxx = t_sorted[:, 2]
    # Prefix max of t_maxx lets us scan only up to searchsorted(q_maxx, 'right').
    qi_parts = []
    ti_parts = []
    right_limits = np.searchsorted(t_minx, q_boxes[:, 2], side='right')
    for qi_val in range(nq):
        hi = int(right_limits[qi_val])
        if hi <= 0:
            continue
        q0, q1, q2, q3 = q_boxes[qi_val]
        sub = t_sorted[:hi]
        m = (sub[:, 2] >= q0) & (sub[:, 1] <= q3) & (sub[:, 3] >= q1)
        hits = np.flatnonzero(m)
        if len(hits):
            qi_parts.append(np.full(len(hits), qi_val, dtype=np.int64))
            ti_parts.append(order[hits].astype(np.int64, copy=False))
    if not qi_parts:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int64)
    return np.concatenate(qi_parts), np.concatenate(ti_parts)


def simplify(cell, grid, options, protected, stop, touches=None, ring_cache=None, rel_cache=None,
             touches_layer=None, ref_boundary_cache=None):
    shapes = cell.polygons
    # Protect every contour where the changed sliver could affect a same-layer neighbor.
    # Index local and referenced geometry; keep diagnostics and templates exact.
    if not shapes:
        return ()
    if options.get('optimize_drawing') and rel_cache is not None:
        updated = list(shapes)
        by_layer = {}
        accepted_direct = []
        inv_grid = 1.0 / grid
        for i, p in enumerate(shapes):
            if stop.is_set():
                raise InterruptedError('已停止图纸精简')
            layer_key = (p.layer, p.datatype)
            if layer_key in protected:
                continue
            original = p.points
            if len(original) <= 4:
                continue
            xy = np.rint(original * inv_grid).astype(np.int64)
            base = xy[0]
            rel = xy - base
            raw_rel = rel.tobytes()
            cached = rel_cache(raw_rel)
            if cached is None:
                continue
            rel_pts, max_dev_um, is_simple, rel_cboxes = cached
            points = (rel_pts + base).astype(np.float64) * grid
            if points.shape == original.shape and np.allclose(points, original, rtol=0, atol=grid * 1e-5):
                continue
            if max_dev_um <= 0.0:
                accepted_direct.append((i, points))
            else:
                by_layer.setdefault(layer_key, []).append((i, base, points, max_dev_um, is_simple, rel_cboxes, raw_rel, rel_pts))

        for i, points in accepted_direct:
            p = shapes[i]
            new = gdstk.Polygon(points, layer=p.layer, datatype=p.datatype)
            new.properties, new.repetition = p.properties, p.repetition
            updated[i] = new

        if by_layer:
            # Index local shapes by layer once; screen neighbors via expanded bbox overlap ->
            # single C++ STRtree.query(predicate='dwithin') -> lazy exact symmetric_difference ONLY
            # on the rare (<1%) pairs that actually lie within max_dev_um of a neighbor!
            local_by_layer = {}
            for idx, shape in enumerate(shapes):
                lk = (shape.layer, shape.datatype)
                if lk in by_layer:
                    local_by_layer.setdefault(lk, []).append(idx)

            ref_polys_by_layer = {}
            ref_boxes_by_layer = {}
            for ref in cell.references:
                if (ref_boundary_cache is not None and not ref.rotation and ref.magnification == 1
                        and not ref.x_reflection and not ref.repetition.size and not ref.cell.references):
                    ox, oy = float(ref.origin[0]), float(ref.origin[1])
                    base_map = ref_boundary_cache.get(ref.cell)
                    if base_map is None:
                        base_map = {}
                        tmp = {}
                        for rp in ref.cell.polygons:
                            tmp.setdefault((rp.layer, rp.datatype), []).append(rp)
                        for lk_r, rpolys in tmp.items():
                            base_map[lk_r] = (rpolys, _poly_bboxes(rpolys), [None] * len(rpolys))
                        ref_boundary_cache[ref.cell] = base_map
                    for lk in by_layer:
                        entry = base_map.get(lk)
                        if entry is not None:
                            rpolys, rboxes, rrings = entry
                            shifted_boxes = rboxes + np.array([ox, oy, ox, oy], dtype=np.float64) if (ox or oy) else rboxes
                            ref_boxes_by_layer.setdefault(lk, []).append(shifted_boxes)
                            ref_polys_by_layer.setdefault(lk, []).append((rpolys, rrings, ox, oy))
                else:
                    grouped = {}
                    for rp in ref.get_polygons():
                        lk = (rp.layer, rp.datatype)
                        if lk in by_layer:
                            grouped.setdefault(lk, []).append(rp)
                    for lk, rpolys in grouped.items():
                        ref_boxes_by_layer.setdefault(lk, []).append(_poly_bboxes(rpolys))
                        ref_polys_by_layer.setdefault(lk, []).append((rpolys, [None] * len(rpolys), 0.0, 0.0))

            for layer_key, cands in by_layer.items():
                if stop.is_set():
                    raise InterruptedError('已停止图纸精简')
                local_idxs = local_by_layer.get(layer_key, ())
                ref_box_chunks = ref_boxes_by_layer.get(layer_key, ())
                blocked = set()
                if len(local_idxs) > 1 or ref_box_chunks:
                    t_chunks = []
                    t_owners = []
                    local_shapes = [shapes[idx] for idx in local_idxs]
                    local_boxes = _poly_bboxes(local_shapes) if local_shapes else None
                    local_pos_map = {idx: pos for pos, idx in enumerate(local_idxs)}
                    if local_shapes:
                        t_chunks.append(local_boxes)
                        t_owners.extend(local_idxs)
                    ref_sources = []
                    for rchunk, rspec in zip(ref_box_chunks, ref_polys_by_layer.get(layer_key, ())):
                        t_chunks.append(rchunk)
                        t_owners.extend([-1] * len(rchunk))
                        ref_sources.append(rspec)
                    t_boxes = np.concatenate(t_chunks, axis=0) if len(t_chunks) > 1 else t_chunks[0]
                    t_owner_arr = np.array(t_owners, dtype=np.int64)

                    # Expand each candidate into its tight changed-edge connected-component boxes.
                    # Because (B Δ A) ⊆ (B ∪ A) ∩ ⋃_k box_k, a neighbor N can ONLY intersect (B Δ A)
                    # if N intersects some box_k AND intersects B or A! Both checks use fast C++
                    # GEOS `intersects` (never slow `dwithin` on LinearRings), eliminating parallel
                    # 45-deg traces AND distant seams before symmetric_difference is ever called!
                    q_box_rows = []
                    q_cand_pos = []
                    q_owner_ids = []
                    eps = 1e-6 + 0.5 * grid
                    for c_pos, (owner_id, base, _, max_dev_um, _, rel_cboxes, _, _) in enumerate(cands):
                        if rel_cboxes:
                            bx0 = float(base[0])
                            by0 = float(base[1])
                            for cbox in rel_cboxes:
                                q_box_rows.append((
                                    (bx0 + cbox[0]) * grid - eps,
                                    (by0 + cbox[1]) * grid - eps,
                                    (bx0 + cbox[2]) * grid + eps,
                                    (by0 + cbox[3]) * grid + eps,
                                ))
                                q_cand_pos.append(c_pos)
                                q_owner_ids.append(owner_id)
                        else:
                            margin = max_dev_um + 1e-6
                            bb = local_boxes[local_pos_map[owner_id]]
                            q_box_rows.append((bb[0] - margin, bb[1] - margin, bb[2] + margin, bb[3] + margin))
                            q_cand_pos.append(c_pos)
                            q_owner_ids.append(owner_id)
                    q_boxes = np.asarray(q_box_rows, dtype=np.float64)
                    q_cand_arr = np.asarray(q_cand_pos, dtype=np.int64)
                    q_owner_arr = np.asarray(q_owner_ids, dtype=np.int64)

                    qi, ti = _bbox_overlap_pairs(q_boxes, t_boxes)
                    if len(qi):
                        keep = t_owner_arr[ti] != q_owner_arr[qi]
                        qi = qi[keep]
                        ti = ti[keep]
                    if len(qi):
                        n_local = len(local_shapes)
                        hit_t = np.unique(ti)
                        hit_q = np.unique(qi)
                        t_sub_map = {int(t_val): sub_i for sub_i, t_val in enumerate(hit_t.tolist())}
                        q_allowed_t = {}
                        for q_v, t_v in zip(qi.tolist(), ti.tolist()):
                            q_allowed_t.setdefault(q_v, set()).add(t_sub_map[t_v])

                        def build_target_ring(t_idx):
                            if t_idx < n_local:
                                return _ring_boundary(local_shapes[t_idx])
                            rem = t_idx - n_local
                            for rpolys, rrings, ox, oy in ref_sources:
                                if rem < len(rpolys):
                                    base_ring = rrings[rem]
                                    if base_ring is None:
                                        base_ring = _ring_boundary(rpolys[rem])
                                        rrings[rem] = base_ring
                                    return (shapely.transform(base_ring, lambda c, _ox=ox, _oy=oy: c + (_ox, _oy))
                                            if (ox or oy) else base_ring)
                                rem -= len(rpolys)
                            return None

                        boundaries = [build_target_ring(int(idx)) for idx in hit_t]
                        t_owners_sub = t_owner_arr[hit_t]
                        tree = shapely.STRtree(boundaries)

                        # Screen 2: fast C++ rectangle intersects against neighbor LinearRings.
                        hb = q_boxes[hit_q]
                        box_geoms = shapely.box(hb[:, 0], hb[:, 1], hb[:, 2], hb[:, 3])
                        p_box = tree.query(box_geoms, predicate='intersects')
                        box_hits = {}
                        if p_box.shape[1]:
                            qo = q_owner_arr[hit_q[p_box[0]]]
                            to = t_owners_sub[p_box[1]]
                            mask = to != qo
                            if mask.any():
                                hit_q_list = hit_q.tolist()
                                for qb_sub, t_sub_idx in zip(p_box[0][mask].tolist(), p_box[1][mask].tolist()):
                                    q_box_idx = hit_q_list[qb_sub]
                                    allowed = q_allowed_t.get(q_box_idx)
                                    if allowed is not None and t_sub_idx in allowed:
                                        c_pos = int(q_cand_arr[q_box_idx])
                                        box_hits.setdefault(c_pos, set()).add(t_sub_idx)

                        if box_hits:
                            # Screen 3: fast C++ polygon intersects against B and A eliminates
                            # parallel 45-deg traces passing through comp_box without touching B/A!
                            touching = {}
                            for c_pos, t_set in box_hits.items():
                                owner_id, _, new_pts, _, is_s, _, _, _ = cands[c_pos]
                                bp = _as_valid_poly(shapes[owner_id].points, is_s)
                                ap = _as_valid_poly(new_pts, is_s)
                                if bp is None or ap is None:
                                    blocked.add(owner_id)
                                    continue
                                hit_ts = [
                                    ti_s for ti_s in t_set
                                    if bp.intersects(boundaries[ti_s]) or ap.intersects(boundaries[ti_s])
                                ]
                                if hit_ts:
                                    touching[c_pos] = hit_ts
                            # Screen 4: exact translation-invariant cached DBU rel_delta ONLY for true touches!
                            for c_pos, t_list in touching.items():
                                owner_id, base, _, _, is_s, _, raw_rel, rel_pts = cands[c_pos]
                                rel_delta = _cached_rel_delta_dbu(raw_rel, rel_pts.tobytes(), is_s)
                                if rel_delta is None:
                                    blocked.add(owner_id)
                                    continue
                                if rel_delta.is_empty:
                                    continue
                                delta = _shift_scale_delta(rel_delta, base, grid)
                                for t_sub_idx in t_list:
                                    nbr_ring = boundaries[t_sub_idx]
                                    if delta.intersects(nbr_ring) or delta.distance(nbr_ring) <= 1e-9:
                                        blocked.add(owner_id)
                                        break

                surviving = [item for item in cands if item[0] not in blocked]
                if surviving and touches_layer is not None:
                    ext_blocked = touches_layer(layer_key, surviving, shapes, grid)
                    if ext_blocked:
                        blocked.update(ext_blocked)

                for i, _, points, _, _, _, _, _ in surviving:
                    if i in blocked:
                        continue
                    p = shapes[i]
                    new = gdstk.Polygon(points, layer=p.layer, datatype=p.datatype)
                    new.properties, new.repetition = p.properties, p.repetition
                    updated[i] = new

        changes = tuple((i, polygon.points) for i, polygon in enumerate(updated) if polygon is not shapes[i])
        if changes:
            cell.remove(*shapes)
            cell.add(*updated)
        return changes

    tree = None
    updated = list(shapes)
    for i, p in enumerate(shapes):
        if stop.is_set():
            raise InterruptedError('已停止图纸精简')
        if (p.layer,p.datatype) in protected:
            continue
        original = p.points
        if len(original) <= 3:
            continue
        change = (ring_cache(original.tobytes()) if ring_cache is not None and original.nbytes <= 32768
                  else contour_change(original, grid, options))
        if change is None:
            continue
        points, delta = change
        if not delta.is_empty:
            if (not options.get('optimize_drawing') and options['angle'] == 0 and not options['edge']) or (touches and touches(delta)):
                continue
            if tree is None:
                boundaries = [_ring_boundary(shape) for shape in shapes]
                for ref in cell.references:
                    boundaries.extend(_ring_boundary(shape) for shape in ref.get_polygons())
                tree = shapely.STRtree(boundaries)
            if np.any(tree.query(delta, predicate='intersects') != i):
                continue
        new = gdstk.Polygon(points,layer=p.layer,datatype=p.datatype)
        new.properties, new.repetition = p.properties, p.repetition
        updated[i] = new
    changes = tuple((i, polygon.points) for i, polygon in enumerate(updated) if polygon is not shapes[i])
    if changes:
        cell.remove(*shapes)
        cell.add(*updated)
    return changes


def _canonical_via_shape(points, grid):
    """Canonicalize a polygon on the integer grid modulo translation, winding, and cyclic start."""
    xy = np.rint(points / grid).astype(np.int64)
    n = len(xy)
    if n < 3:
        return None
    if np.any(np.all(xy[1:] == xy[:-1], axis=1)):
        keep = np.ones(n, dtype=bool)
        keep[1:] = np.any(xy[1:] != xy[:-1], axis=1)
        xy = xy[keep]
    if len(xy) > 1 and xy[0, 0] == xy[-1, 0] and xy[0, 1] == xy[-1, 1]:
        xy = xy[:-1]
    if len(xy) < 3:
        return None
    # Normalize winding to CCW so identical CW/CCW shapes group together (slice shoelace, zero roll copies).
    x = xy[:, 0]
    y = xy[:, 1]
    area2 = int(np.dot(x[:-1], y[1:]) - np.dot(x[1:], y[:-1]) + x[-1] * y[0] - x[0] * y[-1])
    if area2 == 0:
        return None
    if area2 < 0:
        xy = xy[::-1]
        x = xy[:, 0]
        y = xy[:, 1]
    # Rotate cyclic start to lexicographically smallest (x, y) vertex.
    min_x = int(x.min())
    cand = np.flatnonzero(x == min_x)
    start = int(cand[0]) if len(cand) == 1 else int(cand[int(np.argmin(y[cand]))])
    if start:
        xy = np.concatenate((xy[start:], xy[:start]), axis=0)
    oy = int(y.min())
    rel = np.empty_like(xy)
    rel[:, 0] = xy[:, 0] - min_x
    rel[:, 1] = xy[:, 1] - oy
    return rel, (min_x, oy)


def factor_vias(layout, via_layers, grid, stop, protected=(), heartbeat=None):
    """Group completely identical-shape polygons across all via layers into shared G_VIA_* sub-cells."""
    from hashlib import sha1
    from die_shift_studio.worker_health import tick_heartbeat

    via_set = set(map(tuple, via_layers)) - set(map(tuple, protected))
    if not via_set:
        return 0

    # Assign compact integer key_ids per canonical (layer, datatype, raw_bytes) so hot loops
    # avoid hashing large vertex byte buffers 4x per polygon across 512+ packages.
    counts = []
    key_meta = []       # key_id -> (layer, datatype, raw_bytes, rel_ndarray)
    canon_to_id = {}    # (layer, datatype, canon_raw_bytes) -> key_id
    rel_cache = {}      # (layer, datatype, uncanon_rel_raw) -> (key_id, dx0, dy0) or False
    cell_entries = []
    inv_grid = 1.0 / grid

    for cell_idx, cell in enumerate(layout.cells):
        if cell_idx % 32 == 0:
            tick_heartbeat(heartbeat)
            if stop.is_set():
                raise InterruptedError('已停止过孔同形归类')
        if cell.name == 'G_TEMPLATE' or cell.name.startswith('G_VIA_'):
            continue
        # Group eligible via polygons by vertex count so np.rint/int64 runs in one C batch per shape size.
        buckets = {}
        for idx, poly in enumerate(cell.polygons):
            layer_key = (poly.layer, poly.datatype)
            if layer_key not in via_set:
                continue
            if poly.properties or poly.repetition.size:
                continue
            if idx % 512 == 0 and stop.is_set():
                raise InterruptedError('已停止过孔同形归类')
            pts = poly.points
            n_pts = len(pts)
            if n_pts < 3:
                continue
            buckets.setdefault(n_pts, []).append((poly, layer_key, pts))
        if not buckets:
            continue

        entries = []
        for n_pts, items in buckets.items():
            if len(items) >= 4:
                arr = np.rint(np.stack([it[2] for it in items], axis=0) * inv_grid).astype(np.int64)
                x0s = arr[:, 0, 0].tolist()
                y0s = arr[:, 0, 1].tolist()
                rel_arr = arr - arr[:, 0:1, :]
                mv = memoryview(np.ascontiguousarray(rel_arr)).cast('B')
                stride = n_pts * 16
                raw_list = [bytes(mv[k * stride : (k + 1) * stride]) for k in range(len(items))]
            else:
                x0s = []
                y0s = []
                raw_list = []
                for _, _, pts in items:
                    xy = np.rint(pts * inv_grid).astype(np.int64)
                    x0s.append(int(xy[0, 0]))
                    y0s.append(int(xy[0, 1]))
                    raw_list.append((xy - xy[0]).tobytes())

            for (poly, layer_key, pts), x0, y0, rel_raw in zip(items, x0s, y0s, raw_list):
                cache_k = (layer_key[0], layer_key[1], rel_raw)
                cached = rel_cache.get(cache_k)
                if cached is None:
                    canon = _canonical_via_shape(pts, grid)
                    if canon is None:
                        rel_cache[cache_k] = False
                        continue
                    rel, (mx, my) = canon
                    canon_raw = rel.tobytes()
                    canon_k = (layer_key[0], layer_key[1], canon_raw)
                    kid = canon_to_id.get(canon_k)
                    if kid is None:
                        kid = len(counts)
                        canon_to_id[canon_k] = kid
                        counts.append(0)
                        key_meta.append((layer_key[0], layer_key[1], canon_raw, rel))
                    cached = (kid, mx - x0, my - y0)
                    rel_cache[cache_k] = cached
                elif cached is False:
                    continue
                kid, dx0, dy0 = cached
                counts[kid] += 1
                entries.append((poly, kid, x0 + dx0, y0 + dy0))
        if entries:
            cell_entries.append((cell, entries))

    shared_ids = [kid for kid, cnt in enumerate(counts) if cnt >= 2]
    if not shared_ids:
        return 0

    existing_names = {cell.name for cell in layout.cells}
    via_cells = [None] * len(counts)
    for kid in sorted(shared_ids, key=lambda i: (key_meta[i][0], key_meta[i][1], key_meta[i][2])):
        if stop.is_set():
            raise InterruptedError('已停止过孔同形归类')
        layer, datatype, raw, rel = key_meta[kid]
        digest = sha1(f'{layer}/{datatype}:'.encode() + raw).hexdigest()[:10]
        base_name = f'G_VIA_{layer}_{datatype}_{digest}'
        name = base_name
        suffix = 2
        while name in existing_names:
            name = f'{base_name}_{suffix}'
            suffix += 1
        existing_names.add(name)
        via_cell = layout.new_cell(name)
        via_cell.add(gdstk.Polygon(rel.astype(np.float64) * grid, layer=layer, datatype=datatype))
        via_cells[kid] = via_cell

    for cell_idx, (cell, entries) in enumerate(cell_entries):
        if cell_idx % 32 == 0:
            tick_heartbeat(heartbeat)
        if stop.is_set():
            raise InterruptedError('已停止过孔同形归类')
        to_remove = []
        to_add = []
        for poly, kid, ox, oy in entries:
            via_cell = via_cells[kid]
            if via_cell is None:
                continue
            to_remove.append(poly)
            to_add.append(gdstk.Reference(via_cell, origin=(ox * grid, oy * grid)))
        if to_remove:
            cell.remove(*to_remove)
            cell.add(*to_add)

    return len(shared_ids)


def shared_boundary_chains(identities, stop):
    """Close the largest continuous runs of edges present in every pose."""
    def edge(a, b):
        return tuple(a+b) if a < b else tuple(b+a)

    common = None
    for key in identities:
        if stop.is_set():
            raise InterruptedError('已停止提取公共图形')
        points = np.frombuffer(key).reshape(-1, 2).tolist()
        edges = {edge(a,b) for a,b in zip(points, points[1:] + points[:1]) if a != b}
        common = edges if common is None else common & edges
        if not common:
            return []
    points = np.frombuffer(next(iter(identities))).reshape(-1, 2).tolist()
    flags = [edge(a,b) in common for a,b in zip(points,points[1:] + points[:1])]
    if all(flags):
        return [shapely.Polygon(points)]
    # Start after a break so a run spanning the closing edge is kept intact.
    start = flags.index(False) + 1
    points = points[start:] + points[:start]
    flags = flags[start:] + flags[:start]
    chains = []
    begin = 0
    for end, shared in enumerate(flags):
        if shared:
            continue
        if end - begin >= 2:
            polygon = shapely.Polygon(points[begin:end+1])
            if polygon.is_valid and not polygon.is_empty:
                chains.append(polygon)
        begin = end + 1
    return sorted(chains, key=lambda polygon: polygon.area, reverse=True)[:2]


def factor_fixed(layout, cells, layers, center, grid, stop):
    """Extract whole polygons and large outer-boundary cuts from final copper."""
    from collections import Counter
    import zlib
    from die_shift_studio.gds_merge import filled_polygon
    from die_shift_studio.oas_fixed_copper import boundary_remainder, grid_bytes, lattice_outline

    if len(cells) < 2:
        return False
    common = next((cell for cell in layout.cells if cell.name == 'G_COMMON'), None)
    refs = [ref for cell in cells for ref in cell.references if ref.cell is common]
    if common and (
            len(refs) != len(cells)
            or any(sum(ref.cell is common for ref in cell.references) != 1 for cell in cells)
            or any(ref.cell is common for cell in layout.cells if cell not in cells for ref in cell.references)
            or any(ref.rotation or ref.x_reflection or ref.magnification != 1
                   or ref.origin != refs[0].origin or ref.repetition.size for ref in refs)):
        return False
    origin = refs[0].origin if refs else center
    additions = []

    for layer, datatype in layers:
        groups = [[p for p in cell.polygons if (p.layer, p.datatype) == (layer, datatype)]
                  for cell in cells]
        if not groups[0] or any(len(group) != len(groups[0]) for group in groups):
            continue
        layer_key = f'{layer}/{datatype}'
        for items in zip(*groups):
            if stop.is_set():
                raise InterruptedError('已停止提取公共图形')
            if any(item.properties or item.repetition.size for item in items):
                continue
            points = [np.rint(item.points / grid) for item in items]
            if all(np.array_equal(points[0], other) for other in points[1:]):
                additions.append(items[0].copy().translate(-origin[0], -origin[1]))
                for cell, item in zip(cells, items):
                    cell.remove(item)
                continue
            if any(len(p) < 8 for p in points):
                continue
            try:
                # Nominal packages can outnumber actual poses by hundreds.
                # Check their shared and residual material once per distinct ring.
                identities = [points_bytes.tobytes() for points_bytes in points]
                counts = Counter(identities)
                candidates = shared_boundary_chains(counts, stop)
                if not candidates:
                    continue
                actual = {key: filled_polygon(np.frombuffer(key).reshape(-1, 2), allow_winding=True) for key in counts}
                required_area = max(geom.area for geom in actual.values()) / 4
                if candidates[0].area < required_area:
                    continue
                original_bytes = {key: len(zlib.compress(grid_bytes(layer_key, geom), 3))
                                  for key, geom in actual.items()}
                for candidate in candidates:
                    if candidate.area < required_area:
                        continue
                    try:
                        residuals = {}
                        gain = -len(zlib.compress(grid_bytes(layer_key, candidate), 3))
                        for key, geom in actual.items():
                            if stop.is_set():
                                raise InterruptedError('已停止提取公共图形')
                            rest = boundary_remainder(geom, candidate)
                            saving = original_bytes[key] - (0 if rest.is_empty else
                                                             len(zlib.compress(grid_bytes(layer_key, rest), 3)))
                            if saving <= 0:
                                break
                            gain += saving * counts[key]
                            residuals[key] = rest
                        if len(residuals) != len(actual) or gain <= 0:
                            continue
                        # The grid encoder has already validated the faces and hole bridges.
                        def polygons(shape):
                            return [gdstk.Polygon(lattice_outline(part) * grid, layer=layer, datatype=datatype)
                                    for part in shapely.get_parts(shape) if not part.is_empty]
                        additions.extend(poly.translate(-origin[0], -origin[1]) for poly in polygons(candidate))
                        encoded_residuals = {key: polygons(rest) for key, rest in residuals.items()}
                        for cell, item, key in zip(cells, items, identities):
                            cell.remove(item)
                            cell.add(*(poly.copy() for poly in encoded_residuals[key]))
                        break
                    except (ValueError, shapely.GEOSException):
                        continue
            except (ValueError, shapely.GEOSException):
                continue
    if not additions:
        return False
    if common is None:
        common = layout.new_cell('G_COMMON')
        for cell in cells:
            cell.add(gdstk.Reference(common, origin=center))
    common.add(*additions)
    return True

def restore_warp_copper(layout, packages, layers, grid, stop, heartbeat=None):
    """Restore WarpStudio's inserted RDL cuts before trying local sharing."""
    from die_shift_studio.gds_merge import filled_polygon
    from die_shift_studio.oas_fixed_copper import grid_bytes, lattice_outline
    from die_shift_studio.worker_health import tick_heartbeat

    common = next((cell for cell in layout.cells if cell.name == 'G_COMMON'), None)
    if common is None:
        return layers
    if any(ref.cell is common for cell in layout.cells if cell not in packages for ref in cell.references):
        return ()
    links = [(cell, ref) for cell in packages for ref in cell.references if ref.cell is common]
    if any(ref.rotation or ref.x_reflection or ref.magnification != 1 or ref.repetition.size for _, ref in links):
        return ()
    eligible = []
    for layer, datatype in layers:
        key = f'{layer}/{datatype}'
        fixed = [p for p in common.polygons if (p.layer, p.datatype) == (layer,datatype)]
        if not fixed:
            eligible.append((layer,datatype))
            continue
        restored = True
        restore_cache = {}
        for idx, (cell, ref) in enumerate(links):
            if idx % 16 == 0:
                tick_heartbeat(heartbeat)
            if stop.is_set():
                raise InterruptedError('已停止恢复固定 RDL')
            private = [p for p in cell.polygons if (p.layer, p.datatype) == (layer,datatype)]
            cache_key = (float(ref.origin[0]), float(ref.origin[1]), tuple(p.points.tobytes() for p in private))
            cached_out = restore_cache.get(cache_key)
            if cached_out is not None:
                ok_flag, polys_out = cached_out
                if ok_flag:
                    cell.remove(*private)
                    cell.add(*(p.copy() for p in polys_out))
                else:
                    cell.add(*(p.copy() for p in polys_out))
                    restored = False
                continue
            copied = [p.copy().translate(*ref.origin) for p in fixed]
            try:
                shape = shapely.union_all([filled_polygon(np.rint(p.points/grid), allow_winding=True)
                                           for p in (*private, *copied)])
                grid_bytes(key, shape)
                merged = [gdstk.Polygon(lattice_outline(p)*grid,layer=layer,datatype=datatype)
                          for p in shapely.get_parts(shape)]
            except (ValueError, shapely.GEOSException):
                cell.add(*copied)
                restored = False
                if len(restore_cache) < 512:
                    restore_cache[cache_key] = (False, copied)
            else:
                cell.remove(*private)
                cell.add(*merged)
                if len(restore_cache) < 512:
                    restore_cache[cache_key] = (True, merged)
        common.remove(*fixed)
        if restored:
            eligible.append((layer,datatype))
    return eligible


def rewrite(source, target, options, warp, layers, bounds, keep_cells, receipt, stop, via_layers=(),
            *, return_layout=False, write_level=None, write_trapezoids=None,
            ws_rdl_layers=(), ws_ceiling=(None, None), ws_gate_limits=(0.0, 0.0),
            ws_return_per_package=False, heartbeat=None, ring_workers=1, ring_pool=None,
            on_progress=None):
    import os
    from pathlib import Path
    import time
    from die_shift_studio.worker_health import (
        clear_pyinstaller_reset_env, init_spawn_worker, register_pool, stop_pool, tick_heartbeat, unregister_pool,
    )
    layout = gdstk.read_oas(source)
    tick_heartbeat(heartbeat)
    shared_pool = ring_pool
    owns_shared_pool = False
    packages = [c for c in layout.cells if c.name.startswith('Package_')]
    need_pool = bool(ws_rdl_layers or options.get('optimize_drawing'))
    if shared_pool is None and need_pool and ring_workers >= 2 and len(packages) >= 8:
        from concurrent.futures import ProcessPoolExecutor
        import multiprocessing
        try:
            clear_pyinstaller_reset_env()
            shared_pool = register_pool(ProcessPoolExecutor(
                max_workers=int(ring_workers),
                mp_context=multiprocessing.get_context('spawn'),
                initializer=init_spawn_worker,
            ))
            owns_shared_pool = True
        except Exception:
            shared_pool = None
    completed_ok = False
    try:
        res = _rewrite_body(
            layout, packages, target, options, warp, layers, bounds, keep_cells, receipt, stop,
            via_layers=via_layers, return_layout=return_layout, write_level=write_level,
            write_trapezoids=write_trapezoids, ws_rdl_layers=ws_rdl_layers, ws_ceiling=ws_ceiling,
            ws_gate_limits=ws_gate_limits, ws_return_per_package=ws_return_per_package,
            heartbeat=heartbeat, ring_workers=ring_workers, ring_pool=shared_pool,
            on_progress=on_progress,
        )
        completed_ok = True
        return res
    finally:
        if owns_shared_pool and shared_pool is not None:
            if completed_ok and not stop.is_set():
                unregister_pool(shared_pool)
                shared_pool.shutdown(wait=True, cancel_futures=False)
            else:
                stop_pool(shared_pool)


def _rewrite_body(layout, packages, target, options, warp, layers, bounds, keep_cells, receipt, stop,
                  *, via_layers=(), return_layout=False, write_level=None, write_trapezoids=None,
                  ws_rdl_layers=(), ws_ceiling=(None, None), ws_gate_limits=(0.0, 0.0),
                  ws_return_per_package=False, heartbeat=None, ring_workers=1, ring_pool=None,
                  on_progress=None):
    import os
    from pathlib import Path
    from die_shift_studio.worker_health import (
        PoolWatch, SafeTemporaryDirectory, clear_pyinstaller_reset_env, init_spawn_worker,
        register_pool, stop_pool, tick_heartbeat, unregister_pool,
    )
    ws_result = (None, None, {}) if ws_return_per_package else (None, None)
    if ws_rdl_layers:
        if on_progress is not None:
            on_progress('线宽线距检测')
        from die_shift_studio.drc_ws import measure_layout_packages_ws
        ws_result = measure_layout_packages_ws(
            layout, ws_rdl_layers, stop=stop,
            w_ceiling_um=ws_ceiling[0] if ws_ceiling else None,
            s_ceiling_um=ws_ceiling[1] if ws_ceiling else None,
            pool=ring_pool, workers=max(1, int(ring_workers)), heartbeat=heartbeat,
            on_progress=on_progress,
            return_per_package=ws_return_per_package,
            gate_limits=ws_gate_limits,
        )
        if stop.is_set():
            raise InterruptedError('已停止图纸整理')
        tick_heartbeat(heartbeat)
    grid = layout.precision/layout.unit
    share_fixed = options.get('share_fixed_rdl', True)
    if not share_fixed and packages and layers:
        restore_warp_copper(layout, packages, layers, grid, stop, heartbeat=heartbeat)
        fixed = set(map(tuple, layers))
        if any((p.layer, p.datatype) in fixed for cell in layout.cells
               if cell.name == 'G_COMMON' for p in cell.polygons):
            raise ValueError('后端公共 Cell 的放置方式无法展开固定 RDL；已保留原结果')
    protected = {(item['layer'],item['datatype']) for key in ('error_layer','error2_layer','failure_layer')
                 if (item := receipt.get(key))}
    protected.update(map(tuple, receipt.get('preserve_layers', ())))
    opt_drawing = bool(options.get('optimize_drawing'))
    do_simplify = bool(opt_drawing or options.get('angle', 0) > 0 or options.get('edge', False))
    from functools import lru_cache

    @lru_cache(maxsize=8192)
    def simplify_ring(points):
        return contour_change(np.frombuffer(points).reshape(-1, 2), grid, options)

    opt_cfg = _optimize_config(options) if opt_drawing else None
    opt_tol_dbu = opt_cfg.tolerance_um / grid if opt_cfg is not None else 0.0
    precomputed_rel = {}

    if do_simplify and opt_drawing and (ring_pool is not None or ring_workers >= 2) and len(packages) >= 8:
        # Multi-core intra-segment ring optimization eliminates tail stragglers when few
        # large 512-package segments remain on a multi-core machine.
        inv_grid = 1.0 / grid
        unique_rels = set()
        for cell in packages:
            if stop.is_set():
                raise InterruptedError('已停止图纸精简')
            for p in cell.polygons:
                if (p.layer, p.datatype) in protected or len(p.points) <= 4:
                    continue
                xy = np.rint(p.points * inv_grid).astype(np.int64)
                unique_rels.add((xy - xy[0]).tobytes())
        for cell in layout.cells:
            if cell.name == 'G_TEMPLATE' or not cell.name.startswith('G_'):
                continue
            for p in cell.polygons:
                if (p.layer, p.datatype) in protected or len(p.points) <= 4:
                    continue
                xy = np.rint(p.points * inv_grid).astype(np.int64)
                unique_rels.add((xy - xy[0]).tobytes())
        if len(unique_rels) >= 64:
            from concurrent.futures import ProcessPoolExecutor, wait as cf_wait, FIRST_COMPLETED
            from concurrent.futures.process import BrokenProcessPool
            import multiprocessing
            raw_items = list(unique_rels)
            workers = (min(int(ring_workers), max(1, len(raw_items) // 64))
                       if ring_pool is None else max(2, int(ring_workers)))
            if workers >= 2:
                chunk_size = max(16, (len(raw_items) + workers * 4 - 1) // (workers * 4))
                chunks = [raw_items[i : i + chunk_size] for i in range(0, len(raw_items), chunk_size)]
                owns_pool = ring_pool is None
                try:
                    if owns_pool:
                        clear_pyinstaller_reset_env()
                        ctx = multiprocessing.get_context('spawn')
                        active_pool = register_pool(ProcessPoolExecutor(
                            max_workers=workers,
                            mp_context=ctx,
                            initializer=init_spawn_worker,
                        ))
                    else:
                        active_pool = ring_pool
                    ring_completed_ok = False
                    ring_stopped = False
                    try:
                        pending_futs = {
                            active_pool.submit(
                                _optimize_ring_chunk,
                                grid, opt_tol_dbu, opt_cfg.corner_angle_deg,
                                opt_cfg.enable_arc_uniform, opt_cfg.enable_curve_uniform, chunk,
                            )
                            for chunk in chunks
                        }
                        rwatch = PoolWatch(label='段内并发整理进程')
                        report_ring = on_progress if on_progress is not None else (lambda _: None)
                        total_rings = len(raw_items)
                        while pending_futs:
                            if stop.is_set():
                                for fut in pending_futs:
                                    fut.cancel()
                                if owns_pool:
                                    ring_stopped = True
                                    stop_pool(active_pool)
                                raise InterruptedError('已停止图纸精简')
                            done_futs, pending_futs = cf_wait(pending_futs, timeout=.2, return_when=FIRST_COMPLETED)
                            if done_futs:
                                rwatch.reset()
                            else:
                                rwatch.check(active_pool, report_ring)
                            for fut in done_futs:
                                for raw_k, res_v in fut.result():
                                    precomputed_rel[raw_k] = res_v
                                tick_heartbeat(heartbeat)
                                if on_progress is not None:
                                    on_progress(f'轮廓优化 {len(precomputed_rel)}/{total_rings}')
                        ring_completed_ok = True
                    finally:
                        if owns_pool:
                            if ring_completed_ok and not stop.is_set():
                                unregister_pool(active_pool)
                                active_pool.shutdown(wait=True, cancel_futures=False)
                            elif not ring_stopped:
                                stop_pool(active_pool)
                except (InterruptedError, TimeoutError):
                    raise
                except BrokenProcessPool:
                    if not owns_pool:
                        raise
                    precomputed_rel.clear()
                except Exception:
                    precomputed_rel.clear()

    def optimize_rel_ring(raw_rel):
        if precomputed_rel:
            sentinel = _MISSING
            hit = precomputed_rel.get(raw_rel, sentinel)
            if hit is not sentinel:
                return hit
        return _cached_optimize_rel_ring(
            grid,
            opt_tol_dbu,
            opt_cfg.corner_angle_deg,
            opt_cfg.enable_arc_uniform,
            opt_cfg.enable_curve_uniform,
            raw_rel,
        )

    from collections import OrderedDict
    from hashlib import sha256

    package_cache = OrderedDict()
    package_signatures = {}
    ref_boundary_cache = {}
    if do_simplify:
        pack_hdr = struct.Struct('<III').pack
        total_pkgs = len(packages)
        for pkg_idx, cell in enumerate(packages):
            if stop.is_set():
                raise InterruptedError('已停止图纸精简')
            if pkg_idx % 16 == 0:
                tick_heartbeat(heartbeat)
                if on_progress is not None and total_pkgs >= 16 and pkg_idx % 64 == 0:
                    on_progress(f'封装边界整理 {pkg_idx}/{total_pkgs}')
            shapes = cell.polygons
            refs = cell.references
            if any(item.repetition.size for item in (*shapes, *refs)):
                simplify(cell, grid, options, protected, stop,
                         ring_cache=simplify_ring, rel_cache=optimize_rel_ring if opt_drawing else None,
                         ref_boundary_cache=ref_boundary_cache)
                continue
            signature = sha256()
            for polygon in shapes:
                points = polygon.points
                signature.update(pack_hdr(polygon.layer, polygon.datatype, len(points)))
                signature.update(points.tobytes())
            signature.update(repr([(r.cell_name,r.origin,r.rotation,r.magnification,r.x_reflection)
                                   for r in refs]).encode())
            key = signature.digest()
            package_signatures[cell] = key
            if key not in package_cache:
                package_cache[key] = simplify(cell, grid, options, protected, stop,
                                              ring_cache=simplify_ring,
                                              rel_cache=optimize_rel_ring if opt_drawing else None,
                                              ref_boundary_cache=ref_boundary_cache)
                if len(package_cache) > 64:
                    package_cache.popitem(last=False)
                continue
            package_cache.move_to_end(key)
            changes = package_cache[key]
            if changes:
                for index, points in changes:
                    old = shapes[index]
                    new = gdstk.Polygon(points, layer=old.layer, datatype=old.datatype)
                    new.properties = old.properties
                    shapes[index] = new
                cell.remove(*cell.polygons)
                cell.add(*shapes)
        # A shared edge must be safe in every placement. Transform each
        # changed area into package coordinates and protect adjoining geometry.
        # Deduplicate identical package+placement contexts (e.g., nominal copies)
        # so neighbor rings/STRtree are built and queried once per distinct neighborhood.
        from shapely import affinity
        placements = {}
        seen_contexts = {}
        for package in packages:
            pkg_sig = package_signatures.get(package)
            for ref in package.references:
                if pkg_sig is not None and not ref.repetition.size:
                    ctx_key = (ref.cell_name, pkg_sig, tuple(ref.origin), ref.rotation, ref.magnification, ref.x_reflection)
                    bucket = seen_contexts.setdefault(ref.cell_name, set())
                    if ctx_key in bucket:
                        continue
                    bucket.add(ctx_key)
                placements.setdefault(ref.cell_name, []).append((package, ref))
        for cell in layout.cells:
            if cell.name == 'G_TEMPLATE' or not cell.name.startswith('G_'):
                continue
            tick_heartbeat(heartbeat)
            contexts = placements.get(cell.name, ())
            if opt_drawing and contexts:
                layer_trees = {}

                def touches_layer(layer_key, cands, cell_shapes, _grid):
                    # Build one combined same-layer STRtree in cell-local coords for all unrotated
                    # placements, plus per-context STRtree for rotated placements (e.g. G_DIE_*).
                    entry = layer_trees.get(layer_key)
                    if entry is None:
                        local_rings = []
                        seen_local = set()
                        rot_trees = []
                        for package, ref in contexts:
                            if stop.is_set():
                                raise InterruptedError('已停止公共边界精简')
                            nbrs = [p for p in package.polygons if (p.layer, p.datatype) == layer_key]
                            for neighbor in package.references:
                                if neighbor is not ref:
                                    nbrs.extend(p for p in neighbor.get_polygons()
                                                if (p.layer, p.datatype) == layer_key)
                            if not nbrs:
                                continue
                            if not ref.rotation and ref.magnification == 1 and not ref.x_reflection:
                                ox, oy = float(ref.origin[0]), float(ref.origin[1])
                                shift = np.array((ox, oy), dtype=np.float64) if (ox or oy) else None
                                for p in nbrs:
                                    pts = p.points
                                    pts_local = (pts - shift) if shift is not None else pts
                                    key_b = pts_local.tobytes()
                                    if key_b in seen_local:
                                        continue
                                    seen_local.add(key_b)
                                    local_rings.append(
                                        shapely.LinearRing(pts_local) if len(pts_local) >= 3
                                        else shapely.Polygon(pts_local).boundary
                                    )
                            else:
                                rot_trees.append((ref, shapely.STRtree([_ring_boundary(p) for p in nbrs])))
                        local_tree = shapely.STRtree(local_rings) if local_rings else None
                        entry = (local_tree, local_rings, rot_trees)
                        layer_trees[layer_key] = entry
                    local_tree, local_rings, rot_trees = entry
                    blocked = set()
                    eps_loc = 1e-6 + 0.5 * _grid
                    if local_tree is not None and cands:
                        box_rows = []
                        box_cidx = []
                        for c_idx, (i, base, _, max_dev_um, _, rel_cboxes, _, _) in enumerate(cands):
                            if rel_cboxes:
                                bx0, by0 = float(base[0]), float(base[1])
                                for cbox in rel_cboxes:
                                    box_rows.append((
                                        (bx0 + cbox[0]) * _grid - eps_loc,
                                        (by0 + cbox[1]) * _grid - eps_loc,
                                        (bx0 + cbox[2]) * _grid + eps_loc,
                                        (by0 + cbox[3]) * _grid + eps_loc,
                                    ))
                                    box_cidx.append(c_idx)
                            else:
                                bb = cell_shapes[i].bounding_box()
                                margin = max_dev_um + 1e-6
                                if bb is not None:
                                    box_rows.append((bb[0][0] - margin, bb[0][1] - margin, bb[1][0] + margin, bb[1][1] + margin))
                                    box_cidx.append(c_idx)
                        near = {}
                        if box_rows:
                            arr_b = np.asarray(box_rows, dtype=np.float64)
                            q_geoms = shapely.box(arr_b[:, 0], arr_b[:, 1], arr_b[:, 2], arr_b[:, 3])
                            pairs = local_tree.query(q_geoms, predicate='intersects')
                            if pairs.shape[1]:
                                for q_b, t_idx in zip(pairs[0].tolist(), pairs[1].tolist()):
                                    near.setdefault(box_cidx[q_b], set()).add(t_idx)
                        for c_idx, t_set in near.items():
                            owner_id, base, new_pts, _, is_s, _, raw_rel, rel_pts = cands[c_idx]
                            bp = _as_valid_poly(cell_shapes[owner_id].points, is_s)
                            ap = _as_valid_poly(new_pts, is_s)
                            if bp is None or ap is None:
                                blocked.add(owner_id)
                                continue
                            hit_ts = [
                                t_idx for t_idx in t_set
                                if bp.intersects(local_rings[t_idx]) or ap.intersects(local_rings[t_idx])
                            ]
                            if not hit_ts:
                                continue
                            rel_delta = _cached_rel_delta_dbu(raw_rel, rel_pts.tobytes(), is_s)
                            if rel_delta is None:
                                blocked.add(owner_id)
                                continue
                            if rel_delta.is_empty:
                                continue
                            delta = _shift_scale_delta(rel_delta, base, _grid)
                            for t_idx in hit_ts:
                                nbr_ring = local_rings[t_idx]
                                if delta.intersects(nbr_ring) or delta.distance(nbr_ring) <= 1e-9:
                                    blocked.add(owner_id)
                                    break
                    for ref, rtree in rot_trees:
                        if stop.is_set():
                            raise InterruptedError('已停止公共边界精简')
                        for owner_id, base, new_pts, _, is_s, rel_cboxes, raw_rel, rel_pts in cands:
                            if owner_id in blocked:
                                continue
                            if rel_cboxes:
                                bx0, by0 = float(base[0]), float(base[1])
                                c_boxes = [
                                    shapely.box(
                                        (bx0 + cb[0]) * _grid - eps_loc,
                                        (by0 + cb[1]) * _grid - eps_loc,
                                        (bx0 + cb[2]) * _grid + eps_loc,
                                        (by0 + cb[3]) * _grid + eps_loc,
                                    )
                                    for cb in rel_cboxes
                                ]
                                posed_boxes = [
                                    affinity.translate(
                                        affinity.rotate(b, ref.rotation, origin=(0, 0), use_radians=True) if ref.rotation else b,
                                        *ref.origin,
                                    )
                                    for b in c_boxes
                                ]
                                if not any(len(rtree.query(pb, predicate='intersects')) for pb in posed_boxes):
                                    continue
                            bp = _as_valid_poly(cell_shapes[owner_id].points, is_s)
                            ap = _as_valid_poly(new_pts, is_s)
                            if bp is None or ap is None:
                                blocked.add(owner_id)
                                continue
                            pb = affinity.translate(
                                affinity.rotate(bp, ref.rotation, origin=(0, 0), use_radians=True) if ref.rotation else bp,
                                *ref.origin,
                            )
                            pa = affinity.translate(
                                affinity.rotate(ap, ref.rotation, origin=(0, 0), use_radians=True) if ref.rotation else ap,
                                *ref.origin,
                            )
                            if not len(rtree.query(pb, predicate='intersects')) and not len(rtree.query(pa, predicate='intersects')):
                                continue
                            rel_delta = _cached_rel_delta_dbu(raw_rel, rel_pts.tobytes(), is_s)
                            if rel_delta is None:
                                blocked.add(owner_id)
                                continue
                            if rel_delta.is_empty:
                                continue
                            delta = _shift_scale_delta(rel_delta, base, _grid)
                            posed = affinity.rotate(delta, ref.rotation, origin=(0, 0), use_radians=True) if ref.rotation else delta
                            posed = affinity.translate(posed, *ref.origin)
                            if len(rtree.query(posed, predicate='intersects')):
                                blocked.add(owner_id)
                            else:
                                # Guard against sub-picometer float drift after affinity.rotate on touching seams.
                                b_p = posed.bounds
                                env_hit = rtree.query(shapely.box(b_p[0] - 1e-9, b_p[1] - 1e-9, b_p[2] + 1e-9, b_p[3] + 1e-9))
                                if any(posed.distance(rtree.geometries[int(gi)]) <= 1e-9 for gi in env_hit):
                                    blocked.add(owner_id)
                    return blocked

                simplify(cell, grid, options, protected, stop, rel_cache=optimize_rel_ring,
                         touches_layer=touches_layer, ref_boundary_cache=ref_boundary_cache)
                continue

            indices = {}
            def touches(delta):
                for package,ref in contexts:
                    if stop.is_set():
                        raise InterruptedError('已停止公共边界精简')
                    if ref not in indices:
                        shapes = list(package.polygons)
                        for neighbor in package.references:
                            if neighbor is not ref:
                                shapes.extend(neighbor.get_polygons())
                        indices[ref] = shapely.STRtree([_ring_boundary(p) for p in shapes])
                    posed = affinity.rotate(delta,ref.rotation,origin=(0,0),use_radians=True) if ref.rotation else delta
                    posed = affinity.translate(posed,*ref.origin)
                    if len(indices[ref].query(posed,predicate='intersects')):
                        return True
                return False
            simplify(cell,grid,options if contexts else settings(0,False,0),protected,stop,touches,
                     ring_cache=simplify_ring if contexts else None)

    if via_layers:
        if on_progress is not None:
            on_progress('过孔同形归类')
        tick_heartbeat(heartbeat)
        factor_vias(layout, via_layers, grid, stop, protected=protected, heartbeat=heartbeat)
        tick_heartbeat(heartbeat)
    def flatten(trial):
        top = trial['TopCell']
        packages = [c for c in trial.cells if c.name.startswith('Package_')]
        targets = set(packages)
        to_remove = []
        add_polys = []
        add_labels = []
        add_refs = []
        for ref in list(top.references):
            if ref.cell not in targets:
                continue
            child = ref.cell
            ox, oy = float(ref.origin[0]), float(ref.origin[1])
            for p in child.polygons:
                add_polys.append(p.copy().translate(ox, oy))
            for label in child.labels:
                clone = label.copy()
                clone.origin = (float(label.origin[0]) + ox, float(label.origin[1]) + oy)
                add_labels.append(clone)
            for link in child.references:
                clone = link.copy()
                clone.origin = (float(link.origin[0]) + ox, float(link.origin[1]) + oy)
                add_refs.append(clone)
            to_remove.append(ref)
        if to_remove:
            top.remove(*to_remove)
        if add_polys:
            top.add(*add_polys)
        if add_labels:
            top.add(*add_labels)
        if add_refs:
            top.add(*add_refs)
        if packages:
            trial.remove(*packages)

    import uuid
    from .storage import atomic_replace

    def write(trial, path):
        lvl = write_level if write_level is not None else (options['level'] if options['compact'] else 3)
        traps = write_trapezoids if write_trapezoids is not None else False
        trial.write_oas(path, compression_level=lvl,
                        detect_rectangles=True, detect_trapezoids=traps, validation=None)

    def _write_atomic(trial, dst):
        dst_path = Path(dst)
        tmp_target = dst_path.with_name(f'.{dst_path.name}.{uuid.uuid4().hex[:8]}.writing.oas')
        try:
            write(trial, tmp_target)
            atomic_replace(tmp_target, dst_path, stop)
        finally:
            try:
                tmp_target.unlink(missing_ok=True)
            except OSError:
                pass

    if share_fixed and warp and packages and layers and bounds:
        tick_heartbeat(heartbeat)
        center = np.rint((np.asarray(bounds[:2])+bounds[2:])/(2*grid))*grid
        layers = restore_warp_copper(layout, packages, layers, grid, stop, heartbeat=heartbeat)
        # Compare both exports with the user's encoding and hierarchy. Keep
        # the trial only when moving copper actually reduces the file.
        with SafeTemporaryDirectory(prefix='.fixed-rdl-',dir=Path(target).parent) as folder:
            baseline = Path(folder)/'baseline.oas'
            trial = Path(folder)/'common.oas'
            write(layout, baseline)
            changed = factor_fixed(layout, packages, layers, center, grid, stop)
            if changed:
                if not keep_cells:
                    flatten(layout)
                write(layout, trial)
            if changed and keep_cells and trial.stat().st_size < baseline.stat().st_size:
                atomic_replace(trial, target, stop)
            elif changed and not keep_cells:
                original = gdstk.read_oas(baseline)
                flatten(original)
                write(original,baseline)
                atomic_replace(trial if trial.stat().st_size < baseline.stat().st_size else baseline, target, stop)
            elif keep_cells:
                atomic_replace(baseline, target, stop)
            else:
                flatten(layout)
                _write_atomic(layout, target)
    else:
        if not keep_cells:
            flatten(layout)
        if on_progress is not None:
            on_progress('写出整理后 OAS')
        _write_atomic(layout, target)
    if stop.is_set():
        raise InterruptedError('已停止图纸整理')
    tick_heartbeat(heartbeat)
    precomputed_rel.clear()
    simplify_ring.cache_clear()
    package_cache.clear()
    ref_boundary_cache.clear()
    if return_layout:
        return layout
    del layout, packages
    gc.collect()
    return ws_result


_MISSING = object()
_rewrite_heartbeat = None


def optimize_single_cell(cell, grid, result_options, *, protected=(), stop=None):
    """Run collinear vertex cleanup + boundary optimization with same-layer anti-touch protection on one Cell.

    Designed for shared cells such as ``G_ORIGINAL`` so they benefit from the exact same tolerance,
    Minimax arc/curve optimization, and same-layer spacing safeguards as reconstructed package cells.
    """
    import threading

    if not cell or not getattr(cell, 'polygons', None) or not isinstance(result_options, dict):
        return ()
    if not result_options.get('optimize_drawing'):
        return ()
    if not grid or grid <= 0:
        return ()
    options = settings(**result_options)
    if not options.get('optimize_drawing'):
        return ()
    opt_tol_dbu = max(0.0, float(options.get('tolerance_um', 0.05)) / float(grid))
    corner_deg = float(options.get('corner_angle_deg', 20.0))
    enable_arc = bool(options.get('enable_arc_uniform', True))
    enable_curve = bool(options.get('enable_curve_uniform', True))
    stop_ev = stop if stop is not None else threading.Event()

    def _rel_opt(raw_rel):
        return _cached_optimize_rel_ring(
            float(grid), opt_tol_dbu, corner_deg, enable_arc, enable_curve, raw_rel,
        )

    return simplify(cell, float(grid), options, set(protected or ()), stop_ev, rel_cache=_rel_opt)


def initialize_rewrite(stop, heartbeat=None):
    global _rewrite_stop, _rewrite_heartbeat
    from die_shift_studio.worker_health import pin_worker_blas_threads
    pin_worker_blas_threads()
    _rewrite_stop = stop
    _rewrite_heartbeat = heartbeat


def rewrite_shard(source, target, options, warp, layers, bounds, keep_cells, receipt, via_layers=(),
                  write_level=None, write_trapezoids=None, ws_rdl_layers=(), ws_ceiling=(None, None),
                  ws_gate_limits=(0.0, 0.0), ws_return_per_package=False):
    return rewrite(source, target, options, warp, layers, bounds, keep_cells, receipt, _rewrite_stop,
                   via_layers=via_layers, write_level=write_level, write_trapezoids=write_trapezoids,
                   ws_rdl_layers=ws_rdl_layers, ws_ceiling=ws_ceiling,
                   ws_gate_limits=ws_gate_limits, ws_return_per_package=ws_return_per_package,
                   heartbeat=_rewrite_heartbeat)
