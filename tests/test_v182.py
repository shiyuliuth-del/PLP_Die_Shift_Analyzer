"""V182 regression tests: every role in the layer stackup table supports multiple merged layers."""
import tempfile
import unittest
from pathlib import Path

import ezdxf
import gdstk
import numpy as np
import shapely
from shapely.geometry import Point, Polygon, box

from die_shift_studio.contact import ContactModel
from die_shift_studio.core import GDSData, Parameters, build_case, evaluate
from die_shift_studio.drc import GlobalDRC
from die_shift_studio.dxf_export import snapshot
from die_shift_studio.fast_preview import GeometryCache, PreviewEngine, check_frame
from die_shift_studio.ignored_motion import linked_fixed_vias
from die_shift_studio.layer_roles import ROLES
from die_shift_studio.measured_core import Session
from die_shift_studio.preview import default_motion, layer_owners
from die_shift_studio.project_reconcile import _die_summaries_from_data
from die_shift_studio.reconstruction import Reconstructor
from die_shift_studio.region_export import write_regions
from die_shift_studio.settings import ViewSettings
from die_shift_studio.space_map import package_map, space_maps
from die_shift_studio.stack import Connections
from die_shift_studio.width_analysis import WidthAnalyzer


def _arr(*geoms):
    return [np.asarray(g.exterior.coords) for g in geoms]


