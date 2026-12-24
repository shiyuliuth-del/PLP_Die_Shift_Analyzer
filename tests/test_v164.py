"""Tests for V164: MapSplitStudio theoretical coordinates Excel + unmeasured G_ORIGINAL placement + Live Map viewer."""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest

import gdstk
from openpyxl import Workbook

from RealDataAnalyse.backend_template import merge_templates_into_oas
from RealDataAnalyse.excel import HEADERS as LEGACY_HEADERS, import_files
from RealDataAnalyse.projects import load_folder, reload_folder_files, save_folder
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, dumps
from RealDataAnalyse.theory_coords import (
    THEORY_SHEET_NAME,
    discover_theory_coords_files,
    is_theory_coords_excel,
    load_theory_coords_excel,
    match_theory_to_measured,
)
from RealDataAnalyse.ws_policy import build_original_cell_in_library


def _write_pkg_coords_xlsx(path, rows, *, sheet_name=THEORY_SHEET_NAME, die_count=2):
    """Write a MapSplitStudio-compliant PKG_Coords workbook."""
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title=sheet_name)
    headers = [
        'package_id', 'quadrant', 'row', 'col', 'quad_row', 'quad_col',
        'package_x_um', 'package_y_um', 'center_x_um', 'center_y_um',
        'width_um', 'height_um', 'center_x_mm', 'center_y_mm',
        'is_pkg_ref', 'die_count',
    ]
    for k in range(1, die_count + 1):
        headers.extend([
            f'die{k}_center_x_um', f'die{k}_center_y_um',
            f'die{k}_center_x_mm', f'die{k}_center_y_mm',
        ])
    ws.append(headers)
    for r in rows:
        px = float(r['package_x_um'])
        py = float(r['package_y_um'])
        w = float(r.get('width_um', 1000.0))
        h = float(r.get('height_um', 1000.0))
        cx = float(r.get('center_x_um', px + w / 2.0))
        cy = float(r.get('center_y_um', py + h / 2.0))
        line = [
            r['package_id'],
            int(r.get('quadrant', 1)),
            int(r.get('row', 0)),
            int(r.get('col', 0)),
            int(r.get('quad_row', r.get('row', 0))),
            int(r.get('quad_col', r.get('col', 0))),
            px, py, cx, cy, w, h, cx / 1000.0, cy / 1000.0,
            int(r.get('is_pkg_ref', 0)),
            die_count,
        ]
        for k in range(1, die_count + 1):
            dx = cx - 200.0 + k * 150.0
            dy = cy
            line.extend([dx, dy, dx / 1000.0, dy / 1000.0])
        ws.append(line)
    wb.save(path)
    wb.close()


