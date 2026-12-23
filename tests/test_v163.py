"""V163 regression tests: DieWarpStudio IPC warm-up timeout, stale cancel recovery, and safe RemoteError handling."""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest

import gdstk

from die_shift_studio.local_ipc import Server
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger
from RealDataAnalyse.transport import BACKEND_DIE_WARP, RemoteError, Transport


def _make_minimal_oas(path: Path, cell_name: str = 'Package_0001', layer: int = 1):
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    top = lib.new_cell('TopCell')
    pkg = lib.new_cell(cell_name)
    pkg.add(gdstk.rectangle((0.0, 0.0), (50.0, 50.0), layer=layer, datatype=0))
    top.add(gdstk.Reference(pkg, origin=(0.0, 0.0)))
    lib.write_oas(path)


def _seed_diewarp_ledger(db_path: Path, project: Path, count: int = 1):
    ledger = Ledger(db_path)
    try:
        ledger.set('schema', 1)
        ledger.set('project', str(project))
        ledger.set('die_count', 1)
        ledger.set('count', count)
        ledger.set('sources', [])
        ledger.set('profile', {})
        ledger.set('state', 'imported')
        ledger.set('nominal_geometry', {
            'board_origin_um': [0.0, 0.0],
            'board_bounds_um': [0.0, 0.0, 100.0, 100.0],
            'centers_um': [[50.0, 50.0]],
        })
        rows = []
        for seq in range(1, count + 1):
            payload = {
                'package': f'P{seq:04d}',
                'cell': f'Package_{seq:04d}',
                'position_um': [(seq - 1) * 200.0, 0.0],
                'dies': [{'die': 1, 'dx_um': 5.0, 'dy_um': -3.0, 'angle_deg': 0.01}],
            }
            rows.append((seq, payload['package'], payload['cell'], json.dumps(payload), 'pending'))
        with ledger.db:
            ledger.db.executemany(
                'insert into packages(seq,package,cell,payload,state) values(?,?,?,?,?)', rows,
            )
    finally:
        ledger.close()


