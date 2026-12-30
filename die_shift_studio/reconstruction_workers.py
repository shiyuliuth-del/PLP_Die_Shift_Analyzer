"""Run large joint verification jobs with private geometry and DRC runtimes."""
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from collections import deque
import multiprocessing

from .resources import cancel_check, cancellation_scope, serial_scope

_worker = None
_sample_seed = None
spawn_enabled = False


class _WorkerResourceError(OSError):
    """A recoverable resource error transmitted across the worker boundary."""


def _worker_resource_error(error):
    return isinstance(error, (_WorkerResourceError, PermissionError)) or (
        isinstance(error, OSError) and getattr(error, 'winerror', None) in (5, 8, 14, 1450, 1455)
    )


def _compute_in_lane(compute, item, fresh):
    try:
        return compute(item, fresh)
    except OSError as error:
        # Windows does not always retain winerror when a worker exception is
        # pickled. Classify it in the child while the original code is available.
        if _worker_resource_error(error):
            raise _WorkerResourceError(str(error)) from error
        raise


def pose_worker_memory(cache):
    """Budget an interpreter, a private native engine and decoded geometry."""
    layout_mb=getattr(cache,'bytes',0)/1024**2
    return max(256,round(192+layout_mb*12))


def enable_spawn():
    """Opt in from an application entry point guarded by __main__."""
    global spawn_enabled
    spawn_enabled = True


def _initialize(data, case, roles, order, cache, parameters, settings, plans, prepared, grid, bundles, classify_events, stop):
    global _worker
    from .worker_health import pin_worker_blas_threads
    pin_worker_blas_threads()
    from .contact import ContactModel
    from .reconstruction import Reconstructor
    from .stack import Connections

    with serial_scope():
        connections = case.get('connections')
        if connections is None or connections.data is not data or tuple(connections.order)!=tuple(order) or connections.roles!=roles:
            connections = Connections(data, roles, order, cache.geometries)
        model = ContactModel(data, case, roles, connections, cache, parameters=parameters)
        solver = Reconstructor(model, parameters, settings, plan_pool=plans)
        apply_plan_snapshot(solver,prepared)
    _worker = solver, grid, bundles, classify_events, stop


def _verify(digits, fresh=False):
    from .reconstruction_joint import failure_refs,scene
    from .width_keepout import routing_violations

    solver, grid, bundles, classify_events, stop = _worker
    with cancellation_scope(stop), serial_scope():
        cancel_check()
        if fresh:
            import numpy as np
            states = np.asarray([poses[d] for poses, d in zip(grid.locals, digits)])
            frame = solver.frame(states)
        else:
            states, frame = scene(solver, grid, bundles, digits)
        edges = routing_violations(solver.model, states, solver.p, solver.settings, frame['replacements'])
        fields = ('layer', 'index', 'die', 'route_identity', 'connection_failed',
                  'missing_region', 'rule_witnesses', 'problem_reasons')
        pieces = []
        for q in frame['pieces']:
            item = {key: q[key] for key in fields if key in q}
            item['regions'] = {'A': q['regions']['A']}
            if 'nominal_regions' in q:
                item['nominal_regions'] = {'A': q['nominal_regions']['A']}
            pieces.append(item)
        summary = dict(pieces=pieces, repair_refs=frame['repair_refs'], hard_failures=frame['hard_failures'],
                       violations=bool(frame['violations']),failure_refs=failure_refs(solver,frame))
        from .drc_waivers import needs_events,scene_events
        if needs_events(solver.settings):
            summary['waiver_events']=scene_events(solver,states,frame)
        elif classify_events:
            summary['waiver_events']=scene_events(solver,states,frame,include_waivers=False)
        return digits, states, summary, edges


def plan_snapshot(solver):
    """Capture only nominal state; never share mutable route caches with the GUI."""
    from .reconstruction_status import clone_plan_pool
    plans=clone_plan_pool({'active':solver._plans},memo=False)['active']
    return plans,set(solver.auto_following),dict(solver.auto_ignored),dict(solver.safe_vias),dict(getattr(solver,'_envelopes',{}))


def apply_plan_snapshot(solver,prepared):
    (solver._plans,solver.auto_following,solver.auto_ignored,solver.safe_vias,solver._envelopes)=prepared


def worker_copy(solver):
    from .reconstruction import Reconstructor
    copy=Reconstructor(solver.model,solver.p,solver.settings,geometry_pool=solver.geometry_pool,reference=solver)
    apply_plan_snapshot(copy,plan_snapshot(solver))
    return copy


