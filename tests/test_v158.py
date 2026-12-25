"""Tests for V158: universal W/S gate policy, Spec-1 shared G_ORIGINAL fill, zero-double-count ERROR/FAIL, and zero redundant DRC."""
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

import gdstk
import openpyxl

from die_shift_studio.drc_ws import measure_layout_packages_ws
from die_shift_studio.qt_compat import QtWidgets as W
from RealDataAnalyse.excel import (
    ERROR_FILTER_WHERE,
    FAIL_FILTER_WHERE,
    SPEC1_FILTER_WHERE,
    format_task_table_row,
    import_files,
)
from RealDataAnalyse.gui import ProgressBar, Window
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, dumps
from RealDataAnalyse.transport import BACKEND_DIE_SHIFT, BACKEND_DIE_WARP, BACKEND_LAYER
from RealDataAnalyse.ws_policy import (
    ORIGINAL_CELL_NAME,
    STRATEGY_NONE,
    STRATEGY_SPEC1_FILL_ORIGINAL,
    build_original_cell_in_library,
    evaluate_package_ws,
    format_ws_pair,
    normalize_ws_gate,
    receipt_has_required_ws,
)


def _ensure_qapp():
    return W.QApplication.instance() or W.QApplication([])


def _build_synthetic_project(root: Path, *, board_origin=(100.0, 200.0), export_extra=False, comp_um=0.0):
    """Create a minimal GDS + .dshift.json project with known geometry, export flags, and layer compensation."""
    ox, oy = board_origin
    gds_path = root / 'source.gds'
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    # Package border on 100/0: 200 x 200 um starting at board_origin
    top.add(gdstk.rectangle((ox, oy), (ox + 200.0, oy + 200.0), layer=100, datatype=0))
    # Fixed RDL on 10/0: two wide bars (width=20, spacing=20)
    top.add(gdstk.rectangle((ox + 20.0, oy + 20.0), (ox + 180.0, oy + 40.0), layer=10, datatype=0))
    top.add(gdstk.rectangle((ox + 20.0, oy + 60.0), (ox + 180.0, oy + 80.0), layer=10, datatype=0))
    # Die outline on 20/0
    top.add(gdstk.rectangle((ox + 70.0, oy + 100.0), (ox + 130.0, oy + 160.0), layer=20, datatype=0))
    # Extra helper layer 30/0 (can be excluded via layer_exports)
    top.add(gdstk.rectangle((ox + 10.0, oy + 10.0), (ox + 15.0, oy + 15.0), layer=30, datatype=0))
    lib.write_gds(str(gds_path))

    project_path = root / 'case.dshift.json'
    proj_data = {
        'gds_path': 'source.gds',
        'top_cell': 'TOP',
        'parameters': {'min_line_width_um': 10.0, 'min_line_spacing_um': 10.0},
        'roles': {
            '100/0': '封装边框',
            '10/0': '固定RDL',
            '20/0': '芯片边界',
            '30/0': '普通静态层',
        },
        'layer_exports': {
            '100/0': True,
            '10/0': True,
            '20/0': True,
            '30/0': bool(export_extra),
        },
        'layer_compensation': {'10/0': float(comp_um)} if comp_um else {},
    }
    project_path.write_text(json.dumps(proj_data, ensure_ascii=False, indent=2), encoding='utf-8')
    return project_path, gds_path


def _write_synthetic_excel(path: Path, packages):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Measurements'
    ws.append(['package_id', 'die', 'dx_um', 'dy_um', 'angle_deg', 'package_x_um', 'package_y_um'])
    for pkg_id, x, y, dx, dy, ang in packages:
        ws.append([pkg_id, 1, dx, dy, ang, x, y])
    wb.save(path)


