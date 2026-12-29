"""Pure-NumPy polygon boundary optimizer ported from poly_boundary_optimizer.

Design invariants:
- Key boundary points (sharp corners, inflections, line/arc transitions, and
  extrema of closed smooth curves) are preserved exactly.
- Every simplified chain is validated with a bidirectional (Hausdorff-like)
  distance check against the original chain within ``tol_dbu``.
- Signed area / winding orientation is preserved; any degenerate or out-of-tolerance
  candidate falls back to the original vertices.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

import numpy as np

TWO_PI = 2.0 * math.pi
_DIST_LIMIT = 4_000_000


@dataclass(frozen=True)
class OptimizeConfig:
    tolerance_um: float = 0.05
    corner_angle_deg: float = 20.0
    enable_arc_uniform: bool = True
    enable_curve_uniform: bool = True


@dataclass
class ChainResult:
    pts: np.ndarray
    changed: bool
    max_dev: float
    method: str
    orig_indices: Optional[np.ndarray] = None


@dataclass
class RingResult:
    pts: np.ndarray
    changed: bool
    n_before: int
    n_after: int
    max_offset_dbu: float
    method: str = 'unchanged'


def _as_int_points(pts: Sequence) -> np.ndarray:
    arr = np.asarray(pts, dtype=np.int64)
    if arr.ndim != 2 or arr.shape[1] != 2:
        raise ValueError('points must be an (N, 2) array')
    return arr


def _signed_area2(pts: np.ndarray) -> float:
    if len(pts) < 3:
        return 0.0
    p = np.asarray(pts, dtype=np.float64)
    x = p[:, 0]
    y = p[:, 1]
    return float(np.dot(x[:-1], y[1:]) - np.dot(x[1:], y[:-1]) + x[-1] * y[0] - x[0] * y[-1])


def _prev_next_diffs(p: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Compute (p - prev) and (next - p) without slow np.roll allocations."""
    n = len(p)
    nxt = np.empty_like(p)
    nxt[:-1] = p[1:] - p[:-1]
    nxt[-1] = p[0] - p[-1]
    prev = np.empty_like(p)
    prev[1:] = nxt[:-1]
    prev[0] = nxt[-1]
    return prev, nxt


def _shift_right_1d(arr: np.ndarray) -> np.ndarray:
    out = np.empty_like(arr)
    out[0] = arr[-1]
    out[1:] = arr[:-1]
    return out


def _shift_left_1d(arr: np.ndarray) -> np.ndarray:
    out = np.empty_like(arr)
    out[:-1] = arr[1:]
    out[-1] = arr[0]
    return out


def clean_ring(pts: np.ndarray) -> np.ndarray:
    """Remove repeated consecutive points and strictly collinear vertices."""
    p = _as_int_points(pts)
    n = len(p)
    if n <= 2:
        return p.copy()
    if np.any(np.all(p[1:] == p[:-1], axis=1)):
        keep = np.ones(n, dtype=bool)
        keep[1:] = np.any(p[1:] != p[:-1], axis=1)
        q = p[keep]
    else:
        q = p
    if len(q) > 1 and q[0, 0] == q[-1, 0] and q[0, 1] == q[-1, 1]:
        q = q[:-1]
    while len(q) > 3:
        prev, nxt = _prev_next_diffs(q)
        cross = prev[:, 0] * nxt[:, 1] - prev[:, 1] * nxt[:, 0]
        dot = prev[:, 0] * nxt[:, 0] + prev[:, 1] * nxt[:, 1]
        remove = (cross == 0) & (dot > 0)
        if not remove.any():
            break
        q = q[~remove]
        if len(q) <= 2:
            break
    return q if q is not p else p.copy()


