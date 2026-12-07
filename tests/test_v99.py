"""V99 regressions: per-chip rotated OAS cells, native DRC equivalence, and UI drag consistency."""
from pathlib import Path
import json
import math
import tempfile
import threading
import unittest
from dataclasses import replace

import gdstk
import klayout.db as k
import numpy as np
from shapely import Polygon, Point, box

from die_shift_studio.core import GDSData, Parameters, build_case, read_gds
from die_shift_studio.drc import rule_region
from die_shift_studio.fast_preview import GeometryCache
from die_shift_studio.measured_core import Session, batch_pose_rows, pose_parameters
from die_shift_studio.native_backend import compute_width_space
from die_shift_studio.oas_stream import Store, verify_crc
from die_shift_studio.project import normalize_project
from die_shift_studio.resources import cancel_check, set_ui_interaction, ui_priority_scope
from die_shift_studio.settings import ViewSettings


def _read_klayout_regions(path):
    layout = k.Layout()
    layout.read(str(path))
    top = layout.top_cell()
    return {
        (info.layer, info.datatype): k.Region(top.begin_shapes_rec(layer)).flatten()
        for layer in layout.layer_indexes()
        for info in [layout.get_info(layer)]
    }


def _two_die_session():
    roles = {
        '127/0': '封装边框',
        '128/0': '芯片边框',
        '4/0': '运动过孔',
        '5/0': '固定RDL',
        '6/0': '固定过孔',
    }
    board = box(-300, -200, 350, 250)
    die1 = box(-200, -80, -40, 80)
    die2 = box(40, -80, 200, 80)
    mv1 = Point(-120, 0).buffer(8, quad_segs=16)
    mv2 = Point(120, 0).buffer(8, quad_segs=16)
    rdl1 = box(-135, -15, -10, 15)
    rdl2 = box(10, -15, 135, 15)
    fv1 = Point(-20, 0).buffer(8, quad_segs=16)
    fv2 = Point(20, 0).buffer(8, quad_segs=16)
    layers = {
        '127/0': [np.asarray(board.exterior.coords)],
        '128/0': [np.asarray(die1.exterior.coords), np.asarray(die2.exterior.coords)],
        '4/0': [np.asarray(mv1.exterior.coords), np.asarray(mv2.exterior.coords)],
        '5/0': [np.asarray(rdl1.exterior.coords), np.asarray(rdl2.exterior.coords)],
        '6/0': [np.asarray(fv1.exterior.coords), np.asarray(fv2.exterior.coords)],
    }
    order = ['6/0', '5/0', '4/0', '128/0', '127/0']
    data = GDSData('two-die.gds', 'two-die', 'TOP', ['TOP'], 0.001, layers, roles)
    case = build_case(data, roles, layer_order=order)
    p = Parameters(line_width_um=10., line_space_um=10., annulus_um=3., moving_annulus_um=3.)
    cache = GeometryCache(data)
    cfg = ViewSettings()
    session = Session(data, case, roles, {}, p, cfg, cache)
    session.prepare()
    return session


