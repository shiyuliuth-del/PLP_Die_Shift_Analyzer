"""V173 regression tests: RealDataAnalyse Workbench V30+ protocol, external PLP_WF_OUTPUT_DIR, Linux ELF/PE discovery, GUI hooks, and LicenseManager Linux spec."""
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from die_shift_studio.startup_config import load_startup_config
from die_shift_studio.worker_health import (
    clean_pyinstaller_env,
    cleanup_temp_artifacts,
    ensure_executable_bit,
)
from RealDataAnalyse.headless import (
    EXIT_CANCELLED,
    HeadlessRunLog,
    HeadlessStatusReporter,
    _resolve_plan,
    build_parser,
    run_cli,
)
from RealDataAnalyse.layer_runner import LayerRunner
from RealDataAnalyse.rigid_backend import RigidRunner
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.transport import (
    BACKEND_DIE_SHIFT,
    BACKEND_LAYER,
    _find_backend_exe,
    _is_real_windows_pe,
    _search_roots,
)


def _make_fake_windows_pe(path: Path) -> Path:
    """Create a realistic 128-byte Windows PE binary header (MZ + e_lfanew -> PE\\0\\0)."""
    buf = bytearray(128)
    buf[0:2] = b'MZ'
    buf[60:64] = (0x40).to_bytes(4, 'little')
    buf[64:68] = b'PE\x00\x00'
    path.write_bytes(bytes(buf))
    return path


def _make_mini_rda_project(folder: Path, name: str = 'WF173', *, scheme2: bool = False) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    gds = folder / f'{name}.gds'
    gds.write_bytes(b'\x00\x06\x00\x02\x02\x58')
    if scheme2:
        proj = folder / f'{name}.dmethod.json'
        proj.write_text(json.dumps({'gds_path': gds.name, 'mode': 'multi'}), encoding='utf-8')
    else:
        proj = folder / f'{name}.dshift.json'
        proj.write_text(json.dumps({
            'schema_version': 5,
            'gds_path': gds.name,
            'top_cell': 'TOP',
            'roles': {'1/0': '芯片边框', '2/0': '封装边框', '10/0': '固定RDL'},
            'layer_order': ['1/0', '2/0', '10/0'],
            'parameters': {'line_width_um': 15.0, 'line_space_um': 15.0},
        }, ensure_ascii=False), encoding='utf-8')
    excel_dir = folder / 'RealDataAnalyse' / 'Excel'
    excel_dir.mkdir(parents=True, exist_ok=True)
    csv_p = excel_dir / 'meas.csv'
    csv_p.write_text('PKG_ID,DIE_ID,DX,DY,ANGLE\nP1,D1,0.0,0.0,0.0\n', encoding='utf-8')
    return proj, csv_p


