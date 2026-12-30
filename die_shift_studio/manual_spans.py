"""User-selected copper spans that do not require an electrical endpoint."""
from collections import defaultdict
import copy

import numpy as np
import shapely

from .reconstruction_route import EMPTY, RoutePlan
from .resources import cancel_check


def _saved_routes(settings,ref):
    fields=('reconstruction_intervals','reconstruction_angles','reconstruction_deleted','reconstruction_via_crossing_overrides')
    return tuple(sorted({row[4].split('~')[0] for name in fields for row in getattr(settings,name) if row[:2]==ref}))


def _candidate_axes(source, point, tolerance):
    coords=shapely.get_coordinates(source.minimum_rotated_rectangle)
    axes=list(np.diff(coords,axis=0)[:2])
    lines=[source.exterior,*source.interiors]
    xy=np.concatenate([np.asarray(r.coords)[:-1] for r in lines])
    ends=np.concatenate([np.asarray(r.coords)[1:] for r in lines])
    lengths=np.linalg.norm(ends-xy,axis=1)
    eligible=np.flatnonzero(lengths>tolerance)
    if len(eligible):
        segments=shapely.linestrings(np.stack((xy[eligible],ends[eligible]),axis=1))
        order=np.argsort(shapely.distance(segments,point),kind='stable')[:8]
        axes.extend(ends[eligible[order]]-xy[eligible[order]])
    unique=[]
    for axis in axes:
        cancel_check()
        norm=np.linalg.norm(axis)
        if norm>tolerance and not any(abs(v@(axis/norm))>1.-1e-6 for v in unique):unique.append(axis/norm)
    return unique


