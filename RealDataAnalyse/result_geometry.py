"""Optimize emitted polygons on the writer's integer grid."""
import math

import gdstk
import numpy as np
import shapely


def settings(angle=.1, edge=False, area=1., compact=False, level=9):
    if (type(angle) not in (int, float) or not 0 <= angle < 180
            or type(area) not in (int, float) or not math.isfinite(area) or area < 0
            or type(edge) is not bool or type(compact) is not bool
            or type(level) is not int or not 1 <= level <= 9):
        raise ValueError('精简角须在 [0,180) 度内，面积容差须非负，编码等级须为 1～9')
    return dict(angle=angle, edge=edge, area=area, compact=compact, level=level)


def ring(points, grid, options):
    """Keep extrema and corners. Only accept simple rings with the original winding."""
    xy = np.rint(points / grid)
    xy = xy[np.any(xy != np.roll(xy, 1, axis=0), axis=1)]
    if len(xy) < 4:
        return xy*grid if len(xy)==3 and shapely.Polygon(xy).area>0 else points
    original = shapely.Polygon(xy)
    if not original.is_valid or original.area == 0:
        return points  # Hole bridges and point contacts are structural vertices.
    limit = options['angle']
    extrema = {tuple(xy[i]) for axis in xy.T for i in (axis.argmin(), axis.argmax())}
    def turns(vertices):
        a = vertices - np.roll(vertices, 1, axis=0)
        b = np.roll(vertices, -1, axis=0) - vertices
        return np.degrees(np.arctan2(abs(a[:,0]*b[:,1]-a[:,1]*b[:,0]), (a*b).sum(axis=1)))
    locked = extrema | {tuple(p) for p, t in zip(xy, turns(xy)) if t >= 15.}
    # Remove independent vertices in each sweep. Re-evaluate the resulting
    # angles until no further removal satisfies the threshold.
    for close_only in (True, False):
        while len(xy) > 3:
            candidates = (np.linalg.norm(xy-np.roll(xy,1,axis=0),axis=1) <= 1 if close_only
                          else turns(xy) <= limit)
            remove = np.zeros(len(xy), dtype=bool)
            for i in np.flatnonzero(candidates):
                if (tuple(xy[i]) not in locked and not remove[i-1]
                        and not remove[(i+1) % len(xy)]):
                    remove[i] = True
            if not remove.any() or len(xy)-remove.sum() < 3:
                break
            trial = xy[~remove]
            shape = shapely.Polygon(trial)
            while (not shape.is_valid or shape.exterior.is_ccw != original.exterior.is_ccw
                   or options['edge'] and shape.symmetric_difference(original).area * grid**2 > options['area']):
                selected = np.flatnonzero(remove)
                if len(selected) < 2:
                    break
                remove[selected[1::2]] = False
                trial = xy[~remove]
                shape = shapely.Polygon(trial)
            else:
                xy = trial
                continue
            break
    if options['edge'] and options['area'] and len(xy) > 3:
        baseline = shapely.Polygon(xy)
        lengths = lambda v: np.linalg.norm(v-np.roll(v,1,axis=0), axis=1)
        for _ in range(12):
            prev, nxt = np.roll(xy,1,axis=0), np.roll(xy,-1,axis=0)
            left = lengths(xy)
            right = np.roll(left,-1)
            longer = np.where((left>right)[:,None], prev-xy, nxt-xy)
            step = .5*abs(left-right)/np.maximum(left,right)
            step[[tuple(p) in locked for p in xy]] = 0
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


def simplify(cell, grid, options, protected, stop, touches=None):
    shapes = cell.polygons
    # Protect every contour where the changed sliver could affect a neighbor.
    # Index local and referenced geometry; keep diagnostics and templates exact.
    if not shapes:
        return
    neighbors = [shapely.Polygon(p.points) for p in shapes]
    for ref in cell.references:
        neighbors.extend(shapely.Polygon(p.points) for p in ref.get_polygons())
    tree = shapely.STRtree(neighbors)
    updated = list(shapes)
    for i, p in enumerate(shapes):
        if stop.is_set():
            raise InterruptedError('已停止图纸精简')
        if (p.layer,p.datatype) in protected or len(p.points) <= 3:
            continue
        points = ring(p.points, grid, options)
        if points.shape == p.points.shape and np.allclose(points,p.points,rtol=0,atol=grid*1e-5):
            continue
        geom = neighbors[i]
        after = shapely.Polygon(points)
        if not geom.is_valid or not after.is_valid:
            continue
        delta = geom.symmetric_difference(after)
        if touches and not delta.is_empty and touches(delta):
            continue
        if not delta.is_empty and options['angle'] == 0 and not options['edge']:
            continue
        if not delta.is_empty and any(j != i and delta.intersects(neighbors[j].boundary)
                                      for j in tree.query(delta)):
            continue
        new = gdstk.Polygon(points,layer=p.layer,datatype=p.datatype)
        new.properties, new.repetition = p.properties, p.repetition
        updated[i] = new
    if any(a is not b for a,b in zip(updated,shapes)):
        cell.remove(*shapes)
        cell.add(*updated)


