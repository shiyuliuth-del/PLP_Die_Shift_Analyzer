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
                self.assertTrue(any('后台进程' in msg for msg in events), f'Background worker did not start: {events}')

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

    def test_task_table_coord_column_and_exclusive_fail_error_filters(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets
        from RealDataAnalyse.gui import Window

        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            db = root / 'run.sqlite'
            with closing(Ledger(db)) as ledger:
                ledger.set('count', 3)
                ledger.set('state', 'completed')
                ledger.set('nominal_geometry', dict(board_origin_um=[100.0, 200.0], board_bounds_um=[100.0, 200.0, 1100.0, 2200.0], centers_um=[[600.0, 1200.0]]))
                rows = [
                    (1, 'PKG_OK', 'Package_000000001',
                     json.dumps(dict(cell='Package_000000001', position_um=[1000.0, 2000.0], dies=[dict(die=1, dx_um=0, dy_um=0, angle_deg=0)])),
                     'committed', 't1',
                     json.dumps(dict(cell='Package_000000001', drc_count=0, connection_failure_count=0, error_rectangles=0, failed_packages=0))),
                    (2, 'PKG_DRC', 'Package_000000002',
                     json.dumps(dict(cell='Package_000000002', position_um=[3000.0, 4000.0], dies=[dict(die=1, dx_um=1, dy_um=0, angle_deg=0)])),
                     'committed_with_issues', 't2',
                     json.dumps(dict(cell='Package_000000002', drc_count=4, connection_failure_count=0, error_rectangles=4, failed_packages=0))),
                    (3, 'PKG_FAIL', 'Package_000000003',
                     json.dumps(dict(cell='Package_000000003', position_um=[5000.0, 6000.0], dies=[dict(die=1, dx_um=2, dy_um=0, angle_deg=0)])),
                     'committed_with_issues', 't3',
                     json.dumps(dict(cell='Package_000000003', drc_count=2, connection_failure_count=1, error_rectangles=1, failed_packages=1))),
                ]
                with ledger.db:
                    ledger.db.executemany(
                        'insert into packages(seq,package,cell,payload,state,task,result) values(?,?,?,?,?,?,?)', rows
                    )

            app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
            win = Window()
            try:
                win.database.setText(str(db))
                win.refresh()
                headers = [win.table.horizontalHeaderItem(c).text() for c in range(win.table.columnCount())]
                self.assertEqual(headers[:3], ['封装ID', '坐标', 'Cell'])
                self.assertEqual(win.table.rowCount(), 3)
                # Center = position_um + (500, 1000)
                self.assertEqual(win.table.item(0, 1).text(), '(1500,3000)')
                self.assertEqual(win.table.item(1, 1).text(), '(3500,5000)')
                self.assertEqual(win.table.item(2, 1).text(), '(5500,7000)')

                # Check 筛选ERROR -> shows PKG_DRC and PKG_FAIL (2 rows)
                win.filter_error.setChecked(True)
                self.assertTrue(win.filter_error.isChecked())
                self.assertFalse(win.filter_fail.isChecked())
                self.assertEqual([win.table.item(r, 0).text() for r in range(win.table.rowCount())], ['PKG_DRC', 'PKG_FAIL'])

                # Check 筛选FAIL -> mutually unchecks 筛选ERROR, shows only PKG_FAIL (1 row)
                win.filter_fail.setChecked(True)
                self.assertTrue(win.filter_fail.isChecked())
                self.assertFalse(win.filter_error.isChecked())
                self.assertEqual([win.table.item(r, 0).text() for r in range(win.table.rowCount())], ['PKG_FAIL'])

                # Uncheck 筛选FAIL -> restores all 3 rows
                win.filter_fail.setChecked(False)
                self.assertEqual(win.table.rowCount(), 3)
            finally:
                win.close()

    def test_parallel_compose_streamed_merges_and_validates_multi_segments(self):
        import gdstk
        from die_shift_studio.oas_validation import verify_crc_and_sha256
        from RealDataAnalyse.sealed_oas import compose_streamed

        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            segments = []
            for idx in range(5):
                lib = gdstk.Library(unit=1e-6, precision=1e-9)
                top = lib.new_cell('TopCell')
                common = lib.new_cell('G_COMMON')
                # Segment 3 has a distinct G_COMMON to exercise rename fallback too.
                w = 10.0 if idx != 3 else 12.0
                common.add(gdstk.rectangle((0, 0), (w, 5.0), layer=1, datatype=0))
                pkg = lib.new_cell(f'Package_{idx + 1:09d}')
                pkg.add(gdstk.rectangle((0, 0), (2.0, 2.0), layer=2, datatype=0))
                pkg.add(gdstk.Reference(common, origin=(0, 0)))
                top.add(gdstk.Reference(pkg, origin=(idx * 100.0, 0.0)))
                stage = root / f'seg_{idx}.oas'
                lib.write_oas(stage, compression_level=3, validation='crc32')
                segments.append(dict(stage=str(stage)))

            dest = root / 'Joined.oas'
            compose_streamed(segments, dest, threading.Event(), level=3)
            digest = verify_crc_and_sha256(dest)
            self.assertIsNotNone(digest)
            merged = gdstk.read_oas(dest)
            top = next(c for c in merged.cells if c.name == 'TopCell')
            self.assertEqual(len(top.references), 5)
            names = {c.name for c in merged.cells}
            self.assertIn('G_COMMON', names)
            self.assertIn('G_COMMON_S4', names)

    def test_global_run_queue_auto_serializes_and_supports_cancel(self):
        from RealDataAnalyse.storage import GlobalRunQueue

        with tempfile.TemporaryDirectory() as name:
            lock_path = Path(name) / 'global-compute'
            order = []
            messages = []
            entered = threading.Event()
            release = threading.Event()

            def first():
                with GlobalRunQueue(lock_path):
                    order.append('first_in')
                    entered.set()
                    release.wait(5)
                    order.append('first_out')

            def second():
                entered.wait(5)
                with GlobalRunQueue(lock_path, progress=messages.append):
                    order.append('second_in')
                    order.append('second_out')

            t1 = threading.Thread(target=first)
            t2 = threading.Thread(target=second)
            t1.start()
            t2.start()
            entered.wait(5)
            time.sleep(0.25)
            release.set()
            t1.join(5)
            t2.join(5)
            self.assertEqual(order, ['first_in', 'first_out', 'second_in', 'second_out'])
            self.assertTrue(any(isinstance(m, dict) and '自动排队等待中' in m.get('text', '') for m in messages))

            # Cancellable while queued
            stop = threading.Event()
            with GlobalRunQueue(lock_path):
                stop.set()
                with self.assertRaises(InterruptedError):
                    with GlobalRunQueue(lock_path, stop=stop):
                        pass

    def test_bad_allocation_and_missing_joined_stage_recover_cleanly_on_resume(self):
        self.assertTrue(Runner._is_memory_error(RuntimeError('bad allocation')))
        self.assertTrue(Runner._is_memory_error(RemoteError(dict(error=dict(type='RuntimeError', message='std::bad_alloc')))))

        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            files = generate_example(root, count=4, die_count=2)
            db = root / 'run.sqlite'
            import_files(files, db, 2, 2, threading.Event())
            service = CompressFakeService(root)
            out = root / 'final.oas'

            # First run: force 2 segments, simulate crash right after publish record is written (before atomic rename & cleanup).
            runner = Runner(db, root / 'ipc.json', root / 'case.json', out,
                            workers=2, retries=0, transport=service)
            runner.shard_limit = 2
            orig_publish = runner.publish
            def crash_before_rename():
                if runner.ledger.get('publish'):
                    raise RuntimeError('simulated crash before rename')
                return orig_publish()
            runner.publish = crash_before_rename
            with self.assertRaises(RuntimeError):
                runner.run()

            # Now remove Joined.oas while sealed_segments remain intact on disk
            with closing(Ledger(db)) as ledger:
                pub = ledger.get('publish')
                self.assertIsNotNone(pub)
                Path(pub['stage']).unlink(missing_ok=True)
                ledger.set('state', 'blocked')
                ledger.set('recovery_limits', dict(workers=1, shard_limit=2, polish_lanes=1, recycle_backend=False, reason='bad allocation'))

            # Resume with a fresh Runner: must auto-recover from sealed_segments without recomputing or failing!
            before_begins = service.begin_count
            runner2 = Runner(db, root / 'ipc.json', root / 'case.json', out,
                             workers=0, retries=0, transport=service)
            res2 = runner2.run()
            self.assertEqual(res2['state'], 'completed')
            self.assertEqual(service.begin_count, before_begins)
            self.assertTrue(out.is_file())
            # Batch cache directory must be cleaned up after successful completion
            with closing(Ledger(db)) as ledger:
                run_id = ledger.get('run_id')
            self.assertFalse((root / 'Cache' / 'Batches' / run_id).exists())

    def test_elapsed_seconds_persists_across_pause_and_resume(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets
        from RealDataAnalyse.gui import ProgressBar

        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            files = generate_example(root, count=4, die_count=2)
            db = root / 'run.sqlite'
            import_files(files, db, 2, 1, threading.Event())
            service = CompressFakeService(root)
            out = root / 'final.oas'
            with closing(Ledger(db)) as ledger:
                ledger.set('elapsed_seconds', 125.0)
            res = Runner(db, root / 'ipc.json', root / 'case.json', out,
                         workers=1, transport=service).run()
            self.assertEqual(res['state'], 'completed')
            with closing(Ledger(db)) as ledger:
                saved_elapsed = ledger.get('elapsed_seconds', 0.0)
            self.assertGreaterEqual(saved_elapsed, 125.0)

            app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
            bar = ProgressBar()
            bar.begin(base_elapsed=125.0)
            self.assertIn('00:02:05', bar.label(0.5))
            bar.finish()

    def test_drawing_optimizer_reduces_arc_vertices_and_gui_has_optimize_checkbox(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from die_shift_studio.qt_compat import QtWidgets
        from RealDataAnalyse.boundary_optimizer import OptimizeConfig, optimize_ring
        from RealDataAnalyse.gui import Window, layer_result_text

        # Dense circle (360 vertices) should be simplified significantly within 0.05 um (50 dbu at 0.001 grid)
        angles = np.linspace(0, 2 * np.pi, 360, endpoint=False)
        circle = np.rint(np.column_stack([np.cos(angles) * 10000, np.sin(angles) * 10000])).astype(np.int64)
        res = optimize_ring(circle, tol_dbu=50.0, config=OptimizeConfig(tolerance_um=0.05))
        self.assertTrue(res.changed)
        self.assertLess(res.n_after, res.n_before // 3)
        self.assertLessEqual(res.max_offset_dbu, 50.0 + 1e-6)

        # Verify GUI has 图纸优化 and removed old 固定RDL拆分/精简阈值/边缘优化 widgets
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        win = Window()
        try:
            self.assertTrue(hasattr(win, 'optimize_drawing'))
            self.assertEqual(win.optimize_drawing.text(), '图纸优化')
            self.assertFalse(hasattr(win, 'share_fixed_rdl'))
            self.assertFalse(hasattr(win, 'simplify_angle'))
            self.assertFalse(hasattr(win, 'edge_opt'))
            opts = win.geometry_options()
            self.assertFalse(opts['share_fixed_rdl'])
            self.assertFalse(opts['optimize_drawing'])
            win.optimize_drawing.setChecked(True)
            self.assertTrue(win.geometry_options()['optimize_drawing'])
        finally:
            win.close()

        # Verify merged v1214 layer_result_text features
        st, summary, detail = layer_result_text(
            dict(feasible=False, retained_failed_geometry=True, bad_ports=1, bad_edges=0, poses={}),
            'committed_with_issues',
        )
        self.assertEqual(st, '已输出（未达标候选）')
        self.assertIn('保留搜索到的最接近候选完整图形', detail)


if __name__ == '__main__':
    unittest.main()
