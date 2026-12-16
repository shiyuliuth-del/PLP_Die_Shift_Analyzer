"""Durable, bounded-memory run ledger. No executable serialization."""
import hashlib
from contextlib import closing
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sqlite3
import time
import uuid


def dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def sha256(path, stop=None):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        if stop is None and hasattr(hashlib, 'file_digest'):
            return hashlib.file_digest(stream, 'sha256').hexdigest()
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            if stop is not None and stop.is_set():
                raise InterruptedError('已停止文件校验')
            h.update(chunk)
    return h.hexdigest()


def copy_and_sha256(source, destination, stop=None):
    """Copy a file in 8 MB chunks while computing its SHA-256 in one streaming pass."""
    h = hashlib.sha256()
    with Path(source).open('rb') as src, Path(destination).open('wb') as dst:
        for chunk in iter(lambda: src.read(8 * 1024 * 1024), b''):
            if stop is not None and stop.is_set():
                raise InterruptedError('已停止归档旧结果')
            dst.write(chunk)
            h.update(chunk)
    return h.hexdigest()


def file_stamp(path):
    """Fast O(1) file metadata stamp (size + mtime_ns) without reading file contents."""
    st = Path(path).stat()
    return f'file:{st.st_size}:{st.st_mtime_ns}'


def file_matches(path, token, stop=None):
    """Verify a path matches either a fast file_stamp or legacy SHA-256 token."""
    p = Path(path)
    if not p.is_file():
        return False
    if not token:
        return p.stat().st_size > 0
    if isinstance(token, str) and token.startswith('file:'):
        try:
            return file_stamp(p) == token
        except OSError:
            return False
    return sha256(p, stop) == token


def archive_file(source, destination, stop=None):
    """Fast archive without hashing: O(1) hardlink when on same volume, else 8 MB chunk copy."""
    src = Path(source)
    dst = Path(destination)
    dst.parent.mkdir(parents=True, exist_ok=True)
    st = src.stat()
    stamp = f'file:{st.st_size}:{st.st_mtime_ns}'
    tmp = dst.with_suffix(dst.suffix + '.copying')
    tmp.unlink(missing_ok=True)
    try:
        try:
            os.link(src, tmp)
        except OSError:
            with src.open('rb') as fin, tmp.open('wb', buffering=4 * 1024 * 1024) as fout:
                for chunk in iter(lambda: fin.read(8 * 1024 * 1024), b''):
                    if stop is not None and stop.is_set():
                        raise InterruptedError('已停止归档旧结果')
                    fout.write(chunk)
            try:
                os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            except OSError:
                pass
        os.replace(tmp, dst)
        return stamp
    finally:
        tmp.unlink(missing_ok=True)


def read_task_metadata(path):
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        return {key: json.loads(value) for key, value in db.execute('select key,value from meta')}


def completion_text(stats):
    lines = [
        f'输出 {stats["packages"]} 个封装，共 {stats["dies"]} 颗芯片',
        f'普通 DRC 问题 {stats["drc_dies"]} 颗芯片，连接失败 {stats["failed_dies"]} 颗芯片，'
        f'FAIL {stats["failed_packages"]} 个封装',
        f'原图直出 {stats["nominal_packages"]} 个封装，未做普通 DRC 检查 {stats["unchecked_dies"]} 颗芯片，'
        f'导入时跳过 {stats["skipped_packages"]} 个封装',
    ]
    if stats['unknown_drc_packages'] or stats['unknown_failed_packages']:
        lines.append(f'无法归属到具体芯片的封装：DRC {stats["unknown_drc_packages"]}，'
                     f'连接失败 {stats["unknown_failed_packages"]}')
    return '\n'.join(lines)


class Lease:
    """OS lifetime lock, automatically released after process death."""
    def __init__(self, path):
        self.file = open(str(path) + '.lock', 'a+b')
        try:
            # Windows byte locks also prohibit a competing write before locking.
            self.file.seek(0, 2)
            if self.file.tell() == 0:
                self.file.write(b'0')
                self.file.flush()
            self.file.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise RuntimeError('其他 RealDataAnalyse 正在使用此任务或输出文件') from None

    def close(self):
        self.file.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def default_queue_lock_path(role='compute'):
    base = Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local' / 'state'))
    folder = base / 'RealDataAnalyse' / 'locks'
    folder.mkdir(parents=True, exist_ok=True)
    name = 'global-finalize' if role == 'finalize' else 'global-compute'
    return folder / name


