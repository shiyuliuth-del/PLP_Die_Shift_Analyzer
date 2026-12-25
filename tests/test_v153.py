"""V153 regression tests: DieShiftAnalyze auto-save on close and RealDataAnalyse Output ERROR Excel across all backends."""
from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import gdstk
from openpyxl import load_workbook

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from die_shift_studio.gui import MainWindow
from die_shift_studio.qt_compat import QtWidgets as W
from qt_shutdown import close_window

from RealDataAnalyse.excel import (
    ERROR_EXCEL_HEADERS,
    error_excel_path,
    export_error_excel,
    generate_example,
    import_files,
)
from RealDataAnalyse.gui import Window as RealDataWindow
from RealDataAnalyse.layer_runner import LayerRunner
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, dumps
from RealDataAnalyse.transport import BACKEND_DIE_SHIFT, BACKEND_DIE_WARP, BACKEND_LAYER
from test_realdata_stability import FakeService


def _wait_idle(app, window, timeout=15.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        app.processEvents()
        stage_busy = getattr(window.reconstruction_overlay, '_stage_worker', None) is not None
        busy = (window.worker is not None) or bool(window.preview_workers) or (window.motion_worker is not None) or stage_busy
        if not busy and window.preview_pending is None and not window.coverage_timer.isActive():
            time.sleep(0.01)
            app.processEvents()
            stage_busy = getattr(window.reconstruction_overlay, '_stage_worker', None) is not None
            busy = (window.worker is not None) or bool(window.preview_workers) or (window.motion_worker is not None) or stage_busy
            if not busy and window.preview_pending is None and not window.coverage_timer.isActive():
                return
        time.sleep(0.01)
    raise TimeoutError('MainWindow did not settle within timeout')


def _make_sample_gds(path: Path):
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    top.add(gdstk.rectangle((-500, -300), (500, 300), layer=1, datatype=0))
    top.add(gdstk.rectangle((-150, -150), (150, 150), layer=2, datatype=0))
    top.add(gdstk.regular_polygon((40, 0), 15, 24, layer=3, datatype=0))
    top.add(gdstk.regular_polygon((300, 0), 18, 24, layer=4, datatype=0))
    top.add(gdstk.rectangle((20, -25), (320, 25), layer=5, datatype=0))
    lib.write_gds(str(path))
    return path


def _make_project(folder: Path, name='demo'):
    proj_dir = folder / name
    proj_dir.mkdir(parents=True, exist_ok=True)
    gds = _make_sample_gds(proj_dir / f'{name}.gds')
    proj = proj_dir / f'{name}.dshift.json'
    payload = {
        'schema_version': 5,
        'gds_path': gds.name,
        'top_cell': 'TOP',
        'roles': {
            '1/0': '封装边框',
            '2/0': '芯片边框',
            '3/0': '运动过孔',
            '4/0': '固定过孔',
            '5/0': '固定RDL',
        },
        'parameters': {'line_width_um': 15.0, 'line_space_um': 15.0, 'annulus_um': 10.0},
        'settings': {'autosave_enabled': False},
    }
    proj.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    return proj, gds


class V153DieShiftCloseAutosaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def test_close_autosaves_unsaved_project_even_with_timer_autosave_off(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_project(root / 'Jobs', 'case_edit')
            win = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('unexpected modal warning')), \
                     patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win.load_project(proj)
                    _wait_idle(self.app, win)
                    self.assertFalse(win.view_settings.autosave_enabled)
                    self.assertEqual(win.project_path, proj.resolve())
                    # Modify parameter and layer compensation without clicking Save
                    win.fields['line_width_um'].setValue(22.5)
                    win.compensation_boxes['5/0'].setValue(3.25)
                    self.app.processEvents()
                    # File on disk still has old value before close
                    before = json.loads(proj.read_text(encoding='utf-8'))
                    self.assertEqual(before['parameters']['line_width_um'], 15.0)
            finally:
                close_window(self.app, win)

            after = json.loads(proj.read_text(encoding='utf-8'))
            self.assertEqual(after['parameters']['line_width_um'], 22.5)
            self.assertEqual(after['layer_compensation']['5/0'], 3.25)

    def test_close_skips_write_when_unchanged_or_unnamed_or_remote_locked(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) Opened project with zero edits -> must NOT rewrite on close
            proj, gds = _make_project(root / 'Jobs', 'clean_case')
            win1 = MainWindow(jobs_dir=root / 'Jobs')
            with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('unexpected modal')), \
                 patch.object(win1.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                win1.load_project(proj)
                _wait_idle(self.app, win1)
                with patch.object(win1, 'write_project', side_effect=AssertionError('should not write clean project')):
                    close_window(self.app, win1)

            # 2) Raw unnamed GDS edited -> must NOT popup or create any project JSON on close
            win2 = MainWindow(jobs_dir=root / 'Jobs2')
            with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('unexpected modal')), \
                 patch.object(W.QInputDialog, 'getText', side_effect=AssertionError('must not prompt on close')), \
                 patch.object(win2.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                win2.load_gds(str(gds))
                _wait_idle(self.app, win2)
                win2.fields['line_width_um'].setValue(30.0)
                close_window(self.app, win2)
            self.assertFalse(list((root / 'Jobs2').glob('*/*.json')))

            # 3) remote_locked (measured-output IPC mode) -> must NOT overwrite project on close
            win3 = MainWindow(jobs_dir=root / 'Jobs')
            with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('unexpected modal')), \
                 patch.object(win3.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                win3.remote_locked = True
                win3.load_project(proj)
                _wait_idle(self.app, win3)
                win3.fields['line_width_um'].setValue(44.0)
                with patch.object(win3, 'write_project', side_effect=AssertionError('must not autosave in remote_locked')):
                    close_window(self.app, win3)
            self.assertEqual(json.loads(proj.read_text(encoding='utf-8'))['parameters']['line_width_um'], 15.0)

    def test_close_saves_unsaved_evaluation_results_and_handles_missing_or_locked_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_project(root / 'Jobs', 'eval_case')
            win = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('unexpected modal')), \
                     patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win.load_project(proj)
                    _wait_idle(self.app, win)
                    win.run_evaluation()
                    _wait_idle(self.app, win)
                    self.assertIsNotNone(win.result)
                    self.assertNotIn('saved_results', json.loads(proj.read_text(encoding='utf-8')))
            finally:
                close_window(self.app, win)

            saved_data = json.loads(proj.read_text(encoding='utf-8'))
            self.assertIn('saved_results', saved_data)
            self.assertIsNotNone(saved_data['saved_results'])

            # Missing file on disk or PermissionError during write must NOT break close
            proj2, _ = _make_project(root / 'Jobs', 'deleted_case')
            win2 = MainWindow(jobs_dir=root / 'Jobs')
            with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('unexpected modal')), \
                 patch.object(win2.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                win2.load_project(proj2)
                _wait_idle(self.app, win2)
                win2.fields['line_width_um'].setValue(19.0)
                proj2.unlink()
                close_window(self.app, win2)
            self.assertFalse(proj2.exists())

            proj3, _ = _make_project(root / 'Jobs', 'locked_case')
            win3 = MainWindow(jobs_dir=root / 'Jobs')
            with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('unexpected modal')), \
                 patch.object(win3.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                win3.load_project(proj3)
                _wait_idle(self.app, win3)
                win3.fields['line_width_um'].setValue(19.0)
                with patch.object(win3, 'write_project', side_effect=PermissionError('locked')):
                    close_window(self.app, win3)

    def test_audit_fixes_measured_shutdown_area_changed_pending_yield_and_dangling_sidecar(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # P0-1: MeasuredOutput app.shutdown / active shutdown must never overwrite project JSON on close
            proj_ipc, _ = _make_project(root / 'Jobs', 'ipc_case')
            orig_bytes = proj_ipc.read_bytes()
            win_ipc = MainWindow(jobs_dir=root / 'Jobs')
            with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('unexpected modal')), \
                 patch.object(win_ipc.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                win_ipc.load_project(proj_ipc)
                _wait_idle(self.app, win_ipc)
                # Simulate measured shutdown where remote_locked was cleared during stopping
                win_ipc._close_skip_autosave = True
                win_ipc.fields['line_width_um'].setValue(99.0)
                with patch.object(win_ipc, 'write_project', side_effect=AssertionError('IPC shutdown must not autosave')):
                    close_window(self.app, win_ipc)
            self.assertEqual(proj_ipc.read_bytes(), orig_bytes)

            # P1-3: Editing minimum_area_um2 (area_changed -> load_gds(preserve_autosave=True)) auto-saves on close
            proj_area, _ = _make_project(root / 'Jobs', 'area_case')
            win_area = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('unexpected modal')), \
                     patch.object(win_area.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win_area.load_project(proj_area)
                    _wait_idle(self.app, win_area)
                    win_area.fields['minimum_area_um2'].setValue(2.5)
                    win_area.area_changed()
                    _wait_idle(self.app, win_area)
            finally:
                close_window(self.app, win_area)
            self.assertEqual(json.loads(proj_area.read_text(encoding='utf-8'))['parameters']['minimum_area_um2'], 2.5)

            # P0-2 + P2-11: Pending yield timer preserves existing saved_results (no clobber to None),
            # while a missing .dsresults sidecar file triggers re-saving complete results on close.
            proj_res, _ = _make_project(root / 'Jobs', 'res_case')
            win_res = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('unexpected modal')), \
                     patch.object(win_res.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win_res.load_project(proj_res)
                    _wait_idle(self.app, win_res)
                    win_res.run_evaluation()
                    _wait_idle(self.app, win_res)
                    win_res.write_project(proj_res)
                    saved_meta = json.loads(proj_res.read_text(encoding='utf-8'))['saved_results']
                    self.assertIsInstance(saved_meta, dict)
                    sidecar = proj_res.parent / saved_meta['path']
                    self.assertTrue(sidecar.is_file())
                    # Delete the sidecar file to create a dangling pointer -> close must re-save results!
                    sidecar.unlink()
            finally:
                close_window(self.app, win_res)
            resaved_meta = json.loads(proj_res.read_text(encoding='utf-8'))['saved_results']
            self.assertTrue((proj_res.parent / resaved_meta['path']).is_file())

            # P0-2: With width_yield.pending set, closing with settings change preserves matching saved_results instead of writing None
            win_pend = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('unexpected modal')), \
                     patch.object(win_pend.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win_pend.load_project(proj_res)
                    _wait_idle(self.app, win_pend)
                    win_pend.width_yield.pending = ('fake-pending',)
                    win_pend.setting_fields['autosave_interval_minutes'].setValue(7)
            finally:
                close_window(self.app, win_pend)
            kept = json.loads(proj_res.read_text(encoding='utf-8'))
            self.assertEqual(kept['settings']['autosave_interval_minutes'], 7)
            self.assertIsInstance(kept.get('saved_results'), dict)


class _MixedIssueService(FakeService):
    def __init__(self, root, *, backend=BACKEND_DIE_SHIFT, issue_cells=()):
        super().__init__(root)
        self._backend = backend
        self._issue_cells = set(issue_cells)

    def request(self, command, args=None, **kwargs):
        if command == 'session.prepare':
            return dict(status='completed', result={'ready': True})
        if command == 'task.issues':
            return dict(status='completed', result={'items': [], 'total': 0})
        reply = super().request(command, args, **kwargs)
        if command == 'info':
            reply['result']['backend'] = self._backend
        elif command == 'batch.submit' and args['cell'] in self._issue_cells:
            self.tasks[reply['task_id']].update(
                drc_count=2,
                connection_failure_count=1,
                error_rectangles=3,
                error2_rectangles=1,
                failed_packages=1,
                partial_output=True,
                omitted_region_count=1,
                failure_layer=dict(name='FAIL', layer=65534, datatype=0),
            )
        elif command == 'batch.end':
            hits = sum(1 for c in self.rows if c in self._issue_cells)
            if hits:
                self.tasks[reply['task_id']].update(
                    error_rectangles=3 * hits,
                    error2_rectangles=hits,
                    failed_packages=hits,
                    error_packages=hits,
                    error2_layer=dict(name='ERROR2', layer=65533, datatype=0),
                    failure_layer=dict(name='FAIL', layer=65534, datatype=0),
                )
        return reply


def _read_xlsx_rows(path: Path):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = book.active
        rows = [tuple(r) for r in sheet.iter_rows(values_only=True)]
        return sheet.title, rows
    finally:
        book.close()


class V153RealDataErrorExcelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def test_dieshift_and_diewarp_backends_export_error_excel_and_match_gui_table(self):
        for backend in (BACKEND_DIE_SHIFT, BACKEND_DIE_WARP):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                (root / 'case.json').write_text('{}', encoding='utf-8')
                paths = generate_example(root, count=4, die_count=2)
                db = root / 'run.sqlite'
                import_files(paths, db, 2, 2, threading.Event())
                # 1) With ERROR rows (Package 2 and Package 4)
                service = _MixedIssueService(root, backend=backend, issue_cells=('Package_000000002', 'Package_000000004'))
                out = root / 'Output' / f'{backend}.oas'
                res = Runner(db, root / 'ipc.json', root / 'case.json', out, transport=service, backend=backend).run()
                xlsx = error_excel_path(out)
                self.assertEqual(res['error_excel'], '')
                self.assertFalse(xlsx.exists())
                self.assertTrue(Path(res['yield_excel']).is_file())
                # Direct helper export_error_excel remains available and matches GUI '筛选ERROR' table row-for-row.
                written, err_cnt = export_error_excel(db, out)
                self.assertEqual(written, xlsx)
                self.assertEqual(err_cnt, 2)
                self.assertTrue(xlsx.is_file())
                title, rows = _read_xlsx_rows(xlsx)
                self.assertEqual(title, 'ERROR')
                self.assertEqual(rows[0], ERROR_EXCEL_HEADERS)
                self.assertEqual(len(rows), 3)  # header + 2 ERROR rows
                self.assertEqual([r[0] for r in rows[1:]], [2, 4])
                self.assertEqual([r[3] for r in rows[1:]], ['Package_000000002', 'Package_000000004'])
                self.assertTrue(all(r[5] == '已输出（含问题）' for r in rows[1:]))
                self.assertTrue(all('DRC 2项' in r[6] and '连接失败 1项' in r[6] for r in rows[1:]))

                # Verify 100% row-for-row match with RealDataAnalyse GUI '筛选ERROR' table
                win = RealDataWindow()
                try:
                    win.database.setText(str(db))
                    win.filter_error.setChecked(True)
                    win.refresh()
                    self.assertEqual(win.table.rowCount(), 2)
                    for row_idx in range(2):
                        gui_vals = tuple(win.table.item(row_idx, col).text() for col in range(6))
                        self.assertEqual(rows[row_idx + 1][1:], gui_vals)
                finally:
                    win.close()
                    self.app.processEvents()

                # 2) With 0 ERROR rows -> runner does not emit *_ERROR.xlsx; direct helper writes valid empty Excel
                db_clean = root / 'clean.sqlite'
                import_files(paths, db_clean, 2, 2, threading.Event())
                service_clean = _MixedIssueService(root, backend=backend, issue_cells=())
                out_clean = root / 'OutputClean' / f'{backend}_clean.oas'
                res_clean = Runner(db_clean, root / 'ipc.json', root / 'case.json', out_clean, transport=service_clean, backend=backend).run()
                xlsx_clean = error_excel_path(out_clean)
                self.assertEqual(res_clean['error_excel'], '')
                self.assertFalse(xlsx_clean.exists())
                self.assertTrue(Path(res_clean['yield_excel']).is_file())
                written_clean, clean_cnt = export_error_excel(db_clean, out_clean)
                self.assertEqual(written_clean, xlsx_clean)
                self.assertEqual(clean_cnt, 0)
                self.assertTrue(xlsx_clean.is_file())
                _, clean_rows = _read_xlsx_rows(xlsx_clean)
                self.assertEqual(clean_rows, [ERROR_EXCEL_HEADERS])

    def test_layer_compensation_backend_exports_error_excel_both_nonempty_and_empty(self):
        for has_fail in (True, False):
            with self.subTest(has_fail=has_fail), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                task = root / 'layer.sqlite'
                out = root / 'Output' / 'layer_panel.oas'
                project = root / 'project.json'
                project.write_text('{}', encoding='utf-8')
                with closing(Ledger(task)) as ledger:
                    ledger.set('die_count', 2)
                    ledger.set('count', 2)
                    for seq in (1, 2):
                        payload = dict(cell=f'Package_{seq:09d}', position_um=[seq * 1000.0, 200.0],
                                       dies=[dict(die=1, dx_um=1.5, dy_um=-0.5, angle_deg=0.1),
                                             dict(die=2, dx_um=-1.0, dy_um=0.5, angle_deg=-0.05)])
                        ledger.db.execute('insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                                          (seq, f'PKG_{seq}', payload['cell'], json.dumps(payload)))
                    ledger.db.commit()

                class _FakeLayerService:
                    def __init__(self):
                        self.endpoint = root / 'layer_ep.json'
                        self.tasks = {}
                        self.directory = None
                        self.filename = None

                    def request(self, cmd, args=None, **kw):
                        if cmd == 'output.configure':
                            self.directory = Path(args['output_directory'])
                            return dict(result={})
                        if cmd == 'batch.begin':
                            self.filename = args['filename']
                            return dict(result=dict(batch_id='b1', queue_limit=2, threads=1,
                                                    output_mode='per_layer_cells', segmented_output=False))
                        if cmd == 'batch.submit':
                            tid = args['cell']
                            bad = has_fail and args['cell'].endswith('002')
                            self.tasks[tid] = dict(
                                cell=args['cell'], output_mode='per_layer_cells',
                                feasible=not bad, retained_failed_geometry=bad,
                                bad_ports=2 if bad else 0, bad_edges=1 if bad else 0,
                                min_actual_um=0.0 if bad else 5.2, min_edge_um=0.0 if bad else 6.1,
                                failed_packages=1 if bad else 0, error_rectangles=3 if bad else 0,
                                error2_rectangles=1 if bad else 0, poses={}, issues=[], edge_issues=[],
                            )
                            return dict(task_id=tid)
                        if cmd == 'batch.end':
                            stage = self.directory / self.filename
                            report = self.directory / 'compensation.csv'
                            stage.write_bytes(b'layer-oas')
                            report.write_text('cell,status\n', encoding='utf-8')
                            self.tasks['end'] = dict(
                                path=str(stage), compensation_report=str(report),
                                cells=2, failed_packages=1 if has_fail else 0, segmented_output=False,
                            )
                            return dict(task_id='end')
                        return dict(result={})

                    def wait_task(self, tid, stop, timeout=0):
                        return self.tasks[tid]

                info = dict(capabilities=dict(native_layer_cells=True), die_count=2,
                            session_identity='test', source=str(root / 'source.gds'))
                with patch('RealDataAnalyse.layer_runner.connect', return_value=(_FakeLayerService(), info, False)):
                    runner = Runner(str(task), 'unused', str(project), str(out), 1, backend=BACKEND_LAYER)
                    self.assertIsInstance(runner, LayerRunner)
                    result = runner.run()
                xlsx = error_excel_path(out)
                self.assertEqual(result['error_excel'], '')
                self.assertFalse(xlsx.exists())
                self.assertTrue(Path(result['yield_excel']).is_file())
                written, _ = export_error_excel(task, out)
                self.assertEqual(written, xlsx)
                self.assertTrue(xlsx.is_file())
                _, rows = _read_xlsx_rows(xlsx)
                self.assertEqual(rows[0], ERROR_EXCEL_HEADERS)
                if has_fail:
                    self.assertEqual(len(rows), 2)
                    self.assertEqual(rows[1][0], 2)
                    self.assertEqual(rows[1][1], 'PKG_2')
                    self.assertEqual(rows[1][5], '已输出（未达标候选）')
                    self.assertIn('孔口未达标 2 处', rows[1][6])
                else:
                    self.assertEqual(len(rows), 1)

    def test_rigid_runner_backend_exports_error_excel(self):
        from RealDataAnalyse import rigid_backend as rb
        from RealDataAnalyse.measurements import nominal_geometry
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            proj = root / 'rigid.dshift.json'
            proj.write_text('{}', encoding='utf-8')
            src = root / 'stack.gds'
            lib = gdstk.Library()
            cell = lib.new_cell('STACK')
            cell.add(gdstk.rectangle((0, 0), (1400, 1000), layer=5),
                     gdstk.rectangle((100, 100), (650, 850), layer=6),
                     gdstk.rectangle((750, 100), (1250, 800), layer=6))
            for i in range(4):
                x = 250 + 600 * (i // 2); y = 250 + 150 * (i % 2)
                cell.add(gdstk.ellipse((x, y), 8, layer=3), gdstk.rectangle((x - 30, y - 30), (x + 30, y + 30), layer=1))
            for i in range(4):
                x = 250 + 600 * (i // 2); y = 600 + 100 * (i % 2)
                cell.add(gdstk.ellipse((x, y), 8, layer=4))
                for layer in (1, 2):
                    cell.add(gdstk.rectangle((x - 30, y - 30), (x + 30, y + 30), layer=layer))
            lib.write_gds(src)
            cfg = rb.config_path(proj)
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(json.dumps(dict(
                schema=1, source=src.name, package_layer=[5, 0], die_layer=[6, 0],
                v0_layer=[3, 0], rdl_layers={'RDL1': [1, 0], 'UBM': [2, 0]}, via_layers={'V1:2': [4, 0]},
            )), encoding='utf-8')

            task = root / 'rigid.sqlite'
            out = root / 'Output' / 'rigid_panel.oas'
            with closing(Ledger(task)) as ledger:
                ledger.set('die_count', 2)
                ledger.set('nominal_geometry', nominal_geometry(rb.project_info(proj)))
                for seq, offset in enumerate((0.0, 250.0), 1):
                    payload = dict(cell=f'Package_{seq:09d}', position_um=[seq * 2000.0, 0.0],
                                   dies=[dict(die=i, dx_um=offset, dy_um=0.0, angle_deg=0.0) for i in (1, 2)])
                    ledger.db.execute('insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                                      (seq, f'RPKG_{seq}', payload['cell'], json.dumps(payload)))
                ledger.db.commit()
            res = rb.RigidRunner(task, proj, out, workers=1).run()
            xlsx = error_excel_path(out)
            self.assertEqual(res['error_excel'], '')
            self.assertFalse(xlsx.exists())
            self.assertTrue(Path(res['yield_excel']).is_file())
            written, _ = export_error_excel(task, out)
            self.assertEqual(written, xlsx)
            self.assertTrue(xlsx.is_file())
            _, rows = _read_xlsx_rows(xlsx)
            self.assertEqual(rows[0], ERROR_EXCEL_HEADERS)
            # Package 1 (0 um offset) passes; Package 2 (250 um huge offset) fails -> exactly 1 ERROR row
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1][0], 2)
            self.assertEqual(rows[1][1], 'RPKG_2')
            self.assertIn('FAIL', rows[1][5])

    def test_export_error_excel_handles_over_200_rows_illegal_chars_and_locked_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            db = root / 'large.sqlite'
            out = root / 'Output' / 'panel.oas'
            with closing(Ledger(db)) as ledger:
                ledger.set('count', 260)
                ledger.set('die_names', ['Main', 'Sub'])
                rows_to_insert = []
                for seq in range(1, 261):
                    is_err = seq <= 230
                    pkg = f'PKG\x00_{seq:04d}' if seq == 1 else f'PKG_{seq:04d}'
                    payload = dict(cell=f'Package_{seq:09d}', position_um=[float(seq), -2.5],
                                   dies=[dict(die=1, dx_um=1.0, dy_um=2.0, angle_deg=0.05)])
                    rec = dict(drc_count=1 if is_err else 0, connection_failure_count=0,
                               error_rectangles=1 if is_err else 0, error2_rectangles=0, failed_packages=0)
                    state = 'committed_with_issues' if is_err else 'committed'
                    rows_to_insert.append((seq, pkg, payload['cell'], state, dumps(rec), dumps(payload)))
                with ledger.db:
                    ledger.db.executemany(
                        'insert into packages(seq,package,cell,state,result,payload) values(?,?,?,?,?,?)',
                        rows_to_insert,
                    )

            # All 230 ERROR rows exported (not truncated at GUI 200-row page size), illegal \x00 sanitized
            written, count = export_error_excel(db, out)
            self.assertEqual(written, error_excel_path(out))
            self.assertEqual(count, 230)
            _, rows = _read_xlsx_rows(written)
            self.assertEqual(len(rows), 231)
            self.assertEqual(rows[1][1], 'PKG_0001')
            self.assertEqual(rows[-1][0], 230)

            # Locked primary target falls back to timestamped filename cleanly without raising
            import RealDataAnalyse.storage as storage_mod
            real_replace = storage_mod.atomic_replace
            calls = []
            def flaky_replace(src, dst, *args, **kwargs):
                calls.append(Path(dst).name)
                if Path(dst) == error_excel_path(out):
                    raise PermissionError('Excel has file open')
                return real_replace(src, dst, *args, **kwargs)
            warnings = []
            with patch.object(storage_mod, 'atomic_replace', side_effect=flaky_replace):
                fallback, count2 = export_error_excel(db, out, log=lambda m, lvl='INFO': warnings.append((lvl, m)))
            self.assertEqual(count2, 230)
            self.assertTrue(fallback.is_file())
            self.assertNotEqual(fallback, error_excel_path(out))
            self.assertTrue(any(lvl == 'WARNING' for lvl, _ in warnings))

    def test_audit_fixes_formula_safety_malformed_rows_and_sealing_state(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            db = root / 'edge.sqlite'
            out = root / 'Output' / 'edge.oas'
            with closing(Ledger(db)) as ledger:
                ledger.set('count', 3)
                ledger.set('layer_compensation', {'settings': None})
                rows_in = [
                    # Formula-like package ID + null dies + sealing_with_issues
                    (1, '=SUM(1,2)', 'Package_000000001', 'sealing_with_issues',
                     dumps(dict(drc_count=1, connection_failure_count=0, error_rectangles=1, error2_rectangles=0, failed_packages=0)),
                     dumps(dict(cell='Package_000000001', position_um=[10.0, 20.0], dies=None))),
                    # Layer receipt with null poses/issues and missing min_actual_um
                    (2, '+CMD', 'Package_000000002', 'committed_with_issues',
                     dumps(dict(feasible=True, bad_ports=0, bad_edges=0, failed_packages=1, poses=None, issues=None, edge_issues=None)),
                     dumps(dict(cell='Package_000000002', position_um='bad', dies=[{'die': 1}]))),
                ]
                with ledger.db:
                    ledger.db.executemany(
                        'insert into packages(seq,package,cell,state,result,payload) values(?,?,?,?,?,?)',
                        rows_in,
                    )
            written, count = export_error_excel(db, out)
            self.assertEqual(count, 2)
            book = load_workbook(written, data_only=False)
            try:
                ws = book.active
                self.assertEqual(ws['B2'].value, '=SUM(1,2)')
                self.assertEqual(ws['B2'].data_type, 's')
                self.assertEqual(ws['F2'].value, '封存中（含问题）')
                self.assertEqual(ws['B3'].value, '+CMD')
                self.assertEqual(ws['B3'].data_type, 's')
            finally:
                book.close()


if __name__ == '__main__':
    unittest.main()
