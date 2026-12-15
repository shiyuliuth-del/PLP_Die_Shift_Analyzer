"""The four source-contour runs beside a hinged pair of reconstruction cuts."""
import numpy as np
import shapely
from shapely.ops import substring

from .between_motion import STATIONARY, equivalent_pose, pair_middle_pose, parse_die_mode
from .reconstruction_edits import key


def _dedup(xy, eps=1e-9):
    xy = np.asarray(xy, float)
    if len(xy) <= 2:
        return xy
    keep = np.ones(len(xy), bool)
    keep[1:] = np.linalg.norm(np.diff(xy, axis=0), axis=1) > eps
    keep[-1] = True
    out = xy[keep]
    if len(out) >= 2 and np.linalg.norm(out[-1] - out[-2]) <= eps:
        out = np.vstack((out[:-2], out[-1:])) if len(out) > 2 else out
    return out


def _run(ring,station,direction,length):
    end=station+direction*length
    if 0.<=end<=ring.length:
        line=substring(ring,station,end)
        if line.geom_type=='LineString':
            coords=_dedup(shapely.get_coordinates(line))
            return shapely.LineString(coords) if len(coords)>=2 else line
        return line
    limit=ring.length if direction>0 else 0.
    first=substring(ring,station,limit)
    second=substring(ring,ring.length-limit,end % ring.length)
    parts_xy=[]
    for seg in (first,second):
        if seg.geom_type=='LineString' and not seg.is_empty:
            parts_xy.append(shapely.get_coordinates(seg))
    if not parts_xy:return shapely.LineString()
    coords=_dedup(np.vstack(parts_xy))
    return shapely.LineString(coords) if len(coords)>=2 else shapely.LineString()


def contour_runs(source,sections,tol=1e-3):
    """Parameterize the source perimeter at every real transition seam."""
    from .reconstruction_route import parts
    from .zone_limits import faces
    blades=[line for section in sections if section is not None for line in faces(section)]
    tree=shapely.STRtree(blades)
    snap=max(1e-5,tol*.25)
    rings=[]
    for polygon in parts(source):
        for contour in (polygon.exterior,*polygon.interiors):
            ring=shapely.LineString(contour.coords)
            stations={}
            for index in tree.query(ring,predicate='dwithin',distance=snap):
                xy=np.asarray(blades[int(index)].coords)[[0,-1]]
                for point in shapely.points(xy):
                    if ring.distance(point)<=snap:
                        pos=ring.project(point)%ring.length
                        if not any(min(abs(pos-k),ring.length-abs(pos-k))<=snap for k in stations):
                            stations[pos]=tuple(xy[1]-xy[0])
            rings.append((ring,stations))
    return rings


def controls(plan,part,width,contours=None):
    pin=part.get('hinge')
    if pin is None:return ()
    rows=[];tol=plan.tolerance
    if contours is None:contours=contour_runs(plan.source,(part,),tol)
    for side,face,material in ((0,part['near'],part['C']),(1,part['far'],part['B'])):
        if face.geom_type!='LineString' or material.is_empty:continue
        points=sorted((shapely.Point(face.coords[0]),shapely.Point(face.coords[-1])),key=pin.distance)
        controls=[]
        for tip,point in enumerate(points):
            ring,stations=min(contours,key=lambda item:point.distance(item[0]))
            station=ring.project(point)
            candidates=[]
            for direction in (1,-1):
                gaps=[((direction*(stop-station))%ring.length,stop) for stop in stations]
                gaps=[(gap,stop) for gap,stop in gaps if tol*.1<gap<ring.length-tol*.1]
                if not gaps:continue
                extent,end=min(gaps)
                sample=ring.interpolate((station+direction*min(extent*.1,tol*16))%ring.length)
                # The tip with a shared contact has two legal directions.
                # Only the one on this rigid side belongs to this control.
                if not material.dwithin(sample,max(tol*.5,tol)):continue
                run=_run(ring,station,direction,extent)
                if run.geom_type=='LineString' and extent>tol*8:candidates.append((run,stations[end]))
            if candidates:
                geometry,end_axis=max(candidates,key=lambda row:row[0].length)
                origin_face=part['near'] if tip==0 and part['near'].geom_type=='LineString' else face
                xy=np.asarray(origin_face.coords)[[0,-1]]
                controls.append(dict(id=(*key(plan),side,tip),nominal=geometry,pin=pin,side=side,tip=tip,
                                     radius=max(width,face.length*.7),endpoint_axes=(tuple(xy[1]-xy[0]),end_axis)))
        if len(controls)==2:
            first,second=(row['nominal'] for row in controls)
            if abs(first.length-second.length)<=tol and first.hausdorff_distance(second)<=tol:
                for row in controls:row['shared_run']=True
        rows.extend(controls)
    return tuple(rows)


