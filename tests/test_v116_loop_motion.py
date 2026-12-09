"""Ring deformation preserves the nominal stationary side of both cuts."""
from types import SimpleNamespace
from unittest import TestCase

import numpy as np
import shapely

from die_shift_studio.core import Parameters
from die_shift_studio.loop_recovery import recover
from die_shift_studio.reconstruction import transform
from die_shift_studio.session_cache import EphemeralCache
from die_shift_studio.settings import ViewSettings


class LoopMotionTests(TestCase):
    def test_compressed_ring_retains_fixed_copper_and_controls(self):
        source = shapely.box(0,0,200,80).difference(shapely.box(12,20,188,60))
        fixed = source.intersection(shapely.box(103,-1,201,81))
        moving = source.intersection(shapely.box(-1,-1,95,81))
        active = shapely.get_parts(source.difference(shapely.union_all([fixed,moving])))
        ref = ('5/0',0)
        settings = ViewSettings(reconstruction_style='linear')
        moving_port = shapely.Point(6,40).buffer(2)
        fixed_port = shapely.Point(194,40).buffer(2)
        parameters = Parameters(annulus_um=1,moving_annulus_um=1)
        center=np.array([6.,40.])
        solver = SimpleNamespace(
            settings=settings, rules=SimpleNamespace(for_ref=lambda *_:parameters), tol=.001,
            vias_by_target={ref:[dict(owner=0,poly=moving_port)]}, stays=[dict(net=0,poly=fixed_port)],
            branch_nominal=EphemeralCache(), model=SimpleNamespace(bound=SimpleNamespace(centers=[center])),
            construction=lambda *_:(10,10),
        )
        valid_states = [[-3.,1.,.001],[15.,3.,.005],[-15.,-3.,-.005]]
        for state in valid_states:
            with self.subTest(state=state):
                rows=[]
                for index,region in enumerate(active):
                    y0,y1=region.bounds[1::2]
                    near=shapely.LineString([(95.,y0),(95.,y1)])
                    far=shapely.LineString([(103.,y0),(103.,y1)])
                    rows.append(dict(route_identity=str(index),interval=(95.,103.),boundary_angles=(0.,0.),
                                     loop_cut=True,connection_failed=True,cut=near,nominal_extra_cut=far,net=0,
                                     nominal_regions=dict(A=region,B=fixed,C=moving)))
                states=np.asarray([state])
                copper=recover(solver,ref,source,rows,states,shapely.Polygon())
                self.assertIsNotNone(copper)
                self.assertTrue(copper.is_valid)
                self.assertEqual(len(copper.interiors),1)
                self.assertTrue(copper.covers(fixed))
                self.assertTrue(copper.covers(transform(moving_port,center,states[0])))
                window=shapely.box(105.,-1.,201.,81.)
                self.assertTrue(copper.intersection(window).equals(source.intersection(window)))
                for q in rows:
                    self.assertTrue(q['extra_cut'].equals(q['nominal_extra_cut']))
                    self.assertTrue(q['fixed'].equals(fixed))
                    self.assertGreater(q['moved_cut'].distance(q['cut']),0)
                    self.assertTrue(q['valid'])
