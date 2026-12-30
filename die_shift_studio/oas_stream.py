"""Bounded-memory OASIS writer for polygon and text cells and placements.

Uses explicit names, absolute coordinates, general point lists and raw-deflate
CBLOCKs. No modal geometry, external references, arc recovery or whole-layout
reload. Records are independently read back by gdstk/KLayout in regressions.
"""
import hashlib,math,os,sqlite3,struct,tempfile,threading,zlib
from pathlib import Path
import numpy as np
import shapely
from .resources import cancel_check


def _build_uint_table(limit=4096):
    table = [None] * limit
    for i in range(limit):
        if i < 128:
            table[i] = bytes((i,))
        else:
            table[i] = bytes(((i & 127) | 128, i >> 7))
    return table


_UINT_TABLE = _build_uint_table(4096)
_SINT_OFFSET = 2048
_SINT_TABLE = [
    _UINT_TABLE[(abs(v) << 1) | (1 if v < 0 else 0)] if ((abs(v) << 1) | (1 if v < 0 else 0)) < 4096 else None
    for v in range(-_SINT_OFFSET, _SINT_OFFSET)
]


def uint(value, _tbl=_UINT_TABLE):
    n = int(value)
    if 0 <= n < 4096:
        return _tbl[n]
    if n < 0:
        raise ValueError('Negative unsigned OAS integer')
    out = bytearray()
    while n >= 128:
        out.append((n & 127) | 128)
        n >>= 7
    out.append(n)
    return bytes(out)


def sint(n, _stbl=_SINT_TABLE, _utbl=_UINT_TABLE):
    v = int(n)
    idx = v + _SINT_OFFSET
    if 0 <= idx < 4096:
        cached = _stbl[idx]
        if cached is not None:
            return cached
    u = (-v << 1) | 1 if v < 0 else (v << 1)
    if u < 4096:
        return _utbl[u]
    out = bytearray()
    while u >= 128:
        out.append((u & 127) | 128)
        u >>= 7
    out.append(u)
    return bytes(out)
def string(s):
    # Match the template and label encoding read by gdstk and KLayout.
    # Generated Cell names still use the ASCII identifiers validated in Store.
    data=s.encode('utf-8');return uint(len(data))+data
def real(v):return b'\x07'+struct.pack('<d',float(v))


def verify_crc(path):
    """Verify our CRC32 OAS with an explicitly closed descriptor on every OS.

    Some gdstk oas_validate builds leave their FILE open; on Windows that prevents
    rename/delete. Independent reader tests remain separate from atomic publish.
    """
    path=Path(path);size=path.stat().st_size
    if size<280:return False
    with path.open('rb') as stream:
        if stream.read(13)!=b'%SEMI-OASIS\r\n':return False
        stream.seek(-256,2);end=stream.read(256)
        if end[0]!=2 or end[-5]!=1:return False
        stream.seek(0);left=size-4;crc=0
        while left:
            cancel_check();data=stream.read(min(left,1024**2))
            if not data:return False
            left-=len(data);crc=zlib.crc32(data,crc)
    return crc==struct.unpack('<I',end[-4:])[0]


def grid_xy(origin,dbu):
    xy=np.rint(np.asarray(origin)/dbu)
    if not np.isfinite(xy).all() or np.max(abs(xy),initial=0)>2**52:raise ValueError('Placement coordinates outside safe range')
    return xy.astype(np.int64)


def placement(name,origin=(0.,0.),angle=0.,dbu=.001):
    xy=grid_xy(origin,dbu)
    return (b'\x12\xb2'+string(name)+real(angle) if angle else b'\x11\xb0'+string(name))+sint(int(xy[0]))+sint(int(xy[1]))


def _put_uint(out, n):
    if n < 128:
        out.append(n)
        return
    while n >= 128:
        out.append((n & 127) | 128)
        n >>= 7
    out.append(n)


