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
                self.assertLessEqual(lanes, 16)
                lanes_capped = runner._polish_worker_count(job_count=32, largest_bytes=2 * 1024**2)
                self.assertLessEqual(lanes_capped, 16)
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
            self.assertGreater(dest.stat().st_size, 0)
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
            self.assertTrue(opts['optimize_drawing'])
            self.assertTrue(opts['compact'])
            win.optimize_drawing.setChecked(False)
            self.assertFalse(win.geometry_options()['optimize_drawing'])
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

    def test_via_shape_cell_deduplication_and_nested_oas_merge(self):
        import gdstk
        import numpy as np
        from die_shift_studio.oas_validation import verify_crc_and_sha256
        from RealDataAnalyse.result_geometry import rewrite, settings
        from RealDataAnalyse.sealed_oas import IncrementalOasWriter, compose, compose_streamed

        # Irregular L-shaped via (6 vertices) and irregular chamfered via (7 vertices)
        l_shape = np.array([[0, 0], [6, 0], [6, 2], [2, 2], [2, 5], [0, 5]], dtype=np.float64)
        oct_shape = np.array([[1, 0], [3, 0], [4, 1], [4, 3], [3, 4], [1, 4], [0, 3], [0, 1]], dtype=np.float64)
        chamfer = np.array([[0, 0], [5, 0], [7, 2], [7, 5], [4, 6], [1, 6], [0, 3]], dtype=np.float64)
        unique_via = np.array([[0, 0], [9, 0], [8, 4], [1, 3]], dtype=np.float64)
        rdl_poly = np.array([[0, 40], [80, 40], [80, 45], [0, 45]], dtype=np.float64)

        def build_shard(path, pkg_start):
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            common = lib.new_cell('G_COMMON')
            # 4 identical L-shaped fixed vias (including CW reversal and cyclic vertex shift)
            common.add(gdstk.Polygon(l_shape + [0, 0], layer=2, datatype=0))
            common.add(gdstk.Polygon(l_shape[::-1] + [10, 0], layer=2, datatype=0))
            common.add(gdstk.Polygon(np.roll(l_shape, 2, axis=0) + [20, 0], layer=2, datatype=0))
            common.add(gdstk.Polygon(np.roll(l_shape[::-1], 3, axis=0) + [30, 0], layer=2, datatype=0))
            # 3 identical octagonal fixed vias
            for k in range(3):
                common.add(gdstk.Polygon(oct_shape + [k * 10, 15], layer=2, datatype=0))
            # 1 unique fixed via (count == 1 -> should stay direct polygon)
            common.add(gdstk.Polygon(unique_via + [50, 0], layer=2, datatype=0))
            # Non-via fixed layer polygon
            common.add(gdstk.Polygon(rdl_poly, layer=5, datatype=0))

            die_cell = lib.new_cell('G_DIE_1')
            for k in range(3):
                die_cell.add(gdstk.Polygon(chamfer + [k * 12, 60], layer=4, datatype=0))
            die_cell.add(gdstk.Polygon(rdl_poly + [0, 30], layer=6, datatype=0))

            for idx in range(pkg_start, pkg_start + 2):
                pkg = lib.new_cell(f'Package_{idx:06d}')
                pkg.add(gdstk.Reference(common, origin=(0, 0)))
                pkg.add(gdstk.Reference(die_cell, origin=(idx * 0.5, 0)))
                # Per-package moving via with identical chamfer shape -> should share same G_VIA_4_0_* cell
                pkg.add(gdstk.Polygon(chamfer + [50 + idx, 60], layer=4, datatype=0))
                top.add(gdstk.Reference(pkg, origin=(idx * 200.0, 0.0)))
            lib.write_oas(path, compression_level=3, detect_rectangles=True, validation='crc32')

        def canonical_flat(oas_path):
            lib = gdstk.read_oas(oas_path)
            top = lib['TopCell']
            out = []
            for p in top.get_polygons():
                xy = np.rint(p.points / 1e-3).astype(np.int64)
                area2 = int(np.sum(xy[:, 0] * np.roll(xy[:, 1], -1) - np.roll(xy[:, 0], -1) * xy[:, 1]))
                if area2 < 0:
                    xy = xy[::-1]
                min_x = xy[:, 0].min()
                cand = np.flatnonzero(xy[:, 0] == min_x)
                start = int(cand[int(np.argmin(xy[cand, 1]))])
                xy = np.roll(xy, -start, axis=0)
                out.append((p.layer, p.datatype, tuple(map(tuple, xy.tolist()))))
            return sorted(out)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s1_raw, s2_raw = root / 's1.oas', root / 's2.oas'
            s1_opt, s2_opt = root / 's1_opt.oas', root / 's2_opt.oas'
            s1_flat = root / 's1_flat.oas'
            build_shard(s1_raw, 1)
            build_shard(s2_raw, 3)

            opts = settings(angle=0, edge=False, area=0, compact=False, level=3, share_fixed_rdl=False)
            via_layers = [(2, 0), (4, 0)]
            rewrite(s1_raw, s1_opt, opts, False, [], None, True, {}, threading.Event(), via_layers=via_layers)
            rewrite(s2_raw, s2_opt, opts, False, [], None, True, {}, threading.Event(), via_layers=via_layers)
            rewrite(s1_raw, s1_flat, opts, False, [], None, False, {}, threading.Event(), via_layers=via_layers)

            lib1 = gdstk.read_oas(s1_opt)
            via_cell_names = sorted(c.name for c in lib1.cells if c.name.startswith('G_VIA_'))
            self.assertEqual(len(via_cell_names), 3)  # L-shape (2/0), octagon (2/0), chamfer (4/0)
            self.assertEqual(sum(n.startswith('G_VIA_2_0_') for n in via_cell_names), 2)
            self.assertEqual(sum(n.startswith('G_VIA_4_0_') for n in via_cell_names), 1)
            # Unique fixed via stays as polygon in G_COMMON (plus 1 RDL polygon = 2 polygons total)
            self.assertEqual(len(lib1['G_COMMON'].polygons), 2)
            self.assertEqual(len(lib1['G_COMMON'].references), 7)  # 4 L-shapes + 3 octagons
            self.assertEqual(len(lib1['G_DIE_1'].references), 3)
            # Geometry must be bit-for-bit identical on integer grid
            self.assertEqual(canonical_flat(s1_raw), canonical_flat(s1_opt))
            self.assertEqual(canonical_flat(s1_raw), canonical_flat(s1_flat))

            # Verify all 3 multi-segment OAS merge engines handle nested G_* -> G_VIA_* cleanly
            segs = [{'stage': str(s1_opt)}, {'stage': str(s2_opt)}]
            expected_merged = sorted(canonical_flat(s1_raw) + canonical_flat(s2_raw))

            out_fast = root / 'merged_fast.oas'
            compose(segs, out_fast, threading.Event(), level=3, compact=False)
            self.assertGreater(out_fast.stat().st_size, 0)
            self.assertEqual(canonical_flat(out_fast), expected_merged)
            merged_lib = gdstk.read_oas(out_fast)
            # G_VIA_* cells must be deduplicated across segments (still exactly 3, not 6!)
            self.assertEqual(sum(c.name.startswith('G_VIA_') for c in merged_lib.cells), 3)

            out_stream = root / 'merged_stream.oas'
            compose_streamed(segs, out_stream, threading.Event(), level=3)
            self.assertGreater(out_stream.stat().st_size, 0)
            self.assertEqual(canonical_flat(out_stream), expected_merged)
            self.assertEqual(sum(c.name.startswith('G_VIA_') for c in gdstk.read_oas(out_stream).cells), 3)

            out_inc = root / 'merged_inc.oas'
            writer = IncrementalOasWriter(out_inc, level=3)
            try:
                self.assertTrue(writer.start())
                writer.submit_segment(0, s1_opt)
                writer.submit_segment(1, s2_opt)
                finished = writer.finish(stop=threading.Event())
                self.assertEqual(finished, out_inc)
            finally:
                writer.close(abort=False)
            self.assertGreater(out_inc.stat().st_size, 0)
            self.assertEqual(canonical_flat(out_inc), expected_merged)
            self.assertEqual(sum(c.name.startswith('G_VIA_') for c in gdstk.read_oas(out_inc).cells), 3)

    def test_drawing_optimization_params_ui_and_fast_rewrite(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        import gdstk
        import numpy as np
        from die_shift_studio.qt_compat import QtWidgets
        from RealDataAnalyse.gui import Window
        from RealDataAnalyse.result_geometry import rewrite, settings

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        win = Window()
        try:
            # Parameter row visible by default (compress_output=True and optimize_drawing=True)
            self.assertFalse(win.optimize_params_row.isHidden())
            self.assertTrue(win.optimize_params_row.isVisibleTo(win.task_tab))
            win.optimize_drawing.setChecked(False)
            self.assertTrue(win.optimize_params_row.isHidden())
            win.optimize_drawing.setChecked(True)
            self.assertFalse(win.optimize_params_row.isHidden())
            self.assertTrue(win.optimize_params_row.isVisibleTo(win.task_tab))
            win.compress_output.setChecked(False)
            self.assertTrue(win.optimize_params_row.isHidden())
            win.compress_output.setChecked(True)
            self.assertFalse(win.optimize_params_row.isHidden())
            self.assertTrue(win.optimize_params_row.isVisibleTo(win.task_tab))

            win.opt_tolerance.setValue(0.12)
            win.opt_corner_angle.setValue(30.0)
            win.opt_arc_uniform.setChecked(False)
            win.opt_curve_uniform.setChecked(False)
            opts = win.geometry_options()
            self.assertAlmostEqual(opts['tolerance_um'], 0.12, places=3)
            self.assertAlmostEqual(opts['corner_angle_deg'], 30.0, places=1)
            self.assertFalse(opts['enable_arc_uniform'])
            self.assertFalse(opts['enable_curve_uniform'])
            validated = settings(**opts)
            self.assertEqual(validated['tolerance_um'], 0.12)
            self.assertEqual(validated['corner_angle_deg'], 30.0)
            self.assertFalse(validated['enable_arc_uniform'])
            self.assertFalse(validated['enable_curve_uniform'])
        finally:
            win.close()

        # Verify fast translation-invariant rewrite with 64 shifted packages + neighbor protection
        angles = np.linspace(0, 2 * np.pi, 180, endpoint=False)
        dense_circle = np.column_stack([np.cos(angles) * 10.0, np.sin(angles) * 10.0])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / 'dense.oas'
            dst = root / 'dense_opt.oas'
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            for i in range(64):
                pkg = lib.new_cell(f'Package_{i + 1:06d}')
                # Shifted dense circle (isolated -> fast bbox accept + rel cache hit)
                pkg.add(gdstk.Polygon(dense_circle + [i * 0.123, i * 0.071], layer=1, datatype=0))
                # Identical dense via (layer 2/0 -> both simplified and factored into G_VIA_2_0_*)
                pkg.add(gdstk.Polygon(dense_circle * 0.5 + [40.0 + i * 0.1, 0.0], layer=2, datatype=0))
                top.add(gdstk.Reference(pkg, origin=(i * 100.0, 0.0)))
            lib.write_oas(src, compression_level=3, detect_rectangles=True, validation='crc32')

            t0 = time.monotonic()
            opts = settings(angle=0, edge=False, area=0, compact=False, level=3,
                            share_fixed_rdl=False, optimize_drawing=True, tolerance_um=0.05)
            rewrite(src, dst, opts, False, [], None, True, {}, threading.Event(), via_layers=[(2, 0)])
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 5.0)
            self.assertLess(dst.stat().st_size, src.stat().st_size)
            out_lib = gdstk.read_oas(dst)
            pkg1_pts = len(out_lib['Package_000001'].polygons[0].points)
            self.assertLess(pkg1_pts, 60)
            self.assertEqual(sum(c.name.startswith('G_VIA_2_0_') for c in out_lib.cells), 1)

    def test_reconstruction_worker_broken_pipe_after_done(self):
        from unittest import mock
        from die_shift_studio import reconstruction_workers as rw

        class FakeReceiver:
            def __init__(self, events):
                self._events = list(events)
                self.closed = False

            def poll(self, timeout=0):
                if not self._events:
                    raise BrokenPipeError(109, '管道已结束')
                return True

            def recv(self):
                item = self._events.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

            def close(self):
                self.closed = True

        class FakeSender:
            def close(self):
                pass

        class FakeProcess:
            pid = 12345
            exitcode = 0

            def start(self):
                pass

            def is_alive(self):
                return False

            def join(self, timeout=None):
                pass

            def terminate(self):
                pass

            def close(self):
                pass

        class FakeContext:
            def __init__(self, receiver):
                self._receiver = receiver

            def Pipe(self, duplex=False):
                return self._receiver, FakeSender()

            def Event(self):
                return threading.Event()

            def Process(self, target=None, args=(), name=None):
                return FakeProcess()

        logs = []
        partials = []
        receiver = FakeReceiver([
            ('log', 'start'),
            ('partial', {'ok': 1}),
            ('done', {'yield': 0.98}),
        ])
        with mock.patch.object(rw.multiprocessing, 'get_context', return_value=FakeContext(receiver)):
            result = rw.run_background({}, threading.Event(), partials.append, logs.append)
        self.assertEqual(result, {'yield': 0.98})
        self.assertEqual(logs, ['start'])
        self.assertEqual(partials, [{'ok': 1}])
        self.assertTrue(receiver.closed)

    def test_v138_diagonal_optimization_excel_reload_layer_runner_and_python_launch(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from unittest import mock
        import numpy as np
        from die_shift_studio.qt_compat import QtWidgets
        from RealDataAnalyse.boundary_optimizer import OptimizeConfig, optimize_ring
        from RealDataAnalyse.gui import Window
        from RealDataAnalyse.layer_runner import LayerRunner
        from RealDataAnalyse.projects import reload_folder_files
        from RealDataAnalyse.runner import Runner
        from RealDataAnalyse import transport as rda_transport

        cfg = OptimizeConfig(tolerance_um=0.05)
        # 1. Quantized 30-deg diagonal parallelogram starting mid-diagonal -> exactly 4 corners (2 pts per diagonal)
        t = np.linspace(0, 1, 101)
        side1 = np.rint(np.column_stack([t * 100000, t * 57735])).astype(np.int64)
        side2 = np.rint(np.column_stack([100000 + t * 0, 57735 + t * 20000])).astype(np.int64)
        side3 = np.rint(np.column_stack([100000 - t * 100000, 77735 - t * 57735])).astype(np.int64)
        side4 = np.rint(np.column_stack([t * 0, 20000 - t * 20000])).astype(np.int64)
        poly_diag = np.roll(np.vstack([side1[:-1], side2[:-1], side3[:-1], side4[:-1]]), -50, axis=0)
        r1 = optimize_ring(poly_diag, 50.0, cfg)
        self.assertTrue(r1.changed)
        self.assertEqual(len(r1.pts), 4)
        self.assertLessEqual(r1.max_offset_dbu, 50.0)

        # 2. Micro-staircase 45-deg diagonal -> collapses to 4 corners
        stair = []
        for k in range(50):
            stair.append([k * 20, k * 20])
            stair.append([(k + 1) * 20, k * 20])
        stair.extend([[1000, 1000], [1000, 2000], [0, 1000]])
        r2 = optimize_ring(np.array(stair, dtype=np.int64), 50.0, cfg)
        self.assertTrue(r2.changed)
        self.assertEqual(len(r2.pts), 4)
        self.assertLessEqual(r2.max_offset_dbu, 50.0)

        # 3. Diagonal + smooth tangent circular arc + horizontal run -> straight runs collapsed cleanly
        diag_pts = np.rint(np.column_stack([np.linspace(0, 20000, 40), np.linspace(0, 20000, 40)])).astype(np.int64)
        ang = np.linspace(np.pi * 0.75, np.pi * 0.5, 40)
        R = 10000.0
        cx, cy = 20000.0 + R * np.cos(np.pi * 0.25), 20000.0 - R * np.sin(np.pi * 0.25)
        arc_pts = np.rint(np.column_stack([cx + R * np.cos(ang), cy + R * np.sin(ang)])).astype(np.int64)
        horiz_pts = np.rint(np.column_stack([np.linspace(arc_pts[-1, 0], arc_pts[-1, 0] + 30000, 40),
                                             np.full(40, arc_pts[-1, 1])])).astype(np.int64)
        poly_mix = np.vstack([diag_pts[:-1], arc_pts[:-1], horiz_pts, [[horiz_pts[-1, 0], 0], [0, 0]]])
        r3 = optimize_ring(poly_mix, 50.0, cfg)
        self.assertTrue(r3.changed)
        self.assertLessEqual(len(r3.pts), 12)
        self.assertLessEqual(r3.max_offset_dbu, 50.0)

        # 4. Excel reload_folder_files picks up added files and drops deleted files
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'Proj'
            excel_dir = root / 'RealDataAnalyse' / 'Excel'
            excel_dir.mkdir(parents=True)
            f1 = excel_dir / 'die1.xlsx'
            f1.write_bytes(b'dummy1')
            first = reload_folder_files(root)
            self.assertEqual([Path(e['path']).name for e in first['files']], ['die1.xlsx'])
            f2 = excel_dir / 'die2.xlsx'
            f2.write_bytes(b'dummy2')
            f1.unlink()
            second = reload_folder_files(root, previous_files=first['files'])
            self.assertEqual([Path(e['path']).name for e in second['files']], ['die2.xlsx'])

            # 5. LayerCompensation dispatches to LayerRunner (merged from v1215)
            proj_json = root / 'p.re_gds.json'
            proj_json.write_text('{}', encoding='utf8')
            out_oas = root / 'RealDataAnalyse' / 'Output' / 'out.oas'
            out_oas.parent.mkdir(parents=True, exist_ok=True)
            runner = Runner(root / 'task.sqlite', root / 'ep.json', proj_json, out_oas, backend='LayerCompensation')
            self.assertIsInstance(runner, LayerRunner)

            # 6. Frozen mode accepts main.py as fallback when .exe is absent, and resolves a real python executable
            py_app_dir = Path(tmp) / 'BackendPy'
            py_app_dir.mkdir()
            main_py = py_app_dir / 'main.py'
            main_py.write_text('print("ok")\n', encoding='utf8')
            with mock.patch.object(rda_transport.sys, 'frozen', True, create=True):
                resolved_shift = rda_transport.resolve_app(rda_transport.BACKEND_DIE_SHIFT, py_app_dir)
                resolved_warp = rda_transport.resolve_app(rda_transport.BACKEND_DIE_WARP, py_app_dir)
                self.assertEqual(resolved_shift, main_py.resolve())
                self.assertEqual(resolved_warp, main_py.resolve())
                cmd = rda_transport._resolve_python_command(py_app_dir)
                self.assertTrue(len(cmd) >= 1 and Path(cmd[0]).is_file())

        # 7. GUI checks: default optimize_drawing + encoding, reload_excel_button, LayerCompensation label
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        win = Window()
        prev_backend = win.backend_combo.currentText()
        try:
            win.backend_combo.setCurrentText('DieShiftAnalyze')
            self.assertTrue(win.optimize_drawing.isChecked())
            self.assertTrue(win.encoding.isChecked())
            self.assertEqual(win.reload_excel_button.text(), '重新读取')
            self.assertFalse(hasattr(win, 'native_output_label'))
            win.backend_combo.setCurrentText('LayerCompensation')
            self.assertFalse(win.create_cells.isHidden())
            self.assertFalse(win.create_cells.isChecked())
            self.assertFalse(win.encoding.isHidden())
            self.assertTrue(win.encoding.isChecked())
            self.assertTrue(win.compress_output.isHidden())
            self.assertEqual(win.run_button.text(), '运行 / 重新计算整板')
        finally:
            win.backend_combo.setCurrentText(prev_backend)
            win.close()

    def test_v141_staggered_queue_compute_and_finalize_overlap(self):
        from RealDataAnalyse.storage import GlobalRunQueue, is_lock_held

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            compute_lock = root / 'global-compute'
            finalize_lock = root / 'global-finalize'

            self.assertFalse(is_lock_held(compute_lock))
            self.assertFalse(is_lock_held(finalize_lock))

            # Instance A holds finalize lock (saving OAS); Instance B must acquire compute lock immediately!
            with GlobalRunQueue(finalize_lock, role='finalize'):
                self.assertTrue(is_lock_held(finalize_lock))
                t0 = time.monotonic()
                with GlobalRunQueue(compute_lock, role='compute'):
                    self.assertTrue(is_lock_held(compute_lock))
                    self.assertLess(time.monotonic() - t0, 0.3)
                self.assertFalse(is_lock_held(compute_lock))

                # Another instance requesting finalize must wait until Instance A releases it.
                stop = threading.Event()
                waited = []
                def wait_finalize():
                    try:
                        with GlobalRunQueue(finalize_lock, role='finalize', stop=stop, progress=waited.append):
                            pass
                    except InterruptedError:
                        waited.append('cancelled')
                th = threading.Thread(target=wait_finalize)
                th.start()
                time.sleep(0.15)
                stop.set()
                th.join(timeout=3)
                self.assertIn('cancelled', waited)
            self.assertFalse(is_lock_held(finalize_lock))

    def test_v141_numbered_stages_and_detailed_compose_progress(self):
        import gdstk
        import numpy as np
        from RealDataAnalyse.result_geometry import settings

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / 'Tasks' / 'task.sqlite'
            db.parent.mkdir(parents=True)
            out = root / 'Output' / 'final.oas'
            out.parent.mkdir(parents=True)
            proj = root / 'proj.dshift.json'
            proj.write_text(json.dumps({'roles': {'2/0': '固定过孔', '5/0': '固定RDL'}}), encoding='utf8')
            with closing(Ledger(db)) as ledger:
                ledger.set('count', 4)
                ledger.set('die_count', 1)
                with ledger.db:
                    for seq in range(1, 5):
                        payload = json.dumps({
                            'cell': f'Package_{seq:06d}', 'position_um': [seq * 100.0, 0.0],
                            'dies': [{'die': 1, 'dx_um': 0.1 * seq, 'dy_um': 0.0, 'angle_deg': 0.0}],
                        })
                        ledger.db.execute(
                            'insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                            (seq, f'P{seq}', f'Package_{seq:06d}', payload),
                        )

            angles = np.linspace(0, 2 * np.pi, 72, endpoint=False)
            circle = np.column_stack([np.cos(angles) * 8.0, np.sin(angles) * 8.0])

            class MultiShardTransport:
                def __init__(self):
                    self.output_dir = None
                    self.batch_id = None
                    self.batch_owner = None
                    self.stage_name = None
                    self.cells = []
                    self.tasks = {}

                def alive(self):
                    return True

                def request(self, command, args=None, request_id=None, stop=None, retries=5):
                    args = args or {}
                    if command == 'info':
                        return {'status': 'ok', 'result': {
                            'ready': True, 'project': str(proj), 'die_count': 1,
                            'session_identity': 'v141-stage-test', 'instance_id': 'inst-1',
                            'board_bounds_um': [0, 0, 100, 100], 'dies': [{'center_um': [50, 50]}],
                            'batch': self.batch_id, 'batch_owner': self.batch_owner, 'running': False,
                        }}
                    if command == 'output.configure':
                        self.output_dir = Path(args['output_directory'])
                        return {'status': 'ok', 'result': {}}
                    if command == 'batch.begin':
                        self.batch_id = 'b-' + request_id[:6]
                        self.batch_owner = args['client_id']
                        self.stage_name = args['filename']
                        self.cells = []
                        return {'status': 'ok', 'result': {
                            'batch_id': self.batch_id, 'threads': 2, 'queue_limit': 4,
                            'create_cells': True, 'compress_output': True,
                            'output_policy': 'omit_failed_regions',
                        }}
                    if command == 'batch.submit':
                        tid = 't-' + args['cell']
                        self.cells.append(args['cell'])
                        self.tasks[tid] = {
                            'cell': args['cell'], 'fixed_rdl_drc_checked': True,
                            'drc_count': 0, 'connection_failure_count': 0,
                            'error_rectangles': 0, 'error2_rectangles': 0,
                            'omitted_region_count': 0, 'failed_packages': 0,
                        }
                        return {'status': 'accepted', 'task_id': tid}
                    if command == 'batch.end':
                        stage_path = self.output_dir / self.stage_name
                        lib = gdstk.Library(unit=1e-6, precision=1e-9)
                        top = lib.new_cell('TopCell')
                        common = lib.new_cell('G_COMMON')
                        common.add(gdstk.Polygon(circle * 0.4 + [10, 10], layer=2, datatype=0))
                        common.add(gdstk.Polygon(circle * 0.4 + [30, 10], layer=2, datatype=0))
                        for idx, cname in enumerate(self.cells):
                            c = lib.new_cell(cname)
                            c.add(gdstk.Reference(common, origin=(0, 0)))
                            c.add(gdstk.Polygon(circle + [50 + idx * 0.2, 50], layer=5, datatype=0))
                            top.add(gdstk.Reference(c, origin=(idx * 100.0, 0.0)))
                        lib.write_oas(stage_path, compression_level=3, detect_rectangles=True, validation='crc32')
                        self.batch_id = None
                        self.batch_owner = None
                        tid = 'end-' + request_id[:6]
                        self.tasks[tid] = {
                            'cells': len(self.cells), 'path': str(stage_path),
                            'create_cells': True, 'compress_output': True,
                            'error_layer': {'name': 'ERROR', 'layer': 90, 'datatype': 0},
                            'error_packages': 0, 'error_rectangles': 0, 'error2_rectangles': 0,
                            'failed_packages': 0, 'nominal_packages': 0,
                        }
                        return {'status': 'accepted', 'task_id': tid}
                    if command == 'compute.cancel':
                        self.batch_id = None
                        self.batch_owner = None
                        return {'status': 'ok', 'result': {}}
                    raise AssertionError(f'unexpected command {command}')

                def wait_task(self, task_id, stop, timeout=0, batch_poll=False):
                    return self.tasks[task_id]

            events = []
            runner = Runner(
                db, root / 'ep.json', proj, out,
                transport=MultiShardTransport(),
                create_cells=True, compress_output=True,
                result_options=settings(0, False, 0, True, 9, share_fixed_rdl=False, optimize_drawing=True),
                progress=events.append,
            )
            runner.shard_limit = 2  # Force 2 segments so full polish + compose pipeline executes
            res = runner.run()
            self.assertEqual(res['state'], 'completed')
            self.assertTrue(out.is_file())

            # Every emitted phase/note message must belong to a numbered [k/8] stage
            for e in events:
                if isinstance(e, dict) and e.get('package_count'):
                    self.assertRegex(e.get('stage', ''), r'^\[[1-8]/8\] ')
                else:
                    txt = e['text'] if isinstance(e, dict) else str(e)
                    self.assertRegex(txt, r'^\[[1-8]/8\] ', f'Message missing stage prefix: {txt}')
            texts = [
                (f"{e['stage']} · {e['text']}" if isinstance(e, dict) and e.get('package_count')
                 else (e['text'] if isinstance(e, dict) else str(e)))
                for e in events
            ]
            for stage_num in range(1, 9):
                self.assertTrue(any(txt.startswith(f'[{stage_num}/8] ') for txt in texts),
                                f'Missing stage [{stage_num}/8] in events')
            # Detailed merge progress emitted inside stage [6/8]
            self.assertTrue(any('[6/8]' in txt and '加载并去重第 1/2 段' in txt for txt in texts))
            self.assertTrue(any('[6/8]' in txt and '加载并去重第 2/2 段' in txt for txt in texts))
            self.assertTrue(any(isinstance(e, dict) and e.get('published') and '[8/8]' in e.get('stage', '') for e in events))

    def test_v141_per_layer_strtree_preserves_same_layer_and_optimizes_cross_layer(self):
        import gdstk
        import numpy as np
        from RealDataAnalyse.result_geometry import rewrite, settings

        angles = np.linspace(0, 2 * np.pi, 180, endpoint=False)
        dense_circle = np.column_stack([np.cos(angles) * 10.0, np.sin(angles) * 10.0])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / 'layers.oas'
            dst = root / 'layers_opt.oas'
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            pkg = lib.new_cell('Package_000001')
            # Circle A on layer 7/0 crossed by a rectangle on DIFFERENT metal layer 9/0 -> MUST optimize!
            pkg.add(gdstk.Polygon(dense_circle + [0.0, 0.0], layer=7, datatype=0))
            pkg.add(gdstk.rectangle((-20.0, -2.0), (20.0, 2.0), layer=9, datatype=0))
            # Circle B on layer 7/0 with a SAME-layer 7/0 blocker intersecting its chord sliver -> MUST stay protected!
            pkg.add(gdstk.Polygon(dense_circle + [60.0, 0.0], layer=7, datatype=0))
            pkg.add(gdstk.rectangle((69.97, -1.0), (75.0, 1.0), layer=7, datatype=0))
            top.add(gdstk.Reference(pkg, origin=(0, 0)))
            lib.write_oas(src, compression_level=3, detect_rectangles=True, validation='crc32')

            opts = settings(0, False, 0, True, 9, share_fixed_rdl=False, optimize_drawing=True, tolerance_um=0.05)
            rewrite(src, dst, opts, False, [], None, True, {}, threading.Event())
            out_lib = gdstk.read_oas(dst)
            l7 = [p for p in out_lib['Package_000001'].polygons if p.layer == 7 and len(p.points) > 4]
            l7.sort(key=lambda p: p.bounding_box()[0][0])
            self.assertEqual(len(l7), 2)
            # Circle A (cross-layer only) simplified cleanly (< 60 pts from 180)
            self.assertLess(len(l7[0].points), 60)
            # Circle B (same-layer neighbor 0.005 um away) strictly preserved (still 180 pts)
            self.assertEqual(len(l7[1].points), 180)


if __name__ == '__main__':
    unittest.main()
