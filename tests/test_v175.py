"""V175 regression tests: prevent DieShiftAnalyze false auto-close when launched from DieShiftWorkbench with auto_close_on_error=True."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import gdstk

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import die_shift_studio.frozen_support as frozen_support
from die_shift_studio.headless import startup_requests_headless as dsa_startup_headless
from RealDataAnalyse.main import _startup_requests_headless as rda_startup_headless


def _make_mini_project(folder: Path, name: str = 'WorkbenchCase') -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    top.add(gdstk.rectangle((-500, -300), (500, 300), layer=2, datatype=0))
    top.add(gdstk.rectangle((-100, -100), (100, 100), layer=1, datatype=0))
    top.add(gdstk.rectangle((0, -20), (260, 20), layer=10, datatype=0))
    gds = folder / f'{name}.gds'
    lib.write_gds(str(gds))
    proj = folder / f'{name}.dshift.json'
    proj.write_text(
        json.dumps({
            'schema_version': 5,
            'gds_path': gds.name,
            'roles': {'1/0': '芯片边框', '2/0': '封装边框', '10/0': '固定RDL'},
            'layer_order': ['1/0', '2/0', '10/0'],
            'visibility': {'1/0': True, '2/0': True, '10/0': True},
            'layer_exports': {'1/0': True, '2/0': True, '10/0': True},
            'parameters': {
                'single_bound_x_um': 15.0,
                'single_bound_y_um': 15.0,
                'multi_bound_x_um': 15.0,
                'multi_bound_y_um': 15.0,
                'bound_angle_deg': 1.0,
            },
        }, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    return proj, gds


def _workbench_snapshot_crash_logs(exe_dir: Path) -> dict[str, tuple[int, int]]:
    """Mirror DieShiftWorkbench runner.py:snapshot_crash_logs for DieShiftAnalyze."""
    snap: dict[str, tuple[int, int]] = {}
    for rel in ('startup-error.log', 'logs/native-fault.log'):
        p = exe_dir / rel
        if p.is_file():
            st = p.stat()
            snap[str(p.resolve())] = (st.st_mtime_ns, st.st_size)
    return snap


def _pump_until_idle(app, window, timeout=2.5):
    deadline = time.monotonic() + timeout
    idle_since = None
    while time.monotonic() < deadline and not getattr(window, '_closing', False):
        app.processEvents()
        if window.worker is None:
            if idle_since is None:
                idle_since = time.monotonic()
            elif time.monotonic() - idle_since >= 0.25:
                break
        else:
            idle_since = None
        time.sleep(0.015)
    app.processEvents()


class TestV175NativeFaultLogNoFalseCrash(unittest.TestCase):
    def test_prepare_runtime_win32_never_creates_empty_native_fault_log(self):
        """Windows prepare_runtime() must NOT eagerly create logs/native-fault.log on a healthy launch."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe = root / 'Die_Shift_Analyze_V175.exe'
            exe.touch()

            before_crash = _workbench_snapshot_crash_logs(root)
            self.assertEqual(before_crash, {})

            with patch.object(frozen_support.sys, 'platform', 'win32'), \
                 patch.object(frozen_support, 'installation_root', return_value=root), \
                 patch.object(frozen_support, '_fault_stream', None), \
                 patch.object(frozen_support, '_fault_path', None), \
                 patch.object(frozen_support, '_fault_atexit_registered', True), \
                 patch('faulthandler.enable') as mock_enable, \
                 patch('faulthandler.disable') as mock_disable:
                frozen_support.prepare_runtime()
                try:
                    mock_enable.assert_called_once()
                    # CRITICAL: Workbench's crash watcher MUST see zero changes to logs/native-fault.log!
                    during_crash = _workbench_snapshot_crash_logs(root)
                    self.assertEqual(during_crash, before_crash)
                    self.assertFalse((root / 'logs' / 'native-fault.log').exists())
                    session_tmp = root / 'logs' / f'.native-fault-active-{os.getpid()}.tmp'
                    self.assertTrue(session_tmp.is_file())
                finally:
                    frozen_support._close_fault_stream()
                mock_disable.assert_called_once()
                # Clean exit with 0 bytes removes session temp file and still never creates native-fault.log
                self.assertFalse(session_tmp.exists())
                self.assertFalse((root / 'logs' / 'native-fault.log').exists())

            # Early startup cleanup clears stale mixed-field PLP_WF_STATUS_FILE & handles faulthandler.enable error cleanly
            st_early = root / 'early_status.json'
            st_early.write_text(json.dumps({'state': 'running', 'status': 'failed', 'pid': 999999}), encoding='utf-8')
            with patch.object(frozen_support.sys, 'platform', 'win32'), \
                 patch.object(frozen_support, 'installation_root', return_value=root), \
                 patch.object(frozen_support, '_fault_stream', None), \
                 patch.object(frozen_support, '_fault_path', None), \
                 patch.dict(os.environ, {'PLP_WF_STATUS_FILE': str(st_early)}, clear=False), \
                 patch('faulthandler.enable', side_effect=RuntimeError('boom')):
                with self.assertRaises(RuntimeError):
                    frozen_support.prepare_runtime()
                self.assertFalse(st_early.exists())
                self.assertIsNone(frozen_support._fault_stream)
                self.assertFalse((root / 'logs' / f'.native-fault-active-{os.getpid()}.tmp').exists())

    def test_reap_stale_fault_files_preserves_real_crashes_without_tripping_workbench(self):
        with tempfile.TemporaryDirectory() as td:
            logs_dir = Path(td) / 'logs'
            logs_dir.mkdir()
            empty_dead = logs_dir / '.native-fault-active-999998.tmp'
            empty_dead.write_bytes(b'')
            crash_dead = logs_dir / '.native-fault-active-999997.tmp'
            crash_dead.write_text('Windows fatal exception: access violation\n', encoding='utf-8')

            # Under DieShiftWorkbench: empty file deleted, non-empty crash preserved as native-fault-prev-<pid>.log
            # WITHOUT creating/modifying logs/native-fault.log!
            with patch.object(frozen_support, '_pid_is_alive', return_value=False), \
                 patch.dict(os.environ, {'DIE_SHIFT_WORKBENCH': '1', 'PLP_WF_AUTO_CLOSE_ON_ERROR': '1'}, clear=False):
                frozen_support._reap_stale_fault_files(logs_dir)
            self.assertFalse(empty_dead.exists())
            self.assertFalse(crash_dead.exists())
            self.assertFalse((logs_dir / 'native-fault.log').exists())
            preserved = logs_dir / 'native-fault-prev-999997.log'
            self.assertTrue(preserved.is_file())
            self.assertIn('access violation', preserved.read_text(encoding='utf-8'))

            # Outside Workbench (standalone): non-empty dead crash dump appends to logs/native-fault.log
            crash_dead2 = logs_dir / '.native-fault-active-999996.tmp'
            crash_dead2.write_text('Fatal Python error: Segmentation fault\n', encoding='utf-8')
            with patch.object(frozen_support, '_pid_is_alive', return_value=False), \
                 patch.dict(os.environ, {'DIE_SHIFT_WORKBENCH': '', 'PLP_WF_AUTO_CLOSE_ON_ERROR': ''}, clear=False):
                frozen_support._reap_stale_fault_files(logs_dir)
            self.assertFalse(crash_dead2.exists())
            nf = logs_dir / 'native-fault.log'
            self.assertTrue(nf.is_file())
            self.assertIn('Segmentation fault', nf.read_text(encoding='utf-8'))


