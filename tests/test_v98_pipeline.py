"""Reconstruction phase ordering and equivalent results on reused workers."""
from contextlib import closing
from unittest import TestCase

import numpy as np
import shapely

from die_shift_studio.reconstruction_pipeline import STAGES, stage_progress
from die_shift_studio.reconstruction_workers import PipelineLanes, worker_copy
from test_v59 import two_ended


class PipelineTests(TestCase):
    def test_batched_drc_pairs_use_the_same_pose_and_layer(self):
        from die_shift_studio.current_drc import _nearby_pairs
        nets = [dict(key=(str(i % 3), i), geometry=shapely.box(i, 0, i + 2, 1)) for i in range(420)]
        for space in (0., 1., 5.):
            expected = {(i, j) for i in range(len(nets)) for j in range(i + 1, len(nets))
                        if i % 3 == j % 3 and max(0., j - i - 2) <= space}
            actual = [(a["key"][1], b["key"][1]) for a, b in _nearby_pairs(nets, space)]
            self.assertEqual(len(actual), len(expected))
            self.assertEqual(set(actual), expected)

    def test_short_phases_reach_runtime_log_and_do_not_restart_progress(self):
        from die_shift_studio.gui import Worker
        worker = Worker(None)
        seen = []
        worker.progress.connect(lambda n, text: seen.append((n, text)))
        for number, name in enumerate(STAGES, 1):
            report = stage_progress(worker.update, number)
            report(10)
            report(5, '附加计算开始')
        self.assertEqual([s for _, s in seen], [f'阶段{i}/4 {name}' for i, name in enumerate(STAGES, 1)])
        self.assertEqual([n for n, _ in seen], sorted(n for n, _ in seen))
        events = []
        stage = stage_progress(lambda n, _: events.append(n), 2)
        stage(80)
        stage(40)
        self.assertEqual(events, [45, 45])

    def test_reused_joint_workers_match_independent_continuous_checks(self):
        from die_shift_studio.evaluation_scope import digits_for, focused_catalog
        from die_shift_studio.reconstruction_joint import prepare
        from die_shift_studio.reconstruction_sampling import PoseCheck
        engine, _, _ = two_ended()
        r = engine.reconstructor
        lanes = PipelineLanes(r)
        try:
            grid, indices = focused_catalog(r.model, r.p, scope='focus')
            indices = indices[:3]
            bundles = prepare(r, grid, indices=indices)
            digits = [tuple(digits_for(grid, i)) for i in indices]
            with closing(lanes.joint(grid, bundles, digits, 2, lambda: None)) as stream:
                seen = {q[0] for q in stream}
            self.assertEqual(seen, set(digits))
            processes = lanes.pool.executor
            poses = np.array([[[0., 0., 0.], [0., 0., 0.]],
                              [[14., 5., .031], [-8., -9., -.024]],
                              [[-16., 3., -.007], [4., 13., .009]]])
            copy = worker_copy(r)
            copy.private_geometry = True
            try:
                check = PoseCheck(copy)
                expected = [check.evaluate(i, pose) for i, pose in enumerate(poses)]
            finally:
                copy.close()
            with closing(lanes.samples(enumerate(poses), lambda: None)) as stream:
                actual = sorted(stream, key=lambda q: q[0])
            self.assertIs(lanes.pool.executor, processes)
            self.assertEqual(actual, expected)
        finally:
            lanes.close()
            engine.close()

    def test_graph_reference_retains_exact_copper_across_different_poses(self):
        from types import SimpleNamespace
        from shapely.geometry import LineString, Point, box
        from die_shift_studio.branch_regions import assemble
        from die_shift_studio.reconstruction_route import RoutePlan
        from die_shift_studio.session_cache import EphemeralCache
        from unittest.mock import patch
        from die_shift_studio import branch_regions

        source = box(-20, -12, 220, 12)
        moving = Point(0, 0).buffer(6)
        anchor = box(195, -12, 220, 12)
        plan = RoutePlan('2/0', 0, 0, (0,), source, LineString([(0, 0), (210, 0)]),
                         moving, (anchor,), .001, 3.)
        plan.terminal_vias = ((moving,), (anchor,))
        rows = []
        for name, interval in [('first', (35., 85.)), ('second', (118., 176.))]:
            section = plan.partition(*interval)
            rows.append(dict(layer=plan.layer, index=plan.index, die=0, route_plan=plan, route_identity=name,
                             warning='', via_refs=(('4/0', 0),), interval=interval, moving_nominal=moving,
                             fixed_nominal=anchor, nominal_regions={k: section[k] for k in 'ABC'},
                             moved_cut=section['near'], extra_cut=section['far']))
        solver = SimpleNamespace(tol=.001, _rule_width=15., branch_nominal=EphemeralCache(),
                                 settings=SimpleNamespace(reconstruction_style='c2'),
                                 model=SimpleNamespace(bound=SimpleNamespace(centers=np.array([[0., 0.]]))))
        with patch.object(branch_regions, '_nominal_graph', wraps=branch_regions._nominal_graph) as build:
            for state in (np.array([[4., 9., .01]]), np.array([[11., -5., -.021]])):
                expected = assemble(solver, source, rows, state)
                actual = assemble(solver, source, rows, state, nominal_key='unchanged nominal graph')
                self.assertEqual(len(expected), len(actual))
                for q, r in zip(expected, actual):
                    for region in 'ABC':
                        self.assertTrue(shapely.equals_exact(q['regions'][region], r['regions'][region], 0.))
            self.assertEqual(build.call_count, 3)
