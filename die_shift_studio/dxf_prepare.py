"""Flattened top-cell export copy, per-layer union and optional CAD representation."""
import shapely

def prepare(snapshot,options,progress,stats=None):
    layers=[];source_count=0;merged_count=0;straightened=0
    from .dxf_circles import arc_loops
    from .dxf_straighten import node_count,straighten_polygon
    tolerance=float(getattr(options,'straighten_tolerance_deg',0.) or 0.)
    straighten=bool(getattr(options,'straighten_vertices',False)) and tolerance>0.
    keys=sorted(snapshot.layers,key=lambda key:tuple(map(int,key.split('/'))))
    for j,key in enumerate(keys):
        polygons=[]
        for raw in snapshot.layers[key]:
            geometry=shapely.from_wkb(raw)
            if not geometry.is_valid:raise ValueError(f'图层 {key} 含无效输出几何')
            for polygon in shapely.get_parts(geometry):
                if polygon.is_empty:continue
                if polygon.geom_type!='Polygon':raise ValueError(f'图层 {key} 含非面输出几何')
                polygons.append(polygon)
        source_count+=len(polygons)
        if options.merge_layers and len(polygons)>1:
            # Bound the temporary native union size; all work is on copies.
            chunks=[]
            for start in range(0,len(polygons),256):
                chunks.append(shapely.union_all(polygons[start:start+256]))
                if progress:progress(round(12*(j+min(1,(start+256)/len(polygons)))/max(1,len(keys))),f'Merge 图层 {key}')
            polygons=list(shapely.get_parts(shapely.union_all(chunks)))
        merged_count+=len(polygons)
        name='L'+key.replace('/','_D')
        for polygon in polygons:
            if options.scale!=1:
                polygon=shapely.transform(polygon,lambda xy:xy*options.scale)
            if straighten:
                preserved=()
                if options.circle_arcs:
                    rings=[shapely.get_coordinates(r)[:-1] for r in (polygon.exterior,*polygon.interiors)]
                    preserved=tuple(i for i,arc in enumerate(arc_loops(polygon,rings)) if arc is not None)
                before=node_count(polygon);polygon=straighten_polygon(polygon,tolerance,preserve_rings=preserved)
                straightened+=max(0,before-node_count(polygon))
            if options.separate_holes:
                layers.append((name,shapely.Polygon(polygon.exterior)))
                layers.extend((name+'_holes',shapely.Polygon(ring)) for ring in polygon.interiors)
            else:layers.append((name,polygon))
        if progress:progress(round(12*(j+1)/max(1,len(keys))),f'准备展开图层 {key}')
    if stats is not None:stats['straightened']=straightened
    return layers,source_count,merged_count
