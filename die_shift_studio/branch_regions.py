"""Connected transition domains with rigid-component displacement potentials.

A path cover proposes cuts; connected components ensure no moving/fixed path
bypasses adaptation. Floating metal between serial cuts gets a Laplace weight,
so it is neither duplicated nor arbitrarily pinned to one endpoint.
"""
import math
import numpy as np
import shapely
import shapely.affinity
from .reconstruction_route import parts,clean_overlay,split_blades
from .resources import cancel_check


def terminal_tree(moving,fixed):
    """Connected bipartite cover of ALL terminals, without Cartesian duplicates."""
    if not moving or not fixed:return []
    count=len(moving);parents=list(range(count+len(fixed)))
    def root(i):
        while parents[i]!=i:parents[i]=parents[parents[i]];i=parents[i]
        return i
    edges=sorted((a.distance(b),i,j) for i,a in enumerate(moving) for j,b in enumerate(fixed))
    result=[]
    for _,i,j in edges:
        x,y=root(i),root(count+j)
        if x==y:continue
        parents[x]=y;result.append((i,j))
        if len(result)==len(parents)-1:break
    return result


def _fast_union(geoms):
    non_empty=list({id(g):g for g in geoms if g is not None and not g.is_empty}.values())
    if not non_empty:return shapely.Polygon()
    if len(non_empty)==1:return non_empty[0]
    return shapely.union_all(non_empty)


def interior_interfaces(source,domain,rigid,tolerance,*,exterior=None):
    """Only material-to-material seams are controls, never source perimeter.

    Snapped Boolean operations can leave sub-DBU slivers along the exterior.
    Buffering a domain to recover coincident seams otherwise picks the whole
    sliver contour and transforms it into a long, detached drag handle.
    This display-only trim leaves copper partitions and exported seams intact.
    """
    if not rigid:return shapely.GeometryCollection()
    if exterior is None:exterior=source.boundary.buffer(tolerance*4)
    dom_buf=domain.buffer(tolerance*.05)
    dx0,dy0,dx1,dy1=dom_buf.bounds
    local_ext=exterior.intersection(shapely.box(dx0-tolerance,dy0-tolerance,dx1+tolerance,dy1+tolerance))
    interfaces=[g.boundary.intersection(dom_buf).difference(local_ext) for g in rigid]
    lines=[line for g in interfaces for line in shapely.get_parts(g)
           if line.geom_type=='LineString' and line.length>tolerance*8]
    if not lines:return shapely.GeometryCollection()
    from .straight_controls import straight
    return straight(shapely.line_merge(_fast_union(lines)),tolerance)


def path_sections(rows):
    return [q.get('branch_section') or q['route_plan'].partition(*q['interval'],q.get('boundary_angles',(0.,0.)),
            tight=True if q.get('loop_cut') or q.get('manual') else None) for q in rows]


def transition_domains(source,rows,tol,sections=None):
    """Split by every real seam before classifying path interiors.

    Unioning whole per-path partitions swallowed unrelated forks/terminals.
    A component belongs to A only when an interior route interval visits it.
    """
    from shapely.ops import split,substring
    strict=[q['nominal_regions']['A'] for q in rows if q.get('strict_box') is not None or q.get('independent_cut')]
    components=parts(source.difference(_fast_union(strict))) if strict else parts(source)
    intervals=[];blades={}
    if sections is None:sections=path_sections(rows)
    for row,part in zip(rows,sections):
        if row.get('strict_box') is not None or row.get('independent_cut'):continue
        plan=row['route_plan'];a,b=row['interval'];eps=min(tol*8,(b-a)*.05)
        if b-a>tol:
            path,offset=plan.extended_route()
            intervals.append(substring(path,a+eps-offset,b-eps-offset))
        if part is None:continue
        for name in ('near','far'):
            face=part[name]
            if face.geom_type!='LineString':continue
            xy=np.asarray(face.coords);v=xy[-1]-xy[0];v/=max(np.linalg.norm(v),tol)
            blade=shapely.LineString([xy[0]-v*tol*32,xy[-1]+v*tol*32])
            blades.setdefault(blade.normalize().wkb,blade)
    blade_list=list(blades.values())
    if blade_list:
        next_components=[]
        blade_tree=shapely.STRtree(blade_list)
        for g in components:
            cancel_check()
            hits=[blade_list[int(i)] for i in sorted(blade_tree.query(g,predicate='intersects'))]
            if hits:
                next_components.extend(split_blades(g,hits,tol))
            else:
                next_components.append(g)
        components=next_components
    selected=[];rigid=[]
    interval_tree=shapely.STRtree(intervals) if intervals else None
    for g in components:
        if interval_tree is not None:
            hits=interval_tree.query(g,predicate='intersects')
            is_selected=any(g.intersection(intervals[int(idx)]).length>tol*4 for idx in hits)
        else:
            is_selected=False
        (selected if is_selected else rigid).append(g)
    # Keep the split cells. Re-differencing their union from the original
    # outline can weld independent rigid branches along an ulp-wide residue.
    return _fast_union([*strict,*selected]),rigid


def merge_rigid_cells(cells,tol):
    """Rejoin split cells that share a material edge, never a point."""
    if len(cells)<2:return cells
    tree=shapely.STRtree(cells);a,b=tree.query(cells,predicate='dwithin',distance=tol*.05)
    boundaries=[g.boundary for g in cells];parents=list(range(len(cells)))
    def root(i):
        while parents[i]!=i:i=parents[i]
        return i
    for i,j in zip(a,b):
        if j<=i:continue
        left,right=root(i),root(j)
        if left==right:continue
        edge=boundaries[i].intersection(boundaries[j].buffer(tol*.05))
        if edge.length>tol*8:parents[right]=left
    groups={}
    for i,g in enumerate(cells):groups.setdefault(root(i),[]).append(g)
    return [group[0] if len(group)==1 else shapely.union_all(group) for group in groups.values()]


def display_blade(selected, interfaces, guides, tol):
    """Recover a full straight section when nearly coincident cuts split its ink."""
    if selected.geom_type!='LineString' or selected.is_empty:return selected
    candidates=[]
    for guide in guides:
        if guide.geom_type!='LineString' or guide.length<=selected.length+tol:continue
        # A shared branch may give two cuts a slightly different tilt. Require
        # support along the whole guide, so nearby unrelated branches cannot
        # extend a short, legitimate section.
        corridor=max(tol*8,guide.length*.005)
        if not guide.buffer(corridor).covers(selected):continue
        support=guide.intersection(interfaces.buffer(corridor)).length
        if support>=guide.length-tol*16:candidates.append(guide)
    return min(candidates,key=lambda g:(g.distance(selected),-g.length),default=selected)


def fixed_between_owners(source, rows, blocks, ref, tol, moving_vias=()):
    """Expose stationary copper between cuts on opposite sides of an owner seam."""
    if len({q['die'] for q in rows})<2:return ()
    zones=[(q['die'],q['nominal_regions']['A']) for q in rows
           if not q.get('box_invalid') and not q['nominal_regions']['A'].is_empty]
    if len({owner for owner,_ in zones})<2:return ()
    from .between_motion import anchor_of
    fixed=_fast_union([q['nominal_regions']['B'] for q in rows])
    moving=_fast_union([q['nominal_regions']['C'] for q in rows])
    covered=_fast_union([b['nominal'] for b in blocks])
    cells=source.difference(_fast_union([g for _,g in zones]))
    tree=shapely.STRtree([g.boundary for _,g in zones])
    result=[]
    for cell in parts(cells):
        delta=max(tol**2,cell.length*tol)
        if cell.area<=delta or (not covered.is_empty and cell.difference(covered).area<=delta):continue
        if cell.difference(fixed).area>delta or cell.intersection(moving).area>delta:continue
        if any(v['owner']>=0 and cell.intersection(v['poly']).area>tol**2 for v in moving_vias):continue
        contact=cell.boundary.buffer(tol*2)
        owners={zones[i][0] for i in tree.query(contact,predicate='intersects')
                if tree.geometries[i].intersection(contact).length>tol*8}
        if len(owners)<2:continue
        ax,ay=anchor_of(cell)
        result.append(dict(ref=ref,id=(*ref,ax,ay),nominal=cell,geometry=cell,mode='average',custom=False,
                           moves=False,locked=True,constraint_label='跨芯片归属接缝约束'))
    return tuple(result)


