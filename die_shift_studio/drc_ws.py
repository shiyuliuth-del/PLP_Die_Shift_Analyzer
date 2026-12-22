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


def _geom_segments_fast(geom):
    """Vectorized extraction of (aa, bb, units, lengths) for all boundary rings of a Shapely geometry."""
    a_parts = []
    b_parts = []
    for part in shapely.get_parts(geom):
        if part.is_empty or part.geom_type != 'Polygon':
            continue
        rings = [part.exterior, *part.interiors]
        for ring in rings:
            coords = shapely.get_coordinates(ring)
            if len(coords) < 2:
                continue
            a_parts.append(coords[:-1])
            b_parts.append(coords[1:])
    if not a_parts:
        empty = np.empty((0, 2), dtype=np.float64)
        return empty, empty, empty, np.empty(0, dtype=np.float64)
    aa = np.concatenate(a_parts, axis=0)
    bb = np.concatenate(b_parts, axis=0)
    vec = bb - aa
    lengths = np.hypot(vec[:, 0], vec[:, 1])
    keep = lengths > 1e-12
    if not keep.all():
        aa = aa[keep]
        bb = bb[keep]
        vec = vec[keep]
        lengths = lengths[keep]
    units = vec / lengths[:, None]
    return aa, bb, units, lengths


