"""Source-bound editable cuts recovered from a portable ABC drawing."""
from collections import defaultdict
import math

import numpy as np
import shapely

from .reconstruction_route import EMPTY, RoutePlan, blade_contact, trace


def normalize(scope):
    xy=np.asarray(scope[1:],float)
    if xy.shape!=(2,2,2) or not np.isfinite(xy).all() or np.max(abs(xy))>1e12 or not np.all(np.linalg.norm(xy[:,1]-xy[:,0],axis=1)>0):
        raise ValueError('ABC 动区需要两条有效直线截面')
    return ('abc',*(tuple(map(tuple,cut)) for cut in xy))


def clipped_sections(source,domain,blades,tol):
    result=[]
    strip=domain.boundary.buffer(tol*4,quad_segs=2)
    for blade in blades:
        if strip.covers(blade) and blade.length>tol*8:
            result.append(blade)
            continue
        for cut in shapely.get_parts(source.intersection(blade)):
            if cut.geom_type=='LineString' and cut.length>tol*8 and cut.difference(strip).length<=tol*16:
                result.append(shapely.LineString([cut.coords[0],cut.coords[-1]]))
    return result


def boundary_route(source,domain,near,far,tol,*,full=False):
    """Cross both exact faces so future mouse edits have nominal stations."""
    a,b=(np.asarray(line.centroid.coords[0]) for line in (near,far))
    vector=b-a;length=np.linalg.norm(vector)
    if length<=tol*8:return None
    route=trace(domain.buffer(tol*.05),a,b,min(near.length,far.length),visibility_budget=1024)
    if route is None:return None
    allowance=source.buffer(tol*.1)
    def extend(cut,point):
        u,v=np.asarray(cut.coords)[[0,-1]]
        normal=np.array((v[1]-u[1],u[0]-v[0]))/cut.length
        if domain.covers(shapely.Point(point+normal*tol*2)):normal=-normal
        span=float(np.hypot(*(np.subtract(source.bounds[2:],source.bounds[:2])))) if full else min(cut.length,length)*2
        if full:
            start=shapely.Point(point)
            raw=np.diff(np.asarray(source.minimum_rotated_rectangle.exterior.coords),axis=0)[:2]
            paths=[]
            for direction in (normal,vector/length,*(u/np.linalg.norm(u) for u in raw)):
                dot=direction@normal
                if abs(dot)<.08:continue
                direction=direction if dot>0 else -direction
                ray=shapely.LineString([point,point+direction*span])
                length_here=max((g.length for g in shapely.get_parts(allowance.intersection(ray))
                                 if g.geom_type=='LineString' and g.dwithin(start,tol*.25)),default=0.)
                if length_here>tol*16:paths.append((length_here,direction))
            if paths:
                length_here,direction=max(paths,key=lambda row:row[0])
                return point+direction*(length_here-tol*8)
        for factor in (1.,.5,.25,.125,.05,.01):
            end=point+normal*span*factor
            if allowance.covers(shapely.LineString([point,end])):return end
        return point
    start,end=extend(near,a),extend(far,b)
    first=float(np.linalg.norm(a-start))
    return shapely.LineString([start,*route.coords,end]),first,first+route.length


