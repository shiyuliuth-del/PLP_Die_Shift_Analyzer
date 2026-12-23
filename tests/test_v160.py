"""V160 regression tests: DXF region export/roundtrip, per-shape drawing reconcile & partition recovery, and perf fast paths."""
from copy import deepcopy
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import gdstk
import numpy as np
import shapely

from die_shift_studio.contact import ContactModel
from die_shift_studio.core import Parameters, build_case, read_gds
from die_shift_studio.dxf_export import snapshot
from die_shift_studio.dxf_input import load as dxf_load
from die_shift_studio.dxf_settings import DxfSettings
from die_shift_studio.fast_preview import GeometryCache
from die_shift_studio.gds_merge import restore_project_geometry
from die_shift_studio.preview import default_motion
from die_shift_studio.project import normalize_project
from die_shift_studio.project_reconcile import (
    HASH_VERSION,
    canonical_polygon_digest,
    figure_geometry_hashes,
    figure_hashes,
    partition_snapshot,
    reconcile,
    recover_modified_partitions,
)
from die_shift_studio.reconstruction import Reconstructor
from die_shift_studio.reconstruction_route import RoutePlan, _fast_single_split, medial_graph, trace
from die_shift_studio.region_export import write_regions
from die_shift_studio.region_import import metadata_for, portable_sections
from die_shift_studio.settings import ViewSettings
from die_shift_studio.stack import Connections


def _circle_pts(cx, cy, r, n=32):
    t = np.arange(n) * (2.0 * np.pi / n)
    return np.column_stack((cx + r * np.cos(t), cy + r * np.sin(t)))


def _write_multi_trace_gds(
    path,
    *,
    prepend_trace=False,
    prepend_via=False,
    rotate_trace_verts=False,
    reverse_trace_winding=False,
    widen_trace1_pad=False,
    reroute_trace2=False,
    move_trace1_fixed_via=False,
    move_trace1_moving_via_dx=0.0,
    fixed_via1_x=None,
    prepend_sliver=False,
    add_short_fillet_on_trace0=False,
):
    """Build a realistic multi-trace single-die GDS for reconcile & export testing."""
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    # Package border (90/0) and Die border (100/0)
    top.add(gdstk.rectangle((-200, -200), (600, 600), layer=90, datatype=0))
    top.add(gdstk.rectangle((-80, -80), (100, 480), layer=100, datatype=0))

    if prepend_via:
        # Insert an extra moving via & fixed via at index 0 to shift all via indices by +1!
        top.add(gdstk.Polygon(_circle_pts(-40, 440, 10), layer=2, datatype=0))
        top.add(gdstk.Polygon(_circle_pts(480, 440, 10), layer=4, datatype=0))

    if prepend_sliver:
        # Tiny 0.1x0.1 = 0.01 um^2 sliver removed by minimum_area_um2=0.5, shifting filtered vs source indices!
        top.add(gdstk.rectangle((-150.0, -150.0), (-149.9, -149.9), layer=3, datatype=0))

    if prepend_trace:
        # Insert an extra RDL trace at index 0 to shift all RDL indices by +1!
        top.add(gdstk.rectangle((-60, 425), (500, 455), layer=3, datatype=0))

    # 4 main traces at y = 0, 120, 240, 360:
    # Trace 0 (y=0): unchanged trace (optionally with tiny ~0.01 um fillet segments)
    # Trace 1 (y=120): candidate for minor pad edit / fixed-via move (partition STILL restorable)
    # Trace 2 (y=240): candidate for radical reroute (partition CANNOT be restored -> regenerate)
    # Trace 3 (y=360): ignored trace (整块静止)
    trace_defs = [
        (0.0, False),
        (120.0, False),
        (240.0, False),
        (360.0, True),
    ]
    for tidx, (y0, _is_ignored) in enumerate(trace_defs):
        if tidx == 0 and add_short_fillet_on_trace0:
            # Polygon with a tiny chamfer step right at 0.010 um edge length
            pts = np.array([
                [-20.0, y0 - 15.0],
                [420.0, y0 - 15.0],
                [420.0, y0 + 14.990],
                [419.990, y0 + 15.0],
                [-20.0, y0 + 15.0],
            ])
        elif tidx == 1 and widen_trace1_pad:
            # Extend and widen the fixed pad far away (x=370..450) without touching x=120..260 cut region!
            pts = np.array([
                [-20.0, y0 - 15.0],
                [370.0, y0 - 15.0],
                [370.0, y0 - 30.0],
                [450.0, y0 - 30.0],
                [450.0, y0 + 30.0],
                [370.0, y0 + 30.0],
                [370.0, y0 + 15.0],
                [-20.0, y0 + 15.0],
            ])
        elif tidx == 2 and reroute_trace2:
            # Dog-leg detour completely away from the old straight corridor at y=240!
            pts = np.array([
                [-20.0, y0 - 15.0],
                [60.0, y0 - 15.0],
                [60.0, y0 + 40.0],
                [340.0, y0 + 40.0],
                [340.0, y0 - 15.0],
                [420.0, y0 - 15.0],
                [420.0, y0 + 15.0],
                [370.0, y0 + 15.0],
                [370.0, y0 + 70.0],
                [30.0, y0 + 70.0],
                [30.0, y0 + 15.0],
                [-20.0, y0 + 15.0],
            ])
        else:
            pts = np.array([
                [-20.0, y0 - 15.0],
                [420.0, y0 - 15.0],
                [420.0, y0 + 15.0],
                [-20.0, y0 + 15.0],
            ])
        if tidx in (0, 3):
            if rotate_trace_verts:
                pts = np.roll(pts, 2, axis=0)
            if reverse_trace_winding:
                pts = pts[::-1]
        top.add(gdstk.Polygon(pts, layer=3, datatype=0))
        mx = move_trace1_moving_via_dx if tidx == 1 else 0.0
        top.add(gdstk.Polygon(_circle_pts(mx, y0, 10.0), layer=2, datatype=0))
        if tidx == 1 and fixed_via1_x is not None:
            fx = float(fixed_via1_x)
        else:
            fx = 415.0 if (tidx == 1 and move_trace1_fixed_via) else 400.0
        top.add(gdstk.Polygon(_circle_pts(fx, y0, 10.0), layer=4, datatype=0))

    lib.write_gds(path)


