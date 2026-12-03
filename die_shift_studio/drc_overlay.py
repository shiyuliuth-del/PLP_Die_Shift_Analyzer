"""Batched current-rule artwork; shares its exact location list with the table."""
import numpy as np
from matplotlib.collections import PatchCollection,LineCollection
from matplotlib.colors import to_rgb,to_rgba


class DRCOverlay:
    def __init__(self,w):self.w=w;self.area=self.points=self.links=None
    def draw(self):
        w=self.w
        if self.area is None or self.area.axes is not w.ax or self.area not in w.ax.collections:
            self.area=PatchCollection([],linewidths=.65,zorder=10.2);w.ax.add_collection(self.area)
            self.points=w.ax.scatter([],[],facecolors='none',linewidths=.9,zorder=10.7)
            self.links=LineCollection([],colors='#9299a0',linestyles=(0,(3,3)),linewidths=.7,alpha=.55,zorder=10.1);w.ax.add_collection(self.links)
        show=w.show_issues.isChecked();visible={k for k,box in w.visible_boxes.items() if box.isChecked()}
        x0,y0,x1,y1=w.view_bounds;rows=[]
        for row in getattr(w,'display_issues',w.filtered_issues):
            layers=row.get('layers',(row['layer'],))
            if layers and not visible.intersection(layers):continue
            a,b,c,d=row['geometry'].bounds
            if c>=x0 and a<=x1 and d>=y0 and b<=y1:rows.append(row)
        threshold=w.params().failure_threshold if rows and w.reconstruction_toggle.isChecked() else 0.
        base_color=w.view_settings.contact_marker_color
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
        self.points.set_offsets(np.asarray([r['point'] for r in rows]).reshape(-1,2));self.points.set_sizes([w.marker_size('contact')])
        self.points.set_edgecolors([ink(r,.85) for r in rows])
        self.links.set_segments([[r['origin'],r['point']] for r in rows if r.get('origin') is not None])
        for artist in (self.area,self.points,self.links):artist.set_visible(show and bool(rows))
        w.rendered_issues=rows if show else []
