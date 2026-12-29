"""Tests for V181: TransInfo-less multi-Partition discovery, pre-run warning dialog,
and report-only (no formal OAS drawing output) computation across all backends and CLI."""
import csv
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

import gdstk
import openpyxl

from RealDataAnalyse import excel, headless, projects, quadrants
from RealDataAnalyse.layer_runner import LayerRunner
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, read_task_metadata
from RealDataAnalyse.ws_policy import STRATEGY_NONE, normalize_ws_gate
from test_realdata_errors import FakeService

ROOT = Path(__file__).resolve().parents[1]


def _make_two_die_project(root: Path, *, name: str = 'P26C10010001-A') -> tuple[Path, Path, dict]:
    """Create a minimal 2-DIE project folder with a real GDS drawing."""
    proj_dir = root / name
    proj_dir.mkdir(parents=True, exist_ok=True)
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    # Package outline: 2200 x 3300 um centered at (0, 0)
    top.add(gdstk.rectangle((-1100.0, -1650.0), (1100.0, 1650.0), layer=127, datatype=0))
    # DIE 1 centered at (0.0, +380.6), DIE 2 centered at (+0.1, -1028.4)
    top.add(gdstk.rectangle((-845.0, -611.0), (845.0, 1372.2), layer=128, datatype=0))
    top.add(gdstk.rectangle((-669.0, -1324.0), (669.2, -732.8), layer=128, datatype=0))
    top.add(gdstk.rectangle((-200.0, 200.0), (200.0, 220.0), layer=2, datatype=0))
    gds_path = proj_dir / 'case.gds'
    lib.write_gds(str(gds_path))

    proj_json = proj_dir / 'case.dshift.json'
    proj_json.write_text(json.dumps({
        'gds_path': 'case.gds',
        'roles': {'127/0': '封装边框', '128/0': '芯片边框', '2/0': '固定RDL'},
        'parameters': {'line_width_um': 10.0, 'line_space_um': 8.0},
    }, ensure_ascii=False), encoding='utf-8')
    geom = dict(
        board_origin_um=[-1100.0, -1650.0],
        centers_um=[[0.0, 380.6], [0.1, -1028.4]],
        board_bounds_um=[-1100.0, -1650.0, 1100.0, 1650.0],
        die_bounds_um=[[-845.0, -611.0, 845.0, 1372.2], [-669.0, -1324.0, 669.2, -732.8]],
    )
    return proj_dir, proj_json, geom


def _write_partition_csv(path: Path, rows: list[list], *, encoding: str = 'utf-8-sig') -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding=encoding, newline='') as fh:
        writer = csv.writer(fh)
        writer.writerow(['行', '列', '是否成功', '理论坐标X', '理论坐标Y', '实际坐标X', '实际坐标Y', '偏移X', '偏移Y', '旋转角度'])
        for row in rows:
            writer.writerow(row)


def _populate_partitions_only(excel_dir: Path, *, qs=(1, 2), local_overlap=False,
                              mark_offset_101=(0.0, 0.3806), mark_offset_102=(0.0001, -1.0284),
                              include_partition0=False, include_tolerance_noise=True,
                              include_border_empty=True) -> None:
    """Populate Partition*/101/AllDieoffsetInfo.csv and Partition*/102/AllDieoffsetInfo.csv without TransInfo.txt."""
    quad_base = {
        1: (20.0, 20.0),
        2: (-50.0, 20.0),
        3: (-50.0, -50.0),
        4: (20.0, -50.0),
    }
    step_x, step_y = 2.5, 3.5

    def _make_rows(q, chip_off, is_ref=False):
        bx, by = (0.0, 0.0) if local_overlap else quad_base.get(q, (20.0 * q, 20.0))
        rows = []
        r_vals = range(0, 4) if include_border_empty else range(1, 3)
        c_vals = range(0, 4) if include_border_empty else range(1, 3)
        for r in r_vals:
            for c in c_vals:
                tx = bx + c * step_x + chip_off[0]
                ty = by + (3 - r) * step_y + chip_off[1]
                is_active = (1 <= r <= 2 and 1 <= c <= 2)
                if not is_active:
                    rows.append([r, c, 0, f'{tx:.4f}', f'{ty:.4f}', f'{tx:.4f}', f'{ty:.4f}', '0.0000', '0.0000', '0.0000'])
                    continue
                if is_ref:
                    rows.append([r, c, 1, f'{tx:.4f}', f'{ty:.4f}', f'{tx:.4f}', f'{ty:.4f}', '0.0000', '0.0000', '0.0000'])
                else:
                    # Deterministic non-zero shifts; Q1 (1,2) has large shift so tests can trigger FAIL/ERROR.
                    dx = 0.001 * (q + r) if not (q == 1 and r == 1 and c == 2) else 0.025
                    dy = -0.001 * (c + 1)
                    ang = 0.05 * q
                    ax, ay = tx + dx, ty + dy
                    rows.append([r, c, 1, f'{tx:.4f}', f'{ty:.4f}', f'{ax:.4f}', f'{ay:.4f}',
                                 f'{dx:.4f}', f'{dy:.4f}', f'{ang:.4f}'])
        return rows

    if include_partition0:
        p0_101, p0_102 = [], []
        for q in qs:
            p0_101.extend(_make_rows(q, mark_offset_101, is_ref=True))
            p0_102.extend(_make_rows(q, mark_offset_102, is_ref=True))
        _write_partition_csv(excel_dir / 'Partition0' / '101' / 'AllDieoffsetInfo.csv', p0_101)
        _write_partition_csv(excel_dir / 'Partition0' / '102' / 'AllDieoffsetInfo.csv', p0_102)

    for q in qs:
        _write_partition_csv(excel_dir / f'Partition{q}' / '101' / 'AllDieoffsetInfo.csv', _make_rows(q, mark_offset_101))
        _write_partition_csv(excel_dir / f'Partition{q}' / '102' / 'AllDieoffsetInfo.csv', _make_rows(q, mark_offset_102))
        if include_tolerance_noise:
            (excel_dir / f'Partition{q}' / '101' / 'All10Tolerance.csv').write_text('noise\n', encoding='utf-8')
            (excel_dir / f'Partition{q}' / '102' / 'All20Tolerance.csv').write_text('noise\n', encoding='utf-8')


