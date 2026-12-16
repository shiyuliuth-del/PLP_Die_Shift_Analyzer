"""Fast, exact full-face minimum line width and line spacing measurement.

Measures the narrowest actual metal width (W) and metal spacing (S) across the
entire metal plane of a package (both rigid and deformed copper, both same-net
and inter-net gaps). Rigid nets and same-owner rigid net pairs are cached once
per session/checker so per-package overhead stays a few milliseconds.
"""
from collections import OrderedDict, defaultdict
import math
import numpy as np
import shapely
from .resources import cancel_check


def _edge_pair_dist_dbu(x, y):
    """Exact unsigned Euclidean distance between two KLayout edges in DBU."""
    if not x.is_degenerate() and not y.is_degenerate() and x.intersects(y):
        return 0.0
    # Exact segment-to-segment distance in integer DBU coordinates.
    def pt_seg(px, py, ax, ay, bx, by):
        dx, dy = bx - ax, by - ay
        dd = dx * dx + dy * dy
        if dd == 0:
            return math.hypot(px - ax, py - ay)
        t = ((px - ax) * dx + (py - ay) * dy) / dd
        if t < 0.0:
            t = 0.0
        elif t > 1.0:
            t = 1.0
        return math.hypot(px - (ax + t * dx), py - (ay + t * dy))

    return min(
        pt_seg(x.p1.x, x.p1.y, y.p1.x, y.p1.y, y.p2.x, y.p2.y),
        pt_seg(x.p2.x, x.p2.y, y.p1.x, y.p1.y, y.p2.x, y.p2.y),
        pt_seg(y.p1.x, y.p1.y, x.p1.x, x.p1.y, x.p2.x, x.p2.y),
        pt_seg(y.p2.x, y.p2.y, x.p1.x, x.p1.y, x.p2.x, x.p2.y),
    )


def _min_edge_pair_um(pairs, dbu, *, filter_staircase=True):
    """Extract minimum valid non-adjacent pair distance in um from KLayout EdgePairs."""
    best = None
    for pair in pairs.each():
        x, y = pair.first, pair.second
        if x.p1 == y.p1 or x.p1 == y.p2 or x.p2 == y.p1 or x.p2 == y.p2:
            continue
        if not x.is_degenerate() and not y.is_degenerate():
            dist_dbu = float(pair.distance())
            if dist_dbu <= 0.0:
                dist_dbu = _edge_pair_dist_dbu(x, y)
        else:
            dist_dbu = _edge_pair_dist_dbu(x, y)
        # Skip sub-5-DBU quantization staircase micro-steps on rounded arc tips
        # (e.g., two 1-nm edges 5 nm apart at a discretized circle endpoint) while
        # preserving every real trace neck and narrow copper feature.
        if filter_staircase and dist_dbu <= 20.0 and x.length() <= 5.0 and y.length() <= 5.0:
            continue
        if best is None or dist_dbu < best:
            best = dist_dbu
    return None if best is None else best * dbu


def _geom_to_kdb_region(kdb, geom, dbu):
    inv = 1.0 / dbu
    reg = kdb.Region()
    Point = kdb.Point
    Polygon = kdb.Polygon
    for part in shapely.get_parts(geom):
        if part.is_empty or part.geom_type != 'Polygon':
            continue
        ext = np.rint(np.asarray(part.exterior.coords[:-1]) * inv).astype(np.int64)
        if len(ext) < 3:
            continue
        poly = Polygon([Point(px, py) for px, py in ext.tolist()])
        for hole in part.interiors:
            hxy = np.rint(np.asarray(hole.coords[:-1]) * inv).astype(np.int64)
            if len(hxy) >= 3:
                poly.insert_hole([Point(px, py) for px, py in hxy.tolist()])
        reg.insert(poly)
    reg.merge()
    return reg


