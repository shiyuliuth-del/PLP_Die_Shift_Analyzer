"""One current-pose DRC catalogue for the canvas and its location table.

Rigidly co-moving material is checked in its common nominal frame and the
witnesses are transformed once. Deformed copper uses the actual replacements.
Display visibility and statistical yield levels never change these binary rules.
"""
from collections import defaultdict
import math
import numpy as np
import shapely
from .resources import cancel_check
from .drc_rules import effective_rules
from .network_rules import for_net, maximum


def _matrix(model,owner,states):
    if owner<0:return np.array([1.,0.,0.,1.,0.,0.])
    dx,dy,angle=states[owner];c=model.bound.centers[owner];co,si=np.cos(angle),np.sin(angle)
    rotation=np.array([[co,-si],[si,co]])
    return np.r_[rotation.ravel(),c-rotation@c+[dx,dy]]



def _nearby_pairs(nets, distance):
    """Find same-plane pairs in bounded GEOS batches using actual posed copper."""
    planes=defaultdict(list)
    for index,net in enumerate(nets):
        planes[net['key'][0]].append(index)
    for indices in planes.values():
        if len(indices)<2:continue
        copper=np.asarray([nets[i]['geometry'] for i in indices],dtype=object)
        tree=shapely.STRtree(copper)
        for start in range(0,len(copper),128):
            cancel_check()
            left,right=tree.query(copper[start:start+128],predicate='dwithin',distance=distance)
            valid=left+start<right
            for a,b in zip(left[valid]+start,right[valid]):
                yield nets[indices[a]],nets[indices[b]]


