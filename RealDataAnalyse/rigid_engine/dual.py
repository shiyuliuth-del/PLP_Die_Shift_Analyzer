"""Nominal via ownership, posed enclosure checks and bounded grid search."""
from dataclasses import dataclass, field, replace
import math

import numpy as np
import shapely

from .core import Pose, center, move, overlap, clearance_pass


@dataclass
class DualConfig:
    pkg_layer: tuple
    die_layer: tuple
    main_index: int
    sub_index: int | None
    v0_layer: tuple
    rdl_layers: dict
    via_layers: dict
    main_pose: Pose
    sub_pose: Pose
    bodies: dict
    main_priority: float = 2.
    edge_min: float = 30.
    minima: dict = field(default_factory=dict)


@dataclass
class Analysis:
    rows: list
    edges: list

    @property
    def feasible(self):
        return all(row['ok'] for row in self.rows) and all(edge['ok'] for edge in self.edges)


def origins(doc,cfg):
    dies=doc.dies(cfg.die_layer)
    result={'board':center(doc.frame(cfg.pkg_layer)),'DIE1':center(dies[cfg.main_index])}
    if cfg.sub_index is not None:
        result['DIE2']=center(dies[cfg.sub_index])
    return result


def body_pose(cfg,name):
    if name=='DIE1':return cfg.main_pose
    if name=='DIE2':return cfg.sub_pose
    if name=='UBM':return Pose()
    return cfg.bodies[name]


def prepare(doc,cfg):
    """Bind vias once to the merged nominal island on the corresponding side."""
    specs=[]
    trees={}
    def add(name,via_body,key,metal,items):
        metal_key=cfg.rdl_layers[metal]
        if metal_key not in doc.layers or not items:
            raise ValueError(f'{name} 缺少金属或过孔图形')
        if metal not in trees:
            copper=shapely.union_all(doc.layers[metal_key])
            trees[metal]=shapely.STRtree(shapely.get_parts(copper))
        tree=trees[metal]
        assigned=[]
        for index,via in items:
            matches=tree.query(via,predicate='intersects')
            if len(matches)!=1:
                raise ValueError(f'{name} 第 {index+1} 个孔无法唯一匹配名义铜')
            owner=int(matches[0])
            assigned.append((index,via,owner,tree.geometries[owner]))
        specs.append(dict(name=name,via_body=via_body,metal=metal,via_key=key,
                          metal_key=metal_key,items=assigned,minimum=cfg.minima.get(name,15.)))
    dies=doc.dies(cfg.die_layer)
    groups=[[] for _ in dies]
    for index,via in enumerate(doc.layers[cfg.v0_layer]):
        owners=[i for i,die in enumerate(dies) if die.covers(via)]
        if len(owners)!=1:raise ValueError(f'V0 第 {index+1} 个孔无法唯一归属 DIE')
        groups[owners[0]].append((index,via))
    add('主DIE_V0:1_up','DIE1',cfg.v0_layer,'RDL1',groups[cfg.main_index])
    if cfg.sub_index is not None:
        add('副DIE_V0:1_up','DIE2',cfg.v0_layer,'RDL1',groups[cfg.sub_index])
    for i in range(1,len(cfg.via_layers)+1):
        name=f'V{i}:{i+1}'
        key=cfg.via_layers[name]
        items=list(enumerate(doc.layers.get(key,())))
        add(name+'_down',name,key,f'RDL{i}',items)
        upper=f'RDL{i+1}' if i<len(cfg.via_layers) else 'UBM'
        if upper in cfg.rdl_layers:add(name+'_up',name,key,upper,items)
    return specs


def analyze_dual(doc,cfg,specs=None):
    pivots=origins(doc,cfg)
    board=doc.frame(cfg.pkg_layer)
    rows=[];edges=[];placed={}
    def pose(shape,name):
        return move(shape,body_pose(cfg,name),pivots.get(name,pivots['board']))
    for spec in specs if specs is not None else prepare(doc,cfg):
        name=spec['name']
        minimum=cfg.minima.get(name,spec['minimum'])
        for index,via,owner,metal in spec['items']:
            key=spec['metal'],owner
            if key not in placed:placed[key]=pose(metal,spec['metal'])
            hole=pose(via,spec['via_body'])
            actual,inside=overlap(hole,placed[key])
            x,y=center(hole)
            rows.append(dict(port=name,via_index=index,via_key=spec['via_key'],metal_key=spec['metal_key'],
                             owner=owner,x=x,y=y,minimum=minimum,actual=actual,signed=actual,
                             inside=inside,ok=inside and clearance_pass(actual,minimum)))
    for name,key in cfg.rdl_layers.items():
        if name=='UBM':continue
        gap,inside=overlap(pose(_metal(doc,key),name),board)
        edges.append(dict(body=name,layer=key,gap=gap,inside=inside,ok=inside and clearance_pass(gap,cfg.edge_min)))
    return Analysis(rows,edges)