class FakeYieldService(FakeService):
    """FakeService supporting create_cells, per-package W/S, DRC/FAIL receipts, and optional mid-run stop."""

    def __init__(self, root: Path, *, project_path: Path, geom: dict, stop_after_begin: int = 0, stop_event=None):
        super().__init__(root)
        self.project_path = str(project_path.resolve())
        self.geom = geom
        self.submitted_cells = []
        self.create_cells_flag = True
        self.cell_meta = {}
        self.stop_after_begin = stop_after_begin
        self.stop_event = stop_event

    def request(self, command, args=None, **kwargs):
        args = args or {}
        if command == 'info':
            res = super().request(command, args, **kwargs)['result']
            res.update(
                ready=True,
                project=self.project_path,
                source=str((Path(self.project_path).parent / 'case.gds').resolve()),
                die_count=len(self.geom['centers_um']),
                board_bounds_um=list(self.geom['board_bounds_um']),
                dies=[
                    dict(center_um=c, bounds_um=b)
                    for c, b in zip(self.geom['centers_um'], self.geom['die_bounds_um'])
                ],
                batch=self.batch_id,
                batch_owner=self.owner,
                session_identity=self.identity,
            )
            return {'status': 'ok', 'result': res}
        if command == 'batch.begin':
            self.create_cells_flag = bool(args.get('create_cells', True))
            self.cell_meta = {}
            rep = super().request(command, args, **kwargs)
            rep['result']['create_cells'] = self.create_cells_flag
            return rep
        if command == 'batch.submit':
            self.submitted_cells.append(args['cell'])
            dies = args.get('dies') or []
            max_dx = max((abs(float(d.get('dx_um', 0.0))) for d in dies), default=0.0)
            rep = super().request(command, args, **kwargs)
            tid = rep['task_id']
            row = self.tasks[tid]
            if max_dx >= 20.0:
                row['drc_count'] = 1
                row['drc_issues'] = [dict(kind='线宽不足')]
                row['error_rectangles'] = 1
                row['min_width_um'] = 8.5
                row['min_spacing_um'] = 11.2
                self.cell_meta[args['cell']] = ('drc', 1)
            elif len(self.submitted_cells) == 5:
                row['connection_failure_count'] = 1
                row['failed_packages'] = 1
                row['drc_count'] = 1
                row['error_rectangles'] = 1
                row['partial_output'] = True
                row['omitted_region_count'] = 1
                row['failure_layer'] = {'layer': 65534, 'datatype': 0, 'name': 'FAIL'}
                row['min_width_um'] = 11.0
                row['min_spacing_um'] = 10.5
                self.cell_meta[args['cell']] = ('fail', 1)
            else:
                row['min_width_um'] = 11.5
                row['min_spacing_um'] = 10.8
                self.cell_meta[args['cell']] = ('ok', 0)
            return rep
        if command == 'batch.end':
            import shapely
            from die_shift_studio.oas_stream import Store
            store = Store(
                self.output, .001, 1024**2,
                error_layer=(65535, 0),
                failure_layer=(65534, 0),
                create_cells=self.create_cells_flag,
            )
            try:
                for cell, row in self.rows.items():
                    kind, _cnt = self.cell_meta.get(cell, ('ok', 0))
                    errs = [{'bounds_um': (0.0, 0.0, 2.0, 2.0), 'die_ids': [1]}] if kind in ('drc', 'fail') else []
                    fail_outline = shapely.box(0, 0, 10, 10).wkb if kind == 'fail' else None
                    store.add(
                        cell,
                        {'1/0': [shapely.box(0, 0, 10, 10).wkb]},
                        row['position_um'], (0, 0),
                        errors=errs,
                        failure_outline=fail_outline,
                        die_count=2,
                    )
                receipt = store.write(self.output / self.filename)
            finally:
                store.close()
            self.batch_id = None
            self.tasks['end'] = receipt
            if self.stop_after_begin and self.begin_count == self.stop_after_begin and self.stop_event is not None:
                self.stop_event.set()
            return dict(status='accepted', task_id='end')
        return super().request(command, args, **kwargs)


