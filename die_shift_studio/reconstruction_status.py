"""Latest-request-only reconstruction checks and full-input yield, off the GUI."""
from dataclasses import asdict,replace
from .qt_compat import QtCore
from .session_cache import logical_fingerprint


class ReconstructionYieldDisplay:
    def __init__(self,w):
        self.w=w;self.worker=None;self.pending=None;self.key=None;self.bank=None;self.evidence=None;self._deferred=None
        self.timer=QtCore.QTimer(w);self.timer.setSingleShot(True);self.timer.setInterval(220);self.timer.timeout.connect(self.start)
    def reset(self,keep_label=False):
        self.key=None;self.bank=None;self.evidence=None;self.pending=None;self._deferred=None;self.timer.stop()
        if self.worker:self.worker.cancelled.set()
        if not keep_label:self.w.width_yield.label.set_extra('')
        if self.w.result is not None:self.w.result.pop('reconstruction_yield',None)
    def refresh(self,settings=None):
        w=self.w
        if w.loading or w._closing or getattr(w,'remote_locked',False):return
        if w.result is None or getattr(w,'_restoring_project',False):self.reset();return
        if not w.reconstruction_toggle.isChecked() or w.data is None or getattr(getattr(w,'native_tools',None),'available',None) is False:self.reset();return
        if getattr(w,'reconstruction_pending',False):
            self.reset(keep_label=True)
            w.width_yield.label.set_extra('重构良率 · 待重构计算','已暂存重构编辑；点击“重构计算”后在后台计算重构良率。')
            return
        try:current=w.params();p=replace(current,target_nsigma=0)
        except ValueError:self.reset();return
        cfg=settings or w.view_settings
        from .drc_waivers import needs_events
        token=('reconstruction-analysis-continuous-v117',logical_fingerprint((w.data.geometry_id,w.data.top_name,w.roles(),w.ordered_layers(),asdict(p),cfg.reconstruction_key(),cfg.drc_key(),needs_events(cfg),cfg.reconstruction_auto_waive_drc,cfg.drc_waived_refs,cfg.drc_retained_refs,cfg.reconstruction_grid_nodes,cfg.random_seed,current.target_nsigma)))
        key=(id(w.cache_group),token)
        if key==self.key:self.render();return
        self.reset(keep_label=True);self.key=key
        self.pending=(key,w.data,p,cfg,w.roles(),w.ordered_layers(),w.geometry_cache,w.cache_group,current.target_nsigma,current.failure_threshold)
        w.width_yield.label.set_extra('重构良率 · 计算中 [0/10]','按完整输入偏移分布检查最终固定RDL；结果未完成。')
        self.timer.start()
    def start(self):
        if self.worker or self.pending is None or self.w._closing:return
        w=self.w
        # Foreground preview owns route construction; background analyses reuse
        # its completed plan instead of building the same style a second time.
        if w.preview_workers or w.preview_pending or (getattr(w,'cut_drag',None) and w.cut_drag.state is not None):
            self.timer.start(120);return
        from .scheduling import admission,load_snapshot
        from .reconstruction_workers import pose_worker_memory
        key,data,p,cfg,roles,order,cache,group,level,threshold=self.pending
        memory=pose_worker_memory(cache)
        admitted=admission(len(w._tasks),memory,snapshot=load_snapshot(process_memory_mb=memory))
        if not admitted['start']:self.timer.start(250);return
        self.pending=None
        completed=getattr(getattr(self.w,'engine',None),'reconstructor',None)
        compatible=(completed is not None and completed._plans is not None and
                    completed.model.data is data and completed.model.roles==roles and
                    completed.model.connections.order==order and completed.settings.reconstruction_key()==cfg.reconstruction_key()
                    and replace(completed.p,target_nsigma=0)==p)
        from .gui import Worker
        from .reconstruction_workers import run_background
        from time import perf_counter
        began=perf_counter()
        def work(_):
            def calculate():
                from .reconstruction_workers import plan_snapshot
                prepared=plan_snapshot(completed) if compatible else None
                geometry=cache or (completed.model.cache if compatible else None)
                case=completed.model.case if compatible else None
                memory_limit=admitted['load']['memory_budget_mb']
                threads=admitted['threads']
                # The coordinator owns one address space as well as its pose workers.
                processes=min(admitted['processes'],max(1,memory_limit//memory-1))
                args=(data,case,roles,order,geometry,p,cfg,prepared,level,threshold,
                      threads,processes,memory_limit)
                return run_background(args,worker.cancelled,worker.publish,
                                      lambda message:w.log_bus.emit('重构良率：'+message),worker.progress.emit)
            return group.values.get_or_compute(key[1],calculate)
        worker=Worker(work,self.w)
        worker.report_progress=False
        self.worker=worker
        w.log_bus.emit('重构良率：后台计算开始')
        def apply_value(value):
            if 'evidence' in value and self.evidence is not value['evidence']:
                self.evidence=value['evidence'];self.w._problem_tag=None
                self.w.fill_issues()
                self.w.filter_changed(pending_ok=True)
                self.w.reconstruction_overlay.draw();self.w.drc_overlay.draw();self.w.render_scene()
            if 'yield' in value:
                self.bank=value['yield'];self.render()
                if 'evidence' not in value:
                    self.w.fill_issues();self.w.drc_overlay.draw();self.w.render_scene()
        def accept(value):
            if value is None or self.key!=key or self.w._closing or worker.cancelled.is_set():return
            if isinstance(value,tuple):kind,bank=value;value={kind:bank}
            if getattr(getattr(self.w,'cut_drag',None),'state',None) is not None:
                merged=dict(self._deferred[1]) if self._deferred and self._deferred[0]==key else {}
                merged.update(value)
                self._deferred=(key,merged,apply_value)
                return
            apply_value(value)
        def failed(text):
            self.w.log_bus.emit('重构良率：'+text,'ERROR')
            if worker.cancelled.is_set() or '已取消' in text or 'CancelledError' in text:return
            if self.key==key:
                # A failed request must not block a later identical calculation.
                self.key=None
                self.w.width_yield.label.set_extra('重构良率 · 无法计算',text.split('Traceback')[0])
        def finish():
            self.worker=None;worker.deleteLater()
            state='已取消' if worker.cancelled.is_set() else '后台进程退出'
            w.log_bus.emit(f'重构良率：{state}，耗时 {perf_counter()-began:.3f} s')
            if w._closing:QtCore.QTimer.singleShot(0,w.close)
            else:
                w.cleanup_retired_sessions()
                if self.pending:self.timer.start()
        shown=0
        def show_progress(percent,message):
            nonlocal shown
            if self.worker is not worker or worker.cancelled.is_set() or self.key!=key or self.bank is not None or w._closing:return
            step=max(shown,min(10,max(0,percent//10)))
            if step==shown:return
            shown=step
            w.width_yield.label.set_extra(f'重构良率 · 计算中 [{shown}/10]',message)
        worker.progress.connect(show_progress)
        worker.partial.connect(lambda _:accept(worker.take_partial()));worker.done.connect(accept);worker.failed.connect(failed);worker.finished.connect(finish)
        priority=QtCore.QThread.Priority.LowPriority if hasattr(QtCore.QThread,'Priority') else QtCore.QThread.LowPriority
        worker.start(priority)
    def flush_deferred(self):
        item=self._deferred
        self._deferred=None
        if item is not None and item[0]==self.key and not self.w._closing:
            item[2](item[1])
    def render(self):
        if self.bank is None:return
        from .width_yield import percentage_text
        from .reconstruction_tail import probability_text
        b=self.bank;decimals=self.w.view_settings.width_yield_decimals
        from math import erfc,inf,sqrt
        lo,hi=b['failure_interval']
        level=b['scale_nsigma']
        threshold=erfc(level/sqrt(2.)) if 0.<level<inf else 0.
        value,deterministic=b['value'],b['deterministic']
        if value is None or (not deterministic and value<=threshold):
            text='重构良率 --%'
        else:
            text='重构良率 '+('' if deterministic else '≈')+percentage_text(value,b['failure'],decimals)
        failure=probability_text(dict(estimate=b['failure'] if b['failure'] or deterministic else None,
            log_estimate=b['failure_log'],threshold=threshold,upper=hi,precision_pending=lo<threshold<=hi),
            decimals,level_filter=not deterministic)
        tip=f"{b['scope']}\n联合检查 {b['total']:,} 个姿态。失效概率估计 {failure}。\n统计置信界 {percentage_text(lo,0.,decimals)} ～ {percentage_text(hi,0.,decimals)}。"
        self.w.width_yield.label.set_extra(text,tip)
        if self.w.result is not None:self.w.result['reconstruction_yield']=b


class ConstraintFeedback:
    def __init__(self,w):
        self.w=w;self.worker=None;self.pending=None;self.ticket=0;self.context=None
        self.timer=QtCore.QTimer(w);self.timer.setSingleShot(True);self.timer.setInterval(40);self.timer.timeout.connect(self.start)
    def cancel(self):
        self.ticket+=1;self.pending=None;self.timer.stop()
        if self.worker:self.worker.cancelled.set()
    def request(self,frame,settings):
        self.cancel();w=self.w
        self.pending=(self.ticket,frame,settings,w.data,w.params(),w.roles(),w.ordered_layers(),w.geometry_cache,getattr(w.engine,'reconstructor',None))
        self.timer.start()
    def start(self):
        if self.worker or self.pending is None or self.w._closing:return
        ticket,frame,cfg,data,p,roles,order,cache,current=self.pending;self.pending=None
        from .gui import Worker
        # The foreground may lease/reset w.engine before this timer runs.
        # Keep the completed source solver captured with the drag snapshot.
        pool=clone_plan_pool(current.plan_pool) if current is not None else {}
        changed=tuple(frame.get('_reconstruction_changed_refs',()))
        base=getattr(current,'_base_plans',None)
        local_pool=clone_plan_pool({'local':[q for q in base if (q['layer'],q['index']) in changed]}) if base is not None and changed else None
        def reconstruction(progress):
            key=logical_fingerprint((data.geometry_id,roles,order,asdict(p),cfg.drc_tolerance_um))
            if self.context is None or self.context[0]!=key:
                from .core import build_case
                from .stack import Connections
                from .contact import ContactModel
                from .reconstruction_rules import FixedRules
                con=Connections(data,roles,order,cache.geometries);case=build_case(data,roles,connections=con)
                model=ContactModel(data,case,roles,con,cache,parameters=p)
                self.context=(key,FixedRules(model,p,cfg))
            if cfg.links_fixed_vias or cfg.reconstruction_boundary_mode!='perpendicular':
                from .reconstruction import Reconstructor
                rebuilt=Reconstructor(self.context[1].model,p,cfg,plan_pool=pool)
                try:
                    if not changed or cfg.links_fixed_vias:return rebuilt.frame(frame['states'],progress=progress)
                    have_local={(q['layer'],q['index']) for q in local_pool['local']} if local_pool is not None else set()
                    prev_boxed=set(getattr(current,'auto_ignored_boxed',()))
                    needs_rebuild=any((ref in rebuilt.box_refs and ref not in have_local) or (ref in prev_boxed and ref not in rebuilt.box_refs) for ref in changed)
                    if local_pool is not None and not needs_rebuild:
                        from .reconstruction_zones import expand
                        rebuilt.auto_following=set(current.auto_following);rebuilt.auto_ignored=dict(current.auto_ignored);rebuilt.safe_vias=dict(current.safe_vias)
                        rebuilt.auto_ignored_boxed=prev_boxed
                        rebuilt._envelopes=current._envelopes;rebuilt._plans=expand(rebuilt,local_pool['local'])
                    elif needs_rebuild:
                        rebuilt.vias_by_target={ref:rebuilt.vias_by_target[ref] for ref in changed if ref in rebuilt.vias_by_target}
                        rebuilt._envelopes=current._envelopes
                    local=rebuilt.frame(frame['states'],targets=changed,diagnostics=False,progress=progress,_raw=True)
                    frame_data=frame['reconstruction'];refs=set(changed)
                    copper={k:[v for v in rows if not any((k,i) in refs for i in v['indices'])] for k,rows in frame_data['replacements'].items()}
                    for k,rows in local['replacements'].items():copper.setdefault(k,[]).extend(rows)
                    pieces=[dict(q) for q in frame_data['pieces'] if (q['layer'],q['index']) not in refs]+local['pieces']
                    from .topology_routing import resolve
                    copper,pieces,repaired,blocked=resolve(rebuilt,copper,pieces,frame['states'])
                    return dict(frame_data,pieces=pieces,replacements=copper,violations=self.context[1].check(copper,frame['states'],progress),
                                original_violations=self.context[1].nominal_check(),constraints_complete=True,repair_refs=repaired,hard_failures=blocked,electrically_valid=not bool(blocked))
                finally:rebuilt.cache.close()
            return self.context[1].check(frame['reconstruction']['replacements'],frame['states'],progress)
        def work(progress):
            value=reconstruction(lambda n,t:progress(round(n*.6),t))
            result=value if isinstance(value,dict) else dict(frame['reconstruction'],pieces=[dict(q) for q in frame['reconstruction']['pieces']],violations=value,constraints_complete=True)
            from .drc import GlobalDRC
            from .current_drc import locations
            if getattr(self,'drc_context',None) is not self.context:
                self.drc_context=self.context;self.global_drc=GlobalDRC(self.context[1].model,p)
            drc=self.global_drc.frame(frame['states'],result['replacements'],cfg,lambda n,t:progress(60+round(n*.4),t))
            return result,drc,locations(drc)
        worker=Worker(work,self.w);self.worker=worker;self.w.watch_worker(worker,'拖动约束检查',quiet=True)
        def accept(value):
            w=self.w
            if ticket!=self.ticket or w.current_frame is not frame or w._closing:return
            data,drc,locations=value
            if data.get('hard_failures'):
                from .topology_routing import failure_message
                w.log_bus.emit(failure_message(data['hard_failures']),'ERROR')
                from .reconstruction_diagnostic import display
                data=display(data,frame['rotation_centers'],frame['states'])
            violations=data['violations']
            from .reconstruction import decorate_problems
            decorate_problems(data)
            w.current_frame=dict(frame,reconstruction=data,drc=drc,drc_locations=locations,drc_pending=False)
            w.plot_layout(preserve=True)
            w.statusBar().showMessage(f'重构约束：{len(violations)} 组违规' if violations else '当前固定RDL线宽、线距及过孔包围量检查通过')
        def finish():
            self.worker=None;worker.deleteLater()
            if self.pending and not self.w._closing:self.timer.start()
        worker.done.connect(accept);worker.finished.connect(finish);worker.start()


def clone_plan_pool(pool,*,memo=True):
    """Immutable geometries may be shared; mutable memo dictionaries may not."""
    from collections import OrderedDict
    clones={};out={}
    for key,entries in pool.items():
        copied=[]
        for entry in entries:
            q=dict(entry);plan=entry.get('plan')
            if plan is not None:
                if id(plan) not in clones:
                    clone=object.__new__(type(plan));clone.__dict__=dict(plan.__dict__)
                    clone.__dict__.pop('_connection_data',None)
                    clone.cache=dict(plan.cache) if memo else {}
                    clone.pose_memo=OrderedDict(plan.pose_memo) if memo else OrderedDict()
                    if not memo:clone.memo_bytes=0
                    clones[id(plan)]=clone
                q['plan']=clones[id(plan)]
            copied.append(q)
        out[key]=copied
    return out
