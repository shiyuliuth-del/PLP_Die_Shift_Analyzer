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
    p = pts.astype(np.float64)
    return float(np.sum(p[:, 0] * np.roll(p[:, 1], -1) - np.roll(p[:, 0], -1) * p[:, 1]))


def clean_ring(pts: np.ndarray) -> np.ndarray:
    """Remove repeated consecutive points and strictly collinear vertices."""
    p = _as_int_points(pts)
    n = len(p)
    if n <= 2:
        return p.copy()
    keep = np.ones(n, dtype=bool)
    keep[1:] = np.any(p[1:] != p[:-1], axis=1)
    q = p[keep]
    if len(q) > 1 and np.array_equal(q[0], q[-1]):
        q = q[:-1]
    while len(q) > 3:
        prev = q - np.roll(q, 1, axis=0)
        nxt = np.roll(q, -1, axis=0) - q
        cross = prev[:, 0] * nxt[:, 1] - prev[:, 1] * nxt[:, 0]
        dot = prev[:, 0] * nxt[:, 0] + prev[:, 1] * nxt[:, 1]
        remove = (cross == 0) & (dot > 0)
        if not remove.any():
            break
        q = q[~remove]
        if len(q) <= 2:
            break
    return q


def turn_metrics(pts: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    p = np.asarray(pts, dtype=np.float64)
    prev = p - np.roll(p, 1, axis=0)
    nxt = np.roll(p, -1, axis=0) - p
    cross = prev[:, 0] * nxt[:, 1] - prev[:, 1] * nxt[:, 0]
    dot = prev[:, 0] * nxt[:, 0] + prev[:, 1] * nxt[:, 1]
    theta = np.arctan2(np.abs(cross), dot)
    phi = np.arctan2(cross, dot)
    lengths = np.linalg.norm(nxt, axis=1)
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
    keep = np.zeros(n, dtype=bool)
    keep[0] = True
    keep[-1] = True
    tolerance2 = float(tolerance) * float(tolerance)
    stack = [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        dist2 = _point_to_seg_dist2(p[i + 1 : j], p[i, 0], p[i, 1], p[j, 0], p[j, 1])
        k = int(np.argmax(dist2))
        if dist2[k] > tolerance2:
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
    min_adjacent = np.minimum(np.roll(lengths, 1), lengths)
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
    curved_near = curved | np.roll(curved, 1) | np.roll(curved, -1) | np.roll(curved, 2)
    six_tol = 6.0 * tol_dbu
    neighbour = np.minimum(np.roll(lengths, 1), np.roll(lengths, -1))
    next_theta = np.roll(theta, -1)
    long_edge_mask = (
        (lengths > six_tol)
        & (neighbour > tiny_edge)
        & (lengths > 3.5 * neighbour)
        & (curved_near | np.roll(curved_near, -1))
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
            red_lengths = np.linalg.norm(np.roll(reduced, -1, axis=0) - reduced, axis=1)
            red_min_adjacent = np.minimum(np.roll(red_lengths, 1), red_lengths)
        significant = np.flatnonzero((np.abs(red_phi) >= math.radians(1.0)) & (red_min_adjacent > tiny_edge))
        if len(significant) > 1:
            signs = np.sign(red_phi[significant])
            for k in np.flatnonzero(np.diff(signs) != 0):
                keys.add(int(reduced_map[significant[k + 1]]))
                keys.add(int(reduced_map[significant[k]]))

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


def _optimize_general(chain: np.ndarray, tol_dbu: float, enable_uniform: bool) -> Optional[ChainResult]:
    n = len(chain)
    if n <= 2:
        return None
    limit2 = (tol_dbu + 1e-9) ** 2
    if enable_uniform:
        keep = _rdp_indices(chain, 0.85 * tol_dbu)
        segments = len(keep) - 1
        if segments < 1:
            return None
        if segments >= 2 and segments + 1 < n:
            seen = set()
            for cand_seg in (segments, segments + 1, int(math.ceil(segments * 1.25)),
                             int(math.ceil(segments * 1.5)), 2 * segments, int(math.ceil(segments * 2.5))):
                if cand_seg in seen or not (1 <= cand_seg < n - 1):
                    continue
                seen.add(cand_seg)
                candidate = _uniform_resample(chain, cand_seg)
                if len(candidate) < 3:
                    continue
                dev2 = _chain_max_deviation2(chain, candidate, limit2=limit2)
                if dev2 <= limit2:
                    return ChainResult(candidate, True, math.sqrt(dev2), 'curve-uniform')
    keep = _rdp_indices(chain, tol_dbu)
    simplified = chain[keep]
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
    general = _optimize_general(p, tol_dbu, config.enable_curve_uniform)
    if general is not None:
        return general
    return ChainResult(p.copy(), False, 0.0, 'kept')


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
            if cleanup_changed:
                return RingResult(cleaned + base, True, n0, len(cleaned), 0.0, 'cleanup')
            return RingResult(original.copy(), False, n0, n0, 0.0, 'unchanged')

        chains = split_chains(cleaned, keys)
        results = [optimize_chain(chain, tol_dbu, cfg) for chain in chains]
        if not any(r.changed for r in results):
            if cleanup_changed:
                return RingResult(cleaned + base, True, n0, len(cleaned), 0.0, 'cleanup')
            return RingResult(original.copy(), False, n0, n0, 0.0, 'unchanged')

        ring = _assemble_ring(results)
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

        max_dev = max((r.max_dev for r in results), default=0.0)
        if max_dev > tol_dbu + 1e-6:
            return RingResult(original.copy(), False, n0, n0, 0.0, 'rejected:deviation')

        methods = '+'.join(sorted({r.method for r in results}))
        return RingResult(ring + base, True, n0, len(ring), float(max_dev), methods)
    except Exception:
        return RingResult(original.copy(), False, n0, n0, 0.0, 'error')
