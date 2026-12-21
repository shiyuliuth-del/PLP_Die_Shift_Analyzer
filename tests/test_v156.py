"""V156 tests: Scheme 2 create_cells & compact encoding, plan removal, backend loading spinner, supplement dedup, Workbench default tab."""
from contextlib import closing
import json
import math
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
import numpy as np
from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from RealDataAnalyse.excel import ERROR_EXCEL_HEADERS, import_files
from RealDataAnalyse.layer_runner import LayerRunner
from RealDataAnalyse.projects import load_folder, reload_folder_files, save_folder
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, dumps
from RealDataAnalyse.supplement import deduplicate_supplement_entries, select_active_supplement_files
from RealDataAnalyse.transport import BACKEND_DIE_SHIFT, BACKEND_DIE_WARP, BACKEND_LAYER


def _write_scheme2_hierarchical_oas(path, pkg_specs):
    """Build a realistic 3-level Scheme 2 OAS: TopCell -> Package_* -> Package_*_L1_0 -> G_L1_0_RDL1 + G_TEMPLATE."""
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TopCell')
    g_rdl = lib.new_cell('G_L1_0_RDL1')
    # Add several non-trivial polygons so compact encoding compresses visibly
    for k in range(12):
        g_rdl.add(gdstk.rectangle((k * 15.0, 0.0), (k * 15.0 + 10.0, 40.0), layer=1))
    g_tpl = lib.new_cell('G_TEMPLATE')
    g_tpl.add(gdstk.rectangle((-80.0, -80.0), (-20.0, -20.0), layer=99))
    top.add(gdstk.Reference(g_tpl))

    for cell_name, origin, dx, dy, angle_deg, failed in pkg_specs:
        pkg = lib.new_cell(cell_name)
        lyr = lib.new_cell(f'{cell_name}_L1_0')
        lyr.add(gdstk.Reference(g_rdl, origin=(dx, dy), rotation=-math.radians(angle_deg)))
        pkg.add(gdstk.Reference(lyr))
        if failed:
            fail_lyr = lib.new_cell(f'{cell_name}_L900_0')
            fail_lyr.add(gdstk.rectangle((0.0, 0.0), (200.0, 200.0), layer=900))
            pkg.add(gdstk.Reference(fail_lyr))
        top.add(gdstk.Reference(pkg, origin=origin))
    lib.write_oas(str(path), compression_level=0, validation=None)


