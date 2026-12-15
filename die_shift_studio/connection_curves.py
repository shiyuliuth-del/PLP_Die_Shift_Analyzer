"""Endpoint-matched straight and circular connections, in micrometres.

A general pair of end tangents cannot be joined by one circle. Arc mode uses
two actual circular arcs with a common tangent (a biarc), tessellated only for
the polygon/GDS/DXF representation. Invalid/reversed joins are rejected.
"""
import math
import numpy as np
import shapely

STYLES={'linear':'直线','c1':'一阶','c2':'二阶','arc':'圆弧'}


def _arc(start,tangent,end,tolerance):
    chord=end-start;normal=np.array([-tangent[1],tangent[0]])
    h=float(chord@normal);length=float(np.linalg.norm(chord))
    if length<=tolerance:return np.array([start,end])
    if abs(h)<1e-10*max(1.,length):
        if chord@tangent<=0:raise ValueError('圆弧端点反向')
        return np.array([start,end])
    radius=float(chord@chord)/(2*h);center=start+radius*normal
    v0=start-center;v1=end-center
    angle=math.atan2(v0[0]*v1[1]-v0[1]*v1[0],v0@v1)
    if angle*radius<0:angle+=math.copysign(2*math.pi,radius)
    if abs(angle)>math.pi+1e-7:raise ValueError('圆弧发生回绕')
    step=2*math.acos(np.clip(1-tolerance/abs(radius),-1,1))
    count=max(2,int(math.ceil(abs(angle)/max(step,1e-5)))+1)
    if count>20000:raise ValueError('圆弧离散精度超过资源上限')
    t=np.linspace(0,angle,count);co=np.cos(t);si=np.sin(t)
    points=center+np.column_stack([co*v0[0]-si*v0[1],si*v0[0]+co*v0[1]])
    points[0]=start;points[-1]=end
    return points


def biarc(start,end,t0,t1,tolerance):
    start,end,t0,t1=[np.asarray(v,float) for v in (start,end,t0,t1)]
    t0=t0/np.linalg.norm(t0);t1=t1/np.linalg.norm(t1)
    v=end-start;length2=float(v@v)
    if length2<=tolerance*tolerance:raise ValueError('圆弧连接端点重合')
    dot=float(v@(t0+t1));delta=max(0.,1-float(t0@t1))
    denominator=dot+math.sqrt(dot*dot+2*delta*length2)
    if denominator<=1e-12:raise ValueError('圆弧端点方向不能形成前进连接')
    d=length2/denominator;middle=(start+end+d*(t0-t1))/2
    first=_arc(start,t0,middle,tolerance)
    second=_arc(end,-t1,middle,tolerance)[::-1]
    return np.vstack([first,second[1:]])


def _face_ends(plan,face,s):
    xy=np.asarray(face.coords)[[0,-1]];t=plan.tangent(s);normal=np.array([-t[1],t[0]])
    return xy[np.argsort(xy@normal)]


def _side_tangent(plan,point,direction):
    """Real source boundary tangent, oriented toward the route's far end."""
    source,_,_,starts,ends=plan._source_info()
    meta=getattr(plan,'_side_meta',None)
    tol=plan.tolerance
    if meta is None or meta[0] is not source:
        v=ends-starts;length=np.linalg.norm(v,axis=1)
        good=length>tol*.01
        meta=(source,starts[good],v[good],length[good],length[good]**2)
        plan._side_meta=meta
    _,a,v,length,squared=meta
    t=np.clip(np.sum((point-a)*v,axis=1)/squared,0,1)
    distance=np.linalg.norm(a+t[:,None]*v-point,axis=1)
    choices=np.flatnonzero(distance<=max(tol*2,float(distance.min())+tol*.01))
    i=choices[0] if len(choices)==1 else max(choices,key=lambda j:abs(float(v[j]@direction))/length[j])
    tangent=v[i]/length[i]
    return tangent if tangent@direction>=0 else -tangent


