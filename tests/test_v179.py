"""V179 tests:
1. LiveMapWindow screen-work-area clamping (top close/minimize buttons can never be pushed off-screen
   by fullscreen preemption, DPI scaling, or resize/move), independent top-level window lifecycle,
   compact non-overflowing layout, and in-window Minimize/Close controls & shortcuts.
2. Complete optional-Mark resilience: projects without any Mark files (even when Workbench G_MARK
   layer_definition is present), projects with corrupt/unreadable Mark files, empty/incomplete Mark
   rows, or Mark-injector failures cleanly skip G_MARK and never refuse or block calculation.
"""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import gdstk

from die_shift_studio.jobs import REALDATA_DIRECTORY, provision_project
from RealDataAnalyse.backend_template import merge_templates_into_oas
from RealDataAnalyse.excel import generate_example, import_files
from RealDataAnalyse.headless import EXIT_OK, _resolve_plan, build_parser, run_cli
from RealDataAnalyse.live_map import (
    compute_clamped_window_geometry,
    titlebar_controls_visible_on_screens,
)
from RealDataAnalyse.mark_info import (
    DEFAULT_MARK_ARC_POINTS,
    has_drawable_marks,
    inject_g_mark_into_oas,
    safe_analyze_panel_marks,
)
from RealDataAnalyse.projects import load_folder, reload_folder_files
from RealDataAnalyse.runner import Runner


def _make_minimal_project(folder: Path, *, with_excel: bool = True) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    ws = provision_project(folder)
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    top.add(gdstk.rectangle((0, 0), (1000, 1000), layer=127, datatype=0))
    top.add(gdstk.rectangle((150, 150), (350, 350), layer=128, datatype=0))
    top.add(gdstk.rectangle((100, 100), (200, 200), layer=1, datatype=0))
    top.add(gdstk.rectangle((500, 500), (650, 650), layer=30, datatype=0))
    gds_path = folder / 'sample.gds'
    lib.write_gds(str(gds_path))
    proj = folder / 'sample.dshift.json'
    proj.write_text(json.dumps({
        'gds_path': 'sample.gds',
        'parameters': {'single_bound_x_um': 15.0, 'single_bound_y_um': 15.0},
    }, ensure_ascii=False), encoding='utf-8')
    if with_excel:
        generate_example(ws / 'Excel', count=2, die_count=2)
    return proj


