"""Compose the verified OAS segments of a paused batch."""
import gc
import hashlib
import os
from pathlib import Path
import tempfile


def definition(cell):
    """Identity of package-local shared cells, including nested G_* references."""
    parts = []
    for polygon in cell.polygons:
        parts.append((polygon.layer, polygon.datatype, polygon.points.tobytes()))
    labels = sorted((label.layer, label.texttype, label.text, tuple(label.origin)) for label in cell.labels)
    refs = []
    for ref in cell.references:
        rep = ref.repetition
        rep_key = tuple(map(tuple, rep.get_offsets().tolist())) if rep.size else ()
        refs.append((ref.cell_name, float(ref.origin[0]), float(ref.origin[1]),
                     float(ref.rotation), float(ref.magnification), bool(ref.x_reflection), rep_key))
    refs.sort()
    digest = hashlib.sha256(repr((labels, refs)).encode())
    for layer, datatype, coords in sorted(parts):
        digest.update(repr((layer, datatype, len(coords))).encode())
        digest.update(coords)
    return digest.digest()


def _ordered_g_cells(layout):
    """Return G_* cells in topological order so nested children (e.g., G_VIA_*) precede parents."""
    g_cells = [cell for cell in layout.cells if cell.name.startswith('G_')]
    by_name = {cell.name: cell for cell in g_cells}
    order = []
    state = {}

    def visit(cell):
        st = state.get(cell.name, 0)
        if st == 2:
            return
        if st == 1:
            raise ValueError('封存的公共 Cell 含循环引用')
        state[cell.name] = 1
        for ref in cell.references:
            child = by_name.get(ref.cell_name)
            if child is None:
                raise ValueError('封存的公共 Cell 含未识别的下级引用')
            visit(child)
        state[cell.name] = 2
        order.append(cell)

    for cell in g_cells:
        visit(cell)
    return order


def compose(segments, destination, stop, *, level=3, compact=False, template_text=None, on_progress=None, temp_path=None):
    """Keep each package hierarchy and merge the shard roots at TopCell in native C++ gdstk."""
    import gdstk

    combined = None
    cells = {}
    shared = {}
    incremental = not hasattr(segments, '__len__')
    total_segs = None if incremental else len(segments)
    try:
        for index, segment in enumerate(segments):
            if stop.is_set():
                raise InterruptedError('已停止整合封存图纸')
            if on_progress is not None:
                number = str(index + 1) if incremental else f'{index + 1}/{total_segs}'
                on_progress(f'合图 · 加载并去重第 {number} 段')
            layout = gdstk.read_oas(segment['stage'])
            roots = [cell for cell in layout.cells if cell.name == 'TopCell']
            if len(roots) != 1:
                raise ValueError('封存图纸必须具有一个 TopCell')
            top = roots[0]
            ordered_g = _ordered_g_cells(layout)
            if combined is None:
                combined = layout
                top_cell = top
                cells = {cell.name: cell for cell in combined.cells}
                for cell in ordered_g:
                    shared[cell.name, definition(cell)] = cell
                continue
            if (layout.unit, layout.precision, layout.layer_names) != (combined.unit, combined.precision, combined.layer_names):
                raise ValueError('封存图纸的格点或命名图层与首段不一致')
            replacements = {}
            for cell in ordered_g:
                orig_name = cell.name
                for ref in cell.references:
                    if ref.cell_name in replacements:
                        ref.cell = replacements[ref.cell_name]
                key = orig_name, definition(cell)
                if key in shared:
                    replacements[orig_name] = shared[key]
                    continue
                if orig_name in cells:
                    if orig_name == 'G_TEMPLATE':
                        raise ValueError('封存封装或模板 Cell 冲突：' + orig_name)
                    cell.name = f'{orig_name}_S{index + 1}'
                    if cell.name in cells:
                        raise ValueError('封存图纸共享 Cell 名称冲突')
                shared[key] = cell
                cells[cell.name] = cell
                combined.add(cell)
            for cell in layout.cells:
                if cell is top or cell.name.startswith('G_'):
                    continue
                if cell.name in cells:
                    raise ValueError('封存封装或模板 Cell 冲突：' + cell.name)
                for ref in cell.references:
                    if ref.cell_name in replacements:
                        ref.cell = replacements[ref.cell_name]
                cells[cell.name] = cell
                combined.add(cell)
            for ref in top.references:
                if ref.cell_name in replacements:
                    ref.cell = replacements[ref.cell_name]
            top_cell.add(*top.polygons, *top.paths, *top.labels)
            top_cell.add(*(ref for ref in top.references if ref.cell_name != 'G_TEMPLATE'))
            del layout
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
        if incremental:
            temp = Path(temp_path) if temp_path is not None else destination.with_suffix('.writing.oas')
            total_segs = index + 1
        else:
            fd, temp = tempfile.mkstemp(prefix='.resume-', suffix='.oas', dir=destination.parent)
            os.close(fd)
        try:
            if on_progress is not None:
                on_progress(f'原生高速合图 · 写出最终 OAS（{total_segs} 段，压缩等级 {level}）')
            combined.write_oas(temp, compression_level=level, detect_rectangles=True,
                               detect_trapezoids=False, validation=None)
            from .storage import atomic_replace
            atomic_replace(temp, destination, stop)
        finally:
            try:
                Path(temp).unlink(missing_ok=True)
            except OSError:
                pass
    finally:
        del combined, cells, shared
        gc.collect()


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


def _fast_uint(n, _tbl=_UINT_TABLE):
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


def _fast_sint(n, _stbl=_SINT_TABLE, _utbl=_UINT_TABLE):
    idx = n + _SINT_OFFSET
    if 0 <= idx < 4096:
        val = _stbl[idx]
        if val is not None:
            return val
    u = (-n << 1) | 1 if n < 0 else (n << 1)
    if u < 4096:
        return _utbl[u]
    out = bytearray()
    while u >= 128:
        out.append((u & 127) | 128)
        u >>= 7
    out.append(u)
    return bytes(out)