def connection_data(part,plan,center,state):
    from .preview import rigid_transform
    key=(np.asarray(center).tobytes(),np.asarray(state).tobytes(),plan.land_end,plan.fixed_start)
    saved=getattr(plan,'_connection_data',None)
    if saved is not None and saved[0] is part and saved[1]==key:
        return saved[2]
    active_part=part;landing=shapely.Polygon();fixed_landing=shapely.Polygon()
    if part['a']==0 or part['far'].geom_type=='Point':
        # The blue point is a UI handle, never a zero-width electrical neck.
        # Preserve the whole original landing as part of A; connect beyond it.
        active_part=None
        for offset in (16,32,64):
            start=plan.land_end+plan.tolerance*offset if part['a']==0 else part['a']
            end=plan.fixed_start-plan.tolerance*offset if part['far'].geom_type=='Point' else part['b']
            if start>=end:break
            active_part=plan.partition(start,end,part.get('angles',(0.,0.)))
            if active_part is not None:break
        if active_part is None:raise ValueError('整孔盘外没有可连接的截面')
        if part['a']==0:landing=shapely.transform(active_part['C'],lambda p:rigid_transform(p,center,state))
        if part['far'].geom_type=='Point':fixed_landing=active_part['B']
    near=_face_ends(plan,active_part['near'],active_part['a'])
    far=_face_ends(plan,active_part['far'],active_part['b'])
    moved=rigid_transform(near,center,state)
    co,si=np.cos(state[2]),np.sin(state[2]);t0=plan.tangent(active_part['a'])
    t0=np.array([co*t0[0]-si*t0[1],si*t0[0]+co*t0[1]])
    value=active_part,landing,fixed_landing,near,moved,far,t0,plan.tangent(active_part['b'])
    plan._connection_data=(part,key,value)
    return value


def linear_gap(part,plan,center,state):
    try:_,_,_,_,moved,far,t0,t1=connection_data(part,plan,center,state)
    except ValueError:return -float('inf')
    return _seam_gap(moved,far,t0,t1)


def placed_linear_gap(part,plan,placements):
    """Measure the signed seam clearance using both real material motions."""
    from .preview import rigid_transform
    faces=[];tangents=[]
    for name,station,(center,state) in zip(('near','far'),(part['a'],part['b']),placements):
        face=part[name]
        if face.geom_type!='LineString':return -float('inf')
        xy=np.asarray(face.coords)[[0,-1]]
        direction=plan.tangent(station)
        edge=xy[1]-xy[0]
        if direction[0]*edge[1]-direction[1]*edge[0]<0:xy=xy[::-1]
        faces.append(rigid_transform(xy,center,state))
        co,si=np.cos(state[2]),np.sin(state[2])
        tangents.append(np.array([co*direction[0]-si*direction[1],si*direction[0]+co*direction[1]]))
    return _seam_gap(*faces,*tangents)


def _seam_gap(moved,far,t0,t1):
    direction=t0+t1;length=float(np.linalg.norm(direction))
    if length<1e-12:return -float('inf')
    # Test BOTH sides, not just the centres: a rotated face can cross on one side
    # while its midpoint is still in the correct order.
    return float(np.min((far-moved)@(direction/length)))


def assemble_strip(strip,landing,fixed_landing,moved,far,tolerance):
    """A return loop must not re-enter a preserved pad away from its real seam."""
    terminals=[g for g in (landing,fixed_landing) if not g.is_empty]
    if not terminals:return strip
    seam=shapely.union_all([shapely.LineString(moved),shapely.LineString(far)]).buffer(2*tolerance)
    for terminal in terminals:
        overlap=strip.intersection(terminal).difference(seam)
        if overlap.area>tolerance*tolerance or overlap.length>4*tolerance:
            raise ValueError('连接段在截面外进入刚性孔盘')
    if landing.intersection(fixed_landing).area>tolerance*tolerance:
        raise ValueError('运动孔盘与固定孔盘重叠')
    return shapely.union_all([strip,landing,fixed_landing])


def endpoint_active(part,plan,center,state,style):
    active_part,landing,fixed_landing,near,moved,far,t0,t1=connection_data(part,plan,center,state)
    if _seam_gap(moved,far,t0,t1)<=plan.tolerance*8:
        repaired=ordered_faces(shapely.LineString(moved),shapely.LineString(far),plan.tolerance)
        if repaired is not None:return assemble_strip(repaired[2],landing,fixed_landing,moved,far,plan.tolerance)
        # A positive sub-8-DBU gap still forms a legal strip. If both
        # sections land on the same grid edge, the two rigid halves join
        # directly. Whole-copper topology and contacts are checked below.
        if (style=='linear' and landing.is_empty and fixed_landing.is_empty
                and shapely.LineString(moved).hausdorff_distance(shapely.LineString(far))<plan.tolerance*.01):
            return shapely.Polygon()
    sides=[]
    for i in range(2):
        if style=='linear':side=np.array([moved[i],far[i]])
        else:
            t0=_side_tangent(plan,near[i],plan.tangent(active_part['a']))
            t1=_side_tangent(plan,far[i],plan.tangent(active_part['b']))
            angle=float(state[2]);co,si=math.cos(angle),math.sin(angle)
            t0=np.array([co*t0[0]-si*t0[1],si*t0[0]+co*t0[1]])
            side=biarc(moved[i],far[i],t0,t1,max(plan.tolerance*.5,1e-6))
        sides.append(side)
    strip=shapely.Polygon(np.vstack([sides[0],sides[1][::-1]]))
    if not strip.is_valid and style=='linear':
        strip=shapely.Polygon([moved[0],far[1],far[0],moved[1]])
    if not strip.is_valid:raise ValueError('连接轮廓发生反向交叉')
    return assemble_strip(strip,landing,fixed_landing,moved,far,plan.tolerance)


