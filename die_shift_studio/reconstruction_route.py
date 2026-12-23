"""Nominal, topology-constrained routes shared by every preview pose.

The medial graph is a navigation aid only. Every cut is measured against the
original polygon, and must separate its moving terminals from fixed terminals.
No nearest-chip assignment is performed here. Units are micrometres.
"""
from dataclasses import dataclass,field
from functools import lru_cache
import hashlib
from collections import OrderedDict
from contextlib import contextmanager
import heapq
import math
import threading
import numpy as np
import shapely
from shapely.ops import split
from scipy.spatial import Voronoi,cKDTree,QhullError

from .resources import cancel_check

_FAST_WARP = threading.local()
_FULL_UNION_LOCK = threading.Lock()
_FULL_UNION_CACHE = OrderedDict()


@contextmanager
def fast_warp_scope(enabled=True):
    prev = getattr(_FAST_WARP, 'active', False)
    _FAST_WARP.active = bool(enabled)
    try:
        yield
    finally:
        _FAST_WARP.active = prev


def register_full_union(fixed, active, rigid, tolerance, full):
    key = (id(fixed), id(active), id(rigid), float(tolerance))
    with _FULL_UNION_LOCK:
        _FULL_UNION_CACHE[key] = (fixed, active, rigid, full)
        _FULL_UNION_CACHE.move_to_end(key)
        while len(_FULL_UNION_CACHE) > 512:
            _FULL_UNION_CACHE.popitem(last=False)


def lookup_full_union(fixed, active, rigid, tolerance):
    key = (id(fixed), id(active), id(rigid), float(tolerance))
    with _FULL_UNION_LOCK:
        entry = _FULL_UNION_CACHE.get(key)
        if entry is not None and entry[0] is fixed and entry[1] is active and entry[2] is rigid:
            _FULL_UNION_CACHE.move_to_end(key)
            return entry[3]
    return None

EMPTY=shapely.Polygon()
_PARTITION_MISS=object()


def clean_overlay(g,tolerance):
    """Remove only sub-DBU floating overlay spurs, never edit imported source."""
    if g.is_empty:return g
    if g.geom_type=='Polygon' and not g.interiors and len(g.exterior.coords)<=5:return g
    epsilon=max(tolerance*1e-6,np.spacing(max(1.,max(abs(x) for x in g.bounds)))*32)
    simple=g.simplify(epsilon,preserve_topology=False)
    if not simple.is_empty and simple.is_valid and abs(simple.area-g.area)<=max(tolerance*tolerance*.01,epsilon*g.length):return simple
    return g


def part_key(part):
    return (part['a'],part['b'],*part.get('angles',(0.,0.)),part['strict_box'].wkb if part.get('strict_box') is not None else None)


def blade_contact(near,far,tolerance):
    """A common exterior tip is admissible. An interior crossing is not."""
    if near is None or far is None or near.geom_type!='LineString' or far.geom_type!='LineString':
        return False,None
    eps=max(tolerance*.01,1e-8)
    if not near.dwithin(far,eps):return False,None
    cut=near.intersection(far)
    if not cut.is_empty and (cut.geom_type!='Point' or
            cut.distance(near.boundary)>eps or cut.distance(far.boundary)>eps):
        return True,None
    a,b=shapely.shortest_line(near.boundary,far.boundary).coords
    if math.dist(a,b)>eps:return not cut.is_empty,None
    return False,shapely.Point(b)


def parts(g):
    if g is None or g.is_empty:return []
    if g.geom_type=='Polygon':return [g]
    return [p for child in getattr(g,'geoms',()) for p in parts(child)]


def _fast_single_split(poly, p0, perp, eps, *, starts=None, ends=None, endpoints=None):
    """Exact O(V) half-plane split for a hole-free simple polygon with 2 line crossings."""
    if poly.geom_type!='Polygon' or poly.interiors:
        return None
    if starts is None or ends is None:
        coords=shapely.get_coordinates(poly.exterior)
        if len(coords)<4:return None
        starts=coords[:-1];ends=coords[1:]
    elif len(starts)<3:
        return None
    d0=(starts-p0)@perp
    if np.any(np.abs(d0)<=eps):
        return None
    d1=np.empty_like(d0)
    d1[:-1]=d0[1:];d1[-1]=d0[0]
    cross=np.flatnonzero((d0<0)!=(d1<0))
    if len(cross)!=2:
        return None
    i0,i1=int(cross[0]),int(cross[1])
    h0=starts[i0]+(d0[i0]/(d0[i0]-d1[i0]))*(ends[i0]-starts[i0])
    h1=starts[i1]+(d0[i1]/(d0[i1]-d1[i1]))*(ends[i1]-starts[i1])
    if endpoints is not None and len(endpoints)>=2:
        e0,e1=endpoints[0],endpoints[-1]
        snap_eps=max(eps*16,1e-9)
        if np.linalg.norm(h0-e0)<=snap_eps and np.linalg.norm(h1-e1)<=snap_eps:
            h0,h1=e0,e1
        elif np.linalg.norm(h0-e1)<=snap_eps and np.linalg.norm(h1-e0)<=snap_eps:
            h0,h1=e1,e0
    n_verts=len(starts)
    ring_a=np.empty((i1-i0+3,2),dtype=float)
    ring_a[0]=h0;ring_a[1:i1-i0+1]=starts[i0+1:i1+1];ring_a[-2]=h1;ring_a[-1]=h0
    tail_len=n_verts-i1-1;head_len=i0+1
    ring_b=np.empty((tail_len+head_len+3,2),dtype=float)
    ring_b[0]=h1
    if tail_len:ring_b[1:1+tail_len]=starts[i1+1:]
    ring_b[1+tail_len:1+tail_len+head_len]=starts[:head_len]
    ring_b[-2]=h0;ring_b[-1]=h1
    pa=shapely.Polygon(ring_a);pb=shapely.Polygon(ring_b)
    if pa.is_empty or pb.is_empty or not (pa.is_valid and pb.is_valid):
        return None
    return (pa,pb) if d0[i0+1]>0 else (pb,pa)


def split_blades(geom,blades,tolerance=1e-3):
    """Split a polygon by multiple blades, using simultaneous polygonize for hole-bounded loops."""
    from shapely.ops import polygonize
    valid_blades=[b for b in blades if b is not None and not b.is_empty]
    if not valid_blades:return parts(geom)
    if len(valid_blades)==1:
        try:return parts(split(geom,valid_blades[0]))
        except (ValueError,shapely.errors.GEOSException):return parts(geom)
    out=[]
    for poly in parts(geom):
        px0,py0,px1,py1=poly.bounds
        hits=[b for b in valid_blades
              if px0<=b.bounds[2] and px1>=b.bounds[0] and py0<=b.bounds[3] and py1>=b.bounds[1] and poly.intersects(b)]
        if not hits:out.append(poly);continue
        if len(hits)==1 or not poly.interiors:
            current=[poly]
            for blade in hits:
                bx0,by0,bx1,by1=blade.bounds
                nxt=[]
                for item in current:
                    ix0,iy0,ix1,iy1=item.bounds
                    if ix0<=bx1 and ix1>=bx0 and iy0<=by1 and iy1>=by0 and item.intersects(blade):
                        try:nxt.extend(parts(split(item,blade)))
                        except (ValueError,shapely.errors.GEOSException):nxt.append(item)
                    else:nxt.append(item)
                current=nxt
            out.extend(current)
            continue
        try:
            lines=shapely.union_all([poly.boundary,*hits])
            faces=list(polygonize(lines))
        except (ValueError,shapely.errors.GEOSException):
            out.append(poly);continue
        eps=max(tolerance*tolerance,poly.area*1e-10)
        probe=shapely.from_wkb(poly.wkb)
        shapely.prepare(probe)
        pieces=[]
        for face in faces:
            if face.area<=eps:continue
            if probe.covers(face):pieces.append(face)
            elif not probe.touches(face) and probe.intersects(face):
                pieces.extend(p for p in parts(face.intersection(poly)) if p.area>eps)
        area_eps=max(tolerance*tolerance*4,poly.area*1e-7)
        if pieces and abs(sum(p.area for p in pieces)-poly.area)<=area_eps:out.extend(pieces)
        else:out.append(poly)
    return out


def union_region_masks(geometries, tolerance):
    """Unite derived copper partitions, repairing self-touching input faces."""
    try:
        result=shapely.union_all(geometries)
        if result.is_valid and (result.is_empty or result.geom_type in ('Polygon','MultiPolygon')):return result
    except shapely.errors.GEOSException:
        pass
    polygons=[p for g in geometries for p in parts(g if g.is_valid else shapely.make_valid(g))]
    try:
        result=shapely.union_all(polygons)
        if result.is_valid:return result
    except shapely.errors.GEOSException:
        pass
    return shapely.union_all(polygons,grid_size=tolerance)


@lru_cache(maxsize=192)
def _medial_kdtree(wkb,width):
    nodes,base=medial_graph(wkb,width)
    if not len(nodes):return nodes,base,np.empty(0,int),None
    active=np.array([i for i,row in enumerate(base) if row],dtype=int)
    tree=cKDTree(nodes[active]) if len(active) else None
    return nodes,base,active,tree


@lru_cache(maxsize=192)
def medial_graph(wkb,width):
    poly=shapely.from_wkb(wkb)
    shapely.prepare(poly)
    step=max(float(width)/3,poly.length/3500,1e-4)
    boundary=shapely.segmentize(poly.boundary,step)
    xy=np.unique(shapely.get_coordinates(boundary),axis=0)
    try:vor=Voronoi(xy)
    except QhullError:return np.empty((0,2)),()
    nodes=vor.vertices
    inside=shapely.contains_xy(poly,nodes[:,0],nodes[:,1])
    pairs=np.array([r for r in vor.ridge_vertices if len(r)==2 and min(r)>=0],dtype=int).reshape(-1,2)
    pairs=pairs[inside[pairs].all(axis=1)]
    if not len(pairs):return np.empty((0,2)),()
    segments=shapely.linestrings(nodes[pairs]);pairs=pairs[shapely.covers(poly,segments)]
    if not len(pairs):return np.empty((0,2)),()
    diff=nodes[pairs[:,0]]-nodes[pairs[:,1]]
    lengths=np.hypot(diff[:,0],diff[:,1])
    keep=lengths>1e-10
    pairs=pairs[keep];lengths=lengths[keep]
    graph=[[] for _ in nodes]
    for (i,j),length in zip(pairs.tolist(),lengths.tolist()):
        graph[i].append((j,length));graph[j].append((i,length))
    return nodes,tuple(tuple(v) for v in graph)