def _klayout_region_min_ws(kdb, reg, dbu, *, w_ceiling_um=None, s_ceiling_um=None, start_um=20.0, return_caps=False):
    """Find exact minimum internal width and same-polygon space/notch on a KLayout Region.

    When w_ceiling_um / s_ceiling_um is given, only checks below that ceiling (returns None
    if the region has no feature narrower than the ceiling, guaranteeing fast O(N) early exit).
    """
    if reg.is_empty():
        return (None, None, math.inf, math.inf) if return_caps else (None, None)
    box = reg.bbox()
    diag_dbu = max(1, int(math.ceil(math.hypot(box.width(), box.height()))) + 2)
    opts = dict(whole_edges=False, ignore_angle=5.0 + 1e-8, metrics=kdb.Region.Projection, shielded=False)

    def probe(kind, ceiling_um):
        if ceiling_um is not None:
            if ceiling_um <= 0.0:
                return None, 0.0
            d_dbu = max(1, int(math.ceil(ceiling_um / dbu - 1e-6)))
            pairs = getattr(reg, kind + '_check')(d_dbu, **opts)
            verified = math.inf if d_dbu >= diag_dbu else d_dbu * dbu
            if pairs.is_empty():
                return None, verified
            return _min_edge_pair_um(pairs, dbu, filter_staircase=True), verified
        # No ceiling yet: start near rule width/space and double gently (capped to avoid O(N^2) blowups
        # on single-polygon nets that genuinely have zero internal notches!).
        d_dbu = max(4, int(math.ceil(max(start_um, 5.0) / dbu)))
        max_cap = min(diag_dbu, max(d_dbu * 8, int(math.ceil(500.0 / dbu))))
        while True:
            cancel_check()
            cap = min(d_dbu, max_cap)
            pairs = getattr(reg, kind + '_check')(cap, **opts)
            verified = math.inf if cap >= diag_dbu else cap * dbu
            if not pairs.is_empty():
                found = _min_edge_pair_um(pairs, dbu, filter_staircase=True)
                if found is not None:
                    return found, verified
            if cap >= max_cap:
                return None, verified
            d_dbu *= 2

    wv, wc = probe('width', w_ceiling_um)
    sv, sc = probe('space', s_ceiling_um)
    return (wv, sv, wc, sc) if return_caps else (wv, sv)


def _shapely_geom_min_ws(geom, dbu, *, w_ceiling_um=None, s_ceiling_um=None):
    """Pure-Shapely fallback for environments without in-process klayout.db."""
    from .drc_actual import segments
    if geom.is_empty:
        return None, None
    aa, bb, units = segments(geom.wkb)
    n = len(aa)
    if n < 2:
        return None, None
    cos_lim = math.cos(math.radians(5.0))
    min_w = w_ceiling_um
    min_s = s_ceiling_um
    lines = [shapely.LineString([aa[i], bb[i]]) for i in range(n)]
    tree = shapely.STRtree(lines)
    max_search = max(
        (v for v in (min_w, min_s) if v is not None),
        default=float(math.hypot(geom.bounds[2] - geom.bounds[0], geom.bounds[3] - geom.bounds[1])),
    )
    pairs = tree.query(lines, predicate='dwithin', distance=max_search + dbu)
    for idx in range(pairs.shape[1]):
        i, j = int(pairs[0, idx]), int(pairs[1, idx])
        if j <= i:
            continue
        if abs(float(units[i] @ units[j])) < cos_lim:
            continue
        if lines[i].intersects(lines[j]):
            continue
        d = float(lines[i].distance(lines[j]))
        if d <= 0.0:
            continue
        from shapely.ops import nearest_points
        pa, pb = nearest_points(lines[i], lines[j])
        mid = shapely.Point(0.5 * (pa.x + pb.x), 0.5 * (pa.y + pb.y))
        if geom.contains(mid):
            if min_w is None or d < min_w:
                min_w = d
        else:
            if min_s is None or d < min_s:
                min_s = d
    return (None if min_w == w_ceiling_um else min_w), (None if min_s == s_ceiling_um else min_s)


def _try_kdb():
    try:
        import klayout.db as kdb
        return kdb
    except Exception:
        return None