def frame(checker,states,replacements,settings,progress,owners=None,scopes=None,*,electrical=False,pieces=(),changed_refs=None,ws_out=None):
    from .drc_policy import enabled,ALL
    if not electrical and not getattr(settings,'drc_checks',ALL):
        if progress:progress(100,'所有尺寸DRC类别均未启用')
        return []
    from .drc import separation_region
    from .drc_rules import effective_clearances
    m=checker.model;p=checker.p;clearances=effective_clearances(p,settings);dbu=m.data.dbu_um;states=np.asarray(states,float)
    changed_nets=None if changed_refs is None else {(k.split('/')[0],m.nodes[m.ids[k,i]]['net']) for k,i in changed_refs}
    def dependencies(values):return tuple(sorted(v for v in values if v>=0))
    def wanted(deps):return (scopes is None or deps in scopes) and (owners is None or bool(set(deps).intersection(owners)))
    replacements=replacements or {};overrides={};linked={};groups=defaultdict(list);items=[]
    for layer,rows in replacements.items():
        for row in rows:
            for i in row['indices']:
                overrides[layer,i]=row['geometry']
                if 'motion_owner' in row:linked[layer,i]=row['motion_owner']
    if not hasattr(checker,'templates'):
        base=defaultdict(list)
        for node in m.nodes:
            role=m.roles[node['key']]
            if role in ('运动RDL','固定RDL'):base[node['key'].split('/')[0],node['net']].append(dict(node=node,role=role))
        checker.templates={key:(rows,shapely.union_all([r['node']['poly'] for r in rows])) for key,rows in base.items()}
    if not hasattr(checker,'rigid_candidates'):
        candidates=defaultdict(set)
        for link in getattr(m.connections,'links',()):
            a=(link['upper'],link['upper_index']);b=(link['lower'],link['lower_index'])
            for receiver,via in ((a,b),(b,a)):
                if m.roles.get(receiver[0]) in ('运动RDL','固定RDL') and m.roles.get(via[0]) in ('运动过孔','固定过孔'):
                    candidates[receiver].add(m.nodes[m.ids[via]]['owner'])
        checker.rigid_candidates=candidates
    proved={}
    bound_tol=dbu*1.e-4
    for ref,g in overrides.items():
        node=m.nodes[m.ids[ref]]
        owner=linked.get(ref,node['owner'])
        poly=node['poly']
        if g is poly and (owner<0 or not np.any(states[owner])):
            proved[ref]=owner
            continue
        if shapely.get_num_coordinates(g)!=shapely.get_num_coordinates(poly):
            continue
        if abs(g.area-poly.area)>max(dbu*dbu,poly.area*1.e-8):
            continue
        gb=g.bounds
        normalized=None
        for owner in dict.fromkeys([linked.get(ref,node['owner']),*sorted(checker.rigid_candidates.get(ref,()))]):
            expected=m.moved(poly,owner,states)
            eb=expected.bounds
            if (abs(gb[0]-eb[0])>bound_tol or abs(gb[1]-eb[1])>bound_tol or
                    abs(gb[2]-eb[2])>bound_tol or abs(gb[3]-eb[3])>bound_tol):
                continue
            # Verify coordinates, not area or bounding boxes. A copper edit
            # that merely resembles a translated source cannot reuse its DRC.
            if normalized is None:normalized=g.normalize()
            if expected.normalize().equals_exact(normalized,dbu*1.e-7):proved[ref]=owner;break
    for key,(template,original) in checker.templates.items():
        groups[key]=[dict(r,changed=(r['node']['key'],r['node']['index']) in overrides and (r['node']['key'],r['node']['index']) not in proved,
                         motion_owner=proved.get((r['node']['key'],r['node']['index']),r['node']['owner'])) for r in template]
    nets=[];matrices={}
    for count,(key,rows) in enumerate(groups.items()):
        cancel_check()
        if progress:progress(round(65*count/max(1,len(groups))),f'当前图形 DRC · 金属平面 {key[0]}')
        layers=tuple(sorted({r['node']['key'] for r in rows}));who={r['motion_owner'] for r in rows}
        rigid=not any(r['changed'] for r in rows) and len(who)==1;owner=next(iter(who)) if rigid else -1
        original=checker.templates[key][1]
        if not rigid:
            for r in rows:
                node=r['node'];ref=node['key'],node['index']
                r['geometry']=overrides[ref] if ref in overrides else m.moved(node['poly'],node['owner'],states)
        actual=m.moved(original,owner,states) if rigid else (rows[0]['geometry'] if len(rows)==1 else shapely.union_all([r['geometry'] for r in rows]))
        local_p=for_net(m,p,key[1])
        rules={role:effective_rules(local_p,settings,role) for role in {r['role'] for r in rows}}
        refs=tuple(sorted((r['node']['key'],r['node']['index']) for r in rows))
        if rigid and owner not in matrices:matrices[owner]=_matrix(m,owner,states)
        net=dict(key=key,rows=rows,original=original,geometry=actual,rigid=rigid,owner=owner,owners=who,
                 matrix=matrices[owner] if rigid else None,layers=layers,refs=refs,space=max(s for w,s in rules.values()))
        nets.append(net)
        deps=dependencies(who)
        if not wanted(deps) or (changed_nets is not None and key not in changed_nets):continue
        checked=original if rigid else actual
        seen=set()
        def add_rule(kind,g,required,angular=False):
            world=m.moved(g,owner,states) if rigid else g
            identity=kind,world.wkb
            if identity in seen:return
            seen.add(identity)
            items.append(dict(layer=layers[0],layers=layers,geometry=world,kind=kind,net=key[1],refs=refs,
                              owner=deps[0] if len(deps)==1 else -1,dependencies=deps,required_um=None if angular else required,
                              required_deg=required if angular else None,_measurement_dbu=m.data.dbu_um,_measurement_copper=actual))
        angle=getattr(settings,'drc_min_angle_deg',0) if enabled(settings,'angle') else 0.
        mixed=len(rules)>1
        if angle and mixed:
            for kind,g in checker.cached(checked,0.,0.,angle,rigid=rigid):add_rule(kind,g,angle,angular=True)
        for role,(width,space) in rules.items():
            # Different declared rules on a net still see its complete copper.
            region=shapely.union_all([r['node']['poly'] if rigid else r['geometry'] for r in rows if r['role']==role]) if mixed else None
            for kind,g in checker.cached(checked,width if enabled(settings,'width') else 0.,space if enabled(settings,'space') else 0.,0. if mixed else angle,rigid=rigid):
                if kind=='最小内角不足':add_rule(kind,g,angle,angular=True)
                elif region is None or g.intersects(region):add_rule(kind,g,width if kind=='线宽不足' else space)
    if ws_out is not None and nets:
        from .drc_ws import measure_nets_min_ws
        start_um = max(
            float(getattr(p, 'line_width_um', 15.0) or 15.0),
            float(getattr(p, 'line_space_um', 15.0) or 15.0),
            15.0,
        )
        mw, ms = measure_nets_min_ws(checker, nets, dbu, start_um=start_um)
        ws_out['min_width_um'] = mw
        ws_out['min_spacing_um'] = ms
    spacing=enabled(settings,'space')
    maximum=max((n['space'] for n in nets),default=0.) if spacing else 0.
    pairs=_nearby_pairs(nets,maximum) if spacing or electrical else ()
    for a,b in pairs:
        cancel_check()
        if changed_nets is not None and a['key'] not in changed_nets and b['key'] not in changed_nets:continue
        deps=dependencies(a['owners']|b['owners'])
        if not wanted(deps):continue
        if not spacing:
            overlap=a['geometry'].intersection(b['geometry'])
            if not overlap.is_empty:
                layers=tuple(sorted(set(a['layers']+b['layers'])))
                items.append(dict(layer=layers[0],layers=layers,geometry=overlap,kind='异网短接',short_circuit=True,
                                  nets=(a['key'][1],b['key'][1]),refs=a['refs']+b['refs'],dependencies=deps))
            continue
        space=max(a['space'],b['space'])
        if not a['geometry'].dwithin(b['geometry'],space):continue
        same=a['rigid'] and b['rigid'] and (a['owner']==b['owner'] or np.allclose(a['matrix'],b['matrix'],rtol=0,atol=dbu*1e-7))
        if same:
            pair_key=(a['refs'],b['refs'],space)
            if pair_key not in checker.pairs:checker.pairs[pair_key]=separation_region(a['original'],b['original'],space,dbu)
            bad=checker.pairs[pair_key]
        else:bad=separation_region(a['geometry'],b['geometry'],space,dbu)
        if same:bad=m.moved(bad,a['owner'],states)
        if not bad.is_empty:
            layers=tuple(sorted(set(a['layers']+b['layers'])))
            items.append(dict(layer=layers[0],layers=layers,geometry=bad,kind='异网短接 / 线距不足',
                              nets=(a['key'][1],b['key'][1]),refs=a['refs']+b['refs'],required_um=space,_measurement_pair=(a['geometry'],b['geometry']),dependencies=deps,owner=deps[0] if len(deps)==1 else -1))
    # Reconstruction cuts: curved boundary seams and short bridges between two seams.
    if pieces and enabled(settings,'cut'):
        from .drc_cuts import items as cut_items
        items.extend(cut_items(m,states,pieces,settings,dbu,wanted,cache=checker.cut_cache))
    if not hasattr(checker,'enclosures'):
        catalogue={}
        for link in getattr(m.connections,'links',()):
            a=(link['upper'],link['upper_index']);b=(link['lower'],link['lower_index'])
            for via,rdl in ((a,b),(b,a)):
                vr=m.roles.get(via[0]);rr=m.roles.get(rdl[0])
                if vr in ('运动过孔','固定过孔') and rr in ('运动RDL','固定RDL'):
                    catalogue.setdefault((via,rdl[0].split('/')[0],rr),set()).add(rdl)
        for record in m.records:
            for ref in m.connections.fixed_interfaces(record['key'],record['index']):
                catalogue.setdefault(((record['key'],record['index']),ref[0].split('/')[0],'固定RDL'),set()).add(tuple(ref))
        checker.enclosures=catalogue
        checker._enclosure_buffers={};checker._enclosure_same={}
    catalogue=checker.enclosures
    for (ref,plane,role),receivers in (catalogue.items() if enabled(settings,'enclosure') else ()):
        if changed_refs is not None and ref not in changed_refs and not changed_refs.intersection(receivers):continue
        cancel_check();node=m.nodes[m.ids[ref]];owner=linked.get(ref,node['owner'])
        deps=dependencies({owner,*[proved.get(target,m.nodes[m.ids[target]]['owner']) for target in receivers]})
        if not wanted(deps):continue
        same=all((target not in overrides or target in proved) and proved.get(target,m.nodes[m.ids[target]]['owner'])==owner for target in receivers)
        from .drc_rules import clearance
        local_p=for_net(m,p,node['net'])
        enclosure=clearance(local_p.moving_annulus_um if role=='运动RDL' else local_p.annulus_um,settings)
        # Buffer BEFORE the rigid transform: rotating the tessellation after
        # buffering preserves a common motion exactly, unlike re-buffering it.
        buf_key=(ref,enclosure)
        required=checker._enclosure_buffers.get(buf_key)
        if required is None:
            required=node['poly'].buffer(enclosure/math.cos(math.pi/128),quad_segs=32)
            checker._enclosure_buffers[buf_key]=required
        if same:
            same_key=(ref,plane,role,enclosure)
            cached_same=checker._enclosure_same.get(same_key)
            if cached_same is None:
                union_target=shapely.union_all([m.nodes[m.ids[receiver]]['poly'] for receiver in receivers])
                missing0=required.difference(union_target)
                cached_same=(missing0,union_target) if missing0.area>dbu*dbu else (None,None)
                checker._enclosure_same[same_key]=cached_same
            missing,union_target=cached_same
            if missing is not None:
                missing=m.moved(missing,owner,states)
                layers=tuple(sorted({k for k,i in receivers}))
                moved_via=m.moved(node['poly'],owner,states)
                items.append(dict(layer=layers[0],layers=layers,geometry=missing,kind='孔盘包围不足',owner=deps[0] if len(deps)==1 else -1,dependencies=deps,rdl_role=role,
                                  source_layer=ref[0],source_index=ref[1],refs=(ref,*sorted(receivers)),
                                  origin=list(moved_via.centroid.coords[0]),required_um=enclosure,_measurement_enclosure=(moved_via,m.moved(union_target,owner,states))))
            continue
        target=[overrides[receiver] if receiver in overrides else m.moved(m.nodes[m.ids[receiver]]['poly'],m.nodes[m.ids[receiver]]['owner'],states) for receiver in receivers]
        union_target=target[0] if len(target)==1 else shapely.union_all(target)
        moved_required=m.moved(required,owner,states)
        if union_target.covers(moved_required):continue
        missing=moved_required.difference(union_target)
        if missing.area>dbu*dbu:
            layers=tuple(sorted({k for k,i in receivers}))
            moved_via=m.moved(node['poly'],owner,states)
            items.append(dict(layer=layers[0],layers=layers,geometry=missing,kind='孔盘包围不足',owner=deps[0] if len(deps)==1 else -1,dependencies=deps,rdl_role=role,
                              source_layer=ref[0],source_index=ref[1],refs=(ref,*sorted(receivers)),
                              origin=list(moved_via.centroid.coords[0]),required_um=enclosure,_measurement_enclosure=(moved_via,union_target)))
    from .edge_clearance import edge_violations
    from .width_keepout import violations as keepout_violations
    for row in [*(edge_violations(m,states,p,settings,replacements,owners) if enabled(settings,'board') else ()),*(keepout_violations(m,states,replacements) if enabled(settings,'keepout') else ())]:
        refs=[(row['layer'],i) for i in row.get('indices',(row.get('index',0),))]
        if changed_refs is not None and not changed_refs.intersection(refs):continue
        deps=dependencies({linked.get(ref,m.nodes[m.ids[ref]]['owner']) for ref in refs if ref in m.ids})
        if wanted(deps):items.append(dict(row,dependencies=deps,owner=deps[0] if len(deps)==1 else -1))
    # Mechanical clearances use the same signed dimensional tolerance and
    # report local witnesses rather than a whole DIE-sized error rectangle.
    moved=[] if changed_refs is not None else [m.moved(d,i,states) for i,d in enumerate(getattr(m,'case',{}).get('dies',()))]
    board=getattr(m,'case',{}).get('board');guard=max(dbu*1.e-6,1.e-9)
    for i,die in enumerate(moved):
        if wanted((i,)) and enabled(settings,'die_edge'):
            required=clearances.min_package_clearance_um
            bad=die.difference(board.buffer(-required))
            if not bad.is_empty:
                items.append(dict(layer='',layers=(),geometry=bad,kind='芯片到封装机械净距不足',owner=i,dependencies=(i,),refs=(),required_um=required,actual_um=die.distance(board.boundary) if board.covers(die) else -float(np.max(shapely.distance(shapely.points(shapely.get_coordinates(die.difference(board))),board),initial=0.))))
        for j in range(i):
            deps=(j,i)
            if not wanted(deps) or not enabled(settings,'die_gap'):continue
            required=clearances.min_die_gap_um
            if die.distance(moved[j])<required-guard or die.intersects(moved[j]):
                bad=shapely.union_all([die.intersection(moved[j].buffer(required+guard)),moved[j].intersection(die.buffer(required+guard))])
                if bad.is_empty:
                    from shapely.ops import nearest_points
                    bad=shapely.LineString(nearest_points(die,moved[j])).buffer(dbu)
                items.append(dict(layer='',layers=(),geometry=bad,kind='芯片间机械净距不足',owner=-1,dependencies=deps,refs=(),required_um=required,actual_um=die.distance(moved[j])))
    if progress:progress(100,f'当前图形 DRC 完成 · {len(items)} 组违规')
    return items


