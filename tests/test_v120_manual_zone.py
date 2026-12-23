"""Manual floating copper, crossing limits, and nominal DXF parity."""
from dataclasses import replace
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import ezdxf
import numpy as np
import shapely

from die_shift_studio.core import GDSData, Parameters, build_case
from die_shift_studio.fast_preview import GeometryCache, PreviewEngine
from die_shift_studio.reconstruction_edits import key
from die_shift_studio.settings import ViewSettings


REF=('2/0',0)
ZERO=np.zeros((1,3))
SHIFT=np.array([[2.,3.,.01]])
SOURCE=shapely.box(0,-10,300,10)


def fixture(moving,fixed,settings,source=SOURCE):
    shapes={'99/0':[shapely.box(-100,-100,500,400)],'98/0':[shapely.box(-40,-70,60,80)],
            '1/0':[shapely.Point(20,0).buffer(6)] if moving else [],
            '2/0':[source],'3/0':[shapely.Point(280,0).buffer(6)] if fixed else []}
    roles=dict(zip(shapes,('封装边框','芯片边框','运动过孔','固定RDL','固定过孔')))
    data=GDSData('fixture.gds',repr((moving,fixed,source.wkb)), 'TOP',['TOP'],.001,
                 {k:[shapely.get_coordinates(p.exterior) for p in rows] for k,rows in shapes.items()},roles)
    case=build_case(data,roles,layer_order=['1/0','2/0','3/0'])
    rules=Parameters(line_width_um=5,line_space_um=5,annulus_um=2,moving_annulus_um=2,
                     single_bound_x_um=6,single_bound_y_um=6,bound_angle_deg=1)
    cache=GeometryCache(data)
    engine=PreviewEngine(cache,case,roles,{},rules,None,case['connections'])
    engine.configure_reconstruction(True,settings)
    return engine.reconstructor


def evaluate(solver,states=ZERO):
    return solver.frame(states,targets={REF},diagnostics=False)


def read_outlines(path):
    from ezdxf.disassemble import recursive_decompose
    from die_shift_studio.region_contract import parse_region_layer
    model=ezdxf.readfile(path).modelspace()
    output={}
    for e in recursive_decompose(model):
        parsed=parse_region_layer(e.dxf.layer)
        if not parsed or parsed[0]!='L2_D0':continue
        assert e.dxftype()=='LWPOLYLINE',e.dxftype()
        output.setdefault(parsed[1],[]).append(shapely.LineString(e.get_points('xy')))
    return {k:shapely.union_all(v) for k,v in output.items()}