def trace(poly,start,end,width,visibility_budget=None):
    """Shortest interior medial path, with exact source terminal endpoints."""
    # Prepared GEOS indexes are lazily mutated. Never attach one to a
    # source polygon shared by foreground and background reconstruction.
    poly=shapely.from_wkb(poly.wkb)
    endpoints=shapely.MultiPoint([start,end])
    # A path certified by exact covers cannot begin outside its domain or
    # cross disconnected components. Reject before constructing large graphs.
    if not poly.covers(endpoints):return None
    if poly.geom_type=='MultiPolygon':
        poly=next((g for g in poly.geoms if g.covers(endpoints)),None)
        if poly is None:return None
    shapely.prepare(poly)
    start,end=np.asarray(start,float),np.asarray(end,float)
    if np.linalg.norm(end-start)<1e-8:return None
    direct=shapely.LineString([start,end])
    if poly.covers(direct):return direct
    wkb=poly.wkb;w_key=round(float(width),6)
    nodes,base=medial_graph(wkb,w_key)
    if not len(nodes):
        from .reconstruction_visibility import trace as fallback
        return fallback(poly,start,end,width,max_edges=visibility_budget)
    c_nodes,c_base,active,tree=_medial_kdtree(wkb,w_key)
    if c_nodes is not nodes or c_base is not base:
        active=np.array([i for i,row in enumerate(base) if row],dtype=int)
        tree=cKDTree(nodes[active]) if len(active) else None
    if tree is None:
        from .reconstruction_visibility import trace as fallback
        return fallback(poly,start,end,width,max_edges=visibility_budget)
    src,dst=len(nodes),len(nodes)+1
    k=min(24,len(active))
    src_edges=[];dst_edges={}
    for is_dst,point in ((False,start),(True,end)):
        _,near=tree.query(point,k=k)
        idxs=active[np.atleast_1d(near)]
        pts=nodes[idxs]
        segs=shapely.linestrings(np.stack((np.broadcast_to(point,pts.shape),pts),axis=1))
        ok=shapely.covers(poly,segs)
        if np.any(ok):
            good_idxs=idxs[ok];good_pts=pts[ok]
            dists=np.hypot(good_pts[:,0]-point[0],good_pts[:,1]-point[1])
            if is_dst:
                for i,d in zip(good_idxs.tolist(),dists.tolist()):dst_edges[i]=d
            else:
                for i,d in zip(good_idxs.tolist(),dists.tolist()):src_edges.append((i,d))
    if not src_edges or not dst_edges:
        from .reconstruction_visibility import trace as fallback
        return fallback(poly,start,end,width,max_edges=visibility_budget)
    # Admissible Euclidean A* on the immutable medial graph (zero per-call graph copy).
    end_x,end_y=float(end[0]),float(end[1])
    h_nodes=np.hypot(nodes[:,0]-end_x,nodes[:,1]-end_y)
    queue=[];dist={src:0.};previous={}
    for i,d in src_edges:
        dist[i]=d;previous[i]=src
        heapq.heappush(queue,(d+float(h_nodes[i]),d,i))
    while queue:
        _,d,i=heapq.heappop(queue)
        if d!=dist.get(i):continue
        if i==dst:break
        to_dst=dst_edges.get(i)
        if to_dst is not None:
            v=d+to_dst
            if v<dist.get(dst,math.inf):
                dist[dst]=v;previous[dst]=i
                heapq.heappush(queue,(v,v,dst))
        for j,w in base[i]:
            v=d+w
            if v<dist.get(j,math.inf):
                dist[j]=v;previous[j]=i
                heapq.heappush(queue,(v+float(h_nodes[j]),v,j))
    if dst not in previous:
        from .reconstruction_visibility import trace as fallback
        return fallback(poly,start,end,width,max_edges=visibility_budget)
    order=[dst]
    while order[-1]!=src:order.append(previous[order[-1]])
    order.reverse()
    coords=np.empty((len(order),2),dtype=float)
    coords[0]=start;coords[-1]=end
    if len(order)>2:coords[1:-1]=nodes[order[1:-1]]
    line=shapely.LineString(coords)
    # Remove numerical teeth of the discretised medial axis, without crossing
    # holes or leaving source copper. A rejected simplification retains the graph.
    simple=line.simplify(max(width*.07,1e-4),preserve_topology=False)
    return simple if poly.covers(simple) else line


def project(route,points):
    return shapely.line_locate_point(route,shapely.points(np.asarray(points,float)))


def terminal_marks(route,geometry):
    """Arclengths where the actual trace crosses a terminal, not remote vertices."""
    crossing=route.intersection(geometry)
    points=shapely.get_coordinates(crossing)
    return project(route,points) if len(points) else np.empty(0)


def branch_sources(source,land,anchors,start,width,tolerance,guard):
    """Separate tree-like fixed branches, sharing one rigid moving trunk.

    A branch cut must isolate exactly its own fixed landing. Loops or inseparable
    terminals keep the existing whole-source warning path instead of inventing
    a nearest-centre partition or cutting through another terminal.
    """
    if not 1<len(anchors)<=8:return None
    distal=[];probes=[];positions=[];limits=[]
    for anchor in anchors:
        route=trace(source,start,anchor.representative_point().coords[0],width)
        if route is None:return None
        others=tuple([g for g in anchors if g is not anchor]+[land])
        probe=RoutePlan('',0,0,(),source,route,anchor,others,tolerance,guard)
        first=terminal_marks(route,land);last=terminal_marks(route,anchor)
        if not len(first) or not len(last):return None
        lo=float(np.max(first))+max(tolerance*16,.01)
        hi=float(np.min(last))-max(tolerance*16,.01)
        if hi<=lo:return None
        lower=lo;found=None
        for mark in np.linspace(lo,hi,32):
            found=probe.prefix(float(mark))
            if found is not None:
                upper=float(mark)
                for _ in range(7):
                    middle=(lower+upper)/2;candidate=probe.prefix(middle)
                    if candidate is None:lower=middle
                    else:upper=middle;found=candidate
                break
            lower=float(mark)
        if found is None:return None
        distal.append(found[0]);probes.append(probe);positions.append(upper);limits.append(hi)
    epsilon=max(tolerance*tolerance,source.area*1e-10)
    for _ in range(16):
        bad=set()
        for i,a in enumerate(distal):
            for j in range(i+1,len(distal)):
                if a.intersection(distal[j]).area>epsilon:bad.update((i,j))
        trunk=clean_overlay(source.difference(shapely.union_all(distal)),tolerance)
        if trunk.is_empty or land.difference(trunk).area>epsilon:return None
        result=[(clean_overlay(source.difference(shapely.union_all([other for j,other in enumerate(distal) if j!=i])),tolerance),trunk,anchor) for i,anchor in enumerate(anchors)]
        if trunk.geom_type!='Polygon' or any(g.geom_type!='Polygon' or not g.is_valid for g,_,_ in result):bad.update(range(len(distal)))
        if not bad:
            if shapely.union_all([g for g,_,_ in result]).symmetric_difference(source).area>epsilon:return None
            return [(clean_overlay(g,tolerance),clean_overlay(trunk,tolerance),anchor) for g,trunk,anchor in result]
        for i in sorted(bad):
            mark=min(limits[i],positions[i]+max(width,guard*2))
            if mark<=positions[i]+tolerance:return None
            found=probes[i].prefix(mark)
            if found is None:return None
            distal[i]=found[0];positions[i]=mark
    return None


