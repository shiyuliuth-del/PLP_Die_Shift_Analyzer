"""Reconstruction yield works through a spawned process at the smallest budget."""
from dataclasses import replace
from threading import Event
from unittest import TestCase

from die_shift_studio.reconstruction_tail import probability_text
from die_shift_studio.reconstruction_workers import run_background
from test_v114_branch_and_yield import _loop_plane_engine


class BackgroundYieldTests(TestCase):
    def test_one_worker_results_and_cancel(self):
        engine, data, case = _loop_plane_engine()
        self.addCleanup(engine.close)
        p = replace(engine.p, single_bound_x_um=0., single_bound_y_um=0., bound_angle_deg=0.)
        model = engine.contact
        args=(data, case, model.roles, model.connections.order, model.cache, p,
              engine.reconstructor.settings, None, 6., 1.9731752900753984e-9, 1, 1, 2048)
        cancelled=Event()
        partial=[]
        messages=[]
        value=run_background(args, cancelled, partial.append, messages.append)
        self.assertEqual(value['yield']['total'], 1)
        self.assertIsNotNone(value['yield']['value'])
        self.assertEqual(value['evidence']['package_states'], 1)
        self.assertEqual(len(partial), 1)
        self.assertTrue(any(message.startswith('阶段4/4') for message in messages))
        with self.assertRaises(InterruptedError):
            run_background(args, cancelled, partial.append, lambda _:cancelled.set())

    def test_filtered_probabilities_use_percentage_placeholder(self):
        for probability in (None, dict(estimate=1e-10,upper=1e-9,threshold=1e-8),
                            dict(estimate=1e-8,upper=1e-7,threshold=1e-8,precision_pending=True)):
            self.assertEqual(probability_text(probability,3,level_filter=True),'--%')
        self.assertEqual(probability_text(dict(estimate=.03,upper=.04,threshold=1e-8),2,level_filter=True),'3.00%')


class RigidFringeTests(TestCase):
    def test_batch_assignment_keeps_sequential_nearest_side_and_ties(self):
        from shapely import box, union_all
        from die_shift_studio.topology_routing import _attach_rigid_fringe

        fixed, moving = box(0, 0, 1, 1), box(10, 0, 11, 1)
        # Earlier fragments can change which original side is nearest. Test
        # both orders as well as the tie between the two original sides.
        fragments = [box(x, 0, x+.4, .04) for x in (3, 5.3, 6.7, 8.3, 5.8, 5.9)]
        for fringe in (fragments, list(reversed(fragments))):
            left, right = fixed, moving
            for fragment in fringe:
                if left.distance(fragment) <= right.distance(fragment):
                    left=left.union(fragment)
                else:
                    right=right.union(fragment)
            actual_left,actual_right=_attach_rigid_fringe(fixed,moving,fringe,union_all)
            self.assertTrue(actual_left.equals(left))
            self.assertTrue(actual_right.equals(right))
