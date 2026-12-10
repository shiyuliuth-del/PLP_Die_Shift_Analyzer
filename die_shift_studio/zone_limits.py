"""Disjoint physical transition domains and common boundary limits."""
from collections import defaultdict
import math

import numpy as np
import shapely

from .reconstruction_edits import key
from .reconstruction_route import blade_contact
from .resources import cancel_check


def faces(part):
    return tuple(line for name in ('near', 'far') for line in shapely.get_parts(part[name])
                 if line.geom_type == 'LineString' and not line.is_empty)


def same_zone(first, second, tol):
    if first.get('zone_owner')!=second.get('zone_owner'):return False
    a, b = first['A'], second['A']
    if abs(a.area-b.area)>max(tol**2,min(a.length,b.length)*tol*.05):return False
    if a.bounds != b.bounds and max(abs(x-y) for x,y in zip(a.bounds,b.bounds))>tol:return False
    left,right=faces(first),faces(second)
    if len(left)!=len(right) or not all(any(line.hausdorff_distance(other)<=tol*.05 for other in right) for line in left):
        return False
    return a.symmetric_difference(b).area<=max(tol**2,min(a.length,b.length)*tol*.05)


class LimitIndex:
    def __init__(self, zones, tolerance):
        self.zones=tuple(zones);self.tol=tolerance
        self.tree=shapely.STRtree([part['A'] for part in self.zones]) if self.zones else None
        self.blades=tuple(map(faces,self.zones))

    def conflicts(self, part, *, aliases=False):
        if self.tree is None or part['A'].is_empty:return False
        blades=None
        for i in self.tree.query(part['A'],predicate='dwithin',distance=self.tol*.02):
            other=self.zones[int(i)]
            if aliases and same_zone(part,other,self.tol):continue
            if part['A'].intersection(other['A']).area>self.tol**2:return True
            if blades is None:blades=faces(part)
            for line in blades:
                for peer in self.blades[int(i)]:
                    crossing,pin=blade_contact(line,peer,self.tol)
                    if crossing or pin is not None:return True
        return False


def first_conflict(parts, tol, *, aliases=False):
    if len(parts)<2:return None
    shapes=[p['A'] for p in parts]
    index=LimitIndex(parts,tol)
    left,right=index.tree.query(shapes,predicate='dwithin',distance=tol*.02)
    for i,j in zip(left,right):
        if i>=j or (aliases and same_zone(parts[i],parts[j],tol)):continue
        if shapes[i].intersection(shapes[j]).area>tol**2:return int(i),int(j)
        for a in index.blades[i]:
            for b in index.blades[j]:
                crossing,pin=blade_contact(a,b,tol)
                if crossing or pin is not None:return int(i),int(j)
    return None


def _axis(face):
    xy=np.asarray(face.coords);v=xy[-1]-xy[0]
    return math.atan2(v[1],v[0])


def _relative(plan, station, axis):
    tangent=plan.tangent(station)
    return (axis-math.atan2(tangent[1],tangent[0]))%math.pi-math.pi/2


def _fit_shared(plan, part):
    """Find the two stations of an already selected physical transition."""
    values=[]
    route,offset=plan.extended_route()
    for name in ('near','far'):
        face=part[name]
        if face.geom_type!='LineString':return None
        hits=shapely.get_coordinates(route.intersection(face))
        if len(hits)!=1:return None
        values.append((float(route.project(shapely.Point(hits[0])))+offset,_axis(face)))
    values.sort()
    (a,c),(b,d)=values
    if b-a<=plan.tolerance*16:return None
    return plan.partition(a,b,(_relative(plan,a,c),_relative(plan,b,d)),tight=True)


def _alternates(plan, part, peers):
    """Keep the route traversal and try straighter or shorter physical cuts."""
    a,b=part['a'],part['b'];length=b-a
    near,far=part['near'],part['far']
    axes=[]
    if near.geom_type=='LineString':axes.append(_axis(near))
    if far.geom_type=='LineString':axes.append(_axis(far))
    axes.extend(_axis(line) for peer in peers for line in faces(peer))
    for lo,hi in ((a,b),(a,b-length*.15),(a+length*.15,b),
                  (a+length*.12,b-length*.12),(a,b-length*.35),(a+length*.35,b),
                  (a+length*.2,b-length*.35),(a+length*.35,b-length*.2)):
        for ls,rs in [(None,None),*((angle,angle) for angle in axes)]:
            cancel_check()
            angles=(_relative(plan,lo,ls),_relative(plan,hi,rs)) if ls is not None else (0.,0.)
            section=plan.partition(lo,hi,angles,tight=True)
            if section is not None:yield section


def resolve(r, entries):
    """Resolve intersections before graph splitting, never by clipping visible ink."""
    groups=defaultdict(list)
    for i,entry in enumerate(entries):
        if entry['plan'] is not None:groups[entry['layer'],entry['index']].append(i)
    output=list(entries)
    for indices in groups.values():
        if len(indices)<2:continue
        rows=[]
        for i in indices:
            part,manual=r.interval(output[i])
            if part is not None and not part.get('box_invalid'):
                explicit=manual or output[i].get('boxed',False) or output[i].get('serial_explicit',False)
                rows.append((i,dict(part,zone_owner=output[i]['owner']),explicit))
        if first_conflict([q[1] for q in rows],r.tol,aliases=True) is None:continue
        accepted=[];changed=False
        for i,part,explicit in sorted(rows,key=lambda v:(not v[2],-v[1]['A'].area,key(output[v[0]]['plan']))):
            cancel_check()
            index=LimitIndex([q[1] for q in accepted],r.tol)
            if not index.conflicts(part,aliases=True):
                accepted.append((i,part));continue
            entry=output[i];plan=entry['plan']
            replacement=None
            # Separate branch records on the same motion path may use one
            # common real pair of boundaries; the graph emits only one handle.
            for other,shared in accepted:
                peer=output[other]
                if peer['owner']!=entry['owner'] or not entry.get('graph_branch') or explicit:continue
                if not shared['A'].intersects(part['A']):continue
                candidate=_fit_shared(plan,shared)
                if candidate is not None:candidate=dict(candidate,zone_owner=entry['owner'])
                if candidate is not None and same_zone(shared,candidate,r.tol) and not index.conflicts(candidate,aliases=True):
                    replacement=shared.copy()
                    replacement.update(a=candidate['a'],b=candidate['b'],angles=candidate['angles'])
                    break
            if replacement is None:
                replacements=(dict(candidate,zone_owner=entry['owner']) for candidate in _alternates(plan,part,[q[1] for q in accepted]))
                replacement=next((candidate for candidate in replacements
                                  if not index.conflicts(candidate,aliases=True)),None)
            if replacement is None:
                output[i]=dict(entry,plan=None,orphan=False,warning='动区与相邻边界相交，未找到独立截面；保留原铜以供核验')
            else:
                replacement=dict(replacement,guard_aligned=True,
                                 manual_angles=tuple(abs(angle)>1.e-8 for angle in replacement['angles']))
                output[i]=dict(entry,merged_part=replacement,serial_explicit=explicit)
                accepted.append((i,replacement))
            changed=True
        if changed:
            for i in indices:
                if output[i]['plan'] is not None:output[i]=dict(output[i],graph_branch=True)
    return output
