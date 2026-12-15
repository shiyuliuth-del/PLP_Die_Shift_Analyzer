"""Universal bridge-zone compression pass-through, sub-DBU diagonal seam quantization,
hinge-pin coverage under explicit edge overrides, and compute/export/save optimizations."""
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import gdstk
import numpy as np
import shapely

from die_shift_studio.connection_curves import compressed_faces
from die_shift_studio.dxf_circles import circle
from die_shift_studio.dxf_export import Snapshot, write as write_dxf
from die_shift_studio.dxf_straighten import node_count, straighten_polygon
from die_shift_studio.hinge_edges import triangle_patch
from die_shift_studio.layout_export import write as write_layout
from die_shift_studio.oas_stream import polygon_record, polygon_rings, record_at
from die_shift_studio.project_results import decode, encode
from die_shift_studio.reconstruction import compose_feature
from die_shift_studio.reconstruction_edits import key
from die_shift_studio.session_cache import EphemeralCache
from die_shift_studio.settings import ViewSettings
from die_shift_studio.short_edges import contract, has_short
from die_shift_studio.topology_checks import BRANCH_CONTACT
from test_v120_manual_zone import REF, evaluate, fixture


class UniversalBridgeZoneTests(TestCase):
    def test_compressed_faces_allows_single_strip_passthrough_and_rejects_remote_fork(self):
        # Single strip: near cut at x=100, far cut at x=120 (nominal gap = 20 um).
        near = shapely.LineString([(100.0, -10.0), (100.0, 10.0)])
        far = shapely.LineString([(120.0, -10.0), (120.0, 10.0)])
        # Moving side shifts +30 um right, completely passing through far cut (now at x=130).
        moved = shapely.LineString([(130.0, -10.0), (130.0, 10.0)])
        res = compressed_faces(near, far, moved, far, 0.001)
        self.assertIsNotNone(res)
        bridge, patch = res
        self.assertTrue(bridge.is_valid and bridge.geom_type == 'Polygon')
        self.assertAlmostEqual(bridge.area, 200.0, places=3)
        self.assertTrue(patch.covers(shapely.box(120.0, -10.0, 130.0, 10.0)))

        # Stretched strip (moves LEFT by 20 um, gap increases from 20 -> 40): must NOT match.
        stretched = shapely.LineString([(80.0, -10.0), (80.0, 10.0)])
        self.assertIsNone(compressed_faces(near, far, stretched, far, 0.001))

        # Remote fork (nominal gap = 500 um, small 20 um pose travel): must NEVER match.
        remote_far = shapely.LineString([(600.0, -10.0), (600.0, 10.0)])
        small_move = shapely.LineString([(120.0, -10.0), (120.0, 10.0)])
        self.assertIsNone(compressed_faces(near, remote_far, small_move, remote_far, 0.001))

    def test_compose_feature_completes_single_strip_compression_passthrough(self):
        # Source bar [0..300] x [-10..10], strip [100..120], rigids [0..100] and [120..300].
        source = shapely.box(0.0, -10.0, 300.0, 10.0)
        nom_a = shapely.box(100.0, -10.0, 120.0, 10.0)
        nom_c = shapely.box(0.0, -10.0, 100.0, 10.0)
        nom_b = shapely.box(120.0, -10.0, 300.0, 10.0)
        # Shift moving rigid +35 um so it passes completely past x=120 into fixed rigid.
        posed_c = shapely.box(35.0, -10.0, 135.0, 10.0)
        cut = shapely.LineString([(100.0, -10.0), (100.0, 10.0)])
        nom_far = shapely.LineString([(120.0, -10.0), (120.0, 10.0)])
        moved_cut = shapely.LineString([(135.0, -10.0), (135.0, 10.0)])
        # Inverted strip produced before compression recovery.
        inv_a = shapely.box(120.0, -10.0, 135.0, 10.0)
        row = dict(
            die=0,
            graph_members=('m0',),
            cut=cut,
            nominal_extra_cut=nom_far,
            moved_cut=moved_cut,
            extra_cut=nom_far,
            nominal_regions=dict(A=nom_a, B=nom_b, C=nom_c),
            regions=dict(A=inv_a, B=nom_b, C=posed_c),
            branch_rigid=((nom_c, posed_c), (nom_b, nom_b)),
            connection_failed=False,
            valid=True,
            warning='',
        )
        geom, _ = compose_feature(source, [row], 0.001, True)
        self.assertTrue(geom.is_valid and geom.geom_type == 'Polygon' and not geom.interiors)
        self.assertIsNone(row.get('branch_conflict'))
        self.assertFalse(row['connection_failed'])
        self.assertAlmostEqual(geom.area, shapely.box(35.0, -10.0, 300.0, 10.0).area, places=2)

    def test_compose_feature_prevents_half_dbu_diagonal_quantization_slit(self):
        # Construct an exact collinear T-junction on a long diagonal seam where
        # independent 0.001 um grid snapping splits the two polygons into a MultiPolygon.
        p_pin = (-242914.54203808962, 245950.00553375916)
        p_far = (-242911.463405, 246278.928013)
        t = 0.132685
        p_mid = (p_pin[0] + t * (p_far[0] - p_pin[0]), p_pin[1] + t * (p_far[1] - p_pin[1]))
        # Triangle A has side p_pin -> p_far (no intermediate vertex); rigid C has side p_mid -> p_far.
        tri = shapely.Polygon([p_pin, (-242872.517, 246250.31), p_far])
        rigid_c = shapely.Polygon([p_far, (-243050.0, 246278.0), (-243050.0, 245993.0), p_mid])
        rigid_b = shapely.Polygon([p_pin, (-242872.517, 246250.31), (-242750.0, 246000.0)])
        source = shapely.union_all([tri, rigid_c, rigid_b])
        self.assertEqual(source.geom_type, 'Polygon')

        # 1) triangle_patch inserts collinear p_mid directly on the cut edge.
        patched = triangle_patch(p_pin, [p_far, (-242872.517, 246250.31)], 'linear', (), {}, 0.001, cut_nodes=[p_mid])
        self.assertEqual(
            shapely.union_all([shapely.set_precision(patched, 0.001), shapely.set_precision(rigid_c, 0.001)], grid_size=0.001).geom_type,
            'Polygon',
        )

        # 2) Even without cut_nodes, compose_feature's raw-union joint-snap fallback keeps 1 Polygon.
        row = dict(
            die=0,
            graph_members=('m0',),
            hinge=shapely.Point(p_pin),
            nominal_regions=dict(A=tri, B=rigid_b, C=rigid_c),
            regions=dict(A=tri, B=rigid_b, C=rigid_c),
            branch_rigid=((rigid_c, rigid_c), (rigid_b, rigid_b)),
            connection_failed=False,
            valid=True,
            warning='',
        )
        geom, _ = compose_feature(source, [row], 0.001, True)
        self.assertEqual(geom.geom_type, 'Polygon')
        self.assertTrue(geom.is_valid and not geom.interiors)

    def test_hinge_moved_outward_expansion_keeps_pin_covered_valid(self):
        # Explicit die:0 overrides on both pin-side edges expanding outward by (0, -8)
        # naturally put the nominal pin inside solid copper; must not trigger hard failure.
        source = shapely.Polygon([
            (0, -10), (300, -10), (300, 10), (0, 10),
        ])
        base = fixture(True, True, ViewSettings(reconstruction_style='linear'), source)
        try:
            plan = next(e['plan'] for e in base._plans_for_all_poses(None) if e['plan'] is not None)
            ident = key(plan)
        finally:
            base.close()
        cfg = ViewSettings(
            reconstruction_style='linear',
            reconstruction_intervals=((*ident, 95., 115.),),
            reconstruction_angles=((*ident, 0, 3 * math.pi / 4), (*ident, 1, math.pi / 4)),
            reconstruction_hinge_edge_overrides=(
                (*ident, 0, 0, 'die:0'),
                (*ident, 1, 0, 'die:0'),
                (*ident, 1, 1, 'static'),
            ),
        )
        r = fixture(True, True, cfg, source)
        self.addCleanup(r.close)
        pose = np.array([[0.0, -8.0, 0.0]])
        fr = evaluate(r, pose)
        self.assertEqual(fr['hard_failures'], ())
        self.assertTrue(fr['electrically_valid'])


