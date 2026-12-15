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


def contour_runs(source,sections):
    """Parameterize the source perimeter at every real transition seam."""
    from .reconstruction_route import parts
    from .zone_limits import faces
    blades=[line for section in sections if section is not None for line in faces(section)]
    tree=shapely.STRtree(blades)
    rings=[]
    for polygon in parts(source):
        for contour in (polygon.exterior,*polygon.interiors):
            ring=shapely.LineString(contour.coords)
            stations={}
            for index in tree.query(ring,predicate='dwithin',distance=1e-6):
                xy=np.asarray(blades[int(index)].coords)[[0,-1]]
                for point in shapely.points(xy):
                    if ring.distance(point)<=1e-6:
                        stations.setdefault(ring.project(point)%ring.length,tuple(xy[1]-xy[0]))
            rings.append((ring,stations))
    return rings


def controls(plan,part,width,contours=None):
    pin=part.get('hinge')
    if pin is None:return ()
    rows=[];tol=plan.tolerance
    if contours is None:contours=contour_runs(plan.source,(part,))
    for side,face,material in ((0,part['near'],part['C']),(1,part['far'],part['B'])):
        if face.geom_type!='LineString' or material.is_empty:continue
        points=sorted((shapely.Point(face.coords[0]),shapely.Point(face.coords[-1])),key=pin.distance)
        controls=[]
        for tip,point in enumerate(points):
            ring,stations=min(contours,key=lambda item:point.distance(item[0]))
            station=ring.project(point)
            candidates=[]
            for direction in (1,-1):
                gaps=[((direction*(stop-station))%ring.length,stop) for stop in stations]
                gaps=[(gap,stop) for gap,stop in gaps if tol*.1<gap<ring.length-tol*.1]
                if not gaps:continue
                extent,end=min(gaps)
                sample=ring.interpolate((station+direction*min(extent*.1,tol*16))%ring.length)
                # The tip with a shared contact has two legal directions.
                # Only the one on this rigid side belongs to this control.
                if not material.dwithin(sample,tol*.5):continue
                run=_run(ring,station,direction,extent)
                if run.geom_type=='LineString' and extent>tol*8:candidates.append((run,stations[end]))
            if candidates:
                geometry,end_axis=max(candidates,key=lambda row:row[0].length)
                origin_face=part['near'] if tip==0 and part['near'].geom_type=='LineString' else face
                xy=np.asarray(origin_face.coords)[[0,-1]]
                controls.append(dict(id=(*key(plan),side,tip),nominal=geometry,pin=pin,side=side,tip=tip,
                                     radius=max(width,face.length*.7),endpoint_axes=(tuple(xy[1]-xy[0]),end_axis)))
        if len(controls)==2:
            first,second=(row['nominal'] for row in controls)
            if abs(first.length-second.length)<=tol and first.hausdorff_distance(second)<=tol:
                for row in controls:row['shared_run']=True
        rows.extend(controls)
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


def actual_runs(controls, copper, tol):
    """Use the finished copper perimeter for hit testing and highlighting."""
    from .reconstruction_route import parts

    rings=[shapely.LineString(r.coords) for p in parts(copper) for r in (p.exterior,*p.interiors)]
    if not rings:return ()
    tree=shapely.STRtree(rings)
    result=[];matched={}
    for edge in controls:
        expected=edge['geometry']
        if expected.geom_type!='LineString' or expected.length<=tol:continue
        if edge.get('shared_run'):
            reverse=matched.get(expected.reverse())
            if reverse is not None:
                result.append(dict(edge,geometry=reverse.reverse()))
                continue
        points=shapely.line_interpolate_point(expected,np.linspace(0.,1.,9),normalized=True)
        radius=max(tol*8,edge['radius'])
        nearby=tree.query(expected,predicate='dwithin',distance=radius)
        candidates=[]
        for i in nearby:
            ring=rings[int(i)]
            distances=shapely.distance(ring,points)
            if max(distances[0],distances[-1])>radius:continue
            if np.all(distances<=tol*.1) and expected.difference(ring.buffer(tol*.2)).length<=tol:
                candidates=[(0.,expected)]
                break
            stations=shapely.line_locate_point(ring,points)
            start,end=stations[0]%ring.length,stations[-1]%ring.length
            for direction in (-1,1):
                extent=(direction*(end-start))%ring.length
                if not tol<extent<=expected.length*2+radius:continue
                line=_run(ring,start,direction,extent)
                error=float(np.sum(shapely.distance(line,points)))+abs(extent-expected.length)*.15
                candidates.append((error,line))
        if candidates:
            line=min(candidates,key=lambda item:item[0])[1]
            if edge.get('shared_run'):matched[expected]=line
            result.append(dict(edge,geometry=line))
    return tuple(result)


