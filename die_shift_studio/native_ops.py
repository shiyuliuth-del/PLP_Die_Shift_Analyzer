"""Pure stdlib + KLayout operations, shared by in-process and desktop backends.

This module also runs inside KLayout's embedded Python, without NumPy/Shapely.
Coordinates are integer DBU. No design file or payload is executed as code.
"""
from collections import OrderedDict
import json
import math

_REGIONS=OrderedDict()
_REGION_POINTS=0
_REGION_POINT_LIMIT=500_000


def _edge_pair_dist_dbu(x, y):
    """Exact unsigned Euclidean distance between two KLayout edges in integer DBU."""
    if not x.is_degenerate() and not y.is_degenerate() and x.intersects(y):
        return 0.0
    def pt_seg(px, py, ax, ay, bx, by):
        dx, dy = bx - ax, by - ay
        dd = dx * dx + dy * dy
        if dd == 0:
            return math.hypot(px - ax, py - ay)
        t = ((px - ax) * dx + (py - ay) * dy) / dd
        if t < 0.0:
            t = 0.0
        elif t > 1.0:
            t = 1.0
        return math.hypot(px - (ax + t * dx), py - (ay + t * dy))
    return min(
        pt_seg(x.p1.x, x.p1.y, y.p1.x, y.p1.y, y.p2.x, y.p2.y),
        pt_seg(x.p2.x, x.p2.y, y.p1.x, y.p1.y, y.p2.x, y.p2.y),
        pt_seg(y.p1.x, y.p1.y, x.p1.x, x.p1.y, x.p2.x, x.p2.y),
        pt_seg(y.p2.x, y.p2.y, x.p1.x, x.p1.y, x.p2.x, x.p2.y),
    )

def clear_regions():
    global _REGION_POINTS
    _REGIONS.clear();_REGION_POINTS=0

def region(kdb,polygons,identity=None,*,cached=True,readonly=False):
    global _REGION_POINTS
    if not cached:
        key=None
    else:
        key=identity or json.dumps(polygons,separators=(',',':'))
    if key in _REGIONS:
        _REGIONS.move_to_end(key)
        r=_REGIONS[key][0]
        return r if readonly else r.dup()
    r=kdb.Region()
    Point=kdb.Point;Polygon=kdb.Polygon
    for rings in polygons:
        q=Polygon([Point(x,y) for x,y in rings[0]])
        for ring in rings[1:]:q.insert_hole([Point(x,y) for x,y in ring])
        r.insert(q)
    r.merge()
    if key is None:return r
    points=sum(p.num_points() for p in r.each())
    if points>_REGION_POINT_LIMIT:return r
    _REGIONS[key]=r,points;_REGION_POINTS+=points
    while len(_REGIONS)>1024 or _REGION_POINTS>_REGION_POINT_LIMIT:
        _,(_,old_points)=_REGIONS.popitem(last=False);_REGION_POINTS-=old_points
    return r if readonly else r.dup()

def encode(r):
    return [[[ [v.x,v.y] for v in p.each_point_hull()]]+
            [[[v.x,v.y] for v in p.each_point_hole(i)] for i in range(p.holes())]
            for p in r.each()]

def template_shapes(kdb, path):
    """Read static template geometry without interpreting design content as code."""
    layout = kdb.Layout()
    layout.read(path)
    roots = layout.top_cells()
    if not roots:
        raise ValueError('模板图纸没有顶层Cell')
    layers = []
    count = 0
    for index in layout.layer_indexes():
        info = layout.get_info(index)
        geometry, labels = [], []
        for root in roots:
            for item in root.begin_shapes_rec(index).each():
                count += 1
                if count > 500_000:
                    raise ValueError('模板展开超过500000个图形，未截断输出')
                shape = item.shape()
                transform = item.dtrans()
                if shape.is_text():
                    label = shape.dtext.transformed(transform)
                    labels.append((label.string, label.x, label.y))
                    continue
                if not (shape.is_box() or shape.is_polygon() or shape.is_path()):
                    raise ValueError(f'模板图层 {info.layer}/{info.datatype} 含有无法保留的图形类型')
                polygon = shape.dpolygon.transformed(transform)
                hull = [(p.x, p.y) for p in polygon.each_point_hull()]
                holes = [[(p.x, p.y) for p in polygon.each_point_hole(i)] for i in range(polygon.holes())]
                geometry.append((hull, holes))
        if geometry or labels:
            layers.append((info.layer, info.datatype, info.name, geometry, labels))
    return layers

