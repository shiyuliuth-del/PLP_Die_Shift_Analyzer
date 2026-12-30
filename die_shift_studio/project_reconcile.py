"""Preserve saved figure edits and partitions across manual drawing updates.

Two-stage reconciliation:
1. ``reconcile(data, project)`` runs in the unfiltered merged source namespace:
   - Matches unchanged shapes even when polygon order shifts, indices shift,
     winding flips, start vertices rotate, or PATH/Polygon representations swap.
   - Remaps all per-figure, cut, route, via-ref, die-owner, ignore, node-edit,
     and deletion references to the new indices.
2. ``recover_modified_partitions(data, project, report)`` runs after geometry
   cache, stack connectivity, and die/board case are built:
   - Inspects only modified shapes (and shapes whose touching vias changed).
   - Restores saved cut seams onto modified copper when the seams still validly
     cut the copper and separate moving/fixed terminals (preferring native
     RoutePlan intervals and falling back to validated editable ABC seams).
   - Leaves only genuinely un-restorable modified shapes to regenerate fresh
     partitions automatically.
"""
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict, replace
from hashlib import sha256
import math
import re

import numpy as np
import shapely

from .gds_merge import filled_polygon
from .gds_shapes import node_fingerprint, shape_nodes
from .resources import cancel_check

HASH_VERSION = 2
GEOMETRY_HASH_VERSION = 1
PARTITION_SNAPSHOT_VERSION = 1

# Coordinate-based boxes/regions are stored and redetected against the current
# drawing. These other rows attach to an indexed figure or a specific route.
FIGURE_FIELDS = (
    'reconstruction_trace_widths', 'drc_waived_refs', 'drc_retained_refs',
    'reconstruction_box_starts', 'reconstruction_box_excluded',
    'reconstruction_fixed_via_follows', 'reconstruction_between_overrides',
    'reconstruction_endpoint_overrides', 'reconstruction_ignored',
    'reconstruction_following', 'reconstruction_forced', 'reconstruction_added',
)
CUT_FIELDS = ('reconstruction_cuts', 'reconstruction_extra_cuts',
              'reconstruction_second_cuts', 'reconstruction_dropped_cuts')
ROUTE_FIELDS = ('reconstruction_angles', 'reconstruction_deleted',
                'reconstruction_intervals', 'reconstruction_via_crossing_overrides',
                'reconstruction_hinge_edge_overrides')
IGNORE_FIELDS = ('ignored_width_lines', 'ignored_reconstruction')
PARTICIPATING_ROLES = frozenset({'固定RDL', '运动RDL', '运动过孔', '固定过孔', '芯片边框', '封装边框'})
_HEX64 = re.compile(r'[0-9a-f]{64}')


def validate_hashes(project):
    version = project.get('figure_hash_version', 1)
    rows = project.get('figure_hashes', [])
    if type(version) is not int or version not in (1, HASH_VERSION) or not isinstance(rows, list):
        raise ValueError('工程图形指纹格式无效')
    seen = set()
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 3 or not _is_ref(row[:2]):
            raise ValueError('工程图形指纹引用无效')
        ref = tuple(row[:2])
        if ref in seen or not isinstance(row[2], str) or _HEX64.fullmatch(row[2]) is None:
            raise ValueError('工程图形指纹无效或重复')
        seen.add(ref)
    geom_rows = project.get('figure_geometry_hashes')
    if geom_rows is not None:
        if not isinstance(geom_rows, list):
            raise ValueError('工程几何指纹格式无效')
        seen_geom = set()
        for row in geom_rows:
            if (not isinstance(row, (list, tuple)) or len(row) != 6 or not _is_ref(row[:2])
                    or not isinstance(row[2], str) or _HEX64.fullmatch(row[2]) is None
                    or any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) for v in row[3:])):
                raise ValueError('工程几何指纹条目无效')
            ref = tuple(row[:2])
            if ref in seen_geom:
                raise ValueError('工程几何指纹重复')
            seen_geom.add(ref)
    snap = project.get('partition_snapshot')
    if snap is not None:
        _validate_partition_snapshot(snap)


def _is_finite_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_pt2(v):
    return isinstance(v, (list, tuple)) and len(v) == 2 and _is_finite_num(v[0]) and _is_finite_num(v[1])


def _is_line_coords(v):
    return isinstance(v, (list, tuple)) and len(v) >= 2 and all(_is_pt2(p) for p in v)


def _validate_partition_snapshot(snap):
    if (not isinstance(snap, dict)
            or type(snap.get('version')) is not int or snap.get('version') != PARTITION_SNAPSHOT_VERSION
            or not isinstance(snap.get('dies', []), list) or not isinstance(snap.get('shapes', []), list)):
        raise ValueError('工程动静区快照格式无效')
    for d in snap.get('dies', ()):
        if not isinstance(d, (list, tuple)) or len(d) != 6 or not all(_is_finite_num(v) for v in d):
            raise ValueError('工程动静区快照芯片条目无效')
    valid_status = {'partitioned', 'ignored_static', 'ignored_following', 'orphan'}
    for entry in snap.get('shapes', ()):
        if (not isinstance(entry, dict) or not _is_ref(entry.get('ref'))
                or entry.get('status') not in valid_status
                or not isinstance(entry.get('zones', []), list)
                or not isinstance(entry.get('between', []), list)
                or not isinstance(entry.get('endpoints', []), list)):
            raise ValueError('工程动静区快照图形条目无效')
        for z in entry.get('zones', ()):
            if not isinstance(z, dict):
                raise ValueError('工程动静区快照分区条目无效')
            near = z.get('near')
            is_pt_mode = (isinstance(near, (list, tuple)) and len(near) == 3
                          and near[0] == 'point' and _is_finite_num(near[1]) and _is_finite_num(near[2]))
            if (not (is_pt_mode or _is_line_coords(near))
                    or not _is_line_coords(z.get('far'))
                    or not _is_pt2(z.get('point'))
                    or not _is_finite_num(z.get('area')) or float(z.get('area')) <= 0.0
                    or type(z.get('die', 0)) is not int or z.get('die', 0) < 0):
                raise ValueError('工程动静区快照分区几何无效')
        for name in ('between', 'endpoints'):
            for row in entry.get(name, ()):
                if (not isinstance(row, (list, tuple)) or len(row) != 3
                        or not _is_finite_num(row[0]) or not _is_finite_num(row[1])
                        or not isinstance(row[2], str)):
                    raise ValueError('工程动静区快照随动条目无效')


def _is_ref(row):
    return (isinstance(row, (list, tuple)) and len(row) == 2
            and isinstance(row[0], str) and type(row[1]) is int and row[1] >= 0)


def _setting_refs(name, row):
    ref = tuple(row[:2])
    if name in CUT_FIELDS or name in ROUTE_FIELDS:
        vias = row[2 if name in CUT_FIELDS else 3]
        # Old cuts can contain bare via indices without enough information
        # to validate the original layer on a different source drawing.
        if (not vias and name in CUT_FIELDS) or not all(_is_ref(via) for via in vias):
            return None
        return (ref, *(tuple(via) for via in vias))
    return (ref,)


def _source(data):
    base = getattr(data, '_area_base', data)
    return getattr(base, '_source_snapshot', base)


def _canonical_ring_bytes(ring):
    xy = np.round(np.asarray(ring.coords, dtype='<f8')[:-1], 4)
    xy[xy == 0] = 0.0
    if len(xy) >= 2:
        keep = np.r_[True, np.any(xy[1:] != xy[:-1], axis=1)]
        xy = xy[keep]
    return np.ascontiguousarray(xy, dtype='<f8').tobytes(), len(xy)


def canonical_polygon_digest(poly):
    """Geometry hash invariant to winding, start vertex, collinear points, and PATH vs Polygon."""
    if poly is None or poly.is_empty:
        return None
    try:
        # Remove collinear fracture vertices introduced by GDS polygon merging/fracturing
        # (1e-6 um = 0.001 nm, 1000x below a 1 nm GDS grid and 100x below 1e-4 rounding).
        clean = poly.simplify(1e-6, preserve_topology=False)
        if (clean.is_empty or not clean.is_valid or clean.geom_type != 'Polygon'
                or abs(clean.area - poly.area) > max(1e-6, poly.area * 1e-9)):
            clean = poly.simplify(0.0, preserve_topology=False)
            if (clean.is_empty or not clean.is_valid or clean.geom_type != 'Polygon'
                    or abs(clean.area - poly.area) > max(1e-8, poly.area * 1e-10)):
                clean = poly
        norm = shapely.normalize(clean)
    except shapely.errors.GEOSException:
        norm = poly
    if norm.geom_type != 'Polygon' or norm.is_empty:
        return None
    digest = sha256(b'canonical-poly-v1:')
    ext_bytes, ext_n = _canonical_ring_bytes(norm.exterior)
    digest.update(f'E{ext_n}:'.encode('ascii'))
    digest.update(ext_bytes)
    hole_items = sorted(_canonical_ring_bytes(hole) for hole in norm.interiors)
    for hole_bytes, hole_n in hole_items:
        digest.update(f'H{hole_n}:'.encode('ascii'))
        digest.update(hole_bytes)
    return digest.hexdigest()


