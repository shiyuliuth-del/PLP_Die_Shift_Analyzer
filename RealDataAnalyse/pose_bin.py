"""Pose quantization binning (shared Cell reuse) utilities for RealDataAnalyse.

Quantizes each DIE's relative shift/rotation ``(dx_um, dy_um, angle_deg)`` to user-specified
grid steps ``[step_x_um, step_y_um, step_angle_deg]`` so multiple packages sharing the same
quantized multi-DIE pose compute only once in the backend and reuse ONE shared Cell
(``G_BIN_<hash>``) via ``SREF`` in the final panel OAS — even when ``create_cells=False``.

Maximum per-DIE pose quantization deviation is strictly bounded by ``±step / 2``.
Disabled by default; active only when explicitly enabled with all three steps > 0.
"""
from __future__ import annotations

import hashlib
import json
import math

POSE_BIN_CELL_PREFIX = 'G_BIN_'
_POSE_BIN_MAX = (1e9, 1e9, 360.0)


def normalize_pose_bin_limits(values) -> list[float]:
    """Validate and normalize ``[dx_um, dy_um, dtheta_deg]`` quantization step thresholds.

    Returns a 3-element ``list[float]`` (matching ``nominal_limits`` JSON round-trip format).
    Passing ``None`` returns ``[0.0, 0.0, 0.0]``.
    """
    if values is None:
        return [0.0, 0.0, 0.0]
    if not isinstance(values, (list, tuple)) or len(values) != 3:
        raise ValueError('姿态量化分桶步长须为 [X(μm), Y(μm), 角度(°)] 三个非负数值')
    out: list[float] = []
    for raw, hi in zip(values, _POSE_BIN_MAX):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError('姿态量化分桶步长须为非负有限数值')
        val = float(raw)
        if not math.isfinite(val) or not (0.0 <= val <= hi):
            raise ValueError('姿态量化分桶步长超出有效范围（须 ≥ 0 且角度 ≤ 360°）')
        out.append(0.0 if val == 0.0 else val)
    return out


def is_pose_bin_active(limits) -> bool:
    """Return True iff ``limits`` is a valid 3-tuple/list with all three steps strictly positive."""
    if not limits:
        return False
    norm = normalize_pose_bin_limits(limits)
    return all(v > 0.0 for v in norm)


def quantize_step_value(value: float, step: float) -> float:
    """Round ``value`` to the nearest integer multiple of ``step``, normalizing ``-0.0``."""
    v = float(value)
    s = float(step)
    if not (math.isfinite(v) and math.isfinite(s) and s > 0.0):
        raise ValueError(f'无效的姿态量化数值或步长：value={value!r}, step={step!r}')
    q = round(round(v / s) * s, 6)
    return 0.0 if q == 0.0 else q


def _fmt_num(val: float) -> str:
    v = 0.0 if val == 0.0 else round(float(val), 6)
    s = f'{v:.6f}'.rstrip('0').rstrip('.')
    return '0' if s in ('', '-0') else s


def quantize_package_poses(dies, limits, *, skip_drc: bool = False) -> dict:
    """Quantize every DIE's ``(dx_um, dy_um, angle_deg)`` in a package to ``limits``.

    Returns a dict with:
        - ``bin_key``: deterministic human-readable bucket key string
        - ``bin_hash``: 12-char uppercase SHA-1 digest of the canonical quantized pose payload
        - ``bin_cell``: shared OAS Cell name ``G_BIN_<bin_hash>`` (never flattened under ``G_`` prefix)
        - ``quantized_dies``: deep-copied list of die pose dicts with quantized ``dx_um``/``dy_um``/``angle_deg``
        - ``skip_drc``: boolean DRC-skip flag included in the bucket key so DRC regimes never mix
    """
    norm = normalize_pose_bin_limits(limits)
    if not all(v > 0.0 for v in norm):
        raise ValueError('姿态量化分桶步长三项均须大于 0')
    if not isinstance(dies, (list, tuple)) or not dies:
        raise ValueError('封装缺少有效的 DIE 姿态列表，无法执行姿态量化分桶')

    sx, sy, sa = norm
    quantized_dies = []
    canonical_entries = []
    key_parts = []

    for idx, die in enumerate(dies, 1):
        if not isinstance(die, dict):
            raise ValueError('封装 DIE 姿态项格式无效')
        die_id = die.get('die', idx)
        q_dx = quantize_step_value(die.get('dx_um', 0.0), sx)
        q_dy = quantize_step_value(die.get('dy_um', 0.0), sy)
        q_ang = quantize_step_value(die.get('angle_deg', 0.0), sa)
        q_die = dict(die)
        q_die['dx_um'] = q_dx
        q_die['dy_um'] = q_dy
        q_die['angle_deg'] = q_ang

        rc = die.get('rotation_center_um')
        rc_canon = None
        rc_tag = ''
        if isinstance(rc, (list, tuple)) and len(rc) == 2:
            rx = round(float(rc[0]), 6)
            ry = round(float(rc[1]), 6)
            rx = 0.0 if rx == 0.0 else rx
            ry = 0.0 if ry == 0.0 else ry
            rc_canon = [rx, ry]
            q_die['rotation_center_um'] = [rx, ry]
            rc_tag = f'@({_fmt_num(rx)},{_fmt_num(ry)})'

        quantized_dies.append(q_die)
        canonical_entries.append([die_id, q_dx, q_dy, q_ang, rc_canon])
        key_parts.append(f'D{die_id}:({_fmt_num(q_dx)},{_fmt_num(q_dy)},{_fmt_num(q_ang)}){rc_tag}')

    canonical_obj = {
        'steps': [round(sx, 6), round(sy, 6), round(sa, 6)],
        'skip_drc': bool(skip_drc),
        'dies': canonical_entries,
    }
    canonical_json = json.dumps(canonical_obj, separators=(',', ':'), sort_keys=True)
    bin_hash = hashlib.sha1(canonical_json.encode('utf-8')).hexdigest()[:12].upper()
    bin_key = '|'.join(key_parts) + ('|no_drc' if skip_drc else '')
    return {
        'bin_key': bin_key,
        'bin_hash': bin_hash,
        'bin_cell': f'{POSE_BIN_CELL_PREFIX}{bin_hash}',
        'quantized_dies': quantized_dies,
        'skip_drc': bool(skip_drc),
    }
