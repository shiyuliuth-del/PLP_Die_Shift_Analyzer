"""Geometry/measurement integration checks, without starting reconstruction."""
from dataclasses import replace
import copy
import json
from pathlib import Path
import random
import sqlite3
import tempfile
import threading
import unittest

import gdstk
from shapely import affinity
from shapely.geometry import Polygon

from . import rigid_backend as backend
from .rigid_engine.core import Pose,center
from .rigid_engine.dual import prepare,analyze_dual,fast_analysis,body_pose
from .measurements import nominal_geometry
from .runner import Runner
from .storage import Ledger

ROOT=Path(__file__).resolve().parents[1]
PROJECT=ROOT/'Jobs'/'SH22'/'SH22.dshift.json'


class IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.settings,cls.doc,cls.cfg=backend.load_config(PROJECT)

    def test_complete_stack_and_nominal_enclosure(self):
        specs=prepare(self.doc,self.cfg)
        self.assertEqual(len(analyze_dual(self.doc,self.cfg,specs).rows),88)
        self.assertEqual({s['name'] for s in specs},{'主DIE_V0:1_up','副DIE_V0:1_up','V1:2_down','V1:2_up'})
        self.assertTrue(analyze_dual(self.doc,self.cfg,specs).feasible)
        self.assertEqual(self.cfg.rdl_layers['UBM'],(2,0))
        self.assertEqual(self.cfg.via_layers['V1:2'],(4,0))

    def test_vector_search_matches_detailed_geometry(self):
        rng=random.Random(5211);specs=prepare(self.doc,self.cfg)
        def pose():return Pose(rng.uniform(-30,30),rng.uniform(-30,30),rng.uniform(-2,2))
        for _ in range(10):
            cfg=replace(self.cfg,main_pose=pose(),sub_pose=pose(),bodies={k:pose() for k in self.cfg.bodies})
            a,b=analyze_dual(self.doc,cfg,specs),fast_analysis(self.doc,cfg,specs)
            self.assertEqual(a.feasible,b.feasible)
            for x,y in zip(a.rows,b.rows):
                self.assertEqual(x['ok'],y['ok']);self.assertAlmostEqual(x['signed'],y['signed'],places=7)
            for x,y in zip(a.edges,b.edges):
                self.assertEqual(x['ok'],y['ok']);self.assertAlmostEqual(x['gap'],y['gap'],places=7)

    def test_positive_negative_measurement_rotation_and_written_geometry(self):
        for sign in (1,-1):
            with tempfile.TemporaryDirectory() as tmp:
                backend._init_worker(PROJECT,self.settings,str(Path(tmp)/'cancel'))
                payload=dict(cell='Package_000000001',position_um=[10000,-10000],
                             dies=[dict(die=i+1,dx_um=sign,dy_um=sign,angle_deg=sign*.02) for i in range(2)])
                cfg=backend._pose_config(payload)
                self.assertAlmostEqual(cfg.main_pose.angle,-sign*.02)
                cfg=replace(cfg,bodies={'RDL1':Pose(sign,sign,0),'V1:2':Pose()})
                result=analyze_dual(self.doc,cfg)
                self.assertTrue(result.feasible)
                out=Path(tmp)/'package.oas'
                self.assertTrue(backend._emit_package(payload,cfg,result,True,str(out)))
                decoded={}
                for p in gdstk.read_oas(out).top_level()[0].get_polygons():decoded.setdefault((p.layer,p.datatype),[]).append(Polygon(p.points))
                self.assertEqual(set(decoded),set(self.doc.layers))
                ox,oy=self.doc.frame(cfg.pkg_layer).bounds[:2]
                # Independent CCW construction, checking a full DIE contour, not just its center.
                for die in self.doc.dies(cfg.die_layer):
                    expected=affinity.translate(affinity.rotate(die,sign*.02,origin=center(die)),xoff=sign-ox,yoff=sign-oy)
                    self.assertLess(min(expected.hausdorff_distance(q) for q in decoded[cfg.die_layer]),.0015)
                # UBM must remain fixed even when all DIE poses are nonzero.
                for ubm in self.doc.layers[(2,0)]:
                    expected=affinity.translate(ubm,xoff=-ox,yoff=-oy)
                    self.assertLess(min(expected.hausdorff_distance(q) for q in decoded[(2,0)]),.0015)

    def test_disabled_layers_and_rejected_package_contains_no_copper(self):
        settings=copy.deepcopy(self.settings);settings['disabled_bodies']=['RDL1','V1:2']
        with tempfile.TemporaryDirectory() as tmp:
            backend._init_worker(PROJECT,settings,str(Path(tmp)/'cancel'))
            payload=dict(cell='Package_000000001',position_um=[0,0],dies=[
                dict(die=1,dx_um=85,dy_um=-50,angle_deg=1.4),dict(die=2,dx_um=0,dy_um=0,angle_deg=0)])
            out=Path(tmp)/'reject.oas';r=backend._solve_package(1,'outlier',payload,str(out))
            self.assertFalse(r['feasible']);self.assertGreater(r['bad_ports'],0)
            self.assertEqual(r['input_dies'][0]['dx_um'],85)
            self.assertTrue(all(p['disabled'] and p['dx']==p['dy']==p['angle']==0 for p in r['poses'].values()))
            self.assertEqual({(p.layer,p.datatype) for p in gdstk.read_oas(out).top_level()[0].get_polygons()},{(900,0)})

    def test_single_die_n3_stack(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'n3.gds';lib=gdstk.Library(unit=1e-6,precision=1e-9);cell=lib.new_cell('TEST')
            cell.add(gdstk.rectangle((0,0),(1000,1000),layer=5),gdstk.rectangle((100,100),(400,400),layer=6))
            cell.add(gdstk.ellipse((200,200),10,layer=3))
            for layer in (1,7,2):cell.add(gdstk.rectangle((100,100),(800,800),layer=layer))
            cell.add(gdstk.ellipse((500,500),10,layer=4),gdstk.ellipse((600,600),10,layer=8));lib.write_gds(source)
            settings=dict(self.settings,source=str(source),rdl_layers={'RDL1':[1,0],'RDL2':[7,0],'UBM':[2,0]},via_layers={'V1:2':[4,0],'V2:3':[8,0]})
            _,doc,cfg=backend.load_config(PROJECT,settings)
            self.assertIsNone(cfg.sub_index)
            self.assertEqual(len(prepare(doc,cfg)),5)
            self.assertTrue(analyze_dual(doc,cfg).feasible)

    def test_runner_dispatch_and_cancel_preserves_previous_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            task=Path(tmp)/'test.sqlite';out=Path(tmp)/'previous.oas';out.write_bytes(b'previous-output')
            with closing_ledger(task) as ledger:
                ledger.set('die_count',2);ledger.set('nominal_geometry',nominal_geometry(backend.project_info(PROJECT)))
                payload=dict(cell='Package_000000001',position_um=[0,0],dies=[dict(die=i+1,dx_um=0,dy_um=0,angle_deg=0) for i in range(2)])
                ledger.db.execute('insert into packages(seq,package,cell,payload) values(1,?,?,?)',('test',payload['cell'],json.dumps(payload)));ledger.db.commit()
            stop=threading.Event();stop.set()
            # Positional arguments are how the existing plan runner invokes Runner.
            runner=Runner(str(task),'unused',str(PROJECT),str(out),1,backend='LayerCompensation',stop=stop)
            self.assertIsInstance(runner,backend.RigidRunner)
            with self.assertRaises(InterruptedError):runner.run()
            self.assertEqual(out.read_bytes(),b'previous-output')


from contextlib import closing as closing_ledger_context
def closing_ledger(path):return closing_ledger_context(Ledger(path))


if __name__=='__main__':unittest.main()
