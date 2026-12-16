"""Complete, durable per-pose DRC catalogues with bounded IPC pages."""
import json,sqlite3,threading,time,os,weakref
from contextlib import closing
from pathlib import Path
import numpy as np

PAGE_SIZE=128
_LOCK_WAIT_SECONDS=30.
_gate_registry=weakref.WeakValueDictionary()
_gate_guard=threading.Lock()

class _Gate:
    def __init__(self):self.lock=threading.RLock()

def _gate(path):
    key=os.path.normcase(str(path.resolve()))
    with _gate_guard:
        gate=_gate_registry.get(key)
        if gate is None:gate=_Gate();_gate_registry[key]=gate
        return gate

def _retry_locked(operation,deadline):
    from .resources import cancel_check
    while True:
        cancel_check();left=deadline-time.monotonic()
        if left<=0:raise TimeoutError('等待问题目录数据库锁超时；未提交本次事务，请稍后重试')
        try:return operation(min(.25,left))
        except sqlite3.OperationalError as exc:
            code=getattr(exc,'sqlite_errorcode',None)
            locked=(int(code)&255) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED) if code is not None else str(exc).lower() in ('database is locked','database table is locked','database schema is locked')
            if not locked:raise
            cancel_check()
            if time.monotonic()>=deadline:raise TimeoutError('等待问题目录数据库锁超时；未提交本次事务，请稍后重试') from exc
            time.sleep(min(.02,max(0.,deadline-time.monotonic())))



def catalogue(frame,case,model=None):
    from .current_drc import locations
    owners_by_net=getattr(model,'_measured_owners_by_net',None)
    if owners_by_net is None:
        owners_by_net={}
    if model is not None and not hasattr(model,'_measured_owners_by_net'):
        for node in model.nodes:
            if node['owner']>=0:owners_by_net.setdefault(node['net'],set()).add(int(node['owner'])+1)
        model._measured_owners_by_net=owners_by_net
    import math,shapely
    from shapely.affinity import translate
    rows=[];origin=np.asarray(case['board'].bounds[:2])
    for i,q in enumerate(frame['drc_locations'] if 'drc_locations' in frame else locations(frame.get('drc',()),measure=frame.get('measure_drc',True))):
        from .resources import cancel_check
        cancel_check()
        bounds=list(map(float,q['geometry'].bounds));point=list(map(float,q['point']))
        dies={int(o)+1 for o in q.get('dependencies',()) if o>=0}
        if q.get('owner',-1)>=0:dies.add(int(q['owner'])+1)
        if model is not None:
            for ref in q.get('refs',()):
                if tuple(ref) in model.ids:dies.update(owners_by_net.get(model.nodes[model.ids[tuple(ref)]]['net'],()))
        # Work near the witness instead of subtracting nearly equal large
        # panel coordinates during the minimum-area fit.
        witness=q['geometry']
        anchor=np.asarray(bounds[:2])
        local=translate(witness,-anchor[0],-anchor[1])
        envelope=local.minimum_rotated_rectangle
        edges=np.diff(shapely.get_coordinates(envelope),axis=0)
        lengths=np.hypot(edges[:,0],edges[:,1])
        edge=edges[np.argmax(lengths)] if len(lengths) and lengths.max()>0 else np.array([1.,0.])
        unit=edge/np.hypot(*edge)
        if unit[0]<0 or (unit[0]==0 and unit[1]<0):unit=-unit
        basis=np.column_stack((unit,[-unit[1],unit[0]]))
        xy=shapely.get_coordinates(local)@basis
        lo=xy.min(axis=0);hi=xy.max(axis=0)
        dbu=float(getattr(model.data,'dbu_um',.001)) if model is not None else .001
        # A thin or linear witness needs at least one physical output grid
        # interval to remain a nondegenerate polygon at this panel location.
        pad=np.maximum(0.,dbu-(hi-lo))/2+np.finfo(float).eps*max(map(abs,bounds),default=1.)*16
        lo-=pad;hi+=pad
        corners=(np.array([[lo[0],lo[1]],[hi[0],lo[1]],[hi[0],hi[1]],[lo[0],hi[1]]])@basis.T+anchor).tolist()
        angle=math.atan2(unit[1],unit[0])
        severe=bool(q.get('connection_failure') or q.get('short_circuit') or q.get('serious'))
        rows.append(dict(die_ids=sorted(dies) or [0],number=i+1,kind=q['kind'],layers=list(q.get('layers',(q.get('layer',''),))),
                         bounds_um=bounds,point_um=point,marker_corners_um=corners,marker_angle_deg=math.degrees(angle),package_relative_bounds_um=(np.asarray(bounds)-np.tile(origin,2)).tolist(),
                         required_um=q.get('required_um'),required_deg=q.get('required_deg'),actual_um=q.get('actual_um'),actual_deg=q.get('actual_deg'),
                         refs=[list(v) for v in q.get('refs',())],connection_failure=bool(q.get('connection_failure')),
                         short_circuit=bool(q.get('short_circuit')),severity='serious' if severe else 'drc'))
    return rows


