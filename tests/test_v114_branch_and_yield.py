"""Regression tests for V114: hole-bounded loop branch zones and yield monotonicity."""
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

import numpy as np
import shapely
from shapely.geometry import Point, box

from die_shift_studio.contact import ContactModel
from die_shift_studio.core import Parameters, build_case, read_gds
from die_shift_studio.fast_preview import GeometryCache
from die_shift_studio.gds_merge import restore_project_geometry
from die_shift_studio.ignored_motion import complex_mode
from die_shift_studio.project import normalize_project
from die_shift_studio.reconstruction import Reconstructor
from die_shift_studio.reconstruction_edits import change_zone
from die_shift_studio.reconstruction_enclosure import enclosure_certificate
from die_shift_studio.reconstruction_route import split_blades
from die_shift_studio.settings import ViewSettings


def _loop_plane_engine(settings=None, params=None):
    """Build a synthetic holed ground plane with two arms around an interior hole."""
    from die_shift_studio.core import GDSData
    from die_shift_studio.fast_preview import PreviewEngine
    from die_shift_studio.gds_merge import merge_import

    # Large plane with one big interior hole and two fixed-via tabs sticking out
    # (mirroring XJ88 ('5/0', 46)): moving vias near top-left corner of the hole,
    # connected to fixed tabs via a 30 um top arm (y in [170, 200]) and an 80 um
    # left arm (x in [0, 80]).
    top_bar = box(0, 170, 500, 200)
    left_bar = box(0, -340, 80, 200)
    right_bar = box(420, -250, 500, 200).union(box(490, -40, 580, 40))
    bottom_bar = box(0, -250, 500, -180)
    shapes = {
        '127/0': [box(-300, -500, 800, 450)],
        '128/0': [box(-100, 50, 160, 240)],
        '3/0': [Point(40, 175).buffer(16), Point(110, 185).buffer(16)],
        '4/0': [Point(40, 175).buffer(8), Point(110, 185).buffer(8)],
        '5/0': [top_bar, left_bar, right_bar, bottom_bar],
        '6/0': [Point(540, 0).buffer(10), Point(40, -310).buffer(10)],
    }
    p = params or Parameters(
        single_bound_x_um=10.0,
        single_bound_y_um=10.0,
        multi_bound_x_um=10.0,
        multi_bound_y_um=10.0,
        bound_angle_deg=0.5,
        line_width_um=10.0,
        line_space_um=10.0,
        annulus_um=5.0,
        package_clearance_um=10.0,
        target_nsigma=0,
    )
    cfg = settings or ViewSettings(reconstruction_box_mode='aligned')
    roles = dict(zip(shapes, ('封装边框', '芯片边框', '运动RDL', '运动过孔', '固定RDL', '固定过孔')))
    layers = {k: [np.asarray(g.exterior.coords) for g in v] for k, v in shapes.items()}
    d = merge_import(GDSData('v114_loop.gds', 'v114-loop-plane', 'TOP', ['TOP'], .001, layers, roles))
    c = build_case(d, roles, layer_order=['6/0', '5/0', '4/0', '3/0'])
    e = PreviewEngine(GeometryCache(d), c, roles, {}, p, None, c['connections'])
    e.configure_reconstruction(True, cfg)
    return e, d, c


