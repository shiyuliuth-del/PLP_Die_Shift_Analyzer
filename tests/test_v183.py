"""V183 tests: Multi-instance parallel isolation & Workbench V40 resource quota compliance."""
from concurrent.futures import ProcessPoolExecutor
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import gdstk

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


def _spawn_env_probe():
    return {
        'PYINSTALLER_RESET_ENVIRONMENT': os.environ.get('PYINSTALLER_RESET_ENVIRONMENT'),
        'OMP_NUM_THREADS': os.environ.get('OMP_NUM_THREADS'),
        'OPENBLAS_NUM_THREADS': os.environ.get('OPENBLAS_NUM_THREADS'),
        'MKL_NUM_THREADS': os.environ.get('MKL_NUM_THREADS'),
        'NUMEXPR_NUM_THREADS': os.environ.get('NUMEXPR_NUM_THREADS'),
    }


def _bootstrap_probe_hook(marker_list_ignored=None):
    os.environ['V183_BOOTSTRAP_RAN'] = '1'


def _spawn_bootstrap_probe():
    res = _spawn_env_probe()
    res['V183_BOOTSTRAP_RAN'] = os.environ.get('V183_BOOTSTRAP_RAN')
    return res


def _create_mini_gds_and_project(folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    gds_path = folder / 'mini.gds'
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    top.add(gdstk.rectangle((0, 0), (200, 200), layer=100, datatype=0))
    top.add(gdstk.rectangle((40, 40), (160, 160), layer=200, datatype=0))
    top.add(gdstk.rectangle((60, 80), (140, 120), layer=10, datatype=0))
    lib.write_gds(str(gds_path))
    proj_path = folder / 'mini.dshift.json'
    proj_path.write_text(
        json.dumps({
            'schema_version': 5,
            'gds_path': 'mini.gds',
            'top_cell': 'TOP',
            'parameters': {'line_width_um': 10.0, 'line_space_um': 10.0},
            'roles': {'100/0': '封装边框', '200/0': '芯片边框', '10/0': '固定RDL'},
        }, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    return gds_path, proj_path


class TestV183MultiInstanceParallelIsolation(unittest.TestCase):
    def setUp(self):
        from die_shift_studio.resources import configure_limits, get_configured_limits
        self._prev_limits = get_configured_limits()
        configure_limits(0, 0)

    def tearDown(self):
        from die_shift_studio.resources import configure_limits
        configure_limits(*self._prev_limits)

    def test_01_global_queue_bypass_custom_lock_dir_and_preserved_locks(self):
        from RealDataAnalyse.storage import (
            GlobalRunQueue,
            Lease,
            default_queue_lock_path,
            is_global_queue_disabled,
        )
        from die_shift_studio.worker_health import (
            default_queue_lock_path as wh_default_queue_lock_path,
            is_global_queue_disabled as wh_is_global_queue_disabled,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            custom_a = root / 'locks_a'
            custom_b = root / 'locks_b'
            fake_local = root / 'unused_localappdata'

            # 1) Custom RDA_QUEUE_LOCK_DIR redirects global lock paths in both storage & worker_health
            env_a = {'LOCALAPPDATA': str(fake_local), 'RDA_QUEUE_LOCK_DIR': str(custom_a)}
            with patch.dict(os.environ, env_a, clear=False):
                os.environ.pop('RDA_DISABLE_GLOBAL_QUEUE', None)
                self.assertFalse(is_global_queue_disabled())
                self.assertFalse(wh_is_global_queue_disabled())
                p_compute = default_queue_lock_path('compute')
                p_finalize = default_queue_lock_path('finalize')
                self.assertEqual(p_compute.parent.resolve(), custom_a.resolve())
                self.assertEqual(p_compute.name, 'global-compute')
                self.assertEqual(p_finalize.name, 'global-finalize')
                self.assertEqual(wh_default_queue_lock_path('compute').resolve(), p_compute.resolve())
                self.assertEqual(wh_default_queue_lock_path('finalize').resolve(), p_finalize.resolve())
                self.assertFalse(fake_local.exists())

                # Holding compute lock in custom_a does not block custom_b
                with GlobalRunQueue(role='compute'):
                    with patch.dict(os.environ, {'RDA_QUEUE_LOCK_DIR': str(custom_b)}, clear=False):
                        with GlobalRunQueue(role='compute') as qb:
                            self.assertEqual(qb.path.parent.resolve(), custom_b.resolve())

            # 2) RDA_DISABLE_GLOBAL_QUEUE=1 bypasses machine-wide GlobalRunQueue completely
            with patch.dict(os.environ, {'LOCALAPPDATA': str(fake_local), 'RDA_DISABLE_GLOBAL_QUEUE': '1'}, clear=False):
                os.environ.pop('RDA_QUEUE_LOCK_DIR', None)
                self.assertTrue(is_global_queue_disabled())
                self.assertTrue(wh_is_global_queue_disabled())
                stop = threading.Event()
                with GlobalRunQueue(role='compute', stop=stop) as q1:
                    self.assertIsNone(q1.path)
                    # Second concurrent machine-wide holder enters immediately without blocking
                    with GlobalRunQueue(role='compute', stop=stop) as q2:
                        self.assertIsNone(q2.path)
                    with GlobalRunQueue(role='finalize', stop=stop) as qf:
                        self.assertIsNone(qf.path)
                self.assertFalse(fake_local.exists())

                # 3) Per-task SQLite Lease is STILL enforced even when RDA_DISABLE_GLOBAL_QUEUE=1
                db_path = root / 'task.sqlite'
                with Lease(db_path):
                    with self.assertRaises(RuntimeError):
                        Lease(db_path)

                # 4) Explicit per-endpoint backend lock is STILL enforced even when RDA_DISABLE_GLOBAL_QUEUE=1
                ep_lock_path = root / 'endpoint-project-abc.json.batch-run'
                with GlobalRunQueue(str(ep_lock_path), stop=stop):
                    stop2 = threading.Event()
                    blocked = threading.Event()
                    err = []

                    def waiter():
                        try:
                            with GlobalRunQueue(
                                str(ep_lock_path),
                                stop=stop2,
                                progress=lambda _: blocked.set(),
                            ):
                                pass
                        except InterruptedError as exc:
                            err.append(exc)

                    t = threading.Thread(target=waiter, daemon=True)
                    t.start()
                    self.assertTrue(blocked.wait(3.0), 'Per-endpoint lock must still serialize shared endpoints')
                    stop2.set()
                    t.join(3.0)
                    self.assertEqual(len(err), 1)

            # 5) Explicit disabled=True bypasses even without env var (CLI --no-global-queue path)
            with patch.dict(os.environ, {'RDA_QUEUE_LOCK_DIR': str(custom_a)}, clear=False):
                os.environ.pop('RDA_DISABLE_GLOBAL_QUEUE', None)
                with GlobalRunQueue(role='compute'):
                    with GlobalRunQueue(role='compute', disabled=True) as q_no:
                        self.assertIsNone(q_no.path)

    def test_02_cli_no_global_queue_and_runner_variants(self):
        from RealDataAnalyse.headless import build_parser, example_headless_config, is_headless_argv
        from RealDataAnalyse.layer_runner import LayerRunner
        from RealDataAnalyse.rigid_backend import RigidRunner
        from RealDataAnalyse.runner import Runner
        from RealDataAnalyse.storage import GlobalRunQueue

        # --no-global-queue parses cleanly and does NOT force headless mode for GUI invocations
        parser = build_parser()
        args = parser.parse_args(['--project', '/tmp/proj', '--no-global-queue'])
        self.assertTrue(args.no_global_queue)
        with patch.dict(os.environ, {}, clear=False):
            for k in ('RDA_HEADLESS', 'REALDATA_HEADLESS', 'PLP_WF_HEADLESS'):
                os.environ.pop(k, None)
            self.assertFalse(is_headless_argv(['--project', '/tmp/proj', '--no-global-queue']))
        self.assertIn('no_global_queue', example_headless_config())

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, proj = _create_mini_gds_and_project(root / 'Job')
            db = root / 'Job' / 'RealDataAnalyse' / 'Tasks' / 't.sqlite'
            out = root / 'Job' / 'RealDataAnalyse' / 'Output' / 'out.oas'
            ep = root / 'ep.json'

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop('RDA_DISABLE_GLOBAL_QUEUE', None)
                os.environ.pop('PLP_WF_WORKERS', None)
                os.environ.pop('PLP_WF_MEMORY_LIMIT_GB', None)

                r_default = Runner(db, ep, proj, out)
                self.assertFalse(r_default._global_queue_disabled())

                r_bypass = Runner(db, ep, proj, out, no_global_queue=True)
                self.assertTrue(r_bypass._global_queue_disabled())

                lr_bypass = LayerRunner(db, ep, proj, out, no_global_queue=True)
                self.assertTrue(lr_bypass._global_queue_disabled())

                rr_bypass = RigidRunner(db, proj, out, no_global_queue=True)
                self.assertTrue(rr_bypass._global_queue_disabled())

                # Holding global lock in custom dir while Runner has no_global_queue=True must not block GlobalRunQueue(disabled=True)
                custom_lock = root / 'locks'
                with patch.dict(os.environ, {'RDA_QUEUE_LOCK_DIR': str(custom_lock)}, clear=False):
                    with GlobalRunQueue(role='compute'):
                        with GlobalRunQueue(role='compute', disabled=r_bypass._global_queue_disabled()):
                            pass

    def test_03_pyinstaller_reset_env_pop_and_blas_thread_pinning(self):
        from die_shift_studio.worker_health import (
            BLAS_THREAD_ENV_VARS,
            bootstrap_spawn_worker,
            clean_pyinstaller_env,
            clear_pyinstaller_reset_env,
            init_spawn_worker,
            pin_worker_blas_threads,
        )

        # 1) Entry points explicitly pop PYINSTALLER_RESET_ENVIRONMENT right after freeze_support()
        for rel in ('main.py', 'RealDataAnalyse/main.py', 'RealDataAnalyse/headless.py'):
            src = (ROOT / rel).read_text(encoding='utf-8')
            self.assertIn("os.environ.pop('PYINSTALLER_RESET_ENVIRONMENT', None)", src, rel)

        # 2) clean_pyinstaller_env re-injects PYINSTALLER_RESET_ENVIRONMENT ONLY in returned dict (for external subprocesses)
        with patch.dict(os.environ, {'PYINSTALLER_RESET_ENVIRONMENT': '1'}, clear=False):
            popped = clear_pyinstaller_reset_env()
            self.assertEqual(popped, '1')
            self.assertNotIn('PYINSTALLER_RESET_ENVIRONMENT', os.environ)
            child_env = clean_pyinstaller_env(force_clean=True)
            self.assertEqual(child_env.get('PYINSTALLER_RESET_ENVIRONMENT'), '1')
            self.assertNotIn('PYINSTALLER_RESET_ENVIRONMENT', os.environ)

        # 3) pin_worker_blas_threads sets unset/blank vars to '1' and preserves explicit outer overrides
        sample = {'OMP_NUM_THREADS': '3', 'OPENBLAS_NUM_THREADS': '', 'MKL_NUM_THREADS': '   '}
        pin_worker_blas_threads(sample)
        self.assertEqual(sample['OMP_NUM_THREADS'], '3')
        self.assertEqual(sample['OPENBLAS_NUM_THREADS'], '1')
        self.assertEqual(sample['MKL_NUM_THREADS'], '1')
        self.assertEqual(sample['NUMEXPR_NUM_THREADS'], '1')

        # 4) Real ProcessPoolExecutor('spawn') verifies child has no PYINSTALLER_RESET_ENVIRONMENT and BLAS=1
        env_patch = {'PYINSTALLER_RESET_ENVIRONMENT': '1'}
        saved = {k: os.environ.get(k) for k in (*BLAS_THREAD_ENV_VARS, 'PYINSTALLER_RESET_ENVIRONMENT')}
        try:
            os.environ.update(env_patch)
            for var in BLAS_THREAD_ENV_VARS:
                os.environ.pop(var, None)
            clear_pyinstaller_reset_env()
            ctx = multiprocessing.get_context('spawn')
            with ProcessPoolExecutor(max_workers=1, mp_context=ctx, initializer=init_spawn_worker) as pool:
                got = pool.submit(_spawn_env_probe).result(timeout=20)
            self.assertIsNone(got['PYINSTALLER_RESET_ENVIRONMENT'])
            for var in BLAS_THREAD_ENV_VARS:
                self.assertEqual(got[var], '1', f'Expected {var}=1 in spawned worker, got {got}')

            # Outer override must be respected inside bootstrap_spawn_worker
            os.environ['OMP_NUM_THREADS'] = '2'
            with ProcessPoolExecutor(
                max_workers=1,
                mp_context=ctx,
                initializer=bootstrap_spawn_worker,
                initargs=('tests.test_v183', '_bootstrap_probe_hook', ()),
            ) as pool:
                got2 = pool.submit(_spawn_bootstrap_probe).result(timeout=20)
            self.assertEqual(got2['V183_BOOTSTRAP_RAN'], '1')
            self.assertEqual(got2['OMP_NUM_THREADS'], '2')
            self.assertEqual(got2['OPENBLAS_NUM_THREADS'], '1')
            self.assertEqual(got2['MKL_NUM_THREADS'], '1')
            self.assertEqual(got2['NUMEXPR_NUM_THREADS'], '1')
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_04_sealed_oas_and_rigid_runner_respect_workbench_quotas(self):
        from RealDataAnalyse.rigid_backend import RigidRunner
        from RealDataAnalyse.runner import Runner
        from RealDataAnalyse.sealed_oas import compose_cblock, compose_streamed

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, proj = _create_mini_gds_and_project(root / 'Job')
            db = root / 'Job' / 'RealDataAnalyse' / 'Tasks' / 't.sqlite'
            out = root / 'Job' / 'RealDataAnalyse' / 'Output' / 'out.oas'
            ep = root / 'ep.json'

            # Build 4 tiny real OAS shards so compose_streamed & compose_cblock can exercise pool sizing
            segs = []
            for idx in range(4):
                seg_path = root / f'seg_{idx}.oas'
                lib = gdstk.Library(unit=1e-6, precision=1e-9)
                top = lib.new_cell('TopCell')
                pkg = lib.new_cell(f'Package_{idx + 1:06d}')
                pkg.add(gdstk.rectangle((0, 0), (10, 10), layer=10, datatype=0))
                top.add(gdstk.Reference(pkg, (idx * 50.0, 0.0)))
                lib.write_oas(str(seg_path), compression_level=1)
                segs.append({'stage': str(seg_path)})

            # 1) RigidRunner constrained by PLP_WF_WORKERS and PLP_WF_MEMORY_LIMIT_GB
            fake_prof = {
                'cpu': 16, 'available_memory_mb': 32768, 'total_memory_mb': 65536,
                'workers': 14, 'worker_capacity': 14, 'memory_budget_mb': 11468, 'process_workers': 14,
            }
            with patch.dict(os.environ, {'PLP_WF_WORKERS': '2', 'PLP_WF_MEMORY_LIMIT_GB': '4.0'}, clear=False), \
                 patch('die_shift_studio.resources.resource_profile', return_value=fake_prof):
                rr = RigidRunner(db, proj, out, workers=0)
                self.assertEqual(rr.workers, 2)
                self.assertEqual(rr.memory_mb, 4096)
                r = Runner(db, ep, proj, out, workers=0, memory_mb=0)
                self.assertEqual(r.workers, 2)
                self.assertEqual(r.memory_mb, 4096)

            # Tight memory quota (0.5 GB = 512 MB -> 512*0.75//256 = 1 worker) caps RigidRunner even if workers=6
            with patch.dict(os.environ, {'PLP_WF_WORKERS': '6', 'PLP_WF_MEMORY_LIMIT_GB': '0.5'}, clear=False), \
                 patch('die_shift_studio.resources.resource_profile', return_value=fake_prof):
                rr_mem = RigidRunner(db, proj, out, workers=6)
                self.assertEqual(rr_mem.memory_mb, 512)
                self.assertEqual(rr_mem.workers, 1)

            # 2) compose_streamed & compose_cblock respect PLP_WF_WORKERS=2 and PLP_WF_MEMORY_LIMIT_GB=0.5
            captured_workers = []
            orig_ppe = ProcessPoolExecutor

            def tracking_ppe(*a, **kw):
                mw = kw.get('max_workers', a[0] if a else None)
                captured_workers.append(mw)
                return orig_ppe(*a, **kw)

            stop = threading.Event()
            with patch.dict(os.environ, {'PLP_WF_WORKERS': '2', 'PLP_WF_MEMORY_LIMIT_GB': '4.0', 'RDA_DISABLE_GLOBAL_QUEUE': '1'}, clear=False), \
                 patch('die_shift_studio.resources.resource_profile', return_value=fake_prof), \
                 patch('concurrent.futures.ProcessPoolExecutor', side_effect=tracking_ppe):
                compose_streamed(segs, root / 'joined_streamed.oas', stop, level=1)
                compose_cblock(segs, root / 'joined_cblock.oas', stop, level=1)
            self.assertTrue((root / 'joined_streamed.oas').is_file())
            self.assertTrue((root / 'joined_cblock.oas').is_file())
            self.assertTrue(captured_workers, 'Expected bounded ProcessPoolExecutor to be created')
            self.assertTrue(all(w <= 2 for w in captured_workers), f'Workers exceeded quota 2: {captured_workers}')

            # Tight memory quota 0.5 GB -> int(512 * 0.45) // 192 = 1 -> stays serial (no ProcessPoolExecutor spawn!)
            captured_workers.clear()
            with patch.dict(os.environ, {'PLP_WF_WORKERS': '8', 'PLP_WF_MEMORY_LIMIT_GB': '0.5', 'RDA_DISABLE_GLOBAL_QUEUE': '1'}, clear=False), \
                 patch('die_shift_studio.resources.resource_profile', return_value=fake_prof), \
                 patch('concurrent.futures.ProcessPoolExecutor', side_effect=tracking_ppe):
                compose_streamed(segs, root / 'joined_streamed_low.oas', stop, level=1)
                compose_cblock(segs, root / 'joined_cblock_low.oas', stop, level=1)
            self.assertEqual(captured_workers, [], f'Low memory quota should cap lanes to 1 (serial), got {captured_workers}')

    def test_05_die_shift_startup_config_resources_gui_and_headless_quotas(self):
        from die_shift_studio.measured_core import Options
        from die_shift_studio.qt_compat import QtWidgets as W
        from die_shift_studio.resources import configure_limits, get_configured_limits, resource_profile
        from die_shift_studio.startup_config import load_startup_config
        from die_shift_studio.gui import MainWindow, apply_startup_config
        from die_shift_studio.headless import run_headless

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, proj = _create_mini_gds_and_project(root / 'Job')

            # 1) startup_config.py reads workers & memory_mb for app == 'die_shift' (JSON > env fallback)
            cfg_file = root / 'Die_Shift_Analyze.startup.json'
            cfg_file.write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'workers': 3,
                'memory_mb': 2048,
            }), encoding='utf-8')
            with patch.dict(os.environ, {'PLP_WF_WORKERS': '6', 'PLP_WF_MEMORY_LIMIT_GB': '8.0'}, clear=False):
                cfg = load_startup_config('die_shift', base_dir=root)
                self.assertTrue(cfg.enabled)
                self.assertEqual(cfg.workers, 3)
                self.assertEqual(cfg.memory_mb, 2048)
                self.assertFalse(cfg.auto_create_task)
                self.assertFalse(cfg.auto_compute_panel)

            # Env fallback when JSON omits workers/memory_mb
            cfg_file.write_text(json.dumps({'auto_open': True, 'project': str(proj)}), encoding='utf-8')
            with patch.dict(os.environ, {'PLP_WF_WORKERS': '2', 'PLP_WF_MEMORY_LIMIT_GB': '1.5'}, clear=False):
                cfg_env = load_startup_config('die_shift', base_dir=root)
                self.assertEqual(cfg_env.workers, 2)
                self.assertEqual(cfg_env.memory_mb, 1536)

                # resource_profile() and Options.memory_budget_mb(measured=True) obey PLP_WF_*
                prof = resource_profile()
                self.assertLessEqual(prof['workers'], 2)
                self.assertLessEqual(prof['memory_budget_mb'], 1536)
                opt_budget = Options().memory_budget_mb(prof, measured=True)
                self.assertLessEqual(opt_budget, 1536)

            # 2) DieShiftAnalyze GUI applies startup workers/memory_mb and keeps them across load_view_settings()
            app = W.QApplication.instance() or W.QApplication([])
            cfg_file.write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'workers': 2,
                'memory_mb': 1024,
            }), encoding='utf-8')
            win = MainWindow()
            try:
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop('PLP_WF_WORKERS', None)
                    os.environ.pop('PLP_WF_MEMORY_LIMIT_GB', None)
                    os.environ.pop('DIE_SHIFT_WORKBENCH', None)
                    os.environ.pop('PLP_WF_STARTUP_CONFIG', None)
                    apply_startup_config(win, base_dir=root)
                    self.assertEqual(get_configured_limits(), (2, 1024))
                    # Simulate project reload with default max_threads=0, max_memory_mb=0 -> quota MUST persist!
                    win.load_view_settings()
                    self.assertEqual(get_configured_limits(), (2, 1024))
            finally:
                win.close()
                app.processEvents()

            # 3) DieShiftAnalyze headless applies startup quota during run and restores prior limits in finally
            configure_limits(0, 0)
            seen_limits = []
            import die_shift_studio.core as dsa_core
            orig_read_gds = dsa_core.read_gds

            def spy_read_gds(*a, **kw):
                seen_limits.append(get_configured_limits())
                return orig_read_gds(*a, **kw)

            out_result = root / 'inspect_res.json'
            out_log = root / 'explicit.log'
            with patch('die_shift_studio.core.read_gds', side_effect=spy_read_gds):
                code = run_headless([
                    '--config', str(cfg_file),
                    '--action', 'inspect',
                    '--result', str(out_result),
                    '--log', str(out_log),
                ])
            self.assertEqual(code, 0)
            self.assertEqual(seen_limits, [(2, 1024)])
            self.assertEqual(get_configured_limits(), (0, 0))
            self.assertTrue(out_log.is_file())

    def test_06_qsettings_isolated_under_die_shift_workbench(self):
        from die_shift_studio.qt_compat import QtCore, QtWidgets as W
        from RealDataAnalyse.gui import Window
        from RealDataAnalyse.transport import BACKEND_DIE_SHIFT, BACKEND_DIE_WARP, BACKEND_LAYER

        app = W.QApplication.instance() or W.QApplication([])
        settings = QtCore.QSettings('DieShiftAnalyze', 'RealDataAnalyse')
        orig_backend = settings.value('backend/selected', None)
        orig_endpoint = settings.value('endpoint', None)
        sentinel_ep = '/sentinel/global/endpoint-v183.json'
        try:
            settings.setValue('backend/selected', BACKEND_DIE_WARP)
            settings.setValue('endpoint', sentinel_ep)
            settings.sync()

            # Under DIE_SHIFT_WORKBENCH=1, GUI does not inherit or overwrite global backend/selected or endpoint
            with patch.dict(os.environ, {'DIE_SHIFT_WORKBENCH': '1'}, clear=False):
                os.environ.pop('RDA_BACKEND', None)
                win = Window()
                try:
                    win.timer.stop()
                    self.assertEqual(win.current_backend(), BACKEND_DIE_SHIFT)
                    self.assertNotEqual(win.endpoint.text(), sentinel_ep)

                    win.backend_combo.setCurrentText(BACKEND_LAYER)
                    win.endpoint.setText('/tmp/wb-instance-isolated/endpoint.json')
                    win.endpoint.editingFinished.emit()
                    app.processEvents()
                    settings.sync()

                    self.assertEqual(settings.value('backend/selected'), BACKEND_DIE_WARP)
                    self.assertEqual(settings.value('endpoint'), sentinel_ep)
                finally:
                    win.close()
                    app.processEvents()

            # Standalone mode (without DIE_SHIFT_WORKBENCH) preserves normal QSettings read/write
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop('DIE_SHIFT_WORKBENCH', None)
                os.environ.pop('RDA_BACKEND', None)
                win2 = Window()
                try:
                    win2.timer.stop()
                    self.assertEqual(win2.current_backend(), BACKEND_DIE_WARP)
                    self.assertEqual(win2.endpoint.text(), sentinel_ep)
                    win2.backend_combo.setCurrentText(BACKEND_LAYER)
                    settings.sync()
                    self.assertEqual(settings.value('backend/selected'), BACKEND_LAYER)
                finally:
                    win2.close()
                    app.processEvents()
        finally:
            if orig_backend is None:
                settings.remove('backend/selected')
            else:
                settings.setValue('backend/selected', orig_backend)
            if orig_endpoint is None:
                settings.remove('endpoint')
            else:
                settings.setValue('endpoint', orig_endpoint)
            settings.sync()

    def test_07_stale_project_endpoint_cleanup_prevents_256_limit(self):
        import psutil
        from RealDataAnalyse.instances import cleanup_stale_project_endpoints, connect
        from RealDataAnalyse.storage import Lease

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_local = root / 'localappdata'
            ipc_dir = fake_local / 'DieShiftAnalyze' / 'ipc'
            ipc_dir.mkdir(parents=True)

            # Create 270 dead-PID endpoint-project-*.json files (> 256 cap!)
            for i in range(270):
                (ipc_dir / f'endpoint-project-dead{i:04d}.json').write_text(
                    json.dumps({'pid': 99999900 + i, 'process_created': 1.0, 'instance_id': f'dead-{i}'}),
                    encoding='utf-8',
                )
            # Live PID project endpoint (current process) must be kept
            cur_proc = psutil.Process(os.getpid())
            live_ep = ipc_dir / 'endpoint-project-live0001.json'
            live_ep.write_text(
                json.dumps({'pid': os.getpid(), 'process_created': cur_proc.create_time(), 'instance_id': 'live-1'}),
                encoding='utf-8',
            )
            # Recycled-PID project endpoint (current PID but completely different process_created) must be cleaned!
            recycled_ep = ipc_dir / 'endpoint-project-recycled.json'
            recycled_ep.write_text(
                json.dumps({'pid': os.getpid(), 'process_created': 1.0, 'instance_id': 'recycled-1'}),
                encoding='utf-8',
            )
            # Starting endpoint protected by active .startup.lock must be kept even with dead PID
            starting_ep = ipc_dir / 'endpoint-project-starting.json'
            starting_ep.write_text(
                json.dumps({'pid': 99999999, 'process_created': 1.0, 'instance_id': 'starting-1'}),
                encoding='utf-8',
            )
            # Non-project default endpoint.json must never be touched
            default_ep = ipc_dir / 'endpoint.json'
            default_ep.write_text(json.dumps({'pid': 99999998}), encoding='utf-8')
            # Fresh corrupt file (mid-write) kept; old corrupt file (>60s) removed
            fresh_corrupt = ipc_dir / 'endpoint-project-corrupt-fresh.json'
            fresh_corrupt.write_text('{', encoding='utf-8')
            old_corrupt = ipc_dir / 'endpoint-project-corrupt-old.json'
            old_corrupt.write_text('{', encoding='utf-8')
            old_ts = time.time() - 300.0
            os.utime(old_corrupt, (old_ts, old_ts))

            with Lease(str(starting_ep) + '.startup'):
                removed = cleanup_stale_project_endpoints(ipc_dir)
                self.assertEqual(removed, 272)  # 270 dead + 1 recycled + 1 old corrupt
                self.assertTrue(live_ep.is_file())
                self.assertTrue(starting_ep.is_file())
                self.assertTrue(default_ep.is_file())
                self.assertTrue(fresh_corrupt.is_file())
                self.assertFalse(recycled_ep.is_file())
                self.assertFalse(old_corrupt.is_file())

            # Also verify connect() itself prunes >256 dead endpoint-project-*.json files BEFORE checking >256
            for i in range(265):
                (ipc_dir / f'endpoint-project-deadagain{i:04d}.json').write_text(
                    json.dumps({'pid': 99999000 + i, 'process_created': 1.0}),
                    encoding='utf-8',
                )
            _, proj = _create_mini_gds_and_project(root / 'Job')
            stop = threading.Event()
            stop.set()  # Stop immediately after candidate discovery so we don't launch any backend
            with patch.dict(os.environ, {'LOCALAPPDATA': str(fake_local)}, clear=False):
                with self.assertRaises(InterruptedError):
                    connect(proj, default_ep, stop, lambda _: None)
            remaining_dead = list(ipc_dir.glob('endpoint-project-deadagain*.json'))
            self.assertEqual(remaining_dead, [])

    def test_08_headless_default_logs_include_pid_and_explicit_log_never_touches_temp(self):
        from die_shift_studio.headless import HeadlessLog as DsaHeadlessLog, run_headless
        from RealDataAnalyse.headless import HeadlessRunLog as RdaHeadlessLog

        pid = os.getpid()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_tmp = root / 'tempdir'
            fake_tmp.mkdir()
            fb = root / 'fallback'

            with patch.dict(os.environ, {}, clear=False), \
                 patch('tempfile.gettempdir', return_value=str(fake_tmp)):
                os.environ.pop('DSA_LOG_PATH', None)
                os.environ.pop('REALDATA_LOG_PATH', None)

                # 1) Default DieShiftAnalyze fallback log includes PID suffix
                dsa_log = DsaHeadlessLog().open(fallback_dir=fb)
                try:
                    self.assertEqual(dsa_log.path.name, f'DieShiftAnalyze_headless_{pid}.log')
                    self.assertEqual(dsa_log.path.parent.resolve(), (fb / 'logs').resolve())
                finally:
                    dsa_log.close()

                # Temp fallback when fallback_dir is None also includes PID suffix
                dsa_tmp = DsaHeadlessLog().open(fallback_dir=None)
                try:
                    self.assertEqual(dsa_tmp.path.name, f'DieShiftAnalyze_headless_{pid}.log')
                    self.assertEqual(dsa_tmp.path.parent.resolve(), fake_tmp.resolve())
                finally:
                    dsa_tmp.close()

                # 2) Default RealDataAnalyse fallback log includes PID suffix
                rda_log = RdaHeadlessLog().open(fallback_dir=fb)
                try:
                    self.assertEqual(rda_log.path.name, f'RealDataAnalyse_headless_{pid}.log')
                    self.assertEqual(rda_log.path.parent.resolve(), (fb / 'logs').resolve())
                finally:
                    rda_log.close()

                rda_tmp = RdaHeadlessLog().open(fallback_dir=None)
                try:
                    self.assertEqual(rda_tmp.path.name, f'RealDataAnalyse_headless_{pid}.log')
                    self.assertEqual(rda_tmp.path.parent.resolve(), fake_tmp.resolve())
                finally:
                    rda_tmp.close()

                # 3) Explicit --log writes ONLY to requested path and NEVER writes fixed temp log
                fake_tmp2 = root / 'tempdir2'
                fake_tmp2.mkdir()
                _, proj = _create_mini_gds_and_project(root / 'Job')
                explicit_log = root / 'custom_logs' / 'my_run.log'
                with patch('tempfile.gettempdir', return_value=str(fake_tmp2)):
                    code = run_headless([
                        '--project', str(proj),
                        '--action', 'inspect',
                        '--log', str(explicit_log),
                    ])
                self.assertEqual(code, 0)
                self.assertTrue(explicit_log.is_file())
                self.assertEqual(list(fake_tmp2.iterdir()), [])

    def test_09_audit_regressions_p0_p1_p2(self):
        """Regression tests for all 13 V183 independent audit findings (P0 #1, P1 #2-#8, P2 #9-#13)."""
        import gdstk
        import numpy as np
        import pickle
        from die_shift_studio.gui import MainWindow
        from die_shift_studio.headless import run_headless
        from die_shift_studio.qt_compat import QtCore, QtWidgets as W
        from die_shift_studio.resources import configure_limits, get_configured_limits
        from die_shift_studio.startup_config import load_startup_config
        from RealDataAnalyse.gui import Window
        from RealDataAnalyse.headless import example_headless_config
        from RealDataAnalyse.instances import _descriptor_pid_alive, cleanup_stale_project_endpoints
        from RealDataAnalyse.layer_runner import LayerRunner
        from RealDataAnalyse.rigid_backend import RigidRunner
        from RealDataAnalyse.sealed_oas import compose_cblock
        from RealDataAnalyse.storage import GlobalRunQueue, Lease, is_lock_held
        from RealDataAnalyse.transport import BACKEND_DIE_SHIFT, BACKEND_LAYER, Transport

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, proj = _create_mini_gds_and_project(root / 'Job')

            # P0 #1 + P1 #8: startup_config no_global_queue=true without NameError, plus omitted-project & die_shift quotas
            rda_job = root / 'RdaJob'
            (rda_job / 'RealDataAnalyse').mkdir(parents=True)
            (rda_job / 'RealDataAnalyse' / 'RealDataAnalyse.project.json').write_text('{}', encoding='utf-8')
            rda_cfg = root / 'RealDataAnalyse.startup.json'
            rda_cfg.write_text(json.dumps({
                'auto_open': True,
                'project': str(rda_job),
                'no_global_queue': True,
                'workers': 2,
                'memory_mb': 1024,
            }), encoding='utf-8')
            cfg_ok = load_startup_config('real_data', config_path=rda_cfg)
            self.assertTrue(cfg_ok.enabled)
            self.assertTrue(cfg_ok.no_global_queue)
            self.assertEqual(cfg_ok.workers, 2)
            self.assertEqual(cfg_ok.memory_mb, 1024)
            self.assertEqual(cfg_ok.warning, '')

            # Omitted project quota-only startup JSON preserves workers/memory_mb/no_global_queue for both apps
            rda_cfg.write_text(json.dumps({
                'workers': 3,
                'memory_mb': 2048,
                'no_global_queue': True,
            }), encoding='utf-8')
            cfg_no_proj = load_startup_config('real_data', config_path=rda_cfg)
            self.assertFalse(cfg_no_proj.enabled)
            self.assertFalse(cfg_no_proj.explicit_disable)
            self.assertEqual(cfg_no_proj.workers, 3)
            self.assertEqual(cfg_no_proj.memory_mb, 2048)
            self.assertTrue(cfg_no_proj.no_global_queue)

            dsa_cfg = root / 'Die_Shift_Analyze.startup.json'
            dsa_cfg.write_text(json.dumps({
                'auto_open': False,
                'workers': 2,
                'memory_mb': 1536,
            }), encoding='utf-8')
            ds_off = load_startup_config('die_shift', config_path=dsa_cfg)
            self.assertFalse(ds_off.enabled)
            self.assertTrue(ds_off.explicit_disable)
            self.assertEqual(ds_off.workers, 2)
            self.assertEqual(ds_off.memory_mb, 1536)

            # P1 #2: DieShiftAnalyze settings_changed() keeps startup worker/memory cap
            app = W.QApplication.instance() or W.QApplication([])
            win = MainWindow()
            try:
                win.apply_startup_resource_limits(2, 1024)
                win.setting_fields['max_threads'].setValue(8)
                win.setting_fields['max_memory_mb'].setValue(4096)
                win.settings_changed()
                self.assertEqual(get_configured_limits(), (2, 1024))
                # Tighter user limit wins while startup cap stays upper bound
                win.setting_fields['max_threads'].setValue(1)
                win.setting_fields['max_memory_mb'].setValue(512)
                win.settings_changed()
                self.assertEqual(get_configured_limits(), (1, 512))
            finally:
                win.close()
                app.processEvents()
                configure_limits(0, 0)

            # P1 #3: _init_packed_lane unpickles numpy payload ONLY after pinning BLAS env vars
            from die_shift_studio.reconstruction_workers import _init_packed_lane
            observed_env = {}
            def fake_init(arr, stop):
                for var in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
                    observed_env[var] = os.environ.get(var)
                observed_env['sum'] = float(np.sum(arr))
            packed = pickle.dumps((np.array([1.0, 2.0, 3.0]),), protocol=pickle.HIGHEST_PROTOCOL)
            clean = {k: v for k, v in os.environ.items()
                     if k not in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS')}
            with patch.dict(os.environ, clean, clear=True):
                _init_packed_lane(fake_init, packed, threading.Event())
            self.assertEqual(observed_env['OMP_NUM_THREADS'], '1')
            self.assertEqual(observed_env['OPENBLAS_NUM_THREADS'], '1')
            self.assertEqual(observed_env['MKL_NUM_THREADS'], '1')
            self.assertEqual(observed_env['NUMEXPR_NUM_THREADS'], '1')
            self.assertEqual(observed_env['sum'], 6.0)

            # P1 #4: LayerRunner per-endpoint .batch-run lock still protects shared endpoint even with RDA_DISABLE_GLOBAL_QUEUE=1
            ep = root / 'layer_ep.json'
            with patch.dict(os.environ, {'RDA_DISABLE_GLOBAL_QUEUE': '1'}, clear=False):
                with GlobalRunQueue(str(ep) + '.batch-run', disabled=False):
                    self.assertTrue(is_lock_held(str(ep) + '.batch-run'))
                    # Second entrant stops immediately when stop event is set (proves lock is enforced!)
                    st = threading.Event()
                    st.set()
                    with self.assertRaises(InterruptedError):
                        with GlobalRunQueue(str(ep) + '.batch-run', stop=st, disabled=False):
                            pass
            # Source check: LayerRunner._run_panel wires .batch-run lock with disabled=False
            import inspect
            lr_src = inspect.getsource(LayerRunner._run_panel)
            self.assertIn("'.batch-run'", lr_src)
            self.assertIn('disabled=False', lr_src)

            # P1 #5: compose_cblock(no_global_queue=True) skips probing global-compute.lock even without env var
            seg_paths = []
            for idx in range(2):
                p = root / f'cb_{idx}.oas'
                lib = gdstk.Library(unit=1e-6, precision=1e-9)
                top = lib.new_cell('TopCell')
                c = lib.new_cell(f'PKG_{idx}')
                c.add(gdstk.rectangle((0, 0), (10, 10), layer=1))
                top.add(gdstk.Reference(c, (idx * 20, 0)))
                lib.write_oas(str(p), compression_level=1)
                seg_paths.append({'stage': str(p)})
            with patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != 'RDA_DISABLE_GLOBAL_QUEUE'}, clear=True), \
                 patch('RealDataAnalyse.storage.is_lock_held', side_effect=AssertionError('should not probe global compute lock')) as spy_lock:
                compose_cblock(seg_paths, root / 'cb_out.oas', threading.Event(), level=1, workers=1, no_global_queue=True)
                spy_lock.assert_not_called()

            # P1 #6: Under DIE_SHIFT_WORKBENCH=1, QSettings backend/.../dir & table_frame height are isolated
            settings = QtCore.QSettings('DieShiftAnalyze', 'RealDataAnalyse')
            fake_dir = root / 'fake_s1'
            fake_dir.mkdir()
            (fake_dir / 'DieShiftAnalyze_V183.exe').write_bytes(b'MZ')
            with patch.dict(os.environ, {'DIE_SHIFT_WORKBENCH': '1'}, clear=False):
                win_rda = Window()
                dir_key = f'backend/{win_rda.installation_key}/{BACKEND_DIE_SHIFT}/dir'
                orig_dir = settings.value(dir_key, None)
                try:
                    win_rda.timer.stop()
                    settings.setValue(dir_key, str(fake_dir))
                    settings.sync()
                    # Workbench session ignores global QSettings backend dir
                    chosen_dir, src = win_rda._current_backend_dir_with_source(BACKEND_DIE_SHIFT)
                    self.assertNotEqual(src, '手动目录')
                    # Table frames receive settings=None under Workbench isolation
                    self.assertIsNone(win_rda.file_frame.grip.settings)
                    self.assertIsNone(win_rda.profile_frame.grip.settings)
                finally:
                    if orig_dir is None:
                        settings.remove(dir_key)
                    else:
                        settings.setValue(dir_key, orig_dir)
                    settings.sync()
                    win_rda.close()
                    app.processEvents()

            # P1 #7 & P2 #13: bool process_created rejected (conservatively alive), UTF-8 BOM JSON parsed, is_lock_held fails closed on PermissionError
            self.assertTrue(_descriptor_pid_alive({'pid': os.getpid(), 'process_created': True}))
            bom_dir = root / 'bom_ipc'
            bom_dir.mkdir()
            bom_dead = bom_dir / 'endpoint-project-bomdead.json'
            bom_dead.write_bytes('\ufeff{"pid": 99999888, "process_created": 1.0}'.encode('utf-8'))
            self.assertEqual(cleanup_stale_project_endpoints(bom_dir), 1)
            self.assertFalse(bom_dead.exists())

            perm_lock = root / 'perm_probe'
            Path(str(perm_lock) + '.lock').write_text('', encoding='utf-8')
            with patch('RealDataAnalyse.storage.Lease', side_effect=PermissionError('busy')):
                self.assertTrue(is_lock_held(perm_lock))

            # P2 #9: RigidRunner & LayerRunner validate workers/memory_mb types and ranges
            out_oas = root / 'out.oas'
            db_path = root / 'task.sqlite'
            for bad_kw in ({'workers': True}, {'workers': -1}, {'workers': 65}, {'memory_mb': 64}, {'memory_mb': False}):
                with self.assertRaises(ValueError):
                    RigidRunner(db_path, proj, out_oas, **bad_kw)
                with self.assertRaises(ValueError):
                    LayerRunner(db_path, proj, out_oas, ep, **bad_kw)

            # P2 #10: example_headless_config()['no_global_queue'] is None (inherits env)
            self.assertIsNone(example_headless_config()['no_global_queue'])

            # P2 #12: die_shift_studio/headless.py honors implicit base_dir startup JSON log_file
            imp_dir = root / 'implicit_log_base'
            imp_dir.mkdir()
            imp_log = imp_dir / 'logs' / 'from_startup.log'
            (imp_dir / 'Die_Shift_Analyze.startup.json').write_text(json.dumps({
                'auto_open': True,
                'project': str(proj),
                'log_file': str(imp_log),
            }), encoding='utf-8')
            clean_env = {k: v for k, v in os.environ.items()
                         if k not in ('DSA_LOG_PATH', 'PLP_WF_STARTUP_CONFIG', 'DIE_SHIFT_WORKBENCH')}
            with patch.dict(os.environ, clean_env, clear=True):
                rc = run_headless(['--action', 'inspect'], base_dir=imp_dir)
            self.assertEqual(rc, 0)
            self.assertTrue(imp_log.is_file())


if __name__ == '__main__':
    unittest.main()
