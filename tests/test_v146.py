"""DXF duplicate closed contour rescue, measured output acceleration, and UI smoothness."""
from collections import OrderedDict, defaultdict
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import ezdxf
import klayout.db as kdb
import numpy as np
import shapely
from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.lines import Line2D
from matplotlib.path import Path as MplPath

from die_shift_studio.core import read_gds
from die_shift_studio.drawing_input import _canonical_loop, deduplicate_dxf
from die_shift_studio.drc_ws import _edge_pair_dist_dbu as drc_edge_dist, measure_nets_min_ws
from die_shift_studio.measured_issues import IssueWriter, page as page_issues, write as write_issues
from die_shift_studio.native_backend import cached_ws_bounds, close as close_native, compute_width_space
from die_shift_studio.native_ops import _edge_pair_dist_dbu as ops_edge_dist, convert_dxf
from die_shift_studio.oas_fixed_copper import FixedCopper, boundary_remainder, clean_simple
from die_shift_studio.oas_stream import Store
from die_shift_studio.plot_geometry import geometry_path
from die_shift_studio.render_cache import SceneRenderer
from die_shift_studio.session_cache import EphemeralCache, _estimate_size


class DXFDeduplicationTests(TestCase):
    def test_deduplicate_rescues_coincident_contours_and_preserves_holes_and_shared_edges(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / 'torture.dxf'
            doc = ezdxf.new('R2010')
            doc.header['$INSUNITS'] = 13  # micrometers
            msp = doc.modelspace()

            # 1. Duplicate CIRCLEs (normal + mirrored OCS extrusion=(0,0,-1))
            msp.add_circle((100, 100), 15, dxfattribs={'layer': 'DUP_CIR'})
            msp.add_circle((-100, 100), 15, dxfattribs={'layer': 'DUP_CIR', 'extrusion': (0, 0, -1)})

            # 2. Duplicate LWPOLYLINE with bulge, reversed orientation + sub-DBU jitter
            msp.add_lwpolyline([(0, 0, 0, 0, 0.5), (50, 0, 0, 0, 0.0), (50, 50, 0, 0, 0.0), (0, 50, 0, 0, 0.0)],
                               close=True, dxfattribs={'layer': 'DUP_BULGE'})
            msp.add_lwpolyline([(0, 50, 0, 0, 0.0), (50, 50, 0, 0, 0.0), (50 + 1e-7, 0, 0, 0, -0.5), (0, 0, 0, 0, 0.0)],
                               close=True, dxfattribs={'layer': 'DUP_BULGE'})

            # 3. Concentric donut with duplicated inner hole (outer R=50, inner R=20)
            msp.add_circle((300, 100), 50, dxfattribs={'layer': 'DONUT'})
            msp.add_circle((300, 100), 20, dxfattribs={'layer': 'DONUT'})
            msp.add_circle((300, 100), 20, dxfattribs={'layer': 'DONUT'})

            # 4. Two adjacent squares sharing a single interior edge (must NOT drop shared edge!)
            for (x0, x1) in ((0, 50), (50, 100)):
                pts = [(x0, 200), (x1, 200), (x1, 250), (x0, 250)]
                for a, b in zip(pts, pts[1:] + pts[:1]):
                    msp.add_line(a, b, dxfattribs={'layer': 'ADJ_2EDGE'})

            # 5. Duplicated LINE square (all 4 edges doubled -> cycle peeling keeps 1 square)
            sq = [(200, 200), (250, 200), (250, 250), (200, 250)]
            for _ in range(2):
                for a, b in zip(sq, sq[1:] + sq[:1]):
                    msp.add_line(a, b, dxfattribs={'layer': 'DUP_LINES'})

            # 6. Mirrored & mixed-OCS ARC + LINE closed semicircle duplicated twice
            for _ in range(2):
                msp.add_arc((10, 350), 10, 0, 180, dxfattribs={'layer': 'MIR_ARC', 'extrusion': (0, 0, -1)})
                msp.add_line((-20, 350), (0, 350), dxfattribs={'layer': 'MIR_ARC'})
            msp.add_arc((-10, 400), 10, 0, 180, dxfattribs={'layer': 'MIX_ARC'})
            msp.add_arc((10, 400), 10, 0, 180, dxfattribs={'layer': 'MIX_ARC', 'extrusion': (0, 0, -1)})
            msp.add_line((-20, 400), (0, 400), dxfattribs={'layer': 'MIX_ARC'})
            msp.add_line((-20, 400), (0, 400), dxfattribs={'layer': 'MIX_ARC'})

            # 7. Tiny degenerate ARC next to a real CIRCLE must NOT delete the circle
            msp.add_arc((350, 350), 10, 0, 0.0001, dxfattribs={'layer': 'TINY_ARC'})
            msp.add_circle((350, 350), 10, dxfattribs={'layer': 'TINY_ARC'})

            # 8. Block with duplicated circles
            blk = doc.blocks.new(name='VIA_BLK')
            blk.add_circle((0, 0), 12, dxfattribs={'layer': 'BLK_CIR'})
            blk.add_circle((0, 0), 12, dxfattribs={'layer': 'BLK_CIR'})
            msp.add_blockref('VIA_BLK', (500, 500))

            # 9. 3x3 adjacent non-duplicate LINE grid (interior seams have mult=2; MUST NOT punch hole!)
            for gx in range(3):
                for gy in range(3):
                    x0, y0 = 600 + gx * 10, 100 + gy * 10
                    pts = [(x0, y0), (x0 + 10, y0), (x0 + 10, y0 + 10), (x0, y0 + 10)]
                    for a, b in zip(pts, pts[1:] + pts[:1]):
                        msp.add_line(a, b, dxfattribs={'layer': 'GRID3X3'})

            # 10. 3x3 adjacent LINE grid duplicated 2x (must restore solid 900 area, 0 holes!)
            for _ in range(2):
                for gx in range(3):
                    for gy in range(3):
                        x0, y0 = 600 + gx * 10, 200 + gy * 10
                        pts = [(x0, y0), (x0 + 10, y0), (x0 + 10, y0 + 10), (x0, y0 + 10)]
                        for a, b in zip(pts, pts[1:] + pts[:1]):
                            msp.add_line(a, b, dxfattribs={'layer': 'GRID3X3_2X'})

            doc.saveas(src)

            for mode in (3, 4):
                out_oas = root / f'out_{mode}.oas'
                names = convert_dxf(kdb, str(src), str(out_oas), {'unit': 1.0, 'dbu': 0.001, 'polyline_mode': mode})
                data = read_gds(str(out_oas))
                areas = {
                    names[k]: sum(shapely.Polygon(p).area for p in polys)
                    for k, polys in data.layers.items()
                    if k in names
                }
                self.assertAlmostEqual(areas['DUP_CIR'], math.pi * 15**2, delta=5.0)
                self.assertAlmostEqual(areas['DUP_BULGE'], 2500.0 + 437.5, delta=5.0)
                self.assertAlmostEqual(areas['DONUT'], math.pi * (50**2 - 20**2), delta=15.0)
                self.assertAlmostEqual(areas['ADJ_2EDGE'], 5000.0, delta=1.0)
                self.assertAlmostEqual(areas['DUP_LINES'], 2500.0, delta=1.0)
                self.assertAlmostEqual(areas['MIR_ARC'], 0.5 * math.pi * 10**2, delta=3.0)
                self.assertAlmostEqual(areas['MIX_ARC'], 0.5 * math.pi * 10**2, delta=3.0)
                self.assertAlmostEqual(areas['TINY_ARC'], math.pi * 10**2, delta=3.0)
                self.assertAlmostEqual(areas['BLK_CIR'], math.pi * 12**2, delta=4.0)
                self.assertAlmostEqual(areas['GRID3X3'], 900.0, delta=1.0)
                self.assertAlmostEqual(areas['GRID3X3_2X'], 900.0, delta=1.0)

    def test_deduplicate_mode_zero_and_entity_edge_cases(self):
        # Repeated minimum vertex in pinched loop must canonicalize identically across shifts.
        a = [(0, 0, 0), (10, 0, 0), (0, 0, 0), (0, 10, 0)]
        b = [(0, 0, 0), (0, 10, 0), (0, 0, 0), (10, 0, 0)]
        self.assertEqual(_canonical_loop(a), _canonical_loop(b))

        with TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / 'mode0_edges.dxf'
            doc = ezdxf.new('R2010')
            doc.header['$INSUNITS'] = 13
            msp = doc.modelspace()
            # Mode 0 ('自动') XORs duplicate circles -> dedup must rescue them.
            msp.add_circle((0, 0), 10, dxfattribs={'layer': 'M0_CIR'})
            msp.add_circle((0, 0), 10, dxfattribs={'layer': 'M0_CIR'})
            msp.add_circle((50, 0), 10, dxfattribs={'layer': 'M0_CIR'})

            # 2D POLYLINE with non-zero default_start_width must NOT collide with zero-width LWPOLYLINE.
            msp.add_lwpolyline([(100, 0), (120, 0), (120, 20), (100, 20)], close=True, dxfattribs={'layer': 'PW'})
            p2d = msp.add_polyline2d([(100, 0), (120, 0), (120, 20), (100, 20)], close=True,
                                     dxfattribs={'layer': 'PW', 'default_start_width': 2.0, 'default_end_width': 2.0})
            self.assertEqual(p2d.dxf.default_start_width, 2.0)

            # Two closed SPLINEs with identical control points but different weights must BOTH survive.
            ctrl = [(200, 0), (220, 0), (220, 20), (200, 20), (200, 0)]
            s1 = msp.add_open_spline(ctrl, degree=3, dxfattribs={'layer': 'SPL'})
            s1.weights = [1.0, 1.0, 1.0, 1.0, 1.0]
            s2 = msp.add_open_spline(ctrl, degree=3, dxfattribs={'layer': 'SPL'})
            s2.weights = [1.0, 5.0, 1.0, 5.0, 1.0]

            # Wrapped non-full ARC (0 -> 370 = 10 deg arc) next to CIRCLE must NOT delete the circle.
            msp.add_arc((300, 0), 10, 0, 370, dxfattribs={'layer': 'WRAP_ARC'})
            msp.add_circle((300, 0), 10, dxfattribs={'layer': 'WRAP_ARC'})

            doc.saveas(src)
            deduped, removed, _ = deduplicate_dxf(src, root / 'dedup.dxf', unit=1.0, dbu=0.001, polyline_mode=0)
            self.assertEqual(removed, 1)  # Only the duplicate M0_CIR circle is removed!

            out_oas = root / 'm0.oas'
            names = convert_dxf(kdb, str(src), str(out_oas), {'unit': 1.0, 'dbu': 0.001, 'polyline_mode': 0})
            data = read_gds(str(out_oas))
            counts = {names[k]: len(v) for k, v in data.layers.items() if k in names}
            self.assertEqual(counts.get('M0_CIR'), 2)

    def test_deduplicate_fast_no_copy_when_clean_or_non_xor_mode(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / 'clean.dxf'
            doc = ezdxf.new('R2010')
            doc.modelspace().add_circle((0, 0), 10, dxfattribs={'layer': 'PI1'})
            doc.saveas(src)

            dst = root / 'copy.dxf'
            path, removed, recovered = deduplicate_dxf(src, dst, unit=1.0, dbu=0.001, polyline_mode=3)
            self.assertEqual((path, removed, recovered), (src, 0, False))
            self.assertFalse(dst.exists())

            path2, removed2, recovered2 = deduplicate_dxf(src, dst, unit=1.0, dbu=0.001, polyline_mode=2)
            self.assertEqual((path2, removed2, recovered2), (src, 0, False))


class MeasuredOutputOptimizationTests(TestCase):
    def test_native_ws_bounds_match_direct_drc_ws(self):
        close_native()
        # U-shaped trace: arm width = 12 um, inner notch spacing = 14 um.
        u_poly = shapely.Polygon([
            (0, 0), (38, 0), (38, 50), (26, 50), (26, 12), (12, 12), (12, 50), (0, 50),
        ])
        wkb = u_poly.wkb
        wg, sg = compute_width_space(wkb, 0.001, 15.0, 15.0)
        self.assertFalse(wg.is_empty)
        self.assertFalse(sg.is_empty)
        bounds = cached_ws_bounds(wkb, 0.001)
        self.assertIsNotNone(bounds)
        self.assertAlmostEqual(bounds[0], 12.0, delta=0.01)
        self.assertAlmostEqual(bounds[1], 14.0, delta=0.01)

        checker = SimpleNamespace()
        nets = [dict(key=('1', 0), rigid=False, original=u_poly, geometry=u_poly, owner=-1, matrix=None, refs=(('1/0', 0),))]
        mw, ms = measure_nets_min_ws(checker, nets, 0.001, start_um=15.0)
        self.assertAlmostEqual(mw, 12.0, delta=0.01)
        self.assertAlmostEqual(ms, 14.0, delta=0.01)

    def test_edge_pair_dist_dbu_and_empty_net_no_hang_and_ceiling_reprobe(self):
        # Non-degenerate KLayout edges must NEVER raise TypeError in _edge_pair_dist_dbu.
        e1 = kdb.Edge(0, 0, 100, 0)
        e2 = kdb.Edge(0, 12, 100, 12)
        e3 = kdb.Edge(50, -10, 50, 10)
        for fn in (ops_edge_dist, drc_edge_dist):
            self.assertAlmostEqual(fn(e1, e2), 12.0, places=6)
            self.assertEqual(fn(e1, e3), 0.0)

        # Emptied failed net alongside a valid net on the same plane must terminate cleanly (no NaN loop).
        checker = SimpleNamespace()
        valid = shapely.box(0, 0, 20, 60)
        emptied = shapely.Polygon()
        nets = [
            dict(key=('1', 0), rigid=True, original=valid, geometry=valid, owner=-1, matrix=None, refs=(('1/0', 0),)),
            dict(key=('1', 1), rigid=False, original=valid, geometry=emptied, owner=-1, matrix=None, refs=(('1/0', 1),)),
        ]
        mw, ms = measure_nets_min_ws(checker, nets, 0.001, start_um=15.0)
        self.assertAlmostEqual(mw, 20.0, delta=0.02)
        self.assertIsNone(ms)

        # Multi-pose increasing ceiling re-probe: pose 1 has tight 10 um trace, pose 2 removes it leaving 18 um trace.
        bar10 = shapely.box(0, 0, 10, 80)
        bar18 = shapely.box(100, 0, 118, 80)
        checker2 = SimpleNamespace()
        mw1, _ = measure_nets_min_ws(checker2, [
            dict(key=('1', 0), rigid=True, original=bar10, geometry=bar10, owner=-1, matrix=None, refs=(('1/0', 0),)),
            dict(key=('1', 1), rigid=True, original=bar18, geometry=bar18, owner=-1, matrix=None, refs=(('1/0', 1),)),
        ], 0.001, start_um=15.0)
        self.assertAlmostEqual(mw1, 10.0, delta=0.02)
        mw2, _ = measure_nets_min_ws(checker2, [
            dict(key=('1', 1), rigid=True, original=bar18, geometry=bar18, owner=-1, matrix=None, refs=(('1/0', 1),)),
        ], 0.001, start_um=15.0)
        self.assertAlmostEqual(mw2, 18.0, delta=0.02)

    def test_issue_writer_batch_and_fallback_after_close(self):
        with TemporaryDirectory() as folder:
            db_path = Path(folder) / 'issues.sqlite'
            writer = IssueWriter(db_path)
            sample = dict(
                drc_issues=[dict(die_ids=[1], number=1, kind='线宽不足', layers=['1/0'], bounds_um=[0, 0, 10, 10], point_um=[5, 5])],
                drc_count=1,
                connection_failure_count=0,
            )
            try:
                for i in range(10):
                    rec = write_issues(db_path, f'task-{i}', sample, writer=writer)
                    self.assertEqual(rec['issue_catalog']['total'], 1)
                pg = page_issues(rec['issue_catalog'], 0, 16)
                self.assertEqual(pg['total'], 1)
                self.assertEqual(len(pg['items']), 1)
            finally:
                writer.close()
            # Writing after close falls back cleanly without ProgrammingError.
            rec_late = write_issues(db_path, 'task-late', sample, writer=writer)
            self.assertEqual(page_issues(rec_late['issue_catalog'], 0, 16)['total'], 1)

    def test_fixed_copper_serial_and_parallel_equivalence(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            # 8 independent fixed RDL bars (triggers parallel path in FixedCopper.shared when cpu>=4)
            # with slightly shifting right ends across 6 packages.
            def build_oas(cpu_override=None):
                import die_shift_studio.oas_fixed_copper as ofc
                orig = ofc.os.cpu_count
                if cpu_override is not None:
                    ofc.os.cpu_count = lambda: cpu_override
                try:
                    sub = root / ('ser' if cpu_override else 'par')
                    sub.mkdir()
                    store = Store(
                        sub, 0.001, 64 * 1024**2,
                        create_cells=True, compress_output=True,
                        package_center=(100.0, 100.0), write_crc=False,
                    )
                    for pkg in range(6):
                        blobs = []
                        fixed_sources = {}
                        for idx in range(8):
                            y0 = idx * 40.0
                            poly = shapely.box(0.0, y0, 200.0 + pkg * 5.0, y0 + 20.0)
                            blobs.append(poly.wkb)
                            fixed_sources[('1/0', idx)] = (idx,)
                        pkt = store.prepare(
                            f'PKG_{pkg}', {'1/0': tuple(blobs)}, (pkg * 500.0, 0.0), (0.0, 0.0),
                            fixed_sources=fixed_sources,
                        )
                        store.commit(pkt)
                    out = sub / 'batch.oas'
                    rec = store.write(out)
                    store.close()
                    return out.read_bytes(), rec['bytes']
                finally:
                    ofc.os.cpu_count = orig

            par_bytes, par_sz = build_oas(None)
            ser_bytes, ser_sz = build_oas(1)
            self.assertEqual(par_sz, ser_sz)
            self.assertEqual(par_bytes, ser_bytes)

    def test_boundary_remainder_and_clean_simple_exactness(self):
        actual = shapely.box(0, 0, 200, 50)
        common = shapely.box(0, 0, 120, 50)
        res = boundary_remainder(actual, common)
        self.assertTrue(clean_simple(res))
        self.assertAlmostEqual(res.area, 4000.0)
        self.assertTrue(boundary_remainder(actual, actual).is_empty)

        # 1-part MultiPolygon must not raise AttributeError on .exterior.
        mp_one = shapely.MultiPolygon([actual])
        res_mp = boundary_remainder(mp_one, common)
        self.assertAlmostEqual(res_mp.area, 4000.0)

        # Large >= 2^53 DBU^2 plane (1e8 x 1e8 = 1e16 DBU^2): exact integer area2 catches 1x1 DBU loss!
        from die_shift_studio.oas_fixed_copper import _exact_area2
        big = shapely.box(0, 0, 100_000_000, 100_000_000)
        big_notched = shapely.Polygon([
            (0, 0), (100_000_000, 0), (100_000_000, 100_000_000),
            (1, 100_000_000), (1, 99_999_999), (0, 99_999_999),
        ])
        self.assertEqual(_exact_area2(big) - _exact_area2(big_notched), 2)

    def test_ephemeral_cache_estimate_size_bounded(self):
        big = OrderedDict((f'k{i}', {'nested': [shapely.box(0, 0, 10, 10) for _ in range(50)], 'arr': np.zeros((10, 2))}) for i in range(40))
        sz = _estimate_size(big)
        self.assertGreater(sz, 10_000)
        dd = defaultdict(list, a=[np.zeros((100, 2))])
        self.assertGreater(_estimate_size(dd), 1600)
        cache = EphemeralCache(budget=64 * 1024**2, max_entries=8)
        cache.put('a', big)
        self.assertIs(cache.get('a'), big)


class UISmoothnessTests(TestCase):
    def test_vectorized_geometry_path_matches_holes_and_multipolygon(self):
        empty = geometry_path(shapely.Polygon())
        self.assertEqual(len(empty.vertices), 0)

        shell = [(0, 0), (100, 0), (100, 100), (0, 100)]
        hole = [(20, 20), (80, 20), (80, 80), (20, 80)]
        poly = shapely.Polygon(shell, [hole])
        mp = shapely.MultiPolygon([poly, shapely.box(200, 0, 250, 50)])
        p = geometry_path(mp)
        self.assertEqual(len(p.vertices), len(p.codes))
        self.assertEqual(int(np.sum(p.codes == MplPath.MOVETO)), 3)
        self.assertEqual(int(np.sum(p.codes == MplPath.CLOSEPOLY)), 3)

        shifted = geometry_path(shapely.box(0, 0, 10, 10), transform=lambda xy: xy + np.array([5.0, -3.0]))
        self.assertAlmostEqual(float(shifted.vertices[:, 0].min()), 5.0)
        self.assertAlmostEqual(float(shifted.vertices[:, 1].min()), -3.0)

    def test_scene_renderer_clean_feedback_and_clear_feedback_avoid_extra_redraw(self):
        fig = Figure(figsize=(4, 3), dpi=100)
        canvas = FigureCanvasAgg(fig)
        ax = fig.add_subplot(111)
        ax.plot([0, 10], [0, 10], label='trace')
        legend = ax.legend(loc='upper right', framealpha=1)
        hover = Line2D([1, 9], [1, 9], lw=3, visible=False)
        ax.add_line(hover)
        renderer = SceneRenderer(canvas, ax)

        # Initial draw populates _scene_drawn (hover was invisible) and caches legend.
        renderer.draw(('k1',), legend)
        self.assertIsNotNone(renderer._scene_drawn)
        self.assertIsNotNone(renderer._cached_legend)

        # Hover becomes visible and draws feedback: must NOT trigger a full SceneRenderer.draw!
        hover.set_visible(True)
        renderer.unselected_key = renderer.selection_key(legend)
        with patch.object(renderer, 'draw', wraps=renderer.draw) as spy_draw:
            renderer.draw_feedback(hover, 'hover-key', legend)
            self.assertEqual(spy_draw.call_count, 0)
            # Dirtying the canvas via feedback must invalidate _scene_drawn and unselected_key!
            self.assertIsNone(renderer._scene_drawn)
            self.assertIsNone(renderer.unselected_key)
            self.assertTrue(renderer.clear_feedback('hover-key', legend))
            self.assertEqual(spy_draw.call_count, 0)

        # Changing feedback key (e.g. RegionSelect anchor press) must redraw cleanly, never bake old feedback!
        with patch.object(renderer, 'draw', wraps=renderer.draw) as spy_draw:
            renderer.draw_feedback(hover, 'hover-key-2', legend)
            self.assertEqual(spy_draw.call_count, 1)

        # invalidate_feedback clears both feedback_background and _scene_drawn.
        renderer.invalidate_feedback()
        self.assertIsNone(renderer.feedback_background)
        self.assertIsNone(renderer._scene_drawn)

        # Offscreen cached legend on pan must NOT bake zorder>5 overlay lines into cached RGBA patch.
        top_line = Line2D([0, 10], [0, 10], lw=6, color='red', zorder=15)
        ax.add_line(top_line)
        ax.set_xlim(0.5, 10.5)
        renderer.draw(('pan-1',), legend)
        self.assertIsNotNone(renderer._cached_legend)
        lrgba = renderer._cached_legend[4]
        # No pure-red (255,0,0) overlay pixel from top_line should be baked into the legend bitmap!
        red_mask = (lrgba[:, :, 0] > 230) & (lrgba[:, :, 1] < 30) & (lrgba[:, :, 2] < 30) & (lrgba[:, :, 3] > 200)
        self.assertFalse(bool(red_mask.any()))

    def test_main_window_reset_plot_preserves_ordered_path_cache(self):
        from die_shift_studio.gui import MainWindow, W
        from qt_shutdown import close_window

        app = W.QApplication.instance() or W.QApplication([])
        with TemporaryDirectory() as folder:
            w = MainWindow(jobs_dir=Path(folder) / 'Jobs')
            try:
                w.reset_plot()
                self.assertIsNone(w._path_data)
                poly = shapely.box(0, 0, 10, 10)
                p1 = w.geometry_patch(poly)
                p2 = w.geometry_patch(poly)  # cache hit calls move_to_end() -> must not crash!
                self.assertEqual(len(p1.get_path().vertices), len(p2.get_path().vertices))
            finally:
                close_window(app, w)
