"""Cut (seam) placement checks that need the reconstructed pieces.

The movable side of a route is separated from the rest with a chord across the
copper.  A cut that lands on curved boundary (an arc or a chain of short
segments) is hard to manufacture, and two cuts that leave a very short
reconstruction bridge are hard to produce as well.  Both conditions depend on
the reconstruction seams rather than on the copper alone, so they are checked
here from the pieces the reconstruction already produced.
"""
import numpy as np
import shapely

from .resources import cancel_check

COLLINEAR_DEGREES = .5
EDGE_KIND = '切口位于圆弧或多段线'
BRIDGE_KIND = '切口间补线区过短'


def _polygons(geometry):
    if geometry is None or geometry.is_empty:
        return []
    if geometry.geom_type == 'Polygon':
        return [geometry]
    if geometry.geom_type == 'MultiPolygon':
        return list(geometry.geoms)
    return []


def _rings(geometry):
    """(starts, units, lengths) per boundary ring, ready for nearest-segment work."""
    out = []
    for polygon in _polygons(geometry):
        for ring in (polygon.exterior, *polygon.interiors):
            xy = np.asarray(ring.coords, float)
            if len(xy) < 3:
                continue
            delta = xy[1:] - xy[:-1]
            length = np.linalg.norm(delta, axis=1)
            good = length > 1e-12
            if not np.any(good):
                continue
            out.append((xy[:-1][good], delta[good] / length[good, None], length[good]))
    return out


def straight_run(geometry, point, tolerance, rings=None):
    """Straight boundary length through *point*, or None when it is not there.

    Collinear neighbouring segments are added up, so a straight edge that the
    input format split into several pieces still counts as one straight line.
    Curved boundary (arcs approximated by short chords) stops at the first
    direction change and therefore reports only the local segment length.
    """
    limit = np.cos(np.radians(COLLINEAR_DEGREES))
    target = np.asarray(point, float)
    best = None
    for starts, units, length in (_rings(geometry) if rings is None else rings):
        offset = target - starts
        along = np.clip(np.sum(offset * units, axis=1), 0., length)
        distance = np.linalg.norm(starts + units * along[:, None] - target, axis=1)
        index = int(np.argmin(distance))
        if distance[index] > tolerance:
            continue
        total = float(length[index])
        direction = units[index]
        count = len(units)
        for step in (1, -1):
            walk = index
            while True:
                walk = (walk + step) % count
                if walk == index or float(np.dot(direction, units[walk])) < limit:
                    break
                total += float(length[walk])
        if best is None or total > best:
            best = total
    return best


def _refs(piece):
    layer = str(piece.get('layer', ''))
    try:
        index = int(piece.get('index', 0))
    except (TypeError, ValueError):
        index = 0
    return layer, ((layer, index),)


def _item(layer, refs, geometry, kind, required, actual, deps, net, dbu):
    return dict(layer=layer, layers=(layer,), geometry=geometry, kind=kind, net=net, refs=refs,
                owner=deps[0] if len(deps) == 1 else -1, dependencies=deps,
                required_um=float(required), actual_um=float(actual), _measurement_dbu=dbu)


def _line_segments(geometry, dbu):
    if geometry is None or geometry.is_empty:
        return ()
    if geometry.geom_type in ('LineString', 'LinearRing'):
        return (geometry,) if geometry.length > dbu else ()
    if geometry.geom_type == 'MultiLineString':
        merged=shapely.line_merge(geometry)
        return (merged,) if merged.geom_type=='LineString' else tuple(g for g in merged.geoms if g.length>dbu)
    if geometry.geom_type == 'GeometryCollection':
        return tuple(segment for part in geometry.geoms for segment in _line_segments(part,dbu))
    return ()


def items(model, states, pieces, settings, dbu, wanted=None):
    """Table rows for cuts on curved copper and for short reconstruction bridges."""
    edge = float(getattr(settings, 'drc_cut_edge_um', 20.))
    bridge = float(getattr(settings, 'drc_cut_bridge_um', 40.))
    if edge <= 0. and bridge <= 0.:
        return []
    rows = []
    rings = {}
    for piece in pieces or ():
        cancel_check()
        if piece.get('ignored'):
            continue
        try:
            owner = int(piece.get('die', -1))
        except (TypeError, ValueError):
            owner = -1
        deps = (owner,) if owner >= 0 else ()
        if wanted is not None and not wanted(deps):
            continue
        layer, refs = _refs(piece)
        net = piece.get('net')

        def posed(geometry):
            if geometry is None or geometry.is_empty or owner < 0:
                return geometry
            return model.moved(geometry, owner, states)

        copper = posed(piece.get('source'))
        # The near seam is stored already posed; the far seam keeps its nominal
        # geometry, so pose it the same way the piece itself is posed.
        seams = [(piece.get('cut'), piece.get('moved_cut')), (piece.get('extra_cut'), None)]
        cuts = []
        for nominal, line in seams:
            if nominal is None or nominal.is_empty or nominal.length <= dbu:
                continue
            line = line if line is not None and not line.is_empty else posed(nominal)
            segments = _line_segments(line, dbu)
            if segments:
                cuts.append((nominal, segments))
        if edge > 0. and copper is not None and not copper.is_empty:
            key = copper.wkb
            prepared = rings.get(key)
            if prepared is None:prepared=rings[key]=_rings(copper)
            for nominal, segments in cuts:
                radius = max(float(nominal.length) * .1, dbu * 40)
                for line in segments:
                    xy=np.asarray(line.coords, float)
                    for endpoint in (xy[0], xy[-1]):
                        run = straight_run(copper, endpoint, max(dbu * 8, 1e-9), prepared)
                        if run is None or run > edge:
                            continue
                        marker = shapely.Point(endpoint).buffer(radius, quad_segs=8)
                        rows.append(_item(layer, refs, marker, EDGE_KIND, edge, run, deps, net, dbu))
        if bridge > 0. and len(cuts) == 2:
            try:
                a, b = (float(v) for v in (piece.get('interval') or (0., 0.)))
            except (TypeError, ValueError):
                continue
            span = b - a
            if a <= 0. or not dbu < span < bridge:
                continue
            region = (piece.get('regions') or {}).get('A')
            if region is None or region.is_empty or region.geom_type not in ('Polygon', 'MultiPolygon'):
                first, second = (max(lines, key=lambda g:g.length) for _, lines in cuts)
                middle = shapely.LineString([first.interpolate(.5, normalized=True),
                                             second.interpolate(.5, normalized=True)])
                region = middle.buffer(max(min(first.length, second.length) * .5, dbu * 40), quad_segs=8)
            rows.append(_item(layer, refs, region, BRIDGE_KIND, bridge, span, deps, net, dbu))
    return rows
