"""V90: reconstruction DRC trim, DXF straightening and cut DRC, without per-shape overrides."""
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

import shapely

from die_shift_studio import __version__
from die_shift_studio.drc_cuts import BRIDGE_KIND, EDGE_KIND, items as cut_items
from die_shift_studio.drc_policy import ALL, CATEGORIES, category
from die_shift_studio.dxf_prepare import prepare
from die_shift_studio.dxf_settings import DxfSettings
from die_shift_studio.dxf_straighten import node_count, straighten_polygon
from die_shift_studio.settings import ViewSettings


ROOT = Path(__file__).resolve().parents[1]
POLYGON = shapely.Polygon([(0, 0), (5, 0), (10, 0), (10, 10), (0, 10)])


class V90Tests(unittest.TestCase):
    def test_version_is_v91_or_newer(self):
        self.assertGreaterEqual(int(__version__[1:]),91)

    def test_drc_cut_category_and_round_trip(self):
        self.assertIn('cut', ALL)
        self.assertIn(('cut', '切口位置 / 切口间距'), CATEGORIES)
        self.assertEqual(category('切口位于圆弧或多段线'), 'cut')
        self.assertEqual(category('切口间补线区过短'), 'cut')
        settings = ViewSettings.from_dict({
            'drc_checks': ['width', 'cut'],
            'drc_cut_edge_um': 12.5,
            'drc_cut_bridge_um': 0.,
        })
        self.assertEqual(settings.drc_checks, ('width', 'cut'))
        self.assertEqual(settings.drc_cut_edge_um, 12.5)
        self.assertEqual(settings.drc_cut_bridge_um, 0.)
        with self.assertRaises(ValueError):
            ViewSettings.from_dict({'drc_cut_edge_um': -1})
        with self.assertRaises(ValueError):
            ViewSettings.from_dict({'drc_cut_bridge_um': 10001})

    def test_reconstruction_drc_trim_is_saved_and_hashed(self):
        default = ViewSettings.from_dict({})
        self.assertFalse(default.reconstruction_drc_trim)
        enabled = ViewSettings.from_dict({'reconstruction_drc_trim': True})
        self.assertTrue(enabled.reconstruction_drc_trim)
        self.assertNotEqual(default.reconstruction_key(), enabled.reconstruction_key())
        with self.assertRaises(ValueError):
            ViewSettings.from_dict({'reconstruction_drc_trim': 'no'})

    def test_dxf_straighten_settings_and_prepare(self):
        values = DxfSettings.from_dict({'straighten_vertices': False, 'straighten_tolerance_deg': 2.5})
        self.assertFalse(values.straighten_vertices)
        self.assertEqual(values.straighten_tolerance_deg, 2.5)
        with self.assertRaises(ValueError):
            DxfSettings.from_dict({'straighten_tolerance_deg': 46})

        snapshot = SimpleNamespace(layers={'1/0': (shapely.to_wkb(POLYGON),)})
        stats = {}
        rows, source_count, merged_count = prepare(snapshot, DxfSettings(), None, stats)
        self.assertEqual((source_count, merged_count), (1, 1))
        self.assertEqual(stats['straightened'], 1)
        self.assertEqual(node_count(rows[0][1]), 5)

        stats = {}
        rows, _, _ = prepare(snapshot, DxfSettings(straighten_vertices=False), None, stats)
        self.assertEqual(stats['straightened'], 0)
        self.assertEqual(node_count(rows[0][1]), 6)

    def test_straighten_polygon_removes_only_near_collinear_vertices(self):
        simplified = straighten_polygon(POLYGON, 1.)
        self.assertEqual(node_count(simplified), 5)
        self.assertAlmostEqual(simplified.area, POLYGON.area, places=9)
        # A real 90-degree corner must survive.
        corner = shapely.Polygon([(0, 0), (10, 0), (10, 10), (0, 10)])
        self.assertEqual(node_count(straighten_polygon(corner, 1.)), 5)

    def test_cut_drc_reports_curved_seam_and_short_bridge(self):
        class Model:
            def moved(self, geometry, owner, states):
                return geometry

        model = Model()
        states = [(0., 0., 0.)]
        source = shapely.box(0, 0, 100, 10)
        long_seam = shapely.LineString([(50, 0), (50, 10)])
        rounded = shapely.Point(0,0).buffer(20.)
        corner_seam = rounded.intersection(shapely.LineString([(0.,-30.),(0.,30.)]))
        second = shapely.LineString([(30, 0), (30, 10)])
        base = dict(layer='1/0', index=0, die=0, net=1, source=source,
                    moved_cut=None, extra_cut=None, interval=(1., 10.), regions={})
        settings = ViewSettings(drc_cut_edge_um=20., drc_cut_bridge_um=40.)

        rows = cut_items(model, states, [dict(base, cut=long_seam)], settings, .001)
        self.assertFalse(any(row['kind'] == EDGE_KIND for row in rows))

        rows = cut_items(model, states, [dict(base, source=rounded, cut=corner_seam)], settings, .001)
        self.assertTrue(any(row['kind'] == EDGE_KIND for row in rows))

        region=dict(A=shapely.box(30,0,50,10))
        rows = cut_items(model, states, [dict(base, cut=long_seam, extra_cut=second,
                         nominal_regions=region,regions=region)], settings, .001)
        self.assertTrue(any(row['kind'] == BRIDGE_KIND for row in rows))

    def test_multipart_moved_cut_is_skipped_without_crashing(self):
        class Model:
            def moved(self, geometry, owner, states):
                return geometry

        source = shapely.box(0, 0, 100, 10)
        seam = shapely.LineString([(20, 0), (20, 10)])
        moved = shapely.MultiLineString([[(20, 0), (20, 5)], [(20, 5), (20, 10)]])
        piece = dict(layer='1/0', index=0, die=0, net=1, source=source,
                     cut=seam, moved_cut=moved, extra_cut=None, interval=(1., 10.), regions={})
        rows = cut_items(Model(), [(0., 0., 0.)], [piece], ViewSettings(), .001)
        self.assertEqual(rows, [])

    def test_gui_exposes_the_new_settings_without_per_shape_fields(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.gui import MainWindow, W
        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            window = MainWindow(jobs_dir=Path(tmp) / 'Jobs')
            try:
                self.assertIn('reconstruction_drc_trim', window.setting_fields)
                self.assertIn('drc_cut_edge_um', window.setting_fields)
                self.assertIn('drc_cut_bridge_um', window.setting_fields)
                self.assertNotIn('drc_specific_rules', window.setting_fields)
                self.assertFalse(window.setting_fields['reconstruction_drc_trim'].isChecked())
                self.assertEqual(window.setting_fields['drc_cut_edge_um'].value(), 20.)
                self.assertEqual(window.setting_fields['drc_cut_bridge_um'].value(), 40.)
            finally:
                window.close()
                app.processEvents()

    def test_old_per_shape_width_space_feature_is_absent(self):
        self.assertFalse((ROOT / 'die_shift_studio' / 'drc_specific_dialog.py').exists())
        shape_menu = (ROOT / 'die_shift_studio' / 'shape_menu.py').read_text(encoding='utf-8')
        network_ui = (ROOT / 'die_shift_studio' / 'network_ui.py').read_text(encoding='utf-8')
        for obsolete in ('特定线宽线距', '设置特定线宽', '设置特定线距'):
            self.assertNotIn(obsolete, shape_menu)
            self.assertNotIn(obsolete, network_ui)
        self.assertIn('修改设计规则', network_ui)
        for path in (ROOT / 'die_shift_studio').glob('*.py'):
            self.assertNotIn('drc_specific_rules', path.read_text(encoding='utf-8', errors='replace'))


if __name__ == '__main__':
    unittest.main()
