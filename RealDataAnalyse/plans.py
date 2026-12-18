"""Durable ordered plans with immutable configuration, input snapshots and owned IPC."""
from collections import Counter
from contextlib import closing, nullcontext
import copy
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid

from die_shift_studio.jobs import REALDATA_DIRECTORY, atomic_save, provision_project
from .excel import import_files
from .measurements import skips_failed_measurements
from . import quadrants
from .instances import connect
from .projects import format_templates_text, inside, split_template_spec, template_file, template_files
from .runner import Runner, nominal_limits
from .storage import Lease, completion_text, file_matches, sha256, configure_logging
from .transport import Transport, default_endpoint, normalize_backend

TERMINAL = ('completed', 'error')


def capture(config, stop):
    """Capture data now; failed captures remain reviewable red rows."""
    snapshot = copy.deepcopy(config)
    snapshot['inputs'] = []
    try:
        controls = snapshot.get('controls')
        if isinstance(controls, dict):
            controls['skip_failed_measurements'] = skips_failed_measurements(controls, legacy_default=False)
        root = Path(config['folder']).resolve()
        project = inside(root, config['project'])
        snapshot['engineering'] = json.loads(project.read_bytes())
        from .projects import resolve_project_source
        backend_id = normalize_backend(controls.get('backend')) if isinstance(controls, dict) else 'DieShiftAnalyze'
        is_diewarp = backend_id == 'DieWarpStudio'
        source = resolve_project_source(root, project, snapshot['engineering'], allow_external=is_diewarp)
        paths = [source, *(Path(p['path']).resolve() for p in config['files'] if p['enabled'])]
        measurement = snapshot.get('measurement') or {}
        if measurement.get('format') == quadrants.FORMAT:
            _, _, coordinate_paths, _ = quadrants.selected_tables(
                inside(root, measurement['root']), paths[1:], snapshot['controls']['dies'])
            paths.extend(coordinate_paths)
        if backend_id == 'LayerCompensation':
            from .rigid_backend import config_path,load_config
            layer_settings,document,_ = load_config(project)
            paths.extend([config_path(project),Path(document.path)])
            snapshot['layer_compensation'] = layer_settings
        templates = template_files(root, config.get('templates') if config.get('templates') else config.get('template'))
        if templates:
            snapshot['templates'] = [str(p) for p in templates]
            snapshot['template'] = format_templates_text(templates)
            paths.extend(templates)
        for path in dict.fromkeys(paths):
            if not (is_diewarp and path == source):
                inside(root, path)
            snapshot['inputs'].append(dict(path=str(path), sha256=sha256(path, stop), size=path.stat().st_size))
        snapshot['source'] = str(source)
    except InterruptedError:
        raise
    except Exception as exc:
        snapshot['capture_error'] = str(exc)
    return snapshot


