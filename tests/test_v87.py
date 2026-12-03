"""Independent network rules, native DXF readback, and backend-independent startup."""
from dataclasses import asdict, replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import ezdxf
import numpy as np
from shapely.geometry import box

from die_shift_studio.core import Parameters, read_gds
from die_shift_studio.drc import GlobalDRC
from die_shift_studio.network_rules import for_net
from die_shift_studio.settings import ViewSettings
from test_v40 import make_engine


def two_networks():
    geometries={'127/0':[box(-100,-100,500,500)],'128/0':[box(0,0,100,100)],
                '3/0':[box(8,10,55,27),box(8,50,55,67)],
                '4/0':[box(11,12,21,22),box(11,52,21,62)],
                '5/0':[box(8,8,200,29),box(8,48,200,69)]}
    p=Parameters(line_width_um=9,line_space_um=12,annulus_um=1,moving_annulus_um=1,wafer_line_width_um=9,
                 wafer_line_space_um=10,sigma_x_um=0,sigma_y_um=0,sigma_angle_deg=0)
    return make_engine(geometries,p,ViewSettings(drc_tolerance_um=0))


class V87Tests(unittest.TestCase):
    def test_network_width_space_annulus_and_reconstruction_rules(self):
        from die_shift_studio.reconstruction_rules import FixedRules
        from die_shift_studio.contact_probability import contact_probability
        from die_shift_studio.safe_ranges import BoxCertificate
        from die_shift_studio.model_yield import DieEvent
        engine,_,_=two_networks();cfg=ViewSettings(drc_tolerance_um=0)
        try:
            m=engine.contact
            a,b=(m.nodes[m.ids['5/0',i]]['net'] for i in range(2))
            self.assertNotEqual(a,b)
            self.assertEqual(m.network_catalogue.by_ref['4/0',0],a)
            self.assertEqual(m.network_catalogue.by_ref['3/0',1],b)
            key=m.network_catalogue.keys[a]
            p=replace(engine.p,network_rules_enabled=True,network_rules={
                key:dict(line_width_um=25,line_space_um=28,annulus_um=4,wafer_line_width_um=18,moving_annulus_um=4)})
            p=Parameters.from_dict(asdict(p))
            self.assertEqual(for_net(m,p,b).line_width_um,9)
            z=np.zeros((1,3))
            self.assertFalse(GlobalDRC(m,engine.p).frame(z,settings=cfg))
            drc=GlobalDRC(m,p).frame(z,settings=cfg)
            self.assertEqual({(row['net'],row['required_um']) for row in drc if row['kind']=='线宽不足'},{(a,25),(a,18)})
            self.assertEqual({row['required_um'] for row in drc if '异网' in row['kind']},{28})
            self.assertEqual({row['source_index'] for row in drc if '包围' in row['kind']},{0})
            fixed=FixedRules(m,p,cfg)
            self.assertEqual(fixed.dimensions(fixed.refnet['5/0',0]),(25,28))
            self.assertEqual(fixed.dimensions(fixed.refnet['5/0',1]),(9,12))
            self.assertEqual({row.get('source_net') for row in m.current(z,p)['issues']},{a,b})
            for record in m.records:self.assertEqual(contact_probability(m,record,p)['estimate'],1.)
            self.assertEqual(BoxCertificate(m,0,p).check(z[0],z[0]),'contact')
            self.assertFalse(DieEvent(m,p,0).no_contact(z)[0])
        finally:engine.close()

    def test_klayout_dxf_converts_units_and_hierarchy(self):
        from die_shift_studio.native_backend import ModuleBackend
        with TemporaryDirectory() as tmp:
            folder=Path(tmp);source=folder/'测试 轮廓.dxf';target=folder/'转换.oas'
            drawing=ezdxf.new();drawing.units=4
            block=drawing.blocks.new('Trace')
            block.add_lwpolyline([(0,0),(1,0),(1,2),(0,2)],close=True,dxfattribs={'layer':'FIXED_RDL'})
            drawing.modelspace().add_blockref('Trace',(3,4))
            drawing.saveas(source)
            names=ModuleBackend().execute(dict(op='dxf_to_oas',path=str(source),output=str(target),
                options=dict(unit=1000.,dbu=.001,polyline_mode=2,keep_layer_names=True)))
            loaded=read_gds(target)
            key=next(k for k,v in names.items() if v=='FIXED_RDL')
            self.assertEqual(loaded.dbu_um,.001)
            coords=loaded.layers[key][0]
            np.testing.assert_allclose(coords.min(axis=0),[3000,4000])
            np.testing.assert_allclose(coords.max(axis=0),[4000,6000])

    def test_qt_missing_backend_and_network_editor(self):
        from die_shift_studio import native_backend
        from die_shift_studio.gui import MainWindow
        from die_shift_studio.qt_compat import QtWidgets as W

        os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
        app=W.QApplication.instance() or W.QApplication([])
        def until(predicate):
            deadline=monotonic()+12
            while not predicate() and monotonic()<deadline:
                app.processEvents();sleep(.01)
            self.assertTrue(predicate())
        engine,_,_=two_networks();cfg=ViewSettings(drc_tolerance_um=0)
        native_backend.close()
        try:
            with TemporaryDirectory() as tmp:
                folder=Path(tmp)
                class DummyDesktop:
                    def __init__(self,exe):self.info=dict(backend='installed desktop',executable=exe,version='test')
                    def close(self):pass
                exe=folder/'klayout';exe.touch()
                original=native_backend.executable_candidates
                with patch.object(native_backend,'preference_path',return_value=folder/'native.json'), \
                     patch.object(native_backend,'executable_candidates',side_effect=lambda path=None:original(path) if path else []), \
                     patch.object(native_backend,'ModuleBackend',side_effect=ImportError('missing')), \
                     patch.object(native_backend,'DesktopBackend',DummyDesktop):
                    w=MainWindow(folder/'Jobs')
                    errors=[];w.error=errors.append;w.show()
                    try:
                        until(lambda:w.native_tools.available is False and not w._tasks)
                        self.assertTrue(w.open_gds_button.isEnabled())
                        self.assertFalse(w.show_issues.isEnabled())
                        module=engine.contact
                        w.set_data(module.data, {'schema_version':5,'roles':module.roles,'layer_order':module.connections.order,
                                   'parameters':asdict(engine.p),'settings':asdict(cfg)},request_analysis=False)
                        w.run_evaluation()
                        until(lambda:w.result is not None and not w._tasks)
                        self.assertEqual(len(w.result['networks']),2)
                        editor=w.network_editor
                        self.assertFalse(editor.toggle.isChecked())
                        editor.toggle.setChecked(True)
                        self.assertEqual(editor.combo.count(),3)
                        editor.combo.setCurrentIndex(1)
                        first=editor.combo.currentData()
                        self.assertTrue(editor.raw_artist.get_visible())
                        menu=W.QMenu()
                        editor.add_actions(menu,[('5/0',0)])
                        self.assertIn('修改设计规则',[action.text() for action in menu.actions()])
                        with patch.object(W.QInputDialog,'getText',return_value=('Trace A',True)):
                            editor.rename(first)
                        self.assertEqual(editor.combo.currentText(),'Trace A')
                        self.assertEqual(w.project_settings()['network_names'][first],'Trace A')
                        w.fields['line_space_um'].setValue(25)
                        editor.combo.setCurrentIndex(0)
                        spin=w.fields['line_space_um']
                        self.assertEqual(spin.text(),'--')
                        saved=w.project_settings()
                        self.assertEqual(saved['parameters']['network_rules'][first]['line_space_um'],25)
                        self.assertEqual(saved['parameters']['line_space_um'],12)
                        spin.setValue(21)
                        self.assertFalse(w.params().network_rules)
                        self.assertEqual(w.params().line_space_um,21)
                        w.reset_project()
                        until(lambda:not w._tasks)
                        w.native_tools.path.setText(str(exe));w.native_tools.apply()
                        until(lambda:w.native_tools.available is True and not w._tasks)
                        self.assertTrue(w.show_issues.isEnabled())
                        self.assertEqual(native_backend.configured_path(),str(exe))
                        self.assertFalse(errors,errors)
                    finally:
                        w.close();until(lambda:not w.isVisible() and not w._tasks)
        finally:
            engine.close();native_backend.close()
