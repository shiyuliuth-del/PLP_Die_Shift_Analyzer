"""V147 regression tests: fast Shapely W/S (no-KLayout frozen EXE), SafeTemporaryDirectory, process-tree cleanup & isolation."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import gdstk
import numpy as np
from shapely.geometry import Polygon as SPoly


class V147Stage5AndProcessIsolationTests(unittest.TestCase):
    def test_fast_shapely_min_ws_matches_klayout_with_keyhole_and_ceilings(self):
        from die_shift_studio import drc_ws

        # Build two traces (W=15 um, S=10 um) + a GDSII keyhole polygon (invalid self-touching bridge)
        # + a curved pad to verify exact W/S without KLayout (as in frozen RealDataAnalyse.exe).
        keyhole = np.array([
            [0.0, 0.0], [100.0, 0.0], [100.0, 100.0], [0.0, 100.0], [0.0, 0.0],
            [30.0, 30.0], [30.0, 70.0], [70.0, 70.0], [70.0, 30.0], [30.0, 30.0],
        ])
        trace_a = np.array([[130.0, 0.0], [145.0, 0.0], [145.0, 100.0], [130.0, 100.0]])
        trace_b = np.array([[155.0, 0.0], [175.0, 0.0], [175.0, 100.0], [155.0, 100.0]])
        planes = {3: [keyhole, trace_a, trace_b]}

        kw, ks = drc_ws.measure_polygons_min_ws(planes, 0.001)
        with patch.object(drc_ws, '_try_kdb', return_value=None):
            t0 = time.perf_counter()
            sw, ss = drc_ws.measure_polygons_min_ws(planes, 0.001)
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 2.0)
            self.assertAlmostEqual(sw, 15.0, places=2)
            self.assertAlmostEqual(ss, 10.0, places=2)
            if kw is not None:
                self.assertAlmostEqual(sw, kw, places=2)
                self.assertAlmostEqual(ss, ks, places=2)
            # Tight ceilings equal to actual W/S must return (None, None) fast.
            sw_eq, ss_eq = drc_ws.measure_polygons_min_ws(planes, 0.001, w_ceiling_um=sw, s_ceiling_um=ss)
            self.assertIsNone(sw_eq)
            self.assertIsNone(ss_eq)
            # Zero ceiling must skip immediately.
            sw_z, ss_z = drc_ws.measure_polygons_min_ws(planes, 0.001, w_ceiling_um=0.0, s_ceiling_um=0.0)
            self.assertIsNone(sw_z)
            self.assertIsNone(ss_z)

    def test_measure_layout_packages_ws_skips_non_rdl_refs_and_reports_progress(self):
        from die_shift_studio import drc_ws

        lib = gdstk.Library(unit=1e-6, precision=1e-9)
        top = lib.new_cell('TopCell')
        common = lib.new_cell('G_COMMON')
        # Non-RDL via array on layer 99/0 (must not slow down RDL extraction)
        for v in range(40):
            common.add(gdstk.rectangle((v * 5.0, 0.0), (v * 5.0 + 2.0, 2.0), layer=99, datatype=0))
        for i in range(10):
            pkg = lib.new_cell(f'Package_{i + 1:03d}')
            pkg.add(gdstk.Reference(common, (0.0, 0.0)))
            w = 12.0 if i == 7 else 20.0
            s = 8.0 if i == 5 else 15.0
            pkg.add(gdstk.rectangle((0.0, 0.0), (w, 80.0), layer=3, datatype=0))
            pkg.add(gdstk.rectangle((w + s, 0.0), (w + s + 20.0, 80.0), layer=3, datatype=0))
            top.add(gdstk.Reference(pkg, (i * 200.0, 0.0)))

        progress_msgs = []
        with patch.object(drc_ws, '_try_kdb', return_value=None):
            mw, ms = drc_ws.measure_layout_packages_ws(
                lib, [(3, 0)], on_progress=progress_msgs.append,
            )
        self.assertAlmostEqual(mw, 12.0, places=2)
        self.assertAlmostEqual(ms, 8.0, places=2)
        self.assertTrue(any('线宽线距检测' in m for m in progress_msgs))

    def test_safe_temporary_directory_retries_transient_locks_and_never_crashes_exit(self):
        from die_shift_studio import worker_health

        with tempfile.TemporaryDirectory() as parent:
            calls = {'n': 0}
            real_rmtree = worker_health.shutil.rmtree

            def flaky_rmtree(p, *args, **kwargs):
                calls['n'] += 1
                if calls['n'] <= 2:
                    raise PermissionError(13, 'WinError 32 transient Defender lock')
                return real_rmtree(p, *args, **kwargs)

            with patch.object(worker_health.shutil, 'rmtree', side_effect=flaky_rmtree):
                with worker_health.SafeTemporaryDirectory(prefix='v147-', dir=parent) as d:
                    created = Path(d)
                    (created / 'probe.tmp').write_bytes(b'data')
                self.assertEqual(calls['n'], 3)
                self.assertFalse(created.exists())

            # Permanent lock must log warning and NOT crash the caller's completed work.
            with patch.object(worker_health.shutil, 'rmtree', side_effect=PermissionError(13, 'locked')):
                with worker_health.SafeTemporaryDirectory(prefix='v147-perm-', dir=parent) as d:
                    leftover = Path(d)
                    (leftover / 'stay.tmp').write_bytes(b'data')
            worker_health.safe_rmtree(leftover, ignore_errors=False)
            self.assertFalse(leftover.exists())

    def test_store_close_never_fails_on_transient_temp_dir_lock(self):
        from die_shift_studio.oas_stream import Store
        from die_shift_studio import worker_health

        outer = SPoly([(0, 0), (50, 0), (50, 50), (0, 50)])
        nom = {'1/0': [outer.wkb]}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = Store(root, 0.001, 16 * 1024**2, error_layer=(100, 0),
                          create_cells=True, compress_output=True, load_nominal=lambda: nom, write_crc=False)
            store.commit(store.prepare('Package_001', nom, (0.0, 0.0), (0.0, 0.0)))
            out = root / 'seg.oas'
            store.write(out)
            with patch.object(worker_health.shutil, 'rmtree', side_effect=PermissionError(13, 'AV scan')):
                store.close()  # Must not raise!
            self.assertTrue(out.is_file())
            worker_health.safe_rmtree(store.temp.name, ignore_errors=True)

    def test_clean_child_env_strips_pyinstaller_meipass_leakage(self):
        from RealDataAnalyse.transport import BACKEND_DIE_SHIFT, _clean_child_env

        fake_mei = '/tmp/_MEI999999'
        fake_env = {
            'PATH': f'{fake_mei}{os.pathsep}/usr/bin{os.pathsep}/bin',
            '_MEIPASS2': fake_mei,
            '_PYI_PARENT_PROCESS_LEVEL': '1',
            '_PYI_ARCHIVE_FILE': '/opt/RealDataAnalyse.exe',
            'QT_PLUGIN_PATH': f'{fake_mei}/PyQt6/Qt6/plugins',
            'PYTHONHOME': fake_mei,
            'PYTHONPATH': '/some/path',
            'KEEP_ME': 'ok',
        }
        with patch.object(sys, 'frozen', True, create=True), \
             patch.object(sys, '_MEIPASS', fake_mei, create=True), \
             patch.dict(os.environ, fake_env, clear=True):
            cleaned = _clean_child_env(BACKEND_DIE_SHIFT)
        self.assertEqual(cleaned['PYINSTALLER_RESET_ENVIRONMENT'], '1')
        self.assertEqual(cleaned['KEEP_ME'], 'ok')
        self.assertNotIn(fake_mei, cleaned['PATH'].split(os.pathsep))
        for bad_key in ('_MEIPASS2', '_PYI_PARENT_PROCESS_LEVEL', '_PYI_ARCHIVE_FILE',
                        'QT_PLUGIN_PATH', 'PYTHONHOME', 'PYTHONPATH'):
            self.assertNotIn(bad_key, cleaned)

    def test_terminate_process_tree_kills_parent_and_grandchild(self):
        import psutil
        from die_shift_studio.worker_health import terminate_process_tree

        # Spawn a parent Python process that itself spawns a sleeping grandchild and prints its PID.
        code = (
            "import subprocess, sys, time; "
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            "print(c.pid, flush=True); "
            "time.sleep(60)"
        )
        parent = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True)
        try:
            child_pid = int(parent.stdout.readline().strip())
            self.assertTrue(psutil.pid_exists(child_pid))
            terminate_process_tree(parent.pid, grace_seconds=0.3, wait_seconds=2.5)
            parent.wait(timeout=3)
            # Both parent and grandchild must be gone (zero orphans holding _MEI!).
            self.assertFalse(psutil.pid_exists(child_pid))
        finally:
            try:
                terminate_process_tree(parent.pid, grace_seconds=0.1, wait_seconds=1.0)
                parent.wait(timeout=2)
            except Exception:
                pass
            if parent.stdout:
                parent.stdout.close()

    def test_cblock_join_uses_unique_writing_path_and_result_geometry_reports_progress(self):
        from RealDataAnalyse.result_geometry import rewrite, settings
        from RealDataAnalyse.sealed_oas import _CBlockStreamAssembler

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            a1 = _CBlockStreamAssembler(root / 'Joined.oas', 6, None)
            a2 = _CBlockStreamAssembler(root / 'Joined.oas', 6, None)
            self.assertNotEqual(a1.temp, a2.temp)

            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            ang = np.linspace(0, 2 * np.pi, 32, endpoint=False)
            circle = np.column_stack([12.0 * np.cos(ang), 12.0 * np.sin(ang)])
            for i in range(4):
                pkg = lib.new_cell(f'Package_{i + 1:03d}')
                pkg.add(gdstk.Polygon(circle, layer=3, datatype=0))
                pkg.add(gdstk.rectangle((25.0, 0.0), (40.0, 15.0), layer=3, datatype=0))
                pkg.add(gdstk.rectangle((0.0, 0.0), (4.0, 4.0), layer=10, datatype=0))
                top.add(gdstk.Reference(pkg, (i * 100.0, 0.0)))
            src = root / 'seg.oas'
            out = root / 'seg_res.oas'
            lib.write_oas(src, compression_level=1, validation=None)
            opts = settings(optimize_drawing=True, tolerance_um=0.05, compact=True, level=6, share_fixed_rdl=False)
            rec = {'cells': 4, 'error_layer': {'layer': 100, 'datatype': 0, 'name': 'ERROR'}}
            msgs = []
            rewrite(src, out, opts, False, [], None, True, rec, threading.Event(),
                    via_layers=[(10, 0)], ws_rdl_layers=[(3, 0)], on_progress=msgs.append)
            self.assertTrue(out.is_file())
            self.assertTrue(any('线宽线距检测' in m for m in msgs))
            self.assertTrue(any('过孔同形归类' in m for m in msgs))
            self.assertTrue(any('写出整理后 OAS' in m for m in msgs))

    def test_audit_fixes_asymmetric_ws_ceiling_self_kill_guard_and_finalize_lock_safety(self):
        from die_shift_studio import drc_ws, worker_health
        from RealDataAnalyse.runner import Runner
        from RealDataAnalyse.storage import GlobalRunQueue

        # 1. Asymmetric ceiling: w_ceiling=50 (> start_um=20), s_ceiling=None on W=30, S=10
        # must NOT break early at d_search=20 and miss W=30!
        trace_a = np.array([[0.0, 0.0], [30.0, 0.0], [30.0, 100.0], [0.0, 100.0]])
        trace_b = np.array([[40.0, 0.0], [70.0, 0.0], [70.0, 100.0], [40.0, 100.0]])
        with patch.object(drc_ws, '_try_kdb', return_value=None):
            sw, ss = drc_ws.measure_polygons_min_ws({3: [trace_a, trace_b]}, 0.001, w_ceiling_um=50.0, s_ceiling_um=None)
        self.assertAlmostEqual(sw, 30.0, places=2)
        self.assertAlmostEqual(ss, 10.0, places=2)

        # 2. terminate_process_tree must NEVER self-kill current process!
        worker_health.terminate_process_tree(os.getpid(), grace_seconds=0.1, wait_seconds=0.1)

        # 3. _clear_readonly_and_retry must re-raise on locked file so safe_rmtree actually retries!
        with tempfile.TemporaryDirectory() as parent:
            sub = Path(parent) / 'locked_dir'
            sub.mkdir()
            f = sub / 'a.tmp'
            f.write_bytes(b'x')
            attempts = {'n': 0}
            real_unlink = os.unlink

            def flaky_unlink(p, *args, **kwargs):
                if Path(p).name == 'a.tmp':
                    attempts['n'] += 1
                    if attempts['n'] <= 2:
                        raise PermissionError(13, 'simulated WinError 32')
                return real_unlink(p, *args, **kwargs)

            with patch('os.unlink', side_effect=flaky_unlink):
                ok = worker_health.safe_rmtree(sub, attempts=5, delay=0.01, ignore_errors=False)
            self.assertTrue(ok)
            self.assertFalse(sub.exists())
            self.assertGreaterEqual(attempts['n'], 3)

        # 4. _polish_worker_count & _advance_join must NOT break when THIS process holds finalize lock!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            lock_path = root / 'fin-lock'
            with GlobalRunQueue(path=lock_path, role='finalize'):
                self.assertTrue(worker_health.is_lock_held(lock_path))
                runner = Runner(root / 'run.sqlite', root / 'ipc.json', root / 'case.json', root / 'final.oas')
                runner._holding_finalize = True
                with patch('RealDataAnalyse.runner.default_queue_lock_path', return_value=lock_path):
                    lanes = runner._polish_worker_count(job_count=4, largest_bytes=2 * 1024**2)
                    self.assertIsInstance(lanes, int)
                    self.assertGreaterEqual(lanes, 1)
                    self.assertIsNone(runner._advance_join([], final=True))


if __name__ == '__main__':
    unittest.main()
