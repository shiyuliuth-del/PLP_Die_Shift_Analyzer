"""Selection of rigid copper after adding a zone along an SH22 ownership seam."""
from dataclasses import asdict
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

import numpy as np
import shapely

from die_shift_studio.contact import ContactModel
from die_shift_studio.core import Parameters, build_case, read_gds
from die_shift_studio.fast_preview import GeometryCache
from die_shift_studio.gds_merge import restore_project_geometry
from die_shift_studio.project import normalize_project
from die_shift_studio.reconstruction import Reconstructor
from die_shift_studio.reconstruction_edits import change_zone
from die_shift_studio.reconstruction_zones import live_serial
from die_shift_studio.selection import GeometrySelection
from die_shift_studio.settings import ViewSettings


class Sh22MiddleSelectionTests(TestCase):
    def test_added_zone_exposes_middle_copper_in_draft_and_saved_poses(self):
        directory = Path(__file__).resolve().parents[1] / 'Jobs' / 'SH22'
        project = normalize_project(json.loads((directory/'SH22.dshift.json').read_text(encoding='utf-8')))
        raw = read_gds(directory/project['gds_path'], project['top_cell'])
        data, project = restore_project_geometry(raw, project)
        roles = project['roles']
        case = build_case(data, roles, layer_order=project['layer_order'])
        p = Parameters.from_dict(project['parameters'])
        cache = GeometryCache(data)
        model = ContactModel(data, case, roles, case['connections'], cache, parameters=p)
        cfg = ViewSettings.from_dict(project['settings'])
        layer = '2/0'
        add_point = (-242764., 246177.)
        middle = shapely.Point(-242637., 246168.)
        terminal = shapely.Point(-243410.9, 245356.82)
        idx, = [i for i,g in enumerate(cache.geometries[layer]) if g.covers(shapely.Point(add_point))]
        ref = layer, idx
        zero = np.zeros((len(case['dies']), 3))
        on = SimpleNamespace(isChecked=lambda:True)
        overlay = SimpleNamespace()
        window = SimpleNamespace(data=data, reconstruction_toggle=on, visible_boxes={layer:on},
                                 reconstruction_overlay=overlay, ordered_layers=lambda:[layer])
        picker = SimpleNamespace(w=window)

        def solver(settings):
            engine = Reconstructor(model, p, settings)
            self.addCleanup(engine.close)
            engine.vias_by_target = {ref:engine.vias_by_target[ref]}
            return engine

        def check(frame):
            overlay.between_views = {b['id']:b for b in frame['between_blocks']}
            overlay.endpoint_views = {b['id']:b for b in frame['endpoint_blocks']}
            block, = [b for b in overlay.between_views.values() if b['nominal'].contains(middle)]
            cursor = block['geometry'].representative_point().coords[0]
            self.assertIs(GeometrySelection.find_subregion(picker,cursor), block)
            self.assertIsNone(GeometrySelection.find_endpoint_block(picker,cursor))
            end, = [b for b in overlay.endpoint_views.values() if b['nominal'].contains(terminal)]
            self.assertEqual(GeometrySelection.find_subregion(picker,end['geometry'].representative_point().coords[0])['kind'], 'moving')

        original = solver(cfg)
        base = original.frame(zero, targets={ref}, diagnostics=False, _raw=True)
        current = dict(reconstruction=base, states=zero, rotation_centers=model.bound.centers)
        editor = SimpleNamespace(view_settings=cfg, current_frame=current, engine=SimpleNamespace(reconstructor=original),
                                 invalidate_reconstruction_edit=lambda:None, request_preview=lambda **kwargs:None)
        change_zone(editor, 'add', ref=ref, point=add_point)
        after = editor.view_settings
        self.assertEqual(after.reconstruction_added[-1][-1], 'local')
        check(live_serial(original,after,current,ref,draft=True)['reconstruction'])
        restored = ViewSettings.from_dict(asdict(after))
        self.assertEqual(restored.reconstruction_added, after.reconstruction_added)
        edited = solver(restored)
        for states in (zero, np.array([[4.,-8.,.002],[-5.,7.,-.003]])):
            check(edited.frame(states, targets={ref}, diagnostics=False, _raw=True))
