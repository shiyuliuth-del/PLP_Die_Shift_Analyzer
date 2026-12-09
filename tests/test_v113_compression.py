import tempfile
import unittest
from pathlib import Path
from threading import Event

import gdstk
import numpy as np
from shapely.geometry import Polygon

from RealDataAnalyse.result_geometry import rewrite, ring, settings
from RealDataAnalyse.projects import load_folder


class CompressionTests(unittest.TestCase):
    def test_simplify_and_relax(self):
        points = np.array([(0,0),(0,0),(2,0),(8,0),(10,0),(10,8),
                           (7,8.2),(6.5,8.21),(4,8.2),(0,8)],dtype=float)
        basic = ring(points,.001,settings(.1))
        final = ring(points,.001,settings(.1,True,1))
        self.assertLess(len(basic),len(points))
        self.assertLess(Polygon(final).symmetric_difference(Polygon(points)).area,1)
        self.assertTrue(Polygon(final).is_valid)
        self.assertFalse(np.array_equal(final,basic))
        for point in [(0,0),(10,0),(10,8),(0,8)]:
            self.assertIn(point,map(tuple,final))

    def test_fixed_material_in_both_hierarchies(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            source=root/'source.oas'
            lib=gdstk.Library()
            top=lib.new_cell('TopCell')
            x = np.arange(200, dtype=float) / 10
            y = np.random.default_rng(27).uniform(20, 29, len(x))
            contour = np.vstack((np.column_stack((10 + x, y)), [[29.9,10],[10,10]]))
            for i in range(12):
                p=lib.new_cell(f'Package_{i}')
                p.add(gdstk.Polygon(contour,layer=2))
                p.add(gdstk.rectangle((50+i,60),(70,80+i),layer=2))
                top.add(gdstk.Reference(p,(i*100,0)))
            lib.write_oas(source)
            for keep in (True,False):
                out=root/f'{keep}.oas'
                rewrite(source,out,settings(0,False,1,True,8),True,[(2,0)],[0,0,100,100],keep,{},Event())
                result=gdstk.read_oas(out)
                common=next(c for c in result.cells if c.name=='G_COMMON')
                self.assertTrue(common.polygons)
                self.assertEqual(sum(c.name.startswith('Package_') for c in result.cells),12 if keep else 0)
                self.assertFalse(gdstk.boolean(top.get_polygons(),result.top_level()[0].get_polygons(),'xor',precision=.001))

    def test_partial_reuse_requires_large_boundary_contact(self):
        from shapely.geometry import box
        from die_shift_studio.oas_fixed_copper import boundary_remainder

        original = box(0,0,100,100)
        with self.assertRaises(ValueError):
            boundary_remainder(original, box(20,20,80,80))
        with self.assertRaises(ValueError):
            boundary_remainder(original, box(0,0,5,100))
        block = box(0,0,60,100)
        self.assertTrue(boundary_remainder(original,block).union(block).equals(original))

    def test_standard_quadrant_folder(self):
        project=Path(__file__).resolve().parents[1]/'Jobs/SH22_四象限验证'
        meta=load_folder(project)
        self.assertEqual(Path(meta['measurement']['root']),project/'RealDataAnalyse/Excel')
        self.assertEqual(len(meta['files']),8)