class TestV182MultiLayerRoles(unittest.TestCase):
    def test_multiple_moving_via_layers_merge_disjoint_and_all_stack_orders(self):
        """Two 运动过孔 layers (4/0 for DIE1, 14/0 for DIE2) merge in every order and drive full pipeline."""
        pkg = box(-2000, -1000, 2000, 1000)
        die1 = box(-1400, -400, -600, 400)
        die2 = box(600, -400, 1400, 400)
        v_d1 = Point(-1000, 0).buffer(15, quad_segs=16)
        v_d2 = Point(1000, 0).buffer(15, quad_segs=16)
        f_d1 = Point(-1000, 500).buffer(15, quad_segs=16)
        f_d2 = Point(1000, 500).buffer(15, quad_segs=16)
        rdl1 = box(-1040, -40, -960, 540)
        rdl2 = box(960, -40, 1040, 540)
        # Also include a trace bridging DIE1 (via on 4/0) and DIE2 (via on 14/0)
        v_b1 = Point(-800, -200).buffer(15, quad_segs=16)
        v_b2 = Point(800, -200).buffer(15, quad_segs=16)
        rdl_bridge = box(-840, -240, 840, -160)

        layers = {
            '1/0': _arr(pkg),
            '2/0': _arr(die1, die2),
            '4/0': _arr(v_d1, v_b1),
            '14/0': _arr(v_d2, v_b2),
            '5/0': _arr(rdl1, rdl2, rdl_bridge),
            '6/0': _arr(f_d1, f_d2),
        }
        roles = {
            '1/0': '封装边框',
            '2/0': '芯片边框',
            '4/0': '运动过孔',
            '14/0': '运动过孔',
            '5/0': '固定RDL',
            '6/0': '固定过孔',
        }
        orders = [
            ['6/0', '5/0', '4/0', '14/0', '2/0', '1/0'],
            ['6/0', '5/0', '14/0', '4/0', '2/0', '1/0'],
            ['4/0', '14/0', '5/0', '6/0', '2/0', '1/0'],
            ['5/0', '6/0', '4/0', '14/0', '2/0', '1/0'],
            ['5/0', '4/0', '6/0', '14/0', '2/0', '1/0'],
            ['4/0', '6/0', '14/0', '5/0', '2/0', '1/0'],
        ]
        for order in orders:
            with self.subTest(order=order):
                data = GDSData('multi_mvia.gds', 'mv1', 'TOP', ['TOP'], 0.001, layers, roles)
                case = build_case(data, roles, layer_order=order)
                con = case['connections']
                self.assertEqual(con.fixed_interfaces('4/0', 0), [('5/0', 0)])
                self.assertEqual(con.fixed_interfaces('4/0', 1), [('5/0', 2)])
                self.assertEqual(con.fixed_interfaces('14/0', 0), [('5/0', 1)])
                self.assertEqual(con.fixed_interfaces('14/0', 1), [('5/0', 2)])
                np.testing.assert_array_equal(case['ownership']['4/0'], [0, 0])
                np.testing.assert_array_equal(case['ownership']['14/0'], [1, 1])
                self.assertEqual(len(case['pins'][0]), 2)
                self.assertEqual(len(case['pins'][1]), 2)

        # Full reconstruction + region DXF + Session run on standard order
        data = GDSData('multi_mvia.gds', 'mv1', 'TOP', ['TOP'], 0.001, layers, roles)
        order = ['6/0', '5/0', '4/0', '14/0', '2/0', '1/0']
        case = build_case(data, roles, layer_order=order)
        p = Parameters(line_width_um=15, line_space_um=15, annulus_um=10,
                       multi_bound_x_um=15, multi_bound_y_um=15, bound_angle_deg=1)
        cache = GeometryCache(data)
        model = ContactModel(data, case, roles, case['connections'], cache, parameters=p)
        self.assertEqual(len(model.records), 4)
        cfg = ViewSettings()
        rec = Reconstructor(model, p, cfg)
        try:
            frame = rec.frame(np.array([[10.0, 0.0, 0.0], [-10.0, 0.0, 0.0]]))
            self.assertFalse(frame.get('hard_failures'))
            # All 3 traces (DIE1-only via 4/0, DIE2-only via 14/0, bridge via 4/0+14/0) have pieces
            piece_indices = {q['index'] for q in frame['pieces'] if q['layer'] == '5/0'}
            self.assertEqual(piece_indices, {0, 1, 2})
            with tempfile.TemporaryDirectory() as tmp:
                dxf_path = Path(tmp) / 'regions.dxf'
                snap = snapshot(data, cache)
                nom_frame = rec.frame(np.zeros((2, 3)))
                nominal = dict(nom_frame, pieces=[dict(q, regions=q['nominal_regions']) for q in nom_frame['pieces']])
                write_regions(snap, nominal, roles, dxf_path)
                doc = ezdxf.readfile(dxf_path)
                block_layers = {e.dxf.layer for b in doc.blocks for e in b if e.dxftype() == 'LWPOLYLINE'}
                self.assertIn('L5_D0_A_1', block_layers)
                self.assertIn('L5_D0_A_2', block_layers)
                self.assertIn('L5_D0_C', block_layers)
        finally:
            rec.close()

        # Measured Session also produces G_DIE_1 (with 4/0) and G_DIE_2 (with 14/0)
        sess = Session(data, case, roles, {k: default_motion(r) for k, r in roles.items()},
                       p, cfg, cache, export_layers=frozenset(layers))
        cells, _, _ = sess.die_cell_specs()
        self.assertIn('4/0', cells['G_DIE_1'][1])
        self.assertIn('14/0', cells['G_DIE_2'][1])

    def test_overlapping_moving_vias_across_two_layers_merge_without_false_pair_split(self):
        """Overlaid 运动过孔 polygons on 4/0 and 14/0 share a plane and do not falsely split same-DIE pad."""
        pkg = box(-1500, -1000, 1500, 1000)
        die = box(-600, -400, 600, 400)
        v1 = Point(0, 0).buffer(15, quad_segs=16)
        v2 = Point(5, 0).buffer(15, quad_segs=16)  # overlaps v1!
        f1 = Point(300, 0).buffer(15, quad_segs=16)
        trace_with_fix = box(-40, -35, 340, 35)
        pad_no_fix = box(-40, 160, 40, 240)
        v1_pad = Point(0, 200).buffer(15, quad_segs=16)
        v2_pad = Point(4, 200).buffer(15, quad_segs=16)  # overlaps v1_pad on same DIE!

        layers = {
            '1/0': _arr(pkg),
            '2/0': _arr(die),
            '4/0': _arr(v1, v1_pad),
            '14/0': _arr(v2, v2_pad),
            '5/0': _arr(trace_with_fix, pad_no_fix),
            '6/0': _arr(f1),
        }
        roles = {
            '1/0': '封装边框',
            '2/0': '芯片边框',
            '4/0': '运动过孔',
            '14/0': '运动过孔',
            '5/0': '固定RDL',
            '6/0': '固定过孔',
        }
        data = GDSData('ov_mvia.gds', 'ov1', 'TOP', ['TOP'], 0.001, layers, roles)
        case = build_case(data, roles, layer_order=['6/0', '5/0', '4/0', '14/0', '2/0', '1/0'])
        con = case['connections']
        # Overlapping vias on 4/0 and 14/0 are merged into the same plane component
        self.assertEqual(con.component('4/0', 0), con.component('14/0', 0))
        self.assertEqual(con.component('4/0', 1), con.component('14/0', 1))
        self.assertEqual(con.fixed_interfaces('4/0', 0), [('5/0', 0)])
        self.assertEqual(con.fixed_interfaces('14/0', 0), [('5/0', 0)])
        self.assertEqual(con.fixed_interfaces('4/0', 1), [('5/0', 1)])
        self.assertEqual(con.fixed_interfaces('14/0', 1), [('5/0', 1)])

        p = Parameters(line_width_um=15, line_space_um=15, annulus_um=10,
                       single_bound_x_um=15, single_bound_y_um=15, bound_angle_deg=1)
        cache = GeometryCache(data)
        model = ContactModel(data, case, roles, con, cache, parameters=p)
        cfg = ViewSettings()
        rec = Reconstructor(model, p, cfg)
        try:
            plans = rec._plans_for_all_poses(None)
            # Pad with 2 overlaid moving vias on same DIE must NOT be split into 2 opposing halves!
            pad_plans = [q for q in plans if (q['layer'], q['index']) == ('5/0', 1)]
            self.assertTrue(len(pad_plans) <= 1)
            self.assertFalse(any(q.get('paired_vias') for q in pad_plans))
            frame = rec.frame(np.array([[10.0, 0.0, 0.0]]))
            self.assertFalse(frame.get('hard_failures'))
            # Enclosure DRC checks BOTH 4/0 and 14/0 vias
            drc = GlobalDRC(model, p)
            drc_items = drc.frame(np.array([[10.0, 0.0, 0.0]]), frame['replacements'], cfg, None, pieces=frame['pieces'])
            self.assertFalse([q for q in drc_items if q['kind'] == '孔盘包围不足'])
            # WidthAnalyzer handles overlapping same-net vias cleanly
            wa = WidthAnalyzer(model, p, cfg)
            try:
                summary = wa.frame({'states': np.zeros((1, 3))})
                self.assertIsNotNone(summary)
            finally:
                wa.close()
        finally:
            rec.close()

    def test_multi_level_moving_vias_do_not_jump_intermediate_moving_rdl(self):
        """V1 [4/0, 14/0] and V0 [2/0, 12/0] separated by 3/0 (运动RDL) merge within each zone only."""
        pkg = box(-1500, -1000, 1500, 1000)
        die = box(-600, -400, 600, 400)
        v0_a = Point(-200, 0).buffer(10, quad_segs=12)
        v0_b = Point(200, 0).buffer(10, quad_segs=12)
        mrdl_a = box(-230, -30, -170, 130)
        mrdl_b = box(170, -30, 230, 130)
        v1_a = Point(-200, 100).buffer(10, quad_segs=12)
        v1_b = Point(200, 100).buffer(10, quad_segs=12)
        frdl = box(-240, -40, 240, 140)  # overlaps V0 in XY too, but separated in Z by 3/0!

        layers = {
            '1/0': _arr(pkg), '8/0': _arr(die),
            '5/0': _arr(frdl), '4/0': _arr(v1_a), '14/0': _arr(v1_b),
            '3/0': _arr(mrdl_a, mrdl_b), '2/0': _arr(v0_a), '12/0': _arr(v0_b),
        }
        roles = {
            '1/0': '封装边框', '8/0': '芯片边框',
            '5/0': '固定RDL', '4/0': '运动过孔', '14/0': '运动过孔',
            '3/0': '运动RDL', '2/0': '运动过孔', '12/0': '运动过孔',
        }
        order = ['5/0', '4/0', '14/0', '3/0', '2/0', '12/0', '8/0', '1/0']
        data = GDSData('mlvl.gds', 'ml1', 'TOP', ['TOP'], 0.001, layers, roles)
        case = build_case(data, roles, layer_order=order)
        con = case['connections']
        self.assertEqual(con.groups, [['5/0'], ['4/0', '14/0'], ['3/0'], ['2/0', '12/0']])
        self.assertEqual(con.fixed_interfaces('4/0', 0), [('5/0', 0)])
        self.assertEqual(con.fixed_interfaces('14/0', 0), [('5/0', 0)])
        # V0 layers below 3/0 (运动RDL) must NOT jump across 3/0 to 5/0!
        self.assertEqual(con.fixed_interfaces('2/0', 0), [])
        self.assertEqual(con.fixed_interfaces('12/0', 0), [])
        # Both V0 layers trace as chip terminals and anchor both V1 layers
        roots = con.summary()['chip_terminal_planes_by_die'][0]['layers']
        self.assertEqual(sorted(roots), ['12/0', '2/0'])
        np.testing.assert_array_equal(case['ownership']['4/0'], [0])
        np.testing.assert_array_equal(case['ownership']['14/0'], [0])

    def test_multiple_fixed_via_layers_merge_and_follow_together(self):
        """Two 固定过孔 layers (6/0 and 16/0) merge for landing, enclosure, and linked-via following."""
        pkg = box(-1500, -1000, 1500, 1000)
        die = box(-600, -400, 600, 400)
        mv1 = Point(-200, 0).buffer(15, quad_segs=16)
        mv2 = Point(200, 0).buffer(15, quad_segs=16)
        fv1 = Point(-200, 260).buffer(15, quad_segs=16)
        fv2 = Point(200, 260).buffer(15, quad_segs=16)
        fv2_ov = Point(206, 260).buffer(15, quad_segs=16)  # overlaps fv2 across 6/0 & 16/0
        rdl1 = box(-240, -40, -160, 300)
        rdl2 = box(160, -40, 240, 300)
        layers = {
            '1/0': _arr(pkg), '2/0': _arr(die),
            '4/0': _arr(mv1, mv2), '5/0': _arr(rdl1, rdl2),
            '6/0': _arr(fv1, fv2_ov), '16/0': _arr(fv2),
        }
        roles = {
            '1/0': '封装边框', '2/0': '芯片边框',
            '4/0': '运动过孔', '5/0': '固定RDL',
            '6/0': '固定过孔', '16/0': '固定过孔',
        }
        for order in (
            ['6/0', '16/0', '5/0', '4/0', '2/0', '1/0'],
            ['5/0', '4/0', '6/0', '16/0', '2/0', '1/0'],
        ):
            with self.subTest(order=order):
                data = GDSData('multi_fvia.gds', 'fv1', 'TOP', ['TOP'], 0.001, layers, roles)
                case = build_case(data, roles, layer_order=order)
                con = case['connections']
                self.assertEqual(len(case['fixed_via']), 3)
                # Both 6/0 and 16/0 connect directly to 5/0 (even across locally-empty 4/0!)
                link_pairs = {(q['upper'], q['lower']) for q in con.links}
                self.assertTrue(('6/0', '5/0') in link_pairs or ('5/0', '6/0') in link_pairs)
                self.assertTrue(('16/0', '5/0') in link_pairs or ('5/0', '16/0') in link_pairs)
                self.assertEqual(con.component('6/0', 1), con.component('16/0', 0))
                p = Parameters(line_width_um=15, line_space_um=15, annulus_um=10,
                               single_bound_x_um=15, single_bound_y_um=15, bound_angle_deg=1)
                cache = GeometryCache(data)
                model = ContactModel(data, case, roles, con, cache, parameters=p)
                cfg = ViewSettings(
                    reconstruction_ignored=(('5/0', 1),),
                    reconstruction_following=(('5/0', 1),),
                    reconstruction_fixed_via_mode='global',
                )
                rec = Reconstructor(model, p, cfg)
                try:
                    plans = rec._plans_for_all_poses(None)
                    attached = linked_fixed_vias(rec, plans)
                    self.assertIn(('6/0', 1), attached)
                    self.assertIn(('16/0', 0), attached)
                finally:
                    rec.close()

    def test_multiple_chip_border_layers_combine_and_deduplicate_cleanly(self):
        """Multiple 芯片边框 layers combine all dies, deduplicate identical copies, and reject partial overlap."""
        pkg = box(-2500, -1000, 2500, 1000)
        die1 = box(-2000, -300, -1200, 300)
        die2 = box(-400, -300, 400, 300)
        die3 = box(1200, -300, 2000, 300)
        # die2 appears on BOTH 2/0 and 12/0 (duplicate copy); die1 on 2/0; die3 on 12/0
        layers = {
            '1/0': _arr(pkg),
            '2/0': _arr(die1, die2),
            '12/0': _arr(die2, die3),
            '4/0': _arr(Point(-1600, 0).buffer(15), Point(0, 0).buffer(15), Point(1600, 0).buffer(15)),
            '5/0': _arr(box(-1640, -40, -1560, 40), box(-40, -40, 40, 40), box(1560, -40, 1640, 40)),
        }
        roles = {
            '1/0': '封装边框', '2/0': '芯片边框', '12/0': '芯片边框',
            '4/0': '运动过孔', '5/0': '固定RDL',
        }
        data = GDSData('multi_die.gds', 'md1', 'TOP', ['TOP'], 0.001, layers, roles)
        case = build_case(data, roles, layer_order=['5/0', '4/0', '2/0', '12/0', '1/0'])
        self.assertEqual(len(case['dies']), 3)
        np.testing.assert_array_equal(case['ownership']['4/0'], [0, 1, 2])
        # preview.layer_owners & fast_preview.BoundGeometry bind BOTH chip-border layers without StopIteration
        lo = layer_owners(data, case, {})
        np.testing.assert_array_equal(lo['2/0'], [0, 1])
        np.testing.assert_array_equal(lo['12/0'], [1, 2])
        cache = GeometryCache(data)
        bound = cache.bind(case, {}, list(layers))
        np.testing.assert_array_equal(bound.owners['2/0'], [0, 1])
        np.testing.assert_array_equal(bound.owners['12/0'], [1, 2])
        # project_reconcile matches deduplicated die count
        self.assertEqual(len(_die_summaries_from_data(data, roles)), 3)
        # Region DXF exports DIE1, DIE2, DIE3 cleanly (deduplicated)
        with tempfile.TemporaryDirectory() as tmp:
            dxf_path = Path(tmp) / 'multi_die.dxf'
            snap = snapshot(data, cache)
            write_regions(snap, {'pieces': [], 'die_centroids': [tuple(d.centroid.coords[0]) for d in case['dies']]}, roles, dxf_path)
            doc = ezdxf.readfile(dxf_path)
            die_layers = sorted(e.dxf.layer for e in doc.modelspace().query('LWPOLYLINE') if e.dxf.layer.startswith('DIE'))
            self.assertEqual(die_layers, ['DIE1', 'DIE2', 'DIE3'])

        # Partial overlap of two distinct chip borders across layers must still raise
        bad_layers = dict(layers)
        bad_layers['12/0'] = _arr(box(-200, -300, 600, 300))  # partially overlaps die2
        bad_data = GDSData('bad_die.gds', 'bd1', 'TOP', ['TOP'], 0.001, bad_layers, roles)
        with self.assertRaisesRegex(ValueError, '芯片边框存在面积重叠'):
            build_case(bad_data, roles)

    def test_multiple_package_border_layers_merge_overlapping_and_disjoint(self):
        """Multiple 封装边框 layers merge overlapping, duplicate, abutting, or disjoint regions."""
        die1 = box(-600, -300, -100, 300)
        die2 = box(100, -300, 600, 300)
        mv1 = Point(-350, 0).buffer(15, quad_segs=16)
        rdl1 = box(-390, -40, -310, 40)

        # Case A: Overlapping + duplicate package borders across 1/0 and 11/0
        pkg_left = box(-1000, -600, 200, 600)
        pkg_right = box(-200, -600, 1000, 600)
        layers_ov = {
            '1/0': _arr(pkg_left),
            '11/0': _arr(pkg_right),
            '2/0': _arr(die1, die2),
            '4/0': _arr(mv1),
            '5/0': _arr(rdl1),
        }
        roles = {'1/0': '封装边框', '11/0': '封装边框', '2/0': '芯片边框', '4/0': '运动过孔', '5/0': '固定RDL'}
        data_ov = GDSData('pkg_ov.gds', 'po1', 'TOP', ['TOP'], 0.001, layers_ov, roles)
        case_ov = build_case(data_ov, roles)
        self.assertEqual(case_ov['board'].geom_type, 'Polygon')
        self.assertTrue(case_ov['board'].equals(box(-1000, -600, 1000, 600)))

        # Region DXF merges both 封装边框 layers into one clean PKG_REF contour (no internal seam!)
        cache_ov = GeometryCache(data_ov)
        with tempfile.TemporaryDirectory() as tmp:
            dxf_path = Path(tmp) / 'pkg_ov.dxf'
            write_regions(snapshot(data_ov, cache_ov), {'pieces': []}, roles, dxf_path)
            doc = ezdxf.readfile(dxf_path)
            pkg_polys = [e for e in doc.modelspace().query('LWPOLYLINE') if e.dxf.layer == 'PKG_REF']
            self.assertEqual(len(pkg_polys), 1)
            coords = [(p[0], p[1]) for p in pkg_polys[0].get_points()]
            self.assertTrue(Polygon(coords).equals(box(-1000, -600, 1000, 600)))

        # Case B: Disjoint multi-region package borders across 1/0 and 11/0 -> MultiPolygon works end-to-end
        pkg_a = box(-1000, -600, -50, 600)
        pkg_b = box(50, -600, 1000, 600)
        layers_dj = dict(layers_ov, **{'1/0': _arr(pkg_a), '11/0': _arr(pkg_b)})
        data_dj = GDSData('pkg_dj.gds', 'pd1', 'TOP', ['TOP'], 0.001, layers_dj, roles)
        case_dj = build_case(data_dj, roles)
        self.assertEqual(case_dj['board'].geom_type, 'MultiPolygon')
        p = Parameters(line_width_um=15, line_space_um=15, annulus_um=10,
                       multi_bound_x_um=15, multi_bound_y_um=15, bound_angle_deg=1)
        res = evaluate(data_dj, roles, p)
        self.assertEqual(len(res['dies']), 2)
        cache_dj = GeometryCache(data_dj)
        model_dj = ContactModel(data_dj, case_dj, roles, case_dj['connections'], cache_dj, parameters=p)
        drc_dj = GlobalDRC(model_dj, p).frame(np.zeros((2, 3)), {}, ViewSettings(), None)
        self.assertIsInstance(drc_dj, list)
        sm = space_maps(model_dj, p, resolution=25)
        pm = package_map(sm, case_dj['board'], model_dj.bound.centers, np.zeros((2, 3)), resolution=25)
        self.assertTrue(pm['active'])

    def test_multiple_fixed_rdl_and_moving_rdl_disjoint_layers_connect_while_keeping_planes(self):
        """Consecutive same-role RDL layers connect locally-empty vias without shorting distinct RDL planes."""
        pkg = box(-2000, -1000, 2000, 1000)
        die1 = box(-1400, -400, -600, 400)
        die2 = box(600, -400, 1400, 400)
        # Disjoint moving RDL on 3/0 (DIE1) and 13/0 (DIE2)
        mrdl1 = box(-1050, -50, -950, 50)
        mrdl2 = box(950, -50, 1050, 50)
        mv1 = Point(-1000, 0).buffer(15, quad_segs=16)
        mv2 = Point(1000, 0).buffer(15, quad_segs=16)
        # Disjoint fixed RDL on 5/0 (DIE1) and 15/0 (DIE2), plus crossing traces at (0,0) on different nets
        frdl1 = box(-1040, -40, -960, 440)
        frdl1_cross = box(-200, -15, 200, 15)
        frdl2 = box(960, -40, 1040, 440)
        frdl2_cross = box(-15, -200, 15, 200)
        fv1 = Point(-1000, 400).buffer(15, quad_segs=16)
        fv2 = Point(1000, 400).buffer(15, quad_segs=16)

        layers = {
            '1/0': _arr(pkg), '2/0': _arr(die1, die2),
            '6/0': _arr(fv1, fv2),
            '5/0': _arr(frdl1, frdl1_cross),
            '15/0': _arr(frdl2, frdl2_cross),
            '4/0': _arr(mv1, mv2),
            '3/0': _arr(mrdl1),
            '13/0': _arr(mrdl2),
        }
        roles = {
            '1/0': '封装边框', '2/0': '芯片边框',
            '6/0': '固定过孔', '5/0': '固定RDL', '15/0': '固定RDL',
            '4/0': '运动过孔', '3/0': '运动RDL', '13/0': '运动RDL',
        }
        order = ['6/0', '5/0', '15/0', '4/0', '3/0', '13/0', '2/0', '1/0']
        data = GDSData('multi_rdl.gds', 'mr1', 'TOP', ['TOP'], 0.001, layers, roles)
        case = build_case(data, roles, layer_order=order)
        con = case['connections']
        # Moving via on 4/0 connects to BOTH 5/0 (DIE1) and 15/0 (DIE2)
        self.assertEqual(con.fixed_interfaces('4/0', 0), [('5/0', 0)])
        self.assertEqual(con.fixed_interfaces('4/0', 1), [('15/0', 0)])
        # Fixed via on 6/0 connects to BOTH 5/0 (DIE1) and 15/0 (DIE2)
        link_pairs = {(q['upper'], q['lower']) for q in con.links}
        self.assertIn(('6/0', '5/0'), link_pairs)
        self.assertIn(('6/0', '15/0'), link_pairs)
        # Moving via connects downward to BOTH 3/0 and 13/0, and both 3/0 & 13/0 seed DIE roots
        self.assertIn(('4/0', '3/0'), link_pairs)
        self.assertIn(('4/0', '13/0'), link_pairs)
        np.testing.assert_array_equal(case['ownership']['4/0'], [0, 1])
        # Crossing traces on separate RDL planes (5/0 vs 15/0) must NOT short-circuit in DRC!
        p = Parameters(line_width_um=15, line_space_um=15, annulus_um=10,
                       multi_bound_x_um=15, multi_bound_y_um=15, bound_angle_deg=1)
        cache = GeometryCache(data)
        model = ContactModel(data, case, roles, con, cache, parameters=p)
        drc_items = GlobalDRC(model, p).frame(np.zeros((2, 3)), {}, ViewSettings(), None)
        shorts = [q for q in drc_items if '短接' in q['kind'] or '线距' in q['kind']]
        self.assertFalse(shorts)

    def test_multiple_keepout_and_network_info_layers_merge(self):
        """Multiple 禁布区 layers (incl. empty) and multiple 网络信息 layers merge cleanly."""
        pkg = box(-1000, -1000, 1000, 1000)
        die = box(-400, -400, 400, 400)
        mv = Point(0, 0).buffer(15, quad_segs=16)
        rdl1 = box(-40, -40, 40, 200)
        rdl2 = box(200, -40, 280, 200)
        ko1 = box(-30, 100, 30, 150)  # intrudes rdl1
        ko2 = box(210, 100, 270, 150)  # intrudes rdl2
        layers = {
            '1/0': _arr(pkg), '2/0': _arr(die), '4/0': _arr(mv), '5/0': _arr(rdl1, rdl2),
            '90/0': _arr(ko1), '91/0': _arr(ko2), '92/0': [],
        }
        labels = {
            '50/0': [('VDD_A', 0.0, 0.0)],
            '51/0': [('GND_B', 240.0, 0.0)],
        }
        roles = {
            '1/0': '封装边框', '2/0': '芯片边框', '4/0': '运动过孔', '5/0': '固定RDL',
            '90/0': '禁布区', '91/0': '禁布区', '92/0': '禁布区',
        }
        data = GDSData('ko_net.gds', 'kn1', 'TOP', ['TOP'], 0.001, layers, roles, labels=labels)
        roles_full = dict(roles, **{'50/0': '网络信息', '51/0': '网络信息'})
        data.layers['50/0'] = []
        data.layers['51/0'] = []
        case = build_case(data, roles_full)
        self.assertEqual(len(case['obstacles']), 2)
        # Network info labels from BOTH 50/0 and 51/0 are merged
        lbl_names = set(case['connections'].network_catalogue.label_names.values())
        self.assertEqual(lbl_names, {'VDD_A', 'GND_B'})
        # Both keepout layers trigger violations in fast_preview and current_drc
        p = Parameters(line_width_um=15, line_space_um=15, annulus_um=10,
                       single_bound_x_um=15, single_bound_y_um=15, bound_angle_deg=1)
        cache = GeometryCache(data)
        model = ContactModel(data, case, roles_full, case['connections'], cache, parameters=p)
        drc = GlobalDRC(model, p).frame(np.zeros((1, 3)), {}, ViewSettings(), None)
        ko_hits = [q for q in drc if q['kind'] == '禁布区侵入']
        self.assertEqual(len(ko_hits), 2)
        bound = cache.bind(case, {k: default_motion(r) for k, r in roles_full.items()}, list(data.layers), p)
        frame_layers = bound.transform(np.zeros((1, 3)))
        chk = check_frame(bound, roles_full, p, None, np.zeros((1, 3)), frame_layers, 1,
                          connections=case['connections'], settings=ViewSettings())
        self.assertTrue(any('禁布区' in f['kind'] for f in chk['failures']))

    def test_gui_layer_table_allows_multi_layer_assignment_for_every_role(self):
        """In MainWindow, every role in ROLES can be assigned to multiple rows simultaneously."""
        import time
        from unittest.mock import patch
        from die_shift_studio.qt_compat import QtWidgets as W
        from die_shift_studio.gui import MainWindow

        def wait_win(app, win, timeout=15.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                app.processEvents()
                if win.worker is None and not win.preview_workers and win.preview_pending is None:
                    time.sleep(0.02)
                    app.processEvents()
                    if win.worker is None and not win.preview_workers and win.preview_pending is None:
                        return
                time.sleep(0.01)

        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gds_path = root / 'multi_roles.gds'
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TOP')
            top.add(gdstk.rectangle((-1000, -600), (200, 600), layer=1, datatype=0))
            top.add(gdstk.rectangle((-200, -600), (1000, 600), layer=11, datatype=0))
            top.add(gdstk.rectangle((-700, -250), (-200, 250), layer=2, datatype=0))
            top.add(gdstk.rectangle((-700, -250), (-200, 250), layer=12, datatype=0))  # duplicate single die
            top.add(gdstk.rectangle((-500, -15), (-470, 15), layer=4, datatype=0))
            top.add(gdstk.rectangle((-420, -15), (-390, 15), layer=14, datatype=0))
            top.add(gdstk.rectangle((-540, -50), (-350, 50), layer=5, datatype=0))
            lib.write_gds(str(gds_path))

            win = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None), \
                     patch.object(win, 'request_preview', lambda *a, **kw: None):
                    win.load_gds(str(gds_path))
                    wait_win(app, win)
                    self.assertIsNotNone(win.data)
                    # Assign multiple layers to the same role via combo boxes (never clears siblings)
                    for key, role in (
                        ('1/0', '封装边框'), ('11/0', '封装边框'),
                        ('2/0', '芯片边框'), ('12/0', '芯片边框'),
                        ('4/0', '运动过孔'), ('14/0', '运动过孔'),
                        ('5/0', '固定RDL'),
                    ):
                        win.role_boxes[key].setCurrentText(role)
                        app.processEvents()
                    roles_now = win.roles()
                    self.assertEqual(roles_now['1/0'], '封装边框')
                    self.assertEqual(roles_now['11/0'], '封装边框')
                    self.assertEqual(roles_now['2/0'], '芯片边框')
                    self.assertEqual(roles_now['12/0'], '芯片边框')
                    self.assertEqual(roles_now['4/0'], '运动过孔')
                    self.assertEqual(roles_now['14/0'], '运动过孔')
                    self.assertIsNotNone(win.case)
                    # Deduplicated single die -> 1 die, single_bound_x_um visible, 2 moving vias across 4/0 + 14/0
                    self.assertEqual(len(win.case['dies']), 1)
                    self.assertEqual(len(win.case['pins'][0]), 2)
                    self.assertFalse(win.fields['single_bound_x_um'].isHidden())
                    self.assertTrue(win.fields['multi_bound_x_um'].isHidden())

                    # Verify EVERY role in ROLES can be assigned to 2 rows simultaneously without mutual exclusion
                    for role in ROLES:
                        win.role_boxes['1/0'].setCurrentText(role)
                        win.role_boxes['11/0'].setCurrentText(role)
                        self.assertEqual(win.role_boxes['1/0'].currentText(), role)
                        self.assertEqual(win.role_boxes['11/0'].currentText(), role)
                    wait_win(app, win)
            finally:
                win._close_skip_autosave = True
                win.close()
                wait_win(app, win)

    def test_gui_changing_die_count_after_preview_frame_does_not_crash(self):
        """P0-1 regression: adding/removing a 2nd 芯片边框 layer after rendering a 1-die preview frame must not raise IndexError."""
        import time
        from unittest.mock import patch
        from die_shift_studio.qt_compat import QtWidgets as W
        from die_shift_studio.gui import MainWindow

        def wait_win(app, win, timeout=20.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                app.processEvents()
                if win.worker is None and not win.preview_workers and win.preview_pending is None:
                    time.sleep(0.02)
                    app.processEvents()
                    if win.worker is None and not win.preview_workers and win.preview_pending is None:
                        return
                time.sleep(0.01)

        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gds_path = root / 'two_die_switch.gds'
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TOP')
            top.add(gdstk.rectangle((-1500, -800), (1500, 800), layer=1, datatype=0))
            top.add(gdstk.rectangle((-900, -300), (-300, 300), layer=2, datatype=0))
            top.add(gdstk.rectangle((300, -300), (900, 300), layer=12, datatype=0))
            top.add(gdstk.rectangle((-620, -15), (-580, 15), layer=4, datatype=0))
            top.add(gdstk.rectangle((-660, -50), (-540, 50), layer=5, datatype=0))
            lib.write_gds(str(gds_path))

            win = MainWindow(jobs_dir=root / 'Jobs')
            errors = []
            win.error = lambda msg: errors.append(str(msg))
            try:
                with patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win.load_gds(str(gds_path))
                    wait_win(app, win)
                    for key, role in (('1/0', '封装边框'), ('2/0', '芯片边框'), ('12/0', '不参与'),
                                      ('4/0', '运动过孔'), ('5/0', '固定RDL')):
                        win.role_boxes[key].setCurrentText(role)
                        app.processEvents()
                    wait_win(app, win)
                    self.assertEqual(len(win.case['dies']), 1)
                    self.assertIsNotNone(win.current_frame)
                    self.assertEqual(len(win.current_frame['states']), 1)

                    # Now add 12/0 as a 2nd 芯片边框 -> transitions 1 die -> 2 dies with active preview!
                    win.role_boxes['12/0'].setCurrentText('芯片边框')
                    wait_win(app, win)
                    self.assertEqual(len(win.case['dies']), 2)
                    self.assertFalse(errors, errors)
                    self.assertIsNotNone(win.current_frame)
                    self.assertEqual(len(win.current_frame['states']), 2)

                    # Remove 12/0 back to 不参与 -> transitions 2 dies -> 1 die cleanly!
                    win.role_boxes['12/0'].setCurrentText('不参与')
                    wait_win(app, win)
                    self.assertEqual(len(win.case['dies']), 1)
                    self.assertFalse(errors, errors)

                    # Remove 2/0 -> 0 dies (self.case is None) cleanly removes die labels!
                    win.role_boxes['2/0'].setCurrentText('不参与')
                    wait_win(app, win)
                    self.assertIsNone(win.case)
                    self.assertEqual(win.die_labels, [])
                    self.assertFalse(errors, errors)
            finally:
                win._close_skip_autosave = True
                win.close()
                wait_win(app, win)

    def test_stack_audit_fixes_bottom_up_barrier_mixed_rdl_fanin_and_moving_rdl(self):
        """P1-1..P1-4 regressions: bottom-up _fixed_below barrier, mixed RDL datatypes, Fan-In 固定过孔, crossing 运动RDL."""
        # P1-1: Bottom-up order must never let V0 jump across locally-empty 3/0 (运动RDL) to 5/0 (固定RDL)
        pkg = box(-1500, -1000, 1500, 1000)
        die = box(-600, -400, 600, 400)
        v0_a = Point(-200, 0).buffer(10, quad_segs=12)
        v0_b = Point(200, 0).buffer(10, quad_segs=12)  # no 3/0 above this XY!
        mrdl_a = box(-230, -30, -170, 130)
        v1_a = Point(-200, 100).buffer(10, quad_segs=12)
        frdl = box(-240, -40, 240, 140)
        layers_p11 = {
            '1/0': _arr(pkg), '8/0': _arr(die),
            '2/0': _arr(v0_a), '12/0': _arr(v0_b), '3/0': _arr(mrdl_a),
            '4/0': _arr(v1_a), '14/0': [], '5/0': _arr(frdl),
        }
        roles_p11 = {
            '1/0': '封装边框', '8/0': '芯片边框',
            '2/0': '运动过孔', '12/0': '运动过孔', '3/0': '运动RDL',
            '4/0': '运动过孔', '14/0': '运动过孔', '5/0': '固定RDL',
        }
        order_p11 = ['2/0', '12/0', '3/0', '4/0', '14/0', '5/0', '8/0', '1/0']
        con_p11 = build_case(GDSData('p11.gds', 'p11', 'TOP', ['TOP'], 0.001, layers_p11, roles_p11), roles_p11, layer_order=order_p11)['connections']
        self.assertEqual(con_p11.fixed_interfaces('12/0', 0), [])
        self.assertEqual(con_p11.fixed_interfaces('2/0', 0), [])
        self.assertEqual(con_p11.fixed_interfaces('4/0', 0), [('5/0', 0)])

        # P1-2: Mixed 运动RDL (5/0) + 固定RDL (5/1) on same GDS layer number stay in distinct role groups
        layers_p12 = {
            '1/0': _arr(pkg), '2/0': _arr(die),
            '5/0': _arr(box(-300, -30, -100, 30)),
            '5/1': _arr(box(-50, -30, 50, 30)),
            '15/0': _arr(box(150, -30, 250, 30)),
            '4/0': _arr(Point(0, 0).buffer(10, quad_segs=12)),
        }
        roles_p12 = {'1/0': '封装边框', '2/0': '芯片边框', '5/0': '运动RDL', '5/1': '固定RDL', '15/0': '固定RDL', '4/0': '运动过孔'}
        con_p12 = build_case(GDSData('p12.gds', 'p12', 'TOP', ['TOP'], 0.001, layers_p12, roles_p12), roles_p12, layer_order=['5/0', '5/1', '15/0', '4/0', '2/0', '1/0'])['connections']
        self.assertEqual(con_p12.fixed_interfaces('4/0', 0), [('5/1', 0)])

        # P1-3: Fan-In 固定过孔 inside DIE must NOT hijack terminal_planes_by_die from 运动过孔
        layers_p13 = {
            '1/0': _arr(pkg), '2/0': _arr(die),
            '5/0': _arr(box(-650, -100, 200, 100)),
            '4/0': _arr(Point(-200, 0).buffer(12), Point(-595, 0).buffer(12)),  # 2nd straddles DIE border!
            '6/0': _arr(Point(0, 0).buffer(12)),  # Fan-In fixed via inside DIE!
            '14/0': _arr(Point(-100, 0).buffer(12)),
        }
        roles_p13 = {'1/0': '封装边框', '2/0': '芯片边框', '5/0': '固定RDL', '4/0': '运动过孔', '6/0': '固定过孔', '14/0': '运动过孔'}
        case_p13 = build_case(GDSData('p13.gds', 'p13', 'TOP', ['TOP'], 0.001, layers_p13, roles_p13), roles_p13, layer_order=['5/0', '4/0', '6/0', '14/0', '2/0', '1/0'])
        roots_p13 = case_p13['connections'].terminal_planes_by_die[0]['layers']
        self.assertEqual(sorted(roots_p13), ['14/0', '4/0'])
        self.assertEqual(case_p13['connections'].possible_owners['4/0'][1], (0,))

        # P1-4: Crossing traces on consecutive 运动RDL layers (3/0 for DIE1, 13/0 for DIE2) preserve per-DIE ownership
        die1 = box(-600, -300, -100, 300)
        die2 = box(100, -300, 600, 300)
        layers_p14 = {
            '1/0': _arr(pkg), '2/0': _arr(die1, die2),
            '5/0': _arr(box(-400, -25, 400, 25)),
            '4/0': _arr(Point(-300, 0).buffer(10), Point(300, 0).buffer(10)),
            '3/0': _arr(box(-320, -20, 40, 20)),   # DIE 1 fanout crossing (0, 0)
            '13/0': _arr(box(-40, -20, 320, 20)),  # DIE 2 fanout crossing (0, 0)
        }
        roles_p14 = {'1/0': '封装边框', '2/0': '芯片边框', '5/0': '固定RDL', '4/0': '运动过孔', '3/0': '运动RDL', '13/0': '运动RDL'}
        case_p14 = build_case(GDSData('p14.gds', 'p14', 'TOP', ['TOP'], 0.001, layers_p14, roles_p14), roles_p14, layer_order=['5/0', '4/0', '3/0', '13/0', '2/0', '1/0'])
        np.testing.assert_array_equal(case_p14['ownership']['3/0'], [0])
        np.testing.assert_array_equal(case_p14['ownership']['13/0'], [1])
        np.testing.assert_array_equal(case_p14['ownership']['4/0'], [0, 1])

    def test_width_analysis_coalesces_overlaid_multi_layer_moving_vias_and_core_helpers(self):
        """P2-1..P2-3 regressions: overlaid 运动过孔 coalesce to 1 Wall/channel; invalid ring & dedup_chip_borders."""
        from die_shift_studio.core import dedup_chip_borders, match_die_index

        pkg = box(-1000, -600, 1000, 600)
        die = box(-400, -300, 400, 300)
        v_left = Point(-100, 0).buffer(15, quad_segs=16)
        v_right = Point(100, 0).buffer(15, quad_segs=16)
        pad_l = Point(-100, 0).buffer(30, quad_segs=24)
        pad_r = Point(100, 0).buffer(30, quad_segs=24)
        mid_trace = box(-15, -200, 15, 200)
        v_mid = Point(0, -180).buffer(10, quad_segs=16)
        layers = {
            '1/0': _arr(pkg), '2/0': _arr(die),
            '4/0': _arr(v_left, v_right, v_mid),
            '14/0': _arr(v_left, v_right),  # exact overlaid duplicates!
            '5/0': _arr(pad_l, pad_r, mid_trace),
        }
        roles = {'1/0': '封装边框', '2/0': '芯片边框', '4/0': '运动过孔', '14/0': '运动过孔', '5/0': '固定RDL'}
        data = GDSData('wa_ov.gds', 'wa1', 'TOP', ['TOP'], 0.001, layers, roles)
        case = build_case(data, roles, layer_order=['5/0', '4/0', '14/0', '2/0', '1/0'])
        p = Parameters(line_width_um=15, line_space_um=15, annulus_um=10,
                       single_bound_x_um=15, single_bound_y_um=15, bound_angle_deg=0)
        cache = GeometryCache(data)
        model = ContactModel(data, case, roles, case['connections'], cache, parameters=p)
        wa = WidthAnalyzer(model, p, ViewSettings())
        try:
            plane = next(iter(wa.planes.values()))
            moving_walls = [w for w in plane['walls'] if w.kind == '运动过孔孔盘']
            # 3 unique via positions -> 3 Walls, NOT 5!
            self.assertEqual(len(moving_walls), 3)
            # Overlaid via pair walls carry both layer refs
            self.assertEqual(sum(len(w.refs) == 2 for w in moving_walls), 2)
        finally:
            wa.close()

        # P2-2 & P2-3: match_die_index handles invalid bowtie/self-touching polygon; dedup_chip_borders deduplicates
        bowtie = Polygon([(0, 0), (10, 10), (10, 0), (0, 10), (0, 0)])
        self.assertEqual(match_die_index(bowtie, [box(-100, -100, 100, 100)], 0.001), -2)
        dup_data = GDSData('dup_die.gds', 'dd1', 'TOP', ['TOP'], 0.001,
                           {'2/0': _arr(die), '12/0': _arr(die)}, {'2/0': '芯片边框', '12/0': '芯片边框'})
        self.assertEqual(len(dedup_chip_borders(dup_data, {'2/0': '芯片边框', '12/0': '芯片边框'})), 1)


class TestV182ManualBoxFidelity(unittest.TestCase):
    @staticmethod
    def _make_mesh_engine(shapes, cfg=None):
        from die_shift_studio.gds_merge import merge_import
        p = Parameters(single_bound_x_um=10, single_bound_y_um=10, multi_bound_x_um=10, multi_bound_y_um=10,
                       bound_angle_deg=0.5, line_width_um=10, line_space_um=10, annulus_um=5,
                       package_clearance_um=10, target_nsigma=0)
        roles = dict(zip(shapes, ('封装边框', '芯片边框', '运动RDL', '运动过孔', '固定RDL', '固定过孔')))
        layers = {k: [np.asarray(g.exterior.coords) for g in v] for k, v in shapes.items()}
        d = merge_import(GDSData('v182_m2m.gds', 'v182_m2m', 'TOP', ['TOP'], 0.001, layers, roles))
        c = build_case(d, roles, layer_order=['6/0', '5/0', '4/0', '3/0'])
        e = PreviewEngine(GeometryCache(d), c, roles, {}, p, None, c['connections'])
        e.configure_reconstruction(True, cfg or ViewSettings(reconstruction_auto=False))
        return e

    @staticmethod
    def _verts(x0, y0, x1, y1):
        return tuple(map(tuple, box(x0, y0, x1, y1).exterior.coords[:-1]))

    @staticmethod
    def _zone_sig(pieces, ref):
        out = []
        for q in pieces:
            if (q['layer'], q['index']) != ref:
                continue
            a = q['nominal_regions']['A']
            out.append((
                'EMPTY' if a.is_empty else tuple(round(v, 1) for v in a.bounds),
                bool(q.get('box_invalid')),
            ))
        return sorted(out, key=str)

    def test_many_to_many_holed_mesh_preserves_exact_boxes_in_draft_and_formal(self):
        """3x3 holed mesh with 3 manual boxes: draft preview == formal compute, exact boundaries, valid posed copper."""
        from dataclasses import replace
        from die_shift_studio.reconstruction_zones import live_serial

        bars = [
            box(-30, -180, 430, -140), box(-30, -20, 430, 20), box(-30, 140, 430, 180),
            box(60, -180, 100, 180), box(300, -180, 340, 180),
        ]
        shapes = {
            '127/0': [box(-200, -300, 600, 300)],
            '128/0': [box(-80, -220, 50, 220)],
            '3/0': [Point(0, y).buffer(16) for y in (-160, 0, 160)],
            '4/0': [Point(0, y).buffer(8) for y in (-160, 0, 160)],
            '5/0': bars,
            '6/0': [Point(400, y).buffer(8) for y in (-160, 0, 160)],
        }
        ref = ('5/0', 0)
        zero = np.zeros((1, 3))
        shift = np.array([[5.0, -5.0, np.deg2rad(0.5)]])
        boxes_spec = (
            self._verts(170, -190, 230, -130),
            self._verts(170, -30, 230, 30),
            self._verts(170, 130, 230, 190),
        )
        expected = [
            ((170.0, -180.0, 230.0, -140.0), False),
            ((170.0, -20.0, 230.0, 20.0), False),
            ((170.0, 140.0, 230.0, 180.0), False),
        ]
        e = self._make_mesh_engine(shapes)
        try:
            f0 = e.frame(zero)
            r0 = e.reconstructor
            pool = r0.plan_pool
            for mode in ('free', 'aligned'):
                field = 'reconstruction_boxes' if mode == 'free' else 'reconstruction_angle_boxes'
                cfg = replace(
                    ViewSettings(reconstruction_auto=False, reconstruction_box_mode=mode),
                    reconstruction_ignored=(ref,),
                    reconstruction_box_order=(mode,) * 3,
                    **{field: tuple(('5/0', b) for b in boxes_spec)},
                )
                draft = live_serial(r0, cfg, f0, ref, draft=True)['reconstruction']
                rf = Reconstructor(r0.model, r0.p, cfg, plan_pool=pool)
                try:
                    formal = rf.frame(zero, targets={ref}, diagnostics=False)
                    posed = rf.frame(shift, targets={ref}, diagnostics=False)
                    ds = self._zone_sig(draft['pieces'], ref)
                    fs = self._zone_sig(formal['pieces'], ref)
                    self.assertEqual(ds, expected, mode)
                    self.assertEqual(fs, expected, mode)
                    self.assertFalse(posed['hard_failures'], mode)
                finally:
                    rf.close()
        finally:
            e.close()

    def test_many_to_many_staggered_4x4_and_tree_preserve_exact_boxes_without_shift(self):
        """4x4 staggered holed mesh and 3x3 non-holed tree keep exact user boxes across draft & formal."""
        from dataclasses import replace
        from die_shift_studio.reconstruction_zones import live_serial

        ref = ('5/0', 0)
        zero = np.zeros((1, 3))
        shift = np.array([[5.0, -5.0, np.deg2rad(0.5)]])

        # 1. 4x4 3-arm holed mesh with staggered boxes
        bars2 = [box(-30, -180, 100, 180), box(300, -180, 430, 180),
                 box(80, -165, 320, -125), box(80, -25, 320, 25), box(80, 125, 320, 165)]
        shapes2 = {
            '127/0': [box(-200, -300, 600, 300)],
            '128/0': [box(-80, -220, 50, 220)],
            '3/0': [Point(0, y).buffer(16) for y in (-150, -50, 50, 150)],
            '4/0': [Point(0, y).buffer(8) for y in (-150, -50, 50, 150)],
            '5/0': bars2,
            '6/0': [Point(400, y).buffer(8) for y in (-150, -50, 50, 150)],
        }
        boxes2 = (self._verts(120, -175, 160, -115), self._verts(180, -35, 220, 35), self._verts(240, 115, 280, 175))
        exp2 = [
            ((120.0, -165.0, 160.0, -125.0), False),
            ((180.0, -25.0, 220.0, 25.0), False),
            ((240.0, 125.0, 280.0, 165.0), False),
        ]
        e2 = self._make_mesh_engine(shapes2)
        try:
            f0 = e2.frame(zero); r0 = e2.reconstructor; pool = r0.plan_pool
            for mode in ('free', 'aligned'):
                field = 'reconstruction_boxes' if mode == 'free' else 'reconstruction_angle_boxes'
                cfg = replace(ViewSettings(reconstruction_auto=False, reconstruction_box_mode=mode),
                              reconstruction_ignored=(ref,), reconstruction_box_order=(mode,) * 3,
                              **{field: tuple(('5/0', b) for b in boxes2)})
                draft = live_serial(r0, cfg, f0, ref, draft=True)['reconstruction']
                rf = Reconstructor(r0.model, r0.p, cfg, plan_pool=pool)
                try:
                    formal = rf.frame(zero, targets={ref}, diagnostics=False)
                    posed = rf.frame(shift, targets={ref}, diagnostics=False)
                    self.assertEqual(self._zone_sig(draft['pieces'], ref), exp2, mode)
                    self.assertEqual(self._zone_sig(formal['pieces'], ref), exp2, mode)
                    self.assertFalse(posed['hard_failures'], mode)
                finally:
                    rf.close()
        finally:
            e2.close()

        # 2. 3x3 non-holed tree (3 left boxes + 2 diagonal boxes in aligned mode must not swallow trunk)
        bars_d = [
            box(-190, -170, -30, -130), box(-190, -20, -30, 20), box(-190, 130, -30, 170),
            box(-50, -170, 50, 170),
            box(30, -170, 190, -130), box(30, -20, 190, 20), box(30, 130, 190, 170),
        ]
        shapes_d = {
            '127/0': [box(-300, -300, 300, 300)],
            '128/0': [box(-220, -200, -100, 200)],
            '3/0': [Point(-160, y).buffer(16) for y in (-150, 0, 150)],
            '4/0': [Point(-160, y).buffer(8) for y in (-150, 0, 150)],
            '5/0': bars_d,
            '6/0': [Point(160, y).buffer(8) for y in (-150, 0, 150)],
        }
        boxes_l3 = (self._verts(-120, -180, -70, -120), self._verts(-120, -30, -70, 30), self._verts(-120, 120, -70, 180))
        exp_l3 = [
            ((-120.0, -170.0, -70.0, -130.0), False),
            ((-120.0, -20.0, -70.0, 20.0), False),
            ((-120.0, 130.0, -70.0, 170.0), False),
        ]
        boxes_diag = (self._verts(-120, -180, -70, -120), self._verts(70, 120, 120, 180))
        exp_diag = [((-120.0, -170.0, -70.0, -130.0), False), ((70.0, 130.0, 120.0, 170.0), False)]
        ed = self._make_mesh_engine(shapes_d)
        try:
            f0 = ed.frame(zero); r0 = ed.reconstructor; pool = r0.plan_pool
            for boxes_spec, exp in ((boxes_l3, exp_l3), (boxes_diag, exp_diag)):
                for mode in ('free', 'aligned'):
                    field = 'reconstruction_boxes' if mode == 'free' else 'reconstruction_angle_boxes'
                    cfg = replace(ViewSettings(reconstruction_auto=False, reconstruction_box_mode=mode),
                                  reconstruction_ignored=(ref,), reconstruction_box_order=(mode,) * len(boxes_spec),
                                  **{field: tuple(('5/0', b) for b in boxes_spec)})
                    draft = live_serial(r0, cfg, f0, ref, draft=True)['reconstruction']
                    rf = Reconstructor(r0.model, r0.p, cfg, plan_pool=pool)
                    try:
                        formal = rf.frame(zero, targets={ref}, diagnostics=False)
                        self.assertEqual(self._zone_sig(draft['pieces'], ref), exp)
                        self.assertEqual(self._zone_sig(formal['pieces'], ref), exp)
                    finally:
                        rf.close()
        finally:
            ed.close()

    def test_xd46_many_to_many_manual_boxes_stay_identical_between_draft_and_formal(self):
        """Real XD46_SC9211 ('15/0', 1) 3x3 many-to-many polygon keeps exact user box boundaries in draft and formal."""
        import json
        from dataclasses import replace
        from die_shift_studio.core import read_gds
        from die_shift_studio.gds_merge import restore_project_geometry
        from die_shift_studio.project import normalize_project
        from die_shift_studio.reconstruction_zones import live_serial

        root = Path(__file__).resolve().parents[1]
        jp = sorted((root / 'Jobs' / 'XD46_SC9211').glob('*.dshift.json'))[0]
        proj = normalize_project(json.loads(jp.read_text(encoding='utf-8')))
        data, proj = restore_project_geometry(read_gds(jp.parent / proj['gds_path'], proj['top_cell']), proj)
        roles = proj['roles']
        case = build_case(data, roles, layer_order=proj['layer_order'])
        gc = GeometryCache(data)
        p = Parameters.from_dict(proj['parameters'])
        base_s = ViewSettings.from_dict(proj['settings'])
        ref = ('15/0', 1)
        e = PreviewEngine(gc, case, roles, {}, p, None, case['connections'])
        try:
            e.configure_reconstruction(True, replace(base_s, reconstruction_auto=False))
            r0 = e.reconstructor
            r0.vias_by_target = {ref: r0.vias_by_target[ref]}
            zero = np.zeros((len(case['dies']), 3))
            f0 = r0.frame(zero, targets={ref}, diagnostics=False)
            ap = [q for q in f0['pieces'] if (q['layer'], q['index']) == ref and not q['nominal_regions']['A'].is_empty]
            self.assertEqual(len(ap), 2)
            xboxes = []
            for q in ap:
                x0, y0, x1, y1 = q['nominal_regions']['A'].bounds
                cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                w, h = max(x1 - x0, 40.0), max(y1 - y0, 40.0)
                b = box(cx - w * 0.25, y0 - 15, cx + w * 0.25, y1 + 15) if w >= h else box(x0 - 15, cy - h * 0.25, x1 + 15, cy + h * 0.25)
                xboxes.append((ref[0], tuple(map(tuple, b.exterior.coords[:-1]))))
            pool = r0.plan_pool
            for mode in ('free', 'aligned'):
                field = 'reconstruction_boxes' if mode == 'free' else 'reconstruction_angle_boxes'
                cfg = replace(base_s, reconstruction_auto=False, reconstruction_box_mode=mode,
                              reconstruction_ignored=(ref,), reconstruction_box_order=(mode,) * len(xboxes),
                              **{field: tuple(xboxes)})
                draft = live_serial(r0, cfg, dict(states=zero, reconstruction=f0), ref, draft=True)['reconstruction']
                rf = Reconstructor(r0.model, r0.p, cfg, plan_pool=pool)
                rf.vias_by_target = {ref: r0.vias_by_target[ref]}
                try:
                    formal = rf.frame(zero, targets={ref}, diagnostics=False)
                    ds = self._zone_sig(draft['pieces'], ref)
                    fs = self._zone_sig(formal['pieces'], ref)
                    self.assertEqual(ds, fs, mode)
                    self.assertEqual(len(fs), 2, mode)
                    self.assertFalse(any(x[0] == 'EMPTY' or x[1] for x in fs), fs)
                finally:
                    rf.close()
        finally:
            e.close()

    def test_zone_limits_protects_manual_zone_over_auto_and_uses_minimal_local_shift(self):
        """User manual zone beats automatic zones and larger refits; real manual-manual collision trims minimally."""
        from types import SimpleNamespace
        from die_shift_studio.reconstruction_route import RoutePlan
        from die_shift_studio.zone_limits import first_conflict, resolve

        source = box(0, -10, 200, 10)
        route1 = RoutePlan('5/0', 0, 0, (('4/0', 0),), source, shapely.LineString([(0, 0), (200, 0)]),
                           shapely.Polygon(), (), 0.001, 0.0, cut_mode='manual')
        route1.identity = 'r1'
        route2 = RoutePlan('5/0', 0, 0, (('4/0', 1),), source, shapely.LineString([(0, 0), (200, 0)]),
                           shapely.Polygon(), (), 0.001, 0.0, cut_mode='manual')
        route2.identity = 'r2'

        # 1. Exact manual zone (small) vs automatic zone (much larger): exact manual MUST stay 100% unmoved!
        manual_part = route1.partition(80.0, 100.0, tight=True)
        auto_part = route2.partition(40.0, 160.0, tight=True)
        entries = [
            dict(layer='5/0', index=0, owner=0, plan=route1, boxed=True, serial_explicit=True, merged_part=manual_part),
            dict(layer='5/0', index=0, owner=0, plan=route2, boxed=False, serial_explicit=False, merged_part=auto_part),
        ]
        solver = SimpleNamespace(tol=0.001, interval=lambda e: (e['merged_part'], bool(e.get('serial_explicit'))))
        resolved = resolve(solver, entries)
        kept_manual = [e for e in resolved if e['plan'] is route1]
        self.assertEqual(len(kept_manual), 1)
        self.assertAlmostEqual(kept_manual[0]['merged_part']['a'], 80.0, places=4)
        self.assertAlmostEqual(kept_manual[0]['merged_part']['b'], 100.0, places=4)

        # 2. Two colliding manual zones (overlap by 2 um): first stays exact, second shifts locally by <= 5%!
        m1 = route1.partition(50.0, 100.0, tight=True)
        m2 = route2.partition(98.0, 150.0, tight=True)
        entries2 = [
            dict(layer='5/0', index=0, owner=0, plan=route1, boxed=True, serial_explicit=True, merged_part=m1),
            dict(layer='5/0', index=0, owner=0, plan=route2, boxed=True, serial_explicit=True, merged_part=m2),
        ]
        resolved2 = resolve(solver, entries2)
        self.assertEqual(len(resolved2), 2)
        p1, p2 = resolved2[0]['merged_part'], resolved2[1]['merged_part']
        self.assertIsNone(first_conflict([p1, p2], 0.001))
        # One stays exact (the larger m2 52 um vs 50 um, or m1); the trimmed one shifts by <= 5% (<= 2.6 um)!
        shifts = sorted([abs(p1['a'] - 50.0) + abs(p1['b'] - 100.0), abs(p2['a'] - 98.0) + abs(p2['b'] - 150.0)])
        self.assertAlmostEqual(shifts[0], 0.0, places=4)
        self.assertLessEqual(shifts[1], 3.0)

    def test_round2_audit_p1_1_dedup_chip_borders_fast_and_bowtie_safe(self):
        """P1-1: dedup_chip_borders is O(N log N) with limit and GUI apply_automatic catches bowtie ValueError."""
        import time
        from die_shift_studio.qt_compat import QtWidgets as W
        from die_shift_studio.core import dedup_chip_borders
        from die_shift_studio.gui import MainWindow

        # 1,500 disjoint squares must deduplicate well under 2 seconds (was >45s O(N^2))
        sq = [np.asarray(box(i * 20, 0, i * 20 + 10, 10).exterior.coords) for i in range(1500)]
        roles = {'2/0': '芯片边框'}
        d_dense = GDSData('dense.gds', 'dense', 'TOP', ['TOP'], 0.001, {'2/0': sq}, roles)
        t0 = time.perf_counter()
        self.assertEqual(len(dedup_chip_borders(d_dense, roles, limit=257)), 257)
        self.assertEqual(len(dedup_chip_borders(d_dense, roles, limit=2)), 2)
        self.assertEqual(len(dedup_chip_borders(d_dense, roles)), 1500)
        self.assertLess(time.perf_counter() - t0, 3.0)

        # Bowtie contour in 芯片边框 with self.case is None must not raise out of apply_automatic()
        bowtie = np.array([[0.0, 0.0], [10.0, 10.0], [10.0, 0.0], [0.0, 10.0], [0.0, 0.0]])
        app = W.QApplication.instance() or W.QApplication([])
        win = MainWindow()
        try:
            win.data = GDSData('bt.gds', 'bt', 'TOP', ['TOP'], 0.001, {'2/0': [bowtie]}, {'2/0': '芯片边框'})
            win.case = None
            win.roles = lambda: {'2/0': '芯片边框'}
            win.apply_automatic()  # must not raise ValueError
        finally:
            win.data = None
            win._close_skip_autosave = True
            win.close()
            app.processEvents()

    def test_round2_audit_p1_2_non_crossing_box_keeps_sibling_branch_and_moving_via(self):
        """P1-2: Box grazing a sibling rung without crossing its route must not delete the sibling automatic zone."""
        from dataclasses import replace

        bars = [box(0, 20, 300, 40), box(0, -40, 300, -20), box(130, -40, 150, 40)]
        shapes = {
            '127/0': [box(-100, -150, 400, 150)],
            '128/0': [box(-30, -80, 60, 80)],
            '3/0': [Point(15, 30).buffer(10), Point(15, -30).buffer(10)],
            '4/0': [Point(15, 30).buffer(5), Point(15, -30).buffer(5)],
            '5/0': bars,
            '6/0': [Point(285, 30).buffer(5), Point(285, -30).buffer(5)],
        }
        ref = ('5/0', 0)
        cfg = ViewSettings(
            reconstruction_auto=False,
            reconstruction_box_mode='free',
            reconstruction_boxes=(('5/0', self._verts(120, -21, 160, 45)),),
            reconstruction_box_order=('free',),
        )
        e = self._make_mesh_engine(shapes, cfg)
        try:
            posed = e.reconstructor.frame(np.array([[0.0, 12.0, 0.0]]), targets={ref}, diagnostics=False)
            copper = shapely.union_all([row['geometry'] for rows in posed['replacements'].values() for row in rows])
            # Moving via M2 at (15, -30) + (0, 12) = (15, -18) must remain covered by posed copper!
            self.assertTrue(copper.covers(Point(15, -18).buffer(4.5)), 'M2 detached from posed copper')
            self.assertGreaterEqual(len([q for q in posed['pieces'] if (q['layer'], q['index']) == ref]), 2)
        finally:
            e.close()

    def test_round2_audit_p1_3_saved_interval_on_box1_never_hijacks_box2(self):
        """P1-3: A saved interval for Box #1 on a trunk route must never hijack Box #2 onto an invalid route."""
        from dataclasses import replace

        bars = [box(0, -10, 80, 10), box(60, -60, 80, 60), box(60, 40, 260, 60), box(60, -60, 260, -40)]
        shapes = {
            '127/0': [box(-100, -150, 350, 150)],
            '128/0': [box(-40, -50, 40, 50)],
            '3/0': [Point(15, 0).buffer(10)],
            '4/0': [Point(15, 0).buffer(5)],
            '5/0': bars,
            '6/0': [Point(245, 50).buffer(5), Point(245, -50).buffer(5)],
        }
        ref = ('5/0', 0)
        b1 = self._verts(30, -15, 55, 15)
        b2 = self._verts(72, -65, 160, 3)
        cfg1 = ViewSettings(reconstruction_auto=False, reconstruction_box_mode='free',
                            reconstruction_boxes=(('5/0', b1),), reconstruction_box_order=('free',))
        e1 = self._make_mesh_engine(shapes, cfg1)
        try:
            f1 = e1.reconstructor.frame(np.zeros((1, 3)), targets={ref}, diagnostics=False)
            p1 = [q for q in f1['pieces'] if (q['layer'], q['index']) == ref and q.get('boxed')][0]
            plan1 = p1['route_plan']
            saved = ((*plan1.key, plan1.identity, float(p1['interval'][0]), float(p1['interval'][1]) + 1.0),)
            cfg2 = replace(cfg1, reconstruction_boxes=(('5/0', b1), ('5/0', b2)),
                           reconstruction_box_order=('free', 'free'), reconstruction_intervals=saved)
            r2 = Reconstructor(e1.reconstructor.model, e1.reconstructor.p, cfg2)
            try:
                f2 = r2.frame(np.zeros((1, 3)), targets={ref}, diagnostics=False)
                boxed_pieces = [q for q in f2['pieces'] if (q['layer'], q['index']) == ref and q.get('boxed')]
                self.assertEqual(len(boxed_pieces), 2)
                self.assertTrue(all(not q.get('box_invalid') and q['valid'] for q in boxed_pieces))
                self.assertTrue(any(q['nominal_regions']['A'].covers(Point(120, -50)) for q in boxed_pieces))
            finally:
                r2.close()
        finally:
            e1.close()

    def test_round2_audit_p1_4_grazing_sliver_and_dead_stub_never_spawn_bogus_floating_span(self):
        """P1-4: Secondary clipped dead stub (2-DIE mirrored bridge) and 3um grazing sliver must not spawn bogus zones."""
        from die_shift_studio.gds_merge import merge_import

        # Case A: 2-DIE mirrored bridge + dead parallel stub attached only to DIE 0
        p = Parameters(single_bound_x_um=10, single_bound_y_um=10, multi_bound_x_um=10, multi_bound_y_um=10,
                       bound_angle_deg=0.5, line_width_um=10, line_space_um=10, annulus_um=5,
                       package_clearance_um=10, target_nsigma=0)
        bridge = [box(-160, -15, 160, 15), box(-160, -15, -130, 70), box(-160, 40, 80, 70)]
        shapes_a = {
            '127/0': [box(-300, -150, 300, 180)],
            '128/0': [box(-220, -60, -80, 100), box(80, -60, 220, 60)],
            '3/0': [Point(-145, 0).buffer(10), Point(145, 0).buffer(10)],
            '4/0': [Point(-145, 0).buffer(5), Point(145, 0).buffer(5)],
            '5/0': bridge,
            '6/0': [],
        }
        roles = dict(zip(shapes_a, ('封装边框', '芯片边框', '运动RDL', '运动过孔', '固定RDL', '固定过孔')))
        layers_a = {k: [np.asarray(g.exterior.coords) for g in v] for k, v in shapes_a.items()}
        d_a = merge_import(GDSData('v182_p14a.gds', 'p14a', 'TOP', ['TOP'], 0.001, layers_a, roles))
        c_a = build_case(d_a, roles, layer_order=['6/0', '5/0', '4/0', '3/0'])
        cfg_a = ViewSettings(reconstruction_auto=False, reconstruction_box_mode='free',
                             reconstruction_boxes=(('5/0', self._verts(-20, -20, 40, 75)),),
                             reconstruction_box_order=('free',))
        e_a = PreviewEngine(GeometryCache(d_a), c_a, roles, {}, p, None, c_a['connections'])
        try:
            e_a.configure_reconstruction(True, cfg_a)
            f_a = e_a.reconstructor.frame(np.zeros((2, 3)), targets={('5/0', 0)}, diagnostics=False)
            pieces_a = [q for q in f_a['pieces'] if (q['layer'], q['index']) == ('5/0', 0)]
            self.assertEqual(len(pieces_a), 1)
            self.assertTrue(pieces_a[0]['valid'])
            # Must cut main bridge, NOT spawn a bogus zone on the dead stub at y=55
            self.assertTrue(pieces_a[0]['nominal_regions']['A'].covers(Point(10, 0)))
            self.assertFalse(pieces_a[0]['nominal_regions']['A'].covers(Point(10, 55)))
        finally:
            e_a.close()

        # Case B: Close-arm 1M->2F fork with 3um grazing sliver on lower arm
        bars_b = [box(0, -35, 35, 35), box(25, 15, 260, 35), box(25, -35, 260, -15)]
        shapes_b = {
            '127/0': [box(-100, -150, 350, 150)],
            '128/0': [box(-40, -60, 40, 60)],
            '3/0': [Point(15, 0).buffer(10)],
            '4/0': [Point(15, 0).buffer(5)],
            '5/0': bars_b,
            '6/0': [Point(245, 25).buffer(5), Point(245, -25).buffer(5)],
        }
        cfg_b = ViewSettings(reconstruction_auto=False, reconstruction_box_mode='free',
                             reconstruction_boxes=(('5/0', self._verts(80, -18, 150, 40)),),
                             reconstruction_box_order=('free',))
        e_b = self._make_mesh_engine(shapes_b, cfg_b)
        try:
            f_b = e_b.reconstructor.frame(np.zeros((1, 3)), targets={('5/0', 0)}, diagnostics=False)
            pieces_b = [q for q in f_b['pieces'] if (q['layer'], q['index']) == ('5/0', 0)]
            # No zone may swallow fixed via (245, -25)
            for q in pieces_b:
                self.assertFalse(q['nominal_regions']['A'].covers(Point(245, -25)), 'bogus zone swallowed fixed via')
            self.assertTrue(any(q['nominal_regions']['A'].covers(Point(115, 25)) for q in pieces_b))
        finally:
            e_b.close()

    def test_round2_audit_p1_5_p2_1_p2_2_auto_ignored_boxing_draft_formal_revert_and_interior_hole(self):
        """P1-5/P2-1: Auto-ignored boxing draft===formal (incl. drag) & clean revert; P2-2: enclosed hole not filled."""
        from dataclasses import replace
        from die_shift_studio.reconstruction_zones import live_serial

        # 1. Auto-ignored wide conductor: Draft preview uses real route (not floating_span), handle drag survives Formal,
        #    and removing the box cleanly restores auto_ignored / auto_following!
        shapes_w = {
            '127/0': [box(-400, -400, 600, 400)],
            '128/0': [box(-150, -150, 100, 150)],
            '3/0': [Point(0, 0).buffer(16)],
            '4/0': [Point(0, 0).buffer(8)],
            '5/0': [box(-80, -80, 260, 80)],
            '6/0': [Point(200, 0).buffer(8)],
        }
        ref = ('5/0', 0)
        zero = np.zeros((1, 3))
        e = self._make_mesh_engine(shapes_w)
        try:
            f0 = e.frame(zero)
            r0 = e.reconstructor
            self.assertIn(ref, r0.auto_ignored)
            orig_following = ref in r0.auto_following
            # Draw box in draft -> must match formal route_identity and bounds 1-to-1!
            b_verts = self._verts(70, -85, 140, 85)
            cfg_box = ViewSettings(reconstruction_auto=False, reconstruction_box_mode='free',
                                   reconstruction_boxes=(('5/0', b_verts),), reconstruction_box_order=('free',))
            draft1 = live_serial(r0, cfg_box, f0, ref, draft=True)['reconstruction']
            rf1 = Reconstructor(r0.model, r0.p, cfg_box, plan_pool=r0.plan_pool)
            try:
                formal1 = rf1.frame(zero, targets={ref}, diagnostics=False)
                dp = [q for q in draft1['pieces'] if (q['layer'], q['index']) == ref]
                fp = [q for q in formal1['pieces'] if (q['layer'], q['index']) == ref]
                self.assertEqual(len(dp), 1)
                self.assertEqual(len(fp), 1)
                self.assertEqual(dp[0]['route_plan'].identity, fp[0]['route_plan'].identity)
                self.assertEqual(self._zone_sig(dp, ref), self._zone_sig(fp, ref))

                # Simulate dragging right handle +25 um in Draft -> Formal MUST preserve the dragged interval!
                plan = dp[0]['route_plan']
                a0, b0 = float(dp[0]['interval'][0]), float(dp[0]['interval'][1])
                cfg_drag = replace(cfg_box, reconstruction_intervals=((*plan.key, plan.identity, a0, b0 + 25.0),))
                draft2 = live_serial(r0, cfg_drag, f0, ref, draft=True)['reconstruction']
                rf2 = Reconstructor(r0.model, r0.p, cfg_drag, plan_pool=r0.plan_pool)
                try:
                    formal2 = rf2.frame(zero, targets={ref}, diagnostics=False)
                    self.assertEqual(self._zone_sig(draft2['pieces'], ref), self._zone_sig(formal2['pieces'], ref))
                    fp2 = [q for q in formal2['pieces'] if (q['layer'], q['index']) == ref][0]
                    self.assertAlmostEqual(fp2['nominal_regions']['A'].bounds[2], 165.0, places=1)
                finally:
                    rf2.close()

                # Clear boxes -> cleanly reverts to original auto_ignored / auto_following state!
                rf3 = Reconstructor(r0.model, r0.p, ViewSettings(reconstruction_auto=False))
                try:
                    rf3.frame(zero, targets={ref}, diagnostics=False)
                    self.assertIn(ref, rf3.auto_ignored)
                    self.assertEqual(ref in rf3.auto_following, orig_following)
                finally:
                    rf3.close()
            finally:
                rf1.close()
        finally:
            e.close()

        # 2. P2-2: Holed mesh where top rung encloses a small interior hole — boxing over the hole must NOT silently fill it!
        from die_shift_studio.gds_merge import merge_import
        p = Parameters(single_bound_x_um=10, single_bound_y_um=10, multi_bound_x_um=10, multi_bound_y_um=10,
                       bound_angle_deg=0.5, line_width_um=10, line_space_um=10, annulus_um=5,
                       package_clearance_um=10, target_nsigma=0)
        outer_mesh = shapely.union_all([
            box(-30, -180, 430, -140), box(-30, -20, 430, 20), box(-30, 140, 430, 180),
            box(60, -180, 100, 180), box(300, -180, 340, 180),
        ]).difference(box(150, 155, 175, 165))
        from die_shift_studio.core import read_gds
        # Build polygon with holes directly into GDSData
        poly_with_holes = outer_mesh
        self.assertEqual(len(poly_with_holes.interiors), 3)
        # Verify manual_regions.partition does NOT return loop_cut=True when active encloses the interior hole!
        from die_shift_studio.manual_regions import partition as manual_partition
        from die_shift_studio.reconstruction_route import RoutePlan
        rp = RoutePlan('5/0', 0, 0, (('4/0', 0),), poly_with_holes,
                       shapely.LineString([(0, 160), (400, 160)]),
                       Point(0, 160).buffer(10), (Point(400, 160).buffer(10),),
                       0.001, 0.0, cut_mode='manual')
        part_hole = manual_partition(rp, box(120, 135, 220, 185))
        if part_hole is not None:
            self.assertFalse(part_hole.get('loop_cut', False), 'loop_cut must not fire when active encloses an interior hole')


if __name__ == '__main__':
    unittest.main()