def _layer_v2_fingerprints(base, key, indices, version):
    """Compute exact (and optionally reversed-winding) v2 fingerprints for indices on one layer."""
    arrays = base.layers.get(key, ())
    exact = {}
    reversed_map = {}
    for count, index in enumerate(indices):
        if count % 256 == 0:
            cancel_check()
        if not 0 <= index < len(arrays):
            continue
        kind, nodes, meta = shape_nodes(base, key, index)
        digest = node_fingerprint(kind, nodes)
        if meta is not None and meta.get('kind') != 'polygon':
            if version != HASH_VERSION:
                continue
            contour = node_fingerprint(kind, arrays[index])
            digest = sha256((digest + contour).encode('ascii')).hexdigest()
        else:
            if len(nodes) >= 3:
                rev_digest = node_fingerprint(kind, nodes[::-1])
                if rev_digest != digest:
                    reversed_map[index] = rev_digest
        exact[index] = digest
    return exact, reversed_map


def _fingerprints(data, refs, version):
    base = _source(data)
    by_layer = defaultdict(list)
    for key, index in refs:
        by_layer[key].append(index)
    result = {}
    for key, indices in by_layer.items():
        exact, _ = _layer_v2_fingerprints(base, key, indices, version)
        for index, digest in exact.items():
            result[key, index] = digest
    return result


def _layer_canonical_profiles(base, key, indices=None):
    """Compute canonical polygon digest + (cx, cy, area) for shapes on one layer."""
    from .fast_preview import compiled_polygons
    arrays = base.layers.get(key, ())
    if not arrays:
        return {}
    polys = compiled_polygons(base, key, arrays)
    targets = range(len(arrays)) if indices is None else indices
    result = {}
    for count, index in enumerate(targets):
        if count % 256 == 0:
            cancel_check()
        if not 0 <= index < len(polys):
            continue
        poly = polys[index]
        if poly is None or poly.is_empty or poly.geom_type != 'Polygon':
            try:
                poly = filled_polygon(arrays[index], True)
            except (ValueError, shapely.errors.GEOSException):
                continue
        digest = canonical_polygon_digest(poly)
        if digest is None:
            continue
        c = poly.centroid
        result[index] = (digest, round(float(c.x), 4), round(float(c.y), 4), round(float(poly.area), 4))
    return result


def figure_hashes(data, project):
    settings = project.get('settings', {})
    refs = {ref for name in (*FIGURE_FIELDS, *CUT_FIELDS, *ROUTE_FIELDS)
            for row in settings.get(name, ()) for ref in (_setting_refs(name, row) or ())}
    refs.update((entry['layer'], entry['index']) for entry in project.get('node_edits', ()))
    refs.update(tuple(row[:2]) for row in project.get('deleted_shapes', ()))
    for name in IGNORE_FIELDS:
        refs.update(map(tuple, (project.get(name) or {}).get('refs', ())))
    return [[*ref, digest] for ref, digest in sorted(_fingerprints(data, refs, HASH_VERSION).items())]


def figure_geometry_hashes(data, project):
    """Canonical geometric fingerprints + centroids for referenced and participating shapes."""
    base = _source(data)
    roles = project.get('roles', {})
    settings = project.get('settings', {})
    layers_all = {k for k, role in roles.items() if role in PARTICIPATING_ROLES and k in base.layers}
    extra_refs = defaultdict(set)
    for name in (*FIGURE_FIELDS, *CUT_FIELDS, *ROUTE_FIELDS):
        for row in settings.get(name, ()):
            for key, idx in (_setting_refs(name, row) or ()):
                if key not in layers_all:
                    extra_refs[key].add(idx)
    for entry in project.get('node_edits', ()):
        if entry['layer'] not in layers_all:
            extra_refs[entry['layer']].add(entry['index'])
    for row in project.get('deleted_shapes', ()):
        if row[0] not in layers_all:
            extra_refs[row[0]].add(row[1])
    for name in IGNORE_FIELDS:
        for key, idx in (project.get(name) or {}).get('refs', ()):
            if key not in layers_all:
                extra_refs[key].add(idx)

    rows = []
    for key in sorted(layers_all | set(extra_refs)):
        indices = None if key in layers_all else sorted(extra_refs[key])
        profiles = _layer_canonical_profiles(base, key, indices)
        for index in sorted(profiles):
            digest, cx, cy, area = profiles[index]
            rows.append([key, index, digest, cx, cy, area])
    return rows


def _die_summaries_from_data(data, roles):
    """Return sorted die centroid/bounds records matching build_case ordering."""
    from .fast_preview import compiled_polygons
    eps_area = max(float(getattr(data, 'dbu_um', 0.001)) ** 2, 1e-8)
    dies = []
    for key, role in roles.items():
        if role != '芯片边框' or key not in data.layers:
            continue
        for poly in compiled_polygons(data, key, data.layers[key]):
            if poly is not None and not poly.is_empty and poly.geom_type == 'Polygon':
                if any(poly.equals(prev) or poly.symmetric_difference(prev).area <= eps_area for prev in dies):
                    continue
                dies.append(poly)
    dies.sort(key=lambda p: (p.centroid.x, p.centroid.y))
    return [[round(float(p.centroid.x), 4), round(float(p.centroid.y), 4),
             *(round(float(v), 4) for v in p.bounds)] for p in dies]


def partition_snapshot(data, frame, project, *, fallback=None, settings_filtered=False):
    """Capture pose-independent nominal cut geometry for per-shape recovery after drawing edits."""
    reconstruction = (frame or {}).get('reconstruction') if isinstance(frame, dict) else None
    if not isinstance(reconstruction, dict) or not reconstruction.get('pieces'):
        return deepcopy(fallback) if isinstance(fallback, dict) else None
    area_indices = getattr(data, 'area_indices', None) or {}

    def to_source(layer, index):
        indices = area_indices.get(layer)
        if indices is not None and 0 <= index < len(indices):
            return int(indices[index])
        return int(index)

    roles = project.get('roles', {})
    dies = _die_summaries_from_data(_source(data), roles)
    by_ref = defaultdict(list)
    for piece in reconstruction.get('pieces', ()):
        layer = piece.get('layer')
        idx = piece.get('index')
        if not isinstance(layer, str) or type(idx) is not int or idx < 0:
            continue
        if piece.get('box_invalid'):
            continue
        by_ref[layer, to_source(layer, idx)].append(piece)

    cfg = project.get('settings', {})
    between_by_ref = defaultdict(list)
    for row in cfg.get('reconstruction_between_overrides', ()):
        if len(row) == 5:
            layer, idx = str(row[0]), int(row[1])
            ref_key = (layer, to_source(layer, idx)) if settings_filtered else (layer, idx)
            between_by_ref[ref_key].append([float(row[2]), float(row[3]), str(row[4])])
    endpoint_by_ref = defaultdict(list)
    for row in cfg.get('reconstruction_endpoint_overrides', ()):
        if len(row) == 5:
            layer, idx = str(row[0]), int(row[1])
            ref_key = (layer, to_source(layer, idx)) if settings_filtered else (layer, idx)
            endpoint_by_ref[ref_key].append([float(row[2]), float(row[3]), str(row[4])])

    shapes = []
    for ref in sorted(by_ref):
        pieces = by_ref[ref]
        if all(p.get('ignored') for p in pieces):
            following = any(p.get('ignored_following') for p in pieces)
            shapes.append(dict(ref=list(ref), status='ignored_following' if following else 'ignored_static',
                               zones=[], between=[], endpoints=[]))
            continue
        if all(p.get('orphan') for p in pieces):
            shapes.append(dict(ref=list(ref), status='orphan', zones=[], between=[], endpoints=[]))
            continue
        zones = []
        for p in pieces:
            if p.get('ignored') or p.get('orphan') or p.get('box_invalid'):
                continue
            cut_g = p.get('cut')
            far_g = p.get('nominal_extra_cut')
            sub_pieces = ((p,) if (cut_g is not None and far_g is not None
                                   and cut_g.geom_type in ('LineString', 'Point')
                                   and far_g.geom_type == 'LineString')
                          else (p.get('graph_members') or ()))
            for sub in sub_pieces:
                if sub.get('ignored') or sub.get('orphan') or sub.get('box_invalid'):
                    continue
                nom = sub.get('nominal_regions') or {}
                area_g = nom.get('A')
                near = sub.get('cut')
                far = sub.get('nominal_extra_cut')
                if area_g is None or area_g.is_empty or near is None or far is None:
                    continue
                if far.geom_type != 'LineString' or far.is_empty or len(far.coords) < 2:
                    continue
                if near.geom_type == 'LineString' and not near.is_empty and len(near.coords) >= 2:
                    near_rec = [list(map(float, near.coords[0])), list(map(float, near.coords[-1]))]
                elif near.geom_type == 'Point' and not near.is_empty:
                    near_rec = ['point', float(near.x), float(near.y)]
                else:
                    continue
                far_rec = [list(map(float, far.coords[0])), list(map(float, far.coords[-1]))]
                pt = area_g.representative_point()
                c_g = nom.get('C')
                b_g = nom.get('B')
                zones.append(dict(
                    near=near_rec,
                    far=far_rec,
                    point=[float(pt.x), float(pt.y)],
                    area=float(area_g.area),
                    die=int(sub.get('die', p.get('die', 0))),
                    hinge=sub.get('hinge') is not None,
                    boxed=bool(sub.get('boxed', p.get('boxed'))),
                    imported_abc=bool(sub.get('imported_abc', p.get('imported_abc'))),
                    moving_pt=[float(c_g.representative_point().x), float(c_g.representative_point().y)] if c_g is not None and not c_g.is_empty else None,
                    fixed_pt=[float(b_g.representative_point().x), float(b_g.representative_point().y)] if b_g is not None and not b_g.is_empty else None,
                ))
        if zones:
            shapes.append(dict(
                ref=list(ref),
                status='partitioned',
                zones=zones,
                between=between_by_ref.get(ref, []),
                endpoints=endpoint_by_ref.get(ref, []),
            ))
    if not shapes and not dies:
        return None
    return dict(version=PARTITION_SNAPSHOT_VERSION, dies=dies, shapes=shapes)


