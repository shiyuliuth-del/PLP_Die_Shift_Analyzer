"""Find unchanged fixed RDL by source identity and exact OAS material."""
import os
import zlib

import numpy as np
import shapely
from shapely.geometry.polygon import orient

from .gds_merge import filled_polygon
from .oas_stream import polygon_record, polygon_rings, record_at
from .resources import cancel_check


def source_records(layer, blob, dbu, stats):
    layer_id, datatype = map(int, layer.split('/'))
    rings = list(polygon_rings([blob], dbu, stats=stats))
    records = tuple(polygon_record(layer_id, datatype, ring) for ring in rings)
    if not rings:
        return records, None
    try:
        parts = [filled_polygon(ring, allow_winding=True) for ring in rings]
        area = parts[0] if len(parts) == 1 else shapely.MultiPolygon(parts)
        if not area.is_valid:
            return records, None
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


def clean_simple(geometry):
    """Reject self-intersecting, pinched, or non-integer split boundaries."""
    if geometry.is_empty or not geometry.is_valid or not integral(geometry):
        return False
    parts = (geometry,) if geometry.geom_type == 'Polygon' else shapely.get_parts(geometry)
    if not len(parts):
        return False
    for poly in parts:
        if poly.geom_type != 'Polygon' or poly.is_empty or poly.area <= 0:
            return False
        for ring in (poly.exterior, *poly.interiors):
            if not ring.is_simple:
                return False
            coords = ring.coords[:-1]
            if len(coords) < 3 or len(set(coords)) != len(coords):
                return False
    return True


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


def grid_bytes(layer, geometry, dx=0, dy=0, *, validated=False):
    if not validated and not clean_simple(geometry):
        raise ValueError('Fixed copper split is not a clean simple grid polygon')
    layer_id, datatype = map(int, layer.split('/'))
    result = bytearray()
    parts = (geometry,) if geometry.geom_type == 'Polygon' else shapely.get_parts(geometry)
    for poly in parts:
        if poly.is_empty:
            continue
        cancel_check()
        try:
            ring = lattice_outline(poly)
        except (ValueError, shapely.GEOSException):
            ring = None
        if ring is None:
            # Do not chop polygons into Delaunay triangles; keep original intact copper instead.
            raise ValueError('No clean lattice bridge for this hole')
        result.extend(record_at(polygon_record(layer_id, datatype, ring.astype(np.int64)), dx, dy))
    return bytes(result)


def inscribed(geometry):
    """Accept only clean integer-grid common boundaries; never create staircase or buffer slivers."""
    if geometry.is_empty:
        return geometry
    if clean_simple(geometry):
        return geometry
    snapped = polygonal(shapely.set_precision(geometry, 1.))
    if not snapped.is_empty and geometry.covers(snapped) and clean_simple(snapped):
        return snapped
    return shapely.Polygon()


def lattice_chains(common):
    """Close unchanged integer boundary runs with a chord inside the copper."""
    for polygon in shapely.get_parts(common):
        points = np.asarray(polygon.exterior.coords)[:-1]
        integer = np.all(points == np.rint(points), axis=1)
        if integer.all():
            continue
        start = (np.flatnonzero(~integer)[0] + 1) % len(points)
        points = np.roll(points, -start, axis=0)
        runs = np.split(points, np.flatnonzero(~np.roll(integer, -start)) + 1)
        for run in sorted(runs, key=len, reverse=True):
            vertices = run[:-1]
            if len(vertices) < 8:
                break
            candidate = shapely.Polygon(vertices)
            try:
                if clean_simple(candidate) and common.covers(candidate):
                    yield candidate
                    break
            except shapely.GEOSException:
                continue


def boundary_blocks(overlap):
    """Try a single connected region or a large unrounded boundary chain."""
    parts = shapely.get_parts(overlap)
    if len(parts) == 1 and clean_simple(overlap):
        yield overlap
    elif len(parts) > 1:
        largest = max(parts, key=lambda part: part.area)
        if clean_simple(largest):
            yield largest
    yield from lattice_chains(overlap)


def _ring_area2(ring):
    """Exact arbitrary-precision integer 2*area of a verified-integral LinearRing."""
    coords = ring.coords[:-1]
    n = len(coords)
    if n < 3:
        return 0
    x0 = int(round(coords[0][0]))
    y0 = int(round(coords[0][1]))
    pts = [(int(round(px)) - x0, int(round(py)) - y0) for px, py in coords]
    total = 0
    for i in range(n):
        ax, ay = pts[i]
        bx, by = pts[(i + 1) % n]
        total += ax * by - ay * bx
    return abs(total)


