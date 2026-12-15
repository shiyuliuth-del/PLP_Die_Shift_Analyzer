"""Export current physical polygons with the configured CAD representation."""
from dataclasses import dataclass,field
import hashlib
import math
import os
from pathlib import Path
import tempfile
import numpy as np
import shapely
from . import dxf_document as doc


@dataclass(frozen=True)
class Snapshot:
    layers: dict
    top_name: str
    states: object
    ignored_count: int
    minimum_edge_um: float = 0.
    labels: dict = field(default_factory=dict)
    fixed_sources: dict = field(default_factory=dict)
    die_placements: tuple = ()


def snapshot(data,cache,frame=None,*,deformation=False,reconstruction=False,progress=None,allow_partial=False,selected=None):
    """Freeze the selected drawing layers independently of analysis and visibility."""
    failures=(frame or {}).get('reconstruction',{}).get('hard_failures',())
    invalid=any(selected is None or ref[0] in selected for ref,_ in failures)
    if frame and (invalid or (frame.get('diagnostic_only') and not failures)) and not (allow_partial and frame.get('partial_output_validated')):
        raise ValueError('所选导出层含重构失败诊断，不能作为制造图纸输出')
    replacements={}
    if frame:
        if deformation:replacements=frame.get('deformation',{}).get('replacements',{})
        if reconstruction:
            from .fast_preview import PreviewEngine
            replacements=PreviewEngine.final_copper(replacements,frame.get('reconstruction',{}).get('replacements',{}))
    from .short_edges import contract
    from .resources import cancel_check
    minimum_edge_um=getattr(data,'minimum_edge_um',0.)
    keys=data.layers if selected is None else {k:v for k,v in data.layers.items() if k in selected}
    layers={};total=max(1,sum(map(len,keys.values()))) if progress else 0;done=0
    for key,values in keys.items():
        current=frame.get('layers',{}).get(key,{}).get('polygons',values) if frame else values
        items=replacements.get(key,())
        hidden={i for q in items for i in q['indices']}
        geoms=[]
        for i,xy in enumerate(current):
            if i%256==0:cancel_check()
            if progress:
                if done%256==0:progress(round(100*done/total),'冻结当前几何轮廓')
                done+=1
            if i in hidden:continue
            # Use sanitized geometry including its real holes. Transform by
            # the source outline's rigid displacement without fitting curves.
            g=cache.layers[key]['geometry'][i]
            if g.is_empty:continue
            nominal=np.asarray(values[i]);actual=np.asarray(xy)
            if np.array_equal(nominal,actual):geoms.append(g)
            elif g.geom_type=='Polygon' and not g.interiors:
                geoms.append(shapely.Polygon(actual))
            else:
                # Rigid frame arrays preserve node order. Determine rotation
                # from a nonzero edge, then use the exact frame vertex anchor.
                delta=np.diff(nominal,axis=0);j=int(np.argmax(np.sum(delta*delta,axis=1)))
                a=delta[j];b=actual[j+1]-actual[j];norm=float(a@a)
                if not norm:raise ValueError(f'图层 {key} 图形 {i+1} 无有效边，不能输出')
                co=float(a@b)/norm;si=float(a[0]*b[1]-a[1]*b[0])/norm
                rotation=np.array([[co,si],[-si,co]])
                geoms.append(shapely.transform(g,lambda points:(points-nominal[j])@rotation+actual[j]))
        geoms.extend(q['geometry'] for q in items)
        try:
            clean=[contract(g,minimum_edge_um) for g in geoms]
        except ValueError as exc:
            raise ValueError(f'图层 {key} 无法安全删除短边：{exc}') from exc
        layers[key]=tuple(g.wkb for g in clean if not g.is_empty)
    return Snapshot(layers,data.top_name,None if frame is None else np.array(frame['states'],copy=True),
                    len(getattr(data,'ignored_geometry',())),minimum_edge_um,
                    {k:v for k,v in getattr(data,'labels',{}).items() if k in keys})