def _make_plan(r, ref, source, site, moving, fixed, owner, box=None):
    from .reconstruction_route import terminal_marks
    from .manual_regions import usable_partition

    xy=np.asarray(site.coords[0])
    x0,y0,x1,y1=source.bounds
    reach=float(np.hypot(x1-x0,y1-y0))
    refs=tuple(sorted((v['key'],v['index']) for v in moving if v['owner']==owner))
    moving_shapes=tuple(v['poly'] for v in moving if v['owner']==owner)
    fixed_shapes=tuple(v['poly'] for v in fixed)+tuple(v['poly'] for v in moving if v['owner']!=owner)
    candidates=[];guide_candidates=[]
    edited=_saved_routes(r.settings,ref)
    axes=_candidate_axes(source,site,r.tol)
    if box is not None:
        corners=np.asarray(box.minimum_rotated_rectangle.exterior.coords)
        box_axes=[v/np.linalg.norm(v) for v in np.diff(corners,axis=0)[:2]]
        axes=[*box_axes,*(v for v in axes if all(abs(v@u)<1.-1e-6 for u in box_axes))]
        from_box=source.intersection(box)
    for axis in axes:
        chord=source.intersection(shapely.LineString([xy-reach*axis,xy+reach*axis]))
        for line in shapely.get_parts(chord):
            if line.geom_type!='LineString' or line.length<=r.tol*32 or not line.dwithin(site,r.tol):continue
            from shapely.ops import substring
            margin=min(r.tol*4,line.length*.001)
            route=substring(line,margin,line.length-margin)
            place=float(route.project(site))
            if min(place,route.length-place)<=r.tol*8:continue
            movers=[g for g in moving_shapes if len(terminal_marks(route,g))]
            stops=[g for g in fixed_shapes if len(terminal_marks(route,g))]
            if movers or stops:
                guides=movers or stops
                a=sum(g.distance(shapely.Point(route.coords[0])) for g in guides)
                b=sum(g.distance(shapely.Point(route.coords[-1])) for g in guides)
                if (a>b if movers else b>a):
                    route=route.reverse();place=route.length-place
            else:
                if tuple(route.coords[0])>tuple(route.coords[-1]):
                    route=route.reverse();place=route.length-place
            land=shapely.union_all(movers) if movers else EMPTY
            plan=RoutePlan(*ref,owner,refs,source,route,land,tuple(stops),r.tol,0.,cut_mode='manual')
            plan.terminal_vias=(moving_shapes,fixed_shapes)
            plan.pad_modes=(False,False)
            plan.floating_span=True
            window=min(30.,max(route.length*.12,r.tol*16))
            a,b=plan.snap(place-window,0,plan.length,False),plan.snap(place+window,1,0.,False)
            part=plan.partition(a,b,tight=True)
            if not part or not part['A'].covers(site):continue
            plan.nominal_first,plan.nominal_second=part['a'],part['b']
            if box is None:
                rank=(len(movers)+len(stops),min(place,route.length-place),route.length)
            else:
                trial=usable_partition(plan.with_via_crossing((True,True)),box)
                valid=trial is not None and not (trial.get('box_invalid') or trial.get('box_complex'))
                rank=(valid,-trial['A'].symmetric_difference(from_box).area if valid else -float('inf'),
                      min(place,route.length-place),route.length)
                if valid and all(trial[name].geom_type=='LineString' for name in ('near','far')):
                    faces=[trial[name] for name in ('near','far')]
                    a,b=trial['a'],trial['b']
                    margin_limit=max(r.tol*8,min(g.length for g in faces)*.05)
                    if (min(a,route.length-b)>margin_limit
                            and all(face.dwithin(shapely.Point(plan._point_at(s)),r.tol*4)
                                    for s,face in zip((a,b),faces))):
                        guide_candidates.append((*rank,plan))
                    else:
                        guide_candidates.append((*rank,(plan,trial)))
            candidates.append((*rank,plan))
    if not candidates:return None
    legacy=max(candidates,key=lambda row:row[:-1])[-1]
    if not guide_candidates or legacy.identity in edited:return legacy
    from .region_abc import boundary_route
    repaired=[]
    for *rank,candidate in sorted(guide_candidates,key=lambda row:row[:-1],reverse=True):
        if isinstance(candidate,RoutePlan):
            repaired.append((*rank,candidate))
            continue
        plan,trial=candidate
        info=boundary_route(source,trial['A'],trial['near'],trial['far'],r.tol,full=True)
        if info is None:continue
        route,a,b=info
        if min(a,route.length-b)<=r.tol*8:continue
        start=shapely.Point(route.coords[0]);end=shapely.Point(route.coords[-1])
        near=tuple(g for g in moving_shapes if g.distance(start)<g.distance(end) and g.intersects(route))
        far=tuple(g for g in fixed_shapes if g.distance(end)<g.distance(start) and g.intersects(route))
        expanded=RoutePlan(*ref,owner,refs,source,route,shapely.union_all(near),far,r.tol,0.,a,b,cut_mode='manual')
        expanded.terminal_vias=(moving_shapes,fixed_shapes)
        expanded.pad_modes=(False,False)
        expanded.floating_span=True
        adjusted=usable_partition(expanded.with_via_crossing((True,True)),box)
        if adjusted is None or adjusted.get('box_invalid') or adjusted.get('box_complex'):continue
        if adjusted['A'].symmetric_difference(trial['A']).area>r.tol*max(1.,trial['A'].length):continue
        repaired.append((*rank,expanded))
        if len(repaired)>=4:break
    return max(repaired,key=lambda row:row[:-1])[-1] if repaired else legacy


