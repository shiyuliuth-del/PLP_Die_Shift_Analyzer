"""Tests for V176:
End-to-end verification that non-reconstructed via (过孔) & route (线路) layers from
DieShiftWorkbench's Layer Definition (plp_layer_definition.v1) are NEVER blank in the
final panel OAS across all delivery channels, default compression/flatten modes, edge
geometries, Workbench env scoping, resume persistence, GUI display, and Headless CLI.
"""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import gdstk
import numpy as np
from openpyxl import Workbook

from die_shift_studio.startup_config import load_startup_config
from RealDataAnalyse.backend_template import merge_templates_into_oas
from RealDataAnalyse.excel import HEADERS as LEGACY_HEADERS, import_files
from RealDataAnalyse.headless import run_cli
from RealDataAnalyse.layer_def_common import (
    discover_workbench_layer_definition,
    extract_required_via_route_layers,
    inject_missing_via_route_into_g_common,
    persist_project_layer_definition,
    resolve_layer_definition,
    summarize_layer_definition,
)
from RealDataAnalyse.projects import load_folder, reload_folder_files
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger

from test_v171 import (
    _FakePanelTransport,
    _make_dshift_project,
    _sample_layer_definition,
    _world_bboxes_by_layer,
    _write_legacy_measurement_xlsx,
)


def _make_chamfered_source_gds(path):
    """Create a package with a notched/chamfered border (centroid != bbox midpoint) and multi-top cells."""
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    lib.layer_names = {
        (127, 0): ('PKG_REF', ''),
        (128, 0): ('Chip_Pos', ''),
        (10, 0): ('RDL1', ''),
        (11, 0): ('VIA1', ''),
        (12, 0): ('UBM_B', ''),
        (13, 0): ('VIA_TOP', ''),
        (14, 0): ('M3_STATIC', ''),
    }
    # Deliberately place an empty auxiliary top cell FIRST so naive tops[0] fails!
    _aux = lib.new_cell('AAA_EMPTY_AUX')
    top = lib.new_cell('REAL_PKG_TOP')
    # Notched L-shaped border in [100..1100] x [200..1200]: centroid shifts far off (600, 700)!
    notched = [
        (100.0, 200.0), (1100.0, 200.0), (1100.0, 600.0),
        (500.0, 600.0), (500.0, 1200.0), (100.0, 1200.0),
    ]
    top.add(gdstk.Polygon(notched, layer=127, datatype=0))
    top.add(gdstk.rectangle((200.0, 400.0), (450.0, 900.0), layer=128, datatype=0))
    top.add(gdstk.rectangle((650.0, 300.0), (900.0, 550.0), layer=128, datatype=0))
    top.add(gdstk.rectangle((250.0, 420.0), (850.0, 500.0), layer=10, datatype=0))
    top.add(gdstk.rectangle((300.0, 430.0), (360.0, 490.0), layer=11, datatype=0))
    # Non-reconstructed upper route 12/0 and via 13/0
    top.add(gdstk.rectangle((180.0, 700.0), (380.0, 820.0), layer=12, datatype=0))
    top.add(gdstk.rectangle((210.0, 720.0), (270.0, 780.0), layer=13, datatype=0))
    lib.write_gds(str(path))
    return path


