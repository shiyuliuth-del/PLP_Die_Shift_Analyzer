"""Verify expanded coordinates and shared ownership with an independent reader."""
import hashlib
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace

import gdstk
import klayout.db as k
import numpy as np
from shapely import Polygon, box

from die_shift_studio.oas_stream import Store, polygons, verify_crc
from die_shift_studio.oas_validation import verify_crc_and_sha256


def read_regions(path):
    layout = k.Layout()
    layout.read(str(path))
    top = layout.top_cell()
    return {(info.layer, info.datatype): k.Region(top.begin_shapes_rec(layer)).flatten()
            for layer in layout.layer_indexes() for info in [layout.get_info(layer)]}


class SharedOasTests(unittest.TestCase):
    def test_fixed_material_can_be_shared_between_whole_and_deformed_rdl(self):
        nominal = box(-10, -4, 20, 4)
        deformed = Polygon([(-10,-4),(0,-4),(20,0),(20,8),(0,4),(-10,4)])
        expected = nominal.intersection(deformed)
        with tempfile.TemporaryDirectory() as folder:
            plain = Path(folder)/'direct.oas'
            packed = Path(folder)/'compressed.oas'
            for path, enabled in ((plain, False), (packed, True)):
                store = Store(folder, .001, create_cells=False, compress_output=enabled)
                try:
                    sources = {('2/0', 0): (11,)}
                    snapshot = SimpleNamespace(layers={'2/0':[nominal.wkb]}, fixed_sources=sources)
                    store.add_nominal('A', (0,0), (0,0), lambda:snapshot.layers, load_snapshot=lambda:snapshot)
                    store.add('B', {'2/0':[deformed.wkb]}, (-100.0005,0), (0,0), fixed_sources=sources)
                    result=store.write(path)
                finally:
                    store.close()
                self.assertEqual(result['unique_geometry_cells'], int(enabled))
                self.assertTrue(verify_crc(path))
            layout=gdstk.read_oas(packed)
            common=next(cell for cell in layout.cells if cell.name == 'G_COMMON')
            self.assertEqual(len(layout.top_level()[0].references), 2)
            self.assertAlmostEqual(sum(p.area() for p in common.polygons), expected.area)
            self.assertTrue((read_regions(plain)[2,0]^read_regions(packed)[2,0]).is_empty())

    def test_crc_and_digest_share_one_stream_and_reject_modified_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'out.oas'
            store = Store(folder, .001, create_cells=False)
            try:
                store.add('A', {'1/0': [box(0, 0, 1, 1).wkb]}, (0, 0), (0, 0))
                store.write(path)
            finally:
                store.close()
            data = path.read_bytes()
            self.assertEqual(verify_crc_and_sha256(path), hashlib.sha256(data).hexdigest())
            stop = threading.Event()
            stop.set()
            with self.assertRaises(InterruptedError):
                verify_crc_and_sha256(path, stop)
            path.write_bytes(data[:-1] + bytes([data[-1]^1]))
            self.assertIsNone(verify_crc_and_sha256(path))

    def test_last_package_can_remove_all_common_geometry(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            final, stage = root/'out.oas', root/'partial.oas'
            store = Store(root, .001, checkpoint_destination=stage, compress_output=True, create_cells=False)
            try:
                store.add('A', {'1/0': [box(0, 0, 1, 1).wkb]}, (0, 0), (0, 0))
                store.flush()
                self.assertTrue(verify_crc(stage))
                self.assertEqual({c.name for c in gdstk.read_oas(stage).cells}, {'TopCell','G_COMMON'})
                store.add('B', {'1/0': [box(2, 0, 3, 1).wkb]}, (-10, 20), (0, 0))
                receipt = store.write(final)
            finally:
                store.close()
            self.assertEqual(receipt['unique_geometry_cells'], 0)
            for path in (final, stage):
                self.assertTrue(verify_crc(path))
                layout = gdstk.read_oas(path)
                self.assertEqual([c.name for c in layout.cells], ['TopCell'])
                actual = {tuple(p.bounding_box()[0]) for p in layout.cells[0].polygons}
                self.assertEqual(actual, {(0., 0.), (-8., 20.)})

    def test_shared_static_and_fixed_trace_preserve_grid_and_checkpoints(self):
        rng = np.random.default_rng(96)
        board = box(-100, -100, 100, 100)
        # Deliberately intricate, immobile board details plus a pad with a hole.
        statics = [box(x, y, x+1, y+1).wkb for x, y in rng.uniform(-95, 95, (350, 2))]
        pad = box(-12, -2, -7, 2).difference(box(-11, -1, -8, 1))
        nominal_trace = box(-10, -1, 10, 1)
        other_trace = box(20, 20, 24, 23)
        stable_trace = box(25, 25, 27, 28)
        nominal = {'1/0': [board.wkb], '2/0': [pad.wkb], '3/0': statics,
                   '4/0': [nominal_trace.wkb, other_trace.wkb, stable_trace.wkb]}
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
                            snapshot = SimpleNamespace(layers=nominal,fixed_sources={('4/0',0):(7,)})
                            store.add_nominal(f'B{index}', position, (-100, -100), lambda: nominal, labels=labels,
                                              load_snapshot=lambda:snapshot)
                            continue
                        dy = (index+1) * .15
                        copper = Polygon([(-10, -1), (0, -1), (10, -1+dy), (10, 1+dy), (0, 1), (-10, 1)])
                        # This pose represents an omitted fixed side. It must not
                        # reference the matching shared copper from the others.
                        if index == 17:
                            copper = box(40, 50, 45, 52)
                        other = other_trace if index % 2 else box(21, 20, 25, 23)
                        traces = [copper.wkb, other.wkb, stable_trace.wkb]
                        if index in (0, 4):
                            traces.append(stable_trace.wkb)
                        store.add(f'B{index}', {**nominal, '4/0': traces}, position, (-100, -100),
                                  fixed_sources={('4/0', 0): (7,)}, labels=labels,
                                  errors=[dict(bounds_um=[5, 5, 6, 6], die_ids=[1], severity='serious')],
                                  die_count=1, failure_outline=board.wkb if index == 17 else None)
                        if index == 4:
                            store.flush()
                            self.assertTrue(verify_crc(stage))
                            early_layout = gdstk.read_oas(stage)
                            earlier = early_layout.top_level()[0]
                            self.assertEqual(len(earlier.get_polygons(layer=1, datatype=0)), 5)
                            if compress_output:
                                shared = next(cell for cell in early_layout.cells if cell.name == 'G_COMMON')
                                self.assertGreater(sum(p.area() for p in shared.polygons if p.layer == 4), 26)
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
                common = next((cell for cell in library.cells if cell.name == 'G_COMMON'), None)
                self.assertEqual(bool(common), compress_output)
                self.assertEqual(receipt['unique_geometry_cells'], int(compress_output))
                self.assertEqual({name for name in names if name.startswith('G_')},
                                 {'G_TEMPLATE', 'G_COMMON'} if compress_output else {'G_TEMPLATE'})
                if common is not None:
                    self.assertEqual({p.layer for p in common.polygons}, {1, 2, 3, 4})
                    self.assertEqual([round(p.area()) for p in common.polygons if p.layer == 4], [6])
                    self.assertFalse(common.references)
                self.assertEqual(len(top.get_polygons(layer=4, datatype=0)), 62)
                if not create_cells:
                    self.assertFalse(any(name.startswith('B') for name in names))
                    if compress_output:
                        self.assertEqual(sum(ref.cell_name == common.name for ref in top.references), 20)
                    else:
                        self.assertEqual(names, {'TopCell', 'G_TEMPLATE'})
                else:
                    packages = [ref.cell for ref in top.references if ref.cell_name.startswith('B')]
                    self.assertEqual({cell.name for cell in packages}, {f'B{i}' for i in range(20)})
                    if compress_output:
                        for package in packages:
                            self.assertEqual([ref.cell_name for ref in package.references], [common.name])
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
