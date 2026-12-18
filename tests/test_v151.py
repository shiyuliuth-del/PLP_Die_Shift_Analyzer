"""V151 tests: synchronous linked DieWarpStudio auto-close (zero residual processes) & Stage 5 speedups."""
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import gdstk
import numpy as np
import psutil
import shapely

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from RealDataAnalyse import boundary_optimizer as bo
from RealDataAnalyse import result_geometry as rg
from RealDataAnalyse.storage import Lease
from RealDataAnalyse.transport import (
    BACKEND_DIE_SHIFT,
    BACKEND_DIE_WARP,
    Transport,
    adopt_linked_backend,
    has_linked_backends,
    register_linked_backend,
    shutdown_linked_backends,
    unregister_linked_backend,
)
from die_shift_studio import drc_ws


def _spawn_tree_script(mode, endpoint_path, ready_file):
    """Return python -c code simulating a DieWarpStudio bootloader/inner-app + grandchild worker."""
    return f"""
import json, os, sys, time, subprocess
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from die_shift_studio.local_ipc import Server

mode = {mode!r}
endpoint = Path({str(endpoint_path)!r})
ready_file = Path({str(ready_file)!r})

# Spawn a grandchild worker process (simulates DieWarpStudio worker pool child)
grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])

if mode == 'no_ipc':
    ready_file.write_text(json.dumps({{'pid': os.getpid(), 'grand_pid': grand.pid}}), encoding='utf8')
    time.sleep(60)
    sys.exit(0)

stop_flag = [False]
srv_box = [None]
def dispatch(request, event, reply):
    cmd = request.get('command')
    inst_id = srv_box[0].instance_id if srv_box[0] is not None else 'warp-inst-1'
    if cmd == 'info':
        reply.update(status='completed', result={{'backend': 'DieWarpStudio', 'instance_id': inst_id, 'ready': True, 'project': '', 'batch': None, 'running': []}})
    elif cmd == 'app.shutdown':
        stop_flag[0] = True
        reply.update(status='completed', result={{'closing': True}})
    else:
        reply.update(status='completed', result={{}})
    event.set()

srv = Server(endpoint, dispatch)
srv_box[0] = srv
ready_file.write_text(json.dumps({{'pid': os.getpid(), 'grand_pid': grand.pid, 'instance_id': srv.instance_id}}), encoding='utf8')
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    if stop_flag[0]:
        if mode == 'graceful':
            grand.terminate()
            grand.wait(timeout=3)
            srv.close()
            sys.exit(0)
        elif mode == 'orphan_grandchild':
            # Parent exits on app.shutdown WITHOUT killing its grandchild worker!
            srv.close()
            os._exit(0)
        elif mode == 'stubborn':
            # Ignores app.shutdown and keeps running!
            stop_flag[0] = False
    time.sleep(0.05)
grand.terminate()
srv.close()
"""


def _wait_ready_json(path, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding='utf8'))
            except (OSError, ValueError):
                pass
        time.sleep(0.05)
    raise TimeoutError(f'ready file not created: {path}')


def _alive(pid):
    try:
        p = psutil.Process(int(pid))
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


