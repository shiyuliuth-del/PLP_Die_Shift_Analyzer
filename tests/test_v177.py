"""V177 tests: Mark info parsing/table editing + LiveMap F shortcut, μm hover, and high-res final Map PNG export."""
from contextlib import closing
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import numpy as np
from PIL import Image

from die_shift_studio.jobs import REALDATA_DIRECTORY, provision_project
from RealDataAnalyse.excel import generate_example, import_files
from RealDataAnalyse.map_snapshot import (
    STATUS_ERROR,
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_UNMEASURED,
    export_final_map_image,
    final_map_image_path,
    render_final_map_image,
)
from RealDataAnalyse.mark_info import (
    MARK_TABLE_HEADERS,
    analyze_panel_marks,
    format_mark_number,
    normalize_mark_list,
)
from RealDataAnalyse.projects import load_folder, reload_folder_files, save_folder
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger

ROOT = Path(__file__).resolve().parents[1]


def _make_minimal_project(folder: Path, *, with_excel: bool = False) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    ws = provision_project(folder)
    import gdstk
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
        generate_example(ws / 'Excel', count=3, die_count=1)
    return proj


class TestV177MarkInfoParsing(unittest.TestCase):
    def test_sh22_four_quadrant_transinfo_parses_10_glass_marks(self):
        sh22_root = ROOT / 'Jobs' / 'SH22_四象限验证'
        if not (sh22_root / 'RealDataAnalyse' / 'Excel' / 'TransInfo.txt').is_file():
            self.skipTest('SH22_四象限验证 TransInfo.txt absent')
        res = analyze_panel_marks([sh22_root / 'RealDataAnalyse' / 'Excel'], project_root=sh22_root)
        self.assertEqual(res['warnings'], [])
        self.assertEqual(len(res['marks']), 10)
        self.assertEqual(res['marks'][0]['name'], '玻璃MARK_1')
        self.assertEqual(res['marks'][9]['name'], '玻璃MARK_10')
        self.assertEqual(res['marks'][0]['shape'], '圆形')
        self.assertAlmostEqual(res['marks'][0]['x_um'], -247091.0, places=2)
        self.assertAlmostEqual(res['marks'][0]['y_um'], -12000.15, places=2)
        self.assertAlmostEqual(res['marks'][0]['dx_um'], 600.0, delta=0.05)
        self.assertAlmostEqual(res['marks'][0]['dy_um'], 600.0, delta=0.05)

    def test_full_scan_bundle_markpos_movemarkpos_orig_and_transinfo_dedup_and_extra_mark(self):
        """Real PGD181PQ0A12 coordinate numbers: MoveMarkPos + MarkPos + OrigTransInfo + TransInfo."""
        with tempfile.TemporaryDirectory(prefix='v177-mark-bundle-') as tmp:
            scan = Path(tmp) / 'PanelScan'
            scan.mkdir()
            # Real PGD181PQ0A12 RefZeroActualPosFlag=(291.6490, 628.8381) mm, RefAngle=-3772e-6 rad.
            # 2 MoveMarks (600 um circles) + 1 distinct global alignment Mark not in MoveMarks + 1 overlapping Mark.
            (scan / 'OrigTransInfo.txt').write_text(
                'TransInfoType\n0\nRefZeroTheoryPosFlag\n2880000,6290000\nPartitionType\n0\n'
                'RefZeroMarkActualPosFlag\n2892319,6299421\nRotate\n3739\n'
                'Mark\n430705,3885231,410000,3885000\n2892319,6299421,2880000,6290000\n'
                'MoveMark\n'
                '418131,6410001,424131,6410001,418131,6410001;-10000,-10000;玻璃MARK\n'
                '427721,3885223,433721,3885223,427721,3885223;-10000,-10000;玻璃MARK\n'
                'ChipPos\n101,-455,-2255\nTransInfo\n',
                encoding='utf-8',
            )
            (scan / 'TransInfo.txt').write_text(
                'TransInfoType\n1\nDividerToFour\n1,0,96,136\n'
                'RefZeroActualPosFlag\n2916490,6288381\nRefAngle\n-3772\n'
                'PartitionType\n0\n'
                'Mark\n445358,3883579\n'
                'Rotate\n-3739\n'
                'MoveMark\n'
                '442307,6408379,448307,6408356,442307,6408379;-10000,-10000;玻璃MARK\n'
                '442374,3883582,448373,3883560,442374,3883582;-10000,-10000;玻璃MARK\n'
                'ChipPos\n101,-455,-2255\nTransInfo\n',
                encoding='utf-8',
            )
            (scan / 'Partition0_MoveMarkPos.csv').write_text(
                '层名,位置X,位置Y\n'
                '玻璃MARK,-247.1183,-11.9986\n'
                '玻璃MARK,-247.1116,240.4810\n',
                encoding='utf-8-sig',
            )
            # MarkPos.csv: row 0 repeats corner glass mark (within 2 um -> deduplicated);
            # row 1 is a distinct physical mark near center (raw machine 291.649, 628.838 rotated inverse) -> KEPT with blank shape/DX/DY!
            ang = -3772e-6
            # Choose a distinct board point (100000 um, -50000 um) -> trans=(391.6490, 678.8381) mm -> raw = R(-ang)*trans
            tx, ty = 391.6490, 678.8381
            rx = math.cos(-ang) * tx - math.sin(-ang) * ty
            ry = math.sin(-ang) * tx + math.cos(-ang) * ty
            (scan / 'LOT001_MarkPos.csv').write_text(
                f'位置X,位置Y\n43.0705,388.5231\n{rx:.4f},{ry:.4f}\n',
                encoding='utf-8-sig',
            )

            res = analyze_panel_marks([scan], project_root=scan)
            self.assertEqual(res['warnings'], [])
            self.assertEqual(len(res['marks']), 3)
            m0, m1, m2 = res['marks']
            self.assertEqual(m0['name'], '玻璃MARK_1')
            self.assertEqual(m0['shape'], '圆形')
            self.assertAlmostEqual(m0['x_um'], -247118.3, places=2)
            self.assertAlmostEqual(m0['y_um'], -11998.6, places=2)
            # Exact 600.000 from OrigTransInfo (unrotated), immune to 599.900 post-rotation rounding!
            self.assertAlmostEqual(m0['dx_um'], 600.0, places=3)
            self.assertAlmostEqual(m0['dy_um'], 600.0, places=3)
            self.assertEqual(m1['name'], '玻璃MARK_2')
            self.assertAlmostEqual(m1['dx_um'], 600.0, places=3)
            # Distinct MarkPos entry kept with accurate board coords and blank missing fields.
            self.assertEqual(m2['name'], '')
            self.assertEqual(m2['shape'], '')
            self.assertAlmostEqual(m2['x_um'], 100000.0, delta=0.5)
            self.assertAlmostEqual(m2['y_um'], -50000.0, delta=0.5)
            self.assertIsNone(m2['dx_um'])
            self.assertIsNone(m2['dy_um'])

    def test_movemarkpos_only_leaves_missing_shape_dx_dy_blank_and_partition_transform_and_rect(self):
        with tempfile.TemporaryDirectory(prefix='v177-mark-edge-') as tmp:
            d1 = Path(tmp) / 'only_move'
            d1.mkdir()
            (d1 / 'Partition0_MoveMarkPos.csv').write_text(
                '层名,位置X,位置Y\n镭射MARK,244.0000,-249.5000\n', encoding='utf-8-sig',
            )
            r1 = analyze_panel_marks([d1], project_root=d1)
            self.assertEqual(len(r1['marks']), 1)
            self.assertEqual(r1['marks'][0]['name'], '镭射MARK')
            self.assertEqual(r1['marks'][0]['shape'], '')
            self.assertAlmostEqual(r1['marks'][0]['x_um'], 244000.0, places=3)
            self.assertAlmostEqual(r1['marks'][0]['y_um'], -249500.0, places=3)
            self.assertIsNone(r1['marks'][0]['dx_um'])
            self.assertIsNone(r1['marks'][0]['dy_um'])

            # Partition1_MoveMarkPos with TransRecord.csv rotation + rectangle MoveMark in TransInfo.txt
            d2 = Path(tmp) / 'part1_rect'
            d2.mkdir()
            (d2 / 'TransRecord.csv').write_text(
                '偏移,-200.0,-300.0\n区域0旋转角度,0\n区域1旋转角度,0.1\n区域2旋转角度,0\n区域3旋转角度,0\n区域4旋转角度,0\n',
                encoding='utf-8-sig',
            )
            (d2 / 'Partition1_MoveMarkPos.csv').write_text(
                '层名,位置X,位置Y\n对位MARK,100.0000,50.0000\n', encoding='utf-8-sig',
            )
            r2 = analyze_panel_marks([d2], project_root=d2)
            self.assertEqual(len(r2['marks']), 1)
            # With 0.1 deg rotation around (-200, -300), transformed X/Y differs clearly from raw (100000, 50000).
            self.assertNotAlmostEqual(r2['marks'][0]['x_um'], 100000.0, places=0)
            self.assertAlmostEqual(r2['marks'][0]['x_um'], 100000.0, delta=1000.0)

            # Rectangle 5-vertex closed MoveMark in TransInfo.txt -> shape='矩形', DX=800, DY=400
            d3 = Path(tmp) / 'rect_ti'
            d3.mkdir()
            (d3 / 'TransInfo.txt').write_text(
                'TransInfoType\n1\nRefZeroActualPosFlag\n2000000,3000000\nRefAngle\n0\n'
                'PartitionType\n0\nRotate\n0\n'
                'MoveMark\n2096000,2948000,2104000,2948000,2104000,2952000,2096000,2952000,2096000,2948000;-10000,-10000;十字框\n',
                encoding='utf-8',
            )
            r3 = analyze_panel_marks([d3], project_root=d3)
            self.assertEqual(len(r3['marks']), 1)
            self.assertEqual(r3['marks'][0]['shape'], '矩形')
            self.assertAlmostEqual(r3['marks'][0]['x_um'], 10000.0, places=2)
            self.assertAlmostEqual(r3['marks'][0]['y_um'], 5000.0, places=2)
            self.assertAlmostEqual(r3['marks'][0]['dx_um'], 800.0, places=2)
            self.assertAlmostEqual(r3['marks'][0]['dy_um'], 400.0, places=2)

            # MarkPos.csv without any conversion file -> warning and no bogus raw machine coords
            d4 = Path(tmp) / 'markpos_no_conv'
            d4.mkdir()
            (d4 / 'ABC_MarkPos.csv').write_text('位置X,位置Y\n43.0,388.5\n', encoding='utf-8-sig')
            r4 = analyze_panel_marks([d4], project_root=d4)
            self.assertEqual(r4['marks'], [])
            self.assertTrue(any('缺少坐标换算文件' in w for w in r4['warnings']))