def _initialize_samples(data,case,roles,order,cache,parameters,settings,prepared,stop):
    _initialize(data,case,roles,order,cache,parameters,settings,{},prepared,None,None,False,stop)
    from .reconstruction_sampling import PoseCheck
    global _worker
    solver,_,_,_,_=_worker
    # The spawned process has no GUI and evaluates one pose at a time.
    solver.private_geometry=True
    _worker=PoseCheck(solver),stop


def _sample(item,fresh=False):
    checker,stop=_worker
    with cancellation_scope(stop),serial_scope():
        cancel_check()
        return checker.evaluate(*item)


def _initialize_pipeline(data,case,roles,order,cache,p,settings,prepared,grid,bundles,classify_events,stop):
    global _sample_seed
    _initialize(data,case,roles,order,cache,p,settings,{},prepared,grid,bundles,classify_events,stop)
    # Start the continuous stage with independent evidence and mutable rule
    # caches. Keep only the original nominal plan and shared input geometry.
    _sample_seed=(data,case,roles,order,cache,p,settings,plan_snapshot(_worker[0]),stop)


def _pipeline_task(job,fresh=False):
    global _sample_seed,_worker
    stage,item=job
    if stage=='joint':return _verify(item,fresh)
    if _sample_seed is not None:
        solver,_,_,_,stop=_worker
        prepared=_sample_seed[7]
        apply_plan_snapshot(solver,prepared)
        solver.private_geometry=True
        from .reconstruction_sampling import PoseCheck
        _worker=PoseCheck(solver),stop
        _sample_seed=None
    return _sample(item,fresh)


class PipelineLanes:
    """Use the same native child processes for successive verification phases."""
    def __init__(self,solver):
        self.solver=solver;self.pool=None
    def joint(self,grid,bundles,visits,workers,idle,*,classify_events=False):
        model=self.solver.model
        self.inputs=(model.data,model.case,model.roles,model.connections.order,model.cache,
                     self.solver.p,self.solver.settings,plan_snapshot(self.solver))
        self.pool=_ProcessLanes(_initialize_pipeline,_pipeline_task,(*self.inputs,grid,bundles,classify_events),workers)
        return self.pool.run((('joint',item) for item in visits),idle)
    def samples(self,visits,idle):
        # On a crash, the replacement pool only needs the continuous data.
        self.pool.initialize=_initialize_samples;self.pool.inputs=self.inputs
        return self.pool.run((('sample',item) for item in visits),idle)
    def close(self):
        if self.pool is not None:self.pool.close();self.pool=None


def pose_lanes(solver,workers):
    if not spawn_enabled or workers<2:return None
    model=solver.model
    inputs=(model.data,model.case,model.roles,model.connections.order,model.cache,
            solver.p,solver.settings,plan_snapshot(solver))
    return _ProcessLanes(_initialize_samples,_sample,inputs,workers)


def isolated_scenes(r, grid, bundles, visits, workers, idle, *, classify_events=False):
    model=r.model
    inputs=(model.data,model.case,model.roles,model.connections.order,model.cache,
            r.p,r.settings,r.plan_pool,plan_snapshot(r),grid,bundles,classify_events)
    return _parallel_processes(_initialize,_verify,inputs,visits,workers,idle)


def _parallel_processes(initialize,compute,inputs,visits,workers,idle):
    with _ProcessLanes(initialize,compute,inputs,workers) as lanes:
        yield from lanes.run(visits,idle)


def _init_packed_lane(initialize, raw_inputs, stop):
    """Pin BLAS/OpenMP threads BEFORE unpickling numpy-heavy lane inputs in spawn workers."""
    from .worker_health import pin_worker_blas_threads
    pin_worker_blas_threads()
    if isinstance(raw_inputs, (bytes, bytearray)):
        import pickle
        inputs = pickle.loads(raw_inputs)
    else:
        inputs = raw_inputs
    initialize(*inputs, stop)