def factor_fixed(layout, cells, layers, center, grid, stop):
    """Move verified common material from corresponding final copper islands into G_COMMON."""
    common = next((cell for cell in layout.cells if cell.name == 'G_COMMON'), None)
    if common is None:
        common = layout.new_cell('G_COMMON')
    # WarpStudio 17 writes the common body's coordinates relative to project zero.
    refs = []
    for cell in cells:
        match = [ref for ref in cell.references if ref.cell_name == common.name]
        if len(match) > 1 or any(ref.rotation or ref.x_reflection or ref.magnification != 1 for ref in match):
            return
        refs.extend(match)
    if ((common.polygons or common.labels or refs) and len(refs) != len(cells)) or any(
            ref.cell_name == common.name for cell in layout.cells if cell not in cells for ref in cell.references):
        return
    origin = refs[0].origin if refs else (0.,0.)
    if any(ref.origin != origin for ref in refs):
        return
    for layer, datatype in layers:
        groups = [[p for p in cell.polygons if (p.layer,p.datatype)==(layer,datatype)]
                  for cell in cells]
        if not groups or not all(groups):
            continue
        # The backend emits in source order. Changed counts or unrelated
        # islands can only reduce sharing; containment is checked per pose.
        for items in zip(*groups):
            if stop.is_set():
                raise InterruptedError('已停止提取固定 RDL')
            base = np.rint(items[0].points/grid)
            if all(np.array_equal(base,np.rint(item.points/grid)) for item in items[1:]):
                common.add(items[0].copy().translate(-origin[0],-origin[1]))
                for cell, item in zip(cells,items):
                    cell.remove(item)
                continue
            def clip(a, b, operation):
                return gdstk.boolean(a,b,operation,precision=grid,layer=layer,datatype=datatype)
            overlap = [items[0]]
            for shape in items[1:]:
                overlap = clip(overlap, shape, 'and')
                if not overlap:
                    break
            if not overlap:
                continue
            def residuals(candidate):
                result = []
                for shape in items:
                    if stop.is_set():
                        raise InterruptedError('已停止提取固定 RDL')
                    rest = clip(shape,candidate,'not')
                    if clip([*candidate,*rest],shape,'xor'):
                        return None
                    result.append(rest)
                return result
            # GEOS on integer coordinates retains exact witnesses when a
            # clipper boolean introduces a one-grid sliver around an input edge.
            from die_shift_studio.gds_merge import filled_polygon
            rest = residuals(overlap)
            if rest is None or sum(len(p.points) for row in rest for p in row) > sum(len(p.points) for p in items):
                # Boundary intersections may lie between DBU grid points. Use
                # a simple interior island, verified against every output. A
                # rectangle adds only four vertices to a private cutout.
                face = max(overlap,key=lambda p:p.area())
                surface = shapely.Polygon(face.points)
                if not surface.is_valid:
                    surface = shapely.make_valid(surface)
                if surface.geom_type != 'Polygon':
                    faces = [g for g in shapely.get_parts(surface) if g.geom_type=='Polygon']
                    if not faces:
                        continue
                    surface = max(faces,key=lambda g:g.area)
                point = surface.representative_point()
                radius = math.floor(point.distance(surface.boundary)/(grid*math.sqrt(2)))-2
                if radius < 2:
                    continue
                x,y = np.rint(np.asarray(point.coords[0])/grid)
                overlap = [gdstk.rectangle(((x-radius)*grid,(y-radius)*grid),
                                           ((x+radius)*grid,(y+radius)*grid),layer=layer,datatype=datatype)]
                core = shapely.Polygon(np.rint(overlap[0].points/grid))
                # A low-vertex inset follows the stationary material along the
                # route. Only accept it if it lies strictly inside every pose.
                inner = surface.buffer(-.5,join_style='mitre').simplify(.25)
                faces = [g for g in shapely.get_parts(inner) if g.geom_type=='Polygon' and not g.interiors]
                if faces:
                    face = max(faces,key=lambda g:g.area)
                    proposal = shapely.Polygon(np.rint(np.asarray(face.exterior.coords)/grid))
                    if (proposal.is_valid and 3 <= len(proposal.exterior.coords)-1 <= 16
                            and surface.contains_properly(shapely.Polygon(np.asarray(proposal.exterior.coords)*grid))):
                        core = proposal
                rest = []
                hole = np.asarray(core.exterior.coords)[:-1]
                overlap = [gdstk.Polygon(hole*grid,layer=layer,datatype=datatype)]
                for item in items:
                    raw = np.rint(item.points/grid)
                    try:
                        shape = filled_polygon(raw,allow_winding=True)
                        if not shape.contains_properly(core):
                            break
                        rem = shape.difference(core)
                        # A doubled visible edge encodes a hole without
                        # interpolating or rounding any original edge.
                        ordered = hole if shapely.LinearRing(raw).is_ccw != core.exterior.is_ccw else hole[::-1]
                        p0,p1 = np.asarray(shapely.shortest_line(core,shape.exterior).coords)
                        hidx = np.argsort(np.linalg.norm(ordered-p0,axis=1))[:4]
                        ridx = np.argsort(np.linalg.norm(raw-p1,axis=1))[:8]
                        bridge = next(((i,j) for i in ridx for j in hidx
                                       if rem.covers(shapely.LineString([raw[i],ordered[j]]))),None)
                        if bridge is None:
                            break
                        i,j = bridge
                        ring_points = np.vstack((raw[:i+1],np.roll(ordered,-j,axis=0),ordered[j],raw[i:]))
                        rest.append([gdstk.Polygon(ring_points*grid,layer=layer,datatype=datatype)])
                    except (shapely.GEOSException,ValueError):
                        break
                if len(rest) != len(items):
                    continue
            if rest is None:
                continue
            for poly in overlap:
                common.add(poly.translate(-origin[0],-origin[1]))
            for cell,shape,remaining in zip(cells,items,rest):
                cell.remove(shape)
                cell.add(*remaining)
    if common.polygons:
        shift = np.rint(np.asarray(center)/grid)*grid - origin
        for item in (*common.polygons,*common.labels):
            if hasattr(item,'translate'):
                item.translate(*(-shift))
            else:
                item.origin = np.asarray(item.origin)-shift
        for cell in cells:
            ref = next((r for r in cell.references if r.cell_name==common.name),None)
            if ref is None:
                cell.add(gdstk.Reference(common, origin=center))
            else:
                ref.origin = np.asarray(ref.origin)+shift
    elif not refs:
        layout.remove(common)


