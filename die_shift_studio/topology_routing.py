"""Final electrical guard and bounded connected routing of actual copper.

Width/enclosure are soft repair targets; distinct nets, physical via bodies,
connected components and holes are hard constraints. No warning artwork is
ever used as fabricated copper.
"""
import math
import numpy as np
import shapely
from .resources import cancel_check
from .reconstruction_route import parts, union_region_masks
from .routing_quality import Landing,pad_loss


def signature(g):
    polygons=parts(g)
    return len(polygons),sum(len(p.interiors) for p in polygons)


def failure_message(rows):
    details='；'.join(f'{layer} #{index+1}：{reason}' for (layer,index),reason in rows[:8])
    return '当前姿态无法生成保持电连接、原拓扑且无异网接触的完整图形，未提交该结果为完整制造图；诊断预览显示失败位置。'+details


def covers_ports(g,ports,tol):
    # Full enclosure is a process rule. Electrical continuity requires a real
    # positive-area contact, not merely coincident boundaries or a marker line.
    if not len(ports):return True
    ports=np.asarray(ports,dtype=object)
    # Exact containment is common; calculate overlaps only at partially
    # enclosed or missing ports. Tiny whole ports still need the area test.
    inside=shapely.covers(g,ports)&(shapely.area(ports)>tol*tol)
    return bool(np.all(shapely.area(shapely.intersection(g,ports[~inside]))>tol*tol))


def separate_pair(a,b,source_a,source_b,ports_a,ports_b,tol,space=0.,protected=((),()),*,linear=False):
    """Share the overlap corridor; clipping only one pad can be impossible."""
    from .native_backend import geometry
    overlap=a.intersection(b)
    if overlap.is_empty:return a,b
    location=max(shapely.get_parts(overlap),key=lambda g:g.area+tol*g.length).representative_point()
    center=np.asarray(location.coords[0]);directions=[]
    if ports_a and ports_b:
        pa=min(ports_a,key=lambda g:g.distance(location));pb=min(ports_b,key=lambda g:g.distance(location))
        directions.append(np.asarray(pb.centroid.coords[0])-np.asarray(pa.centroid.coords[0]))
    from shapely.ops import nearest_points
    pa=nearest_points(source_a,location)[0];pb=nearest_points(source_b,location)[0]
    directions.append(np.asarray(pb.coords[0])-np.asarray(pa.coords[0]))
    directions.extend((np.array([1.,0.]),np.array([0.,1.])))
    rect=shapely.get_coordinates(shapely.minimum_rotated_rectangle(overlap))
    if len(rect)>2:directions.extend(np.diff(rect,axis=0)[:2])
    gap=max(tol*8,space);size=a.length+b.length+1
    patch=overlap.buffer(gap+tol*8,quad_segs=4,join_style='mitre' if linear else 'round');best=None
    expected_a,expected_b=signature(source_a),signature(source_b)
    area_a,area_b=a.area,b.area
    span=np.sqrt(max(overlap.area,tol*tol))
    def valid_side(copper,expected,ports,foreign_ports):
        return (not copper.is_empty and copper.is_valid and signature(copper)==expected
                and covers_ports(copper,ports,tol) and not any(copper.intersects(p) for p in foreign_ports))
    for normal in directions:
        length=np.linalg.norm(normal)
        if length<=tol:continue
        for sign in (-1.,1.):
            n=normal/length*sign;u=np.array([-n[1],n[0]])
            for shift in (0.,-.2,.2):
                cancel_check()
                c=center+shift*span*n
                edge0=c-n*gap/2;edge1=c+n*gap/2
                ha=shapely.Polygon([edge0-u*size,edge0+u*size,edge0+u*size-n*size,edge0-u*size-n*size])
                ga=geometry('subtract',a,tol,other=shapely.difference(patch,ha,grid_size=tol))
                if not valid_side(ga,expected_a,ports_a,ports_b):continue
                hb=shapely.Polygon([edge1-u*size,edge1+u*size,edge1+u*size+n*size,edge1-u*size+n*size])
                gb=geometry('subtract',b,tol,other=shapely.difference(patch,hb,grid_size=tol))
                if valid_side(gb,expected_b,ports_b,ports_a) and not ga.intersects(gb):
                    removed=max((area_a-ga.area)/max(area_a,tol*tol),(area_b-gb.area)/max(area_b,tol*tol))
                    # Pad loss is nonnegative. An incumbent with intact pads
                    # wins ties, so this candidate cannot improve its score.
                    if best is not None and best[0][0]==0 and removed>=best[0][2]:continue
                    loss_a,loss_b=pad_loss(ga,protected[0],tol),pad_loss(gb,protected[1],tol)
                    score=(loss_a+loss_b,max(loss_a,loss_b),removed)
                    if best is None or score<best[0]:best=(score,ga,gb)
    return None if best is None else best[1:]


def weld_interfaces(geometry,expected,tol):
    """Create actual copper at sub-grid seams before trying a new route."""
    components=parts(geometry)
    if len(components)<=expected[0]:return None
    tree=shapely.STRtree(components)
    i,j=tree.query(components,predicate='dwithin',distance=2*tol)
    patches=[]
    for a,b in zip(i,j):
        if b<=a:continue
        # Add only the strip jointly adjacent to both existing components.
        # Buffer-and-close of the complete copper would also change remote edges.
        l,r=components[a],components[b]
        shared=l.buffer(tol*2,quad_segs=2).intersection(r.buffer(tol*2,quad_segs=2))
        if shared.area>tol*tol:patches.append(shared)
    if not patches:return None
    candidate=shapely.union_all([geometry,*patches],grid_size=tol)
    if candidate.is_valid and signature(candidate)==expected:return candidate
    return None