def is_lock_held(path):
    """Non-blocking probe indicating whether another process currently holds a Lease on path."""
    target = Path(path)
    lock_file = Path(str(target) + '.lock')
    if not lock_file.exists():
        return False
    try:
        with Lease(target):
            return False
    except RuntimeError:
        return True
    except OSError:
        return False


class GlobalRunQueue:
    """Machine-wide staged cooperative OS file lock so compute and finalize phases can overlap safely."""
    def __init__(self, path=None, *, role='compute', stop=None, progress=None, label=None):
        self.role = role
        self.path = Path(path) if path is not None else default_queue_lock_path(role)
        self.stop = stop
        self.progress = progress
        if label is None:
            label = ('其他 RealDataAnalyse 实例正在整理或保存最终图纸'
                     if role == 'finalize' else '其他 RealDataAnalyse 实例正在批量计算封装')
        self.label = label
        self._lease = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        notified = False
        while True:
            if self.stop is not None and self.stop.is_set():
                raise InterruptedError('用户停止')
            try:
                self._lease = Lease(self.path)
                if notified and self.progress:
                    ready_text = ('排队结束 · 已获取保存资源，开始整理与输出图纸'
                                  if self.role == 'finalize' else '排队结束 · 已获取计算资源，开始继续运行')
                    self.progress(ready_text)
                return self
            except RuntimeError:
                if not notified:
                    notified = True
                    if self.progress:
                        self.progress(dict(phase=True, text=f'自动排队等待中 · {self.label}，完成后将自动开始'))
                if self.stop is not None:
                    if self.stop.wait(.5):
                        raise InterruptedError('用户停止')
                else:
                    time.sleep(.5)

    def __exit__(self, *args):
        if self._lease is not None:
            self._lease.close()
            self._lease = None


