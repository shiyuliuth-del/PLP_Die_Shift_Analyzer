"""Probability calibration and source-level attribution for reconstruction."""
from dataclasses import asdict,replace
import json
import math
from types import SimpleNamespace
import unittest

import numpy as np
from scipy.integrate import quad
from scipy.special import ndtr
import shapely

from die_shift_studio.core import Parameters
from die_shift_studio.distribution import normalizer
from die_shift_studio.reconstruction_sampling import (PoseCheck, StratumCounts, attach_probabilities,
                                                     package_poses, stratified_probability)
from die_shift_studio.reconstruction_tail import GaussianStrata, GaussianSupport, probability_text


class V94Tests(unittest.TestCase):
    def test_each_via_limit_can_be_toggled_saved_and_restored_independently(self):
        from die_shift_studio.reconstruction_edits import apply_via_crossing,toggle_via_crossing,via_crossing_map
        from die_shift_studio.reconstruction_route import RoutePlan
        from die_shift_studio.settings import ViewSettings
        track=shapely.box(0,0,100,20)
        route=RoutePlan('5/0',0,0,(('4/0',0),),track,shapely.LineString([(10,10),(90,10)]),
                        shapely.box(2,2,18,18),(shapely.box(82,2,98,18),),.001,0.)
        route.terminal_vias=((shapely.box(5,5,15,15),),(shapely.box(85,5,95,15),))
        route.pad_modes=(False,False)
        piece=dict(route_plan=route,interval=(18.,62.))
        original=ViewSettings()
        for side,station in ((0,-7.),(1,87.)):
            changed=toggle_via_crossing(original,piece,side)
            restored=ViewSettings.from_dict(json.loads(json.dumps(asdict(changed))))
            self.assertEqual(changed.reconstruction_key(),restored.reconstruction_key())
            unlocked=apply_via_crossing(route,via_crossing_map(restored))
            self.assertTrue(unlocked.crosses_vias(side))
            self.assertFalse(unlocked.crosses_vias(1-side))
            self.assertFalse(route.crosses_vias(side))
            part,_=unlocked.edit(*piece['interval'],side,station,allow_pad=False)
            self.assertEqual(part['b' if side else 'a'],station)
            drag_from=piece['interval'][side]
            self.assertAlmostEqual(unlocked.drag_projection(unlocked._point_at(station),
                                    drag_from,unlocked._point_at(drag_from),side),station)
            from die_shift_studio.reconstruction_route import warp
            for style in ('linear','c2'):
                regions,error=warp(part,unlocked,[10.,10.],np.array([.05,.01,0.]),style)
                self.assertIsNone(error)
                self.assertTrue(shapely.union_all(list(regions.values())).is_valid)
            signed=ViewSettings.from_dict(dict(reconstruction_intervals=[(*route.key,route.identity,part['a'],part['b'])]))
            self.assertEqual(signed.reconstruction_intervals[0][-2:],(part['a'],part['b']))
            self.assertFalse(unlocked.intersects_via(part['near' if side else 'far']))
            tightened=toggle_via_crossing(restored,dict(piece,route_plan=unlocked,interval=(part['a'],part['b'])),side)
            self.assertIsNotNone(tightened)
            secured=apply_via_crossing(route,via_crossing_map(tightened))
            a,b=tightened.reconstruction_intervals[0][-2:]
            restored_part=secured.partition(a,b,tight=True)
            self.assertIsNotNone(restored_part)
            self.assertAlmostEqual(restored_part['b' if side else 'a'],(0.,80.)[side],delta=.001)

    def test_gaussian_bias_covariance_and_correlated_truncation(self):
        p=Parameters(mean_x_um=3.2,mean_y_um=-4.1,mean_angle_deg=.08,
                     sigma_x_um=2.,sigma_y_um=4.,sigma_angle_deg=.03,rho_xy=-.62,
                     single_bound_x_um=30.,single_bound_y_um=30.,bound_angle_deg=1.)
        samples=package_poses(p,1,80000,91)[:,0]
        np.testing.assert_allclose(np.mean(samples[:,:2],axis=0),[3.2,-4.1],atol=.06)
        self.assertAlmostEqual(math.degrees(samples[:,2].mean()),.08,delta=.001)
        self.assertAlmostEqual(math.degrees(samples[:,2].std()),.03,delta=.001)
        np.testing.assert_allclose(np.cov(samples[:,:2].T),[[4.,-4.96],[-4.96,16.]],atol=.22)
        tight=replace(p,single_bound_x_um=1.4,single_bound_y_um=3.6,bound_angle_deg=0.)
        batch=package_poses(tight,1,100000,28)
        dx=(batch[:,0,0]-p.mean_x_um)/2
        dy=(batch[:,0,1]-p.mean_y_um)/4
        self.assertTrue(np.all(abs(dx)<=.7+1e-12) and np.all(abs(dy)<=.9+1e-12))
        self.assertTrue(np.all(batch[:,0,2]==0))
        scale=math.sqrt(1-p.rho_xy**2)
        def marginal(z):
            upper=(.9-p.rho_xy*z)/scale
            lower=(-.9-p.rho_xy*z)/scale
            return math.exp(-z*z/2)/math.sqrt(2*math.pi)*(ndtr(upper)-ndtr(lower))
        mass=quad(marginal,-.7,.7)[0]
        self.assertAlmostEqual(normalizer(tight,1)[0],mass,places=12)
        self.assertAlmostEqual(np.mean(dx>0.3),quad(marginal,.3,.7)[0]/mass,delta=.006)
        for rho in (-1.,1.):
            special=replace(tight,rho_xy=rho)
            points=package_poses(special,1,1024,6)
            support=GaussianSupport(special,1)
            self.assertEqual(support.dimension,1)
            np.testing.assert_allclose(support.physical(support.latent(points)),points,atol=2e-13)
            np.testing.assert_allclose((points[:,0,1]+4.1)/4,rho*(points[:,0,0]-3.2)/2,atol=2e-13)

    def test_verified_tail_has_nonzero_probability_with_no_central_hits(self):
        p=Parameters(single_bound_x_um=24.,single_bound_y_um=0.,bound_angle_deg=0.,
                     mean_x_um=4.,sigma_x_um=3.)
        central=package_poses(p,1,64,510)
        self.assertFalse(np.any(central[:,0,0]>21.25))
        rng=np.random.default_rng(941)
        strata=GaussianStrata(GaussianSupport(p,1),6.)
        bands=[]
        for i,info in enumerate(strata.bands):
            counts=StratumCounts(info[3]);counts.trials=1024
            poses=strata.draw(i,counts.trials,rng)
            counts.accepted=len(poses);counts.hits['via']=int((poses[:,0,0]>21.25).sum())
            bands.append(counts)
        measured=stratified_probability(bands,'via',looks=3)
        expected=(ndtr(-5.75)-ndtr(-8.))/(ndtr(8.)-ndtr(-8.))
        self.assertAlmostEqual(measured['estimate']/expected,1.,delta=.05)
        self.assertGreater(measured['lower'],2*ndtr(-6.))
        self.assertGreater(measured['upper'],expected)
        self.assertIn('e-',probability_text(measured,2))
        self.assertIn('e-433',probability_text(dict(estimate=0.,log_estimate=-1000.),2))

    def test_twelve_sigma_tail_survives_the_near_one_cdf(self):
        p=Parameters(single_bound_x_um=16.,single_bound_y_um=160.,bound_angle_deg=0.,
                     sigma_x_um=1.,sigma_y_um=1.,rho_xy=-1.)
        support=GaussianSupport(p,1);strata=GaussianStrata(support,12.)
        self.assertEqual(support.dimension,1)
        self.assertGreater(min(row[3] for row in strata.bands),0.)
        bands=[]
        rng=np.random.default_rng(12)
        for i,info in enumerate(strata.bands):
            counts=StratumCounts(info[3]);counts.trials=256
            poses=strata.draw(i,counts.trials,rng)
            counts.accepted=len(poses);counts.hits['tail']=int((abs(poses[:,0,0])>11.75).sum())
            np.testing.assert_allclose(poses[:,0,0],-poses[:,0,1],atol=2e-13)
            bands.append(counts)
        p_tail=2*(ndtr(-11.75)-ndtr(-16.))/(1-2*ndtr(-16.))
        measured=stratified_probability(bands,'tail',looks=3)
        self.assertAlmostEqual(measured['estimate']/p_tail,1.,delta=.02)
        self.assertGreater(measured['lower'],2*ndtr(-12.))

    def test_fixed_end_drc_and_no_false_zero(self):
        local=shapely.box(0,0,10,10);other=shapely.box(30,0,40,10)
        far=shapely.box(200,0,210,10)
        nodes=[dict(poly=g,net=n,owner=-1) for g,n in ((local,1),(other,2),(far,1))]
        model=SimpleNamespace(ids={('5/0',i):i for i in range(3)},nodes=nodes,moved=lambda g,*_:g)
        checker=PoseCheck.__new__(PoseCheck)
        checker.solver=SimpleNamespace(model=model,tol=.001)
        row=dict(geometry=shapely.box(9,4,31,5),refs=(('5/0',0),('5/0',1),('5/0',2)))
        selected=checker.figure_failures(row,None,{})
        self.assertEqual(set(selected),{('5/0',0),('5/0',1)})
        prob=dict(estimate=1.e-10,lower=0.,upper=1.e-9)
        unseen=dict(estimate=None,lower=0.,upper=.1)
        result=dict(deterministic=False,catalogs=dict(zones={},figures={('5/0',0):prob},events={}),
                    unobserved=unseen,drc_event_probability={})
        bank=attach_probabilities(dict(zones={}),result,1.e-6)
        self.assertEqual(probability_text(bank['figure_probabilities']['5/0',0],2),'1.00e-8%')
        self.assertEqual(probability_text(bank['figure_probabilities']['5/0',0],2,level_filter=True),'低于良率门限')
        self.assertEqual(probability_text(bank['no_observed_event'],2,level_filter=True),'门限附近，精度待确认')

    def test_refinement_preserves_unchecked_mass_and_skips_decided_events(self):
        from die_shift_studio.reconstruction_sampling import refinement_bands
        central=StratumCounts(.999);central.trials=64;central.accepted=64
        central.hits['package',None]=64
        tail=StratumCounts(.001)
        bounds=stratified_probability([central,tail],('package',None),looks=3)
        self.assertEqual(bounds['upper'],1.)
        self.assertGreater(bounds['lower'],.8)
        self.assertEqual(refinement_bands([central,tail],1.e-6,False),[])
        self.assertGreaterEqual(stratified_probability([central,tail],'unseen')['upper'],tail.mass)