class _FakeScheme1Transport:
    """In-process fake Scheme 1 (DieShiftAnalyze) transport returning deterministic receipts & OAS."""

    def __init__(self, project_path: Path, gds_path: Path, board_origin, pkg_specs, *, backend=BACKEND_DIE_SHIFT, omit_ws=False):
        self.backend = backend
        self.project = str(project_path.resolve())
        self.source = str(gds_path.resolve())
        self.board_origin = tuple(board_origin)
        self.pkg_specs = dict(pkg_specs)
        self.omit_ws = omit_ws
        self.output_dir = None
        self.batch = None
        self.tasks = {}
        self.seq = 0
        self.endpoint = project_path.parent / 'fake_ipc.json'

    def alive(self):
        return True

    def owns_descriptor(self):
        return False

    def request(self, command, args=None, *, request_id=None, stop=None, retries=0):
        args = args or {}
        if command == 'info':
            return {
                'status': 'completed',
                'result': {
                    'ready': True,
                    'backend': self.backend,
                    'version': 'V158',
                    'instance_id': 'fake-inst-1',
                    'session_identity': f'fake:{self.backend}:{self.project}',
                    'project': self.project,
                    'source': self.source,
                    'top_cell': 'TOP',
                    'die_count': 1,
                    'board_bounds_um': [
                        self.board_origin[0], self.board_origin[1],
                        self.board_origin[0] + 200.0, self.board_origin[1] + 200.0,
                    ],
                    'dies': [{'die': 1, 'center_um': [self.board_origin[0] + 100.0, self.board_origin[1] + 130.0]}],
                    'batch': self.batch['id'] if self.batch else None,
                    'batch_owner': self.batch['owner'] if self.batch else None,
                    'running': [],
                    'capabilities': {'nominal_bypass': True, 'allow_drc_skip': True},
                },
            }
        if command == 'session.prepare':
            return {'status': 'completed', 'result': {'ready': True}}
        if command == 'output.configure':
            self.output_dir = Path(args['output_directory'])
            self.output_dir.mkdir(parents=True, exist_ok=True)
            return {'status': 'completed', 'result': {'ok': True}}
        if command == 'batch.begin':
            self.batch = {
                'id': 'b1',
                'owner': args.get('client_id'),
                'filename': args['filename'],
                'create_cells': args.get('create_cells', True),
                'compress_output': args.get('compress_output'),
                'entries': [],
            }
            return {
                'status': 'completed',
                'result': {
                    'batch_id': 'b1',
                    'threads': 1,
                    'queue_limit': 8,
                    'output_policy': 'omit_failed_regions',
                    'create_cells': self.batch['create_cells'],
                    'compress_output': self.batch['compress_output'],
                    'nominal_bypass': bool(args.get('nominal_bypass')),
                    'allow_drc_skip': bool(args.get('allow_drc_skip')),
                    'error_layer': {'layer': 900, 'datatype': 0, 'name': 'ERROR'},
                    'error2_layer': {'layer': 901, 'datatype': 0, 'name': 'ERROR2'},
                    'failure_layer': {'layer': 902, 'datatype': 0, 'name': 'FAIL'},
                },
            }
        if command == 'batch.submit':
            self.seq += 1
            tid = f't{self.seq}'
            cell = args['cell']
            pos = tuple(args['position_um'])
            spec = self.pkg_specs[cell]
            failed = int(bool(spec.get('fail', False)))
            drc_cnt = int(spec.get('drc', 0))
            err_rects = drc_cnt + failed
            err2_rects = failed
            rec = {
                'cell': cell,
                'use_nominal': bool(args.get('use_nominal', False)),
                'skip_drc': bool(args.get('skip_drc', False)),
                'fixed_rdl_drc_checked': not bool(args.get('use_nominal') or args.get('skip_drc')),
                'drc_passed': (drc_cnt == 0 and failed == 0) if not (args.get('use_nominal') or args.get('skip_drc')) else None,
                'connection_failure_count': failed,
                'drc_count': drc_cnt,
                'error_rectangles': err_rects,
                'error2_rectangles': err2_rects,
                'omitted_region_count': failed,
                'partial_output': bool(failed),
                'failed_packages': failed,
                'error_layer': {'layer': 900, 'datatype': 0, 'name': 'ERROR'},
                'error2_layer': {'layer': 901, 'datatype': 0, 'name': 'ERROR2'},
                'failure_layer': {'layer': 902, 'datatype': 0, 'name': 'FAIL'},
                'die_issue_summary': {
                    'drc': [1] if drc_cnt else [],
                    'failed': [1] if failed else [],
                    'unknown_drc': False,
                    'unknown_failed': False,
                },
            }
            if not self.omit_ws and 'w' in spec and 's' in spec:
                rec['min_width_um'] = spec['w']
                rec['min_spacing_um'] = spec['s']
            self.batch['entries'].append((cell, pos, spec, rec))
            self.tasks[tid] = rec
            return {'status': 'accepted', 'task_id': tid}
        if command == 'batch.end':
            self.seq += 1
            tid = f'end-{self.seq}'
            stage = self.output_dir / self.batch['filename']
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            ox, oy = self.board_origin
            err_pkgs = 0
            err_rects = 0
            err2_rects = 0
            fail_pkgs = 0
            nom_pkgs = 0
            for cell_name, pos, spec, rec in self.batch['entries']:
                shift = (pos[0] - ox, pos[1] - oy)
                target = lib.new_cell(cell_name) if self.batch['create_cells'] else top
                dx_off, dy_off = (0.0, 0.0) if self.batch['create_cells'] else shift
                # Reconstructed trace on layer 10/0 with width=spec['geom_w'] and spacing=spec['geom_s']
                gw = float(spec.get('geom_w', spec.get('w', 20.0)))
                gs = float(spec.get('geom_s', spec.get('s', 20.0)))
                target.add(gdstk.rectangle((ox + 20.0 + dx_off, oy + 20.0 + dy_off),
                                           (ox + 180.0 + dx_off, oy + 20.0 + gw + dy_off), layer=10, datatype=0))
                target.add(gdstk.rectangle((ox + 20.0 + dx_off, oy + 20.0 + gw + gs + dy_off),
                                           (ox + 180.0 + dx_off, oy + 20.0 + 2.0 * gw + gs + dy_off), layer=10, datatype=0))
                # Distinct marker polygon on layer 55/0 to verify reconstructed geometry was discarded when replaced!
                target.add(gdstk.rectangle((ox + 150.0 + dx_off, oy + 150.0 + dy_off),
                                           (ox + 160.0 + dx_off, oy + 160.0 + dy_off), layer=55, datatype=0))
                # Diagnostic markers
                if rec['error_rectangles']:
                    target.add(gdstk.rectangle((ox + 5.0 + dx_off, oy + 5.0 + dy_off),
                                               (ox + 10.0 + dx_off, oy + 10.0 + dy_off), layer=900, datatype=0))
                if rec['error2_rectangles']:
                    target.add(gdstk.rectangle((ox + 6.0 + dx_off, oy + 6.0 + dy_off),
                                               (ox + 11.0 + dx_off, oy + 11.0 + dy_off), layer=901, datatype=0))
                if rec['failed_packages']:
                    target.add(gdstk.rectangle((ox + dx_off, oy + dy_off),
                                               (ox + 200.0 + dx_off, oy + 200.0 + dy_off), layer=902, datatype=0))
                if self.batch['create_cells']:
                    top.add(gdstk.Reference(target, origin=shift))
                err_pkgs += int(bool(rec['error_rectangles']))
                err_rects += rec['error_rectangles']
                err2_rects += rec['error2_rectangles']
                fail_pkgs += rec['failed_packages']
                nom_pkgs += int(rec['use_nominal'])
            lib.write_oas(str(stage))
            self.tasks[tid] = {
                'path': str(stage.resolve()),
                'cells': len(self.batch['entries']),
                'create_cells': self.batch['create_cells'],
                'compress_output': self.batch['compress_output'],
                'nominal_packages': nom_pkgs,
                'failed_packages': fail_pkgs,
                'error_packages': err_pkgs,
                'error_rectangles': err_rects,
                'error2_rectangles': err2_rects,
                'discarded_subgrid_fragments': 0,
                'bytes': stage.stat().st_size,
                'error_layer': {'layer': 900, 'datatype': 0, 'name': 'ERROR'},
                'error2_layer': {'layer': 901, 'datatype': 0, 'name': 'ERROR2'},
                'failure_layer': {'layer': 902, 'datatype': 0, 'name': 'FAIL'},
            }
            self.batch = None
            return {'status': 'accepted', 'task_id': tid}
        if command == 'compute.cancel':
            self.batch = None
            return {'status': 'completed', 'result': {'ok': True}}
        raise AssertionError(f'Unexpected command: {command}')

    def wait_task(self, task_id, stop=None, timeout=0, **kwargs):
        return self.tasks[task_id]