def _build_project_and_frame(gds_path, *, custom_intervals=None, custom_angles=None, ignored_refs=None):
    roles = {
        '2/0': '运动过孔',
        '3/0': '固定RDL',
        '4/0': '固定过孔',
        '90/0': '封装边框',
        '100/0': '芯片边框',
    }
    order = ['2/0', '3/0', '4/0', '90/0', '100/0']
    raw_data = read_gds(str(gds_path), 'TOP')
    params = Parameters(line_width_um=20.0, line_space_um=20.0, annulus_um=5.0,
                        minimum_area_um2=0.5, minimum_edge_um=0.01)
    view_dict = dict(
        reconstruction_auto=False,
        evaluation_scope='risk',
        reconstruction_ignored=list(ignored_refs or ()),
    )
    project = normalize_project(dict(
        schema_version=5,
        geometry_indexing='merged-v39',
        top_cell='TOP',
        sha256=raw_data.sha256,
        gds_path=Path(gds_path).name,
        roles=roles,
        layer_order=order,
        layer_exports=dict.fromkeys(roles, True),
        parameters=asdict(params),
        settings=view_dict,
        ignored_reconstruction=dict(sha256=raw_data.sha256, top_cell='TOP',
                                    refs=[list(r) for r in (ignored_refs or ())]),
        overlays=dict(reconstruction=True, drc=True),
    ))
    data, project = restore_project_geometry(raw_data, project)
    cache = GeometryCache(data)
    con = Connections(data, roles, order, cache.geometries)
    case = build_case(data, roles, connections=con)
    motions = {k: default_motion(r) for k, r in roles.items()}
    p = Parameters.from_dict(project['parameters'], require_rdl=False)
    model = ContactModel(data, case, roles, con, cache=cache, motions=motions, parameters=p)
    view = ViewSettings.from_dict(project['settings'])
    states = np.zeros((len(case['dies']), 3))

    rec = Reconstructor(model, p, view)
    try:
        frame = rec.frame(states, diagnostics=False, _raw=True)
        # Apply requested custom intervals/angles onto specific trace indices
        intervals = []
        angles = []
        for piece in frame['pieces']:
            plan = piece.get('route_plan')
            if plan is None or piece.get('ignored'):
                continue
            ref = (piece['layer'], piece['index'])
            a, b = (custom_intervals or {}).get(ref, piece['interval'])
            intervals.append((*plan.key, plan.identity, float(a), float(b)))
            if custom_angles and ref in custom_angles:
                for side, ang in custom_angles[ref]:
                    angles.append((*plan.key, plan.identity, int(side), float(ang)))
        view = replace(view, reconstruction_intervals=tuple(intervals), reconstruction_angles=tuple(angles))
        view = view.bind_trace_widths(lambda ref: p.line_width_um)
    finally:
        rec.close()

    rec2 = Reconstructor(model, p, view)
    try:
        frame2 = rec2.frame(states, diagnostics=False, _raw=True)
    finally:
        rec2.close()

    project['settings'] = asdict(view)
    project['figure_hash_version'] = HASH_VERSION
    project['figure_hashes'] = figure_hashes(data, project)
    project['figure_geometry_hashes'] = figure_geometry_hashes(data, project)
    project['partition_snapshot'] = partition_snapshot(data, {'reconstruction': frame2}, project)
    return data, cache, case, model, p, view, project, frame2


