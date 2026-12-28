"""Zero-Qt high-resolution final panel Map PNG exporter for RealDataAnalyse.

Renders the exact final state of the Real-Time Panel Map directly from the completed
SQLite task ledger (plus optional theoretical coordinates Excel) using NumPy + Pillow,
so it is 100% safe to invoke from background worker threads, GUI mode, Linux servers
without DISPLAY, and zero-Qt headless CLI runs.

Resolution automatically adapts to panel density (minimum 2400x2000 plot area, scaling up
to 4096x4096 while preserving exact 1:1 X/Y world aspect ratio) so even 52,000+ package
boards render crisply with legible individual packages, color-faithful severity Z-order,
XY coordinate axes, legend swatches, and final PASS/ERROR/FAIL summary header.
"""
from __future__ import annotations

from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import uuid

import numpy as np

from .storage import atomic_replace
from .theory_coords import (
    align_unmeasured_theory_positions,
    load_theory_coords_excel,
    match_theory_to_measured,
)
from .ws_policy import format_ws_pair

# Status codes identical to RealDataAnalyse/live_map.py.
STATUS_UNMEASURED = 0
STATUS_PENDING = 1
STATUS_RUNNING = 2
STATUS_PASS = 3
STATUS_ERROR = 4
STATUS_FAIL = 5

_DONE_STATES = frozenset({
    'computed', 'computed_with_issues',
    'sealing', 'sealing_with_issues',
    'saved', 'saved_with_issues',
    'committed', 'committed_with_issues',
    'error',
})
_ISSUE_STATES = frozenset({
    'computed_with_issues', 'sealing_with_issues',
    'saved_with_issues', 'committed_with_issues',
})

_SQL_NON_PENDING_STATUS = """
SELECT seq,
  CASE
    WHEN state = 'running' THEN 2
    WHEN state = 'error' THEN 5
    WHEN state IN (
      'computed','computed_with_issues','sealing','sealing_with_issues',
      'saved','saved_with_issues','committed','committed_with_issues'
    ) THEN
      CASE
        WHEN json_valid(result)
             AND coalesce(json_extract(result,'$.ws_spec1_filled'),0)=0
             AND (coalesce(json_extract(result,'$.failed_packages'),0)>0
                  OR coalesce(json_extract(result,'$.connection_failure_count'),0)>0
                  OR json_extract(result,'$.feasible')=0) THEN 5
        WHEN state IN ('computed_with_issues','sealing_with_issues','saved_with_issues','committed_with_issues')
             OR (json_valid(result) AND (
                 coalesce(json_extract(result,'$.drc_count'),0)>0
                 OR coalesce(json_extract(result,'$.ws_gate_violation'),0)>0
                 OR coalesce(json_extract(result,'$.ws_spec1_filled'),0)>0)) THEN 4
        ELSE 3
      END
    ELSE 1
  END
FROM packages
WHERE state != 'pending'
"""

_FONT_CACHE: dict[tuple[bool, int], object] = {}
_FONT_PATH_CACHE: dict[bool, str | None] = {}


def final_map_image_path(output_path) -> Path:
    """Return canonical high-resolution final Map PNG path alongside the output OAS."""
    out = Path(output_path)
    return out.parent / f'{out.stem}_Map.png'


def _classify_package_status(state, result_text) -> int:
    raw_state = str(state or 'pending')
    if raw_state == 'running':
        return STATUS_RUNNING
    if raw_state not in _DONE_STATES:
        return STATUS_PENDING
    if raw_state == 'error':
        return STATUS_FAIL
    receipt = None
    if isinstance(result_text, str) and result_text.startswith('{'):
        try:
            parsed = json.loads(result_text)
            if isinstance(parsed, dict):
                receipt = parsed
        except (ValueError, TypeError):
            receipt = None
    if receipt is not None:
        spec1 = bool(receipt.get('ws_spec1_filled'))
        if (not spec1) and (
            (receipt.get('failed_packages') or 0) > 0
            or (receipt.get('connection_failure_count') or 0) > 0
            or receipt.get('feasible') is False
        ):
            return STATUS_FAIL
        if (
            raw_state in _ISSUE_STATES
            or (receipt.get('drc_count') or 0) > 0
            or receipt.get('ws_gate_violation')
            or spec1
        ):
            return STATUS_ERROR
        return STATUS_PASS
    return STATUS_ERROR if raw_state in _ISSUE_STATES else STATUS_PASS


def _infer_box_size(positions, meta) -> tuple[float, float]:
    bounds = (
        (meta.get('nominal_geometry') or {}).get('board_bounds_um')
        or (meta.get('server_info') or {}).get('board_bounds_um')
    )
    if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
        bw = float(bounds[2]) - float(bounds[0])
        bh = float(bounds[3]) - float(bounds[1])
        if bw > 0 and bh > 0:
            return bw, bh
    if len(positions) >= 2:
        xs = sorted({round(p[0], 3) for p in positions})
        ys = sorted({round(p[1], 3) for p in positions})
        dx = min((xs[i] - xs[i - 1] for i in range(1, len(xs)) if xs[i] - xs[i - 1] > 1.0), default=0.0)
        dy = min((ys[i] - ys[i - 1] for i in range(1, len(ys)) if ys[i] - ys[i - 1] > 1.0), default=0.0)
        w = dx * 0.85 if dx > 0 else (dy * 0.85 if dy > 0 else 1000.0)
        h = dy * 0.85 if dy > 0 else (dx * 0.85 if dx > 0 else 1000.0)
        return max(10.0, w), max(10.0, h)
    return 1000.0, 1000.0


