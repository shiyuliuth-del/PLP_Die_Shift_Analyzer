"""Collaborator DXF and changed-drawing project regression."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import ezdxf
import gdstk
import numpy as np
import shapely

from die_shift_studio.core import read_gds
from die_shift_studio.dxf_export import Snapshot, write
from die_shift_studio.dxf_settings import DxfSettings
from die_shift_studio.gds_merge import restore_project_geometry
from die_shift_studio.gds_shapes import node_fingerprint, shape_nodes
from die_shift_studio.project import normalize_project
from die_shift_studio.project_reconcile import HASH_VERSION, figure_hashes, reconcile
from die_shift_studio.region_export import write_regions


def ring(center, radius, count=64):
    angles = np.arange(count) * (2 * np.pi / count) + .047
    return np.asarray(center) + radius * np.column_stack((np.cos(angles), np.sin(angles)))


class DxfCircleTests(TestCase):
    def test_dxf_roundtrip_preserves_circles_holes_and_open_sectors(self):
        outer = ring((500000., 700000.), 40, 512)
        thin = ring((200, 0), 20)
        pad = shapely.Polygon(outer)
        # The removed sector is closed by a chord, and all remaining vertices
        # are still concyclic. It must stay a polyline.
        partial = shapely.Polygon(ring((0, 200), 15)[8:])
        annulus = shapely.Polygon(ring((0, 0), 40), [ring((0, 0), 10)])
        near_touching = shapely.Polygon(thin, [ring((200, 0), 19.995)])
        polygons = [pad, partial, annulus, near_touching]
        snapshot = Snapshot({f'{layer}/0': (polygon.wkb,) for layer, polygon in enumerate(polygons, 1)}, 'TOP', None, 0)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'drawing.dxf'
            opts = DxfSettings(scale=1.5)
            result = write(snapshot, path, settings=opts)
            entities = {g.dxf.layer: g for g in ezdxf.readfile(path).modelspace()}
            self.assertEqual(result['arcs'], 3)
            circle = entities['L1_D0']
            self.assertEqual(circle.dxftype(), 'CIRCLE')
            np.testing.assert_allclose(tuple(circle.dxf.center), (750000., 1050000., 0.))
            self.assertAlmostEqual(circle.dxf.radius, 60.)
            self.assertEqual(entities['L2_D0'].dxftype(), 'LWPOLYLINE')
            for loop in entities['L3_D0'].paths:
                self.assertEqual([edge.EDGE_TYPE for edge in loop.edges], ['ArcEdge','ArcEdge'])
            self.assertTrue(all(edge.EDGE_TYPE == 'LineEdge'
                                for loop in entities['L4_D0'].paths for edge in loop.edges))
            write(snapshot, path, settings=replace(opts, circle_arcs=False, straighten_vertices=False))
            entities = {g.dxf.layer: g for g in ezdxf.readfile(path).modelspace()}
            self.assertEqual(entities['L1_D0'].dxftype(), 'LWPOLYLINE')
            self.assertEqual(len(entities['L1_D0']), len(outer))

    def test_region_only_converts_standard_extra_shapes(self):
        pad = shapely.Polygon(ring((20, 20), 12))
        moving = shapely.Polygon(ring((80, 20), 12))
        snapshot = Snapshot({'1/0': (pad.wkb,), '2/0': (moving.wkb,)}, 'TOP', None, 0)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'regions.dxf'
            result = write_regions(snapshot, {}, {'1/0':'固定RDL', '2/0':'运动过孔'}, path, include_other=True)
            doc = ezdxf.readfile(path)
            circles = list(doc.modelspace().query('CIRCLE'))
            self.assertEqual([g.dxf.layer for g in circles], ['L2_D0'])
            self.assertEqual(result['arcs'], 1)
            self.assertTrue(result['topology']['L1_D0']['closed'])
            self.assertTrue(all(g.dxftype() == 'LWPOLYLINE' for block in doc.blocks
                                for g in block if block.name.startswith('RDL_')))


def write_source(path, width, replacement_end=40):
    library = gdstk.Library()
    top = library.new_cell('TOP')
    top.add(gdstk.rectangle((0, 0), (10, 10), layer=1),
            gdstk.rectangle((30, 0), (replacement_end, 10), layer=1),
            gdstk.rectangle((60, 0), (70, 10), layer=1),
            gdstk.FlexPath([(2, 5), (8, 5)], width, simple_path=True, layer=2))
    library.write_gds(path)


class ProjectReconcileTests(TestCase):
    def test_changed_gds_keeps_verified_edits_and_drops_stale_copper_references(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'edited.gds'
            write_source(path, width=1.)
            original = read_gds(path)
            cut = ['1/0', 0, [['2/0', 0]], 1., 0., 4., 5.]
            route = ['1/0', 0, 0, [['2/0', 0]], 'route', 0, True]
            box = ['1/0', [(0,0),(9,0),(9,9),(0,9)]]
            kind, xy, _ = shape_nodes(original, '1/0', 2)
            project = normalize_project(dict(schema_version=5, geometry_indexing='merged-v39',
                top_cell='TOP', sha256=original.sha256, roles={'1/0':'固定RDL','2/0':'固定过孔'},
                parameters={'minimum_area_um2': 1.5}, settings=dict(
                    reconstruction_cuts=[cut], reconstruction_via_crossing_overrides=[route],
                    reconstruction_boxes=[box], reconstruction_box_order=['free'],
                    reconstruction_ignored=[['1/0',0],['1/0',1]]),
                deleted_shapes=[['1/0', 2, node_fingerprint(kind, xy)]],
                saved_results={'id':'stale'}, figure_hash_version=HASH_VERSION))
            project['figure_hashes'] = figure_hashes(original, project)
            self.assertEqual(len(project['figure_hashes']), 4)
            write_source(path, width=2., replacement_end=42)
            new = read_gds(path)
            merged, report = reconcile(new, project)
            self.assertEqual((report['figures_kept'], report['figures_changed']), (2, 2))
            self.assertEqual(merged['settings']['reconstruction_ignored'], [('1/0',0)])
            self.assertFalse(merged['settings']['reconstruction_cuts'])
            self.assertFalse(merged['settings']['reconstruction_via_crossing_overrides'])
            self.assertEqual(merged['settings']['reconstruction_boxes'], project['settings']['reconstruction_boxes'])
            self.assertEqual(merged['parameters']['minimum_area_um2'], 1.5)
            self.assertEqual(merged['roles'], project['roles'])
            self.assertNotIn('saved_results', merged)
            filtered, restored = restore_project_geometry(new, normalize_project(merged))
            self.assertEqual(filtered.area_indices['1/0'], [0,1])
            self.assertEqual(restored['settings']['reconstruction_ignored'], [('1/0',0)])

    def test_missing_fingerprints_cannot_authorize_reusing_indexed_edits(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / 'source.gds'
            write_source(file, width=1.)
            source = read_gds(file)
            project = dict(schema_version=5, geometry_indexing='merged-v39', top_cell='TOP',
                           sha256='stale', settings={'drc_waived_refs': [('1/0',0)]}, parameters={})
            self.assertIsNone(reconcile(source, project)[1])
            project.update(figure_hash_version=HASH_VERSION, figure_hashes=[])
            self.assertFalse(reconcile(source, project)[0]['settings']['drc_waived_refs'])
            with self.assertRaises(ValueError):
                normalize_project(dict(project, figure_hashes=[['1/0',0,'b'*64]]*2))


class Sh22EndpointTests(TestCase):
    def test_sh22_both_reported_positions_pick_their_end_copper(self):
        import json
        from types import SimpleNamespace
        from die_shift_studio.contact import ContactModel
        from die_shift_studio.core import Parameters, build_case
        from die_shift_studio.fast_preview import GeometryCache
        from die_shift_studio.reconstruction import Reconstructor
        from die_shift_studio.selection import GeometrySelection
        from die_shift_studio.settings import ViewSettings

        job = Path(__file__).resolve().parents[1]/'Jobs'/'SH22'/'SH22.dshift.json'
        project = normalize_project(json.loads(job.read_text(encoding='utf-8')))
        raw = read_gds(job.parent/project['gds_path'], project['top_cell'])
        data, project = restore_project_geometry(raw, project)
        case = build_case(data, project['roles'], layer_order=project['layer_order'])
        p = Parameters.from_dict(project['parameters'])
        cache = GeometryCache(data)
        model = ContactModel(data, case, project['roles'], case['connections'], cache, parameters=p)
        solver = Reconstructor(model, p, ViewSettings.from_dict(project['settings']))
        targets = {}
        for xy in ((-242332,244932),(-242074,245355)):
            point = shapely.Point(xy)
            index, = [i for i,g in enumerate(cache.geometries['2/0']) if g.covers(point)]
            targets[xy] = ('2/0',index)
        solver.vias_by_target = {ref:solver.vias_by_target[ref] for ref in targets.values()}
        on = SimpleNamespace(isChecked=lambda:True)
        overlay = SimpleNamespace()
        window = SimpleNamespace(data=data,reconstruction_toggle=on,visible_boxes={'2/0':on},
                                 selectable_boxes={'2/0':on},ordered_layers=lambda:['2/0'],
                                 reconstruction_overlay=overlay)
        picker = SimpleNamespace(w=window)

        def from_frame(frame):
            overlay.endpoint_views = {block['id']:block for block in frame['endpoint_blocks']}
            overlay.between_views = {block['id']:block for block in frame['between_blocks']}

        refs = set(targets.values())
        try:
            z = np.zeros((len(case['dies']),3))
            from_frame(solver.frame(z,targets=refs,diagnostics=False,_raw=True))
            selected = [GeometrySelection.find_subregion(picker,xy) for xy in targets]
            self.assertEqual([b['ref'] for b in selected],list(targets.values()))
            self.assertTrue(all('kind' in b and not b['locked'] for b in selected))
            self.assertEqual((selected[0]['kind'],selected[0]['owner']),('moving',0))
            z[0]=[15.,-7.,.001]
            from_frame(solver.frame(z,targets=refs,diagnostics=False,_raw=True))
            x,y=next(iter(targets))
            location=model.moved(shapely.Point(x,y),0,z)
            shifted=GeometrySelection.find_subregion(picker,location.coords[0])
            self.assertEqual(shifted['id'],selected[0]['id'])
            self.assertFalse(shifted['geometry'].equals(shifted['nominal']))
            cfg=replace(solver.settings,reconstruction_endpoint_overrides=((*selected[0]['id'],'static'),))
            frozen=Reconstructor(model,p,cfg,reference=solver)
            try:
                frozen._plans=solver._plans
                frame=frozen.frame(z,targets={selected[0]['ref']},diagnostics=False,_raw=True)
                endpoint=next(b for b in frame['endpoint_blocks'] if b['owner']==0)
                self.assertTrue(endpoint['custom'])
                self.assertEqual(endpoint['mode'],'static')
                self.assertTrue(endpoint['geometry'].equals(endpoint['nominal']))
            finally:frozen.close()
        finally:solver.close()


class NativePadBatchTests(TestCase):
    def test_native_batch_matches_each_individual_grid_subtraction(self):
        from die_shift_studio.native_backend import compute, subtract_areas
        copper=shapely.box(-2.123,-3.01,7.002,5.44)
        pads=tuple(shapely.Point(x,y).buffer(r).wkb for x,y,r in [(0.,0.,1.),(5.,4.,3.),(-.2,-2.,7.)])
        for dbu in (.001,.01,.1):
            expected=tuple(compute('subtract_area',pad,dbu,0.,copper.wkb)[1] for pad in pads)
            self.assertEqual(subtract_areas(pads,copper.wkb,dbu),expected)
