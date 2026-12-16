"""V145 regression tests: Stage 7 resilient publish/archive, atomic_replace, CBlockJoin/compose_cblock, G_* dedup."""
from contextlib import closing
import errno
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import gdstk
import numpy as np

from RealDataAnalyse.excel import generate_example, import_files
from RealDataAnalyse.runner import Runner
from RealDataAnalyse.storage import Ledger, archive_file, atomic_replace, file_stamp
from test_v44 import FakeService


class V145PublishAndReliabilityTests(unittest.TestCase):
    def _make_runner(self, root, *, name='final.oas'):
        files = [Path(p) for p in generate_example(root, count=3, die_count=2)]
        (root / 'source.gds').write_bytes(b'synthetic input')
        (root / 'case.json').write_text(json.dumps({'gds_path': 'source.gds', 'schema': 5}))
        db = root / 'run.sqlite'
        import_files(files, db, 2, 2, threading.Event())
        return Runner(db, root / 'ipc.json', root / 'case.json', root / 'Output' / name,
                      transport=FakeService(root))

    def test_publish_archives_target_changed_or_created_during_run_and_resumes_stuck_publish(self):
        """Reproduces user's Stage 7 deadlock when Output/<proj>.oas changed/appeared/disappeared during run."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            runner = self._make_runner(root)
            out = runner.output
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b'old output v1')

            # Stop right after publish record is written, before atomic replace (simulating stuck task).
            orig_publish = runner.publish
            def fail_once():
                if runner.ledger.get('publish'):
                    raise RuntimeError('simulated pause right before Stage 7')
                return orig_publish()
            runner.publish = fail_once
            with self.assertRaises(RuntimeError):
                runner.run()

            # Mutate target output AND place a conflicting stale archive in Cache/History/<run_id>/.
            out.write_bytes(b'modified by another task v2')
            with closing(Ledger(runner.database)) as ledger:
                run_id = ledger.get('run_id')
                stale_archive = runner.cache / 'History' / run_id / out.name
                stale_archive.parent.mkdir(parents=True, exist_ok=True)
                stale_archive.write_bytes(b'earlier unrelated archive')

            # Resume: jumps straight from [1/8] to [7/8], must archive v2 safely and complete [8/8].
            resumed = Runner(runner.database, root / 'ipc.json', root / 'case.json', out,
                             transport=FakeService(root))
            result = resumed.run()
            self.assertEqual(result['state'], 'completed')
            self.assertTrue(out.is_file())
            self.assertGreater(len(gdstk.read_oas(out).top_level()[0].references), 0)
            history_files = list((runner.cache / 'History' / run_id).glob('*.oas'))
            contents = {p.read_bytes() for p in history_files}
            self.assertIn(b'modified by another task v2', contents)
            self.assertIn(b'earlier unrelated archive', contents)

    def test_publish_succeeds_when_previous_output_was_deleted_or_appeared_from_none(self):
        with tempfile.TemporaryDirectory() as td:
            # Case 1: previous_output existed at start, then user deleted it before Stage 7.
            root1 = Path(td).resolve() / 'deleted_case'
            root1.mkdir()
            runner1 = self._make_runner(root1)
            runner1.output.parent.mkdir(parents=True, exist_ok=True)
            runner1.output.write_bytes(b'will be deleted')
            orig_pub1 = runner1.publish
            def delete_before_publish():
                runner1.output.unlink()
                return orig_pub1()
            runner1.publish = delete_before_publish
            res1 = runner1.run()
            self.assertEqual(res1['state'], 'completed')
            self.assertTrue(runner1.output.is_file())

            # Case 2: previous_output was None at start, then another task wrote Output/final.oas.
            root2 = Path(td).resolve() / 'appeared_case'
            root2.mkdir()
            runner2 = self._make_runner(root2)
            orig_pub2 = runner2.publish
            def create_before_publish():
                runner2.output.parent.mkdir(parents=True, exist_ok=True)
                runner2.output.write_bytes(b'written by parallel task')
                return orig_pub2()
            runner2.publish = create_before_publish
            res2 = runner2.run()
            self.assertEqual(res2['state'], 'completed')
            self.assertTrue(any(
                p.is_file() and p.read_bytes() == b'written by parallel task'
                for p in (runner2.cache / 'History').rglob('*.oas')
            ))

    def test_atomic_replace_retries_transient_permission_error_and_handles_exdev(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            src = root / 'stage.oas'
            dst = root / 'final.oas'
            src.write_bytes(b'new-oas-payload')
            dst.write_bytes(b'old-oas-payload')

            calls = {'n': 0}
            real_replace = os.replace
            def flaky_replace(a, b):
                calls['n'] += 1
                if calls['n'] <= 2:
                    raise PermissionError(13, 'WinError 32 sharing violation')
                return real_replace(a, b)

            atomic_replace(src, dst, threading.Event(), replace_fn=flaky_replace, attempts=5)
            self.assertEqual(calls['n'], 3)
            self.assertEqual(dst.read_bytes(), b'new-oas-payload')
            self.assertFalse(src.exists())

            # Cross-volume EXDEV fallback copies into dst.parent then atomically replaces dst.
            src2 = root / 'stage2.oas'
            src2.write_bytes(b'cross-volume-payload')
            exdev_triggered = {'hit': False}
            def exdev_once(a, b):
                if Path(a) == src2 and not exdev_triggered['hit']:
                    exdev_triggered['hit'] = True
                    raise OSError(errno.EXDEV, 'Invalid cross-device link')
                return real_replace(a, b)

            atomic_replace(src2, dst, threading.Event(), replace_fn=exdev_once, attempts=3)
            self.assertTrue(exdev_triggered['hit'])
            self.assertEqual(dst.read_bytes(), b'cross-volume-payload')
            self.assertFalse(src2.exists())

    def test_publish_tolerates_cross_fs_archive_mtime_rounding_and_locked_extra_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            runner = self._make_runner(root)
            out = runner.output
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b'old-final-bytes')
            locked_extra = out.parent / 'locked_note.txt'
            locked_extra.write_bytes(b'held open by excel')

            real_replace = os.replace
            def locked_extra_replace(a, b):
                if Path(a) == locked_extra:
                    raise PermissionError(13, 'locked extra file')
                return real_replace(a, b)

            # Force archive_file copy path with rounded utime (simulating FAT32/exFAT/SMB)
            # AND simulate a locked unrelated ancillary file in Output/.
            with patch('RealDataAnalyse.storage.os.link', side_effect=OSError('no hardlink')), \
                 patch('RealDataAnalyse.storage.os.utime', side_effect=OSError('no utime')), \
                 patch('RealDataAnalyse.runner.os.replace', side_effect=locked_extra_replace):
                result = runner.run()
            self.assertEqual(result['state'], 'completed')
            self.assertTrue(out.is_file())
            self.assertTrue(locked_extra.is_file())  # left untouched with warning, did not abort Stage 7
            self.assertTrue(any(
                p.is_file() and p.read_bytes() == b'old-final-bytes'
                for p in (runner.cache / 'History').rglob('*.oas')
            ))

    def test_cblock_compose_handles_out_of_order_and_timeout_serial_resume(self):
        from RealDataAnalyse.sealed_oas import compose_cblock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            segs = []
            for idx in range(3):
                p = root / f'seg_{idx}.oas'
                lib = gdstk.Library(unit=1e-6, precision=1e-9)
                top = lib.new_cell('TopCell')
                pkg = lib.new_cell(f'Package_{idx + 1:03d}')
                pkg.add(gdstk.rectangle((0, 0), (10 + idx, 10), layer=1, datatype=0))
                top.add(gdstk.Reference(pkg, (idx * 50.0, 0.0)))
                lib.write_oas(p, compression_level=1, validation=None)
                segs.append({'stage': p, 'sha256': file_stamp(p)})

            out = root / 'joined.oas'
            with patch('die_shift_studio.worker_health.PoolWatch.check', side_effect=TimeoutError('simulated stall')):
                dst, stamp = compose_cblock(segs, out, threading.Event(), level=6)
            self.assertEqual(dst, out)
            self.assertEqual(stamp, file_stamp(out))
            merged = gdstk.read_oas(out)
            self.assertEqual(len(merged['TopCell'].references), 3)

    def test_result_geometry_g_common_dedup_and_atomic_write_exact(self):
        from RealDataAnalyse.result_geometry import rewrite, settings, _cached_optimize_rel_ring

        ang = np.linspace(0, 2 * np.pi, 32, endpoint=False)
        circle = np.column_stack([15.0 * np.cos(ang), 15.0 * np.sin(ang)])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            lib = gdstk.Library(unit=1e-6, precision=1e-9)
            top = lib.new_cell('TopCell')
            common = lib.new_cell('G_COMMON')
            common.add(gdstk.Polygon(circle, layer=2, datatype=0))
            for i in range(12):
                pkg = lib.new_cell(f'Package_{i + 1:03d}')
                pkg.add(gdstk.Reference(common, (0.0, 0.0)))
                # Repeated identical neighbor across packages + one deformed neighbor.
                pkg.add(gdstk.rectangle((30.0, 0.0), (40.0, 10.0), layer=2, datatype=0))
                pkg.add(gdstk.rectangle((50.0 + i * 0.5, 0.0), (60.0 + i * 0.5, 10.0), layer=2, datatype=0))
                top.add(gdstk.Reference(pkg, (i * 150.0, 0.0)))
            src = root / 'seg.oas'
            out = root / 'seg_result.oas'
            lib.write_oas(src, compression_level=1, validation=None)
            _cached_optimize_rel_ring.cache_clear()
            opts = settings(optimize_drawing=True, tolerance_um=0.1, compact=True, level=6, share_fixed_rdl=False)
            rec = {'cells': 12, 'error_layer': {'layer': 100, 'datatype': 0, 'name': 'ERROR'}}
            rewrite(src, out, opts, False, [], None, True, rec, threading.Event(), ring_workers=1)
            self.assertTrue(out.is_file())
            self.assertFalse(out.with_suffix('.writing.oas').exists())
            res_lib = gdstk.read_oas(out)
            self.assertEqual(len(res_lib['TopCell'].references), 12)
            # Isolated G_COMMON circle must be simplified cleanly.
            self.assertLess(len(res_lib['G_COMMON'].polygons[0].points), 32)

    def test_layer_runner_note_level_symlink_guard_and_publish_panel_preserves_interrupt(self):
        from RealDataAnalyse.layer_runner import LayerRunner, publish_panel

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            proj = root / 'case.re.json'
            proj.write_text('{}')
            # Reject directory target at init
            bad_dir = root / 'dir.oas'
            bad_dir.mkdir()
            with self.assertRaisesRegex(ValueError, '同名文件夹'):
                LayerRunner(root / 'db.sqlite', root / 'ipc.json', proj, bad_dir)
            # Reject symlink target at init
            real_oas = root / 'real.oas'
            real_oas.write_bytes(b'real')
            link_oas = root / 'link.oas'
            link_oas.symlink_to(real_oas)
            with self.assertRaisesRegex(ValueError, '符号链接'):
                LayerRunner(root / 'db.sqlite', root / 'ipc.json', proj, link_oas)

            # LayerRunner.note accepts optional level parameter without TypeError
            ok_out = root / 'panel.oas'
            lr = LayerRunner(root / 'db.sqlite', root / 'ipc.json', proj, ok_out)
            msgs = []
            lr.progress = msgs.append
            lr.note('目标已归档', 'WARNING')
            lr.note('旧目标不存在', 'INFO')
            self.assertEqual(len(msgs), 2)

            # publish_panel preserves InterruptedError (must NOT turn into OSError) and restores old report
            folder = ok_out.parent / (ok_out.stem + '_reports')
            folder.mkdir()
            old_rep = folder / 'compensation.csv'
            old_rep.write_text('old-report')
            new_rep = root / 'src_comp.csv'
            new_rep.write_text('new-report')
            stage = root / 'stage.oas'
            stage.write_bytes(b'stage-oas')
            stop = threading.Event()

            real_replace = os.replace
            def interrupt_on_oas(a, b):
                if Path(b) == ok_out:
                    stop.set()
                    raise PermissionError(13, 'locked')
                return real_replace(a, b)

            with patch('RealDataAnalyse.layer_runner.os.replace', side_effect=interrupt_on_oas):
                with self.assertRaises(InterruptedError):
                    publish_panel(stage, ok_out, new_rep, stop)
            self.assertEqual(old_rep.read_text(), 'old-report')

    def test_publish_retry_reuses_cross_fs_archive_without_duplicating(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            runner = self._make_runner(root)
            out = runner.output
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b'old-final-multi-gb')

            # First attempt fails on final replace after archiving (with rounded mtime); second succeeds.
            fail_replace = {'once': True}
            real_replace = os.replace
            def fail_final_once(a, b):
                if Path(b) == out and fail_replace['once']:
                    fail_replace['once'] = False
                    raise OSError('transient write error')
                return real_replace(a, b)

            with patch('RealDataAnalyse.storage.os.link', side_effect=OSError('no hardlink')), \
                 patch('RealDataAnalyse.storage.os.utime', side_effect=OSError('no utime')), \
                 patch('RealDataAnalyse.runner.os.replace', side_effect=fail_final_once):
                with self.assertRaises(OSError):
                    runner.run()

            # Retry with rounded mtime again: must reuse the exact existing archive (no second copy!).
            with patch('RealDataAnalyse.storage.os.link', side_effect=OSError('no hardlink')), \
                 patch('RealDataAnalyse.storage.os.utime', side_effect=OSError('no utime')):
                resumed = Runner(runner.database, root / 'ipc.json', root / 'case.json', out,
                                 transport=FakeService(root))
                result = resumed.run()
            self.assertEqual(result['state'], 'completed')
            with closing(Ledger(runner.database)) as ledger:
                run_id = ledger.get('run_id')
            archived_oas = list((runner.cache / 'History' / run_id).glob('*.oas'))
            self.assertEqual(len(archived_oas), 1)
            self.assertEqual(archived_oas[0].read_bytes(), b'old-final-multi-gb')


if __name__ == '__main__':
    unittest.main()
