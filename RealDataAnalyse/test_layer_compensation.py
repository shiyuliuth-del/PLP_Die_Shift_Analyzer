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
    def setUpClass(cls):
        global PROJECT
        if not backend.config_path(PROJECT).exists():
            # The external six-layer sample is optional. Build a separate
            # two-DIE test drawing with 20 V0 and 34 two-sided V1 ports.
            temp=tempfile.TemporaryDirectory()
            cls.addClassCleanup(temp.cleanup)
            original=PROJECT
            cls.addClassCleanup(lambda:globals().update(PROJECT=original))
            PROJECT=Path(temp.name)/'fixture.dshift.json'
            PROJECT.write_text('{}')
            source=PROJECT.parent/'stack.gds'
            lib=gdstk.Library()
            cell=lib.new_cell('STACK')
            cell.add(gdstk.rectangle((0,0),(1400,1000),layer=5),
                     gdstk.rectangle((100,100),(650,850),layer=6),
                     gdstk.rectangle((750,100),(1250,800),layer=6))
            for i in range(20):
                x=200+100*(i%5)+600*(i//10);y=200+100*((i//5)%2)
                cell.add(gdstk.ellipse((x,y),8,layer=3),gdstk.rectangle((x-30,y-30),(x+30,y+30),layer=1))
            for i in range(34):
                x=100+70*(i%17);y=550+100*(i//17)
                cell.add(gdstk.ellipse((x,y),8,layer=4))
                for layer in (1,2):
                    cell.add(gdstk.rectangle((x-30,y-30),(x+30,y+30),layer=layer))
            lib.write_gds(source)
            config=backend.config_path(PROJECT)
            config.parent.mkdir()
            config.write_text(json.dumps(dict(schema=1,source=source.name,package_layer=[5,0],die_layer=[6,0],
                                              v0_layer=[3,0],rdl_layers={'RDL1':[1,0],'UBM':[2,0]},via_layers={'V1:2':[4,0]})))
        cls.settings,cls.doc,cls.cfg=backend.load_config(PROJECT)

    def test_local_threshold_layers(self):
        from .layer_runner import LocalThresholds
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local = LocalThresholds(PROJECT, root, backend.project_info(PROJECT), threading.Event())
            for i, dx in enumerate((1.,2.)):
                payload = dict(cell=f'Package_{i}', position_um=[i*2000,0],
                               dies=[dict(die=j,dx_um=dx,dy_um=0,angle_deg=0) for j in (1,2)],
                               use_nominal=i==0, skip_drc=i==1)
                local.rows.append((i, local.calculate(payload)))
            output, report = local.combine(None, None)
            panel, = gdstk.read_oas(output).top_level()
            self.assertEqual(len(panel.references), 2)
            self.assertIn('UNCHECKED', report.read_text(encoding='utf-8-sig'))
            self.assertIn('NOMINAL', report.read_text(encoding='utf-8-sig'))
            left = sorted(p.bounding_box()[0][0] for p in panel.get_polygons(layer=6, datatype=0))
            self.assertAlmostEqual(left[2]-left[0], 2002., places=3)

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

    def test_native_dispatch_publication_and_cancel(self):
        from unittest.mock import patch
        from .layer_runner import LayerRunner

        class Service:
            endpoint='test'
            def request(self,command,args,**kw):
                if command=='output.configure':
                    self.folder=Path(args['output_directory'])
                    return {}
                if command=='batch.begin':
                    return dict(result=dict(batch_id='run',output_mode=args['output_mode'],
                                            segmented_output=False,queue_limit=1,threads=1))
                if command=='batch.submit':
                    return dict(task_id=args['cell'])
                if command=='batch.end':
                    return dict(task_id='end')
                raise AssertionError(command)

            def wait_task(self,task_id,stop,timeout):
                if task_id!='end':
                    return dict(cell=task_id,output_mode='per_layer_cells',feasible=True,
                                failed_packages=0,error_rectangles=0,error2_rectangles=0)
                stage=self.folder/'panel.oas'
                report=self.folder/'result.csv'
                stage.write_bytes(b'panel')
                report.write_bytes(b'report')
                return dict(path=str(stage),compensation_report=str(report),cells=1,
                            failed_packages=0,segmented_output=False)

        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            task=root/'test.sqlite'
            out=root/'Output'/'native.oas'
            project=root/'project.json'
            project.write_text('{}')
            with closing_ledger(task) as ledger:
                ledger.set('die_count',2)
                ledger.set('count',1)
                ledger.db.execute('insert into packages(seq,package,cell,payload) values(1,?,?,?)',
                                  ('1','P1',json.dumps(dict(cell='P1',dies=[]))))
                ledger.db.commit()
            info=dict(capabilities=dict(native_layer_cells=True),die_count=2,session_identity='test',source=str(root/'source.gds'))
            stop=threading.Event()
            def dispatch():
                return Runner(str(task),'unused',str(project),str(out),1,backend='LayerCompensation',stop=stop)
            with patch('RealDataAnalyse.layer_runner.connect',return_value=(Service(),info,False)) as connect:
                runner=dispatch()
                self.assertIsInstance(runner,LayerRunner)
                result=runner.run()
                report=out.parent/'native_reports'/'compensation.csv'
                self.assertTrue(report.samefile(result['compensation_report']))
                stop.set()
                with self.assertRaises(InterruptedError):dispatch().run()
                self.assertEqual(connect.call_count,1)
                self.assertEqual((out.read_bytes(),report.read_bytes()),(b'panel',b'report'))

    def test_completed_panel_and_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            task=Path(tmp)/'panel.sqlite'
            out=Path(tmp)/'panel.oas'
            with closing_ledger(task) as ledger:
                ledger.set('die_count',2)
                ledger.set('nominal_geometry',nominal_geometry(backend.project_info(PROJECT)))
                for seq,offset in enumerate((0,1),1):
                    payload=dict(cell=f'Package_{seq:09d}',position_um=[seq*2000,0],
                                 dies=[dict(die=i,dx_um=offset,dy_um=0,angle_deg=0) for i in (1,2)])
                    ledger.db.execute('insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                                      (seq,str(seq),payload['cell'],json.dumps(payload)))
                ledger.db.commit()
            runner=backend.RigidRunner(task,PROJECT,out,workers=2)
            result=runner.run()
            self.assertEqual(result['passed_packages'],2)
            self.assertEqual(len(gdstk.read_oas(out).top_level()[0].references),2)
            self.assertTrue((Path(result['reports'])/'manifest.json').is_file())

    def test_rigid_cancel_preserves_previous_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            task=Path(tmp)/'test.sqlite';out=Path(tmp)/'previous.oas';out.write_bytes(b'previous-output')
            with closing_ledger(task) as ledger:
                ledger.set('die_count',2);ledger.set('nominal_geometry',nominal_geometry(backend.project_info(PROJECT)))
                payload=dict(cell='Package_000000001',position_um=[0,0],dies=[dict(die=i+1,dx_um=0,dy_um=0,angle_deg=0) for i in range(2)])
                ledger.db.execute('insert into packages(seq,package,cell,payload) values(1,?,?,?)',('test',payload['cell'],json.dumps(payload)));ledger.db.commit()
            stop=threading.Event();stop.set()
            runner=backend.RigidRunner(task,PROJECT,out,workers=1,stop=stop)
            self.assertIsInstance(runner,backend.RigidRunner)
            with self.assertRaises(InterruptedError):runner.run()
            self.assertEqual(out.read_bytes(),b'previous-output')


from contextlib import closing as closing_ledger_context
def closing_ledger(path):return closing_ledger_context(Ledger(path))


if __name__=='__main__':unittest.main()