def validate(snapshot, output, check_hash=False, stop=None):
    if snapshot.get('capture_error'):
        raise ValueError(snapshot['capture_error'])
    root = Path(snapshot['folder']).resolve()
    if not root.is_dir():
        raise ValueError('项目文件夹不存在')
    inside(root, snapshot['project'])
    target = inside(root, output)
    if target.suffix.lower() != '.oas':
        raise ValueError('输出须为项目内的.oas文件')
    if target.exists() and not target.is_file():
        raise ValueError('输出位置不是普通文件')
    controls = snapshot['controls']
    nominal_limits(controls.get('bypass_limits',(0,0,0)))
    nominal_limits(controls.get('skip_drc_limits',(0,0,0)))
    if type(controls.get('bypass_enabled',True)) is not bool:
        raise ValueError('启用忽略阈值须为布尔值')
    if type(controls.get('skip_drc_enabled',False)) is not bool:
        raise ValueError('启用忽略DRC须为布尔值')
    if type(controls.get('create_cells',True)) is not bool:
        raise ValueError('结果自动建Cell须为布尔值')
    if type(controls.get('omit_error_packages', False)) is not bool:
        raise ValueError('不输出失效封装须为布尔值')
    if controls.get('compress_output') and controls.get('result_options') is not None:
        from .result_geometry import settings
        settings(**controls['result_options'])
    if type(controls.get('compress_output',True)) is not bool:
        raise ValueError('结果图纸压缩须为布尔值')
    skips_failed_measurements(controls)
    if (not 1 <= controls['dies'] <= 10000 or not 0 <= controls['workers'] <= 64
            or (controls['memory'] != 0 and not 128 <= controls['memory'] <= 1048576)
            or not 0 <= controls['retries'] <= 10 or not 0 <= controls['timeout'] <= 86400):
        raise ValueError('任务资源参数超出范围')
    selected = [p for p in snapshot['files'] if p['enabled']]
    measurement = snapshot.get('measurement')
    supplement = snapshot.get('supplement')
    if len({p['path'] for p in selected}) != len(selected):
        raise ValueError('测量文件不得重复')
    suffixes = ('.xlsx',)
    if supplement:
        suffixes = ('.xlsx', '.csv')
        if not selected:
            raise ValueError('补充模式计划至少需选择一份输出 Excel 文件')
    elif measurement:
        from .measurements import SUFFIXES
        excel = inside(root, measurement['root'])
        if measurement.get('format') == quadrants.FORMAT:
            quadrants.selected_tables(excel, [inside(root, p['path']) for p in selected], controls['dies'])
        else:
            dies = {Path(p['path']).resolve().parent for p in selected}
            if len(dies) != controls['dies'] or any(die.parent != excel for die in dies):
                raise ValueError('计划所选测量文件须覆盖各芯片目录')
        suffixes = SUFFIXES
    elif len(selected) != controls['dies']:
        raise ValueError('所选Excel须与DIE数量一致，且不得重复')
    for item in selected:
        if Path(item['path']).suffix.lower() not in suffixes:
            raise ValueError('测量文件格式与导入模式不符')
        if not supplement:
            profile = snapshot['profile'] if snapshot.get('shared_mapping', True) else item.get('profile', snapshot['profile'])
            if not profile.get('sheet') or not isinstance(profile.get('columns'), dict) or type(profile.get('header_row')) is not int or profile['header_row'] < 1:
                raise ValueError('工作表、表头行或列映射缺失')
    if not snapshot.get('engineering') or not snapshot.get('inputs'):
        raise ValueError('没有完整的工程/输入快照')
    for item in snapshot['inputs']:
        path = inside(root, item['path'])
        if not path.is_file():
            raise ValueError(f'输入文件不存在：{path.name}')
        if check_hash and sha256(path, stop) != item['sha256']:
            raise ValueError(f'输入文件已改变：{path.name}；请重新创建计划')
    return target