def target_pose(control,center,default,opposite,centers,states,reference):
    mode=control['mode']
    owner=parse_die_mode(mode)
    if mode==STATIONARY:
        absolute=np.zeros(3)
    elif owner is not None and owner<len(states):
        absolute=equivalent_pose(center,centers[owner],states[owner])
    else:
        a,b=(reference.world_pose(s) for s in (default,opposite)) if reference is not None else (default,opposite)
        pivot,state=pair_middle_pose(control['nominal'],center,a,center,b,mode)
        absolute=equivalent_pose(center,pivot,state)
    return reference.local_pose(absolute) if reference is not None else absolute


def _line_samples_dist(line, expected, n=17):
    pts = shapely.line_interpolate_point(line, np.linspace(0., 1., n), normalized=True)
    return float(np.sum(shapely.distance(expected, pts)))


def actual_runs(controls, copper, tol):
    """Use the finished copper perimeter for hit testing and highlighting."""
    from .reconstruction_route import parts

    rings=[shapely.LineString(_dedup(r.coords)) for p in parts(copper) for r in (p.exterior,*p.interiors)]
    rings=[r for r in rings if r.geom_type=='LineString' and r.length>tol]
    if not rings:return tuple(controls)
    tree=shapely.STRtree(rings)
    boundary=copper.boundary
    result=[];matched={}
    for edge in controls:
        expected=edge['geometry']
        if expected.geom_type!='LineString' or expected.length<=tol:continue
        coords=_dedup(shapely.get_coordinates(expected))
        if len(coords)>=2:expected=shapely.LineString(coords)
        if edge.get('shared_run'):
            reverse=matched.get(expected.reverse())
            if reverse is not None:
                result.append(dict(edge,geometry=reverse.reverse()))
                continue
        # Fast exact path: when topology_routing left this boundary untouched
        # (only DBU-snapped), return it directly without risking opposite-wall
        # projection on narrow traces.
        if expected.difference(boundary.buffer(max(tol*2.5, 1e-5))).length<=tol*4:
            if edge.get('shared_run'):matched[expected]=expected
            result.append(dict(edge,geometry=expected))
            continue
        points=shapely.line_interpolate_point(expected,np.linspace(0.,1.,17),normalized=True)
        base_radius=max(tol*8,edge['radius'])
        best_line=None
        for radius in (base_radius, max(base_radius*4, expected.length)):
            nearby=tree.query(expected,predicate='dwithin',distance=radius)
            candidates=[]
            for i in nearby:
                ring=rings[int(i)]
                distances=shapely.distance(ring,points)
                if max(distances[0],distances[-1])>radius:continue
                if np.all(distances<=tol*2.5) and expected.difference(ring.buffer(tol*3)).length<=tol*4:
                    candidates=[(0.,expected)]
                    break
                stations=shapely.line_locate_point(ring,points)
                start,end=stations[0]%ring.length,stations[-1]%ring.length
                for direction in (-1,1):
                    extent=(direction*(end-start))%ring.length
                    if not tol<extent<=expected.length*2.5+radius*2:continue
                    line=_run(ring,start,direction,extent)
                    if line.is_empty or line.geom_type!='LineString' or line.length<=tol:continue
                    fwd=float(np.sum(shapely.distance(line,points)))
                    bwd=_line_samples_dist(line,expected,17)
                    error=fwd+bwd+abs(extent-expected.length)*.15
                    candidates.append((error,line))
            if candidates:
                best_line=min(candidates,key=lambda item:item[0])[1]
                break
        final_line=best_line if best_line is not None else expected
        if edge.get('shared_run'):matched[expected]=final_line
        result.append(dict(edge,geometry=final_line))
    return tuple(result)


def _line_intersection_2d(p0, p1, q0, q1, eps=1e-12):
    """Solve p0 + s*(p1-p0) = q0 + t*(q1-q0). Returns (s, t, point) or None."""
    d1 = p1 - p0
    d2 = q1 - q0
    denom = float(d1[0] * d2[1] - d1[1] * d2[0])
    if abs(denom) <= eps:
        return None
    diff = q0 - p0
    s = float((diff[0] * d2[1] - diff[1] * d2[0]) / denom)
    t = float((diff[0] * d1[1] - diff[1] * d1[0]) / denom)
    return s, t, p0 + s * d1


