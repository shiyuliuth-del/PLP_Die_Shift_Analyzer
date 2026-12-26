"""V174 regression tests: prevent false auto-close when launched from DieShiftWorkbench with auto_close_on_error=True."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import gdstk
import openpyxl

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from die_shift_studio.startup_config import load_startup_config


def _make_demo_project(folder: Path, *, with_excel: bool = False, die_count: int = 1) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    lib = gdstk.Library()
    top = lib.new_cell('TOP')
    top.add(gdstk.rectangle((-100, -100), (100, 100), layer=2))
    top.add(gdstk.rectangle((-40, -40), (40, 40), layer=1))
    top.add(gdstk.rectangle((-80, -10), (80, 10), layer=10))
    gds = folder / 'demo.gds'
    lib.write_gds(str(gds))
    proj = folder / 'demo.dshift.json'
    proj.write_text(
        json.dumps({
            'schema_version': 5,
            'gds_path': gds.name,
            'top_cell': 'TOP',
            'roles': {'1/0': '芯片边框', '2/0': '封装边框', '10/0': '固定RDL'},
            'layer_order': ['1/0', '2/0', '10/0'],
            'parameters': {'line_width_um': 15.0, 'line_space_um': 15.0},
        }, ensure_ascii=False),
        encoding='utf-8',
    )
    if with_excel:
        ex = folder / 'RealDataAnalyse' / 'Excel'
        ex.mkdir(parents=True, exist_ok=True)
        for die_idx in range(1, die_count + 1):
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = 'Measurements'
            ws.append(['package_id', 'die', 'dx_um', 'dy_um', 'angle_deg', 'package_x_um', 'package_y_um', 'center_x_um', 'center_y_um'])
            ws.append(['P1', die_idx, 0.1, -0.1, 0.0, 0.0, 0.0, '', ''])
            wb.save(ex / f'DIE{die_idx}.xlsx')
    return proj


def _pump_until_idle(app, window, timeout=2.5):
    deadline = time.monotonic() + timeout
    idle_since = None
    while time.monotonic() < deadline and not getattr(window, '_closed', False):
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


class TestV174WorkbenchAutoCloseOnErrorFix(unittest.TestCase):
    def test_startup_config_fatal_error_distinguishes_benign_warning_from_fatal_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Blank launch with benign field warning -> fatal_error must be False
            benign = root / 'benign.json'
            benign.write_text(json.dumps({'backend_dirs': 'not-a-dict'}), encoding='utf-8')
            cfg_b = load_startup_config('real_data', config_path=benign)
            self.assertFalse(cfg_b.enabled)
            self.assertTrue(cfg_b.warning)
            self.assertFalse(cfg_b.fatal_error)

            # 2. Malformed JSON -> fatal_error must be True
            bad = root / 'bad.json'
            bad.write_text('{broken', encoding='utf-8')
            cfg_bad = load_startup_config('real_data', config_path=bad)
            self.assertTrue(cfg_bad.fatal_error)
            self.assertTrue(cfg_bad.warning)

            # 3. Missing target project -> fatal_error must be True
            miss = root / 'miss.json'
            miss.write_text(json.dumps({'auto_open': True, 'project': str(root / 'NoSuchProj')}), encoding='utf-8')
            cfg_m = load_startup_config('real_data', config_path=miss)
            self.assertTrue(cfg_m.fatal_error)
            self.assertTrue(cfg_m.warning)

            # 4. Valid project -> fatal_error must be False
            proj_dir = root / 'ValidProj'
            _make_demo_project(proj_dir)
            good = root / 'good.json'
            good.write_text(json.dumps({'auto_open': True, 'project': str(proj_dir)}), encoding='utf-8')
            cfg_g = load_startup_config('real_data', config_path=good)
            self.assertTrue(cfg_g.enabled)
            self.assertFalse(cfg_g.fatal_error)

    def test_workbench_interactive_launch_never_false_closes_on_no_error(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window, apply_startup_config

        app = W.QApplication.instance() or W.QApplication([])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st_p = root / 'status.json'

            # Case 1: Project WITHOUT measurement Excel + auto_create_task=True + auto_compute_panel=False
            # + auto_close_on_error=True + stale failed status.json from a previous PID!
            proj_no_excel = root / 'NoExcel'
            _make_demo_project(proj_no_excel, with_excel=False)
            st_p.write_text(json.dumps({'state': 'failed', 'pid': 999999, 'message': 'stale prior error'}), encoding='utf-8')
            cfg1 = root / 'cfg1.json'
            cfg1.write_text(json.dumps({
                'auto_open': True, 'project': str(proj_no_excel), 'link': False,
                'backend': 'DieShiftAnalyze', 'initial_tab': 'task',
                'auto_create_task': True, 'auto_compute_panel': False,
                'auto_close_on_finish': True, 'auto_close_on_error': True, 'headless': False,
            }), encoding='utf-8')
            w1 = Window()
            try:
                with patch.dict(os.environ, {
                    'DIE_SHIFT_WORKBENCH': '1',
                    'PLP_WF_STARTUP_CONFIG': str(cfg1),
                    'PLP_WF_STATUS_FILE': str(st_p),
                    'PLP_WF_AUTO_CLOSE_ON_ERROR': '1',
                    'PLP_WF_AUTO_CLOSE_ON_FINISH': '1',
                    'PLP_WF_HEADLESS': '0',
                }, clear=False):
                    apply_startup_config(w1)
                    _pump_until_idle(app, w1)
                self.assertFalse(getattr(w1, '_closed', False))
                self.assertEqual(w1._wf_exit_code, 0)
                self.assertFalse(w1._automation_failed)
                # Stale prior failed status.json must have been cleared and NOT replaced with failed/success
                self.assertFalse(st_p.exists())
            finally:
                if not getattr(w1, '_closed', False):
                    w1.close()
                app.processEvents()

            # Case 2: Project WITH valid 3-DIE Excel + auto_create_task=True + auto_compute_panel=False
            # + auto_close_on_finish=True + auto_close_on_error=True -> imports cleanly, stays open,
            # and MUST NOT write terminal status.json state='success' that would make Workbench kill the GUI!
            proj_ok = root / 'WithExcel3Die'
            _make_demo_project(proj_ok, with_excel=True, die_count=3)
            cfg2 = root / 'cfg2.json'
            cfg2.write_text(json.dumps({
                'auto_open': True, 'project': str(proj_ok), 'link': False,
                'backend': 'DieShiftAnalyze', 'initial_tab': 'task',
                'auto_create_task': True, 'auto_compute_panel': False,
                'auto_close_on_finish': True, 'auto_close_on_error': True, 'headless': False,
            }), encoding='utf-8')
            w2 = Window()
            try:
                with patch.dict(os.environ, {
                    'DIE_SHIFT_WORKBENCH': '1',
                    'PLP_WF_STARTUP_CONFIG': str(cfg2),
                    'PLP_WF_STATUS_FILE': str(st_p),
                    'PLP_WF_AUTO_CLOSE_ON_ERROR': '1',
                    'PLP_WF_AUTO_CLOSE_ON_FINISH': '1',
                    'PLP_WF_HEADLESS': '0',
                }, clear=False):
                    apply_startup_config(w2)
                    _pump_until_idle(app, w2, timeout=4.0)
                self.assertFalse(getattr(w2, '_closed', False))
                self.assertEqual(w2._wf_exit_code, 0)
                self.assertTrue(Path(w2.database.text()).is_file())
                # status.json MUST NOT contain terminal success or failed after import-only!
                if st_p.is_file():
                    st_state = str(json.loads(st_p.read_text(encoding='utf-8')).get('state', '')).lower()
                    self.assertNotIn(st_state, ('success', 'ok', 'completed', 'done', 'failed', 'error'))
            finally:
                if not getattr(w2, '_closed', False):
                    w2.close()
                app.processEvents()

            # Case 3: Project WITH 1-DIE Excel (default UI dies=3) -> interactive auto-import validation
            # mismatch must keep GUI open instead of closing under auto_close_on_error=True!
            proj_1die = root / 'WithExcel1Die'
            _make_demo_project(proj_1die, with_excel=True, die_count=1)
            cfg3 = root / 'cfg3.json'
            cfg3.write_text(json.dumps({
                'auto_open': True, 'project': str(proj_1die), 'link': False,
                'backend': 'DieShiftAnalyze', 'initial_tab': 'task',
                'auto_create_task': True, 'auto_compute_panel': False,
                'auto_close_on_finish': True, 'auto_close_on_error': True, 'headless': False,
            }), encoding='utf-8')
            w3 = Window()
            try:
                with patch.dict(os.environ, {
                    'DIE_SHIFT_WORKBENCH': '1',
                    'PLP_WF_STARTUP_CONFIG': str(cfg3),
                    'PLP_WF_STATUS_FILE': str(st_p),
                    'PLP_WF_AUTO_CLOSE_ON_ERROR': '1',
                    'PLP_WF_HEADLESS': '0',
                }, clear=False):
                    apply_startup_config(w3)
                    _pump_until_idle(app, w3, timeout=3.0)
                self.assertFalse(getattr(w3, '_closed', False))
                self.assertEqual(w3._wf_exit_code, 0)
                self.assertFalse(st_p.exists())
            finally:
                if not getattr(w3, '_closed', False):
                    w3.close()
                app.processEvents()

            # Case 4: Project opens cleanly, ONLY backend auto-link fails in interactive mode -> stays open!
            w4 = Window()
            try:
                w4.configure_workbench_hooks(status_file=st_p, auto_close_on_error=True)
                w4._run_post_open_automation(
                    False,
                    dict(auto_create_task=True, auto_compute_panel=False, auto_close_on_error=True),
                    project_loaded=True,
                )
                app.processEvents()
                self.assertFalse(getattr(w4, '_closed', False))
                self.assertEqual(w4._wf_exit_code, 0)
                self.assertFalse(st_p.exists())
            finally:
                if not getattr(w4, '_closed', False):
                    w4.close()
                app.processEvents()

            # Case 5: Blank launch with benign field warning + auto_close_on_error=True -> stays open!
            cfg5 = root / 'cfg5_benign.json'
            cfg5.write_text(json.dumps({'backend_dirs': 'invalid_type'}), encoding='utf-8')
            w5 = Window()
            try:
                with patch.dict(os.environ, {
                    'DIE_SHIFT_WORKBENCH': '1',
                    'PLP_WF_STARTUP_CONFIG': str(cfg5),
                    'PLP_WF_STATUS_FILE': str(st_p),
                    'PLP_WF_AUTO_CLOSE_ON_ERROR': '1',
                    'PLP_WF_HEADLESS': '0',
                }, clear=False):
                    apply_startup_config(w5)
                    app.processEvents()
                self.assertFalse(getattr(w5, '_closed', False))
                self.assertEqual(w5._wf_exit_code, 0)
                self.assertFalse(st_p.exists())
            finally:
                if not getattr(w5, '_closed', False):
                    w5.close()
                app.processEvents()

    def test_unattended_auto_compute_still_closes_on_real_error(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window, apply_startup_config

        app = W.QApplication.instance() or W.QApplication([])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st_p = root / 'unattended_status.json'
            res_p = root / 'unattended_result.json'
            proj_no_excel = root / 'NoExcelAutoCompute'
            _make_demo_project(proj_no_excel, with_excel=False)
            cfg = root / 'auto_compute.json'
            cfg.write_text(json.dumps({
                'auto_open': True, 'project': str(proj_no_excel), 'link': False,
                'backend': 'DieShiftAnalyze', 'initial_tab': 'task',
                'auto_create_task': True, 'auto_compute_panel': True,
                'auto_close_on_finish': True, 'auto_close_on_error': True, 'headless': False,
            }), encoding='utf-8')
            w = Window()
            try:
                with patch.dict(os.environ, {
                    'DIE_SHIFT_WORKBENCH': '1',
                    'PLP_WF_STARTUP_CONFIG': str(cfg),
                    'PLP_WF_STATUS_FILE': str(st_p),
                    'PLP_WF_RESULT_FILE': str(res_p),
                    'PLP_WF_AUTO_CLOSE_ON_ERROR': '1',
                    'PLP_WF_HEADLESS': '0',
                }, clear=False):
                    apply_startup_config(w)
                    _pump_until_idle(app, w, timeout=3.0)
                self.assertTrue(getattr(w, '_closed', False))
                self.assertEqual(w._wf_exit_code, 1)
                self.assertEqual(json.loads(st_p.read_text(encoding='utf-8'))['state'], 'failed')
                self.assertEqual(json.loads(res_p.read_text(encoding='utf-8'))['exit_code'], 1)
            finally:
                if not getattr(w, '_closed', False):
                    w.close()
                app.processEvents()


if __name__ == '__main__':
    unittest.main()