def polygon_record(layer,datatype,xy,*,canonical=False):
    n = len(xy)
    if n == 4:
        p0x, p0y = int(xy[0, 0]), int(xy[0, 1])
        p1x, p1y = int(xy[1, 0]), int(xy[1, 1])
        p2x, p2y = int(xy[2, 0]), int(xy[2, 1])
        p3x, p3y = int(xy[3, 0]), int(xy[3, 1])
        if ((p0x == p1x or p0y == p1y) and (p1x == p2x or p1y == p2y)
                and (p2x == p3x or p2y == p3y) and (p3x == p0x or p3y == p0y)):
            xmin = min(p0x, p1x, p2x, p3x)
            xmax = max(p0x, p1x, p2x, p3x)
            ymin = min(p0y, p1y, p2y, p3y)
            ymax = max(p0y, p1y, p2y, p3y)
            if (xmin < xmax and ymin < ymax
                    and {(p0x, p0y), (p1x, p1y), (p2x, p2y), (p3x, p3y)}
                    == {(xmin, ymin), (xmax, ymin), (xmax, ymax), (xmin, ymax)}):
                return (b'\x14\x7b'+uint(layer)+uint(datatype)+uint(xmax-xmin)+uint(ymax-ymin),xmin,ymin)
    if canonical:
        start=np.lexsort((xy[:,1],xy[:,0]))[0]
        if start:
            xy=np.concatenate((xy[start:],xy[:start]),axis=0)
    out=bytearray(b'\x15\x3b'+uint(layer)+uint(datatype)+b'\x04'+uint(n-1))
    _utbl=_UINT_TABLE
    diffs=xy[1:]-xy[:-1]
    for x,y in diffs.tolist():
        vx=(-x<<2)|3 if x<0 else (x<<2)|1
        if vx<4096:out.extend(_utbl[vx])
        else:_put_uint(out,vx)
        vy=(-y<<1)|1 if y<0 else (y<<1)
        if vy<4096:out.extend(_utbl[vy])
        else:_put_uint(out,vy)
    return bytes(out),int(xy[0,0]),int(xy[0,1])


def record_at(record,dx=0,dy=0):
    header,x,y=record
    x+=dx;y+=dy
    if max(abs(x),abs(y))>2**52:raise ValueError('Geometry coordinates outside safe range')
    return header+sint(x)+sint(y)


def _signed_area2(xy):
    if len(xy)<3:return 0
    dx=xy-xy[0]
    if int(np.max(np.abs(dx)))<(1<<30):
        x=dx[:,0];y=dx[:,1]
        return int(np.dot(x[:-1],y[1:])-np.dot(x[1:],y[:-1])+x[-1]*y[0]-x[0]*y[-1])
    return sum(int(a[0])*int(b[1])-int(a[1])*int(b[0]) for a,b in zip(xy,np.concatenate((xy[1:],xy[:1]),axis=0)))


def polygon_rings(blobs,dbu,translation=(0,0),stats=None):
    from .gds_merge import winding_outline
    if not blobs:return
    geoms=shapely.from_wkb(blobs)
    if not bool(np.all(shapely.is_valid(geoms))):
        raise ValueError('Cannot output invalid copper')
    if bool(np.any(shapely.get_num_geometries(geoms)!=1)):
        geoms=shapely.get_parts(geoms)
    non_empty=~shapely.is_empty(geoms)
    if not bool(np.all(non_empty)):
        geoms=geoms[non_empty]
    if len(geoms)==0:
        return
    if not bool(np.all(shapely.get_type_id(geoms)==3)):
        raise ValueError('Output copper must be polygonal')
    has_holes_arr=shapely.get_num_interior_rings(geoms)>0
    tx,ty=int(translation[0]),int(translation[1])
    has_shift=bool(tx or ty)
    inv_dbu=1.0/dbu
    for idx,(g,has_holes) in enumerate(zip(geoms,has_holes_arr.tolist())):
        if idx%64==0:
            cancel_check()
        # Quantize before translating; ties-to-even is not translation invariant.
        outline=winding_outline(g) if has_holes else shapely.get_coordinates(g.exterior)[:-1]
        xy=np.rint(outline*inv_dbu)
        if has_shift:xy+=translation
        if not np.isfinite(xy).all() or np.max(abs(xy),initial=0)>2**52:raise ValueError('Polygon coordinates outside safe range')
        xy=xy.astype(np.int64)
        if len(xy)>1 and (np.any(np.all(xy[1:]==xy[:-1],axis=1)) or (xy[0,0]==xy[-1,0] and xy[0,1]==xy[-1,1])):
            keep=np.ones(len(xy),dtype=bool)
            keep[1:]=np.any(xy[1:]!=xy[:-1],axis=1)
            xy=xy[keep]
            if len(xy)>1 and xy[0,0]==xy[-1,0] and xy[0,1]==xy[-1,1]:
                xy=xy[:-1]
        area2=_signed_area2(xy)
        if not area2:
            if stats is not None:stats['discarded_subgrid_fragments']=stats.get('discarded_subgrid_fragments',0)+1
            continue
        if area2<0 and not has_holes:
            xy=xy[::-1]
        yield xy