def _domain_contributors(domains, rows, tol):
    """Find the paths that cross each nominal transition once for all poses."""
    from shapely.ops import substring

    paths=[];strict={}
    for i,row in enumerate(rows):
        left,right=row['interval'];trim=min(tol*4,(right-left)*.05)
        path,offset=row['route_plan'].extended_route()
        paths.append(substring(path,left+trim-offset,right-trim-offset))
        if row.get('strict_box') is not None or row.get('independent_cut'):strict[i]=row['nominal_regions']['A']
    tree=shapely.STRtree(paths)
    output=[]
    for group in domains:
        cancel_check()
        matches={int(i) for i in tree.query(group,predicate='intersects')}
        output.append(tuple(i for i in sorted(matches|strict.keys())
                            if (i in strict and group.intersection(strict[i]).area>tol**2)
                            or (i in matches and group.intersection(paths[i]).length>tol*4)))
    return tuple(output)


def _straight_link_outline(domain, near, far, tolerance):
    if near.geom_type!='LineString' or far.geom_type!='LineString' or domain.interiors:return None
    ends=(np.asarray(near.coords)[[0,-1]],np.asarray(far.coords)[[0,-1]])
    for far_xy in (ends[1],ends[1][::-1]):
        quad=shapely.Polygon(np.vstack((ends[0],far_xy)))
        limit=max(tolerance**2,quad.length*tolerance*.1)
        if not quad.is_valid or abs(quad.area-domain.area)>limit:continue
        if quad.symmetric_difference(domain).area<=limit:return ends[0],far_xy
    return None


