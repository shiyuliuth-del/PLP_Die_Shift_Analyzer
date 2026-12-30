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
        self.face_owners=tuple(i for i,group in enumerate(self.blades) for _ in group)
        self.face_tree=shapely.STRtree([line for group in self.blades for line in group]) if self.face_owners else None

    def candidates(self, part, blades):
        nearby={int(i) for i in self.tree.query(part['A'],predicate='dwithin',distance=self.tol*.02)}
        if blades and self.face_tree is not None:
            # A cut may extend beyond its clipped ownership domain. Its
            # crossing is still a conflict even when the two areas are disjoint.
            _,matches=self.face_tree.query(blades,predicate='dwithin',distance=max(self.tol*.01,1e-8))
            nearby.update(self.face_owners[i] for i in matches)
        return sorted(nearby)

    def pair_conflicts(self, part, blades, i, aliases):
        other=self.zones[i]
        if aliases and same_zone(part,other,self.tol):return False
        if part['A'].intersection(other['A']).area>self.tol**2:return True
        return any(crossing or pin is not None for line in blades for peer in self.blades[i]
                   for crossing,pin in (blade_contact(line,peer,self.tol),))

    def conflicts(self, part, *, aliases=False):
        if self.tree is None or part['A'].is_empty:return False
        blades=faces(part)
        return any(self.pair_conflicts(part,blades,i,aliases) for i in self.candidates(part,blades))


def first_conflict(parts, tol, *, aliases=False):
    if len(parts)<2:return None
    index=LimitIndex(parts,tol)
    for i,(part,blades) in enumerate(zip(parts,index.blades)):
        for j in index.candidates(part,blades):
            if j>i and index.pair_conflicts(part,blades,j,aliases):return i,j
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


def _alternates(plan, part, peers, *, preserve_manual=False):
    """Keep the route traversal and try straighter or shorter physical cuts."""
    a,b=part['a'],part['b'];length=b-a
    near,far=part['near'],part['far']
    near_axis=_axis(near) if near.geom_type=='LineString' else None
    far_axis=_axis(far) if far.geom_type=='LineString' else None
    axes=[]
    if near_axis is not None:axes.append(near_axis)
    if far_axis is not None:axes.append(far_axis)
    axes.extend(_axis(line) for peer in peers for line in faces(peer))
    axes=list(dict.fromkeys(round(axis%math.pi,10) for axis in axes))
    if preserve_manual:
        # Preserve user's blade angles first and try minimal local trims before
        # larger adjustments, so manual boundaries only shift locally when needed.
        angle_pairs=[]
        if near_axis is not None or far_axis is not None:
            angle_pairs.append((near_axis if near_axis is not None else far_axis,
                                far_axis if far_axis is not None else near_axis))
        angle_pairs.append((None,None))
        for angle in axes:
            pair=(angle,angle)
            if pair not in angle_pairs:angle_pairs.append(pair)
        spans=((a,b),(a,b-length*.02),(a+length*.02,b),
               (a,b-length*.05),(a+length*.05,b),(a+length*.03,b-length*.03),
               (a,b-length*.10),(a+length*.10,b),
               (a,b-length*.15),(a+length*.15,b),(a+length*.12,b-length*.12),
               (a,b-length*.35),(a+length*.35,b),
               (a+length*.2,b-length*.35),(a+length*.35,b-length*.2),
               (a-length*.2,b-length*.2),(a+length*.2,b+length*.2))
    else:
        angle_pairs=[(None,None),*((angle,angle) for angle in axes)]
        spans=((a,b),(a,b-length*.15),(a+length*.15,b),
               (a+length*.12,b-length*.12),(a,b-length*.35),(a+length*.35,b),
               (a+length*.2,b-length*.35),(a+length*.35,b-length*.2),
               (a-length*.2,b-length*.2),(a+length*.2,b+length*.2))
    for lo,hi in spans:
        for ls,rs in angle_pairs:
            cancel_check()
            angles=(_relative(plan,lo,ls),_relative(plan,hi,rs)) if ls is not None else (0.,0.)
            section=plan.partition(lo,hi,angles,tight=True)
            if section is not None:yield section


def attached_faces(part,tolerance):
    """Reject a blade on the far side of a disconnected split component."""
    region=part['A']
    return not region.is_empty and all(region.dwithin(line,tolerance*4) for line in faces(part))