def _shapely_geom_min_ws(geom, dbu, *, w_ceiling_um=None, s_ceiling_um=None, start_um=20.0, stop=None, return_caps=False):
    """Fast vectorized Shapely/NumPy fallback for environments without in-process klayout.db.

    Uses progressive small-radius probes (matching KLayout's Region.Projection metric),
    NumPy vectorized projection-overlap distance, and ascending-distance early exit with
    prepared shapely.contains_xy — >50,000x faster than full-diagonal Python O(N^2) loops.
    """
    if geom is None or geom.is_empty:
        return (None, None, math.inf, math.inf) if return_caps else (None, None)
    aa, bb, units, seg_len = _geom_segments_fast(geom)
    n = len(aa)
    if n < 2:
        return (None, None, math.inf, math.inf) if return_caps else (None, None)
    need_w = (w_ceiling_um is None) or (w_ceiling_um > 0.0)
    need_s = (s_ceiling_um is None) or (s_ceiling_um > 0.0)
    if not need_w and not need_s:
        return (None, None, 0.0, 0.0) if return_caps else (None, None)

    cos_lim = math.cos(math.radians(5.0))
    sx0 = np.minimum(aa[:, 0], bb[:, 0])
    sy0 = np.minimum(aa[:, 1], bb[:, 1])
    sx1 = np.maximum(aa[:, 0], bb[:, 0])
    sy1 = np.maximum(aa[:, 1], bb[:, 1])
    tree = shapely.STRtree(shapely.box(sx0, sy0, sx1, sy1))
    shapely.prepare(geom)

    minx, miny, maxx, maxy = geom.bounds
    diag = float(math.hypot(maxx - minx, maxy - miny)) + 2.0 * dbu
    explicit_caps = [float(v) for need, v in ((need_w, w_ceiling_um), (need_s, s_ceiling_um)) if need and v is not None]
    max_cap = min(diag, max(500.0, max(explicit_caps, default=0.0)))

    best_w = w_ceiling_um if need_w else None
    best_s = s_ceiling_um if need_s else None
    found_w = False
    found_s = False
    w_verified = 0.0
    s_verified = 0.0

    if explicit_caps and (not need_w or w_ceiling_um is not None) and (not need_s or s_ceiling_um is not None):
        probes = [min(max(explicit_caps), max_cap)]
    else:
        probes = []
        cur = max(float(start_um), 10.0)
        while True:
            probes.append(min(cur, max_cap))
            if cur >= max_cap:
                break
            cur *= 2.0

    eps2 = (dbu * 0.25) ** 2
    for d_search in probes:
        cancel_check()
        if stop is not None and stop.is_set():
            return (None, None, 0.0, 0.0) if return_caps else (None, None)
        if d_search <= 0.0:
            break
        w_done = (not need_w) or found_w or (best_w is not None and w_verified >= best_w)
        s_done = (not need_s) or found_s or (best_s is not None and s_verified >= best_s)
        cur_need_w = not w_done
        cur_need_s = not s_done
        if not cur_need_w and not cur_need_s:
            break
        # Clamp search radius to tightest finite active ceiling so box-query stays narrow.
        eff_search = d_search
        if (not cur_need_w or best_w is not None) and (not cur_need_s or best_s is not None):
            active_caps = [v for need, v in ((cur_need_w, best_w), (cur_need_s, best_s)) if need and v is not None]
            if active_caps:
                eff_search = min(eff_search, max(active_caps))
        r_box = eff_search + dbu
        pairs = tree.query(shapely.box(sx0 - r_box, sy0 - r_box, sx1 + r_box, sy1 + r_box))
        probe_ver = math.inf if eff_search >= diag else eff_search
        if pairs.shape[1]:
            ii = pairs[0]
            jj = pairs[1]
            m = jj > ii
            if m.any():
                ii = ii[m]
                jj = jj[m]
                dot = np.abs(units[ii, 0] * units[jj, 0] + units[ii, 1] * units[jj, 1])
                m = dot >= cos_lim
            else:
                m = np.empty(0, dtype=bool)
            if m.any():
                ii = ii[m]
                jj = jj[m]
                ax1, ay1 = aa[ii, 0], aa[ii, 1]
                bx1, by1 = bb[ii, 0], bb[ii, 1]
                ax2, ay2 = aa[jj, 0], aa[jj, 1]
                bx2, by2 = bb[jj, 0], bb[jj, 1]
                shared = (
                    ((ax1 - ax2) ** 2 + (ay1 - ay2) ** 2 <= eps2)
                    | ((ax1 - bx2) ** 2 + (ay1 - by2) ** 2 <= eps2)
                    | ((bx1 - ax2) ** 2 + (by1 - ay2) ** 2 <= eps2)
                    | ((bx1 - bx2) ** 2 + (by1 - by2) ** 2 <= eps2)
                )
                keep = ~shared
            else:
                keep = np.empty(0, dtype=bool)
            if keep.any():
                ii = ii[keep]; jj = jj[keep]
                ax1 = ax1[keep]; ay1 = ay1[keep]; bx1 = bx1[keep]; by1 = by1[keep]
                ax2 = ax2[keep]; ay2 = ay2[keep]; bx2 = bx2[keep]; by2 = by2[keep]
                u1x, u1y = units[ii, 0], units[ii, 1]
                l1 = seg_len[ii]
                t_a2 = (ax2 - ax1) * u1x + (ay2 - ay1) * u1y
                t_b2 = (bx2 - ax1) * u1x + (by2 - ay1) * u1y
                lo = np.maximum(0.0, np.minimum(t_a2, t_b2))
                hi = np.minimum(l1, np.maximum(t_a2, t_b2))
                ov = hi > lo + dbu * 1e-3
            else:
                ov = np.empty(0, dtype=bool)
            if ov.any():
                ii = ii[ov]; jj = jj[ov]
                ax1 = ax1[ov]; ay1 = ay1[ov]; bx1 = bx1[ov]; by1 = by1[ov]
                ax2 = ax2[ov]; ay2 = ay2[ov]; bx2 = bx2[ov]; by2 = by2[ov]
                u1x = u1x[ov]; u1y = u1y[ov]
                lo = lo[ov]; hi = hi[ov]

                dx2 = bx2 - ax2
                dy2 = by2 - ay2
                dd2 = dx2 * dx2 + dy2 * dy2
                safe_dd2 = np.where(dd2 > 0.0, dd2, 1.0)

                tm = 0.5 * (lo + hi)
                pm1x = ax1 + tm * u1x; pm1y = ay1 + tm * u1y
                tm2 = np.where(dd2 > 0.0, np.clip(((pm1x - ax2) * dx2 + (pm1y - ay2) * dy2) / safe_dd2, 0.0, 1.0), 0.0)
                pm2x = ax2 + tm2 * dx2; pm2y = ay2 + tm2 * dy2
                d_mid = np.hypot(pm1x - pm2x, pm1y - pm2y)

                pa1x = ax1 + lo * u1x; pa1y = ay1 + lo * u1y
                ta2 = np.where(dd2 > 0.0, np.clip(((pa1x - ax2) * dx2 + (pa1y - ay2) * dy2) / safe_dd2, 0.0, 1.0), 0.0)
                pa2x = ax2 + ta2 * dx2; pa2y = ay2 + ta2 * dy2
                d_lo = np.hypot(pa1x - pa2x, pa1y - pa2y)

                pb1x = ax1 + hi * u1x; pb1y = ay1 + hi * u1y
                tb2 = np.where(dd2 > 0.0, np.clip(((pb1x - ax2) * dx2 + (pb1y - ay2) * dy2) / safe_dd2, 0.0, 1.0), 0.0)
                pb2x = ax2 + tb2 * dx2; pb2y = ay2 + tb2 * dy2
                d_hi = np.hypot(pb1x - pb2x, pb1y - pb2y)

                # Pick the smallest positive approach distance. For contains_xy, prefer the interior
                # midpoint (50% of overlap) whenever edges are parallel, or 5% inset from the
                # narrowest endpoint when slightly tilted, so the probe point NEVER lands on the
                # polygon's boundary edge (where OGC contains() returns False).
                tiny = dbu * 0.5
                d_lo_pos = np.where(d_lo > tiny, d_lo, np.inf)
                d_hi_pos = np.where(d_hi > tiny, d_hi, np.inf)
                d_mid_pos = np.where(d_mid > tiny, d_mid, np.inf)
                dist = np.minimum(d_mid_pos, np.minimum(d_lo_pos, d_hi_pos))
                span_ov = hi - lo
                use_lo = (d_lo_pos + 1e-9 < d_mid_pos) & (d_lo_pos <= d_hi_pos) & np.isfinite(d_lo_pos)
                use_hi = (~use_lo) & (d_hi_pos + 1e-9 < d_mid_pos) & np.isfinite(d_hi_pos)
                t_probe = np.where(use_lo, lo + 0.05 * span_ov, np.where(use_hi, hi - 0.05 * span_ov, tm))
                pr1x = ax1 + t_probe * u1x
                pr1y = ay1 + t_probe * u1y
                tr2 = np.where(dd2 > 0.0, np.clip(((pr1x - ax2) * dx2 + (pr1y - ay2) * dy2) / safe_dd2, 0.0, 1.0), 0.0)
                mx_all = 0.5 * (pr1x + (ax2 + tr2 * dx2))
                my_all = 0.5 * (pr1y + (ay2 + tr2 * dy2))

                if (cur_need_w and best_w is None) or (cur_need_s and best_s is None):
                    upper_needed = d_search + dbu * 0.5
                else:
                    upper_needed = min(
                        max(v for need, v in ((cur_need_w, best_w), (cur_need_s, best_s)) if need and v is not None) - dbu * 1e-3,
                        d_search + dbu * 0.5,
                    )

                valid = np.isfinite(dist) & (dist > tiny) & (dist <= upper_needed)
                stair = (dist <= 20.0 * dbu) & (seg_len[ii] <= 5.0 * dbu) & (seg_len[jj] <= 5.0 * dbu)
                valid &= ~stair
                if valid.any():
                    dist = dist[valid]
                    mx = mx_all[valid]
                    my = my_all[valid]
                    order = np.argsort(dist)
                    dist = dist[order]
                    mx = mx[order]
                    my = my[order]

                    got_w_here = not cur_need_w
                    got_s_here = not cur_need_s
                    step = 64
                    for off in range(0, len(dist), step):
                        if off and off % 512 == 0:
                            cancel_check()
                            if stop is not None and stop.is_set():
                                return (None, None, 0.0, 0.0) if return_caps else (None, None)
                        d_slice = dist[off:off + step]
                        cur_d0 = float(d_slice[0])
                        if ((got_w_here or (best_w is not None and cur_d0 >= best_w))
                                and (got_s_here or (best_s is not None and cur_d0 >= best_s))):
                            break
                        inside = shapely.contains_xy(geom, mx[off:off + step], my[off:off + step])
                        if not got_w_here:
                            w_hits = np.flatnonzero(inside)
                            if len(w_hits):
                                dw = float(d_slice[int(w_hits[0])])
                                if best_w is None or dw < best_w:
                                    best_w = dw
                                    found_w = True
                                got_w_here = True
                        if not got_s_here:
                            s_hits = np.flatnonzero(~inside)
                            if len(s_hits):
                                ds = float(d_slice[int(s_hits[0])])
                                if best_s is None or ds < best_s:
                                    best_s = ds
                                    found_s = True
                                got_s_here = True
                        if got_w_here and got_s_here:
                            break
        if cur_need_w:
            w_cap_ver = min(probe_ver, best_w) if (not found_w and best_w is not None) else probe_ver
            w_verified = max(w_verified, w_cap_ver)
        if cur_need_s:
            s_cap_ver = min(probe_ver, best_s) if (not found_s and best_s is not None) else probe_ver
            s_verified = max(s_verified, s_cap_ver)
        w_done = (not need_w) or found_w or (best_w is not None and w_verified >= best_w)
        s_done = (not need_s) or found_s or (best_s is not None and s_verified >= best_s)
        if w_done and s_done:
            break

    out_w = best_w if found_w else None
    out_s = best_s if found_s else None
    if return_caps:
        return out_w, out_s, w_verified, s_verified
    return out_w, out_s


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
    return _shapely_geom_min_ws(geom, dbu, w_ceiling_um=w_ceiling_um, s_ceiling_um=s_ceiling_um,
                                start_um=start_um, return_caps=return_caps)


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


