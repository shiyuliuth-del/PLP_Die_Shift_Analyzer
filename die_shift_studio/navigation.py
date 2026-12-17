"""Pointer-centred wheel zoom and middle-button pan, following the reference UI."""
import math
import numpy as np
from matplotlib.backend_bases import MouseButton
from matplotlib.collections import LineCollection
from matplotlib.patches import Rectangle

def pointer_modifiers(event):
    native=getattr(event,'guiEvent',None)
    if native is not None and hasattr(native,'modifiers'):
        from .qt_compat import Qt
        flags=native.modifiers();keys=getattr(Qt,'KeyboardModifier',Qt)
        return {name for name,mask in [('ctrl',keys.ControlModifier),('shift',keys.ShiftModifier)] if flags & mask}
    modifiers=set(getattr(event,'modifiers',()) or ())
    modifiers.update(str(getattr(event,'key',None) or '').lower().split('+'))
    if 'control' in modifiers:modifiers.add('ctrl')
    return modifiers

def control_held(event):
    return 'ctrl' in pointer_modifiers(event)

def _clip_for_live_pan(artist,bbox,saved):
    if artist is None:return
    was_on=artist.get_clip_on()
    old_box=artist.get_clip_box()
    if (not was_on) or (old_box is None):
        saved.append((artist,was_on,old_box))
        artist.set_clip_on(True)
        artist.set_clip_box(bbox)