class FakeLayerService:
    """Minimal mock for LayerRunner per-layer external service."""

    backend = 'LayerCompensation'

    def __init__(self, project_path: Path, geom: dict):
        self.project_path = str(project_path.resolve())
        self.geom = geom
        self.endpoint = project_path.parent / 'RealDataAnalyse' / 'Cache' / 'fake_layer.json'
        self.out_dir = None
        self.filename = None
        self.rows = []
        self.batch_id = None
        self.tasks = {}

    def request(self, command, args=None, **kwargs):
        args = args or {}
        if command == 'info':
            return {
                'status': 'ok',
                'result': {
                    'ready': True,
                    'project': self.project_path,
                    'source': str((Path(self.project_path).parent / 'case.gds').resolve()),
                    'die_count': len(self.geom['centers_um']),
                    'board_bounds_um': list(self.geom['board_bounds_um']),
                    'dies': [
                        dict(center_um=c, bounds_um=b)
                        for c, b in zip(self.geom['centers_um'], self.geom['die_bounds_um'])
                    ],
                    'session_identity': 'fake-layer-v181',
                    'batch': self.batch_id,
                    'capabilities': {'native_layer_cells': True, 'nominal_bypass': True, 'allow_drc_skip': True},
                },
            }
        if command == 'output.configure':
            self.out_dir = Path(args['output_directory'])
            return {'status': 'ok', 'result': {}}
        if command == 'batch.begin':
            self.batch_id = 'layer-batch-1'
            self.filename = args['filename']
            self.rows = []
            return {
                'status': 'ok',
                'result': {
                    'batch_id': self.batch_id,
                    'output_mode': 'per_layer_cells',
                    'segmented_output': False,
                    'queue_limit': 4,
                    'threads': 2,
                    'nominal_bypass': bool(args.get('nominal_bypass')),
                    'allow_drc_skip': bool(args.get('allow_drc_skip')),
                },
            }
        if command == 'batch.submit':
            tid = f'lt-{len(self.tasks) + 1}'
            dies = args.get('dies') or []
            max_dx = max((abs(float(d.get('dx_um', 0.0))) for d in dies), default=0.0)
            feasible = max_dx < 20.0
            rec = {
                'cell': args['cell'],
                'output_mode': 'per_layer_cells',
                'feasible': feasible,
                'bad_ports': 0 if feasible else 1,
                'bad_edges': 0,
                'failed_packages': 0 if feasible else 1,
                'error_rectangles': 0 if feasible else 1,
                'error2_rectangles': 0,
                'use_nominal': bool(args.get('use_nominal')),
                'skip_drc': bool(args.get('skip_drc')),
                'min_actual_um': 5.0 if feasible else 1.2,
                'min_edge_um': 12.0,
                'min_width_um': 11.2,
                'min_spacing_um': 10.4,
                'poses': {'RDL1': {'dx': 1.0, 'dy': -0.5, 'angle': 0.0, 'disabled': False}},
                'retained_failed_geometry': True,
            }
            self.rows.append((args['cell'], feasible))
            self.tasks[tid] = rec
            return {'status': 'accepted', 'task_id': tid}
        if command == 'batch.end':
            tid = f'lt-end-{len(self.tasks) + 1}'
            stage = self.out_dir / self.filename
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            lib.new_cell('TopCell')
            lib.write_oas(str(stage))
            csv_path = self.out_dir / 'compensation.csv'
            with csv_path.open('w', encoding='utf-8-sig', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['package', 'cell', 'status', 'dx_um', 'dy_um'])
                for cname, ok in self.rows:
                    w.writerow([cname, cname, 'PASS' if ok else 'FAIL', 1.0, -0.5])
            failed = sum(1 for _, ok in self.rows if not ok)
            self.tasks[tid] = {
                'cells': len(self.rows),
                'failed_packages': failed,
                'path': str(stage),
                'segmented_output': False,
                'compensation_report': str(csv_path),
            }
            self.batch_id = None
            return {'status': 'accepted', 'task_id': tid}
        if command in ('batch.cancel', 'compute.cancel'):
            self.batch_id = None
            return {'status': 'ok', 'result': {}}
        raise AssertionError(f'Unexpected command: {command}')

    def wait_task(self, task_id, *_args, **_kwargs):
        return self.tasks[task_id]


