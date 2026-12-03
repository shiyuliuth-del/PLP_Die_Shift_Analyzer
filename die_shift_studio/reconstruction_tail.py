"""Importance proposals for physical reconstruction risks near DRC witnesses.

All probabilities use the original bounded Gaussian density. Rectangular
proposals only select where to evaluate the actual reconstruction and DRC.
"""
import math
import numpy as np
from scipy.special import logsumexp

from .distribution import normalizer
from .statistics import mean_and_bounds, std_devs
from .resources import cancel_check


class GaussianSupport:
    def __init__(self, parameters, count):
        self.means=[];self.bounds=[];self.blocks=[];self.dimension=0;self.log_normalization=0.
        for i in range(count):
            p=parameters.for_die(i)
            mean,bounds=mean_and_bounds(p,count)
            sx,sy,st=np.where(bounds>0,std_devs(p),0.)
            rho=p.rho_xy;columns=[]
            if sx:columns.append((sx,rho*sy,0.))
            if sy and (not sx or abs(rho)<1):
                columns.append((0.,sy*(math.sqrt((1.-rho)*(1.+rho)) if sx else 1.),0.))
            if st:columns.append((0.,0.,st))
            basis=np.asarray(columns,float).reshape(-1,3).T
            # Invert in standardized coordinates. Length and angle can have
            # very different scales, even though both variances are nonzero.
            scale=np.where((sx,sy,st),(sx,sy,st),1.)
            inverse=np.linalg.pinv(basis/scale[:,None])/scale[None,:] if columns else np.empty((0,3))
            to=self.dimension+len(columns)
            self.blocks.append((slice(self.dimension,to),basis,inverse))
            self.dimension=to;self.means.append(mean);self.bounds.append(bounds)
            self.log_normalization+=math.log(normalizer(p,count)[0])
        self.means=np.asarray(self.means);self.bounds=np.asarray(self.bounds)

    def latent(self, poses):
        return np.concatenate([(poses[...,i,:]-self.means[i])@inv.T
                               for i,(_,_,inv) in enumerate(self.blocks)],axis=-1)

    def physical(self, latent):
        return np.stack([self.means[i]+latent[...,span]@basis.T
                         for i,(span,basis,_) in enumerate(self.blocks)],axis=-2)

    def log_density(self, latent, poses):
        valid=np.all(abs(poses-self.means)<=self.bounds+1e-12,axis=(-2,-1))
        logp=-.5*(np.sum(latent*latent,axis=-1)+self.dimension*math.log(2*math.pi))-self.log_normalization
        return np.where(valid,logp,-np.inf)


def proposal_centers(evidence,support,limit):
    if not evidence or not support.dimension:return []
    grid=evidence['grid']
    seeds={}
    for key,row in evidence.get('zones',{}).items():
        hit=row.get('witness')
        if hit is not None:seeds[(key[0],key[1],key[2],hit['index'])]=hit
    seeds.update(evidence.get('figure_witnesses',{}))
    centers={}
    for key,hit in seeds.items():
        cancel_check()
        if not hit.get('choices'):continue
        owner=key[2]
        pose=np.asarray([local[digit] for local,digit in zip(grid.locals,hit['choices'])])
        z=support.latent(pose);displacement=support.physical(z)-support.means
        if np.any(abs(displacement)>support.bounds+1e-8):
            # The discrete representative can be off the support of a
            # perfectly correlated distribution. Verify only physical draws.
            ratio=np.max(np.divide(abs(displacement),support.bounds,
                                    out=np.zeros_like(displacement),where=support.bounds>0))
            z/=max(1.,ratio)
        # Keep unrelated DIEs central; also consider a joint proposal for a
        # real multi-DIE conflict. No marginal failure independence assumption.
        focused=np.zeros_like(z)
        if 0<=owner<len(support.blocks):
            part=support.blocks[owner][0];focused[part]=z[part]
        candidates=[focused,z]
        if np.max(abs(z),initial=0.)>4.:
            candidates.extend((.8*focused,.8*z))
        for candidate in candidates:
            if np.max(abs(candidate),initial=0.)<2.5:continue
            signature=tuple(np.round(candidate,1))
            centers[signature]=candidate
    # Cover distinct directions across the layout before refining one tail.
    ranked=sorted(centers.values(),key=lambda z:float(z@z))
    chosen=[]
    while ranked and len(chosen)<limit:
        center=ranked.pop(0) if not chosen else max(ranked,key=lambda z:min(np.linalg.norm(z-c) for c in chosen))
        if chosen:ranked=[z for z in ranked if z is not center]
        chosen.append(center)
    return chosen


def weighted_poses(parameters, central, evidence, seed, tail_budget):
    """Fixed defensive mixture using independent central and bounded tail draws.

    Returns physical poses and log weights. Tail proposals may reach outside
    the input limits. Such draws have zero weight and are omitted from DRC.
    Their allocation remains in the proposal density.
    """
    if tail_budget<2 or not evidence:return central,np.full(len(central),-math.log(len(central)))
    support=GaussianSupport(parameters,central.shape[1])
    centers=proposal_centers(evidence,support,min(8,tail_budget//2))
    if not centers:return central,np.full(len(central),-math.log(len(central)))
    rng=np.random.default_rng(seed)
    vectors=[support.latent(central)];boxes=[]
    for i,center in enumerate(centers):
        samples=tail_budget//len(centers)+(i<tail_budget%len(centers))
        # Overlap the interior proposal and the extreme when they are close.
        # Tail draws still go through the whole physical solver.
        half=np.clip(abs(center)*.12,.25,1.1)
        low,high=center-half,center+half
        boxes.append((low,high,math.log(samples)-float(np.log(high-low).sum())))
        vectors.append(rng.uniform(low,high,(samples,len(center))))
    z=np.concatenate(vectors)
    physical=support.physical(z)
    physical[:len(central)]=central
    log_p=support.log_density(z,physical)
    log_den=log_p+math.log(len(central))
    for low,high,log_count_density in boxes:
        inside=np.all((z>=low)&(z<=high),axis=1)
        log_den[inside]=np.logaddexp(log_den[inside],log_count_density)
    keep=np.isfinite(log_p)
    if not np.all(keep[:len(central)]):raise ValueError('主样本超出输入偏移范围')
    log_weight=log_p[keep]-log_den[keep]
    return physical[keep],log_weight-logsumexp(log_weight)


def probability_text(probability, decimals):
    """Format a single estimate, including positive probabilities below float range."""
    from .width_yield import percentage_text
    if probability is None:return '未检出'
    log_mass=probability.get('log_estimate')
    value=probability['estimate']
    if log_mass is not None and not value:
        exponent=math.floor(log_mass/math.log(10)+2)
        mantissa=math.exp(log_mass+(2-exponent)*math.log(10))
        rounded=round(mantissa,decimals)
        if rounded>=10:rounded/=10;exponent+=1
        return f'{rounded:.{decimals}f}e{exponent:+d}%'
    if value is None:return '未检出'
    return percentage_text(value,0.,decimals)