def _encode_cell_blocks(cell, names, dbu, level, template_text, skip_template=False, stop=None):
    import math
    import numpy as np
    import zlib
    from die_shift_studio.oas_stream import real, string

    if cell.paths:
        raise ValueError('封存图纸含有不支持的路径记录')
    inv_dbu = 1.0 / dbu
    is_template = cell.name == 'G_TEMPLATE'
    body = bytearray()
    out = []
    _uint = _fast_uint
    _sint = _fast_sint
    _utbl = _UINT_TABLE
    poly_hdr_cache = {}
    rect_hdr_cache = {}
    name_str_cache = {}

    def flush():
        encoder = zlib.compressobj(level, zlib.DEFLATED, -15)
        data = encoder.compress(body) + encoder.flush()
        out.append(b'\x22\0' + _uint(len(body)) + _uint(len(data)) + data)
        body.clear()

    def append_polygon(layer, datatype, xy_list):
        n = len(xy_list)
        if n == 4:
            p0, p1, p2, p3 = xy_list
            if ((p0[0] == p1[0] or p0[1] == p1[1]) and (p1[0] == p2[0] or p1[1] == p2[1])
                    and (p2[0] == p3[0] or p2[1] == p3[1]) and (p3[0] == p0[0] or p3[1] == p0[1])):
                xs = (p0[0], p1[0], p2[0], p3[0])
                ys = (p0[1], p1[1], p2[1], p3[1])
                xmin, xmax = min(xs), max(xs)
                ymin, ymax = min(ys), max(ys)
                if (xmin < xmax and ymin < ymax
                        and {(p0[0], p0[1]), (p1[0], p1[1]), (p2[0], p2[1]), (p3[0], p3[1])}
                        == {(xmin, ymin), (xmax, ymin), (xmax, ymax), (xmin, ymax)}):
                    key = (layer, datatype)
                    rh = rect_hdr_cache.get(key)
                    if rh is None:
                        rh = b'\x14\x7b' + _uint(layer) + _uint(datatype)
                        rect_hdr_cache[key] = rh
                    body.extend(rh)
                    body.extend(_uint(xmax - xmin))
                    body.extend(_uint(ymax - ymin))
                    body.extend(_sint(xmin))
                    body.extend(_sint(ymin))
                    return
        key = (layer, datatype)
        ph = poly_hdr_cache.get(key)
        if ph is None:
            ph = b'\x15\x3b' + _uint(layer) + _uint(datatype) + b'\x04'
            poly_hdr_cache[key] = ph
        body.extend(ph)
        body.extend(_uint(n - 1))
        px, py = xy_list[0]
        x0, y0 = px, py
        for idx in range(1, n):
            nx, ny = xy_list[idx]
            dx = nx - px
            dy = ny - py
            px, py = nx, ny
            ux = (-dx << 2) | 3 if dx < 0 else (dx << 2) | 1
            body.extend(_utbl[ux] if ux < 4096 else _uint(ux))
            body.extend(_sint(dy))
        body.extend(_sint(x0))
        body.extend(_sint(y0))

    if stop is not None and stop.is_set():
        raise InterruptedError('已停止整合封存图纸')

    for poly in cell.polygons:
        if poly.properties:
            raise ValueError('封存图纸含有未识别的属性记录')
        rep = poly.repetition
        if not rep.size:
            xy_list = np.rint(poly.points * inv_dbu).astype(np.int64).tolist()
            append_polygon(poly.layer, poly.datatype, xy_list)
            if len(body) >= 1024**2:
                flush()
        else:
            pts = poly.points
            for offset in rep.get_offsets():
                xy_list = np.rint((pts + offset) * inv_dbu).astype(np.int64).tolist()
                append_polygon(poly.layer, poly.datatype, xy_list)
                if len(body) >= 1024**2:
                    flush()

    for label in cell.labels:
        if label.properties:
            raise ValueError('封存图纸含有未识别的属性记录')
        text = template_text.get(label.text, label.text) if is_template else label.text
        prefix = b'\x13\x5b' + string(text) + _uint(label.layer) + _uint(label.texttype)
        rep = label.repetition
        if not rep.size:
            x, y = round(label.origin[0] * inv_dbu), round(label.origin[1] * inv_dbu)
            body.extend(prefix)
            body.extend(_sint(x))
            body.extend(_sint(y))
            if len(body) >= 1024**2:
                flush()
        else:
            ox, oy = float(label.origin[0]), float(label.origin[1])
            for offset in rep.get_offsets():
                x, y = round((ox + float(offset[0])) * inv_dbu), round((oy + float(offset[1])) * inv_dbu)
                body.extend(prefix)
                body.extend(_sint(x))
                body.extend(_sint(y))
                if len(body) >= 1024**2:
                    flush()

    for ref in cell.references:
        if ref.properties:
            raise ValueError('封存图纸含有未识别的属性记录')
        if skip_template and ref.cell_name == 'G_TEMPLATE':
            continue
        if ref.x_reflection or ref.magnification != 1:
            raise ValueError('封存图纸实例变换超出实测输出约定')
        target_name = names[ref.cell_name]
        name_bytes = name_str_cache.get(target_name)
        if name_bytes is None:
            name_bytes = string(target_name)
            name_str_cache[target_name] = name_bytes
        rot = ref.rotation
        prefix = (b'\x12\xb2' + name_bytes + real(math.degrees(rot))) if rot else (b'\x11\xb0' + name_bytes)
        ox, oy = float(ref.origin[0]), float(ref.origin[1])
        rep = ref.repetition
        if not rep.size:
            body.extend(prefix)
            body.extend(_sint(round(ox * inv_dbu)))
            body.extend(_sint(round(oy * inv_dbu)))
            if len(body) >= 1024**2:
                flush()
        else:
            for offset in rep.get_offsets():
                body.extend(prefix)
                body.extend(_sint(round((ox + float(offset[0])) * inv_dbu)))
                body.extend(_sint(round((oy + float(offset[1])) * inv_dbu)))
                if len(body) >= 1024**2:
                    flush()

    if body:
        flush()
    return out


def _encode_segment_worker(stage_path, idx, level, template_text):
    """Pre-encode one OAS shard in a worker process so polygon encoding and zlib run in parallel."""
    import gdstk

    layout = gdstk.read_oas(stage_path)
    signature = (layout.unit, layout.precision, layout.layer_names)
    dbu = layout.precision / layout.unit
    names = {c.name: c.name for c in layout.cells}
    if template_text and 'G_TEMPLATE' not in names:
        raise ValueError('封存图纸缺少模板 Cell')

    g_cells = []
    for cell in _ordered_g_cells(layout):
        encoded = _encode_cell_blocks(cell, names, dbu, level, template_text)
        digest = hashlib.sha256(b''.join(encoded)).digest()
        g_cells.append((cell.name, digest, encoded))

    other_cells = []
    top_blocks = []
    for cell in layout.cells:
        if cell.name.startswith('G_'):
            continue
        if cell.name == 'TopCell':
            top_blocks = _encode_cell_blocks(cell, names, dbu, level, template_text, skip_template=(idx > 0))
        else:
            other_cells.append((cell.name, _encode_cell_blocks(cell, names, dbu, level, template_text)))

    del layout, names
    return signature, g_cells, other_cells, top_blocks


