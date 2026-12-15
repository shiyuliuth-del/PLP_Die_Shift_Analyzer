from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from types import SimpleNamespace
import shapely
from die_shift_studio.app_icon import icon_image
from die_shift_studio.reconstruction_route import RoutePlan
from die_shift_studio.reconstruction_edits import missing_drag_handles,key
from die_shift_studio.user_errors import describe
from RealDataAnalyse.layer_runner import publish_panel


class RevisionTests(TestCase):
    def test_report_pair(self):
        with TemporaryDirectory() as folder:
            root=Path(folder)
            target=root/'板.oas'
            staged=root/'temp.oas'
            report=root/'report.csv'
            stop=Event()
            staged.write_bytes(b'old')
            report.write_bytes(b'first')
            final=publish_panel(staged,target,report,stop)
            self.assertEqual(final,root/'板_reports'/'compensation.csv')
            report.write_bytes(b'second')
            with self.assertRaises(OSError):publish_panel(staged,target,report,stop)
            stop.set()
            with self.assertRaises(InterruptedError):publish_panel(staged,target,report,stop)
            self.assertEqual((target.read_bytes(),final.read_bytes()),(b'old',b'first'))

    def test_icon_and_feedback(self):
        first,second=icon_image(),icon_image(True)
        self.assertEqual(first.getchannel('A').tobytes(),second.getchannel('A').tobytes())
        r,g,b,a=second.getpixel((30,110))
        self.assertGreater(g,max(r,b))
        text=describe('保存工程','Traceback (most recent call last):\nPermissionError: a','未写入')
        for expected in ('保存工程','权限','未写入'):self.assertIn(expected,text)
        self.assertNotIn('Traceback',text)

    def test_drag_tail_and_merged_handles(self):
        line=shapely.LineString([(i,0) for i in range(201)])
        source=line.buffer(18)
        plan=RoutePlan('2/0',0,0,(),source,line,shapely.Polygon(),(),.001,8.)
        plan.terminal_vias=tuple(tuple(shapely.Point(i,0).buffer(4) for i in group) for group in ((0,12),(188,200)))
        plan=plan.with_via_crossing((True,True))
        self.assertAlmostEqual(plan.drag_projection((117.,1.),100.,(100.,1.),0),117.)
        for side in (0,1):
            part,_=plan.edit(40.,160.,side,plan.cut_limits()[side],False,0.)
            self.assertGreater(min(part['near'].length,part['far'].length),1.)
            self.assertTrue(part['a']<0 if side==0 else part['b']>200)
        ident=key(plan)
        before=SimpleNamespace(reconstruction_intervals=())
        after=SimpleNamespace(reconstruction_intervals=((*ident,40.,160.),))
        self.assertEqual(missing_drag_handles(before,after,{}),{ident})
        plan.identity='merged'
        plan.merged_keys=(ident,)
        frame=dict(pieces=[dict(route_plan=plan,moved_cut=part['near'],extra_cut=part['far'])])
        self.assertFalse(missing_drag_handles(before,after,frame))
