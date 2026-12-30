"""Isolated process lanes for independent, large measured lots."""
from concurrent.futures import ProcessPoolExecutor, TimeoutError as FutureTimeout
from concurrent.futures.process import BrokenProcessPool
import multiprocessing
import threading
import time

from .resources import cancellation_scope, cancel_check, serial_scope, budget_scope

_session = None
_stop = None
_over_budget = None


def _initialize(inputs, stop, over_budget):
    """Pin OMP_NUM_THREADS / OPENBLAS_NUM_THREADS / MKL_NUM_THREADS / NUMEXPR_NUM_THREADS unless overridden."""
    global _session, _stop, _over_budget
    from .worker_health import pin_worker_blas_threads
    pin_worker_blas_threads()
    if isinstance(inputs, (bytes, bytearray)):
        import pickle
        inputs = pickle.loads(inputs)
    from .measured_core import Session
    _stop, _over_budget = stop, over_budget
    _session = Session(*inputs)


def _compute(rows, policy, skip_drc=False, compress_output=False):
    def budget():
        if _over_budget.is_set():
            raise MemoryError('独立计算进程超过批次共享内存预算')

    with cancellation_scope(_stop), budget_scope(budget), serial_scope():
        from .reconstruction_diagnostic import DiagnosticFailure
        try:
            _, snapshot, details = _session.run(rows,preview=False,output_policy=policy,skip_drc=skip_drc,
                                                compress_output=compress_output,use_project_pivots=True)
            cancel_check()
            return True, (snapshot.layers,snapshot.fixed_sources,snapshot.die_placements), details
        except DiagnosticFailure as exc:
            return False, str(exc), exc.details


class BatchWorkers:
    def __init__(self, session, count, memory_mb):
        import psutil
        self.session = session
        self.count = count
        self.parent = psutil.Process()
        self.memory_bytes = memory_mb*1024**2
        self.context = multiprocessing.get_context('spawn')
        self.stop = self.context.Event()
        self.over_budget = self.context.Event()
        self.init_lock = threading.Lock()
        self.pool = None
        self.budget_lock = threading.Lock()
        self.last_sample = 0.

    def executor(self):
        while not self.init_lock.acquire(timeout=.1):
            cancel_check()
        try:
            cancel_check()
            if self.pool is None:
                # Prepare the frozen nominal routes once, before spawning.
                # RoutePlan serialization drops mutable pose caches. Workers
                # retain private GEOS/KLayout objects and can recompute misses.
                self.session.prepare()
                cancel_check()
                s = self.session
                inputs = (s.data,s.case,s.roles,s.motions,s.p,s.settings,s.cache,s.plan_pool,
                          s.compensation,s.prepare_output(),s.export_layers)
                from .worker_health import clear_pyinstaller_reset_env, register_pool, stop_pool
                import pickle
                clear_pyinstaller_reset_env()
                # Serialize numpy-heavy inputs as plain bytes so spawn workers pin BLAS threads
                # BEFORE unpickling/importing numpy.
                packed_inputs = pickle.dumps(inputs, protocol=pickle.HIGHEST_PROTOCOL)
                pool = register_pool(ProcessPoolExecutor(self.count,mp_context=self.context,initializer=_initialize,
                                                initargs=(packed_inputs,self.stop,self.over_budget)))
                if self.stop.is_set():
                    stop_pool(pool)
                    cancel_check()
                self.pool = pool
            return self.pool
        finally:
            self.init_lock.release()

    def monitor_memory(self):
        import psutil
        now = time.monotonic()
        if now-self.last_sample<.5 or not self.budget_lock.acquire(blocking=False):
            return
        try:
            self.last_sample=now
            total=0
            for process in self.parent.children(recursive=True):
                try:
                    total+=process.memory_info().rss
                except psutil.NoSuchProcess:
                    continue
            if total>self.memory_bytes:
                self.over_budget.set()
                raise MemoryError('独立计算进程超过批次共享内存预算')
        finally:
            self.budget_lock.release()

    def solve(self, rows, policy, skip_drc=False, compress_output=False):
        pool = self.executor()
        try:
            from .worker_health import STALL_SECONDS, stop_pool
            deadline = time.monotonic() + STALL_SECONDS
            future = pool.submit(_compute,rows,policy,skip_drc,compress_output)
            while True:
                try:
                    ok, payload, details = future.result(timeout=.25)
                    if not ok:
                        from .reconstruction_diagnostic import DiagnosticFailure
                        raise DiagnosticFailure(payload, None, details)
                    return payload, details
                except FutureTimeout:
                    if future.done():
                        ok, payload, details = future.result()
                        if not ok:
                            from .reconstruction_diagnostic import DiagnosticFailure
                            raise DiagnosticFailure(payload, None, details)
                        return payload, details
                    if time.monotonic() >= deadline:
                        with self.init_lock:
                            if self.pool is pool:
                                self.stop.set()
                                stop_pool(pool)
                                self.pool = None
                        raise TimeoutError('重构子进程长时间无回执，已回收当前批次进程池，请降低并发后补算')
                    cancel_check()
                    self.monitor_memory()
        except InterruptedError:
            # The controller closes the pool only after cooperative cancellation.
            self.stop.set()
            raise
        except BrokenProcessPool as exc:
            raise TimeoutError('独立计算进程意外退出，批次未提交') from exc

    def close(self):
        from .worker_health import stop_pool, unregister_pool
        self.stop.set()
        with self.init_lock:
            pool = self.pool
            self.pool = None
        if pool is not None:
            shutdown = threading.Thread(target=pool.shutdown, kwargs=dict(wait=True, cancel_futures=True), daemon=True)
            shutdown.start()
            shutdown.join(5)
            if shutdown.is_alive():
                stop_pool(pool)
                shutdown.join(2)
            unregister_pool(pool)
