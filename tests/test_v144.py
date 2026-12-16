"""V144 regression tests: Stage 4/5 fast sealing, B-union-A safety, parallel intra-segment polish, heartbeat PoolWatch, non-blocking W/S."""
import json
import multiprocessing
import tempfile
import threading
import time
import unittest
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import gdstk
import numpy as np
from shapely.geometry import Polygon as SPoly


class V144PerformanceAndSafetyTests(unittest.TestCase):
    def test_store_private_layers_cache_parallel_zlib_and_no_crc_exact_geometry(self):
        from die_shift_studio.oas_stream import Store

        outer = SPoly([(0, 0), (100, 0), (100, 100), (0, 100)], [[(30, 30), (70, 30), (70, 70), (30, 70)]])
        pad = SPoly([(120, 0), (140, 0), (140, 20), (120, 20)])
        nom = {'1/0': [outer.wkb], '2/0': [pad.wkb]}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = Store(
                root, 0.001, 64 * 1024**2,
                error_layer=(100, 0), error2_layer=(101, 0), failure_layer=(102, 0),
                create_cells=True, compress_output=True,
                static_layers={'2/0'}, private_layers={'1/0'},
                load_nominal=lambda: nom, write_crc=False,
            )
            for i in range(20):
                pkt = store.prepare(f'Package_{i + 1:03d}', nom, (i * 200.0, 0.0), (0.0, 0.0))
                store.commit(pkt)
            out = root / 'fast_priv.oas'
            receipt = store.write(out)
            store.close()
            self.assertEqual(receipt['cells'], 20)
            # Verify exact 256-byte SEMI P39 END record with offset-flag=0 and validation_scheme=0
            tail = out.read_bytes()[-256:]
            self.assertEqual(tail[:3], b'\x02\xfc\x01')
            self.assertEqual(tail[3:-1], b'\x00' * 252)
            self.assertEqual(tail[-1:], b'\x00')
            lib = gdstk.read_oas(out)
            self.assertEqual(len(lib['TopCell'].references), 20)
            # Fixed RDL layer 1/0 must stay private (not in G_COMMON) while static 2/0 is in G_COMMON.
            common = next((c for c in lib.cells if c.name == 'G_COMMON'), None)
            self.assertIsNotNone(common)
            self.assertFalse(any(p.layer == 1 for p in common.polygons))
            self.assertTrue(any(p.layer == 2 for p in common.polygons))
            total_area = sum(p.area() for p in lib['TopCell'].get_polygons())
            self.assertAlmostEqual(total_area, 20 * (outer.area + pad.area), places=2)

    def test_drc_ws_strict_ceiling_and_parallel_layout_ws_exact(self):
        from die_shift_studio.drc_ws import measure_layout_packages_ws, measure_polygons_min_ws

        lib = gdstk.Library(unit=1e-6, precision=1e-9)
        top = lib.new_cell('TopCell')
        # 6 packages: 4 identical (W=20, S=15), 1 narrower width (W=12, S=15), 1 narrower spacing (W=20, S=8)
        specs = [(20.0, 15.0)] * 4 + [(12.0, 15.0), (20.0, 8.0)]
        for i, (w, s) in enumerate(specs):
            pkg = lib.new_cell(f'Package_{i + 1:03d}')
            pkg.add(gdstk.rectangle((0, 0), (w, 100), layer=3, datatype=0))
            pkg.add(gdstk.rectangle((w + s, 0), (w + s + 20, 100), layer=3, datatype=0))
            top.add(gdstk.Reference(pkg, (i * 200.0, 0.0)))

        # Verify strict ceiling skips equal widths and catches strictly smaller widths
        w0, s0 = measure_polygons_min_ws({3: [p.points for p in lib['Package_001'].polygons]}, 0.001)
        self.assertAlmostEqual(w0, 20.0, places=2)
        self.assertAlmostEqual(s0, 15.0, places=2)
        w_eq, s_eq = measure_polygons_min_ws(
            {3: [p.points for p in lib['Package_001'].polygons]}, 0.001, w_ceiling_um=w0, s_ceiling_um=s0
        )
        self.assertIsNone(w_eq)
        self.assertIsNone(s_eq)
        w_nar, s_nar = measure_polygons_min_ws(
            {3: [p.points for p in lib['Package_005'].polygons]}, 0.001, w_ceiling_um=w0, s_ceiling_um=s0
        )
        self.assertAlmostEqual(w_nar, 12.0, places=2)
        self.assertIsNone(s_nar)

        # Verify single-core and multi-core layout W/S return exact same global minimum (12.0, 8.0)
        ws_1 = measure_layout_packages_ws(lib, [(3, 0)])
        self.assertAlmostEqual(ws_1[0], 12.0, places=2)
        self.assertAlmostEqual(ws_1[1], 8.0, places=2)
        ctx = multiprocessing.get_context('spawn')
        with ProcessPoolExecutor(max_workers=2, mp_context=ctx) as pool:
            ws_p = measure_layout_packages_ws(lib, [(3, 0)], pool=pool, workers=2)
        self.assertEqual(ws_1, ws_p)

    def test_result_geometry_b_union_a_blocks_touching_neighbor_and_matches_intra_parallel(self):
        from RealDataAnalyse.result_geometry import rewrite, settings, _cached_optimize_rel_ring

        # Build a curved polygon with a neighbor placed 0.01 um from the simplified chord (within 0.05 um tol)
        # so optimization MUST be blocked on the touching package while accepted on the isolated package.
        ang = np.linspace(0, 2 * np.pi, 48, endpoint=False)
        circle = np.column_stack([20.0 * np.cos(ang), 20.0 * np.sin(ang)])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            for i in range(10):
                pkg = lib.new_cell(f'Package_{i + 1:03d}')
                scale = 1.0 + i * 0.002
                pts = circle * scale
                pkg.add(gdstk.Polygon(pts, layer=1, datatype=0))
                if i == 0:
                    # Place a same-layer neighbor right at the chord midpoint (inside the 0.05 um tolerance band!)
                    r_mid = 20.0 - 0.02
                    pkg.add(gdstk.rectangle((r_mid, -0.5), (r_mid + 5.0, 0.5), layer=1, datatype=0))
                top.add(gdstk.Reference(pkg, (i * 200.0, 0.0)))
            src = root / 'seg.oas'
            lib.write_oas(src, compression_level=1, validation=None)
            opts = settings(optimize_drawing=True, tolerance_um=0.1, compact=True, level=6, share_fixed_rdl=False)
            rec = {'cells': 10, 'error_layer': {'layer': 100, 'datatype': 0, 'name': 'ERROR'}}

            _cached_optimize_rel_ring.cache_clear()
            out1 = root / 'out1.oas'
            rewrite(src, out1, opts, False, [], None, True, rec, threading.Event(), ring_workers=1)
            _cached_optimize_rel_ring.cache_clear()
            out2 = root / 'out2.oas'
            rewrite(src, out2, opts, False, [], None, True, rec, threading.Event(), ring_workers=2)

            g1, g2 = gdstk.read_oas(out1), gdstk.read_oas(out2)
            # Package_001 circle must stay un-simplified (blocked by touching neighbor); Package_002..010 simplified!
            self.assertEqual(len(g1['Package_001'].polygons[0].points), 48)
            self.assertLess(len(g1['Package_002'].polygons[0].points), 48)
            # 1-core and 2-core intra-segment outputs must be bit-for-bit identical in polygon counts & area!
            a1 = sum(p.area() for p in g1['TopCell'].get_polygons())
            a2 = sum(p.area() for p in g2['TopCell'].get_polygons())
            self.assertAlmostEqual(a1, a2, places=6)
            self.assertEqual(
                [len(g1[f'Package_{i + 1:03d}'].polygons[0].points) for i in range(10)],
                [len(g2[f'Package_{i + 1:03d}'].polygons[0].points) for i in range(10)],
            )

    def test_pool_watch_heartbeat_prevents_false_stall_and_catches_real_hang(self):
        from die_shift_studio.worker_health import PoolWatch, tick_heartbeat

        class FakeVal:
            def __init__(self, v):
                self.value = v

        killed = []

        class FakePool:
            def kill_workers(self):
                killed.append(True)

        hb = FakeVal(0)
        watch = PoolWatch(stall_seconds=1.0, label='测试池', heartbeat=hb)
        watch.last = time.monotonic() - 0.9
        # Advance integer counter heartbeat -> PoolWatch must refresh self.last from parent clock and NOT kill!
        tick_heartbeat(hb)
        watch.check(FakePool(), lambda _: None)
        self.assertFalse(killed)

        # Freeze counter heartbeat past stall_seconds -> PoolWatch must kill and raise TimeoutError!
        watch.last = time.monotonic() - 2.0
        with self.assertRaises(TimeoutError):
            watch.check(FakePool(), lambda _: None)
        self.assertEqual(len(killed), 1)


if __name__ == '__main__':
    unittest.main()
