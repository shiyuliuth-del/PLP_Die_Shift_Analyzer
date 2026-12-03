"""Verify expanded coordinates and shared ownership with an independent reader."""
from pathlib import Path
import tempfile
import unittest

import gdstk
import klayout.db as k
import numpy as np
from shapely import Polygon, box

from die_shift_studio.oas_stream import Store, polygons, verify_crc


def read_regions(path):
    layout = k.Layout()
    layout.read(str(path))
    top = layout.top_cell()
    return {(info.layer, info.datatype): k.Region(top.begin_shapes_rec(layer)).flatten()
            for layer in layout.layer_indexes() for info in [layout.get_info(layer)]}


class SharedOasTests(unittest.TestCase):
    def test_shared_static_and_fixed_trace_preserve_grid_and_checkpoints(self):
        rng = np.random.default_rng(96)
        board = box(-100, -100, 100, 100)
        # Deliberately intricate, immobile board details plus a pad with a hole.
        statics = [box(x, y, x+1, y+1).wkb for x, y in rng.uniform(-95, 95, (350, 2))]
        pad = box(-12, -2, -7, 2).difference(box(-11, -1, -8, 1))
        fixed = box(-10, -1, 0, 1)
        nominal_trace = box(-10, -1, 10, 1)
        other_trace = box(20, 20, 24, 23)
        nominal = {'1/0': [board.wkb], '2/0': [pad.wkb], '3/0': statics,
                   '4/0': [nominal_trace.wkb, other_trace.wkb]}
        labels = {'3/0': [('test mark', -4.0005, 9.0005)]}
        template = (polygons({'7/0': [box(-5., -5., 0., 0.).wkb]}, .001), {'7/0': 'Template'})
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            outputs = {}
            for create_cells, compress_output in ((False, False), (False, True), (True, False), (True, True)):
                key = create_cells, compress_output
                final = root / f'{create_cells}-{compress_output}.oas'
                stage = final.with_suffix('.partial.oas')
                store = Store(root, .001, checkpoint_destination=stage, template=template,
                              error_layer=(65535, 0), error2_layer=(65534, 0), failure_layer=(65533, 0),
                              create_cells=create_cells, compress_output=compress_output,
                              static_layers=('1/0', '2/0', '3/0'), load_nominal=lambda: nominal)
                try:
                    for index in range(20):
                        position = (index * 333.0005 - 2000, index * -314.001)
                        if index >= 18:
                            store.add_nominal(f'B{index}', position, (-100, -100), lambda: nominal, labels=labels)
                            continue
                        dy = (index+1) * .15
                        copper = Polygon([(-10, -1), (0, -1), (10, -1+dy), (10, 1+dy), (0, 1), (-10, 1)])
                        # This pose represents an omitted fixed side. It must not
                        # reference the matching shared copper from the others.
                        if index == 17:
                            copper = box(5, -1, 10, 1)
                        other = other_trace if index % 2 else box(21, 20, 25, 23)
                        store.add(f'B{index}', {**nominal, '4/0': [copper.wkb, other.wkb]}, position, (-100, -100),
                                  fixed_parts={('4/0', 0): fixed.wkb}, labels=labels,
                                  errors=[dict(bounds_um=[5, 5, 6, 6], die_ids=[1], severity='serious')],
                                  die_count=1, failure_outline=board.wkb if index == 17 else None)
                        if index == 4:
                            store.flush()
                            self.assertTrue(verify_crc(stage))
                            earlier = gdstk.read_oas(stage).top_level()[0]
                            self.assertEqual(len(earlier.get_polygons(layer=1, datatype=0)), 5)
                    receipt = store.write(final)
                finally:
                    store.close()
                self.assertIs(receipt['compress_output'], compress_output)
                self.assertEqual((receipt['cells'], receipt['nominal_packages'], receipt['failed_packages']), (20, 2, 1))
                for path in (final, stage):
                    self.assertTrue(verify_crc(path))
                library = gdstk.read_oas(final)
                top = library.top_level()[0]
                names = {cell.name for cell in library.cells}
                common = [cell for cell in library.cells if cell.name.startswith('G_STATIC_')]
                fixed_cells = [cell for cell in library.cells if cell.name.startswith('G_FIXED_') and
                               any(poly.area() == 20 for poly in cell.polygons)]
                self.assertEqual(len(common), int(compress_output))
                self.assertEqual(len(fixed_cells), int(compress_output))
                if not create_cells:
                    self.assertFalse(any(name.startswith('B') for name in names))
                    if compress_output:
                        self.assertEqual(sum(ref.cell_name == common[0].name for ref in top.references), 20)
                        self.assertEqual(sum(ref.cell_name == fixed_cells[0].name for ref in top.references), 17)
                    else:
                        self.assertEqual(names, {'TopCell', 'G_TEMPLATE'})
                else:
                    packages = [ref.cell for ref in top.references if ref.cell_name.startswith('B')]
                    self.assertEqual({cell.name for cell in packages}, {f'B{i}' for i in range(20)})
                    if compress_output:
                        for package in packages:
                            refs = [ref.cell_name for ref in package.references]
                            self.assertIn(common[0].name, refs)
                            self.assertTrue(all(name.startswith(('G_STATIC_', 'G_FIXED_')) for name in refs))
                        self.assertEqual(sum(package.get_polygons(layer=65534, datatype=0) != []
                                             for package in packages), 18)
                    else:
                        self.assertEqual(len(names), 22)  # TopCell, template and 20 packages.
                        self.assertTrue(all(not cell.references for cell in packages))
                    failed = next(cell for cell in packages if cell.name == 'B17')
                    self.assertTrue(any(poly.layer == 65533 for poly in failed.polygons))
                outputs[key] = (read_regions(final), read_regions(stage), final.stat().st_size,
                                sorted((label.text, tuple(label.origin)) for label in top.get_labels()))
            flat = outputs[False, False]
            for key, (final_regions, stage_regions, _, text) in outputs.items():
                self.assertEqual(text, flat[3], key)
                for baseline, regions in zip(flat[:2], (final_regions, stage_regions)):
                    self.assertEqual(regions.keys(), baseline.keys())
                    for layer in regions:
                        self.assertTrue((regions[layer] ^ baseline[layer]).is_empty(), (key, layer))
            self.assertLess(outputs[False, True][2], flat[2] // 3)


if __name__ == '__main__':
    unittest.main()
