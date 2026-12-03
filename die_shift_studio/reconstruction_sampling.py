"""Joint, bounded-normal reconstruction yield evaluated on the actual poses."""
from collections import Counter
from functools import lru_cache
import math
import threading

import numpy as np
from scipy.special import ndtr, ndtri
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
        from scipy.special import erf,erfinv
        def symmetric(width):
            return math.sqrt(2.)*erfinv(rng.uniform(-1.,1.,samples)*erf(width/math.sqrt(2.)))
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
        scale=math.sqrt(1.-rho*rho)
        upper_mass=float(ndtr(widths[j]/scale)-ndtr(-widths[j]/scale))
        while active_count<samples:
            cancel_check()
            z=symmetric(widths[i])
            lo=ndtr((-widths[j]-rho*z)/scale)
            hi=ndtr((widths[j]-rho*z)/scale)
            take=np.flatnonzero(rng.random(samples)*upper_mass<hi-lo)[:samples-active_count]
            end=active_count+len(take)
            poses[active_count:end,owner,i]=mean[i]+sig[i]*z[take]
            conditional=ndtri(rng.uniform(lo[take],hi[take]))
            poses[active_count:end,owner,j]=mean[j]+sig[j]*(rho*z[take]+scale*conditional)
            active_count=end
    return poses


@lru_cache(maxsize=4096)
def confidence(hits,total,alpha=.05):
    """Clopper–Pearson interval for independent package trials."""
    return (float(beta.ppf(alpha/2,hits,total-hits+1)) if hits else 0.,
            float(beta.ppf(1-alpha/2,hits+1,total-hits)) if hits<total else 1.)


def measure(solver,p,cfg,progress):
    from .drc import GlobalDRC
    from .drc_waivers import event_id,figure_decision,figure_refs,waivable
    from .reconstruction import Reconstructor
    from .reconstruction_events import associate,zone_key
    from .reconstruction_status import clone_plan_pool

    samples=2**min(11,cfg.reconstruction_grid_nodes+3)
    count=len(solver.model.bound.centers)
    states=package_poses(p,count,samples,cfg.random_seed)
    deterministic=bool(np.all(states==states[0]))
    if deterministic:states=states[:1]
    total=len(states)
    solver._plans_for_all_poses(None)
    profile=resource_profile()
    profile=dict(profile,workers=min(total,profile['workers'],max(1,int(profile['memory_budget_mb']*.45)//256)))
    local=threading.local()
    engines=[]
    ignored=set(cfg.drc_waived_refs);retained=set(cfg.drc_retained_refs)

    def evaluate(state):
        if not hasattr(local,'engine'):
            plans=clone_plan_pool({'current':solver._plans})
            engine=Reconstructor(solver.model,p,cfg,geometry_pool=solver.geometry_pool,reference=solver)
            engine._plans=plans['current']
            engine.auto_following=set(solver.auto_following);engine.auto_ignored=dict(solver.auto_ignored)
            engine.safe_vias=dict(solver.safe_vias);engine._envelopes=solver._envelopes
            engines.append(engine)
            local.engine=engine;local.checker=GlobalDRC(engine.model,p)
        result=local.engine.frame(state,diagnostics=False)
        pieces=result['pieces']
        rows=local.checker.frame(state,result['replacements'],cfg,electrical=True,pieces=pieces)
        events={event_id(row) for row in rows}
        current=[row for row in rows if figure_decision(figure_refs(row),ignored,retained) is not True]
        zones=associate(pieces,current,solver.tol)
        failing={key for key,items in zones.items() if items}
        failing.update(zone_key(q) for q in pieces if q.get('connection_failed'))
        protected={event_id(row) for row in rows if not waivable(row)}
        return bool(current or result['hard_failures'] or failing),failing,events,protected

    failures=0;zones=Counter();events=Counter();protected=set()
    try:
        for i,(failed,zone_ids,event_ids,hard) in enumerate(parallel_iter(evaluate,states,profile,ordered=False)):
            failures+=failed;zones.update(zone_ids);events.update(event_ids);protected.update(hard)
            if i%4==0 or i+1==total:
                progress(round(100*(i+1)/total),f'实际正态姿态联合DRC {i+1:,}/{total:,}')
    finally:
        for engine in engines:engine.close()

    def interval(hits):
        if deterministic:return (float(bool(hits)),)*2
        return confidence(hits,total)

    lower,upper=interval(failures)
    all_events=max(1,len(events))
    # Multiple simultaneous automatic decisions require a joint confidence
    # allocation. A sample estimate alone cannot waive a rare-event rule.
    waiver_upper={key:(interval(hits)[1] if deterministic else confidence(hits,total,.01/all_events)[1])
                  for key,hits in events.items() if key not in protected}
    return dict(method='continuous',value=(total-failures)/total,failure=failures/total,failure_interval=(lower,upper),
                total=total,grid_nodes=cfg.reconstruction_grid_nodes,local_checks=total,pair_checks=total,
                scale_nsigma=p.scale_nsigma,deterministic=deterministic,
                scope='在输入上下限内，从配置的 X/Y/角度正态分布抽取整包姿态，逐姿态重构并检查实际铜。',
                limitation='95%二项抽样区间。零次失效仍有非零概率上界；极端组合的核验独立保留。',
                zone_hits=dict(zones),event_hits=dict(events),drc_event_probability=waiver_upper)


def attach_probabilities(evidence, result, threshold):
    def estimate(hits):
        n=result['total']
        lower,upper=((float(bool(hits)),)*2 if result['deterministic'] else confidence(hits,n))
        return dict(estimate=hits/n,lower=lower,upper=upper,threshold=threshold,
                    certified=result['deterministic'],reason='实际正态姿态的逐位置联合DRC；95%抽样区间')
    return dict(evidence,
                zones={k:dict(row,probability=estimate(result['zone_hits'].get(k,0))) for k,row in evidence['zones'].items()},
                physical_event_probabilities={k:estimate(n) for k,n in result['event_hits'].items()},
                no_observed_event=estimate(0),
                drc_event_probability=result['drc_event_probability'])
