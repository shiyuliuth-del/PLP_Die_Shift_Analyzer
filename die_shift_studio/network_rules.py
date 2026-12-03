"""Stable identities and manufacturing rules for nominal connected copper."""
import hashlib
import math
from collections import defaultdict
from functools import cached_property
from dataclasses import replace


FIELDS = ('line_width_um', 'line_space_um', 'wafer_line_width_um', 'wafer_line_space_um',
          'annulus_um', 'moving_annulus_um')


def validate(enabled, overrides):
    if type(enabled) is not bool or not isinstance(overrides, dict):
        raise ValueError('逐网络设置格式无效')
    for key, values in overrides.items():
        if not isinstance(key, str) or len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
            raise ValueError('网络标识无效')
        if not isinstance(values, dict) or set(values)-set(FIELDS):
            raise ValueError('仅线宽、线距和包围量支持逐网络设置')
        for field, value in values.items():
            minimum = 0. if field.endswith('annulus_um') else .01
            if type(value) not in (int, float) or not math.isfinite(value) or not minimum <= value <= 10000:
                raise ValueError(f'逐网络参数 {field} 超出范围')


class Catalogue:
    def __init__(self, connections):
        from .stack import UnionFind
        union = UnionFind(len(connections.nodes))
        for members in connections.components.values():
            for member in members[1:]:
                union.union(members[0], member)
        for link in connections.links:
            union.union(connections.ids[link['upper'],link['upper_index']],
                        connections.ids[link['lower'],link['lower_index']])
        for ref,i in connections.ids.items():
            if connections.roles.get(ref[0])=='运动过孔':
                for target in connections.fixed_interfaces(*ref):
                    union.union(i,connections.ids[target])
        groups = defaultdict(list)
        for i,(layer,index,_) in enumerate(connections.nodes):
            groups[union.find(i)].append((layer,index))
        self.groups = {min(connections.ids[ref] for ref in refs): tuple(sorted(refs)) for refs in groups.values()}
        self.by_ref = {ref:net for net,refs in self.groups.items() for ref in refs}
        self.connections = connections

    @cached_property
    def keys(self):
        keys = {}
        for net,refs in self.groups.items():
            # Stable across layer row ordering, project reopen and unrelated edits.
            members = sorted((layer, self.connections.geometry[layer][index].normalize().wkb)
                             for layer,index in refs)
            digest = hashlib.sha256()
            for layer,wkb in members:
                digest.update(layer.encode('ascii') + b'\0')
                digest.update(len(wkb).to_bytes(8,'big'))
                digest.update(wkb)
            keys[net] = digest.hexdigest()
        return keys


    @cached_property
    def names(self):
        order=sorted(self.groups,key=lambda net:self.groups[net][0])
        labels=self.label_names
        reserved={name.casefold() for name in labels.values()}
        result={}
        number=1
        for net in order:
            name=labels.get(net)
            if name is None:
                while f'net-{number:04d}' in reserved:number+=1
                name=f'NET-{number:04d}';number+=1
            result[self.keys[net]]=name
        return result

    @cached_property
    def label_names(self):
        import shapely
        from .layer_roles import NETWORK_INFO
        con=self.connections
        labels=[(layer,row) for layer,rows in getattr(con.data,'labels',{}).items()
                if con.roles.get(layer)==NETWORK_INFO for row in rows if row[0].strip()]
        if not labels or not con.nodes:return {}
        tree=shapely.STRtree([q[2] for q in con.nodes])
        candidates=defaultdict(set);ambiguous=0
        for layer,(text,x,y,*_) in labels:
            indices=tree.query(shapely.Point(x,y),predicate='intersects')
            plane=layer.split('/')[0]
            same=[i for i in indices if con.nodes[i][0].split('/')[0]==plane]
            nets={self.by_ref[con.nodes[i][:2]] for i in (same if same else indices)}
            if len(nets)==1:
                candidates[nets.pop()].add(text.strip())
            elif nets:ambiguous+=1
        self.label_warnings=(ambiguous,sum(len(names)>1 for names in candidates.values()))
        return {net:next(iter(names)) for net,names in candidates.items() if len(names)==1}

    def snapshot(self):
        """JSON-safe memberships for saved assessments, including singleton nets."""
        return [{'id':self.keys[net],'name':self.names[self.keys[net]],'members':self.groups[net]}
                for net in self.groups]


def rule_id(model, net):
    catalogue = getattr(model,'network_catalogue',None)
    return catalogue.keys.get(net) if catalogue is not None else None


def value(p, field, key=None):
    if key is not None and p.network_rules_enabled:
        return p.network_rules.get(key, {}).get(field, getattr(p,field))
    return getattr(p,field)


def resolved(p, key):
    values = p.network_rules.get(key) if p.network_rules_enabled and key is not None else None
    return replace(p, network_rules_enabled=False, network_rules={}, **values) if values else p


def maximum(p, field):
    base = getattr(p,field)
    if not p.network_rules_enabled:
        return base
    return max((base, *(row.get(field,base) for row in p.network_rules.values())))


def for_net(model,p,net):
    return resolved(p,rule_id(model,net)) if p.network_rules_enabled and p.network_rules else p


class InterfaceRules:
    """Use the stricter spacing of both copper networks at an interface."""
    def __init__(self, model, params, record):
        key=rule_id(model,record['net']) if params.network_rules_enabled and params.network_rules else None
        self.annulus=value(params,'annulus_um',key)
        self.space=value(params,'line_space_um',key)
        self.model,self.params=model,params
        self.maximum = self.annulus + maximum(params,'line_space_um')

    def spacing(self, node):
        p=self.params
        key=rule_id(self.model,node['net']) if p.network_rules_enabled and p.network_rules else None
        return max(self.space,value(p,'line_space_um',key))

    def radius(self, node):
        return self.annulus+self.spacing(node)


def foreign_groups(model,record,params,ids,geometries=None):
    """Group target indices by equal interface thresholds for spatial queries."""
    import numpy as np
    ids=np.asarray(ids,dtype=int)
    if geometries is None:geometries=model.node_geometry[ids]
    rules=InterfaceRules(model,params,record)
    groups=defaultdict(list)
    for i,j in enumerate(ids):groups[rules.radius(model.nodes[j])].append(i)
    return [(radius,ids[subset],geometries[subset]) for radius,subset in groups.items()]
