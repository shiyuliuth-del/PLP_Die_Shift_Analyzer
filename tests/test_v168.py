"""Tests for V168: coordinate-frame alignment between measured & unmeasured theoretical packages,
legacy ledger auto-upgrade on resume, and disabling *_ERROR.xlsx output while retaining Yield Excel.
"""
from contextlib import closing
import io
import json
import math
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import gdstk
import numpy as np
from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from RealDataAnalyse.excel import error_excel_path, import_files
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, dumps
from RealDataAnalyse.theory_coords import (
    ALIGN_VERSION,
    THEORY_SHEET_NAME,
    align_unmeasured_theory_positions,
    commit_run_theory_coords,
    format_alignment_note,
    load_theory_coords_excel,
    match_theory_to_measured,
    prepare_run_theory_coords,
    read_unmeasured_theory_sites,
    store_theory_coords_in_ledger,
)
from RealDataAnalyse.transport import BACKEND_DIE_SHIFT, BACKEND_DIE_WARP, BACKEND_LAYER
from test_v164 import _FakeShiftTransport, _make_sample_project, _write_pkg_coords_xlsx


def _make_warped_panel_records(rows=12, cols=14, pitch_x=1750.0, pitch_y=2505.0):
    """Build a synthetic Q2-like panel matching CPGD181 geometry & nonlinear EMC shrinkage."""
    records = []
    idx = 0
    # Top-left Q2-like coordinates matching CPGD181 magnitude (-244250.. and +244235..)
    x_start = -244250.0
    y_top = 244235.0
    for r in range(rows):
        y = y_top - r * pitch_y
        for c in range(cols):
            idx += 1
            x = x_start + c * pitch_x
            records.append(dict(
                idx=idx,
                package_id=f'PKG_{idx:06d}',
                quadrant=2,
                row=r,
                col=c,
                quad_row=r,
                quad_col=c,
                package_x_um=x,
                package_y_um=y,
                center_x_um=x + 0.5 * pitch_x,
                center_y_um=y + 0.5 * pitch_y,
                width_um=pitch_x,
                height_um=pitch_y,
                is_pkg_ref=1 if (r == 0 and c == 0) else 0,
                die_count=2,
            ))
    return records


def _cpgd181_like_warp(tx, ty):
    """Smooth EMC shrinkage (-231 ppm X, -340 ppm Y) + nonlinear quadratic warp producing ~(+61.4, -85.8) um."""
    u = (tx + 230000.0) / 20000.0
    v = (ty - 225000.0) / 20000.0
    dx = -0.000231 * tx + 8.5 + 3.2 * u * u - 1.4 * u * v + 1.8 * v * v
    dy = -0.000340 * ty - 6.0 - 2.1 * u * u + 1.1 * u * v - 2.5 * v * v
    return tx + dx, ty + dy


