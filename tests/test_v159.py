"""V159 tests: DieShiftWorkbench V17 startup automation (auto_create_task, auto_compute_panel, workers/memory_mb, env fallback, headless-safe finish)."""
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

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from die_shift_studio.qt_compat import QtWidgets as W
from die_shift_studio.startup_config import (
    SHARED_CONFIG_NAME,
    load_env_automation_defaults,
    load_startup_config,
)
from RealDataAnalyse.gui import Window, apply_startup_config

_AUTO_ENV_KEYS = (
    'DIE_SHIFT_WORKBENCH',
    'PLP_WF_WORKSPACE',
    'PLP_WF_NODE_ID',
    'PLP_WF_TOOL_KEY',
    'PLP_WF_STARTUP_CONFIG',
    'PLP_WF_INITIAL_TAB',
    'PLP_WF_AUTO_CREATE_TASK',
    'PLP_WF_AUTO_COMPUTE_PANEL',
    'PLP_WF_WORKERS',
    'PLP_WF_MEMORY_LIMIT_GB',
    'PLP_WF_BACKEND_DIR_DIESHIFT',
    'PLP_WF_BACKEND_DIR_METHOD',
    'PLP_WF_BACKEND_DIR_DIEWARP',
)


def _clean_env(**overrides):
    env = {k: v for k, v in os.environ.items() if k not in _AUTO_ENV_KEYS}
    env.update(overrides)
    return env


def _ensure_qapp():
    return W.QApplication.instance() or W.QApplication([])