def measure_polygons_min_ws(polygons_by_plane, dbu, start_um=20.0, *, w_ceiling_um=None, s_ceiling_um=None, stop=None):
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
        if stop is not None and stop.is_set():
            return None, None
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
            raw_geoms = []
            for p in polys:
                g = p if hasattr(p, 'geom_type') else shapely.Polygon(p)
                if not g.is_empty:
                    raw_geoms.append(g)
            if not raw_geoms:
                continue
            arr_g = np.array(raw_geoms, dtype=object)
            valid_mask = shapely.is_valid(arr_g)
            if not valid_mask.all():
                for bad_idx in np.flatnonzero(~valid_mask):
                    try:
                        arr_g[bad_idx] = arr_g[bad_idx].buffer(0)
                    except shapely.GEOSException:
                        arr_g[bad_idx] = shapely.Polygon()
            try:
                merged = shapely.union_all(arr_g)
            except shapely.GEOSException:
                merged = shapely.union_all([shapely.make_valid(g) for g in arr_g if not g.is_empty])
            w_val, s_val = _shapely_geom_min_ws(
                merged, dbu, w_ceiling_um=min_w, s_ceiling_um=min_s, start_um=start_um, stop=stop
            )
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


def _measure_ws_chunk_per_pkg(indexed_planes, dbu, w_ceiling_um, s_ceiling_um, gate_w_um, gate_s_um):
    """Worker-process batch per-package W/S preserving exact detection below gate limits."""
    min_w = w_ceiling_um
    min_s = s_ceiling_um
    results = []
    for idx, by_plane in indexed_planes:
        w_cap = None if min_w is None else (max(min_w, gate_w_um + 0.01) if gate_w_um > 0.0 else min_w)
        s_cap = None if min_s is None else (max(min_s, gate_s_um + 0.01) if gate_s_um > 0.0 else min_s)
        mw, ms = measure_polygons_min_ws(by_plane, dbu, w_ceiling_um=w_cap, s_ceiling_um=s_cap)
        if mw is not None and (min_w is None or mw < min_w):
            min_w = mw
        if ms is not None and (min_s is None or ms < min_s):
            min_s = ms
        results.append((idx, mw, ms))
    return results