def connected_candidate(source,current,ports,obstacles,board,width,tol,space=0.,*,require_full=False,reroute=True,linear=False):
    """Clip foreign copper, then join separated material through real free space."""
    expected=signature(source);gap=max(tol*4,space)
    allowed_board=board.buffer(tol) if board is not None else None
    join_style='mitre' if linear else 'round'
    forbidden=obstacles.buffer(gap,quad_segs=4,join_style=join_style) if not obstacles.is_empty else obstacles
    if require_full:
        if any(p.intersection(forbidden).area>p.length*tol for p in ports):return None
        if board is not None and pad_loss(board,ports,tol)>0.:return None
    elif any(p.difference(forbidden).area<=tol*tol for p in ports):return None
    def covers(geometry):
        return pad_loss(geometry,ports,tol)==0. if require_full else covers_ports(geometry,ports,tol)
    if (current.is_valid and signature(current)==expected and covers(current)
        and not current.intersects(obstacles) and (allowed_board is None or allowed_board.covers(current))):return current
    # Precision reduction can leave zero-area strands alongside valid copper.
    # Keep them out of polygon overlays. Obstacles retain their full buffer.
    full=shapely.union_all([current,*ports],grid_size=tol)
    if full.geom_type not in ('Polygon','MultiPolygon'):
        faces=parts(full)
        full=shapely.union_all(faces,grid_size=tol) if faces else shapely.Polygon()
    if not forbidden.is_empty:full=full.difference(forbidden,grid_size=tol)
    if full.geom_type=='GeometryCollection':full=shapely.union_all(parts(full))
    if board is not None:full=full.intersection(board,grid_size=tol)
    full=shapely.union_all(parts(shapely.make_valid(full)),grid_size=tol)
    if not covers(full):return None
    if expected[0]==1 and len(parts(full))>1:
        # A clipped sliver that carries no part of any requested terminal is
        # not another endpoint. Start with the anchored material if coverage
        # is unchanged; do not spend a route search reconnecting scraps.
        components=parts(full)
        fragment_limit=min(width*width,full.area*.005)
        anchored=[g for g in components if g.area>fragment_limit or any(g.intersects(p) for p in ports)]
        if anchored and len(anchored)<len(components):
            cleaned=shapely.union_all(anchored,grid_size=tol)
            if covers(cleaned):full=cleaned
    # A new hole inside originally solid copper may be a folded overlap. Fill
    # it only if the area contains no foreign net or other hard obstacle.
    if expected[1]==0:
        fills=[shapely.Polygon(h) for p in parts(full) for h in p.interiors]
        if fills and all(not h.intersects(forbidden) for h in fills):full=shapely.union_all([full,*fills],grid_size=tol)
    def acceptable(g):
        return (not g.is_empty and g.is_valid and signature(g)==expected and covers(g)
                and not g.intersects(obstacles) and (allowed_board is None or allowed_board.covers(g)))
    if acceptable(full):return full
    welded=weld_interfaces(full,expected,tol)
    if welded is not None and acceptable(welded):return welded
    # Keep every material component and its terminal identity. A connector is
    # accepted only when it decreases the component count without adding holes.
    if not reroute or len(parts(full))<=expected[0] or expected[0]!=1:return None
    bounds=shapely.union_all([source,full]).bounds
    for padding in (max(width*2,tol*16),max(width*8,tol*32)):
        region=shapely.box(bounds[0]-padding,bounds[1]-padding,bounds[2]+padding,bounds[3]+padding)
        if board is not None:region=region.intersection(board)
        free=shapely.difference(region,forbidden,grid_size=tol);working=full
        cores={}
        for _ in range(max(1,len(parts(full))-1)):
            cancel_check();components=parts(working)
            if len(components)==1:break
            pairs=sorted((a.distance(b),i,j) for i,a in enumerate(components) for j,b in enumerate(components) if i<j)
            joined=None
            for _,i,j in pairs:
                diameters=tuple(dict.fromkeys((width,width*.75,width*.5,width*.25,width*.125,max(tol*8,width*.0625),tol*4)))
                # Test fast routes at every diameter before building the
                # visibility graph, which is most useful for a narrow rescue.
                attempts=[(d,False) for d in diameters]+[(d,True) for d in diameters[-2:]]
                for diameter,visibility in attempts:
                    cancel_check();radius=max(tol*2,diameter/2)
                    if radius not in cores:cores[radius]=parts(free.buffer(-radius,quad_segs=4,join_style=join_style))
                    for domain in cores[radius]:
                        a=components[i].intersection(domain);b=components[j].intersection(domain)
                        if not a.is_empty and not b.is_empty:break
                    else:continue
                    ends=shapely.shortest_line(a,b)
                    from .reconstruction_route import trace
                    from .reconstruction_visibility import triangulated_path
                    start,end=ends.coords[0],ends.coords[-1]
                    # Most repairs are near one cut. Restrict the first
                    # search to that throat before tracing across the full net.
                    x0,y0,x1,y1=ends.bounds
                    margin=max(width*4,tol*32)
                    local=domain.intersection(shapely.box(x0-margin,y0-margin,x1+margin,y1+margin))
                    def routes():
                        if visibility:
                            if not local.equals(domain):yield trace(local,start,end,diameter,visibility_budget=4096)
                            yield trace(domain,start,end,diameter,visibility_budget=8192)
                        else:
                            if domain.covers(ends):yield ends;return
                            if not local.equals(domain):yield triangulated_path(local,start,end,tol)
                            yield triangulated_path(domain,start,end,tol)
                    for line in routes():
                        if line is None:continue
                        wire=line.buffer(radius,quad_segs=8,join_style=join_style,cap_style='square' if linear else 'round')
                        candidate=shapely.union_all([working,wire],grid_size=tol)
                        if (candidate.is_valid and len(parts(candidate))<len(components)
                            and signature(candidate)[1]==expected[1] and not candidate.intersects(obstacles)
                            and covers(candidate)):
                            joined=candidate;break
                    if joined is not None:break
                if joined is not None:break
            if joined is None:break
            working=joined
        if acceptable(working):return working
    return None


