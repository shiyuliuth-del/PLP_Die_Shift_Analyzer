"""Portable ABC outlines and straight active seams at large offsets."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import ezdxf
import numpy as np
import shapely

from die_shift_studio.core import Parameters
from die_shift_studio.dxf_export import Snapshot
from die_shift_studio.dxf_input import load
from die_shift_studio.fast_preview import PreviewEngine
from die_shift_studio.region_export import write_regions
from die_shift_studio.settings import ViewSettings
from test_v120_manual_zone import evaluate, fixture, SOURCE, ZERO
from test_v121_zone_edges import box_settings, hinged_settings


class PortableRegionTests(TestCase):
    def import_engine(self, path, folder):
        data, project = load(path, folder)
        self.assertTrue(project.get('overlays', {}).get('reconstruction'), data.import_warnings)
        case = data.prepared_case
        rules = replace(Parameters.from_dict(project['parameters'], require_rdl=False),
                        annulus_um=2., line_width_um=5., line_space_um=5.)
        engine = PreviewEngine(data.geometry_cache, case, project['roles'], {},
                               rules, None, case['connections'])
        self.addCleanup(engine.close)
        engine.configure_reconstruction(True, ViewSettings.from_dict(project['settings']))
        return engine, project

    def test_foreign_dxf_restores_a_hinge_and_roundtrips_its_cuts(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / '原图.dxf'
            doc = ezdxf.new()
            doc.units = 13
            model = doc.modelspace()
            model.add_lwpolyline([(-100,-100),(500,-100),(500,400),(-100,400)],
                                 close=True,dxfattribs={'layer':'PKG_REF'})
            model.add_lwpolyline([(-40,-70),(60,-70),(60,80),(-40,80)],
                                 close=True,dxfattribs={'layer':'DIE_REF'})
            for layer,points in {
                    'L2_D0_A':[(105,10),(0,10),(0,-10),(125,-10)],
                    'L2_D0_B':[(125,-10),(300,-10),(300,10),(145,10)],
                    'L2_D0_C':[(145,10),(105,10)]}.items():
                model.add_lwpolyline(points,dxfattribs={'layer':layer})
            model.add_circle((20,0),6,dxfattribs={'layer':'L1_D0'})
            model.add_circle((280,0),6,dxfattribs={'layer':'L3_D0'})
            doc.saveas(path)
            engine,job = self.import_engine(path,root)
            solver = engine.reconstructor
            frame = evaluate(solver)
            zone, = frame['pieces']
            self.assertIsNotNone(zone.get('hinge'))
            self.assertEqual(len(zone['hinge_edges']),4)
            self.assertEqual(job['roles']['1/0'],'运动过孔')
            self.assertEqual(job['roles']['3/0'],'固定过孔')
            member, = zone['graph_members']
            plan=member['route_plan']
            point=plan.route.interpolate(min(plan.length,member['interval'][1]+2)).coords[0]
            edited,part = solver.edited(member,1,point)
            self.assertIsNotNone(part)
            self.assertNotEqual(part['b'], member['interval'][1])
            self.assertTrue(edited.reconstruction_intervals)
            snapshot = Snapshot({k:tuple(g.wkb for g in v['geometry'])
                                 for k,v in engine.bound.cache.layers.items()},'DXF',None,0)
            export = root / '继续编辑.dxf'
            write_regions(snapshot,frame,job['roles'],export,edit_metadata={'roles':job['roles']},include_other=True)
            restored,_ = self.import_engine(export,root)
            second, = evaluate(restored.reconstructor)['pieces']
            self.assertLess(zone['hinge'].distance(second['hinge']),.002)
            for name in ('cut','nominal_extra_cut'):
                self.assertLess(zone[name].hausdorff_distance(second[name]),.002)

    def test_large_hinge_motion_keeps_two_straight_seams_attached(self):
        identity,settings = hinged_settings()
        rules = (*identity,1,1,'die:0'),(*identity,0,1,'static')
        for style in ('linear','c2'):
            solver = fixture(True,True,replace(settings,reconstruction_style=style,
                                               reconstruction_hinge_edge_overrides=rules))
            self.addCleanup(solver.close)
            result=evaluate(solver,np.array([[32.,-24.,.12]]))
            zone,=result['pieces']
            self.assertFalse(result['hard_failures'])
            self.assertEqual(result['replacements']['2/0'][0]['geometry'].geom_type,'Polygon')
            near,far=zone['moved_cut'],zone['extra_cut']
            self.assertEqual([len(g.coords) for g in (near,far)],[2,2])
            self.assertLess(near.boundary.distance(far.boundary),solver.tol)
            for cut in (near,far):
                self.assertLess(cut.difference(zone['regions']['A'].boundary.buffer(solver.tol)).length,solver.tol)
            if style=='linear':
                pin=near.boundary.intersection(far.boundary)
                outer=shapely.LineString([max(cut.coords,key=lambda xy:pin.distance(shapely.Point(xy)))
                                          for cut in (near,far)])
                copper=result['replacements']['2/0'][0]['geometry']
                self.assertLess(outer.difference(copper.boundary.buffer(solver.tol)).length,solver.tol)

    def test_failed_route_displays_a_complete_outline(self):
        from die_shift_studio.reconstruction_diagnostic import display

        result=dict(hard_failures=[(('2/0',0),'约束冲突')],
                    pieces=[dict(layer='2/0',index=0,source=SOURCE,connection_failed=True,
                                 regions={'A':shapely.box(90,-10,110,10)})],
                    replacements={'2/0':[dict(indices=(0,),geometry=shapely.MultiPolygon(
                        [shapely.box(0,-10,90,10),shapely.box(110,-10,300,10)]))]})
        diagnostic=display(result,np.zeros((1,2)),ZERO)
        self.assertEqual(diagnostic['hard_failures'],result['hard_failures'])
        self.assertTrue(diagnostic['replacements']['2/0'][0]['geometry'].equals(SOURCE))
        self.assertFalse(diagnostic['failed_segments'])

    def test_via_inside_transition_uses_actual_copper_for_enclosure(self):
        settings=box_settings(shapely.box(10,-30,80,30),drc_checks=('enclosure',))
        pose=np.array([[4.,6.,.03]])
        for source,expected in ((SOURCE,False),(shapely.box(0,-6.5,300,6.5),True)):
            solver=fixture(True,True,settings,source)
            self.addCleanup(solver.close)
            result=solver.frame(pose,targets={('2/0',0)})
            self.assertFalse(result['hard_failures'])
            self.assertEqual(any('包围不足' in row['kind'] for row in result['violations']),expected)
