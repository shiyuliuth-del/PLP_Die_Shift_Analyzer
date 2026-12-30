"""Hardware-aware bounded concurrency; native geometry/FFT jobs release the GIL."""
import math
import os
import re
import sys
import threading
from functools import lru_cache
from time import monotonic, sleep
from pathlib import Path
from typing import NamedTuple
from concurrent.futures import FIRST_COMPLETED,ThreadPoolExecutor,ProcessPoolExecutor,as_completed,wait
import multiprocessing
from contextlib import contextmanager

_local=threading.local()
_slots=threading.Condition();_active_threads=0
_ui_active=threading.Event()
_ui_sources=set()
_ui_lock=threading.Lock()

def set_ui_interaction(active, source=None):
    """Track independent foreground gestures; a project reset clears all sources."""
    with _ui_lock:
        if active:_ui_sources.add(source)
        elif source is None:_ui_sources.clear()
        else:_ui_sources.discard(source)
        if _ui_sources:_ui_active.set()
        else:_ui_active.clear()

@contextmanager
def ui_priority_scope():
    """Exempt foreground-coupled workers (e.g. live drag preview) from yielding."""
    previous=getattr(_local,'ui_priority',False);_local.ui_priority=True
    try:yield
    finally:_local.ui_priority=previous

@contextmanager
def cancellation_scope(event):
    previous=getattr(_local,'cancel',None);_local.cancel=event
    try:yield
    finally:_local.cancel=previous

@contextmanager
def budget_scope(check):
    previous=getattr(_local,'budget_check',None);_local.budget_check=check
    try:yield
    finally:_local.budget_check=previous

def cancel_check():
    event=getattr(_local,'cancel',None)
    if event is not None and event.is_set():raise InterruptedError('用户取消')
    budget_check=getattr(_local,'budget_check',None)
    if budget_check is not None:budget_check()
    if _ui_active.is_set() and not getattr(_local,'ui_priority',False) and threading.current_thread() is not threading.main_thread():
        # Geometry loops may check cancellation hundreds of times per shape.
        # Yield on a time budget, rather than sleeping at every checkpoint.
        now=monotonic()
        if now>=getattr(_local,'next_ui_yield',0.):
            _local.next_ui_yield=now+.016
            sleep(.001)


def progress_slice(progress,start,span):
    if progress is None:return None
    return lambda n,text:progress(start+round(n*span),text)

@contextmanager
def serial_scope():
    """Outer batch workers own their slots; inner maps must not oversubscribe."""
    previous=getattr(_local,'nested',False);_local.nested=True
    try:yield
    finally:_local.nested=previous


_limits=(0,0)
_INT_STR_RE=re.compile(r'^[+-]?\d+$')
_ENV_MIN_WORKERS=1
_ENV_MAX_WORKERS=64
_ENV_MIN_MEMORY_MB=128
_ENV_MAX_MEMORY_MB=1048576

def configure_limits(threads=0,memory_mb=0):
    global _limits
    if any(type(x) is not int or x<0 for x in (threads,memory_mb)):
        raise ValueError('资源上限必须为非负整数')
    _limits=(threads,memory_mb)

def get_configured_limits():
    return _limits

def env_resource_quota():
    """Return ``(workers, memory_mb)`` parsed from ``PLP_WF_WORKERS`` and ``PLP_WF_MEMORY_LIMIT_GB``."""
    workers=None
    raw_w=os.environ.get('PLP_WF_WORKERS')
    if raw_w is not None:
        text=str(raw_w).strip()
        if text and _INT_STR_RE.match(text):
            try:
                val=int(text)
                if _ENV_MIN_WORKERS<=val<=_ENV_MAX_WORKERS:
                    workers=val
            except ValueError:
                pass
    memory_mb=None
    raw_gb=os.environ.get('PLP_WF_MEMORY_LIMIT_GB')
    if raw_gb is not None:
        text=str(raw_gb).strip()
        if text:
            try:
                gb=float(text)
                if math.isfinite(gb) and gb>0.0:
                    mb=int(round(gb*1024.0))
                    if _ENV_MIN_MEMORY_MB<=mb<=_ENV_MAX_MEMORY_MB:
                        memory_mb=mb
            except ValueError:
                pass
    return workers,memory_mb