def _net_min_ws(geom, dbu, *, w_ceiling_um=None, s_ceiling_um=None, start_um=20.0, wkb=None, return_caps=False):
    if geom is None or geom.is_empty:
        return (None, None, math.inf, math.inf) if return_caps else (None, None)
    kdb = _try_kdb()
    if kdb is not None:
        reg = None
        if wkb is not None:
            from .native_backend import cached_kdb_region
            reg = cached_kdb_region(wkb, dbu)
        if reg is None:
            reg = _geom_to_kdb_region(kdb, geom, dbu)
        return _klayout_region_min_ws(kdb, reg, dbu, w_ceiling_um=w_ceiling_um, s_ceiling_um=s_ceiling_um,
                                      start_um=start_um, return_caps=return_caps)
    wv, sv = _shapely_geom_min_ws(geom, dbu, w_ceiling_um=w_ceiling_um, s_ceiling_um=s_ceiling_um)
    if return_caps:
        return (wv, sv,
                math.inf if w_ceiling_um is None else max(0.0, float(w_ceiling_um)),
                math.inf if s_ceiling_um is None else max(0.0, float(s_ceiling_um)))
    return wv, sv


def _apply_native_ws_bounds(wkb, dbu, min_w, min_s):
    """Consult recent native DRC width_space results to avoid redundant KLayout checks."""
    from .native_backend import cached_ws_bounds
    hit = cached_ws_bounds(wkb, dbu)
    if hit is None:
        return min_w, min_s, True, True, None, None, 0.0, 0.0
    w_known, s_known, w_chk_dbu, s_chk_dbu = hit
    w_chk_um = w_chk_dbu * dbu if w_chk_dbu > 0 else 0.0
    s_chk_um = s_chk_dbu * dbu if s_chk_dbu > 0 else 0.0
    if w_known is not None:
        if min_w is None or w_known < min_w:
            min_w = w_known
        need_w = False
    elif min_w is not None and (min_w <= 0.0 or (w_chk_dbu > 0 and max(1, int(math.ceil(min_w / dbu - 1e-6))) <= w_chk_dbu)):
        need_w = False
    else:
        need_w = True
    if s_known is not None:
        if min_s is None or s_known < min_s:
            min_s = s_known
        need_s = False
    elif min_s is not None and (min_s <= 0.0 or (s_chk_dbu > 0 and max(1, int(math.ceil(min_s / dbu - 1e-6))) <= s_chk_dbu)):
        need_s = False
    else:
        need_s = True
    return min_w, min_s, need_w, need_s, w_known, s_known, w_chk_um, s_chk_um


