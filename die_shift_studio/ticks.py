"""One to five minor marks per major interval, using interval length and pixels."""
import numpy as np
from matplotlib.ticker import Locator

class DistanceMinorLocator(Locator):
    def __init__(self):
        self._cache_key=None;self._cache_values=None
    def __call__(self):
        major=np.asarray(self.axis.get_majorticklocs(),dtype=float);lo,hi=sorted(self.axis.get_view_interval())
        if len(major)<2 or hi<=lo:return []
        pixels=float(self.axis.axes.bbox.width if self.axis.axis_name=='x' else self.axis.axes.bbox.height)
        key=(lo,hi,pixels,major.tobytes())
        if key==self._cache_key and self._cache_values is not None:
            return self._cache_values.copy() if isinstance(self._cache_values,np.ndarray) else list(self._cache_values)
        gap=float(np.median(np.diff(major)))
        if not np.isfinite(gap) or gap<=0.:return []
        interval_pixels=pixels*gap/(hi-lo)
        # At most six subintervals; use a pleasant subdivision for this physical major step.
        mantissa=gap/10**np.floor(np.log10(gap));preferred=5 if abs(mantissa-5)<.1 else (4 if abs(mantissa-2)<.1 else 6)
        subdivisions=min(preferred,max(2,min(6,int(interval_pixels/15))))
        values=np.concatenate([a+gap*np.arange(1,subdivisions)/subdivisions for a in major[:-1]])
        result=self.raise_if_exceeds(values[(values>=lo)&(values<=hi)])
        self._cache_key=key
        self._cache_values=result.copy() if isinstance(result,np.ndarray) else tuple(result)
        return result
    def tick_values(self,vmin,vmax):return self()
