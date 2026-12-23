"""V161 regression tests: multi-DIE region classification, DIE1/DIE2/DIE3 border split, and _A_<die> layers."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import ezdxf
from ezdxf.disassemble import recursive_decompose
import numpy as np
import shapely
from shapely.geometry import LineString, Point, Polygon, box

from die_shift_studio import dxf_input, project, region_contract, region_export, region_import
from die_shift_studio.between_motion import STATIONARY, die_mode
from die_shift_studio.contact import ContactModel
from die_shift_studio.core import GDSData, Parameters, build_case, read_gds
from die_shift_studio.dxf_export import Snapshot, snapshot
from die_shift_studio.dxf_settings import DxfSettings
from die_shift_studio.fast_preview import GeometryCache, PreviewEngine
from die_shift_studio.reconstruction import Reconstructor
from die_shift_studio.settings import ViewSettings


def _make_model(shapes, roles, params=None, layer_order=None):
    data = GDSData(
        path=Path('v161_test.gds'), sha256='sha-v161', top_name='TOP', top_names=('TOP',), dbu_um=1e-3,
        layers={k: [shapely.get_coordinates(p.exterior) for p in polys] for k, polys in shapes.items()},
        auto_roles=roles,
    )
    order = layer_order or [k for k in ('1/0', '2/0', '3/0', '128/0', '127/0') if k in shapes]
    case = build_case(data, roles, layer_order=order)
    p = params or Parameters(
        line_width_um=10, line_space_um=10, annulus_um=5, moving_annulus_um=5,
        single_bound_x_um=10, single_bound_y_um=10, bound_angle_deg=0.5,
        transition_length_um=80,
    )
    cache = GeometryCache(data)
    model = ContactModel(data, case, roles, case['connections'], cache, parameters=p)
    return data, case, cache, model, p


def _export_and_lines(data, cache, rec, roles, path, *, settings=None, compensation=None, edit_metadata=None):
    snap = snapshot(data, cache, None, reconstruction=False)
    nominal = dict(rec, pieces=[dict(q, regions=q['nominal_regions']) for q in rec['pieces']])
    rep = region_export.write_regions(
        snap, nominal, roles, path,
        settings=settings or DxfSettings(),
        compensation=compensation or {},
        dbu=data.dbu_um,
        edit_metadata=edit_metadata,
    )
    doc = ezdxf.readfile(path)
    ms_layers = {e.dxf.layer for e in doc.modelspace()}
    layer_lines = {}
    for ent in recursive_decompose(doc.modelspace()):
        if ent.dxftype() == 'LWPOLYLINE':
            pts = ent.get_points('xy')
            if ent.closed and len(pts) >= 2:
                pts = [*pts, pts[0]]
            layer_lines.setdefault(ent.dxf.layer, []).append(LineString(pts))
    layer_union = {k: shapely.union_all(v) for k, v in layer_lines.items()}
    return rep, doc, ms_layers, layer_union


def _nearest_rdl_layer(layer_union, base, poly, point):
    dists = {}
    clip = poly.buffer(1.0)
    for lname, geom in layer_union.items():
        if not lname.startswith(base + '_'):
            continue
        sub = geom.intersection(clip)
        if not sub.is_empty:
            dists[lname] = float(sub.distance(point))
    return min(dists, key=dists.get) if dists else None, dists


class V161MultiDieRegionExportTests(TestCase):
    def test_split_chip_borders_die1_die2_die3_order_and_compensation(self):
        pkg = box(-100, -100, 900, 200)
        # Deliberately scrambled order + one duplicate across a second chip border layer.
        die_right = box(700, 0, 800, 100)
        die_left = box(0, 0, 100, 100)
        die_mid = box(350, 0, 450, 100)
        copper = box(20, 20, 80, 80)
        snap = Snapshot({
            '127/0': (pkg.wkb,),
            '128/0': (die_right.wkb, die_left.wkb),
            '129/0': (die_mid.wkb, die_left.wkb),
            '2/0': (copper.wkb,),
        }, 'TOP', None, 0)
        roles = {'127/0': '封装边框', '128/0': '芯片边框', '129/0': '芯片边框', '2/0': '固定RDL'}
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / 'three_dies.dxf'
            rep = region_export.write_regions(snap, {'pieces': []}, roles, out, settings=DxfSettings())
            doc = ezdxf.readfile(out)
            ms_layers = {e.dxf.layer for e in doc.modelspace()}
            self.assertEqual(ms_layers, {'PKG_REF', 'DIE1', 'DIE2', 'DIE3', 'L2_D0_B'})
            self.assertNotIn('DIE_REF', ms_layers)
            for name in ('PKG_REF', 'DIE1', 'DIE2', 'DIE3', 'L2_D0'):
                self.assertTrue(rep['topology'][name]['closed'], name)
                self.assertFalse(rep['topology'][name]['overlap'], name)
            # Verify spatial ordering matches build_case (centroid.x, centroid.y)
            centers = {}
            for ent in doc.modelspace().query('LWPOLYLINE'):
                if ent.dxf.layer.startswith('DIE'):
                    self.assertTrue(ent.closed)
                    centers[ent.dxf.layer] = Polygon(ent.get_points('xy')).centroid.x
            self.assertAlmostEqual(centers['DIE1'], 50.0, places=3)
            self.assertAlmostEqual(centers['DIE2'], 400.0, places=3)
            self.assertAlmostEqual(centers['DIE3'], 750.0, places=3)

            # Positive compensation on chip borders must keep each DIE in its own layer & order.
            out_comp = Path(tmp) / 'three_dies_comp.dxf'
            region_export.write_regions(
                snap, {'pieces': []}, roles, out_comp, settings=DxfSettings(),
                compensation={'128/0': 2.0, '129/0': 3.0, '127/0': -1.0}, dbu=0.001,
            )
            doc_comp = ezdxf.readfile(out_comp)
            areas = {ent.dxf.layer: Polygon(ent.get_points('xy')).area
                     for ent in doc_comp.modelspace().query('LWPOLYLINE')}
            self.assertAlmostEqual(areas['DIE1'], 104.0 * 104.0, places=1)
            self.assertAlmostEqual(areas['DIE2'], 106.0 * 106.0, places=1)
            self.assertAlmostEqual(areas['DIE3'], 104.0 * 104.0, places=1)
            self.assertAlmostEqual(areas['PKG_REF'], 998.0 * 298.0, places=1)

            # Standalone DXF import merges DIE1/DIE2/DIE3 back into 3 chip borders on 128/0.
            loaded_data, loaded_proj = dxf_input.load(out, Path(tmp) / 'oas')
            self.assertEqual(loaded_proj['roles'].get('128/0'), '芯片边框')
            self.assertEqual(loaded_proj['roles'].get('127/0'), '封装边框')
            self.assertEqual(len(loaded_data.layers['128/0']), 3)
            self.assertEqual(loaded_data.import_warnings, [])

    def test_one_zone_two_die_trace_classifies_both_ends_and_roundtrips(self):
        # Single continuous RDL connecting DIE1 (left) and DIE2 (right) with 1 deformation zone, no fixed via.
        bar = box(-30, -15, 530, 15)
        shapes = {
            '127/0': [box(-150, -150, 650, 150)],
            '128/0': [box(-80, -80, 80, 80), box(420, -80, 580, 80)],
            '1/0': [Point(0, 0).buffer(10), Point(500, 0).buffer(10)],
            '2/0': [bar],
        }
        roles = {'127/0': '封装边框', '128/0': '芯片边框', '1/0': '运动过孔', '2/0': '固定RDL'}
        data, case, cache, model, params = _make_model(shapes, roles)
        r = Reconstructor(model, params, ViewSettings())
        try:
            f0 = r.frame(np.zeros((2, 3)), diagnostics=False, _raw=True)
            with TemporaryDirectory() as tmp:
                out = Path(tmp) / 'two_die_1zone.dxf'
                rep, _, ms_layers, layer_union = _export_and_lines(data, cache, f0, roles, out)
                self.assertEqual(ms_layers, {'PKG_REF', 'DIE1', 'DIE2', 'L2_D0_A_1', 'L2_D0_A_2', 'L2_D0_C'})
                self.assertNotIn('L2_D0_B', ms_layers)
                self.assertTrue(rep['topology']['L2_D0']['closed'])
                self.assertFalse(rep['topology']['L2_D0']['overlap'])
                best_d1, _ = _nearest_rdl_layer(layer_union, 'L2_D0', bar, Point(0, 0))
                best_d2, _ = _nearest_rdl_layer(layer_union, 'L2_D0', bar, Point(500, 0))
                zone_pt = f0['pieces'][0]['nominal_regions']['A'].representative_point()
                best_mid, _ = _nearest_rdl_layer(layer_union, 'L2_D0', bar, zone_pt)
                self.assertEqual(best_d1, 'L2_D0_A_1')
                self.assertEqual(best_d2, 'L2_D0_A_2')
                self.assertEqual(best_mid, 'L2_D0_C')

                # Roundtrip import via standalone DXF loader (with vias included as extra standard layer).
                snap_all = snapshot(data, cache, None, reconstruction=False)
                nominal = dict(f0, pieces=[dict(q, regions=q['nominal_regions']) for q in f0['pieces']])
                out_full = Path(tmp) / 'two_die_1zone_full.dxf'
                region_export.write_regions(
                    snap_all, nominal, roles, out_full,
                    settings=DxfSettings(), dbu=data.dbu_um, include_other=True,
                )
                d2, p2 = dxf_input.load(out_full, Path(tmp) / 'oas')
                self.assertEqual(len(d2.layers['128/0']), 2)
                self.assertEqual(p2['overlays'], {'reconstruction': True})
                # Verify re-imported 1-zone 2-DIE ABC model moves BOTH DIE1 and DIE2 ends cleanly!
                roles2 = dict(p2['roles'])
                via_layer = next(k for k, v in roles2.items() if v == '运动过孔')
                self.assertEqual(roles2[via_layer], '运动过孔')
                case2 = build_case(d2, roles2, layer_order=p2['layer_order'])
                cache2 = GeometryCache(d2)
                model2 = ContactModel(d2, case2, roles2, case2['connections'], cache2, parameters=params)
                vs2 = ViewSettings.from_dict(p2['settings'])
                r2 = Reconstructor(model2, params, vs2)
                try:
                    f_move = r2.frame(np.array([[8.0, 4.0, 0.0], [-6.0, -3.0, 0.0]]), diagnostics=False, _raw=True)
                    repl = f_move['replacements']['2/0'][0]['geometry']
                    # Moved DIE1 via (+8,+4) and DIE2 via (500-6, -3) must both stay covered by copper!
                    self.assertTrue(repl.covers(Point(8.0, 4.0).buffer(8.0)))
                    self.assertTrue(repl.covers(Point(494.0, -3.0).buffer(8.0)))
                    # Re-exporting the re-imported model must STILL classify DIE1 -> _A_1 and DIE2 -> _A_2!
                    f2_0 = r2.frame(np.zeros((2, 3)), diagnostics=False, _raw=True)
                    out_rt = Path(tmp) / 'two_die_1zone_rt.dxf'
                    _, _, ms_rt, lu_rt = _export_and_lines(d2, cache2, f2_0, roles2, out_rt)
                    self.assertEqual(ms_rt, {'PKG_REF', 'DIE1', 'DIE2', 'L2_D0_A_1', 'L2_D0_A_2', 'L2_D0_C'})
                    self.assertEqual(_nearest_rdl_layer(lu_rt, 'L2_D0', bar, Point(0, 0))[0], 'L2_D0_A_1')
                    self.assertEqual(_nearest_rdl_layer(lu_rt, 'L2_D0', bar, Point(500, 0))[0], 'L2_D0_A_2')
                finally:
                    r2.close()
        finally:
            r.close()

    def test_two_zone_two_die_between_modes_and_asymmetric_max(self):
        bar = box(-30, -15, 530, 15)
        shapes = {
            '127/0': [box(-150, -150, 650, 150)],
            '128/0': [box(-80, -80, 80, 80), box(420, -80, 580, 80)],
            '1/0': [Point(0, 0).buffer(10), Point(500, 0).buffer(10)],
            '2/0': [bar],
        }
        roles = {'127/0': '封装边框', '128/0': '芯片边框', '1/0': '运动过孔', '2/0': '固定RDL'}
        base_boxes = (
            ('2/0', tuple(box(80, -30, 150, 30).exterior.coords[:-1])),
            ('2/0', tuple(box(350, -30, 420, 30).exterior.coords[:-1])),
        )
        # Asymmetric bounds: DIE2 has larger shift bound (25um) than DIE1 (5um).
        params_d2_larger = Parameters(
            line_width_um=10, line_space_um=10, annulus_um=5, moving_annulus_um=5,
            single_bound_x_um=5, single_bound_y_um=5, bound_angle_deg=0.0,
            per_die_enabled=True,
            die_bounds=((5.0, 5.0, 0.0), (25.0, 25.0, 0.0)),
        )
        data, case, cache, model, params = _make_model(shapes, roles, params=params_d2_larger)
        cfg_base = ViewSettings(reconstruction_boxes=base_boxes, reconstruction_box_order=('free', 'free'))
        r_base = Reconstructor(model, params, cfg_base)
        try:
            f_base = r_base.frame(np.zeros((2, 3)), diagnostics=False, _raw=True)
            mid_block = f_base['between_blocks'][0]
            mid_pt = Point(250, 0)
            cases = [
                (STATIONARY, 'L2_D0_B'),
                (die_mode(0), 'L2_D0_A_1'),
                (die_mode(1), 'L2_D0_A_2'),
                ('max', 'L2_D0_A_2'),  # DIE2 bound (25) > DIE1 bound (5)
            ]
            with TemporaryDirectory() as tmp:
                for mode, expected_mid in cases:
                    with self.subTest(between_mode=mode):
                        cfg = replace(cfg_base, reconstruction_between_overrides=((*mid_block['id'], mode),))
                        r = Reconstructor(model, params, cfg, reference=r_base, plan_pool=r_base.plan_pool)
                        try:
                            f0 = r.frame(np.zeros((2, 3)), diagnostics=False, _raw=True)
                            out = Path(tmp) / f'two_zone_{mode.replace(":", "_")}.dxf'
                            rep, _, ms_layers, lu = _export_and_lines(data, cache, f0, roles, out)
                            self.assertTrue(rep['topology']['L2_D0']['closed'])
                            self.assertFalse(rep['topology']['L2_D0']['overlap'])
                            self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', bar, Point(0, 0))[0], 'L2_D0_A_1')
                            self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', bar, Point(500, 0))[0], 'L2_D0_A_2')
                            self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', bar, mid_pt)[0], expected_mid)
                            if mode != STATIONARY:
                                self.assertNotIn('L2_D0_B', ms_layers)
                        finally:
                            r.close()
        finally:
            r_base.close()

    def test_three_die_chain_and_two_die_plus_fixed_t_branch(self):
        # Subtest 1: 3-DIE continuous chain (DIE1 --[Z1]-- DIE2 --[Z2]-- DIE3), both auto and manual-box.
        bar3 = box(-30, -15, 830, 15)
        shapes3 = {
            '127/0': [box(-150, -150, 950, 150)],
            '128/0': [box(-70, -70, 70, 70), box(330, -70, 470, 70), box(730, -70, 870, 70)],
            '1/0': [Point(0, 0).buffer(10), Point(400, 0).buffer(10), Point(800, 0).buffer(10)],
            '2/0': [bar3],
        }
        roles3 = {'127/0': '封装边框', '128/0': '芯片边框', '1/0': '运动过孔', '2/0': '固定RDL'}
        d3, c3, cache3, m3, p3 = _make_model(shapes3, roles3)
        for label, cfg3 in (
            ('auto', ViewSettings()),
            ('boxed', ViewSettings(
                reconstruction_boxes=(
                    ('2/0', tuple(box(120, -30, 260, 30).exterior.coords[:-1])),
                    ('2/0', tuple(box(540, -30, 680, 30).exterior.coords[:-1])),
                ),
                reconstruction_box_order=('free', 'free'),
            )),
        ):
            with self.subTest(three_die_mode=label):
                r3 = Reconstructor(m3, p3, cfg3)
                try:
                    f3 = r3.frame(np.zeros((3, 3)), diagnostics=False, _raw=True)
                    with TemporaryDirectory() as tmp:
                        out3 = Path(tmp) / f'three_die_chain_{label}.dxf'
                        rep3, _, ms3, lu3 = _export_and_lines(d3, cache3, f3, roles3, out3)
                        self.assertTrue(
                            {'PKG_REF', 'DIE1', 'DIE2', 'DIE3', 'L2_D0_A_1', 'L2_D0_A_2', 'L2_D0_A_3', 'L2_D0_C'}.issubset(ms3),
                            ms3,
                        )
                        self.assertTrue(rep3['topology']['L2_D0']['closed'])
                        self.assertFalse(rep3['topology']['L2_D0']['overlap'])
                        self.assertEqual(_nearest_rdl_layer(lu3, 'L2_D0', bar3, Point(0, 0))[0], 'L2_D0_A_1')
                        self.assertEqual(_nearest_rdl_layer(lu3, 'L2_D0', bar3, Point(400, 0))[0], 'L2_D0_A_2')
                        self.assertEqual(_nearest_rdl_layer(lu3, 'L2_D0', bar3, Point(800, 0))[0], 'L2_D0_A_3')
                finally:
                    r3.close()

        # Subtest 2: 2-DIE + Fixed via T-branch on ONE fixed RDL polygon.
        t_poly = box(-30, -15, 530, 15).union(box(235, 0, 265, 330))
        shapes_t = {
            '127/0': [box(-150, -150, 650, 450)],
            '128/0': [box(-80, -80, 80, 80), box(420, -80, 580, 80)],
            '1/0': [Point(0, 0).buffer(10), Point(500, 0).buffer(10)],
            '2/0': [t_poly],
            '3/0': [Point(250, 300).buffer(10)],
        }
        roles_t = {'127/0': '封装边框', '128/0': '芯片边框', '1/0': '运动过孔', '2/0': '固定RDL', '3/0': '固定过孔'}
        dt, ct, cache_t, mt, pt = _make_model(shapes_t, roles_t)
        rt = Reconstructor(mt, pt, ViewSettings())
        try:
            ft = rt.frame(np.zeros((2, 3)), diagnostics=False, _raw=True)
            with TemporaryDirectory() as tmp:
                out_t = Path(tmp) / 'two_die_fixed_t.dxf'
                rep_t, _, ms_t, lu_t = _export_and_lines(dt, cache_t, ft, roles_t, out_t)
                self.assertEqual(ms_t, {'PKG_REF', 'DIE1', 'DIE2', 'L2_D0_A_1', 'L2_D0_A_2', 'L2_D0_B', 'L2_D0_C'})
                self.assertTrue(rep_t['topology']['L2_D0']['closed'])
                self.assertFalse(rep_t['topology']['L2_D0']['overlap'])
                self.assertEqual(_nearest_rdl_layer(lu_t, 'L2_D0', t_poly, Point(0, 0))[0], 'L2_D0_A_1')
                self.assertEqual(_nearest_rdl_layer(lu_t, 'L2_D0', t_poly, Point(500, 0))[0], 'L2_D0_A_2')
                self.assertEqual(_nearest_rdl_layer(lu_t, 'L2_D0', t_poly, Point(250, 300))[0], 'L2_D0_B')
        finally:
            rt.close()

    def test_endpoint_overrides_and_whole_shape_orphan_and_ignored_following(self):
        # 3 shapes on 2/0:
        #   0: 2-DIE trace (test explicit endpoint override pinning DIE2 -> static)
        #   1: orphan pad exclusively on DIE3 (must export to L2_D0_A_3)
        #   2: fixed-only + DIE2 shape ignored with following=True (must export to L2_D0_A_2)
        bar = box(-30, -15, 530, 15)
        pad_d3 = box(770, -25, 830, 25)
        pad_d2_ign = box(470, 120, 530, 260)
        shapes = {
            '127/0': [box(-150, -150, 950, 350)],
            '128/0': [box(-80, -80, 80, 80), box(420, -80, 580, 280), box(720, -80, 880, 80)],
            '1/0': [Point(0, 0).buffer(10), Point(500, 0).buffer(10), Point(800, 0).buffer(10), Point(500, 150).buffer(10)],
            '2/0': [bar, pad_d3, pad_d2_ign],
            '3/0': [Point(500, 230).buffer(10)],
        }
        roles = {'127/0': '封装边框', '128/0': '芯片边框', '1/0': '运动过孔', '2/0': '固定RDL', '3/0': '固定过孔'}
        data, case, cache, model, params = _make_model(shapes, roles)
        base_cfg = ViewSettings(
            reconstruction_ignored=(('2/0', 2),),
            reconstruction_following=(('2/0', 2),),
        )
        r0 = Reconstructor(model, params, base_cfg)
        try:
            f0 = r0.frame(np.zeros((3, 3)), diagnostics=False, _raw=True)
            ep_d2 = next(b for b in f0['endpoint_blocks'] if b['ref'] == ('2/0', 0) and b.get('owner') == 1)
            cfg_pin = replace(base_cfg, reconstruction_endpoint_overrides=((*ep_d2['id'], STATIONARY),))
            r1 = Reconstructor(model, params, cfg_pin, reference=r0, plan_pool=r0.plan_pool)
            try:
                f1 = r1.frame(np.zeros((3, 3)), diagnostics=False, _raw=True)
                with TemporaryDirectory() as tmp:
                    out = Path(tmp) / 'overrides_and_whole.dxf'
                    rep, _, ms, lu = _export_and_lines(data, cache, f1, roles, out)
                    self.assertTrue(rep['topology']['L2_D0']['closed'])
                    self.assertFalse(rep['topology']['L2_D0']['overlap'])
                    # Shape 0: DIE1 -> _A_1, DIE2 explicitly pinned static -> _B!
                    self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', bar, Point(0, 0))[0], 'L2_D0_A_1')
                    self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', bar, Point(500, 0))[0], 'L2_D0_B')
                    # Shape 1: DIE3 orphan -> _A_3!
                    self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', pad_d3, Point(800, 0))[0], 'L2_D0_A_3')
                    # Shape 2: DIE2 ignored_following -> _A_2!
                    self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', pad_d2_ign, Point(500, 150))[0], 'L2_D0_A_2')
            finally:
                r1.close()
        finally:
            r0.close()

    def test_multi_die_compensation_preserves_die_suffix_and_seams(self):
        bar = box(-30, -15, 530, 15)
        shapes = {
            '127/0': [box(-150, -150, 650, 150)],
            '128/0': [box(-80, -80, 80, 80), box(420, -80, 580, 80)],
            '1/0': [Point(0, 0).buffer(10), Point(500, 0).buffer(10)],
            '2/0': [bar],
        }
        roles = {'127/0': '封装边框', '128/0': '芯片边框', '1/0': '运动过孔', '2/0': '固定RDL'}
        data, case, cache, model, params = _make_model(shapes, roles)
        r = Reconstructor(model, params, ViewSettings())
        try:
            f0 = r.frame(np.zeros((2, 3)), diagnostics=False, _raw=True)
            with TemporaryDirectory() as tmp:
                for delta in (1.5, -1.5):
                    with self.subTest(compensation=delta):
                        out = Path(tmp) / f'comp_{delta}.dxf'
                        rep, _, ms, lu = _export_and_lines(
                            data, cache, f0, roles, out,
                            compensation={'2/0': delta, '128/0': delta},
                        )
                        self.assertEqual(ms, {'PKG_REF', 'DIE1', 'DIE2', 'L2_D0_A_1', 'L2_D0_A_2', 'L2_D0_C'})
                        self.assertTrue(rep['topology']['L2_D0']['closed'])
                        self.assertFalse(rep['topology']['L2_D0']['overlap'])
                        grown = bar.buffer(delta, join_style='mitre')
                        self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', grown, Point(0, 0))[0], 'L2_D0_A_1')
                        self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', grown, Point(500, 0))[0], 'L2_D0_A_2')
        finally:
            r.close()

    def test_legacy_v160_dxf_import_remains_compatible(self):
        # Legacy V160 DXF uses DIE_REF + L2_D0_A / L2_D0_B / L2_D0_C (no _1 suffix).
        with TemporaryDirectory() as tmp:
            legacy = Path(tmp) / 'legacy_v160.dxf'
            doc = ezdxf.new('R2010')
            doc.header['$INSUNITS'] = 13
            msp = doc.modelspace()
            msp.add_lwpolyline([(-100, -100), (400, -100), (400, 100), (-100, 100)], close=True, dxfattribs={'layer': 'PKG_REF'})
            msp.add_lwpolyline([(-40, -40), (40, -40), (40, 40), (-40, 40)], close=True, dxfattribs={'layer': 'DIE_REF'})
            # Moving end [0, 80], transition [80, 220], fixed end [220, 300] on y in [-15, 15]
            msp.add_lwpolyline([(80, 15), (0, 15), (0, -15), (80, -15)], dxfattribs={'layer': 'L2_D0_A'})
            msp.add_lwpolyline([(80, 15), (220, 15)], dxfattribs={'layer': 'L2_D0_C'})
            msp.add_lwpolyline([(80, -15), (220, -15)], dxfattribs={'layer': 'L2_D0_C'})
            msp.add_lwpolyline([(220, 15), (300, 15), (300, -15), (220, -15)], dxfattribs={'layer': 'L2_D0_B'})
            doc.saveas(legacy)

            contours = region_import.read(legacy)
            self.assertEqual(set(contours['2/0'].keys()), {'A', 'B', 'C'})
            d_leg, p_leg = dxf_input.load(legacy, Path(tmp) / 'oas')
            self.assertEqual(p_leg['roles'].get('128/0'), '芯片边框')
            self.assertEqual(p_leg['roles'].get('127/0'), '封装边框')
            self.assertEqual(p_leg['roles'].get('2/0'), '固定RDL')
            self.assertEqual(len(d_leg.layers['128/0']), 1)
            self.assertEqual(d_leg.import_warnings, [])

    def test_real_sh22_zero_misclassified_moving_vias_and_roundtrip(self):
        job = Path('Jobs/SH22/SH22.dshift.json')
        if not job.exists():
            self.skipTest('Jobs/SH22 not available')
        raw = json.loads(job.read_text(encoding='utf-8'))
        proj = project.normalize_project(raw)
        gds_path = next(job.parent.glob('*.gds'))
        data = read_gds(gds_path, proj.get('top_cell'))
        roles = proj['roles']
        order = proj.get('layer_order', list(roles))
        case = build_case(data, roles, layer_order=order)
        p = Parameters(**{k: v for k, v in proj['parameters'].items() if k in Parameters.__dataclass_fields__})
        vs = ViewSettings(**{k: v for k, v in proj['settings'].items() if k in ViewSettings.__dataclass_fields__})
        cache = GeometryCache(data)
        eng = PreviewEngine(cache, case, roles, proj.get('layer_compensation', {}), p, None, case['connections'])
        try:
            eng.configure_reconstruction(True, vs)
            f0 = eng.frame(np.zeros((len(case['dies']), 3)))
            snap = snapshot(data, cache, f0, reconstruction=True)
            rec = f0['reconstruction']
            with TemporaryDirectory() as tmp:
                out = Path(tmp) / 'sh22_v161.dxf'
                meta = region_import.metadata_for(data, roles, order, p, vs, list(snap.layers), DxfSettings(), proj.get('layer_compensation', {}))
                rep = region_export.write_regions(
                    snap, rec, roles, out,
                    settings=DxfSettings(), compensation=proj.get('layer_compensation', {}),
                    dbu=data.dbu_um, edit_metadata=meta,
                )
                doc = ezdxf.readfile(out)
                ms_layers = {e.dxf.layer for e in doc.modelspace()}
                self.assertEqual(ms_layers, {'PKG_REF', 'DIE1', 'DIE2', 'L2_D0_A_1', 'L2_D0_A_2', 'L2_D0_B', 'L2_D0_C'})
                for key in ('L2_D0', 'DIE1', 'DIE2', 'PKG_REF'):
                    self.assertTrue(rep['topology'][key]['closed'], key)
                    self.assertFalse(rep['topology'][key]['overlap'], key)

                layer_lines = {}
                for ent in recursive_decompose(doc.modelspace()):
                    if ent.dxftype() == 'LWPOLYLINE':
                        layer_lines.setdefault(ent.dxf.layer, []).append(LineString(ent.get_points('xy')))
                layer_union = {k: shapely.union_all(v) for k, v in layer_lines.items()}

                die_polys = list(case['dies'])
                m_vias = []
                for k, role in roles.items():
                    if role == '运动过孔':
                        for i, pts in enumerate(data.layers.get(k, [])):
                            vp = Polygon(pts)
                            owner = min(range(len(die_polys)), key=lambda d: die_polys[d].distance(vp.centroid))
                            m_vias.append((k, i, owner, vp))
                cross_count = 0
                for idx, pts in enumerate(data.layers['2/0']):
                    poly = Polygon(pts)
                    touching = [(vk, vi, ow, vp) for vk, vi, ow, vp in m_vias if poly.intersects(vp)]
                    owners = {ow for _, _, ow, _ in touching}
                    if len(owners) >= 2:
                        cross_count += 1
                    for vk, vi, ow, vp in touching:
                        best, dists = _nearest_rdl_layer(layer_union, 'L2_D0', poly, vp.centroid)
                        self.assertEqual(best, f'L2_D0_A_{ow + 1}', f'SH22 2/0 #{idx} via {(vk, vi)} die {ow+1}: {dists}')
                self.assertEqual(cross_count, 13)

                # Standalone DXF import + metadata recovery roundtrip
                d2, p2 = dxf_input.load(out, Path(tmp) / 'oas')
                self.assertEqual(len(d2.layers['128/0']), 2)
                self.assertEqual(d2.import_warnings, [])
                self.assertEqual(p2['overlays'], {'reconstruction': True})
                contours, rec_meta = region_import.read(out, with_metadata=True)
                self.assertIsNotNone(region_import.recover_metadata(rec_meta, contours, data, roles, order, p, vs))
        finally:
            eng.close()

    def test_audit_p0_1_and_p1_1_three_die_off_seam_and_abc_roundtrip(self):
        # P1-1: 3-DIE chain with off-seam boxes [80,160] & [640,720]: DIE2's full rigid island
        # [160, 420] (including the [160, 200] fragment across the x=200 Voronoi seam) must be
        # classified 100% into L2_D0_A_2, with no L2_D0_B abutting L2_D0_A_2.
        bar3 = box(-30, -15, 830, 15)
        shapes3 = {
            '127/0': [box(-150, -150, 950, 150)],
            '128/0': [box(-70, -70, 70, 70), box(330, -70, 470, 70), box(730, -70, 870, 70)],
            '1/0': [Point(0, 0).buffer(10), Point(400, 0).buffer(10), Point(800, 0).buffer(10)],
            '2/0': [bar3],
        }
        roles3 = {'127/0': '封装边框', '128/0': '芯片边框', '1/0': '运动过孔', '2/0': '固定RDL'}
        d3, c3, cache3, m3, p3 = _make_model(shapes3, roles3)
        cfg = ViewSettings(
            reconstruction_boxes=(
                ('2/0', tuple(box(80, -30, 160, 30).exterior.coords[:-1])),
                ('2/0', tuple(box(640, -30, 720, 30).exterior.coords[:-1])),
            ),
            reconstruction_box_order=('free', 'free'),
        )
        r = Reconstructor(m3, p3, cfg)
        try:
            f0 = r.frame(np.zeros((3, 3)), diagnostics=False, _raw=True)
            with TemporaryDirectory() as tmp:
                out = Path(tmp) / 'three_die_off_seam.dxf'
                rep, _, ms, lu = _export_and_lines(d3, cache3, f0, roles3, out)
                self.assertTrue(rep['topology']['L2_D0']['closed'])
                self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', bar3, Point(0, 0))[0], 'L2_D0_A_1')
                # [160, 200] was previously misclassified as L2_D0_B directly touching L2_D0_A_2!
                self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', bar3, Point(180, 0))[0], 'L2_D0_A_2')
                self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', bar3, Point(400, 0))[0], 'L2_D0_A_2')
                self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', bar3, Point(800, 0))[0], 'L2_D0_A_3')
                # L2_D0_A_2 and L2_D0_B must never touch directly without a _C zone between them.
                if 'L2_D0_B' in lu:
                    self.assertFalse(lu['L2_D0_A_2'].intersects(lu['L2_D0_B']))

                # P0-1 exact repro: 2-cut 3-DIE ABC DXF (A_1 / C / A_2 / C / A_3) imported via
                # dxf_input.load -> Reconstructor -> re-export must preserve all 3 DIE layers!
                abc3 = Path(tmp) / 'three_die_2cut_abc.dxf'
                doc = ezdxf.new('R2010')
                doc.header['$INSUNITS'] = 13
                msp = doc.modelspace()
                msp.add_lwpolyline([(-150, -150), (950, -150), (950, 150), (-150, 150)], close=True, dxfattribs={'layer': 'PKG_REF'})
                msp.add_lwpolyline([(-70, -70), (70, -70), (70, 70), (-70, 70)], close=True, dxfattribs={'layer': 'DIE1'})
                msp.add_lwpolyline([(330, -70), (470, -70), (470, 70), (330, 70)], close=True, dxfattribs={'layer': 'DIE2'})
                msp.add_lwpolyline([(730, -70), (870, -70), (870, 70), (730, 70)], close=True, dxfattribs={'layer': 'DIE3'})
                for cx in (0.0, 400.0, 800.0):
                    msp.add_circle((cx, 0.0), 10.0, dxfattribs={'layer': 'L1_D0'})
                # A_1: [-30, 120], C1: [120, 260], A_2: [260, 540], C2: [540, 680], A_3: [680, 830]
                msp.add_lwpolyline([(120, 15), (-30, 15), (-30, -15), (120, -15)], dxfattribs={'layer': 'L2_D0_A_1'})
                msp.add_lwpolyline([(120, 15), (260, 15)], dxfattribs={'layer': 'L2_D0_C'})
                msp.add_lwpolyline([(120, -15), (260, -15)], dxfattribs={'layer': 'L2_D0_C'})
                msp.add_lwpolyline([(260, 15), (540, 15)], dxfattribs={'layer': 'L2_D0_A_2'})
                msp.add_lwpolyline([(260, -15), (540, -15)], dxfattribs={'layer': 'L2_D0_A_2'})
                msp.add_lwpolyline([(540, 15), (680, 15)], dxfattribs={'layer': 'L2_D0_C'})
                msp.add_lwpolyline([(540, -15), (680, -15)], dxfattribs={'layer': 'L2_D0_C'})
                msp.add_lwpolyline([(680, 15), (830, 15), (830, -15), (680, -15)], dxfattribs={'layer': 'L2_D0_A_3'})
                doc.saveas(abc3)

                d_rt, p_rt = dxf_input.load(abc3, Path(tmp) / 'oas')
                self.assertEqual(len(d_rt.layers['128/0']), 3)
                roles_rt = dict(p_rt['roles'])
                case_rt = build_case(d_rt, roles_rt, layer_order=p_rt['layer_order'])
                cache_rt = GeometryCache(d_rt)
                model_rt = ContactModel(d_rt, case_rt, roles_rt, case_rt['connections'], cache_rt, parameters=p3)
                r_rt = Reconstructor(model_rt, p3, ViewSettings.from_dict(p_rt['settings']))
                try:
                    f_rt = r_rt.frame(np.zeros((3, 3)), diagnostics=False, _raw=True)
                    self.assertTrue(all(q['valid'] for q in f_rt['pieces']), [q['warning'] for q in f_rt['pieces']])
                    out_rt = Path(tmp) / 'three_die_rt.dxf'
                    rep_rt, _, ms_rt, lu_rt = _export_and_lines(d_rt, cache_rt, f_rt, roles_rt, out_rt)
                    self.assertEqual(
                        ms_rt,
                        {'PKG_REF', 'DIE1', 'DIE2', 'DIE3', 'L2_D0_A_1', 'L2_D0_A_2', 'L2_D0_A_3', 'L2_D0_C'},
                    )
                    self.assertTrue(rep_rt['topology']['L2_D0']['closed'])
                    self.assertEqual(_nearest_rdl_layer(lu_rt, 'L2_D0', bar3, Point(0, 0))[0], 'L2_D0_A_1')
                    self.assertEqual(_nearest_rdl_layer(lu_rt, 'L2_D0', bar3, Point(400, 0))[0], 'L2_D0_A_2')
                    self.assertEqual(_nearest_rdl_layer(lu_rt, 'L2_D0', bar3, Point(800, 0))[0], 'L2_D0_A_3')
                finally:
                    r_rt.close()
        finally:
            r.close()

    def test_audit_p1_2_custom_between_override_not_clobbered(self):
        bar3 = box(-30, -15, 830, 15)
        shapes3 = {
            '127/0': [box(-150, -150, 950, 150)],
            '128/0': [box(-70, -70, 70, 70), box(330, -70, 470, 70), box(730, -70, 870, 70)],
            '1/0': [Point(0, 0).buffer(10), Point(400, 0).buffer(10), Point(800, 0).buffer(10)],
            '2/0': [bar3],
        }
        roles3 = {'127/0': '封装边框', '128/0': '芯片边框', '1/0': '运动过孔', '2/0': '固定RDL'}
        d3, c3, cache3, m3, p3 = _make_model(shapes3, roles3)
        cfg_base = ViewSettings(
            reconstruction_boxes=(
                ('2/0', tuple(box(120, -30, 260, 30).exterior.coords[:-1])),
                ('2/0', tuple(box(540, -30, 680, 30).exterior.coords[:-1])),
            ),
            reconstruction_box_order=('free', 'free'),
        )
        r0 = Reconstructor(m3, p3, cfg_base)
        try:
            f0 = r0.frame(np.zeros((3, 3)), diagnostics=False, _raw=True)
            unlocked = next(b for b in f0['between_blocks'] if not b.get('locked'))
            cfg_static = replace(cfg_base, reconstruction_between_overrides=((*unlocked['id'], STATIONARY),))
            r1 = Reconstructor(m3, p3, cfg_static, reference=r0, plan_pool=r0.plan_pool)
            try:
                f1 = r1.frame(np.zeros((3, 3)), diagnostics=False, _raw=True)
                with TemporaryDirectory() as tmp:
                    out = Path(tmp) / 'custom_between_static.dxf'
                    _, _, _, lu = _export_and_lines(d3, cache3, f1, roles3, out)
                    self.assertEqual(_nearest_rdl_layer(lu, 'L2_D0', bar3, unlocked['nominal'].representative_point())[0], 'L2_D0_B')
            finally:
                r1.close()
        finally:
            r0.close()

    def test_audit_p1_3_box_invalid_does_not_leak_moving_fragments(self):
        pad = box(-30, -100, 330, 100)
        shapes = {
            '127/0': [box(-150, -150, 450, 150)],
            '128/0': [box(-80, -80, 80, 80)],
            '1/0': [Point(0, 0).buffer(10)],
            '2/0': [pad],
            '3/0': [Point(300, 0).buffer(10)],
        }
        roles = {'127/0': '封装边框', '128/0': '芯片边框', '1/0': '运动过孔', '2/0': '固定RDL', '3/0': '固定过孔'}
        data, case, cache, model, params = _make_model(shapes, roles)
        cfg = ViewSettings(
            reconstruction_boxes=(('2/0', tuple(box(270, -30, 340, 30).exterior.coords[:-1])),),
            reconstruction_box_order=('free',),
        )
        r = Reconstructor(model, params, cfg)
        try:
            f0 = r.frame(np.zeros((1, 3)), diagnostics=False, _raw=True)
            self.assertTrue(all(q.get('box_invalid') for q in f0['pieces']))
            with TemporaryDirectory() as tmp:
                out = Path(tmp) / 'box_invalid.dxf'
                rep, _, ms, _ = _export_and_lines(data, cache, f0, roles, out)
                self.assertEqual(ms, {'PKG_REF', 'DIE1', 'L2_D0_B'})
                self.assertTrue(rep['topology']['L2_D0']['closed'])
        finally:
            r.close()

    def test_audit_p1_4_p1_5_p1_7_outline_id_die_swap_path_read_domains_and_missing_c(self):
        bar = box(-30, -15, 530, 15)
        shapes = {
            '127/0': [box(-150, -150, 650, 150)],
            '128/0': [box(-80, -80, 80, 80), box(420, -80, 580, 80)],
            '1/0': [Point(0, 0).buffer(10), Point(500, 0).buffer(10)],
            '2/0': [bar],
        }
        roles = {'127/0': '封装边框', '128/0': '芯片边框', '1/0': '运动过孔', '2/0': '固定RDL'}
        order = ['1/0', '2/0', '128/0', '127/0']
        data, case, cache, model, params = _make_model(shapes, roles, layer_order=order)
        r = Reconstructor(model, params, ViewSettings())
        try:
            f0 = r.frame(np.zeros((2, 3)), diagnostics=False, _raw=True)
            with TemporaryDirectory() as tmp:
                out = Path(tmp) / 'orig.dxf'
                meta = region_import.metadata_for(data, roles, order, params, ViewSettings(), list(data.layers), DxfSettings(), {})
                _export_and_lines(data, cache, f0, roles, out, edit_metadata=meta)
                c_orig, m_orig = region_import.read(out, with_metadata=True)
                self.assertIsNotNone(region_import.recover_metadata(m_orig, c_orig, data, roles, order, params, ViewSettings()))
                self.assertTrue(region_import.validate_rebuild(model, params, ViewSettings(), c_orig, DxfSettings(), {}, references=m_orig['references']))

                # Swap L2_D0_A_1 <-> L2_D0_A_2 in DXF: metadata recovery & rebuild validation MUST reject!
                swapped = Path(tmp) / 'swapped.dxf'
                txt = out.read_text(encoding='ascii')
                txt = txt.replace('L2_D0_A_1', '__TMP_A1__').replace('L2_D0_A_2', 'L2_D0_A_1').replace('__TMP_A1__', 'L2_D0_A_2')
                swapped.write_text(txt, encoding='ascii')
                c_swap, m_swap = region_import.read(swapped, with_metadata=True)
                self.assertIsNone(region_import.recover_metadata(m_swap, c_swap, data, roles, order, params, ViewSettings()))
                self.assertFalse(region_import.validate_rebuild(model, params, ViewSettings(), c_swap, DxfSettings(), {}, references=m_swap['references']))

                # Direct file-path read_domains preserves die_contours (P1-5).
                domains_by_path = region_import.read_domains(out, cache, roles, {}, 1.0, data.dbu_um)
                self.assertEqual(domains_by_path[('2/0', 0)][0], 'C')

                # Missing _C between A_1 and A_2 on one polygon must raise ValueError (P1-7).
                bad_dxf = Path(tmp) / 'missing_c.dxf'
                doc = ezdxf.new('R2010')
                doc.header['$INSUNITS'] = 13
                msp = doc.modelspace()
                msp.add_lwpolyline([(250, 15), (-30, 15), (-30, -15), (250, -15)], dxfattribs={'layer': 'L2_D0_A_1'})
                msp.add_lwpolyline([(250, 15), (530, 15), (530, -15), (250, -15)], dxfattribs={'layer': 'L2_D0_A_2'})
                doc.saveas(bad_dxf)
                with self.assertRaisesRegex(ValueError, '_C'):
                    region_import.read_domains(bad_dxf, cache, roles, {}, 1.0, data.dbu_um)
        finally:
            r.close()

    def test_audit_p1_6_endpoint_override_roundtrip_via_dxf_input(self):
        bar = box(-30, -15, 530, 15)
        shapes = {
            '127/0': [box(-150, -150, 650, 150)],
            '128/0': [box(-80, -80, 80, 80), box(420, -80, 580, 80)],
            '1/0': [Point(0, 0).buffer(10), Point(500, 0).buffer(10)],
            '2/0': [bar],
        }
        roles = {'127/0': '封装边框', '128/0': '芯片边框', '1/0': '运动过孔', '2/0': '固定RDL'}
        data, case, cache, model, params = _make_model(shapes, roles)
        r0 = Reconstructor(model, params, ViewSettings())
        try:
            f0 = r0.frame(np.zeros((2, 3)), diagnostics=False, _raw=True)
            ep_d2 = next(b for b in f0['endpoint_blocks'] if b.get('owner') == 1)
            cfg_pin = ViewSettings(reconstruction_endpoint_overrides=((*ep_d2['id'], STATIONARY),))
            r1 = Reconstructor(model, params, cfg_pin, reference=r0, plan_pool=r0.plan_pool)
            try:
                f1 = r1.frame(np.zeros((2, 3)), diagnostics=False, _raw=True)
                with TemporaryDirectory() as tmp:
                    out = Path(tmp) / 'ep_override.dxf'
                    snap_all = snapshot(data, cache, None, reconstruction=False)
                    nominal = dict(f1, pieces=[dict(q, regions=q['nominal_regions']) for q in f1['pieces']])
                    region_export.write_regions(snap_all, nominal, roles, out, settings=DxfSettings(), dbu=data.dbu_um, include_other=True)
                    d2, p2 = dxf_input.load(out, Path(tmp) / 'oas')
                    self.assertTrue(p2['settings']['reconstruction_endpoint_overrides'])
                    roles2 = dict(p2['roles'])
                    case2 = build_case(d2, roles2, layer_order=p2['layer_order'])
                    cache2 = GeometryCache(d2)
                    model2 = ContactModel(d2, case2, roles2, case2['connections'], cache2, parameters=params)
                    r2 = Reconstructor(model2, params, ViewSettings.from_dict(p2['settings']))
                    try:
                        f2 = r2.frame(np.zeros((2, 3)), diagnostics=False, _raw=True)
                        out2 = Path(tmp) / 'ep_override_rt.dxf'
                        _, _, ms2, lu2 = _export_and_lines(d2, cache2, f2, roles2, out2)
                        self.assertEqual(_nearest_rdl_layer(lu2, 'L2_D0', bar, Point(0, 0))[0], 'L2_D0_A_1')
                        self.assertEqual(_nearest_rdl_layer(lu2, 'L2_D0', bar, Point(500, 0))[0], 'L2_D0_B')
                        self.assertNotIn('L2_D0_A_2', ms2)
                    finally:
                        r2.close()
            finally:
                r1.close()
        finally:
            r0.close()

    def test_audit_p2_3_p2_4_non_abc_user_layers_partial_die_and_double_digit(self):
        with TemporaryDirectory() as tmp:
            # P2-3: non-ABC user layers named METAL_A_1 and METAL_A_2 must NOT merge into ABC 固定RDL.
            user_dxf = Path(tmp) / 'user_metal.dxf'
            doc = ezdxf.new('R2010')
            doc.header['$INSUNITS'] = 13
            msp = doc.modelspace()
            msp.add_lwpolyline([(0, 0), (50, 0), (50, 50), (0, 50)], close=True, dxfattribs={'layer': 'METAL_A_1'})
            msp.add_lwpolyline([(100, 0), (150, 0), (150, 50), (100, 50)], close=True, dxfattribs={'layer': 'METAL_A_2'})
            doc.saveas(user_dxf)
            _, p_usr = dxf_input.load(user_dxf, Path(tmp) / 'oas_usr')
            self.assertEqual(set(p_usr['dxf_layer_names'].values()), {'METAL_A_1', 'METAL_A_2'})
            self.assertNotIn('固定RDL', p_usr['roles'].values())

            # P2-4: partial chip-border export preserves canonical DIE2 index via die_centroids.
            die2 = box(350, 0, 450, 100)
            snap_part = Snapshot({'129/0': (die2.wkb,)}, 'TOP', None, 0)
            out_part = Path(tmp) / 'partial_die2.dxf'
            region_export.write_regions(
                snap_part, {'pieces': [], 'die_centroids': ((50.0, 50.0), (400.0, 50.0))},
                {'129/0': '芯片边框'}, out_part, settings=DxfSettings(),
            )
            self.assertEqual({e.dxf.layer for e in ezdxf.readfile(out_part).modelspace()}, {'DIE2'})

            # P2-6: 10-DIE layout (DIE1..DIE10, L10_D0_A_10) with region_auto_join=True.
            dies10 = tuple(box(i * 100, 0, i * 100 + 40, 40).wkb for i in range(10))
            cu10 = box(900, 60, 960, 80)
            snap10 = Snapshot({'128/0': dies10, '10/0': (cu10.wkb,)}, 'TOP', None, 0)
            rec10 = {'pieces': [dict(layer='10/0', die=9, regions={'A': shapely.Polygon(), 'B': shapely.Polygon(), 'C': cu10})]}
            out10 = Path(tmp) / 'ten_dies.dxf'
            rep10 = region_export.write_regions(
                snap10, rec10, {'128/0': '芯片边框', '10/0': '固定RDL'}, out10,
                settings=DxfSettings(region_auto_join=True),
            )
            ms10 = {e.dxf.layer for e in ezdxf.readfile(out10).modelspace()}
            self.assertIn('DIE10', ms10)
            self.assertIn('L10_D0_A_10', ms10)
            self.assertTrue(rep10['topology']['L10_D0']['closed'])
            self.assertTrue(rep10['topology']['DIE10']['closed'])

