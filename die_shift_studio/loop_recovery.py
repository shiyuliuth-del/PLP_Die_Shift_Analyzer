"""Recover folded loop transitions while keeping stationary copper in place."""
import numpy as np
import shapely

from .reconstruction_route import union_region_masks
from .topology_checks import same_connections


def _weights(dist_fixed, dist_moving, dist_pads, clearance, style, tolerance):
    # Permit additional transition length on the moving side when a tiny
    # interval would overlap the fixed end. Real moving pads stay rigid.
    dist_moving = np.minimum(np.maximum(dist_moving, clearance-dist_fixed), dist_pads)
    total = dist_fixed+dist_moving
    weight = np.divide(dist_fixed, total, out=np.zeros_like(total), where=dist_fixed>tolerance*.05)
    if style in ('c1','arc'):
        return weight**2*(3.-2.*weight)
    if style == 'c2':
        return weight**3*(10.-15.*weight+6.*weight**2)
    return weight


def _rigid_region(pieces, side, tolerance):
    masks = {id(q['nominal_regions'][side]):q['nominal_regions'][side] for q in pieces}
    return next(iter(masks.values())) if len(masks)==1 else union_region_masks(tuple(masks.values()),tolerance)


def recover(solver, ref, source, pieces, states, failed_copper):
    """Use the editable graph's rigid regions as constraints for the recovery."""
    via_crossing=any(q.get('crossed_via') for q in pieces)
    if source.geom_type != 'Polygon':
        return None
    failed=(failed_copper.geom_type!='Polygon' or len(failed_copper.interiors)!=len(source.interiors)
            or any(q['connection_failed'] or q['regions']['A'].is_empty for q in pieces))
    if not via_crossing and (not failed or not source.interiors or
            not any(q.get('loop_cut') or any(member.get('loop_cut') for member in q.get('graph_members', ())) for q in pieces)):
        return None
    if any(q.get('box_invalid') or (q.get('strict_box') is not None and not via_crossing) for q in pieces) or solver.settings.links_fixed_vias:
        return None
    moving = solver.vias_by_target.get(ref, ())
    owners = {v['owner'] for v in moving}
    if len(owners) != 1:
        return None
    owner = next(iter(owners))
    if owner < 0 or not np.any(states[owner]):
        return None
    from .reconstruction import transform

    tol = solver.tol
    state, center = states[owner], solver.model.bound.centers[owner]
    cache = solver.branch_nominal
    key = ('terminal-recovery-v120', ref, via_crossing, tuple((q['route_identity'],q['interval'],q['boundary_angles']) for q in pieces))
    support = cache.get(key)
    if support is None:
        from .drc_rules import effective_clearances

        net = pieces[0]['net']
        rules = effective_clearances(solver.rules.for_ref(*ref),solver.settings)
        fixed_ports = [v['poly'] for v in solver.stays
                       if v['net']==net and v['poly'].intersection(source).area>tol*tol]
        mobile_ports = [v['poly'] for v in moving]
        if not fixed_ports and not via_crossing:
            return None
        def land(via,distance):
            required=via.buffer(distance,quad_segs=16)
            if not via_crossing:return required
            from .landing_geometry import embedded_pad
            return embedded_pad(via,source,required,tol)
        mobile_pad = union_region_masks([land(g,rules.annulus_um if via_crossing else rules.moving_annulus_um) for g in mobile_ports],tol)
        fixed_pad = union_region_masks([land(g,rules.annulus_um) for g in fixed_ports],tol)
        fixed_mask=_rigid_region(pieces,'B',tol)
        mobile = _rigid_region(pieces,'C',tol)
        if via_crossing:
            # A blade can bisect a pad without bisecting the electrical
            # terminal. Let the neighbouring copper absorb the relative
            # shift, leaving the via and its original/required pad together.
            from .statistics import mean_and_bounds
            mean,bounds=mean_and_bounds(solver.p.for_die(owner),len(states))
            corner=np.asarray(source.bounds).reshape(2,2)
            reach=np.linalg.norm(np.max(abs(corner-center),axis=0))
            maximum=float(np.linalg.norm(abs(mean[:2])+bounds[:2])+2*reach*abs(np.sin((abs(mean[2])+bounds[2])/2)))
            apron=max(tol*8,solver.construction(ref)[0],2.4*maximum)
            mobile_pad=source.intersection(mobile_pad);fixed_pad=source.intersection(fixed_pad)
            fixed_mask=fixed_mask.difference(mobile_pad.buffer(apron,quad_segs=8))
            if not fixed_pad.is_empty:mobile=mobile.difference(fixed_pad.buffer(apron,quad_segs=8))
        static = union_region_masks([fixed_mask, source.intersection(fixed_pad)],tol)
        if mobile_pad.intersection(static).area>tol*tol:
            return None
        dragging = union_region_masks([mobile, mobile_pad],tol)
        cuts = [q[name] for q in pieces for name in ('cut','nominal_extra_cut') if q.get(name) is not None]
        nodes = shapely.get_coordinates(shapely.GeometryCollection([static.boundary,*cuts]))
        outline = shapely.snap(source,shapely.MultiPoint(nodes),tol*.1) if len(nodes) else source
        corners = np.asarray(dragging.bounds).reshape(2,2)
        radius = float(np.linalg.norm(np.max(abs(corners-center),axis=0)))
        support = static, mobile_pad, dragging, outline, mobile_ports, fixed_ports, radius
        cache.put(key,support)
    static, mobile_pad, dragging, outline, mobile_ports, fixed_ports, radius = support
    if via_crossing and not failed:
        guard=None
        def covered(g):
            nonlocal guard
            if failed_copper.covers(g):return True
            if guard is None:guard=failed_copper.buffer(tol)
            return g.difference(guard).area<=tol*tol
        if all(covered(g)
               for g in (transform(mobile_pad,center,state),*fixed_ports)):
            return None
    style = solver.settings.reconstruction_style
    step = max(tol*16,min(solver.construction(ref)[0]/3,5.))

    def field(geometry):
        # Cache nominal distances once for all X/Y/angle poses. Identical
        # vertices of the outline, masks and handles share the same field.
        field_key = (key, geometry.wkb)
        ready = cache.get(field_key)
        if ready is None:
            dense = shapely.segmentize(geometry,step)
            coords = shapely.get_coordinates(dense)
            points = shapely.points(coords)
            fixed_distance = shapely.distance(points,static)
            moving_distance = shapely.distance(points,dragging)
            pad_distance = shapely.distance(points,mobile_pad)
            ready = dense, coords, fixed_distance, moving_distance, pad_distance
            cache.put(field_key,ready)
        return ready

    def transport(geometry, clearance):
        if geometry.is_empty:
            return geometry
        dense, coords, *distances = field(geometry)
        weight = _weights(*distances,clearance,style,tol)
        moved = weight>0.
        if not np.any(moved):
            return geometry
        xy = coords[moved]-center
        scale = weight[moved]
        theta = scale*state[2]
        c,s = np.cos(theta),np.sin(theta)
        points = coords.copy()
        points[moved] = np.column_stack((xy[:,0]*c-xy[:,1]*s,xy[:,0]*s+xy[:,1]*c))+center+scale[:,None]*state[:2]
        return shapely.set_coordinates(dense,points)

    ports = [*(transform(g,center,state) for g in mobile_ports), *fixed_ports]
    travel = float(np.linalg.norm(state[:2])) + 2*radius*abs(np.sin(state[2]/2))
    # Check the original cuts first. Widen the effective corridor only if a
    # pose cannot retain connectivity and the original rigid stationary area.
    try:
        candidate = None
        for clearance in (0.,1.15*travel,2.3*travel):
            posed = transport(outline,clearance)
            if not posed.is_valid:
                continue
            # Noding an original long edge at the cut can leave a chord
            # within a fraction of one grid unit. Restore exact static copper.
            missing = static.difference(posed)
            if not missing.is_empty:
                if missing.area>tol*static.length:
                    continue
                posed = union_region_masks([posed,static],tol)
            if not posed.is_valid or not same_connections(source,posed,(),ports,tol):continue
            if via_crossing:
                guarded=posed.buffer(tol)
                if any(port.difference(guarded).area>tol*tol for port in ports):continue
            candidate = posed
            break
        if candidate is None:
            return None

        adaptive = candidate.difference(static)
        zones = [union_region_masks([transport(q['nominal_regions']['A'],clearance)],tol).intersection(adaptive)
                 for q in pieces]
        if any(g.is_empty for g in zones):
            return None
        active = union_region_masks(zones,tol)
        moving_copper = adaptive.difference(active)
        controls = []
        for q in pieces:
            boundary = []
            boundary_states = []
            for name in ('cut','nominal_extra_cut'):
                cut = q.get(name)
                cut_state = np.zeros(3)
                if cut is not None and not cut.is_empty:
                    cut_state = state*_weights(*field(cut.centroid)[2:],clearance,style,tol)[0]
                boundary_states.append(cut_state)
                boundary.append(transform(cut,center,cut_state) if cut is not None and np.any(cut_state) else cut)
            controls.append((*boundary,tuple(boundary_states)))
        def reposed_block(block):
            geometry = block['nominal']
            if static.covers(geometry):
                return dict(block,geometry=geometry)
            return dict(block,geometry=union_region_masks([transport(geometry,clearance)],tol).intersection(candidate))
        block_updates = [
            {name:tuple(reposed_block(block) for block in q.get(name,())) for name in ('between_blocks','endpoint_blocks')}
            for q in pieces
        ]
    except shapely.errors.GEOSException:
        return None
    note='跨孔动区保留整孔盘并调整相邻铜' if via_crossing else '环路铜面保持固定端，按名义分区型变'
    for q,active,(near,far,boundary_states),blocks in zip(pieces,zones,controls,block_updates):
        q.pop('branch_conflict',None)
        q.pop('branch_rigid_unresolved',None)
        q.update(regions=dict(A=active,B=static,C=moving_copper), bridge=active,
                 fixed=static, moved=moving_copper, immovable=static,
                 bridge_area_um2=active.area, fixed_area_um2=static.area, moved_area_um2=moving_copper.area,
                 moved_cut=near,extra_cut=far,boundary_states=boundary_states,boundary_center=center,
                 connection_failed=False,valid=True,stationary_regions=static,branch_rigid=(),
                 warning='',routing_note=note,**blocks)
    return candidate