class TestV173RealDataWorkbenchHardening(unittest.TestCase):
    def test_progress_line_matches_workbench_v30_runner_and_adapter_regex(self):
        buf = io.StringIO()
        runlog = HeadlessRunLog(path=None, log_format='text', quiet=False, stream=buf)
        try:
            runlog.progress(42, '[3/8] 批量计算封装 · 已完成 42/100')
            runlog.progress(100, '封装 100 · PASS 100')
        finally:
            runlog.close()
        out = buf.getvalue()
        wb_runner_re = re.compile(r'\[PROGRESS\]\s*(\d+(?:\.\d+)?)\s*%(?:\s*\|\s*(.*))?')
        wb_adapter_re = re.compile(r'\[PROGRESS\].*?(\d{1,3})%')
        lines = [ln for ln in out.splitlines() if '[PROGRESS]' in ln]
        self.assertEqual(len(lines), 2)
        m1 = wb_runner_re.search(lines[0])
        self.assertIsNotNone(m1, lines[0])
        self.assertEqual(m1.group(1), '42')
        self.assertIn('[3/8]', m1.group(2))
        self.assertIsNotNone(wb_adapter_re.search(lines[1]))

    def test_external_plp_wf_output_dir_and_job_name_across_all_backends(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir = root / 'ProjS2'
            proj, _ = _make_mini_rda_project(proj_dir, 'ProjS2', scheme2=True)
            ext_out_dir = root / 'external_wf' / 'Output'
            ext_out_dir.mkdir(parents=True, exist_ok=True)

            # Scheme 2 headless plan must honor PLP_WF_OUTPUT_DIR + PLP_WF_JOB_NAME!
            parser = build_parser()
            args = parser.parse_args(['--headless', '--action', 'inspect', '--backend', 'scheme2', '--project', str(proj_dir)])
            with patch.dict(os.environ, {
                'PLP_WF_OUTPUT_DIR': str(ext_out_dir),
                'PLP_WF_JOB_NAME': 'CustomBoardA',
                'PLP_WF_STARTUP_CONFIG': '',
                'REALDATA_CONFIG_PATH': '',
            }, clear=False):
                plan = _resolve_plan(args)
            expected_oas = (ext_out_dir / 'CustomBoardA.oas').resolve()
            self.assertEqual(Path(plan['output']).resolve(), expected_oas)
            self.assertTrue(plan['explicit_output'])

            # Runner keeps Cache inside measured_workspace, NOT inside shared external Output dir
            db = proj_dir / 'RealDataAnalyse' / 'Tasks' / 'task.sqlite'
            db.parent.mkdir(parents=True, exist_ok=True)
            db.write_bytes(b'')
            ep = root / 'ep.json'
            r = Runner(db, ep, proj, expected_oas)
            self.assertFalse(r.managed_output)
            self.assertTrue(r.cache.resolve().is_relative_to(proj_dir.resolve()))
            self.assertFalse(r.cache.resolve().is_relative_to(ext_out_dir.resolve()))

            # LayerRunner allows external .oas output while keeping _project_root inside project dir
            lr = LayerRunner(db, ep, proj, expected_oas)
            self.assertEqual(lr.output, expected_oas)
            self.assertEqual(lr._project_root.resolve(), proj_dir.resolve())

            # RigidRunner also keeps _project_root inside project dir when external output ends with Output/
            rr = RigidRunner(db, proj, expected_oas)
            self.assertEqual(rr._project_root.resolve(), proj_dir.resolve())

    def test_scoped_temp_cleanup_preserves_sibling_files_and_headless_cancel_cleans_temp(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            priv = root / 'private'
            shared = root / 'shared'
            priv.mkdir()
            shared.mkdir()
            (priv / 'stale.tmp').write_text('x', encoding='utf-8')
            (priv / 'keep.oas').write_text('x', encoding='utf-8')
            target_out = shared / 'BoardA.oas'
            (shared / 'BoardA.oas.tmp').write_text('x', encoding='utf-8')
            (shared / '.BoardA.oas.123.tmp').write_text('x', encoding='utf-8')
            sibling_tmp = shared / 'BoardB.oas.tmp'
            sibling_tmp.write_text('keep sibling', encoding='utf-8')

            removed = cleanup_temp_artifacts([priv], target_files=[target_out])
            self.assertEqual(removed, 3)
            self.assertFalse((priv / 'stale.tmp').exists())
            self.assertTrue((priv / 'keep.oas').exists())
            self.assertFalse((shared / 'BoardA.oas.tmp').exists())
            self.assertFalse((shared / '.BoardA.oas.123.tmp').exists())
            self.assertTrue(sibling_tmp.exists())

            # Headless cancel_file triggers EXIT_CANCELLED and cleans only its own scoped temp artifacts
            proj_dir = root / 'CancelProj'
            _make_mini_rda_project(proj_dir, 'CancelProj')
            cancel_f = root / 'cancel.flag'
            cancel_f.write_text('1', encoding='utf-8')
            ws_out = proj_dir / 'RealDataAnalyse' / 'Output'
            ws_out.mkdir(parents=True, exist_ok=True)
            stale_part = ws_out / 'CancelProj.oas.part'
            stale_part.write_text('partial', encoding='utf-8')
            status_f = shared / 'rda_status.json'
            result_f = shared / 'rda_result.json'
            buf = io.StringIO()
            with patch.dict(os.environ, {'PLP_WF_STARTUP_CONFIG': '', 'REALDATA_CONFIG_PATH': ''}, clear=False):
                code = run_cli(
                    [
                        '--headless', '--action', 'import',
                        '--project', str(proj_dir),
                        '--status-file', str(status_f),
                        '--result', str(result_f),
                        '--cancel-file', str(cancel_f),
                    ],
                    stdout_stream=buf,
                )
            self.assertEqual(code, EXIT_CANCELLED)
            self.assertFalse(stale_part.exists())
            self.assertTrue(sibling_tmp.exists())

    def test_headless_respects_implicit_auto_open_false_and_pkg_coords_alias(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_a = root / 'ProjA'
            _make_mini_rda_project(proj_a, 'ProjA')
            fake_inst = root / 'inst'
            fake_inst.mkdir()
            (fake_inst / 'RealDataAnalyse.startup.json').write_text(
                json.dumps({'auto_open': False, 'project': str(proj_a)}),
                encoding='utf-8',
            )
            parser = build_parser()
            args = parser.parse_args(['--headless', '--action', 'inspect'])
            with patch('RealDataAnalyse.headless.installation', return_value=fake_inst), \
                 patch.dict(os.environ, {
                     'PLP_WF_STARTUP_CONFIG': '',
                     'REALDATA_CONFIG_PATH': '',
                     'PLP_WF_JOB_DIR': '',
                     'PLP_WF_INPUT_DIR': '',
                     'PLP_WF_JOB_NAME': '',
                 }, clear=False):
                with self.assertRaisesRegex(Exception, '未指定项目文件夹'):
                    _resolve_plan(args)

            # pkg_coords_excel alias resolves cleanly
            tc_xlsx = proj_a / 'PKG_Coords.xlsx'
            tc_xlsx.write_bytes(b'PK')
            cfg_p = root / 'cfg.json'
            cfg_p.write_text(
                json.dumps({'project': str(proj_a), 'pkg_coords_excel': str(tc_xlsx)}),
                encoding='utf-8',
            )
            args2 = parser.parse_args(['--headless', '--action', 'inspect', '--config', str(cfg_p)])
            plan2 = _resolve_plan(args2)
            self.assertEqual(Path(plan2['theory_coords']).resolve(), tc_xlsx.resolve())

    def test_linux_real_windows_pe_skipped_for_main_py_and_extensionless_elf_tiebreak(self):
        if sys.platform == 'win32':
            self.skipTest('Linux-specific PE/ELF ranking test')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Real Windows PE beside main.py -> skipped so frozen search falls back to main.py
            mixed = root / 'mixed'
            mixed.mkdir()
            real_pe = _make_fake_windows_pe(mixed / 'DieShiftMethod_V20.exe')
            self.assertTrue(_is_real_windows_pe(real_pe))
            main_py = mixed / 'main.py'
            main_py.write_text('print("ok")\n', encoding='utf-8')
            self.assertIsNone(_find_backend_exe(mixed, ('DieShiftMethod',)))
            self.assertEqual(_search_roots([mixed], BACKEND_LAYER, frozen=True), main_py)

            # 2. Equal-version extensionless ELF beats .exe-suffixed ELF
            both = root / 'both'
            both.mkdir()
            elf_no_ext = both / 'Die_Shift_Analyze_V173'
            elf_with_ext = both / 'Die_Shift_Analyze_V173.exe'
            elf_no_ext.write_bytes(b'\x7fELF\x02\x01\x01\x00')
            elf_with_ext.write_bytes(b'\x7fELF\x02\x01\x01\x00')
            self.assertEqual(_find_backend_exe(both, ('Die_Shift_Analyze',)), elf_no_ext)

            # 3. ensure_executable_bit sets +x cleanly
            os.chmod(elf_no_ext, 0o644)
            self.assertTrue(ensure_executable_bit(elf_no_ext))
            self.assertTrue(os.access(elf_no_ext, os.X_OK))

            # 4. clean_pyinstaller_env supports both extra_pop and force_clean
            cleaned = clean_pyinstaller_env(
                {'LD_LIBRARY_PATH': '/tmp/m', 'LD_LIBRARY_PATH_ORIG': '/usr/lib', 'PLP_WF_HEADLESS': '1'},
                extra_pop=('PLP_WF_HEADLESS',),
                force_clean=True,
            )
            self.assertEqual(cleaned['LD_LIBRARY_PATH'], '/usr/lib')
            self.assertNotIn('PLP_WF_HEADLESS', cleaned)

    def test_startup_config_malformed_json_retains_env_and_log_file_and_no_synonym_warning(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad = root / 'RealDataAnalyse.startup.json'
            bad.write_text('{bad json', encoding='utf-8')
            st_p = root / 'st.json'
            res_p = root / 'res.json'
            can_p = root / 'can.flag'
            log_p = root / 'run.log'
            with patch.dict(os.environ, {
                'PLP_WF_AUTO_CLOSE_ON_ERROR': '1',
                'PLP_WF_HEADLESS': '1',
                'PLP_WF_STATUS_FILE': str(st_p),
                'PLP_WF_RESULT_FILE': str(res_p),
                'PLP_WF_CANCEL_FILE': str(can_p),
                'REALDATA_LOG_PATH': str(log_p),
            }, clear=False):
                cfg = load_startup_config('real_data', config_path=bad)
            self.assertTrue(cfg.warning)
            self.assertTrue(cfg.auto_close_on_error)
            self.assertTrue(cfg.headless)
            self.assertEqual(cfg.status_file, st_p.resolve())
            self.assertEqual(cfg.result_file, res_p.resolve())
            self.assertEqual(cfg.cancel_file, can_p.resolve())
            self.assertEqual(cfg.log_file, log_p.resolve())

            # Agreeing headless + no_window should not emit spurious synonym warning
            good = root / 'good.json'
            good.write_text(json.dumps({'auto_open': False, 'headless': True, 'no_window': True}), encoding='utf-8')
            cfg2 = load_startup_config('real_data', config_path=good)
            self.assertTrue(cfg2.headless)
            self.assertEqual(cfg2.warning, '')

    def test_specs_include_realdata_modules_and_license_manager_linux_support(self):
        rda_spec = (ROOT / 'RealDataAnalyse' / 'RealDataAnalyse.spec').read_text(encoding='utf-8')
        for mod in ('RealDataAnalyse.headless', 'RealDataAnalyse.layer_runner', 'RealDataAnalyse.live_map', 'RealDataAnalyse.panel_reports'):
            self.assertIn(mod, rda_spec)
        lm_spec = (ROOT / 'LicenseManager' / 'LicenseManager.spec').read_text(encoding='utf-8')
        self.assertIn("sys.platform.startswith('linux')", lm_spec)
        self.assertIn('console=(not is_win)', lm_spec)
        self.assertIn('os.chmod(artifact_path, 0o755)', lm_spec)

    def test_gui_workbench_v30_hooks_status_result_cancel_and_auto_close_on_error(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from RealDataAnalyse.gui import Window, apply_startup_config
        from die_shift_studio.qt_compat import QtWidgets as W

        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st_p = root / 'gui_status.json'
            res_p = root / 'gui_result.json'
            can_p = root / 'gui_cancel.flag'
            bad_cfg = root / 'RealDataAnalyse.startup.json'
            bad_cfg.write_text('{invalid', encoding='utf-8')

            w = Window()
            try:
                with patch.dict(os.environ, {
                    'PLP_WF_STARTUP_CONFIG': '',
                    'PLP_WF_STATUS_FILE': str(st_p),
                    'PLP_WF_RESULT_FILE': str(res_p),
                    'PLP_WF_CANCEL_FILE': str(can_p),
                    'PLP_WF_AUTO_CLOSE_ON_ERROR': '1',
                }, clear=False):
                    apply_startup_config(w, base_dir=root)
                app.processEvents()
                self.assertEqual(w._wf_exit_code, 1)
                self.assertTrue(w._automation_failed)
                self.assertTrue(st_p.is_file())
                st = json.loads(st_p.read_text(encoding='utf-8'))
                self.assertEqual(st['mode'], 'gui')
                self.assertEqual(st['state'], 'failed')
                self.assertTrue(res_p.is_file())
                self.assertEqual(json.loads(res_p.read_text(encoding='utf-8'))['exit_code'], 1)
            finally:
                if not getattr(w, '_closed', False):
                    w.close()
                app.processEvents()

            # Cancel file polling sets exit_code=130 and writes cancelled status/result
            w2 = Window()
            try:
                st2 = root / 'gui_status2.json'
                res2 = root / 'gui_result2.json'
                w2.configure_workbench_hooks(status_file=st2, result_file=res2, cancel_file=can_p)
                can_p.write_text('stop', encoding='utf-8')
                w2._poll_workbench_cancel_file()
                app.processEvents()
                self.assertTrue(w2._wf_cancelled)
                self.assertEqual(w2._wf_exit_code, 130)
                self.assertEqual(json.loads(st2.read_text(encoding='utf-8'))['state'], 'cancelled')
                self.assertEqual(json.loads(res2.read_text(encoding='utf-8'))['exit_code'], 130)
            finally:
                if not getattr(w2, '_closed', False):
                    w2.close()
                app.processEvents()


if __name__ == '__main__':
    unittest.main()
