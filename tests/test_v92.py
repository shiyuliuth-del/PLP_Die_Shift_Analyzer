"""Layer policy, physical pose sampling and seam compatibility."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import ezdxf
import gdstk
import numpy as np
import shapely

from die_shift_studio.core import Parameters,build_case,read_gds
from die_shift_studio.drc_cuts import BRIDGE_KIND,items
from die_shift_studio.dxf_export import snapshot,write as write_dxf
from die_shift_studio.fast_preview import GeometryCache
from die_shift_studio.layer_roles import default_export
from die_shift_studio.layout_export import write
from die_shift_studio.measured_core import Session,write_gds
from die_shift_studio.oas_stream import Store
from die_shift_studio.project import normalize_project
from die_shift_studio.reconstruction_route import RoutePlan
from die_shift_studio.reconstruction_sampling import confidence,package_poses
from die_shift_studio.region_export import write_regions
from die_shift_studio.settings import ViewSettings

ROLES={'127/0':'封装边框','128/0':'芯片边框','4/0':'运动过孔',
       '5/0':'固定RDL','5/7':'网络信息','10/0':'不参与','12/0':'不参与'}


def layout(root):
    lib=gdstk.Library();top=lib.new_cell('Top')
    for shape,layer in [(((-100,-100),(240,180)),127),(((0,0),(100,100)),128),
                        (((8,12),(22,18)),4),(((8,52),(22,58)),4),
                        (((5,10),(180,20)),5),(((5,50),(180,60)),5),
                        (((-40,-40),(-30,-30)),10),(((190,80),(200,90)),12)]:
        top.add(gdstk.rectangle(*shape,layer=layer))
    child=lib.new_cell('Labels');child.add(gdstk.Label('SIG_A',(0,0),layer=5,texttype=7))
    top.add(gdstk.Reference(child,(10,15)),gdstk.Label('SIG_B',(10,55),layer=5,texttype=7))
    path=root/'input.gds';lib.write_gds(path)
    return read_gds(path)


class V92Tests(unittest.TestCase):
    def test_layers_names_rules_and_four_export_readbacks(self):
        with TemporaryDirectory() as folder:
            root=Path(folder);data=layout(root);cache=GeometryCache(data)
            saved=normalize_project({'schema_version':5,'roles':dict(ROLES,**{'10/0':'一并导出'})})
            self.assertEqual(saved['roles']['10/0'],'不参与')
            self.assertTrue(saved['layer_exports']['10/0'])
            self.assertTrue(default_export('固定RDL'))
            self.assertFalse(saved['layer_exports']['5/7'])
            case=build_case(data,ROLES,layer_order=list(ROLES));con=case['connections']
            catalogue=con.network_catalogue;net=catalogue.by_ref['5/0',0];other=catalogue.by_ref['5/0',1]
            self.assertEqual(catalogue.names[catalogue.keys[net]],'SIG_A')
            self.assertEqual(catalogue.names[catalogue.keys[other]],'SIG_B')
            rules={'line_width_um':14.,'line_space_um':50.,'annulus_um':4.}
            p=Parameters(network_rules_enabled=True,network_rules={catalogue.keys[net]:rules},
                         line_width_um=8,line_space_um=9,annulus_um=1,wafer_line_width_um=4)
            cfg=ViewSettings(drc_checks=('width','space','enclosure'),drc_tolerance_um=0)
            selected={'10/0','5/7'}  # Exclude fixed copper and both reference layers.
            frozen=snapshot(data,cache,selected=selected)
            dxf=root/'current.dxf';abc=root/'abc.dxf'
            write_dxf(frozen,dxf);write_regions(frozen,{},ROLES,abc,include_other=True)
            for path in (dxf,abc):
                entities=list(ezdxf.readfile(path).modelspace())
                self.assertEqual({e.dxf.layer for e in entities},{'L10_D0','L5_D7'})
                self.assertEqual({e.dxf.text for e in entities if e.dxftype()=='TEXT'},{'SIG_A','SIG_B'})
            for ext in ('gds','oas'):
                path=root/f'current.{ext}';write(frozen,path,data.dbu_um)
                self.assertEqual(set(read_gds(path).layers),selected)
            session=Session(data,case,ROLES,{},p,cfg,cache,export_layers=selected)
            try:
                _,frozen,receipt=session.run([dict(die=1,dx_um=0,dy_um=0,angle_deg=0)],preview=True,
                                             diagnostic=True,output_policy='omit_failed_regions')
                self.assertEqual(set(frozen.layers),selected)
                self.assertIn(('线宽不足',14.),{(q['kind'],q.get('required_um')) for q in receipt['drc_issues']})
                self.assertIn(50.,{q.get('required_um') for q in receipt['drc_issues'] if '异网' in q['kind']})
                path=root/'measured.gds';write_gds(frozen,path,data.dbu_um)
                self.assertEqual(set(read_gds(path).layers),selected)
                store=Store(root,data.dbu_um,create_cells=False)
                try:
                    store.add_nominal('Nominal',(20.,30.),(0.,0.),lambda:frozen.layers,labels=session.labels)
                    store.add('Posed',frozen.layers,(80.,100.),(0.,0.),labels=session.labels)
                    path=root/'batch.oas';store.write(path)
                finally:store.close()
                output=read_gds(path)
                self.assertEqual(set(output.layers),selected)
                self.assertEqual({row[1:3] for row in output.labels['5/7'] if row[0]=='SIG_A'},
                                 {(30.,45.),(90.,115.)})
            finally:session.close()

    def test_boundary_can_cross_either_physical_via_only_when_enabled(self):
        copper=shapely.box(0,0,100,20)
        moving=shapely.box(5,5,15,15);fixed=shapely.box(85,5,95,15)
        route=RoutePlan('5/0',0,0,(),copper,shapely.LineString([(10,10),(90,10)]),shapely.box(2,2,18,18), (shapely.box(82,2,98,18),),
                        .001,0.)
        route.terminal_vias=((moving,),(fixed,));route.pad_modes=(False,False)
        self.assertIsNone(route.partition(2.,77.))
        safe,_=route.edit(20.,60.,0,2.)
        self.assertGreaterEqual(safe['a'],5.)
        route.allow_via_crossing=True;route.cache.clear()
        crossing=route.partition(2.,77.)
        self.assertIsNotNone(crossing)
        self.assertAlmostEqual(sum(crossing[k].area for k in 'ABC'),copper.area)
        self.assertTrue(route.intersects_via(crossing['near']))
        self.assertTrue(route.intersects_via(crossing['far']))

    def test_cut_drc_keeps_both_logical_seams_with_multipart_geometry(self):
        model=SimpleNamespace(moved=lambda g,owner,states:g)
        seam=shapely.MultiLineString([[(5,0),(5,3)],[(5,7),(5,10)]])
        piece=dict(layer='5/0',index=0,die=0,net=0,source=shapely.box(0,0,40,10),
                   cut=seam,moved_cut=seam,extra_cut=shapely.LineString([(20,0),(20,10)]),
                   interval=(5.,20.),regions={})
        rows=items(model,np.zeros((1,3)),[piece],ViewSettings(),.001)
        self.assertEqual([r['actual_um'] for r in rows if r['kind']==BRIDGE_KIND],[15.])

    def test_declared_normal_sigmas_place_real_mass_inside_non_extreme_drc_threshold(self):
        from scipy.special import ndtr
        p=Parameters(multi_bound_x_um=35,multi_bound_y_um=35,bound_angle_deg=1,
                     sigma_x_um=3.,sigma_y_um=3.,sigma_angle_deg=.02,rho_xy=.65)
        poses=package_poses(p,2,32768,31)
        self.assertAlmostEqual(np.std(poses[:,0,0]),3.,delta=.06)
        self.assertAlmostEqual(np.std(np.degrees(poses[:,0,2])),.02,delta=.0004)
        self.assertAlmostEqual(np.corrcoef(poses[:,0,:2].T)[0,1],.65,delta=.025)
        # A 4µm spacing failure belongs to every sampled pose past the physical
        # threshold, including poses inside the former 17.5µm zero cell.
        event=np.any(poses[:,:,0]>4.,axis=1)
        expected=1.-ndtr(4./3.)**2
        self.assertAlmostEqual(np.mean(event),expected,delta=.01)
        self.assertGreater(confidence(0,64)[1],0.)
        self.assertFalse(np.any(package_poses(replace(p,multi_bound_x_um=0.,multi_bound_y_um=0.,
                                                bound_angle_deg=0.),2,8,0)))