def resolve(r, entries):
    """Resolve intersections before graph splitting, never by clipping visible ink."""
    groups=defaultdict(list)
    for i,entry in enumerate(entries):
        if entry['plan'] is not None:groups[entry['layer'],entry['index']].append(i)
    output=list(entries)
    dropped=set()
    for indices in groups.values():
        if len(indices)<2:continue
        rows=[]
        for i in indices:
            part,manual=r.interval(output[i])
            if part is not None and not part.get('box_invalid'):
                explicit=manual or output[i].get('boxed',False) or output[i].get('serial_explicit',False)
                rows.append((i,dict(part,zone_owner=output[i]['owner']),explicit))
        detached={i for i,part,_ in rows if not attached_faces(part,r.tol)}
        if not detached and first_conflict([q[1] for q in rows],r.tol,aliases=True) is None:continue
        accepted=[];changed=False
        def _priority(v):
            idx,part,explicit=v
            exact_manual=bool(explicit and not part.get('box_refitted') and not part.get('box_shifted_along') and not part.get('box_expanded'))
            unshifted_manual=bool(explicit and not part.get('box_refitted') and not part.get('box_shifted_along'))
            return (not explicit,idx in detached,not exact_manual,not unshifted_manual,
                    bool(part.get('box_refitted')),-part['A'].area,key(output[idx]['plan']))
        for i,part,explicit in sorted(rows,key=_priority):
            cancel_check()
            index=LimitIndex([q[1] for q in accepted],r.tol)
            if i not in detached and not index.conflicts(part,aliases=True):
                accepted.append((i,part,explicit));continue
            entry=output[i];plan=entry['plan']
            replacement=None;redundant=False
            # Separate branch records on the same motion path may use one
            # common real pair of boundaries; the graph emits only one handle.
            for other,shared,peer_explicit in accepted:
                peer=output[other]
                if peer['owner']!=entry['owner']:continue
                overlap_area=shared['A'].intersection(part['A']).area if shared['A'].intersects(part['A']) else 0.
                same_explicit_cut=bool(
                    explicit and peer_explicit and entry.get('graph_branch')
                    and overlap_area>max(r.tol**2,.5*min(shared['A'].area,part['A'].area))
                    and (bool(set(entry.get('box_groups',()))&set(peer.get('box_groups',())))
                         or overlap_area>.9*max(shared['A'].area,part['A'].area))
                )
                if not same_explicit_cut and (not entry.get('graph_branch') or explicit):continue
                if overlap_area<=0.:continue
                candidate=_fit_shared(plan,shared)
                if candidate is not None:candidate=dict(candidate,zone_owner=entry['owner'])
                if candidate is not None and same_zone(shared,candidate,r.tol) and not index.conflicts(candidate,aliases=True):
                    replacement=shared.copy()
                    replacement.update(a=candidate['a'],b=candidate['b'],angles=candidate['angles'])
                    break
                if same_explicit_cut and plan.route.intersection(shared['A']).length>r.tol:
                    redundant=True;break
            if replacement is None and not redundant and not explicit:
                # If an accepted manual zone already cuts this automatic route,
                # drop the redundant automatic row rather than spawning a shifted
                # automatic zone beside the user's manual cut.
                for other,shared,peer_explicit in accepted:
                    peer=output[other]
                    if peer_explicit and peer['owner']==entry['owner'] and plan.route.intersection(shared['A']).length>r.tol:
                        redundant=True;break
            if redundant:
                dropped.add(i);changed=True;continue
            if replacement is None:
                replacements=(dict(candidate,zone_owner=entry['owner'])
                              for candidate in _alternates(plan,part,[q[1] for q in accepted],preserve_manual=explicit))
                replacement=next((candidate for candidate in replacements
                                  if attached_faces(candidate,r.tol) and not index.conflicts(candidate,aliases=True)),None)
            if replacement is None:
                output[i]=dict(entry,plan=None,orphan=False,warning='动区与相邻边界相交，未找到独立截面；保留原铜以供核验')
            else:
                replacement=dict(replacement,guard_aligned=True,
                                 manual_angles=tuple(abs(angle)>1.e-8 for angle in replacement['angles']))
                output[i]=dict(entry,merged_part=replacement,serial_explicit=explicit,independent_cut=True)
                accepted.append((i,replacement,explicit))
            changed=True
        if changed:
            for i in indices:
                if i not in dropped and output[i]['plan'] is not None:
                    output[i]=dict(output[i],graph_branch=True,independent_cut=True)
    return [row for i,row in enumerate(output) if i not in dropped] if dropped else output
