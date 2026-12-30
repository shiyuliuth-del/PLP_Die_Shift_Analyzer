"""Export only physical exterior/hole contours, classified A/B/C at the seams.

Internal partition faces are never entities. Open polylines end at identical
join coordinates, and their union must equal the final physical boundary.
"""
import hashlib
import math
import os
from pathlib import Path
import tempfile
from collections import Counter,defaultdict
from dataclasses import replace
from typing import NamedTuple
from .resources import cancel_check,parallel_iter,resource_profile,geometry_budget
import numpy as np
import shapely
from .dxf_export import PairWriter,_handles,_verify,polygon_entities,write_polygon
from . import dxf_document as doc
from .region_contract import (EXPORT_ROLES, PACKAGE_LAYER, PUBLIC_KIND, REFERENCE_LAYERS,
                              die_layer_name, overlapping_edges, public_layer_name,
                              region_layer_base, verify_written_contours)


def line_parts(g):
    # get_parts(Point) returns another Point object, not the same Python
    # instance. Identity-based recursion therefore never terminates at touches.
    pending=[g];out=[]
    while pending:
        item=pending.pop()
        if item is None or item.is_empty:continue
        if item.geom_type in ('LineString','LinearRing'):
            if item.length>0:out.append(shapely.LineString(item.coords))
        elif item.geom_type in ('MultiLineString','GeometryCollection'):
            pending.extend(item.geoms)
    return out


def joined_coordinates(lines):
    """Use one float coordinate for each shared seam node and keep paths open."""
    if not lines:return []
    largest=max(1.,max(float(np.max(abs(xy))) for _,xy in lines))
    epsilon=max(1e-10,float(np.spacing(largest))*8)
    pool={};exact={};out=[]
    def node(p):
        raw=(float(p[0]),float(p[1]));previous=exact.get(raw)
        if previous is not None:return previous
        x,y=raw;cx,cy=math.floor(x/epsilon),math.floor(y/epsilon)
        for dx in (-1,0,1):
            for dy in (-1,0,1):
                for q in pool.get((cx+dx,cy+dy),()):
                    if abs(q[0]-x)<=epsilon and abs(q[1]-y)<=epsilon:exact[raw]=q;return q
        pool.setdefault((cx,cy),[]).append(raw);exact[raw]=raw;return raw
    for name,points in lines:
        xy=np.asarray([node(p) for p in points])
        xy=xy[np.r_[True,np.any(xy[1:]!=xy[:-1],axis=1)]]
        if len(xy)<2:continue
        if np.array_equal(xy[0],xy[-1]):
            middle=(len(xy)-1)//2
            if middle>0:out.extend(((name,xy[:middle+1]),(name,xy[middle:])))
        else:out.append((name,xy))
    return out


def _edge_intervals(ring, policies, tolerance, amount):
    """Transfer a complete edge run to this output ring using its end nodes."""
    assignments=[]
    length=ring.length
    for line,kind,axes in policies:
        xy=np.asarray(line.coords)[[0,-1]]
        points=shapely.points([xy[0],line.interpolate(.5,normalized=True).coords[0],xy[1]])
        if not np.all(shapely.dwithin(ring,points,tolerance)):continue
        if amount and axes:
            # Preserve the direction of the actual join through compensation.
            # At terminal corners the bisector meets the compensated corner;
            # projecting perpendicular to one edge leaves an unrelated stub.
            for endpoint,axis in zip((0,2),axes):
                axis=np.asarray(axis);norm=np.linalg.norm(axis)
                if norm<=1e-12:continue
                p=np.asarray(points[endpoint].coords[0]);step=axis/norm*(abs(amount)*8+tolerance)
                hits=shapely.get_coordinates(ring.intersection(shapely.LineString([p-step,p+step])))
                if len(hits):points[endpoint]=shapely.Point(hits[np.argmin(np.linalg.norm(hits-p,axis=1))])
        first,middle,last=shapely.line_locate_point(ring,points)%length
        if (middle-first)%length>(last-first)%length:first,last=last,first
        if first<last:assignments.append((first,last,kind))
        elif last<first:assignments.extend(((first,length,kind),(0.,last,kind)))
    return assignments


