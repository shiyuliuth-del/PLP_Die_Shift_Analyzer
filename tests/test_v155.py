"""V155 tests: DieShiftMethod_V*.exe discovery, ranking, launch, .dmethod.json loading, and IPC compatibility."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from die_shift_studio.startup_config import load_startup_config
from RealDataAnalyse.projects import load_folder
from RealDataAnalyse.re_project_format import is_project as is_layer_project
from RealDataAnalyse.transport import (
    BACKEND_DIE_SHIFT,
    BACKEND_DIE_WARP,
    BACKEND_LAYER,
    BackendMismatch,
    Transport,
    _backend_candidates,
    _find_backend_exe,
    resolve_app,
    shutdown_linked_backends,
)


class V155DieShiftMethodExeTests(unittest.TestCase):
    def test_dieshiftmethod_exe_numeric_ranking_and_legacy_fallbacks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # Numeric V<N> ranking: V12 beats V6, invalid names ignored
            d1 = root / 'numeric'
            d1.mkdir()
            (d1 / 'DieShiftMethod_V6.exe').write_bytes(b'MZ')
            (d1 / 'DieShiftMethod_V12.exe').write_bytes(b'MZ')
            (d1 / 'DieShiftMethod_V99_bak.exe').write_bytes(b'MZ')
            (d1 / 'DieShiftMethod_V.exe').write_bytes(b'MZ')
            (d1 / 'DieShiftMethod.exe').write_bytes(b'MZ')
            (d1 / 'LayerCompensation_V11.exe').write_bytes(b'MZ')
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_LAYER, d1).name, 'DieShiftMethod_V12.exe')

            # Equal version tie-break prefers DieShiftMethod_V<N>.exe over LayerCompensation_V<N>.exe
            d2 = root / 'tie'
            d2.mkdir()
            (d2 / 'LayerCompensation_V7.exe').write_bytes(b'MZ')
            (d2 / 'DieShiftMethod_v7.exe').write_bytes(b'MZ')
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_LAYER, d2).name, 'DieShiftMethod_v7.exe')

            # Versioned DieShiftMethod beats unversioned legacy executables
            d3 = root / 'ver_over_legacy'
            d3.mkdir()
            (d3 / 'DieShiftMethod.exe').write_bytes(b'MZ')
            (d3 / 'LayerCompensation.exe').write_bytes(b'MZ')
            (d3 / 'DieShiftMethod_V1.exe').write_bytes(b'MZ')
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_LAYER, d3).name, 'DieShiftMethod_V1.exe')

            # Unversioned legacy tie-break prefers DieShiftMethod.exe over LayerCompensation.exe
            d4 = root / 'legacy_tie'
            d4.mkdir()
            (d4 / 'LayerCompensation.exe').write_bytes(b'MZ')
            (d4 / 'DieShiftMethod.exe').write_bytes(b'MZ')
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_LAYER, d4).name, 'DieShiftMethod.exe')

            # Pure legacy LayerCompensation_V*.exe remains fully supported
            d5 = root / 'legacy_only'
            d5.mkdir()
            (d5 / 'LayerCompensation_V5.exe').write_bytes(b'MZ')
            (d5 / 'LayerCompensation_V20.exe').write_bytes(b'MZ')
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_LAYER, d5).name, 'LayerCompensation_V20.exe')

            # Single-string compatibility for _find_backend_exe
            self.assertEqual(_find_backend_exe(d1, 'DieShiftMethod').name, 'DieShiftMethod_V12.exe')

            # Candidate diagnostics advertise DieShiftMethod_V*.exe first
            cands = _backend_candidates(BACKEND_LAYER, True)
            self.assertEqual(cands[0], 'DieShiftMethod_V*.exe')
            self.assertIn('LayerCompensation_V*.exe', cands)

    def test_auto_discovery_same_directory_and_subfolders_without_picking_dieshift_main(self):
        with tempfile.TemporaryDirectory() as td:
            suite = Path(td) / 'Suite'
            inst = suite / 'App'
            inst.mkdir(parents=True)

            # 1) Same directory as RealDataAnalyse_V*.exe (both frozen and unfrozen, even if DieShiftAnalyze main.py exists!)
            (inst / 'die_shift_studio').mkdir()
            (inst / 'main.py').write_text('# DieShiftAnalyze main\n', encoding='utf-8')
            exe_same = inst / 'DieShiftMethod_V7.exe'
            exe_same.write_bytes(b'MZ')
            with patch('RealDataAnalyse.transport.installation', return_value=inst):
                for frozen in (True, False):
                    with patch('RealDataAnalyse.transport.sys.frozen', frozen, create=True):
                        self.assertEqual(resolve_app(BACKEND_LAYER).resolve(), exe_same.resolve())
                # Selecting inst explicitly must ALSO never pick DieShiftAnalyze's main.py
                for frozen in (True, False):
                    with patch('RealDataAnalyse.transport.sys.frozen', frozen, create=True):
                        self.assertEqual(resolve_app(BACKEND_LAYER, inst).resolve(), exe_same.resolve())

            # 2) Sibling DieShiftMethod/dist/DieShiftMethod_V7.exe auto-discovered when same dir has no exe
            exe_same.unlink()
            sib_dist = suite / 'DieShiftMethod' / 'dist'
            sib_dist.mkdir(parents=True)
            exe_sib = sib_dist / 'DieShiftMethod_V7.exe'
            exe_sib.write_bytes(b'MZ')
            with patch('RealDataAnalyse.transport.installation', return_value=inst):
                for frozen in (True, False):
                    with patch('RealDataAnalyse.transport.sys.frozen', frozen, create=True):
                        self.assertEqual(resolve_app(BACKEND_LAYER).resolve(), exe_sib.resolve())

            # 3) Parent folder selected manually containing RE_gds_analysis/dist/DieShiftMethod_V8.exe
            re_dist = suite / 'DieShiftMethod2' / 'RE_gds_analysis' / 'dist'
            re_dist.mkdir(parents=True)
            (suite / 'DieShiftMethod2' / 'RE_gds_analysis' / 'layer_compensation_service.py').write_text('# svc\n', encoding='utf-8')
            exe_re = re_dist / 'DieShiftMethod_V8.exe'
            exe_re.write_bytes(b'MZ')
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_LAYER, suite / 'DieShiftMethod2').resolve(), exe_re.resolve())

            # 4) Missing error message mentions DieShiftMethod_V*.exe
            empty_dir = Path(td) / 'Empty'
            empty_dir.mkdir()
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                with self.assertRaises(FileNotFoundError) as ctx:
                    resolve_app(BACKEND_LAYER, empty_dir)
                self.assertIn('DieShiftMethod_V*.exe', str(ctx.exception))

    def test_launch_command_backend_info_matching_and_gui_label(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe_dir = root / 'DieShiftMethod'
            exe_dir.mkdir()
            exe_path = exe_dir / 'DieShiftMethod_V7.exe'
            exe_path.write_bytes(b'MZ')
            proj = root / 'job' / 'demo.dmethod.json'
            proj.parent.mkdir(parents=True)
            proj.write_text(json.dumps(dict(gds_path='demo.gds', parameters={})), encoding='utf-8')
            ep = root / 'ipc' / 'endpoint-project-test.json'

            t = Transport(ep, backend=BACKEND_LAYER, app_dir=exe_dir)
            captured = {}

            class _DummyProc:
                pid = 515151
                def poll(self):
                    return None

            def _fake_popen(cmd, **kwargs):
                captured['cmd'] = cmd
                captured['cwd'] = kwargs.get('cwd')
                return _DummyProc()

            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True), \
                 patch('RealDataAnalyse.transport.subprocess.Popen', side_effect=_fake_popen), \
                 patch('RealDataAnalyse.transport.register_linked_backend'):
                pid = t.launch(proj)

            self.assertEqual(pid, 515151)
            self.assertEqual(captured['cwd'], exe_dir.resolve())
            self.assertEqual(
                captured['cmd'],
                [str(exe_path.resolve()), '--measured-output', '--ipc-endpoint', str(ep.resolve()), '--project', str(proj.resolve())],
            )

            # Backend info matching accepts both 'LayerCompensation' and 'DieShiftMethod', rejects foreign/unknown
            for ok_name in ('LayerCompensation', 'DieShiftMethod', '[方案二]DieShiftMethod'):
                with patch.object(t, 'rpc', return_value=dict(status='completed', result=dict(backend=ok_name))):
                    self.assertEqual(t.request('info')['result']['backend'], ok_name)
            for bad_name in ('DieShiftAnalyze', 'DieWarpStudio', 'UnknownTool'):
                with patch.object(t, 'rpc', return_value=dict(status='completed', result=dict(backend=bad_name))):
                    with self.assertRaises(BackendMismatch):
                        t.request('info')

            # GUI displays exact matched executable filename (DieShiftMethod_V7.exe)
            app = W.QApplication.instance() or W.QApplication([])
            win = Window(plan_path=root / 'plans.sqlite')
            try:
                win.settings.remove('backend')
                with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                    win.backend_combo.setCurrentText(BACKEND_LAYER)
                    with patch.object(W.QFileDialog, 'getExistingDirectory', return_value=str(exe_dir)):
                        win.select_backend_dir()
                    self.assertIn('手动目录', win.backend_dir_label.text())
                    self.assertIn('DieShiftMethod_V7.exe', win.backend_dir_label.text())
                    self.assertEqual(Path(win.backend_dir_label.toolTip()).resolve(), exe_path.resolve())
                win.settings.remove('backend')
            finally:
                win.close()
                app.processEvents()

    def test_dmethod_project_disambiguation_multi_mode_and_startup_config(self):
        self.assertTrue(is_layer_project(dict(schema='re_gds_project_v1', mode='multi')))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            job = root / 'CaseA'
            job.mkdir()
            (job / 'demo.gds').write_bytes(b'\x00')
            dshift = job / 'demo.dshift.json'
            dmethod = job / 'demo.dmethod.json'
            dshift.write_text(json.dumps(dict(gds_path='demo.gds', parameters={})), encoding='utf-8')
            dmethod.write_text(json.dumps(dict(gds_path='demo.gds', parameters={}, die_shift_method={})), encoding='utf-8')

            # Both .dshift.json and .dmethod.json coexist cleanly without ambiguity!
            loaded_s1 = load_folder(job, backend=BACKEND_DIE_SHIFT)
            loaded_s2 = load_folder(job, backend=BACKEND_LAYER)
            self.assertEqual(Path(loaded_s1['project']).resolve(), dshift.resolve())
            self.assertEqual(Path(loaded_s2['project']).resolve(), dmethod.resolve())

            # Folder containing ONLY .dmethod.json works in Scheme 2 AND startup_config.json
            job2 = root / 'CaseB'
            job2.mkdir()
            (job2 / 'demo.gds').write_bytes(b'\x00')
            dmethod2 = job2 / 'only.dmethod.json'
            dmethod2.write_text(json.dumps(dict(gds_path='demo.gds', parameters={}, die_shift_method={})), encoding='utf-8')
            self.assertEqual(Path(load_folder(job2, backend=BACKEND_LAYER)['project']).resolve(), dmethod2.resolve())
            self.assertEqual(Path(load_folder(job2, backend=BACKEND_DIE_SHIFT)['project']).resolve(), dmethod2.resolve())

            cfg_dir = root / 'cfg'
            cfg_dir.mkdir()
            (cfg_dir / 'startup_config.json').write_text(
                json.dumps(dict(auto_open=True, project=str(dmethod2), backend='DieShiftMethod')),
                encoding='utf-8',
            )
            sc = load_startup_config('real_data', base_dir=cfg_dir)
            self.assertTrue(sc.enabled)
            self.assertEqual(sc.project.resolve(), job2.resolve())
            self.assertEqual(sc.warning, '')

    def test_live_dieshiftmethod_main_py_ipc_handshake_and_shutdown(self):
        """Smoke-test the exact main.py IPC entrypoint frozen inside DieShiftMethod_V*.exe when sibling repo exists."""
        sibling_main = ROOT.parent / 'DieShiftMethod2' / 'RE_gds_analysis' / 'main.py'
        if not sibling_main.is_file():
            self.skipTest('Sibling DieShiftMethod2 repo not present')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ep = root / 'endpoint-project-v155smoke.json'
            t = Transport(ep, timeout=5, backend=BACKEND_LAYER, app_dir=sibling_main.parent)
            # Launch main.py directly (same entrypoint that PyInstaller freezes into DieShiftMethod_V*.exe!)
            import subprocess
            proc = subprocess.Popen(
                [sys.executable, str(sibling_main), '--measured-output', '--ipc-endpoint', str(ep)],
                cwd=sibling_main.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            t.process = proc
            from RealDataAnalyse.transport import register_linked_backend
            register_linked_backend(t, launched=True)
            try:
                stop = threading.Event()
                info = None
                for _ in range(50):
                    if ep.is_file():
                        try:
                            info = t.request('info', stop=stop, retries=0)['result']
                            break
                        except Exception:
                            pass
                    if proc.poll() is not None:
                        break
                    stop.wait(0.1)
                self.assertIsNotNone(info, f'DieShiftMethod main.py did not answer info (rc={proc.poll()})')
                self.assertEqual(info.get('backend'), 'LayerCompensation')
                self.assertTrue(info.get('capabilities', {}).get('native_layer_cells'))
                self.assertTrue(info.get('capabilities', {}).get('compensation_report_xlsx'))
            finally:
                summary = shutdown_linked_backends(graceful_timeout=5.0, force_timeout=2.0)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        stream.close()
                self.assertEqual(summary['remaining'], 0)


if __name__ == '__main__':
    unittest.main()
