"""Batched current-rule artwork; shares its exact location list with the table."""
import numpy as np
from matplotlib.collections import PatchCollection,LineCollection
from matplotlib.colors import to_rgb,to_rgba


class DRCOverlay:
    def __init__(self,w):
        self.w=w;self.area=self.points=self.links=None
        self._rows=None;self._bounds=None;self._stamp=None
    def draw(self):
        w=self.w
        if self.area is None or self.area.axes is not w.ax or self.area not in w.ax.collections:
            self.area=PatchCollection([],linewidths=.65,zorder=10.2);w.ax.add_collection(self.area)
            self.points=w.ax.scatter([],[],facecolors='none',linewidths=.9,zorder=10.7)
            self.links=LineCollection([],colors='#9299a0',linestyles=(0,(3,3)),linewidths=.7,alpha=.55,zorder=10.1);w.ax.add_collection(self.links)
            self._stamp=None;self._size=None
        artists=(self.area,self.points,self.links)
        if not w.show_issues.isChecked():
            for artist in artists:
                if artist.get_visible():artist.set_visible(False)
            self._stamp=None;w.rendered_issues=[]
            return
        visible=frozenset(k for k,box in w.visible_boxes.items() if box.isChecked())
        catalogue=getattr(w,'display_issues',())
        if self._rows is not catalogue:
            self._rows=catalogue
            self._bounds=np.asarray([row['geometry'].bounds for row in catalogue]).reshape(-1,4)
        cfg=w.view_settings
        threshold=w.params().failure_threshold if catalogue and w.reconstruction_toggle.isChecked() else 0.
        base_color=cfg.contact_marker_color
        stamp=(id(catalogue),visible,w.view_bounds,threshold,base_color,cfg.intrusion_alpha)
        size=w.marker_size('contact')
        if self._size!=size:
            self.points.set_sizes([size]);self._size=size
        if stamp==self._stamp:return
        x0,y0,x1,y1=w.view_bounds;a,b,c,d=self._bounds.T
        rows=[]
        for i in np.flatnonzero((c>=x0)&(a<=x1)&(d>=y0)&(b<=y1)):
            row=catalogue[i]
            layers=row.get('layers',(row['layer'],))
            if layers and not visible.intersection(layers):continue
            rows.append(row)
        faded=tuple(np.asarray(to_rgb(base_color))*.45+np.asarray(to_rgb('#9aa3ad'))*.55)
        def ink(row,alpha):
            if row.get('ignored'):return to_rgba('#378454',min(alpha,.6))
            prob=row.get('physical_probability')
            is_low=0<threshold<1. and prob and prob['upper']<=threshold
            return to_rgba(faded if is_low else base_color,alpha*.45 if is_low else alpha)
        areas=[r for r in rows if r['geometry'].geom_type in ('Polygon','MultiPolygon')]
        self.area.set_paths([w.geometry_patch(r['geometry']) for r in areas])
        self.area.set_facecolors([ink(r,min(.35,w.view_settings.intrusion_alpha*.45)) for r in areas])
        self.area.set_edgecolors([ink(r,0. if r.get('connection_failure') else .65) for r in areas])
        self.points.set_offsets(np.asarray([r['point'] for r in rows]).reshape(-1,2))
        self.points.set_edgecolors([ink(r,.85) for r in rows])
        self.links.set_segments([[r['origin'],r['point']] for r in rows if r.get('origin') is not None])
        for artist in artists:artist.set_visible(bool(rows))
        self._stamp=stamp;w.rendered_issues=rows
