"""Recover a holed conductor whose independently posed partitions fold or separate."""
import numpy as np
import shapely

from .reconstruction_route import union_region_masks
from .topology_checks import same_connections


def recover(solver, ref, source, pieces, states, failed_copper):
    """Transport the original outline and edited cuts through one continuous field."""
    if source.geom_type != 'Polygon' or not source.interiors:
        return None
    if failed_copper.geom_type == 'Polygon' and len(failed_copper.interiors) == len(source.interiors) and not any(q['connection_failed'] for q in pieces):
        return None
    if not any(q.get('loop_cut') or any(member.get('loop_cut') for member in q.get('graph_members', ())) for q in pieces):
        return None
    if any(q.get('strict_box') is not None or q.get('box_invalid') for q in pieces):
        return None
    moving = solver.vias_by_target.get(ref, ())
    owners = {v['owner'] for v in moving}
    if len(owners) != 1 or next(iter(owners)) < 0:
        return None
    net = pieces[0]['net']
    tol = solver.tol
    owner = next(iter(owners))
    state, center = states[owner], solver.model.bound.centers[owner]
    if not np.any(state):
        return None
    from .reconstruction import transform

    key=('holed-copper-anchors',ref)
    supports=solver.branch_nominal.get(key)
    if supports is None:
        from .drc_rules import effective_clearances
        rules=effective_clearances(solver.rules.for_ref(*ref),solver.settings)
        fixed = [v['poly'] for v in solver.stays if v['net']==net and v['poly'].intersects(source)]
        mobile = [v['poly'] for v in moving]
        if not fixed or solver.settings.links_fixed_vias:
            return None
        mobile_pad = union_region_masks([g.buffer(rules.moving_annulus_um) for g in mobile],tol)
        fixed_pad = union_region_masks([g.buffer(rules.annulus_um) for g in fixed],tol)
        if mobile_pad.intersects(fixed_pad):
            return None
        supports=mobile,fixed,mobile_pad,fixed_pad
        solver.branch_nominal.put(key,supports)
    mobile,fixed,mobile_pad,fixed_pad=supports
    style=solver.settings.reconstruction_style
    step=max(tol*16,min(solver.construction(ref)[0]/3,5.))
    def field(geometry):
        # Every mask and outline uses the same displacement at any shared point.
        cache_key=('holed-copper-field',ref,style,geometry.wkb)
        ready=solver.branch_nominal.get(cache_key)
        if ready is not None:
            return ready
        dense=shapely.segmentize(geometry,step)
        coords=shapely.get_coordinates(dense)
        points=shapely.points(coords)
        a=shapely.distance(points,mobile_pad)
        b=shapely.distance(points,fixed_pad)
        weight=b/(a+b)
        if style in ('c1','arc'):
            weight=weight**2*(3.-2.*weight)
        elif style=='c2':
            weight=weight**3*(10.-15.*weight+6.*weight**2)
        xy=coords-center
        ready=(dense,xy,weight)
        solver.branch_nominal.put(cache_key,ready)
        return ready

    def pose(geometry):
        if geometry.is_empty:
            return geometry
        dense,xy,weight=field(geometry)
        theta=weight*state[2]
        c,s=np.cos(theta),np.sin(theta)
        points=np.column_stack((xy[:,0]*c-xy[:,1]*s,xy[:,0]*s+xy[:,1]*c))
        return shapely.set_coordinates(dense,points+center+weight[:,None]*state[:2])

    try:
        candidate=pose(source)
        if not candidate.is_valid or not same_connections(source,candidate,(),[*(transform(g,center,state) for g in mobile),*fixed],tol):
            return None
        zones=[union_region_masks([pose(q['nominal_regions']['A'])],tol).intersection(candidate) for q in pieces]
        if any(g.is_empty for g in zones):
            return None
        active=union_region_masks(zones,tol)
        rigid=candidate.difference(active)
        nominal_moving=union_region_masks([q['nominal_regions']['C'] for q in pieces],tol)
        mobile_copper=union_region_masks([pose(nominal_moving)],tol).intersection(rigid)
        fixed_copper=rigid.difference(mobile_copper)
        controls=[]
        for q in pieces:
            boundary=[]
            boundary_states=[]
            for key in ('cut','nominal_extra_cut'):
                cut=q.get(key)
                cut_state=state*field(cut.centroid)[2][0] if cut is not None and not cut.is_empty else np.zeros(3)
                boundary_states.append(cut_state)
                boundary.append(transform(cut,center,cut_state) if cut is not None else None)
            controls.append((*boundary,tuple(boundary_states)))
    except shapely.errors.GEOSException:
        return None
    for q,active,(near,far,boundary_states) in zip(pieces,zones,controls):
        q.pop('branch_conflict',None)
        q.pop('branch_rigid_unresolved',None)
        q.update(regions=dict(A=active,B=fixed_copper,C=mobile_copper), bridge=active,
                 fixed=fixed_copper, moved=mobile_copper, immovable=fixed_copper,
                 bridge_area_um2=active.area, fixed_area_um2=fixed_copper.area, moved_area_um2=mobile_copper.area,
                 moved_cut=near,extra_cut=far,boundary_states=boundary_states,boundary_center=center,
                 connection_failed=False,valid=True,
                 branch_rigid=(),between_blocks=(),endpoint_blocks=(),
                 warning='',routing_note='环路铜面按全部端孔共同型变')
    return candidate
