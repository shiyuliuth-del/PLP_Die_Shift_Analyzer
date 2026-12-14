"""Regression tests for RealDataAnalyse polishing, MemoryError recovery, and truthful stop reasons."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from RealDataAnalyse.excel import generate_example, import_files
from RealDataAnalyse.result_geometry import ring, settings as geometry_settings
from RealDataAnalyse.runner import Runner, _BatchAbort
from RealDataAnalyse.storage import Ledger
from RealDataAnalyse.transport import BatchPoller, RemoteError, stop_reason
from test_v44 import FakeService


class GroupedPollingFailureService(FakeService):
    """Simulates grouped polling (task_get_many) where package 1 fails while others are in flight."""
    def __init__(self, root):
        super().__init__(root)
        self.fail_first = True

    def request(self, command, args=None, **kwargs):
        if command == 'batch.begin':
            res = super().request(command, args, **kwargs)
            res['result']['task_get_many'] = True
            res['result']['threads'] = 4
            res['result']['queue_limit'] = 16
            return res
        if command == 'task.get_many':
            out = {}
            for tid in args['task_ids']:
                val = self.tasks.get(tid)
                if isinstance(val, RemoteError):
                    out[tid] = val.response
                elif val == 'PENDING':
                    out[tid] = dict(status='running', progress=10)
                else:
                    out[tid] = dict(status='completed', result=val)
            return dict(status='completed', result=out)
        res = super().request(command, args, **kwargs)
        if command == 'batch.submit':
            if self.fail_first and args['cell'].endswith('001'):
                self.tasks[res['task_id']] = RemoteError(
                    dict(status='error', error=dict(type='MemoryError', message='批次增量内存超过配置上限'))
                )
            elif self.fail_first:
                # Keep other in-flight tasks pending so BatchPoller aborts them.
                self.tasks[res['task_id']] = 'PENDING'
        return res


class CompressFakeService(FakeService):
    """FakeService supporting compress_output=True and multiple segments."""
    def __init__(self, root):
        super().__init__(root)
        self.begin_payloads = []
        self.limits = []

    def request(self, command, args=None, **kwargs):
        if command == 'output.configure':
            self.limits.append(args['max_threads'])
        if command == 'batch.begin':
            self.begin_payloads.append(dict(args))
            res = super().request(command, args, **kwargs)
            res['result']['compress_output'] = args.get('compress_output')
            res['result']['threads'] = 4
            return res
        if command == 'batch.end':
            res = super().request(command, args, **kwargs)
            self.tasks[res['task_id']]['compress_output'] = self.begin_payloads[-1].get('compress_output')
            return res
        return super().request(command, args, **kwargs)


class RealDataStabilityTests(unittest.TestCase):
    def test_batch_failure_never_reports_user_stop_on_aborted_siblings(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            files = generate_example(root, count=6, die_count=2)
            db = root / 'run.sqlite'
            import_files(files, db, 2, 2, threading.Event())
            service = GroupedPollingFailureService(root)
            out = root / 'final.oas'

            with self.assertRaises(RemoteError):
                Runner(db, root / 'ipc.json', root / 'case.json', out,
                       workers=4, retries=0, transport=service).run()

            with closing(Ledger(db)) as ledger:
                self.assertEqual(ledger.get('state'), 'blocked')
                rows = ledger.db.execute("select seq, state, result from packages where state='error'").fetchall()
                self.assertGreaterEqual(len(rows), 2)
                for seq, state, result in rows:
                    self.assertNotIn('用户停止', result or '', f'seq {seq} wrongly blamed user stop: {result}')
                events = [msg for (msg,) in ledger.db.execute('select message from events').fetchall()]
                self.assertFalse(any('用户停止' in msg for msg in events), f'Unexpected user stop in events: {events}')
                self.assertTrue(any('MemoryError' in (r or '') for _, _, r in rows))

    def test_memory_error_persists_recovery_limits_for_restart(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            files = generate_example(root, count=6, die_count=2)
            db = root / 'run.sqlite'
            import_files(files, db, 2, 2, threading.Event())

            class MemoryFailOnce(CompressFakeService):
                def request(self, command, args=None, **kwargs):
                    res = super().request(command, args, **kwargs)
                    if command == 'batch.submit' and self.begin_count == 1 and args['cell'].endswith('001'):
                        self.tasks[res['task_id']] = RemoteError(
                            dict(status='error', error=dict(type='MemoryError', message='over budget'))
                        )
                    return res

            service = MemoryFailOnce(root)
            out = root / 'final.oas'

            # First run fails with retries=0 -> enters blocked, saves recovery_limits.
            with self.assertRaises(RemoteError):
                Runner(db, root / 'ipc.json', root / 'case.json', out,
                       workers=4, retries=0, transport=service).run()

            with closing(Ledger(db)) as ledger:
                self.assertEqual(ledger.get('state'), 'blocked')
                recovery = ledger.get('recovery_limits')
                self.assertIsInstance(recovery, dict)
                self.assertEqual(recovery['workers'], 2)
                self.assertEqual(recovery['shard_limit'], 3)
                self.assertTrue(recovery['recycle_backend'])

            # Restart with a brand new Runner using default workers=0 (auto):
            # it must apply the persisted recovery limits, finish cleanly, and clear them.
            service.limits.clear()
            result = Runner(db, root / 'ipc.json', root / 'case.json', out,
                            workers=0, retries=1, transport=service).run()
            self.assertEqual(result['state'], 'completed')
            self.assertTrue(all(limit == 2 for limit in service.limits), f'Expected reduced lanes=2, got {service.limits}')
            with closing(Ledger(db)) as ledger:
                self.assertIsNone(ledger.get('recovery_limits'))
                segments = ledger.get('sealed_segments')
                self.assertEqual([s['receipt']['cells'] for s in segments], [3, 3])

    def test_background_polisher_overlaps_multi_segment_run(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            (root / 'case.json').write_text(json.dumps(dict(roles={'1/0': '固定RDL'})), encoding='utf8')
            files = generate_example(root, count=4, die_count=2)
            db = root / 'run.sqlite'
            import_files(files, db, 2, 2, threading.Event())
            service = CompressFakeService(root)
            out = root / 'final.oas'

            runner = Runner(db, root / 'ipc.json', root / 'case.json', out,
                            workers=2, retries=0, compress_output=True, transport=service)
            runner.shard_limit = 2  # Force 2 segments of 2 packages each.
            result = runner.run()
            self.assertEqual(result['state'], 'completed')
            self.assertTrue(out.is_file())
            with closing(Ledger(db)) as ledger:
                segments = ledger.get('sealed_segments')
                self.assertEqual(len(segments), 2)
                self.assertTrue(all(seg.get('optimized_sha256') for seg in segments))
                events = [msg for (msg,) in ledger.db.execute('select message from events').fetchall()]
                self.assertTrue(any('后台独立进程' in msg for msg in events), f'Background polisher did not start: {events}')

    def test_polish_worker_count_scales_and_respects_backoff(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            runner = Runner(root / 'run.sqlite', root / 'ipc.json', root / 'case.json', root / 'final.oas', workers=0)
            big_profile = dict(cpu=16, available_memory_mb=32768, memory_budget_mb=11000, workers=14)
            with patch('die_shift_studio.resources.resource_profile', return_value=big_profile):
                lanes = runner._polish_worker_count(job_count=10, largest_bytes=2 * 1024**2)
                self.assertGreaterEqual(lanes, 4)
                self.assertLessEqual(lanes, 8)
                runner._polish_lanes = 1
                self.assertEqual(runner._polish_worker_count(job_count=10, largest_bytes=2 * 1024**2), 1)

    def test_ring_fast_path_preserves_orthogonal_and_simplifies_curved(self):
        rect = np.array([[0., 0.], [10., 0.], [10., 5.], [0., 5.]])
        opts = geometry_settings(angle=0.5, edge=True, area=1.0)
        out = ring(rect, 0.001, opts)
        self.assertTrue(np.allclose(out, rect))

        # Polygon with collinear intermediate points should still be simplified.
        poly = np.array([[0., 0.], [2., 0.], [4., 0.], [6., 0.], [10., 0.], [10., 5.], [0., 5.]])
        simplified = ring(poly, 0.001, opts)
        self.assertEqual(len(simplified), 4)

    def test_batch_abort_reason_helper(self):
        ev = threading.Event()
        self.assertEqual(stop_reason(ev), '用户停止')
        abort = _BatchAbort()
        abort.trigger('因前序封装失败中止（MemoryError）')
        self.assertEqual(stop_reason(abort), '因前序封装失败中止（MemoryError）')

    def test_progress_reports_error_package_count_including_fail_before_fail(self):
        class MixedDrcAndFailService(FakeService):
            def request(self, command, args=None, **kwargs):
                if command == 'batch.end':
                    from die_shift_studio.oas_stream import Store
                    from shapely.geometry import box
                    store = Store(self.output, .001, error_layer=(65535, 0), failure_layer=(65534, 0))
                    try:
                        for cell, row in self.rows.items():
                            if cell.endswith('001'):
                                errs = [dict(bounds_um=[i, i, i + 1, i + 1], die_ids=[1]) for i in range(5)]
                                store.add(cell, {'1/0': [box(0, 0, 1, 1).wkb]}, row['position_um'], (0, 0),
                                          errors=errs, die_count=2)
                            elif cell.endswith('002'):
                                store.add(cell, {'1/0': [box(0, 0, 1, 1).wkb]}, row['position_um'], (0, 0),
                                          errors=[dict(bounds_um=[5, 5, 6, 6], die_ids=[1])], die_count=2,
                                          failure_outline=box(0, 0, 10, 10).wkb)
                            else:
                                store.add(cell, {'1/0': [box(0, 0, 1, 1).wkb]}, row['position_um'], (0, 0),
                                          errors=[], die_count=2)
                        receipt = store.write(self.output / self.filename)
                    finally:
                        store.close()
                    self.batch_id = None
                    self.tasks['end'] = receipt
                    return dict(status='accepted', task_id='end')
                res = super().request(command, args, **kwargs)
                if command == 'batch.submit':
                    if args['cell'].endswith('001'):
                        # 5 DRC rectangles in 1 package -> counts as 1 ERROR package, 0 FAIL
                        self.tasks[res['task_id']].update(drc_count=5, error_rectangles=5, failed_packages=0)
                    elif args['cell'].endswith('002'):
                        # 1 FAIL package -> counts as 1 ERROR package AND 1 FAIL package
                        self.tasks[res['task_id']].update(
                            connection_failure_count=1, drc_count=2, partial_output=True,
                            omitted_region_count=1, error_rectangles=1, failed_packages=1,
                            failure_layer=dict(name='FAIL', layer=65534, datatype=0),
                        )
                return res

        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            files = generate_example(root, count=3, die_count=2)
            db = root / 'run.sqlite'
            import_files(files, db, 2, 1, threading.Event())
            service = MixedDrcAndFailService(root)
            events = []
            result = Runner(db, root / 'ipc.json', root / 'case.json', root / 'final.oas',
                            workers=1, transport=service, progress=events.append).run()
            self.assertEqual(result['issue_packages'], 2)
            self.assertEqual(result['failed_packages'], 1)
            pkg_events = [e for e in events if isinstance(e, dict) and e.get('package_count')]
            final_ev = pkg_events[-1]
            self.assertTrue(final_ev['published'])
            self.assertEqual(final_ev['error_packages'], 2)
            self.assertEqual(final_ev['failed_packages'], 1)

            # Verify ProgressBar label format puts ERROR before FAIL
            import os
            os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
            from die_shift_studio.qt_compat import QtWidgets
            from RealDataAnalyse.gui import ProgressBar
            app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
            bar = ProgressBar()
            bar.package_status(3, 3, True, failed_packages=1, error_packages=2)
            text = bar.label(1.0)
            self.assertIn('ERROR 2 · FAIL 1', text)
            self.assertLess(text.index('ERROR 2'), text.index('FAIL 1'))


if __name__ == '__main__':
    unittest.main()
