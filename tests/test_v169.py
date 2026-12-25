"""Tests for V169: strict default placement by MapSplitStudio PKG_Coords Excel for ALL measured & unmeasured packages."""
from contextlib import closing
import io
import json
import math
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import gdstk

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from RealDataAnalyse.excel import import_files
from RealDataAnalyse.layer_runner import LayerRunner
from RealDataAnalyse.live_map import PanelMapModel
from RealDataAnalyse.measurements import nominal_geometry
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, dumps
from RealDataAnalyse.theory_coords import (
    ALIGN_VERSION,
    PLACEMENT_MODE_STRICT,
    PLACEMENT_MODE_WARPED,
    clear_theory_coords_in_ledger,
    commit_run_theory_coords,
    format_alignment_note,
    load_theory_coords_excel,
    prepare_run_theory_coords,
    read_unmeasured_theory_sites,
    resolve_run_theory_coords,
    store_theory_coords_in_ledger,
)
from RealDataAnalyse.transport import BACKEND_DIE_SHIFT, BACKEND_LAYER
from test_v164 import _FakeShiftTransport, _make_sample_project, _write_pkg_coords_xlsx
from test_v168 import _cpgd181_like_warp, _make_warped_panel_records


class TestV169StrictTheoryExcelPlacement(unittest.TestCase):
    def test_strict_placement_zero_seam_error_and_preserves_local_dies_and_restore(self):
        """Strict mode snaps matched measured packages + places unmeasured sites at exact Excel coords,
        preserves local die shifts & measured_position_um, and restores cleanly when cleared or swapped."""
        records = _make_warped_panel_records(rows=6, cols=6, pitch_x=1750.0, pitch_y=2505.0)
        with tempfile.TemporaryDirectory(prefix='v169-strict-') as td:
            db_path = Path(td) / 'panel.sqlite'
            tc_path = Path(td) / 'panel_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, records, die_count=2)
            loaded = load_theory_coords_excel(tc_path)

            orig_positions = {}
            orig_dies = {}
            with closing(Ledger(db_path)) as ledger:
                ledger.set('nominal_geometry', dict(
                    board_origin_um=[-244250.0, 244235.0],
                    board_bounds_um=[-244250.0, 244235.0, -242500.0, 246740.0],
                    centers_um=[[-243440.5, 245693.5], [-243016.0, 244606.5]],
                ))
                seq = 0
                for rec in records:
                    if 1 <= rec['row'] <= 4 and 1 <= rec['col'] <= 4:
                        seq += 1
                        wx, wy = _cpgd181_like_warp(rec['package_x_um'], rec['package_y_um'])
                        dies = [
                            dict(die=1, dx_um=round(0.3 * seq, 3), dy_um=round(-0.2 * seq, 3), angle_deg=0.05),
                            dict(die=2, dx_um=round(-0.15 * seq, 3), dy_um=round(0.25 * seq, 3), angle_deg=-0.03),
                        ]
                        orig_positions[seq] = [wx, wy]
                        orig_dies[seq] = dies
                        payload = dict(cell=f'Package_{seq:09d}', position_um=[wx, wy], dies=dies)
                        ledger.db.execute(
                            'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                            (seq, f'2:{rec["row"]}:{rec["col"]}', payload['cell'], dumps(payload)),
                        )
                # Also add 1 unmatched measured package far away to verify it stays untouched!
                seq += 1
                unmatched_seq = seq
                unmatched_pos = [123456.0, -98765.0]
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (unmatched_seq, 'OUTSIDE_1', f'Package_{seq:09d}',
                     dumps(dict(cell=f'Package_{seq:09d}', position_um=unmatched_pos, dies=[]))),
                )
                ledger.db.commit()

                summary, unmeasured = store_theory_coords_in_ledger(ledger, loaded)
                self.assertEqual(summary['align_version'], ALIGN_VERSION)
                self.assertEqual(summary['placement_mode'], PLACEMENT_MODE_STRICT)
                self.assertEqual(summary['matched'], 16)
                self.assertEqual(summary['unmeasured'], 20)
                self.assertEqual(summary['unmatched_measured'], 1)
                self.assertEqual(summary['align_summary']['mode'], PLACEMENT_MODE_STRICT)
                self.assertEqual(summary['align_summary']['snapped_measured_count'], 16)
                self.assertGreater(summary['align_summary']['max_measured_snap_um'], 50.0)
                self.assertIn('严格按理论坐标 Excel 摆放', format_alignment_note(summary))

                # Check every matched measured package: exact Excel origin, original saved, dies untouched!
                by_rc = {}
                for row_db in ledger.db.execute(
                    'select row, col, package_x_um, package_y_um, place_x_um, place_y_um, align_source, matched_seq '
                    'from theory_packages order by idx'
                ):
                    r, c, tx, ty, px, py, asrc, mseq = row_db
                    self.assertEqual(asrc, 'theory_excel')
                    self.assertAlmostEqual(px, tx, places=9)
                    self.assertAlmostEqual(py, ty, places=9)
                    if mseq is not None:
                        pl = json.loads(ledger.db.execute('select payload from packages where seq=?', (mseq,)).fetchone()[0])
                        self.assertAlmostEqual(pl['position_um'][0], tx, places=9)
                        self.assertAlmostEqual(pl['position_um'][1], ty, places=9)
                        self.assertEqual(pl['measured_position_um'], orig_positions[mseq])
                        self.assertEqual(pl['dies'], orig_dies[mseq])
                        by_rc[(r, c)] = tuple(pl['position_um'])
                    else:
                        by_rc[(r, c)] = (px, py)

                # Unmatched measured package remains untouched
                pl_u = json.loads(ledger.db.execute('select payload from packages where seq=?', (unmatched_seq,)).fetchone()[0])
                self.assertEqual(pl_u['position_um'], unmatched_pos)
                self.assertNotIn('measured_position_um', pl_u)

                # Check ALL adjacent horizontal & vertical seams (meas-meas, meas-unm, unm-unm) == 0.000000 um error!
                for r in range(6):
                    for c in range(6):
                        x, y = by_rc[(r, c)]
                        if (r, c + 1) in by_rc:
                            nx, ny = by_rc[(r, c + 1)]
                            self.assertAlmostEqual(nx - x, 1750.0, places=9)
                            self.assertAlmostEqual(ny - y, 0.0, places=9)
                        if (r + 1, c) in by_rc:
                            nx, ny = by_rc[(r + 1, c)]
                            self.assertAlmostEqual(nx - x, 0.0, places=9)
                            self.assertAlmostEqual(ny - y, -2505.0, places=9)

                # Clearing theory_coords restores exact original measured_position_um and removes metadata!
                clear_theory_coords_in_ledger(ledger, restore_measured=True)
                self.assertIsNone(ledger.get('theory_coords'))
                for s_i, orig_xy in orig_positions.items():
                    pl = json.loads(ledger.db.execute('select payload from packages where seq=?', (s_i,)).fetchone()[0])
                    self.assertEqual(pl['position_um'], orig_xy)
                    self.assertNotIn('measured_position_um', pl)
                    self.assertEqual(pl['dies'], orig_dies[s_i])

    def test_runner_e2e_zero_seam_oas_and_strips_measured_position_from_rpc(self):
        """E2E Runner: measured packages & G_ORIGINAL align with 0.000000 um polygon seam,
        and internal measured_position_um is never leaked to backend batch.submit."""
        with tempfile.TemporaryDirectory(prefix='v169-e2e-') as tmp:
            root = Path(tmp) / 'StrictPanel'
            proj_path, _, server_info = _make_sample_project(root)
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            out_dir = root / 'RealDataAnalyse' / 'Output'
            excel_dir.mkdir(parents=True)
            out_dir.mkdir(parents=True)

            # Package board_bounds_um in _make_sample_project is [0, 0, 1000, 1000] (1000x1000 um).
            # Place a seamless 3x3 array at pitch 1000x1000 um!
            records = []
            idx = 0
            for r in range(3):
                for c in range(3):
                    idx += 1
                    records.append(dict(
                        idx=idx, package_id=f'PKG_{idx:06d}', quadrant=2, row=r, col=c, quad_row=r, quad_col=c,
                        package_x_um=c * 1000.0, package_y_um=(2 - r) * 1000.0,
                        width_um=1000.0, height_um=1000.0,
                    ))
            tc_path = excel_dir / 'StrictPanel_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, records, die_count=2)

            db_path = root / 'RealDataAnalyse' / 'Tasks' / 'task.sqlite'
            db_path.parent.mkdir(parents=True)
            out_oas = out_dir / 'StrictPanel.oas'

            with closing(Ledger(db_path)) as ledger:
                ledger.set('die_count', 2)
                ledger.set('nominal_geometry', dict(
                    board_origin_um=server_info['board_bounds_um'][:2],
                    board_bounds_um=server_info['board_bounds_um'],
                    centers_um=[d['center_um'] for d in server_info['dies']],
                ))
                # Measure 4 packages with heavy +61.374 / -85.821 um shift + -350 ppm shrinkage!
                seq = 0
                for rec in records:
                    if rec['row'] >= 1 and rec['col'] >= 1:
                        seq += 1
                        tx, ty = rec['package_x_um'], rec['package_y_um']
                        wx = tx * 0.99965 + 61.374
                        wy = ty * 0.99965 - 85.821
                        payload = dict(
                            cell=f'Package_{seq:09d}',
                            position_um=[wx, wy],
                            dies=[dict(die=1, dx_um=4.2, dy_um=-1.8, angle_deg=0.12),
                                  dict(die=2, dx_um=-3.1, dy_um=2.7, angle_deg=-0.08)],
                        )
                        ledger.db.execute(
                            'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                            (seq, f'2:{rec["row"]}:{rec["col"]}', payload['cell'], dumps(payload)),
                        )
                ledger.set('count', seq)
                ledger.db.commit()

            seen_submit_payloads = []

            class _InspectingTransport(_FakeShiftTransport):
                def request(self, command, args=None, stop=None, **kw):
                    if command == 'batch.submit':
                        seen_submit_payloads.append(dict(args or {}))
                    return super().request(command, args=args, stop=stop, **kw)

            fake = _InspectingTransport(proj_path, server_info)
            res = Runner(
                db_path, root / 'fake.json', proj_path, out_oas,
                workers=1, transport=fake, backend=BACKEND_DIE_SHIFT,
                create_cells=True, compress_output=False, theory_coords=str(tc_path),
            ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(len(seen_submit_payloads), 4)
            for sp in seen_submit_payloads:
                self.assertNotIn('measured_position_um', sp)

            # Inspect actual flattened RDL-layer (10/0) polygons AND Cell reference origins across all 9 packages!
            out_lib = gdstk.read_oas(str(out_oas))
            top = out_lib.top_level()[0]
            ref_origins = sorted(
                (round(float(r.origin[0]), 6), round(float(r.origin[1]), 6))
                for r in top.references
                if r.cell_name.startswith(('Package_', 'G_ORIGINAL'))
            )
            expected_origins = sorted(
                (round(rec['package_x_um'], 6), round(rec['package_y_um'], 6))
                for rec in records
            )
            self.assertEqual(len(ref_origins), 9)
            for (gx, gy), (ex, ey) in zip(ref_origins, expected_origins):
                self.assertAlmostEqual(gx, ex, places=5)
                self.assertAlmostEqual(gy, ey, places=5)

            # Verify G_ORIGINAL RDL (10/0) sits at exact [px+150..px+750, py+300..py+420] with 0.000000 um error!
            orig_refs = [r for r in top.references if r.cell_name.startswith('G_ORIGINAL')]
            self.assertEqual(len(orig_refs), 5)
            rdl_boxes = []
            for poly in top.get_polygons(apply_repetitions=True, depth=None):
                if (poly.layer, poly.datatype) == (10, 0):
                    bb = poly.bounding_box()
                    rdl_boxes.append((round(float(bb[0][0]), 6), round(float(bb[0][1]), 6),
                                      round(float(bb[1][0]), 6), round(float(bb[1][1]), 6)))
            self.assertEqual(len(rdl_boxes), 9)
            for rec in records:
                px, py = rec['package_x_um'], rec['package_y_um']
                if not (rec['row'] >= 1 and rec['col'] >= 1):
                    # Unmeasured G_ORIGINAL exact polygon check
                    self.assertIn((px + 150.0, py + 300.0, px + 750.0, py + 420.0), rdl_boxes)

    def test_supplement_mode_never_snaps_measured_positions(self):
        """Supplement Mode must keep prior-run measured positions untouched (is_supplement=True -> snap_measured=False)."""
        records = _make_warped_panel_records(rows=4, cols=4)
        with tempfile.TemporaryDirectory(prefix='v169-supp-') as td:
            db_path = Path(td) / 'supp.sqlite'
            tc_path = Path(td) / 'supp_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, records, die_count=2)

            with closing(Ledger(db_path)) as ledger:
                ledger.set('supplement', dict(mode='supplement', has_compensation_report=False))
                wx, wy = _cpgd181_like_warp(records[5]['package_x_um'], records[5]['package_y_um'])
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (1, '2:1:1', 'Package_000000001', dumps(dict(
                        cell='Package_000000001', position_um=[wx, wy], dies=[],
                    ))),
                )
                ledger.db.commit()

                summary, _ = resolve_run_theory_coords(ledger, str(tc_path), is_supplement=True)
                self.assertEqual(summary['placement_mode'], PLACEMENT_MODE_WARPED)
                pl = json.loads(ledger.db.execute('select payload from packages where seq=1').fetchone()[0])
                self.assertAlmostEqual(pl['position_um'][0], wx, places=9)
                self.assertAlmostEqual(pl['position_um'][1], wy, places=9)
                self.assertNotIn('measured_position_um', pl)

    def test_fresh_pre_v169_ledger_upgrades_to_strict_while_config_mismatch_stays_read_only(self):
        """Fresh uncomputed pre-V169 ledger upgrades cleanly to strict Excel mode, while prepare remains read-only."""
        records = _make_warped_panel_records(rows=4, cols=4)
        with tempfile.TemporaryDirectory(prefix='v169-upgrade-') as td:
            db_path = Path(td) / 'fresh_v168.sqlite'
            tc_path = Path(td) / 'panel_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, records, die_count=2)
            loaded = load_theory_coords_excel(tc_path)

            with closing(Ledger(db_path)) as ledger:
                seq = 0
                warped_by_seq = {}
                for rec in records[:6]:
                    seq += 1
                    wx, wy = _cpgd181_like_warp(rec['package_x_um'], rec['package_y_um'])
                    warped_by_seq[seq] = [wx, wy]
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                        (seq, f'2:{rec["row"]}:{rec["col"]}', f'Package_{seq:09d}',
                         dumps(dict(cell=f'Package_{seq:09d}', position_um=[wx, wy], dies=[]))),
                    )
                ledger.db.commit()
                # Simulate a pre-V169 (V168) ledger imported with warped alignment and align_version=2
                store_theory_coords_in_ledger(ledger, loaded, snap_measured=False)
                meta_v168 = ledger.get('theory_coords')
                meta_v168['align_version'] = 2
                meta_v168.pop('placement_mode', None)
                ledger.set('theory_coords', meta_v168)

                # prepare_run_theory_coords MUST NOT mutate packages or meta before commit!
                plan = prepare_run_theory_coords(ledger, str(tc_path), is_supplement=False)
                self.assertEqual(plan['action'], 'realign')
                self.assertTrue(plan['snap_measured'])
                self.assertEqual(plan['placement_mode'], PLACEMENT_MODE_STRICT)
                for s_i, wxy in warped_by_seq.items():
                    pl_before = json.loads(ledger.db.execute('select payload from packages where seq=?', (s_i,)).fetchone()[0])
                    self.assertEqual(pl_before['position_um'], wxy)
                    self.assertNotIn('measured_position_um', pl_before)

                # After commit, all 6 measured packages snap strictly to PKG_Coords.xlsx!
                summary, sites = commit_run_theory_coords(ledger, plan)
                self.assertEqual(summary['align_version'], ALIGN_VERSION)
                self.assertEqual(summary['placement_mode'], PLACEMENT_MODE_STRICT)
                self.assertEqual(len(sites), 10)
                for s_i, rec in enumerate(records[:6], 1):
                    pl_after = json.loads(ledger.db.execute('select payload from packages where seq=?', (s_i,)).fetchone()[0])
                    self.assertAlmostEqual(pl_after['position_um'][0], rec['package_x_um'], places=9)
                    self.assertAlmostEqual(pl_after['position_um'][1], rec['package_y_um'], places=9)
                    self.assertEqual(pl_after['measured_position_um'], warped_by_seq[s_i])

    def test_layer_runner_snaps_measured_and_places_unmeasured_strictly_at_excel_coords(self):
        """Scheme 2 (LayerRunner) snaps measured packages strictly to PKG_Coords.xlsx and strips measured_position_um."""
        with tempfile.TemporaryDirectory(prefix='v169-layer-') as td:
            root = Path(td) / 'LayerStrict'
            proj_path, _, server_info = _make_sample_project(root)
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            out_dir = root / 'RealDataAnalyse' / 'Output'
            excel_dir.mkdir(parents=True)
            out_dir.mkdir(parents=True)

            records = [
                dict(idx=1, package_id='PKG_000001', quadrant=1, row=0, col=0, quad_row=0, quad_col=0,
                     package_x_um=0.0, package_y_um=0.0, width_um=1000.0, height_um=1000.0),
                dict(idx=2, package_id='PKG_000002', quadrant=1, row=0, col=1, quad_row=0, quad_col=1,
                     package_x_um=1000.0, package_y_um=0.0, width_um=1000.0, height_um=1000.0),
            ]
            tc_path = excel_dir / 'LayerStrict_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, records, die_count=2)

            out_oas = out_dir / 'LayerStrict.oas'
            db_path = root / 'RealDataAnalyse' / 'Tasks' / 'layer.sqlite'
            db_path.parent.mkdir(parents=True)

            with closing(Ledger(db_path)) as ledger:
                ledger.set('die_count', 2)
                ledger.set('count', 1)
                ledger.set('nominal_geometry', nominal_geometry(server_info))
                # Pre-populate with a previously computed warped state to verify allow_snap_when_computed=True!
                ledger.db.execute(
                    'insert into packages(seq,package,cell,state,payload) values(?,?,?,?,?)',
                    (1, '1:0:0', 'Package_000000001', 'committed', dumps(dict(
                        cell='Package_000000001', position_um=[61.374, -85.821],
                        dies=[dict(die=1, dx_um=1.0, dy_um=0.0, angle_deg=0.0),
                              dict(die=2, dx_um=-1.0, dy_um=0.0, angle_deg=0.0)],
                    ))),
                )
                ledger.db.commit()

            submitted_positions = []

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
                        assert 'measured_position_um' not in args
                        submitted_positions.append(list(args['position_um']))
                        self.tasks['t1'] = dict(
                            cell=args['cell'], output_mode='per_layer_cells',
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
                        pc.add(gdstk.rectangle((150, 300), (750, 420), layer=10))
                        top.add(gdstk.Reference(pc, origin=tuple(submitted_positions[0])))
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
                ready=True,
                capabilities=dict(native_layer_cells=True), die_count=2,
                board_bounds_um=server_info['board_bounds_um'], dies=server_info['dies'],
                session_identity='l1', source=server_info['source'],
            )
            with patch('RealDataAnalyse.layer_runner.connect', return_value=(_FakeLayer(), linfo, False)):
                lr = Runner(
                    str(db_path), 'unused', str(proj_path), str(out_oas), 1,
                    backend=BACKEND_LAYER, theory_coords=str(tc_path),
                )
                self.assertIsInstance(lr, LayerRunner)
                lres = lr.run()

            self.assertEqual(lres['state'], 'completed')
            self.assertEqual(submitted_positions, [[0.0, 0.0]])
            out_lib = gdstk.read_oas(str(out_oas))
            top = out_lib.top_level()[0]
            boxes = []
            for poly in top.get_polygons(apply_repetitions=True, depth=None):
                if (poly.layer, poly.datatype) == (10, 0):
                    bb = poly.bounding_box()
                    boxes.append((round(float(bb[0][0]), 6), round(float(bb[0][1]), 6),
                                  round(float(bb[1][0]), 6), round(float(bb[1][1]), 6)))
            self.assertEqual(sorted(boxes), [(150.0, 300.0, 750.0, 420.0), (1150.0, 300.0, 1750.0, 420.0)])

    def test_swap_theory_excel_anchors_to_original_and_restores_newly_unmatched(self):
        """Swapping from TheoryA to TheoryB anchors matching to measured_position_um and restores unmatched packages."""
        with tempfile.TemporaryDirectory(prefix='v169-swap-') as td:
            db_path = Path(td) / 'swap.sqlite'
            tc_a = Path(td) / 'theory_a.xlsx'
            tc_b = Path(td) / 'theory_b.xlsx'
            _write_pkg_coords_xlsx(tc_a, [
                dict(package_id='A1', quadrant=1, row=0, col=0, package_x_um=0.0, package_y_um=0.0, width_um=1000.0, height_um=1000.0),
                dict(package_id='A2', quadrant=1, row=0, col=1, package_x_um=1000.0, package_y_um=0.0, width_um=1000.0, height_um=1000.0),
            ], die_count=1)
            # TheoryB shifts A1 by +20 um and omits A2 completely!
            _write_pkg_coords_xlsx(tc_b, [
                dict(package_id='B1', quadrant=1, row=0, col=0, package_x_um=20.0, package_y_um=-10.0, width_um=1000.0, height_um=1000.0),
            ], die_count=1)

            with closing(Ledger(db_path)) as ledger:
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (1, 'P1', 'Package_000000001', dumps(dict(cell='Package_000000001', position_um=[55.0, -45.0], dies=[]))),
                )
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (2, 'P2', 'Package_000000002', dumps(dict(cell='Package_000000002', position_um=[1055.0, -45.0], dies=[]))),
                )
                ledger.db.commit()

                resolve_run_theory_coords(ledger, str(tc_a))
                p1_a = json.loads(ledger.db.execute('select payload from packages where seq=1').fetchone()[0])
                p2_a = json.loads(ledger.db.execute('select payload from packages where seq=2').fetchone()[0])
                self.assertEqual(p1_a['position_um'], [0.0, 0.0])
                self.assertEqual(p2_a['position_um'], [1000.0, 0.0])

                # Now swap to TheoryB: P1 snaps to [20, -10] (still keeping original [55, -45]),
                # and P2 (unmatched in TheoryB) cleanly restores to [1055, -45] with NO stale measured_position_um!
                resolve_run_theory_coords(ledger, str(tc_b))
                p1_b = json.loads(ledger.db.execute('select payload from packages where seq=1').fetchone()[0])
                p2_b = json.loads(ledger.db.execute('select payload from packages where seq=2').fetchone()[0])
                self.assertEqual(p1_b['position_um'], [20.0, -10.0])
                self.assertEqual(p1_b['measured_position_um'], [55.0, -45.0])
                self.assertEqual(p2_b['position_um'], [1055.0, -45.0])
                self.assertNotIn('measured_position_um', p2_b)

    def test_live_map_strict_excel_grid_has_zero_overlap(self):
        """LiveMap renders strict non-overlapping PKG_Coords.xlsx grid for both preview and DB modes."""
        records = _make_warped_panel_records(rows=4, cols=4, pitch_x=1750.0, pitch_y=2505.0)
        with tempfile.TemporaryDirectory(prefix='v169-map-') as td:
            db_path = Path(td) / 'map.sqlite'
            tc_path = Path(td) / 'map_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, records, die_count=2)
            loaded = load_theory_coords_excel(tc_path)

            with closing(Ledger(db_path)) as ledger:
                seq = 0
                for rec in records[:8]:
                    seq += 1
                    wx, wy = _cpgd181_like_warp(rec['package_x_um'], rec['package_y_um'])
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                        (seq, f'2:{rec["row"]}:{rec["col"]}', f'Package_{seq:09d}',
                         dumps(dict(cell=f'Package_{seq:09d}', position_um=[wx, wy], dies=[]))),
                    )
                ledger.set('count', seq)
                ledger.db.commit()

                model = PanelMapModel()
                try:
                    model.sync(str(db_path), str(tc_path), force=True)
                    self.assertEqual(model.count, 16)
                    self.assertEqual(model.measured_count, 8)
                    self.assertEqual(model.unmeasured_count, 8)
                    for i, rec in enumerate(records):
                        self.assertAlmostEqual(float(model.x0[i]), rec['package_x_um'], places=6)
                        self.assertAlmostEqual(float(model.y0[i]), rec['package_y_um'], places=6)
                    store_theory_coords_in_ledger(ledger, loaded)
                    model.sync(str(db_path), str(tc_path), force=True)
                    for i, rec in enumerate(records):
                        self.assertAlmostEqual(float(model.x0[i]), rec['package_x_um'], places=6)
                        self.assertAlmostEqual(float(model.y0[i]), rec['package_y_um'], places=6)
                finally:
                    model.close()

    def test_import_files_snaps_strictly_and_clearing_before_run_restores_original(self):
        """import_files(..., theory_coords=...) snaps strictly; clearing theory_coords='' before run restores original coords."""
        from test_v164 import _write_legacy_measurement_xlsx

        with tempfile.TemporaryDirectory(prefix='v169-imp-') as td:
            root = Path(td) / 'ImpStrict'
            proj_path, _, server_info = _make_sample_project(root)
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            out_dir = root / 'RealDataAnalyse' / 'Output'
            excel_dir.mkdir(parents=True)
            out_dir.mkdir(parents=True)

            die1_xlsx = excel_dir / 'DIE1.xlsx'
            die2_xlsx = excel_dir / 'DIE2.xlsx'
            _write_legacy_measurement_xlsx(die1_xlsx, 1, [
                ('P1', 3.5, -2.1, 0.08, 61.374, -85.821),
                ('P2', -1.2, 4.4, -0.05, 1061.100, -85.900),
            ])
            _write_legacy_measurement_xlsx(die2_xlsx, 2, [
                ('P1', -2.0, 1.5, -0.04, 61.374, -85.821),
                ('P2', 0.9, -3.3, 0.06, 1061.100, -85.900),
            ])
            tc_path = excel_dir / 'ImpStrict_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, [
                dict(package_id='PKG_1', quadrant=1, row=0, col=0, package_x_um=0.0, package_y_um=0.0, width_um=1000.0, height_um=1000.0),
                dict(package_id='PKG_2', quadrant=1, row=0, col=1, package_x_um=1000.0, package_y_um=0.0, width_um=1000.0, height_um=1000.0),
                dict(package_id='PKG_3', quadrant=1, row=0, col=2, package_x_um=2000.0, package_y_um=0.0, width_um=1000.0, height_um=1000.0),
            ], die_count=2)

            db_path = root / 'RealDataAnalyse' / 'Tasks' / 'imp.sqlite'
            imp_res = import_files(
                [die1_xlsx, die2_xlsx], db_path, 2, 1, threading.Event(),
                theory_coords=str(tc_path),
            )
            self.assertEqual(imp_res['theory_coords']['placement_mode'], PLACEMENT_MODE_STRICT)
            self.assertEqual(imp_res['theory_coords']['matched'], 2)
            self.assertEqual(imp_res['theory_coords']['unmeasured'], 1)
            with closing(Ledger(db_path)) as ledger:
                p1 = json.loads(ledger.db.execute("select payload from packages where package='P1'").fetchone()[0])
                self.assertEqual(p1['position_um'], [0.0, 0.0])
                self.assertEqual(p1['measured_position_um'], [61.374, -85.821])
                self.assertEqual(p1['dies'][0]['dx_um'], 3.5)

            # Clearing theory_coords='' on first run restores original machine positions!
            fake = _FakeShiftTransport(proj_path, server_info)
            out_oas = out_dir / 'ImpStrict.oas'
            res = Runner(
                db_path, root / 'fake.json', proj_path, out_oas,
                workers=1, transport=fake, backend=BACKEND_DIE_SHIFT,
                create_cells=True, compress_output=False, theory_coords='',
            ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(res['unmeasured_original_packages'], 0)
            submitted_pos = sorted(tuple(s['position_um']) for s in fake.submitted)
            self.assertEqual(submitted_pos, [(61.374, -85.821), (1061.1, -85.9)])
            with closing(Ledger(db_path)) as ledger:
                self.assertIsNone(ledger.get('theory_coords'))
                p1_after = json.loads(ledger.db.execute("select payload from packages where package='P1'").fetchone()[0])
                self.assertEqual(p1_after['position_um'], [61.374, -85.821])
                self.assertNotIn('measured_position_um', p1_after)

    def test_audit_regressions_malformed_payloads_zero_match_midrun_and_board_sites_guard(self):
        """Regression tests for V169 audit P1/P2 findings: malformed/non-finite/bool/-0.0 payloads,
        zero-match mid-run fallback, board_sites frame-mismatch guard, and LiveMap unmatched preview."""
        with tempfile.TemporaryDirectory(prefix='v169-audit-') as td:
            db_path = Path(td) / 'audit.sqlite'
            tc_path = Path(td) / 'audit_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, [
                dict(package_id='P_ZERO', quadrant=1, row=0, col=0, package_x_um=-0.0, package_y_um=-0.0, width_um=1000.0, height_um=1000.0),
                dict(package_id='P_TWO', quadrant=1, row=0, col=1, package_x_um=1000.0, package_y_um=0.0, width_um=1000.0, height_um=1000.0),
            ], die_count=1)
            loaded = load_theory_coords_excel(tc_path)
            # Negative zero normalized cleanly on load
            self.assertEqual(math.copysign(1.0, loaded['records'][0]['package_x_um']), 1.0)

            with closing(Ledger(db_path)) as ledger:
                # 1) Malformed rows (non-dict JSON, bool coords, None/bad measured_position_um) must not crash snap/restore!
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (1, 'OK', 'Package_000000001', dumps(dict(
                        cell='Package_000000001', position_um=[15.0, -10.0],
                        measured_position_um=[None, 'bad'], dies=[],
                    ))),
                )
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (2, 'NULL_JSON', 'Package_000000002', 'null'),
                )
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (3, 'BOOL_POS', 'Package_000000003', dumps(dict(cell='Package_000000003', position_um=[True, False], dies=[]))),
                )
                ledger.db.commit()

                summary, _ = store_theory_coords_in_ledger(ledger, loaded, snap_measured=True)
                self.assertEqual(summary['matched'], 1)
                pl1 = json.loads(ledger.db.execute('select payload from packages where seq=1').fetchone()[0])
                self.assertEqual(pl1['position_um'], [0.0, 0.0])
                self.assertEqual(pl1['measured_position_um'], [15.0, -10.0])
                self.assertEqual(math.copysign(1.0, pl1['position_um'][0]), 1.0)
                clear_theory_coords_in_ledger(ledger, restore_measured=True)
                pl1_r = json.loads(ledger.db.execute('select payload from packages where seq=1').fetchone()[0])
                self.assertEqual(pl1_r['position_um'], [15.0, -10.0])

                # 2) board_sites fast path rejects warped placement_um when packages are already in a different frame
                ledger.db.execute(
                    'create table board_sites(package text primary key, quadrant integer, region_row integer, '
                    'region_col integer, board_row integer, board_col integer, pkg_center_mm text, '
                    'listed_chips text, reference_chip text, skip_reason text, placement_um text)'
                )
                ledger.db.execute(
                    'insert into board_sites values(?,?,?,?,?,?,?,?,?,?,?)',
                    ('OK', 1, 0, 0, 0, 0, dumps([0.5, 0.5]), dumps(['101']), '101', None, dumps([90.0, -90.0])),
                )
                ledger.db.execute(
                    'insert into board_sites values(?,?,?,?,?,?,?,?,?,?,?)',
                    ('UNM', 1, 0, 1, 0, 1, dumps([1.5, 0.5]), dumps([]), '101', '无芯片子记录', dumps([1090.0, -90.0])),
                )
                ledger.db.commit()
                summary_w, _ = store_theory_coords_in_ledger(ledger, loaded, snap_measured=False)
                self.assertEqual(summary_w['align_summary']['board_sites_count'], 0)

            # 3) Zero-match mid-run pre-V169 ledger MUST NOT misclassify as strict_theory_coords!
            db_zm = Path(td) / 'zero_match_midrun.sqlite'
            tc_far = Path(td) / 'far_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_far, [
                dict(package_id='FAR_1', quadrant=1, row=0, col=0, package_x_um=500000.0, package_y_um=500000.0, width_um=1000.0, height_um=1000.0),
            ], die_count=1)
            with closing(Ledger(db_zm)) as ledger:
                ledger.db.execute(
                    'insert into packages(seq,package,cell,state,payload) values(?,?,?,?,?)',
                    (1, 'NEAR', 'Package_000000001', 'saved', dumps(dict(
                        cell='Package_000000001', position_um=[10.0, 20.0], dies=[],
                    ))),
                )
                ledger.db.commit()
                plan_zm = prepare_run_theory_coords(ledger, str(tc_far), is_supplement=False)
                self.assertEqual(plan_zm['placement_mode'], PLACEMENT_MODE_WARPED)
                self.assertIn('旧版实测坐标封存分段', plan_zm['summary']['align_summary'].get('warning', ''))
                # Also verify zero-match format_alignment_note wording in strict mode
                self.assertIn('0 匹配', format_alignment_note(dict(
                    matched=0, placement_mode=PLACEMENT_MODE_STRICT,
                    align_summary=dict(mode=PLACEMENT_MODE_STRICT, snapped_measured_count=0, matched_exact_count=0),
                )))

            # 4) LiveMap direct preview of TheoryB against DB snapped to TheoryA shows unmatched package at restored original!
            db_lm = Path(td) / 'livemap_swap.sqlite'
            tc_a = Path(td) / 'lm_a.xlsx'
            tc_b = Path(td) / 'lm_b.xlsx'
            _write_pkg_coords_xlsx(tc_a, [
                dict(package_id='A1', quadrant=1, row=0, col=0, package_x_um=0.0, package_y_um=0.0, width_um=1000.0, height_um=1000.0),
                dict(package_id='A2', quadrant=1, row=0, col=1, package_x_um=1000.0, package_y_um=0.0, width_um=1000.0, height_um=1000.0),
            ], die_count=1)
            _write_pkg_coords_xlsx(tc_b, [
                dict(package_id='B1', quadrant=1, row=0, col=0, package_x_um=20.0, package_y_um=-10.0, width_um=1000.0, height_um=1000.0),
            ], die_count=1)
            with closing(Ledger(db_lm)) as ledger:
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (1, 'P1', 'Package_000000001', dumps(dict(cell='Package_000000001', position_um=[55.0, -45.0], dies=[]))),
                )
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (2, 'P2', 'Package_000000002', dumps(dict(cell='Package_000000002', position_um=[1055.0, -45.0], dies=[]))),
                )
                ledger.set('count', 2)
                ledger.db.commit()
                store_theory_coords_in_ledger(ledger, load_theory_coords_excel(tc_a), snap_measured=True)

            model = PanelMapModel()
            try:
                model.sync(str(db_lm), str(tc_b), force=True)
                # Slot 0 is B1 at (20, -10); Slot 1 is unmatched P2 at restored original (1055, -45), NOT stale (1000, 0)!
                self.assertEqual(model.count, 2)
                self.assertAlmostEqual(float(model.x0[0]), 20.0, places=6)
                self.assertAlmostEqual(float(model.y0[0]), -10.0, places=6)
                self.assertAlmostEqual(float(model.x0[1]), 1055.0, places=6)
                self.assertAlmostEqual(float(model.y0[1]), -45.0, places=6)
            finally:
                model.close()


if __name__ == '__main__':
    unittest.main()