def cached_connection(r,source,current,ports,obstacles,board,width,tol,space,require_full=False,reroute=True,*,linear=False):
    """Repeat local scenes across package combinations without re-routing.

    Actual posed obstacles and every physical terminal are part of the key;
    reuse never substitutes nominal neighbours for a changed neighbour.
    """
    cancel_check()
    blobs=(source.wkb,current.wkb,tuple(p.wkb for p in ports),obstacles.wkb,None if board is None else board.wkb)
    key=('electrical-local-repair-v126',*blobs,float(width),float(tol),float(space),require_full,reroute,linear)
    value=r.geometry_pool.get(key)
    if value is not None:return None if value[0] is None else shapely.from_wkb(value[0])
    result=connected_candidate(source,current,ports,obstacles,board,width,tol,space,require_full=require_full,reroute=reroute,linear=linear)
    blob=None if result is None else result.wkb
    size=512+sum(len(b) for b in (blobs[0],blobs[1],*blobs[2],blobs[3],blobs[4] or b'',blob or b''))*2
    r.geometry_pool.put(key,(blob,),size=size)
    return result


def _attach_rigid_fringe(fixed,moving,fringe,union_masks):
    """Assign in order using distances to individual polygons, then union once."""
    if moving.is_empty:return union_masks([fixed,*fringe]),moving
    if fixed.is_empty:return fixed,union_masks([moving,*fringe])
    tree=shapely.STRtree(fringe)
    sides=np.empty(len(fringe),dtype=bool)
    fixed_distance=shapely.distance(fixed,fringe)
    moving_distance=shapely.distance(moving,fringe)
    for i,g in enumerate(fringe):
        a,b=fixed_distance[i],moving_distance[i]
        # A union's distance is the minimum over its members. Include only
        # preceding fragments so the original assignment and tie order hold.
        nearby=tree.query(g,predicate='dwithin',distance=min(a,b))
        previous=nearby[nearby<i]
        if len(previous):
            distances=shapely.distance(g,tree.geometries[previous])
            is_fixed=sides[previous]
            if is_fixed.any():a=min(a,float(distances[is_fixed].min()))
            if not is_fixed.all():b=min(b,float(distances[~is_fixed].min()))
        sides[i]=a<=b
    return (union_masks([fixed,*(g for g,take in zip(fringe,sides) if take)]),
            union_masks([moving,*(g for g,take in zip(fringe,sides) if not take)]))


def _adopt(rows,geometry,tol,reason,*,statistics_only=False):
    """Keep material regions disjoint and attach compensation to its real A area."""
    def union_masks(geometries):
        unique={id(g):g for g in geometries if not g.is_empty}
        if len(unique)==1:
            geom=next(iter(unique.values()))
            if geom.is_valid and geom.geom_type in ('Polygon','MultiPolygon'):return geom
        return union_region_masks(tuple(unique.values()),tol)

    def overlay(a,b,op):
        operation=getattr(shapely,op)
        try:values=parts(operation(a,b))
        except shapely.errors.GEOSException:
            values=parts(operation(union_masks([a]),union_masks([b]),grid_size=tol))
        return values[0] if len(values)==1 else union_masks(values)
    delta=None
    if not statistics_only:
        before=union_masks([g for q in rows for g in q['regions'].values()])
        delta=overlay(before,geometry,'symmetric_difference')
        if delta.area<=tol*tol:reason='原铜已包含当前全部连接端，保留原图；未伪装成型变'
    # A compensated outline often contains the complete rigid partitions.
    # Reuse those masks without re-noding their grids.
    fixed=union_masks([q['regions']['B'] for q in rows])
    if not fixed.is_empty and not geometry.covers(fixed):
        fixed=overlay(fixed,geometry,'intersection')
    moving=union_masks([q['regions']['C'] for q in rows])
    if not moving.is_empty and not geometry.covers(moving):
        moving=overlay(moving,geometry,'intersection')
    if moving.intersects(fixed):
        moving=overlay(moving,fixed,'difference')
    remaining=overlay(geometry,union_masks([fixed,moving]),'difference');assigned=shapely.Polygon();regions=[]
    support=[q['regions']['A'] if not q['regions']['A'].is_empty else q.get('missing_region',shapely.Polygon()) for q in rows]
    for g in support:
        a=overlay(overlay(remaining,g.buffer(tol*4),'intersection'),assigned,'difference')
        regions.append(a);assigned=overlay(assigned,a,'union')
    extras=[[] for _ in rows]
    fringe=[]
    fringe_limits=[g.buffer(tol*8) for g in support]
    for g in parts(overlay(remaining,assigned,'difference')):
        index=min(range(len(rows)),key=lambda i:support[i].distance(g) if not support[i].is_empty else float('inf'))
        # Sub-grid residuals adjacent to rigid copper stay assigned to it.
        if g.area<=tol*g.length*2 and not (fixed.is_empty and moving.is_empty):
            near=overlay(g,fringe_limits[index],'intersection')
            if not near.is_empty:extras[index].append(near)
            far=overlay(g,near,'difference')
            if not far.is_empty:fringe.append(far)
        else:extras[index].append(g)
    if fringe:
        fixed,moving=_attach_rigid_fringe(fixed,moving,fringe,union_masks)
    regions=[union_masks([g,*items]) if items else g for g,items in zip(regions,extras)]
    outline=geometry.buffer(tol*.05) if not statistics_only else None
    for q,a in zip(rows,regions):
        if not statistics_only:
            q.setdefault('uncropped_cuts',(q.get('moved_cut'),q.get('extra_cut')))
            for name in ('moved_cut','extra_cut'):
                cut=q.get(name)
                if q.get('hinge') is None and cut is not None and cut.geom_type not in ('Point','MultiPoint'):
                    q[name]=cut.intersection(outline)
        q.update(regions=dict(A=a,B=fixed,C=moving),bridge=a,fixed=fixed,moved=moving,
                 bridge_area_um2=a.area,fixed_area_um2=fixed.area,moved_area_um2=moving.area,
                 connection_failed=False,valid=True,routing_recovered=True,routing_note=reason,
                 warning=reason)
        if not statistics_only:
            q['compensation_region']=overlay(delta,a.buffer(tol*4),'intersection')


