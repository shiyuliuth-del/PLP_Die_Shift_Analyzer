"""Contract a short edge by removing one endpoint and joining its neighbours."""
import heapq
import numpy as np
import shapely


def _ring(ring_or_coords, threshold, reverse=False):
    xy = (shapely.get_coordinates(ring_or_coords) if isinstance(ring_or_coords, shapely.Geometry)
          else np.asarray(ring_or_coords, dtype=float))[:-1]
    if reverse:
        xy = xy[::-1]
    count = len(xy)
    limit = threshold * threshold
    delta = np.roll(xy, -1, axis=0) - xy
    lengths = np.einsum('ij,ij->i', delta, delta)
    if not np.any(lengths < limit):
        return xy
    nxt = list(range(1, count+1))
    nxt[-1] = 0
    alive = [True]*count
    heap = [(d, i, nxt[i]) for i, d in enumerate(lengths) if d < limit]
    heapq.heapify(heap)
    while heap and count >= 3:
        _, a, b = heapq.heappop(heap)
        if not alive[a] or not alive[b] or nxt[a] != b:
            continue
        c = nxt[b]
        alive[b] = False
        count -= 1
        nxt[a] = c
        delta = xy[c] - xy[a]
        d = float(delta @ delta)
        if d < limit:
            heapq.heappush(heap, (d, a, c))
    return xy[alive]


def _polygon_has_short(poly, limit):
    for ring in (poly.exterior, *poly.interiors):
        d = np.diff(shapely.get_coordinates(ring), axis=0)
        if np.any(d[:, 0] * d[:, 0] + d[:, 1] * d[:, 1] < limit):
            return True
    return False


def contract(geometry, threshold):
    if threshold <= 0 or geometry.is_empty:
        return geometry
    gtype = geometry.geom_type
    if gtype == 'MultiPolygon':
        parts = [contract(g, threshold) for g in geometry.geoms]
        result = shapely.MultiPolygon([g for g in parts if not g.is_empty])
        if not result.is_valid:
            raise ValueError('删除短边会使多个铜区接触或交叠')
        return result
    if gtype != 'Polygon':
        raise ValueError('最短边长过滤需要有效的多边形')
    if not _polygon_has_short(geometry, threshold * threshold):
        return geometry
    rings = (geometry.exterior, *geometry.interiors)
    for reverse in (False, True):
        shell, *holes = [_ring(r, threshold, reverse) for r in rings]
        if len(shell) < 3:
            return shapely.Polygon()
        result = shapely.Polygon(shell, [r for r in holes if len(r) >= 3])
        if result.is_valid and not result.is_empty and result.area > 0:
            return result
    raise ValueError('删除短边无法形成有效轮廓')


def has_short(geometry, threshold):
    if threshold <= 0 or geometry.is_empty:
        return False
    limit = threshold * threshold
    if geometry.geom_type == 'Polygon':
        return _polygon_has_short(geometry, limit)
    for g in shapely.get_parts(geometry):
        if _polygon_has_short(g, limit):
            return True
    return False
