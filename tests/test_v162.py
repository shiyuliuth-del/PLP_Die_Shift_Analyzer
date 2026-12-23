"""V162 regression tests: single-side Yield Report Excel, Chip Failure TXT Map, and OAS output/optimization speed."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

import gdstk
import numpy as np
import openpyxl
import shapely

from RealDataAnalyse import backend_template, boundary_optimizer, panel_reports, result_geometry
from RealDataAnalyse.excel import generate_example, import_files
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, dumps
from RealDataAnalyse.supplement import classify_supplement_table
from RealDataAnalyse.ws_policy import (
    STRATEGY_NONE,
    STRATEGY_SPEC1_FILL_ORIGINAL,
    evaluate_package_ws,
    normalize_ws_gate,
)


def _create_four_quadrant_ledger(db_path: Path, *, measurement_root: Path | None = None,
                                 ws_gate: dict | None = None, panel_side: str | None = None,
                                 lot_id: str | None = None, recipe: str | None = None,
                                 machine_id: str | None = None,
                                 rows_per_q: int = 6, cols_per_q: int = 6,
                                 border: int = 1, mark_rc=(2, 2),
                                 unscanned_sites=(), pkg_results=None):
    """Build a realistic four-quadrant task ledger with board_sites + packages."""
    pkg_results = pkg_results or {}
    unscanned_set = set(unscanned_sites)
    with closing(Ledger(db_path)) as ledger:
        ledger.db.execute(
            'create table board_sites(package text primary key, quadrant integer, region_row integer, '
            'region_col integer, board_row integer, board_col integer, pkg_center_mm text, listed_chips text, '
            'reference_chip text, skip_reason text)'
        )
        seq = 0
        for q in (1, 2, 3, 4):
            for r in range(rows_per_q):
                for c in range(cols_per_q):
                    pkg = f'{q}:{r}:{c}'
                    in_border = (r < border or r >= rows_per_q - border or c < border or c >= cols_per_q - border)
                    is_mark = (r, c) == mark_rc
                    listed = [] if (in_border or is_mark) else ['101', '102']
                    cx_mm = round(10.0 + c * 4.05, 4)
                    cy_mm = round(250.0 - r * 4.05, 4)
                    skip_reason = None
                    if not listed:
                        skip_reason = '无芯片子记录'
                    elif (q, r, c) in unscanned_set:
                        skip_reason = '缺少可用姿态：101'
                    ledger.db.execute(
                        'insert into board_sites values(?,?,?,?,?,?,?,?,?,?)',
                        (pkg, q, r, c, r, c, dumps([cx_mm, cy_mm]), dumps(listed), '101', skip_reason),
                    )
                    if listed and skip_reason is None:
                        seq += 1
                        cell = f'Package_{seq:09d}'
                        res = pkg_results.get((q, r, c), dict(
                            cell=cell, drc_count=0, connection_failure_count=0, failed_packages=0,
                            error_rectangles=0, error2_rectangles=0, min_width_um=14.5, min_spacing_um=13.5,
                        ))
                        state = (
                            'committed_with_issues'
                            if (res.get('drc_count') or res.get('connection_failure_count')
                                or res.get('failed_packages') or res.get('ws_gate_violation')
                                or res.get('ws_spec1_filled') or res.get('feasible') is False)
                            else 'committed'
                        )
                        payload = dict(cell=cell, position_um=[cx_mm * 1000.0, cy_mm * 1000.0], dies=[])
                        ledger.db.execute(
                            'insert into packages(seq,package,cell,state,result,payload) values(?,?,?,?,?,?)',
                            (seq, pkg, cell, state, dumps(res), dumps(payload)),
                        )
        ledger.set('count', seq)
        ledger.set('state', 'completed')
        if measurement_root is not None:
            ledger.set('measurement', dict(root=str(measurement_root), format='four_quadrants'))
        if ws_gate is not None:
            ledger.set('ws_gate', ws_gate)
        if panel_side is not None:
            ledger.set('panel_side', panel_side)
        if lot_id is not None:
            ledger.set('lot_id', lot_id)
        if recipe is not None:
            ledger.set('recipe', recipe)
        if machine_id is not None:
            ledger.set('machine_id', machine_id)


def _write_machine_txt(path: Path, *, device: str, lot: str, wafer: str,
                       rows: int, cols: int, border: int = 1, mark_rc=(2, 2),
                       xdies: str = '4.05', ydies: str = '4.05'):
    lines = [
        f'DEVICE:{device}',
        f'LOT:{lot}',
        f'WAFER:{wafer}',
        'FNLOC:180',
        f'ROWCT:{rows}',
        f'COLCT:{cols}',
        'BCEQU:000',
        'REFPX:0',
        'REFPY:0',
        'DUTMS:MM',
        f'XDIES:{xdies}',
        f'YDIES:{ydies}',
    ]
    for r in range(rows):
        toks = []
        for c in range(cols):
            if r < border or r >= rows - border or c < border or c >= cols - border:
                toks.append('@@@')
            elif (r, c) == mark_rc:
                toks.append('___')
            else:
                toks.append('000')
        lines.append('RowData:' + ' '.join(toks))
    path.write_bytes(('\r\n'.join(lines) + '\r\n').encode('utf-8'))


class TestV162PanelReports(unittest.TestCase):
    def test_ws_policy_records_split_width_and_spacing_flags(self):
        policy = normalize_ws_gate(dict(
            enabled=True, strategy=STRATEGY_SPEC1_FILL_ORIGINAL,
            width_um=10.0, spacing_um=8.0, spec1_width_um=9.0, spec1_spacing_um=7.0,
        ))
        ev_w = evaluate_package_ws(policy, dict(drc_count=0, failed_packages=0), min_width_um=9.5, min_spacing_um=10.0)
        self.assertTrue(ev_w['width_violated'])
        self.assertFalse(ev_w['spacing_violated'])
        self.assertTrue(ev_w['receipt']['ws_width_violated'])
        self.assertNotIn('ws_spacing_violated', ev_w['receipt'])

        ev_s = evaluate_package_ws(policy, dict(drc_count=0, failed_packages=0), min_width_um=12.0, min_spacing_um=6.5)
        self.assertFalse(ev_s['width_violated'])
        self.assertTrue(ev_s['spacing_violated'])
        self.assertTrue(ev_s['spec1_violated'])
        self.assertTrue(ev_s['receipt']['ws_spacing_violated'])
        self.assertNotIn('ws_width_violated', ev_s['receipt'])

        ev_both = evaluate_package_ws(policy, dict(drc_count=0, failed_packages=0), min_width_um=8.0, min_spacing_um=6.0)
        self.assertTrue(ev_both['width_violated'])
        self.assertTrue(ev_both['spacing_violated'])

        ev_ok = evaluate_package_ws(policy, dict(drc_count=0, failed_packages=0), min_width_um=12.0, min_spacing_um=10.0)
        self.assertFalse(ev_ok['width_violated'])
        self.assertFalse(ev_ok['spacing_violated'])
        self.assertNotIn('ws_width_violated', ev_ok['receipt'])
        self.assertNotIn('ws_spacing_violated', ev_ok['receipt'])

    def test_single_side_yield_excel_exact_template_and_synthesized_txt_maps(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = root / 'P0BJ78PQ0007-Q5.dshift.json'
            proj.write_text(json.dumps({'gds_path': 'a.gds', 'parameters': {}}), encoding='utf-8')
            meas_dir = root / 'RealDataAnalyse' / 'Excel' / 'P26A12190001-A'
            meas_dir.mkdir(parents=True)
            out_oas = root / 'RealDataAnalyse' / 'Output' / 'P26A12190001-A.oas'
            out_oas.parent.mkdir(parents=True)
            out_oas.write_bytes(b'dummy')
            db = root / 'RealDataAnalyse' / 'Tasks' / 'task.sqlite'
            db.parent.mkdir(parents=True)

            # 6x6 per quadrant, border=1 -> 4x4=16 interior, minus 1 mark at (2,2) -> 15 valid dies per quadrant (60 total).
            ws_gate = normalize_ws_gate(dict(enabled=True, strategy=STRATEGY_NONE, width_um=10.0, spacing_um=8.0))
            pkg_results = {
                # Q1: 1 width fail (1,1), 1 spacing fail (1,2), 1 offset/conn fail (1,3) -> 12 compliant / 15 valid (1 unscanned at (1,4) -> 14 scanned, 1 unscanned, 11 compliant)
                (1, 1, 1): dict(drc_count=0, failed_packages=0, min_width_um=9.2, min_spacing_um=11.0, ws_gate_violation=True, ws_width_violated=True),
                (1, 1, 2): dict(drc_count=0, failed_packages=0, min_width_um=11.5, min_spacing_um=7.1, ws_gate_violation=True, ws_spacing_violated=True),
                (1, 1, 3): dict(drc_count=1, connection_failure_count=1, failed_packages=1, min_width_um=12.0, min_spacing_um=11.0),
                # Q2: 1 both width+spacing fail (2,1) -> width_over=1, spacing_over=1, compliant=14, fail=1 (no double-count in fail!)
                (2, 2, 1): dict(drc_count=1, failed_packages=0, min_width_um=8.5, min_spacing_um=6.5, ws_gate_violation=True, ws_width_violated=True, ws_spacing_violated=True),
                # Q3: 1 backend DRC width fail via drc_issues (without ws_gate flags)
                (3, 1, 1): dict(drc_count=1, failed_packages=0, drc_issues=[dict(kind='线宽不足')]),
                # Q4: 1 backend DRC short/space fail via drc_kinds
                (4, 1, 1): dict(drc_count=1, failed_packages=0, drc_kinds=['异网短接']),
            }
            _create_four_quadrant_ledger(
                db, measurement_root=meas_dir, ws_gate=ws_gate,
                unscanned_sites=[(1, 1, 4)], pkg_results=pkg_results,
            )
            ts = datetime(2026, 10, 10, 11, 46, 19)
            res = panel_reports.export_panel_reports(db, out_oas, project_path=proj, inspection_time=ts)

            # Single-side A only: 1 Excel + 4 TXT maps (001..004, NEVER 011..014!)
            self.assertEqual(res['side'], 'A')
            self.assertEqual(res['lot_id'], 'P26A12190001')
            self.assertEqual(res['recipe'], 'P0BJ78PQ0007-Q5')
            self.assertEqual(res['machine_id'], '')
            excel_p = Path(res['yield_excel'])
            self.assertEqual(excel_p.name, 'P26A12190001-A.xlsx')
            self.assertEqual(excel_p.parent, out_oas.parent)
            self.assertEqual(
                [Path(p).name for p in res['txt_maps']],
                ['P26A1219001.txt', 'P26A1219002.txt', 'P26A1219003.txt', 'P26A1219004.txt'],
            )
            # Yield Excel must NEVER be misclassified as a Supplement Mode ERROR/compensation table!
            self.assertIsNone(classify_supplement_table(excel_p))

            # Verify exact 62x8 template layout, merges, headers, blank Machine ID, and arithmetic!
            wb = openpyxl.load_workbook(excel_p, data_only=False)
            self.assertEqual(wb.sheetnames, ['Sheet1'])
            ws = wb['Sheet1']
            self.assertEqual(ws.max_row, 62)
            self.assertEqual(ws.max_column, 8)
            self.assertEqual(
                sorted(str(m) for m in ws.merged_cells.ranges),
                sorted(['A1:H1', 'A2:B2', 'C2:H2', 'C3:H3', 'C15:H15', 'C27:H27', 'C39:H39', 'C51:H51']),
            )
            self.assertEqual(ws['A1'].value, '扫描良率')
            self.assertEqual(ws['A2'].value, '扫描信息')
            self.assertEqual(ws['C2'].value, '良率信息')
            self.assertEqual(ws['A3'].value, 'Inspection Date')
            self.assertEqual(ws['B3'].value, ts)
            self.assertEqual(ws['A4'].value, 'Recipe')
            self.assertEqual(ws['B4'].value, 'P0BJ78PQ0007-Q5')
            self.assertEqual(ws['A5'].value, 'Lotid')
            self.assertEqual(ws['B5'].value, 'P26A12190001')
            self.assertEqual(ws['A6'].value, 'Machine ID')
            self.assertIsNone(ws['B6'].value)  # Missing info left blank!

            # Summary block A1A2A3A4 (rows 3..14): 60 valid = 59 scanned + 1 unscanned;
            # offset=1, width=3 (Q1, Q2, Q3), spacing=3 (Q1, Q2, Q4), compliant=53 (59 - 6 affected pkgs)
            self.assertEqual(ws['C3'].value, 'A1A2A3A4')
            self.assertEqual(ws['C4'].value, '卡线宽线间距')
            self.assertEqual(ws['C5'].value, '扫描DIE数')
            self.assertEqual(ws['D5'].value, 59)
            self.assertEqual(ws['C6'].value, '未扫描Die数')
            self.assertEqual(ws['D6'].value, 1)
            self.assertEqual(ws['E7'].value, '偏移超规数')
            self.assertEqual(ws['F7'].value, 1)
            self.assertEqual(ws['E8'].value, '线宽超规数')
            self.assertEqual(ws['F8'].value, 3)
            self.assertEqual(ws['E9'].value, '线间距超规数')
            self.assertEqual(ws['F9'].value, 3)
            self.assertEqual(ws['E10'].value, '偏移+线宽+线间距合规数')
            self.assertEqual(ws['F10'].value, 53)
            self.assertEqual(ws['C11'].value, '总成功数')
            self.assertEqual(ws['D11'].value, 53)
            self.assertEqual(ws['C12'].value, '总失败数')
            self.assertEqual(ws['D12'].value, 7)  # 6 non-compliant + 1 unscanned
            self.assertAlmostEqual(ws['D13'].value, round(53 * 100 / 60, 2))
            self.assertAlmostEqual(ws['D14'].value, round(7 * 100 / 60, 2))

            # Q1 block (rows 15..26): 14 scanned, 1 unscanned, offset=1, width=1, space=1, ok=11, fail=4
            self.assertEqual(ws['C15'].value, 'A1')
            self.assertEqual(ws['D17'].value, 14)
            self.assertEqual(ws['D18'].value, 1)
            self.assertEqual(ws['F19'].value, 1)
            self.assertEqual(ws['F20'].value, 1)
            self.assertEqual(ws['F21'].value, 1)
            self.assertEqual(ws['F22'].value, 11)
            self.assertEqual(ws['D23'].value, 11)
            self.assertEqual(ws['D24'].value, 4)
            self.assertEqual(ws['C25'].value, 'A1良率%')
            self.assertEqual(ws['C26'].value, 'A1不良率%')
            # Q2 block (rows 27..38): 15 scanned, 0 unscanned, width=1, space=1 (same die), ok=14, fail=1!
            self.assertEqual(ws['F32'].value, 1)
            self.assertEqual(ws['F33'].value, 1)
            self.assertEqual(ws['F34'].value, 14)
            self.assertEqual(ws['D35'].value, 14)
            self.assertEqual(ws['D36'].value, 1)
            wb.close()

            # Verify TXT Map #1 (CRLF, exact 12-line header, 053/054/___/@@@/000 tokens!)
            raw1 = (out_oas.parent / 'P26A1219001.txt').read_bytes()
            self.assertIn(b'\r\n', raw1)
            lines1 = raw1.decode('utf-8').splitlines()
            self.assertEqual(lines1[:12], [
                'DEVICE:P0BJ78PQ0007-Q5',
                'LOT:P26A12190001',
                'WAFER:P26A12190001-A',
                'FNLOC:180',
                'ROWCT:6',
                'COLCT:6',
                'BCEQU:000',
                'REFPX:0',
                'REFPY:0',
                'DUTMS:MM',
                'XDIES:4.05',
                'YDIES:4.05',
            ])
            grid1 = [ln[len('RowData:'):].split(' ') for ln in lines1[12:]]
            self.assertEqual(len(grid1), 6)
            self.assertTrue(all(len(r) == 6 for r in grid1))
            self.assertEqual(grid1[0], ['@@@'] * 6)
            self.assertEqual(grid1[1][1], '053')  # width fail
            self.assertEqual(grid1[1][2], '054')  # spacing fail
            self.assertEqual(grid1[1][3], '000')  # non-W/S shift fail keeps 000 per spec
            self.assertEqual(grid1[1][4], '___')  # unscanned site
            self.assertEqual(grid1[2][2], '___')  # alignment mark slot inside active bbox
            self.assertEqual(grid1[3][3], '000')  # valid pass

            # Verify TXT Map #4 (Q4 spacing short -> 054)
            lines4 = (out_oas.parent / 'P26A1219004.txt').read_text(encoding='utf-8').splitlines()
            grid4 = [ln[len('RowData:'):].split(' ') for ln in lines4[12:]]
            self.assertEqual(grid4[1][1], '054')

    def test_side_b_machine_txt_map_overlay_preserves_codes_and_outputs_only_side_b(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            meas_dir = root / 'RealDataAnalyse' / 'Excel' / 'P26A12190001-B'
            meas_dir.mkdir(parents=True)
            # Put BOTH Side A (001..004) and Side B (011..014) machine TXT maps in input dir!
            # Add a 2-cell @@@ border in input TXT maps (8x8 total) while board_sites has 4x4 (0..3) active!
            for q in (1, 2, 3, 4):
                _write_machine_txt(
                    meas_dir / f'P26A121900{q}.txt',
                    device='P0BJ78PQ0007-Q5', lot='P26A12190001', wafer='P26A12190001-A',
                    rows=8, cols=8, border=2, mark_rc=(3, 3),
                )
                _write_machine_txt(
                    meas_dir / f'P26A121901{q}.txt',
                    device='P0BJ78PQ0007-Q5', lot='P26A12190001', wafer='P26A12190001-B',
                    rows=8, cols=8, border=2, mark_rc=(3, 3),
                )
            # Inject a custom machine code '099' at (2, 4) in Side B Q1 to verify non-violating codes stay intact!
            p_b1 = meas_dir / 'P26A1219011.txt'
            b1_lines = p_b1.read_text(encoding='utf-8').splitlines()
            row2 = b1_lines[12 + 2][len('RowData:'):].split(' ')
            row2[4] = '099'
            b1_lines[12 + 2] = 'RowData:' + ' '.join(row2)
            p_b1.write_bytes(('\r\n'.join(b1_lines) + '\r\n').encode('utf-8'))

            out_oas = root / 'RealDataAnalyse' / 'Output' / 'P26A12190001-B.oas'
            out_oas.parent.mkdir(parents=True)
            out_oas.write_bytes(b'dummy')
            db = root / 'RealDataAnalyse' / 'Tasks' / 'task_b.sqlite'
            db.parent.mkdir(parents=True)

            # board_sites has 4x4 active region (no border -> 0..3) while input TXT map has 8x8 with border=2 (active 2..5)!
            # Offset alignment must automatically map board_sites (0,0) -> TXT map (2,2) and (0,1) -> TXT map (2,3)!
            _create_four_quadrant_ledger(
                db, measurement_root=meas_dir, rows_per_q=4, cols_per_q=4, border=0, mark_rc=(1, 1),
                pkg_results={
                    (1, 0, 0): dict(drc_count=0, failed_packages=0, ws_width_violated=True, ws_gate_violation=True),
                    (1, 0, 1): dict(drc_count=0, failed_packages=0, ws_spacing_violated=True, ws_gate_violation=True),
                },
            )
            res = panel_reports.export_panel_reports(db, out_oas)
            self.assertEqual(res['side'], 'B')
            self.assertEqual(Path(res['yield_excel']).name, 'P26A12190001-B.xlsx')
            # Strictly Side B only (011..014), NEVER Side A (001..004)!
            self.assertEqual(
                [Path(p).name for p in res['txt_maps']],
                ['P26A1219011.txt', 'P26A1219012.txt', 'P26A1219013.txt', 'P26A1219014.txt'],
            )
            out_b1 = (out_oas.parent / 'P26A1219011.txt').read_text(encoding='utf-8').splitlines()
            self.assertEqual(out_b1[2], 'WAFER:P26A12190001-B')
            self.assertEqual(out_b1[4], 'ROWCT:8')
            self.assertEqual(out_b1[5], 'COLCT:8')
            g = [ln[len('RowData:'):].split(' ') for ln in out_b1[12:]]
            self.assertEqual(g[0][0], '@@@')   # border untouched
            self.assertEqual(g[2][2], '053')   # board_sites (0,0) auto-aligned to (2,2)
            self.assertEqual(g[2][3], '054')   # board_sites (0,1) auto-aligned to (2,3)
            self.assertEqual(g[2][4], '099')   # custom machine code preserved!
            self.assertEqual(g[3][3], '___')   # mark slot preserved!

    def test_non_quadrant_panel_and_runner_publish_integration(self):
        from test_realdata_errors import MixedService
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            paths = generate_example(root, count=4, die_count=2, pitch=(4050.0, 4050.0))
            db = root / 'run.sqlite'
            import_files(paths, db, 2, 2, threading.Event())
            out_oas = root / 'Output' / 'demo_panel.oas'
            service = MixedService(root)
            res = Runner(db, root / 'ipc.json', root / 'case.json', out_oas, transport=service).run()
            self.assertEqual(res['state'], 'completed')
            self.assertTrue(Path(res['yield_excel']).is_file())
            self.assertEqual(len(res['txt_maps']), 1)
            self.assertTrue(Path(res['txt_maps'][0]).is_file())
            self.assertEqual(
                sorted(p.name for p in out_oas.parent.iterdir()),
                ['demo_panel.oas', 'demo_panel.xlsx', 'demo_panel_001.txt', 'demo_panel_ERROR.xlsx'],
            )
            wb = openpyxl.load_workbook(res['yield_excel'], data_only=False)
            ws = wb['Sheet1']
            self.assertEqual(ws['D5'].value, 4)    # scanned
            self.assertEqual(ws['D6'].value, 0)    # unscanned
            self.assertEqual(ws['D11'].value, 3)   # pass
            self.assertEqual(ws['D12'].value, 1)   # fail (MixedService fails pkg #2)
            # Non-quadrant run leaves A1..A4 numeric cells blank (no fake quadrant split!)
            self.assertIsNone(ws['D17'].value)
            self.assertIsNone(ws['B6'].value)
            wb.close()
            txt_lines = Path(res['txt_maps'][0]).read_text(encoding='utf-8').splitlines()
            self.assertEqual(txt_lines[10], 'XDIES:4.05')

    def test_audit_regressions_side_isolation_dedup_border_sanitize_drc_kinds_and_interrupt(self):
        from datetime import timezone
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            parent_dir = root / 'RealDataAnalyse' / 'Excel'
            meas_b = parent_dir / 'P26A12190001-B'
            meas_b.mkdir(parents=True)
            # P1-2: Side A maps exist in parent Excel/ while Side B has NO input maps -> MUST NOT leak Side A!
            for q in (1, 2, 3, 4):
                _write_machine_txt(
                    parent_dir / f'P26A121900{q}.txt',
                    device='OTHER-DEV', lot='P26A12190001', wafer='P26A12190001-A',
                    rows=6, cols=6, border=1, mark_rc=(2, 2),
                )
            out_b = root / 'RealDataAnalyse' / 'Output' / 'P26A12190001-B.oas'
            out_b.parent.mkdir(parents=True)
            out_b.write_bytes(b'dummy')
            db_b = root / 'RealDataAnalyse' / 'Tasks' / 'task_b_iso.sqlite'
            db_b.parent.mkdir(parents=True)
            # P2-5: Truncated drc_issues (only keepout) + full drc_kinds (contains 线宽不足) -> MUST detect width_over!
            _create_four_quadrant_ledger(
                db_b, measurement_root=meas_b,
                pkg_results={
                    (1, 1, 1): dict(
                        drc_count=2, failed_packages=0,
                        drc_issues=[dict(kind='芯片间机械净距不足')],
                        drc_kinds=['芯片间机械净距不足', '线宽不足'],
                    ),
                },
            )
            # P2-6: timezone-aware timestamp + illegal XML/formula/filename chars in metadata
            res_b = panel_reports.export_panel_reports(
                db_b, out_b, inspection_time=datetime(2026, 12, 23, 10, 0, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(res_b['side'], 'B')
            self.assertEqual(
                [Path(p).name for p in res_b['txt_maps']],
                ['P26A1219011.txt', 'P26A1219012.txt', 'P26A1219013.txt', 'P26A1219014.txt'],
            )
            self.assertEqual(res_b['summary']['width_over'], 1)
            self.assertEqual(res_b['summary']['offset_over'], 1)
            b1_lines = (out_b.parent / 'P26A1219011.txt').read_text(encoding='utf-8').splitlines()
            self.assertEqual(b1_lines[2], 'WAFER:P26A12190001-B')
            self.assertEqual(b1_lines[12 + 1][len('RowData:'):].split()[1], '053')

            # P1-3: Duplicate TXT map in parent dir must NEVER spill into Q2 and overwrite Q1!
            sub_a = parent_dir / 'P26A12190001-A'
            sub_a.mkdir(parents=True)
            _write_machine_txt(
                sub_a / 'P26A1219001.txt',
                device='DEV-A', lot='P26A12190001', wafer='P26A12190001-A',
                rows=6, cols=6, border=1, mark_rc=(2, 2),
            )
            found_a = panel_reports.discover_input_txt_maps([sub_a, parent_dir], preferred_side='A', preferred_lot='P26A12190001')
            self.assertEqual([m['name'] for m in found_a], ['P26A1219001.txt'])

            # P1-4 + P2-8: Non-quadrant bordered input TXT map (with multi-space separators) aligns cleanly!
            nq_dir = root / 'nonq'
            nq_dir.mkdir()
            nq_map = nq_dir / 'NQ_001.txt'
            # 4x4 grid with 1-cell @@@ border -> 2x2 active region at rows 1..2, cols 1..2, double-spaced tokens!
            nq_map.write_bytes(('\r\n'.join([
                'DEVICE:DEV', 'LOT:LOT/X:1', 'WAFER:LOT/X:1-A', 'FNLOC:180',
                'ROWCT:4', 'COLCT:4', 'BCEQU:000', 'REFPX:0', 'REFPY:0', 'DUTMS:MM',
                'XDIES:4.05', 'YDIES:4.05',
                'RowData:@@@  @@@  @@@  @@@',
                'RowData:@@@  000  000  @@@',
                'RowData:@@@  000  000  @@@',
                'RowData:@@@  @@@  @@@  @@@',
            ]) + '\r\n').encode('utf-8'))
            db_nq = nq_dir / 'nq.sqlite'
            with closing(Ledger(db_nq)) as ledger:
                coords = [(0.0, 4050.0), (4050.0, 4050.0), (0.0, 0.0), (4050.0, 0.0)]
                for idx, (x, y) in enumerate(coords, 1):
                    res_p = dict(ws_width_violated=True, ws_gate_violation=True) if idx == 1 else dict(drc_count=0)
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,state,result,payload) values(?,?,?,?,?,?)',
                        (idx, f'P{idx}', f'Package_{idx:09d}', 'committed_with_issues' if idx == 1 else 'committed',
                         dumps(res_p), dumps(dict(cell=f'Package_{idx:09d}', position_um=[x, y], dies=[]))),
                    )
                ledger.set('measurement', dict(root=str(nq_dir)))
                ledger.set('recipe', '=CMD()\x07Bad')
                ledger.set('machine_id', '=SUM(A1)')
                ledger.set('count', 4)
            out_nq = nq_dir / 'Output' / 'nq.oas'
            out_nq.parent.mkdir()
            out_nq.write_bytes(b'dummy')
            res_nq = panel_reports.export_panel_reports(db_nq, out_nq)
            self.assertTrue(Path(res_nq['yield_excel']).is_file())
            self.assertNotIn('/', Path(res_nq['yield_excel']).name)
            self.assertNotIn(':', Path(res_nq['yield_excel']).name)
            wb_nq = openpyxl.load_workbook(res_nq['yield_excel'], data_only=False)
            ws_nq = wb_nq['Sheet1']
            self.assertEqual(ws_nq['B4'].data_type, 's')
            self.assertEqual(ws_nq['B4'].value, '=CMD()Bad')
            self.assertEqual(ws_nq['B6'].data_type, 's')
            self.assertEqual(ws_nq['B6'].value, '=SUM(A1)')
            wb_nq.close()
            # Top-left package (0,0) in 2x2 active region must map to (1,1) inside the 4x4 @@@-bordered TXT map!
            nq_out_lines = Path(res_nq['txt_maps'][0]).read_text(encoding='utf-8').splitlines()
            nq_grid = [ln[len('RowData:'):].split() for ln in nq_out_lines[12:]]
            self.assertEqual(nq_grid[0], ['@@@', '@@@', '@@@', '@@@'])
            self.assertEqual(nq_grid[1], ['@@@', '053', '000', '@@@'])
            self.assertEqual(nq_grid[2], ['@@@', '000', '000', '@@@'])

            # P2-7: InterruptedError during save must propagate, never swallowed as OSError lock fallback!
            stop_ev = threading.Event()
            stop_ev.set()
            with self.assertRaises(InterruptedError):
                panel_reports.export_panel_reports(db_nq, out_nq, stop=stop_ev)


class TestV162GeometryAndOutputPerformance(unittest.TestCase):
    def test_dbu_cached_rel_delta_has_zero_ulp_drift_on_touching_boundary(self):
        # P1-1 regression: base_x=100002, rel_x=107, grid=0.001 caused 1-ULP float64 drift when
        # shifting in µm ((rel*grid)+(base*grid) != (rel+base)*grid); DBU cache + single-step transform is exact!
        grid = 0.001
        rel_b = np.array([[0, 0], [107, 0], [107, 50], [107, 100], [0, 100]], dtype=np.int64)
        rel_a = np.array([[0, 0], [107, 0], [108, 50], [107, 100], [0, 100]], dtype=np.int64)
        base = np.array([100002, 0], dtype=np.int64)
        rel_delta = result_geometry._cached_rel_delta_dbu(rel_b.tobytes(), rel_a.tobytes(), True)
        self.assertIsNotNone(rel_delta)
        delta = result_geometry._shift_scale_delta(rel_delta, base, grid)
        # Exact neighbor boundary at global x = (100002 + 107) * 0.001 touching the original edge!
        gx = (100002 + 107) * grid
        nbr = shapely.LinearRing([(gx, 0.0), (gx + 0.05, 0.0), (gx + 0.05, 0.1), (gx, 0.1)])
        self.assertTrue(delta.intersects(nbr) or delta.distance(nbr) <= 1e-9)
    def test_optimized_boundary_optimizer_matches_tol_and_preserves_topology_on_real_sh22(self):
        gds_path = Path(__file__).resolve().parents[1] / 'Jobs' / 'SH22_四象限验证' / 'sh22_quadrants.gds'
        if not gds_path.is_file():
            self.skipTest('SH22 sample GDS not available')
        lib = gdstk.read_gds(str(gds_path))
        polys = lib.top_level()[0].get_polygons()
        grid = lib.precision / lib.unit
        cfg = boundary_optimizer.OptimizeConfig(tolerance_um=0.05, corner_angle_deg=20.0)
        tol_dbu = cfg.tolerance_um / grid

        checked = 0
        reduced = 0
        for pl in polys:
            if len(pl.points) <= 4:
                continue
            pts = pl.points.copy()
            if pl.layer == 2:
                pts[:, 0] += 0.13 * (pts[:, 0] / max(1.0, abs(pts[:, 0]).max()))
            xy = np.rint(pts / grid).astype(np.int64)
            res = boundary_optimizer.optimize_ring(xy, tol_dbu, cfg)
            checked += 1
            if res.changed:
                reduced += 1
                self.assertLessEqual(res.max_offset_dbu, tol_dbu + 1e-5)
                self.assertGreaterEqual(len(res.pts), 3)
                # Verify same winding sign and valid polygon when original was valid
                a0 = boundary_optimizer._signed_area2(xy)
                a1 = boundary_optimizer._signed_area2(res.pts)
                self.assertEqual(a0 > 0, a1 > 0)
        self.assertGreater(checked, 50)
        self.assertGreater(reduced, 10)

    def test_changed_edge_component_bboxes_blocks_touching_fillet_but_allows_distant_neighbor(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src = td / 'in.oas'
            dst = td / 'out.oas'
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            pkg = lib.new_cell('Package_000000001')

            # Build a dense curved bar at y=[0..20] whose arc is on the right side (x~100..120),
            # while the left side (x=0) is a straight vertical edge.
            ang = np.linspace(-np.pi / 2, np.pi / 2, 40)
            arc = np.column_stack([100.0 + 10.0 * np.cos(ang), 10.0 + 10.0 * np.sin(ang)])
            bar = np.vstack([[[0.0, 0.0]], arc, [[0.0, 20.0]]])

            # Case 1 (SAFE): neighbor touches the UNCHANGED left edge (x=0), far from modified right arc!
            nbr_left = np.array([[-20.0, 0.0], [0.0, 0.0], [0.0, 20.0], [-20.0, 20.0]])
            pkg.add(gdstk.Polygon(bar, layer=2, datatype=0))
            pkg.add(gdstk.Polygon(nbr_left, layer=2, datatype=0))

            # Case 2 (BLOCKED): duplicate bar shifted up by 100 um, with a neighbor literally touching
            # the apex of the modified arc at x=110.0!
            bar2 = bar + np.array([0.0, 100.0])
            nbr_arc = np.array([[110.0, 105.0], [130.0, 105.0], [130.0, 115.0], [110.0, 115.0]])
            pkg.add(gdstk.Polygon(bar2, layer=2, datatype=0))
            pkg.add(gdstk.Polygon(nbr_arc, layer=2, datatype=0))

            top.add(gdstk.Reference(pkg, origin=(0.0, 0.0)))
            lib.write_oas(str(src), compression_level=1, detect_rectangles=True, detect_trapezoids=False, validation=None)

            opts = result_geometry.settings(optimize_drawing=True, tolerance_um=0.2, compact=True, level=6, share_fixed_rdl=False)
            result_geometry.rewrite(src, dst, opts, False, (), None, True, {}, threading.Event())
            out = gdstk.read_oas(str(dst))
            out_pkg = out['Package_000000001']
            # Sort bars by min-y: bar1 (y~0) MUST be simplified; bar2 (y~100) touches neighbor at arc -> protected!
            l2 = sorted((p for p in out_pkg.polygons if len(p.points) > 4), key=lambda p: p.bounding_box()[0][1])
            self.assertEqual(len(l2), 2)
            self.assertLess(len(l2[0].points), len(bar))     # safe far-from-seam simplification succeeded
            self.assertEqual(len(l2[1].points), len(bar2))   # touching-arc neighbor strictly protected!

    def test_batched_flatten_preserves_exact_geometry_and_shared_cells(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            src = td / 'hier.oas'
            dst = td / 'flat.oas'
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            shared = lib.new_cell('RDA_LAYER_0')
            shared.add(gdstk.rectangle((0, 0), (10, 10), layer=2, datatype=0))
            for i in range(12):
                c = lib.new_cell(f'Package_{i + 1:09d}')
                c.add(gdstk.rectangle((0, 0), (5, 5), layer=1, datatype=0))
                c.add(gdstk.Reference(shared, origin=(2.0, 3.0)))
                c.add(gdstk.Label(f'L{i}', (1.0, 1.0), layer=10, texttype=0))
                top.add(gdstk.Reference(c, origin=(i * 100.0, i * 50.0)))
            lib.write_oas(str(src), compression_level=1, detect_rectangles=True, detect_trapezoids=False, validation=None)

            backend_template.merge_templates_into_oas(
                src, (), dst, threading.Event(), flatten_packages=True, level=6, compact=True,
            )
            out = gdstk.read_oas(str(dst))
            out_top = out['TopCell']
            # Package_* cells dissolved; RDA_LAYER_0 shared cell preserved with 12 translated refs!
            self.assertFalse(any(c.name.startswith('Package_') for c in out.cells))
            self.assertEqual(len(out_top.polygons), 12)
            self.assertEqual(len(out_top.labels), 12)
            self.assertEqual(len(out_top.references), 12)
            self.assertEqual({r.cell_name for r in out_top.references}, {'RDA_LAYER_0'})
            origins = sorted((round(r.origin[0], 3), round(r.origin[1], 3)) for r in out_top.references)
            expected = sorted((round(i * 100.0 + 2.0, 3), round(i * 50.0 + 3.0, 3)) for i in range(12))
            self.assertEqual(origins, expected)


if __name__ == '__main__':
    unittest.main()