class _ProcessLanes:
    """Bounded native workers retain their caches across successive batches."""
    def __init__(self,initialize,compute,inputs,workers):
        self.initialize=initialize;self.compute=compute;self.inputs=inputs;self.workers=workers
        self.context=multiprocessing.get_context('spawn')
        self.executor=None;self.pending={}
    def __enter__(self):return self
    def __exit__(self,*_):self.close()
    def _start(self):
        from .worker_health import clear_pyinstaller_reset_env, register_pool
        import pickle
        clear_pyinstaller_reset_env()
        self.stop=self.context.Event()
        try:
            packed_inputs=pickle.dumps(self.inputs,protocol=pickle.HIGHEST_PROTOCOL)
        except Exception:
            packed_inputs=self.inputs
        self.executor=register_pool(ProcessPoolExecutor(self.workers,mp_context=self.context,
                                          initializer=_init_packed_lane,
                                          initargs=(self.initialize,packed_inputs,self.stop)))
    def close(self):
        from .worker_health import stop_pool, unregister_pool
        executor=self.executor
        if executor is None:return
        self.stop.set()
        pending,self.pending=self.pending,{}
        self.executor=None
        for future in pending:future.cancel()
        still_running=bool(pending and wait(pending,timeout=1.5).not_done)
        if still_running:
            stop_pool(executor)
        else:
            unregister_pool(executor)
            executor.shutdown(wait=True,cancel_futures=True)

    def run(self,visits,idle=lambda:None):
        queue,retries=iter(visits),deque()
        for restart in range(3):
            pending=self.pending

            def submit():
                try:item,fresh=(retries.popleft(),True) if retries else (next(queue),False)
                except StopIteration:return
                try:pending[self.executor.submit(_compute_in_lane,self.compute,item,fresh)]=item
                except (BrokenProcessPool,OSError):
                    retries.appendleft(item)
                    raise

            try:
                if self.executor is None:self._start()
                for _ in range(self.workers*2):submit()
                while pending:
                    cancel_check()
                    ready,_=wait(pending,timeout=.5,return_when=FIRST_COMPLETED)
                    if not ready:idle()
                    for future in ready:
                        value=future.result()
                        del pending[future]
                        yield value
                        submit()
                return
            except (BrokenProcessPool,OSError) as exc:
                if not isinstance(exc,BrokenProcessPool) and not _worker_resource_error(exc):raise
                if restart==2:
                    raise RuntimeError(f'联合核验进程反复退出，仍有 {len(pending)+len(retries)} 个待核验姿态') from exc
                retries.extend(pending.values())
                self.close()
                self.workers=max(1,self.workers//2)


def _background_analysis(output, stop, inputs):
    """A spawned coordinator owns the geometry, rule checks and sample banks."""
    from .worker_health import pin_worker_blas_threads
    pin_worker_blas_threads()
    if isinstance(inputs, (bytes, bytearray)):
        import pickle
        inputs = pickle.loads(inputs)
    import traceback
    from .contact import ContactModel
    from .core import build_case
    from .fast_preview import GeometryCache
    from .reconstruction import Reconstructor
    from .reconstruction_pipeline import analyse, stage_progress
    from .resources import configure_limits
    from .scheduling import job_budget
    from .stack import Connections

    data, case, roles, order, cache, parameters, settings, prepared, level, threshold, threads, processes, memory = inputs
    import os
    try:
        if os.name == 'nt':
            import psutil
            try:
                psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
            except psutil.Error:
                pass
        else:
            os.nice(5)
    except (ImportError, OSError):
        pass
    enable_spawn()
    configure_limits(threads, memory)
    try:
        with cancellation_scope(stop), job_budget(threads, processes):
            if cache is None:
                cache = GeometryCache(data)
            connections = case.get('connections') if case is not None else None
            if connections is None:
                connections = Connections(data, roles, order, cache.geometries)
                case = build_case(data, roles, connections=connections)
            model = ContactModel(data, case, roles, connections, cache, parameters=parameters)
            engine = Reconstructor(model, parameters, settings)
            try:
                from time import monotonic
                last_time = 0.
                last_stage = ''
                def log_progress(percent, message):
                    nonlocal last_time, last_stage
                    now = monotonic()
                    stage = message.split(' ', 1)[0]
                    step=(stage,percent//10)
                    if step != last_stage or now-last_time >= 2.:
                        output.send(('progress', (percent,message)))
                        last_time, last_stage = now, step
                prepare = stage_progress(log_progress, 1)
                prepare(0, '准备名义路线' if prepared is None else '复用当前预演路线')
                if prepared is not None:
                    apply_plan_snapshot(engine, prepared)
                engine._plans_for_all_poses(prepare)
                value = analyse(engine, parameters, settings, None, level, log_progress,
                                threshold=threshold, publish=lambda value:output.send(('partial', value)))
                output.send(('done', value))
            finally:
                engine.close()
    except InterruptedError:
        pass
    except Exception as exc:
        try:
            output.send(('failed', str(exc)+'\n'+traceback.format_exc()))
        except (BrokenPipeError, OSError):
            pass
    finally:
        output.close()


def _run_background_inprocess(inputs, cancelled, publish, log, progress=None):
    """Fallback when Windows blocks child-process handle duplication (WinError 5)."""
    from time import monotonic
    from .contact import ContactModel
    from .core import build_case
    from .fast_preview import GeometryCache
    from .reconstruction import Reconstructor
    from .reconstruction_pipeline import analyse, stage_progress
    from .resources import configure_limits
    from .scheduling import job_budget
    from .stack import Connections

    data, case, roles, order, cache, parameters, settings, prepared, level, threshold, threads, processes, memory = inputs
    configure_limits(threads, memory)
    previous_spawn = spawn_enabled
    try:
        # Disable nested spawn during fallback so we do not re-trigger WinError 5.
        globals()['spawn_enabled'] = False
        with cancellation_scope(cancelled), job_budget(threads, 1):
            if cache is None:
                cache = GeometryCache(data)
            connections = case.get('connections') if case is not None else None
            if connections is None:
                connections = Connections(data, roles, order, cache.geometries)
                case = build_case(data, roles, connections=connections)
            model = ContactModel(data, case, roles, connections, cache, parameters=parameters)
            engine = Reconstructor(model, parameters, settings)
            try:
                last_time = 0.
                last_stage = ''
                def log_progress(percent, message):
                    nonlocal last_time, last_stage
                    now = monotonic()
                    stage = message.split(' ', 1)[0]
                    step = (stage, percent // 10)
                    if step != last_stage or now - last_time >= 2.:
                        log(message)
                        if progress is not None:
                            progress(round(percent), message)
                        last_time, last_stage = now, step
                prepare = stage_progress(log_progress, 1)
                prepare(0, '准备名义路线' if prepared is None else '复用当前预演路线')
                if prepared is not None:
                    apply_plan_snapshot(engine, prepared)
                engine._plans_for_all_poses(prepare)
                return analyse(engine, parameters, settings, None, level, log_progress,
                               threshold=threshold, publish=publish)
            finally:
                engine.close()
    finally:
        globals()['spawn_enabled'] = previous_spawn


def run_background(inputs, cancelled, publish, log, progress=None):
    """Relay results while leaving the main progress bar and Qt event loop free."""
    from time import monotonic

    if cancelled.is_set():
        raise InterruptedError('用户取消')
    from .worker_health import clear_pyinstaller_reset_env
    import pickle
    clear_pyinstaller_reset_env()
    try:
        packed_inputs = pickle.dumps(inputs, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception:
        packed_inputs = inputs
    context = multiprocessing.get_context('spawn')
    receiver, sender = context.Pipe(duplex=False)
    stop = context.Event()
    process = context.Process(target=_background_analysis, args=(sender, stop, packed_inputs), name='DSA-ReconstructionYield')
    stopping = None
    value = None
    received_any = False
    try:
        try:
            process.start()
        except (PermissionError, OSError) as exc:
            if not _worker_resource_error(exc):
                raise
            log('后台子进程启动受限，已自动回退到线程模式继续计算良率')
            return _run_background_inprocess(inputs, cancelled, publish, log, progress)
        sender.close()
        while True:
            if cancelled.is_set() and stopping is None:
                stop.set()
                stopping = monotonic()
            if stopping is not None and monotonic()-stopping >= 5.:
                break
            try:
                ready = receiver.poll(.1)
            except (EOFError, BrokenPipeError, OSError):
                break
            if not ready:
                if not process.is_alive():
                    break
                continue
            try:
                kind, payload = receiver.recv()
            except (EOFError, BrokenPipeError, OSError):
                break
            received_any = True
            if stopping is not None:
                continue
            if kind == 'log':
                log(payload)
            elif kind == 'progress':
                percent,message=payload
                log(message)
                if progress is not None:progress(round(percent),message)
            elif kind == 'partial':
                publish(payload)
            elif kind == 'done':
                value = payload
                break
            elif kind == 'failed':
                raise RuntimeError(payload)
        if cancelled.is_set():
            raise InterruptedError('用户取消')
        if value is None:
            if not received_any and isinstance(inputs, tuple) and len(inputs) == 13:
                log('后台子进程未能建立通信管道，已自动回退到线程模式继续计算良率')
                return _run_background_inprocess(inputs, cancelled, publish, log, progress)
            raise RuntimeError(f'良率后台进程提前退出（退出码 {process.exitcode}）')
        return value
    finally:
        stop.set()
        receiver.close()
        sender.close()
        if process.pid is not None:
            process.join(timeout=5. if value is not None else 1.)
            if process.is_alive():
                process.terminate()
                process.join(timeout=2.)
            process.close()