class _FakeScheme2Transport:
    """In-process fake Scheme 2 (DieShiftMethod / LayerCompensation) transport outputting per_layer_cells."""

    def __init__(self, project_path: Path, gds_path: Path, board_origin, pkg_specs):
        self.backend = BACKEND_LAYER
        self.project = str(project_path.resolve())
        self.source = str(gds_path.resolve())
        self.board_origin = tuple(board_origin)
        self.pkg_specs = dict(pkg_specs)
        self.output_dir = None
        self.batch = None
        self.tasks = {}
        self.seq = 0
        self.endpoint = project_path.parent / 'fake_layer_ipc.json'

    def alive(self):
        return True

    def owns_descriptor(self):
        return False

    def request(self, command, args=None, *, request_id=None, stop=None, retries=0):
        args = args or {}
        if command == 'info':
            return {
                'status': 'completed',
                'result': {
                    'ready': True,
                    'backend': BACKEND_LAYER,
                    'version': 'V22',
                    'instance_id': 'fake-layer-1',
                    'session_identity': f'fake-layer:{self.project}',
                    'project': self.project,
                    'source': self.source,
                    'top_cell': 'TOP',
                    'die_count': 1,
                    'board_bounds_um': [
                        self.board_origin[0], self.board_origin[1],
                        self.board_origin[0] + 200.0, self.board_origin[1] + 200.0,
                    ],
                    'dies': [{'die': 1, 'center_um': [self.board_origin[0] + 100.0, self.board_origin[1] + 130.0]}],
                    'batch': self.batch['id'] if self.batch else None,
                    'batch_owner': self.batch['owner'] if self.batch else None,
                    'running': [],
                    'capabilities': {
                        'native_layer_cells': True,
                        'nominal_bypass': True,
                        'allow_drc_skip': True,
                    },
                },
            }
        if command == 'session.prepare':
            return {'status': 'completed', 'result': {'ready': True}}
        if command == 'output.configure':
            self.output_dir = Path(args['output_directory'])
            self.output_dir.mkdir(parents=True, exist_ok=True)
            return {'status': 'completed', 'result': {'ok': True}}
        if command == 'batch.begin':
            self.batch = {'id': 'lb1', 'owner': args.get('client_id'), 'filename': args['filename'], 'entries': []}
            return {
                'status': 'completed',
                'result': {
                    'batch_id': 'lb1',
                    'output_mode': 'per_layer_cells',
                    'segmented_output': False,
                    'threads': 1,
                    'queue_limit': 4,
                    'nominal_bypass': True,
                    'allow_drc_skip': True,
                },
            }
        if command == 'batch.submit':
            self.seq += 1
            tid = f'lt{self.seq}'
            cell = args['cell']
            pos = tuple(args['position_um'])
            spec = self.pkg_specs[cell]
            failed = int(bool(spec.get('fail', False)))
            rec = {
                'cell': cell,
                'output_mode': 'per_layer_cells',
                'use_nominal': bool(args.get('use_nominal', False)),
                'skip_drc': bool(args.get('skip_drc', False)),
                'feasible': not bool(failed),
                'failed_packages': failed,
                'error_rectangles': failed,
                'error2_rectangles': 0,
                'bad_ports': failed,
                'bad_edges': 0,
                'layers': [],
            }
            if 'w' in spec and 's' in spec:
                rec['min_width_um'] = spec['w']
                rec['min_spacing_um'] = spec['s']
            self.batch['entries'].append((cell, pos, spec, rec))
            self.tasks[tid] = rec
            return {'status': 'accepted', 'task_id': tid}
        if command == 'batch.end':
            self.seq += 1
            tid = f'lend-{self.seq}'
            stage = self.output_dir / self.batch['filename']
            report = self.output_dir / 'compensation_report.csv'
            report.write_text('package,feasible\n', encoding='utf-8')
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            shared_layer = lib.new_cell('RDA_LAYER_10_0')
            shared_layer.add(gdstk.rectangle((20.0, 20.0), (180.0, 40.0), layer=10, datatype=0))
            shared_layer.add(gdstk.rectangle((20.0, 60.0), (180.0, 80.0), layer=10, datatype=0))
            failed_total = 0
            for cell_name, pos, spec, rec in self.batch['entries']:
                pcell = lib.new_cell(cell_name)
                pcell.add(gdstk.Reference(shared_layer, origin=(0.0, 0.0)))
                # Distinct marker on 55/0 to verify Spec-1 replacement discarded reconstructed contents
                pcell.add(gdstk.rectangle((150.0, 150.0), (160.0, 160.0), layer=55, datatype=0))
                if rec['failed_packages']:
                    pcell.add(gdstk.rectangle((0.0, 0.0), (200.0, 200.0), layer=902, datatype=0))
                top.add(gdstk.Reference(pcell, origin=pos))
                failed_total += rec['failed_packages']
            lib.write_oas(str(stage))
            self.tasks[tid] = {
                'path': str(stage.resolve()),
                'cells': len(self.batch['entries']),
                'failed_packages': failed_total,
                'segmented_output': False,
                'compensation_report': str(report.resolve()),
            }
            self.batch = None
            return {'status': 'accepted', 'task_id': tid}
        if command == 'compute.cancel':
            self.batch = None
            return {'status': 'completed', 'result': {'ok': True}}
        raise AssertionError(f'Unexpected command: {command}')

    def wait_task(self, task_id, stop=None, timeout=0, **kwargs):
        return self.tasks[task_id]