def entries(r,base):
    from .region_import import split_cells
    from .reconstruction_edits import key
    from .resources import cancel_check

    saved=defaultdict(list)
    for layer,index,x,y,identity,*scope in r.settings.reconstruction_added:
        if scope and scope[0]=='abc':saved[layer,index].append((x,y,identity,scope[1],scope[2]))
    if not saved:return base
    result=[row for row in base if (row['layer'],row['index']) not in saved]
    deleted=set(r.settings.reconstruction_deleted);ignored=set(r.settings.reconstruction_ignored)
    for ref,rows in saved.items():
        if ref in ignored or ref not in r.model.ids:continue
        node=r.model.nodes[r.model.ids[ref]];source=node['poly']
        moving=[v for v in r.vias_by_target.get(ref,()) if v['owner']>=0 and v['poly'].intersects(source)]
        fixed=[v for v in r.stays if v['net']==node['net'] and v['poly'].intersects(source)]
        tol=r.tol
        cuts=[(x,y,identity,shapely.LineString(left),shapely.LineString(right)) for x,y,identity,left,right in rows]
        blades={line.normalize() for row in cuts for line in row[3:]}
        cells=split_cells(source,blades,r.model.data.dbu_um*16,max(r.model.data.dbu_um*1.05,1e-7))
        # Pre-resolve active cell index and owner per cut so multi-cut multi-DIE ABC shapes
        # never allow one DIE's cut to swallow rigid cells across another DIE's cut.
        cell_adj=defaultdict(set)
        cell_tol=max(tol*4,1e-4)
        for ci in range(len(cells)):
            for cj in range(ci+1,len(cells)):
                if cells[ci].dwithin(cells[cj],cell_tol):
                    cell_adj[ci].add(cj);cell_adj[cj].add(ci)
        cell_owners={
            ci:sorted({int(v['owner']) for v in moving if cells[ci].intersection(v['poly']).area>tol**2})
            for ci in range(len(cells))
        }
        resolved_cuts=[]
        for x,y,identity,near,far in cuts:
            cancel_check();site=shapely.Point(x,y)
            active_idx=next((ci for ci,g in enumerate(cells) if g.covers(site)),None)
            if active_idx is None or len(cells)<2:continue
            active=cells[active_idx]
            route_info=boundary_route(source,active,near,far,tol)
            if route_info is None:continue
            route,a,b=route_info
            crossing,pin=blade_contact(near,far,tol)
            if crossing:continue
            # Prefer moving owner whose via lies inside a rigid cell directly touching `near`.
            near_owners=sorted({
                o for ci in cell_adj[active_idx]
                if cells[ci].dwithin(near,cell_tol)
                for o in cell_owners.get(ci,())
            })
            if len(near_owners)==1:
                owner=near_owners[0]
            elif moving:
                owner=int(min(moving,key=lambda v:v['poly'].distance(near))['owner'])
            else:
                owner=int(np.argmin(np.linalg.norm(r.model.bound.centers-np.asarray([x,y]),axis=1)))
            resolved_cuts.append((x,y,identity,near,far,active_idx,active,route,a,b,pin,owner))
        active_owner_by_cell={item[5]:item[11] for item in resolved_cuts}
        moving_owners=sorted({int(v['owner']) for v in moving if v['owner']>=0})
        multi_die_multi_cut=len(resolved_cuts)>1 and len(moving_owners)>1
        # Precompute per-cut C-side and far-side cell sets so multi-DIE multi-cut
        # ABC entries receive disjoint scoped `local_source` polygons in branch_regions.
        cut_c_sets={};cut_local_sets={}
        if multi_die_multi_cut:
            by_owner_local=defaultdict(set)
            for idx_c,(x,y,identity,near,far,active_idx,active,route,a,b,pin,owner) in enumerate(resolved_cuts):
                seeds=[ci for ci in cell_adj[active_idx]
                       if cells[ci].dwithin(near,cell_tol) and not cells[ci].dwithin(far,cell_tol)]
                if not seeds:
                    start=shapely.Point(route.coords[0]);end=shapely.Point(route.coords[-1])
                    seeds=[ci for ci in cell_adj[active_idx] if cells[ci].distance(start)<cells[ci].distance(end)]
                reached=set()
                stack=list(seeds)
                while stack:
                    ci=stack.pop()
                    if ci==active_idx or ci in reached:continue
                    cut_o=active_owner_by_cell.get(ci)
                    if cut_o is not None and cut_o!=owner:continue
                    c_own=cell_owners.get(ci,())
                    if any(o!=owner for o in c_own):continue
                    reached.add(ci)
                    for nb in cell_adj[ci]:
                        if nb!=active_idx and nb not in reached:stack.append(nb)
                far_seeds=[ci for ci in cell_adj[active_idx]
                           if cells[ci].dwithin(far,cell_tol) and ci not in reached]
                if not far_seeds:
                    far_seeds=[ci for ci in cell_adj[active_idx] if ci not in reached]
                far_reached=set()
                fstack=list(far_seeds)
                while fstack:
                    ci=fstack.pop()
                    if ci==active_idx or ci in reached or ci in far_reached:continue
                    far_reached.add(ci)
                    for nb in cell_adj[ci]:
                        if nb!=active_idx and nb not in reached and nb not in far_reached:fstack.append(nb)
                cut_c_sets[idx_c]=reached
                local_set=reached|{active_idx}|far_reached
                by_owner_local[owner].update(local_set)
            for idx_c,item in enumerate(resolved_cuts):
                cut_local_sets[idx_c]=by_owner_local[item[11]]
        for idx_c,(x,y,identity,near,far,active_idx,active,route,a,b,pin,owner) in enumerate(resolved_cuts):
            mine=[v for v in moving if v['owner']==owner]
            refs=tuple(sorted((v['key'],v['index']) for v in mine))
            anchors=tuple(v['poly'] for v in fixed)+tuple(v['poly'] for v in moving if v['owner']!=owner)
            land=shapely.union_all([v['poly'] for v in mine]) if mine else EMPTY
            local_source=source
            seam_geom=EMPTY
            if multi_die_multi_cut:
                reached=cut_c_sets[idx_c]
                local_indices=cut_local_sets[idx_c]
                if len(local_indices)<len(cells):
                    cand_src=shapely.union_all([cells[ci] for ci in sorted(local_indices)],grid_size=tol)
                    if cand_src.geom_type=='Polygon' and cand_src.is_valid and not cand_src.is_empty:
                        local_source=cand_src
                        excl=[cells[ci] for ci in range(len(cells)) if ci not in local_indices]
                        if excl:
                            seam_geom=local_source.boundary.intersection(shapely.union_all(excl).boundary)
                c=[cells[ci] for ci in sorted(reached)]
                d=[cells[ci] for ci in sorted(local_indices) if ci!=active_idx and ci not in reached]
            else:
                c=[];d=[]
                start=shapely.Point(route.coords[0]);end=shapely.Point(route.coords[-1])
                for ci,cell in enumerate(cells):
                    if ci==active_idx:continue
                    (c if cell.distance(start)<cell.distance(end) else d).append(cell)
            plan=RoutePlan(*ref,owner,refs,local_source,route,land,anchors,tol,0.,a,b,cut_mode='manual')
            plan.identity=identity;plan.floating_span=True
            plan.terminal_vias=(tuple(v['poly'] for v in mine),anchors);plan.pad_modes=(False,False)
            plan=plan.with_via_crossing((True,True))
            if key(plan) in deleted:continue
            angles=[]
            for cut,s in zip((near,far),(a,b)):
                u,v=np.asarray(cut.coords);t=plan.tangent(s)
                angles.append((math.atan2(v[1]-u[1],v[0]-u[0])-math.atan2(t[1],t[0]))%math.pi-math.pi/2)
            part=dict(A=active,B=shapely.union_all(d),C=shapely.union_all(c),near=near,far=far,a=a,b=b,
                      angles=tuple(angles),manual_angles=(True,True),via_policy=(True,True))
            if pin is not None:part['hinge']=pin
            paired_vias=None
            if not fixed and len(moving_owners)==2 and len(resolved_cuts)==1:
                other_o=next(o for o in moving_owners if o!=owner)
                other_v=next((v for v in moving if int(v['owner'])==other_o),None)
                if mine and other_v is not None:
                    paired_vias=(((mine[0]['key'],mine[0]['index']),owner),((other_v['key'],other_v['index']),other_o))
            entry=dict(layer=ref[0],index=ref[1],net=node['net'],owner=owner,refs=refs,source=source,
                       routing_source=local_source,ownership_seam=seam_geom,
                       land=land,anchors=anchors,plan=plan,mine=mine,orphan=False,warning='',
                       graph_branch=True,independent_cut=True,boxed=True,imported_part=part,
                       moving_nominal=land,fixed_nominal=shapely.union_all(anchors))
            if paired_vias is not None:entry['paired_vias']=paired_vias
            result.append(entry)
    return result
