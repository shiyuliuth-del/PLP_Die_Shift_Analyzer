"""Find unchanged fixed RDL by source identity and exact OAS material."""
import zlib

import numpy as np
import shapely
from shapely.geometry.polygon import orient

from .gds_merge import filled_polygon
from .oas_stream import polygon_record, polygon_rings, record_at
from .resources import cancel_check


class UnsafeFixedCopper(Exception):
    """A proposed source split could not be represented on this OAS grid."""


def source_records(layer, blob, dbu, stats):
    layer_id, datatype = map(int, layer.split('/'))
    rings = list(polygon_rings([blob], dbu, stats=stats))
    records = tuple(polygon_record(layer_id, datatype, ring) for ring in rings)
    if not rings:
        return records, None
    try:
        parts = [filled_polygon(ring, allow_winding=True) for ring in rings]
        area = parts[0] if len(parts) == 1 else shapely.MultiPolygon(parts)
        if area.is_valid:
            return records, area
    except (ValueError, shapely.GEOSException):
        pass  # Use the original encoded records if quantized rings cannot be split.
    return records, None


def polygonal(geometry):
    if geometry.geom_type in ('Polygon', 'MultiPolygon'):
        return geometry
    return shapely.union_all([polygonal(part) for part in geometry.geoms]) if hasattr(geometry, 'geoms') else shapely.Polygon()


def integral(geometry):
    xy = shapely.get_coordinates(geometry)
    return np.array_equal(xy, np.rint(xy))


def lattice_outline(poly):
    """Bridge holes using existing lattice vertices, never a rounded edge point."""
    poly = orient(poly, sign=1)
    outline = np.asarray(poly.exterior.coords)[:-1]
    for hole in sorted(poly.interiors, key=lambda ring:ring.distance(poly.exterior)):
        cancel_check()
        inside = np.asarray(hole.coords)[:-1]
        line = shapely.LineString(np.vstack((outline, outline[0])))
        near_inside, near_outline = np.asarray(shapely.shortest_line(hole, line).coords)
        a = np.argsort(np.sum((inside-near_inside)**2,axis=1), kind='stable')[:12]
        b = np.argsort(np.sum((outline-near_outline)**2,axis=1), kind='stable')[:12]
        ai, bi = (g.reshape(-1) for g in np.meshgrid(a,b))
        pairs = np.stack((inside[ai],outline[bi]),axis=1)
        lengths = np.sum((pairs[:,0]-pairs[:,1])**2,axis=1)
        order = np.argsort(lengths,kind='stable')
        valid = order[shapely.covers(poly,shapely.linestrings(pairs[order]))]
        if not len(valid):
            return None
        i, j = ai[valid[0]], bi[valid[0]]
        ring = np.roll(inside,-i,axis=0)
        outline = np.vstack((outline[:j+1],ring,ring[0],outline[j:]))
    if not poly.interiors or filled_polygon(outline,allow_winding=True).equals(poly):
        return outline
    return None


def grid_bytes(layer, geometry, dx=0, dy=0):
    if not geometry.is_valid or not integral(geometry):
        raise ValueError('Fixed copper split is not on the output grid')
    layer_id, datatype = map(int, layer.split('/'))
    result = bytearray()
    for poly in shapely.get_parts(geometry):
        if poly.is_empty:
            continue
        cancel_check()
        try:
            ring = lattice_outline(poly)
        except (ValueError, shapely.GEOSException):
            ring = None
        if ring is not None:
            rings = (ring,)
        else:
            # A hole bridge to an edge can introduce a fractional point. A
            # constrained triangulation uses the actual integer vertices.
            triangulate = getattr(shapely, 'constrained_delaunay_triangles', None)
            if triangulate is None:
                raise ValueError('No exact lattice decomposition for this hole')
            pieces = shapely.get_parts(triangulate(poly))
            if not shapely.union_all(pieces).equals(poly) or not all(integral(p) for p in pieces):
                raise ValueError('Triangle decomposition changed fixed copper')
            rings = (np.asarray(p.exterior.coords)[:-1] for p in pieces)
        for points in rings:
            result.extend(record_at(polygon_record(layer_id, datatype, points.astype(np.int64)), dx, dy))
    return bytes(result)


def lattice_faces(poly):
    """Keep exact boundary chains and trim only faces with fractional vertices."""
    triangulate = getattr(shapely, 'constrained_delaunay_triangles', None)
    if triangulate is None:
        return None
    faces = shapely.get_parts(triangulate(poly))
    if not len(faces):
        return None
    vertices = shapely.get_coordinates(faces).reshape(-1,4,2)[:,:3,:].copy()
    changed = np.any(vertices != np.rint(vertices), axis=(1,2))
    kept = list(faces[~changed])
    offsets = np.array([[0,0],[0,1],[1,0],[1,1]])
    for face, points in zip(faces[changed],vertices[changed]):
        cancel_check()
        for i in np.flatnonzero(np.any(points != np.rint(points),axis=1)):
            neighbours = np.floor(points[i]) + offsets
            choices = neighbours[shapely.covers(face,shapely.points(neighbours))]
            if not len(choices):
                break
            points[i] = choices[np.argmin(np.sum((choices-points[i])**2,axis=1))]
        else:
            patch = shapely.Polygon(points)
            if patch.is_valid and patch.area and face.covers(patch):
                kept.append(patch)
    exact = polygonal(shapely.union_all(kept))
    return exact if not exact.is_empty and exact.is_valid and integral(exact) and poly.covers(exact) else None