def partition_ring(ring,masks,edge_policies=(),edge_tolerance=0.,amount=0.):
    """Partition original edges parametrically; never subtract rounded lines.

    GEOS line difference can lose a long, almost-collinear boundary when the
    polygon overlay rounds one endpoint by a few ULPs. All pieces below reuse
    points on the very same source edge, so A/B/C joins are identical by design.
    """
    xy=np.asarray(ring.coords)
    if all(g.is_empty for g in masks.values()) and not edge_policies:
        keep=np.r_[True,np.any(xy[1:]!=xy[:-1],axis=1)]
        pts=xy[keep]
        return [('B',pts)] if len(pts)>=2 else []
    vectors=np.diff(xy,axis=0);length2=np.sum(vectors*vectors,axis=1)
    good=length2>0;starts=xy[:-1][good];ends=xy[1:][good];vectors=vectors[good];length2=length2[good]
    segments=shapely.linestrings(np.stack([starts,ends],axis=1));breaks=[[0.,1.] for _ in segments]
    epsilon=max(1e-10,np.spacing(max(1.,float(np.max(abs(xy)))))*8)
    edge_tree=shapely.STRtree(segments)
    lengths=np.sqrt(length2);stations=np.r_[0.,np.cumsum(lengths)]
    assignments=_edge_intervals(ring,edge_policies,max(epsilon,edge_tolerance),amount) if edge_policies else ()
    for first,last,_ in assignments:
        for node in (first,last):
            i=int(np.searchsorted(stations,node,side='right')-1)
            if 0<=i<len(segments):
                amount=(node-stations[i])/lengths[i]
                if epsilon<node-stations[i]<lengths[i]-epsilon:breaks[i].append(amount)

    def add_breaks(i,points):
        values=np.clip((points-starts[i])@vectors[i]/length2[i],0,1)
        edge_epsilon=epsilon/np.sqrt(length2[i])
        values[values<edge_epsilon]=0.;values[values>1-edge_epsilon]=1.
        breaks[i].extend(values.tolist())

    for mask in masks.values():
        if mask.is_empty:continue
        shapely.prepare(mask)
        hit_idx=np.flatnonzero(shapely.intersects(segments,mask))
        # Segments fully covered by mask never cross its boundary and need no split.
        partial=hit_idx[~shapely.covers(mask,segments[hit_idx])]
        intersections=shapely.intersection(segments[partial],mask)
        for i,g in zip(partial,intersections):
            add_breaks(i,shapely.get_coordinates(g))
        # An overlay can round the two material seam endpoints to the outside
        # of a long source edge. Intersect then sees only part of that edge,
        # or none of it. Project nearby endpoints onto the original edge,
        # without buffering the outline or emitting any interior line.
        nodes=shapely.get_coordinates(mask)
        point_ids,edge_ids=edge_tree.query(shapely.points(nodes),predicate='dwithin',distance=epsilon)
        if len(edge_ids):
            order=np.argsort(edge_ids)
            edges,starts_at=np.unique(edge_ids[order],return_index=True)
            for edge,first,last in zip(edges,starts_at,np.r_[starts_at[1:],len(order)]):
                add_breaks(edge,nodes[point_ids[order[first:last]]])
    records=[];centers=[];center_stations=[]
    for i,(p,q,v,ts) in enumerate(zip(starts,ends,vectors,breaks)):
        ts=np.unique(ts)
        ts=ts[np.r_[True,np.diff(ts)*np.linalg.norm(v)>epsilon]]
        pts=p+ts[:,None]*v;pts[0]=p
        if len(pts)==1:pts=np.array([p,q]);ts=np.array([0.,1.])
        else:pts[-1]=q
        for j,(a,b) in enumerate(zip(pts[:-1],pts[1:])):
            if np.array_equal(a,b):continue
            records.append((a,b));centers.append((a+b)/2)
            if assignments:center_stations.append(stations[i]+(ts[j]+ts[j+1])*.5*lengths[i])
    points=shapely.points(centers);kinds=np.full(len(records),'B',dtype=object)
    # Apply moving per-DIE masks first, then deformation 'A' last so transition seams take precedence.
    ordered_keys=[k for k in sorted(masks) if k!='A']
    if 'A' in masks:ordered_keys.append('A')
    for kind in ordered_keys:
        if not masks[kind].is_empty:
            shapely.prepare(masks[kind])
            covered=shapely.covers(masks[kind],points)
            near=~covered
            if np.any(near):covered[near]=shapely.dwithin(masks[kind],points[near],epsilon)
            kinds[covered]=kind
    if assignments:
        center_stations=np.asarray(center_stations)
        for first,last,kind in assignments:
            kinds[(center_stations>=first)&(center_stations<last)]=kind
    groups=[]
    for kind,(a,b) in zip(kinds,records):
        if groups and groups[-1][0]==kind and np.array_equal(groups[-1][1][-1],a):groups[-1][1].append(b)
        else:groups.append((str(kind),[a,b]))
    if len(groups)>1 and groups[0][0]==groups[-1][0] and np.array_equal(groups[-1][1][-1],groups[0][1][0]):
        groups[0]=(groups[0][0],groups[-1][1]+groups[0][1][1:]);groups.pop()
    output=[(kind,np.asarray(points)) for kind,points in groups]
    # A ring has been partitioned, not offset, simplified or artificially capped.
    total=sum(float(np.linalg.norm(np.diff(points,axis=0),axis=1).sum()) for _,points in output)
    if abs(total-float(ring.length))>max(1e-8,float(ring.length)*1e-10):
        raise ValueError('动静区轮廓长度不守恒，未写入目标文件')
    return output