class TestV177GuiMarkTableAndControls(unittest.TestCase):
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

    def test_gui_mark_table_6cols_auto_populate_edit_add_delete_persist_and_save_map_checkbox(self):
        from RealDataAnalyse.gui import Window
        with tempfile.TemporaryDirectory(prefix='v177-gui-mark-') as tmp:
            folder = Path(tmp) / 'ProjMark'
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

            win = Window()
            try:
                # Verify '结束保存Map' checkbox default checked & positioned to the right of ws_gate_enabled.
                self.assertEqual(win.save_final_map.text(), '结束保存Map')
                self.assertTrue(win.save_final_map.isChecked())
                win.show()
                self.app.processEvents()
                self.assertGreater(win.save_final_map.geometry().left(), win.ws_gate_enabled.geometry().right())
                self.assertLessEqual(abs(win.save_final_map.geometry().center().y() - win.ws_gate_enabled.geometry().center().y()), 6)

                # Verify 6 Mark table headers including DX and DY on the far right.
                self.assertEqual(win.mark_table.columnCount(), 6)
                headers = [win.mark_table.horizontalHeaderItem(c).text() for c in range(6)]
                self.assertEqual(headers, list(MARK_TABLE_HEADERS))

                win.open_folder(str(folder), link=False)
                self._wait_worker(win)

                self.assertEqual(win.mark_table.rowCount(), 2)
                self.assertEqual(win.mark_table.item(0, 0).text(), '玻璃MARK_1')
                self.assertEqual(win.mark_table.item(0, 1).text(), '圆形')
                self.assertEqual(win.mark_table.item(0, 2).text(), '-247100.000')
                self.assertEqual(win.mark_table.item(0, 3).text(), '240500.000')
                self.assertEqual(win.mark_table.item(0, 4).text(), '600.000')
                self.assertEqual(win.mark_table.item(0, 5).text(), '600.000')

                # Manual edit + validation rollback on invalid / negative DX.
                win.mark_table.item(0, 4).setText('-50')
                self.assertEqual(win.mark_table.item(0, 4).text(), '600.000')
                win.mark_table.item(0, 4).setText('not_a_number')
                self.assertEqual(win.mark_table.item(0, 4).text(), '600.000')
                win.mark_table.item(0, 4).setText('650.5')
                self.assertEqual(win.mark_table.item(0, 4).text(), '650.500')

                # Manual add row and edit fields.
                win.add_mark_row()
                self.assertEqual(win.mark_table.rowCount(), 3)
                win.mark_table.item(2, 0).setText('手动MARK')
                win.mark_table.cellWidget(2, 1).setCurrentText('多边形')
                win.mark_table.item(2, 2).setText('1000')
                win.mark_table.item(2, 3).setText('-2000')
                win.mark_table.item(2, 4).setText('300')
                win.mark_table.item(2, 5).setText('300')

                # Manual delete row 1.
                win.mark_table.selectRow(1)
                win.delete_mark_rows()
                self.assertEqual(win.mark_table.rowCount(), 2)

                # Uncheck save_final_map and persist.
                win.save_final_map.setChecked(False)
                win.persist()

                # Re-open project in a fresh window: manual Mark edits AND save_final_map=False persist!
                win2 = Window()
                try:
                    win2.open_folder(str(folder), link=False)
                    self._wait_worker(win2)
                    self.assertFalse(win2.save_final_map.isChecked())
                    self.assertEqual(win2.mark_table.rowCount(), 2)
                    self.assertEqual(win2.mark_table.item(0, 4).text(), '650.500')
                    self.assertEqual(win2.mark_table.item(1, 0).text(), '手动MARK')
                    self.assertEqual(win2.mark_table.item(1, 5).text(), '300.000')

                    # Clicking '重新解析Mark' restores the auto-parsed rows from disk.
                    win2.reload_mark_info()
                    self._wait_worker(win2)
                    self.assertEqual(win2.mark_table.rowCount(), 2)
                    self.assertEqual(win2.mark_table.item(0, 4).text(), '600.000')
                    self.assertEqual(win2.mark_table.item(1, 0).text(), '玻璃MARK_2')
                finally:
                    win2.close()
            finally:
                win.close()

    def test_live_map_shortcut_f_and_micrometer_3decimal_hover(self):
        from die_shift_studio.qt_compat import QtCore, QtGui
        from RealDataAnalyse.live_map import LiveMapWindow
        with tempfile.TemporaryDirectory(prefix='v177-livemap-ui-') as tmp:
            root = Path(tmp)
            db = root / 'task.sqlite'
            with closing(Ledger(db)) as ledger:
                ledger.set('run_id', 'v177-ui')
                ledger.set('count', 4)
                ledger.set('nominal_geometry', {'board_bounds_um': [0.0, 0.0, 1000.0, 1000.0]})
                with ledger.db:
                    for idx, (x, y) in enumerate([(0.0, 0.0), (1500.0, 0.0), (0.0, 1500.0), (1500.0, 1500.0)], 1):
                        payload = json.dumps({'position_um': [x, y], 'cell': f'Package_{idx:09d}'})
                        ledger.db.execute(
                            "insert into packages(seq,package,cell,state,payload,result) values(?,?,?,?,?,?)",
                            (idx, f'PKG_{idx}', f'Package_{idx:09d}', 'committed', payload, json.dumps({'drc_count': 0})),
                        )

            win = LiveMapWindow(lambda: (str(db), ''))
            try:
                win.show()
                win.refresh_now(force=True, refit=True)
                self.app.processEvents()

                fit_scale = win.canvas._scale
                fit_cx = win.canvas._center_x
                fit_cy = win.canvas._center_y

                # Zoom & pan away from fit state.
                win.canvas._scale = fit_scale * 4.5
                win.canvas._center_x = fit_cx + 420.0
                win.canvas._center_y = fit_cy - 310.0
                win.canvas._has_user_view = True
                self.app.processEvents()

                # Press 'F' directly on canvas -> restores fit-to-panel!
                key_enum = getattr(QtCore.Qt, 'Key', QtCore.Qt)
                mod_enum = getattr(QtCore.Qt, 'KeyboardModifier', QtCore.Qt)
                ev_type = getattr(QtCore.QEvent, 'Type', QtCore.QEvent)
                ev_ctrl_f = QtGui.QKeyEvent(ev_type.KeyPress, key_enum.Key_F, mod_enum.ControlModifier, 'f')
                win.canvas.keyPressEvent(ev_ctrl_f)
                self.assertAlmostEqual(win.canvas._scale, fit_scale * 4.5, places=6)

                ev_f = QtGui.QKeyEvent(ev_type.KeyPress, key_enum.Key_F, mod_enum.NoModifier, 'f')
                win.canvas.keyPressEvent(ev_f)
                self.assertAlmostEqual(win.canvas._scale, fit_scale, places=6)
                self.assertAlmostEqual(win.canvas._center_x, fit_cx, places=3)
                self.assertAlmostEqual(win.canvas._center_y, fit_cy, places=3)
                self.assertFalse(win.canvas._has_user_view)

                # Window-level QShortcut also works when a toolbar button has focus.
                win.canvas._scale = fit_scale * 3.0
                win.canvas._has_user_view = True
                win.refresh_button.setFocus()
                win._fit_shortcut.activated.emit()
                self.assertAlmostEqual(win.canvas._scale, fit_scale, places=6)
                self.assertFalse(win.canvas._has_user_view)

                # Hover over canvas -> bottom-left pointer label uses μm with 3 decimal places!
                pr = win.canvas.plot_rect()
                # Hit package 1 center (500, 500) μm.
                sx, sy = win.canvas._world_to_screen(500.0, 500.0, pr)
                pos_f = QtCore.QPointF(sx, sy)
                mb = getattr(QtCore.Qt, 'MouseButton', QtCore.Qt)
                me = QtGui.QMouseEvent(
                    ev_type.MouseMove, pos_f, mb.NoButton, mb.NoButton, mod_enum.NoModifier,
                )
                win.canvas.mouseMoveEvent(me)
                hover_txt = win.hover_label.text()
                self.assertIn('μm', hover_txt)
                self.assertNotIn(' mm', hover_txt)
                self.assertIn('PKG_1', hover_txt)
                self.assertRegex(hover_txt, r'X=-?\d+\.\d{3} μm, Y=-?\d+\.\d{3} μm')
            finally:
                win.close()


