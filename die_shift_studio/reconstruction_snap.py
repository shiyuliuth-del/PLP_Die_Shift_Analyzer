"""Local contour-vertex and neighboring-blade snapping during dragging."""
import numpy as np
import shapely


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


class AlignmentGuides:
    """A frozen snapshot of nearby straight blades, indexed in display coordinates."""
    def __init__(self, handles, excluded):
        self.lines=[];self.axes=[]
        for piece,_,geometry in handles:
            if id(piece) in excluded:continue
            for line in shapely.get_parts(geometry):
                if line.geom_type!='LineString':continue
                xy=np.asarray(line.coords);v=xy[-1]-xy[0];length=float(np.linalg.norm(v))
                if length<1.e-8:continue
                unit=v/length;normal=np.array([-unit[1],unit[0]])
                if np.max(abs((xy-xy[0])@normal))>max(1.e-7,length*.002):
                    continue
                self.lines.append(line);self.axes.append((xy[0],unit,normal,length))
        self.tree=shapely.STRtree(self.lines) if self.lines else None
        if self.axes:
            self.origins,self.units,self.normals,self.lengths=map(np.asarray,zip(*self.axes))

    def station(self, plan, station, angle_at, center, pose, pixel, *, capture_px=3.5, neighbor_px=48):
        """Translate the original cut so a contour end reaches a neighboring guide."""
        if self.tree is None or pixel<=0:return station
        from .manual_regions import translated_station
        from .preview import rigid_transform

        capture=capture_px*pixel;neighbor=neighbor_px*pixel
        origin=np.asarray(plan._point_at(station))
        angle=angle_at(station)
        face=plan.section(station,angle)
        if face is None or face.is_empty or face.geom_type!='LineString':return station
        ends=np.asarray(face.coords)[[0,-1]]
        world=rigid_transform(ends,center,pose)
        direction=world[1]-world[0]
        length=float(np.linalg.norm(direction))
        if length<max(plan.tolerance*8,pixel*.2):return station
        direction/=length
        probes=[]
        low=world.min(axis=0)-neighbor;high=world.max(axis=0)+neighbor
        ids=self.tree.query(shapely.box(*low,*high))
        if not len(ids):return station
        # Screen-space broad phase: project both endpoints for all nearby
        # guides together, reserving GEOS intersections for the best matches.
        delta=world[None,:,:]-self.origins[ids,None,:]
        along=np.einsum('ijk,ik->ij',delta,self.units[ids])
        offsets=np.abs(np.einsum('ijk,ik->ij',delta,self.normals[ids]))
        parallel=np.abs(self.normals[ids]@direction)*length<=max(plan.tolerance*2,pixel*.08)
        spans=self.lengths[ids]
        gaps=np.maximum(0.,np.maximum(-along,along-spans[:,None]))
        gaps[parallel,0]=np.maximum(0.,np.maximum(along[parallel].min(axis=1)-spans[parallel],
                                                   -along[parallel].max(axis=1)))
        offsets[parallel,0]=offsets[parallel].max(axis=1)
        offsets[parallel,1]=np.inf
        for i,end in zip(*np.nonzero((gaps<=neighbor)&(offsets<=capture))):
            base,axis,normal,_=self.axes[ids[i]]
            probes.append((offsets[i,end]+.01*gaps[i,end],parallel[i],end,base,axis,normal))
        if not probes:return station
        cos,sin=np.cos(pose[2]),np.sin(pose[2])
        inverse=np.array([[cos,-sin],[sin,cos]])
        tangent=plan.tangent(station)
        absolute=np.arctan2(tangent[1],tangent[0])+np.pi/2+angle
        for _,parallel,end,base,axis,normal in sorted(probes,key=lambda q:q[0])[:6]:
            point=world[end]
            projected=point-((point-base)@normal)*normal
            if parallel:
                correction=(projected-point)@inverse
            else:
                nearest=np.vstack((projected-axis*capture*2,projected+axis*capture*2))
                nominal=(nearest-center-pose[:2])@inverse+center
                crosses=plan.source.boundary.intersection(shapely.LineString(nominal))
                xy=shapely.get_coordinates(crosses)
                if not len(xy):continue
                distances=np.linalg.norm(xy-ends[end],axis=1)
                closest=int(np.argmin(distances))
                if distances[closest]>capture*1.5:continue
                correction=xy[closest]-ends[end]
            if np.linalg.norm(correction)<=1.e-9:return station
            target=translated_station(plan,origin,correction,absolute,station)
            if abs(target-station)>capture*2 or target==station:continue
            adjusted=plan.section(target,angle_at(target))
            if adjusted is None or adjusted.geom_type!='LineString':continue
            actual=rigid_transform(np.asarray(adjusted.coords)[[0,-1]],center,pose)
            errors=abs((actual-base)@normal)
            if (max(errors) if parallel else min(errors))<=max(plan.tolerance*2,pixel*.08):
                return target
        return station