def convert_dxf(kdb, path, output, values):
    import os, tempfile
    options = kdb.LoadLayoutOptions()
    already_deduped = bool(values.get('_deduped', False))
    scale=values.get('unit',1.)
    for field,value in values.items():
        if field.startswith('_'):continue
        # The controls use μm. KLayout's two tolerances use drawing units.
        if field in ('circle_accuracy','contour_accuracy'):value=value/scale
        setattr(options,'dxf_'+field,value)
    temp_dxf = None
    read_path = path
    if not already_deduped and int(values.get('polyline_mode', 0) or 0) in (0, 3, 4):
        try:
            from .drawing_input import deduplicate_dxf
            fd, temp_name = tempfile.mkstemp(prefix='.dsa-dedup-', suffix='.dxf')
            os.close(fd)
            temp_dxf = temp_name
            dedup_path, removed, recovered = deduplicate_dxf(
                path, temp_name, unit=scale, dbu=values.get('dbu', 0.001),
                polyline_mode=values.get('polyline_mode', 0),
            )
            if removed > 0 or recovered:
                read_path = str(dedup_path)
            else:
                os.unlink(temp_name)
                temp_dxf = None
        except Exception:
            if temp_dxf and os.path.exists(temp_dxf):
                try:os.unlink(temp_dxf)
                except OSError:pass
            temp_dxf = None
    try:
        for attempt in range(7):
            layout=kdb.Layout()
            try:
                layout.read(read_path,options)
                break
            except RuntimeError as exc:
                if 'coordinate value overflow' not in str(exc).lower() or attempt==6:
                    raise
                options.dxf_dbu*=10.
    finally:
        if temp_dxf and os.path.exists(temp_dxf):
            try:os.unlink(temp_dxf)
            except OSError:pass
    names = {}
    next_layer = max((layout.get_info(i).layer for i in layout.layer_indexes()),default=0) + 1
    for index in layout.layer_indexes():
        info = layout.get_info(index)
        if info.layer<0:
            info = kdb.LayerInfo(next_layer,0,info.name)
            layout.set_info(index,info)
            next_layer+=1
        names[f'{info.layer}/{info.datatype}'] = info.name
    if not layout.top_cells():raise ValueError('DXF 没有可导入的顶层 Cell')
    layout.write(output)
    return names


def execute(kdb,request):
    op=request['op']
    any_only=op.endswith('_any')
    if any_only:op=op[:-4]
    if op=='info':
        check=kdb.Region(kdb.Box(0,0,100,10)).width_check(20)
        if check.is_empty():raise RuntimeError('KLayout native DRC self-check failed')
        return dict(version=str(getattr(kdb,'__version__','desktop')),self_check=True)
    if op=='clear':clear_regions();return {}
    if op=='dxf_to_oas':return convert_dxf(kdb,request['path'],request['output'],request['options'])
    if op=='template_shapes':return template_shapes(kdb,request['path'])
    if op=='size_groups':
        return [encode(region(kdb,polys,cached=False).sized(request['distance'],2).merged())
                for polys in request['groups']]
    if op=='subtract_areas':
        other=region(kdb,request['b'],request.get('bkey'),readonly=True)
        return [float((region(kdb,polys,key,readonly=True)-other).area()) for polys,key in request['pads']]
    a=region(kdb,request['a'],request.get('akey'),readonly=True)
    if op=='width_space':
        options=dict(whole_edges=False,ignore_angle=5.+1e-8,metrics=kdb.Region.Projection,shielded=False)
        out={}
        for kind,dist_key in (('width','width_distance'),('space','space_distance')):
            dist=request.get(dist_key,0)
            if not dist:continue
            pairs=getattr(a,kind+'_check')(dist,**options)
            if pairs.is_empty():
                out[kind]=dict(polygons=[],area=0.,min_dbu=None,checked_dbu=dist)
                continue
            kept=kdb.EdgePairs()
            best=None
            for pair in pairs.each():
                x,y=pair.first,pair.second
                if x.p1==y.p1 or x.p1==y.p2 or x.p2==y.p1 or x.p2==y.p2:continue
                kept.insert(pair)
                if not x.is_degenerate() and not y.is_degenerate():
                    dist_dbu=float(pair.distance())
                    if dist_dbu<=0.0:
                        dist_dbu=_edge_pair_dist_dbu(x,y)
                else:
                    dist_dbu=_edge_pair_dist_dbu(x,y)
                if not (dist_dbu<=20.0 and x.length()<=5.0 and y.length()<=5.0):
                    if best is None or dist_dbu<best:
                        best=dist_dbu
            if kept.is_empty():
                out[kind]=dict(polygons=[],area=0.,min_dbu=None,checked_dbu=dist)
                continue
            res=kept.polygons(1)
            area=float(res.area());res.merge()
            out[kind]=dict(polygons=encode(res),area=area,min_dbu=best,checked_dbu=dist)
        return out
    if op in ('width','space','notch','separation'):
        options=dict(whole_edges=False,ignore_angle=5.+1e-8,metrics=kdb.Region.Projection,shielded=False)
        if op=='separation':pairs=a.separation_check(region(kdb,request['b'],request.get('bkey'),readonly=True),request['distance'],**options)
        else:
            pairs=getattr(a,op+'_check')(request['distance'],**options)
            if pairs.is_empty():
                return dict(polygons=[],area=0.)
            kept=kdb.EdgePairs()
            for pair in pairs.each():
                x,y=pair.first,pair.second
                if x.p1==y.p1 or x.p1==y.p2 or x.p2==y.p1 or x.p2==y.p2:continue
                if any_only:return dict(polygons=[],area=1)
                kept.insert(pair)
            pairs=kept
        if pairs.is_empty():return dict(polygons=[],area=0.)
        if any_only:return dict(polygons=[],area=1)
        a=pairs.polygons(1)
    elif op=='round':
        r=kdb.Region()
        for part in a.each():r.insert(part.round_corners(request['radius'],request['radius'],128))
        a=r
    elif op in ('subtract','subtract_area'):
        a=a-region(kdb,request['b'],request.get('bkey'),readonly=True)
        if op=='subtract_area':return dict(polygons=[],area=float(a.area()))
    elif op!='normalize':raise ValueError('Unknown native operation: '+op)
    area=float(a.area())
    if op!='normalize':a.merge()
    return dict(polygons=encode(a),area=area)