def _trim_polyline_after_point(xy, point, tol):
    """Trim polyline xy starting from `point` lying on xy (removing prefix before it)."""
    line = shapely.LineString(xy)
    s = line.project(shapely.Point(point))
    if s <= tol * 0.1:
        return _dedup(np.vstack((point, xy[1:])))
    if s >= line.length - tol * 2:
        return None
    tail = substring(line, s, line.length)
    if tail.geom_type != 'LineString' or tail.length <= tol * 2:
        return None
    out = _dedup(np.vstack((point, shapely.get_coordinates(tail)[1:])))
    return out if len(out) >= 2 else None


def _trim_polyline_before_point(xy, point, tol):
    """Trim polyline xy ending at `point` lying on xy (removing suffix after it)."""
    line = shapely.LineString(xy)
    s = line.project(shapely.Point(point))
    if s >= line.length - tol * 0.1:
        return _dedup(np.vstack((xy[:-1], point)))
    if s <= tol * 2:
        return None
    head = substring(line, 0., s)
    if head.geom_type != 'LineString' or head.length <= tol * 2:
        return None
    out = _dedup(np.vstack((shapely.get_coordinates(head)[:-1], point)))
    return out if len(out) >= 2 else None


def _split_rigid_run(xy, pose_s, pose_e, center, tol):
    """Move each half of a split run rigidly without distorting any segment.

    Never trim a static half when the opposite moving half crosses past it;
    leaving the self-intersection lets build_hinged_cells reject the fold and
    scale back only the moving half while keeping the static boundary intact.
    """
    from .preview import rigid_transform
    xy = _dedup(xy)
    n = len(xy)
    if n == 2:
        mid_pt = 0.5 * (xy[0] + xy[1])
        first = np.vstack((xy[0], mid_pt))
        second = np.vstack((mid_pt, xy[1]))
    else:
        stations = np.r_[0., np.cumsum(np.linalg.norm(np.diff(xy, axis=0), axis=1))]
        mid = 0.5 * stations[-1]
        k = int(np.searchsorted(stations, mid, side='right'))
        if n >= 4:
            k = max(2, min(n - 2, k))
            first, second = xy[:k], xy[k:]
        else:
            first, second = xy[:2], xy[1:]
    a = rigid_transform(first, center, pose_s)
    b = rigid_transform(second, center, pose_e)
    return _dedup(np.vstack((a, b)))


