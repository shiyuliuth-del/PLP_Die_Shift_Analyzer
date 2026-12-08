"""Translate bridged template polygons for backends that require simple contours."""
import os
from pathlib import Path
import tempfile

from .storage import sha256


def compatible_template(path, digest, cache, stop):
    import gdstk
    import numpy as np
    import shapely
    from die_shift_studio.oas_template import template_faces

    source = Path(path)
    cache = cache / 'Templates'
    target = cache / f'{digest}-simple-v1.oas'
    reader = gdstk.read_gds if source.suffix.lower() == '.gds' else gdstk.read_oas
    layout = reader(source)
    changed = False
    for cell in layout.cells:
        shapes = cell.polygons
        for start in range(0, len(shapes), 2048):
            if stop.is_set():
                raise InterruptedError('已停止读取模板图纸')
            batch = shapes[start:start+2048]
            polygons = [shapely.Polygon(item.points) for item in batch]
            for shape, polygon, valid in zip(batch, polygons, shapely.is_valid(polygons)):
                if valid:
                    continue
                changed = True
                simple = []
                for face in template_faces(polygon):
                    pieces = (face,) if not face.interiors else shapely.get_parts(
                        shapely.constrained_delaunay_triangles(face))
                    for piece in pieces:
                        converted = gdstk.Polygon(np.asarray(piece.exterior.coords)[:-1],
                                                  layer=shape.layer, datatype=shape.datatype)
                        converted.properties = shape.properties
                        converted.repetition = shape.repetition
                        simple.append(converted)
                cell.remove(shape)
                cell.add(*simple)
    if sha256(path, stop) != digest:
        raise ValueError('读取过程中模板图纸发生变化')
    if not changed:
        return path, digest
    cache.mkdir(parents=True, exist_ok=True)
    fd, scratch = tempfile.mkstemp(prefix='.template-', suffix='.oas', dir=cache)
    os.close(fd)
    try:
        layout.write_oas(scratch, detect_rectangles=False, validation='crc32')
        normalized = sha256(scratch, stop)
        # A fresh deterministic encoding verifies the cache before the vendor
        # opens it; a modified file with the same name is never trusted.
        if not target.is_file() or sha256(target, stop) != normalized:
            os.replace(scratch, target)
    finally:
        Path(scratch).unlink(missing_ok=True)
    return str(target), normalized