def run_constraints(groups, owners, policies, motions, center, reference, scale, tol):
    """Pose vertices, not samples. Opposite traversals use the same polyline."""
    from .preview import rigid_transform
    from .selection import inverse_geometry
    result={}
    pins={}
    for group in groups.values():
        for edge in group:
            pin=edge['pin']
            if pin not in pins:
                actual=inverse_geometry(pin,reference.center,reference.base) if reference is not None else pin
                pins[pin]=actual.coords[0]
    for group in groups.values():
        seen=set()
        for edge in group:
            key=edge['id']
            if key not in owners or key in seen:continue
            cell=owners[key]
            twin=next((e for e in group if e['id']!=key and e['side']==edge['side']
                       and owners.get(e['id'])==cell),None) if edge.get('shared_run') else None
            if edge['tip'] and key not in policies and not twin:continue
            if twin:seen.add(twin['id'])
            run=edge['nominal']
            xy=np.asarray(run.coords)
            stations=np.r_[0.,np.cumsum(np.linalg.norm(np.diff(xy,axis=0),axis=1))]
            base=motions[cell]
            target=np.empty_like(xy)
            for control in ((edge,twin) if twin else (edge,)):
                state=policies.get(control['id'],base)
                chosen=stations<=stations[-1]/2 if twin else np.ones(len(xy),bool)
                if control is twin:chosen=~chosen
                # Static means fixed in drawing coordinates, even when the
                # local solver itself is moving with a different DIE.
                target[chosen]=rigid_transform(xy[chosen],center,state)
            if scale<1.:
                anchor=reference.local_pose(np.zeros(3)) if reference is not None else np.zeros(3)
                neutral=rigid_transform(xy,center,anchor)
                target=neutral+scale*(target-neutral)
            for pin,position in pins.items():
                target[np.linalg.norm(xy-np.asarray(pin.coords[0]),axis=1)<=tol*.1]=position
            result.setdefault(cell,[]).append((run,stations,target))
    return result


def place_runs(xy,out,groups,tol):
    points=None
    for group in groups:
        for run,stations,target in group:
            if len(xy)==len(target):
                source=np.asarray(run.coords)
                if np.array_equal(source,xy):return target.copy()
                if np.array_equal(source[::-1],xy):return target[::-1].copy()
            if points is None:points=shapely.points(xy)
            hits=shapely.dwithin(points,run,tol*.05)
            if not hits.any():continue
            s=shapely.line_locate_point(run,points[hits])
            for axis in (0,1):
                out[hits,axis]=np.interp(s,stations,target[:,axis])
    return out


def triangle_patch(pin, ends, style, controls, runs, tol):
    """Only the open side may curve. Both radial cuts share exactly one pin."""
    a,b=np.asarray(ends,float)
    straight=shapely.Polygon([pin,a,b])
    if style=='linear' or not straight.is_valid or straight.area<=tol**2:return straight
    from .connection_curves import biarc
    chord=b-a
    length=np.linalg.norm(chord)
    directions=[chord/length,chord/length]
    for edge in controls:
        if not edge['tip']:continue
        for group in runs.values():
            for line,_,posed in group:
                for end,other in ((0,1),(-1,-2)):
                    side=edge['side']
                    if np.linalg.norm(posed[end]-ends[side])>tol:continue
                    v=posed[end]-posed[other]
                    if side:v=-v
                    size=np.linalg.norm(v)
                    if size>tol and v@chord>0:directions[side]=v/size
    u,v=directions
    if style=='arc':
        try:points=biarc(a,b,u,v,max(tol*.5,1.e-6))
        except ValueError:return straight
    else:
        t=np.linspace(0.,1.,min(257,max(17,int(np.sqrt(length/max(tol,1.e-6))))))[:,None]
        if style=='c1':
            blend=t*t*(3-2*t)
            rise=t*(1-t)**2;fall=t*t*(1-t)
        else:
            blend=t**3*(10-15*t+6*t*t)
            rise=t*(1-t)**3*(1+3*t);fall=(1-t)*t**3*(4-3*t)
        points=a+blend*chord+min(length,2*straight.area/length)*(rise*u-fall*v)
        points[0]=a;points[-1]=b
    # A tangent almost parallel to a blade can erase the tip after DBU
    # rounding. Reduce curvature until both endpoints survive quantization.
    chord_points=np.linspace(a,b,len(points))
    for ratio in (1.,.75,.5,.25):
        contour=points if ratio==1. else chord_points+ratio*(points-chord_points)
        candidate=shapely.Polygon(np.vstack((pin,contour)))
        if not candidate.is_valid or candidate.area<=tol**2:continue
        grid=shapely.set_precision(candidate,tol)
        if grid.geom_type=='Polygon' and not grid.is_empty and not grid.interiors and all(
                grid.boundary.dwithin(shapely.Point(p),tol) for p in (pin,a,b)):
            return candidate
    return straight
