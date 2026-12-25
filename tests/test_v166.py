"""V166 regression tests: Die_Shift_Analyze.startup.json DieShiftWorkbench layer-definition support."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import gdstk

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from die_shift_studio.qt_compat import QtWidgets as W
from die_shift_studio.project import normalize_project
from die_shift_studio.startup_config import (
    SHARED_CONFIG_NAME,
    StartupConfig,
    apply_startup_layer_overrides,
    load_startup_config,
)
from die_shift_studio.gui import MainWindow, apply_startup_config as apply_dsa_startup
from qt_shutdown import close_window


def _make_six_layer_gds(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    # 1/0: chip border, 2/0: package border, 10/0: fixed RDL, 20/0: moving RDL, 21/0: moving via, 99/0: keepout
    top.add(gdstk.rectangle((-100, -100), (100, 100), layer=1, datatype=0))
    top.add(gdstk.rectangle((-500, -300), (500, 300), layer=2, datatype=0))
    top.add(gdstk.rectangle((20, -25), (320, 25), layer=10, datatype=0))
    top.add(gdstk.rectangle((-40, -20), (60, 20), layer=20, datatype=0))
    top.add(gdstk.regular_polygon((40, 0), 12, 16, layer=21, datatype=0))
    top.add(gdstk.rectangle((380, -80), (440, 80), layer=99, datatype=0))
    lib.write_gds(str(path))
    return path


def _make_existing_project(folder: Path, name: str = 'WorkbenchCase') -> tuple[Path, Path]:
    gds_path = _make_six_layer_gds(folder / f'{name}.gds')
    proj_path = folder / f'{name}.dshift.json'
    proj = {
        'schema_version': 5,
        'gds_path': gds_path.name,
        'top_cell': 'TOP',
        'roles': {
            '1/0': '不参与',
            '2/0': '不参与',
            '10/0': '不参与',
            '20/0': '固定RDL',
            '21/0': '固定过孔',
            '99/0': '不参与',
        },
        'layer_order': ['99/0', '21/0', '20/0', '10/0', '2/0', '1/0'],
        'visibility': {
            '1/0': False,
            '2/0': False,
            '10/0': False,
            '20/0': True,
            '21/0': True,
            '99/0': True,
        },
        'layer_exports': {
            '1/0': False,
            '2/0': False,
            '10/0': False,
            '20/0': True,
            '21/0': True,
            '99/0': True,
        },
        'layer_compensation': {
            '10/0': 3.0,
            '20/0': 2.0,
        },
        'parameters': {},
    }
    proj_path.write_text(json.dumps(proj, ensure_ascii=False, indent=2), encoding='utf-8')
    return proj_path, gds_path


def _wait_dsa(app, win, timeout=15.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        app.processEvents()
        if win.worker is None and not win.preview_workers and win.preview_pending is None:
            time.sleep(0.02)
            app.processEvents()
            if win.worker is None and not win.preview_workers and win.preview_pending is None:
                return
        time.sleep(0.01)


class TestV166StartupConfigLayerParsing(unittest.TestCase):
    def test_backward_compat_missing_layer_fields(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_existing_project(root / 'Jobs' / 'Legacy', 'Legacy')
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({'auto_open': True, 'project': str(proj)}),
                encoding='utf-8',
            )
            cfg = load_startup_config('die_shift', base_dir=root)
            self.assertTrue(cfg.enabled)
            self.assertEqual(cfg.project, proj.resolve())
            self.assertFalse(cfg.has_layer_overrides)
            self.assertIsNone(cfg.roles)
            self.assertIsNone(cfg.layer_order)
            self.assertIsNone(cfg.visibility)
            self.assertIsNone(cfg.layer_exports)
            self.assertIsNone(cfg.layer_compensation)
            self.assertIsNone(cfg.layer_definition)
            self.assertEqual(cfg.warning, '')

            raw = json.loads(proj.read_text(encoding='utf-8'))
            updated, changed, exp_comp = apply_startup_layer_overrides(raw, cfg)
            self.assertFalse(changed)
            self.assertEqual(exp_comp, {})
            self.assertIs(updated, raw)

    def test_real_data_app_ignores_die_shift_layer_fields(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_existing_project(root / 'Jobs' / 'Shared', 'Shared')
            (root / SHARED_CONFIG_NAME).write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj),
                    'roles': {'1/0': '芯片边框'},
                    'layer_order': ['1/0', '2/0'],
                    'visibility': {'1/0': True},
                    'layer_exports': {'1/0': True},
                    'layer_compensation': {'10/0': 1.5},
                    'layer_definition': {'card': 'v1'},
                }),
                encoding='utf-8',
            )
            rda = load_startup_config('real_data', base_dir=root)
            self.assertTrue(rda.enabled)
            self.assertFalse(rda.has_layer_overrides)
            self.assertEqual(rda.warning, '')

    def test_parse_all_six_fields_aliases_zero_comp_and_section_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_existing_project(root / 'Jobs' / 'Case1', 'Case1')
            raw_layer_def = {
                'schema': 'workbench-layer-def-v1',
                'stack': [{'layer': '1/0', 'name': 'DIE'}, {'layer': '10/0', 'name': 'RDL1'}],
                'meta': {'author': 'workbench'},
            }
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj),
                    'roles': {
                        '1/0': '芯片边框',
                        '2/0': '封装边框',
                        '10/0': '固定RDL',
                        '20/0': '晶圆段RDL',   # legacy alias -> 运动RDL
                        '21/0': '运动过孔',
                        '99/0': '禁布区',
                        '50/0': '一并导出',     # legacy EXPORT_ONLY -> 不参与 + implied export True
                    },
                    'layer_order': ['1/0', '2/0', '20/0', '21/0', '10/0', '20/0', '99/0'],
                    'visibility': {'1/0': True, '99/0': False},
                    'layer_exports': {'10/0': True, '99/0': False},
                    'layer_compensation': {'10/0': 0.0, '20/0': 1.2346, '21/0': -0.5},
                    'layer_definition': raw_layer_def,
                }),
                encoding='utf-8',
            )
            cfg = load_startup_config('die_shift', base_dir=root)
            self.assertTrue(cfg.enabled)
            self.assertTrue(cfg.has_layer_overrides)
            self.assertEqual(cfg.warning, '')
            self.assertEqual(cfg.roles['20/0'], '运动RDL')
            self.assertEqual(cfg.roles['50/0'], '不参与')
            self.assertEqual(cfg.roles['99/0'], '禁布区')
            self.assertEqual(cfg.layer_order, ['1/0', '2/0', '20/0', '21/0', '10/0', '99/0'])
            self.assertEqual(cfg.visibility, {'1/0': True, '99/0': False})
            self.assertEqual(cfg.layer_exports, {'10/0': True, '99/0': False, '50/0': True})
            # Explicit 0.0 must be preserved in StartupConfig.layer_compensation!
            self.assertIn('10/0', cfg.layer_compensation)
            self.assertEqual(cfg.layer_compensation['10/0'], 0.0)
            self.assertEqual(cfg.layer_compensation['20/0'], 1.235)
            self.assertEqual(cfg.layer_compensation['21/0'], -0.5)
            self.assertEqual(cfg.layer_definition, raw_layer_def)

            # Section overrides top-level when both exist
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'project': str(proj),
                    'roles': {'1/0': '封装边框'},
                    'Die_Shift_Analyze': {
                        'roles': {'1/0': '芯片边框'},
                    },
                }),
                encoding='utf-8',
            )
            cfg_sec = load_startup_config('die_shift', base_dir=root)
            self.assertEqual(cfg_sec.roles, {'1/0': '芯片边框'})

    def test_invalid_entries_warn_and_skip_without_crashing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_existing_project(root / 'Jobs' / 'BadFields', 'BadFields')
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'project': str(proj),
                    'roles': {'1/0': '芯片边框', '2/0': '不存在用途', '3/0': 123},
                    'layer_order': ['1/0', '', 99, '2/0'],
                    'visibility': {'1/0': True, '2/0': 'maybe'},
                    'layer_exports': 'not-a-dict',
                    'layer_compensation': {
                        '10/0': 1.5,
                        '20/0': True,
                        '21/0': 9999.0,
                        'bad_key': 1.0,
                    },
                    'layer_definition': ['not', 'a', 'dict'],
                }),
                encoding='utf-8',
            )
            cfg = load_startup_config('die_shift', base_dir=root)
            self.assertTrue(cfg.enabled)
            self.assertEqual(cfg.roles, {'1/0': '芯片边框'})
            self.assertEqual(cfg.layer_order, ['1/0', '2/0'])
            self.assertEqual(cfg.visibility, {'1/0': True})
            self.assertIsNone(cfg.layer_exports)
            self.assertEqual(cfg.layer_compensation, {'10/0': 1.5})
            self.assertIsNone(cfg.layer_definition)
            self.assertIn('不存在用途', cfg.warning)
            self.assertIn('layer_exports', cfg.warning)
            self.assertIn('layer_definition', cfg.warning)

    def test_blank_startup_and_direct_gds_target_and_normalize_project(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gds = _make_six_layer_gds(root / 'board.gds')

            # Blank launch (no project) retains parsed layer overrides
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'roles': {'1/0': '芯片边框', '2/0': '封装边框'},
                    'layer_definition': {'source': 'wb'},
                }),
                encoding='utf-8',
            )
            cfg_blank = load_startup_config('die_shift', base_dir=root)
            self.assertFalse(cfg_blank.enabled)
            self.assertIsNone(cfg_blank.project)
            self.assertTrue(cfg_blank.has_layer_overrides)
            self.assertEqual(cfg_blank.roles, {'1/0': '芯片边框', '2/0': '封装边框'})
            self.assertEqual(cfg_blank.layer_definition, {'source': 'wb'})

            # Direct GDS drawing target succeeds for die_shift
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(gds),
                    'roles': {'1/0': '芯片边框'},
                }),
                encoding='utf-8',
            )
            cfg_gds = load_startup_config('die_shift', base_dir=root)
            self.assertTrue(cfg_gds.enabled)
            self.assertEqual(cfg_gds.project, gds.resolve())
            self.assertEqual(cfg_gds.warning, '')

            # normalize_project preserves valid dict layer_definition, rejects non-dict, omits if absent
            base = {'schema_version': 5, 'roles': {'1/0': '芯片边框'}, 'parameters': {}}
            norm_absent = normalize_project(base)
            self.assertNotIn('layer_definition', norm_absent)
            norm_present = normalize_project({**base, 'layer_definition': {'k': [1, 2]}})
            self.assertEqual(norm_present['layer_definition'], {'k': [1, 2]})
            with self.assertRaises(ValueError):
                normalize_project({**base, 'layer_definition': 'invalid'})

    def test_apply_startup_layer_overrides_partial_and_unknown_layers(self):
        orig = {
            'schema_version': 5,
            'roles': {'1/0': '不参与', '2/0': '封装边框', '10/0': '固定RDL'},
            'layer_order': ['1/0', '2/0', '10/0'],
            'visibility': {'1/0': False, '2/0': True, '10/0': True},
            'layer_exports': {'1/0': False, '2/0': True, '10/0': True},
            'layer_compensation': {'10/0': 2.5},
        }
        cfg = StartupConfig(
            roles={'1/0': '芯片边框', '555/0': '运动RDL'},
            layer_compensation={'10/0': 0.0, '555/0': 3.0},
            layer_definition={'raw': {'extra_layer': '555/0'}},
        )
        updated, changed, exp_comp = apply_startup_layer_overrides(
            orig, cfg, available_layers=['1/0', '2/0', '10/0'],
        )
        self.assertTrue(changed)
        self.assertEqual(updated['roles'], {'1/0': '芯片边框', '2/0': '封装边框', '10/0': '固定RDL'})
        self.assertNotIn('555/0', updated['roles'])
        # Unprovided fields retain original project values
        self.assertEqual(updated['layer_order'], ['1/0', '2/0', '10/0'])
        self.assertEqual(updated['visibility'], {'1/0': False, '2/0': True, '10/0': True})
        self.assertEqual(updated['layer_exports'], {'1/0': False, '2/0': True, '10/0': True})
        # Explicit 0.0 clears stored compensation and is tracked in explicit_comp
        self.assertEqual(updated['layer_compensation'], {})
        self.assertEqual(exp_comp, {'10/0': 0.0})
        # Raw layer_definition is retained verbatim even with extra keys
        self.assertEqual(updated['layer_definition'], {'raw': {'extra_layer': '555/0'}})


class TestV166GuiLayerDefinitionIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def test_existing_project_full_override_and_save_reload_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_existing_project(root / 'Jobs' / 'FullOv', 'FullOv')
            layer_def = {
                'version': 2,
                'source': 'DieShiftWorkbench',
                'items': [{'layer': '1/0', 'role': '芯片边框'}, {'layer': '10/0', 'role': '固定RDL'}],
            }
            target_roles = {
                '1/0': '芯片边框',
                '2/0': '封装边框',
                '10/0': '固定RDL',
                '20/0': '运动RDL',
                '21/0': '运动过孔',
                '99/0': '禁布区',
            }
            target_order = ['1/0', '2/0', '20/0', '21/0', '10/0', '99/0']
            target_vis = {'1/0': True, '2/0': True, '10/0': True, '20/0': True, '21/0': False, '99/0': False}
            target_exp = {'1/0': True, '2/0': True, '10/0': True, '20/0': False, '21/0': True, '99/0': False}
            target_comp = {'10/0': 0.0, '20/0': 1.75}

            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj),
                    'roles': target_roles,
                    'layer_order': target_order,
                    'visibility': target_vis,
                    'layer_exports': target_exp,
                    'layer_compensation': target_comp,
                    'layer_definition': layer_def,
                }),
                encoding='utf-8',
            )

            win = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    cfg = apply_dsa_startup(win, base_dir=root)
                    self.assertTrue(cfg.enabled and cfg.has_layer_overrides)
                    _wait_dsa(self.app, win)
                    self.assertEqual(win.project_path, proj.resolve())
                    self.assertEqual(win.roles(), target_roles)
                    self.assertEqual(win.ordered_layers(), target_order)
                    self.assertEqual({k: b.isChecked() for k, b in win.visible_boxes.items()}, target_vis)
                    self.assertEqual({k: b.isChecked() for k, b in win.export_boxes.items()}, target_exp)
                    # Explicit 0.0 overwrote original 3.0 on 10/0, and 20/0 updated to 1.75!
                    self.assertAlmostEqual(win.compensation_boxes['10/0'].value(), 0.0, places=3)
                    self.assertAlmostEqual(win.compensation_boxes['20/0'].value(), 1.75, places=3)
                    self.assertEqual(win.output_compensation(), {'20/0': 1.75})
                    self.assertEqual(win.layer_definition, layer_def)
                    # Build case succeeded using overridden chip/package borders!
                    self.assertIsNotNone(win.case)
                    self.assertEqual(len(win.case['dies']), 1)

                    # Save project and verify JSON on disk retains all overridden fields + layer_definition.
                    win.write_project(proj)
            finally:
                close_window(self.app, win)

            saved = json.loads(proj.read_text(encoding='utf-8'))
            self.assertEqual(saved['roles'], target_roles)
            self.assertEqual(saved['layer_order'], target_order)
            self.assertEqual(saved['visibility'], target_vis)
            self.assertEqual(saved['layer_exports'], target_exp)
            self.assertEqual(saved['layer_compensation'], {'20/0': 1.75})
            self.assertEqual(saved['layer_definition'], layer_def)

            # Reopen saved project WITHOUT startup.json -> all values & layer_definition preserved!
            (root / 'Die_Shift_Analyze.startup.json').unlink()
            win2 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win2.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win2.load_project(proj)
                    _wait_dsa(self.app, win2)
                    self.assertEqual(win2.roles(), target_roles)
                    self.assertEqual(win2.ordered_layers(), target_order)
                    self.assertEqual(win2.layer_definition, layer_def)
                    self.assertEqual(win2.output_compensation(), {'20/0': 1.75})
            finally:
                close_window(self.app, win2)

    def test_existing_project_partial_override_preserves_original_values_and_autosaves_on_close(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_existing_project(root / 'Jobs' / 'PartialOv', 'PartialOv')
            # Only pass roles (2 layers) and layer_definition; omit order/visibility/exports/compensation!
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj),
                    'roles': {'1/0': '芯片边框', '2/0': '封装边框'},
                    'layer_definition': {'partial': True},
                }),
                encoding='utf-8',
            )
            win = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    apply_dsa_startup(win, base_dir=root)
                    _wait_dsa(self.app, win)
                    # Overridden layers updated; unspecified layers & other fields kept original project values!
                    self.assertEqual(win.roles()['1/0'], '芯片边框')
                    self.assertEqual(win.roles()['2/0'], '封装边框')
                    self.assertEqual(win.roles()['20/0'], '固定RDL')
                    self.assertEqual(win.roles()['21/0'], '固定过孔')
                    self.assertEqual(win.ordered_layers(), ['99/0', '21/0', '20/0', '10/0', '2/0', '1/0'])
                    self.assertFalse(win.visible_boxes['1/0'].isChecked())
                    self.assertTrue(win.visible_boxes['99/0'].isChecked())
                    self.assertFalse(win.export_boxes['10/0'].isChecked())
                    self.assertTrue(win.export_boxes['99/0'].isChecked())
                    self.assertEqual(win.output_compensation(), {'10/0': 3.0, '20/0': 2.0})
                    self.assertEqual(win.layer_definition, {'partial': True})
            finally:
                # Close without manual save -> save_on_close auto-persists startup overrides!
                close_window(self.app, win)

            saved = json.loads(proj.read_text(encoding='utf-8'))
            self.assertEqual(saved['roles']['1/0'], '芯片边框')
            self.assertEqual(saved['roles']['2/0'], '封装边框')
            self.assertEqual(saved['layer_compensation'], {'10/0': 3.0, '20/0': 2.0})
            self.assertEqual(saved['layer_definition'], {'partial': True})

    def test_new_project_direct_gds_and_blank_launch_one_shot_override(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gds = _make_six_layer_gds(root / 'new_board.gds')
            other_proj, _ = _make_existing_project(root / 'Jobs' / 'OtherProj', 'OtherProj')

            # Case A: Direct GDS drawing in Die_Shift_Analyze.startup.json
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(gds),
                    'roles': {
                        '1/0': '芯片边框',
                        '2/0': '封装边框',
                        '10/0': '固定RDL',
                        '20/0': '运动RDL',
                        '21/0': '运动过孔',
                        '99/0': '禁布区',
                    },
                    'layer_order': ['1/0', '2/0', '10/0', '20/0', '21/0', '99/0'],
                    'visibility': {'99/0': False},
                    'layer_exports': {'99/0': False},
                    'layer_compensation': {'10/0': 1.5, '20/0': 0.0},
                    'layer_definition': {'mode': 'new_gds'},
                }),
                encoding='utf-8',
            )
            win = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    apply_dsa_startup(win, base_dir=root)
                    _wait_dsa(self.app, win)
                    self.assertIsNotNone(win.data)
                    self.assertIsNone(win.project_path)
                    self.assertEqual(win.roles()['10/0'], '固定RDL')
                    self.assertEqual(win.roles()['99/0'], '禁布区')
                    self.assertEqual(win.ordered_layers(), ['1/0', '2/0', '10/0', '20/0', '21/0', '99/0'])
                    self.assertFalse(win.visible_boxes['99/0'].isChecked())
                    self.assertTrue(win.visible_boxes['10/0'].isChecked())
                    self.assertFalse(win.export_boxes['99/0'].isChecked())
                    self.assertTrue(win.export_boxes['10/0'].isChecked())
                    self.assertAlmostEqual(win.compensation_boxes['10/0'].value(), 1.5, places=3)
                    self.assertAlmostEqual(win.compensation_boxes['20/0'].value(), 0.0, places=3)
                    self.assertEqual(win.layer_definition, {'mode': 'new_gds'})
                    # Save as new named project -> layer_definition persists!
                    new_proj = root / 'Jobs' / 'SavedNew' / 'SavedNew.dshift.json'
                    win.write_project(new_proj)
                    disk = json.loads(new_proj.read_text(encoding='utf-8'))
                    self.assertEqual(disk['layer_definition'], {'mode': 'new_gds'})
                    self.assertEqual(disk['roles']['10/0'], '固定RDL')
                    self.assertEqual(disk['layer_compensation'], {'10/0': 1.5})
            finally:
                close_window(self.app, win)

            # Case B: Blank startup (no project) with layer fields -> applies ONCE to first opened GDS,
            # then does NOT clobber a subsequent unrelated project!
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'roles': {'1/0': '芯片边框', '2/0': '封装边框', '10/0': '固定RDL'},
                    'layer_order': ['10/0', '1/0', '2/0'],
                    'layer_definition': {'mode': 'blank_pending'},
                }),
                encoding='utf-8',
            )
            win2 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win2.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    cfg_b = apply_dsa_startup(win2, base_dir=root)
                    self.assertFalse(cfg_b.enabled)
                    self.assertIsNotNone(win2._pending_startup_layer_overrides)
                    win2.load_gds(gds)
                    _wait_dsa(self.app, win2)
                    self.assertIsNone(win2._pending_startup_layer_overrides)
                    self.assertEqual(win2.roles()['10/0'], '固定RDL')
                    self.assertEqual(win2.ordered_layers()[:3], ['10/0', '1/0', '2/0'])
                    self.assertEqual(win2.layer_definition, {'mode': 'blank_pending'})

                    # Opening a second unrelated project must keep that project's own layers & no layer_definition!
                    win2.load_project(other_proj)
                    _wait_dsa(self.app, win2)
                    self.assertEqual(win2.roles()['1/0'], '不参与')
                    self.assertEqual(win2.roles()['20/0'], '固定RDL')
                    self.assertIsNone(win2.layer_definition)
            finally:
                close_window(self.app, win2)

    def test_env_startup_config_measured_bypass_and_no_unwanted_save_when_omitted(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_existing_project(root / 'Jobs' / 'EnvCase', 'EnvCase')
            env_cfg = root / 'custom_wb.startup.json'
            env_cfg.write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj),
                    'roles': {'1/0': '芯片边框'},
                    'layer_definition': {'via_env': True},
                }),
                encoding='utf-8',
            )
            # 1. PLP_WF_STARTUP_CONFIG env var works when base_dir=None
            win = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.dict(os.environ, {'PLP_WF_STARTUP_CONFIG': str(env_cfg)}), \
                     patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    cfg = apply_dsa_startup(win)
                    self.assertTrue(cfg.enabled)
                    _wait_dsa(self.app, win)
                    self.assertEqual(win.roles()['1/0'], '芯片边框')
                    self.assertEqual(win.layer_definition, {'via_env': True})
            finally:
                close_window(self.app, win)

            # 2. Measured mode strictly ignores startup layer overrides,
            #    YET still honors CLI --project (P0-1 regression)!
            proj_m, _ = _make_existing_project(root / 'Jobs' / 'MeasuredCase', 'MeasuredCase')
            win_m = MainWindow(jobs_dir=root / 'Jobs', measured=True)
            try:
                with patch.dict(os.environ, {'PLP_WF_STARTUP_CONFIG': str(env_cfg)}), \
                     patch.object(win_m.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    res = apply_dsa_startup(win_m, project=str(proj_m), measured=True, ipc_endpoint='ipc://test')
                    self.assertIsNone(res)
                    self.assertIsNone(win_m._pending_startup_layer_overrides)
                    _wait_dsa(self.app, win_m)
                    self.assertEqual(win_m.project_path, proj_m.resolve())
                    # Original project roles retained (startup.json override NOT applied!)
                    self.assertEqual(win_m.roles()['1/0'], '不参与')
                    self.assertIsNone(win_m.layer_definition)
            finally:
                close_window(self.app, win_m)

            # 3. Backward compat: startup.json without layer fields does NOT modify disk on close
            proj_clean, _ = _make_existing_project(root / 'Jobs' / 'CleanCase', 'CleanCase')
            before_bytes = proj_clean.read_bytes()
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({'auto_open': True, 'project': str(proj_clean)}),
                encoding='utf-8',
            )
            win_c = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win_c.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    apply_dsa_startup(win_c, base_dir=root)
                    _wait_dsa(self.app, win_c)
                    self.assertIsNone(win_c.layer_definition)
            finally:
                close_window(self.app, win_c)
            self.assertEqual(proj_clean.read_bytes(), before_bytes)

    def test_audit_regressions_edge_parsing_and_nonfinite_layer_definition(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj, _ = _make_existing_project(root / 'Jobs' / 'EdgeParse', 'EdgeParse')

            # P2-1: Empty dicts/lists normalize to None -> has_layer_overrides == False
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj),
                    'roles': {},
                    'layer_order': [],
                    'visibility': {},
                    'layer_exports': {},
                    'layer_compensation': {},
                }),
                encoding='utf-8',
            )
            cfg_empty = load_startup_config('die_shift', base_dir=root)
            self.assertFalse(cfg_empty.has_layer_overrides)
            self.assertIsNone(cfg_empty.roles)
            self.assertIsNone(cfg_empty.layer_order)
            self.assertIsNone(cfg_empty.visibility)
            self.assertIsNone(cfg_empty.layer_exports)
            self.assertIsNone(cfg_empty.layer_compensation)

            # Section explicit null clears top-level field
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'project': str(proj),
                    'roles': {'1/0': '芯片边框'},
                    'layer_compensation': {'10/0': '1.5', '20/0': -0.0, '21/0': 1000.0, '99/0': -1000.0, '30/0': -1000.1, '31/0': 'nan'},
                    'Die_Shift_Analyze': {'roles': None},
                }),
                encoding='utf-8',
            )
            cfg_null = load_startup_config('die_shift', base_dir=root)
            self.assertIsNone(cfg_null.roles)
            self.assertEqual(cfg_null.layer_compensation, {'10/0': 1.5, '20/0': 0.0, '21/0': 1000.0, '99/0': -1000.0})
            self.assertFalse(str(cfg_null.layer_compensation['20/0']).startswith('-'))

            # P2-4: EXPORT_ONLY overridden by explicit layer_exports=False AND overwritten by whitespace-variant key
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'project': str(proj),
                    'roles': {'50/0': '一并导出', ' 50/0 ': '禁布区', '60/0': '一并导出'},
                    'layer_exports': {'60/0': False},
                }),
                encoding='utf-8',
            )
            cfg_exp = load_startup_config('die_shift', base_dir=root)
            self.assertEqual(cfg_exp.roles['50/0'], '禁布区')
            self.assertNotIn('50/0', cfg_exp.layer_exports)
            self.assertIs(cfg_exp.layer_exports['60/0'], False)

            # P2-2: Non-finite floats in layer_definition rejected in both startup_config and normalize_project
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                '{"project": ' + json.dumps(str(proj)) + ', "layer_definition": {"nested": [1.0, NaN]}}',
                encoding='utf-8',
            )
            cfg_nan = load_startup_config('die_shift', base_dir=root)
            self.assertIsNone(cfg_nan.layer_definition)
            self.assertIn('非有限数值', cfg_nan.warning)

            with self.assertRaises(ValueError):
                normalize_project({
                    'schema_version': 5,
                    'roles': {'1/0': '芯片边框'},
                    'parameters': {},
                    'layer_definition': {'bad': float('inf')},
                })

            # P1-3 & P2-4: apply_startup_layer_overrides drops stale partition_snapshot & saved_results on topology change,
            # and checks visibility baseline against orig_roles (not post-override roles)
            orig = {
                'schema_version': 5,
                'roles': {'1/0': '芯片边框', '10/0': '固定RDL'},
                'layer_order': ['1/0', '10/0'],
                'partition_snapshot': {'key': 'stale', 'partitions': []},
                'saved_results': {'file': 'stale.json'},
            }
            # No-op visibility matching orig_roles default (both participating -> visible=True) must NOT mark changed or drop caches
            u_noop, ch_noop, _ = apply_startup_layer_overrides(
                orig, StartupConfig(visibility={'1/0': True}), available_layers=['1/0', '10/0'],
            )
            self.assertFalse(ch_noop)
            self.assertIn('partition_snapshot', u_noop)
            self.assertIn('saved_results', u_noop)
            # Changing role drops both partition_snapshot and saved_results
            u_topo, ch_topo, _ = apply_startup_layer_overrides(
                orig, StartupConfig(roles={'10/0': '运动RDL'}), available_layers=['1/0', '10/0'],
            )
            self.assertTrue(ch_topo)
            self.assertNotIn('partition_snapshot', u_topo)
            self.assertNotIn('saved_results', u_topo)

    def test_audit_regressions_isolation_cli_matching_autosave_and_rdl_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_a, _ = _make_existing_project(root / 'Jobs' / 'ProjA', 'ProjA')
            proj_b, _ = _make_existing_project(root / 'Jobs' / 'ProjB', 'ProjB')
            gds_new = _make_six_layer_gds(root / 'fresh_rdl.gds')

            # P1-1: auto_open=False + project=ProjA + roles MUST NOT leak to manually opened ProjB or CLI --project ProjB
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': False,
                    'project': str(proj_a),
                    'roles': {'1/0': '芯片边框'},
                    'layer_definition': {'owner': 'ProjA'},
                }),
                encoding='utf-8',
            )
            cfg_dis = load_startup_config('die_shift', base_dir=root)
            self.assertEqual(cfg_dis.raw_project, str(proj_a))
            self.assertTrue(cfg_dis.explicit_disable)

            win1 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win1.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    apply_dsa_startup(win1, base_dir=root)
                    self.assertIsNone(win1._pending_startup_layer_overrides)
                    win1.load_project(proj_b)
                    _wait_dsa(self.app, win1)
                    self.assertEqual(win1.roles()['1/0'], '不参与')
                    self.assertIsNone(win1.layer_definition)
            finally:
                close_window(self.app, win1)

            win2 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win2.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    apply_dsa_startup(win2, project=str(proj_b), base_dir=root)
                    _wait_dsa(self.app, win2)
                    self.assertEqual(win2.roles()['1/0'], '不参与')
                    self.assertIsNone(win2.layer_definition)
            finally:
                close_window(self.app, win2)

            # P1-2 & P1-5: CLI --project as folder path matches startup.json project file AND arms 2s autosave timer!
            raw_a = json.loads(proj_a.read_text(encoding='utf-8'))
            raw_a['settings'] = {'autosave_enabled': True}
            proj_a.write_text(json.dumps(raw_a, ensure_ascii=False, indent=2), encoding='utf-8')
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj_a),
                    'roles': {'1/0': '芯片边框', '2/0': '封装边框', '99/0': '不存在警告测试'},
                }),
                encoding='utf-8',
            )
            win3 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win3.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    apply_dsa_startup(win3, project=str(proj_a.parent), base_dir=root)
                    _wait_dsa(self.app, win3)
                    self.assertEqual(win3.project_path, proj_a.resolve())
                    self.assertEqual(win3.roles()['1/0'], '芯片边框')
                    # P2-4: warning emitted and surfaced in statusBar on CLI override path
                    self.assertIn('不存在警告测试', win3.statusBar().currentMessage())
                    # P1-5: autosave timer and 2s deadline actually armed!
                    self.assertTrue(win3.autosave.timer.isActive())
                    self.assertIsNotNone(win3.autosave.deadline)
            finally:
                close_window(self.app, win3)

            # P1-2 & P1-6: CLI --project pointing to a new .gds dispatches to load_gds,
            # gives omitted RDL layer 10/0 its 1.5 um default, and keeps explicit 0.0 on 20/0!
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(gds_new),
                    'roles': {
                        '1/0': '芯片边框',
                        '2/0': '封装边框',
                        '10/0': '固定RDL',
                        '20/0': '运动RDL',
                    },
                    'layer_compensation': {'20/0': 0.0},
                    'layer_definition': {'rdl_defaults': True},
                }),
                encoding='utf-8',
            )
            win4 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win4.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    apply_dsa_startup(win4, project=str(gds_new), base_dir=root)
                    _wait_dsa(self.app, win4)
                    self.assertIsNotNone(win4.data)
                    self.assertIsNone(win4.project_path)
                    # 10/0 omitted from layer_compensation -> gets default_amount('固定RDL') = 1.5!
                    self.assertAlmostEqual(win4.compensation_boxes['10/0'].value(), 1.5, places=3)
                    # 20/0 explicitly 0.0 -> stays 0.0 (not overwritten by 1.5)!
                    self.assertAlmostEqual(win4.compensation_boxes['20/0'].value(), 0.0, places=3)
                    # Non-RDL layer 1/0 -> 0.0
                    self.assertAlmostEqual(win4.compensation_boxes['1/0'].value(), 0.0, places=3)
                    # area_changed preserves layer_definition and explicit 0.0 on 20/0
                    win4.area_changed()
                    _wait_dsa(self.app, win4)
                    self.assertEqual(win4.layer_definition, {'rdl_defaults': True})
                    self.assertAlmostEqual(win4.compensation_boxes['20/0'].value(), 0.0, places=3)
                    # reset_project clears layer_definition
                    win4.reset_project()
                    self.assertIsNone(win4.layer_definition)
            finally:
                close_window(self.app, win4)

    def test_audit_regressions_unreconciled_gds_and_corrupt_gds_quiet_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # P1-4: Unreconciled GDS mismatch must NOT overwrite original .dshift.json on close!
            proj, gds = _make_existing_project(root / 'Jobs' / 'Unrec', 'Unrec')
            raw = json.loads(proj.read_text(encoding='utf-8'))
            raw['sha256'] = '0' * 64
            proj.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding='utf-8')
            before_bytes = proj.read_bytes()

            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(proj),
                    'roles': {'1/0': '芯片边框'},
                    'layer_definition': {'should_not_clobber': True},
                }),
                encoding='utf-8',
            )
            win = MainWindow(jobs_dir=root / 'Jobs')
            errors = []
            try:
                with patch('die_shift_studio.project_reconcile.reconcile', return_value=(raw, None)), \
                     patch.object(win, 'error', side_effect=lambda m: errors.append(str(m))), \
                     patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    apply_dsa_startup(win, base_dir=root)
                    _wait_dsa(self.app, win)
                    self.assertTrue(any('GDS已改变' in e for e in errors))
                    self.assertIsNone(win.project_path)
            finally:
                close_window(self.app, win)
            self.assertEqual(proj.read_bytes(), before_bytes)

            # P2-3: Corrupt GDS direct auto-open fails quietly without modal QMessageBox
            bad_gds = root / 'corrupt.gds'
            bad_gds.write_bytes(b'NOT_A_VALID_GDS_FILE')
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({
                    'auto_open': True,
                    'project': str(bad_gds),
                    'roles': {'1/0': '芯片边框'},
                }),
                encoding='utf-8',
            )
            win2 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('must not pop modal dialog')):
                    apply_dsa_startup(win2, base_dir=root)
                    _wait_dsa(self.app, win2)
                    status_msg = win2.statusBar().currentMessage()
                    self.assertIn('自动打开图纸失败', status_msg)
                    self.assertNotIn('Traceback', status_msg)
            finally:
                close_window(self.app, win2)


if __name__ == '__main__':
    unittest.main()
