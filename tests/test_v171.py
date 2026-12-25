"""Tests for V171:
1. All layer_definition via (过孔) & route (线路) layers — including non-reconstructed
   (reconstruct='不参与') layers — are guaranteed to appear in G_COMMON (and G_ORIGINAL)
   in the final panel OAS across Scheme 1/2/3, hierarchical & flattened, GUI & headless.
2. LiveMap zoomed-out pixel compositing & adaptive zoom tiers preserve vivid status colors
   (PASS green / ERROR amber / FAIL red / RUNNING cyan / PENDING blue / UNMEASURED slate)
   without dark-blue border obliteration at any zoom level or panel size.
"""
import json
import math
from pathlib import Path
import tempfile
import threading
import time
import unittest

import gdstk
import numpy as np
from openpyxl import Workbook

from die_shift_studio.startup_config import load_startup_config
from RealDataAnalyse.backend_template import merge_templates_into_oas
from RealDataAnalyse.excel import HEADERS as LEGACY_HEADERS, import_files
from RealDataAnalyse.headless import run_cli
from RealDataAnalyse.layer_def_common import (
    extract_border_layers_from_layer_def,
    extract_required_via_route_layers,
    has_likely_missing_via_route_layers,
    inject_missing_via_route_into_g_common,
    load_layer_definition_file,
    resolve_layer_definition,
)
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, dumps
from RealDataAnalyse.theory_coords import THEORY_SHEET_NAME
from RealDataAnalyse.ws_policy import build_original_cell_in_library


def _sample_layer_definition(*, include_non_recon=True, ubm_comp=1.5, via_top_comp=-0.5):
    layers = [
        {'layer': 127, 'datatype': 0, 'layer_key': '127/0', 'name': 'PKG_EDGE', 'function': '封装边框', 'reconstruct': '不参与', 'compensation_um': 0.0},
        {'layer': 128, 'datatype': 0, 'layer_key': '128/0', 'name': 'DIE_EDGE', 'function': '芯片边界', 'reconstruct': '不参与', 'compensation_um': 0.0},
        {'layer': 10, 'datatype': 0, 'layer_key': '10/0', 'name': 'RDL1', 'function': '线路', 'reconstruct': '固定RDL', 'compensation_um': 0.0},
        {'layer': 11, 'datatype': 0, 'layer_key': '11/0', 'name': 'VIA1', 'function': '过孔', 'reconstruct': '固定过孔', 'compensation_um': 0.0},
    ]
    if include_non_recon:
        layers.extend([
            {'layer': 12, 'datatype': 0, 'layer_key': '12/0', 'name': 'UBM_B', 'function': '线路', 'reconstruct': '不参与', 'compensation_um': ubm_comp},
            {'layer': 13, 'datatype': 0, 'layer_key': '13/0', 'name': 'VIA_TOP', 'function': '过孔', 'reconstruct': '不参与', 'compensation_um': via_top_comp},
            {'layer': 99, 'datatype': 0, 'layer_key': '99/0', 'name': 'AUX_MARK', 'function': '定位标记', 'reconstruct': '不参与', 'compensation_um': 0.0},
        ])
    return {'schema': 'plp_layer_definition.v1', 'source_file': 'pkg.gds', 'top_cell': 'TOP', 'layers': layers}


def _make_source_gds(path, *, include_non_recon_geom=True):
    """Create a 1000x1000 package with nonzero origin (100, 200) -> package_center (600, 700)."""
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    lib.layer_names = {
        (127, 0): ('PKG_EDGE', ''),
        (128, 0): ('DIE_EDGE', ''),
        (10, 0): ('RDL1', ''),
        (11, 0): ('VIA1', ''),
        (12, 0): ('UBM_B', ''),
        (13, 0): ('VIA_TOP', ''),
        (99, 0): ('AUX_MARK', ''),
    }
    top = lib.new_cell('TOP')
    # Package border 127/0: [100..1100] x [200..1200]
    top.add(gdstk.rectangle((100.0, 200.0), (1100.0, 1200.0), layer=127, datatype=0))
    # Two dies 128/0
    top.add(gdstk.rectangle((200.0, 400.0), (450.0, 900.0), layer=128, datatype=0))
    top.add(gdstk.rectangle((650.0, 400.0), (900.0, 900.0), layer=128, datatype=0))
    # Reconstructed/exported RDL 10/0 and Via 11/0
    top.add(gdstk.rectangle((250.0, 500.0), (850.0, 620.0), layer=10, datatype=0))
    top.add(gdstk.rectangle((300.0, 530.0), (360.0, 590.0), layer=11, datatype=0))
    if include_non_recon_geom:
        # Non-reconstructed upper route 12/0: local [300..500] x [600..700]
        top.add(gdstk.rectangle((400.0, 800.0), (600.0, 900.0), layer=12, datatype=0))
        # Non-reconstructed upper via 13/0: local [350..410] x [620..680]
        top.add(gdstk.rectangle((450.0, 820.0), (510.0, 880.0), layer=13, datatype=0))
    # Non-via/route auxiliary marker 99/0 (must NOT be auto-injected into G_COMMON)
    top.add(gdstk.rectangle((120.0, 220.0), (160.0, 260.0), layer=99, datatype=0))
    lib.write_gds(str(path))
    return path


def _make_dshift_project(root, *, embed_layer_def=True, ubm_comp=1.5, via_top_comp=-0.5, include_non_recon_geom=True):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    gds_path = _make_source_gds(root / 'pkg.gds', include_non_recon_geom=include_non_recon_geom)
    proj_path = root / 'demo.dshift.json'
    proj_data = {
        'gds_path': gds_path.name,
        'top_cell': 'TOP',
        'parameters': {'min_width_um': 10.0, 'min_spacing_um': 10.0},
        'roles': {
            '127/0': '封装边框',
            '128/0': '芯片边界',
            '10/0': '固定RDL',
            '11/0': '固定过孔',
            '12/0': '不参与',
            '13/0': '不参与',
            '99/0': '不参与',
        },
        'layer_exports': {
            '10/0': True, '11/0': True, '12/0': False, '13/0': False,
            '127/0': False, '128/0': False, '99/0': False,
        },
    }
    if embed_layer_def:
        proj_data['layer_definition'] = _sample_layer_definition(
            include_non_recon=True, ubm_comp=ubm_comp, via_top_comp=via_top_comp,
        )
    proj_path.write_text(json.dumps(proj_data, ensure_ascii=False, indent=2), encoding='utf-8')
    server_info = {
        'ready': True,
        'project': str(proj_path),
        'source': str(gds_path),
        'top_cell': 'TOP',
        'die_count': 2,
        'board_bounds_um': [100.0, 200.0, 1100.0, 1200.0],
        'dies': [
            {'index': 1, 'center_um': [325.0, 650.0], 'bounds_um': [200.0, 400.0, 450.0, 900.0]},
            {'index': 2, 'center_um': [775.0, 650.0], 'bounds_um': [650.0, 400.0, 900.0, 900.0]},
        ],
    }
    return proj_path, gds_path, server_info