@dataclass
class RoutePlan:
    layer:str
    index:int
    owner:int
    refs:tuple
    source:object
    route:object
    land:object
    anchors:tuple
    tolerance:float
    guard:float
    nominal_first:float=0.
    nominal_second:float=0.
    warning:str=''
    memo_budget:int=1024*1024
    cut_mode:str='auto'
    cache:dict=field(default_factory=dict,repr=False)

    def __post_init__(self):
        self.pose_memo=OrderedDict();self.memo_bytes=0
        self.xy=np.asarray(self.route.coords)
        self.lengths=np.linalg.norm(np.diff(self.xy,axis=0),axis=1)
        self.marks=np.r_[0,np.cumsum(self.lengths)]
        self.length=float(self.route.length)
        self.identity=hashlib.sha256(self.route.wkb).hexdigest()[:20]
        moving_marks=terminal_marks(self.route,self.land)
        self.land_end=float(moving_marks.max()) if len(moving_marks) else 0.
        fixed_marks=[terminal_marks(self.route,g) for g in self.anchors]
        self.fixed_start=min((float(v.min()) for v in fixed_marks if len(v)),default=self.length)
        self.fixed_start=max(0.,min(self.fixed_start,self.length))
        self.corners=[]
        for i in range(1,len(self.xy)-1):
            u=(self.xy[i]-self.xy[i-1])/self.lengths[i-1];v=(self.xy[i+1]-self.xy[i])/self.lengths[i]
            if float(u@v)<math.cos(math.radians(8)):
                radius=min(max(self.guard,float(shapely.Point(self.xy[i]).distance(self.source.boundary))*.65),.3*min(self.lengths[i-1],self.lengths[i]))
                self.corners.append((float(self.marks[i]),radius))

    def via_limits(self):
        """Cut limits tangent to the actual terminal vias, not the enclosing pad.

        `land_end`/`fixed_start` stop at the pad+annulus boundary. The user may
        move a boundary until it is tangent to the via itself; the annulus ring
        between that tangent and the pad edge belongs to the transition. The
        physical vias still stay entirely on their own rigid side, which
        `prefix` verifies against these same polygons.
        """
        tv=getattr(self,'terminal_vias',None)
        cached=getattr(self,'_via_limits_cache',None)
        if cached is not None and cached[0] is tv:return cached[1],cached[2]
        lo,hi=self.land_end,self.fixed_start
        if tv:
            moving=[]
            for g in (tv[0] or ()):
                if g is None or g.is_empty:continue
                marks=terminal_marks(self.route,g)
                if len(marks):moving.append(float(marks.max()))
            fixed=[]
            for g in (tv[1] or ()):
                if g is None or g.is_empty:continue
                marks=terminal_marks(self.route,g)
                if len(marks):fixed.append(float(marks.min()))
            if moving:lo=min(self.land_end,max(moving))
            if fixed:hi=max(self.fixed_start,min(fixed))
        if hi<lo:hi=lo
        self._via_limits_cache=(tv,lo,hi)
        return lo,hi

    def __getstate__(self):
        state=dict(self.__dict__);state['cache']={};state['pose_memo']=OrderedDict();state['memo_bytes']=0
        for name in ('_ring_cache','_land_cache','_anchor_cache','_source_meta','_side_meta','_via_limits_cache','_cached_side_coords'):state.pop(name,None)
        return state

    def _source_info(self):
        meta=getattr(self,'_source_meta',None)
        if meta is not None and meta[0] is self.source:return meta
        shapely.prepare(self.source)
        rings=[shapely.get_coordinates(r) for p in parts(self.source) for r in (p.exterior,*p.interiors)]
        if rings:
            starts=np.concatenate([r[:-1] for r in rings])
            ends=np.concatenate([r[1:] for r in rings])
        else:
            starts=ends=np.empty((0,2),float)
        meta=(self.source,self.source.bounds,float(self.source.area),starts,ends)
        self._source_meta=meta
        return meta

    def _land_info(self):
        info=getattr(self,'_land_cache',None)
        if info is not None and info[0] is self.land:return info[1],info[2]
        shapely.prepare(self.land)
        area=float(self.land.area);bounds=self.land.bounds
        self._land_cache=(self.land,area,bounds)
        return area,bounds

    def _anchor_info(self):
        info=getattr(self,'_anchor_cache',None)
        if info is not None and info[0] is self.anchors:return info[1]
        bounds=tuple(a.bounds for a in self.anchors)
        self._anchor_cache=(self.anchors,bounds)
        return bounds

    def _point_at(self,s):
        if s<=0.:return self.xy[0]+s*self.tangent(0.)
        if s>=self.length:return self.xy[-1]+(s-self.length)*self.tangent(self.length)
        i=min(len(self.lengths)-1,max(0,int(np.searchsorted(self.marks,s,side='right')-1)))
        length=self.lengths[i]
        if length<=1e-12:return self.xy[i]
        return self.xy[i]+((s-self.marks[i])/length)*(self.xy[i+1]-self.xy[i])

    @staticmethod
    def _bounds_overlap(a,b):
        return a[0]<=b[2] and a[2]>=b[0] and a[1]<=b[3] and a[3]>=b[1]

    @property
    def key(self):return self.layer,self.index,self.owner,self.refs

    def tangent(self,s):
        i=min(len(self.lengths)-1,max(0,int(np.searchsorted(self.marks,s,side='right')-1)))
        return (self.xy[i+1]-self.xy[i])/max(self.lengths[i],1e-12)

    @property
    def allows_pad_point(self):
        return getattr(self,'pad_modes',(True,False))[0]

    def pad_hit(self,cursor,which):
        if which!=0 or not self.allows_pad_point:return False
        if cursor is None:return True
        terminals=getattr(self,'terminal_vias',None)
        if terminals is None:return True
        values=terminals[which]
        if not values:return False
        origin=shapely.Point(self.route.coords[0 if which==0 else -1]);point=shapely.Point(cursor)
        # The hit area is the landing, not just the via plus corner guard.
        # Enclosure often exceeds guard+trigger, which made a legitimate pad
        # unreachable. Bind to this path's terminal, never another branch pad.
        nearest=min(g.distance(origin) for g in values)
        targets=[g for g in values if g.distance(origin)<=nearest+self.tolerance]
        other=[g for g in values if all(g is not t for t in targets)]
        if other and min(g.distance(point) for g in other)+self.tolerance<min(g.distance(point) for g in targets):return False
        landing=self.land if which==0 else shapely.union_all([a for a in self.anchors if any(a.intersects(g) for g in targets)])
        return not landing.is_empty and landing.buffer(self.tolerance*4).covers(point)

    def drag_projection(self,cursor,previous,previous_cursor,side=None):
        """Continuous local arclength projection; close return legs cannot steal it."""
        cursor=np.asarray(cursor,float);travel=float(np.linalg.norm(cursor-np.asarray(previous_cursor,float)))
        if travel<=self.tolerance*1e-6:return float(previous)
        reach=max(travel*3,self.guard*2,self.tolerance*32)
        left,right=self.cut_limits()
        lo=max(min(0.,left) if side in (None,0) else 0.,previous-reach)
        hi=min(max(self.length,right) if side in (None,1) else self.length,previous+reach)
        # Arclength marks are sorted. Only visit the local subpath, even
        # when the full conductor has thousands of vertices.
        first_i=max(0,int(self.marks.searchsorted(lo,'left'))-1)
        last_i=min(len(self.lengths),int(self.marks.searchsorted(hi,'right')))
        best=None
        if last_i-first_i>=6:
            idx=np.arange(first_i,last_i)
            idx=idx[self.lengths[idx]>1e-12]
            if len(idx):
                starts=self.xy[idx]
                unit=(self.xy[idx+1]-starts)/self.lengths[idx,None]
                station=np.clip(self.marks[idx]+np.einsum('ij,ij->i',cursor-starts,unit),
                                np.maximum(lo,self.marks[idx]),np.minimum(hi,self.marks[idx+1]))
                delta=cursor-(starts+(station-self.marks[idx])[:,None]*unit)
                dist=np.einsum('ij,ij->i',delta,delta)
                i=np.lexsort((abs(station-previous),dist))[0]
                s=float(station[i])
                best=((float(np.sqrt(dist[i])),abs(s-previous)),s)
        else:
            for i in range(first_i,last_i):
                length=self.lengths[i]
                if length<=1e-12:continue
                unit=(self.xy[i+1]-self.xy[i])/length
                s=max(lo,self.marks[i],min(hi,self.marks[i+1],self.marks[i]+(cursor-self.xy[i])@unit))
                projected=self.xy[i]+(s-self.marks[i])*unit
                score=(float(np.linalg.norm(cursor-projected)),abs(s-previous))
                if best is None or score<best[0]:best=(score,float(s))
        for endpoint,first,last in ((0.,lo,min(hi,0.)),(self.length,max(lo,self.length),hi)):
            if first>=last:continue
            unit=self.tangent(endpoint);origin=self._point_at(endpoint)
            s=float(np.clip(endpoint+(cursor-origin)@unit,first,last))
            score=(float(np.linalg.norm(cursor-self._point_at(s))),abs(s-previous))
            if best is None or score<best[0]:best=(score,s)
        return float(previous) if best is None else best[1]

    def via_geometry(self):
        via_groups=getattr(self,'terminal_vias',())
        return tuple(g for group in via_groups for g in group if not g.is_empty)

    def intersects_via(self, face):
        return any(shapely.relate_pattern(face,g,'T********') for g in self.via_geometry())

    def crosses_vias(self,side):
        return getattr(self,'via_crossing_overrides',(None,None))[side] is True

    def with_via_crossing(self,overrides):
        if overrides==getattr(self,'via_crossing_overrides',(None,None)):return self
        from copy import copy
        plan=copy(self);plan.via_crossing_overrides=overrides
        plan.cache={};plan.pose_memo=OrderedDict();plan.memo_bytes=0
        return plan

    def restricted_cut_limits(self):
        saved=self.cache.get('terminal_center_limits')
        if saved is None:
            saved=[0.,self.length]
            for side,group in enumerate(getattr(self,'terminal_vias',())):
                hits=[g for g in group if not g.is_empty and self.route.intersects(g)]
                if hits:
                    endpoint=shapely.Point(self.xy[-1 if side else 0])
                    via=min(hits,key=lambda g:g.centroid.distance(endpoint))
                    saved[side]=float(self.route.project(via.centroid))
            self.cache['terminal_center_limits']=saved
        return tuple(saved)

    def cut_limits(self):
        return tuple(self._terminal_tail(side) if self.crosses_vias(side) else bound
                     for side,bound in enumerate(self.restricted_cut_limits()))

    def _terminal_tail(self,side):
        key=('terminal_tail',side)
        if key not in self.cache:
            end=self.length if side else 0.
            origin=self._point_at(end)
            xmin,ymin,xmax,ymax=self.source.bounds
            reach=float(np.hypot(xmax-xmin,ymax-ymin))
            direction=self.tangent(end)*(1 if side else -1)
            ray=shapely.LineString([origin,origin+direction*reach])
            start=shapely.Point(origin)
            parts=shapely.get_parts(self.source.intersection(ray))
            length=max((g.length for g in parts if g.geom_type=='LineString' and g.distance(start)<=self.tolerance),default=0.)
            # A tangential cut can leave a cap smaller than the graph's
            # cleanup threshold. Keep a real landing beyond the via centre.
            inset=max(self.tolerance*16,min(length*.04,1.0),1.e-4)
            last=max(0.,length-inset)
            self.cache[key]=end+last if side else -last
        return self.cache[key]

    def extended_route(self):
        lo,hi=self.cut_limits()
        lo,hi=min(lo,0.),max(hi,self.length)
        key=('extended_route',lo,hi)
        if key not in self.cache:
            self.cache[key]=shapely.LineString([*([self._point_at(lo)] if lo<0 else []),
                                                *self.xy,*([self._point_at(hi)] if hi>self.length else [])]) if lo<0 or hi>self.length else self.route
        return self.cache[key],lo

    def stations(self,points):
        path,offset=self.extended_route()
        return project(path,points)+offset

    def snap(self,s,which,other,allow_pad=True,corner_snap=None):
        eps=max(self.tolerance*8,1e-4);cut_lo,cut_hi=self.cut_limits()
        lo=cut_lo if which==0 else other+eps
        hi=other-eps if which==0 else cut_hi
        if hi<lo:return lo
        requested=s
        s=float(np.clip(s,lo,hi))
        margin=getattr(self,'pad_trigger',0.)
        if which==0 and allow_pad and self.allows_pad_point and s<=self.land_end+eps:
            if -max(eps,margin)<=requested<=max(eps,margin):return 0.
        if which==0 and s==0.:s=min(eps*.01,hi)  # 0 is the saved round-handle sentinel.
        for corner,radius in self.corners:
            if corner_snap is not None:
                if corner_snap<=0:break
                segment=int(np.searchsorted(self.marks,corner))
                radius=min(corner_snap,.3*min(self.lengths[segment-1:segment+1]))
            if corner-radius<s<corner+radius:
                options=[x for x in (corner-radius,corner+radius) if lo<=x<=hi]
                if options:s=min(options,key=lambda x:abs(x-s))
                else:s=lo if which==0 else hi
        return s

    def section(self,s,angle=0.):
        s_key=round(float(s),8);a_key=round(float(angle),10)
        key=('section',s_key,a_key)
        if key in self.cache:return self.cache[key]
        point=self._point_at(float(s));normal=self.tangent(s);u=np.array([-normal[1],normal[0]])
        if angle:
            co,si=np.cos(angle),np.sin(angle);u=np.array([co*u[0]-si*u[1],si*u[0]+co*u[1]])
        _,bounds,_,starts,ends=self._source_info()
        result=None;exact=True;single_chord=False
        if len(starts):
            perp=np.array([-u[1],u[0]])
            p_dot=float(point@perp)
            d0=starts@perp-p_dot;d1=ends@perp-p_dot
            eps=max(self.tolerance*1e-4,1e-9)
            if not np.any((np.abs(d0)<=eps)|(np.abs(d1)<=eps)):
                cross=np.flatnonzero((d0<0)!=(d1<0))
                if not len(cross):
                    exact=False;result=None
                elif (len(cross)&1)==0:
                    alpha=d0[cross]/(d0[cross]-d1[cross])
                    hits=starts[cross]+alpha[:,None]*(ends[cross]-starts[cross])
                    ts=np.sort((hits-point)@u)
                    best=None
                    for lo,hi in zip(ts[0::2],ts[1::2]):
                        if hi-lo<=self.tolerance:continue
                        dist=0. if lo<=0.<=hi else (lo if lo>0. else -hi)
                        if best is None or dist<best[0]:best=(dist,float(lo),float(hi))
                    exact=False
                    single_chord=(len(cross)==2 and best is not None)
                    result=shapely.LineString([point+best[1]*u,point+best[2]*u]) if best is not None else None
        if exact:
            size=np.hypot(bounds[2]-bounds[0],bounds[3]-bounds[1])+1
            chord=shapely.intersection(self.source,shapely.LineString([point-u*size,point+u*size]))
            lines=[q for q in shapely.get_parts(chord) if q.geom_type=='LineString' and q.length>self.tolerance]
            result=min(lines,key=lambda g:float(g.distance(shapely.Point(point)))) if lines else None
        if len(self.cache)>8192:
            for old_key in list(self.cache)[:2048]:del self.cache[old_key]
        self.cache[key]=result
        if single_chord:self.cache[('section-single',s_key,a_key)]=True
        return result

    def _side_coords(self):
        saved=getattr(self,'_cached_side_coords',None)
        if saved is not None and saved[0] is self.land:
            return saved[1],saved[2],saved[3]
        land_coords=shapely.get_coordinates(self.land) if not self.land.is_empty else np.empty((0,2),float)
        land_in_source=bool(not self.land.is_empty and self.source.covers(self.land))
        anchor_entries=[]
        for a in self.anchors:
            if not a.is_empty:
                anchor_entries.append((shapely.get_coordinates(a),float(a.area)))
        self._cached_side_coords=(self.land,land_coords,tuple(anchor_entries),land_in_source)
        return land_coords,self._cached_side_coords[2],land_in_source

    def prefix(self,s,angle=0.,*,tight=None):
        """Connected source portion on the moving-terminal side of a local cut."""
        if tight is None:tight=getattr(self,'cut_mode','auto')=='manual'
        s_key=round(float(s),8);a_key=round(float(angle),10)
        key=('prefix',s_key,a_key,bool(tight))
        if key in self.cache:return self.cache[key]
        face=self.section(s,angle)
        if face is None:return None
        xy=shapely.get_coordinates(face);v=xy[-1]-xy[0];v/=max(np.linalg.norm(v),1e-12)
        single=bool(self.cache.get(('section-single',s_key,a_key)))
        fast_side=0;same_side_reject=0
        if (not tight and single and self.source.geom_type=='Polygon'
                and getattr(self,'cluster_fixed',None) is None and getattr(self,'cluster_moving',None) is None):
            n=np.array([-v[1],v[0]]);p0=xy[0]
            land_coords,anchor_entries,land_in_source=self._side_coords()
            if land_in_source and len(land_coords):
                land_area,_=self._land_info()
                eps=max(self.tolerance**2,land_area*1e-7)
                if land_area>eps:
                    d_land=(land_coords-p0)@n
                    tol_side=max(self.tolerance*2.,1e-6)
                    land_pos=float(d_land.min())>=tol_side
                    land_neg=float(d_land.max())<=-tol_side
                    if land_pos or land_neg:
                        all_opposite=True
                        for ac,a_area in anchor_entries:
                            if a_area<=eps:continue
                            da=(ac-p0)@n
                            if land_pos:
                                if float(da.min())>=tol_side:
                                    same_side_reject=1;all_opposite=False;break
                                if float(da.max())>-tol_side:all_opposite=False
                            else:
                                if float(da.max())<=-tol_side:
                                    same_side_reject=-1;all_opposite=False;break
                                if float(da.min())<tol_side:all_opposite=False
                        if all_opposite:
                            fast_side=1 if land_pos else -1
        try:
            if single:
                _,bounds,_,src_starts,src_ends=self._source_info()
                n=np.array([-v[1],v[0]])
                split_eps=max(self.tolerance*1e-4,1e-9)
                fast_halves=_fast_single_split(
                    self.source,xy[0],n,split_eps,
                    starts=src_starts if self.source.geom_type=='Polygon' and not self.source.interiors else None,
                    ends=src_ends if self.source.geom_type=='Polygon' and not self.source.interiors else None,
                    endpoints=xy,
                )
                prefix_fast_key=('prefix-fast',round(float(s),8),round(float(angle),10),bool(tight))
                if fast_halves is not None:
                    if same_side_reject:
                        if len(self.cache)>4096:
                            for old_key in list(self.cache)[:1024]:del self.cache[old_key]
                        self.cache[key]=None;return None
                    self.cache[prefix_fast_key]=True
                    p1=[fast_halves[0]];p2=[fast_halves[1]]
                else:
                    self.cache[prefix_fast_key]=False
                    pad=float(np.hypot(bounds[2]-bounds[0],bounds[3]-bounds[1]))+max(self.tolerance*64,10.)
                    a0=xy[0]-v*pad;a1=xy[-1]+v*pad
                    h1=shapely.Polygon([a0,a1,a1+n*pad,a0+n*pad])
                    h2=shapely.Polygon([a0,a1,a1-n*pad,a0-n*pad])
                    if same_side_reject==1:
                        p1=parts(shapely.intersection(self.source,h1))
                        if len(p1)==1:
                            if len(self.cache)>4096:
                                for old_key in list(self.cache)[:1024]:del self.cache[old_key]
                            self.cache[key]=None;return None
                        p2=parts(shapely.intersection(self.source,h2))
                    elif same_side_reject==-1:
                        p2=parts(shapely.intersection(self.source,h2))
                        if len(p2)==1:
                            if len(self.cache)>4096:
                                for old_key in list(self.cache)[:1024]:del self.cache[old_key]
                            self.cache[key]=None;return None
                        p1=parts(shapely.intersection(self.source,h1))
                    else:
                        p1=parts(shapely.intersection(self.source,h1))
                        p2=parts(shapely.intersection(self.source,h2))
                if fast_side==1 and len(p1)==1 and len(p2)>=1:
                    result=(p1[0],face,p2[0] if len(p2)==1 else shapely.union_all(p2))
                    if len(self.cache)>4096:
                        for old_key in list(self.cache)[:1024]:del self.cache[old_key]
                    self.cache[key]=result;return result
                if fast_side==-1 and len(p2)==1 and len(p1)>=1:
                    result=(p2[0],face,p1[0] if len(p1)==1 else shapely.union_all(p1))
                    if len(self.cache)>4096:
                        for old_key in list(self.cache)[:1024]:del self.cache[old_key]
                    self.cache[key]=result;return result
                pieces=[*p1,*p2]
            else:
                blade=shapely.LineString([xy[0]-v*self.tolerance*16,xy[-1]+v*self.tolerance*16])
                pieces=parts(split(self.source,blade))
        except (ValueError,shapely.errors.GEOSException):return None
        if tight:candidates=self._upstream(pieces,s)
        else:
            land_area,land_bounds=self._land_info();anchor_bounds=self._anchor_info()
            eps=max(self.tolerance**2,land_area*1e-7)
            candidates=[g for g in pieces if self._bounds_overlap(g.bounds,land_bounds)
                        and (g.covers(self.land) or g.intersection(self.land).area>=land_area-eps)
                        and all(not self._bounds_overlap(g.bounds,ab) or not g.intersects(anchor)
                                or g.intersection(anchor).area<=eps for anchor,ab in zip(self.anchors,anchor_bounds))]
            extra_fixed=getattr(self,'cluster_fixed',None)
            if candidates and extra_fixed is not None and not extra_fixed.is_empty:
                feps=max(self.tolerance**2,1e-8)
                candidates=[g for g in candidates if g.intersection(extra_fixed).area<=feps]
            extra_moving=getattr(self,'cluster_moving',None)
            if candidates and extra_moving is not None and not extra_moving.is_empty:
                meps=max(self.tolerance**2,1e-8)
                candidates=[g for g in candidates if extra_moving.difference(g).area<=meps]
        if len(pieces)<2 or len(candidates)!=1:result=None
        else:
            rest=[g for g in pieces if g is not candidates[0]]
            result=candidates[0],face,(rest[0] if len(rest)==1 else shapely.union_all(rest))
        if len(self.cache)>4096:
            for old_key in list(self.cache)[:1024]:del self.cache[old_key]
        self.cache[key]=result
        return result

    def _upstream(self,pieces,station):
        probe=0. if station>0. else (station+self.cut_limits()[0])/2
        if probe==station:return []
        point=shapely.Point(self._point_at(probe))
        return [g for g in pieces if g.covers(point)]

    def fixed_side(self,s):
        # Convert legacy saved whole-fixed paths to the last real line cut.
        return min(float(s),self.cut_limits()[1])

    def moving_line_partition(self,b,angles=(0.,0.),*,tight=None):
        """Find the first usable straight moving-side section beyond the pad."""
        if tight is None:tight=getattr(self,'cut_mode','auto')=='manual'
        b=self.fixed_side(b)
        angles=tuple(map(float,angles))
        mkey=('moving-line',round(b,8),angles,bool(tight))
        if mkey in self.cache:
            cached=self.cache[mkey]
            return None if cached is None else dict(cached)
        step=max(self.tolerance*8,1e-4)
        lo=(max(0.,self.via_limits()[0]) if tight else self.land_end)+step
        hi=b-step
        if hi<lo or self.prefix(b,angles[1],tight=tight) is None:
            self.cache[mkey]=None;return None
        part=self.partition(lo,b,angles,tight=tight)
        if part is not None:
            self.cache[mkey]=dict(part);return part
        # Include bend limits so a usable neck is not skipped by uniform probes.
        ends=[corner+guard for corner,guard in self.corners if lo<corner+guard<hi]
        stations=sorted(set([*np.linspace(lo,hi,17)[1:],*ends]))
        previous=lo
        for pos in stations:
            cancel_check()
            part=self.partition(pos,b,angles)
            if part is None:
                previous=pos
                continue
            while pos-previous>step:
                mid=(previous+pos)/2
                candidate=self.partition(mid,b,angles)
                if candidate is None:previous=mid
                else:pos=mid;part=candidate
            self.cache[mkey]=dict(part);return part
        self.cache[mkey]=None
        return None

    def _loop_partition(self,a,b,angles):
        """Split a hole-bounded loop arm simultaneously by both near and far blades."""
        if a==0. or not any(g.interiors for g in parts(self.source)):return None
        near=self.section(a,angles[0]);far=self.section(b,angles[1])
        if near is None or far is None or near.geom_type!='LineString' or far.geom_type!='LineString':return None
        if blade_contact(near,far,self.tolerance)[0]:return None
        def _blade(face):
            xy=np.asarray(face.coords);v=xy[-1]-xy[0];v/=max(np.linalg.norm(v),1e-12)
            return shapely.LineString([xy[0]-v*self.tolerance*16,xy[-1]+v*self.tolerance*16])
        pieces=split_blades(self.source,(_blade(near),_blade(far)),self.tolerance)
        if len(pieces)<2:return None
        from shapely.ops import substring
        path,offset=self.extended_route()
        eps_s=min(self.tolerance*8,(b-a)*.05)
        seg=substring(path,a+eps_s-offset,b-eps_s-offset) if b-a>self.tolerance else shapely.Point(self._point_at((a+b)/2))
        mid=shapely.Point(self._point_at((a+b)/2))
        active=[g for g in pieces if g.covers(mid) or (seg.geom_type=='LineString' and g.intersection(seg).length>self.tolerance*4)]
        if len(active)!=1:return None
        a_shape=active[0]
        if (a_shape.boundary.intersection(near.buffer(self.tolerance*4)).length<=self.tolerance*4 or
            a_shape.boundary.intersection(far.buffer(self.tolerance*4)).length<=self.tolerance*4):
            return None
        rest=[g for g in pieces if g is not a_shape]
        loop_cut=True
        if len(rest)>=2:
            movable=self._upstream(rest,a)
            if len(movable)==1:
                c=movable[0];b_shape=shapely.union_all([g for g in rest if g is not c]);loop_cut=False
            else:
                c=EMPTY;b_shape=shapely.union_all(rest)
        else:
            c=EMPTY;b_shape=rest[0]
        return a_shape,b_shape,c,near,far,loop_cut

    def partition(self,a,b,angles=(0.,0.),*,tight=None):
        """Return disjoint A/B/C and their real shared boundaries, or no partition."""
        if tight is None:tight=getattr(self,'cut_mode','auto')=='manual' or bool(getattr(self,'tight_auto',False))
        b=self.fixed_side(b)
        if a>=b or (a!=0. and a<self.cut_limits()[0]-self.tolerance*1e-6):return None
        if a==0 and not self.allows_pad_point:return self.moving_line_partition(b,angles,tight=tight)
        angles=tuple(map(float,angles))
        key=('partition',float(a),b,angles,bool(tight))
        cached=self.cache.get(key,_PARTITION_MISS)
        if cached is not _PARTITION_MISS:
            return None if cached is None else dict(cached)
        def _cache_none():
            if len(self.cache)>4096:
                for old_key in list(self.cache)[:1024]:del self.cache[old_key]
            self.cache[key]=None
            return None
        hinge=None
        if a!=0. and (angles!=(0.,0.) or (len(self.marks)>2 and abs(float(self.tangent(a)@self.tangent(b)))<1.-1.e-10)):
            crossing,hinge=blade_contact(self.section(a,angles[0]),self.section(b,angles[1]),self.tolerance)
            if crossing:return _cache_none()
        loop_cut=False
        fast_clean=False
        outer=self.prefix(b,angles[1],tight=tight)
        if outer is None:
            loop=self._loop_partition(a,b,angles) if tight else None
            if loop is None:return _cache_none()
            a_shape,b_shape,c,near,far,loop_cut=loop
        else:
            moving_plus,far,b_shape=outer
            if a==0.:
                c=EMPTY;near=shapely.Point(self.route.coords[0]);a_shape=moving_plus
            else:
                near=self.section(a,angles[0])
                if near is None:return _cache_none()
                xy=shapely.get_coordinates(near);v=xy[-1]-xy[0];v/=max(np.linalg.norm(v),1e-12)
                a_key=round(float(a),8);ang0_key=round(float(angles[0]),10)
                single_near=bool(self.cache.get(('section-single',a_key,ang0_key)))
                movable=None;pieces=None
                try:
                    if single_near:
                        n=np.array([-v[1],v[0]])
                        split_eps=max(self.tolerance*1e-4,1e-9)
                        fast_halves=_fast_single_split(moving_plus,xy[0],n,split_eps,endpoints=xy)
                        if fast_halves is not None:
                            p1=[fast_halves[0]];p2=[fast_halves[1]]
                            fast_clean=bool(self.cache.get(('prefix-fast',round(float(b),8),round(float(angles[1]),10),bool(tight)))
                                            and self.source.geom_type=='Polygon' and not self.source.interiors)
                        else:
                            _,bounds,_,_,_=self._source_info()
                            pad=float(np.hypot(bounds[2]-bounds[0],bounds[3]-bounds[1]))+max(self.tolerance*64,10.)
                            a0=xy[0]-v*pad;a1=xy[-1]+v*pad
                            h1=shapely.Polygon([a0,a1,a1+n*pad,a0+n*pad])
                            h2=shapely.Polygon([a0,a1,a1-n*pad,a0-n*pad])
                            p1=parts(shapely.intersection(moving_plus,h1))
                            p2=parts(shapely.intersection(moving_plus,h2))
                        pieces=[*p1,*p2]
                        if (not tight and moving_plus.geom_type=='Polygon'
                                and getattr(self,'cluster_moving',None) is None):
                            land_coords,_,land_in_source=self._side_coords()
                            if land_in_source and len(land_coords):
                                d_land=(land_coords-xy[0])@n
                                tol_side=max(self.tolerance*2.,1e-6)
                                if float(d_land.min())>=tol_side and len(p1)==1 and len(p2)>=1:
                                    movable=p1
                                elif float(d_land.max())<=-tol_side and len(p2)==1 and len(p1)>=1:
                                    movable=p2
                    else:
                        blade=shapely.LineString([xy[0]-v*self.tolerance*16,xy[-1]+v*self.tolerance*16])
                        pieces=parts(split(moving_plus,blade))
                except (ValueError,shapely.errors.GEOSException):return _cache_none()
                if movable is None:
                    if tight:
                        movable=self._upstream(pieces,a)
                    else:
                        land_area,land_bounds=self._land_info()
                        eps=max(self.tolerance**2,land_area*1.e-7)
                        extra=getattr(self,'cluster_moving',None)
                        movable=[g for g in pieces if self._bounds_overlap(g.bounds,land_bounds)
                                 and (g.covers(self.land) or g.intersection(self.land).area>=land_area-eps)
                                 and (extra is None or extra.difference(g).area<=max(self.tolerance**2,1.e-8))]
                if len(movable)!=1 or len(pieces)<2:
                    loop=self._loop_partition(a,b,angles) if tight else None
                    if loop is None:return _cache_none()
                    a_shape,b_shape,c,near,far,loop_cut=loop
                else:
                    c=movable[0]
                    rest=[g for g in pieces if g is not c]
                    a_shape=rest[0] if len(rest)==1 else shapely.union_all(rest)
        if a_shape.is_empty:return _cache_none()
        _,_,source_area,_,_=self._source_info()
        area_eps=max(self.tolerance**2,source_area*1e-8)
        diff=abs((a_shape.area+b_shape.area+c.area)-source_area)
        if diff>area_eps:return _cache_none()
        if diff>area_eps*.1 or (not fast_clean and not (a_shape.is_valid and b_shape.is_valid and (c.is_empty or c.is_valid))):
            union=shapely.union_all([a_shape,b_shape,c])
            if union.symmetric_difference(self.source).area>area_eps:return _cache_none()
            fast_clean=False
        if not fast_clean:
            a_shape,b_shape,c=(clean_overlay(g,self.tolerance) for g in (a_shape,b_shape,c))
        result={'A':a_shape,'B':b_shape,'C':c,'near':near,'far':far,'a':a,'b':b,'angles':angles}
        if hinge is not None:
            eps=max(self.tolerance*.011,1e-8)
            for name in ('A','B','C','near','far'):
                result[name]=shapely.snap(result[name],hinge,eps)
            if not all(g.is_valid for g in (result['A'],result['B'],result['C'])):return _cache_none()
            result['hinge']=hinge
        if loop_cut:result['loop_cut']=True
        if len(self.cache)>4096:
            for old_key in list(self.cache)[:1024]:del self.cache[old_key]
        self.cache[key]=dict(result)
        return result

    def pad_handle(self,side):
        """UI-only branchward point; electrical endpoint and export stay exact."""
        origin=np.asarray(self.route.coords[0 if side==0 else -1],float)
        cut_lo,cut_hi=self.via_limits()
        position=min(self.length,max(cut_lo+self.guard,self.length*.25)) if side==0 else max(0.,min(cut_hi-self.guard,self.length*.75))
        toward=np.asarray(self.route.interpolate(position).coords[0])-origin
        pad=self.land if side==0 else min(self.anchors,key=lambda g:g.distance(shapely.Point(origin)),default=self.source)
        radius=float(shapely.Point(origin).distance(pad.boundary))
        length=np.linalg.norm(toward)
        if length<self.tolerance:return shapely.Point(origin)
        return shapely.Point(origin+toward/length*min(radius*.45,length*.2,20.))

    def _section_width(self,s):
        s_key=round(float(s),8)
        wkey=('section-w',s_key)
        if wkey in self.cache:
            return self.cache[wkey]
        key=('section',s_key,0.0)
        if key in self.cache:
            g=self.cache[key]
            w=None if g is None else g.length
            self.cache[wkey]=w
            return w
        point=self._point_at(float(s));normal=self.tangent(s);u=np.array([-normal[1],normal[0]])
        _,_,_,starts,ends=self._source_info()
        if len(starts):
            perp=np.array([-u[1],u[0]])
            p_dot=float(point@perp)
            d0=starts@perp-p_dot;d1=ends@perp-p_dot
            eps=max(self.tolerance*1e-4,1e-9)
            if not np.any((np.abs(d0)<=eps)|(np.abs(d1)<=eps)):
                cross=np.flatnonzero((d0<0)!=(d1<0))
                if not len(cross):
                    self.cache[wkey]=None;return None
                if (len(cross)&1)==0:
                    alpha=d0[cross]/(d0[cross]-d1[cross])
                    hits=starts[cross]+alpha[:,None]*(ends[cross]-starts[cross])
                    ts=np.sort((hits-point)@u)
                    best=None
                    for lo,hi in zip(ts[0::2],ts[1::2]):
                        if hi-lo<=self.tolerance:continue
                        dist=0. if lo<=0.<=hi else (lo if lo>0. else -hi)
                        if best is None or dist<best[0]:best=(dist,float(hi-lo))
                    w=None if best is None else best[1]
                    self.cache[wkey]=w
                    return w
        g=self.section(float(s))
        w=None if g is None else g.length
        self.cache[wkey]=w
        return w

    def width_variation(self,a,b):
        key=('width-profile',float(a),float(b))
        if key in self.cache:return self.cache[key]
        ts=np.linspace(a,b,9)
        seg_a=min(len(self.lengths)-1,max(0,int(np.searchsorted(self.marks,float(a),side='right')-1)))
        seg_b=min(len(self.lengths)-1,max(0,int(np.searchsorted(self.marks,float(b),side='right')-1)))
        widths=[]
        if seg_a==seg_b and float(a)>=0. and float(b)<=self.length:
            _,_,_,starts,ends=self._source_info()
            if len(starts):
                normal=self.tangent(float(a));u=np.array([-normal[1],normal[0]]);perp=np.array([-u[1],u[0]])
                s0=starts@perp;s1=ends@perp
                eps=max(self.tolerance*1e-4,1e-9)
                for t in ts:
                    t_f=float(t);s_key=round(t_f,8);wkey=('section-w',s_key)
                    if wkey in self.cache:
                        w=self.cache[wkey]
                    else:
                        point=self._point_at(t_f);p_dot=float(point@perp)
                        d0=s0-p_dot;d1=s1-p_dot
                        if not np.any((np.abs(d0)<=eps)|(np.abs(d1)<=eps)):
                            cross=np.flatnonzero((d0<0)!=(d1<0))
                            if not len(cross):w=None
                            elif (len(cross)&1)==0:
                                alpha=d0[cross]/(d0[cross]-d1[cross])
                                hits=starts[cross]+alpha[:,None]*(ends[cross]-starts[cross])
                                hs=np.sort((hits-point)@u);best=None
                                for lo,hi in zip(hs[0::2],hs[1::2]):
                                    if hi-lo<=self.tolerance:continue
                                    dist=0. if lo<=0.<=hi else (lo if lo>0. else -hi)
                                    if best is None or dist<best[0]:best=(dist,float(hi-lo))
                                w=None if best is None else best[1]
                            else:w=self._section_width(t_f)
                        else:w=self._section_width(t_f)
                        self.cache[wkey]=w
                    if w is None:
                        self.cache[key]=float('inf');return float('inf')
                    widths.append(w)
        if not widths:
            for t in ts:
                w=self._section_width(float(t))
                if w is None:
                    self.cache[key]=float('inf');return float('inf')
                widths.append(w)
        lo_w=min(widths)
        value=(max(widths)-lo_w)/max(lo_w,self.tolerance)
        self.cache[key]=value;return value

    def node_stations(self,angle=0.,*,min_turn_deg=5.):
        """Sorted route stations of non-collinear source polygon vertices and centerline corners."""
        key=('node-stations',round(float(angle),6),round(float(min_turn_deg),2))
        cached=self.cache.get(key)
        if cached is not None:return cached
        stations=[float(c[0]) for c in self.corners]
        lo,hi=self.via_limits()
        eps=max(self.tolerance*8,1e-3)
        vias=self.via_geometry() if hasattr(self,'via_geometry') else ()
        landing=shapely.union_all([*vias,self.land,*(g for g in self.anchors if any(g.intersects(v) for v in vias))]) if vias else self.land
        rings=[]
        for part in parts(self.source):
            rings.append(np.asarray(part.exterior.coords)[:-1])
            for hole in part.interiors:rings.append(np.asarray(hole.coords)[:-1])
        corner_vertices=[]
        cos_limit=math.cos(math.radians(min_turn_deg))
        for ring in rings:
            if len(ring)<3:continue
            prev_v=ring-np.roll(ring,1,axis=0)
            next_v=np.roll(ring,-1,axis=0)-ring
            n1=np.linalg.norm(prev_v,axis=1);n2=np.linalg.norm(next_v,axis=1)
            valid=(n1>self.tolerance)&(n2>self.tolerance)
            if not np.any(valid):continue
            cos_a=np.sum(prev_v[valid]*next_v[valid],axis=1)/(n1[valid]*n2[valid])
            # Keep genuine turning vertices, ignore collinear/arc-tessellation points.
            turning=np.clip(cos_a,-1.,1.)<cos_limit
            if np.any(turning):corner_vertices.append(ring[valid][turning])
        if corner_vertices:
            verts=np.vstack(corner_vertices)
            if landing is not None and not landing.is_empty:
                verts=verts[~shapely.intersects_xy(landing,verts[:,0],verts[:,1])]
            if len(verts):
                proj=self.stations(verts)
                in_range=(proj>lo+eps)&(proj<hi-eps)
                for s,v in zip(proj[in_range],verts[in_range]):
                    cut=self.section(float(s),angle)
                    if cut is None:continue
                    ends=np.asarray(cut.coords)[[0,-1]]
                    if min(np.linalg.norm(ends-v,axis=1))<=max(self.tolerance*8,0.05):
                        stations.append(float(s))
        stations.sort()
        dedup=[]
        for s in stations:
            if not dedup or s-dedup[-1]>eps:dedup.append(s)
        out=np.asarray(dedup,float)
        self.cache[key]=out
        return out

    def interior_corner_count(self,a,b,*,min_turn_deg=15.):
        nodes=self.node_stations(min_turn_deg=min_turn_deg)
        if not len(nodes):return 0
        eps=max(self.tolerance*16,1e-2)
        return int(np.count_nonzero((nodes>a+eps)&(nodes<b-eps)))

    def choose(self,max_travel,*,cross_corner=True):
        """Longest straight candidate; strongly prefers corner-free straight edges.

        This is a bounded engineering search, not a global routing optimum.
        The same full-input displacement bound is used in every pose.
        """
        self.cut_mode='auto'
        preferred=getattr(self,'preferred_land',None)
        if preferred is not None and preferred.difference(self.land).area>self.tolerance**2:
            original_land=self.land;original_end=self.land_end
            def _drop_land_cache():
                for k in [k for k in self.cache if isinstance(k,tuple) and k[0] in ('prefix','partition','moving-line','loop-partition')]:
                    del self.cache[k]
            self.land=preferred
            marks=terminal_marks(self.route,preferred);self.land_end=float(marks.max()) if len(marks) else original_end
            self.preferred_land=None;_drop_land_cache()
            try:chosen=self.choose(max_travel,cross_corner=cross_corner)
            finally:
                self.land=original_land;self.land_end=original_end;_drop_land_cache();self.preferred_land=preferred
            if chosen is not None:return chosen
        eps=max(self.tolerance*16,.01)
        auto_end=min(self.fixed_start,getattr(self,'default_fixed_start',self.fixed_start))
        nodes=self.node_stations(min_turn_deg=5. if not cross_corner else 15.)
        node_breaks=[(self.land_end+eps,0.),*((float(s),0.) for s in nodes if self.land_end+eps<s<auto_end-eps),(auto_end-eps,0.)]
        corner_breaks=[(self.land_end+eps,0.),*(c for c in self.corners if self.land_end+eps<c[0]<auto_end-eps),(auto_end-eps,0.)]
        break_sets=(node_breaks,) if not cross_corner else (node_breaks,corner_breaks)
        candidates=[];seen_intervals=set();seen_spans=set()
        for breaks in break_sets:
            for (left,g0),(right,g1) in zip(breaks,breaks[1:]):
                lo=max(self.land_end+eps,left+g0);hi=min(auto_end-eps,right-g1)
                if hi<=lo:continue
                span_key=(round(float(lo),6),round(float(hi),6))
                if span_key in seen_spans:continue
                seen_spans.add(span_key)
                # Width changes at pads may occupy the beginning/end of a segment.
                # Search inward only until a genuine separating section is found.
                for a in np.linspace(lo,min(hi,lo+max(2*self.guard,(hi-lo)*.15)),5):
                    if self.prefix(a,tight=False) is not None:break
                else:continue
                for b in np.linspace(hi,max(a,hi-max(2*self.guard,(hi-a)*.15)),5):
                    part=self.partition(float(a),float(b),tight=False)
                    if part is not None:break
                else:continue
                key_ab=(round(float(a),6),round(float(b),6))
                if key_ab not in seen_intervals:
                    seen_intervals.add(key_ab)
                    candidates.append((float(b-a),float(a),float(b),part))
        if not candidates and cross_corner:
            # Bent or branched path: a topology-checked full-length interval.
            for b in np.linspace(auto_end-eps,self.land_end+eps,24):
                part=self.partition(0.,float(b),tight=False)
                if part is not None:
                    candidates.append((part['b']-part['a'],part['a'],part['b'],part));break
        self.tight_auto=False
        if not candidates:
            for fraction in (.1,.2,.3,.4):
                a,b=self.length*fraction,self.length*(1.-fraction)
                if not cross_corner and self.interior_corner_count(a,b)>0:continue
                part=self.partition(a,b,tight=True)
                if part is not None:
                    self.tight_auto=True
                    candidates.append((b-a,a,b,part));break
        if not candidates and not cross_corner:
            # Last resort if a trace has no node-free span at all.
            for b in np.linspace(auto_end-eps,self.land_end+eps,24):
                part=self.partition(0.,float(b),tight=False)
                if part is not None:
                    candidates.append((part['b']-part['a'],part['a'],part['b'],part));break
        if not candidates:return None
        # A long straight centreline may begin inside a wide junction/pad.
        # Search its interior for a constant-width run instead of ranking the
        # whole segment (which can hide a perfectly usable uniform section).
        uniform=[];best_uniform=0.
        for length,a,b,_ in sorted(candidates,key=lambda q:-q[0]):
            if length<=best_uniform:continue
            if self.width_variation(a,b)<=.05:
                best_uniform=max(best_uniform,length);continue
            stations=np.linspace(a,b,25)
            widths=[self.section(float(t)) for t in stations]
            widths=[g.length if g is not None else float('nan') for g in widths]
            best=None
            for left in range(len(stations)-1):
                if stations[-1]-stations[left]<=best_uniform:break
                for right in range(left+1,len(stations)):
                    w=widths[left:right+1]
                    if not np.isfinite(w).all() or min(w)<=self.tolerance or max(w)>min(w)*1.05:break
                    if best is None or stations[right]-stations[left]>stations[best[1]]-stations[best[0]]:best=(left,right)
            if best and stations[best[1]]-stations[best[0]]>best_uniform:
                lo,hi=map(float,stations[list(best)])
                if not cross_corner and self.interior_corner_count(lo,hi)>0:continue
                part=self.partition(lo,hi,tight=False)
                if part is not None:
                    uniform.append((hi-lo,lo,hi,part))
                    best_uniform=max(best_uniform,hi-lo)
        candidates.extend(uniform)
        def rank(q):
            corners=self.interior_corner_count(q[1],q[2])
            variation=self.width_variation(q[1],q[2])
            straight=(corners==0 and variation<=.05)
            return (not straight,corners>0,corners,variation>.05,variation if variation>.05 else 0.,-q[0])
        candidates.sort(key=rank)
        self.candidate_intervals=tuple((q[1],q[2]) for q in candidates)
        # Sufficient bound on smoothstep shear; strongly prefer corner-free straight edges.
        safe=[q for q in candidates if q[0]>2.5*max_travel]
        safe_straight=[q for q in safe if self.interior_corner_count(q[1],q[2])==0 and self.width_variation(q[1],q[2])<=.05]
        enough=[q for q in candidates if q[0]>=max_travel]
        enough_straight=[q for q in enough if self.interior_corner_count(q[1],q[2])==0 and self.width_variation(q[1],q[2])<=.05]
        pool=safe_straight or safe or enough_straight or enough or candidates
        best=min(pool,key=rank)
        self.nominal_first,self.nominal_second=best[1:3]
        if not safe:self.warning='动区长度小于全输入位移的保守过渡余量；需检查当前重构'
        return best[3]

    def edit(self,a,b,which,position,allow_pad=True,corner_snap=None,angles_at=None,accept=None):
        target=self.snap(position,which,b if which==0 else a,allow_pad,corner_snap)
        start=a if which==0 else b
        def attempt(value):
            lo,hi=(a,value) if which else (value,b)
            part=self.partition(lo,hi,angles_at(lo,hi) if angles_at is not None else (0.,0.),tight=True)
            if part is not None and (lo<0 or hi>self.length):
                from .zone_limits import attached_faces
                if not attached_faces(part,self.tolerance):return None
            return part if part is not None and (accept is None or accept(part)) else None
        part=attempt(target)
        if part is not None:return part,abs(target-position)>max(self.tolerance*8,.01)
        if angles_at is None and accept is None:
            for value in np.linspace(target,start,25)[1:]:
                part=attempt(self.snap(float(value),which,b if which==0 else a,allow_pad,corner_snap))
                if part is not None:return part,True
        good=attempt(start)
        if good is None or (angles_at is None and accept is None):return good,True
        if good.get('hinge') is not None and angles_at is not None:
            lo,hi=(a,target) if which else (target,b)
            angles=angles_at(lo,hi)
            if blade_contact(self.section(lo,angles[0]),self.section(hi,angles[1]),self.tolerance)[0]:
                return good,True
        lo,hi=0.,1.
        for _ in range(24):
            middle=(lo+hi)/2.
            candidate=attempt(start+(target-start)*middle)
            if candidate is None:hi=middle
            else:lo=middle;good=candidate
            if abs(target-start)*(hi-lo)<self.tolerance*(.1 if accept is not None else .001):break
        return good,True


    def edit_pose(self,a,b,which,position,center,state,style,cursor=None,corner_snap=None,angles_at=None,accept=None,placements=None):
        """Independent source handle, with a physical-order stop in line mode."""
        part,clamped=self.edit(a,b,which,position,self.pad_hit(cursor,which),corner_snap,angles_at,accept)
        if part is None or style!='linear' or 'hinge' in part:return part,clamped
        from .connection_curves import linear_gap,placed_linear_gap
        def clearance(candidate):
            if placements is not None:return placed_linear_gap(candidate,self,placements)
            return linear_gap(candidate,self,center,state)
        minimum=self.tolerance*16
        if clearance(part)>minimum:return part,clamped
        old=self.partition(a,b,angles_at(a,b) if angles_at is not None else (0.,0.),tight=True)
        if old is None or clearance(old)<=minimum:
            # A new extreme itself can reverse the endpoints. Retain the user's
            # interval and expose a disconnected red result; never invent a line.
            return part,True
        start=a if which==0 else b;target=part['a'] if which==0 else part['b']
        good=old;lo,hi=0.,1.
        for _ in range(16):
            if (hi-lo)*abs(target-start)<self.tolerance*.1:break
            t=(lo+hi)/2
            position=self.snap(start+t*(target-start),which,b if which==0 else a,False,corner_snap)
            left,right=(a,position) if which else (position,b)
            probe=self.partition(left,right,angles_at(left,right) if angles_at else (0.,0.),tight=True)
            if probe is not None and accept is not None and not accept(probe):probe=None
            if probe is not None and clearance(probe)>minimum:lo=t;good=probe
            else:hi=t
        return good,True