def _metal(doc,key):
    if not hasattr(doc,'_metals'):doc._metals={}
    if key not in doc._metals:doc._metals[key]=shapely.union_all(doc.layers[key])
    return doc._metals[key]


def fast_analysis(doc,cfg,specs):
    pivots=origins(doc,cfg)
    rows=[];edges=[]
    for spec in specs:
        name=spec['name']
        minimum=cfg.minima.get(name,spec['minimum'])
        vias,metals=spec.get('geometry',(None,None))
        if vias is None:
            vias=np.asarray([q[1] for q in spec['items']],dtype=object)
            metals=np.asarray([q[3] for q in spec['items']],dtype=object)
            spec['geometry']=vias,metals
        body=spec['via_body']
        holes=move(vias,body_pose(cfg,body),pivots.get(body,pivots['board']))
        copper=move(metals,body_pose(cfg,spec['metal']),pivots['board'])
        inside=shapely.covers(copper,holes)
        gaps=shapely.distance(shapely.boundary(copper),holes)
        for i in np.flatnonzero(~inside):
            gaps[i]=overlap(holes[i],copper[i])[0]
        for value,contained in zip(gaps,inside):
            rows.append(dict(port=name,minimum=minimum,actual=float(value),signed=float(value),
                             ok=bool(contained and clearance_pass(value,minimum))))
    board=doc.frame(cfg.pkg_layer)
    for name,key in cfg.rdl_layers.items():
        if name=='UBM':continue
        shape=move(_metal(doc,key),body_pose(cfg,name),pivots['board'])
        gap,inside=overlap(shape,board)
        edges.append(dict(body=name,layer=key,gap=gap,inside=inside,ok=inside and clearance_pass(gap,cfg.edge_min)))
    return Analysis(rows,edges)


def solve_dual(doc,cfg,prepared=None,cancel_check=lambda:None):
    """Coarse-to-fine coordinate descent, quantized to the 0.05 manufacturing grid."""
    specs=prepared if prepared is not None else prepare(doc,cfg)
    def vector(p):return np.array([p.dx,p.dy,p.angle])
    bounds=np.floor(np.maximum(abs(vector(cfg.main_pose)),abs(vector(cfg.sub_pose)))*20+1e-8)
    def snapped(x):
        return Pose(*map(float,np.clip(np.rint(x*20),-bounds,bounds)/20))
    base={k:p if p.disabled else snapped(vector(p)) for k,p in cfg.bodies.items()}
    names=[k for k,p in base.items() if not p.disabled]
    best=base
    best_score=math.inf
    seen=set()
    def consider(candidate):
        nonlocal best,best_score
        token=tuple(candidate[k] for k in names)
        if token in seen:return False
        seen.add(token)
        cancel_check()
        result=fast_analysis(doc,replace(cfg,bodies=candidate),specs)
        if result.feasible:
            best=candidate
            return True
        score=sum((cfg.main_priority if row['port'].startswith('主DIE') else 1.)*
                  max(.01,row['minimum']-row['actual'])**2 for row in result.rows if not row['ok'])
        score+=sum(max(.01,cfg.edge_min-edge['gap'])**2 for edge in result.edges if not edge['ok'])
        if score<best_score:best_score=score;best=candidate
        return False
    if consider(base) or not names:return {'poses':best}
    mean=(cfg.main_priority*vector(cfg.main_pose)+vector(cfg.sub_pose))/(cfg.main_priority+1) if cfg.sub_index is not None else vector(cfg.main_pose)
    for delta in (mean,vector(cfg.main_pose),vector(cfg.sub_pose),np.zeros(3)):
        if consider(dict(base,**{k:snapped(delta) for k in names})):return {'poses':best}
    steps=np.maximum(1,np.ceil(bounds/2))
    for _ in range(32):
        changed=False
        for name in names:
            for axis in np.flatnonzero(bounds):
                previous=best
                for sign in (-1,1):
                    trial=vector(previous[name]);trial[axis]+=sign*steps[axis]/20
                    if consider(dict(previous,**{name:snapped(trial)})):return {'poses':best}
                changed|=previous is not best
        if not changed and max(steps)==1:break
        steps=np.maximum(1,np.floor(steps/2))
    return {'poses':best}
