"""Real-time interactive panel Map viewer for RealDataAnalyse.

Displays all theoretical package borders across the whole panel (outline only, no fill),
distinguishes measured packages by border color, distinguishes unprocessed / in-progress /
completed stages by distinct fill patterns, marks PASS / ERROR / FAIL with distinct colors
in real time, renders Cartesian XY coordinate axes, and overlays a top-right HUD card with
status and issue statistics whenever the user clicks a package.
"""
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import weakref

import numpy as np

from die_shift_studio.qt_compat import QtCore, QtGui, QtWidgets as W
from .theory_coords import (
    align_unmeasured_theory_positions,
    load_theory_coords_excel,
    match_theory_to_measured,
)
from .ws_policy import format_ws_pair

# Per-slot visual status codes stored in compact uint8 NumPy array.
STATUS_UNMEASURED = 0  # Theoretical site without measurement data: outline only, NO fill
STATUS_PENDING = 1     # Measured, not yet processed: measured border + BDiagPattern hatch
STATUS_RUNNING = 2     # Measured, currently processing: measured border + DiagCrossPattern hatch
STATUS_PASS = 3        # Measured, completed PASS: measured border + solid green fill
STATUS_ERROR = 4       # Measured, completed ERROR (DRC / ws_gate / Spec-1): measured border + solid amber fill
STATUS_FAIL = 5        # Measured, completed FAIL: measured border + solid red fill

# Visual style constants (shared between map canvas and legend swatches).
COLOR_CANVAS_BG = '#f8fafc'
COLOR_AXIS = '#334155'
COLOR_GRID = '#e2e8f0'
COLOR_ORIGIN = '#cbd5e1'
COLOR_BORDER_UNMEASURED = '#8a9bb0'
COLOR_BORDER_MEASURED = '#1d4ed8'
COLOR_FILL_PENDING = '#60a5fa'
COLOR_FILL_RUNNING = '#0284c7'
COLOR_FILL_PASS = '#22c55e'
COLOR_FILL_ERROR = '#f59e0b'
COLOR_FILL_FAIL = '#ef4444'
COLOR_SELECTED_OUTER = '#9333ea'
COLOR_SELECTED_INNER = '#facc15'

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
_STATE_CN = {
    'pending': '未处理（待计算）',
    'running': '正在处理（计算中）',
    'computed': '已处理完（已计算）',
    'computed_with_issues': '已处理完（已计算·含问题）',
    'sealing': '已处理完（封存中）',
    'sealing_with_issues': '已处理完（封存中·含问题）',
    'saved': '已处理完（已封存）',
    'saved_with_issues': '已处理完（已封存·含问题）',
    'committed': '已处理完（已输出）',
    'committed_with_issues': '已处理完（已输出·含问题）',
    'error': '已处理完（计算异常 FAIL）',
}

# SQL-side status classification matching classify_package_status / ERROR_FILTER_WHERE / FAIL_FILTER_WHERE
# identically without transferring 50k JSON blobs into Python on the GUI thread.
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


def classify_package_status(state, result_text):
    """Classify one SQLite ``packages`` row into STATUS_* and a compact issue-count dict.

    Matches ``excel.py`` ``ERROR_FILTER_WHERE`` / ``FAIL_FILTER_WHERE`` semantics exactly:
    - ``STATUS_PENDING``: pending
    - ``STATUS_RUNNING``: running
    - ``STATUS_FAIL``: ``state == 'error'`` or ``failed_packages > 0`` or
      ``connection_failure_count > 0`` or ``feasible is False`` (excluding ``ws_spec1_filled``)
    - ``STATUS_ERROR``: not FAIL, and (``*_with_issues`` or ``drc_count > 0`` or
      ``ws_gate_violation`` or ``ws_spec1_filled``)
    - ``STATUS_PASS``: completed without FAIL or ERROR
    """
    raw_state = str(state or 'pending')
    if raw_state == 'running':
        return STATUS_RUNNING, None
    if raw_state not in _DONE_STATES:
        return STATUS_PENDING, None
    if raw_state == 'error':
        return STATUS_FAIL, dict(error_reason=str(result_text or '计算失败'))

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
        is_fail = (not spec1) and bool(
            (receipt.get('failed_packages') or 0) > 0
            or (receipt.get('connection_failure_count') or 0) > 0
            or receipt.get('feasible') is False
        )
        if is_fail:
            return STATUS_FAIL, receipt
        is_error = bool(
            raw_state in _ISSUE_STATES
            or (receipt.get('drc_count') or 0) > 0
            or receipt.get('ws_gate_violation')
            or spec1
        )
        if is_error:
            return STATUS_ERROR, receipt
        return STATUS_PASS, receipt

    if raw_state in _ISSUE_STATES:
        return STATUS_ERROR, None
    return STATUS_PASS, None


def _excel_file_sig(path):
    if not path:
        return None
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return None
    return (str(p.resolve()), st.st_size, st.st_mtime_ns)


def _db_file_identity(path):
    if not path:
        return None
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return None
    return (str(p.resolve()), getattr(st, 'st_dev', 0), getattr(st, 'st_ino', 0), st.st_ctime_ns)


def _nice_step(span, target_ticks=6):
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


def _format_tick(value, step):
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


def _brush_for_status(status):
    bs = getattr(QtCore.Qt, 'BrushStyle', QtCore.Qt)
    if status == STATUS_UNMEASURED:
        return QtGui.QBrush(bs.NoBrush)
    if status == STATUS_PENDING:
        return QtGui.QBrush(QtGui.QColor(COLOR_FILL_PENDING), bs.BDiagPattern)
    if status == STATUS_RUNNING:
        return QtGui.QBrush(QtGui.QColor(COLOR_FILL_RUNNING), bs.DiagCrossPattern)
    if status == STATUS_PASS:
        return QtGui.QBrush(QtGui.QColor(COLOR_FILL_PASS), bs.SolidPattern)
    if status == STATUS_ERROR:
        return QtGui.QBrush(QtGui.QColor(COLOR_FILL_ERROR), bs.SolidPattern)
    if status == STATUS_FAIL:
        return QtGui.QBrush(QtGui.QColor(COLOR_FILL_FAIL), bs.SolidPattern)
    return QtGui.QBrush(bs.NoBrush)


class _LegendSwatch(W.QWidget):
    """Compact icon swatch showing exact border color + fill pattern/color in the legend."""

    def __init__(self, border_color, status, parent=None):
        super().__init__(parent)
        self._border = QtGui.QColor(border_color)
        self._status = status
        self.setFixedSize(18, 13)

    def paintEvent(self, _event):
        p = QtGui.QPainter(self)
        p.fillRect(self.rect(), QtGui.QColor('#ffffff'))
        rect = QtCore.QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)
        brush = _brush_for_status(self._status)
        if self._status == STATUS_RUNNING:
            p.fillRect(rect, QtGui.QColor('#e0f2fe'))
        p.setBrush(brush)
        pen = QtGui.QPen(self._border, 1.6)
        p.setPen(pen)
        p.drawRect(rect)
        p.end()