def compose_streamed(segments, destination, stop, level=6, *, template_text=None, on_progress=None, workers=0, memory_mb=0):
    """Join writer-generated shards with bounded parallel encoding; spool only the top body on disk."""
    from concurrent.futures import ProcessPoolExecutor
    from concurrent.futures.process import BrokenProcessPool
    import gdstk
    import math
    import multiprocessing
    import struct
    import sys
    import zlib
    from die_shift_studio.oas_stream import real, string, uint
    from die_shift_studio.resources import effective_resource_quota, resource_profile

    template_text = template_text or {}
    profile = resource_profile()
    cpu = profile['cpu']
    quota_w, quota_mb = effective_resource_quota(workers=workers, memory_mb=memory_mb)
    largest = max((Path(s['stage']).stat().st_size for s in segments), default=0)
    per_worker = max(192, math.ceil(largest * 24 / 1024**2))
    avail_mb = profile['available_memory_mb']
    eff_mem_mb = min(avail_mb, quota_mb) if quota_mb else avail_mb
    mem_cap = max(1, int(eff_mem_mb * .45) // per_worker)
    cpu_cap = max(1, cpu - 2 if cpu >= 6 else cpu - 1)
    if quota_w:
        cpu_cap = max(1, min(cpu_cap, quota_w))
    max_workers = max(1, min(4, cpu_cap, mem_cap, len(segments)))
    if getattr(sys, 'frozen', False):
        max_workers = min(max_workers, 3)
    use_pool = len(segments) >= 4 and max_workers >= 2

    def encode_local(idx, stage_path, shared_map):
        layout = gdstk.read_oas(stage_path)
        current = layout.unit, layout.precision, layout.layer_names
        dbu = layout.precision / layout.unit
        names = {c.name: c.name for c in layout.cells}
        if template_text and 'G_TEMPLATE' not in names:
            raise ValueError('封存图纸缺少模板 Cell')
        g_out = []
        for cell in _ordered_g_cells(layout):
            encoded = _encode_cell_blocks(cell, names, dbu, level, template_text, stop=stop)
            key = cell.name, hashlib.sha256(b''.join(encoded)).digest()
            if key not in shared_map:
                name = cell.name if cell.name not in shared_map.values() else f'{cell.name}_S{idx + 1}'
                if name != cell.name and cell.name == 'G_TEMPLATE':
                    raise ValueError('封存图纸模板不一致')
                shared_map[key] = name
                g_out.append((name, encoded))
            names[cell.name] = shared_map[key]
        other_out = []
        top_out = []
        for cell in layout.cells:
            if cell.name.startswith('G_'):
                continue
            if cell.name == 'TopCell':
                top_out = _encode_cell_blocks(cell, names, dbu, level, template_text, skip_template=(idx > 0), stop=stop)
            else:
                other_out.append((cell.name, _encode_cell_blocks(cell, names, dbu, level, template_text, stop=stop)))
        del layout, names
        return current, g_out, other_out, top_out

    shared = {}
    signature = None
    fd, tmp = tempfile.mkstemp(prefix='.joined-', dir=destination.parent)
    try:
        with os.fdopen(fd, 'wb', buffering=4 * 1024 * 1024) as out, tempfile.TemporaryFile(dir=destination.parent, buffering=4 * 1024 * 1024) as top_body:
            def emit(data):
                out.write(data)

            def emit_header(sig):
                unit, precision, layer_names = sig
                dbu = precision / unit
                emit(b'%SEMI-OASIS\r\n\x01' + string('1.0') + real(1 / dbu) + b'\0' * 13)
                for (layer, dtype), lnames in layer_names.items():
                    for kind, name in enumerate(lnames):
                        if name:
                            emit(bytes([11 + kind]) + string(template_text.get(name, name)) + b'\x03' + uint(layer) + b'\x03' + uint(dtype))

            def write_segment_data(idx, stage_path, preencoded=None):
                nonlocal signature
                if stop.is_set():
                    raise InterruptedError('已停止整合封存图纸')
                if preencoded is not None:
                    current, g_cells, other_cells, top_blocks = preencoded
                    if signature is None:
                        signature = current
                        emit_header(signature)
                    elif current != signature:
                        raise ValueError('封存段的图层或单位不一致')
                    existing_names = set(shared.values())
                    needs_local = False
                    for gname, digest, _ in g_cells:
                        key = gname, digest
                        if key in shared:
                            if shared[key] != gname:
                                needs_local = True
                                break
                        elif gname in existing_names:
                            needs_local = True
                            break
                    if not needs_local:
                        for gname, digest, encoded in g_cells:
                            key = gname, digest
                            if key not in shared:
                                shared[key] = gname
                                emit(b'\x0e' + string(gname))
                                for data in encoded:
                                    emit(data)
                        for cname, encoded in other_cells:
                            emit(b'\x0e' + string(cname))
                            for data in encoded:
                                emit(data)
                        for data in top_blocks:
                            top_body.write(data)
                        return
                    # Rare case: a G_* cell collided with a different definition in an earlier segment;
                    # re-encode this segment locally with topological rename resolution.

                current, g_out, other_out, top_out = encode_local(idx, stage_path, shared)
                if signature is None:
                    signature = current
                    emit_header(signature)
                elif current != signature:
                    raise ValueError('封存段的图层或单位不一致')
                for name, encoded in g_out:
                    emit(b'\x0e' + string(name))
                    for data in encoded:
                        emit(data)
                for cname, encoded in other_out:
                    emit(b'\x0e' + string(cname))
                    for data in encoded:
                        emit(data)
                for data in top_out:
                    top_body.write(data)

            written_idx = 0
            if use_pool:
                from die_shift_studio.worker_health import (
                    PoolWatch, clear_pyinstaller_reset_env, init_spawn_worker,
                    register_pool, stop_pool, unregister_pool,
                )
                from concurrent.futures import wait
                clear_pyinstaller_reset_env()
                ctx = multiprocessing.get_context('spawn')
                window = max_workers * 2
                pool = register_pool(ProcessPoolExecutor(
                    max_workers=max_workers,
                    mp_context=ctx,
                    initializer=init_spawn_worker,
                ))
                pool_ok = False
                pool_stopped = False
                try:
                    futures = {}
                    next_submit = 0
                    while next_submit < min(window, len(segments)):
                        futures[next_submit] = pool.submit(
                            _encode_segment_worker, segments[next_submit]['stage'], next_submit, level, template_text
                        )
                        next_submit += 1
                    for idx in range(len(segments)):
                        if stop.is_set():
                            pool_stopped = True
                            stop_pool(pool)
                            raise InterruptedError('已停止整合封存图纸')
                        future = futures.pop(idx)
                        watch = PoolWatch(label='流式并行合图进程')
                        while not wait([future], timeout=.25).done:
                            if stop.is_set():
                                pool_stopped = True
                                stop_pool(pool)
                                raise InterruptedError('已停止合图')
                            watch.check(pool, on_progress or (lambda _: None))
                        preencoded = future.result()
                        if next_submit < len(segments):
                            futures[next_submit] = pool.submit(
                                _encode_segment_worker, segments[next_submit]['stage'], next_submit, level, template_text
                            )
                            next_submit += 1
                        write_segment_data(idx, segments[idx]['stage'], preencoded)
                        written_idx = idx + 1
                        if on_progress is not None:
                            on_progress(f'流式并行合图 · 已写入 {written_idx}/{len(segments)} 段（{max_workers} 并发）')
                        del preencoded
                        if written_idx % 8 == 0:
                            gc.collect()
                    pool_ok = True
                except InterruptedError:
                    pool_stopped = True
                    stop_pool(pool)
                    raise
                except (BrokenProcessPool, TimeoutError, MemoryError, OSError) as exc:
                    pool_stopped = True
                    stop_pool(pool)
                    if on_progress:
                        on_progress(f'并行编码中断（{exc}），从第 {written_idx+1} 段切换到单路合图')
                finally:
                    if pool_ok:
                        unregister_pool(pool)
                        pool.shutdown(wait=True, cancel_futures=False)
                    elif not pool_stopped:
                        stop_pool(pool)
                    gc.collect()
            for idx in range(written_idx, len(segments)):
                write_segment_data(idx, segments[idx]['stage'])
                if on_progress is not None:
                    on_progress(f'流式合图 · 已写入 {idx + 1}/{len(segments)} 段')
                if (idx + 1) % 4 == 0:
                    gc.collect()

            if on_progress is not None:
                on_progress('流式合图 · 写入 TopCell 并完成封口')
            emit(b'\x0e' + string('TopCell'))
            top_body.seek(0)
            while data := top_body.read(4 * 1024 * 1024):
                if stop.is_set():
                    raise InterruptedError('已停止整合封存图纸')
                emit(data)
            # START has offset-flag=0, so SEMI P39 END (validation_scheme=0) is 1+2+252+1 = 256 bytes.
            emit(b'\x02' + uint(252) + b'\0' * 252 + b'\x00')
            out.flush()
        from .storage import atomic_replace
        atomic_replace(tmp, destination, stop)
    finally:
        try:
            Path(tmp).unlink(missing_ok=True)
        except OSError:
            pass


def _incremental_writer_main(destination, level, template_text, cmd_q, ack_q, cancel_ev):
    """Dedicated background process that polishes (if requested) and streams sealed segments into the final OAS."""
    from die_shift_studio.worker_health import pin_worker_blas_threads
    pin_worker_blas_threads()
    import gdstk
    import struct
    import zlib
    from die_shift_studio.oas_stream import real, string, uint
    from .storage import file_stamp
    from .result_geometry import rewrite

    destination = Path(destination)
    template_text = template_text or {}
    shared = {}
    signature = None
    fd, tmp = tempfile.mkstemp(prefix='.inc-joined-', dir=destination.parent)
    out = os.fdopen(fd, 'wb', buffering=4 * 1024 * 1024)
    top_body = tempfile.TemporaryFile(dir=destination.parent, buffering=4 * 1024 * 1024)
    finished = False

    def emit(data):
        out.write(data)

    try:
        while True:
            cmd = cmd_q.get()
            if cmd is None or cmd[0] == 'abort':
                return
            if cmd[0] == 'append':
                _, idx, stage_path, polish_args = cmd
                opt_digest = None
                layout = None
                if polish_args is not None:
                    layout = rewrite(*polish_args[:8], cancel_ev,
                                     via_layers=polish_args[8] if len(polish_args) > 8 else (),
                                     return_layout=True)
                    target = Path(polish_args[1])
                    if not target.is_file() or target.stat().st_size <= 0:
                        raise ValueError('后台整理后 OAS 文件缺失或为空')
                    opt_digest = file_stamp(target)
                    stage_path = str(target)
                if cancel_ev.is_set():
                    raise InterruptedError('已停止阶段性写入')
                if layout is None:
                    layout = gdstk.read_oas(stage_path)
                current = (layout.unit, layout.precision, layout.layer_names)
                if signature is None:
                    signature = current
                    dbu = layout.precision / layout.unit
                    emit(b'%SEMI-OASIS\r\n\x01' + string('1.0') + real(1 / dbu) + b'\0' * 13)
                    for (layer, dtype), lnames in layout.layer_names.items():
                        for kind, name in enumerate(lnames):
                            if name:
                                emit(bytes([11 + kind]) + string(template_text.get(name, name)) + b'\x03' + uint(layer) + b'\x03' + uint(dtype))
                elif current != signature:
                    raise ValueError('封存段的图层或单位不一致')
                dbu = layout.precision / layout.unit
                names = {c.name: c.name for c in layout.cells}
                if template_text and 'G_TEMPLATE' not in names:
                    raise ValueError('封存图纸缺少模板 Cell')
                for cell in _ordered_g_cells(layout):
                    encoded = _encode_cell_blocks(cell, names, dbu, level, template_text, stop=cancel_ev)
                    key = cell.name, hashlib.sha256(b''.join(encoded)).digest()
                    if key not in shared:
                        assigned = cell.name if cell.name not in shared.values() else f'{cell.name}_S{idx + 1}'
                        if assigned != cell.name and cell.name == 'G_TEMPLATE':
                            raise ValueError('封存图纸模板不一致')
                        shared[key] = assigned
                        emit(b'\x0e' + string(assigned))
                        for data in encoded:
                            emit(data)
                    names[cell.name] = shared[key]
                for cell in layout.cells:
                    if cell.name.startswith('G_'):
                        continue
                    if cell.name == 'TopCell':
                        for data in _encode_cell_blocks(cell, names, dbu, level, template_text, skip_template=(idx > 0), stop=cancel_ev):
                            top_body.write(data)
                    else:
                        emit(b'\x0e' + string(cell.name))
                        for data in _encode_cell_blocks(cell, names, dbu, level, template_text, stop=cancel_ev):
                            emit(data)
                del layout, names
                if (idx + 1) % 4 == 0:
                    gc.collect()
                ack_q.put(('appended', idx, opt_digest, stage_path))
            elif cmd[0] == 'finish':
                if signature is None:
                    raise ValueError('没有可写入的封存段')
                emit(b'\x0e' + string('TopCell'))
                top_body.seek(0)
                while data := top_body.read(4 * 1024 * 1024):
                    if cancel_ev.is_set():
                        raise InterruptedError('已停止整合封存图纸')
                    emit(data)
                emit(b'\x02' + uint(252) + b'\0' * 252 + b'\x00')
                out.flush()
                out.close()
                top_body.close()
                from .storage import atomic_replace
                atomic_replace(tmp, destination, cancel_ev)
                finished = True
                ack_q.put(('finished', str(destination)))
                return
    except Exception as exc:
        ack_q.put(('error', type(exc).__name__, str(exc)))
    finally:
        if not finished:
            try:
                out.close()
            except Exception:
                pass
            try:
                top_body.close()
            except Exception:
                pass
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass


class IncrementalOasWriter:
    """Single dedicated background process that incrementally writes sealed shards into the final OAS."""
    def __init__(self, destination, level=3, template_text=None):
        import multiprocessing
        self.destination = Path(destination)
        self.level = level
        self.template_text = template_text or {}
        self._ctx = multiprocessing.get_context('spawn')
        self._cmd_q = self._ctx.Queue()
        self._ack_q = self._ctx.Queue()
        self._cancel = self._ctx.Event()
        self._proc = None
        self.pending_count = 0
        self.appended_indices = set()
        self.failed = False
        self.error_message = ''

    def start(self):
        if self._proc is not None or self.failed:
            return not self.failed
        try:
            from die_shift_studio.worker_health import clear_pyinstaller_reset_env, register_process
            clear_pyinstaller_reset_env()
            self.destination.parent.mkdir(parents=True, exist_ok=True)
            self._proc = register_process(self._ctx.Process(
                target=_incremental_writer_main,
                args=(str(self.destination), self.level, self.template_text, self._cmd_q, self._ack_q, self._cancel),
                name='rda-oas-writer',
                daemon=True,
            ))
            self._proc.start()
            return True
        except Exception as exc:
            self.failed = True
            self.error_message = str(exc)
            return False

    def submit_segment(self, idx, stage_path, polish_args=None):
        if self.failed or not self.start():
            return False
        self._cmd_q.put(('append', idx, str(stage_path), polish_args))
        self.pending_count += 1
        return True

    def drain_acks(self):
        """Non-blocking drain of completed segment acknowledgements."""
        import queue
        acks = []
        while True:
            try:
                msg = self._ack_q.get_nowait()
            except queue.Empty:
                break
            if msg[0] == 'appended':
                _, idx, opt_digest, final_stage = msg
                self.pending_count = max(0, self.pending_count - 1)
                self.appended_indices.add(idx)
                acks.append((idx, opt_digest, final_stage))
            elif msg[0] == 'error':
                self.failed = True
                self.error_message = f'{msg[1]}: {msg[2]}'
                self.close(abort=True)
                break
        if self._proc is not None and not self._proc.is_alive() and self.pending_count > 0 and not self.failed:
            self.failed = True
            self.error_message = f'后台写图进程意外退出（exitcode={self._proc.exitcode}）'
            self.close(abort=True)
        return acks

    def finish(self, stop=None, on_ack=None, on_progress=None, total_segments=0):
        """Wait for all queued segments and finalize the OAS file."""
        import queue
        if self.failed or self._proc is None:
            return None
        self._cmd_q.put(('finish',))
        while True:
            if stop is not None and stop.is_set():
                self.close(abort=True)
                raise InterruptedError('已停止整合封存图纸')
            try:
                msg = self._ack_q.get(timeout=.25)
            except queue.Empty:
                if not self._proc.is_alive():
                    self.failed = True
                    self.error_message = f'后台写图进程提前退出（exitcode={self._proc.exitcode}）'
                    self.close(abort=True)
                    return None
                continue
            if msg[0] == 'appended':
                _, idx, opt_digest, final_stage = msg
                self.pending_count = max(0, self.pending_count - 1)
                self.appended_indices.add(idx)
                if on_ack:
                    on_ack(idx, opt_digest, final_stage)
                if on_progress is not None:
                    total = total_segments or (len(self.appended_indices) + self.pending_count)
                    on_progress(f'阶段性合图 · 已写入 {len(self.appended_indices)}/{total} 段')
            elif msg[0] == 'finished':
                if on_progress is not None:
                    on_progress('阶段性合图 · 最终 OAS 写入完成')
                self.close(abort=False)
                return Path(msg[1])
            elif msg[0] == 'error':
                self.failed = True
                self.error_message = f'{msg[1]}: {msg[2]}'
                self.close(abort=True)
                return None

    def close(self, *, abort=False):
        from die_shift_studio.worker_health import terminate_process_tree, unregister_process
        if abort:
            self._cancel.set()
            try:
                self._cmd_q.put_nowait(('abort',))
            except Exception:
                pass
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            unregister_process(proc)
            try:
                proc.join(timeout=5 if abort else 15)
                if proc.is_alive():
                    terminate_process_tree(proc.pid, grace_seconds=0.5, wait_seconds=2.5)
                    proc.join(timeout=2)
            except Exception:
                pass
        for channel in (self._cmd_q, self._ack_q):
            try:
                channel.cancel_join_thread()
                channel.close()
            except Exception:
                pass


def _native_join_worker(commands, replies, stop, destination, level, compact, template_text, temp_path=None):
    """Read each verified segment once, retaining the native layout until finalization."""
    from die_shift_studio.worker_health import pin_worker_blas_threads
    pin_worker_blas_threads()
    def segments():
        while True:
            path = commands.get()
            if path is None:
                return
            yield {'stage': path}
            replies.put(('loaded', path))

    try:
        compose(segments(), destination, stop, level=level, compact=compact,
                template_text=template_text, on_progress=lambda text: replies.put(('phase', text)),
                temp_path=temp_path)
        replies.put(('done', None))
    except Exception as exc:
        replies.put(('error', f'{type(exc).__name__} · {exc}'))


class NativeJoin:
    """An optional, single-owner native merger. Sealed files remain the recovery source."""
    def __init__(self, destination, options, template_text):
        import multiprocessing
        import time
        import uuid

        from die_shift_studio.worker_health import clear_pyinstaller_reset_env, register_process
        clear_pyinstaller_reset_env()
        ctx = multiprocessing.get_context('spawn')
        self.commands = ctx.Queue()
        self.replies = ctx.Queue()
        self.stop = ctx.Event()
        self.destination = Path(destination)
        self.writing_path = self.destination.with_name(f'.{self.destination.name}.{uuid.uuid4().hex[:8]}.writing.oas')
        self.submitted = []
        self.loaded = 0
        self.changed = time.monotonic()
        self.size = 0
        self.phase = ''
        compact = options.get('compact', False)
        self.process = register_process(ctx.Process(target=_native_join_worker, args=(
            self.commands, self.replies, self.stop, self.destination,
            options.get('level', 6) if compact else 3, compact, template_text, str(self.writing_path)),
            daemon=True))
        self.process.start()

    def append(self, path, digest):
        import time
        if self.loaded == len(self.submitted):
            self.changed = time.monotonic()
        self.commands.put(str(path))
        self.submitted.append((str(path), digest))

    def poll(self, *, finishing=False):
        import queue
        import time
        from die_shift_studio.worker_health import STALL_SECONDS

        while True:
            try:
                kind, text = self.replies.get(timeout=.1 if finishing else 0)
            except queue.Empty:
                break
            self.changed = time.monotonic()
            if kind == 'loaded':
                self.loaded += 1
            elif kind == 'phase':
                self.phase = text
                if finishing:
                    break
            elif kind == 'done':
                return True
            elif kind == 'error':
                raise RuntimeError(text)
        if not self.process.is_alive():
            raise RuntimeError(f'合图进程退出，退出码 {self.process.exitcode}')
        if finishing:
            try:
                size = self.writing_path.stat().st_size
            except FileNotFoundError:
                size = 0
            if size != self.size:
                self.size = size
                self.changed = time.monotonic()
        if (finishing or self.loaded < len(self.submitted)) and time.monotonic() - self.changed > STALL_SECONDS:
            raise TimeoutError('合图子进程长时间没有读入新段或写入新数据')
        return False

    def finish(self, stop, progress):
        import time

        self.commands.put(None)
        self.changed = time.monotonic()
        last = 0
        while not self.poll(finishing=True):
            if stop.is_set():
                raise InterruptedError('已停止合图')
            if time.monotonic() - last >= 2:
                last = time.monotonic()
                progress(f'已合入 {self.loaded}/{len(self.submitted)} 段 · 已写 {self.size / 1024**2:.1f} MB · {self.phase}')
        return self.destination

    def close(self):
        from die_shift_studio.worker_health import terminate_process_tree, unregister_process
        self.stop.set()
        unregister_process(self.process)
        if self.process.is_alive():
            try:
                self.commands.put_nowait(None)
            except Exception:
                pass
            self.process.join(1.5)
        if self.process.is_alive():
            terminate_process_tree(self.process.pid, grace_seconds=0.5, wait_seconds=2.5)
            self.process.join(3)
        for channel in (self.commands, self.replies):
            try:
                channel.cancel_join_thread()
                channel.close()
            except Exception:
                pass
        try:
            self.writing_path.unlink(missing_ok=True)
        except OSError:
            pass


class _CBlockUnsupported(Exception):
    """Raised when a segment contains OASIS entities requiring native compose fallback."""


def _read_oas_uint(buf, pos):
    val = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7f) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _extract_gdstk_cblocks(raw):
    """Parse a gdstk polygon-only OASIS byte buffer and return {cell_name: raw_cblock_bytes}."""
    if len(raw) < 14 or raw[:13] != b'%SEMI-OASIS\r\n' or raw[13] != 1:
        raise _CBlockUnsupported('非标准 OASIS 头部')
    pos = 14
    ln, pos = _read_oas_uint(raw, pos)
    pos += ln  # version string
    rtype = raw[pos]
    pos += 1
    if rtype in (0, 1):
        _, pos = _read_oas_uint(raw, pos)
    elif rtype in (2, 3):
        _, pos = _read_oas_uint(raw, pos)
        _, pos = _read_oas_uint(raw, pos)
    elif rtype == 6:
        pos += 4
    elif rtype == 7:
        pos += 8
    else:
        raise _CBlockUnsupported(f'不支持的 START 实数类型 {rtype}')
    flag, pos = _read_oas_uint(raw, pos)
    if flag == 0:
        for _ in range(12):
            _, pos = _read_oas_uint(raw, pos)
    cells_by_idx = {}
    cells_by_name = {}
    cur_idx = None
    cur_name = None
    cell_names = []
    while pos < len(raw):
        rec_start = pos
        rec = raw[pos]
        pos += 1
        if rec == 2:  # END
            break
        if rec == 13:  # CELL by index
            cur_idx, pos = _read_oas_uint(raw, pos)
            cur_name = None
            cells_by_idx.setdefault(cur_idx, [])
        elif rec == 14:  # CELL by name
            ln, pos = _read_oas_uint(raw, pos)
            cur_name = raw[pos:pos + ln].decode('utf-8')
            pos += ln
            cur_idx = None
            cells_by_name.setdefault(cur_name, [])
        elif rec == 34:  # CBLOCK
            _, pos = _read_oas_uint(raw, pos)
            _, pos = _read_oas_uint(raw, pos)
            clen, pos = _read_oas_uint(raw, pos)
            pos += clen
            chunk = raw[rec_start:pos]
            if cur_idx is not None:
                cells_by_idx[cur_idx].append(chunk)
            elif cur_name is not None:
                cells_by_name[cur_name].append(chunk)
            else:
                raise _CBlockUnsupported('CBLOCK 出现在 CELL 之前')
        elif rec == 3:  # CELLNAME implicit
            ln, pos = _read_oas_uint(raw, pos)
            cell_names.append(raw[pos:pos + ln].decode('utf-8'))
            pos += ln
        elif rec == 4:  # CELLNAME explicit
            ln, pos = _read_oas_uint(raw, pos)
            name = raw[pos:pos + ln].decode('utf-8')
            pos += ln
            idx, pos = _read_oas_uint(raw, pos)
            while len(cell_names) <= idx:
                cell_names.append(None)
            cell_names[idx] = name
        elif rec in (5, 7, 9):  # TEXTSTRING / PROPNAME / PROPSTRING implicit
            ln, pos = _read_oas_uint(raw, pos)
            pos += ln
        elif rec in (6, 8, 10):  # TEXTSTRING / PROPNAME / PROPSTRING explicit
            ln, pos = _read_oas_uint(raw, pos)
            pos += ln
            _, pos = _read_oas_uint(raw, pos)
        elif rec in (11, 12):  # LAYERNAME (geometry / text): string + 2 intervals
            ln, pos = _read_oas_uint(raw, pos)
            pos += ln
            for _ in range(2):
                itype, pos = _read_oas_uint(raw, pos)
                if itype in (1, 2, 4):
                    _, pos = _read_oas_uint(raw, pos)
                elif itype == 3:
                    _, pos = _read_oas_uint(raw, pos)
                    _, pos = _read_oas_uint(raw, pos)
                elif itype != 0:
                    raise _CBlockUnsupported(f'不支持的 LAYERNAME 区间类型 {itype}')
        else:
            raise _CBlockUnsupported(f'不支持的顶层记录 {rec}')
    result = {name: b''.join(chunks) for name, chunks in cells_by_name.items()}
    for idx, chunks in cells_by_idx.items():
        if idx >= len(cell_names) or cell_names[idx] is None:
            raise _CBlockUnsupported(f'缺失 CELLNAME 索引 {idx}')
        result[cell_names[idx]] = b''.join(chunks)
    return result