def ordered_faces(first, second, tolerance):
    """Return the outer pair of sides when the two posed cuts cross internally.

    At a proper crossing the four vertices are convex. Of the two possible
    uncrossings choose the one keeping the short lateral links (width faces
    most parallel to their original axes). Never move an endpoint or hinge.
    """
    if first is None or second is None or first.geom_type!='LineString' or second.geom_type!='LineString':
        return None
    if not first.crosses(second):return None
    a,b=np.asarray(first.coords)[[0,-1]]
    c,d=np.asarray(second.coords)[[0,-1]]
    if (b-a)@(d-c)<0:c,d=d,c
    strip=shapely.Polygon([a,c,b,d])
    if not strip.is_valid or strip.area<=tolerance**2:return None
    # Keep low and high ends in the same lateral order on both new cuts.
    left,right=(a,d),(c,b)
    if (a+d-c-b)@(a+b-c-d)<0:left,right=right,left
    return shapely.LineString(left),shapely.LineString(right),strip


def compressed_faces(near, far, moved_cut, extra_cut, tolerance):
    """Detect when a single non-hinge strip's posed cuts compressed past zero gap.

    Returns ``(bridge_geom, join_patch)`` only when the rigid motion itself has
    enough relative travel to close the nominal gap between ``near`` and ``far``
    and at least one lateral side has reached or passed zero signed clearance.
    Unrelated fork branches separated by a gap larger than the pose travel are
    never matched.
    """
    if any(g is None or g.geom_type!='LineString' or g.length<=tolerance
           for g in (near,far,moved_cut,extra_cut)):
        return None
    n=np.asarray(near.coords,float)[[0,-1]]
    f=np.asarray(far.coords,float)[[0,-1]]
    m=np.asarray(moved_cut.coords,float)[[0,-1]]
    e=np.asarray(extra_cut.coords,float)[[0,-1]]
    if (n[1]-n[0])@(f[1]-f[0])<0:
        f=f[::-1];e=e[::-1]
    if np.linalg.norm(m[0]-n[0])+np.linalg.norm(m[1]-n[1])>np.linalg.norm(m[1]-n[0])+np.linalg.norm(m[0]-n[1]):
        m=m[::-1]
    if np.linalg.norm(e[0]-f[0])+np.linalg.norm(e[1]-f[1])>np.linalg.norm(e[1]-f[0])+np.linalg.norm(e[0]-f[1]):
        e=e[::-1]
    rel_disp=float(np.max(np.linalg.norm((m-n)-(e-f),axis=1)))
    if rel_disp<=tolerance:return None
    if near.distance(far)>rel_disp+tolerance*8 or moved_cut.distance(extra_cut)>rel_disp+tolerance*8:
        return None
    u=n[1]-n[0];ul=float(np.linalg.norm(u))
    v=f[1]-f[0];vl=float(np.linalg.norm(v))
    if ul<=tolerance or vl<=tolerance:return None
    u/=ul;v/=vl
    mid_delta=f.mean(0)-n.mean(0)
    n_in=np.array([-u[1],u[0]])
    if n_in@mid_delta<0:n_in=-n_in
    f_out=np.array([-v[1],v[0]])
    if f_out@mid_delta<0:f_out=-f_out
    up=m[1]-m[0];up/=max(float(np.linalg.norm(up)),1e-12)
    vp=e[1]-e[0];vp/=max(float(np.linalg.norm(vp)),1e-12)
    co1=float(u@up);si1=float(u[0]*up[1]-u[1]*up[0])
    co2=float(v@vp);si2=float(v[0]*vp[1]-v[1]*vp[0])
    n_in_p=np.array([co1*n_in[0]-si1*n_in[1],si1*n_in[0]+co1*n_in[1]])
    f_out_p=np.array([co2*f_out[0]-si2*f_out[1],si2*f_out[0]+co2*f_out[1]])
    axis=n_in_p+f_out_p;al=float(np.linalg.norm(axis))
    if al<=1e-6:return None
    gap_min=float(np.min((e-m)@(axis/al)))
    if gap_min>tolerance*2:return None
    hull=shapely.MultiPoint(np.vstack((m,e))).convex_hull
    if hull.is_empty or not hull.is_valid:return None
    bridge=hull if (hull.geom_type=='Polygon' and hull.area>tolerance**2) else shapely.Polygon()
    return bridge,hull.buffer(tolerance*2)