class PanelMapModel:
    """Bounded-memory panel geometry & live status store backing LiveMapCanvas."""

    def __init__(self):
        self._ro_db = None
        self._ro_db_ident = None
        self._ro_data_version = None
        self._last_tc_sig = None
        self._excel_cache_sig = None
        self._excel_cache_data = None
        self._geometry_key = None
        self._revision = 0
        self.clear()

    def close(self):
        """Release any persistent read-only SQLite connection (safe for Windows file deletion)."""
        if self._ro_db is not None:
            try:
                self._ro_db.close()
            except Exception:
                pass
            self._ro_db = None
            self._ro_db_ident = None
            self._ro_data_version = None

    def release_memory(self):
        """Release SQLite handle, parsed Excel cache, and all panel geometry arrays when viewer is closed."""
        self.close()
        self._last_tc_sig = None
        self._excel_cache_sig = None
        self._excel_cache_data = None
        self._geometry_key = None
        self._revision += 1
        self.clear()

    def clear(self):
        self.count = 0
        self.has_theory = False
        self.theory_count = 0
        self.measured_count = 0
        self.unmeasured_count = 0
        self.source_label = ''
        self.last_error = ''
        self.x0 = np.empty(0, dtype=np.float64)
        self.y0 = np.empty(0, dtype=np.float64)
        self.x1 = np.empty(0, dtype=np.float64)
        self.y1 = np.empty(0, dtype=np.float64)
        self.status = np.empty(0, dtype=np.uint8)
        self._base_status = np.empty(0, dtype=np.uint8)
        self.has_measurement = np.empty(0, dtype=np.bool_)
        self.seqs = np.empty(0, dtype=np.int64)  # 0 means unmeasured theoretical slot
        self.seq_to_slot = {}
        self.slot_meta = []  # lightweight tuple per slot: (pkg_id, meas_pkg, quad, row, col, qrow, qcol, is_ref)
        self.bounds = (0.0, 0.0, 1000.0, 1000.0)
        self.counts = {
            STATUS_UNMEASURED: 0,
            STATUS_PENDING: 0,
            STATUS_RUNNING: 0,
            STATUS_PASS: 0,
            STATUS_ERROR: 0,
            STATUS_FAIL: 0,
        }
        self.db_path = ''
        self.db_meta = {}

    def _ensure_ro_db(self, db_file):
        if db_file is None:
            self.close()
            return None
        ident = _db_file_identity(db_file)
        if ident is None:
            self.close()
            return None
        if self._ro_db is not None and self._ro_db_ident == ident:
            return self._ro_db
        self.close()
        try:
            conn = sqlite3.connect(db_file.as_uri() + '?mode=ro', uri=True, timeout=0.05)
            conn.execute('pragma query_only=ON')
            self._ro_db = conn
            self._ro_db_ident = ident
            self._ro_data_version = None
            return conn
        except (OSError, sqlite3.Error):
            self.close()
            return None

    def _load_excel_cached(self, theory_path):
        sig = _excel_file_sig(theory_path)
        if sig is None:
            self.last_error = f'理论坐标 Excel 不存在或不可访问：{theory_path}'
            return None
        if sig == self._excel_cache_sig and self._excel_cache_data is not None:
            return self._excel_cache_data
        try:
            loaded = load_theory_coords_excel(theory_path, verify_sha256=False)
        except (OSError, ValueError, Exception) as exc:
            self.last_error = f'理论坐标 Excel 读取失败：{exc}'
            return None
        self._excel_cache_sig = sig
        self._excel_cache_data = loaded
        return loaded

    @staticmethod
    def _infer_box_size(positions, meta):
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

    def _finalize_arrays(self, slots_x0, slots_y0, slots_x1, slots_y1, slots_meas, slots_seq, slots_meta):
        n = len(slots_x0)
        self.count = n
        self.x0 = np.asarray(slots_x0, dtype=np.float64)
        self.y0 = np.asarray(slots_y0, dtype=np.float64)
        self.x1 = np.asarray(slots_x1, dtype=np.float64)
        self.y1 = np.asarray(slots_y1, dtype=np.float64)
        self.has_measurement = np.asarray(slots_meas, dtype=np.bool_)
        self.seqs = np.asarray(slots_seq, dtype=np.int64)
        self._base_status = np.where(self.has_measurement, STATUS_PENDING, STATUS_UNMEASURED).astype(np.uint8)
        self.status = self._base_status.copy()
        self.slot_meta = slots_meta
        self.seq_to_slot = {int(seq): idx for idx, seq in enumerate(slots_seq) if seq > 0}
        self.measured_count = int(np.count_nonzero(self.has_measurement))
        self.unmeasured_count = n - self.measured_count
        if n > 0:
            self.bounds = (
                float(np.min(self.x0)),
                float(np.min(self.y0)),
                float(np.max(self.x1)),
                float(np.max(self.y1)),
            )
        else:
            self.bounds = (0.0, 0.0, 1000.0, 1000.0)
        self._recompute_counts()

    def _recompute_counts(self):
        if self.count == 0:
            for k in self.counts:
                self.counts[k] = 0
            return
        bc = np.bincount(self.status, minlength=6)
        for k in range(6):
            self.counts[k] = int(bc[k])

    def sync(self, database_path='', theory_coords_path='', *, force=False):
        """Synchronize panel geometry and live SQLite package states cleanly without raising.

        Uses SQLite ``PRAGMA data_version`` (immune to Windows NTFS WAL stat caching) and
        SQL-side ``CASE``/``json_extract`` status classification so 52k+ package polls stay fast.
        Returns ``(geometry_changed, status_changed)``.
        """
        db_text = str(database_path or '').strip()
        tc_text = str(theory_coords_path or '').strip()
        db_file = None
        if db_text:
            try:
                p = Path(db_text).resolve()
                if p.is_file():
                    db_file = p
            except OSError:
                db_file = None
        tc_file = None
        tc_missing_error = ''
        if tc_text:
            try:
                p = Path(tc_text).resolve()
                if p.is_file():
                    tc_file = p
                else:
                    tc_missing_error = f'理论坐标 Excel 不存在：{tc_text}'
            except OSError as exc:
                tc_missing_error = f'理论坐标 Excel 路径无效：{exc}'

        tc_sig = _excel_file_sig(tc_file) if tc_file is not None else None
        conn = self._ensure_ro_db(db_file)
        data_ver = None
        if conn is not None:
            try:
                row = conn.execute('pragma data_version').fetchone()
                data_ver = int(row[0]) if row else None
            except sqlite3.Error:
                self.close()
                conn = None

        if (not force
                and self._geometry_key is not None
                and tc_sig == self._last_tc_sig
                and (conn is None or data_ver == self._ro_data_version)
                and (db_file is None) == (not self.db_path)
                and not tc_missing_error):
            return False, False

        self.last_error = tc_missing_error
        geom_changed = False
        status_changed = False
        if conn is None and tc_file is None:
            if self.count > 0 or self._geometry_key is not None:
                err_keep = self.last_error
                self.clear()
                self.last_error = err_keep
                self._geometry_key = ('empty',)
                self._last_tc_sig = tc_sig
                self._revision += 1
                return True, True
            self._last_tc_sig = tc_sig
            return False, False

        db_meta = {}
        run_id = ''
        pkg_count = 0
        has_db_theory = False
        if conn is not None:
            try:
                db_meta = {
                    k: json.loads(v)
                    for k, v in conn.execute(
                        "select key, value from meta where key in "
                        "('run_id','count','theory_coords','nominal_geometry','server_info',"
                        "'die_names','layer_compensation','state','supplement','no_layout_output','measurement')"
                    )
                }
                run_id = str(db_meta.get('run_id') or '')
                pkg_count = int(db_meta.get('count') or 0)
                has_db_theory = bool(
                    conn.execute(
                        "select 1 from sqlite_master where type='table' and name='theory_packages'"
                    ).fetchone()
                    and conn.execute('select 1 from theory_packages limit 1').fetchone()
                )
            except (OSError, ValueError, sqlite3.Error):
                return False, False

        self.db_path = str(db_file) if (db_file is not None and conn is not None) else ''
        self.db_meta = db_meta

        from .quadrants import is_partitions_only_measurement
        if db_meta.get('no_layout_output') or is_partitions_only_measurement(db_meta.get('measurement')):
            tc_file = None
            tc_sig = None
            has_db_theory = False

        db_theory_meta = db_meta.get('theory_coords') if isinstance(db_meta.get('theory_coords'), dict) else None
        use_db_theory = has_db_theory and (
            tc_file is None
            or (db_theory_meta and db_theory_meta.get('path') and Path(db_theory_meta['path']).resolve() == tc_file)
        )
        geom_key = (
            self.db_path,
            run_id,
            pkg_count,
            'db_theory' if use_db_theory else ('excel_theory' if tc_file else 'measured_only'),
            (
                (
                    db_theory_meta.get('sha256'),
                    db_theory_meta.get('align_version'),
                    db_theory_meta.get('placement_mode'),
                )
                if db_theory_meta else ('', None, None)
            ) if use_db_theory else tc_sig,
        )

        if force or geom_key != self._geometry_key:
            self._rebuild_geometry(conn, db_meta, tc_file, use_db_theory)
            self._geometry_key = geom_key
            geom_changed = True
            status_changed = True

        # Fast SQL-side live status update (no 50k JSON transfers on GUI thread!).
        if conn is not None and self.seq_to_slot:
            try:
                new_status = self._base_status.copy()
                seq_map = self.seq_to_slot
                try:
                    rows = conn.execute(_SQL_NON_PENDING_STATUS).fetchall()
                    for seq, code in rows:
                        slot = seq_map.get(seq)
                        if slot is not None:
                            new_status[slot] = code
                except sqlite3.OperationalError:
                    # Fallback if an old SQLite build lacks json_valid/json_extract.
                    for seq, state, res in conn.execute("select seq, state, result from packages where state != 'pending'"):
                        slot = seq_map.get(int(seq))
                        if slot is not None:
                            code, _ = classify_package_status(state, res)
                            new_status[slot] = code
                if not np.array_equal(new_status, self.status):
                    self.status = new_status
                    self._recompute_counts()
                    status_changed = True
            except (OSError, ValueError, sqlite3.Error):
                return geom_changed, status_changed

        self._ro_data_version = data_ver
        self._last_tc_sig = tc_sig
        if geom_changed or status_changed:
            self._revision += 1
        return geom_changed, status_changed

    def _rebuild_geometry(self, conn, db_meta, tc_file, use_db_theory):
        slots_x0, slots_y0, slots_x1, slots_y1 = [], [], [], []
        slots_meas, slots_seq, slots_meta = [], [], []
        measured_rows = []  # (seq, pkg_name, px, py)

        if conn is not None:
            try:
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
                if use_db_theory:
                    fallback_w, fallback_h = self._infer_box_size([(m[2], m[3]) for m in measured_rows], db_meta)
                    meas_by_seq = {m[0]: m for m in measured_rows}
                    matched_seqs = set()
                    tp_cols = {
                        str(r[1]).lower()
                        for r in conn.execute('pragma table_info(theory_packages)').fetchall()
                    }
                    has_place_cols = 'place_x_um' in tp_cols and 'place_y_um' in tp_cols
                    xy_expr = (
                        'coalesce(place_x_um, package_x_um), coalesce(place_y_um, package_y_um)'
                        if has_place_cols else 'package_x_um, package_y_um'
                    )
                    for row in conn.execute(
                        f'select package_id, quadrant, row, col, quad_row, quad_col, '
                        f'{xy_expr}, width_um, height_um, is_pkg_ref, matched_seq '
                        f'from theory_packages order by idx'
                    ):
                        pkg_id, quad, r_i, c_i, qr_i, qc_i, px, py, w, h, is_ref, mseq = row
                        bw = float(w) if (w and w > 0) else fallback_w
                        bh = float(h) if (h and h > 0) else fallback_h
                        slots_x0.append(float(px))
                        slots_y0.append(float(py))
                        slots_x1.append(float(px) + bw)
                        slots_y1.append(float(py) + bh)
                        if mseq is not None and int(mseq) in meas_by_seq:
                            seq_i = int(mseq)
                            matched_seqs.add(seq_i)
                            slots_meas.append(True)
                            slots_seq.append(seq_i)
                            slots_meta.append((str(pkg_id), meas_by_seq[seq_i][1], int(quad), int(r_i), int(c_i), int(qr_i), int(qc_i), int(is_ref)))
                        else:
                            slots_meas.append(False)
                            slots_seq.append(0)
                            slots_meta.append((str(pkg_id), '', int(quad), int(r_i), int(c_i), int(qr_i), int(qc_i), int(is_ref)))
                    self.has_theory = True
                    self.theory_count = len(slots_x0)
                    for seq_i, pkg_name, px, py in measured_rows:
                        if seq_i in matched_seqs:
                            continue
                        slots_x0.append(px)
                        slots_y0.append(py)
                        slots_x1.append(px + fallback_w)
                        slots_y1.append(py + fallback_h)
                        slots_meas.append(True)
                        slots_seq.append(seq_i)
                        slots_meta.append((pkg_name, pkg_name, 0, -1, -1, -1, -1, 0))
                    tc_info = db_meta.get('theory_coords') or {}
                    self.source_label = f'理论坐标：{Path(tc_info.get("path", "")).name}' if tc_info.get('path') else '理论坐标（任务库）'
                    self._finalize_arrays(slots_x0, slots_y0, slots_x1, slots_y1, slots_meas, slots_seq, slots_meta)
                    return
            except (OSError, ValueError, sqlite3.Error):
                pass

        if tc_file is not None:
            loaded = self._load_excel_cached(tc_file)
            if loaded is not None:
                records = loaded['records']
                fallback_w, fallback_h = self._infer_box_size([(m[2], m[3]) for m in measured_rows], db_meta)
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
                    slots_x0.append(px)
                    slots_y0.append(py)
                    slots_x1.append(px + bw)
                    slots_y1.append(py + bh)
                    mseq = t2s.get(r_idx)
                    if mseq is not None and mseq in meas_by_seq:
                        matched_seqs.add(mseq)
                        slots_meas.append(True)
                        slots_seq.append(mseq)
                        slots_meta.append((
                            str(rec['package_id']), meas_by_seq[mseq][1],
                            int(rec['quadrant']), int(rec['row']), int(rec['col']),
                            int(rec['quad_row']), int(rec['quad_col']), int(rec['is_pkg_ref']),
                        ))
                    else:
                        slots_meas.append(False)
                        slots_seq.append(0)
                        slots_meta.append((
                            str(rec['package_id']), '',
                            int(rec['quadrant']), int(rec['row']), int(rec['col']),
                            int(rec['quad_row']), int(rec['quad_col']), int(rec['is_pkg_ref']),
                        ))
                self.has_theory = True
                self.theory_count = len(records)
                for seq_i, pkg_name, px, py in measured_rows:
                    if seq_i in matched_seqs:
                        continue
                    slots_x0.append(px)
                    slots_y0.append(py)
                    slots_x1.append(px + fallback_w)
                    slots_y1.append(py + fallback_h)
                    slots_meas.append(True)
                    slots_seq.append(seq_i)
                    slots_meta.append((pkg_name, pkg_name, 0, -1, -1, -1, -1, 0))
                self.source_label = f'理论坐标：{tc_file.name}'
                self._finalize_arrays(slots_x0, slots_y0, slots_x1, slots_y1, slots_meas, slots_seq, slots_meta)
                return

        # Fallback: no valid theoretical coordinates Excel, render imported measured packages.
        self.has_theory = False
        self.theory_count = 0
        bw, bh = self._infer_box_size([(m[2], m[3]) for m in measured_rows], db_meta)
        for seq_i, pkg_name, px, py in measured_rows:
            slots_x0.append(px)
            slots_y0.append(py)
            slots_x1.append(px + bw)
            slots_y1.append(py + bh)
            slots_meas.append(True)
            slots_seq.append(seq_i)
            slots_meta.append((pkg_name, pkg_name, 0, -1, -1, -1, -1, 0))
        self.source_label = '仅实测封装（未载入理论坐标 Excel）'
        self._finalize_arrays(slots_x0, slots_y0, slots_x1, slots_y1, slots_meas, slots_seq, slots_meta)

    def hit_test(self, wx, wy):
        """Return slot index containing world point ``(wx, wy)`` in µm, or ``None``."""
        if self.count == 0:
            return None
        mask = (self.x0 <= wx) & (wx <= self.x1) & (self.y0 <= wy) & (wy <= self.y1)
        hits = np.flatnonzero(mask)
        if hits.size == 0:
            return None
        if hits.size == 1:
            return int(hits[0])
        cx = 0.5 * (self.x0[hits] + self.x1[hits])
        cy = 0.5 * (self.y0[hits] + self.y1[hits])
        d2 = (cx - wx) ** 2 + (cy - wy) ** 2
        return int(hits[int(np.argmin(d2))])

    def slot_detail(self, slot_idx):
        """Build structured status and issue statistics dictionary for one selected slot."""
        if slot_idx is None or not (0 <= slot_idx < self.count):
            return None
        pkg_id, meas_pkg, quad, r_i, c_i, qr_i, qc_i, is_ref = self.slot_meta[slot_idx]
        x0 = float(self.x0[slot_idx])
        y0 = float(self.y0[slot_idx])
        x1 = float(self.x1[slot_idx])
        y1 = float(self.y1[slot_idx])
        w = x1 - x0
        h = y1 - y0
        cx = 0.5 * (x0 + x1)
        cy = 0.5 * (y0 + y1)
        has_meas = bool(self.has_measurement[slot_idx])
        seq = int(self.seqs[slot_idx])
        status_code = int(self.status[slot_idx])

        badge_map = {
            STATUS_UNMEASURED: ('无量测·原图', '#64748b'),
            STATUS_PENDING: ('未处理', '#3b82f6'),
            STATUS_RUNNING: ('正在处理', '#0284c7'),
            STATUS_PASS: ('PASS', '#16a34a'),
            STATUS_ERROR: ('ERROR', '#d97706'),
            STATUS_FAIL: ('FAIL', '#dc2626'),
        }
        badge_text, badge_color = badge_map.get(status_code, ('未知', '#64748b'))

        detail = dict(
            slot=int(slot_idx),
            package_id=pkg_id,
            measured_package=meas_pkg,
            seq=seq,
            has_measurement=has_meas,
            status_code=status_code,
            badge_text=badge_text,
            badge_color=badge_color,
            quadrant=quad,
            row=r_i,
            col=c_i,
            quad_row=qr_i,
            quad_col=qc_i,
            is_pkg_ref=bool(is_ref),
            origin_um=(x0, y0),
            center_um=(cx, cy),
            size_um=(w, h),
            cell='',
            raw_state='unmeasured' if not has_meas else 'pending',
            state_label='无量测数据（输出共享原始封装 Cell）' if not has_meas else '未处理（待计算）',
            drc_count=0,
            connection_failure_count=0,
            failed_packages=0,
            error_rectangles=0,
            error2_rectangles=0,
            bad_ports=0,
            bad_edges=0,
            total_issues=0,
            ws_text='',
            ws_spec1_filled=False,
            ws_gate_violation=False,
            is_layer_backend=False,
            extra_lines=[],
        )

        if has_meas and seq > 0 and self.db_path and Path(self.db_path).is_file():
            try:
                conn = self._ro_db
                own = False
                if conn is None:
                    conn = sqlite3.connect(Path(self.db_path).as_uri() + '?mode=ro', uri=True, timeout=0.05)
                    own = True
                try:
                    row = conn.execute(
                        "select package, cell, state, coalesce(result, task, '') from packages where seq=?",
                        (seq,),
                    ).fetchone()
                finally:
                    if own:
                        conn.close()
                if row is not None:
                    db_pkg, cell_name, raw_state, raw_res = row
                    detail['measured_package'] = str(db_pkg or meas_pkg)
                    detail['cell'] = str(cell_name or '')
                    detail['raw_state'] = str(raw_state or 'pending')
                    detail['state_label'] = _STATE_CN.get(detail['raw_state'], detail['raw_state'])
                    live_code, receipt = classify_package_status(raw_state, raw_res)
                    detail['status_code'] = live_code
                    detail['badge_text'], detail['badge_color'] = badge_map.get(live_code, ('未知', '#64748b'))
                    if isinstance(receipt, dict):
                        if 'error_reason' in receipt and len(receipt) == 1:
                            detail['failed_packages'] = 1
                            detail['total_issues'] = 1
                            detail['extra_lines'].append(f'异常：{receipt["error_reason"][:80]}')
                        else:
                            spec1 = bool(receipt.get('ws_spec1_filled'))
                            ws_viol = bool(receipt.get('ws_gate_violation'))
                            detail['ws_spec1_filled'] = spec1
                            detail['ws_gate_violation'] = ws_viol
                            if spec1:
                                detail['badge_text'] = '超规格1·原图'
                            mw = receipt.get('min_width_um')
                            ms = receipt.get('min_spacing_um')
                            if mw is not None or ms is not None:
                                detail['ws_text'] = f'{format_ws_pair(mw, ms)} μm'
                            if 'feasible' in receipt and 'bad_ports' in receipt:
                                detail['is_layer_backend'] = True
                                bad_ports = int(receipt.get('bad_ports', 0) or 0)
                                bad_edges = int(receipt.get('bad_edges', 0) or 0)
                                detail['bad_ports'] = bad_ports
                                detail['bad_edges'] = bad_edges
                                detail['failed_packages'] = 0 if receipt.get('feasible') else 1
                                detail['error_rectangles'] = int(receipt.get('error_rectangles', 0) or 0)
                                detail['error2_rectangles'] = int(receipt.get('error2_rectangles', 0) or 0)
                                detail['total_issues'] = bad_ports + bad_edges + int(ws_viol or spec1)
                                min_ov = receipt.get('min_actual_um')
                                min_ed = receipt.get('min_edge_um')
                                if min_ov is not None and min_ed is not None:
                                    detail['extra_lines'].append(
                                        f'最小 overlap：{float(min_ov):.3f} μm · 边距：{float(min_ed):.3f} μm'
                                    )
                            else:
                                drc = int(receipt.get('drc_count', 0) or 0)
                                conn_fail = int(receipt.get('connection_failure_count', 0) or 0)
                                fail_pkgs = int(receipt.get('failed_packages', 0) or 0)
                                err2 = int(receipt.get('error2_rectangles', 0) or 0)
                                err_all = int(receipt.get('error_rectangles', 0) or 0)
                                detail['drc_count'] = drc
                                detail['connection_failure_count'] = conn_fail
                                detail['failed_packages'] = fail_pkgs
                                detail['error_rectangles'] = max(0, err_all - err2)
                                detail['error2_rectangles'] = err2
                                detail['total_issues'] = drc + conn_fail + int(ws_viol or spec1)
                                if receipt.get('use_nominal'):
                                    detail['extra_lines'].append('策略：原图直出（共享名义封装 Cell）')
                                elif receipt.get('skip_drc'):
                                    detail['extra_lines'].append('策略：已按阈值跳过普通 DRC')
                            if spec1:
                                detail['extra_lines'].append('已抛弃重构结果并填充共享原始图形 Cell')
                            elif ws_viol:
                                detail['extra_lines'].append('线宽/线距超出卡控阈值（计入 ERROR）')
            except (OSError, ValueError, sqlite3.Error):
                pass
        return detail


