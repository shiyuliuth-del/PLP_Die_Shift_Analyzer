"""Optimize emitted polygons on the writer's integer grid."""
import gc
from functools import lru_cache
import math
import struct

import gdstk
import numpy as np
import shapely


@lru_cache(maxsize=32768)
def _cached_optimize_rel_ring(grid, opt_tol_dbu, corner_angle_deg, enable_arc_uniform, enable_curve_uniform, raw_rel):
    """Persistent process-local cache across segments for translation-invariant ring optimization."""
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
    before = shapely.Polygon(rel.astype(np.float64) * grid)
    after = shapely.Polygon(res.pts.astype(np.float64) * grid)
    if before.is_valid and after.is_valid:
        try:
            rel_delta = before.symmetric_difference(after)
        except shapely.GEOSException:
            return None
    elif not before.is_valid:
        # Support valid GDSII keyhole (hole-bridge) polygons when topology and Hausdorff bound hold.
        try:
            fb = before.buffer(0)
            fa = after.buffer(0)
            if not (fb.is_valid and fa.is_valid and not fb.is_empty and not fa.is_empty
                    and fb.geom_type == fa.geom_type == 'Polygon'
                    and len(fb.interiors) == len(fa.interiors)
                    and shapely.hausdorff_distance(fb, fa) <= (opt_tol_dbu + 1.5) * grid):
                return None
            rel_delta = fb.symmetric_difference(fa)
        except shapely.GEOSException:
            return None
    else:
        return None
    if rel_delta.is_empty:
        return res.pts, None, np.empty(0, dtype=object), np.empty((0, 4), dtype=np.float64)
    parts_list = [part for part in shapely.get_parts(rel_delta) if not part.is_empty]
    if not parts_list:
        return res.pts, None, np.empty(0, dtype=object), np.empty((0, 4), dtype=np.float64)
    parts = np.array(parts_list, dtype=object)
    part_boxes = np.array([part.bounds for part in parts_list], dtype=np.float64)
    return res.pts, rel_delta, parts, part_boxes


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
            cached = rel_cache(rel.tobytes())
            if cached is None:
                continue
            rel_pts, rel_delta, sliver_parts, part_boxes = cached
            points = (rel_pts + base).astype(np.float64) * grid
            if points.shape == original.shape and np.allclose(points, original, rtol=0, atol=grid * 1e-5):
                continue
            if rel_delta is None or rel_delta.is_empty or len(sliver_parts) == 0:
                accepted_direct.append((i, points))
            else:
                by_layer.setdefault(layer_key, []).append((i, base, points, rel_delta, sliver_parts, part_boxes))

        for i, points in accepted_direct:
            p = shapes[i]
            new = gdstk.Polygon(points, layer=p.layer, datatype=p.datatype)
            new.properties, new.repetition = p.properties, p.repetition
            updated[i] = new

        if by_layer:
            # Index local shapes by layer once; store lightweight bounding boxes and defer
            # LinearRing + shapely.transform creation strictly to bbox-overlapping pairs!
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
                    if local_shapes:
                        t_chunks.append(_poly_bboxes(local_shapes))
                        t_owners.extend(local_idxs)
                    ref_sources = []
                    for rchunk, rspec in zip(ref_box_chunks, ref_polys_by_layer.get(layer_key, ())):
                        t_chunks.append(rchunk)
                        t_owners.extend([-1] * len(rchunk))
                        ref_sources.append(rspec)
                    t_boxes = np.concatenate(t_chunks, axis=0) if len(t_chunks) > 1 else t_chunks[0]
                    t_owner_arr = np.array(t_owners, dtype=np.int64)

                    # Shift candidate sliver part bboxes purely in NumPy (zero GEOS calls!)
                    q_box_chunks = []
                    q_cand_pos = []
                    q_part_pos = []
                    for c_pos, (i, base, _, _, _, part_boxes) in enumerate(cands):
                        bx, by = float(base[0]) * grid, float(base[1]) * grid
                        if bx or by:
                            sb = part_boxes + np.array([bx, by, bx, by], dtype=np.float64)
                        else:
                            sb = part_boxes
                        q_box_chunks.append(sb)
                        n_p = len(sb)
                        q_cand_pos.extend([c_pos] * n_p)
                        q_part_pos.extend(range(n_p))
                    q_boxes = np.concatenate(q_box_chunks, axis=0) if len(q_box_chunks) > 1 else q_box_chunks[0]
                    q_cand_arr = np.array(q_cand_pos, dtype=np.int64)
                    q_part_arr = np.array(q_part_pos, dtype=np.int64)
                    cand_ids = np.array([item[0] for item in cands], dtype=np.int64)

                    qi, ti = _bbox_overlap_pairs(q_boxes, t_boxes)
                    if len(qi):
                        q_owners = cand_ids[q_cand_arr[qi]]
                        t_hit_owners = t_owner_arr[ti]
                        keep = t_hit_owners != q_owners
                        qi = qi[keep]
                        ti = ti[keep]
                    if len(qi):
                        # Only construct LinearRings and shifted slivers for bbox-overlapping subsets,
                        # then execute ONE vectorized C++ GEOS PreparedGeometry STRtree.query!
                        n_local = len(local_shapes)
                        hit_t = np.unique(ti)
                        hit_q = np.unique(qi)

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

                        hit_slivers_chunks = []
                        q_owners_sub = []
                        # Group hit_q by candidate index so shapely.transform runs once per candidate
                        # (vectorized over all its hit sliver parts) instead of once per sliver!
                        by_cand = {}
                        for q_idx_val in hit_q.tolist():
                            c_pos = int(q_cand_arr[q_idx_val])
                            by_cand.setdefault(c_pos, []).append(int(q_part_arr[q_idx_val]))
                        for c_pos, p_positions in by_cand.items():
                            owner_id, base, _, _, sliver_parts, _ = cands[c_pos]
                            sub_parts = sliver_parts if len(p_positions) == len(sliver_parts) else sliver_parts[p_positions]
                            bx, by = float(base[0]) * grid, float(base[1]) * grid
                            if bx or by:
                                shifted = shapely.transform(sub_parts, lambda c, _bx=bx, _by=by: c + (_bx, _by))
                            else:
                                shifted = sub_parts
                            hit_slivers_chunks.append(shifted)
                            q_owners_sub.extend([owner_id] * len(shifted))
                        flat_slivers = (np.concatenate(hit_slivers_chunks)
                                        if len(hit_slivers_chunks) > 1 else hit_slivers_chunks[0])
                        q_owner_arr_sub = np.array(q_owners_sub, dtype=np.int64)
                        pairs = tree.query(flat_slivers, predicate='intersects')
                        if pairs.shape[1]:
                            qo = q_owner_arr_sub[pairs[0]]
                            to = t_owners_sub[pairs[1]]
                            bad = qo[to != qo]
                            if len(bad):
                                blocked.update(bad.tolist())

                surviving = [item for item in cands if item[0] not in blocked]
                if surviving and touches_layer is not None:
                    ext_blocked = touches_layer(layer_key, surviving, grid)
                    if ext_blocked:
                        blocked.update(ext_blocked)

                for i, _, points, _, _, _ in surviving:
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


