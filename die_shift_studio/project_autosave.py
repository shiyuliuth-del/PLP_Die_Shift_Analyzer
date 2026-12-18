"""Save edits to the named engineering project after the current gesture and on close."""
import json
from pathlib import Path
from time import monotonic

from .qt_compat import QtCore
from .session_cache import logical_fingerprint


class ProjectAutosave:
    def __init__(self, window):
        self.window = window
        self.timer = QtCore.QTimer(window)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.check)
        self.path = None
        self.baseline = None
        self.last_save = monotonic()
        self.pending = 0
        self.deadline = None
        self.manual_save = False

    def reset(self):
        self.timer.stop()
        self.path = self.baseline = self.deadline = None
        self.pending = 0

    def saved(self, path, settings=None):
        if not path:
            self.reset()
            return
        self.path = Path(path).resolve()
        self.pending = 0
        self.deadline = None
        self.last_save = monotonic()
        self.baseline = logical_fingerprint(settings if settings is not None else self.window.project_settings())
        self.schedule()

    def active_path(self):
        w = self.window
        if self.path is None or w.project_path != self.path or w.data is None:
            return None
        if w.job_combo.currentIndex() <= 0 or w.job_combo.currentData() != str(self.path):
            return None
        return self.path

    def schedule(self, retry=None):
        settings = self.window.view_settings
        if self.path is None or not settings.autosave_enabled:
            self.timer.stop()
            return
        due = self.last_save + settings.autosave_interval_minutes * 60
        if self.deadline is not None:
            due = min(due, self.deadline)
        self.timer.start(max(100, round((due - monotonic()) * 1000)) if retry is None else retry)

    def changed(self, *, major=False):
        if not self.window.view_settings.autosave_enabled or self.active_path() is None:
            return
        self.pending += 1
        if major or self.pending >= 3:
            self.deadline = monotonic() + 2
        self.schedule()

    def _close_path(self):
        w = self.window
        if w.project_path is None or w.data is None:
            return None
        try:
            path = Path(w.project_path).resolve()
        except OSError:
            return None
        if self.path is not None and self.path != path:
            return None
        return path

    def save_on_close(self):
        """Auto-save an open, unsaved project once when closing Die Shift Analyze."""
        self.timer.stop()
        w = self.window
        if getattr(w, '_close_autosaved', False) or getattr(w, '_close_skip_autosave', False):
            return False
        if (self.manual_save or w.loading or w.remote_locked
                or getattr(w, 'requested_measured', False)):
            return False
        path = self._close_path()
        if path is None:
            return False
        try:
            if not path.is_file():
                return False
            from .qt_compat import QtWidgets as W
            app = W.QApplication.instance()
            focused = app.focusWidget() if app is not None else None
            if isinstance(focused, W.QAbstractSpinBox):
                focused.interpretText()
            settings = w.project_settings()
            settings_changed = (self.baseline is None or logical_fingerprint(settings) != self.baseline)
            has_staged = bool(
                getattr(w, '_staged_node_edits', None) is not None
                or getattr(w, '_staged_restored_edits', None) is not None
            )
            results_ready = (
                w.result is not None
                and not w.dirty
                and not getattr(w, 'reconstruction_pending', False)
                and not getattr(w, '_close_results_incomplete', False)
                and not w._tasks
                and not w.preview_pending
                and not w.motion_pending
                and not any(
                    getattr(c, 'worker', None) is not None or c.pending is not None or c.timer.isActive()
                    for c in (w.width_yield, w.reconstruction_yield)
                )
                and w.view_settings.save_project_results
            )
            results_unsaved = False
            if results_ready:
                from .project_results import identity
                try:
                    raw_disk = json.loads(path.read_text(encoding='utf-8-sig'))
                    old_saved = raw_disk.get('saved_results') if isinstance(raw_disk, dict) else None
                except (OSError, UnicodeError, ValueError, TypeError, AttributeError):
                    old_saved = None
                sidecar_ok = (
                    isinstance(old_saved, dict)
                    and old_saved.get('identity') == identity(w)
                    and bool(old_saved.get('path'))
                    and (path.parent / old_saved['path']).is_file()
                )
                results_unsaved = not sidecar_ok
            if not (settings_changed or has_staged or results_unsaved):
                return False
            w._close_autosaved = True
            self.manual_save = True
            try:
                w.write_project(path, autosave=not results_unsaved, settings=settings)
                w.log_bus.emit(f'关闭时已自动保存工程：{path.stem}')
            finally:
                self.manual_save = False
            return True
        except Exception as exc:
            w.log_bus.emit(f'关闭时自动保存工程失败：{exc}', 'WARNING')
            return False

    def check(self):
        w = self.window
        path = self.active_path()
        if path is None or w._closing or not w.view_settings.autosave_enabled:
            return
        if (self.manual_save or w.loading or w.remote_locked or getattr(w, 'requested_measured', False)
                or w.worker is not None or w.cut_drag.state is not None or w._reconstruction_edit is not None
                or w.mouse_die.drag is not None):
            self.schedule(retry=1500)
            return
        try:
            if not path.is_file():
                self.reset()
                return
            settings = w.project_settings()
            if logical_fingerprint(settings) == self.baseline:
                self.saved(path, settings)
                return
            w.write_project(path, autosave=True, settings=settings)
            w.log_bus.emit(f'已自动保存工程：{path.stem}')
        except (OSError, ValueError, TypeError) as exc:
            w.log_bus.emit(f'自动保存工程失败：{exc}', 'WARNING')
            self.schedule(retry=30000)
