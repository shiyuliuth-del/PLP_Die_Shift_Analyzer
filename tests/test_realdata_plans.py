"""V48 ordering, output isolation, bounded traces and exact-instance contracts."""
from contextlib import closing
import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from RealDataAnalyse.conversation import Conversation
from RealDataAnalyse.excel import generate_example, import_files, DEFAULT_PROFILE
from RealDataAnalyse.plans import Plans, PlanRunner, capture, materialize
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, completion_text, sha256
from RealDataAnalyse.transport import Transport
from test_v44 import FakeService


class Contracts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name).resolve()
        self.stop = threading.Event()
        self.files = [Path(p) for p in generate_example(self.root, count=3, die_count=2)]
        (self.root/'source.gds').write_bytes(b'synthetic input')
        (self.root/'case.json').write_text(json.dumps({'gds_path':'source.gds','schema':5}))
        self.config = dict(folder=str(self.root),project=str(self.root/'case.json'),
            files=[dict(path=str(p),enabled=True) for p in self.files], profile=copy.deepcopy(DEFAULT_PROFILE),
            controls=dict(dies=2,workers=2,memory=512,retries=1,timeout=0), shared_mapping=True)
        self.plans = Plans(self.root/'plans.sqlite')
    def tearDown(self):
        from RealDataAnalyse.storage import configure_logging
        configure_logging(Path(__file__).resolve().parents[1])
        self.temp.cleanup()
    def runner(self, database='run.sqlite', name='final.oas'):
        db=self.root/database
        if not db.exists():import_files(self.files,db,2,2,self.stop)
        return Runner(db,self.root/'ipc.json',self.root/'case.json',self.root/'Output'/name,transport=FakeService(self.root))
    def test_output_only_final_and_legacy_files_are_preserved_in_cache(self):
        output=self.root/'Output'; output.mkdir()
        (output/'final.oas').write_bytes(b'old final')
        (output/'partial.oas').write_bytes(b'old partial')
        (output/'old.lock').write_bytes(b'0')
        (output/'old-cache').mkdir(); (output/'old-cache/data').write_bytes(b'data')
        runner=self.runner(); runner.run()
        self.assertEqual(sorted(p.name for p in output.iterdir()),['final.oas','final_ERROR.xlsx'])
        self.assertFalse(Path(str(runner.database)+'.lock').exists())
        with closing(Ledger(runner.database)) as ledger:
            record=ledger.get('publish')
            self.assertTrue(Path(record['stage']).is_relative_to(self.root/'Cache'))
            self.assertEqual(Path(record['archived_outputs'][str(runner.output)]['path']).read_bytes(),b'old final')
        self.assertEqual(next((self.root/'Cache').rglob('partial.oas')).read_bytes(),b'old partial')
        self.assertTrue(next((self.root/'Cache').rglob('old-cache/data')).is_file())
    def test_archive_and_publish_crash_recovers_without_recompute(self):
        runner=self.runner(); runner.output.parent.mkdir(); runner.output.write_bytes(b'previous')
        import RealDataAnalyse.runner as module
        replace=module.os.replace
        def interrupted(source,target):
            replace(source,target)
            if Path(target)==runner.output:raise OSError('power interruption after final rename')
        with patch.object(module.os,'replace',interrupted):
            with self.assertRaises(OSError):runner.run()
        count=runner.transport.begin_count
        runner.run()
        self.assertEqual(runner.transport.begin_count,count)
        self.assertEqual(sorted(p.name for p in runner.output.parent.iterdir()),['final.oas','final_ERROR.xlsx'])

    def test_completion_report_counts_unique_dies_per_committed_package(self):
        from die_shift_studio.measured_issues import write

        runner = self.runner()
        issue = dict(die_ids=[1], connection_failure=False, short_circuit=False)
        failed = dict(die_ids=[2], connection_failure=True, short_circuit=False)
        issues = [issue] * 130 + [failed, dict(issue, die_ids=[0])]
        receipt = write(self.root/'issues.sqlite', 'task', dict(
            drc_issues=issues, drc_count=len(issues), connection_failure_count=1,
            fixed_rdl_drc_checked=True))
        assert len(receipt['drc_issues']) < len(issues)
        with closing(Ledger(runner.database)) as ledger, ledger.db:
            ledger.set('failed_packages', 1)
            ledger.set('nominal_packages', 1)
            ledger.db.executemany('update packages set state=?,result=? where seq=?', [
                ('committed_with_issues', json.dumps(receipt), 1),
                ('committed', json.dumps(dict(fixed_rdl_drc_checked=False, use_nominal=True)), 2),
                ('pending', json.dumps(receipt), 3),
            ])
            stats = ledger.completion_counts()
        self.assertEqual((stats['packages'], stats['dies']), (2, 4))
        self.assertEqual((stats['drc_dies'], stats['failed_dies'], stats['unchecked_dies']), (1, 1, 2))
        self.assertEqual((stats['unknown_drc_packages'], stats['unknown_failed_packages']), (1, 0))
        self.assertIn('共 4 颗芯片', completion_text(stats))

    def test_reject_input_in_output_without_moving_any_input(self):
        runner=self.runner(); runner.output.parent.mkdir()
        source=runner.output.parent/'source.gds'; source.write_bytes(b'protected')
        (self.root/'case.json').write_text(json.dumps({'gds_path':str(source)}))
        with self.assertRaisesRegex(ValueError,'输入或任务'):runner.run()
        self.assertEqual(source.read_bytes(),b'protected');self.assertEqual(runner.transport.begin_count,0)
    def test_failed_geometry_preserves_old_output_and_extras(self):
        runner=self.runner();runner.transport.fail='geometry';runner.output.parent.mkdir();runner.output.write_bytes(b'old')
        extra=runner.output.parent/'diagnostic.txt';extra.write_bytes(b'note')
        with self.assertRaises(Exception):runner.run()
        self.assertEqual(runner.output.read_bytes(),b'old');self.assertEqual(extra.read_bytes(),b'note')
    def test_no_timeout_wait_is_cancellable_and_finite_timeout_still_applies(self):
        t=Transport(self.root/'endpoint')
        t.request=lambda *a,**k:dict(result=dict(status='running',progress=0))
        with self.assertRaises(TimeoutError):t.wait_task('id',self.stop,.01)
        event=threading.Event();timer=threading.Timer(.08,event.set);timer.start()
        try:
            with self.assertRaises(InterruptedError):t.wait_task('id',event,0)
        finally:timer.join()
    def test_conversation_is_bounded_redacted_and_complete_on_disk(self):
        trace=Conversation(capacity=3,message_limit=70);trace.set_root(self.root)
        for i in range(20):trace.record('send','endpoint',dict(id=i,authkey='never-log-me',data='x'*200))
        rows=trace.drain();trace.close()
        self.assertEqual(len(rows),4);self.assertIn('17',rows[0]);self.assertTrue(all(len(s)<150 for s in rows))
        full=(self.root/'logs/IPC-conversation.log').read_text()
        self.assertNotIn('never-log-me',full);self.assertEqual(full.count('[REDACTED]'),20);self.assertIn('x'*200,full)
    def test_alive_owned_startup_wins_over_stale_descriptor(self):
        from unittest.mock import Mock
        endpoint=self.root/'endpoint';endpoint.write_text(json.dumps({'pid':99999999,'process_created':0}))
        t=Transport(endpoint);t.process=Mock();t.process.poll.return_value=None
        self.assertTrue(t.alive())
        with self.assertRaisesRegex(RuntimeError,'进程仍在'):t.launch(self.root/'case.json')
    def test_preparation_crash_restarts_only_confirmed_dead_instance(self):
        from unittest.mock import Mock
        from RealDataAnalyse.instances import prepare
        t=Transport(self.root/'endpoint');t.descriptor={'pid':99999999};t.alive=Mock(return_value=False)
        t.launch=Mock();t.request=Mock(side_effect=[ConnectionError('dead'),dict(result=dict(ready=True,project=str(self.root/'case.json'),instance_id='new'))])
        callback=Mock()
        info=prepare(t,self.root/'case.json',self.stop,lambda _:None,0,callback)
        self.assertEqual(info['instance_id'],'new');t.launch.assert_called_once();callback.assert_called_once_with(t)

    def test_instance_change_rejected_before_sending(self):
        endpoint=self.root/'ipc.json';endpoint.write_text(json.dumps({'instance_id':'new'}))
        t=Transport(endpoint,expected_instance='old')
        with patch('RealDataAnalyse.transport.call') as call:
            with self.assertRaisesRegex(RuntimeError,'实例已更换'):t.rpc('batch.submit')
            call.assert_not_called()
    def test_snapshots_are_independent_warn_conflicts_and_mark_missing_input(self):
        first=self.plans.add(capture(self.config,self.stop))
        changed=copy.deepcopy(self.config);changed['controls']['workers']=7
        second=self.plans.add(capture(changed,self.stop))
        self.assertEqual(self.plans.get(first)['snapshot']['controls']['workers'],2)
        self.assertEqual(self.plans.get(second)['snapshot']['controls']['workers'],7)
        self.assertEqual(self.plans.get(first)['severity'],'warning')
        self.assertEqual(self.plans.get(second)['status'],'pending')
        self.files[0].unlink();self.plans.recheck()
        self.assertEqual(self.plans.get(first)['severity'],'error')
    def test_snapshot_materialization_uses_project_cache(self):
        ident=self.plans.add(capture(self.config,self.stop));row=self.plans.get(ident)
        project=materialize(row,self.stop)
        self.assertTrue(project.is_relative_to(self.root/'RealDataAnalyse/Cache/Plans'))
        self.assertTrue((project.parent/json.loads(project.read_text())['gds_path']).is_file())
        self.assertTrue(Path(row['database_path']).is_relative_to(self.root/'RealDataAnalyse/Tasks/Plans'))
        self.assertTrue(Path(row['output']).is_relative_to(self.root/'RealDataAnalyse/Output'))
        self.assertFalse((self.root/'RealDataAnalyse/Tasks/Inputs').exists())
    def test_ordered_queue_skips_invalid_continues_after_error_and_never_repeats_completed(self):
        ids=[self.plans.add(capture(self.config,self.stop)) for _ in range(4)]
        self.plans.update(ids[1],status='error',severity='error')
        messages=[]
        runner=PlanRunner(self.plans, progress=messages.append); seen=[]
        def run(row):
            seen.append(row['id'])
            if row['id']==ids[2]:raise ValueError('bad Excel data')
            return {'chip_summary': {'packages': 2, 'dies': 4, 'failed_dies': 1}}
        with patch.object(runner,'run_one',run),patch.object(runner,'reconcile_archives'):
            result=runner.run();runner.run()
        self.assertEqual(seen,[ids[0],ids[2],ids[3]])
        self.assertEqual(result['completed'],2);self.assertEqual(result['failed'],1)
        self.assertEqual(result['chip_summary']['dies'],8)
        self.assertTrue(any(isinstance(m,str) and '共 8 颗芯片' in m for m in messages))
        completed=self.plans.get(ids[0]);self.assertEqual(completed['progress'],100);self.assertIsNotNone(completed['ended'])
    def test_plan_rejects_different_import_receipt_before_starting_server(self):
        ident=self.plans.add(capture(self.config,self.stop));row=self.plans.get(ident)
        database=Path(row['database_path']);import_files(self.files,database,2,2,self.stop)
        with closing(Ledger(database)) as ledger:
            sources=ledger.get('sources');sources[0]['sha256']='different';ledger.set('sources',sources)
        with patch('RealDataAnalyse.plans.connect') as connect:
            with self.assertRaisesRegex(ValueError,'校验与导入'):PlanRunner(self.plans).run_one(row)
            connect.assert_not_called()

    def test_input_change_after_capture_is_red_at_execution(self):
        from RealDataAnalyse.plans import validate
        snapshot=capture(self.config,self.stop);self.files[0].write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'已改变'):validate(snapshot,self.root/'Output/a.oas',True,self.stop)

if __name__=='__main__':unittest.main()