class TestV175DieShiftGuiWorkbenchAutoClose(unittest.TestCase):
    def test_dieshift_gui_clears_stale_status_and_never_false_closes_on_workbench_launch(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from die_shift_studio.gui import MainWindow, apply_startup_config

        app = W.QApplication.instance() or W.QApplication([])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_mini_project(root / 'Jobs' / 'WF175', 'WF175')
            st_p = root / 'status.json'

            # Case 1: Valid Workbench starter project + auto_close_on_error=True + stale failed status.json from another PID
            st_p.write_text(json.dumps({'state': 'failed', 'pid': 999999, 'message': 'old error'}), encoding='utf-8')
            cfg1 = root / 'Die_Shift_Analyze.startup.json'
            cfg1.write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'auto_close_on_error': True,
                'initial_tab': 'process',
            }), encoding='utf-8')
            w1 = MainWindow()
            w1._startup_status = {'failed': False}
            try:
                with patch.dict(os.environ, {
                    'DIE_SHIFT_WORKBENCH': '1',
                    'PLP_WF_STARTUP_CONFIG': str(cfg1),
                    'PLP_WF_STATUS_FILE': str(st_p),
                    'PLP_WF_AUTO_CLOSE_ON_ERROR': '1',
                    'PLP_WF_HEADLESS': '0',
                    'PLP_WF_INITIAL_TAB': 'process',
                }, clear=False):
                    apply_startup_config(w1)
                    _pump_until_idle(app, w1)
                self.assertFalse(getattr(w1, '_closing', False))
                self.assertFalse(getattr(w1, '_startup_failed', False))
                self.assertFalse(w1._startup_status['failed'])
                self.assertIsNotNone(w1.data)
                self.assertEqual(w1.controls.currentIndex(), w1.process_index)
                # Stale terminal status.json from prior PID must be cleared!
                self.assertFalse(st_p.exists())
            finally:
                if not getattr(w1, '_closing', False):
                    w1.close()
                app.processEvents()

            # Case 2: Blank Workbench launch with benign non-fatal warning + auto_close_on_error=True -> stays open!
            cfg2 = root / 'benign_warn.json'
            cfg2.write_text(json.dumps({
                'auto_open': True,
                'project': '',
                'auto_close_on_error': True,
                'backend_dirs': 'not-a-dict',
            }), encoding='utf-8')
            w2 = MainWindow()
            w2._startup_status = {'failed': False}
            try:
                with patch.dict(os.environ, {
                    'DIE_SHIFT_WORKBENCH': '1',
                    'PLP_WF_STARTUP_CONFIG': str(cfg2),
                    'PLP_WF_STATUS_FILE': str(st_p),
                    'PLP_WF_AUTO_CLOSE_ON_ERROR': '1',
                    'PLP_WF_HEADLESS': '0',
                }, clear=False):
                    apply_startup_config(w2)
                    app.processEvents()
                self.assertFalse(getattr(w2, '_closing', False))
                self.assertFalse(getattr(w2, '_startup_failed', False))
                self.assertFalse(st_p.exists())
            finally:
                if not getattr(w2, '_closing', False):
                    w2.close()
                app.processEvents()

            # Case 3: Blank Workbench launch WITHOUT PLP_WF_STARTUP_CONFIG when a stale EXE-adjacent
            # startup.json points to an EXISTING or deleted project -> MUST ignore stale EXE-adjacent file!
            stale_dir = root / 'stale_exe_dir'
            stale_dir.mkdir()
            (stale_dir / 'Die_Shift_Analyze.startup.json').write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'headless': True,
                'auto_close_on_error': True,
            }), encoding='utf-8')
            # Also test mixed-field stale status.json (state="running", status="failed") gets cleared!
            st_p.write_text(json.dumps({'state': 'running', 'status': 'failed', 'pid': 999999}), encoding='utf-8')
            w3 = MainWindow()
            w3._startup_status = {'failed': False}
            try:
                with patch.dict(os.environ, {
                    'DIE_SHIFT_WORKBENCH': '1',
                    'PLP_WF_STARTUP_CONFIG': '',
                    'PLP_WF_STATUS_FILE': str(st_p),
                    'PLP_WF_AUTO_CLOSE_ON_ERROR': '1',
                    'PLP_WF_HEADLESS': '',
                }, clear=False), \
                     patch('die_shift_studio.startup_config.installation_root', return_value=stale_dir):
                    # Stale headless=true must NOT hijack Workbench GUI launch even without PLP_WF_HEADLESS=0
                    self.assertFalse(dsa_startup_headless())
                    apply_startup_config(w3)
                    app.processEvents()
                self.assertFalse(getattr(w3, '_closing', False))
                self.assertFalse(getattr(w3, '_startup_failed', False))
                self.assertIsNone(w3.data)
                self.assertFalse(st_p.exists())
            finally:
                if not getattr(w3, '_closing', False):
                    w3.close()
                app.processEvents()

            # Also verify RealDataAnalyse _startup_requests_headless ignores stale file under DIE_SHIFT_WORKBENCH=1
            (stale_dir / 'RealDataAnalyse.startup.json').write_text(json.dumps({'headless': True}), encoding='utf-8')
            with patch.dict(os.environ, {
                'DIE_SHIFT_WORKBENCH': '1',
                'PLP_WF_STARTUP_CONFIG': '',
                'REALDATA_CONFIG_PATH': '',
                'PLP_WF_HEADLESS': '',
                'RDA_HEADLESS': '',
                'REALDATA_HEADLESS': '',
            }, clear=False), \
                 patch('RealDataAnalyse.transport.installation', return_value=stale_dir):
                self.assertFalse(rda_startup_headless())

            # Case 4 (Audit P1-2): CLI --project <broken> fallback under Workbench with PLP_WF_AUTO_CLOSE_ON_ERROR=1
            # MUST still auto-close and write failed status.json even when no startup JSON exists!
            broken_proj = root / 'missing_cli_proj.dshift.json'
            st_cli = root / 'cli_fatal_status.json'
            w4 = MainWindow()
            w4._startup_status = {'failed': False}
            try:
                with patch.dict(os.environ, {
                    'DIE_SHIFT_WORKBENCH': '1',
                    'PLP_WF_STARTUP_CONFIG': '',
                    'PLP_WF_STATUS_FILE': str(st_cli),
                    'PLP_WF_AUTO_CLOSE_ON_ERROR': '1',
                }, clear=False), \
                     patch('die_shift_studio.startup_config.installation_root', return_value=stale_dir):
                    apply_startup_config(w4, project=str(broken_proj))
                    app.processEvents()
                self.assertTrue(getattr(w4, '_startup_failed', False))
                self.assertTrue(w4._startup_status['failed'])
                self.assertTrue(st_cli.is_file())
                self.assertEqual(json.loads(st_cli.read_text(encoding='utf-8'))['state'], 'failed')
            finally:
                if not getattr(w4, '_closing', False):
                    w4.close()
                app.processEvents()

    def test_dieshift_gui_still_auto_closes_on_real_fatal_startup_error(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from die_shift_studio.gui import MainWindow, apply_startup_config

        app = W.QApplication.instance() or W.QApplication([])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st_p = root / 'fatal_status.json'
            bad_cfg = root / 'corrupt_startup.json'
            bad_cfg.write_text('{not valid json', encoding='utf-8')

            w = MainWindow()
            w._startup_status = {'failed': False}
            try:
                with patch.dict(os.environ, {
                    'DIE_SHIFT_WORKBENCH': '1',
                    'PLP_WF_STARTUP_CONFIG': str(bad_cfg),
                    'PLP_WF_STATUS_FILE': str(st_p),
                    'PLP_WF_AUTO_CLOSE_ON_ERROR': '1',
                    'PLP_WF_HEADLESS': '0',
                }, clear=False):
                    apply_startup_config(w)
                    app.processEvents()
                self.assertTrue(getattr(w, '_startup_failed', False))
                self.assertTrue(w._startup_status['failed'])
                self.assertTrue(st_p.is_file())
                self.assertEqual(json.loads(st_p.read_text(encoding='utf-8'))['state'], 'failed')
            finally:
                if not getattr(w, '_closing', False):
                    w.close()
                app.processEvents()


if __name__ == '__main__':
    unittest.main()