class Navigation:
    def __init__(self,canvas,ax,on_context=None):
        self.canvas=canvas;self.ax=ax;self.on_context=on_context;self.drag=None;self.zoom=None;self.rubber=None;self.background=None
        self._pan_dirty=False;self._pan_last_xy=None;self._pan_grid=None
        self.ids=[canvas.mpl_connect(event,fn) for event,fn in
                  [('scroll_event',self.scroll),('button_press_event',self.press),
                   ('motion_notify_event',self.motion),('button_release_event',self.release),
                   ('figure_leave_event',self.release),('resize_event',self._on_resize)]]
        # Widget-local Qt shortcuts take precedence over MPL history keys and
        # Qt focus traversal, without stealing arrows from tables or editors.
        from .qt_compat import Qt,QtCore,QtGui,QtWidgets
        self._pan_settle_timer=QtCore.QTimer(canvas)
        self._pan_settle_timer.setSingleShot(True)
        self._pan_settle_timer.setInterval(140)
        self._pan_settle_timer.timeout.connect(self._settle_pan)
        shortcut=getattr(QtGui,'QShortcut',None) or QtWidgets.QShortcut
        self.arrow_shortcuts=[]
        for name,dx,dy in [('Left',-1,0),('Right',1,0),('Up',0,1),('Down',0,-1)]:
            action=shortcut(QtGui.QKeySequence(name),canvas)
            action.setContext(getattr(Qt,'ShortcutContext',Qt).WidgetShortcut)
            action.activated.connect(lambda dx=dx,dy=dy:self.step(dx,dy));self.arrow_shortcuts.append(action)

    def _on_resize(self,_=None):
        self._pan_grid=None;self._pan_grid_style=None
        self.cancel(commit=not getattr(self.canvas,'_managed_viewport',False))

    def _invalidate_scene_cache(self):
        sr=getattr(self.canvas,'_scene_renderer',None)
        if sr is not None:
            sr.invalidate_feedback()
            sr.selection_background=None
            sr.selection_images.clear()
            sr.unselected_key=None

    def _sync_pan_grid_style(self,grid):
        ax=self.ax
        x_on=bool(getattr(ax.xaxis,'_major_tick_kw',{}).get('gridOn',False))
        y_on=bool(getattr(ax.yaxis,'_major_tick_kw',{}).get('gridOn',False))
        sample=None
        if x_on:
            gl=ax.xaxis.get_gridlines()
            if gl:sample=gl[0]
        if sample is None and y_on:
            gl=ax.yaxis.get_gridlines()
            if gl:sample=gl[0]
        if sample is not None:
            grid.set_color(sample.get_color())
            grid.set_linewidth(sample.get_linewidth())
            alpha=sample.get_alpha()
            if alpha is not None:grid.set_alpha(alpha)
            grid.set_linestyle(sample.get_linestyle())
        self._pan_grid_style=(x_on,y_on)

    def _pan_grid_artist(self):
        grid=getattr(self,'_pan_grid',None)
        if grid is None or grid.axes is not self.ax:
            grid=LineCollection([],colors='#b0b0b0',linewidths=.8,alpha=.12,zorder=.5)
            grid.set_figure(self.ax.figure)
            grid.axes=self.ax
            grid.set_transform(self.ax.transData)
            grid.set_clip_box(self.ax.bbox)
            self._pan_grid=grid
            self._sync_pan_grid_style(grid)
        return grid

    def _update_pan_grid(self):
        ax=self.ax
        x_on=bool(getattr(ax.xaxis,'_major_tick_kw',{}).get('gridOn',False))
        y_on=bool(getattr(ax.yaxis,'_major_tick_kw',{}).get('gridOn',False))
        if not x_on and not y_on:return None
        xl=ax.get_xlim();yl=ax.get_ylim()
        x_lo,x_hi=(xl[0],xl[1]) if xl[0]<=xl[1] else (xl[1],xl[0])
        y_lo,y_hi=(yl[0],yl[1]) if yl[0]<=yl[1] else (yl[1],yl[0])
        segs=[]
        if x_on:
            for x in ax.xaxis.get_majorticklocs():
                if x_lo<=x<=x_hi:segs.append(((x,y_lo),(x,y_hi)))
        if y_on:
            for y in ax.yaxis.get_majorticklocs():
                if y_lo<=y<=y_hi:segs.append(((x_lo,y),(x_hi,y)))
        if not segs:return None
        grid=self._pan_grid_artist()
        if getattr(self,'_pan_grid_style',None)!=(x_on,y_on):
            self._sync_pan_grid_style(grid)
        grid.set_clip_box(ax.bbox)
        grid.set_segments(segs)
        return grid

    def _draw_live_pan(self):
        """Render live vector geometry to every axes edge without tick-layout overhead."""
        try:
            renderer=self.canvas.get_renderer()
            if renderer is None:return False
            ax=self.ax
            ax.draw_artist(ax.patch)
            grid=self._update_pan_grid()
            if grid is not None:ax.draw_artist(grid)
            artists=sorted(
                (a for a in (*ax.collections,*ax.patches,*ax.images,*ax.lines,*ax.texts)
                 if a.get_visible() and not a.get_animated()),
                key=lambda obj:obj.get_zorder(),
            )
            saved_clips=[]
            try:
                for a in artists:
                    _clip_for_live_pan(a,ax.bbox,saved_clips)
                    _clip_for_live_pan(getattr(a,'arrow_patch',None),ax.bbox,saved_clips)
                    if hasattr(a,'get_bbox_patch'):
                        _clip_for_live_pan(a.get_bbox_patch(),ax.bbox,saved_clips)
                    ax.draw_artist(a)
            finally:
                for a,was_on,old_box in saved_clips:
                    a.set_clip_on(was_on)
                    a.set_clip_box(old_box)
            legend=ax.get_legend()
            if legend is not None and legend.get_visible():
                sr=getattr(self.canvas,'_scene_renderer',None)
                lkey=(tuple(ax.bbox.bounds),self.canvas.figure.dpi)
                cached=(sr._cached_legend if sr is not None and sr._cached_legend is not None
                        and sr._cached_legend[0] is legend and sr._cached_legend[1]==lkey else None)
                if cached is None and sr is not None:
                    from matplotlib.backends.backend_agg import RendererAgg
                    off=RendererAgg(renderer.width,renderer.height,renderer.dpi)
                    legend.draw(off)
                    rgba_full=np.asarray(off.buffer_rgba())
                    bounds=legend.get_window_extent(off).expanded(1.01,1.02)
                    h,w_px=rgba_full.shape[:2]
                    lx0=max(0,int(math.floor(bounds.x0)));lx1=min(w_px,int(math.ceil(bounds.x1)))
                    ly0=max(0,int(math.floor(bounds.y0)));ly1=min(h,int(math.ceil(bounds.y1)))
                    if lx1>lx0 and ly1>ly0:
                        patch=rgba_full[h-ly1:h-ly0,lx0:lx1].copy()[::-1]
                        cached=(legend,lkey,lx0,ly0,patch)
                        sr._cached_legend=cached
                if cached is not None:
                    _,_,lx,ly,lrgba=cached
                    gc=renderer.new_gc()
                    gc.set_clip_rectangle(ax.bbox)
                    renderer.draw_image(gc,lx,ly,lrgba)
                    gc.restore()
                else:
                    ax.draw_artist(legend)
            spine_clips=[]
            try:
                for spine in ax.spines.values():
                    if spine.get_visible():
                        _clip_for_live_pan(spine,ax.bbox,spine_clips)
                        ax.draw_artist(spine)
            finally:
                for s,was_on,old_box in spine_clips:
                    s.set_clip_on(was_on)
                    s.set_clip_box(old_box)
            self.canvas.blit(ax.bbox)
            if not getattr(self,'_pan_dirty',False):
                self._invalidate_scene_cache()
            self._pan_dirty=True
            return True
        except Exception:
            return False

    def _commit_pan(self,*,recapture=False):
        dirty=getattr(self,'_pan_dirty',False)
        self._pan_dirty=False
        if not dirty:return False
        commit=getattr(self.canvas,'_pan_commit',None)
        if commit is not None:
            commit()
        else:
            self.ax.set_xlim(self.ax.get_xlim(),emit=True)
            self.ax.set_ylim(self.ax.get_ylim(),emit=True)
            if not getattr(self.canvas,'_managed_viewport',False):
                self.canvas.draw_idle()
        if recapture and self.drag is not None:
            lx,ly=getattr(self,'_pan_last_xy',None) or (self.drag[0],self.drag[1])
            self.drag=(lx,ly,self.ax.get_xlim(),self.ax.get_ylim(),self.ax.transData.inverted().frozen())
        return True

    def _settle_pan(self):
        if self.drag is None:
            self._pan_dirty=False;self._pan_last_xy=None;return
        self._commit_pan(recapture=True)

    def step(self,dx,dy):
        if self.drag is not None or self.zoom is not None or getattr(self.canvas,'reconstruction_drag_active',False) or getattr(self.canvas,'region_rotating',False):return
        x,y=self.ax.get_xlim(),self.ax.get_ylim();self.history()
        if dx:self.ax.set_xlim(np.asarray(x)+dx*(x[1]-x[0])*.2)
        if dy:self.ax.set_ylim(np.asarray(y)+dy*(y[1]-y[0])*.2)
        self.history()
        if not getattr(self.canvas,'_managed_viewport',False):self.canvas.draw_idle()

    def busy(self):
        return bool(getattr(getattr(self.canvas,'toolbar',None),'mode',''))
    def history(self):
        toolbar=getattr(self.canvas,'toolbar',None)
        if toolbar:toolbar.push_current()
    def scroll(self,e):
        if getattr(self.canvas,'region_rotating',False):return
        if getattr(self.canvas,'reconstruction_drag_active',False) or getattr(e,'reconstruction_cut_handled',False):return
        if getattr(self.canvas,'die_move_active',False) and not control_held(e):return
        if self.drag or self.zoom is not None or e.inaxes is not self.ax or e.xdata is None or e.ydata is None:return
        step=float(e.step)
        if not math.isfinite(step) or not step:return
        factor=1.2**(-max(-8,min(8,step)));limits=[]
        for lim,anchor in [(self.ax.get_xlim(),e.xdata),(self.ax.get_ylim(),e.ydata)]:
            new=tuple(anchor+(v-anchor)*factor for v in lim)
            if not all(map(math.isfinite,new)) or abs(new[1]-new[0])<=32*math.ulp(max(1,*map(abs,new))):return
            limits.append(new)
        self.history();self.ax.set_xlim(limits[0]);self.ax.set_ylim(limits[1]);self.history()
        if not getattr(self.canvas,'_managed_viewport',False):self.canvas.draw_idle()
    def press(self,e):
        if getattr(self.canvas,'ruler_active',False) and e.button!=MouseButton.MIDDLE:return
        if getattr(e,'reconstruction_cut_handled',False) or e.inaxes is not self.ax or self.busy():return
        if e.button==MouseButton.MIDDLE:
            if self.zoom is not None or e.x is None or e.y is None:return
            if self.drag is not None:self.cancel()
            flush=getattr(self.canvas,'_pan_flush',None)
            if flush is not None:flush()
            try:
                inv=self.ax.transData.inverted().frozen()
            except (np.linalg.LinAlgError,ValueError):
                return
            from .resources import set_ui_interaction
            set_ui_interaction(True,self)
            self.history();self.drag=(e.x,e.y,self.ax.get_xlim(),self.ax.get_ylim(),inv)
            self._pan_dirty=False;self._pan_last_xy=(e.x,e.y);self._pan_grid_style=None
            self._invalidate_scene_cache()
        elif e.button==MouseButton.RIGHT and self.drag is None and not getattr(self.canvas,'die_move_active',False):
            self.cancel_zoom()
            self.zoom=(np.array([e.x,e.y],float),self.ax.transData.inverted().frozen())

    def cancel_zoom(self):
        self.zoom=None
        if self.rubber is not None:
            self.rubber.remove();self.rubber=None
            if self.background is not None:
                self.canvas.restore_region(self.background);self.canvas.blit(self.ax.bbox)
        self.background=None

    def cancel(self,*,commit=True):
        self.cancel_zoom()
        timer=getattr(self,'_pan_settle_timer',None)
        if timer is not None:timer.stop()
        if self.drag is not None:
            self.drag=None
            try:
                if commit and getattr(self,'_pan_dirty',False):
                    self._commit_pan(recapture=False)
                self.history()
            finally:
                self._pan_dirty=False;self._pan_last_xy=None
                from .resources import set_ui_interaction
                set_ui_interaction(False,self)

    def motion(self,e):
        if self.zoom is not None and e.x is not None and e.y is not None:
            start,inv=self.zoom
            end=np.clip([e.x,e.y],self.ax.bbox.min,self.ax.bbox.max)
            if self.rubber is None and np.linalg.norm(end-start)>=4:
                self.background=self.canvas.copy_from_bbox(self.ax.bbox)
                self.rubber=Rectangle((0,0),0,0,animated=True,facecolor=(.35,.58,.75,.12),edgecolor='#466b89',ls='--',lw=1.2,zorder=32)
                self.ax.add_patch(self.rubber)
            if self.rubber is not None:
                a,b=inv.transform([start,end]);self.rubber.set_bounds(*np.minimum(a,b),*np.abs(b-a))
                self.canvas.restore_region(self.background);self.ax.draw_artist(self.rubber);self.canvas.blit(self.ax.bbox)
            return
        if self.drag is None or e.x is None or e.y is None:return
        x,y,xlim,ylim,inv=self.drag;delta=inv.transform((e.x,e.y))-inv.transform((x,y))
        xlim_new=tuple(np.asarray(xlim)-delta[0]);ylim_new=tuple(np.asarray(ylim)-delta[1])
        if not (all(map(math.isfinite,xlim_new)) and all(map(math.isfinite,ylim_new))):return
        self._pan_last_xy=(e.x,e.y)
        prepare=getattr(self.canvas,'_pan_prepare',None)
        if prepare is not None and prepare(xlim_new,ylim_new):
            self._pan_dirty=False
            self.drag=(e.x,e.y,self.ax.get_xlim(),self.ax.get_ylim(),self.ax.transData.inverted().frozen())
            timer=getattr(self,'_pan_settle_timer',None)
            if timer is not None:timer.stop()
            return
        self.ax.set_xlim(xlim_new,emit=False);self.ax.set_ylim(ylim_new,emit=False)
        if self._draw_live_pan():
            timer=getattr(self,'_pan_settle_timer',None)
            if timer is not None:timer.start()
            return
        self._pan_dirty=True
        timer=getattr(self,'_pan_settle_timer',None)
        if timer is not None:timer.stop()
        self._commit_pan(recapture=True)
    def release(self,e):
        if self.zoom is not None:
            pixel,inv=self.zoom
            if (getattr(e,'name','')=='figure_leave_event' or e.button!=MouseButton.RIGHT or e.x is None or e.y is None
                    or getattr(self.canvas,'die_move_active',False)):
                self.cancel_zoom();return
            end=np.clip([e.x,e.y],self.ax.bbox.min,self.ax.bbox.max)
            dragged=self.rubber is not None
            self.cancel_zoom();a,b=inv.transform([pixel,end])
            if np.linalg.norm(end-pixel)<4:
                if not dragged and self.on_context and e.inaxes is self.ax:self.on_context(e,b)
                return
            center=(a+b)/2
            ratio=self.ax.bbox.width/max(1.,self.ax.bbox.height)
            size=np.abs(b-a);w=max(size[0],size[1]*ratio);size=np.array([w,w/ratio])
            self.history()
            self.ax.set_xlim(center[0]+np.array([-.5,.5])*size[0]);self.ax.set_ylim(center[1]+np.array([-.5,.5])*size[1]);self.history()
            if not getattr(self.canvas,'_managed_viewport',False):self.canvas.draw_idle()
            return
        if self.drag is not None and (getattr(e,'name','')=='figure_leave_event' or e.button==MouseButton.MIDDLE):
            self.cancel()