def locations(items,measure=True,*,separate_shorts=False):
    """Exactly one table row and one locator per connected witness component."""
    from .drc_actual import measured
    from .drc_waivers import event_id, waivable

    def witnesses():
        for item in items:
            cancel_check()
            pair=item.get('_measurement_pair')
            if separate_shorts and pair is not None and item.get('nets'):
                overlap=pair[0].intersection(pair[1])
                if not overlap.is_empty:
                    # An edge or point of contact still connects these nets.
                    yield dict(item,geometry=overlap,kind='异网短接',short_circuit=True)
                    yield dict(item,geometry=item['geometry'].difference(overlap),kind='线距不足')
                    continue
            yield item
    rows=[];seen=set()
    for item in witnesses():
        identity=event_id(item)
        layers=tuple(sorted(item.get('layers',(item.get('layer',''),))))
        can_ignore=waivable(item)
        pending=[item['geometry']]
        while pending:
            geometry=pending.pop()
            if geometry.is_empty:continue
            if geometry.geom_type.startswith('Multi') or geometry.geom_type=='GeometryCollection':
                pending.extend(geometry.geoms);continue
            key=(layers,identity,geometry.normalize().wkb)
            if key in seen:continue
            seen.add(key)
            rows.append(dict({k:v for k,v in item.items() if not k.startswith('_measurement')},
                             **(measured(item,geometry) if measure and not item.get('short_circuit') else {}),
                             geometry=geometry,point=list(geometry.representative_point().coords[0]),waivable=can_ignore))
    return sorted(rows,key=lambda q:(q.get('layer',''),q['kind'],tuple(q['point'])))


