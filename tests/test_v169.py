"""Tests for V169/V171 compatibility:
- Verifies that V171 restores V168 behavior by default (measured package positions NEVER move;
  ONLY unmeasured G_ORIGINAL sites are aligned to the measured panel frame).
- Verifies explicit opt-in ``snap_measured=True`` helper, atomic restoration / automatic healing
  of unstarted V169 ledgers back to original measured coordinates, safe mid-run V169 resume,
  malformed payload guards, and board_sites frame-mismatch protection.
"""
from contextlib import closing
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
    PLACEMENT_MODE_UNMEASURED_ALIGNED,
    clear_theory_coords_in_ledger,
    commit_run_theory_coords,
    format_alignment_note,
    load_theory_coords_excel,
    prepare_run_theory_coords,
    resolve_run_theory_coords,
    store_theory_coords_in_ledger,
)
from RealDataAnalyse.transport import BACKEND_DIE_SHIFT, BACKEND_LAYER
from test_v164 import _FakeShiftTransport, _make_sample_project, _write_pkg_coords_xlsx
from test_v168 import _cpgd181_like_warp, _make_warped_panel_records


class TestV169StrictHelperAndV171RevertCompatibility(unittest.TestCase):
    def test_explicit_strict_helper_and_restore_to_untouched_measured(self):
        """Explicit snap_measured=True helper works cleanly and clear/V171 default restores untouched measured coords."""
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
                seq += 1
                unmatched_seq = seq
                unmatched_pos = [123456.0, -98765.0]
                ledger.db.execute(
                    'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                    (unmatched_seq, 'OUTSIDE_1', f'Package_{seq:09d}',
                     dumps(dict(cell=f'Package_{seq:09d}', position_um=unmatched_pos, dies=[]))),
                )
                ledger.db.commit()

                # Default V171 call NEVER moves measured packages!
                summary_def, _ = store_theory_coords_in_ledger(ledger, loaded)
                self.assertEqual(summary_def['align_version'], ALIGN_VERSION)
                self.assertEqual(summary_def['placement_mode'], PLACEMENT_MODE_UNMEASURED_ALIGNED)
                for s_i, orig_xy in orig_positions.items():
                    pl = json.loads(ledger.db.execute('select payload from packages where seq=?', (s_i,)).fetchone()[0])
                    self.assertEqual(pl['position_um'], orig_xy)
                    self.assertNotIn('measured_position_um', pl)
                    self.assertEqual(pl['dies'], orig_dies[s_i])

                # Explicit opt-in snap_measured=True still functions and clears back cleanly
                summary_strict, _ = store_theory_coords_in_ledger(ledger, loaded, snap_measured=True)
                self.assertEqual(summary_strict['placement_mode'], PLACEMENT_MODE_STRICT)
                self.assertEqual(summary_strict['align_summary']['snapped_measured_count'], 16)
                clear_theory_coords_in_ledger(ledger, restore_measured=True)
                for s_i, orig_xy in orig_positions.items():
                    pl = json.loads(ledger.db.execute('select payload from packages where seq=?', (s_i,)).fetchone()[0])
                    self.assertEqual(pl['position_um'], orig_xy)
                    self.assertNotIn('measured_position_um', pl)
                    self.assertEqual(pl['dies'], orig_dies[s_i])

    def test_runner_e2e_keeps_measured_untouched_and_aligns_unmeasured_g_original(self):
        """E2E Runner: measured packages stay untouched; unmeasured G_ORIGINAL aligns to measured frame."""
        with tempfile.TemporaryDirectory(prefix='v169-e2e-') as tmp:
            root = Path(tmp) / 'AlignedPanel'
            proj_path, _, server_info = _make_sample_project(root)
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            out_dir = root / 'RealDataAnalyse' / 'Output'
            excel_dir.mkdir(parents=True)
            out_dir.mkdir(parents=True)

            records = []
            idx = 0
            for r in range(4):
                for c in range(4):
                    idx += 1
                    records.append(dict(
                        idx=idx, package_id=f'PKG_{idx:06d}', quadrant=2, row=r, col=c, quad_row=r, quad_col=c,
                        package_x_um=c * 1000.0, package_y_um=(3 - r) * 1000.0,
                        width_um=1000.0, height_um=1000.0,
                    ))
            tc_path = excel_dir / 'AlignedPanel_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, records, die_count=2)

            db_path = root / 'RealDataAnalyse' / 'Tasks' / 'task.sqlite'
            db_path.parent.mkdir(parents=True)
            out_oas = out_dir / 'AlignedPanel.oas'

            expected_meas = []
            with closing(Ledger(db_path)) as ledger:
                ledger.set('die_count', 2)
                ledger.set('nominal_geometry', dict(
                    board_origin_um=server_info['board_bounds_um'][:2],
                    board_bounds_um=server_info['board_bounds_um'],
                    centers_um=[d['center_um'] for d in server_info['dies']],
                ))
                seq = 0
                for rec in records:
                    if rec['row'] >= 1 and rec['col'] >= 1:
                        seq += 1
                        tx, ty = rec['package_x_um'], rec['package_y_um']
                        # Pure global shift +61.374 / -85.821 um (must stay untouched on measured & shift unmeasured identically!)
                        wx = tx + 61.374
                        wy = ty - 85.821
                        expected_meas.append((round(wx, 6), round(wy, 6)))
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
            self.assertEqual(len(seen_submit_payloads), 9)
            for sp in seen_submit_payloads:
                self.assertNotIn('measured_position_um', sp)

            out_lib = gdstk.read_oas(str(out_oas))
            top = out_lib.top_level()[0]
            meas_origins = sorted(
                (round(float(r.origin[0]), 6), round(float(r.origin[1]), 6))
                for r in top.references if r.cell_name.startswith('Package_')
            )
            orig_origins = sorted(
                (round(float(r.origin[0]), 6), round(float(r.origin[1]), 6))
                for r in top.references if r.cell_name.startswith('G_ORIGINAL')
            )
            self.assertEqual(meas_origins, sorted(expected_meas))
            expected_unm = sorted(
                (round(rec['package_x_um'] + 61.374, 6), round(rec['package_y_um'] - 85.821, 6))
                for rec in records if not (rec['row'] >= 1 and rec['col'] >= 1)
            )
            self.assertEqual(len(orig_origins), 7)
            for (gx, gy), (ex, ey) in zip(orig_origins, expected_unm):
                self.assertAlmostEqual(gx, ex, places=4)
                self.assertAlmostEqual(gy, ey, places=4)

    def test_supplement_mode_never_moves_measured_positions(self):
        """Supplement Mode keeps prior-run measured positions untouched."""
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
                self.assertEqual(summary['placement_mode'], PLACEMENT_MODE_UNMEASURED_ALIGNED)
                pl = json.loads(ledger.db.execute('select payload from packages where seq=1').fetchone()[0])
                self.assertAlmostEqual(pl['position_um'][0], wx, places=9)
                self.assertAlmostEqual(pl['position_um'][1], wy, places=9)
                self.assertNotIn('measured_position_um', pl)

    def test_unstarted_v169_ledger_heals_back_to_untouched_measured_while_prepare_stays_read_only(self):
        """An unstarted V169 ledger (align_version=3, snapped) automatically heals back to untouched measured coords."""
        records = _make_warped_panel_records(rows=4, cols=4)
        with tempfile.TemporaryDirectory(prefix='v169-heal-') as td:
            db_path = Path(td) / 'unstarted_v169.sqlite'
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
                # Simulate a V169-created unstarted ledger with align_version=3 and snapped positions!
                store_theory_coords_in_ledger(ledger, loaded, snap_measured=True)
                meta_v169 = ledger.get('theory_coords')
                meta_v169['align_version'] = 3
                ledger.set('theory_coords', meta_v169)

                # prepare_run_theory_coords MUST remain strictly read-only before commit!
                plan = prepare_run_theory_coords(ledger, str(tc_path), is_supplement=False)
                self.assertEqual(plan['action'], 'realign')
                self.assertTrue(plan['restore_measured'])
                self.assertEqual(plan['placement_mode'], PLACEMENT_MODE_UNMEASURED_ALIGNED)
                pl_before = json.loads(ledger.db.execute('select payload from packages where seq=1').fetchone()[0])
                self.assertIn('measured_position_um', pl_before)

                # After commit, all 6 measured packages are healed back to untouched measured coordinates!
                summary, sites = commit_run_theory_coords(ledger, plan)
                self.assertEqual(summary['align_version'], ALIGN_VERSION)
                self.assertEqual(summary['placement_mode'], PLACEMENT_MODE_UNMEASURED_ALIGNED)
                self.assertEqual(len(sites), 10)
                for s_i, wxy in warped_by_seq.items():
                    pl_after = json.loads(ledger.db.execute('select payload from packages where seq=?', (s_i,)).fetchone()[0])
                    self.assertEqual(pl_after['position_um'], wxy)
                    self.assertNotIn('measured_position_um', pl_after)

    def test_layer_runner_keeps_measured_untouched_and_heals_v169_ledger(self):
        """Scheme 2 (LayerRunner) keeps measured coordinates untouched and aligns unmeasured G_ORIGINAL."""
        with tempfile.TemporaryDirectory(prefix='v169-layer-') as td:
            root = Path(td) / 'LayerUntouched'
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
                dict(idx=3, package_id='PKG_000003', quadrant=1, row=0, col=2, quad_row=0, quad_col=2,
                     package_x_um=2000.0, package_y_um=0.0, width_um=1000.0, height_um=1000.0),
            ]
            tc_path = excel_dir / 'LayerUntouched_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, records, die_count=2)

            out_oas = out_dir / 'LayerUntouched.oas'
            db_path = root / 'RealDataAnalyse' / 'Tasks' / 'layer.sqlite'
            db_path.parent.mkdir(parents=True)

            with closing(Ledger(db_path)) as ledger:
                ledger.set('die_count', 2)
                ledger.set('count', 2)
                ledger.set('nominal_geometry', nominal_geometry(server_info))
                for seq_i, (px, py) in enumerate(((61.374, -85.821), (1061.374, -85.821)), 1):
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,state,payload) values(?,?,?,?,?)',
                        (seq_i, f'1:0:{seq_i - 1}', f'Package_{seq_i:09d}', 'committed', dumps(dict(
                            cell=f'Package_{seq_i:09d}', position_um=[px, py],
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
                        tid = f't-{len(submitted_positions)}'
                        self.tasks[tid] = dict(
                            cell=args['cell'], output_mode='per_layer_cells',
                            feasible=True, retained_failed_geometry=False,
                            bad_ports=0, bad_edges=0, min_actual_um=18.0, min_edge_um=30.0,
                            failed_packages=0, error_rectangles=0, error2_rectangles=0,
                            poses={}, issues=[], edge_issues=[],
                        )
                        return dict(task_id=tid)
                    if cmd == 'batch.end':
                        stage = self.directory / self.filename
                        lib = gdstk.Library(unit=1e-6, precision=1e-9)
                        top = lib.new_cell('TopCell')
                        for i_p, pos in enumerate(submitted_positions, 1):
                            pc = lib.new_cell(f'Package_{i_p:09d}')
                            pc.add(gdstk.rectangle((150, 300), (750, 420), layer=10))
                            top.add(gdstk.Reference(pc, origin=tuple(pos)))
                        lib.write_oas(str(stage), validation=None)
                        csv_p = self.directory / 'compensation.csv'
                        csv_p.write_text('cell,status\nPackage_000000001,PASS\nPackage_000000002,PASS\n', encoding='utf-8-sig')
                        self.tasks['end'] = dict(
                            path=str(stage), compensation_report=str(csv_p),
                            cells=2, failed_packages=0, segmented_output=False,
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
            # Measured packages stayed 100% untouched at original (61.374, -85.821) and (1061.374, -85.821)!
            self.assertEqual(submitted_positions, [[61.374, -85.821], [1061.374, -85.821]])
            out_lib = gdstk.read_oas(str(out_oas))
            top = out_lib.top_level()[0]
            orig_refs = [r for r in top.references if r.cell_name.startswith('G_ORIGINAL')]
            self.assertEqual(len(orig_refs), 1)
            # Unmeasured PKG_000003 shifted by exact (+61.374, -85.821) -> (2061.374, -85.821)!
            self.assertAlmostEqual(float(orig_refs[0].origin[0]), 2061.374, places=3)
            self.assertAlmostEqual(float(orig_refs[0].origin[1]), -85.821, places=3)

    def test_import_files_never_moves_measured_positions(self):
        """import_files(..., theory_coords=...) preserves exact original measured positions and aligns unmeasured."""
        from test_v164 import _write_legacy_measurement_xlsx

        with tempfile.TemporaryDirectory(prefix='v169-imp-') as td:
            root = Path(td) / 'ImpUntouched'
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            excel_dir.mkdir(parents=True)

            die1_xlsx = excel_dir / 'DIE1.xlsx'
            die2_xlsx = excel_dir / 'DIE2.xlsx'
            _write_legacy_measurement_xlsx(die1_xlsx, 1, [
                ('P1', 3.5, -2.1, 0.08, 61.374, -85.821),
                ('P2', -1.2, 4.4, -0.05, 1061.374, -85.821),
            ])
            _write_legacy_measurement_xlsx(die2_xlsx, 2, [
                ('P1', -2.0, 1.5, -0.04, 61.374, -85.821),
                ('P2', 0.9, -3.3, 0.06, 1061.374, -85.821),
            ])
            tc_path = excel_dir / 'ImpUntouched_pkg_coords.xlsx'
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
            self.assertEqual(imp_res['theory_coords']['placement_mode'], PLACEMENT_MODE_UNMEASURED_ALIGNED)
            self.assertEqual(imp_res['theory_coords']['matched'], 2)
            self.assertEqual(imp_res['theory_coords']['unmeasured'], 1)
            with closing(Ledger(db_path)) as ledger:
                p1 = json.loads(ledger.db.execute("select payload from packages where package='P1'").fetchone()[0])
                self.assertEqual(p1['position_um'], [61.374, -85.821])
                self.assertNotIn('measured_position_um', p1)
                self.assertEqual(p1['dies'][0]['dx_um'], 3.5)

    def test_audit_regressions_malformed_payloads_midrun_v169_resume_and_board_sites_guard(self):
        """Regression tests for malformed payloads, board_sites guard, and mid-run V169 resume safety."""
        with tempfile.TemporaryDirectory(prefix='v169-audit-') as td:
            db_path = Path(td) / 'audit.sqlite'
            tc_path = Path(td) / 'audit_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, [
                dict(package_id='P_ZERO', quadrant=1, row=0, col=0, package_x_um=-0.0, package_y_um=-0.0, width_um=1000.0, height_um=1000.0),
                dict(package_id='P_TWO', quadrant=1, row=0, col=1, package_x_um=1000.0, package_y_um=0.0, width_um=1000.0, height_um=1000.0),
            ], die_count=1)
            loaded = load_theory_coords_excel(tc_path)
            self.assertEqual(math.copysign(1.0, loaded['records'][0]['package_x_um']), 1.0)

            with closing(Ledger(db_path)) as ledger:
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
                clear_theory_coords_in_ledger(ledger, restore_measured=True)
                pl1_r = json.loads(ledger.db.execute('select payload from packages where seq=1').fetchone()[0])
                self.assertEqual(pl1_r['position_um'], [15.0, -10.0])

                # board_sites guard rejects mismatched placement_um frame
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

            # Mid-run V169 ledger (already has saved strict-snapped packages) must keep V169 frame + warn!
            db_mid = Path(td) / 'v169_midrun.sqlite'
            with closing(Ledger(db_mid)) as ledger:
                ledger.db.execute(
                    'insert into packages(seq,package,cell,state,payload) values(?,?,?,?,?)',
                    (1, 'OK', 'Package_000000001', 'saved', dumps(dict(
                        cell='Package_000000001', position_um=[0.0, 0.0],
                        measured_position_um=[61.374, -85.821], dies=[],
                    ))),
                )
                ledger.db.commit()
                plan_mid = prepare_run_theory_coords(ledger, str(tc_path), is_supplement=False)
                self.assertEqual(plan_mid['placement_mode'], PLACEMENT_MODE_STRICT)
                self.assertFalse(plan_mid['restore_measured'])
                self.assertIn('V169 理论坐标封存分段', plan_mid['summary']['align_summary'].get('warning', ''))
                self.assertIn('0 匹配', format_alignment_note(dict(
                    matched=0, placement_mode=PLACEMENT_MODE_STRICT,
                    align_summary=dict(mode=PLACEMENT_MODE_STRICT, snapped_measured_count=0, matched_exact_count=0),
                )))


if __name__ == '__main__':
    unittest.main()
