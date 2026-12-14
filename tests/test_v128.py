from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase

import shapely

from RealDataAnalyse.quadrants import inputs, reference_frames, point_to_board
from die_shift_studio.connection_curves import ordered_faces
from die_shift_studio.reconstruction_edits import preserve_partition, reset_partition
from die_shift_studio.settings import ViewSettings
from test_v120_manual_zone import fixture, evaluate


class Release128Tests(TestCase):
    def test_cut_order_uses_actual_endpoints(self):
        a=shapely.LineString([(0,0),(2,10)])
        b=shapely.LineString([(2,0),(0,10)])
        for face in (b,b.reverse()):
            left,right,strip=ordered_faces(a,face,.001)
            self.assertFalse(left.intersects(right))
            self.assertTrue(strip.equals(shapely.box(0,0,2,10)))
            self.assertEqual({*left.coords,*right.coords},{*a.coords,*b.coords})
        self.assertIsNone(ordered_faces(a,shapely.LineString([(0,0),(0,10)]),.001))

    def test_preserve_reset_and_restore(self):
        cfg=ViewSettings(reconstruction_auto=False)
        r=fixture(True,True,cfg)
        self.addCleanup(r.close)
        saved=preserve_partition(cfg,r,evaluate(r))
        self.assertTrue(saved.reconstruction_intervals)
        restored=ViewSettings.from_dict(asdict(saved))
        self.assertEqual(restored.reconstruction_trace_widths,(('2/0',0,5.),))
        self.assertEqual(restored.bind_trace_widths(lambda ref: 22.),restored)
        self.assertEqual(reset_partition(restored),cfg)

    def test_no_record_quadrants_and_repeated_grid_keys(self):
        with TemporaryDirectory() as path:
            root=Path(path)
            (root/'TransInfo.txt').touch()
            with self.assertRaisesRegex(ValueError,'TransRecord.csv.*Partition0'):
                inputs(root)
            for i in range(5):
                chip=root/f'Partition{i}'/'101'
                chip.mkdir(parents=True)
                (chip/'AllDieoffsetInfo.csv').touch()
            self.assertEqual(inputs(root)[0],[root/'TransInfo.txt'])
            (root/'TransRecord.csv').touch()
            self.assertEqual(inputs(root)[0][0].name,'TransRecord.csv')
        grids={};refs={};offsets={};conflicts={}
        for q in range(1,5):
            key=(q,'101')
            grids[key]={};conflicts[key]=set();offsets[key]=(0.,0.)
            for i in range(6):
                x,y=100*q+i,i*i
                grids[key][i,0]=(1,['','','',str(x),str(y)])
                refs.setdefault((i,0),[]).append((x+.015,y-.03))
        frames=reference_frames(grids,{'101':refs},offsets,conflicts,2,Event())
        for q in range(1,5):
            x,y=point_to_board((100*q,0),(0,0),(0,0),frames[q])[0]
            self.assertAlmostEqual(x,100*q+.015)
            self.assertAlmostEqual(y,-.03)
