"""V100 regressions: clean A/B/C OAS cuts, cross-corner toggle, straight-edge auto zones, and stability."""
from pathlib import Path
import tempfile
import unittest

import gdstk
import klayout.db as k
import numpy as np
from shapely import LineString, Point, Polygon, box

from die_shift_studio.oas_fixed_copper import clean_simple, inscribed
from die_shift_studio.oas_stream import Store, verify_crc
from die_shift_studio.reconstruction_route import RoutePlan
from die_shift_studio.settings import ViewSettings


def _read_klayout_regions(path):
    layout = k.Layout()
    layout.read(str(path))
    top = layout.top_cell()
    return {
        (info.layer, info.datatype): k.Region(top.begin_shapes_rec(layer)).flatten()
        for layer in layout.layer_indexes()
        for info in [layout.get_info(layer)]
    }


class V100Tests(unittest.TestCase):
    def test_cross_corner_setting_defaults_and_key(self):
        default_cfg = ViewSettings()
        self.assertTrue(default_cfg.reconstruction_cross_corner)
        off_cfg = ViewSettings.from_dict({'reconstruction_cross_corner': False})
        self.assertFalse(off_cfg.reconstruction_cross_corner)
        self.assertNotEqual(default_cfg.reconstruction_key(), off_cfg.reconstruction_key())

    def test_straight_edge_auto_zone_preference_and_no_node_crossing(self):
        # L-shaped trace: long straight horizontal arm (0..180, y in [-10, 10]) + vertical arm (160..180, y in [-10, 120]).
        # Corner is around (170, 0). Moving via at (10, 0), fixed via at (170, 110).
        source = box(0, -10, 180, 10).union(box(160, -10, 180, 120))
        route = LineString([(10, 0), (170, 0), (170, 110)])
        land = Point(10, 0).buffer(8, quad_segs=16).intersection(source)
        anchor = Point(170, 110).buffer(8, quad_segs=16).intersection(source)
        plan = RoutePlan('5/0', 0, 0, (('4/0', 0),), source, route, land, (anchor,), 0.001, 0.0)
        nodes = plan.node_stations()
        self.assertGreater(len(nodes), 0, 'Expected corner node stations along L-shaped trace')
        # Both cross_corner=True (straight-edge preference) and cross_corner=False must pick a corner-free straight segment.
        for cross in (True, False):
            part = plan.choose(10.0, cross_corner=cross)
            self.assertIsNotNone(part)
            self.assertEqual(plan.interior_corner_count(part['a'], part['b']), 0)
            self.assertLessEqual(plan.width_variation(part['a'], part['b']), 0.05)

    def test_oas_compression_rejects_self_intersecting_and_uses_clean_b_boundary(self):
        # Clean B region is [-10, 0] x [-4, 4]; A+C deforms differently across two packages.
        b_region = box(-10, -4, 0, 4)
        pkg0 = Polygon([(-10, -4), (0, -4), (20, -2), (20, 6), (0, 4), (-10, 4)])
        pkg1 = Polygon([(-10, -4), (0, -4), (20, -6), (20, 2), (0, 4), (-10, 4)])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            plain = root / 'plain.oas'
            comp = root / 'comp.oas'
            for path, enabled in ((plain, False), (comp, True)):
                store = Store(root, 0.001, create_cells=True, compress_output=enabled)
                try:
                    sources = {('2/0', 0): (5,)}
                    b_map = {('2/0', 0): b_region.wkb} if enabled else None
                    store.add('P0', {'2/0': [pkg0.wkb]}, (0, 0), (0, 0), fixed_sources=sources, fixed_b_regions=b_map)
                    store.add('P1', {'2/0': [pkg1.wkb]}, (100, 0), (0, 0), fixed_sources=sources, fixed_b_regions=b_map)
                    store.write(path)
                finally:
                    store.close()
                self.assertTrue(verify_crc(path))
            # Verify every polygon in G_COMMON and P0/P1 is simple (no self-intersections / repeated vertices)
            lib = gdstk.read_oas(comp)
            common = next(c for c in lib.cells if c.name == 'G_COMMON')
            self.assertEqual(len(common.polygons), 1)
            self.assertAlmostEqual(common.polygons[0].area(), b_region.area, places=5)
            for cell in lib.cells:
                for poly in cell.polygons:
                    p = Polygon(poly.points)
                    self.assertTrue(p.is_valid and p.exterior.is_simple, f'Invalid polygon in {cell.name}')
            # Exact geometric match with uncompressed output
            r_plain = _read_klayout_regions(plain)
            r_comp = _read_klayout_regions(comp)
            self.assertTrue((r_plain[2, 0] ^ r_comp[2, 0]).is_empty())

    def test_inscribed_rejects_fractional_slivers_instead_of_triangulating(self):
        # A slanted polygon with fractional coordinates should not be chopped into buffer(-1) or triangles.
        fractional = Polygon([(0.3, 0.2), (10.7, 0.4), (10.2, 5.8), (0.6, 5.3)])
        res = inscribed(fractional)
        if not res.is_empty:
            self.assertTrue(clean_simple(res))
            self.assertTrue(fractional.covers(res))

    def test_tight_auto_fallback_stays_partitionable_in_auto_mode(self):
        # Small-chip large-pad trace where land_end reaches route length:
        # choose() uses tight=True fallback and sets tight_auto=True so partition(a, b) never returns None.
        source = box(0, -10, 20, 10)
        land = box(0, -9, 18, 9)
        fixed = box(18, -9, 20, 9)
        route = LineString([(2, 0), (19, 0)])
        plan = RoutePlan('40/0', 0, 0, (('10/0', 0),), source, route, land, (fixed,), 0.001, 0.0)
        chosen = plan.choose(5.0, cross_corner=False)
        self.assertIsNotNone(chosen)
        self.assertTrue(plan.tight_auto)
        for a, b in plan.candidate_intervals:
            self.assertIsNotNone(plan.partition(a, b))


if __name__ == '__main__':
    unittest.main()