class V151DieWarpShutdownTests(unittest.TestCase):
    def tearDown(self):
        # Ensure clean global registry between tests.
        shutdown_linked_backends(graceful_timeout=0.5, force_timeout=1.0)

    def _launch_fake_warp(self, root, mode):
        ep = root / 'endpoint-project-test.json'
        ready = root / f'ready-{mode}.json'
        proc = subprocess.Popen(
            [sys.executable, '-c', _spawn_tree_script(mode, ep, ready)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        info = _wait_ready_json(ready)
        t = Transport(ep, backend=BACKEND_DIE_WARP)
        t.process = proc
        inst_id = info.get('instance_id')
        if mode != 'no_ipc':
            t.descriptor = json.loads(ep.read_text(encoding='utf8'))
            t.expected_instance = inst_id
        register_linked_backend(t, launched=True, info={'instance_id': inst_id} if inst_id else None)
        return t, proc, info['pid'], info['grand_pid'], ep

    def test_graceful_app_shutdown_closes_diewarp_and_grandchild(self):
        with tempfile.TemporaryDirectory() as tmp:
            t, proc, pid, gpid, ep = self._launch_fake_warp(Path(tmp), 'graceful')
            self.assertTrue(_alive(pid) and _alive(gpid))
            self.assertTrue(has_linked_backends())
            summary = shutdown_linked_backends(graceful_timeout=5.0, force_timeout=2.0)
            self.assertEqual(summary['total'], 1)
            self.assertEqual(summary['graceful'], 1)
            self.assertEqual(summary['forced'], 0)
            self.assertEqual(summary['remaining'], 0)
            self.assertFalse(_alive(pid))
            self.assertFalse(_alive(gpid))
            self.assertIsNotNone(proc.poll())
            self.assertFalse(ep.exists())

    def test_orphaned_grandchild_killed_even_when_parent_exits_early(self):
        with tempfile.TemporaryDirectory() as tmp:
            t, proc, pid, gpid, ep = self._launch_fake_warp(Path(tmp), 'orphan_grandchild')
            self.assertTrue(_alive(pid) and _alive(gpid))
            summary = shutdown_linked_backends(graceful_timeout=0.6, force_timeout=2.0)
            self.assertEqual(summary['remaining'], 0)
            self.assertEqual(summary['forced'], 1)
            self.assertFalse(_alive(pid))
            self.assertFalse(_alive(gpid))

    def test_stubborn_and_mid_launch_diewarp_force_cleaned_zero_residuals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t1, p1, pid1, gpid1, _ = self._launch_fake_warp(root, 'stubborn')
            # Second instance still starting up (no IPC endpoint written yet)
            ep2 = root / 'endpoint-project-midlaunch.json'
            ready2 = root / 'ready-no_ipc.json'
            p2 = subprocess.Popen(
                [sys.executable, '-c', _spawn_tree_script('no_ipc', ep2, ready2)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            info2 = _wait_ready_json(ready2)
            t2 = Transport(ep2, backend=BACKEND_DIE_WARP)
            t2.process = p2
            register_linked_backend(t2, launched=True)

            summary = shutdown_linked_backends(graceful_timeout=0.5, force_timeout=2.0)
            self.assertEqual(summary['total'], 2)
            self.assertEqual(summary['forced'], 2)
            self.assertEqual(summary['remaining'], 0)
            for p in (pid1, gpid1, info2['pid'], info2['grand_pid']):
                self.assertFalse(_alive(p), f'Residual process survived: {p}')

    def test_safety_guards_skip_active_foreign_batch_and_manual_diewarp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Transport without live process/descriptor/instance_id is ignored safely
            t_empty = Transport(root / 'endpoint-dsa.json', backend=BACKEND_DIE_SHIFT)
            self.assertIsNone(register_linked_backend(t_empty, launched=True))
            self.assertFalse(has_linked_backends())

            # 2. Manually opened DieWarpStudio (default endpoint.json, no --measured-output) is NOT adopted
            manual_ep = root / 'endpoint.json'
            ready = root / 'ready-manual.json'
            proc = subprocess.Popen(
                [sys.executable, '-c', _spawn_tree_script('graceful', manual_ep, ready)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            info = _wait_ready_json(ready)
            try:
                t_manual = Transport(manual_ep, backend=BACKEND_DIE_WARP)
                t_manual.descriptor = json.loads(manual_ep.read_text(encoding='utf8'))
                self.assertFalse(adopt_linked_backend(t_manual, {'instance_id': 'warp-inst-1'}))
                self.assertFalse(has_linked_backends())
            finally:
                from die_shift_studio.worker_health import terminate_process_tree
                terminate_process_tree(proc.pid)
                proc.wait(timeout=3)

            # 3. Active foreign .batch-run lease prevents shutdown of another client's active job
            t_busy, p_busy, pid_b, gpid_b, ep_b = self._launch_fake_warp(root, 'graceful')
            try:
                # Hold .batch-run lease from a helper subprocess so OS flock/msvcrt sees a foreign holder
                lease_script = f"""
import sys, time
sys.path.insert(0, {str(ROOT)!r})
from RealDataAnalyse.storage import Lease
from pathlib import Path
with Lease({str(ep_b) + '.batch-run'!r}):
    Path({str(root / 'lease.ok')!r}).write_text('1')
    time.sleep(30)
"""
                holder = subprocess.Popen([sys.executable, '-c', lease_script])
                try:
                    deadline = time.monotonic() + 5
                    while not (root / 'lease.ok').exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    summary = shutdown_linked_backends(graceful_timeout=1.0, force_timeout=1.0)
                    self.assertEqual(summary['skipped'], 1)
                    self.assertTrue(_alive(pid_b))
                finally:
                    holder.terminate()
                    holder.wait(timeout=3)
            finally:
                register_linked_backend(t_busy, launched=True, info={'instance_id': t_busy.expected_instance})
                shutdown_linked_backends(graceful_timeout=3.0, force_timeout=1.0)
                self.assertFalse(_alive(pid_b))
                self.assertFalse(_alive(gpid_b))

    def test_gui_close_event_synchronously_closes_linked_diewarp(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window

        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            t, proc, pid, gpid, ep = self._launch_fake_warp(Path(tmp), 'graceful')
            w = Window()
            self.assertTrue(has_linked_backends())
            w.close()
            app.processEvents()
            self.assertTrue(getattr(w, '_closed', False))
            self.assertFalse(has_linked_backends())
            self.assertFalse(_alive(pid))
            self.assertFalse(_alive(gpid))

    def test_stale_record_never_hijacks_foreign_instance_or_reused_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Stale record on endpoint E with dead pid must NOT bind to a new manual DieWarpStudio on E
            ep = root / 'endpoint.json'
            ready = root / 'ready-foreign.json'
            proc = subprocess.Popen(
                [sys.executable, '-c', _spawn_tree_script('graceful', ep, ready)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            info = _wait_ready_json(ready)
            try:
                stale_proc = subprocess.Popen([sys.executable, '-c', 'pass'])
                stale_proc.wait(timeout=3)
                t_stale = Transport(ep, backend=BACKEND_DIE_WARP)
                t_stale.process = stale_proc
                t_stale.descriptor = {'pid': 99999998, 'process_created': 1.0, 'instance_id': 'old-dead-inst'}
                register_linked_backend(t_stale, launched=True, info={'instance_id': 'old-dead-inst'})

                # Probing endpoint E now reads the NEW foreign descriptor; update_linked_backend must NOT hijack it!
                t_probe = Transport(ep, backend=BACKEND_DIE_WARP)
                res = t_probe.request('info', retries=0)['result']
                self.assertEqual(res['instance_id'], info['instance_id'])

                # Shutting down linked backends must leave the foreign instance alive and untouched!
                summary = shutdown_linked_backends(graceful_timeout=1.0, force_timeout=1.0)
                self.assertEqual(summary['remaining'], 0)
                self.assertTrue(_alive(info['pid']), 'Foreign DieWarpStudio was wrongly killed!')
                self.assertTrue(ep.exists(), 'Foreign endpoint.json was wrongly deleted!')
            finally:
                from die_shift_studio.worker_health import terminate_process_tree
                terminate_process_tree(proc.pid)
                proc.wait(timeout=3)

            # 2. Mid-launch unbound record (descriptor_pid=None, instance_id=None) must NOT send app.shutdown to foreign ep
            ep2 = root / 'endpoint-project-race.json'
            ready2 = root / 'ready-foreign2.json'
            foreign = subprocess.Popen(
                [sys.executable, '-c', _spawn_tree_script('graceful', ep2, ready2)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            finfo = _wait_ready_json(ready2)
            mid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
            try:
                t_mid = Transport(ep2, backend=BACKEND_DIE_WARP)
                t_mid.process = mid
                register_linked_backend(t_mid, launched=True)
                shutdown_linked_backends(graceful_timeout=0.3, force_timeout=2.0)
                self.assertFalse(_alive(mid.pid))
                self.assertTrue(_alive(finfo['pid']), 'Unrelated foreign DieWarpStudio received app.shutdown!')
            finally:
                from die_shift_studio.worker_health import terminate_process_tree
                terminate_process_tree(foreign.pid)
                foreign.wait(timeout=3)


class V151Stage5SpeedupTests(unittest.TestCase):
    def test_circle_minimal_fast_exit_and_oversampled_arc_compression(self):
        cfg = bo.OptimizeConfig(tolerance_um=0.05)
        # 32-gon circle of radius 15 um (15000 DBU): sagitta = 15000*(1-cos(pi/32)) = 72.3 DBU > 50 DBU -> minimal!
        ang32 = np.linspace(0, 2 * math.pi, 32, endpoint=False)
        c32 = np.rint(np.column_stack([15000 * np.cos(ang32), 15000 * np.sin(ang32)])).astype(np.int64)
        res32 = bo.optimize_ring(c32, 50.0, cfg)
        self.assertFalse(res32.changed)
        self.assertEqual(res32.n_after, 32)

        # Oversampled 180-gon circle of radius 15 um -> must still compress aggressively via 'arc'!
        ang180 = np.linspace(0, 2 * math.pi, 180, endpoint=False)
        c180 = np.rint(np.column_stack([15000 * np.cos(ang180), 15000 * np.sin(ang180)])).astype(np.int64)
        res180 = bo.optimize_ring(c180, 50.0, cfg)
        self.assertTrue(res180.changed)
        self.assertLess(res180.n_after, 64)
        self.assertLessEqual(res180.max_offset_dbu, 50.0 + 1e-6)

        # Non-uniformly sampled 36-gon on R=15000, tol=50 with 8 clustered redundant vertices in 20 deg:
        # must NOT be suppressed by uniform global lower bound (39 >= 36)!
        coarse = np.linspace(math.radians(20.0), 2 * math.pi, 28, endpoint=False)
        dense = np.linspace(0.0, math.radians(20.0), 8, endpoint=False)
        ang_nu = np.concatenate([dense, coarse])
        c_nu = np.rint(np.column_stack([15000 * np.cos(ang_nu), 15000 * np.sin(ang_nu)])).astype(np.int64)
        res_nu = bo.optimize_ring(c_nu, 50.0, cfg)
        self.assertTrue(res_nu.changed)
        self.assertLess(res_nu.n_after, len(c_nu))
        self.assertLessEqual(res_nu.max_offset_dbu, 50.0 + 1e-6)

    def test_duplicate_vertex_mask_32bit_and_64bit_ranges(self):
        pts32 = np.array([[0, 0], [100, 0], [100, 100], [100, 0], [0, 100]], dtype=np.int64)
        m32 = bo._duplicate_vertex_mask(pts32)
        self.assertEqual(m32.tolist(), [False, True, False, True, False])

        big = 10**11
        pts64 = np.array([[big, 0], [big + 10, 0], [big + 10, 10], [big + 10, 0], [big, 10]], dtype=np.int64)
        m64 = bo._duplicate_vertex_mask(pts64)
        self.assertEqual(m64.tolist(), [False, True, False, True, False])

    def test_changed_edges_bbox_allows_far_seam_touch_and_blocks_near_collision(self):
        # Polygon B: rectangle with a fine curved right edge (x in [100, 110]), touching neighbor N1 on left (x=0).
        ang = np.linspace(-math.pi / 2, math.pi / 2, 40)
        arc = np.column_stack([100.0 + 10.0 * np.cos(ang), 50.0 + 10.0 * np.sin(ang)])
        b_pts = np.vstack([[[0.0, 40.0], [100.0, 40.0]], arc, [[100.0, 60.0], [0.0, 60.0]]])

        # Case 1: neighbor touches UNCHANGED left seam (x in [-10, 0]) -> optimization MUST succeed!
        lib1 = gdstk.Library(unit=1e-6, precision=1e-9)
        cell1 = lib1.new_cell('P1')
        cell1.add(gdstk.Polygon(b_pts, layer=1, datatype=0))
        cell1.add(gdstk.rectangle((-10.0, 40.0), (0.0, 60.0), layer=1, datatype=0))
        opts = rg.settings(angle=0, edge=False, area=0, compact=True, level=6, optimize_drawing=True)
        rg._cached_optimize_rel_ring.cache_clear()
        changes1 = rg.simplify(
            cell1, 0.001, opts, set(), threading.Event(),
            rel_cache=lambda raw: rg._cached_optimize_rel_ring(0.001, 50.0, 20.0, True, True, raw),
        )
        self.assertEqual(len(changes1), 1)
        self.assertLess(len(changes1[0][1]), len(b_pts))

        # Case 2: neighbor sits right against the CHANGED right arc (within 0.01 um) -> MUST be blocked!
        lib2 = gdstk.Library(unit=1e-6, precision=1e-9)
        cell2 = lib2.new_cell('P2')
        cell2.add(gdstk.Polygon(b_pts, layer=1, datatype=0))
        cell2.add(gdstk.rectangle((109.99, 45.0), (115.0, 55.0), layer=1, datatype=0))
        changes2 = rg.simplify(
            cell2, 0.001, opts, set(), threading.Event(),
            rel_cache=lambda raw: rg._cached_optimize_rel_ring(0.001, 50.0, 20.0, True, True, raw),
        )
        self.assertEqual(len(changes2), 0)

    def test_fast_hausdorff_le_matches_geos_on_keyhole(self):
        # Valid keyhole polygon (outer square with interior square hole via bridge)
        outer = [(0, 0), (100, 0), (100, 100), (0, 100), (0, 50), (30, 50), (30, 70), (70, 70), (70, 30), (30, 30), (30, 50), (0, 50)]
        fb = shapely.Polygon(outer).buffer(0)
        outer_near = [(0, 0), (100.02, 0), (100.02, 100), (0, 100), (0, 50), (30, 50), (30, 70), (70, 70), (70, 30), (30, 30), (30, 50), (0, 50)]
        fa_near = shapely.Polygon(outer_near).buffer(0)
        outer_far = [(0, 0), (105, 0), (105, 100), (0, 100), (0, 50), (30, 50), (30, 70), (70, 70), (70, 30), (30, 30), (30, 50), (0, 50)]
        fa_far = shapely.Polygon(outer_far).buffer(0)
        self.assertTrue(rg._fast_hausdorff_le(fb, fa_near, 0.05))
        self.assertFalse(rg._fast_hausdorff_le(fb, fa_far, 0.05))

    def test_batched_factor_vias_exact_equivalence(self):
        lib = gdstk.Library(unit=1e-6, precision=1e-9)
        top = lib.new_cell('TopCell')
        ang = np.linspace(0, 2 * math.pi, 16, endpoint=False)
        octa = np.column_stack([5.0 * np.cos(ang), 5.0 * np.sin(ang)])
        rect = np.array([[0.0, 0.0], [4.0, 0.0], [4.0, 4.0], [0.0, 4.0]])
        for i in range(6):
            c = lib.new_cell(f'Package_{i+1}')
            c.add(gdstk.Polygon(octa + (i * 10.0, 0.0), layer=10, datatype=0))
            c.add(gdstk.Polygon(octa[::-1] + (i * 10.0, 20.0), layer=10, datatype=0))  # reversed winding -> same shape!
            c.add(gdstk.Polygon(rect + (i * 10.0, 40.0), layer=11, datatype=0))
            top.add(gdstk.Reference(c, origin=(i * 100.0, 0.0)))
        n_cells = rg.factor_vias(lib, [(10, 0), (11, 0)], 0.001, threading.Event())
        self.assertEqual(n_cells, 2)
        via_names = sorted(c.name for c in lib.cells if c.name.startswith('G_VIA_'))
        self.assertEqual(len(via_names), 2)
        for i in range(6):
            pkg = lib[f'Package_{i+1}']
            self.assertEqual(len(pkg.polygons), 0)
            self.assertEqual(len(pkg.references), 3)

    def test_drc_ws_box_query_fast_and_accurate_on_sh22(self):
        sh22 = ROOT / 'Jobs/SH22/sh22.gds'
        if not sh22.is_file():
            self.skipTest('sh22.gds not found')
        lib = gdstk.read_gds(str(sh22))
        by_layer = {}
        for p in lib.top_level()[0].get_polygons():
            if (p.layer, p.datatype) in ((1, 0), (2, 0)):
                by_layer.setdefault((p.layer, p.datatype), []).append(p.points)
        orig_try = drc_ws._try_kdb
        drc_ws._try_kdb = lambda: None
        try:
            t0 = time.perf_counter()
            w, s = drc_ws.measure_polygons_min_ws(by_layer, dbu=0.001)
            dt = time.perf_counter() - t0
        finally:
            drc_ws._try_kdb = orig_try
        self.assertAlmostEqual(w, 20.0, delta=0.02)
        self.assertAlmostEqual(s, 9.987, delta=0.02)
        self.assertLess(dt, 1.0)

    def test_drc_ws_verified_caps_never_inflated_when_clamped(self):
        # Two parallel 30um-wide bars separated by 10um (diag ~ 71um, true W=30um, S=10um).
        # Calling with w_ceiling_um=25.0, s_ceiling_um=None MUST NOT report w_verified > 25.0 (or inf)!
        g = shapely.union_all([
            shapely.box(0.0, 0.0, 30.0, 35.0),
            shapely.box(40.0, 0.0, 70.0, 35.0),
        ])
        w, s, wc, sc = drc_ws._shapely_geom_min_ws(
            g, 0.001, w_ceiling_um=25.0, s_ceiling_um=None, start_um=20.0, return_caps=True,
        )
        self.assertIsNone(w)
        self.assertAlmostEqual(s, 10.0, delta=0.01)
        self.assertLessEqual(wc, 25.0 + 1e-6)
        self.assertTrue(math.isfinite(wc))


if __name__ == '__main__':
    unittest.main()