def _fill_rect_spans(buf, x0s, y0s, x1s, y1s, rgba):
    """Fill half-open integer boxes ``[y0:y1, x0:x1)`` in ``buf`` with ``rgba``.

    Splits large/outlier boxes (>8 px on either axis) onto direct NumPy slices so a
    single huge box never turns dense 50k small-box scatter into a slow nested loop.
    """
    count = x0s.size
    if count == 0:
        return
    col = np.array(rgba, dtype=np.uint8)
    bw = x1s - x0s
    bh = y1s - y0s
    if count <= 512:
        for x0, y0, x1, y1 in zip(x0s.tolist(), y0s.tolist(), x1s.tolist(), y1s.tolist()):
            buf[y0:y1, x0:x1] = col
        return
    small = (bw <= 8) & (bh <= 8)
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


def _stroke_rect_spans(buf, x0s, y0s, x1s, y1s, rgba):
    """Stroke 1-px perimeter of half-open integer boxes ``[y0:y1, x0:x1)`` without filling interiors."""
    count = x0s.size
    if count == 0:
        return
    col = np.array(rgba, dtype=np.uint8)
    bw = x1s - x0s
    bh = y1s - y0s
    if count <= 512:
        for x0, y0, x1, y1 in zip(x0s.tolist(), y0s.tolist(), x1s.tolist(), y1s.tolist()):
            buf[y0, x0:x1] = col
            buf[y1 - 1, x0:x1] = col
            buf[y0:y1, x0] = col
            buf[y0:y1, x1 - 1] = col
        return
    small = (bw <= 16) & (bh <= 16)
    if not np.all(small):
        large = ~small
        for x0, y0, x1, y1 in zip(x0s[large].tolist(), y0s[large].tolist(), x1s[large].tolist(), y1s[large].tolist()):
            buf[y0, x0:x1] = col
            buf[y1 - 1, x0:x1] = col
            buf[y0:y1, x0] = col
            buf[y0:y1, x1 - 1] = col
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


def _rasterize_dense_overview(pr, sx0, sy0, sx1, sy1, st_vis, dpr=1.0):
    """Color-faithful vectorized RGBA rasterizer for zoomed-out views (<6 physical px per box).

    Uses half-open physical pixel spans so adjacent packages never overwrite each other's
    interiors, transparent background so axes/grid stay visible beneath packages, vivid
    status colors without dark-blue border obliteration at small zooms, and strict severity
    Z-order: UNMEASURED < PENDING < PASS < RUNNING < ERROR < FAIL.
    """
    dpr_f = max(1.0, float(dpr or 1.0))
    pw = max(1, int(math.ceil(pr.width() * dpr_f)))
    ph = max(1, int(math.ceil(pr.height() * dpr_f)))
    left = float(pr.left())
    top = float(pr.top())
    buf = np.zeros((ph, pw, 4), dtype=np.uint8)

    fx0 = (sx0 - left) * dpr_f
    fy0 = (sy0 - top) * dpr_f
    fx1 = (sx1 - left) * dpr_f
    fy1 = (sy1 - top) * dpr_f

    ix0 = np.floor(fx0 + 1e-6).astype(np.int32)
    iy0 = np.floor(fy0 + 1e-6).astype(np.int32)
    ix1 = np.floor(fx1 + 1e-6).astype(np.int32)
    iy1 = np.floor(fy1 + 1e-6).astype(np.int32)

    # Sub-pixel boxes (<1 px wide or tall) map cleanly to their exact center pixel.
    sub_w = ix1 <= ix0
    if np.any(sub_w):
        cx = np.floor(0.5 * (fx0[sub_w] + fx1[sub_w])).astype(np.int32)
        ix0[sub_w] = cx
        ix1[sub_w] = cx + 1
    sub_h = iy1 <= iy0
    if np.any(sub_h):
        cy = np.floor(0.5 * (fy0[sub_h] + fy1[sub_h])).astype(np.int32)
        iy0[sub_h] = cy
        iy1[sub_h] = cy + 1

    ix0 = np.clip(ix0, 0, pw)
    ix1 = np.clip(ix1, 0, pw)
    iy0 = np.clip(iy0, 0, ph)
    iy1 = np.clip(iy1, 0, ph)

    # Strict ascending severity Z-order:
    # (status_code, pure_fill_rgba, harmonized_edge_rgba_for_3to5px, unmeasured_hollow_outline)
    # Harmonized edge hues keep package grid structure legible at 3-5 px WITHOUT shifting green/amber/red
    # into dark blue (which used to cover 64%-89% of box pixels at small zoom!).
    palette = (
        (STATUS_UNMEASURED, (203, 213, 225, 255), (148, 163, 184, 255), True),
        (STATUS_PENDING, (147, 197, 253, 255), (59, 130, 246, 255), False),
        (STATUS_PASS, (34, 197, 94, 255), (22, 163, 74, 255), False),
        (STATUS_RUNNING, (2, 132, 199, 255), (3, 105, 161, 255), False),
        (STATUS_ERROR, (245, 158, 11, 255), (217, 119, 6, 255), False),
        (STATUS_FAIL, (239, 68, 68, 255), (220, 38, 38, 255), False),
    )
    valid_all = (ix0 < ix1) & (iy0 < iy1)
    for code, fill_rgba, edge_rgba, hollow_when_medium in palette:
        sub = np.flatnonzero(valid_all & (st_vis == code))
        if sub.size == 0:
            continue
        x0s = ix0[sub]
        y0s = iy0[sub]
        x1s = ix1[sub]
        y1s = iy1[sub]
        bw = x1s - x0s
        bh = y1s - y0s
        has_interior = (bw >= 3) & (bh >= 3)
        tiny = ~has_interior

        if np.any(tiny):
            # 1-2 px boxes: 100% pure vivid fill color, zero border obliteration.
            _fill_rect_spans(buf, x0s[tiny], y0s[tiny], x1s[tiny], y1s[tiny], fill_rgba)

        if np.any(has_interior):
            mx0 = x0s[has_interior]
            my0 = y0s[has_interior]
            mx1 = x1s[has_interior]
            my1 = y1s[has_interior]
            if hollow_when_medium:
                # Unmeasured boxes >= 3 px: crisp hollow perimeter only (no interior fill).
                _stroke_rect_spans(buf, mx0, my0, mx1, my1, edge_rgba)
            else:
                # Measured boxes 3-5 px: harmonized grid edge + vivid status fill interior.
                _fill_rect_spans(buf, mx0, my0, mx1, my1, edge_rgba)
                _fill_rect_spans(buf, mx0 + 1, my0 + 1, mx1 - 1, my1 - 1, fill_rgba)

    fmt = getattr(QtGui.QImage, 'Format', QtGui.QImage).Format_RGBA8888
    img = QtGui.QImage(buf.data, pw, ph, pw * 4, fmt).copy()
    if dpr_f != 1.0:
        img.setDevicePixelRatio(dpr_f)
    return img