class ContourGroup(NamedTuple):
    layer: str
    paths: list[np.ndarray]
    closed: bool = False


def _resolve_piece_die(piece):
    die=piece.get('die')
    if die is not None and int(die)>=0:return int(die)
    return 0


def _block_geom(block, use_live):
    geom=block.get('geometry') if use_live else None
    return geom if geom is not None else block['nominal']


def _merge_die_masks(c_masks, owner, geom):
    if geom is None or geom.is_empty:return
    existing=c_masks.get(owner)
    c_masks[owner]=geom if existing is None or existing.is_empty else shapely.union_all([existing,geom])


def _subtract_from_die_masks(c_masks, geom, *, skip=None):
    if geom is None or geom.is_empty:return
    for d in list(c_masks):
        if d==skip or c_masks[d].is_empty:continue
        c_masks[d]=c_masks[d].difference(geom)


def layer_contours(task):
    key,raw,rows,between,role,options,amount,dbu,minimum_edge,*extra=task;cancel_check()
    endpoint=extra[0] if extra else ()
    polygons=[p for blob in raw for p in shapely.get_parts(shapely.from_wkb(blob)) if not p.is_empty]
    if any(p.geom_type!='Polygon' or not p.is_valid for p in polygons):raise ValueError(f'图层 {key} 的输出几何无效')
    inputs=len(polygons)
    nominal=shapely.union_all(polygons) if amount else None
    if amount and not nominal.is_empty:
        from .output_compensation import sized
        from .short_edges import contract
        adjusted,=sized([(nominal,)],amount,dbu)
        adjusted=contract(adjusted,minimum_edge)
        polygons=[p for p in shapely.get_parts(adjusted) if not p.is_empty]

    polygons=list(shapely.get_parts(shapely.union_all(polygons)))
    base='L'+key.replace('/','_D');groups=[]
    # Unresolved rectangles are diagnostic artwork. They cannot define a _C
    # slice or leave a foreign-classification fragment on the source ring.
    resolved=[q for q in rows if not q.get('box_invalid')]
    resolved_refs={(q.get('layer'),q.get('index')) for q in resolved if q.get('index') is not None}
    invalid_refs={(q.get('layer'),q.get('index')) for q in rows if q.get('box_invalid') and q.get('index') is not None}-resolved_refs
    if invalid_refs:
        between=[b for b in between if b.get('ref') not in invalid_refs]
        endpoint=[b for b in endpoint if b.get('ref') not in invalid_refs]
    a_mask=shapely.union_all([q['regions']['A'] for q in resolved if not q['regions']['A'].is_empty])
    c_lists=defaultdict(list)
    for q in resolved:
        c_geom=q['regions']['C']
        if c_geom is not None and not c_geom.is_empty:
            c_lists[_resolve_piece_die(q)].append(c_geom)
    c_masks={d:shapely.union_all(geoms) for d,geoms in c_lists.items()}
    from .between_motion import STATIONARY,parse_die_mode
    edge_runs={}
    for q in resolved:
        q_die=_resolve_piece_die(q)
        for edge in q.get('hinge_edges',()):
            if edge.get('mode') is not None:
                edge_runs[edge['id']]=(edge,q_die)
    # Apply the policy to the full run on the output outline and add nodes at
    # its two ends. A buffered run would introduce false short layer changes
    # on an adjacent edge at a terminal corner.
    def _edge_kind(edge,q_die):
        if edge['mode']==STATIONARY:return 'B'
        d=parse_die_mode(edge['mode'])
        if d is not None:return f'C:{int(d)}'
        if not edge.get('moves'):return 'B'
        d=edge.get('owner')
        if d is None or int(d)<0:d=q_die
        return f'C:{int(d)}'
    use_live=any(q.get('nominal_regions') is not None
                 and ((q['regions']['C'] is not q['nominal_regions']['C'] and not q['regions']['C'].equals(q['nominal_regions']['C']))
                      or (q['regions']['A'] is not q['nominal_regions']['A'] and not q['regions']['A'].equals(q['nominal_regions']['A'])))
                 for q in resolved)
    edge_policies=tuple((_block_geom(edge,use_live),_edge_kind(edge,q_die),edge.get('endpoint_axes'))
                        for edge,q_die in edge_runs.values())
    def _apply_between(blocks):
        nonlocal a_mask
        if not blocks:return
        middle=shapely.union_all([g for block in blocks if not (g:=_block_geom(block,use_live)).is_empty])
        stationary=shapely.union_all([g for block in blocks if block['mode']==STATIONARY and not (g:=_block_geom(block,use_live)).is_empty])
        _subtract_from_die_masks(c_masks,middle)
        for block in blocks:
            b_geom=_block_geom(block,use_live)
            if block['mode']==STATIONARY or b_geom.is_empty:continue
            die_m=parse_die_mode(block['mode'])
            is_moving=(die_m is not None) or ((not block.get('floating') and block['mode']=='max') or bool(block.get('moves')))
            if not is_moving:continue
            if die_m is not None:
                owner_d=die_m
            elif block.get('owner') is not None and int(block['owner'])>=0:
                owner_d=int(block['owner'])
            else:
                ref_q=min((q for q in resolved if (q.get('layer'),q.get('index'))==block.get('ref')),
                          key=lambda q:q['regions']['A'].distance(b_geom),default=None)
                owner_d=_resolve_piece_die(ref_q) if ref_q is not None else 0
            _subtract_from_die_masks(c_masks,b_geom,skip=owner_d)
            _merge_die_masks(c_masks,owner_d,b_geom)
        if not stationary.is_empty:
            if not a_mask.is_empty:a_mask=a_mask.difference(stationary)
            _subtract_from_die_masks(c_masks,stationary)
    def _apply_endpoint(blocks, is_custom):
        nonlocal a_mask
        for b in blocks:
            b_geom=_block_geom(b,use_live)
            if b_geom.is_empty:continue
            if b['mode']=='follow':
                owner_d=int(b['owner']) if b.get('owner') is not None and int(b['owner'])>=0 else 0
                _subtract_from_die_masks(c_masks,b_geom,skip=owner_d)
                _merge_die_masks(c_masks,owner_d,b_geom)
            elif b['mode']==STATIONARY and (is_custom or b.get('kind')=='moving'):
                if not a_mask.is_empty:a_mask=a_mask.difference(b_geom)
                _subtract_from_die_masks(c_masks,b_geom)
    # Apply strict precedence: non-custom between -> non-custom endpoint ->
    # explicit user custom between -> explicit user custom endpoint.
    _apply_between([b for b in between if not b.get('custom')])
    _apply_endpoint([b for b in endpoint if not b.get('custom')],False)
    _apply_between([b for b in between if b.get('custom')])
    _apply_endpoint([b for b in endpoint if b.get('custom')],True)
    # A transition face owns all its material. Remove coincident motion masks
    # before projecting seams into the compensation collar.
    if not a_mask.is_empty:
        _subtract_from_die_masks(c_masks,a_mask)
    # Keep per-DIE masks strictly pairwise disjoint.
    seen_moving=shapely.Polygon()
    masks={'A':a_mask}
    for d in sorted(c_masks):
        g=c_masks[d]
        if g.is_empty:continue
        if not seen_moving.is_empty:g=g.difference(seen_moving)
        if not g.is_empty:
            masks[f'C:{d}']=g
            seen_moving=g if seen_moving.is_empty else shapely.union_all([seen_moving,g])
    if amount>0 and polygons:
        from .output_compensation import extended_masks
        masks=extended_masks(nominal,shapely.union_all(polygons),masks,amount,dbu)
    trees={kind:shapely.STRtree(shapely.get_parts(g)) for kind,g in masks.items()}
    for polygon in polygons:
        cancel_check()
        local={kind:shapely.union_all(tree.geometries[tree.query(polygon,predicate='intersects')]) for kind,tree in trees.items()}
        assigned=[]
        for ring in (polygon.exterior,*polygon.interiors):
            assigned.extend((kind,xy * options.scale) for kind,xy in partition_ring(ring,local,edge_policies,abs(amount)*2+dbu*.01,amount))
        by_layer=defaultdict(list)
        degrees=defaultdict(int)
        for kind,xy in joined_coordinates(assigned):
            by_layer[public_layer_name(base,kind)].append(xy)
            degrees[tuple(xy[0])]+=1
            degrees[tuple(xy[-1])]+=1
        if any(degree % 2 for degree in degrees.values()):
            raise ValueError(f'图层 {key} 的ABC源轮廓未闭合')
        groups.extend(ContourGroup(name,paths) for name,paths in sorted(by_layer.items()))
    return groups,inputs,len(polygons)