def place(details,position):
    if not details.get('drc_issues'):return details
    xy=np.asarray(position,float)
    return dict(details,drc_issues=[dict(q,top_cell_marker_corners_um=(np.asarray(q['marker_corners_um'])-np.asarray(q['bounds_um'][:2])+np.asarray(q['package_relative_bounds_um'][:2])+xy).tolist() if 'marker_corners_um' in q else None,top_cell_bounds_um=(np.asarray(q['package_relative_bounds_um'])+np.tile(xy,2)).tolist()) for q in details['drc_issues']])


def summarize_dies(details, rows):
    """Distinct affected DIEs in one package, with package-only issues kept separate."""
    drc, failed = set(), set()
    unknown_drc = unknown_failed = False
    for row in rows:
        dies = {i for i in row.get('die_ids', ()) if type(i) is int and i > 0}
        # DieWarpStudio's receipts expose severity in place of electrical flags.
        electrical = (row.get('connection_failure') or row.get('short_circuit')
                      if 'connection_failure' in row or 'short_circuit' in row
                      else row.get('severity') == 'serious')
        if electrical:
            failed.update(dies)
            unknown_failed |= not dies
        else:
            drc.update(dies)
            unknown_drc |= not dies
    if details.get('drc_count', 0) > len(rows):
        unknown_drc = True
    if details.get('connection_failure_count', 0) and not failed:
        unknown_failed = True
    if details.get('issues_complete') is False and details.get('connection_failure_count', 0):
        unknown_failed = True
    return dict(drc=sorted(drc), failed=sorted(failed), unknown_drc=unknown_drc,
                unknown_failed=unknown_failed)


class IssueWriter:
    """Batch-scoped WAL SQLite connection eliminating per-package open/checkpoint fsyncs.

    Must be explicitly closed at batch completion so no file handle remains open.
    """
    def __init__(self, path):
        self.path = Path(path)
        self._gate = _gate(self.path)
        self._db = None
        self._closed = False

    def _ensure_open(self, timeout):
        if self._db is not None:
            self._db.execute(f'pragma busy_timeout={max(1, int(timeout * 1000))}')
            return self._db
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=timeout, check_same_thread=False)
        try:
            if db.execute('pragma journal_mode').fetchone()[0].lower() != 'wal':
                if db.execute('pragma journal_mode=WAL').fetchone()[0].lower() != 'wal':
                    raise sqlite3.OperationalError('问题目录无法启用WAL日志模式')
            db.execute('pragma synchronous=NORMAL')
            with db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('create table if not exists issues(task_id text, ordinal integer, payload text, primary key(task_id,ordinal))')
                db.execute('create table if not exists catalogs(task_id text primary key, total integer, metadata text)')
            self._db = db
            return db
        except Exception:
            db.close()
            raise

    def commit(self, task_id, payloads, metadata, total, deadline):
        from .resources import cancel_check
        while not self._gate.lock.acquire(timeout=.1):
            cancel_check()
            if time.monotonic() >= deadline:
                raise TimeoutError('等待问题目录写入队列超时；本次事务未提交')
        try:
            if self._closed:
                _write_once(self.path, task_id, payloads, metadata, total, deadline)
                return
            def transaction(timeout):
                db = None
                try:
                    db = self._ensure_open(timeout)
                    with db:
                        db.execute('BEGIN IMMEDIATE')
                        db.execute('delete from issues where task_id=?', (task_id,))
                        db.executemany('insert into issues values(?,?,?)', ((task_id, i, payload) for i, payload in enumerate(payloads)))
                        db.execute('insert or replace into catalogs values(?,?,?)', (task_id, total, metadata))
                        cancel_check()
                except sqlite3.OperationalError:
                    # Drop possibly-wedged handle on transient error; caller will retry cleanly.
                    stale = self._db
                    if stale is not None and (db is None or stale is db):
                        self._db = None
                        try:
                            stale.close()
                        except Exception:
                            pass
                    raise
            _retry_locked(transaction, deadline)
        finally:
            self._gate.lock.release()

    def close(self):
        with self._gate.lock:
            self._closed = True
            db = self._db
            self._db = None
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def _write_once(path, task_id, payloads, metadata, total, deadline):
    from .resources import cancel_check
    def transaction(timeout):
        with closing(sqlite3.connect(path, timeout=timeout)) as db, db:
            # Changing journal mode can fail immediately despite SQLite's
            # busy_timeout. Existing WAL databases need no mode transition.
            if db.execute('pragma journal_mode').fetchone()[0].lower() != 'wal':
                if db.execute('pragma journal_mode=WAL').fetchone()[0].lower() != 'wal':
                    raise sqlite3.OperationalError('问题目录无法启用WAL日志模式')
            db.execute('pragma synchronous=NORMAL')
            db.execute('BEGIN IMMEDIATE')
            db.execute('create table if not exists issues(task_id text, ordinal integer, payload text, primary key(task_id,ordinal))')
            db.execute('create table if not exists catalogs(task_id text primary key, total integer, metadata text)')
            db.execute('delete from issues where task_id=?', (task_id,))
            db.executemany('insert into issues values(?,?,?)', ((task_id, i, payload) for i, payload in enumerate(payloads)))
            db.execute('insert or replace into catalogs values(?,?,?)', (task_id, total, metadata))
            cancel_check()
    _retry_locked(transaction, deadline)