def factor_vias(layout, via_layers, grid, stop, protected=()):
    """Group completely identical-shape polygons across all via layers into shared G_VIA_* sub-cells."""
    from collections import Counter
    from hashlib import sha1

    via_set = set(map(tuple, via_layers)) - set(map(tuple, protected))
    if not via_set:
        return 0

    counts = Counter()
    cell_entries = []
    rel_shapes = {}
    canon_cache = {}
    inv_grid = 1.0 / grid
    for cell in layout.cells:
        if cell.name == 'G_TEMPLATE' or cell.name.startswith('G_VIA_'):
            continue
        entries = []
        for idx, poly in enumerate(cell.polygons):
            layer_key = (poly.layer, poly.datatype)
            if layer_key not in via_set:
                continue
            if poly.properties or poly.repetition.size:
                continue
            if idx % 256 == 0 and stop.is_set():
                raise InterruptedError('已停止过孔同形归类')
            pts = poly.points
            n_pts = len(pts)
            if n_pts < 3:
                continue
            xy = np.rint(pts * inv_grid).astype(np.int64)
            x0, y0 = int(xy[0, 0]), int(xy[0, 1])
            rel_raw = (xy - xy[0]).tobytes()
            cached = canon_cache.get(rel_raw)
            if cached is None:
                canon = _canonical_via_shape(pts, grid)
                if canon is None:
                    canon_cache[rel_raw] = False
                    continue
                rel, (mx, my) = canon
                # Store offset relative to xy[0] so any translated copy resolves in O(1).
                cached = (rel, rel.tobytes(), mx - x0, my - y0)
                canon_cache[rel_raw] = cached
            elif cached is False:
                continue
            rel, raw_bytes, dx0, dy0 = cached
            origin = (x0 + dx0, y0 + dy0)
            key = (poly.layer, poly.datatype, raw_bytes)
            counts[key] += 1
            if key not in rel_shapes:
                rel_shapes[key] = rel
            entries.append((poly, key, origin))
        if entries:
            cell_entries.append((cell, entries))

    shared_keys = [key for key, count in counts.items() if count >= 2]
    if not shared_keys:
        return 0

    existing_names = {cell.name for cell in layout.cells}
    via_cells = {}
    for key in sorted(shared_keys, key=lambda k: (k[0], k[1], k[2])):
        if stop.is_set():
            raise InterruptedError('已停止过孔同形归类')
        layer, datatype, raw = key
        digest = sha1(f'{layer}/{datatype}:'.encode() + raw).hexdigest()[:10]
        base_name = f'G_VIA_{layer}_{datatype}_{digest}'
        name = base_name
        suffix = 2
        while name in existing_names:
            name = f'{base_name}_{suffix}'
            suffix += 1
        existing_names.add(name)
        via_cell = layout.new_cell(name)
        via_cell.add(gdstk.Polygon(rel_shapes[key].astype(np.float64) * grid, layer=layer, datatype=datatype))
        via_cells[key] = via_cell

    for cell, entries in cell_entries:
        if stop.is_set():
            raise InterruptedError('已停止过孔同形归类')
        to_remove = []
        to_add = []
        for poly, key, (ox, oy) in entries:
            via_cell = via_cells.get(key)
            if via_cell is None:
                continue
            to_remove.append(poly)
            to_add.append(gdstk.Reference(via_cell, origin=(ox * grid, oy * grid)))
        if to_remove:
            cell.remove(*to_remove)
            cell.add(*to_add)

    return len(via_cells)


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