def rewrite(source, target, options, warp, layers, bounds, keep_cells, receipt, stop):
    import os
    from pathlib import Path
    layout = gdstk.read_oas(source)
    grid = layout.precision/layout.unit
    top, = layout.top_level()
    packages = [c for c in layout.cells if c.name.startswith('Package_')]
    protected = {(item['layer'],item['datatype']) for key in ('error_layer','error2_layer','failure_layer')
                 if (item := receipt.get(key))}
    for cell in packages:
        simplify(cell,grid,options,protected,stop)
    # A shared edge must be safe in every placement. Transform each
    # changed area into package coordinates and protect adjoining geometry.
    from shapely import affinity
    for cell in layout.cells:
        if cell.name == 'G_TEMPLATE' or not cell.name.startswith('G_'):
            continue
        contexts = [(package,ref) for package in packages for ref in package.references if ref.cell is cell]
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
                    indices[ref] = shapely.STRtree([shapely.Polygon(p.points).boundary for p in shapes])
                posed = affinity.rotate(delta,ref.rotation,origin=(0,0),use_radians=True) if ref.rotation else delta
                posed = affinity.translate(posed,*ref.origin)
                if len(indices[ref].query(posed,predicate='intersects')):
                    return True
            return False
        simplify(cell,grid,options if contexts else settings(0,False,0),protected,stop,touches)
    if warp and packages and layers and bounds:
        center = np.rint((np.asarray(bounds[:2])+bounds[2:])/(2*grid))*grid
        factor_fixed(layout, packages, layers, center, grid, stop)
    if not keep_cells:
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
            layout.remove(*packages)
    layout.write_oas(target, compression_level=options['level'] if options['compact'] else 3,
                     detect_rectangles=True, detect_trapezoids=options['compact'], validation='crc32')
    with Path(target).open('rb+') as stream:
        os.fsync(stream.fileno())


def rewrite_shard(source,target,options,warp,layers,bounds,keep_cells,receipt):
    # This is a spawn entry point, including for the frozen Windows client.
    from threading import Event
    rewrite(source,target,options,warp,layers,bounds,keep_cells,receipt,Event())
