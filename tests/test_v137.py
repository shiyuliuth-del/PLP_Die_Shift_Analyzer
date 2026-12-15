"""Hinge-edge precedence, rigid translation + endpoint bridging, display completeness,
fast yield equivalence, and Windows PyInstaller WinError 5 resilience."""
from dataclasses import replace
import math
from types import SimpleNamespace
from threading import Event
from unittest import TestCase
from unittest.mock import MagicMock, patch

import numpy as np
import shapely

from die_shift_studio.branch_regions import assemble
from die_shift_studio.hinge_edges import actual_runs
from die_shift_studio.preview import rigid_transform
from die_shift_studio.reconstruction import compose_feature
from die_shift_studio.reconstruction_edits import key
from die_shift_studio.settings import ViewSettings
from test_v120_manual_zone import REF, SOURCE, evaluate, fixture
from test_v121_zone_edges import hinged_settings


def _segment_angles(coords):
    xy = np.asarray(coords, float)
    d = np.diff(xy, axis=0)
    lengths = np.linalg.norm(d, axis=1)
    good = lengths > 1e-6
    d = d[good]
    return np.arctan2(d[:, 1], d[:, 0]), lengths[good]


class HingeRigidTranslationTests(TestCase):
    def test_boundary_override_precedes_center_motion_and_unset_neighbor_hinge(self):
        """Two serial hinges sharing a middle cell: an explicit static override on
        one hinge must override BOTH the moving center shape and the second hinge's
        unset duplicate reference to the same physical boundary."""
        # Trace matching fixture via positions (20,0) and (280,0) with a 45-degree step
        # along the bottom boundary in the middle section between two serial hinges.
        source = shapely.Polygon([
            (0, -10), (130, -10), (150, -30), (190, -30), (210, -10), (300, -10),
            (300, 10), (0, 10),
        ])
        base = fixture(True, True, ViewSettings(reconstruction_style='linear'), source)
        try:
            plan = next(e['plan'] for e in base._plans_for_all_poses(None) if e['plan'] is not None)
            ident = key(plan)
        finally:
            base.close()

        # Place two serial hinges along the trace (first at s=65..85 before the step,
        # second at s=205..225 after the step) so the middle cell spans the 45-deg step.
        cfg0 = ViewSettings(
            reconstruction_style='linear',
            reconstruction_intervals=((*ident, 65., 85.),),
            reconstruction_angles=((*ident, 0, 3 * math.pi / 4), (*ident, 1, math.pi / 4)),
            reconstruction_added=((*REF, 240., 0., 'second', ident[-1]),),
        )
        r0 = fixture(True, True, cfg0, source)
        try:
            z0 = evaluate(r0)
            second = next(q for q in z0['pieces'] if q.get('hinge') is None)
            ident2 = key(second['route_plan'])
            s_target = second['route_plan'].route.project(shapely.Point(240., 0.))
        finally:
            r0.close()

        # Make the second cut also hinged
        cfg_two = replace(
            cfg0,
            reconstruction_intervals=(*cfg0.reconstruction_intervals, (*ident2, s_target - 10., s_target + 10.)),
            reconstruction_angles=(*cfg0.reconstruction_angles, (*ident2, 0, 3 * math.pi / 4), (*ident2, 1, math.pi / 4)),
        )
        r_probe = fixture(True, True, cfg_two, source)
        try:
            z1 = evaluate(r_probe)
            hinged = [q for q in z1['pieces'] if q.get('hinge') is not None]
            self.assertEqual(len(hinged), 2)
            # Find the shared non-shared_run top and bottom boundaries of the middle cell
            h1 = min(hinged, key=lambda q: q['hinge'].x)
            mid_edges = [e for e in h1['hinge_edges'] if not e.get('shared_run')]
            self.assertEqual(len(mid_edges), 2)
            # Pick tip=1 (top boundary of middle cell) -> set to static;
            # Pick tip=0 (bottom stepped boundary of middle cell) -> set to die:0;
            # Leave hinge 2's edges unset AND set middle cell center shape to die:0!
            e_top = next(e for e in mid_edges if e['tip'] == 1)
            e_bot = next(e for e in mid_edges if e['tip'] == 0)
            mid_block = next(b for b in z1['between_blocks'] if not b.get('locked'))
        finally:
            r_probe.close()

        cfg_final = replace(
            cfg_two,
            reconstruction_between_overrides=((*mid_block['id'], 'die:0'),),
            reconstruction_hinge_edge_overrides=((*e_top['id'], 'static'), (*e_bot['id'], 'die:0')),
        )
        r = fixture(True, True, cfg_final, source)
        self.addCleanup(r.close)

        for pose in (np.array([[22., -18., 0.035]]), np.array([[-24., 16., -0.04]])):
            with self.subTest(pose=pose.tolist()):
                f = evaluate(r, pose)
                copper = f['replacements']['2/0'][0]['geometry']
                self.assertTrue(copper.is_valid and copper.geom_type == 'Polygon' and not copper.interiors)
                # Static top boundary MUST remain 100% static (not overwritten by die:0 center or hinge 2)
                self.assertLess(e_top['nominal'].difference(copper.boundary.buffer(0.005)).length, 0.005)
                # Moving bottom stepped boundary MUST preserve its exact rigid shape & internal angles
                center = r.model.bound.centers[0]
                expected_bot = rigid_transform(np.asarray(e_bot['nominal'].coords), center, pose[0])
                # Check the interior stepped segments preserve exact rigid shape & internal angles
                inner_rigid = shapely.LineString(expected_bot[2:-1])
                self.assertLess(inner_rigid.difference(copper.boundary.buffer(0.005)).length, 0.005)
                # All hinge edges must be complete (4 per hinge) and lie on copper boundary
                for q in f['pieces']:
                    if q.get('hinge') is None:
                        continue
                    self.assertEqual(len(q['hinge_edges']), 4)
                    for e in q['hinge_edges']:
                        self.assertLess(e['geometry'].difference(copper.boundary.buffer(0.005)).length, 0.005)

    def test_moved_hinge_edge_preserves_shape_and_angles_without_distortion(self):
        """A multi-segment angled boundary starting at a hinge pin moves rigidly
        without skewing its segments; only the pin end gets a straight bridge/trim."""
        source = shapely.Polygon([
            (0, -10), (105, -10), (145, -10), (175, -40), (250, -40), (300, -10),
            (300, 10), (0, 10),
        ])
        base = fixture(True, True, ViewSettings(reconstruction_style='linear'), source)
        try:
            plan = next(e['plan'] for e in base._plans_for_all_poses(None) if e['plan'] is not None)
            ident = key(plan)
        finally:
            base.close()

        cfg = ViewSettings(
            reconstruction_style='linear',
            reconstruction_intervals=((*ident, 95., 115.),),
            reconstruction_angles=((*ident, 0, 3 * math.pi / 4), (*ident, 1, math.pi / 4)),
            reconstruction_hinge_edge_overrides=((*ident, 1, 0, 'die:0'), (*ident, 1, 1, 'static')),
        )
        r = fixture(True, True, cfg, source)
        self.addCleanup(r.close)

        pose = np.array([[18., -12., 0.03]])
        f = evaluate(r, pose)
        q, = f['pieces']
        copper = f['replacements']['2/0'][0]['geometry']
        self.assertTrue(q['valid'] and copper.is_valid and copper.geom_type == 'Polygon')
        e10 = next(e for e in q['hinge_edges'] if e['id'][-2:] == (1, 0))
        e11 = next(e for e in q['hinge_edges'] if e['id'][-2:] == (1, 1))
        # Static top edge stayed completely static
        s0, s1 = np.asarray(e11['nominal'].coords)[:2]
        self.assertLess(shapely.LineString((s0, 0.5 * (s0 + s1))).difference(copper.boundary.buffer(0.005)).length, 0.005)
        # Moving bottom angled segment (145,-10)->(175,-40)->(250,-40) moved rigidly without skew
        center = r.model.bound.centers[0]
        angled_nom = np.array([[145., -10.], [175., -40.], [250., -40.]])
        angled_rigid = shapely.LineString(rigid_transform(angled_nom, center, pose[0]))
        self.assertLess(angled_rigid.difference(copper.boundary.buffer(0.005)).length, 0.005)
        # Edge geometry itself starts at pin and lies completely on copper boundary
        self.assertLess(shapely.Point(e10['geometry'].coords[0]).distance(q['hinge']), 0.002)
        self.assertLess(e10['geometry'].difference(copper.boundary.buffer(0.005)).length, 0.005)

    def test_actual_runs_never_truncates_or_jumps_across_narrow_trace(self):
        """actual_runs preserves full boundary on narrow traces and never drops edges."""
        # Narrow 6-um trace where opposite wall is within edge['radius']
        copper = shapely.Polygon([
            (0, 0), (100, 0), (100, 6), (0, 6),
        ])
        expected = shapely.LineString([(0, 0), (100, 0)])
        edge = dict(id=('2/0', 0, 0), radius=15., geometry=expected, mode='static')
        res, = actual_runs((edge,), copper, 0.001)
        self.assertAlmostEqual(res['geometry'].length, 100., delta=0.01)
        self.assertTrue(copper.boundary.buffer(0.002).covers(res['geometry']))
        # Even if locally bumped out, bidirectional matching picks the true wall, not the opposite wall
        repaired = shapely.Polygon([
            (0, 0), (40, 0), (45, -3), (55, -3), (60, 0), (100, 0), (100, 6), (0, 6),
        ])
        res2, = actual_runs((edge,), repaired, 0.001)
        self.assertGreater(res2['geometry'].length, 100.)
        self.assertLess(res2['geometry'].length, 115.)
        self.assertTrue(repaired.boundary.buffer(0.002).covers(res2['geometry']))


