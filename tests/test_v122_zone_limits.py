"""Real XD46 controls, nominal boundaries, and the retained release projects."""
import json
from pathlib import Path
from unittest import TestCase

import numpy as np
import shapely

from die_shift_studio.core import Parameters, build_case, read_gds
from die_shift_studio.fast_preview import GeometryCache, PreviewEngine
from die_shift_studio.gds_merge import restore_project_geometry
from die_shift_studio.project import normalize_project
from die_shift_studio.settings import ViewSettings
from die_shift_studio.zone_limits import LimitIndex, first_conflict
from RealDataAnalyse.projects import CASE_INPUTS

ROOT=Path(__file__).resolve().parents[1]


def engine_for(folder):
    path,=sorted((ROOT/'Jobs'/folder).glob('*.dshift.json'))
    project=normalize_project(json.loads(path.read_text(encoding='utf-8')))
    data,project=restore_project_geometry(read_gds(path.parent/project['gds_path'],project['top_cell']),project)
    roles=project['roles'];case=build_case(data,roles,layer_order=project['layer_order'])
    settings=ViewSettings.from_dict(project['settings'])
    engine=PreviewEngine(GeometryCache(data),case,roles,{},Parameters.from_dict(project['parameters']),None,case['connections'])
    engine.configure_reconstruction(True,settings)
    return engine,settings


def nominal_zone(piece):
    return {'A':piece['nominal_regions']['A'],'near':piece['cut'],'far':piece['nominal_extra_cut']}


class ZoneLimitTests(TestCase):
    def test_release_drawings_preview_nominal_and_moved(self):
        for folder in CASE_INPUTS:
            with self.subTest(folder=folder):
                engine,settings=engine_for(folder)
                try:
                    r=engine.reconstructor
                    states=np.zeros((len(engine.bound.centers),3))
                    engine.configure_drc(True,settings)
                    frame=engine.frame(states)
                    self.assertTrue(frame['layers'])
                    self.assertIn('drc_locations',frame)
                    self.assertIn('reconstruction',frame)
                    if folder=='XD46_SC9211':
                        ref=('15/0',1)
                        # Use the same assembled data shown by the application.
                        cuts=[q for q in frame['reconstruction']['pieces'] if (q['layer'],q['index'])==ref]
                        self.assertEqual(len(cuts),2)
                        cuts.sort(key=lambda q:q['nominal_regions']['A'].centroid.y)
                        lower,upper=map(nominal_zone,cuts)
                        self.assertIsNone(first_conflict([lower,upper],r.tol))
                        for zone in (lower,upper):
                            self.assertGreater(zone['near'].length,190.)
                            self.assertGreater(zone['far'].length,190.)
                        # The released handle at the reported point keeps its
                        # original normal while tracking a nearby drag position.
                        from die_shift_studio.branch_regions import editable_piece
                        target=lower['far'].interpolate(.45,normalized=True)
                        handle=editable_piece(cuts[0],target.coords[0],'extra')
                        plan=handle['route_plan'];a,b=handle['interval']
                        self.assertAlmostEqual(handle['boundary_angles'][1],0.,places=6)
                        limits=LimitIndex([upper],r.tol)
                        shifted,_=plan.edit(a,b,1,b+12.,corner_snap=0.,accept=lambda part:not limits.conflicts(part))
                        self.assertIsNotNone(shifted)
                        self.assertGreater(shifted['b'],b)
                        self.assertGreater(shifted['far'].length,190.)
                        self.assertFalse(limits.conflicts(shifted))
                    states[0]=(1.,-1.,.001)
                    moved=engine.frame(states)
                    self.assertTrue(moved['layers'])
                    self.assertEqual(tuple(moved['states'][0]),(1.,-1.,.001))
                    self.assertIn('drc_locations',moved)
                    for rows in moved['reconstruction']['replacements'].values():
                        self.assertTrue(all(q['geometry'].is_valid for q in rows))
                    print('PREVIEW_RELEASE_CASE_PASS',folder,len(frame['reconstruction']['pieces']),len(moved['reconstruction']['pieces']),flush=True)
                finally:engine.close()

    def test_crossing_or_overlapping_edits_stop_at_adjacent_zone_and_can_resume(self):
        from die_shift_studio.reconstruction_route import RoutePlan

        source=shapely.box(0,-10,200,10)
        route=RoutePlan('2/0',0,0,(),source,shapely.LineString([(0,0),(200,0)]),
                        shapely.Polygon(),(),.001,0.,cut_mode='manual')
        front=route.partition(40.,70.,tight=True)
        neighbor=route.partition(85.,120.,(.45,.15),tight=True)
        limits=LimitIndex([neighbor],route.tolerance)
        self.assertFalse(limits.conflicts(front))
        self.assertTrue(limits.conflicts(route.partition(40.,84.,tight=True)))
        limited,held=route.edit(40.,70.,1,100.,corner_snap=0.,accept=lambda p:not limits.conflicts(p))
        self.assertTrue(held)
        self.assertGreater(limited['b'],70.)
        self.assertLess(limited['b'],85.)
        self.assertFalse(limits.conflicts(limited))
        resumed,held=route.edit(limited['a'],limited['b'],1,66.,corner_snap=0.,accept=lambda p:not limits.conflicts(p))
        self.assertFalse(held)
        self.assertEqual(resumed['b'],66.)
        self.assertIsNone(first_conflict([resumed,neighbor],route.tolerance))
