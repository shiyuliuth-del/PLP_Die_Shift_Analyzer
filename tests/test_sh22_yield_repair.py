"""SH22 reproducer for a folded partition mask after rigid motion."""
from dataclasses import replace
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import numpy as np
import shapely

from die_shift_studio.contact import ContactModel
from die_shift_studio.core import Parameters, build_case, read_gds
from die_shift_studio.fast_preview import GeometryCache
from die_shift_studio.gds_merge import restore_project_geometry
from die_shift_studio.moving_pair import MultiPairFrame, PairFrame, repose
from die_shift_studio.project import normalize_project
from die_shift_studio.reconstruction import Reconstructor, compose_feature
from die_shift_studio.reconstruction_sampling import PoseCheck
from die_shift_studio.resources import serial_scope
from die_shift_studio.settings import ViewSettings
from die_shift_studio.topology_routing import _adopt


class YieldRepairTests(TestCase):
    def test_shared_moving_region_keeps_both_faces_after_rigid_motion(self):
        x, y = -240993.537, 245024.603
        folded = shapely.Polygon([(x, y), (x+4, y+4), (x, y+4), (x+4, y)])
        center = np.array([x, y])
        state = np.array([2.5, -7., .031])
        pair = PairFrame(center, state, np.zeros(3))
        empty = shapely.Polygon()
        for pose in (pair, MultiPairFrame(center, state, {0:pair}, 'max', False, empty)):
            with self.subTest(pose=type(pose).__name__):
                rows = [dict(die=0, regions=dict(A=empty, B=empty, C=folded)) for _ in range(2)]
                result = repose(rows, folded, pose, .001)
                self.assertTrue(result.is_valid)
                self.assertEqual(result.geom_type, 'MultiPolygon')
                self.assertEqual(len(result.geoms), 2)
                self.assertAlmostEqual(result.area, 8.)
                delta = result.centroid
                xy = np.array([2., 2.])
                rotation = np.array([[np.cos(state[2]), -np.sin(state[2])],
                                     [np.sin(state[2]), np.cos(state[2])]])
                np.testing.assert_allclose([delta.x, delta.y], center+state[:2]+rotation@xy, rtol=0, atol=1e-8)
                self.assertIs(rows[0]['moved'], result)
                self.assertIs(rows[1]['regions']['C'], result)

    def test_failed_assembly_retains_valid_posed_ends_after_mask_error(self):
        """A failed boolean operation must not crash its own failure handler."""
        x,y=-240991.14459534493,245024.59263638395
        fixed=shapely.Polygon([(x,y),(x+4,y+4),(x,y+4),(x+4,y)])
        expected_fixed=shapely.union_all([shapely.Polygon([(x,y),(x+2,y+2),(x+4,y)]),
                                         shapely.Polygon([(x,y+4),(x+2,y+2),(x+4,y+4)])])
        moving=shapely.box(x+21,y+4,x+25,y+8)
        source=shapely.box(x,y,x+25,y+4)
        rows=[dict(regions=dict(A=shapely.box(x+4,y,x+21,y+4),B=fixed,C=moving)) for _ in range(2)]

        with patch('die_shift_studio.reconstruction._compose_feature',
                   side_effect=shapely.errors.GEOSException('initial overlay failed')):
            copper,_=compose_feature(source,rows,.001,True)

        self.assertTrue(copper.is_valid and copper.equals(expected_fixed.union(moving)))
        for row in rows:
            self.assertTrue(row['connection_failed'])
            self.assertFalse(row['valid'])
            self.assertTrue(row['regions']['A'].is_empty)
            self.assertTrue(row['regions']['B'].equals(expected_fixed))
            self.assertTrue(row['regions']['C'].equals(moving))

    def test_sh22_regression_pose_contributes_to_yield_without_changing_copper(self):
        job = Path(__file__).resolve().parents[1] / 'Jobs' / 'SH22' / 'SH22.dshift.json'
        project = normalize_project(json.loads(job.read_text(encoding='utf-8')))
        with serial_scope():
            data = read_gds(job.parent / project['gds_path'], project['top_cell'])
            data, project = restore_project_geometry(data, project)
            roles = project['roles']
            case = build_case(data, roles, layer_order=project['layer_order'])
            p = replace(Parameters.from_dict(project['parameters']), target_nsigma=0)
            cfg = ViewSettings.from_dict(project['settings'])
            cfg = replace(cfg, drc_checks=tuple(dict.fromkeys((*cfg.drc_checks, 'cut'))))
            model = ContactModel(data, case, roles, case['connections'], GeometryCache(data), parameters=p)
            solver = Reconstructor(model, p, cfg)
            self.addCleanup(solver.close)
            pose = np.array([[2.6300323772363954, -13.386655236235898, -0.008545272167491798],
                             [-4.426520040084347, 8.128857283906054, -0.01600192760911412]])
            ref = ('2/0', 21)
            accepted = []
            failed_assembly_input = []

            def record_adoption(rows, copper, tolerance, reason, **kwargs):
                if (rows[0]['layer'], rows[0]['index']) == ref:
                    accepted.append(copper.wkb)
                    failed_assembly_input.extend(dict(q,regions=dict(q['regions'])) for q in rows)
                _adopt(rows, copper, tolerance, reason, **kwargs)

            frames = []
            def record_frame(*args, **kwargs):
                frame = calculate(*args, **kwargs)
                frames.append(frame)
                return frame

            calculate = solver.frame
            with patch.object(solver, 'frame', side_effect=record_frame), \
                 patch('die_shift_studio.topology_routing._adopt', side_effect=record_adoption):
                index, failed, _, figures, events, _ = PoseCheck(solver).evaluate(37, pose)

        self.assertEqual(index, 37)
        self.assertTrue(failed)
        self.assertIn(ref, figures)
        self.assertTrue(events)
        self.assertEqual(len(accepted), 1)
        frame = frames[0]
        replacement = next(row for row in frame['replacements'][ref[0]] if ref[1] in row['indices'])
        self.assertNotIn('moved', replacement)
        copper = replacement['geometry']
        self.assertEqual(copper.wkb, accepted[0])
        self.assertTrue(copper.is_valid)
        masks = [g for q in frame['pieces'] if (q['layer'], q['index']) == ref for g in q['regions'].values()]
        self.assertTrue(masks and all(g.is_valid for g in masks))
        self.assertLess(shapely.union_all(masks).symmetric_difference(copper).area, solver.tol * copper.length)

        # Feed real posed SH22 partitions into the geometry-failure path. Some
        # GEOS versions can round these tiny seam rings into self-intersections.
        source = model.nodes[model.ids[ref]]['poly']
        with patch('die_shift_studio.reconstruction._compose_feature',
                   side_effect=shapely.errors.GEOSException('initial overlay failed')):
            ends,_=compose_feature(source,failed_assembly_input,solver.tol,True)
        self.assertTrue(ends.is_valid and not ends.is_empty)
        self.assertTrue(all(q['connection_failed'] and q['regions']['A'].is_empty for q in failed_assembly_input))
        actual_ends=shapely.union_all([q['regions'][k] for q in failed_assembly_input for k in 'BC'])
        self.assertLess(ends.symmetric_difference(actual_ends).area, solver.tol * ends.length)

    def test_preview_adopts_valid_copper_from_self_intersecting_mask(self):
        # The intended fixed mask is the union of the two triangular lobes.
        fixed = shapely.Polygon([(0, 0), (4, 4), (0, 4), (4, 0)])
        expected = shapely.union_all([shapely.Polygon([(0, 0), (2, 2), (4, 0)]),
                                      shapely.Polygon([(0, 4), (2, 2), (4, 4)])])
        copper = shapely.box(0, 0, 4, 4)
        rows = [dict(regions=dict(A=shapely.Polygon(), B=fixed, C=shapely.Polygon())) for _ in range(2)]

        _adopt(rows, copper, .001, '测试补线')

        for row in rows:
            self.assertTrue(row['regions']['B'].equals(expected))
            self.assertTrue(all(g.is_valid for g in row['regions'].values()))
        self.assertTrue(shapely.union_all([g for row in rows for g in row['regions'].values()]).equals(copper))
