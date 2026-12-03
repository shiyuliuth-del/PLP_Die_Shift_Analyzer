"""Recognize only complete, well-sampled circular DXF outlines."""
import numpy as np
import shapely

MIN_VERTICES = 12
RADIAL_TOLERANCE = 1.e-3


def circle(vertices):
    xy = np.asarray(vertices, dtype=float)
    if len(xy) < MIN_VERTICES:
        return None
    # Use local coordinates even on drawings whose origin is far from the pad.
    origin = xy.mean(axis=0)
    local = xy - origin
    squared = np.einsum('ij,ij->i', local, local)
    r0 = np.sqrt(squared)
    mean = r0.mean()
    if mean <= 0. or np.ptp(r0) > .1 * mean:
        return None
    # Solve the centred circle equation. Dense sampling on one side no
    # longer biases the centre toward that side.
    offset = np.linalg.lstsq(2. * local, squared - squared.mean(), rcond=None)[0]
    local -= offset
    radial = np.hypot(local[:, 0], local[:, 1])
    radius = float(radial.mean())
    if radius <= 0. or np.ptp(radial) > radius * RADIAL_TOLERANCE:
        return None
    angles = np.arctan2(local[:, 1], local[:, 0])
    delta = np.diff(angles, append=angles[0])
    delta = (delta + np.pi) % (2. * np.pi) - np.pi
    gaps = np.abs(delta)
    step = 2. * np.pi / len(xy)
    # A missing sector closed by a straight chord is still concyclic. Require
    # the complete near-regular sampling, in forward or reverse ring order.
    if gaps.min() < .5 * step or gaps.max() > 1.5 * step:
        return None
    if not (np.all(delta > 0.) or np.all(delta < 0.)) or not np.isclose(gaps.sum(), 2. * np.pi):
        return None
    cx, cy = origin + offset
    return float(cx), float(cy), radius


def arc_loops(polygon, rings):
    arcs = [circle(xy) for xy in rings]
    if len(rings) == 1 or not any(arcs):
        return tuple(arcs)
    boundaries = [polygon.exterior, *polygon.interiors]
    offsets = []
    for bound, xy, arc in zip(boundaries, rings, arcs):
        if arc is None:
            offsets.append(0.)
        else:
            x, y, radius = arc
            error = max(radius - bound.distance(shapely.Point(x, y)),
                        np.hypot(xy[:, 0] - x, xy[:, 1] - y).max() - radius)
            offsets.append(error)
    # If replacing the chords might make two loops touch, retain both
    # authored boundaries. This also protects very thin annular copper.
    for i, arc in enumerate(arcs):
        if arc is None:
            continue
        for j, boundary in enumerate(boundaries):
            if i != j and boundaries[i].distance(boundary) <= offsets[i] + offsets[j]:
                arcs[i] = arcs[j] = None
    return tuple(arcs)