class TestV181PartitionsOnlyNoLayout(unittest.TestCase):
    def test_01_discovery_load_and_reload_partitions_only_variants(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir, _proj_json, _geom = _make_two_die_project(root)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
            _populate_partitions_only(excel_dir, qs=(1, 2, 3, 4), include_partition0=True)

            loaded = projects.load_folder(proj_dir)
            meas = loaded['measurement']
            self.assertIsNotNone(meas)
            self.assertEqual(meas['format'], quadrants.PARTITIONS_ONLY_FORMAT)
            self.assertTrue(meas['no_layout_output'])
            self.assertEqual(meas['partitions'], [1, 2, 3, 4])
            self.assertEqual(loaded['controls']['dies'], 2)
            # Only Partition1..4 AllDieoffsetInfo.csv (8 files); Partition0 and Tolerance CSVs excluded!
            rel_paths = [Path(f['path']).relative_to(excel_dir).as_posix() for f in loaded['files']]
            self.assertEqual(len(rel_paths), 8)
            self.assertTrue(all(p.endswith('AllDieoffsetInfo.csv') for p in rel_paths))
            self.assertFalse(any(p.startswith('Partition0/') for p in rel_paths))

            # Reload preserves partitions_only state cleanly
            reloaded = projects.reload_folder_files(proj_dir, loaded['files'], loaded['measurement'])
            self.assertEqual(reloaded['measurement']['format'], quadrants.PARTITIONS_ONLY_FORMAT)
            self.assertEqual(reloaded['measurement']['partitions'], [1, 2, 3, 4])
            self.assertEqual(reloaded['die_count'], 2)

            # Save + reload roundtrip retains measurement equality
            projects.save_folder(
                proj_dir, loaded['project'], loaded['files'], loaded['database'], loaded['output'],
                loaded['profile'], loaded['controls'], measurement=loaded['measurement'],
            )
            loaded2 = projects.load_folder(proj_dir)
            self.assertEqual(loaded2['measurement'], loaded['measurement'])

    def test_02_nested_partial_partitions_and_transrecord_without_transinfo(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir, _proj_json, _geom = _make_two_die_project(root)
            panel_dir = proj_dir / 'RealDataAnalyse' / 'Excel' / 'P26C99990001-A'
            _populate_partitions_only(panel_dir, qs=(1, 2), include_partition0=False)
            # Even if a leftover TransRecord.csv exists without TransInfo.txt, fall into partitions-only cleanly
            (panel_dir / 'TransRecord.csv').write_text('偏移,0,0\n区域1旋转角度,0\n', encoding='utf-8')

            loaded = projects.load_folder(proj_dir)
            self.assertEqual(loaded['measurement']['format'], quadrants.PARTITIONS_ONLY_FORMAT)
            self.assertEqual(loaded['measurement']['partitions'], [1, 2])
            self.assertEqual(len(loaded['files']), 4)

    def test_03_single_partition0_wrapper_remains_production_2level(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir, _proj_json, _geom = _make_two_die_project(root)
            wrapper = proj_dir / 'RealDataAnalyse' / 'Excel' / 'Partition0'
            (wrapper / '101').mkdir(parents=True)
            (wrapper / '102').mkdir(parents=True)
            (wrapper / '101' / 'Measurements_1.csv').write_text('h\n', encoding='utf-8')
            (wrapper / '102' / 'Measurements_1.csv').write_text('h\n', encoding='utf-8')

            loaded = projects.load_folder(proj_dir)
            self.assertNotEqual(loaded['measurement'].get('format'), quadrants.PARTITIONS_ONLY_FORMAT)
            self.assertEqual(Path(loaded['measurement']['root']).resolve(), wrapper.resolve())

    def test_04_ingest_in_die_marks_and_overlapping_local_quadrants(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir, proj_json, geom = _make_two_die_project(root)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
            # Deliberately use in-DIE mark offsets (NOT exact DIE centers) AND overlapping local (0,0) quadrant frames
            _populate_partitions_only(
                excel_dir, qs=(1, 2), local_overlap=True,
                mark_offset_101=(-0.05, 0.25), mark_offset_102=(0.35, -0.90),
            )
            loaded = projects.load_folder(proj_dir)
            db = proj_dir / 'RealDataAnalyse' / 'Tasks' / 'po.sqlite'
            res = excel.import_files(
                [f['path'] for f in loaded['files']], db, 2, 2, threading.Event(),
                profile=loaded['profile'], measurement=loaded['measurement'],
                project=str(proj_json), geometry=geom, skip_failed_measurements=True,
            )
            self.assertTrue(res['no_layout_output'])
            self.assertEqual(res['packages'], 8)  # 2 quadrants * 2x2 active sites = 8 (12 border empty rows excluded!)
            self.assertEqual(res['die_names'], ['101', '102'])
            # Verify overlapping local quadrant positions were cleanly separated for Map visualization
            ledger = Ledger(db)
            try:
                self.assertTrue(ledger.get('no_layout_output'))
                xs_by_q = {1: [], 2: []}
                for pkg, raw in ledger.db.execute('select package, payload from packages'):
                    q = int(pkg.split(':')[0])
                    xs_by_q[q].append(json.loads(raw)['position_um'][0])
                self.assertGreater(min(xs_by_q[1]), max(xs_by_q[2]) + 2200.0)
            finally:
                ledger.close()

    def test_05_real_sh22_partitions_without_transinfo_matches_exact_sites(self):
        sh22_excel = ROOT / 'Jobs' / 'SH22_四象限验证' / 'RealDataAnalyse' / 'Excel'
        if not (sh22_excel / 'Partition1' / '101' / 'AllDieoffsetInfo.csv').is_file():
            self.skipTest('SH22_四象限验证 fixture absent')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir, proj_json, geom = _make_two_die_project(root)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
            # Copy ONLY a compact slice of Partition1 & Partition2 rows (including active + border empty + failed)
            for q in (1, 2):
                for chip in ('101', '102'):
                    src = sh22_excel / f'Partition{q}' / chip / 'AllDieoffsetInfo.csv'
                    lines = src.read_bytes().decode('gb18030').splitlines()
                    picked = [lines[0]]
                    for ln in lines[1:]:
                        cols = ln.split(',')
                        r, c = int(cols[0]), int(cols[1])
                        if (r in (0, 5, 6)) and (c in (0, 97, 98)):
                            picked.append(ln)
                    dst = excel_dir / f'Partition{q}' / chip / 'AllDieoffsetInfo.csv'
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text('\n'.join(picked) + '\n', encoding='utf-8-sig')
            loaded = projects.load_folder(proj_dir)
            self.assertEqual(loaded['measurement']['format'], quadrants.PARTITIONS_ONLY_FORMAT)
            db = proj_dir / 'RealDataAnalyse' / 'Tasks' / 'sh22_po.sqlite'
            res = excel.import_files(
                [f['path'] for f in loaded['files']], db, 2, 2, threading.Event(),
                profile=loaded['profile'], measurement=loaded['measurement'],
                project=str(proj_json), geometry=geom, skip_failed_measurements=True,
            )
            # Active rows are r in (5, 6), c in (97, 98) -> 4 per quadrant = 8 packages; r=0 / c=0 border rows excluded!
            self.assertEqual(res['packages'], 8)
            self.assertEqual(res['die_names'], ['101', '102'])

    def test_06_runner_scheme1_report_only_no_oas_and_resume(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir, proj_json, geom = _make_two_die_project(root)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
            _populate_partitions_only(excel_dir, qs=(1, 2))
            loaded = projects.load_folder(proj_dir)
            db = Path(loaded['database'])
            out_oas = Path(loaded['output'])

            excel.import_files(
                [f['path'] for f in loaded['files']], db, 2, 2, threading.Event(),
                profile=loaded['profile'], measurement=loaded['measurement'],
                project=str(proj_json), geometry=geom, skip_failed_measurements=True,
            )

            svc = FakeYieldService(root / 'svc', project_path=proj_json, geom=geom)
            ws_gate = normalize_ws_gate(dict(enabled=True, strategy=STRATEGY_NONE, width_um=10.0, spacing_um=8.0))
            runner = Runner(
                db, root / 'ep.json', proj_json, out_oas,
                workers=2, retries=0, timeout=10, transport=svc,
                compress_output=True, result_options={'optimize_drawing': True, 'compact': True},
                ws_gate=ws_gate, save_final_map=True,
            )
            res = runner.run()

            self.assertEqual(res['state'], 'completed')
            self.assertTrue(res['no_layout_output'])
            self.assertEqual(res['output'], '')
            # ZERO .oas / .gds drawing files in Output/!
            out_files = list(out_oas.parent.iterdir())
            self.assertFalse(any(p.suffix.lower() in ('.oas', '.gds', '.oasis') for p in out_files), out_files)
            self.assertFalse(out_oas.exists())
            # Yield report Excel, 2 quadrant TXT maps, and Map PNG MUST exist!
            yield_xlsx = Path(res['yield_excel'])
            self.assertTrue(yield_xlsx.is_file())
            self.assertEqual(len(res['txt_maps']), 2)
            for tm in res['txt_maps']:
                self.assertTrue(Path(tm).is_file())
            self.assertTrue(Path(res['map_image']).is_file())

            # Verify Yield Excel metrics: Q1 has 4 scanned (1 width fail), Q2 has 4 scanned (1 offset/conn fail), Q3 & Q4 blank!
            wb = openpyxl.load_workbook(yield_xlsx, data_only=False)
            ws = wb['Sheet1']
            self.assertEqual(ws['D5'].value, 8)   # Total scanned
            self.assertEqual(ws['F8'].value, 1)   # Width over (Q1)
            self.assertEqual(ws['F7'].value, 1)   # Offset/conn over (Q2)
            self.assertEqual(ws['D11'].value, 6)  # Total pass
            self.assertEqual(ws['D12'].value, 2)  # Total fail
            self.assertEqual(ws['D17'].value, 4)  # A1 scanned
            self.assertEqual(ws['D29'].value, 4)  # A2 scanned
            self.assertIsNone(ws['D41'].value)    # A3 absent -> blank
            self.assertIsNone(ws['D53'].value)    # A4 absent -> blank
            wb.close()

            # Verify temp shard OAS cache cleaned up
            batches_dir = proj_dir / 'RealDataAnalyse' / 'Cache' / 'Batches'
            if batches_dir.exists():
                self.assertEqual(list(batches_dir.rglob('*.oas')), [])

            # Re-running completed task DB returns cleanly without writing any OAS
            res2 = Runner(
                db, root / 'ep.json', proj_json, out_oas,
                workers=2, retries=0, timeout=10, transport=svc,
                compress_output=True, result_options={'optimize_drawing': True, 'compact': True},
                ws_gate=ws_gate, save_final_map=True,
            ).run()
            self.assertTrue(res2['no_layout_output'])
            self.assertEqual(res2['output'], '')
            self.assertFalse(out_oas.exists())

    def test_07_layer_runner_scheme2_report_only_no_oas(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir, proj_json, geom = _make_two_die_project(root)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
            _populate_partitions_only(excel_dir, qs=(1, 2))
            loaded = projects.load_folder(proj_dir)
            db = Path(loaded['database'])
            out_oas = Path(loaded['output'])

            excel.import_files(
                [f['path'] for f in loaded['files']], db, 2, 2, threading.Event(),
                profile=loaded['profile'], measurement=loaded['measurement'],
                project=str(proj_json), geometry=geom, skip_failed_measurements=True,
            )

            fake_layer = FakeLayerService(proj_json, geom)
            with patch('RealDataAnalyse.layer_runner.connect', return_value=(fake_layer, fake_layer.request('info')['result'], False)):
                runner = LayerRunner(
                    db, fake_layer.endpoint, proj_json, out_oas,
                    workers=2, retries=0, timeout=10, save_final_map=True,
                )
                res = runner.run()

            self.assertEqual(res['state'], 'completed')
            self.assertTrue(res['no_layout_output'])
            self.assertEqual(res['output'], '')
            # ZERO .oas / .gds files in Output/!
            out_files = list(out_oas.parent.iterdir())
            self.assertFalse(any(p.suffix.lower() in ('.oas', '.gds', '.oasis') for p in out_files), out_files)
            self.assertFalse(out_oas.exists())
            # Reports MUST exist: yield Excel, 2 TXT maps, Map PNG, compensation.csv, *_compensation.xlsx!
            self.assertTrue(Path(res['yield_excel']).is_file())
            self.assertEqual(len(res['txt_maps']), 2)
            self.assertTrue(Path(res['map_image']).is_file())
            self.assertTrue(Path(res['compensation_report']).is_file())
            self.assertTrue(Path(res['compensation_excel']).is_file())
            self.assertEqual(res['failed_packages'], 1)

    def test_08_headless_inspect_and_import_run_no_oas(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir, proj_json, geom = _make_two_die_project(root)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
            _populate_partitions_only(excel_dir, qs=(1, 2))

            result_inspect = root / 'inspect.json'
            rc_insp = headless.run_cli([
                '--project', str(proj_dir),
                '--action', 'inspect',
                '--result', str(result_inspect),
            ])
            self.assertEqual(rc_insp, 0)
            insp = json.loads(result_inspect.read_text(encoding='utf-8'))
            self.assertEqual(insp['measurement_mode'], quadrants.PARTITIONS_ONLY_FORMAT)
            self.assertTrue(insp['no_layout_output'])

            svc = FakeYieldService(root / 'svc', project_path=proj_json, geom=geom)
            result_run = root / 'run_result.json'
            status_run = root / 'status.json'
            rc_run = headless.run_cli(
                [
                    '--project', str(proj_dir),
                    '--action', 'import-and-run',
                    '--result', str(result_run),
                    '--status-file', str(status_run),
                    '--workers', '2',
                    '--retries', '0',
                ],
                transport_override=svc,
            )
            self.assertEqual(rc_run, 0)
            out_data = json.loads(result_run.read_text(encoding='utf-8'))
            self.assertTrue(out_data['no_layout_output'])
            self.assertEqual(out_data['outputs']['output_oas'], '')
            self.assertTrue(Path(out_data['outputs']['yield_excel']).is_file())
            self.assertEqual(len(out_data['outputs']['txt_maps']), 2)
            self.assertTrue(Path(out_data['outputs']['map_image']).is_file())
            self.assertTrue(any('TransInfo' in w for w in out_data.get('warnings', [])))
            out_dir = proj_dir / 'RealDataAnalyse' / 'Output'
            self.assertFalse(any(p.suffix.lower() in ('.oas', '.gds', '.oasis') for p in out_dir.iterdir()))

    def test_09_gui_warning_popup_cancel_and_continue_no_oas(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets
        from RealDataAnalyse.gui import Window

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir, proj_json, geom = _make_two_die_project(root)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
            _populate_partitions_only(excel_dir, qs=(1, 2))
            loaded = projects.load_folder(proj_dir)
            db = Path(loaded['database'])
            out_oas = Path(loaded['output'])
            excel.import_files(
                [f['path'] for f in loaded['files']], db, 2, 2, threading.Event(),
                profile=loaded['profile'], measurement=loaded['measurement'],
                project=str(proj_json), geometry=geom, skip_failed_measurements=True,
            )

            win = Window()
            try:
                win.project_root = proj_dir
                win.folder.setText(str(proj_dir))
                win.project.setText(str(proj_json))
                win.database.setText(str(db))
                win.output.setText(str(out_oas))
                win.measurement = loaded['measurement']
                win.supplement = None
                win.shared_profile = loaded['profile']
                win.set_files(loaded['files'])
                win.dies.setValue(2)
                win.update_supplement_banner()

                # Banner must warn clearly about missing TransInfo / no OAS output
                self.assertFalse(win.supplement_label.isHidden())
                self.assertIn('TransInfo', win.supplement_label.text())
                self.assertIn('不输出正式 OAS 图纸', win.supplement_label.text())

                # 1) User clicks Cancel in pre-run warning dialog -> must NOT start execute()!
                confirm_calls = []
                with patch.object(win, '_confirm_no_transinfo_run', side_effect=lambda parts: (confirm_calls.append(list(parts)), False)[1]), \
                     patch.object(win, 'execute', return_value=True) as mock_exec:
                    started = win.do_run()
                self.assertFalse(started)
                self.assertEqual(confirm_calls, [[1, 2]])
                mock_exec.assert_not_called()

                # 2) User clicks Continue -> starts execute() with no_layout_output=True and shows report-only completion!
                captured_done = {}
                def _fake_execute(work, done_cb, *_a, **kw):
                    captured_done['op'] = kw.get('operation')
                    captured_done['done'] = done_cb
                    return True

                with patch.object(win, '_confirm_no_transinfo_run', return_value=True) as mock_confirm, \
                     patch.object(win, 'execute', side_effect=_fake_execute):
                    started2 = win.do_run()
                self.assertTrue(started2)
                mock_confirm.assert_called_once_with([1, 2])
                self.assertIn('不输出图纸', captured_done['op'])

                # Invoke done callback and inspect completion dialog text & path
                fake_yield = str(out_oas.parent / 'P26C10010001-A.xlsx')
                captured_done['done']({
                    'state': 'completed',
                    'output': '',
                    'no_layout_output': True,
                    'yield_excel': fake_yield,
                    'txt_maps': ['m1.txt', 'm2.txt'],
                    'chip_summary': {'packages': 8},
                    'issue_packages': 2,
                    'failed_packages': 1,
                    'spec1_packages': 0,
                })
                self.assertIsNotNone(win.completion_dialog)
                self.assertIn('未输出图纸', win.completion_dialog.windowTitle())
                self.assertEqual(win.completion_path.text(), fake_yield)
                self.assertIn('未输出正式 OAS 图纸', win.completion_summary.text())
                win.completion_dialog.close()

                # 3) Automated suppress_completion_dialog=True must NOT pop modal dialog
                with patch.object(win, '_confirm_no_transinfo_run', side_effect=AssertionError('Must not pop dialog')), \
                     patch.object(win, 'execute', return_value=True) as mock_exec3:
                    started3 = win.do_run(suppress_completion_dialog=True)
                self.assertTrue(started3)
                mock_exec3.assert_called_once()
            finally:
                win.close()
                app.processEvents()

    def test_10_pause_resume_and_100pct_bypass_in_no_layout_mode(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir, proj_json, geom = _make_two_die_project(root)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
            _populate_partitions_only(excel_dir, qs=(1, 2))
            loaded = projects.load_folder(proj_dir)
            db = Path(loaded['database'])
            out_oas = Path(loaded['output'])
            excel.import_files(
                [f['path'] for f in loaded['files']], db, 2, 2, threading.Event(),
                profile=loaded['profile'], measurement=loaded['measurement'],
                project=str(proj_json), geometry=geom, skip_failed_measurements=True,
            )

            # Part A: Pause after sealing segment 1, then resume cleanly without config mismatch or OAS creation
            stop1 = threading.Event()
            svc = FakeYieldService(root / 'svc', project_path=proj_json, geom=geom, stop_after_begin=1, stop_event=stop1)
            r1 = Runner(
                db, root / 'ep.json', proj_json, out_oas,
                workers=2, retries=0, timeout=10, transport=svc, stop=stop1,
                compress_output=True, result_options={'optimize_drawing': True, 'compact': True},
                save_final_map=True,
            )
            r1.shard_limit = 4
            with self.assertRaises(InterruptedError):
                r1.run()
            self.assertFalse(out_oas.exists())
            meta_mid = read_task_metadata(db)
            self.assertEqual(meta_mid.get('state'), 'paused')
            self.assertEqual(len(meta_mid.get('sealed_segments') or []), 1)

            # Resume run 2 with same GUI settings (compress_output=True, result_options=...) -> must complete cleanly!
            svc.stop_after_begin = 0
            r2 = Runner(
                db, root / 'ep.json', proj_json, out_oas,
                workers=2, retries=0, timeout=10, transport=svc,
                compress_output=True, result_options={'optimize_drawing': True, 'compact': True},
                save_final_map=True,
            )
            res = r2.run()
            self.assertEqual(res['state'], 'completed')
            self.assertTrue(res['no_layout_output'])
            self.assertEqual(res['output'], '')
            self.assertFalse(out_oas.exists())
            self.assertTrue(Path(res['yield_excel']).is_file())
            self.assertEqual(len(res['txt_maps']), 2)

            # Part B: 100% bypass_limits hit in no_layout_output mode -> zero backend calls, zero OAS, reports written!
            db_byp = proj_dir / 'RealDataAnalyse' / 'Tasks' / 'bypass100.sqlite'
            excel.import_files(
                [f['path'] for f in loaded['files']], db_byp, 2, 2, threading.Event(),
                profile=loaded['profile'], measurement=loaded['measurement'],
                project=str(proj_json), geometry=geom, skip_failed_measurements=True,
            )
            svc_byp = FakeYieldService(root / 'svc2', project_path=proj_json, geom=geom)
            out_byp = proj_dir / 'RealDataAnalyse' / 'Output' / 'byp100.oas'
            res_byp = Runner(
                db_byp, root / 'ep.json', proj_json, out_byp,
                workers=2, retries=0, timeout=10, transport=svc_byp,
                bypass_limits=(100.0, 100.0, 5.0), save_final_map=True,
            ).run()
            self.assertEqual(res_byp['state'], 'completed')
            self.assertTrue(res_byp['no_layout_output'])
            self.assertEqual(svc_byp.submitted_cells, [])
            self.assertFalse(out_byp.exists())
            self.assertTrue(Path(res_byp['yield_excel']).is_file())

    def test_11_audit_regressions_p0_p1_p2(self):
        from RealDataAnalyse.live_map import PanelMapModel
        from openpyxl import Workbook

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir, proj_json, geom = _make_two_die_project(root)
            excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'

            # 1) P1 #4: .xlsx Partition tables with float 1.0/0.0 success flags + P1 #6 sentinel border coords!
            for q, (bx, by) in ((1, (20.0, 20.0)), (2, (-50.0, 20.0))):
                for chip, off in (('101', (0.0, 0.3806)), ('102', (0.0001, -1.0284))):
                    xlsx_p = excel_dir / f'Partition{q}' / chip / 'AllDieoffsetInfo.xlsx'
                    xlsx_p.parent.mkdir(parents=True, exist_ok=True)
                    wb = Workbook()
                    ws = wb.active
                    ws.append(['行', '列', '是否成功', '理论坐标X', '理论坐标Y', '实际坐标X', '实际坐标Y', '偏移X', '偏移Y', '旋转角度'])
                    # Border row with sentinel (-9999, -9999) and float 0.0
                    ws.append([0.0, 0.0, 0.0, -9999.0, -9999.0, -9999.0, -9999.0, 0.0, 0.0, 0.0])
                    # Active rows with float 1.0
                    for r in (1, 2):
                        for c in (1, 2):
                            tx = bx + c * 2.5 + off[0]
                            ty = by + (3 - r) * 3.5 + off[1]
                            ws.append([float(r), float(c), 1.0, tx, ty, tx + 0.002, ty - 0.001, 0.002, -0.001, 0.05])
                    wb.save(xlsx_p)
                    wb.close()

            # Add 4 machine TXT maps (Q1..Q4) into Excel/; only Q1 & Q2 are imported -> Q3 & Q4 maps must NOT be emitted (P2 #10)!
            for q in (1, 2, 3, 4):
                txt_p = excel_dir / f'P26C100100{q}.txt'
                txt_p.write_text(
                    'DEVICE:TEST\r\nLOT:P26C10010001\r\nWAFER:P26C10010001-A\r\nFNLOC:180\r\n'
                    'ROWCT:3\r\nCOLCT:3\r\nBCEQU:000\r\nREFPX:0\r\nREFPY:0\r\nDUTMS:MM\r\nXDIES:2.5\r\nYDIES:3.5\r\n'
                    'RowData:@@@ @@@ @@@\r\nRowData:@@@ 000 000\r\nRowData:@@@ 000 000\r\n',
                    encoding='utf-8',
                )

            loaded = projects.load_folder(proj_dir)
            self.assertEqual(loaded['measurement']['format'], quadrants.PARTITIONS_ONLY_FORMAT)
            db = Path(loaded['database'])
            out_oas = Path(loaded['output'])
            imp = excel.import_files(
                [f['path'] for f in loaded['files']], db, 2, 2, threading.Event(),
                profile=loaded['profile'], measurement=loaded['measurement'],
                project=str(proj_json), geometry=geom, skip_failed_measurements=True,
            )
            self.assertEqual(imp['packages'], 8)
            # P1 #6: sentinel border coords must NOT have caused false overlap shift warning!
            self.assertFalse(any('重叠' in w for w in imp.get('warnings', ())))

            # P1 #5: LiveMapModel ignores external theory_coords Excel when DB is no_layout_output!
            fake_tc = proj_dir / 'RealDataAnalyse' / 'Excel' / 'PKG_Coords.xlsx'
            wb_tc = Workbook()
            ws_tc = wb_tc.active
            ws_tc.append(['pkg_id', 'package_x_um', 'package_y_um', 'quadrant', 'row', 'col'])
            for idx_tc in range(20):
                ws_tc.append([f'T{idx_tc}', 500000.0 + idx_tc * 3000.0, 500000.0, 1, 0, idx_tc])
            wb_tc.save(fake_tc)
            wb_tc.close()
            model = PanelMapModel()
            try:
                model.sync(str(db), str(fake_tc), force=True)
                self.assertEqual(model.count, 8)
                self.assertEqual(model.unmeasured_count, 0)
            finally:
                model.close()

            # P2 #13: stale missing template path must NOT fail Runner when no_layout_output=True
            svc = FakeYieldService(root / 'svc', project_path=proj_json, geom=geom)
            runner = Runner(
                db, root / 'ep.json', proj_json, out_oas,
                workers=2, retries=0, timeout=10, transport=svc,
                template=str(proj_dir / 'RealDataAnalyse' / 'Template' / 'missing_stale.gds'),
                no_layout_output=True, save_final_map=False,
            )
            # P0 #1: _advance_join() must return None in no_layout_output mode
            self.assertIsNone(runner._advance_join([{'receipt': {'cells': 4}}]))

            # P0 #2: If export_panel_reports fails, Runner must raise, NOT mark completed, and retain cache!
            with patch('RealDataAnalyse.panel_reports.export_panel_reports', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    runner.run()
            self.assertNotEqual(read_task_metadata(db).get('state'), 'completed')
            batches_dir = proj_dir / 'RealDataAnalyse' / 'Cache' / 'Batches'
            self.assertTrue(any(batches_dir.rglob('*.oas')))

            # Retry now succeeds and emits ONLY Q1 & Q2 TXT maps (NOT uncomputed Q3/Q4, P2 #10)!
            res = Runner(
                db, root / 'ep.json', proj_json, out_oas,
                workers=2, retries=0, timeout=10, transport=svc,
                save_final_map=False,
            ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(len(res['txt_maps']), 2)
            self.assertEqual(sorted(Path(p).name for p in res['txt_maps']), ['P26C1001001.txt', 'P26C1001002.txt'])
            self.assertFalse(out_oas.exists())
            self.assertEqual(list(batches_dir.rglob('*.oas')), [])

            # P1 #3: LayerRunner failure cleans up Cache/LayerCells/<owner> in no_layout_output mode
            db2 = proj_dir / 'RealDataAnalyse' / 'Tasks' / 'layer_fail.sqlite'
            excel.import_files(
                [f['path'] for f in loaded['files']], db2, 2, 2, threading.Event(),
                profile=loaded['profile'], measurement=loaded['measurement'],
                project=str(proj_json), geometry=geom, skip_failed_measurements=True,
            )
            fake_layer = FakeLayerService(proj_json, geom)
            with patch('RealDataAnalyse.layer_runner.connect', return_value=(fake_layer, fake_layer.request('info')['result'], False)), \
                 patch('RealDataAnalyse.panel_reports.export_panel_reports', side_effect=OSError('report write failed')):
                lr = LayerRunner(db2, fake_layer.endpoint, proj_json, out_oas, workers=2, retries=0, timeout=10)
                with self.assertRaises(RuntimeError):
                    lr.run()
            layer_cache = proj_dir / 'RealDataAnalyse' / 'Cache' / 'LayerCells'
            if layer_cache.exists():
                self.assertEqual(list(layer_cache.rglob('*.oas')), [])

            # P1 #7: Symlink escaping project inside Partition* must raise ValueError (not silently ignored!)
            ext_dir = root / 'outside_part'
            (ext_dir / '101').mkdir(parents=True)
            _write_partition_csv(ext_dir / '101' / 'AllDieoffsetInfo.csv', [])
            sym_proj, _pj2, _g2 = _make_two_die_project(root, name='SymProj')
            sym_excel = sym_proj / 'RealDataAnalyse' / 'Excel'
            sym_excel.mkdir(parents=True, exist_ok=True)
            _populate_partitions_only(sym_excel, qs=(1,))
            try:
                (sym_excel / 'Partition2').symlink_to(ext_dir, target_is_directory=True)
            except OSError:
                pass
            else:
                with self.assertRaisesRegex(ValueError, '所选项目'):
                    quadrants.discover_partitions_only(sym_proj, sym_proj / 'RealDataAnalyse')


if __name__ == '__main__':
    unittest.main()