def _match_dies(old_dies, new_dies):
    """Map old die indices to new die indices by exact/closest bounds and centroid."""
    if not old_dies or not new_dies:
        return {}
    mapping = {}
    used = set()
    # First pass: exact centroid + bounds match (within 0.01 um)
    for oi, old in enumerate(old_dies):
        if len(old) < 6:
            continue
        best = None
        for ni, new in enumerate(new_dies):
            if ni in used or len(new) < 6:
                continue
            diff = max(abs(a - b) for a, b in zip(old, new))
            if diff <= 0.01 and (best is None or diff < best[0]):
                best = (diff, ni)
        if best is not None:
            mapping[oi] = best[1]
            used.add(best[1])
    # Second pass: overlapping box / nearest centroid for slightly edited die frames
    for oi, old in enumerate(old_dies):
        if oi in mapping or len(old) < 6:
            continue
        ox0, oy0, ox1, oy1 = old[2:6]
        best = None
        for ni, new in enumerate(new_dies):
            if ni in used or len(new) < 6:
                continue
            nx0, ny0, nx1, ny1 = new[2:6]
            iw = max(0.0, min(ox1, nx1) - max(ox0, nx0))
            ih = max(0.0, min(oy1, ny1) - max(oy0, ny0))
            if iw * ih <= 0.0:
                continue
            dist = math.hypot(old[0] - new[0], old[1] - new[1])
            if best is None or dist < best[0]:
                best = (dist, ni)
        if best is not None:
            mapping[oi] = best[1]
            used.add(best[1])
    return mapping


def _remap_die_mode(mode, die_map):
    if die_map is None or not isinstance(mode, str) or not mode.startswith('die:'):
        return mode
    try:
        old = int(mode.split(':', 1)[1])
    except ValueError:
        return mode
    return f'die:{die_map[old]}' if old in die_map else None


def _match_layer_shapes(base, key, stored_v2, stored_geom, version):
    """Match old indices on one layer to new indices, allowing reindexing & canonical equivalence."""
    arrays = base.layers.get(key, ())
    n_new = len(arrays)
    old_indices = sorted(set(stored_v2) | set(stored_geom))
    if not old_indices or n_new == 0:
        return {}, set(), set(range(n_new))

    all_new_indices = list(range(n_new))
    new_v2, new_v2_rev = _layer_v2_fingerprints(base, key, all_new_indices, version)
    new_geom = _layer_canonical_profiles(base, key) if stored_geom else {}

    matched = {}      # old_idx -> new_idx
    raw_matched = set()  # old_idx where exact v2 node_fingerprint also matched
    claimed_new = set()

    # Pass 1: exact same index + exact v2 hash
    for oi in old_indices:
        if oi < n_new and oi in stored_v2 and new_v2.get(oi) == stored_v2[oi]:
            matched[oi] = oi
            raw_matched.add(oi)
            claimed_new.add(oi)

    # Pass 2: exact same index + canonical geometry hash
    if stored_geom:
        for oi in old_indices:
            if oi in matched or oi >= n_new or oi in claimed_new or oi not in stored_geom:
                continue
            ng = new_geom.get(oi)
            if ng is not None and ng[0] == stored_geom[oi][0]:
                matched[oi] = oi
                claimed_new.add(oi)

    # Index remaining new shapes by v2 hash, reversed v2 hash, and canonical hash
    by_v2 = defaultdict(list)
    by_v2_rev = defaultdict(list)
    by_geom = defaultdict(list)
    for ni in all_new_indices:
        if ni in claimed_new:
            continue
        d = new_v2.get(ni)
        if d is not None:
            by_v2[d].append(ni)
        rd = new_v2_rev.get(ni)
        if rd is not None:
            by_v2_rev[rd].append(ni)
        if ni in new_geom:
            by_geom[new_geom[ni][0]].append(ni)

    # Pass 3: shifted index + exact v2 hash (tie-break by centroid distance if available, else index proximity)
    for oi in old_indices:
        if oi in matched or oi not in stored_v2:
            continue
        cands = [ni for ni in by_v2.get(stored_v2[oi], ()) if ni not in claimed_new]
        if not cands:
            continue
        if oi in stored_geom and new_geom:
            ocx, ocy = stored_geom[oi][1], stored_geom[oi][2]
            best = min(cands, key=lambda ni: (
                math.hypot(new_geom[ni][1] - ocx, new_geom[ni][2] - ocy) if ni in new_geom else float('inf'),
                abs(ni - oi), ni))
        else:
            best = min(cands, key=lambda ni: (abs(ni - oi), ni))
        matched[oi] = best
        raw_matched.add(oi)
        claimed_new.add(best)

    # Pass 4: shifted index + canonical geometry hash (invariant to winding / start vertex / PATH->Polygon)
    if stored_geom:
        for oi in old_indices:
            if oi in matched or oi not in stored_geom:
                continue
            digest, ocx, ocy, _ = stored_geom[oi]
            cands = [ni for ni in by_geom.get(digest, ()) if ni not in claimed_new]
            if not cands:
                continue
            best = min(cands, key=lambda ni: (
                math.hypot(new_geom[ni][1] - ocx, new_geom[ni][2] - ocy),
                abs(ni - oi), ni))
            matched[oi] = best
            claimed_new.add(best)

    # Pass 5 (legacy v2-only projects without figure_geometry_hashes):
    # handle reversed winding and cyclic start-vertex rotations on polygons.
    unmatched_old = [oi for oi in old_indices if oi not in matched and oi in stored_v2]
    if unmatched_old:
        for oi in list(unmatched_old):
            cands = [ni for ni in by_v2_rev.get(stored_v2[oi], ()) if ni not in claimed_new]
            if not cands:
                continue
            best = min(cands, key=lambda ni: (abs(ni - oi), ni))
            matched[oi] = best
            claimed_new.add(best)
            unmatched_old.remove(oi)
    if unmatched_old and not stored_geom:
        wanted = defaultdict(list)
        for oi in unmatched_old:
            wanted[stored_v2[oi]].append(oi)
        remaining_new = [ni for ni in all_new_indices if ni not in claimed_new]
        for ni in remaining_new:
            if not wanted:
                break
            kind, nodes, meta = shape_nodes(base, key, ni)
            if (meta is not None and meta.get('kind') != 'polygon') or not 3 <= len(nodes) <= 64:
                continue
            found_hash = None
            for arr in (nodes, nodes[::-1]):
                for shift in range(1, len(arr)):
                    h = node_fingerprint(kind, np.roll(arr, shift, axis=0))
                    if h in wanted:
                        found_hash = h
                        break
                if found_hash is not None:
                    break
            if found_hash is not None:
                oi = min(wanted[found_hash], key=lambda idx: (abs(ni - idx), idx))
                wanted[found_hash].remove(oi)
                if not wanted[found_hash]:
                    del wanted[found_hash]
                matched[oi] = ni
                claimed_new.add(ni)

    unmatched_new = set(all_new_indices) - claimed_new
    return matched, raw_matched, unmatched_new


