"""V184 regression tests: OAS thread-pool quota clamping, full stale endpoint cleanup, and pre-prepare CLI quota forwarding."""
from concurrent.futures import ThreadPoolExecutor as _RealThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


def _clean_quota_env(**overrides):
    drop = {'PLP_WF_WORKERS', 'PLP_WF_MEMORY_LIMIT_GB'}
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(overrides)
    return env


class TestV184ParallelConcurrencyFixes(unittest.TestCase):
    def setUp(self):
        from die_shift_studio.resources import configure_limits, get_configured_limits
        self._prev_limits = get_configured_limits()
        configure_limits(0, 0)

    def tearDown(self):
        from die_shift_studio.resources import configure_limits
        configure_limits(*self._prev_limits)

    def test_01_resource_quota_namedtuple_and_oas_stream_clamped_by_quota(self):
        """Issue 1a: effective_resource_quota().max_threads + oas_stream.Store.compressed_layout obeys PLP_WF_WORKERS & configure_limits."""
        from die_shift_studio.oas_stream import Store
        from die_shift_studio.resources import configure_limits, effective_resource_quota

        with patch.dict(os.environ, _clean_quota_env(PLP_WF_WORKERS='2', PLP_WF_MEMORY_LIMIT_GB='1.5'), clear=True):
            q = effective_resource_quota()
            # Backward-compatible tuple unpacking AND named attribute access
            w, mb = q
            self.assertEqual((w, mb), (2, 1536))
            self.assertEqual(q.max_threads, 2)
            self.assertEqual(q.max_memory_mb, 1536)
            self.assertEqual(q.workers, 2)
            self.assertEqual(q.memory_mb, 1536)

        with patch.dict(os.environ, _clean_quota_env(), clear=True):
            q_none = effective_resource_quota()
            self.assertIsNone(q_none.max_threads)
            self.assertIsNone(q_none.max_memory_mb)

        # Verify Store.compressed_layout clamps ThreadPoolExecutor(max_workers=...)
        seen_workers = []

        def tracking_tpe(*args, **kwargs):
            mw = kwargs.get('max_workers', args[0] if args else None)
            seen_workers.append(mw)
            return _RealThreadPoolExecutor(*args, **kwargs)

        def run_compressed_layout():
            import shapely
            import shapely.geometry as sg
            with tempfile.TemporaryDirectory() as td:
                store = Store(
                    Path(td), 0.001, 1024 * 1024,
                    create_cells=True, compress_output=True,
                )
                try:
                    # Add 20 packages (> 16 threshold for use_zpool)
                    for i in range(20):
                        store.add(
                            f'PKG_{i:03d}',
                            {'1/0': [shapely.to_wkb(sg.box(0.0, 0.0, 10.0 + (i % 3), 10.0))]},
                            (i * 100.0, 0.0),
                            (0.0, 0.0),
                        )
                    emitted = []
                    store.flush(checkpoint=False)
                    store.compressed_layout(emitted.append, None)
                    self.assertTrue(emitted)
                finally:
                    store.close()

        # Case A: 16 CPUs + PLP_WF_WORKERS=1 -> z_workers=1 -> no ThreadPoolExecutor spawned!
        seen_workers.clear()
        with patch.dict(os.environ, _clean_quota_env(PLP_WF_WORKERS='1'), clear=True), \
             patch('die_shift_studio.oas_stream.os.cpu_count', return_value=16), \
             patch('concurrent.futures.ThreadPoolExecutor', side_effect=tracking_tpe):
            run_compressed_layout()
        self.assertEqual(seen_workers, [], f'PLP_WF_WORKERS=1 must not spawn oas-zlib pool, got {seen_workers}')

        # Case B: 16 CPUs + PLP_WF_WORKERS=2 -> clamped to 2 (not 4)
        seen_workers.clear()
        with patch.dict(os.environ, _clean_quota_env(PLP_WF_WORKERS='2'), clear=True), \
             patch('die_shift_studio.oas_stream.os.cpu_count', return_value=16), \
             patch('concurrent.futures.ThreadPoolExecutor', side_effect=tracking_tpe):
            run_compressed_layout()
        self.assertEqual(seen_workers, [2])

        # Case C: 16 CPUs + configure_limits(2, 0) without env -> clamped to 2
        seen_workers.clear()
        configure_limits(2, 0)
        try:
            with patch.dict(os.environ, _clean_quota_env(), clear=True), \
                 patch('die_shift_studio.oas_stream.os.cpu_count', return_value=16), \
                 patch('concurrent.futures.ThreadPoolExecutor', side_effect=tracking_tpe):
                run_compressed_layout()
            self.assertEqual(seen_workers, [2])
        finally:
            configure_limits(0, 0)

        # Case D: 16 CPUs + no quota -> preserves original cap of 4
        seen_workers.clear()
        with patch.dict(os.environ, _clean_quota_env(), clear=True), \
             patch('die_shift_studio.oas_stream.os.cpu_count', return_value=16), \
             patch('concurrent.futures.ThreadPoolExecutor', side_effect=tracking_tpe):
            run_compressed_layout()
        self.assertEqual(seen_workers, [4])

    def test_02_oas_fixed_copper_shared_clamped_by_quota(self):
        """Issue 1b: oas_fixed_copper.FixedCopper.shared() strictly obeys effective_resource_quota().max_threads."""
        import shapely.geometry as sg
        from die_shift_studio.oas_fixed_copper import FixedCopper
        from die_shift_studio.resources import configure_limits

        seen_workers = []

        def tracking_tpe(*args, **kwargs):
            mw = kwargs.get('max_workers', args[0] if args else None)
            seen_workers.append(mw)
            return _RealThreadPoolExecutor(*args, **kwargs)

        def build_and_run_shared():
            import shapely
            from die_shift_studio.oas_stream import polygon_records
            db = sqlite3.connect(':memory:')
            db.execute('create table packages(name text, target text, x real, y real)')
            fc = FixedCopper(db)
            # 8 fixed copper sources (>= 6 threshold) across 2 packages
            for pkg_i in range(2):
                name = f'PKG_{pkg_i}'
                db.execute('insert into packages values(?,?,?,?)', (name, name, pkg_i * 100.0, 0.0))
                fixed_rows = []
                for src_i in range(8):
                    poly = sg.box(src_i * 20000, 0, src_i * 20000 + 15000, 10000)
                    wkb = shapely.to_wkb(poly)
                    recs = list(polygon_records({'1/0': [wkb]}, dbu=1.0))
                    fixed_rows.append(('1/0', f'S{src_i}', wkb, recs))
                fc.add(name, fixed_rows, 0, 0)
            out = fc.shared(lambda x, y: (0, 0))
            db.close()
            return out

        # Case A: 16 CPUs + PLP_WF_WORKERS=1 -> serial, no ThreadPoolExecutor!
        seen_workers.clear()
        with patch.dict(os.environ, _clean_quota_env(PLP_WF_WORKERS='1'), clear=True), \
             patch('die_shift_studio.oas_fixed_copper.os.cpu_count', return_value=16), \
             patch('concurrent.futures.ThreadPoolExecutor', side_effect=tracking_tpe):
            build_and_run_shared()
        self.assertEqual(seen_workers, [], f'PLP_WF_WORKERS=1 must stay serial in FixedCopper.shared(), got {seen_workers}')

        # Case B: 16 CPUs + PLP_WF_WORKERS=2 -> clamped to 2
        seen_workers.clear()
        with patch.dict(os.environ, _clean_quota_env(PLP_WF_WORKERS='2'), clear=True), \
             patch('die_shift_studio.oas_fixed_copper.os.cpu_count', return_value=16), \
             patch('concurrent.futures.ThreadPoolExecutor', side_effect=tracking_tpe):
            build_and_run_shared()
        self.assertEqual(seen_workers, [2])

        # Case C: 16 CPUs + configure_limits(3, 0) -> clamped to 3
        seen_workers.clear()
        configure_limits(3, 0)
        try:
            with patch.dict(os.environ, _clean_quota_env(), clear=True), \
                 patch('die_shift_studio.oas_fixed_copper.os.cpu_count', return_value=16), \
                 patch('concurrent.futures.ThreadPoolExecutor', side_effect=tracking_tpe):
                build_and_run_shared()
            self.assertEqual(seen_workers, [3])
        finally:
            configure_limits(0, 0)

        # Case D: 16 CPUs + no quota -> preserves original cap of 4
        seen_workers.clear()
        with patch.dict(os.environ, _clean_quota_env(), clear=True), \
             patch('die_shift_studio.oas_fixed_copper.os.cpu_count', return_value=16), \
             patch('concurrent.futures.ThreadPoolExecutor', side_effect=tracking_tpe):
            build_and_run_shared()
        self.assertEqual(seen_workers, [4])

    def test_03_stale_endpoint_cleanup_covers_plan_and_pid_files_and_respects_locks(self):
        """Issue 2: cleanup_stale_project_endpoints cleans dead endpoint-project-*, endpoint-plan-*, and endpoint-<pid>-* files."""
        import psutil
        from RealDataAnalyse.instances import cleanup_stale_project_endpoints, connect
        from RealDataAnalyse.storage import Lease

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_local = root / 'localappdata'
            ipc_dir = fake_local / 'DieShiftAnalyze' / 'ipc'
            ipc_dir.mkdir(parents=True)

            cur_proc = psutil.Process(os.getpid())
            live_desc = json.dumps({'pid': os.getpid(), 'process_created': cur_proc.create_time(), 'instance_id': 'live'})
            dead_desc = json.dumps({'pid': 99999801, 'process_created': 1.0, 'instance_id': 'dead'})

            # Dead files across all 3 cleanable families (total 270 > 256 cap!)
            for i in range(90):
                (ipc_dir / f'endpoint-project-dead{i:03d}.json').write_text(dead_desc, encoding='utf-8')
                (ipc_dir / f'endpoint-plan-dead{i:03d}.json').write_text(dead_desc, encoding='utf-8')
                (ipc_dir / f'endpoint-{999900 + i}-dead{i:03d}.json').write_text(dead_desc, encoding='utf-8')

            # Live files across all 3 families MUST survive
            live_proj = ipc_dir / 'endpoint-project-alive.json'
            live_plan = ipc_dir / 'endpoint-plan-alive.json'
            live_pid = ipc_dir / f'endpoint-{os.getpid()}-a1b2c3d4e5f6.json'
            for fp in (live_proj, live_plan, live_pid):
                fp.write_text(live_desc, encoding='utf-8')

            # Dead endpoint-<pid>-* actively locked by local_ipc.Server (.lock) MUST survive!
            server_locked = ipc_dir / 'endpoint-99999802-serverlocked.json'
            server_locked.write_text(dead_desc, encoding='utf-8')

            # Dead endpoint-plan-* actively protected by .startup.lock MUST survive!
            startup_locked = ipc_dir / 'endpoint-plan-starting.json'
            startup_locked.write_text(dead_desc, encoding='utf-8')

            # Default endpoint.json and unrelated custom endpoint MUST never be touched
            default_ep = ipc_dir / 'endpoint.json'
            default_ep.write_text(dead_desc, encoding='utf-8')
            custom_ep = ipc_dir / 'endpoint-custom.json'
            custom_ep.write_text(dead_desc, encoding='utf-8')

            # Old corrupt endpoint-plan-* and endpoint-<pid>-* cleaned; fresh corrupt kept
            old_corrupt_plan = ipc_dir / 'endpoint-plan-corrupt-old.json'
            old_corrupt_pid = ipc_dir / 'endpoint-99999803-corrupt-old.json'
            fresh_corrupt_pid = ipc_dir / 'endpoint-99999804-corrupt-fresh.json'
            for fp in (old_corrupt_plan, old_corrupt_pid, fresh_corrupt_pid):
                fp.write_text('{', encoding='utf-8')
            old_ts = time.time() - 300.0
            os.utime(old_corrupt_plan, (old_ts, old_ts))
            os.utime(old_corrupt_pid, (old_ts, old_ts))

            with Lease(server_locked), Lease(str(startup_locked) + '.startup'):
                removed = cleanup_stale_project_endpoints(ipc_dir)
                self.assertEqual(removed, 272)  # 270 dead (90*3) + 2 old corrupt
                for kept in (live_proj, live_plan, live_pid, server_locked, startup_locked,
                             default_ep, custom_ep, fresh_corrupt_pid):
                    self.assertTrue(kept.is_file(), f'Should have preserved {kept.name}')
                self.assertFalse(old_corrupt_plan.exists())
                self.assertFalse(old_corrupt_pid.exists())

            # End-to-end connect() test: >256 dead endpoint-<pid>-* & endpoint-plan-* files do NOT trip 256 cap
            for i in range(140):
                (ipc_dir / f'endpoint-plan-cap{i:03d}.json').write_text(dead_desc, encoding='utf-8')
                (ipc_dir / f'endpoint-{998000 + i}-cap{i:03d}.json').write_text(dead_desc, encoding='utf-8')
            proj = root / 'demo.dshift.json'
            proj.write_text('{}', encoding='utf-8')
            stop = threading.Event()
            stop.set()  # Stop immediately after candidate discovery so no real backend launches
            with patch.dict(os.environ, {'LOCALAPPDATA': str(fake_local)}, clear=False):
                with self.assertRaises(InterruptedError):
                    connect(proj, default_ep, stop, lambda _: None)
            self.assertEqual(list(ipc_dir.glob('endpoint-plan-cap*.json')), [])
            self.assertEqual(list(ipc_dir.glob('endpoint-998*-cap*.json')), [])

    def test_04_standalone_cli_quota_injected_into_child_env_and_forwarded_before_session_prepare(self):
        """Issue 3: Without PLP_WF_* env, CLI --workers/--memory-mb injects child env AND sends output.configure BEFORE session.prepare."""
        from RealDataAnalyse.instances import prepare
        from RealDataAnalyse.transport import BACKEND_DIE_SHIFT, BACKEND_DIE_WARP, BACKEND_LAYER, Transport, _clean_child_env

        # 1) _clean_child_env injects PLP_WF_WORKERS & PLP_WF_MEMORY_LIMIT_GB when explicit workers/memory_mb given
        with patch.dict(os.environ, _clean_quota_env(), clear=True):
            env_default = _clean_child_env(BACKEND_DIE_SHIFT)
            self.assertNotIn('PLP_WF_WORKERS', env_default)
            self.assertNotIn('PLP_WF_MEMORY_LIMIT_GB', env_default)

            for be in (BACKEND_DIE_SHIFT, BACKEND_LAYER, BACKEND_DIE_WARP):
                env_cli = _clean_child_env(be, workers=3, memory_mb=1536)
                self.assertEqual(env_cli.get('PLP_WF_WORKERS'), '3')
                self.assertAlmostEqual(float(env_cli.get('PLP_WF_MEMORY_LIMIT_GB')), 1.5, places=6)

        # Existing tighter outer env is never loosened by larger CLI workers/memory_mb
        with patch.dict(os.environ, _clean_quota_env(PLP_WF_WORKERS='2', PLP_WF_MEMORY_LIMIT_GB='1.0'), clear=True):
            env_tight = _clean_child_env(BACKEND_DIE_SHIFT, workers=8, memory_mb=4096)
            self.assertEqual(env_tight.get('PLP_WF_WORKERS'), '2')
            self.assertAlmostEqual(float(env_tight.get('PLP_WF_MEMORY_LIMIT_GB')), 1.0, places=6)

        # 2) instances.prepare() sends output.configure BEFORE session.prepare when CLI quota is set (no PLP_WF_* env!)
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / 'demo.dshift.json'
            proj.write_text('{}', encoding='utf-8')
            calls = []
            state = {'prepared': False}

            class FakeTransport:
                process = None
                starting = None
                descriptor = None
                expected_instance = None
                timeout = 15
                workers = 2
                memory_mb = 2048

                def alive(self):
                    return True

                def request(self, cmd, args=None, stop=None, retries=5, **kw):
                    calls.append((cmd, dict(args) if isinstance(args, dict) else args))
                    if cmd == 'info':
                        return {
                            'result': {
                                'backend': 'DieShiftAnalyze',
                                'instance_id': 'inst-1',
                                'project': str(proj),
                                'ready': state['prepared'],
                                'running': False,
                                'preparing_task': None,
                            }
                        }
                    if cmd == 'output.configure':
                        return {'status': 'completed', 'result': args}
                    if cmd == 'session.prepare':
                        state['prepared'] = True
                        return {'status': 'accepted', 'task_id': 'prep-1'}
                    raise AssertionError(f'Unexpected cmd: {cmd}')

            with patch.dict(os.environ, _clean_quota_env(), clear=True):
                info = prepare(FakeTransport(), proj, threading.Event(), lambda _: None, timeout=5)
            self.assertTrue(info['ready'])
            cmd_names = [c[0] for c in calls]
            self.assertIn('output.configure', cmd_names)
            self.assertIn('session.prepare', cmd_names)
            idx_cfg = cmd_names.index('output.configure')
            idx_prep = cmd_names.index('session.prepare')
            self.assertLess(idx_cfg, idx_prep, f'output.configure must precede session.prepare, got {calls}')
            self.assertEqual(calls[idx_cfg][1], {'max_threads': 2, 'max_memory_mb': 2048})

            # 3) Also verifies output.configure precedes project.open on an idle backend when quota is passed explicitly
            calls2 = []
            state2 = {'opened': False}

            class FakeIdleTransport:
                process = None
                starting = None
                descriptor = None
                expected_instance = None
                timeout = 15

                def alive(self):
                    return True

                def request(self, cmd, args=None, stop=None, retries=5, **kw):
                    calls2.append((cmd, dict(args) if isinstance(args, dict) else args))
                    if cmd == 'info':
                        if state2['opened']:
                            return {'result': {'backend': 'DieWarpStudio', 'instance_id': 'w1', 'project': str(proj), 'ready': True}}
                        return {'result': {'backend': 'DieWarpStudio', 'instance_id': 'w1', 'project': '', 'ready': False}}
                    if cmd == 'output.configure':
                        return {'status': 'completed', 'result': args}
                    if cmd == 'project.open':
                        state2['opened'] = True
                        return {'status': 'accepted', 'task_id': 'open-1'}
                    raise AssertionError(f'Unexpected cmd: {cmd}')

                def wait_task(self, tid, stop, timeout=0, progress=None):
                    return {'ready': True}

            with patch.dict(os.environ, _clean_quota_env(), clear=True):
                info2 = prepare(FakeIdleTransport(), proj, threading.Event(), lambda _: None,
                                timeout=5, workers=3, memory_mb=1024)
            self.assertTrue(info2['ready'])
            cmd_names2 = [c[0] for c in calls2]
            self.assertLess(cmd_names2.index('output.configure'), cmd_names2.index('project.open'))
            self.assertEqual(calls2[cmd_names2.index('output.configure')][1], {'max_threads': 3, 'max_memory_mb': 1024})

            # 4) Transport.launch() forwards self.workers / self.memory_mb into spawned child env
            ep = Path(td) / 'ep.json'
            t = Transport(ep, backend=BACKEND_DIE_SHIFT, workers=2, memory_mb=1024)
            self.assertEqual(t.workers, 2)
            self.assertEqual(t.memory_mb, 1024)
            captured_env = {}

            class _FakePopen:
                pid = 123456
                def poll(self):
                    return None

            def fake_popen(cmd, **kw):
                captured_env.update(kw.get('env') or {})
                return _FakePopen()

            fake_app = Path(td) / 'Die_Shift_Analyze_V184.exe'
            fake_app.write_bytes(b'MZ')
            with patch.dict(os.environ, _clean_quota_env(), clear=True), \
                 patch('RealDataAnalyse.transport.sibling_app', return_value=fake_app), \
                 patch('RealDataAnalyse.transport._ensure_executable'), \
                 patch('RealDataAnalyse.transport.subprocess.Popen', side_effect=fake_popen), \
                 patch('RealDataAnalyse.transport._suppress_backend_foreground_win32'), \
                 patch('RealDataAnalyse.transport.register_linked_backend'):
                t.launch(proj)
            self.assertEqual(captured_env.get('PLP_WF_WORKERS'), '2')
            self.assertAlmostEqual(float(captured_env.get('PLP_WF_MEMORY_LIMIT_GB')), 1.0, places=6)

    def test_05_measured_ui_output_configure_applies_limits_and_tolerates_stale_output_dir(self):
        """Issue 3 backend side: DieShiftAnalyze output.configure applies configure_limits even with stale pre-existing output_directory."""
        from die_shift_studio.measured_core import Options
        from die_shift_studio.measured_ui import MeasuredOutput
        from die_shift_studio.qt_compat import QtWidgets as W
        from die_shift_studio.resources import configure_limits, effective_resource_quota, get_configured_limits

        app = W.QApplication.instance() or W.QApplication([])
        host = W.QWidget()
        layout = W.QVBoxLayout(host)

        class _FakeWindow(W.QWidget):
            remote_locked = False
            data = None
            project_path = None
            setting_sections = {}
            _tasks = []
            view_settings = type('VS', (), {'max_threads': 0, 'max_memory_mb': 0})()
            def __init__(self):
                super().__init__()
                self.task_control = type('TC', (), {'button': W.QPushButton(self)})()
            def collapsible(self, parent_layout, title, sections):
                body = W.QWidget(self)
                form = W.QFormLayout(body)
                return W.QPushButton(title, self), body, form
            def _effective_configured_limits(self, max_threads=None, max_memory_mb=None):
                t = 0 if max_threads is None else int(max_threads)
                m = 0 if max_memory_mb is None else int(max_memory_mb)
                return t, m

        fake_w = _FakeWindow()
        layout = W.QVBoxLayout(fake_w)
        mo = MeasuredOutput(fake_w, layout)
        try:
            class _FakeServer:
                def close(self):
                    pass

            mo.server = _FakeServer()
            # Simulate a stale output_directory saved on another machine
            mo.options = Options(output_directory='/nonexistent/stale/dir/from/old/machine', max_memory_mb=0, max_threads=0)
            configure_limits(0, 0)
            with patch.dict(os.environ, _clean_quota_env(), clear=True):
                reply = mo.command('output.configure', {'max_threads': 2, 'max_memory_mb': 1536})
                self.assertEqual(reply['status'], 'completed')
                self.assertEqual(get_configured_limits(), (2, 1536))
                self.assertEqual(effective_resource_quota().max_threads, 2)
                self.assertEqual(effective_resource_quota().max_memory_mb, 1536)

                # Explicit nonexistent output_directory in args MUST still raise ValueError
                with self.assertRaises(ValueError):
                    mo.command('output.configure', {'output_directory': '/still/does/not/exist'})

                # Disabling IPC restores window/baseline configured limits
                fake_w.task_control.cancel = lambda: None
                fake_w.controls = type('C', (), {'count': lambda self: 0})()
                fake_w.run_button = W.QPushButton(fake_w)
                fake_w.job_combo = W.QComboBox(fake_w)
                fake_w.save_button = W.QPushButton(fake_w)
                fake_w.preview_tabs = W.QTabWidget(fake_w)
                mo.stop(disable=True)
                self.assertEqual(get_configured_limits(), (0, 0))
        finally:
            mo.timer.stop()
            fake_w.close()
            host.close()
            app.processEvents()
            configure_limits(0, 0)


if __name__ == '__main__':
    unittest.main()
