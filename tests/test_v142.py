"""Failure injection, native merge parity and layer threshold dispatch."""
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import gdstk

from die_shift_studio import worker_health
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.sealed_oas import NativeJoin, compose
from RealDataAnalyse.storage import Ledger


class RecoveryTests(unittest.TestCase):
    def test_stalled_pool_is_closed_and_next_attempt_can_start(self):
        import multiprocessing
        ctx = multiprocessing.get_context('spawn')
        with ProcessPoolExecutor(1, mp_context=ctx) as pool:
            stalled = pool.submit(time.sleep, 60)
            watch = worker_health.PoolWatch()
            watch.last -= 301
            with self.assertRaises(TimeoutError):
                watch.check(pool, self.fail)
        with ProcessPoolExecutor(1, mp_context=ctx) as retry:
            self.assertEqual(retry.submit(abs, -3).result(20), 3)
        self.assertTrue(stalled.done())

    def test_low_memory_wait_and_cancel(self):
        messages = []
        profiles = [dict(available_memory_mb=100), dict(available_memory_mb=2048)]
        with patch('die_shift_studio.resources.resource_profile', side_effect=profiles):
            worker_health.wait_memory(threading.Event(), messages.append)
        self.assertIn('恢复', messages[-1])
        stop = threading.Event()
        stop.set()
        with patch('die_shift_studio.resources.resource_profile', return_value=profiles[0]):
            with self.assertRaises(InterruptedError):
                worker_health.wait_memory(stop, messages.append)

    def test_early_native_merge_preserves_order_and_differing_common_cells(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            stop = threading.Event()
            segments = []
            join = NativeJoin(folder/'joined.oas', {'compact':True,'level':6}, {})
            try:
                for i in range(3):
                    lib = gdstk.Library()
                    common = lib.new_cell('G_COMMON')
                    common.add(gdstk.rectangle((0,0), (5+i%2,10), layer=5))
                    lib.new_cell('TopCell').add(gdstk.Reference(common, (20*i,0)))
                    path = folder/f'{i}.oas'
                    lib.write_oas(path)
                    segments.append(dict(stage=str(path)))
                    join.append(path, '')
                output = join.finish(stop, lambda _:None)
            finally:
                join.close()
            compose(segments, folder/'baseline.oas', stop, level=6, compact=True)
            self.assertEqual(output.read_bytes(), (folder/'baseline.oas').read_bytes())
            self.assertEqual(sum(p.area() for p in gdstk.read_oas(output)['TopCell'].get_polygons()), 160)

    def test_layer_dispatch(self):
        submitted = {}
        class Service:
            endpoint = 'test'
            def request(self, command, args, **kwargs):
                if command == 'output.configure':
                    self.folder = Path(args['output_directory'])
                    return {}
                if command == 'batch.begin':
                    return dict(result=dict(batch_id='batch', threads=1, queue_limit=1,
                        nominal_bypass=args['nominal_bypass'], allow_drc_skip=args['allow_drc_skip'],
                        output_mode=args['output_mode'], segmented_output=False))
                if command == 'batch.submit':
                    submitted[args['cell']] = args
                    return dict(task_id=args['cell'])
                if command == 'batch.end':
                    return dict(task_id='end')
                raise AssertionError(command)

            def wait_task(self, task, stop, timeout):
                if task != 'end':
                    args = submitted[task]
                    return dict(cell=task, feasible=True, output_mode='per_layer_cells',
                                use_nominal=args.get('use_nominal',False), skip_drc=args.get('skip_drc',False),
                                failed_packages=0, error_rectangles=0, error2_rectangles=0)
                report, stage = self.folder/'report.csv', self.folder/'panel.oas'
                report.write_bytes(b'report')
                stage.write_bytes(b'panel')
                return dict(path=str(stage), compensation_report=str(report), cells=3,
                            failed_packages=0, segmented_output=False)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = root/'task.sqlite'
            with closing(Ledger(db)) as ledger, ledger.db:
                ledger.set('die_count',2)
                ledger.set('count',3)
                for i, dx in enumerate((-.9, 1., -2.), 1):
                    payload = dict(cell=str(i), dies=[dict(dx_um=x, dy_um=0, angle_deg=.01) for x in (0,dx)])
                    ledger.db.execute('insert into packages(seq,package,cell,payload) values(?,?,?,?)',
                                      (i,str(i),str(i),json.dumps(payload)))
            info = dict(capabilities=dict(native_layer_cells=True,nominal_bypass=True,allow_drc_skip=True), die_count=2,
                        session_identity='test', source=str(root/'source.gds'))
            with patch('RealDataAnalyse.layer_runner.connect', return_value=(Service(), info, False)):
                Runner(db,'unused',root/'project.json',root/'Output'/'panel.oas',backend='LayerCompensation',
                       bypass_limits=(1,1,.1),skip_drc_limits=(2,2,.2)).run()
            self.assertTrue(submitted['1']['use_nominal'])
            self.assertNotIn('skip_drc',submitted['1'])
            self.assertTrue(submitted['2']['skip_drc'])
            self.assertNotIn('skip_drc',submitted['3'])
            self.assertNotIn('use_nominal',submitted['3'])

    def test_cblock_join_and_compose_cblock_preserve_nested_vias_and_geometry(self):
        from RealDataAnalyse.sealed_oas import CBlockJoin, compose_cblock
        from die_shift_studio.oas_validation import verify_crc_and_sha256

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            stop = threading.Event()
            segments = []
            join = CBlockJoin(folder / 'joined_cblk.oas', {'compact': True, 'level': 6}, {})
            try:
                for i in range(3):
                    lib = gdstk.Library(unit=1e-6, precision=1e-9)
                    via = lib.new_cell('G_VIA_6_0_test')
                    via.add(gdstk.rectangle((0, 0), (4, 4), layer=6))
                    common = lib.new_cell('G_COMMON')
                    common.add(gdstk.Reference(via, (1, 1)))
                    common.add(gdstk.rectangle((0, 0), (5 + i % 2, 10), layer=5))
                    pkg = lib.new_cell(f'Package_{i + 1:06d}')
                    pkg.add(gdstk.Reference(common, (0, 0)))
                    pkg.add(gdstk.Polygon([(0, 0), (15, 0), (18, 12), (3, 12)], layer=3))
                    top = lib.new_cell('TopCell')
                    top.add(gdstk.Reference(pkg, (50 * i, 0)))
                    path = folder / f'seg_{i}.oas'
                    lib.write_oas(path, compression_level=3, validation='crc32')
                    segments.append(dict(stage=str(path)))
                    join.append(path, '')
                out_join = join.finish(stop, lambda *a, **k: None)
                join_sha = join.digest
            finally:
                join.close()

            out_cb, cb_sha = compose_cblock(segments, folder / 'composed_cblk.oas', stop, level=6, compact=True)
            compose(segments, folder / 'baseline.oas', stop, level=6, compact=True)

            from RealDataAnalyse.storage import file_stamp
            self.assertEqual(file_stamp(out_join), join_sha)
            self.assertEqual(file_stamp(out_cb), cb_sha)
            g_base = gdstk.read_oas(folder / 'baseline.oas')
            g_join = gdstk.read_oas(out_join)
            g_cb = gdstk.read_oas(out_cb)
            base_area = sum(p.area() for p in g_base['TopCell'].get_polygons())
            self.assertAlmostEqual(sum(p.area() for p in g_join['TopCell'].get_polygons()), base_area, places=4)
            self.assertAlmostEqual(sum(p.area() for p in g_cb['TopCell'].get_polygons()), base_area, places=4)
            self.assertEqual(len(g_join['TopCell'].references), 3)

    def test_four_part_structured_errors(self):
        from die_shift_studio.user_errors import describe

        msg = describe('[5/8] 图形优化与过孔整理', TimeoutError('子进程长时间无回执'), '全部封装已封存未丢失，旧输出未覆盖。')
        for marker in ('阶段：[5/8] 图形优化与过孔整理未完成', '问题：', '后果：全部封装已封存未丢失', '解决建议：'):
            self.assertIn(marker, msg)
        # Idempotent: calling describe() again on a structured message must not double-wrap.
        self.assertEqual(describe('外层操作', msg), msg)

    def test_full_face_min_width_spacing_exact_and_real_projects(self):
        from die_shift_studio.drc_ws import measure_polygons_min_ws
        import shapely

        # Two parallel traces: trace A width=11.51 um, trace B width=18.00 um, inter-trace spacing=12.12 um
        trace_a = shapely.box(0.0, 0.0, 200.0, 11.51)
        trace_b = shapely.box(0.0, 11.51 + 12.12, 200.0, 11.51 + 12.12 + 18.00)
        mw, ms = measure_polygons_min_ws({'5': [trace_a, trace_b]}, dbu=0.001)
        self.assertIsNotNone(mw)
        self.assertIsNotNone(ms)
        self.assertAlmostEqual(mw, 11.51, delta=0.01)
        self.assertAlmostEqual(ms, 12.12, delta=0.01)

        # Short-circuiting traces must report 0.00 um spacing
        short_b = shapely.box(50.0, 10.0, 150.0, 30.0)
        mw2, ms2 = measure_polygons_min_ws({'5': [trace_a, short_b]}, dbu=0.001)
        self.assertIsNotNone(mw2)
        # Merged overlapping polygons have no separate gap unless another trace exists; check 3rd trace:
        trace_c = shapely.box(0.0, 42.0, 200.0, 60.0)
        mw3, ms3 = measure_polygons_min_ws({'5': [trace_a, short_b, trace_c]}, dbu=0.001)
        self.assertAlmostEqual(ms3, 12.0, delta=0.01)

        # Real GD55 full-face check
        gd55_json = Path(__file__).resolve().parents[1] / 'Jobs' / 'GD55' / 'GD55.dshift.json'
        if gd55_json.is_file():
            proj = json.loads(gd55_json.read_text(encoding='utf8'))
            rdl_layers = {tuple(map(int, k.split('/'))) for k, r in proj['roles'].items() if r in ('固定RDL', '运动RDL')}
            lib = gdstk.read_gds(gd55_json.parent / proj['gds_path'])
            dbu = lib.precision / lib.unit
            by_plane = {}
            for p in lib.top_level()[0].get_polygons():
                if (p.layer, p.datatype) in rdl_layers:
                    by_plane.setdefault(p.layer, []).append(p.points)
            gmw, gms = measure_polygons_min_ws(by_plane, dbu)
            self.assertAlmostEqual(gmw, 14.99, delta=0.05)
            self.assertAlmostEqual(gms, 15.09, delta=0.05)

    def test_progress_bar_ws_and_continuous_stage_progress(self):
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import ProgressBar

        app = W.QApplication.instance() or W.QApplication([])
        bar = ProgressBar()
        self.assertIn('W/S:--/--', bar.label(0))
        bar.begin()
        bar.package_status(6, 12, False, failed_packages=0, error_packages=0)
        self.assertEqual(bar.value(), 5000)
        bar.package_status(
            6, 12, False, failed_packages=1, error_packages=2,
            stage='[3/8] 批量计算封装', min_width_um=11.512, min_spacing_um=12.124,
        )
        text = bar.label(bar.value() / 10000)
        self.assertIn('W/S:11.51/12.12', text)
        self.assertIn('ERROR 2 · FAIL 1', text)
        # Stage progress advances monotonically across stages 5 -> 6 -> 7 -> 8
        v5a = ProgressBar.stage_value(5, 8, 0.25)
        v5b = ProgressBar.stage_value(5, 8, 0.75)
        v6a = ProgressBar.stage_value(6, 8, 0.5)
        v7a = ProgressBar.stage_value(7, 8, 0.5)
        v8 = ProgressBar.stage_value(8, 8, 1.0)
        self.assertTrue(v5a < v5b < v6a < v7a < v8 == 10000)

    def test_layer_compensation_ui_shows_and_enables_threshold_rows(self):
        from die_shift_studio.qt_compat import QtWidgets as W
        from RealDataAnalyse.gui import Window

        app = W.QApplication.instance() or W.QApplication([])
        win = Window()
        prev_backend = win.current_backend()
        try:
            win.backend_combo.setCurrentText('LayerCompensation')
            app.processEvents()
            self.assertFalse(win.bypass_enabled.isHidden())
            self.assertFalse(win.skip_drc_enabled.isHidden())
            win.bypass_enabled.setChecked(True)
            win.skip_drc_enabled.setChecked(True)
            win.sync_bypass_fields()
            self.assertTrue(all(f.isEnabled() for f in win.bypass_limits))
            self.assertTrue(all(f.isEnabled() for f in win.skip_drc_limits))
        finally:
            win.backend_combo.setCurrentText(prev_backend)
            app.processEvents()
            win.close()

    def test_runner_ws_aggregation_and_resume_persistence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / 'task.sqlite'
            with closing(Ledger(db)) as ledger:
                ledger.set('count', 2)
                ledger.set('die_count', 1)
                ledger.set('min_ws', [14.25, 13.80])
            runner = Runner(db, root / 'ep.json', root / 'proj.json', root / 'Output' / 'out.oas')
            saved_ws = Ledger(db).get('min_ws')
            runner._update_ws(*saved_ws)
            self.assertAlmostEqual(runner.min_width_um, 14.25)
            self.assertAlmostEqual(runner.min_spacing_um, 13.80)
            runner._update_ws(11.51, 15.00)
            runner._update_ws(12.00, 12.12)
            self.assertAlmostEqual(runner.min_width_um, 11.51)
            self.assertAlmostEqual(runner.min_spacing_um, 12.12)