def _remap_setting_row(name, row, ref_map, die_map):
    """Remap figure ref, via refs, and die owner in one settings tuple."""
    refs = _setting_refs(name, row)
    if not refs or not all(r in ref_map for r in refs):
        return None
    new_layer, new_index = ref_map[refs[0]]
    tail = list(row[2:])
    if name in CUT_FIELDS:
        remapped_vias = tuple(sorted(ref_map[tuple(v)] for v in tail[0]))
        tail[0] = remapped_vias
    elif name in ROUTE_FIELDS:
        old_owner = int(tail[0])
        if die_map is not None:
            if old_owner not in die_map:
                return None
            tail[0] = die_map[old_owner]
        remapped_vias = tuple(sorted(ref_map[tuple(v)] for v in tail[1]))
        tail[1] = remapped_vias
        if name == 'reconstruction_hinge_edge_overrides' and len(tail) >= 6:
            mode = _remap_die_mode(tail[5], die_map)
            if mode is None:
                return None
            tail[5] = mode
    elif name in ('reconstruction_between_overrides', 'reconstruction_endpoint_overrides') and len(tail) >= 3:
        mode = _remap_die_mode(tail[2], die_map)
        if mode is None:
            return None
        tail[2] = mode
    return (new_layer, new_index, *tail)


def reconcile(data, project):
    """Return a reconciled project for the new drawing, or the old project if unverified."""
    if (project.get('geometry_indexing') != 'merged-v39'
            or project.get('top_cell') != data.top_name or 'figure_hashes' not in project):
        return project, None
    version = project.get('figure_hash_version', 1)
    stored = {(layer, index): digest for layer, index, digest in project['figure_hashes']}
    if not stored and version != HASH_VERSION:
        return project, None

    stored_geom = {
        (layer, index): (digest, float(cx), float(cy), float(area))
        for layer, index, digest, cx, cy, area in project.get('figure_geometry_hashes', ())
    }
    base = _source(data)
    roles = project.get('roles', {})
    layers = sorted({k for k, _ in stored} | {k for k, _ in stored_geom})

    ref_map = {}      # (layer, old_idx) -> (layer, new_idx)
    raw_ref_map = {}  # subset where raw node_fingerprint matched identically
    unmatched_new_by_layer = {}
    for key in layers:
        v2_layer = {i: d for (k, i), d in stored.items() if k == key}
        geom_layer = {i: prof for (k, i), prof in stored_geom.items() if k == key}
        matched, raw_matched, unmatched_new = _match_layer_shapes(base, key, v2_layer, geom_layer, version)
        for oi, ni in matched.items():
            ref_map[(key, oi)] = (key, ni)
            if oi in raw_matched:
                raw_ref_map[(key, oi)] = (key, ni)
        unmatched_new_by_layer[key] = unmatched_new

    old_snap = project.get('partition_snapshot')
    die_map = None
    if isinstance(old_snap, dict) and old_snap.get('dies'):
        new_dies = _die_summaries_from_data(base, roles)
        die_map = _match_dies(old_snap['dies'], new_dies)

    settings = dict(project.get('settings', {}))
    rows_dropped = 0
    dropped_coord_rows = defaultdict(list)
    via_affected_rdl = set()
    for name in (*FIGURE_FIELDS, *CUT_FIELDS, *ROUTE_FIELDS):
        rows = settings.get(name, ())
        kept = []
        changed_any = False
        for row in rows:
            remapped = _remap_setting_row(name, row, ref_map, die_map)
            if remapped is not None:
                kept.append(remapped)
                if tuple(remapped) != tuple(row):
                    changed_any = True
            else:
                rows_dropped += 1
                changed_any = True
                rdl_ref = tuple(row[:2])
                if rdl_ref in ref_map and (name in CUT_FIELDS or name in ROUTE_FIELDS):
                    via_affected_rdl.add(rdl_ref)
                if name in ('reconstruction_between_overrides', 'reconstruction_endpoint_overrides'):
                    dropped_coord_rows[name].append(tuple(row))
                elif name == 'reconstruction_added' and len(row) > 5 and row[5] == 'abc':
                    dropped_coord_rows[name].append(tuple(row))
        if changed_any:
            settings[name] = kept

    original_edits = project.get('node_edits', ())
    edits = []
    for row in original_edits:
        old_ref = (row['layer'], row['index'])
        if old_ref in raw_ref_map:
            new_layer, new_index = raw_ref_map[old_ref]
            edits.append(dict(row, layer=new_layer, index=new_index))

    original_deletions = project.get('deleted_shapes', ())
    deletions = []
    for row in original_deletions:
        old_ref = tuple(row[:2])
        if old_ref in ref_map:
            new_layer, new_index = ref_map[old_ref]
            if old_ref in raw_ref_map:
                fp = row[2]
            else:
                kind, nodes, _ = shape_nodes(base, new_layer, new_index)
                fp = node_fingerprint(kind, nodes)
            deletions.append([new_layer, new_index, fp])

    updated = dict(project, settings=settings, node_edits=edits, deleted_shapes=deletions,
                   legacy_node_edits=[], sha256=data.sha256, ignored_drc={}, dxf_outlines=[])
    # Old results and individual DRC witnesses were verified on a different
    # geometry revision. Per-figure DRC preferences above remain applicable.
    updated.pop('saved_results', None)
    for name in IGNORE_FIELDS:
        block = project.get(name)
        if block is not None:
            refs = block['refs'] if (block['sha256'], block['top_cell']) == (project['sha256'], data.top_name) else ()
            updated[name] = dict(sha256=data.sha256, top_cell=data.top_name,
                                 refs=[list(ref_map[tuple(ref)]) for ref in refs if tuple(ref) in ref_map])

    # Partition snapshot: keep all unchanged-shape entries (including via-affected ones so
    # Step 2A can verify or recover their saved cut seams); stash only modified-shape entries.
    changed_snapshots = []
    if isinstance(old_snap, dict):
        kept_shapes = []
        for entry in old_snap.get('shapes', ()):
            old_ref = tuple(entry.get('ref', ()))
            if len(old_ref) != 2:
                continue
            if old_ref in ref_map:
                new_entry = deepcopy(entry)
                new_entry['ref'] = list(ref_map[old_ref])
                if die_map is not None:
                    die_lost = False
                    for z in new_entry.get('zones', ()):
                        old_die = int(z.get('die', 0))
                        if old_die in die_map:
                            z['die'] = die_map[old_die]
                        else:
                            die_lost = True
                    for cname in ('between', 'endpoints'):
                        remapped_c = []
                        for crow in new_entry.get(cname, ()):
                            m = _remap_die_mode(crow[2], die_map)
                            if m is not None:
                                remapped_c.append([crow[0], crow[1], m])
                        new_entry[cname] = remapped_c
                    if die_lost:
                        via_affected_rdl.add(old_ref)
                kept_shapes.append(new_entry)
            else:
                changed_snapshots.append(deepcopy(entry))
        updated['partition_snapshot'] = dict(
            version=PARTITION_SNAPSHOT_VERSION,
            dies=_die_summaries_from_data(base, roles),
            shapes=kept_shapes,
        )

    kept_stored = [ref for ref in stored if ref in ref_map]
    reindexed_stored = sum(1 for ref in kept_stored if ref_map[ref] != ref)
    updated['figure_hash_version'] = HASH_VERSION
    updated['figure_hashes'] = figure_hashes(data, updated)
    if stored_geom or isinstance(old_snap, dict):
        updated['figure_geometry_hashes'] = figure_geometry_hashes(data, updated)

    # Identify new/modified via indices (in unfiltered source space) for Stage 2 connectivity audit.
    changed_vias = set()
    for key, role in roles.items():
        if role not in ('运动过孔', '固定过孔') or key not in base.layers:
            continue
        if key in unmatched_new_by_layer:
            changed_vias.update((key, ni) for ni in unmatched_new_by_layer[key])
        elif stored_geom:
            # A via layer present in roles had no saved geometry hashes -> treat its shapes as new.
            changed_vias.update((key, ni) for ni in range(len(base.layers[key])))

    report = dict(
        figures_kept=len(kept_stored),
        figures_reindexed=reindexed_stored,
        figures_changed=len(stored) - len(kept_stored),
        partitions_restored=0,
        partitions_regenerated=0,
        rows_dropped=rows_dropped,
        node_edits_dropped=len(original_edits) - len(edits),
        deletions_dropped=len(original_deletions) - len(deletions),
        legacy_edits_dropped=len(project.get('legacy_node_edits', ())),
        _unchanged_new_refs=set(ref_map.values()),
        _changed_vias=changed_vias,
        _changed_snapshots=changed_snapshots,
        _dropped_coord_rows=dict(dropped_coord_rows),
        _die_map=die_map,
        _via_affected_new_refs={ref_map[r] for r in via_affected_rdl if r in ref_map},
    )
    return updated, report