def _nice_step(span: float, target_ticks: int = 8) -> float:
    if not math.isfinite(span) or span <= 0:
        return 1.0
    raw = span / max(1, int(target_ticks))
    exp = math.floor(math.log10(raw))
    base = 10.0 ** exp
    frac = raw / base
    if frac <= 1.0:
        nice = 1.0
    elif frac <= 2.0:
        nice = 2.0
    elif frac <= 5.0:
        nice = 5.0
    else:
        nice = 10.0
    return nice * base


def _format_tick(value: float, step: float) -> str:
    if abs(value) < step * 1e-6:
        value = 0.0
    if step >= 1.0:
        text = f'{value:.0f}'
    elif step >= 0.1:
        text = f'{value:.1f}'
    elif step >= 0.01:
        text = f'{value:.2f}'
    else:
        text = f'{value:.3f}'
    return '0' if text == '-0' else text


def _discover_cjk_font_path(bold: bool = False) -> str | None:
    if bold in _FONT_PATH_CACHE:
        return _FONT_PATH_CACHE[bold]
    cjk_candidates: list[str] = []
    latin_fallbacks: list[str] = []
    if sys.platform == 'win32':
        win_dir = os.environ.get('WINDIR', r'C:\Windows')
        fdir = Path(win_dir) / 'Fonts'
        cjk_names = (
            ('msyhbd.ttc', 'msyh.ttc', 'msyh.ttf', 'simhei.ttf', 'Dengb.ttf', 'Deng.ttf', 'simsun.ttc')
            if bold else
            ('msyh.ttc', 'msyh.ttf', 'simhei.ttf', 'Deng.ttf', 'simsun.ttc')
        )
        latin_names = ('segoeuib.ttf', 'arialbd.ttf') if bold else ('segoeui.ttf', 'arial.ttf')
        cjk_candidates.extend(str(fdir / n) for n in cjk_names)
        latin_fallbacks.extend(str(fdir / n) for n in latin_names)
    else:
        cjk_candidates.extend(
            [
                '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',
                '/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc',
                '/usr/share/fonts/微软雅黑.ttf',
                '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
                '/usr/share/fonts/truetype/wqy/wqy-microhei.ttc',
                '/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf',
            ]
            if bold else
            [
                '/usr/share/fonts/微软雅黑.ttf',
                '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
                '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',
                '/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc',
                '/usr/share/fonts/truetype/wqy/wqy-microhei.ttc',
                '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
                '/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf',
            ]
        )
        latin_fallbacks.extend(
            [
                '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
                '/usr/share/fonts/truetype/freefont/FreeSansBold.ttf',
            ]
            if bold else
            [
                '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
                '/usr/share/fonts/truetype/freefont/FreeSans.ttf',
            ]
        )

    found = None
    for cand in cjk_candidates:
        try:
            if Path(cand).is_file():
                found = cand
                break
        except OSError:
            continue
    if found is None and sys.platform.startswith('linux'):
        try:
            query = 'sans-serif:lang=zh:weight=bold' if bold else 'sans-serif:lang=zh'
            res = subprocess.run(
                ['fc-match', '-f', '%{file}', query],
                capture_output=True, text=True, timeout=2.0, check=False,
            )
            p = (res.stdout or '').strip()
            if p and Path(p).is_file():
                found = p
        except Exception:
            pass
    if found is None:
        for cand in latin_fallbacks:
            try:
                if Path(cand).is_file():
                    found = cand
                    break
            except OSError:
                continue
    _FONT_PATH_CACHE[bold] = found
    return found


def _load_font(size: int, *, bold: bool = False):
    from PIL import ImageFont
    key = (bold, int(size))
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    fpath = _discover_cjk_font_path(bold=bold)
    font = None
    if fpath:
        try:
            font = ImageFont.truetype(fpath, int(size))
        except Exception:
            font = None
    if font is None:
        try:
            font = ImageFont.load_default(size=int(size))
        except TypeError:
            font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


def _fill_rect_spans_rgb(buf: np.ndarray, x0s: np.ndarray, y0s: np.ndarray,
                         x1s: np.ndarray, y1s: np.ndarray, rgb: tuple[int, int, int]) -> None:
    count = x0s.size
    if count == 0:
        return
    col = np.array(rgb, dtype=np.uint8)
    bw = x1s - x0s
    bh = y1s - y0s
    if count <= 512:
        for x0, y0, x1, y1 in zip(x0s.tolist(), y0s.tolist(), x1s.tolist(), y1s.tolist()):
            buf[y0:y1, x0:x1] = col
        return
    small = (bw <= 20) & (bh <= 20)
    if not np.all(small):
        large = ~small
        for x0, y0, x1, y1 in zip(x0s[large].tolist(), y0s[large].tolist(), x1s[large].tolist(), y1s[large].tolist()):
            buf[y0:y1, x0:x1] = col
        x0s, y0s, bw, bh = x0s[small], y0s[small], bw[small], bh[small]
        if x0s.size == 0:
            return
    max_w = int(bw.max())
    max_h = int(bh.max())
    for dy in range(max_h):
        my = bh > dy
        if not np.any(my):
            break
        ry = y0s[my] + dy
        rx0 = x0s[my]
        rbw = bw[my]
        for dx in range(max_w):
            mx = rbw > dx
            if not np.any(mx):
                break
            buf[ry[mx], rx0[mx] + dx] = col


