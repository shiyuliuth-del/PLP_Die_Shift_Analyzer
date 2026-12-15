"""Collapse vertex chains that are almost straight into one single edge.

GDS polygons frequently carry a vertex on a straight run, so a straight edge AC is
stored as AB + BC with the interior angle ABC only a fraction of a degree away from
180°.  Removing such vertices makes the exported DXF use one edge and never changes
the copper outline beyond the requested angular tolerance.
"""
import numpy as np
import shapely

# Anything wider than this is a real corner and is never touched.
LIMIT_DEGREES = 45.


def _dedupe(points):
    if len(points) < 2:
        return points
    keep = np.ones(len(points), bool)
    keep[1:] = np.any(points[1:] != points[:-1], axis=1)
    return points[keep]


def _deviation(points, closed):
    """Turn deviation from a straight run, in degrees, for each removable vertex."""
    if closed:
        current = points
        previous = np.roll(points, 1, axis=0)
        following = np.roll(points, -1, axis=0)
    else:
        current = points[1:-1]
        previous = points[:-2]
        following = points[2:]
    incoming = current - previous
    outgoing = following - current
    first = np.hypot(incoming[:, 0], incoming[:, 1])
    second = np.hypot(outgoing[:, 0], outgoing[:, 1])
    valid = (first > 0) & (second > 0)
    cosine = np.ones(len(current))
    if valid.any():
        cosine[valid] = (incoming[valid, 0] * outgoing[valid, 0] +
                         incoming[valid, 1] * outgoing[valid, 1]) / (first[valid] * second[valid])
    return np.degrees(np.arccos(np.clip(cosine, -1., 1.))), valid


def _reduce(points, tolerance, closed, passes=8):
    current = points
    for _ in range(passes):
        if closed and len(current) <= 3:
            break
        if not closed and len(current) <= 2:
            break
        deviation, valid = _deviation(current, closed)
        drop = valid & (deviation <= tolerance)
        if not drop.any():
            break
        if closed:
            # Never shrink a ring below a triangle.
            excess = int(drop.sum()) - (len(current) - 3)
            if excess > 0:
                ranking = np.argsort(np.where(drop, deviation, np.inf))
                drop = np.zeros(len(current), bool)
                drop[ranking[:excess]] = True
            current = current[~drop]
        else:
            keep = np.ones(len(current), bool)
            keep[1:-1] = ~drop
            current = current[keep]
    return current


def straighten_path(xy, tolerance_deg, *, closed=True):
    """Return the same path without vertices that only bend it by <= tolerance."""
    points = np.asarray(xy, dtype=float)
    if points.ndim != 2 or points.shape[1] != 2 or len(points) < 3 or not np.isfinite(points).all():
        return xy
    tolerance = float(tolerance_deg)
    if not 0. < tolerance <= LIMIT_DEGREES:
        return xy
    ring = bool(closed) and bool(np.array_equal(points[0], points[-1]))
    core = _dedupe(points[:-1] if ring else points)
    if len(core) < 3:
        return xy
    reduced = _reduce(core, tolerance, ring)
    if len(reduced) >= len(core) or len(reduced) < (3 if ring else 2):
        return xy
    reduced = _dedupe(reduced)
    if len(reduced) < (3 if ring else 2):
        return xy
    return np.vstack((reduced, reduced[:1])) if ring else reduced


def node_count(geometry):
    if geometry.is_empty:
        return 0
    return int(shapely.get_num_coordinates(geometry))


def straighten_polygon(polygon, tolerance_deg, *, preserve_rings=()):
    """Straighten every ring; keep the original whenever the result is not clean."""
    tolerance = float(tolerance_deg)
    if not 0. < tolerance <= LIMIT_DEGREES or polygon.is_empty:
        return polygon

    changed = False

    def ring(index, linear_ring):
        nonlocal changed
        orig = shapely.get_coordinates(linear_ring)
        if index in preserve_rings:
            return orig[:-1]
        reduced = straighten_path(orig, tolerance, closed=True)
        if len(reduced) != len(orig) or reduced is not orig:
            changed = True
        return np.asarray(reduced, dtype=float)[:-1]

    exterior = ring(0, polygon.exterior)
    holes = [ring(index, interior) for index, interior in enumerate(polygon.interiors, 1)]
    if not changed:
        return polygon
    if len(exterior) < 3 or any(len(hole) < 3 for hole in holes):
        return polygon
    candidate = shapely.Polygon(exterior, holes)
    if candidate.is_empty or not candidate.is_valid or candidate.area <= 0:
        return polygon
    return candidate


def straighten_groups(groups, tolerance_deg):
    """Straighten reconstructed ABC contour paths, keeping open chain endpoints."""
    tolerance = float(tolerance_deg)
    if not 0. < tolerance <= LIMIT_DEGREES:
        return list(groups), 0
    total = 0
    result = []
    for group in groups:
        paths = []
        for xy in group.paths:
            before = len(xy)
            fixed = straighten_path(xy, tolerance, closed=bool(group.closed))
            total += before - len(fixed)
            paths.append(fixed)
        result.append(group._replace(paths=type(group.paths)(paths)))
    return result, total