class TestV158WsPolicyUnit(unittest.TestCase):
    def test_normalize_and_aliases(self):
        default = normalize_ws_gate(None)
        self.assertEqual(default['enabled'], False)
        self.assertEqual(default['strategy'], STRATEGY_NONE)
        parsed = normalize_ws_gate({
            'enabled': True,
            'strategy': '超出规格1自动填充原始图形',
            'width_um': 12.345,
            'spacing_um': 11.111,
            'spec1_width_um': 9.876,
            'spec1_spacing_um': 8.5,
        })
        self.assertTrue(parsed['enabled'])
        self.assertEqual(parsed['strategy'], STRATEGY_SPEC1_FILL_ORIGINAL)
        self.assertEqual(parsed['width_um'], 12.35)
        self.assertEqual(parsed['spacing_um'], 11.11)
        self.assertEqual(parsed['spec1_width_um'], 9.88)
        self.assertEqual(parsed['spec1_spacing_um'], 8.5)
        with self.assertRaises(ValueError):
            normalize_ws_gate({'enabled': True, 'strategy': 'bad'})
        with self.assertRaises(ValueError):
            normalize_ws_gate({'enabled': True, 'width_um': -1.0})

    def test_zero_double_counting_and_idempotency(self):
        policy = normalize_ws_gate({
            'enabled': True,
            'strategy': STRATEGY_SPEC1_FILL_ORIGINAL,
            'width_um': 15.0,
            'spacing_um': 15.0,
            'spec1_width_um': 10.0,
            'spec1_spacing_um': 10.0,
        })
        # 1. Backend DRC + primary W/S violation -> counts ONCE in ERROR, 0 FAIL, 0 Spec1
        ev1 = evaluate_package_ws(policy, {'drc_count': 4, 'failed_packages': 0, 'min_width_um': 12.5, 'min_spacing_um': 18.0})
        self.assertTrue(ev1['is_error'])
        self.assertFalse(ev1['is_fail'])
        self.assertFalse(ev1['is_spec1'])
        self.assertTrue(ev1['receipt']['ws_gate_violation'])
        self.assertNotIn('ws_spec1_filled', ev1['receipt'])

        # 2. Backend FAIL + Spec 1 violation -> counts ONCE in ERROR, 0 FAIL, 1 Spec1!
        ev2 = evaluate_package_ws(
            policy,
            {'drc_count': 2, 'connection_failure_count': 1, 'failed_packages': 1, 'min_width_um': 8.5, 'min_spacing_um': 18.0},
        )
        self.assertTrue(ev2['is_error'])
        self.assertFalse(ev2['is_fail'])
        self.assertTrue(ev2['is_spec1'])
        self.assertTrue(ev2['receipt']['ws_spec1_filled'])
        # Idempotent second evaluation must yield identical state
        ev2_again = evaluate_package_ws(policy, ev2['receipt'])
        self.assertEqual((ev2_again['is_error'], ev2_again['is_fail'], ev2_again['is_spec1']), (True, False, True))

        # 3. Nominal bypass package is NOT replaced or flagged by W/S gate
        ev3 = evaluate_package_ws(policy, {'use_nominal': True, 'min_width_um': 5.0, 'min_spacing_um': 5.0})
        self.assertFalse(ev3['is_error'])
        self.assertFalse(ev3['is_fail'])
        self.assertFalse(ev3['is_spec1'])

    def test_partial_ws_formatting_receipt_check_and_multi_top_original_cell(self):
        # Audit #7: partial W/S must format available side rather than '--/--'
        self.assertEqual(format_ws_pair(8.0, None), '8.00/--')
        self.assertEqual(format_ws_pair(None, 9.25), '--/9.25')
        self.assertEqual(format_ws_pair(None, None), '--/--')
        # Audit #3: null values must NOT satisfy active gate dimensions
        policy = normalize_ws_gate({'enabled': True, 'width_um': 15.0, 'spacing_um': 15.0})
        self.assertFalse(receipt_has_required_ws(policy, {'min_width_um': None, 'min_spacing_um': None}))
        self.assertFalse(receipt_has_required_ws(policy, {'min_width_um': 12.0, 'min_spacing_um': None}))
        self.assertTrue(receipt_has_required_ws(policy, {'min_width_um': 12.0, 'min_spacing_um': 16.0}))
        # Audit #5: multi-top GDS with Scheme 2 'top' key + legacy roles without layer_exports excludes '不参与'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gds = root / 'multi.gds'
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            wrong = lib.new_cell('AAA_WRONG')
            wrong.add(gdstk.rectangle((0, 0), (10, 10), layer=99, datatype=0))
            right = lib.new_cell('ZZZ_TARGET')
            right.add(gdstk.rectangle((100, 200), (300, 400), layer=100, datatype=0))
            right.add(gdstk.rectangle((120, 220), (180, 240), layer=10, datatype=0))
            right.add(gdstk.rectangle((110, 210), (115, 215), layer=77, datatype=0))
            lib.write_gds(str(gds))
            proj = root / 'case.dmethod.json'
            proj.write_text(json.dumps({
                'source': 'multi.gds',
                'top': 'ZZZ_TARGET',
                'roles': {'100/0': '封装边框', '10/0': '固定RDL', '77/0': '不参与'},
            }), encoding='utf-8')
            out = gdstk.Library(unit=1e-6, precision=1e-9)
            g_orig = build_original_cell_in_library(out, proj, {})
            layers = {(p.layer, p.datatype) for p in g_orig.polygons}
            self.assertEqual(layers, {(100, 0), (10, 0)})
            # Translated by -board_origin (-100, -200) -> border starts at (0, 0)
            border = next(p for p in g_orig.polygons if p.layer == 100)
            self.assertAlmostEqual(border.bounding_box()[0][0], 0.0, places=3)
            self.assertAlmostEqual(border.bounding_box()[0][1], 0.0, places=3)


class TestV158GuiWsGate(unittest.TestCase):
    def setUp(self):
        self.app = _ensure_qapp()
        self.win = Window()

    def tearDown(self):
        self.win.timer.stop()
        self.win.close()
        self.app.processEvents()

    def test_controls_visibility_precision_all_backends_and_progress_bar(self):
        self.assertEqual(self.win.ws_gate_enabled.text(), '线宽/线距卡控策略')
        self.assertFalse(self.win.ws_gate_enabled.isChecked())
        self.assertTrue(self.win.ws_gate_params_row.isHidden())
        self.assertTrue(self.win.ws_gate_spec1_box.isHidden())
        self.assertEqual(self.win.ws_gate_strategy.count(), 2)
        self.assertEqual(self.win.ws_gate_strategy.itemText(0), '无')
        self.assertEqual(self.win.ws_gate_strategy.itemText(1), '超出规格1自动填充原始图形')
        for spin in (
            self.win.ws_gate_width,
            self.win.ws_gate_spacing,
            self.win.ws_gate_spec1_width,
            self.win.ws_gate_spec1_spacing,
        ):
            self.assertEqual(spin.decimals(), 2)

        # Universal across ALL 3 backends
        for backend in (BACKEND_DIE_SHIFT, BACKEND_LAYER, BACKEND_DIE_WARP):
            self.win.backend_combo.setCurrentText(backend)
            self.app.processEvents()
            self.assertTrue(self.win.ws_gate_enabled.isEnabled())
            self.assertFalse(self.win.ws_gate_enabled.isHidden())

        # Enable checkbox -> params row shows, spec1 stays hidden under '无'
        self.win.ws_gate_enabled.setChecked(True)
        self.app.processEvents()
        self.assertFalse(self.win.ws_gate_params_row.isHidden())
        self.assertTrue(self.win.ws_gate_spec1_box.isHidden())
        self.assertNotIn('超规格1', self.win.progress.label(0.0))

        # Switch strategy -> spec1 box shows AND progress bar shows 超规格1 right after FAIL
        idx = self.win.ws_gate_strategy.findData(STRATEGY_SPEC1_FILL_ORIGINAL)
        self.win.ws_gate_strategy.setCurrentIndex(idx)
        self.app.processEvents()
        self.assertFalse(self.win.ws_gate_spec1_box.isHidden())
        self.win.log({
            'package_count': True,
            'current': 5,
            'total': 10,
            'published': False,
            'error_packages': 4,
            'failed_packages': 1,
            'spec1_packages': 2,
            'show_spec1': True,
            'min_width_um': 11.51,
            'min_spacing_um': 12.12,
        })
        bar_text = self.win.progress.label(0.5)
        self.assertIn('ERROR 4 · FAIL 1 · 超规格1 2 · W/S:11.51/12.12', bar_text)

        # Busy / spinner locks all W/S gate controls; unlock restores them
        self.win.busy(True)
        self.assertFalse(self.win.ws_gate_enabled.isEnabled())
        self.assertFalse(self.win.ws_gate_strategy.isEnabled())
        self.assertFalse(self.win.ws_gate_spec1_width.isEnabled())
        self.win.busy(False)
        self.assertTrue(self.win.ws_gate_enabled.isEnabled())
        self.assertTrue(self.win.ws_gate_strategy.isEnabled())
        self.assertTrue(self.win.ws_gate_spec1_width.isEnabled())

    def test_controls_persistence_roundtrip(self):
        self.win.ws_gate_enabled.setChecked(True)
        self.win.ws_gate_strategy.setCurrentIndex(self.win.ws_gate_strategy.findData(STRATEGY_SPEC1_FILL_ORIGINAL))
        self.win.ws_gate_width.setValue(15.25)
        self.win.ws_gate_spacing.setValue(14.50)
        self.win.ws_gate_spec1_width.setValue(10.75)
        self.win.ws_gate_spec1_spacing.setValue(9.80)
        saved = self.win.controls()['ws_gate']
        self.assertEqual(saved, {
            'enabled': True,
            'strategy': STRATEGY_SPEC1_FILL_ORIGINAL,
            'width_um': 15.25,
            'spacing_um': 14.5,
            'spec1_width_um': 10.75,
            'spec1_spacing_um': 9.8,
        })
        self.win.set_ws_gate_config(None)
        self.assertFalse(self.win.ws_gate_enabled.isChecked())
        self.win.set_ws_gate_config(saved)
        self.assertTrue(self.win.ws_gate_enabled.isChecked())
        self.assertEqual(self.win.ws_gate_strategy.currentData(), STRATEGY_SPEC1_FILL_ORIGINAL)
        self.assertAlmostEqual(self.win.ws_gate_width.value(), 15.25, places=2)
        self.assertAlmostEqual(self.win.ws_gate_spec1_spacing.value(), 9.80, places=2)


