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


def _corner_axis(ring,point,tolerance):
    station=ring.project(point)
    before=ring.interpolate((station-tolerance)%ring.length)
    after=ring.interpolate((station+tolerance)%ring.length)
    xy=np.asarray(point.coords[0]);a=xy-np.asarray(before.coords[0]);b=np.asarray(after.coords[0])-xy
    direction=a-b
    if np.linalg.norm(direction)<=tolerance*.001:direction=np.array([-a[1],a[0]])
    return tuple(direction)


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
            a,b=(row['nominal'] for row in controls)
            # At a terminal cap neither direction encounters another zone.
            # End each run at the terminal extremum of the actual perimeter.
            if abs(a.length-b.length)<=tol and a.hausdorff_distance(b)<=tol:
                front=np.asarray(face.coords)[0]
                tangent=plan.tangent(part['b'] if side else part['a'])
                for row in controls:
                    xy=np.asarray(row['nominal'].coords)
                    depths=abs((xy-front)@tangent)
                    stop=int(np.flatnonzero(depths>=depths.max()-tol*.1)[0])
                    if stop>0:
                        row['nominal']=shapely.LineString(xy[:stop+1])
                        ring=min(contours,key=lambda item:item[0].distance(shapely.Point(xy[stop])))[0]
                        row['endpoint_axes']=(row['endpoint_axes'][0],_corner_axis(ring,shapely.Point(xy[stop]),tol*16))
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
