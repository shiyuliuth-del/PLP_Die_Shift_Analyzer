"""Fixed-RDL rules shared by candidate ranking, live feedback and yield.

Nets are the NOMINAL electrical identities. Reconstructed copper must never be
merged with another net before checking shorts. Visibility is not an input.
"""
from collections import defaultdict
from .network_rules import for_net, maximum
from functools import lru_cache
import math
import threading
import numpy as np
import shapely
from .drc import rule_region,separation_region
from .drc_rules import effective_rules
from .reconstruction import transform
from .resources import cancel_check
from .drc_policy import enabled


@lru_cache(maxsize=512)
def intrinsic(wkb,width,space,dbu):
    g=shapely.from_wkb(wkb)
    from .native_backend import any_violation
    return tuple((name,rule_region(g,value,dbu,op)) for name,op,value in
                 (('线宽不足','width',width),('线距不足','space',space)) if value>0 and any_violation(op,wkb,dbu,value))


class FixedRules:
    def __init__(self,model,p,cfg):
        from .drc_rules import effective_clearances
        self.model=model;self.p=effective_clearances(p,cfg);self.cfg=cfg
        self.width=maximum(p,'line_width_um')-cfg.drc_tolerance_um
        self.space=maximum(p,'line_space_um')-cfg.drc_tolerance_um
        self.parameters=p
        # 关闭“补线区按尺寸DRC修整”时，线宽/线距/内角不再参与补线形状的取舍；
        # 短路、包围量、封装边缘和禁布区仍是硬约束，DRC 报告照常执行。
        self.adjust=bool(getattr(cfg,'reconstruction_drc_trim',False))
        self.dbu=max(model.data.dbu_um,1e-6);self.nets={};self.refnet={};self.vias=defaultdict(list)
        for node in model.nodes:
            layer=node['key']
            if model.roles.get(layer)!='固定RDL':continue
            key=(layer.split('/')[0],node['net']);ref=(layer,node['index'])
            self.nets.setdefault(key,[]).append(ref);self.refnet[ref]=key
        self._effective={key:effective_rules(for_net(model,p,key[1]),cfg) for key in self.nets}
        self.original={key:shapely.union_all([model.nodes[model.ids[ref]]['poly'] for ref in refs]) for key,refs in self.nets.items()}
        by_plane=defaultdict(list)
        for key,geom in self.original.items():by_plane[key[0]].append((key,geom))
        self._plane_trees={plane:(tuple(k for k,_ in rows),tuple(g for _,g in rows),shapely.STRtree([g for _,g in rows])) for plane,rows in by_plane.items()}
        links=defaultdict(set)
        for link in model.connections.links:
            a=(link['upper'],link['upper_index']);b=(link['lower'],link['lower_index'])
            for v,r in ((a,b),(b,a)):
                if model.roles.get(v[0]) in ('运动过孔','固定过孔') and r in self.refnet:links[v].add(self.refnet[r])
        for r in model.records:
            ref=(r['key'],r['index'])
            links[ref].update(self.refnet[q] for q in model.connections.fixed_interfaces(*ref) if q in self.refnet)
        for ref,keys in links.items():
            node=model.nodes[model.ids[ref]]
            # Circumscribed enclosure: do not silently under-check circle chords.
            for key in keys:
                annulus=effective_clearances(for_net(model,p,key[1]),cfg).annulus_um
                required=node['poly'].buffer(annulus/math.cos(math.pi/128),quad_segs=32)
                self.vias[key].append((ref,int(node['owner']),required))
        self.border=self.p.package_clearance_um;self.board=model.case.get('board');self.inside=self.board.buffer(-self.border) if self.board is not None else None
        from .width_keepout import forbidden
        self.keepout=forbidden(model)
        self.contexts={};self.hard_memo={};self._nominal_rows=None;self._nominal_lock=threading.Lock()
        self.cut_cache={}
        from .session_cache import logical_fingerprint
        self.identity=logical_fingerprint((model.data.geometry_id,model.roles,model.connections.order,self.width,self.space,p.annulus_um,p.network_rules_enabled,p.network_rules,self.border,getattr(cfg,'drc_min_angle_deg',0),cfg.drc_checks,self.adjust))

    def for_ref(self,layer,index):
        key=self.refnet.get((layer,index))
        return for_net(self.model,self.parameters,key[1]) if key is not None else self.parameters

    def dimensions(self,key):
        return self._effective.get(key,(self.width,self.space))

    def separation(self,a,b):
        return max(self.dimensions(a)[1],self.dimensions(b)[1])

    def nominal_check(self):
        if self._nominal_rows is None:
            with self._nominal_lock:
                if self._nominal_rows is None:
                    self._nominal_rows=tuple(dict(v,phase='original') for v in self.check({},np.zeros((len(self.model.bound.centers),3))))
        return self._nominal_rows

    def cut_violations(self,states,pieces,*,cache=None):
        from .drc_cuts import items
        return items(self.model,states,pieces,self.cfg,self.dbu,cache=self.cut_cache if cache is None else cache)

    def geometries(self,replacements):
        changed={}
        for layer,rows in (replacements or {}).items():
            for row in rows:
                for index in row['indices']:changed[layer,index]=row['geometry']
        return {key:changed.get(refs[0],self.original[key]) if len(refs)==1 else
                shapely.union_all([changed.get(ref,self.model.nodes[self.model.ids[ref]]['poly']) for ref in refs])
                if any(ref in changed for ref in refs) else self.original[key] for key,refs in self.nets.items()}

    def local(self,key,g,states,vias=None):
        width,space=self.dimensions(key)
        out=list(intrinsic(g.wkb,width if enabled(self.cfg,'width') else 0.,space if enabled(self.cfg,'space') else 0.,self.dbu))
        from .geometry_rules import angle_regions
        angle=angle_regions(g,getattr(self.cfg,'drc_min_angle_deg',0),self.dbu) if enabled(self.cfg,'angle') else shapely.Polygon()
        if not angle.is_empty:out.append(('最小内角不足',angle))
        for ref,owner,required in ((self.vias[key] if vias is None else vias) if enabled(self.cfg,'enclosure') else ()):
            target=self.model.moved(required,owner,states)
            if g.covers(target):continue
            missing=target.difference(g)
            if missing.area>self.dbu*self.dbu:out.append(('孔盘包围不足',missing))
        if enabled(self.cfg,'board') and self.board is not None and (not self.board.covers(g) or g.distance(self.board.boundary)<self.border-self.dbu*.001):
            bad=g.difference(self.inside)
            if not bad.is_empty:out.append(('封装边缘线距不足',bad))
        if enabled(self.cfg,'keepout') and not self.keepout.is_empty and shapely.relate_pattern(g,self.keepout,'T********'):
            out.append(('进入禁布区',g.intersection(self.keepout)))
        return out

    def pair(self,a,b,space=None):
        space=self.space if space is None else space
        if not enabled(self.cfg,'space'):return shapely.Polygon()
        if a.distance(b)>=space:return shapely.Polygon()
        markers=separation_region(a,b,space,self.dbu)
        if a.intersects(b):markers=shapely.union_all([markers,a.intersection(b).buffer(self.dbu)])
        return markers

    def pair_fails(self,a,b,space=None):
        space=self.space if space is None else space
        if not enabled(self.cfg,'space'):return False
        if a.distance(b)>=space:return False
        if a.intersects(b):return True
        from .native_backend import any_violation
        return any_violation('separation',a.wkb,self.dbu,space,b.wkb)

    def passes(self,key,g,states,vias=None):
        """Boolean version: cheap exact failures precede native edge-pair work."""
        for ref,owner,required in ((self.vias[key] if vias is None else vias) if enabled(self.cfg,'enclosure') else ()):
            target=self.model.moved(required,owner,states)
            if not g.covers(target) and target.difference(g).area>self.dbu*self.dbu:return False
        if enabled(self.cfg,'board') and self.board is not None and (not self.board.covers(g) or g.distance(self.board.boundary)<self.border-self.dbu*.001):return False
        if enabled(self.cfg,'keepout') and not self.keepout.is_empty and shapely.relate_pattern(g,self.keepout,'T********'):return False
        if not self.adjust:return True
        from .native_backend import any_violation
        from .geometry_rules import has_angle_violation
        if enabled(self.cfg,'angle') and has_angle_violation(g,getattr(self.cfg,'drc_min_angle_deg',0),self.dbu):return False
        width,space=self.dimensions(key)
        return not ((enabled(self.cfg,'width') and any_violation('width',g.wkb,self.dbu,width)) or (enabled(self.cfg,'space') and any_violation('space',g.wkb,self.dbu,space)))

    def context(self,plan):
        tag=(plan.key,plan.identity)
        if tag in self.contexts:return self.contexts[tag]
        key=self.refnet[plan.layer,plan.index];refs=self.nets[key]
        neighbourhood=plan.source.buffer(2*max(self.width,self.space)+2*self.dbu)
        rest=shapely.union_all([self.model.nodes[self.model.ids[r]]['poly'].intersection(neighbourhood) for r in refs
                               if r!=(plan.layer,plan.index) and self.model.nodes[self.model.ids[r]]['poly'].intersects(neighbourhood)])
        vias=[v for v in self.vias[key] if v[1] in (-1,plan.owner) and self.model.nodes[self.model.ids[v[0]]]['poly'].intersects(plan.source)]
        plane_keys,plane_geos,plane_tree=self._plane_trees[key[0]]
        value=(key,rest,vias,plane_keys,plane_geos,plane_tree);self.contexts[tag]=value;return value

    def quality(self,plan,candidate,pose):
        """Actual rule score of one candidate, without recursively optimizing it."""
        from .native_backend import compute_width_space
        key,rest,vias,plane_keys,plane_geos,tree=self.context(plan)
        width,space=self.dimensions(key)
        states=np.zeros((len(self.model.bound.centers),3));states[plan.owner]=pose
        parts_list=[g for g in (rest,*candidate.values()) if g is not None and not g.is_empty]
        copper=parts_list[0] if len(parts_list)==1 else shapely.union_all(parts_list)
        kinds=set();amount=0.
        active=candidate['A'].buffer(self.dbu*2)
        ab=active.bounds
        rules=[(op,value) for op,value in (('width',width),('space',space)) if self.adjust and enabled(self.cfg,op)]
        if len(rules)==2 and width>0. and space>0.:
            witnesses=compute_width_space(copper.wkb,self.dbu,width,space)
        else:witnesses=(rule_region(copper,value,self.dbu,op) for op,value in rules)
        for (op,_),witness in zip(rules,witnesses):
            if not witness.is_empty and witness.intersects(active):kinds.add(op)
        for ref,owner,required in (vias if enabled(self.cfg,'enclosure') else ()):
            moved_req=self.model.moved(required,owner,states)
            rb=moved_req.bounds
            if rb[0]>ab[2] or rb[2]<ab[0] or rb[1]>ab[3] or rb[3]<ab[1]:continue
            if copper.covers(moved_req):continue
            missing=moved_req.difference(copper).intersection(active).area
            if missing>self.dbu*self.dbu:kinds.add('enclosure');amount+=missing/max(width*space,1e-12)
        if enabled(self.cfg,'board') and self.board is not None and not self.inside.covers(active):
            outside=copper.difference(self.inside).intersection(active)
            if not outside.is_empty:
                kinds.add('board');amount+=outside.area/max(width*space,1e-12)
        if enabled(self.cfg,'keepout') and not self.keepout.is_empty and shapely.relate_pattern(copper.intersection(active),self.keepout,'T********'):
            kinds.add('keepout');amount+=copper.intersection(self.keepout).area/max(width*space,1e-12)
        for j in tree.query(active,predicate='dwithin',distance=self.space+self.dbu*4):
            j=int(j)
            if plane_keys[j]==key:continue
            other=plane_geos[j]
            if not self.adjust:
                # 不做DRC修整时仍把真正的异网接触当成硬错误，但不再按线距扣分。
                if copper.intersects(other):kinds.add('short')
                continue
            pair_space=self.separation(key,plane_keys[j])
            if self.pair_fails(copper,other,pair_space) and self.pair(copper,other,pair_space).intersects(active):
                kinds.add('foreign');gap=copper.distance(other)
                if copper.intersects(other):kinds.add('short')
                amount+=(pair_space-gap)/max(pair_space,1e-12)+(copper.intersection(other).area/max(width*space,1e-12) if gap==0 else 0)
        from .geometry_rules import has_angle_violation
        if self.adjust and enabled(self.cfg,'angle') and has_angle_violation(copper,getattr(self.cfg,'drc_min_angle_deg',0),self.dbu,active):kinds.add('angle')
        from .drc_rules import violation_priority
        return (*violation_priority(kinds),amount)

    def best_regions(self,plan,part,center,pose,style):
        """Keep endpoints fixed; compare finite style-preserving curve candidates.

        The reference neighbours are nominal and fixed, so this decision depends
        only on the owning DIE. Final posed neighbours are checked separately.
        """
        from .reconstruction_route import warp,part_key
        from .drc_rules import pad_first
        from .turn_connection import VARIANTS
        token=('rule-choice-v41',self.identity,style,part_key(part),np.asarray(center).tobytes(),np.asarray(pose).tobytes())
        if token in plan.pose_memo:
            value,_,_=plan.pose_memo[token];plan.pose_memo.move_to_end(token)
            geos,error,score=value;return None if geos is None else dict(geos),error,score
        cancel_check();regions,error=warp(part,plan,center,pose,style)
        if error:return None,error,(float('inf'),float('inf'))
        def quality(candidate):return self.quality(plan,candidate,pose)
        score=quality(regions);best=regions;best_score=score
        hard_key=(plan.key,plan.identity,part_key(part))
        # 关闭DRC修整时不再为规避线宽/线距而搜索其他连接曲线。
        permanent=not self.adjust
        width,space=self.dimensions(self.refnet[plan.layer,plan.index])
        if not permanent and hard_key not in self.hard_memo:
            seam=shapely.union_all([part['near'],part['far']]);permanent=False
            for g in (part['B'],part['C']):
                if g.is_empty:continue
                for op,value in (('width',width),('space',space)):
                    if not enabled(self.cfg,op):continue
                    bad=rule_region(g,max(self.dbu,value-4*self.dbu),self.dbu,op)
                    if not bad.is_empty and bad.distance(seam)>max(width,space)*2:permanent=True
            self.hard_memo[hard_key]=permanent
        elif not permanent:
            permanent=self.hard_memo[hard_key]
        if any(score[:-1]) and style!='linear' and np.any(pose) and not permanent:
            for v in (-1,*range(1,len(VARIANTS)+1)):
                cancel_check();alternate,reason=warp(part,plan,center,pose,style,v)
                if reason:continue
                candidate_score=quality(alternate)
                if pad_first(candidate_score)<pad_first(best_score):best,best_score=alternate,candidate_score
                if not any(best_score[:-1]):break
        size=sum(int(shapely.get_num_coordinates(g))*24 for g in best.values())+512
        if size<=plan.memo_budget:
            plan.pose_memo[token]=((dict(best),None,best_score),None,size);plan.memo_bytes+=size
            while plan.memo_bytes>plan.memo_budget or len(plan.pose_memo)>128:
                _,old=plan.pose_memo.popitem(last=False);plan.memo_bytes-=old[2]
        return dict(best),None,best_score

    def check(self,replacements,states,progress=None):
        if not self.cfg.drc_checks:
            if progress:progress(100,'尺寸DRC未启用')
            return []
        geos=self.geometries(replacements);out=[];keys=list(geos)
        linked={(layer,i):row['motion_owner'] for layer,rows in (replacements or {}).items() for row in rows if 'motion_owner' in row for i in row['indices']}
        layers={key:tuple(sorted({r[0] for r in self.nets[key]})) for key in keys}
        planes=defaultdict(list)
        for n,key in enumerate(keys):
            cancel_check()
            if progress:progress(round(70*n/max(1,len(keys))),'检查重构线宽、线距与包围量')
            ports=[(ref,linked.get(ref,owner),required) for ref,owner,required in self.vias[key]] if linked else None
            for kind,g in self.local(key,geos[key],states,ports):
                out.append(dict(kind=kind,geometry=g,layers=layers[key],net=key))
            planes[key[0]].append(key)
        if enabled(self.cfg,'space'):
            for selected in planes.values():
                values=np.array([geos[k] for k in selected],object);tree=shapely.STRtree(values)
                # Query indexed, ordered batches to bound memory on dense planes.
                for start in range(0,len(values),128):
                    cancel_check()
                    x,y=tree.query(values[start:start+128],predicate='dwithin',distance=self.space)
                    x+=start;keep=y>x
                    for i,j in zip(x[keep],y[keep]):
                        a,b=selected[i],selected[j]
                        g=self.pair(values[i],values[j],self.separation(a,b))
                        if not g.is_empty:
                            out.append(dict(kind='异网短接 / 线距不足',geometry=g,layers=tuple(sorted(set(layers[a])|set(layers[b]))),net=(a,b)))
        if progress:progress(100,f'重构约束检查完成 · {len(out)} 组违规')
        return out

    def candidate_mass(self,plan,part,grid,style,limit=math.inf):
        """Probability-ranked local search, other nets at their nominal shapes.

        This is a bounded candidate heuristic, NOT the joint final yield. The
        final integrator checks actual independently reconstructed neighbours.
        """
        from .reconstruction_route import warp,part_key
        failure=0.;count=0;weights=grid.weights[plan.owner]
        for i in np.argsort(-weights):
            cancel_check()
            if weights[i]<=0:continue
            # Rank the baseline curve once per pose. Previously each candidate
            # recursively searched every alternate curve at every grid node,
            # then repeated that optimization for the actual preview frame.
            pose=grid.locals[plan.owner][i]
            regions,error=warp(part,plan,self.model.bound.centers[plan.owner],pose,style,0)
            score=(math.inf,math.inf) if error else self.quality(plan,regions,pose)
            if self.hard_memo.get((plan.key,plan.identity,part_key(part)),False):
                # A strict violation in rigid copper, far from every seam,
                # cannot be cured by any transition shape or sampled pose.
                return 1.,len(grid.locals[plan.owner])
            bad=bool(error) or any(score[:-1])
            if bad:failure+=float(weights[i]);count+=1
            if failure>limit+1e-15:break
        return float(failure),count
