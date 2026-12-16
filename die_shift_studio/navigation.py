"""Pointer-centred wheel zoom and middle-button pan, following the reference UI."""
import math
import numpy as np
from matplotlib.backend_bases import MouseButton
from matplotlib.colors import to_rgba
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

class Navigation:
    def __init__(self,canvas,ax,on_context=None):
        self.canvas=canvas;self.ax=ax;self.on_context=on_context;self.drag=None;self.zoom=None;self.rubber=None;self.background=None
        self._pan_snapshot=None;self._pan_pending_limits=None;self._pan_blitted=False;self._draw_serial=0;self._pan_wait_draw=-1
        self.ids=[canvas.mpl_connect(event,fn) for event,fn in
                  [('scroll_event',self.scroll),('button_press_event',self.press),
                   ('motion_notify_event',self.motion),('button_release_event',self.release),
                   ('figure_leave_event',self.release),('resize_event',self._on_resize),
                   ('draw_event',self._on_draw)]]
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

    def _on_draw(self,_=None):
        self._draw_serial=getattr(self,'_draw_serial',0)+1

    def _on_resize(self,_=None):
        # Drop old-dimension pan snapshot before cancel() so resize never blits stale bounds.
        self._pan_snapshot=None;self._pan_blitted=False
        self.cancel()

    def _invalidate_scene_cache(self):
        sr=getattr(self.canvas,'_scene_renderer',None)
        if sr is not None:
            sr.invalidate_feedback()
            sr.selection_background=None
            sr.selection_images.clear()
            sr.unselected_key=None

    def _capture_pan_snapshot(self):
        try:
            renderer=self.canvas.get_renderer()
            buf=np.asarray(renderer.buffer_rgba())
            h,w_px=buf.shape[:2]
            x0=max(0,int(math.floor(self.ax.bbox.x0)));x1=min(w_px,int(math.ceil(self.ax.bbox.x1)))
            y0=max(0,int(math.floor(self.ax.bbox.y0)));y1=min(h,int(math.ceil(self.ax.bbox.y1)))
            if x1<=x0 or y1<=y0:return None
            row0=h-y1;row1=h-y0
            snap=buf[row0:row1,x0:x1].copy()
            bg=np.clip(np.rint(np.asarray(to_rgba(self.ax.get_facecolor()))*255),0,255).astype(np.uint8)
            bg[3]=255
            return (x0,y0,x1,y1,row0,row1,h,w_px,snap,bg)
        except Exception:
            return None

    def _blit_pan(self,dx_px,dy_px):
        snap_info=getattr(self,'_pan_snapshot',None)
        if snap_info is None:return False
        x0,y0,x1,y1,row0,row1,snap_h,snap_w,snap,bg=snap_info
        ph,pw=snap.shape[:2]
        if abs(dx_px)>int(pw*.65) or abs(dy_px)>int(ph*.65):return False
        try:
            renderer=self.canvas.get_renderer()
            buf=np.asarray(renderer.buffer_rgba())
            if buf.shape[:2]!=(snap_h,snap_w):return False
            # Matplotlib e.y grows upward; Agg buffer rows grow downward.
            dy_row=-dy_px
            sx0=max(0,-dx_px);dx0=max(0,dx_px);cw=pw-abs(dx_px)
            sy0=max(0,-dy_row);dy0=max(0,dy_row);ch=ph-abs(dy_row)
            if buf.flags.writeable:
                dst=buf[row0:row1,x0:x1]
                if dx_px>0:dst[:,:dx_px]=bg
                elif dx_px<0:dst[:,pw+dx_px:]=bg
                if dy_row>0:dst[:dy_row,:]=bg
                elif dy_row<0:dst[ph+dy_row:,:]=bg
                if cw>0 and ch>0:
                    dst[dy0:dy0+ch,dx0:dx0+cw]=snap[sy0:sy0+ch,sx0:sx0+cw]
            else:
                shifted=np.empty_like(snap);shifted[:]=bg
                if cw>0 and ch>0:
                    shifted[dy0:dy0+ch,dx0:dx0+cw]=snap[sy0:sy0+ch,sx0:sx0+cw]
                gc=renderer.new_gc();gc.set_clip_rectangle(self.ax.bbox)
                renderer.draw_image(gc,x0,y0,shifted[::-1]);gc.restore()
            self.canvas.blit(self.ax.bbox)
            if not getattr(self,'_pan_blitted',False):
                self._invalidate_scene_cache()
            self._pan_blitted=True
            return True
        except Exception:
            return False

    def _commit_pan_limits(self,*,recapture=False):
        pending=getattr(self,'_pan_pending_limits',None)
        self._pan_pending_limits=None
        if pending is None:
            if getattr(self,'_pan_blitted',False) and getattr(self,'_pan_snapshot',None) is not None:
                self._blit_pan(0,0)
            self._pan_blitted=False
            return False
        xlim_new,ylim_new,ex,ey=pending
        orig_x=self.ax.get_xlim();orig_y=self.ax.get_ylim()
        self._pan_blitted=False
        if np.allclose(orig_x,xlim_new,rtol=0.,atol=0.) and np.allclose(orig_y,ylim_new,rtol=0.,atol=0.):
            if getattr(self,'_pan_snapshot',None) is not None:
                self._blit_pan(0,0);self._pan_blitted=False
            return False
        self.ax.set_xlim(xlim_new);self.ax.set_ylim(ylim_new)
        if recapture and self.drag is not None:
            self.drag=(ex,ey,self.ax.get_xlim(),self.ax.get_ylim(),self.ax.transData.inverted().frozen())
            self._pan_snapshot=None
            self._pan_wait_draw=getattr(self,'_draw_serial',0)
        if not getattr(self.canvas,'_managed_viewport',False):self.canvas.draw_idle()
        return True

    def _settle_pan(self):
        if self.drag is None:
            self._pan_pending_limits=None;self._pan_snapshot=None;self._pan_blitted=False;return
        self._commit_pan_limits(recapture=True)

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
            if self.zoom is not None:return
            if self.drag is not None:self.cancel()
            from .resources import set_ui_interaction
            set_ui_interaction(True,self)
            self.history();self.drag=(e.x,e.y,self.ax.get_xlim(),self.ax.get_ylim(),self.ax.transData.inverted().frozen())
            self._pan_pending_limits=None;self._pan_blitted=False;self._pan_wait_draw=-1
            self._invalidate_scene_cache()
            self._pan_snapshot=self._capture_pan_snapshot()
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

    def cancel(self):
        self.cancel_zoom()
        timer=getattr(self,'_pan_settle_timer',None)
        if timer is not None:timer.stop()
        if self.drag is not None:
            self.drag=None
            if getattr(self,'_pan_pending_limits',None) is not None or getattr(self,'_pan_blitted',False):
                self._commit_pan_limits(recapture=False)
            self._pan_snapshot=None;self._pan_pending_limits=None;self._pan_blitted=False
            self.history()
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
        if getattr(self,'_pan_snapshot',None) is None and getattr(self,'_pan_wait_draw',-1)!=getattr(self,'_draw_serial',0):
            self._pan_snapshot=self._capture_pan_snapshot()
        dx_px=int(round(e.x-x));dy_px=int(round(e.y-y))
        if getattr(self,'_pan_snapshot',None) is not None and self._blit_pan(dx_px,dy_px):
            self._pan_pending_limits=(xlim_new,ylim_new,e.x,e.y)
            timer=getattr(self,'_pan_settle_timer',None)
            if timer is not None:timer.start()
            return
        self._pan_pending_limits=(xlim_new,ylim_new,e.x,e.y)
        timer=getattr(self,'_pan_settle_timer',None)
        if timer is not None:timer.stop()
        self._commit_pan_limits(recapture=True)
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
