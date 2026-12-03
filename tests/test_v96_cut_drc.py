"""Cut decisions use nominal copper and marks use the displayed physical seams."""
from types import SimpleNamespace
import unittest

import shapely
from shapely.affinity import translate

from die_shift_studio.drc_cuts import BRIDGE_KIND, EDGE_KIND, items, straight_run
from die_shift_studio.settings import ViewSettings


def piece(source,near,far,posed_near=None,posed_far=None,**values):
    return dict(layer='5/0',index=0,die=0,net=1,source=source,cut=near,nominal_extra_cut=far,
                moved_cut=near if posed_near is None else posed_near,
                extra_cut=far if posed_far is None else posed_far,**values)


def check(q,settings=ViewSettings()):
    def wrong_frame(*_):
        raise AssertionError('DRC must use the supplied world cuts without another DIE transform')
    return items(SimpleNamespace(moved=wrong_frame),[(80.,-13.,.2)],[q],settings,.001)


class CutDrcTests(unittest.TestCase):
    def test_node_uses_the_long_incident_straight_run_in_both_ring_orders(self):
        points=[(0,0),(5,-1),(5,0),(80,0),(80,30),(0,30)]
        near=shapely.LineString([(5,0),(5,30)])
        for ring in (points,list(reversed(points))):
            source=shapely.Polygon(ring)
            self.assertAlmostEqual(straight_run(source,(5,0),.008),75.)
            self.assertEqual(check(piece(source,near,None)),[])

    def test_arc_marker_tracks_actual_different_transforms_and_repair_clipping(self):
        source=shapely.Point(0,0).buffer(20.)
        near=source.intersection(shapely.LineString([(-5.,-30.),(-5.,30.)]))
        far=source.intersection(shapely.LineString([(5.,-30.),(5.,30.)]))
        moving=translate(near,31.,12.)
        fixed=translate(far,-18.,1.)
        q=piece(source,near,far,moving,fixed)
        hits=check(q)
        self.assertEqual(len(hits),4)
        for hit in hits:
            self.assertEqual(hit['kind'],EDGE_KIND)
            self.assertLess(min(hit['geometry'].centroid.distance(shapely.Point(p)) for p in
                                (moving.coords[0],moving.coords[-1],fixed.coords[0],fixed.coords[-1])),1.e-8)
        displayed=shapely.LineString([moving.interpolate(.5,normalized=True),shapely.Point(moving.coords[-1])])
        clipped=check(dict(q,moved_cut=displayed,uncropped_cuts=(moving,fixed)))
        self.assertEqual(len(clipped),3)
        self.assertTrue(all(hit['geometry'].centroid.distance(shapely.Point(moving.coords[0]))>1. for hit in clipped))

    def test_bridge_uses_its_real_boundary_pair_and_marks_its_posed_material(self):
        source=shapely.box(0,0,150,30)
        mid=shapely.LineString([(0,15),(150,15)])
        near=shapely.LineString([(15,0),(15,30)])
        far=shapely.LineString([(65,0),(65,30)])
        area=shapely.box(15,0,65,30)
        q=piece(source,near,far,interval=(1,5),regions={'A':area},nominal_regions={'A':area},drc_cut_paths=(mid,))
        rules=ViewSettings(drc_cut_edge_um=0.)
        self.assertEqual(check(q,rules),[])  # Donor route had a short interval.

        far=translate(near,15,0)
        posed_near=translate(near,60,40);posed_far=translate(far,65,40)
        actual=shapely.box(75,40,95,70)
        q=piece(source,near,far,posed_near,posed_far,
                regions={'A':actual},nominal_regions={'A':shapely.box(15,0,30,30)},drc_cut_paths=(mid,))
        rows=check(q,rules)
        self.assertEqual([r['kind'] for r in rows],[BRIDGE_KIND])
        self.assertAlmostEqual(rows[0]['actual_um'],15.)
        self.assertTrue(actual.covers(rows[0]['geometry']))
        self.assertLess(rows[0]['geometry'].centroid.distance(shapely.Point(85,55)),.01)
        disjoint=shapely.MultiPolygon([shapely.box(15,0,19,30),shapely.box(27,0,30,30)])
        self.assertEqual(check(dict(q,nominal_regions={'A':disjoint}),rules),[])
