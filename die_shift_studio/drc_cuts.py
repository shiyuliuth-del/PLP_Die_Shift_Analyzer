"""Check physical reconstruction seams in their nominal copper coordinates."""
import numpy as np
import shapely
from shapely.ops import nearest_points, substring

from .resources import cancel_check

COLLINEAR_DEGREES = .5
EDGE_KIND = '切口位于圆弧或多段线'
BRIDGE_KIND = '切口间补线区过短'


def _rings(geometry):
    """(starts, units, lengths) for the exterior and any holes."""
    if geometry is None or geometry.is_empty:
        return ()
    out=[]
    for polygon in shapely.get_parts(geometry):
        if polygon.geom_type!='Polygon':continue
        for ring in (polygon.exterior,*polygon.interiors):
            xy=np.asarray(ring.coords,float)
            delta=np.diff(xy,axis=0);length=np.linalg.norm(delta,axis=1)
            good=length>1.e-12
            if np.any(good):
                out.append((xy[:-1][good],delta[good]/length[good,None],length[good]))
    return out


def straight_run(geometry,point,tolerance,rings=None):
    """Measure the longest usable straight run incident at the actual landing."""
    target=np.asarray(point,float)
    limit=np.cos(np.radians(COLLINEAR_DEGREES))
    candidates=[]
    nearest=tolerance
    for starts,units,length in _rings(geometry) if rings is None else rings:
        offset=target-starts
        along=np.clip(np.sum(offset*units,axis=1),0.,length)
        distances=np.linalg.norm(starts+units*along[:,None]-target,axis=1)
        if distances.min()<=tolerance:
            candidates.append((units,length,distances))
            nearest=min(nearest,float(distances.min()))
    best=None
    # A grid-rounded vertex can land a fraction of a DBU from two incident
    # edges. Neither edge may win merely because it is first in the ring.
    tie=max(tolerance*.125,1.e-9)
    for units,length,distances in candidates:
        for i in np.flatnonzero(distances<=min(tolerance,nearest+tie)):
            visited={int(i)}
            for stride in (-1,1):
                j=(i+stride)%len(units)
                while j not in visited and np.dot(units[i],units[j])>=limit:
                    visited.add(int(j));j=(j+stride)%len(units)
            run=sum(float(length[j]) for j in visited)
            if best is None or run>best:best=run
    return best


def _lines(geometry):
    """Rigid transforms preserve line order, including disconnected fragments."""
    if geometry is None or geometry.is_empty:return []
    if geometry.geom_type in ('LineString','LinearRing'):return [geometry]
    if geometry.geom_type in ('MultiLineString','GeometryCollection'):
        return [line for part in geometry.geoms for line in _lines(part)]
    return []


def _seams(piece,dbu):
    displayed=piece.get('moved_cut'),piece.get('extra_cut')
    nominal=piece.get('cut'),piece.get('nominal_extra_cut',piece.get('extra_cut'))
    posed=piece.get('uncropped_cuts',displayed)
    result=[]
    for original,positioned,visible in zip(nominal,posed,displayed):
        material=visible if 'nominal_extra_cut' in piece or visible is not None else original
        before=_lines(original);after=_lines(positioned) if positioned is not None else before
        pairs=tuple((line,actual) for line,actual in zip(before,after) if line.length>dbu)
        result.append((pairs,material) if len(before)==len(after) else ((),None))
    return result


def _world_point(nominal,posed,shown,point,tolerance):
    """Map a nominal seam point once, preserving the clipping shown on canvas."""
    if shown is None or shown.is_empty:return None
    fraction=nominal.project(point,normalized=True)
    target=posed.interpolate(fraction,normalized=True)
    if shown.distance(target)>tolerance:return None
    return nearest_points(shown,target)[0]