def _adapt_pin_start(Q, pin_pos, cut_open_pos, inward_normal, tol):
    """Connect the start of rigidly-moved run Q to fixed hinge pin_pos without
    changing the shape or angles of Q.

    Returns (poly_Q, edge_Q):
      - poly_Q is used to assemble the simple rigid-cell polygon without
        creating a zero-width spike along the cut face.
      - edge_Q always begins at pin_pos and traces the outer copper boundary.
    """
    Q = _dedup(Q)
    pin_pos = np.asarray(pin_pos, float)
    cut_open_pos = np.asarray(cut_open_pos, float)
    inward = np.asarray(inward_normal, float)
    if len(Q) < 2 or np.linalg.norm(Q[0] - pin_pos) <= tol * 0.1:
        out = Q.copy()
        out[0] = pin_pos
        out = _dedup(out)
        return out, out

    cut_vec = cut_open_pos - pin_pos
    cut_len = float(np.linalg.norm(cut_vec))
    if cut_len <= tol:
        out = _dedup(np.vstack((pin_pos, Q)))
        return out, out

    q0_side = float((Q[0] - pin_pos) @ inward)
    cut_line = shapely.LineString([pin_pos, cut_open_pos])
    q_line = shapely.LineString(Q)

    # Case 1: Q crosses the finite cut face (pin_pos -> cut_open_pos).
    # Trim the part of Q that intruded across the cut; the outer edge runs
    # pin_pos -> X along the cut face, then undistorted Q from X onward.
    if q_line.intersects(cut_line):
        inter = q_line.intersection(cut_line)
        pts = shapely.get_coordinates(inter)
        if len(pts):
            # Project intersections onto Q; if Q[0] is on the wrong side, take
            # the crossing that brings Q back to the legal side (closest to start
            # that still leaves Q on the legal side, or farthest crossing if entering).
            best = None
            for pt in pts:
                s_q = q_line.project(shapely.Point(pt))
                t_c = float(((pt - pin_pos) @ cut_vec) / (cut_len * cut_len))
                if 0. <= t_c <= 0.95 and s_q < q_line.length - tol * 4:
                    trimmed = _trim_polyline_after_point(Q, pt, tol)
                    if trimmed is not None and len(trimmed) >= 2:
                        if q0_side < -tol:
                            if best is None or s_q > best[0]:
                                best = (s_q, pt, trimmed)
                        else:
                            if best is None or s_q < best[0]:
                                best = (s_q, pt, trimmed)
            if best is not None:
                _, pt, trimmed = best
                if np.linalg.norm(pt - pin_pos) <= tol:
                    trimmed[0] = pin_pos
                    trimmed = _dedup(trimmed)
                    return trimmed, trimmed
                edge_q = _dedup(np.vstack((pin_pos, trimmed)))
                return trimmed, edge_q

    # Case 2: Q[0] is on the cell's legal side of the cut line.
    # Try extending (or slightly trimming) Q's first straight segment along its
    # exact direction to meet the finite cut segment cleanly.
    if q0_side >= -tol:
        hit = _line_intersection_2d(Q[0], Q[1], pin_pos, cut_open_pos)
        if hit is not None:
            s, t, pt = hit
            ext_dist = float(np.linalg.norm(pt - Q[0]))
            pin_dist = float(np.linalg.norm(Q[0] - pin_pos))
            if 0. <= t <= 0.85 and s <= 0.5 and ext_dist <= max(2.5 * pin_dist, cut_len * 0.5):
                rest = Q[1:] if s > -1e-9 else Q
                poly_q = _dedup(np.vstack((pt, rest)))
                if len(poly_q) >= 2:
                    if np.linalg.norm(pt - pin_pos) <= tol:
                        poly_q[0] = pin_pos
                        poly_q = _dedup(poly_q)
                        return poly_q, poly_q
                    edge_q = _dedup(np.vstack((pin_pos, poly_q)))
                    return poly_q, edge_q
        # Otherwise: simple straight bridge at the endpoint (preserves 100% of Q).
        out = _dedup(np.vstack((pin_pos, Q)))
        return out, out

    # Case 3: Q[0] moved to the wrong side of the cut line (below pin_pos).
    # If Q crosses the infinite line of the cut, trim at that crossing so Q
    # stays strictly on the cell's side; otherwise connect directly from pin_pos.
    cut_unit = cut_vec / cut_len
    signed = (Q - pin_pos) @ inward
    crossings = np.flatnonzero((signed[:-1] < 0.) & (signed[1:] >= 0.))
    if len(crossings):
        idx = int(crossings[0])
        denom = float(signed[idx + 1] - signed[idx])
        if abs(denom) > 1e-12:
            alpha = float(-signed[idx] / denom)
            pt = Q[idx] + alpha * (Q[idx + 1] - Q[idx])
            poly_q = _dedup(np.vstack((pt, Q[idx + 1:])))
            if len(poly_q) >= 2 and shapely.LineString(poly_q).length > tol * 4:
                t_c = float((pt - pin_pos) @ cut_unit)
                if t_c >= 0.:
                    edge_q = _dedup(np.vstack((pin_pos, poly_q)))
                    return poly_q, edge_q
                out = _dedup(np.vstack((pin_pos, poly_q)))
                return out, out
    out = _dedup(np.vstack((pin_pos, Q)))
    return out, out


