"""Read an optional static template in micrometres for streaming OAS output."""
from hashlib import sha256
import math
from pathlib import Path

from .resources import cancel_check


def digest(path):
    result = sha256()
    with Path(path).open('rb') as stream:
        while chunk := stream.read(1024**2):
            cancel_check()
            result.update(chunk)
    return result.hexdigest()


def simple_template_faces(polygon):
    """Resolve zero-area GDS bridges while preserving the authored filled area."""
    import shapely

    if not math.isfinite(polygon.area) or polygon.area <= 0:
        raise ValueError('轮廓面积无效')
    if polygon.is_valid:
        return (polygon,)
    fixed = shapely.make_valid(polygon)
    # make_valid can return both the filled face and the bridge linework.
    faces = tuple(part for part in shapely.get_parts(fixed) if part.geom_type == 'Polygon')
    if not faces or not math.isclose(math.fsum(face.area for face in faces), polygon.area,
                                     rel_tol=1e-12, abs_tol=1e-9):
        raise ValueError('轮廓修复会改变模板的填充区域')
    # Constrained triangles use the original vertices, so no rounded cut
    # lands on a slanted edge at the output precision.
    return tuple(piece for face in faces for piece in (
        shapely.get_parts(shapely.constrained_delaunay_triangles(face)) if face.interiors else (face,)))


def read_template(path, expected_sha256, dbu):
    from .native_backend import backend
    import shapely
    from .oas_stream import polygons, sint, string, uint

    path = Path(path)
    if not path.is_absolute() or path.suffix.lower() not in ('.gds', '.oas', '.oasis'):
        raise ValueError('模板图纸须为绝对路径的GDS或OAS文件')
    if digest(path) != expected_sha256:
        raise ValueError('模板图纸已改变，请重新创建任务')
    body = bytearray()
    layer_names = {}
    for layer, datatype, name, geometry, labels in backend().execute(
        {'op': 'template_shapes', 'path': str(path)}
    ):
        key = f'{layer}/{datatype}'
        layer_names[key] = name
        for hull, holes in geometry:
            cancel_check()
            try:
                faces = simple_template_faces(shapely.Polygon(hull, holes))
            except ValueError as exc:
                raise ValueError(f'模板图层 {key} 含有无效轮廓：{exc}') from exc
            encoded = polygons({key: [face.wkb for face in faces]}, dbu)
            if not encoded:
                raise ValueError(f'模板图层 {key} 的图形低于输出图纸精度')
            body.extend(encoded)
        for label, x_um, y_um in labels:
            cancel_check()
            x, y = round(x_um / dbu), round(y_um / dbu)
            if max(abs(x), abs(y)) > 2**52:
                raise ValueError('模板文字坐标超出范围')
            body.extend(b'\x13\x5b' + string(label) + uint(layer)
                        + uint(datatype) + sint(x) + sint(y))
    if not body:
        raise ValueError('模板图纸没有可输出的内容')
    if digest(path) != expected_sha256:
        raise ValueError('读取过程中模板图纸发生变化')
    return bytes(body), layer_names