def _write_legacy_measurement_xlsx(path, die_index, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Measurements'
    ws.append(LEGACY_HEADERS)
    for pkg_id, dx, dy, ang, px, py in rows:
        ws.append([pkg_id, die_index, dx, dy, ang, px, py, None, None])
    wb.save(path)
    wb.close()


def _write_pkg_coords_xlsx(path, rows):
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title=THEORY_SHEET_NAME)
    headers = [
        'package_id', 'quadrant', 'row', 'col', 'quad_row', 'quad_col',
        'package_x_um', 'package_y_um', 'center_x_um', 'center_y_um',
        'width_um', 'height_um', 'center_x_mm', 'center_y_mm',
        'is_pkg_ref', 'die_count',
        'die1_center_x_um', 'die1_center_y_um', 'die1_center_x_mm', 'die1_center_y_mm',
        'die2_center_x_um', 'die2_center_y_um', 'die2_center_x_mm', 'die2_center_y_mm',
    ]
    ws.append(headers)
    for r in rows:
        px, py = float(r['package_x_um']), float(r['package_y_um'])
        cx, cy = px + 500.0, py + 500.0
        ws.append([
            r['package_id'], 1, int(r.get('row', 0)), int(r.get('col', 0)),
            int(r.get('row', 0)), int(r.get('col', 0)),
            px, py, cx, cy, 1000.0, 1000.0, cx / 1000.0, cy / 1000.0, 0, 2,
            px + 225.0, py + 450.0, (px + 225.0) / 1000.0, (py + 450.0) / 1000.0,
            px + 675.0, py + 450.0, (px + 675.0) / 1000.0, (py + 450.0) / 1000.0,
        ])
    wb.save(path)
    wb.close()


class _FakePanelTransport:
    """In-memory mock transport emulating Scheme 1 (DieShiftAnalyze) or Scheme 3 (DieWarpStudio) OAS frames."""

    def __init__(self, project_path, server_info, *, backend='DieShiftAnalyze',
                 emit_g_common=True, fail_cells=(), drc_cells=(), ws_by_cell=None):
        self.backend = backend
        self.project_path = str(Path(project_path).resolve())
        self.server_info = dict(server_info)
        self.emit_g_common = bool(emit_g_common)
        self.fail_cells = set(fail_cells)
        self.drc_cells = set(drc_cells)
        self.ws_by_cell = dict(ws_by_cell or {})
        self.out_dir = None
        self.batch_id = None
        self.batch_owner = None
        self.batch_filename = None
        self.create_cells = True
        self.compress_output = None
        self.submitted = []
        self._task_seq = 0
        self._results = {}

    def alive(self):
        return True

    def request(self, command, args=None, **kwargs):
        args = args or {}
        if command == 'info':
            return {
                'result': dict(
                    self.server_info,
                    instance_id=f'fake-{self.backend}',
                    session_identity=f'fake-session-{self.backend}',
                    version='V171',
                    backend=self.backend,
                    running=[],
                    batch=self.batch_id,
                    batch_owner=self.batch_owner,
                )
            }
        if command == 'project.open':
            return {'result': self.server_info}
        if command == 'session.prepare':
            return {'result': {'ok': True}}
        if command == 'output.configure':
            self.out_dir = Path(args['output_directory'])
            self.out_dir.mkdir(parents=True, exist_ok=True)
            return {'result': {'ok': True}}
        if command == 'batch.begin':
            self.batch_id = 'batch-1'
            self.batch_owner = args.get('client_id')
            self.batch_filename = args['filename']
            self.create_cells = bool(args.get('create_cells', True))
            self.compress_output = args.get('compress_output')
            self.submitted = []
            return {
                'result': {
                    'batch_id': self.batch_id,
                    'threads': 1,
                    'queue_limit': 4,
                    'create_cells': self.create_cells,
                    'compress_output': self.compress_output,
                    'output_policy': args.get('output_policy', 'omit_failed_regions'),
                    'error_layer': {'layer': 900, 'datatype': 0, 'name': 'ERROR'},
                    'error2_layer': {'layer': 901, 'datatype': 0, 'name': 'ERROR2'},
                    'failure_layer': {'layer': 902, 'datatype': 0, 'name': 'FAIL'},
                }
            }
        if command in ('batch.submit', 'package.submit'):
            self._task_seq += 1
            tid = f't-{self._task_seq}'
            cell_name = args['cell']
            pos = tuple(float(v) for v in args['position_um'])
            self.submitted.append((cell_name, pos))
            is_fail = cell_name in self.fail_cells
            is_drc = cell_name in self.drc_cells
            mw, ms = self.ws_by_cell.get(cell_name, (25.0, 25.0))
            self._results[tid] = {
                'cell': cell_name,
                'position_um': list(pos),
                'failed_packages': 1 if is_fail else 0,
                'connection_failure_count': 1 if is_fail else 0,
                'drc_count': 1 if is_drc else 0,
                'error_rectangles': 1 if is_drc else 0,
                'error2_rectangles': 0,
                'min_width_um': mw,
                'min_spacing_um': ms,
                'fixed_rdl_drc_checked': True,
                'use_nominal': False,
                'skip_drc': False,
            }
            return {'status': 'accepted', 'task_id': tid}
        if command == 'batch.end':
            self._task_seq += 1
            tid = f'end-{self._task_seq}'
            out_oas = self.out_dir / self.batch_filename
            b = self.server_info['board_bounds_um']
            ox, oy = float(b[0]), float(b[1])
            cx_pkg = 0.5 * (float(b[0]) + float(b[2]))
            cy_pkg = 0.5 * (float(b[1]) + float(b[3]))

            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            lib.layer_names = {(10, 0): ('RDL1', ''), (11, 0): ('VIA1', '')}
            top = lib.new_cell('TopCell')

            g_common = None
            if self.emit_g_common:
                g_common = lib.new_cell('G_COMMON')
                if self.backend == 'DieShiftAnalyze':
                    # DieShiftAnalyze G_COMMON frame: P_source - package_center
                    g_common.add(gdstk.rectangle((300.0 - cx_pkg, 530.0 - cy_pkg), (360.0 - cx_pkg, 590.0 - cy_pkg), layer=11, datatype=0))
                else:
                    # DieWarpStudio G_COMMON frame: P_source
                    g_common.add(gdstk.rectangle((300.0, 530.0), (360.0, 590.0), layer=11, datatype=0))

            failed_cnt = 0
            for cname, (px, py) in self.submitted:
                is_fail = cname in self.fail_cells
                if is_fail:
                    failed_cnt += 1
                shift_x, shift_y = px - ox, py - oy
                if self.create_cells:
                    pcell = lib.new_cell(cname)
                    pcell.add(gdstk.rectangle((250.0, 500.0), (850.0, 620.0), layer=10, datatype=0))
                    if g_common is not None:
                        if self.backend == 'DieShiftAnalyze':
                            pcell.add(gdstk.Reference(g_common, origin=(cx_pkg, cy_pkg)))
                        else:
                            pcell.add(gdstk.Reference(g_common, origin=(0.0, 0.0)))
                    else:
                        pcell.add(gdstk.rectangle((300.0, 530.0), (360.0, 590.0), layer=11, datatype=0))
                    if is_fail:
                        pcell.add(gdstk.rectangle((100.0, 200.0), (1100.0, 1200.0), layer=902, datatype=0))
                    top.add(gdstk.Reference(pcell, origin=(shift_x, shift_y)))
                else:
                    top.add(gdstk.rectangle((250.0 + shift_x, 500.0 + shift_y), (850.0 + shift_x, 620.0 + shift_y), layer=10, datatype=0))
                    if g_common is not None:
                        if self.backend == 'DieShiftAnalyze':
                            top.add(gdstk.Reference(g_common, origin=(cx_pkg + shift_x, cy_pkg + shift_y)))
                        else:
                            top.add(gdstk.Reference(g_common, origin=(shift_x, shift_y)))
                    else:
                        top.add(gdstk.rectangle((300.0 + shift_x, 530.0 + shift_y), (360.0 + shift_x, 590.0 + shift_y), layer=11, datatype=0))
                    if is_fail:
                        top.add(gdstk.rectangle((100.0 + shift_x, 200.0 + shift_y), (1100.0 + shift_x, 1200.0 + shift_y), layer=902, datatype=0))

            lib.write_oas(str(out_oas), validation=None)
            self.batch_id = None
            self.batch_owner = None
            receipt = {
                'path': str(out_oas),
                'bytes': out_oas.stat().st_size,
                'cells': len(self.submitted),
                'create_cells': self.create_cells,
                'compress_output': self.compress_output,
                'nominal_packages': 0,
                'failed_packages': failed_cnt,
                'error_packages': sum(1 for c, _ in self.submitted if c in self.drc_cells),
                'error_rectangles': sum(1 for c, _ in self.submitted if c in self.drc_cells),
                'error2_rectangles': 0,
                'discarded_subgrid_fragments': 0,
                'error_layer': {'layer': 900, 'datatype': 0, 'name': 'ERROR'},
                'error2_layer': {'layer': 901, 'datatype': 0, 'name': 'ERROR2'},
                'failure_layer': {'layer': 902, 'datatype': 0, 'name': 'FAIL'},
            }
            self._results[tid] = receipt
            return {'status': 'accepted', 'task_id': tid}
        if command in ('batch.cancel', 'compute.cancel'):
            self.batch_id = None
            self.batch_owner = None
            return {'result': {'ok': True}}
        raise AssertionError(f'Unexpected command: {command}')

    def wait_task(self, task_id, stop=None, timeout=0, **kwargs):
        return self._results[task_id]