class Plans:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            tables = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
            if tables and 'plan_meta' not in tables:
                raise ValueError('不是计划任务数据库，未修改文件')
            if tables:
                version = db.execute('select version from plan_meta').fetchone()
                if not version or version[0] != 1:
                    raise ValueError('不支持的计划任务数据库版本')
            db.execute('pragma journal_mode=WAL')
            db.execute('pragma synchronous=FULL')
            db.executescript('''
                create table if not exists plan_meta(version integer);
                create table if not exists plans(
                    seq integer primary key autoincrement,id text unique,folder text not null,snapshot text not null,
                    output text not null,output_key text not null,database_path text not null,
                    status text not null default 'pending',progress real not null default 0,
                    started real,ended real,message text not null default '',severity text not null default '',owned_instance text,owned_pid integer);
                create index if not exists plan_output on plans(output_key);
                create table if not exists plan_events(created real,id text,status text,message text);
            ''')
            if 'owned_birth' not in {r[1] for r in db.execute('pragma table_info(plans)')}:
                db.execute('alter table plans add column owned_birth real')
            version = db.execute('select version from plan_meta').fetchone()
            if version and version[0] != 1:
                raise ValueError('不支持的计划任务数据库版本')
            if not version:
                db.execute('insert into plan_meta values(1)')
            db.commit()

    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('pragma synchronous=FULL')
        return db

    def add(self, snapshot):
        plan_id = uuid.uuid4().hex
        root = Path(snapshot.get('folder') or self.path.parent).resolve()
        workspace = root / REALDATA_DIRECTORY
        output = workspace/'Output'/f'{root.name}.oas'
        database = workspace/'Tasks'/'Plans'/plan_id/'run.sqlite'
        with Lease(str(self.path)+'.execution'):
            with closing(self.db()) as db, db:
                db.execute('insert into plans(id,folder,snapshot,output,output_key,database_path) values(?,?,?,?,?,?)',
                       (plan_id, str(root), json.dumps(snapshot, ensure_ascii=False, allow_nan=False), str(output), os.path.normcase(str(output)), str(database)))
            self._recheck()
        return plan_id

    def get(self, plan_id):
        with closing(self.db()) as db:
            row = db.execute('select * from plans where id=?', (plan_id,)).fetchone()
        if row is None:
            raise KeyError('计划任务不存在')
        result = dict(row); result['snapshot'] = json.loads(result['snapshot'])
        return result

    def rows(self, page=0):
        with closing(self.db()) as db:
            count = db.execute('select count(*) from plans').fetchone()[0]
            rows = [dict(row) for row in db.execute('select seq,id,folder,output,status,progress,started,ended,message,severity from plans order by seq limit 200 offset ?', (page*200,))]
        return count, rows

    def update(self, plan_id, **fields):
        allowed = {'status','progress','started','ended','message','severity','owned_instance','owned_pid','owned_birth'}
        if set(fields) - allowed:
            raise ValueError('未知计划字段')
        with closing(self.db()) as db, db:
            db.execute('update plans set '+','.join(k+'=?' for k in fields)+' where id=?', (*fields.values(), plan_id))
            if 'status' in fields:
                db.execute('insert into plan_events values(?,?,?,?)', (time.time(), plan_id, fields['status'], fields.get('message', '')))

    def remove(self, plan_id):
        with Lease(str(self.path)+'.execution'):
            if self.get(plan_id)['status'] == 'running':
                raise ValueError('不能删除运行中的计划')
            with closing(self.db()) as db, db:
                db.execute('delete from plans where id=?', (plan_id,))
            self._recheck()

    def check(self, plan_id):
        row = self.get(plan_id)
        if row['status'] in ('completed', 'running', 'error', 'paused'):
            return row['severity']
        severity = ''; message = '待执行；运行时校验Excel数据'
        try:
            target = validate(row['snapshot'], row['output'])
            with closing(self.db()) as db:
                conflict = db.execute('select seq from plans where output_key=? and id<>? limit 1', (os.path.normcase(str(target)), plan_id)).fetchone()
            if conflict:
                severity = 'warning'; message = f'与第{conflict[0]}行共用输出；顺序执行，旧结果归档Cache'
            elif target.exists() and not Path(row['database_path']).is_file():
                severity = 'warning'; message = '输出已存在；成功后旧结果归档Cache，再发布新结果'
        except Exception as exc:
            severity = 'error'; message = str(exc)
        self.update(plan_id, severity=severity, message=message, status='blocked' if severity == 'error' else 'pending')
        return severity

    def recheck(self, owned=False):
        with (nullcontext() if owned else Lease(str(self.path)+'.execution')):
            self._recheck()

    def _recheck(self):
        with closing(self.db()) as db:
            ids = [row[0] for row in db.execute("select id from plans where status in ('pending','blocked')")]
        for plan_id in ids:
            self.check(plan_id)

    def retry(self, plan_id):
        with Lease(str(self.path)+'.execution'):
            row = self.get(plan_id)
            if row['status'] not in ('error', 'paused'):
                raise ValueError('只可重试失败或暂停的计划')
            self.update(plan_id, status='pending', severity='', message='等待继续', ended=None)


