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


def compose(segments, destination, stop, *, level=3, compact=False, template_text=None):
    """Keep each package hierarchy and merge the shard roots at TopCell in native C++ gdstk."""
    import gdstk

    combined = None
    cells = {}
    shared = {}
    try:
        for index, segment in enumerate(segments):
            if stop.is_set():
                raise InterruptedError('已停止整合封存图纸')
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
        fd, temp = tempfile.mkstemp(prefix='.resume-', suffix='.oas', dir=destination.parent)
        os.close(fd)
        try:
            combined.write_oas(temp, compression_level=level, detect_rectangles=True,
                               detect_trapezoids=compact, validation='crc32')
            with open(temp, 'rb+') as stream:
                os.fsync(stream.fileno())
            os.replace(temp, destination)
        finally:
            Path(temp).unlink(missing_ok=True)
    finally:
        del combined, cells, shared
        gc.collect()


def _encode_cell_blocks(cell, names, dbu, level, template_text, skip_template=False, stop=None):
    import gdstk
    import math
    import numpy as np
    import zlib
    from die_shift_studio.oas_stream import placement, polygon_record, record_at, sint, string, uint

    if cell.paths:
        raise ValueError('封存图纸含有不支持的路径记录')
    inv_dbu = 1.0 / dbu
    is_template = cell.name == 'G_TEMPLATE'
    body = bytearray()
    out = []

    def flush():
        encoder = zlib.compressobj(level, zlib.DEFLATED, -15)
        data = encoder.compress(body) + encoder.flush()
        out.append(b'\x22\0' + uint(len(body)) + uint(len(data)) + data)
        body.clear()

    if stop is not None and stop.is_set():
        raise InterruptedError('已停止整合封存图纸')

    for poly in cell.polygons:
        if poly.properties:
            raise ValueError('封存图纸含有未识别的属性记录')
        rep = poly.repetition
        if not rep.size:
            xy = np.rint(poly.points * inv_dbu).astype(np.int64)
            body.extend(record_at(polygon_record(poly.layer, poly.datatype, xy)))
            if len(body) >= 1024**2:
                flush()
        else:
            for offset in rep.get_offsets():
                xy = np.rint((poly.points + offset) * inv_dbu).astype(np.int64)
                body.extend(record_at(polygon_record(poly.layer, poly.datatype, xy)))
                if len(body) >= 1024**2:
                    flush()

    for label in cell.labels:
        if label.properties:
            raise ValueError('封存图纸含有未识别的属性记录')
        text = template_text.get(label.text, label.text) if is_template else label.text
        rep = label.repetition
        if not rep.size:
            x, y = round(label.origin[0] * inv_dbu), round(label.origin[1] * inv_dbu)
            body.extend(b'\x13\x5b' + string(text) + uint(label.layer) + uint(label.texttype) + sint(x) + sint(y))
            if len(body) >= 1024**2:
                flush()
        else:
            origin = np.asarray(label.origin)
            for offset in rep.get_offsets():
                x, y = np.rint((origin + offset) * inv_dbu).astype(np.int64)
                body.extend(b'\x13\x5b' + string(text) + uint(label.layer) + uint(label.texttype) + sint(int(x)) + sint(int(y)))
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
        rot_deg = math.degrees(ref.rotation)
        rep = ref.repetition
        if not rep.size:
            body.extend(placement(target_name, ref.origin, rot_deg, dbu))
            if len(body) >= 1024**2:
                flush()
        else:
            origin = np.asarray(ref.origin)
            for offset in rep.get_offsets():
                body.extend(placement(target_name, origin + offset, rot_deg, dbu))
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