class PairWriter:
    def __init__(self,stream):
        self.stream=stream;self._buf=[]
    def add(self,code,value):
        if isinstance(value,(float,np.floating)):
            if not math.isfinite(value):raise ValueError('DXF坐标含非有限数')
            value=f'{float(value):.17g}'
        self._buf.append(f'{code}\r\n{value}\r\n')
        if len(self._buf)>=2048 or (code==0 and value=='EOF'):self.flush()
    def extend(self,pairs):
        buf=self._buf
        for code,value in pairs:
            if isinstance(value,(float,np.floating)):
                if not math.isfinite(value):raise ValueError('DXF坐标含非有限数')
                value=f'{float(value):.17g}'
            buf.append(f'{code}\r\n{value}\r\n')
        if len(buf)>=2048:self.flush()
    def write_vertices(self,vertices):
        xy=np.asarray(vertices,dtype=float)
        if not np.isfinite(xy).all():raise ValueError('DXF坐标含非有限数')
        self._buf.extend(f'10\r\n{x:.17g}\r\n20\r\n{y:.17g}\r\n' for x,y in xy.tolist())
        if len(self._buf)>=2048:self.flush()
    def write_hatch_edges(self,vertices):
        xy=np.asarray(vertices,dtype=float)
        if not np.isfinite(xy).all():raise ValueError('DXF坐标含非有限数')
        pts=xy.tolist();n=len(pts)
        if not n:return
        self._buf.extend(
            f'72\r\n1\r\n10\r\n{pts[i][0]:.17g}\r\n20\r\n{pts[i][1]:.17g}\r\n11\r\n{pts[(i+1)%n][0]:.17g}\r\n21\r\n{pts[(i+1)%n][1]:.17g}\r\n'
            for i in range(n)
        )
        if len(self._buf)>=2048:self.flush()
    def flush(self):
        if self._buf:
            self.stream.write(''.join(self._buf))
            self._buf.clear()


def _vertices(ring):
    xy=shapely.get_coordinates(ring)
    if len(xy)>1 and xy[0,0]==xy[-1,0] and xy[0,1]==xy[-1,1]:xy=xy[:-1]
    if len(xy)<3 or not np.isfinite(xy).all():raise ValueError('DXF轮廓节点无效')
    return xy


@dataclass(frozen=True)
class PolygonEntity:
    layer: str
    polygon: object
    rings: tuple
    arcs: tuple
    kind: str

    @property
    def bounds(self):
        x0,y0,x1,y1=self.polygon.bounds
        for arc in self.arcs:
            if arc is not None:
                x,y,r=arc
                x0,y0,x1,y1=min(x0,x-r),min(y0,y-r),max(x1,x+r),max(y1,y+r)
        return x0,y0,x1,y1


def write_polygon(writer,entity,handle,owner):
    if entity.kind=='CIRCLE':
        doc._write_circle(writer,entity.arcs[0],entity.layer,handle,owner)
    elif entity.kind=='LWPOLYLINE':
        doc._write_outline(writer,dict(vertices=entity.rings[0]),entity.layer,handle,owner)
    else:
        hatch=dict(handle=handle,encoded_layer=entity.layer,seed=entity.polygon.representative_point().coords[0],
                   loops=[dict(circle=arc,vertices=xy,flags=1 if j==0 else 0)
                          for j,(arc,xy) in enumerate(zip(entity.arcs,entity.rings))])
        doc._write_hatch(writer,hatch,owner)


def polygon_entities(prepared,options):
    from .dxf_circles import arc_loops
    from .resources import cancel_check
    for name,polygon in prepared:
        cancel_check()
        if not polygon.is_valid or not np.isfinite(polygon.bounds).all():
            raise ValueError(f'图层 {name} 的合并/缩放结果无效')
        rings=tuple(_vertices(r) for r in (polygon.exterior,*polygon.interiors))
        arcs=arc_loops(polygon,rings) if options.circle_arcs else (None,)*len(rings)
        kind='HATCH'
        if len(rings)==1 and options.polygon_mode=='outline':kind='CIRCLE' if arcs[0] else 'LWPOLYLINE'
        yield PolygonEntity(name,polygon,rings,arcs,kind)


def _handles(layers,count,blocks=()):
    alloc=doc.HandleAllocator();h={}
    for name in doc.STANDARD_TABLES:h['table_'+name]=alloc.take()
    for key in ('vport_active','ltype_byblock','ltype_bylayer','ltype_continuous','style_standard','appid_acad',
                'dimstyle_standard','block_record_model','block_record_paper','block_model','endblk_model',
                'block_paper','endblk_paper','root_dictionary','group_dictionary','plotstyle_dictionary','plot_normal'):
        h[key]=alloc.take()
    for layer in layers:layer['handle']=alloc.take()
    entities=[alloc.take() for _ in range(count)]
    for block in blocks:
        for key in ('record','begin','end','insert'):block[key]=alloc.take()
        block['children']=[alloc.take() for _ in block['outlines']]
    h['handseed']=alloc.handseed()
    return h,entities