def _exclusive_outlines(groups):
    """Preserve the union of outlines, emitting each coincident interval once."""
    groups=sorted(groups,key=lambda q:not q.closed)
    # Deduplicate identical full reference loops without merging or splitting them.
    records=[];seen=defaultdict(list)
    for group_index,group in enumerate(groups):
        for path in group.paths:
            if group.closed:
                ring=shapely.LinearRing(path)
                key=group.layer,ring.bounds
                if any(ring.equals(previous) for previous in seen[key]):continue
                seen[key].append(ring)
            records.append((group_index,path))
    if not records:return [],set()
    sizes=np.array([len(path)-1 for _,path in records])
    offsets=np.r_[0,np.cumsum(sizes)]
    edges=shapely.linestrings(np.concatenate([np.stack((p[:-1],p[1:]),axis=1) for _,p in records]))
    owners=np.repeat(np.array([i for i,_ in records]),sizes)
    removed=defaultdict(list)
    for _,edge,overlap in overlapping_edges(edges):
        if groups[owners[edge]].closed:
            raise ValueError('参考边框之间有重叠，无法同时保持完整独立闭合和无重叠')
        removed[edge].append(overlap)
    paths=defaultdict(list);shared=set()
    for n,(owner,path) in enumerate(records):
        cut_edges=[j for j in range(offsets[n],offsets[n+1]) if j in removed]
        if not cut_edges:
            paths[owner].append(path)
            continue
        shared.add(region_layer_base(groups[owner].layer))
        start=offsets[n]
        pieces=[]
        for j in cut_edges:
            if j>start:
                pieces.append(path[start-offsets[n]:j-offsets[n]+1])
            edge=edges[j]
            remainder=edge.difference(shapely.union_all(removed[j]))
            intervals=line_parts(remainder)
            for line in sorted(intervals,key=lambda g:min(edge.project(shapely.Point(g.coords[i])) for i in (0,-1))):
                xy=np.asarray(line.coords)
                if edge.project(shapely.Point(xy[0]))>edge.project(shapely.Point(xy[-1])):xy=xy[::-1]
                pieces.append(xy)
            start=j+1
        if start<offsets[n+1]:
            pieces.append(path[start-offsets[n]:])
        joined=[]
        for xy in pieces:
            if joined and np.array_equal(joined[-1][-1],xy[0]):
                joined[-1]=np.concatenate((joined[-1],xy[1:]))
            else:joined.append(xy)
        paths[owner].extend(joined)
    return [group._replace(paths=paths[i]) for i,group in enumerate(groups) if paths[i]],shared