def materialize(row, stop):
    snapshot = row['snapshot']
    root = Path(snapshot['folder']).resolve()
    area = Path(row['output']).parent.parent
    if area != root:
        provision_project(root)
    workspace = inside(root, area/'Cache'/'Plans'/row['id'])
    workspace.mkdir(parents=True, exist_ok=True)
    source = next(item for item in snapshot['inputs'] if item['path'] == snapshot['source'])
    cache = inside(root, area/'Cache'/'Inputs'); cache.mkdir(parents=True, exist_ok=True)
    cached = cache/(source['sha256']+Path(source['path']).suffix.lower())
    if not cached.exists():
        fd, name = tempfile.mkstemp(prefix='.input-', dir=cache)
        try:
            with os.fdopen(fd, 'wb') as out, open(source['path'], 'rb') as inp:
                while chunk := inp.read(1024*1024):
                    if stop.is_set(): raise InterruptedError('已停止输入快照')
                    out.write(chunk)
                out.flush(); os.fsync(out.fileno())
            if sha256(name, stop) != source['sha256']:
                raise ValueError('图纸在快照期间发生变化')
            try: os.link(name, cached)
            except FileExistsError: pass
        finally: Path(name).unlink(missing_ok=True)
    if sha256(cached, stop) != source['sha256']:
        raise ValueError('项目内图纸快照校验失败')
    local_source = workspace/('source'+Path(source['path']).suffix.lower())
    if not local_source.exists():
        try: os.link(cached, local_source)
        except OSError: shutil.copyfile(cached, local_source)
    if sha256(local_source, stop) != source['sha256']:
        raise ValueError('任务图纸快照被修改')
    project = workspace/'engineering.dshift.json'
    if not project.exists():
        data = copy.deepcopy(snapshot['engineering'])
        data['gds_path'] = local_source.name
        data.pop('saved_results', None)
        atomic_save(project, data)
    return project


