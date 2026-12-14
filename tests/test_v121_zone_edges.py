"""Regression cases for boxed branches, independent hinge controls and repeated edits."""
from dataclasses import asdict, replace
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np
import shapely
from shapely.affinity import rotate

from die_shift_studio.reconstruction_edits import key, toggle_via_crossing
from die_shift_studio.settings import ViewSettings
from test_v120_manual_zone import REF, SHIFT, SOURCE, evaluate, fixture


def box_settings(polygon, **values):
    return ViewSettings(reconstruction_angle_boxes=(('2/0', tuple(polygon.exterior.coords)[:-1]),), **values)


def hinged_settings():
    settings = ViewSettings(reconstruction_style='linear')
    original = fixture(True, True, settings)
    try:
        plan = next(e['plan'] for e in original._plans_for_all_poses(None) if e['plan'] is not None)
        identity = key(plan)
    finally:
        original.close()
    return identity, replace(settings, reconstruction_intervals=((*identity, 95., 115.),),
                             reconstruction_angles=((*identity, 0, 3*math.pi/4), (*identity, 1, math.pi/4)))


class ZoneEdgeTests(TestCase):
    def solver(self, *args):
        reconstructor = fixture(*args)
        self.addCleanup(reconstructor.close)
        return reconstructor

    def test_box_keeps_selected_copper_and_angle_without_two_via_sides(self):
        selected = rotate(shapely.box(100, -34, 165, 34), 21, origin=(133., 0.))
        for moving, fixed in ((False, False), (True, False), (False, True)):
            with self.subTest(moving=moving, fixed=fixed):
                r = self.solver(moving, fixed, box_settings(selected))
                zone, = evaluate(r)['pieces']
                self.assertLess(zone['nominal_regions']['A'].symmetric_difference(SOURCE.intersection(selected)).area, .001)
                self.assertGreater(abs(zone['boundary_angles'][0]), math.radians(15))
                self.assertFalse(evaluate(r, SHIFT)['hard_failures'])
        source = SOURCE.union(shapely.box(125, 0, 155, 130))
        selected = rotate(shapely.box(115, 50, 165, 85), -20, origin=(140., 67.5))
        r = self.solver(True, True, box_settings(selected), source)
        posed = evaluate(r, SHIFT)
        wanted = source.intersection(selected)
        self.assertTrue(any(q['nominal_regions']['A'].symmetric_difference(wanted).area < .001 for q in posed['pieces']))
        self.assertTrue(any(b['nominal'].covers(shapely.Point(140, 115)) for b in posed['between_blocks']))
        self.assertFalse(posed['hard_failures'])

    def test_box_past_both_vias_auto_unlocks_and_both_limits_can_be_restored(self):
        from die_shift_studio.reconstruction_overlay import FREE_CUT_COLOR
        from die_shift_studio.reconstruction_zones import live_serial

        rectangle = shapely.box(16, -25, 285, 25)
        config = box_settings(rectangle)
        r = self.solver(True, True, config)
        zone, = evaluate(r)['pieces']
        self.assertEqual(FREE_CUT_COLOR, '#29985a')
        self.assertEqual(tuple(zone['route_plan'].crosses_vias(i) for i in (0, 1)), (True, True))
        self.assertLess(zone['nominal_regions']['A'].symmetric_difference(SOURCE.intersection(rectangle)).area, .001)
        restored = toggle_via_crossing(config, zone, None)
        self.assertIsNotNone(restored)
        self.assertEqual(tuple(row[-1] for row in restored.reconstruction_via_crossing_overrides), (False, False))
        limited, = evaluate(self.solver(True, True, restored))['pieces']
        self.assertEqual(tuple(limited['route_plan'].crosses_vias(i) for i in (0, 1)), (False, False))
        unrestricted = toggle_via_crossing(restored, limited, None)
        free, = evaluate(self.solver(True, True, unrestricted))['pieces']
        self.assertEqual(tuple(free['route_plan'].crosses_vias(i) for i in (0, 1)), (True, True))

        _, hinged = hinged_settings()
        r = self.solver(True, True, hinged)
        frame = evaluate(r, SHIFT)
        hinge, = frame['pieces']
        changed = toggle_via_crossing(hinged, hinge, None)
        old = dict(states=SHIFT, reconstruction=frame)
        uncapped, = live_serial(r, changed, old, REF, draft=True)['reconstruction']['pieces']
        self.assertEqual(tuple(uncapped['route_plan'].crosses_vias(i) for i in (0, 1)), (True, True))
        self.assertEqual(hinge['interval'], uncapped['interval'])

    def test_four_edge_policies_drive_preview_copper_and_keep_pin(self):
        identity, config = hinged_settings()
        previous = evaluate(self.solver(True, True, config), SHIFT)
        overrides = ((*identity, 1, 1, 'die:0'), (*identity, 0, 1, 'static'))
        configured = ViewSettings.from_dict(json.loads(json.dumps(asdict(replace(
            config, reconstruction_hinge_edge_overrides=overrides)))))
        self.assertEqual(set(configured.reconstruction_hinge_edge_overrides), set(overrides))
        r = self.solver(True, True, configured)
        actual = evaluate(r, SHIFT)
        zone, = actual['pieces']
        edges = {row['id'][-2:]: row for row in zone['hinge_edges']}
        self.assertEqual(set(edges), {(0, 0), (0, 1), (1, 0), (1, 1)})
        self.assertLess(shapely.Point(edges[0, 1]['nominal'].coords[0]).distance(edges[0, 1]['geometry']), .002)
        self.assertGreater(edges[1, 1]['geometry'].interpolate(.18,normalized=True).y, 13.)
        for i in (0, 1):
            self.assertLess(edges[i, 0]['geometry'].distance(edges[i, 0]['pin']), .001)
        before = previous['replacements']['2/0'][0]['geometry']
        after = actual['replacements']['2/0'][0]['geometry']
        self.assertGreater(before.symmetric_difference(after).area, 5.)
        self.assertEqual(after.geom_type, 'Polygon')
        self.assertFalse(actual['hard_failures'])
        inward = evaluate(r, -SHIFT)
        self.assertFalse(inward['hard_failures'])
        line = next(e['geometry'] for e in inward['pieces'][0]['hinge_edges'] if e['id'][-2:] == (1, 1))
        midpoint = line.interpolate(.18, normalized=True)
        self.assertLess(midpoint.y, 8.)
        self.assertLess(inward['replacements']['2/0'][0]['geometry'].boundary.distance(midpoint), .002)

    def test_qt_click_can_select_each_edge_and_context_targets_only_one(self):
        from die_shift_studio.gui import MainWindow, W
        from die_shift_studio.shape_menu import show_shape_menu
        from qt_shutdown import close_window

        app = W.QApplication.instance() or W.QApplication([])
        with TemporaryDirectory() as folder:
            window = MainWindow(jobs_dir=Path(folder) / 'Jobs')
            try:
                option = window.setting_fields['reconstruction_align_drag']
                self.assertTrue(option.isChecked())
                for key in ("reconstruction_align_capture_px","reconstruction_align_neighbor_px"):
                    self.assertTrue(window.setting_fields[key].isEnabled())
                option.click()
                self.assertFalse(window.view_settings.reconstruction_align_drag)
                _, config = hinged_settings()
                r = self.solver(True, True, config)
                result = evaluate(r, SHIFT)
                window.data = r.model.data
                window.case = dict(dies=(object(),), board=shapely.box(0, -40, 300, 40))
                window.view_settings = config
                window.ax.set_xlim(0, 300)
                window.ax.set_ylim(-40, 40)
                window.view_bounds = (0, -40, 300, 40)
                window.current_frame = dict(states=SHIFT, reconstruction=result,
                                            rotation_centers=r.model.bound.centers)
                toggle = window.reconstruction_toggle
                previous = toggle.blockSignals(True)
                toggle.setChecked(True)
                toggle.blockSignals(previous)
                window.visible_boxes['2/0'] = W.QCheckBox(checked=True)
                overlay = window.reconstruction_overlay
                overlay.draw()
                self.assertEqual(len(overlay.edge_views), 4)
                for edge in overlay.edge_views.values():
                    point = tuple(edge['geometry'].interpolate(.18, normalized=True).coords[0])
                    with patch.object(window.scene_renderer, 'draw_selection') as paint:
                        window.selection.click(point, window.ax.transData.transform(point))
                    self.assertEqual(overlay.selected_edge, edge['id'])
                    self.assertIn(overlay.edge_selected, paint.call_args.args[0])
                from matplotlib.backend_bases import MouseEvent
                event = MouseEvent('motion_notify_event',window.canvas,*window.ax.transData.transform(point))
                with patch.object(window.scene_renderer,'draw_feedback') as feedback:
                    window.cut_drag.move(event)
                self.assertEqual(overlay.hover_key,('hinge',edge['id']))
                self.assertTrue(overlay.pulse_timer.isActive())
                feedback.assert_called_once()
                with patch('die_shift_studio.shape_menu._popup') as popup, \
                        patch.object(window, 'apply_reconstruction_edit') as apply, \
                        patch.object(window, 'render_scene'):
                    show_shape_menu(window, None, point)
                    menu = popup.call_args.args[2]
                    special, = [action.menu() for action in menu.actions() if action.menu() is not None]
                    self.assertEqual([action.text() for action in special.actions()],
                                     ['跟随幅度大的一侧','跟随幅度小的一侧','两侧平均'])
                    next(action for action in menu.actions() if action.text() == '静止不动').trigger()
                    changed = apply.call_args.args[0]
                    self.assertEqual(changed.reconstruction_hinge_edge_overrides, ((*edge['id'], 'static'),))
            finally:
                window.data = window.case = window.current_frame = None
                close_window(app, window)

    def test_drag_alignment_snaps_octants_and_endpoints_then_releases(self):
        from die_shift_studio.reconstruction_route import RoutePlan
        from die_shift_studio.reconstruction_snap import AlignmentGuides

        track = shapely.box(0, -10, 160, 10)
        route = RoutePlan('2/0',0,0,(),track,shapely.LineString([(0,0),(160,0)]),
                          shapely.Polygon(),(),.001,0.)
        pose = np.zeros(3)
        center = np.zeros(2)
        def guides(points, *, exclude=False):
            peer = {}
            return AlignmentGuides([(peer, 'extra', shapely.LineString(points))],
                                   {id(peer)} if exclude else set())
        vertical = guides([(101.7,18),(101.7,35)])
        self.assertAlmostEqual(vertical.station(route,100.,lambda _:0.,center,pose,1.),101.7)
        self.assertEqual(vertical.station(route,97.,lambda _:0.,center,pose,1.),97.)
        self.assertEqual(vertical.station(route,120.,lambda _:0.,center,pose,1.),120.)
        diagonal = guides([(91.2,30),(105.2,44)])
        self.assertAlmostEqual(diagonal.station(route,60.,lambda _:-math.pi/4,center,pose,1.),61.2)
        extension = guides([(91,22),(101,32)])
        self.assertAlmostEqual(extension.station(route,80.,lambda _:0.,center,pose,1.),79.)
        self.assertEqual(extension.station(route,84.,lambda _:0.,center,pose,1.),84.)
        excluded = guides([(101.7,18),(101.7,35)],exclude=True)
        self.assertEqual(excluded.station(route,100.,lambda _:0.,center,pose,1.),100.)

    def test_many_zones_remain_connected_through_repeated_local_edits(self):
        from die_shift_studio.reconstruction_zones import live_serial

        boxes = tuple(('2/0', tuple(shapely.box(x, -18, x+6, 18).exterior.coords)[:-1])
                      for x in range(40, 260, 12))
        config = ViewSettings(reconstruction_style='linear', reconstruction_angle_boxes=boxes)
        r = self.solver(True, True, config)
        frame = evaluate(r, SHIFT)
        self.assertEqual(len(frame['pieces']), len(boxes))
        self.assertFalse(frame['hard_failures'])
        reference = frame['replacements']['2/0'][0]['geometry']
        old = dict(states=SHIFT, reconstruction=frame)
        zone = sorted(frame['pieces'], key=lambda q: q['interval'])[len(boxes)//2]
        plan = zone['route_plan']
        a, b = zone['interval']
        for offset in (.5, -.5, 1., 0., .75, -.75, .25, 0.):
            cfg = replace(config, reconstruction_intervals=((*key(plan), a+offset, b),))
            updated = live_serial(r, cfg, old, REF, draft=False)['reconstruction']
            self.assertFalse(updated['hard_failures'])
            self.assertEqual(len(updated['pieces']), len(boxes))
            copper, = updated['replacements']['2/0']
            self.assertTrue(shapely.is_valid(copper['geometry']))
            self.assertEqual(copper['geometry'].geom_type, 'Polygon')
        self.assertLess(reference.symmetric_difference(copper['geometry']).area, 1.)
