"""Reuse package-local geometry without changing copper on the OAS grid."""
import hashlib

import numpy as np
import shapely

from .oas_stream import grid_polygon, placement, polygons, text_records
from .resources import cancel_check


def split_fixed_side(blob, fixed_blob, dbu):
    """Accept a partition only when it preserves the existing integer outline.

    A fractional cut, rounded gap, invalid polygon or hole needing a winding
    bridge is left in the original output. This never inserts a nominal shape
    that the final reconstruction or partial-output policy removed.
    """
    actual = shapely.from_wkb(blob)
    fixed = shapely.from_wkb(fixed_blob)
    if any(g.geom_type != 'Polygon' or g.is_empty or g.interiors or not g.is_valid
           for g in (actual, fixed)):
        return None
    actual, fixed = [shapely.transform(g, lambda xy: np.rint(xy / dbu)) for g in (actual, fixed)]
    if any(not g.is_valid or g.area == 0 or max(map(abs, g.bounds)) > 2**52 for g in (actual, fixed)):
        return None
    try:
        if not actual.covers(fixed):
            return None
        remainder = actual.difference(fixed)
        if not actual.equals(fixed.union(remainder)) or fixed.intersection(remainder).area:
            return None
    except shapely.GEOSException:
        return None
    residual = []
    for part in shapely.get_parts(remainder):
        if part.is_empty:
            continue
        if part.geom_type != 'Polygon' or part.interiors or not part.is_valid:
            return None
        xy = np.asarray(part.exterior.coords)[:-1]
        if not np.array_equal(xy, np.rint(xy)):
            return None
        residual.append(xy.astype(np.int64))
    return np.asarray(fixed.normalize().exterior.coords)[:-1].astype(np.int64), residual


class SharedGeometry:
    def __init__(self, nominal, static_layers, dbu):
        self.dbu = dbu
        self.static_layers = static_layers
        self.nominal = {key: frozenset(blob for blob in blobs if blob is not None)
                        for key, blobs in nominal.items() if key not in static_layers}
        self.static_source = {key: tuple(blob for blob in blobs if blob is not None)
                              for key, blobs in nominal.items() if key in static_layers}
        self.static_stats = {}
        self.static_body = polygons(self.static_source, dbu, stats=self.static_stats)

    def encode(self, layers, labels, fixed_parts, offset, stats):
        cells, body = [], bytearray()
        xy_offset = np.rint(np.asarray(offset) / self.dbu)
        if not np.isfinite(xy_offset).all() or np.max(abs(xy_offset), initial=0) > 2**52:
            raise ValueError('Placement coordinates outside safe range')
        shift = xy_offset.astype(np.int64)

        def share(prefix, records):
            if records:
                name = prefix + hashlib.sha256(records).hexdigest()
                cells.append((name, records))
                body.extend(placement(name, offset, dbu=self.dbu))

        static = {key: tuple(blobs) for key, blobs in layers.items() if key in self.static_layers}
        if static == self.static_source:
            static_body = self.static_body
            for key, count in self.static_stats.items():
                stats[key] = stats.get(key, 0) + count
        else:
            static_body = polygons(static, self.dbu, stats=stats)
        share('G_STATIC_', static_body + text_records(labels, self.dbu))

        for key, blobs in sorted(layers.items()):
            if key in self.static_layers:
                continue
            stationary, direct = [], []
            nominal = self.nominal.get(key, ())
            layer, datatype = map(int, key.split('/'))
            for i, blob in enumerate(blobs):
                cancel_check()
                if blob in nominal:
                    stationary.append(blob)
                    continue
                candidate = fixed_parts.get((key, i))
                split = split_fixed_side(blob, candidate, self.dbu) if candidate is not None else None
                if split is None:
                    direct.append(blob)
                    continue
                fixed, remaining = split
                # A cut is shared independently of neighboring routes. A
                # changed or missing trace must not invalidate another cut.
                share('G_FIXED_', grid_polygon(layer, datatype, fixed))
                for ring in remaining:
                    xy = ring + shift
                    if np.max(abs(xy), initial=0) > 2**52:
                        raise ValueError('Polygon coordinates outside safe range')
                    body.extend(grid_polygon(layer, datatype, xy))
            share('G_FIXED_', polygons({key: stationary}, self.dbu, stats=stats))
            body.extend(polygons({key: direct}, self.dbu, offset=offset, stats=stats))
        return cells, bytes(body)