def _wait_until(app, predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    app.processEvents()
    return bool(predicate())


def _create_minimal_rda_project(folder: Path, *, with_excel=True):
    folder.mkdir(parents=True, exist_ok=True)
    gds_path = folder / 'demo.gds'
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    top.add(gdstk.rectangle((0, 0), (100, 100), layer=100, datatype=0))
    top.add(gdstk.rectangle((20, 20), (80, 40), layer=10, datatype=0))
    lib.write_gds(str(gds_path))

    proj_path = folder / 'demo.dshift.json'
    proj_path.write_text(
        json.dumps({
            'schema_version': 5,
            'gds_path': 'demo.gds',
            'top_cell': 'TOP',
            'parameters': {'min_line_width_um': 10.0, 'min_line_spacing_um': 10.0},
            'roles': {'100/0': '封装边框', '10/0': '固定RDL'},
        }, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    excel_dir = folder / 'RealDataAnalyse' / 'Excel'
    excel_dir.mkdir(parents=True, exist_ok=True)
    if with_excel:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Measurements'
        ws.append(['package_id', 'die', 'dx_um', 'dy_um', 'angle_deg', 'package_x_um', 'package_y_um'])
        ws.append(['P1', 1, 1.0, 0.5, 0.0, 0.0, 0.0])
        ws.append(['P2', 1, -1.0, 0.5, 0.0, 200.0, 0.0])
        wb.save(excel_dir / 'die1.xlsx')
    # Save manifest with explicit dies=1 and non-zero saved workers/memory so tests verify session-local override.
    (folder / 'RealDataAnalyse' / 'RealDataAnalyse.project.json').write_text(
        json.dumps({
            'schema': 1,
            'project': 'demo.dshift.json',
            'controls': {'dies': 1, 'workers': 12, 'memory': 8192, 'retries': 1, 'timeout': 0},
        }, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    return folder


class TestV159StartupConfigParsing(unittest.TestCase):
    def test_defaults_and_backward_compatibility(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobA')
            with patch.dict(os.environ, _clean_env(), clear=True):
                # 1. Missing startup file -> all False/None, zero warnings
                empty = load_startup_config('real_data', base_dir=root)
                self.assertFalse(empty.enabled)
                self.assertFalse(empty.auto_create_task)
                self.assertFalse(empty.auto_compute_panel)
                self.assertFalse(empty.auto_close_on_finish)
                self.assertIsNone(empty.workers)
                self.assertIsNone(empty.memory_mb)
                self.assertEqual(empty.warning, '')

                # 2. Legacy startup JSON without new fields -> backward compatible defaults, zero warnings
                cfg_file = root / 'RealDataAnalyse.startup.json'
                cfg_file.write_text(json.dumps({
                    'auto_open': True,
                    'project': str(proj),
                    'link': False,
                }), encoding='utf-8')
                legacy = load_startup_config('real_data', base_dir=root)
                self.assertTrue(legacy.enabled)
                self.assertFalse(legacy.auto_create_task)
                self.assertFalse(legacy.auto_compute_panel)
                self.assertFalse(legacy.auto_close_on_finish)
                self.assertIsNone(legacy.workers)
                self.assertIsNone(legacy.memory_mb)
                self.assertEqual(legacy.warning, '')

    def test_auto_open_false_disables_all_automation_even_with_env(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobA')
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': False,
                'project': str(proj),
                'initial_tab': 'task',
                'auto_create_task': True,
                'auto_compute_panel': True,
                'workers': 4,
                'memory_mb': 4096,
            }), encoding='utf-8')
            env = _clean_env(
                PLP_WF_AUTO_CREATE_TASK='1',
                PLP_WF_AUTO_COMPUTE_PANEL='true',
                PLP_WF_WORKERS='8',
                PLP_WF_MEMORY_LIMIT_GB='16.0',
            )
            with patch.dict(os.environ, env, clear=True):
                cfg = load_startup_config('real_data', base_dir=root)
                self.assertFalse(cfg.enabled)
                self.assertEqual(cfg.initial_tab, 'task')
                self.assertFalse(cfg.auto_create_task)
                self.assertFalse(cfg.auto_compute_panel)
                self.assertFalse(cfg.auto_close_on_finish)
                self.assertIsNone(cfg.workers)
                self.assertIsNone(cfg.memory_mb)
                self.assertEqual(cfg.warning, '')

    def test_json_fields_precedence_over_env_and_auto_close_default(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobA')
            cfg_file = root / 'RealDataAnalyse.startup.json'

            # JSON omits new fields -> falls back cleanly to PLP_WF_* env vars
            cfg_file.write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
            }), encoding='utf-8')
            env = _clean_env(
                PLP_WF_AUTO_CREATE_TASK='true',
                PLP_WF_AUTO_COMPUTE_PANEL='1',
                PLP_WF_WORKERS='6',
                PLP_WF_MEMORY_LIMIT_GB='2.5',
            )
            with patch.dict(os.environ, env, clear=True):
                cfg = load_startup_config('real_data', base_dir=root)
                self.assertTrue(cfg.enabled)
                self.assertTrue(cfg.auto_create_task)
                self.assertTrue(cfg.auto_compute_panel)
                self.assertTrue(cfg.auto_close_on_finish)  # defaults to auto_compute_panel
                self.assertEqual(cfg.workers, 6)
                self.assertEqual(cfg.memory_mb, 2560)
                self.assertEqual(cfg.warning, '')

            # Explicit JSON fields win over env (including explicit false & auto_close_on_finish=false)
            cfg_file.write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'auto_create_task': True,
                'auto_compute_panel': True,
                'auto_close_on_finish': False,
                'workers': 2,
                'memory_mb': 1536,
            }), encoding='utf-8')
            with patch.dict(os.environ, env, clear=True):
                cfg2 = load_startup_config('real_data', base_dir=root)
                self.assertTrue(cfg2.auto_create_task)
                self.assertTrue(cfg2.auto_compute_panel)
                self.assertFalse(cfg2.auto_close_on_finish)
                self.assertEqual(cfg2.workers, 2)
                self.assertEqual(cfg2.memory_mb, 1536)
                self.assertEqual(cfg2.warning, '')

            # Explicit JSON auto_create_task=false overrides env PLP_WF_AUTO_CREATE_TASK=true
            cfg_file.write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'auto_create_task': False,
                'auto_compute_panel': False,
                'workers': 0,
                'memory_mb': 0,
            }), encoding='utf-8')
            with patch.dict(os.environ, env, clear=True):
                cfg3 = load_startup_config('real_data', base_dir=root)
                self.assertFalse(cfg3.auto_create_task)
                self.assertFalse(cfg3.auto_compute_panel)
                self.assertFalse(cfg3.auto_close_on_finish)
                self.assertIsNone(cfg3.workers)
                self.assertIsNone(cfg3.memory_mb)
                self.assertEqual(cfg3.warning, '')

            # JSON null for workers/memory_mb falls back to env, while invalid JSON bool falls back to safe False
            cfg_file.write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'auto_create_task': 'maybe',
                'auto_compute_panel': 'maybe',
                'workers': None,
                'memory_mb': None,
            }), encoding='utf-8')
            with patch.dict(os.environ, env, clear=True):
                cfg4 = load_startup_config('real_data', base_dir=root)
                self.assertFalse(cfg4.auto_create_task)
                self.assertFalse(cfg4.auto_compute_panel)
                self.assertEqual(cfg4.workers, 6)
                self.assertEqual(cfg4.memory_mb, 2560)
                self.assertTrue(cfg4.warning)

            # Section-scoped real_data overrides top-level & env cleanly
            cfg_file.write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'auto_create_task': False,
                'workers': 1,
                'RealDataAnalyse': {
                    'auto_create_task': True,
                    'auto_compute_panel': False,
                    'workers': 5,
                    'memory_mb': 3072,
                },
            }), encoding='utf-8')
            with patch.dict(os.environ, env, clear=True):
                cfg5 = load_startup_config('real_data', base_dir=root)
                self.assertTrue(cfg5.auto_create_task)
                self.assertFalse(cfg5.auto_compute_panel)
                self.assertEqual(cfg5.workers, 5)
                self.assertEqual(cfg5.memory_mb, 3072)

    def test_out_of_range_and_malformed_workers_memory_fallback_safely(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobA')
            cfg_file = root / 'RealDataAnalyse.startup.json'

            # Invalid JSON values (including fractional sub-threshold -0.4/0.4/127.6) -> safely fall back to None with warning
            for bad_w, bad_m in (
                (-4, -512),
                (999, 64),
                (True, False),
                ('abc', 'nan'),
                (3.5, 99999999),
                (0.4, -0.4),
                (-0.3, 127.6),
            ):
                cfg_file.write_text(json.dumps({
                    'auto_open': True,
                    'project': str(proj),
                    'workers': bad_w,
                    'memory_mb': bad_m,
                }), encoding='utf-8')
                with patch.dict(os.environ, _clean_env(), clear=True):
                    cfg = load_startup_config('real_data', base_dir=root)
                    self.assertTrue(cfg.enabled)
                    self.assertIsNone(cfg.workers, f'bad_w={bad_w!r}')
                    self.assertIsNone(cfg.memory_mb, f'bad_m={bad_m!r}')
                    self.assertTrue(cfg.warning)

            # Invalid env values -> safely fall back to None without raising
            for env_w, env_gb in (
                ('0', '0'),
                ('-3', '-2.0'),
                ('128', '0.05'),
                ('3.5', '99999'),
                ('notanint', 'nan'),
                ('', 'inf'),
            ):
                with patch.dict(os.environ, _clean_env(PLP_WF_WORKERS=env_w, PLP_WF_MEMORY_LIMIT_GB=env_gb), clear=True):
                    defaults = load_env_automation_defaults()
                    self.assertIsNone(defaults['workers'], f'env_w={env_w!r}')
                    self.assertIsNone(defaults['memory_mb'], f'env_gb={env_gb!r}')

    def test_die_shift_app_ignores_realdata_automation_env(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobA')
            (root / SHARED_CONFIG_NAME).write_text(json.dumps({
                'auto_open': True,
                'project': str(proj / 'demo.dshift.json'),
            }), encoding='utf-8')
            env = _clean_env(
                PLP_WF_AUTO_CREATE_TASK='1',
                PLP_WF_AUTO_COMPUTE_PANEL='1',
                PLP_WF_WORKERS='4',
                PLP_WF_MEMORY_LIMIT_GB='4.0',
            )
            with patch.dict(os.environ, env, clear=True):
                cfg = load_startup_config('die_shift', base_dir=root)
                self.assertTrue(cfg.enabled)
                self.assertFalse(cfg.auto_create_task)
                self.assertFalse(cfg.auto_compute_panel)
                self.assertFalse(cfg.auto_close_on_finish)
                # V183+: app=='die_shift' also honors PLP_WF_WORKERS / PLP_WF_MEMORY_LIMIT_GB quotas.
                self.assertEqual(cfg.workers, 4)
                self.assertEqual(cfg.memory_mb, 4096)


class TestV159GuiStartupAutomation(unittest.TestCase):
    def setUp(self):
        self.app = _ensure_qapp()

    def _make_window(self):
        win = Window()
        win.timer.stop()
        return win

    def _close_window(self, win):
        if not getattr(win, '_closed', False):
            win.timer.stop()
            win.close()
        self.app.processEvents()

    def test_default_open_does_not_trigger_import_or_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobDefault', with_excel=True)
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'link': False,
            }), encoding='utf-8')
            with patch.dict(os.environ, _clean_env(), clear=True):
                win = self._make_window()
                try:
                    with patch.object(win, 'do_import', wraps=win.do_import) as mock_import, \
                         patch.object(win, 'do_run', wraps=win.do_run) as mock_run:
                        apply_startup_config(win, base_dir=root)
                        ok = _wait_until(self.app, lambda: win.project_root is not None and win.worker is None)
                        self.assertTrue(ok)
                        # Pump extra ticks to ensure no delayed automation triggers
                        for _ in range(5):
                            self.app.processEvents()
                            time.sleep(0.02)
                        mock_import.assert_not_called()
                        mock_run.assert_not_called()
                        self.assertFalse(win._closed)
                        self.assertEqual(win.workers.value(), 12)
                        self.assertEqual(win.memory.value(), 8192)
                finally:
                    self._close_window(win)

    def test_auto_create_task_only_stops_on_task_tab_for_human_confirmation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobCreateOnly', with_excel=True)
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'link': False,
                'initial_tab': 'info',
                'auto_create_task': True,
                'auto_compute_panel': False,
                'workers': 4,
                'memory_mb': 2048,
            }), encoding='utf-8')
            with patch.dict(os.environ, _clean_env(), clear=True):
                win = self._make_window()
                try:
                    with patch.object(win, 'do_run', wraps=win.do_run) as mock_run:
                        apply_startup_config(win, base_dir=root)
                        # Wait until open_folder -> do_import finishes and writes SQLite task db
                        ok = _wait_until(
                            self.app,
                            lambda: bool(win.database.text()) and Path(win.database.text()).is_file() and win.worker is None,
                        )
                        self.assertTrue(ok, f'Import did not complete; log={win.log_view.toPlainText()}')
                        for _ in range(5):
                            self.app.processEvents()
                            time.sleep(0.02)
                        self.assertIs(win.tabs.currentWidget(), win.task_tab)
                        self.assertEqual(win.workers.value(), 4)
                        self.assertEqual(win.memory.value(), 2048)
                        mock_run.assert_not_called()
                        self.assertFalse(win._closed)
                finally:
                    self._close_window(win)

    def test_auto_create_and_auto_compute_suppresses_modal_and_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobAutoRun', with_excel=True)
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'link': False,
                'auto_create_task': True,
                'auto_compute_panel': True,
                'workers': 3,
                'memory_mb': 1024,
            }), encoding='utf-8')
            captured = {}

            class _FakeRunner:
                def __init__(self, **kwargs):
                    captured.update(kwargs)

                def run(self):
                    out = Path(captured['output'])
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(b'OAS')
                    return {'state': 'completed', 'output': str(out)}

            with patch.dict(os.environ, _clean_env(), clear=True), \
                 patch('RealDataAnalyse.gui.Runner', _FakeRunner), \
                 patch.object(W.QMessageBox, 'information', side_effect=AssertionError('must not show modal QMessageBox')):
                win = self._make_window()
                try:
                    apply_startup_config(win, base_dir=root)
                    closed = _wait_until(self.app, lambda: win._closed is True, timeout=10.0)
                    self.assertTrue(closed, f'Window did not auto-close; log={win.log_view.toPlainText()}')
                    self.assertEqual(captured.get('workers'), 3)
                    self.assertEqual(captured.get('memory_mb'), 1024)
                    self.assertIsNone(win.completion_dialog, 'Modal completion dialog must not be shown in automated mode')
                    self.assertTrue(Path(captured['output']).is_file())
                    # Audit #2: transient Workbench budget must NOT permanently clobber saved project controls!
                    saved_proj = json.loads((proj / 'RealDataAnalyse' / 'RealDataAnalyse.project.json').read_text(encoding='utf-8'))
                    self.assertEqual(saved_proj['controls']['workers'], 12)
                    self.assertEqual(saved_proj['controls']['memory'], 8192)
                finally:
                    self._close_window(win)

    def test_auto_compute_completed_with_errors_auto_closes_and_shuts_down_backends(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobWarnClose', with_excel=True)
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'link': False,
                'auto_create_task': True,
                'auto_compute_panel': True,
            }), encoding='utf-8')
            shutdown_called = []

            class _WarnRunner:
                def __init__(self, **kwargs):
                    self.output = kwargs['output']

                def run(self):
                    out = Path(self.output)
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(b'OAS')
                    return {'state': 'completed_with_errors', 'output': str(out)}

            with patch.dict(os.environ, _clean_env(), clear=True), \
                 patch('RealDataAnalyse.gui.Runner', _WarnRunner), \
                 patch('RealDataAnalyse.transport.has_linked_backends', return_value=True), \
                 patch('RealDataAnalyse.transport.linked_backend_names', return_value=['[方案一]DieShiftAnalyze']), \
                 patch('RealDataAnalyse.transport.shutdown_linked_backends', side_effect=lambda **kw: shutdown_called.append(True)):
                win = self._make_window()
                try:
                    apply_startup_config(win, base_dir=root)
                    closed = _wait_until(self.app, lambda: win._closed is True, timeout=10.0)
                    self.assertTrue(closed)
                    self.assertIsNone(win.completion_dialog)
                    self.assertEqual(shutdown_called, [True])
                finally:
                    self._close_window(win)

    def test_import_failure_and_open_link_failure_and_compute_without_create(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Async do_import failure stops chain without calling do_run and keeps window open
            proj1 = _create_minimal_rda_project(root / 'JobBadImport', with_excel=True)
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': True,
                'project': str(proj1),
                'link': False,
                'auto_create_task': True,
                'auto_compute_panel': True,
            }), encoding='utf-8')
            with patch.dict(os.environ, _clean_env(), clear=True), \
                 patch('RealDataAnalyse.gui.import_files', side_effect=ValueError('corrupt excel')):
                win = self._make_window()
                try:
                    with patch.object(win, 'do_run', wraps=win.do_run) as mock_run:
                        apply_startup_config(win, base_dir=root)
                        ok = _wait_until(self.app, lambda: '自动创建任务失败' in win.log_view.toPlainText() and win.worker is None)
                        self.assertTrue(ok)
                        mock_run.assert_not_called()
                        self.assertFalse(win._closed)
                finally:
                    self._close_window(win)

            # 2. open_folder link=True failure aborts automation cleanly without calling do_import or do_run
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': True,
                'project': str(proj1),
                'link': True,
                'auto_create_task': True,
                'auto_compute_panel': True,
            }), encoding='utf-8')
            with patch.dict(os.environ, _clean_env(), clear=True):
                win = self._make_window()
                try:
                    with patch.object(win, 'linked_project', side_effect=RuntimeError('backend unreachable')), \
                         patch.object(win, 'do_import', wraps=win.do_import) as mock_imp, \
                         patch.object(win, 'do_run', wraps=win.do_run) as mock_run:
                        apply_startup_config(win, base_dir=root)
                        ok = _wait_until(self.app, lambda: '自动任务流程已取消' in win.log_view.toPlainText() and win.worker is None)
                        self.assertTrue(ok)
                        mock_imp.assert_not_called()
                        mock_run.assert_not_called()
                        self.assertFalse(win._closed)
                finally:
                    self._close_window(win)

            # 3. auto_compute_panel=True with auto_create_task=False warns explicitly and stays open
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': True,
                'project': str(proj1),
                'link': False,
                'auto_create_task': False,
                'auto_compute_panel': True,
            }), encoding='utf-8')
            with patch.dict(os.environ, _clean_env(), clear=True):
                win = self._make_window()
                try:
                    with patch.object(win, 'do_run', wraps=win.do_run) as mock_run:
                        apply_startup_config(win, base_dir=root)
                        ok = _wait_until(self.app, lambda: '需配合 auto_create_task=true' in win.log_view.toPlainText() and win.worker is None)
                        self.assertTrue(ok)
                        mock_run.assert_not_called()
                        self.assertFalse(win._closed)
                finally:
                    self._close_window(win)

    def test_cli_project_with_sibling_hint_json_still_honors_env_automation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobCliEnv', with_excel=True)
            # Sibling startup JSON provides initial_tab only (no auto_open: false)
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'initial_tab': 'task',
            }), encoding='utf-8')
            env = _clean_env(
                PLP_WF_AUTO_CREATE_TASK='1',
                PLP_WF_AUTO_COMPUTE_PANEL='0',
                PLP_WF_WORKERS='5',
                PLP_WF_MEMORY_LIMIT_GB='2.0',
            )
            with patch.dict(os.environ, env, clear=True):
                win = self._make_window()
                try:
                    with patch.object(win, 'open_folder', return_value=None) as mock_open:
                        apply_startup_config(win, project=str(proj), base_dir=root)
                        ok = _wait_until(self.app, lambda: mock_open.called)
                        self.assertTrue(ok)
                        _, kwargs = mock_open.call_args
                        auto = kwargs.get('automation')
                        self.assertIsInstance(auto, dict)
                        self.assertTrue(auto['auto_create_task'])
                        self.assertFalse(auto['auto_compute_panel'])
                        self.assertEqual(auto['workers'], 5)
                        self.assertEqual(auto['memory_mb'], 2048)
                finally:
                    self._close_window(win)

    def test_auto_compute_with_auto_close_false_and_completed_with_errors_keeps_or_closes_correctly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobStayOpen', with_excel=True)
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'link': False,
                'auto_create_task': True,
                'auto_compute_panel': True,
                'auto_close_on_finish': False,
            }), encoding='utf-8')
            ran = []

            class _WarnRunner:
                def __init__(self, **kwargs):
                    self.output = kwargs['output']

                def run(self):
                    ran.append(True)
                    return {'state': 'completed_with_errors', 'output': self.output}

            with patch.dict(os.environ, _clean_env(), clear=True), \
                 patch('RealDataAnalyse.gui.Runner', _WarnRunner):
                win = self._make_window()
                try:
                    apply_startup_config(win, base_dir=root)
                    ok = _wait_until(self.app, lambda: bool(ran) and win.worker is None, timeout=10.0)
                    self.assertTrue(ok)
                    for _ in range(5):
                        self.app.processEvents()
                        time.sleep(0.02)
                    self.assertIsNone(win.completion_dialog)
                    self.assertFalse(win._closed, 'auto_close_on_finish=False must keep window open')
                finally:
                    self._close_window(win)

    def test_missing_measurement_files_skips_import_and_compute_safely(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobEmptyExcel', with_excel=False)
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'link': False,
                'auto_create_task': True,
                'auto_compute_panel': True,
            }), encoding='utf-8')
            with patch.dict(os.environ, _clean_env(), clear=True):
                win = self._make_window()
                try:
                    with patch.object(win, 'do_import', wraps=win.do_import) as mock_import, \
                         patch.object(win, 'do_run', wraps=win.do_run) as mock_run:
                        apply_startup_config(win, base_dir=root)
                        ok = _wait_until(
                            self.app,
                            lambda: '未发现可用的测量' in win.log_view.toPlainText() and win.worker is None,
                        )
                        self.assertTrue(ok, f'Expected warning missing; log={win.log_view.toPlainText()}')
                        self.assertIs(win.tabs.currentWidget(), win.task_tab)
                        mock_import.assert_not_called()
                        mock_run.assert_not_called()
                        self.assertFalse(win._closed)
                finally:
                    self._close_window(win)

    def test_compute_failure_keeps_window_open_for_troubleshooting(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _create_minimal_rda_project(root / 'JobFailRun', with_excel=True)
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'link': False,
                'auto_create_task': True,
                'auto_compute_panel': True,
            }), encoding='utf-8')

            class _FailingRunner:
                def __init__(self, **kwargs):
                    pass

                def run(self):
                    raise RuntimeError('simulated panel failure')

            with patch.dict(os.environ, _clean_env(), clear=True), \
                 patch('RealDataAnalyse.gui.Runner', _FailingRunner):
                win = self._make_window()
                try:
                    apply_startup_config(win, base_dir=root)
                    ok = _wait_until(
                        self.app,
                        lambda: '窗口保持打开' in win.log_view.toPlainText() and win.worker is None,
                        timeout=10.0,
                    )
                    self.assertTrue(ok, f'Expected failure log missing; log={win.log_view.toPlainText()}')
                    self.assertTrue(win.progress.failed)
                    self.assertIn('simulated panel failure', win.log_view.toPlainText())
                    self.assertFalse(win._closed, 'Window must remain open when compute fails')
                finally:
                    self._close_window(win)


if __name__ == '__main__':
    unittest.main()
