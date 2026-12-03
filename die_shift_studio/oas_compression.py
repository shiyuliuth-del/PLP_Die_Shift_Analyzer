"""Reuse package-local geometry without changing copper on the OAS grid."""
from collections import Counter
import zlib

import numpy as np
import shapely
from shapely.geometry.polygon import orient

from .oas_stream import label_records, polygon_record, polygon_records, record_at, block_record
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
        residual.append(np.asarray(orient(part, sign=1).exterior.coords)[:-1].astype(np.int64))
    return np.asarray(orient(fixed, sign=1).exterior.coords)[:-1].astype(np.int64), residual


COMMON_CELL = 'G_COMMON'


class SharedGeometry:
    """Encode exact package-local records, reusing nominal encodings."""
    def __init__(self, nominal, static_layers, dbu):
        self.dbu = dbu
        self.static = {}
        self.nominal = {}
        for key, values in nominal.items():
            blobs = tuple(blob for blob in values if blob is not None)
            if key in static_layers:
                stats = {}
                records = tuple(polygon_records({key: blobs}, dbu, canonical=True, stats=stats))
                self.static[key] = blobs, records, stats.get('discarded_subgrid_fragments', 0)
            else:
                cached = self.nominal[key] = {}
                for blob in dict.fromkeys(blobs):
                    stats = {}
                    records = tuple(polygon_records({key: [blob]}, dbu, canonical=True, stats=stats))
                    cached[blob] = records, stats.get('discarded_subgrid_fragments', 0)

    def encode(self, layers, labels, fixed_parts, stats):
        records = []
        discarded = 0
        for key, blobs in sorted(layers.items()):
            cancel_check()
            static = self.static.get(key)
            if static is not None and tuple(blobs) == static[0]:
                records.extend(static[1])
                discarded += static[2]
                continue
            nominal = self.nominal.get(key, {})
            layer, datatype = map(int, key.split('/'))
            for i, blob in enumerate(blobs):
                cancel_check()
                candidate = fixed_parts.get((key, i))
                split = split_fixed_side(blob, candidate, self.dbu) if candidate is not None else None
                if split is not None:
                    fixed, remaining = split
                    records.extend(polygon_record(layer, datatype, ring, canonical=True)
                                   for ring in (fixed, *remaining))
                    continue
                cached = nominal.get(blob)
                if cached is None:
                    records.extend(polygon_records({key: [blob]}, self.dbu, canonical=True, stats=stats))
                else:
                    records.extend(cached[0])
                    discarded += cached[1]
        if discarded:
            stats['discarded_subgrid_fragments'] = stats.get('discarded_subgrid_fragments', 0) + discarded
        records.extend(label_records(labels, self.dbu))
        return tuple(records)


def set_indices(bits):
    if not bits:
        return ()
    data = bits.to_bytes((bits.bit_length() + 7) // 8, 'little')
    return np.flatnonzero(np.unpackbits(np.frombuffer(data, dtype=np.uint8), bitorder='little'))


class BatchGeometry:
    """Intersect records across every package, using disk for private output.

    A package stores a bitmap of its matches with the surviving candidates.
    If a later package lacks a record, earlier matches are expanded privately
    from the retained first-packet record, including the original multiplicity.
    """
    def __init__(self, db, dbu, create_cells):
        self.db = db
        self.dbu = dbu
        self.create_cells = create_cells
        self.reference = None
        self.reference_mask = 0
        self.previous_bitmap = (None, b'')
        self.lookup = {}
        self.common = 0
        db.execute('create table compressed_packages(name text primary key, body blob, matches blob)')

    def offset(self, x, y):
        if self.create_cells:
            return 0, 0
        return int(np.rint(x / self.dbu)), int(np.rint(y / self.dbu))

    def add(self, name, body, records, x, y):
        dx, dy = self.offset(x, y)
        if self.reference is None:
            self.reference = records
            for index, record in enumerate(records):
                if index % 256 == 0:
                    cancel_check()
                self.lookup.setdefault(record, []).append(index)
            self.reference_mask = self.common = (1 << len(records)) - 1
            matches = self.reference_mask
        elif records is self.reference or records == self.reference:
            matches = self.reference_mask
        elif not self.common:
            body += b''.join(record_at(record, dx, dy) for record in records)
            matches = 0
        else:
            private = bytearray(body)
            bitmap = bytearray((self.common.bit_length() + 7) // 8)
            for ordinal, (record, count) in enumerate(Counter(records).items()):
                if ordinal % 256 == 0:
                    cancel_check()
                ids = self.lookup.get(record, ())
                kept = min(count, len(ids))
                for index in ids[:kept]:
                    bitmap[index // 8] |= 1 << (index % 8)
                if count > kept:
                    private.extend(record_at(record, dx, dy) * (count - kept))
            body = bytes(private)
            matches = int.from_bytes(bitmap, 'little')
            for index in set_indices(self.common ^ matches):
                record = self.reference[index]
                ids = self.lookup[record]
                ids.pop()
                if not ids:
                    del self.lookup[record]
            self.common = matches
        previous, bitmap = self.previous_bitmap
        if previous != matches:
            length = (matches.bit_length() + 7) // 8
            bitmap = zlib.compress(matches.to_bytes(length, 'little'), 1) if matches else b''
            self.previous_bitmap = matches, bitmap
        self.db.execute('insert into compressed_packages values (?,?,?)',
                        (name, block_record(body) if len(body)>=64 else body, bitmap))

    def shared_body(self):
        return b''.join(record_at(self.reference[index]) for index in set_indices(self.common))

    def packages(self):
        rows = self.db.execute('select p.name,p.x,p.y,c.body,c.matches from packages p '
                               'join compressed_packages c using (name) order by p.name')
        for name, x, y, block, matches in rows:
            cancel_check()
            expanded = (int.from_bytes(zlib.decompress(matches), 'little') & ~self.common) if matches else 0
            dx, dy = self.offset(x, y)
            private = b''.join(record_at(self.reference[index], dx, dy) for index in set_indices(expanded))
            yield name, x, y, block, private