def measure_nets_min_ws(checker, nets, dbu, start_um=20.0):
    """Exact full-face minimum line width and line spacing across all metal planes in `nets`.

    Establishes a tight spacing upper bound first via fast STRtree inter-net queries,
    caches immutable rigid-net / rigid-pair values once per checker, and checks only
    below the tight running ceiling so per-package overhead stays a few milliseconds.
    """
    if not nets:
        return None, None
    rigid_net_cache = getattr(checker, '_ws_rigid_nets', None)
    if rigid_net_cache is None:
        rigid_net_cache = {}
        checker._ws_rigid_nets = rigid_net_cache
    rigid_pair_cache = getattr(checker, '_ws_rigid_pairs', None)
    if rigid_pair_cache is None:
        rigid_pair_cache = {}
        checker._ws_rigid_pairs = rigid_pair_cache
    deformed_cache = getattr(checker, '_ws_deformed_nets', None)
    if deformed_cache is None:
        deformed_cache = OrderedDict()
        checker._ws_deformed_nets = deformed_cache

    min_w = None
    min_s = None
    deformed_nets = []
    planes = defaultdict(list)
    for idx, net in enumerate(nets):
        g = net.get('geometry')
        if g is None or g.is_empty:
            continue
        planes[net['key'][0]].append(idx)

    # Pass 1: Fast inter-net spacing via STRtree (immediately gives a tight min_s bound ~10-20 um
    # so subsequent KLayout space_check calls never expand to huge search radii!).
    for plane_indices in planes.values():
        if len(plane_indices) < 2:
            continue
        geoms = [nets[i]['geometry'] for i in plane_indices]
        tree = shapely.STRtree(geoms)
        if min_s is None or min_s > 0.0:
            overlaps = tree.query(geoms, predicate='intersects')
            for k in range(overlaps.shape[1]):
                a_i, b_i = int(overlaps[0, k]), int(overlaps[1, k])
                if b_i > a_i:
                    min_s = 0.0
                    break
        if min_s == 0.0:
            continue
        d_probe = min_s + dbu if min_s is not None else max(start_um * 1.5, 25.0)
        b_all = shapely.bounds(geoms)
        if not np.all(np.isfinite(b_all)):
            continue
        span = float(math.hypot(float(b_all[:, 2].max() - b_all[:, 0].min()),
                                float(b_all[:, 3].max() - b_all[:, 1].min()))) + 1.0
        if not math.isfinite(span) or span <= 0.0:
            continue
        while True:
            cancel_check()
            cap = min(d_probe, span)
            near = tree.query(geoms, predicate='dwithin', distance=cap)
            found_any = False
            for k in range(near.shape[1]):
                a_i, b_i = int(near[0, k]), int(near[1, k])
                if b_i <= a_i:
                    continue
                found_any = True
                if min_s is not None:
                    # Exact bounding-box lower bound skips distant pairs as min_s tightens.
                    dx_b = max(0.0, float(b_all[b_i, 0] - b_all[a_i, 2]), float(b_all[a_i, 0] - b_all[b_i, 2]))
                    dy_b = max(0.0, float(b_all[b_i, 1] - b_all[a_i, 3]), float(b_all[a_i, 1] - b_all[b_i, 3]))
                    if dx_b * dx_b + dy_b * dy_b >= min_s * min_s:
                        continue
                na, nb = nets[plane_indices[a_i]], nets[plane_indices[b_i]]
                same_rigid = (na['rigid'] and nb['rigid']
                              and (na['owner'] == nb['owner']
                                   or (na['matrix'] is not None and nb['matrix'] is not None
                                       and np.allclose(na['matrix'], nb['matrix'], rtol=0, atol=dbu * 1e-7))))
                if same_rigid:
                    pkey = (na['refs'], nb['refs']) if na['refs'] <= nb['refs'] else (nb['refs'], na['refs'])
                    d = rigid_pair_cache.get(pkey)
                    if d is None:
                        d = float(na['original'].distance(nb['original']))
                        rigid_pair_cache[pkey] = d
                else:
                    d = float(geoms[a_i].distance(geoms[b_i]))
                if min_s is None or d < min_s:
                    min_s = d
                    if min_s == 0.0:
                        break
            if min_s is not None or found_any or cap >= span or d_probe >= span:
                break
            d_probe *= 2.0

    # Pass 2: Rigid nets (cached once per checker; check strictly below tight running bounds!).
    # First pre-seed (min_w, min_s) from already-cached rigid nets so Pose 2..N starts with
    # tight bounds immediately and skips 100% of previously verified rigid nets!
    rigid_wkbs = []
    for net in nets:
        g = net.get('geometry')
        if g is None or g.is_empty:
            continue
        if not net['rigid']:
            deformed_nets.append(net)
            continue
        if net['original'] is None or net['original'].is_empty:
            continue
        wkb = net['original'].wkb
        rigid_wkbs.append((net, wkb))
        cached = rigid_net_cache.get((wkb, dbu))
        if cached is not None:
            if cached[0] is not None and (min_w is None or cached[0] < min_w):
                min_w = cached[0]
            if cached[1] is not None and (min_s is None or cached[1] < min_s):
                min_s = cached[1]

    for net, wkb in rigid_wkbs:
        rkey = (wkb, dbu)
        cached = rigid_net_cache.get(rkey)
        need_w = cached is None or (cached[0] is None and (min_w is None or min_w > cached[2]))
        need_s = cached is None or (cached[1] is None and (min_s is None or min_s > cached[3]))
        old_w, old_s, old_wc, old_sc = cached if cached is not None else (None, None, 0.0, 0.0)
        if need_w or need_s:
            min_w, min_s, nat_nw, nat_ns, hit_w, hit_s, w_chk_um, s_chk_um = _apply_native_ws_bounds(wkb, dbu, min_w, min_s)
            if hit_w is not None and (old_w is None or hit_w < old_w):
                old_w = hit_w
            if hit_s is not None and (old_s is None or hit_s < old_s):
                old_s = hit_s
            old_wc = max(old_wc, w_chk_um)
            old_sc = max(old_sc, s_chk_um)
            need_w = need_w and nat_nw
            need_s = need_s and nat_ns
            if not need_w and not need_s:
                cached = (old_w, old_s, old_wc, old_sc)
                rigid_net_cache[rkey] = cached
        if need_w or need_s:
            cancel_check()
            w_cap = min_w if need_w else 0.0
            s_cap = min_s if need_s else 0.0
            w_val, s_val, w_ver, s_ver = _net_min_ws(
                net['original'], dbu,
                w_ceiling_um=w_cap if need_w else 0.0,
                s_ceiling_um=s_cap if need_s else 0.0,
                start_um=start_um,
                wkb=wkb,
                return_caps=True,
            )
            new_w = w_val if (need_w and w_val is not None) else old_w
            new_s = s_val if (need_s and s_val is not None) else old_s
            new_wc = max(old_wc, w_ver if need_w else 0.0)
            new_sc = max(old_sc, s_ver if need_s else 0.0)
            cached = (new_w, new_s, new_wc, new_sc)
            rigid_net_cache[rkey] = cached
        w_val, s_val = cached[0], cached[1]
        if w_val is not None and (min_w is None or w_val < min_w):
            min_w = w_val
        if s_val is not None and (min_s is None or s_val < min_s):
            min_s = s_val

    # Pass 3: Deformed nets checked strictly below tight running (min_w, min_s) ceilings!
    for net in deformed_nets:
        cancel_check()
        geom = net['geometry']
        wkb = geom.wkb
        min_w, min_s, need_w, need_s, hit_w, hit_s, w_chk_um, s_chk_um = _apply_native_ws_bounds(wkb, dbu, min_w, min_s)
        dkey = (wkb, dbu)
        cached = deformed_cache.get(dkey)
        old_w, old_s, old_wc, old_sc = cached if cached is not None else (None, None, 0.0, 0.0)
        if hit_w is not None and (old_w is None or hit_w < old_w):
            old_w = hit_w
        if hit_s is not None and (old_s is None or hit_s < old_s):
            old_s = hit_s
        old_wc = max(old_wc, w_chk_um)
        old_sc = max(old_sc, s_chk_um)
        if cached is not None:
            deformed_cache.move_to_end(dkey)
            if old_w is not None and (min_w is None or old_w < min_w):
                min_w = old_w
            if old_s is not None and (min_s is None or old_s < min_s):
                min_s = old_s
            if old_w is not None or (min_w is not None and min_w <= old_wc):
                need_w = False
            if old_s is not None or (min_s is not None and min_s <= old_sc):
                need_s = False
        if not need_w and not need_s:
            continue
        w_cap = min_w if need_w else 0.0
        s_cap = min_s if need_s else 0.0
        w_val, s_val, w_ver, s_ver = _net_min_ws(
            geom, dbu,
            w_ceiling_um=w_cap,
            s_ceiling_um=s_cap,
            start_um=start_um,
            wkb=wkb,
            return_caps=True,
        )
        new_w = w_val if (need_w and w_val is not None) else old_w
        new_s = s_val if (need_s and s_val is not None) else old_s
        new_wc = max(old_wc, w_ver if need_w else 0.0)
        new_sc = max(old_sc, s_ver if need_s else 0.0)
        deformed_cache[dkey] = (new_w, new_s, new_wc, new_sc)
        if len(deformed_cache) > 2048:
            deformed_cache.popitem(last=False)
        if w_val is not None and (min_w is None or w_val < min_w):
            min_w = w_val
        if s_val is not None and (min_s is None or s_val < min_s):
            min_s = s_val

    return (
        None if min_w is None else round(float(min_w), 4),
        None if min_s is None else round(float(min_s), 4),
    )


