"""Exact finite-grid fallback when electrical repairs couple different nets.

Independent raw shapes are computed once per local pose. Joint scenes reuse
them, apply the same electrical guard as the canvas, and check final copper.
No marginal probabilities are multiplied across shared DIE events.
"""
from collections import defaultdict
from itertools import islice,product
import math
import numpy as np
import shapely
from .resources import cancel_check
from .extreme_filter import PoseClause,ProblemIndex


def entry_owners(entries,grid,configured=()):
    owners=set(configured)
    for q in entries:
        if q.get('paired_vias'):owners.update(owner for _,owner in q['paired_vias'])
        elif q.get('following'):owners.update(q.get('follow_owners',(q['owner'],)))
        elif q['plan'] is not None or q['orphan']:owners.add(q['owner'])
    return tuple(sorted(o for o in owners if o>=0 and grid.radices[o]>1))


def assigned_owners(settings,die_count):
    from .between_motion import parse_die_mode
    assigned=defaultdict(set)
    for l,i,_,_,mode in settings.reconstruction_between_overrides:
        if (owner:=parse_die_mode(mode)) is not None and owner<die_count:assigned[l,i].add(owner)
    for l,i,*route,mode in settings.reconstruction_hinge_edge_overrides:
        if (owner:=parse_die_mode(mode)) is not None and owner<die_count:assigned[l,i].add(owner)
    return assigned


def prepare(r,grid,progress=lambda *_:None,*,indices=None):
    from .evaluation_scope import digits_for
    from .reconstruction import Reconstructor
    from .reconstruction_events import _compact
    from .reconstruction_status import clone_plan_pool
    from .resources import parallel_iter,progress_slice,resource_profile

    selected=None if indices is None else tuple(tuple(digits_for(grid,i)) for i in indices)
    signature=(tuple(v.tobytes() for v in grid.locals),selected)
    cached=getattr(r,'_joint_catalog',None)
    if cached is not None and cached[0]==signature:return cached[1]
    entries=r._plans_for_all_poses(progress_slice(progress,0,.2));by_ref=defaultdict(list)
    for q in entries:by_ref[q['layer'],q['index']].append(q)
    ordered_refs=[ref for rows in r.rules.nets.values() for ref in rows]
    assigned=assigned_owners(r.settings,grid.count)
    owners_by_ref={ref:entry_owners(local,grid,assigned[ref]) for ref,local in by_ref.items()}
    distinct=set(owners_by_ref.values())
    projections={axes:sorted({tuple(d[o] for o in axes) for d in selected}) for axes in distinct} if selected is not None else None
    counts={ref:len(projections[axes]) if projections is not None else math.prod(grid.radices[o] for o in axes)
            for ref,axes in owners_by_ref.items()}
    refs=sorted(by_ref,key=lambda ref:-counts[ref]*len(by_ref[ref]))
    profile=resource_profile()
    workers=profile['workers']

    def tasks():
        for ref in refs:
            axes=owners_by_ref[ref]
            choices=iter(projections[axes]) if projections is not None else product(*(range(grid.radices[o]) for o in axes))
            # Avoid one multi-DIE source monopolizing the tail after all other
            # features finish. Keep single-DIE work in its original cache lane.
            chunk=max(12,math.ceil(counts[ref]/(workers*2))) if workers>1 and counts[ref]>32 else counts[ref]
            isolated=chunk<counts[ref]
            if not isolated:yield ref,choices,False;continue
            while digits:=tuple(islice(choices,chunk)):
                yield ref,digits,True

    def static(ref):
        g=r.model.nodes[r.model.ids[ref]]['poly']
        return dict(owners=(),values={():dict(geometry=g,pieces=())},envelope=shapely.box(*g.bounds))
    def build(task):
        ref,choices,isolated=task
        axes=owners_by_ref[ref];values={};render_cache={}
        nominal=r.model.nodes[r.model.ids[ref]]['poly']
        states=np.zeros((grid.count,3))
        solver=r
        if isolated:
            solver=Reconstructor(r.model,r.p,r.settings,reference=r,geometry_pool=r.geometry_pool)
            solver._plans=clone_plan_pool({'local':by_ref[ref]})['local']
            solver._envelopes=getattr(r,'_envelopes',{})
        try:
            for digits in choices:
                cancel_check()
                for owner,digit in zip(axes,digits):states[owner]=grid.locals[owner][digit]
                f=solver.frame(states,targets=(ref,),diagnostics=False,render_cache=render_cache,_raw=True)
                row=next((q for q in f['replacements'].get(ref[0],()) if ref[1] in q['indices']),None)
                geometry=row['geometry'] if row is not None else nominal
                values[digits]=dict(geometry=geometry,pieces=tuple(_compact(q) for q in f['pieces'] if (q['layer'],q['index'])==ref))
        finally:
            if isolated:solver.close()
        return ref,values

    total=sum(counts.values());done=0
    results={ref:{} for ref in refs}
    for ref,batch in parallel_iter(build,tasks(),profile,ordered=False):
        results[ref].update(batch)
        done+=len(batch)
        if progress:progress(20+round(80*done/max(1,total)),f'复用局部重构几何 {done:,}/{total:,}')
    bank={}
    for ref in ordered_refs:
        if ref not in results:bank[ref]=static(ref);continue
        values=dict(sorted(results.pop(ref).items()))
        envelope=shapely.box(*shapely.total_bounds([v['geometry'] for v in values.values()]))
        bank[ref]=dict(owners=owners_by_ref[ref],values=values,envelope=envelope)
    r._joint_catalog=(signature,bank);return bank