class ComputeAndExportOptimizationTests(TestCase):
    def test_ephemeral_cache_size_estimate_and_eviction(self):
        cache = EphemeralCache(budget=65536, max_entries=4)
        poly = shapely.Point(0, 0).buffer(10, quad_segs=16)
        arr = np.zeros((16, 2), dtype=float)
        for i in range(6):
            cache.put(f'k{i}', {'poly': poly, 'arr': arr, 'b': b'hello'})
        self.assertEqual(len(cache.memory), 4)
        self.assertIsNone(cache.get('k0'))
        self.assertIsNotNone(cache.get('k5'))

    def test_dxf_circle_closed_form_and_straighten_shortcut(self):
        theta = np.linspace(0, 2 * math.pi, 32, endpoint=False)
        ring = np.column_stack([1234.5 + 15.0 * np.cos(theta), -5678.25 + 15.0 * np.sin(theta)])
        cx, cy, r = circle(ring)
        self.assertAlmostEqual(cx, 1234.5, places=6)
        self.assertAlmostEqual(cy, -5678.25, places=6)
        self.assertAlmostEqual(r, 15.0, places=6)

        rect = shapely.box(0, 0, 50, 20)
        self.assertIs(straighten_polygon(rect, 1.0), rect)
        self.assertEqual(node_count(rect), 5)

        self.assertFalse(has_short(rect, 1.0))
        self.assertIs(contract(rect, 1.0), rect)

    def test_export_dxf_oas_gds_and_project_results_roundtrip(self):
        p1 = shapely.box(0, 0, 100, 40)
        p2 = shapely.Point(50, 20).buffer(8, quad_segs=16)
        ring_with_hole = p1.difference(p2)
        snap = Snapshot(
            layers={'2/0': (ring_with_hole.wkb,), '1/0': (p2.wkb,)},
            top_name='TOP',
            states=np.zeros((1, 3)),
            ignored_count=0,
            minimum_edge_um=0.5,
        )
        with TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            dxf_res = write_dxf(snap, tmp / 'test.dxf')
            self.assertEqual(dxf_res['polygons'], 2)
            self.assertEqual(len(dxf_res['sha256']), 64)

            oas_res = write_layout(snap, tmp / 'test.oas', 0.001)
            self.assertEqual(oas_res['format'], 'OAS')
            self.assertTrue(gdstk.read_oas(tmp / 'test.oas').top_level())

            gds_res = write_layout(snap, tmp / 'test.gds', 0.001)
            self.assertEqual(gds_res['format'], 'GDS')
            self.assertTrue(gdstk.read_gds(tmp / 'test.gds').top_level())

        # Verify inline OAS polygon_record encoding matches polygon_rings output.
        rings = list(polygon_rings((p2.wkb,), 0.001))
        self.assertEqual(len(rings), 1)
        rec = record_at(polygon_record(1, 0, rings[0]))
        self.assertTrue(rec.startswith(b'\x15\x3b'))

        # Verify project_results encode/decode round-trip.
        payload = {
            'geom': ring_with_hole,
            'arr': np.array([[1.5, -2.5]], dtype=np.float64),
            'raw': b'abc',
            'nested': (1, True, None, 'ok', {10, 20}),
        }
        restored = decode(encode(payload))
        self.assertTrue(restored['geom'].equals(ring_with_hole))
        self.assertTrue(np.array_equal(restored['arr'], payload['arr']))
        self.assertEqual(restored['raw'], b'abc')
        self.assertEqual(restored['nested'], payload['nested'])
