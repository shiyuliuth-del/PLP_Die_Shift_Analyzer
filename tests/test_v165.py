"""Tests for V165: RealDataAnalyse completely windowless (zero-Qt) headless CLI mode."""
import atexit
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import gdstk

from die_shift_studio.startup_config import load_startup_config
from RealDataAnalyse import main as rda_main
from RealDataAnalyse import transport as rda_transport
from RealDataAnalyse.headless import (
    EXIT_CANCELLED,
    EXIT_CONFIG_ERROR,
    EXIT_OK,
    EXIT_RUNTIME_ERROR,
    example_headless_config,
    is_headless_argv,
    run_cli,
)
from tests.test_v164 import (
    _FakeShiftTransport,
    _make_sample_project,
    _write_legacy_measurement_xlsx,
    _write_pkg_coords_xlsx,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeLayerTransport:
    """Minimal in-process transport stub for LayerCompensation (方案二) headless E2E tests."""

    def __init__(self, project_path: Path, gds_path: Path):
        self.project_path = str(Path(project_path).resolve())
        self.gds_path = str(Path(gds_path).resolve())
        self.endpoint = str(Path(project_path).resolve().parent / 'fake_layer_endpoint.json')
        self.backend = rda_transport.BACKEND_LAYER
        self.app_dir = ''
        self.process = None
        self.descriptor = {'instance_id': 'fake-layer-v165'}
        self.calls = []

    def request(self, op, params=None, *, stop=None, timeout=None, retries=0):
        self.calls.append((op, dict(params or {})))
        if op == 'info':
            return dict(result=dict(
                instance_id='fake-layer-v165',
                project=self.project_path,
                gds_path=self.gds_path,
                project_hash='fake-layer-hash',
                die_count=2,
                nominal_dies=[],
                summary={},
            ))
        if op == 'layer_compensate_batch':
            items = (params or {}).get('packages') or []
            results = []
            for pkg in items:
                pkg_id = pkg.get('package_id') or pkg.get('id')
                results.append(dict(
                    package_id=pkg_id,
                    ok=True,
                    dx=0.0,
                    dy=0.0,
                    angle=0.0,
                    drc_violations=0,
                    message='ok',
                ))
            return dict(result=dict(results=results))
        return dict(result={})


class TestV165HeadlessMode(unittest.TestCase):
    def _build_project(self, root, *, with_theory=True, with_template=False):
        proj_dir = Path(root) / 'HeadlessPanel'
        proj_path, gds_path, server_info = _make_sample_project(proj_dir)
        excel_dir = proj_dir / 'RealDataAnalyse' / 'Excel'
        excel_dir.mkdir(parents=True, exist_ok=True)
        m1 = excel_dir / 'DIE1.xlsx'
        m2 = excel_dir / 'DIE2.xlsx'
        _write_legacy_measurement_xlsx(m1, 1, [
            ('P_001', 10.0, -4.0, 0.1, 0.0, 0.0),
            ('P_002', -8.0, 6.0, -0.2, 2000.0, 0.0),
        ])
        _write_legacy_measurement_xlsx(m2, 2, [
            ('P_001', 8.0, -2.0, 0.05, 0.0, 0.0),
            ('P_002', -6.0, 5.0, -0.1, 2000.0, 0.0),
        ])
        tc_path = None
        if with_theory:
            tc_path = excel_dir / 'HeadlessPanel_pkg_coords.xlsx'
            _write_pkg_coords_xlsx(tc_path, [
                dict(package_id='PKG_000001', quadrant=1, row=0, col=0, package_x_um=0.0, package_y_um=0.0),
                dict(package_id='PKG_000002', quadrant=1, row=0, col=1, package_x_um=2000.0, package_y_um=0.0),
                dict(package_id='PKG_000003', quadrant=1, row=1, col=0, package_x_um=0.0, package_y_um=2000.0),
            ], die_count=2)
        tpl_path = None
        if with_template:
            tpl_dir = proj_dir / 'RealDataAnalyse' / 'Template'
            tpl_dir.mkdir(parents=True, exist_ok=True)
            tpl_path = tpl_dir / 'PanelTemplate.oas'
            tlib = gdstk.Library(unit=1e-6, precision=1e-9)
            tcell = tlib.new_cell('TOP')
            tcell.add(gdstk.rectangle((-100, -100), (100, 100), layer=99))
            tlib.write_oas(str(tpl_path))
        return proj_dir, proj_path, server_info, tc_path, tpl_path

    def test_zero_qt_subprocess_inspect_dump_config_and_import(self):
        """Real subprocess invocation with PyQt5/PyQt6 blocked proves 100% zero-Qt headless execution."""
        with tempfile.TemporaryDirectory(prefix='v165-zeroqt-') as tmp:
            root = Path(tmp)
            proj_dir, _, _, _, _ = self._build_project(root)
            dump_cfg = root / 'template.json'
            inspect_res = root / 'inspect.json'
            inspect_log = root / 'inspect.log'
            inspect_status = root / 'inspect_status.json'
            imp_res = root / 'import.json'
            imp_db = proj_dir / 'RealDataAnalyse' / 'Tasks' / 'cli_imp.sqlite'

            guard_code = (
                "import sys\n"
                "class _BlockQt:\n"
                "    def find_spec(self, name, path, target=None):\n"
                "        if name in ('PyQt5', 'PyQt6', 'RealDataAnalyse.gui') or name.startswith(('PyQt5.', 'PyQt6.')):\n"
                "            raise ImportError(f'Qt/GUI forbidden in headless mode: {name}')\n"
                "        return None\n"
                "sys.meta_path.insert(0, _BlockQt())\n"
                "import runpy\n"
                "sys.argv = sys.argv[1:]\n"
                "runpy.run_path(sys.argv[0], run_name='__main__')\n"
            )
            env = dict(os.environ, PYTHONUTF8='1', PYTHONPATH=str(REPO_ROOT))
            main_py = str(REPO_ROOT / 'RealDataAnalyse' / 'main.py')

            # 1) --dump-config
            r0 = subprocess.run(
                [sys.executable, '-c', guard_code, main_py, '--dump-config', str(dump_cfg)],
                cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r0.returncode, 0, r0.stdout + r0.stderr)
            dumped = json.loads(dump_cfg.read_text(encoding='utf-8'))
            self.assertTrue(dumped['headless'])
            self.assertEqual(dumped['action'], 'auto')
            self.assertIsNone(dumped['templates'])
            self.assertIsNone(dumped['theory_coords'])
            self.assertIsNone(dumped['workers'])

            # 2) --inspect (text + --result)
            r1 = subprocess.run(
                [
                    sys.executable, '-c', guard_code, main_py,
                    '--inspect', '--project', str(proj_dir),
                    '--log', str(inspect_log), '--status-file', str(inspect_status),
                    '--result', str(inspect_res),
                ],
                cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            insp = json.loads(inspect_res.read_text(encoding='utf-8'))
            self.assertEqual(insp['action'], 'inspect')
            self.assertEqual(insp['exit_code'], 0)
            self.assertEqual(insp['die_count'], 2)
            self.assertEqual(len(insp['selected_files']), 2)
            self.assertTrue(insp['theory_coords'].endswith('HeadlessPanel_pkg_coords.xlsx'))
            st1 = json.loads(inspect_status.read_text(encoding='utf-8'))
            self.assertEqual(st1['state'], 'success')
            self.assertEqual(st1['progress'], 100)

            # 2b) --inspect with --log-format jsonl (no --result) must emit RESULT event on stdout
            r1j = subprocess.run(
                [sys.executable, '-c', guard_code, main_py, '--inspect', '--project', str(proj_dir), '--log-format', 'jsonl'],
                cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r1j.returncode, 0, r1j.stdout + r1j.stderr)
            jevents = [json.loads(ln) for ln in r1j.stdout.splitlines() if ln.strip()]
            res_events = [ev for ev in jevents if ev['level'] == 'RESULT']
            self.assertEqual(len(res_events), 1)
            self.assertEqual(res_events[0]['data']['action'], 'inspect')
            self.assertEqual(res_events[0]['data']['die_count'], 2)

            # 3) --headless --action import (legacy Excel needs no backend, strictly zero Qt!)
            r2 = subprocess.run(
                [
                    sys.executable, '-c', guard_code, main_py,
                    '--headless', '--action', 'import',
                    '--project', str(proj_dir), '--database', str(imp_db),
                    '--result', str(imp_res), '--log-format', 'jsonl',
                ],
                cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            self.assertTrue(imp_db.is_file())
            imp = json.loads(imp_res.read_text(encoding='utf-8'))
            self.assertEqual(imp['state'], 'imported')
            self.assertEqual(imp['exit_code'], 0)
            self.assertEqual(imp['packages'], 2)
            lines = [ln for ln in r2.stdout.splitlines() if ln.strip()]
            self.assertGreater(len(lines), 0)
            events = [json.loads(ln) for ln in lines]
            self.assertTrue(any(ev['level'] == 'STATUS' and '完成' in ev['message'] for ev in events))

    def test_end_to_end_headless_auto_run_logs_status_result_and_g_original(self):
        with tempfile.TemporaryDirectory(prefix='v165-e2e-') as tmp:
            root = Path(tmp)
            proj_dir, proj_path, server_info, _, _ = self._build_project(root, with_theory=True)
            log_path = root / 'run.log'
            status_path = root / 'status.json'
            result_path = root / 'result.json'
            out_oas = proj_dir / 'RealDataAnalyse' / 'Output' / 'HeadlessOut.oas'
            stdout_buf = io.StringIO()

            fake = _FakeShiftTransport(proj_path, server_info)
            rc = run_cli(
                [
                    '--headless',
                    '--project', str(proj_dir),
                    '--backend', '方案一',
                    '--workers', '1',
                    '--no-compress-output',
                    '--output', str(out_oas),
                    '--log', str(log_path),
                    '--status-file', str(status_path),
                    '--result', str(result_path),
                    '--log-format', 'jsonl',
                    '--keep-backends',
                ],
                transport_override=fake,
                stdout_stream=stdout_buf,
            )
            self.assertEqual(rc, EXIT_OK, stdout_buf.getvalue())
            self.assertTrue(out_oas.is_file())
            self.assertTrue(log_path.is_file())
            self.assertTrue(status_path.is_file())
            self.assertTrue(result_path.is_file())

            # Check text log regex markers
            log_text = log_path.read_text(encoding='utf-8')
            self.assertRegex(log_text, r'\[STATUS\] STATUS 启动')
            self.assertRegex(log_text, r'\[STATUS\] STATUS 运行中')
            self.assertRegex(log_text, r'\[STAGE\] \[1/8\]')
            self.assertRegex(log_text, r'\[PROGRESS\] PROGRESS 100%')
            self.assertRegex(log_text, r'\[OUTPUT\] OUTPUT_OAS=')
            self.assertNotRegex(log_text, r'\[OUTPUT\] ERROR_EXCEL=')
            self.assertRegex(log_text, r'\[OUTPUT\] YIELD_EXCEL=')
            self.assertRegex(log_text, r'\[OUTPUT\] RESULT_JSON=')
            self.assertRegex(log_text, r'\[STATUS\] STATUS 完成')
            self.assertRegex(log_text, r'\[STATUS\] STATUS 退出 · exit_code=0')

            # Check JSONL final PROGRESS 100% carries full metrics
            events = [json.loads(ln) for ln in stdout_buf.getvalue().splitlines() if ln.strip()]
            final_prog = [ev for ev in events if ev['level'] == 'PROGRESS' and ev.get('data', {}).get('progress') == 100]
            self.assertGreaterEqual(len(final_prog), 1)
            self.assertEqual(final_prog[-1]['data']['packages_total'], 2)
            self.assertEqual(final_prog[-1]['data']['unmeasured_original_packages'], 1)

            # Verify status.json & result.json payloads
            st = json.loads(status_path.read_text(encoding='utf-8'))
            self.assertEqual(st['state'], 'success')
            self.assertEqual(st['progress'], 100)
            self.assertEqual(st['metrics']['packages_total'], 2)
            self.assertEqual(st['metrics']['unmeasured_original_packages'], 1)
            self.assertEqual(Path(st['outputs']['output_oas']).resolve(), out_oas.resolve())

            res = json.loads(result_path.read_text(encoding='utf-8'))
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(res['exit_code'], 0)
            self.assertEqual(res['unmeasured_original_packages'], 1)

            # Verify OAS actually has the 1 unmeasured G_ORIGINAL cell at (0, 2000)
            out_lib = gdstk.read_oas(str(out_oas))
            orig_cells = [c for c in out_lib.cells if c.name.startswith('G_ORIGINAL')]
            self.assertEqual(len(orig_cells), 1)
            orig_refs = [r for r in out_lib.top_level()[0].references if r.cell_name == orig_cells[0].name]
            self.assertEqual(len(orig_refs), 1)
            self.assertAlmostEqual(float(orig_refs[0].origin[0]), 0.0, places=3)
            self.assertAlmostEqual(float(orig_refs[0].origin[1]), 2000.0, places=3)

            # Re-running --action run on the already-completed DB must succeed cleanly (restores frozen settings!)
            rerun_res = root / 'rerun.json'
            rc_rerun = run_cli(
                [
                    '--headless', '--action', 'run',
                    '--project', str(proj_dir),
                    '--database', res['database'],
                    '--result', str(rerun_res),
                    '--keep-backends', '--quiet',
                ],
                transport_override=fake,
                stdout_stream=io.StringIO(),
            )
            self.assertEqual(rc_rerun, EXIT_OK)
            self.assertEqual(json.loads(rerun_res.read_text(encoding='utf-8'))['state'], 'completed')

    def test_dump_config_round_trip_preserves_templates_theory_coords_and_env_budget(self):
        """Using --dump-config as a template must NOT wipe auto-discovered templates, theory_coords, or env workers."""
        with tempfile.TemporaryDirectory(prefix='v165-roundtrip-') as tmp:
            root = Path(tmp)
            proj_dir, _, _, tc_path, tpl_path = self._build_project(root, with_theory=True, with_template=True)
            cfg_path = root / 'dumped.json'
            insp_path = root / 'insp.json'

            rc0 = run_cli(['--dump-config', str(cfg_path)], stdout_stream=io.StringIO())
            self.assertEqual(rc0, EXIT_OK)
            cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
            cfg['project'] = str(proj_dir)
            cfg['action'] = 'inspect'
            cfg['result_file'] = str(insp_path)
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')

            with mock.patch.dict(os.environ, {'PLP_WF_WORKERS': '6', 'PLP_WF_MEMORY_LIMIT_GB': '8'}):
                from RealDataAnalyse.headless import _resolve_plan, build_parser
                args = build_parser().parse_args(['--headless', '--config', str(cfg_path)])
                plan = _resolve_plan(args)
                self.assertEqual(plan['workers'], 6)
                self.assertEqual(plan['memory_mb'], 8192)
                self.assertEqual(len(plan['templates']), 1)
                self.assertEqual(Path(plan['templates'][0]).resolve(), tpl_path.resolve())
                self.assertEqual(Path(plan['theory_coords']).resolve(), tc_path.resolve())

            rc1 = run_cli(['--headless', '--config', str(cfg_path), '--quiet'], stdout_stream=io.StringIO())
            self.assertEqual(rc1, EXIT_OK)
            insp = json.loads(insp_path.read_text(encoding='utf-8'))
            self.assertEqual(len(insp['templates']), 1)
            self.assertTrue(insp['theory_coords'].endswith('HeadlessPanel_pkg_coords.xlsx'))

    def test_config_validation_exit_code_2_and_early_json_sinks(self):
        """Validation failures (ws_gate, opt_tolerance, template, dies) must return exit code 2 and honor --config sinks."""
        with tempfile.TemporaryDirectory(prefix='v165-val-') as tmp:
            root = Path(tmp)
            proj_dir, _, _, _, _ = self._build_project(root, with_theory=False)

            # 1) Invalid config inside job.json must STILL write job.json's status_file, result_file, and log_file!
            bad_cfg = root / 'bad_job.json'
            bad_cfg.write_text(json.dumps({
                'headless': True,
                'project': str(proj_dir),
                'workers': 999,
                'log_file': 'bad_cfg.log',
                'status_file': 'bad_cfg_status.json',
                'result_file': 'bad_cfg_result.json',
                'log_format': 'jsonl',
            }), encoding='utf-8')
            buf = io.StringIO()
            rc_cfg = run_cli(['--headless', '--config', str(bad_cfg)], stdout_stream=buf)
            self.assertEqual(rc_cfg, EXIT_CONFIG_ERROR)
            self.assertTrue((root / 'bad_cfg.log').is_file())
            self.assertEqual(json.loads((root / 'bad_cfg_status.json').read_text(encoding='utf-8'))['state'], 'failed')
            self.assertEqual(json.loads((root / 'bad_cfg_result.json').read_text(encoding='utf-8'))['exit_code'], EXIT_CONFIG_ERROR)
            # stdout must be valid JSONL per bad_job.json's log_format
            events = [json.loads(ln) for ln in buf.getvalue().splitlines() if ln.strip()]
            self.assertTrue(any(ev['level'] == 'ERROR' for ev in events))

            # 2) Invalid --ws-gate-width -1 -> exit 2 (not uncaught ValueError!)
            self.assertEqual(
                run_cli(['--headless', '--project', str(proj_dir), '--ws-gate-width', '-1', '--quiet'], stdout_stream=io.StringIO()),
                EXIT_CONFIG_ERROR,
            )
            # 3) Invalid --opt-tolerance 0 -> exit 2
            self.assertEqual(
                run_cli(['--headless', '--project', str(proj_dir), '--opt-tolerance', '0', '--quiet'], stdout_stream=io.StringIO()),
                EXIT_CONFIG_ERROR,
            )
            # 4) Invalid --opt-corner-angle 200 -> exit 2
            self.assertEqual(
                run_cli(['--headless', '--project', str(proj_dir), '--opt-corner-angle', '200', '--quiet'], stdout_stream=io.StringIO()),
                EXIT_CONFIG_ERROR,
            )
            # 5) Invalid --template outside project -> exit 2
            outside_tpl = root / 'outside.oas'
            outside_tpl.write_bytes(b'x')
            self.assertEqual(
                run_cli(['--headless', '--project', str(proj_dir), '--template', str(outside_tpl), '--quiet'], stdout_stream=io.StringIO()),
                EXIT_CONFIG_ERROR,
            )
            # 6) Invalid --dies 0 -> exit 2
            self.assertEqual(
                run_cli(['--headless', '--project', str(proj_dir), '--dies', '0', '--quiet'], stdout_stream=io.StringIO()),
                EXIT_CONFIG_ERROR,
            )

    def test_workbench_startup_json_aliases_early_headless_and_resume_timestamped_db(self):
        """Verify startup_config preserves headless on early returns, Workbench aliases work, and --resume finds timestamped DBs."""
        with tempfile.TemporaryDirectory(prefix='v165-wb-') as tmp:
            root = Path(tmp)
            proj_dir, proj_path, server_info, _, _ = self._build_project(root, with_theory=False)

            # 1) startup_config.py must preserve headless=True even when auto_open=False or project is omitted/invalid
            sc1 = root / 'sc_disabled.json'
            sc1.write_text(json.dumps({'auto_open': False, 'headless': True, 'initial_tab': 'task'}), encoding='utf-8')
            c1 = load_startup_config('real_data', config_path=sc1)
            self.assertFalse(c1.enabled)
            self.assertTrue(c1.headless)
            self.assertEqual(c1.initial_tab, 'task')

            sc2 = root / 'sc_noproj.json'
            sc2.write_text(json.dumps({'headless': True}), encoding='utf-8')
            self.assertTrue(load_startup_config('real_data', config_path=sc2).headless)

            sc3 = root / 'sc_badproj.json'
            sc3.write_text(json.dumps({'headless': True, 'project': str(root / 'does_not_exist')}), encoding='utf-8')
            self.assertTrue(load_startup_config('real_data', config_path=sc3).headless)

            # 2) REALDATA_CONFIG_PATH with headless=true must trigger main._startup_requests_headless()
            with mock.patch.dict(os.environ, {'REALDATA_CONFIG_PATH': str(sc1)}):
                self.assertTrue(rda_main._startup_requests_headless())
                self.assertTrue(rda_main._should_suppress_messagebox([]))

            # 3) Workbench aliases in JSON (Real_Data_Analyse section, max_workers, max_memory_mb, string ints, auto_compute_panel-only -> run)
            wb_cfg = root / 'wb_job.json'
            wb_cfg.write_text(json.dumps({
                'Real_Data_Analyse': {
                    'headless': True,
                    'project': str(proj_dir),
                    'max_workers': '4',
                    'max_memory_mb': '2048',
                    'auto_create_task': False,
                    'auto_compute_panel': True,
                    'result_options': {'optimize_drawing': 'false'},
                },
            }), encoding='utf-8')
            from RealDataAnalyse.headless import _resolve_plan, build_parser
            plan = _resolve_plan(build_parser().parse_args(['--headless', '--config', str(wb_cfg)]))
            self.assertEqual(plan['action'], 'run')
            self.assertEqual(plan['workers'], 4)
            self.assertEqual(plan['memory_mb'], 2048)
            self.assertFalse(plan['result_options']['optimize_drawing'])

            # 4) --resume finds timestamped interrupted DB even when default measurements.sqlite is already completed
            tasks_dir = proj_dir / 'RealDataAnalyse' / 'Tasks'
            tasks_dir.mkdir(parents=True, exist_ok=True)
            # First run completes default measurements.sqlite
            fake = _FakeShiftTransport(proj_path, server_info)
            rc_first = run_cli(
                ['--headless', '--project', str(proj_dir), '--no-compress-output', '--keep-backends', '--quiet'],
                transport_override=fake, stdout_stream=io.StringIO(),
            )
            self.assertEqual(rc_first, EXIT_OK)
            self.assertTrue((tasks_dir / 'measurements.sqlite').is_file())

            # Second run creates a timestamped DB and cancels before finishing
            cancel_f = root / 'cancel2.flag'
            cancel_f.write_text('stop', encoding='utf-8')
            imp2_res = root / 'imp2.json'
            rc_imp2 = run_cli(
                ['--headless', '--action', 'import', '--project', str(proj_dir), '--result', str(imp2_res), '--quiet'],
                stdout_stream=io.StringIO(),
            )
            self.assertEqual(rc_imp2, EXIT_OK)
            ts_db = Path(json.loads(imp2_res.read_text(encoding='utf-8'))['database'])
            self.assertNotEqual(ts_db.name, 'measurements.sqlite')

            # Now --resume without --database must discover and resume ts_db (not re-import a 3rd DB!)
            resume_res = root / 'resumed.json'
            rc_res = run_cli(
                ['--headless', '--project', str(proj_dir), '--resume', '--no-compress-output',
                 '--result', str(resume_res), '--keep-backends', '--quiet'],
                transport_override=fake, stdout_stream=io.StringIO(),
            )
            self.assertEqual(rc_res, EXIT_OK)
            res_obj = json.loads(resume_res.read_text(encoding='utf-8'))
            self.assertEqual(Path(res_obj['database']).resolve(), ts_db.resolve())

    def test_keep_backends_disarms_atexit_and_cancel_preserves_status_metrics(self):
        """--keep-backends must clear _LINKED_BACKENDS & disarm atexit; cancel must keep database/progress in status.json."""
        with tempfile.TemporaryDirectory(prefix='v165-keep-') as tmp:
            root = Path(tmp)
            proj_dir, proj_path, server_info, _, _ = self._build_project(root, with_theory=False)

            # Register a dummy linked backend record and verify --keep-backends calls detach_linked_backends()
            fake_t = _FakeShiftTransport(proj_path, server_info)
            fake_t.endpoint = str(root / 'fake_endpoint.json')
            fake_t.backend = rda_transport.BACKEND_DIE_SHIFT
            rda_transport.register_linked_backend(fake_t, launched=True, info={'instance_id': 'keep-test-id'})
            self.assertTrue(rda_transport.has_linked_backends())
            try:
                with mock.patch.object(rda_transport.atexit, 'unregister', wraps=rda_transport.atexit.unregister) as unreg:
                    rc = run_cli(
                        ['--headless', '--inspect', '--project', str(proj_dir), '--keep-backends', '--quiet'],
                        stdout_stream=io.StringIO(),
                    )
                    self.assertEqual(rc, EXIT_OK)
                    self.assertFalse(rda_transport.has_linked_backends())
                    unreg.assert_any_call(rda_transport._atexit_shutdown_linked_backends)
            finally:
                rda_transport.detach_linked_backends()

            # Cancel during run must preserve database & non-zero progress in status.json and protect prior OAS
            out_oas = proj_dir / 'RealDataAnalyse' / 'Output' / 'HeadlessPanel.oas'
            out_oas.parent.mkdir(parents=True, exist_ok=True)
            out_oas.write_bytes(b'PRIOR-OAS-SENTINEL')
            cancel_flag = root / 'cancel.flag'
            cancel_flag.write_text('stop', encoding='utf-8')
            st_path = root / 'cancel_status.json'
            res_path = root / 'cancel_result.json'
            log_path = root / 'cancel.log'

            rc_c = run_cli(
                [
                    '--headless', '--project', str(proj_dir),
                    '--output', str(out_oas),
                    '--cancel-file', str(cancel_flag),
                    '--status-file', str(st_path),
                    '--result', str(res_path),
                    '--log', str(log_path),
                    '--keep-backends', '--quiet',
                ],
                transport_override=fake_t,
                stdout_stream=io.StringIO(),
            )
            self.assertEqual(rc_c, EXIT_CANCELLED)
            self.assertEqual(out_oas.read_bytes(), b'PRIOR-OAS-SENTINEL')
            st = json.loads(st_path.read_text(encoding='utf-8'))
            self.assertEqual(st['state'], 'cancelled')
            self.assertGreaterEqual(st['progress'], 1)
            self.assertTrue(st['database'].endswith('.sqlite'))
            cres = json.loads(res_path.read_text(encoding='utf-8'))
            self.assertEqual(cres['exit_code'], EXIT_CANCELLED)
            self.assertEqual(cres['database'], st['database'])
            self.assertIn('STATUS 已取消', log_path.read_text(encoding='utf-8'))

    def test_layer_compensation_and_diewarp_backend_resolution_and_argv_detection(self):
        """Verify LayerCompensation & DieWarpStudio headless inspection/routing and unified argv detection."""
        with tempfile.TemporaryDirectory(prefix='v165-backends-') as tmp:
            root = Path(tmp)
            proj_dir, _, _, _, _ = self._build_project(root, with_theory=False)

            # Create a DieWarpStudio (.dwarp.json) & LayerCompensation (.lcomp.json) project file
            gds_file = next(proj_dir.glob('*.gds'))
            dwarp = proj_dir / 'Panel.dwarp.json'
            dwarp.write_text(json.dumps({
                'schema': 'die_warp_studio.v1',
                'gds_path': gds_file.name,
                'material': {},
                'solver': {},
            }), encoding='utf-8')
            lcomp = proj_dir / 'Panel.lcomp.json'
            lcomp.write_text(json.dumps({
                'gds_path': gds_file.name,
                'die_shift_method': {'version': 2},
            }), encoding='utf-8')

            # Inspect DieWarpStudio (方案三)
            dw_res = root / 'dw_insp.json'
            rc_dw = run_cli(
                ['--inspect', '--project', str(proj_dir), '--backend', '方案三', '--result', str(dw_res), '--quiet'],
                stdout_stream=io.StringIO(),
            )
            self.assertEqual(rc_dw, EXIT_OK)
            dw_obj = json.loads(dw_res.read_text(encoding='utf-8'))
            self.assertEqual(dw_obj['backend'], rda_transport.BACKEND_DIE_WARP)
            self.assertTrue(dw_obj['project'].endswith('Panel.dwarp.json'))

            # Inspect LayerCompensation (方案二) + verify .lcomp.json recognized by startup_config
            lc_res = root / 'lc_insp.json'
            rc_lc = run_cli(
                ['--inspect', '--project', str(proj_dir), '--backend', '方案二', '--result', str(lc_res), '--quiet'],
                stdout_stream=io.StringIO(),
            )
            self.assertEqual(rc_lc, EXIT_OK)
            lc_obj = json.loads(lc_res.read_text(encoding='utf-8'))
            self.assertEqual(lc_obj['backend'], rda_transport.BACKEND_LAYER)
            self.assertTrue(lc_obj['project'].endswith('Panel.lcomp.json'))

            # Explicit --excel override clears stale measurement/supplement and sets die_count cleanly
            m_one = proj_dir / 'RealDataAnalyse' / 'Excel' / 'DIE1.xlsx'
            ov_res = root / 'ov_insp.json'
            rc_ov = run_cli(
                ['--inspect', '--project', str(proj_dir), '--excel', str(m_one), '--result', str(ov_res), '--quiet'],
                stdout_stream=io.StringIO(),
            )
            self.assertEqual(rc_ov, EXIT_OK)
            ov_obj = json.loads(ov_res.read_text(encoding='utf-8'))
            self.assertEqual(ov_obj['die_count'], 1)
            self.assertEqual(len(ov_obj['selected_files']), 1)

            # Unified argv & MessageBoxW suppression checks
            self.assertTrue(is_headless_argv(['--headless']))
            self.assertTrue(is_headless_argv(['--action', 'inspect']))
            self.assertTrue(is_headless_argv(['--config', 'job.json']))
            self.assertTrue(is_headless_argv(['--result', 'out.json']))
            self.assertTrue(is_headless_argv(['--no-ws-gate']))
            self.assertTrue(rda_main._should_suppress_messagebox(['--action', 'auto']))
            self.assertFalse(is_headless_argv(['--project', 'X']))
            self.assertFalse(is_headless_argv([]))


if __name__ == '__main__':
    unittest.main()
