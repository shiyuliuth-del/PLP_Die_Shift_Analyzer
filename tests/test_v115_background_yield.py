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