def taper_mesh(part,plan,start,end):
    """Refine where the displacement weight changes, never a rigid landing.

    A very short transition used to subdivide the entire pad at span/48 and
    create tens of thousands of collinear points. Use the 48 transition samples
    on each intersecting source edge, leaving rigid regions and seams intact.
    """
    faces=[g.buffer(plan.tolerance*.05) for g in (part['near'],part['far']) if g.geom_type=='LineString']
    def ring(r):
        xy=np.asarray(r.coords);s=plan.stations(xy);out=[]
        for p,q,u,v in zip(xy[:-1],xy[1:],s[:-1],s[1:]):
            out.append(p)
            if abs(v-u)<plan.tolerance*.01:continue
            segment=shapely.LineString([p,q])
            if any(face.covers(segment) for face in faces):continue
            ts=(np.linspace(start,end,49)-u)/(v-u)
            ts=np.sort(ts[(ts>1e-10)&(ts<1-1e-10)])
            out.extend(p+ts[:,None]*(q-p))
        out.append(xy[-1]);return out
    return shapely.union_all([shapely.Polygon(ring(p.exterior),[ring(h) for h in p.interiors]) for p in parts(part['A'])])


def _warp_geometry(part,plan,center,state,style="c2",variant=0):
    """Move original material; C is rigid and A tapers continuously into B."""
    cancel_check()
    from .preview import rigid_transform
    if not np.any(state) and variant==0 and style in ('c1','c2'):return dict(A=part['A'],B=part['B'],C=part['C']),None
    fast_stats=bool(getattr(_FAST_WARP,'active',False))
    memo_key=(style,variant,fast_stats,part_key(part),np.asarray(center,float).tobytes(),np.asarray(state,float).tobytes())
    if memo_key in plan.pose_memo:
        saved=plan.pose_memo[memo_key];plan.pose_memo.move_to_end(memo_key)
        return dict(saved[0]),saved[1]
    a,b=part['a'],part['b'];start=plan.land_end if a==0 else a
    end=plan.fixed_start if part['far'].geom_type=='Point' else b
    span=end-start
    if span<=plan.tolerance:return None,'动区过短'
    field_key=('field',style,part_key(part))
    def move(points):
        saved=plan.cache.get(field_key)
        if saved is None:
            s=plan.stations(points);t=np.clip((s-start)/span,0,1)
            if any(abs(v)>1e-10 for v in part.get('angles',(0.,0.))):
                faces=[]
                for face,pos in ((part['near'],start),(part['far'],end)):
                    pivot=np.asarray(face.centroid.coords[0] if face.geom_type=='LineString' else plan.route.interpolate(pos).coords[0]);axis=plan.tangent(pos).copy()
                    if face.geom_type=='LineString':
                        edge=np.asarray(face.coords[-1])-np.asarray(face.coords[0]);axis=np.array([-edge[1],edge[0]]);axis/=max(np.linalg.norm(axis),1e-20)
                        if axis@plan.tangent(pos)<0:axis=-axis
                    faces.append((pivot,axis))
                left=(points-faces[0][0])@faces[0][1];right=(faces[1][0]-points)@faces[1][1]
                denominator=left+right
                if np.any(denominator<=plan.tolerance):raise ValueError('斜向边界在动区内交错')
                t=np.clip(left/denominator,0,1)
            w=1-(3*t**2-2*t**3) if style=="c1" else 1-(10*t**3-15*t**4+6*t**5)
            pt=shapely.points(points)
            if a!=0:w=np.where(shapely.distance(pt,part['near'])<plan.tolerance*.1,1.,w)
            w=np.where(shapely.distance(pt,part['far'])<plan.tolerance*.1,0.,w)
            saved=points.copy(),w[:,None];plan.cache[field_key]=saved
        xy,weight=saved
        placed=rigid_transform(xy,center,state);out=xy+weight*(placed-xy)
        # Preserve the two seam coordinates bit-for-bit, including translations
        # near a half-DBU rounding boundary; avoid add/subtract cancellation.
        moved=(weight[:,0]==1);fixed=(weight[:,0]==0)
        out[moved]=placed[moved];out[fixed]=xy[fixed]
        return out
    try:
        if variant<0:
            from .parallel_curves import offset_active
            active=offset_active(part,plan,center,state,style,(-variant+1)/2)
        elif variant:
            from .turn_connection import turn_active
            active=turn_active(part,plan,center,state,style,variant)
        elif style in ('linear','arc'):
            from .connection_curves import endpoint_active
            active=endpoint_active(part,plan,center,state,style)
        else:
            key=('mesh',part_key(part));mesh=plan.cache.get(key)
            if mesh is None:mesh=taper_mesh(part,plan,start,end);plan.cache[key]=mesh
            active=shapely.transform(mesh,move)
    except (ValueError,shapely.errors.GEOSException) as exc:return None,str(exc)
    rigid_key=('rigid_mesh',part_key(part))
    rigid=plan.cache.get(rigid_key)
    if rigid is None:
        rigid=part['C'];plan.cache[rigid_key]=rigid
    translated=shapely.transform(rigid,lambda xy:rigid_transform(xy,center,state))
    if not translated.is_valid:translated=clean_overlay(translated,plan.tolerance)
    # Floating-point seam slivers are repaired only within one source DBU.
    if not active.is_valid:
        repaired=shapely.make_valid(active)
        polygons=parts(repaired)
        if polygons:
            main=max(polygons,key=lambda g:g.area)
            scraps=[g for g in polygons if g is not main]
            def thin(g):
                rect=shapely.get_coordinates(shapely.minimum_rotated_rectangle(g))
                return len(rect)<4 or min(np.linalg.norm(np.diff(rect,axis=0),axis=1))<=plan.tolerance*2
            if all(thin(g) for g in scraps) and sum(g.area for g in scraps)<=plan.tolerance*active.length*2:
                active=main
    if not active.is_valid:return None,'动区发生折叠：'+shapely.is_valid_reason(active)
    raw={'A':active,'B':part['B'],'C':translated}
    seam=None
    local_join=None
    if style=='linear' and part['near'].geom_type=='LineString' and part['far'].geom_type=='LineString':
        from .connection_curves import connection_data
        _,_,_,_,first,last,t0,t1=connection_data(part,plan,center,state)
        if np.min((last-first)@(t0+t1))<=plan.tolerance*2:
            # Folded seams can overlap on only one side. Never grant this
            # exception to another turn or a remote branch of the source.
            reach=max(np.linalg.norm(first-last,axis=1))
            width=min(np.linalg.norm(x[0]-x[1]) for x in (first,last))
            if reach<=width:
                margin=min(width*.05,reach*.1)
                local_join=shapely.MultiPoint(np.vstack((first,last))).convex_hull.buffer(plan.tolerance*2+margin)
    if active.is_empty and local_join is None:return None,'动区退化为空图形'
    allowance=max(plan.tolerance**2,plan.source.area*1e-10)
    seam_lines=None
    def _within_seams(geom,tol_sq):
        nonlocal seam_lines
        if seam_lines is None:
            near_g=part['near'] if a==0 else shapely.transform(part['near'],lambda xy:rigid_transform(xy,center,state))
            if near_g.geom_type=='LineString' and part['far'].geom_type=='LineString':
                nxy=shapely.get_coordinates(near_g);fxy=shapely.get_coordinates(part['far'])
                seam_lines=[(nxy[0],nxy[-1]-nxy[0]),(fxy[0],fxy[-1]-fxy[0])]
            else:
                seam_lines=()
        if not seam_lines:return False
        pts=shapely.get_coordinates(geom)
        if not len(pts):return True
        best_d2=np.full(len(pts),np.inf)
        for p0,dv in seam_lines:
            l2=float(dv@dv)
            if l2<=1e-24:continue
            t=np.clip(((pts-p0)@dv)/l2,0.,1.)
            d2=np.sum((pts-(p0+t[:,None]*dv))**2,axis=1)
            best_d2=np.minimum(best_d2,d2)
        return bool(np.all(best_d2<=tol_sq))
    seam_tol_sq=(plan.tolerance*2)**2
    for x,y in (('A','B'),('A','C'),('B','C')):
        gx,gy=raw[x],raw[y]
        if gx.is_empty or gy.is_empty:continue
        bx,by=gx.bounds,gy.bounds
        if bx[0]>by[2] or bx[2]<by[0] or bx[1]>by[3] or bx[3]<by[1]:continue
        if not gx.intersects(gy):continue
        overlap=gx.intersection(gy)
        if overlap.is_empty or (overlap.area<=allowance and overlap.length<=plan.tolerance*4):continue
        if overlap.area<=allowance and _within_seams(overlap,seam_tol_sq):continue
        if seam is None:
            near=part['near'] if a==0 else shapely.transform(part['near'],lambda xy:rigid_transform(xy,center,state))
            seams=[near,part['far']]
            if part['near'].geom_type=='Point' or part['far'].geom_type=='Point':
                from .connection_curves import connection_data
                try:
                    effective,_,_,_,_,_,_,_=connection_data(part,plan,center,state)
                    seams.extend([shapely.transform(effective['near'],lambda xy:rigid_transform(xy,center,state)),effective['far']])
                except ValueError:pass
            seam=shapely.union_all(seams).buffer(plan.tolerance*2)
        if local_join is not None and local_join.covers(overlap):
            if x=='A' or all(g.dwithin(near,plan.tolerance*2) and g.dwithin(part['far'],plan.tolerance*2)
                             for g in shapely.get_parts(overlap)):continue
        outside=overlap.difference(seam)
        if outside.area>allowance or outside.length>plan.tolerance*4:return None,'动区与相邻区域在截面外相接或反向交叠'
    # Snap the JOINT copper once, rather than independently rounding two copies
    # of every seam. This removes sub-DBU gaps without creating new cut edges.
    non_empty=[g for g in raw.values() if not g.is_empty]
    full=shapely.set_precision(non_empty[0] if len(non_empty)==1 else shapely.union_all(non_empty),plan.tolerance)
    topology=getattr(plan,'_source_topology',None)
    if topology is None or topology[0] is not plan.source:
        original=parts(plan.source)
        topology=plan.source,len(original),sum(len(q.interiors) for q in original)
        plan._source_topology=topology
    _,expected_parts,expected_holes=topology
    full_parts=parts(full)
    hole_count=sum(len(q.interiors) for q in full_parts)
    hole_repaired=False
    if hole_count>expected_holes:
        holes=[shapely.Polygon(r) for q in full_parts for r in q.interiors]
        if seam is None:
            near=part['near'] if a==0 else shapely.transform(part['near'],lambda xy:rigid_transform(xy,center,state))
            seam=shapely.union_all([near,part['far']]).buffer(plan.tolerance*2)
        repairs=[g for g in holes if g.area<=plan.tolerance*g.length and g.difference(seam).area<=plan.tolerance**2*.01]
        if repairs:
            full=shapely.union_all([full,*repairs]);full_parts=parts(full);hole_count=sum(len(q.interiors) for q in full_parts)
            hole_repaired=True
    if len(full_parts)!=expected_parts or not full.is_valid or hole_count!=expected_holes:
        return None,'重构连接不能闭合'
    def _polygonal(g):
        ps=parts(g)
        return ps[0] if len(ps)==1 else shapely.union_all(ps) if ps else EMPTY
    if raw['B'].is_empty:
        fixed_source=EMPTY
    else:
        fixed_key=('quantized-static',part_key(part))
        cached_fixed=plan.cache.get(fixed_key)
        if cached_fixed is None or cached_fixed[0] is not raw['B']:
            cached_fixed=(raw['B'],shapely.set_precision(raw['B'],plan.tolerance));plan.cache[fixed_key]=cached_fixed
        fixed_source=cached_fixed[1]
    if fast_stats and local_join is None and not hole_repaired:
        fixed=fixed_source
        rigid=EMPTY if raw['C'].is_empty else shapely.set_precision(raw['C'],plan.tolerance)
        active_final=EMPTY if raw['A'].is_empty else shapely.set_precision(raw['A'],plan.tolerance)
        if active_final.is_empty:return None,'动区退化为空图形'
        register_full_union(fixed,active_final,rigid,plan.tolerance,full)
        result={'A':active_final,'B':fixed,'C':rigid}
    else:
        fixed=EMPTY if fixed_source.is_empty else _polygonal(shapely.intersection(full,fixed_source))
        if raw['C'].is_empty:
            rigid=EMPTY
        else:
            rigid_raw=_polygonal(shapely.intersection(full,shapely.set_precision(raw['C'],plan.tolerance)))
            if fixed.is_empty or rigid_raw.is_empty:
                rigid=rigid_raw
            else:
                fb,rb=fixed.bounds,rigid_raw.bounds
                rigid=rigid_raw if (fb[0]>rb[2] or fb[2]<rb[0] or fb[1]>rb[3] or fb[3]<rb[1]) else _polygonal(rigid_raw.difference(fixed))
        if fixed.is_empty and rigid.is_empty:
            active_final=full
        elif fixed.is_empty:
            active_final=_polygonal(full.difference(rigid))
        elif rigid.is_empty:
            active_final=_polygonal(full.difference(fixed))
        else:
            fb,rb=fixed.bounds,rigid.bounds
            if (fixed.geom_type=='Polygon' and rigid.geom_type=='Polygon' and
                    (fb[0]>rb[2] or fb[2]<rb[0] or fb[1]>rb[3] or fb[3]<rb[1])):
                combined=shapely.MultiPolygon([fixed,rigid])
            else:
                combined=shapely.union_all([fixed,rigid])
            active_final=_polygonal(full.difference(combined))
        if active_final.is_empty and local_join is None:return None,'动区退化为空图形'
        if local_join is not None and not active.is_empty:
            # Keep a disjoint A/B/C partition when the moving face has passed
            # the stationary one. Only reassign material within the posed strip.
            active_final=_polygonal(full.intersection(shapely.set_precision(active,plan.tolerance)))
            fixed=_polygonal(fixed.difference(active_final))
            rigid=_polygonal(rigid.difference(active_final))
        register_full_union(fixed,active_final,rigid,plan.tolerance,full)
        result={'A':active_final,'B':fixed,'C':rigid}
    size=int(sum(shapely.get_num_coordinates(g) for g in result.values()))*24+512
    if size<=plan.memo_budget:
        plan.pose_memo[memo_key]=(dict(result),None,size);plan.memo_bytes+=size
        while plan.memo_bytes>plan.memo_budget or len(plan.pose_memo)>128:
            _,old=plan.pose_memo.popitem(last=False);plan.memo_bytes-=old[2]
    return result,None