class _FakeDieWarpIpcServer:
    """Real local_ipc.Server mimicking DieWarpStudio Protocol 1 behavior."""

    def __init__(self, endpoint: Path, project: Path, *, batch_begin_delay: float = 0.0,
                 stale_cancel: bool = False):
        self.project = project.resolve()
        self.batch_begin_delay = float(batch_begin_delay)
        self.cancel_event_set = bool(stale_cancel)
        self.instance_id = 'dws-fake-v163'
        self.out_dir = endpoint.parent
        self.tasks = {}
        self.batch_id = None
        self.batch_owner = ''
        self.batch_file = None
        self.batch_cells = []
        self.commands_seen = []
        self.server = Server(endpoint, self._dispatch)

    def close(self):
        self.server.close()

    def _dispatch(self, req, event, reply):
        reply.update(self._handle(req))
        event.set()

    def _handle(self, req):
        cmd = req.get('command', '')
        args = req.get('args') or {}
        req_id = req.get('id', '')
        self.commands_seen.append(cmd)
        if cmd == 'ping':
            return dict(id=req_id, status='completed', result=dict(protocol=1, backend='DieWarpStudio', ready=True))
        if cmd == 'info':
            return dict(id=req_id, status='completed', result=dict(
                backend='DieWarpStudio',
                version='V35',
                protocol=1,
                capabilities=dict(rigid_base_compensation=True),
                enabled=True,
                instance_id=self.instance_id,
                session_identity='fake-dws-ident-v163',
                ready=True,
                running=False,
                preparing_task='',
                batch=self.batch_id,
                batch_owner=self.batch_owner,
                project=str(self.project),
                source='',
                die_count=1,
                dies=[dict(die=1, center_um=[50.0, 50.0], bounds_um=[20.0, 20.0, 80.0, 80.0])],
                board_bounds_um=[0.0, 0.0, 100.0, 100.0],
                last_error='',
            ))
        if cmd == 'output.configure':
            self.out_dir = Path(args['output_directory'])
            return dict(id=req_id, status='completed', result=dict(output_directory=str(self.out_dir), workers=2))
        if cmd == 'session.prepare':
            tid = f'prep-{len(self.tasks) + 1}'
            if self.cancel_event_set:
                # Exact DieWarpStudio V35 behavior when compute.cancel left cancel_event set:
                self.tasks[tid] = dict(task_id=tid, status='cancelled', progress=0, result=None, error=None)
            else:
                self.tasks[tid] = dict(task_id=tid, status='completed', progress=100, result=dict(ready=True), error=None)
            return dict(id=req_id, status='accepted', task_id=tid)
        if cmd == 'batch.begin':
            if self.batch_begin_delay > 0:
                time.sleep(self.batch_begin_delay)
            # Exact DieWarpStudio V35 behavior: _batch_begin clears cancel_event!
            self.cancel_event_set = False
            self.batch_id = 'batch-1'
            self.batch_owner = str(args.get('client_id', ''))
            self.batch_file = self.out_dir / str(args.get('filename', 'stage.oas'))
            self.batch_cells = []
            return dict(id=req_id, status='completed', result=dict(
                batch_id=self.batch_id,
                filename=self.batch_file.name,
                create_cells=bool(args.get('create_cells', True)),
                compress_output=args.get('compress_output'),
                nominal_bypass=bool(args.get('nominal_bypass', False)),
                allow_drc_skip=bool(args.get('allow_drc_skip', False)),
                output_policy='omit_failed_regions',
                threads=2,
                workers=2,
                queue_limit=8,
                error_layer=dict(name='ERROR', layer=65535, datatype=0),
                error2_layer=dict(name='ERROR2', layer=65534, datatype=0),
                failure_layer=dict(name='FAIL', layer=65533, datatype=0),
            ))
        if cmd == 'batch.submit':
            tid = f'sub-{len(self.tasks) + 1}'
            cell = str(args['cell'])
            self.batch_cells.append(cell)
            rec = dict(
                cell=cell,
                use_nominal=False,
                skip_drc=False,
                fixed_rdl_drc_checked=True,
                drc_passed=True,
                drc_count=0,
                connection_failure_count=0,
                partial_output=False,
                omitted_region_count=0,
                error_rectangles=0,
                error2_rectangles=0,
                failed_packages=0,
                min_width_um=15.0,
                min_spacing_um=15.0,
            )
            self.tasks[tid] = dict(task_id=tid, status='completed', progress=100, result=rec, error=None)
            return dict(id=req_id, status='accepted', task_id=tid)
        if cmd == 'batch.end':
            tid = f'end-{len(self.tasks) + 1}'
            _make_minimal_oas(self.batch_file, cell_name=self.batch_cells[0] if self.batch_cells else 'Package_0001')
            rec = dict(
                path=str(self.batch_file),
                cells=len(self.batch_cells),
                create_cells=True,
                compress_output=None,
                nominal_packages=0,
                failed_packages=0,
                unique_geometry_cells=1,
                bytes=self.batch_file.stat().st_size,
                dbu_um=0.001,
                top_cell='TopCell',
                error_layer=dict(name='ERROR', layer=65535, datatype=0),
                error_rectangles=0,
                error2_layer=dict(name='ERROR2', layer=65534, datatype=0),
                error2_rectangles=0,
                error_packages=0,
            )
            self.batch_id = None
            self.batch_owner = ''
            self.tasks[tid] = dict(task_id=tid, status='completed', progress=100, result=rec, error=None)
            return dict(id=req_id, status='accepted', task_id=tid)
        if cmd == 'task.get':
            tid = str(args.get('task_id', ''))
            return dict(id=req_id, status='completed', result=dict(self.tasks[tid]))
        if cmd == 'compute.cancel':
            self.cancel_event_set = True
            self.batch_id = None
            self.batch_owner = ''
            return dict(id=req_id, status='completed', result=dict(cancelled=True))
        return dict(id=req_id, status='error', error=dict(type='ValueError', message=f'unknown {cmd}'))


