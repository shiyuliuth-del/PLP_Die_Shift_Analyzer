"""V150 regression tests: versioned Vxx EXE packaging/discovery and zero-blank-margin middle-button pan."""
import math
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import gdstk
import numpy as np
from matplotlib.backend_bases import MouseButton, MouseEvent

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from die_shift_studio import __version__
from die_shift_studio.gui import MainWindow
from die_shift_studio.navigation import Navigation
from die_shift_studio.qt_compat import QtWidgets as W
from die_shift_studio.startup_config import find_startup_config, load_startup_config
from RealDataAnalyse.rigid_backend import engine_hashes
from RealDataAnalyse.transport import (
    BACKEND_DIE_SHIFT,
    BACKEND_DIE_WARP,
    BACKEND_LAYER,
    resolve_app,
)
from qt_shutdown import close_window

ROOT = Path(__file__).resolve().parents[1]


def _wait_idle(app, window, timeout=15.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        app.processEvents()
        stage_busy = getattr(window.reconstruction_overlay, '_stage_worker', None) is not None
        busy = (window.worker is not None) or bool(window.preview_workers) or (window.motion_worker is not None) or stage_busy
        if not busy and window.preview_pending is None and not window.coverage_timer.isActive():
            time.sleep(0.01)
            app.processEvents()
            stage_busy = getattr(window.reconstruction_overlay, '_stage_worker', None) is not None
            busy = (window.worker is not None) or bool(window.preview_workers) or (window.motion_worker is not None) or stage_busy
            if not busy and window.preview_pending is None and not window.coverage_timer.isActive():
                return
        time.sleep(0.01)
    raise TimeoutError('MainWindow did not settle within timeout')


def _make_tiled_board_gds(path: Path):
    """Create a large board densely tiled with copper rectangles so every offscreen edge has visible geometry."""
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TOP')
    # Package border: [-1000, 1000] x [-600, 600]
    top.add(gdstk.rectangle((-1000, -600), (1000, 600), layer=1, datatype=0))
    # Die border in center
    top.add(gdstk.rectangle((-200, -150), (200, 150), layer=2, datatype=0))
    # Dense copper bars covering the entire package on layer 5/0 so any viewport slice has rich copper
    for x in range(-950, 950, 50):
        for y in range(-550, 550, 50):
            top.add(gdstk.rectangle((x, y), (x + 32, y + 32), layer=5, datatype=0))
    lib.write_gds(str(path))
    return path


class V150VersionedExeTests(unittest.TestCase):
    def test_dependencies_cli_prints_version(self):
        proc = subprocess.run(
            [sys.executable, '-m', 'die_shift_studio.dependencies', '--version'],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), __version__)

    def test_specs_and_batch_scripts_require_versioned_exe_names(self):
        dsa_spec = (ROOT / 'Die_Shift_Analyze.spec').read_text(encoding='utf-8')
        self.assertIn('from die_shift_studio import __version__', dsa_spec)
        self.assertIn("exe_name=f'Die_Shift_Analyze_{__version__}'", dsa_spec)
        self.assertIn('name=exe_name', dsa_spec)
        self.assertIn("f'{exe_name}.exe'", dsa_spec)

        rda_spec = (ROOT / 'RealDataAnalyse' / 'RealDataAnalyse.spec').read_text(encoding='utf-8')
        self.assertIn('from die_shift_studio import __version__', rda_spec)
        self.assertIn("exe_name = f'RealDataAnalyse_{__version__}'", rda_spec)
        self.assertIn('name=exe_name', rda_spec)

        lm_spec = (ROOT / 'LicenseManager' / 'LicenseManager.spec').read_text(encoding='utf-8')
        self.assertIn('from die_shift_studio import __version__', lm_spec)
        self.assertIn("exe_name=f'LicenseManager_{__version__}'", lm_spec)
        self.assertIn('name=exe_name', lm_spec)

        for name in ('BUILD.bat', 'LicenseManager_BUILD.bat', 'DieShiftAnalyze_RUN.bat', 'RealDataAnalyze_RUN.bat'):
            raw = (ROOT / name).read_bytes()
            self.assertIn(b'\r\n', raw, f'{name} must preserve Windows CRLF endings')
            self.assertNotIn(b'\r\r\n', raw, f'{name} must not have doubled CR')

        build_bat = (ROOT / 'BUILD.bat').read_text(encoding='ascii')
        self.assertIn('""%DSA_PYTHON%" -m die_shift_studio.dependencies --version"', build_bat)
        self.assertIn(r'dist\Die_Shift_Analyze_%DSA_VER%.exe', build_bat)
        self.assertIn(r'dist\RealDataAnalyse_%DSA_VER%.exe', build_bat)

        lm_bat = (ROOT / 'LicenseManager_BUILD.bat').read_text(encoding='ascii')
        self.assertIn('""%DSA_PYTHON%" -m die_shift_studio.dependencies --version 2>nul"', lm_bat)
        self.assertIn(r'dist_admin\LicenseManager_%DSA_VER%.exe', lm_bat)

        dsa_run = (ROOT / 'DieShiftAnalyze_RUN.bat').read_text(encoding='ascii')
        self.assertIn('Die_Shift_Analyze_V*.exe', dsa_run)
        self.assertIn('"%DSA_STEM:~0,19%"=="Die_Shift_Analyze_V"', dsa_run)
        self.assertIn('eol=: delims=0123456789', dsa_run)
        self.assertEqual(len('Die_Shift_Analyze_V'), 19)

        rda_run = (ROOT / 'RealDataAnalyze_RUN.bat').read_text(encoding='ascii')
        self.assertIn('RealDataAnalyse_V*.exe', rda_run)
        self.assertIn('"%RDA_STEM:~0,17%"=="RealDataAnalyse_V"', rda_run)
        self.assertIn('eol=: delims=0123456789', rda_run)
        self.assertEqual(len('RealDataAnalyse_V'), 17)

    def test_transport_resolve_app_versioned_numeric_ranking_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Numeric sorting: V150 must beat V99 (lexicographically 'V99' > 'V150'!)
            (root / 'Die_Shift_Analyze_V99.exe').write_bytes(b'MZ')
            (root / 'Die_Shift_Analyze_V150.exe').write_bytes(b'MZ')
            (root / 'Die_Shift_Analyze_V999_bak.exe').write_bytes(b'MZ')  # invalid suffix -> ignored
            (root / 'Die_Shift_Analyze_V.exe').write_bytes(b'MZ')         # missing digits -> ignored
            (root / 'Die_Shift_Analyze.exe').write_bytes(b'MZ')
            (root / 'main.py').write_text('# stub\n', encoding='utf-8')

            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True), \
                 patch('RealDataAnalyse.transport._current_version_number', return_value=148):
                # Current version 148 absent -> highest valid numeric version (150) wins over 99 & legacy
                self.assertEqual(resolve_app(BACKEND_DIE_SHIFT, root).name, 'Die_Shift_Analyze_V150.exe')

            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True), \
                 patch('RealDataAnalyse.transport._current_version_number', return_value=99):
                # Exact current version (99) wins over mismatched version for DieShiftAnalyze
                self.assertEqual(resolve_app(BACKEND_DIE_SHIFT, root).name, 'Die_Shift_Analyze_V99.exe')

            # Unfrozen prefers main.py over EXEs
            with patch('RealDataAnalyse.transport.sys.frozen', False, create=True):
                self.assertEqual(resolve_app(BACKEND_DIE_SHIFT, root).name, 'main.py')

            # Legacy unversioned fallback when no versioned EXE exists
            legacy_dir = root / 'legacy'
            legacy_dir.mkdir()
            (legacy_dir / 'Die_Shift_Analyze.exe').write_bytes(b'MZ')
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_DIE_SHIFT, legacy_dir).name, 'Die_Shift_Analyze.exe')

            # DieWarpStudio and LayerCompensation rank purely by numeric V<N> (case-insensitive)
            warp_dir = root / 'DieWarpStudio'
            warp_dir.mkdir()
            (warp_dir / 'DieWarpStudio_v9.exe').write_bytes(b'MZ')
            (warp_dir / 'DieWarpStudio_V12.exe').write_bytes(b'MZ')
            (warp_dir / 'DieWarpStudio.exe').write_bytes(b'MZ')
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_DIE_WARP, warp_dir).name, 'DieWarpStudio_V12.exe')

            layer_dir = root / 'LayerCompensation'
            layer_dir.mkdir()
            (layer_dir / 'LayerCompensation_V3.exe').write_bytes(b'MZ')
            (layer_dir / 'LayerCompensation_V20.exe').write_bytes(b'MZ')
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_LAYER, layer_dir).name, 'LayerCompensation_V20.exe')

            # Audit P2-8: frozen app_dir pointing at checkout root must prefer dist/*.exe over root/main.py,
            # and for DieWarpStudio/LayerCompensation must not pick DieShiftAnalyze's root/main.py when subfolder exists.
            checkout = root / 'checkout'
            (checkout / 'dist').mkdir(parents=True)
            (checkout / 'main.py').write_text('# dsa\n', encoding='utf-8')
            (checkout / 'dist' / 'Die_Shift_Analyze_V150.exe').write_bytes(b'MZ')
            (checkout / 'DieWarpStudio').mkdir()
            (checkout / 'DieWarpStudio' / 'main.py').write_text('# warp\n', encoding='utf-8')
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_DIE_SHIFT, checkout).name, 'Die_Shift_Analyze_V150.exe')
                self.assertEqual(resolve_app(BACKEND_DIE_WARP, checkout), (checkout / 'DieWarpStudio' / 'main.py').resolve())

    def test_rigid_backend_engine_hashes_and_startup_config_for_versioned_exe(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dsa_exe = root / f'Die_Shift_Analyze_{__version__}.exe'
            rda_exe = root / f'RealDataAnalyse_{__version__}.exe'
            dsa_exe.write_bytes(b'MZ-DSA')
            rda_exe.write_bytes(b'MZ-RDA')

            # engine_hashes uses actual versioned executable name
            with patch.object(sys, 'frozen', True, create=True), \
                 patch.object(sys, 'executable', str(rda_exe)):
                hashes = engine_hashes()
                self.assertIn(rda_exe.name, hashes)
                self.assertEqual(len(hashes), 1)

            # Versioned startup config overrides unversioned & shared startup config
            (root / 'startup_config.json').write_text('{"auto_open": false}', encoding='utf-8')
            (root / 'Die_Shift_Analyze.startup.json').write_text('{"auto_open": false}', encoding='utf-8')
            ver_cfg = root / f'Die_Shift_Analyze_{__version__}.startup.json'
            ver_cfg.write_text('{"auto_open": false}', encoding='utf-8')
            with patch.object(sys, 'frozen', True, create=True), \
                 patch.object(sys, 'executable', str(dsa_exe)):
                found_dsa = find_startup_config('die_shift', base_dir=root)
                self.assertEqual(found_dsa.name, ver_cfg.name)
                # Cross-app safety: Die_Shift_Analyze_V150.startup.json must NOT be chosen for real_data!
                found_rda = find_startup_config('real_data', base_dir=root)
                self.assertEqual(found_rda.name, 'startup_config.json')

            # Remove versioned file -> falls back cleanly to unversioned Die_Shift_Analyze.startup.json
            ver_cfg.unlink()
            with patch.object(sys, 'frozen', True, create=True), \
                 patch.object(sys, 'executable', str(dsa_exe)):
                found_dsa2 = find_startup_config('die_shift', base_dir=root)
                self.assertEqual(found_dsa2.name, 'Die_Shift_Analyze.startup.json')
                cfg = load_startup_config('die_shift', base_dir=root)
                self.assertFalse(cfg.enabled)

            # RealDataAnalyse versioned startup config works too
            rda_ver_cfg = root / f'RealDataAnalyse_{__version__}.startup.json'
            rda_ver_cfg.write_text('{"auto_open": false}', encoding='utf-8')
            with patch.object(sys, 'frozen', True, create=True), \
                 patch.object(sys, 'executable', str(rda_exe)):
                self.assertEqual(find_startup_config('real_data', base_dir=root).name, rda_ver_cfg.name)


class V150SeamlessPanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def _axes_rgba(self, win):
        renderer = win.canvas.get_renderer()
        buf = np.asarray(renderer.buffer_rgba())
        h, w_px = buf.shape[:2]
        x0 = max(0, int(math.floor(win.ax.bbox.x0)))
        x1 = min(w_px, int(math.ceil(win.ax.bbox.x1)))
        y0 = max(0, int(math.floor(win.ax.bbox.y0)))
        y1 = min(h, int(math.ceil(win.ax.bbox.y1)))
        return buf[h - y1:h - y0, x0:x1].copy(), (x0, y0, x1, y1, h, w_px)

    def _non_white_fraction(self, region):
        # Background facecolor is white [255,255,255]; real copper is strongly colored (max diff > 25)
        diff = np.max(255 - region[..., :3].astype(np.int16), axis=-1)
        return float(np.mean(diff > 25))

    def test_middle_pan_never_exposes_blank_edges_within_and_beyond_view_bounds(self):
        with tempfile.TemporaryDirectory() as td:
            gds = _make_tiled_board_gds(Path(td) / 'tiled.gds')
            win = MainWindow(jobs_dir=Path(td) / 'jobs')
            try:
                with patch.object(W.QMessageBox, 'warning', side_effect=AssertionError('unexpected modal warning')), \
                     patch.object(win.reconstruction_yield, 'refresh', lambda *a, **kw: None):
                    win.resize(900, 650)
                    win.load_gds(str(gds))
                    _wait_idle(self.app, win)
                    for k, role in [('1/0', '封装边框'), ('2/0', '芯片边框'), ('5/0', '固定RDL')]:
                        box = win.role_boxes[k]
                        box.setCurrentIndex(box.findText(role))
                    _wait_idle(self.app, win)

                    # Zoom tightly into center [-150, 150] x [-100, 100] so offscreen copper fills all 4 sides
                    win.ax.set_xlim(-150.0, 150.0)
                    win.ax.set_ylim(-100.0, 100.0)
                    win.viewport_changed(force=True)
                    self.app.processEvents()

                    vb0 = win.view_bounds
                    self.assertIsNotNone(vb0)
                    bw = win.ax.bbox.width
                    bh = win.ax.bbox.height
                    cx_px = 0.5 * (win.ax.bbox.x0 + win.ax.bbox.x1)
                    cy_px = 0.5 * (win.ax.bbox.y0 + win.ax.bbox.y1)

                    # Add an unclipped Annotation to confirm live pan does NOT bleed into figure margin
                    ann = win.ax.annotate(
                        'EDGE_CALLOUT', xy=(-140.0, 90.0), textcoords='offset points', xytext=(0, 0),
                        bbox=dict(boxstyle='square,pad=0.2', facecolor='#ff0000'),
                        arrowprops=dict(arrowstyle='->', lw=1.0), annotation_clip=False,
                    )
                    orig_ann_clip = (ann.get_clip_on(), ann.get_clip_box())
                    win.canvas.draw()
                    full_before = np.asarray(win.canvas.get_renderer().buffer_rgba()).copy()
                    margin_top_before = full_before[:max(4, int(full_before.shape[0] - math.ceil(win.ax.bbox.y1)) - 2), :].copy()

                    # 1) Drag +25% right & -20% down (stays inside preloaded +/-35% view_bounds).
                    # With dy1 < 0, ylim shifts UP so newly revealed geometry enters at the TOP of ax_img (rows 2..abs(dy1)-2).
                    dx1 = int(round(bw * 0.25))
                    dy1 = -int(round(bh * 0.20))
                    win.canvas.callbacks.process(
                        'button_press_event',
                        MouseEvent('button_press_event', win.canvas, cx_px, cy_px, button=MouseButton.MIDDLE),
                    )
                    win.canvas.callbacks.process(
                        'motion_notify_event',
                        MouseEvent('motion_notify_event', win.canvas, cx_px + dx1, cy_px + dy1, button=MouseButton.MIDDLE),
                    )
                    self.assertTrue(win.navigation._pan_dirty)
                    self.assertEqual(win.view_bounds, vb0)  # stayed within preloaded bounds (fast vector path)

                    ax_img, _ = self._axes_rgba(win)
                    left_strip = ax_img[:, 2:max(4, dx1 - 2)]
                    top_strip = ax_img[2:max(4, abs(dy1) - 2), :]
                    self.assertGreater(
                        self._non_white_fraction(left_strip), 0.15,
                        'Left newly revealed pan edge was blank/unloaded!',
                    )
                    self.assertGreater(
                        self._non_white_fraction(top_strip), 0.15,
                        'Top newly revealed pan edge was blank/unloaded!',
                    )

                    # 1b) Drag UP (dy_up > 0): ylim shifts DOWN, newly revealed copper enters at the BOTTOM,
                    # AND unclipped Annotation at y=90 is pushed ABOVE ax.bbox.y1 -> must NOT bleed into top figure margin!
                    dy_up = int(round(bh * 0.22))
                    win.canvas.callbacks.process(
                        'motion_notify_event',
                        MouseEvent('motion_notify_event', win.canvas, cx_px + dx1, cy_px + dy_up, button=MouseButton.MIDDLE),
                    )
                    ax_img_up, _ = self._axes_rgba(win)
                    bottom_strip = ax_img_up[max(4, ax_img_up.shape[0] - dy_up + 2):ax_img_up.shape[0] - 2, :]
                    self.assertGreater(
                        self._non_white_fraction(bottom_strip), 0.15,
                        'Bottom newly revealed pan edge was blank/unloaded!',
                    )

                    # Figure margin above axes must stay completely unpolluted by unclipped Annotation pushed past y1
                    full_mid = np.asarray(win.canvas.get_renderer().buffer_rgba())
                    margin_top_mid = full_mid[:margin_top_before.shape[0], :]
                    np.testing.assert_array_equal(margin_top_mid, margin_top_before)
                    # Original annotation clip state must be faithfully restored
                    self.assertEqual((ann.get_clip_on(), ann.get_clip_box()), orig_ann_clip)

                    # 2) Continue dragging > 110% of viewport width WITHOUT releasing (crosses view_bounds!)
                    dx2 = int(round(bw * 1.15))
                    win.canvas.callbacks.process(
                        'motion_notify_event',
                        MouseEvent('motion_notify_event', win.canvas, cx_px + dx2, cy_px + dy1, button=MouseButton.MIDDLE),
                    )
                    # view_bounds MUST have expanded seamlessly ahead of the viewport
                    self.assertNotEqual(win.view_bounds, vb0)
                    xl_far = win.ax.get_xlim()
                    self.assertLessEqual(win.view_bounds[0], min(xl_far))
                    self.assertGreaterEqual(win.view_bounds[2], max(xl_far))

                    ax_img_far, _ = self._axes_rgba(win)
                    far_left_strip = ax_img_far[:, 2:max(6, int(ax_img_far.shape[1] * 0.25))]
                    self.assertGreater(
                        self._non_white_fraction(far_left_strip), 0.15,
                        'Long continuous pan beyond initial view_bounds exposed blank margin!',
                    )

                    # 3) Release commits cleanly and preserves exact panned limits
                    win.canvas.callbacks.process(
                        'button_release_event',
                        MouseEvent('button_release_event', win.canvas, cx_px + dx2, cy_px + dy1, button=MouseButton.MIDDLE),
                    )
                    self.assertIsNone(win.navigation.drag)
                    self.assertFalse(win.navigation._pan_dirty)
                    np.testing.assert_allclose(win.ax.get_xlim(), xl_far, rtol=1e-6, atol=1e-6)

                    # 4) Middle-click with zero movement must NOT trigger a redundant commit redraw
                    with patch.object(win, 'viewport_changed', side_effect=AssertionError('zero-move click redrew')):
                        win.canvas.callbacks.process(
                            'button_press_event',
                            MouseEvent('button_press_event', win.canvas, cx_px, cy_px, button=MouseButton.MIDDLE),
                        )
                        win.canvas.callbacks.process(
                            'button_release_event',
                            MouseEvent('button_release_event', win.canvas, cx_px, cy_px, button=MouseButton.MIDDLE),
                        )
                    ann.remove()
            finally:
                close_window(self.app, win)

    def test_settle_pan_commits_and_reanchors_without_jump_and_minimal_stub_compat(self):
        # Minimal Navigation.__new__ compatibility (test_v107_runtime pattern)
        nav = Navigation.__new__(Navigation)
        nav.zoom = nav.rubber = nav.background = None
        nav.drag = object()
        nav.canvas = SimpleNamespace(toolbar=None)
        nav.release(SimpleNamespace(name='figure_leave_event'))
        self.assertIsNone(nav.drag)

        # Standalone FigureCanvasAgg settle + re-anchor check
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        fig = Figure(figsize=(5, 4), dpi=100)
        canvas = FigureCanvasAgg(fig)
        ax = fig.add_subplot(111)
        ax.grid(alpha=0.12)
        ax.set_xlim(0, 100); ax.set_ylim(0, 100)
        canvas.draw()
        # Navigation expects QTimer(canvas) -> test settle helper directly on MainWindow-like stub or live MainWindow
        with tempfile.TemporaryDirectory() as td:
            win = MainWindow(jobs_dir=Path(td) / 'jobs')
            try:
                win.ax.set_xlim(0.0, 100.0); win.ax.set_ylim(0.0, 100.0)
                win.canvas.draw()
                p0 = np.asarray(win.ax.transData.transform((50.0, 50.0)))
                win.canvas.callbacks.process('button_press_event', MouseEvent('button_press_event', win.canvas, p0[0], p0[1], button=MouseButton.MIDDLE))
                win.canvas.callbacks.process('motion_notify_event', MouseEvent('motion_notify_event', win.canvas, p0[0] + 30.0, p0[1], button=MouseButton.MIDDLE))
                xl_mid = win.ax.get_xlim()
                win.navigation._settle_pan()
                self.assertFalse(win.navigation._pan_dirty)
                # Continuing drag from same pixel after settle must produce zero jump
                win.canvas.callbacks.process('motion_notify_event', MouseEvent('motion_notify_event', win.canvas, p0[0] + 30.0, p0[1], button=MouseButton.MIDDLE))
                np.testing.assert_allclose(win.ax.get_xlim(), xl_mid, rtol=1e-6, atol=1e-6)
                win.canvas.callbacks.process('button_release_event', MouseEvent('button_release_event', win.canvas, p0[0] + 30.0, p0[1], button=MouseButton.MIDDLE))

                # Audit P1-5: panning on empty canvas (data=None) must still refresh ticks via draw_idle on release
                with patch.object(win.canvas, 'draw_idle') as spy_draw_idle:
                    win.canvas.callbacks.process('button_press_event', MouseEvent('button_press_event', win.canvas, p0[0], p0[1], button=MouseButton.MIDDLE))
                    win.canvas.callbacks.process('motion_notify_event', MouseEvent('motion_notify_event', win.canvas, p0[0] + 20.0, p0[1], button=MouseButton.MIDDLE))
                    win.canvas.callbacks.process('button_release_event', MouseEvent('button_release_event', win.canvas, p0[0] + 20.0, p0[1], button=MouseButton.MIDDLE))
                    self.assertGreaterEqual(spy_draw_idle.call_count, 1)

                # Audit P0-1: degenerate axes on press and exception in _commit_pan on cancel never leak _ui_active
                from die_shift_studio import resources
                with patch.object(win.ax.transData, 'inverted', side_effect=np.linalg.LinAlgError('Singular matrix')):
                    win.canvas.callbacks.process('button_press_event', MouseEvent('button_press_event', win.canvas, p0[0], p0[1], button=MouseButton.MIDDLE))
                self.assertIsNone(win.navigation.drag)
                self.assertFalse(resources._ui_active.is_set())

                win.canvas.callbacks.process('button_press_event', MouseEvent('button_press_event', win.canvas, p0[0], p0[1], button=MouseButton.MIDDLE))
                win.canvas.callbacks.process('motion_notify_event', MouseEvent('motion_notify_event', win.canvas, p0[0] + 15.0, p0[1], button=MouseButton.MIDDLE))
                with patch.object(win.navigation, '_commit_pan', side_effect=RuntimeError('boom')):
                    with self.assertRaises(RuntimeError):
                        win.navigation.cancel()
                self.assertIsNone(win.navigation.drag)
                self.assertFalse(win.navigation._pan_dirty)
                self.assertFalse(resources._ui_active.is_set())

                # Audit P1-2 & P1-6: CutDrag.move & WidthOverlay.hover no-op during pan; _on_resize avoids sync commit
                win.canvas.callbacks.process('button_press_event', MouseEvent('button_press_event', win.canvas, p0[0], p0[1], button=MouseButton.MIDDLE))
                with patch.object(win.reconstruction_overlay, 'clear_hover', side_effect=AssertionError('CutDrag.move ran during pan')), \
                     patch.object(win, 'viewport_changed', side_effect=AssertionError('sync commit during resize')):
                    win.canvas.callbacks.process('motion_notify_event', MouseEvent('motion_notify_event', win.canvas, p0[0] + 10.0, p0[1], button=MouseButton.MIDDLE))
                    win.navigation._on_resize()
                self.assertIsNone(win.navigation.drag)
                self.assertFalse(resources._ui_active.is_set())
            finally:
                close_window(self.app, win)


if __name__ == '__main__':
    unittest.main()