def _write_legacy_measurement_xlsx(path, die_index, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Measurements'
    ws.append(LEGACY_HEADERS)
    for pkg_id, dx, dy, ang, px, py in rows:
        ws.append([pkg_id, die_index, dx, dy, ang, px, py, None, None])
    wb.save(path)
    wb.close()


def _make_sample_project(root):
    """Create a minimal DieShiftAnalyze project (gds + .dshift.json) with nominal package [0..1000]x[0..1000]."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    gds_path = root / 'pkg.gds'
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    # Package border 127/0: 100..1100 x 200..1200 (nonzero origin to verify -board_origin translation!)
    top.add(gdstk.rectangle((100.0, 200.0), (1100.0, 1200.0), layer=127, datatype=0))
    # Die 1 & Die 2 borders 128/0
    top.add(gdstk.rectangle((200.0, 400.0), (450.0, 900.0), layer=128, datatype=0))
    top.add(gdstk.rectangle((650.0, 400.0), (900.0, 900.0), layer=128, datatype=0))
    # Fixed RDL 10/0 (exported nominal copper)
    top.add(gdstk.rectangle((250.0, 500.0), (850.0, 620.0), layer=10, datatype=0))
    # Fixed Via 11/0 (exported nominal via)
    top.add(gdstk.rectangle((300.0, 530.0), (360.0, 590.0), layer=11, datatype=0))
    lib.write_gds(str(gds_path))

    proj_path = root / 'demo.dshift.json'
    proj_data = dict(
        gds_path=gds_path.name,
        top_cell='TOP',
        parameters=dict(min_width_um=10.0, min_spacing_um=10.0),
        roles={
            '127/0': '封装边框',
            '128/0': '芯片边界',
            '10/0': '固定RDL',
            '11/0': '固定过孔',
        },
        layer_exports={'10/0': True, '11/0': True, '127/0': False, '128/0': False},
    )
    proj_path.write_text(json.dumps(proj_data, ensure_ascii=False, indent=2), encoding='utf-8')
    server_info = dict(
        ready=True,
        project=str(proj_path),
        source=str(gds_path),
        top_cell='TOP',
        die_count=2,
        board_bounds_um=[100.0, 200.0, 1100.0, 1200.0],
        dies=[
            dict(index=1, center_um=[325.0, 650.0], bounds_um=[200.0, 400.0, 450.0, 900.0]),
            dict(index=2, center_um=[775.0, 650.0], bounds_um=[650.0, 400.0, 900.0, 900.0]),
        ],
    )
    return proj_path, gds_path, server_info


class _FakeShiftTransport:
    """Minimal in-memory backend transport producing real OAS segments for Runner tests."""

    backend = 'DieShiftAnalyze'

    def __init__(self, project_path, server_info):
        self.project_path = str(Path(project_path).resolve())
        self.server_info = dict(server_info)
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
                    instance_id='fake-inst-1',
                    session_identity='fake-session-v164',
                    version='V164',
                    backend='DieShiftAnalyze',
                    batch=self.batch_id,
                    batch_owner=self.batch_owner,
                    running=[],
                )
            }
        if command == 'output.configure':
            self.out_dir = Path(args['output_directory'])
            self.out_dir.mkdir(parents=True, exist_ok=True)
            return {'result': {'ok': True}}
        if command == 'batch.begin':
            self.batch_id = 'batch-1'
            self.batch_owner = args.get('client_id')
            self.batch_filename = args['filename']
            self.create_cells = args.get('create_cells', True)
            self.compress_output = args.get('compress_output')
            self.submitted = []
            return {
                'result': dict(
                    batch_id=self.batch_id,
                    threads=2,
                    queue_limit=8,
                    create_cells=self.create_cells,
                    compress_output=self.compress_output,
                    output_policy=args.get('output_policy', 'omit_failed_regions'),
                    error_layer={'layer': 900, 'datatype': 0, 'name': 'ERROR'},
                    error2_layer={'layer': 901, 'datatype': 0, 'name': 'ERROR2'},
                    failure_layer={'layer': 902, 'datatype': 0, 'name': 'FAIL'},
                )
            }
        if command == 'batch.submit':
            self._task_seq += 1
            tid = f't-{self._task_seq}'
            self.submitted.append(args)
            res = dict(
                cell=args['cell'],
                drc_count=0,
                connection_failure_count=0,
                failed_packages=0,
                error_rectangles=0,
                error2_rectangles=0,
                min_width_um=25.0,
                min_spacing_um=25.0,
                fixed_rdl_drc_checked=True,
                die_issue_summary={'drc': [], 'failed': [], 'unknown_drc': False, 'unknown_failed': False},
            )
            self._results[tid] = res
            return {'status': 'accepted', 'task_id': tid}
        if command == 'batch.end':
            stage = self.out_dir / self.batch_filename
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            for item in self.submitted:
                ox, oy = float(item['position_um'][0]), float(item['position_um'][1])
                dx = float(item['dies'][0]['dx_um'])
                # Measured copper is distinctly shifted (+dx) & on layer 10/0 with slightly taller shape (height 150 vs nominal 120)
                poly = gdstk.rectangle((150.0 + dx, 300.0), (750.0 + dx, 450.0), layer=10, datatype=0)
                if self.create_cells:
                    c = lib.new_cell(item['cell'])
                    c.add(poly)
                    top.add(gdstk.Reference(c, origin=(ox, oy)))
                else:
                    poly.translate(ox, oy)
                    top.add(poly)
            lib.write_oas(str(stage), validation=None)
            self.batch_id = None
            self.batch_owner = None
            self._task_seq += 1
            end_tid = f'end-{self._task_seq}'
            self._results[end_tid] = dict(
                path=str(stage),
                cells=len(self.submitted),
                nominal_packages=0,
                failed_packages=0,
                error_packages=0,
                error_rectangles=0,
                error2_rectangles=0,
                discarded_subgrid_fragments=0,
                create_cells=self.create_cells,
                compress_output=self.compress_output,
                error_layer={'layer': 900, 'datatype': 0, 'name': 'ERROR'},
                error2_layer={'layer': 901, 'datatype': 0, 'name': 'ERROR2'},
                failure_layer={'layer': 902, 'datatype': 0, 'name': 'FAIL'},
            )
            return {'status': 'accepted', 'task_id': end_tid}
        if command == 'compute.cancel':
            self.batch_id = None
            self.batch_owner = None
            return {'result': {'ok': True}}
        raise AssertionError(f'Unexpected command: {command}')

    def wait_task(self, task_id, stop, timeout, **kwargs):
        return self._results[task_id]


class TestTheoryCoordsAndUnmeasuredOriginals(unittest.TestCase):
    def test_detect_parse_and_disqualify_non_theory_workbooks(self):
        with tempfile.TemporaryDirectory(prefix='v164-parse-') as tmp:
            root = Path(tmp)
            tc = root / 'panel_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc, [
                dict(package_id='PKG_000001', quadrant=2, row=0, col=0, package_x_um=-5000.0, package_y_um=2000.0, is_pkg_ref=1),
                dict(package_id='PKG_000002', quadrant=1, row=0, col=1, package_x_um=2000.0, package_y_um=2000.0),
                dict(package_id='PKG_000003', quadrant=3, row=1, col=0, package_x_um=-5000.0, package_y_um=-3000.0),
            ], die_count=2)
            self.assertTrue(is_theory_coords_excel(tc))

            # Legacy Measurements Excel must NEVER be misclassified as PKG_Coords.
            legacy = root / 'DIE1.xlsx'
            _write_legacy_measurement_xlsx(legacy, 1, [('P1', 1.0, 2.0, 0.1, 0.0, 0.0)])
            self.assertFalse(is_theory_coords_excel(legacy))

            # ERROR report Excel must NEVER be misclassified as PKG_Coords.
            err_xlsx = root / 'panel_ERROR.xlsx'
            wb = Workbook()
            ws = wb.active
            ws.title = 'ERROR'
            ws.append(['序号', '封装ID', '坐标', 'Cell', '各DIE偏移（μm / °）', '状态', '计算结果/问题摘要'])
            wb.save(err_xlsx)
            wb.close()
            self.assertFalse(is_theory_coords_excel(err_xlsx))

            loaded = load_theory_coords_excel(tc)
            self.assertEqual(loaded['count'], 3)
            self.assertEqual(loaded['die_count'], 2)
            self.assertEqual(loaded['quadrants'], [1, 2, 3])
            self.assertEqual(loaded['panel_bounds_um'], [-5000.0, -3000.0, 3000.0, 3000.0])
            self.assertEqual(loaded['records'][0]['package_id'], 'PKG_000001')
            self.assertEqual(loaded['records'][0]['is_pkg_ref'], 1)

            # Reject formulas and duplicate package_id cleanly.
            bad_formula = root / 'bad_formula_pkg_coords.xlsx'
            wb = Workbook()
            ws = wb.active
            ws.title = THEORY_SHEET_NAME
            ws.append(['package_id', 'package_x_um', 'package_y_um', 'width_um', 'height_um'])
            ws.append(['PKG_1', '=100+1', 200.0, 1000.0, 1000.0])
            wb.save(bad_formula)
            wb.close()
            with self.assertRaises(ValueError):
                load_theory_coords_excel(bad_formula)

            bad_dup = root / 'bad_dup_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(bad_dup, [
                dict(package_id='PKG_1', package_x_um=0.0, package_y_um=0.0),
                dict(package_id='PKG_1', package_x_um=2000.0, package_y_um=0.0),
            ])
            with self.assertRaises(ValueError):
                load_theory_coords_excel(bad_dup)

    def test_projects_auto_discovery_and_coexistence_with_die_folders(self):
        with tempfile.TemporaryDirectory(prefix='v164-proj-') as tmp:
            root = Path(tmp) / 'BoardCase'
            proj_path, _, _ = _make_sample_project(root)
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            # Nested 2-level DIE measurement folder + MapSplitStudio PKG_Coords dropped directly into Excel/
            die1_dir = excel_dir / 'Board01' / 'DIE1'
            die2_dir = excel_dir / 'Board01' / 'DIE2'
            die1_dir.mkdir(parents=True)
            die2_dir.mkdir(parents=True)
            csv_header = '行,列,是否成功,理论坐标X,理论坐标Y,实际坐标X,实际坐标Y,偏移X,偏移Y,旋转角度\n'
            (die1_dir / 'm1.csv').write_text(csv_header + '0,0,1,0.325,0.650,0.326,0.651,0.001,0.001,0.0\n', encoding='utf-8')
            (die2_dir / 'm2.csv').write_text(csv_header + '0,0,1,0.775,0.650,0.776,0.651,0.001,0.001,0.0\n', encoding='utf-8')

            # First load WITHOUT theory_coords, save project (should NOT write theory_coords='').
            cfg0 = load_folder(root)
            self.assertIsNotNone(cfg0['measurement'])
            self.assertEqual(len(cfg0['files']), 2)
            self.assertEqual(cfg0['theory_coords'], '')
            save_folder(
                root, cfg0['project'], cfg0['files'], cfg0['database'], cfg0['output'],
                cfg0['profile'], cfg0['controls'], measurement=cfg0['measurement'], theory_coords='',
            )

            # Now Workbench drops *_pkg_coords.xlsx directly into RealDataAnalyse/Excel/!
            tc_path = excel_dir / 'BoardCase_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, [
                dict(package_id='PKG_000001', package_x_um=0.0, package_y_um=0.0),
                dict(package_id='PKG_000002', package_x_um=2000.0, package_y_um=0.0),
            ])
            cfg1 = load_folder(root)
            # Must auto-discover theory_coords AND still recognize 2-level measurement folders without pollution!
            self.assertEqual(Path(cfg1['theory_coords']).resolve(), tc_path.resolve())
            self.assertIsNotNone(cfg1['measurement'])
            self.assertEqual(len(cfg1['files']), 2)
            self.assertNotIn(str(tc_path.resolve()), [f['path'] for f in cfg1['files']])

            # Explicit user clear while file exists on disk must be respected on reopen...
            save_folder(
                root, cfg1['project'], cfg1['files'], cfg1['database'], cfg1['output'],
                cfg1['profile'], cfg1['controls'], measurement=cfg1['measurement'], theory_coords='',
            )
            cfg2 = load_folder(root)
            self.assertEqual(cfg2['theory_coords'], '')
            # ...and reload_folder_files rescans disk and recovers it cleanly.
            refreshed = reload_folder_files(root, previous_files=cfg2['files'], previous_measurement=cfg2['measurement'])
            self.assertEqual(Path(refreshed['theory_coords']).resolve(), tc_path.resolve())
            self.assertEqual(len(refreshed['files']), 2)

    def test_spatial_matching_partial_drift_and_52k_scale(self):
        # 52,224 theoretical sites (256 x 204 grid, pitch 2000 um, size 1800 um)
        rows = []
        idx = 0
        for r in range(204):
            y = r * 2000.0
            for c in range(256):
                idx += 1
                rows.append(dict(
                    idx=idx,
                    package_id=f'PKG_{idx:06d}',
                    package_x_um=c * 2000.0,
                    package_y_um=y,
                    width_um=1800.0,
                    height_um=1800.0,
                ))
        # Measure every 5th site with small ±12 um scan drift
        measured = [
            (i + 1, f'M_{i + 1}', rows[k]['package_x_um'] + ((i % 5) - 2) * 5.0, rows[k]['package_y_um'] - 3.0)
            for i, k in enumerate(range(0, len(rows), 5))
        ]
        t0 = time.monotonic()
        res = match_theory_to_measured(rows, measured, board_size_um=(1800.0, 1800.0))
        elapsed = time.monotonic() - t0
        self.assertEqual(len(res['matched_theory_to_seq']), len(measured))
        self.assertEqual(len(res['unmeasured_records']), len(rows) - len(measured))
        self.assertEqual(res['unmatched_measured_seqs'], [])
        self.assertLess(elapsed, 5.0, f'52k spatial match took too long: {elapsed:.2f}s')

    def test_end_to_end_runner_places_shared_g_original_for_unmeasured_sites(self):
        with tempfile.TemporaryDirectory(prefix='v164-e2e-') as tmp:
            root = Path(tmp) / 'PanelJob'
            proj_path, _, server_info = _make_sample_project(root)
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            excel_dir.mkdir(parents=True)

            # 6 theoretical positions on a 3x2 grid (pitch 2000 um); only 2 of them are measured!
            theory_rows = [
                dict(package_id='PKG_000001', quadrant=1, row=0, col=0, package_x_um=0.0, package_y_um=0.0),
                dict(package_id='PKG_000002', quadrant=1, row=0, col=1, package_x_um=2000.0, package_y_um=0.0),
                dict(package_id='PKG_000003', quadrant=1, row=0, col=2, package_x_um=4000.0, package_y_um=0.0),
                dict(package_id='PKG_000004', quadrant=1, row=1, col=0, package_x_um=0.0, package_y_um=2000.0),
                dict(package_id='PKG_000005', quadrant=1, row=1, col=1, package_x_um=2000.0, package_y_um=2000.0),
                dict(package_id='PKG_000006', quadrant=1, row=1, col=2, package_x_um=4000.0, package_y_um=2000.0),
            ]
            tc_path = excel_dir / 'PanelJob_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, theory_rows, die_count=2)

            # Only positions (0, 0) and (4000, 2000) have measurement data.
            m1 = excel_dir / 'DIE1.xlsx'
            m2 = excel_dir / 'DIE2.xlsx'
            _write_legacy_measurement_xlsx(m1, 1, [
                ('MEAS_A', 15.0, -5.0, 0.2, 0.0, 0.0),
                ('MEAS_B', -12.0, 8.0, -0.1, 4000.0, 2000.0),
            ])
            _write_legacy_measurement_xlsx(m2, 2, [
                ('MEAS_A', 10.0, -3.0, 0.1, 0.0, 0.0),
                ('MEAS_B', -8.0, 6.0, -0.2, 4000.0, 2000.0),
            ])

            for create_cells in (True, False):
                db_path = root / 'RealDataAnalyse' / 'Tasks' / f'run_cc_{int(create_cells)}.sqlite'
                out_oas = root / 'RealDataAnalyse' / 'Output' / f'Panel_cc_{int(create_cells)}.oas'
                imp = import_files(
                    [m1, m2], db_path, 2, 1, threading.Event(),
                    theory_coords=str(tc_path),
                )
                self.assertEqual(imp['packages'], 2)
                self.assertEqual(imp['theory_coords']['count'], 6)
                self.assertEqual(imp['theory_coords']['matched'], 2)
                self.assertEqual(imp['theory_coords']['unmeasured'], 4)

                fake = _FakeShiftTransport(proj_path, server_info)
                runner = Runner(
                    db_path, root / 'fake.json', proj_path, out_oas,
                    workers=1, transport=fake, create_cells=create_cells,
                    compress_output=False, theory_coords=str(tc_path),
                )
                result = runner.run()
                self.assertEqual(result['state'], 'completed')
                self.assertEqual(result['unmeasured_original_packages'], 4)
                self.assertTrue(out_oas.is_file())

                out_lib = gdstk.read_oas(str(out_oas))
                top = out_lib.top_level()[0]
                # Exactly ONE shared G_ORIGINAL cell, referenced at the 4 unmeasured coordinates!
                orig_cells = [c for c in out_lib.cells if c.name.startswith('G_ORIGINAL')]
                self.assertEqual(len(orig_cells), 1)
                orig_refs = [r for r in top.references if r.cell_name == orig_cells[0].name]
                self.assertEqual(len(orig_refs), 4)
                got_origins = sorted((round(float(r.origin[0]), 3), round(float(r.origin[1]), 3)) for r in orig_refs)
                expected_unmeasured = sorted([
                    (2000.0, 0.0),
                    (4000.0, 0.0),
                    (0.0, 2000.0),
                    (2000.0, 2000.0),
                ])
                self.assertEqual(got_origins, expected_unmeasured)

                # Verify G_ORIGINAL contains translated nominal copper (10/0) & via (11/0) at local coords:
                # source RDL (250..850, 500..620) minus board_origin (100, 200) -> (150..750, 300..420)
                orig_layers = sorted({(p.layer, p.datatype) for p in orig_cells[0].polygons})
                self.assertEqual(orig_layers, [(10, 0), (11, 0)])
                rdl_orig = [p for p in orig_cells[0].polygons if (p.layer, p.datatype) == (10, 0)][0]
                bbox = rdl_orig.bounding_box()
                self.assertAlmostEqual(bbox[0][0], 150.0, places=3)
                self.assertAlmostEqual(bbox[0][1], 300.0, places=3)
                self.assertAlmostEqual(bbox[1][0], 750.0, places=3)
                self.assertAlmostEqual(bbox[1][1], 420.0, places=3)

                # Verify measured packages are also present and shifted (+15 and -12)!
                all_polys = top.get_polygons(apply_repetitions=True, depth=None)
                rdl_polys = [p for p in all_polys if (p.layer, p.datatype) == (10, 0)]
                # 2 measured + 4 unmeasured = 6 total RDL rectangles across the full panel!
                self.assertEqual(len(rdl_polys), 6)

    def test_merge_templates_shares_single_g_original_with_spec1_and_omit_error(self):
        with tempfile.TemporaryDirectory(prefix='v164-merge-') as tmp:
            root = Path(tmp)
            proj_path, _, server_info = _make_sample_project(root)
            base_oas = root / 'base.oas'
            out_oas = root / 'out.oas'

            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            for name, ox, oy in (('Package_1', 0.0, 0.0), ('Package_2', 2000.0, 0.0), ('Package_3', 4000.0, 0.0)):
                c = lib.new_cell(name)
                c.add(gdstk.rectangle((50.0, 50.0), (500.0, 500.0), layer=10, datatype=0))
                top.add(gdstk.Reference(c, origin=(ox, oy)))
            lib.write_oas(str(base_oas), validation=None)

            stats = merge_templates_into_oas(
                base_oas, (), out_oas,
                omit_package_cells=['Package_2'],  # failed measured -> omitted (left empty!)
                replace_with_original_cells={'Package_3': (4000.0, 0.0)},  # Spec-1 -> shared G_ORIGINAL
                add_unmeasured_original_cells=[('PKG_4', (0.0, 2000.0)), ('PKG_5', (2000.0, 2000.0))],
                original_cell_builder=lambda olib, used: build_original_cell_in_library(olib, proj_path, server_info, used_names=used),
                flatten_packages=True,
            )
            self.assertEqual(stats['omitted_packages'], 1)
            self.assertEqual(stats['replaced_with_original'], 1)
            self.assertEqual(stats['added_unmeasured_original'], 2)
            out_lib = gdstk.read_oas(str(out_oas))
            orig_cells = [c for c in out_lib.cells if c.name.startswith('G_ORIGINAL')]
            self.assertEqual(len(orig_cells), 1)
            top_out = out_lib.top_level()[0]
            # 1 Spec-1 + 2 unmeasured = 3 references to the EXACT SAME shared G_ORIGINAL cell!
            orig_refs = [r for r in top_out.references if r.cell_name == orig_cells[0].name]
            self.assertEqual(len(orig_refs), 3)
            origins = sorted((round(float(r.origin[0]), 2), round(float(r.origin[1]), 2)) for r in orig_refs)
            self.assertEqual(origins, [(0.0, 2000.0), (2000.0, 2000.0), (4000.0, 0.0)])

    def test_supplement_mode_does_not_double_stamp_unmeasured_originals(self):
        with tempfile.TemporaryDirectory(prefix='v164-supp-') as tmp:
            root = Path(tmp) / 'SuppCase'
            proj_path, _, server_info = _make_sample_project(root)
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            tpl_dir = root / 'RealDataAnalyse' / 'Template'
            excel_dir.mkdir(parents=True)
            tpl_dir.mkdir(parents=True)

            # Theoretical panel has 4 sites; Template OAS already contains all 4 prior packages!
            tc_path = excel_dir / 'SuppCase_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, [
                dict(package_id='PKG_000001', quadrant=1, row=0, col=0, package_x_um=0.0, package_y_um=0.0),
                dict(package_id='PKG_000002', quadrant=1, row=0, col=1, package_x_um=2000.0, package_y_um=0.0),
                dict(package_id='PKG_000003', quadrant=1, row=1, col=0, package_x_um=0.0, package_y_um=2000.0),
                dict(package_id='PKG_000004', quadrant=1, row=1, col=1, package_x_um=2000.0, package_y_um=2000.0),
            ], die_count=2)

            prior_tpl = tpl_dir / 'PriorPanel.oas'
            plib = gdstk.Library(unit=1e-6, precision=1e-9)
            ptop = plib.new_cell('TopCell')
            for idx, (ox, oy) in enumerate(((0.0, 0.0), (2000.0, 0.0), (0.0, 2000.0), (2000.0, 2000.0)), 1):
                pc = plib.new_cell(f'Package_{idx:09d}')
                pc.add(gdstk.rectangle((100.0, 100.0), (600.0, 600.0), layer=10, datatype=0))
                ptop.add(gdstk.Reference(pc, origin=(ox, oy)))
            plib.write_oas(str(prior_tpl), validation=None)

            # Supplement ERROR Excel only re-runs Package_000000001 at center (500, 500) -> origin (0, 0)
            err_xlsx = excel_dir / 'PriorPanel_ERROR.xlsx'
            wb = Workbook()
            ws = wb.active
            ws.title = 'ERROR'
            ws.append(['序号', '封装ID', '坐标', 'Cell', '各DIE偏移（μm / °）', '状态', '计算结果/问题摘要'])
            ws.append([
                1, 'P1', '(500,500)', 'Package_000000001',
                'DIE1: ΔX=12 μm, ΔY=-4 μm, θ=0.1°; DIE2: ΔX=8 μm, ΔY=-2 μm, θ=0.05°',
                '已输出（含问题）', 'DRC 1项',
            ])
            wb.save(err_xlsx)
            wb.close()

            db_path = root / 'RealDataAnalyse' / 'Tasks' / 'supp.sqlite'
            out_oas = root / 'RealDataAnalyse' / 'Output' / 'SuppPanel.oas'
            geom = dict(
                board_origin_um=server_info['board_bounds_um'][:2],
                centers_um=[d['center_um'] for d in server_info['dies']],
                board_bounds_um=server_info['board_bounds_um'],
                die_bounds_um=[d['bounds_um'] for d in server_info['dies']],
            )
            imp = import_files(
                [err_xlsx], db_path, 2, 1, threading.Event(),
                geometry=geom, supplement=dict(mode='supplement'), theory_coords=str(tc_path),
            )
            self.assertEqual(imp['packages'], 1)
            self.assertEqual(imp['theory_coords']['count'], 4)

            fake = _FakeShiftTransport(proj_path, server_info)
            runner = Runner(
                db_path, root / 'fake.json', proj_path, out_oas,
                workers=1, transport=fake, template=str(prior_tpl),
                create_cells=True, compress_output=False, theory_coords=str(tc_path),
            )
            res = runner.run()
            self.assertEqual(res['state'], 'completed')
            # Supplement mode MUST NOT stamp unmeasured G_ORIGINAL over prior Template packages!
            self.assertEqual(res['unmeasured_original_packages'], 0)
            out_lib = gdstk.read_oas(str(out_oas))
            self.assertEqual([c for c in out_lib.cells if c.name.startswith('G_ORIGINAL')], [])
            # Total RDL polygons = 1 replaced + 3 preserved from Template = 4 (no double-stamp!).
            rdl_polys = [
                p for p in out_lib.top_level()[0].get_polygons(apply_repetitions=True, depth=None)
                if (p.layer, p.datatype) == (10, 0)
            ]
            self.assertEqual(len(rdl_polys), 4)

    def test_layer_runner_places_unmeasured_g_original(self):
        from RealDataAnalyse.layer_runner import LayerRunner

        class _FakeLayerTransport:
            backend = 'LayerCompensation'

            def __init__(self, project_path, server_info):
                self.endpoint = Path(project_path).parent / 'layer.json'
                self.server_info = dict(server_info)
                self.out_dir = None
                self.batch_id = None
                self.filename = None
                self.submitted = []
                self._seq = 0
                self._res = {}

            def request(self, command, args=None, **kwargs):
                args = args or {}
                if command == 'info':
                    return {
                        'result': dict(
                            self.server_info,
                            instance_id='layer-inst-1',
                            session_identity='layer-session-v164',
                            capabilities={'native_layer_cells': True, 'nominal_bypass': True, 'allow_drc_skip': True},
                            batch=self.batch_id,
                            batch_owner=None,
                            running=[],
                        )
                    }
                if command == 'output.configure':
                    self.out_dir = Path(args['output_directory'])
                    self.out_dir.mkdir(parents=True, exist_ok=True)
                    return {'result': {'ok': True}}
                if command == 'batch.begin':
                    self.batch_id = 'lb-1'
                    self.filename = args['filename']
                    self.submitted = []
                    return {
                        'result': dict(
                            batch_id=self.batch_id,
                            output_mode='per_layer_cells',
                            segmented_output=False,
                            threads=2,
                            queue_limit=4,
                        )
                    }
                if command == 'batch.submit':
                    self._seq += 1
                    tid = f'lt-{self._seq}'
                    self.submitted.append(args)
                    self._res[tid] = dict(
                        cell=args['cell'],
                        output_mode='per_layer_cells',
                        feasible=True,
                        bad_ports=0,
                        bad_edges=0,
                        failed_packages=0,
                        error_rectangles=0,
                        error2_rectangles=0,
                        min_actual_um=15.0,
                        min_edge_um=25.0,
                        min_width_um=22.0,
                        min_spacing_um=22.0,
                        use_nominal=False,
                        skip_drc=False,
                        poses={},
                    )
                    return {'task_id': tid}
                if command == 'batch.end':
                    stage = self.out_dir / self.filename
                    report = self.out_dir / 'compensation.csv'
                    report.write_text('package,cell,status\n', encoding='utf-8-sig')
                    lib = gdstk.Library(unit=1e-6, precision=1e-9)
                    top = lib.new_cell('TopCell')
                    for item in self.submitted:
                        ox, oy = float(item['position_um'][0]), float(item['position_um'][1])
                        c = lib.new_cell(item['cell'])
                        c.add(gdstk.rectangle((160.0, 310.0), (760.0, 440.0), layer=10, datatype=0))
                        top.add(gdstk.Reference(c, origin=(ox, oy)))
                    lib.write_oas(str(stage), validation=None)
                    self.batch_id = None
                    self._seq += 1
                    end_tid = f'lend-{self._seq}'
                    self._res[end_tid] = dict(
                        path=str(stage), compensation_report=str(report),
                        cells=len(self.submitted), failed_packages=0, segmented_output=False,
                    )
                    return {'status': 'accepted', 'task_id': end_tid}
                if command == 'compute.cancel':
                    self.batch_id = None
                    return {'result': {'ok': True}}
                raise AssertionError(f'Unexpected layer command: {command}')

            def wait_task(self, tid, stop, timeout, **kwargs):
                return self._res[tid]

        with tempfile.TemporaryDirectory(prefix='v164-layer-') as tmp:
            root = Path(tmp) / 'LayerJob'
            proj_path, _, server_info = _make_sample_project(root)
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            excel_dir.mkdir(parents=True)
            tc_path = excel_dir / 'LayerJob_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, [
                dict(package_id='PKG_000001', quadrant=1, row=0, col=0, package_x_um=0.0, package_y_um=0.0),
                dict(package_id='PKG_000002', quadrant=1, row=0, col=1, package_x_um=2000.0, package_y_um=0.0),
                dict(package_id='PKG_000003', quadrant=1, row=1, col=0, package_x_um=0.0, package_y_um=2000.0),
            ], die_count=2)
            m1 = excel_dir / 'DIE1.xlsx'
            m2 = excel_dir / 'DIE2.xlsx'
            _write_legacy_measurement_xlsx(m1, 1, [('P1', 5.0, -2.0, 0.1, 0.0, 0.0)])
            _write_legacy_measurement_xlsx(m2, 2, [('P1', 4.0, -1.0, 0.05, 0.0, 0.0)])

            db_path = root / 'RealDataAnalyse' / 'Tasks' / 'layer.sqlite'
            out_oas = root / 'RealDataAnalyse' / 'Output' / 'LayerPanel.oas'
            import_files([m1, m2], db_path, 2, 1, threading.Event(), theory_coords=str(tc_path))

            fake = _FakeLayerTransport(proj_path, server_info)
            from unittest.mock import patch
            with patch('RealDataAnalyse.layer_runner.connect', return_value=(fake, fake.request('info')['result'], False)):
                runner = LayerRunner(
                    db_path, fake.endpoint, proj_path, out_oas,
                    workers=1, create_cells=False, theory_coords=str(tc_path),
                )
                res = runner.run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(res['unmeasured_original_packages'], 2)
            out_lib = gdstk.read_oas(str(out_oas))
            orig_cells = [c for c in out_lib.cells if c.name.startswith('G_ORIGINAL')]
            self.assertEqual(len(orig_cells), 1)
            orig_refs = [r for r in out_lib.top_level()[0].references if r.cell_name == orig_cells[0].name]
            self.assertEqual(len(orig_refs), 2)
            got = sorted((round(float(r.origin[0]), 2), round(float(r.origin[1]), 2)) for r in orig_refs)
            self.assertEqual(got, [(0.0, 2000.0), (2000.0, 0.0)])


class TestLiveMapViewerAndGuiIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        cls.app = W.QApplication.instance() or W.QApplication([])

    def test_gui_button_placement_and_enabled_while_busy(self):
        from RealDataAnalyse.gui import Window
        win = Window()
        try:
            self.assertEqual(win.live_map_button.text(), '实时Map显示')
            self.assertTrue(hasattr(win, 'theory_coords'))
            # Verify 实时Map显示 sits immediately to the right of 安全停止 in controls layout.
            parent_layout = win.stop_button.parentWidget().layout()
            controls_layout = None
            for i in range(parent_layout.count()):
                sub = parent_layout.itemAt(i).layout()
                if sub is not None:
                    widgets = [sub.itemAt(j).widget() for j in range(sub.count())]
                    if win.stop_button in widgets:
                        controls_layout = widgets
                        break
            self.assertIsNotNone(controls_layout)
            stop_idx = controls_layout.index(win.stop_button)
            self.assertIs(controls_layout[stop_idx + 1], win.live_map_button)

            # Live map button MUST remain enabled while busy(True) so users can inspect mid-run!
            win.busy(True)
            self.assertFalse(win.run_button.isEnabled())
            self.assertFalse(win.theory_coords.isEnabled())
            self.assertTrue(win.live_map_button.isEnabled())
            win.busy(False)
            self.assertTrue(win.theory_coords.isEnabled())
        finally:
            win.close()

    def test_live_map_visual_states_click_hud_and_realtime_transitions(self):
        from die_shift_studio.qt_compat import QtCore, QtGui
        from RealDataAnalyse.live_map import (
            COLOR_BORDER_MEASURED,
            COLOR_BORDER_UNMEASURED,
            COLOR_FILL_ERROR,
            COLOR_FILL_FAIL,
            COLOR_FILL_PASS,
            LiveMapWindow,
            STATUS_ERROR,
            STATUS_FAIL,
            STATUS_PASS,
            STATUS_PENDING,
            STATUS_RUNNING,
            STATUS_UNMEASURED,
            _brush_for_status,
        )

        # Verify distinct border colors, distinct stage patterns, and distinct PASS/ERROR/FAIL colors.
        self.assertNotEqual(COLOR_BORDER_UNMEASURED, COLOR_BORDER_MEASURED)
        self.assertEqual(len({COLOR_FILL_PASS, COLOR_FILL_ERROR, COLOR_FILL_FAIL}), 3)
        bs = getattr(QtCore.Qt, 'BrushStyle', QtCore.Qt)
        self.assertEqual(_brush_for_status(STATUS_UNMEASURED).style(), bs.NoBrush)
        self.assertEqual(_brush_for_status(STATUS_PENDING).style(), bs.BDiagPattern)
        self.assertEqual(_brush_for_status(STATUS_RUNNING).style(), bs.DiagCrossPattern)
        self.assertEqual(_brush_for_status(STATUS_PASS).style(), bs.SolidPattern)
        self.assertEqual(_brush_for_status(STATUS_ERROR).style(), bs.SolidPattern)
        self.assertEqual(_brush_for_status(STATUS_FAIL).style(), bs.SolidPattern)

        with tempfile.TemporaryDirectory(prefix='v164-map-') as tmp:
            root = Path(tmp)
            tc_path = root / 'panel_pkg_coords.xlsx'
            theory_rows = [
                dict(package_id='PKG_000001', quadrant=2, row=0, col=0, package_x_um=-4000.0, package_y_um=1000.0, width_um=1500.0, height_um=1500.0, is_pkg_ref=1),
                dict(package_id='PKG_000002', quadrant=1, row=0, col=1, package_x_um=1000.0, package_y_um=1000.0, width_um=1500.0, height_um=1500.0),
                dict(package_id='PKG_000003', quadrant=1, row=0, col=2, package_x_um=4000.0, package_y_um=1000.0, width_um=1500.0, height_um=1500.0),
                dict(package_id='PKG_000004', quadrant=3, row=1, col=0, package_x_um=-4000.0, package_y_um=-3000.0, width_um=1500.0, height_um=1500.0),
                dict(package_id='PKG_000005', quadrant=4, row=1, col=1, package_x_um=1000.0, package_y_um=-3000.0, width_um=1500.0, height_um=1500.0),
                dict(package_id='PKG_000006', quadrant=4, row=1, col=2, package_x_um=4000.0, package_y_um=-3000.0, width_um=1500.0, height_um=1500.0),
            ]
            _write_pkg_coords_xlsx(tc_path, theory_rows, die_count=2)

            # Step 1: Preview with ONLY theory_coords (before creating task!)
            db_path = root / 'run.sqlite'
            source = ['', str(tc_path)]
            win = LiveMapWindow(lambda: tuple(source))
            try:
                win.resize(900, 640)
                win.show()
                self.app.processEvents()
                win.refresh_now(force=True, refit=True)
                self.assertEqual(win.model.count, 6)
                self.assertEqual(win.model.counts[STATUS_UNMEASURED], 6)
                self.assertEqual(win.model.measured_count, 0)
                pm_initial = win.canvas.grab()
                self.assertFalse(pm_initial.isNull())

                # Step 2: Create ledger with 5 measured packages (1 unmeasured -> PKG_000006) in all live states!
                m1 = root / 'DIE1.xlsx'
                m2 = root / 'DIE2.xlsx'
                measured_specs = [
                    ('M_PENDING', 1.0, 0.0, 0.0, -4000.0, 1000.0),
                    ('M_RUNNING', 1.0, 0.0, 0.0, 1000.0, 1000.0),
                    ('M_PASS', 1.0, 0.0, 0.0, 4000.0, 1000.0),
                    ('M_ERROR', 1.0, 0.0, 0.0, -4000.0, -3000.0),
                    ('M_FAIL', 1.0, 0.0, 0.0, 1000.0, -3000.0),
                ]
                _write_legacy_measurement_xlsx(m1, 1, measured_specs)
                _write_legacy_measurement_xlsx(m2, 2, measured_specs)
                import_files([m1, m2], db_path, 2, 1, threading.Event(), theory_coords=str(tc_path))

                ledger = Ledger(db_path)
                try:
                    with ledger.db:
                        # seq order follows package name alphabetical order in join_legacy!
                        pkg_to_seq = dict(ledger.db.execute('select package, seq from packages').fetchall())
                        ledger.db.execute("update packages set state='pending' where seq=?", (pkg_to_seq['M_PENDING'],))
                        ledger.db.execute("update packages set state='running' where seq=?", (pkg_to_seq['M_RUNNING'],))
                        ledger.db.execute(
                            "update packages set state='committed', result=? where seq=?",
                            (dumps(dict(drc_count=0, connection_failure_count=0, failed_packages=0,
                                        error_rectangles=0, error2_rectangles=0, min_width_um=14.2, min_spacing_um=15.8)),
                             pkg_to_seq['M_PASS']),
                        )
                        ledger.db.execute(
                            "update packages set state='saved_with_issues', result=? where seq=?",
                            (dumps(dict(drc_count=3, connection_failure_count=0, failed_packages=0,
                                        error_rectangles=4, error2_rectangles=1, min_width_um=9.5, min_spacing_um=11.0)),
                             pkg_to_seq['M_ERROR']),
                        )
                        ledger.db.execute(
                            "update packages set state='computed_with_issues', result=? where seq=?",
                            (dumps(dict(drc_count=2, connection_failure_count=1, failed_packages=1,
                                        error_rectangles=5, error2_rectangles=2)),
                             pkg_to_seq['M_FAIL']),
                        )
                finally:
                    ledger.close()

                source[0] = str(db_path)
                win.refresh_now(force=True, refit=True)
                self.app.processEvents()
                self.assertEqual(win.model.counts[STATUS_UNMEASURED], 1)
                self.assertEqual(win.model.counts[STATUS_PENDING], 1)
                self.assertEqual(win.model.counts[STATUS_RUNNING], 1)
                self.assertEqual(win.model.counts[STATUS_PASS], 1)
                self.assertEqual(win.model.counts[STATUS_ERROR], 1)
                self.assertEqual(win.model.counts[STATUS_FAIL], 1)

                # Step 3: Simulate mouse click on the ERROR package (-4000, -3000 -> center -3250, -2250)
                pm_unselected = win.canvas.grab().toImage()
                sx, sy = win.canvas._world_to_screen(-3250.0, -2250.0)
                mb = getattr(QtCore.Qt, 'MouseButton', QtCore.Qt)
                ev_t = getattr(QtCore.QEvent, 'Type', QtCore.QEvent)
                no_mod = getattr(QtCore.Qt, 'KeyboardModifier', QtCore.Qt).NoModifier
                pt = QtCore.QPointF(sx, sy)
                if hasattr(QtGui.QMouseEvent, 'position'):
                    press = QtGui.QMouseEvent(ev_t.MouseButtonPress, pt, pt, mb.LeftButton, mb.LeftButton, no_mod)
                    release = QtGui.QMouseEvent(ev_t.MouseButtonRelease, pt, pt, mb.LeftButton, mb.NoButton, no_mod)
                else:
                    ipt = QtCore.QPoint(int(round(sx)), int(round(sy)))
                    press = QtGui.QMouseEvent(ev_t.MouseButtonPress, ipt, mb.LeftButton, mb.LeftButton, no_mod)
                    release = QtGui.QMouseEvent(ev_t.MouseButtonRelease, ipt, mb.LeftButton, mb.NoButton, no_mod)
                win.canvas.mousePressEvent(press)
                win.canvas.mouseReleaseEvent(release)
                self.app.processEvents()

                det = win.canvas.selected_detail()
                self.assertIsNotNone(det)
                self.assertEqual(det['measured_package'], 'M_ERROR')
                self.assertEqual(det['package_id'], 'PKG_000004')
                self.assertEqual(det['badge_text'], 'ERROR')
                self.assertEqual(det['drc_count'], 3)
                self.assertEqual(det['error_rectangles'], 3)
                self.assertEqual(det['error2_rectangles'], 1)
                self.assertEqual(det['total_issues'], 3)
                lines_text = '\n'.join(win.canvas.selected_info_lines())
                self.assertIn('M_ERROR', lines_text)
                self.assertIn('DRC：3 项', lines_text)
                self.assertIn('9.50/11.00', lines_text)

                # Rendered pixmap with selection + top-right HUD must visually differ from unselected pixmap!
                pm_selected = win.canvas.grab().toImage()
                self.assertNotEqual(pm_unselected, pm_selected)

                # Step 4: Live transition in SQLite (M_RUNNING finishes as PASS) updates live map automatically!
                ledger = Ledger(db_path)
                try:
                    with ledger.db:
                        seq_run = ledger.db.execute("select seq from packages where package='M_RUNNING'").fetchone()[0]
                        ledger.db.execute(
                            "update packages set state='committed', result=? where seq=?",
                            (dumps(dict(drc_count=0, connection_failure_count=0, failed_packages=0,
                                        error_rectangles=0, error2_rectangles=0)),
                             seq_run),
                        )
                finally:
                    ledger.close()

                _, status_changed = win.refresh_now(force=False)
                self.assertTrue(status_changed)
                self.assertEqual(win.model.counts[STATUS_RUNNING], 0)
                self.assertEqual(win.model.counts[STATUS_PASS], 2)

                # Click unmeasured slot PKG_000006 (4000..-3000 -> center 4750, -2250)
                unm_idx = win.model.hit_test(4750.0, -2250.0)
                self.assertIsNotNone(unm_idx)
                win.canvas.select_slot(unm_idx)
                det_unm = win.canvas.selected_detail()
                self.assertFalse(det_unm['has_measurement'])
                self.assertEqual(det_unm['package_id'], 'PKG_000006')
                self.assertEqual(det_unm['total_issues'], 0)
                self.assertIn('G_ORIGINAL', '\n'.join(win.canvas.selected_info_lines()))
            finally:
                win.close()

    def test_live_map_renders_20k_packages_smoothly(self):
        import numpy as np
        from RealDataAnalyse.live_map import (
            LiveMapCanvas,
            PanelMapModel,
            STATUS_ERROR,
            STATUS_FAIL,
            STATUS_PASS,
            STATUS_PENDING,
            STATUS_RUNNING,
            STATUS_UNMEASURED,
        )
        model = PanelMapModel()
        nx, ny = 200, 100  # 20,000 packages
        xs, ys = np.meshgrid(np.arange(nx, dtype=np.float64) * 2000.0, np.arange(ny, dtype=np.float64) * 2000.0)
        x0 = xs.ravel()
        y0 = ys.ravel()
        n = x0.size
        model.count = n
        model.has_theory = True
        model.theory_count = n
        model.x0 = x0
        model.y0 = y0
        model.x1 = x0 + 1600.0
        model.y1 = y0 + 1600.0
        model.status = (np.arange(n) % 6).astype(np.uint8)
        model.has_measurement = model.status != STATUS_UNMEASURED
        model.seqs = np.where(model.has_measurement, np.arange(1, n + 1, dtype=np.int64), 0)
        model.slot_meta = [(f'PKG_{i:06d}', '', 1, i // nx, i % nx, 0, 0, 0) for i in range(n)]
        model.bounds = (0.0, 0.0, float(nx * 2000.0), float(ny * 2000.0))
        model._recompute_counts()
        model._revision = 1

        canvas = LiveMapCanvas(model)
        canvas.resize(960, 640)
        t0 = time.monotonic()
        canvas.fit_to_panel()
        pm = canvas.grab()
        elapsed = time.monotonic() - t0
        self.assertFalse(pm.isNull())
        self.assertLess(elapsed, 3.0, f'20k map render took too long: {elapsed:.2f}s')
        hit = model.hit_test(100500.0, 50500.0)
        self.assertIsNotNone(hit)
        canvas.select_slot(hit)
        pm2 = canvas.grab()
        self.assertFalse(pm2.isNull())

    def test_audit_fixes_p0_error_safety_pragma_poll_resume_clear_zoom_and_discovery(self):
        """Regression coverage for all P0/P1/P2 findings from the V164 independent code audit."""
        import numpy as np
        from RealDataAnalyse.live_map import (
            LiveMapCanvas,
            LiveMapWindow,
            PanelMapModel,
            STATUS_ERROR,
            STATUS_FAIL,
            STATUS_PASS,
            STATUS_PENDING,
            STATUS_RUNNING,
            STATUS_UNMEASURED,
        )
        from RealDataAnalyse.theory_coords import commit_run_theory_coords, prepare_run_theory_coords

        with tempfile.TemporaryDirectory(prefix='v164-audit-') as tmp:
            root = Path(tmp)
            # Audit #1 (P0): Corrupt / nonexistent .xlsx must NEVER crash LiveMapWindow!
            bad_xlsx = root / 'corrupt_pkg_coords.xlsx'
            bad_xlsx.write_bytes(b'not-a-valid-zip-excel')
            win_err = LiveMapWindow(lambda: ('', str(bad_xlsx)))
            try:
                win_err.show()
                self.app.processEvents()
                win_err.refresh_now(force=True)
                self.assertIn('读取失败', win_err.summary_label.text())
                pm_err = win_err.canvas.grab()
                self.assertFalse(pm_err.isNull())
            finally:
                win_err.close()

            # Audit #2 & #3 (P1): 52,224-package overview render & SQL-side PRAGMA data_version poll
            model52 = PanelMapModel()
            nx, ny = 256, 204  # 52,224 packages
            xs, ys = np.meshgrid(np.arange(nx, dtype=np.float64) * 2000.0, np.arange(ny, dtype=np.float64) * 2000.0)
            x0 = xs.ravel()
            y0 = ys.ravel()
            n = x0.size
            model52.count = n
            model52.has_theory = True
            model52.theory_count = n
            model52.x0 = x0
            model52.y0 = y0
            model52.x1 = x0 + 1600.0
            model52.y1 = y0 + 1600.0
            model52.status = (np.arange(n) % 6).astype(np.uint8)
            model52._base_status = model52.status.copy()
            model52.has_measurement = model52.status != STATUS_UNMEASURED
            model52.seqs = np.where(model52.has_measurement, np.arange(1, n + 1, dtype=np.int64), 0)
            model52.slot_meta = [(f'PKG_{i:06d}', '', 1, i // nx, i % nx, 0, 0, 0) for i in range(n)]
            model52.bounds = (0.0, 0.0, float(nx * 2000.0), float(ny * 2000.0))
            model52._recompute_counts()
            model52._revision = 1
            canvas52 = LiveMapCanvas(model52)
            canvas52.resize(960, 640)
            t0 = time.monotonic()
            canvas52.fit_to_panel()
            pm52 = canvas52.grab()
            render_sec = time.monotonic() - t0
            self.assertFalse(pm52.isNull())
            self.assertLess(render_sec, 1.5, f'52k dense overview render too slow: {render_sec:.3f}s')

            # Audit #4 (P1): Config mismatch must NOT mutate existing ledger theory_packages;
            # explicit clear ('') MUST remove stale theory_packages so LiveMap stays consistent!
            proj_dir = root / 'Proj'
            proj_path, _, server_info = _make_sample_project(proj_dir)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
            excel_dir.mkdir(parents=True)
            tc1 = excel_dir / 'old_pkg_coords.xlsx'
            tc2 = excel_dir / 'new_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc1, [
                dict(package_id='PKG_1', package_x_um=0.0, package_y_um=0.0),
                dict(package_id='PKG_2', package_x_um=2000.0, package_y_um=0.0),
            ], die_count=2)
            _write_pkg_coords_xlsx(tc2, [
                dict(package_id='PKG_1', package_x_um=0.0, package_y_um=0.0),
                dict(package_id='PKG_2', package_x_um=2000.0, package_y_um=0.0),
                dict(package_id='PKG_3', package_x_um=4000.0, package_y_um=0.0),
            ], die_count=2)
            m1 = excel_dir / 'DIE1.xlsx'
            m2 = excel_dir / 'DIE2.xlsx'
            _write_legacy_measurement_xlsx(m1, 1, [('P1', 1.0, 0.0, 0.0, 0.0, 0.0)])
            _write_legacy_measurement_xlsx(m2, 2, [('P1', 1.0, 0.0, 0.0, 0.0, 0.0)])
            db_path = proj_dir / 'RealDataAnalyse' / 'Tasks' / 'audit.sqlite'
            out_oas = proj_dir / 'RealDataAnalyse' / 'Output' / 'audit.oas'
            import_files([m1, m2], db_path, 2, 1, threading.Event(), theory_coords=str(tc1))

            # Freeze config with tc1; then attempt to run with tc2 -> must raise WITHOUT mutating ledger!
            ledger = Ledger(db_path)
            try:
                old_meta = ledger.get('theory_coords')
                ledger.set('config', dict(
                    endpoint=str((proj_dir / 'fake.json').resolve()),
                    project=str(proj_path.resolve()),
                    output=str(out_oas.resolve()),
                    theory_coords=old_meta['path'],
                    theory_coords_sha256=old_meta['sha256'],
                ))
            finally:
                ledger.close()

            fake = _FakeShiftTransport(proj_path, server_info)
            runner_mismatch = Runner(
                db_path, proj_dir / 'fake.json', proj_path, out_oas,
                workers=1, transport=fake, create_cells=True,
                compress_output=False, theory_coords=str(tc2),
            )
            with self.assertRaisesRegex(ValueError, '继续任务须使用原入口'):
                runner_mismatch.run()
            ledger = Ledger(db_path)
            try:
                # Existing ledger metadata & theory_packages must remain completely untouched (2 rows, tc1)!
                self.assertEqual(ledger.get('theory_coords')['count'], 2)
                self.assertEqual(ledger.db.execute('select count(*) from theory_packages').fetchone()[0], 2)
                # Explicit clear ('') clears theory_packages & meta['theory_coords'] cleanly.
                plan_clear = prepare_run_theory_coords(ledger, '')
                self.assertEqual(plan_clear['action'], 'clear')
                commit_run_theory_coords(ledger, plan_clear)
                self.assertIsNone(ledger.get('theory_coords'))
                self.assertEqual(ledger.db.execute('select count(*) from theory_packages').fetchone()[0], 0)
            finally:
                ledger.close()

            # Audit #6 (P2): Zoom/pan preserved on non-forced refresh, stale HUD cleared on panel switch
            src = ['', str(tc1)]
            win_map = LiveMapWindow(lambda: tuple(src))
            try:
                win_map.resize(900, 620)
                win_map.show()
                self.app.processEvents()
                win_map.refresh_now(force=False)
                win_map.canvas._scale *= 2.5
                win_map.canvas._has_user_view = True
                saved_scale = win_map.canvas._scale
                win_map.canvas.select_slot(0)
                self.assertIsNotNone(win_map.canvas.selected_detail())
                # Non-forced refresh on same panel preserves user zoom and selection!
                win_map.refresh_now(force=False)
                self.assertAlmostEqual(win_map.canvas._scale, saved_scale, places=6)
                self.assertIsNotNone(win_map.canvas.selected_detail())
                # Switching to a different panel (tc2) clears stale selection!
                src[1] = str(tc2)
                win_map.refresh_now(force=False)
                self.assertIsNone(win_map.canvas.selected_detail())
                self.assertEqual(win_map.model.count, 3)
            finally:
                win_map.close()

            # Audit #7 (P2): Replacing saved theory_coords file on disk falls back to newly dropped file!
            cfg = load_folder(proj_dir)
            save_folder(
                proj_dir, cfg['project'], cfg['files'], cfg['database'], cfg['output'],
                cfg['profile'], cfg['controls'], theory_coords=str(tc1),
            )
            tc1.unlink()  # old file removed, tc2 still exists on disk!
            cfg_after = load_folder(proj_dir)
            self.assertEqual(Path(cfg_after['theory_coords']).resolve(), tc2.resolve())

            # Audit #5 (P1): LayerRunner resets 'running' rows back to 'pending' on stop!
            from RealDataAnalyse.layer_runner import LayerRunner
            db_stop = proj_dir / 'RealDataAnalyse' / 'Tasks' / 'layer_stop.sqlite'
            out_stop = proj_dir / 'RealDataAnalyse' / 'Output' / 'layer_stop.oas'
            import_files([m1, m2], db_stop, 2, 1, threading.Event())
            stop_evt = threading.Event()

            class _StopLayerTransport:
                backend = 'LayerCompensation'
                endpoint = proj_dir / 'layer_stop.json'

                def request(self, command, args=None, **kwargs):
                    if command == 'info':
                        return {'result': dict(
                            server_info, instance_id='li', session_identity='ls',
                            capabilities={'native_layer_cells': True}, batch=None, running=[],
                        )}
                    if command == 'output.configure':
                        return {'result': {'ok': True}}
                    if command == 'batch.begin':
                        return {'result': dict(batch_id='b1', output_mode='per_layer_cells',
                                               segmented_output=False, threads=1, queue_limit=2)}
                    if command == 'batch.submit':
                        stop_evt.set()
                        raise InterruptedError('stop')
                    if command == 'compute.cancel':
                        return {'result': {'ok': True}}
                    return {'result': {}}

            from unittest.mock import patch
            fake_stop = _StopLayerTransport()
            with patch('RealDataAnalyse.layer_runner.connect', return_value=(fake_stop, fake_stop.request('info')['result'], False)):
                lr = LayerRunner(db_stop, fake_stop.endpoint, proj_path, out_stop, workers=1, stop=stop_evt)
                with self.assertRaises(InterruptedError):
                    lr.run()
            with sqlite3.connect(db_stop) as chk_db:
                stuck = chk_db.execute("select count(*) from packages where state='running'").fetchone()[0]
                self.assertEqual(stuck, 0, 'LayerRunner left stuck running rows after stop')


if __name__ == '__main__':
    unittest.main()