def clearances(r,space):
    """Spacing values tried when separating actual copper.

    With the optional DRC trim disabled, copper is only kept apart by the grid
    tolerance instead of being narrowed for the spacing rule.
    """
    if not getattr(r.settings,'reconstruction_drc_trim',False):return (0.,)
    return tuple(dict.fromkeys((space,space*.5,0.)))


def _placed_batch(model, items, states, private_geometry):
    """One coordinate transform per owner and chunk, with private GEOS results."""
    from .preview import rigid_transform
    if not items:return []
    by_owner={}
    for index,(geometry,owner) in enumerate(items):
        by_owner.setdefault(owner,[]).append(index)
    result=[None]*len(items)
    for owner,indices in by_owner.items():
        for start in range(0,len(indices),512):
            cancel_check()
            batch=indices[start:start+512]
            geoms=[items[i][0] for i in batch]
            if owner<0:
                if not private_geometry:geoms=shapely.from_wkb(shapely.to_wkb(geoms))
            else:
                geoms=shapely.transform(geoms,lambda xy:rigid_transform(xy,model.bound.centers[owner],states[owner]))
            for i,g in zip(batch,geoms):result[i]=g
    return result


def resolve(r,replacements,pieces,states,progress=None,*,statistics_only=False):
    """Deterministic whole-pose collision resolution; immutable source identities."""
    out={k:[dict(v) for v in values] for k,values in replacements.items()}
    pieces=[dict(q,regions=dict(q['regions'])) for q in pieces];by_ref={};ports={}
    for q in pieces:by_ref.setdefault((q['layer'],q['index']),[]).append(q)
    inputs=getattr(r,'_topology_inputs',None)
    if inputs is None:
        original={};nets={};terminals={};lands={}
        for key,refs in r.rules.nets.items():
            for ref in refs:
                original[ref]=r.model.nodes[r.model.ids[ref]]['poly'];nets[ref]=key;terminals[ref]=[];lands[ref]=[]
                for via,owner,required in r.rules.vias[key]:
                    physical=r.model.nodes[r.model.ids[via]]['poly']
                    if original[ref].intersection(physical).area<=r.tol*r.tol:continue
                    terminals[ref].append((via,owner,physical))
                    lands[ref].append(Landing.from_source(physical,required,original[ref],r.tol))
        r._topology_inputs=inputs=(original,nets,terminals,lands)
    original,nets,terminals,lands=inputs
    from .ignored_motion import linked_owners
    linked,link_failures=linked_owners(r,states)
    def actual_owner(node):
        return linked.get((node['key'],node['index']),node['owner'])
    # GEOS prepared predicates have mutable native indexes. Frame geometries
    # can also have been prepared by a different overlay/worker; keep native
    # query operands private to this invocation, including nominal copper.
    def private(g):return g if private_geometry else shapely.from_wkb(g.wkb)
    private_geometry=getattr(r,'private_geometry',False)
    objects=dict(original) if private_geometry else dict(zip(original,shapely.from_wkb(shapely.to_wkb(list(original.values())))))
    for layer,rows in out.items():
        for row in rows:
            for i in row['indices']:objects[layer,i]=private(row['geometry'])
    from .topology_checks import BRANCH_CONTACT,branch_cells,preserves_branch_contacts
    branch_failed={ref for ref,rows in by_ref.items() if any(q.get('branch_conflict') is not None for q in rows)}
    mutable={ref for ref,rows in by_ref.items() if ref not in branch_failed and any(not q.get('ignored') for q in rows)}
    branches={ref:(objects[ref],branch_cells(rows)) for ref,rows in by_ref.items()
              if ref in mutable and any(q.get('branch_rigid') for q in rows)}
    enclosures={};protected={}
    items=[];destinations=[]
    for ref in objects:
        is_mutable=ref in mutable
        ports[ref]=[]
        if is_mutable:enclosures[ref]=[];protected[ref]=[]
        for (via,owner,_),landing in zip(terminals[ref],lands[ref]):
            owner=linked.get(via,owner)
            items.append((landing.via,owner));destinations.append(ports[ref])
            if is_mutable:
                items.extend(((landing.enclosure,owner),(landing.protected,owner)))
                destinations.extend((enclosures[ref],protected[ref]))
    for bucket,placed in zip(destinations,_placed_batch(r.model,items,states,private_geometry)):
        bucket.append(placed)
    manual_masks={ref:union_region_masks([q['regions']['A'] for q in rows],r.tol) for ref,rows in by_ref.items() if any(q.get('strict_box') is not None for q in rows)}
    manual_before={ref:objects[ref] for ref in manual_masks}
    stationary={ref:union_region_masks([q['stationary_regions'] for q in rows if 'stationary_regions' in q],r.tol)
                for ref,rows in by_ref.items() if any('stationary_regions' in q for q in rows)}
    pins={ref:tuple({(q.get('posed_hinge',q['hinge']),bool(q.get('hinge_moved'))) for q in rows if q.get('hinge') is not None})
          for ref,rows in by_ref.items() if any(q.get('hinge') is not None for q in rows)}
    def preserves_box(ref,g,pad=None):
        if ref not in manual_masks:return True
        changed=g.symmetric_difference(manual_before[ref]).difference(manual_masks[ref].buffer(r.tol*2))
        if pad is not None and not changed.is_empty:changed=changed.difference(pad)
        return changed.area<=r.tol*r.tol
    def preserves_stationary(ref,g):
        fixed=stationary.get(ref)
        return fixed is None or g.covers(fixed) or fixed.difference(g.buffer(r.tol)).area<=r.tol*r.tol
    def preserves_pins(ref,g):
        return ref not in pins or all(shapely.dwithin(g if moved else g.boundary,pin,r.tol*2) for pin,moved in pins[ref])
    changed=set();repairs={};blocked=list(link_failures);external={};immutable={}
    indexed_refs=tuple(objects);indexed_order={ref:i for i,ref in enumerate(indexed_refs)};copper_index=None
    for ref,values in ports.items():
        external.setdefault(nets[ref][0],[]).extend((nets[ref],g) for g in values)
    nodes=[node for node in r.model.nodes if r.model.roles[node['key']]!='固定RDL']
    items=[(node['poly'],actual_owner(node)) for node in nodes]
    for node,g in zip(nodes,_placed_batch(r.model,items,states,private_geometry)):
        key=(node['key'].split('/')[0],node['net'])
        external.setdefault(key[0],[]).append((key,g));immutable.setdefault(key[0],[]).append((node,g))
    external={plane:(values,shapely.STRtree([g for net,g in values])) for plane,values in external.items()}
    def foreign_hits(ref,g):
        table=external.get(nets[ref][0])
        if table is None:return []
        values,tree=table
        return [values[int(i)][1] for i in tree.query(g,predicate='intersects') if values[int(i)][0]!=nets[ref]]
    loss_memo={}
    def protected_loss(ref,g):
        # The same current copper is inspected during pad recovery, conflict
        # ranking and final local trimming. Keep its witnesses within this pose.
        saved=loss_memo.get(ref)
        if saved is not None and saved[0] is g:return saved[1]
        value=pad_loss(g,protected.get(ref,()),r.tol)
        if g is objects[ref]:loss_memo[ref]=(g,value)
        return value
    def obstacles(ref):
        nonlocal copper_index
        nominal,current=original[ref],objects[ref]
        b=shapely.total_bounds([nominal,current]);pad=r.construction(ref)[0]*8+r.rule_space+r.tol*32
        box=shapely.box(b[0]-pad,b[1]-pad,b[2]+pad,b[3]+pad)
        # The search cannot leave its width*8 window; retain an extra
        # spacing+DBU halo before clipping. Remote parts of a long neighbour
        # then cannot invalidate an otherwise identical local repair cache.
        if copper_index is None:
            copper_index=shapely.STRtree([objects[k] for k in indexed_refs])
        # An edited outline may now enter a window its old bounds did not
        # meet. Include all changed sources then test their current geometry.
        nearby={indexed_refs[int(i)] for i in copper_index.query(box)}|changed
        key=nets[ref]
        obstacles_now=[objects[k].intersection(box) for k in sorted(nearby,key=indexed_order.__getitem__)
                       if nets[k][0]==key[0] and nets[k]!=key and objects[k].intersects(box)]
        return shapely.union_all([*obstacles_now,r.rules.keepout.intersection(box),
                                  *(g.intersection(box) for g in foreign_hits(ref,box))])
    def enters_keepout(g):return not r.rules.keepout.is_empty and shapely.relate_pattern(g,r.rules.keepout,'T********')
    linear=r.settings.reconstruction_style=='linear'
    def acceptable(ref,candidate,pad=None):
        branch=branches.get(ref)
        return (preserves_box(ref,candidate,pad) and preserves_stationary(ref,candidate) and preserves_pins(ref,candidate) and not foreign_hits(ref,candidate) and
                (branch is None or preserves_branch_contacts(candidate,*branch,r.tol)) and
                same_connections(original[ref],candidate,[g for _,_,g in terminals[ref]],ports[ref],r.tol))
    def attempt(ref,reason,*,pad_only=False):
        if ref not in mutable or any(q.get('box_invalid') for q in by_ref.get(ref,())):return None
        foreign=obstacles(ref)
        construction_width,construction_space=r.construction(ref)
        # Distinct nets, connectivity and topology are hard. Within feasible
        # copper, exhaust clearance choices for a full pad before trimming it.
        goal_sets=(protected[ref],enclosures[ref],ports[ref])
        seen=set()
        for targets in goal_sets:
            key=tuple(g.wkb for g in targets)
            if key in seen:continue
            seen.add(key)
            for space in clearances(r,construction_space):
                candidate=cached_connection(r,original[ref],objects[ref],targets,foreign,r.rules.board,construction_width,r.tol,space,True,not pad_only,linear=linear)
                if candidate is not None and acceptable(ref,candidate):
                    return candidate,reason
        if pad_only:return None
        for space in clearances(r,construction_space):
            candidate=cached_connection(r,original[ref],objects[ref],ports[ref],foreign,r.rules.board,construction_width,r.tol,space,linear=linear)
            if candidate is not None and acceptable(ref,candidate):
                return candidate,reason
        return None
    from .topology_checks import inspect_many,foreign_pairs,same_connections
    shifted=bool(np.any(states))
    # A cut through a pad does not deform the via body or its manufacturing
    # enclosure. Preserve verified nominal pad copper in the true via pose
    # before evaluating the whole metal contour against the process rules.
    for ref in sorted(mutable if shifted else ()):
        cancel_check()
        rows=by_ref[ref]
        if not terminals[ref] or not any(q.get('crossed_via') or q.get('graph_members') or q.get('boxed') for q in rows):continue
        regions=[q['nominal_regions']['A'] for q in rows if not q.get('box_invalid')]
        if not regions:continue
        active=regions[0] if len(regions)==1 else union_region_masks(regions,r.tol)
        pad_list=[]
        for i,(_,_,body) in enumerate(terminals[ref]):
            target=enclosures[ref][i]
            if (active.covers(body.centroid) and original[ref].covers(lands[ref][i].enclosure)
                    and not objects[ref].covers(target)):
                pad_list.append(target)
        if not pad_list:continue
        pad=union_region_masks(pad_list,r.tol);addition=pad.difference(objects[ref])
        if addition.is_empty or enters_keepout(addition) or (r.rules.board is not None and not r.rules.board.covers(addition)):
            continue
        if addition.intersects(obstacles(ref)):continue
        candidate=union_region_masks([objects[ref],pad],r.tol)
        if acceptable(ref,candidate,pad):
            objects[ref]=candidate;changed.add(ref);repairs[ref]='保留动区内的完整过孔与包围铜'
            if ref in manual_masks:manual_masks[ref]=union_region_masks([manual_masks[ref],pad],r.tol)
    checked=inspect_many(r,objects,original,ports,manual_masks,manual_before,terminals)
    # Recover electrical discontinuities first; the actual posed foreign copper
    # is an obstacle even when full native DRC artwork was not requested.
    for number,ref in enumerate(sorted(mutable)):
        cancel_check()
        if progress:progress(round(40*number/max(1,len(mutable))),f'核验实际连接 {number+1}/{len(mutable)} · {ref[0]} #{ref[1]+1}')
        current=objects[ref]
        collided=foreign_hits(ref,current)
        missing=bool(shifted and protected_loss(ref,current)>0.)
        already_connected=checked[ref][0] and not checked[ref][1] and not collided and not any(q.get('connection_failed') for q in by_ref[ref])
        if already_connected and not missing:continue
        candidate=attempt(ref,'保连通补偿：已调整连接轮廓，工艺规则另检',pad_only=already_connected)
        if candidate is not None and (not checked[ref][0] or collided or checked[ref][1] or
                protected_loss(ref,candidate[0])<protected_loss(ref,current) or
                any(q.get('connection_failed') for q in by_ref[ref])):
            objects[ref]=candidate[0];changed.add(ref);repairs[ref]=candidate[1]
    # Removing one side of an overlap cannot create a new foreign contact.
    # A rerouted candidate is checked against every current neighbour before use.
    refs=list(objects)
    for iteration in range(max(1,len(refs)*2)):
        cancel_check()
        if progress:progress(40+round(30*iteration/max(1,len(refs)*2)),f'消除异网接触 · 第 {iteration+1} 轮')
        pairs=foreign_pairs(objects,nets)
        if not pairs:break
        progressed=False
        for left,right in pairs:
            if not objects[left].intersects(objects[right]):continue
            candidates=[]
            def offer(changes,reason):
                losses=[protected_loss(ref,changes.get(ref,objects[ref])) for ref in (left,right)]
                clearance=changes.get(left,objects[left]).distance(changes.get(right,objects[right]))
                edit=sum(objects[ref].symmetric_difference(g).area for ref,g in changes.items())
                candidates.append(((sum(losses),max(losses),max(0.,r.rule_space-clearance),edit),changes,reason))
            if left in mutable and right in mutable:
                for space in clearances(r,r.construction(left)[1]):
                    candidate=separate_pair(objects[left],objects[right],original[left],original[right],ports[left],ports[right],
                                            r.tol,space,(protected[left],protected[right]),linear=linear)
                    if candidate is not None and all(acceptable(ref,g) for ref,g in zip((left,right),candidate)):
                        offer(dict(zip((left,right),candidate)),'共同通道补偿：保留可行孔盘并调整线路')
                        if candidates[-1][0][0]==0.:break
            if not candidates or candidates[0][0][0]>0.:
                for ref in (left,right):
                    candidate=attempt(ref,'异网避让补偿：局部收窄或绕接，工艺规则另检')
                    if candidate is not None:offer({ref:candidate[0]},candidate[1])
            if not candidates:continue
            _,changes,reason=min(candidates,key=lambda item:item[0])
            for ref,g in changes.items():
                objects[ref]=g;changed.add(ref);repairs[ref]=reason
            progressed=True
        if not progressed:break
    if shifted and getattr(r.settings,'reconstruction_drc_trim',False):
        from .drc_policy import enabled
        from .routing_quality import refine,transition_defects
        check_width=enabled(r.settings,'width')
        angle=r.settings.drc_min_angle_deg if not linear and enabled(r.settings,'angle') else 0.
        for ref in sorted(mutable if check_width or angle else ()):
            cancel_check()
            width=r.rules.dimensions(nets[ref])[0] if check_width else 0.
            construction_width,construction_space=r.construction(ref)
            current=objects[ref]
            if not current.is_valid:continue
            if ref not in changed:
                if not checked[ref][0] or checked[ref][1] or foreign_hits(ref,current):continue
                branch=branches.get(ref)
                if not (preserves_stationary(ref,current) and (branch is None or preserves_branch_contacts(current,*branch,r.tol))):continue
            else:
                if not acceptable(ref,current) or enters_keepout(current):continue
            pieces_ref=by_ref[ref]
            if linear and any(q.get('hinge') is not None for q in pieces_ref):continue
            active=union_region_masks([q['regions']['A'] for q in pieces_ref],r.tol)
            if active.is_empty or not any(np.any(q.get('relative_pose',states[q['die']])) for q in pieces_ref):continue
            defects=transition_defects(current,active,width,angle,r.tol)
            if all(g.is_empty for g in defects):continue
            foreign=obstacles(ref)
            gap=min(construction_space,current.distance(foreign)) if not foreign.is_empty else construction_space
            prot=protected[ref]
            keep=prot[0] if len(prot)==1 else shapely.union_all(prot)
            join_style='mitre' if linear else 'round'
            free=active.buffer(construction_width,quad_segs=4,join_style=join_style).difference(
                foreign.buffer(max(r.tol*4,gap-r.tol),join_style=join_style))
            if r.rules.board is not None:free=free.intersection(r.rules.board)
            loss=protected_loss(ref,current)
            def valid(candidate):
                return (candidate.is_valid and acceptable(ref,candidate) and
                        not candidate.intersects(foreign) and not enters_keepout(candidate) and
                        (r.rules.board is None or r.rules.board.buffer(r.tol).covers(candidate)) and
                        candidate.distance(foreign)>=gap-r.tol*2 and
                        protected_loss(ref,candidate)<=loss+r.tol*r.tol)
            candidate=refine(current,active,keep,free,construction_width,width,angle,r.tol,valid,defects,linear=linear)
            if candidate is not current:
                objects[ref]=candidate;changed.add(ref)
                repairs[ref]='保留孔盘及连接，局部扩宽并修整转角'
    for ref,reason in repairs.items():
        _adopt(by_ref[ref],objects[ref],r.tol,reason,statistics_only=statistics_only)
    if changed:checked.update(inspect_many(r,{ref:objects[ref] for ref in changed},original,ports,manual_masks,manual_before,terminals))
    previous_percent=-1
    for number,ref in enumerate(sorted(objects)):
        if progress:
            percent=70+round(20*number/max(1,len(objects)))
            if percent!=previous_percent:progress(percent,f'最终连接核验 {number+1}/{len(objects)}');previous_percent=percent
        if any(q.get('box_invalid') for q in by_ref.get(ref,())):blocked.append((ref,'框选动区没有切断运动—固定连接路径，严格区域不能完成适配'))
        if ref in branch_failed:blocked.append((ref,BRANCH_CONTACT))
        if ref in stationary and not preserves_stationary(ref,objects[ref]):
            blocked.append((ref,'无法保持指定的静止动区间铜段'))
        if not preserves_pins(ref,objects[ref]):
            blocked.append((ref,'无法保持单侧型变的固定交点'))
        if not checked[ref][0]:blocked.append((ref,'无法获得包含全部过孔且保持原拓扑的连通铜'))
        if checked[ref][1]:blocked.append((ref,'固定RDL进入禁布区，无法在保持电连接的同时避让'))
        if foreign_hits(ref,objects[ref]):blocked.append((ref,'固定RDL仍接触其他网络的实际过孔或同层金属'))
    for left,right in foreign_pairs(objects,nets):
        blocked.extend(((left,'异网实体接触仍无法避让'),(right,'异网实体接触仍无法避让')))
    for plane,values in immutable.items():
        for node,g in values:
            if (r.model.roles[node['key']]=='运动RDL' or (node['key'],node['index']) in linked) and enters_keepout(g):blocked.append(((node['key'],node['index']),'运动RDL进入禁布区，无法通过固定RDL改线消除'))
        nodes=[n for n,g in values]
        if len({actual_owner(n) for n in nodes})<2:continue
        actual=[g for n,g in values];tree=shapely.STRtree(actual)
        for i,g in enumerate(actual):
            for j in tree.query(g,predicate='intersects'):
                if j>i and nodes[i]['net']!=nodes[int(j)]['net']:
                    blocked.extend((((n['key'],n['index']),'同层异网金属实体接触，无法通过固定RDL改线消除') for n in (nodes[i],nodes[int(j)])))
    # Only retire the preliminary fold diagnostic after the entire physical
    # conductor passed terminal, topology, foreign-copper and keepout checks.
    rejected={ref for ref,_ in blocked}
    for ref,rows in by_ref.items():
        if ref in rejected:continue
        for q in rows:
            if (q.get('seam_reordered') and q.get('connection_failed') and
                    not q.get('nominal_outline_fallback') and not q.get('branch_conflict') and
                    objects[ref].buffer(r.tol*2).covers(q['bridge'])):
                q.update(connection_failed=False,valid=True,warning='',routing_recovered=True)
    from .local_failures import locate
    for ref,reason in blocked:
        rows=by_ref.get(ref,())
        if not rows:continue
        if reason==BRANCH_CONTACT:
            for q in rows:
                witness=q.get('branch_conflict')
                if witness is not None:q.update(connection_failed=True,valid=False,warning=reason,hard_unroutable=True,failure_witness=witness)
            continue
        ids,witness=locate(rows,objects[ref],ports[ref],foreign_hits(ref,objects[ref])+[objects[other] for other in refs if other!=ref and nets[other][0]==nets[ref][0] and nets[other]!=nets[ref] and objects[other].intersects(objects[ref])],r.rules.keepout,r.tol)
        for i,q in enumerate(rows):
            if i in ids and q.get('branch_conflict') is None:
                q.update(connection_failed=True,valid=False,warning=reason,hard_unroutable=True,failure_witness=witness)

    if not statistics_only:
        from .hinge_edges import actual_runs
        for ref,zones in by_ref.items():
            controls={edge['id']:edge for q in zones for edge in q.get('hinge_edges',())}
            if not controls:continue
            posed={edge['id']:edge for edge in actual_runs(controls.values(),objects[ref],r.tol)}
            for q in zones:
                if q.get('hinge_edges'):
                    q['hinge_edges']=tuple(posed[edge['id']] for edge in q['hinge_edges'] if edge['id'] in posed)
    for layer,rows in out.items():
        for row in rows:
            if len(row['indices'])==1:row['geometry']=objects[layer,row['indices'][0]]
    if progress:progress(100,f'电连接核验完成 · {len(set(blocked))} 项未完成连接')
    return out,pieces,tuple(sorted(changed)),tuple(sorted(set(blocked)))