def _exact_area2(geometry):
    """Exact arbitrary-precision integer 2*area of a valid integral Polygon/MultiPolygon."""
    parts = (geometry,) if geometry.geom_type == 'Polygon' else shapely.get_parts(geometry)
    total = 0
    for poly in parts:
        if poly.is_empty or poly.geom_type != 'Polygon':
            continue
        a = _ring_area2(poly.exterior)
        for hole in poly.interiors:
            a -= _ring_area2(hole)
        total += a
    return total


def boundary_remainder(actual, common, *, common_boundary=None):
    """Require a substantial outer-edge split and exact grid reassembly."""
    actual_area = actual.area
    common_area = common.area
    if abs(actual_area - common_area) <= max(1.0, actual_area * 1e-12) and actual.equals(common):
        return shapely.Polygon()
    if common_area < actual_area / 4:
        raise ValueError('Public copper is too small or outside the original')
    shapely.prepare(actual)
    if not actual.covers(common):
        raise ValueError('Public copper is too small or outside the original')
    original_parts = (actual,) if actual.geom_type == 'Polygon' else shapely.get_parts(actual)
    outline = original_parts[0].exterior if len(original_parts) == 1 else shapely.union_all([part.exterior for part in original_parts])
    cb = common.boundary if common_boundary is None else common_boundary
    if not shapely.intersection(outline, cb).length:
        raise ValueError('Public copper must share an original boundary edge')
    residual = polygonal(actual.difference(common))
    if not clean_simple(residual):
        raise ValueError('Common copper split produced non-simple or non-grid residual')
    remainder_parts = (residual,) if residual.geom_type == 'Polygon' else shapely.get_parts(residual)
    if (len(remainder_parts) > len(original_parts)
            or sum(len(part.interiors) for part in remainder_parts) >
               sum(len(part.interiors) for part in original_parts)):
        raise ValueError('Public copper would add a cutout or fragment')
    # For valid regular integer-grid polygons with common ⊆ actual, verifying
    # residual ⊆ actual, disjoint interiors ('F********'), and exact integer
    # 2*area sum (immune to float64 ULP loss on >=2^53 DBU^2 planes) is
    # mathematically equivalent to union(common)==actual & intersection.area==0.
    if (not actual.covers(residual)
            or not shapely.relate_pattern(residual, common, 'F********')
            or _exact_area2(residual) + _exact_area2(common) != _exact_area2(actual)):
        raise ValueError('Common copper split changed the original shape')
    return residual


def remainder(layer, actual, common, dx, dy, *, common_boundary=None):
    residual = boundary_remainder(actual, common, common_boundary=common_boundary)
    return b'' if residual.is_empty else grid_bytes(layer, residual, dx, dy, validated=True)


def _evaluate_candidate_split(layer, common, body, rows, offset):
    """Pure GEOS + zlib split evaluation for one fixed-RDL source (thread-safe)."""
    gain = -len(zlib.compress(body, 1))
    shapely.prepare(common)
    common_boundary = common.boundary
    previous = None
    residual = b''
    saving = 0
    results = []
    try:
        for package, x, y, blob, original in rows:
            cancel_check()
            dx, dy = offset(x, y)
            key = blob, original, dx, dy
            if key != previous:
                actual = shapely.from_wkb(zlib.decompress(blob))
                residual = remainder(layer, actual, common, dx, dy, common_boundary=common_boundary)
                raw = zlib.decompress(original)
                saving = len(zlib.compress(raw, 1)) - (len(zlib.compress(residual, 1)) if residual else 0)
                previous = key
            if saving <= 0:
                return None
            gain += saving
            results.append((package, residual))
        return results if gain > 0 else None
    except (ValueError, shapely.GEOSException):
        return None


