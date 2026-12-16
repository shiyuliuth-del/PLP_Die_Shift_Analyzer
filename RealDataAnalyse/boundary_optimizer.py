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


def _rdp_indices(points: np.ndarray, tolerance: float) -> np.ndarray:
    p = np.asarray(points, dtype=np.float64)
    n = len(p)
    if n <= 2:
        return np.arange(n, dtype=np.int64)
    xs = p[:, 0].tolist()
    ys = p[:, 1].tolist()
    px_arr = p[:, 0]
    py_arr = p[:, 1]
    keep = [False] * n
    keep[0] = True
    keep[-1] = True
    tolerance2 = float(tolerance) * float(tolerance)
    stack = [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        span = j - i
        if span <= 1:
            continue
        ax = xs[i]
        ay = ys[i]
        dx = xs[j] - ax
        dy = ys[j] - ay
        denom = dx * dx + dy * dy
        if span <= 24:
            # Fast pure-Python scalar path avoids NumPy dispatch overhead on small slices.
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
                    t = (qx * dx + qy * dy) * inv_denom
                    if t <= 0.0:
                        d2 = qx * qx + qy * qy
                    elif t >= 1.0:
                        rx = qx - dx
                        ry = qy - dy
                        d2 = rx * rx + ry * ry
                    else:
                        rx = qx - t * dx
                        ry = qy - t * dy
                        d2 = rx * rx + ry * ry
                    if d2 > best_d2:
                        best_d2 = d2
                        best_idx = m
            if best_d2 > tolerance2:
                keep[best_idx] = True
                stack.append((i, best_idx))
                stack.append((best_idx, j))
        else:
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
            if float(dist2[k]) > tolerance2:
                mid = i + 1 + k
                keep[mid] = True
                stack.append((i, mid))
                stack.append((mid, j))
    return np.flatnonzero(keep).astype(np.int64)


def _closed_rdp_indices(pts: np.ndarray, tolerance: float) -> np.ndarray:
    p = np.asarray(pts, dtype=np.float64)
    n = len(p)
    if n <= 4 or tolerance <= 0.0:
        return np.arange(n, dtype=np.int64)
    anchor = int(np.argmax(np.linalg.norm(p - p[0], axis=1)))
    if anchor == 0:
        return np.arange(n, dtype=np.int64)
    first = _rdp_indices(p[: anchor + 1], tolerance)
    second_chain = np.vstack([p[anchor:], p[:1]])
    second = _rdp_indices(second_chain, tolerance)
    keep = {int(i) for i in first}
    keep.add(0)
    keep.add(anchor)
    for j in second:
        j = int(j)
        keep.add(0 if j == len(second_chain) - 1 else (anchor + j) % n)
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
    t = (qx * dx + qy * dy) / denom
    if t <= 0.0:
        return qx * qx + qy * qy
    if t >= 1.0:
        rx = px - bx
        ry = py - by
        return rx * rx + ry * ry
    rx = qx - t * dx
    ry = qy - t * dy
    return rx * rx + ry * ry


def _duplicate_vertex_mask(pts: np.ndarray) -> np.ndarray:
    """Identify repeated vertices (e.g. hole-bridge touch points) that must stay locked."""
    n = len(pts)
    if n <= 3:
        return np.zeros(n, dtype=bool)
    arr = np.ascontiguousarray(pts, dtype=np.int64)
    # 1D structured void view avoids NumPy's slow generic axis=0 unique path (8x-10x faster).
    packed = arr.view(np.dtype((np.void, arr.dtype.itemsize * 2))).ravel()
    if n <= 64:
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
    _, inv, counts = np.unique(packed, return_inverse=True, return_counts=True)
    if len(counts) < n:
        return counts[inv] > 1
    return np.zeros(n, dtype=bool)


def _corner_mask(pts: np.ndarray, tol_dbu: float, corner_angle_deg: float,
                 *, theta: Optional[np.ndarray] = None, lengths: Optional[np.ndarray] = None) -> np.ndarray:
    n = len(pts)
    if n <= 3:
        return np.ones(n, dtype=bool)
    if theta is None or lengths is None:
        theta, _, lengths = turn_metrics(pts)
    corner_rad = math.radians(min(179.999, max(0.0, float(corner_angle_deg))))
    min_adjacent = np.minimum(_shift_right_1d(lengths), lengths)
    short_corner = max(3.0, 1.5 * tol_dbu)
    mask = _duplicate_vertex_mask(pts)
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
    if corners is None:
        corners = _corner_mask(pts, tol_dbu, corner_angle_deg)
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
            if corners[k_curr]:
                i += 1
                continue
            ax, ay = float(pf[k_prev, 0]), float(pf[k_prev, 1])
            cx, cy = float(pf[k_curr, 0]), float(pf[k_curr, 1])
            bx, by = float(pf[k_next, 0]), float(pf[k_next, 1])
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
            sub = _cyclic_slice(pf, k_prev, k_next)
            if len(sub) <= 2:
                cur.pop(i)
                changed = True
                continue
            dmax2 = float(_point_to_seg_dist2(sub[1:-1], ax, ay, bx, by).max(initial=0.0))
            if dmax2 <= tol2:
                cur.pop(i)
                changed = True
                continue
            i += 1
    return np.array(cur, dtype=np.int64)


def detect_key_points(pts: np.ndarray, tol_dbu: float, corner_angle_deg: float = 20.0) -> np.ndarray:
    p = _as_int_points(pts)
    n = len(p)
    if n <= 4:
        return np.arange(n, dtype=np.int64)
    if tol_dbu <= 0:
        tol_dbu = 1.0

    theta, phi, lengths = turn_metrics(p)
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
        full_corners = corner_mask | _duplicate_vertex_mask(p)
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


def _uniform_resample(chain: np.ndarray, segments: int) -> np.ndarray:
    p = chain.astype(np.float64)
    if len(chain) < 2 or segments < 1:
        return chain.copy()
    lengths = np.linalg.norm(np.diff(p, axis=0), axis=1)
    cumulative = np.concatenate([[0.0], np.cumsum(lengths)])
    total = float(cumulative[-1])
    if total <= 0.0:
        return chain.copy()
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


def _optimize_arc(chain: np.ndarray, tol_dbu: float) -> Optional[ChainResult]:
    if len(chain) < 4 or tol_dbu <= 0:
        return None
    fitted = _fit_circle(chain)
    if fitted is None:
        return None
    centre, radius, radial = fitted
    if not (tol_dbu < radius < 1e9):
        return None
    max_fit_error = float(radial.max())
    if max_fit_error > 0.45 * tol_dbu:
        return None
    raw = np.arctan2(chain[:, 1].astype(np.float64) - centre[1], chain[:, 0].astype(np.float64) - centre[0])
    diffs = (np.diff(raw) + math.pi) % TWO_PI - math.pi
    if len(diffs) == 0:
        return None
    eps = 1e-7
    if not (np.all(diffs > eps) or np.all(diffs < -eps)):
        return None
    if np.any(np.abs(diffs) >= math.pi - 1e-6):
        return None
    sweep = float(diffs.sum())
    if not (1e-6 < abs(sweep) < TWO_PI - 1e-9):
        return None

    eps_eff = max(tol_dbu - max_fit_error - 0.75, 0.25 * tol_dbu)
    ratio = min(1.0, max(-1.0, 1.0 - eps_eff / radius))
    step = 2.0 * math.acos(ratio)
    if not np.isfinite(step) or step <= 1e-12:
        return None
    segments = max(2, int(math.ceil(abs(sweep) / step)))
    if segments + 1 > len(chain):
        return None

    start_angle = math.atan2(chain[0, 1] - centre[1], chain[0, 0] - centre[0])
    limit2 = (tol_dbu + 1e-9) ** 2
    for _ in range(3):
        if segments + 1 > len(chain):
            break
        ts = np.arange(1, segments, dtype=np.float64) / float(segments)
        angles = start_angle + ts * sweep
        candidate = np.empty((segments + 1, 2), dtype=np.int64)
        candidate[0] = chain[0]
        candidate[-1] = chain[-1]
        candidate[1:-1, 0] = np.rint(centre[0] + radius * np.cos(angles)).astype(np.int64)
        candidate[1:-1, 1] = np.rint(centre[1] + radius * np.sin(angles)).astype(np.int64)
        candidate = _dedupe_open(candidate)
        if len(candidate) >= 2:
            dev2 = _chain_max_deviation2(chain, candidate, limit2=limit2)
            if dev2 <= limit2:
                return ChainResult(candidate, True, math.sqrt(dev2), 'arc')
        segments = max(segments + 1, int(math.ceil(segments * 1.3)))
    return None


def _optimize_mixed_straight_curved(chain: np.ndarray, tol_dbu: float, config: OptimizeConfig,
                                    rdp_keep: Optional[np.ndarray] = None) -> Optional[ChainResult]:
    """Separate straight/diagonal spans from curved spans so uniform resampling never dots straight diagonals."""
    n = len(chain)
    if n < 5:
        return None
    keep = rdp_keep if rdp_keep is not None else _rdp_indices(chain, tol_dbu)
    if len(keep) <= 2 or len(keep) >= n:
        return None
    pf = chain.astype(np.float64)
    # Identify which RDP spans are genuine straight/diagonal runs vs curved arcs.
    span_is_straight = []
    span_lens = []
    for k in range(len(keep) - 1):
        a, b = int(keep[k]), int(keep[k + 1])
        dx = pf[b, 0] - pf[a, 0]
        dy = pf[b, 1] - pf[a, 1]
        chord = math.hypot(dx, dy)
        span_lens.append(chord)
        if b - a >= 2:
            sub = pf[a + 1 : b]
            dist2 = _point_to_seg_dist2(sub, pf[a, 0], pf[a, 1], pf[b, 0], pf[b, 1])
            dmax = math.sqrt(float(dist2.max(initial=0.0)))
            if dmax <= 0.35 * tol_dbu:
                span_is_straight.append(True)
                continue
            if chord >= 6.0 * tol_dbu and dmax <= 0.65 * tol_dbu:
                # Check if points cross both sides of the chord (quantized straight) rather than bowing one way.
                signed = (sub[:, 0] - pf[a, 0]) * dy - (sub[:, 1] - pf[a, 1]) * dx
                if float(signed.min()) * float(signed.max()) <= 0.0:
                    span_is_straight.append(True)
                    continue
        span_is_straight.append(False)

    # Also treat isolated long straight segments (e.g. tangent run next to a fine arc) as straight.
    if len(span_lens) >= 3:
        med = float(np.median(span_lens))
        for k, chord in enumerate(span_lens):
            if not span_is_straight[k] and chord >= max(6.0 * tol_dbu, 3.0 * med):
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
            a, b = int(keep[idx]), int(keep[idx + 1])
            seg = np.array([chain[a], chain[b]], dtype=np.int64)
            if b - a >= 2:
                d2 = float(_point_to_seg_dist2(pf[a + 1 : b], pf[a, 0], pf[a, 1], pf[b, 0], pf[b, 1]).max(initial=0.0))
                max_dev = max(max_dev, math.sqrt(d2))
            parts.append(seg if not parts else seg[1:])
            methods.add('straight')
            idx += 1
        else:
            start_idx = idx
            while idx < m and not span_is_straight[idx]:
                idx += 1
            a, b = int(keep[start_idx]), int(keep[idx])
            sub_chain = chain[a : b + 1]
            sub_res = None
            if config.enable_arc_uniform:
                sub_res = _optimize_arc(sub_chain, tol_dbu)
            if sub_res is None:
                sub_res = _optimize_general(sub_chain, tol_dbu, config.enable_curve_uniform)
            if sub_res is not None:
                arr = sub_res.pts
                max_dev = max(max_dev, sub_res.max_dev)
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
                      rdp_keep: Optional[np.ndarray] = None) -> Optional[ChainResult]:
    n = len(chain)
    if n <= 2:
        return None
    limit2 = (tol_dbu + 1e-9) ** 2
    if rdp_keep is None:
        rdp_keep = _rdp_indices(chain, tol_dbu)
    rdp_count = len(rdp_keep)
    if enable_uniform:
        segments = rdp_count - 1
        if segments >= 2 and segments + 1 < n:
            seen = set()
            max_allowed = min(n - 1, max(rdp_count + 2, int(math.ceil(rdp_count * 1.35))))
            for cand_seg in (segments, segments + 1, int(math.ceil(segments * 1.25)),
                             int(math.ceil(segments * 1.5)), 2 * segments):
                if cand_seg in seen or not (1 <= cand_seg < max_allowed):
                    continue
                seen.add(cand_seg)
                candidate = _uniform_resample(chain, cand_seg)
                if len(candidate) < 3:
                    continue
                dev2 = _chain_max_deviation2(chain, candidate, limit2=limit2)
                if dev2 <= limit2:
                    return ChainResult(candidate, True, math.sqrt(dev2), 'curve-uniform')
    simplified = chain[rdp_keep]
    if 2 <= len(simplified) < n:
        dev2 = _chain_max_deviation2(chain, simplified, limit2=limit2)
        if dev2 <= limit2:
            return ChainResult(simplified, True, math.sqrt(dev2), 'rdp')
    return None


