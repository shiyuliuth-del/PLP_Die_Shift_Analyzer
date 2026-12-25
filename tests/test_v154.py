"""V154 tests: Scheme 1/2/3 backend names, Supplement Mode, Scheme 2->3 rigid_base IPC, multi-template merge, and omit_error_packages."""
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import gdstk
import numpy as np
from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from RealDataAnalyse.backend_template import merge_templates_into_oas
from RealDataAnalyse.excel import ERROR_EXCEL_HEADERS, error_excel_path, export_error_excel, import_files
from RealDataAnalyse.layer_runner import LayerRunner, _csv_cell_value, compensation_excel_path
from RealDataAnalyse.projects import discover_templates, load_folder, reload_folder_files, save_folder
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, dumps
from RealDataAnalyse.supplement import (
    build_supplement_packages,
    classify_supplement_table,
    compose_inv_rigid,
    compute_scheme2_rigid_base,
    parse_compensation_report,
    parse_dies_text,
    parse_error_excel,
)
from RealDataAnalyse.transport import (
    BACKEND_DIE_SHIFT,
    BACKEND_DIE_WARP,
    BACKEND_DISPLAY_NAMES,
    BACKEND_DISPLAY_ORDER,
    BACKEND_LAYER,
    backend_display_name,
    match_backend_name,
    normalize_backend,
)


def _apply_rigid(pt, pivot, dx, dy, deg):
    th = math.radians(deg)
    c, s = math.cos(th), math.sin(th)
    x = pt[0] - pivot[0]
    y = pt[1] - pivot[1]
    return (pivot[0] + dx + c * x - s * y, pivot[1] + dy + s * x + c * y)


def _write_panel_oas(path, pkg_specs, *, unit=1e-6, include_common=True, include_template_cell=False, extra_layer=1):
    """Create a synthetic hierarchical panel OAS with named Package_* cells."""
    lib = gdstk.Library(unit=unit, precision=unit * 1e-3)
    top = lib.new_cell('TopCell')
    common = None
    if include_common:
        common = lib.new_cell('G_COMMON')
        common.add(gdstk.rectangle((0, 0), (10, 10), layer=50))
    if include_template_cell:
        tpl = lib.new_cell('G_TEMPLATE')
        tpl.add(gdstk.rectangle((-50, -50), (-10, -10), layer=99))
        top.add(gdstk.Reference(tpl))
    for cell_name, origin, layer in pkg_specs:
        c = lib.new_cell(cell_name)
        c.add(gdstk.rectangle((0, 0), (100, 100), layer=layer or extra_layer))
        if common is not None:
            c.add(gdstk.Reference(common))
        top.add(gdstk.Reference(c, origin=origin))
    lib.write_oas(str(path), compression_level=0, validation=None)


def _write_scheme2_comp_xlsx(path, rows):
    book = Workbook()
    ws = book.active
    ws.title = 'compensation'
    header = [
        'cell', 'panel_x_um', 'panel_y_um',
        'die1_initial_dx_um', 'die1_initial_dy_um', 'die1_initial_dtheta_deg',
        'die2_initial_dx_um', 'die2_initial_dy_um', 'die2_initial_dtheta_deg',
        'status', 'body', 'dx_um', 'dy_um', 'rotation_deg_input_convention', 'disabled',
        'bad_ports', 'bad_edges', 'min_actual_um', 'min_edge_um', 'reason',
    ]
    ws.append(header)
    for r in rows:
        ws.append(r)
    book.save(path)
    book.close()


class _MockBatchBackend:
    """In-memory Protocol 1 backend supporting DieShiftAnalyze and DieWarpStudio (with optional rigid_base)."""

    def __init__(self, root, backend, *, capabilities=None, fail_cells=(), error_cells=(), board_bounds=(0.0, 0.0, 1400.0, 1000.0)):
        self.root = Path(root)
        self.endpoint = self.root / f'ep-{backend}.json'
        self.backend = backend
        self.capabilities = dict(capabilities or {})
        self.fail_cells = set(fail_cells)
        self.error_cells = set(error_cells)
        self.board_bounds = list(board_bounds)
        self.begin_requests = []
        self.submit_requests = []
        self.output_dir = None
        self.batch_state = None
        self.tasks = {}

    def alive(self):
        return True

    def request(self, command, args=None, request_id=None, stop=None, retries=5):
        args = dict(args or {})
        if command == 'info':
            return dict(status='completed', result=dict(
                backend=self.backend,
                ready=True,
                running=False,
                batch=self.batch_state['batch_id'] if self.batch_state else None,
                batch_owner=self.batch_state['client_id'] if self.batch_state else '',
                project=str(self.root / 'demo.dshift.json'),
                source=str(self.root / 'demo.gds'),
                top_cell='TOP',
                die_count=2,
                board_bounds_um=self.board_bounds,
                dies=[
                    dict(die=1, center_um=[375.0, 475.0], bounds_um=[100.0, 100.0, 650.0, 850.0]),
                    dict(die=2, center_um=[1000.0, 450.0], bounds_um=[750.0, 100.0, 1250.0, 800.0]),
                ],
                session_identity='mock-sess-v154',
                instance_id='mock-inst-v154',
                capabilities=self.capabilities,
            ))
        if command == 'output.configure':
            self.output_dir = Path(args['output_directory'])
            self.output_dir.mkdir(parents=True, exist_ok=True)
            return dict(status='completed', result=dict(output_directory=str(self.output_dir)))
        if command == 'session.prepare':
            return dict(status='completed', result=dict(ready=True))
        if command == 'batch.begin':
            self.begin_requests.append(args)
            bid = f'batch-{len(self.begin_requests)}'
            self.batch_state = dict(
                batch_id=bid,
                client_id=args.get('client_id', ''),
                filename=args['filename'],
                create_cells=args.get('create_cells', True),
                compress_output=args.get('compress_output'),
                nominal_bypass=bool(args.get('nominal_bypass', False)),
                allow_drc_skip=bool(args.get('allow_drc_skip', False)),
                template_sha256=args.get('template_sha256'),
                pkgs=[],
                failed=0,
                nominal=0,
                error_rects=0,
            )
            res = dict(
                batch_id=bid,
                threads=1,
                workers=1,
                queue_limit=4,
                create_cells=self.batch_state['create_cells'],
                compress_output=self.batch_state['compress_output'],
                nominal_bypass=self.batch_state['nominal_bypass'],
                allow_drc_skip=self.batch_state['allow_drc_skip'],
                output_policy=args.get('output_policy', 'omit_failed_regions'),
                error_layer=dict(name='ERROR', layer=901, datatype=0),
                error2_layer=dict(name='ERROR2', layer=902, datatype=0),
                failure_layer=dict(name='FAIL', layer=900, datatype=0),
            )
            if args.get('template_sha256'):
                res['template_sha256'] = args['template_sha256']
            return dict(status='completed', result=res)
        if command == 'batch.submit':
            self.submit_requests.append(args)
            cell = args['cell']
            pos = tuple(args['position_um'])
            use_nom = bool(args.get('use_nominal', False))
            is_fail = (cell in self.fail_cells) and not use_nom
            is_err = (cell in self.error_cells or is_fail) and not use_nom
            self.batch_state['pkgs'].append((cell, pos, 20 if not is_err else 25))
            if is_fail:
                self.batch_state['failed'] += 1
            if use_nom:
                self.batch_state['nominal'] += 1
            if is_err:
                self.batch_state['error_rects'] += 1
            tid = f't-{len(self.submit_requests)}'
            self.tasks[tid] = dict(
                cell=cell,
                use_nominal=use_nom,
                skip_drc=bool(args.get('skip_drc', False)),
                fixed_rdl_drc_checked=not use_nom,
                drc_passed=None if use_nom else (not is_err),
                drc_count=1 if is_err else 0,
                connection_failure_count=1 if is_fail else 0,
                error_rectangles=1 if is_err else 0,
                error2_rectangles=1 if is_fail else 0,
                failed_packages=1 if is_fail else 0,
                partial_output=bool(is_fail),
                omitted_region_count=1 if is_fail else 0,
                error_layer=dict(name='ERROR', layer=901, datatype=0),
                error2_layer=dict(name='ERROR2', layer=902, datatype=0),
                failure_layer=dict(name='FAIL', layer=900, datatype=0),
                die_issue_summary=dict(drc=[1] if is_err else [], failed=[1] if is_fail else [], unknown_drc=False, unknown_failed=False),
            )
            return dict(status='accepted', task_id=tid)
        if command == 'batch.end':
            bs = self.batch_state
            stage = self.output_dir / bs['filename']
            if bs['create_cells']:
                _write_panel_oas(stage, bs['pkgs'], include_common=True)
            else:
                lib = gdstk.Library(unit=1e-6, precision=1e-9)
                top = lib.new_cell('TopCell')
                for _, (ox, oy), layer in bs['pkgs']:
                    top.add(gdstk.rectangle((ox, oy), (ox + 100, oy + 100), layer=layer))
                lib.write_oas(str(stage), compression_level=0, validation=None)
            tid = f'end-{bs["batch_id"]}'
            res = dict(
                path=str(stage),
                bytes=stage.stat().st_size,
                cells=len(bs['pkgs']),
                nominal_packages=bs['nominal'],
                failed_packages=bs['failed'],
                error_packages=bs['error_rects'],
                error_rectangles=bs['error_rects'],
                error2_rectangles=bs['failed'],
                create_cells=bs['create_cells'],
                compress_output=bs['compress_output'],
                error_layer=dict(name='ERROR', layer=901, datatype=0),
                error2_layer=dict(name='ERROR2', layer=902, datatype=0),
                failure_layer=dict(name='FAIL', layer=900, datatype=0),
            )
            if bs['template_sha256']:
                res['template_sha256'] = bs['template_sha256']
            self.tasks[tid] = res
            self.batch_state = None
            return dict(status='accepted', task_id=tid)
        if command == 'compute.cancel':
            self.batch_state = None
            return dict(status='completed', result=dict(cancelled=True))
        return dict(status='completed', result={})

    def wait_task(self, task_id, stop, timeout=0, progress=None, *, batch_poll=False):
        return self.tasks[task_id]


