"""Compose the verified OAS segments of a paused batch."""
import gc
import hashlib
import os
from pathlib import Path
import tempfile


def definition(cell):
    """Identity of the simple, package-local shared cells from both writers."""
    parts = []
    for polygon in cell.polygons:
        parts.append((polygon.layer, polygon.datatype, polygon.points.tobytes()))
    labels = sorted((label.layer, label.texttype, label.text, label.origin) for label in cell.labels)
    digest = hashlib.sha256(repr(labels).encode())
    for layer, datatype, coords in sorted(parts):
        digest.update(repr((layer, datatype, len(coords))).encode())
        digest.update(coords)
    return digest.digest()


def compose(segments, destination, stop, *, template_text=None):
    """Keep each package hierarchy and merge the shard roots at TopCell."""
    import gdstk

    combined = None
    cells = {}
    shared = {}
    for index, segment in enumerate(segments):
        if stop.is_set():
            raise InterruptedError('已停止整合封存图纸')
        layout = gdstk.read_oas(segment['stage'])
        roots = [cell for cell in layout.cells if cell.name == 'TopCell']
        if len(roots) != 1:
            raise ValueError('封存图纸必须具有一个 TopCell')
        top = roots[0]
        if combined is None:
            combined = layout
            top_cell = top
            cells = {cell.name: cell for cell in combined.cells}
            for name, cell in cells.items():
                if name.startswith('G_') and not cell.references:
                    shared[name, definition(cell)] = cell
            continue
        if (layout.unit, layout.precision, layout.layer_names) != (combined.unit, combined.precision, combined.layer_names):
            raise ValueError('封存图纸的格点或命名图层与首段不一致')
        replacements = {}
        for cell in layout.cells:
            if cell is top:
                continue
            name = cell.name
            if name.startswith('G_') and not cell.references:
                key = name, definition(cell)
                if key in shared:
                    replacements[name] = shared[key]
                    continue
                shared[key] = cell
            if name in cells:
                if not name.startswith('G_') or name == 'G_TEMPLATE':
                    raise ValueError('封存封装或模板 Cell 冲突：' + name)
                cell.name = f'{name}_S{index + 1}'
                if cell.name in cells:
                    raise ValueError('封存图纸共享 Cell 名称冲突')
            cells[cell.name] = cell
            combined.add(cell)
        for cell in layout.cells:
            for ref in cell.references:
                if ref.cell_name in replacements:
                    ref.cell = replacements[ref.cell_name]
        top_cell.add(*top.polygons, *top.paths, *top.labels)
        top_cell.add(*(ref for ref in top.references if ref.cell_name != 'G_TEMPLATE'))
    if stop.is_set():
        raise InterruptedError('已停止整合封存图纸')
    if template_text:
        template = cells.get('G_TEMPLATE')
        if template is None:
            raise ValueError('封存图纸缺少模板 Cell')
        for label in template.labels:
            label.text = template_text.get(label.text, label.text)
        combined.layer_names = {
            key: tuple(template_text.get(name, name) for name in names)
            for key, names in combined.layer_names.items()
        }
    fd, temp = tempfile.mkstemp(prefix='.resume-', suffix='.oas', dir=destination.parent)
    os.close(fd)
    try:
        combined.write_oas(temp, compression_level=6, validation='crc32')
        with open(temp, 'rb+') as stream:
            os.fsync(stream.fileno())
        os.replace(temp, destination)
    finally:
        Path(temp).unlink(missing_ok=True)


