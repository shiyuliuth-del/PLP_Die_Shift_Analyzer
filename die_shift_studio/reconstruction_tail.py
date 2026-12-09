"""Stratified integration of the bounded Gaussian reconstruction model."""
import math
import numpy as np
from scipy.special import erf, erfinv, logsumexp, ndtr, ndtri

from .distribution import normal_interval,normalizer
from .statistics import mean_and_bounds, std_devs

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
        caps=[]
        for (_,basis,inverse),bound in zip(self.blocks,self.bounds):
            block=abs(inverse)@bound
            for row,extent in zip(basis,bound):
                axes=np.flatnonzero(row)
                if len(axes)==1:
                    i=int(axes[0]);block[i]=min(block[i],extent/abs(row[i]))
            caps.append(block)
        self.caps=np.concatenate(caps)

    def latent(self, poses):
        return np.concatenate([(poses[...,i,:]-self.means[i])@inv.T
                               for i,(_,_,inv) in enumerate(self.blocks)],axis=-1)

    def physical(self, latent):
        return np.stack([self.means[i]+latent[...,span]@basis.T
                         for i,(span,basis,_) in enumerate(self.blocks)],axis=-2)

class GaussianStrata:
    """Disjoint shells of max |Z| in independent standard-normal coordinates.

    Each shell is split by the first axis outside the inner box. This samples
    very small tail masses without subtracting two nearly equal CDFs.
    """
    def __init__(self, support, level):
        self.support=support
        k=level if 0<level<math.inf else 4.
        outer=max(support.caps,default=0.)
        edges=sorted({0.,outer,*(x for x in (2.5,3.75,k-1.,k-.25,k,k+.25,k+1.) if 0.<x<outer)})
        self.bands=[]
        for lo,hi in zip(edges,edges[1:]):
            lower=np.minimum(lo,support.caps)
            upper=np.minimum(hi,support.caps)
            inside=erf(lower/math.sqrt(2))
            entire=erf(upper/math.sqrt(2))
            # First axis exceeding lo; earlier axes remain inside lo.
            crossing=np.where(lower==0.,entire,2*normal_interval(lower,upper))
            with np.errstate(divide='ignore'):
                earlier=np.r_[0.,np.cumsum(np.log(inside[:-1]))]
                later=np.r_[np.cumsum(np.log(entire[:0:-1]))[::-1],0.]
                log_parts=np.log(crossing)+earlier+later
            log_mass=float(logsumexp(log_parts))
            if math.isfinite(log_mass):
                mass=math.exp(log_mass-support.log_normalization)
                if mass:self.bands.append((lower,upper,np.exp(log_parts-log_mass),mass))

    def draw(self,index,count,rng):
        lower,upper,components,_=self.bands[index]
        pivot=rng.choice(len(lower),size=count,p=components/components.sum())
        axes=np.arange(len(lower))[None,:]
        prior=axes<pivot[:,None]
        main=axes==pivot[:,None]
        lo=np.where(main,lower,0.)
        hi=np.where(prior,lower,upper)
        u=rng.random(hi.shape)
        # In the positive tail, sample survival mass directly. The symmetric
        # error-function form is stable for a sub-sigma box around zero.
        sf=ndtr(-lo)*(1-u)+ndtr(-hi)*u
        tail=-ndtri(sf)
        central=math.sqrt(2)*erfinv(u*erf(hi/math.sqrt(2)))
        magnitude=np.where(lo>0.,tail,central)
        z=magnitude*rng.choice((-1.,1.),size=hi.shape)
        poses=self.support.physical(z)
        inside=np.all(abs(poses-self.support.means)<=self.support.bounds+1.e-12,axis=(1,2))
        return poses[inside]


def probability_text(probability, decimals, *, level_filter=False):
    """Format a single estimate, including positive probabilities below float range."""
    from .width_yield import percentage_text
    if probability is None:return '--%' if level_filter else '未检出'
    if level_filter and probability.get('threshold',0.)>0.:
        if probability['upper']<probability['threshold'] or probability.get('precision_pending'):return '--%'
    log_mass=probability.get('log_estimate')
    value=probability['estimate']
    if log_mass is not None and not value:
        exponent=math.floor(log_mass/math.log(10)+2)
        mantissa=math.exp(log_mass+(2-exponent)*math.log(10))
        rounded=round(mantissa,decimals)
        if rounded>=10:rounded/=10;exponent+=1
        return f'{rounded:.{decimals}f}e{exponent:+d}%'
    if value is None:return '--%' if level_filter else '未检出'
    return percentage_text(value,0.,decimals)