class V154Tests(unittest.TestCase):
    def test_backend_display_names_aliases_and_gui_widgets(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window, _match_backend_name

        self.assertEqual(backend_display_name(BACKEND_DIE_SHIFT), '[方案一]DieShiftAnalyze')
        self.assertEqual(backend_display_name(BACKEND_LAYER), '[方案二]DieShiftMethod')
        self.assertEqual(backend_display_name(BACKEND_DIE_WARP), '[方案三]DieWarpStudio')
        self.assertEqual(BACKEND_DISPLAY_ORDER, (BACKEND_DIE_SHIFT, BACKEND_LAYER, BACKEND_DIE_WARP))

        for raw, expected in (
            ('[方案一]DieShiftAnalyze', BACKEND_DIE_SHIFT),
            ('DieShiftAnalyze', BACKEND_DIE_SHIFT),
            ('[方案二]DieShiftMethod', BACKEND_LAYER),
            ('LayerCompensation', BACKEND_LAYER),
            ('DieShiftMethod', BACKEND_LAYER),
            ('[方案三]DieWarpStudio', BACKEND_DIE_WARP),
            ('DieWarpStudio', BACKEND_DIE_WARP),
        ):
            self.assertEqual(normalize_backend(raw), expected)
            self.assertEqual(match_backend_name(raw), expected)
            self.assertEqual(_match_backend_name(raw), expected)

        app = W.QApplication.instance() or W.QApplication([])
        w = Window()
        try:
            items = [w.backend_combo.itemText(i) for i in range(w.backend_combo.count())]
            self.assertEqual(items, ['[方案一]DieShiftAnalyze', '[方案二]DieShiftMethod', '[方案三]DieWarpStudio'])

            # Legacy canonical ID setCurrentText still works transparently!
            w.backend_combo.setCurrentText('LayerCompensation')
            self.assertEqual(w.current_backend(), BACKEND_LAYER)
            self.assertEqual(w.backend_combo.currentText(), '[方案二]DieShiftMethod')

            w.backend_combo.setCurrentText('[方案三]DieWarpStudio')
            self.assertEqual(w.current_backend(), BACKEND_DIE_WARP)

            # New checkbox: "不输出失效封装", default unchecked
            self.assertEqual(w.omit_error_packages.text(), '不输出失效封装')
            self.assertFalse(w.omit_error_packages.isChecked())
            self.assertFalse(w.controls()['omit_error_packages'])
            w.omit_error_packages.setChecked(True)
            self.assertTrue(w.controls()['omit_error_packages'])
        finally:
            w.close()
            app.processEvents()

    def test_multi_template_discovery_and_hierarchical_merge_zero_collisions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / 'demo.gds').write_bytes(b'\x00')
            (root / 'demo.dshift.json').write_text(json.dumps(dict(gds_path='demo.gds', parameters={})), encoding='utf-8')
            tpl_dir = root / 'RealDataAnalyse' / 'Template'
            tpl_dir.mkdir(parents=True)

            # Template 1: GDS mark with direct polygons & labels
            t1 = tpl_dir / '01_Mark.gds'
            g1 = gdstk.Library(unit=1e-6, precision=1e-9)
            c1 = g1.new_cell('MARK_TOP')
            c1.add(gdstk.rectangle((0, 0), (20, 20), layer=80))
            c1.add(gdstk.Label('FID1', (10, 10), layer=80))
            g1.write_gds(str(t1))

            # Template 2: OAS with colliding G_COMMON and G_TEMPLATE cell names
            t2 = tpl_dir / '02_Overlay.oas'
            _write_panel_oas(t2, [('Overlay_Cell', (500.0, 500.0), 81)], include_common=True, include_template_cell=True)

            # Template 3: Prior panel OAS with 4 packages (2 good, 2 failed)
            t3 = tpl_dir / '03_PriorPanel.oas'
            _write_panel_oas(
                t3,
                [
                    ('Package_000000001', (0.0, 0.0), 10),
                    ('Package_000000002', (2000.0, 0.0), 11),
                    ('Package_000000003', (4000.0, 0.0), 10),
                    ('Package_000000004', (6000.0, 0.0), 11),
                ],
                include_common=True,
            )

            found = discover_templates(root)
            self.assertEqual(found, [t1, t2, t3])
            loaded = load_folder(root)
            self.assertEqual(loaded['templates'], [str(t1), str(t2), str(t3)])
            self.assertEqual(loaded['template'], f'{t1}; {t2}; {t3}')
            save_folder(root, loaded['project'], loaded['files'], loaded['database'], loaded['output'],
                        loaded['profile'], loaded['controls'], template=loaded['template'])
            reloaded = load_folder(root)
            self.assertEqual(reloaded['templates'], [str(t1), str(t2), str(t3)])

            # Base OAS contains newly computed supplementary Package_2 & Package_4 on layer 20
            base_oas = root / 'base.oas'
            _write_panel_oas(
                base_oas,
                [('Package_000000002', (2000.0, 0.0), 20), ('Package_000000004', (6000.0, 0.0), 20)],
                include_common=True,
            )
            merged_oas = root / 'merged.oas'
            stats = merge_templates_into_oas(
                base_oas, [t1, t2, t3], merged_oas,
                replace_package_cells={'Package_000000002', 'Package_000000004'},
                level=3, compact=True,
            )
            self.assertEqual(stats['merged_templates'], 3)
            self.assertEqual(stats['replaced_packages'], 2)

            out = gdstk.read_oas(str(merged_oas))
            tops = out.top_level()
            self.assertEqual(len(tops), 1)
            top = tops[0]
            self.assertEqual(top.name, 'TopCell')
            ref_names = [r.cell_name for r in top.references]
            # Package 1 & 3 from PriorPanel, NEW Package 2 & 4 from base, Overlay_Cell, G_TEMPLATEs -> ZERO duplicate packages
            self.assertEqual(ref_names.count('Package_000000001'), 1)
            self.assertEqual(ref_names.count('Package_000000002'), 1)
            self.assertEqual(ref_names.count('Package_000000003'), 1)
            self.assertEqual(ref_names.count('Package_000000004'), 1)
            self.assertIn('Overlay_Cell', ref_names)
            # Verify Package_2 & Package_4 have ONLY new layer 20 (old layer 11 completely replaced!)
            for replaced_name in ('Package_000000002', 'Package_000000004'):
                cell = next(c for c in out.cells if c.name == replaced_name)
                layers = {p.layer for p in cell.get_polygons()}
                self.assertIn(20, layers)
                self.assertNotIn(11, layers)
            # Verify all 3 templates' geometry is present in merged output
            all_layers = {p.layer for p in top.get_polygons()}
            self.assertTrue({10, 20, 50, 80, 81, 99}.issubset(all_layers))
            self.assertIn('FID1', {lbl.text for lbl in top.get_labels()})

    def test_scheme2_rigid_base_math_exactness_and_disabled_handling(self):
        board_bounds = [0.0, 0.0, 1400.0, 1000.0]
        pivot = (700.0, 500.0)
        die_centers = [[375.0, 475.0], [1000.0, 450.0]]
        dies = [
            dict(die=1, dx_um=30.25, dy_um=-18.75, angle_deg=1.35),
            dict(die=2, dx_um=24.5, dy_um=-21.0, angle_deg=-0.85),
        ]
        comp_entry = dict(
            status='FAIL',
            bad_ports=2,
            bad_edges=0,
            min_actual_um=11.8,
            min_edge_um=34.2,
            bodies={
                'RDL1': dict(dx_um=27.5, dy_um=-19.5, angle_deg=0.42, disabled=False),
                'V1:2': dict(dx_um=14.0, dy_um=-9.5, angle_deg=0.21, disabled=False),
            },
        )
        rb = compute_scheme2_rigid_base(dies, comp_entry, board_bounds, die_centers)
        self.assertEqual(rb['schema'], 1)
        self.assertEqual(rb['rdl_body'], 'RDL1')
        self.assertEqual(rb['fixed_via_body'], 'V1:2')
        self.assertEqual(rb['pivot_um'], [700.0, 500.0])

        rdl = rb['rdl_pose']
        # Verify T_RDL(T_DIE_i^res(X)) == T_DIE_i(X) to machine precision (< 1e-11 um) on arbitrary test points!
        test_pts = [(120.0, 210.0), (500.0, 777.0), (1123.4, 321.8)]
        for die_row, res_row in zip(dies, rb['residual_dies']):
            c = die_centers[die_row['die'] - 1]
            for pt in test_pts:
                expected = _apply_rigid(pt, c, die_row['dx_um'], die_row['dy_um'], die_row['angle_deg'])
                mid = _apply_rigid(pt, res_row['pivot_um'], res_row['dx_um'], res_row['dy_um'], res_row['angle_deg'])
                actual = _apply_rigid(mid, pivot, rdl['dx_um'], rdl['dy_um'], rdl['angle_deg'])
                self.assertAlmostEqual(actual[0], expected[0], places=11)
                self.assertAlmostEqual(actual[1], expected[1], places=11)

        # Verify T_RDL(T_via^res(X)) == T_via(X) to machine precision!
        via = rb['fixed_via_pose']
        rv = rb['residual_fixed_via']
        for pt in test_pts:
            expected = _apply_rigid(pt, pivot, via['dx_um'], via['dy_um'], via['angle_deg'])
            mid = _apply_rigid(pt, rv['pivot_um'], rv['dx_um'], rv['dy_um'], rv['angle_deg'])
            actual = _apply_rigid(mid, pivot, rdl['dx_um'], rdl['dy_um'], rdl['angle_deg'])
            self.assertAlmostEqual(actual[0], expected[0], places=11)
            self.assertAlmostEqual(actual[1], expected[1], places=11)

        # Disabled RDL body acts as identity -> residual_dies == dies
        comp_disabled = dict(comp_entry, bodies={'RDL1': dict(dx_um=99.0, dy_um=88.0, angle_deg=5.0, disabled=True)})
        rb0 = compute_scheme2_rigid_base(dies, comp_disabled, board_bounds, die_centers)
        self.assertEqual((rb0['rdl_pose']['dx_um'], rb0['rdl_pose']['dy_um'], rb0['rdl_pose']['angle_deg']), (0.0, 0.0, 0.0))
        for d, r in zip(dies, rb0['residual_dies']):
            self.assertAlmostEqual(r['dx_um'], d['dx_um'], places=12)
            self.assertAlmostEqual(r['dy_um'], d['dy_um'], places=12)
            self.assertAlmostEqual(r['angle_deg'], d['angle_deg'], places=12)

    def test_supplement_mode_detection_end_to_end_and_scheme2_to_diewarp_ipc(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / 'demo.gds').write_bytes(b'\x00')
            (root / 'demo.dshift.json').write_text(json.dumps(dict(gds_path='demo.gds', parameters={})), encoding='utf-8')
            ws = root / 'RealDataAnalyse'
            excel_dir = ws / 'Excel'
            tpl_dir = ws / 'Template'
            out_dir = ws / 'Output'
            for d in (excel_dir / '101', excel_dir / '102', tpl_dir, out_dir):
                d.mkdir(parents=True, exist_ok=True)
            # Existing raw die folders (must be overridden into Supplement Mode when Output Excel is added!)
            (excel_dir / '101' / 'm1.csv').write_text('dummy\n', encoding='utf-8')
            (excel_dir / '102' / 'm2.csv').write_text('dummy\n', encoding='utf-8')

            # Generate a realistic Run-1 Ledger + Output/prev_ERROR.xlsx + Output/prev_compensation.xlsx + prev.oas
            prev_db = ws / 'Tasks' / 'prev.sqlite'
            prev_db.parent.mkdir(parents=True, exist_ok=True)
            prev_oas = tpl_dir / 'prev_panel.oas'
            mark_gds = tpl_dir / 'mark.gds'
            g_mark = gdstk.Library(unit=1e-6, precision=1e-9)
            g_mark.new_cell('MARK').add(gdstk.rectangle((-10, -10), (0, 0), layer=77))
            g_mark.write_gds(str(mark_gds))

            geometry = dict(
                board_origin_um=[0.0, 0.0],
                board_bounds_um=[0.0, 0.0, 1400.0, 1000.0],
                centers_um=[[375.0, 475.0], [1000.0, 450.0]],
            )
            with closing(Ledger(prev_db)) as ledger:
                ledger.set('die_count', 2)
                ledger.set('count', 4)
                ledger.set('die_names', ['101', '102'])
                ledger.set('nominal_geometry', geometry)
                for seq in range(1, 5):
                    cell = f'Package_{seq:09d}'
                    is_bad = seq in (2, 4)
                    payload = dict(
                        cell=cell,
                        position_um=[seq * 2000.0, 100.0],
                        dies=[
                            dict(die=1, dx_um=10.0 * seq, dy_um=-2.0 * seq, angle_deg=0.1 * seq),
                            dict(die=2, dx_um=8.0 * seq, dy_um=-1.5 * seq, angle_deg=0.05 * seq),
                        ],
                    )
                    rec = dict(
                        feasible=not is_bad, bad_ports=2 if is_bad else 0, bad_edges=0,
                        failed_packages=1 if is_bad else 0, retained_failed_geometry=is_bad,
                        min_actual_um=11.0 if is_bad else 18.0, min_edge_um=35.0,
                        poses={}, issues=[], edge_issues=[],
                    )
                    state = 'committed_with_issues' if is_bad else 'committed'
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,state,result,payload) values(?,?,?,?,?,?)',
                        (seq, f'PKG_{seq}', cell, state, dumps(rec), dumps(payload)),
                    )
                ledger.db.commit()
            _write_panel_oas(
                prev_oas,
                [(f'Package_{s:09d}', (s * 2000.0, 100.0), 10 if s in (1, 3) else 11) for s in range(1, 5)],
            )
            err_xlsx, err_cnt = export_error_excel(prev_db, excel_dir / 'prev_panel.oas')
            self.assertEqual(err_cnt, 2)
            self.assertEqual(classify_supplement_table(err_xlsx), 'error')

            # Also drop Scheme 2 compensation Excel into Excel/
            comp_xlsx = excel_dir / 'prev_panel_compensation.xlsx'
            comp_rows = []
            for seq in range(1, 5):
                cell = f'Package_{seq:09d}'
                status = 'FAIL' if seq in (2, 4) else 'PASS'
                for body, dx, dy, ang in (('RDL1', 9.0 * seq, -1.8 * seq, 0.08 * seq), ('V1:2', 4.5 * seq, -0.9 * seq, 0.04 * seq)):
                    comp_rows.append([
                        cell, seq * 2000.0, 100.0,
                        10.0 * seq, -2.0 * seq, 0.1 * seq,
                        8.0 * seq, -1.5 * seq, 0.05 * seq,
                        status, body, dx, dy, ang, False,
                        2 if status == 'FAIL' else 0, 0, 11.0 if status == 'FAIL' else 18.0, 35.0, '',
                    ])
            _write_scheme2_comp_xlsx(comp_xlsx, comp_rows)
            self.assertEqual(classify_supplement_table(comp_xlsx), 'compensation')

            # load_folder & reload_folder_files auto-detect Supplement Mode EVEN WITH raw 101/102 folders present!
            loaded = load_folder(root, backend=BACKEND_DIE_WARP)
            self.assertIsNotNone(loaded['supplement'])
            self.assertEqual(loaded['supplement']['mode'], 'supplement')
            self.assertEqual(len(loaded['files']), 2)
            self.assertEqual(loaded['controls']['dies'], 2)
            self.assertEqual(len(loaded['templates']), 2)

            refreshed = reload_folder_files(root)
            self.assertIsNotNone(refreshed['supplement'])
            self.assertEqual(len(refreshed['templates']), 2)

            # Import Supplement task
            supp_db = ws / 'Tasks' / 'supp.sqlite'
            imp = import_files(
                [str(err_xlsx), str(comp_xlsx)], supp_db, 2, 1, threading.Event(),
                geometry=geometry, supplement=loaded['supplement'],
            )
            self.assertEqual(imp['packages'], 2)
            self.assertTrue(imp['supplement']['has_compensation_report'])

            # 1) Older DieWarpStudio WITHOUT rigid_base_compensation capability MUST fail with clear guidance!
            old_warp = _MockBatchBackend(root, BACKEND_DIE_WARP, capabilities={})
            out_oas = out_dir / 'repaired.oas'
            with self.assertRaises(ValueError) as ctx:
                Runner(
                    supp_db, old_warp.endpoint, root / 'demo.dshift.json', out_oas,
                    workers=1, transport=old_warp, backend=BACKEND_DIE_WARP,
                    templates=loaded['templates'], compress_output=False,
                ).run()
            self.assertIn('rigid_base_compensation', str(ctx.exception))
            self.assertIn('DIEWARP_SCHEME2_BASE_IPC.md', str(ctx.exception))

            # 2) Capable DieWarpStudio WITH rigid_base_compensation=True receives rigid_base & merges templates!
            supp_db2 = ws / 'Tasks' / 'supp_capable.sqlite'
            import_files(
                [str(err_xlsx), str(comp_xlsx)], supp_db2, 2, 1, threading.Event(),
                geometry=geometry, supplement=loaded['supplement'],
            )
            new_warp = _MockBatchBackend(root, BACKEND_DIE_WARP, capabilities={'rigid_base_compensation': True})
            res = Runner(
                supp_db2, new_warp.endpoint, root / 'demo.dshift.json', out_oas,
                workers=1, transport=new_warp, backend=BACKEND_DIE_WARP,
                templates=loaded['templates'], compress_output=False,
                bypass_limits=(999.0, 999.0, 360.0),  # MUST NOT bypass rigid_base packages!
            ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(new_warp.begin_requests[0].get('rigid_base_mode'), 'scheme2_best_candidate')
            self.assertEqual(len(new_warp.submit_requests), 2)
            for req, exp_seq in zip(new_warp.submit_requests, (2, 4)):
                self.assertEqual(req['cell'], f'Package_{exp_seq:09d}')
                self.assertFalse(req.get('use_nominal', False))
                self.assertNotIn('scheme2_compensation', req)
                rb = req['rigid_base']
                self.assertEqual(rb['rdl_body'], 'RDL1')
                self.assertAlmostEqual(rb['rdl_pose']['dx_um'], 9.0 * exp_seq, places=6)
                self.assertAlmostEqual(rb['fixed_via_pose']['dx_um'], 4.5 * exp_seq, places=6)
                self.assertEqual(len(rb['residual_dies']), 2)
            # Final OAS has 4 packages (1 & 3 from prev_panel, 2 & 4 newly replaced with layer 20) + mark (layer 77)
            final_lib = gdstk.read_oas(str(out_oas))
            final_top = final_lib.top_level()[0]
            ref_names = [r.cell_name for r in final_top.references]
            for s in range(1, 5):
                self.assertEqual(ref_names.count(f'Package_{s:09d}'), 1)
            layers = {p.layer for p in final_top.get_polygons()}
            self.assertTrue({10, 20, 77}.issubset(layers))
            self.assertNotIn(11, layers)

            # 3) DieShiftAnalyze backend running same supplement task strips rigid_base & succeeds cleanly!
            supp_db_dsa = ws / 'Tasks' / 'supp_dsa.sqlite'
            import_files(
                [str(err_xlsx), str(comp_xlsx)], supp_db_dsa, 2, 1, threading.Event(),
                geometry=geometry, supplement=loaded['supplement'],
            )
            dsa = _MockBatchBackend(root, BACKEND_DIE_SHIFT)
            out_dsa = out_dir / 'repaired_dsa.oas'
            res_dsa = Runner(
                supp_db_dsa, dsa.endpoint, root / 'demo.dshift.json', out_dsa,
                workers=1, transport=dsa, backend=BACKEND_DIE_SHIFT,
                templates=[str(prev_oas)], compress_output=False,
            ).run()
            self.assertEqual(res_dsa['state'], 'completed')
            self.assertEqual(len(dsa.submit_requests), 2)
            for req in dsa.submit_requests:
                self.assertNotIn('rigid_base', req)
                self.assertNotIn('scheme2_compensation', req)

    def test_omit_error_packages_and_combined_supplement_replacement_across_backends(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / 'demo.gds').write_bytes(b'\x00')
            (root / 'demo.dshift.json').write_text(json.dumps(dict(gds_path='demo.gds', parameters={})), encoding='utf-8')
            ws = root / 'RealDataAnalyse'
            (ws / 'Tasks').mkdir(parents=True)
            (ws / 'Output').mkdir(parents=True)
            (ws / 'Template').mkdir(parents=True)

            def _make_db(name):
                db = ws / 'Tasks' / name
                with closing(Ledger(db)) as ledger:
                    ledger.set('die_count', 2)
                    ledger.set('count', 4)
                    for seq in range(1, 5):
                        payload = dict(
                            cell=f'Package_{seq:09d}',
                            position_um=[seq * 2000.0, 0.0],
                            dies=[dict(die=1, dx_um=1.0, dy_um=0.0, angle_deg=0.0),
                                  dict(die=2, dx_um=-1.0, dy_um=0.0, angle_deg=0.0)],
                        )
                        ledger.db.execute(
                            'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                            (seq, f'P_{seq}', payload['cell'], dumps(payload)),
                        )
                    ledger.db.commit()
                return db

            # 1) Runner with create_cells=True + omit_error_packages=True
            # Package 2 has ERROR, Package 4 has FAIL -> BOTH omitted from OAS, BOTH exported in _ERROR.xlsx!
            db1 = _make_db('omit_cells.sqlite')
            out1 = ws / 'Output' / 'omit_cells.oas'
            be1 = _MockBatchBackend(root, BACKEND_DIE_SHIFT, error_cells={'Package_000000002'}, fail_cells={'Package_000000004'})
            res1 = Runner(
                db1, be1.endpoint, root / 'demo.dshift.json', out1,
                workers=1, transport=be1, backend=BACKEND_DIE_SHIFT,
                create_cells=True, compress_output=False, omit_error_packages=True,
            ).run()
            self.assertEqual(res1['state'], 'completed')
            lib1 = gdstk.read_oas(str(out1))
            refs1 = {r.cell_name for r in lib1.top_level()[0].references}
            self.assertEqual(refs1, {'Package_000000001', 'Package_000000003'})
            self.assertNotIn('Package_000000002', {c.name for c in lib1.cells})
            self.assertNotIn('Package_000000004', {c.name for c in lib1.cells})
            self.assertFalse(error_excel_path(out1).exists())
            self.assertTrue(Path(res1['yield_excel']).is_file())
            saved_err_excel = ws / 'Excel' / 'omit_cells_ERROR.xlsx'
            saved_err_excel.parent.mkdir(parents=True, exist_ok=True)
            export_error_excel(db1, ws / 'Excel' / 'omit_cells.oas')
            err_rows1 = parse_error_excel(saved_err_excel)['rows']
            self.assertEqual([r['cell'] for r in err_rows1], ['Package_000000002', 'Package_000000004'])

            # 2) Runner with create_cells=False + omit_error_packages=True -> flattened OAS still omits failed packages!
            db2 = _make_db('omit_flat.sqlite')
            out2 = ws / 'Output' / 'omit_flat.oas'
            be2 = _MockBatchBackend(root, BACKEND_DIE_SHIFT, error_cells={'Package_000000002'}, fail_cells={'Package_000000004'})
            Runner(
                db2, be2.endpoint, root / 'demo.dshift.json', out2,
                workers=1, transport=be2, backend=BACKEND_DIE_SHIFT,
                create_cells=False, compress_output=False, omit_error_packages=True,
            ).run()
            lib2 = gdstk.read_oas(str(out2))
            top2 = lib2.top_level()[0]
            # Package_* cells are dissolved into TopCell while shared G_COMMON refs are preserved!
            self.assertEqual([r.cell_name for r in top2.references], ['G_COMMON', 'G_COMMON'])
            self.assertFalse(any(c.name.startswith('Package_') for c in lib2.cells))
            # Only 2 PASS packages' polygons (layer 20) + 2 G_COMMON refs (layer 50); ZERO layer 25 (error/fail)!
            layers2 = {p.layer for p in top2.get_polygons()}
            self.assertEqual(layers2, {20, 50})
            self.assertNotIn(25, layers2)

            # 3) Combined Supplement Mode + omit_error_packages=True with prior panel OAS that STILL had failed #2 & #4:
            # Supplement run repairs #2 (PASS) while #4 still FAILS -> final OAS has #1, #3, NEW #2, and #4 is EMPTY!
            prior_with_fails = ws / 'Template' / 'prior_with_fails.oas'
            _write_panel_oas(
                prior_with_fails,
                [(f'Package_{s:09d}', (s * 2000.0, 0.0), 10 if s in (1, 3) else 11) for s in range(1, 5)],
            )
            supp_db = ws / 'Tasks' / 'supp_omit.sqlite'
            import_files(
                [str(saved_err_excel)], supp_db, 2, 1, threading.Event(),
                geometry=dict(board_origin_um=[0.0, 0.0], board_bounds_um=[0.0, 0.0, 1400.0, 1000.0], centers_um=[[375.0, 475.0], [1000.0, 450.0]]),
            )
            be_supp = _MockBatchBackend(root, BACKEND_DIE_SHIFT, fail_cells={'Package_000000004'})
            out_supp = ws / 'Output' / 'supp_omit.oas'
            Runner(
                supp_db, be_supp.endpoint, root / 'demo.dshift.json', out_supp,
                workers=1, transport=be_supp, backend=BACKEND_DIE_SHIFT,
                template=str(prior_with_fails), compress_output=False, omit_error_packages=True,
            ).run()
            lib_s = gdstk.read_oas(str(out_supp))
            refs_s = [r.cell_name for r in lib_s.top_level()[0].references]
            self.assertEqual(sorted(refs_s), ['Package_000000001', 'Package_000000002', 'Package_000000003'])
            self.assertNotIn('Package_000000004', {c.name for c in lib_s.cells})
            self.assertFalse(error_excel_path(out_supp).exists())
            supp_err_tmp, _ = export_error_excel(supp_db, root / 'tmp_supp_check.oas')
            self.assertEqual([r['cell'] for r in parse_error_excel(supp_err_tmp)['rows']], ['Package_000000004'])

            # 4) LayerRunner ([方案二]DieShiftMethod): publishes BOTH _ERROR.xlsx AND _compensation.xlsx,
            #    respects omit_error_packages=True, AND merges multi-templates!
            db_layer = _make_db('layer_omit.sqlite')
            out_layer = ws / 'Output' / 'layer_panel.oas'
            tpl_a = ws / 'Template' / 'layer_mark_a.gds'
            tpl_b = ws / 'Template' / 'layer_mark_b.gds'
            for tp, lyr in ((tpl_a, 88), (tpl_b, 89)):
                gl = gdstk.Library(unit=1e-6, precision=1e-9)
                gl.new_cell(f'M_{lyr}').add(gdstk.rectangle((0, 0), (15, 15), layer=lyr))
                gl.write_gds(str(tp))

            class _FakeLayerBackend:
                def __init__(self):
                    self.endpoint = root / 'ep-layer.json'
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
                        return dict(result=dict(batch_id='lb1', queue_limit=4, threads=1,
                                                output_mode='per_layer_cells', segmented_output=False))
                    if cmd == 'batch.submit':
                        cell = args['cell']
                        bad = cell in ('Package_000000002', 'Package_000000004')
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
                        _write_panel_oas(
                            stage,
                            [(f'Package_{s:09d}', (s * 2000.0, 0.0), 30 if s in (1, 3) else 31) for s in range(1, 5)],
                            include_common=False,
                        )
                        csv_p = self.directory / 'compensation.csv'
                        csv_p.write_text(
                            'cell,panel_x_um,panel_y_um,die1_initial_dx_um,die1_initial_dy_um,die1_initial_dtheta_deg,'
                            'die2_initial_dx_um,die2_initial_dy_um,die2_initial_dtheta_deg,'
                            'status,body,dx_um,dy_um,rotation_deg_input_convention,disabled,bad_ports,bad_edges,min_actual_um,min_edge_um,reason\n'
                            'Package_000000001,2000,0,1,0,0,-1,0,0,PASS,RDL1,0.5,0,0,False,0,0,18,35,\n'
                            'Package_000000002,4000,0,1,0,0,-1,0,0,FAIL,RDL1,0.8,0.1,0.02,False,1,0,10,35,fail\n'
                            'Package_000000003,6000,0,1,0,0,-1,0,0,PASS,RDL1,0.5,0,0,False,0,0,18,35,\n'
                            'Package_000000004,8000,0,1,0,0,-1,0,0,FAIL,RDL1,0.9,-0.2,-0.03,False,1,0,10,35,fail\n',
                            encoding='utf-8-sig',
                        )
                        self.tasks['end'] = dict(
                            path=str(stage), compensation_report=str(csv_p),
                            cells=4, failed_packages=2, segmented_output=False,
                        )
                        return dict(task_id='end')
                    return dict(result={})

                def wait_task(self, tid, stop, timeout=0):
                    return self.tasks[tid]

            layer_info = dict(capabilities=dict(native_layer_cells=True), die_count=2,
                              session_identity='ls1', source=str(root / 'demo.gds'))
            with patch('RealDataAnalyse.layer_runner.connect', return_value=(_FakeLayerBackend(), layer_info, False)):
                lr = Runner(
                    db_layer, 'unused', root / 'demo.dshift.json', out_layer, 1,
                    backend='[方案二]DieShiftMethod',
                    templates=[str(tpl_a), str(tpl_b)],
                    omit_error_packages=True,
                )
                self.assertIsInstance(lr, LayerRunner)
                lres = lr.run()

            # V168+: Output/<stem>_ERROR.xlsx is NOT emitted; compensation Excel and Yield Excel ARE published!
            self.assertFalse(error_excel_path(out_layer).exists())
            self.assertTrue(Path(lres['yield_excel']).is_file())
            self.assertTrue(compensation_excel_path(out_layer).is_file())
            self.assertEqual(Path(lres['compensation_excel']), compensation_excel_path(out_layer))
            parsed_comp = parse_compensation_report(compensation_excel_path(out_layer))
            self.assertEqual(len(parsed_comp['by_cell']), 4)
            self.assertAlmostEqual(parsed_comp['by_cell']['Package_000000002']['bodies']['RDL1']['dx_um'], 0.8, places=6)
            # Final Layer OAS omitted failed #2 & #4 and merged BOTH templates (layers 88 & 89)!
            lib_l = gdstk.read_oas(str(out_layer))
            top_l = lib_l.top_level()[0]
            pkg_refs_l = [r.cell_name for r in top_l.references if r.cell_name.startswith('Package_')]
            self.assertEqual(sorted(pkg_refs_l), ['Package_000000001', 'Package_000000003'])
            layers_l = {p.layer for p in top_l.get_polygons()}
            self.assertTrue({30, 88, 89}.issubset(layers_l))
            self.assertNotIn(31, layers_l)

    def test_v154_audit_regressions(self):
        """Regression tests for all P0/P1/P2 audit fixes."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / 'demo.gds').write_bytes(b'\x00')
            (root / 'demo.dshift.json').write_text(json.dumps(dict(gds_path='demo.gds', parameters={})), encoding='utf-8')
            ws = root / 'RealDataAnalyse'
            (ws / 'Tasks').mkdir(parents=True)
            (ws / 'Output').mkdir(parents=True)

            # 1) P0-1: omit_error_packages=True + create_cells=False + compress_output=True
            #    Verifies result_geometry.rewrite keeps Package_* cells until Stage 6 omits failed packages & dissolves only Package_*!
            db_c = ws / 'Tasks' / 'omit_flat_compress.sqlite'
            with closing(Ledger(db_c)) as ledger:
                ledger.set('die_count', 2)
                ledger.set('count', 4)
                for seq in range(1, 5):
                    payload = dict(
                        cell=f'Package_{seq:09d}',
                        position_um=[seq * 2000.0, 0.0],
                        dies=[dict(die=1, dx_um=1.0, dy_um=0.0, angle_deg=0.0),
                              dict(die=2, dx_um=-1.0, dy_um=0.0, angle_deg=0.0)],
                    )
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                        (seq, f'P_{seq}', payload['cell'], dumps(payload)),
                    )
                ledger.db.commit()
            out_c = ws / 'Output' / 'omit_flat_compress.oas'
            be_c = _MockBatchBackend(root, BACKEND_DIE_SHIFT, error_cells={'Package_000000002'}, fail_cells={'Package_000000004'})
            res_c = Runner(
                db_c, be_c.endpoint, root / 'demo.dshift.json', out_c,
                workers=1, transport=be_c, backend=BACKEND_DIE_SHIFT,
                create_cells=False, compress_output=True, omit_error_packages=True,
                result_options=dict(compact=True, optimize_drawing=False),
            ).run()
            self.assertEqual(res_c['state'], 'completed')
            lib_c = gdstk.read_oas(str(out_c))
            top_c = lib_c.top_level()[0]
            self.assertFalse(any(c.name.startswith('Package_') for c in lib_c.cells))
            self.assertEqual([r.cell_name for r in top_c.references], ['G_COMMON', 'G_COMMON'])
            layers_c = {p.layer for p in top_c.get_polygons()}
            self.assertEqual(layers_c, {20, 50})
            self.assertNotIn(25, layers_c)

            # 2) P0-2: Large 510 mm PLP coords (>= 100,000 um) preserve exact sub-micron decimals (no :g truncation!)
            geometry = dict(
                board_origin_um=[0.0, 0.0],
                board_bounds_um=[0.0, 0.0, 1400.0, 1000.0],
                centers_um=[[375.0, 475.0], [1000.0, 450.0]],
            )
            db_big = ws / 'Tasks' / 'big_coords.sqlite'
            with closing(Ledger(db_big)) as ledger:
                ledger.set('die_count', 2)
                ledger.set('count', 1)
                ledger.set('nominal_geometry', geometry)
                payload = dict(
                    cell='Package_000000001',
                    position_um=[254321.45, 412345.675],
                    dies=[
                        dict(die=1, dx_um=12.345678, dy_um=-9.876543, angle_deg=0.123456),
                        dict(die=2, dx_um=-4.567891, dy_um=3.210987, angle_deg=-0.065432),
                    ],
                )
                rec = dict(drc_count=1, connection_failure_count=0, error_rectangles=1, error2_rectangles=0, failed_packages=0)
                ledger.db.execute(
                    'insert into packages(seq,package,cell,state,result,payload) values(?,?,?,?,?,?)',
                    (1, 'BIG_1', 'Package_000000001', 'committed_with_issues', dumps(rec), dumps(payload)),
                )
                ledger.db.commit()
            big_err_path, cnt = export_error_excel(db_big, ws / 'Output' / 'big.oas')
            self.assertEqual(cnt, 1)
            parsed_big = parse_error_excel(big_err_path)
            # Center = (254321.45 + 700, 412345.675 + 500) = (255021.45, 412845.675)
            self.assertAlmostEqual(parsed_big['rows'][0]['coord_um'][0], 255021.45, places=3)
            self.assertAlmostEqual(parsed_big['rows'][0]['coord_um'][1], 412845.675, places=3)
            self.assertAlmostEqual(parsed_big['rows'][0]['dies'][0]['dx_um'], 12.345678, places=6)
            built_big = build_supplement_packages([big_err_path], 2, geometry=geometry)
            self.assertAlmostEqual(built_big['packages'][0][3]['position_um'][0], 254321.45, places=3)
            self.assertAlmostEqual(built_big['packages'][0][3]['position_um'][1], 412345.675, places=3)

            # Legacy pre-V154 :g-truncated or origin-exported ERROR Excel still pairs cleanly with Scheme 2 comp report!
            legacy_err = root / 'legacy_ERROR.xlsx'
            wb = Workbook()
            ws_err = wb.active
            ws_err.title = 'ERROR'
            ws_err.append(['', '', '', '', '', '', ''])  # P2-10: leading blank row!
            ws_err.append(list(ERROR_EXCEL_HEADERS))
            # Pre-V154 exported raw origin truncated to 6 sig figs: (254321, 412346)
            ws_err.append([1, 'BIG_1', '(254321, 412346)', 'Package_000000001',
                           'DIE1: ΔX=12.3457, ΔY=-9.87654, θ=0.123456°; DIE2: ΔX=-4.56789, ΔY=3.21099, θ=-0.065432°',
                           'FAIL', 'legacy'])
            wb.save(legacy_err)
            wb.close()
            comp_big = root / 'big_compensation.xlsx'
            _write_scheme2_comp_xlsx(comp_big, [[
                'Package_000000001', 254321.45, 412345.675,
                12.345678, -9.876543, 0.123456, -4.567891, 3.210987, -0.065432,
                'FAIL', 'RDL1', 4.0, -3.0, 0.05, False, 1, 0, 10.0, 35.0, '',
            ]])
            built_legacy = build_supplement_packages([legacy_err, comp_big], 2, geometry=geometry)
            self.assertAlmostEqual(built_legacy['packages'][0][3]['position_um'][0], 254321.45, places=3)
            self.assertAlmostEqual(built_legacy['packages'][0][3]['position_um'][1], 412345.675, places=3)

            # 3) P0-3 & P2-11: LayerRunner persists server_info (center coords in _ERROR.xlsx) & _csv_cell_value preserves leading zeros
            self.assertEqual(_csv_cell_value('000123'), '000123')
            self.assertEqual(_csv_cell_value('0'), 0)
            self.assertEqual(_csv_cell_value('12.5'), 12.5)
            self.assertEqual(_csv_cell_value('True'), True)
            self.assertEqual(_csv_cell_value('Package_000000001'), 'Package_000000001')

            db_lsi = ws / 'Tasks' / 'layer_sinfo.sqlite'
            with closing(Ledger(db_lsi)) as ledger:
                ledger.set('die_count', 2)
                ledger.set('count', 1)
                payload = dict(
                    cell='Package_000000001',
                    position_um=[2000.0, 1000.0],
                    dies=[dict(die=1, dx_um=1.0, dy_um=0.0, angle_deg=0.0),
                          dict(die=2, dx_um=-1.0, dy_um=0.0, angle_deg=0.0)],
                )
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (1, 'P_1', 'Package_000000001', dumps(payload)),
                )
                ledger.db.commit()

            class _TinyLayerBackend:
                def __init__(self):
                    self.endpoint = root / 'ep-lsi.json'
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
                        return dict(result=dict(batch_id='lb-si', queue_limit=2, threads=1,
                                                output_mode='per_layer_cells', segmented_output=False))
                    if cmd == 'batch.submit':
                        self.tasks['t1'] = dict(
                            cell='Package_000000001', output_mode='per_layer_cells',
                            feasible=False, retained_failed_geometry=True,
                            bad_ports=1, bad_edges=0, min_actual_um=10.0, min_edge_um=35.0,
                            failed_packages=1, error_rectangles=1, error2_rectangles=0,
                            poses={}, issues=[], edge_issues=[],
                        )
                        return dict(task_id='t1')
                    if cmd == 'batch.end':
                        stage = self.directory / self.filename
                        _write_panel_oas(stage, [('Package_000000001', (2000.0, 1000.0), 30)], include_common=False)
                        csv_p = self.directory / 'compensation.csv'
                        csv_p.write_text(
                            'cell,panel_x_um,panel_y_um,die1_initial_dx_um,die1_initial_dy_um,die1_initial_dtheta_deg,'
                            'die2_initial_dx_um,die2_initial_dy_um,die2_initial_dtheta_deg,'
                            'status,body,dx_um,dy_um,rotation_deg_input_convention,disabled,bad_ports,bad_edges,min_actual_um,min_edge_um,reason\n'
                            'Package_000000001,2000,1000,1,0,0,-1,0,0,FAIL,RDL1,0.5,0,0,False,1,0,10,35,fail\n',
                            encoding='utf-8-sig',
                        )
                        self.tasks['end'] = dict(
                            path=str(stage), compensation_report=str(csv_p),
                            cells=1, failed_packages=1, segmented_output=False,
                        )
                        return dict(task_id='end')
                    return dict(result={})

                def wait_task(self, tid, stop, timeout=0):
                    return self.tasks[tid]

            sinfo = dict(
                capabilities=dict(native_layer_cells=True),
                die_count=2,
                board_bounds_um=[0.0, 0.0, 1400.0, 1000.0],
                session_identity='lsi1',
                source=str(root / 'demo.gds'),
            )
            out_lsi = ws / 'Output' / 'layer_sinfo.oas'
            with patch('RealDataAnalyse.layer_runner.connect', return_value=(_TinyLayerBackend(), sinfo, False)):
                res_lsi = Runner(db_lsi, 'unused', root / 'demo.dshift.json', out_lsi, 1, backend=BACKEND_LAYER).run()
            self.assertFalse(error_excel_path(out_lsi).exists())
            self.assertTrue(Path(res_lsi['yield_excel']).is_file())
            lsi_err_tmp, _ = export_error_excel(db_lsi, root / 'tmp_lsi_check.oas')
            parsed_lsi = parse_error_excel(lsi_err_tmp)
            # Center = (2000 + 700, 1000 + 500) = (2700, 1500), NOT raw origin (2000, 1000)!
            self.assertAlmostEqual(parsed_lsi['rows'][0]['coord_um'][0], 2700.0, places=3)
            self.assertAlmostEqual(parsed_lsi['rows'][0]['coord_um'][1], 1500.0, places=3)

            # 4) P1-5: mm-unit GDS template (unit=1e-3) merged into um OAS (unit=1e-6) preserves sub-micron 0.4 um feature!
            base_um = root / 'base_um.oas'
            _write_panel_oas(base_um, [('Package_000000001', (0.0, 0.0), 10)], include_common=False)
            tpl_mm = root / 'mark_mm.gds'
            lib_mm = gdstk.Library(unit=1e-3, precision=1e-9)
            lib_mm.new_cell('MM_MARK').add(gdstk.rectangle((0.0, 0.0), (0.0004, 0.0004), layer=95))  # 0.4 um x 0.4 um!
            lib_mm.write_gds(str(tpl_mm))
            merged_mm = root / 'merged_mm.oas'
            merge_templates_into_oas(base_um, [tpl_mm], merged_mm, level=3, compact=True)
            out_mm = gdstk.read_oas(str(merged_mm))
            polys_95 = [p for p in out_mm.top_level()[0].get_polygons() if p.layer == 95]
            self.assertEqual(len(polys_95), 1)
            bb = polys_95[0].bounding_box()
            self.assertAlmostEqual(bb[1][0] - bb[0][0], 0.4, places=3)
            self.assertAlmostEqual(bb[1][1] - bb[0][1], 0.4, places=3)

            # 5) P1-6: parse_dies_text preserves positional order for DIE101/DIE102 and reversed DIE2/DIE1!
            d_named, names_named = parse_dies_text('DIE101: ΔX=1.5, ΔY=-2.5, θ=0.1°; DIE102: ΔX=3.5, ΔY=-4.5, θ=0.2°')
            self.assertEqual([d['die'] for d in d_named], [1, 2])
            self.assertEqual(names_named, ['DIE101', 'DIE102'])
            self.assertAlmostEqual(d_named[0]['dx_um'], 1.5)
            self.assertAlmostEqual(d_named[1]['dx_um'], 3.5)
            d_rev, names_rev = parse_dies_text('DIE2: ΔX=9.0, ΔY=8.0, θ=0.3°; DIE1: ΔX=1.0, ΔY=2.0, θ=0.4°')
            self.assertEqual([d['die'] for d in d_rev], [1, 2])
            self.assertEqual(names_rev, ['DIE2', 'DIE1'])
            self.assertAlmostEqual(d_rev[0]['dx_um'], 9.0)
            self.assertAlmostEqual(d_rev[1]['dx_um'], 1.0)

            # 6) P2-10 & P1-7: GBK CSV parsing, unsafe cell-name rejection, and NOMINAL/UNCHECKED exclusion!
            gbk_csv = root / 'gbk_comp.csv'
            gbk_csv.write_bytes((
                'cell,panel_x_um,panel_y_um,die1_initial_dx_um,die1_initial_dy_um,die1_initial_dtheta_deg,'
                'status,body,dx_um,dy_um,rotation_deg_input_convention,disabled,bad_ports,bad_edges,min_actual_um,min_edge_um,reason\n'
                'Package_000000001,1000,2000,1,2,0.1,NOMINAL,RDL1,0,0,0,False,0,0,20,40,正常\n'
                'Package_000000002,3000,4000,5,6,0.2,FAIL,RDL1,4,5,0.15,False,1,0,10,30,端口超差\n'
            ).encode('gbk'))
            parsed_gbk = parse_compensation_report(gbk_csv)
            self.assertEqual(parsed_gbk['by_cell']['Package_000000002']['reason'], '端口超差')
            geom_1 = dict(board_origin_um=[0.0, 0.0], board_bounds_um=[0.0, 0.0, 1400.0, 1000.0], centers_um=[[375.0, 475.0]])
            comp_only = build_supplement_packages([gbk_csv], 1, geometry=geom_1)
            self.assertEqual([cell for _, _, cell, _ in comp_only['packages']], ['Package_000000002'])

            bad_csv = root / 'bad_cell.csv'
            bad_csv.write_text(
                'cell,panel_x_um,panel_y_um,die1_initial_dx_um,die1_initial_dy_um,die1_initial_dtheta_deg,'
                'status,body,dx_um,dy_um,rotation_deg_input_convention,disabled,bad_ports,bad_edges,min_actual_um,min_edge_um,reason\n'
                '=CMD|evil,1000,2000,1,2,0.1,FAIL,RDL1,0,0,0,False,1,0,10,30,bad\n',
                encoding='utf-8',
            )
            with self.assertRaises(ValueError):
                parse_compensation_report(bad_csv)


if __name__ == '__main__':
    unittest.main()