def _pack_segment_cblocks(stage_path, level, compact, template_text=None):
    """Compress all cell polygons in one segment via C++ gdstk into relocatable OASIS CBLOCKs."""
    import gdstk

    template_text = template_text or {}
    layout = gdstk.read_oas(stage_path)
    roots = [cell for cell in layout.cells if cell.name == 'TopCell']
    if len(roots) != 1:
        raise ValueError('封存图纸必须具有一个 TopCell')
    top = roots[0]
    signature = (layout.unit, layout.precision, layout.layer_names)
    if template_text and not any(cell.name == 'G_TEMPLATE' for cell in layout.cells):
        raise ValueError('封存图纸缺少模板 Cell')

    ordered_g = _ordered_g_cells(layout)
    g_defs = {cell.name: definition(cell) for cell in ordered_g}

    cell_refs = {}
    cell_labels = {}
    has_polys = set()
    for cell in layout.cells:
        if cell.paths:
            raise _CBlockUnsupported('含路径记录')
        for poly in cell.polygons:
            if poly.properties:
                raise _CBlockUnsupported('多边形含属性记录')
        refs = []
        for ref in cell.references:
            if ref.properties:
                raise _CBlockUnsupported('引用含属性记录')
            if ref.x_reflection or ref.magnification != 1:
                raise _CBlockUnsupported('引用含镜像或缩放')
            rep = ref.repetition
            offsets = tuple((float(dx), float(dy)) for dx, dy in rep.get_offsets()) if rep.size else None
            refs.append((ref.cell_name, float(ref.origin[0]), float(ref.origin[1]), float(ref.rotation), offsets))
        labels = []
        is_template = cell.name == 'G_TEMPLATE'
        for label in cell.labels:
            if label.properties:
                raise _CBlockUnsupported('文本含属性记录')
            text = template_text.get(label.text, label.text) if is_template else label.text
            rep = label.repetition
            offsets = tuple((float(dx), float(dy)) for dx, dy in rep.get_offsets()) if rep.size else None
            labels.append((text, int(label.layer), int(label.texttype),
                           float(label.origin[0]), float(label.origin[1]), offsets))
        cell_refs[cell.name] = tuple(refs)
        cell_labels[cell.name] = tuple(labels)
        if cell.polygons:
            has_polys.add(cell.name)

    # Strip references and labels IN-PLACE (zero polygon copies) so C++ gdstk emits
    # pure index-independent polygon/rectangle/trapezoid CBLOCKs for every cell!
    for cell in list(layout.cells):
        if cell.references:
            cell.remove(*cell.references)
        if cell.labels:
            cell.remove(*cell.labels)
        if cell.name not in has_polys:
            layout.remove(cell)

    cblocks = {}
    if layout.cells:
        fd, tmp = tempfile.mkstemp(prefix='.cblk-', suffix='.oas', dir=Path(stage_path).parent)
        os.close(fd)
        try:
            layout.write_oas(tmp, compression_level=level, detect_rectangles=True,
                             detect_trapezoids=False, validation=None)
            cblocks = _extract_gdstk_cblocks(Path(tmp).read_bytes())
        finally:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass

    g_entries = [
        (cell.name, g_defs[cell.name], cblocks.get(cell.name, b''), cell_refs[cell.name], cell_labels[cell.name])
        for cell in ordered_g
    ]
    g_names = {cell.name for cell in ordered_g}
    pkg_entries = [
        (name, cblocks.get(name, b''), cell_refs[name], cell_labels[name])
        for name in cell_refs if name != 'TopCell' and name not in g_names
    ]
    top_entry = (cblocks.get('TopCell', b''), cell_refs['TopCell'], cell_labels['TopCell'])
    del layout
    return signature, g_entries, pkg_entries, top_entry