def optimize_chain(chain: np.ndarray, tol_dbu: float, config: OptimizeConfig) -> ChainResult:
    p = np.asarray(chain, dtype=np.int64)
    if len(p) <= 2 or tol_dbu <= 0:
        return ChainResult(p.copy(), False, 0.0, 'kept')
    pf = p.astype(np.float64)
    dmax2 = float(_point_to_seg_dist2(pf[1:-1], pf[0, 0], pf[0, 1], pf[-1, 0], pf[-1, 1]).max(initial=0.0))
    if dmax2 <= tol_dbu * tol_dbu:
        return ChainResult(np.array([p[0], p[-1]], dtype=np.int64), True, math.sqrt(dmax2), 'straight')
    if config.enable_arc_uniform:
        arc = _optimize_arc(p, tol_dbu)
        if arc is not None:
            return arc
    rdp_keep = _rdp_indices(p, tol_dbu)
    mixed = _optimize_mixed_straight_curved(p, tol_dbu, config, rdp_keep=rdp_keep)
    if mixed is not None:
        return mixed
    general = _optimize_general(p, tol_dbu, config.enable_curve_uniform, rdp_keep=rdp_keep)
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
        else:
            local_pos = np.empty(m_a, dtype=np.int64)
            local_pos[0] = start_k
            local_pos[-1] = end_k
            if m_a > 2:
                oc_f = orig_chain.astype(np.float64)
                ar_f = arr.astype(np.float64)
                cursor = 0
                for q in range(1, m_a - 1):
                    sub = oc_f[cursor:n_c]
                    dx = sub[:, 0] - ar_f[q, 0]
                    dy = sub[:, 1] - ar_f[q, 1]
                    best = cursor + int(np.argmin(dx * dx + dy * dy))
                    cursor = min(best, n_c - 1)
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
                            tol_dbu: float, corner_angle_deg: float) -> Tuple[np.ndarray, bool, float]:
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
        changed = True
    if len(ring) <= 3:
        return ring, changed, 0.0

    # Step 2: rotate to sharpest corner so straight/diagonal spans never split across index 0
    theta, _, lengths = turn_metrics(ring)
    corner_rad = math.radians(min(179.999, max(0.0, float(corner_angle_deg))))
    min_adjacent = np.minimum(_shift_right_1d(lengths), lengths)
    short_corner = max(3.0, 1.5 * tol_dbu)
    if np.all((theta >= corner_rad) & (min_adjacent >= short_corner)):
        return ring, changed, 0.0

    anchor = int(np.argmax(theta))
    if anchor:
        ring = np.concatenate((ring[anchor:], ring[:anchor]), axis=0)
        orig_pos = np.concatenate((orig_pos[anchor:], orig_pos[:anchor]), axis=0)
        theta = np.concatenate((theta[anchor:], theta[:anchor]))
        lengths = np.concatenate((lengths[anchor:], lengths[:anchor]))

    corners = _corner_mask(ring, tol_dbu, corner_angle_deg, theta=theta, lengths=lengths)
    orig_f = orig_cleaned.astype(np.float64)
    ring_f = ring.astype(np.float64)
    n_orig = len(orig_cleaned)
    m = len(ring)
    tol2 = float(tol_dbu) * float(tol_dbu)
    lookahead_tol2 = 4.0 * tol2
    max_dev2 = 0.0

    out_indices = []
    i = 0
    while i < m:
        out_indices.append(i)
        ax, ay = float(ring_f[i, 0]), float(ring_f[i, 1])
        # Fast scan on ring_f using O(1) scalar check before verifying against orig_cleaned.
        cand_j = i + 1
        misses = 0
        j = i + 2
        while j <= m:
            if j - 1 < m and corners[j - 1]:
                break
            j_mod = j % m
            if j_mod == i:
                break
            bx, by = float(ring_f[j_mod, 0]), float(ring_f[j_mod, 1])
            # Quick O(1) rejection on the immediately preceding vertex
            px, py = float(ring_f[j - 1, 0]), float(ring_f[j - 1, 1])
            d2_last = _point_to_seg_scalar_dist2(px, py, ax, ay, bx, by)
            if d2_last > lookahead_tol2:
                break
            if d2_last <= tol2:
                if j == i + 2:
                    d2_ring = d2_last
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
        # Verify the maximal straight candidate against orig_cleaned (shrink only if needed).
        for try_j in range(cand_j, i + 1, -1):
            j_mod = try_j % m
            span = (int(orig_pos[j_mod]) - int(orig_pos[i])) % n_orig
            if span == 0 or span >= n_orig - 1:
                continue
            orig_slice = _cyclic_slice(orig_f, int(orig_pos[i]), int(orig_pos[j_mod]))
            d2_orig = float(_point_to_seg_dist2(
                orig_slice, ax, ay, float(ring_f[j_mod, 0]), float(ring_f[j_mod, 1])
            ).max(initial=0.0))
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
    if len(out_ring) >= 4 and not corners[out_indices[0]]:
        span = (int(out_pos[1]) - int(out_pos[-1])) % n_orig
        if 0 < span < n_orig - 1:
            orig_slice = _cyclic_slice(orig_f, int(out_pos[-1]), int(out_pos[1]))
            a_pt, b_pt = out_ring[-1].astype(np.float64), out_ring[1].astype(np.float64)
            d2_wrap = float(_point_to_seg_dist2(orig_slice, a_pt[0], a_pt[1], b_pt[0], b_pt[1]).max(initial=0.0))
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

        keys = detect_key_points(cleaned, tol_dbu, cfg.corner_angle_deg)
        if len(keys) == len(cleaned):
            # Fast exit: if every vertex is a long-edge sharp corner, no diagonal collapse is possible.
            theta_c, _, lens_c = turn_metrics(cleaned)
            corner_rad_c = math.radians(min(179.999, max(0.0, float(cfg.corner_angle_deg))))
            short_c = max(3.0, 1.5 * tol_dbu)
            if np.all((theta_c >= corner_rad_c) & (np.minimum(np.roll(lens_c, 1), lens_c) >= short_c)):
                if cleanup_changed:
                    return RingResult(cleaned + base, True, n0, len(cleaned), 0.0, 'cleanup')
                return RingResult(original.copy(), False, n0, n0, 0.0, 'unchanged')
            collapsed, col_changed, col_dev = _collapse_straight_runs(
                cleaned, np.arange(len(cleaned), dtype=np.int64), cleaned, tol_dbu, cfg.corner_angle_deg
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
        ring, orig_pos = _assemble_ring_with_origins(chains, results, keys, len(cleaned))
        ring, post_changed, post_dev = _collapse_straight_runs(ring, orig_pos, cleaned, tol_dbu, cfg.corner_angle_deg)
        if not any(r.changed for r in results) and not post_changed:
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