def _fit_blade_to_polygon(line, poly, tol):
    """Snap or mildly adapt a saved straight cut blade onto a modified copper polygon."""
    from shapely.ops import nearest_points
    if line.geom_type != 'LineString' or line.is_empty or len(line.coords) < 2:
        return None
    p0 = np.asarray(line.coords[0], float)
    p1 = np.asarray(line.coords[-1], float)
    vec = p1 - p0
    orig_len = float(np.linalg.norm(vec))
    if orig_len <= tol * 4:
        return None
    boundary = poly.boundary
    pts = [shapely.Point(p0), shapely.Point(p1)]
    # Fast exact wall check: both cut endpoints still lie on the polygon boundary.
    if all(boundary.distance(p) <= tol * 4 for p in pts):
        snapped = [nearest_points(p, boundary)[1] for p in pts]
        blade = shapely.LineString(snapped)
        if (blade.length > tol * 4
                and blade.difference(poly.buffer(tol * 2)).length <= tol * 2
                and boundary.distance(blade.interpolate(0.5, normalized=True)) > tol):
            return blade
    # Mild width-adaptation check: extend along the exact original cut line and
    # keep the unique straight chord overlapping the saved cut midpoint.
    axis = vec / orig_len
    mid = (p0 + p1) * 0.5
    mid_pt = shapely.Point(mid)
    if not poly.buffer(tol * 2).covers(mid_pt):
        return None
    reach = max(tol * 32, orig_len * 0.5)
    ray = shapely.LineString([p0 - axis * reach, p1 + axis * reach])
    clipped = poly.intersection(ray)
    segments = [g for g in shapely.get_parts(clipped)
                if g.geom_type == 'LineString' and g.length > tol * 4 and g.dwithin(mid_pt, max(tol * 4, orig_len * 0.1))]
    if len(segments) != 1:
        return None
    chord = shapely.LineString([segments[0].coords[0], segments[0].coords[-1]])
    # Ensure endpoints did not drift unreasonably far and length stayed comparable.
    c0, c1 = np.asarray(chord.coords[0], float), np.asarray(chord.coords[-1], float)
    if np.linalg.norm(c0 - p0) + np.linalg.norm(c1 - p1) > np.linalg.norm(c1 - p0) + np.linalg.norm(c0 - p1):
        c0, c1 = c1, c0
    max_shift = max(tol * 16, orig_len * 0.35)
    if (np.linalg.norm(c0 - p0) > max_shift or np.linalg.norm(c1 - p1) > max_shift
            or not (0.5 * orig_len <= chord.length <= 2.0 * orig_len)):
        return None
    if boundary.distance(chord.interpolate(0.5, normalized=True)) <= tol:
        return None
    return chord


def _validate_zones_on_shape(source, zones_spec, moving_vias, fixed_vias, dbu, tol, allow_pad_point):
    """Validate that saved cut seams still validly split ``source`` and separate terminals."""
    from .reconstruction_route import blade_contact
    from .region_import import split_cells

    if not zones_spec or source.is_empty or source.geom_type != 'Polygon':
        return None
    eps = max(dbu * 1.05, 1e-7)
    fitted = []
    all_blades = []
    for z in zones_spec:
        near_raw = z.get('near')
        far_raw = z.get('far')
        pt_raw = z.get('point')
        old_area = float(z.get('area', 0.0))
        if not near_raw or not far_raw or not pt_raw or old_area <= 0.0:
            return None
        far_line = _fit_blade_to_polygon(shapely.LineString(far_raw), source, tol)
        if far_line is None:
            return None
        is_point_mode = isinstance(near_raw, (list, tuple)) and len(near_raw) == 3 and near_raw[0] == 'point'
        if is_point_mode:
            if not allow_pad_point:
                return None
            near_geom = shapely.Point(float(near_raw[1]), float(near_raw[2]))
            if not source.buffer(tol * 2).covers(near_geom):
                return None
            all_blades.append(far_line)
        else:
            near_geom = _fit_blade_to_polygon(shapely.LineString(near_raw), source, tol)
            if near_geom is None:
                return None
            if blade_contact(near_geom, far_line, tol)[0]:
                return None
            all_blades.extend((near_geom, far_line))
        site = shapely.Point(float(pt_raw[0]), float(pt_raw[1]))
        if not source.buffer(tol).covers(site):
            return None
        fitted.append((z, near_geom, far_line, site, old_area, is_point_mode))

    # No two blades may cross each other in their interiors.
    for i in range(len(all_blades)):
        for j in range(i + 1, len(all_blades)):
            if blade_contact(all_blades[i], all_blades[j], tol)[0]:
                return None

    unique_blades = list({b.normalize() for b in all_blades})
    cells = split_cells(source, unique_blades, dbu * 16, eps)
    if len(cells) < len(fitted) + 1:
        return None

    active_indices = []
    recovered = []
    for z, near_geom, far_line, site, old_area, is_point_mode in fitted:
        matches = [ci for ci, cell in enumerate(cells) if cell.buffer(tol).covers(site)]
        if len(matches) != 1 or matches[0] in active_indices:
            return None
        ci = matches[0]
        cell = cells[ci]
        # Active zone must keep a compatible area and actually touch its boundary seams.
        if not (0.4 * old_area <= cell.area <= 2.5 * old_area):
            return None
        strip = cell.boundary.buffer(tol * 4, quad_segs=2)
        if far_line.difference(strip).length > tol * 8:
            return None
        if not is_point_mode and near_geom.difference(strip).length > tol * 8:
            return None
        active_indices.append(ci)
        recovered.append(dict(spec=z, domain=cell, near=near_geom, far=far_line,
                              site=site, is_point_mode=is_point_mode))

    # Terminal placement & separation check across BOTH active and non-active cells:
    # - Active cells must never swallow a fixed via (nor a moving via unless point mode).
    # - Non-active cells must never mix moving & fixed vias or two different die owners.
    # - Non-active cells must still hold terminals on both sides of the partition.
    active_mode = {ci: item['is_point_mode'] for ci, item in zip(active_indices, recovered)}
    non_active_moving_owners = set()
    non_active_has_fixed = False
    for ci, cell in enumerate(cells):
        cell_buf = cell.buffer(tol)
        m_hits = [v for v in moving_vias if v['owner'] >= 0 and cell_buf.intersects(v['poly'])
                  and cell.intersection(v['poly']).area > max(tol * tol, 1e-4 * v['poly'].area)]
        f_hits = [v for v in fixed_vias if cell_buf.intersects(v['poly'])
                  and cell.intersection(v['poly']).area > max(tol * tol, 1e-4 * v['poly'].area)]
        if ci in active_mode:
            if f_hits:
                return None
            if m_hits and not active_mode[ci]:
                return None
            continue
        m_owners = {v['owner'] for v in m_hits}
        if len(m_owners) > 1 or (m_owners and f_hits):
            return None
        non_active_moving_owners.update(m_owners)
        if f_hits:
            non_active_has_fixed = True
    has_non_point = any(not item['is_point_mode'] for item in recovered)
    if has_non_point and not non_active_moving_owners:
        return None
    if fixed_vias and not non_active_has_fixed:
        return None
    if not fixed_vias and len({v['owner'] for v in moving_vias if v['owner'] >= 0}) > 1 and len(non_active_moving_owners) < 2:
        return None
    return recovered


def _scoped_solver(model, params, cfg, refs, *, plan_pool=None, reference=None):
    """Instantiate a Reconstructor scoped strictly to ``refs`` to avoid O(N) board rebuilds."""
    from .reconstruction import Reconstructor
    solver = Reconstructor(model, params, cfg, plan_pool=plan_pool, reference=reference)
    ref_set = set(refs)
    solver.vias_by_target = {r: v for r, v in solver.vias_by_target.items() if r in ref_set}
    return solver