def _join_block_paths(paths):
    """Join endpoint-touching polylines within one block at degree-2 nodes."""
    if len(paths)<2:return list(paths)
    cleaned=[]
    for xy in paths:
        arr=np.asarray(xy,float)
        if len(arr)>=2:cleaned.append(arr)
    if len(cleaned)<2:return cleaned
    adj=defaultdict(list)
    for idx,xy in enumerate(cleaned):
        u,v=tuple(xy[0]),tuple(xy[-1])
        adj[u].append((idx,0))
        if u!=v:adj[v].append((idx,1))
    used=[False]*len(cleaned)
    out=[]
    def walk(start_idx,start_end):
        used[start_idx]=True
        pts=cleaned[start_idx] if start_end==0 else cleaned[start_idx][::-1]
        chain=[pts]
        while True:
            tail=tuple(chain[-1][-1])
            head=tuple(chain[0][0])
            if tail==head:break
            incident=adj[tail]
            if len(incident)!=2:break
            nxt=next((item for item in incident if not used[item[0]]),None)
            if nxt is None:break
            idx,end=nxt
            used[idx]=True
            seg=cleaned[idx] if end==0 else cleaned[idx][::-1]
            chain.append(seg[1:])
        merged=np.concatenate(chain,axis=0)
        merged=merged[np.r_[True,np.any(merged[1:]!=merged[:-1],axis=1)]]
        return merged
    # First walk open chains from every non-degree-2 vertex.
    for node,incident in adj.items():
        if len(incident)==2:continue
        for idx,end in incident:
            if not used[idx]:out.append(walk(idx,end))
    # Then walk any remaining closed degree-2 cycles.
    for idx in range(len(cleaned)):
        if not used[idx]:out.append(walk(idx,0))
    return out


