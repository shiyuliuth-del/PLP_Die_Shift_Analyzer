"""Compose the verified OAS segments of a paused batch."""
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


def compose(segments, destination, stop):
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
    fd, temp = tempfile.mkstemp(prefix='.resume-', suffix='.oas', dir=destination.parent)
    os.close(fd)
    try:
        combined.write_oas(temp, compression_level=6, validation='crc32')
        with open(temp, 'rb+') as stream:
            os.fsync(stream.fileno())
        os.replace(temp, destination)
    finally:
        Path(temp).unlink(missing_ok=True)