def compose_streamed(segments, destination, stop, level=6, *, template_text=None):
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
    from die_shift_studio.resources import resource_profile

    template_text = template_text or {}
    profile = resource_profile()
    cpu = profile['cpu']
    largest = max((Path(s['stage']).stat().st_size for s in segments), default=0)
    per_worker = max(192, math.ceil(largest * 24 / 1024**2))
    mem_cap = max(1, int(profile['available_memory_mb'] * .45) // per_worker)
    max_workers = min(4, max(1, cpu - 2 if cpu >= 6 else cpu - 1), mem_cap, len(segments))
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
            crc = 0

            def emit(data):
                nonlocal crc
                out.write(data)
                crc = zlib.crc32(data, crc)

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
                try:
                    ctx = multiprocessing.get_context('spawn')
                    window = max_workers * 2
                    with ProcessPoolExecutor(max_workers=max_workers, mp_context=ctx) as pool:
                        futures = {}
                        next_submit = 0
                        while next_submit < min(window, len(segments)):
                            futures[next_submit] = pool.submit(
                                _encode_segment_worker, segments[next_submit]['stage'], next_submit, level, template_text
                            )
                            next_submit += 1
                        for idx in range(len(segments)):
                            if stop.is_set():
                                raise InterruptedError('已停止整合封存图纸')
                            future = futures.pop(idx)
                            preencoded = future.result()
                            if next_submit < len(segments):
                                futures[next_submit] = pool.submit(
                                    _encode_segment_worker, segments[next_submit]['stage'], next_submit, level, template_text
                                )
                                next_submit += 1
                            write_segment_data(idx, segments[idx]['stage'], preencoded)
                            written_idx = idx + 1
                            del preencoded
                            if written_idx % 8 == 0:
                                gc.collect()
                except (BrokenProcessPool, MemoryError, OSError):
                    gc.collect()
            for idx in range(written_idx, len(segments)):
                write_segment_data(idx, segments[idx]['stage'])
                if (idx + 1) % 4 == 0:
                    gc.collect()

            emit(b'\x0e' + string('TopCell'))
            top_body.seek(0)
            while data := top_body.read(4 * 1024 * 1024):
                if stop.is_set():
                    raise InterruptedError('已停止整合封存图纸')
                emit(data)
            emit(b'\x02' + uint(248) + b'\0' * 248 + b'\x01')
            out.write(struct.pack('<I', crc))
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, destination)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _incremental_writer_main(destination, level, template_text, cmd_q, ack_q, cancel_ev):
    """Dedicated background process that polishes (if requested) and streams sealed segments into the final OAS."""
    import gdstk
    import struct
    import zlib
    from die_shift_studio.oas_stream import real, string, uint
    from die_shift_studio.oas_validation import verify_crc_and_sha256
    from .result_geometry import rewrite

    destination = Path(destination)
    template_text = template_text or {}
    shared = {}
    signature = None
    crc = 0
    fd, tmp = tempfile.mkstemp(prefix='.inc-joined-', dir=destination.parent)
    out = os.fdopen(fd, 'wb', buffering=4 * 1024 * 1024)
    top_body = tempfile.TemporaryFile(dir=destination.parent, buffering=4 * 1024 * 1024)
    finished = False

    def emit(data):
        nonlocal crc
        out.write(data)
        crc = zlib.crc32(data, crc)

    try:
        while True:
            cmd = cmd_q.get()
            if cmd is None or cmd[0] == 'abort':
                return
            if cmd[0] == 'append':
                _, idx, stage_path, polish_args = cmd
                opt_digest = None
                if polish_args is not None:
                    rewrite(*polish_args[:8], cancel_ev, via_layers=polish_args[8] if len(polish_args) > 8 else ())
                    target = Path(polish_args[1])
                    opt_digest = verify_crc_and_sha256(target, stop=cancel_ev)
                    if opt_digest is None:
                        raise ValueError('后台整理后 OAS 校验失败')
                    stage_path = str(target)
                if cancel_ev.is_set():
                    raise InterruptedError('已停止阶段性写入')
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
                emit(b'\x02' + uint(248) + b'\0' * 248 + b'\x01')
                out.write(struct.pack('<I', crc))
                out.flush()
                os.fsync(out.fileno())
                out.close()
                top_body.close()
                os.replace(tmp, destination)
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
            Path(tmp).unlink(missing_ok=True)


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
            self.destination.parent.mkdir(parents=True, exist_ok=True)
            self._proc = self._ctx.Process(
                target=_incremental_writer_main,
                args=(str(self.destination), self.level, self.template_text, self._cmd_q, self._ack_q, self._cancel),
                name='rda-oas-writer',
                daemon=True,
            )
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

    def finish(self, stop=None, on_ack=None):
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
            elif msg[0] == 'finished':
                self.close(abort=False)
                return Path(msg[1])
            elif msg[0] == 'error':
                self.failed = True
                self.error_message = f'{msg[1]}: {msg[2]}'
                self.close(abort=True)
                return None

    def close(self, *, abort=False):
        if abort:
            self._cancel.set()
            try:
                self._cmd_q.put_nowait(('abort',))
            except Exception:
                pass
        if self._proc is not None:
            try:
                self._proc.join(timeout=5 if abort else 15)
                if self._proc.is_alive() and abort:
                    self._proc.terminate()
                    self._proc.join(timeout=2)
            except Exception:
                pass
            self._proc = None