def _pkg_reference_groups(pkg_entries,options,dbu,minimum_edge):
    """Merge all package-border layers (with per-layer compensation) into clean PKG_REF contours."""
    from .output_compensation import sized
    from .short_edges import contract
    merged_polys=[];inputs=0
    for key,raw,amount in pkg_entries:
        cancel_check()
        polygons=[p for blob in raw for p in shapely.get_parts(shapely.from_wkb(blob)) if not p.is_empty]
        if any(p.geom_type!='Polygon' or not p.is_valid for p in polygons):
            raise ValueError(f'图层 {key} 的输出几何无效')
        inputs+=len(polygons)
        if amount and polygons:
            nominal=shapely.union_all(polygons)
            if not nominal.is_empty:
                adjusted,=sized([(nominal,)],amount,dbu)
                adjusted=contract(adjusted,minimum_edge)
                polygons=[p for p in shapely.get_parts(adjusted) if p.geom_type=='Polygon' and not p.is_empty]
        merged_polys.extend(polygons)
    if not merged_polys:
        return [],inputs,0
    unioned=shapely.union_all(merged_polys)
    if not unioned.is_valid:
        unioned=unioned.buffer(0)
    out_polys=[p for p in shapely.get_parts(unioned) if p.geom_type=='Polygon' and not p.is_empty]
    groups=[ContourGroup(PACKAGE_LAYER,[np.asarray(ring.coords)*options.scale for ring in (p.exterior,*p.interiors)],True)
            for p in out_polys]
    return groups,inputs,len(groups)


def _die_reference_groups(die_entries,options,dbu,minimum_edge,*,die_centroids=None):
    """Split all chip borders across chip layers into DIE1, DIE2, ... matching build_case order."""
    from .output_compensation import sized
    from .short_edges import contract
    unique=[];inputs=0;eps_area=max(float(dbu)**2,1e-8)
    for key,raw,amount in die_entries:
        cancel_check()
        polygons=[p for blob in raw for p in shapely.get_parts(shapely.from_wkb(blob)) if not p.is_empty]
        if any(p.geom_type!='Polygon' or not p.is_valid for p in polygons):
            raise ValueError(f'图层 {key} 的输出几何无效')
        inputs+=len(polygons)
        for poly in polygons:
            if any(poly.equals(prev) or poly.symmetric_difference(prev).area<=eps_area for prev,_ in unique):continue
            unique.append((poly,amount))
    unique.sort(key=lambda item:(item[0].centroid.x,item[0].centroid.y))
    assigned_indices=list(range(len(unique)))
    if die_centroids and len(die_centroids)>=len(unique):
        # Preserve canonical DIE numbering even when only a subset of chip-border layers is exported.
        used_idx=set()
        mapped=[]
        ok=True
        for poly,_ in unique:
            cx,cy=poly.centroid.x,poly.centroid.y
            candidates=[(math.hypot(cx-rx,cy-ry),ri) for ri,(rx,ry) in enumerate(die_centroids) if ri not in used_idx]
            if not candidates:ok=False;break
            dist,best=min(candidates)
            if dist>max(1.,poly.length*1e-4):ok=False;break
            used_idx.add(best);mapped.append(best)
        if ok:assigned_indices=mapped
    groups=[];merged=0
    for die_idx,(poly,amount) in zip(assigned_indices,unique):
        cancel_check()
        layer=die_layer_name(die_idx)
        if amount:
            adjusted,=sized([(poly,)],amount,dbu)
            adjusted=contract(adjusted,minimum_edge)
            out_polys=[p for p in shapely.get_parts(adjusted) if not p.is_empty]
        else:
            out_polys=[poly]
        merged+=len(out_polys)
        for p in out_polys:
            groups.append(ContourGroup(layer,[np.asarray(ring.coords)*options.scale for ring in (p.exterior,*p.interiors)],True))
    return groups,inputs,merged