class ResourceQuota(NamedTuple):
    """Positive resource ceilings across explicit args, configured limits, and PLP_WF_* env."""
    workers: int | None
    memory_mb: int | None

    @property
    def max_threads(self) -> int | None:
        return self.workers

    @property
    def max_memory_mb(self) -> int | None:
        return self.memory_mb


def effective_resource_quota(*,workers=0,memory_mb=0):
    """Return strict positive ceilings ``ResourceQuota(workers, memory_mb)`` across explicit args, configured limits, and PLP_WF_* env."""
    cfg_w,cfg_mb=_limits
    env_w,env_mb=env_resource_quota()
    w_caps=[int(v) for v in (workers,cfg_w,env_w) if v and int(v)>0]
    m_caps=[int(v) for v in (memory_mb,cfg_mb,env_mb) if v and int(v)>0]
    return ResourceQuota(min(w_caps) if w_caps else None,min(m_caps) if m_caps else None)

def serial_active():
    return getattr(_local,'nested',False)


@lru_cache(maxsize=1)
def _cpu_capacity():
    cpu=os.cpu_count() or 1
    try:cpu=min(cpu,len(os.sched_getaffinity(0)))
    except (AttributeError,OSError):pass
    try:
        quota,period=Path('/sys/fs/cgroup/cpu.max').read_text().split()
        if quota!='max':cpu=min(cpu,max(1,int(quota)//int(period)))
    except (OSError,ValueError):pass
    return cpu


@lru_cache(maxsize=2)
def _memory_snapshot(_epoch):
    """Keep a transient system-query failure out of geometry workers."""
    try:
        import psutil
        mem=psutil.virtual_memory();available=mem.available;total=mem.total
    except (ImportError,OSError):
        try:available=os.sysconf('SC_AVPHYS_PAGES')*os.sysconf('SC_PAGE_SIZE');total=os.sysconf('SC_PHYS_PAGES')*os.sysconf('SC_PAGE_SIZE')
        except (ValueError,OSError,AttributeError):available=total=768*1024**2
    try:
        limit=Path('/sys/fs/cgroup/memory.max').read_text().strip()
        if limit!='max':total=min(total,int(limit));available=min(available,max(0,int(limit)-int(Path('/sys/fs/cgroup/memory.current').read_text())))
    except (OSError,ValueError):pass
    return available,total


def resource_profile(*,process_memory_mb=768):
    cpu=_cpu_capacity()
    available,total=_memory_snapshot(int(monotonic()))
    eff_threads,eff_cap_mb=effective_resource_quota()
    threads=eff_threads or 0
    cap_mb=eff_cap_mb or 0
    budget=max(1,min(int(available/1024**2) if cap_mb else int(available*.35/1024**2),cap_mb or 2**31))
    workers=max(1,min(cpu,threads or max(1,cpu-max(2,(cpu+9)//10)),budget//384))
    profile=dict(cpu=cpu,total_memory_mb=round(total/1024**2),available_memory_mb=round(available/1024**2),workers=workers,worker_capacity=workers,
                memory_budget_mb=budget,process_workers=max(1,min(workers,budget//process_memory_mb,61 if sys.platform=='win32' else cpu)),
                policy='预留至少2个逻辑CPU（大机器约10%）与65%可用内存；原生几何/FFT使用线程；大型独立原图DRC与RDL候选搜索使用spawn进程；小任务串行')
    from .scheduling import constrain
    return constrain(profile)


def native_phase_profile():
    """The KLayout backend owns a serial database; two frontends overlap prep.

    More concurrent candidate searches contend for the same lock and evict
    one another's region cache. Pure GEOS/array jobs retain the full CPU policy.
    """
    profile=resource_profile()
    return dict(profile,workers=min(2,profile['workers']))


def geometry_budget(profile,packed_bytes):
    """Limit simultaneous GEOS copies (decoded coordinates, rings and trees)."""
    available=(int(profile['memory_budget_mb']) if 'memory_budget_mb' in profile
               else int(.35*profile['available_memory_mb']))*1024**2
    per_lane=max(16*1024**2,8*int(packed_bytes))
    return max(1,min(profile['workers'],available//per_lane))


def parallel_map(fn,items,profile=None,progress=None,process=False):
    cancel_check();event=getattr(_local,'cancel',None)
    items=list(items);workers=1
    if len(items)>1 and not getattr(_local,'nested',False):
        profile=profile or resource_profile();workers=min(profile['process_workers' if process else 'workers'],len(items))
    if workers<2:
        result=[]
        for item in items:
            cancel_check();result.append(fn(item))
            if progress:progress(len(result),len(items))
        return result
    capacity=profile.get('worker_capacity',profile['workers']);abort=threading.Event()
    combined=_Cancellation(event,abort)
    def wrapped(item):
        # A small first job must not permanently cap a later large machine.
        # Nested native work stays serial within its parent's slot.
        global _active_threads
        with _slots:
            while _active_threads>=capacity:
                if combined.is_set():raise InterruptedError('用户取消')
                _slots.wait(.05)
            _active_threads+=1
        _local.nested=True
        try:
            with cancellation_scope(combined):cancel_check();return fn(item)
        finally:
            _local.nested=False
            with _slots:
                _active_threads-=1;_slots.notify_all()
    options=dict(max_workers=workers)
    from .worker_health import clear_pyinstaller_reset_env, init_spawn_worker, register_pool, stop_pool, unregister_pool
    if process:
        clear_pyinstaller_reset_env()
        options['mp_context']=multiprocessing.get_context('spawn')
        options['initializer']=init_spawn_worker
    else:options['thread_name_prefix']='die-shift'
    executor=(register_pool(ProcessPoolExecutor(**options)) if process else ThreadPoolExecutor(**options))
    futures={};result=[None]*len(items)
    completed_ok=False
    try:
        futures={executor.submit(fn if process else wrapped,item):i for i,item in enumerate(items)}
        for done,future in enumerate(as_completed(futures),1):
            result[futures[future]]=future.result()
            if progress:progress(done,len(items))
        completed_ok=True
    except BaseException:
        abort.set()
        for f in futures:f.cancel()
        raise
    finally:
        if process and not completed_ok:
            stop_pool(executor)
        else:
            if process:unregister_pool(executor)
            executor.shutdown(wait=True,cancel_futures=True)
    return result


class _Cancellation:
    def __init__(self,*events):self.events=events
    def is_set(self):return any(e is not None and e.is_set() for e in self.events)


def parallel_iter(fn,items,profile=None,*,ordered=True,idle=None):
    """Bounded output: at most twice the worker count is in flight."""
    items=iter(items);workers=1
    if not getattr(_local,'nested',False):
        profile=profile or resource_profile();workers=max(1,profile['workers'])
    if workers==1:
        for item in items:cancel_check();yield fn(item)
        return
    abort=threading.Event();combined=_Cancellation(getattr(_local,'cancel',None),abort)
    capacity=profile.get('worker_capacity',workers)
    def wrapped(item):
        global _active_threads
        with _slots:
            while _active_threads>=capacity:
                if combined.is_set():raise InterruptedError('用户取消')
                _slots.wait(.05)
            _active_threads+=1
        _local.nested=True
        try:
            with cancellation_scope(combined):cancel_check();return fn(item)
        finally:
            _local.nested=False
            with _slots:_active_threads-=1;_slots.notify_all()
    executor=ThreadPoolExecutor(max_workers=workers,thread_name_prefix='die-shift-stream');pending={}
    def submit():
        try:pending[executor.submit(wrapped,next(items))]=None
        except StopIteration:pass
    try:
        for _ in range(workers*2):submit()
        while pending:
            cancel_check()
            ready=(next(iter(pending)),) if ordered else wait(pending,timeout=.5,return_when=FIRST_COMPLETED).done
            if not ready and idle is not None:idle()
            for future in ready:
                del pending[future]
                value=future.result();submit()
                yield value
    finally:
        abort.set()
        for f in pending:f.cancel()
        executor.shutdown(wait=True,cancel_futures=True)
