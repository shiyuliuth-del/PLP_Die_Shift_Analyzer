from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
import numpy as np
import shapely

from RealDataAnalyse.excel import import_summary
from die_shift_studio.reconstruction_route import warp
from die_shift_studio.settings import ViewSettings
from die_shift_studio.topology_checks import branch_contacts
from test_v120_manual_zone import fixture
from test_v96_cut_drc import piece, check, BRIDGE_KIND


class CutTests(TestCase):
    def test_shared_tip_not_measured_at_centerline_or_across_bent_edge(self):
        near=shapely.LineString([(0,0),(-18,30)])
        far=shapely.LineString([(18,30),(0,0)])
        path=shapely.LineString([(-20,5),(20,5)])
        for hinge in (None,shapely.Point(0,0)):
            for edge,expected in (([(0,42)],[]),([],[BRIDGE_KIND])):
                area=shapely.Polygon([(0,0),(-18,30),*edge,(18,30)])
                q=piece(area,near,far,hinge=hinge,regions={'A':area},
                        nominal_regions={'A':area},drc_cut_paths=(path,))
                rows=check(q,ViewSettings(drc_cut_edge_um=0.))
                self.assertEqual([r['kind'] for r in rows],expected)
                if expected:self.assertAlmostEqual(rows[0]['actual_um'],36.)

    def test_near_touch_reversed_and_crossed_sections(self):
        solver=fixture(True,True,ViewSettings())
        self.addCleanup(solver.close)
        plan=solver._plans_for_all_poses(None)[0]['plan']
        part=plan.partition(100,120)
        for dx,dy,angle in ((19.995,0.,0.),(20.,0.,0.),(20.2,0.,0.),(20.,0.,.04),(20.,-4.,.04)):
            with self.subTest(dx=dx,dy=dy,angle=angle):
                regions,error=warp(part,plan,np.array([120.,0.]),np.array([dx,dy,angle]),'linear')
                self.assertIsNone(error)
                copper=shapely.union_all(list(regions.values()),grid_size=.001)
                self.assertTrue(copper.is_valid and copper.geom_type=='Polygon' and not copper.interiors)
                self.assertLess(abs(sum(g.area for g in regions.values())-copper.area),.05)

    def test_fold_exception_must_not_merge_an_unrelated_branch(self):
        a=shapely.box(0,0,10,10)
        b=shapely.box(20,0,30,10)
        contact=shapely.box(9,0,11,10)
        joins=[(0,shapely.LineString([(10,0),(10,10)]),shapely.LineString([(20,0),(20,10)]),contact)]
        cell=(None,a,a)
        self.assertFalse(branch_contacts([cell,(None,b,contact)],.001,joins))
        self.assertTrue(branch_contacts([cell,(None,shapely.box(90,0,100,10),contact)],.001,joins))


class LogTests(TestCase):
    def test_unthrottled_multiline_summary(self):
        from RealDataAnalyse.gui import Window
        first=dict(quadrant=1,packages=5,normal=4,issues=1,partial=1,failed=0,invalid=0,
                   skipped=0,accepted=5,substituted=1,empty=2,missing=0)
        text=import_summary({'quadrants':[first,dict(first,quadrant=2)]},10,4,0)
        target=SimpleNamespace(log_view=Mock(),logger=Mock())
        Window.log(target,dict(text=text,import_summary=True))
        shown=target.log_view.appendPlainText.call_args.args[0]
        self.assertIn('共 2 个象限',shown)
        self.assertIn('合计  封装 10，正常 8，有问题 2',shown)
        self.assertIn('跳过 0，空位 4',shown)
        self.assertEqual(len(shown.splitlines()),4)
        self.assertIn('正常 7，有问题 3',import_summary(None,8,2,1))