def _trail(source,path,a,b,tolerance):
    left=[(path.project(g),g) for g in shapely.points(shapely.get_coordinates(path.intersection(a)))]
    right=[(path.project(g),g) for g in shapely.points(shapely.get_coordinates(path.intersection(b)))]
    for lo,x in left:
        for hi,y in right:
            length=abs(hi-lo)
            if length>tolerance and source.covers(substring(path,min(lo,hi),max(lo,hi))):
                yield length,x,y


def _open_side(a,b,area,hinge,dbu):
    """Measure only the opposite run of a shared-tip strip, never its apex."""
    if area is None or area.is_empty:return None
    eps=max(dbu*2.,1.e-8)
    if not a.dwithin(b,eps):return None
    # A merged branch may lose its hinge annotation. Require one matched
    # pair of endpoints on the same copper ring, not an interior crossing.
    ends_a=[shapely.Point(a.coords[k]) for k in (0,-1)]
    ends_b=[shapely.Point(b.coords[k]) for k in (0,-1)]
    matches=[(i,j) for i,p in enumerate(ends_a) for j,q in enumerate(ends_b)
             if p.dwithin(q,eps) and (hinge is None or p.dwithin(hinge,4*eps))]
    if len(matches)!=1:return None
    i,j=matches[0]
    tip,x,y=ends_a[i],ends_a[1-i],ends_b[1-j]
    for polygon in shapely.get_parts(area):
        if polygon.geom_type!='Polygon':continue
        ring=polygon.exterior
        if not all(ring.dwithin(p,eps) for p in (tip,x,y)):continue
        if not ring.buffer(eps).covers(shapely.MultiLineString([a,b])):continue
        lo,hi=sorted((ring.project(x),ring.project(y)))
        s=ring.project(tip)
        length=ring.length-(hi-lo) if lo<s<hi else hi-lo
        if length>eps:return length,x,y
    return None


def _nominal_bridge(a,b,area,paths,dbu):
    """Verify that both cuts bound the same piece of nominal transition copper."""
    if area is None or area.is_empty:
        return None
    tolerance=max(dbu,1.e-8);best=None
    for polygon in shapely.get_parts(area):
        if polygon.geom_type!='Polygon':continue
        cover=polygon.buffer(tolerance*4,quad_segs=2)
        if not cover.intersects(a) or not cover.intersects(b):continue
        candidate=min((result for path in paths for result in _trail(cover,path,a,b,tolerance)),
                      key=lambda result:result[0],default=None)
        if candidate is None:
            connector=shapely.shortest_line(a,b)
            if connector.length>tolerance and cover.covers(connector):
                candidate=connector.length,shapely.Point(connector.coords[0]),shapely.Point(connector.coords[-1])
        if candidate is not None and (best is None or candidate[0]<best[0]):best=candidate
    return best


def _bridge_marker(area,a,b,dbu):
    """Anchor the diagnostic inside the actual A component touching both cuts."""
    if area is None or area.is_empty:return None
    tolerance=max(dbu*8,1.e-8)
    mid=shapely.LineString([a,b]).interpolate(.5,normalized=True)
    components=[g for g in shapely.get_parts(area) if g.geom_type=='Polygon'
                and g.dwithin(a,tolerance) and g.dwithin(b,tolerance)]
    if not components:return None
    domain=min(components,key=lambda g:g.distance(mid))
    anchor=nearest_points(domain,mid)[0]
    radius=max(dbu*40,min(a.distance(b)*.15,12.))
    # The marker is display geometry. A snapping intersection at the copper
    # DBU can move marker vertices outside a diagonal edge by part of a DBU.
    stamp=shapely.set_precision(domain,0).intersection(anchor.buffer(radius,quad_segs=8))
    components=[g for g in shapely.get_parts(stamp) if g.geom_type=='Polygon']
    return min(components,key=lambda g:(g.distance(anchor),-g.area),default=None)


