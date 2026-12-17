"""V149 regression tests: executable-adjacent JSON startup config auto-open for DieShiftAnalyze & RealDataAnalyse."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import gdstk

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from die_shift_studio.qt_compat import QtWidgets as W
from die_shift_studio.startup_config import (
    SHARED_CONFIG_NAME,
    find_startup_config,
    load_startup_config,
    resolve_startup_folder,
)
from die_shift_studio.gui import MainWindow, apply_startup_config as apply_dsa_startup
from RealDataAnalyse.gui import Window as RdaWindow, apply_startup_config as apply_rda_startup
from qt_shutdown import close_window


def _make_project(folder: Path, name: str = 'Demo') -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    gds_path = folder / f'{name}.gds'
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    top.add(gdstk.rectangle((-500, -300), (500, 300), layer=1, datatype=0))
    top.add(gdstk.rectangle((-100, -100), (100, 100), layer=2, datatype=0))
    top.add(gdstk.regular_polygon((40, 0), 15, 16, layer=3, datatype=0))
    top.add(gdstk.regular_polygon((300, 0), 18, 16, layer=4, datatype=0))
    top.add(gdstk.rectangle((20, -25), (320, 25), layer=5, datatype=0))
    lib.write_gds(str(gds_path))
    proj_path = folder / f'{name}.dshift.json'
    proj = {
        'schema_version': 5,
        'gds_path': gds_path.name,
        'top_cell': 'TOP',
        'roles': {
            '1/0': '封装边框',
            '2/0': '芯片边框',
            '3/0': '运动过孔',
            '4/0': '固定过孔',
            '5/0': '固定RDL',
        },
        'layer_order': ['1/0', '2/0', '3/0', '4/0', '5/0'],
        'parameters': {},
    }
    proj_path.write_text(json.dumps(proj, ensure_ascii=False, indent=2), encoding='utf-8')
    return proj_path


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


def _wait_rda(app, win, timeout=15.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        app.processEvents()
        if win.worker is None:
            time.sleep(0.02)
            app.processEvents()
            if win.worker is None:
                return
        time.sleep(0.01)


class V149StartupConfigLoaderTests(unittest.TestCase):
    def test_missing_config_returns_clean_default_state(self):
        with tempfile.TemporaryDirectory() as td:
            for app in ('die_shift', 'real_data'):
                self.assertIsNone(find_startup_config(app, base_dir=td))
                cfg = load_startup_config(app, base_dir=td)
                self.assertFalse(cfg.enabled)
                self.assertIsNone(cfg.project)
                self.assertIsNone(cfg.config_path)
                self.assertEqual(cfg.warning, '')

    def test_shared_config_flat_and_bom_and_file_or_folder_targets(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _make_project(root / 'Jobs' / 'Demo', 'Demo')
            # UTF-8 with BOM (common from Windows Notepad) pointing at project folder
            (root / SHARED_CONFIG_NAME).write_text(
                json.dumps({'auto_open': True, 'project': 'Jobs/Demo'}),
                encoding='utf-8-sig',
            )
            dsa = load_startup_config('die_shift', base_dir=root)
            rda = load_startup_config('real_data', base_dir=root)
            self.assertTrue(dsa.enabled)
            self.assertEqual(dsa.project, proj.resolve())
            self.assertEqual(dsa.warning, '')
            self.assertTrue(rda.enabled)
            self.assertEqual(rda.project, proj.parent.resolve())
            self.assertTrue(rda.link)
            self.assertEqual(rda.warning, '')

            # Pointing at the .dshift.json file also works for RealDataAnalyse (uses parent folder)
            (root / SHARED_CONFIG_NAME).write_text(
                json.dumps({'project': 'Jobs/Demo/Demo.dshift.json'}),
                encoding='utf-8',
            )
            dsa2 = load_startup_config('die_shift', base_dir=root)
            rda2 = load_startup_config('real_data', base_dir=root)
            self.assertEqual(dsa2.project, proj.resolve())
            self.assertEqual(rda2.project, proj.parent.resolve())

            # Bare job name resolves via Jobs/<name>
            (root / SHARED_CONFIG_NAME).write_text(json.dumps({'project': 'Demo'}), encoding='utf-8')
            self.assertEqual(load_startup_config('die_shift', base_dir=root).project, proj.resolve())
            self.assertEqual(load_startup_config('real_data', base_dir=root).project, proj.parent.resolve())

            # auto_open: false disables both without warning
            (root / SHARED_CONFIG_NAME).write_text(
                json.dumps({'auto_open': False, 'project': 'Jobs/Demo'}),
                encoding='utf-8',
            )
            for app in ('die_shift', 'real_data'):
                c = load_startup_config(app, base_dir=root)
                self.assertFalse(c.enabled)
                self.assertIsNone(c.project)
                self.assertEqual(c.warning, '')

    def test_per_app_sections_and_override_files_and_frozen_exe_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p1 = _make_project(root / 'Jobs' / 'ProjA', 'ProjA')
            p2 = _make_project(root / 'Jobs' / 'ProjB', 'ProjB')
            (root / SHARED_CONFIG_NAME).write_text(
                json.dumps({
                    'auto_open': True,
                    'project': 'Jobs/ProjA',
                    'Die_Shift_Analyze': {'auto_open': False},
                    'RealDataAnalyze': {
                        'auto_open': True,
                        'project': 'Jobs/ProjB',
                        'link': False,
                        'backend': 'DieWarpStudio',
                    },
                }),
                encoding='utf-8',
            )
            dsa = load_startup_config('die_shift', base_dir=root)
            rda = load_startup_config('real_data', base_dir=root)
            self.assertFalse(dsa.enabled)
            self.assertTrue(rda.enabled)
            self.assertEqual(rda.project, p2.parent.resolve())
            self.assertFalse(rda.link)
            self.assertEqual(rda.backend, 'DieWarpStudio')

            # App-specific startup file overrides startup_config.json
            (root / 'Die_Shift_Analyze.startup.json').write_text(
                json.dumps({'auto_open': True, 'project': str(p1)}),
                encoding='utf-8',
            )
            dsa_ov = load_startup_config('die_shift', base_dir=root)
            self.assertTrue(dsa_ov.enabled)
            self.assertEqual(dsa_ov.config_path.name, 'Die_Shift_Analyze.startup.json')
            self.assertEqual(dsa_ov.project, p1.resolve())

            # Frozen executable directory lookup
            fake_exe = root / 'Die_Shift_Analyze.exe'
            fake_exe.write_bytes(b'')
            with patch.object(sys, 'frozen', True, create=True), \
                 patch.object(sys, 'executable', str(fake_exe)):
                cfg_frozen = load_startup_config('die_shift')
                self.assertTrue(cfg_frozen.enabled)
                self.assertEqual(cfg_frozen.project, p1.resolve())

    def test_malformed_or_missing_target_never_crashes_and_warns_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_file = root / SHARED_CONFIG_NAME

            # Invalid JSON syntax
            cfg_file.write_text('{bad json', encoding='utf-8')
            c = load_startup_config('die_shift', base_dir=root)
            self.assertFalse(c.enabled)
            self.assertTrue(c.warning)

            # Non-dict JSON root
            cfg_file.write_text('[1, 2, 3]', encoding='utf-8')
            c = load_startup_config('real_data', base_dir=root)
            self.assertFalse(c.enabled)
            self.assertIn('JSON 对象', c.warning)

            # Nonexistent project path
            cfg_file.write_text(json.dumps({'auto_open': True, 'project': 'Jobs/NoSuchProj'}), encoding='utf-8')
            for app in ('die_shift', 'real_data'):
                c = load_startup_config(app, base_dir=root)
                self.assertFalse(c.enabled)
                self.assertIn('不存在', c.warning)

            # Empty directory for DieShiftAnalyze (no unique .dshift.json)
            (root / 'EmptyDir').mkdir()
            cfg_file.write_text(json.dumps({'auto_open': True, 'project': 'EmptyDir'}), encoding='utf-8')
            c = load_startup_config('die_shift', base_dir=root)
            self.assertFalse(c.enabled)
            self.assertTrue(c.warning)

            # NUL byte rejected
            self.assertIsNone(resolve_startup_folder('bad\x00path', base_dir=root))

            # P0-1: ACL-denied / PermissionError directory never crashes startup
            if os.name != 'nt' and os.geteuid() != 0:
                locked = root / 'NoAccess'
                locked.mkdir()
                locked.chmod(0o000)
                try:
                    cfg_file.write_text(json.dumps({'auto_open': True, 'project': str(locked / 'Demo.dshift.json')}), encoding='utf-8')
                    for app in ('die_shift', 'real_data'):
                        c = load_startup_config(app, base_dir=root)
                        self.assertFalse(c.enabled)
                        self.assertTrue(c.warning)
                finally:
                    locked.chmod(0o700)

            # P1-2: .dwarp.json or corrupt JSON rejected for die_shift (valid for real_data)
            dwarp_dir = root / 'Jobs' / 'WarpProj'
            dwarp_dir.mkdir(parents=True)
            dwarp_file = dwarp_dir / 'WarpProj.dwarp.json'
            dwarp_file.write_text(json.dumps({'warp': True}), encoding='utf-8')
            cfg_file.write_text(json.dumps({'auto_open': True, 'project': str(dwarp_file)}), encoding='utf-8')
            c_dsa = load_startup_config('die_shift', base_dir=root)
            c_rda = load_startup_config('real_data', base_dir=root)
            self.assertFalse(c_dsa.enabled)
            self.assertTrue(c_dsa.warning)
            self.assertTrue(c_rda.enabled)
            self.assertEqual(c_rda.project, dwarp_dir.resolve())

            # P1-3 & P2-9: Deterministic duplicate section aliases & conflicting enable aliases fail closed
            proj_ok = _make_project(root / 'Jobs' / 'DupA', 'DupA')
            proj_ok2 = _make_project(root / 'Jobs' / 'DupB', 'DupB')
            cfg_file.write_text(
                json.dumps({
                    'RealDataAnalyse': {'project': str(proj_ok.parent)},
                    'RealDataAnalyze': {'project': str(proj_ok2.parent)},
                }),
                encoding='utf-8',
            )
            c_dup = load_startup_config('real_data', base_dir=root)
            self.assertTrue(c_dup.enabled)
            self.assertEqual(c_dup.project, proj_ok.parent.resolve())
            self.assertIn('同义应用配置节', c_dup.warning)

            cfg_file.write_text(
                json.dumps({'auto_open': True, 'enabled': False, 'project': str(proj_ok)}),
                encoding='utf-8',
            )
            c_conflict = load_startup_config('die_shift', base_dir=root)
            self.assertFalse(c_conflict.enabled)
            self.assertIn('冲突', c_conflict.warning)

            # P1-6: Absolute symlink, RealDataAnalyse.project.json, arbitrary non-JSON file, empty dir
            rda_sub = proj_ok.parent / 'RealDataAnalyse'
            rda_sub.mkdir(exist_ok=True)
            rda_manifest = rda_sub / 'RealDataAnalyse.project.json'
            rda_manifest.write_text('{}', encoding='utf-8')
            cfg_file.write_text(json.dumps({'project': str(rda_manifest)}), encoding='utf-8')
            c_manifest = load_startup_config('real_data', base_dir=root)
            self.assertTrue(c_manifest.enabled)
            self.assertEqual(c_manifest.project, proj_ok.parent.resolve())

            if os.name != 'nt':
                link_dir = root / 'Links'
                link_dir.mkdir()
                sym = link_dir / 'Linked.dshift.json'
                sym.symlink_to(proj_ok)
                cfg_file.write_text(json.dumps({'project': str(sym)}), encoding='utf-8')
                c_sym = load_startup_config('real_data', base_dir=root)
                self.assertTrue(c_sym.enabled)
                self.assertEqual(c_sym.project, proj_ok.parent.resolve())

            readme_file = root / 'README.md'
            readme_file.write_text('hi', encoding='utf-8')
            cfg_file.write_text(json.dumps({'project': str(readme_file)}), encoding='utf-8')
            c_nonjson = load_startup_config('real_data', base_dir=root)
            self.assertFalse(c_nonjson.enabled)
            self.assertTrue(c_nonjson.warning)

            cfg_file.write_text(json.dumps({'project': 'EmptyDir'}), encoding='utf-8')
            c_empty_rda = load_startup_config('real_data', base_dir=root)
            self.assertFalse(c_empty_rda.enabled)
            self.assertTrue(c_empty_rda.warning)

            # P2-8: Flat Jobs/<name>.dshift.json & Chinese path + backslash separator
            flat_proj = _make_project(root / 'Jobs', '平铺中文工程')
            cfg_file.write_text(json.dumps({'project': flat_proj.name}), encoding='utf-8')
            c_flat = load_startup_config('die_shift', base_dir=root)
            self.assertTrue(c_flat.enabled)
            self.assertEqual(c_flat.project, flat_proj.resolve())

            cn_proj = _make_project(root / 'Jobs' / '中文工程目录', '测试')
            cfg_file.write_text(json.dumps({'project': 'Jobs\\中文工程目录\\测试.dshift.json'}), encoding='utf-8')
            c_cn_dsa = load_startup_config('die_shift', base_dir=root)
            c_cn_rda = load_startup_config('real_data', base_dir=root)
            self.assertTrue(c_cn_dsa.enabled and c_cn_dsa.project == cn_proj.resolve())
            self.assertTrue(c_cn_rda.enabled and c_cn_rda.project == cn_proj.parent.resolve())


class V149GuiAutoOpenIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def test_die_shift_analyze_auto_open_default_ipc_bypass_and_cli_precedence(self):
        with tempfile.TemporaryDirectory() as td, \
             patch.object(W.QMessageBox, 'warning', side_effect=lambda *a, **kw: (_ for _ in ()).throw(AssertionError(f'Unexpected modal warning: {a}'))):
            root = Path(td)
            proj_cfg = _make_project(root / 'Jobs' / 'AutoDemo', 'AutoDemo')
            proj_cli = _make_project(root / 'Jobs' / 'CliDemo', 'CliDemo')

            # 1. No JSON config -> default empty state
            win = MainWindow(jobs_dir=root / 'Jobs')
            try:
                cfg = apply_dsa_startup(win, base_dir=root)
                _wait_dsa(self.app, win)
                self.assertFalse(cfg.enabled)
                self.assertIsNone(win.data)
                self.assertIsNone(win.project_path)
            finally:
                close_window(self.app, win)

            # 2. With startup_config.json -> auto-opens AutoDemo
            (root / SHARED_CONFIG_NAME).write_text(
                json.dumps({'auto_open': True, 'project': 'Jobs/AutoDemo'}),
                encoding='utf-8',
            )
            win2 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win2.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    cfg2 = apply_dsa_startup(win2, base_dir=root)
                    self.assertTrue(cfg2.enabled)
                    _wait_dsa(self.app, win2)
                    self.assertIsNotNone(win2.data)
                    self.assertEqual(win2.project_path, proj_cfg.resolve())
            finally:
                close_window(self.app, win2)

            # 3. Measured/IPC mode (both measured=True and ipc_endpoint-only) MUST skip startup_config.json!
            win3 = MainWindow(jobs_dir=root / 'Jobs', measured=True)
            try:
                res = apply_dsa_startup(win3, measured=True, base_dir=root)
                _wait_dsa(self.app, win3)
                self.assertIsNone(res)
                self.assertIsNone(win3.data)
            finally:
                close_window(self.app, win3)

            win3b = MainWindow(jobs_dir=root / 'Jobs')
            try:
                res_ep = apply_dsa_startup(win3b, ipc_endpoint=str(root / 'ep.json'), base_dir=root)
                _wait_dsa(self.app, win3b)
                self.assertIsNone(res_ep)
                self.assertIsNone(win3b.data)
            finally:
                close_window(self.app, win3b)

            # 3c. P1-2: Auto-open project with deleted GDS file must NOT pop a modal QMessageBox.warning!
            missing_gds_proj = _make_project(root / 'Jobs' / 'MissingGds', 'MissingGds')
            (missing_gds_proj.parent / 'MissingGds.gds').unlink()
            (root / SHARED_CONFIG_NAME).write_text(
                json.dumps({'auto_open': True, 'project': str(missing_gds_proj)}),
                encoding='utf-8',
            )
            win3c = MainWindow(jobs_dir=root / 'Jobs')
            try:
                apply_dsa_startup(win3c, base_dir=root)
                _wait_dsa(self.app, win3c)
                self.assertIsNone(win3c.data)
                self.assertIn('自动打开工程失败', win3c.statusBar().currentMessage())
            finally:
                close_window(self.app, win3c)
            # Restore startup_config.json for subsequent sub-checks
            (root / SHARED_CONFIG_NAME).write_text(
                json.dumps({'auto_open': True, 'project': 'Jobs/AutoDemo'}),
                encoding='utf-8',
            )

            # 4. CLI --project takes precedence over startup_config.json
            win4 = MainWindow(jobs_dir=root / 'Jobs')
            try:
                with patch.object(win4.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    apply_dsa_startup(win4, project=str(proj_cli), base_dir=root)
                    _wait_dsa(self.app, win4)
                    self.assertEqual(win4.project_path, proj_cli.resolve())
            finally:
                close_window(self.app, win4)

            # 5. Window closed before singleShot fires must not load
            win5 = MainWindow(jobs_dir=root / 'Jobs')
            with patch.object(win5, 'load_project') as load_mock:
                apply_dsa_startup(win5, base_dir=root)
                close_window(self.app, win5)
                self.app.processEvents()
                load_mock.assert_not_called()

    def test_real_data_analyse_auto_open_default_and_session_backend(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = _make_project(root / 'Jobs' / 'RdaDemo', 'RdaDemo')

            # 1. No JSON config -> default empty state
            w1 = RdaWindow(plan_path=root / 'plans1.sqlite')
            try:
                cfg = apply_rda_startup(w1, base_dir=root)
                _wait_rda(self.app, w1)
                self.assertFalse(cfg.enabled)
                self.assertIsNone(w1.project_root)
                self.assertEqual(w1.folder.text(), '')
            finally:
                w1.close()
                self.app.processEvents()

            # 2. With startup_config.json (link=False, guaranteed-different session backend via alias) -> opens folder & keeps QSettings untouched
            w2 = RdaWindow(plan_path=root / 'plans2.sqlite')
            orig_saved_backend = w2.settings.value('backend/selected', None)
            target_backend_raw = 'Die_Warp_Studio' if w2.current_backend() != 'DieWarpStudio' else 'Die_Shift_Analyze'
            target_backend_canon = 'DieWarpStudio' if target_backend_raw == 'Die_Warp_Studio' else 'DieShiftAnalyze'
            (root / SHARED_CONFIG_NAME).write_text(
                json.dumps({
                    'real_data': {
                        'auto_open': True,
                        'project': str(proj),
                        'link': False,
                        'backend': target_backend_raw,
                    }
                }),
                encoding='utf-8',
            )
            try:
                cfg2 = apply_rda_startup(w2, base_dir=root)
                self.assertTrue(cfg2.enabled)
                # Backend applied for session without overwriting QSettings
                self.assertEqual(w2.current_backend(), target_backend_canon)
                self.assertEqual(w2.settings.value('backend/selected', None), orig_saved_backend)
                _wait_rda(self.app, w2)
                self.assertEqual(w2.project_root, proj.parent.resolve())
                self.assertEqual(Path(w2.project.text()).resolve(), proj.resolve())
            finally:
                w2.close()
                self.app.processEvents()

            # 2b. P2-7: Stale foreign endpoint reset even when backend_combo already matches; P1-5: invalid CLI --project keeps error visible
            from RealDataAnalyse.transport import default_endpoint
            w2b = RdaWindow(plan_path=root / 'plans2b.sqlite')
            try:
                cur_be = w2b.current_backend()
                other_be = 'DieWarpStudio' if cur_be != 'DieWarpStudio' else 'DieShiftAnalyze'
                w2b.endpoint.setText(str(default_endpoint(other_be)))
                (root / SHARED_CONFIG_NAME).write_text(
                    json.dumps({'real_data': {'auto_open': True, 'project': str(proj), 'link': False, 'backend': cur_be}}),
                    encoding='utf-8',
                )
                apply_rda_startup(w2b, base_dir=root)
                self.assertEqual(Path(w2b.endpoint.text()).resolve(), default_endpoint(cur_be).resolve())
                _wait_rda(self.app, w2b)
            finally:
                w2b.close()
                self.app.processEvents()

            w2c = RdaWindow(plan_path=root / 'plans2c.sqlite')
            try:
                apply_rda_startup(w2c, project='NoSuchCliProjectFolder', base_dir=root)
                self.assertIn('不存在', w2c.progress.detail)
            finally:
                w2c.close()
                self.app.processEvents()

            # 3. Window closed before singleShot fires must not call open_folder
            w3 = RdaWindow(plan_path=root / 'plans3.sqlite')
            with patch.object(w3, 'open_folder') as open_mock:
                apply_rda_startup(w3, base_dir=root)
                w3.close()
                self.app.processEvents()
                open_mock.assert_not_called()


if __name__ == '__main__':
    unittest.main()