def add_explicit_paths(r, entries):
    """Extend only manually edited sources. Automatic routes are unchanged."""
    from .reconstruction_route import parts

    seeds=defaultdict(list)
    for layer,index,x,y,identity,*scope in r.settings.reconstruction_added:
        if scope in (['seed'],['floating']):seeds[layer,index].append((shapely.Point(x,y),identity,scope[0]))
    refs=set(seeds)|set(r.box_refs)
    if not refs:return entries
    by_ref=defaultdict(list)
    for entry in entries:
        by_ref[entry['layer'],entry['index']].append(entry)
    output=[]
    for ref in sorted(refs):
        layer,index=ref
        if ref in r.settings.reconstruction_ignored and ref not in r.box_refs:continue
        if r.model.roles.get(layer)!='固定RDL' or ref not in r.model.ids:continue
        peers=by_ref[ref]
        sites=[(point,None,identity,scope) for point,identity,scope in seeds.get(ref,())]
        sites.extend((poly.representative_point(),poly,None,'box') for _,poly,_ in r.ordered_source_boxes.get(ref,()) if ref in r.box_refs)
        original=r.model.nodes[r.model.ids[ref]]['poly']
        moving=[v for v in r.vias_by_target.get(ref,()) if v['owner']>=0]
        net=r.model.nodes[r.model.ids[ref]]['net']
        fixed=[v for v in r.stays if v['net']==net and original.intersects(v['poly'])]
        complete=[e for e in peers if e['plan'] is not None]
        made=[]
        for point,box,identity,scope in sites:
            cancel_check()
            if box is None:
                if scope=='seed' and complete:continue
                targets=[(p,point if p.covers(point) else shapely.shortest_line(p,point).interpolate(0.))
                         for p in parts(original) if p.dwithin(point,r.tol*8)]
            else:
                any_crossed=any(e['plan'].route.intersection(box).length>r.tol for e in (*complete,*made))
                targets=[]
                for p in parts(original):
                    clipped=p.intersection(box)
                    if clipped.area<=r.tol*r.tol:continue
                    p_vias=[v['poly'] for v in (*moving,*fixed) if p.intersects(v['poly'])]
                    for comp in parts(clipped):
                        if comp.area<=r.tol*r.tol:continue
                        if any(e['plan'].route.intersection(comp).length>r.tol for e in (*complete,*made)):
                            continue
                        if any_crossed:
                            # When the box already crosses an existing route elsewhere,
                            # only spawn an extra floating route on a secondary component
                            # if it cleanly spans across a live branch (>=2 disjoint cut
                            # seams and no via-less dead-stub piece).
                            rem=p.difference(comp)
                            rem_parts=[g for g in parts(rem) if g.area>r.tol*r.tol]
                            if not rem_parts:continue
                            seam_parts=[g for g in shapely.get_parts(comp.boundary.intersection(rem.boundary.buffer(r.tol*2))) if g.length>r.tol*2]
                            seam_clusters=list(shapely.get_parts(shapely.union_all([g.buffer(r.tol*2) for g in seam_parts]))) if seam_parts else []
                            if len(seam_clusters)<2:continue
                            if p_vias and any(not any(rp.intersects(vp) for vp in p_vias) for rp in rem_parts):
                                continue
                        targets.append((p,comp.representative_point()))
            for source,site in targets:
                local=[v for v in moving if source.intersects(v['poly'])]
                local_fixed=[v for v in fixed if source.intersects(v['poly'])]
                if local:
                    owner=min(local,key=lambda v:v['poly'].distance(site))['owner']
                else:
                    owner=int(np.argmin(np.linalg.norm(r.model.bound.centers-np.asarray(site.coords[0]),axis=1)))
                token=('manual-floating-v126',r.model.data.geometry_id,ref,source.wkb,tuple(site.coords[0]),owner,
                       None if box is None else box.wkb,
                       tuple((v['key'],v['index'],v['owner']) for v in (*local,*local_fixed)),
                       _saved_routes(r.settings,ref))
                cached=r.geometry_pool.get(token)
                if cached is None:
                    plan=_make_plan(r,ref,source,site,local,local_fixed,owner,box)
                    r.geometry_pool.put(token,(plan,))
                else:plan=cached[0]
                if plan is None:continue
                plan=copy.copy(plan);plan.cache=dict(plan.cache)
                made.append(dict(layer=layer,index=index,owner=owner,refs=plan.refs,source=original,land=plan.land,
                                 net=net,mine=[v for v in local if v['owner']==owner],anchors=plan.anchors,plan=plan,
                                 graph_branch=True,orphan=False,alternate_path=True,warning='',manual_site_id=identity,
                                 moving_nominal=shapely.union_all(plan.terminal_vias[0]),fixed_nominal=shapely.union_all(plan.terminal_vias[1])))
        if made:
            by_ref[ref]=[dict(e,graph_branch=True) for e in complete]+made
    for ref in by_ref:output.extend(by_ref[ref])
    return output
