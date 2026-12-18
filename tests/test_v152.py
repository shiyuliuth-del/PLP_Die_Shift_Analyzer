"""V152 tests: synchronous linked auto-close across ALL 3 backends (DieShiftAnalyze, DieWarpStudio, LayerCompensation)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import psutil

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from RealDataAnalyse.transport import (
    BACKEND_DIE_SHIFT,
    BACKEND_DIE_WARP,
    BACKEND_LAYER,
    Transport,
    _orphaned_linked_backend_root,
    adopt_linked_backend,
    has_linked_backends,
    linked_backend_names,
    register_linked_backend,
    resolve_app,
    shutdown_linked_backends,
    unregister_linked_backend,
)


def _backend_server_script(backend_name, mode, endpoint_path, ready_file, *, busy=False):
    return f"""
import json, os, sys, time, subprocess
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from die_shift_studio.local_ipc import Server

backend_name = {backend_name!r}
mode = {mode!r}
busy = {busy!r}
endpoint = Path({str(endpoint_path)!r})
ready_file = Path({str(ready_file)!r})

grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])

if mode == 'no_ipc':
    ready_file.write_text(json.dumps({{'pid': os.getpid(), 'grand_pid': grand.pid}}), encoding='utf8')
    time.sleep(60)
    sys.exit(0)

stop_flag = [False]
srv_box = [None]
def dispatch(request, event, reply):
    cmd = request.get('command')
    inst_id = srv_box[0].instance_id if srv_box[0] is not None else 'inst-1'
    if cmd == 'info':
        reply.update(status='completed', result={{
            'backend': backend_name,
            'instance_id': inst_id,
            'ready': True,
            'project': '',
            'batch': 'active-batch' if busy else None,
            'running': ['task-1'] if busy else [],
        }})
    elif cmd == 'app.shutdown':
        stop_flag[0] = True
        reply.update(status='completed', result={{'shutdown_requested': True}})
    else:
        reply.update(status='completed', result={{}})
    event.set()

srv = Server(endpoint, dispatch)
srv_box[0] = srv
ready_file.write_text(json.dumps({{'pid': os.getpid(), 'grand_pid': grand.pid, 'instance_id': srv.instance_id}}), encoding='utf8')
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    if stop_flag[0]:
        if mode == 'graceful':
            grand.terminate()
            grand.wait(timeout=3)
            srv.close()
            sys.exit(0)
        elif mode == 'orphan_grandchild':
            srv.close()
            os._exit(0)
        elif mode == 'stubborn':
            stop_flag[0] = False
    time.sleep(0.05)
