"""Tests for V167: Overall engineering-content progress bar & strict lazy computation for optional UI."""
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from die_shift_studio.qt_compat import QtCore, QtWidgets as W
from RealDataAnalyse.excel import import_files
from RealDataAnalyse.gui import ProgressBar, Window
from RealDataAnalyse.headless import EXIT_OK, _compute_percent, run_cli
from RealDataAnalyse.live_map import LiveMapWindow
from RealDataAnalyse.progress_model import (
    format_progress_percent,
    overall_progress_percent,
    overall_progress_units,
    parse_stage_tag,
)
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, dumps
from tests.test_v164 import (
    _FakeShiftTransport,
    _make_sample_project,
    _write_legacy_measurement_xlsx,
    _write_pkg_coords_xlsx,
)


class TestV167OverallEngineeringProgress(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def test_5712_package_multi_segment_no_jump_and_package_dominates_bar(self):
        """On a 5,712-package 12-segment panel, segment 1 seal must NOT jump to 80%, and batch dominates >90%."""
        total = 5712
        seg_size = 512
        win = Window()
        try:
            win.progress.begin()
            win.progress.package_status(0, total, False)
            history = []

            def emit(msg):
                win.log(msg)
                history.append(win.progress.value())

            # Stage 1 & 2 preparation (~0%..1%)
            emit(dict(phase=True, stage_index=1, stage_total=8, stage_fraction=0.5,
                      completed=0, sealed=0, total=total, text='[1/8] 核对配置与输入'))
            self.assertLessEqual(win.progress.value(), 100)
            emit(dict(phase=True, stage_index=2, stage_total=8, stage_fraction=1.0,
                      completed=0, sealed=0, total=total, text='[2/8] 排队与连接后端'))
            self.assertEqual(win.progress.value(), 100)

            sealed = 0
            completed = 0
            seg_no = 0
            while sealed < total:
                seg_no += 1
                batch_end = min(total, completed + seg_size)
                emit(dict(phase=True, stage_index=2, stage_total=8, stage_fraction=0.0,
                          completed=completed, sealed=sealed, total=total, text='[2/8] 排队与连接后端 · 核对工程'))
                emit(dict(phase=True, stage_index=3, stage_total=8, stage_fraction=0.0,
                          completed=completed, sealed=sealed, total=total, text=f'[3/8] 批量计算封装 · 批次 {seg_no}'))
                completed = batch_end
                emit(dict(package_count=True, current=completed, sealed=sealed, total=total,
                          published=False, stage='[3/8] 批量计算封装'))
                # Stage 4 segment seal — previously jumped straight from ~9% to 80% on segment 1!!
                emit(dict(phase=True, stage_index=4, stage_total=8, stage_fraction=0.0,
                          completed=completed, sealed=sealed, total=total,
                          text=f'[4/8] OAS 分段封存 · 封存第 {seg_no} 段'))
                if seg_no == 1:
                    # Segment 1 is 512/5712 (~9%) — bar MUST stay around 8-10%, NEVER jump to 80%!
                    self.assertLess(win.progress.value(), 1200,
                                    f'Segment 1 seal jumped bar too high: {win.progress.value()}')
                    self.assertGreater(win.progress.value(), 700)
                sealed = completed
                emit(dict(package_count=True, current=completed, sealed=sealed, total=total,
                          published=False, stage='[4/8] OAS 分段封存'))
                if seg_no == 6:
                    # Halfway (~3072/5712 = 53.8%) -> bar should be ~50%
                    self.assertTrue(4500 <= win.progress.value() <= 5500,
                                    f'Halfway progress unexpected: {win.progress.value()}')

            # After all 5,712 packages computed & sealed -> 93.0% (batch accounts for 92% of total!)
            self.assertEqual(win.progress.value(), 9300)

            # Audit #1 (P0): Unstaged advisory phase (e.g. GlobalRunQueue finalize lock wait) MUST NOT jump to 99%!
            emit(dict(phase=True, text='自动排队等待中 · 其他 RealDataAnalyse 实例正在整理或保存最终图纸，完成后将自动开始'))
            self.assertEqual(win.progress.value(), 9300)

            # Stages 5 -> 6 -> 7 -> 8 smoothly fill 93.0% -> 100%
            emit(dict(phase=True, stage_index=5, stage_total=8, stage_fraction=0.5,
                      completed=total, sealed=total, total=total, text='[5/8] 图形优化与过孔整理 · 6/12 段'))
            v5 = win.progress.value()
            emit(dict(phase=True, stage_index=6, stage_total=8, stage_fraction=0.5,
                      completed=total, sealed=total, total=total, text='[6/8] 合并最终 OAS 图纸'))
            v6 = win.progress.value()
            emit(dict(phase=True, stage_index=7, stage_total=8, stage_fraction=0.75,
                      completed=total, sealed=total, total=total, text='[7/8] 原子替换与缓存清理 · 良率报表'))
            v7 = win.progress.value()
            emit(dict(package_count=True, current=total, sealed=total, total=total,
                      published=True, stage='[8/8] 本轮任务完成'))
            v8 = win.progress.value()

            self.assertTrue(9300 < v5 < v6 < v7 < v8 == 10000, (v5, v6, v7, v8))
            # Strictly monotonic across the entire 5,712-package run!
            for prev, cur in zip(history, history[1:]):
                self.assertLessEqual(prev, cur, f'Progress moved backwards: {prev} -> {cur}')
        finally:
            win.close()

    def test_layer_compensation_6_stage_and_resume_progress(self):
        """6-stage LayerRunner gives 93% to batch compute; resume starts at sealed % and ignores file-check total."""
        # 6-stage LayerRunner: 50% packages -> 47.5% overall; 100% packages -> 94.0% overall
        u_half = overall_progress_units(stage_index=3, stage_total=6, completed=2500, total=5000)
        u_full = overall_progress_units(stage_index=3, stage_total=6, completed=5000, total=5000)
        u_s4 = overall_progress_units(stage_index=4, stage_total=6, stage_fraction=0.5, completed=5000, total=5000)
        u_s5 = overall_progress_units(stage_index=5, stage_total=6, stage_fraction=0.5, completed=5000, total=5000)
        self.assertEqual(u_half, 4750)
        self.assertEqual(u_full, 9400)
        self.assertTrue(u_half < u_full < u_s4 < u_s5 < 10000)

        # Resume scenario: 3000/5712 already sealed; Stage 1 file-check must NOT reset or jump to 93%
        win = Window()
        try:
            win.progress.begin()
            win.log(dict(
                package_count=True, current=3000, sealed=3000, total=5712, published=False,
                stage='[1/8] 核对配置与输入',
            ))
            resume_val = win.progress.value()
            self.assertTrue(4800 <= resume_val <= 5100, f'Expected ~49.3% on resume, got {resume_val}')
            # Stage 1 input file check (no 'completed' key) must preserve resume progress!
            win.log(dict(
                phase=True, stage_index=1, stage_total=8, stage_fraction=0.5,
                text='[1/8] 核对配置与输入 · 核对测量输入 1/2 · DIE1.xlsx',
            ))
            self.assertEqual(win.progress.value(), resume_val)
            # Label formats smooth 1-decimal percent
            lbl = win.progress.label(resume_val / 10000.0)
            self.assertIn(format_progress_percent(resume_val / 10000.0), lbl)
            self.assertEqual(format_progress_percent(0.0), '0%')
            self.assertEqual(format_progress_percent(1.0), '100%')
            self.assertEqual(format_progress_percent(0.468), '46.8%')
            self.assertEqual(parse_stage_tag('[3/8] 批量计算封装'), (3, 8))

            # Audit #7 (P2): ProgressBar.begin() resets value back to 0 even after a completed 100% run!
            win.progress.package_status(5712, 5712, True, stage='[8/8] 本轮任务完成')
            self.assertEqual(win.progress.value(), 10000)
            win.progress.begin()
            self.assertEqual(win.progress.value(), 0)
            win.progress.package_status(100, 5712, False, stage='[3/8] 批量计算封装', sealed=0)
            self.assertLess(win.progress.value(), 500)
        finally:
            win.close()

        # Headless _compute_percent uses the exact same overall engineering weighting (NOT equal 12.5%/stage!)
        self.assertEqual(_compute_percent(3, 8, 0.0, completed=2856, total=5712, sealed=2560), 47)
        self.assertEqual(_compute_percent(4, 8, 0.0, completed=512, total=5712, sealed=512), 9)
        self.assertEqual(overall_progress_percent(stage_index=3, stage_total=8, completed=5712, total=5712, sealed=5712), 93)
        # Audit #3 (P1): Resuming 100%-sealed DB at stage_index=1 must yield 93% (NOT 99% fallback!)
        self.assertEqual(overall_progress_units(stage_index=1, stage_total=8, completed=5712, total=5712, sealed=5712), 9300)
        self.assertEqual(overall_progress_units(stage_index=1, stage_total=8, completed=5000, total=5712, sealed=5000), 8153)


class TestV167LazyOptionalFeatures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def test_runner_skips_running_state_writes_unless_live_map_active(self):
        """Runner must NOT issue extra state='running' SQLite commits when track_running_state is off."""
        with tempfile.TemporaryDirectory(prefix='v167-lazy-runner-') as tmp:
            root = Path(tmp)
            proj_dir = root / 'Panel'
            proj_path, _, server_info = _make_sample_project(proj_dir)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
            excel_dir.mkdir(parents=True, exist_ok=True)
            m1 = excel_dir / 'DIE1.xlsx'
            m2 = excel_dir / 'DIE2.xlsx'
            _write_legacy_measurement_xlsx(m1, 1, [
                ('P1', 5.0, -2.0, 0.05, 0.0, 0.0),
                ('P2', -4.0, 3.0, -0.05, 2000.0, 0.0),
            ])
            _write_legacy_measurement_xlsx(m2, 2, [
                ('P1', 4.0, -1.0, 0.02, 0.0, 0.0),
                ('P2', -3.0, 2.0, -0.02, 2000.0, 0.0),
            ])

            # Case 1: Default track_running_state=False (LiveMap closed / headless) -> 0 'running' rows ever observed!
            db1 = proj_dir / 'RealDataAnalyse' / 'Tasks' / 't_off.sqlite'
            out1 = proj_dir / 'RealDataAnalyse' / 'Output' / 'out_off.oas'
            import_files([m1, m2], db1, 2, 1, threading.Event())
            seen_running_off = []

            class _SpyTransport(_FakeShiftTransport):
                def __init__(self, *a, check_db, bucket, **kw):
                    super().__init__(*a, **kw)
                    self._check_db = check_db
                    self._bucket = bucket

                def request(self, command, args=None, **kwargs):
                    if command == 'batch.submit':
                        with sqlite3.connect(self._check_db) as c:
                            cnt = c.execute("select count(*) from packages where state='running'").fetchone()[0]
                            self._bucket.append(cnt)
                    return super().request(command, args, **kwargs)

            spy_off = _SpyTransport(proj_path, server_info, check_db=db1, bucket=seen_running_off)
            res1 = Runner(
                db1, proj_dir / 'ep1.json', proj_path, out1,
                workers=1, transport=spy_off, create_cells=True, compress_output=False,
                track_running_state=False,
            ).run()
            self.assertEqual(res1['state'], 'completed')
            self.assertTrue(len(seen_running_off) >= 2)
            self.assertEqual(max(seen_running_off), 0, 'Runner wrote state=running even though LiveMap was off!')

            # Case 2: Active LiveMap event set -> Runner marks dispatched packages state='running'!
            db2 = proj_dir / 'RealDataAnalyse' / 'Tasks' / 't_on.sqlite'
            out2 = proj_dir / 'RealDataAnalyse' / 'Output' / 'out_on.oas'
            import_files([m1, m2], db2, 2, 1, threading.Event())
            seen_running_on = []
            live_evt = threading.Event()
            live_evt.set()
            spy_on = _SpyTransport(proj_path, server_info, check_db=db2, bucket=seen_running_on)
            res2 = Runner(
                db2, proj_dir / 'ep2.json', proj_path, out2,
                workers=1, transport=spy_on, create_cells=True, compress_output=False,
                track_running_state=live_evt,
            ).run()
            self.assertEqual(res2['state'], 'completed')
            self.assertGreater(max(seen_running_on), 0, 'Runner did not mark state=running when LiveMap was active!')

            # Case 3 (Audit #5): Opening LiveMap mid-run backfills already-dispatched in-flight packages!
            db3 = proj_dir / 'RealDataAnalyse' / 'Tasks' / 't_mid.sqlite'
            out3 = proj_dir / 'RealDataAnalyse' / 'Output' / 'out_mid.oas'
            import_files([m1, m2], db3, 2, 1, threading.Event())
            mid_evt = threading.Event()
            seen_before_open = []
            saw_backfilled_inflight = [False]
            sub_count = [0]

            class _MidOpenTransport(_FakeShiftTransport):
                def request(self, command, args=None, **kwargs):
                    if command == 'batch.submit':
                        sub_count[0] += 1
                        idx = sub_count[0]
                        if idx == 1:
                            # Dispatched while LiveMap is OFF -> 0 running rows, then user opens LiveMap!
                            with sqlite3.connect(db3) as c:
                                seen_before_open.append(c.execute("select count(*) from packages where state='running'").fetchone()[0])
                            mid_evt.set()
                        else:
                            # Package 2 was ALREADY dispatched in `pending` before LiveMap opened;
                            # wait briefly for the coordinator loop's rising-edge backfill to mark it 'running'.
                            import time
                            deadline = time.monotonic() + 2.0
                            while time.monotonic() < deadline:
                                with sqlite3.connect(db3) as c:
                                    cnt = c.execute("select count(*) from packages where state='running'").fetchone()[0]
                                if cnt > 0:
                                    saw_backfilled_inflight[0] = True
                                    break
                                time.sleep(0.05)
                    return super().request(command, args, **kwargs)

            spy_mid = _MidOpenTransport(proj_path, server_info)
            res3 = Runner(
                db3, proj_dir / 'ep3.json', proj_path, out3,
                workers=1, transport=spy_mid, create_cells=True, compress_output=False,
                track_running_state=mid_evt,
            ).run()
            self.assertEqual(res3['state'], 'completed')
            self.assertEqual(seen_before_open, [0])
            self.assertTrue(saw_backfilled_inflight[0], 'Coordinator did not backfill in-flight package on LiveMap open')

    def test_live_map_lazy_lifecycle_minimize_pause_and_close_memory_release(self):
        """LiveMapWindow must stay uncreated until clicked, pause on minimize, and free memory on close."""
        with tempfile.TemporaryDirectory(prefix='v167-livemap-lazy-') as tmp:
            root = Path(tmp)
            tc = root / 'panel_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc, [
                dict(package_id='PKG_1', package_x_um=0.0, package_y_um=0.0),
                dict(package_id='PKG_2', package_x_um=2000.0, package_y_um=0.0),
            ], die_count=2)

            # Main Window starts with LiveMap uncreated and inactive!
            main_win = Window()
            try:
                self.assertIsNone(main_win.live_map_window)
                self.assertFalse(main_win._live_map_active.is_set())

                active_evt = threading.Event()
                lm = LiveMapWindow(lambda: ('', str(tc)), active_event=active_evt)
                try:
                    # Before show(): timer inactive, active_event clear, model empty!
                    self.assertFalse(lm._poll_timer.isActive())
                    self.assertFalse(active_evt.is_set())
                    self.assertEqual(lm.model.count, 0)

                    # Show -> activates tracking, starts poll timer, loads panel
                    lm.show()
                    self.app.processEvents()
                    self.assertTrue(lm._poll_timer.isActive())
                    self.assertTrue(active_evt.is_set())
                    self.assertEqual(lm.model.count, 2)

                    # Simulate minimize via WindowStateChange -> stops timer & clears active_event!
                    ws_flag = getattr(QtCore.Qt, 'WindowState', QtCore.Qt).WindowMinimized
                    lm.setWindowState(lm.windowState() | ws_flag)
                    ev_type = getattr(QtCore.QEvent, 'Type', QtCore.QEvent).WindowStateChange
                    lm.changeEvent(QtCore.QEvent(ev_type))
                    self.app.processEvents()
                    self.assertFalse(lm._poll_timer.isActive())
                    self.assertFalse(active_evt.is_set())

                    # Restore -> restarts timer & sets active_event
                    lm.setWindowState(lm.windowState() & ~ws_flag)
                    lm.changeEvent(QtCore.QEvent(ev_type))
                    self.app.processEvents()
                    self.assertTrue(lm._poll_timer.isActive())
                    self.assertTrue(active_evt.is_set())

                    # Close -> stops timer, clears active_event, releases numpy arrays & Excel cache!
                    lm.close()
                    self.app.processEvents()
                    self.assertFalse(lm._poll_timer.isActive())
                    self.assertFalse(active_evt.is_set())
                    self.assertEqual(lm.model.count, 0)
                    self.assertIsNone(lm.model._excel_cache_data)
                    self.assertIsNone(lm.canvas._pixmap_cache)

                    # Audit #6 (P2): Reopening after close reloads cleanly, and Esc/reject() also frees memory!
                    lm.show()
                    self.app.processEvents()
                    self.assertTrue(lm._poll_timer.isActive())
                    self.assertTrue(active_evt.is_set())
                    self.assertEqual(lm.model.count, 2)
                    lm.reject()
                    self.app.processEvents()
                    self.assertFalse(lm._poll_timer.isActive())
                    self.assertFalse(active_evt.is_set())
                    self.assertEqual(lm.model.count, 0)
                finally:
                    lm.close()
            finally:
                main_win.close()

    def test_task_table_refresh_idle_zero_lock_and_active_data_version(self):
        """Idle GUI holds zero open SQLite handles (Windows safe) & active worker uses PRAGMA data_version."""
        with tempfile.TemporaryDirectory(prefix='v167-table-lazy-') as tmp:
            root = Path(tmp)
            proj_dir = root / 'Panel'
            _make_sample_project(proj_dir)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
            excel_dir.mkdir(parents=True, exist_ok=True)
            m1 = excel_dir / 'DIE1.xlsx'
            m2 = excel_dir / 'DIE2.xlsx'
            _write_legacy_measurement_xlsx(m1, 1, [('P1', 1.0, 0.0, 0.0, 0.0, 0.0)])
            _write_legacy_measurement_xlsx(m2, 2, [('P1', 1.0, 0.0, 0.0, 0.0, 0.0)])
            db_path = proj_dir / 'RealDataAnalyse' / 'Tasks' / 'lazy.sqlite'
            import_files([m1, m2], db_path, 2, 1, threading.Event())

            win = Window()
            try:
                win.database.setText(str(db_path))
                # 1) Idle refresh (worker is None): loads table and closes SQLite handle immediately (no Windows lock!)
                win.refresh(force=True)
                self.assertEqual(win.table.rowCount(), 1)
                self.assertIsNone(win._task_ro_conn)

                # Subsequent idle poll on unchanged DB skips opening SQLite & formatting rows!
                with mock.patch('RealDataAnalyse.gui.format_task_table_row', side_effect=AssertionError('should skip unchanged idle DB')):
                    win.refresh(force=False)

                # 2) Active run (worker is not None): uses persistent RO handle + PRAGMA data_version
                win.worker = object()
                win.refresh(force=True)
                self.assertIsNotNone(win._task_ro_conn)
                with mock.patch('RealDataAnalyse.gui.format_task_table_row', side_effect=AssertionError('should skip unchanged active DB')):
                    win.refresh(force=False)

                # Mutating DB bumps PRAGMA data_version -> active non-forced refresh picks up change cleanly!
                ledger = Ledger(db_path)
                try:
                    with ledger.db:
                        ledger.db.execute(
                            "update packages set state='computed', result=? where seq=1",
                            (dumps(dict(drc_count=0, connection_failure_count=0, failed_packages=0,
                                        error_rectangles=0, error2_rectangles=0)),),
                        )
                finally:
                    ledger.close()
                win.refresh(force=False)
                self.assertEqual(win.table.item(0, 4).text(), '已计算')
                win.worker = None
            finally:
                win.close()
                self.assertIsNone(win._task_ro_conn)

    def test_headless_end_to_end_monotonic_engineering_progress(self):
        """Headless CLI end-to-end run reports monotonic engineering-weighted progress with track_running_state=False."""
        with tempfile.TemporaryDirectory(prefix='v167-headless-') as tmp:
            root = Path(tmp)
            proj_dir = root / 'Panel'
            proj_path, _, server_info = _make_sample_project(proj_dir)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
            excel_dir.mkdir(parents=True, exist_ok=True)
            _write_legacy_measurement_xlsx(excel_dir / 'DIE1.xlsx', 1, [
                ('P1', 2.0, 0.0, 0.0, 0.0, 0.0),
                ('P2', -2.0, 1.0, 0.0, 2000.0, 0.0),
            ])
            _write_legacy_measurement_xlsx(excel_dir / 'DIE2.xlsx', 2, [
                ('P1', 1.0, 0.0, 0.0, 0.0, 0.0),
                ('P2', -1.0, 1.0, 0.0, 2000.0, 0.0),
            ])
            buf = io.StringIO()
            st_path = root / 'status.json'
            fake = _FakeShiftTransport(proj_path, server_info)
            rc = run_cli(
                ['--headless', '--project', str(proj_dir), '--workers', '1',
                 '--no-compress-output', '--status-file', str(st_path),
                 '--log-format', 'jsonl', '--keep-backends'],
                transport_override=fake,
                stdout_stream=buf,
            )
            self.assertEqual(rc, EXIT_OK, buf.getvalue())
            prog_vals = [
                json.loads(ln)['data']['progress']
                for ln in buf.getvalue().splitlines()
                if ln.strip() and json.loads(ln).get('level') == 'PROGRESS'
            ]
            self.assertGreater(len(prog_vals), 0)
            self.assertEqual(prog_vals[-1], 100)
            for a, b in zip(prog_vals, prog_vals[1:]):
                self.assertLessEqual(a, b)


if __name__ == '__main__':
    unittest.main()