def _decompose_cell_perimeter(cell_poly, cell_faces, tol):
    """Decompose CCW exterior ring of cell_poly into alternating cut faces and boundary runs."""
    if cell_poly.is_empty or cell_poly.geom_type != 'Polygon' or not cell_faces:
        return None
    ccw = shapely.geometry.polygon.orient(cell_poly, 1.0)
    ext = shapely.LineString(_dedup(ccw.exterior.coords))
    L = ext.length
    if L <= tol * 4:
        return None
    matched = []
    seen_faces = set()
    for face in cell_faces:
        if face.geom_type != 'LineString' or face.length <= tol:
            continue
        fxy = np.asarray(face.coords)[[0, -1]]
        pa, pb = shapely.Point(fxy[0]), shapely.Point(fxy[1])
        if ext.distance(pa) > max(tol * 8, 0.05) or ext.distance(pb) > max(tol * 8, 0.05):
            continue
        sa = ext.project(pa) % L
        sb = ext.project(pb) % L
        d_ab = (sb - sa) % L
        d_ba = (sa - sb) % L
        mid_ab = ext.interpolate((sa + 0.5 * d_ab) % L)
        mid_ba = ext.interpolate((sb + 0.5 * d_ba) % L)
        err_ab = abs(d_ab - face.length) + 10. * face.distance(mid_ab)
        err_ba = abs(d_ba - face.length) + 10. * face.distance(mid_ba)
        if err_ab <= err_ba:
            start_s, end_s, rev, err = sa, sb, False, err_ab
        else:
            start_s, end_s, rev, err = sb, sa, True, err_ba
        if err > max(tol * 16, face.length * 0.15):
            continue
        key_s = round(start_s / max(tol, 1e-6))
        if key_s in seen_faces:
            continue
        seen_faces.add(key_s)
        matched.append((start_s, end_s, face, rev))
    if not matched:
        return None
    matched.sort(key=lambda row: row[0])
    k = len(matched)
    runs = []
    for j in range(k):
        start_s = matched[j][1]
        end_s = matched[(j + 1) % k][0]
        extent = (end_s - start_s) % L
        if extent <= tol * 2:
            return None
        line = _run(ext, start_s, 1, extent)
        if line.geom_type != 'LineString' or line.length <= tol * 2:
            return None
        runs.append(line)
    return matched, runs, ccw