def _encode_refs_labels_bytes(refs, labels, name_map, inv_dbu, *, skip_template=False):
    import math
    from die_shift_studio.oas_stream import real, string

    body = bytearray()
    _uint = _fast_uint
    _sint = _fast_sint
    name_cache = {}
    for text, layer, texttype, ox, oy, offsets in labels:
        prefix = b'\x13\x5b' + string(text) + _uint(layer) + _uint(texttype)
        if offsets is None:
            body.extend(prefix)
            body.extend(_sint(round(ox * inv_dbu)))
            body.extend(_sint(round(oy * inv_dbu)))
        else:
            for dx, dy in offsets:
                body.extend(prefix)
                body.extend(_sint(round((ox + dx) * inv_dbu)))
                body.extend(_sint(round((oy + dy) * inv_dbu)))
    for cell_name, ox, oy, rot, offsets in refs:
        if skip_template and cell_name == 'G_TEMPLATE':
            continue
        target = name_map.get(cell_name, cell_name)
        nbytes = name_cache.get(target)
        if nbytes is None:
            nbytes = string(target)
            name_cache[target] = nbytes
        prefix = (b'\x12\xb2' + nbytes + real(math.degrees(rot))) if rot else (b'\x11\xb0' + nbytes)
        if offsets is None:
            body.extend(prefix)
            body.extend(_sint(round(ox * inv_dbu)))
            body.extend(_sint(round(oy * inv_dbu)))
        else:
            for dx, dy in offsets:
                body.extend(prefix)
                body.extend(_sint(round((ox + dx) * inv_dbu)))
                body.extend(_sint(round((oy + dy) * inv_dbu)))
    return bytes(body)