def _warp_variant(part,plan,center,state,style="c2",variant=0):
    try:return _warp_geometry(part,plan,center,state,style,variant)
    except (ValueError,shapely.errors.GEOSException) as exc:
        return None,'连接几何无法通过布尔校验：'+str(exc)


def warp(part,plan,center,state,style="c2",variant=None):
    """Use the selected style; curved styles may make a verified return bend."""
    if variant is not None:return _warp_variant(part,plan,center,state,style,variant)
    fast_stats=bool(getattr(_FAST_WARP,'active',False))
    key=('resolved-v41',style,fast_stats,part_key(part),np.asarray(center,float).tobytes(),np.asarray(state,float).tobytes())
    if key in plan.pose_memo:
        result,error,_=plan.pose_memo[key];plan.pose_memo.move_to_end(key)
        return None if result is None else dict(result),error
    result,error=_warp_variant(part,plan,center,state,style,0)
    if error and style!='linear':
        from .turn_connection import VARIANTS
        for v in (-1,*range(1,len(VARIANTS)+1)):
            cancel_check();alternate,reason=_warp_variant(part,plan,center,state,style,v)
            if reason is None:result,error=alternate,None;break
    size=(sum(int(shapely.get_num_coordinates(g))*24 for g in result.values()) if result is not None else 0)+512
    if size<=plan.memo_budget:
        plan.pose_memo[key]=(None if result is None else dict(result),error,size);plan.memo_bytes+=size
        while plan.memo_bytes>plan.memo_budget or len(plan.pose_memo)>128:
            _,old=plan.pose_memo.popitem(last=False);plan.memo_bytes-=old[2]
    return result,error