class TestV177FinalMapSnapshotExport(unittest.TestCase):
    def test_high_res_52k_snapshot_speed_and_resolution_and_color_fidelity(self):
        cols, rows = 272, 192
        gx, gy = np.meshgrid(np.arange(cols, dtype=np.float64), np.arange(rows, dtype=np.float64))
        x0 = -245000.0 + gx.ravel() * 1800.0
        y0 = -245000.0 + gy.ravel() * 2550.0
        st = np.full(cols * rows, STATUS_PASS, dtype=np.uint8)
        unm = (gx.ravel() < 10) | (gy.ravel() < 10)
        st[unm] = STATUS_UNMEASURED
        st[~unm & (gx.ravel() == 100) & (gy.ravel() == 100)] = STATUS_ERROR
        st[~unm & (gx.ravel() == 150) & (gy.ravel() == 120)] = STATUS_FAIL
        bc = np.bincount(st, minlength=6)
        data = dict(
            count=int(st.size), x0=x0, y0=y0, x1=x0 + 1750.0, y1=y0 + 2505.0, status=st,
            has_theory=True, theory_count=int(st.size),
            measured_count=int(np.count_nonzero(~unm)), unmeasured_count=int(np.count_nonzero(unm)),
            counts={k: int(bc[k]) for k in range(6)},
            source_label='理论坐标：CPGD181.xlsx', db_meta={},
        )
        t0 = time.monotonic()
        img = render_final_map_image(data, title='CPGD181_Test', min_width_um=11.5, min_spacing_um=12.1)
        dt = time.monotonic() - t0
        self.assertGreaterEqual(img.size[0], 3000)
        self.assertGreaterEqual(img.size[1], 3000)
        self.assertLess(dt, 5.0)
        arr = np.asarray(img)
        # Confirm vivid PASS green, ERROR amber, and FAIL red pixels are genuinely present!
        self.assertGreater(int(np.count_nonzero((arr[:, :, 1] > 180) & (arr[:, :, 0] < 80) & (arr[:, :, 2] < 130))), 50000)
        self.assertGreater(int(np.count_nonzero((arr[:, :, 0] > 230) & (arr[:, :, 1] > 140) & (arr[:, :, 2] < 40))), 20)
        self.assertGreater(int(np.count_nonzero((arr[:, :, 0] > 220) & (arr[:, :, 1] < 90) & (arr[:, :, 2] < 90))), 20)

    def test_runner_saves_map_by_default_and_respects_save_final_map_false_and_zero_qt(self):
        from test_realdata_errors import FakeService
        with tempfile.TemporaryDirectory(prefix='v177-runner-map-') as tmp:
            root = Path(tmp).resolve()
            paths = generate_example(root, count=4, die_count=2)
            db = root / 'run.sqlite'
            import_files(paths, db, 2, 1, threading.Event())
            service = FakeService(root)
            out_oas = root / 'Output' / 'panel.oas'
            res_on = Runner(db, root / 'ipc.json', root / 'case.json', out_oas, transport=service).run()
            self.assertEqual(res_on['state'], 'completed')
            self.assertTrue(res_on['map_image'])
            map_p = Path(res_on['map_image'])
            self.assertEqual(map_p, final_map_image_path(out_oas))
            self.assertTrue(map_p.is_file())
            with Image.open(map_p) as im:
                self.assertEqual(im.format, 'PNG')
                self.assertGreaterEqual(max(im.size), 2400)

            # With save_final_map=False: no Map PNG is written and stale one is archived.
            db2 = root / 'run2.sqlite'
            import_files(paths, db2, 2, 1, threading.Event())
            service2 = FakeService(root)
            res_off = Runner(
                db2, root / 'ipc.json', root / 'case.json', out_oas,
                transport=service2, save_final_map=False,
            ).run()
            self.assertEqual(res_off['state'], 'completed')
            self.assertEqual(res_off['map_image'], '')
            self.assertFalse(final_map_image_path(out_oas).exists())

            # Verify zero-Qt purity of both mark_info and map_snapshot in a clean subprocess.
            code = (
                "import sys; "
                "from RealDataAnalyse import mark_info, map_snapshot; "
                "bad = [m for m in sys.modules if m.startswith(('PyQt5','PyQt6','PySide'))]; "
                "assert not bad, bad; "
                f"p = map_snapshot.export_final_map_image(r'{db}', r'{root / 'Output2' / 'zqt.oas'}'); "
                "assert p and p.is_file(); "
                "bad2 = [m for m in sys.modules if m.startswith(('PyQt5','PyQt6','PySide'))]; "
                "assert not bad2, bad2; "
                "print('ZERO_QT_OK', p)"
            )
            proc = subprocess.run(
                [sys.executable, '-c', code],
                cwd=str(ROOT),
                env={**os.environ, 'PYTHONPATH': str(ROOT)},
                capture_output=True, text=True, timeout=30, check=True,
            )
            self.assertIn('ZERO_QT_OK', proc.stdout)

    def test_headless_cli_parser_and_save_final_map_option(self):
        from RealDataAnalyse.headless import build_parser, example_headless_config
        cfg = example_headless_config()
        self.assertIs(cfg['save_final_map'], True)
        parser = build_parser()
        a_def = parser.parse_args(['--headless', '--project', 'Jobs/SH22'])
        self.assertIsNone(a_def.save_final_map)
        a_off = parser.parse_args(['--headless', '--project', 'Jobs/SH22', '--no-save-final-map'])
        self.assertIs(a_off.save_final_map, False)
        a_on = parser.parse_args(['--headless', '--project', 'Jobs/SH22', '--save-final-map'])
        self.assertIs(a_on.save_final_map, True)

    def test_v177_audit_regressions(self):
        from unittest import mock
        from RealDataAnalyse import map_snapshot, mark_info
        from RealDataAnalyse.gui import Window
        from test_realdata_errors import FakeService

        # 1. Negative zero clamp in format_mark_number
        self.assertEqual(format_mark_number(-0.0001), '0.000')
        self.assertEqual(format_mark_number(-0.0), '0.000')
        self.assertEqual(format_mark_number(-0.0006), '-0.001')

        # 2. _find_csv_col boundary safety: never match 'x' in Index/DX or 'y' in Layer/DY
        headers = ['Layer', 'Index', 'DX', 'DY', 'PosX', 'PosY']
        self.assertEqual(mark_info._find_csv_col(headers, ('位置X', 'X', 'PosX'), exclude_tokens=('dx', 'width')), 4)
        self.assertEqual(mark_info._find_csv_col(headers, ('位置Y', 'Y', 'PosY'), exclude_tokens=('dy', 'height')), 5)
        self.assertIsNone(mark_info._find_csv_col(['Layer', 'Index', 'DX', 'DY'], ('位置X', 'X'), exclude_tokens=('dx',)))
        self.assertIsNone(mark_info._find_csv_col(['Layer', 'Index', 'DX', 'DY'], ('位置Y', 'Y'), exclude_tokens=('dy',)))

        # 3. UTF-16 BOM, NUL bytes, malformed CSV never crash analyze_panel_marks
        with tempfile.TemporaryDirectory(prefix='v177-audit-csv-') as tmp:
            d = Path(tmp)
            # UTF-16 LE MoveMarkPos CSV
            (d / 'Partition0_MoveMarkPos.csv').write_bytes(
                '层名,位置X,位置Y\n玻璃MARK,12.5,-34.25\n'.encode('utf-16')
            )
            # Corrupted NUL-filled TransRecord.csv
            (d / 'TransRecord.csv').write_bytes(b'\x00\x00\xff"unterminated\x00line\n')
            res = analyze_panel_marks([d], project_root=d)
            self.assertEqual(len(res['marks']), 1)
            self.assertAlmostEqual(res['marks'][0]['x_um'], 12500.0, places=2)
            self.assertAlmostEqual(res['marks'][0]['y_um'], -34250.0, places=2)

            # Multi-partition OrigTransInfo keeps Partition 0 Rotate instead of overwriting with Partition 4
            orig_p = d / 'OrigTransInfo.txt'
            orig_p.write_text(
                'TransInfoType\n0\nPartitionType\n0\nRotate\n3739\n'
                'PartitionType\n4\nRotate\n9999\n',
                encoding='utf-8',
            )
            parsed_orig = mark_info.parse_orig_trans_info_marks(orig_p)
            self.assertAlmostEqual(parsed_orig['rotate_rad'], 3739e-6, places=9)

        # 4. Linux CJK font discovery prefers fc-match CJK font over DejaVu Latin fallback
        if sys.platform.startswith('linux'):
            map_snapshot._FONT_PATH_CACHE.clear()
            try:
                with tempfile.NamedTemporaryFile(suffix='.ttc') as tf:
                    def _fake_is_file(p: Path):
                        s = str(p)
                        return s == tf.name or 'DejaVuSans' in s

                    fake_cp = subprocess.CompletedProcess(['fc-match'], 0, stdout=tf.name + '\n', stderr='')
                    with mock.patch.object(Path, 'is_file', _fake_is_file), \
                         mock.patch.object(map_snapshot.subprocess, 'run', return_value=fake_cp):
                        found = map_snapshot._discover_cjk_font_path(bold=False)
                        self.assertEqual(found, tf.name)
            finally:
                map_snapshot._FONT_PATH_CACHE.clear()

        # 5. Tall/narrow board renders cleanly with plot width >= 1800 and no legend/header crash
        cols, rows = 4, 200
        gx, gy = np.meshgrid(np.arange(cols, dtype=np.float64), np.arange(rows, dtype=np.float64))
        x0 = gx.ravel() * 1000.0
        y0 = gy.ravel() * 1000.0
        st = np.full(cols * rows, STATUS_PASS, dtype=np.uint8)
        st[0] = STATUS_FAIL
        bc = np.bincount(st, minlength=6)
        tall_data = dict(
            count=int(st.size), x0=x0, y0=y0, x1=x0 + 800.0, y1=y0 + 800.0, status=st,
            has_theory=True, theory_count=int(st.size),
            measured_count=int(st.size), unmeasured_count=0,
            counts={k: int(bc[k]) for k in range(6)},
            source_label='理论坐标：VeryLongNarrowBoardName_Test.xlsx', db_meta={},
        )
        tall_img = render_final_map_image(tall_data, title='VeryLongNarrowPanelTitle_V177')
        self.assertGreaterEqual(tall_img.size[0], 1800)
        self.assertGreaterEqual(tall_img.size[1], 2400)

        # 6. Runner catches post-OAS InterruptedError during Map export and still commits completed state
        with tempfile.TemporaryDirectory(prefix='v177-audit-runner-') as tmp:
            root = Path(tmp).resolve()
            paths = generate_example(root, count=2, die_count=2)
            db = root / 'run_int.sqlite'
            import_files(paths, db, 2, 1, threading.Event())
            service = FakeService(root)
            out_oas = root / 'Output' / 'int_panel.oas'
            with mock.patch.object(
                map_snapshot, 'export_final_map_image', side_effect=InterruptedError('late stop')
            ):
                res = Runner(db, root / 'ipc.json', root / 'case.json', out_oas, transport=service).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(res['map_image'], '')
            self.assertTrue(out_oas.is_file())

        # 7. load_folder strips pre-V177 saved Mark sidecar files from project.files
        with tempfile.TemporaryDirectory(prefix='v177-audit-sidecar-') as tmp:
            folder = Path(tmp) / 'ProjSidecar'
            _make_minimal_project(folder, with_excel=True)
            excel_dir = folder / REALDATA_DIRECTORY / 'Excel'
            mv_csv = excel_dir / 'Partition0_MoveMarkPos.csv'
            mv_csv.write_text('层名,位置X,位置Y\n玻璃MARK,10.0,20.0\n', encoding='utf-8-sig')
            mp_csv = excel_dir / 'LOT_MarkPos.csv'
            mp_csv.write_text('位置X,位置Y\n10.0,20.0\n', encoding='utf-8-sig')
            self.assertTrue(mark_info.is_mark_sidecar_file('TransRecord.csv'))
            self.assertTrue(mark_info.is_mark_sidecar_file(mv_csv))
            self.assertTrue(mark_info.is_mark_sidecar_file(mp_csv))
            proj_data = load_folder(folder)
            # Inject sidecars into persisted realdata.json to simulate pre-V177 saved project
            injected_files = list(proj_data['files']) + [
                dict(path=str(mv_csv), enabled=True),
                dict(path=str(mp_csv), enabled=True),
            ]
            save_folder(
                folder, proj_data['project'], injected_files,
                proj_data['database'], proj_data['output'],
                proj_data['profile'], proj_data['controls'],
            )
            reloaded = load_folder(folder)
            names = {Path(item['path']).name for item in reloaded['files']}
            self.assertNotIn('Partition0_MoveMarkPos.csv', names)
            self.assertNotIn('LOT_MarkPos.csv', names)

        # 8. Blank add_mark_row does NOT mark customized until a cell is actually edited
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory(prefix='v177-audit-blankrow-') as tmp:
            folder = Path(tmp) / 'ProjBlankRow'
            _make_minimal_project(folder, with_excel=True)
            win = Window()
            try:
                win.open_folder(str(folder), link=False)
                deadline = time.monotonic() + 10.0
                while win.worker is not None and time.monotonic() < deadline:
                    app.processEvents()
                    time.sleep(0.015)
                self.assertFalse(win._marks_customized)
                win.add_mark_row()
                self.assertEqual(win.mark_table.rowCount(), 1)
                self.assertFalse(win._marks_customized)
                win.mark_table.item(0, 0).setText('CustomMark')
                self.assertTrue(win._marks_customized)
            finally:
                win.close()

        # 9. GUI open_folder on real Jobs/SH22_四象限验证 populates 10 玻璃MARK rows cleanly
        sh22_root = ROOT / 'Jobs' / 'SH22_四象限验证'
        if (sh22_root / 'RealDataAnalyse' / 'Excel' / 'TransInfo.txt').is_file():
            win_sh22 = Window()
            try:
                win_sh22.open_folder(str(sh22_root), link=False)
                deadline = time.monotonic() + 15.0
                while win_sh22.worker is not None and time.monotonic() < deadline:
                    app.processEvents()
                    time.sleep(0.02)
                self.assertIsNone(win_sh22.worker)
                self.assertEqual(win_sh22.mark_table.rowCount(), 10)
                self.assertEqual(win_sh22.mark_table.item(0, 0).text(), '玻璃MARK_1')
                self.assertEqual(win_sh22.mark_table.item(0, 1).text(), '圆形')
                self.assertAlmostEqual(float(win_sh22.mark_table.item(0, 4).text()), 600.0, delta=0.05)
            finally:
                win_sh22.close()


if __name__ == '__main__':
    unittest.main()
