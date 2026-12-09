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
        try:return self._evaluate(index,state)
        except shapely.errors.GEOSException as exc:
            offsets='；'.join(f'DIE {i+1} ΔX={x:.12g} μm ΔY={y:.12g} μm θ={math.degrees(angle):.12g}°'
                             for i,(x,y,angle) in enumerate(state))
            raise shapely.errors.GEOSException(f'连续良率抽样姿态 {index+1}（{offsets}）无法核验。{exc}') from exc

    def _evaluate(self,index,state):
        from .drc_waivers import event_id,figure_decision,figure_refs,waivable
        from .reconstruction_events import associate,zone_key
        solver=self.solver
        private=getattr(solver,'private_geometry',False)
        if private:solver.model._pose_memo={}
        try:
            result=solver.frame(state,diagnostics=False,statistics_only=True)
            rows=self.checker.frame(state,result['replacements'],solver.settings,electrical=True,pieces=result['pieces'])
        finally:
            if private:solver.model._pose_memo=None
        pieces=result['pieces']
        shapes=result['replacements']
        replacements={(layer,i):row['geometry'] for layer,batch in shapes.items() for row in batch for i in row['indices']}
        current=[];figures={tuple(ref) for ref,_ in result['hard_failures']}
        protected={event_id(dict(kind='重构连接失败',connection_failure=True,refs=(ref,))) for ref in figures}
        events=set(protected)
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


class StratumCounts:
    """One conditional Bernoulli experiment per Gaussian shell."""
    def __init__(self,mass):
        self.mass=mass;self.trials=0;self.accepted=0;self.hits=Counter()

    def add(self,failed,zones,figures,events):
        self.accepted+=1
        if failed:self.hits['package',None]+=1
        for kind,keys in (('zones',zones),('figures',figures),('events',events)):
            self.hits.update((kind,key) for key in keys)


def stratified_probability(bands,key,alpha=.05,looks=1):
    """Point estimate and simultaneous shell bounds for one fixed event.

    Unchecked out-of-support draws contribute zero. Confidence bounds use
    the exact joint normalization, rather than treating the weights as IID.
    """
    accepted=math.fsum(b.mass*b.accepted/b.trials for b in bands if b.trials)
    event=math.fsum(b.mass*b.hits[key]/b.trials for b in bands if b.trials)
    per_band=alpha/(len(bands)*looks)
    intervals=[confidence(b.hits[key],b.trials,per_band) if b.trials else (0.,1.) for b in bands]
    lower=max(0.,math.fsum(b.mass*q[0] for b,q in zip(bands,intervals)))
    upper=min(1.,math.fsum(b.mass*q[1] for b,q in zip(bands,intervals)))
    estimate=min(1.,event/accepted) if accepted and event else None
    return dict(estimate=estimate,lower=min(estimate,lower) if estimate is not None else lower,
                upper=max(estimate or 0.,upper))


def refinement_bands(bands,threshold,known_risks,cap=3):
    """Prefer unresolved, observed events and strata near the decision scale."""
    evaluated=[b for b in bands if b.trials]
    keys=set().union(*(b.hits for b in evaluated))
    keys.add(('package',None))
    relevant=[]
    for key in keys:
        point=math.fsum(b.mass*b.hits[key]/b.trials for b in evaluated)
        if not point:continue
        interval=stratified_probability(bands,key,looks=3)
        if interval['upper']<threshold or interval['lower']>=threshold:continue
        if point>=threshold*.1:relevant.append(key)
    ranked=[]
    for i,b in enumerate(bands):
        if not b.trials:continue
        score=0.
        for key in relevant:
            hits=b.hits[key]
            if not hits:continue
            f=hits/b.trials
            score=max(score,b.mass*math.sqrt(max(f*(1.-f),.25/b.trials)/b.trials))
        if known_risks and threshold/32.<=b.mass<=threshold*32.:
            # Also inspect unexplored tails close to the selected level.
            proximity=1.+abs(math.log(max(b.mass,1e-300)/threshold))
            score=max(score,min(b.mass,threshold*4.)/(proximity*math.sqrt(b.trials)))
        if score:ranked.append((score,i))
    return [i for _,i in sorted(ranked,reverse=True)[:cap]]