def compose_streamed(segments, destination, stop, level=6, *, template_text=None):
    """Join writer-generated shards one at a time; spool only the top body on disk."""
    import gdstk
    import math
    import numpy as np
    import struct
    import zlib
    from die_shift_studio.oas_stream import placement, polygon_record, real, record_at, sint, string, uint

    template_text = template_text or {}

    def records(cell, names, skip_template=False):
        if cell.paths:
            raise ValueError('封存图纸含有不支持的路径记录')
        for item in (*cell.polygons, *cell.labels, *cell.references):
            if stop.is_set():
                raise InterruptedError('已停止整合封存图纸')
            if item.properties:
                raise ValueError('封存图纸含有未识别的属性记录')
            rep = item.repetition
            offsets = rep.get_offsets() if rep.size else ((0,0),)
            for offset in offsets:
                if isinstance(item,gdstk.Polygon):
                    xy = np.rint((item.points+offset)/dbu).astype(np.int64)
                    yield record_at(polygon_record(item.layer,item.datatype,xy))
                elif isinstance(item,gdstk.Label):
                    x,y = np.rint((np.asarray(item.origin)+offset)/dbu).astype(np.int64)
                    text = template_text.get(item.text, item.text) if cell.name == 'G_TEMPLATE' else item.text
                    yield b'\x13\x5b'+string(text)+uint(item.layer)+uint(item.texttype)+sint(int(x))+sint(int(y))
                else:
                    if skip_template and item.cell_name == 'G_TEMPLATE':
                        continue
                    if item.x_reflection or item.magnification != 1:
                        raise ValueError('封存图纸实例变换超出实测输出约定')
                    yield placement(names[item.cell_name],np.asarray(item.origin)+offset,
                                    math.degrees(item.rotation),dbu)

    def blocks(cell, names, skip_template=False):
        body = bytearray()
        def compress():
            encoder = zlib.compressobj(level,zlib.DEFLATED,-15)
            data = encoder.compress(body)+encoder.flush()
            return b'\x22\0'+uint(len(body))+uint(len(data))+data
        for record in records(cell,names,skip_template):
            body.extend(record)
            if len(body)>=1024**2:
                yield compress()
                body.clear()
        if body:
            yield compress()

    shared = {}
    signature = None
    fd, tmp = tempfile.mkstemp(prefix='.joined-',dir=destination.parent)
    try:
        with os.fdopen(fd,'wb') as out, tempfile.TemporaryFile(dir=destination.parent) as top_body:
            crc = 0
            def emit(data):
                nonlocal crc
                out.write(data)
                crc = zlib.crc32(data,crc)
            for idx,segment in enumerate(segments):
                layout = gdstk.read_oas(segment['stage'])
                current = layout.unit,layout.precision,layout.layer_names
                if signature is None:
                    signature = current
                    dbu = layout.precision/layout.unit
                    emit(b'%SEMI-OASIS\r\n\x01'+string('1.0')+real(1/dbu)+b'\0'*13)
                    for (layer,dtype),names in layout.layer_names.items():
                        for kind,name in enumerate(names):
                            if name:
                                emit(bytes([11+kind])+string(template_text.get(name,name))+b'\x03'+uint(layer)+b'\x03'+uint(dtype))
                elif current != signature:
                    raise ValueError('封存段的图层或单位不一致')
                names = {c.name:c.name for c in layout.cells}
                if template_text and 'G_TEMPLATE' not in names:
                    raise ValueError('封存图纸缺少模板 Cell')
                for cell in layout.cells:
                    if not cell.name.startswith('G_'):
                        continue
                    if cell.references:
                        raise ValueError('封存的公共 Cell 含未识别的下级引用')
                    encoded = list(blocks(cell,names))
                    key = cell.name,hashlib.sha256(b''.join(encoded)).digest()
                    if key not in shared:
                        name = cell.name if cell.name not in shared.values() else f'{cell.name}_S{idx+1}'
                        if name != cell.name and cell.name=='G_TEMPLATE':
                            raise ValueError('封存图纸模板不一致')
                        shared[key] = name
                        emit(b'\x0e'+string(name))
                        for data in encoded:
                            emit(data)
                    names[cell.name] = shared[key]
                for cell in layout.cells:
                    if cell.name.startswith('G_'):
                        continue
                    if cell.name == 'TopCell':
                        for data in blocks(cell,names,idx>0):
                            top_body.write(data)
                    else:
                        emit(b'\x0e'+string(cell.name))
                        for data in blocks(cell,names):
                            emit(data)
                del layout, names
                if (idx + 1) % 4 == 0:
                    gc.collect()
            emit(b'\x0e'+string('TopCell'))
            top_body.seek(0)
            while data := top_body.read(1024**2):
                if stop.is_set():
                    raise InterruptedError('已停止整合封存图纸')
                emit(data)
            emit(b'\x02'+uint(248)+b'\0'*248+b'\x01')
            out.write(struct.pack('<I',crc))
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp,destination)
    finally:
        Path(tmp).unlink(missing_ok=True)
