"""Open shipped engineering projects and check both yield callbacks on the Qt canvas."""
import os
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from die_shift_studio.gui import MainWindow, W
from die_shift_studio.reconstruction_workers import enable_spawn
from qt_shutdown import close_window
from RealDataAnalyse.projects import CASE_INPUTS


def run_case(app, name):
    source = ROOT / 'Jobs' / name
    with TemporaryDirectory(prefix='dsa-preview-') as temporary:
        jobs = Path(temporary) / 'Jobs'
        project = jobs / name
        project.mkdir(parents=True)
        for filename in CASE_INPUTS[name]:
            if filename.endswith(('.gds', '.dshift.json')) and '/' not in filename:
                shutil.copy2(source / filename, project / filename)
        job, = project.glob('*.dshift.json')
        window = MainWindow(jobs_dir=jobs)
        errors = []
        window.error = lambda message: errors.append(str(message))
        window.resize(1200, 800)
        started = time.monotonic()
        try:
            window.show()
            window.load_project(job)
            display = window.reconstruction_yield
            progress_seen = set()
            deadline = started + 600
            while time.monotonic() < deadline:
                app.processEvents()
                log = window.log_bus.text()
                progress_seen.update(map(int,re.findall(r'计算中 \[(\d+)/10\]',window.width_yield.label.extra_text)))
                assert not errors, (name, errors)
                assert '未处理异常' not in log, (name, log[-4000:])
                if display.bank is not None and display.worker is None and not window.preview_workers:
                    break
                time.sleep(.01)
            else:
                raise AssertionError((name, window.log_bus.text()[-5000:]))
            assert window.project_path == job.resolve()
            assert window.reconstruction_toggle.isChecked()
            assert window.current_frame['reconstruction']['pieces']
            assert window.reconstruction_overlay.zone_views
            assert any(artist.get_visible() for artist in window.reconstruction_overlay.artists.values())
            assert window.reconstruction_overlay.stamp is not None
            assert display.evidence and display.evidence['complete']
            assert display.bank['method'] == 'continuous'
            assert any(0 < number <= 10 for number in progress_seen), progress_seen
            print(f'SHIPPED_YIELD_REDRAW_PASS {name} {time.monotonic()-started:.2f}s', flush=True)
        finally:
            close_window(app, window)


if __name__ == '__main__':
    enable_spawn()
    application = W.QApplication([])
    for name in sys.argv[1:] or CASE_INPUTS:
        run_case(application, name)
