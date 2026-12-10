"""Regressions for physical cut ownership, independent edges and DXF runs."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import numpy as np
import shapely
from shapely.affinity import rotate

from die_shift_studio.dxf_export import Snapshot
from die_shift_studio.moving_pair import boundary_pose
from die_shift_studio.region_export import write_regions
from die_shift_studio.zone_limits import attached_faces, first_conflict
from test_v120_manual_zone import REF, SHIFT, SOURCE, evaluate, fixture, read_outlines
from test_v121_zone_edges import box_settings, hinged_settings
from test_v122_zone_limits import engine_for


class RegionControlsTests(TestCase):
    def test_xd46_crossing_behind_disjoint_transition_areas_is_repaired(self):
        engine,_=engine_for('XD46_SC9211')
        self.addCleanup(engine.close)
        solver=engine.reconstructor
        ref=('15/0',16)
        entries=[row for row in solver._plans_for_all_poses(None)
                 if (row['layer'],row['index'])==ref and row['plan'] is not None]
        self.assertEqual(len(entries),2)
        partitions=[solver.interval(row)[0] for row in entries]
        self.assertTrue(all(attached_faces(part,solver.tol) for part in partitions))
        self.assertIsNone(first_conflict(partitions,solver.tol))
        self.assertTrue(all(row['independent_cut'] for row in entries))
        states=np.zeros((len(engine.bound.centers),3))
        states[1]=[1.,-2.,.0005]
        result=solver.frame(states,targets={ref},diagnostics=False)
        zones=[row for row in result['pieces'] if (row['layer'],row['index'])==ref]
        self.assertEqual(len(zones),2)
        for zone in zones:
            self.assertFalse(zone['box_invalid'],zone['warning'])
            self.assertTrue(zone['independent_cut'])
            self.assertGreater(zone['moved_cut'].length,solver.tol)
            self.assertGreater(zone['extra_cut'].length,solver.tol)

    def test_single_port_box_anchors_the_physical_static_cut(self):
        # A rotated box exposes route order opposite the motion-weight order.
        selection=rotate(shapely.box(100,-36,155,36),60,origin=(125,0))
        config=box_settings(selection)
        original=fixture(True,False,config)
        self.addCleanup(original.close)
        empty_side,=evaluate(original)['between_blocks']
        for mode in ('static','die:0'):
            r=fixture(True,False,replace(config,reconstruction_between_overrides=((*empty_side['id'],mode),)))
            self.addCleanup(r.close)
            for states in (SHIFT,-SHIFT):
                with self.subTest(mode=mode,dx=states[0,0]):
                    result=evaluate(r,states)
                    zone,=result['pieces']
                    self.assertFalse(result['hard_failures'])
                    local_frame={'states':states,'rotation_centers':r.model.bound.centers}
                    for slot,(nominal_name,posed_name) in enumerate((('cut','moved_cut'),('nominal_extra_cut','extra_cut'))):
                        cut=zone[posed_name]
                        self.assertLess(cut.difference(zone['regions']['A'].boundary.buffer(r.tol*2)).length,r.tol)
                        if zone[nominal_name].distance(empty_side['nominal'])<=r.tol and mode=='static':
                            np.testing.assert_array_equal(boundary_pose(zone,local_frame,slot)[1],np.zeros(3))
                            self.assertLess(cut.hausdorff_distance(zone[nominal_name]),r.tol)

    def test_hinge_runs_stop_at_next_transition_and_export_in_one_layer(self):
        identity,config=hinged_settings()
        config=replace(config,reconstruction_added=((*REF,195.,0.,'second',identity[-1]),),
                       reconstruction_hinge_edge_overrides=((*identity,0,0,'static'),(*identity,1,1,'die:0')))
        r=fixture(True,True,config)
        self.addCleanup(r.close)
        result=evaluate(r)
        hinge=next(q for q in result['pieces'] if q.get('hinge_edges'))
        edges={edge['id'][-2:]:edge for edge in hinge['hinge_edges']}
        self.assertEqual(set(edges),{(0,0),(0,1),(1,0),(1,1)})
        run=edges[1,1]['nominal']
        other=next(q for q in result['pieces'] if q is not hinge)
        self.assertLess(other['nominal_regions']['A'].boundary.distance(shapely.Point(run.coords[-1])),r.tol)
        self.assertGreater(run.length,45.)
        wrapped=edges[0,0]['nominal']
        self.assertEqual(wrapped.bounds[0],0.)
        self.assertGreater(wrapped.length,125.)
        self.assertLess(hinge['cut'].distance(shapely.Point(wrapped.coords[-1])),r.tol)
        with TemporaryDirectory() as folder:
            path=Path(folder)/'独立边线.dxf'
            snapshot=Snapshot({'2/0':(SOURCE.wkb,)},'TOP',None,0)
            write_regions(snapshot,result,{'2/0':'固定RDL'},path)
            groups=read_outlines(path)
            self.assertTrue(shapely.union_all(list(groups.values())).equals(SOURCE.boundary))
            self.assertAlmostEqual(sum(line.length for line in groups.values()),SOURCE.length)
            for edge,layer in ((edges[0,0],'B'),(edges[1,1],'A')):
                self.assertLess(edge['nominal'].difference(groups[layer].buffer(1e-8)).length,1e-8)
            amount=1.5
            write_regions(snapshot,result,{'2/0':'固定RDL'},path,compensation={'2/0':amount})
            compensated=read_outlines(path)
            adjusted=SOURCE.buffer(amount,join_style='mitre').boundary
            self.assertTrue(shapely.union_all(list(compensated.values())).equals(adjusted))
            self.assertAlmostEqual(sum(line.length for line in compensated.values()),adjusted.length)
            # Both the hinge and the other slanted cut extend through the
            # offset outline along their true axes, leaving no short stubs.
            lower=shapely.LineString([(-1.5,-11.5),(126.5,-11.5)])
            upper=shapely.LineString([(146.5,11.5),(run.coords[-1][0],11.5)])
            self.assertLess(lower.difference(compensated['B'].buffer(1e-8)).length,1e-8)
            self.assertLess(upper.difference(compensated['A'].buffer(1e-8)).length,1e-8)

    def test_alignment_uses_screen_range_and_releases_outside_capture(self):
        from die_shift_studio.reconstruction_route import RoutePlan
        from die_shift_studio.reconstruction_snap import AlignmentGuides
        from die_shift_studio.settings import ViewSettings

        settings=ViewSettings.from_dict({})
        track=shapely.box(0,-10,160,10)
        route=RoutePlan('2/0',0,0,(),track,shapely.LineString([(0,0),(160,0)]),shapely.Polygon(),(),.001,0.)
        guides=AlignmentGuides([({},'extra',shapely.LineString([(100.,120.),(100.,145.)]))],set())
        def snap(station,pixel=1.):
            return guides.station(route,station,lambda _:0.,np.zeros(2),np.zeros(3),pixel,
                                  capture_px=settings.reconstruction_align_capture_px,
                                  neighbor_px=settings.reconstruction_align_neighbor_px)
        self.assertAlmostEqual(snap(94.),100.)
        self.assertAlmostEqual(snap(91.),91.)
        self.assertAlmostEqual(snap(97.,.5),97.)
