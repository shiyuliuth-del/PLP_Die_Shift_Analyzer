"""Real SH22 panel import, six representative placements, and cold resume over IPC."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing

from gui_sh22_measurements import ROOT, shutdown

import gdstk
from shapely.geometry import Polygon
from die_shift_studio.oas_validation import verify_crc
from RealDataAnalyse.projects import load_folder
from RealDataAnalyse.quadrants import FORMAT, inputs
from RealDataAnalyse.storage import sha256


def check(root):
    folder = root / 'SH22'
    shutil.copytree(ROOT / 'Jobs/SH22_四象限验证', folder)
    backend_dir = os.environ.get('SH22_DIEWARP_DIR')
    backend = 'DieWarpStudio' if backend_dir else 'DieShiftAnalyze'
    config = load_folder(folder, backend)
    assert config['measurement']['format'] == FORMAT and len(config['files']) == 8
    assert Path(config['template']).name == 'MOBAN_NoSide.gds'
    sidecars, csv_files = inputs(config['measurement']['root'])
    sources = {path: sha256(path) for path in (*sidecars, *csv_files.values(), Path(config['template']))}
    endpoint, result, request = (root / name for name in ('endpoint.json', 'result.json', 'request.json'))
    database, output = Path(config['database']), Path(config['output'])
    exe = os.environ.get('REALDATA_TEST_EXE')
    command = [exe] if exe else [sys.executable, str(ROOT / 'RealDataAnalyse/main.py')]

    def client(mode, arguments):
        request.write_text(json.dumps(arguments), encoding='utf8')
        process = subprocess.run(command + [mode, str(request), '--result', str(result)], timeout=240)
        response = json.loads(result.read_text(encoding='utf8'))
        assert process.returncode == 0, response
        return response

    try:
        imported = client('--import-data', dict(paths=[row['path'] for row in config['files']],
                           die_count=2, workers=4, measurement=config['measurement'],
                           database=str(database), endpoint=str(endpoint), project=config['project'],
                           backend=backend, app_dir=backend_dir))
        summary = imported['board_summary']
        assert imported['packages'] == 22808 and imported['skipped_packages'] == 7720, imported
        assert summary['grid_sites'] == 30528 and summary['sites_without_chips'] == 7720
        assert summary['successful_sites'] == 22799 and summary['partially_successful_sites'] == 3
        assert summary['failed_sites'] == 6 and summary['substitute_chips'] == 15
        assert summary['successful_chips'] == {'101': 22800, '102': 22801}
        assert summary['theoretical_chips'] == summary['reference_points'] == 61056
        assert summary['reference_max_um'] < .137 and summary['pkg_center_max_axis_delta_um'] < .11
        with closing(sqlite3.connect(database)) as db, db:
            global_row, global_col, center, listed = db.execute(
                "select board_row,board_col,pkg_center_mm,listed_chips from board_sites where package='4:71:0'").fetchone()
            assert (global_row, global_col) == (143,106) and json.loads(listed) == []
            assert max(abs(a-b) for a,b in zip(json.loads(center), (7.1138,-245.4454))) < .00005
            subset = ['4:37:70', '2:56:55', '3:30:45']
            for q in (1, 2, 3):
                subset.append(db.execute("select package from packages where package like ? order by seq limit 1",
                                         (f'{q}:%',)).fetchone()[0])
            placeholders = ','.join('?' for _ in subset)
            bulk = database.with_name('bulk.sqlite') if os.environ.get('SH22_QUADRANTS_BULK') else None
            if bulk:
                with closing(sqlite3.connect(bulk)) as baseline:
                    db.backup(baseline)
                    with baseline:
                        baseline.execute('delete from packages where seq>300')
                        baseline.execute("update meta set value='300' where key='count'")
                        baseline.execute("update meta set value=? where key='run_id'",
                                         (json.dumps(uuid.uuid4().hex),))
            db.execute(f'delete from packages where package not in ({placeholders})', subset)
            db.execute("update meta set value=? where key='count'", (str(len(subset)),))
            packed = {
                identity: json.loads(payload) for identity, payload in
                db.execute('select package,payload from packages')
            }
            assert len(packed) == 6
            example = packed['4:37:70']
            for die, expected in zip(example['dies'], ((15.600179,-6.599576,-.0578),
                                                      (24.400071,-2.599337,-.2096))):
                assert max(abs(die[key] - value) for key, value in zip(('dx_um','dy_um','angle_deg'),expected)) < 1e-6
            assert max(abs(a-b) for a,b in zip(example['position_um'], (163519.132439,-133175.751452))) < 1e-6
        print('SH22_QUADRANT_IMPORT_PASS', backend, summary, flush=True)

        args = dict(database=str(database), project=config['project'], endpoint=str(endpoint),
                    output=str(output), template=config['template'], workers=1, retries=0,
                    create_cells=True, compress_output=True, backend=backend, app_dir=backend_dir)
        pause = not os.environ.get('SH22_QUADRANTS_NO_PAUSE')
        if pause and exe:
            args['app_dir'] = str(Path(os.environ['DIE_SHIFT_TEST_EXE']).parent)
        start = time.monotonic()
        saved = {}
        if pause:
            helper = ROOT / 'tests/gui_sh22_measurements.py'
            subprocess.run([sys.executable, str(helper), '--pause', json.dumps(args)], check=True, timeout=180)
            with closing(sqlite3.connect(database)) as db:
                saved = dict(db.execute("select seq,task from packages where state in ('saved','saved_with_issues')"))
            assert 0 < len(saved) < len(subset) and not output.exists(), saved
            shutdown(endpoint, backend)
            args['app_dir'] = backend_dir
        outcome = client('--run', args)
        assert outcome['state'] == 'completed' and verify_crc(output), outcome
        assert outcome.get('yield_excel') and Path(outcome['yield_excel']).is_file() and len(outcome.get('txt_maps') or ()) == 4
        assert outcome.get('map_image') and Path(outcome['map_image']).is_file()
        expected_out = [output.name, Path(outcome['yield_excel']).name, Path(outcome['map_image']).name, *(Path(p).name for p in outcome['txt_maps'])]
        assert sorted(p.name for p in output.parent.iterdir()) == sorted(expected_out)
        with closing(sqlite3.connect(database)) as db:
            committed = dict(db.execute("select seq,task from packages where state in ('committed','committed_with_issues')"))
        assert len(committed) == len(subset) and all(committed[seq] == task for seq, task in saved.items())
        lib = gdstk.read_oas(output)
        top, = lib.top_level()
        refs = {ref.cell_name: ref for ref in top.references}
        for payload in packed.values():
            ref = refs[payload['cell']]
            bounds = ref.get_polygons(layer=127, datatype=0)[0].bounding_box()
            assert max(abs(a-b) for a,b in zip(bounds[0], payload['position_um'])) < .002
            outlines = ref.get_polygons(layer=128, datatype=0)
            actual = [Polygon(outline.points).centroid.coords[0] for outline in outlines]
            for pose in payload['dies']:
                target = (ref.origin[0]+pose['rotation_center_um'][0]+pose['dx_um'],
                          ref.origin[1]+pose['rotation_center_um'][1]+pose['dy_um'])
                assert any(max(abs(a-b) for a,b in zip(point,target)) < .002 for point in actual), (actual,target)
        import klayout.db as kdb
        template_layout, output_layout = kdb.Layout(), kdb.Layout()
        template_layout.read(config['template'])
        output_layout.read(str(output))
        assert template_layout.dbu == output_layout.dbu
        layer = kdb.LayerInfo(2, 1)
        expected = kdb.Region(template_layout.top_cell().begin_shapes_rec(template_layout.layer(layer)))
        observed = kdb.Region(output_layout.top_cell().begin_shapes_rec(output_layout.layer(layer)))
        assert not expected.is_empty() and (expected ^ observed).is_empty()
        assert all(sha256(path) == digest for path,digest in sources.items())
        print(f'SH22_QUADRANT_OAS_PASS {backend} · {len(packed)} packages · {len(saved)} reused · '
              f'{time.monotonic()-start:.2f}s · {outcome}', flush=True)
        if bulk:
            response = client('--run', dict(args, database=str(bulk), workers=4, create_cells=False,
                                           bypass_limits=[1000,1000,360],
                                           result_options=dict(angle=.1, edge=True, area=1., compact=True, level=9)))
            assert response['state']=='completed' and verify_crc(output)
            with closing(sqlite3.connect(bulk)) as db:
                segments = json.loads(db.execute("select value from meta where key='sealed_segments'").fetchone()[0])
                assert len(segments)>=2 and sum(s['receipt']['cells'] for s in segments)==300
                assert db.execute("select count(*) from packages where state='committed'").fetchone()==(300,)
            layout = gdstk.read_oas(output)
            assert not any(cell.name.startswith('Package_') for cell in layout.cells)
            assert len(layout.top_level()[0].get_polygons(layer=127,datatype=0))==300
            print('SH22_QUADRANT_BULK_PASS', backend, len(segments), 'segments, 300 placements, flat OAS', flush=True)
    finally:
        shutdown(endpoint, backend)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='sh22-quadrants-') as temp:
        check(Path(temp).resolve())