def needed(r,bundles,grid=None):
    from .reconstruction_events import compatible_candidates
    mode=r.settings.reconstruction_fixed_via_mode
    if r.settings.links_fixed_vias:
        from .ignored_motion import linked_fixed_vias
        ports=linked_fixed_vias(r,r._plans or ())
        if ports and (mode=='global' or ports.keys()&set(r.settings.reconstruction_fixed_via_follows)):return True
    from .drc_policy import enabled
    from .routing_quality import Landing,pad_loss
    from .geometry_rules import has_angle_violation
    from .native_backend import any_violation
    from .drc import rule_region
    angle=r.settings.drc_min_angle_deg if enabled(r.settings,'angle') else 0.
    tables=[]
    for ref,b in bundles.items():
        width=r.rules.dimensions(r.rules.refnet[ref])[0] if enabled(r.settings,'width') else 0.
        if any(q.get('connection_failed') for v in b['values'].values() for q in v['pieces']):return True
        if grid is not None:
            source=r.model.nodes[r.model.ids[ref]]['poly']
            from .topology_routing import covers_ports
            for via,owner,enclosure in r.rules.vias[r.rules.refnet[ref]]:
                physical=r.model.nodes[r.model.ids[via]]['poly']
                if source.intersection(physical).area<=r.tol*r.tol:continue
                pad=Landing.from_source(physical,enclosure,source,r.tol).protected
                for ds,v in b['values'].items():
                    states=np.zeros((grid.count,3));digits=dict(zip(b['owners'],ds))
                    positions=(grid.locals[owner][digits[owner]],) if owner in digits else grid.locals[owner] if owner>=0 else (np.zeros(3),)
                    for pose in positions:
                        if owner>=0:states[owner]=pose
                        if not covers_ports(v['geometry'],[r.model.moved(physical,owner,states)],r.tol):return True
                        if v['pieces'] and not all(q.get('ignored') for q in v['pieces']):
                            if (np.any(pose) or any(digits.values())) and pad_loss(v['geometry'],[r.model.moved(pad,owner,states)],r.tol)>0.:return True
            if width or angle:
                for ds,v in b['values'].items():
                    if not any(ds):continue
                    active=shapely.union_all([q['regions']['A'] for q in v['pieces'] if not q.get('ignored')])
                    if active.is_empty:continue
                    g=v['geometry']
                    if angle and has_angle_violation(g,angle,r.tol,active):return True
                    if width and any_violation('width',g.wkb,r.tol,width) and rule_region(g,width,r.tol).intersects(active):return True
        items=[(digits,(v['geometry'],v['pieces'])) for digits,v in b['values'].items()]
        geos=np.asarray([v[0] for _,v in items],object)
        tables.append(dict(ref=ref,kind='copper',net=r.rules.refnet[ref],owners=b['owners'],items=items,
                           digits=np.asarray([k for k,_ in items],int).reshape(len(items),len(b['owners'])),geometries=geos,tree=shapely.STRtree(geos),envelope=b['envelope']))
    if grid is not None:
        virtual={}
        for key,ports in r.rules.vias.items():
            for ref,owner,_ in ports:virtual[('port',key[0],ref)]=(key,ref,owner)
        for node in r.model.nodes:
            if r.model.roles[node['key']]!='固定RDL':virtual['metal',node['key'].split('/')[0],(node['key'],node['index'])]=((node['key'].split('/')[0],node['net']),(node['key'],node['index']),node['owner'])
        for (kind,plane,ref),(net,_,owner) in virtual.items():
            original=r.model.nodes[r.model.ids[ref]]['poly'];owners=(owner,) if owner>=0 and grid.radices[owner]>1 else ();values=[];digits=[]
            for digit in range(grid.radices[owner] if owners else 1):
                states=np.zeros((grid.count,3))
                if owner>=0:states[owner]=grid.locals[owner][digit]
                values.append(r.model.moved(original,owner,states));digits.append((digit,) if owners else ())
            bounds=np.array([g.bounds for g in values]);geos=np.asarray(values,object)
            tables.append(dict(kind=kind,net=net,owners=owners,digits=np.asarray(digits,int).reshape(len(values),len(owners)),geometries=geos,
                               tree=shapely.STRtree(geos),envelope=shapely.box(*bounds[:,:2].min(axis=0),*bounds[:,2:].max(axis=0))))
    tree=shapely.STRtree([t['envelope'] for t in tables])
    for i,a in enumerate(tables):
        for j in tree.query(a['envelope'],predicate='intersects'):
            b=tables[int(j)]
            if j<=i or a['net'][0]!=b['net'][0] or a['net']==b['net']:continue
            if a['kind']==b['kind']=='port':continue
            if any(len(x) for x,y in compatible_candidates(a,b,0.)):return True
    return False