class _CBlockStreamAssembler:
    """Streaming O(1)-RAM OASIS assembler that splices pre-compressed C++ CBLOCKs directly to disk."""
    def __init__(self, destination, level, template_text, temp_path=None):
        import uuid
        self.destination = Path(destination)
        self.temp = (Path(temp_path) if temp_path is not None
                     else self.destination.with_name(f'.{self.destination.name}.{uuid.uuid4().hex[:8]}.writing.oas'))
        self.level = level
        self.template_text = template_text or {}
        self.stream = None
        self.top_spool = None
        self.signature = None
        self.inv_dbu = None
        self.shared_g = {}
        self.all_names = set()
        self.seg_index = 0

    def _emit(self, data):
        if data:
            self.stream.write(data)

    def _write_cell(self, name, poly_cblock, extra_bytes):
        import zlib
        from die_shift_studio.oas_stream import string
        self._emit(b'\x0e' + string(name))
        if poly_cblock:
            self._emit(poly_cblock)
        if extra_bytes:
            if len(extra_bytes) >= 128:
                comp = zlib.compressobj(min(self.level, 6), zlib.DEFLATED, -15)
                cdata = comp.compress(extra_bytes) + comp.flush()
                self._emit(b'\x22\0' + _fast_uint(len(extra_bytes)) + _fast_uint(len(cdata)) + cdata)
            else:
                self._emit(extra_bytes)

    def append_packed(self, packed):
        from die_shift_studio.oas_stream import real, string, uint

        signature, g_entries, pkg_entries, top_entry = packed
        idx = self.seg_index
        if self.signature is None:
            self.signature = signature
            unit, precision, layer_names = signature
            dbu = precision / unit
            self.inv_dbu = 1.0 / dbu
            self.stream = self.temp.open('wb', buffering=4 * 1024 * 1024)
            self.top_spool = tempfile.TemporaryFile(dir=self.destination.parent)
            self._emit(b'%SEMI-OASIS\r\n\x01' + string('1.0') + real(unit / precision) + uint(0) + b'\0' * 12)
            for (layer, datatype), names in sorted(layer_names.items()):
                for lname in names:
                    text = self.template_text.get(lname, lname)
                    self._emit(b'\x0b' + string(text) + b'\x04' + _fast_uint(layer) + b'\x04' + _fast_uint(datatype))
        elif signature != self.signature:
            raise ValueError('封存图纸的格点或命名图层与首段不一致')

        name_map = {}
        for orig_name, def_digest, poly_cblock, refs, labels in g_entries:
            # Re-hash with mapped child names if any child was renamed in this segment
            if any(r[0] in name_map and name_map[r[0]] != r[0] for r in refs):
                remapped = tuple((name_map.get(r[0], r[0]), r[1], r[2], r[3], r[4]) for r in refs)
                effective_digest = hashlib.sha256(def_digest + repr(remapped).encode()).digest()
            else:
                effective_digest = def_digest
            key = (orig_name, effective_digest)
            if key in self.shared_g:
                name_map[orig_name] = self.shared_g[key]
                continue
            final_name = orig_name
            if final_name in self.all_names:
                if orig_name == 'G_TEMPLATE':
                    raise ValueError('封存封装或模板 Cell 冲突：' + orig_name)
                final_name = f'{orig_name}_S{idx + 1}'
                if final_name in self.all_names:
                    raise ValueError('封存图纸共享 Cell 名称冲突')
            self.shared_g[key] = final_name
            self.all_names.add(final_name)
            name_map[orig_name] = final_name
            extra = _encode_refs_labels_bytes(refs, labels, name_map, self.inv_dbu)
            self._write_cell(final_name, poly_cblock, extra)

        for cell_name, poly_cblock, refs, labels in pkg_entries:
            if cell_name in self.all_names:
                raise ValueError('封存封装或模板 Cell 冲突：' + cell_name)
            self.all_names.add(cell_name)
            extra = _encode_refs_labels_bytes(refs, labels, name_map, self.inv_dbu)
            self._write_cell(cell_name, poly_cblock, extra)

        top_poly_cblock, top_refs, top_labels = top_entry
        if top_poly_cblock:
            self.top_spool.write(top_poly_cblock)
        top_extra = _encode_refs_labels_bytes(top_refs, top_labels, name_map, self.inv_dbu, skip_template=(idx > 0))
        if top_extra:
            import zlib
            comp = zlib.compressobj(min(self.level, 6), zlib.DEFLATED, -15)
            cdata = comp.compress(top_extra) + comp.flush()
            self.top_spool.write(b'\x22\0' + _fast_uint(len(top_extra)) + _fast_uint(len(cdata)) + cdata)
        self.stream.flush()
        self.seg_index += 1

    def finalize(self, stop=None):
        from die_shift_studio.oas_stream import string, uint
        from .storage import file_stamp

        if self.stream is None:
            raise ValueError('没有可合并的封存分段')
        self._emit(b'\x0e' + string('TopCell'))
        self.top_spool.seek(0)
        while True:
            chunk = self.top_spool.read(4 * 1024 * 1024)
            if not chunk:
                break
            self._emit(chunk)
        self.top_spool.close()
        self.top_spool = None
        # Standard 256-byte SEMI P39 END record (offset-flag=0 in START, validation_scheme=0).
        self._emit(b'\x02' + uint(252) + b'\0' * 252 + b'\x00')
        self.stream.flush()
        self.stream.close()
        self.stream = None
        from .storage import atomic_replace
        atomic_replace(self.temp, self.destination, stop)
        return self.destination, file_stamp(self.destination)

    def close(self):
        for handle in (self.stream, self.top_spool):
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
        self.stream = self.top_spool = None
        try:
            self.temp.unlink(missing_ok=True)
        except OSError:
            pass