def _nominal_graph(r,source,rows):
    """Partition the source and find physical interfaces in nominal coordinates."""
    moving=shapely.union_all([q['moving_nominal'] for q in rows]);fixed=shapely.union_all([q['fixed_nominal'] for q in rows])
    sections=path_sections(rows)
    imported=any(q.get('imported_abc') for q in rows)
    active,rigid_cells=transition_domains(source,rows,r.tol,sections);rigid=[];known={}
    seam=shapely.union_all([q['ownership_seam'] for q in rows if 'ownership_seam' in q])
    # The boundary with independently owned copper stays anchored in source
    # coordinates. It is a real interface even without a fixed via on this half.
    nominal_fixed = fixed
    fixed=shapely.union_all([fixed,seam])
    physical_moving=shapely.union_all([g for q in rows for g in getattr(q['route_plan'],'terminal_vias',((moving,),(fixed,)))[0]])
    fixed_vias=shapely.union_all([g for q in rows for g in getattr(q['route_plan'],'terminal_vias',((moving,),(nominal_fixed,)))[1]])
    physical_fixed=fixed_vias if seam.is_empty else shapely.union_all([seam,fixed_vias])
    merged_rigid=merge_rigid_cells(rigid_cells,r.tol)
    manual_faces=[p[name] for q,p in zip(rows,sections) if q.get('manual') and p is not None
                  for name in ('near','far') if p[name].geom_type=='LineString']
    def supports_handle(cell):
        return any(cell.boundary.dwithin(line,r.tol) and
                   cell.boundary.intersection(line.buffer(r.tol*2,cap_style='flat')).length>r.tol*4
                   for line in manual_faces)
    # Absorb tiny non-terminal crossing-cut slivers into the adjacent active
    # domain or neighbouring rigid cell so they never steal display blades.
    sliver_area=max(r.tol**2*64,source.area*1e-6)
    sliver_width=max(r._rule_width*.5,5.)
    kept_rigid=[]
    for g in merged_rigid:
        m=g.intersection(physical_moving).area>r.tol*r.tol;f=g.intersection(physical_fixed).area>r.tol*r.tol
        if not imported and not m and not f and g.area<=sliver_area and not supports_handle(g) and 2.*g.area/max(g.length,1e-6)<=sliver_width and active.boundary.intersection(g.boundary.buffer(r.tol*.1)).length>r.tol*4:
            active=shapely.union_all([active,g]);continue
        kept_rigid.append((g,m,f))
    keep_loop=imported or any(q.get('strict_box') is not None or q.get('loop_cut') or q.get('boxed') for q in rows)
    for g,m,f in kept_rigid:
        # Enclosure masks may overlap a cut by a sub-DBU sliver. Only actual
        # terminal bodies decide ownership; those masks cannot swallow a fork.
        if m and f and not keep_loop:active=shapely.union_all([active,g]);continue
        index=len(rigid);rigid.append(g)
        if m or f:known[index]=float(m)
    domains=sorted(parts(clean_overlay(active,r.tol)),key=lambda g:g.bounds)
    # Absorb narrow terminal-free floating rigid slivers sandwiched between two
    # transition domains of the same owner (e.g. close parallel branch cuts on
    # a shared copper neck) so they form one clean, wider transition zone.
    if len(domains)>1 and not any(q.get('strict_box') is not None or q.get('boxed') for q in rows):
        from .between_motion import STATIONARY,component_modes
        ref=(rows[0]['layer'],rows[0]['index'])
        policies=component_modes(r.settings,ref,dict(enumerate(rigid)),r.tol)
        gap_limit=max(r._rule_width*2.5,50.)
        absorbed=set()
        domain_tree=shapely.STRtree(domains)
        for i,g in enumerate(rigid):
            if i in known or policies[i][0]==STATIONARY or supports_handle(g):continue
            hit_ids=domain_tree.query(g,predicate='dwithin',distance=r.tol*4*(1+1e-6))
            if len(hit_ids)<2:continue
            touching=[domains[int(idx)] for idx in hit_ids if domains[int(idx)].distance(g)<=r.tol*4]
            if len(touching)<2:continue
            equiv_width=2.*g.area/max(g.length,1e-6)
            min_gap=min(a.distance(b) for ix,a in enumerate(touching) for b in touching[ix+1:])
            if min_gap<=gap_limit or equiv_width<=gap_limit:
                absorbed.add(i)
        if absorbed:
            active=_fast_union([active,*(rigid[i] for i in absorbed)])
            new_rigid=[];new_known={}
            for i,g in enumerate(rigid):
                if i in absorbed:continue
                if i in known:new_known[len(new_rigid)]=known[i]
                new_rigid.append(g)
            rigid,known=new_rigid,new_known
            domains=sorted(parts(clean_overlay(active,r.tol)),key=lambda g:g.bounds)
    physical_count=len(rigid)
    # Real terminal regions provide Dirichlet conditions even in whole-pad mode.
    for g,v in ((moving,1.),(fixed,0.)):
        known[len(rigid)]=v;rigid.append(g)
    neighbours=[];edges={};memberships={};contacts=[]
    rigid_edges=[g.boundary.buffer(r.tol*2) for g in rigid[:physical_count]]
    rigid_non_empty=[(i,g) for i,g in enumerate(rigid) if not g.is_empty]
    rigid_tree=shapely.STRtree([g for _,g in rigid_non_empty]) if rigid_non_empty else None
    for domain in domains:
        if rigid_tree is not None:
            ids=sorted(rigid_non_empty[int(k)][0] for k in rigid_tree.query(domain,predicate='dwithin',distance=r.tol*4*(1+1e-6))
                       if domain.distance(rigid_non_empty[int(k)][1])<=r.tol*4)
        else:
            ids=[]
        neighbours.append(ids)
        contour=domain.boundary
        touching=[i for i in ids if i<physical_count and contour.intersection(rigid_edges[i]).length>r.tol*8]
        contacts.append(touching)
        for i in touching:memberships[i]=memberships.get(i,0)+1
        for ix,i in enumerate(ids):
            for j in ids[ix+1:]:edges[i,j]=edges.get((i,j),0.)+1.
    unknown=[i for i in range(physical_count) if i not in known]
    from .between_motion import STATIONARY,component_modes,endpoint_modes,parse_die_mode
    ref=(rows[0]['layer'],rows[0]['index'])
    orig_known=dict(known)
    # Ownership seams constrain the local solve but have no physical via.
    # Publishing them as endpoints steals hits from the inter-zone copper
    # shared with the neighbouring DIE and misapplies endpoint overrides.
    # Likewise, cells anchored solely by another DIE's moving vias are not
    # stationary fixed endpoints of this DIE; they belong to that other DIE.
    row_owner=rows[0]['die']
    row_net=rows[0]['net']
    stays_net=getattr(r,'_stays_by_net',None)
    stay_rows=stays_net.get(row_net,()) if stays_net is not None else [v for v in r.stays if v['net']==row_net]
    real_stays=shapely.union_all([v['poly'] for v in stay_rows if source.intersects(v['poly'])])
    other_die_vias=shapely.union_all([v['poly'] for v in r.vias_by_target.get(ref,()) if v['owner']>=0 and v['owner']!=row_owner])
    ep_candidates={
        i:rigid[i] for i,weight in orig_known.items() if i<physical_count and rigid[i].area>r.tol**2
        and (weight or ((seam.is_empty or rigid[i].intersection(fixed_vias).area>r.tol**2)
                        and (other_die_vias.is_empty or rigid[i].intersection(other_die_vias).area<=r.tol**2
                             or (not real_stays.is_empty and rigid[i].intersection(real_stays).area>r.tol**2))))
    }
    ep_defaults={i:('follow' if orig_known[i]>=0.5 else STATIONARY) for i in ep_candidates}
    ep_meta=endpoint_modes(r.settings,ref,ep_candidates,ep_defaults,r.tol)
    for i,(ep_mode,ep_custom) in ep_meta.items():
        if ep_custom:
            known[i]=1. if ep_mode=='follow' else 0.
    between_meta=component_modes(r.settings,ref,dict(enumerate(rigid[:physical_count])),r.tol)
    floating=any(getattr(q['route_plan'],'floating_span',False) for q in rows)
    if floating:
        for i in unknown:
            if memberships.get(i,0)==1 and not between_meta[i][1]:between_meta[i]=(STATIONARY,False)
    between_modes={i:between_meta[i][0] for i in unknown}
    stationary={i for i in unknown if between_modes[i]==STATIONARY and (floating or memberships.get(i,0)>1)}
    between_modes={i:mode if i in stationary or mode!=STATIONARY else 'max' for i,mode in between_modes.items()}
    die_knots={i:d for i,mode in between_modes.items() if (d:=parse_die_mode(mode)) is not None}
    hinges={}
    for part in sections:
        if part is None or (pin:=part.get('hinge')) is None:continue
        # Keep real landing copper outside the falloff. Otherwise the nominal
        # pin could pull a via off its pad while correcting a nearby seam.
        reach=2.*max(part['near'].length,part['far'].length)
        gap=min(physical_moving.distance(pin) if not physical_moving.is_empty else math.inf,
                fixed_vias.distance(pin) if not fixed_vias.is_empty else math.inf)
        reach=min(reach,.95*gap)
        hinges[pin]=max(reach,r.tol*8)
    pins_by_cell=tuple(tuple((pin,reach) for pin,reach in hinges.items() if g.dwithin(pin,r.tol*.05))
                       for g in rigid)
    from .hinge_edges import contour_runs,controls
    hinged=[(q,part) for q,part in zip(rows,sections) if part is not None and part.get('hinge') is not None]
    contours=contour_runs(source,sections,r.tol) if hinged else None
    edge_defs={q['route_identity']:controls(q['route_plan'],part,r._rule_width,contours) for q,part in hinged}
    edge_owner={};face_cells={}
    if edge_defs and physical_count:
        contours=[g.boundary for g in rigid[:physical_count]]
        tree=shapely.STRtree(contours)
        for part in sections:
            if part is None:continue
            for face in (part['near'],part['far']):
                if face.geom_type!='LineString' or face in face_cells:continue
                band=face.buffer(r.tol*3,cap_style='flat')
                nearby=tree.query(band,predicate='intersects')
                if len(nearby):face_cells[face]=int(max(nearby,key=lambda i:contours[i].intersection(band).length))
        for group in edge_defs.values():
            for edge in group:
                band=edge['nominal'].buffer(r.tol*2)
                nearby=tree.query(band,predicate='intersects')
                if len(nearby):
                    edge_owner[edge['id']]=int(max(nearby,key=lambda i:contours[i].intersection(band).length))
    return (sections,rigid,known,domains,physical_count,neighbours,edges,memberships,contacts,
            orig_known,ep_candidates,ep_defaults,ep_meta,between_meta,between_modes,stationary,die_knots,
            source.boundary.buffer(r.tol*4),pins_by_cell,edge_defs,edge_owner,face_cells,_domain_contributors(domains,rows,r.tol))


