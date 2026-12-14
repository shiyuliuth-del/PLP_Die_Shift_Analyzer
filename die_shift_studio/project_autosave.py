"""Save edits to the named engineering project after the current gesture."""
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