def scene(r,grid,bundles,digits,diagnostics=True):
    from .reconstruction import decorate_problems
    states=np.array([poses[d] for poses,d in zip(grid.locals,digits)]);out={};pieces=[]
    for ref,b in bundles.items():
        row=b['values'][tuple(digits[o] for o in b['owners'])]
        out.setdefault(ref[0],[]).append(dict(indices=(ref[1],),geometry=row['geometry'],net=r.rules.refnet[ref][1]))
        pieces.extend(dict(q,regions=dict(q['regions'])) for q in row['pieces'])
    _,out,pieces,repaired,blocked=r.complete_copper(dict(replacements=out,pieces=pieces),states)
    from .ignored_motion import add_linked_geometry
    out=add_linked_geometry(r,out,states)
    violations=r.rules.check(out,states) if diagnostics else []
    if diagnostics:violations.extend(r.rules.cut_violations(states,pieces))
    frame=dict(replacements=out,pieces=pieces,violations=violations,original_violations=r.rules.nominal_check() if diagnostics else (),dbu_um=r.tol,constraints_complete=bool(diagnostics),
               repair_refs=repaired,hard_failures=blocked,electrically_valid=not bool(blocked))
    decorate_problems(frame);return states,frame


def decisions(r):
    from .session_cache import EphemeralCache
    bank=getattr(r,'_joint_decisions',None)
    if bank is None:r._joint_decisions=bank=EphemeralCache(budget=2*1024**2,max_entries=8192)
    return bank


def remember(r,states,frame):
    from .reconstruction_events import scene_failure
    value=(scene_failure(frame),bool(frame['repair_refs']))
    decisions(r).put(states.tobytes(),value,size=states.nbytes+128)
    return value