def compose_cblock(segments, destination, stop, *, level=6, compact=False, template_text=None, on_progress=None, workers=0, memory_mb=0, no_global_queue=None):
    """Parallel C++ gdstk CBLOCK compression + zero-recompression streaming splice (O(1) RAM)."""
    from concurrent.futures import ProcessPoolExecutor, wait as cf_wait, FIRST_COMPLETED
    from concurrent.futures.process import BrokenProcessPool
    import math
    import multiprocessing
    from die_shift_studio.resources import effective_resource_quota, resource_profile
    from die_shift_studio.worker_health import (
        PoolWatch, clear_pyinstaller_reset_env, init_spawn_worker,
        register_pool, stop_pool, unregister_pool,
    )
    from .storage import default_queue_lock_path, is_global_queue_disabled, is_lock_held

    profile = resource_profile()
    quota_w, quota_mb = effective_resource_quota(workers=workers, memory_mb=memory_mb)
    largest = max((Path(s['stage']).stat().st_size for s in segments), default=0)
    per_worker = max(192, math.ceil(largest * 18 / 1024**2))
    compute_active = (not is_global_queue_disabled(no_global_queue)) and is_lock_held(default_queue_lock_path('compute'))
    mem_ratio = 0.30 if compute_active else 0.45
    cpu_cap = min(3, max(1, profile['cpu'] // 3)) if compute_active else min(8, max(1, profile['cpu'] - 1))
    if quota_w:
        cpu_cap = max(1, min(cpu_cap, quota_w))
    avail_mb = profile['available_memory_mb']
    eff_mem_mb = min(avail_mb, quota_mb) if quota_mb else avail_mb
    mem_cap = max(1, int(eff_mem_mb * mem_ratio) // per_worker)
    lanes = max(1, min(len(segments), cpu_cap, mem_cap))
    total = len(segments)
    assembler = _CBlockStreamAssembler(destination, level, template_text)
    try:
        if lanes >= 2 and total >= 2:
            clear_pyinstaller_reset_env()
            ctx = multiprocessing.get_context('spawn')
            in_flight_limit = lanes + 1
            next_submit = 0
            next_write = 0
            futures = {}
            ready = {}
            watch = PoolWatch(label='并行 CBLOCK 合图进程')
            pool = register_pool(ProcessPoolExecutor(
                max_workers=lanes,
                mp_context=ctx,
                initializer=init_spawn_worker,
            ))
            completed_ok = False
            stopped = False
            try:
                while next_write < total:
                    if stop.is_set():
                        stopped = True
                        stop_pool(pool)
                        raise InterruptedError('已停止整合封存图纸')
                    while next_submit < total and (len(futures) + len(ready)) < in_flight_limit:
                        fut = pool.submit(
                            _pack_segment_cblocks, str(segments[next_submit]['stage']), level, compact, template_text
                        )
                        futures[fut] = next_submit
                        next_submit += 1
                    while next_write in ready:
                        assembler.append_packed(ready.pop(next_write))
                        next_write += 1
                        if on_progress is not None:
                            mb = assembler.temp.stat().st_size / 1024**2 if assembler.temp.exists() else 0.0
                            on_progress(f'并行 CBLOCK 零重压缩合图 · 加载并去重第 {next_write}/{total} 段 · 已写 {mb:.1f} MB')
                    if next_write >= total:
                        break
                    if not futures:
                        continue
                    done_futs, _ = cf_wait(list(futures.keys()), timeout=.2, return_when=FIRST_COMPLETED)
                    if done_futs:
                        watch.reset()
                        for fut in done_futs:
                            idx = futures.pop(fut)
                            ready[idx] = fut.result()
                    else:
                        watch.check(pool, on_progress or (lambda _: None))
                completed_ok = True
            except InterruptedError:
                stopped = True
                stop_pool(pool)
                raise
            except (BrokenProcessPool, TimeoutError, MemoryError, OSError):
                stopped = True
                stop_pool(pool)
                gc.collect()
                for idx in range(next_write, total):
                    if stop.is_set():
                        raise InterruptedError('已停止整合封存图纸')
                    if idx in ready:
                        assembler.append_packed(ready.pop(idx))
                    else:
                        if on_progress is not None:
                            on_progress(f'CBLOCK 零重压缩合图 · 加载并去重第 {idx + 1}/{total} 段')
                        assembler.append_packed(_pack_segment_cblocks(str(segments[idx]['stage']), level, compact, template_text))
            finally:
                ready.clear()
                if completed_ok:
                    unregister_pool(pool)
                    pool.shutdown(wait=True, cancel_futures=False)
                elif not stopped:
                    stop_pool(pool)
        else:
            for idx, seg in enumerate(segments):
                if stop.is_set():
                    raise InterruptedError('已停止整合封存图纸')
                if on_progress is not None:
                    on_progress(f'CBLOCK 零重压缩合图 · 加载并去重第 {idx + 1}/{total} 段')
                assembler.append_packed(_pack_segment_cblocks(str(seg['stage']), level, compact, template_text))
        if on_progress is not None:
            on_progress(f'CBLOCK 零重压缩合图 · 正在封口写出 TopCell（共 {total} 段）')
        return assembler.finalize(stop)
    finally:
        assembler.close()


def _cblock_join_worker(commands, replies, stop, destination, level, compact, template_text, temp_path=None):
    """Background O(1)-RAM OASIS assembler that compresses and streams each segment as soon as ready."""
    from die_shift_studio.worker_health import pin_worker_blas_threads
    pin_worker_blas_threads()
    assembler = _CBlockStreamAssembler(destination, level, template_text, temp_path=temp_path)
    try:
        while True:
            path = commands.get()
            if path is None:
                break
            if stop.is_set():
                raise InterruptedError('已停止后台合图')
            replies.put(('phase', f'正在压缩并写入第 {assembler.seg_index + 1} 段'))
            packed = _pack_segment_cblocks(path, level, compact, template_text)
            if stop.is_set():
                raise InterruptedError('已停止后台合图')
            assembler.append_packed(packed)
            written_mb = assembler.temp.stat().st_size / 1024**2 if assembler.temp.exists() else 0.0
            replies.put(('loaded', (path, written_mb)))
        if stop.is_set():
            raise InterruptedError('已停止后台合图')
        replies.put(('phase', f'封口写出 TopCell（共 {assembler.seg_index} 段）'))
        _, digest = assembler.finalize(stop)
        replies.put(('done', digest))
    except Exception as exc:
        replies.put(('error', f'{type(exc).__name__} · {exc}'))
    finally:
        assembler.close()


class CBlockJoin:
    """Overlapped O(1)-RAM OASIS merger: writes pre-compressed C++ CBLOCKs during compute/polish."""
    def __init__(self, destination, options, template_text):
        import multiprocessing
        import time
        import uuid
        from die_shift_studio.worker_health import clear_pyinstaller_reset_env, register_process

        clear_pyinstaller_reset_env()
        ctx = multiprocessing.get_context('spawn')
        self.commands = ctx.Queue()
        self.replies = ctx.Queue()
        self.stop = ctx.Event()
        self.destination = Path(destination)
        self.writing_path = self.destination.with_name(f'.{self.destination.name}.{uuid.uuid4().hex[:8]}.writing.oas')
        self.submitted = []
        self.loaded = 0
        self.changed = time.monotonic()
        self.size = 0
        self.phase = ''
        self.digest = None
        self._error = None
        compact = bool(options.get('compact', False))
        level = options.get('level', 6) if compact else 3
        self.process = register_process(ctx.Process(
            target=_cblock_join_worker,
            args=(self.commands, self.replies, self.stop, str(self.destination), level, compact, template_text, str(self.writing_path)),
            name='rda-cblock-join',
            daemon=True,
        ))
        self.process.start()

    def append(self, path, digest):
        import time
        if self.loaded == len(self.submitted):
            self.changed = time.monotonic()
        self.commands.put(str(path))
        self.submitted.append((str(path), digest))

    def poll(self, *, finishing=False):
        import queue
        import time
        from die_shift_studio.worker_health import STALL_SECONDS

        if self.digest is not None:
            return True
        if self._error is not None:
            raise RuntimeError(self._error)
        while True:
            try:
                kind, payload = self.replies.get(timeout=.1 if finishing else 0)
            except queue.Empty:
                break
            self.changed = time.monotonic()
            if kind == 'loaded':
                self.loaded += 1
                if isinstance(payload, tuple) and len(payload) == 2:
                    self.size = int(payload[1] * 1024**2)
            elif kind == 'phase':
                self.phase = payload
                if finishing:
                    break
            elif kind == 'done':
                self.digest = payload
                return True
            elif kind == 'error':
                self._error = payload
                raise RuntimeError(payload)
        if not self.process.is_alive():
            # On fast exit (especially exitcode == 0), multiprocessing.Queue's background
            # feeder may still be flushing the final ('done', digest) or ('error', ...) item.
            deadline = time.monotonic() + (1.0 if self.process.exitcode == 0 else 0.25)
            while time.monotonic() < deadline:
                try:
                    kind, payload = self.replies.get(timeout=.05)
                except queue.Empty:
                    continue
                if kind == 'loaded':
                    self.loaded += 1
                    if isinstance(payload, tuple) and len(payload) == 2:
                        self.size = int(payload[1] * 1024**2)
                elif kind == 'phase':
                    self.phase = payload
                elif kind == 'done':
                    self.digest = payload
                    return True
                elif kind == 'error':
                    self._error = payload
                    raise RuntimeError(payload)
            self._error = f'后台流式合图进程意外退出，退出码 {self.process.exitcode}'
            raise RuntimeError(self._error)
        try:
            size = self.writing_path.stat().st_size
        except FileNotFoundError:
            size = self.size
        if size != self.size:
            self.size = size
            self.changed = time.monotonic()
        if (finishing or self.loaded < len(self.submitted)) and time.monotonic() - self.changed > STALL_SECONDS:
            raise TimeoutError('后台流式合图子进程长时间没有读入新段或写入新数据')
        return False

    def finish(self, stop, progress):
        import time

        self.commands.put(None)
        self.changed = time.monotonic()
        last = 0.0
        while not self.poll(finishing=True):
            if stop.is_set():
                raise InterruptedError('已停止合图')
            now = time.monotonic()
            if now - last >= 0.8:
                last = now
                total = max(1, len(self.submitted))
                frac = min(0.95, self.loaded / total)
                text = f'已合入 {self.loaded}/{total} 段 · 已写 {self.size / 1024**2:.1f} MB · {self.phase}'
                try:
                    progress(text, stage_fraction=frac)
                except TypeError:
                    progress(text)
        return self.destination

    def close(self):
        from die_shift_studio.worker_health import terminate_process_tree, unregister_process
        self.stop.set()
        unregister_process(self.process)
        if self.process.is_alive():
            try:
                self.commands.put_nowait(None)
            except Exception:
                pass
            self.process.join(1.5)
        if self.process.is_alive():
            terminate_process_tree(self.process.pid, grace_seconds=0.5, wait_seconds=2.5)
            self.process.join(3)
        for channel in (self.commands, self.replies):
            try:
                channel.cancel_join_thread()
                channel.close()
            except Exception:
                pass
        try:
            self.writing_path.unlink(missing_ok=True)
        except OSError:
            pass
