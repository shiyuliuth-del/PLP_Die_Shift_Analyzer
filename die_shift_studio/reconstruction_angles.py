"""Pose-dependent cut angles around the two shared source arclength positions.

The finite search never exchanges endpoints or changes the user's connection
style. Every finalist uses the same full-polygon native rule evaluation.
"""
import math
import numpy as np
import shapely
from .connection_curves import connection_data,_side_tangent
from .reconstruction_route import part_key,warp
from .resources import cancel_check


def _angle(v):return math.atan2(v[1],v[0])

def wrap(v):return (v+math.pi)%(2*math.pi)-math.pi


def _side_segments(sides):
    segments=[]
    for side in sides:
        xy=np.asarray(side.coords);a=xy[:-1];v=np.diff(xy,axis=0);length=np.linalg.norm(v,axis=1)
        good=length>1e-12
        if np.any(good):
            segments.append((a[good],v[good],length[good],length[good]**2))
    return segments


def side_direction(segments,point,fallback):
    """Tangent of the actual reconstructed edge, excluding the artificial cut."""
    best=None
    for a,v,length,length_squared in segments:
        t=np.clip(np.sum((point-a)*v,axis=1)/length_squared,0,1)
        distances=np.linalg.norm(a+t[:,None]*v-point,axis=1);i=int(np.argmin(distances))
        if best is None or distances[i]<best[0]:best=(distances[i],v[i]/length[i])
    if best is None:return fallback
    direction=best[1]
    return direction if direction@fallback>=0 else -direction


def measure(part,plan,center,pose,regions):
    from .reconstruction_route import parts
    effective,landing,fixed,near,moved,far,t0,t1=connection_data(part,plan,center,pose)
    if landing.is_empty and fixed.is_empty:
        body=regions['A']
    else:
        body=regions['A'].difference(fixed if landing.is_empty else landing if fixed.is_empty else shapely.union_all([landing,fixed]))
    body_parts=parts(body)
    if not body_parts:raise ValueError('连接区无有效多边形')
    # Union can retain a GeometryCollection after precision reduction.
    # Measure just the physical polygon rings, for which boundary is defined.
    copper=parts(shapely.union_all(body_parts)) if len(body_parts)>1 else body_parts
    boundary=copper[0].exterior if len(copper)==1 and not copper[0].interiors else shapely.union_all([polygon.boundary for polygon in copper])
    if boundary is None or boundary.is_empty:raise ValueError('连接区无有效边界')
    faces=shapely.union_all([shapely.LineString(moved),shapely.LineString(far)]).buffer(plan.tolerance*4)
    sides=[g for g in shapely.get_parts(boundary.difference(faces)) if g.geom_type=='LineString']
    sides=sorted(sides,key=lambda g:g.length,reverse=True)[:2]
    width=float(sides[0].distance(sides[1])) if len(sides)==2 else 0.
    segments=_side_segments(sides)
    # Transverse cut angles measured against BOTH neighbouring boundary sides.
    co,si=np.cos(pose[2]),np.sin(pose[2]);rotation=np.array([[co,-si],[si,co]])
    face0=moved[1]-moved[0];n0=float(np.linalg.norm(face0))
    face1=far[1]-far[0];n1=float(np.linalg.norm(face1))
    if n0<=1e-12 or n1<=1e-12:raise ValueError('连接截面退化')
    face0=face0/n0;face1=face1/n1
    t_near=plan.tangent(effective['a']);t_far=plan.tangent(effective['b'])
    angles=[]
    for j in range(2):
        direction=far[j]-moved[j];length=np.linalg.norm(direction)
        if length<plan.tolerance:angles.extend((0.,0.));continue
        direction/=length
        a=rotation@_side_tangent(plan,near[j],t_near)
        b=_side_tangent(plan,far[j],t_far)
        left=side_direction(segments,moved[j],direction);right=side_direction(segments,far[j],direction)
        angles.extend(math.acos(np.clip(abs(edge@face),0,1)) for edge,face in ((a,face0),(left,face0),(b,face1),(right,face1)))
    # A slanted cut shares its turning burden with BOTH adjacent zones. The
    # smallest of the four corner angles dominates; the average breaks ties.
    face_penalty=sum(abs(v) for v in part.get('angles',(0.,0.)))*.02
    return width,min(angles),float(np.mean(angles))-face_penalty


