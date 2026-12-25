"""V170 regression tests: DieShiftAnalyze initial_tab='process' switching and default shift/angle Parameters."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import gdstk

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from die_shift_studio.core import Parameters
from die_shift_studio.gui import MainWindow, apply_startup_config as apply_dsa_startup
from die_shift_studio.project import normalize_project
from die_shift_studio.qt_compat import QtWidgets as W
from die_shift_studio.startup_config import (
    _INITIAL_TAB_ALIASES,
    load_startup_config,
    normalize_initial_tab,
)
from qt_shutdown import close_window


def _make_simple_gds(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    top.add(gdstk.rectangle((-100, -100), (100, 100), layer=1, datatype=0))
    top.add(gdstk.rectangle((-400, -250), (400, 250), layer=2, datatype=0))
    top.add(gdstk.rectangle((20, -20), (260, 20), layer=10, datatype=0))
    lib.write_gds(str(path))
    return path


def _make_saved_project(folder: Path, name: str = 'SavedBounds', *, params=None) -> tuple[Path, Path]:
    gds_path = _make_simple_gds(folder / f'{name}.gds')
    proj_path = folder / f'{name}.dshift.json'
    proj = {
        'schema_version': 5,
        'gds_path': gds_path.name,
        'top_cell': 'TOP',
        'roles': {'1/0': '芯片边框', '2/0': '封装边框', '10/0': '固定RDL'},
        'parameters': params if params is not None else {
            'single_bound_x_um': 25.0,
            'single_bound_y_um': 30.0,
            'multi_bound_x_um': 35.0,
            'multi_bound_y_um': 40.0,
            'bound_angle_deg': 2.5,
        },
    }
    proj_path.write_text(json.dumps(proj, ensure_ascii=False, indent=2), encoding='utf-8')
    return proj_path, gds_path


def _wait_dsa(app, win, timeout=15.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        app.processEvents()
        if win.worker is None and not win.preview_workers and win.preview_pending is None:
            time.sleep(0.02)
            app.processEvents()
            if win.worker is None and not win.preview_workers and win.preview_pending is None:
                return
        time.sleep(0.01)


class TestV170StartupTabAndDefaultParameters(unittest.TestCase):
    def test_initial_tab_aliases_and_startup_config_parsing(self):
        # Required mappings in _INITIAL_TAB_ALIASES
        self.assertEqual(_INITIAL_TAB_ALIASES['process'], 'process')
        self.assertEqual(_INITIAL_TAB_ALIASES['工艺'], 'process')
        self.assertEqual(_INITIAL_TAB_ALIASES['shift'], 'shift')
        self.assertEqual(_INITIAL_TAB_ALIASES['偏移'], 'shift')
        self.assertEqual(_INITIAL_TAB_ALIASES['settings'], 'settings')
        self.assertEqual(_INITIAL_TAB_ALIASES['设置'], 'settings')
        self.assertEqual(_INITIAL_TAB_ALIASES['output'], 'output')
        self.assertEqual(_INITIAL_TAB_ALIASES['输出'], 'output')
        # RealDataAnalyse aliases stay intact
        self.assertEqual(_INITIAL_TAB_ALIASES['task'], 'task')
        self.assertEqual(_INITIAL_TAB_ALIASES['任务运行'], 'task')

        # normalize_initial_tab handles whitespace, case, hyphens, and None/empty
        self.assertEqual(normalize_initial_tab(' process '), 'process')
        self.assertEqual(normalize_initial_tab('PROCESS'), 'process')
        self.assertEqual(normalize_initial_tab(' 工艺 '), 'process')
        self.assertEqual(normalize_initial_tab('SHIFT'), 'shift')
        self.assertEqual(normalize_initial_tab('die-shift'), 'shift')
        self.assertEqual(normalize_initial_tab('偏移'), 'shift')
        self.assertEqual(normalize_initial_tab('设置'), 'settings')
        self.assertEqual(normalize_initial_tab('输出'), 'output')
        self.assertIsNone(normalize_initial_tab(''))
        self.assertIsNone(normalize_initial_tab('   '))
        self.assertIsNone(normalize_initial_tab(None))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_saved_project(root / 'Jobs' / 'TabCase', 'TabCase')

            # Top-level initial_tab="process" with auto_open=True
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({'auto_open': True, 'project': str(proj), 'initial_tab': 'process'}),
                encoding='utf-8',
            )
            cfg = load_startup_config('die_shift', base_dir=root)
            self.assertTrue(cfg.enabled)
            self.assertEqual(cfg.initial_tab, 'process')
            self.assertEqual(cfg.warning, '')

            # Chinese alias "工艺" with auto_open=False still preserved cleanly
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({'auto_open': False, 'initial_tab': '工艺'}),
                encoding='utf-8',
            )
            cfg_zh = load_startup_config('die_shift', base_dir=root)
            self.assertFalse(cfg_zh.enabled)
            self.assertEqual(cfg_zh.initial_tab, 'process')
            self.assertEqual(cfg_zh.warning, '')

            # Section overrides top-level (e.g. top="process", Die_Shift_Analyze section="偏移")
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'initial_tab': 'process',
                    'Die_Shift_Analyze': {'initial_tab': '偏移'},
                }),
                encoding='utf-8',
            )
            cfg_sec = load_startup_config('die_shift', base_dir=root)
            self.assertEqual(cfg_sec.initial_tab, 'shift')

            # Section explicit null / "" clears top-level initial_tab
            for clear_val in (None, ''):
                (root / 'Die_Shift_Analyze.startup.json').write_text(
                    json.dumps({
                        'initial_tab': 'process',
                        'Die_Shift_Analyze': {'initial_tab': clear_val},
                    }),
                    encoding='utf-8',
                )
                cfg_clr = load_startup_config('die_shift', base_dir=root)
                self.assertIsNone(cfg_clr.initial_tab)
                self.assertEqual(cfg_clr.warning, '')

            # Non-string initial_tab warns cleanly and returns None
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({'auto_open': False, 'initial_tab': 123}),
                encoding='utf-8',
            )
            cfg_bad = load_startup_config('die_shift', base_dir=root)
            self.assertIsNone(cfg_bad.initial_tab)
            self.assertIn('initial_tab', cfg_bad.warning)

            # Shared startup_config.json interoperability with RealDataAnalyse
            (root / 'Die_Shift_Analyze.startup.json').unlink()
            (root / 'startup_config.json').write_text(
                json.dumps({
                    'auto_open': False,
                    'initial_tab': 'task',
                    'Die_Shift_Analyze': {'initial_tab': 'process'},
                }),
                encoding='utf-8',
            )
            self.assertEqual(load_startup_config('real_data', base_dir=root).initial_tab, 'task')
            self.assertEqual(load_startup_config('die_shift', base_dir=root).initial_tab, 'process')
            (root / 'startup_config.json').write_text(
                json.dumps({'auto_open': False, 'initial_tab': 'process'}),
                encoding='utf-8',
            )
            rda_proc = load_startup_config('real_data', base_dir=root)
            self.assertEqual(rda_proc.initial_tab, 'process')
            self.assertEqual(rda_proc.warning, '')

    def test_parameters_defaults_15um_and_1deg_preserve_saved_projects(self):
        p = Parameters()
        self.assertEqual(p.single_bound_x_um, 15.0)
        self.assertEqual(p.single_bound_y_um, 15.0)
        self.assertEqual(p.multi_bound_x_um, 15.0)
        self.assertEqual(p.multi_bound_y_um, 15.0)
        self.assertEqual(p.bound_angle_deg, 1.0)

        # Empty parameters dict in a new project gets the new defaults
        p_empty = Parameters.from_dict({}, require_rdl=False)
        self.assertEqual(p_empty.single_bound_x_um, 15.0)
        self.assertEqual(p_empty.single_bound_y_um, 15.0)
        self.assertEqual(p_empty.multi_bound_x_um, 15.0)
        self.assertEqual(p_empty.multi_bound_y_um, 15.0)
        self.assertEqual(p_empty.bound_angle_deg, 1.0)

        # Existing saved project parameters are completely preserved
        saved_norm = normalize_project({
            'schema_version': 5,
            'roles': {'1/0': '芯片边框', '2/0': '封装边框', '10/0': '固定RDL'},
            'parameters': {
                'single_bound_x_um': 25.0,
                'single_bound_y_um': 28.0,
                'multi_bound_x_um': 35.0,
                'multi_bound_y_um': 42.0,
                'bound_angle_deg': 2.25,
            },
        })
        self.assertEqual(saved_norm['parameters']['single_bound_x_um'], 25.0)
        self.assertEqual(saved_norm['parameters']['single_bound_y_um'], 28.0)
        self.assertEqual(saved_norm['parameters']['multi_bound_x_um'], 35.0)
        self.assertEqual(saved_norm['parameters']['multi_bound_y_um'], 42.0)
        self.assertEqual(saved_norm['parameters']['bound_angle_deg'], 2.25)


class TestV170GuiInitialTabAndDefaultBounds(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def _clean_env(self):
        return patch.dict(os.environ, {'PLP_WF_INITIAL_TAB': '', 'PLP_WF_STARTUP_CONFIG': ''})

    def test_standalone_launch_stays_on_shift_tab_and_uses_15um_1deg_defaults(self):
        with tempfile.TemporaryDirectory() as td, self._clean_env():
            root = Path(td)
            gds = _make_simple_gds(root / 'fresh.gds')
            win = MainWindow(jobs_dir=root / 'Jobs')
            try:
                apply_dsa_startup(win, base_dir=root)
                self.assertEqual(win.controls.currentIndex(), win.shift_index)
                self.assertEqual(win.controls.tabText(win.controls.currentIndex()), '偏移')
                self.assertEqual(win.fields['single_bound_x_um'].value(), 15.0)
                self.assertEqual(win.fields['single_bound_y_um'].value(), 15.0)
                self.assertEqual(win.fields['multi_bound_x_um'].value(), 15.0)
                self.assertEqual(win.fields['multi_bound_y_um'].value(), 15.0)
                self.assertEqual(win.fields['bound_angle_deg'].value(), 1.0)

                # Opening a brand-new GDS keeps 15.0 / 1.0 defaults and stays on 偏移 tab
                with patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win.load_gds(gds)
                    _wait_dsa(self.app, win)
                self.assertEqual(win.controls.currentIndex(), win.shift_index)
                self.assertEqual(win.params().single_bound_x_um, 15.0)
                self.assertEqual(win.params().multi_bound_y_um, 15.0)
                self.assertEqual(win.params().bound_angle_deg, 1.0)
            finally:
                close_window(self.app, win)

    def test_startup_json_initial_tab_process_and_saved_project_bounds_preserved(self):
        with tempfile.TemporaryDirectory() as td, self._clean_env():
            root = Path(td)
            proj, _ = _make_saved_project(root / 'Jobs' / 'OldProj', 'OldProj')
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj),
                    'initial_tab': 'process',
                }),
                encoding='utf-8',
            )
            win = MainWindow(jobs_dir=root / 'Jobs')
            try:
                self.assertEqual(win.controls.currentIndex(), win.shift_index)
                with patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    cfg = apply_dsa_startup(win, base_dir=root)
                    self.assertEqual(cfg.initial_tab, 'process')
                    self.assertEqual(win.controls.currentIndex(), win.process_index)
                    self.assertEqual(win.controls.tabText(win.controls.currentIndex()), '工艺')
                    _wait_dsa(self.app, win)
                    # Still on 工艺 tab after async project load completes
                    self.assertEqual(win.controls.currentIndex(), win.process_index)
                    # Existing saved project's parameters are NOT overridden by new defaults!
                    self.assertEqual(win.fields['single_bound_x_um'].value(), 25.0)
                    self.assertEqual(win.fields['single_bound_y_um'].value(), 30.0)
                    self.assertEqual(win.fields['multi_bound_x_um'].value(), 35.0)
                    self.assertEqual(win.fields['multi_bound_y_um'].value(), 40.0)
                    self.assertEqual(win.fields['bound_angle_deg'].value(), 2.5)
                    # Resetting to blank project restores 15.0 / 1.0 defaults
                    win.reset_project()
                    self.assertEqual(win.fields['single_bound_x_um'].value(), 15.0)
                    self.assertEqual(win.fields['multi_bound_y_um'].value(), 15.0)
                    self.assertEqual(win.fields['bound_angle_deg'].value(), 1.0)
            finally:
                close_window(self.app, win)

            # Blank startup (auto_open=False) with initial_tab="工艺" also switches to 工艺
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({'auto_open': False, 'initial_tab': '工艺'}),
                encoding='utf-8',
            )
            win2 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                apply_dsa_startup(win2, base_dir=root)
                self.assertEqual(win2.controls.currentIndex(), win2.process_index)
            finally:
                close_window(self.app, win2)

            # CLI --project in normal GUI mode honors initial_tab="工艺" (-> "process")
            win3 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win3.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    apply_dsa_startup(win3, project=str(proj), base_dir=root)
                    self.assertEqual(win3.controls.currentIndex(), win3.process_index)
                    _wait_dsa(self.app, win3)
                    self.assertEqual(win3.project_path, proj.resolve())
                    self.assertEqual(win3.controls.currentIndex(), win3.process_index)
            finally:
                close_window(self.app, win3)

            # Raw .gds auto-open via startup.json with initial_tab="process" + per_die_table default [15, 15, 1]
            gds_raw = _make_simple_gds(root / 'raw_board.gds')
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(gds_raw),
                    'initial_tab': 'process',
                    'roles': {'1/0': '芯片边框', '2/0': '封装边框', '10/0': '固定RDL'},
                }),
                encoding='utf-8',
            )
            win4 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win4.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    apply_dsa_startup(win4, base_dir=root)
                    _wait_dsa(self.app, win4)
                    self.assertEqual(win4.controls.currentIndex(), win4.process_index)
                    self.assertIsNotNone(win4.case)
                    win4.per_die_toggle.setChecked(True)
                    self.assertEqual(win4.per_die_values, [[15.0, 15.0, 1.0]])
            finally:
                close_window(self.app, win4)

            # Section explicit null clears top-level initial_tab -> GUI stays on 偏移
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': False,
                    'initial_tab': 'process',
                    'Die_Shift_Analyze': {'initial_tab': None},
                }),
                encoding='utf-8',
            )
            win5 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                apply_dsa_startup(win5, base_dir=root)
                self.assertEqual(win5.controls.currentIndex(), win5.shift_index)
                # Explicit settings / output tabs also work cleanly
                self.assertTrue(win5.apply_initial_tab('设置'))
                self.assertEqual(win5.controls.currentIndex(), win5.settings_index)
                self.assertTrue(win5.apply_initial_tab('输出'))
                self.assertEqual(win5.controls.currentIndex(), win5.output_index)
                # Invalid non-string initial_tab in JSON warns and leaves current tab untouched
                (root / 'Die_Shift_Analyze.startup.json').write_text(
                    json.dumps({'auto_open': False, 'initial_tab': 123}),
                    encoding='utf-8',
                )
                win5.controls.setCurrentIndex(win5.shift_index)
                apply_dsa_startup(win5, base_dir=root)
                self.assertEqual(win5.controls.currentIndex(), win5.shift_index)
                self.assertIn('initial_tab', win5.statusBar().currentMessage())
            finally:
                close_window(self.app, win5)

    def test_env_plp_wf_initial_tab_and_precedence_and_measured_ipc_bypass(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_saved_project(root / 'Jobs' / 'EnvTab', 'EnvTab')

            # 0. End-to-end PLP_WF_STARTUP_CONFIG (base_dir=None) with initial_tab="process"
            env_cfg = root / 'workbench_dsa.startup.json'
            env_cfg.write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj),
                    'initial_tab': 'process',
                }),
                encoding='utf-8',
            )
            with patch.dict(os.environ, {'PLP_WF_INITIAL_TAB': '', 'PLP_WF_STARTUP_CONFIG': str(env_cfg)}):
                win_wf = MainWindow(jobs_dir=root / 'Jobs')
                try:
                    with patch.object(win_wf.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                        cfg_wf = apply_dsa_startup(win_wf)
                        self.assertEqual(cfg_wf.initial_tab, 'process')
                        self.assertEqual(win_wf.controls.currentIndex(), win_wf.process_index)
                        _wait_dsa(self.app, win_wf)
                        self.assertEqual(win_wf.project_path, proj.resolve())
                        self.assertEqual(win_wf.controls.currentIndex(), win_wf.process_index)
                finally:
                    close_window(self.app, win_wf)

            # 1. PLP_WF_INITIAL_TAB=process switches on MainWindow init (without startup.json)
            with patch.dict(os.environ, {'PLP_WF_INITIAL_TAB': 'process', 'PLP_WF_STARTUP_CONFIG': ''}):
                win_env = MainWindow(jobs_dir=root / 'Jobs')
                try:
                    self.assertEqual(win_env.controls.currentIndex(), win_env.process_index)
                    apply_dsa_startup(win_env, base_dir=root)
                    self.assertEqual(win_env.controls.currentIndex(), win_env.process_index)
                finally:
                    close_window(self.app, win_env)

            # 2. PLP_WF_INITIAL_TAB=工艺 (Chinese) also switches on init
            with patch.dict(os.environ, {'PLP_WF_INITIAL_TAB': ' 工艺 ', 'PLP_WF_STARTUP_CONFIG': ''}):
                win_zh = MainWindow(jobs_dir=root / 'Jobs')
                try:
                    self.assertEqual(win_zh.controls.currentIndex(), win_zh.process_index)
                finally:
                    close_window(self.app, win_zh)

            # 3. Explicit startup.json initial_tab="shift" overrides PLP_WF_INITIAL_TAB=process
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({'auto_open': False, 'initial_tab': 'shift'}),
                encoding='utf-8',
            )
            with patch.dict(os.environ, {'PLP_WF_INITIAL_TAB': 'process', 'PLP_WF_STARTUP_CONFIG': ''}):
                win_ov = MainWindow(jobs_dir=root / 'Jobs')
                try:
                    self.assertEqual(win_ov.controls.currentIndex(), win_ov.process_index)
                    apply_dsa_startup(win_ov, base_dir=root)
                    self.assertEqual(win_ov.controls.currentIndex(), win_ov.shift_index)
                finally:
                    close_window(self.app, win_ov)

            # 4. Unrelated RealDataAnalyse env PLP_WF_INITIAL_TAB=task keeps DieShiftAnalyze on 偏移
            with patch.dict(os.environ, {'PLP_WF_INITIAL_TAB': 'task', 'PLP_WF_STARTUP_CONFIG': ''}):
                win_task = MainWindow(jobs_dir=root / 'Jobs')
                try:
                    self.assertEqual(win_task.controls.currentIndex(), win_task.shift_index)
                finally:
                    close_window(self.app, win_task)

            # 5. Measured mode AND ipc_endpoint mode NEVER switch tab even with both env & startup.json
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({'auto_open': True, 'project': str(proj), 'initial_tab': 'process'}),
                encoding='utf-8',
            )
            with patch.dict(os.environ, {'PLP_WF_INITIAL_TAB': 'process', 'PLP_WF_STARTUP_CONFIG': ''}):
                win_m = MainWindow(jobs_dir=root / 'Jobs', measured=True)
                try:
                    self.assertEqual(win_m.controls.currentIndex(), win_m.shift_index)
                    apply_dsa_startup(win_m, measured=True, base_dir=root)
                    self.assertEqual(win_m.controls.currentIndex(), win_m.shift_index)
                finally:
                    close_window(self.app, win_m)

                win_ipc = MainWindow(jobs_dir=root / 'Jobs', ipc_endpoint='ipc://bg-endpoint')
                try:
                    self.assertEqual(win_ipc.controls.currentIndex(), win_ipc.shift_index)
                    # Even without repeating ipc_endpoint= kwarg, apply_startup_config respects window.requested_ipc_endpoint
                    self.assertIsNone(apply_dsa_startup(win_ipc, base_dir=root))
                    self.assertEqual(win_ipc.controls.currentIndex(), win_ipc.shift_index)
                finally:
                    close_window(self.app, win_ipc)

                win_lock = MainWindow(jobs_dir=root / 'Jobs')
                try:
                    win_lock.controls.setCurrentIndex(win_lock.shift_index)
                    win_lock.remote_locked = True
                    self.assertIsNone(apply_dsa_startup(win_lock, base_dir=root))
                    self.assertFalse(win_lock.apply_initial_tab('process'))
                    self.assertEqual(win_lock.controls.currentIndex(), win_lock.shift_index)
                finally:
                    close_window(self.app, win_lock)


if __name__ == '__main__':
    unittest.main()
