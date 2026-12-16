"""Reuse package-local geometry without changing copper on the OAS grid."""
from collections import Counter
import json
import zlib

import numpy as np

from .oas_stream import label_records, polygon_records, record_at
from .oas_fixed_copper import FixedCopper, source_records
from .resources import cancel_check


COMMON_CELL = 'G_COMMON'


class SharedGeometry:
    """Encode exact package-local records, reusing nominal and repeated blob encodings."""
    _DYNAMIC_CACHE_LIMIT = 16384

    def __init__(self, nominal, static_layers, dbu):
        import threading
        self.dbu = dbu
        self.static = {}
        self.nominal = {}
        self._dyn_cache = {}
        self._dyn_lock = threading.Lock()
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

    def encode(self, layers, labels, stats, fixed_sources):
        records = []
        copper = []
        discarded = 0
        sources = Counter((key, source) for (key, _), source in fixed_sources.items())
        dyn = self._dyn_cache
        for key, blobs in sorted(layers.items()):
            cancel_check()
            static = self.static.get(key)
            if static is not None and tuple(blobs) == static[0]:
                records.extend(static[1])
                discarded += static[2]
                continue
            nominal = self.nominal.get(key, {})
            # Batch contiguous uncached blobs so polygon_rings vectorizes shapely C++ checks!
            pending_uncached = []

            def flush_uncached():
                nonlocal discarded, dyn
                if not pending_uncached:
                    return
                if len(pending_uncached) == 1:
                    blob_single = pending_uncached[0]
                    st_local = {}
                    recs_single = tuple(polygon_records({key: [blob_single]}, self.dbu, canonical=True, stats=st_local))
                    disc_single = st_local.get('discarded_subgrid_fragments', 0)
                    records.extend(recs_single)
                    discarded += disc_single
                    with self._dyn_lock:
                        if len(self._dyn_cache) >= self._DYNAMIC_CACHE_LIMIT:
                            self._dyn_cache = {}
                        self._dyn_cache[(key, blob_single)] = (recs_single, disc_single)
                        dyn = self._dyn_cache
                else:
                    # Check if blobs repeat across packages (only cache if we can map 1-to-1 or batch-encode directly)
                    st_local = {}
                    recs_batch = tuple(polygon_records({key: pending_uncached}, self.dbu, canonical=True, stats=st_local))
                    records.extend(recs_batch)
                    discarded += st_local.get('discarded_subgrid_fragments', 0)
                    if len(pending_uncached) <= 512 and len(recs_batch) == len(pending_uncached) and not st_local:
                        with self._dyn_lock:
                            if len(self._dyn_cache) + len(pending_uncached) >= self._DYNAMIC_CACHE_LIMIT:
                                self._dyn_cache = {}
                            for b_item, r_item in zip(pending_uncached, recs_batch):
                                self._dyn_cache[(key, b_item)] = ((r_item,), 0)
                            dyn = self._dyn_cache
                pending_uncached.clear()

            for i, blob in enumerate(blobs):
                if i % 64 == 0:
                    cancel_check()
                source = fixed_sources.get((key, i))
                if source is not None and sources[key, source] == 1:
                    flush_uncached()
                    direct, geometry = source_records(key, blob, self.dbu, stats)
                    if geometry is None:
                        records.extend(direct)
                    else:
                        copper.append((key, ','.join(map(str, source)), geometry.wkb, direct))
                    continue
                cached = nominal.get(blob)
                if cached is None:
                    cached = dyn.get((key, blob))
                if cached is None:
                    pending_uncached.append(blob)
                else:
                    flush_uncached()
                    records.extend(cached[0])
                    discarded += cached[1]
            flush_uncached()
        if discarded:
            stats['discarded_subgrid_fragments'] = stats.get('discarded_subgrid_fragments', 0) + discarded
        records.extend(label_records(labels, self.dbu))
        return tuple(records), tuple(copper)

    def encode_private(self, layers, stats):
        """Encode private layers (e.g. unshared fixed RDL) using the same batched/LRU WKB cache."""
        records = []
        discarded = 0
        dyn = self._dyn_cache
        for key, blobs in sorted(layers.items()):
            cancel_check()
            nominal = self.nominal.get(key, {})
            pending_uncached = []

            def flush_uncached():
                nonlocal discarded, dyn
                if not pending_uncached:
                    return
                if len(pending_uncached) == 1:
                    blob_single = pending_uncached[0]
                    st_local = {}
                    recs_single = tuple(polygon_records({key: [blob_single]}, self.dbu, canonical=False, stats=st_local))
                    disc_single = st_local.get('discarded_subgrid_fragments', 0)
                    records.extend(recs_single)
                    discarded += disc_single
                    with self._dyn_lock:
                        if len(self._dyn_cache) >= self._DYNAMIC_CACHE_LIMIT:
                            self._dyn_cache = {}
                        self._dyn_cache[(key, blob_single)] = (recs_single, disc_single)
                        dyn = self._dyn_cache
                else:
                    st_local = {}
                    recs_batch = tuple(polygon_records({key: pending_uncached}, self.dbu, canonical=False, stats=st_local))
                    records.extend(recs_batch)
                    discarded += st_local.get('discarded_subgrid_fragments', 0)
                    if len(pending_uncached) <= 512 and len(recs_batch) == len(pending_uncached) and not st_local:
                        with self._dyn_lock:
                            if len(self._dyn_cache) + len(pending_uncached) >= self._DYNAMIC_CACHE_LIMIT:
                                self._dyn_cache = {}
                            for b_item, r_item in zip(pending_uncached, recs_batch):
                                self._dyn_cache[(key, b_item)] = ((r_item,), 0)
                            dyn = self._dyn_cache
                pending_uncached.clear()

            for i, blob in enumerate(blobs):
                if i % 64 == 0:
                    cancel_check()
                cached = nominal.get(blob)
                if cached is None:
                    cached = dyn.get((key, blob))
                if cached is None:
                    pending_uncached.append(blob)
                else:
                    flush_uncached()
                    records.extend(cached[0])
                    discarded += cached[1]
            flush_uncached()
        if discarded:
            stats['discarded_subgrid_fragments'] = stats.get('discarded_subgrid_fragments', 0) + discarded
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
        db.execute('create table compressed_packages(name text primary key, body blob, matches blob, die_placements text)')
        self.fixed = FixedCopper(db)

    def offset(self, x, y):
        if self.create_cells:
            return 0, 0
        return int(np.rint(x / self.dbu)), int(np.rint(y / self.dbu))

    def add(self, name, body, records, fixed, x, y, die_placements=()):
        dx, dy = self.offset(x, y)
        self.fixed.add(name, fixed, dx, dy)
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
        dp_text = json.dumps(die_placements, separators=(',', ':')) if die_placements else ''
        self.db.execute('insert into compressed_packages values (?,?,?,?)',
                        (name, body, bitmap, dp_text))

    def shared_body(self, origin, *, share_fixed=True):
        dx, dy = (-int(coordinate) for coordinate in origin)
        copper = self.fixed.shared(self.offset, dx, dy) if share_fixed else b''
        self.fixed_shared = bool(copper)
        if not share_fixed:
            self.db.execute('delete from fixed_residual')
        return b''.join(record_at(self.reference[index], dx, dy)
                        for index in set_indices(self.common))+copper

    def packages(self):
        rows = self.db.execute('select p.name,p.x,p.y,c.body,c.matches,c.die_placements from packages p '
                               'join compressed_packages c using (name) order by p.name')
        prev_raw = None
        prev_expanded = 0
        inv_common = ~self.common
        has_fixed_rows = self.fixed.has_rows
        for name, x, y, block, matches, dp_text in rows:
            cancel_check()
            if matches:
                if matches != prev_raw:
                    prev_raw = matches
                    prev_expanded = int.from_bytes(zlib.decompress(matches), 'little') & inv_common
                expanded = prev_expanded
            else:
                expanded = 0
            if expanded:
                dx, dy = self.offset(x, y)
                private = b''.join(record_at(self.reference[index], dx, dy) for index in set_indices(expanded))
            else:
                private = b''
            if has_fixed_rows:
                private += b''.join(self.fixed.private(name))
            die_placements = tuple(tuple(row) for row in json.loads(dp_text)) if dp_text else ()
            yield name, x, y, block, private, die_placements