def build_hinged_cells(rigid, physical_count, edge_defs, edge_owner, face_cells,
                       policies, motions, center, reference, scale, tol, *, nominal_cache=None, nominal_key=None):
    """Build rigid-cell polygons around hinges using distortion-free rigid edge
    translation and endpoint-only bridging.

    Boundary-edge overrides always take precedence over center-shape motion and
    over unset duplicate references from neighbouring hinges.
    """
    from .preview import rigid_transform
    from .selection import inverse_geometry

    anchor = reference.local_pose(np.zeros(3)) if reference is not None else np.zeros(3)

    def eff_pose(state):
        if scale >= 1. or np.allclose(state, anchor, rtol=0., atol=1e-11):
            return state
        return anchor + scale * (state - anchor)

    pins = []
    seen_pins = set()
    for group in edge_defs.values():
        for edge in group:
            pin = edge['pin']
            if pin in seen_pins:
                continue
            seen_pins.add(pin)
            actual = inverse_geometry(pin, reference.center, reference.base) if reference is not None else pin
            pins.append((np.asarray(pin.coords[0], float), np.asarray(actual.coords[0], float)))

    def find_pin(pt_xy):
        for p_nom, p_pos in pins:
            if np.linalg.norm(pt_xy - p_nom) <= tol * 4:
                return p_pos
        return None

    decomp_key = ('hinge-cell-decomp-v137', nominal_key) if (nominal_cache is not None and nominal_key is not None) else None
    nominal_plan = nominal_cache.get(decomp_key) if decomp_key is not None else None
    if nominal_plan is None:
        edges_by_cell = {}
        for group in edge_defs.values():
            for edge in group:
                cid = edge_owner.get(edge['id'])
                if cid is not None and cid < physical_count:
                    edges_by_cell.setdefault(cid, []).append(edge)
        faces_by_cell = {}
        for face, cid in face_cells.items():
            if cid < physical_count:
                faces_by_cell.setdefault(cid, []).append(face)
        nominal_plan = []
        for cid in sorted(edges_by_cell):
            cell_poly = rigid[cid]
            cell_faces = faces_by_cell.get(cid, ())
            decomposed = _decompose_cell_perimeter(cell_poly, cell_faces, tol)
            if decomposed is None:
                nominal_plan.append((cid, None))
                continue
            matched_faces, nominal_runs, ccw_poly = decomposed
            cell_edges = edges_by_cell[cid]
            k = len(matched_faces)
            run_specs = []
            for r_line in nominal_runs:
                xy = _dedup(shapely.get_coordinates(r_line))
                stations = np.r_[0., np.cumsum(np.linalg.norm(np.diff(xy, axis=0), axis=1))]
                r_len = r_line.length
                r_mid = r_line.interpolate(0.5, normalized=True)
                end_tol = max(tol * 12, 0.05)
                start_ctrls = []
                end_ctrls = []
                for e in cell_edges:
                    nom = e['nominal']
                    if abs(nom.length - r_len) > max(tol * 12, r_len * 0.03):
                        continue
                    if nom.distance(r_mid) > max(tol * 12, 0.1):
                        continue
                    ec = np.asarray(nom.coords)
                    if np.linalg.norm(ec[0] - xy[0]) <= end_tol and np.linalg.norm(ec[-1] - xy[-1]) <= end_tol:
                        start_ctrls.append(e)
                    elif np.linalg.norm(ec[0] - xy[-1]) <= end_tol and np.linalg.norm(ec[-1] - xy[0]) <= end_tol:
                        end_ctrls.append(e)
                is_shared_wrap = (k == 1 and any(c.get('shared_run') for c in (*start_ctrls, *end_ctrls)))
                run_specs.append((r_line, xy, stations, tuple(start_ctrls), tuple(end_ctrls), is_shared_wrap))
            holes_xy = tuple(np.asarray(h.coords, float) for h in ccw_poly.interiors)
            nominal_plan.append((cid, (matched_faces, tuple(run_specs), holes_xy)))
        nominal_plan = tuple(nominal_plan)
        if decomp_key is not None:
            nominal_cache.put(decomp_key, nominal_plan)

    posed_cells = {}
    posed_faces = {}
    posed_edges = {}
    runs = {}
    valid_all = True

    for cid, spec in nominal_plan:
        if spec is None:
            valid_all = False
            continue
        matched_faces, run_specs, holes_xy = spec
        k = len(matched_faces)
        base_motion = motions[cid]

        # 1. Compute pure rigidly moved polylines Q_j (zero distortion).
        moved_runs = []
        run_poses_used = []
        for r_line, xy, stations, start_ctrls, end_ctrls, is_shared_wrap in run_specs:
            if is_shared_wrap:
                ps = eff_pose(policies.get(start_ctrls[0]['id'], base_motion) if start_ctrls else base_motion)
                pe = eff_pose(policies.get(end_ctrls[0]['id'], base_motion) if end_ctrls else base_motion)
                if np.allclose(ps, pe, rtol=0., atol=1e-11):
                    Q = rigid_transform(xy, center, ps)
                    run_poses_used.append(ps)
                else:
                    Q = _split_rigid_run(xy, ps, pe, center, tol)
                    run_poses_used.append(base_motion)
            else:
                exp_s = [policies[c['id']] for c in start_ctrls if c['id'] in policies]
                exp_e = [policies[c['id']] for c in end_ctrls if c['id'] in policies]
                if exp_s and not exp_e:
                    p_use = eff_pose(exp_s[0])
                    Q = rigid_transform(xy, center, p_use)
                    run_poses_used.append(p_use)
                elif exp_e and not exp_s:
                    p_use = eff_pose(exp_e[0])
                    Q = rigid_transform(xy, center, p_use)
                    run_poses_used.append(p_use)
                elif exp_s and exp_e:
                    ps, pe = eff_pose(exp_s[0]), eff_pose(exp_e[0])
                    if np.allclose(ps, pe, rtol=0., atol=1e-11):
                        Q = rigid_transform(xy, center, ps)
                        run_poses_used.append(ps)
                    else:
                        Q = _split_rigid_run(xy, ps, pe, center, tol)
                        run_poses_used.append(base_motion)
                else:
                    p_use = eff_pose(base_motion)
                    Q = rigid_transform(xy, center, p_use)
                    run_poses_used.append(p_use)

            moved_runs.append((r_line, xy, stations, Q, start_ctrls, end_ctrls))

        # 2. Compute posed cut faces F_j = (a_posed -> b_posed) in CCW order.
        face_endpoints = []
        for j in range(k):
            _, prev_xy, _, prev_Q, _, _ = moved_runs[(j - 1) % k]
            _, curr_xy, _, curr_Q, _, _ = moved_runs[j]
            a_pin = find_pin(prev_xy[-1])
            b_pin = find_pin(curr_xy[0])
            a_posed = a_pin if a_pin is not None else prev_Q[-1]
            b_posed = b_pin if b_pin is not None else curr_Q[0]
            cut_v = b_posed - a_posed
            cut_l = float(np.linalg.norm(cut_v))
            inward = np.array([-cut_v[1], cut_v[0]]) / cut_l if cut_l > tol else np.array([0., 0.])
            face_endpoints.append((a_posed, b_posed, inward, a_pin is not None, b_pin is not None))
            _, _, face_geom, rev = matched_faces[j]
            posed_faces[face_geom] = shapely.LineString([b_posed, a_posed] if rev else [a_posed, b_posed])

        # 3. Adapt ONLY pin endpoints of each run (endpoint-only bridging/trimming).
        poly_parts = []
        cell_run_records = []
        for j in range(k):
            r_line, xy, stations, Q, start_ctrls, end_ctrls = moved_runs[j]
            a_f, b_f, in_f, _, start_is_pin = face_endpoints[j]
            a_n, b_n, in_n, end_is_pin, _ = face_endpoints[(j + 1) % k]

            poly_q, edge_q = Q, Q
            if start_is_pin:
                poly_q, edge_q = _adapt_pin_start(poly_q, b_f, a_f, in_f, tol)
            if end_is_pin:
                p_rev, e_rev = _adapt_pin_start(poly_q[::-1], a_n, b_n, in_n, tol)
                poly_q = p_rev[::-1]
                if start_is_pin and np.linalg.norm(edge_q[0] - poly_q[0]) > tol * 0.1:
                    edge_q = _dedup(np.vstack((edge_q[0], e_rev[::-1])))
                else:
                    edge_q = e_rev[::-1]

            poly_parts.append(poly_q)
            cell_run_records.append((r_line, stations, edge_q))

            fwd_line = shapely.LineString(edge_q)
            rev_line = shapely.LineString(edge_q[::-1])
            for c in start_ctrls:
                posed_edges[c['id']] = fwd_line
            for c in end_ctrls:
                posed_edges[c['id']] = rev_line

        runs[cid] = cell_run_records

        # 4. Assemble the rigid cell polygon bounded by the adapted runs & cuts.
        ring_coords = _dedup(np.vstack(poly_parts))
        if len(ring_coords) >= 2 and np.linalg.norm(ring_coords[0] - ring_coords[-1]) <= tol * 0.1:
            ring_coords = ring_coords[:-1]
        if len(ring_coords) < 3:
            valid_all = False
            posed_cells[cid] = shapely.Polygon()
            continue
        ring = shapely.LinearRing(ring_coords)
        shell = shapely.Polygon(ring)
        if not shell.is_valid or shell.is_empty or shell.area <= tol ** 2 or not ring.is_ccw:
            valid_all = False
            posed_cells[cid] = shapely.Polygon()
            continue
        if holes_xy:
            hole_pose = run_poses_used[0] if all(np.allclose(p, run_poses_used[0], atol=1e-11) for p in run_poses_used) else eff_pose(base_motion)
            holes = [shapely.Polygon(rigid_transform(h, center, hole_pose)) for h in holes_xy]
            holes = [h for h in holes if h.is_valid and not h.is_empty]
            if holes:
                shell = shell.difference(shapely.union_all(holes))
                if not shell.is_valid or shell.is_empty or shell.geom_type != 'Polygon':
                    valid_all = False
                    posed_cells[cid] = shapely.Polygon()
                    continue
        posed_cells[cid] = shell

    return posed_cells, posed_faces, posed_edges, runs, valid_all