def _prepare(snapshot,reconstruction,roles,options,progress,compensation=None,dbu=.001):
    tasks=[];die_entries=[];pkg_entries=[]
    compensation=compensation or {}
    pieces=defaultdict(list);between=defaultdict(list);endpoint=defaultdict(list)
    for piece in reconstruction.get('pieces',()):pieces[piece['layer']].append(piece)
    for block in reconstruction.get('between_blocks',()):between[block['ref'][0]].append(block)
    for block in reconstruction.get('endpoint_blocks',()):endpoint[block['ref'][0]].append(block)
    for key,raw in snapshot.layers.items():
        role=roles.get(key)
        if role=='芯片边框':
            amount=round(compensation.get(key,0.)/dbu)*dbu
            die_entries.append((key,raw,amount))
        elif role=='封装边框':
            amount=round(compensation.get(key,0.)/dbu)*dbu
            pkg_entries.append((key,raw,amount))
    for key,raw in sorted(snapshot.layers.items()):
        role=roles.get(key)
        if role in EXPORT_ROLES and role not in ('芯片边框','封装边框'):
            amount=round(compensation.get(key,0.)/dbu)*dbu
            tasks.append((key,raw,pieces[key],between[key],role,
                          options,amount,dbu,snapshot.minimum_edge_um,endpoint[key]))
    profile=resource_profile()
    largest=max((sum(map(len,task[1])) for task in tasks),default=1)
    profile=dict(profile,workers=min(len(tasks) or 1,geometry_budget(profile,largest)))
    groups=[];inputs=merged=0
    if pkg_entries:
        pkg_groups,pi,pm=_pkg_reference_groups(pkg_entries,options,dbu,snapshot.minimum_edge_um)
        groups.extend(pkg_groups);inputs+=pi;merged+=pm
    if die_entries:
        die_groups,di,dm=_die_reference_groups(die_entries,options,dbu,snapshot.minimum_edge_um,
                                               die_centroids=reconstruction.get('die_centroids'))
        groups.extend(die_groups);inputs+=di;merged+=dm
    for n,(rows,i,m) in enumerate(parallel_iter(layer_contours,tasks,profile)):
        groups.extend(rows);inputs+=i;merged+=m
        if progress:progress(round(55*(n+1)/max(1,len(tasks))),f'拆分真实轮廓：{tasks[n][0]}')
    if progress:progress(56,'去除完全及局部重叠的轮廓线段')
    groups,shared=_exclusive_outlines(groups)
    if getattr(options,'region_auto_join',False):
        groups=[group if group.closed else group._replace(paths=_join_block_paths(group.paths)) for group in groups]
    return groups,shared,inputs,merged


def contours(snapshot,reconstruction,roles,options,progress=lambda *_:None,*,compensation=None,dbu=.001):
    groups,_,inputs,merged=_prepare(snapshot,reconstruction,roles,options,progress,compensation,dbu)
    return [(q.layer,xy) for q in groups for xy in q.paths],inputs,merged


