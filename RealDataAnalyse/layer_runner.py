"""LayerCompensation-only coordinator: one panel, native per-layer cells."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import closing
from pathlib import Path
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import uuid

from .storage import GlobalRunQueue, Ledger, Lease, dumps, sha256
from .instances import connect


def publish_panel(stage, output, source_report, stop):
    """Publish the stable report and restore its predecessor on OAS failure."""
    folder = output.parent / (output.stem + '_reports')
    folder.mkdir(exist_ok=True)
    report = folder / 'compensation.csv'
    with tempfile.TemporaryDirectory(prefix='.compensation-', dir=folder) as work:
        pending, backup = Path(work)/'new.csv', Path(work)/'old.csv'
        shutil.copy2(source_report, pending)
        if report.exists():
            shutil.copy2(report, backup)
        if stop.is_set():
            raise InterruptedError('分层补偿已取消，原图纸和报告均未替换。')
        os.replace(pending, report)
        try:
            os.replace(stage, output)
        except OSError as exc:
            if backup.exists():
                os.replace(backup, report)
            else:
                report.unlink(missing_ok=True)
            raise OSError(f'分层补偿图纸保存失败，旧图纸和报告已保留。请检查写入权限及文件占用。{exc}') from exc
    return report


class LayerRunner:
    def __init__(self, database, endpoint, project, output, workers=0, memory_mb=0, retries=3, timeout=0,
                 stop=None, progress=lambda _: None, transport=None, trace=None, template=None,
                 expected_template_sha256=None, on_launch=None, app_dir=None, **unused):
        self.database = Path(database).resolve()
        self.project = str(Path(project).resolve())
        self.output = Path(output).resolve()
        self.endpoint = str(Path(endpoint).resolve())
        if self.output.suffix.lower() != '.oas' or not self.output.is_relative_to(Path(self.project).parent):
            raise ValueError('分层 Cell 输出须为项目文件夹内的 .oas 文件')
        self.workers, self.memory_mb, self.retries, self.timeout = workers, memory_mb, retries, timeout
        self.stop = stop if stop is not None else threading.Event()
        self.progress = progress
        self.transport = transport
        self.trace = trace
        self.app_dir = app_dir
        self.on_launch = on_launch
        self.template = str(Path(template).resolve()) if template else None
        self.template_sha = expected_template_sha256
        self.ledger = None
        self._elapsed_base = 0.0
        self._run_started = None
        self._stage = (1, 6, '核对配置与输入')

    TOTAL_STAGES = 6

    def set_stage(self, index, title, detail=None):
        self._stage = (index, self.TOTAL_STAGES, title)
        label = f'[{index}/{self.TOTAL_STAGES}] {title}'
        text = f'{label} · {detail}' if detail else label
        if self.ledger is not None:
            self.ledger.event(text)
        self.progress(dict(phase=True, stage_index=index, stage_total=self.TOTAL_STAGES, text=text))

    def _stage_prefix(self):
        idx, total, title = self._stage
        return f'[{idx}/{total}] {title}'

    def _current_elapsed(self):
        if self._run_started is None:
            return round(self._elapsed_base, 2)
        return round(self._elapsed_base + max(0.0, time.monotonic() - self._run_started), 2)

    def note(self, text):
        tagged = str(text) if str(text).startswith('[') else f'{self._stage_prefix()} · {text}'
        if self.ledger is not None:
            self.ledger.event(tagged)
        self.progress(tagged)

    def cancel_owned(self, owner):
        t = self.transport
        fresh = threading.Event()
        info = t.request('info', stop=fresh, retries=0)['result']
        if not info.get('batch'):
            return
        if info.get('batch_owner') != owner:
            raise ValueError('服务正在计算其他任务')
        t.request('compute.cancel', stop=fresh, retries=0)
        until = time.monotonic() + 120
        while time.monotonic() < until:
            if not t.request('info', stop=fresh, retries=0)['result'].get('batch'):
                return
            time.sleep(.1)
        raise TimeoutError('服务仍在安全停止，旧图纸未替换')

    def run(self):
        if not self.database.is_file():
            raise FileNotFoundError('任务数据库不存在')
        self.output.parent.mkdir(parents=True, exist_ok=True)
        cache = self.output.parent.parent / 'Cache' if self.output.parent.name.lower() == 'output' else self.output.parent / 'Cache'
        locks = cache / 'Locks'
        locks.mkdir(parents=True, exist_ok=True)
        key = self.output.parent if self.output.parent.name.lower() == 'output' else self.output
        lock = locks / hashlib.sha256(os.path.normcase(str(key)).encode()).hexdigest()
        owner = uuid.uuid4().hex
        directory = cache / 'LayerCells' / owner
        directory.mkdir(parents=True)
        with Lease(str(self.database) + '.layer-native'), Lease(lock), closing(Ledger(self.database)) as ledger:
            self.ledger = ledger
            self._elapsed_base = float(ledger.get('elapsed_seconds', 0.0) or 0.0)
            self._run_started = time.monotonic()
            self.set_stage(1, '核对配置与输入', '校验任务账本与测量文件')
            total = ledger.get('count', 0)
            if not total:
                raise ValueError('任务没有完整导入的封装')
            for source in [*ledger.get('sources', []), *ledger.get('coordinate_sources', [])]:
                if sha256(source['path'], self.stop) != source['sha256']:
                    raise ValueError('测量文件已改变，请重新导入')
            self.set_stage(2, '排队与连接后端', '等待计算队列并连接分层补偿服务')
            finished = False
            abort = threading.Event()
            with GlobalRunQueue(role='compute', stop=self.stop, progress=self.progress):
                t, info, launched = connect(self.project, self.endpoint, self.stop, self.progress, self.timeout,
                                            trace=self.trace, backend='LayerCompensation', app_dir=self.app_dir,
                                            on_launch=self.on_launch)
                self.transport = t
                self.endpoint = str(t.endpoint)
                if not info.get('capabilities', {}).get('native_layer_cells'):
                    raise ValueError('请重启分层补偿外部服务以启用分层 Cell 整板输出')
                if info['die_count'] != ledger.get('die_count'):
                    raise ValueError('任务 DIE 数量与工程不符')
                from .measurements import nominal_geometry
                nominal = ledger.get('nominal_geometry')
                if nominal is not None and nominal != nominal_geometry(info):
                    raise ValueError('任务封装原点或 DIE 中心已改变，请重新导入')
                if Path(info['source']).resolve() == self.output:
                    raise ValueError('输出不能覆盖源图纸')
                if info.get('batch'):
                    raise ValueError('外部服务已有活动任务')
                previous = sha256(self.output, self.stop) if self.output.exists() else None
                ledger.set('layer_native', dict(run_id=owner, session_identity=info['session_identity'],
                                                output=str(self.output), output_mode='per_layer_cells'))
                ledger.set('state', 'running')
                ledger.set('display_progress', [0, 0])
                with ledger.db:
                    ledger.db.execute("update packages set state='pending',task=null,result=null")
                args = dict(filename='Panel_' + owner + '.oas', client_id=owner,
                            output_policy='retain_best_candidate', output_mode='per_layer_cells')
                if self.template:
                    root = Path(self.project).parent
                    if not Path(self.template).is_relative_to(root):
                        raise ValueError('模板须位于项目文件夹内')
                    digest = sha256(self.template, self.stop)
                    if self.template_sha and digest != self.template_sha:
                        raise ValueError('模板已改变')
                    args.update(template_path=self.template, template_sha256=digest)
                t.request('output.configure', dict(output_directory=str(directory), max_threads=self.workers,
                                                   max_memory_mb=self.memory_mb), stop=self.stop)
                begin = t.request('batch.begin', args, stop=self.stop)['result']
                batch = begin['batch_id']
                if begin.get('output_mode') != 'per_layer_cells' or begin.get('segmented_output') is not False:
                    self.cancel_owned(owner)
                    raise ValueError('外部服务未确认整板分层 Cell 输出')
                window = max(1, min(16, begin['queue_limit']))
                completed = failed = rectangles = edge_rectangles = 0
                self.set_stage(3, '批量计算封装', f'分层 Cell 整板 · {total} 封装 · {begin["threads"]} 进程')

                def calculate(raw):
                    payload = json.loads(raw)
                    payload.pop('measured_max', None)
                    payload.pop('use_nominal', None)
                    payload.pop('skip_drc', None)
                    reply = t.request('batch.submit', dict(payload, batch_id=batch), stop=abort, retries=self.retries)
                    result = t.wait_task(reply['task_id'], abort, self.timeout)
                    if result.get('cell') != payload['cell'] or result.get('output_mode') != 'per_layer_cells':
                        raise ValueError('分层补偿回执不匹配')
                    return reply['task_id'], result

                try:
                    with closing(ledger.db.execute('select seq,payload from packages order by seq')) as cursor, ThreadPoolExecutor(max_workers=window) as pool:
                        pending = {}
                        exhausted = False
                        pending_rows = []
                        last_flush = time.monotonic()
                        flush_batch = max(8, min(32, window))

                        def flush_rows():
                            nonlocal last_flush
                            if not pending_rows:
                                return
                            with ledger.db:
                                ledger.db.executemany('update packages set state=?,task=?,result=? where seq=?', pending_rows)
                                ledger.db.execute(
                                    'insert or replace into meta(key,value) values(?,?),(?,?)',
                                    ('display_progress', dumps([completed, failed]),
                                     'elapsed_seconds', dumps(self._current_elapsed())),
                                )
                            pending_rows.clear()
                            last_flush = time.monotonic()

                        try:
                            while pending or not exhausted:
                                if self.stop.is_set():
                                    raise InterruptedError('已停止整板计算，旧图纸未替换')
                                while not exhausted and len(pending) < window:
                                    row = cursor.fetchone()
                                    if row is None:
                                        exhausted = True
                                        break
                                    seq, raw = row
                                    pending[pool.submit(calculate, raw)] = seq
                                done = wait(pending, timeout=.1, return_when=FIRST_COMPLETED).done if pending else []
                                for future in done:
                                    seq = pending.pop(future)
                                    task, result = future.result()
                                    completed += 1
                                    failed += result['failed_packages']
                                    rectangles += result['error_rectangles']
                                    edge_rectangles += result['error2_rectangles']
                                    state = 'computed' if result['feasible'] else 'computed_with_issues'
                                    pending_rows.append((state, task, dumps(result), seq))
                                    self.progress(dict(
                                        current=completed, total=total, package_count=True, published=False,
                                        failed_packages=failed, error_packages=failed,
                                        elapsed_seconds=self._current_elapsed(),
                                        text=f'已完成 {completed} / {total}',
                                        stage=self._stage_prefix(),
                                    ))
                                if pending_rows and (len(pending_rows) >= flush_batch or time.monotonic() - last_flush >= .25 or not pending):
                                    flush_rows()
                            flush_rows()
                        except BaseException:
                            abort.set()
                            self.cancel_owned(owner)
                            raise
                    if completed != total:
                        raise ValueError('整板封装数量不一致')
                    self.set_stage(4, '生成整板分层 Cell 图纸', f'正在写出 {total} 封装分层 Cell OAS')
                    answer = t.request('batch.end', dict(batch_id=batch), stop=self.stop)
                    receipt = t.wait_task(answer['task_id'], self.stop, self.timeout)
                    if receipt['cells'] != total or receipt['failed_packages'] != failed:
                        raise ValueError('整板完成回执不匹配')
                    stage = Path(receipt['path']).resolve()
                    if stage.parent != directory or receipt.get('segmented_output') is not False:
                        raise ValueError('整板输出路径或模式不符')
                except BaseException:
                    abort.set()
                    self.cancel_owned(owner)
                    try:
                        ledger.set('elapsed_seconds', self._current_elapsed())
                    except Exception:
                        pass
                    ledger.set('state', 'interrupted' if self.stop.is_set() else 'error')
                    raise
            # Compute queue lock released; publish under finalize lock so the next instance can compute!
            try:
                with GlobalRunQueue(role='finalize', stop=self.stop, progress=self.progress):
                    self.set_stage(5, '原子替换与报告发布', '核对目标图纸并发布结果与补偿报告')
                    if self.stop.is_set():
                        raise InterruptedError('已停止发布，旧图纸未替换')
                    current = sha256(self.output, self.stop) if self.output.exists() else None
                    if current != previous:
                        raise ValueError('目标图纸在计算期间被修改，未覆盖')
                    report = publish_panel(stage, self.output, receipt['compensation_report'], self.stop)
                    finished = True
                    with ledger.db:
                        ledger.db.execute("update packages set state=case when state='computed_with_issues' then 'committed_with_issues' else 'committed' end")
                    for key_name, value in dict(
                        state='completed', failed_packages=failed, issue_packages=failed,
                        error_rectangles=rectangles, error2_rectangles=edge_rectangles,
                        nominal_packages=0, elapsed_seconds=self._current_elapsed(),
                    ).items():
                        ledger.set(key_name, value)
                    ledger.set('layer_native_output', dict(
                        output=str(self.output), compensation_report=str(report), output_mode='per_layer_cells',
                    ))
                    stats = ledger.completion_counts()
                    self.set_stage(6, '本轮任务完成', f'共 {total} 封装 · 整板图纸已保存')
                    self.progress(dict(
                        current=total, total=total, package_count=True, published=True,
                        failed_packages=failed, error_packages=failed,
                        elapsed_seconds=self._current_elapsed(),
                        text=f'已完成 {total} / {total}',
                        stage=self._stage_prefix(),
                    ))
                    return dict(
                        state='completed', output=str(self.output), chip_summary=stats,
                        failed_packages=failed, issue_packages=failed,
                        error_rectangles=rectangles, error2_rectangles=edge_rectangles,
                        compensation_report=str(report), output_mode='per_layer_cells',
                    )
            finally:
                try:
                    ledger.set('elapsed_seconds', self._current_elapsed())
                except Exception:
                    pass
                if not finished:
                    ledger.set('state', 'interrupted' if self.stop.is_set() else 'error')