grand.terminate()
srv.close()
"""


def _wait_ready_json(path, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding='utf8'))
            except (OSError, ValueError):
                pass
        time.sleep(0.05)
    raise TimeoutError(f'ready file not created: {path}')


def _alive(pid):
    try:
        p = psutil.Process(int(pid))
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


class V152AllLinkedBackendsShutdownTests(unittest.TestCase):
    def tearDown(self):
        shutdown_linked_backends(graceful_timeout=0.5, force_timeout=1.0)

    def _spawn_backend(self, root, backend, mode, ep_name=None, *, busy=False, register=True, extra_args=()):
        ep = root / (ep_name or f'endpoint-project-{backend}-{mode}.json')
        ready = root / f'ready-{backend}-{mode}-{os.urandom(3).hex()}.json'
        cmd = [sys.executable, '-c', _backend_server_script(backend, mode, ep, ready, busy=busy), *extra_args]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        info = _wait_ready_json(ready)
        t = Transport(ep, backend=backend)
        if register:
            t.process = proc
            inst_id = info.get('instance_id')
            if mode != 'no_ipc':
                t.descriptor = json.loads(ep.read_text(encoding='utf8'))
                t.expected_instance = inst_id
            register_linked_backend(t, launched=True, info={'instance_id': inst_id} if inst_id else None)
        return t, proc, info['pid'], info['grand_pid'], ep, info.get('instance_id')

    def test_dieshiftanalyze_and_layercompensation_graceful_shutdown_zero_residuals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for backend in (BACKEND_DIE_SHIFT, BACKEND_LAYER):
                t, proc, pid, gpid, ep, _ = self._spawn_backend(root, backend, 'graceful')
                self.assertTrue(_alive(pid) and _alive(gpid))
                self.assertEqual(linked_backend_names(), [backend])
                summary = shutdown_linked_backends(graceful_timeout=5.0, force_timeout=2.0)
                self.assertEqual(summary['total'], 1)
                self.assertEqual(summary['graceful'], 1)
                self.assertEqual(summary['forced'], 0)
                self.assertEqual(summary['remaining'], 0)
                self.assertFalse(_alive(pid))
                self.assertFalse(_alive(gpid))
                self.assertIsNotNone(proc.poll())
                self.assertFalse(ep.exists())

    def test_dieshiftanalyze_and_layercompensation_stubborn_and_orphan_force_cleaned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, p1, pid1, gpid1, _, _ = self._spawn_backend(root, BACKEND_DIE_SHIFT, 'stubborn')
            _, p2, pid2, gpid2, _, _ = self._spawn_backend(root, BACKEND_LAYER, 'orphan_grandchild')
            self.assertEqual(linked_backend_names(), [BACKEND_DIE_SHIFT, BACKEND_LAYER])
            summary = shutdown_linked_backends(graceful_timeout=0.6, force_timeout=2.0)
            self.assertEqual(summary['total'], 2)
            self.assertEqual(summary['forced'], 2)
            self.assertEqual(summary['remaining'], 0)
            for pid in (pid1, gpid1, pid2, gpid2):
                self.assertFalse(_alive(pid), f'Residual process survived: {pid}')

    def test_gui_close_event_closes_all_three_backends_synchronously(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window

        app = W.QApplication.instance() or W.QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spawned = []
            for backend in (BACKEND_DIE_SHIFT, BACKEND_DIE_WARP, BACKEND_LAYER):
                spawned.append(self._spawn_backend(root, backend, 'graceful'))
            self.assertEqual(linked_backend_names(), [BACKEND_DIE_SHIFT, BACKEND_DIE_WARP, BACKEND_LAYER])
            w = Window()
            w.close()
            app.processEvents()
            self.assertTrue(getattr(w, '_closed', False))
            self.assertFalse(has_linked_backends())
            for _, proc, pid, gpid, ep, _ in spawned:
                self.assertFalse(_alive(pid))
                self.assertFalse(_alive(gpid))
                self.assertIsNotNone(proc.poll())
                self.assertFalse(ep.exists())

    def test_manual_external_backends_never_adopted_and_busy_adopted_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Manually opened DieShiftAnalyze / LayerCompensation (default endpoint.json, no --measured-output)
            for backend in (BACKEND_DIE_SHIFT, BACKEND_LAYER):
                t, proc, pid, gpid, ep, inst_id = self._spawn_backend(
                    root, backend, 'graceful', ep_name='endpoint.json', register=False,
                )
                try:
                    t.descriptor = json.loads(ep.read_text(encoding='utf8'))
                    self.assertFalse(adopt_linked_backend(t, {'instance_id': inst_id}))
                    self.assertFalse(has_linked_backends())
                finally:
                    from die_shift_studio.worker_health import terminate_process_tree
                    terminate_process_tree(proc.pid)
                    proc.wait(timeout=3)

            # 2. Dedicated --measured-output DieShiftAnalyze launched by us -> adopted, but busy adopted is skipped
            ep_busy = root / 'endpoint-project-busy.json'
            t_b, proc_b, pid_b, gpid_b, _, inst_b = self._spawn_backend(
                root, BACKEND_DIE_SHIFT, 'graceful', ep_name=ep_busy.name, busy=True, register=False,
                extra_args=('--measured-output', '--ipc-endpoint', str(ep_busy)),
            )
            try:
                t_b.descriptor = json.loads(ep_busy.read_text(encoding='utf8'))
                self.assertTrue(adopt_linked_backend(t_b, {'instance_id': inst_b}))
                self.assertTrue(has_linked_backends())
                summary = shutdown_linked_backends(graceful_timeout=1.0, force_timeout=1.0)
                self.assertEqual(summary['skipped'], 1)
                self.assertTrue(_alive(pid_b), 'Busy adopted backend must NOT be force-killed!')
            finally:
                from die_shift_studio.worker_health import terminate_process_tree
                terminate_process_tree(proc_b.pid)
                proc_b.wait(timeout=3)

    def test_source_python_parent_realdataanalyse_not_mistaken_for_bootloader(self):
        # Verify _orphaned_linked_backend_root does NOT climb through a live python3 RealDataAnalyse parent!
        with tempfile.TemporaryDirectory() as tmp:
            ep = Path(tmp) / 'endpoint-project-src.json'

            class FakeProc:
                def __init__(self, pid, name, cmdline, exe, parent=None):
                    self.pid = pid
                    self._name = name
                    self._cmdline = cmdline
                    self._exe = exe
                    self._parent = parent

                def is_running(self): return True
                def status(self): return 'running'
                def name(self): return self._name
                def cmdline(self): return self._cmdline
                def exe(self): return self._exe
                def parent(self): return self._parent
                def create_time(self): return 12345.0

            rda_parent = FakeProc(
                999001, 'python3', ['python3', '/repo/RealDataAnalyse/main.py'], '/usr/bin/python3',
                parent=FakeProc(1, 'systemd', ['/sbin/init'], '/sbin/init'),
            )
            child = FakeProc(
                999002, 'python3', ['python3', '/repo/main.py', '--measured-output', '--ipc-endpoint', str(ep)],
                '/usr/bin/python3', parent=rda_parent,
            )
            with patch('psutil.Process', return_value=child):
                self.assertIsNone(_orphaned_linked_backend_root(ep, 999002))

    def test_unregister_works_for_all_backends(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for backend in (BACKEND_DIE_SHIFT, BACKEND_DIE_WARP, BACKEND_LAYER):
                t, proc, pid, gpid, _, _ = self._spawn_backend(root, backend, 'graceful')
                try:
                    self.assertTrue(has_linked_backends())
                    unregister_linked_backend(t)
                    self.assertFalse(has_linked_backends())
                finally:
                    from die_shift_studio.worker_health import terminate_process_tree
                    terminate_process_tree(proc.pid)
                    proc.wait(timeout=3)

    def test_layer_compensation_service_resolution_and_dieshiftmethod_alias(self):
        from RealDataAnalyse.gui import _match_backend_name
        self.assertEqual(_match_backend_name('DieShiftMethod'), BACKEND_LAYER)
        self.assertEqual(_match_backend_name('DieShiftMethod2'), BACKEND_LAYER)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            re_dir = root / 'RE_gds_analysis'
            re_dir.mkdir()
            (re_dir / 'main.py').write_text('# gui\n', encoding='utf-8')
            # Fallback to main.py when only main.py exists
            with patch('RealDataAnalyse.transport.sys.frozen', False, create=True):
                self.assertEqual(resolve_app(BACKEND_LAYER, re_dir).name, 'main.py')
            # Prefer layer_compensation_service.py over main.py when present
            (re_dir / 'layer_compensation_service.py').write_text('# ipc service\n', encoding='utf-8')
            with patch('RealDataAnalyse.transport.sys.frozen', False, create=True):
                self.assertEqual(resolve_app(BACKEND_LAYER, re_dir).name, 'layer_compensation_service.py')
            with patch('RealDataAnalyse.transport.sys.frozen', True, create=True):
                self.assertEqual(resolve_app(BACKEND_LAYER, re_dir).name, 'layer_compensation_service.py')
                # Frozen mode still prefers LayerCompensation_V*.exe when present
                (re_dir / 'LayerCompensation_V5.exe').write_bytes(b'MZ')
                self.assertEqual(resolve_app(BACKEND_LAYER, re_dir).name, 'LayerCompensation_V5.exe')


if __name__ == '__main__':
    unittest.main()