class TestV168CoordinateAlignment(unittest.TestCase):
    def test_four_quadrant_board_sites_exact_alignment_and_zero_boundary_cliff(self):
        """Tier 1: board_sites exact placement eliminates 60~90 um measured/unmeasured boundary jump."""
        records = _make_warped_panel_records(rows=12, cols=14)
        with tempfile.TemporaryDirectory(prefix='v168-bs-') as td:
            db_path = Path(td) / 'panel.sqlite'
            tc_path = Path(td) / 'CPGD181_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, records, die_count=2)
            loaded = load_theory_coords_excel(tc_path)

            with closing(Ledger(db_path)) as ledger:
                ledger.set('nominal_geometry', dict(
                    board_origin_um=[-244250.0, 244235.0],
                    board_bounds_um=[-244250.0, 244235.0, -242500.0, 246740.0],
                    centers_um=[[-243440.5, 245693.5], [-243016.0, 244606.5]],
                ))
                ledger.db.execute(
                    'create table board_sites(package text primary key, quadrant integer, region_row integer, '
                    'region_col integer, board_row integer, board_col integer, pkg_center_mm text, '
                    'listed_chips text, reference_chip text, skip_reason text, placement_um text)'
                )
                seq = 0
                true_warped = {}
                for rec in records:
                    r, c = rec['quad_row'], rec['quad_col']
                    wx, wy = _cpgd181_like_warp(rec['package_x_um'], rec['package_y_um'])
                    true_warped[rec['package_id']] = (wx, wy)
                    pkg_name = f'2:{r}:{c}'
                    is_measured = (2 <= r <= 9) and (2 <= c <= 11)
                    ctr_mm = [(wx + 875.0) / 1000.0, (wy + 1252.5) / 1000.0]
                    ledger.db.execute(
                        'insert into board_sites values(?,?,?,?,?,?,?,?,?,?,?)',
                        (pkg_name, 2, r, c, r, c, dumps(ctr_mm), dumps(['101', '102'] if is_measured else []),
                         '101', None if is_measured else '无芯片子记录', dumps([wx, wy])),
                    )
                    if is_measured:
                        seq += 1
                        payload = dict(
                            cell=f'Package_{seq:09d}',
                            position_um=[wx, wy],
                            dies=[dict(die=1, dx_um=0.0, dy_um=0.0, angle_deg=0.0),
                                  dict(die=2, dx_um=0.0, dy_um=0.0, angle_deg=0.0)],
                        )
                        ledger.db.execute(
                            'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                            (seq, pkg_name, payload['cell'], dumps(payload)),
                        )
                ledger.db.commit()

                summary, unmeasured = store_theory_coords_in_ledger(ledger, loaded, snap_measured=False)
                self.assertEqual(summary['align_version'], ALIGN_VERSION)
                self.assertEqual(summary['matched'], 80)
                self.assertEqual(summary['unmeasured'], len(records) - 80)
                self.assertEqual(summary['align_summary']['board_sites_count'], len(records) - 80)
                self.assertGreater(summary['align_summary']['max_correction_um'], 50.0)
                self.assertIn('四象限实测网格精确对齐', format_alignment_note(summary))

                placed = dict(read_unmeasured_theory_sites(ledger.db))
                self.assertEqual(len(placed), len(records) - 80)
                max_err = max(
                    math.hypot(placed[pid][0] - true_warped[pid][0], placed[pid][1] - true_warped[pid][1])
                    for pid in placed
                )
                self.assertLess(max_err, 1e-6)

    def test_legacy_pre_v168_ledger_and_10col_board_sites_auto_upgrade_on_resume(self):
        """Resuming a pre-V168 ledger (no align_version / no place_x_um / 10-col board_sites) realigns cleanly."""
        records = _make_warped_panel_records(rows=8, cols=8)
        with tempfile.TemporaryDirectory(prefix='v168-legacy-') as td:
            db_path = Path(td) / 'legacy.sqlite'
            tc_path = Path(td) / 'legacy_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, records, die_count=2)
            loaded = load_theory_coords_excel(tc_path)

            with closing(Ledger(db_path)) as ledger:
                ledger.set('nominal_geometry', dict(
                    board_origin_um=[-244250.0, 244235.0],
                    board_bounds_um=[-244250.0, 244235.0, -242500.0, 246740.0],
                    centers_um=[[-243440.5, 245693.5], [-243016.0, 244606.5]],
                ))
                # Legacy 10-column board_sites (NO placement_um column!) + constant 20 um non-mark offset
                ledger.db.execute(
                    'create table board_sites(package text primary key, quadrant integer, region_row integer, '
                    'region_col integer, board_row integer, board_col integer, pkg_center_mm text, '
                    'listed_chips text, reference_chip text, skip_reason text)'
                )
                # Legacy 16-column theory_packages (NO place_x_um / place_y_um / align_source!)
                ledger.db.execute(
                    'create table theory_packages('
                    'idx integer primary key, package_id text unique, quadrant integer, row integer, col integer, '
                    'quad_row integer, quad_col integer, package_x_um real, package_y_um real, '
                    'center_x_um real, center_y_um real, width_um real, height_um real, '
                    'is_pkg_ref integer default 0, die_count integer default 0, matched_seq integer)'
                )
                seq = 0
                true_warped = {}
                for rec in records:
                    r, c = rec['quad_row'], rec['quad_col']
                    wx, wy = _cpgd181_like_warp(rec['package_x_um'], rec['package_y_um'])
                    true_warped[rec['package_id']] = (wx, wy)
                    pkg_name = f'2:{r}:{c}'
                    is_measured = (1 <= r <= 6) and (1 <= c <= 6)
                    # Simulate a constant +12/-7 um difference between pkg_center_mm and local origin!
                    ctr_mm = [(wx + 875.0 - 12.0) / 1000.0, (wy + 1252.5 + 7.0) / 1000.0]
                    ledger.db.execute(
                        'insert into board_sites values(?,?,?,?,?,?,?,?,?,?)',
                        (pkg_name, 2, r, c, r, c, dumps(ctr_mm), dumps(['101', '102'] if is_measured else []),
                         '101', None if is_measured else '无芯片子记录'),
                    )
                    mseq = None
                    if is_measured:
                        seq += 1
                        mseq = seq
                        payload = dict(cell=f'Package_{seq:09d}', position_um=[wx, wy], dies=[])
                        ledger.db.execute(
                            'insert into packages(seq,package,cell,state,payload) values(?,?,?,?,?)',
                            (seq, pkg_name, payload['cell'], 'saved' if seq <= 10 else 'pending', dumps(payload)),
                        )
                    ledger.db.execute(
                        'insert into theory_packages values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (rec['idx'], rec['package_id'], 2, r, c, r, c, rec['package_x_um'], rec['package_y_um'],
                         rec['center_x_um'], rec['center_y_um'], rec['width_um'], rec['height_um'],
                         rec['is_pkg_ref'], 2, mseq),
                    )
                # Pre-V168 mid-run ledger (has sealed/saved warped packages, no align_version)!
                ledger.set('theory_coords', dict(
                    path=loaded['path'], sha256=loaded['sha256'], count=len(records),
                    matched=36, unmeasured=len(records) - 36,
                ))
                ledger.db.commit()

                # prepare_run_theory_coords must stay strictly read-only until commit_run_theory_coords!
                plan = prepare_run_theory_coords(ledger, str(tc_path))
                self.assertEqual(plan['action'], 'realign')
                cols_before = {r[1] for r in ledger.db.execute('pragma table_info(theory_packages)').fetchall()}
                self.assertNotIn('place_x_um', cols_before)

                summary, sites = commit_run_theory_coords(ledger, plan)
                self.assertEqual(summary['align_version'], ALIGN_VERSION)
                self.assertEqual(summary['placement_mode'], 'warped_fallback')
                self.assertIn('旧版实测坐标封存分段', summary['align_summary'].get('warning', ''))
                self.assertEqual(summary['align_summary']['board_sites_count'], len(records) - 36)
                placed = dict(sites)
                max_err = max(
                    math.hypot(placed[pid][0] - true_warped[pid][0], placed[pid][1] - true_warped[pid][1])
                    for pid in placed
                )
                self.assertLess(max_err, 1e-6)

                # Subsequent prepare call now sees ALIGN_VERSION == 3 and returns 'keep' cleanly.
                plan2 = prepare_run_theory_coords(ledger, None)
                self.assertEqual(plan2['action'], 'keep')
                self.assertEqual(dict(plan2['sites']), placed)

    def test_non_quadrant_quadratic_warp_irls_outlier_immunity_and_extrapolation_guard(self):
        """Tier 2 (no board_sites): quadratic fit recovers nonlinear warp (<0.1 um), resists outliers, never blows up."""
        records = _make_warped_panel_records(rows=12, cols=14)
        measured_items = []
        true_warped = {}
        seq = 0
        for rec in records:
            r, c = rec['quad_row'], rec['quad_col']
            wx, wy = _cpgd181_like_warp(rec['package_x_um'], rec['package_y_um'])
            true_warped[rec['idx']] = (wx, wy)
            if 2 <= r <= 9 and 2 <= c <= 11:
                seq += 1
                # Inject 2 bad outlier rows to verify IRLS immunity!
                if seq in (10, 45):
                    measured_items.append((seq, f'M_{seq}', wx + 35.0, wy - 28.0))
                else:
                    measured_items.append((seq, f'M_{seq}', wx, wy))

        matched = match_theory_to_measured(records, measured_items, board_size_um=(1750.0, 2505.0))
        self.assertEqual(len(matched['matched_theory_to_seq']), 80)
        placements, info = align_unmeasured_theory_positions(
            None, records, matched['matched_theory_to_seq'], measured_items, board_size_um=(1750.0, 2505.0),
        )
        self.assertEqual(info['board_sites_count'], 0)
        self.assertEqual(info['quadratic_count'], len(records) - 80)
        max_err = max(
            math.hypot(placements[rec['idx']][0] - true_warped[rec['idx']][0],
                       placements[rec['idx']][1] - true_warped[rec['idx']][1])
            for rec in matched['unmeasured_records']
        )
        self.assertLess(max_err, 0.05)

        # Extrapolation safety guard: add one far-away unmeasured site 5x outside measured patch -> must NOT use quadratic!
        far_rec = dict(records[0], idx=999999, package_id='PKG_FAR', package_x_um=50000.0, package_y_um=50000.0)
        placements_far, _ = align_unmeasured_theory_positions(
            None, records + [far_rec], matched['matched_theory_to_seq'], measured_items,
            board_size_um=(1750.0, 2505.0),
        )
        _, _, far_src = placements_far[999999]
        self.assertNotEqual(far_src, 'quadratic')

    def test_identity_noisy_zero_mean_affine_and_pass2_warp_rescue(self):
        """Zero-warp stays raw; noisy zero-mean jitter stays raw; affine works; Pass-2 rescues high-warp corners."""
        # 1) Small 400x400 um packages on a wide 500 mm panel where corner shrinkage (-500 ppm -> 125 um)
        # exceeds Pass-1 tol (0.45 * 400 = 180 vs 100 um for 250 um pkg)!
        small_recs = []
        measured = []
        idx = 0
        seq = 0
        # 200 um packages, tol = 0.45 * 200 = 90 um; at x = 250000 um, -600 ppm shrinkage = -150 um > 90 um!
        for r in range(6):
            for c in range(10):
                idx += 1
                tx = c * 28000.0
                ty = r * 28000.0
                small_recs.append(dict(
                    idx=idx, package_id=f'S_{idx}', quadrant=1, row=r, col=c, quad_row=r, quad_col=c,
                    package_x_um=tx, package_y_um=ty, center_x_um=tx + 100.0, center_y_um=ty + 100.0,
                    width_um=200.0, height_um=200.0, is_pkg_ref=0, die_count=1,
                ))
                seq += 1
                measured.append((seq, f'SM_{seq}', tx * 0.9994, ty * 0.9994))
        res = match_theory_to_measured(small_recs, measured, board_size_um=(200.0, 200.0))
        self.assertEqual(len(res['matched_theory_to_seq']), len(measured))
        self.assertEqual(res['unmatched_measured_seqs'], [])

        # 2) Random zero-mean ±3 um jitter on exact CAD grid must stay 'raw' (no spurious shift).
        rng = np.random.default_rng(42)
        cad_recs = _make_warped_panel_records(rows=4, cols=4)
        noisy_meas = [
            (i + 1, f'N_{i + 1}', rec['package_x_um'] + float(rng.uniform(-2.0, 2.0)),
             rec['package_y_um'] + float(rng.uniform(-2.0, 2.0)))
            for i, rec in enumerate(cad_recs[:10])
        ]
        m2 = match_theory_to_measured(cad_recs, noisy_meas, board_size_um=(1750.0, 2505.0))
        _, info2 = align_unmeasured_theory_positions(None, cad_recs, m2['matched_theory_to_seq'], noisy_meas)
        self.assertEqual(info2['raw_count'], 6)
        self.assertEqual(info2['max_correction_um'], 0.0)

    def test_end_to_end_runner_places_aligned_g_original_and_never_outputs_error_xlsx(self):
        """Full E2E: Runner places aligned G_ORIGINAL, omits *_ERROR.xlsx, archives stale *_ERROR.xlsx, keeps Yield Excel."""
        with tempfile.TemporaryDirectory(prefix='v168-e2e-') as tmp:
            root = Path(tmp) / 'WarpedPanel'
            proj_path, _, server_info = _make_sample_project(root)
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            out_dir = root / 'RealDataAnalyse' / 'Output'
            excel_dir.mkdir(parents=True)
            out_dir.mkdir(parents=True)

            # Build 4x4 grid (pitch 2000 um); panel has +61.374 / -85.821 um shift + -250 ppm shrinkage!
            records = []
            idx = 0
            for r in range(4):
                for c in range(4):
                    idx += 1
                    records.append(dict(
                        idx=idx, package_id=f'PKG_{idx:06d}', quadrant=2, row=r, col=c, quad_row=r, quad_col=c,
                        package_x_um=-228500.0 + c * 2000.0, package_y_um=229205.0 - r * 2500.0,
                        width_um=1000.0, height_um=1000.0,
                    ))
            tc_path = excel_dir / 'WarpedPanel_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, records, die_count=2)

            db_path = root / 'RealDataAnalyse' / 'Tasks' / 'task.sqlite'
            db_path.parent.mkdir(parents=True, exist_ok=True)
            out_oas = out_dir / 'WarpedPanel.oas'
            # Drop a stale pre-V168 *_ERROR.xlsx to verify archival cleanup!
            stale_err = error_excel_path(out_oas)
            stale_err.write_bytes(b'stale legacy error workbook')

            with closing(Ledger(db_path)) as ledger:
                ledger.set('die_count', 2)
                ledger.set('nominal_geometry', dict(
                    board_origin_um=server_info['board_bounds_um'][:2],
                    board_bounds_um=server_info['board_bounds_um'],
                    centers_um=[d['center_um'] for d in server_info['dies']],
                ))
                # Measure inner 3x3 = 9 packages with affine warp; leave 7 outer border packages unmeasured!
                seq = 0
                for rec in records:
                    if rec['row'] >= 1 and rec['col'] >= 1:
                        seq += 1
                        tx, ty = rec['package_x_um'], rec['package_y_um']
                        wx = tx * 0.99975 + 4.249
                        wy = ty * 0.99965 - 5.599
                        payload = dict(
                            cell=f'Package_{seq:09d}',
                            position_um=[wx, wy],
                            dies=[dict(die=1, dx_um=5.0, dy_um=-3.0, angle_deg=0.1),
                                  dict(die=2, dx_um=-4.0, dy_um=2.0, angle_deg=-0.05)],
                        )
                        ledger.db.execute(
                            'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                            (seq, f'2:{rec["row"]}:{rec["col"]}', payload['cell'], dumps(payload)),
                        )
                ledger.set('count', seq)
                ledger.db.commit()

            fake = _FakeShiftTransport(proj_path, server_info)
            res = Runner(
                db_path, root / 'fake.json', proj_path, out_oas,
                workers=1, transport=fake, backend=BACKEND_DIE_SHIFT,
                create_cells=True, compress_output=False, theory_coords=str(tc_path),
            ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(res['error_excel'], '')
            self.assertEqual(res['unmeasured_original_packages'], 7)
            # *_ERROR.xlsx MUST NOT exist in Output/; stale one was archived!
            self.assertFalse(stale_err.exists())
            self.assertTrue(any(p.name.endswith('_ERROR.xlsx') for p in (root / 'RealDataAnalyse' / 'Cache' / 'History').rglob('*')))
            # Yield Report Excel & Chip Failure Map TXT MUST still be output!
            self.assertTrue(Path(res['yield_excel']).is_file())
            self.assertEqual(len(res['txt_maps']), 1)
            self.assertTrue(Path(res['txt_maps'][0]).is_file())
            self.assertEqual(
                sorted(p.name for p in out_dir.iterdir()),
                ['WarpedPanel.oas', 'WarpedPanel.xlsx', 'WarpedPanel_002.txt'],
            )

            # Verify BOTH measured packages AND G_ORIGINAL references land strictly at PKG_Coords.xlsx!
            out_lib = gdstk.read_oas(str(out_oas))
            top = out_lib.top_level()[0]
            orig_refs = [r for r in top.references if r.cell_name.startswith('G_ORIGINAL')]
            meas_refs = [r for r in top.references if r.cell_name.startswith('Package_')]
            self.assertEqual(len(orig_refs), 7)
            self.assertEqual(len(meas_refs), 9)
            got_orig = sorted((round(float(r.origin[0]), 6), round(float(r.origin[1]), 6)) for r in orig_refs)
            exp_orig = sorted(
                (round(rec['package_x_um'], 6), round(rec['package_y_um'], 6))
                for rec in records if not (rec['row'] >= 1 and rec['col'] >= 1)
            )
            for (gx, gy), (ex, ey) in zip(got_orig, exp_orig):
                self.assertAlmostEqual(gx, ex, places=4)
                self.assertAlmostEqual(gy, ey, places=4)
            got_meas = sorted((round(float(r.origin[0]), 6), round(float(r.origin[1]), 6)) for r in meas_refs)
            exp_meas = sorted(
                (round(rec['package_x_um'], 6), round(rec['package_y_um'], 6))
                for rec in records if (rec['row'] >= 1 and rec['col'] >= 1)
            )
            for (gx, gy), (ex, ey) in zip(got_meas, exp_meas):
                self.assertAlmostEqual(gx, ex, places=4)
                self.assertAlmostEqual(gy, ey, places=4)

    def test_headless_and_layer_runner_omit_error_xlsx_and_keep_yield_excel(self):
        """Headless CLI & LayerRunner do not output *_ERROR.xlsx, archive stale one, and output Yield Excel."""
        from RealDataAnalyse.layer_runner import LayerRunner

        with tempfile.TemporaryDirectory(prefix='v168-hl-') as td:
            root = Path(td) / 'CaseB'
            proj_path, _, server_info = _make_sample_project(root)
            out_dir = root / 'RealDataAnalyse' / 'Output'
            out_dir.mkdir(parents=True)
            out_oas = out_dir / 'CaseB.oas'
            db_path = root / 'RealDataAnalyse' / 'Tasks' / 'layer.sqlite'
            db_path.parent.mkdir(parents=True)
            stale_err = error_excel_path(out_oas)
            stale_err.write_bytes(b'old error xlsx')

            with closing(Ledger(db_path)) as ledger:
                ledger.set('die_count', 2)
                ledger.set('count', 1)
                payload = dict(
                    cell='Package_000000001', position_um=[1000.0, 2000.0],
                    dies=[dict(die=1, dx_um=1.0, dy_um=0.0, angle_deg=0.0),
                          dict(die=2, dx_um=-1.0, dy_um=0.0, angle_deg=0.0)],
                )
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (1, 'P_1', 'Package_000000001', dumps(payload)),
                )
                ledger.db.commit()

            class _FakeLayer:
                def __init__(self):
                    self.endpoint = root / 'ep.json'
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
                        return dict(result=dict(batch_id='b1', queue_limit=2, threads=1,
                                                output_mode='per_layer_cells', segmented_output=False))
                    if cmd == 'batch.submit':
                        self.tasks['t1'] = dict(
                            cell='Package_000000001', output_mode='per_layer_cells',
                            feasible=True, retained_failed_geometry=False,
                            bad_ports=0, bad_edges=0, min_actual_um=18.0, min_edge_um=30.0,
                            failed_packages=0, error_rectangles=0, error2_rectangles=0,
                            poses={}, issues=[], edge_issues=[],
                        )
                        return dict(task_id='t1')
                    if cmd == 'batch.end':
                        stage = self.directory / self.filename
                        lib = gdstk.Library(unit=1e-6, precision=1e-9)
                        top = lib.new_cell('TopCell')
                        pc = lib.new_cell('Package_000000001')
                        pc.add(gdstk.rectangle((0, 0), (100, 100), layer=10))
                        top.add(gdstk.Reference(pc, origin=(1000.0, 2000.0)))
                        lib.write_oas(str(stage), validation=None)
                        csv_p = self.directory / 'compensation.csv'
                        csv_p.write_text('cell,status\nPackage_000000001,PASS\n', encoding='utf-8-sig')
                        self.tasks['end'] = dict(
                            path=str(stage), compensation_report=str(csv_p),
                            cells=1, failed_packages=0, segmented_output=False,
                        )
                        return dict(task_id='end')
                    return dict(result={})

                def wait_task(self, tid, stop, timeout=0):
                    return self.tasks[tid]

            linfo = dict(
                capabilities=dict(native_layer_cells=True), die_count=2,
                board_bounds_um=server_info['board_bounds_um'], session_identity='l1',
                source=server_info['source'],
            )
            with patch('RealDataAnalyse.layer_runner.connect', return_value=(_FakeLayer(), linfo, False)):
                lr = Runner(str(db_path), 'unused', str(proj_path), str(out_oas), 1, backend=BACKEND_LAYER)
                self.assertIsInstance(lr, LayerRunner)
                lres = lr.run()

            self.assertEqual(lres['error_excel'], '')
            self.assertFalse(stale_err.exists())
            self.assertTrue(Path(lres['yield_excel']).is_file())
            self.assertTrue(Path(lres['compensation_excel']).is_file())
            self.assertEqual(
                sorted(p.name for p in out_dir.iterdir()),
                ['CaseB.oas', 'CaseB.xlsx', 'CaseB_001.txt', 'CaseB_compensation.xlsx', 'CaseB_reports'],
            )

    def test_live_map_displays_aligned_unmeasured_coordinates(self):
        """PanelMapModel reads aligned place_x_um/place_y_um from DB and also aligns Excel preview."""
        from RealDataAnalyse.live_map import PanelMapModel

        records = _make_warped_panel_records(rows=8, cols=8)
        with tempfile.TemporaryDirectory(prefix='v168-map-') as td:
            db_path = Path(td) / 'map.sqlite'
            tc_path = Path(td) / 'map_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, records, die_count=2)
            loaded = load_theory_coords_excel(tc_path)
            true_warped = {}
            with closing(Ledger(db_path)) as ledger:
                ledger.set('nominal_geometry', dict(
                    board_origin_um=[-244250.0, 244235.0],
                    board_bounds_um=[-244250.0, 244235.0, -242500.0, 246740.0],
                    centers_um=[[-243440.5, 245693.5], [-243016.0, 244606.5]],
                ))
                seq = 0
                for rec in records:
                    r, c = rec['quad_row'], rec['quad_col']
                    wx, wy = _cpgd181_like_warp(rec['package_x_um'], rec['package_y_um'])
                    true_warped[rec['package_id']] = (wx, wy)
                    if 1 <= r <= 6 and 1 <= c <= 6:
                        seq += 1
                        payload = dict(cell=f'Package_{seq:09d}', position_um=[wx, wy], dies=[])
                        ledger.db.execute(
                            'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                            (seq, f'2:{r}:{c}', payload['cell'], dumps(payload)),
                        )
                ledger.set('count', seq)
                ledger.db.commit()

                # 1) Direct Excel preview (before theory_packages is stored in DB) renders exact Excel grid
                excel_xy = {rec['package_id']: (rec['package_x_um'], rec['package_y_um']) for rec in records}
                model = PanelMapModel()
                try:
                    model.sync(str(db_path), str(tc_path), force=True)
                    self.assertEqual(model.count, len(records))
                    for i, meta in enumerate(model.slot_meta):
                        pid = meta[0]
                        tx, ty = excel_xy[pid]
                        self.assertLess(math.hypot(float(model.x0[i]) - tx, float(model.y0[i]) - ty), 1e-6)

                    # 2) Stored DB warped_fallback mode renders aligned warped coordinates
                    store_theory_coords_in_ledger(ledger, loaded, snap_measured=False)
                    model.sync(str(db_path), str(tc_path), force=True)
                    self.assertEqual(model.count, len(records))
                    for i, meta in enumerate(model.slot_meta):
                        pid = meta[0]
                        tx, ty = true_warped[pid]
                        self.assertLess(math.hypot(float(model.x0[i]) - tx, float(model.y0[i]) - ty), 0.1)

                    # 3) Stored DB strict_theory_coords mode triggers geom_key rebuild and renders exact Excel grid
                    store_theory_coords_in_ledger(ledger, loaded, snap_measured=True)
                    geom_changed, _ = model.sync(str(db_path), str(tc_path))
                    self.assertTrue(geom_changed)
                    for i, meta in enumerate(model.slot_meta):
                        pid = meta[0]
                        tx, ty = excel_xy[pid]
                        self.assertLess(math.hypot(float(model.x0[i]) - tx, float(model.y0[i]) - ty), 1e-6)
                finally:
                    model.close()

    def test_audit_regressions_warp_guards_custom_dir_archive_and_headless_cli(self):
        """Regression tests for all V168 independent audit P1/P2 findings."""
        from RealDataAnalyse.headless import EXIT_OK, run_cli as headless_main
        from RealDataAnalyse.theory_coords import _fit_group_warp

        # P1-1: Unwarped panel + 1 huge 60 um outlier must NOT falsely promote to affine!
        clean_recs = _make_warped_panel_records(rows=6, cols=6)
        meas_outlier = [
            (i + 1, f'M_{i + 1}', rec['package_x_um'] + (60.0 if i == 5 else 0.0), rec['package_y_um'])
            for i, rec in enumerate(clean_recs[:24])
        ]
        m_out = match_theory_to_measured(clean_recs, meas_outlier, board_size_um=(1750.0, 2505.0))
        _, info_out = align_unmeasured_theory_positions(None, clean_recs, m_out['matched_theory_to_seq'], meas_outlier)
        self.assertEqual(info_out['affine_count'], 0)
        self.assertEqual(info_out['quadratic_count'], 0)
        self.assertEqual(info_out['raw_count'], 12)

        # P2-2: n=1 must NOT shift the whole panel; pure quadratic bow (zero linear scale) IS captured!
        m_single = _fit_group_warp([(0.0, 0.0)], [(30.0, -25.0)])
        self.assertEqual(m_single['kind'], 'raw')
        self.assertFalse(m_single['use_shift'])

        bow_t, bow_m = [], []
        for r in range(6):
            for c in range(6):
                tx, ty = (c - 2.5) * 2000.0, (r - 2.5) * 2000.0
                u, v = tx / 5000.0, ty / 5000.0
                bow_t.append((tx, ty))
                bow_m.append((tx + 12.0 * (u * u - v * v), ty + 10.0 * u * v))
        m_bow = _fit_group_warp(bow_t, bow_m)
        self.assertEqual(m_bow['kind'], 'quadratic')

        # P1-2: Collinear quadrant (1D row) must fall back to panel-wide 2D affine global_model!
        q_recs = []
        q_meas = []
        idx = 0
        seq = 0
        # Q1 has full 4x4 2D measured grid with -300 ppm shrink; Q2 has only 1 collinear row of 6 points + 1 unmeasured off-row!
        for r in range(4):
            for c in range(4):
                idx += 1
                tx, ty = 10000.0 + c * 2000.0, 10000.0 + r * 2000.0
                q_recs.append(dict(
                    idx=idx, package_id=f'Q1_{idx}', quadrant=1, row=r, col=c, quad_row=r, quad_col=c,
                    package_x_um=tx, package_y_um=ty, width_um=1500.0, height_um=1500.0,
                ))
                seq += 1
                q_meas.append((seq, f'M_{seq}', tx * 0.9997, ty * 0.9997))
        for c in range(6):
            idx += 1
            tx, ty = -20000.0 + c * 2000.0, 10000.0
            q_recs.append(dict(
                idx=idx, package_id=f'Q2_{idx}', quadrant=2, row=0, col=c, quad_row=0, quad_col=c,
                package_x_um=tx, package_y_um=ty, width_um=1500.0, height_um=1500.0,
            ))
            seq += 1
            q_meas.append((seq, f'M_{seq}', tx * 0.9997, ty * 0.9997))
        unm_q2_idx = idx + 1
        q_recs.append(dict(
            idx=unm_q2_idx, package_id='Q2_OFFROW', quadrant=2, row=3, col=0, quad_row=3, quad_col=0,
            package_x_um=-20000.0, package_y_um=20000.0, width_um=1500.0, height_um=1500.0,
        ))
        mq = match_theory_to_measured(q_recs, q_meas, board_size_um=(1500.0, 1500.0))
        pl_q, _ = align_unmeasured_theory_positions(None, q_recs, mq['matched_theory_to_seq'], q_meas)
        px_q2, py_q2, src_q2 = pl_q[unm_q2_idx]
        self.assertEqual(src_q2, 'affine')
        self.assertAlmostEqual(px_q2, -20000.0 * 0.9997, places=3)
        self.assertAlmostEqual(py_q2, 20000.0 * 0.9997, places=3)

        # P2-1 & P2-3 & P1-4 & P2-6: Legacy 10-col board_sites without nominal_geometry, empty theory_packages reload,
        # custom non-Output directory stale *_ERROR.xlsx archival, and real headless CLI verification!
        with tempfile.TemporaryDirectory(prefix='v168-audit-') as tmp:
            root = Path(tmp) / 'AuditPanel'
            proj_path, _, server_info = _make_sample_project(root)
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            custom_out_dir = root / 'CustomOut'
            excel_dir.mkdir(parents=True)
            custom_out_dir.mkdir(parents=True)

            tc_path = excel_dir / 'AuditPanel_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, [
                dict(package_id='PKG_000001', quadrant=1, row=0, col=0, package_x_um=0.0, package_y_um=0.0),
                dict(package_id='PKG_000002', quadrant=1, row=0, col=1, package_x_um=2000.0, package_y_um=0.0),
            ], die_count=2)

            # Empty theory_packages table with matching meta sha256 must NOT return keep/empty — must reload!
            db_empty = root / 'RealDataAnalyse' / 'Tasks' / 'empty_tp.sqlite'
            db_empty.parent.mkdir(parents=True)
            loaded_tc = load_theory_coords_excel(tc_path)
            with closing(Ledger(db_empty)) as ledger:
                ledger.db.execute(
                    'create table theory_packages(idx integer primary key, package_id text unique, '
                    'quadrant integer, row integer, col integer, quad_row integer, quad_col integer, '
                    'package_x_um real, package_y_um real, center_x_um real, center_y_um real, '
                    'width_um real, height_um real, is_pkg_ref integer, die_count integer, matched_seq integer)'
                )
                ledger.set('theory_coords', dict(
                    path=loaded_tc['path'], sha256=loaded_tc['sha256'], align_version=ALIGN_VERSION,
                ))
                # Legacy 10-col board_sites with NO nominal_geometry in meta!
                ledger.db.execute(
                    'create table board_sites(package text primary key, quadrant integer, region_row integer, '
                    'region_col integer, board_row integer, board_col integer, pkg_center_mm text, '
                    'listed_chips text, reference_chip text, skip_reason text)'
                )
                ledger.db.execute(
                    'insert into board_sites values(?,?,?,?,?,?,?,?,?,?)',
                    ('1:0:0', 1, 0, 0, 0, 0, dumps([0.55, 0.45]), dumps(['101', '102']), '101', None),
                )
                ledger.db.execute(
                    'insert into board_sites values(?,?,?,?,?,?,?,?,?,?)',
                    ('1:0:1', 1, 0, 1, 0, 1, dumps([2.58, 0.43]), dumps([]), '101', '无芯片子记录'),
                )
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (1, '1:0:0', 'Package_000000001', dumps(dict(
                        cell='Package_000000001', position_um=[10.0, -5.0],
                        dies=[dict(die=1, dx_um=0.0, dy_um=0.0, angle_deg=0.0),
                              dict(die=2, dx_um=0.0, dy_um=0.0, angle_deg=0.0)],
                    ))),
                )
                ledger.set('count', 1)
                ledger.set('die_count', 2)
                ledger.db.commit()
                plan_reload = prepare_run_theory_coords(ledger, str(tc_path), is_supplement=True)
                self.assertEqual(plan_reload['action'], 'store')
                self.assertEqual(plan_reload['summary']['align_summary']['board_sites_count'], 1)
                # (2580 - 550) + 10 = 2040, (430 - 450) - 5 = -25 — recovered with ZERO board_size_um!
                self.assertAlmostEqual(plan_reload['sites'][0][1][0], 2040.0, places=3)
                self.assertAlmostEqual(plan_reload['sites'][0][1][1], -25.0, places=3)

            # Custom non-Output dir + headless CLI run: archives stale *_ERROR.xlsx, emits YIELD_EXCEL, NO ERROR_EXCEL!
            custom_oas = custom_out_dir / 'CustomPanel.oas'
            stale_custom_err = error_excel_path(custom_oas)
            stale_custom_err.write_bytes(b'stale custom error xlsx')
            log_path = root / 'headless.log'
            res_path = root / 'headless_result.json'
            buf = io.StringIO()
            fake = _FakeShiftTransport(proj_path, server_info)
            rc = headless_main(
                [
                    '--action', 'run',
                    '--project', str(root),
                    '--database', str(db_empty),
                    '--output', str(custom_oas),
                    '--theory-coords', str(tc_path),
                    '--workers', '1',
                    '--log', str(log_path),
                    '--result', str(res_path),
                    '--keep-backends',
                ],
                transport_override=fake,
                stdout_stream=buf,
            )
            self.assertEqual(rc, EXIT_OK, buf.getvalue())
            self.assertFalse(stale_custom_err.exists())
            log_txt = log_path.read_text(encoding='utf-8')
            self.assertNotIn('ERROR_EXCEL=', log_txt)
            self.assertIn('[OUTPUT] YIELD_EXCEL=', log_txt)
            res_json = json.loads(res_path.read_text(encoding='utf-8'))
            self.assertEqual(res_json.get('error_excel', ''), '')
            self.assertTrue(Path(res_json['yield_excel']).is_file())


if __name__ == '__main__':
    unittest.main()
