"""Immutable geometry cache, vector transforms and equivalent state checks."""
from collections import OrderedDict
import math
import time
import numpy as np
import shapely
from shapely.geometry import Polygon
from shapely.strtree import STRtree
from .resources import parallel_map,resource_profile
from .session_cache import EphemeralCache
from .preview import rigid_transform,default_motion
from .layer_roles import NON_PARTICIPATING


def polygons_from_arrays(arrays):
    groups={};result=np.empty(len(arrays),object)
    for i,a in enumerate(arrays):groups.setdefault(len(a),[]).append(i)
    for indices in groups.values():result[indices]=shapely.polygons(np.asarray([arrays[i] for i in indices]))
    invalid=~shapely.is_valid(result)
    if np.any(invalid):result[invalid]=shapely.buffer(result[invalid],0.)
    return result


def compiled_polygons(data,key,arrays):
    cache=getattr(data,'_poly_cache',None)
    token=(key,id(arrays),len(arrays))
    if cache is not None and token in cache:
        return cache[token]
    geos=polygons_from_arrays(arrays)
    if cache is None:
        cache={};data._poly_cache=cache
    cache[token]=geos
    return geos

class GeometryCache:
    def __init__(self,data):
        from .geometry_errors import sanitize_data
        sanitize_data(data)
        self.data=data;self.profile=resource_profile();self.layers={}
        def compile_layer(item):
            key,arrays=item;counts=np.array([len(a) for a in arrays],np.int32);offsets=np.r_[0,counts.cumsum()]
            flat=np.concatenate(arrays) if arrays else np.empty((0,2));geometry=compiled_polygons(data,key,arrays)
            centers=shapely.get_coordinates(shapely.centroid(geometry))
            radii=shapely.distance(shapely.centroid(geometry),shapely.boundary(geometry))
            radii=np.where(shapely.covers(geometry,shapely.centroid(geometry)),radii,0.)
            return key,dict(flat=flat,counts=counts,offsets=offsets,centers=centers,geometry=geometry,radii=radii,
                            uniform=int(counts[0]) if len(counts) and np.all(counts==counts[0]) else 0,nominal=arrays)
        self.layers=dict(parallel_map(compile_layer,data.layers.items(),self.profile))
        self.bytes=sum(q['flat'].nbytes+q['centers'].nbytes+q['radii'].nbytes for q in self.layers.values())
    @property
    def geometries(self):return {k:v['geometry'] for k,v in self.layers.items()}
    def bind(self,case,motions,keys,parameters=None):
        return BoundGeometry(self,case,motions,keys,parameters)

class BoundGeometry:
    def __init__(self,cache,case,motions,keys,parameters=None):
        self.cache=cache;self.case=case;self.keys=list(keys);self.owners={};self.vertex_owners={};self.moving_owners={};self.workers=1;self.calibration=None
        from .pivots import rotation_centers
        self.centers=rotation_centers(case,parameters)
        for key in self.keys:
            q=cache.layers[key];mode=default_motion(case.get('roles',{}).get(key));n=len(q['centers'])
            if case.get('roles',{}).get(key)=='芯片边框':
                from .core import match_die_index
                own=np.array([match_die_index(poly,case['dies'],cache.data.dbu_um) for poly in q['geometry']],np.int32)
            elif mode=='fixed':own=np.full(n,-1,np.int32)
            elif key in case.get('ownership',{}):
                own=np.asarray(case['ownership'][key],np.int32).copy()
            else:
                # Auxiliary graphics do not acquire an owner from XY proximity.
                own=np.full(n,-2,np.int32)
            self.owners[key]=own;self.moving_owners[key]=np.unique(own[own>=0]);self.vertex_owners[key]=np.repeat(own,q['counts']) if len(self.moving_owners[key]) else None
        self.owner_radii=np.zeros(len(self.centers))
        for key in self.keys:
            owners=self.vertex_owners[key]
            if owners is None:continue
            valid=owners>=0;radius=np.linalg.norm(cache.layers[key]['flat'][valid]-self.centers[owners[valid]],axis=1)
            np.maximum.at(self.owner_radii,owners[valid],radius)
    def transform_points(self,points,owners,states):
        from .acceleration import rigid_points
        return rigid_points(np.asarray(points),np.asarray(owners),self.centers,np.asarray(states))
    def transform(self,states,workers=None,*,keys=None):
        states=np.asarray(states,float)
        def one(key):
            q=self.cache.layers[key];own=self.vertex_owners[key]
            if own is None or not np.any(states[self.moving_owners[key]]):return key,dict(polygons=q['nominal'],centers=q['centers'])
            flat=self.transform_points(q['flat'],own,states)
            arrays=flat.reshape(-1,q['uniform'],2) if q['uniform'] else [flat[a:b] for a,b in zip(q['offsets'][:-1],q['offsets'][1:])]
            return key,dict(polygons=arrays,centers=self.transform_points(q['centers'],self.owners[key],states))
        profile=dict(self.cache.profile)
        profile['workers']=workers if workers is not None else self.workers
        return dict(parallel_map(one,self.keys if keys is None else keys,profile))
    def calibrate(self,states):
        """Measure once in the preview worker; parallelism must earn its overhead."""
        moving=[k for k in self.keys if self.vertex_owners[k] is not None]
        workers=min(self.cache.profile['workers'],len(moving))
        if workers<2 or sum(len(self.cache.layers[k]['flat']) for k in moving)<80000:
            self.calibration=dict(workers=1,reason='Small workload');return self.transform(states)
        samples={1:[],workers:[]};frames={}
        for _ in range(2):
            for n in (1,workers):
                start=time.perf_counter();frames[n]=self.transform(states,workers=n);samples[n].append((time.perf_counter()-start)*1000)
        self.workers=workers if np.median(samples[workers])<.9*np.median(samples[1]) else 1
        self.calibration=dict(workers=self.workers,samples_ms=samples,reason='Use threads only with at least 10% measured reduction')
        return frames[self.workers]