def _item(piece,geometry,kind,required,actual,deps,dbu):
    layer=str(piece['layer'])
    return dict(layer=layer,layers=(layer,),geometry=geometry,kind=kind,net=piece.get('net'),
                refs=((layer,int(piece['index'])),),owner=deps[0] if len(deps)==1 else -1,
                dependencies=deps,required_um=float(required),actual_um=float(actual),_measurement_dbu=dbu)


def items(model,states,pieces,settings,dbu,wanted=None,cache=None):
    """Evaluate nominal manufacturability and locate findings on actual seams."""
    from .drc_policy import enabled
    if not enabled(settings,'cut'):return []
    edge=float(getattr(settings,'drc_cut_edge_um',20.))
    bridge=float(getattr(settings,'drc_cut_bridge_um',40.))
    if edge<=0. and bridge<=0.:return []
    rows=[];seen=set();rings={};tol=max(dbu*8,1.e-8);missing=object()
    cache={} if cache is None else cache
    for piece in pieces or ():
        cancel_check()
        if piece.get('ignored') or piece.get('box_invalid'):continue
        owner=int(piece.get('die',-1));deps=(owner,) if owner>=0 else ()
        if wanted is not None and not wanted(deps):continue
        near,far=_seams(piece,dbu)
        if edge>0.:
            copper=piece.get('source')
            for pairs,shown in (near,far):
                for nominal,posed in pairs:
                    key=('edge',dbu,copper,nominal)
                    runs=cache.get(key)
                    if runs is None:
                        prepared=rings.get(copper)
                        if prepared is None:prepared=rings[copper]=_rings(copper)
                        runs=tuple(straight_run(copper,xy,tol,prepared) for xy in (nominal.coords[0],nominal.coords[-1]))
                        cache[key]=runs
                    for xy,run in zip((nominal.coords[0],nominal.coords[-1]),runs):
                        if run is None or run>=edge-max(dbu*1.e-6,1.e-9):continue
                        point=_world_point(nominal,posed,shown,shapely.Point(xy),tol)
                        if point is None:continue
                        ref=(piece['layer'],piece['index'],round(point.x/dbu),round(point.y/dbu))
                        if ref in seen:continue
                        seen.add(ref)
                        marker=point.buffer(max(nominal.length*.1,dbu*40),quad_segs=8)
                        rows.append(_item(piece,marker,EDGE_KIND,edge,run,deps,dbu))
        if bridge<=0. or not near[0] or not far[0] or piece.get('connection_failed'):continue
        nominal_area=(piece.get('nominal_regions') or {}).get('A')
        paths=piece.get('drc_cut_paths',())
        if not paths and (plan:=piece.get('route_plan')) is not None:paths=(plan.extended_route()[0],)
        actual_area=(piece.get('regions') or {}).get('A')
        best=None
        for a,world_a in near[0]:
            for b,world_b in far[0]:
                # Euclidean distance bounds every in-copper path from below.
                if not a.dwithin(b,bridge):continue
                hinge=piece.get('hinge')
                key=('bridge',dbu,nominal_area,paths,a,b,hinge)
                candidate=cache.get(key,missing)
                if candidate is missing:
                    candidate=_open_side(a,b,nominal_area,hinge,dbu)
                    if candidate is None:candidate=_nominal_bridge(a,b,nominal_area,paths,dbu)
                    cache[key]=candidate
                if candidate is None:continue
                length,xy_a,xy_b=candidate
                if length>=bridge-max(dbu*1.e-6,1.e-9) or (best and length>=best[0]):continue
                a_point=_world_point(a,world_a,near[1],xy_a,tol)
                b_point=_world_point(b,world_b,far[1],xy_b,tol)
                if a_point is None or b_point is None:continue
                marker=_bridge_marker(actual_area,a_point,b_point,dbu)
                if marker is not None and not marker.is_empty:best=(length,marker)
        if best:rows.append(_item(piece,best[1],BRIDGE_KIND,bridge,best[0],deps,dbu))
    if len(cache)>8192:cache.clear()
    return rows