class LiveMapCanvas(W.QWidget):
    """High-performance interactive 2D panel canvas with XY axes, zoom/pan, and top-right HUD."""

    hoverChanged = QtCore.pyqtSignal(str)
    selectionChanged = QtCore.pyqtSignal(object)

    MARGIN_LEFT = 72
    MARGIN_BOTTOM = 42
    MARGIN_TOP = 16
    MARGIN_RIGHT = 18

    def __init__(self, model, parent=None):
        super().__init__(parent)
        self.model = model
        self.setMouseTracking(True)
        self.setFocusPolicy(getattr(QtCore.Qt, 'FocusPolicy', QtCore.Qt).StrongFocus)
        self.setMinimumSize(320, 200)

        self._scale = 1.0  # pixels per µm
        self._center_x = 0.0
        self._center_y = 0.0
        self._view_initialized = False
        self._has_user_view = False

        self._pixmap_cache = None
        self._pixmap_key = None

        self._dragging = False
        self._drag_moved = False
        self._drag_start_pos = None
        self._drag_start_center = None
        self._drag_offset = (0.0, 0.0)

        self._selected_idx = None
        self._selected_detail = None

    def plot_rect(self):
        w = max(40, self.width() - self.MARGIN_LEFT - self.MARGIN_RIGHT)
        h = max(40, self.height() - self.MARGIN_TOP - self.MARGIN_BOTTOM)
        return QtCore.QRectF(self.MARGIN_LEFT, self.MARGIN_TOP, w, h)

    def fit_to_panel(self):
        pr = self.plot_rect()
        x0, y0, x1, y1 = self.model.bounds
        span_x = max(1.0, x1 - x0)
        span_y = max(1.0, y1 - y0)
        self._center_x = 0.5 * (x0 + x1)
        self._center_y = 0.5 * (y0 + y1)
        pad = 0.92
        self._scale = max(1e-7, min((pr.width() * pad) / span_x, (pr.height() * pad) / span_y))
        self._view_initialized = True
        self._has_user_view = False
        self._drag_offset = (0.0, 0.0)
        self._invalidate_cache()
        self.update()

    def _world_to_screen(self, wx, wy, pr=None):
        if pr is None:
            pr = self.plot_rect()
        sx = pr.center().x() + (wx - self._center_x) * self._scale
        sy = pr.center().y() - (wy - self._center_y) * self._scale
        return sx, sy

    def _screen_to_world(self, sx, sy, pr=None):
        if pr is None:
            pr = self.plot_rect()
        wx = self._center_x + (sx - pr.center().x()) / self._scale
        wy = self._center_y - (sy - pr.center().y()) / self._scale
        return wx, wy

    def _invalidate_cache(self):
        self._pixmap_cache = None
        self._pixmap_key = None

    def release_memory(self):
        """Release cached pixmap and selection state when the viewer window is closed."""
        self._pixmap_cache = None
        self._pixmap_key = None
        self._selected_idx = None
        self._selected_detail = None
        self._view_initialized = False
        self._has_user_view = False
        self._dragging = False
        self._drag_moved = False
        self._drag_offset = (0.0, 0.0)

    def refresh_view(self, *, refit=False, geom_changed=False):
        if geom_changed:
            if self._selected_idx is not None or self._selected_detail is not None:
                self._selected_idx = None
                self._selected_detail = None
                self.selectionChanged.emit(None)
            self._has_user_view = False
        if refit or geom_changed or not self._view_initialized:
            self.fit_to_panel()
        if self._selected_idx is not None:
            if self._selected_idx >= self.model.count:
                self._selected_idx = None
                self._selected_detail = None
                self.selectionChanged.emit(None)
            else:
                self._selected_detail = self.model.slot_detail(self._selected_idx)
        self._invalidate_cache()
        self.update()

    def select_slot(self, idx):
        if idx is None or not (0 <= idx < self.model.count):
            self._selected_idx = None
            self._selected_detail = None
        else:
            self._selected_idx = int(idx)
            self._selected_detail = self.model.slot_detail(self._selected_idx)
        self.selectionChanged.emit(self._selected_detail)
        self.update()

    def selected_detail(self):
        return self._selected_detail

    def selected_info_lines(self):
        """Format clean human-readable HUD lines for the currently selected package."""
        d = self._selected_detail
        if d is None:
            return []
        lines = []
        title_id = d['measured_package'] or d['package_id']
        if d['measured_package'] and d['package_id'] and d['measured_package'] != d['package_id']:
            lines.append(f'封装：{title_id}（理论位 {d["package_id"]}）')
        else:
            lines.append(f'封装：{title_id}')
        loc_parts = []
        if d['quadrant']:
            loc_parts.append(f'Q{d["quadrant"]}')
        if d['row'] >= 0 and d['col'] >= 0:
            loc_parts.append(f'行列({d["row"]},{d["col"]})')
        if d['quad_row'] >= 0 and d['quad_col'] >= 0:
            loc_parts.append(f'区内({d["quad_row"]},{d["quad_col"]})')
        if d['is_pkg_ref']:
            loc_parts.append('PKG_REF')
        if loc_parts:
            lines.append('位置：' + ' · '.join(loc_parts))
        cx, cy = d['center_um']
        ox, oy = d['origin_um']
        w, h = d['size_um']
        lines.append(f'中心：({cx / 1000.0:.3f}, {cy / 1000.0:.3f}) mm')
        lines.append(f'原点：({ox:.1f}, {oy:.1f}) μm · {w:.0f}×{h:.0f}')
        lines.append(f'量测：{"有量测数据" if d["has_measurement"] else "无量测数据"}')
        lines.append(f'状态：{d["state_label"]}')
        if d['has_measurement']:
            if d['cell']:
                lines.append(f'Cell：{d["cell"]}')
            if d['status_code'] in (STATUS_PASS, STATUS_ERROR, STATUS_FAIL):
                lines.append(f'问题总数：{d["total_issues"]} 项')
                if d['is_layer_backend']:
                    lines.append(f'孔口未达标：{d["bad_ports"]} 处 · 边距未达标：{d["bad_edges"]} 处')
                    if d['error_rectangles'] or d['error2_rectangles']:
                        lines.append(f'ERROR 框：{d["error_rectangles"]} · ERROR2 框：{d["error2_rectangles"]}')
                else:
                    lines.append(f'DRC：{d["drc_count"]} 项 · 连接失败：{d["connection_failure_count"]} 项 · FAIL：{d["failed_packages"]}')
                    lines.append(f'ERROR 框：{d["error_rectangles"]} · ERROR2 框：{d["error2_rectangles"]}')
                if d['ws_text']:
                    lines.append(f'最窄 W/S：{d["ws_text"]}')
            for extra in d['extra_lines']:
                lines.append(extra)
        else:
            lines.append('问题总数：0 项')
            lines.append('输出：摆放共享原始封装 Cell（G_ORIGINAL）')
        return lines

    def _current_dpr(self):
        return max(1.0, float(self.devicePixelRatioF()) if hasattr(self, 'devicePixelRatioF') else 1.0)

    def _render_base_pixmap(self):
        w = max(1, self.width())
        h = max(1, self.height())
        dpr = self._current_dpr()
        pm = QtGui.QPixmap(max(1, int(round(w * dpr))), max(1, int(round(h * dpr))))
        if dpr != 1.0:
            pm.setDevicePixelRatio(dpr)
        pm.fill(QtGui.QColor(COLOR_CANVAS_BG))
        painter = QtGui.QPainter(pm)
        pr = self.plot_rect()

        painter.fillRect(pr, QtGui.QColor('#ffffff'))

        vx0, vy1 = self._screen_to_world(pr.left(), pr.top(), pr)
        vx1, vy0 = self._screen_to_world(pr.right(), pr.bottom(), pr)

        self._paint_axes_and_grid(painter, pr, vx0, vy0, vx1, vy1)

        painter.save()
        painter.setClipRect(pr)
        m = self.model
        if m.count > 0:
            vis = np.flatnonzero((m.x1 >= vx0) & (m.x0 <= vx1) & (m.y1 >= vy0) & (m.y0 <= vy1))
            if vis.size > 0:
                pcx = pr.center().x()
                pcy = pr.center().y()
                sc = self._scale
                sx0 = pcx + (m.x0[vis] - self._center_x) * sc
                sx1 = pcx + (m.x1[vis] - self._center_x) * sc
                sy0 = pcy - (m.y1[vis] - self._center_y) * sc
                sy1 = pcy - (m.y0[vis] - self._center_y) * sc
                st_vis = m.status[vis]

                # Adaptive 3-tier zoom rendering so colors stay 100% vivid at ANY zoom and panel size:
                # - Tier 1 (<6 physical px median min-dim): pixel-exact RGBA rasterizer
                #   without dark-blue border obliteration, in strict severity Z-order (handles
                #   mixed/outlier box sizes seamlessly via hybrid slice + scatter).
                # - Tier 2 (6..12 physical px): crisp thin-border vector QPainter (0.75px cosmetic pen)
                #   with soft underpaint for hatch states so fills stay vivid.
                # - Tier 3 (>=12 physical px): full high-detail vector QPainter.
                raw_w = sx1 - sx0
                raw_h = sy1 - sy0
                phys_med_min = min(float(np.median(raw_w)), float(np.median(raw_h))) * dpr
                if phys_med_min < 6.0:
                    overview_img = _rasterize_dense_overview(pr, sx0, sy0, sx1, sy1, st_vis, dpr=dpr)
                    painter.drawImage(QtCore.QPointF(pr.left(), pr.top()), overview_img)
                else:
                    sw = np.maximum(1.5, raw_w)
                    sh = np.maximum(1.5, raw_h)
                    thin_mode = phys_med_min < 12.0
                    # Consistent ascending severity Z-order: UNMEASURED < PENDING < PASS < RUNNING < ERROR < FAIL
                    if thin_mode:
                        draw_order = (
                            (STATUS_UNMEASURED, COLOR_BORDER_UNMEASURED, 0.75, None),
                            (STATUS_PENDING, COLOR_BORDER_MEASURED, 0.75, '#dbeafe'),
                            (STATUS_PASS, COLOR_BORDER_MEASURED, 0.75, None),
                            (STATUS_RUNNING, COLOR_BORDER_MEASURED, 0.85, '#e0f2fe'),
                            (STATUS_ERROR, COLOR_BORDER_MEASURED, 0.85, None),
                            (STATUS_FAIL, COLOR_BORDER_MEASURED, 0.9, None),
                        )
                    else:
                        draw_order = (
                            (STATUS_UNMEASURED, COLOR_BORDER_UNMEASURED, 1.0, None),
                            (STATUS_PENDING, COLOR_BORDER_MEASURED, 1.15, '#dbeafe'),
                            (STATUS_PASS, COLOR_BORDER_MEASURED, 1.1, None),
                            (STATUS_RUNNING, COLOR_BORDER_MEASURED, 1.35, '#e0f2fe'),
                            (STATUS_ERROR, COLOR_BORDER_MEASURED, 1.25, None),
                            (STATUS_FAIL, COLOR_BORDER_MEASURED, 1.35, None),
                        )
                    for code, border_hex, pen_w, soft_bg_hex in draw_order:
                        sub = np.flatnonzero(st_vis == code)
                        if sub.size == 0:
                            continue
                        xs = sx0[sub].tolist()
                        ys = sy0[sub].tolist()
                        ws = sw[sub].tolist()
                        hs = sh[sub].tolist()
                        rects = [QtCore.QRectF(x, y, rw, rh) for x, y, rw, rh in zip(xs, ys, ws, hs)]
                        if soft_bg_hex:
                            painter.setPen(getattr(QtCore.Qt, 'PenStyle', QtCore.Qt).NoPen)
                            painter.setBrush(QtGui.QBrush(QtGui.QColor(soft_bg_hex)))
                            painter.drawRects(rects)
                        pen = QtGui.QPen(QtGui.QColor(border_hex), pen_w)
                        pen.setCosmetic(True)
                        painter.setPen(pen)
                        painter.setBrush(_brush_for_status(code))
                        painter.drawRects(rects)
        else:
            painter.setPen(QtGui.QColor('#64748b'))
            align_c = getattr(QtCore.Qt, 'AlignmentFlag', QtCore.Qt).AlignCenter
            empty_msg = (
                self.model.last_error
                if self.model.last_error
                else '暂无可显示的封装坐标\n请先选择芯片理论位置坐标 Excel 或创建任务'
            )
            painter.drawText(pr, align_c, empty_msg)
        painter.restore()

        painter.setPen(QtGui.QPen(QtGui.QColor('#cbd5e1'), 1.0))
        painter.setBrush(getattr(QtCore.Qt, 'BrushStyle', QtCore.Qt).NoBrush)
        painter.drawRect(pr)
        painter.end()
        return pm

    def _paint_axes_and_grid(self, painter, pr, vx0, vy0, vx1, vy1):
        span_x = max(1e-6, vx1 - vx0)
        span_y = max(1e-6, vy1 - vy0)
        use_mm = max(span_x, span_y) >= 2000.0
        unit_scale = 1000.0 if use_mm else 1.0
        unit_label = 'mm' if use_mm else 'μm'

        step_x_disp = _nice_step(span_x / unit_scale, max(3, int(pr.width() // 110)))
        step_y_disp = _nice_step(span_y / unit_scale, max(3, int(pr.height() // 75)))
        step_x = step_x_disp * unit_scale
        step_y = step_y_disp * unit_scale

        painter.save()
        painter.setClipRect(pr)
        pen_style = getattr(QtCore.Qt, 'PenStyle', QtCore.Qt)
        grid_pen = QtGui.QPen(QtGui.QColor(COLOR_GRID), 1.0, pen_style.DotLine)
        painter.setPen(grid_pen)

        x_start = math.ceil(vx0 / step_x) * step_x
        x_ticks = []
        v = x_start
        guard = 0
        while v <= vx1 + step_x * 1e-6 and guard < 60:
            sx, _ = self._world_to_screen(v, vy0, pr)
            if pr.left() <= sx <= pr.right():
                painter.drawLine(QtCore.QPointF(sx, pr.top()), QtCore.QPointF(sx, pr.bottom()))
                x_ticks.append((sx, v / unit_scale))
            v += step_x
            guard += 1

        y_start = math.ceil(vy0 / step_y) * step_y
        y_ticks = []
        v = y_start
        guard = 0
        while v <= vy1 + step_y * 1e-6 and guard < 60:
            _, sy = self._world_to_screen(vx0, v, pr)
            if pr.top() <= sy <= pr.bottom():
                painter.drawLine(QtCore.QPointF(pr.left(), sy), QtCore.QPointF(pr.right(), sy))
                y_ticks.append((sy, v / unit_scale))
            v += step_y
            guard += 1

        origin_pen = QtGui.QPen(QtGui.QColor('#94a3b8'), 1.0, pen_style.DashLine)
        painter.setPen(origin_pen)
        ox_s, oy_s = self._world_to_screen(0.0, 0.0, pr)
        if pr.left() <= ox_s <= pr.right():
            painter.drawLine(QtCore.QPointF(ox_s, pr.top()), QtCore.QPointF(ox_s, pr.bottom()))
        if pr.top() <= oy_s <= pr.bottom():
            painter.drawLine(QtCore.QPointF(pr.left(), oy_s), QtCore.QPointF(pr.right(), oy_s))
        painter.restore()

        axis_pen = QtGui.QPen(QtGui.QColor(COLOR_AXIS), 1.4)
        painter.setPen(axis_pen)
        painter.drawLine(QtCore.QPointF(pr.left(), pr.bottom()), QtCore.QPointF(pr.right() + 6, pr.bottom()))
        painter.drawLine(QtCore.QPointF(pr.left(), pr.bottom()), QtCore.QPointF(pr.left(), pr.top() - 6))
        painter.setBrush(QtGui.QBrush(QtGui.QColor(COLOR_AXIS)))
        x_arrow = QtGui.QPolygonF([
            QtCore.QPointF(pr.right() + 8, pr.bottom()),
            QtCore.QPointF(pr.right() + 1, pr.bottom() - 3.5),
            QtCore.QPointF(pr.right() + 1, pr.bottom() + 3.5),
        ])
        y_arrow = QtGui.QPolygonF([
            QtCore.QPointF(pr.left(), pr.top() - 8),
            QtCore.QPointF(pr.left() - 3.5, pr.top() - 1),
            QtCore.QPointF(pr.left() + 3.5, pr.top() - 1),
        ])
        painter.drawPolygon(x_arrow)
        painter.drawPolygon(y_arrow)

        font = QtGui.QFont(painter.font())
        font.setPointSize(8)
        painter.setFont(font)
        align = getattr(QtCore.Qt, 'AlignmentFlag', QtCore.Qt)
        for sx, val in x_ticks:
            painter.drawLine(QtCore.QPointF(sx, pr.bottom()), QtCore.QPointF(sx, pr.bottom() + 4))
            label_rect = QtCore.QRectF(sx - 36, pr.bottom() + 5, 72, 16)
            painter.drawText(label_rect, align.AlignHCenter | align.AlignTop, _format_tick(val, step_x_disp))

        for sy, val in y_ticks:
            painter.drawLine(QtCore.QPointF(pr.left() - 4, sy), QtCore.QPointF(pr.left(), sy))
            label_rect = QtCore.QRectF(2, sy - 8, pr.left() - 9, 16)
            painter.drawText(label_rect, align.AlignRight | align.AlignVCenter, _format_tick(val, step_y_disp))

        title_font = QtGui.QFont(font)
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.drawText(
            QtCore.QRectF(pr.left(), pr.bottom() + 21, pr.width(), 18),
            align.AlignHCenter | align.AlignTop,
            f'X ({unit_label}) →',
        )
        painter.drawText(
            QtCore.QRectF(4, 1, self.MARGIN_LEFT + 32, 16),
            align.AlignLeft | align.AlignVCenter,
            f'↑ Y ({unit_label})',
        )

    def _paint_selection_and_hud(self, painter):
        if self._selected_idx is None or self._selected_detail is None or self._selected_idx >= self.model.count:
            return
        pr = self.plot_rect()
        idx = self._selected_idx
        sx0, sy0 = self._world_to_screen(float(self.model.x0[idx]), float(self.model.y1[idx]), pr)
        sx1, sy1 = self._world_to_screen(float(self.model.x1[idx]), float(self.model.y0[idx]), pr)
        rw = max(5.0, sx1 - sx0)
        rh = max(5.0, sy1 - sy0)
        cx = 0.5 * (sx0 + sx1) + self._drag_offset[0]
        cy = 0.5 * (sy0 + sy1) + self._drag_offset[1]
        sel_rect = QtCore.QRectF(cx - 0.5 * rw, cy - 0.5 * rh, rw, rh)

        painter.save()
        painter.setClipRect(pr)
        painter.setBrush(getattr(QtCore.Qt, 'BrushStyle', QtCore.Qt).NoBrush)
        painter.setPen(QtGui.QPen(QtGui.QColor(COLOR_SELECTED_OUTER), 3.2))
        painter.drawRect(sel_rect.adjusted(-1.5, -1.5, 1.5, 1.5))
        painter.setPen(QtGui.QPen(QtGui.QColor(COLOR_SELECTED_INNER), 1.6))
        painter.drawRect(sel_rect)
        painter.restore()

        lines = self.selected_info_lines()
        if not lines:
            return
        d = self._selected_detail
        hint = getattr(QtGui.QPainter, 'RenderHint', QtGui.QPainter).Antialiasing
        painter.save()
        painter.setRenderHint(hint, True)

        body_font = QtGui.QFont(painter.font())
        body_font.setPointSize(9)
        body_font.setBold(False)
        title_font = QtGui.QFont(body_font)
        title_font.setBold(True)
        fm_body = QtGui.QFontMetrics(body_font)
        fm_title = QtGui.QFontMetrics(title_font)

        badge_text = d['badge_text']
        badge_w = fm_title.horizontalAdvance(badge_text) + 16
        header_w = fm_title.horizontalAdvance(lines[0]) + badge_w + 18
        body_w = max((fm_body.horizontalAdvance(ln) for ln in lines[1:]), default=0)
        pad_x, pad_y = 12, 10
        line_h = max(17, fm_body.height() + 3)
        card_w = min(max(240, max(header_w, body_w) + 2 * pad_x), max(240, pr.width() - 24))
        card_h = pad_y * 2 + line_h * len(lines) + 8

        card_x = pr.right() - card_w - 10
        card_y = pr.top() + 10
        card_rect = QtCore.QRectF(card_x, card_y, card_w, card_h)

        painter.setBrush(QtGui.QBrush(QtGui.QColor(15, 23, 42, 224)))
        painter.setPen(QtGui.QPen(QtGui.QColor('#475569'), 1.2))
        painter.drawRoundedRect(card_rect, 8.0, 8.0)

        align = getattr(QtCore.Qt, 'AlignmentFlag', QtCore.Qt)
        y_cur = card_y + pad_y
        painter.setFont(title_font)
        painter.setPen(QtGui.QColor('#f8fafc'))
        title_rect = QtCore.QRectF(card_x + pad_x, y_cur, card_w - 2 * pad_x - badge_w - 8, line_h)
        painter.drawText(title_rect, align.AlignLeft | align.AlignVCenter, lines[0])

        pill_rect = QtCore.QRectF(card_rect.right() - pad_x - badge_w, y_cur + 1, badge_w, line_h - 2)
        painter.setBrush(QtGui.QBrush(QtGui.QColor(d['badge_color'])))
        painter.setPen(getattr(QtCore.Qt, 'PenStyle', QtCore.Qt).NoPen)
        painter.drawRoundedRect(pill_rect, 4.0, 4.0)
        painter.setPen(QtGui.QColor('#ffffff'))
        painter.drawText(pill_rect, align.AlignCenter, badge_text)

        y_cur += line_h + 3
        painter.setPen(QtGui.QPen(QtGui.QColor('#334155'), 1.0))
        painter.drawLine(QtCore.QPointF(card_x + pad_x, y_cur), QtCore.QPointF(card_rect.right() - pad_x, y_cur))
        y_cur += 5

        painter.setFont(body_font)
        for ln in lines[1:]:
            if ln.startswith('问题总数：') and d.get('total_issues', 0) > 0:
                painter.setPen(QtGui.QColor('#fbbf24'))
            elif ln.startswith('异常：'):
                painter.setPen(QtGui.QColor('#f87171'))
            else:
                painter.setPen(QtGui.QColor('#e2e8f0'))
            row_rect = QtCore.QRectF(card_x + pad_x, y_cur, card_w - 2 * pad_x, line_h)
            painter.drawText(row_rect, align.AlignLeft | align.AlignVCenter, ln)
            y_cur += line_h

        painter.restore()

    def paintEvent(self, _event):
        if not self._view_initialized:
            self.fit_to_panel()
        key = (
            self.width(),
            self.height(),
            round(self._current_dpr(), 2),
            round(self._scale, 10),
            round(self._center_x, 4),
            round(self._center_y, 4),
            self.model._revision,
        )
        if self._pixmap_cache is None or (not self._drag_moved and self._pixmap_key != key):
            self._pixmap_cache = self._render_base_pixmap()
            self._pixmap_key = key

        painter = QtGui.QPainter(self)
        if self._drag_moved and self._drag_offset != (0.0, 0.0):
            # Smooth 60 FPS pan preview by blitting cached pixmap shifted inside plot_rect.
            painter.drawPixmap(0, 0, self._pixmap_cache)
            pr = self.plot_rect()
            dx, dy = self._drag_offset
            painter.save()
            painter.setClipRect(pr)
            painter.fillRect(pr, QtGui.QColor('#ffffff'))
            painter.drawPixmap(QtCore.QPointF(dx, dy), self._pixmap_cache)
            painter.restore()
            painter.setPen(QtGui.QPen(QtGui.QColor('#cbd5e1'), 1.0))
            painter.setBrush(getattr(QtCore.Qt, 'BrushStyle', QtCore.Qt).NoBrush)
            painter.drawRect(pr)
        else:
            painter.drawPixmap(0, 0, self._pixmap_cache)
        self._paint_selection_and_hud(painter)
        painter.end()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._invalidate_cache()
        if not self._has_user_view and self.width() > 80 and self.height() > 80:
            self.fit_to_panel()

    @staticmethod
    def _event_pos(event):
        return event.position() if hasattr(event, 'position') else QtCore.QPointF(event.pos())

    def wheelEvent(self, event):
        pr = self.plot_rect()
        pos = self._event_pos(event)
        if not pr.contains(pos):
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 1.22 if delta > 0 else (1.0 / 1.22)
        wx_before, wy_before = self._screen_to_world(pos.x(), pos.y(), pr)
        new_scale = max(1e-7, min(50.0, self._scale * factor))
        self._scale = new_scale
        self._center_x = wx_before - (pos.x() - pr.center().x()) / self._scale
        self._center_y = wy_before + (pos.y() - pr.center().y()) / self._scale
        self._has_user_view = True
        self._invalidate_cache()
        self.update()
        event.accept()

    def mousePressEvent(self, event):
        mb = getattr(QtCore.Qt, 'MouseButton', QtCore.Qt)
        if event.button() in (mb.LeftButton, mb.MiddleButton):
            self._dragging = True
            self._drag_moved = False
            self._drag_start_pos = self._event_pos(event)
            self._drag_start_center = (self._center_x, self._center_y)
            self._drag_offset = (0.0, 0.0)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        pos = self._event_pos(event)
        pr = self.plot_rect()
        if self._dragging and self._drag_start_pos is not None:
            dx = pos.x() - self._drag_start_pos.x()
            dy = pos.y() - self._drag_start_pos.y()
            if abs(dx) > 4 or abs(dy) > 4:
                self._drag_moved = True
            if self._drag_moved:
                self._drag_offset = (dx, dy)
                self._has_user_view = True
                self.update()
                event.accept()
                return
        if pr.contains(pos):
            wx, wy = self._screen_to_world(pos.x(), pos.y(), pr)
            disp_x = 0.0 if abs(wx) < 5e-4 else wx
            disp_y = 0.0 if abs(wy) < 5e-4 else wy
            hit = self.model.hit_test(wx, wy)
            if hit is not None:
                pkg_id, meas_pkg = self.model.slot_meta[hit][0], self.model.slot_meta[hit][1]
                label = meas_pkg or pkg_id
                self.hoverChanged.emit(f'指针：X={disp_x:.3f} μm, Y={disp_y:.3f} μm · 封装：{label}')
            else:
                self.hoverChanged.emit(f'指针：X={disp_x:.3f} μm, Y={disp_y:.3f} μm')
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        mb = getattr(QtCore.Qt, 'MouseButton', QtCore.Qt)
        if self._dragging and event.button() in (mb.LeftButton, mb.MiddleButton):
            was_click = (event.button() == mb.LeftButton) and (not self._drag_moved)
            was_drag = self._drag_moved
            dx, dy = self._drag_offset
            start_center = self._drag_start_center
            self._dragging = False
            self._drag_moved = False
            self._drag_start_pos = None
            self._drag_offset = (0.0, 0.0)
            if was_drag and start_center is not None:
                self._center_x = start_center[0] - dx / self._scale
                self._center_y = start_center[1] + dy / self._scale
                self._invalidate_cache()
                self.update()
            elif was_click:
                pos = self._event_pos(event)
                pr = self.plot_rect()
                if pr.contains(pos):
                    wx, wy = self._screen_to_world(pos.x(), pos.y(), pr)
                    hit = self.model.hit_test(wx, wy)
                    self.select_slot(hit)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        mb = getattr(QtCore.Qt, 'MouseButton', QtCore.Qt)
        if event.button() == mb.LeftButton:
            pos = self._event_pos(event)
            pr = self.plot_rect()
            if pr.contains(pos):
                wx, wy = self._screen_to_world(pos.x(), pos.y(), pr)
                if self.model.hit_test(wx, wy) is None:
                    self.fit_to_panel()
                    event.accept()
                    return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        key_enum = getattr(QtCore.Qt, 'Key', QtCore.Qt)
        mod_enum = getattr(QtCore.Qt, 'KeyboardModifier', QtCore.Qt)
        mods = event.modifiers()
        no_ctrl_alt = not bool(mods & (mod_enum.ControlModifier | mod_enum.AltModifier | mod_enum.MetaModifier))
        if event.key() == key_enum.Key_Escape:
            if self._selected_idx is not None:
                self.select_slot(None)
                event.accept()
                return
            event.ignore()
            return
        if event.key() == key_enum.Key_F and no_ctrl_alt:
            self.fit_to_panel()
            event.accept()
            return
        super().keyPressEvent(event)


def titlebar_controls_visible_on_screens(
    frame_rect: tuple[int, int, int, int],
    avail_rects: list[tuple[int, int, int, int]],
    *,
    min_inset: int = 40,
    top_sample_y: int = 8,
) -> bool:
    """Return True iff the window titlebar grab area & top-right Close button lie inside actual screen work areas.

    Handles arbitrary multi-monitor layouts accurately:
    - Stacked monitors (Mon2 above Mon1 with negative Y): dragging upward onto Mon2 keeps controls
      inside Mon2's availableGeometry(), so normal upward dragging is never fought.
    - L-shaped monitors: catches a Close button pushed into unreachable bounding-box dead space.
    - Windows 10/11 Aero Snap (~7-8 px invisible left/right/bottom DWM border): inset control points
      stay inside the monitor work area with ``fy >= ay``, so Aero Snap is never disturbed.
    """
    if not avail_rects:
        return True
    fx, fy, fw, fh = (int(v) for v in frame_rect)
    if fw <= 0 or fh <= 0:
        return True
    inset = min(int(min_inset), max(8, fw // 4))
    probe_y = fy + int(top_sample_y)
    left_pt = (fx + inset, probe_y)
    right_pt = (fx + fw - inset, probe_y)

    def _point_reachable(px: int, py: int) -> bool:
        for ax, ay, aw, ah in avail_rects:
            if aw <= 0 or ah <= 0:
                continue
            if ax <= px < (ax + aw) and ay <= py < (ay + ah - 16) and fy >= ay:
                return True
        return False

    return _point_reachable(*left_pt) and _point_reachable(*right_pt)


def compute_clamped_window_geometry(
    frame_rect: tuple[int, int, int, int],
    geom_rect: tuple[int, int, int, int],
    avail_rect: tuple[int, int, int, int],
    *,
    min_client_w: int = 460,
    min_client_h: int = 340,
    est_frame_margins: tuple[int, int, int, int] = (0, 0, 0, 0),
    is_maximized: bool = False,
    allow_shrink: bool = True,
) -> dict:
    """Compute a safe target (resize, move) keeping titlebar & close buttons inside ``avail_rect``.

    Pure-Python helper operating on ``(x, y, w, h)`` integer tuples:
    - Guarantees the window frame top ``fy >= avail_y`` and right edge ``fx + fw <= avail_x + avail_w``
      so OS Minimize / Maximize / Close buttons can never be pushed off-screen.
    - Leaves a healthy maximized or Windows 10/11 Aero-Snapped window untouched (accounting for
      Windows' invisible ~7-8 px left/right/bottom resize border), and intervenes whenever the
      top titlebar or visible right/left/bottom bounds fall outside ``avail_rect``.
    """
    fx, fy, fw, fh = (int(v) for v in frame_rect)
    gx, gy, gw, gh = (int(v) for v in geom_rect)
    ax, ay, aw, ah = (int(v) for v in avail_rect)
    if aw <= 0 or ah <= 0:
        return dict(changed=False, unmaximize=False, resize=None, move=None)

    est_l, est_t, est_r, est_b = (max(0, int(v)) for v in est_frame_margins)
    m_left = min(64, max(est_l, gx - fx))
    m_top = min(120, max(est_t, gy - fy))
    m_right = min(64, max(est_r, (fx + fw) - (gx + gw)))
    m_bottom = min(64, max(est_b, (fy + fh) - (gy + gh)))

    if is_maximized:
        # Healthy maximized windows on Windows 10/11 have an invisible ~8 px outer resize frame
        # above avail.top() while their client area starts below the visible titlebar (gy >= ay).
        titlebar_clipped = (gy < ay) or (fy < ay - 24)
        right_clipped = (gx + gw) > (ax + aw + 24)
        if not titlebar_clipped and not right_clipped:
            return dict(changed=False, unmaximize=False, resize=None, move=None)
        max_cw = max(120, aw - m_left - m_right)
        max_ch = max(120, ah - m_top - m_bottom)
        eff_min_w = min(int(min_client_w), max_cw)
        eff_min_h = min(int(min_client_h), max_ch)
        new_cw = max(eff_min_w, min(int(aw * 0.90) - m_left - m_right, max_cw))
        new_ch = max(eff_min_h, min(int(ah * 0.88) - m_top - m_bottom, max_ch))
        new_fw = new_cw + m_left + m_right
        new_fh = new_ch + m_top + m_bottom
        new_fx = ax + max(0, (aw - new_fw) // 2)
        new_fy = ay + max(0, (ah - new_fh) // 2)
        return dict(changed=True, unmaximize=True, resize=(new_cw, new_ch), move=(new_fx, new_fy))

    # Preserve healthy live windows (including Windows 10/11 Aero Snap with ~7-8 px invisible side/bottom DWM borders)
    # whenever the top titlebar and visible client rectangle already sit completely inside avail_rect.
    if est_frame_margins == (0, 0, 0, 0):
        if fy >= ay and gx >= ax and (gx + gw) <= (ax + aw) and (gy + gh) <= (ay + ah):
            return dict(changed=False, unmaximize=False, resize=None, move=None)

    max_cw = max(120, aw - m_left - m_right)
    max_ch = max(120, ah - m_top - m_bottom)
    eff_min_w = min(int(min_client_w), max_cw)
    eff_min_h = min(int(min_client_h), max_ch)

    new_cw = max(eff_min_w, min(gw, max_cw)) if allow_shrink else gw
    new_ch = max(eff_min_h, min(gh, max_ch)) if allow_shrink else gh
    new_fw = new_cw + m_left + m_right
    new_fh = new_ch + m_top + m_bottom

    # Clamp right/bottom first, then top/left last so top titlebar and right close buttons always win.
    max_fx = max(ax, ax + aw - new_fw)
    new_fx = max(ax, min(fx, max_fx))
    max_fy = max(ay, ay + ah - new_fh)
    new_fy = max(ay, min(fy, max_fy))

    need_resize = (new_cw != gw) or (new_ch != gh)
    need_move = (new_fx != fx) or (new_fy != fy)
    return dict(
        changed=bool(need_resize or need_move),
        unmaximize=False,
        resize=(new_cw, new_ch) if need_resize else None,
        move=(new_fx, new_fy) if need_move else None,
    )


class LiveMapWindow(W.QDialog):
    """Non-modal real-time panel map popup window opened from the Task Run tab."""

    _MIN_CLIENT_W = 460
    _MIN_CLIENT_H = 340

    def __init__(self, source_provider, parent=None, *, active_event=None, owner=None):
        super().__init__(parent)
        self._source_provider = source_provider
        self._active_event = active_event
        owner_obj = owner if owner is not None else parent
        self._owner_ref = weakref.ref(owner_obj) if owner_obj is not None else None
        self._clamping_geometry = False
        self._screen_signals_connected = False
        self._connected_screens = []
        self.model = PanelMapModel()

        flags = getattr(QtCore.Qt, 'WindowType', QtCore.Qt)
        self.setWindowFlags(
            flags.Window
            | flags.WindowTitleHint
            | flags.WindowSystemMenuHint
            | flags.WindowMinimizeButtonHint
            | flags.WindowMaximizeButtonHint
            | flags.WindowCloseButtonHint
        )
        self.setWindowTitle('实时Map显示 · 大板理论封装与计算状态')
        self.setMinimumSize(self._MIN_CLIENT_W, self._MIN_CLIENT_H)

        sp_enum = getattr(W.QSizePolicy, 'Policy', W.QSizePolicy)

        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        top_bar = W.QHBoxLayout()
        top_bar.setSpacing(6)
        self.fit_button = W.QPushButton('适应整版')
        self.fit_button.setToolTip('适应整版视图（快捷键：F）')
        self.refresh_button = W.QPushButton('手动刷新')
        self.clear_selection_button = W.QPushButton('清除选中')
        self.summary_label = W.QLabel('正在载入大板坐标…')
        self.summary_label.setStyleSheet('QLabel { color: #1e293b; font-weight: bold; }')
        self.summary_label.setSizePolicy(sp_enum.Ignored, sp_enum.Preferred)
        self.summary_label.setMinimumWidth(0)
        self.minimize_button = W.QPushButton('最小化')
        self.minimize_button.setToolTip('最小化实时Map窗口（即使外部全屏遮挡标题栏也可一键最小化）')
        self.close_window_button = W.QPushButton('关闭')
        self.close_window_button.setToolTip('关闭实时Map窗口（快捷键：Ctrl+W）')
        self.close_window_button.setStyleSheet(
            'QPushButton { color: #991b1b; font-weight: bold; padding: 3px 10px; }'
        )
        for _btn in (
            self.fit_button,
            self.refresh_button,
            self.clear_selection_button,
            self.minimize_button,
            self.close_window_button,
        ):
            _btn.setAutoDefault(False)
            _btn.setDefault(False)
        top_bar.addWidget(self.fit_button)
        top_bar.addWidget(self.refresh_button)
        top_bar.addWidget(self.clear_selection_button)
        top_bar.addSpacing(8)
        top_bar.addWidget(self.summary_label, 1)
        top_bar.addSpacing(8)
        top_bar.addWidget(self.minimize_button)
        top_bar.addWidget(self.close_window_button)
        layout.addLayout(top_bar)

        legend_frame = W.QFrame()
        legend_frame.setStyleSheet(
            'QFrame { background: #f1f5f9; border: 1px solid #cbd5e1; border-radius: 5px; }'
        )
        legend_layout = W.QGridLayout(legend_frame)
        legend_layout.setContentsMargins(10, 4, 10, 4)
        legend_layout.setHorizontalSpacing(14)
        legend_layout.setVerticalSpacing(3)
        legend_items = (
            (COLOR_BORDER_UNMEASURED, STATUS_UNMEASURED, '无量测理论位（仅边框·填原图）'),
            (COLOR_BORDER_MEASURED, STATUS_PENDING, '有量测·未处理（蓝框+斜纹）'),
            (COLOR_BORDER_MEASURED, STATUS_RUNNING, '正在处理（蓝框+交叉网格）'),
            (COLOR_BORDER_MEASURED, STATUS_PASS, '已完成 PASS（绿实心）'),
            (COLOR_BORDER_MEASURED, STATUS_ERROR, '已完成 ERROR（橙实心）'),
            (COLOR_BORDER_MEASURED, STATUS_FAIL, '已完成 FAIL（红实心）'),
        )
        for idx, (border_hex, status_code, caption) in enumerate(legend_items):
            cell_widget = W.QWidget(legend_frame)
            cell_widget.setStyleSheet('QWidget { background: transparent; border: none; }')
            pair = W.QHBoxLayout(cell_widget)
            pair.setContentsMargins(0, 0, 0, 0)
            pair.setSpacing(4)
            pair.addWidget(_LegendSwatch(border_hex, status_code, cell_widget))
            lbl = W.QLabel(caption, cell_widget)
            lbl.setStyleSheet('QLabel { color: #334155; font-size: 11px; border: none; background: transparent; }')
            pair.addWidget(lbl)
            legend_layout.addWidget(cell_widget, idx // 3, idx % 3)
        legend_layout.setColumnStretch(3, 1)
        layout.addWidget(legend_frame)

        self.canvas = LiveMapCanvas(self.model, self)
        layout.addWidget(self.canvas, 1)

        bottom_bar = W.QHBoxLayout()
        self.hover_label = W.QLabel('操作提示：滚轮缩放 · 左键/中键拖拽平移 · 单击封装查看右上角状态与问题统计 · 按 F 适应整版 · Ctrl+W 关闭')
        self.hover_label.setStyleSheet('QLabel { color: #475569; font-size: 11px; }')
        self.hover_label.setSizePolicy(sp_enum.Ignored, sp_enum.Preferred)
        self.hover_label.setMinimumWidth(0)
        self.source_label = W.QLabel('')
        self.source_label.setStyleSheet('QLabel { color: #64748b; font-size: 11px; }')
        self.source_label.setSizePolicy(sp_enum.Ignored, sp_enum.Preferred)
        self.source_label.setMinimumWidth(0)
        self.source_label.setMaximumWidth(280)
        bottom_bar.addWidget(self.hover_label, 2)
        bottom_bar.addWidget(self.source_label, 1)
        layout.addLayout(bottom_bar)

        self.fit_button.clicked.connect(self.canvas.fit_to_panel)
        self.refresh_button.clicked.connect(lambda: self.refresh_now(force=True))
        self.clear_selection_button.clicked.connect(lambda: self.canvas.select_slot(None))
        self.minimize_button.clicked.connect(self.showMinimized)
        self.close_window_button.clicked.connect(self.close)
        self.canvas.hoverChanged.connect(self._set_hover_text)

        # Window-wide 'F' (fit) and 'Ctrl+W' (close) shortcuts regardless of child widget focus.
        shortcut_cls = getattr(QtGui, 'QShortcut', None) or getattr(W, 'QShortcut', None)
        if shortcut_cls is not None:
            ctx = getattr(QtCore.Qt, 'ShortcutContext', QtCore.Qt).WindowShortcut
            self._fit_shortcut = shortcut_cls(QtGui.QKeySequence('F'), self)
            self._fit_shortcut.setContext(ctx)
            self._fit_shortcut.activated.connect(self.canvas.fit_to_panel)
            self._fit_shortcut_shift = shortcut_cls(QtGui.QKeySequence('Shift+F'), self)
            self._fit_shortcut_shift.setContext(ctx)
            self._fit_shortcut_shift.activated.connect(self.canvas.fit_to_panel)
            self._close_shortcut = shortcut_cls(QtGui.QKeySequence('Ctrl+W'), self)
            self._close_shortcut.setContext(ctx)
            self._close_shortcut.activated.connect(self.close)

        self._poll_timer = QtCore.QTimer(self)
        self._poll_timer.setInterval(600)
        self._poll_timer.timeout.connect(self._on_timer)

        self._clamp_timer = QtCore.QTimer(self)
        self._clamp_timer.setSingleShot(True)
        self._clamp_timer.timeout.connect(self._run_deferred_clamp)

        self._post_show_clamp_timer = QtCore.QTimer(self)
        self._post_show_clamp_timer.setSingleShot(True)
        self._post_show_clamp_timer.timeout.connect(self._run_deferred_clamp)

        self._apply_initial_geometry()
        self._connect_screen_signals()

    def _set_hover_text(self, text: str):
        self.hover_label.setText(text)
        self.hover_label.setToolTip(text)

    def _target_screen(self):
        """Select the QScreen containing this window (or owner window before first show, or primaryScreen)."""
        gui_app = getattr(QtGui, 'QGuiApplication', None)
        screens = list(gui_app.screens()) if gui_app is not None else []
        if self.isVisible() and screens:
            fr = self.frameGeometry()
            if fr.isValid() and fr.width() > 0 and fr.height() > 0:
                center = fr.center()
                for sc in screens:
                    if sc.geometry().contains(center):
                        return sc
                best_sc = None
                best_area = 0
                for sc in screens:
                    inter = sc.geometry().intersected(fr)
                    if inter.isValid():
                        area = inter.width() * inter.height()
                        if area > best_area:
                            best_area = area
                            best_sc = sc
                if best_sc is not None:
                    return best_sc
        else:
            # Before first show(), QDialog.screen() defaults to primaryScreen(); prefer owner's monitor first.
            owner = self._owner_ref() if self._owner_ref is not None else None
            if owner is not None:
                try:
                    sc = owner.screen()
                    if sc is not None:
                        return sc
                except Exception:
                    pass
        try:
            sc = self.screen()
            if sc is not None:
                return sc
        except Exception:
            pass
        owner = self._owner_ref() if self._owner_ref is not None else None
        if owner is not None:
            try:
                sc = owner.screen()
                if sc is not None:
                    return sc
            except Exception:
                pass
        if gui_app is not None:
            return gui_app.primaryScreen()
        return None

    @staticmethod
    def _all_screen_available_rects() -> list[tuple[int, int, int, int]]:
        gui_app = getattr(QtGui, 'QGuiApplication', None)
        screens = list(gui_app.screens()) if gui_app is not None else []
        rects: list[tuple[int, int, int, int]] = []
        for sc in screens:
            try:
                ag = sc.availableGeometry()
            except Exception:
                continue
            if ag.isValid() and ag.width() > 0 and ag.height() > 0:
                rects.append((ag.x(), ag.y(), ag.width(), ag.height()))
        return rects

    def _apply_initial_geometry(self):
        sc = self._target_screen()
        avail = sc.availableGeometry() if sc is not None else QtCore.QRect()
        if avail.isValid() and avail.width() > 0 and avail.height() > 0:
            est_w_margin = 16
            est_h_margin = 48
            max_cw = max(200, avail.width() - est_w_margin)
            max_ch = max(200, avail.height() - est_h_margin)
            init_w = min(1080, max(min(self._MIN_CLIENT_W, max_cw), int(avail.width() * 0.90) - est_w_margin))
            init_h = min(760, max(min(self._MIN_CLIENT_H, max_ch), int(avail.height() * 0.88) - est_h_margin))
            init_w = min(init_w, max_cw)
            init_h = min(init_h, max_ch)
            self.resize(init_w, init_h)
            pos_x = avail.x() + max(0, (avail.width() - (init_w + est_w_margin)) // 2)
            pos_y = avail.y() + max(0, (avail.height() - (init_h + est_h_margin)) // 2)
            self.move(pos_x, pos_y)
        else:
            self.resize(1080, 760)

    def _connect_screen_signals(self):
        if self._screen_signals_connected:
            return
        gui_app = getattr(QtGui, 'QGuiApplication', None)
        app = gui_app.instance() if gui_app is not None else None
        if app is None:
            return
        self._screen_signals_connected = True
        for sig_name in ('screenAdded', 'screenRemoved', 'primaryScreenChanged'):
            sig = getattr(app, sig_name, None)
            if sig is not None:
                try:
                    sig.connect(self._on_screens_changed)
                except Exception:
                    pass
        self._bind_current_screens()

    def _bind_current_screens(self):
        gui_app = getattr(QtGui, 'QGuiApplication', None)
        screens = list(gui_app.screens()) if gui_app is not None else []
        live_ids = {id(s) for s in screens}
        # Prune stale/removed QScreen entries (checking identity without dereferencing deleted C++ wrappers).
        self._connected_screens = [s for s in self._connected_screens if id(s) in live_ids]
        connected_ids = {id(s) for s in self._connected_screens}
        for sc in screens:
            if id(sc) in connected_ids:
                continue
            try:
                sig = getattr(sc, 'availableGeometryChanged', None)
                if sig is not None:
                    sig.connect(self._on_screen_available_changed)
                    self._connected_screens.append(sc)
                    connected_ids.add(id(sc))
            except Exception:
                pass

    def _disconnect_screen_signals(self):
        if not self._screen_signals_connected:
            self._connected_screens.clear()
            return
        self._screen_signals_connected = False
        try:
            gui_app = getattr(QtGui, 'QGuiApplication', None)
            app = gui_app.instance() if gui_app is not None else None
            if app is not None:
                for sig_name in ('screenAdded', 'screenRemoved', 'primaryScreenChanged'):
                    try:
                        sig = getattr(app, sig_name, None)
                        if sig is not None:
                            sig.disconnect(self._on_screens_changed)
                    except Exception:
                        pass
            for sc in list(self._connected_screens):
                try:
                    sig = getattr(sc, 'availableGeometryChanged', None)
                    if sig is not None:
                        sig.disconnect(self._on_screen_available_changed)
                except Exception:
                    pass
        finally:
            self._connected_screens.clear()

    def _on_screens_changed(self, *_args):
        self._bind_current_screens()
        if self.isVisible() and not self.isMinimized():
            self._schedule_screen_clamp(40)

    def _on_screen_available_changed(self, *_args):
        if self.isVisible() and not self.isMinimized():
            self._schedule_screen_clamp(40)

    def _schedule_screen_clamp(self, delay_ms: int = 0):
        if self._clamping_geometry or self.isMinimized():
            return
        self._clamp_timer.start(max(0, int(delay_ms)))

    def _run_deferred_clamp(self):
        if not self.isVisible() or self.isMinimized():
            return
        try:
            mb_enum = getattr(QtCore.Qt, 'MouseButton', QtCore.Qt)
            if W.QApplication.mouseButtons() != mb_enum.NoButton:
                self._clamp_timer.start(120)
                return
        except Exception:
            pass
        self.ensure_on_screen(shrink_if_needed=True)

    def ensure_on_screen(self, *, shrink_if_needed: bool = True, avail_override=None) -> bool:
        """Clamp window size and position inside the target screen's availableGeometry().

        Guarantees the OS titlebar (Minimize / Maximize / Close buttons) is never pushed above
        the top of the screen or off the right edge, even after external fullscreen preemption
        or DPI/resolution changes. Returns True iff window geometry/state was adjusted.
        """
        if self._clamping_geometry or self.isMinimized():
            return False
        if avail_override is not None:
            avail = avail_override
        else:
            sc = self._target_screen()
            avail = sc.availableGeometry() if sc is not None else QtCore.QRect()
        if not avail.isValid() or avail.width() <= 0 or avail.height() <= 0:
            return False

        exited_special_state = False
        self._clamping_geometry = True
        try:
            changed_any = False
            if self.isFullScreen():
                self.showNormal()
                changed_any = True
                exited_special_state = True

            is_max = bool(self.isMaximized())
            fr = self.frameGeometry()
            gm = self.geometry()
            est_margins = (0, 0, 0, 0) if (self.isVisible() and (gm.y() - fr.y()) > 0) else (
                (0, 0, 0, 0) if avail_override is not None else (8, 36, 8, 8)
            )
            plan = compute_clamped_window_geometry(
                (fr.x(), fr.y(), fr.width(), fr.height()),
                (gm.x(), gm.y(), gm.width(), gm.height()),
                (avail.x(), avail.y(), avail.width(), avail.height()),
                min_client_w=self._MIN_CLIENT_W,
                min_client_h=self._MIN_CLIENT_H,
                est_frame_margins=est_margins,
                is_maximized=is_max,
                allow_shrink=bool(shrink_if_needed),
            )
            if not plan['changed']:
                return changed_any

            if plan['unmaximize']:
                self.showNormal()
                changed_any = True
                exited_special_state = True

            if shrink_if_needed and plan['resize'] is not None:
                new_w, new_h = plan['resize']
                # Cap minimumSize temporarily if screen is smaller than default minimum.
                if new_w < self.minimumWidth() or new_h < self.minimumHeight():
                    self.setMinimumSize(min(self.minimumWidth(), new_w), min(self.minimumHeight(), new_h))
                self.resize(new_w, new_h)
                changed_any = True

            if plan['move'] is not None:
                new_x, new_y = plan['move']
                self.move(new_x, new_y)
                changed_any = True

            return changed_any
        finally:
            self._clamping_geometry = False
            if exited_special_state and self.isVisible() and not self.isMinimized():
                self._schedule_screen_clamp(40)

    def _update_summary_text(self):
        m = self.model
        c = m.counts
        if m.count == 0:
            if m.last_error:
                self.summary_label.setText(m.last_error)
                self.summary_label.setToolTip(m.last_error)
                self.summary_label.setStyleSheet('QLabel { color: #b91c1c; font-weight: bold; }')
            else:
                text = '未检测到理论坐标或已导入封装'
                self.summary_label.setText(text)
                self.summary_label.setToolTip(text)
                self.summary_label.setStyleSheet('QLabel { color: #1e293b; font-weight: bold; }')
            self.source_label.setText('')
            self.source_label.setToolTip('')
            return
        head = f'理论总数 {m.theory_count}' if m.has_theory else f'已导入 {m.count}'
        warn_suffix = f' · 警告：{m.last_error}' if m.last_error else ''
        summary_text = (
            f'{head} · 有量测 {m.measured_count} · 无量测(原图) {m.unmeasured_count} | '
            f'未处理 {c[STATUS_PENDING]} · 处理中 {c[STATUS_RUNNING]} · '
            f'PASS {c[STATUS_PASS]} · ERROR {c[STATUS_ERROR]} · FAIL {c[STATUS_FAIL]}{warn_suffix}'
        )
        self.summary_label.setStyleSheet('QLabel { color: #1e293b; font-weight: bold; }')
        self.summary_label.setText(summary_text)
        self.summary_label.setToolTip(summary_text)
        self.source_label.setText(m.source_label)
        self.source_label.setToolTip(m.source_label)

    def refresh_now(self, *, force=False, refit=False):
        try:
            db_path, tc_path = self._source_provider()
            geom_changed, status_changed = self.model.sync(db_path, tc_path, force=force)
        except Exception as exc:
            self.model.last_error = f'地图刷新异常：{exc}'
            geom_changed, status_changed = False, False
        self._update_summary_text()
        if geom_changed or status_changed or refit:
            self.canvas.refresh_view(refit=refit or geom_changed, geom_changed=geom_changed)
        return geom_changed, status_changed

    def _set_active(self, active: bool):
        evt = self._active_event
        if evt is not None:
            if active:
                evt.set()
            else:
                evt.clear()

    def is_actively_viewing(self) -> bool:
        return bool(self.isVisible() and not self.isMinimized())

    def _on_timer(self):
        if not self.is_actively_viewing():
            return
        self.refresh_now(force=False)

    def showEvent(self, event):
        super().showEvent(event)
        self._connect_screen_signals()
        if self.isMinimized():
            self._set_active(False)
            self._poll_timer.stop()
            return
        self.ensure_on_screen(shrink_if_needed=True)
        # Re-check after native OS/DWM window frame & DPI scaling settle.
        self._schedule_screen_clamp(0)
        self._post_show_clamp_timer.start(120)
        self._set_active(True)
        self.refresh_now(force=False)
        if not self._poll_timer.isActive():
            self._poll_timer.start()

    def moveEvent(self, event):
        super().moveEvent(event)
        if self._clamping_geometry or not self.isVisible() or self.isMinimized():
            return
        sc = self._target_screen()
        avail = sc.availableGeometry() if sc is not None else QtCore.QRect()
        if not avail.isValid():
            return
        fr = self.frameGeometry()
        gm = self.geometry()
        if self.isMaximized():
            if gm.top() < avail.top() or fr.top() < avail.top() - 24 or (gm.x() + gm.width()) > (avail.x() + avail.width() + 24):
                self._schedule_screen_clamp(60)
            return
        avail_rects = self._all_screen_available_rects() or [(avail.x(), avail.y(), avail.width(), avail.height())]
        if not titlebar_controls_visible_on_screens((fr.x(), fr.y(), fr.width(), fr.height()), avail_rects):
            self._schedule_screen_clamp(90)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._clamping_geometry or not self.isVisible() or self.isMinimized() or self.isMaximized():
            return
        sc = self._target_screen()
        avail = sc.availableGeometry() if sc is not None else QtCore.QRect()
        if not avail.isValid():
            return
        fr = self.frameGeometry()
        gm = self.geometry()
        top_margin = max(0, gm.top() - fr.top())
        avail_rects = self._all_screen_available_rects() or [(avail.x(), avail.y(), avail.width(), avail.height())]
        if (
            not titlebar_controls_visible_on_screens((fr.x(), fr.y(), fr.width(), fr.height()), avail_rects)
            or (gm.height() + top_margin) > avail.height()
            or gm.width() > avail.width()
        ):
            self._schedule_screen_clamp(90)

    def event(self, ev):
        ev_type = getattr(QtCore.QEvent, 'Type', QtCore.QEvent)
        t = ev.type()
        if t in (ev_type.WindowActivate, ev_type.ApplicationActivate):
            if self.isVisible() and not self.isMinimized():
                self._schedule_screen_clamp(0)
        return super().event(ev)

    def changeEvent(self, event):
        super().changeEvent(event)
        ev_type = getattr(QtCore.QEvent, 'Type', QtCore.QEvent)
        if event.type() == ev_type.WindowStateChange:
            if self.isMinimized():
                self._poll_timer.stop()
                self._clamp_timer.stop()
                self._post_show_clamp_timer.stop()
                self._set_active(False)
                self.model.close()
            elif self.isVisible():
                self._schedule_screen_clamp(0)
                self._set_active(True)
                self.refresh_now(force=False)
                if not self._poll_timer.isActive():
                    self._poll_timer.start()

    def hideEvent(self, event):
        self._poll_timer.stop()
        self._clamp_timer.stop()
        self._post_show_clamp_timer.stop()
        self._set_active(False)
        self.model.close()
        super().hideEvent(event)

    def _release_on_close(self):
        self._poll_timer.stop()
        self._clamp_timer.stop()
        self._post_show_clamp_timer.stop()
        try:
            self._disconnect_screen_signals()
        except Exception:
            pass
        self._set_active(False)
        self.model.release_memory()
        self.canvas.release_memory()

    def reject(self):
        # Ensure pressing Escape runs the exact same memory/timer cleanup as clicking Close.
        self._release_on_close()
        super().reject()

    def closeEvent(self, event):
        self._release_on_close()
        super().closeEvent(event)
