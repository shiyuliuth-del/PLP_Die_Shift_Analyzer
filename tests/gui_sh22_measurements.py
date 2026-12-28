"""SH22 production-size import and real IPC/output on representative poses."""
import csv
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import gdstk
import psutil
from die_shift_studio.local_ipc import call
from die_shift_studio.oas_validation import verify_crc
from RealDataAnalyse.projects import load_folder
from RealDataAnalyse.storage import sha256
from RealDataAnalyse.transport import Transport


def run_case(root):
    folder = root / 'SH22'
    shutil.copytree(Path(os.environ.get('SH22_TEST_CASE', ROOT/'Jobs/SH22')), folder)
    config = load_folder(folder)
    backend_dir = os.environ.get('SH22_DIEWARP_DIR')
    backend = 'DieWarpStudio' if backend_dir else 'DieShiftAnalyze'
    batch_size = int(os.environ.get('SH22_BATCH_PACKAGES', '0'))
    endpoint = root / 'endpoint.json'
    result = root / 'result.json'
    command = ([os.environ['REALDATA_TEST_EXE']] if os.environ.get('REALDATA_TEST_EXE')
               else [sys.executable, str(ROOT/'RealDataAnalyse/main.py')])
    paths = [Path(row['path']) for row in config['files']]
    input_hash = {p: sha256(p) for p in paths}
    database = Path(config['database'])
    import_args = dict(paths=list(map(str, paths)), database=str(database), die_count=2, workers=0,
                       measurement=config['measurement'], project=config['project'], endpoint=str(endpoint),
                       backend=backend, app_dir=backend_dir)

    def client(mode, arguments):
        request = root / 'config.json'
        request.write_text(json.dumps(arguments), encoding='utf8')
        completed = subprocess.run(command+[mode, str(request), '--result', str(result)], timeout=1800 if batch_size else 300)
        response = json.loads(result.read_text(encoding='utf8'))
        assert completed.returncode == 0, response
        return response

    try:
        start = time.monotonic()
        imported = client('--import-data', import_args)
        assert imported['packages'] == 400 and imported['skipped_packages'] == 0, imported
        assert imported['die_names'] == ['101', '102']
        print(f'SH22_FULL_IMPORT_PASS: 400 packages / 800 rows in {time.monotonic()-start:.2f}s', flush=True)
        if batch_size:
            stopping = os.environ.get('SH22_TEST_RESUME') == '1'
            assert (12 if stopping else 24) <= batch_size <= imported['packages']
            output = Path(config['output'])
            with closing(sqlite3.connect(database)) as db, db:
                assert db.execute('select package from packages where seq=11').fetchone() == ('0:2:3',)
                db.execute('delete from packages where seq>?', (batch_size,))
                db.execute("update meta set value=? where key='count'", (str(batch_size),))
            start = time.monotonic()
            options = dict(database=str(database), project=config['project'], endpoint=str(endpoint),
                           output=str(output), workers=3, retries=0, create_cells=True,
                           compress_output=True, backend=backend, app_dir=backend_dir)
            if os.environ.get('SH22_BATCH_BYPASS'):
                options['bypass_limits'] = list(map(float, os.environ['SH22_BATCH_BYPASS'].split(',')))
            if stopping:
                options['app_dir'] = backend_dir or (str(Path(os.environ['DIE_SHIFT_TEST_EXE']).parent)
                                                   if os.environ.get('DIE_SHIFT_TEST_EXE') else None)
                subprocess.run([sys.executable, __file__, '--pause', json.dumps(options)],
                               check=True, timeout=480)
                with closing(sqlite3.connect(database)) as db:
                    saved = dict(db.execute("select seq,task from packages where state in ('saved','saved_with_issues')"))
                assert 0 < len(saved) < batch_size and not output.exists()
                shutdown(endpoint, backend)
                assert not Transport(endpoint, backend=backend).alive()
            published = client('--run', options)
            assert published['state'] == 'completed' and verify_crc(output)
            top, = gdstk.read_oas(output).top_level()
            assert {ref.cell_name for ref in top.references} == {f'Package_{i:09d}' for i in range(1,batch_size+1)}
            assert sorted(p.name for p in output.parent.iterdir()) == sorted([output.name, f'{output.stem}.xlsx', f'{output.stem}_001.txt', f'{output.stem}_Map.png'])
            with closing(sqlite3.connect(database)) as db:
                assert db.execute("select count(*) from packages where state in ('committed','committed_with_issues')").fetchone() == (batch_size,)
                end = json.loads(db.execute("select value from meta where key='publish'").fetchone()[0])
                assert end['sha256'] == sha256(output)
                if batch_size > 256:
                    segments = json.loads(db.execute("select value from meta where key='sealed_segments'").fetchone()[0])
                    assert len(segments) > 1
                    assert all(seg.get('optimized_sha256') for seg in segments if 'optimize' in seg)
                    events = [message for message, in db.execute("select message from events order by seq")]
                    # V141 overlaps polishing with calculation. Final publication
                    # still requires a verified receipt for every sealed segment.
                    assert sum(seg['receipt']['cells'] for seg in segments) == batch_size
                    final = next(i for i, message in enumerate(events) if '[6/8]' in message)
                    assert sum('[4/8] OAS 分段封存校验 · 封存第' in m for m in events[:final]) == len(segments)
                    assert any('[8/8]' in m for m in events[final:])

                if stopping:
                    assert all(db.execute('select task from packages where seq=?', (seq,)).fetchone()[0] == task
                               for seq, task in saved.items())
                    print(f'SH22_RESUME_PASS: {backend}, {len(saved)} reused, {batch_size-len(saved)} computed', flush=True)
            elapsed = time.monotonic()-start
            runtime = 'frozen' if os.environ.get('REALDATA_TEST_EXE') else 'source'
            print(f'SH22_COMPLETE_BATCH_PASS: {backend} {runtime}, {batch_size} packages, {elapsed:.2f}s', flush=True)
            return

        # Nominal, reconstructed without ordinary DRC, and fully checked.
        # The exact bypass limit at site 0:2 still requires reconstruction.
        keys = {(0, 0), (0, 2), (0, 3), (0, 4)}
        selected = []
        for path in paths:
            dest = path.with_name('validation.csv')
            if dest in selected:
                continue
            selected.append(dest)
            with path.open(encoding='utf-8-sig', newline='') as f:
                reader = csv.reader(f)
                heading = next(reader)
                rows = []
                for row in reader:
                    if tuple(map(int, row[:2])) in keys and float(row[3]) > 0:
                        rows.append(row)
                assert len(rows) == len(keys)
            with dest.open('w', encoding='utf-8-sig', newline='') as f:
                writer = csv.writer(f)
                writer.writerow(heading)
                writer.writerows(rows)
        sample = database.with_name('sample.sqlite')
        imported = client('--import-data', dict(import_args, database=str(sample), paths=list(map(str, selected))))
        assert imported['packages'] == 4
        info = call(endpoint, 'info')['result']
        output = Path(config['output'])
        published = client('--run', dict(database=str(sample), project=config['project'], endpoint=str(endpoint),
                                         output=str(output), workers=0, memory_mb=0, retries=0,
                                         create_cells=True, compress_output=True,
                                         bypass_limits=[2.22209,2,.2], skip_drc_limits=[2.5,2,.2]))
        assert published['state'] == 'completed' and verify_crc(output)
        assert sorted(p.name for p in output.parent.iterdir()) == sorted([output.name, f'{output.stem}.xlsx', f'{output.stem}_001.txt', f'{output.stem}_Map.png'])
        lib = gdstk.read_oas(output)
        dbu = lib.precision / lib.unit
        top, = lib.top_level()
        refs = {ref.cell_name: ref for ref in top.references}
        assert len(refs) == 4
        shared, = [cell for cell in lib.cells if cell.name == 'G_COMMON']
        assert shared.get_polygons(layer=2, datatype=0), 'No unchanged SH22 fixed RDL in G_COMMON'
        die_cells = {cell.name for cell in lib.cells if cell.name.startswith('G_DIE_')}
        assert die_cells == {'G_DIE_1', 'G_DIE_2'}, die_cells
        assert all([child.cell_name for child in ref.cell.references] == ['G_COMMON', 'G_DIE_1', 'G_DIE_2'] for ref in refs.values())
        source = gdstk.read_gds(folder/'sh22.gds')
        original = source.top_level()[0].get_polygons(layer=128,datatype=0)
        with closing(sqlite3.connect(sample)) as db:
            for identity, payload, result in db.execute('select package,payload,result from packages'):
                package = json.loads(payload)
                receipt = json.loads(result)
                col = identity.split(':')[1]
                should_bypass = col in ('0','3')
                skip_drc = col == '2'
                assert receipt.get('use_nominal',False) is should_bypass
                assert receipt.get('skip_drc',False) is skip_drc
                assert receipt['fixed_rdl_drc_checked'] is not (should_bypass or skip_drc)
                if skip_drc:
                    assert receipt['drc_passed'] is None
                expected = [p-b for p,b in zip(package['position_um'], info['board_bounds_um'])]
                ref = refs[package['cell']]
                assert all(abs(a-b)<=dbu for a,b in zip(ref.origin,expected))
                if should_bypass:
                    nominal = ref.cell.get_polygons(layer=128,datatype=0)
                    assert len(original) == len(nominal) == 2
                    assert not gdstk.boolean(original,nominal,'xor',precision=dbu)
            actual_centers = {}
            for package, die, payload in db.execute('select package,die,payload from measurements'):
                actual_centers.setdefault(package, {})[die] = json.loads(payload)['actual_center_um']
            for package_id, payload, result in db.execute('select package,payload,result from packages'):
                key = json.loads(payload)['cell']
                if json.loads(result).get('use_nominal',False):
                    continue
                cell = refs[key]
                outlines = cell.get_polygons(layer=128, datatype=0)
                expected = list(actual_centers[package_id].values())
                import shapely
                actual = [list(shapely.Polygon(outline.points).centroid.coords[0]) for outline in outlines]
                assert len(actual) == len(expected) == 2
                for center in expected:
                    assert any(max(abs(a-b) for a,b in zip(center, point)) < 0.002 for point in actual), (expected, actual)
        assert all(sha256(path) == digest for path,digest in input_hash.items())
    finally:
        shutdown(endpoint, backend)
    print('SH22_POSITIONED_OAS_PASS: real measured DIE centers, varied poses, CRC, isolated Output and safe exit', flush=True)


def shutdown(endpoint, backend):
    transport = Transport(endpoint, backend=backend)
    if endpoint.exists() and transport.alive():
        descriptor = json.loads(endpoint.read_text(encoding='utf8'))
        child = psutil.Process(descriptor['pid'])
        processes = [child]
        parent = child.parent()
        frozen_server = os.environ.get('DIE_SHIFT_TEST_EXE')
        if frozen_server and parent and Path(parent.exe()).resolve() == Path(frozen_server).resolve():
            processes.append(parent)
        transport.request('app.shutdown', retries=0)
        _, alive = psutil.wait_procs(processes, timeout=60)
        assert not alive, '配套预演服务及冻结启动进程须完整退出'


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--pause':
        from threading import Event
        from RealDataAnalyse.runner import Runner
        stop = Event()
        def pause(update):
            if isinstance(update, dict) and update.get('package_count') and update.get('current'):
                stop.set()
        try:
            Runner(**json.loads(sys.argv[2]), stop=stop, progress=pause).run()
        except InterruptedError:
            pass
        else:
            raise AssertionError('没有收到安全停止回执')
    else:
        with tempfile.TemporaryDirectory(prefix='sh22-measured-') as temp:
            run_case(Path(temp).resolve())