def assemble(r,source,rows,states,reference=None,full_states=None,*,nominal_key=None,edge_scale=1.):
    from .reconstruction import transform
    from .straight_controls import leaves,representative
    from .between_motion import STATIONARY,anchor_of,equivalent_pose,graph_poses,parse_die_mode,solve_graph_weights
    owner=rows[0]['die'];pose=states[owner];center=r.model.bound.centers[owner];shifted=bool(np.any(pose))
    ref=rows[0]['layer'],rows[0]['index']
    graph=r.branch_nominal.get(nominal_key) if nominal_key is not None else None
    if graph is None:
        graph=_nominal_graph(r,source,rows)
        if nominal_key is not None:r.branch_nominal.put(nominal_key,graph)
    (sections,rigid,known,domains,physical_count,neighbours,edges,memberships,contacts,
     orig_known,ep_candidates,ep_defaults,ep_meta,between_meta,between_modes,stationary,die_knots,
     source_exterior,pins_by_cell,edge_defs,edge_owner,face_cells,contributors_by_domain)=graph
    floating=any(getattr(q['route_plan'],'floating_span',False) for q in rows)
    complex_motion=(stationary and reference is not None and np.any(reference.base)) or bool(die_knots)
    # A partition between DIE owners is a numerical seam, not a third
    # terminal. Both halves must use the same world-space rigid transform.
    seam_anchors={}
    for cell,origin,state in rows[0].get('_shared_poses',()):
        for i in range(physical_count):
            if not orig_known.get(i) and cell.covers(rigid[i].representative_point()):
                seam_anchors[i]=equivalent_pose(center,origin,state)
    complex_motion=complex_motion or bool(seam_anchors)
    absolute_modes=between_modes
    if rows[0].get('motion_reversed'):
        between_modes={i:{'max':'min','min':'max'}.get(mode,mode) for i,mode in between_modes.items()}
    values=solve_graph_weights(physical_count,known,edges,between_modes)
    motions={i:pose*weight for i,weight in values.items()}
    if complex_motion:
        all_states=states if full_states is None else full_states
        anchors={i:(reference.boundary_state(weight) if reference is not None else pose*weight) for i,weight in known.items()}
        point=source.representative_point().coords[0]
        knot_poses={i:equivalent_pose(center,r.model.bound.centers[d],all_states[d])
                    for i,d in die_knots.items() if 0<=d<len(all_states)}
        anchors.update(seam_anchors)
        absolute=graph_poses(physical_count,anchors,edges,absolute_modes,center,point,knot_poses=knot_poses)
        motions={i:reference.local_pose(state) for i,state in absolute.items()} if reference is not None else absolute
        shifted=shifted or any(np.any(s) for s in motions.values())
    mobile=[i for i in range(physical_count) if (i in die_knots) or (values[i]>1e-12 or (complex_motion and np.any(motions[i])))]
    static=[i for i in range(physical_count) if i not in mobile]
    c=_fast_union([rigid[i] for i in mobile]);b=_fast_union([rigid[i] for i in static])
    from .preview import rigid_transform
    from .selection import inverse_geometry
    pin_offsets={}
    for i,pins in enumerate(pins_by_cell):
        for pin,reach in pins:
            target=inverse_geometry(pin,reference.center,reference.base) if reference is not None and np.any(reference.base) else pin
            placed=transform(pin,center,motions[i])
            delta=np.asarray(target.coords[0])-np.asarray(placed.coords[0])
            if np.any(delta):pin_offsets.setdefault(i,[]).append((np.asarray(pin.coords[0]),reach,delta))
    shifted=shifted or bool(pin_offsets)
    step=max(r.tol*8,min(r._rule_width/3,5.))
    overrides={q[:-1]:q[-1] for q in getattr(r.settings,'reconstruction_hinge_edge_overrides',()) if q[:2]==ref} if edge_defs else {}
    changes=[];edge_policy={};edge_moves={};policies={}
    if overrides:
        from .hinge_edges import target_pose
        absolute_states=states if full_states is None else full_states
        zero=np.zeros(3)
        for group in edge_defs.values():
            pair={edge['side']:edge_owner[edge['id']] for edge in group if edge['id'] in edge_owner}
            for edge in group:
                mode=overrides.get(edge['id'])
                if mode is None or edge['id'] not in edge_owner:continue
                cell=edge_owner[edge['id']]
                other=pair.get(1-edge['side'])
                state=target_pose(dict(edge,mode=mode),center,motions[cell],motions.get(other,zero),
                                  r.model.bound.centers,absolute_states,reference)
                edge_policy[edge['id']]=mode
                policies[edge['id']]=state
                die=parse_die_mode(mode)
                active=getattr(r,'active_dies',())
                ref_owner=getattr(reference,'base_owner',-1) if reference is not None else -1
                can_move=lambda i: (
                    i in die_knots and die_knots[i] in active
                    or i is not None and values[i]>1e-12 and owner in active
                    or i is not None and values[i]<1.-1e-12 and ref_owner>=0 and ref_owner in active
                )
                sides=(can_move(cell),can_move(other))
                edge_moves[edge['id']]=(die in active if die is not None else all(sides) if mode=='min'
                                        else mode!=STATIONARY and any(sides))
                if not np.allclose(state,motions[cell],rtol=0.,atol=1.e-11):
                    changes.append((edge,state))
        mask_key=('hinge-runs',nominal_key,tuple(edge['id'] for edge,_ in changes))
        changed_mask=r.branch_nominal.get(mask_key) if nominal_key is not None else None
        if changed_mask is None:
            changed_mask=_fast_union([edge['nominal'].buffer(edge['radius']) for edge,_ in changes])
            if nominal_key is not None:r.branch_nominal.put(mask_key,changed_mask)
    else:changed_mask=shapely.Polygon()
    shifted=shifted or bool(changes)
    # Build rigid cells around hinges directly from distortion-free rigidly
    # translated boundary runs with endpoint-only bridging. Explicit boundary
    # edge policies always take precedence over center-shape motion.
    runs={};built_cells={};built_faces={};built_edges={};built_ok=True
    if edge_defs and shifted:
        from .hinge_edges import build_hinged_cells
        built_cells,built_faces,built_edges,runs,built_ok=build_hinged_cells(
            rigid,physical_count,edge_defs,edge_owner,face_cells,policies,motions,center,reference,edge_scale,r.tol,
            nominal_cache=r.branch_nominal,nominal_key=nominal_key)

    def local_edges(xy,out,index=None):
        if not runs or not len(xy):return out
        from .hinge_edges import place_runs
        return place_runs(xy,out,runs.values() if index is None else (runs.get(index,()),),r.tol)

    def correct(xy,out,index,weight=1.):
        for pin,radius,delta in pin_offsets.get(index,()):
            q=np.clip(1.-np.linalg.norm(xy-pin,axis=1)/radius,0.,1.)
            out+=(q*q*(3.-2.*q)*weight)[:,None]*delta
        return out

    def cell_coordinates(xy,index,local):
        out=correct(xy,rigid_transform(xy,center,motions[index]),index)
        return local_edges(xy,out,index) if local else out

    straight=[]
    if face_cells and shifted:
        hinged={part[name] for part in sections if part is not None and part.get('hinge') is not None
                for name in ('near','far')} if not runs else face_cells
        for face,cell in face_cells.items():
            if face not in hinged:continue
            xy=np.asarray(face.coords)[[0,-1]]
            if face in built_faces:
                out=np.asarray(built_faces[face].coords)[[0,-1]]
            else:
                out=cell_coordinates(xy,cell,cell in runs)
            direction=xy[1]-xy[0];length2=float(direction@direction)
            if length2>r.tol**2:straight.append((face,cell,xy,out,direction,length2))

    def keep_straight(xy,out,index=None):
        for _,cell,original,posed,direction,length2 in straight:
            if index is not None and cell!=index:continue
            delta=xy-original[0];positions=(delta@direction)/length2
            candidates=(positions>=-1e-8)&(positions<=1.+1e-8)
            if not candidates.any():continue
            hits=np.flatnonzero(candidates)
            hits=hits[np.linalg.norm(delta[hits]-positions[hits,None]*direction,axis=1)<=r.tol*.02]
            out[hits]=posed[0]+positions[hits,None]*(posed[1]-posed[0])
        return out

    def moved_cell(g,index,*,mesh=False):
        local=index in runs
        if local and g.geom_type=='LineString':
            for run,_,target in runs[index]:
                if run==g:return shapely.LineString(target)
                if run==g.reverse():return shapely.LineString(target[::-1])
        if index not in pin_offsets and not local:
            return transform(g,center,motions[index]) if np.any(motions[index]) else g
        if mesh and not local:
            dense_key=(nominal_key,'pin-mesh',index,g)
            dense=r.branch_nominal.get(dense_key) if nominal_key is not None else None
            if dense is None:
                dense=shapely.segmentize(g,step)
                if nominal_key is not None:r.branch_nominal.put(dense_key,dense)
            g=dense
        return shapely.transform(g,lambda xy:keep_straight(xy,cell_coordinates(xy,index,local),index))
    posed_rigid=[(built_cells[i] if i in built_cells else clean_overlay(moved_cell(g,i,mesh=True),r.tol)) if shifted else g for i,g in enumerate(rigid[:physical_count])]
    def less_motion():
        return assemble(r,source,rows,states,reference,full_states,nominal_key=nominal_key,
                        edge_scale=.5*edge_scale if edge_scale>.125 else 0.)
    if runs and edge_scale and (not built_ok or any(not g.is_valid or g.is_empty for g in posed_rigid)):
        return less_motion()
    cposed=_fast_union([posed_rigid[i] for i in mobile])
    bposed=_fast_union([posed_rigid[i] for i in static])
    style=r.settings.reconstruction_style
    def deform(g,ids,domain_index):
        if not shifted:return g
        weight_key=(nominal_key,domain_index,style)
        field=r.branch_nominal.get(weight_key) if nominal_key is not None else None
        if field is None:
            # In straight mode map the real vertices. Adding samples along a
            # straight edge and moving them independently creates a curve.
            dense=g if style=='linear' else shapely.segmentize(g,step)
            points=shapely.points(shapely.get_coordinates(dense))
            distances=np.asarray([shapely.distance(points,rigid[i]) for i in ids])
            power={'linear':1,'c1':2,'c2':3,'arc':2}[style]
            weights=np.maximum(distances,r.tol*1e-6)**(-power);weights/=weights.sum(axis=0)
            on_seam=np.min(distances,axis=0)<=r.tol*.05
            field=dense,weights,on_seam,np.argmin(distances,axis=0)[on_seam]
            if nominal_key is not None:r.branch_nominal.put(weight_key,field)
        dense,weights,on_seam,nearest=field
        def coordinates(xy):
            states=np.asarray([motions[i] for i in ids])
            interpolated=weights.T@states
            interpolated[on_seam]=states[nearest]
            # Interpolated angle and translation match each floating rigid block
            # exactly at its boundary; smoothing order sets the endpoint slope.
            v=xy-center;angles=interpolated[:,2];co=np.cos(angles);si=np.sin(angles)
            out=np.column_stack([co*v[:,0]-si*v[:,1],si*v[:,0]+co*v[:,1]])+center+interpolated[:,:2]
            for j,i in enumerate(ids):
                if i not in pin_offsets:continue
                weight=weights[j].copy()
                weight[on_seam]=(nearest==j)
                correct(xy,out,i,weight)
            return keep_straight(xy,local_edges(xy,out))
        return shapely.transform(dense,coordinates)
    result=[];visible_memberships={};static_domains=[]
    for domain_index,(group,ids,touching) in enumerate(zip(domains,neighbours,contacts)):
        cancel_check()
        contributors=[(rows[i],sections[i]) for i in contributors_by_domain[domain_index]]
        members=[q for q,part in contributors]
        if not members:continue
        manual=any(m.get('manual') for m in members)
        if not ids and not manual and not any(m.get('boxed') for m in members):continue
        q=dict(members[0]);posed=None;flow_steps=0
        hinge_parts=[part for _,part in contributors if part is not None and part.get('hinge') is not None]
        q.pop('serial_between_block',None)
        q.pop('local_boundary_states',None)
        high=max((values[i] for i in ids),default=0.);low=min((values[i] for i in ids),default=0.)
        if not manual and not complex_motion and high<=1e-10 and not floating and not any(m.get('boxed') or m.get('loop_cut') for m in members) and not any(
                memberships[i]>1 and i not in known for i in touching):
            # A fixed-only isolated cut is not a transition. Its material
            # still belongs to the feature when another domain is emitted.
            static_domains.append(group)
            continue
        explicit_faces=bool(manual or floating or complex_motion or hinge_parts or any(m.get('independent_cut') for m in members))
        val_sig=tuple((i,round(values[i],10)) for i in ids)
        dface_key=('domain-faces-v137',nominal_key,domain_index,val_sig,explicit_faces) if nominal_key is not None else None
        cached_faces=r.branch_nominal.get(dface_key) if dface_key is not None else None
        if cached_faces is None:
            guides=[_fast_union([part[name] for _,part in contributors if part is not None]) for name in ('near','far')]
            physical_boundaries={i:rigid[i].boundary for i in touching}

            def adjacent_cell(cut):
                if cut in face_cells and face_cells[cut] in physical_boundaries:return face_cells[cut]
                if not physical_boundaries or cut.is_empty or cut.geom_type!='LineString':return None
                ribbon=cut.buffer(r.tol*3,cap_style='flat')
                lengths=[(g.intersection(ribbon).length,i) for i,g in physical_boundaries.items()]
                overlap,i=max(lengths)
                return i if overlap>r.tol*4 else None

            def face(weight,side):
                if hinge_parts:
                    return hinge_parts[0]['far' if side else 'near']
                seam=interior_interfaces(source,group,[rigid[i] for i in ids if i<physical_count and abs(values[i]-weight)<1e-10],r.tol,exterior=source_exterior)
                if len(contributors)==1 and contributors[0][1] is not None and (manual or floating or members[0].get('independent_cut')):
                    requested=contributors[0][1]['far' if side else 'near']
                    if adjacent_cell(requested) is not None:
                        if requested.difference(group.boundary.buffer(r.tol*3)).length<=r.tol*8:return requested
                    all_seams=interior_interfaces(source,group,[rigid[i] for i in touching],r.tol,exterior=source_exterior)
                    if not all_seams.is_empty:
                        other=contributors[0][1]['near' if side else 'far']
                        return representative(all_seams,other,r.tol,focus=requested)
                if any(m.get('strict_box') is not None for m in members):
                    name='near' if side==0 else 'far'
                    chosen=[p[name] for m,p in contributors if m.get('strict_box') is not None and p is not None
                            and p[name].geom_type=='LineString' and p[name].length>r.tol
                            and p[name].intersection(group.buffer(r.tol*4)).length>=p[name].length-r.tol*8]
                    if chosen:seam=_fast_union(chosen)
                terminals=[]
                for member in members:
                    plan=member['route_plan'];s=member['interval'][side]
                    endpoint=plan.route.coords[0 if side==0 else -1]
                    landing=plan.land if side==0 else shapely.union_all(plan.anchors)
                    whole=(s==0 if side==0 else abs(s-plan.length)<=r.tol)
                    if side==0 and plan.allows_pad_point and (whole or landing.difference(group).area<=r.tol*r.tol):
                        actual=getattr(plan,'terminal_vias',((),()))[side]
                        terminal=min(actual,key=lambda g:g.distance(shapely.Point(endpoint))).centroid if actual else shapely.Point(endpoint)
                        terminals.append(terminal)
                return shapely.union_all([seam,*terminals])

            def full_blade(cut,side):
                blades=[part[side] for _,part in contributors if part is not None and part[side].geom_type=='LineString']
                if not blades:return cut
                blade=min(blades,key=lambda g:g.hausdorff_distance(cut))
                return blade if blade.hausdorff_distance(cut)<=r.tol*12 else cut

            near_orig,far_orig=face(high,0),face(low,1)
            is_hinge_tri=False
            if hinge_parts and near_orig.geom_type=='LineString' and far_orig.geom_type=='LineString':
                tip=np.asarray(hinge_parts[0]['hinge'].coords[0])
                is_hinge_tri=(group.symmetric_difference(shapely.Polygon([tip,*[max(blade.coords,key=lambda xy:math.dist(xy,tip)) for blade in (near_orig,far_orig)]])).area<=r.tol*group.length)
            float_cells=(adjacent_cell(near_orig),adjacent_cell(far_orig)) if (floating and not hinge_parts) else (None,None)
            full_near,full_far=full_blade(near_orig,'near'),full_blade(far_orig,'far')
            near_disp=representative(near_orig,far_orig,r.tol,focus=guides[0] if not guides[0].is_empty else None)
            remaining=[g for g in leaves(far_orig,r.tol) if near_disp.is_empty or g.hausdorff_distance(near_disp)>r.tol*8]
            far_disp=representative(shapely.GeometryCollection(remaining),near_disp,r.tol,focus=guides[1] if not guides[1].is_empty else None)
            near_disp=display_blade(near_disp,near_orig,[p['near'] for _,p in contributors if p is not None],r.tol)
            far_disp=display_blade(far_disp,shapely.union_all(remaining),[p['far'] for _,p in contributors if p is not None],r.tol)
            near_cell=adjacent_cell(near_disp) if explicit_faces else None
            far_cell=adjacent_cell(far_disp) if explicit_faces else None
            cached_faces=(near_orig,far_orig,is_hinge_tri,float_cells,full_near,full_far,near_disp,far_disp,near_cell,far_cell)
            if dface_key is not None:r.branch_nominal.put(dface_key,cached_faces)
        near_original,far_original,is_hinge_tri,float_cells,full_near,full_far,nearcut,farcut,near_cell,far_cell=cached_faces
        posed_faces={blade:shapely.LineString(xy) for blade,_,_,xy,_,_ in straight
                    if blade in (near_original,far_original)}
        if hinge_parts and shifted and len(posed_faces)==2 and is_hinge_tri:
            pin=hinge_parts[0]['hinge'];tip=np.asarray(pin.coords[0]);far_ends=[];posed_pin=None
            for blade in (near_original,far_original):
                ends=np.asarray(blade.coords)[[0,-1]]
                endpoint=int(np.argmax(np.linalg.norm(ends-tip,axis=1)))
                far_ends.append(posed_faces[blade].coords[endpoint])
                if posed_pin is None:posed_pin=posed_faces[blade].coords[1-endpoint]
            from .hinge_edges import triangle_patch
            cut_nodes=[]
            for blade in (near_original,far_original):
                cid=face_cells.get(blade)
                if cid in built_cells and not built_cells[cid].is_empty:
                    cut_nodes.extend(shapely.get_coordinates(built_cells[cid].exterior))
            triangle=triangle_patch(posed_pin,far_ends,style,edge_defs.get(q['route_identity'],()),runs,r.tol,cut_nodes=cut_nodes)
            if triangle.is_valid and triangle.area>r.tol**2:posed=triangle
        # A common trunk with exactly two material seams is a normal strip,
        # even if several terminal paths share it. Use endpoint-matched curves
        # instead of a distance field which can pinch its two sides inward.
        if floating and not hinge_parts and shifted and style=='linear':
            moving_cell,fixed_cell=float_cells
            if moving_cell is not None and fixed_cell is not None and moving_cell!=fixed_cell:
                shape_key=(nominal_key,domain_index,'floating-linear',near_original,far_original)
                outline=r.branch_nominal.get(shape_key) if nominal_key is not None else None
                if outline is None:
                    outline=(_straight_link_outline(group,near_original,far_original,r.tol),)
                    if nominal_key is not None:r.branch_nominal.put(shape_key,outline)
                if outline[0] is not None:
                    xy=tuple(rigid_transform(face,center,motions[cell]) for face,cell in zip(outline[0],(moving_cell,fixed_cell)))
                    candidate=shapely.Polygon(np.vstack(xy))
                    if candidate.is_valid and candidate.area>r.tol**2:posed=candidate
        if posed is None and not floating and not hinge_parts and not complex_motion and shifted and style in ('linear','arc') and near_original.geom_type=='LineString' and far_original.geom_type=='LineString' and high>1-1e-10 and low<1e-10 and not any(m.get('strict_box') is not None for m in members):
            from .connection_curves import endpoint_active
            plan=q['route_plan'];part=dict(A=group,B=b,C=c,near=full_near,far=full_far,a=q['interval'][0],b=q['interval'][1],angles=q.get('boundary_angles',(0.,0.)))
            try:
                candidate=endpoint_active(part,plan,center,pose,style)
                # Keep only a connected, valid candidate, preserving branch
                # material outside this transition; final whole-net guard runs.
                if candidate.is_valid and candidate.geom_type=='Polygon' and not candidate.is_empty:posed=candidate
            except (ValueError,shapely.errors.GEOSException):pass
        if posed is None:
            first=motions[ids[0]] if ids else np.zeros(3)
            same=all(i not in pin_offsets and np.max(abs(motions[i]-first))<=1e-10 for i in ids)
            posed=transform(group,center,first) if same and not (changes and group.intersects(changed_mask)) else deform(group,ids,domain_index)
        valid=not posed.is_empty and posed.is_valid and posed.geom_type=='Polygon'
        if not valid and not hinge_parts and style!='linear':
            from .continuous_warp import domain_poses
            alternative,flow_steps=domain_poses(group,[rigid[i] for i in ids],[motions[i] for i in ids],center,r._rule_width,r.tol)
            if alternative is None:
                # Large common copper can contain overlapping moving/fixed
                # landing reservations. Those overlapping virtual reservations
                # cannot both be rigid. Preserve the real material interfaces;
                # terminal coverage is checked on the resulting physical net.
                physical=[i for i in ids if i<physical_count]
                if physical:alternative,flow_steps=domain_poses(group,[rigid[i] for i in physical],[motions[i] for i in physical],center,r._rule_width,r.tol)
            if alternative is not None:posed=alternative;valid=True
        invalid_box=any(q.get('box_invalid') for q in members)
        if nearcut.geom_type in ('Point','MultiPoint'):high=1.
        if near_cell is not None:high=values[near_cell]
        if far_cell is not None:low=values[far_cell]
        left=motions[near_cell] if near_cell is not None else pose*high
        right=motions[far_cell] if far_cell is not None else pose*low
        missing_face=farcut.is_empty or nearcut.is_empty
        if missing_face and not any(m.get('boxed') for m in members):continue
        valid=valid and not invalid_box and not missing_face and bool(ids)
        if not valid:posed=clean_overlay(posed,r.tol) if not posed.is_empty else group
        warning=q['warning'] if valid else ('框选动区缺少有效的分支连接截面' if missing_face or invalid_box else '分叉动区型变折叠，保留轮廓并标记')
        for i in touching:visible_memberships[i]=visible_memberships.get(i,0)+1
        q.update(regions=dict(A=posed,B=bposed,C=cposed),nominal_regions=dict(A=group,B=b,C=c),
                 bridge=posed,movable=c,moved=cposed,fixed=bposed,immovable=bposed,span=group,
                 moved_cut=transform(nearcut,center,left),cut=nearcut,extra_cut=transform(farcut,center,right),
                 nominal_extra_cut=farcut,drc_cut_paths=tuple(dict.fromkeys(member['route_plan'].extended_route()[0] for member in members)),endpoint_weights=(high,low),
                 fallback_regions=dict(A=shapely.Polygon(),B=bposed,C=cposed),connection_failed=not valid,valid=valid,missing_region=group,
                 warning=warning,box_invalid=invalid_box or missing_face,
                 box_groups=tuple(sorted({g for member in members for g in member.get('box_groups',())})),
                 crossed_via=any(m.get('crossed_via') for m in members),
                 independent_cut=any(m.get('independent_cut') for m in members),
                 graph_members=tuple(members),route_identity='graph:'+':'.join(sorted(v['route_identity'] for v in members))+'@'+str(domain_index),
                 source_scope_complete=False,flow_steps=flow_steps,bridge_area_um2=posed.area,movable_area_um2=c.area,moved_area_um2=cposed.area,fixed_area_um2=b.area,
                 whole_landing=nearcut.geom_type in ('Point','MultiPoint'),whole_fixed_landing=farcut.geom_type in ('Point','MultiPoint'),
                 via_refs=tuple(sorted({ref for v in members for ref in v['via_refs']})))
        if hinge_parts:
            pin=hinge_parts[0]['hinge']
            q['hinge']=pin
            q['posed_hinge']=pin
            if posed_faces:
                nominal_face=next(iter(posed_faces))
                tips=np.asarray(nominal_face.coords)[[0,-1]]
                tip=int(np.argmin(shapely.distance(shapely.points(tips),pin)))
                q['posed_hinge']=shapely.Point(posed_faces[nominal_face].coords[tip])
            def _edge_die(eid):
                pol=edge_policy.get(eid)
                if pol==STATIONARY or not edge_moves.get(eid):return None
                d=parse_die_mode(pol)
                return d if d is not None else owner
            q['hinge_edges']=tuple(dict(edge,mode=edge_policy.get(edge['id']),moves=edge_moves.get(edge['id']),
                                       owner=_edge_die(edge['id']),
                                       geometry=built_edges.get(edge['id']) if shifted and edge['id'] in built_edges
                                                else (moved_cell(edge['nominal'],edge_owner[edge['id']],mesh=bool(changes)) if shifted else edge['nominal']))
                                  for member in members for edge in edge_defs.get(member['route_identity'],())
                                  if edge['id'] in edge_owner)
        for name,cut in (('moved_cut',nearcut),('extra_cut',farcut)):
            if cut in posed_faces:q[name]=posed_faces[cut]
        if changes or built_cells or (runs and edge_scale<1.):q.update(hinge_moved=True,hinge_edit_mask=changed_mask)
        result.append(q)
        if explicit_faces:q['local_boundary_states']=(left,right)
    if runs and edge_scale:
        # Reject folds before the union erases their physical witnesses.
        if any(not q['valid'] for q in result):return less_motion()
        copper=[*posed_rigid,*(q['bridge'] for q in result)]
        tree=shapely.STRtree(copper)
        for i,j in zip(*tree.query(copper,predicate='intersects')):
            if i>=j:continue
            if not shapely.relate_pattern(copper[i],copper[j],'2********'):continue
            if copper[i].intersection(copper[j]).area>max(r.tol**2,r.tol*min(copper[i].length,copper[j].length)*.01):
                return less_motion()
    if result:
        # All domains report the same complete rigid material, including
        # fixed-only cuts that follow no moving terminal.
        if static_domains:
            b=_fast_union([b,*static_domains]);bposed=_fast_union([bposed,*static_domains])
            for q in result:
                q['nominal_regions']['B']=b
                for name in ('regions','fallback_regions'):q[name]['B']=bposed
                q.update(fixed=bposed,immovable=bposed,fixed_area_um2=bposed.area)
        between_blocks=[]
        for i,count in sorted(visible_memberships.items()):
            if (count<2 and not (floating and i not in orig_known)) or rigid[i].area<=r.tol**2:continue
            ax,ay=anchor_of(rigid[i])
            mode,custom=('average',False) if i in known else between_meta[i]
            between_blocks.append(dict(ref=ref,id=(*ref,ax,ay),nominal=rigid[i],geometry=posed_rigid[i],
                                       mode=mode,custom=custom,weight=values[i],locked=i in orig_known,floating=floating))
        result[0]['between_blocks']=tuple(between_blocks)
        endpoint_blocks=[]
        for i in sorted(ep_candidates):
            ax,ay=anchor_of(rigid[i])
            ep_mode,ep_custom=ep_meta[i]
            endpoint_blocks.append(dict(
                ref=ref,id=(*ref,ax,ay),kind='moving' if orig_known[i]>=0.5 else 'fixed',
                default_mode=ep_defaults[i],mode=ep_mode,custom=ep_custom,
                nominal=rigid[i],geometry=posed_rigid[i],owner=owner,
                moves=(ep_mode=='follow' and owner in getattr(r,'active_dies',(owner,))),locked=False,
            ))
        result[0]['endpoint_blocks']=tuple(endpoint_blocks)
        result[0]['branch_rigid']=(*zip(rigid[:physical_count],posed_rigid),*((g,g) for g in static_domains))
        if edge_scale<1.:
            for q in result:
                if q.get('hinge_edges'):
                    q['edge_motion_limited']=True
                    q['warning']='单侧边线设定受当前姿态的铜形约束，保留连续铜并缩减局部位移'
    return result