def _world_bboxes_by_layer(oas_path):
    lib = gdstk.read_oas(str(oas_path))
    top, = lib.top_level()
    out = {}
    for p in top.get_polygons(apply_repetitions=True, include_paths=True, depth=None):
        bb = p.bounding_box()
        if bb is None:
            continue
        out.setdefault((int(p.layer), int(p.datatype)), []).append(
            (round(float(bb[0][0]), 3), round(float(bb[0][1]), 3),
             round(float(bb[1][0]), 3), round(float(bb[1][1]), 3))
        )
    for k in out:
        out[k].sort()
    return lib, top, out


class TestV171LayerDefResolution(unittest.TestCase):
    def test_resolution_priority_and_extraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'JobA'
            proj_path, _, _ = _make_dshift_project(root, embed_layer_def=True)
            embedded_ld = _sample_layer_definition(ubm_comp=1.5)

            # 1) Embedded in .dshift.json
            ld, src = resolve_layer_definition(proj_path, project_root=root)
            self.assertEqual(src, proj_path.name)
            vr = extract_required_via_route_layers(ld)
            self.assertEqual([r['layer_key'] for r in vr], ['10/0', '11/0', '12/0', '13/0'])
            self.assertEqual(extract_border_layers_from_layer_def(ld), {(127, 0)})
            self.assertTrue(has_likely_missing_via_route_layers(proj_path, vr))

            # 2) Discovered *.layerdef.json in RealDataAnalyse/LayerDef/ beats embedded project JSON
            ld_dir = root / 'RealDataAnalyse' / 'LayerDef'
            ld_dir.mkdir(parents=True, exist_ok=True)
            staged = ld_dir / 'panel_sideA.layerdef.json'
            staged_ld = _sample_layer_definition(ubm_comp=2.25)
            staged.write_text(json.dumps(staged_ld), encoding='utf-8')
            ld2, src2 = resolve_layer_definition(proj_path, project_root=root)
            self.assertEqual(src2, staged.name)
            vr2 = extract_required_via_route_layers(ld2)
            self.assertAlmostEqual(next(r['compensation_um'] for r in vr2 if r['layer_key'] == '12/0'), 2.25)

            # 3) Explicit dict beats discovered file
            explicit_ld = _sample_layer_definition(ubm_comp=-1.0)
            ld3, src3 = resolve_layer_definition(proj_path, explicit_layer_def=explicit_ld, project_root=root)
            self.assertEqual(src3, '启动配置/参数传入')
            vr3 = extract_required_via_route_layers(ld3)
            self.assertAlmostEqual(next(r['compensation_um'] for r in vr3 if r['layer_key'] == '12/0'), -1.0)

            # 4) Explicit file path
            ext = Path(tmp) / 'external.layerdef.json'
            ext.write_text(json.dumps({'layer_definition': embedded_ld}), encoding='utf-8')
            loaded = load_layer_definition_file(ext)
            self.assertEqual(len(extract_required_via_route_layers(loaded)), 4)

    def test_startup_config_real_data_layer_definition_and_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ld_file = base / 'board.layerdef.json'
            ld_file.write_text(json.dumps(_sample_layer_definition(ubm_comp=0.75)), encoding='utf-8')
            cfg_path = base / 'RealDataAnalyse.startup.json'
            # Even with auto_open=false, layer_definition_file must be parsed without warning.
            cfg_path.write_text(json.dumps({
                'auto_open': False,
                'initial_tab': 'task',
                'layer_definition_file': 'board.layerdef.json',
            }), encoding='utf-8')
            cfg = load_startup_config('real_data', config_path=cfg_path)
            self.assertEqual(cfg.warning, '')
            self.assertEqual(cfg.initial_tab, 'task')
            self.assertIsNotNone(cfg.layer_definition)
            self.assertEqual(cfg.layer_definition_path, ld_file.resolve())
            vr = extract_required_via_route_layers(cfg.layer_definition)
            self.assertEqual([r['layer_key'] for r in vr], ['10/0', '11/0', '12/0', '13/0'])

            # Old startup.json without layer_definition stays 100% backward compatible.
            old_cfg = base / 'old.startup.json'
            old_cfg.write_text(json.dumps({'auto_open': False}), encoding='utf-8')
            parsed_old = load_startup_config('real_data', config_path=old_cfg)
            self.assertEqual(parsed_old.warning, '')
            self.assertIsNone(parsed_old.layer_definition)
            self.assertIsNone(parsed_old.layer_definition_path)


