"""V148 regression tests: DXF unit/auto-zone defaults, auto-zone triggers, zero missing-border popups, compute & UI speedups."""
import math
import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import ezdxf
import gdstk
import numpy as np
import shapely
from matplotlib.backend_bases import MouseButton, MouseEvent

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from die_shift_studio.core import Parameters, build_case, read_gds
from die_shift_studio.drawing_input import inspect_dxf_scale_mismatch, suggest_dxf_import_defaults
from die_shift_studio.dxf_input import load as dxf_load
from die_shift_studio.fast_preview import GeometryCache, PreviewEngine
from die_shift_studio.gui import MainWindow
from die_shift_studio.navigation import Navigation
from die_shift_studio.preview import default_motion
from die_shift_studio.qt_compat import QtWidgets as W
from die_shift_studio.reconstruction_overlay import _lines
from die_shift_studio.settings import ViewSettings
from die_shift_studio.ticks import DistanceMinorLocator
from die_shift_studio.topology_routing import spacing
from qt_shutdown import close_window


def _wait_idle(app, window, timeout=20.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        app.processEvents()
        stage_busy = getattr(window.reconstruction_overlay, '_stage_worker', None) is not None
        busy = (window.worker is not None) or bool(window.preview_workers) or (window.motion_worker is not None) or stage_busy
        if not busy and window.preview_pending is None and not window.coverage_timer.isActive():
            time.sleep(0.02)
            app.processEvents()
            stage_busy = getattr(window.reconstruction_overlay, '_stage_worker', None) is not None
            busy = (window.worker is not None) or bool(window.preview_workers) or (window.motion_worker is not None) or stage_busy
            if not busy and window.preview_pending is None and not window.coverage_timer.isActive():
                return
        time.sleep(0.01)
    raise TimeoutError('MainWindow did not settle within timeout')


def _make_sample_gds(path: Path, *, die_outside=False):
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    # 1/0: package border (2000 x 1200 um)
    top.add(gdstk.rectangle((-1000, -600), (1000, 600), layer=1, datatype=0))
    # 2/0: die border (inside or outside package)
    if die_outside:
        top.add(gdstk.rectangle((800, -200), (1400, 200), layer=2, datatype=0))
    else:
        top.add(gdstk.rectangle((-250, -250), (250, 250), layer=2, datatype=0))
    # 3/0: moving via inside die
    top.add(gdstk.regular_polygon((100, 0), 20, 24, layer=3, datatype=0))
    # 4/0: fixed via outside die
    top.add(gdstk.regular_polygon((650, 0), 25, 24, layer=4, datatype=0))
    # 5/0: fixed RDL connecting moving via to fixed via
    top.add(gdstk.rectangle((60, -35), (690, 35), layer=5, datatype=0))
    lib.write_gds(str(path))
    return path


def _make_dxf(path: Path, *, insunits: int, span_x: float, span_y: float, circle_r: float, const_width: float = 0.0):
    doc = ezdxf.new('R2010')
    doc.header['$INSUNITS'] = insunits
    msp = doc.modelspace()
    pts = [(0.0, 0.0), (span_x, 0.0), (span_x, span_y), (0.0, span_y)]
    msp.add_lwpolyline(pts, close=True, dxfattribs={'layer': 'PKG', 'const_width': const_width})
    msp.add_circle((span_x * 0.5, span_y * 0.5), radius=circle_r, dxfattribs={'layer': 'VIA'})
    doc.saveas(str(path))
    return path


class V148DxfImportDefaultsTests(unittest.TestCase):
    def test_mislabelled_mm_header_with_um_coordinates_suggests_1um_and_merge_mode(self):
        with tempfile.TemporaryDirectory() as td:
            p = _make_dxf(Path(td) / 'um_as_mm.dxf', insunits=4, span_x=2480.0, span_y=1380.0, circle_r=15.0, const_width=0.0)
            defaults = suggest_dxf_import_defaults(p)
            self.assertEqual(defaults['unit'], 1.0)
            self.assertEqual(defaults['polyline_mode'], 3)
            self.assertTrue(defaults['unit_note'])

            # dxf_input.load must also auto-correct plain non-ABC DXFs without metadata
            data, _ = dxf_load(p, Path(td) / 'work')
            all_pts = np.vstack([arr for polys in data.layers.values() for arr in polys])
            w = float(all_pts[:, 0].max() - all_pts[:, 0].min())
            h = float(all_pts[:, 1].max() - all_pts[:, 1].min())
            self.assertAlmostEqual(w, 2480.0, delta=2.0)
            self.assertAlmostEqual(h, 1380.0, delta=2.0)

    def test_genuine_mm_dxf_preserves_1000um_scale(self):
        with tempfile.TemporaryDirectory() as td:
            p = _make_dxf(Path(td) / 'real_mm.dxf', insunits=4, span_x=20.0, span_y=12.0, circle_r=0.05, const_width=0.02)
            defaults = suggest_dxf_import_defaults(p)
            self.assertEqual(defaults['unit'], 1000.0)
            self.assertEqual(defaults['polyline_mode'], 0)
            self.assertEqual(defaults['unit_note'], '')

            data, _ = dxf_load(p, Path(td) / 'work')
            all_pts = np.vstack([arr for polys in data.layers.values() for arr in polys])
            w = float(all_pts[:, 0].max() - all_pts[:, 0].min())
            self.assertAlmostEqual(w, 20000.0, delta=20.0)

    def test_native_um_header_keeps_unit_1_without_warning_note(self):
        with tempfile.TemporaryDirectory() as td:
            p = _make_dxf(Path(td) / 'native_um.dxf', insunits=13, span_x=2480.0, span_y=1380.0, circle_r=15.0, const_width=0.0)
            defaults = suggest_dxf_import_defaults(p)
            self.assertEqual(defaults['unit'], 1.0)
            self.assertEqual(defaults['polyline_mode'], 3)
            self.assertEqual(defaults['unit_note'], '')
            doc = ezdxf.readfile(str(p))
            u, note, _ = inspect_dxf_scale_mismatch(doc, 1.0)
            self.assertEqual(u, 1.0)
            self.assertEqual(note, '')

    def test_single_insert_block_wrapped_dxf_and_non_abc_suffix_layer(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'block_wrapped.dxf'
            doc = ezdxf.new('R2010')
            doc.header['$INSUNITS'] = 4
            blk = doc.blocks.new(name='TOP_CELL')
            pts = [(0.0, 0.0), (2480.0, 0.0), (2480.0, 1380.0), (0.0, 1380.0)]
            blk.add_lwpolyline(pts, close=True, dxfattribs={'layer': 'DIE_A', 'const_width': 0.0})
            blk.add_circle((1240.0, 690.0), radius=15.0, dxfattribs={'layer': 'VIA'})
            doc.modelspace().add_blockref('TOP_CELL', (0.0, 0.0))
            doc.saveas(str(p))

            defaults = suggest_dxf_import_defaults(p)
            self.assertEqual(defaults['unit'], 1.0)
            self.assertEqual(defaults['polyline_mode'], 3)
            self.assertTrue(defaults['unit_note'])

            # Plain DXF with single layer 'DIE_A' must NOT be misclassified as ABC; scale auto-corrects to 1 um
            data, _ = dxf_load(p, Path(td) / 'work')
            all_pts = np.vstack([arr for polys in data.layers.values() for arr in polys])
            w = float(all_pts[:, 0].max() - all_pts[:, 0].min())
            self.assertAlmostEqual(w, 2480.0, delta=2.0)
            self.assertTrue(any('已自动按 1 DXF 单位 = 1 μm 导入' in msg for msg in data.import_warnings))


class V148GuiAutoZoneAndNoBorderPopupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def _set_role(self, win, layer_key, role_text):
        box = win.role_boxes[layer_key]
        idx = box.findText(role_text)
        self.assertGreaterEqual(idx, 0, f'Role {role_text} not found')
        box.setCurrentIndex(idx)
        self.app.processEvents()

    def test_missing_borders_never_popup_while_invalid_assigned_borders_still_warn(self):
        with tempfile.TemporaryDirectory() as td:
            gds = _make_sample_gds(Path(td) / 'sample.gds')
            win = MainWindow(jobs_dir=Path(td) / 'jobs')
            warnings = []
            try:
                with patch.object(W.QMessageBox, 'warning', side_effect=lambda *a, **kw: warnings.append(a)), \
                     patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win.load_gds(str(gds))
                    _wait_idle(self.app, win)
                    for k in list(win.role_boxes):
                        self._set_role(win, k, '不参与')
                    _wait_idle(self.app, win)

                    # Both borders missing
                    win.validate_geometry(); _wait_idle(self.app, win)
                    win.run_evaluation(); _wait_idle(self.app, win)
                    win.reconstruction_toggle.setChecked(True); _wait_idle(self.app, win)
                    win.reset_partition(); _wait_idle(self.app, win)
                    win.request_preview(pose_change=True); _wait_idle(self.app, win)
                    self.assertEqual(warnings, [], f'Unexpected popup when both borders missing: {warnings}')
                    self.assertIn('封装边框', win.statusBar().currentMessage())

                    # Only 封装边框 assigned (芯片边框 still missing)
                    self._set_role(win, '1/0', '封装边框')
                    win.validate_geometry(); _wait_idle(self.app, win)
                    win.run_evaluation(); _wait_idle(self.app, win)
                    win.reset_partition(); _wait_idle(self.app, win)
                    self.assertEqual(warnings, [], f'Unexpected popup when 芯片边框 missing: {warnings}')
                    self.assertIn('芯片边框', win.statusBar().currentMessage())

                    # Only 芯片边框 assigned (封装边框 missing)
                    self._set_role(win, '1/0', '不参与')
                    self._set_role(win, '2/0', '芯片边框')
                    win.validate_geometry(); _wait_idle(self.app, win)
                    win.run_evaluation(); _wait_idle(self.app, win)
                    win.reset_partition(); _wait_idle(self.app, win)
                    self.assertEqual(warnings, [], f'Unexpected popup when 封装边框 missing: {warnings}')
                    self.assertIn('封装边框', win.statusBar().currentMessage())

                # Both borders assigned but geometrically invalid (die outside package) MUST still warn
                bad_gds = _make_sample_gds(Path(td) / 'bad.gds', die_outside=True)
                bad_warnings = []
                with patch.object(W.QMessageBox, 'warning', side_effect=lambda *a, **kw: bad_warnings.append(a)), \
                     patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win.load_gds(str(bad_gds))
                    _wait_idle(self.app, win)
                    win.reconstruction_toggle.setChecked(False); _wait_idle(self.app, win)
                    self._set_role(win, '1/0', '封装边框')
                    self._set_role(win, '2/0', '芯片边框')
                    win.validate_geometry(); _wait_idle(self.app, win)
                    self.assertGreaterEqual(len(bad_warnings), 1)
                    self.assertTrue(any('不在封装边框内' in w[2] for w in bad_warnings))

                # P1-4: Missing 封装边框 must NOT swallow a real error about the already-assigned 芯片边框,
                # and remote_locked mode must still propagate errors via fail_transition.
                assigned_die_warnings = []
                with patch.object(W.QMessageBox, 'warning', side_effect=lambda *a, **kw: assigned_die_warnings.append(a)), \
                     patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win.load_gds(str(gds))
                    _wait_idle(self.app, win)
                    for k in list(win.role_boxes):
                        self._set_role(win, k, '不参与')
                    self._set_role(win, '2/0', '芯片边框')
                    win.operation_error('图形校验', '芯片边框必须为无孔的有效矩形', '校验失败')
                    self.assertEqual(len(assigned_die_warnings), 1)
                    self.assertIn('芯片边框必须为无孔的有效矩形', assigned_die_warnings[0][2])

                    failed_remote = []
                    win.remote_locked = True
                    try:
                        with patch.object(win.measured_output, 'fail_transition', side_effect=failed_remote.append):
                            win.operation_error('方案评估', '封装边框层须恰有一个有效区域', '评估未启动')
                    finally:
                        win.remote_locked = False
                    self.assertEqual(len(failed_remote), 1)
            finally:
                close_window(self.app, win)

    def test_checking_reconstruction_and_clicking_reset_partition_build_auto_zones(self):
        with tempfile.TemporaryDirectory() as td:
            gds = _make_sample_gds(Path(td) / 'sample.gds')
            win = MainWindow(jobs_dir=Path(td) / 'jobs')
            warnings = []
            try:
                with patch.object(W.QMessageBox, 'warning', side_effect=lambda *a, **kw: warnings.append(a)), \
                     patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win.load_gds(str(gds))
                    _wait_idle(self.app, win)
                    self._set_role(win, '1/0', '封装边框')
                    self._set_role(win, '2/0', '芯片边框')
                    self._set_role(win, '4/0', '固定过孔')
                    self._set_role(win, '5/0', '固定RDL')
                    # Check 重构预演 before 运动过孔 is set, then assign 运动过孔 (tests update_connector_segments guard!)
                    win.reconstruction_toggle.setChecked(True)
                    _wait_idle(self.app, win)
                    self._set_role(win, '3/0', '运动过孔')
                    _wait_idle(self.app, win)

                    rec = (win.current_frame or {}).get('reconstruction')
                    self.assertIsNotNone(rec)
                    active = [q for q in rec['pieces'] if not q.get('ignored') and not q.get('box_invalid')]
                    self.assertEqual(len(active), 1)

                    # Stage a manual ignore with reconstruction_auto=False -> pending=True
                    self.assertFalse(win.view_settings.reconstruction_auto)
                    ignored_cfg = replace(win.view_settings, reconstruction_ignored=(('5/0', 0),))
                    win.apply_reconstruction_edit(ignored_cfg, '忽略重构')
                    _wait_idle(self.app, win)
                    self.assertTrue(win.reconstruction_pending)

                    # P1-3: Toggling 重构预演 off and back on must preserve staged edits (not silently commit)
                    win.reconstruction_toggle.setChecked(False); _wait_idle(self.app, win)
                    win.reconstruction_toggle.setChecked(True); _wait_idle(self.app, win)
                    self.assertTrue(win.reconstruction_pending)
                    self.assertEqual(win.view_settings.reconstruction_ignored, (('5/0', 0),))

                    # P0-1 & P1-2: reset_partition retires old cache safely without closing an active Reconstructor
                    # SQLite connection in-place, and rebuilds fresh automatic zones.
                    old_rec = win.engine.reconstructor
                    old_db = old_rec.cache
                    win.reset_partition()
                    _wait_idle(self.app, win)
                    self.assertFalse(win.reconstruction_pending)
                    self.assertEqual(win.view_settings.reconstruction_ignored, ())
                    # Old retired Reconstructor must not have been force-closed in-place during reset
                    self.assertIsNot(win.engine.reconstructor, old_rec)
                    self.assertIsNotNone(old_db)
                    rec2 = (win.current_frame or {}).get('reconstruction')
                    self.assertIsNotNone(rec2)
                    active2 = [q for q in rec2['pieces'] if not q.get('ignored') and not q.get('box_invalid')]
                    self.assertEqual(len(active2), 1)

                    # Uncheck 重构预演 -> click 重置划分 must re-check & build automatic zones
                    win.reconstruction_toggle.setChecked(False); _wait_idle(self.app, win)
                    win.reset_partition(); _wait_idle(self.app, win)
                    self.assertTrue(win.reconstruction_toggle.isChecked())
                    rec3 = (win.current_frame or {}).get('reconstruction')
                    self.assertIsNotNone(rec3)
                    self.assertEqual(len([q for q in rec3['pieces'] if not q.get('ignored')]), 1)
                    self.assertEqual(warnings, [])
            finally:
                close_window(self.app, win)


class V148ComputeAndUiSpeedupTests(unittest.TestCase):
    def test_spacing_vectorized_matches_bruteforce_with_custom_net_rules(self):
        # 5 distinct nets on plane '5/0' with overlapping/close/far pairs and custom net separation rules
        shapes = [
            shapely.box(0, 0, 10, 50),      # net N0
            shapely.box(14, 0, 24, 50),     # net N1 (dist 4 from N0)
            shapely.box(27, 0, 37, 50),     # net N2 (dist 3 from N1, dist 17 from N0)
            shapely.box(100, 0, 110, 50),   # net N3 (far: dist 63 from N2, overlaps N4 -> dist 0)
            shapely.box(105, 0, 115, 50),   # net N4 (overlaps N3 -> dist 0)
        ]
        net_keys = [('5/0', f'N{i}') for i in range(5)]
        refnet = {('5/0', i): net_keys[i] for i in range(5)}
        geos = {net_keys[i]: shapes[i] for i in range(5)}
        pieces = [dict(layer='5/0', index=i, route_identity=f'r{i}') for i in range(5)]

        class FakeRules:
            space = 5.0
            def __init__(self):
                self.refnet = refnet
            def geometries(self, out):
                return geos
            def separation(self, a, b):
                if {a[1], b[1]} == {'N0', 'N1'}:
                    return 6.0
                return 5.0

        r = SimpleNamespace(rules=FakeRules(), tol=1e-6)
        spacing(r, {}, pieces)

        # Verify every piece against brute-force pairwise distances
        for i, q in enumerate(pieces):
            key = net_keys[i]
            # Match original spacing() candidate selection: intersects > dwithin(space) > nearest
            hits = [j for j in range(5) if j != i and shapes[i].intersects(shapes[j])]
            cands = hits if hits else [j for j in range(5) if j != i and shapes[i].distance(shapes[j]) <= 5.0 + 1e-12]
            if not cands:
                min_d = min(shapes[i].distance(shapes[j]) for j in range(5) if j != i)
                cands = [j for j in range(5) if j != i and abs(shapes[i].distance(shapes[j]) - min_d) <= 1e-9]
            best_j = min(cands, key=lambda j: (shapes[i].distance(shapes[j]) - r.rules.separation(key, net_keys[j]), j))
            best_d = float(shapes[i].distance(shapes[best_j]))
            self.assertAlmostEqual(q['clearance_um'], best_d, places=6)
            self.assertEqual(q['conflict_net'], net_keys[best_j][1])
            self.assertEqual(q['conflict'], best_d < r.rules.separation(key, net_keys[best_j]) - r.tol)

    def test_route_plan_caches_partition_misses_and_single_cut_half_planes(self):
        with tempfile.TemporaryDirectory() as td:
            gds = _make_sample_gds(Path(td) / 'sample.gds')
            data = read_gds(str(gds))
            roles = {'1/0': '封装边框', '2/0': '芯片边框', '3/0': '运动过孔', '4/0': '固定过孔', '5/0': '固定RDL'}
            case = build_case(data, roles, layer_order=list(data.layers))
            cache = GeometryCache(data)
            eng = PreviewEngine(cache, case, roles, default_motion(roles), Parameters(), None, case['connections'])
            eng.configure_reconstruction(True, ViewSettings())
            f0 = eng.frame(np.zeros((1, 3)))
            pieces = f0['reconstruction']['pieces']
            self.assertEqual(len(pieces), 1)
            plan = pieces[0]['route_plan']
            self.assertIsNotNone(plan)
            # Invalid station beyond cut limits should return None; valid miss inside limits caches None
            lo, hi = plan.cut_limits()
            # Force a miss by requesting impossible overlapping cuts (angles crossing)
            res1 = plan.partition(lo + 5.0, lo + 6.0, (math.radians(40), math.radians(-40)), tight=False)
            self.assertIsNone(res1)
            miss_key = ('partition', float(lo + 5.0), plan.fixed_side(lo + 6.0), (math.radians(40), math.radians(-40)), False)
            self.assertIn(miss_key, plan.cache)
            self.assertIsNone(plan.cache[miss_key])
            # Valid single-cut partition conserves exact source area
            a0, b0 = pieces[0]['interval']
            part = plan.partition(a0, b0, (0.0, 0.0), tight=False)
            self.assertIsNotNone(part)
            total_area = part['A'].area + part['B'].area + part['C'].area
            self.assertAlmostEqual(total_area, plan.source.area, delta=1e-2)
            # P2-4: __getstate__ must strip _cached_side_coords
            self.assertNotIn('_cached_side_coords', plan.__getstate__())

    def test_distance_minor_locator_caches_and_returns_defensive_copy(self):
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        fig = Figure(figsize=(4, 3), dpi=100)
        FigureCanvasAgg(fig)
        ax = fig.add_subplot(111)
        ax.set_xlim(0.0, 100.0)
        loc = DistanceMinorLocator()
        ax.xaxis.set_minor_locator(loc)
        fig.canvas.draw()
        v1 = loc()
        self.assertGreater(len(v1), 0)
        key1 = loc._cache_key
        v2 = loc()
        self.assertEqual(loc._cache_key, key1)
        np.testing.assert_array_equal(v1, v2)
        if isinstance(v2, np.ndarray):
            v2[0] = -9999.0
            v3 = loc()
            self.assertNotEqual(v3[0], -9999.0)
        ax.set_xlim(0.0, 500.0)
        fig.canvas.draw()
        v4 = loc()
        self.assertNotEqual(loc._cache_key, key1)
        self.assertGreater(float(np.max(v4)), 100.0)

    def test_lines_helper_all_geometry_types(self):
        self.assertEqual(_lines(None), [])
        self.assertEqual(_lines(shapely.Point()), [])
        pts = _lines(shapely.Point(3.0, 4.0))
        self.assertEqual(len(pts), 1)
        np.testing.assert_array_equal(pts[0], [[3.0, 4.0], [3.0, 4.0]])
        ls = _lines(shapely.LineString([(0, 0), (10, 5)]))
        self.assertEqual(len(ls), 1)
        np.testing.assert_array_equal(ls[0], [[0.0, 0.0], [10.0, 5.0]])
        mls = _lines(shapely.MultiLineString([[(0, 0), (1, 1)], [(2, 2), (3, 3)]]))
        self.assertEqual(len(mls), 2)
        gc = _lines(shapely.GeometryCollection([shapely.Point(1, 2), shapely.LineString([(0, 0), (4, 0)]), shapely.box(0, 0, 2, 2)]))
        self.assertEqual(len(gc), 2)
        self.assertEqual(_lines(shapely.box(0, 0, 2, 2)), [])

    def test_navigation_live_pan_blits_and_commits_on_release_and_scene_cache_hits(self):
        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory() as td:
            gds = _make_sample_gds(Path(td) / 'sample.gds')
            win = MainWindow(jobs_dir=Path(td) / 'jobs')
            try:
                with patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win.load_gds(str(gds))
                    _wait_idle(app, win)
                    for k, role in [('1/0', '封装边框'), ('2/0', '芯片边框'), ('3/0', '运动过孔'), ('4/0', '固定过孔'), ('5/0', '固定RDL')]:
                        box = win.role_boxes[k]
                        box.setCurrentIndex(box.findText(role))
                    win.reconstruction_toggle.setChecked(True)
                    _wait_idle(app, win)
                    win.canvas.draw()

                    # Test Navigation live pan RGBA blitting
                    xl0 = win.ax.get_xlim()
                    cx = 0.5 * (xl0[0] + xl0[1]); cy = 0.5 * sum(win.ax.get_ylim())
                    anchor = np.asarray(win.ax.transData.transform((cx, cy)))
                    win.canvas.callbacks.process('button_press_event', MouseEvent('button_press_event', win.canvas, anchor[0], anchor[1], button=MouseButton.MIDDLE))
                    self.assertIsNotNone(win.navigation._pan_snapshot)
                    win.canvas.callbacks.process('motion_notify_event', MouseEvent('motion_notify_event', win.canvas, anchor[0] + 40, anchor[1] - 20, button=MouseButton.MIDDLE))
                    # During live blit, xlim stays deferred until release/settle
                    self.assertTrue(win.navigation._pan_blitted)
                    self.assertIsNotNone(win.navigation._pan_pending_limits)
                    self.assertEqual(win.ax.get_xlim(), xl0)
                    # P1-5 & P1-6: pulse() must no-op while panning, and resize invalidates stale pan snapshot
                    overlay = win.reconstruction_overlay
                    with patch.object(win.scene_renderer, 'draw_feedback', side_effect=AssertionError('pulse drew during pan')):
                        overlay.pulse()
                    win.navigation._on_resize()
                    self.assertIsNone(win.navigation._pan_snapshot)
                    self.assertIsNone(win.navigation.drag)

                    # Re-test normal middle-drag pan + release commit
                    xl0 = win.ax.get_xlim()
                    win.canvas.callbacks.process('button_press_event', MouseEvent('button_press_event', win.canvas, anchor[0], anchor[1], button=MouseButton.MIDDLE))
                    win.canvas.callbacks.process('motion_notify_event', MouseEvent('motion_notify_event', win.canvas, anchor[0] + 40, anchor[1] - 20, button=MouseButton.MIDDLE))
                    win.canvas.callbacks.process('button_release_event', MouseEvent('button_release_event', win.canvas, anchor[0] + 40, anchor[1] - 20, button=MouseButton.MIDDLE))
                    self.assertIsNone(win.navigation.drag)
                    self.assertIsNone(win.navigation._pan_snapshot)
                    self.assertFalse(np.allclose(win.ax.get_xlim(), xl0))

                    # Test ReconstructionOverlay bounded scene cache hit & clear
                    f0 = win.engine.frame(np.zeros((1, 3)))
                    f1 = win.engine.frame(np.array([[10.0, -5.0, 0.01]]))
                    win.show_motion_frame(f0)
                    win.show_motion_frame(f1)
                    self.assertGreaterEqual(len(overlay._scene_cache), 2)
                    with patch.object(overlay, 'handle_geometries', side_effect=AssertionError('should hit _scene_cache')):
                        win.show_motion_frame(f0)
                    overlay.hide()
                    self.assertEqual(len(overlay._scene_cache), 0)
                    win.show_motion_frame(f0)
                    self.assertGreaterEqual(len(overlay._scene_cache), 1)
                    overlay.release_artwork()
                    self.assertEqual(len(overlay._scene_cache), 0)
            finally:
                close_window(app, win)


if __name__ == '__main__':
    unittest.main()
