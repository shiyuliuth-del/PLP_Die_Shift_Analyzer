"""Rigid hinge runs, signed motion and strict local KLayout selection."""
import itertools
import os
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import numpy as np
import shapely

from die_shift_studio import native_backend as nb
from die_shift_studio.branch_regions import assemble
from die_shift_studio.reconstruction import compose_feature
from test_v120_manual_zone import SOURCE, evaluate, fixture
from test_v121_zone_edges import hinged_settings


class HingeTests(TestCase):
    def test_different_controls_share_only_the_pin(self):
        ident,cfg=hinged_settings()
        r=fixture(True,True,cfg)
        self.addCleanup(r.close)
        rows=evaluate(r)['pieces'][0]['graph_members']
        centers=np.vstack([r.model.bound.centers[0],[250,0]])
        r.model=SimpleNamespace(bound=SimpleNamespace(centers=centers))
        r.active_dies={0,1}
        modes=('static','die:0','die:1','max','min','average')
        full=os.environ.get('DSA_FULL_HINGE_MATRIX')=='1'
        cases=itertools.product(modes,repeat=4) if full else (
            ('static','static','static','die:0'),('die:0','die:0','die:0','die:1'),
            ('die:1','max','die:0','static'),('static','die:0','static','die:1'),
            ('die:1','average','min','die:0'),('die:1','max','max','die:0'))
        for j,combo in enumerate(cases):
            for k,style in enumerate(('linear','arc','c1','c2')):
                overrides=tuple((*ident,i//2,i%2,m) for i,m in enumerate(combo))
                r.settings=replace(cfg,reconstruction_style=style,reconstruction_hinge_edge_overrides=overrides)
                for pose in ([[4.,2.,.012],[-3.,-2.,-.008]],[[26.,-15.,.045],[-25.,14.,-.04]]):
                    st=np.array(pose)*(-1 if (j+k)%2 else 1)
                    with self.subTest(combo=combo,style=style,pose=pose):
                        q,=assemble(r,SOURCE,rows,st,nominal_key=('nom',))
                        g,_=compose_feature(SOURCE,[q],.001,True)
                        self.assertTrue(q['valid'] and g.is_valid and g.geom_type=='Polygon' and not g.interiors)
                        for cut in (q['moved_cut'],q['extra_cut']):
                            self.assertEqual(len(cut.coords),2)
                            self.assertLess(cut.distance(q['hinge']),.001)
                            self.assertLess(cut.difference(q['bridge'].boundary.buffer(.002)).length,.002)
                        self.assertEqual(len(q['hinge_edges']),4)
                        for edge in q['hinge_edges']:
                            if edge['mode']!='static':continue
                            start,end=np.asarray(edge['nominal'].coords)[:2]
                            segment=shapely.LineString((start,.5*(start+end)))
                            self.assertLess(segment.difference(g.boundary.buffer(.002)).length,.002)


class NativeSelectionTests(TestCase):
    def test_internal_preference_survives_restart_and_never_discovers_desktop(self):
        nb.close()
        with TemporaryDirectory() as temp,patch.object(nb,'preference_path',return_value=Path(temp)/'klayout.json'), \
             patch.dict(os.environ,{'DIE_SHIFT_NATIVE_BACKEND':'desktop'}), \
             patch.object(nb,'executable_candidates',side_effect=AssertionError('desktop probe')):
            nb.preference_path().write_text('{"path":"saved"}',encoding='utf8')
            try:
                self.assertFalse(nb.module_only())
                self.assertTrue(nb.select_module(True)['self_check'])
                nb.close()
                self.assertEqual(nb.backend().info['backend'],'Python module')
                self.assertEqual(nb.configured_path(),'saved')
                nb.close()
                with patch.object(nb,'ModuleBackend',side_effect=ImportError('missing')):
                    with self.assertRaisesRegex(RuntimeError,'内置'):nb.backend()
            finally:nb.close()

    def test_checkbox_controls_path_and_switches_without_losing_it(self):
        from die_shift_studio.gui import MainWindow,W
        from qt_shutdown import close_window
        app=W.QApplication.instance() or W.QApplication([])
        nb.close()
        with TemporaryDirectory() as temp,patch.object(nb,'preference_path',return_value=Path(temp)/'klayout.json'):
            folder=Path(temp)
            w=MainWindow(folder/'Jobs')
            def wait():
                end=monotonic()+15
                while monotonic()<end:
                    app.processEvents()
                    if not w._tasks and not tools.worker and not tools.pending.isActive() and tools.available:return
                    sleep(.01)
                self.fail(tools.status.text())
            try:
                tools=w.native_tools
                w.show();wait()
                self.assertFalse(tools.internal.isChecked())
                self.assertEqual(tools.internal.text(),'')
                tools.internal.click();wait()
                self.assertTrue(nb.module_only())
                self.assertFalse(tools.path.isEnabled())
                self.assertEqual(nb.backend().info['backend'],'Python module')
                tools.internal.click();wait()
                self.assertFalse(nb.module_only())
                self.assertTrue(tools.path.isEnabled())
            finally:
                close_window(app,w)
                nb.close()