class ManualZoneTests(TestCase):
    def test_chinese_gds_and_oas_paths_and_layout_names(self):
        import gdstk
        from die_shift_studio.core import read_gds

        with TemporaryDirectory() as folder:
            root=Path(folder)/'安装目录 中文图纸'
            root.mkdir()
            lib=gdstk.Library()
            lib.new_cell('封装 顶层').add(gdstk.rectangle((0,0),(10,20),layer=7),
                                           gdstk.Label('网络甲',(2,3),layer=8))
            for suffix,write in (('gds',lib.write_gds),('oas',lib.write_oas)):
                path=root/f'批次 甲.{suffix}'
                write(path)
                result=read_gds(path,'封装 顶层')
                self.assertEqual(result.top_name,'封装 顶层')
                self.assertIn('7/0',result.layers)

    def test_both_manual_entry_paths_keep_only_real_endpoints(self):
        polygon=((110,-25),(165,-25),(165,25),(110,25))
        for moving,fixed in ((False,False),(True,False),(False,True)):
            base=fixture(moving,fixed,ViewSettings())
            self.addCleanup(base.close)
            self.assertFalse([q for q in evaluate(base)['pieces'] if q['route_plan']])
            for field in ('reconstruction_added','reconstruction_boxes','reconstruction_angle_boxes'):
                with self.subTest(moving=moving,fixed=fixed,entry=field):
                    data=((*REF,140.,0.,'click','seed'),) if field=='reconstruction_added' else ((REF[0],polygon),)
                    config=ViewSettings.from_dict({field:data})
                    solver=fixture(moving,fixed,config)
                    self.addCleanup(solver.close)
                    nominal=evaluate(solver);posed=evaluate(solver,SHIFT)
                    self.assertFalse(posed['hard_failures'])
                    self.assertTrue(nominal['pieces'][0]['regions']['A'].covers(shapely.Point(140,0)))
                    self.assertEqual(len(posed['endpoint_blocks']),int(moving)+int(fixed))
                    self.assertEqual(len(posed['between_blocks']),2-int(moving)-int(fixed))
                    self.assertTrue(all(not b['locked'] for b in posed['between_blocks']))

    def test_terminal_free_copper_follows_only_its_own_policy_and_exports(self):
        from die_shift_studio.dxf_export import Snapshot
        from die_shift_studio.region_export import write_regions

        config=ViewSettings(reconstruction_added=((*REF,140.,0.,'click','seed'),))
        before=fixture(False,False,config)
        self.addCleanup(before.close)
        blocks=evaluate(before)['between_blocks']
        left=min(blocks,key=lambda b:b['nominal'].bounds[0])
        right=next(b for b in blocks if b is not left)
        config=replace(config,reconstruction_between_overrides=((*left['id'],'die:0'),(*right['id'],'static')))
        solver=fixture(False,False,config)
        self.addCleanup(solver.close)
        posed=evaluate(solver,SHIFT);nominal=evaluate(solver)
        self.assertFalse(posed['hard_failures'])
        blocks={b['mode']:b for b in posed['between_blocks']}
        self.assertFalse(blocks['die:0']['geometry'].equals(left['nominal']))
        self.assertTrue(blocks['static']['geometry'].equals(right['nominal']))
        self.assertFalse(posed['endpoint_blocks'])
        with TemporaryDirectory() as folder:
            path=Path(folder)/'动静区 中文.dxf'
            write_regions(Snapshot({'2/0':(SOURCE.wkb,)},'TOP',None,0),nominal,{'2/0':'固定RDL'},path)
            outlines=read_outlines(path)
            self.assertTrue(outlines['A'].dwithin(shapely.Point(40,-10),.001))
            self.assertTrue(outlines['B'].dwithin(shapely.Point(295,-10),.001))
            self.assertTrue(outlines['C'].dwithin(shapely.Point(140,-10),.001))
            self.assertTrue(shapely.union_all(list(outlines.values())).equals(SOURCE.boundary))

    def test_unanchored_branch_can_be_boxed_off_the_original_route(self):
        source=SOURCE.union(shapely.box(125,0,155,130))
        config=ViewSettings(reconstruction_angle_boxes=(('2/0',((115,50),(165,50),(165,85),(115,85))),))
        solver=fixture(True,True,config,source)
        self.addCleanup(solver.close)
        original=evaluate(solver);posed=evaluate(solver, SHIFT)
        self.assertFalse(posed['hard_failures'])
        self.assertTrue(any(q['regions']['A'].covers(shapely.Point(140,65)) for q in original['pieces']))
        self.assertTrue(any(b['nominal'].covers(shapely.Point(140,115)) for b in posed['between_blocks']))

    def test_crossed_and_partial_via_cuts_retain_connected_preview(self):
        config=ViewSettings(reconstruction_style='linear',reconstruction_boundary_mode='perpendicular')
        original=fixture(True,True,config)
        self.addCleanup(original.close)
        plan=next(e['plan'] for e in original._plans_for_all_poses(None) if e['plan'] is not None)
        identity=key(plan)
        for interval in ((-3.,1.),(.5,7.),(254.,263.)):
            for style in ('linear','c1','c2','arc'):
                config=replace(config,reconstruction_style=style,reconstruction_intervals=((*identity,*interval),),
                               reconstruction_via_crossing_overrides=((*identity,0,True),(*identity,1,True)))
                solver=fixture(True,True,config)
                self.addCleanup(solver.close)
                for y in (-6.,6.):
                    state=np.array([[6.,y,math.radians(1.)]])
                    with self.subTest(interval=interval,style=style,y=y):
                        raw=solver.frame(state,targets={REF},diagnostics=False,_raw=True)
                        frame=evaluate(solver,state)
                        for result in (raw,frame):
                            zone,=result['pieces']
                            self.assertFalse(zone['connection_failed'],zone['warning'])
                            self.assertFalse(zone['regions']['A'].is_empty)
                            self.assertEqual(zone['moved_cut'].geom_type,'LineString')
                            self.assertEqual(zone['extra_cut'].geom_type,'LineString')
                        self.assertFalse(frame['hard_failures'])
                        copper=frame['replacements'][REF[0]][0]['geometry']
                        self.assertEqual(copper.geom_type,'Polygon')
                        for via in solver.vias+solver.stays:
                            actual=solver.model.moved(via['poly'],via['owner'],state)
                            self.assertTrue(copper.buffer(.001).covers(actual))

    def test_opposing_blades_stop_at_a_single_pin_and_leave_full_dxf_outline(self):
        from die_shift_studio.drc_cuts import BRIDGE_KIND,items
        from die_shift_studio.dxf_export import Snapshot
        from die_shift_studio.region_export import write_regions

        config=ViewSettings(reconstruction_style='linear',reconstruction_boundary_mode='perpendicular')
        original=fixture(True,True,config)
        self.addCleanup(original.close)
        plan=next(e['plan'] for e in original._plans_for_all_poses(None) if e['plan'] is not None)
        angles=(math.pi/4,-math.pi/4)
        self.assertIsNone(plan.partition(95.,111.,angles,tight=True))
        stopped,clamped=plan.edit(95.,125.,1,105.,False,0.,lambda a,b:angles)
        self.assertTrue(clamped)
        self.assertAlmostEqual(stopped['b'],115.,places=4)
        pin=stopped['hinge']
        self.assertLess(pin.distance(shapely.Point(125,-10)),.001)
        config=replace(config,reconstruction_intervals=((*key(plan),stopped['a'],stopped['b']),),
                       reconstruction_angles=tuple((*key(plan),side,math.pi/2+angle) for side,angle in enumerate(angles)))
        solver=fixture(True,True,config)
        self.addCleanup(solver.close)
        nominal=evaluate(solver)
        for state in (ZERO,SHIFT,-SHIFT):
            result=evaluate(solver,state)
            self.assertFalse(result['hard_failures'])
            piece,=result['pieces']
            self.assertLess(piece['hinge'].distance(pin),.001)
            self.assertLess(piece['moved_cut'].distance(pin),.001)
            self.assertLess(piece['extra_cut'].distance(pin),.001)
        checks=items(solver.model,ZERO,nominal['pieces'],replace(config,drc_cut_bridge_um=30.),.001)
        self.assertFalse(any(row['kind']==BRIDGE_KIND for row in checks))
        with TemporaryDirectory() as folder:
            path=Path(folder)/'顶点 保持.dxf'
            write_regions(Snapshot({'2/0':(SOURCE.wkb,)},'TOP',None,0),nominal,{'2/0':'固定RDL'},path)
            outlines=read_outlines(path)
            self.assertLess(outlines['C'].intersection(shapely.LineString([(0,-10),(300,-10)])).length,.001)
            self.assertAlmostEqual(sum(g.length for g in outlines.values()),SOURCE.length,places=3)
            self.assertTrue(shapely.union_all(list(outlines.values())).equals(SOURCE.boundary))