def measure(solver,p,cfg,progress,*,evidence=None,target_level=None,pipeline=None):
    from contextlib import closing
    from .reconstruction_tail import GaussianStrata,GaussianSupport
    from .reconstruction_workers import pose_lanes,pose_worker_memory,worker_copy

    base=2**min(11,cfg.reconstruction_grid_nodes+3)
    count=len(solver.model.bound.centers)
    level=p.target_nsigma if target_level is None else target_level
    threshold=math.erfc(level/math.sqrt(2.)) if 0.<level<math.inf else 0.
    support=GaussianSupport(p,count)
    deterministic=not support.dimension
    strata=GaussianStrata(support,level) if not deterministic else None
    bands=[StratumCounts(b[3]) for b in strata.bands] if strata else [StratumCounts(1.)]
    if not bands:raise ArithmeticError('正态分层在输入偏移范围内没有有效概率质量')
    rng=np.random.default_rng(cfg.random_seed)
    solver._plans_for_all_poses(None)
    memory=pose_worker_memory(solver.model.cache)
    profile=resource_profile(process_memory_mb=memory)
    workers=min(profile['process_workers'],base,profile['memory_budget_mb']//memory)
    reuse=bool(not deterministic and pipeline and pipeline.pool and max(2,workers//2)<=pipeline.pool.workers<=workers)
    if pipeline and not reuse:pipeline.close()
    lanes=pose_lanes(solver,workers) if not deterministic and not reuse else None
    profile=dict(profile,workers=1 if deterministic else min(profile['workers'],max(1,int(profile['memory_budget_mb']*.45)//memory)))
    local=threading.local()
    engines=[];protected=set();done=0;total=0
    looks=3 if threshold else 1
    parallel=reuse or lanes is not None or profile['workers']>1
    radii=np.asarray([max(abs(g.bounds[0]-c[0]),abs(g.bounds[2]-c[0]))+
                      max(abs(g.bounds[1]-c[1]),abs(g.bounds[3]-c[1]))
                      for g,c in zip(solver.model.case['dies'],solver.model.bound.centers)])

    def evaluate(item):
        if not hasattr(local,'checker'):
            engine=worker_copy(solver);engines.append(engine)
            local.checker=PoseCheck(engine)
        return local.checker.evaluate(*item)

    def run(allocations,stage):
        nonlocal done,total
        samples=[];owners=[]
        for i,n in allocations.items():
            cancel_check()
            state=strata.draw(i,n,rng) if strata else support.means[None,:,:]
            bands[i].trials+=n
            owners.extend([i]*len(state));samples.append(state)
        states=np.concatenate(samples)
        total+=len(states)
        indices=range(len(states))
        if parallel and len(states)>1:
            # Large motions are more likely to need electrical repair. Start
            # those early without changing the sampled poses or their strata.
            displacement=np.abs(states[:,:,:2]).sum(axis=2)+radii*np.abs(states[:,:,2])
            indices=np.argsort(-displacement.max(axis=1),kind='stable')
        visits=((int(i),states[i]) for i in indices)
        from time import monotonic
        started=done
        last_idle=monotonic()
        active_workers=(pipeline.pool.workers if reuse else lanes.workers if lanes else profile['workers'])
        progress(round(100*stage/looks),f'正态分层联合DRC · 第 {stage+1} 轮 · 准备 {len(states):,} 个姿态（{active_workers} 路并行）')
        def idle():
            nonlocal last_idle
            now=monotonic()
            if now-last_idle<1.5:return
            last_idle=now
            percent=round(100*(stage+(done-started)/len(states))/looks)
            progress(percent,f'正态分层联合DRC · 第 {stage+1} 轮 · 已核验 {done-started:,}/{len(states):,}（累计 {done:,}），正在处理剩余任务')
        if reuse:tasks=pipeline.samples(visits,idle)
        elif lanes:tasks=lanes.run(visits,idle)
        else:tasks=parallel_iter(evaluate,visits,profile,ordered=False,idle=idle)
        with closing(tasks):
            for j,(index,failed,zones,figures,events,hard) in enumerate(tasks,1):
                cancel_check()
                bands[owners[index]].add(failed,zones,figures,events);protected.update(hard)
                done+=1
                percent=round(100*(stage+j/len(states))/looks)
                progress(percent,f'正态分层联合DRC · 第 {stage+1} 轮 · 已核验 {j:,}/{len(states):,}（累计 {done:,}）')

    known_risks=bool(evidence and (evidence.get('figure_witnesses') or
                                   any(q.get('has_failure') for q in evidence.get('zones',{}).values())))
    try:
        if deterministic:run({0:1},0)
        else:
            # Purely unresolved tail mass smaller than 0.5% of the threshold
            # cannot materially change a resolved measurement. Keep its full
            # probability in the upper bound instead of spending geometry.
            omitted=0.;skip=set()
            for i,b in sorted(enumerate(bands),key=lambda item:item[1].mass):
                if omitted+b.mass>threshold*.005 or i==0:break
                omitted+=b.mass;skip.add(i)
            initial=max(8,min(48,base//8))
            finer=max(12,min(64,base//4))
            run({i:base if i==0 else finer if threshold/32.<=band.mass<=threshold*32. else initial
                 for i,band in enumerate(bands) if i not in skip},0)
            for stage in range(1,looks):
                active=refinement_bands(bands,threshold,known_risks)
                if not active:break
                run({i:max(8,min(bands[i].trials,base//4)) for i in active},stage)
    finally:
        if lanes:lanes.close()
        for engine in engines:engine.close()

    def bounds(key,alpha=.05):
        if deterministic:
            result=float(bool(bands[0].hits[key]))
            return dict(estimate=result,lower=result,upper=result)
        return stratified_probability(bands,key,alpha,looks)

    events=set().union(*(b.hits for b in bands))
    catalogs={kind:{key:bounds((kind,key)) for label,key in events if label==kind}
              for kind in ('figures','zones','events')}
    event_alpha=.01/max(1,len(catalogs['events']))
    waiver_upper={key:bounds(('events',key),event_alpha)['upper']
                  for key in catalogs['events'] if key not in protected}
    package=bounds(('package',None))
    observed=math.fsum(b.mass*b.accepted/b.trials for b in bands if b.trials)
    clear=math.fsum(b.mass*(b.accepted-b.hits['package',None])/b.trials for b in bands if b.trials)
    failure=package['estimate'] or 0.
    progress(100,f'正态分层联合DRC完成 · {total:,} 个姿态')
    return dict(method='continuous',value=clear/observed if observed else None,failure=failure,
                failure_log=math.log(failure) if failure else None,
                failure_interval=(package['lower'],package['upper']),observed=observed,
                total=total,central_samples=bands[0].trials,grid_nodes=cfg.reconstruction_grid_nodes,
                local_checks=total,pair_checks=total,scale_nsigma=level,deterministic=deterministic,
                scope='按输入均值、标准差与 XY 相关性构建有界联合正态，通过自适应分层核验计算失效概率。',
                limitation='区间为有限样本的统计置信界。极少发生、未解析的违规仍保留实际 DRC。',
                strata=[(b.mass,b.trials,b.accepted) for b in bands],
                catalogs=catalogs,unobserved=bounds(('none',None)),drc_event_probability=waiver_upper)


def attach_probabilities(evidence,result,threshold):
    from .drc_waivers import below_yield_level
    catalogs=result['catalogs']
    def decorate(row):
        pending=bool(threshold and row['lower']<threshold<=row['upper'])
        return dict(row,threshold=threshold,certified=result['deterministic'],precision_pending=pending)
    unseen=decorate(result['unobserved'])
    probabilities={key:decorate(row) for key,row in catalogs['events'].items()}
    protected=evidence.get('protected_events',())
    def low_only(events):
        return all(key not in protected and below_yield_level(probabilities.get(key,unseen)) for key in events)
    return dict(evidence,
                zones={key:dict(row,probability=decorate(catalogs['zones'][key]) if key in catalogs['zones'] else unseen)
                       for key,row in evidence['zones'].items()},
                figure_probabilities={key:decorate(row) for key,row in catalogs['figures'].items()},
                physical_event_probabilities=probabilities,
                low_probability_poses=frozenset(index for index,events in evidence.get('classifiable_event_poses',{}).items()
                                                if low_only(events)),
                no_observed_event=unseen,drc_event_probability=result['drc_event_probability'])