def failure_refs(r,frame):
    """Compact source identities for finding potential tails outside the A regions."""
    refs={tuple(ref) for ref,_ in frame['hard_failures']}
    for row in frame['violations']:
        if row.get('refs'):
            refs.update(row['refs'])
            continue
        key=row.get('net')
        if not isinstance(key,tuple) or not key:continue
        for net in key if isinstance(key[0],tuple) else (key,):
            refs.update(r.rules.nets.get(net,()))
    return refs


def scan(r,grid,bundles,progress=lambda *_:None,indices=None,*,pipeline=None,classify_events=False):
    from .drc_waivers import needs_events
    from .reconstruction_events import zone_key,active_region,current_failures,zone_severity,RANK
    from .width_keepout import routing_violations
    from .width_summary import strongest
    from .width_witness import edge_witness
    from .width_analysis import BLOCKED
    records=defaultdict(set);reasons=defaultdict(set);severity={};witnesses={};zones_seen=set();scene_records=set();connection_records=set()
    figure_witnesses={}
    routing_lines={};routing_witnesses={};routing_factors=[];binary=r.p.target_nsigma in (0.,math.inf);repairs=0
    from .evaluation_scope import digits_for
    visits=(digits_for(grid,i) for i in indices) if indices is not None else product(*(range(n) for n in grid.radices))
    total=len(indices) if indices is not None else grid.total+1
    collect_waivers=needs_events(r.settings)
    collect_events=classify_events or collect_waivers
    waiver_poses={};source_events={};event_refs={};mass=defaultdict(float);protected=set()
    event_poses={};protected_events=set()
    if r.settings.reconstruction_auto_waive_drc:
        from .reconstruction_probability import extreme_weights
        from .evaluation_scope import conditional_weights
        if indices is None:
            local_weights,error=extreme_weights(grid,r.p)
            def weight(index,digits):
                return math.prod(local_weights[i][digit] for i,digit in enumerate(digits))
        else:
            chosen,raw_error,log_mass=conditional_weights(grid,r.p,indices)
            retained=math.exp(log_mass)
            error=min(1.,2*raw_error/max(retained-raw_error,np.finfo(float).tiny))
            by_index=dict(zip(indices,chosen))
            def weight(index,digits):return by_index[index]
        error+=32*np.finfo(float).eps*total
    # Each lane owns its mutable plan, rule and frame caches. Every result is
    # reduced by its original digits, even when a later pose finishes first.
    import threading
    from contextlib import ExitStack
    from .resources import parallel_iter, resource_profile, geometry_budget
    from .reconstruction import Reconstructor
    from .reconstruction_status import clone_plan_pool
    profile=resource_profile()
    packed_bytes=sum(n['poly'].__sizeof__()+int(shapely.get_num_coordinates(n['poly']))*32 for n in r.model.nodes)
    workers=min(total,geometry_budget(profile,packed_bytes))
    local=threading.local();lock=threading.Lock();solvers=[]
    if workers>1:
        r._plans_for_all_poses(progress)
        r.rules.nominal_check()
    def evaluate(digits):
        cancel_check();solver=r
        if workers>1:
            solver=getattr(local,'solver',None)
            if solver is None:
                plans=clone_plan_pool(dict(r.plan_pool,current=r._plans))
                current=plans.pop('current')
                solver=Reconstructor(r.model,r.p,r.settings,plan_pool=plans,geometry_pool=r.geometry_pool,reference=r)
                solver._plans=current
                solver.auto_following=set(r.auto_following);solver.auto_ignored=dict(r.auto_ignored);solver.safe_vias=dict(r.safe_vias)
                solver._envelopes=getattr(r,'_envelopes',{})
                if getattr(r,'measured_only',False):solver.measured_only=True
                local.solver=solver
                with lock:solvers.append(solver)
        if bundles is not None:states,frame=scene(solver,grid,bundles,digits)
        else:
            states=np.asarray([v[d] for v,d in zip(grid.locals,digits)])
            frame=solver.frame(states)
        if collect_events:
            from .drc_waivers import scene_events
            frame['waiver_events']=(scene_events(solver,states,frame) if collect_waivers else
                                    scene_events(solver,states,frame,include_waivers=False))
        edges=routing_violations(r.model,states,r.p,r.settings,frame['replacements'])
        return digits,states,frame,edges
    import time
    completed=0;last_update=time.monotonic()
    def idle():
        nonlocal last_update
        if time.monotonic()-last_update>=3.:
            progress(round(100*completed/total),f'电连接补偿后联合核验 {completed:,}/{total:,} · 正在核验剩余姿态')
            last_update=time.monotonic()
    # Keep GEOS and the native DRC backend private for sustained joint scans.
    from . import reconstruction_workers
    isolated=0
    if reconstruction_workers.spawn_enabled and bundles is not None and total>=64:
        packed=sum(int(shapely.get_num_coordinates(v['geometry']))*32 for table in bundles.values() for v in table['values'].values())
        estimate=reconstruction_workers.pose_worker_memory(r.model.cache)+math.ceil(packed*4/1024**2)
        lanes=resource_profile(process_memory_mb=estimate)
        isolated=min(lanes['process_workers'],lanes['memory_budget_mb']//estimate,total)
    with ExitStack() as cleanup:
      cleanup.callback(lambda:[s.close() for s in solvers])
      if isolated:
        values=(pipeline.joint(grid,bundles,visits,isolated,idle,classify_events=classify_events) if pipeline is not None else
                reconstruction_workers.isolated_scenes(r,grid,bundles,visits,isolated,idle,classify_events=classify_events))
      else:
        values=parallel_iter(evaluate,visits,dict(profile,workers=workers),ordered=False,idle=idle)
      cleanup.callback(values.close)
      for digits,states,frame,edges in values:
        cancel_check()
        repairs+=bool(frame['repair_refs'])
        remember(r,states,frame)
        clause=PoseClause(tuple((o,(int(d),)) for o,d in enumerate(digits)));index=grid.index(digits)
        moving=tuple(i for i,d in enumerate(digits) if d)
        if moving and (frame['violations'] or frame['hard_failures']):
            for ref in frame['failure_refs'] if 'failure_refs' in frame else failure_refs(r,frame):
                # The compact witnesses supplement, but never substitute for,
                # physical DRC. Keep only the simplest witness per DIE/sign.
                for owner in moving:
                    key=(*ref,owner,digits[owner])
                    score=(len(moving),index)
                    previous=figure_witnesses.get(key)
                    if previous is None or score<previous['score']:
                        figure_witnesses[key]=dict(index=index,choices=tuple(digits),score=score)
        if 'waiver_events' in frame:
            events,unsafe,sources,hard,sources_by_event=frame['waiver_events']
            if events:
                if classify_events:scene_records.add(clause)
                if classify_events and not hard and not unsafe:event_poses[index]=events
                if classify_events:protected_events.update(unsafe)
                if r.settings.reconstruction_auto_waive_drc:
                    value=weight(index,digits)
                    for event in events:mass[event]+=value
                    protected.update(unsafe)
                if collect_waivers and not hard:waiver_poses[index]=events
                for event,refs in sources_by_event.items():
                    if event not in event_refs or not refs:event_refs[event]=refs
                for ref,required in sources.items():
                    source_events.setdefault(ref,{})[index]=required
        if frame['violations'] or frame['hard_failures'] or current_failures(frame):scene_records.add(clause)
        if frame['hard_failures'] or any(q.get('connection_failed') for q in frame['pieces']):connection_records.add(clause)
        for q in frame['pieces']:
            key=zone_key(q);zones_seen.add(key);rows=q.get('rule_witnesses',())
            if not rows and not q.get('connection_failed'):continue
            records[key].add(clause);reasons[key].update(q.get('problem_reasons',()))
            rank=zone_severity(q,rows)
            if RANK[rank]>RANK[severity.get(key,'green')]:severity[key]=rank
            g=max((v['geometry'] for v in rows if v.get('phase')!='original'),key=lambda g:g.area,default=active_region(q))
            score=(RANK[rank],g.area,-index)
            if key not in witnesses or score>witnesses[key]['score']:witnesses[key]=dict(index=index,choices=tuple(digits),score=score,kinds=q.get('problem_reasons',()),geometry=g)
        if edges:routing_factors.append(clause)
        for row in edges:strongest(routing_lines,[(row['layer'],i) for i in row['indices']],BLOCKED,None,binary,routing_witnesses,edge_witness(row,index,r.model,states))
        completed+=1;last_update=time.monotonic()
        progress(round(100*completed/total),f'电连接补偿后联合核验 {completed:,}/{total:,}')
    zones={}
    for key in zones_seen:
        clauses=tuple(sorted(records[key],key=lambda q:q.allowed));idx=ProblemIndex(grid,clauses)
        zones[key]=dict(complete=True,has_failure=bool(clauses),clauses=clauses,failing_states=idx.total+idx.zero,kinds=tuple(sorted(reasons[key])),
                        witness=witnesses.get(key),severity=severity.get(key,'green'),
                        probability=dict(lower=0.,upper=1.,certified=False,reason='有限离散极端不能证明连续概率上界'))
    waiver_data=dict(drc_event_poses=waiver_poses,drc_event_sources=source_events,drc_event_refs=event_refs) if collect_waivers else {}
    if classify_events:waiver_data.update(classifiable_event_poses=event_poses,protected_events=frozenset(protected_events))
    if r.settings.reconstruction_auto_waive_drc:
        waiver_data['drc_event_probability']={key:min(1.,value+error) for key,value in mass.items() if key not in protected}
    return dict(complete=True,grid=grid,grid_key=tuple(v.tobytes() for v in grid.locals),zones=zones,figure_witnesses=figure_witnesses,
                routing_summary=dict(lines=routing_lines,witnesses=routing_witnesses,red_factors=sorted(routing_factors,key=lambda q:q.allowed)),
                connection_factors=tuple(sorted(connection_records,key=lambda q:q.allowed)),red_factors=tuple(sorted(scene_records,key=lambda q:q.allowed)),package_states=total,selected_indices=tuple(indices) if indices is not None else None,
                geometry_checks=sum(len(b['values']) for b in bundles.values()) if bundles is not None else total,local_checks=total,pair_checks=total,
                joint_repaired_states=repairs,scope=('所选' if indices is not None else '全部')+'离散极端；按电连接补偿后的实际铜联合核验。连续概率另给界限。',**waiver_data)


def yield_value(r,p,cfg,grid,bundles,progress,partial=None):
    from .width_grid import weighted_pair
    clauses=[];count=0;repaired=0;choices=[tuple(map(int,np.flatnonzero(w))) for w in grid.weights]
    for digits in product(*choices):
        cancel_check();states=np.asarray([v[d] for v,d in zip(grid.locals,digits)])
        hit=decisions(r).get(states.tobytes())
        if hit is None:
            states,frame=scene(r,grid,bundles,digits);hit=remember(r,states,frame)
        bad,repair=hit;count+=1;repaired+=repair
        if bad:clauses.append(PoseClause(tuple((o,(d,)) for o,d in enumerate(digits))))
        if count%16==0 or count==grid.combinations:
            progress(round(100*count/grid.combinations),f'补偿后联合良率 {count:,}/{grid.combinations:,}')
    success,failure=weighted_pair(ProblemIndex(grid,clauses),grid.weights)
    return dict(method='grid',value=success,failure=failure,grid_nodes=grid.nodes,total=grid.combinations,local_checks=count,pair_checks=count,
                enclosure_checks=count,reused_local_checks=sum(len(b['values']) for b in bundles.values()),joint_repaired_states=repaired,
                scale_nsigma=p.scale_nsigma,mass_error=grid.mass_error,steps=grid.steps,
                scope='按电连接补偿后的完整固定RDL几何联合积分，含线宽、线距、包围量、边距和禁布区。',
                limitation='完整有限网格，不是连续空间的穷尽或生产实测良率。')