class V99Tests(unittest.TestCase):
    def test_width_space_combined_matches_separate(self):
        copper = box(0, 0, 100, 8).union(box(0, 14, 100, 22)).union(box(0, 0, 8, 22))
        dbu = 0.001
        w_sep = rule_region(copper, 10., dbu, 'width')
        s_sep = rule_region(copper, 10., dbu, 'space')
        w_comb, s_comb = compute_width_space(copper.wkb, dbu, 10., 10.)
        self.assertTrue(w_sep.equals(w_comb))
        self.assertTrue(s_sep.equals(s_comb))

    def test_per_die_rotated_cell_compression_both_cell_modes(self):
        session = _two_die_session()
        try:
            session.p = replace(session.p, die_pivots=[['custom', 31.5, -17.25], ['custom', 68.5, 22.85]])
            poses = [
                # Package 0: rotated both dies around default DSA center
                [
                    dict(die=1, dx_um=4.5, dy_um=-3.2, angle_deg=0.45),
                    dict(die=2, dx_um=-2.8, dy_um=5.1, angle_deg=-0.62),
                ],
                # Package 1: uploaded centers must not override the frozen project.
                [
                    dict(die=1, dx_um=-3.0, dy_um=2.0, angle_deg=-0.35, rotation_center_um=[-110.0, 10.0]),
                    dict(die=2, dx_um=3.5, dy_um=-4.0, angle_deg=0.50, rotation_center_um=[130.0, -5.0]),
                ],
                # Package 2: zero pose / nominal bypass
                None,
            ]
            states, parameters = pose_parameters(session.case, session.p, batch_pose_rows(session, poses[1], True))
            session.model(parameters)
            bound = session._full_bound(parameters)
            centers = np.array([die.centroid.coords[0] for die in session.case['dies']])
            moved = bound.transform_points(centers, np.arange(len(centers)), states)
            np.testing.assert_allclose(moved - centers, [[-3,2],[3.5,-4]], atol=1e-10)
            np.testing.assert_allclose(bound.centers - centers, [[31.5,-17.25],[68.5,22.85]], atol=1e-10)
            origin = session.case['board'].bounds[:2]
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                outputs = {}
                for create_cells in (True, False):
                    for compress in (False, True):
                        path = root / f'cc{int(create_cells)}_cmp{int(compress)}.oas'
                        store = Store(
                            root,
                            session.data.dbu_um,
                            create_cells=create_cells,
                            compress_output=compress,
                            static_layers=session.static_output_layers() if compress else (),
                            load_nominal=session._nominal_wkbs if compress else None,
                            die_cells=session.die_cell_bodies() if compress else None,
                            package_center=session.case['board'].centroid.coords[0],
                        )
                        try:
                            for idx, rows in enumerate(poses):
                                pos = (idx * 800.0, idx * -500.0)
                                name = f'PKG_{idx}'
                                if rows is None:
                                    store.add_nominal(
                                        name,
                                        pos,
                                        origin,
                                        lambda: session.nominal_snapshot().layers,
                                        load_snapshot=lambda: session.nominal_snapshot(compress_output=compress),
                                    )
                                else:
                                    batch_rows = batch_pose_rows(session, rows, idx==1)
                                    _, snap, _ = session.run(batch_rows, preview=False, compress_output=compress)
                                    store.add(
                                        name,
                                        snap.layers,
                                        pos,
                                        origin,
                                        fixed_sources=snap.fixed_sources,
                                        die_placements=snap.die_placements,
                                    )
                            receipt = store.write(path)
                        finally:
                            store.close()
                        self.assertTrue(verify_crc(path))
                        outputs[create_cells, compress] = (path, receipt)

                for create_cells in (True, False):
                    plain_path, _ = outputs[create_cells, False]
                    comp_path, comp_receipt = outputs[create_cells, True]
                    lib = gdstk.read_oas(comp_path)
                    cell_names = {c.name for c in lib.cells}
                    self.assertIn('G_DIE_1', cell_names)
                    self.assertIn('G_DIE_2', cell_names)
                    self.assertIn('G_COMMON', cell_names)
                    self.assertEqual(comp_receipt['unique_geometry_cells'], 3)

                    # Local origins are chip centers even with offset project pivots.
                    for die_name in ('G_DIE_1', 'G_DIE_2'):
                        die_cell = next(c for c in lib.cells if c.name == die_name)
                        layers_in_die = {(p.layer, p.datatype) for p in die_cell.polygons}
                        self.assertEqual(layers_in_die, {(128, 0), (4, 0)})
                        bb = die_cell.bounding_box()
                        cx = 0.5 * (bb[0][0] + bb[1][0])
                        cy = 0.5 * (bb[0][1] + bb[1][1])
                        self.assertLess(abs(cx), 1e-2)
                        self.assertLess(abs(cy), 1e-2)

                    top = lib.top_level()[0]
                    common = next(c for c in lib.cells if c.name == 'G_COMMON')
                    board, = common.get_polygons(layer=127,datatype=0)
                    np.testing.assert_allclose(np.mean(board.bounding_box(),axis=0), (0,0), atol=.001)
                    if create_cells:
                        pkg_cells = [c for c in lib.cells if c.name.startswith('PKG_')]
                        self.assertEqual(len(pkg_cells), 3)
                        for pkg in pkg_cells:
                            ref_names = {r.cell_name for r in pkg.references}
                            self.assertEqual(ref_names, {'G_COMMON', 'G_DIE_1', 'G_DIE_2'})
                        pkg0 = next(c for c in pkg_cells if c.name == 'PKG_0')
                        angles = {r.cell_name: math.degrees(r.rotation) for r in pkg0.references}
                        self.assertAlmostEqual(angles['G_DIE_1'], 0.45, places=6)
                        self.assertAlmostEqual(angles['G_DIE_2'], -0.62, places=6)
                    else:
                        ref_counts = {}
                        for r in top.references:
                            ref_counts[r.cell_name] = ref_counts.get(r.cell_name, 0) + 1
                        self.assertEqual(ref_counts, {'G_COMMON': 3, 'G_DIE_1': 3, 'G_DIE_2': 3})

                    # Compare expanded geometry via KLayout
                    reg_plain = _read_klayout_regions(plain_path)
                    reg_comp = _read_klayout_regions(comp_path)
                    self.assertEqual(set(reg_plain.keys()), set(reg_comp.keys()))
                    for layer_key in reg_plain:
                        xor = reg_plain[layer_key] ^ reg_comp[layer_key]
                        if layer_key in ((127, 0), (5, 0), (6, 0)):
                            self.assertTrue(xor.is_empty(), f'Layer {layer_key} XOR not empty')
                        else:
                            # Rotated OASIS placement vs pre-rotated integer polygon can differ by <= 1 DBU on edges.
                            # Shrinking XOR by 1 DBU (1 unit) must be completely empty.
                            self.assertTrue(xor.sized(-1).is_empty(), f'Layer {layer_key} shifted beyond 1 DBU')
        finally:
            session.close()

    def test_ui_interaction_priority_exempts_main_and_ui_priority(self):
        set_ui_interaction(True)
        try:
            # Main thread never blocks
            cancel_check()
            # Exempt worker thread never blocks
            ran = []
            def fast_worker():
                with ui_priority_scope():
                    cancel_check()
                    ran.append(True)
            t = threading.Thread(target=fast_worker)
            t.start(); t.join(timeout=2)
            self.assertEqual(ran, [True])
        finally:
            set_ui_interaction(False)


if __name__ == '__main__':
    unittest.main()