def run_constraints(groups, owners, policies, motions, center, reference, scale, tol):
    """Pose vertices, not samples. Opposite traversals use the same polyline."""
    from .preview import rigid_transform
    from .selection import inverse_geometry
    result={}
    pins={}
    for group in groups.values():
        for edge in group:
            pin=edge['pin']
            if pin not in pins:
                actual=inverse_geometry(pin,reference.center,reference.base) if reference is not None else pin
                pins[pin]=actual.coords[0]
    for group in groups.values():
        seen=set()
        for edge in group:
            key=edge['id']
            if key not in owners or key in seen:continue
            cell=owners[key]
            twin=next((e for e in group if e['id']!=key and e['side']==edge['side']
                       and owners.get(e['id'])==cell),None) if edge.get('shared_run') else None
            if edge['tip'] and key not in policies and not twin:continue
            if twin:seen.add(twin['id'])
            run=edge['nominal']
            xy=np.asarray(run.coords)
            stations=np.r_[0.,np.cumsum(np.linalg.norm(np.diff(xy,axis=0),axis=1))]
            base=motions[cell]
            target=np.empty_like(xy)
            for control in ((edge,twin) if twin else (edge,)):
                state=policies.get(control['id'],base)
                chosen=stations<=stations[-1]/2 if twin else np.ones(len(xy),bool)
                if control is twin:chosen=~chosen
                target[chosen]=rigid_transform(xy[chosen],center,state)
            if scale<1.:
                anchor=reference.local_pose(np.zeros(3)) if reference is not None else np.zeros(3)
                neutral=rigid_transform(xy,center,anchor)
                target=neutral+scale*(target-neutral)
            for pin,position in pins.items():
                target[np.linalg.norm(xy-np.asarray(pin.coords[0]),axis=1)<=tol*.1]=position
            result.setdefault(cell,[]).append((run,stations,target))
    return result


