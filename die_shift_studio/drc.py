"""The same parallel-edge rules serve global display and candidate acceptance.

KLayout supplies unshielded edge pairs, not a raster approximation. Reported edge portions retain common contour vertices for adjacent pairs.
Their shared endpoints are excluded before producing a marker. A 5 degree
angle limit is independent of the minimum allowed copper corner angle.
"""
from collections import OrderedDict
import math
import numpy as np
import shapely
from shapely.strtree import STRtree

PARALLEL_DEGREES=5.

from .native_backend import compute,geometry as native_operation

def rule_region(geometry,distance,dbu,kind='width'):
    return native_operation(kind,geometry,dbu,distance)

def rule_area(geometry,distance,dbu,kind='width'):
    return compute(kind,geometry.wkb,float(dbu),float(distance))[1]

def local_foreign(a,b,distance,dbu):
    """Remote edges cannot contribute to an inter-net distance violation.

    Clip beyond the rule distance plus two DBU; introduced clipping edges are
    then outside the search threshold. Actual overlap is retained exactly.
    """
    if shapely.get_num_coordinates(b)<128:return b
    x0,y0,x1,y1=a.bounds;pad=distance+max(2*dbu,1e-7)
    return b.intersection(shapely.box(x0-pad,y0-pad,x1+pad,y1+pad))

def separation_area(a,b,distance,dbu):
    a_loc=local_foreign(b,a,distance,dbu)
    b_loc=local_foreign(a,b,distance,dbu)
    overlap=a_loc.intersection(b_loc) if a_loc.intersects(b_loc) else shapely.Polygon()
    from .native_backend import packed
    aw,bw=a_loc.wkb,b_loc.wkb
    packed(aw,float(dbu),a_loc);packed(bw,float(dbu),b_loc)
    return (max(dbu*dbu,overlap.area) if not overlap.is_empty else 0.)+compute('separation',aw,float(dbu),float(distance),bw)[1]

def separation_region(a,b,distance,dbu):
    a_loc=local_foreign(b,a,distance,dbu)
    b_loc=local_foreign(a,b,distance,dbu)
    overlap=a_loc.intersection(b_loc) if a_loc.intersects(b_loc) else shapely.Polygon()
    if not overlap.is_empty and overlap.area==0:overlap=overlap.buffer(dbu)
    sep=native_operation('separation',a_loc,dbu,distance,b_loc)
    if overlap.is_empty:return sep
    if sep.is_empty:return overlap
    return shapely.union_all([overlap,sep])

class GlobalDRC:
    """Full layout DRC with bounded, per-copper immutable geometry caching.

    Static layers and same-owner rigid layers are checked once in local space;
    only cross-owner spacing and deformed copper require new edge checks.
    """
    def __init__(self,model,parameters):
        self.model=model;self.p=parameters;self.cache=OrderedDict();self.rigid_cache={};self.hits=0;self.misses=0
        self.capacity=max(512,min(8192,len(model.nodes)*3));self.pairs={};self.cut_cache={}
        import threading
        self.lock=threading.RLock()
    def cached(self,geometry,width,space,angle,*,rigid=False):
        key=(geometry.wkb,width,space,angle)
        with self.lock:
            if key in self.rigid_cache:self.hits+=1;return self.rigid_cache[key]
            if key in self.cache:self.hits+=1;self.cache.move_to_end(key);return self.cache[key]
        from .geometry_rules import angle_regions
        from .native_backend import compute_width_space,packed
        self.misses+=1;dbu=self.model.data.dbu_um
        out=[]
        if width>0 or space>0:
            packed(key[0],float(dbu),geometry)
        if width>0 and space>0:
            wg,sg=compute_width_space(key[0],float(dbu),float(width),float(space))
            out.append(('线宽不足',wg))
            out.append(('线距不足',sg))
        else:
            if width>0:out.append(('线宽不足',rule_region(geometry,width,dbu)))
            if space>0:out.append(('线距不足',rule_region(geometry,space,dbu,'space')))
        if angle:out.append(('最小内角不足',angle_regions(geometry,angle,dbu)))
        out=[(k,g) for k,g in out if not g.is_empty]
        with self.lock:
            if rigid:
                self.rigid_cache[key]=out
            else:
                self.cache[key]=out
                while len(self.cache)>self.capacity:self.cache.popitem(last=False)
        return out
    def frame(self,states,replacements=None,settings=None,progress=None,owners=None,scopes=None,*,electrical=False,pieces=(),changed_refs=None,ws_out=None):
        from .current_drc import frame
        return frame(self,states,replacements,settings,progress,owners,scopes,electrical=electrical,pieces=pieces,changed_refs=changed_refs,ws_out=ws_out)