def check_frame(bound,roles,p,result,states,layers,scheme,connections=None,check_interfaces=True,include_pairs=True,active_owners=None,settings=None):
    from .drc_rules import effective_clearances
    from .drc_policy import enabled,contact_frame
    p=effective_clearances(p,settings)
    case=bound.case;tol=max(1e-9,bound.cache.data.dbu_um*1e-6);failures=[]
    def fail(kind,points,owners=None):
        points=np.asarray(points).reshape(-1,2)
        if owners is None:owners=[-1]*len(points)
        failures.extend(dict(kind=kind,point=point.tolist(),owner=int(owner)) for point,owner in zip(points,owners))
    if include_pairs and np.any(states):
        for key,owners in bound.owners.items():
            if roles.get(key) not in ('运动RDL','运动过孔'):continue
            for index in np.flatnonzero(owners<0):
                fail(f'运动归属未解析：{key} #{index+1}，保持名义位置，不能判为随动通过',[bound.cache.layers[key]['centers'][index]])
    moved=[Polygon(rigid_transform(np.asarray(d.exterior.coords),c,z)) for d,c,z in zip(case['dies'],bound.centers,states)]
    for i,die in enumerate(moved):
        if active_owners is not None and i not in active_owners:continue
        if enabled(settings,'die_edge') and (not case['board'].covers(die) or die.distance(case['board'].boundary)<=p.min_package_clearance_um+tol):fail(f'DIE {i+1}触碰封装净距边界',[die.centroid.coords[0]],[i])
        for j in range(i if include_pairs and enabled(settings,'die_gap') else 0):
            if die.distance(moved[j])<=p.min_die_gap_um+tol:fail(f'DIE {j+1}/{i+1}触碰芯片净距边界',[np.mean([die.centroid.coords[0],moved[j].centroid.coords[0]],axis=0)])
    obstacle_keys=[k for k in layers if roles.get(k)=='禁布区'] if enabled(settings,'keepout') else []
    if obstacle_keys:
        obstacles=np.concatenate([polygons_from_arrays(layers[k]['polygons']) for k in obstacle_keys])
        if len(obstacles):
            tree=STRtree(obstacles)
            for key,layer in layers.items():
                if roles.get(key) not in ('运动过孔','固定过孔','运动RDL','固定RDL'):continue
                indices=np.arange(len(bound.owners[key]))
                if active_owners is not None:indices=indices[np.isin(bound.owners[key],list(active_owners))]
                if not len(indices):continue
                polygons=polygons_from_arrays([layer['polygons'][i] for i in indices])
                if not np.all(shapely.is_valid(polygons)):raise ValueError(f'图层{key}含无效几何，无法检查禁布区')
                pairs=tree.query(polygons,predicate='intersects')
                if pairs.size:
                    inside=shapely.relate_pattern(polygons[pairs[0]],obstacles[pairs[1]],'T********')
                    hits=indices[np.unique(pairs[0,inside])]
                    if len(hits):fail(f'图层{key}侵入禁布区',layer['centers'][hits],bound.owners[key][hits])
    if check_interfaces:
        connections=connections or case.get('connections')
        from .contact import ContactModel
        model=ContactModel(bound.cache.data,case,roles,connections,bound.cache,parameters=p)
        for issue in contact_frame(model,states,p,settings)['issues']:
            if issue['scheme']==scheme:fail(issue['kind'],[issue['point']])
        from .edge_clearance import edge_violations
        for q in (edge_violations(model,states,p,settings) if enabled(settings,'board') else []):fail(q['kind'],[q['point']])
    return dict(problem_percent=100 if failures else 0,failures=failures,scope='已导入几何的净距、禁布区和有名义向下连接的接口窗口；不是完整DRC')