def place_runs(xy,out,groups,tol):
    points=None
    for group in groups:
        for run,stations,target in group:
            if len(xy)==len(target):
                source=np.asarray(run.coords)
                if np.array_equal(source,xy):return target.copy()
                if np.array_equal(source[::-1],xy):return target[::-1].copy()
            if points is None:points=shapely.points(xy)
            hits=shapely.dwithin(points,run,tol*.05)
            if not hits.any():continue
            if len(target)==len(stations):
                s=shapely.line_locate_point(run,points[hits])
                for axis in (0,1):
                    out[hits,axis]=np.interp(s,stations,target[:,axis])
    return out


def triangle_patch(pin, ends, style, controls, runs, tol, cut_nodes=()):
    """Only the open side may curve. Both radial cuts share exactly one pin."""
    p0=np.asarray(pin,float)
    a,b=np.asarray(ends,float)
    def _collinear_nodes(start, end):
        if not cut_nodes:return []
        v=end-start;l2=float(v@v)
        if l2<=tol*tol:return []
        l=l2**0.5;hits=[]
        for pt in cut_nodes:
            q=np.asarray(pt,float)
            t=float((q-start)@v)/l2
            if t*l<=tol*.5 or (1.-t)*l<=tol*.5:continue
            if float(np.linalg.norm(q-(start+t*v)))<=tol*.1:
                hits.append((t,q))
        hits.sort(key=lambda item:item[0])
        return [q for _,q in hits]
    pa_nodes=_collinear_nodes(p0,a)
    bp_nodes=_collinear_nodes(b,p0)
    def _assemble(open_pts):
        ring=[p0,*pa_nodes,*open_pts,*bp_nodes]
        return shapely.Polygon(ring)
    straight=_assemble([a,b])
    if style=='linear' or not straight.is_valid or straight.area<=tol**2:return straight
    from .connection_curves import biarc
    chord=b-a
    length=np.linalg.norm(chord)
    directions=[chord/length,chord/length]
    for edge in controls:
        if not edge['tip']:continue
        for group in runs.values():
            for line,_,posed in group:
                for end,other in ((0,1),(-1,-2)):
                    side=edge['side']
                    if np.linalg.norm(posed[end]-ends[side])>tol:continue
                    v=posed[end]-posed[other]
                    if side:v=-v
                    size=np.linalg.norm(v)
                    if size>tol and v@chord>0:directions[side]=v/size
    u,v=directions
    if style=='arc':
        try:points=biarc(a,b,u,v,max(tol*.5,1.e-6))
        except ValueError:return straight
    else:
        t=np.linspace(0.,1.,min(257,max(17,int(np.sqrt(length/max(tol,1.e-6))))))[:,None]
        if style=='c1':
            blend=t*t*(3-2*t)
            rise=t*(1-t)**2;fall=t*t*(1-t)
        else:
            blend=t**3*(10-15*t+6*t*t)
            rise=t*(1-t)**3*(1+3*t);fall=(1-t)*t**3*(4-3*t)
        points=a+blend*chord+min(length,2*straight.area/length)*(rise*u-fall*v)
        points[0]=a;points[-1]=b
    # A tangent almost parallel to a blade can erase the tip after DBU
    # rounding. Reduce curvature until both endpoints survive quantization.
    chord_points=np.linspace(a,b,len(points))
    for ratio in (1.,.75,.5,.25):
        contour=points if ratio==1. else chord_points+ratio*(points-chord_points)
        candidate=_assemble(contour)
        if not candidate.is_valid or candidate.area<=tol**2:continue
        grid=shapely.set_precision(candidate,tol)
        if grid.geom_type=='Polygon' and not grid.is_empty and not grid.interiors and all(
                grid.boundary.dwithin(shapely.Point(p),tol) for p in (pin,a,b)):
            return candidate
    return straight
