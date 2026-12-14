"""GDS geometry in micrometres. Positive internal rotations are clockwise."""
from collections import defaultdict
from dataclasses import dataclass
import math

import gdstk
import numpy as np
import shapely


@dataclass(frozen=True)
class Pose:
    dx: float = 0.
    dy: float = 0.
    angle: float = 0.
    disabled: bool = False


def center(shape):
    x0,y0,x1,y1=shape.bounds
    return ((x0+x1)/2,(y0+y1)/2)


def move_points(points, pose, pivot):
    if pose.disabled:
        return points
    angle=math.radians(pose.angle)
    c,s=math.cos(angle),math.sin(angle)
    return (points-pivot) @ np.array([[c,-s],[s,c]]) + pivot + (pose.dx,pose.dy)


def move(shape, pose, pivot):
    if pose.disabled or pose==Pose():
        return shape
    return shapely.transform(shape,lambda xy:move_points(xy,pose,pivot))


def clearance_pass(value, minimum):
    return value >= minimum-.01-1e-9


def overlap(via, copper):
    if copper.covers(via):
        return via.distance(copper.boundary),True
    outside=via.difference(copper)
    distances=shapely.distance(shapely.points(shapely.get_coordinates(outside)),copper)
    return -float(np.max(distances,initial=0.)),False


class Document:
    def __init__(self,path,top=None):
        self.path=str(path)
        lib=gdstk.read_gds(self.path)
        cells=[c for c in lib.top_level() if not top or c.name==top]
        if len(cells)!=1:
            raise ValueError('请选择唯一的 GDS 顶层 Cell')
        self.top_name=cells[0].name
        self.grid_um=lib.precision*1e6
        self.layers=defaultdict(list)
        for p in cells[0].get_polygons(apply_repetitions=True,include_paths=True,depth=None):
            shape=shapely.Polygon(p.points*(lib.unit*1e6))
            if not shape.is_valid:
                shape=shapely.build_area(shapely.node(shape.boundary))
            if shape.is_empty or not shape.is_valid:
                raise ValueError(f'图层 {p.layer}/{p.datatype} 存在无效轮廓')
            self.layers[p.layer,p.datatype].append(shape)
        self.layers=dict(self.layers)
        self._frames={}

    def dies(self,layer):
        return self.layers[layer]

    def frame(self,layer):
        if layer not in self._frames:
            frame=shapely.union_all(self.layers[layer])
            if frame.geom_type!='Polygon':
                raise ValueError('封装边框必须为单一连通图形')
            self._frames[layer]=frame
        return self._frames[layer]