def spacing(r,out,pieces):
    geos=r.rules.geometries(out);planes={}
    for key,g in geos.items():
        if not g.is_empty:planes.setdefault(key[0],[]).append((key,g))
    tables={}
    for plane,values in planes.items():
        if len(values)>1:
            geoms=np.asarray([g for _,g in values],object)
            bounds=shapely.bounds(geoms)
            key_idx={k:i for i,(k,_) in enumerate(values)}
            tables[plane]=(values,geoms,bounds,key_idx,shapely.STRtree(geoms))
    measured={}
    by_plane={}
    seen=set()
    for q in pieces:
        key=r.rules.refnet[q['layer'],q['index']]
        if key not in seen and key[0] in tables and not geos[key].is_empty:
            seen.add(key)
            by_plane.setdefault(key[0],[]).append(key)
    for plane,keys in by_plane.items():
        values,geoms,bounds,key_idx,tree=tables[plane]
        q_geoms=np.asarray([geos[k] for k in keys],object)
        q_self=[key_idx[k] for k in keys]
        # 1. Batch exact intersects
        qi,ti=tree.query(q_geoms,predicate='intersects')
        hits_map={}
        for a,b in zip(qi,ti):
            a_i,b_i=int(a),int(b)
            if b_i!=q_self[a_i]:
                hits_map.setdefault(a_i,[]).append(b_i)
        # 2. Batch dwithin(space) for non-intersecting nets
        rem1=[idx for idx in range(len(keys)) if idx not in hits_map]
        dwithin_map={}
        if rem1:
            qi2,ti2=tree.query(q_geoms[rem1],predicate='dwithin',distance=r.rules.space)
            for a,b in zip(qi2,ti2):
                a_orig=rem1[int(a)];b_i=int(b)
                if b_i!=q_self[a_orig]:
                    dwithin_map.setdefault(a_orig,[]).append(b_i)
        # 3. Progressive dwithin fallback for isolated nets, preserving exact query_nearest set
        rem2=[idx for idx in rem1 if idx not in dwithin_map]
        nearest_map={}
        for mult in (4.0,16.0):
            if not rem2:break
            rad=max(r.rules.space*mult,1.0)
            qi3,ti3=tree.query(q_geoms[rem2],predicate='dwithin',distance=rad)
            found={}
            for a,b in zip(qi3,ti3):
                a_orig=rem2[int(a)];b_i=int(b)
                if b_i!=q_self[a_orig]:
                    found.setdefault(a_orig,[]).append(b_i)
            next_rem=[]
            for idx in rem2:
                if idx in found:nearest_map[idx]=found[idx]
                else:next_rem.append(idx)
            rem2=next_rem
        if rem2:
            qi4,ti4=tree.query_nearest(q_geoms[rem2],exclusive=True,all_matches=True)
            for a,b in zip(qi4,ti4):
                a_orig=rem2[int(a)];b_i=int(b)
                if b_i!=q_self[a_orig]:
                    nearest_map.setdefault(a_orig,[]).append(b_i)
        pair_dist={}
        def _bbox_dist(ia,ib):
            dx=max(0.0,float(bounds[ia,0]-bounds[ib,2]),float(bounds[ib,0]-bounds[ia,2]))
            dy=max(0.0,float(bounds[ia,1]-bounds[ib,3]),float(bounds[ib,1]-bounds[ia,3]))
            return math.hypot(dx,dy)
        def _exact_dist(ia,ib):
            pk=(ia,ib) if ia<ib else (ib,ia)
            d=pair_dist.get(pk)
            if d is None:
                d=float(geoms[ia].distance(geoms[ib]))
                pair_dist[pk]=d
            return d
        for idx,key in enumerate(keys):
            ia=q_self[idx];copper=geoms[ia]
            if idx in hits_map:
                cands=hits_map[idx]
                best_i=min(cands,key=lambda j:(-r.rules.separation(key,values[j][0]),j))
                distance=0.0
                for j in cands:pair_dist[(ia,j) if ia<j else (j,ia)]=0.0
            elif idx in dwithin_map:
                cands=dwithin_map[idx]
                scored=[]
                for j in cands:
                    sep=r.rules.separation(key,values[j][0])
                    scored.append((_bbox_dist(ia,j)-sep,sep,j))
                scored.sort()
                best_key=None;best_i=scored[0][2];distance=float('inf')
                for lb,sep,j in scored:
                    if best_key is not None and lb>best_key[0]+max(1e-12,1e-12*max(abs(best_key[0]),1.0)):
                        break
                    d=_exact_dist(ia,j)
                    cand_key=(d-sep,j)
                    if best_key is None or cand_key<best_key:
                        best_key=cand_key;best_i=j;distance=d
            else:
                cands=nearest_map.get(idx)
                if not cands:
                    cands=[int(j) for j in tree.query_nearest(copper,exclusive=True) if int(j)!=ia]
                cands.sort(key=lambda j:_bbox_dist(ia,j))
                min_d=float('inf');near_pairs=[]
                for j in cands:
                    if _bbox_dist(ia,j)>min_d+max(1e-12,1e-12*max(abs(min_d),1.0)):break
                    d=_exact_dist(ia,j)
                    if d<min_d:
                        min_d=d;near_pairs=[(j,d)]
                    elif d==min_d:
                        near_pairs.append((j,d))
                best_i,distance=min(near_pairs,key=lambda row:(row[1]-r.rules.separation(key,values[row[0]][0]),row[0]))
            net,other=values[best_i]
            measured[key]=dict(clearance_um=distance,conflict=distance<r.rules.separation(key,net)-r.tol,conflict_net=net[1],
                               conflict_link=shapely.get_coordinates(shapely.shortest_line(copper,other)).tolist())
    for q in pieces:
        key=r.rules.refnet[q['layer'],q['index']]
        if key in measured:
            q.update(measured[key])