def _write_error_xlsx(path, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = 'ERROR'
    ws.append(list(ERROR_EXCEL_HEADERS))
    for r in rows:
        ws.append(r)
    wb.save(path)
    wb.close()


def _write_comp_xlsx(path, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = 'compensation'
    ws.append([
        'cell', 'panel_x_um', 'panel_y_um',
        'die1_initial_dx_um', 'die1_initial_dy_um', 'die1_initial_dtheta_deg',
        'status', 'body', 'dx_um', 'dy_um', 'rotation_deg_input_convention', 'disabled',
        'bad_ports', 'bad_edges', 'min_actual_um', 'min_edge_um', 'reason',
    ])
    for r in rows:
        ws.append(r)
    wb.save(path)
    wb.close()


class V156Tests(unittest.TestCase):
    def test_01_scheme2_gui_options_no_native_label_and_layer_runner_flatten_compact(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window

        app = W.QApplication.instance() or W.QApplication([])
        win = Window()
        try:
            # native_output_label removed completely
            self.assertFalse(hasattr(win, 'native_output_label'))

            # Toggle create_cells on Scheme 1 -> must NOT leak checked state to Scheme 2
            win.backend_combo.setCurrentText(BACKEND_DIE_SHIFT)
            win.create_cells.setChecked(True)
            win.backend_combo.setCurrentText(BACKEND_LAYER)

            self.assertFalse(win.create_cells.isHidden())
            self.assertFalse(win.create_cells.isChecked())
            self.assertFalse(win.encoding.isHidden())
            self.assertTrue(win.encoding.isChecked())
            self.assertFalse(win.level.isHidden())
            self.assertEqual(win.level.value(), 6)
            self.assertTrue(win.compress_output.isHidden())
            self.assertTrue(win.optimize_drawing.isHidden())
            self.assertTrue(win.optimize_params_row.isHidden())

            # Unchecking 紧凑编码 hides 压缩等级 on Scheme 2
            win.encoding.setChecked(False)
            self.assertTrue(win.level.isHidden())
            win.encoding.setChecked(True)
            self.assertFalse(win.level.isHidden())
        finally:
            win.close()
            app.processEvents()

        # End-to-end LayerRunner test: create_cells=False dissolves 2-level Package_* -> Package_*_L* -> G_L* cleanly
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / 'demo.gds').write_bytes(b'\x00')
            (root / 'demo.dshift.json').write_text(json.dumps(dict(gds_path='demo.gds', parameters={})), encoding='utf-8')
            ws = root / 'RealDataAnalyse'
            (ws / 'Tasks').mkdir(parents=True)
            (ws / 'Output').mkdir(parents=True)

            pkg_specs = [
                ('Package_000000001', (1000.0, 2000.0), 12.5, -6.25, 1.5, False),
                ('Package_000000002', (3000.0, 4000.0), -8.0, 4.0, -2.0, True),
            ]
            ref_oas = root / 'reference.oas'
            _write_scheme2_hierarchical_oas(ref_oas, pkg_specs)
            ref_lib = gdstk.read_oas(str(ref_oas))
            ref_polys_l1 = sorted(
                (tuple(round(float(v), 4) for pt in p.points for v in pt) for p in ref_lib.top_level()[0].get_polygons() if p.layer == 1)
            )

            def _run_layer(name, *, create_cells, compact, level, omit_error=False):
                db = ws / 'Tasks' / f'{name}.sqlite'
                with closing(Ledger(db)) as ledger:
                    ledger.set('die_count', 1)
                    ledger.set('count', 2)
                    for seq, (cell, pos, _, _, _, _) in enumerate(pkg_specs, 1):
                        payload = dict(cell=cell, position_um=list(pos), dies=[dict(die=1, dx_um=1.0, dy_um=0.0, angle_deg=0.0)])
                        ledger.db.execute(
                            'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                            (seq, f'P_{seq}', cell, dumps(payload)),
                        )
                    ledger.db.commit()

                class _FakeLayerBackend:
                    def __init__(self):
                        self.endpoint = root / f'ep-{name}.json'
                        self.directory = None
                        self.filename = None
                        self.tasks = {}

                    def request(self, cmd, args=None, **kw):
                        args = args or {}
                        if cmd == 'output.configure':
                            self.directory = Path(args['output_directory'])
                            return dict(result={})
                        if cmd == 'batch.begin':
                            self.filename = args['filename']
                            return dict(result=dict(batch_id='b1', queue_limit=4, threads=1,
                                                    output_mode='per_layer_cells', segmented_output=False))
                        if cmd == 'batch.submit':
                            cell = args['cell']
                            bad = (cell == 'Package_000000002')
                            self.tasks[cell] = dict(
                                cell=cell, output_mode='per_layer_cells',
                                feasible=not bad, retained_failed_geometry=bad,
                                bad_ports=1 if bad else 0, bad_edges=0,
                                min_actual_um=10.0 if bad else 18.0, min_edge_um=35.0,
                                failed_packages=1 if bad else 0, error_rectangles=1 if bad else 0,
                                error2_rectangles=0, poses={}, issues=[], edge_issues=[],
                            )
                            return dict(task_id=cell)
                        if cmd == 'batch.end':
                            stage = self.directory / self.filename
                            _write_scheme2_hierarchical_oas(stage, pkg_specs)
                            csv_p = self.directory / 'compensation.csv'
                            csv_p.write_text(
                                'cell,panel_x_um,panel_y_um,die1_initial_dx_um,die1_initial_dy_um,die1_initial_dtheta_deg,'
                                'status,body,dx_um,dy_um,rotation_deg_input_convention,disabled,bad_ports,bad_edges,min_actual_um,min_edge_um,reason\n'
                                'Package_000000001,1000,2000,1,0,0,PASS,RDL1,12.5,-6.25,1.5,False,0,0,18,35,\n'
                                'Package_000000002,3000,4000,1,0,0,FAIL,RDL1,-8,4,-2,False,1,0,10,35,fail\n',
                                encoding='utf-8-sig',
                            )
                            self.tasks['end'] = dict(
                                path=str(stage), compensation_report=str(csv_p),
                                cells=2, failed_packages=1, segmented_output=False,
                            )
                            return dict(task_id='end')
                        return dict(result={})

                    def wait_task(self, tid, stop, timeout=0):
                        return self.tasks[tid]

                out_oas = ws / 'Output' / f'{name}.oas'
                info = dict(capabilities=dict(native_layer_cells=True), die_count=1,
                            session_identity='s1', source=str(root / 'demo.gds'))
                with patch('RealDataAnalyse.layer_runner.connect', return_value=(_FakeLayerBackend(), info, False)):
                    lr = Runner(
                        db, 'unused', root / 'demo.dshift.json', out_oas, 1,
                        backend=BACKEND_LAYER,
                        create_cells=create_cells,
                        omit_error_packages=omit_error,
                        result_options=dict(compact=compact, level=level),
                    )
                    self.assertIsInstance(lr, LayerRunner)
                    lr.run()
                return out_oas

            # 1) create_cells=False + compact=True -> ZERO Package_* cells, shared G_L1_0_RDL1 + G_TEMPLATE kept, exact geometry!
            out_flat_compact = _run_layer('flat_compact', create_cells=False, compact=True, level=6)
            lib_fc = gdstk.read_oas(str(out_flat_compact))
            self.assertFalse(any(c.name.startswith('Package_') for c in lib_fc.cells))
            top_fc = lib_fc.top_level()[0]
            ref_names_fc = sorted(r.cell_name for r in top_fc.references)
            self.assertEqual(ref_names_fc, ['G_L1_0_RDL1', 'G_L1_0_RDL1', 'G_TEMPLATE'])
            actual_polys_l1 = sorted(
                (tuple(round(float(v), 4) for pt in p.points for v in pt) for p in top_fc.get_polygons() if p.layer == 1)
            )
            self.assertEqual(actual_polys_l1, ref_polys_l1)
            self.assertIn(900, {p.layer for p in top_fc.polygons})  # Fail marker lifted to TopCell!

            # 2) create_cells=True + compact=True -> Package_* hierarchy preserved AND smaller than uncompressed ref!
            out_cells_compact = _run_layer('cells_compact', create_cells=True, compact=True, level=6)
            lib_cc = gdstk.read_oas(str(out_cells_compact))
            self.assertEqual(
                sorted(r.cell_name for r in lib_cc.top_level()[0].references if r.cell_name.startswith('Package_')),
                ['Package_000000001', 'Package_000000002'],
            )
            self.assertLess(out_cells_compact.stat().st_size, ref_oas.stat().st_size)

            # 3) create_cells=False + omit_error_packages=True -> failed #2 completely removed, only #1's G_L1_0_RDL1 + G_TEMPLATE!
            out_flat_omit = _run_layer('flat_omit', create_cells=False, compact=True, level=6, omit_error=True)
            lib_fo = gdstk.read_oas(str(out_flat_omit))
            self.assertFalse(any(c.name.startswith('Package_') for c in lib_fo.cells))
            top_fo = lib_fo.top_level()[0]
            self.assertEqual(sorted(r.cell_name for r in top_fo.references), ['G_L1_0_RDL1', 'G_TEMPLATE'])
            self.assertNotIn(900, {p.layer for p in top_fo.get_polygons()})

    def test_02_plan_tasks_completely_removed(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window

        self.assertFalse((ROOT / 'RealDataAnalyse' / 'plans.py').exists())
        self.assertFalse((ROOT / 'RealDataAnalyse' / 'plan_ui.py').exists())
        self.assertFalse((ROOT / 'tests' / 'test_realdata_plans.py').exists())

        app = W.QApplication.instance() or W.QApplication([])
        win = Window()
        try:
            for attr in ('plans_button', 'create_plan_button', 'plan_store', 'plan_panel', 'show_plans', 'create_plan', 'start_plans'):
                self.assertFalse(hasattr(win, attr), f'Unexpected lingering plan attribute: {attr}')
        finally:
            win.close()
            app.processEvents()

        # CLI must not advertise --run-plans
        proc = subprocess.run(
            [sys.executable, str(ROOT / 'RealDataAnalyse' / 'main.py'), '--help'],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn('--run-plans', proc.stdout)

    def test_03_backend_start_and_close_circular_spinner_and_parameter_lock(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window

        app = W.QApplication.instance() or W.QApplication([])
        win = Window()
        win.show()
        app.processEvents()
        try:
            # 1) Direct spinner start/rotate/stop + parameter locking
            win.show_backend_spinner('正在启动 [方案二]DieShiftMethod，请稍候…', cancellable=True)
            app.processEvents()
            self.assertTrue(win.loading_overlay.active)
            self.assertTrue(win.loading_overlay.isVisible())
            self.assertFalse(win.loading_overlay.cancel_button.isHidden())
            for w in (win.backend_combo, win.folder, win.dies, win.workers, win.memory,
                      win.omit_error_packages, win.create_cells, win.encoding, win.level,
                      win.import_button, win.run_button, win.file_view,
                      win.command, win.args, win.wait_check):
                self.assertFalse(w.isEnabled())
            # Audit P2-4: nested spinner show/hide keeps overlay active until outermost hide
            win.show_backend_spinner('嵌套提示…', cancellable=True)
            win.hide_backend_spinner()
            self.assertTrue(win.loading_overlay.isVisible())
            before_angle = win.loading_overlay.ring._angle
            win.loading_overlay.ring.advance()
            win.loading_overlay.repaint()
            self.assertNotEqual(win.loading_overlay.ring._angle, before_angle)
            win.hide_backend_spinner()
            app.processEvents()
            self.assertFalse(win.loading_overlay.isVisible())
            self.assertTrue(win.backend_combo.isEnabled())
            self.assertTrue(win.run_button.isEnabled())

            # 2) Startup flow via start_server() shows spinner & locks parameters, then clears on finish
            gate = threading.Event()
            seen_active = []

            def _fake_connect(project, endpoint, stop, progress, timeout, trace, **kw):
                gate.wait(2.0)
                class _T:
                    endpoint = Path(project).with_name('ep.json')
                    process = None
                return _T(), dict(project=str(project), ready=True, instance_id='inst1', die_count=1), True

            with tempfile.TemporaryDirectory() as td:
                proj = Path(td) / 'demo.dshift.json'
                proj.write_text('{}', encoding='utf-8')
                win.project_root = Path(td)
                win.folder.setText(str(td))
                win.project.setText(str(proj))
                win.database.setText(str(Path(td) / 'RealDataAnalyse' / 'Tasks' / 'm.sqlite'))
                win.output.setText(str(Path(td) / 'RealDataAnalyse' / 'Output' / 'out.oas'))
                with patch('RealDataAnalyse.gui.connect_instance', side_effect=_fake_connect), \
                     patch('RealDataAnalyse.gui.save_folder'):
                    win.start_server()
                    t0 = time.monotonic()
                    while time.monotonic() - t0 < 1.5:
                        app.processEvents()
                        if win.loading_overlay.isVisible():
                            seen_active.append((
                                win.loading_overlay.isVisible(),
                                win.backend_combo.isEnabled(),
                                win.create_cells.isEnabled(),
                            ))
                            break
                        time.sleep(0.01)
                    gate.set()
                    t1 = time.monotonic()
                    while win.worker is not None and time.monotonic() - t1 < 3.0:
                        app.processEvents()
                        time.sleep(0.01)
                self.assertTrue(seen_active, 'Spinner did not appear while starting backend')
                self.assertEqual(seen_active[0], (True, False, False))
                self.assertFalse(win.loading_overlay.isVisible())
                self.assertTrue(win.backend_combo.isEnabled())

            # 3) Closing linked backends in closeEvent animates spinner without allowing cancel/edits
            win.project_root = None
            close_observed = []

            def _slow_shutdown(log=None):
                time.sleep(0.15)
                return dict(total=1, graceful=1, forced=0, skipped=0, remaining=0)

            before_close_angle = win.loading_overlay.ring._angle
            def _tracked_tick():
                close_observed.append((
                    win.loading_overlay.isVisible(),
                    win.loading_overlay.cancel_button.isVisible(),
                    win.backend_combo.isEnabled(),
                    win.stop_button.isEnabled(),
                ))

            win.loading_overlay._timer.timeout.connect(_tracked_tick)
            with patch('RealDataAnalyse.transport.has_linked_backends', return_value=True), \
                 patch('RealDataAnalyse.transport.linked_backend_names', return_value=['[方案二]DieShiftMethod']), \
                 patch('RealDataAnalyse.transport.shutdown_linked_backends', side_effect=_slow_shutdown):
                win.close()
                app.processEvents()
            self.assertTrue(win._closed)
            self.assertFalse(win.loading_overlay.isVisible())
            self.assertTrue(close_observed, 'Spinner did not animate during closeEvent shutdown')
            self.assertGreater(win.loading_overlay.ring._angle, before_close_angle)
            self.assertEqual(close_observed[0], (True, False, False, False))
        finally:
            if not getattr(win, '_closed', False):
                win.close()
            app.processEvents()

    def test_04_supplement_mode_auto_unchecks_redundant_compensation_excels(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / 'demo.gds').write_bytes(b'\x00')
            (root / 'demo.dshift.json').write_text(json.dumps(dict(gds_path='demo.gds', parameters={})), encoding='utf-8')
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            excel_dir.mkdir(parents=True)

            err_xlsx = excel_dir / 'SH22_ERROR.xlsx'
            _write_error_xlsx(err_xlsx, [
                [1, 'PKG_1', '(1700, 500)', 'Package_000000001', 'DIE1: ΔX=10, ΔY=-2, θ=0.1°', 'FAIL', 'bad'],
            ])
            # Drop TWO compensation tables alongside ERROR Excel (3 files total!)
            comp_xlsx = excel_dir / 'SH22_compensation.xlsx'
            comp_extra_xlsx = excel_dir / 'OtherOld_compensation.xlsx'
            comp_csv = excel_dir / 'compensation.csv'
            row = ['Package_000000001', 1000.0, 0.0, 10.0, -2.0, 0.1, 'FAIL', 'RDL1', 8.0, -1.5, 0.08, False, 1, 0, 10.0, 35.0, 'fail']
            _write_comp_xlsx(comp_extra_xlsx, [row])
            os.utime(comp_extra_xlsx, (time.time() - 60, time.time() - 60))
            _write_comp_xlsx(comp_xlsx, [row])
            comp_csv.write_text(
                'cell,panel_x_um,panel_y_um,die1_initial_dx_um,die1_initial_dy_um,die1_initial_dtheta_deg,'
                'status,body,dx_um,dy_um,rotation_deg_input_convention,disabled,bad_ports,bad_edges,min_actual_um,min_edge_um,reason\n'
                'Package_000000001,1000,0,10,-2,0.1,FAIL,RDL1,8,-1.5,0.08,False,1,0,10,35,fail\n',
                encoding='utf-8-sig',
            )

            # Fresh load_folder: finds all 4 files (1 ERROR + 3 comp), keeps ONLY SH22_ERROR.xlsx + SH22_compensation.xlsx enabled!
            loaded = load_folder(root, backend=BACKEND_DIE_WARP)
            self.assertIsNotNone(loaded['supplement'])
            by_name = {Path(item['path']).name: item['enabled'] for item in loaded['files']}
            self.assertTrue(by_name['SH22_ERROR.xlsx'])
            self.assertTrue(by_name['SH22_compensation.xlsx'])
            self.assertFalse(by_name['OtherOld_compensation.xlsx'])
            self.assertFalse(by_name['compensation.csv'])
            self.assertEqual(len(loaded['supplement']['auto_disabled']), 2)

            # Even if stale saved manifest has ALL files enabled=True, reopening STILL auto-unchecks extras!
            all_enabled = [dict(item, enabled=True) for item in loaded['files']]
            save_folder(root, loaded['project'], all_enabled, loaded['database'], loaded['output'],
                        loaded['profile'], loaded['controls'])
            reopened = load_folder(root, backend=BACKEND_DIE_WARP)
            by_name2 = {Path(item['path']).name: item['enabled'] for item in reopened['files']}
            self.assertTrue(by_name2['SH22_ERROR.xlsx'])
            self.assertTrue(by_name2['SH22_compensation.xlsx'])
            self.assertFalse(by_name2['OtherOld_compensation.xlsx'])
            self.assertFalse(by_name2['compensation.csv'])

            # reload_folder_files also auto-unchecks redundant files
            reloaded = reload_folder_files(root, previous_files=all_enabled)
            by_name3 = {Path(item['path']).name: item['enabled'] for item in reloaded['files']}
            self.assertTrue(by_name3['SH22_ERROR.xlsx'])
            self.assertTrue(by_name3['SH22_compensation.xlsx'])
            self.assertFalse(by_name3['OtherOld_compensation.xlsx'])
            self.assertFalse(by_name3['compensation.csv'])

            # Explicit valid user selection (user manually picks OtherOld_compensation.xlsx only) IS preserved!
            manual = [
                dict(path=str(err_xlsx), enabled=True),
                dict(path=str(comp_xlsx), enabled=False),
                dict(path=str(comp_extra_xlsx), enabled=True),
                dict(path=str(comp_csv), enabled=False),
            ]
            deduped_manual, dis_manual = deduplicate_supplement_entries(manual)
            self.assertEqual(dis_manual, [])
            self.assertEqual([Path(e['path']).name for e in deduped_manual if e['enabled']],
                             ['SH22_ERROR.xlsx', 'OtherOld_compensation.xlsx'])

            # Audit P2-5: duplicate entries pointing to the exact same path must NEVER disable the sole file!
            dup_same = [dict(path=str(err_xlsx), enabled=True), dict(path=str(comp_xlsx), enabled=True), dict(path=str(comp_xlsx), enabled=True)]
            deduped_same, dis_same = deduplicate_supplement_entries(dup_same)
            self.assertEqual(dis_same, [])
            self.assertTrue(all(e['enabled'] for e in deduped_same))

            # Direct task import with auto-selected enabled entries succeeds with ZERO duplicate-table error!
            enabled_paths = [item['path'] for item in loaded['files'] if item['enabled']]
            self.assertEqual(len(enabled_paths), 2)
            db = root / 'RealDataAnalyse' / 'Tasks' / 'supp_ok.sqlite'
            geom = dict(board_origin_um=[0.0, 0.0], board_bounds_um=[0.0, 0.0, 1400.0, 1000.0], centers_um=[[375.0, 475.0]])
            imp = import_files(enabled_paths, db, 1, 1, threading.Event(), geometry=geom, supplement=loaded['supplement'])
            self.assertEqual(imp['packages'], 1)

    def test_05_workbench_launch_defaults_to_task_run_tab(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window

        app = W.QApplication.instance() or W.QApplication([])

        # Normal launch (no Workbench env vars) -> tab 0 ("信息读取")
        clean_env = {k: '' for k in ('PLP_WF_WORKSPACE', 'PLP_WF_NODE_ID', 'PLP_WF_TOOL_KEY', 'PLP_WF_STARTUP_CONFIG', 'DIE_SHIFT_WORKBENCH')}
        with patch.dict(os.environ, clean_env, clear=False):
            w_normal = Window()
            try:
                self.assertEqual(w_normal.tabs.currentIndex(), 0)
                self.assertEqual(w_normal.tabs.tabText(w_normal.tabs.currentIndex()), '信息读取')
            finally:
                w_normal.close()
                app.processEvents()

        # Launched via DieShiftWorkbench (PLP_WF_TOOL_KEY / PLP_WF_WORKSPACE set) -> directly on "任务运行" tab!
        with patch.dict(os.environ, {'PLP_WF_WORKSPACE': '/tmp/wf', 'PLP_WF_TOOL_KEY': 'RealDataAnalyze'}, clear=False):
            w_wb = Window()
            try:
                self.assertIs(w_wb.tabs.currentWidget(), w_wb.task_tab)
                self.assertEqual(w_wb.tabs.tabText(w_wb.tabs.currentIndex()), '任务运行')
            finally:
                w_wb.close()
                app.processEvents()


if __name__ == '__main__':
    unittest.main()
