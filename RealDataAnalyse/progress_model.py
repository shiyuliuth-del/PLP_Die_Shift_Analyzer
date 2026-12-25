"""Unified overall engineering-content progress model for GUI and headless runners.

Maps a full-panel job onto a 0..10000 (0.00%..100.00%) scale weighted by actual
engineering workload rather than equal-width stage slices or single-segment jumps:

  - 8-stage runners (DieShiftAnalyze / DieWarpStudio):
      Stage 1 (Verify config & inputs):            0 ..    50  ( 0.5%)
      Stage 2 (Queue & connect backend):          50 ..   100  ( 0.5%)
      Stage 3+4 (Batch compute + segment seal):  100 ..  9300  (92.0%, continuously driven
                                                                by 0.95*completed/total +
                                                                0.05*sealed/total across ALL
                                                                packages and segments)
      Stage 5 (Drawing optimize & via factor):  9300 ..  9650  ( 3.5%)
      Stage 6 (Merge final OAS & postprocess):  9650 ..  9880  ( 2.3%)
      Stage 7 (Atomic publish & reports):       9880 ..  9960  ( 0.8%)
      Stage 8 (Completed / published):         10000           (100.0%)

  - 6-stage runners (LayerCompensation / RigidRunner):
      Stage 1 (Verify config & inputs):            0 ..    50  ( 0.5%)
      Stage 2 (Queue & connect backend):          50 ..   100  ( 0.5%)
      Stage 3 (Batch compute panel):             100 ..  9400  (93.0%, completed/total)
      Stage 4 (Generate/polish layered OAS):    9400 ..  9850  ( 4.5%)
      Stage 5 (Atomic publish & reports):       9850 ..  9960  ( 1.1%)
      Stage 6 (Completed / published):         10000           (100.0%)
"""
from __future__ import annotations

import re

PROGRESS_SCALE = 10000

_STAGE_TAG_RE = re.compile(r'\[(\d+)\s*/\s*(\d+)\]')

_STAGE_BANDS_8 = {
    1: (0, 50),
    2: (50, 100),
    3: (100, 8840),
    4: (8840, 9300),
    5: (9300, 9650),
    6: (9650, 9880),
    7: (9880, 9960),
    8: (10000, 10000),
}

_STAGE_BANDS_6 = {
    1: (0, 50),
    2: (50, 100),
    3: (100, 9400),
    4: (9400, 9850),
    5: (9850, 9960),
    6: (10000, 10000),
}

_BATCH_LO = 100
_BATCH_HI_8 = 9300
_BATCH_HI_6 = 9400
_COMPUTE_WEIGHT = 0.95
_SEAL_WEIGHT = 0.05


def parse_stage_tag(text) -> tuple[int, int]:
    """Extract (stage_index, stage_total) from a tagged string like '[3/8] 批量计算封装'."""
    if not text:
        return 0, 0
    m = _STAGE_TAG_RE.search(str(text))
    if not m:
        return 0, 0
    return int(m.group(1)), int(m.group(2))


def _clamp01(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if v != v:  # NaN
        return 0.0
    return max(0.0, min(1.0, v))


def overall_progress_units(
    *,
    stage_index: int = 0,
    stage_total: int = 8,
    stage_fraction: float = 0.0,
    completed: int = 0,
    total: int = 0,
    sealed: int | None = None,
    published: bool = False,
) -> int:
    """Return overall engineering-content progress in [0, 10000]."""
    if published:
        return PROGRESS_SCALE

    idx = int(stage_index or 0)
    st_total = int(stage_total or 0)
    frac = _clamp01(stage_fraction)
    tot = max(0, int(total or 0))
    comp = max(0, min(tot, int(completed or 0))) if tot > 0 else 0
    sld = None if sealed is None else (max(0, min(tot, int(sealed or 0))) if tot > 0 else 0)

    # Pure package-only fallback (no stage info supplied, e.g. direct package_status(6, 12, False)).
    if idx <= 0:
        if tot > 0:
            return min(round(PROGRESS_SCALE * comp / tot), 9900)
        return 0

    if st_total == 6:
        if idx >= 6:
            return PROGRESS_SCALE
        batch_units = (_BATCH_LO + round((_BATCH_HI_6 - _BATCH_LO) * (comp / tot))) if (tot > 0 and comp > 0) else 0
        if idx == 3 and tot > 0:
            return _BATCH_LO + round((_BATCH_HI_6 - _BATCH_LO) * (comp / tot))
        span = _STAGE_BANDS_6.get(idx)
        if span is None:
            return batch_units
        lo, hi = span
        stage_units = round(lo + (hi - lo) * frac)
        return max(stage_units, batch_units) if idx in (1, 2) else stage_units

    # Default 8-stage layout (DieShiftAnalyze / DieWarpStudio)
    if idx >= 8:
        return PROGRESS_SCALE
    batch_units = 0
    if tot > 0 and (comp > 0 or (sld is not None and sld > 0)):
        comp_frac = comp / tot
        if sld is not None:
            seal_frac = sld / tot
        elif idx == 4:
            seal_frac = comp_frac * frac
        else:
            seal_frac = 0.0
        batch_frac = _COMPUTE_WEIGHT * comp_frac + _SEAL_WEIGHT * seal_frac
        batch_units = _BATCH_LO + round((_BATCH_HI_8 - _BATCH_LO) * _clamp01(batch_frac))
    if idx in (3, 4) and tot > 0:
        if comp == 0 and not sld:
            return _BATCH_LO
        return batch_units

    span = _STAGE_BANDS_8.get(idx)
    if span is None:
        if st_total > 0:
            return max(0, min(PROGRESS_SCALE, round(((idx - 1 + frac) / st_total) * PROGRESS_SCALE)))
        return batch_units
    lo, hi = span
    stage_units = round(lo + (hi - lo) * frac)
    return max(stage_units, batch_units) if idx in (1, 2) else stage_units


def overall_progress_percent(**kwargs) -> int:
    """Return integer percentage [0, 100] consistent with overall_progress_units."""
    units = overall_progress_units(**kwargs)
    return max(0, min(100, int(round(units / 100.0))))


def format_progress_percent(fraction: float) -> str:
    """Format a [0, 1] fraction cleanly: 0%, 100%, or 1 decimal place in between."""
    pct = _clamp01(fraction) * 100.0
    if pct <= 0.0:
        return '0%'
    if pct >= 99.95:
        return '100%'
    return f'{pct:.1f}%'