class FixedCopper:
    """Maintain per-source geometric intersections and spool packages to disk."""
    def __init__(self, db):
        self.db = db
        self.common = None
        self.previous = {}
        self.seen = {}
        self.has_rows = False
        db.execute('create table fixed_copper(package text, layer text, source text, grid blob, original blob, '
                   'primary key(package,layer,source)) without rowid')
        db.execute('create index fixed_by_source on fixed_copper(layer,source,package)')
        db.execute('create temp table fixed_residual(package text, layer text, source text, body blob, '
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
            self.common = {}
            for ref, blob in current.items():
                if not blob:
                    continue
                geom = shapely.from_wkb(blob)
                if not geom.is_empty:
                    self.common[ref] = geom
                    self.previous[ref] = blob
                    self.seen[ref] = {blob}
            return
        for ref, common in list(self.common.items()):
            cancel_check()
            blob = current.get(ref)
            try:
                # Missing copper (including a failed route) cannot be restored
                # through G_COMMON. Keep different source IDs independent.
                if not blob:
                    del self.common[ref]
                elif blob == self.previous[ref]:
                    continue
                elif blob in self.seen.get(ref, ()):
                    self.previous[ref] = blob
                    continue
                else:
                    self.previous[ref] = blob
                    seen_set = self.seen.get(ref)
                    if seen_set is not None and len(seen_set) < 64:
                        seen_set.add(blob)
                    actual = shapely.from_wkb(blob)
                    if actual.is_empty:
                        del self.common[ref]
                    elif not actual.covers(common):
                        overlap = polygonal(common.intersection(actual))
                        if overlap.is_empty:
                            del self.common[ref]
                        else:
                            self.common[ref] = overlap
            except shapely.GEOSException:
                del self.common[ref]
            if ref not in self.common:
                self.previous.pop(ref, None)
                self.seen.pop(ref, None)

    def try_split(self, ref, geometry, body, offset):
        """Store the checked residuals once, and roll back an unsafe candidate."""
        layer, source = ref
        self.db.execute('savepoint fixed_split')
        accepted = False
        gain = -len(zlib.compress(body,1))
        shapely.prepare(geometry)
        common_boundary = geometry.boundary
        previous = None
        try:
            rows = self.db.execute('select p.name,p.x,p.y,c.grid,c.original from packages p join fixed_copper c '
                                   'on p.name=c.package where c.layer=? and c.source=? order by c.grid,p.name', ref)
            for package, x, y, blob, original in rows:
                cancel_check()
                dx, dy = offset(x, y)
                key = blob, original, dx, dy
                if key != previous:
                    actual = shapely.from_wkb(zlib.decompress(blob))
                    residual = remainder(layer, actual, geometry, dx, dy, common_boundary=common_boundary)
                    raw = zlib.decompress(original)
                    saving = len(zlib.compress(raw,1)) - (len(zlib.compress(residual,1)) if residual else 0)

                    previous = key
                if saving <= 0:
                    return False
                gain += saving
                self.db.execute('insert into fixed_residual values(?,?,?,?)', (package,layer,source,residual))
            accepted = gain > 0
            return accepted
        except (ValueError, shapely.GEOSException):
            return False
        finally:
            if not accepted:
                self.db.execute('rollback to fixed_split')
            self.db.execute('release fixed_split')

    def shared(self, offset, dx=0, dy=0):
        self.db.execute('delete from fixed_residual')
        items = sorted((self.common or {}).items())
        if not items:
            return b''
        from .resources import effective_resource_quota
        quota_w = effective_resource_quota().max_threads
        default_workers = min(4, max(1, (os.cpu_count() or 1) // 2))
        workers = max(1, min(default_workers, quota_w)) if quota_w else default_workers
        pkg_count = self.db.execute('select count(*) from packages').fetchone()[0]
        if workers < 2 or len(items) < 6 or pkg_count > 2000:
            records = bytearray()
            for ref, common in items:
                cancel_check()
                for geometry in boundary_blocks(common):
                    try:
                        body = grid_bytes(ref[0], geometry, dx, dy)
                    except (ValueError, shapely.GEOSException):
                        continue
                    if self.try_split(ref, geometry, body, offset):
                        records.extend(body)
                        break
            return bytes(records)
        # Parallelize independent per-source GEOS/zlib split checks in bounded waves
        # while keeping all SQLite reads and writes strictly on the owning thread.
        from concurrent.futures import ThreadPoolExecutor
        from .resources import _local, budget_scope, cancellation_scope
        cancel_event = getattr(_local, 'cancel', None)
        budget_fn = getattr(_local, 'budget_check', None)

        def eval_source(ref, common, rows):
            with cancellation_scope(cancel_event), budget_scope(budget_fn):
                for geometry in boundary_blocks(common):
                    try:
                        body = grid_bytes(ref[0], geometry, dx, dy)
                    except (ValueError, shapely.GEOSException):
                        continue
                    res = _evaluate_candidate_split(ref[0], geometry, body, rows, offset)
                    if res is not None:
                        return body, res
                return None

        records = bytearray()
        wave = workers * 2
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='oas-fixed') as pool:
            for start in range(0, len(items), wave):
                cancel_check()
                batch = items[start:start + wave]
                futures = []
                for ref, common in batch:
                    rows = self.db.execute(
                        'select p.name,p.x,p.y,c.grid,c.original from packages p join fixed_copper c '
                        'on p.name=c.package where c.layer=? and c.source=? order by c.grid,p.name', ref
                    ).fetchall()
                    futures.append((ref, pool.submit(eval_source, ref, common, rows)))
                for (layer, source), fut in futures:
                    outcome = fut.result()
                    if outcome is not None:
                        body, residuals = outcome
                        records.extend(body)
                        self.db.executemany(
                            'insert into fixed_residual values(?,?,?,?)',
                            ((package, layer, source, res) for package, res in residuals),
                        )
        return bytes(records)

    def private(self, name):
        if not self.has_rows:
            return
        rows = self.db.execute('select c.original,r.body from fixed_copper c left join fixed_residual r '
                               'using (package,layer,source) where c.package=?', (name,))
        for original, body in rows:
            cancel_check()
            yield zlib.decompress(original) if body is None else body