class Ledger:
    def __init__(self, path):
        self.path = Path(path).resolve()
        existing = self.path.exists()
        self.db = sqlite3.connect(self.path, timeout=30)
        if existing:
            try:
                schema = self.db.execute("select value from meta where key='schema'").fetchone()
                run_id = self.db.execute("select value from meta where key='run_id'").fetchone()
                if not schema or json.loads(schema[0]) != 1 or not run_id:
                    raise ValueError('Invalid ledger metadata')
                uuid.UUID(hex=json.loads(run_id[0]))
            except (sqlite3.Error, ValueError, TypeError, AttributeError):
                self.db.close()
                raise ValueError('不是受支持的RealDataAnalyse任务数据库；未修改所选文件') from None
        self.db.execute('pragma journal_mode=WAL')
        self.db.execute('pragma synchronous=FULL')
        self.db.executescript('''
            create table if not exists meta(key text primary key, value text not null);
            create table if not exists measurements(
                package text, die integer, x real, y real, payload text, source text, row_number integer,
                primary key(package,die));
            create table if not exists packages(
                seq integer primary key, package text unique, cell text unique,
                payload text, state text default 'pending', task text, result text);
            create table if not exists events(
                seq integer primary key, created real, level text, message text);
            create index if not exists package_state on packages(state);
        ''')
        if self.get('schema') is None:
            self.set('schema', 1)
            self.set('run_id', uuid.uuid4().hex)
        if self.get('schema') != 1:
            raise ValueError('不支持的任务数据库版本')

    def get(self, key, default=None):
        row = self.db.execute('select value from meta where key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute('insert or replace into meta values(?,?)', (key, dumps(value)))

    def store_receipts(self, rows, counts, *, reset=False, keep_sealing=False):
        with self.db:
            if reset:
                if keep_sealing:
                    self.db.execute("update packages set state='pending',task=null,result=null where state not in ('pending','saved','saved_with_issues','sealing','sealing_with_issues')")
                else:
                    self.db.execute("update packages set state='pending',task=null,result=null where state not in ('pending','saved','saved_with_issues')")
            self.db.executemany('update packages set state=?,task=?,result=? where seq=?', rows)
            self.db.executemany('insert or replace into meta values(?,?)',
                                ((key, dumps(value)) for key, value in counts.items()))

    def mark_sealing(self, seqs):
        if not seqs:
            return
        with self.db:
            self.db.executemany(
                "update packages set state=case when state='computed_with_issues' then 'sealing_with_issues' else 'sealing' end "
                "where seq=? and state in ('computed','computed_with_issues')",
                ((seq,) for seq in seqs),
            )

    def seal_segment(self, segments, completed, failed, *, seqs=None):
        with self.db:
            if seqs is not None:
                self.db.executemany(
                    "update packages set state=case when state in ('computed_with_issues','sealing_with_issues') "
                    "then 'saved_with_issues' else 'saved' end "
                    "where seq=? and state in ('computed','computed_with_issues','sealing','sealing_with_issues')",
                    ((seq,) for seq in seqs),
                )
            else:
                self.db.execute("update packages set state=case when state='computed_with_issues' then 'saved_with_issues' else 'saved' end where state in ('computed','computed_with_issues')")
            self.db.executemany('insert or replace into meta values(?,?)',
                                [('sealed_segments', dumps(segments)),
                                 ('display_progress', dumps([completed, failed]))])

    def event(self, message, level='INFO'):
        with self.db:
            self.db.execute('insert into events(created,level,message) values(?,?,?)', (time.time(), level, message))
        logging.getLogger('RealDataAnalyse').log(getattr(logging, level), message)

    def counts(self):
        return dict(self.db.execute('select state,count(*) from packages group by state'))

    def completion_counts(self):
        from die_shift_studio.measured_issues import summarize_dies

        die_count = self.get('die_count', 0)
        stats = dict(packages=0, dies=0, drc_dies=0, failed_dies=0, unchecked_dies=0,
                     unknown_drc_packages=0, unknown_failed_packages=0,
                     failed_packages=self.get('failed_packages', 0),
                     nominal_packages=self.get('nominal_packages', 0),
                     skipped_packages=self.get('skipped_packages', 0))
        for compact, checked, legacy in self.db.execute("""
            select json_extract(result,'$.die_issue_summary'),
                   json_extract(result,'$.fixed_rdl_drc_checked'),
                   case when state='committed_with_issues' and
                             json_type(result,'$.die_issue_summary') is null then result end
            from packages where state in ('committed','committed_with_issues')
        """):
            stats['packages'] += 1
            if checked == 0:
                stats['unchecked_dies'] += die_count
            if compact:
                summary = json.loads(compact)
            elif legacy:
                result = json.loads(legacy)
                summary = summarize_dies(result, result.get('drc_issues', ()))
            else:
                continue
            for kind, field in (('drc', 'drc_dies'), ('failed', 'failed_dies')):
                dies = summary[kind]
                stats[field] += len({i for i in dies if 1 <= i <= die_count})
                if summary['unknown_' + kind] or any(not 1 <= i <= die_count for i in dies):
                    stats['unknown_' + kind + '_packages'] += 1
        stats['dies'] = stats['packages'] * die_count
        return stats

    def close(self):
        self.db.close()


def configure_logging(root):
    folder = Path(root) / 'logs'
    folder.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger('RealDataAnalyse')
    logger.setLevel(logging.INFO)
    destination = (folder / 'RealDataAnalyse.log').resolve()
    for old in list(logger.handlers):
        if isinstance(old, RotatingFileHandler) and Path(old.baseFilename).resolve() != destination:
            logger.removeHandler(old)
            old.close()
    if not any(isinstance(h, RotatingFileHandler) and Path(h.baseFilename).resolve() == destination for h in logger.handlers):
        handler = RotatingFileHandler(folder / 'RealDataAnalyse.log', maxBytes=8 * 1024**2, backupCount=8, encoding='utf8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(threadName)s %(message)s'))
        logger.addHandler(handler)
    return logger
