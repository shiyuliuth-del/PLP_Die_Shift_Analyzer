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
