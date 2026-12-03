"""Joint, bounded-normal reconstruction yield evaluated on the actual poses."""
from collections import Counter
from functools import lru_cache
import math
import threading

import numpy as np
import shapely
from scipy.special import erf, erfinv
from scipy.stats import beta

from .resources import cancel_check, parallel_iter, resource_profile
from .statistics import mean_and_bounds, std_devs


def package_poses(parameters, count, samples, seed):
    """Each sample shares one pose per DIE across every rule and feature."""
    rng=np.random.default_rng(seed)
    poses=np.zeros((samples,count,3))
    for owner in range(count):
        cancel_check()
        p=parameters.for_die(owner)
        mean,bounds=mean_and_bounds(p,count)
        sig=np.where(bounds>0,std_devs(p),0.)
        poses[:,owner]=mean
        active=sig>0
        widths=np.divide(bounds,sig,out=np.zeros(3),where=active)
        root_two=math.sqrt(2.)
        def symmetric(width):
            return np.clip(root_two*erfinv(rng.uniform(-1.,1.,samples)*erf(width/root_two)),-width,width)
        for axis in np.flatnonzero(active):
            poses[:,owner,axis]+=sig[axis]*symmetric(widths[axis])
        if not (p.rho_xy and active[0] and active[1]):continue
        # Propose the narrower standardized axis, then condition on the other.
        # Conditioning on the bounds keeps the input XY correlation model.
        i,j=sorted((0,1),key=lambda k:widths[k])
        rho=p.rho_xy
        active_count=0
        if abs(rho)==1:
            z=symmetric(widths[i])
            poses[:,owner,i]=mean[i]+sig[i]*z
            poses[:,owner,j]=mean[j]+sig[j]*rho*z
            continue
        scale=math.sqrt((1.-rho)*(1.+rho))
        upper_mass=2.*erf(widths[j]/(scale*root_two))
        while active_count<samples:
            cancel_check()
            z=symmetric(widths[i])
            lo=erf((-widths[j]-rho*z)/(scale*root_two))
            hi=erf((widths[j]-rho*z)/(scale*root_two))
            take=np.flatnonzero(rng.random(samples)*upper_mass<hi-lo)[:samples-active_count]
            end=active_count+len(take)
            poses[active_count:end,owner,i]=mean[i]+sig[i]*z[take]
            conditional=root_two*erfinv(rng.uniform(lo[take],hi[take]))
            poses[active_count:end,owner,j]=mean[j]+sig[j]*(rho*z[take]+scale*conditional)
            active_count=end
    return poses


@lru_cache(maxsize=4096)
def confidence(hits,total,alpha=.05):
    """Clopper–Pearson interval for independent package trials."""
    return (float(beta.ppf(alpha/2,hits,total-hits+1)) if hits else 0.,
            float(beta.ppf(1-alpha/2,hits+1,total-hits)) if hits<total else 1.)


class PoseCheck:
    def __init__(self,solver):
        from .drc import GlobalDRC
        self.solver=solver;self.checker=GlobalDRC(solver.model,solver.p)
        self.ignored=set(solver.settings.drc_waived_refs);self.retained=set(solver.settings.drc_retained_refs)

    def evaluate(self,index,state):
        from .drc_waivers import event_id,figure_decision,figure_refs,waivable
        from .reconstruction_events import associate,zone_key
        solver=self.solver
        result=solver.frame(state,diagnostics=False)
        pieces=result['pieces']
        shapes=result['replacements']
        rows=self.checker.frame(state,shapes,solver.settings,electrical=True,pieces=pieces)
        replacements={(layer,i):row['geometry'] for layer,batch in shapes.items() for row in batch for i in row['indices']}
        events=set();current=[];figures={tuple(ref) for ref,_ in result['hard_failures']};protected=set()
        for row in rows:
            event=event_id(row);events.add(event)
            if not waivable(row):protected.add(event)
            if figure_decision(figure_refs(row),self.ignored,self.retained) is True:continue
            current.append(row);figures.update(self.figure_failures(row,state,replacements))
        zones=associate(pieces,current,solver.tol,clip=False)
        failing={key for key,items in zones.items() if items}
        for q in pieces:
            if q.get('connection_failed'):
                failing.add(zone_key(q));figures.add((q['layer'],int(q['index'])))
        # Probabilities for whole figures include the rigid/end copper. Zone
        # colours and zone-local queries continue to use only the active copper.
        return index,bool(current or result['hard_failures'] or failing),failing,figures,events,protected

    def figure_failures(self, row, states, replacements):
        """Assign a net-level witness to the local source copper on each side."""
        from .drc_waivers import refs
        sources=refs(row)
        if len(sources)<2:return sources
        model=self.solver.model
        witness=row['geometry']
        direct=(row.get('source_layer'),row.get('source_index'))
        groups={}
        for ref in sources:
            if ref not in model.ids or ref==direct:continue
            node=model.nodes[model.ids[ref]]
            groups.setdefault((node['net'],ref[0].split('/')[0]),[]).append((ref,node))
        found=[direct] if direct in sources else []
        for group in groups.values():
            if len(group)==1:
                found.append(group[0][0]);continue
            distances=[]
            for ref,node in group:
                g=replacements.get(ref)
                if g is None:g=model.moved(node['poly'],node['owner'],states)
                if not g.is_empty:distances.append((float(shapely.distance(g,witness)),ref))
            if distances:
                nearest=min(d for d,_ in distances)
                found.extend(ref for d,ref in distances if d<=nearest+self.solver.tol*2)
        return found


