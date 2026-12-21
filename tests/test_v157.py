"""V157 tests: Scheme 1 sibling discovery, Workbench backend_dirs/env & initial_tab, and hidden/background backend launch."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from die_shift_studio.startup_config import SHARED_CONFIG_NAME, load_startup_config
from RealDataAnalyse.transport import (
    BACKEND_DIE_SHIFT,
    BACKEND_DIE_WARP,
    BACKEND_LAYER,
    Transport,
    _clean_child_env,
    _fresh_endpoint_pid,
    _lower_backend_windows_win32,
    _windows_hidden_startupinfo,
    env_backend_dir,
    resolve_app,
)

_WORKBENCH_ENV_KEYS = (
    'DIE_SHIFT_WORKBENCH',
    'PLP_WF_WORKSPACE',
    'PLP_WF_NODE_ID',
    'PLP_WF_TOOL_KEY',
    'PLP_WF_STARTUP_CONFIG',
    'PLP_WF_INITIAL_TAB',
    'PLP_WF_BACKEND_DIR_DIESHIFT',
    'PLP_WF_BACKEND_DIR_METHOD',
    'PLP_WF_BACKEND_DIR_DIEWARP',
    'RDA_SHOW_BACKEND_GUI',
    'RDA_HIDDEN_BACKEND',
)


def _clean_wb_env(**overrides):
    env = {k: v for k, v in os.environ.items() if k not in _WORKBENCH_ENV_KEYS}
    env.update(overrides)
    return env


class V157Scheme1DiscoveryAndEnvTests(unittest.TestCase):
    def test_scheme1_sibling_discovery_priority_and_exe_stem_variants(self):
        with tempfile.TemporaryDirectory() as td:
            suite = Path(td) / 'Suite'
            inst = suite / 'RealDataAnalyse'
            inst.mkdir(parents=True)

            # 1) Sibling DieShiftAnalyze/dist discovered when root is standalone RealDataAnalyse folder
            sib_dist = suite / 'DieShiftAnalyze' / 'dist'
            sib_dist.mkdir(parents=True)
            exe_sib_dist_99 = sib_dist / 'DieShiftAnalyze_V99.exe'
            exe_sib_dist_157 = sib_dist / 'DieShiftAnalyze_V157.exe'
            exe_sib_dist_bad = sib_dist / 'DieShiftAnalyze_V999_bak.exe'
            exe_sib_dist_99.write_bytes(b'MZ')
            exe_sib_dist_157.write_bytes(b'MZ')
            exe_sib_dist_bad.write_bytes(b'MZ')

            with patch.dict(os.environ, _clean_wb_env(), clear=True), \
                 patch('RealDataAnalyse.transport.installation', return_value=inst), \
                 patch('RealDataAnalyse.transport._current_version_number', return_value=160):
                for frozen in (True, False):
                    with patch('RealDataAnalyse.transport.sys.frozen', frozen, create=True):
                        self.assertEqual(resolve_app(BACKEND_DIE_SHIFT).resolve(), exe_sib_dist_157.resolve())

            # 2) Sibling DieShiftAnalyze/ takes priority over DieShiftAnalyze/dist/
            sib = suite / 'DieShiftAnalyze'
            exe_sib = sib / 'Die_Shift_Analyze_V156.exe'
            exe_sib.write_bytes(b'MZ')
            with patch.dict(os.environ, _clean_wb_env(), clear=True), \
                 patch('RealDataAnalyse.transport.installation', return_value=inst):
                with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                    self.assertEqual(resolve_app(BACKEND_DIE_SHIFT).resolve(), exe_sib.resolve())
                # Unfrozen with main.py in sibling DieShiftAnalyze/ finds main.py
                sib_main = sib / 'main.py'
                sib_main.write_text('# dsa main\n', encoding='utf-8')
                with patch('RealDataAnalyse.transport.sys.frozen', False, create=True):
                    self.assertEqual(resolve_app(BACKEND_DIE_SHIFT).resolve(), sib_main.resolve())

            # 3) root / 'DieShiftAnalyze' / 'dist' beats root.parent / 'DieShiftAnalyze'
            child_dist = inst / 'DieShiftAnalyze' / 'dist'
            child_dist.mkdir(parents=True)
            exe_child_dist = child_dist / 'DieShiftAnalyzeV155.exe'
            exe_child_dist.write_bytes(b'MZ')
            with patch.dict(os.environ, _clean_wb_env(), clear=True), \
                 patch('RealDataAnalyse.transport.installation', return_value=inst), \
                 patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_DIE_SHIFT).resolve(), exe_child_dist.resolve())

            # 4) root / 'DieShiftAnalyze' beats root / 'DieShiftAnalyze' / 'dist'
            exe_child = inst / 'DieShiftAnalyze' / 'DieShiftAnalyze.exe'
            exe_child.write_bytes(b'MZ')
            with patch.dict(os.environ, _clean_wb_env(), clear=True), \
                 patch('RealDataAnalyse.transport.installation', return_value=inst), \
                 patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_DIE_SHIFT).resolve(), exe_child.resolve())

            # 5) root itself has highest priority; equal version prefers Die_Shift_Analyze over DieShiftAnalyze
            exe_root_alt = inst / 'DieShiftAnalyze_V157.exe'
            exe_root_std = inst / 'Die_Shift_Analyze_V157.exe'
            exe_root_alt.write_bytes(b'MZ')
            exe_root_std.write_bytes(b'MZ')
            with patch.dict(os.environ, _clean_wb_env(), clear=True), \
                 patch('RealDataAnalyse.transport.installation', return_value=inst), \
                 patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_DIE_SHIFT).resolve(), exe_root_std.resolve())

            # 6) Explicit app_dir pointing at suite root also finds suite/DieShiftAnalyze/
            with patch.dict(os.environ, _clean_wb_env(), clear=True), \
                 patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_DIE_SHIFT, suite).resolve(), exe_sib.resolve())

            # 7) Foreign Suite/main.py (e.g. Workbench) and RealDataAnalyse/main.py must not shadow DieShiftAnalyze/main.py
            (suite / 'main.py').write_text('# workbench main\n', encoding='utf-8')
            (inst / 'main.py').write_text('# realdata main\n', encoding='utf-8')
            (inst / 'gui.py').write_text('# realdata gui\n', encoding='utf-8')
            (inst / 'transport.py').write_text('# realdata transport\n', encoding='utf-8')
            with patch.dict(os.environ, _clean_wb_env(), clear=True), \
                 patch('RealDataAnalyse.transport.sys.frozen', False, create=True):
                self.assertEqual(resolve_app(BACKEND_DIE_SHIFT, suite).resolve(), sib_main.resolve())
                with patch('RealDataAnalyse.transport.installation', return_value=inst):
                    # inst has child DieShiftAnalyze/DieShiftAnalyze.exe; remove child exe & check sibling main.py
                    exe_root_std.unlink()
                    exe_root_alt.unlink()
                    exe_child.unlink()
                    exe_child_dist.unlink()
                    self.assertEqual(resolve_app(BACKEND_DIE_SHIFT).resolve(), sib_main.resolve())

    def test_env_backend_dirs_resolve_all_three_schemes_and_ignore_invalid(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_inst = root / 'Standalone'
            empty_inst.mkdir()
            d_shift = root / 'custom_s1'
            d_method = root / 'custom_s2'
            d_warp = root / 'custom_s3'
            for d in (d_shift, d_method, d_warp):
                d.mkdir()
            e1 = d_shift / 'Die_Shift_Analyze_V157.exe'
            e2 = d_method / 'DieShiftMethod_V9.exe'
            e3 = d_warp / 'DieWarpStudio_V30.exe'
            for e in (e1, e2, e3):
                e.write_bytes(b'MZ')

            env = _clean_wb_env(
                PLP_WF_BACKEND_DIR_DIESHIFT=str(d_shift),
                PLP_WF_BACKEND_DIR_METHOD=str(d_method),
                PLP_WF_BACKEND_DIR_DIEWARP=str(d_warp),
            )
            with patch.dict(os.environ, env, clear=True), \
                 patch('RealDataAnalyse.transport.installation', return_value=empty_inst), \
                 patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(env_backend_dir(BACKEND_DIE_SHIFT), str(d_shift.resolve()))
                self.assertEqual(env_backend_dir(BACKEND_LAYER), str(d_method.resolve()))
                self.assertEqual(env_backend_dir(BACKEND_DIE_WARP), str(d_warp.resolve()))
                self.assertEqual(resolve_app(BACKEND_DIE_SHIFT).resolve(), e1.resolve())
                self.assertEqual(resolve_app(BACKEND_LAYER).resolve(), e2.resolve())
                self.assertEqual(resolve_app(BACKEND_DIE_WARP).resolve(), e3.resolve())

            # Invalid/empty env dir falls back cleanly to sibling discovery
            sib_s1 = root / 'DieShiftAnalyze'
            sib_s1.mkdir()
            e1_sib = sib_s1 / 'DieShiftAnalyze_V157.exe'
            e1_sib.write_bytes(b'MZ')
            bad_dir = root / 'empty_env_dir'
            bad_dir.mkdir()
            with patch.dict(os.environ, _clean_wb_env(PLP_WF_BACKEND_DIR_DIESHIFT=str(bad_dir)), clear=True), \
                 patch('RealDataAnalyse.transport.installation', return_value=empty_inst), \
                 patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_DIE_SHIFT).resolve(), e1_sib.resolve())


class V157StartupConfigAndGuiTests(unittest.TestCase):
    def test_startup_config_preserves_initial_tab_and_backend_dirs_when_auto_open_false(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d1 = root / 's1'
            d2 = root / 's2'
            d3 = root / 's3'
            for d in (d1, d2, d3):
                d.mkdir()
            cfg_path = root / 'RealDataAnalyse.startup.json'
            cfg_path.write_text(
                json.dumps({
                    'auto_open': False,
                    'initial_tab': 'task',
                    'backend_dirs': {
                        'DieShiftAnalyze': 's1',
                        'DieShiftMethod': str(d2),
                        'DieWarpStudio': str(d3),
                    },
                }),
                encoding='utf-8',
            )
            cfg = load_startup_config('real_data', base_dir=root)
            self.assertFalse(cfg.enabled)
            self.assertIsNone(cfg.project)
            self.assertEqual(cfg.warning, '')
            self.assertEqual(cfg.initial_tab, 'task')
            self.assertEqual(cfg.backend_dirs, {
                'DieShiftAnalyze': str(d1.resolve()),
                'LayerCompensation': str(d2.resolve()),
                'DieWarpStudio': str(d3.resolve()),
            })

            # Backward compatibility: legacy startup_config.json without new fields emits zero warnings
            cfg_path.unlink()
            (root / SHARED_CONFIG_NAME).write_text(json.dumps({'auto_open': False}), encoding='utf-8')
            old_cfg = load_startup_config('real_data', base_dir=root)
            self.assertFalse(old_cfg.enabled)
            self.assertIsNone(old_cfg.initial_tab)
            self.assertEqual(old_cfg.backend_dirs, {})
            self.assertEqual(old_cfg.warning, '')

            # Malformed backend_dirs paths (NUL / drive-relative) never raise, and section null clears top key
            (root / SHARED_CONFIG_NAME).write_text(
                json.dumps({
                    'auto_open': False,
                    'backend_dirs': {
                        'DieShiftAnalyze': str(d1),
                        'DieWarpStudio': 'bad\x00path',
                        'LayerCompensation': 'C:relative_drive',
                    },
                    'RealDataAnalyse': {
                        'backend_dirs': {'DieShiftAnalyze': None},
                    },
                }),
                encoding='utf-8',
            )
            bad_cfg = load_startup_config('real_data', base_dir=root)
            self.assertFalse(bad_cfg.enabled)
            self.assertEqual(bad_cfg.backend_dirs, {})
            self.assertTrue(bad_cfg.warning)

    def test_gui_initial_tab_and_backend_dir_precedence_over_qsettings(self):
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window, apply_startup_config

        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            standalone = root / 'Standalone'
            standalone.mkdir()
            wb_s1 = root / 'wb_s1'
            env_s1 = root / 'env_s1'
            manual_s1 = root / 'manual_s1'
            stale_s1 = root / 'stale_empty'
            for d in (wb_s1, env_s1, manual_s1, stale_s1):
                d.mkdir()
            (wb_s1 / 'Die_Shift_Analyze_V157.exe').write_bytes(b'MZ')
            (env_s1 / 'Die_Shift_Analyze_V157.exe').write_bytes(b'MZ')
            (manual_s1 / 'Die_Shift_Analyze_V157.exe').write_bytes(b'MZ')

            # 1) Plain standalone launch (no workbench env, no startup.json) -> opens Info tab (index 0)
            with patch.dict(os.environ, _clean_wb_env(), clear=True), \
                 patch('RealDataAnalyse.gui._launched_from_workbench', return_value=False), \
                 patch('RealDataAnalyse.transport.installation', return_value=standalone), \
                 patch('RealDataAnalyse.gui.installation', return_value=standalone), \
                 patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                win = Window()
                try:
                    win.settings.remove('backend')
                    self.assertEqual(win.tabs.currentIndex(), 0)

                    # 2) Blank startup.json with auto_open=false + initial_tab='task' + backend_dirs
                    (standalone / 'RealDataAnalyse.startup.json').write_text(
                        json.dumps({
                            'auto_open': False,
                            'initial_tab': 'task',
                            'backend_dirs': {'DieShiftAnalyze': str(wb_s1)},
                        }),
                        encoding='utf-8',
                    )
                    cfg = apply_startup_config(win, base_dir=standalone)
                    self.assertEqual(cfg.warning, '')
                    self.assertIs(win.tabs.currentWidget(), win.task_tab)
                    self.assertEqual(Path(win.current_backend_dir(BACKEND_DIE_SHIFT)).resolve(), wb_s1.resolve())
                    self.assertIn('工作台目录', win.backend_dir_label.text())
                    # Must NOT have overwritten QSettings!
                    self.assertEqual(
                        str(win.settings.value(f'backend/{win.installation_key}/{BACKEND_DIE_SHIFT}/dir', '') or ''),
                        '',
                    )

                    # 3) Stale/invalid QSettings dir must yield to Workbench startup backend_dirs
                    win.settings.setValue(f'backend/{win.installation_key}/{BACKEND_DIE_SHIFT}/dir', str(stale_s1))
                    self.assertEqual(Path(win.current_backend_dir(BACKEND_DIE_SHIFT)).resolve(), wb_s1.resolve())

                    # 4) Valid manual QSettings dir must win over both startup backend_dirs and env var
                    win.settings.setValue(f'backend/{win.installation_key}/{BACKEND_DIE_SHIFT}/dir', str(manual_s1))
                    with patch.dict(os.environ, _clean_wb_env(PLP_WF_BACKEND_DIR_DIESHIFT=str(env_s1)), clear=True):
                        win.update_backend_status()
                        self.assertEqual(Path(win.current_backend_dir(BACKEND_DIE_SHIFT)).resolve(), manual_s1.resolve())
                        self.assertIn('手动目录', win.backend_dir_label.text())

                    # 5) Clear QSettings & startup backend_dirs -> falls back to PLP_WF_BACKEND_DIR_DIESHIFT
                    win.settings.remove('backend')
                    win.set_startup_backend_dirs({})
                    with patch.dict(os.environ, _clean_wb_env(PLP_WF_BACKEND_DIR_DIESHIFT=str(env_s1)), clear=True):
                        win.update_backend_status()
                        self.assertEqual(Path(win.current_backend_dir(BACKEND_DIE_SHIFT)).resolve(), env_s1.resolve())
                        self.assertIn('工作台目录', win.backend_dir_label.text())
                finally:
                    win.settings.remove('backend')
                    win.close()
                    app.processEvents()

            # 6) PLP_WF_INITIAL_TAB=task or any Workbench env var lands Window() directly on task_tab
            for env_key, env_val in (
                ('PLP_WF_INITIAL_TAB', 'task'),
                ('DIE_SHIFT_WORKBENCH', '1'),
                ('PLP_WF_WORKSPACE', str(root)),
                ('PLP_WF_NODE_ID', 'node-1'),
                ('PLP_WF_TOOL_KEY', 'RealDataAnalyze'),
                ('PLP_WF_STARTUP_CONFIG', str(standalone / 'RealDataAnalyse.startup.json')),
            ):
                with patch.dict(os.environ, _clean_wb_env(**{env_key: env_val}), clear=True), \
                     patch('RealDataAnalyse.transport.installation', return_value=standalone), \
                     patch('RealDataAnalyse.gui.installation', return_value=standalone):
                    w2 = Window()
                    try:
                        self.assertIs(w2.tabs.currentWidget(), w2.task_tab, f'Failed for env {env_key}={env_val}')
                        # Explicit initial_tab='info' still works even under Workbench env
                        w2.apply_initial_tab('info')
                        self.assertIs(w2.tabs.currentWidget(), w2.info_tab)
                    finally:
                        w2.close()
                        app.processEvents()


class V157HiddenAndBackgroundBackendLaunchTests(unittest.TestCase):
    def test_child_env_windows_startupinfo_and_win32_window_lowering(self):
        # 1) Child env marks RDA_HIDDEN_BACKEND=1 for all 3 schemes (frozen & unfrozen)
        with patch.dict(os.environ, _clean_wb_env(), clear=True):
            for backend in (BACKEND_DIE_SHIFT, BACKEND_LAYER, BACKEND_DIE_WARP):
                for frozen in (False, True):
                    with patch('RealDataAnalyse.transport.sys.frozen', frozen, create=True):
                        env = _clean_child_env(backend)
                        self.assertIsInstance(env, dict)
                        self.assertEqual(env.get('RDA_HIDDEN_BACKEND'), '1')
                        if backend == BACKEND_DIE_WARP and sys.platform != 'win32':
                            self.assertEqual(env.get('QT_QPA_PLATFORM'), 'offscreen')

        # Opt-out flag disables hidden hint AND strips any inherited RDA_HIDDEN_BACKEND
        with patch.dict(os.environ, _clean_wb_env(RDA_SHOW_BACKEND_GUI='1', RDA_HIDDEN_BACKEND='1'), clear=True):
            env = _clean_child_env(BACKEND_DIE_SHIFT)
            self.assertNotIn('RDA_HIDDEN_BACKEND', env)

        # Fresh endpoint PID guard rejects stale mtime, old process_created, or PID reuse
        with tempfile.TemporaryDirectory() as td:
            ep = Path(td) / 'ep.json'
            now_ts = time.time()
            ep.write_text(json.dumps({'pid': 424242, 'process_created': now_ts - 100.0}), encoding='utf-8')
            os.utime(ep, (now_ts - 60.0, now_ts - 60.0))
            self.assertIsNone(_fresh_endpoint_pid(ep, now_ts, root_pid=111111))

            # Fresh file but stale process_created -> rejected
            ep.write_text(json.dumps({'pid': 424242, 'process_created': now_ts - 100.0}), encoding='utf-8')
            self.assertIsNone(_fresh_endpoint_pid(ep, now_ts, root_pid=111111))

            # Fresh file + matching process_created -> accepted
            ep.write_text(json.dumps({'pid': 424242, 'process_created': now_ts}), encoding='utf-8')
            with patch('RealDataAnalyse.transport._proc_create_time', return_value=now_ts):
                self.assertEqual(_fresh_endpoint_pid(ep, now_ts, root_pid=111111), 424242)
            # Recycled PID with mismatched actual birth time -> rejected
            with patch('RealDataAnalyse.transport._proc_create_time', return_value=now_ts + 50.0):
                self.assertIsNone(_fresh_endpoint_pid(ep, now_ts, root_pid=111111))

        # 2) Windows STARTUPINFO sets STARTF_USESHOWWINDOW + SW_HIDE (Scheme 2) / SW_SHOWMINNOACTIVE (Scheme 1 & 3)
        class _FakeStartupInfo:
            def __init__(self):
                self.dwFlags = 0
                self.wShowWindow = None

        with patch.dict(os.environ, _clean_wb_env(), clear=True), \
             patch('RealDataAnalyse.transport.os.name', 'nt'), \
             patch('RealDataAnalyse.transport.subprocess.STARTUPINFO', _FakeStartupInfo, create=True), \
             patch('RealDataAnalyse.transport.subprocess.STARTF_USESHOWWINDOW', 0x1, create=True):
            si1 = _windows_hidden_startupinfo(BACKEND_DIE_SHIFT)
            si2 = _windows_hidden_startupinfo(BACKEND_LAYER)
            si3 = _windows_hidden_startupinfo(BACKEND_DIE_WARP)
            self.assertEqual(si1.dwFlags, 0x1)
            self.assertEqual(si1.wShowWindow, 7)
            self.assertEqual(si2.dwFlags, 0x1)
            self.assertEqual(si2.wShowWindow, 0)
            self.assertEqual(si3.dwFlags, 0x1)
            self.assertEqual(si3.wShowWindow, 7)

        # 3) Win32 window lowerer skips own PID/invisible/foreign PIDs and pushes target PIDs to HWND_BOTTOM + SW_SHOWMINNOACTIVE
        own_pid = os.getpid()
        windows = {
            101: dict(pid=own_pid, visible=True, iconic=False),    # RealDataAnalyse itself -> untouched!
            102: dict(pid=88888, visible=True, iconic=False),      # Backend visible window -> lower + minimize!
            103: dict(pid=88888, visible=True, iconic=True),       # Backend already minimized -> lower only!
            104: dict(pid=88888, visible=False, iconic=False),     # Hidden helper window -> untouched!
            105: dict(pid=77777, visible=True, iconic=False),      # Unrelated app -> untouched!
        }
        calls = {'set_pos': [], 'show_async': []}

        class _FakeUser32:
            def EnumWindows(self, cb, lparam):
                for hwnd in list(windows):
                    if not cb(hwnd, lparam):
                        break
                return 1

            def IsWindowVisible(self, hwnd):
                return bool(windows[hwnd]['visible'])

            def IsIconic(self, hwnd):
                return bool(windows[hwnd]['iconic'])

            def GetWindowThreadProcessId(self, hwnd, pid_ptr):
                pid_ptr._obj.value = windows[hwnd]['pid']
                return 1

            def SetWindowPos(self, hwnd, insert_after, x, y, cx, cy, flags):
                calls['set_pos'].append((hwnd, insert_after, flags))
                return 1

            def ShowWindowAsync(self, hwnd, cmd):
                calls['show_async'].append((hwnd, cmd))
                return 1

        handled = _lower_backend_windows_win32({own_pid, 88888}, user32=_FakeUser32())
        self.assertEqual(handled, [102, 103])
        self.assertEqual([(h, ia) for h, ia, _ in calls['set_pos']], [(102, 1), (103, 1)])
        self.assertEqual(calls['show_async'], [(102, 7)])

    def test_scheme1_hidden_measured_subprocess_starts_hidden_and_exits_cleanly_on_shutdown(self):
        """Launch real Scheme 1 DieShiftAnalyze via RDA_HIDDEN_BACKEND=1 and verify hidden GUI + clean app.shutdown."""
        with tempfile.TemporaryDirectory() as td:
            ep = Path(td) / 'endpoint-hidden-v157.json'
            status_file = Path(td) / 'window_visible.json'
            probe_script = '\n'.join([
                'import json, sys',
                'from pathlib import Path',
                'from die_shift_studio import gui',
                'from die_shift_studio.qt_compat import QtCore',
                'orig_mw = gui.MainWindow',
                'def _wrap(*a, **kw):',
                '    w = orig_mw(*a, **kw)',
                '    def _dump():',
                '        Path(sys.argv[1]).write_text(',
                '            json.dumps({"visible": bool(w.isVisible()), "hidden_flag": bool(getattr(w, "_hidden_measured", False))}),',
                '            encoding="utf-8",',
                '        )',
                '    QtCore.QTimer.singleShot(250, _dump)',
                '    return w',
                'gui.MainWindow = _wrap',
                'raise SystemExit(gui.launch(measured=True, ipc_endpoint=sys.argv[2]))',
            ])
            env = _clean_wb_env(RDA_HIDDEN_BACKEND='1', QT_QPA_PLATFORM='offscreen')
            proc = subprocess.Popen(
                [sys.executable, '-c', probe_script, str(status_file), str(ep)],
                cwd=str(ROOT),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                t = Transport(ep, timeout=5, backend=BACKEND_DIE_SHIFT)
                deadline = time.monotonic() + 20.0
                ping_ok = False
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        out, err = proc.communicate(timeout=2)
                        self.fail(f'Hidden DieShiftAnalyze exited early (rc={proc.returncode}): {out}\n{err}')
                    if ep.is_file():
                        try:
                            rep = t.request('ping', retries=0)
                            if rep.get('result', {}).get('enabled'):
                                ping_ok = True
                                break
                        except Exception:
                            pass
                    time.sleep(0.15)
                self.assertTrue(ping_ok, 'Hidden DieShiftAnalyze IPC server did not become ready in time')

                # Wait briefly for visibility probe file
                probe_deadline = time.monotonic() + 5.0
                while time.monotonic() < probe_deadline and not status_file.is_file():
                    time.sleep(0.05)
                self.assertTrue(status_file.is_file(), 'Visibility probe did not write status file')
                state = json.loads(status_file.read_text(encoding='utf-8'))
                self.assertTrue(state['hidden_flag'])
                self.assertFalse(state['visible'], 'Scheme 1 linked backend window must remain hidden (isVisible=False)')

                # Graceful app.shutdown must exit the event loop cleanly with rc=0 even though no window was shown
                t.request('app.shutdown', retries=0)
                rc = proc.wait(timeout=15)
                self.assertEqual(rc, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass

    def test_startup_config_with_project_and_plp_wf_startup_config_env_var(self):
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window, apply_startup_config

        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            standalone = root / 'Standalone'
            standalone.mkdir()
            wb_cfg_dir = root / 'WorkbenchCfg'
            wb_cfg_dir.mkdir()
            wb_s1 = root / 'wb_s1'
            wb_s1.mkdir()
            (wb_s1 / 'Die_Shift_Analyze_V157.exe').write_bytes(b'MZ')
            job = root / 'CaseJob'
            job.mkdir()
            (job / 'demo.gds').write_bytes(b'\x00')
            (job / 'demo.dshift.json').write_text(
                json.dumps({'gds_path': 'demo.gds', 'parameters': {}}),
                encoding='utf-8',
            )
            cfg_file = wb_cfg_dir / 'RealDataAnalyse.startup.json'
            cfg_file.write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(job),
                    'link': False,
                    'backend': 'DieShiftAnalyze',
                    'initial_tab': 'task',
                    'backend_dirs': {'DieShiftAnalyze': str(wb_s1)},
                }),
                encoding='utf-8',
            )

            with patch.dict(os.environ, _clean_wb_env(PLP_WF_STARTUP_CONFIG=str(cfg_file)), clear=True), \
                 patch('RealDataAnalyse.transport.installation', return_value=standalone), \
                 patch('RealDataAnalyse.gui.installation', return_value=standalone), \
                 patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                win = Window()
                try:
                    win.settings.remove('backend')
                    opened = []
                    with patch.object(win, 'open_folder', side_effect=lambda p, **kw: opened.append((p, kw))):
                        cfg = apply_startup_config(win)
                        app.processEvents()
                    self.assertTrue(cfg.enabled)
                    self.assertEqual(cfg.warning, '')
                    self.assertEqual(cfg.initial_tab, 'task')
                    self.assertIs(win.tabs.currentWidget(), win.task_tab)
                    self.assertEqual(Path(win.current_backend_dir(BACKEND_DIE_SHIFT)).resolve(), wb_s1.resolve())
                    self.assertEqual(len(opened), 1)
                    self.assertEqual(Path(opened[0][0]).resolve(), job.resolve())
                finally:
                    win.settings.remove('backend')
                    win.close()
                    app.processEvents()

    def test_transport_launch_passes_hidden_env_and_triggers_win32_suppressor(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe_dir = root / 'DieWarpStudio'
            exe_dir.mkdir()
            (exe_dir / 'DieWarpStudio_V30.exe').write_bytes(b'MZ')
            proj = root / 'job' / 'demo.dwarp.json'
            proj.parent.mkdir(parents=True)
            proj.write_text(json.dumps({'gds_path': 'demo.gds', 'parameters': {}}), encoding='utf-8')
            ep = root / 'ipc' / 'endpoint-v157-warp.json'

            t = Transport(ep, backend=BACKEND_DIE_WARP, app_dir=exe_dir)
            captured = {}

            class _DummyProc:
                pid = 616161
                def poll(self):
                    return None

            def _fake_popen(cmd, **kwargs):
                captured['cmd'] = cmd
                captured['env'] = kwargs.get('env')
                return _DummyProc()

            suppressed = []
            with patch.dict(os.environ, _clean_wb_env(), clear=True), \
                 patch('RealDataAnalyse.transport.sys.frozen', True, create=True), \
                 patch('RealDataAnalyse.transport.subprocess.Popen', side_effect=_fake_popen), \
                 patch('RealDataAnalyse.transport._suppress_backend_foreground_win32', side_effect=lambda p, e, b, **kw: suppressed.append((p.pid, b))), \
                 patch('RealDataAnalyse.transport.register_linked_backend'):
                pid = t.launch(proj)

            self.assertEqual(pid, 616161)
            self.assertEqual(captured['env'].get('RDA_HIDDEN_BACKEND'), '1')
            self.assertEqual(suppressed, [(616161, BACKEND_DIE_WARP)])


if __name__ == '__main__':
    unittest.main()