def measure_polygons_min_ws(polygons_by_plane, dbu, start_um=20.0, *, w_ceiling_um=None, s_ceiling_um=None):
    """Standalone exact full-face min width & spacing from {plane: [shapely/coord polys]}.

    When w_ceiling_um / s_ceiling_um is supplied, checks only below those tight running bounds,
    dramatically accelerating multi-package scans where Package 1 establishes the baseline W/S.
    """
    if not polygons_by_plane:
        return None, None
    kdb = _try_kdb()
    min_w = w_ceiling_um
    min_s = s_ceiling_um
    found_w = False
    found_s = False
    inv = 1.0 / dbu
    for plane, polys in polygons_by_plane.items():
        if not polys:
            continue
        cancel_check()
        if kdb is not None:
            reg = kdb.Region()
            Point = kdb.Point
            Polygon = kdb.Polygon
            for item in polys:
                if hasattr(item, 'geom_type'):
                    for part in shapely.get_parts(item):
                        if part.is_empty or part.geom_type != 'Polygon':
                            continue
                        ext = np.rint(np.asarray(part.exterior.coords[:-1]) * inv).astype(np.int64)
                        if len(ext) < 3:
                            continue
                        p = Polygon([Point(px, py) for px, py in ext.tolist()])
                        for hole in part.interiors:
                            hxy = np.rint(np.asarray(hole.coords[:-1]) * inv).astype(np.int64)
                            if len(hxy) >= 3:
                                p.insert_hole([Point(px, py) for px, py in hxy.tolist()])
                        reg.insert(p)
                else:
                    arr = np.rint(np.asarray(item, dtype=np.float64) * inv).astype(np.int64)
                    if len(arr) >= 3:
                        reg.insert(Polygon([Point(px, py) for px, py in arr.tolist()]))
            reg.merge()
            w_val, s_val = _klayout_region_min_ws(
                kdb, reg, dbu, w_ceiling_um=min_w, s_ceiling_um=min_s, start_um=start_um
            )
            if w_val is not None and (min_w is None or w_val < min_w):
                min_w = w_val
                found_w = True
            if s_val is not None and (min_s is None or s_val < min_s):
                min_s = s_val
                found_s = True
        else:
            geoms = [p if hasattr(p, 'geom_type') else shapely.Polygon(p) for p in polys]
            merged = shapely.union_all([g for g in geoms if not g.is_empty])
            w_val, s_val = _shapely_geom_min_ws(merged, dbu, w_ceiling_um=min_w, s_ceiling_um=min_s)
            if w_val is not None and (min_w is None or w_val < min_w):
                min_w = w_val
                found_w = True
            if s_val is not None and (min_s is None or s_val < min_s):
                min_s = s_val
                found_s = True
    out_w = min_w if (w_ceiling_um is None or found_w) else None
    out_s = min_s if (s_ceiling_um is None or found_s) else None
    return (
        None if out_w is None else round(float(out_w), 4),
        None if out_s is None else round(float(out_s), 4),
    )


