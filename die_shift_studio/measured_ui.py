"""Qt owner of the opt-in local measured-output API and bounded batch jobs."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict,replace
from pathlib import Path
import json,os,threading,time,uuid
import numpy as np
from .qt_compat import QtCore,QtWidgets as W,Signal
from .measured_core import Options,Session,write_gds
from .resources import cancellation_scope,resource_profile,cancel_check,budget_scope


class MeasuredOutput(QtCore.QObject):
    incoming=Signal(object,object,object);finished=Signal(str,object,object)
    def __init__(self,w,layout):
        super().__init__(w);self.w=w;self.server=None;self.session=None;self.options=Options();self.jobs=OrderedDict();self._jobs_lock=threading.Lock()
        self.pending_enable=False;self.pool=None;self.generation=0;self.batch=None;self.current=None;self.render_engine=None;self.ready=False;self.last_error=None;self.transition=None;self.running={};self.stopping=False;self.requests=OrderedDict();self._lock_signature=None;self._sealing={};self._worker_pool=None;self._worker_pool_key=None
        self.incoming.connect(self.dispatch);self.finished.connect(self.complete)
        self.toggle=W.QCheckBox('实测输出');self.toggle.setStyleSheet('font-weight:bold; padding:4px 2px;');layout.addWidget(self.toggle)
        self.settings_header,self.settings_body,form=w.collapsible(layout,'实测输出参数',w.setting_sections);self.toggle.toggled.connect(self.toggled)
        self.directory=W.QLineEdit();self.directory.setPlaceholderText('输出目录，可通过output.configure设置');form.addRow('输出目录',self.directory)
        self.memory=W.QSpinBox();self.memory.setRange(0,1048576);self.memory.setSpecialValueText('自动');self.memory.setSingleStep(128);form.addRow('最大内存 / MB',self.memory)
        self.threads=W.QSpinBox();self.threads.setRange(0,256);self.threads.setSpecialValueText('自动');form.addRow('最大线程',self.threads)
        self.endpoint=W.QLabel();self.endpoint.setWordWrap(True);form.addRow(self.endpoint)
        self.timer=QtCore.QTimer(self);self.timer.setInterval(75);self.timer.timeout.connect(self.tick);self.timer.start()
        w.task_control.button.clicked.connect(lambda:self.stop() if self.active() else None)
    def configuration(self):return asdict(Options.from_dict(dict(output_directory=self.directory.text(),max_memory_mb=self.memory.value(),max_threads=self.threads.value())))
    def restore(self,values,force=False):
        # An active controller's chosen destination/limits apply across project
        # switches. Ordinary GUI opening still restores per-project preferences.
        if self.active() and not force:return
        self.options=Options.from_dict(values);self.directory.setText(self.options.output_directory);self.memory.setValue(self.options.max_memory_mb);self.threads.setValue(self.options.max_threads)
    def active(self):return self.server is not None
    def apply_lock(self,force=False):
        locked=bool(self.w.remote_locked)
        busy=bool(self.running or self.transition or self.w._tasks)
        sig=(self.active(),locked,self.stopping,self.pending_enable,busy)
        if not force and sig==self._lock_signature:return
        self._lock_signature=sig
        if hasattr(self.w,'manual_preview'):self.w.manual_preview.setEnabled(not self.active())
        for i in range(min(3,self.w.controls.count())):self.w.controls.widget(i).setEnabled(not locked)
        for widget in (self.w.run_button,self.w.job_combo,self.w.save_button,self.w.preview_tabs):widget.setEnabled(not locked)
        for name in ('reconstruction_toggle','width_toggle','show_issues','space_toggle','probability_toggle','footprint_toggle'):
            widget=getattr(self.w,name,None)
            if widget is not None:widget.setEnabled(not locked and (name not in ('reconstruction_toggle','show_issues') or getattr(getattr(self.w,'native_tools',None),'available',None) is not False))
        for widget in (self.directory,self.memory,self.threads):widget.setEnabled(not self.active())
        self.toggle.setEnabled(not self.stopping and not self.pending_enable and getattr(getattr(self.w,'native_tools',None),'available',None) is not False)
        if locked:
            self.w.task_control.button.setVisible(busy)
            self.w.task_control.button.setEnabled(not self.stopping)
    def toggled(self,on):
        if on:
            try:self.enable()
            except Exception as exc:
                self.toggle.blockSignals(True);self.toggle.setChecked(False);self.toggle.blockSignals(False)
                self.w.error(f'实测输出未启动，外部程序暂时无法提交任务。请检查服务配置。\n{exc}')
        else:self.stop(disable=True)
    def enable(self,endpoint=None):
        if self.active():return
        w=self.w
        if getattr(getattr(w,'native_tools',None),'available',None) is False:raise ValueError('实测输出需要 KLayout，请在设置中配置安装位置。')
        if w.worker is not None or w.preview_workers or w._tasks:
            self.pending_enable=True;self.toggle.setEnabled(False)
            w.statusBar().showMessage('等待当前任务完成后开启实测输出');return
        self.pending_enable=False
        w.cut_drag.cancel();w.exit_region_mode()
        self.options=Options.from_dict(self.configuration())
        self.saved_overlays=getattr(self,'startup_overlays',None) or {name:w.overlay_widget(name).isChecked() for name in ('reconstruction','width','drc','space','probability')}
        # Saving is a prerequisite; no IPC endpoint exists if persistence fails.
        if w.data is not None:
            from .jobs import job_path
            path=w.project_path or job_path(w.jobs_dir,'实测自动保存_'+time.strftime('%Y%m%d_%H%M%S')+'_'+uuid.uuid4().hex[:6])
            w.write_project(path);w.refresh_jobs()
        w.stop_animation();w.cancel_previews();w.mouse_die.exit();w.exit_region_mode()
        self.startup_overlays=None
        from .local_ipc import Server
        home=Path(os.environ.get('LOCALAPPDATA',Path.home()/'.local'/'state'))/'DieShiftAnalyze'/'ipc'
        requested=endpoint or getattr(w,'requested_ipc_endpoint',None)
        def dispatch(request,event,reply):
            cmd=request.get('command')
            if cmd=='ping':
                reply.update(status='completed',result=dict(protocol=1,ready=self.ready,enabled=self.active()))
                event.set();return
            if cmd=='task.get':
                key=(request.get('args') or {}).get('task_id')
                with self._jobs_lock:
                    job=self.jobs.get(key)
                    snap=dict(job) if job is not None else None
                if snap is not None:
                    reply.update(status='completed',result=snap)
                    event.set();return
            if cmd=='task.get_many':
                keys=(request.get('args') or {}).get('task_ids')
                if (not isinstance(keys,list) or not 1<=len(keys)<=64
                        or any(not isinstance(key,str) or len(key)>128 for key in keys)):
                    reply.update(status='error',error=dict(type='ValueError',message='task_ids 须包含 1～64 个任务编号'))
                else:
                    with self._jobs_lock:
                        states={key:dict(self.jobs[key]) for key in keys if key in self.jobs}
                    reply.update(status='completed',result=states)
                event.set();return
            self.incoming.emit(request,event,reply)
        if requested:self.server=Server(requested,dispatch)
        else:
            try:self.server=Server(home/'endpoint.json',dispatch)
            except RuntimeError:
                self.server=Server(home/('endpoint-'+str(os.getpid())+'-'+uuid.uuid4().hex[:12]+'.json'),dispatch)
        w.requested_measured=False # startup-only guard; ordinary editing resumes after disabling IPC
        for name in self.saved_overlays:
            widget=w.overlay_widget(name);widget.blockSignals(True);widget.setChecked(False);widget.blockSignals(False)
        w.width_yield.reset();w.reconstruction_yield.reset();w.constraint_feedback.cancel()
        if hasattr(w,'analysis'):w.analysis.cancel()
        for timer_name in ('cache_status_timer','viewport_timer','coverage_timer','issue_navigation'):
            timer=getattr(w,timer_name,None)
            if timer is not None:timer.stop()
        if hasattr(w,'reconstruction_overlay'):w.reconstruction_overlay.pulse_timer.stop()
        self.endpoint.setText(str(self.server.endpoint));w.remote_locked=True;w.progress.hide();self.ready=False;self.last_error=None;self.current=None
        w.set_runtime_recording(False)
        from .resources import effective_resource_quota
        profile=resource_profile();cpu=profile['cpu']
        quota_w,_=effective_resource_quota(workers=self.options.max_threads)
        cpu_target=min(cpu,quota_w) if quota_w else max(1,cpu-1 if cpu>=4 else cpu)
        self.pool=ThreadPoolExecutor(max_workers=max(2,min(32,cpu_target)),thread_name_prefix='dsa-measured')
        self.transition={'job':self.new_job('session.freeze'),'phase':'freeze'} if w.data is not None else None;self.apply_lock(force=True)
    def new_job(self,command):
        key=uuid.uuid4().hex
        with self._jobs_lock:
            self.jobs[key]=dict(task_id=key,command=command,status='queued',progress=0,created=time.time())
            while len(self.jobs)>10000:
                protected=set(self.batch['inflight']) if self.batch else set()
                old=next((k for k,v in self.jobs.items() if k not in protected and v['status'] in ('completed','error','cancelled')),None)
                if old is None:break
                del self.jobs[old]
        return key
    def submit(self,command,fn,kind='',job=None):
        if not self.running and not self.w._tasks:self.w.task_control.checkpoint()
        key=job or self.new_job(command);event=threading.Event();gen=self.generation
        from .jobs import measured_workspace
        area=measured_workspace(self.w.project_path) if self.w.project_path else self.w.jobs_dir
        issue_path=area/'Cache'/'MeasuredDiagnostics.sqlite'
        issue_writer=self.batch.get('issue_writer') if kind=='batch.pose' and self.batch else None
        self.running[key]=(event,gen,kind)
        with self._jobs_lock:self.jobs[key]['status']='running'
        def work():
            try:
                with cancellation_scope(event):
                    result=fn();cancel_check()
                    from .measured_issues import write
                    if kind=='preview':
                        product,engine=result;frame,snapshot,details=product;result=((frame,snapshot,write(issue_path,key,details)),engine)
                    elif isinstance(result,dict):
                        result=write(issue_path,key,result,writer=issue_writer)
                self.finished.emit(key,result,None)
            except Exception as exc:
                import traceback
                trace=traceback.format_exc()
                if kind.startswith('batch.'):
                    # The measured runtime view is intentionally disabled.
                    try:
                        log_dir=area/'logs';log_dir.mkdir(parents=True,exist_ok=True)
                        with (log_dir/'MeasuredOutput-errors.log').open('a',encoding='utf8') as log:
                            log.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {command} {key}\n{trace}\n')
                    except OSError:
                        traceback.print_exc()
                else:
                    self.w.log_bus.emit(trace,'ERROR')
                payload=getattr(exc,'frame',None)
                if payload is not None:
                    from .measured_issues import write
                    try:
                        with cancellation_scope(event):
                            cancel_check()
                            payload=dict(payload,ipc_details=write(issue_path,key,getattr(exc,'details',{}),writer=issue_writer))
                    except Exception as storage_error:
                        payload=dict(payload,ipc_details=dict(drc_status='catalog_write_error',message=str(storage_error)))
                self.finished.emit(key,payload,(type(exc).__name__,str(exc)))
        executor=self.batch['executor'] if kind=='batch.pose' and self.batch else self.pool
        executor.submit(work);return dict(status='accepted',task_id=key)
    def complete(self,key,result,error):
        event,gen,kind=self.running.pop(key,(None,-1,''));job=self.jobs.get(key)
        if job is None:return
        if gen!=self.generation or (event and event.is_set()):
            if kind=='prepare' and result is not None:result.close()
            if kind=='preview' and result is not None:result[1].close()
            with self._jobs_lock:job.update(status='cancelled',error={'type':'Cancelled','message':'已取消，未应用过期结果'})
        elif error:
            err=dict(type=error[0],message=error[1])
            with self._jobs_lock:job.update(status='error',error=err)
            self.w.log_bus.emit('实测输出 '+key+'：'+error[1],'ERROR')
            if kind=='prepare':self.ready=False;self.last_error=err
            if isinstance(result,dict) and result.get('diagnostic_only'):
                with self._jobs_lock:job['result']=result.get('ipc_details',{})
                self.show_diagnostic(result)
        else:
            if kind=='prepare':
                if self.session and self.session is not result:self.session.close()
                self.session=result;self.w.case=result.case;self.w.geometry_cache=result.cache;self.ready=True;self.last_error=None;result={'ready':True,'project':str(self.w.project_path)}
            elif kind=='preview':
                (frame,snapshot,details),engine=result;self.current=(frame,snapshot,details);w=self.w
                if self.render_engine:self.render_engine.close()
                self.render_engine=engine;w.engine=engine
                w.current_frame=frame;w.shown_states=frame['states'];w.manual_states=frame['states'];w.active_preview=None
                w.reconstruction_toggle.blockSignals(True);w.reconstruction_toggle.setChecked(True);w.reconstruction_toggle.blockSignals(False)
                w.statusBar().showMessage('实测预览完成；按指令的实际旋转中心计算，工程参数保持原值。')
                w.reconstruction_yield.evidence=None;w.update_state_table(frame['states']);w.plot_layout(preserve=True);w.fill_issues();result=details
            if isinstance(result,dict) and result.get('diagnostic_only'):
                message='当前姿态存在无法重构的连接，已显示诊断断口，禁止制造输出'
                self.w.log_bus.emit(message,'ERROR')
                with self._jobs_lock:job.update(status='error',progress=100,result=result,error=dict(type='ReconstructionFailure',message=message))
            else:
                with self._jobs_lock:job.update(status='completed',progress=100,result=result,finished=time.time())
        if kind=='batch.pose' and self.batch:
            self.batch['inflight'].discard(key);self.batch['completed']+=1
            if job['status']!='completed':
                self.batch['failed']+=1
                if len(self.batch['failures'])<100:self.batch['failures'].append(key)
        if kind=='batch.seal':
            self._sealing.pop(key,None)
        if kind=='batch.end' and self.batch and not any(v[2]=='batch.pose' for v in self.running.values()):
            self.close_batch()
            self._close_worker_pool()
            if self.session and not self._sealing:self.session.close() # release per-thread clones, keep shared nominal plans
        self.apply_lock()
    def show_diagnostic(self,frame):
        w=self.w;self.current=None;w.current_frame=frame;w.shown_states=frame['states'];w.manual_states=frame['states'];w.active_preview=None
        w.reconstruction_toggle.blockSignals(True);w.reconstruction_toggle.setChecked(True);w.reconstruction_toggle.blockSignals(False)
        w.plot_layout(preserve=True);w.fill_issues()
    def fail_transition(self,message):
        if self.transition:
            if self.w.data is self.transition.get('previous_data') and 'previous_overlays' in self.transition:self.saved_overlays=self.transition['previous_overlays']
            self.last_error=dict(type='ProjectError',message=str(message))
            with self._jobs_lock:self.jobs[self.transition['job']].update(status='error',error=self.last_error)
            self.transition=None;self.ready=False
            self.w.statusBar().showMessage('实测准备失败：'+str(message).splitlines()[0]+'；关闭实测输出后可调整工程。')
    @staticmethod
    def check_batch_memory(batch, *, force=False):
        if not batch['baseline']:return
        message='批次增量内存超过配置上限；已分段暂存，任务未输出，请降低并发或提高预算'
        if batch['over_budget']:raise MemoryError(message)
        now=time.monotonic()
        if not force and now-batch['budget_sample']<.25:return
        with batch['budget_lock']:
            if batch['over_budget']:raise MemoryError(message)
            if not force and now-batch['budget_sample']<.25:return
            batch['budget_sample']=now
            import psutil
            budget=batch['memory_mb']//5 if batch['processes'] else batch['memory_mb']
            if psutil.Process().memory_info().rss-batch['baseline']<=budget*1024**2:return
            batch['over_budget']=True
        with batch['lock']:batch['store'].flush()
        raise MemoryError(message)

    def _close_worker_pool(self):
        pool=self._worker_pool
        self._worker_pool=None
        self._worker_pool_key=None
        if pool is not None:
            try:
                pool.close()
            except Exception:
                pass

    def close_batch(self):
        batch=self.batch
        if batch is None:return
        self.batch=None
        batch['executor'].shutdown(wait=False,cancel_futures=True)
        try:
            if batch.get('processes'):
                batch['processes'].close()
        finally:
            try:
                if batch.get('issue_writer'):
                    batch['issue_writer'].close()
            finally:
                try:
                    batch['store'].close()
                except Exception:
                    pass

    def tick(self):
        w=self.w
        if self.pending_enable and not (w.worker or w.preview_workers or w._tasks):
            self.pending_enable=False
            if not w._closing:self.toggled(True)
            self.apply_lock()
        if self.stopping and not self.running and not w._tasks:
            if self.batch:
                self.close_batch()
                if self.session:self.session.close()
            self._close_worker_pool()
            self._sealing.clear()
            if self.session and not self.active():self.session.close();self.session=None
            self.stopping=False
            self.ready=self.session is not None
            if not self.active():
                if self.render_engine:self.render_engine.close();self.render_engine=None
                if not getattr(w,'_closing',False):
                    w.remote_locked=False
                    w.set_runtime_recording(True)
                    w.current_frame=None;w.shown_states=None;w.manual_states=None;w.active_preview=None;w.engine=None
                    for name,enabled in getattr(self,'saved_overlays',{}).items():
                        widget=w.overlay_widget(name);widget.blockSignals(True);widget.setChecked(enabled);widget.blockSignals(False)
                    if w.data is not None:
                        w.plot_layout(preserve=True);w.request_preview()
                        w.statusBar().showMessage('实测输出已关闭，恢复工程参数和零偏移预览。')
                    if hasattr(w,'cache_status_timer'):w.cache_status_timer.start()
                    self.timer.setInterval(75)
                    self.apply_lock(force=True);w.task_control.button.hide();w.task_control.button.setEnabled(True)
        if self.active():
            self.apply_lock()
            desired=250 if self.batch else 75
            if self.timer.interval()!=desired:self.timer.setInterval(desired)
        if self.transition and not w.worker and not w.preview_workers and not w._tasks:
            t=self.transition;self.transition=None
            if w.data is None:
                self.transition=t;self.fail_transition('工程未能打开');return
            try:
                data,roles,motions,p,settings,cache=w.data,w.roles(),w.motions(),w.params(),w.view_settings,w.geometry_cache
                compensation=w.output_compensation();selected=w.export_layers()
                existing_case=w.case
            except Exception as exc:
                self.transition=t;self.fail_transition(str(exc));return
            def prepare():
                from .core import build_case
                from .fast_preview import GeometryCache
                actual_cache=cache or GeometryCache(data)
                case=existing_case or build_case(data,roles,layer_order=t['order'])
                session=Session(data,case,roles,motions,p,settings,actual_cache,compensation=compensation,export_layers=selected)
                try:
                    session.prepare_output()
                    if t.get('plan'):session.prepare()
                    return session
                except Exception:session.close();raise
            t['order']=w.ordered_layers()
            self.submit('session.prepare' if t.get('plan') else 'session.freeze',prepare,'prepare',t['job'])
    def stop(self,disable=False):
        self.pending_enable=False;self.generation+=1;self.ready=False;self.current=None
        if self.batch and self.batch.get('processes'):
            self.batch['processes'].stop.set()
        if self._worker_pool is not None:
            self._worker_pool.stop.set()
        for event,_,_ in self.running.values():event.set()
        if self.transition:
            with self._jobs_lock:self.jobs[self.transition['job']]['status']='cancelled'
            self.transition=None
        self.w.task_control.cancel();self.stopping=True
        if disable:
            if hasattr(self.w,'_effective_configured_limits'):
                from .resources import configure_limits
                eff_t,eff_m=self.w._effective_configured_limits()
                configure_limits(eff_t,eff_m)
            if self.server:self.server.close();self.server=None
            if self.pool:
                old_pool=self.pool;self.pool=None
                old_pool.shutdown(wait=False,cancel_futures=True)
                if getattr(self.w,'_closing',False):
                    # Reap worker pool & detached thread pool off the Qt UI thread so
                    # app.shutdown replies immediately and closeEvent never deadlocks.
                    def _drain(p=old_pool):
                        try:p.shutdown(wait=True,cancel_futures=True)
                        except Exception:pass
                        self._close_worker_pool()
                    t=threading.Thread(target=_drain,name='dsa-shutdown-drain',daemon=True)
                    t.start()
                    getattr(self,'_shutdown_threads',None) or setattr(self,'_shutdown_threads',[])
                    self._shutdown_threads.append(t)
        self.apply_lock()
    def dispatch(self,request,event,reply):
        try:
            if request['id'] in self.requests and request['command'] not in ('info','ping','task.get','task.issues'):reply.update(self.requests[request['id']])
            else:reply.update(self.command(request['command'],request.get('args',{})))
        except Exception as exc:reply.update(status='error',error=dict(type=type(exc).__name__,message=str(exc)))
        finally:
            # Busy did not accept work. The same operation ID may retry later.
            if request['command'] not in ('info','ping','task.get','task.issues') and reply.get('error',{}).get('type')!='Busy':self.requests[request['id']]=dict(reply)
            while len(self.requests)>10000:self.requests.popitem(last=False)
            event.set()
    def command(self,command,args):
        w=self.w
        if command=='ping':return dict(status='completed',result=dict(protocol=1,ready=self.ready,enabled=self.active()))
        if command=='task.get':
            key=args.get('task_id')
            with self._jobs_lock:
                if key not in self.jobs:raise ValueError('任务不存在或历史已过期')
                return dict(status='completed',result=dict(self.jobs[key]))
        if command=='task.issues':
            with self._jobs_lock:
                job=self.jobs.get(args.get('task_id'),{})
                catalog=job.get('result',{}).get('issue_catalog')
            if not catalog:raise ValueError('该任务尚无完整问题目录；请先查询task.get')
            from .measured_issues import page
            return dict(status='completed',result=page(catalog,args.get('offset',0),args.get('limit',128)))
        if command=='info':
            return dict(status='completed',result=dict(ready=self.ready,last_error=self.last_error,preparing_task=self.transition['job'] if self.transition else next((key for key,v in self.running.items() if v[2]=='prepare'),None),project=str(w.project_path) if w.project_path else None,
                source=w.data.path if w.data else None,top_cell=w.data.top_name if w.data else None,
                die_count=len(w.case['dies']) if w.case else 0,parameters=__import__('die_shift_studio.core',fromlist=['clean_json']).clean_json(asdict(w.params())) if w.data else {},
                current_pose=[dict(die=i+1,dx_um=float(z[0]),dy_um=float(z[1]),angle_deg=float(np.rad2deg(z[2])),rotation_center_um=list(self.current[0]['rotation_centers'][i])) for i,z in enumerate(self.current[0]['states'])] if self.current else None,
                roles=w.roles() if w.data else {},board_bounds_um=list(w.case['board'].bounds) if w.case else None,
                dies=[dict(die=i+1,center_um=list(d.centroid.coords[0]),bounds_um=list(d.bounds)) for i,d in enumerate(w.case['dies'])] if w.case else [],
                options=asdict(self.options),running=list(self.running),batch=self.batch['id'] if self.batch else None,
                batch_owner=self.batch.get('client_id') if self.batch else None,
                sealing_tasks=list(self._sealing.keys()),
                sealing_owner=next(iter(self._sealing.values()),None),
                instance_id=self.server.instance_id if self.server else None,
                session_identity=self.session.identity if self.ready and self.session else None))
        if not self.active():raise RuntimeError('实测输出已关闭，不接受新的遥控命令')
        if command=='compute.cancel':self.stop();return dict(status='completed',result={'cancellation_requested':True,'running':list(self.running)})
        if command=='app.shutdown':
            w._closing=True;w._close_skip_autosave=True;self.stop(disable=True);QtCore.QTimer.singleShot(100,w.close);return dict(status='completed',result={'shutdown_requested':True})
        if self.stopping:raise RuntimeError('取消尚未完成，请等待running清空')
        if command in ('project.open','project.close'):
            if self.running or self.batch or self.transition:raise RuntimeError('请先取消或结束当前任务')
            self._close_worker_pool()
            if w.data and w.project_path:w.write_project(w.project_path)
            self.ready=False;self.last_error=None;self.current=None
            if self.render_engine:self.render_engine.close();self.render_engine=None
            if self.session:self.session.close();self.session=None
            if command=='project.close':
                w.reset_project();return dict(status='completed',result={'closed':True})
            path=Path(args['path']).expanduser().resolve()
            if not path.is_file():raise ValueError('工程文件不存在')
            from .project import normalize_project
            normalize_project(json.loads(path.read_bytes()))
            key=self.new_job(command);self.transition=dict(job=key,phase='load',previous_data=w.data,previous_overlays=dict(self.saved_overlays));w.load_project(path)
            return dict(status='accepted',task_id=key)
        if command=='output.configure':
            if self.batch or any(v[2]!='batch.seal' for v in self.running.values()):raise RuntimeError('任务执行期间不能修改输出配置')
            if set(args)-Options.__dataclass_fields__.keys():raise ValueError('未知输出选项')
            options=Options.from_dict({**asdict(self.options),**args})
            if 'output_directory' in args and options.output_directory and not Path(options.output_directory).is_dir():raise ValueError('输出目录不存在')
            self.options=options
            self.restore(asdict(self.options),force=True)
            from .resources import configure_limits
            vs=getattr(w,'view_settings',None)
            base_t=int(getattr(vs,'max_threads',0) or 0)
            base_m=int(getattr(vs,'max_memory_mb',0) or 0)
            req_t=min(options.max_threads,base_t) if (options.max_threads and base_t) else (options.max_threads or base_t)
            req_m=min(options.max_memory_mb,base_m) if (options.max_memory_mb and base_m) else (options.max_memory_mb or base_m)
            eff_t,eff_m=(w._effective_configured_limits(req_t,req_m)
                         if hasattr(w,'_effective_configured_limits') else (req_t,req_m))
            configure_limits(eff_t,eff_m)
            if w.data and w.project_path:w.write_project(w.project_path)
            return dict(status='completed',result=asdict(self.options))
        if command=='session.prepare':
            if self.running or self.batch or self.transition:raise RuntimeError('已有任务正在运行')
            self.last_error=None;key=self.new_job(command);self.transition=dict(job=key,phase='freeze',plan=True);return dict(status='accepted',task_id=key)
        if not self.ready or self.session is None:raise RuntimeError('尚未打开有效实测工程，查询info或调用project.open/session.prepare')
        if command=='preview.submit':
            if self.running or self.batch:raise RuntimeError('已有任务正在执行')
            rows=args['dies'];session=self.session
            from .measured_core import pose_parameters
            pose_parameters(session.case,session.p,rows)
            def preview():
                product=session.run(rows,preview=False,diagnostic=True);_,p=pose_parameters(session.case,session.p,rows)
                model,reconstructor=session.model(p)
                from .fast_preview import PreviewEngine
                engine=PreviewEngine(session.cache,session.case,session.roles,session.motions,p,None,session.case['connections'],contact_model=model)
                engine.reconstructor=reconstructor;engine.signature='measured-'+uuid.uuid4().hex
                return product,engine
            return self.submit(command,preview,'preview')
        if command=='export.gds':
            if self.running or self.current is None:raise RuntimeError('没有完成的实测预览，或任务尚未完成')
            _,snapshot,details=self.current
            if snapshot is None or details.get('diagnostic_only'):raise ValueError('失败姿态仅用于诊断显示，不能输出制造图纸')
            if details['connection_failure_count'] and not args.get('allow_failed',False):raise ValueError('存在未连接动区，拒绝正常生产输出；可显式allow_failed仅输出诊断用实际铜')
            destination=self.destination(args.get('filename','measured.gds'),'.gds')
            return self.submit(command,lambda:dict(write_gds(snapshot,destination,self.session.data.dbu_um),**details),'export')
        if command=='batch.begin':
            non_seal=[k for k,v in self.running.items() if v[2]!='batch.seal']
            if non_seal or self.batch:raise RuntimeError('已有任务或批次')
            client_id=args.get('client_id')
            if client_id is not None and (not isinstance(client_id,str) or len(client_id)!=32 or any(c not in '0123456789abcdef' for c in client_id)):raise ValueError('client_id须为32位小写十六进制')
            if self._sealing:
                if any(owner!=client_id for owner in self._sealing.values()):
                    raise RuntimeError('已有其他客户端的后台封存任务')
                if len(self._sealing)>=2:
                    return dict(status='error',error=dict(type='Busy',message='后台封存队列已满',retry_after_ms=200))
            from .oas_stream import Store
            from .oas_errors import choose_error_layer
            policy=args.get('output_policy','strict')
            if policy not in ('strict','omit_failed_regions'):raise ValueError('未知实测输出策略')
            nominal_bypass=args.get('nominal_bypass',False)
            if type(nominal_bypass) is not bool:raise ValueError('nominal_bypass须为布尔值')
            allow_drc_skip=args.get('allow_drc_skip',False)
            if type(allow_drc_skip) is not bool:raise ValueError('allow_drc_skip须为布尔值')
            create_cells=args.get('create_cells',True)
            if type(create_cells) is not bool:raise ValueError('create_cells须为布尔值')
            compress_output=args.get('compress_output')
            if 'compress_output' in args and type(compress_output) is not bool:raise ValueError('compress_output须为布尔值')
            share_fixed_rdl=args.get('share_fixed_rdl', True)
            if type(share_fixed_rdl) is not bool:raise ValueError('share_fixed_rdl须为布尔值')
            template = None
            template_sha256 = args.get('template_sha256')
            template_path = args.get('template_path')
            if template_path is not None or template_sha256 is not None:
                from .oas_template import read_template
                if not isinstance(template_path,str) or not isinstance(template_sha256,str):
                    raise ValueError('模板需要路径及SHA-256')
                template = read_template(template_path,template_sha256,self.session.data.dbu_um)
            occupied = set(self.session.cache.layers)
            if template is not None:
                occupied.update(template[1])
            error_layer=choose_error_layer(occupied)
            error2_layer=choose_error_layer(occupied,reserved=[error_layer])
            failure_layer=choose_error_layer(occupied,reserved=[error_layer,error2_layer])
            from .resources import effective_resource_quota
            profile=resource_profile();memory=self.options.memory_budget_mb(profile,measured=True)
            cpu=profile['cpu']
            quota_w,_=effective_resource_quota(workers=self.options.max_threads)
            # If another RealDataAnalyse instance is concurrently finalizing/saving OAS,
            # reserve CPU/RAM headroom so the two heavy jobs do not starve or OOM each other.
            finalize_busy=False
            try:
                from .worker_health import default_queue_lock_path, is_global_queue_disabled, is_lock_held
                finalize_busy=(not is_global_queue_disabled()) and is_lock_held(default_queue_lock_path('finalize'))
            except Exception:
                finalize_busy=False
            if finalize_busy:
                memory=min(memory,max(128,int(memory*.65)))
                cpu_target=min(max(2,cpu//2),quota_w) if quota_w else max(1,cpu//2)
            else:
                cpu_target=min(cpu,quota_w) if quota_w else max(1,cpu-1 if cpu>=4 else cpu)
            per_lane=max(96,int(self.session.cache.bytes*24/1024**2))
            lanes=max(1,min(cpu_target,int(memory*.85)//per_lane))
            if per_lane>memory:raise MemoryError(f'此图纸估计单任务需{per_lane} MB，超过批次内存限额{memory} MB')
            destination=self.destination(args.get('filename','measured.oas'),'.oas')
            try:
                import psutil
                baseline=psutil.Process().memory_info().rss
            except (ImportError,OSError):baseline=0
            requested_count=args.get('package_count',0)
            if type(requested_count) is not int or not 0<=requested_count<=10**9:
                raise ValueError('package_count须为非负整数')
            # Dedicated measured output locks the GUI and disables overlays/charts.
            # Frozen PyInstaller one-file EXEs unpack a private _MEI folder per
            # spawned process; cap frozen process lanes so disk/AV unpacking never
            # stalls the whole batch, while keeping multi-core parallelism.
            import sys
            frozen=bool(getattr(sys,'frozen',False))
            process_memory=max(224,per_lane+128)
            # BatchWorkers is now reused across all segments (V143+), so frozen EXEs pay the spawn
            # cost only once per run; allow up to 16 cores (still strictly bounded by memory).
            process_cap=(min(16,max(2,cpu-2 if cpu>=6 else cpu)) if frozen else (61 if os.name=='nt' else cpu))
            min_batch_for_spawn=16 if frozen else 4
            max_mem_lanes=max(0,int(memory*.85)//process_memory)
            process_lanes=min(lanes,process_cap,max_mem_lanes,max(1,requested_count//2) if requested_count else 0)
            pool_budget=int(memory*.85)
            reusable_pool=None
            if (self._worker_pool is not None
                    and self._worker_pool_key==(id(self.session),pool_budget)
                    and self._worker_pool.pool is not None
                    and not self._worker_pool.stop.is_set()
                    and not self._worker_pool.over_budget.is_set()
                    and not getattr(self._worker_pool.pool,'_broken',False)
                    and requested_count>=2
                    and 2<=self._worker_pool.count<=min(cpu_target,process_cap,max_mem_lanes)):
                reusable_pool=self._worker_pool
                self._worker_pool=None
                self._worker_pool_key=None
                lanes=reusable_pool.count
                use_processes=True
            else:
                self._close_worker_pool()
                use_processes=(process_lanes>=2 and requested_count>=min_batch_for_spawn)
                if use_processes:
                    lanes=process_lanes
            write_partial = args.get('write_partial_oas', True)
            if type(write_partial) is not bool:
                raise ValueError('write_partial_oas须为布尔值')
            skip_crc = args.get('skip_crc', False)
            if type(skip_crc) is not bool:
                raise ValueError('skip_crc须为布尔值')
            checkpoint = destination.with_name(destination.stem+'.'+uuid.uuid4().hex[:12]+'.partial.oas') if write_partial else None
            store=Store(destination.parent,self.session.data.dbu_um,max(1024**2,memory*1024**2//5),
                        checkpoint_destination=checkpoint,
                        error_layer=error_layer,error2_layer=error2_layer,failure_layer=failure_layer,template=template,
                        create_cells=create_cells,compress_output=compress_output,
                        private_layers=() if share_fixed_rdl else
                            {key for key, role in self.session.roles.items() if role=='固定RDL'},
                        static_layers=self.session.static_output_layers() if compress_output else (),
                        load_nominal=self.session._nominal_wkbs if compress_output else None,
                        die_cells=self.session.die_cell_bodies() if compress_output else None,
                        package_center=self.session.case['board'].centroid.coords[0],
                        write_crc=not skip_crc)
            from .jobs import measured_workspace
            from .measured_issues import IssueWriter
            issue_area=measured_workspace(w.project_path) if w.project_path else w.jobs_dir
            issue_writer=None
            try:
                issue_writer=IssueWriter(issue_area/'Cache'/'MeasuredDiagnostics.sqlite')
                executor=ThreadPoolExecutor(max_workers=lanes*2 if use_processes else lanes,thread_name_prefix='dsa-batch')
            except Exception:
                if issue_writer is not None:issue_writer.close()
                store.close()
                raise
            self.batch=dict(id=uuid.uuid4().hex,client_id=client_id,store=store,issue_writer=issue_writer,lock=threading.Lock(),path=destination,baseline=baseline,budget_lock=threading.Lock(),budget_sample=0.,over_budget=False,
                            executor=executor,processes=reusable_pool,pool_key=(id(self.session),pool_budget),pending=set(),inflight=set(),completed=0,failed=0,failures=[],ending=False,lanes=lanes,memory_mb=memory,template_sha256=template_sha256,semaphore=threading.Semaphore(lanes),output_policy=policy,nominal_bypass=nominal_bypass,allow_drc_skip=allow_drc_skip)
            if use_processes and reusable_pool is None:
                from .measured_workers import BatchWorkers
                try:
                    self.batch['processes']=BatchWorkers(self.session,lanes,pool_budget)
                except Exception:
                    self.close_batch()
                    raise
            return dict(status='completed',result=dict(batch_id=self.batch['id'],threads=lanes,execution='processes' if use_processes else 'threads',max_memory_mb=memory,queue_limit=lanes*4,template_sha256=template_sha256,output_policy=policy,nominal_bypass=nominal_bypass,allow_drc_skip=allow_drc_skip,create_cells=create_cells,compress_output=compress_output,translation_at_die_center=True,task_get_many=True,async_seal=True,error_layer=dict(layer=error_layer[0],datatype=error_layer[1],name='ERROR'),error2_layer=self.batch['store'].serious_layer_receipt(),failure_layer=dict(layer=failure_layer[0],datatype=failure_layer[1],name='FAIL')))
        if command=='batch.submit':
            batch=self.batch
            if batch is None or batch['ending']:raise RuntimeError('批次未开始或已结束接收')
            if args.get('batch_id')!=batch['id']:raise ValueError('批次标识不匹配，拒绝旧批次或其他控制端的请求')
            unfinished=batch['inflight']
            if len(unfinished)>=batch['lanes']*4:return dict(status='error',error=dict(type='Busy',message='批次队列已满',retry_after_ms=200))
            name=args['cell'];position=args['position_um'];rows=args['dies'];session=self.session
            use_nominal=args.get('use_nominal',False)
            if type(use_nominal) is not bool or (use_nominal and not batch['nominal_bypass']):
                raise ValueError('原图直出须在batch.begin明确启用')
            skip_drc=args.get('skip_drc',False)
            if type(skip_drc) is not bool or (skip_drc and (not batch['allow_drc_skip'] or use_nominal)):
                raise ValueError('跳过普通DRC须在batch.begin明确启用，且不能与原图直出同用')
            from .measured_core import batch_pose_rows
            rows=batch_pose_rows(session,rows,args.get('translation_at_die_center',False))
            if (not isinstance(name,str) or not 1<=len(name)<=120 or name=='TopCell' or name.startswith('G_')
                or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in name) or name in batch['pending']):raise ValueError('Cell名称无效、保留或重复')
            position=np.asarray(position,dtype=float)
            if position.shape!=(2,) or not np.isfinite(position).all() or np.max(abs(position))>1e9:raise ValueError('封装坐标须为有限XY，范围±1e9 μm')
            batch['pending'].add(name)
            def commit(store, insert):
                with batch['lock']:
                    cancel_check()
                    markers=insert()
                    if store.batch_geometry is not None:
                        # Compressed checkpoints replay and CRC the entire lot; holding
                        # batch['lock'] mid-batch stalls all workers and creates bursty
                        # progress jumps. Spool to SQLite periodically without blocking;
                        # store.write() writes the verified final OAS and checkpoint.
                        if store.count==1 and store.checkpoint_destination:
                            store.flush(checkpoint=True)
                        elif store.count%64==0:
                            store.flush(checkpoint=False)
                    elif store.checkpoint_destination and (store.count==1 or store.count>=max(64,2*store.checkpoint_count)):
                        store.flush()
                    return dict(cell=name,checkpoint=str(store.checkpoint_destination) if store.checkpoint_destination else None,
                                checkpoint_cells=store.checkpoint_count,**markers)
            def produce():
                store=batch['store']
                origin=session.case['board'].bounds[:2]
                if use_nominal:
                    receipt=commit(store,lambda:store.add_nominal(
                        name,position,origin,lambda:session.nominal_snapshot().layers,labels=session.labels,
                        load_snapshot=lambda:session.nominal_snapshot(compress_output=True)))
                    self.check_batch_memory(batch)
                    min_w, min_s = session.nominal_width_spacing()
                    extra_ws = {}
                    if min_w is not None:
                        extra_ws['min_width_um'] = min_w
                    if min_s is not None:
                        extra_ws['min_spacing_um'] = min_s
                    return dict(receipt,use_nominal=True,fixed_rdl_drc_checked=False,drc_passed=None,
                                position_um=position.tolist(),output_policy=batch['output_policy'],**extra_ws)
                while not batch['semaphore'].acquire(timeout=.1):cancel_check()
                try:
                    from .resources import serial_scope
                    try:
                        with budget_scope(lambda:self.check_batch_memory(batch)):
                            if batch['processes']:
                                (layers,fixed_sources,die_placements),details=batch['processes'].solve(
                                    rows,batch['output_policy'],skip_drc,store.compress_output is True)
                            else:
                                with serial_scope():
                                    _,snapshot,details=session.run(rows,preview=False,output_policy=batch['output_policy'],
                                                                   skip_drc=skip_drc,compress_output=store.compress_output is True,
                                                                   use_project_pivots=True)
                                layers,fixed_sources,die_placements=snapshot.layers,snapshot.fixed_sources,snapshot.die_placements
                            self.check_batch_memory(batch,force=True)
                    except Exception as exc:
                        if hasattr(exc,'details'):
                            from .measured_issues import place
                            exc.details=place(dict(exc.details,cell=name,position_um=position.tolist()),position)
                        raise
                finally:batch['semaphore'].release()
                from .measured_issues import place
                details=place(details,position)
                if details['connection_failure_count'] and not (batch['output_policy']=='omit_failed_regions' and details.get('partial_output') and details.get('omitted_region_count',0)>0):raise ValueError('存在未处理的连接失败，拒绝输出')
                cancel_check()
                packet=store.prepare(name,layers,position,origin,
                                     errors=details['drc_issues'],die_count=len(session.case['dies']),labels=session.labels,fixed_sources=fixed_sources,
                                     die_placements=die_placements,
                                     failure_outline=session.case['board'].wkb if details.get('connection_failure_count',0)>0 else None)
                cancel_check()
                return dict(commit(store,lambda:store.commit(packet)),**details)
            response=self.submit(command,produce,'batch.pose');batch['inflight'].add(response['task_id']);return response
        if command=='batch.end':
            batch=self.batch
            if batch is None or batch['ending']:raise RuntimeError('没有可结束的批次')
            if args.get('batch_id')!=batch['id']:raise ValueError('批次标识不匹配')
            async_seal=bool(args.get('async_seal',False))
            batch['ending']=True
            if async_seal and not batch['inflight'] and not batch['failed']:
                # Hand off OAS writing to a background seal task and immediately release self.batch
                # while keeping the warm BatchWorkers pool so the next segment can compute in parallel.
                store=batch['store']
                path=batch['path']
                lock=batch['lock']
                template_sha256=batch['template_sha256']
                owner=batch['client_id']
                processes=batch['processes']
                pool_key=batch.get('pool_key')
                issue_writer=batch.get('issue_writer')
                self.batch=None
                batch['executor'].shutdown(wait=False,cancel_futures=True)
                if issue_writer is not None:
                    issue_writer.close()
                if (processes is not None and processes.pool is not None
                        and not processes.stop.is_set() and not processes.over_budget.is_set()
                        and not batch['over_budget']):
                    self._worker_pool=processes
                    self._worker_pool_key=pool_key
                elif processes is not None:
                    processes.close()
                def seal_work():
                    try:
                        with lock:
                            receipt=store.write(path)
                        return dict(receipt,template_sha256=template_sha256)
                    finally:
                        store.close()
                reply=self.submit(command,seal_work,'batch.seal')
                self._sealing[reply['task_id']]=owner
                return reply
            def finish():
                while batch['inflight']:cancel_check();time.sleep(.05)
                if batch['failed']:raise ValueError(f"批次有{batch['failed']}项失败/取消任务，保留旧输出文件。前100任务："+','.join(batch['failures']))
                with batch['lock']:
                    receipt = batch['store'].write(batch['path'])
                # Complete worker shutdown before reporting the stage sealed.
                # Joining spawned workers on the Qt thread stalls subsequent
                # IPC requests and makes the boundary appear frozen.
                processes = batch['processes']
                if processes:
                    processes.close()
                    batch['processes'] = None
                return dict(receipt, template_sha256=batch['template_sha256'])
            return self.submit(command,finish,'batch.end')
        raise ValueError('未知命令：'+command)
    def destination(self,name,extension):
        directory=Path(self.options.output_directory).expanduser()
        if not self.options.output_directory or not directory.is_dir():raise ValueError('请先用output.configure设置已有输出目录')
        if not isinstance(name,str) or Path(name).name!=name or not name.lower().endswith(extension):raise ValueError('filename须为单个文件名，后缀'+extension)
        candidate=directory.resolve()/name
        if candidate.is_symlink():raise ValueError('输出文件是符号链接，请使用普通文件名')
        path=candidate.resolve()
        if self.w.data and path==Path(self.w.data.path).resolve():raise ValueError('不得覆盖输入源图纸')
        return path