class FastYieldEquivalenceTests(TestCase):
    def test_statistics_only_fast_warp_matches_full_copper_bit_exact(self):
        r = fixture(True, True, ViewSettings(reconstruction_style='linear'))
        self.addCleanup(r.close)
        for pose in (np.array([[4., 3., 0.015]]), np.array([[-5., -2., -0.02]])):
            fast = r.frame(pose, targets={REF}, diagnostics=False, statistics_only=True)
            full = r.frame(pose, targets={REF}, diagnostics=False, statistics_only=False)
            self.assertEqual(fast['hard_failures'], full['hard_failures'])
            g_fast = fast['replacements']['2/0'][0]['geometry']
            g_full = full['replacements']['2/0'][0]['geometry']
            self.assertTrue(g_fast.equals_exact(g_full, 1e-9))


class WindowsFreezeSupportAndWorkerTests(TestCase):
    def test_process_lanes_close_waits_cleanly_without_forced_terminate_when_idle(self):
        from die_shift_studio.reconstruction_workers import _ProcessLanes

        lanes = _ProcessLanes(lambda *_: None, lambda x, f: x, (), 2)
        child = MagicMock()
        child.is_alive.return_value = True
        executor = MagicMock()
        executor._processes = {1: child}
        lanes.executor = executor
        lanes.stop = Event()
        lanes.pending = {}
        lanes.close()
        executor.terminate_workers.assert_not_called()
        child.terminate.assert_not_called()
        executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)

    def test_run_background_falls_back_inprocess_on_permission_error(self):
        from die_shift_studio import reconstruction_workers as rw

        logs = []
        sentinel = {'yield': {'value': 1.0}, 'evidence': {}}
        fake_proc = MagicMock()
        fake_proc.pid = None
        fake_proc.start.side_effect = PermissionError(13, 'Access is denied', None, 5)
        fake_ctx = MagicMock()
        fake_ctx.Pipe.return_value = (MagicMock(), MagicMock())
        fake_ctx.Event.return_value = Event()
        fake_ctx.Process.return_value = fake_proc
        with patch.object(rw.multiprocessing, 'get_context', return_value=fake_ctx), \
             patch.object(rw, '_run_background_inprocess', return_value=sentinel) as fallback:
            out = rw.run_background(tuple(range(13)), Event(), lambda _: None, logs.append)
        self.assertIs(out, sentinel)
        fallback.assert_called_once()
        self.assertTrue(any('回退' in m for m in logs))

    def test_main_freeze_support_exits_quietly_on_winerror5_for_fork_child(self):
        import runpy
        from pathlib import Path

        main_path = str(Path(__file__).resolve().parents[1] / 'main.py')
        with patch('multiprocessing.freeze_support', side_effect=PermissionError(13, 'Access denied', None, 5)), \
             patch('sys.argv', ['Die_Shift_Analyze.exe', '--multiprocessing-fork', 'parent_pid=123', 'pipe_handle=456']):
            with self.assertRaises(SystemExit) as ctx:
                runpy.run_path(main_path, run_name='__main__')
            self.assertEqual(ctx.exception.code, 0)