class TestV179LiveMapGeometryClamping(unittest.TestCase):
    def test_compute_clamped_window_geometry_top_pushoff_oversize_multimonitor_and_maximized(self):
        # 1. Titlebar pushed above screen top (e.g. external fullscreen preemption / DWM shift)
        plan = compute_clamped_window_geometry(
            frame_rect=(100, -120, 1000, 700),
            geom_rect=(108, -84, 984, 656),
            avail_rect=(0, 0, 1920, 1040),
        )
        self.assertTrue(plan['changed'])
        self.assertFalse(plan['unmaximize'])
        self.assertIsNone(plan['resize'])
        self.assertEqual(plan['move'], (100, 0))

        # 2. Oversized window on 150%-DPI laptop screen (1280 x 680 available) -> shrinks cleanly & keeps top/right in view
        plan_dpi = compute_clamped_window_geometry(
            frame_rect=(260, -60, 1096, 804),
            geom_rect=(268, -24, 1080, 760),
            avail_rect=(0, 0, 1280, 680),
        )
        self.assertTrue(plan_dpi['changed'])
        self.assertIsNotNone(plan_dpi['resize'])
        new_cw, new_ch = plan_dpi['resize']
        self.assertLessEqual(new_cw + 16, 1280)
        self.assertLessEqual(new_ch + 44, 680)
        new_fx, new_fy = plan_dpi['move']
        self.assertGreaterEqual(new_fx, 0)
        self.assertGreaterEqual(new_fy, 0)
        self.assertLessEqual(new_fx + new_cw + 16, 1280)
        self.assertLessEqual(new_fy + new_ch + 44, 680)

        # 3. Right edge pushed off-screen (hiding top-right Close X button) -> pulled back inside right bound
        plan_right = compute_clamped_window_geometry(
            frame_rect=(1500, 40, 800, 600),
            geom_rect=(1508, 76, 784, 556),
            avail_rect=(0, 0, 1920, 1040),
        )
        self.assertTrue(plan_right['changed'])
        self.assertEqual(plan_right['move'], (1120, 40))

        # 4. Secondary monitor (x=1920..3840) keeps window on secondary monitor (never yanks to primary!)
        plan_mon2 = compute_clamped_window_geometry(
            frame_rect=(2100, -90, 900, 650),
            geom_rect=(2108, -54, 884, 606),
            avail_rect=(1920, 0, 1920, 1040),
        )
        self.assertTrue(plan_mon2['changed'])
        self.assertEqual(plan_mon2['move'], (2100, 0))

        # 5. Healthy Windows maximized window (-8 px invisible outer border, client y >= avail_y) -> untouched!
        plan_max_ok = compute_clamped_window_geometry(
            frame_rect=(-8, -8, 1936, 1056),
            geom_rect=(0, 30, 1920, 1010),
            avail_rect=(0, 0, 1920, 1040),
            is_maximized=True,
        )
        self.assertFalse(plan_max_ok['changed'])
        self.assertFalse(plan_max_ok['unmaximize'])

        # 6. Glitched maximized window whose titlebar got pushed above avail.top() -> un-maximize & clamp!
        plan_max_bad = compute_clamped_window_geometry(
            frame_rect=(-8, -60, 1936, 1100),
            geom_rect=(0, -24, 1920, 1056),
            avail_rect=(0, 0, 1920, 1040),
            is_maximized=True,
        )
        self.assertTrue(plan_max_bad['changed'])
        self.assertTrue(plan_max_bad['unmaximize'])
        self.assertIsNotNone(plan_max_bad['resize'])
        self.assertGreaterEqual(plan_max_bad['move'][1], 0)

        # 7. allow_shrink=False still strictly keeps titlebar top >= avail_y even if taller than screen
        plan_no_shrink = compute_clamped_window_geometry(
            frame_rect=(50, -100, 900, 900),
            geom_rect=(58, -64, 884, 856),
            avail_rect=(0, 0, 1280, 680),
            allow_shrink=False,
        )
        self.assertTrue(plan_no_shrink['changed'])
        self.assertIsNone(plan_no_shrink['resize'])
        self.assertEqual(plan_no_shrink['move'][1], 0)

        # 8. Negative-coordinate secondary monitors (left and above primary) stay on their own monitor
        plan_left = compute_clamped_window_geometry(
            frame_rect=(-1800, -90, 900, 650),
            geom_rect=(-1792, -54, 884, 606),
            avail_rect=(-1920, 0, 1920, 1040),
        )
        self.assertTrue(plan_left['changed'])
        self.assertEqual(plan_left['move'], (-1800, 0))

        plan_above = compute_clamped_window_geometry(
            frame_rect=(100, -1180, 900, 650),
            geom_rect=(108, -1144, 884, 606),
            avail_rect=(0, -1080, 1920, 1080),
        )
        self.assertTrue(plan_above['changed'])
        self.assertEqual(plan_above['move'], (100, -1080))

        # 9. Windows 10/11 Aero Snap (invisible 7px left/right/bottom DWM border, visible client inside avail) -> untouched!
        plan_snap = compute_clamped_window_geometry(
            frame_rect=(-7, 0, 974, 1047),
            geom_rect=(0, 31, 960, 1009),
            avail_rect=(0, 0, 1920, 1040),
        )
        self.assertFalse(plan_snap['changed'])

    def test_titlebar_controls_visible_stacked_and_l_shaped_monitors(self):
        # Stacked monitors: Mon2 above Mon1 -> dragging upward into Mon2 is allowed; above Mon2 is rejected!
        stacked = [(0, 0, 1920, 1040), (0, -1080, 1920, 1080)]
        self.assertTrue(titlebar_controls_visible_on_screens((200, -100, 900, 650), stacked))
        self.assertFalse(titlebar_controls_visible_on_screens((200, -1140, 900, 650), stacked))

        # L-shaped monitors: Mon1 (0,0,1920,1040) + lower Mon2 (1920,300,1280,720)
        # Close button pushed into unreachable top-right dead space (x=2260, y=48) -> detected as off-screen!
        l_shape = [(0, 0, 1920, 1040), (1920, 300, 1280, 720)]
        self.assertFalse(titlebar_controls_visible_on_screens((1500, 40, 800, 600), l_shape))
        # Properly inside Mon2 -> reachable!
        self.assertTrue(titlebar_controls_visible_on_screens((2000, 340, 800, 600), l_shape))
        # Aero-Snapped right half on Mon1 -> reachable!
        self.assertTrue(titlebar_controls_visible_on_screens((953, 0, 974, 1047), l_shape))