def write_regions(snapshot,reconstruction,roles,path,progress=lambda *_:None,*,settings=None,compensation=None,dbu=.001,edit_metadata=None,include_other=False):
    from .dxf_settings import DxfSettings
    options=settings or DxfSettings();path=Path(path)
    groups,shared,inputs,merged=_prepare(snapshot,reconstruction,roles,options,progress,compensation,dbu)
    tolerance=float(getattr(options,'straighten_tolerance_deg',0.) or 0.)
    straightened=0
    if getattr(options,'straighten_vertices',False) and tolerance>0.:
        from .dxf_straighten import straighten_groups
        groups,straightened=straighten_groups(groups,tolerance)
    from .layer_roles import EXPORT_ONLY
    extra_layers={k:v for k,v in snapshot.layers.items()
                  if roles.get(k)==EXPORT_ONLY or (include_other and roles.get(k) not in EXPORT_ROLES)}
    from .dxf_export import text_entities,write_text
    labels=list(text_entities(snapshot,options))
    extra=[]
    if extra_layers:
        from .output_compensation import compensate_snapshot
        from .dxf_prepare import prepare
        if progress:progress(58,'准备一并导出的DXF图层')
        extra_snapshot=compensate_snapshot(replace(snapshot,layers=extra_layers),compensation or {},dbu)
        extra_stats={}
        prepared,source_count,merged_count=prepare(extra_snapshot,options,None,extra_stats)
        straightened+=extra_stats.get('straightened',0)
        extra=list(polygon_entities(prepared,options))
        inputs+=source_count;merged+=merged_count
    if not groups and not extra and not labels:raise ValueError('当前没有可导出的有效轮廓')
    blocks=[];references=[];names=set();lo=np.array([np.inf,np.inf]);hi=-lo
    count=0
    for i,(layer,paths,closed) in enumerate(groups):
        names.add(layer)
        for xy in paths:
            lo=np.minimum(lo,xy.min(axis=0));hi=np.maximum(hi,xy.max(axis=0))
            count+=1
        if closed:references.extend((layer,xy[:-1]) for xy in paths)
        else:blocks.append(dict(name=f'RDL_{i+1}',layer=layer,outlines=paths))
    for entity in extra:
        names.add(entity.layer)
        bounds=entity.bounds
        lo=np.minimum(lo,bounds[:2]);hi=np.maximum(hi,bounds[2:])
    standard_entities=Counter((entity.layer,entity.kind) for entity in extra)
    for layer,_,x,y,*_ in labels:
        names.add(layer);lo=np.minimum(lo,(x,y));hi=np.maximum(hi,(x,y))
        standard_entities[layer,'TEXT']+=1
    extent=np.r_[lo,hi];layers=[dict(encoded_name=n,color=7) for n in sorted(names|{'0'})]
    handles,entities=_handles(layers,len(references)+len(extra)+len(labels),blocks)
    fd,temp=tempfile.mkstemp(prefix='.die-shift-regions-',suffix='.dxf',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='ascii',newline='') as stream:
            w=PairWriter(stream);doc._write_header(w,handles,extent,int(bool(extra) and options.show_fill))
            if edit_metadata is not None:
                from .region_import import portable_sections,write_metadata
                sections=portable_sections(reconstruction,set(snapshot.layers),compensation or {},dbu)
                write_metadata(w,groups,dict(edit_metadata,sections=sections))
            doc._write_classes(w)
            doc._write_tables(w,handles,layers,extent,blocks);doc._write_blocks(w,handles,blocks)
            w.extend(((0,'SECTION'),(2,'ENTITIES')))
            for (layer,xy),handle in zip(references,entities):
                cancel_check()
                doc._write_outline(w,dict(vertices=xy),layer,handle,handles['block_record_model'])
            for entity,handle in zip(extra,entities[len(references):]):
                cancel_check()
                write_polygon(w,entity,handle,handles['block_record_model'])
            for label,handle in zip(labels,entities[len(references)+len(extra):]):
                write_text(w,label,handle,handles['block_record_model'])
            for i,block in enumerate(blocks):
                cancel_check()
                doc._write_insert(w,block,handles['block_record_model'])
                if progress and i%128==0:progress(65+round(25*i/len(blocks)),'写出按源图形和图层分组的CAD块')
            w.add(0,'ENDSEC');doc._write_objects(w,handles);w.flush();stream.flush();os.fsync(stream.fileno())
        count+=len(extra)
        _,digest_hex=_verify(temp,count+len(labels),extent,return_sha256=True)
        if progress:progress(92,'回读核对CAD块、闭合与重复轮廓')
        topology=verify_written_contours(temp,expected_blocks=blocks,expected_references=references,shared_layers=shared,
                                        allow_closed_blocks=bool(getattr(options,'region_auto_join',False)),expected_standard=standard_entities)
        cancel_check()
        os.replace(temp,path)
    finally:
        if os.path.exists(temp):os.unlink(temp)
    if progress:progress(100,'动静区DXF输出完成')
    return dict(path=str(path),polygons=count,layers=len(names),sha256=digest_hex,ignored=snapshot.ignored_count,
                input_polygons=inputs,merged_polygons=merged,flattened=True,merge_layers=True,scale=options.scale,regions=True,topology=topology,
                straightened=straightened,straighten_tolerance_deg=tolerance,
                extra_layers=len({entity.layer for entity in extra}),
                arcs=sum(arc is not None for entity in extra for arc in entity.arcs),
                unresolved_regions=sum(not q.get('valid',True) for q in reconstruction.get('pieces',())))
