"""Probability ordering and recoverable Windows resource failures."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from shapely import box


def _init_worker(_stop):
    pass


def _resource_fault(value,retry):
    if value==1 and not retry:
        error=OSError('系统资源不足')
        error.winerror=1450
        raise error
    return value


class V117Tests(TestCase):
    def test_zero_scope_prioritizes_hard_drc_low_and_pass(self):
        from die_shift_studio.core import Parameters
        from die_shift_studio.extreme_filter import PoseClause
        from die_shift_studio.extreme_validation import catalogue_status
        from die_shift_studio.reconstruction_sampling import attach_probabilities
        from die_shift_studio.statistics import ExtremeCatalog

        grid=ExtremeCatalog({'dies':[box(0,0,100,100)]},Parameters())
        rare, ordinary, hard=0,1,2
        def clause(index):
            return PoseClause(((0,(grid.choices(index)[0],)),))
        evidence=dict(complete=True,zones={},red_factors=(clause(rare),clause(ordinary)),
                      connection_factors=(clause(hard),),
                      classifiable_event_poses={rare:('rare',),ordinary:('guarded',),hard:('rare','missing')},
                      protected_events=frozenset(('guarded',)))
        low=dict(estimate=1.e-8,lower=1.e-9,upper=2.e-8)
        unseen=dict(estimate=None,lower=0.,upper=.001)
        result=dict(catalogs=dict(zones={},figures={},events=dict(rare=low,guarded=low)),unobserved=unseen,
                    deterministic=False,drc_event_probability={})
        evidence=attach_probabilities(evidence,result,1.e-7)
        self.assertEqual(evidence['low_probability_poses'],{rare})
        base=dict(checked=True,base=[0,0,0],local=[],moving_drc_local=[])
        def status(*indices,approved=()):
            return catalogue_status(grid,SimpleNamespace(indices=indices),base,evidence,reconstruct=True,approved=approved)
        self.assertEqual(status(rare,ordinary,hard)['connection_failures'],1)
        self.assertFalse(status(rare,ordinary).get('low_probability',False))
        self.assertTrue(status(rare)['low_probability'])
        self.assertTrue(status(rare,approved=(rare,))['safe'])

    def test_drc_table_keeps_the_low_probability_number(self):
        from die_shift_studio.gui import MainWindow, table
        from die_shift_studio.qt_compat import QtWidgets

        app=QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        issues=table(['规则问题','图层','要求','实际','概率','X','Y'])
        normal=dict(kind='线距不足',layer='2/0',point=(2.,3.),geometry=box(1,2,3,4))
        rows=[dict(normal,low_probability=True,physical_probability=dict(estimate=2.e-9)),
              normal,dict(normal,ignored=True),dict(normal,connection_failure=True)]
        window=SimpleNamespace(issue_table=issues,view_settings=SimpleNamespace(width_yield_decimals=2),filtered_issues=rows)
        issues.setRowCount(len(rows))
        MainWindow.populate_issue_page(window,0)
        self.assertEqual(issues.item(0,4).text(),'2.00e-7%')
        self.assertEqual(issues.item(1,4).text(),'--%')
        self.assertEqual([issues.item(i,4).background().color().name() for i in range(len(rows))],
                         ['#e2f5f6','#fff3d9','#e4f4e8','#fbe7e7'])

    def test_failed_memory_probe_uses_a_conservative_profile(self):
        from die_shift_studio.resources import _memory_snapshot,resource_profile

        failed=OSError('系统资源不足')
        failed.winerror=1450
        _memory_snapshot.cache_clear()
        self.addCleanup(_memory_snapshot.cache_clear)
        with patch('psutil.virtual_memory',side_effect=failed) as probe, patch('os.sysconf',side_effect=OSError,create=True), \
                patch('die_shift_studio.resources.monotonic',return_value=1.):
            self.assertEqual(resource_profile()['process_workers'],1)
            self.assertEqual(resource_profile()['process_workers'],1)
            probe.assert_called_once()

    def test_pool_retries_only_unfinished_poses_after_resource_fault(self):
        from die_shift_studio.reconstruction_workers import _ProcessLanes

        with _ProcessLanes(_init_worker,_resource_fault,(),2) as lanes:
            self.assertEqual(sorted(lanes.run(range(6))),list(range(6)))
            self.assertEqual(lanes.workers,1)

    def test_registry_environment_recovers_an_install_missing_from_process_path(self):
        from die_shift_studio import native_backend

        with TemporaryDirectory() as folder:
            exe=Path(folder)/'klayout_app.exe'
            exe.touch()
            fake=SimpleNamespace()
            with patch.object(native_backend.sys,'platform','win32'), patch.object(native_backend.shutil,'which',return_value=None), \
                    patch.dict(native_backend.os.environ,{},clear=True), patch.dict(native_backend.sys.modules,{'winreg':fake}), \
                    patch.object(native_backend,'_windows_install_environment',return_value=[f'"{folder}"']):
                fake.HKEY_CURRENT_USER=fake.HKEY_LOCAL_MACHINE=fake.KEY_READ=fake.KEY_WOW64_32KEY=0
                fake.OpenKey=lambda *_: (_ for _ in ()).throw(FileNotFoundError())
                self.assertEqual(native_backend.executable_candidates(),[str(exe.resolve())])
