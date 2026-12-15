"""Optimize emitted polygons on the writer's integer grid."""
import gc
import math

import gdstk
import numpy as np
import shapely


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


def simplify(cell, grid, options, protected, stop, touches=None, ring_cache=None, rel_cache=None,
             touches_bbox=None, touches_exact=None, own_boxes_out=None):
    shapes = cell.polygons
    # Protect every contour where the changed sliver could affect a neighbor.
    # Index local and referenced geometry; keep diagnostics and templates exact.
    if not shapes:
        return ()
    if options.get('optimize_drawing') and rel_cache is not None:
        all_polys = None
        local_boxes = None
        own_boxes = None
        ring_cache_local = {}
        updated = list(shapes)
        eps = max(grid * 1e-3, 1e-9)
        for i, p in enumerate(shapes):
            if stop.is_set():
                raise InterruptedError('已停止图纸精简')
            if (p.layer, p.datatype) in protected:
                continue
            original = p.points
            if len(original) <= 4:
                continue
            xy = np.rint(original / grid).astype(np.int64)
            base = xy[0]
            rel = xy - base
            rel_pts = rel_cache(rel.tobytes())
            if rel_pts is None:
                continue
            points = (rel_pts + base).astype(np.float64) * grid
            if points.shape == original.shape and np.allclose(points, original, rtol=0, atol=grid * 1e-5):
                continue
            if local_boxes is None:
                all_polys = list(shapes)
                own_boxes = _poly_bboxes(shapes)
                box_parts = [own_boxes]
                for ref in cell.references:
                    if not ref.rotation and ref.magnification == 1 and not ref.x_reflection and not ref.repetition.size:
                        ref_polys = ref.cell.polygons if not ref.cell.references else ref.get_polygons()
                        if ref_polys:
                            rb = _poly_bboxes(ref_polys)
                            if not ref.cell.references:
                                ox, oy = ref.origin
                                if ox or oy:
                                    rb[:, 0] += ox
                                    rb[:, 2] += ox
                                    rb[:, 1] += oy
                                    rb[:, 3] += oy
                                all_polys.extend((p, ox, oy) for p in ref_polys)
                            else:
                                all_polys.extend(ref_polys)
                            box_parts.append(rb)
                    else:
                        ref_polys = ref.get_polygons()
                        if ref_polys:
                            all_polys.extend(ref_polys)
                            box_parts.append(_poly_bboxes(ref_polys))
                local_boxes = np.vstack(box_parts) if len(box_parts) > 1 else box_parts[0]
            bb0 = p.bounding_box()
            minx = min(bb0[0][0], float(points[:, 0].min())) - eps
            miny = min(bb0[0][1], float(points[:, 1].min())) - eps
            maxx = max(bb0[1][0], float(points[:, 0].max())) + eps
            maxy = max(bb0[1][1], float(points[:, 1].max())) + eps
            hit = (
                (local_boxes[:, 0] <= maxx) & (local_boxes[:, 2] >= minx) &
                (local_boxes[:, 1] <= maxy) & (local_boxes[:, 3] >= miny)
            )
            hit[i] = False
            local_hits = np.flatnonzero(hit)
            ext_hits = touches_bbox(minx, miny, maxx, maxy) if touches_bbox is not None else None
            if len(local_hits) > 0 or ext_hits:
                try:
                    delta = _symmetric_delta(original, points)
                except shapely.GEOSException:
                    continue
                if not delta.is_empty:
                    blocked = False
                    if len(local_hits) > 0:
                        for j in local_hits:
                            idx = int(j)
                            boundary = ring_cache_local.get(idx)
                            if boundary is None:
                                item = all_polys[idx]
                                if isinstance(item, tuple):
                                    poly_ref, ox, oy = item
                                    pts = poly_ref.points + np.array([ox, oy], dtype=np.float64) if (ox or oy) else poly_ref.points
                                    boundary = shapely.LinearRing(pts) if len(pts) >= 3 else shapely.Polygon(pts).boundary
                                else:
                                    boundary = _ring_boundary(item)
                                ring_cache_local[idx] = boundary
                            if delta.intersects(boundary):
                                blocked = True
                                break
                    if not blocked and ext_hits and touches_exact is not None and touches_exact(delta, ext_hits):
                        blocked = True
                    if blocked:
                        continue
            new = gdstk.Polygon(points, layer=p.layer, datatype=p.datatype)
            new.properties, new.repetition = p.properties, p.repetition
            updated[i] = new
            if own_boxes is not None:
                nbb = new.bounding_box()
                if nbb is not None:
                    own_boxes[i] = (nbb[0][0], nbb[0][1], nbb[1][0], nbb[1][1])
        changes = tuple((i, polygon.points) for i, polygon in enumerate(updated) if polygon is not shapes[i])
        if changes:
            cell.remove(*shapes)
            cell.add(*updated)
        if own_boxes_out is not None and own_boxes is not None:
            own_boxes_out[cell] = own_boxes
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
    for cell in layout.cells:
        if cell.name == 'G_TEMPLATE' or cell.name.startswith('G_VIA_'):
            continue
        entries = []
        for idx, poly in enumerate(cell.polygons):
            if (poly.layer, poly.datatype) not in via_set:
                continue
            if poly.properties or poly.repetition.size:
                continue
            if idx % 256 == 0 and stop.is_set():
                raise InterruptedError('已停止过孔同形归类')
            canon = _canonical_via_shape(poly.points, grid)
            if canon is None:
                continue
            rel, origin = canon
            key = (poly.layer, poly.datatype, rel.tobytes())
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
            *, return_layout=False):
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

    @lru_cache(maxsize=16384)
    def optimize_rel_ring(raw_rel):
        from .boundary_optimizer import optimize_ring
        rel = np.frombuffer(raw_rel, dtype=np.int64).reshape(-1, 2)
        res = optimize_ring(rel, opt_tol_dbu, opt_cfg)
        if not res.changed:
            return None
        before = shapely.Polygon(rel)
        after = shapely.Polygon(res.pts)
        if before.is_valid and after.is_valid:
            return res.pts
        if not before.is_valid:
            # Support valid GDSII keyhole (hole-bridge) polygons when topology and Hausdorff bound hold.
            try:
                fb = before.buffer(0)
                fa = after.buffer(0)
                if (fb.is_valid and fa.is_valid and not fb.is_empty and not fa.is_empty
                        and fb.geom_type == fa.geom_type == 'Polygon'
                        and len(fb.interiors) == len(fa.interiors)
                        and shapely.hausdorff_distance(fb, fa) <= opt_tol_dbu + 1.5):
                    return res.pts
            except shapely.GEOSException:
                return None
        return None

    from collections import OrderedDict
    from hashlib import sha256

    package_cache = OrderedDict()
    package_signatures = {}
    pkg_own_boxes = {}
    if do_simplify:
        for cell in packages:
            if stop.is_set():
                raise InterruptedError('已停止图纸精简')
            shapes = cell.polygons
            refs = cell.references
            if any(item.repetition.size for item in (*shapes, *refs)):
                simplify(cell, grid, options, protected, stop,
                         ring_cache=simplify_ring, rel_cache=optimize_rel_ring if opt_drawing else None,
                         own_boxes_out=pkg_own_boxes)
                continue
            signature = sha256()
            for polygon in shapes:
                points = polygon.points
                signature.update(f'{polygon.layer}/{polygon.datatype}/{len(points)}:'.encode())
                signature.update(points.tobytes())
            signature.update(repr([(r.cell_name,r.origin,r.rotation,r.magnification,r.x_reflection)
                                   for r in refs]).encode())
            key = signature.digest()
            package_signatures[cell] = key
            if key not in package_cache:
                package_cache[key] = simplify(cell, grid, options, protected, stop,
                                              ring_cache=simplify_ring,
                                              rel_cache=optimize_rel_ring if opt_drawing else None,
                                              own_boxes_out=pkg_own_boxes)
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
        # so neighbor boxes/rings are built and queried once per distinct neighborhood.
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
                ctx_cache = {}
                flat_index = [None]
                cell_bb = cell.bounding_box()
                margin_um = (opt_cfg.tolerance_um if opt_cfg is not None else 0.05) + grid

                def _ctx_data(package, ref):
                    entry = ctx_cache.get(ref)
                    if entry is None:
                        own = list(package.polygons)
                        own_b = pkg_own_boxes.get(package)
                        if own_b is None:
                            own_b = _poly_bboxes(own) if own else np.empty((0, 4), dtype=np.float64)
                            pkg_own_boxes[package] = own_b
                        nbrs = list(own)
                        parts = [own_b] if len(own_b) else []
                        for neighbor in package.references:
                            if neighbor is not ref:
                                npolys = neighbor.get_polygons()
                                if npolys:
                                    nbrs.extend(npolys)
                                    parts.append(_poly_bboxes(npolys))
                        boxes = np.vstack(parts) if len(parts) > 1 else (parts[0] if parts else np.empty((0, 4), dtype=np.float64))
                        entry = (nbrs, boxes, {})
                        ctx_cache[ref] = entry
                    return entry

                def _build_flat_index():
                    # For unrotated placements (e.g. G_COMMON across 256 packages),
                    # transform neighbor boxes into cell-local coordinates once and
                    # discard boxes outside cell's envelope.
                    local_parts = []
                    meta = []
                    rotated_ctxs = []
                    c_minx = cell_bb[0][0] - margin_um if cell_bb is not None else -math.inf
                    c_miny = cell_bb[0][1] - margin_um if cell_bb is not None else -math.inf
                    c_maxx = cell_bb[1][0] + margin_um if cell_bb is not None else math.inf
                    c_maxy = cell_bb[1][1] + margin_um if cell_bb is not None else math.inf
                    for package, ref in contexts:
                        if stop.is_set():
                            raise InterruptedError('已停止公共边界精简')
                        nbrs, boxes, _ = _ctx_data(package, ref)
                        if len(boxes) == 0:
                            continue
                        if not ref.rotation and ref.magnification == 1 and not ref.x_reflection:
                            ox, oy = ref.origin
                            shifted = boxes.copy()
                            if ox:
                                shifted[:, 0] -= ox
                                shifted[:, 2] -= ox
                            if oy:
                                shifted[:, 1] -= oy
                                shifted[:, 3] -= oy
                            keep = (
                                (shifted[:, 0] <= c_maxx) & (shifted[:, 2] >= c_minx) &
                                (shifted[:, 1] <= c_maxy) & (shifted[:, 3] >= c_miny)
                            )
                            kept_idx = np.flatnonzero(keep)
                            if len(kept_idx):
                                local_parts.append(shifted[kept_idx])
                                meta.extend((package, ref, int(j)) for j in kept_idx)
                        else:
                            rotated_ctxs.append((package, ref))
                    stacked = np.vstack(local_parts) if local_parts else np.empty((0, 4), dtype=np.float64)
                    return stacked, meta, rotated_ctxs

                def touches_bbox(minx, miny, maxx, maxy):
                    if flat_index[0] is None:
                        flat_index[0] = _build_flat_index()
                    stacked, meta, rotated_ctxs = flat_index[0]
                    matches = []
                    if len(stacked):
                        hit = (
                            (stacked[:, 0] <= maxx) & (stacked[:, 2] >= minx) &
                            (stacked[:, 1] <= maxy) & (stacked[:, 3] >= miny)
                        )
                        idxs = np.flatnonzero(hit)
                        if len(idxs):
                            grouped = {}
                            for k in idxs:
                                package, ref, j = meta[int(k)]
                                grouped.setdefault(ref, (package, []))[1].append(j)
                            for ref, (package, jlist) in grouped.items():
                                matches.append((package, ref, jlist))
                    for package, ref in rotated_ctxs:
                        if stop.is_set():
                            raise InterruptedError('已停止公共边界精简')
                        _, boxes, _ = _ctx_data(package, ref)
                        px0, py0, px1, py1 = _transformed_bbox(minx, miny, maxx, maxy, ref)
                        hit = (
                            (boxes[:, 0] <= px1) & (boxes[:, 2] >= px0) &
                            (boxes[:, 1] <= py1) & (boxes[:, 3] >= py0)
                        )
                        idxs = np.flatnonzero(hit)
                        if len(idxs):
                            matches.append((package, ref, idxs))
                    return matches

                def touches_exact(delta, matches):
                    for package, ref, idxs in matches:
                        if stop.is_set():
                            raise InterruptedError('已停止公共边界精简')
                        nbrs, _, rings = _ctx_data(package, ref)
                        posed = affinity.rotate(delta, ref.rotation, origin=(0, 0), use_radians=True) if ref.rotation else delta
                        posed = affinity.translate(posed, *ref.origin)
                        for j in idxs:
                            idx = int(j)
                            boundary = rings.get(idx)
                            if boundary is None:
                                boundary = _ring_boundary(nbrs[idx])
                                rings[idx] = boundary
                            if posed.intersects(boundary):
                                return True
                    return False

                simplify(cell, grid, options, protected, stop, rel_cache=optimize_rel_ring,
                         touches_bbox=touches_bbox, touches_exact=touches_exact)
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
        trial.write_oas(path, compression_level=options['level'] if options['compact'] else 3,
                        detect_rectangles=True, detect_trapezoids=options['compact'], validation='crc32')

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
    optimize_rel_ring.cache_clear()
    package_cache.clear()
    pkg_own_boxes.clear()
    if return_layout:
        return layout
    del layout, packages
    gc.collect()


def initialize_rewrite(stop):
    global _rewrite_stop
    _rewrite_stop = stop


def rewrite_shard(source, target, options, warp, layers, bounds, keep_cells, receipt, via_layers=()):
    rewrite(source, target, options, warp, layers, bounds, keep_cells, receipt, _rewrite_stop, via_layers=via_layers)