def _measure_ws_chunk(pkg_planes_list, dbu, w_ceiling_um, s_ceiling_um):
    """Worker-process batch exact full-face W/S over a slice of deduplicated package planes."""
    min_w = w_ceiling_um
    min_s = s_ceiling_um
    found_w = False
    found_s = False
    for by_plane in pkg_planes_list:
        mw, ms = measure_polygons_min_ws(by_plane, dbu, w_ceiling_um=min_w, s_ceiling_um=min_s)
        if mw is not None and (min_w is None or mw < min_w):
            min_w = mw
            found_w = True
        if ms is not None and (min_s is None or ms < min_s):
            min_s = ms
            found_s = True
    out_w = min_w if (w_ceiling_um is None or found_w) else None
    out_s = min_s if (s_ceiling_um is None or found_s) else None
    return out_w, out_s


def measure_layout_packages_ws(layout, rdl_layers, *, stop=None, w_ceiling_um=None, s_ceiling_um=None,
                               pool=None, workers=1, heartbeat=None):
    """Fast deduplicated (and optionally multi-core) full-face min W/S across Package_* cells."""
    import hashlib
    import struct
    from .worker_health import PoolWatch, tick_heartbeat

    if not rdl_layers:
        return None, None
    rdl_set = set(map(tuple, rdl_layers))
    pkgs = [c for c in layout.cells if c.name.startswith('Package_')]
    if not pkgs:
        return None, None
    dbu = layout.precision / layout.unit
    min_w = w_ceiling_um
    min_s = s_ceiling_um
    found_w = False
    found_s = False
    seen = set()
    unique_planes = []
    pack_hdr = struct.Struct('<III').pack
    for pkg in pkgs:
        if stop is not None and stop.is_set():
            return None, None
        by_plane = {}
        sig = hashlib.sha1()
        for poly in pkg.get_polygons():
            lk = (poly.layer, poly.datatype)
            if lk in rdl_set:
                pts = poly.points
                by_plane.setdefault(poly.layer, []).append(pts)
                sig.update(pack_hdr(poly.layer, poly.datatype, len(pts)))
                sig.update(pts.tobytes())
        if not by_plane:
            continue
        key = sig.digest()
        if key in seen:
            continue
        seen.add(key)
        unique_planes.append(by_plane)
    if not unique_planes:
        return None, None

    # Measure first unique package to establish tight (min_w, min_s) ceilings before parallel fan-out.
    mw0, ms0 = measure_polygons_min_ws(unique_planes[0], dbu, w_ceiling_um=min_w, s_ceiling_um=min_s)
    tick_heartbeat(heartbeat)
    if mw0 is not None and (min_w is None or mw0 < min_w):
        min_w = mw0
        found_w = True
    if ms0 is not None and (min_s is None or ms0 < min_s):
        min_s = ms0
        found_s = True
    rest = unique_planes[1:]
    if rest and pool is not None and workers >= 2 and len(rest) >= 4:
        from concurrent.futures import wait as cf_wait, FIRST_COMPLETED
        chunk_size = max(2, (len(rest) + workers * 2 - 1) // (workers * 2))
        chunks = [rest[i : i + chunk_size] for i in range(0, len(rest), chunk_size)]
        pending = {pool.submit(_measure_ws_chunk, chunk, dbu, min_w, min_s) for chunk in chunks}
        watch = PoolWatch(label='并行线宽线距进程')
        while pending:
            if stop is not None and stop.is_set():
                for fut in pending:
                    fut.cancel()
                return None, None
            done, pending = cf_wait(pending, timeout=.2, return_when=FIRST_COMPLETED)
            if done:
                watch.reset()
            else:
                watch.check(pool, lambda _: None)
            for fut in done:
                mw, ms = fut.result()
                tick_heartbeat(heartbeat)
                if mw is not None and (min_w is None or mw < min_w):
                    min_w = mw
                    found_w = True
                if ms is not None and (min_s is None or ms < min_s):
                    min_s = ms
                    found_s = True
    else:
        for idx, by_plane in enumerate(rest):
            if stop is not None and stop.is_set():
                return None, None
            mw, ms = measure_polygons_min_ws(by_plane, dbu, w_ceiling_um=min_w, s_ceiling_um=min_s)
            if idx % 8 == 0:
                tick_heartbeat(heartbeat)
            if mw is not None and (min_w is None or mw < min_w):
                min_w = mw
                found_w = True
            if ms is not None and (min_s is None or ms < min_s):
                min_s = ms
                found_s = True
    out_w = min_w if (w_ceiling_um is None or found_w) else None
    out_s = min_s if (s_ceiling_um is None or found_s) else None
    return out_w, out_s
