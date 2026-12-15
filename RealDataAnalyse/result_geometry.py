"""Optimize emitted polygons on the writer's integer grid."""
import gc
import math

import gdstk
import numpy as np
import shapely


def settings(angle=.1, edge=False, area=1., compact=False, level=9, share_fixed_rdl=True,
             optimize_drawing=False, tolerance_um=0.05):
    if (type(angle) not in (int, float) or not 0 <= angle < 180
            or type(area) not in (int, float) or not math.isfinite(area) or area < 0
            or type(edge) is not bool or type(compact) is not bool
            or type(share_fixed_rdl) is not bool
            or type(optimize_drawing) is not bool
            or type(tolerance_um) not in (int, float) or not math.isfinite(tolerance_um) or tolerance_um <= 0
            or type(level) is not int or not 1 <= level <= 9):
        raise ValueError('精简角须在 [0,180) 度内，面积容差须非负，编码等级须为 1～9')
    result = dict(angle=angle, edge=edge, area=area, compact=compact, level=level)
    if not share_fixed_rdl:
        result['share_fixed_rdl'] = False
    if optimize_drawing:
        result['optimize_drawing'] = True
        if tolerance_um != 0.05:
            result['tolerance_um'] = float(tolerance_um)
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


def contour_change(original, grid, options):
    if options.get('optimize_drawing'):
        from .boundary_optimizer import OptimizeConfig, optimize_ring
        xy = np.rint(original / grid).astype(np.int64)
        tol_um = float(options.get('tolerance_um', 0.05))
        res = optimize_ring(xy, tol_um / grid, OptimizeConfig(tolerance_um=tol_um))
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


def simplify(cell, grid, options, protected, stop, touches=None, ring_cache=None):
    shapes = cell.polygons
    # Protect every contour where the changed sliver could affect a neighbor.
    # Index local and referenced geometry; keep diagnostics and templates exact.
    if not shapes:
        return ()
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
                boundaries = [shapely.LinearRing(shape.points) if len(shape.points) >= 3 else shapely.Polygon(shape.points).boundary
                              for shape in shapes]
                for ref in cell.references:
                    boundaries.extend(
                        shapely.LinearRing(shape.points) if len(shape.points) >= 3 else shapely.Polygon(shape.points).boundary
                        for shape in ref.get_polygons())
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


def rewrite(source, target, options, warp, layers, bounds, keep_cells, receipt, stop):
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
    do_simplify = bool(options.get('optimize_drawing') or options.get('angle', 0) > 0 or options.get('edge', False))
    from functools import lru_cache

    @lru_cache(maxsize=8192)
    def simplify_ring(points):
        return contour_change(np.frombuffer(points).reshape(-1, 2), grid, options)

    from collections import OrderedDict
    from hashlib import sha256

    package_cache = OrderedDict()
    package_signatures = {}
    if do_simplify:
        for cell in packages:
            if stop.is_set():
                raise InterruptedError('已停止图纸精简')
            shapes = cell.polygons
            refs = cell.references
            if any(item.repetition.size for item in (*shapes, *refs)):
                simplify(cell, grid, options, protected, stop, ring_cache=simplify_ring)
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
                package_cache[key] = simplify(cell, grid, options, protected, stop, ring_cache=simplify_ring)
                if len(package_cache) > 16:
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
        # so STRtree is built and queried once per distinct neighborhood.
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
                        indices[ref] = shapely.STRtree([
                            shapely.LinearRing(p.points) if len(p.points) >= 3 else shapely.Polygon(p.points).boundary
                            for p in shapes])
                    posed = affinity.rotate(delta,ref.rotation,origin=(0,0),use_radians=True) if ref.rotation else delta
                    posed = affinity.translate(posed,*ref.origin)
                    if len(indices[ref].query(posed,predicate='intersects')):
                        return True
                return False
            simplify(cell,grid,options if contexts else settings(0,False,0),protected,stop,touches,
                     ring_cache=simplify_ring if contexts else None)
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
    package_cache.clear()
    del layout, packages
    gc.collect()


def initialize_rewrite(stop):
    global _rewrite_stop
    _rewrite_stop = stop


def rewrite_shard(source, target, options, warp, layers, bounds, keep_cells, receipt):
    rewrite(source, target, options, warp, layers, bounds, keep_cells, receipt, _rewrite_stop)
