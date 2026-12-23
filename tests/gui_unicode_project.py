"""Run both programs on a real SH22 project under Chinese paths."""
import csv
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from tempfile import TemporaryDirectory

import gdstk
from openpyxl import Workbook

from gui_sh22_measurements import ROOT, shutdown
from die_shift_studio.oas_validation import verify_crc
from RealDataAnalyse.instances import project_endpoint
from RealDataAnalyse.projects import load_folder
from RealDataAnalyse.storage import sha256
from RealDataAnalyse.transport import Transport, default_endpoint


def run(parent, *, relocated=False, share_fixed=True):
    root = parent / '生产 验证' / '中文封装'
    source = ROOT / 'Jobs/SH22'
    workspace = root / 'RealDataAnalyse'
    template = workspace / 'Template' / '切割道 标记.oas'
    template.parent.mkdir(parents=True)
    drawing = root / '源版图（只读）.gds'
    project = root / '封装 工程.dshift.json'
    shutil.copyfile(source / 'sh22.gds', drawing)
    backend_dir = os.environ.get('SH22_DIEWARP_DIR')
    backend = 'DieWarpStudio' if backend_dir else 'DieShiftAnalyze'
    data = json.loads((source / 'SH22.dshift.json').read_bytes())
    data['gds_path'] = f'Z:/旧安装/已移除项目/{drawing.name}' if relocated else drawing.name
    project.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8' if backend_dir else 'utf-8-sig')
    manifest = {'measurement': {'scale_um': 1000}}
    if relocated:
        manifest.update(project='Z:/旧安装/已移除项目/旧工程.dshift.json',
                        template='Z:/旧安装/已移除项目/RealDataAnalyse/Template/切割道 标记.oas')
    (workspace / 'RealDataAnalyse.project.json').write_text(json.dumps(manifest, ensure_ascii=False),
                                                           encoding='utf-8-sig')

    lib = gdstk.Library()
    lib.layer_names = {(60000, 0): ('切割道', ''), (60001, 0): ('', '对准层')}
    lib.new_cell('模板顶层').add(gdstk.rectangle((11, 22), (13, 26), layer=60000),
                            gdstk.Label('对准标记：甲', (12, 24), layer=60001))
    lib.write_oas(template)
    keys = {'0:0', '0:2', '0:3', '0:4'}
    measurement_paths = []
    for die, name in (('101', '芯片甲'), ('102', '芯片乙')):
        folder = workspace / 'Excel' / name
        folder.mkdir(parents=True)
        with (source / f'RealDataAnalyse/Excel/{die}/Measurements_1.csv').open(
                encoding='utf-8-sig', newline='') as stream:
            reader = csv.reader(stream)
            heading = next(reader)
            rows = [row for row in reader if ':'.join(row[:2]) in keys and float(row[3]) > 0]
        assert len(rows) == len(keys)
        if die == '101':
            xlsx = folder / '实测 第一份.xlsx'
            book = Workbook()
            book.active.title = '实测数据'
            book.active.append(heading)
            for row in rows[:2]:
                book.active.append(row)
            book.save(xlsx)
            book.close()
            measurement_paths.append(xlsx)
            rows = rows[2:]
        path = folder / '机台 实测.csv'
        with path.open('w', encoding='utf-16' if die == '101' else 'gb18030', newline='') as stream:
            csv.writer(stream).writerows([heading, *rows])
        measurement_paths.append(path)

    config = load_folder(root, backend)
    assert {Path(row['path']) for row in config['files']} == set(measurement_paths)
    assert Path(config['template']) == template
    inputs = {p: sha256(p) for p in (drawing, template, *measurement_paths)}
    api = parent / '实时通信'
    api.mkdir()
    endpoint, request, response = (api / name for name in ('连接.json', '配置.json', '回执.json'))
    if relocated:
        endpoint = project_endpoint(project, backend)
    exe = os.environ.get('REALDATA_TEST_EXE')
    command = [exe] if exe else [sys.executable, str(ROOT / 'RealDataAnalyse/main.py')]

    def client(mode, **payload):
        app_dir = 'Z:/旧安装/已移除软件' if relocated and not backend_dir else backend_dir
        entry = default_endpoint(backend) if relocated and mode == '--import-data' else endpoint
        data = dict(payload, endpoint=str(entry), project=str(project),
                    database=config['database'], backend=backend, app_dir=app_dir)
        request.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8-sig')
        process = subprocess.run([*command, mode, str(request), '--result', str(response)], timeout=240)
        result = json.loads(response.read_bytes())
        assert process.returncode == 0, result
        return result

    output = Path(config['output'])
    try:
        imported = client('--import-data', paths=list(map(str, measurement_paths)), die_count=2, workers=2,
                          measurement=config['measurement'], profile=config['profile'])
        assert imported['packages'] == 4 and imported['skipped_packages'] == 0, imported
        assert imported['die_names'] == ['芯片甲', '芯片乙'], imported
        published = client('--run', output=str(output), workers=2, retries=0,
                           create_cells=True, compress_output=True, template=str(template),
                           result_options={'share_fixed_rdl': share_fixed})
        assert published['state'] == 'completed' and verify_crc(output), published
        assert published['chip_summary']['dies'] == 8, published
        layout = gdstk.read_oas(output)
        top, = layout.top_level()
        assert len([ref for ref in top.references if ref.cell_name.startswith('Package_')]) == 4
        assert len([ref for ref in top.references if ref.cell_name == 'G_TEMPLATE']) == 1
        assert '切割道' in layout.layer_names[(60000, 0)]
        assert '对准层' in layout.layer_names[(60001, 0)]
        marker, = top.get_labels(layer=60001, texttype=0)
        assert (marker.text, marker.origin) == ('对准标记：甲', (12.0, 24.0))
        shape, = top.get_polygons(layer=60000, datatype=0)
        assert shape.area() == 8
        if not share_fixed:
            assert all(not cell.get_polygons(layer=2, datatype=0)
                       for cell in layout.cells if cell.name.startswith('G_'))
            assert all(cell.get_polygons(layer=2, datatype=0)
                       for cell in layout.cells if cell.name.startswith('Package_'))
        assert sorted(p.name for p in output.parent.iterdir()) == sorted([output.name, f'{output.stem}_ERROR.xlsx', f'{output.stem}.xlsx', f'{output.stem}_001.txt'])
        with closing(sqlite3.connect(config['database'])) as db:
            assert db.execute("select count(*) from packages where state like 'committed%'").fetchone() == (4,)
            record, = db.execute("select value from meta where key='publish'").fetchone()
            report, = db.execute("select message from events where message like '完成报告%'").fetchone()
            assert '8 颗芯片' in report and '普通 DRC 问题' in report and '连接失败' in report
            publication = json.loads(record)
            assert publication['sha256'] == sha256(output)
            assert publication['receipt']['template_sha256'] == inputs[template]
        if not backend_dir:
            transport = Transport(endpoint)
            manual = workspace / 'Cache' / '单封装 图纸'
            manual.mkdir()
            transport.request('output.configure', {'output_directory': str(manual)})
            stop = threading.Event()
            for cmd, args in (
                ('preview.submit', {'dies': [dict(die=i, dx_um=0, dy_um=0, angle_deg=0) for i in (1, 2)]}),
                ('export.gds', {'filename': '实测 预演.gds'}),
            ):
                response = transport.request(cmd, args)
                if response['status'] == 'accepted':
                    transport.wait_task(response['task_id'], stop, 120)
            assert gdstk.read_gds(manual / '实测 预演.gds').top_level()
        assert all(sha256(p) == digest for p, digest in inputs.items())
    finally:
        shutdown(endpoint, backend)
    print('UNICODE_PROJECT_PASS', backend, 'frozen' if exe else 'source', flush=True)


if __name__ == '__main__':
    with TemporaryDirectory(prefix='dsa-unicode-') as temp:
        run(Path(temp).resolve())
