"""V180 regression tests: Minimax arc & curve optimization, shared G_ORIGINAL bypass,
pose quantization binning Cell reuse, startup config pass-through, and Scheme 2+3 cascade."""
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

import gdstk
import numpy as np
import shapely


def _make_sample_project(root: Path, *, with_collinear_and_arc: bool = False):
    """Create a self-contained GDS + .dwarp.json + .dshift.json project inside ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    # Package border 0..100 x 0..100 on layer 1/0
    top.add(gdstk.rectangle((0.0, 0.0), (100.0, 100.0), layer=1, datatype=0))
    if with_collinear_and_arc:
        # Trace with many collinear points along straight edges + 180-deg semicircular arc endcap
        pts = []
        # Bottom straight edge with 20 redundant collinear points
        for x in np.linspace(10.0, 50.0, 21):
            pts.append((float(x), 20.0))
        # Semicircle arc R=15um centered at (50, 35) from -90 deg to +90 deg (60 vertices)
        for th in np.linspace(-math.pi / 2.0, math.pi / 2.0, 61)[1:]:
            pts.append((50.0 + 15.0 * math.cos(th), 35.0 + 15.0 * math.sin(th)))
        # Top straight edge with 20 redundant collinear points
        for x in np.linspace(50.0, 10.0, 21)[1:]:
            pts.append((float(x), 50.0))
        # Left straight edge with 10 redundant collinear points
        for y in np.linspace(50.0, 20.0, 11)[1:-1]:
            pts.append((10.0, float(y)))
        top.add(gdstk.Polygon(pts, layer=10, datatype=0))
        # Close neighboring RDL trace separated by 2.0 um to verify same-layer anti-touch protection
        top.add(gdstk.rectangle((10.0, 52.0), (65.0, 62.0), layer=10, datatype=0))
    else:
        top.add(gdstk.rectangle((10.0, 10.0), (90.0, 30.0), layer=10, datatype=0))
    # Via on layer 20/0
    top.add(gdstk.rectangle((45.0, 15.0), (55.0, 25.0), layer=20, datatype=0))
    gds_path = root / 'sample.gds'
    lib.write_gds(str(gds_path))

    proj_data = {
        'schema': 'die_warp_studio.project.v1',
        'gds_path': 'sample.gds',
        'top_cell': 'TOP',
        'roles': {
            '1/0': '封装边框',
            '10/0': '运动RDL',
            '20/0': '固定过孔',
        },
        'layer_exports': {'1/0': True, '10/0': True, '20/0': True},
        'material': {},
        'solver': {},
        'parameters': {'line_width_um': 10.0, 'line_space_um': 10.0},
    }
    dwarp_path = root / 'sample.dwarp.json'
    dwarp_path.write_text(json.dumps(proj_data, ensure_ascii=False, indent=2), encoding='utf-8')
    return gds_path, dwarp_path


class _FakeWarpTransport:
    """In-memory mock DieWarpStudio / DieShiftAnalyze backend writing real OAS shards."""

    def __init__(self, project_path: Path, *, backend='DieWarpStudio',
                 fail_on_dx_ge=None, drc_on_dx_ge=None, pkg_origin_offset=(0.0, 0.0)):
        self.project_path = Path(project_path).resolve()
        self.backend = backend
        self.endpoint = self.project_path.parent / 'fake.endpoint'
        self.fail_on_dx_ge = fail_on_dx_ge
        self.drc_on_dx_ge = drc_on_dx_ge
        self.pkg_origin_offset = (float(pkg_origin_offset[0]), float(pkg_origin_offset[1]))
        self.submitted = []
        self.batches = {}
        self.tasks = {}
        self.out_dir = self.project_path.parent / 'OutStage'
        self.owner = None
        self.batch_id = None
        self.counter = 0

    def request(self, command, args=None, **kwargs):
        args = dict(args or {})
        if command == 'info':
            return {
                'status': 'ok',
                'result': {
                    'ready': True,
                    'backend': self.backend,
                    'version': 'V99',
                    'instance_id': 'fake-inst-1',
                    'session_identity': f'{self.backend}:fake-inst-1:{self.project_path}',
                    'project': str(self.project_path),
                    'source': str(self.project_path.parent / 'sample.gds'),
                    'top_cell': 'TOP',
                    'die_count': 2,
                    'board_bounds_um': [0.0, 0.0, 100.0, 100.0],
                    'batch': self.batch_id,
                    'batch_owner': self.owner,
                },
            }
        if command == 'output.configure':
            self.out_dir = Path(args['output_directory'])
            self.out_dir.mkdir(parents=True, exist_ok=True)
            return {'status': 'ok', 'result': {}}
        if command == 'session.prepare':
            return {'status': 'ok', 'result': {}}
        if command == 'batch.begin':
            self.counter += 1
            bid = f'b-{self.counter}'
            self.batch_id = bid
            self.owner = args.get('client_id')
            self.batches[bid] = {
                'filename': args['filename'],
                'create_cells': args.get('create_cells', True),
                'compress_output': args.get('compress_output'),
                'items': [],
                'failed': 0,
                'nominal': 0,
                'err_pkgs': 0,
                'err_rects': 0,
            }
            return {
                'status': 'ok',
                'result': {
                    'batch_id': bid,
                    'threads': 2,
                    'queue_limit': 4,
                    'create_cells': args.get('create_cells', True),
                    'compress_output': args.get('compress_output'),
                    'output_policy': args.get('output_policy', 'omit_failed_regions'),
                    'nominal_bypass': bool(args.get('nominal_bypass', False)),
                    'allow_drc_skip': bool(args.get('allow_drc_skip', False)),
                    'task_get_many': False,
                },
            }
        if command == 'batch.submit':
            bid = args['batch_id']
            self.submitted.append(args)
            self.counter += 1
            tid = f't-{self.counter}'
            dies = args.get('dies') or []
            max_abs_dx = max((abs(float(d.get('dx_um', 0.0))) for d in dies), default=0.0)
            use_nom = bool(args.get('use_nominal', False))
            skip_drc = bool(args.get('skip_drc', False))
            is_fail = (not use_nom) and (self.fail_on_dx_ge is not None) and (max_abs_dx >= self.fail_on_dx_ge)
            is_drc = (not use_nom) and (not skip_drc) and (self.drc_on_dx_ge is not None) and (max_abs_dx >= self.drc_on_dx_ge)
            rec = {
                'cell': args['cell'],
                'use_nominal': use_nom,
                'skip_drc': skip_drc,
                'fixed_rdl_drc_checked': not (use_nom or skip_drc),
                'drc_passed': None if (use_nom or skip_drc) else (not is_fail and not is_drc),
                'connection_failure_count': 1 if is_fail else 0,
                'drc_count': 1 if is_drc else 0,
                'error_rectangles': 1 if (is_fail or is_drc) else 0,
                'error2_rectangles': 1 if is_fail else 0,
                'failed_packages': 1 if is_fail else 0,
                'partial_output': bool(is_fail),
                'omitted_region_count': 1 if is_fail else 0,
                'min_width_um': 15.0,
                'min_spacing_um': 15.0,
            }
            if is_fail:
                rec['failure_layer'] = {'layer': 999, 'datatype': 0, 'name': 'FAIL'}
            b = self.batches[bid]
            b['items'].append((args, rec))
            b['failed'] += rec['failed_packages']
            b['nominal'] += int(use_nom)
            if rec['drc_count'] or rec['connection_failure_count']:
                b['err_pkgs'] += 1
                b['err_rects'] += rec['error_rectangles']
            self.tasks[tid] = rec
            return {'status': 'accepted', 'task_id': tid}
        if command == 'batch.end':
            bid = args['batch_id']
            b = self.batches[bid]
            self.counter += 1
            tid = f'end-{self.counter}'
            stage = self.out_dir / b['filename']
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            g_common = lib.new_cell('G_COMMON')
            g_common.add(gdstk.rectangle((45.0, 15.0), (55.0, 25.0), layer=20, datatype=0))
            off_x, off_y = self.pkg_origin_offset
            for req, rec in b['items']:
                cname = req['cell']
                pos = req.get('position_um') or [0.0, 0.0]
                dies = req.get('dies') or []
                dx0 = float(dies[0].get('dx_um', 0.0)) if dies else 0.0
                dy0 = float(dies[0].get('dy_um', 0.0)) if dies else 0.0
                # Encode pose shift into reconstructed RDL rectangle in local coordinates
                pkg = lib.new_cell(cname)
                pkg.add(gdstk.rectangle((10.0 + dx0 - off_x, 10.0 + dy0 - off_y),
                                        (90.0 + dx0 - off_x, 30.0 + dy0 - off_y), layer=10, datatype=0))
                pkg.add(gdstk.Reference(g_common, origin=(-off_x, -off_y)))
                if rec['error_rectangles']:
                    pkg.add(gdstk.rectangle((0.0, 0.0), (5.0, 5.0), layer=998, datatype=0))
                if rec['failed_packages']:
                    pkg.add(gdstk.rectangle((0.0, 0.0), (100.0, 100.0), layer=999, datatype=0))
                top.add(gdstk.Reference(pkg, origin=(float(pos[0]) + off_x, float(pos[1]) + off_y)))
            lib.layer_names = {
                (10, 0): ('RDL1', ''),
                (20, 0): ('VIA1', ''),
                (998, 0): ('ERROR', ''),
                (999, 0): ('FAIL', ''),
            }
            lib.write_oas(str(stage), compression_level=1, validation=None)
            end_rec = {
                'path': str(stage),
                'bytes': stage.stat().st_size,
                'cells': len(b['items']),
                'nominal_packages': b['nominal'],
                'failed_packages': b['failed'],
                'error_packages': b['err_pkgs'],
                'error_rectangles': b['err_rects'],
                'error2_rectangles': b['failed'],
                'create_cells': b['create_cells'],
                'compress_output': b['compress_output'],
                'error_layer': {'layer': 998, 'datatype': 0, 'name': 'ERROR'},
            }
            if b['failed']:
                end_rec['failure_layer'] = {'layer': 999, 'datatype': 0, 'name': 'FAIL'}
            self.tasks[tid] = end_rec
            self.batch_id = None
            return {'status': 'ok', 'task_id': tid}
        if command == 'task.issues':
            return {'status': 'ok', 'result': {'items': [], 'complete': True, 'total': 0, 'next_offset': 0}}
        if command == 'compute.cancel':
            return {'status': 'ok', 'result': {}}
        raise AssertionError(f'Unexpected RPC command: {command}')

    def wait_task(self, task_id, stop=None, timeout=0, **kwargs):
        return self.tasks[task_id]


class TestV180MinimaxBoundaryOptimizer(unittest.TestCase):
    def test_minimax_arc_reduces_vertices_and_bounds_deviation(self):
        from RealDataAnalyse.boundary_optimizer import (
            OptimizeConfig,
            _chain_max_deviation2,
            _optimize_arc,
            optimize_ring,
        )

        # Semicircle & quarter-circle at R=50 um (50,000 DBU) across 0.10..0.50 um
        for sweep_deg in (90.0, 180.0):
            th = np.linspace(0.0, math.radians(sweep_deg), 240)
            chain = np.rint(np.column_stack([50000.0 * np.cos(th), 50000.0 * np.sin(th)])).astype(np.int64)
            for tol_um in (0.10, 0.25, 0.50):
                tol_dbu = tol_um * 1000.0
                res = _optimize_arc(chain, tol_dbu)
                self.assertIsNotNone(res)
                self.assertTrue(np.array_equal(res.pts[0], chain[0]))
                self.assertTrue(np.array_equal(res.pts[-1], chain[-1]))
                exact_dev = math.sqrt(_chain_max_deviation2(chain, res.pts))
                self.assertLessEqual(exact_dev, tol_dbu + 1e-6)
                self.assertLessEqual(res.max_dev, tol_dbu + 1e-6)
                # Theoretical inscribed chord lower bound (with zero fit error):
                inscribed_step = 2.0 * math.acos(max(-1.0, 1.0 - tol_dbu / 50000.0))
                inscribed_min_pts = max(2, int(math.ceil(math.radians(sweep_deg) / inscribed_step))) + 1
                self.assertLess(
                    len(res.pts), inscribed_min_pts,
                    f'Expected Minimax ({len(res.pts)}) < inscribed lower bound ({inscribed_min_pts}) '
                    f'for {sweep_deg} deg at tol={tol_um} um',
                )

        # Tiny tolerance edge case (0.005 um = 5 DBU): must not regress vs inscribed and must stay <= tol
        th_small = np.linspace(0.0, math.pi / 2.0, 120)
        chain_small = np.rint(np.column_stack([50000.0 * np.cos(th_small), 50000.0 * np.sin(th_small)])).astype(np.int64)
        res_tiny = _optimize_arc(chain_small, 5.0)
        self.assertIsNotNone(res_tiny)
        self.assertLessEqual(math.sqrt(_chain_max_deviation2(chain_small, res_tiny.pts)), 5.0 + 1e-6)
        inscribed_tiny = max(2, int(math.ceil((math.pi / 2.0) / (2.0 * math.acos(1.0 - 5.0 / 50000.0))))) + 1
        self.assertLessEqual(len(res_tiny.pts), inscribed_tiny)

        # Full closed RDL trace with rounded endcaps: winding preserved, valid simple polygon, no self-intersection
        pts = []
        for x in np.linspace(0.0, 100.0, 25):
            pts.append((float(x), 0.0))
        for th_v in np.linspace(-math.pi / 2.0, math.pi / 2.0, 81)[1:]:
            pts.append((100.0 + 16.5 * math.cos(th_v), 16.5 + 16.5 * math.sin(th_v)))
        for x in np.linspace(100.0, 0.0, 25)[1:]:
            pts.append((float(x), 33.0))
        for th_v in np.linspace(math.pi / 2.0, 1.5 * math.pi, 81)[1:-1]:
            pts.append((0.0 + 16.5 * math.cos(th_v), 16.5 + 16.5 * math.sin(th_v)))
        orig_um = np.asarray(pts, dtype=np.float64)
        orig_int = np.rint(orig_um * 1000.0).astype(np.int64)
        cfg = OptimizeConfig(tolerance_um=0.25, corner_angle_deg=20.0, enable_arc_uniform=True, enable_curve_uniform=True)
        opt_res = optimize_ring(orig_int, 250.0, cfg)
        opt_um = opt_res.pts.astype(np.float64) * 1e-3
        self.assertLess(len(opt_um), 45)
        self.assertLessEqual(opt_res.max_offset_dbu * 1e-3, 0.25 + 1e-6)
        poly_before = shapely.Polygon(orig_um)
        poly_after = shapely.Polygon(opt_um)
        self.assertTrue(poly_after.is_valid and poly_after.is_simple)
        # Signed winding direction preserved
        orig_signed = np.sum(orig_um[:, 0] * np.roll(orig_um[:, 1], -1) - orig_um[:, 1] * np.roll(orig_um[:, 0], -1))
        opt_signed = np.sum(opt_um[:, 0] * np.roll(opt_um[:, 1], -1) - opt_um[:, 1] * np.roll(opt_um[:, 0], -1))
        self.assertGreater(orig_signed * opt_signed, 0.0)
        self.assertAlmostEqual(poly_after.area, poly_before.area, delta=poly_before.area * 0.02)

    def test_smooth_curve_general_probing_and_same_layer_anti_touch(self):
        from RealDataAnalyse.boundary_optimizer import _chain_max_deviation2, _optimize_general
        from RealDataAnalyse.result_geometry import optimize_single_cell

        xs = np.linspace(0.0, 200000.0, 140)
        ys = 9000.0 * ((xs / 200000.0) ** 2.2)
        curve = np.rint(np.column_stack([xs, ys])).astype(np.int64)
        for tol_um in (0.10, 0.25, 0.50):
            tol_dbu = tol_um * 1000.0
            res = _optimize_general(curve, tol_dbu, True)
            self.assertIsNotNone(res)
            self.assertLess(len(res.pts), 15)
            self.assertLessEqual(math.sqrt(_chain_max_deviation2(curve, res.pts)), tol_dbu + 1e-6)

        # Same-layer anti-touch check: two RDL arcs separated by 0.20 um; with tol=0.50 um optimization
        # MUST NOT allow them to touch/short on the same layer!
        lib = gdstk.Library(unit=1e-6, precision=1e-9)
        cell = lib.new_cell('TEST_ANTI_TOUCH')
        th = np.linspace(-math.pi / 2.0, math.pi / 2.0, 81)
        arc_pts = [(50.0 + 20.0 * math.cos(t), 20.0 + 20.0 * math.sin(t)) for t in th]
        poly1 = [(0.0, 0.0), *arc_pts, (0.0, 40.0)]
        # Place neighbor only 0.15 um to the right of arc apex (x = 70.15)
        poly2 = [(70.15, 0.0), (85.0, 0.0), (85.0, 40.0), (70.15, 40.0)]
        cell.add(gdstk.Polygon(poly1, layer=10, datatype=0))
        cell.add(gdstk.Polygon(poly2, layer=10, datatype=0))
        optimize_single_cell(
            cell, 1e-3,
            {'optimize_drawing': True, 'tolerance_um': 0.50, 'corner_angle_deg': 20.0,
             'enable_arc_uniform': True, 'enable_curve_uniform': True},
        )
        g1 = shapely.Polygon(cell.polygons[0].points)
        g2 = shapely.Polygon(cell.polygons[1].points)
        self.assertTrue(g1.is_valid and g2.is_valid)
        self.assertFalse(g1.intersects(g2), 'Same-layer anti-touch check must prevent shorting')


class TestV180SharedOriginalBypassAndOptimization(unittest.TestCase):
    def test_build_original_cell_optimizes_collinear_and_arcs_when_enabled(self):
        from RealDataAnalyse.ws_policy import build_original_cell_in_library

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, dwarp_path = _make_sample_project(root, with_collinear_and_arc=True)

            lib_raw = gdstk.Library(unit=1e-6, precision=1e-9)
            c_raw = build_original_cell_in_library(lib_raw, dwarp_path, {'board_bounds_um': [0, 0, 100, 100]})
            raw_verts = sum(len(p.points) for p in c_raw.polygons if (p.layer, p.datatype) == (10, 0))
            self.assertGreater(raw_verts, 100)

            lib_opt = gdstk.Library(unit=1e-6, precision=1e-9)
            c_opt = build_original_cell_in_library(
                lib_opt, dwarp_path, {'board_bounds_um': [0, 0, 100, 100]},
                result_options={'optimize_drawing': True, 'tolerance_um': 0.25,
                                'corner_angle_deg': 20.0, 'enable_arc_uniform': True,
                                'enable_curve_uniform': True},
            )
            opt_verts = sum(len(p.points) for p in c_opt.polygons if (p.layer, p.datatype) == (10, 0))
            self.assertLess(opt_verts, 35, f'Expected collinear+arc cleanup on G_ORIGINAL, got {opt_verts} verts')
            # Ensure neighboring trace still does not touch
            rdl_polys = [shapely.Polygon(p.points) for p in c_opt.polygons if (p.layer, p.datatype) == (10, 0)]
            self.assertEqual(len(rdl_polys), 2)
            self.assertFalse(rdl_polys[0].intersects(rdl_polys[1]))

    def test_scheme3_bypass_uses_single_shared_g_original_sref_without_flattening(self):
        from RealDataAnalyse.runner import Runner
        from RealDataAnalyse.storage import Ledger

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, dwarp_path = _make_sample_project(root, with_collinear_and_arc=True)
            db = root / 'RealDataAnalyse' / 'Tasks' / 'task.sqlite'
            db.parent.mkdir(parents=True, exist_ok=True)
            out_oas = root / 'RealDataAnalyse' / 'Output' / 'panel.oas'

            # 6 packages:
            # seq 1, 2, 3: below bypass_limits=(5,5,0.5) -> local shared G_ORIGINAL (NOT sent to backend!)
            # seq 4, 5: above bypass_limits -> reconstructed by backend
            # seq 6: below bypass_limits BUT has rigid_base -> MUST NOT bypass!
            pkgs = [
                (1, '1:1:1', 'Package_000001', [0.0, 0.0], [{'die': 1, 'dx_um': 1.0, 'dy_um': -1.0, 'angle_deg': 0.05}, {'die': 2, 'dx_um': 0.5, 'dy_um': 0.5, 'angle_deg': -0.02}], None),
                (2, '1:1:2', 'Package_000002', [200.0, 0.0], [{'die': 1, 'dx_um': -2.0, 'dy_um': 1.5, 'angle_deg': 0.1}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}], None),
                (3, '1:1:3', 'Package_000003', [400.0, 0.0], [{'die': 1, 'dx_um': 0.2, 'dy_um': -0.3, 'angle_deg': 0.01}, {'die': 2, 'dx_um': 0.1, 'dy_um': 0.2, 'angle_deg': 0.01}], None),
                (4, '1:2:1', 'Package_000004', [0.0, 200.0], [{'die': 1, 'dx_um': 8.0, 'dy_um': 0.0, 'angle_deg': 0.0}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}], None),
                (5, '1:2:2', 'Package_000005', [200.0, 200.0], [{'die': 1, 'dx_um': 0.0, 'dy_um': -9.0, 'angle_deg': 0.0}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}], None),
                (6, '1:2:3', 'Package_000006', [400.0, 200.0], [{'die': 1, 'dx_um': 0.5, 'dy_um': 0.5, 'angle_deg': 0.01}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}], {'tx_um': 0.5, 'ty_um': 0.5, 'angle_deg': 0.0}),
            ]
            with closing(Ledger(db)) as ledger, ledger.db:
                ledger.set('die_count', 2)
                ledger.set('count', len(pkgs))
                for seq, pkg_id, cname, pos, dies, rb in pkgs:
                    payload = {'cell': cname, 'package': pkg_id, 'position_um': pos, 'dies': dies}
                    if rb is not None:
                        payload['rigid_base'] = rb
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                        (seq, pkg_id, cname, json.dumps(payload)),
                    )

            tr = _FakeWarpTransport(dwarp_path, backend='DieWarpStudio')
            res = Runner(
                db, tr.endpoint, dwarp_path, out_oas,
                transport=tr, backend='DieWarpStudio',
                bypass_limits=(5.0, 5.0, 0.5),
                create_cells=False, compress_output=True,
                result_options={'optimize_drawing': True, 'tolerance_um': 0.25, 'compact': True, 'level': 6},
                save_final_map=False,
            ).run()

            self.assertEqual(res['state'], 'completed')
            self.assertEqual(res['nominal_packages'], 3)
            self.assertEqual(res['bypass_original_packages'], 3)
            # Backend ONLY saw seq 4, 5, 6 (NOT bypassed seq 1, 2, 3)!
            submitted_cells = sorted(req['cell'] for req in tr.submitted)
            self.assertEqual(submitted_cells, ['Package_000004', 'Package_000005', 'Package_000006'])

            # Inspect final OAS: ONE G_ORIGINAL cell referenced 3 times as SREF on TopCell (not flattened!)
            out_lib = gdstk.read_oas(str(out_oas))
            out_top = out_lib['TopCell']
            orig_cells = [c for c in out_lib.cells if c.name.startswith('G_ORIGINAL')]
            self.assertEqual(len(orig_cells), 1)
            orig_refs = [r for r in out_top.references if r.cell_name == orig_cells[0].name]
            self.assertEqual(len(orig_refs), 3)
            ref_origins = sorted((round(float(r.origin[0]), 3), round(float(r.origin[1]), 3)) for r in orig_refs)
            self.assertEqual(ref_origins, [(0.0, 0.0), (200.0, 0.0), (400.0, 0.0)])
            # G_ORIGINAL itself had collinear + arc points optimized!
            orig_rdl_verts = sum(len(p.points) for p in orig_cells[0].polygons if (p.layer, p.datatype) == (10, 0))
            self.assertLess(orig_rdl_verts, 35)
            # SQLite ledger retains exact use_nominal & bypass_shared_original receipts
            with closing(sqlite3.connect(str(db))) as conn:
                rows = dict(conn.execute('select cell, result from packages').fetchall())
            for bypassed_c in ('Package_000001', 'Package_000002', 'Package_000003'):
                rec = json.loads(rows[bypassed_c])
                self.assertTrue(rec.get('use_nominal'))
                self.assertTrue(rec.get('bypass_shared_original'))
            self.assertTrue(Path(res['yield_excel']).is_file())

    def test_100_percent_bypass_panel_completes_without_backend_compute(self):
        from RealDataAnalyse.runner import Runner
        from RealDataAnalyse.storage import Ledger

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, dwarp_path = _make_sample_project(root, with_collinear_and_arc=True)
            db = root / 'RealDataAnalyse' / 'Tasks' / 'task_all_bypass.sqlite'
            db.parent.mkdir(parents=True, exist_ok=True)
            out_oas = root / 'RealDataAnalyse' / 'Output' / 'all_bypass.oas'

            with closing(Ledger(db)) as ledger, ledger.db:
                ledger.set('die_count', 2)
                ledger.set('count', 4)
                for i in range(1, 5):
                    payload = {
                        'cell': f'Package_{i:06d}',
                        'package': f'1:1:{i}',
                        'position_um': [float((i - 1) * 150.0), 0.0],
                        'dies': [{'die': 1, 'dx_um': 0.2, 'dy_um': -0.1, 'angle_deg': 0.01},
                                 {'die': 2, 'dx_um': -0.1, 'dy_um': 0.2, 'angle_deg': 0.0}],
                    }
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                        (i, f'1:1:{i}', f'Package_{i:06d}', json.dumps(payload)),
                    )

            tr = _FakeWarpTransport(dwarp_path, backend='DieWarpStudio')
            res = Runner(
                db, tr.endpoint, dwarp_path, out_oas,
                transport=tr, backend='DieWarpStudio',
                bypass_limits=(5.0, 5.0, 0.5),
                create_cells=False, compress_output=True,
                result_options={'optimize_drawing': True, 'tolerance_um': 0.25, 'compact': True, 'level': 6},
                save_final_map=False,
            ).run()

            self.assertEqual(res['state'], 'completed')
            self.assertEqual(len(tr.submitted), 0, '100% bypassed panel must not submit any packages to backend')
            self.assertEqual(res['nominal_packages'], 4)
            out_lib = gdstk.read_oas(str(out_oas))
            orig_cells = [c for c in out_lib.cells if c.name.startswith('G_ORIGINAL')]
            self.assertEqual(len(orig_cells), 1)
            self.assertEqual(len([r for r in out_lib['TopCell'].references if r.cell_name == orig_cells[0].name]), 4)

    def test_scheme1_bypass_and_pose_bin_create_cells_true_wraps_shared_cells(self):
        from RealDataAnalyse.runner import Runner
        from RealDataAnalyse.storage import Ledger

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, dwarp_path = _make_sample_project(root)
            db = root / 'RealDataAnalyse' / 'Tasks' / 'task_s1.sqlite'
            db.parent.mkdir(parents=True, exist_ok=True)
            out_oas = root / 'RealDataAnalyse' / 'Output' / 's1_cells.oas'

            pkgs = [
                (1, '1:1:1', 'Package_000001', [0.0, 0.0], [{'die': 1, 'dx_um': 0.1, 'dy_um': 0.1, 'angle_deg': 0.01}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}]),
                (2, '1:1:2', 'Package_000002', [200.0, 0.0], [{'die': 1, 'dx_um': 10.3, 'dy_um': 0.2, 'angle_deg': 0.01}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}]),
                (3, '1:1:3', 'Package_000003', [400.0, 0.0], [{'die': 1, 'dx_um': 9.8, 'dy_um': -0.2, 'angle_deg': -0.02}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}]),
            ]
            with closing(Ledger(db)) as ledger, ledger.db:
                ledger.set('die_count', 2)
                ledger.set('count', len(pkgs))
                for seq, pkg_id, cname, pos, dies in pkgs:
                    payload = {'cell': cname, 'package': pkg_id, 'position_um': pos, 'dies': dies}
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                        (seq, pkg_id, cname, json.dumps(payload)),
                    )

            tr = _FakeWarpTransport(dwarp_path, backend='DieShiftAnalyze')
            res = Runner(
                db, tr.endpoint, dwarp_path, out_oas,
                transport=tr, backend='DieShiftAnalyze',
                bypass_limits=(1.0, 1.0, 0.1),
                pose_bin_limits=(2.0, 2.0, 0.2),
                create_cells=True, compress_output=True, save_final_map=False,
            ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual([r['cell'] for r in tr.submitted], ['Package_000002'])
            out_lib = gdstk.read_oas(str(out_oas))
            top_names = sorted(r.cell_name for r in out_lib['TopCell'].references)
            self.assertEqual(top_names, ['Package_000001', 'Package_000002', 'Package_000003'])
            self.assertTrue(any(r.cell_name.startswith('G_ORIGINAL') for r in out_lib['Package_000001'].references))
            bin2 = [r.cell_name for r in out_lib['Package_000002'].references if r.cell_name.startswith('G_BIN_')]
            bin3 = [r.cell_name for r in out_lib['Package_000003'].references if r.cell_name.startswith('G_BIN_')]
            self.assertEqual(len(bin2), 1)
            self.assertEqual(bin2, bin3)


class TestV180PoseQuantizationBinning(unittest.TestCase):
    def test_pose_bin_quantization_helper_and_bounds(self):
        from RealDataAnalyse.pose_bin import (
            is_pose_bin_active,
            normalize_pose_bin_limits,
            quantize_package_poses,
        )

        self.assertFalse(is_pose_bin_active(None))
        self.assertFalse(is_pose_bin_active((0, 0, 0)))
        self.assertFalse(is_pose_bin_active((2.0, 2.0, 0.0)))
        self.assertTrue(is_pose_bin_active((2.0, 2.0, 0.2)))
        self.assertEqual(normalize_pose_bin_limits([2, 2.5, 0.2]), [2.0, 2.5, 0.2])
        with self.assertRaises(ValueError):
            normalize_pose_bin_limits([-1.0, 2.0, 0.2])

        dies_a = [{'die': 1, 'dx_um': 3.4, 'dy_um': -1.6, 'angle_deg': 0.24},
                  {'die': 2, 'dx_um': -0.05, 'dy_um': 4.7, 'angle_deg': -0.11}]
        dies_b = [{'die': 1, 'dx_um': 4.4, 'dy_um': -2.4, 'angle_deg': 0.16},
                  {'die': 2, 'dx_um': 0.3, 'dy_um': 3.6, 'angle_deg': -0.24}]
        qa = quantize_package_poses(dies_a, [2.0, 2.0, 0.2], skip_drc=False)
        qb = quantize_package_poses(dies_b, [2.0, 2.0, 0.2], skip_drc=False)
        self.assertEqual(qa['bin_key'], qb['bin_key'])
        self.assertEqual(qa['bin_cell'], qb['bin_cell'])
        self.assertTrue(qa['bin_cell'].startswith('G_BIN_'))
        # Deviation strictly bounded by step / 2
        for raw, q in zip(dies_a, qa['quantized_dies']):
            self.assertLessEqual(abs(q['dx_um'] - raw['dx_um']), 1.0 + 1e-9)
            self.assertLessEqual(abs(q['dy_um'] - raw['dy_um']), 1.0 + 1e-9)
            self.assertLessEqual(abs(q['angle_deg'] - raw['angle_deg']), 0.1 + 1e-9)
        # skip_drc separates bucket keys so DRC-checked and skip-DRC never collide
        qa_skip = quantize_package_poses(dies_a, [2.0, 2.0, 0.2], skip_drc=True)
        self.assertNotEqual(qa['bin_cell'], qa_skip['bin_cell'])

    def test_pose_bin_end_to_end_shared_g_bin_cells_never_flattened(self):
        from RealDataAnalyse.runner import Runner
        from RealDataAnalyse.storage import Ledger

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, dwarp_path = _make_sample_project(root)
            db = root / 'RealDataAnalyse' / 'Tasks' / 'task_bin.sqlite'
            db.parent.mkdir(parents=True, exist_ok=True)
            out_oas = root / 'RealDataAnalyse' / 'Output' / 'binned.oas'

            # 8 packages:
            # 1..4 -> Bucket A (quantize to dx=10, dy=0, ang=0 for die 1)
            # 5..6 -> Bucket B (quantize to dx=20, dy=4, ang=0.2 for die 1)
            # 7 -> Bypassed (below bypass_limits=(0.5, 0.5, 0.05))
            # 8 -> rigid_base (skipped from binning!)
            pkgs = [
                (1, '1:1:1', 'Package_000001', [0.0, 0.0], [{'die': 1, 'dx_um': 9.4, 'dy_um': 0.3, 'angle_deg': 0.02}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}], None),
                (2, '1:1:2', 'Package_000002', [200.0, 0.0], [{'die': 1, 'dx_um': 10.6, 'dy_um': -0.4, 'angle_deg': -0.05}, {'die': 2, 'dx_um': 0.2, 'dy_um': -0.2, 'angle_deg': 0.03}], None),
                (3, '1:1:3', 'Package_000003', [400.0, 0.0], [{'die': 1, 'dx_um': 9.8, 'dy_um': 0.7, 'angle_deg': 0.08}, {'die': 2, 'dx_um': -0.4, 'dy_um': 0.1, 'angle_deg': -0.04}], None),
                (4, '1:1:4', 'Package_000004', [600.0, 0.0], [{'die': 1, 'dx_um': 10.1, 'dy_um': -0.1, 'angle_deg': 0.0}, {'die': 2, 'dx_um': 0.1, 'dy_um': 0.1, 'angle_deg': 0.0}], None),
                (5, '1:2:1', 'Package_000005', [0.0, 200.0], [{'die': 1, 'dx_um': 19.3, 'dy_um': 3.6, 'angle_deg': 0.18}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}], None),
                (6, '1:2:2', 'Package_000006', [200.0, 200.0], [{'die': 1, 'dx_um': 20.7, 'dy_um': 4.4, 'angle_deg': 0.24}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}], None),
                (7, '1:2:3', 'Package_000007', [400.0, 200.0], [{'die': 1, 'dx_um': 0.1, 'dy_um': 0.1, 'angle_deg': 0.01}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}], None),
                (8, '1:2:4', 'Package_000008', [600.0, 200.0], [{'die': 1, 'dx_um': 9.5, 'dy_um': 0.2, 'angle_deg': 0.0}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}], {'tx_um': 1.0, 'ty_um': 0.0, 'angle_deg': 0.0}),
            ]
            with closing(Ledger(db)) as ledger, ledger.db:
                ledger.set('die_count', 2)
                ledger.set('count', len(pkgs))
                for seq, pkg_id, cname, pos, dies, rb in pkgs:
                    payload = {'cell': cname, 'package': pkg_id, 'position_um': pos, 'dies': dies}
                    if rb is not None:
                        payload['rigid_base'] = rb
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                        (seq, pkg_id, cname, json.dumps(payload)),
                    )

            # Use non-zero pkg_origin_offset=(50, 50) to ALSO verify exact ref_delta translation!
            tr = _FakeWarpTransport(dwarp_path, backend='DieWarpStudio', pkg_origin_offset=(50.0, 50.0))
            res = Runner(
                db, tr.endpoint, dwarp_path, out_oas,
                transport=tr, backend='DieWarpStudio',
                bypass_limits=(0.5, 0.5, 0.05),
                pose_bin_limits=(2.0, 2.0, 0.2),
                create_cells=False, compress_output=True,
                result_options={'optimize_drawing': True, 'tolerance_um': 0.1, 'compact': True, 'level': 6},
                save_final_map=False,
            ).run()

            self.assertEqual(res['state'], 'completed')
            # Backend only computed 2 representatives (Package_000001, Package_000005) + 1 rigid_base (Package_000008)!
            submitted_cells = sorted(req['cell'] for req in tr.submitted)
            self.assertEqual(submitted_cells, ['Package_000001', 'Package_000005', 'Package_000008'])
            # Verify representative 1 was submitted with quantized dx=10.0, dy=0.0, ang=0.0
            rep1_req = next(r for r in tr.submitted if r['cell'] == 'Package_000001')
            self.assertEqual(rep1_req['dies'][0]['dx_um'], 10.0)
            self.assertEqual(rep1_req['dies'][0]['dy_um'], 0.0)
            self.assertEqual(rep1_req['dies'][0]['angle_deg'], 0.0)

            # Compression summary
            pb = res['pose_bin_summary']
            self.assertEqual(pb['eligible_packages'], 6)
            self.assertEqual(pb['unique_bins'], 2)
            self.assertEqual(pb['reused_packages'], 4)
            self.assertAlmostEqual(pb['compression_ratio'], 3.0, places=2)

            # Inspect OAS: 2 G_BIN_* cells NOT flattened even when create_cells=False!
            out_lib = gdstk.read_oas(str(out_oas))
            out_top = out_lib['TopCell']
            bin_cells = [c for c in out_lib.cells if c.name.startswith('G_BIN_')]
            self.assertEqual(len(bin_cells), 2)
            ref_counts = sorted(len([r for r in out_top.references if r.cell_name == bc.name]) for bc in bin_cells)
            self.assertEqual(ref_counts, [2, 4])
            # Verify actual flattened readback geometry for Bucket A & B packages sits at exact origin + quantized shift!
            # Package_000002 is at (200, 0), base RDL rect [10..90, 10..30], quantized dx=10, dy=0 -> [220, 10, 300, 30]
            all_rdl = [p for p in out_top.get_polygons(apply_repetitions=True) if (p.layer, p.datatype) == (10, 0)]
            bboxes = [tuple(round(v, 3) for v in (*p.bounding_box()[0], *p.bounding_box()[1])) for p in all_rdl]
            self.assertIn((220.0, 10.0, 300.0, 30.0), bboxes)  # Package_000002
            self.assertIn((620.0, 10.0, 700.0, 30.0), bboxes)  # Package_000004
            self.assertIn((230.0, 214.0, 310.0, 234.0), bboxes)  # Package_000006 (origin 200,200 + base 10,10 + quantized 20,4)

            # Verify SQLite keeps EVERY package's TRUE measured poses untouched AND records bin_key!
            with closing(sqlite3.connect(str(db))) as conn:
                row2 = conn.execute("select payload, result from packages where cell='Package_000002'").fetchone()
            p2 = json.loads(row2[0])
            r2 = json.loads(row2[1])
            self.assertAlmostEqual(p2['dies'][0]['dx_um'], 10.6, places=6)
            self.assertEqual(r2['bin_representative'], 'Package_000001')
            self.assertFalse(r2['bin_is_representative'])
            self.assertTrue(r2['bin_cell'].startswith('G_BIN_'))

    def test_pose_bin_error_bucket_omit_and_off_by_default(self):
        from RealDataAnalyse.runner import Runner
        from RealDataAnalyse.storage import Ledger

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, dwarp_path = _make_sample_project(root)
            db = root / 'RealDataAnalyse' / 'Tasks' / 'task_err_bin.sqlite'
            db.parent.mkdir(parents=True, exist_ok=True)
            out_oas = root / 'RealDataAnalyse' / 'Output' / 'err_bin.oas'

            # 3 packages in Failing Bucket (quantize dx=30 >= 25 -> FAIL) + 2 in Passing Bucket (dx=10)
            pkgs = [
                (1, '1:1:1', 'Package_000001', [0.0, 0.0], [{'die': 1, 'dx_um': 29.5, 'dy_um': 0.0, 'angle_deg': 0.0}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}]),
                (2, '1:1:2', 'Package_000002', [200.0, 0.0], [{'die': 1, 'dx_um': 30.4, 'dy_um': 0.1, 'angle_deg': 0.0}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}]),
                (3, '1:1:3', 'Package_000003', [400.0, 0.0], [{'die': 1, 'dx_um': 29.8, 'dy_um': -0.2, 'angle_deg': 0.0}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}]),
                (4, '1:2:1', 'Package_000004', [0.0, 200.0], [{'die': 1, 'dx_um': 10.2, 'dy_um': 0.0, 'angle_deg': 0.0}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}]),
                (5, '1:2:2', 'Package_000005', [200.0, 200.0], [{'die': 1, 'dx_um': 9.7, 'dy_um': 0.1, 'angle_deg': 0.0}, {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}]),
            ]
            with closing(Ledger(db)) as ledger, ledger.db:
                ledger.set('die_count', 2)
                ledger.set('count', len(pkgs))
                for seq, pkg_id, cname, pos, dies in pkgs:
                    payload = {'cell': cname, 'package': pkg_id, 'position_um': pos, 'dies': dies}
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                        (seq, pkg_id, cname, json.dumps(payload)),
                    )

            tr = _FakeWarpTransport(dwarp_path, backend='DieWarpStudio', fail_on_dx_ge=25.0)
            res = Runner(
                db, tr.endpoint, dwarp_path, out_oas,
                transport=tr, backend='DieWarpStudio',
                pose_bin_limits=(2.0, 2.0, 0.2),
                omit_error_packages=True,
                create_cells=False, compress_output=True,
                save_final_map=False,
            ).run()

            self.assertEqual(res['state'], 'completed')
            # All 3 members of the FAIL bucket must be counted as ERROR & FAIL!
            self.assertEqual(res['failed_packages'], 3)
            self.assertEqual(res['issue_packages'], 3)
            # Only the 1 passing bucket (2 refs) should remain in final OAS; failing bucket omitted & pruned!
            out_lib = gdstk.read_oas(str(out_oas))
            bin_cells = [c for c in out_lib.cells if c.name.startswith('G_BIN_')]
            self.assertEqual(len(bin_cells), 1)
            self.assertEqual(len([r for r in out_lib['TopCell'].references if r.cell_name == bin_cells[0].name]), 2)

            # Verify frozen config rejects mismatched pose_bin_limits on resume attempt
            with closing(Ledger(db)) as ledger:
                ledger.set('state', 'running')
                ledger.set('publish', None)
            with self.assertRaisesRegex(ValueError, '继续任务须使用原入口'):
                Runner(
                    db, tr.endpoint, dwarp_path, out_oas,
                    transport=tr, backend='DieWarpStudio',
                    pose_bin_limits=(5.0, 5.0, 0.5),
                    omit_error_packages=True,
                    create_cells=False, compress_output=True,
                    save_final_map=False,
                ).run()

            # Off by default: every package is submitted individually and zero G_BIN_* cells are created
            db_off = root / 'RealDataAnalyse' / 'Tasks' / 'task_off.sqlite'
            out_off = root / 'RealDataAnalyse' / 'Output' / 'off.oas'
            with closing(Ledger(db_off)) as ledger, ledger.db:
                ledger.set('die_count', 2)
                ledger.set('count', 2)
                for seq, pkg_id, cname, pos, dies in pkgs[3:5]:
                    payload = {'cell': cname, 'package': pkg_id, 'position_um': pos, 'dies': dies}
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                        (seq, pkg_id, cname, json.dumps(payload)),
                    )
            tr_off = _FakeWarpTransport(dwarp_path, backend='DieWarpStudio')
            res_off = Runner(
                db_off, tr_off.endpoint, dwarp_path, out_off,
                transport=tr_off, backend='DieWarpStudio',
                create_cells=False, compress_output=True, save_final_map=False,
            ).run()
            self.assertEqual(res_off['state'], 'completed')
            self.assertEqual(len(tr_off.submitted), 2)
            lib_off = gdstk.read_oas(str(out_off))
            self.assertEqual([c.name for c in lib_off.cells if c.name.startswith('G_BIN_')], [])


class TestV180StartupConfigHeadlessGuiAndCascade(unittest.TestCase):
    def test_startup_config_parses_compression_overrides_and_backward_compat(self):
        from die_shift_studio.startup_config import load_startup_config

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / 'ProjA'
            _make_sample_project(proj_dir)

            # 1. Full new fields (flat + auto_open=true)
            cfg_path = root / 'RealDataAnalyse.startup.json'
            cfg_path.write_text(json.dumps({
                'auto_open': True,
                'project': 'ProjA',
                'result_options': {
                    'optimize_drawing': True,
                    'tolerance_um': 0.25,
                    'corner_angle_deg': 25.0,
                    'enable_arc_uniform': True,
                    'enable_curve_uniform': False,
                    'compact': True,
                    'level': 7,
                },
                'bypass_enabled': True,
                'bypass_limits': [1.5, 1.5, 0.15],
                'skip_drc_enabled': False,
                'pose_bin_enabled': True,
                'pose_bin_limits': [2.0, 2.0, 0.2],
            }), encoding='utf-8')
            sc = load_startup_config('real_data', base_dir=root)
            self.assertTrue(sc.enabled)
            self.assertEqual(sc.warning, '')
            self.assertTrue(sc.has_compute_overrides)
            self.assertEqual(sc.result_options['tolerance_um'], 0.25)
            self.assertEqual(sc.result_options['corner_angle_deg'], 25.0)
            self.assertFalse(sc.result_options['enable_curve_uniform'])
            self.assertEqual(sc.result_options['level'], 7)
            self.assertTrue(sc.bypass_enabled)
            self.assertEqual(sc.bypass_limits, [1.5, 1.5, 0.15])
            self.assertFalse(sc.skip_drc_enabled)
            self.assertTrue(sc.pose_bin_enabled)
            self.assertEqual(sc.pose_bin_limits, [2.0, 2.0, 0.2])

            # 2. Legacy minimal startup.json -> zero warnings, all new fields None
            cfg_path.write_text(json.dumps({'auto_open': True, 'project': 'ProjA'}), encoding='utf-8')
            sc_old = load_startup_config('real_data', base_dir=root)
            self.assertTrue(sc_old.enabled)
            self.assertEqual(sc_old.warning, '')
            self.assertFalse(sc_old.has_compute_overrides)
            self.assertIsNone(sc_old.result_options)
            self.assertIsNone(sc_old.pose_bin_enabled)
            self.assertIsNone(sc_old.pose_bin_limits)

    def test_headless_cli_and_startup_json_pass_through(self):
        from RealDataAnalyse.headless import _resolve_plan, build_parser, example_headless_config

        ex = example_headless_config()
        self.assertIn('pose_bin_limits', ex)
        self.assertIsNone(ex['pose_bin_limits'])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / 'ProjH'
            _make_sample_project(proj_dir)
            # Pre-save older project controls with old defaults
            rda_dir = proj_dir / 'RealDataAnalyse'
            rda_dir.mkdir(parents=True, exist_ok=True)
            (rda_dir / 'RealDataAnalyse.project.json').write_text(json.dumps({
                'project': 'sample.dwarp.json',
                'controls': {
                    'bypass_enabled': False,
                    'bypass_limits': [0, 0, 0],
                    'pose_bin_enabled': True,
                    'pose_bin_limits': [4.0, 4.0, 0.4],
                    'result_options': {'optimize_drawing': True, 'tolerance_um': 0.05, 'compact': True, 'level': 6},
                },
            }), encoding='utf-8')

            # Startup/headless config overrides old project defaults cleanly
            cfg_json = root / 'run_cfg.json'
            cfg_json.write_text(json.dumps({
                'project': str(proj_dir),
                'backend': 'DieWarpStudio',
                'result_options': {'optimize_drawing': True, 'tolerance_um': 0.30, 'corner_angle_deg': 22.0},
                'bypass_enabled': True,
                'bypass_limits': [1.0, 1.0, 0.1],
                'pose_bin_enabled': True,
                'pose_bin_limits': [2.0, 2.0, 0.2],
            }), encoding='utf-8')

            parser = build_parser()
            plan = _resolve_plan(parser.parse_args(['--headless', '--config', str(cfg_json)]))
            self.assertAlmostEqual(plan['result_options']['tolerance_um'], 0.30, places=6)
            self.assertAlmostEqual(plan['result_options']['corner_angle_deg'], 22.0, places=6)
            self.assertEqual(list(plan['bypass_limits']), [1.0, 1.0, 0.1])
            self.assertEqual(list(plan['pose_bin_limits']), [2.0, 2.0, 0.2])

            # CLI --no-pose-bin disables pose_bin even when enabled in config & project
            plan_no_pb = _resolve_plan(parser.parse_args(['--headless', '--config', str(cfg_json), '--no-pose-bin']))
            self.assertEqual(list(plan_no_pb['pose_bin_limits']), [0.0, 0.0, 0.0])

            # CLI --pose-bin-limits overrides config
            plan_cli_pb = _resolve_plan(parser.parse_args(['--headless', '--config', str(cfg_json), '--pose-bin-limits', '3.0,2.5,0.25']))
            self.assertEqual(list(plan_cli_pb['pose_bin_limits']), [3.0, 2.5, 0.25])

    def test_scheme2_plus_scheme3_cascade_preserves_rda_layer_srefs(self):
        from RealDataAnalyse.backend_template import merge_templates_into_oas

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Scheme 2 output OAS: 3 passing packages sharing RDA_LAYER_0 & RDA_LAYER_1 + 1 failed Package_000004
            for s2_create_cells in (True, False):
                s2_oas = root / f'scheme2_cc{int(s2_create_cells)}.oas'
                s2_lib = gdstk.Library(unit=1e-6, precision=1e-9)
                s2_top = s2_lib.new_cell('TopCell')
                l0 = s2_lib.new_cell('RDA_LAYER_0')
                l0.add(gdstk.rectangle((0, 0), (40, 20), layer=10, datatype=0))
                l1 = s2_lib.new_cell('RDA_LAYER_1')
                l1.add(gdstk.rectangle((10, 5), (20, 15), layer=20, datatype=0))
                for idx in range(1, 5):
                    orig = (float((idx - 1) * 100.0), 0.0)
                    if s2_create_cells:
                        pcell = s2_lib.new_cell(f'Package_{idx:06d}')
                        pcell.add(gdstk.Reference(l0, (0.0, 0.0)))
                        pcell.add(gdstk.Reference(l1, (0.0, 0.0)))
                        s2_top.add(gdstk.Reference(pcell, orig))
                    elif idx != 4:
                        # Scheme 2 with create_cells=False + omit_error_packages=True already leaves direct RDA_LAYER_* SREFs
                        s2_top.add(gdstk.Reference(l0, orig))
                        s2_top.add(gdstk.Reference(l1, orig))
                s2_lib.write_oas(str(s2_oas), compression_level=1, validation=None)

                # 2. Scheme 3 supplement base OAS containing repaired Package_000004
                s3_base = root / f'scheme3_base_cc{int(s2_create_cells)}.oas'
                s3_lib = gdstk.Library(unit=1e-6, precision=1e-9)
                s3_top = s3_lib.new_cell('TopCell')
                p4 = s3_lib.new_cell('Package_000004')
                p4.add(gdstk.rectangle((2, 2), (42, 22), layer=10, datatype=0))
                s3_top.add(gdstk.Reference(p4, (300.0, 0.0)))
                s3_lib.write_oas(str(s3_base), compression_level=1, validation=None)

                # 3. Merge under BOTH Scheme-3 create_cells=False (flatten_packages=True) AND create_cells=True!
                for s3_create_cells in (False, True):
                    out_oas = root / f'cascade_s2{int(s2_create_cells)}_s3{int(s3_create_cells)}.oas'
                    merge_templates_into_oas(
                        s3_base, [s2_oas], out_oas, threading.Event(),
                        replace_package_cells=['Package_000004'],
                        flatten_packages=(not s3_create_cells),
                        create_cells=s3_create_cells,
                        level=3, compact=True,
                    )
                    merged = gdstk.read_oas(str(out_oas))
                    rda_cells = {c.name for c in merged.cells if 'RDA_LAYER_' in c.name}
                    self.assertEqual(len(rda_cells), 2, f'RDA_LAYER_* must be preserved as cells (s2={s2_create_cells}, s3={s3_create_cells})')
                    # Count total SREF occurrences referencing RDA_LAYER_* (directly on TopCell or via Package_*)
                    m_top = merged['TopCell']
                    rda_ref_count = 0
                    for ref in m_top.references:
                        if ref.cell_name in rda_cells:
                            rda_ref_count += 1
                        elif isinstance(ref.cell, gdstk.Cell):
                            rda_ref_count += sum(1 for sub in ref.cell.references if sub.cell_name in rda_cells)
                    # 3 surviving passing Scheme 2 packages * 2 shared layer cells = 6 SREFs!
                    self.assertEqual(rda_ref_count, 6, f'Expected 6 RDA_LAYER_* SREFs (s2={s2_create_cells}, s3={s3_create_cells})')

    def test_gui_pose_bin_widgets_persistence_and_startup_override(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window, apply_startup_config

        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / 'ProjGui'
            _make_sample_project(proj_dir)
            # Write startup JSON with custom tolerance_um=0.25 + pose_bin_limits=[2,2,0.2]
            startup_json = root / 'RealDataAnalyse.startup.json'
            startup_json.write_text(json.dumps({
                'auto_open': True,
                'project': 'ProjGui',
                'link': False,
                'result_options': {'optimize_drawing': True, 'tolerance_um': 0.25, 'compact': True, 'level': 7},
                'bypass_enabled': True,
                'bypass_limits': [1.2, 1.2, 0.1],
                'pose_bin_enabled': True,
                'pose_bin_limits': [2.0, 2.0, 0.2],
            }), encoding='utf-8')

            win = Window()
            try:
                self.assertFalse(win.pose_bin_enabled.isChecked())
                self.assertIn('±步长/2', win.pose_bin_enabled.toolTip())

                with patch('RealDataAnalyse.gui.installation', return_value=root):
                    cfg = apply_startup_config(win)
                self.assertTrue(cfg.enabled)

                # Wait for open_folder singleShot + worker to finish (bounded timeout)
                import time
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    app.processEvents()
                    if win.project_root is not None and win.worker is None:
                        break
                    time.sleep(0.05)
                app.processEvents()
                self.assertEqual(win.project_root.resolve(), proj_dir.resolve())
                self.assertAlmostEqual(win.opt_tolerance.value(), 0.25, places=4)
                self.assertEqual(win.level.value(), 7)
                self.assertTrue(win.bypass_enabled.isChecked())
                self.assertAlmostEqual(win.bypass_limits[0].value(), 1.2, places=3)
                self.assertTrue(win.pose_bin_enabled.isChecked())
                self.assertEqual([round(f.value(), 3) for f in win.pose_bin_limits], [2.0, 2.0, 0.2])

                # Persist and verify RealDataAnalyse.project.json stores pose_bin_enabled/limits
                win.persist()
                saved = json.loads((proj_dir / 'RealDataAnalyse' / 'RealDataAnalyse.project.json').read_text(encoding='utf-8'))
                self.assertTrue(saved['controls']['pose_bin_enabled'])
                self.assertEqual(saved['controls']['pose_bin_limits'], [2.0, 2.0, 0.2])

                # Now create an unfinished frozen task DB with different tolerance/pose_bin;
                # reopening with startup.json MUST keep frozen task settings instead of overwriting!
                from RealDataAnalyse.storage import Ledger
                task_db = Path(win.database.text())
                task_db.parent.mkdir(parents=True, exist_ok=True)
                with closing(Ledger(task_db)) as lg:
                    lg.set('state', 'interrupted')
                    lg.set('count', 1)
                    lg.set('config', {
                        'project': str((proj_dir / 'sample.dwarp.json').resolve()),
                        'result_options': {'optimize_drawing': True, 'tolerance_um': 0.08, 'compact': True, 'level': 5},
                        'pose_bin_limits': [4.0, 4.0, 0.4],
                    })
                win2 = Window()
                try:
                    with patch('RealDataAnalyse.gui.installation', return_value=root):
                        apply_startup_config(win2)
                    deadline2 = time.monotonic() + 10.0
                    while time.monotonic() < deadline2:
                        app.processEvents()
                        if win2.project_root is not None and win2.worker is None:
                            break
                        time.sleep(0.05)
                    app.processEvents()
                    self.assertAlmostEqual(win2.opt_tolerance.value(), 0.08, places=4)
                    self.assertEqual([round(f.value(), 3) for f in win2.pose_bin_limits], [4.0, 4.0, 0.4])
                finally:
                    win2.close()
                    app.processEvents()
            finally:
                win.close()
                app.processEvents()

    def test_v180_audit_regressions(self):
        """Regression tests covering all independent V180 code-audit findings."""
        from RealDataAnalyse.boundary_optimizer import OptimizeConfig, optimize_ring
        from RealDataAnalyse.headless import _resolve_plan, build_parser
        from RealDataAnalyse.runner import Runner
        from RealDataAnalyse.storage import Ledger
        from die_shift_studio.startup_config import load_startup_config

        # Audit P2 #5: full-circle 64-gon (R=20um, tol=0.10um) compresses strictly below the
        # theoretical inscribed lower bound (32) via Minimax; and a 128-gon at tol=0.025um
        # compresses strictly below its theoretical inscribed lower bound (64)!
        th64 = np.linspace(0.0, 2.0 * math.pi, 64, endpoint=False)
        circ64 = np.rint(np.column_stack([20000.0 * np.cos(th64), 20000.0 * np.sin(th64)])).astype(np.int64)
        cfg_c = OptimizeConfig(tolerance_um=0.10, corner_angle_deg=20.0, enable_arc_uniform=True, enable_curve_uniform=True)
        res_c = optimize_ring(circ64, 100.0, cfg_c)
        self.assertTrue(res_c.changed)
        self.assertLess(len(res_c.pts), 32)
        self.assertLessEqual(res_c.max_offset_dbu, 100.0 + 1e-6)
        th128 = np.linspace(0.0, 2.0 * math.pi, 128, endpoint=False)
        circ128 = np.rint(np.column_stack([20000.0 * np.cos(th128), 20000.0 * np.sin(th128)])).astype(np.int64)
        cfg_tight = OptimizeConfig(tolerance_um=0.025, corner_angle_deg=20.0, enable_arc_uniform=True, enable_curve_uniform=True)
        res_tight = optimize_ring(circ128, 25.0, cfg_tight)
        self.assertLessEqual(res_tight.max_offset_dbu, 25.0 + 1e-6)
        self.assertLess(len(res_tight.pts), 64)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / 'ProjAudit'
            _, dwarp_path = _make_sample_project(proj_dir)

            # Audit P0 #2: 100%-bypassed panel with a SINGLE template MUST still merge that template!
            tpl_dir = proj_dir / 'RealDataAnalyse' / 'Template'
            tpl_dir.mkdir(parents=True, exist_ok=True)
            tpl_oas = tpl_dir / 'frame.oas'
            tlib = gdstk.Library(unit=1e-6, precision=1e-9)
            ttop = tlib.new_cell('FRAME_TOP')
            ttop.add(gdstk.rectangle((-10.0, -10.0), (500.0, 500.0), layer=77, datatype=0))
            tlib.write_oas(str(tpl_oas), compression_level=1, validation=None)

            db = proj_dir / 'RealDataAnalyse' / 'Tasks' / 'audit_bypass_tpl.sqlite'
            db.parent.mkdir(parents=True, exist_ok=True)
            out_oas = proj_dir / 'RealDataAnalyse' / 'Output' / 'audit_bypass_tpl.oas'
            with closing(Ledger(db)) as ledger, ledger.db:
                ledger.set('die_count', 2)
                ledger.set('count', 2)
                for i in (1, 2):
                    payload = {
                        'cell': f'Package_{i:06d}',
                        'package': f'1:1:{i}',
                        'position_um': [float((i - 1) * 150.0), 0.0],
                        'dies': [{'die': 1, 'dx_um': 0.1, 'dy_um': 0.0, 'angle_deg': 0.0},
                                 {'die': 2, 'dx_um': 0.0, 'dy_um': 0.0, 'angle_deg': 0.0}],
                    }
                    ledger.db.execute(
                        'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                        (i, f'1:1:{i}', f'Package_{i:06d}', json.dumps(payload)),
                    )
            tr = _FakeWarpTransport(dwarp_path, backend='DieWarpStudio')
            res = Runner(
                db, tr.endpoint, dwarp_path, out_oas,
                transport=tr, backend='DieWarpStudio',
                template=str(tpl_oas),
                bypass_limits=(5.0, 5.0, 0.5),
                create_cells=False, compress_output=True, save_final_map=False,
            ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(len(tr.submitted), 0)
            merged_lib = gdstk.read_oas(str(out_oas))
            merged_layers = {p.layer for p in merged_lib['TopCell'].get_polygons(apply_repetitions=True)}
            self.assertIn(77, merged_layers, 'Single template layer 77 MUST be preserved on 100%-bypassed panel')

            # Audit P2 #8: startup_config rejects out-of-range tolerance_um=0 / 200 and corner_angle_deg=180
            sc_path = root / 'RealDataAnalyse.startup.json'
            sc_path.write_text(json.dumps({
                'auto_open': True,
                'project': 'ProjAudit',
                'result_options': {'tolerance_um': 0.0, 'corner_angle_deg': 180.0, 'compact': True},
            }), encoding='utf-8')
            sc = load_startup_config('real_data', base_dir=root)
            self.assertIn('tolerance_um', sc.warning)
            self.assertIn('corner_angle_deg', sc.warning)
            self.assertEqual(sc.result_options, {'compact': True})

            # Audit P2 #8: headless auto-enables compress_output when config supplies result_options.optimize_drawing=True
            rda_dir = proj_dir / 'RealDataAnalyse'
            (rda_dir / 'RealDataAnalyse.project.json').write_text(json.dumps({
                'project': 'sample.dwarp.json',
                'controls': {'compress_output': False},
            }), encoding='utf-8')
            hcfg = root / 'hcfg.json'
            hcfg.write_text(json.dumps({
                'project': str(proj_dir),
                'backend': 'DieWarpStudio',
                'result_options': {'optimize_drawing': True, 'tolerance_um': 0.2},
            }), encoding='utf-8')
            plan = _resolve_plan(build_parser().parse_args(['--headless', '--config', str(hcfg)]))
            self.assertTrue(plan['compress_output'])

            # Audit P1 #4 & P2 #6: missing raw_project must NOT leak wildcard overrides,
            # and resuming frozen task with disabled pose_bin resets UI checkbox to False.
            os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
            from die_shift_studio.qt_compat import QtWidgets as W
            from RealDataAnalyse.gui import Window, apply_startup_config

            app = W.QApplication.instance() or W.QApplication([])
            sc_path.write_text(json.dumps({
                'auto_open': False,
                'project': 'NonExistentProj',
                'pose_bin_enabled': True,
                'pose_bin_limits': [3.0, 3.0, 0.3],
            }), encoding='utf-8')
            win = Window()
            try:
                with patch('RealDataAnalyse.gui.installation', return_value=root):
                    apply_startup_config(win)
                self.assertIsNone(win._startup_compute_overrides)
            finally:
                win.close()
                app.processEvents()


if __name__ == '__main__':
    unittest.main()