class TestV158Scheme1EndToEnd(unittest.TestCase):
    def _run_case(self, *, create_cells, omit_error_packages, comp_um=1.0):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board_origin = (100.0, 200.0)
            project_path, gds_path = _build_synthetic_project(
                root, board_origin=board_origin, export_extra=False, comp_um=comp_um,
            )
            ws_dir = root / 'RealData'
            (ws_dir / 'Excel').mkdir(parents=True)
            (ws_dir / 'Tasks').mkdir(parents=True)
            (ws_dir / 'Output').mkdir(parents=True)
            excel_path = ws_dir / 'Excel' / 'data.xlsx'
            pkg_rows = [
                ('P1', 0.0, 0.0, 1.0, 0.0, 0.0),      # clean
                ('P2', 500.0, 0.0, 2.0, 0.0, 0.0),    # backend DRC + primary W/S violation (must NOT double count!)
                ('P3', 1000.0, 0.0, 3.0, 0.0, 0.0),   # backend clean + primary W/S violation -> ERROR only
                ('P4', 1500.0, 0.0, 4.0, 0.0, 0.0),   # backend FAIL + Spec 1 violation -> ERROR + Spec1, NOT FAIL!
                ('P5', 2000.0, 0.0, 5.0, 0.0, 0.0),   # backend clean + Spec 1 violation -> ERROR + Spec1, NOT FAIL!
                ('P6', 2500.0, 0.0, 6.0, 0.0, 0.0),   # backend FAIL, W/S clean -> ERROR + FAIL, NOT Spec1!
            ]
            _write_synthetic_excel(excel_path, pkg_rows)
            db_path = ws_dir / 'Tasks' / 'task.sqlite'
            out_path = ws_dir / 'Output' / 'panel.oas'
            import_files([str(excel_path)], db_path, 1, 1, threading.Event(), lambda _: None)

            pkg_specs = {
                'Package_000000001': {'w': 20.0, 's': 20.0, 'drc': 0, 'fail': False},
                'Package_000000002': {'w': 14.0, 's': 20.0, 'drc': 2, 'fail': False},
                'Package_000000003': {'w': 13.0, 's': 20.0, 'drc': 0, 'fail': False},
                'Package_000000004': {'w': 8.0, 's': 20.0, 'drc': 1, 'fail': True},
                'Package_000000005': {'w': 9.0, 's': 20.0, 'drc': 0, 'fail': False},
                'Package_000000006': {'w': 20.0, 's': 20.0, 'drc': 0, 'fail': True},
            }
            transport = _FakeScheme1Transport(project_path, gds_path, board_origin, pkg_specs)
            ws_gate = {
                'enabled': True,
                'strategy': STRATEGY_SPEC1_FILL_ORIGINAL,
                'width_um': 15.0,
                'spacing_um': 15.0,
                'spec1_width_um': 10.0,
                'spec1_spacing_um': 10.0,
            }
            progress_events = []
            # Prove ZERO redundant W/S recomputation when receipts already provide W/S!
            with mock.patch('die_shift_studio.drc_ws.measure_layout_packages_ws', side_effect=AssertionError('redundant W/S scan!')):
                result = Runner(
                    db_path, transport.endpoint, project_path, out_path,
                    workers=1, retries=0, transport=transport,
                    create_cells=create_cells, compress_output=False,
                    omit_error_packages=omit_error_packages,
                    ws_gate=ws_gate,
                    progress=progress_events.append,
                ).run()

            # Exact zero-double-count invariants
            self.assertEqual(result['state'], 'completed')
            self.assertEqual(result['issue_packages'], 5)      # P2, P3, P4, P5, P6
            self.assertEqual(result['failed_packages'], 1)     # P6 only (P4 replaced by G_ORIGINAL!)
            self.assertEqual(result['spec1_packages'], 2)      # P4, P5
            # Final progress event carries exact live counters
            pkg_events = [e for e in progress_events if isinstance(e, dict) and e.get('package_count')]
            last_ev = pkg_events[-1]
            self.assertEqual(last_ev['error_packages'], 5)
            self.assertEqual(last_ev['failed_packages'], 1)
            self.assertEqual(last_ev['spec1_packages'], 2)
            self.assertTrue(last_ev['show_spec1'])

            # SQLite filter & *_ERROR.xlsx consistency
            with sqlite3.connect(db_path) as db:
                err_cells = [r[0] for r in db.execute(f'select cell from packages where {ERROR_FILTER_WHERE} order by seq')]
                fail_cells = [r[0] for r in db.execute(f'select cell from packages where {FAIL_FILTER_WHERE} order by seq')]
                spec1_cells = [r[0] for r in db.execute(f'select cell from packages where {SPEC1_FILTER_WHERE} order by seq')]
                self.assertEqual(err_cells, ['Package_000000002', 'Package_000000003', 'Package_000000004', 'Package_000000005', 'Package_000000006'])
                self.assertEqual(fail_cells, ['Package_000000006'])
                self.assertEqual(spec1_cells, ['Package_000000004', 'Package_000000005'])
                # Table row formatting displays Spec-1 label cleanly
                p4_row = db.execute("select seq,package,cell,state,result,payload from packages where cell='Package_000000004'").fetchone()
                formatted = format_task_table_row(p4_row, {}, (0.0, 0.0))
                self.assertIn('超规格1', formatted[6])
                self.assertIn('共享原始图形', formatted[6])
            # Verify GUI table filters: 筛选ERROR shows all 5 ERROR rows; 筛选FAIL shows ONLY P6 (excludes Spec-1 P4!)
            app = _ensure_qapp()
            win = Window()
            try:
                win.database.setText(str(db_path))
                win.filter_error.setChecked(True)
                app.processEvents()
                self.assertEqual(win.table.rowCount(), 5)
                win.filter_fail.setChecked(True)
                app.processEvents()
                self.assertFalse(win.filter_error.isChecked())
                self.assertEqual(win.table.rowCount(), 1)
                self.assertEqual(win.table.item(0, 0).text(), 'P6')
            finally:
                win.timer.stop()
                win.close()
                app.processEvents()
            from RealDataAnalyse.excel import error_excel_path, export_error_excel
            self.assertEqual(result['error_excel'], '')
            self.assertFalse(error_excel_path(out_path).exists())
            self.assertTrue(Path(result['yield_excel']).is_file())
            err_xlsx, _ = export_error_excel(db_path, out_path)
            self.assertTrue(err_xlsx.is_file())
            wb = openpyxl.load_workbook(err_xlsx, read_only=True)
            sheet_rows = list(wb.active.iter_rows(values_only=True))
            wb.close()
            self.assertEqual(len(sheet_rows) - 1, 5)  # Header + 5 unique ERROR packages

            # Verify OAS structure: ONE shared G_ORIGINAL cell, exact coordinates, compensation, export_layers, discarded markers
            lib = gdstk.read_oas(str(out_path))
            orig_cells = [c for c in lib.cells if c.name == ORIGINAL_CELL_NAME]
            self.assertEqual(len(orig_cells), 1, 'All Spec-1 packages MUST share exactly ONE G_ORIGINAL cell')
            g_orig = orig_cells[0]
            orig_layers = {(p.layer, p.datatype) for p in g_orig.polygons}
            self.assertIn((10, 0), orig_layers)
            self.assertIn((100, 0), orig_layers)
            self.assertNotIn((30, 0), orig_layers, 'Excluded export layer 30/0 must NOT appear in G_ORIGINAL')
            # Verify layer_compensation (+1.0 um on 10/0) expanded the 20 um bar to 22 um (20 + 2*1.0)!
            rdl_polys = [p for p in g_orig.polygons if p.layer == 10]
            self.assertEqual(len(rdl_polys), 2)
            bar_heights = sorted(round(p.bounding_box()[1][1] - p.bounding_box()[0][1], 3) for p in rdl_polys)
            self.assertEqual(bar_heights, [20.0 + 2.0 * comp_um, 20.0 + 2.0 * comp_um])

            top = next(c for c in lib.top_level() if c.name == 'TopCell')
            if create_cells:
                # Package_000000004 and Package_000000005 are thin wrappers referencing G_ORIGINAL
                for cell_name, expected_x in (('Package_000000004', 1500.0), ('Package_000000005', 2000.0)):
                    ref = next(r for r in top.references if r.cell_name == cell_name)
                    self.assertAlmostEqual(ref.origin[0], expected_x, places=3)
                    self.assertAlmostEqual(ref.origin[1], 0.0, places=3)
                    wrapper = ref.cell
                    self.assertEqual([r.cell_name for r in wrapper.references], [ORIGINAL_CELL_NAME])
                    self.assertEqual(len(wrapper.polygons), 0, 'Reconstructed copper & diagnostic markers must be discarded')
            else:
                # Flattened output: G_ORIGINAL referenced directly twice on TopCell at (1500, 0) & (2000, 0)!
                orig_refs = [r for r in top.references if r.cell_name == ORIGINAL_CELL_NAME]
                self.assertEqual(len(orig_refs), 2)
                ref_xs = sorted(round(r.origin[0], 3) for r in orig_refs)
                self.assertEqual(ref_xs, [1500.0, 2000.0])
                # No Package_* wrappers left on TopCell
                self.assertFalse(any(r.cell_name.startswith('Package_') for r in top.references))

            # Inspect flattened world polygons at each package x-slot
            all_polys = top.get_polygons(apply_repetitions=True, include_paths=True, depth=None)
            def _layers_in_slot(slot_x):
                return {
                    (p.layer, p.datatype)
                    for p in all_polys
                    if (slot_x - 10.0) <= p.bounding_box()[0][0] <= (slot_x + 210.0)
                }
            # P4 & P5 slots: have original (100/0 border + 10/0 RDL), NO marker layer 55/0, NO diagnostic 900/901/902!
            for sx in (1500.0, 2000.0):
                slot_layers = _layers_in_slot(sx)
                self.assertIn((10, 0), slot_layers)
                self.assertIn((100, 0), slot_layers)
                self.assertNotIn((55, 0), slot_layers, 'Reconstructed geometry must be completely discarded at Spec-1 slot')
                self.assertNotIn((900, 0), slot_layers, 'ERROR marker must be cleared at Spec-1 slot')
                self.assertNotIn((901, 0), slot_layers, 'ERROR2 marker must be cleared at Spec-1 slot')
                self.assertNotIn((902, 0), slot_layers, 'FAIL border must be cleared at Spec-1 slot')
            # P1 (clean) always present
            self.assertIn((55, 0), _layers_in_slot(0.0))
            if omit_error_packages:
                # Non-Spec1 ERROR/FAIL slots (P2, P3, P6) omitted -> empty! Spec-1 slots (P4, P5) KEPT!
                for sx in (500.0, 1000.0, 2500.0):
                    self.assertEqual(_layers_in_slot(sx), set(), f'Slot {sx} should be omitted')
            else:
                # P6 retains FAIL marker on 902/0
                self.assertIn((902, 0), _layers_in_slot(2500.0))

    def test_scheme1_create_cells_true(self):
        self._run_case(create_cells=True, omit_error_packages=False)

    def test_scheme1_create_cells_false_and_omit_error_packages(self):
        self._run_case(create_cells=False, omit_error_packages=True)