class PreviewEngine:
    """One engine per geometry/role/motion generation; called by one UI worker."""
    def __init__(self,cache,case,roles,motions,p,result,connections,cache_group=None,cache_identity=None,contact_model=None):
        self.bound=cache.bind(case,motions,[k for k in cache.layers if roles.get(k,'不参与') not in NON_PARTICIPATING],p)
        self.roles=roles;self.p=p;self.result=result;self.connections=connections;self.cache_group=cache_group
        from .settings import ViewSettings
        self.default_settings=ViewSettings()
        from .session_cache import SessionCache
        self.shared_frames=cache_group is not None and cache_identity is not None
        if self.shared_frames:
            with cache_group.lock:
                if cache_identity not in cache_group.frame_stores:
                    cache_group.frame_stores[cache_identity]=SessionCache(group=cache_group,frame_ram=cache_group.shared_frame_ram())
                self.frames=cache_group.frame_stores[cache_identity]
                self.frames.pose_source=(cache_identity,'预演帧',None)
        else:self.frames=SessionCache(group=cache_group)
        self.deformer=None;self.deformers={}
        from .contact import ContactModel
        self.contact=contact_model if contact_model is not None else ContactModel(cache.data,case,roles,connections,cache,motions,p)
        from .session_cache import EphemeralCache
        self.intermediate=EphemeralCache()
    def configure_deformation(self,enabled,settings):
        """Compatibility for old callers; the retired preview never runs."""
        self.deformer=None;self.deformation_key=(False,'retired-v38')
    def configure_drc(self,enabled,settings):
        key=(bool(enabled),*settings.drc_key())
        if enabled and not hasattr(self,'global_drc'):
            from .drc import GlobalDRC
            self.global_drc=GlobalDRC(self.contact,self.p)
        self.drc_key=key;self.drc_enabled=enabled;self.drc_settings=settings
    def configure_width(self,enabled,settings):
        key=settings.width_key() if enabled else (False,)
        if getattr(self,'width_key',(False,))==key:return
        if enabled:
            from .width_analysis import WidthAnalyzer
            if not hasattr(self,'width_analyzers'):self.width_analyzers={}
            if key not in self.width_analyzers:self.width_analyzers[key]=WidthAnalyzer(self.contact,self.p,settings,self.cache_group)
            self.width_analyzer=self.width_analyzers[key]
            self.width_analyzer.cache.pose_source=(getattr(self,'signature',None),'宽度',key)
        self.width_key=key
    def width_summary(self,progress):
        from .width_summary import summarize
        key=('width-extremes-v36',self.signature,self.width_key)
        if self.cache_group is None:return summarize(self.width_analyzer,self.p,progress)
        values=self.cache_group.values
        # The all-pose index belongs to the pinned zero view. Switching
        # ordinary rows must never evict it, even with a one-entry cache.
        values.pin(key)
        return values.get_or_compute(key,lambda:summarize(self.width_analyzer,self.p,progress))

    def configure_reconstruction(self,enabled,settings):
        key=settings.reconstruction_key() if enabled else (False,)
        if getattr(self,'reconstruction_config',(False,))==key:return
        previous=getattr(self,'reconstructor',None);self.reconstructor=None
        if enabled:
            from .reconstruction import Reconstructor
            if not hasattr(self,'reconstructors'):self.reconstructors={}
            if not hasattr(self,'reconstruction_plan_pool'):self.reconstruction_plan_pool={}
            if not hasattr(self,'reconstruction_block_pool'):self.reconstruction_block_pool=EphemeralCache(budget=64*1024**2,max_entries=4096)
            if key not in self.reconstructors:self.reconstructors[key]=Reconstructor(self.contact,self.p,settings,self.cache_group,self.reconstruction_plan_pool,self.reconstruction_block_pool)
            self.reconstructor=self.reconstructors[key]
            self.reconstructor.predecessor=previous
            self.reconstructor.cache.pose_source=(getattr(self,'signature',None),'重构',key)
        self.reconstruction_config=key
    def cache_key(self):
        return (getattr(self,'deformation_key',None),getattr(self,'drc_key',None),getattr(self,'width_key',(False,)),
                getattr(self,'reconstruction_config',(False,)))
    def close(self):
        if not self.shared_frames:self.frames.close()
        self.intermediate.clear()
        if hasattr(self,'reconstruction_block_pool'):self.reconstruction_block_pool.clear()
        for d in self.deformers.values():d.close()
        self.deformers.clear()
        for analyzer in getattr(self,'width_analyzers',{}).values():analyzer.close()
        for reconstructor in getattr(self,'reconstructors',{}).values():reconstructor.close()
    @staticmethod
    def final_copper(deformation,reconstruction):
        if not reconstruction:return deformation
        by_ref={}
        for source in (deformation,reconstruction):
            for layer,items in source.items():
                for q in items:
                    for i in q['indices']:by_ref[layer,i]=q
        changed={}
        for (layer,i),q in by_ref.items():
            if i==q['indices'][0]:changed.setdefault(layer,[]).append(q)
        return changed

    def frame(self,states,progress=lambda *_:None,quick=False,*,statistics_only=False):
        states=np.array(states,dtype=float,copy=True);states[states==0]=0.
        if not np.any(states):quick=False
        key=(self.cache_key(),np.asarray(states,float).tobytes(),bool(quick))
        complete=(self.cache_key(),np.asarray(states,float).tobytes(),False)
        if statistics_only:key=(*key,'statistics');complete=(*complete,'statistics')
        cached=self.frames.get(complete) if quick else None
        if cached is None:cached=self.frames.get(key)
        if cached is None and quick:cached=self.intermediate.get(key)
        if cached is not None:
            progress(100,'重用已完成的预演状态缓存');return cached
        progress(0,'生成当前几何状态')
        layers=self.bound.calibrate(states) if self.bound.calibration is None else self.bound.transform(states)
        from .drc_policy import contact_frame
        reconstructor=getattr(self,'reconstructor',None)
        active_settings=getattr(self,'drc_settings',None) or getattr(reconstructor,'settings',None) or self.default_settings
        # Reconstruction computes contacts from the final copper below.
        current=None if reconstructor is not None else contact_frame(self.contact,states,self.p,active_settings)
        deformation=None
        mechanical=check_frame(self.bound,self.roles,self.p,self.result,states,layers,1,self.connections,False,settings=getattr(self,'drc_settings',None) or getattr(getattr(self,'reconstructor',None),'settings',None) or getattr(getattr(self,'width_analyzer',None),'settings',None) or self.default_settings)
        checks={s:dict(mechanical,failures=list(mechanical['failures'])) for s in (1,2,3)}
        for s,check in checks.items():
            check['failures'] += [dict(kind=q['kind'],point=q['point']) for q in (current or {}).get('issues',()) if q['scheme']==s]
            check['problem_percent']=100 if check['failures'] else 0
            check['scope']='当前状态：线距控制区与下一金属层其他几何网络接触，另检查净距/禁布区'
        frame=dict(motion_issues=list(self.connections.ownership_notes) if np.any(states) else [],layers=layers,checks=checks,states=np.asarray(states).copy(),rotation_centers=self.bound.centers.copy(),contact=current)
        if deformation is not None:frame['deformation']=deformation
        if reconstructor is not None:
            # Reconstructed fixed RDL is a hypothesis about an operator's split,
            # so the plot and the piece table share its accepted display geometry.
            frame['reconstruction']=reconstructor.frame(states,deformation,progress,quick=quick)
            if frame['reconstruction'].get('hard_failures'):
                from .reconstruction_diagnostic import display
                frame['reconstruction']=display(frame['reconstruction'],frame['rotation_centers'],states)
                frame['diagnostic_only']=True
            current=contact_frame(self.contact,states,self.p,active_settings,frame['reconstruction']['replacements']);frame['contact']=current
            for scheme,check in checks.items():
                check['failures']=list(mechanical['failures'])+[dict(kind=q['kind'],point=q['point']) for q in current['issues'] if q['scheme']==scheme]
                check['problem_percent']=100 if check['failures'] else 0
        if getattr(self,'drc_enabled',False):
            from .current_drc import locations
            from .drc_policy import category
            from .reconstruction_diagnostic import markers
            reconstruction=frame.get('reconstruction',{})
            # Full reconstruction already checked the same cuts. Diagnostic
            # copper is a different frame and needs its own witness locations.
            diagnostic=frame.get('diagnostic_only',False)
            reuse_cuts=(reconstruction.get('constraints_complete') and not diagnostic and
                        reconstructor.settings.drc_key()==self.drc_settings.drc_key())
            pieces=() if reuse_cuts else reconstruction.get('pieces',())
            drc=self.global_drc.frame(states,reconstruction.get('replacements'),settings=self.drc_settings,
                                      progress=progress,pieces=pieces)
            if reuse_cuts:drc.extend(row for row in reconstruction['violations'] if category(row['kind'])=='cut')
            drc.extend(markers(reconstruction,self.bound.cache.data.dbu_um))
            frame['drc']=drc
            if not statistics_only:frame['drc_locations']=locations(frame['drc'])
        if deformation is not None or getattr(self,'drc_enabled',False):
            from .drc_rules import effective_rules
            cfg=self.deformer.settings if self.deformer is not None else self.drc_settings
            width,space=effective_rules(self.p,cfg)
            frame['drc_rules']=dict(tolerance_um=cfg.drc_tolerance_um,nominal_width_um=self.p.line_width_um,nominal_space_um=self.p.line_space_um,effective_width_um=width,effective_space_um=space,annulus_um=self.p.annulus_um)
        from .edge_clearance import edge_violations
        cfg=getattr(self,'drc_settings',None) or getattr(getattr(self,'width_analyzer',None),'settings',None) or self.default_settings
        overrides=frame.get('deformation',{}).get('replacements',{})
        edges=([v for v in frame['drc'] if v['kind']=='封装边缘线距不足'] if 'drc' in frame else
               edge_violations(self.contact,states,self.p,cfg,overrides))
        frame['edge_clearance']=edges
        for check in checks.values():
            check['failures'].extend(dict(kind=q['kind'],layer=q['layer'],point=q['point']) for q in edges)
            if edges:check['problem_percent']=100
        if getattr(self,'width_key',(False,))[0]:
            from .width_keepout import violations as keepout_violations
            changed=overrides
            if frame.get('reconstruction',{}).get('replacements'):
                changed=self.final_copper(overrides,frame['reconstruction']['replacements'])
                edges=edge_violations(self.contact,states,self.p,cfg,changed)
            edges=edges+keepout_violations(self.contact,states,changed)
            probability=self.width_analyzer.probability
            changed_copper=bool(overrides or frame.get('reconstruction',{}).get('replacements'))
            if probability is not None and edges and not changed_copper:
                annotated=[]
                for q in edges:
                    layer=q['layer'];index=q['indices'][0];node=self.contact.nodes[self.contact.ids[layer,index]]
                    event=probability.edge(layer,index,node['poly'],node['owner'],q['required_um']) if q['kind']!='禁布区侵入' else None
                    annotated.append(dict(q,event_probability=event))
                edges=annotated
            frame['width_analysis']=dict(self.width_analyzer.frame(frame,progress,quick=quick),edge_violations=edges)
        if statistics_only:return frame
        if quick:self.intermediate.put(key,frame)
        else:
            if not np.any(states):self.frames.pin(key)
            self.frames[key]=frame
        return frame

    def global_frame(self,nominal,settings,progress=lambda *_:None):
        return nominal  # legacy call, no retired adaptation or representative sweep
