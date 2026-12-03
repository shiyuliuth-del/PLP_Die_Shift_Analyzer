"""Snap a dragged cross-section to a local contour vertex within its radius."""
import numpy as np


def node_snap(plan, target, radius, strength, cache, angle=0.):
    if radius <= 0 or strength <= 0 or not 0 < target < plan.length:
        cache.pop('held',None)
        return target
    low,high=target-radius,target+radius
    start=max(0,int(np.searchsorted(plan.marks,low,side='right')-1))
    stop=min(len(plan.marks)-1,int(np.searchsorted(plan.marks,high,side='right')))
    candidates=[]
    for segment in range(start,stop):
        key=(id(plan),segment,angle)
        if key not in cache:
            _,_,_,vertices,_=plan._source_info()
            a,b=plan.marks[segment:segment+2]
            tangent=plan.tangent((a+b)/2)
            cosine,sine=np.cos(angle),np.sin(angle)
            normal=np.array([cosine*tangent[0]-sine*tangent[1],sine*tangent[0]+cosine*tangent[1]])
            scale=normal@tangent
            if abs(scale)<.1:continue
            positions=a+(vertices-plan.xy[segment])@normal/scale
            mask=(positions>=a)&(positions<=b)
            if hasattr(plan,'via_geometry'):
                import shapely
                if 'pad_vertices' not in cache:
                    vias=plan.via_geometry()
                    landing=shapely.union_all([*vias,plan.land,
                            *(g for g in plan.anchors if any(g.intersects(v) for v in vias))]) if vias else None
                    cache['pad_vertices']=shapely.intersects_xy(landing,vertices[:,0],vertices[:,1])
                mask &= ~cache['pad_vertices']
            order=np.argsort(positions[mask])
            cache[key]=(positions[mask][order],vertices[mask][order])
        positions,vertices=cache[key]
        first,last=np.searchsorted(positions,(low,high))
        if last<len(positions) and positions[last]==high:last+=1
        candidates.extend((float(positions[i]),vertices[i]) for i in range(first,last))
    held=cache.pop('held',None)
    # Strength only resolves competing in-range nodes. It never extends the
    # capture radius, including when the cursor moves past the selected node.
    candidates.sort(key=lambda item:abs(item[0]-target)-(radius*strength if held==item[0] else 0.))
    epsilon=max(getattr(plan,'tolerance',1e-6)*4,1e-7)
    for station,vertex in candidates:
        cut=plan.section(station,angle)
        if cut is None:continue
        ends=np.asarray(cut.coords)[[0,-1]]
        if min(np.linalg.norm(ends-vertex,axis=1))>epsilon:continue
        cache['held']=station
        return station
    return target