class TestV163DieWarpIpcFixes(unittest.TestCase):
    def test_error_brief_and_remote_error_handle_empty_and_string_errors(self):
        # Exact DieWarpStudio response when session.prepare is cancelled by stale cancel_event:
        cancelled = RemoteError({'task_id': 't1', 'status': 'cancelled', 'progress': 0, 'result': None, 'error': None})
        self.assertEqual(Runner._error_brief(cancelled), 'RemoteError: cancelled')
        self.assertFalse(Runner._is_memory_error(cancelled))

        # Empty message dict error:
        empty_msg = RemoteError({'error': {'type': 'TimeoutError', 'message': ''}})
        self.assertEqual(Runner._error_brief(empty_msg), 'TimeoutError')

        # Whitespace-only message:
        ws_msg = RemoteError({'error': {'type': 'MemoryError', 'message': '   \n  '}})
        self.assertEqual(Runner._error_brief(ws_msg), 'MemoryError')
        self.assertTrue(Runner._is_memory_error(ws_msg))

        # String error (e.g. wait_ready raising RemoteError(dict(error=info['last_error']))):
        str_err = RemoteError({'error': 'std::bad_alloc\ndetail line'})
        self.assertEqual(Runner._error_brief(str_err), 'RemoteError: std::bad_alloc')
        self.assertTrue(Runner._is_memory_error(str_err))

        # Plain exception with empty string message:
        self.assertEqual(Runner._error_brief(TimeoutError()), 'TimeoutError')
        self.assertEqual(Runner._error_brief(RuntimeError('\n')), 'RuntimeError')

    def test_transport_per_call_timeout_responsive_stop_and_legacy_rpc_mock(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            proj = tdp / 'demo.dwarp.json'
            proj.write_text('{}', encoding='utf-8')
            ep = tdp / 'ep.json'
            srv = _FakeDieWarpIpcServer(ep, proj, batch_begin_delay=1.2)
            try:
                t = Transport(ep, timeout=0.35, backend=BACKEND_DIE_WARP)
                # Default short transport timeout (0.35s) times out against 1.2s delay:
                with self.assertRaises(TimeoutError):
                    t.request('batch.begin', {'filename': 'a.oas', 'client_id': 'c1'}, retries=0)
                # Reset server batch state after the timed-out synchronous call finishes:
                time.sleep(1.0)
                t.request('compute.cancel', retries=0)

                # Per-call timeout override (5.0s) succeeds cleanly without timing out!
                reply = t.request('batch.begin', {'filename': 'b.oas', 'client_id': 'c2'}, retries=0, timeout=5.0)
                self.assertEqual(reply['status'], 'completed')
                t.request('compute.cancel', retries=0)

                # Responsive stop during long per-call timeout aborts quickly (< 1.0s):
                srv.batch_begin_delay = 4.0
                stop = threading.Event()
                threading.Timer(0.25, stop.set).start()
                t0 = time.monotonic()
                with self.assertRaises(InterruptedError):
                    t.request('batch.begin', {'filename': 'c.oas', 'client_id': 'c3'}, stop=stop, retries=0, timeout=30.0)
                self.assertLess(time.monotonic() - t0, 1.5)

                # Legacy 3-arg monkeypatched rpc remains 100% compatible:
                t_mock = Transport(ep, timeout=5, backend=BACKEND_DIE_WARP)
                seen = []
                def legacy_rpc(cmd, args, key):
                    seen.append((cmd, args, key))
                    return {'status': 'completed', 'result': {'ok': True}}
                t_mock.rpc = legacy_rpc
                res = t_mock.request('ping', {'a': 1}, stop=threading.Event(), timeout=60.0)
                self.assertEqual(res['result'], {'ok': True})
                self.assertEqual(len(seen), 1)
            finally:
                srv.close()

    def test_runner_diewarp_slow_batch_begin_and_stale_cancel_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            proj = tdp / 'demo.dwarp.json'
            proj.write_text(json.dumps({'roles': {'1/0': '固定RDL'}}), encoding='utf-8')
            ep = tdp / 'ep.json'
            db = tdp / 'task.sqlite'
            out = tdp / 'Output' / 'demo.oas'
            out.parent.mkdir(parents=True, exist_ok=True)
            _seed_diewarp_ledger(db, proj, count=1)

            # Simulate BOTH conditions at once:
            # 1) DieWarpStudio has stale cancel_event set from an earlier compute.cancel
            # 2) batch.begin takes 1.3s while Transport's base timeout is only 0.4s (mirrors >15s vs 15s)
            srv = _FakeDieWarpIpcServer(ep, proj, batch_begin_delay=1.3, stale_cancel=True)
            try:
                t = Transport(ep, timeout=0.4, backend=BACKEND_DIE_WARP)
                msgs = []
                r = Runner(
                    db, ep, str(proj), out,
                    workers=2, retries=0, timeout=0,
                    stop=threading.Event(),
                    progress=lambda m: msgs.append(m),
                    transport=t,
                    create_cells=True,
                    compress_output=None,
                    result_options=None,
                    backend=BACKEND_DIE_WARP,
                )
                result = r.run()
                self.assertEqual(result['state'], 'completed')
                self.assertTrue(out.is_file())
                self.assertIn('session.prepare', srv.commands_seen)
                self.assertIn('batch.begin', srv.commands_seen)
                text_log = '\n'.join(m.get('text', '') if isinstance(m, dict) else str(m) for m in msgs)
                self.assertIn('跳过预热并由 batch.begin 自动复位求解器', text_log)
                self.assertIn('初始化批次与后端计算池', text_log)
            finally:
                srv.close()

    def test_live_diewarpstudio_v35_recovers_after_compute_cancel(self):
        dws_dir = Path('/home/niubi/OpenCodeJobs/DieShiftAnalyze/DieWarpStudio')
        proj = dws_dir / 'Jobs' / 'SH22' / 'SH22.dshift.json'
        if not (dws_dir.is_dir() and proj.is_file()):
            self.skipTest('Sibling DieWarpStudio checkout not present in this environment')
        from RealDataAnalyse.instances import connect
        from RealDataAnalyse.measurements import nominal_geometry
        from RealDataAnalyse.transport import shutdown_linked_backends

        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            ep = tdp / 'ep.json'
            db = tdp / 'task.sqlite'
            out = tdp / 'Output' / 'SH22-A.oas'
            out.parent.mkdir(parents=True, exist_ok=True)
            stop = threading.Event()
            try:
                tr, info, _ = connect(
                    proj, ep, stop, lambda _m: None,
                    timeout=90, exact=True, backend=BACKEND_DIE_WARP, app_dir=str(dws_dir),
                )
                # Leave DieWarpStudio V35 in exact post-cancel state (cancel_event=True):
                tr.request('compute.cancel', stop=stop)

                # Seed 1-package ledger and run full Runner:
                led = Ledger(db)
                try:
                    led.set('schema', 1)
                    led.set('project', str(proj))
                    led.set('die_count', info['die_count'])
                    led.set('count', 1)
                    led.set('sources', [])
                    led.set('profile', {})
                    led.set('state', 'imported')
                    led.set('nominal_geometry', nominal_geometry(info))
                    payload = {
                        'package': 'P0001',
                        'cell': 'Package_0001',
                        'position_um': [0.0, 0.0],
                        'dies': [
                            {'die': i + 1, 'dx_um': 8.0, 'dy_um': -6.0, 'angle_deg': 0.02}
                            for i in range(info['die_count'])
                        ],
                    }
                    with led.db:
                        led.db.execute(
                            'insert into packages(seq,package,cell,payload,state) values(?,?,?,?,?)',
                            (1, payload['package'], payload['cell'], json.dumps(payload), 'pending'),
                        )
                finally:
                    led.close()

                r = Runner(
                    db, ep, str(proj), out,
                    workers=2, retries=0, timeout=0,
                    stop=stop, progress=lambda _m: None,
                    transport=tr,
                    create_cells=True,
                    compress_output=True,
                    result_options=None,
                    backend=BACKEND_DIE_WARP, app_dir=str(dws_dir),
                )
                res = r.run()
                self.assertEqual(res['state'], 'completed')
                self.assertTrue(out.is_file())
            finally:
                shutdown_linked_backends()


if __name__ == '__main__':
    unittest.main()
