"""Focused Qt regression for reconstruction status and selection ownership."""
from dataclasses import asdict, replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from matplotlib.backend_bases import MouseEvent
import numpy as np

from die_shift_studio.project import project_overlays
from die_shift_studio.settings import ViewSettings
from test_v38 import fixture


class V93Tests(unittest.TestCase):
    def test_legacy_project_keeps_reconstruction_when_both_saved(self):
        opts=project_overlays({'overlays':{'width':True,'reconstruction':True}})
        self.assertTrue(opts['reconstruction'])
        self.assertFalse(opts['width'])
        self.assertTrue(project_overlays({'overlays':{'width':True}})['width'])

    def test_selection_status_modes_and_network_tint(self):
        os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
        from die_shift_studio.gui import MainWindow
        from die_shift_studio.qt_compat import QtWidgets as W
        from die_shift_studio.reconstruction_events import active_region
        from qt_shutdown import close_window

        app=W.QApplication.instance() or W.QApplication([])
        with TemporaryDirectory() as folder:
            w=MainWindow(Path(folder)/'Jobs');w.resize(1440,900);w.show()
            errors=[];w.error=lambda msg:errors.append(str(msg))
            e,data,case=fixture();e.close()
            p=replace(e.p,single_bound_x_um=5.,single_bound_y_um=0.,bound_angle_deg=0.,
                      sigma_x_um=3.,sigma_y_um=0.,sigma_angle_deg=0.,line_width_um=36.)
            cfg=ViewSettings(reconstruction_auto=False,drc_checks=('width','space','enclosure'),
                             animation_enabled=False,reconstruction_grid_nodes=3,
                             reconstruction_forced=(('5/0',0),))
            def wait(predicate):
                deadline=monotonic()+30
                while not predicate() and monotonic()<deadline:
                    app.processEvents();sleep(.01)
                self.assertTrue(predicate(),w.log_bus.text()[-4500:])
                self.assertFalse(errors,errors)
            def click(xy,button):
                x,y=w.ax.transData.transform(xy)
                for name in ('button_press_event','button_release_event'):
                    w.canvas.callbacks.process(name,MouseEvent(name,w.canvas,x,y,button=button))
                app.processEvents()
            def opened_menu(xy):
                menus=[]
                with patch.object(W.QMenu,'popup',lambda menu,*_:menus.append(menu)):
                    click(xy,3)
                self.assertEqual(len(menus),1)
                actions=[a.text() for a in menus[0].actions()]
                menus[0].deleteLater()
                return actions
            try:
                wait(lambda:w.native_tools.available is True and not w._tasks)
                self.assertNotIn('reconstruction_allow_via_crossing',w.setting_fields)
                rows=w.findChildren(W.QHBoxLayout)
                for first,second in (('reconstruction_style','reconstruction_boundary_mode'),
                                     ('reconstruction_allow_moving_pad','reconstruction_drc_trim')):
                    self.assertTrue(any(layout.indexOf(w.setting_fields[first])>=0
                                        and layout.indexOf(w.setting_fields[second])>=0 for layout in rows))
                w.set_data(data,dict(schema_version=5,roles=e.roles,parameters=asdict(p),
                       settings=asdict(cfg),layer_order=case['connections'].order,
                       extreme_view={'mode':'risk','filter_mode':'all'}),request_analysis=False)
                w.run_evaluation();wait(lambda:w.result is not None and not w._tasks and w.current_frame is not None)

                editor=w.network_editor
                global_spin=w.fields['min_die_gap_um'];untinted=global_spin.palette().base().color().name()
                w.controls.setCurrentIndex(w.process_index)
                editor.toggle.setChecked(True);app.processEvents()
                local_spin=w.fields['line_width_um']
                self.assertEqual(local_spin.property('dsaNetworkScope'),'available')
                self.assertEqual(local_spin.palette().base().color().name(),'#f1f6fc')
                editor.combo.setCurrentIndex(1);app.processEvents()
                self.assertEqual(local_spin.palette().base().color().name(),'#e4f0fc')
                self.assertEqual(global_spin.palette().base().color().name(),untinted)
                editor.toggle.setChecked(False);app.processEvents()
                self.assertEqual(local_spin.palette().base().color().name(),untinted)
                wait(lambda:not w._tasks and w.result is not None)
                if w.dirty:
                    w.run_evaluation();wait(lambda:not w.dirty and not w._tasks)

                w.width_toggle.setChecked(True)
                w.reconstruction_toggle.setChecked(True)
                self.assertFalse(w.width_toggle.isChecked())
                self.assertFalse(w.width_yield.timer.isActive())
                wait(lambda:w.reconstruction_yield.bank is not None and not w._tasks)
                self.assertTrue(w.current_frame['nominal_global'])
                self.assertEqual(w.reconstruction_overlay.risk_bank()['configuration'],w.view_settings.reconstruction_key())
                zones=w.reconstruction_overlay.zone_views
                self.assertTrue(zones)
                self.assertNotIn('pending',{value[1] for value in zones.values()})
                ref=('5/0',0)
                block=next(b for b in w.reconstruction_overlay.endpoint_views.values() if b['ref']==ref)
                xy=block['geometry'].representative_point().coords[0]
                click(xy,1);self.assertEqual(w.selection.selected_between['id'],block['id'])
                selected_label_text=[a.get_text() for a in w.reconstruction_overlay.labels if a.get_visible()]
                self.assertTrue(any('失效概率' in text for text in selected_label_text),selected_label_text)
                self.assertTrue(any(a.startswith(('运动端铜区','固定端铜区')) for a in opened_menu(xy)))
                self.assertEqual(w.selection.selected_between['id'],block['id'])
                click(xy,1);self.assertEqual(w.selection.selected,[ref])
                self.assertTrue(opened_menu(xy)[0].startswith('5/0 #1'))
                self.assertEqual(w.selection.selected,[ref])
                self.assertIsNone(w.selection.selected_between)

                w.selection.apply_hits([ref,('4/0',0)],'replace')
                self.assertTrue(opened_menu(xy)[0].startswith('已选 2 个图形'))
                self.assertEqual(w.selection.selected,[ref,('4/0',0)])
                self.assertEqual(w.extreme_table.currentRow(),0)
                self.assertGreater(w.extreme_table.rowCount(),1)
                w.extreme_table.setCurrentCell(1,0)
                wait(lambda:w.current_frame is not None and np.any(w.current_frame['states']) and not w._tasks)
                q=next(v[0] for v in w.reconstruction_overlay.zone_views.values()
                       if (v[0]['layer'],v[0]['index'])==ref)
                pos=active_region(q).representative_point()
                if pos.is_empty:pos=q['source'].representative_point()
                click(pos.coords[0],1)
                texts=[a.get_text() for a in w.reconstruction_overlay.labels if a.get_visible()]
                self.assertTrue(any('图形失效概率 ≈ 100.' in text and '%' in text for text in texts),texts)
                self.assertFalse(any('区间' in text for text in texts))
                self.assertNotIn('区间',w.width_yield.label.toolTip())

                from die_shift_studio.reconstruction_overlay import CUT_COLOR,FREE_CUT_COLOR
                boundary=q['extra_cut'].interpolate(.5,normalized=True).coords[0]
                def via_menu(text):
                    menus=[]
                    with patch.object(W.QMenu,'popup',lambda menu,*_:menus.append(menu)):
                        click(boundary,3)
                    self.assertEqual(len(menus),1)
                    action=next(a for a in menus[0].actions() if a.text()==text)
                    action.trigger();menus[0].deleteLater()
                    wait(lambda:not w._tasks)
                via_menu('禁用过孔位置限制')
                self.assertEqual(w.reconstruction_overlay.handle_color(q,'extra'),FREE_CUT_COLOR)
                self.assertEqual(w.reconstruction_overlay.handle_color(q,'moved'),CUT_COLOR)
                via_menu('启用过孔位置限制')
                self.assertEqual(w.reconstruction_overlay.handle_color(q,'extra'),CUT_COLOR)

                w.width_toggle.setChecked(True)
                self.assertFalse(w.reconstruction_toggle.isChecked())
                self.assertIsNone(w.reconstruction_yield.evidence)
                self.assertFalse(any(a.get_visible() for a in w.reconstruction_overlay.labels))
            finally:
                close_window(app,w)