def inscribed(geometry):
    """Round a common boundary only toward known common material."""
    if geometry.is_empty or integral(geometry):
        return geometry
    snapped = shapely.set_precision(geometry, 1.)
    if geometry.covers(snapped):
        return snapped
    # First keep the integer boundary vertices and move only fractional
    # intersections. This avoids a DBU-wide remainder around entire contacts.
    parts = []
    for poly in shapely.get_parts(geometry):
        rings = []
        for ring in (poly.exterior, *poly.interiors):
            points = np.asarray(ring.coords)[:-1].copy()
            for i in np.flatnonzero(np.any(points != np.rint(points), axis=1)):
                base = np.floor(points[i])
                options = base + np.array([[0, 0], [0, 1], [1, 0], [1, 1]])
                segments = shapely.linestrings(np.stack((
                    np.repeat(points[i-1][None,:],len(options),axis=0), options,
                    np.repeat(points[(i+1)%len(points)][None,:],len(options),axis=0)),axis=1))
                inside = np.flatnonzero(shapely.covers(poly, segments))
                if len(inside):
                    choice = inside[np.argmin(np.sum((options[inside]-points[i])**2, axis=1))]
                    points[i] = options[choice]
                else:
                    break
            rings.append(points)
        exact = shapely.Polygon(rings[0], rings[1:])
        if exact.is_valid and integral(exact) and poly.covers(exact):
            parts.append(exact)
            continue
        faces = lattice_faces(poly)
        if faces is not None:
            parts.append(faces)
            continue
        # A one-DBU clearance covers rounding error if the local snap cannot
        # retain a valid topology. The inset residue stays with the instance.
        inset = shapely.set_precision(poly.buffer(-1., join_style=2), 1.)
        if not inset.is_empty and poly.covers(inset):
            parts.append(inset)
    return shapely.union_all(parts)


class FixedCopper:
    """Maintain per-source geometric intersections and spool packages to disk."""
    def __init__(self, db):
        self.db = db
        self.common = None
        self.has_rows = False
        db.execute('create table fixed_copper(package text, layer text, source text, grid blob, original blob, '
                   'primary key(package,layer,source)) without rowid')

    def add(self, name, fixed, dx, dy):
        current = {}
        self.has_rows |= bool(fixed)
        for layer, source, blob, records in fixed:
            cancel_check()
            current[layer, source] = blob
            direct = b''.join(record_at(record, dx, dy) for record in records)
            self.db.execute('insert into fixed_copper values(?,?,?,?,?)',
                            (name, layer, source, zlib.compress(blob,1), zlib.compress(direct,1)))
        if self.common is None:
            self.common = {ref: shapely.from_wkb(blob) for ref, blob in current.items()}
            return
        for ref, common in list(self.common.items()):
            cancel_check()
            blob = current.get(ref)
            try:
                # Missing copper (including a failed route) cannot be restored
                # through G_COMMON. Keep different source IDs independent.
                if blob is None:
                    del self.common[ref]
                else:
                    actual = shapely.from_wkb(blob)
                    if not actual.covers(common):
                        overlap = polygonal(common.intersection(actual))
                        if overlap.is_empty:
                            del self.common[ref]
                        else:
                            self.common[ref] = overlap
            except shapely.GEOSException:
                del self.common[ref]

    def shared(self, excluded):
        selected = {}
        records = bytearray()
        for ref, common in sorted((self.common or {}).items()):
            cancel_check()
            if ref in excluded:
                continue
            try:
                geometry = inscribed(common)
                body = grid_bytes(ref[0], geometry)
            except (ValueError, shapely.GEOSException):
                continue
            if body:
                selected[ref] = geometry
                records.extend(body)
        return selected, bytes(records)

    def private(self, name, shared, dx, dy):
        if not self.has_rows:
            return
        rows = self.db.execute('select layer,source,grid,original from fixed_copper where package=?', (name,))
        for layer, source, blob, original in rows:
            cancel_check()
            ref = (layer, source)
            common = shared.get(ref)
            if common is None:
                yield zlib.decompress(original)
                continue
            actual = shapely.from_wkb(zlib.decompress(blob))
            try:
                if actual.equals(common):
                    continue
                if not actual.covers(common):
                    raise ValueError('Common copper extends beyond the actual pose')
                residual = polygonal(actual.difference(common))
                if not residual.union(common).equals(actual) or residual.intersection(common).area:
                    raise ValueError('Common copper split changed the original shape')
                yield grid_bytes(layer, residual, dx, dy)
            except (ValueError, shapely.GEOSException) as exc:
                raise UnsafeFixedCopper(ref) from exc