def consolidate(r,pieces,states,local_states=None,owner_frames=None,*,shared=None):
    groups={};other=[]
    for q in pieces:
        if q.get('graph_branch') and q.get('route_plan') is not None:groups.setdefault((q['layer'],q['index'],q['die'],q['route_plan'].source.wkb),[]).append(q)
        else:other.append(q)
    for rows in groups.values():
        source=rows[0]['route_plan'].source
        posed=(local_states or {}).get((rows[0]['layer'],rows[0]['index']),states)
        ref=(rows[0]['layer'],rows[0]['index'])
        ref_overrides=tuple(o for o in getattr(r.settings,'reconstruction_between_overrides',()) if (o[0],o[1])==ref)
        ref_ep_overrides=tuple(o for o in getattr(r.settings,'reconstruction_endpoint_overrides',()) if (o[0],o[1])==ref)
        ref_edge_overrides=tuple(o for o in getattr(r.settings,'reconstruction_hinge_edge_overrides',()) if o[:2]==ref)
        reference=(owner_frames or {}).get((ref,rows[0]['die']))
        from .between_motion import parse_die_mode
        die_override_states=tuple(states[owner].tobytes() for o in (*ref_overrides,*ref_edge_overrides)
                                  if (owner:=parse_die_mode(o[-1])) is not None and owner<len(states))
        wkb_memo=getattr(r,'_wkb_memo',None)
        if wkb_memo is None:
            wkb_memo={}
            r._wkb_memo=wkb_memo
        def _wkb(g):
            if g is None:return None
            gid=id(g)
            b=wkb_memo.get(gid)
            if b is None or b[0] is not g:
                b=(g,g.wkb)
                if len(wkb_memo)>4096:wkb_memo.clear()
                wkb_memo[gid]=b
            return b[1]
        def geometry_key(row):
            section=row.get('branch_section')
            return (row['route_identity'],row['interval'],row['boundary_angles'],row.get('manual'),row.get('boxed'),row.get('box_groups'),row.get('independent_cut'),
                    tuple(_wkb(row['nominal_regions'][k]) for k in 'ABC'),
                    tuple(_wkb(row.get(k))
                          for k in ('moving_nominal','fixed_nominal','ownership_seam','strict_box')),
                    tuple(_wkb(section[k]) for k in ('near','far')) if section else ())
        nominal_key=(ref,rows[0]['die'],_wkb(source),tuple(map(geometry_key,rows)))
        cache_key=('branch-assembly-edges-v137',r.rules.identity,r.settings.reconstruction_style,
                   getattr(r.settings,'reconstruction_between_motion','max'),ref_overrides,ref_ep_overrides,ref_edge_overrides,
                   tuple(getattr(q['route_plan'],'via_crossing_overrides',(None,None)) for q in rows),
                   tuple(r.model.bound.centers[rows[0]['die']]),posed[rows[0]['die']].tobytes(),die_override_states,
                   None if reference is None else reference.base.tobytes(),
                   nominal_key,tuple(q.get('motion_reversed') for q in rows))
        if shared:
            rows=[dict(q,_shared_poses=shared) for q in rows]
            cache_key=(*cache_key,tuple((cell,tuple(center),tuple(state)) for cell,center,state in shared))
        cached=r.geometry_pool.get(cache_key)
        if cached is not None:
            other.extend(dict(q,regions=dict(q['regions'])) for q in cached);continue
        try:
            assembled=assemble(r,source,rows,posed,reference,full_states=states,nominal_key=nominal_key)
            r.geometry_pool.put(cache_key,tuple(dict(q,regions=dict(q['regions'])) for q in assembled))
            other.extend(assembled)
        except shapely.errors.GEOSException as exc:
            # A numerical failure is a failed connection with retained posed
            # copper; the moving side must not be frozen at the nominal spot.
            empty=shapely.Polygon()
            for row in rows:
                regions=row.get('regions') or {}
                fixed=regions.get('B');moved=regions.get('C')
                fixed=source if fixed is None or fixed.is_empty else fixed
                moved=empty if moved is None else moved
                other.append(dict(row,valid=False,connection_failed=True,graph_branch=False,
                    warning='分叉型变布尔运算未通过；保留动/静铜并标记连接：'+str(exc),
                    missing_region=row['nominal_regions']['A'],source_scope_complete=False,branch_rigid_unresolved=True,
                    regions=dict(A=empty,B=fixed,C=moved),bridge=empty,moved=moved,fixed=fixed,
                    bridge_area_um2=0.,moved_area_um2=moved.area,fixed_area_um2=fixed.area))
    if shared is None:
        shared_blocks(r,groups,other,states,local_states,owner_frames)
    return other