class TestV171GCommonInjectionE2E(unittest.TestCase):
    def _setup_run(self, root, *, embed_layer_def=True, ubm_comp=1.5, via_top_comp=-0.5,
                   include_non_recon_geom=True, pkg_positions=((0.0, 0.0), (1500.0, 0.0), (0.0, 1500.0))):
        proj_path, gds_path, server_info = _make_dshift_project(
            root, embed_layer_def=embed_layer_def, ubm_comp=ubm_comp,
            via_top_comp=via_top_comp, include_non_recon_geom=include_non_recon_geom,
        )
        rda_dir = root / 'RealDataAnalyse'
        excel_dir = rda_dir / 'Excel'
        excel_dir.mkdir(parents=True, exist_ok=True)
        rows = [(f'PKG_{i + 1}', 0.5, -0.5, 0.0, px, py) for i, (px, py) in enumerate(pkg_positions)]
        d1 = excel_dir / 'DIE1.xlsx'
        d2 = excel_dir / 'DIE2.xlsx'
        _write_legacy_measurement_xlsx(d1, 1, rows)
        _write_legacy_measurement_xlsx(d2, 2, rows)
        db_path = rda_dir / 'Tasks' / 'task.sqlite'
        import_files([str(d1), str(d2)], db_path, 2, 1, threading.Event(), lambda _: None)
        out_oas = rda_dir / 'Output' / 'panel.oas'
        return proj_path, server_info, db_path, out_oas

    def _assert_expected_non_recon_bboxes(self, bboxes_by_layer, positions, ubm_comp=1.5, via_top_comp=-0.5):
        # Source 12/0 is (400,800)-(600,900), board_origin=(100,200) -> local (300,600)-(500,700)
        # Signed compensation +ubm_comp expands every edge by +ubm_comp
        exp_12 = sorted([
            (round(px + 300.0 - ubm_comp, 3), round(py + 600.0 - ubm_comp, 3),
             round(px + 500.0 + ubm_comp, 3), round(py + 700.0 + ubm_comp, 3))
            for px, py in positions
        ])
        # Source 13/0 is (450,820)-(510,880), board_origin=(100,200) -> local (350,620)-(410,680)
        exp_13 = sorted([
            (round(px + 350.0 - via_top_comp, 3), round(py + 620.0 - via_top_comp, 3),
             round(px + 410.0 + via_top_comp, 3), round(py + 680.0 + via_top_comp, 3))
            for px, py in positions
        ])
        self.assertEqual(bboxes_by_layer.get((12, 0), []), exp_12)
        self.assertEqual(bboxes_by_layer.get((13, 0), []), exp_13)
        # Auxiliary marker 99/0 (定位标记) must NOT be injected!
        self.assertNotIn((99, 0), bboxes_by_layer)

    def test_scheme1_dieshift_hierarchical_and_flattened_with_existing_g_common(self):
        for create_cells in (True, False):
            with self.subTest(create_cells=create_cells), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / 'JobS1'
                positions = ((0.0, 0.0), (1500.0, 0.0), (0.0, 1500.0))
                proj_path, info, db_path, out_oas = self._setup_run(root, pkg_positions=positions)
                tr = _FakePanelTransport(proj_path, info, backend='DieShiftAnalyze', emit_g_common=True)
                res = Runner(
                    db_path, root / 'ep.json', proj_path, out_oas,
                    workers=1, transport=tr, create_cells=create_cells, compress_output=False,
                ).run()
                self.assertEqual(res['state'], 'completed')
                self.assertEqual(res['injected_common_layers'], ['12/0', '13/0'])

                lib, top, bboxes = _world_bboxes_by_layer(out_oas)
                self._assert_expected_non_recon_bboxes(bboxes, positions)
                # Exported layers 10/0 & 11/0 must NOT be duplicated (still 1 polygon per package!)
                self.assertEqual(len(bboxes[(10, 0)]), len(positions))
                self.assertEqual(len(bboxes[(11, 0)]), len(positions))
                # Verify 12/0 and 13/0 live inside G_COMMON cell!
                g_common = next((c for c in lib.cells if c.name == 'G_COMMON'), None)
                self.assertIsNotNone(g_common)
                common_layers = {(p.layer, p.datatype) for p in g_common.polygons}
                self.assertTrue({(11, 0), (12, 0), (13, 0)}.issubset(common_layers))
                self.assertEqual(lib.layer_names.get((12, 0)), ('UBM_B', ''))
                self.assertEqual(lib.layer_names.get((13, 0)), ('VIA_TOP', ''))

    def test_scheme3_diewarp_with_external_layerdef_and_no_preexisting_g_common(self):
        for emit_g_common in (True, False):
            for create_cells in (True, False):
                with self.subTest(emit_g_common=emit_g_common, create_cells=create_cells), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp) / 'JobS3'
                    positions = ((100.0, 200.0), (2100.0, 200.0))
                    # Project JSON does NOT embed layer_definition (emulating DieWarpStudio .dwarp.json)
                    proj_path, info, db_path, out_oas = self._setup_run(
                        root, embed_layer_def=False, pkg_positions=positions,
                    )
                    # Stage layer_definition via RealDataAnalyse/LayerDef/*.layerdef.json (Workbench wiring!)
                    ld_dir = root / 'RealDataAnalyse' / 'LayerDef'
                    ld_dir.mkdir(parents=True, exist_ok=True)
                    (ld_dir / 'stage1c.layerdef.json').write_text(
                        json.dumps(_sample_layer_definition(ubm_comp=1.5, via_top_comp=-0.5)), encoding='utf-8',
                    )
                    tr = _FakePanelTransport(proj_path, info, backend='DieWarpStudio', emit_g_common=emit_g_common)
                    res = Runner(
                        db_path, root / 'ep.json', proj_path, out_oas,
                        workers=1, transport=tr, create_cells=create_cells, compress_output=False,
                        backend='DieWarpStudio',
                    ).run()
                    self.assertEqual(res['state'], 'completed')
                    self.assertEqual(res['injected_common_layers'], ['12/0', '13/0'])
                    lib, top, bboxes = _world_bboxes_by_layer(out_oas)
                    self._assert_expected_non_recon_bboxes(bboxes, positions)
                    g_common = next((c for c in lib.cells if c.name == 'G_COMMON'), None)
                    self.assertIsNotNone(g_common)
                    common_layers = {(p.layer, p.datatype) for p in g_common.polygons}
                    self.assertTrue({(12, 0), (13, 0)}.issubset(common_layers))

    def test_unmeasured_theory_sites_omit_error_and_spec1_no_duplication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'JobMixed'
            # 3 measured packages: Package_1 PASS, Package_2 ERROR (omitted), Package_3 Spec-1 (G_ORIGINAL)
            # + 1 unmeasured theoretical site at (3000, 1500) -> G_ORIGINAL
            measured_pos = ((0.0, 0.0), (1500.0, 0.0), (3000.0, 0.0))
            proj_path, info, db_path, out_oas = self._setup_run(root, pkg_positions=measured_pos)
            theory_xlsx = root / 'RealDataAnalyse' / 'Excel' / 'board_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(theory_xlsx, [
                {'package_id': 'PKG_1', 'row': 0, 'col': 0, 'package_x_um': 0.0, 'package_y_um': 0.0},
                {'package_id': 'PKG_2', 'row': 0, 'col': 1, 'package_x_um': 1500.0, 'package_y_um': 0.0},
                {'package_id': 'PKG_3', 'row': 0, 'col': 2, 'package_x_um': 3000.0, 'package_y_um': 0.0},
                {'package_id': 'PKG_4', 'row': 1, 'col': 2, 'package_x_um': 3000.0, 'package_y_um': 1500.0},
            ])
            tr = _FakePanelTransport(
                proj_path, info, backend='DieShiftAnalyze', emit_g_common=True,
                drc_cells={'Package_000000002'},
                ws_by_cell={
                    'Package_000000001': (25.0, 25.0),
                    'Package_000000002': (25.0, 25.0),
                    'Package_000000003': (5.0, 5.0),
                },
            )
            ws_gate = {
                'enabled': True,
                'strategy': 'spec1_fill_original',
                'width_um': 12.0,
                'spacing_um': 12.0,
                'spec1_width_um': 8.0,
                'spec1_spacing_um': 8.0,
            }
            res = Runner(
                db_path, root / 'ep.json', proj_path, out_oas,
                workers=1, transport=tr, create_cells=True, compress_output=False,
                omit_error_packages=True, ws_gate=ws_gate, theory_coords=str(theory_xlsx),
            ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(res['unmeasured_original_packages'], 1)
            self.assertEqual(res['spec1_packages'], 1)
            self.assertEqual(res['injected_common_layers'], ['12/0', '13/0'])

            lib, top, bboxes = _world_bboxes_by_layer(out_oas)
            # Surviving positions: Package_1 (measured, via G_COMMON), Package_3 (Spec-1, via G_ORIGINAL),
            # PKG_4 (unmeasured, via G_ORIGINAL). Package_2 was omitted!
            expected_surviving = ((0.0, 0.0), (3000.0, 0.0), (3000.0, 1500.0))
            self._assert_expected_non_recon_bboxes(bboxes, expected_surviving)
            # Confirm zero duplicate 12/0 or 13/0 polygons inside Spec-1 Package_3 wrapper!
            self.assertEqual(len(bboxes[(12, 0)]), 3)
            self.assertEqual(len(bboxes[(13, 0)]), 3)
            # Confirm G_ORIGINAL contains ALL via & route layers including 12/0 and 13/0!
            g_orig = next(c for c in lib.cells if c.name == 'G_ORIGINAL')
            orig_layers = {(p.layer, p.datatype) for p in g_orig.polygons}
            self.assertTrue({(10, 0), (11, 0), (12, 0), (13, 0)}.issubset(orig_layers))

    def test_scheme2_local_package_frame_g_common_and_no_rewrite_when_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'JobS2'
            proj_path, _, info = _make_dshift_project(root, embed_layer_def=True)
            ld, _ = resolve_layer_definition(proj_path, project_root=root)
            req = extract_required_via_route_layers(ld)

            # Build a Scheme 2-style OAS where Package_1 (feasible) has local coords P_source - board_origin
            # and Package_2 (FAIL) only has FAIL rectangle on 900/0.
            in_oas = root / 'layer_raw.oas'
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            rdl_cell = lib.new_cell('RDA_LAYER_0')
            rdl_cell.add(gdstk.rectangle((150.0, 300.0), (750.0, 420.0), layer=10, datatype=0))
            via_cell = lib.new_cell('RDA_LAYER_1')
            via_cell.add(gdstk.rectangle((200.0, 330.0), (260.0, 390.0), layer=11, datatype=0))
            p1 = lib.new_cell('Package_1')
            p1.add(gdstk.Reference(rdl_cell, origin=(0.0, 0.0)))
            p1.add(gdstk.Reference(via_cell, origin=(0.0, 0.0)))
            p2 = lib.new_cell('Package_2')
            p2.add(gdstk.rectangle((0.0, 0.0), (1000.0, 1000.0), layer=900, datatype=0))
            top.add(gdstk.Reference(p1, origin=(2000.0, 3000.0)))
            top.add(gdstk.Reference(p2, origin=(4000.0, 3000.0)))
            lib.write_oas(str(in_oas))

            # Inject into feasible Package_1 only, with flatten_packages=True (create_cells=False)
            out_oas = root / 'layer_final.oas'
            stats = merge_templates_into_oas(
                in_oas, [], out_oas, threading.Event(),
                flatten_packages=True,
                extra_common_injector=lambda olib, otop: inject_missing_via_route_into_g_common(
                    olib, otop, proj_path, info, req,
                    surviving_package_positions={'Package_1': (2000.0, 3000.0)},
                    layer_definition=ld,
                ),
            )
            self.assertTrue(stats['rewrote_oas'])
            self.assertEqual(stats['injected_common_layers'], ['12/0', '13/0'])
            self.assertEqual(stats['injected_common_cell'], 'G_COMMON')
            out_lib, out_top, bboxes = _world_bboxes_by_layer(out_oas)
            self._assert_expected_non_recon_bboxes(bboxes, ((2000.0, 3000.0),))
            # G_COMMON preserved after flatten_packages!
            self.assertIn('G_COMMON', {c.name for c in out_lib.cells})

            # Second pass on already-complete OAS must NOT rewrite the OAS!
            out_noop = root / 'should_not_exist.oas'
            stats2 = merge_templates_into_oas(
                out_oas, [], out_noop, threading.Event(),
                extra_common_injector=lambda olib, otop: inject_missing_via_route_into_g_common(
                    olib, otop, proj_path, info, req,
                    surviving_package_positions={'Package_1': (2000.0, 3000.0)},
                    layer_definition=ld,
                ),
            )
            self.assertFalse(stats2['rewrote_oas'])
            self.assertEqual(stats2['injected_common_layers'], [])
            self.assertFalse(out_noop.exists())

    def test_supplement_mode_does_not_double_stamp_template_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'JobSupp'
            proj_path, _, info = _make_dshift_project(root, embed_layer_def=True)
            ld, _ = resolve_layer_definition(proj_path, project_root=root)
            req = extract_required_via_route_layers(ld)

            # Previous round Template OAS containing Package_1 (at 0,0) and stale Package_2 (at 1500,0)
            tpl_oas = root / 'prev_round.oas'
            tlib = gdstk.Library(unit=1e-6, precision=1e-9)
            ttop = tlib.new_cell('TopCell')
            tp1 = tlib.new_cell('Package_1')
            tp1.add(gdstk.rectangle((250.0, 500.0), (850.0, 620.0), layer=10, datatype=0))
            tp1.add(gdstk.rectangle((400.0, 800.0), (600.0, 900.0), layer=12, datatype=0))
            tp2 = tlib.new_cell('Package_2')
            tp2.add(gdstk.rectangle((250.0, 500.0), (850.0, 620.0), layer=10, datatype=0))
            ttop.add(gdstk.Reference(tp1, origin=(-100.0, -200.0)))
            ttop.add(gdstk.Reference(tp2, origin=(1400.0, -200.0)))
            tlib.write_oas(str(tpl_oas))

            # Supplement round only recomputes Package_2 (missing 12/0 and 13/0)
            supp_in = root / 'supp_in.oas'
            slib = gdstk.Library(unit=1e-6, precision=1e-9)
            stop_c = slib.new_cell('TopCell')
            sp2 = slib.new_cell('Package_2')
            sp2.add(gdstk.rectangle((250.0, 500.0), (850.0, 620.0), layer=10, datatype=0))
            sp2.add(gdstk.rectangle((300.0, 530.0), (360.0, 590.0), layer=11, datatype=0))
            stop_c.add(gdstk.Reference(sp2, origin=(1400.0, -200.0)))
            slib.write_oas(str(supp_in))

            out_oas = root / 'supp_merged.oas'
            stats = merge_templates_into_oas(
                supp_in, [tpl_oas], out_oas, threading.Event(),
                replace_package_cells=['Package_2'],
                extra_common_injector=lambda olib, otop: inject_missing_via_route_into_g_common(
                    olib, otop, proj_path, info, req,
                    surviving_package_positions={'Package_2': (1500.0, 0.0)},
                    layer_definition=ld,
                ),
            )
            self.assertEqual(stats['replaced_packages'], 1)
            self.assertEqual(stats['injected_common_layers'], ['12/0', '13/0'])
            _, _, bboxes = _world_bboxes_by_layer(out_oas)
            # Package_1 retains its single original 12/0 polygon from template, Package_2 gets compensated 12/0 once!
            self.assertEqual(len(bboxes[(12, 0)]), 2)
            self.assertEqual(len(bboxes[(13, 0)]), 1)

    def test_headless_cli_inspect_and_run_with_layer_definition(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'JobHeadless'
            positions = ((0.0, 0.0), (1500.0, 0.0))
            proj_path, info, _, out_oas = self._setup_run(root, embed_layer_def=False, pkg_positions=positions)
            ld_path = Path(tmp) / 'cli_input.layerdef.json'
            ld_path.write_text(json.dumps(_sample_layer_definition(ubm_comp=1.5, via_top_comp=-0.5)), encoding='utf-8')
            inspect_json = Path(tmp) / 'inspect.json'
            rc_insp = run_cli([
                '--inspect', '--project', str(root),
                '--layer-definition', str(ld_path),
                '--result', str(inspect_json), '--quiet',
            ])
            self.assertEqual(rc_insp, 0)
            insp = json.loads(inspect_json.read_text(encoding='utf-8'))
            self.assertEqual(insp['required_via_route_layers'], ['10/0', '11/0', '12/0', '13/0'])

            result_json = Path(tmp) / 'run_result.json'
            tr = _FakePanelTransport(proj_path, info, backend='DieShiftAnalyze', emit_g_common=True)
            rc = run_cli([
                '--headless', '--action', 'import-and-run',
                '--project', str(root),
                '--layer-definition', str(ld_path),
                '--no-compress-output',
                '--output', str(out_oas),
                '--result', str(result_json),
                '--quiet',
            ], transport_override=tr)
            self.assertEqual(rc, 0)
            res = json.loads(result_json.read_text(encoding='utf-8'))
            self.assertEqual(res['metrics']['injected_common_layers'], ['12/0', '13/0'])
            _, _, bboxes = _world_bboxes_by_layer(out_oas)
            self._assert_expected_non_recon_bboxes(bboxes, positions)

    def test_empty_source_layer_metadata_and_gui_startup_scoping(self):
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window, apply_startup_config

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'JobEmpty'
            # Source GDS omits geometry on 12/0 and 13/0
            proj_path, info, db_path, out_oas = self._setup_run(
                root, embed_layer_def=True, include_non_recon_geom=False,
                pkg_positions=((0.0, 0.0),),
            )
            tr = _FakePanelTransport(proj_path, info, backend='DieShiftAnalyze', emit_g_common=True)
            res = Runner(
                db_path, root / 'ep.json', proj_path, out_oas,
                workers=1, transport=tr, create_cells=True, compress_output=False,
            ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(res['injected_common_layers'], [])
            lib = gdstk.read_oas(str(out_oas))
            self.assertEqual(lib.layer_names.get((12, 0)), ('UBM_B', ''))
            self.assertEqual(lib.layer_names.get((13, 0)), ('VIA_TOP', ''))

            # GUI startup config passes layer_definition scoped to startup project
            _app = W.QApplication.instance() or W.QApplication([])
            cfg_dir = Path(tmp) / 'startup_dir'
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': False,
                'layer_definition': _sample_layer_definition(ubm_comp=2.0),
            }), encoding='utf-8')
            win = Window()
            try:
                apply_startup_config(win, base_dir=cfg_dir)
                self.assertIsNotNone(win._startup_layer_definition)
                self.assertEqual(
                    len(extract_required_via_route_layers(win._startup_layer_definition)), 4,
                )
            finally:
                win.close()
                win.deleteLater()
                _app.processEvents()


