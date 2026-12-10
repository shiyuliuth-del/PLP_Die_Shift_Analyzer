"""Edit free copper through the normal overlay and save only named projects."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import gdstk
import shapely
from shapely.affinity import rotate

from die_shift_studio.branch_regions import editable_piece
from die_shift_studio.core import read_gds
from die_shift_studio.hinge_edges import actual_runs
from test_v120_manual_zone import SOURCE, evaluate, fixture
from test_v121_zone_edges import box_settings


class InteractionAndAutosaveTests(TestCase):
    def test_floating_box_uses_a_route_through_both_seams(self):
        angled=rotate(shapely.box(115,-25,156,25),36,origin=(135,0))
        bend=shapely.box(0,-10,163,10).union(shapely.box(143,0,163,100))
        for source,selection in ((SOURCE,angled),(bend,shapely.box(120,-15,151,15))):
            for vias in ((False,False),(True,False),(False,True)):
                with self.subTest(bounds=source.bounds,vias=vias):
                    cfg=box_settings(selection)
                    solver=fixture(*vias,cfg,source)
                    try:
                        zone,=evaluate(solver)['pieces']
                        for side,name in enumerate(('moved_cut','extra_cut')):
                            q=editable_piece(zone,zone[name].centroid.coords[0],('moved','extra')[side])
                            plan=q['route_plan'];start=q['interval'][side]
                            destination=start+(12 if side else -12)
                            self.assertLess(destination,plan.length)
                            self.assertGreaterEqual(destination,0)
                            updated,part=solver.edited(q,side,plan.route.interpolate(destination).coords[0])
                            self.assertIsNotNone(part)
                            self.assertAlmostEqual(part['b' if side else 'a'],destination,delta=.01)
                            self.assertTrue(updated.reconstruction_intervals)
                            next_solver=fixture(*vias,updated,source)
                            try:
                                following,=evaluate(next_solver)['pieces']
                                self.assertAlmostEqual(following['interval'][side],destination,delta=.01)
                            finally:next_solver.close()
                    finally:solver.close()

    def test_hinge_hit_geometry_follows_repaired_outer_boundary(self):
        original=shapely.LineString([(0,0),(100,0)])
        copper=shapely.Polygon([(0,0),(35,0),(40,8),(60,8),(65,0),(100,0),(100,25),(0,25)])
        edge=dict(id=('2/0',1),radius=15.,geometry=original,mode='static')
        final,=actual_runs((edge,),copper,.001)
        self.assertTrue(copper.boundary.covers(final['geometry']))
        self.assertFalse(final['geometry'].equals(original))

    def test_named_project_autosaves_committed_edits(self):
        from die_shift_studio.gui import MainWindow,W
        from qt_shutdown import close_window

        app=W.QApplication.instance() or W.QApplication([])
        with TemporaryDirectory() as folder:
            directory=Path(folder)
            source=directory/'图纸.gds'
            lib=gdstk.Library();lib.new_cell('TOP').add(gdstk.rectangle((0,0),(100,10),layer=2))
            lib.write_gds(source)
            window=MainWindow(jobs_dir=directory/'Jobs')
            try:
                window.set_data(read_gds(source),request_analysis=False)
                window.setting_fields['autosave_enabled'].setChecked(True)
                self.assertEqual(window.job_combo.currentIndex(),0)
                window.autosave.check()
                self.assertFalse(list(window.jobs_dir.glob('*/*.json')))

                path=window.jobs_dir/'实验'/'实验.dshift.json'
                window.write_project(path);window.refresh_jobs()
                window.setting_fields['autosave_interval_minutes'].setValue(3)
                window.edit_history.record()
                window.compensation_boxes['2/0'].setValue(4.125)
                window.autosave.check()
                saved=json.loads(path.read_bytes())
                self.assertEqual(saved['layer_compensation']['2/0'],4.125)
                self.assertEqual(saved['settings']['autosave_interval_minutes'],3)
                self.assertTrue(saved['settings']['autosave_enabled'])

                window.compensation_boxes['2/0'].setValue(8.)
                window.cut_drag.state={}
                try:window.autosave.check()
                finally:window.cut_drag.state=None
                self.assertEqual(json.loads(path.read_bytes())['layer_compensation']['2/0'],4.125)
                window.autosave.check()
                self.assertEqual(json.loads(path.read_bytes())['layer_compensation']['2/0'],8.)
                window.reset_project()
                self.assertFalse(window.autosave.timer.isActive())
            finally:close_window(app,window)