def coupled_scopes(model,parameters,settings):
    """Conservative electrical dependencies, excluding provably remote planes."""
    from .statistics import mean_and_bounds
    groups=defaultdict(list)
    for node in model.nodes:
        if model.roles[node['key']] in ('运动RDL','固定RDL'):
            groups[node['key'].split('/')[0],node['net']].append(node)
    nets=[];count=len(model.case['dies']);scopes=set()
    # Prove remote mechanical pairs independent before building cross products.
    from .drc_rules import effective_clearances
    mechanical=effective_clearances(parameters,settings);envelopes=[]
    for i,die in enumerate(model.case['dies']):
        mean,bound=mean_and_bounds(parameters.for_die(i),count)
        radius=np.max(np.linalg.norm(shapely.get_coordinates(die)-model.bound.centers[i],axis=1))
        reach=np.linalg.norm(abs(mean[:2])+bound[:2])+2*radius*min(1.,(abs(mean[2])+bound[2])/2)
        x0,y0,x1,y1=die.bounds;envelopes.append(shapely.box(x0-reach,y0-reach,x1+reach,y1+reach))
    mechanical_tree=shapely.STRtree(envelopes)
    for i,g in enumerate(envelopes):
        for j in mechanical_tree.query(g,predicate='dwithin',distance=mechanical.min_die_gap_um+model.data.dbu_um):
            if j>i:scopes.add((i,int(j)))
    for (plane,net),nodes in groups.items():
        deps=tuple(sorted({n['owner'] for n in nodes if n['owner']>=0}))
        if len(deps)>1:scopes.add(deps)
        bounds=[]
        for node in nodes:
            g=node['poly'];owner=node['owner'];reach=0.
            if owner>=0:
                mean,bound=mean_and_bounds(parameters.for_die(owner),count)
                radius=np.max(np.linalg.norm(shapely.get_coordinates(g)-model.bound.centers[owner],axis=1))
                reach=np.linalg.norm(np.abs(mean[:2])+bound[:2])+2*radius*min(1.,(abs(mean[2])+bound[2])/2)
            x0,y0,x1,y1=g.bounds;bounds.append(shapely.box(x0-reach,y0-reach,x1+reach,y1+reach))
        nets.append((plane,deps,shapely.union_all(bounds)))
    margin=max(maximum(parameters,'line_space_um'),maximum(parameters,'wafer_line_space_um'))-settings.drc_tolerance_um+1.
    tree=shapely.STRtree([v[2] for v in nets])
    for i,(plane,deps,envelope) in enumerate(nets):
        for j in tree.query(envelope,predicate='dwithin',distance=margin):
            other=nets[int(j)]
            scope=tuple(sorted(set(deps+other[1])))
            if j>i and plane==other[0] and len(scope)>1:scopes.add(scope)
    return sorted(scopes)
