"""Matplotlib paths preserving disconnected components and polygon holes."""
import numpy as np
from shapely.geometry.polygon import orient
from matplotlib.path import Path

def geometry_path(geometry,transform=None):
    v_chunks=[];c_chunks=[]
    def add(part):
        if part.is_empty:return
        if part.geom_type=='Polygon':
            part=orient(part,sign=1.)
            for ring in (part.exterior,*part.interiors):
                xy=np.asarray(ring.coords,dtype=float)
                if transform is not None:xy=transform(xy)
                n=len(xy)
                if n<2:continue
                v_chunks.append(xy)
                c=np.full(n,Path.LINETO,dtype=np.uint8)
                c[0]=Path.MOVETO;c[-1]=Path.CLOSEPOLY
                c_chunks.append(c)
        elif hasattr(part,'geoms'):
            for child in part.geoms:add(child)
    add(geometry)
    if not v_chunks:
        return Path(np.empty((0,2),dtype=float),np.empty(0,dtype=np.uint8))
    if len(v_chunks)==1:
        return Path(v_chunks[0],c_chunks[0])
    return Path(np.concatenate(v_chunks,axis=0),np.concatenate(c_chunks))