class TestV176LayerDefDeliveryAndParsing(unittest.TestCase):
    def test_flexible_key_formats_spatial_stack_and_workbench_aliases(self):
        # Colon/comma/bare layer_key formats, string layer/datatype, and spatial_stack fallback
        ld_variants = {
            'schema': 'plp_layer_definition.v1',
            'layers': [
                {'layer_key': '12:0', 'name': 'UBM', 'function': '线路层', 'reconstruct': '不参与', 'compensation_um': 1.0},
                {'layer_key': '13,0', 'name': 'VIA_TOP', 'function': '过孔层', 'reconstruct': '不参与', 'compensation_um': -0.5},
                {'layer_key': '14', 'name': 'RDL3', 'function': '线路', 'reconstruct': '不参与'},
                {'layer': '15', 'datatype': '2', 'name': 'V3', 'function': 'via', 'reconstruct': '不参与'},
                {'layer_key': '99/0', 'name': 'MARK', 'function': '定位标记', 'reconstruct': '不参与'},
            ],
        }
        vr = extract_required_via_route_layers(ld_variants)
        self.assertEqual([r['layer_key'] for r in vr], ['12/0', '13/0', '14/0', '15/2'])
        self.assertEqual([r['function'] for r in vr], ['线路', '过孔', '线路', '过孔'])
        ld_sum = summarize_layer_definition(ld_variants)
        self.assertEqual(ld_sum['non_recon_layers'], ['12/0', '13/0', '14/0', '15/2'])

        # Fallback to spatial_stack.spatial_layers when top-level layers is omitted
        ld_spatial_only = {
            'schema': 'plp_layer_definition.v1',
            'spatial_stack': {
                'spatial_layers': [
                    {'layer_key': '20/0', 'name': 'M_TOP', 'function': '线路', 'reconstruct': '不参与', 'compensation_um': 0.5},
                    {'layer_key': '21/0', 'name': 'V_TOP', 'function': '过孔', 'reconstruct': '不参与', 'compensation_um': 0.0},
                ],
            },
        }
        vr_sp = extract_required_via_route_layers(ld_spatial_only)
        self.assertEqual([r['layer_key'] for r in vr_sp], ['20/0', '21/0'])

        # Startup JSON accepts hybrid 'layer_def' (dict or string) and 'layerdef_file' aliases without warning
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ldf = base / 'board.layerdef.json'
            ldf.write_text(json.dumps(ld_spatial_only), encoding='utf-8')
            cfg1 = base / 'c1.startup.json'
            cfg1.write_text(json.dumps({'auto_open': False, 'layer_def': 'board.layerdef.json'}), encoding='utf-8')
            parsed1 = load_startup_config('real_data', config_path=cfg1)
            self.assertEqual(parsed1.warning, '')
            self.assertEqual([r['layer_key'] for r in extract_required_via_route_layers(parsed1.layer_definition)], ['20/0', '21/0'])

            cfg2 = base / 'c2.startup.json'
            cfg2.write_text(json.dumps({'auto_open': False, 'layer_def': ld_variants}), encoding='utf-8')
            parsed2 = load_startup_config('real_data', config_path=cfg2)
            self.assertEqual(parsed2.warning, '')
            self.assertEqual(len(extract_required_via_route_layers(parsed2.layer_definition)), 4)

    def test_workbench_input_dir_env_discovery_and_cross_project_scoping(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            wb_in = base / 'stage' / 'input'
            (wb_in / 'layer_def').mkdir(parents=True)
            wb_ldf = wb_in / 'layer_def' / 'board_sideA.layerdef.json'
            wb_ldf.write_text(json.dumps(_sample_layer_definition(ubm_comp=2.0)), encoding='utf-8')

            job_a = base / 'Jobs' / 'JobA'
            job_b = base / 'Jobs' / 'JobB'
            proj_a, _, _ = _make_dshift_project(job_a, embed_layer_def=False)
            proj_b, _, _ = _make_dshift_project(job_b, embed_layer_def=False)

            env = {
                'DIE_SHIFT_WORKBENCH': '1',
                'PLP_WF_INPUT_DIR': str(wb_in),
                'PLP_WF_JOB_DIR': str(job_a),
            }
            with patch.dict(os.environ, env, clear=False):
                # Matching Workbench job discovers PLP_WF_INPUT_DIR/layer_def/*.layerdef.json
                ld_a, src_a = resolve_layer_definition(proj_a, project_root=job_a)
                self.assertIsNotNone(ld_a)
                self.assertIn('board_sideA.layerdef.json', src_a)
                self.assertEqual(len(extract_required_via_route_layers(ld_a)), 4)

                # Unrelated manual project JobB MUST NOT inherit JobA's Workbench layer_definition!
                ld_b, src_b = resolve_layer_definition(proj_b, project_root=job_b)
                self.assertIsNone(ld_b)
                self.assertEqual(src_b, '')

            # Also verify PLP_WF_LAYER_DEF_FILE (file path) & inline JSON env vars
            with patch.dict(os.environ, {'PLP_WF_LAYER_DEF_FILE': str(wb_ldf), 'PLP_WF_JOB_DIR': str(job_a)}, clear=False):
                ld_env, _, p_env = discover_workbench_layer_definition(project_root=job_a)
                self.assertIsNotNone(ld_env)
                self.assertEqual(p_env, wb_ldf.resolve())

            inline_json = json.dumps(_sample_layer_definition(ubm_comp=0.25))
            with patch.dict(os.environ, {'PLP_WF_LAYER_DEFINITION': inline_json, 'PLP_WF_JOB_DIR': str(job_a)}, clear=False):
                ld_inl, src_inl, _ = discover_workbench_layer_definition(project_root=job_a)
                self.assertIsNotNone(ld_inl)
                self.assertIn('PLP_WF_LAYER_DEFINITION', src_inl)

    def test_project_layer_def_subdirs_and_persist_newest_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'JobSub'
            proj, _, _ = _make_dshift_project(root, embed_layer_def=False)
            # Discover from <project>/layer_def/ (lowercase Workbench convention)
            ld_sub = root / 'layer_def'
            ld_sub.mkdir(parents=True)
            (ld_sub / 'lower.layerdef.json').write_text(json.dumps(_sample_layer_definition(ubm_comp=1.25)), encoding='utf-8')
            ld, src = resolve_layer_definition(proj, project_root=root)
            self.assertEqual(src, 'lower.layerdef.json')

            # Persist v1 -> v2 -> back to v1: newest file in LayerDef/ MUST always reflect the latest persisted value!
            v1 = _sample_layer_definition(ubm_comp=1.0)
            v2 = _sample_layer_definition(ubm_comp=3.0)
            p1 = persist_project_layer_definition(root, v1, filename='old.layerdef.json')
            time.sleep(0.02)
            p2 = persist_project_layer_definition(root, v2, filename='workbench.layerdef.json')
            self.assertNotEqual(p1, p2)
            time.sleep(0.02)
            # Re-persisting v1 MUST NOT skip just because older old.layerdef.json matched v1!
            p3 = persist_project_layer_definition(root, v1, filename='workbench.layerdef.json')
            self.assertEqual(p3.name, 'workbench.layerdef.json')
            ld_latest, _ = resolve_layer_definition(proj, project_root=root)
            vr = extract_required_via_route_layers(ld_latest)
            self.assertAlmostEqual(next(r['compensation_um'] for r in vr if r['layer_key'] == '12/0'), 1.0)


class TestV176GeometryAndPipelineRegressions(unittest.TestCase):
    def test_default_compress_optimize_flattened_with_column_jitter_and_notched_centroid(self):
        """Real-world default settings (create_cells=False, compress_output=True, optimize_drawing=True)
        with same-column sub-DBU X jitter AND notched border centroid != bbox midpoint!"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'JobDefault'
            root.mkdir(parents=True)
            gds_path = _make_chamfered_source_gds(root / 'notched.gds')
            proj_path = root / 'demo.dshift.json'
            ldef = _sample_layer_definition(ubm_comp=1.5, via_top_comp=-0.5)
            proj_data = {
                'gds_path': gds_path.name,
                'parameters': {'min_width_um': 10.0, 'min_spacing_um': 10.0},
                'roles': {
                    '127/0': '封装边框',
                    '128/0': '芯片边框',
                    '10/0': '固定RDL',
                    '11/0': '固定过孔',
                    '12/0': '不参与',
                    '13/0': '不参与',
                },
                'layer_exports': {'10/0': True, '11/0': True, '12/0': False, '13/0': False},
            }
            proj_path.write_text(json.dumps(proj_data), encoding='utf-8')
            server_info = {
                'ready': True,
                'project': str(proj_path),
                'source': str(gds_path),
                'die_count': 2,
                'board_bounds_um': [100.0, 200.0, 1100.0, 1200.0],
                'dies': [
                    {'index': 1, 'center_um': [325.0, 650.0], 'bounds_um': [200.0, 400.0, 450.0, 900.0]},
                    {'index': 2, 'center_um': [775.0, 425.0], 'bounds_um': [650.0, 300.0, 900.0, 550.0]},
                ],
            }
            # Two packages in same column with sub-DBU X jitter (999.9999 vs 1000.0001 both quantize to 1000.000!)
            positions = ((999.9999, 2000.0), (1000.0001, 0.0), (2500.0, 0.0), (2500.0, 2000.0))
            rda_dir = root / 'RealDataAnalyse'
            excel_dir = rda_dir / 'Excel'
            excel_dir.mkdir(parents=True)
            rows = [(f'P_{i + 1}', 0.4, -0.3, 0.0, px, py) for i, (px, py) in enumerate(positions)]
            d1, d2 = excel_dir / 'DIE1.xlsx', excel_dir / 'DIE2.xlsx'
            _write_legacy_measurement_xlsx(d1, 1, rows)
            _write_legacy_measurement_xlsx(d2, 2, rows)
            db_path = rda_dir / 'Tasks' / 'task.sqlite'
            import_files([str(d1), str(d2)], db_path, 2, 1, threading.Event(), lambda _: None)
            out_oas = rda_dir / 'Output' / 'default_flat.oas'

            for backend in ('DieShiftAnalyze', 'DieWarpStudio'):
                with self.subTest(backend=backend):
                    out_i = rda_dir / 'Output' / f'{backend}_flat.oas'
                    db_i = rda_dir / 'Tasks' / f'{backend}.sqlite'
                    import_files([str(d1), str(d2)], db_i, 2, 1, threading.Event(), lambda _: None)
                    tr = _FakePanelTransport(proj_path, server_info, backend=backend, emit_g_common=True)
                    res = Runner(
                        db_i, root / 'ep.json', proj_path, out_i,
                        workers=1, transport=tr,
                        create_cells=False, compress_output=True,
                        result_options=dict(optimize_drawing=True, compact=True, level=6, share_fixed_rdl=False),
                        layer_definition=ldef,
                        backend=backend,
                    ).run()
                    self.assertEqual(res['state'], 'completed')
                    self.assertEqual(res['injected_common_layers'], ['12/0', '13/0'])

                    lib, top, bboxes = _world_bboxes_by_layer(out_i)
                    # Source 12/0 is (180,700)-(380,820), board_origin=(100,200) -> local (80,500)-(280,620), comp=+1.5
                    exp_12 = sorted([
                        (round(px + 80.0 - 1.5, 3), round(py + 500.0 - 1.5, 3),
                         round(px + 280.0 + 1.5, 3), round(py + 620.0 + 1.5, 3))
                        for px, py in positions
                    ])
                    exp_13 = sorted([
                        (round(px + 110.0 + 0.5, 3), round(py + 520.0 + 0.5, 3),
                         round(px + 170.0 - 0.5, 3), round(py + 580.0 - 0.5, 3))
                        for px, py in positions
                    ])
                    self.assertEqual(bboxes.get((12, 0), []), exp_12)
                    self.assertEqual(bboxes.get((13, 0), []), exp_13)
                    # Must inject INTO existing G_COMMON (not create redundant G_COMMON_STATIC!)
                    cell_names = {c.name for c in lib.cells}
                    self.assertIn('G_COMMON', cell_names)
                    self.assertNotIn('G_COMMON_STATIC', cell_names)

    def test_template_subcell_does_not_poison_missing_layer_detection(self):
        """A template subcell with an arbitrary name containing layer 12/0 must NEVER prevent
        injecting layer 12/0 into G_COMMON for measured packages."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'JobTplSub'
            proj_path, _, info = _make_dshift_project(root, embed_layer_def=True)
            ld, _ = resolve_layer_definition(proj_path, project_root=root)
            req = extract_required_via_route_layers(ld)

            in_oas = root / 'with_tpl_sub.oas'
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            # Template hierarchy: G_TEMPLATE -> SUB_FIDUCIAL_RING (arbitrary non-G_TEMPLATE name with 12/0 copper!)
            sub_tpl = lib.new_cell('SUB_FIDUCIAL_RING')
            sub_tpl.add(gdstk.rectangle((-500.0, -500.0), (-400.0, -400.0), layer=12, datatype=0))
            g_tpl = lib.new_cell('G_TEMPLATE')
            g_tpl.add(gdstk.Reference(sub_tpl))
            top.add(gdstk.Reference(g_tpl))

            p1 = lib.new_cell('Package_1')
            p1.add(gdstk.rectangle((250.0, 500.0), (850.0, 620.0), layer=10, datatype=0))
            p1.add(gdstk.rectangle((300.0, 530.0), (360.0, 590.0), layer=11, datatype=0))
            top.add(gdstk.Reference(p1, origin=(-100.0, -200.0)))
            lib.write_oas(str(in_oas))

            out_oas = root / 'fixed_tpl_sub.oas'
            stats = merge_templates_into_oas(
                in_oas, [], out_oas, threading.Event(),
                extra_common_injector=lambda olib, otop: inject_missing_via_route_into_g_common(
                    olib, otop, proj_path, info, req,
                    surviving_package_positions={'Package_1': (0.0, 0.0)},
                    layer_definition=ld,
                ),
            )
            self.assertEqual(stats['injected_common_layers'], ['12/0', '13/0'])
            _, _, bboxes = _world_bboxes_by_layer(out_oas)
            # 1 polygon from template SUB_FIDUCIAL_RING + 1 injected polygon for Package_1 = 2 total on 12/0!
            self.assertEqual(len(bboxes.get((12, 0), [])), 2)
            self.assertEqual(len(bboxes.get((13, 0), [])), 1)

    def test_secondary_source_drawing_fallback_and_all_g_nominal_bypass(self):
        """Missing layer in filtered Stage-2 GDS is recovered from layer_definition['source_drawing'],
        and 100%-nominal G_NOMINAL OAS gets injected cleanly without duplicate G_COMMON."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'JobSecSrc'
            # Primary drawing intentionally omits 12/0 and 13/0
            proj_path, _, info = _make_dshift_project(root, embed_layer_def=False, include_non_recon_geom=False)
            # Full original drawing at shifted origin (500, 600) has 12/0 and 13/0!
            full_oas = root / 'full_master.oas'
            flib = gdstk.Library(unit=1e-6, precision=1e-9)
            flib.layer_names = {(127, 0): ('PKG_REF', ''), (12, 0): ('UBM_FULL', ''), (13, 0): ('VIA_FULL', '')}
            ftop = flib.new_cell('MASTER_TOP')
            ftop.add(gdstk.rectangle((500.0, 600.0), (1500.0, 1600.0), layer=127, datatype=0))
            # Local coords (300..500, 600..700) relative to (500, 600) -> (800..1000, 1200..1300)
            ftop.add(gdstk.rectangle((800.0, 1200.0), (1000.0, 1300.0), layer=12, datatype=0))
            ftop.add(gdstk.rectangle((850.0, 1220.0), (910.0, 1280.0), layer=13, datatype=0))
            flib.write_oas(str(full_oas))

            ldef = _sample_layer_definition(ubm_comp=0.0, via_top_comp=0.0)
            ldef['source_drawing'] = str(full_oas)
            req = extract_required_via_route_layers(ldef)

            # Build all-G_NOMINAL legacy bypass OAS (no Package_* cells on TopCell!)
            in_oas = root / 'all_nominal.oas'
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            gnom = lib.new_cell('G_NOMINAL')
            gnom.add(gdstk.rectangle((250.0, 500.0), (850.0, 620.0), layer=10, datatype=0))
            gnom.add(gdstk.rectangle((300.0, 530.0), (360.0, 590.0), layer=11, datatype=0))
            top.add(gdstk.Reference(gnom, origin=(-100.0, -200.0)))
            top.add(gdstk.Reference(gnom, origin=(1400.0, -200.0)))
            lib.write_oas(str(in_oas))

            out_oas = root / 'all_nominal_out.oas'
            stats = merge_templates_into_oas(
                in_oas, [], out_oas, threading.Event(),
                extra_common_injector=lambda olib, otop: inject_missing_via_route_into_g_common(
                    olib, otop, proj_path, info, req,
                    surviving_package_positions={'Package_1': (0.0, 0.0), 'Package_2': (1500.0, 0.0)},
                    layer_definition=ldef,
                    project_root=root,
                ),
            )
            self.assertEqual(stats['injected_common_layers'], ['12/0', '13/0'])
            out_lib, _, bboxes = _world_bboxes_by_layer(out_oas)
            self.assertEqual(
                bboxes.get((12, 0), []),
                [(300.0, 600.0, 500.0, 700.0), (1800.0, 600.0, 2000.0, 700.0)],
            )
            self.assertEqual(len(bboxes.get((13, 0), [])), 2)
            self.assertNotIn('G_COMMON', {c.name for c in out_lib.cells})

    def test_headless_via_workbench_input_dir_and_resume_ledger_recovery(self):
        """Headless run picks up PLP_WF_INPUT_DIR/layer_def/*.layerdef.json automatically,
        persists to LayerDef/ and ledger, and recovers on subsequent run without env vars."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            wb_in = base / 'wf_stage' / 'input'
            (wb_in / 'layer_def').mkdir(parents=True)
            (wb_in / 'layer_def' / 'sideA.layerdef.json').write_text(
                json.dumps(_sample_layer_definition(ubm_comp=1.5, via_top_comp=-0.5)), encoding='utf-8',
            )
            root = base / 'JobWB'
            positions = ((0.0, 0.0), (1500.0, 0.0))
            proj_path, _, info = _make_dshift_project(root, embed_layer_def=False)
            rda_dir = root / 'RealDataAnalyse'
            excel_dir = rda_dir / 'Excel'
            excel_dir.mkdir(parents=True)
            rows = [(f'PKG_{i + 1}', 0.5, -0.5, 0.0, px, py) for i, (px, py) in enumerate(positions)]
            d1, d2 = excel_dir / 'DIE1.xlsx', excel_dir / 'DIE2.xlsx'
            _write_legacy_measurement_xlsx(d1, 1, rows)
            _write_legacy_measurement_xlsx(d2, 2, rows)

            insp_json = base / 'insp.json'
            res_json = base / 'res.json'
            out_oas = rda_dir / 'Output' / 'wb_run.oas'

            env = {
                'DIE_SHIFT_WORKBENCH': '1',
                'PLP_WF_INPUT_DIR': str(wb_in),
                'PLP_WF_JOB_DIR': str(root),
            }
            with patch.dict(os.environ, env, clear=False):
                rc_i = run_cli(['--inspect', '--project', str(root), '--result', str(insp_json), '--quiet'])
                self.assertEqual(rc_i, 0)
                insp = json.loads(insp_json.read_text(encoding='utf-8'))
                self.assertEqual(insp['non_reconstructed_via_route_layers'], ['12/0', '13/0'])

                tr = _FakePanelTransport(proj_path, info, backend='DieWarpStudio', emit_g_common=True)
                rc = run_cli([
                    '--headless', '--action', 'import-and-run',
                    '--project', str(root),
                    '--backend', 'DieWarpStudio',
                    '--output', str(out_oas),
                    '--result', str(res_json),
                    '--quiet',
                ], transport_override=tr)
                self.assertEqual(rc, 0)
                res = json.loads(res_json.read_text(encoding='utf-8'))
                self.assertEqual(res['metrics']['injected_common_layers'], ['12/0', '13/0'])
                self.assertEqual(res['metrics']['non_reconstructed_via_route_layers'], ['12/0', '13/0'])

            # Persisted copy exists in RealDataAnalyse/LayerDef/workbench.layerdef.json AND in SQLite ledger!
            persisted = root / 'RealDataAnalyse' / 'LayerDef' / 'workbench.layerdef.json'
            self.assertTrue(persisted.is_file())
            ledger = Ledger(res['database'])
            try:
                self.assertIsInstance(ledger.get('layer_definition'), dict)
            finally:
                ledger.close()

            # Even if workbench.layerdef.json is removed and NO env vars exist, Runner recovers from SQLite ledger!
            persisted.unlink()
            db_resume = rda_dir / 'Tasks' / 'resume_only.sqlite'
            import_files([str(d1), str(d2)], db_resume, 2, 1, threading.Event(), lambda _: None)
            lg = Ledger(db_resume)
            try:
                lg.set('layer_definition', _sample_layer_definition(ubm_comp=1.5, via_top_comp=-0.5))
            finally:
                lg.close()
            out_resume = rda_dir / 'Output' / 'resumed.oas'
            tr2 = _FakePanelTransport(proj_path, info, backend='DieWarpStudio', emit_g_common=False)
            res2 = Runner(
                db_resume, root / 'ep.json', proj_path, out_resume,
                workers=1, transport=tr2, create_cells=False, compress_output=False, backend='DieWarpStudio',
            ).run()
            self.assertEqual(res2['injected_common_layers'], ['12/0', '13/0'])
            _, _, bboxes2 = _world_bboxes_by_layer(out_resume)
            self.assertEqual(len(bboxes2.get((12, 0), [])), 2)
            self.assertEqual(len(bboxes2.get((13, 0), [])), 2)

    def test_gui_layer_def_field_display_and_project_reload(self):
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'JobGuiLD'
            proj_path, _, _ = _make_dshift_project(root, embed_layer_def=False)
            ld_dir = root / 'RealDataAnalyse' / 'LayerDef'
            ld_dir.mkdir(parents=True)
            ldf = ld_dir / 'panel_A.layerdef.json'
            ldf.write_text(json.dumps(_sample_layer_definition(ubm_comp=1.5, via_top_comp=-0.5)), encoding='utf-8')

            loaded = load_folder(root)
            self.assertEqual(Path(loaded['layer_definition_file']).resolve(), ldf.resolve())
            reloaded = reload_folder_files(root)
            self.assertEqual(Path(reloaded['layer_definition_file']).resolve(), ldf.resolve())

            _app = W.QApplication.instance() or W.QApplication([])
            win = Window()
            try:
                win.project_root = root
                win.project.setText(str(proj_path))
                win.layer_def_edit.setText(str(ldf))
                win._refresh_layer_def_display(project_path=str(proj_path), log_summary=False)
                self.assertIn('12/0', win.layer_def_status.text())
                self.assertIn('13/0', win.layer_def_status.text())
                self.assertEqual(win._active_explicit_layer_definition(), str(ldf.resolve()))
            finally:
                win.close()
                win.deleteLater()
                _app.processEvents()

    def test_v176_audit_regressions(self):
        """Regression tests covering all V176 code-audit P1/P2 fixes."""
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window
        from RealDataAnalyse.projects import copy_inputs
        from RealDataAnalyse.ws_policy import build_original_cell_in_library

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # 1) Fail-closed PLP_WF_JOB_DIR (non-existent path) & tight PLP_WF_INPUT_DIR (no sibling leak!)
            wb_in = base / 'work' / 'input'
            (wb_in / 'layer_def').mkdir(parents=True)
            (wb_in / 'layer_def' / 'sideA.layerdef.json').write_text(
                json.dumps(_sample_layer_definition(ubm_comp=2.0)), encoding='utf-8',
            )
            sibling_job = base / 'work' / 'OtherSiblingJob'
            proj_sib, _, _ = _make_dshift_project(sibling_job, embed_layer_def=False)
            with patch.dict(os.environ, {
                'PLP_WF_INPUT_DIR': str(wb_in),
                'PLP_WF_JOB_DIR': str(base / 'deleted_job_dir'),
            }, clear=False):
                ld_del, _, _ = discover_workbench_layer_definition(project_root=sibling_job)
                self.assertIsNone(ld_del)
            with patch.dict(os.environ, {'PLP_WF_INPUT_DIR': str(wb_in), 'PLP_WF_JOB_DIR': ''}, clear=False):
                ld_sib, _, _ = discover_workbench_layer_definition(project_root=sibling_job)
                self.assertIsNone(ld_sib)

            # 2) Same-tick mtime bump + multi-dir shadowing + stale manifest sync (ZERO sleep!)
            job_tie = base / 'JobTie'
            proj_tie, _, _ = _make_dshift_project(job_tie, embed_layer_def=False)
            (job_tie / 'LayerDef').mkdir(parents=True)
            (job_tie / 'LayerDef' / 'aaa.layerdef.json').write_text(
                json.dumps(_sample_layer_definition(ubm_comp=9.0)), encoding='utf-8',
            )
            rda_dir_tie = job_tie / 'RealDataAnalyse'
            rda_dir_tie.mkdir(parents=True)
            (rda_dir_tie / 'RealDataAnalyse.project.json').write_text(
                json.dumps({'schema': 1, 'layer_definition_file': 'LayerDef/aaa.layerdef.json'}),
                encoding='utf-8',
            )
            persisted_tie = persist_project_layer_definition(job_tie, _sample_layer_definition(ubm_comp=1.25))
            self.assertIsNotNone(persisted_tie)
            ld_tie, src_tie = resolve_layer_definition(proj_tie, project_root=job_tie, allow_workbench_env=False)
            self.assertEqual(src_tie, 'workbench.layerdef.json')
            vr_tie = extract_required_via_route_layers(ld_tie)
            self.assertAlmostEqual(next(r['compensation_um'] for r in vr_tie if r['layer_key'] == '12/0'), 1.25)

            # 3) G_ORIGINAL secondary source_drawing fallback
            job_orig = base / 'JobOrigSec'
            proj_orig, _, info_orig = _make_dshift_project(job_orig, embed_layer_def=False, include_non_recon_geom=False)
            full_oas = job_orig / 'master_full.oas'
            flib = gdstk.Library(unit=1e-6, precision=1e-9)
            flib.layer_names = {(127, 0): ('PKG_REF', ''), (12, 0): ('UBM_SEC', ''), (13, 0): ('VIA_SEC', '')}
            ftop = flib.new_cell('TOP')
            ftop.add(gdstk.rectangle((500.0, 600.0), (1500.0, 1600.0), layer=127, datatype=0))
            ftop.add(gdstk.rectangle((800.0, 1200.0), (1000.0, 1300.0), layer=12, datatype=0))
            ftop.add(gdstk.rectangle((850.0, 1220.0), (910.0, 1280.0), layer=13, datatype=0))
            flib.write_oas(str(full_oas))
            ld_sec = _sample_layer_definition(ubm_comp=0.0, via_top_comp=0.0)
            ld_sec['source_drawing'] = str(full_oas)
            olib = gdstk.Library(unit=1e-6, precision=1e-9)
            g_orig = build_original_cell_in_library(
                olib, proj_orig, info_orig, layer_definition=ld_sec, project_root=job_orig,
            )
            orig_layers = {(p.layer, p.datatype) for p in g_orig.polygons}
            self.assertTrue({(10, 0), (11, 0), (12, 0), (13, 0)}.issubset(orig_layers))
            self.assertEqual(olib.layer_names.get((12, 0)), ('UBM_SEC', ''))

            # 4) Mixed flattened + G_NOMINAL bypass OAS injects BOTH G_NOMINAL and flattened packages!
            job_mix = base / 'JobMixNom'
            proj_mix, _, info_mix = _make_dshift_project(job_mix, embed_layer_def=True, ubm_comp=0.0, via_top_comp=0.0)
            ld_mix, _ = resolve_layer_definition(proj_mix, project_root=job_mix, allow_workbench_env=False)
            req_mix = extract_required_via_route_layers(ld_mix)
            mix_in = job_mix / 'mixed_nom_flat.oas'
            mlib = gdstk.Library(unit=1e-6, precision=1e-9)
            mtop = mlib.new_cell('TopCell')
            gnom = mlib.new_cell('G_NOMINAL')
            gnom.add(gdstk.rectangle((250.0, 500.0), (850.0, 620.0), layer=10, datatype=0))
            mtop.add(gdstk.Reference(gnom, origin=(-100.0, -200.0)))  # package 1 at (0, 0)
            # package 2 flattened directly on TopCell at (1500, 0)
            mtop.add(gdstk.rectangle((1650.0, 300.0), (2250.0, 420.0), layer=10, datatype=0))
            mlib.write_oas(str(mix_in))
            mix_out = job_mix / 'mixed_nom_flat_out.oas'
            merge_templates_into_oas(
                mix_in, [], mix_out, threading.Event(),
                extra_common_injector=lambda olib_, otop_: inject_missing_via_route_into_g_common(
                    olib_, otop_, proj_mix, info_mix, req_mix,
                    surviving_package_positions={'Package_1': (0.0, 0.0), 'Package_2': (1500.0, 0.0)},
                    layer_definition=ld_mix, project_root=job_mix,
                ),
            )
            _, _, mix_bboxes = _world_bboxes_by_layer(mix_out)
            self.assertEqual(
                mix_bboxes.get((12, 0), []),
                [(300.0, 600.0, 500.0, 700.0), (1800.0, 600.0, 2000.0, 700.0)],
            )
            self.assertEqual(len(mix_bboxes.get((13, 0), [])), 2)

            # 5) Two-stage headless: --action import --layer-def X --save-project, then --action run without --layer-def!
            job_2s = base / 'Job2Stage'
            proj_2s, _, info_2s = _make_dshift_project(job_2s, embed_layer_def=False)
            ex_2s = job_2s / 'RealDataAnalyse' / 'Excel'
            ex_2s.mkdir(parents=True)
            rows_2s = [('P1', 0.5, -0.5, 0.0, 0.0, 0.0), ('P2', 0.5, -0.5, 0.0, 1500.0, 0.0)]
            _write_legacy_measurement_xlsx(ex_2s / 'DIE1.xlsx', 1, rows_2s)
            _write_legacy_measurement_xlsx(ex_2s / 'DIE2.xlsx', 2, rows_2s)
            ext_ld = base / 'ext_two_stage.layerdef.json'
            ext_ld.write_text(json.dumps(_sample_layer_definition(ubm_comp=1.5, via_top_comp=-0.5)), encoding='utf-8')
            imp_res_f = base / 'imp2s.json'
            run_res_f = base / 'run2s.json'
            out_2s = job_2s / 'RealDataAnalyse' / 'Output' / 'two_stage.oas'
            rc_imp = run_cli([
                '--headless', '--action', 'import', '--project', str(job_2s),
                '--layer-def', str(ext_ld), '--save-project', '--result', str(imp_res_f), '--quiet',
            ])
            self.assertEqual(rc_imp, 0)
            ext_ld.unlink()  # Delete original external file before stage 2!
            tr_2s = _FakePanelTransport(proj_2s, info_2s, backend='DieWarpStudio', emit_g_common=True)
            rc_run = run_cli([
                '--headless', '--action', 'run', '--project', str(job_2s),
                '--backend', 'DieWarpStudio', '--output', str(out_2s),
                '--result', str(run_res_f), '--quiet',
            ], transport_override=tr_2s)
            self.assertEqual(rc_run, 0)
            run2s = json.loads(run_res_f.read_text(encoding='utf-8'))
            self.assertEqual(run2s['metrics']['injected_common_layers'], ['12/0', '13/0'])
            self.assertEqual(run2s['metrics']['non_reconstructed_via_route_layers'], ['12/0', '13/0'])

            # 6) copy_inputs preserves compound .layerdef.json suffix on collision
            job_cp = base / 'JobCopyLD'
            _make_dshift_project(job_cp, embed_layer_def=False)
            src_a = base / 'd1' / 'board.layerdef.json'
            src_b = base / 'd2' / 'board.layerdef.json'
            src_a.parent.mkdir(parents=True)
            src_b.parent.mkdir(parents=True)
            src_a.write_text(json.dumps(_sample_layer_definition(ubm_comp=1.0)), encoding='utf-8')
            src_b.write_text(json.dumps(_sample_layer_definition(ubm_comp=2.0)), encoding='utf-8')
            out_a = copy_inputs(job_cp, [src_a], threading.Event(), 'LayerDef', ('.json',))
            out_b = copy_inputs(job_cp, [src_b], threading.Event(), 'LayerDef', ('.json',))
            self.assertTrue(Path(out_a[0]).name.endswith('.layerdef.json'))
            self.assertTrue(Path(out_b[0]).name.endswith('.layerdef.json'))
            self.assertNotEqual(out_a[0], out_b[0])

            # 7) startup_config warns on invalid layer_def type & clears layer_definition_path when inline wins
            bad_hybrid = base / 'bad_hybrid.startup.json'
            bad_hybrid.write_text(json.dumps({'auto_open': False, 'layer_def': 12345}), encoding='utf-8')
            p_bad_h = load_startup_config('real_data', config_path=bad_hybrid)
            self.assertIn('layer_def', p_bad_h.warning)
            inline_and_file = base / 'inline_and_file.startup.json'
            inline_and_file.write_text(json.dumps({
                'auto_open': False,
                'layer_definition': _sample_layer_definition(ubm_comp=0.5),
                'layer_definition_file': str(src_a),
            }), encoding='utf-8')
            p_inl = load_startup_config('real_data', config_path=inline_and_file)
            self.assertIsNotNone(p_inl.layer_definition)
            self.assertIsNone(p_inl.layer_definition_path)

            # 8) GUI direct edit to layer_def_edit immediately supersedes _startup_layer_definition
            _app = W.QApplication.instance() or W.QApplication([])
            win = Window()
            try:
                win.project_root = job_cp
                win.set_startup_layer_definition(_sample_layer_definition(ubm_comp=5.0), job_cp)
                win.layer_def_edit.setText(out_b[0])
                self.assertIsNone(win._startup_layer_definition)
                self.assertEqual(win._active_explicit_layer_definition(), str(Path(out_b[0]).resolve()))
            finally:
                win.close()
                win.deleteLater()
                _app.processEvents()


if __name__ == '__main__':
    unittest.main()