def _verify(path,expected,extents,*,return_sha256=False):
    """Streaming record/node audit and optional SHA-256 in a single disk pass."""
    data=Path(path).read_bytes()
    digest=hashlib.sha256(data).hexdigest() if return_sha256 else None
    lines=data.split(b'\r\n')
    if not lines or lines[-1]!=b'' or (len(lines)-1)%2!=0:
        raise ValueError('DXF记录或换行不完整')
    lines.pop()
    # Ensure pure ASCII and no stray bare LF/CR inside records
    if b'\n' in data.replace(b'\r\n',b''):
        raise ValueError('DXF记录或换行不完整')
    try:
        data.decode('ascii')
    except UnicodeDecodeError as exc:
        raise ValueError('DXF记录或换行不完整') from exc
    codes=lines[0::2];values=lines[1::2]
    count=0;nodes=0;first=[]
    entity_types={b'LWPOLYLINE',b'HATCH',b'TEXT',b'CIRCLE'}
    for idx,(a,b) in enumerate(zip(codes,values)):
        if idx<8:
            first.append((int(a),b.decode('ascii')))
        s=a.strip()
        if s==b'0' and b in entity_types:
            count+=1
        elif s==b'10':
            nodes+=1
    last=(int(codes[-1]),values[-1].decode('ascii')) if codes else None
    if last!=(0,'EOF') or count!=expected or not nodes or (9,'$ACADVER') not in first:
        raise ValueError('DXF输出回读校验失败')
    return (count,digest) if return_sha256 else count


def write(snapshot,path,progress=lambda *_:None,*,settings=None):
    from .dxf_settings import DxfSettings
    from .dxf_prepare import prepare
    options=settings or DxfSettings()
    if not isinstance(options,DxfSettings):options=DxfSettings.from_dict(options)
    path=Path(path)
    if not path.parent.is_dir():raise ValueError('输出目录不存在')
    if progress:progress(0,'准备当前几何DXF')
    polygons=[];names=set();extent=np.array([math.inf,math.inf,-math.inf,-math.inf])
    stats={}
    prepared,source_count,merged_count=prepare(snapshot,options,progress,stats)
    for entity in polygon_entities(prepared,options):
        names.add(entity.layer)
        bounds=np.asarray(entity.bounds);extent[:2]=np.minimum(extent[:2],bounds[:2]);extent[2:]=np.maximum(extent[2:],bounds[2:])
        polygons.append(entity)
    labels=list(text_entities(snapshot,options))
    for name,_,x,y,*_ in labels:
        names.add(name)
        extent[:2]=np.minimum(extent[:2],(x,y));extent[2:]=np.maximum(extent[2:],(x,y))
    output_layer_count=len(names)
    if not polygons and not labels:raise ValueError('当前没有可导出的有效图形')
    names.add('0');layers=[dict(encoded_name=n,color=7) for n in sorted(names)]
    handles,entity_handles=_handles(layers,len(polygons)+len(labels))
    fd,temp=tempfile.mkstemp(prefix='.die-shift-',suffix='.dxf',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='ascii',newline='') as f:
            writer=PairWriter(f)
            doc._write_header(writer,handles,extent,int(options.show_fill))
            doc._write_classes(writer);doc._write_tables(writer,handles,layers,extent);doc._write_blocks(writer,handles)
            writer.extend(((0,'SECTION'),(2,'ENTITIES')))
            for i,(entity,handle) in enumerate(zip(polygons,entity_handles)):
                write_polygon(writer,entity,handle,handles['block_record_model'])
                if progress and i%64==0:progress(15+round(70*i/len(polygons)),'写出DXF轮廓')
            for label,handle in zip(labels,entity_handles[len(polygons):]):
                write_text(writer,label,handle,handles['block_record_model'])
            writer.add(0,'ENDSEC');doc._write_objects(writer,handles);writer.flush();f.flush();os.fsync(f.fileno())
        if progress:progress(90,'核对DXF实体与完整性')
        _,digest=_verify(temp,len(polygons)+len(labels),extent,return_sha256=True)
        if progress:progress(99,'保存已校验的DXF')
        os.replace(temp,path)
    finally:
        if os.path.exists(temp):os.unlink(temp)
    if progress:progress(100,'DXF输出完成')
    return dict(path=str(path),polygons=len(polygons),labels=len(labels),layers=output_layer_count,sha256=digest,ignored=snapshot.ignored_count,
                input_polygons=source_count,merged_polygons=merged_count,flattened=True,merge_layers=options.merge_layers,scale=options.scale,
                arcs=sum(arc is not None for entity in polygons for arc in entity.arcs),
                straightened=stats.get('straightened',0),straighten_tolerance_deg=float(options.straighten_tolerance_deg))


def text_entities(snapshot,options):
    for key,rows in snapshot.labels.items():
        name='L'+key.replace('/','_D')
        for text,x,y,rotation,magnification,_,reflection in rows:
            yield name,text,x*options.scale,y*options.scale,math.degrees(rotation),magnification*options.scale,reflection


def write_text(writer,row,handle,owner):
    name,text,x,y,angle,height,reflection=row
    units=np.frombuffer(text.encode('utf-16-le'),dtype='<u2')
    text=''.join(chr(n) if 32<=n<127 else f'\\U+{n:04X}' for n in units)
    writer.extend(((0,'TEXT'),(5,handle),(330,owner),(100,'AcDbEntity'),(8,name),
                   (100,'AcDbText'),(10,x),(20,y),(30,0.),(40,max(height,1e-6)),(1,text),
                   (50,angle),(71,4 if reflection else 0),(100,'AcDbText')))