def _try_install_native(model, params, base_cfg, ref, recovered, zero_states, tol, *, plan_pool=None):
    """Try restoring recovered zones as native editable RoutePlan intervals."""
    from .reconstruction_edits import key as edit_key
    from .region_import import cut_interval

    cfg = _clear_ref_edits(base_cfg, ref, exclude_box=True)
    cfg = replace(cfg, reconstruction_forced=tuple(sorted(set(cfg.reconstruction_forced) | {ref})))
    solver = _scoped_solver(model, params, cfg, (ref,), plan_pool=plan_pool)
    try:
        plans = []
        for entry in solver._plans_for_all_poses(None):
            if (entry['layer'], entry['index']) == ref and entry.get('plan') is not None:
                plans.append(entry['plan'])
        if not plans:
            return None, None
        intervals = list(cfg.reconstruction_intervals)
        angles = list(cfg.reconstruction_angles)
        added = list(cfg.reconstruction_added)
        deleted = list(cfg.reconstruction_deleted)
        via_overrides = list(cfg.reconstruction_via_crossing_overrides)
        found = set()
        for plan in plans:
            picks = []
            for j, item in enumerate(recovered):
                blades = [item['far']] if item['is_point_mode'] else [item['near'], item['far']]
                probe = plan.with_via_crossing((True, True))
                res = cut_interval(probe, item['domain'], blades)
                if res is not None:
                    picks.append((j, res, probe))
            picks.sort(key=lambda pair: pair[1][1])
            if not picks:
                deleted.append(edit_key(plan))
                continue
            for count, (j, (identity, a, b, directions), probe) in enumerate(picks):
                found.add(j)
                if count:
                    center = probe.route.interpolate((a + b) / 2)
                    suffix = sha256(repr((identity, round(a, 8), round(b, 8))).encode()).hexdigest()[:12]
                    added.append((*ref, center.x, center.y, suffix, probe.identity, picks[0][1][1], picks[-1][1][2]))
                    identity = (*probe.key, probe.identity.split('~')[0] + '~' + suffix)
                intervals.append((*identity, a, b))
                for side, angle in enumerate(directions):
                    if angle is not None:
                        angles.append((*identity, side, angle))
                lo, hi = plan.restricted_cut_limits()
                if a > 0 and a < lo - tol:
                    via_overrides.append((*identity, 0, True))
                if b > hi + tol:
                    via_overrides.append((*identity, 1, True))
        if len(found) != len(recovered):
            return None, None
        candidate = replace(
            cfg,
            reconstruction_intervals=tuple(intervals),
            reconstruction_angles=tuple(angles),
            reconstruction_added=tuple(added),
            reconstruction_deleted=tuple(sorted(set(deleted))),
            reconstruction_via_crossing_overrides=tuple(sorted(set(via_overrides))),
        )
        verifier = _scoped_solver(model, params, candidate, (ref,), plan_pool=solver.plan_pool, reference=solver)
        try:
            frame = verifier.frame(zero_states, targets={ref}, diagnostics=False, _raw=True)
        finally:
            verifier.close()
        actual = [q['nominal_regions']['A'] for q in frame['pieces']
                  if (q['layer'], q['index']) == ref and not q.get('box_invalid') and q.get('valid', True)]
        expected = shapely.union_all([item['domain'] for item in recovered])
        observed = shapely.union_all(actual) if actual else shapely.Polygon()
        if observed.is_empty or expected.symmetric_difference(observed).area > tol * 16 * expected.length:
            return None, None
        return candidate, frame
    except (ValueError, shapely.errors.GEOSException):
        return None, None
    finally:
        solver.close()


def _try_install_abc(model, params, base_cfg, ref, recovered, moving_vias, fixed_vias, zero_states, tol, *, plan_pool=None):
    """Fallback: install validated 2-line cut seams as editable ABC zones."""
    if any(item['is_point_mode'] for item in recovered):
        return None, None
    cfg = _clear_ref_edits(base_cfg, ref, exclude_box=True)
    added = list(cfg.reconstruction_added)
    for item in recovered:
        near, far = item['near'], item['far']
        pt = item['domain'].representative_point()
        ident = 'abc-' + sha256(near.normalize().wkb + far.normalize().wkb).hexdigest()[:14]
        added.append((*ref, float(pt.x), float(pt.y), ident, 'abc',
                      tuple(map(tuple, near.coords)), tuple(map(tuple, far.coords))))
    candidate = replace(
        cfg,
        reconstruction_added=tuple(added),
        reconstruction_forced=tuple(sorted(set(cfg.reconstruction_forced) | {ref})),
    )
    verifier = _scoped_solver(model, params, candidate, (ref,), plan_pool=plan_pool)
    try:
        frame = verifier.frame(zero_states, targets={ref}, diagnostics=False, _raw=True)
    except (ValueError, shapely.errors.GEOSException):
        return None, None
    finally:
        verifier.close()
    valid_pieces = [q for q in frame['pieces']
                    if (q['layer'], q['index']) == ref and not q.get('box_invalid') and q.get('valid', True)]
    if len(valid_pieces) != len(recovered):
        return None, None
    expected = shapely.union_all([item['domain'] for item in recovered])
    observed = shapely.union_all([q['nominal_regions']['A'] for q in valid_pieces])
    if observed.is_empty or expected.symmetric_difference(observed).area > tol * 16 * expected.length:
        return None, None
    # Verify terminal placement on the verified ABC regions (A must not trap vias; C holds moving, B holds fixed/other).
    for q in valid_pieces:
        nom = q.get('nominal_regions') or {}
        a_reg, b_reg, c_reg = nom.get('A'), nom.get('B'), nom.get('C')
        if a_reg is None or b_reg is None or c_reg is None or a_reg.is_empty or b_reg.is_empty or c_reg.is_empty:
            return None, None
        for v in fixed_vias:
            thresh = max(tol * tol, 1e-4 * v['poly'].area)
            if a_reg.intersection(v['poly']).area > thresh or c_reg.intersection(v['poly']).area > thresh:
                return None, None
        for v in moving_vias:
            thresh = max(tol * tol, 1e-4 * v['poly'].area)
            if a_reg.intersection(v['poly']).area > thresh:
                return None, None
        has_moving_c = any(c_reg.intersection(v['poly']).area > max(tol * tol, 1e-4 * v['poly'].area)
                           for v in moving_vias if v['owner'] >= 0)
        has_fixed_b = any(b_reg.intersection(v['poly']).area > max(tol * tol, 1e-4 * v['poly'].area)
                          for v in fixed_vias)
        has_other_die_b = any(b_reg.intersection(v['poly']).area > max(tol * tol, 1e-4 * v['poly'].area)
                              for v in moving_vias if v['owner'] >= 0 and v['owner'] != int(q.get('die', -1)))
        if not has_moving_c or (not has_fixed_b and not has_other_die_b):
            return None, None
    return candidate, frame


def _clear_ref_edits(cfg, ref, *, exclude_box=False):
    """Remove all per-figure reconstruction edits for one ref."""
    fields = (
        'reconstruction_intervals', 'reconstruction_angles', 'reconstruction_deleted',
        'reconstruction_added', 'reconstruction_via_crossing_overrides',
        'reconstruction_hinge_edge_overrides', 'reconstruction_cuts',
        'reconstruction_extra_cuts', 'reconstruction_second_cuts',
        'reconstruction_dropped_cuts', 'reconstruction_between_overrides',
        'reconstruction_endpoint_overrides', 'reconstruction_ignored',
        'reconstruction_following', 'reconstruction_forced',
    )
    updates = {name: tuple(row for row in getattr(cfg, name) if row[:2] != ref) for name in fields}
    if exclude_box:
        updates['reconstruction_box_excluded'] = tuple(sorted(set(cfg.reconstruction_box_excluded) | {ref}))
    return replace(cfg, **updates)


def _restore_coord_overrides(cfg, ref, frame, between_rows, endpoint_rows, die_map):
    """Re-attach between/endpoint motion overrides whose point still matches a valid block."""
    if not between_rows and not endpoint_rows:
        return cfg
    between = list(cfg.reconstruction_between_overrides)
    endpoints = list(cfg.reconstruction_endpoint_overrides)
    for row_in in between_rows:
        x, y, mode = row_in[0], row_in[1], row_in[2]
        already_remapped = bool(row_in[3]) if len(row_in) > 3 else False
        mapped_mode = mode if already_remapped else _remap_die_mode(mode, die_map)
        if mapped_mode is None:
            continue
        pt = shapely.Point(x, y)
        matches = [b for b in frame.get('between_blocks', ())
                   if b['ref'] == ref and not b.get('locked') and b['nominal'].contains(pt)]
        if len(matches) == 1:
            row = (*matches[0]['id'], mapped_mode)
            if row not in between:
                between.append(row)
    for row_in in endpoint_rows:
        x, y, mode = row_in[0], row_in[1], row_in[2]
        already_remapped = bool(row_in[3]) if len(row_in) > 3 else False
        mapped_mode = mode if already_remapped else _remap_die_mode(mode, die_map)
        if mapped_mode is None:
            continue
        pt = shapely.Point(x, y)
        matches = [b for b in frame.get('endpoint_blocks', ())
                   if b['ref'] == ref and not b.get('locked') and b['nominal'].contains(pt)]
        if len(matches) == 1:
            row = (*matches[0]['id'], mapped_mode)
            if row not in endpoints:
                endpoints.append(row)
    return replace(cfg, reconstruction_between_overrides=tuple(between),
                   reconstruction_endpoint_overrides=tuple(endpoints))


