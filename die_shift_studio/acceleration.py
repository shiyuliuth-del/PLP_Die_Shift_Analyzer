"""Pure-CPU FP64 batch coordinate transforms and FFT convolution."""
import numpy as np
from scipy.signal import fftconvolve


def _blend_kernel(xp, xy, w, center, state, method, arc_angle):
    """Float64 coordinate blending kernel."""
    angle = state[2]
    co = xp.cos(angle)
    si = xp.sin(angle)
    r = xy - center
    dest = xp.stack((r[:, 0] * co - r[:, 1] * si, r[:, 0] * si + r[:, 1] * co), axis=1) + center + state[:2]
    delta = dest - xy
    if method == 'bezier':
        return xy + w[:, None] * delta
    gamma = arc_angle * xp.pi / 180 * (1 if angle >= 0 else -1)
    phase = gamma * w
    cot = 1 / xp.tan(gamma / 2)
    a = .5 * (1 - xp.cos(phase) + cot * xp.sin(phase))
    b = .5 * (cot * (1 - xp.cos(phase)) - xp.sin(phase))
    return xy + a[:, None] * delta + b[:, None] * xp.stack((-delta[:, 1], delta[:, 0]), axis=1)


def _rigid_kernel(xp, points, owners, centers, states):
    """Evaluate sin/cos once per DIE, including external fan-out vertices."""
    idx = xp.maximum(owners, 0)
    c = centers[idx]
    delta = points - c
    co = xp.cos(states[:, 2])[idx]
    si = xp.sin(states[:, 2])[idx]
    xy = xp.stack((co * delta[:, 0] - si * delta[:, 1], si * delta[:, 0] + co * delta[:, 1]), axis=1) + c + states[idx, :2]
    xy = xp.where((states[idx, 2] == 0)[:, None], points + states[idx, :2], xy)
    return xp.where((owners < 0)[:, None], points, xy)


def _pose_kernel(xp, vertices, center, states):
    v = vertices - center
    co = xp.cos(states[:, 2, None])
    si = xp.sin(states[:, 2, None])
    out = xp.stack((co * v[:, 0] - si * v[:, 1], si * v[:, 0] + co * v[:, 1]), axis=-1) + center + states[:, None, :2]
    return xp.where((states[:, 2] == 0)[:, None, None], vertices + states[:, None, :2], out)


def blend_points(xy, weights, center, state, method='bezier', arc_angle=30.):
    inputs = tuple(np.asarray(v, dtype=np.float64) for v in (xy, weights, center, state))
    return _blend_kernel(np, *inputs, method, arc_angle)


def rigid_points(points, owners, centers, states):
    if not len(points):
        return np.array(points, copy=True)
    # Most UI layers share one owner. Avoid per-vertex owner gathers and trig arrays.
    low, high = int(np.min(owners)), int(np.max(owners))
    if high < 0:
        return np.array(points, copy=True)
    if low == high and states[high, 2] == 0:
        return points + states[high, :2]
    if low == high:
        dx, dy, t = states[high]
        pivot = centers[high]
        r = points - pivot
        co, si = np.cos(t), np.sin(t)
        return np.column_stack((co * r[:, 0] - si * r[:, 1], si * r[:, 0] + co * r[:, 1])) + pivot + [dx, dy]
    if not np.any(states[:, 2]):
        shifts = np.vstack((states[:, :2], np.zeros(2)))
        return points + shifts[np.where(owners >= 0, owners, -1)]
    return _rigid_kernel(np, points, owners, centers, states)


def rigid_pose_batch(vertices, center, states):
    if not np.any(states[:, 2]):
        return vertices + states[:, None, :2]
    return _pose_kernel(np, vertices, center, states)


def convolve(a, b, mode='same'):
    return fftconvolve(a, b, mode=mode)
