"""V143 regression tests: 512 shard size, zero-CRC/SHA-256 OAS saving, pipelined async_seal, fast Store."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import gdstk
import numpy as np
from shapely.geometry import Polygon as SPoly


class V143FastSaveAndPipelinedSealTests(unittest.TestCase):
    def _make_ledger(self, root, count, project):
        from RealDataAnalyse.storage import Ledger, dumps

        db = root / 'Tasks' / 'run.sqlite'
        db.parent.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(db)
        ledger.set('count', count)
        ledger.set('die_count', 1)
        with ledger.db:
            ledger.db.executemany(
                "insert into packages(seq, package, cell, payload, state) values(?,?,?,?,?)",
                [
                    (
                        i,
                        f'P{i}',
                        f'Package_{i:06d}',
                        dumps({'cell': f'Package_{i:06d}', 'position_um': [float(i * 100), 0.0],
                               'dies': [{'die': 1, 'dx_um': 0.1, 'dy_um': 0.0, 'angle_deg': 0.0}]}),
                        'pending',
                    )
                    for i in range(1, count + 1)
                ],
            )
        ledger.close()
        return db

    def test_default_shard_limit_is_512(self):
        from RealDataAnalyse.runner import DEFAULT_SHARD_LIMIT, Runner

        self.assertEqual(DEFAULT_SHARD_LIMIT, 512)
        requested_counts = []

        class StubTransport:
            backend = 'DieShiftAnalyze'

            def __init__(self, project):
                self.project = str(project)
                self.out_dir = None
                self.batch_id = None
                self.owner = None
                self.stage_name = None
                self.cells = []

            def request(self, command, args=None, **kw):
                args = args or {}
                if command == 'info':
                    return {'result': {
                        'ready': True, 'project': self.project, 'die_count': 1,
                        'session_identity': 'v143-test-id', 'instance_id': 'inst-512',
                        'board_bounds_um': [0.0, 0.0, 100.0, 100.0],
                        'dies': [{'die': 1, 'center_um': [50.0, 50.0]}],
                        'batch': self.batch_id, 'batch_owner': self.owner, 'running': [],
                    }}
                if command == 'output.configure':
                    self.out_dir = Path(args['output_directory'])
                    return {'result': args}
                if command == 'batch.begin':
                    requested_counts.append(args['package_count'])
                    self.batch_id = f'b-{len(requested_counts)}'
                    self.owner = args['client_id']
                    self.stage_name = args['filename']
                    self.cells = []
                    return {'result': {
                        'batch_id': self.batch_id, 'threads': 2, 'queue_limit': 4,
                        'output_policy': 'omit_failed_regions', 'create_cells': True,
                        'compress_output': None, 'task_get_many': False,
                    }}
                if command == 'batch.submit':
                    self.cells.append((args['cell'], args['position_um']))
                    return {'status': 'accepted', 'task_id': f't-{args["cell"]}'}
                if command == 'batch.end':
                    path = self.out_dir / self.stage_name
                    lib = gdstk.Library(unit=1e-6, precision=1e-9)
                    top = lib.new_cell('TopCell')
                    for cname, pos in self.cells:
                        c = lib.new_cell(cname)
                        c.add(gdstk.rectangle((0, 0), (10, 10), layer=1))
                        top.add(gdstk.Reference(c, pos))
                    lib.write_oas(path, compression_level=1, validation=None)
                    n = len(self.cells)
                    self.batch_id = None
                    self._last_receipt = {
                        'cells': n, 'path': str(path), 'error_layer': {'layer': 100, 'datatype': 0, 'name': 'ERROR'},
                        'error_packages': 0, 'error_rectangles': 0, 'failed_packages': 0,
                        'nominal_packages': 0, 'create_cells': True, 'compress_output': None,
                    }
                    return {'status': 'accepted', 'task_id': 'end-task'}
                return {'result': {}}

            def wait_task(self, task_id, stop=None, timeout=0):
                if task_id == 'end-task':
                    return self._last_receipt
                cname = task_id[2:]
                return {
                    'cell': cname, 'connection_failure_count': 0, 'drc_count': 0,
                    'error_rectangles': 0, 'error2_rectangles': 0, 'omitted_region_count': 0,
                    'failed_packages': 0, 'fixed_rdl_drc_checked': True, 'drc_passed': True,
                }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = root / 'job.dshift.json'
            proj.write_text(json.dumps({'roles': {'1/0': '固定RDL'}}), encoding='utf8')
            db = self._make_ledger(root, 600, proj)
            out = root / 'Output' / 'final.oas'
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b'previous output content')

            runner = Runner(db, root / 'ep.json', proj, out, transport=StubTransport(proj))
            with mock.patch('die_shift_studio.resources.resource_profile',
                            return_value={'cpu': 8, 'memory_budget_mb': 4096, 'available_memory_mb': 8192}), \
                 mock.patch('die_shift_studio.oas_validation.verify_crc_and_sha256',
                            side_effect=AssertionError('CRC/SHA-256 verification must not be called in V143!')):
                res = runner.run()

            self.assertEqual(res['state'], 'completed')
            self.assertEqual(requested_counts, [512, 88])
            merged = gdstk.read_oas(out)
            self.assertEqual(len(merged['TopCell'].references), 600)

    def test_async_seal_overlaps_stage4_with_next_segment_compute_and_keeps_fifo_order(self):
        from RealDataAnalyse.runner import Runner

        seal1_started = threading.Event()
        seal1_release = threading.Event()
        seg2_started_while_seal1_active = threading.Event()

        class AsyncSealTransport:
            backend = 'DieShiftAnalyze'

            def __init__(self, project):
                self.project = str(project)
                self.lock = threading.Lock()
                self.out_dir = None
                self.batch_id = None
                self.owner = None
                self.stage_name = None
                self.cells = []
                self.sealing_jobs = {}
                self.batch_num = 0
                self.async_seal_calls = 0

            def _write_stage(self, path, cells):
                lib = gdstk.Library(unit=1e-6, precision=1e-9)
                top = lib.new_cell('TopCell')
                for cname, pos in cells:
                    c = lib.new_cell(cname)
                    c.add(gdstk.rectangle((0, 0), (10, 10), layer=1))
                    top.add(gdstk.Reference(c, pos))
                lib.write_oas(path, compression_level=1, validation=None)
                return {
                    'cells': len(cells), 'path': str(path),
                    'error_layer': {'layer': 100, 'datatype': 0, 'name': 'ERROR'},
                    'error_packages': 0, 'error_rectangles': 0, 'failed_packages': 0,
                    'nominal_packages': 0, 'create_cells': True, 'compress_output': None,
                }

            def request(self, command, args=None, **kw):
                args = args or {}
                if command == 'info':
                    with self.lock:
                        active_seals = [tid for tid, st in self.sealing_jobs.items() if st['status'] == 'running']
                        running = list(active_seals)
                        return {'result': {
                            'ready': True, 'project': self.project, 'die_count': 1,
                            'session_identity': 'v143-async-id', 'instance_id': 'inst-async',
                            'board_bounds_um': [0.0, 0.0, 100.0, 100.0],
                            'dies': [{'die': 1, 'center_um': [50.0, 50.0]}],
                            'batch': self.batch_id, 'batch_owner': self.owner,
                            'running': running,
                            'sealing_tasks': active_seals,
                            'sealing_owner': self.owner if active_seals else None,
                        }}
                if command == 'output.configure':
                    self.out_dir = Path(args['output_directory'])
                    return {'result': args}
                if command == 'batch.begin':
                    with self.lock:
                        self.batch_num += 1
                        if self.batch_num == 2 and seal1_started.is_set() and not seal1_release.is_set():
                            seg2_started_while_seal1_active.set()
                        self.batch_id = f'b-{self.batch_num}'
                        self.owner = args['client_id']
                        self.stage_name = args['filename']
                        self.cells = []
                    return {'result': {
                        'batch_id': self.batch_id, 'threads': 2, 'queue_limit': 4,
                        'output_policy': 'omit_failed_regions', 'create_cells': True,
                        'compress_output': None, 'task_get_many': False, 'async_seal': True,
                    }}
                if command == 'batch.submit':
                    with self.lock:
                        self.cells.append((args['cell'], args['position_um']))
                        if self.batch_num == 2 and not seal1_release.is_set():
                            # Release seal 1 after segment 2 has proven it computes concurrently!
                            seal1_release.set()
                    return {'status': 'accepted', 'task_id': f't-{args["cell"]}'}
                if command == 'batch.end':
                    with self.lock:
                        path = self.out_dir / self.stage_name
                        cells_copy = list(self.cells)
                        bnum = self.batch_num
                        self.batch_id = None
                    tid = f'seal-{bnum}'
                    if args.get('async_seal'):
                        self.async_seal_calls += 1
                        with self.lock:
                            self.sealing_jobs[tid] = {'status': 'running', 'result': None}

                        def bg_seal():
                            if bnum == 1:
                                seal1_started.set()
                                seal1_release.wait(timeout=5.0)
                            receipt = self._write_stage(path, cells_copy)
                            with self.lock:
                                self.sealing_jobs[tid] = {'status': 'completed', 'result': receipt}

                        threading.Thread(target=bg_seal, daemon=True).start()
                    else:
                        receipt = self._write_stage(path, cells_copy)
                        with self.lock:
                            self.sealing_jobs[tid] = {'status': 'completed', 'result': receipt}
                    return {'status': 'accepted', 'task_id': tid}
                if command == 'task.get':
                    with self.lock:
                        return {'result': dict(self.sealing_jobs[args['task_id']])}
                return {'result': {}}

            def wait_task(self, task_id, stop=None, timeout=0):
                if task_id.startswith('seal-'):
                    while True:
                        with self.lock:
                            job = self.sealing_jobs[task_id]
                            if job['status'] == 'completed':
                                return job['result']
                        threading.Event().wait(0.01)
                cname = task_id[2:]
                return {
                    'cell': cname, 'connection_failure_count': 0, 'drc_count': 0,
                    'error_rectangles': 0, 'error2_rectangles': 0, 'omitted_region_count': 0,
                    'failed_packages': 0, 'fixed_rdl_drc_checked': True, 'drc_passed': True,
                }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = root / 'job.dshift.json'
            proj.write_text(json.dumps({'roles': {'1/0': '固定RDL'}}), encoding='utf8')
            db = self._make_ledger(root, 40, proj)
            out = root / 'Output' / 'pipelined.oas'
            transport = AsyncSealTransport(proj)
            runner = Runner(db, root / 'ep.json', proj, out, transport=transport)
            runner.shard_limit = 16
            res = runner.run()

            self.assertEqual(res['state'], 'completed')
            self.assertGreaterEqual(transport.async_seal_calls, 2)
            self.assertTrue(seg2_started_while_seal1_active.is_set(),
                            'Segment 2 must begin computing while Segment 1 is sealing in the background!')
            merged = gdstk.read_oas(out)
            self.assertEqual(len(merged['TopCell'].references), 40)

    def test_sealing_crash_recovery_resets_unsealed_rows_and_preserves_saved_segments(self):
        from RealDataAnalyse.storage import Ledger

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'run.sqlite'
            ledger = Ledger(db)
            with ledger.db:
                ledger.db.executemany(
                    "insert into packages(seq, package, cell, payload, state) values(?,?,?,?,?)",
                    [(i, f'P{i}', f'C{i}', '{}', 'computed') for i in range(1, 7)],
                )
            # Mark seqs 1..3 as saved, seqs 4..6 as sealing (simulating crash mid-background-seal)
            ledger.seal_segment([{'receipt': {'cells': 3}}], 3, 0, seqs=[1, 2, 3])
            ledger.mark_sealing([4, 5, 6])
            self.assertEqual(ledger.counts(), {'saved': 3, 'sealing': 3})

            # Active run with keep_sealing=True preserves sealing rows
            ledger.store_receipts([], {}, reset=True, keep_sealing=True)
            self.assertEqual(ledger.counts(), {'saved': 3, 'sealing': 3})

            # Crash recovery (keep_sealing=False) resets crashed sealing rows back to pending while keeping saved!
            ledger.store_receipts([], {}, reset=True, keep_sealing=False)
            self.assertEqual(ledger.counts(), {'saved': 3, 'pending': 3})
            ledger.close()

    def test_vectorized_store_and_shared_geometry_exact_with_holes_and_repeats(self):
        from die_shift_studio.oas_stream import Store

        outer = SPoly([(0, 0), (100, 0), (100, 100), (0, 100)], [[(30, 30), (70, 30), (70, 70), (30, 70)]])
        rect = SPoly([(120, 0), (140, 0), (140, 20), (120, 20)])
        tri = SPoly([(150, 0), (170, 0), (160, 25)])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = Store(root, 0.001, 64 * 1024**2,
                          error_layer=(100, 0), error2_layer=(101, 0), failure_layer=(102, 0),
                          create_cells=True, compress_output=True, static_layers={'1/0'})
            for i in range(5):
                shift_tri = SPoly([(150 + i, 0), (170 + i, 0), (160 + i, 25)])
                pkt = store.prepare(
                    f'Package_{i+1}',
                    {'1/0': [rect.wkb], '2/0': [outer.wkb, tri.wkb, shift_tri.wkb]},
                    (i * 300.0, 0.0), (0.0, 0.0),
                )
                store.commit(pkt)
            out = root / 'vec.oas'
            receipt = store.write(out)
            store.close()
            self.assertEqual(receipt['cells'], 5)
            lib = gdstk.read_oas(out)
            self.assertEqual(len(lib['TopCell'].references), 5)
            total_area = sum(p.area() for p in lib['TopCell'].get_polygons())
            expected_per_pkg = rect.area + outer.area + tri.area + tri.area
            self.assertAlmostEqual(total_area, 5 * expected_per_pkg, places=2)

    def test_measured_ui_async_seal_allows_concurrent_next_batch_and_reuses_worker_pool(self):
        import types
        from concurrent.futures import ThreadPoolExecutor
        from die_shift_studio.measured_ui import MeasuredOutput

        # Exercise MeasuredOutput.command('batch.end', async_seal=True) and subsequent
        # command('batch.begin') / command('info') while batch.seal is still in flight.
        mo = types.SimpleNamespace(
            w=types.SimpleNamespace(
                project_path=None, jobs_dir=Path(tempfile.gettempdir()),
                data=None, case=None, _tasks=[],
                task_control=types.SimpleNamespace(checkpoint=lambda: None),
                log_bus=types.SimpleNamespace(emit=lambda *a: None),
            ),
            server=types.SimpleNamespace(instance_id='inst-test'),
            ready=True, last_error=None, transition=None, stopping=False,
            running={}, jobs={}, _jobs_lock=threading.Lock(), generation=0,
            _sealing={}, _worker_pool=None, _worker_pool_key=None,
            pool=ThreadPoolExecutor(max_workers=2),
            finished=types.SimpleNamespace(emit=lambda *a: None),
        )
        for method_name in ('active', 'new_job', 'submit', '_close_worker_pool', 'command'):
            setattr(mo, method_name, types.MethodType(getattr(MeasuredOutput, method_name), mo))

        seal_gate = threading.Event()
        seal_started = threading.Event()
        closed_stores = []

        class FakeStore:
            def write(self, path):
                seal_started.set()
                seal_gate.wait(timeout=5.0)
                return {'cells': 4, 'path': str(path)}

            def close(self):
                closed_stores.append(True)

        class FakePool:
            def __init__(self):
                self.pool = object()
                self.stop = threading.Event()
                self.over_budget = threading.Event()
                self.count = 4
                self.closed = False

            def close(self):
                self.closed = True

        fake_pool = FakePool()
        mo.session = object()
        mo.batch = {
            'id': 'b1', 'client_id': 'a' * 32, 'store': FakeStore(),
            'lock': threading.Lock(), 'path': Path(tempfile.gettempdir()) / 'seg1.oas',
            'template_sha256': None, 'executor': ThreadPoolExecutor(max_workers=1),
            'processes': fake_pool, 'pool_key': (id(mo.session), 2048),
            'inflight': set(), 'failed': 0, 'failures': [], 'ending': False, 'over_budget': False,
        }
        try:
            reply = mo.command('batch.end', {'batch_id': 'b1', 'async_seal': True})
            self.assertEqual(reply['status'], 'accepted')
            self.assertIsNone(mo.batch)
            self.assertIs(mo._worker_pool, fake_pool)
            self.assertFalse(fake_pool.closed)
            self.assertTrue(seal_started.wait(timeout=2.0))
            self.assertIn(reply['task_id'], mo._sealing)
            self.assertEqual(mo._sealing[reply['task_id']], 'a' * 32)
            # Another client cannot hijack while our seal is active
            with self.assertRaisesRegex(RuntimeError, '其他客户端'):
                mo.command('batch.begin', {'client_id': 'b' * 32})
        finally:
            seal_gate.set()
            mo.pool.shutdown(wait=True)
            mo._close_worker_pool()
        self.assertTrue(fake_pool.closed)
        self.assertEqual(len(closed_stores), 1)


if __name__ == '__main__':
    unittest.main()