def measure(solver,p,cfg,progress,*,evidence=None):
    from .reconstruction_tail import weighted_poses
    from .reconstruction_workers import sample_poses,worker_copy

    samples=2**min(11,cfg.reconstruction_grid_nodes+3)
    count=len(solver.model.bound.centers)
    states=package_poses(p,count,samples,cfg.random_seed)
    deterministic=bool(np.all(states==states[0]))
    if deterministic:states=states[:1]
    central=len(states)
    states,weights=weighted_poses(p,states,evidence,cfg.random_seed+1,0 if deterministic else min(24,central//4))
    total=len(states)
    solver._plans_for_all_poses(None)
    profile=resource_profile()
    memory=max(256,int(solver.model.cache.bytes/1024**2)*12)
    profile=dict(profile,workers=min(total,profile['workers'],max(1,int(profile['memory_budget_mb']*.45)//memory)))
    local=threading.local()
    engines=[]

    def evaluate(item):
        if not hasattr(local,'checker'):
            engine=worker_copy(solver);engines.append(engine)
            local.checker=PoseCheck(engine)
        return local.checker.evaluate(*item)

    central_failures=0;failure_log=-math.inf;protected=set()
    weighted_zones={};weighted_figures={};weighted_events={}
    central_zones=Counter();central_figures=Counter();central_events=Counter()
    def accumulate(bucket,keys,weight):
        for key in keys:bucket[key]=float(np.logaddexp(bucket.get(key,-math.inf),weight))

    try:
        process_count=min(profile['workers'],profile['process_workers'],profile['memory_budget_mb']//memory)
        tasks=sample_poses(solver,states,process_count) if process_count>=2 and total>=32 else None
        if tasks is None:tasks=parallel_iter(evaluate,enumerate(states),profile,ordered=False)
        from contextlib import closing
        with closing(tasks):
            for done,(index,failed,zone_ids,figure_ids,event_ids,hard) in enumerate(tasks,1):
                weight=float(weights[index])
                if failed:failure_log=float(np.logaddexp(failure_log,weight))
                accumulate(weighted_zones,zone_ids,weight)
                accumulate(weighted_figures,figure_ids,weight)
                accumulate(weighted_events,event_ids,weight)
                protected.update(hard)
                if index<central:
                    central_failures+=failed
                    central_zones.update(zone_ids);central_figures.update(figure_ids);central_events.update(event_ids)
                if done%4==1 or done==total:
                    progress(round(100*done/total),f'实际正态姿态联合DRC {done:,}/{total:,}')
    finally:
        for engine in engines:engine.close()

    def interval(hits):
        if deterministic:return (float(bool(hits)),)*2
        return confidence(hits,central)

    lower,upper=interval(central_failures);failure=min(1.,math.exp(failure_log))
    # Keep exact iid binomial bounds for automatic waivers. Importance draws
    # improve the point estimates and never supply a false confidence proof.
    all_events=max(1,len(weighted_events))
    waiver_upper={key:max(math.exp(value),interval(hits)[1] if deterministic else confidence(hits,central,.01/all_events)[1])
                  for key,value in weighted_events.items() if key not in protected
                  for hits in (central_events[key],)}
    return dict(method='continuous',value=max(0.,-math.expm1(min(0.,failure_log))),failure=failure,
                failure_log=failure_log if math.isfinite(failure_log) else None,
                failure_interval=(lower,upper),total=total,central_samples=central,grid_nodes=cfg.reconstruction_grid_nodes,
                local_checks=total,pair_checks=total,scale_nsigma=p.scale_nsigma,deterministic=deterministic,
                scope='按输入均值、标准差及XY相关性构建有界联合正态分布，主样本和极端附近样本按物理密度加权。',
                limitation='统计估计。自动忽略仍使用独立主样本的二项上界。',
                zone_logs=weighted_zones,figure_logs=weighted_figures,event_logs=weighted_events,
                central_zones=dict(central_zones),central_figures=dict(central_figures),
                central_events=dict(central_events),drc_event_probability=waiver_upper)


def attach_probabilities(evidence, result, threshold):
    n=result['central_samples'];deterministic=result['deterministic']
    unseen=0. if deterministic else confidence(0,n)[1]
    def upper(count):
        return float(bool(count)) if deterministic else confidence(count,n)[1]
    def estimate(log_mass,upper=1.):
        if log_mass is None:
            return dict(estimate=0. if deterministic else None,upper=unseen,
                        threshold=threshold,certified=deterministic)
        value=min(1.,math.exp(log_mass))
        return dict(estimate=value,log_estimate=min(0.,log_mass),
                    upper=max(value,upper),threshold=threshold,certified=deterministic)
    zones=result['zone_logs']
    return dict(evidence,
                zones={k:dict(row,probability=estimate(zones.get(k),upper(result['central_zones'].get(k,0))))
                       for k,row in evidence['zones'].items()},
                figure_probabilities={k:estimate(v,upper(result['central_figures'].get(k,0)))
                                      for k,v in result['figure_logs'].items()},
                physical_event_probabilities={k:estimate(v,result['drc_event_probability'].get(k,1.))
                                              for k,v in result['event_logs'].items()},
                no_observed_event=estimate(None),
                drc_event_probability=result['drc_event_probability'])
