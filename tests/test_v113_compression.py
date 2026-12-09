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
    def test_fixed_layer_switch_preserves_other_shared_geometry(self):
        from die_shift_studio.oas_stream import Store
        from shapely.geometry import box

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            layout = {'2/0': [box(0, 0, 10, 5).wkb], '3/0': [box(14, 0, 16, 2).wkb]}
            for keep in (False, True):
                output = root / f'{keep}.oas'
                store = Store(root, .001, create_cells=keep, compress_output=True, private_layers=('2/0',))
                try:
                    store.add('Package_1', layout, (0, 0), (0, 0), fixed_sources={('2/0', 0): (0,)})
                    store.add_nominal('Package_2', (20, 0), (0, 0), lambda: layout)
                    store.write(output)
                finally:
                    store.close()
                result = gdstk.read_oas(output)
                common = result['G_COMMON']
                self.assertFalse(common.get_polygons(layer=2, datatype=0))
                self.assertEqual(len(common.get_polygons(layer=3, datatype=0)), 1)
                copper = result['TopCell'].get_polygons(layer=2, datatype=0)
                self.assertEqual(sorted(int(p.area()) for p in copper), [50, 50])
                self.assertEqual(sorted(p.bounding_box()[0][0] for p in copper), [0, 20])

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

    def test_large_boundary_split_reduces_serialized_size(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            baseline, compressed = root/'baseline.oas', root/'compressed.oas'
            library = gdstk.Library()
            top = library.new_cell('TopCell')
            heights = np.random.default_rng(1).integers(42, 48, 150)
            common_edge = list(zip(np.linspace(99, 1, len(heights)), heights))
            for index in range(16):
                tail = [(100+index,0),(100+index,20),(100,20),(100,40)] if index % 2 else [
                    (100,20),(105+index,20),(105+index,40),(100,40)]
                cell = library.new_cell(f'Package_{index}')
                cell.add(gdstk.Polygon([*common_edge,(0,40),(0,0),(100,0),*tail],layer=2))
                top.add(gdstk.Reference(cell,(index*150,0)))
            library.write_oas(baseline,compression_level=9,detect_trapezoids=True)
            rewrite(baseline,compressed,settings(0,False,1,True,9),True,[(2,0)],[0,0,100,50],True,{},Event())
            result = gdstk.read_oas(compressed)
            self.assertEqual(len(result['G_COMMON'].polygons),1)
            self.assertLess(compressed.stat().st_size,baseline.stat().st_size)
            self.assertFalse(gdstk.boolean(top.get_polygons(),result['TopCell'].get_polygons(),'xor',precision=.001))

    def test_standard_quadrant_folder(self):
        project=Path(__file__).resolve().parents[1]/'Jobs/SH22_四象限验证'
        meta=load_folder(project)
        self.assertEqual(Path(meta['measurement']['root']),project/'RealDataAnalyse/Excel')
        self.assertEqual(len(meta['files']),8)