class TestV179LiveMapWindowQtBehavior(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        cls.app = W.QApplication.instance() or W.QApplication([])

    def test_livemap_window_controls_clamp_reopen_and_gui_lifecycle(self):
        from die_shift_studio.qt_compat import QtCore, QtGui, QtWidgets as W
        from RealDataAnalyse.gui import Window
        from RealDataAnalyse.live_map import LiveMapWindow

        active_evt = threading.Event()
        win = LiveMapWindow(lambda: ('', ''), parent=None, active_event=active_evt)
        try:
            # Explicit full OS window flags (Title + SystemMenu + Min + Max + Close)
            wt = getattr(QtCore.Qt, 'WindowType', QtCore.Qt)
            fl = win.windowFlags()
            for bit in (
                wt.Window,
                wt.WindowTitleHint,
                wt.WindowSystemMenuHint,
                wt.WindowMinimizeButtonHint,
                wt.WindowMaximizeButtonHint,
                wt.WindowCloseButtonHint,
            ):
                self.assertTrue(bool(fl & bit), f'Missing window flag: {bit}')

            # Permanent in-window Minimize & Close buttons on top toolbar + Ctrl+W shortcut
            self.assertEqual(win.minimize_button.text(), '最小化')
            self.assertEqual(win.close_window_button.text(), '关闭')
            self.assertTrue(hasattr(win, '_close_shortcut'))

            # Long summary AND long source_label text must NOT inflate window minimumSizeHint width
            win.summary_label.setText('理论总数 9999 · ' + '测试状态统计信息 ' * 20)
            win.source_label.setText('非常长的芯片理论位置坐标文件名_' + 'ABCD' * 40 + '.xlsx')
            self.app.processEvents()
            self.assertLessEqual(win.minimumSizeHint().width(), 860)
            self.assertLessEqual(win.canvas.minimumWidth(), win._MIN_CLIENT_W)
            self.assertLessEqual(win.canvas.minimumHeight(), win._MIN_CLIENT_H)
            # Toolbar buttons inside QDialog must NOT have autoDefault enabled
            for btn in (win.fit_button, win.refresh_button, win.clear_selection_button,
                        win.minimize_button, win.close_window_button):
                self.assertFalse(btn.autoDefault())
                self.assertFalse(btn.isDefault())

            # Simulate external push-off above screen top & oversized geometry on small 1280x680 screen
            win.show()
            self.app.processEvents()
            self.assertTrue(active_evt.is_set())
            win.resize(1400, 900)
            win.move(250, -150)
            self.app.processEvents()
            adjusted = win.ensure_on_screen(
                shrink_if_needed=True,
                avail_override=QtCore.QRect(0, 0, 1280, 680),
            )
            self.assertTrue(adjusted)
            self.app.processEvents()
            self.assertGreaterEqual(win.frameGeometry().top(), 0)
            self.assertLessEqual(win.frameGeometry().right(), 1280)
            self.assertLessEqual(win.height(), 680)
            self.assertLessEqual(win.width(), 1280)

            # WindowActivate event schedules clamp timer (rescues window after external fullscreen exits)
            win._clamp_timer.stop()
            ev_type = getattr(QtCore.QEvent, 'Type', QtCore.QEvent)
            QtCore.QCoreApplication.sendEvent(win, QtCore.QEvent(ev_type.WindowActivate))
            self.assertTrue(win._clamp_timer.isActive())

            # Clicking in-window Close button closes cleanly, stops timers, disconnects screen signals, clears active_event
            win.close_window_button.click()
            self.app.processEvents()
            self.assertFalse(win.isVisible())
            self.assertFalse(active_evt.is_set())
            self.assertFalse(win._screen_signals_connected)

            # Re-opening the same instance reconnects screen signals & re-activates polling cleanly
            win.show()
            self.app.processEvents()
            self.assertTrue(win.isVisible())
            self.assertTrue(win._screen_signals_connected)
            self.assertTrue(active_evt.is_set())

            # Pressing Esc on canvas with NO selection closes the popup cleanly
            key_enum = getattr(QtCore.Qt, 'Key', QtCore.Qt)
            mod_enum = getattr(QtCore.Qt, 'KeyboardModifier', QtCore.Qt)
            ev_esc = QtGui.QKeyEvent(
                getattr(QtCore.QEvent, 'Type', QtCore.QEvent).KeyPress,
                key_enum.Key_Escape,
                mod_enum.NoModifier,
            )
            QtCore.QCoreApplication.sendEvent(win.canvas, ev_esc)
            self.app.processEvents()
            self.assertFalse(win.isVisible())
            self.assertFalse(active_evt.is_set())
            # Verify minimized window stays minimized across ensure_on_screen / WindowActivate / moveEvent
            win.show()
            self.app.processEvents()
            win.showMinimized()
            self.app.processEvents()
            self.assertTrue(win.isMinimized())
            self.assertFalse(win.ensure_on_screen(avail_override=QtCore.QRect(0, 0, 1280, 680)))
            self.assertTrue(win.isMinimized())
            win._clamp_timer.stop()
            QtCore.QCoreApplication.sendEvent(win, QtCore.QEvent(ev_type.WindowActivate))
            self.assertFalse(win._clamp_timer.isActive())
            win.showNormal()
            self.app.processEvents()

            # Verify deleted QScreen wrapper raising RuntimeError during _disconnect_screen_signals
            # NEVER aborts _release_on_close() or leaks active_event!
            class _DeadScreen:
                def __getattr__(self, name):
                    raise RuntimeError('wrapped C/C++ object of type QScreen has been deleted')

            win._connected_screens.append(_DeadScreen())
            win.close_window_button.click()
            self.app.processEvents()
            self.assertFalse(win.isVisible())
            self.assertFalse(active_evt.is_set())
            self.assertEqual(win._connected_screens, [])
        finally:
            win.close()
            self.app.processEvents()

        # Verify _target_screen() consults owner.screen() BEFORE self.screen() prior to first show()
        class _FakeScreen:
            def availableGeometry(self):
                return QtCore.QRect(1920, 0, 1920, 1040)

        sentinel_screen = _FakeScreen()

        class _FakeOwner:
            def screen(self):
                return sentinel_screen

        owner_holder = _FakeOwner()
        win_owned = LiveMapWindow(lambda: ('', ''), parent=None, owner=owner_holder)
        try:
            self.assertIs(win_owned._target_screen(), sentinel_screen)
            self.assertGreaterEqual(win_owned.x(), 1920)
        finally:
            win_owned.close()
            self.app.processEvents()

        # Verify Main Window open_live_map creates independent top-level LiveMapWindow (parent=None)
        # and cleans it up cleanly when main window closes.
        main_win = Window()
        try:
            main_win.open_live_map()
            self.app.processEvents()
            lm = main_win.live_map_window
            self.assertIsNotNone(lm)
            self.assertIsNone(lm.parent())
            self.assertTrue(lm.isVisible())
            # Push off-screen and re-click open_live_map -> brought back on screen!
            lm.move(0, -180)
            self.app.processEvents()
            main_win.open_live_map()
            self.app.processEvents()
            self.assertGreaterEqual(lm.frameGeometry().top(), 0)
        finally:
            main_win.close()
            self.app.processEvents()
            self.assertIsNone(main_win.live_map_window)


class TestV179OptionalMarkNeverBlocksCalculation(unittest.TestCase):
    def test_project_without_mark_files_loads_reloads_and_plans_cleanly(self):
        with tempfile.TemporaryDirectory(prefix='v179-nomark-') as tmp:
            folder = Path(tmp) / 'NoMarkCase'
            _make_minimal_project(folder, with_excel=True)

            cfg = load_folder(folder)
            self.assertEqual(cfg['marks'], [])
            self.assertEqual(cfg['mark_info']['warnings'], [])

            refreshed = reload_folder_files(folder, previous_files=cfg['files'])
            self.assertEqual(refreshed['marks'], [])

            # Headless config with blank/whitespace/null Mark fields & legacy float controls never fail validation
            proj_cfg_path = folder / REALDATA_DIRECTORY / 'RealDataAnalyse.project.json'
            proj_cfg_path.write_text(json.dumps({
                'schema': 1,
                'project': 'sample.dshift.json',
                'files': [
                    {'path': f'{REALDATA_DIRECTORY}/Excel/GD55_SYNTHETIC_DIE1.xlsx', 'enabled': True},
                    {'path': f'{REALDATA_DIRECTORY}/Excel/GD55_SYNTHETIC_DIE2.xlsx', 'enabled': True},
                ],
                'database': f'{REALDATA_DIRECTORY}/Tasks/measurements.sqlite',
                'output': f'{REALDATA_DIRECTORY}/Output/NoMarkCase.oas',
                'controls': {'dies': 2, 'mark_arc_points': 128.5},
            }, ensure_ascii=False), encoding='utf-8')
            cfg_json = folder / 'headless.json'
            cfg_json.write_text(json.dumps({
                'project': str(folder),
                'marks': '   ',
                'mark_arc_points': '   ',
            }, ensure_ascii=False), encoding='utf-8')
            args = build_parser().parse_args(['--config', str(cfg_json)])
            plan = _resolve_plan(args)
            self.assertEqual(plan['marks'], [])
            self.assertTrue(plan['marks_explicit'])
            self.assertEqual(plan['mark_arc_points'], 128)

    def test_corrupt_mark_files_and_unexpected_mark_parser_errors_never_block_load(self):
        with tempfile.TemporaryDirectory(prefix='v179-badmark-') as tmp:
            folder = Path(tmp) / 'CorruptMarkCase'
            _make_minimal_project(folder, with_excel=True)
            excel_dir = folder / REALDATA_DIRECTORY / 'Excel'
            # Binary garbage inside Mark sidecars must never break load_folder / reload_folder_files!
            (excel_dir / 'Partition0_MoveMarkPos.csv').write_bytes(b'\xff\xfe\x00\x00BAD\x80\x81\x00\xff')
            (excel_dir / 'Broken_MarkPos.csv').write_bytes(b'\x00\xff\xfeGARBAGE')

            cfg = load_folder(folder)
            self.assertEqual(cfg['marks'], [])
            self.assertEqual(len(cfg['files']), 2)  # Both DIE Excel files still discovered cleanly!

            # Even if analyze_panel_marks itself raises an unexpected RuntimeError, safe wrapper catches it!
            with patch('RealDataAnalyse.mark_info.analyze_panel_marks', side_effect=RuntimeError('simulated disk error')):
                safe_res = safe_analyze_panel_marks([excel_dir], project_root=folder)
                self.assertEqual(safe_res['marks'], [])
                self.assertTrue(any('跳过' in w for w in safe_res['warnings']))

                cfg2 = load_folder(folder)
                self.assertEqual(cfg2['marks'], [])
                self.assertEqual(len(cfg2['files']), 2)

                ref2 = reload_folder_files(folder, previous_files=cfg2['files'])
                self.assertEqual(ref2['marks'], [])

    def test_mark_injector_failure_never_aborts_final_oas_write(self):
        with tempfile.TemporaryDirectory(prefix='v179-mark-err-') as tmp:
            root = Path(tmp)
            base_oas = root / 'base.oas'
            out_oas = root / 'final.oas'
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            pkg = lib.new_cell('Package_000000001')
            pkg.add(gdstk.rectangle((0, 0), (100, 100), layer=1, datatype=0))
            top.add(gdstk.Reference(pkg, origin=(1000.0, 2000.0)))
            lib.write_oas(str(base_oas))

            def _exploding_mark_injector(_out_lib, _out_top):
                raise RuntimeError('unexpected mark drawing error')

            stats = merge_templates_into_oas(
                base_oas, [], out_oas, threading.Event(),
                mark_injector=_exploding_mark_injector,
                force_rewrite=True,
            )
            self.assertTrue(out_oas.is_file() and out_oas.stat().st_size > 0)
            self.assertFalse(stats['mark_info'].get('modified'))
            self.assertIn('unexpected mark drawing error', stats['mark_info'].get('error', ''))

            # Verify final OAS is completely intact with Package_000000001 and NO broken G_MARK!
            read_lib = gdstk.read_oas(str(out_oas))
            out_top, = read_lib.top_level()
            self.assertEqual([r.cell_name for r in out_top.references], ['Package_000000001'])

            # Audit P1 #3: inject_g_mark_into_oas rollback leaves ZERO orphaned G_MARK cells on mid-loop failure!
            lib_rb = gdstk.Library(unit=1e-6, precision=1e-9)
            top_rb = lib_rb.new_cell('TopCell')
            pkg_rb = lib_rb.new_cell('Package_000000001')
            pkg_rb.add(gdstk.rectangle((0, 0), (100, 100), layer=1, datatype=0))
            top_rb.add(gdstk.Reference(pkg_rb, origin=(0.0, 0.0)))
            real_ref = gdstk.Reference
            call_count = {'n': 0}

            def _fail_second_ref(*a, **kw):
                call_count['n'] += 1
                if call_count['n'] == 2:
                    raise RuntimeError('mid-loop ref boom')
                return real_ref(*a, **kw)

            two_marks = [
                dict(name='M1', shape='圆形', x_um=0.0, y_um=0.0, dx_um=200.0, dy_um=200.0),
                dict(name='M2', shape='矩形', x_um=500.0, y_um=0.0, dx_um=300.0, dy_um=100.0),
            ]
            with patch('gdstk.Reference', side_effect=_fail_second_ref):
                with self.assertRaisesRegex(RuntimeError, 'mid-loop ref boom'):
                    inject_g_mark_into_oas(lib_rb, top_rb, two_marks)
            self.assertEqual(sorted(c.name for c in lib_rb.cells), ['Package_000000001', 'TopCell'])
            self.assertEqual([r.cell_name for r in top_rb.references], ['Package_000000001'])

    def test_runner_logs_mark_error_even_when_rewrote_oas_false_and_import_persists_explicit_empty_marks(self):
        """Audit P1 #3 & P2 #4: Runner logs mark error when rewrote_oas=False; --action import saves explicit empty marks."""
        import io
        from test_realdata_errors import FakeService
        from RealDataAnalyse.storage import Ledger

        with tempfile.TemporaryDirectory(prefix='v179-audit-runner-') as tmp:
            folder = Path(tmp).resolve() / 'AuditCase'
            folder.mkdir(parents=True, exist_ok=True)
            ws = provision_project(folder)
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TOP')
            top.add(gdstk.rectangle((0, 0), (1000, 1000), layer=127, datatype=0))
            top.add(gdstk.rectangle((150, 150), (350, 350), layer=128, datatype=0))
            lib.write_gds(str(folder / 'source.gds'))
            proj = folder / 'case.json'
            proj.write_text(json.dumps({
                'gds_path': 'source.gds',
                'parameters': {'single_bound_x_um': 15.0, 'single_bound_y_um': 15.0},
            }, ensure_ascii=False), encoding='utf-8')
            excel_files = generate_example(ws / 'Excel', count=2, die_count=2)

            # 1. Runner with has_other_ops=False (no layerdef, no template) and failing inject_g_mark_into_oas:
            #    rewrote_oas=False MUST still emit WARNING log and still publish the complete OAS!
            db1 = ws / 'Tasks' / 'merr.sqlite'
            import_files(excel_files, db1, 2, 1, threading.Event())
            service = FakeService(folder)
            out1 = ws / 'Output' / 'merr.oas'
            notes = []
            with patch('RealDataAnalyse.runner.inject_g_mark_into_oas', side_effect=RuntimeError('mark inject boom')):
                res = Runner(
                    db1, folder / 'ipc.json', proj, out1,
                    transport=service,
                    marks=[dict(name='M1', shape='圆形', x_um=0.0, y_um=0.0, dx_um=200.0, dy_um=200.0)],
                    save_final_map=False,
                    progress=lambda m: notes.append(m.get('text', '') if isinstance(m, dict) else str(m)),
                ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertTrue(out1.is_file() and out1.stat().st_size > 0)
            self.assertTrue(any('写入 G_MARK 失败' in n and 'mark inject boom' in n for n in notes))

            # 2. Split --action import with explicit empty marks=[] persists [] in SQLite ledger!
            db_imp = ws / 'Tasks' / 'imp_empty_marks.sqlite'
            cfg_imp = folder / 'empty_marks.json'
            cfg_imp.write_text(json.dumps({'project': str(folder), 'marks': []}, ensure_ascii=False), encoding='utf-8')
            rc_imp = run_cli(
                ['--action', 'import', '--config', str(cfg_imp), '--database', str(db_imp)],
                stdout_stream=io.StringIO(),
            )
            self.assertEqual(rc_imp, EXIT_OK)
            ledger = Ledger(db_imp)
            try:
                self.assertEqual(ledger.get('marks'), [])
            finally:
                ledger.close()

    def test_runner_and_headless_complete_cleanly_without_mark_files_even_with_g_mark_layerdef(self):
        import io
        from test_realdata_errors import FakeService

        with tempfile.TemporaryDirectory(prefix='v179-runner-nomark-') as tmp:
            folder = Path(tmp).resolve() / 'NoMarkRun'
            folder.mkdir(parents=True, exist_ok=True)
            ws = provision_project(folder)
            # Match FakeService's case.json / source.gds so both Runner and headless auto-discover it cleanly.
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TOP')
            top.add(gdstk.rectangle((0, 0), (1000, 1000), layer=127, datatype=0))
            top.add(gdstk.rectangle((150, 150), (350, 350), layer=128, datatype=0))
            top.add(gdstk.rectangle((100, 100), (200, 200), layer=1, datatype=0))
            top.add(gdstk.rectangle((500, 500), (650, 650), layer=30, datatype=0))
            lib.write_gds(str(folder / 'source.gds'))
            proj = folder / 'case.json'
            proj.write_text(json.dumps({
                'gds_path': 'source.gds',
                'parameters': {'single_bound_x_um': 15.0, 'single_bound_y_um': 15.0},
            }, ensure_ascii=False), encoding='utf-8')
            excel_files = generate_example(ws / 'Excel', count=2, die_count=2)

            # Add Workbench layer_definition containing a G_MARK row + a non-reconstructed layer,
            # while providing ZERO Mark files in the project!
            ld_dir = ws / 'LayerDef'
            ld_dir.mkdir(parents=True, exist_ok=True)
            (ld_dir / 'wb.layerdef.json').write_text(json.dumps({
                'schema': 'plp_layer_definition.v1',
                'layers': [
                    {'layer_key': '1/0', 'layer': 1, 'datatype': 0, 'name': 'RDL1', 'function': '线路', 'reconstruct': '固定RDL'},
                    {'layer_key': '30/0', 'layer': 30, 'datatype': 0, 'name': 'EXTRA_VIA', 'function': '过孔', 'reconstruct': '不参与'},
                    {'layer_key': '205/0', 'layer': 205, 'datatype': 0, 'name': '玻璃MARK', 'function': 'G_MARK', 'reconstruct': '不参与'},
                ],
            }, ensure_ascii=False), encoding='utf-8')

            # 1. Direct Runner with marks=[] AND with incomplete marks (missing shape/DX/DY)
            db1 = ws / 'Tasks' / 'nomark.sqlite'
            import_files(excel_files, db1, 2, 1, threading.Event())
            service = FakeService(folder)
            out1 = ws / 'Output' / 'nomark.oas'
            notes = []
            res = Runner(
                db1, folder / 'ipc.json', proj, out1,
                transport=service,
                marks=[],
                save_final_map=False,
                progress=lambda m: notes.append(m.get('text', '') if isinstance(m, dict) else str(m)),
            ).run()
            self.assertEqual(res['state'], 'completed')
            self.assertEqual(res.get('mark_count', 0), 0)
            self.assertEqual(res.get('mark_cell', ''), '')
            self.assertTrue(out1.is_file())
            out_lib = gdstk.read_oas(str(out1))
            out_top, = out_lib.top_level()
            self.assertNotIn('G_MARK', [r.cell_name for r in out_top.references])
            self.assertNotIn('G_MARK', [c.name for c in out_lib.cells])
            # Non-reconstructed layer 30/0 from layer_definition still present in output OAS!
            all_layers = set()
            for c in out_lib.cells:
                for p in c.polygons:
                    all_layers.add((int(p.layer), int(p.datatype)))
            self.assertIn((30, 0), all_layers)
            self.assertTrue(any('跳过添加 G_MARK' in n for n in notes))

            # 2. Incomplete marks (e.g. X/Y only, no shape/DX/DY) also skip G_MARK cleanly without refusing!
            self.assertFalse(has_drawable_marks([dict(name='OnlyXY', shape='', x_um=100.0, y_um=200.0)]))
            inj_res = inject_g_mark_into_oas(out_lib, out_top, [dict(name='OnlyXY', shape='', x_um=100.0, y_um=200.0)])
            self.assertFalse(inj_res['modified'])
            self.assertEqual(inj_res['skipped_count'], 1)

            # 3. Full headless --action auto on the same Mark-free project!
            out2 = ws / 'Output' / 'headless_nomark.oas'
            db2 = ws / 'Tasks' / 'headless_nomark.sqlite'
            res_json = ws / 'Output' / 'headless_result.json'

            class _HeadlessFakeService(FakeService):
                def request(self, command, args=None, **kw):
                    r = super().request(command, args=args, **kw)
                    if command == 'batch.begin' and isinstance(r, dict):
                        target = r.get('result') if isinstance(r.get('result'), dict) else r
                        target['create_cells'] = True
                        target['compress_output'] = False
                    elif command == 'batch.end' and 'end' in self.tasks and isinstance(self.tasks['end'], dict):
                        self.tasks['end']['create_cells'] = True
                        self.tasks['end']['compress_output'] = False
                    return r

            service2 = _HeadlessFakeService(folder)
            buf = io.StringIO()
            exit_code = run_cli(
                [
                    '--project', str(folder),
                    '--action', 'auto',
                    '--database', str(db2),
                    '--output', str(out2),
                    '--result', str(res_json),
                    '--create-cells',
                    '--no-compress-output',
                    '--no-optimize-drawing',
                    '--no-compact',
                    '--no-save-final-map',
                    '--keep-backends',
                ],
                transport_override=service2,
                stdout_stream=buf,
            )
            self.assertEqual(exit_code, EXIT_OK, buf.getvalue())
            payload = json.loads(res_json.read_text(encoding='utf-8'))
            self.assertEqual(payload['state'], 'completed')
            self.assertEqual(payload.get('mark_count', 0), 0)
            self.assertTrue(out2.is_file())
            h_lib = gdstk.read_oas(str(out2))
            self.assertNotIn('G_MARK', [c.name for c in h_lib.cells])
            h_layers = {
                (int(p.layer), int(p.datatype))
                for c in h_lib.cells for p in c.polygons
            }
            self.assertIn((30, 0), h_layers)


if __name__ == '__main__':
    unittest.main()