class TestV171LiveMapZoomColors(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from die_shift_studio.qt_compat import QtWidgets as W
        cls._app = W.QApplication.instance() or W.QApplication([])

    def _build_grid_model(self, cols, rows, pitch_x=1000.0, pitch_y=1000.0, status_fn=None):
        from RealDataAnalyse.live_map import PanelMapModel, STATUS_PASS
        m = PanelMapModel()
        n = cols * rows
        xs = np.repeat(np.arange(cols, dtype=np.float64) * pitch_x, rows)
        ys = np.tile(np.arange(rows, dtype=np.float64) * pitch_y, cols)
        m.count = n
        m.x0 = xs
        m.y0 = ys
        m.x1 = xs + pitch_x
        m.y1 = ys + pitch_y
        m.cx = xs + 0.5 * pitch_x
        m.cy = ys + 0.5 * pitch_y
        m.status = np.full(n, STATUS_PASS, dtype=np.uint8)
        if status_fn is not None:
            status_fn(m.status, cols, rows)
        m.bounds = (0.0, 0.0, cols * pitch_x, rows * pitch_y)
        m._revision += 1
        return m

    def _sample_rgb(self, img, x, y):
        c = img.pixelColor(int(x), int(y))
        return c.red(), c.green(), c.blue()

    def test_zoomed_out_color_fidelity_across_all_box_sizes(self):
        """PASS / ERROR / FAIL / RUNNING / UNMEASURED must keep true vivid hues at 0.7px..16px."""
        from RealDataAnalyse.live_map import (
            LiveMapCanvas,
            STATUS_ERROR,
            STATUS_FAIL,
            STATUS_PASS,
            STATUS_PENDING,
            STATUS_RUNNING,
            STATUS_UNMEASURED,
        )

        # 40x20 = 800 packages (note: <= 6000! Old code skipped dense overview & painted dark-blue borders!)
        cols, rows = 40, 20

        def _assign(st, c, r):
            # Vertical bands of 8 columns each:
            # cols 0..7   PASS
            # cols 8..15  ERROR
            # cols 16..23 FAIL
            # cols 24..31 RUNNING
            # cols 32..39 UNMEASURED
            idx = np.arange(c * r)
            col_i = idx // r
            st[:] = STATUS_PASS
            st[(col_i >= 8) & (col_i < 16)] = STATUS_ERROR
            st[(col_i >= 16) & (col_i < 24)] = STATUS_FAIL
            st[(col_i >= 24) & (col_i < 32)] = STATUS_RUNNING
            st[col_i >= 32] = STATUS_UNMEASURED

        model = self._build_grid_model(cols, rows, status_fn=_assign)
        canvas = LiveMapCanvas(model)
        canvas.resize(900, 600)
        canvas.fit_to_panel()

        for target_px in (0.7, 1.5, 2.5, 4.0, 8.0, 16.0):
            with self.subTest(box_px=target_px):
                canvas._scale = target_px / 1000.0
                canvas._center_x = 0.5 * cols * 1000.0
                canvas._center_y = 0.5 * rows * 1000.0
                canvas._invalidate_cache()
                pm = canvas._render_base_pixmap()
                img = pm.toImage()
                pr = canvas.plot_rect()

                def _band_center_rgb(col_mid):
                    sx, sy = canvas._world_to_screen((col_mid + 0.5) * 1000.0, 10.5 * 1000.0, pr)
                    return self._sample_rgb(img, round(sx), round(sy))

                r_p, g_p, b_p = _band_center_rgb(4)
                # PASS MUST be unmistakably green (never dark blue r=29,g=78,b=216!)
                self.assertGreater(g_p, r_p + 50, f'PASS not green at {target_px}px: {(r_p, g_p, b_p)}')
                self.assertGreater(g_p, b_p + 40, f'PASS polluted by blue at {target_px}px: {(r_p, g_p, b_p)}')

                r_e, g_e, b_e = _band_center_rgb(12)
                # ERROR MUST be unmistakably amber
                self.assertGreater(r_e, 190, f'ERROR not amber at {target_px}px: {(r_e, g_e, b_e)}')
                self.assertGreater(g_e, 100, f'ERROR not amber at {target_px}px: {(r_e, g_e, b_e)}')
                self.assertLess(b_e, 60, f'ERROR polluted by blue at {target_px}px: {(r_e, g_e, b_e)}')

                r_f, g_f, b_f = _band_center_rgb(20)
                # FAIL MUST be unmistakably red
                self.assertGreater(r_f, 190, f'FAIL not red at {target_px}px: {(r_f, g_f, b_f)}')
                self.assertLess(g_f, 90, f'FAIL not red at {target_px}px: {(r_f, g_f, b_f)}')
                self.assertLess(b_f, 90, f'FAIL not red at {target_px}px: {(r_f, g_f, b_f)}')

                r_r, g_r, b_r = _band_center_rgb(28)
                # RUNNING MUST be cyan-blue (not white, not green)
                self.assertGreater(b_r, 140, f'RUNNING not blue-cyan at {target_px}px: {(r_r, g_r, b_r)}')

                # UNMEASURED at >= 4 px must stay hollow white interior
                if target_px >= 4.0:
                    r_u, g_u, b_u = _band_center_rgb(36)
                    self.assertEqual((r_u, g_u, b_u), (255, 255, 255),
                                     f'UNMEASURED interior must stay hollow white at {target_px}px')

    def test_subpixel_severity_priority_and_52k_speed(self):
        """At sub-pixel zoom, FAIL/ERROR/RUNNING never get drowned out by PASS; 52,224 boxes stay fast."""
        from RealDataAnalyse.live_map import (
            _rasterize_dense_overview,
            STATUS_ERROR,
            STATUS_FAIL,
            STATUS_PASS,
            STATUS_PENDING,
            STATUS_RUNNING,
            STATUS_UNMEASURED,
        )
        from die_shift_studio.qt_compat import QtCore

        pr = QtCore.QRectF(72.0, 16.0, 900.0, 600.0)
        # 5 packages stacked onto the exact same sub-pixel cell (200.2, 200.2)-(200.7, 200.7)
        sx0 = np.full(5, 200.2, dtype=np.float64)
        sy0 = np.full(5, 200.2, dtype=np.float64)
        sx1 = np.full(5, 200.7, dtype=np.float64)
        sy1 = np.full(5, 200.7, dtype=np.float64)

        # FAIL wins over PASS/PENDING/UNMEASURED/ERROR
        st_fail = np.array([STATUS_FAIL, STATUS_PASS, STATUS_PENDING, STATUS_UNMEASURED, STATUS_ERROR], dtype=np.uint8)
        img1 = _rasterize_dense_overview(pr, sx0, sy0, sx1, sy1, st_fail)
        c1 = img1.pixelColor(int(200 - 72), int(200 - 16))
        self.assertEqual((c1.red(), c1.green(), c1.blue()), (239, 68, 68))

        # ERROR wins over RUNNING/PASS/PENDING/UNMEASURED
        st_err = np.array([STATUS_ERROR, STATUS_RUNNING, STATUS_PASS, STATUS_PENDING, STATUS_UNMEASURED], dtype=np.uint8)
        img2 = _rasterize_dense_overview(pr, sx0, sy0, sx1, sy1, st_err)
        c2 = img2.pixelColor(int(200 - 72), int(200 - 16))
        self.assertEqual((c2.red(), c2.green(), c2.blue()), (245, 158, 11))

        # RUNNING wins over PASS/PENDING/UNMEASURED
        st_run = np.array([STATUS_RUNNING, STATUS_PASS, STATUS_PASS, STATUS_PENDING, STATUS_UNMEASURED], dtype=np.uint8)
        img3 = _rasterize_dense_overview(pr, sx0, sy0, sx1, sy1, st_run)
        c3 = img3.pixelColor(int(200 - 72), int(200 - 16))
        self.assertEqual((c3.red(), c3.green(), c3.blue()), (2, 132, 199))

        # Speed benchmark: 52,224 packages (~256 x 204 grid) at ~3px per package
        cols, rows = 256, 204
        n = cols * rows
        gx = np.repeat(np.arange(cols, dtype=np.float64) * 3.2, rows) + 80.0
        gy = np.tile(np.arange(rows, dtype=np.float64) * 2.8, cols) + 20.0
        st52k = np.full(n, STATUS_PASS, dtype=np.uint8)
        st52k[::500] = STATUS_ERROR
        st52k[::2000] = STATUS_FAIL
        t0 = time.perf_counter()
        img52k = _rasterize_dense_overview(pr, gx, gy, gx + 3.2, gy + 2.8, st52k)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(img52k.width(), 900)
        self.assertEqual(img52k.height(), 600)
        self.assertLess(elapsed_ms, 500.0, f'52k dense overview too slow: {elapsed_ms:.1f} ms')


class TestV171UntouchedMeasuredAlignment(unittest.TestCase):
    def test_measured_untouched_and_unmeasured_shifted_with_g_common_and_g_original(self):
        """Req 3 + Req 1 combined E2E: measured packages NEVER move (+61.374/-85.821 kept intact),
        unmeasured G_ORIGINAL shifts to match measured frame (0.000 um seam), and non-reconstructed
        via/route layers appear cleanly in both G_COMMON and G_ORIGINAL."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'JobShiftAlign'
            # 3x2 grid: 4 measured shifted by (+61.374, -85.821), 2 unmeasured in theory Excel
            dx, dy = 61.374, -85.821
            theory_rows = []
            measured_pos = []
            idx = 0
            for r in range(2):
                for c in range(3):
                    idx += 1
                    tx, ty = c * 1500.0, r * 1500.0
                    theory_rows.append({'package_id': f'PKG_{idx}', 'row': r, 'col': c, 'package_x_um': tx, 'package_y_um': ty})
                    if c < 2:
                        measured_pos.append((tx + dx, ty + dy))

            proj_path, _, info = _make_dshift_project(root, embed_layer_def=True, ubm_comp=1.5, via_top_comp=-0.5)
            rda_dir = root / 'RealDataAnalyse'
            excel_dir = rda_dir / 'Excel'
            excel_dir.mkdir(parents=True, exist_ok=True)
            rows = [(f'M_{i + 1}', 0.5, -0.5, 0.0, px, py) for i, (px, py) in enumerate(measured_pos)]
            d1, d2 = excel_dir / 'DIE1.xlsx', excel_dir / 'DIE2.xlsx'
            _write_legacy_measurement_xlsx(d1, 1, rows)
            _write_legacy_measurement_xlsx(d2, 2, rows)
            tc_path = excel_dir / 'board_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, theory_rows)

            db_path = rda_dir / 'Tasks' / 'task.sqlite'
            import_files([str(d1), str(d2)], db_path, 2, 1, threading.Event(), lambda _: None, theory_coords=str(tc_path))
            # Verify measured packages in DB were NOT moved during import!
            ledger = Ledger(db_path)
            try:
                db_pos = sorted(
                    tuple(json.loads(r[0])['position_um'])
                    for r in ledger.db.execute('select payload from packages')
                )
                self.assertEqual(db_pos, sorted(measured_pos))
                for r in ledger.db.execute('select payload from packages'):
                    self.assertNotIn('measured_position_um', json.loads(r[0]))
            finally:
                ledger.close()

            out_oas = rda_dir / 'Output' / 'aligned.oas'
            tr = _FakePanelTransport(proj_path, info, backend='DieShiftAnalyze', emit_g_common=True)
            res = Runner(
                db_path, root / 'ep.json', proj_path, out_oas,
                workers=1, transport=tr, create_cells=True, compress_output=False,
                theory_coords=str(tc_path),
            ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(res['unmeasured_original_packages'], 2)
            self.assertEqual(res['injected_common_layers'], ['12/0', '13/0'])

            # All 6 packages (4 measured + 2 unmeasured G_ORIGINAL) sit at exact (tx+61.374, ty-85.821)!
            all_expected_pos = [(r['package_x_um'] + dx, r['package_y_um'] + dy) for r in theory_rows]
            _, _, bboxes = _world_bboxes_by_layer(out_oas)
            exp_12 = sorted([
                (round(px + 300.0 - 1.5, 3), round(py + 600.0 - 1.5, 3),
                 round(px + 500.0 + 1.5, 3), round(py + 700.0 + 1.5, 3))
                for px, py in all_expected_pos
            ])
            self.assertEqual(bboxes.get((12, 0), []), exp_12)
            self.assertEqual(len(bboxes.get((13, 0), [])), 6)

    def test_v171_audit_regressions(self):
        """Regression tests for V171 P1/P2 audit findings:
        1. Cross-project layer_definition isolation in GUI startup config;
        2. Missing layer_definition_file warning & project-relative resolution;
        3. Explicit layer_definition compensation=0.0 overrides stale project compensation;
        4. LiveMap mixed outlier box stays fast in Tier 1 without dark-blue border obliteration.
        """
        from die_shift_studio.qt_compat import QtCore, QtWidgets as W
        from RealDataAnalyse.gui import Window, apply_startup_config
        from RealDataAnalyse.live_map import STATUS_PASS, _rasterize_dense_overview
        from RealDataAnalyse.ws_policy import _resolve_project_source_and_options

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            job_a = base / 'JobA'
            job_b = base / 'JobB'
            _make_dshift_project(job_a, embed_layer_def=False)
            _make_dshift_project(job_b, embed_layer_def=False)

            # 1) Missing layer_definition_file emits warning instead of silent drop
            bad_cfg = base / 'bad.startup.json'
            bad_cfg.write_text(json.dumps({
                'auto_open': False,
                'layer_definition_file': 'nonexistent.layerdef.json',
            }), encoding='utf-8')
            parsed_bad = load_startup_config('real_data', config_path=bad_cfg)
            self.assertIsNone(parsed_bad.layer_definition)
            self.assertIn('不存在', parsed_bad.warning)

            # 2) Startup JSON targeting JobA (auto_open=false) MUST NOT leak onto CLI --project JobB
            cfg_dir = base / 'app_root'
            cfg_dir.mkdir()
            (cfg_dir / 'RealDataAnalyse.startup.json').write_text(json.dumps({
                'auto_open': False,
                'project': str(job_a),
                'layer_definition': _sample_layer_definition(ubm_comp=2.5),
            }), encoding='utf-8')
            _app = W.QApplication.instance() or W.QApplication([])
            win = Window()
            try:
                apply_startup_config(win, project=str(job_b), base_dir=cfg_dir)
                self.assertIsNone(win._startup_layer_definition)
                # When opened without CLI --project, layer_definition is pinned to JobA (NOT None!)
                apply_startup_config(win, base_dir=cfg_dir)
                self.assertEqual(win._startup_layer_def_folder, job_a.resolve())
            finally:
                win.close()
                win.deleteLater()
                _app.processEvents()

            # 3) Explicit layer_definition compensation_um=0.0 overrides stale project layer_compensation on 不参与 layer
            proj_c, _, info_c = _make_dshift_project(base / 'JobC', embed_layer_def=False)
            pdata = json.loads(proj_c.read_text(encoding='utf-8'))
            pdata['layer_compensation'] = {'12/0': 3.5}
            proj_c.write_text(json.dumps(pdata), encoding='utf-8')
            spec = _resolve_project_source_and_options(
                proj_c, info_c, layer_definition=_sample_layer_definition(ubm_comp=0.0, via_top_comp=-0.5),
            )
            self.assertNotIn('12/0', spec['compensation'])
            self.assertAlmostEqual(spec['compensation']['13/0'], -0.5)

            # 4) LiveMap mixed outlier box (one 200x200 box + 20k 2x2 boxes) stays fast and transparent-backed
            pr = QtCore.QRectF(72.0, 16.0, 900.0, 600.0)
            n = 20001
            sx0 = np.empty(n, dtype=np.float64)
            sy0 = np.empty(n, dtype=np.float64)
            sx1 = np.empty(n, dtype=np.float64)
            sy1 = np.empty(n, dtype=np.float64)
            gx = np.repeat(np.arange(200, dtype=np.float64) * 2.0, 100) + 80.0
            gy = np.tile(np.arange(100, dtype=np.float64) * 2.0, 200) + 20.0
            sx0[:-1], sy0[:-1], sx1[:-1], sy1[:-1] = gx, gy, gx + 2.0, gy + 2.0
            sx0[-1], sy0[-1], sx1[-1], sy1[-1] = 600.0, 300.0, 800.0, 500.0
            st = np.full(n, STATUS_PASS, dtype=np.uint8)
            t0 = time.perf_counter()
            img = _rasterize_dense_overview(pr, sx0, sy0, sx1, sy1, st)
            self.assertLess((time.perf_counter() - t0) * 1000.0, 400.0)
            # Empty corner pixel stays transparent (alpha == 0) so axes/grid remain visible!
            self.assertEqual(img.pixelColor(2, 2).alpha(), 0)
            # Outlier interior stays vivid PASS green
            oc = img.pixelColor(int(700 - 72), int(400 - 16))
            self.assertEqual((oc.red(), oc.green(), oc.blue()), (34, 197, 94))


if __name__ == '__main__':
    unittest.main()