class V114BranchAndYieldTests(TestCase):
    def test_split_blades_handles_hole_bounded_loop_and_untouched_second_hole(self):
        outer = box(0, -250, 500, 220)
        hole1 = box(80, -180, 420, 160)
        hole2 = box(10, -240, 30, -220)  # untouched second hole inside remainder
        poly = outer.difference(hole1).difference(hole2)
        b1 = shapely.LineString([(220, 150), (220, 230)])
        b2 = shapely.LineString([(280, 150), (280, 230)])
        b3 = shapely.LineString([(-10, -30), (90, -30)])
        b4 = shapely.LineString([(-10, 30), (90, 30)])

        two = split_blades(poly, (b1, b2), 1e-3)
        self.assertEqual(len(two), 2)
        self.assertAlmostEqual(sum(g.area for g in two), poly.area, places=4)
        self.assertTrue(any(len(g.interiors) == 1 for g in two))

        four = split_blades(poly, (b1, b2, b3, b4), 1e-3)
        self.assertEqual(len(four), 4)
        self.assertAlmostEqual(sum(g.area for g in four), poly.area, places=4)
        self.assertTrue(any(len(g.interiors) == 1 for g in four))

    def test_hole_loop_branch_supports_right_click_add_and_box_select(self):
        ref = ('5/0', 0)
        p_top = (250.0, 185.0)
        p_left = (40.0, 0.0)
        pt_top, pt_left = Point(p_top), Point(p_left)
        zero = np.zeros((1, 3))
        shift = np.array([[4.0, -3.0, 0.002]])

        # 1. Right-click sequential add on an ignored holed loop plane
        cfg_ign = ViewSettings(reconstruction_ignored=(ref,))
        engine, _, _ = _loop_plane_engine(cfg_ign)
        try:
            model, p = engine.contact, engine.p
            r0 = Reconstructor(model, p, cfg_ign)
            self.addCleanup(r0.close)
            f0 = r0.frame(zero, targets={ref}, diagnostics=False, _raw=True)
            msgs = []
            editor = SimpleNamespace(
                view_settings=cfg_ign,
                current_frame=dict(reconstruction=f0, states=zero, rotation_centers=model.bound.centers),
                engine=SimpleNamespace(reconstructor=r0),
                statusBar=lambda: SimpleNamespace(showMessage=msgs.append),
                invalidate_reconstruction_edit=lambda: None,
                request_preview=lambda **_: None,
            )
            change_zone(editor, 'add', ref=ref, point=p_top)
            self.assertEqual(msgs, [])
            r1 = Reconstructor(model, p, editor.view_settings)
            self.addCleanup(r1.close)
            f1 = r1.frame(zero, targets={ref}, diagnostics=False, _raw=True)
            self.assertEqual(len(f1['pieces']), 1)
            self.assertTrue(f1['pieces'][0]['regions']['A'].covers(pt_top))
            self.assertTrue(f1['pieces'][0]['valid'])

            editor.current_frame = dict(reconstruction=f1, states=zero, rotation_centers=model.bound.centers)
            editor.engine = SimpleNamespace(reconstructor=r1)
            change_zone(editor, 'add', ref=ref, point=p_left)
            self.assertEqual(msgs, [])

            r2 = Reconstructor(model, p, editor.view_settings)
            self.addCleanup(r2.close)
            f2_zero = r2.frame(zero, targets={ref}, diagnostics=False)
            f2_shift = r2.frame(shift, targets={ref}, diagnostics=False)
            self.assertEqual(len(f2_zero['pieces']), 2)
            self.assertTrue(any(q['regions']['A'].covers(pt_top) for q in f2_zero['pieces']))
            self.assertTrue(any(q['regions']['A'].covers(pt_left) for q in f2_zero['pieces']))
            self.assertFalse(f2_shift['hard_failures'])
            self.assertTrue(all(q['valid'] and not q.get('box_invalid') for q in f2_shift['pieces']))
            self.assertGreater(f2_shift['pieces'][0]['regions']['C'].area, 1000.0)
            self.assertGreater(f2_shift['pieces'][0]['regions']['B'].area, 1000.0)

            # 2. Manual box-select in both aligned and free modes on both arms
            box_top = tuple(map(tuple, box(220, 150, 280, 230).exterior.coords[:-1]))
            box_left = tuple(map(tuple, box(-10, -30, 90, 30).exterior.coords[:-1]))
            for mode in ('aligned', 'free'):
                with self.subTest(box_mode=mode):
                    field = 'reconstruction_angle_boxes' if mode == 'aligned' else 'reconstruction_boxes'
                    cfg_box = ViewSettings(
                        reconstruction_box_mode=mode,
                        reconstruction_ignored=(ref,),
                        reconstruction_box_order=(mode, mode),
                        **{field: (('5/0', box_top), ('5/0', box_left))},
                    )
                    rb = Reconstructor(model, p, cfg_box)
                    self.addCleanup(rb.close)
                    fb_zero = rb.frame(zero, targets={ref}, diagnostics=False)
                    fb_shift = rb.frame(shift, targets={ref}, diagnostics=False)
                    self.assertEqual(len(fb_zero['pieces']), 2)
                    self.assertTrue(any(q['regions']['A'].covers(pt_top) for q in fb_zero['pieces']))
                    self.assertTrue(any(q['regions']['A'].covers(pt_left) for q in fb_zero['pieces']))
                    self.assertFalse(fb_shift['hard_failures'])
                    self.assertTrue(all(q['valid'] and not q.get('box_invalid') for q in fb_shift['pieces']))
        finally:
            engine.close()

    def test_complex_mode_and_manual_intervals_reject_spacing_deficit_auto_ignore(self):
        from test_v40 import make_engine

        # Two parallel conductors separated by 11 um with 10 um spacing rule:
        # at 3.5 um shift, enclosure_certificate passes on the wide pad, but
        # neighbour expansion makes stationary_margin < 0 (spacing deficit).
        # Automatic ignore must NOT freeze the shape, and manual intervals must
        # never be auto-ignored or stripped of safe_vias.
        shapes = {
            '127/0': [box(-400, -300, 500, 300)],
            '128/0': [box(-200, -150, 200, 150)],
            '3/0': [Point(0, 0).buffer(16), Point(0, 51).buffer(16)],
            '4/0': [Point(0, 0).buffer(6), Point(0, 51).buffer(6)],
            '5/0': [box(-20, -20, 260, 20), box(-20, 31, 260, 71)],
            '6/0': [Point(240, 0).buffer(6), Point(240, 51).buffer(6)],
        }
        p35 = Parameters(
            single_bound_x_um=3.5,
            single_bound_y_um=3.5,
            multi_bound_x_um=3.5,
            multi_bound_y_um=3.5,
            bound_angle_deg=0.4,
            line_width_um=10.0,
            line_space_um=10.0,
            annulus_um=5.0,
            package_clearance_um=10.0,
            target_nsigma=0,
        )
        engine, _, _ = make_engine(shapes, p35, ViewSettings())
        try:
            r = engine.reconstructor
            ref = ('5/0', 0)
            vias = r.vias_by_target[ref]
            src = r.model.cache.layers['5/0']['geometry'][0]
            cert = enclosure_certificate(r.model, p35, src, vias)
            self.assertIsNotNone(cert)
            self.assertIsNone(complex_mode(r, ref, vias, cert))
            r._plans_for_all_poses(None)
            self.assertNotIn(ref, r.auto_ignored)
            self.assertEqual(r.safe_vias.get(ref, []), [])

            # Even on an isolated pad (where complex_mode WOULD return False),
            # an explicit manual interval must prevent auto-ignore and safe_vias.
            plan = r._plans[0]['plan']
            manual_cfg = ViewSettings(
                reconstruction_intervals=((*plan.key, plan.identity, plan.nominal_first, plan.nominal_second),)
            )
            r_manual = Reconstructor(r.model, p35, manual_cfg)
            self.addCleanup(r_manual.close)
            r_manual._plans_for_all_poses(None)
            self.assertNotIn(ref, r_manual.auto_ignored)
            self.assertEqual(r_manual.safe_vias.get(ref, []), [])
        finally:
            engine.close()

    def test_sh22_shrinking_bounds_to_3_5_preserves_partition_and_geometry(self):
        job = Path(__file__).resolve().parents[1] / 'Jobs' / 'SH22' / 'SH22.dshift.json'
        project = normalize_project(json.loads(job.read_text(encoding='utf-8')))
        data = read_gds(job.parent / project['gds_path'], project['top_cell'])
        data, project = restore_project_geometry(data, project)
        roles = project['roles']
        case = build_case(data, roles, layer_order=project['layer_order'])
        base_p = Parameters.from_dict(project['parameters'])
        base_s = ViewSettings.from_dict(project['settings'])
        cache = GeometryCache(data)

        def make_p(dx, dy, dt):
            return replace(
                base_p,
                single_bound_x_um=dx,
                single_bound_y_um=dy,
                multi_bound_x_um=dx,
                multi_bound_y_um=dy,
                bound_angle_deg=dt,
                per_die_enabled=False,
                die_bounds=(),
            )

        p15 = make_p(15.0, 15.0, 1.0)
        p35 = make_p(3.5, 3.5, 0.4)
        m15 = ContactModel(data, case, roles, case['connections'], cache, parameters=p15)
        r15 = Reconstructor(m15, p15, base_s)
        self.addCleanup(r15.close)
        raw0 = r15._raw_frame(np.zeros((len(m15.bound.centers), 3)), None, None, False)
        self.assertEqual(r15.auto_ignored, {})
        self.assertFalse(any(r15.safe_vias.values()))

        # Freeze the exact moving/static partition from p15 and verify shrinking
        # bounds to (3.5, 3.5, 0.4) preserves every plan and copper geometry.
        frozen_intervals = list(base_s.reconstruction_intervals)
        seen = {tuple(row[:5]) for row in frozen_intervals}
        for q in raw0['pieces']:
            for member in q.get('graph_members', (q,)):
                plan = member.get('route_plan')
                if plan is None:
                    continue
                k = (*plan.key, plan.identity)
                if k not in seen:
                    seen.add(k)
                    frozen_intervals.append((*k, float(member['interval'][0]), float(member['interval'][1])))
        frozen_s = replace(base_s, reconstruction_intervals=tuple(frozen_intervals))

        pose = np.array([[2.0, -2.0, 0.002], [-2.0, 2.0, -0.002]])
        m_a = ContactModel(data, case, roles, case['connections'], cache, parameters=p15)
        r_a = Reconstructor(m_a, p15, frozen_s)
        self.addCleanup(r_a.close)
        f_a = r_a.frame(pose, diagnostics=False, statistics_only=True)

        m_b = ContactModel(data, case, roles, case['connections'], cache, parameters=p35)
        r_b = Reconstructor(m_b, p35, frozen_s)
        self.addCleanup(r_b.close)
        f_b = r_b.frame(pose, diagnostics=False, statistics_only=True)

        self.assertEqual(r_b.auto_ignored, {})
        self.assertFalse(any(r_b.safe_vias.values()))
        self.assertEqual(len(r_a._plans), len(r_b._plans))
        g_a = {(l, i): row['geometry'] for l, rows in f_a['replacements'].items() for row in rows for i in row['indices']}
        g_b = {(l, i): row['geometry'] for l, rows in f_b['replacements'].items() for row in rows for i in row['indices']}
        self.assertEqual(set(g_a), set(g_b))
        for ref in sorted(g_a):
            self.assertLess(g_a[ref].symmetric_difference(g_b[ref]).area, 1e-4, ref)