def measure_layout_packages_ws(layout, rdl_layers, *, stop=None, w_ceiling_um=None, s_ceiling_um=None,
                               pool=None, workers=1, heartbeat=None, on_progress=None,
                               return_per_package=False, gate_limits=(0.0, 0.0)):
    """Fast deduplicated (and optionally multi-core) full-face min W/S across Package_* cells.

    When ``return_per_package=True``, returns ``(min_w, min_s, {cell_name: (pkg_w, pkg_s)})``
    while keeping search bounds at least ``gate_limits + 0.01`` so no gate violation is missed.
    """
    import hashlib
    import struct
    from .worker_health import PoolWatch, tick_heartbeat

    empty_ret = (None, None, {}) if return_per_package else (None, None)
    if not rdl_layers:
        return empty_ret
    rdl_set = set(map(tuple, rdl_layers))
    pkgs = [c for c in layout.cells if c.name.startswith('Package_')]
    if not pkgs:
        return empty_ret
    # Precompute which referenced sub-cells actually contain any RDL layer so non-RDL cells
    # (e.g., via arrays / borders in G_COMMON) are never flattened or copied per package.
    cell_has_rdl = {}
    def _has_rdl(cell, visiting=None):
        hit = cell_has_rdl.get(cell.name)
        if hit is not None:
            return hit
        if visiting is None:
            visiting = set()
        if cell.name in visiting:
            return False
        visiting.add(cell.name)
        found = (
            any((p.layer, p.datatype) in rdl_set for p in cell.polygons)
            or any(any((l, dt) in rdl_set for l, dt in zip(path.layers, path.datatypes)) for path in cell.paths)
        )
        if not found:
            for ref in cell.references:
                sub = getattr(ref, 'cell', None)
                if sub is not None and _has_rdl(sub, visiting):
                    found = True
                    break
        visiting.discard(cell.name)
        cell_has_rdl[cell.name] = found
        return found

    dbu = layout.precision / layout.unit
    gate_w = float(gate_limits[0] or 0.0) if gate_limits and len(gate_limits) >= 2 else 0.0
    gate_s = float(gate_limits[1] or 0.0) if gate_limits and len(gate_limits) >= 2 else 0.0
    min_w = w_ceiling_um
    min_s = s_ceiling_um
    found_w = False
    found_s = False
    seen = {}
    unique_planes = []
    unique_cells = []
    pack_hdr = struct.Struct('<III').pack
    for pkg_idx, pkg in enumerate(pkgs):
        if stop is not None and stop.is_set():
            return empty_ret
        if pkg_idx % 32 == 0:
            tick_heartbeat(heartbeat)
        by_plane = {}
        sig = hashlib.sha1()
        for poly in pkg.polygons:
            lk = (poly.layer, poly.datatype)
            if lk in rdl_set:
                copies = poly.apply_repetition() if poly.repetition.size else (poly,)
                for cp in copies:
                    pts = cp.points
                    by_plane.setdefault(cp.layer, []).append(pts)
                    sig.update(pack_hdr(cp.layer, cp.datatype, len(pts)))
                    sig.update(pts.tobytes())
        if pkg.paths:
            for path in pkg.paths:
                if any((l, dt) in rdl_set for l, dt in zip(path.layers, path.datatypes)):
                    for cp in path.to_polygons():
                        lk = (cp.layer, cp.datatype)
                        if lk in rdl_set:
                            pts = cp.points
                            by_plane.setdefault(cp.layer, []).append(pts)
                            sig.update(pack_hdr(cp.layer, cp.datatype, len(pts)))
                            sig.update(pts.tobytes())
        for ref in pkg.references:
            sub = getattr(ref, 'cell', None)
            if sub is None or not _has_rdl(sub):
                continue
            for poly in ref.get_polygons():
                lk = (poly.layer, poly.datatype)
                if lk in rdl_set:
                    pts = poly.points
                    by_plane.setdefault(poly.layer, []).append(pts)
                    sig.update(pack_hdr(poly.layer, poly.datatype, len(pts)))
                    sig.update(pts.tobytes())
        if not by_plane:
            continue
        key = sig.digest()
        existing_idx = seen.get(key)
        if existing_idx is not None:
            unique_cells[existing_idx].append(pkg.name)
            continue
        seen[key] = len(unique_planes)
        unique_planes.append(by_plane)
        unique_cells.append([pkg.name])
    if not unique_planes:
        return empty_ret

    report_fn = on_progress if on_progress is not None else (lambda _: None)
    per_unique = [None] * len(unique_planes)

    def _eff_caps(cur_w, cur_s):
        if not return_per_package:
            return cur_w, cur_s
        wc = None if cur_w is None else (max(cur_w, gate_w + 0.01) if gate_w > 0.0 else cur_w)
        sc = None if cur_s is None else (max(cur_s, gate_s + 0.01) if gate_s > 0.0 else cur_s)
        return wc, sc

    # Measure first unique package to establish tight (min_w, min_s) ceilings before parallel fan-out.
    wc0, sc0 = _eff_caps(min_w, min_s)
    mw0, ms0 = measure_polygons_min_ws(unique_planes[0], dbu, w_ceiling_um=wc0, s_ceiling_um=sc0, stop=stop)
    tick_heartbeat(heartbeat)
    per_unique[0] = (mw0, ms0)
    if mw0 is not None and (min_w is None or mw0 < min_w):
        min_w = mw0
        found_w = True
    if ms0 is not None and (min_s is None or ms0 < min_s):
        min_s = ms0
        found_s = True
    rest = unique_planes[1:]
    if rest and pool is not None and workers >= 2 and len(rest) >= 4:
        from concurrent.futures import wait as cf_wait, FIRST_COMPLETED
        chunk_size = max(2, min(16, (len(rest) + workers * 2 - 1) // (workers * 2)))
        if return_per_package:
            indexed_rest = [(i + 1, pl) for i, pl in enumerate(rest)]
            chunks = [indexed_rest[i : i + chunk_size] for i in range(0, len(indexed_rest), chunk_size)]
            pending = {
                pool.submit(_measure_ws_chunk_per_pkg, chunk, dbu, min_w, min_s, gate_w, gate_s): len(chunk)
                for chunk in chunks
            }
        else:
            chunks = [rest[i : i + chunk_size] for i in range(0, len(rest), chunk_size)]
            pending = {pool.submit(_measure_ws_chunk, chunk, dbu, min_w, min_s): len(chunk) for chunk in chunks}
        watch = PoolWatch(label='并行线宽线距进程')
        done_pkgs = 1
        total_unique = len(unique_planes)
        while pending:
            if stop is not None and stop.is_set():
                for fut in pending:
                    fut.cancel()
                return empty_ret
            done, _ = cf_wait(list(pending.keys()), timeout=.2, return_when=FIRST_COMPLETED)
            if done:
                watch.reset()
            else:
                watch.check(pool, report_fn)
            for fut in done:
                cnt = pending.pop(fut)
                res_chunk = fut.result()
                done_pkgs += cnt
                tick_heartbeat(heartbeat)
                if return_per_package:
                    for u_idx, mw, ms in res_chunk:
                        per_unique[u_idx] = (mw, ms)
                        if mw is not None and (min_w is None or mw < min_w):
                            min_w = mw
                            found_w = True
                        if ms is not None and (min_s is None or ms < min_s):
                            min_s = ms
                            found_s = True
                else:
                    mw, ms = res_chunk
                    if mw is not None and (min_w is None or mw < min_w):
                        min_w = mw
                        found_w = True
                    if ms is not None and (min_s is None or ms < min_s):
                        min_s = ms
                        found_s = True
                if on_progress is not None:
                    on_progress(f'线宽线距检测 {done_pkgs}/{total_unique}')
    else:
        total_unique = len(unique_planes)
        if on_progress is not None:
            on_progress(f'线宽线距检测 1/{total_unique}')
        for idx, by_plane in enumerate(rest, 2):
            if stop is not None and stop.is_set():
                return empty_ret
            w_cap, s_cap = _eff_caps(min_w, min_s)
            mw, ms = measure_polygons_min_ws(by_plane, dbu, w_ceiling_um=w_cap, s_ceiling_um=s_cap, stop=stop)
            tick_heartbeat(heartbeat)
            per_unique[idx - 1] = (mw, ms)
            if idx % 8 == 0 or idx == total_unique:
                if on_progress is not None:
                    on_progress(f'线宽线距检测 {idx}/{total_unique}')
            if mw is not None and (min_w is None or mw < min_w):
                min_w = mw
                found_w = True
            if ms is not None and (min_s is None or ms < min_s):
                min_s = ms
                found_s = True
    out_w = min_w if (w_ceiling_um is None or found_w) else None
    out_s = min_s if (s_ceiling_um is None or found_s) else None
    if not return_per_package:
        return out_w, out_s
    per_pkg = {}
    for u_idx, cell_names in enumerate(unique_cells):
        pair = per_unique[u_idx]
        if pair is None:
            continue
        for cname in cell_names:
            per_pkg[cname] = pair
    return out_w, out_s, per_pkg
