"""V172 regression tests: Linux compatibility, offline BUILD_LINUX.sh, ELF discovery, and no-DISPLAY headless mode."""
import ast
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import gdstk

ROOT = Path(__file__).resolve().parents[1]

from die_shift_studio import __version__
from die_shift_studio.jobs import installation_root
from die_shift_studio.local_ipc import call as ipc_call
from die_shift_studio.startup_config import load_startup_config
from die_shift_studio.worker_health import clean_pyinstaller_env
from RealDataAnalyse.headless import is_headless_argv, is_linux_no_display
from RealDataAnalyse.transport import (
    BACKEND_DIE_SHIFT,
    BACKEND_DIE_WARP,
    BACKEND_LAYER,
    _clean_child_env,
    _ensure_executable,
    _find_backend_exe,
    _is_elf_file,
    installation as rda_installation,
)


def _make_mini_gds(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    # Package border (2/0), chip border (1/0), moving RDL (20/0), moving via (21/0), fixed RDL (10/0), fixed via (11/0)
    top.add(gdstk.rectangle((-500, -300), (500, 300), layer=2, datatype=0))
    top.add(gdstk.rectangle((-100, -100), (100, 100), layer=1, datatype=0))
    top.add(gdstk.rectangle((-20, -20), (40, 20), layer=20, datatype=0))
    top.add(gdstk.regular_polygon((20, 0), 10, 16, layer=21, datatype=0))
    top.add(gdstk.rectangle((0, -20), (260, 20), layer=10, datatype=0))
    top.add(gdstk.regular_polygon((240, 0), 10, 16, layer=11, datatype=0))
    lib.write_gds(str(path))
    return path


def _make_mini_project(folder: Path, name: str = 'LinuxHeadlessCase') -> tuple[Path, Path]:
    gds_path = _make_mini_gds(folder / f'{name}.gds')
    proj_path = folder / f'{name}.dshift.json'
    proj = {
        'schema_version': 5,
        'gds_path': gds_path.name,
        'top_cell': 'TOP',
        'roles': {
            '1/0': '芯片边框',
            '2/0': '封装边框',
            '10/0': '固定RDL',
            '11/0': '固定过孔',
            '20/0': '运动RDL',
            '21/0': '运动过孔',
        },
        'layer_order': ['1/0', '2/0', '20/0', '21/0', '10/0', '11/0'],
        'parameters': {
            'line_width_um': 15.0,
            'line_space_um': 15.0,
            'annulus_um': 5.0,
            'moving_annulus_um': 5.0,
            'single_bound_x_um': 15.0,
            'single_bound_y_um': 15.0,
            'multi_bound_x_um': 15.0,
            'multi_bound_y_um': 15.0,
            'bound_angle_deg': 1.0,
        },
    }
    proj_path.write_text(json.dumps(proj, ensure_ascii=False, indent=2), encoding='utf-8')
    return proj_path, gds_path


def _qt_blocker_env(blocker_dir: Path, base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Create a sitecustomize.py that fails immediately if PyQt5/PyQt6 is imported."""
    blocker_dir.mkdir(parents=True, exist_ok=True)
    (blocker_dir / 'sitecustomize.py').write_text(
        "import sys\n"
        "class _BlockQt:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        top = name.split('.', 1)[0]\n"
        "        if top in ('PyQt5', 'PyQt6', 'PySide6', 'PySide2'):\n"
        "            raise ImportError(f'Qt import forbidden in zero-Qt headless mode: {name}')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockQt())\n",
        encoding='utf-8',
    )
    env = dict(os.environ if base_env is None else base_env)
    for k in ('DISPLAY', 'WAYLAND_DISPLAY', 'QT_QPA_PLATFORM', 'PLP_WF_STARTUP_CONFIG',
              'PLP_WF_HEADLESS', 'DSA_HEADLESS', 'RDA_HEADLESS', 'REALDATA_HEADLESS',
              'PLP_WF_STATUS_FILE', 'PLP_WF_RESULT_FILE', 'PLP_WF_CANCEL_FILE',
              'PLP_WF_JOB_DIR', 'PLP_WF_INPUT_DIR', 'PLP_WF_OUTPUT_DIR', 'PLP_WF_JOB_NAME',
              'REALDATA_CONFIG_PATH', 'REALDATA_LOG_PATH', 'REALDATA_CANCEL_FILE', 'DSA_LOG_PATH'):
        env.pop(k, None)
    existing_pp = env.get('PYTHONPATH', '')
    env['PYTHONPATH'] = f'{blocker_dir}{os.pathsep}{ROOT}' + (f'{os.pathsep}{existing_pp}' if existing_pp else '')
    return env


class TestV172LinuxPackagingAndEnv(unittest.TestCase):
    def test_build_linux_sh_pure_lf_executable_offline_and_syntax_ok(self):
        script = ROOT / 'BUILD_LINUX.sh'
        self.assertTrue(script.is_file())
        raw = script.read_bytes()
        # Must be pure LF (zero CR bytes) and executable
        self.assertNotIn(b'\r', raw)
        self.assertTrue(os.access(script, os.X_OK))
        text = raw.decode('utf-8')
        # Strictly offline: no pip install / curl / wget
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith('#'):
                continue
            self.assertNotIn('pip install', stripped.lower())
            self.assertNotIn('pip3 install', stripped.lower())
            self.assertNotIn('curl ', stripped.lower())
            self.assertNotIn('wget ', stripped.lower())
        res = subprocess.run(['bash', '-n', str(script)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_specs_parse_and_support_linux_and_windows_naming(self):
        for spec_rel in ('Die_Shift_Analyze.spec', 'RealDataAnalyse/RealDataAnalyse.spec'):
            spec_path = ROOT / spec_rel
            src = spec_path.read_text(encoding='utf-8')
            ast.parse(src, filename=str(spec_path))
            self.assertIn("sys.platform.startswith('linux')", src)
            self.assertIn('console=(not is_win)', src)
            self.assertIn('icon=icon_arg', src)
            self.assertIn('__version__', src)

    def test_clean_old_linux_artifacts_preserves_windows_exe(self):
        with tempfile.TemporaryDirectory() as td:
            dist = Path(td) / 'dist'
            dist.mkdir()
            (dist / 'Die_Shift_Analyze').write_bytes(b'\x7fELF')
            (dist / 'Die_Shift_Analyze_V169').write_bytes(b'\x7fELF')
            (dist / 'Die_Shift_Analyze_V170').write_bytes(b'\x7fELF')
            (dist / 'Die_Shift_Analyze_V172').write_bytes(b'\x7fELF')
            (dist / 'Die_Shift_Analyze_V170.exe').write_bytes(b'MZ')
            (dist / 'Die_Shift_Analyze_V172.exe').write_bytes(b'MZ')
            (dist / 'Die_Shift_Analyze_V170.tar.gz').write_bytes(b'\x1f\x8b')
            (dist / 'Die_Shift_Analyze_V170.sh').write_text('#!/bin/sh\n', encoding='utf-8')
            (dist / 'Die_Shift_Analyze_V170.md').write_text('# notes\n', encoding='utf-8')
            (dist / 'Die_Shift_Analyze_V170_backup').write_bytes(b'\x7fELF')
            (dist / 'Die_Shift_Analyze_V168').write_text('not an elf binary', encoding='utf-8')
            (dist / 'Die_Shift_Analyze_V167').symlink_to(dist / 'Die_Shift_Analyze_V172')
            # Extract and run clean_old_linux_artifacts function from BUILD_LINUX.sh
            script_text = (ROOT / 'BUILD_LINUX.sh').read_text(encoding='utf-8')
            start = script_text.index('clean_old_linux_artifacts() {')
            end = script_text.index('\nDSA_OUT=', start)
            func_def = script_text[start:end]
            cmd = (
                f'set -euo pipefail\n'
                f'SCRIPT_DIR="{td}"\n'
                f'DSA_PYTHON="{sys.executable}"\n'
                f'{func_def}\n'
                f'clean_old_linux_artifacts "Die_Shift_Analyze" "Die_Shift_Analyze_V172"\n'
            )
            res = subprocess.run(['bash', '-c', cmd], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse((dist / 'Die_Shift_Analyze').exists())
            self.assertFalse((dist / 'Die_Shift_Analyze_V169').exists())
            self.assertFalse((dist / 'Die_Shift_Analyze_V170').exists())
            self.assertTrue((dist / 'Die_Shift_Analyze_V172').exists())
            self.assertTrue((dist / 'Die_Shift_Analyze_V170.exe').exists())
            self.assertTrue((dist / 'Die_Shift_Analyze_V172.exe').exists())
            self.assertTrue((dist / 'Die_Shift_Analyze_V170.tar.gz').exists())
            self.assertTrue((dist / 'Die_Shift_Analyze_V170.sh').exists())
            self.assertTrue((dist / 'Die_Shift_Analyze_V170.md').exists())
            self.assertTrue((dist / 'Die_Shift_Analyze_V170_backup').exists())
            self.assertTrue((dist / 'Die_Shift_Analyze_V168').exists())
            self.assertTrue((dist / 'Die_Shift_Analyze_V167').is_symlink())

    def test_frozen_installation_root_uses_sys_executable_not_meipass_or_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            exe_dir = Path(td) / 'install_dir'
            mei_dir = Path(td) / 'tmp_mei'
            cwd_dir = Path(td) / 'other_cwd'
            for d in (exe_dir, mei_dir, cwd_dir):
                d.mkdir()
            fake_exe = exe_dir / f'Die_Shift_Analyze_{__version__}'
            fake_exe.write_bytes(b'\x7fELF')
            old_cwd = os.getcwd()
            try:
                os.chdir(cwd_dir)
                with patch.object(sys, 'frozen', True, create=True), \
                     patch.object(sys, '_MEIPASS', str(mei_dir), create=True), \
                     patch.object(sys, 'executable', str(fake_exe)):
                    self.assertEqual(installation_root(), exe_dir.resolve())
                    self.assertEqual(rda_installation(), exe_dir.resolve())
            finally:
                os.chdir(old_cwd)

    def test_clean_pyinstaller_env_restores_or_strips_ld_library_path_and_pyi_vars(self):
        with tempfile.TemporaryDirectory() as td:
            mei = Path(td) / '_MEI12345'
            mei.mkdir()
            keep_lib = Path(td) / 'system_libs'
            keep_lib.mkdir()
            base = {
                'PATH': f'{mei}{os.pathsep}/usr/bin',
                'LD_LIBRARY_PATH': f'{mei}{os.pathsep}{keep_lib}',
                'LD_LIBRARY_PATH_ORIG': '/opt/orig/lib',
                '_MEIPASS2': str(mei),
                '_PYI_APPLICATION_HOME_DIR': str(mei),
                '_PYI_CUSTOM_INTERNAL': '1',
                'QT_PLUGIN_PATH': str(mei / 'qt'),
                'QT_QPA_PLATFORM_PLUGIN_PATH': str(mei / 'qt' / 'platforms'),
                'PYTHONHOME': str(mei),
            }
            with patch.object(sys, 'frozen', True, create=True), \
                 patch.object(sys, '_MEIPASS', str(mei), create=True):
                # 1. LD_LIBRARY_PATH_ORIG present -> restored verbatim
                c1 = clean_pyinstaller_env(base)
                self.assertEqual(c1['LD_LIBRARY_PATH'], '/opt/orig/lib')
                self.assertNotIn('LD_LIBRARY_PATH_ORIG', c1)
                self.assertNotIn('_MEIPASS2', c1)
                self.assertNotIn('_PYI_APPLICATION_HOME_DIR', c1)
                self.assertNotIn('_PYI_CUSTOM_INTERNAL', c1)
                self.assertNotIn('QT_PLUGIN_PATH', c1)
                self.assertNotIn('PYTHONHOME', c1)
                self.assertEqual(c1['PATH'], '/usr/bin')
                self.assertEqual(c1['PYINSTALLER_RESET_ENVIRONMENT'], '1')

                # 2. LD_LIBRARY_PATH_ORIG absent -> strips only _MEIPASS entry, preserves legitimate lib dir
                base2 = dict(base)
                base2.pop('LD_LIBRARY_PATH_ORIG')
                c2 = clean_pyinstaller_env(base2)
                self.assertEqual(c2['LD_LIBRARY_PATH'], str(keep_lib))

                # 3. LD_LIBRARY_PATH contains only _MEIPASS -> removed cleanly
                base3 = dict(base2, LD_LIBRARY_PATH=str(mei))
                c3 = clean_pyinstaller_env(base3)
                self.assertNotIn('LD_LIBRARY_PATH', c3)

            # RealDataAnalyse _clean_child_env sets QT_QPA_PLATFORM=offscreen for DieShiftAnalyze on Linux hidden/no-display
            with patch.dict(os.environ, {'DISPLAY': '', 'WAYLAND_DISPLAY': '', 'RDA_SHOW_BACKEND_GUI': ''}, clear=False):
                env_dsa = _clean_child_env(BACKEND_DIE_SHIFT)
                self.assertEqual(env_dsa.get('QT_QPA_PLATFORM'), 'offscreen')
                env_dw = _clean_child_env(BACKEND_DIE_WARP)
                self.assertEqual(env_dw.get('QT_QPA_PLATFORM'), 'offscreen')

    def test_linux_elf_backend_discovery_prefers_elf_and_fixes_exec_bit(self):
        with tempfile.TemporaryDirectory() as td:
            dist = Path(td)
            # Coexisting Windows .exe (PE) and Linux ELF (extensionless, initially 0o644)
            win_pe = dist / 'Die_Shift_Analyze_V172.exe'
            win_pe.write_bytes(b'MZ\x90\x00')
            linux_elf = dist / 'Die_Shift_Analyze_V172'
            linux_elf.write_bytes(b'\x7fELF\x02\x01\x01\x00')
            os.chmod(linux_elf, 0o644)
            # Plain text non-executable file with matching name should NOT match
            plain_non_elf = dist / 'DieShiftMethod_V99'
            plain_non_elf.write_text('not an executable', encoding='utf-8')
            os.chmod(plain_non_elf, 0o644)
            # Valid Linux ELF with .exe suffix for Scheme 2
            elf_with_exe = dist / 'DieShiftMethod_V12.exe'
            elf_with_exe.write_bytes(b'\x7fELF\x02\x01\x01\x00')

            self.assertTrue(_is_elf_file(linux_elf))
            self.assertFalse(_is_elf_file(win_pe))
            found_dsa = _find_backend_exe(dist, ('Die_Shift_Analyze', 'DieShiftAnalyze'))
            self.assertEqual(found_dsa, linux_elf)

            found_m2 = _find_backend_exe(dist, ('DieShiftMethod', 'LayerCompensation'))
            self.assertEqual(found_m2, elf_with_exe)

            # _ensure_executable adds +x on Linux
            self.assertFalse(os.access(linux_elf, os.X_OK))
            _ensure_executable(linux_elf)
            self.assertTrue(os.access(linux_elf, os.X_OK))

    def test_startup_config_v30_workbench_fields_for_both_apps(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_mini_project(root / 'Jobs' / 'WF30', 'WF30')
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj),
                    'no_window': True,
                    'auto_start': True,
                    'auto_close_on_finish': True,
                    'auto_close_on_error': True,
                    'status_file': 'out/status.json',
                    'result_file': 'out/result.json',
                    'cancel_file': 'out/cancel.flag',
                }),
                encoding='utf-8',
            )
            cfg = load_startup_config('die_shift', base_dir=root)
            self.assertTrue(cfg.enabled)
            self.assertTrue(cfg.headless)
            self.assertTrue(cfg.auto_start)
            self.assertTrue(cfg.auto_close_on_finish)
            self.assertTrue(cfg.auto_close_on_error)
            self.assertEqual(cfg.status_file, (root / 'out' / 'status.json').resolve())
            self.assertEqual(cfg.result_file, (root / 'out' / 'result.json').resolve())
            self.assertEqual(cfg.cancel_file, (root / 'out' / 'cancel.flag').resolve())

            # RealDataAnalyse auto_start implies auto_create_task & auto_compute_panel unless explicitly False
            (root / 'RealDataAnalyse.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj.parent),
                    'no_window': True,
                    'auto_start': True,
                    'auto_close_on_error': True,
                }),
                encoding='utf-8',
            )
            rcfg = load_startup_config('real_data', base_dir=root)
            self.assertTrue(rcfg.headless)
            self.assertTrue(rcfg.auto_start)
            self.assertTrue(rcfg.auto_create_task)
            self.assertTrue(rcfg.auto_compute_panel)
            self.assertTrue(rcfg.auto_close_on_error)
            self.assertTrue(is_headless_argv(['--no-window']))
            with patch.dict(os.environ, {'DISPLAY': '', 'WAYLAND_DISPLAY': '', 'QT_QPA_PLATFORM': ''}):
                self.assertTrue(is_linux_no_display())


class TestV172NoDisplayZeroQtSubprocess(unittest.TestCase):
    def test_dieshift_headless_no_display_zero_qt_apply_layers_evaluate_and_cancel(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            blocker = root / 'qt_blocker'
            env = _qt_blocker_env(blocker)
            gds = _make_mini_gds(root / 'board.gds')
            status_p = root / 'out' / 'status.json'
            result_p = root / 'out' / 'result.json'
            saved_proj = root / 'out' / 'board.dshift.json'
            cfg_p = root / 'Die_Shift_Analyze.startup.json'
            cfg_p.write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(gds),
                    'no_window': True,
                    'action': 'apply-layers',
                    'roles': {
                        '1/0': '芯片边框',
                        '2/0': '封装边框',
                        '10/0': '固定RDL',
                        '11/0': '固定过孔',
                        '20/0': '运动RDL',
                        '21/0': '运动过孔',
                    },
                    'layer_order': ['1/0', '2/0', '20/0', '21/0', '10/0', '11/0'],
                    'layer_definition': {'source': 'WorkbenchV30'},
                    'status_file': str(status_p),
                    'result_file': str(result_p),
                }),
                encoding='utf-8',
            )

            # 1. Pure no-DISPLAY zero-Qt apply-layers via PLP_WF_STARTUP_CONFIG (NO --headless flag needed!)
            env1 = dict(env, PLP_WF_STARTUP_CONFIG=str(cfg_p), PLP_WF_OUTPUT_DIR=str(root / 'out'))
            res1 = subprocess.run(
                [sys.executable, str(ROOT / 'main.py')],
                cwd=str(ROOT),
                env=env1,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(res1.returncode, 0, res1.stdout + '\n' + res1.stderr)
            self.assertIn('[STATUS]', res1.stdout)
            self.assertIn('[PROGRESS] 100%', res1.stdout)
            self.assertTrue(status_p.is_file())
            self.assertTrue(result_p.is_file())
            self.assertTrue(saved_proj.is_file())
            st = json.loads(status_p.read_text(encoding='utf-8'))
            self.assertIn(st['state'], ('success', 'completed'))
            self.assertEqual(st['progress'], 100)
            proj_disk = json.loads(saved_proj.read_text(encoding='utf-8'))
            self.assertEqual(proj_disk['roles']['1/0'], '芯片边框')
            self.assertEqual(proj_disk['layer_definition'], {'source': 'WorkbenchV30'})

            # 2. Pure no-DISPLAY zero-Qt inspect on saved project via --no-window
            res2 = subprocess.run(
                [
                    sys.executable, str(ROOT / 'main.py'),
                    '--no-window', '--action', 'inspect',
                    '--project', str(saved_proj),
                    '--status-file', str(status_p),
                    '--result', str(result_p),
                ],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(res2.returncode, 0, res2.stdout + '\n' + res2.stderr)
            ins = json.loads(result_p.read_text(encoding='utf-8'))
            self.assertEqual(ins['state'], 'completed')
            self.assertEqual(ins['action'], 'inspect')
            self.assertEqual(ins['top_cell'], 'TOP')

            # 3. Cooperative cancel_file triggers immediate clean cancellation (exit code 130, zero .tmp leftovers)
            cancel_p = root / 'out' / 'cancel.flag'
            cancel_p.write_text('stop', encoding='utf-8')
            res3 = subprocess.run(
                [
                    sys.executable, str(ROOT / 'main.py'),
                    '--headless', '--action', 'inspect',
                    '--project', str(saved_proj),
                    '--status-file', str(status_p),
                    '--result', str(result_p),
                    '--cancel-file', str(cancel_p),
                ],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res3.returncode, 130, res3.stdout + '\n' + res3.stderr)
            st3 = json.loads(status_p.read_text(encoding='utf-8'))
            self.assertEqual(st3['state'], 'cancelled')
            leftover_tmps = [p for p in (root / 'out').glob('*.tmp')]
            self.assertEqual(leftover_tmps, [])

    def test_realdata_no_display_auto_headless_zero_qt_and_plp_wf_headless(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            blocker = root / 'qt_blocker'
            env = _qt_blocker_env(blocker)
            proj, _ = _make_mini_project(root / 'Jobs' / 'RDALinux', 'RDALinux')
            status_p = root / 'rda_status.json'
            result_p = root / 'rda_result.json'
            cfg_p = root / 'RealDataAnalyse.startup.json'
            cfg_p.write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj.parent),
                    'action': 'inspect',
                    'no_window': True,
                    'status_file': str(status_p),
                    'result_file': str(result_p),
                }),
                encoding='utf-8',
            )
            # Launch RealDataAnalyse/main.py WITHOUT --headless flag and WITHOUT DISPLAY/WAYLAND_DISPLAY!
            env_run = dict(env, PLP_WF_STARTUP_CONFIG=str(cfg_p), PLP_WF_HEADLESS='1')
            res = subprocess.run(
                [sys.executable, str(ROOT / 'RealDataAnalyse' / 'main.py')],
                cwd=str(ROOT),
                env=env_run,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(res.returncode, 0, res.stdout + '\n' + res.stderr)
            self.assertTrue(status_p.is_file())
            self.assertTrue(result_p.is_file())
            st = json.loads(status_p.read_text(encoding='utf-8'))
            self.assertIn(st['state'], ('success', 'completed'))
            self.assertEqual(st['progress'], 100)
            rs = json.loads(result_p.read_text(encoding='utf-8'))
            self.assertEqual(rs['state'], 'completed')
            self.assertEqual(rs['exit_code'], 0)

    def test_dieshift_measured_output_ipc_runs_without_display_and_handles_sigterm(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_mini_project(root / 'Jobs' / 'NoDispIPC', 'NoDispIPC')
            endpoint = root / 'ipc' / 'endpoint.json'
            env = dict(os.environ)
            env['DISPLAY'] = ''
            env['WAYLAND_DISPLAY'] = ''
            env.pop('QT_QPA_PLATFORM', None)
            env['RDA_HIDDEN_BACKEND'] = '1'
            proc = subprocess.Popen(
                [
                    sys.executable, str(ROOT / 'main.py'),
                    '--measured-output',
                    '--ipc-endpoint', str(endpoint),
                    '--project', str(proj),
                ],
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                ready = False
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        out, err = proc.communicate(timeout=2)
                        self.fail(f'DieShiftAnalyze --measured-output exited early ({proc.returncode}): {out}\n{err}')
                    if endpoint.is_file():
                        try:
                            reply = ipc_call(endpoint, 'ping', timeout=2)
                            if reply.get('status') == 'completed':
                                ready = True
                                break
                        except Exception:
                            pass
                    time.sleep(0.2)
                self.assertTrue(ready, 'IPC endpoint did not become ready without DISPLAY')

                # Send POSIX SIGTERM and verify graceful exit (no hang / no orphan)
                proc.send_signal(signal.SIGTERM)
                ret = proc.wait(timeout=20)
                self.assertIn(ret, (0, 130, -signal.SIGTERM))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                for s in (proc.stdout, proc.stderr):
                    if s is not None:
                        try:
                            s.close()
                        except OSError:
                            pass

    def test_audit_cli_project_strict_precedence_no_leak_and_evaluate(self):
        from die_shift_studio.headless import EXIT_CONFIG_ERROR, run_headless, startup_requests_headless
        from die_shift_studio.dependencies import verify as verify_deps

        # Linux build dependency verification must not fail on gdstk 1.0.1
        self.assertEqual(verify_deps(build=True)['required_modules'], 'ready')

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_a, _ = _make_mini_project(root / 'ProjA', 'ProjA')
            proj_b, _ = _make_mini_project(root / 'ProjB', 'ProjB')
            orig_b_text = proj_b.read_text(encoding='utf-8')
            status_p = root / 'st.json'
            result_p = root / 'rs.json'

            # Implicit EXE-adjacent startup JSON pointing at ProjA with custom role override & save_project
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj_a),
                    'headless': True,
                    'save_project': True,
                    'roles': {'10/0': '禁布区'},
                }),
                encoding='utf-8',
            )

            # 1. Explicit CLI --project ProjB MUST override ProjA and NOT inherit ProjA's role overrides!
            rc = run_headless(
                ['--headless', '--action', 'inspect', '--project', str(proj_b),
                 '--status-file', str(status_p), '--result', str(result_p)],
                base_dir=root,
            )
            self.assertEqual(rc, 0)
            rs = json.loads(result_p.read_text(encoding='utf-8'))
            self.assertEqual(Path(rs['target']).resolve(), proj_b.resolve())
            self.assertEqual(rs['roles']['10/0'], '固定RDL')
            self.assertFalse(rs['layer_overrides_applied'])
            self.assertEqual(proj_b.read_text(encoding='utf-8'), orig_b_text)

            # 2. Non-existent CLI --project MUST fail (EXIT_CONFIG_ERROR), NEVER silently fall back to ProjA
            rc_missing = run_headless(
                ['--headless', '--action', 'inspect', '--project', str(root / 'DoesNotExist.dshift.json'),
                 '--status-file', str(status_p), '--result', str(result_p)],
                base_dir=root,
            )
            self.assertEqual(rc_missing, EXIT_CONFIG_ERROR)
            self.assertEqual(json.loads(status_p.read_text(encoding='utf-8'))['state'], 'failed')
            self.assertEqual(json.loads(result_p.read_text(encoding='utf-8'))['exit_code'], EXIT_CONFIG_ERROR)

            # 3. Malformed explicit --config JSON MUST fail with EXIT_CONFIG_ERROR and write status/result
            bad_cfg = root / 'bad.json'
            bad_cfg.write_text('{bad json', encoding='utf-8')
            rc_bad = run_headless(
                ['--headless', '--config', str(bad_cfg),
                 '--status-file', str(status_p), '--result', str(result_p)],
                base_dir=root,
            )
            self.assertEqual(rc_bad, EXIT_CONFIG_ERROR)
            self.assertEqual(json.loads(status_p.read_text(encoding='utf-8'))['state'], 'failed')

            # 4. Invalid action in nested Die_Shift_Analyze section MUST fail with EXIT_CONFIG_ERROR
            bad_act_cfg = root / 'bad_act.json'
            bad_act_cfg.write_text(
                json.dumps({'Die_Shift_Analyze': {'project': str(proj_b), 'action': 'bogus'}}),
                encoding='utf-8',
            )
            rc_act = run_headless(
                ['--headless', '--config', str(bad_act_cfg),
                 '--status-file', str(status_p), '--result', str(result_p)],
                base_dir=root,
            )
            self.assertEqual(rc_act, EXIT_CONFIG_ERROR)

            # 5. Missing startup project preserves status_file / result_file / cancel_file / auto_close_on_error (P0-3)
            miss_cfg_dir = root / 'miss_cfg'
            miss_cfg_dir.mkdir()
            miss_status = miss_cfg_dir / 'miss_status.json'
            miss_result = miss_cfg_dir / 'miss_result.json'
            miss_cancel = miss_cfg_dir / 'miss_cancel.flag'
            (miss_cfg_dir / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': 'nonexistent_proj.dshift.json',
                    'headless': True,
                    'auto_close_on_error': True,
                    'status_file': str(miss_status),
                    'result_file': str(miss_result),
                    'cancel_file': str(miss_cancel),
                }),
                encoding='utf-8',
            )
            mcfg = load_startup_config('die_shift', base_dir=miss_cfg_dir)
            self.assertFalse(mcfg.enabled)
            self.assertTrue(mcfg.headless)
            self.assertTrue(mcfg.auto_close_on_error)
            self.assertEqual(mcfg.status_file, miss_status.resolve())
            self.assertEqual(mcfg.result_file, miss_result.resolve())
            self.assertEqual(mcfg.cancel_file, miss_cancel.resolve())
            rc_miss = run_headless(['--headless'], base_dir=miss_cfg_dir)
            self.assertEqual(rc_miss, EXIT_CONFIG_ERROR)
            self.assertEqual(json.loads(miss_status.read_text(encoding='utf-8'))['state'], 'failed')
            self.assertEqual(json.loads(miss_result.read_text(encoding='utf-8'))['state'], 'failed')

            # 6. Env PLP_WF_STARTUP_CONFIG with headless=false MUST NOT fall through to EXE-adjacent headless=true
            env_false_cfg = root / 'env_false.json'
            env_false_cfg.write_text(json.dumps({'headless': False}), encoding='utf-8')
            with patch.dict(os.environ, {'PLP_WF_STARTUP_CONFIG': str(env_false_cfg)}, clear=False), \
                 patch('die_shift_studio.startup_config.installation_root', return_value=root):
                self.assertFalse(startup_requests_headless())

            from RealDataAnalyse.main import _startup_requests_headless as rda_startup_headless
            (root / 'RealDataAnalyse.startup.json').write_text(json.dumps({'headless': True}), encoding='utf-8')
            with patch.dict(os.environ, {'PLP_WF_STARTUP_CONFIG': str(env_false_cfg), 'REALDATA_CONFIG_PATH': ''}, clear=False), \
                 patch('RealDataAnalyse.transport.installation', return_value=root):
                self.assertFalse(rda_startup_headless())

            # 7. Real zero-Qt subprocess: main.py --help AND full --action evaluate
            blocker = root / 'qt_blocker_eval'
            env = _qt_blocker_env(blocker)
            help_res = subprocess.run(
                [sys.executable, str(ROOT / 'main.py'), '--help'],
                cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(help_res.returncode, 0, help_res.stderr)
            self.assertIn('--headless', help_res.stdout)

            eval_out = root / 'eval_out.json'
            eval_res = subprocess.run(
                [
                    sys.executable, str(ROOT / 'main.py'),
                    '--headless', '--action', 'evaluate',
                    '--project', str(proj_b),
                    '--output', str(eval_out),
                    '--status-file', str(status_p),
                    '--result', str(result_p),
                ],
                cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(eval_res.returncode, 0, eval_res.stdout + '\n' + eval_res.stderr)
            self.assertTrue(eval_out.is_file())
            ev = json.loads(eval_out.read_text(encoding='utf-8'))
            self.assertIn('recommendation', ev)

    def test_audit_linux_elf_ranking_child_env_scrub_and_external_output_dir(self):
        from RealDataAnalyse.runner import Runner
        from RealDataAnalyse.transport import _search_roots

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Legacy unversioned Linux ELF beats coexisting versioned Windows PE .exe (P1-9)
            same_dir = root / 'same'
            same_dir.mkdir()
            (same_dir / 'Die_Shift_Analyze_V999.exe').write_bytes(b'MZ\x90\x00')
            legacy_elf = same_dir / 'Die_Shift_Analyze'
            legacy_elf.write_bytes(b'\x7fELF\x02\x01\x01\x00')
            self.assertEqual(_find_backend_exe(same_dir, ('Die_Shift_Analyze',)), legacy_elf)

            # 2. Cross-directory _search_roots prefers native ELF in second dir over Windows PE in first dir
            d_win = root / 'win_only'
            d_lin = root / 'lin_elf'
            d_win.mkdir()
            d_lin.mkdir()
            (d_win / 'Die_Shift_Analyze_V172.exe').write_bytes(b'MZ\x90\x00')
            elf2 = d_lin / 'Die_Shift_Analyze_V172'
            elf2.write_bytes(b'\x7fELF\x02\x01\x01\x00')
            self.assertEqual(_search_roots([d_win, d_lin], BACKEND_DIE_SHIFT, frozen=True), elf2)

            # 3. _clean_child_env strips parent Workbench session vars so child IPC backend stays clean
            with patch.dict(os.environ, {
                'PLP_WF_HEADLESS': '1',
                'PLP_WF_STARTUP_CONFIG': '/tmp/parent.json',
                'PLP_WF_STATUS_FILE': '/tmp/status.json',
                'PLP_WF_CANCEL_FILE': '/tmp/cancel.flag',
                'REALDATA_CONFIG_PATH': '/tmp/rda.json',
            }, clear=False):
                cenv = _clean_child_env(BACKEND_DIE_SHIFT)
                for key in ('PLP_WF_HEADLESS', 'PLP_WF_STARTUP_CONFIG', 'PLP_WF_STATUS_FILE',
                            'PLP_WF_CANCEL_FILE', 'REALDATA_CONFIG_PATH'):
                    self.assertNotIn(key, cenv)

            # 4. External Workbench PLP_WF_OUTPUT_DIR ending in /Output MUST NOT set Runner.managed_output=True (P1-8)
            proj, _ = _make_mini_project(root / 'JobProj', 'JobProj')
            db = root / 'JobProj' / 'RealDataAnalyse' / 'Tasks' / 'task.sqlite'
            db.parent.mkdir(parents=True, exist_ok=True)
            db.write_bytes(b'')
            ep = root / 'ep.json'
            ext_out = root / 'wf_external' / 'Output' / 'panel.oas'
            r_ext = Runner(db, ep, proj, ext_out)
            self.assertFalse(r_ext.managed_output)
            ws_out = root / 'JobProj' / 'RealDataAnalyse' / 'Output' / 'panel.oas'
            r_ws = Runner(db, ep, proj, ws_out)
            self.assertTrue(r_ws.managed_output)


if __name__ == '__main__':
    unittest.main()