def polygon_records(layers,dbu,origin=(0.,0.),*,stats=None,offset=(0.,0.),canonical=False):
    translation=np.rint(np.asarray(offset)/dbu)-np.rint(np.asarray(origin)/dbu)
    for key,values in sorted(layers.items()):
        layer,datatype=map(int,key.split('/'))
        if min(layer,datatype)<0:raise ValueError('Invalid layer')
        for xy in polygon_rings(values,dbu,translation,stats):
            yield polygon_record(layer,datatype,xy,canonical=canonical)


def polygons(layers,dbu,origin=(0.,0.),*,stats=None,offset=(0.,0.)):
    return b''.join(record_at(record) for record in polygon_records(layers,dbu,origin,stats=stats,offset=offset))


def label_records(layers,dbu,offset=(0.,0.)):
    shift=np.rint(np.asarray(offset)/dbu)
    for key,rows in layers.items():
        layer,texttype=map(int,key.split('/'))
        for name,x,y,*_ in rows:
            cancel_check()
            xy=np.rint(np.array([x,y])/dbu)+shift
            if not np.isfinite(xy).all() or max(abs(xy))>2**52:
                raise ValueError('OAS文字位置超出格点范围')
            # OAS TEXT stores origin and string only. Hierarchical placement
            # supplies the common package translation in cell mode.
            yield b'\x13\x5b'+string(name)+uint(layer)+uint(texttype),int(xy[0]),int(xy[1])


def text_records(layers,dbu,offset=(0.,0.)):
    return b''.join(record_at(record) for record in label_records(layers,dbu,offset))


def block_record(body):
    compressor=zlib.compressobj(1,zlib.DEFLATED,-15)
    compressed=compressor.compress(body)+compressor.flush()
    return b'\x22\0'+uint(len(body))+uint(len(compressed))+compressed


