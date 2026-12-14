"""Bounded parallel, read-only connectivity checks on private GEOS values."""
from collections import defaultdict
import numpy as np
import shapely
from .resources import parallel_map,resource_profile,serial_active


BRANCH_CONTACT='同网不同支路在型变后产生非名义接触'


def branch_cells(rows):
    """Return the nominal and posed copper before the net is unioned."""
    cells=[]
    for i,row in enumerate(rows):
        a=row['nominal_regions']['A'];b=row['regions']['A']
        if not a.is_empty and not b.is_empty:cells.append((i,a,b))
        cells.extend((None,a,b) for a,b in row.get('branch_rigid',()) if not a.is_empty and not b.is_empty)
    return cells


def _incident_fold(joins, left, right, contact, tol):
    """Allow a local fold only for the two original neighbours of one strip."""
    i,a,_=left
    j,b,_=right
    for index,near,far,patch in joins:
        if (i is not None and i!=index) or (j is not None and j!=index):continue
        if not patch.covers(contact):continue
        for first,last in ((near,far),(far,near)):
            if i is None and a.boundary.intersection(first.buffer(tol*2)).length<=tol*8:continue
            if j is None and b.boundary.intersection(last.buffer(tol*2)).length<=tol*8:continue
            return True
    return False


def branch_contacts(cells,tol,joins=()):
    """Detect new joins between physical pieces of a single nominal conductor."""
    if len(cells)<2:return []
    posed=[shapely.set_precision(b,tol) for _,_,b in cells]
    left,right=shapely.STRtree(posed).query(posed,predicate='intersects')
    found=[]
    for i,j in zip(left,right):
        if i>=j:continue
        owner_a,a,_=cells[i];owner_b,b,_=cells[j]
        if a is b or a.equals(b):continue
        contact=posed[i].intersection(posed[j])
        if a.distance(b)<=tol*4:
            # The existing junction belongs to both pieces. Its grid-wide
            # seam is permitted, but an overlap away from it is a fold.
            seam=a.boundary.intersection(b.boundary.buffer(tol*4)).length
            if contact.area<=a.intersection(b).area+tol*8*max(seam,tol):continue
        if joins and _incident_fold(joins,cells[i],cells[j],contact,tol):continue
        found.append((owner_a,owner_b,contact))
    return found


def preserves_branch_contacts(candidate,baseline,cells,tol):
    """A subsequent copper repair may not bridge nonincident branch cells."""
    if len(cells)<2:return True
    from .reconstruction_route import parts
    added=parts(candidate.difference(baseline.buffer(tol*2)))
    for g in added:
        touches=[nominal for _,nominal,posed in cells if g.dwithin(posed,tol*4)]
        for i,a in enumerate(touches):
            if any(a.distance(b)>tol*4 for b in touches[i+1:]):return False
    return True


def same_connections(source,copper,nominal_ports,ports,tol):
    """Keep terminal groups and hole count on each original copper island."""
    from .topology_routing import covers_ports
    from .reconstruction_route import parts
    before=parts(source);after=parts(copper)
    if len(before)!=len(after) or not covers_ports(copper,ports,tol):return False
    if len(before)==1:return len(before[0].interiors)==len(after[0].interiors)
    def groups(polygons,terminals):
        return sorted((len(g.interiors),tuple(i for i,p in enumerate(terminals) if g.intersection(p).area>tol*tol)) for g in polygons)
    return groups(before,nominal_ports)==groups(after,ports)

def inspect_many(r,objects,original,ports,manual_masks,manual_before,terminal_sources):
    rows=[];found={}
    keepout_geom=r.rules.keepout
    keepout=keepout_geom.wkb
    refs=list(objects)
    orig_wkb=getattr(r,'_original_wkb_cache',None)
    if orig_wkb is None:
        orig_wkb={ref:g.wkb for ref,g in original.items()}
        r._original_wkb_cache=orig_wkb
    nom_wkb=getattr(r,'_nominal_ports_wkb_cache',None)
    if nom_wkb is None:
        nom_wkb={ref:(tuple(p.wkb for _,_,p in terminal_sources[ref]) if original[ref].geom_type!='Polygon' else ()) for ref in original}
        r._nominal_ports_wkb_cache=nom_wkb
    current=shapely.to_wkb(list(objects.values()))
    terminals=shapely.to_wkb([geom for ref in refs for geom in ports[ref]])
    start=0
    for i,ref in enumerate(refs):
        end=start+len(ports[ref])
        key=('electrical-check-v54',current[i],orig_wkb[ref],tuple(terminals[start:end]),nom_wkb[ref],
             keepout,r.tol,manual_masks[ref].wkb if ref in manual_masks else None,
             manual_before[ref].wkb if ref in manual_before else None)
        start=end
        cached=r.geometry_pool.get(key)
        if cached is not None:found[ref]=cached
        else:rows.append((ref,key))
    if not rows:return found
    profile=resource_profile() if len(rows)>=12 and not serial_active() else None
    if profile is None or profile['workers']<=1:
        for ref,key in rows:
            copper=objects[ref];initial=original[ref];tol=r.tol
            nom_ports=[p for _,_,p in terminal_sources[ref]] if initial.geom_type!='Polygon' else ()
            valid=copper.is_valid and same_connections(initial,copper,nom_ports,ports[ref],tol)
            if valid and ref in manual_masks:
                valid=copper.symmetric_difference(manual_before[ref]).difference(manual_masks[ref].buffer(tol*2)).area<=tol*tol
            intrusion=not keepout_geom.is_empty and shapely.relate_pattern(copper,keepout_geom,'T********')
            value=(bool(valid),bool(intrusion))
            size=sum(len(v) for v in key if isinstance(v,bytes))+sum(map(len,key[3]))+sum(map(len,key[4]))+384
            r.geometry_pool.put(key,value,size=size);found[ref]=value
        return found
    def one(row):
        ref,key=row;_,blob,source,terminal_blobs,nominal,obstacle,tol,mask,before=key
        # No prepared object or STRtree escapes its lane.
        copper=shapely.from_wkb(blob);initial=shapely.from_wkb(source)
        valid=copper.is_valid and same_connections(initial,copper,shapely.from_wkb(nominal),shapely.from_wkb(terminal_blobs),tol)
        if valid and mask is not None:valid=copper.symmetric_difference(shapely.from_wkb(before)).difference(shapely.from_wkb(mask).buffer(tol*2)).area<=tol*tol
        forbidden=shapely.from_wkb(obstacle)
        intrusion=not forbidden.is_empty and shapely.relate_pattern(copper,forbidden,'T********')
        return ref,key,(bool(valid),bool(intrusion))
    for ref,key,value in parallel_map(one,rows,profile):
        size=sum(len(v) for v in key if isinstance(v,bytes))+sum(map(len,key[3]))+sum(map(len,key[4]))+384
        r.geometry_pool.put(key,value,size=size);found[ref]=value
    return found

def foreign_pairs(objects,nets):
    refs=list(objects)
    planes=defaultdict(list)
    for i,ref in enumerate(refs):
        planes[nets[ref][0]].append(i)
    result=[]
    for rows in planes.values():
        if len(rows)<2:continue
        geos=[objects[refs[i]] for i in rows]
        a,b=shapely.STRtree(geos).query(geos,predicate='intersects')
        netids=np.asarray([nets[refs[i]][1] for i in rows])
        take=(b>a)&(netids[a]!=netids[b])
        result.extend((rows[i],rows[j]) for i,j in zip(a[take],b[take]))
    # Retain the original resolution order before applying any repair.
    return [(refs[i],refs[j]) for i,j in sorted(result)]