def _stroke_rect_spans_rgb(buf: np.ndarray, x0s: np.ndarray, y0s: np.ndarray,
                           x1s: np.ndarray, y1s: np.ndarray, rgb: tuple[int, int, int],
                           thickness: int = 1) -> None:
    count = x0s.size
    if count == 0:
        return
    col = np.array(rgb, dtype=np.uint8)
    t = max(1, int(thickness))
    bw = x1s - x0s
    bh = y1s - y0s
    if count <= 512:
        for x0, y0, x1, y1 in zip(x0s.tolist(), y0s.tolist(), x1s.tolist(), y1s.tolist()):
            tt = min(t, max(1, (x1 - x0) // 2), max(1, (y1 - y0) // 2))
            buf[y0:y0 + tt, x0:x1] = col
            buf[y1 - tt:y1, x0:x1] = col
            buf[y0:y1, x0:x0 + tt] = col
            buf[y0:y1, x1 - tt:x1] = col
        return
    small = (bw <= 24) & (bh <= 24)
    if not np.all(small):
        large = ~small
        for x0, y0, x1, y1 in zip(x0s[large].tolist(), y0s[large].tolist(), x1s[large].tolist(), y1s[large].tolist()):
            tt = min(t, max(1, (x1 - x0) // 2), max(1, (y1 - y0) // 2))
            buf[y0:y0 + tt, x0:x1] = col
            buf[y1 - tt:y1, x0:x1] = col
            buf[y0:y1, x0:x0 + tt] = col
            buf[y0:y1, x1 - tt:x1] = col
        x0s, y0s, x1s, y1s, bw, bh = x0s[small], y0s[small], x1s[small], y1s[small], bw[small], bh[small]
        if x0s.size == 0:
            return
    max_w = int(bw.max())
    max_h = int(bh.max())
    y_bot = y1s - 1
    x_right = x1s - 1
    for dx in range(max_w):
        mx = bw > dx
        if not np.any(mx):
            break
        xs = x0s[mx] + dx
        buf[y0s[mx], xs] = col
        buf[y_bot[mx], xs] = col
    for dy in range(1, max_h - 1):
        my = bh > dy + 1
        if not np.any(my):
            break
        ys = y0s[my] + dy
        buf[ys, x0s[my]] = col
        buf[ys, x_right[my]] = col


def _hatch_rect_spans_rgb(buf: np.ndarray, x0s: np.ndarray, y0s: np.ndarray,
                          x1s: np.ndarray, y1s: np.ndarray,
                          bg_rgb: tuple[int, int, int], hatch_rgb: tuple[int, int, int],
                          *, cross: bool = False, period: int = 5) -> None:
    if x0s.size == 0:
        return
    _fill_rect_spans_rgb(buf, x0s, y0s, x1s, y1s, bg_rgb)
    hcol = np.array(hatch_rgb, dtype=np.uint8)
    for x0, y0, x1, y1 in zip(x0s.tolist(), y0s.tolist(), x1s.tolist(), y1s.tolist()):
        if x1 - x0 <= 2 or y1 - y0 <= 2:
            continue
        yy, xx = np.ogrid[y0 + 1:y1 - 1, x0 + 1:x1 - 1]
        mask = ((xx + yy) % period == 0)
        if cross:
            mask = mask | ((xx - yy) % period == 0)
        sub = buf[y0 + 1:y1 - 1, x0 + 1:x1 - 1]
        sub[mask] = hcol


def _load_panel_snapshot_data(source, theory_coords_path='') -> dict:
    """Read panel slot boxes, final statuses, and metadata from a Ledger or SQLite path."""
    own_conn = False
    if hasattr(source, 'db'):
        conn = source.db
    else:
        db_file = Path(source).resolve()
        if not db_file.is_file():
            raise FileNotFoundError(f'任务数据库不存在：{db_file}')
        conn = sqlite3.connect(db_file.as_uri() + '?mode=ro', uri=True, timeout=5.0)
        conn.execute('pragma query_only=ON')
        own_conn = True

    try:
        db_meta = {
            k: json.loads(v)
            for k, v in conn.execute(
                "select key, value from meta where key in "
                "('run_id','count','theory_coords','nominal_geometry','server_info',"
                "'state','supplement','min_ws','spec1_packages','effective_error_packages','effective_failed_packages')"
            )
        }
        has_db_theory = bool(
            conn.execute("select 1 from sqlite_master where type='table' and name='theory_packages'").fetchone()
            and conn.execute('select 1 from theory_packages limit 1').fetchone()
        )

        measured_rows: list[tuple[int, str, float, float]] = []
        try:
            cur = conn.execute(
                "select seq, package, json_extract(payload,'$.position_um[0]'), "
                "json_extract(payload,'$.position_um[1]') from packages order by seq"
            )
            for seq, pkg, px, py in cur:
                if px is not None and py is not None:
                    measured_rows.append((int(seq), str(pkg), float(px), float(py)))
        except sqlite3.OperationalError:
            for seq, pkg, raw_payload in conn.execute('select seq, package, payload from packages order by seq'):
                try:
                    pos = json.loads(raw_payload).get('position_um') if raw_payload else None
                    if isinstance(pos, (list, tuple)) and len(pos) == 2:
                        measured_rows.append((int(seq), str(pkg), float(pos[0]), float(pos[1])))
                except (TypeError, ValueError):
                    continue

        tc_file = None
        tc_text = str(theory_coords_path or '').strip()
        if tc_text:
            cand = Path(tc_text)
            if cand.is_file():
                tc_file = cand.resolve()

        db_theory_meta = db_meta.get('theory_coords') if isinstance(db_meta.get('theory_coords'), dict) else None
        use_db_theory = has_db_theory and (
            tc_file is None
            or (db_theory_meta and db_theory_meta.get('path') and Path(db_theory_meta['path']).resolve() == tc_file)
        )

        x0s: list[float] = []
        y0s: list[float] = []
        x1s: list[float] = []
        y1s: list[float] = []
        has_meas: list[bool] = []
        seqs: list[int] = []
        has_theory = False
        theory_count = 0
        source_label = '仅实测封装'

        if use_db_theory:
            fallback_w, fallback_h = _infer_box_size([(m[2], m[3]) for m in measured_rows], db_meta)
            meas_by_seq = {m[0]: m for m in measured_rows}
            matched_seqs: set[int] = set()
            tp_cols = {str(r[1]).lower() for r in conn.execute('pragma table_info(theory_packages)').fetchall()}
            xy_expr = (
                'coalesce(place_x_um, package_x_um), coalesce(place_y_um, package_y_um)'
                if ('place_x_um' in tp_cols and 'place_y_um' in tp_cols)
                else 'package_x_um, package_y_um'
            )
            for px, py, w, h, mseq in conn.execute(
                f'select {xy_expr}, width_um, height_um, matched_seq from theory_packages order by idx'
            ):
                bw = float(w) if (w and w > 0) else fallback_w
                bh = float(h) if (h and h > 0) else fallback_h
                x0s.append(float(px))
                y0s.append(float(py))
                x1s.append(float(px) + bw)
                y1s.append(float(py) + bh)
                if mseq is not None and int(mseq) in meas_by_seq:
                    seq_i = int(mseq)
                    matched_seqs.add(seq_i)
                    has_meas.append(True)
                    seqs.append(seq_i)
                else:
                    has_meas.append(False)
                    seqs.append(0)
            has_theory = True
            theory_count = len(x0s)
            for seq_i, _pkg_name, px, py in measured_rows:
                if seq_i in matched_seqs:
                    continue
                x0s.append(px)
                y0s.append(py)
                x1s.append(px + fallback_w)
                y1s.append(py + fallback_h)
                has_meas.append(True)
                seqs.append(seq_i)
            source_label = (
                f'理论坐标：{Path(db_theory_meta.get("path", "")).name}'
                if (db_theory_meta and db_theory_meta.get('path'))
                else '理论坐标（任务库）'
            )
        elif tc_file is not None:
            try:
                loaded = load_theory_coords_excel(tc_file, verify_sha256=False)
            except Exception:
                loaded = None
            if loaded is not None:
                records = loaded['records']
                fallback_w, fallback_h = _infer_box_size([(m[2], m[3]) for m in measured_rows], db_meta)
                med = loaded.get('median_size_um') or [0.0, 0.0]
                if med[0] > 0 and med[1] > 0:
                    fallback_w, fallback_h = float(med[0]), float(med[1])
                matched = match_theory_to_measured(records, measured_rows, board_size_um=(fallback_w, fallback_h))
                t2s = matched['matched_theory_to_seq']
                placements, _ = align_unmeasured_theory_positions(
                    conn, records, t2s, measured_rows,
                    board_size_um=(fallback_w, fallback_h), tolerance_um=matched['tolerance_um'],
                )
                meas_by_seq = {m[0]: m for m in measured_rows}
                matched_seqs = set()
                for rec in records:
                    r_idx = int(rec['idx'])
                    px, py, _ = placements.get(r_idx, (float(rec['package_x_um']), float(rec['package_y_um']), 'raw'))
                    bw = float(rec['width_um']) if rec.get('width_um', 0) > 0 else fallback_w
                    bh = float(rec['height_um']) if rec.get('height_um', 0) > 0 else fallback_h
                    x0s.append(px)
                    y0s.append(py)
                    x1s.append(px + bw)
                    y1s.append(py + bh)
                    mseq = t2s.get(r_idx)
                    if mseq is not None and mseq in meas_by_seq:
                        matched_seqs.add(mseq)
                        has_meas.append(True)
                        seqs.append(mseq)
                    else:
                        has_meas.append(False)
                        seqs.append(0)
                has_theory = True
                theory_count = len(records)
                for seq_i, _pkg_name, px, py in measured_rows:
                    if seq_i in matched_seqs:
                        continue
                    x0s.append(px)
                    y0s.append(py)
                    x1s.append(px + fallback_w)
                    y1s.append(py + fallback_h)
                    has_meas.append(True)
                    seqs.append(seq_i)
                source_label = f'理论坐标：{tc_file.name}'

        if not x0s:
            bw, bh = _infer_box_size([(m[2], m[3]) for m in measured_rows], db_meta)
            for seq_i, _pkg_name, px, py in measured_rows:
                x0s.append(px)
                y0s.append(py)
                x1s.append(px + bw)
                y1s.append(py + bh)
                has_meas.append(True)
                seqs.append(seq_i)

        x0 = np.asarray(x0s, dtype=np.float64)
        y0 = np.asarray(y0s, dtype=np.float64)
        x1 = np.asarray(x1s, dtype=np.float64)
        y1 = np.asarray(y1s, dtype=np.float64)
        meas_arr = np.asarray(has_meas, dtype=np.bool_)
        status = np.where(meas_arr, STATUS_PENDING, STATUS_UNMEASURED).astype(np.uint8)
        seq_to_slot = {int(s): i for i, s in enumerate(seqs) if s > 0}

        if seq_to_slot:
            try:
                rows = conn.execute(_SQL_NON_PENDING_STATUS).fetchall()
                for seq_i, code in rows:
                    slot = seq_to_slot.get(int(seq_i))
                    if slot is not None:
                        status[slot] = int(code)
            except sqlite3.OperationalError:
                for seq_i, st_str, res_str in conn.execute("select seq, state, result from packages where state != 'pending'"):
                    slot = seq_to_slot.get(int(seq_i))
                    if slot is not None:
                        status[slot] = _classify_package_status(st_str, res_str)

        bc = np.bincount(status, minlength=6)
        counts = {k: int(bc[k]) for k in range(6)}
        return dict(
            count=int(x0.size),
            x0=x0, y0=y0, x1=x1, y1=y1,
            status=status,
            has_theory=has_theory,
            theory_count=theory_count,
            measured_count=int(np.count_nonzero(meas_arr)),
            unmeasured_count=int(x0.size) - int(np.count_nonzero(meas_arr)),
            counts=counts,
            source_label=source_label,
            db_meta=db_meta,
        )
    finally:
        if own_conn:
            conn.close()


def render_final_map_image(
    data: dict,
    *,
    title: str = '',
    min_width_um: float | None = None,
    min_spacing_um: float | None = None,
    spec1_packages: int = 0,
    max_plot_side: int = 3840,
    min_plot_side: int = 2400,
):
    """Render a crisp high-resolution PIL RGB Image of the panel's final Map state."""
    from PIL import Image, ImageDraw

    n = int(data.get('count') or 0)
    x0 = data['x0']
    y0 = data['y0']
    x1 = data['x1']
    y1 = data['y1']
    status = data['status']
    counts = data['counts']

    if n > 0:
        bx0 = float(np.min(x0))
        by0 = float(np.min(y0))
        bx1 = float(np.max(x1))
        by1 = float(np.max(y1))
        med_w = max(1.0, float(np.median(x1 - x0)))
        med_h = max(1.0, float(np.median(y1 - y0)))
    else:
        bx0, by0, bx1, by1 = 0.0, 0.0, 1000.0, 1000.0
        med_w, med_h = 100.0, 100.0

    span_x = max(1.0, bx1 - bx0)
    span_y = max(1.0, by1 - by0)
    pad_frac = 0.035
    vx0 = bx0 - span_x * pad_frac
    vx1 = bx1 + span_x * pad_frac
    vy0 = by0 - span_y * pad_frac
    vy1 = by1 + span_y * pad_frac
    vspan_x = max(1.0, vx1 - vx0)
    vspan_y = max(1.0, vy1 - vy0)

    # Target ~12 px per package on dense boards (e.g. 272 cols -> ~3264 px), clamped to [min_plot_side, max_plot_side]
    # while preserving exact 1:1 world aspect ratio so packages are never stretched.
    cols_est = vspan_x / med_w
    rows_est = vspan_y / med_h
    desired_long = max(float(min_plot_side), min(float(max_plot_side), max(cols_est, rows_est) * 13.0))
    if vspan_x >= vspan_y:
        plot_w = int(round(desired_long))
        plot_h = max(900, int(round(desired_long * (vspan_y / vspan_x))))
    else:
        plot_h = int(round(desired_long))
        plot_w = max(1800, int(round(desired_long * (vspan_x / vspan_y))))
    # Re-clamp long side if aspect ratio pushed either dimension above max_plot_side.
    if max(plot_w, plot_h) > max_plot_side:
        ratio = max_plot_side / float(max(plot_w, plot_h))
        plot_w = max(1200, int(round(plot_w * ratio)))
        plot_h = max(600, int(round(plot_h * ratio)))

    # Fit world uniformly inside plot area with exact 1:1 aspect ratio.
    scale = min(plot_w / vspan_x, plot_h / vspan_y)
    cx_w = 0.5 * (vx0 + vx1)
    cy_w = 0.5 * (vy0 + vy1)

    header_h = 168
    legend_h = 68
    margin_left = 168
    margin_right = 52
    margin_top = header_h + legend_h + 56
    margin_bottom = 124

    img_w = margin_left + plot_w + margin_right
    img_h = margin_top + plot_h + margin_bottom

    # Canvas background (#f8fafc) and white plot area (#ffffff) in NumPy for fast vectorized drawing.
    arr = np.full((img_h, img_w, 3), (248, 250, 252), dtype=np.uint8)
    px_left = margin_left
    px_top = margin_top
    px_right = margin_left + plot_w
    px_bottom = margin_top + plot_h
    arr[px_top:px_bottom, px_left:px_right] = (255, 255, 255)

    plot_cx = px_left + 0.5 * plot_w
    plot_cy = px_top + 0.5 * plot_h

    def _w2p(wx: float, wy: float) -> tuple[float, float]:
        return (plot_cx + (wx - cx_w) * scale, plot_cy - (wy - cy_w) * scale)

    # World bounds actually visible inside plot_w x plot_h.
    vis_x0 = cx_w - (0.5 * plot_w) / scale
    vis_x1 = cx_w + (0.5 * plot_w) / scale
    vis_y0 = cy_w - (0.5 * plot_h) / scale
    vis_y1 = cy_w + (0.5 * plot_h) / scale

    # Draw subtle dotted grid and origin crosshairs BEFORE packages so packages stay crisp on top.
    use_mm = max(vis_x1 - vis_x0, vis_y1 - vis_y0) >= 2000.0
    unit_scale = 1000.0 if use_mm else 1.0
    unit_label = 'mm' if use_mm else 'μm'
    step_x_disp = _nice_step((vis_x1 - vis_x0) / unit_scale, max(5, plot_w // 260))
    step_y_disp = _nice_step((vis_y1 - vis_y0) / unit_scale, max(5, plot_h // 220))
    step_x = step_x_disp * unit_scale
    step_y = step_y_disp * unit_scale

    x_ticks: list[tuple[int, float]] = []
    v = math.ceil(vis_x0 / step_x) * step_x
    guard = 0
    while v <= vis_x1 + step_x * 1e-6 and guard < 80:
        sx, _ = _w2p(v, vis_y0)
        ix = int(round(sx))
        if px_left <= ix < px_right:
            arr[px_top:px_bottom:4, ix] = (226, 232, 240)
            arr[px_top + 1:px_bottom:4, ix] = (226, 232, 240)
            x_ticks.append((ix, v / unit_scale))
        v += step_x
        guard += 1

    y_ticks: list[tuple[int, float]] = []
    v = math.ceil(vis_y0 / step_y) * step_y
    guard = 0
    while v <= vis_y1 + step_y * 1e-6 and guard < 80:
        _, sy = _w2p(vis_x0, v)
        iy = int(round(sy))
        if px_top <= iy < px_bottom:
            arr[iy, px_left:px_right:4] = (226, 232, 240)
            arr[iy, px_left + 1:px_right:4] = (226, 232, 240)
            y_ticks.append((iy, v / unit_scale))
        v += step_y
        guard += 1

    # Dashed origin lines (0, 0).
    ox_p, oy_p = _w2p(0.0, 0.0)
    iox, ioy = int(round(ox_p)), int(round(oy_p))
    if px_left <= iox < px_right:
        for k in range(6):
            arr[px_top + k:px_bottom:12, iox] = (148, 163, 184)
    if px_top <= ioy < px_bottom:
        for k in range(6):
            arr[ioy, px_left + k:px_right:12] = (148, 163, 184)

    # Vectorized package rendering inside plot slice in strict ascending severity Z-order:
    # UNMEASURED < PENDING < PASS < RUNNING < ERROR < FAIL.
    if n > 0:
        plot_buf = arr[px_top:px_bottom, px_left:px_right]
        fx0 = 0.5 * plot_w + (x0 - cx_w) * scale
        fx1 = 0.5 * plot_w + (x1 - cx_w) * scale
        fy0 = 0.5 * plot_h - (y1 - cy_w) * scale
        fy1 = 0.5 * plot_h - (y0 - cy_w) * scale

        ix0 = np.floor(fx0 + 1e-6).astype(np.int32)
        iy0 = np.floor(fy0 + 1e-6).astype(np.int32)
        ix1 = np.floor(fx1 + 1e-6).astype(np.int32)
        iy1 = np.floor(fy1 + 1e-6).astype(np.int32)

        sub_w = ix1 <= ix0
        if np.any(sub_w):
            cx_i = np.floor(0.5 * (fx0[sub_w] + fx1[sub_w])).astype(np.int32)
            ix0[sub_w] = cx_i
            ix1[sub_w] = cx_i + 1
        sub_h = iy1 <= iy0
        if np.any(sub_h):
            cy_i = np.floor(0.5 * (fy0[sub_h] + fy1[sub_h])).astype(np.int32)
            iy0[sub_h] = cy_i
            iy1[sub_h] = cy_i + 1

        ix0 = np.clip(ix0, 0, plot_w)
        ix1 = np.clip(ix1, 0, plot_w)
        iy0 = np.clip(iy0, 0, plot_h)
        iy1 = np.clip(iy1, 0, plot_h)
        valid = (ix0 < ix1) & (iy0 < iy1)

        med_box_px = min(float(np.median(fx1 - fx0)), float(np.median(fy1 - fy0)))
        border_thick = 2 if med_box_px >= 28.0 else 1
        use_blue_border = med_box_px >= 18.0

        # (code, fill_rgb, small_edge_rgb, full_border_rgb, mode)
        palette = (
            (STATUS_UNMEASURED, (203, 213, 225), (138, 155, 176), (138, 155, 176), 'hollow'),
            (STATUS_PENDING, (147, 197, 253), (59, 130, 246), (29, 78, 216), 'hatch'),
            (STATUS_PASS, (34, 197, 94), (22, 163, 74), (29, 78, 216), 'solid'),
            (STATUS_RUNNING, (2, 132, 199), (3, 105, 161), (29, 78, 216), 'cross'),
            (STATUS_ERROR, (245, 158, 11), (217, 119, 6), (29, 78, 216), 'solid'),
            (STATUS_FAIL, (239, 68, 68), (220, 38, 38), (29, 78, 216), 'solid'),
        )
        for code, fill_rgb, small_edge, full_border, mode in palette:
            sub = np.flatnonzero(valid & (status == code))
            if sub.size == 0:
                continue
            bx0s, by0s, bx1s, by1s = ix0[sub], iy0[sub], ix1[sub], iy1[sub]
            bw = bx1s - bx0s
            bh = by1s - by0s
            has_inner = (bw >= 3) & (bh >= 3)
            tiny = ~has_inner
            if np.any(tiny):
                _fill_rect_spans_rgb(plot_buf, bx0s[tiny], by0s[tiny], bx1s[tiny], by1s[tiny], fill_rgb)
            if np.any(has_inner):
                mx0, my0, mx1, my1 = bx0s[has_inner], by0s[has_inner], bx1s[has_inner], by1s[has_inner]
                edge_col = full_border if use_blue_border else small_edge
                if mode == 'hollow':
                    _stroke_rect_spans_rgb(plot_buf, mx0, my0, mx1, my1, small_edge, thickness=border_thick)
                elif mode == 'hatch':
                    _hatch_rect_spans_rgb(plot_buf, mx0, my0, mx1, my1, (219, 234, 254), (96, 165, 250), cross=False)
                    _stroke_rect_spans_rgb(plot_buf, mx0, my0, mx1, my1, edge_col, thickness=border_thick)
                elif mode == 'cross':
                    _hatch_rect_spans_rgb(plot_buf, mx0, my0, mx1, my1, (224, 242, 254), (2, 132, 199), cross=True)
                    _stroke_rect_spans_rgb(plot_buf, mx0, my0, mx1, my1, edge_col, thickness=border_thick)
                else:
                    _fill_rect_spans_rgb(plot_buf, mx0, my0, mx1, my1, fill_rgb)
                    _stroke_rect_spans_rgb(plot_buf, mx0, my0, mx1, my1, edge_col, thickness=border_thick)

    img = Image.fromarray(arr, mode='RGB')
    draw = ImageDraw.Draw(img)

    # Fonts scaled cleanly for high-res 2.5K-4K canvas and adapted if canvas is narrow/tall so text never clips.
    avail_w = max(600, img_w - 72)

    def _fit_font(text_str: str, base_sz: int, max_w: int, *, bold: bool = False, min_sz: int = 13):
        sz = base_sz
        f = _load_font(sz, bold=bold)
        while sz > min_sz:
            tb = draw.textbbox((0, 0), text_str, font=f)
            if (tb[2] - tb[0]) <= max_w:
                break
            sz = max(min_sz, sz - 2)
            f = _load_font(sz, bold=bold)
        return f

    font_axis_title = _load_font(28, bold=True)
    font_tick = _load_font(24, bold=False)

    # Top title & statistics header (guard long title vs right_meta collision).
    title_text = f'实时Map最终状态 · {title}' if title else '实时Map最终状态'
    stamp = time.strftime('%Y-%m-%d %H:%M:%S')
    right_meta = f'{data.get("source_label", "")}  |  {stamp}'
    font_meta = _fit_font(right_meta, 26, int(avail_w * 0.42), bold=False, min_sz=14)
    rm_bbox = draw.textbbox((0, 0), right_meta, font=font_meta)
    rm_w = rm_bbox[2] - rm_bbox[0]
    title_max_w = max(240, avail_w - rm_w - 36)
    font_title = _fit_font(title_text, 44, title_max_w, bold=True, min_sz=18)
    draw.text((36, 20), title_text, fill=(15, 23, 42), font=font_title)
    draw.text((img_w - 36 - rm_w, 30), right_meta, fill=(100, 116, 139), font=font_meta)

    meas_cnt = int(data.get('measured_count') or 0)
    unm_cnt = int(data.get('unmeasured_count') or 0)
    pass_cnt = counts[STATUS_PASS]
    err_cnt = counts[STATUS_ERROR]
    fail_cnt = counts[STATUS_FAIL]
    pend_cnt = counts[STATUS_PENDING]
    yield_pct = (100.0 * pass_cnt / meas_cnt) if meas_cnt > 0 else 0.0
    head_part = f'理论总数 {data["theory_count"]}' if data.get('has_theory') else f'封装总数 {n}'
    stats_parts = [
        f'{head_part}  ·  有量测 {meas_cnt}  ·  无量测(原图) {unm_cnt}',
        f'PASS {pass_cnt} ({yield_pct:.2f}%)  ·  ERROR {err_cnt}  ·  FAIL {fail_cnt}',
    ]
    if pend_cnt > 0:
        stats_parts.append(f'未处理 {pend_cnt}')
    if spec1_packages:
        stats_parts.append(f'超规格1 {int(spec1_packages)}')
    if min_width_um is not None or min_spacing_um is not None:
        stats_parts.append(f'最窄 W/S: {format_ws_pair(min_width_um, min_spacing_um)} μm')
    stats_text = '  |  '.join(stats_parts)
    font_sub = _fit_font(stats_text, 30, avail_w, bold=False, min_sz=14)
    draw.text((36, 92), stats_text, fill=(30, 41, 59), font=font_sub)

    # Legend bar (auto-scale font/spacing if narrow canvas so all 5 items fit cleanly inside the frame).
    leg_y0 = header_h
    leg_y1 = header_h + legend_h
    draw.rounded_rectangle((36, leg_y0, img_w - 36, leg_y1), radius=10, fill=(241, 245, 249), outline=(203, 213, 225), width=2)
    legend_items = (
        ('hollow', (138, 155, 176), None, '无量测理论位（空心框·原图）'),
        ('hatch', (29, 78, 216), (96, 165, 250), '有量测·未处理'),
        ('solid', (22, 163, 74), (34, 197, 94), '已完成 PASS（绿）'),
        ('solid', (217, 119, 6), (245, 158, 11), '已完成 ERROR（橙）'),
        ('solid', (220, 38, 38), (239, 68, 68), '已完成 FAIL（红）'),
    )
    leg_inner_w = max(500, img_w - 120)
    leg_font_sz = 26
    sw_w, sw_h = 34, 24
    leg_gap = 40
    font_legend = _load_font(leg_font_sz, bold=False)
    while leg_font_sz > 13:
        total_leg_w = sum(
            sw_w + 12 + (draw.textbbox((0, 0), cap, font=font_legend)[2] - draw.textbbox((0, 0), cap, font=font_legend)[0])
            for _, _, _, cap in legend_items
        ) + leg_gap * (len(legend_items) - 1)
        if total_leg_w <= leg_inner_w:
            break
        leg_font_sz = max(13, leg_font_sz - 2)
        leg_gap = max(16, int(leg_gap * 0.88))
        sw_w = max(20, int(round(34 * leg_font_sz / 26.0)))
        sw_h = max(14, int(round(24 * leg_font_sz / 26.0)))
        font_legend = _load_font(leg_font_sz, bold=False)
    lx = 60
    sw_y = leg_y0 + (legend_h - sw_h) // 2
    txt_y = leg_y0 + max(8, (legend_h - (draw.textbbox((0, 0), '测试', font=font_legend)[3] - draw.textbbox((0, 0), '测试', font=font_legend)[1])) // 2 - 2)
    for mode, bcol, fcol, cap in legend_items:
        if mode == 'hollow':
            draw.rectangle((lx, sw_y, lx + sw_w, sw_y + sw_h), fill=(255, 255, 255), outline=bcol, width=3)
        elif mode == 'hatch':
            draw.rectangle((lx, sw_y, lx + sw_w, sw_y + sw_h), fill=(219, 234, 254), outline=bcol, width=2)
            for off in range(-sw_h, sw_w, 7):
                draw.line((lx + max(1, off), sw_y + max(1, -off), lx + min(sw_w - 1, off + sw_h), sw_y + min(sw_h - 1, sw_w - off)), fill=fcol, width=2)
        else:
            draw.rectangle((lx, sw_y, lx + sw_w, sw_y + sw_h), fill=fcol, outline=bcol, width=2)
        draw.text((lx + sw_w + 10, txt_y), cap, fill=(51, 65, 85), font=font_legend)
        tb = draw.textbbox((0, 0), cap, font=font_legend)
        lx += sw_w + 10 + (tb[2] - tb[0]) + leg_gap

    # Plot border & Cartesian XY axes with arrowheads and ticks.
    draw.rectangle((px_left, px_top, px_right, px_bottom), outline=(203, 213, 225), width=2)
    axis_col = (51, 65, 85)
    draw.line((px_left, px_bottom, px_right + 16, px_bottom), fill=axis_col, width=3)
    draw.line((px_left, px_bottom, px_left, px_top - 16), fill=axis_col, width=3)
    draw.polygon([(px_right + 24, px_bottom), (px_right + 8, px_bottom - 8), (px_right + 8, px_bottom + 8)], fill=axis_col)
    draw.polygon([(px_left, px_top - 24), (px_left - 8, px_top - 8), (px_left + 8, px_top - 8)], fill=axis_col)

    for ix, val in x_ticks:
        draw.line((ix, px_bottom, ix, px_bottom + 10), fill=axis_col, width=2)
        t = _format_tick(val, step_x_disp)
        tb = draw.textbbox((0, 0), t, font=font_tick)
        draw.text((ix - (tb[2] - tb[0]) // 2, px_bottom + 14), t, fill=axis_col, font=font_tick)

    for iy, val in y_ticks:
        draw.line((px_left - 10, iy, px_left, iy), fill=axis_col, width=2)
        t = _format_tick(val, step_y_disp)
        tb = draw.textbbox((0, 0), t, font=font_tick)
        draw.text((px_left - 18 - (tb[2] - tb[0]), iy - (tb[3] - tb[1]) // 2 - 2), t, fill=axis_col, font=font_tick)

    x_title = f'X ({unit_label}) →'
    xtb = draw.textbbox((0, 0), x_title, font=font_axis_title)
    draw.text((px_left + (plot_w - (xtb[2] - xtb[0])) // 2, px_bottom + 56), x_title, fill=axis_col, font=font_axis_title)
    draw.text((px_left + 16, leg_y1 + 12), f'↑ Y ({unit_label})', fill=axis_col, font=font_axis_title)

    if n == 0:
        msg = '暂无可显示的封装坐标'
        mtb = draw.textbbox((0, 0), msg, font=font_title)
        draw.text(
            (px_left + (plot_w - (mtb[2] - mtb[0])) // 2, px_top + (plot_h - (mtb[3] - mtb[1])) // 2),
            msg, fill=(100, 116, 139), font=font_title,
        )

    return img


def export_final_map_image(
    source,
    output_path,
    *,
    theory_coords_path: str = '',
    min_width_um: float | None = None,
    min_spacing_um: float | None = None,
    spec1_packages: int = 0,
    stop=None,
    log=None,
) -> Path | None:
    """Render and atomically save the high-resolution final Map PNG beside ``output_path``."""
    if stop is not None and stop.is_set():
        raise InterruptedError('已取消保存最终 Map 截图')
    data = _load_panel_snapshot_data(source, theory_coords_path=theory_coords_path)
    if data['count'] <= 0:
        return None
    if stop is not None and stop.is_set():
        raise InterruptedError('已取消保存最终 Map 截图')

    db_meta = data.get('db_meta') or {}
    saved_ws = db_meta.get('min_ws')
    if min_width_um is None and isinstance(saved_ws, list) and len(saved_ws) == 2:
        min_width_um = saved_ws[0]
    if min_spacing_um is None and isinstance(saved_ws, list) and len(saved_ws) == 2:
        min_spacing_um = saved_ws[1]
    if not spec1_packages:
        spec1_packages = int(db_meta.get('spec1_packages', 0) or 0)

    out = Path(output_path)
    target = final_map_image_path(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    img = render_final_map_image(
        data,
        title=out.stem,
        min_width_um=min_width_um,
        min_spacing_um=min_spacing_um,
        spec1_packages=spec1_packages,
    )
    if stop is not None and stop.is_set():
        raise InterruptedError('已取消保存最终 Map 截图')

    tmp_path = target.parent / f'.{target.stem}_{uuid.uuid4().hex[:8]}.tmp.png'
    final_target = target
    try:
        img.save(str(tmp_path), format='PNG', compress_level=6)
        if final_target.is_symlink() or (final_target.exists() and not final_target.is_file()):
            final_target = target.with_name(f'{out.stem}_Map_{time.strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:6]}.png')
        try:
            atomic_replace(tmp_path, final_target, stop, replace_fn=os.replace, attempts=6)
        except InterruptedError:
            raise
        except OSError as exc:
            fallback = target.with_name(f'{out.stem}_Map_{time.strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:6]}.png')
            atomic_replace(tmp_path, fallback, stop, replace_fn=os.replace, attempts=4)
            if log:
                log(f'{target.name} 正被占用，最终 Map 截图已改存为 {fallback.name}（{exc}）', 'WARNING')
            final_target = fallback
    finally:
        tmp_path.unlink(missing_ok=True)

    return final_target


def archive_stale_final_map_image(output_path, archive_dir, *, stop=None, log=None) -> Path | None:
    """Archive any leftover ``*_Map.png`` beside ``output_path`` when ``save_final_map=False``."""
    prev = final_map_image_path(output_path)
    try:
        if not prev.is_file() or prev.is_symlink():
            return None
        arch = Path(archive_dir)
        arch.mkdir(parents=True, exist_ok=True)
        dest = arch / prev.name
        if dest.exists():
            dest = arch / f'{prev.stem}_{uuid.uuid4().hex[:8]}{prev.suffix}'
        atomic_replace(prev, dest, stop, replace_fn=os.replace, attempts=4)
        if log:
            log(f'已禁用「结束保存Map」，旧 Map 截图已归档：{prev.name} → {dest}')
        return dest
    except Exception:
        return None