class Store:
    """Incremental OAS stream and disk-backed cell index, under caller lock.

    Completed packets flush in blocks to the same temporary OAS. SQLite holds
    the package index and, when compressing, spools private geometry on disk.
    Compressed snapshots resolve the common Cell against all included packages.
    """
    def __init__(self,directory,dbu,memory_bytes=64*1024**2,checkpoint_destination=None,*,error_layer=None,error2_layer=None,failure_layer=None,template=None,create_cells=True,compress_output=None,static_layers=(),load_nominal=None,die_cells=None,package_center=(0.,0.),private_layers=(),write_crc=True):
        if not math.isfinite(dbu) or dbu<=0:raise ValueError('Output DBU must be finite and positive')
        self.write_crc=bool(write_crc)
        self.template=template is not None
        self.create_cells=create_cells;self.nominal_layers=None;self.nominal_stats={};self.nominal_records=();self.nominal_copper=();self.nominal_die_placements=()
        self.compress_output=compress_output
        self.legacy_hierarchy=create_cells and compress_output is None
        self.static_layers=frozenset(static_layers)
        self.private_layers=frozenset(private_layers)
        self.nominal_private=()
        self.load_nominal=load_nominal
        self.die_cells=dict(die_cells) if (compress_output and die_cells) else {}
        self.package_center=grid_xy(package_center,dbu)
        self.compressor=None
        self.compressor_lock=threading.Lock()
        self.failure_layer=failure_layer;self.failed_packages=0
        diagnostic_layers=(('ERROR',error_layer),('ERROR2',error2_layer),('FAIL',failure_layer))
        layer_ids=[pair for _,pair in diagnostic_layers if pair is not None]
        if len(set(layer_ids))!=len(layer_ids):raise ValueError('ERROR、ERROR2与FAIL必须使用独立图层')
        self.error_layer=error_layer;self.error2_layer=error2_layer;self.error_rectangles=0;self.error2_rectangles=0;self.error_packages=0;self.discarded_subgrid_fragments=0
        self.checkpoint_count=0;self.checkpoint_destination=Path(checkpoint_destination) if checkpoint_destination else None
        from .worker_health import SafeTemporaryDirectory
        self.temp=SafeTemporaryDirectory(prefix='.dsa-batch-',dir=directory)
        self.db=sqlite3.connect(str(Path(self.temp.name)/'cells.sqlite'),check_same_thread=False)
        self.db.execute('pragma journal_mode=OFF');self.db.execute('pragma temp_store=FILE');self.db.execute('pragma cache_size=-4096')
        self.db.execute('create table cells(name text primary key)')
        self.db.execute('create table packages(name text primary key, target text, x real, y real)')
        self.batch_geometry=None
        self.nominal_count=0
        self.dbu=float(dbu);self.limit=max(1024**2,int(memory_bytes));self.pending=[];self.pending_names=set();self.bytes=0;self.count=0
        self.stage=Path(self.temp.name)/'stage.oas';self.stream=self.stage.open('wb',buffering=4*1024*1024);self.crc=0;self.finished=False
        if compress_output:
            from .oas_compression import BatchGeometry
            # The spool is disposable after interruption. Recovery uses the
            # verified snapshot and the caller's task journal, never this DB.
            self.db.execute('pragma synchronous=OFF')
            self.batch_geometry=BatchGeometry(self.db,self.dbu,create_cells)
        self.emit(b'%SEMI-OASIS\r\n\x01'+string('1.0')+real(1/self.dbu)+b'\0'+b'\0'*12)
        for label,pair in diagnostic_layers:
            if pair is None:continue
            layer,datatype=pair
            if any(type(n) is not int or not 0<=n<=65535 for n in (layer,datatype)):
                self.close();raise ValueError(label+'层编号无效')
            # OASIS LAYERNAME geometry record: exact layer/datatype intervals.
            self.emit(b'\x0b'+string(label)+b'\x03'+uint(layer)+b'\x03'+uint(datatype))
        if template is not None:
            body, layer_names = template
            for key, label in layer_names.items():
                if label:
                    layer, datatype = map(int, key.split('/'))
                    self.emit(b'\x0b' + string(label) + b'\x03' + uint(layer) + b'\x03' + uint(datatype))
            self.cell('G_TEMPLATE', body)
        if not self.create_cells and self.batch_geometry is None:
            self.start_top(self.emit)
    def add(self,name,layers,position,board_origin,*,errors=None,die_count=0,failure_outline=None,labels=None,fixed_sources=None,die_placements=()):
        return self.commit(self.prepare(name,layers,position,board_origin,errors=errors,die_count=die_count,failure_outline=failure_outline,labels=labels,fixed_sources=fixed_sources,die_placements=die_placements))

    def shared_geometry(self):
        if self.compressor is None:
            with self.compressor_lock:
                if self.compressor is None:
                    from .oas_compression import SharedGeometry
                    nominal=self.load_nominal() if self.load_nominal else {}
                    self.compressor=SharedGeometry(nominal,self.static_layers - self.private_layers,self.dbu)
        return self.compressor

    def encode_shared(self,layers,labels,stats,fixed_sources):
        private = ()
        shared = self.shared_geometry()
        if self.private_layers:
            priv_layers = {key: blobs for key, blobs in layers.items() if key in self.private_layers}
            if priv_layers:
                private = shared.encode_private(priv_layers, stats)
            layers = {key: blobs for key, blobs in layers.items() if key not in self.private_layers}
            fixed_sources = {ref: source for ref,source in fixed_sources.items() if ref[0] not in self.private_layers}
        records,copper = shared.encode(layers,labels,stats,fixed_sources)
        return records,copper,private

    def prepare(self,name,layers,position,board_origin,*,errors=None,die_count=0,failure_outline=None,labels=None,fixed_sources=None,die_placements=()):
        """Encode independent geometry before taking the shared stream lock."""
        if not name or len(name)>120 or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in name):raise ValueError('Cell name must be 1–120 ASCII letters/digits/_/-')
        if name=='TopCell' or name.startswith('G_'):raise ValueError('Reserved cell name')
        children=[];cells=[];records=();copper=();marker_count=0;serious_count=0;failed=0;stats={}
        shift=np.asarray(position,dtype=float)-np.asarray(board_origin)
        if shift.shape!=(2,) or not np.isfinite(shift).all():raise ValueError('Package origin must have two finite coordinates')
        offset=(0.,0.) if self.create_cells else shift
        for pair in (self.error_layer,self.error2_layer,self.failure_layer):
            if pair is not None and f'{pair[0]}/{pair[1]}' in layers:
                raise ValueError('诊断层与源图层冲突')
        if failure_outline is not None:
            if self.failure_layer is None:raise ValueError('批次没有配置FAIL图层')
            outline=shapely.from_wkb(failure_outline)
            if outline.is_empty or not outline.is_valid or outline.geom_type not in ('Polygon','MultiPolygon'):
                raise ValueError('FAIL须使用有效的真实封装边框')
            body=polygons({f'{self.failure_layer[0]}/{self.failure_layer[1]}':[failure_outline]},self.dbu,offset=offset)
            if not body:raise ValueError('FAIL封装边框在输出格点上退化')
            if self.legacy_hierarchy:
                child='G_FAIL_'+name;cells.append((child,body));children.append(placement(child,dbu=self.dbu))
            else:
                children.append(body)
            failed=1
        if self.compress_output:
            records,copper,private=self.encode_shared(layers,labels or {},stats,fixed_sources or {})
            if private:
                dx,dy=grid_xy(offset,self.dbu)
                children.append(b''.join(record_at(record,dx,dy) for record in private))
        elif self.legacy_hierarchy:
            # Legacy IPC clients keep the original feature-level hierarchy.
            for key,blobs in sorted(layers.items()):
                for blob in blobs:
                    g=shapely.from_wkb(blob)
                    if g.is_empty:continue
                    origin=np.rint(np.asarray(g.bounds[:2])/self.dbu)*self.dbu
                    body=polygons({key:[blob]},self.dbu,origin,stats=stats)
                    if not body:continue
                    child='G_'+hashlib.sha256(body).hexdigest();cells.append((child,body))
                    children.append(placement(child,origin,dbu=self.dbu))
        else:
            children.append(polygons(layers,self.dbu,offset=offset,stats=stats))
        if labels and not self.compress_output:
            text=text_records(labels,self.dbu,offset)
            if self.legacy_hierarchy:
                child='G_'+hashlib.sha256(text).hexdigest();cells.append((child,text))
                children.append(placement(child,dbu=self.dbu))
            else:children.append(text)
        if errors is not None:
            if self.error_layer is None:raise ValueError('批次没有配置ERROR图层')
            from .oas_errors import rectangles
            # Markers already use current-pose coordinates, just like copper
            # and shifted DIE outlines. Only TopCell placement is added below.
            normal=[];serious=[]
            for error in errors:
                target=serious if self.error2_layer and error.get('severity')=='serious' else normal
                target.append(error)
            groups=[('ERROR',self.error_layer,rectangles(normal,die_count,self.dbu,with_placements=self.legacy_hierarchy))]
            if self.error2_layer:
                markers=rectangles(serious,die_count,self.dbu,with_placements=self.legacy_hierarchy)
                serious_count=sum(map(len,markers.values()))
                groups.append(('ERROR2',self.error2_layer,markers))
            for label, pair, markers in groups:
                error_key=f'{pair[0]}/{pair[1]}'
                marker_count+=sum(map(len,markers.values()))
                if not self.legacy_hierarchy:
                    children.append(polygons({error_key:[blob for shapes in markers.values() for blob in shapes]},
                                             self.dbu,offset=offset))
                    continue
                for die,shapes in markers.items():
                    direct=[];refs=[]
                    for blob,origin,angle in shapes:
                        if not angle:
                            direct.append(blob)
                            continue
                        local=polygons({error_key:[blob]},self.dbu)
                        marker='G_'+hashlib.sha256(local).hexdigest()
                        cells.append((marker,local))
                        refs.append(placement(marker,origin,angle,self.dbu))
                    child=f'G_{label}_{name}_DIE_{die}'
                    cells.append((child,polygons({error_key:direct},self.dbu)+b''.join(refs)))
                    children.append(placement(child,dbu=self.dbu))
        body=b''.join(children)
        return name,cells,body,tuple(shift),marker_count,serious_count,failed,stats,records,copper,tuple(die_placements)

    def add_nominal(self,name,position,board_origin,load_layers,*,labels=None,load_snapshot=None):
        cells=[];stats={};records=();copper=();die_placements=()
        shift=np.asarray(position,dtype=float)-np.asarray(board_origin)
        if shift.shape!=(2,) or not np.isfinite(shift).all():raise ValueError('Package origin must have two finite coordinates')
        body=b''
        target=None
        if self.compress_output:
            if not self.nominal_count:
                snapshot=load_snapshot() if load_snapshot else None
                layers=snapshot.layers if snapshot is not None else load_layers()
                sources=snapshot.fixed_sources if snapshot is not None else {}
                self.nominal_die_placements=tuple(getattr(snapshot,'die_placements',())) if snapshot is not None else ()
                self.nominal_records,self.nominal_copper,self.nominal_private=self.encode_shared(layers,labels or {},stats,sources)
                if not (self.nominal_records or self.nominal_copper or self.nominal_private or self.nominal_die_placements):raise ValueError('名义封装在输出格点上没有有效图形')
                self.nominal_stats=stats
            records=self.nominal_records;copper=self.nominal_copper;stats=self.nominal_stats;die_placements=self.nominal_die_placements
            if self.nominal_private:
                dx,dy=grid_xy((0.,0.) if self.create_cells else shift,self.dbu)
                body=b''.join(record_at(record,dx,dy) for record in self.nominal_private)
        elif not self.legacy_hierarchy:
            if self.nominal_layers is None:
                self.nominal_layers=load_layers()
            offset=(0.,0.) if self.create_cells else shift
            body=polygons(self.nominal_layers,self.dbu,offset=offset,stats=stats)+text_records(labels or {},self.dbu,offset)
            if not body:raise ValueError('名义封装在输出格点上没有有效图形')
        else:
            target='G_NOMINAL'
            if not self.nominal_count:
                nominal_body=polygons(load_layers(),self.dbu,stats=stats)+text_records(labels or {},self.dbu)
                if not nominal_body:raise ValueError('名义封装在输出格点上没有有效图形')
                cells.append((target,nominal_body))
        markers=self.commit((name,cells,body,tuple(shift),0,0,0,stats,records,copper,die_placements),target=target)
        self.nominal_count+=1
        return markers

    def commit(self,packet,*,target=None):
        name,cells,body,shift,marker_count,serious_count,failed,stats,records,copper,die_placements=packet
        if name in self.pending_names or self.db.execute('select 1 from packages where name=?',(name,)).fetchone():raise ValueError('Duplicate package Cell: '+name)
        self.pending.append((name,target or name,cells,body,tuple(shift),records,copper,die_placements));self.pending_names.add(name)
        self.bytes+=sum(len(b) for _,b in cells)+len(body)+sum(len(record[0])+24 for record in records)
        self.bytes+=sum(len(blob)+sum(len(record[0])+24 for record in records) for _,_,blob,records in copper)
        self.count+=1;self.discarded_subgrid_fragments+=stats.get('discarded_subgrid_fragments',0);self.error_rectangles+=marker_count;self.error2_rectangles+=serious_count;self.error_packages+=bool(marker_count);self.failed_packages+=failed
        if self.bytes>=self.limit:self.flush(checkpoint=False)
        return dict(failed_packages=failed,failure_layer=(dict(layer=self.failure_layer[0],datatype=self.failure_layer[1],name='FAIL') if self.failure_layer else None),error_rectangles=marker_count,error2_rectangles=serious_count,discarded_subgrid_fragments=stats.get('discarded_subgrid_fragments',0),error_layer=(dict(layer=self.error_layer[0],datatype=self.error_layer[1],name='ERROR') if self.error_layer else None),error2_layer=self.serious_layer_receipt())

    def serious_layer_receipt(self):
        return dict(layer=self.error2_layer[0],datatype=self.error2_layer[1],name='ERROR2') if self.error2_layer else None
    def emit(self,data):
        self.stream.write(data)
        if self.write_crc:
            self.crc=zlib.crc32(data,self.crc)
    def cell(self,name,body):
        self.emit(b'\x0e'+string(name))
        self.block(body)
    def block(self,body):
        self.emit(block_record(body))
    def start_top(self,emit):
        emit(b'\x0e'+string('TopCell'))
        if self.template:emit(placement('G_TEMPLATE',dbu=self.dbu))
    def append_top(self,emit,progress=None):
        if self.create_cells:
            self.start_top(emit)
            for i,(name,x,y) in enumerate(self.db.execute('select target,x,y from packages order by name')):
                cancel_check();emit(placement(name,(x,y),dbu=self.dbu))
                if progress and i%256==0:progress(round(90*i/max(self.count,1)),'输出TopCell封装引用')
    def flush(self, *, checkpoint=True):
        for name,target,cells,body,(x,y),records,copper,die_placements in self.pending:
            cancel_check()
            self.db.execute('insert into packages values (?,?,?,?)',(name,target,x,y))
            if self.batch_geometry is not None:
                self.batch_geometry.add(name,body,records,copper,x,y,die_placements=die_placements)
                continue
            for child,content in cells:
                cursor=self.db.execute('insert or ignore into cells values (?)',(child,))
                if cursor.rowcount:self.cell(child,content)
            if self.create_cells:
                if target==name:
                    self.db.execute('insert into cells values (?)',(name,));self.cell(name,body)
            elif body:
                self.block(body)
        self.db.commit();self.stream.flush();self.pending.clear();self.pending_names.clear();self.bytes=0
        if checkpoint and self.checkpoint_destination and self.count:self.checkpoint()
    def compressed_layout(self,emit,progress,*,share_fixed=True):
        from .oas_compression import COMMON_CELL
        common=self.batch_geometry.shared_body(self.package_center,share_fixed=share_fixed)
        if common:
            emit(b'\x0e'+string(COMMON_CELL))
            emit(block_record(common))
        emitted_dies=set()
        for die_name,die_body in sorted(self.die_cells.items()):
            if die_body:
                emit(b'\x0e'+string(die_name))
                emit(block_record(die_body))
                emitted_dies.add(die_name)
        if not self.create_cells:
            self.start_top(emit)
        placements=bytearray()
        geometry_block=bytearray()
        # Parallelize GIL-releasing C zlib CBLOCK compression across threads while writing in exact order.
        from concurrent.futures import ThreadPoolExecutor
        from collections import deque
        from .resources import effective_resource_quota
        quota_w = effective_resource_quota().max_threads
        default_z = min(4, max(1, (os.cpu_count() or 1) // 2))
        z_workers = max(1, min(default_z, quota_w)) if quota_w else default_z
        use_zpool = self.count >= 16 and z_workers >= 2
        zpool = ThreadPoolExecutor(max_workers=z_workers, thread_name_prefix='oas-zlib') if use_zpool else None
        pending_blocks = deque()

        def emit_block(buf):
            raw = bytes(buf)
            buf.clear()
            if zpool is None:
                emit(block_record(raw))
                return
            pending_blocks.append(zpool.submit(block_record, raw))
            if len(pending_blocks) >= z_workers * 2:
                emit(pending_blocks.popleft().result())

        def drain_blocks():
            while pending_blocks:
                emit(pending_blocks.popleft().result())

        try:
            for index,(name,x,y,block,private,die_placements) in enumerate(self.batch_geometry.packages()):
                shift=grid_xy((x,y),self.dbu) if not self.create_cells else 0
                if self.create_cells:
                    geometry_block.extend(b'\x0e'+string(name))
                geometry_block.extend(block)
                geometry_block.extend(private)
                if common:
                    if self.create_cells:
                        geometry_block.extend(placement(COMMON_CELL,self.package_center,dbu=1.))
                    else:
                        placements.extend(placement(COMMON_CELL,self.package_center+shift,dbu=1.))
                        if len(placements)>=1024**2:
                            drain_blocks()
                            emit_block(placements)
                for die_name,px,py,angle_deg in die_placements:
                    if die_name not in emitted_dies:
                        continue
                    if self.create_cells:
                        geometry_block.extend(placement(die_name,(px,py),angle=angle_deg,dbu=self.dbu))
                    else:
                        placements.extend(placement(die_name,grid_xy((px,py),self.dbu)+shift,angle=angle_deg,dbu=1.))
                        if len(placements)>=1024**2:
                            drain_blocks()
                            emit_block(placements)
                if len(geometry_block)>=1024**2:
                    emit_block(geometry_block)
                if progress and index%256==0:
                    progress(round(90*index/max(self.count,1)),'输出封装公共图形')
            if geometry_block:
                emit_block(geometry_block)
            drain_blocks()
        finally:
            if zpool is not None:
                zpool.shutdown(wait=True, cancel_futures=True)
        if self.create_cells:
            self.append_top(emit,progress)
        else:
            if placements:
                emit(block_record(placements))
        return int(bool(common))+len(emitted_dies)

    def export_snapshot(self,target,progress=None,*,copy_checkpoint=False,check_fixed_size=False,share_fixed=True):
        """Write a readable snapshot to a private file, then atomically publish."""
        import shutil
        fd,name=tempfile.mkstemp(prefix='.checkpoint-',dir=target.parent)
        try:
            with os.fdopen(fd,'wb',buffering=4*1024*1024) as out,self.stage.open('rb',buffering=4*1024*1024) as src:
                shutil.copyfileobj(src,out,4*1024*1024)
                crc=self.crc
                do_crc=self.write_crc
                def emit(data):
                    nonlocal crc
                    out.write(data)
                    if do_crc:
                        crc=zlib.crc32(data,crc)
                if self.batch_geometry is not None:
                    common=self.compressed_layout(emit,progress,share_fixed=share_fixed)
                else:
                    self.append_top(emit,progress)
                    common=0
                if do_crc:
                    emit(b'\x02'+uint(248)+b'\0'*248+b'\x01');out.write(struct.pack('<I',crc))
                else:
                    # START has offset-flag=0 (table offsets in START), so END is 1+2+252+1 = 256 bytes.
                    out.write(b'\x02'+uint(252)+b'\0'*252+b'\x00')
                out.flush()
            from .worker_health import SafeTemporaryDirectory, resilient_replace
            cancel_check()
            if check_fixed_size and self.batch_geometry and self.batch_geometry.fixed_shared:
                with SafeTemporaryDirectory(prefix='.rdl-',dir=target.parent) as folder:
                    baseline = Path(folder)/'baseline.oas'
                    baseline_count = self.export_snapshot(baseline,share_fixed=False)
                    if baseline.stat().st_size <= os.stat(name).st_size:
                        resilient_replace(baseline,name)
                        common = baseline_count
            if copy_checkpoint:
                checkpoint=self.checkpoint_destination
                fd,stage=tempfile.mkstemp(prefix='.checkpoint-',dir=checkpoint.parent)
                try:
                    with os.fdopen(fd,'wb',buffering=4*1024*1024) as out,open(name,'rb',buffering=4*1024*1024) as src:
                        while chunk:=src.read(4*1024**2):
                            cancel_check();out.write(chunk)
                        out.flush()
                    resilient_replace(stage,checkpoint);self.checkpoint_count=self.count
                finally:
                    try:
                        if os.path.exists(stage):os.unlink(stage)
                    except OSError:pass
            cancel_check();resilient_replace(name,target)
            return common
        finally:
            try:
                if os.path.exists(name):os.unlink(name)
            except OSError:pass

    def checkpoint(self):
        if self.checkpoint_count==self.count:return
        self.export_snapshot(self.checkpoint_destination)
        self.checkpoint_count=self.count

    def write(self,destination,progress=None):
        if self.finished:raise RuntimeError('Batch OAS already finalized')
        if not self.count:raise ValueError('批次没有成功的封装Cell，不替换已有文件')
        destination=Path(destination)
        if self.batch_geometry is not None:
            self.flush(checkpoint=False)
            geometry_cells=self.export_snapshot(destination,progress,copy_checkpoint=bool(self.checkpoint_destination and self.checkpoint_count!=self.count),check_fixed_size=True)
            self.stream.close()
        else:
            self.flush()
            geometry_cells=self.db.execute('select count(*) from cells').fetchone()[0]
            if self.create_cells:
                geometry_cells-=self.db.execute('select count(*) from packages where name=target').fetchone()[0]
            self.append_top(self.emit,progress)
            if self.write_crc:
                self.emit(b'\x02'+uint(248)+b'\0'*248+b'\x01');self.stream.write(struct.pack('<I',self.crc))
            else:
                self.stream.write(b'\x02'+uint(252)+b'\0'*252+b'\x00')
            from .worker_health import resilient_replace
            self.stream.flush();self.stream.close()
            cancel_check();resilient_replace(self.stage,destination)
        self.finished=True
        return dict(path=str(destination.resolve()),cells=self.count,create_cells=self.create_cells,compress_output=self.compress_output,nominal_packages=self.nominal_count,failed_packages=self.failed_packages,failure_layer=(dict(layer=self.failure_layer[0],datatype=self.failure_layer[1],name='FAIL') if self.failure_layer else None),unique_geometry_cells=geometry_cells,bytes=destination.stat().st_size,dbu_um=self.dbu,top_cell='TopCell',error_layer=(dict(layer=self.error_layer[0],datatype=self.error_layer[1],name='ERROR') if self.error_layer else None),error_rectangles=self.error_rectangles,error2_layer=self.serious_layer_receipt(),error2_rectangles=self.error2_rectangles,error_packages=self.error_packages,discarded_subgrid_fragments=self.discarded_subgrid_fragments)
    def close(self):
        try:
            if not self.stream.closed:self.stream.close()
        finally:
            try:
                self.db.close()
            finally:
                self.temp.cleanup()
