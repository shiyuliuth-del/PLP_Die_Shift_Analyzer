"""V178 tests: Mark shape dropdown (圆形/矩形/多边形 + bbox DX/DY), Mark arc precision UI (default 128, no status label),
hierarchical G_MARK Cell + shared child Mark Cells on a separate new OAS layer, and Workbench G_MARK layer_definition name."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import gdstk

from die_shift_studio.jobs import REALDATA_DIRECTORY, provision_project
from RealDataAnalyse.backend_template import merge_templates_into_oas
from RealDataAnalyse.excel import generate_example, import_files
from RealDataAnalyse.layer_def_common import extract_mark_layer_from_layer_def, summarize_layer_definition
from RealDataAnalyse.mark_info import (
    DEFAULT_MARK_ARC_POINTS,
    MARK_SHAPES,
    analyze_panel_marks,
    inject_g_mark_into_oas,
    normalize_mark_arc_points,
    normalize_mark_record,
    normalize_mark_shape,
)
from RealDataAnalyse.runner import Runner

ROOT = Path(__file__).resolve().parents[1]


def _make_minimal_project(folder: Path, *, with_excel: bool = False) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    ws = provision_project(folder)
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    top.add(gdstk.rectangle((0, 0), (1000, 1000), layer=127, datatype=0))
    top.add(gdstk.rectangle((200, 200), (400, 400), layer=128, datatype=0))
    gds_path = folder / 'sample.gds'
    lib.write_gds(str(gds_path))
    proj = folder / 'sample.dshift.json'
    proj.write_text(json.dumps({
        'gds_path': 'sample.gds',
        'parameters': {'single_bound_x_um': 15.0, 'single_bound_y_um': 15.0},
    }, ensure_ascii=False), encoding='utf-8')
    if with_excel:
        generate_example(ws / 'Excel', count=3, die_count=2)
    return proj


class TestV178MarkShapesPolygonAndLayerDef(unittest.TestCase):
    def test_shape_normalization_and_polygon_bbox_dx_dy_parsing(self):
        self.assertEqual(MARK_SHAPES, ('圆形', '矩形', '多边形'))
        self.assertEqual(normalize_mark_shape('圆形'), '圆形')
        self.assertEqual(normalize_mark_shape('circle'), '圆形')
        self.assertEqual(normalize_mark_shape('矩形'), '矩形')
        self.assertEqual(normalize_mark_shape('rect'), '矩形')
        self.assertEqual(normalize_mark_shape('多边形'), '多边形')
        self.assertEqual(normalize_mark_shape('十字'), '多边形')
        self.assertEqual(normalize_mark_shape('unknown_xyz'), '')

        # Cross-shaped 12-vertex MoveMark in TransInfo.txt -> shape='多边形', DX/DY = exact bbox, vertices preserved!
        with tempfile.TemporaryDirectory(prefix='v178-poly-parse-') as tmp:
            d = Path(tmp)
            # Cross centered at (10000, 5000) um in board coords -> raw (2100000, 2950000) in 0.1 um
            # Horizontal arm width 800 um ([-400, +400]), arm thickness 200 um ([-100, +100])
            # Vertical arm height 600 um ([-300, +300]), arm thickness 200 um ([-100, +100])
            cx0, cy0 = 2100000, 2950000
            rel_pts = [
                (-4000, -1000), (-1000, -1000), (-1000, -3000), (1000, -3000),
                (1000, -1000), (4000, -1000), (4000, 1000), (1000, 1000),
                (1000, 3000), (-1000, 3000), (-1000, 1000), (-4000, 1000),
                (-4000, -1000),
            ]
            coords = ','.join(f'{cx0 + dx},{cy0 + dy}' for dx, dy in rel_pts)
            (d / 'TransInfo.txt').write_text(
                'TransInfoType\n1\nRefZeroActualPosFlag\n2000000,3000000\nRefAngle\n0\n'
                'PartitionType\n0\nRotate\n0\n'
                f'MoveMark\n{coords};-10000,-10000;十字对位\n',
                encoding='utf-8',
            )
            res = analyze_panel_marks([d], project_root=d)
            self.assertEqual(len(res['marks']), 1)
            m = res['marks'][0]
            self.assertEqual(m['shape'], '多边形')
            self.assertAlmostEqual(m['x_um'], 10000.0, places=3)
            self.assertAlmostEqual(m['y_um'], 5000.0, places=3)
            self.assertAlmostEqual(m['dx_um'], 800.0, places=3)
            self.assertAlmostEqual(m['dy_um'], 600.0, places=3)
            self.assertEqual(len(m['vertices_um']), 12)

            # Verify bbox derivation when vertices_um is provided without dx_um/dy_um.
            rec = normalize_mark_record(dict(
                name='PolyAuto', shape='多边形', x_um=0, y_um=0,
                vertices_um=[[-50, -30], [50, -30], [0, 70]],
            ))
            self.assertAlmostEqual(rec['dx_um'], 100.0, places=3)
            self.assertAlmostEqual(rec['dy_um'], 100.0, places=3)

    def test_extract_g_mark_layer_from_workbench_layer_definition(self):
        ld_explicit = dict(
            schema='plp_layer_definition.v1',
            layers=[
                dict(layer_key='1/0', layer=1, datatype=0, name='RDL1', function='线路', reconstruct='固定RDL'),
                dict(layer_key='205/0', layer=205, datatype=0, name='玻璃MARK', function='G_MARK', reconstruct='不参与'),
            ],
        )
        m_row = extract_mark_layer_from_layer_def(ld_explicit)
        self.assertIsNotNone(m_row)
        self.assertEqual(m_row['layer'], 205)
        self.assertEqual(m_row['datatype'], 0)
        self.assertEqual(m_row['layer_key'], '205/0')
        self.assertEqual(m_row['name'], '玻璃MARK')
        s = summarize_layer_definition(ld_explicit)
        self.assertEqual(s['total_via_route'], 1)
        self.assertEqual(s['mark_layer']['name'], '玻璃MARK')

        # Virtual new Workbench G_MARK row without numeric layer/layer_key still supplies layer name!
        ld_virtual = dict(
            schema='plp_layer_definition.v1',
            layers=[
                dict(name='PANEL_GLASS_MARK', function='G_MARK'),
            ],
        )
        m_v = extract_mark_layer_from_layer_def(ld_virtual)
        self.assertIsNotNone(m_v)
        self.assertIsNone(m_v['layer'])
        self.assertEqual(m_v['name'], 'PANEL_GLASS_MARK')


class TestV178OasGMarkHierarchyAndLayerName(unittest.TestCase):
    def test_g_mark_hierarchy_dedup_arc_precision_separate_layer_and_klayout_readback(self):
        """G_MARK top cell -> deduplicated child cells, exact arc precision, Workbench G_MARK layer name, preserved after flatten."""
        with tempfile.TemporaryDirectory(prefix='v178-oas-mark-') as tmp:
            root = Path(tmp)
            base_oas = root / 'base.oas'
            out_oas = root / 'final.oas'
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            pkg = lib.new_cell('Package_000000001')
            pkg.add(gdstk.rectangle((0, 0), (1000, 1000), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((100, 100), (200, 200), layer=128, datatype=0))
            top.add(gdstk.Reference(pkg, origin=(5000.0, 5000.0)))
            lib.layer_names = {(1, 0): ('RDL1', ''), (128, 0): ('DIE', '')}
            lib.write_oas(str(base_oas))

            # 3 circles of same size (600x600) -> 1 shared child Cell
            # 1 circle of different size (800x800) -> 1 distinct child Cell
            # 2 rectangles of same size (400x200) -> 1 shared child Cell
            # 2 manual polygons of same size (500x300) -> 1 shared child Cell
            # 1 cross polygon with real vertices scaled to bbox (900x700) -> 1 distinct child Cell
            # 1 incomplete row (missing shape) -> skipped cleanly!
            cross_verts = [
                [-400, -100], [-100, -100], [-100, -300], [100, -300],
                [100, -100], [400, -100], [400, 100], [100, 100],
                [100, 300], [-100, 300], [-100, 100], [-400, 100],
            ]
            marks = [
                dict(name='M1', shape='圆形', x_um=-247000.0, y_um=240000.0, dx_um=600.0, dy_um=600.0),
                dict(name='M2', shape='圆形', x_um=247000.0, y_um=240000.0, dx_um=600.0, dy_um=600.0),
                dict(name='M3', shape='圆形', x_um=247000.0, y_um=-240000.0, dx_um=600.0, dy_um=600.0),
                dict(name='M4', shape='圆形', x_um=-247000.0, y_um=-240000.0, dx_um=800.0, dy_um=800.0),
                dict(name='R1', shape='矩形', x_um=0.0, y_um=250000.0, dx_um=400.0, dy_um=200.0),
                dict(name='R2', shape='矩形', x_um=0.0, y_um=-250000.0, dx_um=400.0, dy_um=200.0),
                dict(name='P1', shape='多边形', x_um=-100000.0, y_um=0.0, dx_um=500.0, dy_um=300.0),
                dict(name='P2', shape='多边形', x_um=100000.0, y_um=0.0, dx_um=500.0, dy_um=300.0),
                dict(name='P3', shape='多边形', x_um=0.0, y_um=0.0, dx_um=900.0, dy_um=700.0, vertices_um=cross_verts),
                dict(name='INCOMPLETE', shape='', x_um=100.0, y_um=100.0, dx_um=None, dy_um=None),
            ]
            layer_def = dict(
                schema='plp_layer_definition.v1',
                layers=[
                    dict(layer_key='1/0', layer=1, datatype=0, name='RDL1', function='线路', reconstruct='固定RDL'),
                    dict(layer_key='210/0', layer=210, datatype=0, name='玻璃MARK层', function='G_MARK', reconstruct='不参与'),
                ],
            )

            stats = merge_templates_into_oas(
                base_oas,
                (),
                out_oas,
                mark_injector=lambda olib, otop: inject_g_mark_into_oas(
                    olib, otop, marks, arc_points=192, layer_definition=layer_def,
                ),
                flatten_packages=True,  # Even when packages are flattened, G_MARK MUST stay an independent Cell!
                level=6,
                compact=True,
            )
            self.assertTrue(stats['rewrote_oas'])
            m_info = stats['mark_info']
            self.assertTrue(m_info['modified'])
            self.assertEqual(m_info['cell_name'], 'G_MARK')
            self.assertEqual(m_info['mark_count'], 9)
            self.assertEqual(m_info['sub_cell_count'], 5)  # 600 circle, 800 circle, 400x200 rect, 500x300 poly, 900x700 cross
            self.assertEqual(m_info['skipped_count'], 1)
            self.assertEqual(m_info['layer_key'], '210/0')
            self.assertEqual(m_info['layer_name'], '玻璃MARK层')
            self.assertEqual(m_info['arc_points'], 192)
            self.assertFalse(m_info['collision_reallocated'])

            # Read back via gdstk
            rlib = gdstk.read_oas(str(out_oas))
            rtop, = rlib.top_level()
            top_ref_names = [r.cell_name for r in rtop.references]
            self.assertEqual(top_ref_names, ['G_MARK'])  # Package_000000001 flattened, G_MARK stayed hierarchical!
            g_mark = next(c for c in rlib.cells if c.name == 'G_MARK')
            self.assertEqual(len(g_mark.references), 9)
            child_names = {r.cell_name for r in g_mark.references}
            self.assertEqual(len(child_names), 5)

            # Verify circle arc vertex count == 192 and exact diameter 600 um!
            c600_refs = [r for r in g_mark.references if 'CIRCLE_600x600' in r.cell_name]
            self.assertEqual(len(c600_refs), 3)
            c600_cell = c600_refs[0].cell
            self.assertEqual(len(c600_cell.polygons), 1)
            poly600 = c600_cell.polygons[0]
            self.assertEqual((poly600.layer, poly600.datatype), (210, 0))
            self.assertEqual(len(poly600.points), 192)
            bb600 = poly600.bounding_box()
            self.assertAlmostEqual(bb600[1][0] - bb600[0][0], 600.0, places=3)
            self.assertAlmostEqual(bb600[1][1] - bb600[0][1], 600.0, places=3)

            # Verify cross polygon scaled to exact bbox 900x700 with all 12 vertices preserved!
            p900_cell = next(r.cell for r in g_mark.references if 'POLY_900x700' in r.cell_name)
            p900 = p900_cell.polygons[0]
            self.assertEqual(len(p900.points), 12)
            bb900 = p900.bounding_box()
            self.assertAlmostEqual(bb900[1][0] - bb900[0][0], 900.0, places=3)
            self.assertAlmostEqual(bb900[1][1] - bb900[0][1], 700.0, places=3)

            # Verify manual polygon bbox is exact 500x300!
            p500_refs = [r for r in g_mark.references if 'POLY_500x300' in r.cell_name]
            self.assertEqual(len(p500_refs), 2)
            bb500 = p500_refs[0].cell.polygons[0].bounding_box()
            self.assertAlmostEqual(bb500[1][0] - bb500[0][0], 500.0, places=3)
            self.assertAlmostEqual(bb500[1][1] - bb500[0][1], 300.0, places=3)

            # Verify OASIS layer name preserved in BOTH gdstk and KLayout!
            self.assertEqual(rlib.layer_names[(210, 0)][0], '玻璃MARK层')
            try:
                import klayout.db as kdb
                kl = kdb.Layout()
                kl.read(str(out_oas))
                layer_map = {(kl.get_info(i).layer, kl.get_info(i).datatype): kl.get_info(i).name for i in kl.layer_indexes()}
                self.assertEqual(layer_map[(210, 0)], '玻璃MARK层')
                self.assertIsNotNone(kl.cell('G_MARK'))
            except ImportError:
                pass

    def test_g_mark_collision_reallocates_to_separate_new_layer_and_keeps_workbench_name(self):
        """If G_MARK layer_definition collides with an occupied copper layer (1/0), allocate a brand-new layer with that name."""
        lib = gdstk.Library(unit=1e-6, precision=1e-9)
        top = lib.new_cell('TopCell')
        top.add(gdstk.rectangle((0, 0), (1000, 1000), layer=1, datatype=0))
        top.add(gdstk.rectangle((0, 0), (500, 500), layer=128, datatype=0))
        lib.layer_names = {(1, 0): ('RDL1', ''), (128, 0): ('DIE', '')}

        ld_collide = dict(
            schema='plp_layer_definition.v1',
            layers=[dict(layer_key='1/0', layer=1, datatype=0, name='CUSTOM_MARK', function='G_MARK')],
        )
        marks = [dict(name='M1', shape='圆形', x_um=0.0, y_um=0.0, dx_um=300.0, dy_um=300.0)]
        res = inject_g_mark_into_oas(lib, top, marks, arc_points=64, layer_definition=ld_collide)
        self.assertTrue(res['modified'])
        self.assertTrue(res['collision_reallocated'])
        self.assertEqual(res['requested_key'], '1/0')
        self.assertNotEqual((res['layer'], res['datatype']), (1, 0))
        self.assertNotEqual((res['layer'], res['datatype']), (128, 0))
        self.assertEqual(res['layer_name'], 'CUSTOM_MARK')
        self.assertEqual(lib.layer_names[(res['layer'], res['datatype'])][0], 'CUSTOM_MARK')
        # Original layer 1/0 name untouched!
        self.assertEqual(lib.layer_names[(1, 0)][0], 'RDL1')

    def test_runner_and_layer_runner_end_to_end_export_g_mark_with_workbench_layer_name(self):
        from test_realdata_errors import FakeService
        with tempfile.TemporaryDirectory(prefix='v178-runner-gmark-') as tmp:
            root = Path(tmp).resolve()
            paths = generate_example(root, count=2, die_count=2)
            db = root / 'run.sqlite'
            import_files(paths, db, 2, 1, threading.Event())
            service = FakeService(root)
            out_oas = root / 'Output' / 'panel.oas'
            ld = dict(
                schema='plp_layer_definition.v1',
                layers=[
                    dict(layer_key='333/0', layer=333, datatype=0, name='WB_MARK_LAYER', function='G_MARK'),
                ],
            )
            marks = [
                dict(name='C1', shape='圆形', x_um=-10000.0, y_um=10000.0, dx_um=600.0, dy_um=600.0),
                dict(name='C2', shape='圆形', x_um=10000.0, y_um=-10000.0, dx_um=600.0, dy_um=600.0),
                dict(name='R1', shape='矩形', x_um=0.0, y_um=0.0, dx_um=400.0, dy_um=200.0),
            ]
            res = Runner(
                db, root / 'ipc.json', root / 'case.json', out_oas,
                transport=service, layer_definition=ld,
                marks=marks, mark_arc_points=96, save_final_map=False,
            ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(res['mark_cell'], 'G_MARK')
            self.assertEqual(res['mark_count'], 3)
            self.assertEqual(res['mark_sub_cells'], 2)
            self.assertEqual(res['mark_layer_key'], '333/0')
            self.assertEqual(res['mark_layer_name'], 'WB_MARK_LAYER')

            lib = gdstk.read_oas(str(out_oas))
            top, = lib.top_level()
            self.assertIn('G_MARK', [r.cell_name for r in top.references])
            g_mark = next(c for c in lib.cells if c.name == 'G_MARK')
            self.assertEqual(len(g_mark.references), 3)
            self.assertEqual(len({r.cell_name for r in g_mark.references}), 2)
            c_sub = next(r.cell for r in g_mark.references if 'CIRCLE_600x600' in r.cell_name)
            self.assertEqual(len(c_sub.polygons[0].points), 96)
            self.assertEqual((c_sub.polygons[0].layer, c_sub.polygons[0].datatype), (333, 0))
            self.assertEqual(lib.layer_names[(333, 0)][0], 'WB_MARK_LAYER')


class TestV178GuiMarkDropdownArcPointsAndNoStatusLabel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        cls.app = W.QApplication.instance() or W.QApplication([])

    def _wait_worker(self, win, timeout=10.0):
        deadline = time.monotonic() + timeout
        while win.worker is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.015)
        self.app.processEvents()
        self.assertIsNone(win.worker)

    def test_gui_mark_shape_dropdown_arc_spinbox_removed_status_label_and_do_run_wiring(self):
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window
        with tempfile.TemporaryDirectory(prefix='v178-gui-mark-') as tmp:
            folder = Path(tmp) / 'ProjV178'
            _make_minimal_project(folder, with_excel=True)
            excel_dir = folder / REALDATA_DIRECTORY / 'Excel'
            (excel_dir / 'Partition0_MoveMarkPos.csv').write_text(
                '层名,位置X,位置Y\n玻璃MARK,-247.1000,240.5000\n玻璃MARK,247.0000,-240.5000\n',
                encoding='utf-8-sig',
            )
            (excel_dir / 'OrigTransInfo.txt').write_text(
                'TransInfoType\n0\nRefZeroTheoryPosFlag\n2900000,6300000\nPartitionType\n0\n'
                'RefZeroMarkActualPosFlag\n2900000,6300000\nRotate\n0\n'
                'MoveMark\n'
                '426000,3895000,432000,3895000,426000,3895000;-10000,-10000;玻璃MARK\n'
                '5367000,8705000,5373000,8705000,5367000,8705000;-10000,-10000;玻璃MARK\n',
                encoding='utf-8',
            )
            ld_dir = folder / REALDATA_DIRECTORY / 'LayerDef'
            ld_dir.mkdir(parents=True, exist_ok=True)
            (ld_dir / 'panel.layerdef.json').write_text(json.dumps({
                'schema': 'plp_layer_definition.v1',
                'layers': [
                    {'layer_key': '205/0', 'layer': 205, 'datatype': 0, 'name': '玻璃MARK', 'function': 'G_MARK'},
                ],
            }, ensure_ascii=False), encoding='utf-8')

            win = Window()
            try:
                # 1. Right of reload_marks_button: NO mark_status_label; HAS Mark圆弧精度 spinbox defaulting to 128!
                self.assertFalse(hasattr(win, 'mark_status_label'))
                self.assertEqual(win.mark_arc_label.text(), 'Mark圆弧精度')
                self.assertEqual(win.mark_arc_points.value(), 128)
                win.show()
                self.app.processEvents()
                self.assertGreater(win.mark_arc_label.geometry().left(), win.reload_marks_button.geometry().right())
                self.assertGreater(win.mark_arc_points.geometry().left(), win.mark_arc_label.geometry().right())

                win.open_folder(str(folder), link=False)
                self._wait_worker(win)

                # Layer definition badge shows G_MARK layer!
                self.assertIn('玻璃MARK', win.layer_def_status.text())

                # 2. Mark table shape column is a QComboBox with STRICTLY 3 choices: 圆形, 矩形, 多边形!
                self.assertEqual(win.mark_table.rowCount(), 2)
                cb0 = win.mark_table.cellWidget(0, 1)
                self.assertIsInstance(cb0, W.QComboBox)
                self.assertEqual([cb0.itemText(i) for i in range(cb0.count())], ['圆形', '矩形', '多边形'])
                self.assertEqual(cb0.currentText(), '圆形')

                # 3. Add a blank row -> combo starts unset (-1), blank row does NOT flip _marks_customized!
                win.add_mark_row()
                self.assertEqual(win.mark_table.rowCount(), 3)
                cb2 = win.mark_table.cellWidget(2, 1)
                self.assertIsInstance(cb2, W.QComboBox)
                self.assertEqual(cb2.currentIndex(), -1)
                self.assertFalse(win._marks_customized)

                # Delete row 0 -> remaining rows shift cleanly; changing old row 2 (now row 1) combo works without stale index bug!
                win.mark_table.selectRow(0)
                win.delete_mark_rows()
                self.assertEqual(win.mark_table.rowCount(), 2)
                win.mark_table.item(1, 0).setText('手动多边形')
                cb_moved = win.mark_table.cellWidget(1, 1)
                cb_moved.setCurrentText('多边形')
                win.mark_table.item(1, 2).setText('1234.5')
                win.mark_table.item(1, 3).setText('-5678.5')
                win.mark_table.item(1, 4).setText('500')
                win.mark_table.item(1, 5).setText('300')
                win.mark_arc_points.setValue(256)
                win.persist()

                # Re-open in fresh window: dropdown shape & mark_arc_points=256 both persist!
                win2 = Window()
                try:
                    win2.open_folder(str(folder), link=False)
                    self._wait_worker(win2)
                    self.assertEqual(win2.mark_arc_points.value(), 256)
                    self.assertEqual(win2.mark_table.rowCount(), 2)
                    self.assertEqual(win2.mark_table.cellWidget(1, 1).currentText(), '多边形')
                    self.assertEqual(win2.mark_table.item(1, 4).text(), '500.000')
                    self.assertEqual(win2.mark_table.item(1, 5).text(), '300.000')

                    # Verify do_run passes marks & mark_arc_points=256 to Runner!
                    win2.dies.setValue(2)
                    win2.do_import()
                    self._wait_worker(win2)
                    with patch('RealDataAnalyse.gui.Runner') as mock_runner:
                        mock_runner.return_value.run.return_value = dict(state='completed', output=win2.output.text())
                        win2.do_run(suppress_completion_dialog=True)
                        self._wait_worker(win2)
                        mock_runner.assert_called_once()
                        kw = mock_runner.call_args.kwargs
                        self.assertEqual(kw['mark_arc_points'], 256)
                        self.assertEqual(len(kw['marks']), 2)
                        self.assertEqual(kw['marks'][1]['shape'], '多边形')
                finally:
                    win2.close()
            finally:
                win.close()

    def test_headless_cli_mark_arc_points_and_zero_qt_purity(self):
        from RealDataAnalyse.headless import build_parser, example_headless_config
        cfg = example_headless_config()
        self.assertEqual(cfg['mark_arc_points'], 128)
        self.assertIsNone(cfg['marks'])
        parser = build_parser()
        a = parser.parse_args(['--headless', '--project', 'Jobs/SH22', '--mark-arc-points', '64'])
        self.assertEqual(a.mark_arc_points, 64)
        self.assertEqual(normalize_mark_arc_points(DEFAULT_MARK_ARC_POINTS), 128)
        self.assertEqual(normalize_mark_arc_points(2), 8)
        self.assertEqual(normalize_mark_arc_points(99999), 4096)

        # Verify zero-Qt purity in subprocess
        code = (
            "import sys; "
            "from RealDataAnalyse import mark_info, layer_def_common; "
            "bad = [m for m in sys.modules if m.startswith(('PyQt5','PyQt6','PySide'))]; "
            "assert not bad, bad; "
            "print('ZERO_QT_V178_OK')"
        )
        proc = subprocess.run(
            [sys.executable, '-c', code],
            cwd=str(ROOT),
            env={**os.environ, 'PYTHONPATH': str(ROOT)},
            capture_output=True, text=True, timeout=30, check=True,
        )
        self.assertIn('ZERO_QT_V178_OK', proc.stdout)

    def test_v178_audit_regressions(self):
        """Regression tests covering all 6 independent code-audit findings (1 P0, 2 P1, 3 P2)."""
        import math
        from RealDataAnalyse.gui import Window, _NoWheelComboBox
        from RealDataAnalyse.headless import HeadlessConfigError, build_parser, _resolve_plan
        from RealDataAnalyse.mark_info import _build_mark_polygon_points, _normalize_vertices_um
        from RealDataAnalyse.storage import Ledger
        from test_realdata_errors import FakeService

        # 1. P0: _BackendComboBox retains findText() for canonical backend IDs; _NoWheelComboBox does NOT inherit it.
        win = Window()
        try:
            self.assertGreaterEqual(win.backend_combo.findText('DieShiftAnalyze'), 0)
            self.assertGreaterEqual(win.backend_combo.findText('LayerCompensation'), 0)
            self.assertGreaterEqual(win.backend_combo.findText('DieWarpStudio'), 0)
            cb = _NoWheelComboBox()
            cb.addItems(['圆形', '矩形', '多边形'])
            self.assertEqual(cb.findText('DieShiftAnalyze'), -1)
            self.assertGreaterEqual(cb.findText('圆形'), 0)
        finally:
            win.close()

        # 2. P1: Explicit G_MARK layer colliding with reserved diag layer 900/0 OR empty named via layer 50/0 reallocates cleanly.
        lib = gdstk.Library(unit=1e-6, precision=1e-9)
        top = lib.new_cell('TopCell')
        top.add(gdstk.rectangle((0, 0), (1000, 1000), layer=1, datatype=0))
        lib.layer_names = {(1, 0): ('RDL1', ''), (50, 0): ('EMPTY_VIA', '')}
        m_one = [dict(name='M1', shape='圆形', x_um=0.0, y_um=0.0, dx_um=200.0, dy_um=200.0)]
        r_diag = inject_g_mark_into_oas(
            lib, top, m_one, arc_points=32,
            layer_definition=dict(layers=[dict(layer_key='900/0', layer=900, datatype=0, name='M_DIAG', function='G_MARK')]),
        )
        self.assertTrue(r_diag['collision_reallocated'])
        self.assertNotEqual(r_diag['layer'], 900)
        self.assertEqual(r_diag['layer_name'], 'M_DIAG')

        r_empty = inject_g_mark_into_oas(
            lib, top, m_one, arc_points=32,
            layer_definition=dict(layers=[dict(layer_key='50/0', layer=50, datatype=0, name='M_NEW', function='G_MARK')]),
        )
        self.assertTrue(r_empty['collision_reallocated'])
        self.assertNotEqual((r_empty['layer'], r_empty['datatype']), (50, 0))
        self.assertEqual(lib.layer_names[(50, 0)][0], 'EMPTY_VIA')
        self.assertEqual(lib.layer_names[(r_empty['layer'], r_empty['datatype'])][0], 'M_NEW')

        # 3. P1: Supplement Mode strips both G_MARK & G_TPL2_G_MARK via BFS and reuses same layer without creep!
        lib_sup = gdstk.Library(unit=1e-6, precision=1e-9)
        top_sup = lib_sup.new_cell('TopCell')
        top_sup.add(gdstk.rectangle((0, 0), (100, 100), layer=1, datatype=0))
        lib_sup.layer_names = {(1, 0): ('RDL1', '')}
        ld_virt = dict(layers=[dict(name='玻璃MARK', function='G_MARK')])
        first = inject_g_mark_into_oas(lib_sup, top_sup, m_one, arc_points=32, layer_definition=ld_virt)
        first_layer = (first['layer'], first['datatype'])
        # Simulate second stale template G_TPL2_G_MARK merged on TopCell
        dup_gm = lib_sup.new_cell('G_TPL2_G_MARK')
        dup_sub = lib_sup.new_cell('G_TPL2_SUB')
        dup_sub.add(gdstk.rectangle((-10, -10), (10, 10), layer=first_layer[0], datatype=0))
        dup_gm.add(gdstk.Reference(dup_sub))
        top_sup.add(gdstk.Reference(dup_gm))
        second = inject_g_mark_into_oas(lib_sup, top_sup, m_one, arc_points=64, layer_definition=ld_virt)
        self.assertEqual((second['layer'], second['datatype']), first_layer)  # ZERO layer-number creep!
        self.assertEqual([r.cell_name for r in top_sup.references], ['G_MARK'])
        self.assertNotIn('G_TPL2_G_MARK', [c.name for c in lib_sup.cells])
        self.assertNotIn('G_TPL2_SUB', [c.name for c in lib_sup.cells])

        # 4. P1 + P2: Headless rejects non-integer float mark_arc_points and preserves ledger marks/arc on standalone --action run!
        with tempfile.TemporaryDirectory(prefix='v178-audit-headless-') as tmp:
            folder = Path(tmp) / 'ProjH'
            _make_minimal_project(folder, with_excel=True)
            bad_cfg = Path(tmp) / 'bad.json'
            bad_cfg.write_text(json.dumps(dict(project=str(folder), mark_arc_points=128.9)), encoding='utf-8')
            args_bad = build_parser().parse_args(['--headless', '--config', str(bad_cfg)])
            with self.assertRaises(HeadlessConfigError):
                _resolve_plan(args_bad)

            # Standalone --action run with empty project marks restores ledger-saved marks & mark_arc_points=256!
            from RealDataAnalyse.headless import HeadlessRunLog, HeadlessStatusReporter, _run_plan
            db_p = folder / REALDATA_DIRECTORY / 'Tasks' / 'saved.sqlite'
            db_p.parent.mkdir(parents=True, exist_ok=True)
            excel_paths = sorted((folder / REALDATA_DIRECTORY / 'Excel').glob('*.xlsx'))
            import_files(excel_paths, db_p, 2, 1, threading.Event())
            led = Ledger(db_p)
            try:
                led.set('marks', [dict(name='LEDGER_M', shape='圆形', x_um=500.0, y_um=-500.0, dx_um=400.0, dy_um=400.0)])
                led.set('mark_arc_points', 256)
            finally:
                led.close()
            out_oas = folder / REALDATA_DIRECTORY / 'Output' / 'resumed.oas'
            args_run = build_parser().parse_args([
                '--headless', '--project', str(folder), '--action', 'run',
                '--database', str(db_p), '--output', str(out_oas),
                '--create-cells', '--no-compress-output', '--no-save-final-map',
            ])
            plan = _resolve_plan(args_run)
            self.assertFalse(plan['marks_explicit'])
            self.assertFalse(plan['mark_arc_points_explicit'])
            runlog = HeadlessRunLog(Path(tmp) / 'h.log', quiet=True)
            rep = HeadlessStatusReporter(Path(tmp) / 's.json')
            class _ProjFakeService(FakeService):
                def request(self, command, args=None, **kw):
                    resp = super().request(command, args, **kw)
                    if command == 'info' and isinstance(resp, dict) and isinstance(resp.get('result'), dict):
                        resp['result']['project'] = str((folder / 'sample.dshift.json').resolve())
                    elif command == 'batch.begin' and isinstance(resp, dict) and isinstance(resp.get('result'), dict):
                        resp['result']['create_cells'] = bool((args or {}).get('create_cells', True))
                        resp['result']['compress_output'] = bool((args or {}).get('compress_output', False))
                    return resp

                def wait_task(self, tid, stop, timeout=0):
                    res = super().wait_task(tid, stop, timeout)
                    if isinstance(res, dict) and 'path' in res:
                        res['create_cells'] = True
                        res['compress_output'] = False
                    return res

            svc = _ProjFakeService(folder)
            try:
                res, code = _run_plan(plan, runlog, rep, threading.Event(), transport_override=svc)
            finally:
                runlog.close()
            self.assertEqual(code, 0)
            self.assertEqual(res['mark_count'], 1)
            rlib = gdstk.read_oas(str(out_oas))
            gm = next(c for c in rlib.cells if c.name == 'G_MARK')
            self.assertEqual(len(gm.references[0].cell.polygons[0].points), 256)

        # 5. P2: Collinear degenerate vertices rejected; regular octagon uses tan(pi/8) = sqrt(2) - 1.
        self.assertIsNone(_normalize_vertices_um([[0, 0], [50, 50], [100, 100]]))
        pts, tag, _ = _build_mark_polygon_points(dict(shape='多边形', dx_um=200.0, dy_um=200.0), 128)
        self.assertEqual(tag, 'POLY')
        self.assertEqual(len(pts), 8)
        # All 8 edges of a regular octagon of width 200 have equal length 200 * (sqrt(2) - 1)!
        expected_edge = 200.0 * (math.sqrt(2.0) - 1.0)
        for i in range(8):
            p0, p1 = pts[i], pts[(i + 1) % 8]
            self.assertAlmostEqual(math.hypot(p1[0] - p0[0], p1[1] - p0[1]), expected_edge, places=4)


if __name__ == '__main__':
    unittest.main()