def shared_blocks(r,groups,assembled,states,local_states,owner_frames):
    """Resolve a shared middle once, then apply it in both local graphs."""
    from .between_motion import component_modes,pair_middle_pose,parse_die_mode,STATIONARY
    from .reconstruction import transform
    multi={}
    for (layer,index,owner,_),rows in groups.items():
        ref=(layer,index)
        if (ref,owner) not in (owner_frames or {}):
            multi.setdefault(ref,{}).setdefault(owner,[]).extend(rows)
    for q in assembled:
        ref=(q['layer'],q['index'])
        if ref in multi and not q.get('graph_members') and q.get('route_plan') is not None:
            multi[ref].setdefault(q['die'],[]).append(q)
    for ref,by_owner in multi.items():
        if len(by_owner)<2:continue
        rows=[q for q in assembled if (q['layer'],q['index'])==ref]
        if not rows or any(q.get('route_plan') is None for q in rows):continue
        key=('shared-v128',ref,tuple((q['die'],q['nominal_regions']['A']) for q in rows))
        cells=r.branch_nominal.get(key)
        if cells is None:
            existing=[b for q in rows for b in q.get('between_blocks',()) if not b.get('locked')]
            blocks=fixed_between_owners(rows[0]['source'],rows,existing,ref,r.tol,r.vias_by_target.get(ref,()))
            cells=tuple(b['nominal'] for b in blocks if not any(
                b['nominal'].intersection(v['poly']).area>r.tol**2 for v in r.stays if v['net']==rows[0]['net']))
            r.branch_nominal.put(key,cells)
        if not cells:continue
        modes=component_modes(r.settings,ref,dict(enumerate(cells)),r.tol)
        centers=r.model.bound.centers
        changes=[];published=[]
        for i,cell in enumerate(cells):
            mode,custom=modes[i]
            # Preserve existing unedited projects' stationary seam.
            if not custom:mode=STATIONARY
            owners=sorted({q['die'] for q in rows if q['nominal_regions']['A'].dwithin(cell,2*r.tol)})
            if len(owners)<2:continue
            a,b=owners[:2]
            origin,state=pair_middle_pose(cell,centers[a],states[a],centers[b],states[b],mode,centers=centers,states=states)
            if np.any(state):changes.append((cell,origin,state))
            from .between_motion import anchor_of
            die=parse_die_mode(mode)
            moves=die in r.active_dies if die is not None else mode!=STATIONARY and bool(set(owners)&r.active_dies)
            published.append(dict(ref=ref,id=(*ref,*anchor_of(cell)),nominal=cell,geometry=transform(cell,origin,state),
                                  mode=mode,custom=custom,moves=moves,locked=False,
                                  owner=die if die is not None else (a if mode!=STATIONARY and moves else None),
                                  candidate_owners=tuple(owners)))
        if changes:
            work=[]
            for batch in by_owner.values():
                for q in batch:
                    if not q.get('graph_branch'):
                        q=dict(q,graph_branch=True,branch_section=dict(q['nominal_regions'],
                               near=q['cut'],far=q['nominal_extra_cut'],a=q['interval'][0],b=q['interval'][1]))
                    work.append(q)
            updated=consolidate(r,work,states,
                                local_states,owner_frames,shared=tuple(changes))
            if not updated:continue
            assembled[:]=[q for q in assembled if (q['layer'],q['index'])!=ref]+updated
            rows=updated
        for q in rows:
            if q.get('between_blocks'):
                q['between_blocks']=tuple(b for b in q['between_blocks'] if not b.get('locked') or
                        not any(cell.covers(b['nominal'].representative_point()) for cell in cells))
        rows[0]['shared_blocks']=published