def restore_warp_copper(layout, packages, layers, grid, stop):
    """Restore WarpStudio's inserted RDL cuts before trying local sharing."""
    from die_shift_studio.gds_merge import filled_polygon
    from die_shift_studio.oas_fixed_copper import grid_bytes, lattice_outline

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
        for cell, ref in links:
            if stop.is_set():
                raise InterruptedError('已停止恢复固定 RDL')
            private = [p for p in cell.polygons if (p.layer, p.datatype) == (layer,datatype)]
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
            else:
                cell.remove(*private)
                cell.add(*merged)
        common.remove(*fixed)
        if restored:
            eligible.append((layer,datatype))
    return eligible


def rewrite(source, target, options, warp, layers, bounds, keep_cells, receipt, stop, via_layers=(),
            *, return_layout=False, write_level=None, write_trapezoids=None):
    import os
    from pathlib import Path
    layout = gdstk.read_oas(source)
    grid = layout.precision/layout.unit
    packages = [c for c in layout.cells if c.name.startswith('Package_')]
    share_fixed = options.get('share_fixed_rdl', True)
    if not share_fixed and packages and layers:
        restore_warp_copper(layout, packages, layers, grid, stop)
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

    def optimize_rel_ring(raw_rel):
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
        for cell in packages:
            if stop.is_set():
                raise InterruptedError('已停止图纸精简')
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
            contexts = placements.get(cell.name, ())
            if opt_drawing and contexts:
                layer_trees = {}

                def touches_layer(layer_key, cands, _grid):
                    # Build one combined same-layer STRtree in cell-local coords for all unrotated
                    # placements, plus per-context STRtree for rotated placements (e.g. G_DIE_*).
                    entry = layer_trees.get(layer_key)
                    if entry is None:
                        local_rings = []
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
                                rings = [_ring_boundary(p) for p in nbrs]
                                if ox or oy:
                                    arr = np.array(rings, dtype=object)
                                    rings = shapely.transform(arr, lambda c, _ox=ox, _oy=oy: c - (_ox, _oy)).tolist()
                                local_rings.extend(rings)
                            else:
                                rot_trees.append((ref, shapely.STRtree([_ring_boundary(p) for p in nbrs])))
                        local_tree = shapely.STRtree(local_rings) if local_rings else None
                        entry = (local_tree, rot_trees)
                        layer_trees[layer_key] = entry
                    local_tree, rot_trees = entry
                    blocked = set()
                    if local_tree is not None:
                        part_chunks = []
                        cand_owners = []
                        for i, base, _, _, sliver_parts, _ in cands:
                            bx, by = float(base[0]) * _grid, float(base[1]) * _grid
                            shifted = (shapely.transform(sliver_parts, lambda c, _bx=bx, _by=by: c + (_bx, _by))
                                       if (bx or by) else sliver_parts)
                            part_chunks.append(shifted)
                            cand_owners.extend([i] * len(shifted))
                        flat_parts = np.concatenate(part_chunks) if len(part_chunks) > 1 else part_chunks[0]
                        cand_arr = np.array(cand_owners, dtype=np.int64)
                        pairs = local_tree.query(flat_parts, predicate='intersects')
                        if pairs.shape[1]:
                            blocked.update(cand_arr[pairs[0]].tolist())
                    for ref, rtree in rot_trees:
                        if stop.is_set():
                            raise InterruptedError('已停止公共边界精简')
                        for i, base, _, rel_delta, _, _ in cands:
                            if i in blocked:
                                continue
                            bx, by = float(base[0]) * _grid, float(base[1]) * _grid
                            posed = affinity.translate(rel_delta, bx, by) if (bx or by) else rel_delta
                            if ref.rotation:
                                posed = affinity.rotate(posed, ref.rotation, origin=(0, 0), use_radians=True)
                            posed = affinity.translate(posed, *ref.origin)
                            if len(rtree.query(posed, predicate='intersects')):
                                blocked.add(i)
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
        factor_vias(layout, via_layers, grid, stop, protected=protected)
    def flatten(trial):
        top = trial['TopCell']
        packages = [c for c in trial.cells if c.name.startswith('Package_')]
        targets = set(packages)
        for ref in list(top.references):
            if ref.cell not in targets:
                continue
            child = ref.cell
            for p in child.polygons:
                top.add(p.copy().translate(*ref.origin))
            for label in child.labels:
                clone = label.copy()
                clone.origin = np.asarray(clone.origin)+ref.origin
                top.add(clone)
            for link in child.references:
                clone = link.copy()
                clone.origin = np.asarray(clone.origin)+ref.origin
                top.add(clone)
            top.remove(ref)
        if packages:
            trial.remove(*packages)

    def write(trial, path):
        lvl = write_level if write_level is not None else (options['level'] if options['compact'] else 3)
        traps = write_trapezoids if write_trapezoids is not None else options['compact']
        trial.write_oas(path, compression_level=lvl,
                        detect_rectangles=True, detect_trapezoids=traps, validation='crc32')

    if share_fixed and warp and packages and layers and bounds:
        center = np.rint((np.asarray(bounds[:2])+bounds[2:])/(2*grid))*grid
        layers = restore_warp_copper(layout, packages, layers, grid, stop)
        # Compare both exports with the user's encoding and hierarchy. Keep
        # the trial only when moving copper actually reduces the file.
        from tempfile import TemporaryDirectory
        with TemporaryDirectory(prefix='.fixed-rdl-',dir=Path(target).parent) as folder:
            baseline = Path(folder)/'baseline.oas'
            trial = Path(folder)/'common.oas'
            write(layout, baseline)
            changed = factor_fixed(layout, packages, layers, center, grid, stop)
            if changed:
                if not keep_cells:
                    flatten(layout)
                write(layout, trial)
            if changed and keep_cells and trial.stat().st_size < baseline.stat().st_size:
                os.replace(trial,target)
            elif changed and not keep_cells:
                original = gdstk.read_oas(baseline)
                flatten(original)
                write(original,baseline)
                os.replace(trial if trial.stat().st_size < baseline.stat().st_size else baseline,target)
            elif keep_cells:
                os.replace(baseline,target)
            else:
                flatten(layout)
                write(layout,target)
    else:
        if not keep_cells:
            flatten(layout)
        write(layout,target)
    if stop.is_set():
        raise InterruptedError('已停止图纸整理')
    with Path(target).open('rb+') as stream:
        os.fsync(stream.fileno())
    simplify_ring.cache_clear()
    package_cache.clear()
    ref_boundary_cache.clear()
    if return_layout:
        return layout
    del layout, packages
    gc.collect()


def initialize_rewrite(stop):
    global _rewrite_stop
    _rewrite_stop = stop


def rewrite_shard(source, target, options, warp, layers, bounds, keep_cells, receipt, via_layers=(),
                  write_level=None, write_trapezoids=None):
    rewrite(source, target, options, warp, layers, bounds, keep_cells, receipt, _rewrite_stop,
            via_layers=via_layers, write_level=write_level, write_trapezoids=write_trapezoids)