def recover_modified_partitions(data, project, report):
    """Stage 2: restore saved partitions on modified shapes where geometrically valid; regenerate only the rest."""
    if report is None:
        return project, report
    case = getattr(data, 'prepared_case', None)
    cache = getattr(data, 'geometry_cache', None)
    if case is None or cache is None:
        return project, _public_report(report)

    roles = project.get('roles', {})
    rdl_layers = {k for k, role in roles.items() if role == '固定RDL' and k in cache.layers}
    if not rdl_layers:
        return project, _public_report(report)

    from .contact import ContactModel
    from .core import Parameters
    from .preview import default_motion
    from .reconstruction_rules import FixedRules
    from .settings import ViewSettings

    # Map unfiltered source indices -> filtered indices.
    area_indices = getattr(data, 'area_indices', None) or {}
    src_to_filt = {}
    for layer, indices in area_indices.items():
        for filt_i, src_i in enumerate(indices):
            src_to_filt[(layer, int(src_i))] = (layer, int(filt_i))

    def to_filtered(ref):
        if ref[0] in area_indices:
            return src_to_filt.get(ref)
        if ref[0] in cache.layers and 0 <= ref[1] < len(cache.layers[ref[0]]['geometry']):
            return ref
        return None

    unchanged_filt = {f for r in report.get('_unchanged_new_refs', ()) if (f := to_filtered(r)) is not None}
    changed_vias_filt = {f for r in report.get('_changed_vias', ()) if (f := to_filtered(r)) is not None}
    via_affected_filt = {f for r in report.get('_via_affected_new_refs', ()) if (f := to_filtered(r)) is not None}
    changed_snapshots = list(report.get('_changed_snapshots', ()))
    dropped_coords = report.get('_dropped_coord_rows', {})
    die_map = report.get('_die_map', None)

    cfg = ViewSettings.from_dict(project.get('settings'))
    # Merge authoritative ignored_reconstruction refs (already in filtered space after area_filter.apply).
    ign_block = project.get('ignored_reconstruction')
    if isinstance(ign_block, dict) and (ign_block.get('sha256'), ign_block.get('top_cell')) == (data.sha256, data.top_name):
        valid_ign = {(str(r[0]), int(r[1])) for r in ign_block.get('refs', ())
                     if _is_ref(r) and r[0] in cache.layers and 0 <= int(r[1]) < len(cache.layers[r[0]]['geometry'])}
        if valid_ign:
            cfg = replace(cfg, reconstruction_ignored=tuple(sorted(set(cfg.reconstruction_ignored) | valid_ign)))
    has_boxes = bool(cfg.reconstruction_boxes or cfg.reconstruction_angle_boxes)
    if not changed_snapshots and not dropped_coords and not changed_vias_filt and not via_affected_filt and not has_boxes:
        return project, _public_report(report)

    params = Parameters.from_dict(project.get('parameters', {}), require_rdl=False)
    motions = {k: default_motion(r) for k, r in roles.items()}
    model = ContactModel(data, case, roles, case['connections'], cache=cache, motions=motions, parameters=params)
    rules = FixedRules(model, params, cfg)
    zero_states = np.zeros((len(case['dies']), 3))
    tol = max(data.dbu_um, 1e-4)
    shared_plan_pool = {}

    # Gather moving & fixed vias per fixed-RDL ref in the NEW drawing.
    stays = []
    for key, role in roles.items():
        if role != '固定过孔' or key not in cache.layers:
            continue
        for i, poly in enumerate(cache.layers[key]['geometry']):
            nid = model.ids.get((key, i))
            if nid is not None:
                stays.append(dict(key=key, index=i, poly=poly, net=int(model.nodes[nid]['net'])))

    moving_by_rdl = defaultdict(list)
    for key, role in roles.items():
        if role != '运动过孔' or key not in cache.layers:
            continue
        owners = case['ownership'].get(key, ())
        for i, poly in enumerate(cache.layers[key]['geometry']):
            owner = int(owners[i]) if i < len(owners) else -1
            if owner < 0:
                continue
            for target_layer, target_idx in case['connections'].fixed_interfaces(key, i):
                if roles.get(target_layer) == '固定RDL':
                    moving_by_rdl[target_layer, target_idx].append(dict(key=key, index=i, poly=poly, owner=owner))

    # Build snapshot lookup by (layer, index) for unchanged shapes in case a touching via changed.
    snap_by_new_filt = {}
    proj_snap = project.get('partition_snapshot')
    if isinstance(proj_snap, dict):
        for entry in proj_snap.get('shapes', ()):
            fref = to_filtered(tuple(entry['ref']))
            if fref is not None:
                snap_by_new_filt[fref] = entry

    # Detect unchanged fixed-RDL shapes touched by a modified/new via (moving or fixed).
    if changed_vias_filt:
        for layer in sorted(rdl_layers):
            geoms = cache.layers[layer]['geometry']
            tree = shapely.STRtree(geoms)
            for vkey, vidx in changed_vias_filt:
                if vkey not in cache.layers or vidx >= len(cache.layers[vkey]['geometry']):
                    continue
                vpoly = cache.layers[vkey]['geometry'][vidx]
                for gi in tree.query(vpoly, predicate='intersects'):
                    fref = (layer, int(gi))
                    if fref in unchanged_filt:
                        via_affected_filt.add(fref)

    restored_count = 0
    regenerated_count = 0
    regenerated_refs = set()
    restored_frames = []

    # Step 2A: Batch-check unchanged RDL shapes whose touching via changed/added.
    via_probe_refs = sorted(r for r in via_affected_filt if r in model.ids)
    if via_probe_refs:
        probe_pieces_by_ref = defaultdict(list)
        probe_failed = False
        probe_solver = _scoped_solver(model, params, cfg, via_probe_refs, plan_pool=shared_plan_pool)
        try:
            frame = probe_solver.frame(zero_states, targets=set(via_probe_refs), diagnostics=False, _raw=True)
            for q in frame.get('pieces', ()):
                probe_pieces_by_ref[q['layer'], q['index']].append(q)
        except (ValueError, shapely.errors.GEOSException):
            probe_failed = True
        finally:
            probe_solver.close()
        for ref in via_probe_refs:
            cancel_check()
            entry = snap_by_new_filt.get(ref)
            still_ok = False
            if not probe_failed:
                pieces = probe_pieces_by_ref.get(ref, ())
                if pieces and all(q.get('valid', True) and not q.get('box_invalid') for q in pieces):
                    if entry is None or not entry.get('zones'):
                        still_ok = True
                    else:
                        a_geoms = [
                            q['nominal_regions']['A'] for q in pieces
                            if (q.get('nominal_regions') or {}).get('A') is not None
                            and not q['nominal_regions']['A'].is_empty
                        ]
                        actual_union = shapely.union_all(a_geoms) if a_geoms else shapely.Polygon()
                        expected_area = sum(float(z.get('area', 0.0)) for z in entry['zones'])
                        pts_ok = (not actual_union.is_empty and all(
                            actual_union.buffer(tol * 2).covers(shapely.Point(float(z['point'][0]), float(z['point'][1])))
                            for z in entry['zones']))
                        area_ok = expected_area > 0 and abs(actual_union.area - expected_area) <= max(tol * tol * 16, expected_area * 0.05)
                        still_ok = bool(pts_ok and area_ok)
            if still_ok:
                continue
            # Current route identity no longer matches -> attempt geometric seam recovery from saved snapshot.
            if entry is not None and entry.get('zones'):
                entry_copy = deepcopy(entry)
                entry_copy['_die_remapped'] = True
                if not entry_copy.get('between'):
                    entry_copy['between'] = [[float(r[2]), float(r[3]), str(r[4])]
                                             for r in cfg.reconstruction_between_overrides if r[:2] == ref]
                if not entry_copy.get('endpoints'):
                    entry_copy['endpoints'] = [[float(r[2]), float(r[3]), str(r[4])]
                                               for r in cfg.reconstruction_endpoint_overrides if r[:2] == ref]
                changed_snapshots.append(entry_copy)
                unchanged_filt.discard(ref)
                cfg = _clear_ref_edits(cfg, ref)
            else:
                cfg = _clear_ref_edits(cfg, ref)
                regenerated_count += 1
                regenerated_refs.add(ref)

    # Step 2B: Convert legacy dropped 'abc' rows (for projects saved before partition_snapshot) into synthetic snapshots.
    if dropped_coords.get('reconstruction_added'):
        by_old = defaultdict(list)
        for row in dropped_coords['reconstruction_added']:
            if len(row) >= 8 and row[5] == 'abc':
                by_old[tuple(row[:2])].append(row)
        between_by_old = defaultdict(list)
        for row in dropped_coords.get('reconstruction_between_overrides', ()):
            between_by_old[tuple(row[:2])].append([float(row[2]), float(row[3]), str(row[4])])
        endpoint_by_old = defaultdict(list)
        for row in dropped_coords.get('reconstruction_endpoint_overrides', ()):
            endpoint_by_old[tuple(row[:2])].append([float(row[2]), float(row[3]), str(row[4])])
        existing_old = {tuple(e['ref']) for e in changed_snapshots}
        for old_ref, rows in by_old.items():
            if old_ref in existing_old:
                continue
            zones = []
            for row in rows:
                near = shapely.LineString(row[6])
                far = shapely.LineString(row[7])
                zones.append(dict(
                    near=[list(map(float, near.coords[0])), list(map(float, near.coords[-1]))],
                    far=[list(map(float, far.coords[0])), list(map(float, far.coords[-1]))],
                    point=[float(row[2]), float(row[3])],
                    area=max(near.length, far.length) * max(near.distance(far), tol * 8),
                    die=0,
                    hinge=False,
                    boxed=False,
                    imported_abc=True,
                ))
            changed_snapshots.append(dict(
                ref=list(old_ref),
                status='partitioned',
                zones=zones,
                between=between_by_old.get(old_ref, []),
                endpoints=endpoint_by_old.get(old_ref, []),
            ))

    # Step 2C: Route each saved zone and override individually to the matching unmatched
    # fixed-RDL polygon so both split and merged modified polygons recover cleanly.
    trees = {layer: shapely.STRtree(cache.layers[layer]['geometry']) for layer in rdl_layers}
    grouped_candidates = defaultdict(lambda: dict(zones=[], between=[], endpoints=[]))
    for entry in changed_snapshots:
        cancel_check()
        old_ref = tuple(entry.get('ref', ()))
        if len(old_ref) != 2:
            continue
        layer = old_ref[0]
        if layer not in trees:
            continue
        status = entry.get('status')
        zones = entry.get('zones') or []
        if status != 'partitioned' or not zones:
            # Modified ignored/orphan shapes are re-evaluated automatically.
            if status in ('ignored_static', 'ignored_following'):
                regenerated_count += 1
            continue

        tree = trees[layer]
        matched_refs = set()
        for z in zones:
            pt = shapely.Point(float(z['point'][0]), float(z['point'][1]))
            hits = [(layer, int(gi)) for gi in tree.query(pt, predicate='dwithin', distance=tol * 2)
                    if (layer, int(gi)) not in unchanged_filt]
            if len(hits) == 1:
                grouped_candidates[hits[0]]['zones'].append(z)
                matched_refs.add(hits[0])
            elif len(hits) > 1:
                best = min(hits, key=lambda r: (cache.layers[r[0]]['geometry'][r[1]].distance(pt), r[1]))
                grouped_candidates[best]['zones'].append(z)
                matched_refs.add(best)
        if not matched_refs:
            regenerated_count += 1
            continue
        already_remapped = bool(entry.get('_die_remapped'))
        for cname in ('between', 'endpoints'):
            for crow in (entry.get(cname) or ()):
                pt = shapely.Point(float(crow[0]), float(crow[1]))
                tagged = [crow[0], crow[1], crow[2], already_remapped]
                hits = [(layer, int(gi)) for gi in tree.query(pt, predicate='dwithin', distance=tol * 2)
                        if (layer, int(gi)) in matched_refs]
                if len(hits) == 1:
                    grouped_candidates[hits[0]][cname].append(tagged)
                elif len(hits) > 1:
                    best = min(hits, key=lambda r: (cache.layers[r[0]]['geometry'][r[1]].distance(pt), r[1]))
                    grouped_candidates[best][cname].append(tagged)

    handled_new = set(grouped_candidates)
    for new_ref in sorted(grouped_candidates):
        cancel_check()
        bucket = grouped_candidates[new_ref]
        if new_ref not in model.ids:
            regenerated_count += 1
            continue
        source = cache.layers[new_ref[0]]['geometry'][new_ref[1]]
        rdl_net = int(model.nodes[model.ids[new_ref]]['net'])
        m_vias = moving_by_rdl.get(new_ref, ())
        f_vias = [v for v in stays if v['net'] == rdl_net and source.intersects(v['poly'])]
        if not m_vias:
            # Modified shape no longer connects to any moving via -> drop stale edits/snapshot.
            cfg = _clear_ref_edits(cfg, new_ref, exclude_box=has_boxes)
            regenerated_refs.add(new_ref)
            continue

        recovered = _validate_zones_on_shape(
            source, bucket['zones'], m_vias, f_vias, data.dbu_um, tol, cfg.reconstruction_allow_moving_pad,
        )
        if not recovered:
            cfg = _clear_ref_edits(cfg, new_ref, exclude_box=has_boxes)
            regenerated_count += 1
            regenerated_refs.add(new_ref)
            continue

        # Try native RoutePlan restoration first, then validated editable ABC seams.
        installed, verify_frame = _try_install_native(
            model, params, cfg, new_ref, recovered, zero_states, tol, plan_pool=shared_plan_pool,
        )
        if installed is None:
            installed, verify_frame = _try_install_abc(
                model, params, cfg, new_ref, recovered, m_vias, f_vias, zero_states, tol, plan_pool=shared_plan_pool,
            )
        if installed is not None and verify_frame is not None:
            cfg = _restore_coord_overrides(
                installed, new_ref, verify_frame,
                bucket['between'], bucket['endpoints'], die_map,
            )
            restored_count += 1
            restored_frames.append((new_ref, verify_frame))
        else:
            cfg = _clear_ref_edits(cfg, new_ref, exclude_box=has_boxes)
            regenerated_count += 1
            regenerated_refs.add(new_ref)

    # Step 2D: Check modified shapes intersecting world-coordinate boxes that became box_invalid.
    if has_boxes:
        from .manual_regions import ordered_boxes_by_source
        box_map = ordered_boxes_by_source(model, cfg)
        modified_boxed = [ref for ref in sorted(box_map)
                          if ref in model.ids and ref not in unchanged_filt
                          and ref not in handled_new and ref not in set(cfg.reconstruction_box_excluded)]
        if modified_boxed:
            box_solver = _scoped_solver(model, params, cfg, modified_boxed, plan_pool=shared_plan_pool)
            try:
                bframe = box_solver.frame(zero_states, targets=set(modified_boxed), diagnostics=False, _raw=True)
                bad_refs = {(q['layer'], q['index']) for q in bframe['pieces'] if q.get('box_invalid')}
                if bad_refs:
                    cfg = replace(cfg, reconstruction_box_excluded=tuple(sorted(set(cfg.reconstruction_box_excluded) | bad_refs)))
                    regenerated_count += len(bad_refs)
                    regenerated_refs.update(bad_refs)
            except (ValueError, shapely.errors.GEOSException):
                pass
            finally:
                box_solver.close()

    # Bind trace widths using per-net rules & sync ignored_reconstruction block.
    cfg = cfg.bind_trace_widths(lambda ref: rules.for_ref(*ref).line_width_um)
    updated = dict(project, settings=asdict(cfg))
    if updated.get('ignored_reconstruction') is not None:
        updated['ignored_reconstruction'] = dict(
            sha256=data.sha256,
            top_cell=data.top_name,
            refs=[list(r) for r in cfg.reconstruction_ignored],
        )
    if isinstance(updated.get('partition_snapshot'), dict):
        filt_to_src = {v: k for k, v in src_to_filt.items()}
        drop_src = {filt_to_src.get(r, r) for r in regenerated_refs}
        restored_shapes = []
        for fref, vframe in restored_frames:
            drop_src.add(filt_to_src.get(fref, fref))
            sub = partition_snapshot(data, {'reconstruction': vframe}, updated, settings_filtered=True)
            if isinstance(sub, dict):
                restored_shapes.extend(sub.get('shapes', ()))
        kept_shapes = [e for e in updated['partition_snapshot'].get('shapes', ())
                       if tuple(e.get('ref', ())) not in drop_src]
        updated['partition_snapshot'] = dict(
            updated['partition_snapshot'],
            shapes=kept_shapes + restored_shapes,
        )

    final_report = _public_report(report)
    final_report['partitions_restored'] = restored_count
    final_report['partitions_regenerated'] = regenerated_count
    return updated, final_report


def _public_report(report):
    return {k: v for k, v in report.items() if not k.startswith('_')}