def editable_piece(piece,point,kind=None):
    if not piece.get('graph_members'):return piece
    p=shapely.Point(point)
    names=('extra_cut',) if kind=='extra' else ('moved_cut',) if kind=='moved' else ('moved_cut','extra_cut')
    side=1 if kind=='extra' else 0
    controls=shapely.get_parts(piece[names[0]])
    nearest=min((g for g in controls if not g.is_empty),key=lambda g:g.distance(p),default=None)
    point_mode=nearest is not None and nearest.geom_type=='Point'
    def distance(q):
        if point_mode:
            plan=q['route_plan'];endpoint=shapely.Point(plan.route.coords[-1 if side else 0])
            if not side:
                # The posed terminal for this path, not the union of all ports.
                actual=q.get('moving_handle_endpoint')
                if actual is not None:return actual.distance(p)
            return endpoint.distance(p)
        return min(q[name].distance(p) for name in names)
    member=min(piece['graph_members'],key=distance)
    companions=[];side=1 if kind=='extra' else 0;name=names[0]
    if kind in ('moved','extra'):
        nearest_distance=distance(member);tol=member['route_plan'].tolerance
        whole=point_mode or piece[name].geom_type in ('Point','MultiPoint')
        # A common trunk cut belongs to several terminal paths. Editing just
        # one of them left the other path's A over it, so the boundary appeared
        # frozen. Couple only coincident cuts / the SAME terminal, not branches
        # elsewhere on the net; after a fork they become separate controls.
        endpoint=shapely.Point(member['route_plan'].route.coords[0 if side==0 else -1])
        for row in piece['graph_members']:
            candidate=shapely.Point(row['route_plan'].route.coords[0 if side==0 else -1])
            # A common seam may be assembled from slightly skew source cuts.
            # Distance at the cursor alone misses the other contributors and
            # leaves their overlapping A domains pinned. Couple contributors to
            # THIS connected visible seam, not separate fork faces elsewhere.
            shared_face=(not whole and nearest is not None and nearest.geom_type=='LineString'
                         and row[name].intersection(nearest.buffer(tol*4)).length>tol*16)
            if shared_face or distance(row)<=nearest_distance+tol*4 or (whole and candidate.distance(endpoint)<=tol*4):companions.append(row)
    if point_mode and kind in ('moved','extra'):
        # A union can swallow an individual path cut while retaining another
        # branch's seam. A displayed terminal point starts at that terminal,
        # not at the now-internal member's old arclength (which caused jumps).
        def at_terminal(row):
            plan=row['route_plan'];a,b=row['interval']
            origin=shapely.Point(plan.route.coords[-1 if side else 0])
            return dict(row,interval=(a,plan.length) if side else (0.,b),
                        **{name:nearest,**({} if side else {'cut':origin})})
        member=at_terminal(member);companions=[at_terminal(row) for row in companions]
    pose={name:piece[name] for name in ('endpoint_weights','boundary_states','boundary_center','local_boundary_states','relative_pose') if name in piece}
    return dict(member,**pose,graph_edit=True,drag_members=tuple(dict(row,**pose) for row in companions))