def write(path,task_id,details,*,writer=None):
    from .core import clean_json
    details=clean_json(details)
    rows=details.get('drc_issues')
    if rows is None:return details
    existing=details.get('issue_catalog')
    if existing is not None:
        # Exporting a completed preview reuses its immutable full catalogue.
        # Its inline rows are only page one: never overwrite the catalogue
        # with those 128 rows and claim that they are the complete issue list.
        if not isinstance(existing,dict) or existing.get('schema')!=1 or type(existing.get('total')) is not int or existing['total']<len(rows):
            raise ValueError('已有问题目录描述无效，拒绝用截断问题页覆盖完整记录')
        return details
    if details.get('issues_complete') is False:raise ValueError('截断的问题页缺少完整目录，拒绝丢失后续问题')
    details['die_issue_summary'] = summarize_dies(details, rows)
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    # Encode outside the single-writer section. SQLite already serializes
    # writers; geometry workers remain fully independent of this short commit.
    payloads=[json.dumps(row,ensure_ascii=False,allow_nan=False,separators=(',',':')) for row in rows]
    metadata=json.dumps({k:v for k,v in details.items() if k!='drc_issues'},ensure_ascii=False,allow_nan=False)
    deadline=time.monotonic()+_LOCK_WAIT_SECONDS
    if writer is not None and os.path.normcase(str(writer.path.resolve())) == os.path.normcase(str(path.resolve())):
        writer.commit(task_id, payloads, metadata, len(rows), deadline)
    else:
        gate=_gate(path)
        from .resources import cancel_check
        while not gate.lock.acquire(timeout=.1):
            cancel_check()
            if time.monotonic()>=deadline:raise TimeoutError('等待问题目录写入队列超时；本次事务未提交')
        try:
            _write_once(path, task_id, payloads, metadata, len(rows), deadline)
        finally:gate.lock.release()
    return dict(details,drc_issues=rows[:PAGE_SIZE],issues_complete=len(rows)<=PAGE_SIZE,
                issue_catalog=dict(schema=1,path=str(path.resolve()),task_id=task_id,total=len(rows),page_size=PAGE_SIZE,command='task.issues'))


def page(catalog,offset=0,limit=128):
    if type(offset) is not int or offset<0 or type(limit) is not int or not 1<=limit<=512:raise ValueError('offset须为非负整数，limit须为1～512')
    path=Path(catalog['path']).resolve()
    def read(timeout):
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=timeout)) as db:
            db.execute('BEGIN')  # total and page rows share one read snapshot
            meta=db.execute('select total from catalogs where task_id=?',(catalog['task_id'],)).fetchone()
            if meta is None:raise ValueError('问题目录不存在')
            rows=[json.loads(row[0]) for row in db.execute('select payload from issues where task_id=? and ordinal>=? order by ordinal limit ?',(catalog['task_id'],offset,limit))]
            return meta,rows
    meta,rows=_retry_locked(read,time.monotonic()+_LOCK_WAIT_SECONDS)
    return dict(total=meta[0],offset=offset,items=rows,next_offset=offset+len(rows) if offset+len(rows)<meta[0] else None,complete=offset+len(rows)>=meta[0])
