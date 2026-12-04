"""Run large joint verification jobs with private geometry and DRC runtimes."""
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from collections import deque
import multiprocessing

from .resources import cancel_check, cancellation_scope, serial_scope

_worker = None
_sample_seed = None
spawn_enabled = False


def pose_worker_memory(cache):
    """Budget an interpreter, a private native engine and decoded geometry."""
    layout_mb=getattr(cache,'bytes',0)/1024**2
    return max(256,round(192+layout_mb*12))


def enable_spawn():
    """Opt in from an application entry point guarded by __main__."""
    global spawn_enabled
    spawn_enabled = True


def _initialize(data, case, roles, order, cache, parameters, settings, plans, prepared, grid, bundles, stop):
    global _worker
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
    _worker = solver, grid, bundles, stop


def _verify(digits, fresh=False):
    from .reconstruction_joint import failure_refs,scene
    from .width_keepout import routing_violations

    solver, grid, bundles, stop = _worker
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
    _initialize(data,case,roles,order,cache,parameters,settings,{},prepared,None,None,stop)
    from .reconstruction_sampling import PoseCheck
    global _worker
    solver,_,_,_=_worker
    # The spawned process has no GUI and evaluates one pose at a time.
    solver.private_geometry=True
    _worker=PoseCheck(solver),stop


def _sample(item,fresh=False):
    checker,stop=_worker
    with cancellation_scope(stop),serial_scope():
        cancel_check()
        return checker.evaluate(*item)


def _initialize_pipeline(data,case,roles,order,cache,p,settings,prepared,grid,bundles,stop):
    global _sample_seed
    _initialize(data,case,roles,order,cache,p,settings,{},prepared,grid,bundles,stop)
    # Start the continuous stage with independent evidence and mutable rule
    # caches. Keep only the original nominal plan and shared input geometry.
    _sample_seed=(data,case,roles,order,cache,p,settings,plan_snapshot(_worker[0]),stop)


def _pipeline_task(job,fresh=False):
    global _sample_seed,_worker
    stage,item=job
    if stage=='joint':return _verify(item,fresh)
    if _sample_seed is not None:
        solver,_,_,stop=_worker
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
    def joint(self,grid,bundles,visits,workers,idle):
        model=self.solver.model
        self.inputs=(model.data,model.case,model.roles,model.connections.order,model.cache,
                     self.solver.p,self.solver.settings,plan_snapshot(self.solver))
        self.pool=_ProcessLanes(_initialize_pipeline,_pipeline_task,(*self.inputs,grid,bundles),workers)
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


def isolated_scenes(r, grid, bundles, visits, workers, idle):
    model=r.model
    inputs=(model.data,model.case,model.roles,model.connections.order,model.cache,
            r.p,r.settings,r.plan_pool,plan_snapshot(r),grid,bundles)
    return _parallel_processes(_initialize,_verify,inputs,visits,workers,idle)


def _parallel_processes(initialize,compute,inputs,visits,workers,idle):
    with _ProcessLanes(initialize,compute,inputs,workers) as lanes:
        yield from lanes.run(visits,idle)


class _ProcessLanes:
    """Bounded native workers retain their caches across successive batches."""
    def __init__(self,initialize,compute,inputs,workers):
        self.initialize=initialize;self.compute=compute;self.inputs=inputs;self.workers=workers
        self.context=multiprocessing.get_context('spawn')
        self.executor=None;self.pending={}
    def __enter__(self):return self
    def __exit__(self,*_):self.close()
    def _start(self):
        self.stop=self.context.Event()
        self.executor=ProcessPoolExecutor(self.workers,mp_context=self.context,
                                          initializer=self.initialize,initargs=(*self.inputs,self.stop))
    def close(self):
        executor=self.executor
        if executor is None:return
        self.stop.set()
        pending,self.pending=self.pending,{}
        self.executor=None
        for future in pending:future.cancel()
        still_running=bool(pending and wait(pending,timeout=1.).not_done)
        forced=False
        children=tuple((getattr(executor,'_processes',None) or {}).values())
        if still_running or (not pending and any(child.is_alive() for child in children)):
            terminate=getattr(executor,'terminate_workers',None)
            if terminate is not None:
                terminate();forced=True
            else:
                for child in children:
                    if child.is_alive():
                        child.terminate();forced=True
                for child in children:
                    child.join(timeout=1.)
                    if child.is_alive():
                        try:child.kill()
                        except OSError:pass
        executor.shutdown(wait=not forced,cancel_futures=True)

    def run(self,visits,idle=lambda:None):
        queue,retries=iter(visits),deque()
        for restart in range(3):
            if self.executor is None:self._start()
            pending=self.pending

            def submit():
                try:item,fresh=(retries.popleft(),True) if retries else (next(queue),False)
                except StopIteration:return
                try:pending[self.executor.submit(self.compute,item,fresh)]=item
                except BrokenProcessPool:
                    retries.appendleft(item)
                    raise

            try:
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
            except BrokenProcessPool as exc:
                if restart==2:
                    raise RuntimeError(f'联合核验进程反复退出，仍有 {len(pending)+len(retries)} 个待核验姿态') from exc
                retries.extend(pending.values())
                self.close()