def failed_connection(part,plan,center,state):
    """Omit the failed connecting strip, retain real rigid terminal copper."""
    from .preview import rigid_transform
    moved=lambda g:clean_overlay(shapely.transform(clean_overlay(g,plan.tolerance),lambda xy:rigid_transform(xy,center,state)),plan.tolerance)
    pads=[]
    if part['near'].geom_type=='Point':pads.append(moved(plan.land))
    if part['far'].geom_type=='Point':pads.extend(plan.anchors)
    try:
        from .connection_curves import connection_data
        _,landing,fixed_landing,*_=connection_data(part,plan,center,state)
        pads=[landing,fixed_landing]
    except ValueError:pass
    return dict(A=shapely.union_all(pads),B=part['B'],C=moved(part['C']))


def missing_area(part,plan,center,state):
    """A selectable warning band, not copper and never included in DXF."""
    from .preview import rigid_transform
    a=rigid_transform(np.asarray(part['near'].centroid.coords[0]),center,state)
    b=np.asarray(part['far'].centroid.coords[0])
    radius=max(part['near'].length,part['far'].length,plan.tolerance*16)/2
    if radius<=plan.tolerance*8:
        radius=max(plan.tolerance*8,min(20.,float(plan.land.area)**.5/3))
    return shapely.LineString([a,b]).buffer(radius,quad_segs=12)