class V160DxfExportAndRoundtripTests(unittest.TestCase):
    def test_portable_sections_skips_none_cuts_and_ignored_pieces(self):
        good_near = shapely.LineString([(10, -5), (10, 5)])
        good_far = shapely.LineString([(30, -5), (30, 5)])
        good_area = shapely.box(10, -5, 30, 5)
        rec = dict(pieces=[
            # Ignored piece like REBUG.zip gd55v1222 3/0 #2 (cut=None, nominal_extra_cut=None)
            dict(layer='3/0', index=2, ignored=True, box_invalid=False, cut=None,
                 nominal_extra_cut=None, nominal_regions={'A': shapely.Polygon()}),
            # Orphan piece (cut=None, nominal_extra_cut=None)
            dict(layer='3/0', index=3, orphan=True, box_invalid=False, cut=None,
                 nominal_extra_cut=None, nominal_regions={'A': shapely.Polygon()}),
            # Small-dot point cut
            dict(layer='3/0', index=4, box_invalid=False, cut=shapely.Point(0, 0),
                 nominal_extra_cut=good_far, nominal_regions={'A': good_area}),
            # Valid straight-cut piece
            dict(layer='3/0', index=5, box_invalid=False, cut=good_near,
                 nominal_extra_cut=good_far, nominal_regions={'A': good_area}),
        ])
        rows = portable_sections(rec, {'3/0'}, {}, 0.001)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], '3/0')

    def test_region_export_with_ignored_shape_and_fillet_roundtrips_cleanly(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            gds = root / 'sample.gds'
            _write_multi_trace_gds(gds, add_short_fillet_on_trace0=True)
            data, cache, _, _, params, view, project, frame = _build_project_and_frame(
                gds, ignored_refs=[('3/0', 3)],
            )
            roles = project['roles']
            order = project['layer_order']
            selected = list(roles)
            split = dict(frame, pieces=[dict(q, regions=q['nominal_regions']) for q in frame['pieces']])
            snap = snapshot(data, cache, None, selected=selected, reconstruction=False)
            dxf_opts = DxfSettings()
            out_dxf = root / 'sample_ABC.dxf'
            res = write_regions(
                snap, split, roles, out_dxf, settings=dxf_opts, compensation={}, dbu=data.dbu_um,
                edit_metadata=metadata_for(data, roles, order, params, view, selected, dxf_opts, {}),
                include_other=True,
            )
            self.assertEqual(res['unresolved_regions'], 0)
            self.assertTrue(res['topology']['L3_D0']['closed'])
            self.assertFalse(res['topology']['L3_D0']['overlap'])

            # Re-import the exported ABC DXF: must recover all 3 partitioned zones + 1 ignored with zero warnings!
            imp_data, imp_proj = dxf_load(out_dxf, root / 'reimport')
            self.assertEqual(imp_data.import_warnings, [])
            self.assertTrue(imp_proj.get('overlays', {}).get('reconstruction'))
            self.assertEqual(len(imp_proj['settings'].get('reconstruction_added', ())), 3)
            self.assertEqual(len(imp_proj['settings'].get('reconstruction_ignored', ())), 1)


class V160SelectiveReconcileTests(unittest.TestCase):
    def _reopen_after_edit(self, gds_path, saved_project):
        norm = normalize_project(deepcopy(saved_project))
        new_raw = read_gds(str(gds_path), norm['top_cell'])
        self.assertNotEqual(new_raw.sha256, norm['sha256'])
        reconciled, report = reconcile(new_raw, norm)
        self.assertIsNotNone(report)
        new_data, new_proj = restore_project_geometry(new_raw, reconciled)
        new_data.geometry_cache = GeometryCache(new_data)
        roles = new_proj['roles']
        con = Connections(new_data, roles, new_proj['layer_order'], new_data.geometry_cache.geometries)
        new_data.prepared_case = build_case(new_data, roles, connections=con)
        new_proj, final_report = recover_modified_partitions(new_data, new_proj, report)
        new_proj = normalize_project(new_proj)
        p = Parameters.from_dict(new_proj['parameters'], require_rdl=False)
        view = ViewSettings.from_dict(new_proj['settings'])
        view = replace(view, reconstruction_ignored=tuple(sorted(
            tuple(r) for r in (new_proj.get('ignored_reconstruction') or {}).get('refs', ())
        )))
        motions = {k: default_motion(r) for k, r in roles.items()}
        model = ContactModel(new_data, new_data.prepared_case, roles, con,
                             cache=new_data.geometry_cache, motions=motions, parameters=p)
        rec = Reconstructor(model, p, view)
        try:
            frame = rec.frame(np.zeros((len(new_data.prepared_case['dies']), 3)), diagnostics=False, _raw=True)
        finally:
            rec.close()
        return new_data, new_proj, final_report, frame

    def test_reindexed_rotated_and_reversed_unchanged_shapes_keep_exact_partitions(self):
        with TemporaryDirectory() as tmp:
            gds = Path(tmp) / 'board.gds'
            _write_multi_trace_gds(gds)
            custom_int = {('3/0', 0): (120.0, 210.0), ('3/0', 1): (150.0, 240.0), ('3/0', 2): (180.0, 260.0)}
            custom_ang = {('3/0', 0): [(0, np.pi / 2 + 0.12)]}
            _, _, _, _, _, _, project, orig_frame = _build_project_and_frame(
                gds, custom_intervals=custom_int, custom_angles=custom_ang, ignored_refs=[('3/0', 3)],
            )
            orig_zones = {p['index']: p['nominal_regions']['A'] for p in orig_frame['pieces'] if not p.get('ignored')}

            # User adds a brand-new trace & vias at index 0 (shifting ALL indices +1!),
            # AND CAD rotates vertices & flips winding on traces 0 and 3.
            _write_multi_trace_gds(
                gds, prepend_trace=True, prepend_via=True,
                rotate_trace_verts=True, reverse_trace_winding=True,
            )
            _, new_proj, report, new_frame = self._reopen_after_edit(gds, project)
            self.assertEqual(report['figures_changed'], 0)
            self.assertGreater(report['figures_reindexed'], 0)
            self.assertEqual(report['rows_dropped'], 0)

            # Original traces 0, 1, 2 shifted to indices 1, 2, 3 and MUST keep exact same active zones!
            new_by_idx = {p['index']: p for p in new_frame['pieces']}
            for old_idx in (0, 1, 2):
                new_idx = old_idx + 1
                self.assertIn(new_idx, new_by_idx)
                self.assertLess(
                    orig_zones[old_idx].symmetric_difference(new_by_idx[new_idx]['nominal_regions']['A']).area,
                    0.05,
                )
            # Original ignored trace 3 shifted to index 4 and stays ignored!
            self.assertTrue(new_by_idx[4].get('ignored'))
            # Brand-new trace at index 0 gets an automatic partition cleanly!
            self.assertFalse(new_by_idx[0]['nominal_regions']['A'].is_empty)

    def test_modified_shape_restores_when_possible_and_regenerates_only_when_unrestorable(self):
        with TemporaryDirectory() as tmp:
            gds = Path(tmp) / 'board.gds'
            _write_multi_trace_gds(gds)
            custom_int = {('3/0', 0): (110.0, 200.0), ('3/0', 1): (130.0, 230.0), ('3/0', 2): (140.0, 240.0)}
            _, _, _, _, _, _, project, orig_frame = _build_project_and_frame(
                gds, custom_intervals=custom_int, ignored_refs=[('3/0', 3)],
            )
            orig_zones = {p['index']: p['nominal_regions']['A'] for p in orig_frame['pieces'] if not p.get('ignored')}

            # User manually edits the GDS:
            # - Trace 0 & Trace 3: untouched
            # - Trace 1: widens fixed pad far from cut zone + shifts fixed via slightly -> partition STILL restorable!
            # - Trace 2: completely reroutes trace away from old cut corridor -> CANNOT restore -> regenerate ONLY Trace 2!
            _write_multi_trace_gds(
                gds, widen_trace1_pad=True, move_trace1_fixed_via=True, reroute_trace2=True,
            )
            _, new_proj, report, new_frame = self._reopen_after_edit(gds, project)
            self.assertEqual(report['partitions_restored'], 1)
            self.assertGreaterEqual(report['partitions_regenerated'], 1)

            new_by_idx = {p['index']: p for p in new_frame['pieces']}
            # Trace 0 (unchanged) keeps exact zone
            self.assertLess(orig_zones[0].symmetric_difference(new_by_idx[0]['nominal_regions']['A']).area, 0.05)
            # Trace 1 (modified pad + shifted fixed via) RESTORED its exact original cut position!
            self.assertLess(orig_zones[1].symmetric_difference(new_by_idx[1]['nominal_regions']['A']).area, 0.25)
            # Trace 2 (rerouted completely away) REGENERATED a fresh valid partition on the new corridor!
            self.assertTrue(new_by_idx[2].get('valid', True))
            self.assertFalse(new_by_idx[2]['nominal_regions']['A'].is_empty)
            self.assertGreater(new_by_idx[2]['nominal_regions']['A'].centroid.y, 260.0)
            # Trace 3 (unchanged ignored) stays ignored
            self.assertTrue(new_by_idx[3].get('ignored'))

    def test_legacy_v2_only_project_survives_reindexing_and_winding_flip(self):
        with TemporaryDirectory() as tmp:
            gds = Path(tmp) / 'legacy.gds'
            _write_multi_trace_gds(gds)
            custom_int = {('3/0', 0): (120.0, 210.0), ('3/0', 1): (150.0, 240.0)}
            _, _, _, _, _, _, project, orig_frame = _build_project_and_frame(
                gds, custom_intervals=custom_int, ignored_refs=[('3/0', 3)],
            )
            # Strip V160 fields to simulate a legacy V158/V159 saved project
            project.pop('figure_geometry_hashes', None)
            project.pop('partition_snapshot', None)
            orig_zone0 = next(p['nominal_regions']['A'] for p in orig_frame['pieces'] if p['index'] == 0)

            _write_multi_trace_gds(
                gds, prepend_trace=True, prepend_via=True,
                rotate_trace_verts=True, reverse_trace_winding=True,
            )
            _, _, report, new_frame = self._reopen_after_edit(gds, project)
            self.assertEqual(report['figures_changed'], 0)
            self.assertGreater(report['figures_reindexed'], 0)
            new_by_idx = {p['index']: p for p in new_frame['pieces']}
            self.assertLess(orig_zone0.symmetric_difference(new_by_idx[1]['nominal_regions']['A']).area, 0.05)
            self.assertTrue(new_by_idx[4].get('ignored'))

    def test_gui_write_project_saves_snapshot_and_reconciles_manual_gds_edit(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.gui import MainWindow
        from die_shift_studio.qt_compat import QtWidgets as W
        from qt_shutdown import close_window

        app = W.QApplication.instance() or W.QApplication([])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / 'job1'
            proj_dir.mkdir()
            gds = proj_dir / 'board.gds'
            _write_multi_trace_gds(gds)
            _, _, _, _, _, _, project, frame = _build_project_and_frame(
                gds, custom_intervals={('3/0', 0): (125.0, 205.0), ('3/0', 1): (135.0, 225.0)},
                ignored_refs=[('3/0', 3)],
            )
            proj_file = proj_dir / 'job1.dshift.json'
            proj_file.write_text(json.dumps(project), encoding='utf-8')

            # Now manually modify board.gds inside the project folder!
            _write_multi_trace_gds(gds, prepend_trace=True, prepend_via=True, widen_trace1_pad=True, reroute_trace2=True)

            win = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(W.QMessageBox, 'warning'):
                    win.load_project(proj_file)
                    for _ in range(400):
                        app.processEvents()
                        if win.data is not None and win.worker is None and getattr(win, 'project_path', None) is not None:
                            break
                        import time
                        time.sleep(0.01)
                self.assertIsNotNone(win.data)
                report = getattr(win.data, 'reconcile_report', None)
                self.assertIsNotNone(report)
                self.assertGreater(report['figures_kept'], 0)
                self.assertGreater(report['figures_reindexed'], 0)
                self.assertEqual(report['partitions_restored'], 1)
                self.assertGreaterEqual(report['partitions_regenerated'], 1)
                # Saving again writes fresh figure_geometry_hashes & partition_snapshot cleanly
                win.write_project(proj_file)
                saved = json.loads(proj_file.read_text(encoding='utf-8'))
                self.assertEqual(saved['sha256'], win.data.sha256)
                self.assertIn('figure_geometry_hashes', saved)
                self.assertIn('partition_snapshot', saved)
            finally:
                close_window(app, win)


class V160PerformanceFastPathTests(unittest.TestCase):
    def test_fast_single_split_matches_geos_exact_and_falls_back_on_holes(self):
        # Concave L-shape cut vertically across its right arm (2 crossings)
        l_poly = shapely.Polygon([(0, 0), (100, 0), (100, 20), (20, 20), (20, 100), (0, 100)])
        p0 = np.array([60.0, 10.0])
        perp = np.array([1.0, 0.0])
        v = np.array([-perp[1], perp[0]])
        fast = _fast_single_split(l_poly, p0, perp, 1e-7)
        self.assertIsNotNone(fast)
        pos, neg = fast
        pad = 500.0
        a0, a1 = p0 - v * pad, p0 + v * pad
        h_pos = shapely.Polygon([a0, a1, a1 + perp * pad, a0 + perp * pad])
        h_neg = shapely.Polygon([a0, a1, a1 - perp * pad, a0 - perp * pad])
        self.assertLess(pos.symmetric_difference(l_poly.intersection(h_pos)).area, 1e-9)
        self.assertLess(neg.symmetric_difference(l_poly.intersection(h_neg)).area, 1e-9)
        # 4-crossing diagonal across both arms must cleanly return None (fall back to GEOS)
        perp4 = np.array([0.8, 0.6]); perp4 /= np.linalg.norm(perp4)
        self.assertIsNone(_fast_single_split(l_poly, p0, perp4, 1e-7))
        # Hole polygon must return None (fall back to GEOS)
        holed = shapely.Polygon([(0, 0), (100, 0), (100, 100), (0, 100)],
                                [[(40, 40), (60, 40), (60, 60), (40, 60)]])
        self.assertIsNone(_fast_single_split(holed, np.array([50.0, 50.0]), np.array([1.0, 0.0]), 1e-7))

    def test_medial_graph_returns_two_tuple_and_astar_trace_finds_interior_path(self):
        # U-shaped channel where straight line leaves copper
        u_poly = shapely.Polygon([
            (0, 0), (100, 0), (100, 100), (80, 100), (80, 20), (20, 20), (20, 100), (0, 100),
        ])
        res = medial_graph(u_poly.wkb, 20.0)
        self.assertEqual(len(res), 2)
        path = trace(u_poly, (10.0, 90.0), (90.0, 90.0), 20.0)
        self.assertIsNotNone(path)
        self.assertTrue(u_poly.covers(path))
        self.assertGreater(path.length, 200.0)

    def test_canonical_polygon_digest_invariance(self):
        pts_with_collinear = np.array([[0.0, 0.0], [50.0, 0.0], [100.0, 0.0], [100.0, 20.0], [0.0, 20.0]])
        pts_with_float_fracture = np.array([[0.0, 0.0], [50.0, 1e-12], [100.0, 0.0], [100.0, 20.0], [0.0, 20.0]])
        pts_clean = np.array([[0.0, 0.0], [100.0, 0.0], [100.0, 20.0], [0.0, 20.0]])
        p1 = shapely.Polygon(pts_with_collinear)
        p1b = shapely.Polygon(pts_with_float_fracture)
        p2 = shapely.Polygon(np.roll(pts_clean, 2, axis=0)[::-1])  # rotated, reversed, collinear point dropped
        p3 = shapely.Polygon([[0.0, 0.0], [100.0, 0.0], [100.0, 21.0], [0.0, 21.0]])
        self.assertEqual(canonical_polygon_digest(p1), canonical_polygon_digest(p2))
        self.assertEqual(canonical_polygon_digest(p1b), canonical_polygon_digest(p2))
        self.assertNotEqual(canonical_polygon_digest(p1), canonical_polygon_digest(p3))

    def test_unchanged_rdl_with_shifted_moving_via_preserves_custom_partition(self):
        with TemporaryDirectory() as tmp:
            gds = Path(tmp) / 'board.gds'
            _write_multi_trace_gds(gds)
            custom_int = {('3/0', 0): (110.0, 200.0), ('3/0', 1): (130.0, 230.0)}
            _, _, _, _, _, _, project, orig_frame = _build_project_and_frame(
                gds, custom_intervals=custom_int, ignored_refs=[('3/0', 3)],
            )
            orig_zone1 = next(p['nominal_regions']['A'] for p in orig_frame['pieces'] if p['index'] == 1)
            # Shift ONLY Trace 1's moving via by +2 um (RDL polygon is completely unchanged).
            _write_multi_trace_gds(gds, move_trace1_moving_via_dx=2.0)
            _, _, report, new_frame = V160SelectiveReconcileTests._reopen_after_edit(self, gds, project)
            self.assertEqual(report['partitions_restored'], 1)
            self.assertEqual(report['partitions_regenerated'], 0)
            new_zone1 = next(p['nominal_regions']['A'] for p in new_frame['pieces'] if p['index'] == 1)
            self.assertLess(orig_zone1.symmetric_difference(new_zone1).area, 0.25)

    def test_fixed_via_moved_into_active_zone_rejects_restore_and_regenerates(self):
        with TemporaryDirectory() as tmp:
            gds = Path(tmp) / 'board.gds'
            _write_multi_trace_gds(gds)
            custom_int = {('3/0', 1): (130.0, 230.0)}
            _, _, _, _, _, _, project, _ = _build_project_and_frame(
                gds, custom_intervals=custom_int, ignored_refs=[('3/0', 3)],
            )
            # Move Trace 1's fixed via directly INSIDE old active zone A (x=180) and widen pad so shape is modified!
            _write_multi_trace_gds(gds, widen_trace1_pad=True, fixed_via1_x=180.0)
            _, _, report, new_frame = V160SelectiveReconcileTests._reopen_after_edit(self, gds, project)
            self.assertEqual(report['partitions_restored'], 0)
            self.assertGreaterEqual(report['partitions_regenerated'], 1)
            piece1 = next(p for p in new_frame['pieces'] if p['index'] == 1)
            # Regenerated A must lie strictly between moving via (x=0) and new fixed via (x=180)
            self.assertTrue(piece1.get('valid', True))
            self.assertLess(piece1['nominal_regions']['A'].bounds[2], 175.0)

    def test_deleting_one_die_on_two_die_board_remaps_surviving_die_owner(self):
        with TemporaryDirectory() as tmp:
            gds = Path(tmp) / 'two_die.gds'
            def write_two_die(include_die0=True):
                lib = gdstk.Library(unit=1e-6, precision=1e-9)
                top = lib.new_cell('TOP')
                top.add(gdstk.rectangle((-200, -200), (600, 500), layer=90, datatype=0))
                if include_die0:
                    top.add(gdstk.rectangle((-80, -60), (80, 60), layer=100, datatype=0))
                    top.add(gdstk.rectangle((-20, -15), (420, 15), layer=3, datatype=0))
                    top.add(gdstk.Polygon(_circle_pts(0, 0, 10), layer=2, datatype=0))
                    top.add(gdstk.Polygon(_circle_pts(400, 0, 10), layer=4, datatype=0))
                top.add(gdstk.rectangle((-80, 140), (80, 260), layer=100, datatype=0))
                top.add(gdstk.rectangle((-20, 185), (420, 215), layer=3, datatype=0))
                top.add(gdstk.Polygon(_circle_pts(0, 200, 10), layer=2, datatype=0))
                top.add(gdstk.Polygon(_circle_pts(400, 200, 10), layer=4, datatype=0))
                lib.write_gds(gds)

            write_two_die(include_die0=True)
            _, _, _, _, _, _, project, orig_frame = _build_project_and_frame(
                gds, custom_intervals={('3/0', 1): (140.0, 240.0)},
            )
            orig_zone1 = next(p['nominal_regions']['A'] for p in orig_frame['pieces'] if p['index'] == 1)
            write_two_die(include_die0=False)
            _, new_proj, report, new_frame = V160SelectiveReconcileTests._reopen_after_edit(self, gds, project)
            # Surviving trace remapped to index 0 with die owner 0 (not stale owner 1)!
            intervals = new_proj['settings'].get('reconstruction_intervals', ())
            self.assertEqual(len(intervals), 1)
            self.assertEqual(intervals[0][0], '3/0')
            self.assertEqual(intervals[0][1], 0)
            self.assertEqual(intervals[0][2], 0)
            new_zone0 = next(p['nominal_regions']['A'] for p in new_frame['pieces'] if p['index'] == 0)
            self.assertLess(orig_zone1.symmetric_difference(new_zone0).area, 0.1)

    def test_split_multi_zone_polygon_restores_both_halves(self):
        with TemporaryDirectory() as tmp:
            gds = Path(tmp) / 'split.gds'
            def write_gds(bridge=True):
                lib = gdstk.Library(unit=1e-6, precision=1e-9)
                top = lib.new_cell('TOP')
                top.add(gdstk.rectangle((-200, -200), (600, 400), layer=90, datatype=0))
                top.add(gdstk.rectangle((-80, -80), (80, 280), layer=100, datatype=0))
                # Upper & lower arms joined beyond the fixed vias by a far-right bridge at x=430..460
                top.add(gdstk.rectangle((-20, -15), (460, 15), layer=3, datatype=0))
                top.add(gdstk.rectangle((-20, 185), (460, 215), layer=3, datatype=0))
                if bridge:
                    top.add(gdstk.rectangle((430, -15), (460, 215), layer=3, datatype=0))
                top.add(gdstk.Polygon(_circle_pts(0, 0, 10), layer=2, datatype=0))
                top.add(gdstk.Polygon(_circle_pts(400, 0, 10), layer=4, datatype=0))
                top.add(gdstk.Polygon(_circle_pts(0, 200, 10), layer=2, datatype=0))
                top.add(gdstk.Polygon(_circle_pts(400, 200, 10), layer=4, datatype=0))
                lib.write_gds(gds)

            write_gds(bridge=True)
            # Place explicit cuts on the horizontal arms (x=100..220) of both zones
            _, _, _, _, _, _, project, orig_frame = _build_project_and_frame(gds)
            # Override both zones in snapshot with clean horizontal-arm cuts at x=100..220
            snap_zones = []
            for y0 in (0.0, 200.0):
                snap_zones.append(dict(
                    near=[[100.0, y0 - 15.0], [100.0, y0 + 15.0]],
                    far=[[220.0, y0 - 15.0], [220.0, y0 + 15.0]],
                    point=[160.0, y0],
                    area=120.0 * 30.0,
                    die=0, hinge=False, boxed=False, imported_abc=False,
                ))
            project['partition_snapshot']['shapes'] = [dict(
                ref=['3/0', 0], status='partitioned', zones=snap_zones, between=[], endpoints=[],
            )]
            orig_zones = [shapely.box(100.0, -15.0, 220.0, 15.0), shapely.box(100.0, 185.0, 220.0, 215.0)]
            # Remove bridge -> splits single polygon into 2 independent traces!
            write_gds(bridge=False)
            _, _, report, new_frame = V160SelectiveReconcileTests._reopen_after_edit(self, gds, project)
            self.assertEqual(report['partitions_restored'], 2)
            self.assertEqual(report['partitions_regenerated'], 0)
            new_union = shapely.union_all([p['nominal_regions']['A'] for p in new_frame['pieces']])
            orig_union = shapely.union_all(orig_zones)
            self.assertLess(orig_union.symmetric_difference(new_union).area, 1.0)

    def test_validate_hashes_rejects_malformed_partition_snapshot(self):
        base = dict(schema_version=5, geometry_indexing='merged-v39', figure_hash_version=HASH_VERSION, figure_hashes=[])
        for bad_snap in (
            dict(version=True, dies=[], shapes=[]),
            dict(version=1, dies=[['bad', 0, 0, 0, 1, 1]], shapes=[]),
            dict(version=1, dies=[], shapes=['not-a-dict']),
            dict(version=1, dies=[], shapes=[dict(ref=['3/0', 0], status='unknown', zones=[])]),
            dict(version=1, dies=[], shapes=[dict(ref=['3/0', 0], status='partitioned',
                                                  zones=[dict(near='bad', far=[[0, 0], [1, 0]], point=[0, 0], area=1.0)])]),
            dict(version=1, dies=[], shapes=[dict(ref=['3/0', 0], status='partitioned',
                                                  zones=[dict(near=[[0, 0], [0, 1]], far=[[1, 0], [1, 1]], point=[0.5, 0.5], area=-1.0)])]),
        ):
            with self.assertRaises(ValueError):
                normalize_project(dict(base, partition_snapshot=bad_snap))

    def test_filtered_index_space_partition_snapshot_maps_between_overrides_to_source(self):
        with TemporaryDirectory() as tmp:
            gds = Path(tmp) / 'sliver.gds'
            _write_multi_trace_gds(gds, prepend_sliver=True)
            data, _, _, _, _, _, project, frame = _build_project_and_frame(gds)
            # Confirm area_filter removed source index 0 (sliver), shifting filtered index 0 -> source index 1!
            self.assertEqual(data.area_indices['3/0'][0], 1)
            # Add a filtered-space between override for filtered ref ('3/0', 0) (= source #1)
            proj_filt = deepcopy(project)
            proj_filt['settings']['reconstruction_between_overrides'] = [['3/0', 0, 100.0, 0.0, 'stationary']]
            snap = partition_snapshot(data, {'reconstruction': frame}, proj_filt, settings_filtered=True)
            by_ref = {tuple(e['ref']): e for e in snap['shapes']}
            self.assertIn(('3/0', 1), by_ref)
            self.assertEqual(by_ref[('3/0', 1)]['between'], [[100.0, 0.0, 'stationary']])

    def test_cuda_and_gpu_acceleration_completely_removed_with_legacy_project_compat(self):
        from dataclasses import fields as dc_fields
        from die_shift_studio import acceleration
        pkg_dir = Path(acceleration.__file__).resolve().parent
        # All CUDA runtime/kernel files are gone
        for name in ('cuda_driver.py', 'cuda_kernels.cu', 'cuda_kernels.ptx'):
            self.assertFalse((pkg_dir / name).exists(), f'{name} should be removed')
        for attr in ('capabilities', 'graphics_inventory', '_probe', '_runtime'):
            self.assertFalse(hasattr(acceleration, attr), f'acceleration.{attr} should be removed')
        # ViewSettings no longer has an acceleration field, yet ignores legacy 'acceleration': 'cuda'
        self.assertNotIn('acceleration', {f.name for f in dc_fields(ViewSettings)})
        loaded = ViewSettings.from_dict({'acceleration': 'cuda', 'evaluation_scope': 'risk'})
        self.assertNotIn('acceleration', asdict(loaded))
        # Legacy project JSON containing "acceleration": "cuda" normalizes cleanly
        norm = normalize_project(dict(schema_version=5, settings={'acceleration': 'cuda'}))
        self.assertNotIn('acceleration', norm['settings'])

    def test_fixed_plan_fast_path_skips_choose_on_saved_custom_interval(self):
        with TemporaryDirectory() as tmp:
            gds = Path(tmp) / 'fast_plan.gds'
            _write_multi_trace_gds(gds)
            _, _, case, model, p, view, _, _ = _build_project_and_frame(
                gds, custom_intervals={('3/0', 0): (120.0, 210.0), ('3/0', 1): (140.0, 230.0), ('3/0', 2): (150.0, 240.0)},
                ignored_refs=[('3/0', 3)],
            )
            calls = []
            orig_choose = RoutePlan.choose
            def spy_choose(self_plan, *a, **k):
                calls.append(self_plan.key[:2])
                return orig_choose(self_plan, *a, **k)
            rec = Reconstructor(model, p, view)
            try:
                with patch.object(RoutePlan, 'choose', spy_choose):
                    frame = rec.frame(np.zeros((len(case['dies']), 3)), diagnostics=False, _raw=True)
            finally:
                rec.close()
            self.assertEqual(calls, [], f'Saved custom intervals should hit _try_fixed_plan without calling choose(): {calls}')
            for piece in frame['pieces']:
                if not piece.get('ignored'):
                    self.assertEqual(piece.get('extreme_checks', 0), 0)

    def test_step2a_between_override_does_not_double_remap_die_on_die_deletion(self):
        with TemporaryDirectory() as tmp:
            gds = Path(tmp) / 'three_die.gds'
            def write_three_die(include_die0=True, shift_die2_via=0.0):
                lib = gdstk.Library(unit=1e-6, precision=1e-9)
                top = lib.new_cell('TOP')
                top.add(gdstk.rectangle((-200, -200), (700, 700), layer=90, datatype=0))
                if include_die0:
                    top.add(gdstk.rectangle((-80, -60), (80, 60), layer=100, datatype=0))
                    top.add(gdstk.rectangle((-20, -15), (420, 15), layer=3, datatype=0))
                    top.add(gdstk.Polygon(_circle_pts(0, 0, 10), layer=2, datatype=0))
                    top.add(gdstk.Polygon(_circle_pts(400, 0, 10), layer=4, datatype=0))
                # Die 1 at y=200
                top.add(gdstk.rectangle((-80, 140), (80, 260), layer=100, datatype=0))
                top.add(gdstk.rectangle((-20, 185), (420, 215), layer=3, datatype=0))
                top.add(gdstk.Polygon(_circle_pts(0, 200, 10), layer=2, datatype=0))
                top.add(gdstk.Polygon(_circle_pts(400, 200, 10), layer=4, datatype=0))
                # Die 2 at y=400 (long trace with 2 serial zones + between block at x=200)
                top.add(gdstk.rectangle((-80, 340), (80, 460), layer=100, datatype=0))
                top.add(gdstk.rectangle((-20, 385), (520, 415), layer=3, datatype=0))
                top.add(gdstk.Polygon(_circle_pts(shift_die2_via, 400, 10), layer=2, datatype=0))
                top.add(gdstk.Polygon(_circle_pts(500, 400, 10), layer=4, datatype=0))
                lib.write_gds(gds)

            write_three_die(include_die0=True, shift_die2_via=0.0)
            _, _, _, _, _, _, project, _ = _build_project_and_frame(gds)
            # Attach two serial zones + a 'die:2' between_override at (220, 400) on Trace 2 (Die 2)
            for entry in project['partition_snapshot']['shapes']:
                if tuple(entry['ref']) == ('3/0', 2):
                    entry['zones'] = [
                        dict(near=[[80.0, 385.0], [80.0, 415.0]], far=[[150.0, 385.0], [150.0, 415.0]],
                             point=[115.0, 400.0], area=70.0 * 30.0, die=2, hinge=False, boxed=False, imported_abc=False),
                        dict(near=[[300.0, 385.0], [300.0, 415.0]], far=[[380.0, 385.0], [380.0, 415.0]],
                             point=[340.0, 400.0], area=80.0 * 30.0, die=2, hinge=False, boxed=False, imported_abc=False),
                    ]
                    entry['between'] = [[220.0, 400.0, 'die:2']]
            project['settings']['reconstruction_between_overrides'] = [['3/0', 2, 220.0, 400.0, 'die:2']]
            project['figure_hashes'] = figure_hashes(read_gds(str(gds), 'TOP'), project)

            # Delete Die 0 (Die 1 -> 0, Die 2 -> 1) AND shift Die 2's moving via by +2 um (triggers Step 2A -> 2C!)
            write_three_die(include_die0=False, shift_die2_via=2.0)
            _, new_proj, report, _ = V160SelectiveReconcileTests._reopen_after_edit(self, gds, project)
            self.assertEqual(report['partitions_restored'], 1)
            betweens = [row for row in new_proj['settings'].get('reconstruction_between_overrides', ())
                        if tuple(row[:2]) == ('3/0', 1)]
            self.assertEqual(len(betweens), 1)
            self.assertEqual(betweens[0][4], 'die:1')


if __name__ == '__main__':
    unittest.main()