class TestV158Scheme2LayerRunner(unittest.TestCase):
    def test_scheme2_pure_rigid_o1_ws_and_spec1_shared_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board_origin = (50.0, 80.0)
            project_path, gds_path = _build_synthetic_project(root, board_origin=board_origin, export_extra=False)
            ws_dir = root / 'RealData'
            (ws_dir / 'Excel').mkdir(parents=True)
            (ws_dir / 'Tasks').mkdir(parents=True)
            (ws_dir / 'Output').mkdir(parents=True)
            excel_path = ws_dir / 'Excel' / 'data.xlsx'
            _write_synthetic_excel(excel_path, [
                ('P1', 0.0, 0.0, 1.0, 0.0, 0.0),
                ('P2', 400.0, 0.0, 2.0, 0.0, 0.0),
                ('P3', 800.0, 0.0, 3.0, 0.0, 0.0),
            ])
            db_path = ws_dir / 'Tasks' / 'task.sqlite'
            out_path = ws_dir / 'Output' / 'layer_panel.oas'
            import_files([str(excel_path)], db_path, 1, 1, threading.Event(), lambda _: None)

            # Source RDL bars have width=20, spacing=20 -> O(1) pure-rigid _source_ws is (20.0, 20.0)!
            # Put narrow Spec-1 P1 FIRST (W=8.0 lowers panel min_width_um to 8.0), then P2 & P3 WITHOUT receipt W/S
            # to prove Audit #1: P2 & P3 MUST read _source_ws=(20,20) instead of contaminated panel min_width_um=8.0!
            pkg_specs = {
                'Package_000000001': {'fail': True, 'w': 8.0, 's': 20.0},  # Spec 1 violation (< 10) -> Spec1 + ERROR, NOT FAIL!
                'Package_000000002': {'fail': False},                      # O(1) _source_ws (20,20) >= 15 -> PASS (NOT contaminated!)
                'Package_000000003': {'fail': True},                       # O(1) _source_ws (20,20) >= 15, backend FAIL -> ERROR + FAIL!
            }
            fake = _FakeScheme2Transport(project_path, gds_path, board_origin, pkg_specs)
            ws_gate = {
                'enabled': True,
                'strategy': STRATEGY_SPEC1_FILL_ORIGINAL,
                'width_um': 15.0,
                'spacing_um': 15.0,
                'spec1_width_um': 10.0,
                'spec1_spacing_um': 10.0,
            }
            with mock.patch('RealDataAnalyse.layer_runner.connect', return_value=(fake, fake.request('info')['result'], False)), \
                    mock.patch('die_shift_studio.drc_ws.measure_layout_packages_ws', side_effect=AssertionError('should reuse O(1) source W/S!')):
                result = Runner(
                    db_path, fake.endpoint, project_path, out_path,
                    workers=1, retries=0, backend=BACKEND_LAYER,
                    create_cells=False, omit_error_packages=True,
                    ws_gate=ws_gate,
                ).run()

            self.assertEqual(result['state'], 'completed')
            self.assertEqual(result['issue_packages'], 2)   # P1 (Spec1) + P3 (FAIL); P2 MUST PASS!
            self.assertEqual(result['failed_packages'], 1)  # P3 only
            self.assertEqual(result['spec1_packages'], 1)   # P1 only
            lib = gdstk.read_oas(str(out_path))
            orig_cells = [c for c in lib.cells if c.name == ORIGINAL_CELL_NAME]
            self.assertEqual(len(orig_cells), 1)
            top = next(c for c in lib.top_level() if c.name == 'TopCell')
            orig_refs = [r for r in top.references if r.cell_name == ORIGINAL_CELL_NAME]
            self.assertEqual(len(orig_refs), 1)
            self.assertAlmostEqual(orig_refs[0].origin[0], 0.0, places=3)
            self.assertAlmostEqual(orig_refs[0].origin[1], 0.0, places=3)
            # P3 was omitted by omit_error_packages, P1 kept G_ORIGINAL (no 55/0 reconstructed marker!), P2 kept 55/0!
            all_polys = top.get_polygons(apply_repetitions=True, include_paths=True, depth=None)
            p1_layers = {(p.layer, p.datatype) for p in all_polys if -10.0 <= p.bounding_box()[0][0] <= 210.0}
            p2_layers = {(p.layer, p.datatype) for p in all_polys if 390.0 <= p.bounding_box()[0][0] <= 610.0}
            p3_layers = {(p.layer, p.datatype) for p in all_polys if 790.0 <= p.bounding_box()[0][0] <= 1010.0}
            self.assertIn((10, 0), p1_layers)
            self.assertNotIn((55, 0), p1_layers)
            self.assertNotIn((902, 0), p1_layers)
            self.assertIn((55, 0), p2_layers)
            self.assertEqual(p3_layers, set())