def turn_metrics(pts: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    p = np.asarray(pts, dtype=np.float64)
    prev, nxt = _prev_next_diffs(p)
    cross = prev[:, 0] * nxt[:, 1] - prev[:, 1] * nxt[:, 0]
    dot = prev[:, 0] * nxt[:, 0] + prev[:, 1] * nxt[:, 1]
    theta = np.arctan2(np.abs(cross), dot)
    phi = np.arctan2(cross, dot)
    lengths = np.hypot(nxt[:, 0], nxt[:, 1])
    return theta, phi, lengths


def _point_to_seg_dist2(points: np.ndarray, ax: float, ay: float, bx: float, by: float) -> np.ndarray:
    p = np.asarray(points, dtype=np.float64)
    if p.size == 0:
        return np.zeros(0, dtype=np.float64)
    dx = float(bx) - float(ax)
    dy = float(by) - float(ay)
    denom = dx * dx + dy * dy
    px = p[:, 0] - float(ax)
    py = p[:, 1] - float(ay)
    if denom <= 0.0:
        return px * px + py * py
    t = (px * dx + py * dy) / denom
    np.clip(t, 0.0, 1.0, out=t)
    qx = px - t * dx
    qy = py - t * dy
    return qx * qx + qy * qy


def _segment_distances2(points: np.ndarray, a: np.ndarray, b: np.ndarray) -> np.ndarray:
    p = np.asarray(points, dtype=np.float64)
    aa = np.asarray(a, dtype=np.float64).reshape(-1, 2)
    bb = np.asarray(b, dtype=np.float64).reshape(-1, 2)
    n = len(p)
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    if len(aa) == 0:
        return np.full(n, np.inf)
    if len(aa) == 1:
        return _point_to_seg_dist2(p, aa[0, 0], aa[0, 1], bb[0, 0], bb[0, 1])

    abx = bb[:, 0] - aa[:, 0]
    aby = bb[:, 1] - aa[:, 1]
    denom = abx * abx + aby * aby
    safe = np.where(denom > 0.0, denom, 1.0)
    out = np.empty(n, dtype=np.float64)
    chunk = max(64, min(512, int(_DIST_LIMIT / max(1, len(aa)))))
    for start in range(0, n, chunk):
        stop = min(n, start + chunk)
        px = p[start:stop, 0][:, None] - aa[None, :, 0]
        py = p[start:stop, 1][:, None] - aa[None, :, 1]
        t = (px * abx[None, :] + py * aby[None, :]) / safe[None, :]
        np.clip(t, 0.0, 1.0, out=t)
        qx = px - t * abx[None, :]
        qy = py - t * aby[None, :]
        out[start:stop] = (qx * qx + qy * qy).min(axis=1)
    return out


def _max_distance_to_polyline2(points: np.ndarray, polyline: np.ndarray) -> float:
    pts = np.asarray(points, dtype=np.float64)
    line = np.asarray(polyline, dtype=np.float64)
    if len(pts) == 0:
        return 0.0
    if len(line) == 0:
        return float('inf')
    if len(line) == 1:
        delta = pts - line[0]
        return float((delta * delta).sum(axis=1).max())
    a = line[:-1]
    b = line[1:]
    total_pairs = len(pts) * len(a)
    if total_pairs > _DIST_LIMIT:
        step = int(math.ceil(total_pairs / _DIST_LIMIT))
        pts = pts[::step]
    return float(_segment_distances2(pts, a, b).max())


def _chain_max_deviation2(original: np.ndarray, optimized: np.ndarray, limit2: Optional[float] = None) -> float:
    d1 = _max_distance_to_polyline2(original, optimized)
    if limit2 is not None and d1 > limit2:
        return d1
    d2 = _max_distance_to_polyline2(optimized, original)
    return d1 if d1 >= d2 else d2


def _wide_turn_at(points: np.ndarray, indices: np.ndarray, steps: int) -> np.ndarray:
    p = np.asarray(points, dtype=np.float64)
    idx = np.asarray(indices, dtype=np.int64)
    n = len(p)
    if len(idx) == 0:
        return np.zeros(0, dtype=np.float64)
    incoming = p[idx] - p[(idx - steps) % n]
    outgoing = p[(idx + steps) % n] - p[idx]
    cross = incoming[:, 0] * outgoing[:, 1] - incoming[:, 1] * outgoing[:, 0]
    dot = incoming[:, 0] * outgoing[:, 0] + incoming[:, 1] * outgoing[:, 1]
    return np.arctan2(np.abs(cross), dot)


def _geos_rdp_indices(p: np.ndarray, tolerance: float) -> Optional[np.ndarray]:
    """Use compiled C++ GEOS Douglas-Peucker for long chains, returning exact monotone indices in ``p``."""
    n = len(p)
    if n < 48 or tolerance <= 0.0:
        return None
    try:
        import shapely
        ls = shapely.linestrings(p.astype(np.float64, copy=False))
        simp = shapely.simplify(ls, float(tolerance), preserve_topology=False)
        coords = np.rint(shapely.get_coordinates(simp)).astype(np.int64)
        m = len(coords)
        if m < 2 or m > n:
            return None
        px = p[:, 0].tolist()
        py = p[:, 1].tolist()
        cx = coords[:, 0].tolist()
        cy = coords[:, 1].tolist()
        if cx[0] != px[0] or cy[0] != py[0] or cx[-1] != px[-1] or cy[-1] != py[-1]:
            return None
        idxs = [0]
        j = 1
        last_m = m - 1
        for k in range(1, n - 1):
            if j < last_m and px[k] == cx[j] and py[k] == cy[j]:
                idxs.append(k)
                j += 1
        if j != last_m:
            return None
        idxs.append(n - 1)
        return np.array(idxs, dtype=np.int64)
    except Exception:
        return None


def _rdp_indices_with_dev(points: np.ndarray, tolerance: float) -> Tuple[np.ndarray, float]:
    p = np.asarray(points, dtype=np.float64)
    n = len(p)
    if n <= 2:
        return np.arange(n, dtype=np.int64), 0.0
    tolerance2 = float(tolerance) * float(tolerance)
    if n >= 48 and tolerance > 0.0 and np.issubdtype(np.asarray(points).dtype, np.integer):
        geos_idx = _geos_rdp_indices(np.asarray(points, dtype=np.int64), tolerance)
        if geos_idx is not None:
            px_l = p[:, 0].tolist()
            py_l = p[:, 1].tolist()
            max_d2 = 0.0
            idx_l = geos_idx.tolist()
            for k in range(len(idx_l) - 1):
                a, b = idx_l[k], idx_l[k + 1]
                if b - a <= 1:
                    continue
                if b - a <= 65:
                    d2 = _max_seg_dist2_slice(px_l, py_l, a + 1, b, px_l[a], py_l[a], px_l[b], py_l[b])
                else:
                    d2 = float(_point_to_seg_dist2(p[a + 1 : b], px_l[a], py_l[a], px_l[b], py_l[b]).max(initial=0.0))
                if d2 > max_d2:
                    max_d2 = d2
            if max_d2 <= tolerance2 + 1e-9:
                return geos_idx, max_d2
    xs = ys = None
    px_arr = p[:, 0]
    py_arr = p[:, 1]
    keep = [False] * n
    keep[0] = True
    keep[-1] = True
    max_kept_d2 = 0.0
    stack = [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        span = j - i
        if span <= 1:
            continue
        if span <= 64:
            if xs is None:
                xs = px_arr.tolist()
                ys = py_arr.tolist()
            ax = xs[i]
            ay = ys[i]
            dx = xs[j] - ax
            dy = ys[j] - ay
            denom = dx * dx + dy * dy
            # Fast zero-allocation scalar path using perpendicular cross-product when 0 < dot < denom.
            best_d2 = -1.0
            best_idx = i + 1
            if denom <= 0.0:
                for m in range(i + 1, j):
                    qx = xs[m] - ax
                    qy = ys[m] - ay
                    d2 = qx * qx + qy * qy
                    if d2 > best_d2:
                        best_d2 = d2
                        best_idx = m
            else:
                inv_denom = 1.0 / denom
                for m in range(i + 1, j):
                    qx = xs[m] - ax
                    qy = ys[m] - ay
                    dot = qx * dx + qy * dy
                    if dot <= 0.0:
                        d2 = qx * qx + qy * qy
                    elif dot >= denom:
                        rx = qx - dx
                        ry = qy - dy
                        d2 = rx * rx + ry * ry
                    else:
                        c = qx * dy - qy * dx
                        d2 = c * c * inv_denom
                    if d2 > best_d2:
                        best_d2 = d2
                        best_idx = m
            if best_d2 > tolerance2:
                keep[best_idx] = True
                stack.append((i, best_idx))
                stack.append((best_idx, j))
            elif best_d2 > max_kept_d2:
                max_kept_d2 = best_d2
        else:
            ax = float(px_arr[i])
            ay = float(py_arr[i])
            dx = float(px_arr[j]) - ax
            dy = float(py_arr[j]) - ay
            denom = dx * dx + dy * dy
            qx = px_arr[i + 1 : j] - ax
            qy = py_arr[i + 1 : j] - ay
            if denom <= 0.0:
                dist2 = qx * qx + qy * qy
            else:
                t = (qx * dx + qy * dy) * (1.0 / denom)
                np.clip(t, 0.0, 1.0, out=t)
                rx = qx - t * dx
                ry = qy - t * dy
                dist2 = rx * rx + ry * ry
            k = int(np.argmax(dist2))
            best_d2 = float(dist2[k])
            if best_d2 > tolerance2:
                mid = i + 1 + k
                keep[mid] = True
                stack.append((i, mid))
                stack.append((mid, j))
            elif best_d2 > max_kept_d2:
                max_kept_d2 = best_d2
    return np.array([idx for idx, flag in enumerate(keep) if flag], dtype=np.int64), max_kept_d2


def _rdp_indices(points: np.ndarray, tolerance: float) -> np.ndarray:
    arr = np.asarray(points)
    if len(arr) >= 48 and tolerance > 0.0 and np.issubdtype(arr.dtype, np.integer):
        geos_idx = _geos_rdp_indices(arr.astype(np.int64, copy=False), tolerance)
        if geos_idx is not None:
            return geos_idx
    idx, _ = _rdp_indices_with_dev(points, tolerance)
    return idx


def _closed_rdp_indices(pts: np.ndarray, tolerance: float) -> np.ndarray:
    arr = np.asarray(pts)
    n = len(arr)
    if n <= 4 or tolerance <= 0.0:
        return np.arange(n, dtype=np.int64)
    p = arr.astype(np.float64, copy=False)
    diff0 = p - p[0]
    anchor = int(np.argmax(diff0[:, 0] * diff0[:, 0] + diff0[:, 1] * diff0[:, 1]))
    if anchor == 0:
        return np.arange(n, dtype=np.int64)
    first = _rdp_indices(arr[: anchor + 1], tolerance)
    second_chain = np.vstack([arr[anchor:], arr[:1]])
    second = _rdp_indices(second_chain, tolerance)
    keep = {int(i) for i in first.tolist()}
    keep.add(0)
    keep.add(anchor)
    last_s = len(second_chain) - 1
    for j in second.tolist():
        keep.add(0 if j == last_s else (anchor + j) % n)
    return np.array(sorted(keep), dtype=np.int64)


def _cyclic_slice(pts: np.ndarray, start: int, end: int) -> np.ndarray:
    n = len(pts)
    a = int(start) % n
    b = int(end) % n
    if b >= a:
        return pts[a : b + 1]
    return np.concatenate((pts[a:], pts[: b + 1]), axis=0)


def _point_to_seg_scalar_dist2(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx = bx - ax
    dy = by - ay
    denom = dx * dx + dy * dy
    qx = px - ax
    qy = py - ay
    if denom <= 0.0:
        return qx * qx + qy * qy
    dot = qx * dx + qy * dy
    if dot <= 0.0:
        return qx * qx + qy * qy
    if dot >= denom:
        rx = px - bx
        ry = py - by
        return rx * rx + ry * ry
    c = qx * dy - qy * dx
    return (c * c) / denom


def _max_seg_dist2_slice(xs: list, ys: list, start: int, end: int, ax: float, ay: float, bx: float, by: float) -> float:
    """Zero-allocation max point-to-segment squared distance over xs[start:end], ys[start:end]."""
    dx = bx - ax
    dy = by - ay
    denom = dx * dx + dy * dy
    best = 0.0
    if denom <= 0.0:
        for m in range(start, end):
            qx = xs[m] - ax
            qy = ys[m] - ay
            d2 = qx * qx + qy * qy
            if d2 > best:
                best = d2
        return best
    inv_denom = 1.0 / denom
    for m in range(start, end):
        qx = xs[m] - ax
        qy = ys[m] - ay
        dot = qx * dx + qy * dy
        if dot <= 0.0:
            d2 = qx * qx + qy * qy
        elif dot >= denom:
            rx = qx - dx
            ry = qy - dy
            d2 = rx * rx + ry * ry
        else:
            c = qx * dy - qy * dx
            d2 = c * c * inv_denom
        if d2 > best:
            best = d2
    return best


def _max_seg_dist2_cyclic(xs: list, ys: list, n: int, start: int, end: int,
                          ax: float, ay: float, bx: float, by: float,
                          *, pf: Optional[np.ndarray] = None, skip_ends: bool = False) -> float:
    a = start % n
    b = end % n
    if skip_ends:
        span = (b - a) % n
        if span <= 1:
            return 0.0
        a = (a + 1) % n
        b = (b - 1) % n
    span = (b - a) % n + 1
    if span > 64 and pf is not None:
        sub = _cyclic_slice(pf, a, b)
        return float(_point_to_seg_dist2(sub, ax, ay, bx, by).max(initial=0.0))
    if b >= a:
        return _max_seg_dist2_slice(xs, ys, a, b + 1, ax, ay, bx, by)
    d1 = _max_seg_dist2_slice(xs, ys, a, n, ax, ay, bx, by)
    d2 = _max_seg_dist2_slice(xs, ys, 0, b + 1, ax, ay, bx, by)
    return d1 if d1 >= d2 else d2


def _duplicate_vertex_mask(pts: np.ndarray) -> np.ndarray:
    """Identify repeated vertices (e.g. hole-bridge touch points) that must stay locked."""
    n = len(pts)
    if n <= 3:
        return np.zeros(n, dtype=bool)
    arr = np.ascontiguousarray(pts, dtype=np.int64)
    lo = int(arr.min())
    hi = int(arr.max())
    if lo >= -2147483648 and hi <= 2147483647:
        # 1D int64 bit-pack sort is ~5x faster than structured np.void sort.
        packed = (arr[:, 0] << 32) | (arr[:, 1] & 0xFFFFFFFF)
    else:
        packed = arr.view(np.dtype((np.void, arr.dtype.itemsize * 2))).ravel()
    order = np.argsort(packed)
    sp = packed[order]
    dups = sp[1:] == sp[:-1]
    if not dups.any():
        return np.zeros(n, dtype=bool)
    mask = np.zeros(n, dtype=bool)
    idx = np.flatnonzero(dups)
    mask[order[idx]] = True
    mask[order[idx + 1]] = True
    return mask


def _corner_mask(pts: np.ndarray, tol_dbu: float, corner_angle_deg: float,
                 *, theta: Optional[np.ndarray] = None, lengths: Optional[np.ndarray] = None,
                 dup_mask: Optional[np.ndarray] = None) -> np.ndarray:
    n = len(pts)
    if n <= 3:
        return np.ones(n, dtype=bool)
    if theta is None or lengths is None:
        theta, _, lengths = turn_metrics(pts)
    corner_rad = math.radians(min(179.999, max(0.0, float(corner_angle_deg))))
    min_adjacent = np.minimum(_shift_right_1d(lengths), lengths)
    short_corner = max(3.0, 1.5 * tol_dbu)
    mask = dup_mask.copy() if dup_mask is not None else _duplicate_vertex_mask(pts)
    candidates = np.flatnonzero(theta >= corner_rad)
    if not len(candidates):
        return mask
    short_ok = min_adjacent[candidates] >= short_corner
    mask[candidates[short_ok]] = True
    need_wide = candidates[~short_ok]
    if len(need_wide):
        window_steps = [k for k in (4, 8, 16, 32) if 2 * k < n]
        if window_steps:
            wide = np.zeros(len(need_wide), dtype=np.float64)
            for steps in window_steps:
                wide = np.maximum(wide, _wide_turn_at(pts, need_wide, steps))
        else:
            wide = theta[need_wide]
        mask[need_wide] |= wide >= 0.7 * corner_rad
    return mask


def _prune_straight_keys(pts: np.ndarray, keys: np.ndarray, tol_dbu: float, corner_angle_deg: float,
                         *, corners: Optional[np.ndarray] = None) -> np.ndarray:
    """Drop false interior key points that lie within tol_dbu of a straight/diagonal edge."""
    if len(keys) <= 2 or tol_dbu <= 0:
        return keys
    n = len(pts)
    pf = pts.astype(np.float64)
    pxs = pf[:, 0].tolist()
    pys = pf[:, 1].tolist()
    if corners is None:
        corners = _corner_mask(pts, tol_dbu, corner_angle_deg)
    c_list = corners.tolist()
    corner_rad = math.radians(min(179.999, max(0.0, float(corner_angle_deg))))
    tol2 = float(tol_dbu) * float(tol_dbu)
    cur = [int(k) for k in keys]
    changed = True
    while changed and len(cur) > 2:
        changed = False
        i = 0
        while i < len(cur) and len(cur) > 2:
            m = len(cur)
            k_prev = cur[(i - 1) % m]
            k_curr = cur[i]
            k_next = cur[(i + 1) % m]
            if c_list[k_curr]:
                i += 1
                continue
            ax, ay = pxs[k_prev], pys[k_prev]
            cx, cy = pxs[k_curr], pys[k_curr]
            bx, by = pxs[k_next], pys[k_next]
            # O(1) pre-filter: if k_curr itself is farther than tol_dbu from (k_prev, k_next), skip slice.
            if _point_to_seg_scalar_dist2(cx, cy, ax, ay, bx, by) > tol2:
                i += 1
                continue
            v1x, v1y = cx - ax, cy - ay
            v2x, v2y = bx - cx, by - cy
            ang = abs(math.atan2(v1x * v2y - v1y * v2x, v1x * v2x + v1y * v2y))
            if ang >= corner_rad:
                i += 1
                continue
            span = (k_next - k_prev) % n
            if span == 0 or span >= n - 1:
                i += 1
                continue
            if span <= 1:
                cur.pop(i)
                changed = True
                continue
            dmax2 = _max_seg_dist2_cyclic(pxs, pys, n, k_prev, k_next, ax, ay, bx, by, pf=pf, skip_ends=True)
            if dmax2 <= tol2:
                cur.pop(i)
                changed = True
                continue
            i += 1
    return np.array(cur, dtype=np.int64)


def detect_key_points(pts: np.ndarray, tol_dbu: float, corner_angle_deg: float = 20.0,
                      *, metrics: Optional[Tuple[np.ndarray, np.ndarray, np.ndarray]] = None,
                      dup_mask: Optional[np.ndarray] = None) -> np.ndarray:
    p = _as_int_points(pts)
    n = len(p)
    if n <= 4:
        return np.arange(n, dtype=np.int64)
    if tol_dbu <= 0:
        tol_dbu = 1.0

    theta, phi, lengths = metrics if metrics is not None else turn_metrics(p)
    corner_rad = math.radians(min(179.999, max(0.0, float(corner_angle_deg))))
    tiny_edge = 2.0
    prev_lengths = _shift_right_1d(lengths)
    min_adjacent = np.minimum(prev_lengths, lengths)
    short_corner = max(3.0, 1.5 * tol_dbu)

    # Fast exit: every vertex is already a genuine sharp corner (e.g., Manhattan / 45-deg traces).
    if np.all((theta >= corner_rad) & (min_adjacent >= short_corner)):
        return np.arange(n, dtype=np.int64)

    keys: set = set()
    window_steps = [k for k in (4, 8, 16, 32) if 2 * k < n]
    corner_mask = np.zeros(n, dtype=bool)
    corner_candidates = np.flatnonzero(theta >= corner_rad)
    if len(corner_candidates):
        short_ok = min_adjacent[corner_candidates] >= short_corner
        corner_mask[corner_candidates[short_ok]] = True
        need_wide = corner_candidates[~short_ok]
        if len(need_wide):
            if window_steps:
                wide = np.zeros(len(need_wide), dtype=np.float64)
                for steps in window_steps:
                    wide = np.maximum(wide, _wide_turn_at(p, need_wide, steps))
            else:
                wide = theta[need_wide]
            corner_mask[need_wide] = wide >= 0.7 * corner_rad

    significant_mask = (np.abs(phi) >= math.radians(1.0)) & (min_adjacent > tiny_edge)
    significant_turns = phi[significant_mask]
    sign_changes = 0
    if len(significant_turns) > 1:
        sign_changes = int(np.count_nonzero(np.diff(np.sign(significant_turns)) != 0))

    noise_free = sign_changes <= 2
    if noise_free:
        reduced = p
        reduced_map = np.arange(n, dtype=np.int64)
        red_phi = phi
    else:
        reduced_map = _closed_rdp_indices(p, 0.75 * tol_dbu)
        reduced = p[reduced_map]
        _, red_phi, _ = turn_metrics(reduced)

    if noise_free:
        for i in np.flatnonzero(corner_mask):
            keys.add(int(i))
    else:
        for local in np.flatnonzero(corner_mask[reduced_map]):
            keys.add(int(reduced_map[local]))

    curved = theta > math.radians(0.5)
    c_r1 = _shift_right_1d(curved)
    c_l1 = _shift_left_1d(curved)
    c_r2 = _shift_right_1d(c_r1)
    curved_near = curved | c_r1 | c_l1 | c_r2
    six_tol = 6.0 * tol_dbu
    neighbour = np.minimum(prev_lengths, _shift_left_1d(lengths))
    next_theta = _shift_left_1d(theta)
    long_edge_mask = (
        (lengths > six_tol)
        & (neighbour > tiny_edge)
        & (lengths > 3.5 * neighbour)
        & (curved_near | _shift_left_1d(curved_near))
        & ((lengths / np.maximum(neighbour, 1e-12) > 10.0) | (np.minimum(theta, next_theta) < math.radians(0.25)))
    )
    for i in np.flatnonzero(long_edge_mask):
        idx = int(i)
        keys.add(idx)
        keys.add((idx + 1) % n)

    if len(reduced) >= 4:
        if noise_free:
            red_min_adjacent = min_adjacent
        else:
            _, red_nxt = _prev_next_diffs(reduced.astype(np.float64))
            red_lengths = np.hypot(red_nxt[:, 0], red_nxt[:, 1])
            red_min_adjacent = np.minimum(_shift_right_1d(red_lengths), red_lengths)
        significant = np.flatnonzero((np.abs(red_phi) >= math.radians(1.0)) & (red_min_adjacent > tiny_edge))
        if len(significant) > 1:
            signs = np.sign(red_phi[significant])
            for k in np.flatnonzero(np.diff(signs) != 0):
                keys.add(int(reduced_map[significant[k + 1]]))
                keys.add(int(reduced_map[significant[k]]))

    if len(keys) >= 3:
        full_corners = corner_mask | (dup_mask if dup_mask is not None else _duplicate_vertex_mask(p))
        pruned = _prune_straight_keys(p, np.array(sorted(keys), dtype=np.int64), tol_dbu, corner_angle_deg,
                                      corners=full_corners)
        keys = {int(k) for k in pruned.tolist()}

    if len(keys) < 2:
        for idx in (
            int(np.argmin(p[:, 0])),
            int(np.argmax(p[:, 0])),
            int(np.argmin(p[:, 1])),
            int(np.argmax(p[:, 1])),
        ):
            keys.add(idx)

    if len(keys) < 2:
        keys.add(0)
        keys.add(n // 2)

    return np.array(sorted(keys), dtype=np.int64)


def split_chains(pts: np.ndarray, key_indices: np.ndarray) -> List[np.ndarray]:
    p = _as_int_points(pts)
    n = len(p)
    keys = sorted({int(k) % n for k in np.asarray(key_indices).tolist()})
    if len(keys) < 2:
        keys = [0, n // 2]
    chains: List[np.ndarray] = []
    m = len(keys)
    for j in range(m):
        a = keys[j]
        b = keys[(j + 1) % m]
        if a == b:
            continue
        if b > a:
            idx = np.arange(a, b + 1, dtype=np.int64)
        else:
            idx = np.concatenate([np.arange(a, n, dtype=np.int64), np.arange(0, b + 1, dtype=np.int64)])
        chains.append(p[idx])
    return chains


def _dedupe_open(chain: np.ndarray) -> np.ndarray:
    if len(chain) <= 1:
        return chain.copy()
    keep = np.ones(len(chain), dtype=bool)
    keep[1:] = np.any(chain[1:] != chain[:-1], axis=1)
    return chain[keep]


def _uniform_resample(chain: np.ndarray, segments: int, *, return_indices: bool = False):
    p = chain.astype(np.float64)
    if len(chain) < 2 or segments < 1:
        res = chain.copy()
        return (res, np.arange(len(res), dtype=np.int64)) if return_indices else res
    lengths = np.linalg.norm(np.diff(p, axis=0), axis=1)
    cumulative = np.concatenate([[0.0], np.cumsum(lengths)])
    total = float(cumulative[-1])
    if total <= 0.0:
        res = chain.copy()
        return (res, np.arange(len(res), dtype=np.int64)) if return_indices else res
    s = np.arange(1, segments, dtype=np.float64) / float(segments) * total
    idx = np.clip(np.searchsorted(cumulative, s, side='right') - 1, 0, len(lengths) - 1)
    denom = lengths[idx]
    t = (s - cumulative[idx]) / np.where(denom > 0.0, denom, 1.0)
    source = p[idx] + t[:, None] * (p[idx + 1] - p[idx])
    out = np.empty((segments + 1, 2), dtype=np.int64)
    out[0] = chain[0]
    out[-1] = chain[-1]
    if segments > 1:
        out[1:-1] = np.rint(source).astype(np.int64)
    if return_indices:
        orig_idx = np.empty(segments + 1, dtype=np.int64)
        orig_idx[0] = 0
        orig_idx[-1] = len(chain) - 1
        if segments > 1:
            orig_idx[1:-1] = idx
        return out, orig_idx
    return out


def _fit_circle(points: np.ndarray) -> Optional[Tuple[np.ndarray, float, np.ndarray]]:
    p = np.asarray(points, dtype=np.float64)
    n = len(p)
    if n < 3:
        return None
    centre_shift = p.mean(axis=0)
    q = p - centre_shift
    x, y = q[:, 0], q[:, 1]
    # Because q is mean-centered (sum(x) == sum(y) == 0), the 3x3 algebraic
    # circle normal matrix decouples into a 2x2 block for (d, e) and f = -mean(r^2).
    x2 = x * x
    y2 = y * y
    r2_vec = x2 + y2
    sxx = float(x2.sum())
    syy = float(y2.sum())
    sxy = float((x * y).sum())
    scale = max(sxx, syy, abs(sxy), float(n))
    if not np.isfinite(scale) or scale <= 0.0:
        return None
    det = sxx * syy - sxy * sxy
    if not np.isfinite(det) or abs(det) <= 1e-12 * scale * scale:
        return None
    sxr = float((x * r2_vec).sum())
    syr = float((y * r2_vec).sum())
    f = -float(r2_vec.sum()) / float(n)
    d = (-sxr * syy + syr * sxy) / det
    e = (-sxx * syr + sxy * sxr) / det
    cx, cy = -d / 2.0, -e / 2.0
    r2 = cx * cx + cy * cy - f
    if not np.isfinite(r2) or r2 <= 0.0:
        return None
    radius = math.sqrt(r2)
    centre = np.array([cx, cy], dtype=np.float64) + centre_shift
    radial = np.abs(np.hypot(p[:, 0] - centre[0], p[:, 1] - centre[1]) - radius)
    if not np.isfinite(radial).all():
        return None
    return centre, radius, radial


def _fit_circle_scalar(points: np.ndarray) -> Optional[Tuple[float, float, float, float]]:
    """Fast algebraic circle fit returning (cx, cy, radius, max_radial_error) with minimal allocations."""
    n = len(points)
    if n < 3:
        return None
    if n <= 64:
        xs = points[:, 0].tolist()
        ys = points[:, 1].tolist()
        inv_n = 1.0 / n
        mx = sum(xs) * inv_n
        my = sum(ys) * inv_n
        sxx = syy = sxy = sxr = syr = sr2 = 0.0
        for px, py in zip(xs, ys):
            x = px - mx
            y = py - my
            x2 = x * x
            y2 = y * y
            r2 = x2 + y2
            sxx += x2
            syy += y2
            sxy += x * y
            sxr += x * r2
            syr += y * r2
            sr2 += r2
        scale = max(sxx, syy, abs(sxy), float(n))
        if not math.isfinite(scale) or scale <= 0.0:
            return None
        det = sxx * syy - sxy * sxy
        if not math.isfinite(det) or abs(det) <= 1e-12 * scale * scale:
            return None
        f = -sr2 * inv_n
        d = (-sxr * syy + syr * sxy) / det
        e = (-sxx * syr + sxy * sxr) / det
        cx0 = -0.5 * d
        cy0 = -0.5 * e
        r2_val = cx0 * cx0 + cy0 * cy0 - f
        if not math.isfinite(r2_val) or r2_val <= 0.0:
            return None
        radius = math.sqrt(r2_val)
        cx = cx0 + mx
        cy = cy0 + my
        max_err = 0.0
        for px, py in zip(xs, ys):
            err = abs(math.hypot(px - cx, py - cy) - radius)
            if err > max_err:
                max_err = err
        if not math.isfinite(max_err):
            return None
        return cx, cy, radius, max_err
    fitted = _fit_circle(points)
    if fitted is None:
        return None
    centre, radius, radial = fitted
    return float(centre[0]), float(centre[1]), float(radius), float(radial.max())


def _min3_seg_dist2_vec(px: np.ndarray, py: np.ndarray,
                        ax: np.ndarray, ay: np.ndarray,
                        bx: np.ndarray, by: np.ndarray,
                        s0: np.ndarray, n_seg: int) -> float:
    """Vectorized max over k of min_{s in {s0-1, s0, s0+1}} dist2(P[k], seg[s])."""
    best = None
    for delta in (0, -1, 1):
        idx = np.clip(s0 + delta, 0, n_seg - 1)
        sax = ax[idx]
        say = ay[idx]
        dx = bx[idx] - sax
        dy = by[idx] - say
        den = dx * dx + dy * dy
        qx = px - sax
        qy = py - say
        safe = np.where(den > 0.0, den, 1.0)
        t = np.clip((qx * dx + qy * dy) / safe, 0.0, 1.0)
        t = np.where(den > 0.0, t, 0.0)
        rx = qx - t * dx
        ry = qy - t * dy
        d2 = rx * rx + ry * ry
        best = d2 if best is None else np.minimum(best, d2)
    return float(best.max(initial=0.0))


def _local_monotone_dev2(orig_x: list, orig_y: list, orig_u: np.ndarray,
                         cand_x: list, cand_y: list, cand_u: np.ndarray,
                         limit2: float) -> Tuple[float, np.ndarray]:
    """O(n + m) upper-bound bidirectional deviation between two chains monotone along parameter u in [0, 1].

    Because checking 3 local segments around the matched parameter u is an upper bound on global
    min distance to the polyline, returning d2 <= limit2 is mathematically guaranteed safe (zero
    false positives). Also returns mapped original indices for each candidate vertex.
    """
    n = len(orig_x)
    m = len(cand_x)
    n_seg = n - 1
    m_seg = m - 1
    c_pos_arr = np.clip(np.searchsorted(cand_u, orig_u, side='right') - 1, 0, m_seg - 1)
    if n >= 256:
        ox = np.asarray(orig_x, dtype=np.float64)
        oy = np.asarray(orig_y, dtype=np.float64)
        cx = np.asarray(cand_x, dtype=np.float64)
        cy = np.asarray(cand_y, dtype=np.float64)
        d1 = _min3_seg_dist2_vec(ox, oy, cx[:-1], cy[:-1], cx[1:], cy[1:], c_pos_arr, m_seg)
        if d1 > limit2:
            return d1, np.empty(0, dtype=np.int64)
        o_idx = np.clip(np.searchsorted(orig_u, cand_u, side='right') - 1, 0, n_seg - 1)
        d2 = _min3_seg_dist2_vec(cx, cy, ox[:-1], oy[:-1], ox[1:], oy[1:], o_idx, n_seg)
        max_d2 = d1 if d1 >= d2 else d2
        if max_d2 > limit2:
            return max_d2, np.empty(0, dtype=np.int64)
        mapped = o_idx.astype(np.int64, copy=True)
        mapped[0] = 0
        mapped[-1] = n - 1
        return max_d2, mapped

    max_d2 = 0.0
    # 1. orig -> cand (fast zero-allocation scalar path for short chains)
    c_pos = c_pos_arr.tolist()
    for k in range(n):
        px = orig_x[k]
        py = orig_y[k]
        s0 = c_pos[k]
        lo_s = s0 - 1 if s0 > 0 else 0
        hi_s = s0 + 2 if s0 + 1 < m_seg else m_seg
        best = float('inf')
        for s in range(lo_s, hi_s):
            ax = cand_x[s]; ay = cand_y[s]
            dx = cand_x[s + 1] - ax; dy = cand_y[s + 1] - ay
            den = dx * dx + dy * dy
            qx = px - ax; qy = py - ay
            if den <= 0.0:
                d = qx * qx + qy * qy
            else:
                dot = qx * dx + qy * dy
                if dot <= 0.0:
                    d = qx * qx + qy * qy
                elif dot >= den:
                    rx = qx - dx; ry = qy - dy
                    d = rx * rx + ry * ry
                else:
                    c = qx * dy - qy * dx
                    d = (c * c) / den
            if d < best:
                best = d
        if best > max_d2:
            max_d2 = best
            if max_d2 > limit2:
                return max_d2, np.empty(0, dtype=np.int64)
    # 2. cand -> orig
    o_idx = np.clip(np.searchsorted(orig_u, cand_u, side='right') - 1, 0, n_seg - 1)
    o_pos = o_idx.tolist()
    for q in range(m):
        px = cand_x[q]
        py = cand_y[q]
        s0 = o_pos[q]
        lo_s = s0 - 1 if s0 > 0 else 0
        hi_s = s0 + 2 if s0 + 1 < n_seg else n_seg
        best = float('inf')
        for s in range(lo_s, hi_s):
            ax = orig_x[s]; ay = orig_y[s]
            dx = orig_x[s + 1] - ax; dy = orig_y[s + 1] - ay
            den = dx * dx + dy * dy
            qx = px - ax; qy = py - ay
            if den <= 0.0:
                d = qx * qx + qy * qy
            else:
                dot = qx * dx + qy * dy
                if dot <= 0.0:
                    d = qx * qx + qy * qy
                elif dot >= den:
                    rx = qx - dx; ry = qy - dy
                    d = rx * rx + ry * ry
                else:
                    c = qx * dy - qy * dx
                    d = (c * c) / den
            if d < best:
                best = d
        if best > max_d2:
            max_d2 = best
            if max_d2 > limit2:
                return max_d2, np.empty(0, dtype=np.int64)
    mapped = o_idx.astype(np.int64, copy=True)
    mapped[0] = 0
    mapped[-1] = n - 1
    return max_d2, mapped


def _optimize_arc(chain: np.ndarray, tol_dbu: float) -> Optional[ChainResult]:
    n = len(chain)
    if n < 4 or tol_dbu <= 0:
        return None
    fitted = _fit_circle_scalar(chain)
    if fitted is None:
        return None
    cx, cy, radius, max_fit_error = fitted
    if not (tol_dbu < radius < 1e9):
        return None
    if max_fit_error > 0.45 * tol_dbu:
        return None
    eps = 1e-7
    if n <= 64:
        xs = chain[:, 0].tolist()
        ys = chain[:, 1].tolist()
        prev_ang = math.atan2(ys[0] - cy, xs[0] - cx)
        start_angle = prev_ang
        sweep = 0.0
        sign = 0
        cum_ang = [0.0] * n
        for k in range(1, n):
            ang = math.atan2(ys[k] - cy, xs[k] - cx)
            diff = (ang - prev_ang + math.pi) % TWO_PI - math.pi
            prev_ang = ang
            if abs(diff) >= math.pi - 1e-6:
                return None
            if diff > eps:
                if sign < 0:
                    return None
                sign = 1
            elif diff < -eps:
                if sign > 0:
                    return None
                sign = -1
            else:
                return None
            sweep += diff
            cum_ang[k] = sweep
        orig_u = np.array(cum_ang, dtype=np.float64)
    else:
        xs = chain[:, 0].tolist()
        ys = chain[:, 1].tolist()
        raw = np.arctan2(chain[:, 1].astype(np.float64) - cy, chain[:, 0].astype(np.float64) - cx)
        diffs = (np.diff(raw) + math.pi) % TWO_PI - math.pi
        if len(diffs) == 0:
            return None
        if not (np.all(diffs > eps) or np.all(diffs < -eps)):
            return None
        if np.any(np.abs(diffs) >= math.pi - 1e-6):
            return None
        orig_u = np.empty(n, dtype=np.float64)
        orig_u[0] = 0.0
        np.cumsum(diffs, out=orig_u[1:])
        sweep = float(orig_u[-1])
        start_angle = float(raw[0])
    if not (1e-6 < abs(sweep) < TWO_PI - 1e-9):
        return None

    # Exact geometric lower-bound early exit (using Minimax balanced-radius step so
    # Minimax compression opportunities are never short-circuited): ONLY bail out if BOTH
    # the global Minimax chord count AND every local 3-point chord deviation exceed tol_dbu.
    eps_opt = tol_dbu + max_fit_error + 1e-6
    if eps_opt < radius:
        ratio_opt = max(-1.0, min(1.0, (radius - eps_opt) / (radius + eps_opt)))
        step_opt = 2.0 * math.acos(ratio_opt)
        if math.isfinite(step_opt) and step_opt > 1e-12:
            if max(2, int(math.ceil(abs(sweep) / step_opt))) + 1 >= n:
                tol2_chk = tol_dbu * tol_dbu
                all_local_strict = True
                for k in range(1, n - 1):
                    if _point_to_seg_scalar_dist2(xs[k], ys[k], xs[k - 1], ys[k - 1], xs[k + 1], ys[k + 1]) <= tol2_chk:
                        all_local_strict = False
                        break
                if all_local_strict:
                    return ChainResult(chain.copy(), False, 0.0, 'kept')

    eps_eff = max(tol_dbu - max_fit_error - 0.75, 0.25 * tol_dbu)
    ratio_in = min(1.0, max(-1.0, 1.0 - eps_eff / radius))
    step_in = 2.0 * math.acos(ratio_in)
    if not np.isfinite(step_in) or step_in <= 1e-12:
        return None
    seg_in = max(2, int(math.ceil(abs(sweep) / step_in)))

    ratio_mm = min(1.0, max(-1.0, (radius - eps_eff) / (radius + eps_eff)))
    step_mm = 2.0 * math.acos(ratio_mm)
    seg_mm = max(2, int(math.ceil(abs(sweep) / step_mm))) if (np.isfinite(step_mm) and step_mm > 1e-12) else seg_in

    if min(seg_mm, seg_in) + 1 > n:
        return None

    orig_u = orig_u / sweep
    orig_u[0] = 0.0
    orig_u[-1] = 1.0
    limit2 = (tol_dbu + 1e-9) ** 2
    sweep_sign = 1.0 if sweep > 0.0 else -1.0

    # Original signed chord-relative area (2x) for winding / non-degeneracy protection.
    ox0, oy0 = float(xs[0]), float(ys[0])
    orig_area2 = 0.0
    for k in range(1, n - 1):
        orig_area2 += (xs[k] - ox0) * (ys[k + 1] - oy0) - (ys[k] - oy0) * (xs[k + 1] - ox0)

    def _build_arc_candidate(seg_count: int, balanced: bool) -> Optional[ChainResult]:
        if seg_count < 2 or seg_count + 1 > n:
            return None
        if balanced and seg_count >= 3:
            # Because chain[0] and chain[-1] stay pinned on radius R while interior vertices
            # lie on balanced radius R' > R, weighting the two end chords by sqrt(3)/2 equalizes
            # end-chord and interior-chord radial sag to the Minimax bound [-eps, +eps] without
            # widening interior spans past the tolerance cap.
            w_end = 0.8660254037844386  # sqrt(3) / 2
            total_w = float(seg_count - 2) + 2.0 * w_end
            u_vals = np.empty(seg_count + 1, dtype=np.float64)
            u_vals[0] = 0.0
            u_vals[-1] = 1.0
            u_vals[1:-1] = (w_end + np.arange(seg_count - 1, dtype=np.float64)) / total_w
            ts_full = u_vals
            half_step = abs(sweep) / (2.0 * total_w)
        else:
            ts_full = np.linspace(0.0, 1.0, seg_count + 1, dtype=np.float64)
            half_step = abs(sweep) / (2.0 * float(seg_count))
        angles = start_angle + ts_full[1:-1] * sweep
        if balanced:
            cos_half = math.cos(half_step)
            if 1.0 + cos_half <= 1e-12:
                return None
            r_use = min((2.0 * radius) / (1.0 + cos_half), radius + eps_eff)
        else:
            r_use = radius
        candidate = np.empty((seg_count + 1, 2), dtype=np.int64)
        candidate[0] = chain[0]
        candidate[-1] = chain[-1]
        candidate[1:-1, 0] = np.rint(cx + r_use * np.cos(angles)).astype(np.int64)
        candidate[1:-1, 1] = np.rint(cy + r_use * np.sin(angles)).astype(np.int64)
        if len(candidate) > 1:
            keep = np.ones(len(candidate), dtype=bool)
            keep[1:] = np.any(candidate[1:] != candidate[:-1], axis=1)
            if not keep.all():
                candidate = candidate[keep]
                cand_u = ts_full[keep]
            else:
                cand_u = ts_full
        else:
            cand_u = ts_full
        m_c = len(candidate)
        if m_c < 2:
            return None
        # Winding & angular-monotonicity non-degeneracy check relative to circle center.
        cxs = candidate[:, 0].tolist()
        cys = candidate[:, 1].tolist()
        if m_c >= 3:
            prev_a = math.atan2(cys[0] - cy, cxs[0] - cx)
            cand_area2 = 0.0
            for k in range(1, m_c):
                cur_a = math.atan2(cys[k] - cy, cxs[k] - cx)
                da = (cur_a - prev_a + math.pi) % TWO_PI - math.pi
                if da * sweep_sign <= 1e-9 or abs(da) >= math.pi - 1e-6:
                    return None
                prev_a = cur_a
                if k < m_c - 1:
                    cand_area2 += (cxs[k] - ox0) * (cys[k + 1] - oy0) - (cys[k] - oy0) * (cxs[k + 1] - ox0)
            if abs(orig_area2) > 1.0 and cand_area2 * orig_area2 <= 0.0:
                return None
        dev2, mapped_idx = _local_monotone_dev2(xs, ys, orig_u, cxs, cys, cand_u, limit2)
        if dev2 <= limit2:
            return ChainResult(candidate, True, math.sqrt(dev2), 'arc', orig_indices=mapped_idx)
        dev2 = _chain_max_deviation2(chain, candidate, limit2=limit2)
        if dev2 <= limit2:
            return ChainResult(candidate, True, math.sqrt(dev2), 'arc')
        return None

    # 1. Try Minimax balanced-radius resampling (including seg_mm - 1 and seg_mm + 1 to catch tight rounding).
    best_mm: Optional[ChainResult] = None
    mm_probes = []
    for seg_cand in (
        seg_mm - 1 if seg_mm > 2 else None,
        seg_mm,
        seg_mm + 1,
        max(seg_mm + 2, int(math.ceil(seg_mm * 1.15))),
        max(seg_mm + 3, int(math.ceil(seg_mm * 1.30))),
    ):
        if seg_cand is not None and 2 <= seg_cand and seg_cand + 1 <= n and seg_cand not in mm_probes:
            mm_probes.append(seg_cand)
    for seg_try in mm_probes:
        res = _build_arc_candidate(seg_try, True)
        if res is not None:
            best_mm = res
            break

    # 2. If Minimax already strictly beat the inscribed segment count, return immediately;
    #    otherwise also evaluate classic inscribed resampling and pick the better candidate
    #    so Minimax never produces more vertices than the original inscribed algorithm.
    if best_mm is not None and len(best_mm.pts) < min(n, seg_in + 1):
        return best_mm

    best_in: Optional[ChainResult] = None
    seg_cur = seg_in
    for _ in range(3):
        if seg_cur + 1 > n:
            break
        if best_mm is not None and seg_cur + 1 > len(best_mm.pts):
            break
        res = _build_arc_candidate(seg_cur, False)
        if res is not None:
            best_in = res
            break
        seg_cur = max(seg_cur + 1, int(math.ceil(seg_cur * 1.3)))

    if best_mm is not None and best_in is not None:
        if len(best_mm.pts) < len(best_in.pts):
            return best_mm
        if len(best_in.pts) < len(best_mm.pts):
            return best_in
        return best_mm if best_mm.max_dev <= best_in.max_dev else best_in
    return best_mm if best_mm is not None else best_in


def _uniform_resample_precomputed(chain: np.ndarray, p: np.ndarray, lengths: np.ndarray,
                                  cumulative: np.ndarray, total: float, segments: int,
                                  *, return_float: bool = False):
    """Zero-recompute uniform arc-length resampling returning (candidate_int, orig_idx, cand_u[, pts_float])."""
    cand_u = np.arange(segments + 1, dtype=np.float64) / float(segments)
    s = cand_u[1:-1] * total
    idx = np.clip(np.searchsorted(cumulative, s, side='right') - 1, 0, len(lengths) - 1)
    denom = lengths[idx]
    t = (s - cumulative[idx]) / np.where(denom > 0.0, denom, 1.0)
    source = p[idx] + t[:, None] * (p[idx + 1] - p[idx])
    out = np.empty((segments + 1, 2), dtype=np.int64)
    out[0] = chain[0]
    out[-1] = chain[-1]
    if segments > 1:
        out[1:-1] = np.rint(source).astype(np.int64)
    orig_idx = np.empty(segments + 1, dtype=np.int64)
    orig_idx[0] = 0
    orig_idx[-1] = len(chain) - 1
    if segments > 1:
        orig_idx[1:-1] = idx
    if return_float:
        pts_f = np.empty((segments + 1, 2), dtype=np.float64)
        pts_f[0] = p[0]
        pts_f[-1] = p[-1]
        if segments > 1:
            pts_f[1:-1] = source
        return out, orig_idx, cand_u, pts_f
    return out, orig_idx, cand_u


def _balanced_normal_curve_candidate(chain: np.ndarray, pts_f: np.ndarray, tol_dbu: float) -> Optional[np.ndarray]:
    """Apply bounded chord-midpoint normal half-offset to interior uniform curve samples.

    For a smooth quadratic curve with uniform step ``h``, the midpoint sagitta between
    ``P[j-1]`` and ``P[j+1]`` equals ``4 * e`` where ``e`` is the half-span chord error.
    Shifting interior vertices outward along the local chord normal by ``0.125 * s_perp``
    (capped at ``0.5 * tol_dbu``) balances chord deviation symmetrically across ``[-e/2, +e/2]``
    while keeping both chain endpoints fixed.
    """
    m = len(pts_f)
    if m < 3 or tol_dbu <= 0.0:
        return None
    a = pts_f[:-2]
    b = pts_f[2:]
    mid = 0.5 * (a + b)
    chord = b - a
    chord_len = np.hypot(chord[:, 0], chord[:, 1])
    valid = chord_len > 1e-9
    if not np.any(valid):
        return None
    safe_len = np.where(valid, chord_len, 1.0)
    nx = -chord[:, 1] / safe_len
    ny = chord[:, 0] / safe_len
    sag = pts_f[1:-1] - mid
    s_perp = sag[:, 0] * nx + sag[:, 1] * ny
    max_shift = 0.5 * float(tol_dbu)
    shift = np.where(valid, np.clip(0.125 * s_perp, -max_shift, max_shift), 0.0)
    if float(np.max(np.abs(shift))) < 0.25:
        return None
    out = np.empty((m, 2), dtype=np.int64)
    out[0] = chain[0]
    out[-1] = chain[-1]
    out[1:-1, 0] = np.rint(pts_f[1:-1, 0] + shift * nx).astype(np.int64)
    out[1:-1, 1] = np.rint(pts_f[1:-1, 1] + shift * ny).astype(np.int64)
    return out


def _optimize_mixed_straight_curved(chain: np.ndarray, tol_dbu: float, config: OptimizeConfig,
                                    rdp_keep: Optional[np.ndarray] = None) -> Optional[ChainResult]:
    """Separate straight/diagonal spans from curved spans so uniform resampling never dots straight diagonals."""
    n = len(chain)
    if n < 5:
        return None
    keep = rdp_keep if rdp_keep is not None else _rdp_indices(chain, tol_dbu)
    m_keep = len(keep)
    if m_keep <= 2 or m_keep >= n:
        return None
    keep_list = keep.tolist()
    pf = chain.astype(np.float64)
    xs = pf[:, 0].tolist()
    ys = pf[:, 1].tolist()
    tol_35_sq = (0.35 * tol_dbu) ** 2
    tol_65_sq = (0.65 * tol_dbu) ** 2
    six_tol = 6.0 * tol_dbu
    # Identify which RDP spans are genuine straight/diagonal runs vs curved arcs using zero-allocation scalar math.
    span_is_straight = [False] * (m_keep - 1)
    span_lens = [0.0] * (m_keep - 1)
    span_d2 = [0.0] * (m_keep - 1)
    for k in range(m_keep - 1):
        a = keep_list[k]
        b = keep_list[k + 1]
        ax, ay = xs[a], ys[a]
        bx, by = xs[b], ys[b]
        dx = bx - ax
        dy = by - ay
        chord = math.hypot(dx, dy)
        span_lens[k] = chord
        span_n = b - a
        if span_n >= 2:
            if span_n <= 65:
                d2 = _max_seg_dist2_slice(xs, ys, a + 1, b, ax, ay, bx, by)
            else:
                d2 = float(_point_to_seg_dist2(pf[a + 1 : b], ax, ay, bx, by).max(initial=0.0))
            span_d2[k] = d2
            if d2 <= tol_35_sq:
                span_is_straight[k] = True
                continue
            if chord >= six_tol and d2 <= tol_65_sq:
                # Check if interior points cross both sides of the chord (quantized straight) rather than bowing.
                if span_n <= 65:
                    has_pos = False
                    has_neg = False
                    for idx_m in range(a + 1, b):
                        s_val = (xs[idx_m] - ax) * dy - (ys[idx_m] - ay) * dx
                        if s_val >= 0.0:
                            has_pos = True
                        if s_val <= 0.0:
                            has_neg = True
                        if has_pos and has_neg:
                            span_is_straight[k] = True
                            break
                else:
                    sub = pf[a + 1 : b]
                    signed = (sub[:, 0] - ax) * dy - (sub[:, 1] - ay) * dx
                    if float(signed.min()) * float(signed.max()) <= 0.0:
                        span_is_straight[k] = True
                        continue

    # Also treat isolated long straight segments (e.g. tangent run next to a fine arc) as straight.
    if len(span_lens) >= 3:
        s_sorted = sorted(span_lens)
        mid_n = len(s_sorted)
        med = s_sorted[mid_n // 2] if (mid_n & 1) else 0.5 * (s_sorted[mid_n // 2 - 1] + s_sorted[mid_n // 2])
        long_thresh = max(six_tol, 3.0 * med)
        for k, chord in enumerate(span_lens):
            if not span_is_straight[k] and chord >= long_thresh:
                span_is_straight[k] = True

    if not any(span_is_straight) or all(span_is_straight):
        return None

    # Group contiguous curved spans and optimize each independently; collapse straight spans to 2 points.
    parts: List[np.ndarray] = []
    max_dev = 0.0
    methods = set()
    idx = 0
    m = len(span_is_straight)
    while idx < m:
        if span_is_straight[idx]:
            a = keep_list[idx]
            b = keep_list[idx + 1]
            seg = np.array([chain[a], chain[b]], dtype=np.int64)
            if b - a >= 2 and span_d2[idx] > 0.0:
                d_s = math.sqrt(span_d2[idx])
                if d_s > max_dev:
                    max_dev = d_s
            parts.append(seg if not parts else seg[1:])
            methods.add('straight')
            idx += 1
        else:
            start_idx = idx
            while idx < m and not span_is_straight[idx]:
                idx += 1
            a = keep_list[start_idx]
            b = keep_list[idx]
            sub_chain = chain[a : b + 1]
            sub_res = None
            if config.enable_arc_uniform:
                sub_res = _optimize_arc(sub_chain, tol_dbu)
            if sub_res is None:
                sub_rdp = keep[start_idx : idx + 1] - a
                sub_d2 = max((span_d2[k_s] for k_s in range(start_idx, idx)), default=0.0)
                sub_res = _optimize_general(
                    sub_chain, tol_dbu, config.enable_curve_uniform,
                    rdp_keep=sub_rdp, rdp_dev2=sub_d2,
                )
            if sub_res is not None:
                arr = sub_res.pts
                if sub_res.max_dev > max_dev:
                    max_dev = sub_res.max_dev
                methods.add(sub_res.method)
            else:
                arr = sub_chain
                methods.add('kept')
            parts.append(arr if not parts else arr[1:])
    merged = _dedupe_open(np.concatenate(parts, axis=0))
    if 2 <= len(merged) < n and max_dev <= tol_dbu + 1e-6:
        return ChainResult(merged, True, max_dev, '+'.join(sorted(methods)))
    return None


def _optimize_general(chain: np.ndarray, tol_dbu: float, enable_uniform: bool,
                      rdp_keep: Optional[np.ndarray] = None,
                      rdp_dev2: Optional[float] = None) -> Optional[ChainResult]:
    n = len(chain)
    if n <= 2:
        return None
    limit2 = (tol_dbu + 1e-9) ** 2
    if rdp_keep is None:
        rdp_keep, rdp_dev2 = _rdp_indices_with_dev(chain, tol_dbu)
    rdp_count = len(rdp_keep)
    if enable_uniform:
        segments = rdp_count - 1
        if segments >= 2 and segments + 1 < n:
            p_f = chain.astype(np.float64)
            diffs = np.diff(p_f, axis=0)
            lengths = np.hypot(diffs[:, 0], diffs[:, 1])
            cumulative = np.empty(n, dtype=np.float64)
            cumulative[0] = 0.0
            np.cumsum(lengths, out=cumulative[1:])
            total = float(cumulative[-1])
            if total > 0.0:
                orig_u = cumulative / total
                orig_u[-1] = 1.0
                orig_x = p_f[:, 0].tolist()
                orig_y = p_f[:, 1].tolist()
                seen = set()
                max_allowed = min(n - 1, max(rdp_count + 2, int(math.ceil(rdp_count * 1.35))))
                fewer_segs = sorted({s for s in (max(2, segments - 2), max(2, segments - 1)) if 2 <= s < segments})
                probe_segs = [
                    *fewer_segs,
                    segments,
                    segments + 1,
                    int(math.ceil(segments * 1.25)),
                    int(math.ceil(segments * 1.5)),
                    2 * segments,
                ]

                def _eval_curve_cand(cand_arr, cand_u_arr, fallback_orig_idx):
                    if len(cand_arr) < 3:
                        return None, float('inf')
                    if len(cand_arr) > 1:
                        keep_c = np.ones(len(cand_arr), dtype=bool)
                        keep_c[1:] = np.any(cand_arr[1:] != cand_arr[:-1], axis=1)
                        if not keep_c.all():
                            cand_arr = cand_arr[keep_c]
                            cand_u_arr = cand_u_arr[keep_c]
                            if fallback_orig_idx is not None:
                                fallback_orig_idx = fallback_orig_idx[keep_c].copy()
                                if len(fallback_orig_idx) >= 2:
                                    fallback_orig_idx[0] = 0
                                    fallback_orig_idx[-1] = n - 1
                            if len(cand_arr) < 3:
                                return None, float('inf')
                    dev2, mapped_idx = _local_monotone_dev2(
                        orig_x, orig_y, orig_u,
                        cand_arr[:, 0].tolist(), cand_arr[:, 1].tolist(), cand_u_arr, limit2,
                    )
                    if dev2 <= limit2:
                        return ChainResult(cand_arr, True, math.sqrt(dev2), 'curve-uniform', orig_indices=mapped_idx), dev2
                    if dev2 <= 4.0 * limit2:
                        dev2 = _chain_max_deviation2(chain, cand_arr, limit2=limit2)
                        if dev2 <= limit2:
                            return ChainResult(cand_arr, True, math.sqrt(dev2), 'curve-uniform', orig_indices=fallback_orig_idx), dev2
                    return None, dev2

                prev_fail_ratio = 0.0
                for cand_seg in probe_segs:
                    if cand_seg in seen or not (2 <= cand_seg < max_allowed):
                        continue
                    if cand_seg > segments and prev_fail_ratio > 16.0 and cand_seg < int(math.ceil(segments * 1.5)):
                        continue
                    seen.add(cand_seg)
                    want_bal = cand_seg <= segments + 1
                    if want_bal:
                        candidate, cand_orig_idx, cand_u, pts_f = _uniform_resample_precomputed(
                            chain, p_f, lengths, cumulative, total, cand_seg, return_float=True,
                        )
                    else:
                        candidate, cand_orig_idx, cand_u = _uniform_resample_precomputed(
                            chain, p_f, lengths, cumulative, total, cand_seg,
                        )
                        pts_f = None
                    res_u, dev2_u = _eval_curve_cand(candidate, cand_u, cand_orig_idx)
                    if res_u is not None:
                        return res_u
                    if want_bal and pts_f is not None and dev2_u <= 16.0 * limit2:
                        cand_bal = _balanced_normal_curve_candidate(chain, pts_f, tol_dbu)
                        if cand_bal is not None and not np.array_equal(cand_bal, candidate):
                            res_b, dev2_b = _eval_curve_cand(cand_bal, cand_u, cand_orig_idx)
                            if res_b is not None:
                                return res_b
                            if dev2_b < dev2_u:
                                dev2_u = dev2_b
                    if cand_seg >= segments:
                        prev_fail_ratio = dev2_u / max(limit2, 1e-18)
    simplified = chain[rdp_keep]
    if 2 <= len(simplified) < n:
        if rdp_dev2 is not None and rdp_dev2 <= limit2:
            return ChainResult(simplified, True, math.sqrt(rdp_dev2), 'rdp', orig_indices=rdp_keep)
        dev2 = _chain_max_deviation2(chain, simplified, limit2=limit2)
        if dev2 <= limit2:
            return ChainResult(simplified, True, math.sqrt(dev2), 'rdp', orig_indices=rdp_keep)
    return None


def optimize_chain(chain: np.ndarray, tol_dbu: float, config: OptimizeConfig) -> ChainResult:
    p = np.asarray(chain, dtype=np.int64)
    n = len(p)
    if n <= 2 or tol_dbu <= 0:
        return ChainResult(p.copy(), False, 0.0, 'kept')
    if n <= 64:
        xs = p[:, 0].tolist()
        ys = p[:, 1].tolist()
        dmax2 = _max_seg_dist2_slice(xs, ys, 1, n - 1, float(xs[0]), float(ys[0]), float(xs[-1]), float(ys[-1]))
    else:
        pf = p.astype(np.float64)
        dmax2 = float(_point_to_seg_dist2(pf[1:-1], pf[0, 0], pf[0, 1], pf[-1, 0], pf[-1, 1]).max(initial=0.0))
    if dmax2 <= tol_dbu * tol_dbu:
        return ChainResult(np.array([p[0], p[-1]], dtype=np.int64), True, math.sqrt(dmax2), 'straight',
                           orig_indices=np.array([0, n - 1], dtype=np.int64))
    if config.enable_arc_uniform:
        arc = _optimize_arc(p, tol_dbu)
        if arc is not None:
            return arc
    rdp_keep, rdp_dev2 = _rdp_indices_with_dev(p, tol_dbu)
    mixed = _optimize_mixed_straight_curved(p, tol_dbu, config, rdp_keep=rdp_keep)
    if mixed is not None:
        return mixed
    general = _optimize_general(p, tol_dbu, config.enable_curve_uniform, rdp_keep=rdp_keep, rdp_dev2=rdp_dev2)
    if general is not None:
        return general
    return ChainResult(p.copy(), False, 0.0, 'kept')


def _assemble_ring_with_origins(chains: List[np.ndarray], chain_results: List[ChainResult],
                                key_indices: np.ndarray, n_orig: int) -> Tuple[np.ndarray, np.ndarray]:
    """Assemble closed ring while tracking each output vertex's monotonic index in the original cleaned ring."""
    pts_parts: List[np.ndarray] = []
    idx_parts: List[np.ndarray] = []
    m_keys = len(key_indices)
    for j, (orig_chain, result) in enumerate(zip(chains, chain_results)):
        arr = result.pts
        if len(arr) == 0:
            continue
        start_k = int(key_indices[j]) % n_orig
        end_k = int(key_indices[(j + 1) % m_keys]) % n_orig
        n_c = len(orig_chain)
        m_a = len(arr)
        if not result.changed and m_a == n_c:
            local_pos = (start_k + np.arange(n_c, dtype=np.int64)) % n_orig
        elif result.orig_indices is not None and len(result.orig_indices) == m_a:
            local_pos = (start_k + result.orig_indices) % n_orig
        else:
            local_pos = np.empty(m_a, dtype=np.int64)
            local_pos[0] = start_k
            local_pos[-1] = end_k
            if m_a > 2:
                oc_x = orig_chain[:, 0].tolist()
                oc_y = orig_chain[:, 1].tolist()
                ar_x = arr[:, 0].tolist()
                ar_y = arr[:, 1].tolist()
                cursor = 0
                for q in range(1, m_a - 1):
                    tx = ar_x[q]
                    ty = ar_y[q]
                    best_idx = cursor
                    dx0 = oc_x[cursor] - tx
                    dy0 = oc_y[cursor] - ty
                    best_d2 = dx0 * dx0 + dy0 * dy0
                    # Monotonic curve scan: only early-break once we already advanced past cursor.
                    worsening = 0
                    for idx_c in range(cursor + 1, n_c):
                        dx_c = oc_x[idx_c] - tx
                        dy_c = oc_y[idx_c] - ty
                        d2_c = dx_c * dx_c + dy_c * dy_c
                        if d2_c < best_d2:
                            best_d2 = d2_c
                            best_idx = idx_c
                            worsening = 0
                        elif best_idx > cursor and d2_c > best_d2 * 4.0 + 16.0:
                            worsening += 1
                            if worsening >= 4:
                                break
                    cursor = best_idx
                    local_pos[q] = (start_k + cursor) % n_orig
        if j > 0:
            arr = arr[1:]
            local_pos = local_pos[1:]
        if len(arr):
            pts_parts.append(arr)
            idx_parts.append(local_pos)
    if not pts_parts:
        return np.zeros((0, 2), dtype=np.int64), np.zeros(0, dtype=np.int64)
    ring = np.concatenate(pts_parts, axis=0)
    orig_pos = np.concatenate(idx_parts, axis=0)
    if len(ring) > 1:
        keep = np.ones(len(ring), dtype=bool)
        keep[1:] = np.any(ring[1:] != ring[:-1], axis=1)
        ring = ring[keep]
        orig_pos = orig_pos[keep]
    if len(ring) > 1 and np.array_equal(ring[0], ring[-1]):
        ring = ring[:-1]
        orig_pos = orig_pos[:-1]
    return ring, orig_pos


def _collapse_straight_runs(ring: np.ndarray, orig_pos: np.ndarray, orig_cleaned: np.ndarray,
                            tol_dbu: float, corner_angle_deg: float,
                            *, dup_mask: Optional[np.ndarray] = None) -> Tuple[np.ndarray, bool, float]:
    """Collapse any remaining collinear or near-collinear straight/diagonal runs within tol_dbu of orig_cleaned."""
    if len(ring) <= 3 or tol_dbu <= 0:
        return ring, False, 0.0
    changed = False
    # Step 1: exact collinear cleanup keeping orig_pos aligned
    while len(ring) > 3:
        prev, nxt = _prev_next_diffs(ring)
        cross = prev[:, 0] * nxt[:, 1] - prev[:, 1] * nxt[:, 0]
        dot = prev[:, 0] * nxt[:, 0] + prev[:, 1] * nxt[:, 1]
        remove = (cross == 0) & (dot > 0)
        if not remove.any():
            break
        ring = ring[~remove]
        orig_pos = orig_pos[~remove]
        dup_mask = None
        changed = True
    if len(ring) <= 3:
        return ring, changed, 0.0

    # Step 2: rotate to sharpest corner so straight/diagonal spans never split across index 0
    theta, _, lengths = turn_metrics(ring)
    corner_rad = math.radians(min(179.999, max(0.0, float(corner_angle_deg))))
    min_adjacent = np.minimum(_shift_right_1d(lengths), lengths)
    short_corner = max(3.0, 1.5 * tol_dbu)
    definite_corners = (theta >= corner_rad) & (min_adjacent >= short_corner)
    if definite_corners.all():
        return ring, changed, 0.0

    # Vectorized 3-point chord screen: the inner loop's first probe (j = i + 2) breaks
    # immediately whenever dist2(ring[k], chord(ring[k-1], ring[k+1])) > lookahead_tol2,
    # and Step 3 wrap-around uses tol2 < lookahead_tol2. If NO non-corner vertex passes,
    # zero vertices can collapse — skip all list conversions, corner_mask & loop overhead!
    tol2 = float(tol_dbu) * float(tol_dbu)
    lookahead_tol2 = 4.0 * tol2
    ring_f = ring.astype(np.float64)
    non_corner = np.flatnonzero(~definite_corners)
    m = len(ring)
    p_prev = ring_f[(non_corner - 1) % m]
    p_curr = ring_f[non_corner]
    p_next = ring_f[(non_corner + 1) % m]
    dx = p_next[:, 0] - p_prev[:, 0]
    dy = p_next[:, 1] - p_prev[:, 1]
    denom = dx * dx + dy * dy
    qx = p_curr[:, 0] - p_prev[:, 0]
    qy = p_curr[:, 1] - p_prev[:, 1]
    dot3 = qx * dx + qy * dy
    safe_den = np.where(denom > 0.0, denom, 1.0)
    t3 = np.clip(dot3 / safe_den, 0.0, 1.0)
    t3 = np.where(denom > 0.0, t3, 0.0)
    rx = qx - t3 * dx
    ry = qy - t3 * dy
    if not np.any((rx * rx + ry * ry) <= lookahead_tol2):
        return ring, changed, 0.0

    anchor = int(np.argmax(theta))
    if anchor:
        ring = np.concatenate((ring[anchor:], ring[:anchor]), axis=0)
        ring_f = np.concatenate((ring_f[anchor:], ring_f[:anchor]), axis=0)
        orig_pos = np.concatenate((orig_pos[anchor:], orig_pos[:anchor]), axis=0)
        theta = np.concatenate((theta[anchor:], theta[:anchor]))
        lengths = np.concatenate((lengths[anchor:], lengths[:anchor]))
        if dup_mask is not None:
            dup_mask = np.concatenate((dup_mask[anchor:], dup_mask[:anchor]))

    corners = _corner_mask(ring, tol_dbu, corner_angle_deg, theta=theta, lengths=lengths, dup_mask=dup_mask)
    c_list = corners.tolist()
    orig_f = oxs = oys = None
    rxs = ring_f[:, 0].tolist()
    rys = ring_f[:, 1].tolist()
    op_list = orig_pos.tolist()
    n_orig = len(orig_cleaned)
    max_dev2 = 0.0

    out_indices = []
    i = 0
    while i < m:
        out_indices.append(i)
        ax, ay = rxs[i], rys[i]
        # Fast scan on ring using zero-allocation scalar lists before verifying against orig_cleaned.
        cand_j = i + 1
        misses = 0
        j = i + 2
        while j <= m:
            if j - 1 < m and c_list[j - 1]:
                break
            j_mod = j % m
            if j_mod == i:
                break
            bx, by = rxs[j_mod], rys[j_mod]
            px, py = rxs[j - 1], rys[j - 1]
            d2_last = _point_to_seg_scalar_dist2(px, py, ax, ay, bx, by)
            if d2_last > lookahead_tol2:
                break
            if d2_last <= tol2:
                if j == i + 2:
                    d2_ring = d2_last
                elif j - i <= 65:
                    d2_ring = _max_seg_dist2_slice(rxs, rys, i + 1, j, ax, ay, bx, by)
                else:
                    d2_ring = float(_point_to_seg_dist2(ring_f[i + 1 : j], ax, ay, bx, by).max(initial=0.0))
                if d2_ring <= tol2:
                    cand_j = j
                    misses = 0
                elif d2_ring <= lookahead_tol2 and misses < 2:
                    misses += 1
                else:
                    break
            elif misses < 2:
                misses += 1
            else:
                break
            j += 1

        best_j = i + 1
        best_d2 = 0.0
        if cand_j > i + 1:
            if orig_f is None:
                orig_f = orig_cleaned.astype(np.float64)
                oxs = orig_f[:, 0].tolist()
                oys = orig_f[:, 1].tolist()
            oi = op_list[i]
            # Verify the maximal straight candidate against orig_cleaned (shrink only if needed).
            for try_j in range(cand_j, i + 1, -1):
                j_mod = try_j % m
                oj = op_list[j_mod]
                span = (oj - oi) % n_orig
                if span == 0 or span >= n_orig - 1:
                    continue
                d2_orig = _max_seg_dist2_cyclic(oxs, oys, n_orig, oi, oj, ax, ay, rxs[j_mod], rys[j_mod], pf=orig_f)
                if d2_orig <= tol2:
                    best_j = try_j
                    best_d2 = d2_orig
                    break
        if best_j > i + 1:
            changed = True
            if best_d2 > max_dev2:
                max_dev2 = best_d2
        i = best_j

    if len(out_indices) < 3:
        return ring, changed, math.sqrt(max_dev2)

    out_ring = ring[out_indices]
    out_pos = orig_pos[out_indices]

    # Step 3: check closing wrap-around at index 0 if index 0 is not a genuine corner
    if len(out_ring) >= 4 and not c_list[out_indices[0]]:
        o_last = int(out_pos[-1])
        o_first = int(out_pos[1])
        span = (o_first - o_last) % n_orig
        if 0 < span < n_orig - 1:
            if orig_f is None:
                orig_f = orig_cleaned.astype(np.float64)
                oxs = orig_f[:, 0].tolist()
                oys = orig_f[:, 1].tolist()
            d2_wrap = _max_seg_dist2_cyclic(
                oxs, oys, n_orig, o_last, o_first,
                float(out_ring[-1, 0]), float(out_ring[-1, 1]),
                float(out_ring[1, 0]), float(out_ring[1, 1]), pf=orig_f,
            )
            if d2_wrap <= tol2:
                out_ring = out_ring[1:]
                changed = True
                if d2_wrap > max_dev2:
                    max_dev2 = d2_wrap

    return out_ring, changed, math.sqrt(max_dev2)


def _assemble_ring(chain_results: List[ChainResult]) -> np.ndarray:
    parts: List[np.ndarray] = []
    for index, result in enumerate(chain_results):
        arr = result.pts
        if index > 0 and len(arr) > 0:
            arr = arr[1:]
        if len(arr):
            parts.append(arr)
    if not parts:
        return np.zeros((0, 2), dtype=np.int64)
    ring = _dedupe_open(np.concatenate(parts, axis=0))
    if len(ring) > 1 and np.array_equal(ring[0], ring[-1]):
        ring = ring[:-1]
    return ring


def optimize_ring(pts: np.ndarray, tol_dbu: float, config: Optional[OptimizeConfig] = None) -> RingResult:
    """Optimize one closed ring given in integer database units."""
    cfg = config or OptimizeConfig()
    original = _as_int_points(pts)
    n0 = len(original)
    if n0 <= 4 or tol_dbu is None or tol_dbu <= 0:
        return RingResult(original.copy(), False, n0, n0, 0.0)
    try:
        base = original[0].copy()
        work = original - base
        cleaned = clean_ring(work)
        cleanup_changed = not (len(cleaned) == n0 and np.array_equal(cleaned, work))
        if len(cleaned) <= 4:
            return RingResult(cleaned + base, cleanup_changed, n0, len(cleaned), 0.0,
                              'cleanup' if cleanup_changed else 'unchanged')

        metrics = turn_metrics(cleaned)
        theta_c, phi_c, lens_c = metrics
        corner_rad_c = math.radians(min(179.999, max(0.0, float(cfg.corner_angle_deg))))
        dup_mask_cleaned = _duplicate_vertex_mask(cleaned)
        # Fast exit for already-minimal smooth circular vias/pads (e.g., uniform 32-gon circles):
        # all turns monotone and < corner_rad, no duplicate vertices, fits a circle whose optimistic
        # full-circle chord count >= len(cleaned) AND every local 3-point chord dev > tol_dbu.
        if (len(cleaned) >= 8 and not dup_mask_cleaned.any()
                and float(theta_c.max()) < corner_rad_c
                and (np.all(phi_c > 1e-7) or np.all(phi_c < -1e-7))):
            fitted_full = _fit_circle_scalar(cleaned)
            if fitted_full is not None:
                _, _, rad_f, err_f = fitted_full
                if tol_dbu < rad_f < 1e9 and err_f <= 0.45 * tol_dbu:
                    eps_opt = tol_dbu + err_f + 1e-6
                    if eps_opt < rad_f:
                        ratio_opt_f = max(-1.0, min(1.0, (rad_f - eps_opt) / (rad_f + eps_opt)))
                        step_opt = 2.0 * math.acos(ratio_opt_f)
                        if math.isfinite(step_opt) and step_opt > 1e-12:
                            if int(math.ceil(TWO_PI / step_opt)) >= len(cleaned):
                                cf = cleaned.astype(np.float64)
                                p_pr = np.empty_like(cf); p_pr[0] = cf[-1]; p_pr[1:] = cf[:-1]
                                p_nx = np.empty_like(cf); p_nx[:-1] = cf[1:]; p_nx[-1] = cf[0]
                                dx_f = p_nx[:, 0] - p_pr[:, 0]; dy_f = p_nx[:, 1] - p_pr[:, 1]
                                den_f = dx_f * dx_f + dy_f * dy_f
                                qx_f = cf[:, 0] - p_pr[:, 0]; qy_f = cf[:, 1] - p_pr[:, 1]
                                t_f = np.clip((qx_f * dx_f + qy_f * dy_f) / np.where(den_f > 0.0, den_f, 1.0), 0.0, 1.0)
                                t_f = np.where(den_f > 0.0, t_f, 0.0)
                                rx_f = qx_f - t_f * dx_f; ry_f = qy_f - t_f * dy_f
                                if np.all((rx_f * rx_f + ry_f * ry_f) > tol_dbu * tol_dbu):
                                    if cleanup_changed:
                                        return RingResult(cleaned + base, True, n0, len(cleaned), 0.0, 'cleanup')
                                    return RingResult(original.copy(), False, n0, n0, 0.0, 'unchanged')

        keys = detect_key_points(cleaned, tol_dbu, cfg.corner_angle_deg,
                                 metrics=metrics, dup_mask=dup_mask_cleaned)
        if len(keys) == len(cleaned):
            # Fast exit: if every vertex is a long-edge sharp corner, no diagonal collapse is possible.
            short_c = max(3.0, 1.5 * tol_dbu)
            if np.all((theta_c >= corner_rad_c) & (np.minimum(_shift_right_1d(lens_c), lens_c) >= short_c)):
                if cleanup_changed:
                    return RingResult(cleaned + base, True, n0, len(cleaned), 0.0, 'cleanup')
                return RingResult(original.copy(), False, n0, n0, 0.0, 'unchanged')
            collapsed, col_changed, col_dev = _collapse_straight_runs(
                cleaned, np.arange(len(cleaned), dtype=np.int64), cleaned, tol_dbu, cfg.corner_angle_deg,
                dup_mask=dup_mask_cleaned,
            )
            if col_changed and len(collapsed) >= 3:
                original_area = _signed_area2(work)
                new_area = _signed_area2(collapsed)
                if new_area != 0.0 and (new_area > 0.0) == (original_area > 0.0) and col_dev <= tol_dbu + 1e-6:
                    return RingResult(collapsed + base, True, n0, len(collapsed), float(col_dev), 'straight')
            if cleanup_changed:
                return RingResult(cleaned + base, True, n0, len(cleaned), 0.0, 'cleanup')
            return RingResult(original.copy(), False, n0, n0, 0.0, 'unchanged')

        chains = split_chains(cleaned, keys)
        results = [optimize_chain(chain, tol_dbu, cfg) for chain in chains]
        any_chain_changed = any(r.changed for r in results)
        if any_chain_changed:
            ring, orig_pos = _assemble_ring_with_origins(chains, results, keys, len(cleaned))
            ring_dup = None
        else:
            ring = cleaned
            orig_pos = np.arange(len(cleaned), dtype=np.int64)
            ring_dup = dup_mask_cleaned
        ring, post_changed, post_dev = _collapse_straight_runs(
            ring, orig_pos, cleaned, tol_dbu, cfg.corner_angle_deg, dup_mask=ring_dup,
        )
        if not any_chain_changed and not post_changed:
            if cleanup_changed:
                return RingResult(cleaned + base, True, n0, len(cleaned), 0.0, 'cleanup')
            return RingResult(original.copy(), False, n0, n0, 0.0, 'unchanged')

        if len(ring) < 3:
            return RingResult(original.copy(), False, n0, n0, 0.0, 'rejected:degenerate')
        if np.array_equal(ring[0], ring[-1]):
            ring = ring[:-1]
        if len(ring) < 3:
            return RingResult(original.copy(), False, n0, n0, 0.0, 'rejected:degenerate')

        original_area = _signed_area2(work)
        new_area = _signed_area2(ring)
        if new_area == 0.0 or (new_area > 0.0) != (original_area > 0.0):
            return RingResult(original.copy(), False, n0, n0, 0.0, 'rejected:area')

        max_dev = max(max((r.max_dev for r in results), default=0.0), post_dev)
        if max_dev > tol_dbu + 1e-6:
            return RingResult(original.copy(), False, n0, n0, 0.0, 'rejected:deviation')

        methods_set = {r.method for r in results}
        if post_changed:
            methods_set.add('straight')
        methods = '+'.join(sorted(methods_set))
        return RingResult(ring + base, True, n0, len(ring), float(max_dev), methods)
    except Exception:
        return RingResult(original.copy(), False, n0, n0, 0.0, 'error')
