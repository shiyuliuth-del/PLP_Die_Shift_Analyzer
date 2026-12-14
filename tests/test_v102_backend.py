"""Regression tests for RealDataAnalyse backend selector (DieShiftAnalyze / DieWarpStudio)."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from RealDataAnalyse.instances import project_endpoint
from RealDataAnalyse.transport import (
    BACKEND_DIE_SHIFT,
    BACKEND_DIE_WARP,
    BACKENDS,
    BackendMismatch,
    Transport,
    default_endpoint,
    normalize_backend,
    resolve_app,
)


class RealDataBackendTests(unittest.TestCase):
    def test_backend_constants_and_default_endpoints(self):
        self.assertEqual(BACKENDS, ('DieShiftAnalyze', 'DieWarpStudio', 'LayerCompensation'))
        self.assertEqual(normalize_backend(None), BACKEND_DIE_SHIFT)
        self.assertEqual(normalize_backend('unknown'), BACKEND_DIE_SHIFT)
        self.assertEqual(normalize_backend('DieWarpStudio'), BACKEND_DIE_WARP)

        ep_shift = default_endpoint(BACKEND_DIE_SHIFT)
        ep_warp = default_endpoint(BACKEND_DIE_WARP)
        self.assertEqual(ep_shift.name, 'endpoint.json')
        self.assertEqual(ep_warp.name, 'endpoint.json')
        self.assertEqual(ep_shift.parent.parent.name, 'DieShiftAnalyze')
        self.assertEqual(ep_warp.parent.parent.name, 'DieWarpStudio')
        self.assertNotEqual(ep_shift, ep_warp)

    def test_project_endpoint_isolates_backends(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / 'demo.dshift.json'
            proj.write_text('{}', encoding='utf-8')
            ep_shift = project_endpoint(proj, BACKEND_DIE_SHIFT)
            ep_warp = project_endpoint(proj, BACKEND_DIE_WARP)
            self.assertEqual(ep_shift.parent.parent.name, 'DieShiftAnalyze')
            self.assertEqual(ep_warp.parent.parent.name, 'DieWarpStudio')
            self.assertNotEqual(ep_shift, ep_warp)

    def test_resolve_app_auto_and_manual_dir(self):
        # Default DieShiftAnalyze auto-discovers repo main.py
        app = resolve_app(BACKEND_DIE_SHIFT)
        self.assertEqual(app.name, 'main.py')
        self.assertTrue(app.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            warp_dir = root / 'DieWarpStudio'
            warp_dir.mkdir()
            warp_main = warp_dir / 'main.py'
            warp_main.write_text('# stub\n', encoding='utf-8')

            # Direct directory pick
            self.assertEqual(resolve_app(BACKEND_DIE_WARP, warp_dir), warp_main.resolve())
            # Parent directory containing DieWarpStudio/
            self.assertEqual(resolve_app(BACKEND_DIE_WARP, root), warp_main.resolve())

            # Empty directory fails cleanly with helpful message
            empty = root / 'empty'
            empty.mkdir()
            with self.assertRaises(FileNotFoundError):
                resolve_app(BACKEND_DIE_WARP, empty)

            # Frozen mode prefers DieWarpStudio.exe
            warp_exe = warp_dir / 'DieWarpStudio.exe'
            warp_exe.write_bytes(b'MZ')
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_DIE_WARP, warp_dir), warp_exe.resolve())
                with self.assertRaises(FileNotFoundError):
                    resolve_app(BACKEND_DIE_WARP, empty)

    def test_info_from_a_different_backend_is_rejected(self):
        warp = Transport('endpoint.json', backend=BACKEND_DIE_WARP)
        with patch.object(warp, 'rpc', return_value={'status': 'completed', 'result': {'ready': True}}):
            with self.assertRaises(BackendMismatch):
                warp.request('info')
        with patch.object(warp, 'rpc', return_value={'status': 'completed', 'result': {'backend': 'DieWarpStudio'}}):
            self.assertEqual(warp.request('info')['result']['backend'], 'DieWarpStudio')

    def test_transport_launch_uses_protocol1_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            warp_dir = root / 'DieWarpStudio'
            warp_dir.mkdir()
            warp_main = warp_dir / 'main.py'
            warp_main.write_text('# stub\n', encoding='utf-8')
            proj = root / 'SH22.dshift.json'
            proj.write_text('{}', encoding='utf-8')
            ep = root / 'ep.json'

            t = Transport(ep, backend=BACKEND_DIE_WARP, app_dir=warp_dir)
            captured = {}

            class DummyProc:
                pid = 424242
                def poll(self): return None

            def fake_popen(cmd, **kwargs):
                captured['cmd'] = cmd
                captured['cwd'] = kwargs.get('cwd')
                return DummyProc()

            with patch('RealDataAnalyse.transport.subprocess.Popen', side_effect=fake_popen):
                pid = t.launch(proj)
            self.assertEqual(pid, 424242)
            self.assertEqual(captured['cwd'], warp_dir.resolve())
            self.assertIn(str(warp_main.resolve()), captured['cmd'])
            self.assertIn('--measured-output', captured['cmd'])
            self.assertIn('--ipc-endpoint', captured['cmd'])
            self.assertIn(str(ep.resolve()), captured['cmd'])
            self.assertIn('--project', captured['cmd'])
            self.assertIn(str(proj.resolve()), captured['cmd'])

    def test_gui_backend_dropdown_and_directory_persistence(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window

        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            warp_dir = root / 'DieWarpStudio'
            warp_dir.mkdir()
            (warp_dir / 'main.py').write_text('# stub\n', encoding='utf-8')
            win = Window(plan_path=root / 'plans.sqlite')
            try:
                # Reset settings to clean default
                win.settings.remove('backend')
                win.endpoint.setText(str(default_endpoint(BACKEND_DIE_SHIFT)))
                win.backend_combo.setCurrentText(BACKEND_DIE_SHIFT)
                self.assertEqual(win.current_backend(), BACKEND_DIE_SHIFT)
                self.assertEqual(Path(win.endpoint.text()).resolve(), default_endpoint(BACKEND_DIE_SHIFT).resolve())

                # Switch to DieWarpStudio -> endpoint auto-updates even from project-specific endpoint
                win.endpoint.setText('/tmp/old-project/endpoint-project-1234.json')
                win.backend_combo.setCurrentText(BACKEND_DIE_WARP)
                self.assertEqual(win.current_backend(), BACKEND_DIE_WARP)
                self.assertEqual(Path(win.endpoint.text()).resolve(), default_endpoint(BACKEND_DIE_WARP).resolve())

                # Manual directory selection persists to QSettings, refreshes IPC endpoint, and updates Jobs dir
                (warp_dir / 'Jobs').mkdir()
                win.endpoint.setText('/tmp/stale/endpoint.json')
                with patch.object(W.QFileDialog, 'getExistingDirectory', return_value=str(warp_dir)):
                    win.select_backend_dir()
                self.assertEqual(win.current_backend_dir(BACKEND_DIE_WARP), str(warp_dir.resolve()))
                self.assertEqual(Path(win.endpoint.text()).resolve(), default_endpoint(BACKEND_DIE_WARP).resolve())
                self.assertEqual(win.backend_jobs_dir(BACKEND_DIE_WARP), (warp_dir / 'Jobs').resolve())
                self.assertIn('手动目录', win.backend_dir_label.text())
                self.assertEqual(win.controls()['backend'], BACKEND_DIE_WARP)
                self.assertEqual(win.controls()['backend_dir'], str(warp_dir.resolve()))

                # Clean up QSettings so user's default remains DieShiftAnalyze
                win.settings.remove('backend')
            finally:
                win.close()
                app.processEvents()

    def test_prepare_opens_project_on_idle_diewarp_instead_of_looping(self):
        import threading
        from RealDataAnalyse.instances import prepare

        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / 'demo.dshift.json'
            proj.write_text('{}', encoding='utf-8')
            calls = []
            state = {'opened': False}

            class FakeTransport:
                process = None
                starting = None
                descriptor = None
                expected_instance = None

                def alive(self): return True

                def request(self, cmd, args=None, stop=None, retries=5):
                    calls.append((cmd, args))
                    if cmd == 'info':
                        if state['opened']:
                            return {'result': {'backend': 'DieWarpStudio', 'instance_id': 'id1', 'project': str(proj), 'ready': True}}
                        return {'result': {'backend': 'DieWarpStudio', 'instance_id': 'id1', 'project': '', 'ready': False}}
                    if cmd == 'project.open':
                        state['opened'] = True
                        return {'status': 'accepted', 'task_id': 't1'}
                    raise AssertionError(f'Unexpected command: {cmd}')

                def wait_task(self, tid, stop, timeout=0, progress=None):
                    return {'ready': True}

            info = prepare(FakeTransport(), proj, threading.Event(), lambda _: None, timeout=5)
            self.assertTrue(info['ready'])
            self.assertTrue(any(cmd == 'project.open' for cmd, _ in calls))

    def test_load_folder_diewarp_only_json_and_external_gds(self):
        import json
        from RealDataAnalyse.projects import load_folder

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ext_gds = base / 'shared.gds'
            ext_gds.write_bytes(b'GDS')
            job_dir = base / 'WarpOnlyJob'
            job_dir.mkdir()
            dwarp = job_dir / 'WarpOnlyJob.dwarp.json'
            dwarp.write_text(json.dumps({
                'schema': 'die_warp_studio.v9',
                'gds_path': '../shared.gds',
                'material': {},
                'solver': {},
            }), encoding='utf-8')
            # Works with DieWarpStudio backend without any .dshift.json!
            cfg = load_folder(job_dir, backend=BACKEND_DIE_WARP)
            self.assertEqual(Path(cfg['project']).resolve(), dwarp.resolve())

            # Even if a .dshift.json is also added, DieWarpStudio prefers .dwarp.json and DieShiftAnalyze prefers .dshift.json
            local_gds = job_dir / 'local.gds'
            local_gds.write_bytes(b'GDS')
            dshift = job_dir / 'WarpOnlyJob.dshift.json'
            dshift.write_text(json.dumps({'gds_path': 'local.gds', 'parameters': {}}), encoding='utf-8')
            self.assertEqual(Path(load_folder(job_dir, backend=BACKEND_DIE_WARP)['project']).resolve(), dwarp.resolve())
            self.assertEqual(Path(load_folder(job_dir, backend=BACKEND_DIE_SHIFT)['project']).resolve(), dshift.resolve())

    def test_v106_ipc_window_cap_and_backoff(self):
        import inspect
        import threading
        from RealDataAnalyse import runner as runner_mod
        from RealDataAnalyse.transport import Transport

        src = inspect.getsource(runner_mod.Runner.batch)
        self.assertIn('max_window = 64 if grouped_polling else 16', src)
        self.assertIn('min(max_window', src)

        waits = []
        class FakeStop:
            def is_set(self): return False
            def wait(self, delay):
                waits.append(delay)
                return len(waits) >= 3

        t = Transport(Path(tempfile.gettempdir()) / 'v106_dummy_ep.json')
        with patch.object(t, 'request', return_value={'result': {'status': 'running'}}):
            with self.assertRaises(InterruptedError):
                t.wait_task('tid-1', FakeStop(), timeout=0)
        self.assertGreaterEqual(len(waits), 2)
        self.assertAlmostEqual(waits[0], 0.05, places=4)
        self.assertAlmostEqual(waits[1], 0.08, places=4)

        # Verify MeasuredOutput.jobs lock exists and off-GUI dispatch handles ping/task.get
        from die_shift_studio import measured_ui
        ui_src = inspect.getsource(measured_ui.MeasuredOutput.enable)
        self.assertIn("if cmd=='ping':", ui_src)
        self.assertIn("if cmd=='task.get':", ui_src)
        self.assertIn('self._jobs_lock', ui_src)

        from die_shift_studio import measured_workers
        worker_src = inspect.getsource(measured_workers._initialize)
        self.assertIn('OPENBLAS_NUM_THREADS', worker_src)
        self.assertIn('OMP_NUM_THREADS', worker_src)


if __name__ == '__main__':
    unittest.main()
