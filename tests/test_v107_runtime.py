"""Regression checks for V107 DRC consistency and responsive native work."""
from dataclasses import replace
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import patch

import numpy as np
import shapely

from die_shift_studio.current_drc import locations
from die_shift_studio.drc_waivers import figure_refs, waivable
from test_v59 import two_ended


class RuntimeTests(TestCase):
    def test_coincident_witnesses_keep_distinct_sources_and_protect_actual_shorts(self):
        geometry = shapely.box(0, 0, 3, 3)
        first = dict(kind='异网短接 / 线距不足', layer='5/0', nets=(1, 2),
                     refs=(('5/0', 0), ('5/0', 1)), geometry=geometry,
                     _measurement_pair=(geometry, shapely.box(2, 2, 5, 5)))
        second = dict(first, nets=(1, 3), refs=(('5/0', 0), ('5/0', 2)),
                      _measurement_pair=(geometry, shapely.box(5, 0, 7, 3)))
        rows = locations([first, second, first], measure=False)
        self.assertEqual(len(rows), 2)
        actual = {row['refs']: row for row in rows}
        self.assertFalse(waivable(actual[first['refs']]))
        self.assertEqual(figure_refs(actual[first['refs']]), ())
        self.assertTrue(waivable(actual[second['refs']]))
        self.assertEqual(figure_refs(actual[second['refs']]), second['refs'])
        self.assertFalse(waivable(dict(rows[0], kind='进入禁布区')))

    def test_interaction_pauses_are_throttled_and_cancel_remains_immediate(self):
        from die_shift_studio import resources
        cancelled = Event()
        first, second = object(), object()
        resources.set_ui_interaction(True, first)
        resources.set_ui_interaction(True, second)
        resources.set_ui_interaction(False, first)

        def check():
            with resources.cancellation_scope(cancelled):
                for _ in range(500):
                    resources.cancel_check()
                cancelled.set()
                try:
                    resources.cancel_check()
                except InterruptedError:
                    cancelled_cleanly.set()

        cancelled_cleanly = Event()
        try:
            with patch.object(resources, 'monotonic', return_value=1.), patch.object(resources, 'sleep') as sleeps:
                thread = Thread(target=check)
                thread.start()
                thread.join(3.)
                self.assertFalse(thread.is_alive())
                self.assertTrue(cancelled_cleanly.is_set())
                sleeps.assert_called_once_with(.001)
        finally:
            resources.set_ui_interaction(False)

    def test_figure_leave_releases_middle_pan_without_a_button_field(self):
        from types import SimpleNamespace
        from die_shift_studio.navigation import Navigation
        from die_shift_studio import resources
        navigation=Navigation.__new__(Navigation)
        navigation.zoom=navigation.rubber=navigation.background=None
        navigation.drag=object()
        navigation.canvas=SimpleNamespace(toolbar=None)
        resources.set_ui_interaction(True,navigation)
        try:
            navigation.release(SimpleNamespace(name='figure_leave_event'))
            self.assertIsNone(navigation.drag)
            self.assertFalse(resources._ui_active.is_set())
        finally:
            resources.set_ui_interaction(False,navigation)

    def test_cut_rule_is_shared_by_current_preview_and_discrete_scene(self):
        from die_shift_studio.drc_cuts import EDGE_KIND
        from die_shift_studio.reconstruction_joint import prepare, scene, failure_refs
        from die_shift_studio.statistics import ExtremeCatalog
        engine, cfg, _ = two_ended()
        try:
            cfg = replace(cfg, drc_checks=('cut',), drc_cut_edge_um=1000., drc_cut_bridge_um=0.)
            engine.configure_reconstruction(True, cfg)
            engine.configure_drc(True, cfg)
            r = engine.reconstructor
            grid = ExtremeCatalog(r.model.case, r.p)
            bundles = prepare(r, grid, indices=(-1,))
            states, joint = scene(r, grid, bundles, (0, 0))
            shown = engine.frame(states)
            self.assertTrue(any(q['kind']==EDGE_KIND for q in shown['drc']))
            self.assertEqual({q['kind'] for q in joint['violations']}, {EDGE_KIND})
            self.assertEqual(failure_refs(r, joint), {('2/0', 0)})
            self.assertTrue(any(EDGE_KIND in p.get('problem_reasons',()) for p in shown['reconstruction']['pieces']))
            off = replace(cfg, drc_cut_edge_um=0.)
            engine.configure_reconstruction(True, off)
            engine.configure_drc(True, off)
            clear = engine.frame(np.zeros((2,3)))
            self.assertFalse(clear['drc'])
            self.assertFalse(clear['reconstruction']['violations'])
        finally:
            engine.close()

    def test_original_only_rule_does_not_fail_a_corrected_pose(self):
        from die_shift_studio.reconstruction_events import scene_failure
        old = dict(kind='线宽不足', phase='original')
        piece = dict(layer='5/0', index=0, die=0, rule_witnesses=(old,))
        self.assertFalse(scene_failure(dict(pieces=[piece])))
        row = dict(old, phase='current')
        self.assertTrue(scene_failure(dict(pieces=[dict(piece, rule_witnesses=(row,))])))

    def test_native_encoding_is_bounded_without_changing_coordinates(self):
        from die_shift_studio import native_backend
        from die_shift_studio.session_cache import EphemeralCache
        cache = EphemeralCache(budget=4096, max_entries=2048)
        with patch.object(native_backend, '_packed_cache', cache):
            first = shapely.box(0,0,10,10).wkb
            item = native_backend.packed(first, .001)
            self.assertIs(native_backend.packed(first, .001), item)
            for i in range(20):
                native_backend.packed(shapely.box(i,0,i+9,1).wkb, .001)
            self.assertLessEqual(cache.used, 4096)
            self.assertEqual(native_backend.packed(first, .001), item)