def solve(r,plan,base,center,pose,quick=False,native_check=True):
    from .drc_rules import pad_first
    mode=r.settings.reconstruction_boundary_mode;style=r.settings.reconstruction_style
    if mode=='perpendicular' and (quick or (style=='linear' and not native_check)):
        # With one straight candidate, ranking geometry and measuring DRC here
        # cannot affect its selection. The assembled copper is checked later.
        regions,error=warp(base,plan,center,pose,style)
        return base,regions,error,None
    if mode=='perpendicular' and native_check:
        regions,error,quality=r.rules.best_regions(plan,base,center,pose,style)
        return base,regions,error,quality
    key=('angle-continuity',mode,style,quick,native_check,base.get('manual_angles'),part_key(base),np.asarray(center).tobytes(),np.asarray(pose).tobytes())
    hit=plan.cache.get(key)
    if hit is not None:
        part,regions,error,quality=hit
        return part,None if regions is None else dict(regions),error,quality
    trials=[base]
    try:
        _,_,_,_,near,far,t0,t1=connection_data(base,plan,center,pose)
        heading=_angle(far.mean(axis=0)-near.mean(axis=0))
        goal=np.clip([wrap(heading-_angle(t0)),wrap(heading-_angle(t1))],-math.pi/3,math.pi/3)
        if mode=='balanced':goal*=.5
        angles=[goal,goal*.5,goal*1.5,np.array([goal[0],0.]),np.array([0.,goal[1]])]
        for delta in (() if quick else (-math.pi/12,math.pi/12)):angles.append(np.clip(goal+delta,-math.pi/3,math.pi/3))
        seen_angles=[np.asarray(base.get('angles',(0.,0.)),float)]
        seen_keys={part_key(base)}
        for values in (() if mode=='perpendicular' or base.get('strict_box') is not None else angles[:1] if quick else angles):
            cancel_check()
            values=np.clip(np.asarray(values,float),-math.pi/3,math.pi/3)
            for side,locked in enumerate(base.get('manual_angles',(False,False))):
                if locked:values[side]=base['angles'][side]
            if base['near'].geom_type=='Point':values=np.array([0.,values[1]])
            if base['far'].geom_type=='Point':values=np.array([values[0],0.])
            if any(np.max(np.abs(values-prev))<math.radians(.5) for prev in seen_angles):continue
            seen_angles.append(values)
            part=plan.partition(base['a'],base['b'],values)
            if part is not None:
                pk=part_key(part)
                if pk not in seen_keys:seen_keys.add(pk);trials.append(part)
    except ValueError:pass
    ranked=[];valid_fallback=None
    for part in trials:
        cancel_check();regions,error=warp(part,plan,center,pose,style)
        if error:continue
        candidates=[regions]
        if not native_check and not quick and style!='linear' and np.any(pose):
            alternate,reason=warp(part,plan,center,pose,style,-1)
            if reason is None:candidates.append(alternate)
        for geometry in candidates:
            if valid_fallback is None:valid_fallback=(part,geometry)
            try:width,least,mean=measure(part,plan,center,pose,geometry)
            except (ValueError,shapely.errors.GEOSException):continue
            rank=(-width,-least,-mean) if mode in ('wide','perpendicular') else (-least,-mean,-width)
            ranked.append((rank,part,geometry))
    if quick or not native_check:
        if ranked:
            ordered=sorted(ranked,key=lambda q:q[0])
            if quick:
                _,part,regions=ordered[0];quality=None
            else:
                # Finite cached native checks rank actual style-preserving
                # copper. Enclosure precedes spacing, width and angle.
                # Only three distinct geometric finalists need edge checks.
                best=None;seen=set()
                for geometric,part0,copper in ordered:
                    identity=(copper['A'].wkb,copper['B'].wkb,copper['C'].wkb)
                    if identity in seen:continue
                    seen.add(identity);score=r.rules.quality(plan,copper,pose)
                    candidate=(*pad_first(score),*geometric)
                    if best is None or candidate<best[0]:best=(candidate,part0,copper,score)
                    if not any(score[:-1]) or len(seen)>=3:break
                _,part,regions,quality=best
            answer=(part,regions,None,quality)
        elif valid_fallback is not None:
            part0,copper0=valid_fallback
            quality=None if quick else r.rules.quality(plan,copper0,pose)
            answer=(part0,copper0,None,quality)
        else:
            regions,error=warp(base,plan,center,pose,style);answer=(base,regions,error,None)
        if len(plan.cache)>512:plan.cache.clear()
        plan.cache[key]=(answer[0],None if answer[1] is None else dict(answer[1]),answer[2],answer[3]);return answer
    # Test the base plus the three best geometric angles against native rules.
    best=None
    finalists=[base,*[part for _,part,_ in sorted(ranked,key=lambda q:q[0])[:3]]]
    seen=set()
    for part in finalists:
        if part_key(part) in seen:continue
        seen.add(part_key(part));cancel_check()
        regions,error,quality=r.rules.best_regions(plan,part,center,pose,style)
        if error:continue
        try:width,least,mean=measure(part,plan,center,pose,regions)
        except (ValueError,shapely.errors.GEOSException):width=least=mean=0.
        score=(*pad_first(quality),*((-width,-least,-mean) if mode=='wide' else (-least,-mean,-width)))
        if best is None or score<best[0]:best=(score,part,regions,quality)
    if best is None:
        regions,error,quality=r.rules.best_regions(plan,base,center,pose,style)
        answer=(base,regions,error,quality)
    else:answer=(best[1],best[2],None,best[3])
    if len(plan.cache)>512:plan.cache.clear()
    plan.cache[key]=(answer[0],None if answer[1] is None else dict(answer[1]),answer[2],answer[3])
    return answer