class TestV158Scheme3DieWarpFallback(unittest.TestCase):
    def test_scheme3_single_pass_fallback_ws_and_spec1_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board_origin = (100.0, 200.0)
            project_path, gds_path = _build_synthetic_project(root, board_origin=board_origin, export_extra=False)
            ws_dir = root / 'RealData'
            (ws_dir / 'Excel').mkdir(parents=True)
            (ws_dir / 'Tasks').mkdir(parents=True)
            (ws_dir / 'Output').mkdir(parents=True)
            excel_path = ws_dir / 'Excel' / 'data.xlsx'
            _write_synthetic_excel(excel_path, [
                ('P1', 0.0, 0.0, 1.0, 0.0, 0.0),      # geom width=20, spacing=20 -> PASS
                ('P2', 500.0, 0.0, 2.0, 0.0, 0.0),    # geom width=7, spacing=20 -> Spec 1 (< 10)!
                ('P3', 1000.0, 0.0, 3.0, 0.0, 0.0),   # geom width=13, spacing=20 -> Primary W/S (< 15), NOT Spec 1!
            ])
            db_path = ws_dir / 'Tasks' / 'task.sqlite'
            out_path = ws_dir / 'Output' / 'warp_panel.oas'
            import_files([str(excel_path)], db_path, 1, 1, threading.Event(), lambda _: None)

            pkg_specs = {
                'Package_000000001': {'geom_w': 20.0, 'geom_s': 20.0, 'drc': 0, 'fail': False},
                'Package_000000002': {'geom_w': 7.0, 'geom_s': 20.0, 'drc': 0, 'fail': False},
                'Package_000000003': {'geom_w': 13.0, 'geom_s': 20.0, 'drc': 0, 'fail': False},
            }
            transport = _FakeScheme1Transport(
                project_path, gds_path, board_origin, pkg_specs,
                backend=BACKEND_DIE_WARP, omit_ws=True,
            )
            ws_gate = {
                'enabled': True,
                'strategy': STRATEGY_SPEC1_FILL_ORIGINAL,
                'width_um': 15.0,
                'spacing_um': 15.0,
                'spec1_width_um': 10.0,
                'spec1_spacing_um': 10.0,
            }
            call_counter = {'n': 0}
            real_measure = measure_layout_packages_ws

            def _counting_measure(*args, **kwargs):
                call_counter['n'] += 1
                return real_measure(*args, **kwargs)

            with mock.patch('die_shift_studio.drc_ws.measure_layout_packages_ws', side_effect=_counting_measure):
                result = Runner(
                    db_path, transport.endpoint, project_path, out_path,
                    workers=1, retries=0, transport=transport,
                    backend=BACKEND_DIE_WARP, create_cells=False, compress_output=False,
                    ws_gate=ws_gate,
                ).run()

            # Single pass per segment — ZERO duplicate W/S scan!
            self.assertEqual(call_counter['n'], 1)
            self.assertEqual(result['issue_packages'], 2)   # P2 (Spec1) + P3 (Primary W/S)
            self.assertEqual(result['failed_packages'], 0)
            self.assertEqual(result['spec1_packages'], 1)   # P2 only
            self.assertAlmostEqual(result['min_width_um'], 7.0, places=2)
            lib = gdstk.read_oas(str(out_path))
            orig_cells = [c for c in lib.cells if c.name == ORIGINAL_CELL_NAME]
            self.assertEqual(len(orig_cells), 1)
            top = next(c for c in lib.top_level() if c.name == 'TopCell')
            orig_refs = [r for r in top.references if r.cell_name == ORIGINAL_CELL_NAME]
            self.assertEqual(len(orig_refs), 1)
            self.assertAlmostEqual(orig_refs[0].origin[0], 500.0, places=3)
            # P1 & P3 were cleanly dissolved to TopCell (create_cells=False), P2 has G_ORIGINAL without 55/0 marker!
            self.assertFalse(any(r.cell_name.startswith('Package_') for r in top.references))
            all_polys = top.get_polygons(apply_repetitions=True, include_paths=True, depth=None)
            p2_layers = {(p.layer, p.datatype) for p in all_polys if 490.0 <= p.bounding_box()[0][0] <= 710.0}
            self.assertIn((10, 0), p2_layers)
            self.assertNotIn((55, 0), p2_layers)

    def test_scheme3_compress_output_single_pass_with_ws_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board_origin = (100.0, 200.0)
            project_path, gds_path = _build_synthetic_project(root, board_origin=board_origin, export_extra=False)
            ws_dir = root / 'RealData'
            (ws_dir / 'Excel').mkdir(parents=True)
            (ws_dir / 'Tasks').mkdir(parents=True)
            (ws_dir / 'Output').mkdir(parents=True)
            excel_path = ws_dir / 'Excel' / 'data.xlsx'
            _write_synthetic_excel(excel_path, [
                ('P1', 0.0, 0.0, 1.0, 0.0, 0.0),      # geom width=20, spacing=20 -> PASS
                ('P2', 500.0, 0.0, 2.0, 0.0, 0.0),    # geom width=8, spacing=20 -> Spec 1 (< 10)!
            ])
            db_path = ws_dir / 'Tasks' / 'task.sqlite'
            out_path = ws_dir / 'Output' / 'warp_compressed.oas'
            import_files([str(excel_path)], db_path, 1, 1, threading.Event(), lambda _: None)

            pkg_specs = {
                'Package_000000001': {'geom_w': 20.0, 'geom_s': 20.0, 'drc': 0, 'fail': False},
                'Package_000000002': {'geom_w': 8.0, 'geom_s': 20.0, 'drc': 0, 'fail': False},
            }
            transport = _FakeScheme1Transport(
                project_path, gds_path, board_origin, pkg_specs,
                backend=BACKEND_DIE_WARP, omit_ws=True,
            )
            ws_gate = {
                'enabled': True,
                'strategy': STRATEGY_SPEC1_FILL_ORIGINAL,
                'width_um': 15.0,
                'spacing_um': 15.0,
                'spec1_width_um': 10.0,
                'spec1_spacing_um': 10.0,
            }
            call_counter = {'n': 0}
            real_measure = measure_layout_packages_ws

            def _counting_measure(*args, **kwargs):
                call_counter['n'] += 1
                return real_measure(*args, **kwargs)

            with mock.patch('die_shift_studio.drc_ws.measure_layout_packages_ws', side_effect=_counting_measure):
                result = Runner(
                    db_path, transport.endpoint, project_path, out_path,
                    workers=1, retries=0, transport=transport,
                    backend=BACKEND_DIE_WARP, create_cells=False, compress_output=True,
                    result_options={'compact': True, 'level': 3, 'optimize_drawing': False},
                    ws_gate=ws_gate,
                ).run()

            # Stage 5 rewrite() runs measure_layout_packages_ws ONCE — no separate Stage 4 fallback!
            self.assertEqual(call_counter['n'], 1)
            self.assertEqual(result['issue_packages'], 1)
            self.assertEqual(result['failed_packages'], 0)
            self.assertEqual(result['spec1_packages'], 1)
            lib = gdstk.read_oas(str(out_path))
            self.assertEqual(len([c for c in lib.cells if c.name == ORIGINAL_CELL_NAME]), 1)
            top = next(c for c in lib.top_level() if c.name == 'TopCell')
            self.assertEqual(len([r for r in top.references if r.cell_name == ORIGINAL_CELL_NAME]), 1)

    def test_scheme3_strategy_none_skips_redundant_stage6_rewrite(self):
        """Audit #6: strategy='无' + compress_output=True + create_cells=False flattens in Stage 5 without Stage 6 rewrite."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board_origin = (100.0, 200.0)
            project_path, gds_path = _build_synthetic_project(root, board_origin=board_origin, export_extra=False)
            ws_dir = root / 'RealData'
            (ws_dir / 'Excel').mkdir(parents=True)
            (ws_dir / 'Tasks').mkdir(parents=True)
            (ws_dir / 'Output').mkdir(parents=True)
            excel_path = ws_dir / 'Excel' / 'data.xlsx'
            _write_synthetic_excel(excel_path, [
                ('P1', 0.0, 0.0, 1.0, 0.0, 0.0),
                ('P2', 500.0, 0.0, 2.0, 0.0, 0.0),
            ])
            db_path = ws_dir / 'Tasks' / 'task.sqlite'
            out_path = ws_dir / 'Output' / 'warp_none.oas'
            import_files([str(excel_path)], db_path, 1, 1, threading.Event(), lambda _: None)
            pkg_specs = {
                'Package_000000001': {'geom_w': 20.0, 'geom_s': 20.0, 'drc': 0, 'fail': False},
                'Package_000000002': {'geom_w': 12.0, 'geom_s': 20.0, 'drc': 0, 'fail': False},
            }
            transport = _FakeScheme1Transport(
                project_path, gds_path, board_origin, pkg_specs,
                backend=BACKEND_DIE_WARP, omit_ws=True,
            )
            ws_gate = {'enabled': True, 'strategy': STRATEGY_NONE, 'width_um': 15.0, 'spacing_um': 15.0}
            with mock.patch('RealDataAnalyse.backend_template.merge_templates_into_oas', side_effect=AssertionError('redundant Stage 6 rewrite!')):
                result = Runner(
                    db_path, transport.endpoint, project_path, out_path,
                    workers=1, retries=0, transport=transport,
                    backend=BACKEND_DIE_WARP, create_cells=False, compress_output=True,
                    result_options={'compact': True, 'level': 3, 'optimize_drawing': False},
                    ws_gate=ws_gate,
                ).run()
            self.assertEqual(result['issue_packages'], 1)
            self.assertEqual(result['spec1_packages'], 0)
            lib = gdstk.read_oas(str(out_path))
            top = next(c for c in lib.top_level() if c.name == 'TopCell')
            self.assertFalse(any(r.cell_name.startswith('Package_') for r in top.references))


if __name__ == '__main__':
    unittest.main()