class PlanRunner:
    def __init__(self, plans, stop=None, progress=lambda _: None, trace=None):
        self.plans = plans
        self.stop = stop if stop is not None else threading.Event()
        self.progress = progress
        self.trace = trace
        self.queue_progress = None

    def run_one(self, row):
        snapshot = row['snapshot']; plan_id = row['id']; controls = snapshot['controls']
        # An older plan already froze its effective thresholds on creation.
        limits = controls.get('bypass_limits',(0,0,0)) if controls.get('bypass_enabled',True) else (0,0,0)
        skip_drc_limits = controls.get('skip_drc_limits',(0,0,0)) if controls.get('skip_drc_enabled',False) else (0,0,0)
        project = None; transport = None; owned = row.get('owned_instance')
        owned_pid = row.get('owned_pid'); owned_birth = row.get('owned_birth')
        batch_owner = None
        last_update = [0.]
        last_number = [0.]
        live_failures = 0
        live_errors = 0
        live_ws = [None, None]
        def report(value, base=25, span=60):
            nonlocal live_failures, live_errors
            if isinstance(value, dict):
                text = value.get('text','')
                if value.get('import_summary'):
                    self.progress(dict(value,text=f'计划第{row["seq"]}行 · {text}'))
                    return
                fraction = None if value.get('phase') else value.get('current',0)/max(1,value.get('total',1))
                if self.queue_progress and value.get('package_count'):
                    nf = value.get('failed_packages', 0)
                    ne = max(nf, value.get('error_packages', nf))
                    mw = value.get('min_width_um')
                    ms = value.get('min_spacing_um')
                    ws_changed = (mw is not None and mw != live_ws[0]) or (ms is not None and ms != live_ws[1])
                    if (nf, ne) != (live_failures, live_errors) or ws_changed:
                        live_failures, live_errors = nf, ne
                        if mw is not None:
                            live_ws[0] = mw
                        if ms is not None:
                            live_ws[1] = ms
                        self.queue_progress(
                            live_failures=live_failures, live_errors=live_errors,
                            min_width_um=live_ws[0], min_spacing_um=live_ws[1],
                        )
            else: text, fraction = str(value), None
            if text.startswith(('OAS', '最终提交')): base, span = 85, 14
            number = last_number[0] if fraction is None else max(last_number[0], min(99., base + span*max(0., min(1.,fraction))))
            last_number[0] = number
            now = time.monotonic()
            if now-last_update[0] >= .2:
                last_update[0] = now
                self.plans.update(plan_id, progress=number, message=text)
            self.progress(dict(text=f'计划第{row["seq"]}行 · {text}', current=number, total=100))
        self.plans.update(plan_id, status='running', started=time.time(), ended=None, severity='', message='校验计划快照')
        try:
            # A previous process may have published the OAS just before losing
            # the queue acknowledgement. Recover that receipt without recomputing.
            database = Path(row['database_path'])
            workspace = Path(row['output']).parent.parent
            if database.is_file():
                with closing(sqlite3.connect(database.as_uri()+'?mode=ro', uri=True)) as db:
                    meta = {k: json.loads(v) for k,v in db.execute('select key,value from meta')}
                record = meta.get('publish')
                if record and Path(row['output']).is_file() and file_matches(row['output'], record['sha256'], self.stop):
                    configure_logging(workspace)
                    if self.trace: self.trace.set_root(workspace)
                    return Runner(database, meta['config']['endpoint'], meta['config']['project'], row['output'],
                                  stop=self.stop, trace=self.trace, template=snapshot.get('template'),
                                  templates=snapshot.get('templates') or None, progress=report,
                                  bypass_limits=limits, skip_drc_limits=skip_drc_limits,
                                  create_cells=controls.get('create_cells',True),
                                  omit_error_packages=controls.get('omit_error_packages', False),
                                  result_options=controls.get('result_options'), compress_output=controls.get('compress_output'),
                                  backend=normalize_backend(controls.get('backend', 'DieShiftAnalyze')),
                                  app_dir=controls.get('backend_dir') or None).run()
            validate(snapshot, row['output'], check_hash=True, stop=self.stop)
            project = materialize(row, self.stop)
            configure_logging(workspace)
            if self.trace: self.trace.set_root(workspace)
            backend = normalize_backend(controls.get('backend', 'DieShiftAnalyze'))
            backend_dir = controls.get('backend_dir') or None
            endpoint = default_endpoint(backend).parent/('endpoint-plan-'+plan_id+'.json')
            def launched_callback(value):
                nonlocal transport, owned_pid, owned_birth, owned
                import psutil
                owned = None
                transport = value; owned_pid = value.process.pid
                owned_birth = psutil.Process(owned_pid).create_time()
                self.plans.update(plan_id, owned_pid=owned_pid, owned_birth=owned_birth, owned_instance=None)
            def connect_plan():
                nonlocal transport, owned
                transport, info, launched = connect(project, endpoint, self.stop, lambda message: report(message,15,10),
                                                     controls['timeout'], self.trace, exact=True, on_launch=launched_callback,
                                                     backend=backend, app_dir=backend_dir)
                if isinstance(transport, Transport):
                    from .transport import adopt_linked_backend
                    adopt_linked_backend(transport, info)
                if launched or transport.owns_descriptor(owned_pid, owned_birth):
                    owned = info['instance_id']; self.plans.update(plan_id, owned_instance=owned)
                return info
            if not database.exists():
                selected = [item for item in snapshot['files'] if item['enabled']]
                profiles = None if snapshot.get('shared_mapping',True) else {item['path']: item.get('profile',snapshot['profile']) for item in selected}
                measurement = snapshot.get('measurement')
                supplement = snapshot.get('supplement')
                geometry = None
                if measurement or supplement:
                    from .measurements import nominal_geometry
                    geometry = nominal_geometry(connect_plan())
                import_files([item['path'] for item in selected], database, controls['dies'], controls['workers'], self.stop,
                             lambda message: report(message,0,15), snapshot['profile'], profiles,
                             measurement=measurement, geometry=geometry, supplement=supplement,
                             skip_failed_measurements=skips_failed_measurements(controls))
            with closing(sqlite3.connect(database.as_uri()+'?mode=ro', uri=True)) as db:
                batch_owner = json.loads(db.execute("select value from meta where key='run_id'").fetchone()[0])
                sources = json.loads(db.execute("select value from meta where key='sources'").fetchone()[0])
                coordinate_row = db.execute("select value from meta where key='coordinate_sources'").fetchone()
                if coordinate_row:
                    sources.extend(json.loads(coordinate_row[0]))
            expected = {item['path']: item['sha256'] for item in snapshot['inputs']}
            if any(expected.get(item['path']) != item['sha256'] for item in sources):
                raise ValueError('Excel在计划校验与导入之间发生变化；请重新创建计划')
            if transport is None:
                connect_plan()
            tpl_list = snapshot.get('templates') or split_template_spec(snapshot.get('template'))
            tpl_expected = (
                {p: expected[p] for p in tpl_list if p in expected}
                if len(tpl_list) > 1
                else expected.get(tpl_list[0]) if len(tpl_list) == 1 else None
            )
            return Runner(database, endpoint, project, row['output'], controls['workers'], controls['memory'], controls['retries'],
                   controls['timeout'], self.stop, report, transport=transport, trace=self.trace,
                   bypass_limits=limits, skip_drc_limits=skip_drc_limits, on_launch=launched_callback,
                   create_cells=controls.get('create_cells',True),result_options=controls.get('result_options'), compress_output=controls.get('compress_output'),
                   omit_error_packages=controls.get('omit_error_packages', False),
                   template=snapshot.get('template'), templates=tpl_list or None, expected_template_sha256=tpl_expected,
                   backend=backend, app_dir=backend_dir).run()
        finally:
            if transport is not None and (owned or owned_pid):
                end = time.monotonic()+120
                info = None
                while time.monotonic() < end:
                    try:
                        info = transport.request('info', retries=0)['result']
                        break
                    except (OSError, EOFError, TimeoutError, json.JSONDecodeError):
                        if transport.process is not None and transport.process.poll() is not None:
                            break
                        if not transport.alive():break
                        time.sleep(.2)
                if info and (info.get('instance_id') == owned if owned else (owned_birth is not None and transport.owns_descriptor(owned_pid, owned_birth))):
                    if info.get('batch') and info.get('batch_owner') != batch_owner:
                        raise RuntimeError('实例有其他客户端批次，计划队列停止，未关闭实例')
                    if info.get('running') and not info.get('batch') and not info.get('preparing_task'):
                        raise RuntimeError('实例仍有归属未确认的任务，计划队列停止，未关闭实例')
                    transport.request('app.shutdown', retries=0)
                    while transport.alive() and time.monotonic()<end:time.sleep(.1)
                    if transport.process is not None and transport.process.poll() is None:
                        transport.process.wait(timeout=max(.1,end-time.monotonic()))
                    if transport.alive():raise RuntimeError('自动实例尚未安全退出，计划队列停止，未强杀进程')
                    from .transport import unregister_linked_backend
                    unregister_linked_backend(transport)
                elif transport.alive():
                    raise RuntimeError('自动实例启动或归属未确认，计划队列停止，未发送关闭指令')
                else:
                    from .transport import unregister_linked_backend
                    unregister_linked_backend(transport)

    def reconcile_archives(self, row):
        from .storage import Ledger
        with closing(Ledger(row['database_path'])) as ledger:
            archives = (ledger.get('publish') or {}).get('archived_outputs', {})
        if not archives:
            return
        with closing(self.plans.db()) as db:
            previous = [dict(item) for item in db.execute("select id,output,database_path from plans where status='completed' and id<>?", (row['id'],))]
        for item in previous:
            archived = archives.get(item['output'])
            if not archived or not Path(item['database_path']).is_file():
                continue
            with closing(Ledger(item['database_path'])) as ledger:
                digest = (ledger.get('publish') or {}).get('sha256')
            if digest == archived['sha256'] or (
                digest and Path(archived['path']).is_file() and file_matches(archived['path'], digest, self.stop)
            ):
                with closing(self.plans.db()) as db, db:
                    db.execute('update plans set output=?,message=? where id=?', (archived['path'], '历史结果已归档Cache；Output保留最新结果', item['id']))

    def run(self):
        totals = dict(completed=0, failed=0, skipped=0)
        chips = Counter()
        completed_failures = 0
        completed_errors = 0
        with Lease(str(self.plans.path)+'.execution'):
            # This lock proves no previous queue executor remains alive.
            with closing(self.plans.db()) as db, db:
                db.execute("update plans set status='paused',severity='warning',message='上次执行中断，可继续' where status='running'")
                last_seq = db.execute('select coalesce(max(seq),0) from plans').fetchone()[0]
                total = db.execute("select count(*) from plans where status!='completed' and seq<=?",(last_seq,)).fetchone()[0]
            completed_min_w = [None]
            completed_min_s = [None]
            def report_queue(published=False, *, live_failures=0, live_errors=0, min_width_um=None, min_spacing_um=None):
                if min_width_um is not None and (completed_min_w[0] is None or min_width_um < completed_min_w[0]):
                    completed_min_w[0] = float(min_width_um)
                if min_spacing_um is not None and (completed_min_s[0] is None or min_spacing_um < completed_min_s[0]):
                    completed_min_s[0] = float(min_spacing_um)
                self.progress(dict(current=totals['completed'], total=total,
                                   package_count=True, published=published,
                                   failed_packages=completed_failures+live_failures,
                                   error_packages=completed_errors+live_errors,
                                   min_width_um=completed_min_w[0],
                                   min_spacing_um=completed_min_s[0]))
            self.queue_progress = report_queue
            report_queue(published=total==0)
            self.plans.recheck(owned=True)
            seq = 0
            while not self.stop.is_set():
                with closing(self.plans.db()) as db:
                    item = db.execute('select id,seq from plans where seq>? and seq<=? order by seq limit 1', (seq,last_seq)).fetchone()
                if item is None: break
                plan_id, seq = item
                row = self.plans.get(plan_id)
                if row['status'] == 'completed': continue
                if row['status'] == 'error' or row['severity'] == 'error':
                    totals['skipped'] += 1; continue
                try:
                    summary=self.run_one(row) or {}
                    self.reconcile_archives(row)
                except InterruptedError as exc:
                    self.plans.update(plan_id, status='paused', severity='warning', ended=time.time(), message=str(exc))
                    break
                except Exception as exc:
                    self.plans.update(plan_id, status='error', severity='error', ended=time.time(), message=str(exc))
                    totals['failed'] += 1
                    report_queue()
                    self.progress(str(exc))
                    if '队列停止' in str(exc): break
                else:
                    serious = summary.get('error2_rectangles', 0)
                    ordinary = summary.get('error_rectangles', 0) - serious
                    self.plans.update(plan_id, status='completed', severity='', progress=100, ended=time.time(),
                                      message=f'OAS已校验并提交 · 含问题{summary.get("issue_packages",0)}封装 · '
                                              f'ERROR {ordinary} · ERROR2 {serious} · FAIL {summary.get("failed_packages",0)}封装')
                    totals['completed'] += 1
                    chips.update(summary.get('chip_summary', {}))
                    completed_failures += summary.get('failed_packages',0)
                    completed_errors += max(summary.get('failed_packages',0), summary.get('issue_packages',0))
                    report_queue(totals['completed']==total)
        self.queue_progress = None
        state = 'paused' if self.stop.is_set() else ('completed_with_errors' if totals['failed'] or totals['skipped'] else 'completed')
        if state != 'paused':
            report = (f'本次计划任务完成报告 · 完成 {totals["completed"]} 项，失败 {totals["failed"]} 项，'
                      f'跳过 {totals["skipped"]} 项\n' + completion_text(chips))
            self.progress(report)
            logging.getLogger('RealDataAnalyse').info('%s', report)
        return dict(state=state, chip_summary=dict(chips), **totals)
