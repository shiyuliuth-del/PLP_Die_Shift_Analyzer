"""The four source-contour runs beside a hinged pair of reconstruction cuts."""
import numpy as np
import shapely
from shapely.ops import substring

from .between_motion import STATIONARY, equivalent_pose, pair_middle_pose, parse_die_mode
from .reconstruction_edits import key


def _run(ring,station,direction,length):
    end=station+direction*length
    if 0.<=end<=ring.length:
        return substring(ring,station,end)
    limit=ring.length if direction>0 else 0.
    first=substring(ring,station,limit)
    second=substring(ring,ring.length-limit,end % ring.length)
    a,b=shapely.get_coordinates(first),shapely.get_coordinates(second)
    return shapely.LineString(np.vstack((a,b[1:])))


def controls(plan,part,width):
    pin=part.get('hinge')
    if pin is None:return ()
    rows=[];tol=plan.tolerance
    from .reconstruction_route import parts
    rings=[shapely.LineString(r.coords) for p in parts(plan.source) for r in (p.exterior,*p.interiors)]
    for side,face,material in ((0,part['near'],part['C']),(1,part['far'],part['B'])):
        if face.geom_type!='LineString' or material.is_empty:continue
        points=sorted((shapely.Point(face.coords[0]),shapely.Point(face.coords[-1])),key=pin.distance)
        for tip,point in enumerate(points):
            ring=min(rings,key=point.distance)
            station=ring.project(point)
            extent=min(ring.length*.1,max(width*.65,face.length*.7))
            candidates=[]
            for direction in (1,-1):
                sample=ring.interpolate((station+direction*min(extent*.1,tol*16))%ring.length)
                run=_run(ring,station,direction,extent)
                # The tip with a shared contact has two legal directions.
                # Only the one on this rigid side belongs to this control.
                if not material.dwithin(sample,tol*.5):continue
                visible=shapely.intersection(run,material.buffer(tol*.1))
                candidates.extend(g for g in shapely.get_parts(visible)
                                  if g.geom_type=='LineString' and g.dwithin(point,tol*2) and g.length>tol*8)
            if candidates:
                geometry=max(candidates,key=lambda g:g.length)
                rows.append(dict(id=(*key(plan),side,tip),nominal=geometry,pin=pin,side=side,tip=tip,
                                 radius=max(width,face.length*.7)))
    return tuple(rows)


def target_pose(control,center,default,opposite,centers,states,reference):
    mode=control['mode']
    owner=parse_die_mode(mode)
    if mode==STATIONARY:
        absolute=np.zeros(3)
    elif owner is not None and owner<len(states):
        absolute=equivalent_pose(center,centers[owner],states[owner])
    else:
        a,b=(reference.world_pose(s) for s in (default,opposite)) if reference is not None else (default,opposite)
        pivot,state=pair_middle_pose(control['nominal'],center,a,center,b,mode)
        absolute=equivalent_pose(center,pivot,state)
    return reference.local_pose(absolute) if reference is not None else absolute
