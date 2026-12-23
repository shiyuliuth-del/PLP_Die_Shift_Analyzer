"""Nominal shared A/B/C regions and independently draggable source endpoints."""
from collections import Counter,OrderedDict,defaultdict
from dataclasses import replace
import time
import math
import numpy as np
import shapely
from .moving_pair import boundary_pose,relative_pose
from .between_motion import ENDPOINT_LABELS,LABELS,STATIONARY,endpoint_modes,lookup_mode,mode_label,parse_die_mode
from matplotlib.collections import LineCollection,PatchCollection,PathCollection
from matplotlib.colors import to_rgba
from matplotlib.lines import Line2D
from matplotlib.markers import MarkerStyle
from matplotlib.patches import Rectangle
from matplotlib.path import Path
from matplotlib.transforms import IdentityTransform
from .reconstruction import normalize_via_refs,transform
from .qt_compat import Qt,QtCore,QtWidgets as W
from .reconstruction_events import zone_key,active_region,color_for,PALETTE,RANK
from .edit_history import record

CUT_COLOR='#237ab9'
SECOND_CUT_COLOR=CUT_COLOR
FREE_CUT_COLOR='#29985a'
WARNING_COLOR='#b570b8'
FOLLOW_COLOR='#c9b3eb'
FOLLOW_ALPHA=.45
LOW_PALETTE={'red':'#deb8bc','yellow':'#e3d5b2','green':'#c6d8cb','pending':'#dfe2e6'}
STAGED_STYLE={
    '忽略·随动':('#c9b3eb44','#7f4ec2'),
    '忽略·静止':('#f3d49344','#b87c24'),
    '取消忽略':('#b8d8c044','#2f8f5b'),
    '删除动区':('#ed9fa444','#c44a3d'),
    '删除全部动区':('#ed9fa444','#c44a3d'),
    '固定过孔随动':('#c9b3eb55','#7f4ec2'),
    '固定过孔静止':('#d9dde255','#6c7886'),
    '动区间随动':('#a6d4c555','#2a8568'),
}


def _lines(g):
    if g is None or g.is_empty:return []
    tid=int(shapely.get_type_id(g))
    if tid==1:return [shapely.get_coordinates(g)]
    if tid==0:return [np.repeat(shapely.get_coordinates(g),2,axis=0)]
    if tid==5:return [shapely.get_coordinates(q) for q in g.geoms if not q.is_empty]
    if tid in (4,7):return [xy for q in g.geoms for xy in _lines(q)]
    return []


def _in_view(bounds,view):
    return bounds[0]<=view[2] and bounds[2]>=view[0] and bounds[1]<=view[3] and bounds[3]>=view[1]


def _segment_distance(points,x,y):
    a=points[:-1];v=np.diff(points,axis=0);norm=np.sum(v*v,axis=1)
    t=np.clip(np.sum((np.array([x,y])-a)*v,axis=1)/np.maximum(norm,1e-20),0,1)
    return float(np.min(np.linalg.norm(a+t[:,None]*v-[x,y],axis=1)))


def display_material(data,visible_layers):
    """The canvas base uses the same copper as full DRC and preview export."""
    data=data or {}
    following={(q['layer'],q['index']) for q in data.get('pieces',()) if q.get('ignored_following')}
    copper={}
    for layer in visible_layers:
        for q in data.get('replacements',{}).get(layer,()):
            g=q['geometry']
            if not g.is_empty:copper[layer,q['indices'][0]]=g
    return copper,following


def between_color(rgb,mode):
    if mode==STATIONARY:return tuple(c*.69 for c in rgb)
    if mode=='follow_ep' or parse_die_mode(mode) is not None:return tuple(c*.72+v*.28 for c,v in zip(rgb,(.79,.70,.92)))
    if mode=='min':return tuple(c*.87 for c in rgb)
    if mode=='max':return tuple(c+(1-c)*.25 for c in rgb)
    return rgb


def hinge_style(mode):
    if mode==STATIONARY:return '#485267',':'
    if parse_die_mode(mode) is not None:return '#8a58af','-'
    if mode=='min':return '#2d6b68','-.'
    if mode=='max':return '#69a4ab','--'
    if mode=='average':return '#4a789e','--'
    return '#53778a','-'


class ReconstructionOverlay:
    def __init__(self,window):
        self.draft_frame=self.draft_data=self.draft_key=None;self.staged_overlay=None;self._stage_worker=None;self._stage_pending=None;self._stage_ref_keys={}
        self._stage_frame=None;self.between_views={};self.endpoint_views={};self.edge_views={};self.selected_edge=None
        self.w=window;self.artists={};self.stationary_artists={};self.cuts=None;self.stamp=self.table_stamp=None
        self.selected=self.selected_kind=None;self.hover=None;self.hover_key=None
        self.hover_edge_geometry=None
        self.end_artists=[];self.region_artists=[];self.arrow_artists=[];self.path_cache=OrderedDict();self.handles={};self.union_cache=OrderedDict();self.labels=[];self.staged_tags=[];self.text_sizes={};self.zone_views={};self.zone_low={};self.zone_clips=OrderedDict()
        self.rigid_clips=OrderedDict();self._scene_cache=OrderedDict();self._last_handles_spread=False
        self.pulse_timer=QtCore.QTimer(window);self.pulse_timer.setInterval(33);self.pulse_timer.timeout.connect(self.pulse)
    def active(self):return self.w.reconstruction_toggle.isChecked()
    @staticmethod
    def _key(q):return q['layer'],int(q['index']),normalize_via_refs(q.get('via_refs',q['vias'])),q.get('route_identity')
    def data(self):
        frame=self.w.current_frame
        if getattr(self,'draft_frame',None) is not None:
            if self.draft_frame is frame:return self.draft_data
            self.draft_frame=self.draft_data=None
        return (frame or {}).get('reconstruction')
    def stage(self,*,after_failed_drag=False):
        w=self.w;frame=w.current_frame
        cfg=w.view_settings;previous=w._applied_preview_settings
        if previous is None:
            # The first frame may still be running when the editor opens.
            # Preserve pending geometry until an applied baseline is available.
            from .settings import ViewSettings
            previous=ViewSettings()
        key=cfg.reconstruction_key()
        if not after_failed_drag and self._stage_frame is frame and self.staged_overlay and self.staged_overlay['key']==key:return
        self._stage_frame=frame
        if key==previous.reconstruction_key():
            self._cancel_stage_worker()
            self.draft_frame=self.draft_data=self.draft_key=None;self.staged_overlay=None;self.stamp=None;return
        solver=getattr(getattr(w,'engine',None),'reconstructor',None)
        geo=solver.model.cache.layers if solver is not None else (w.geometry_cache.layers if getattr(w,'geometry_cache',None) is not None else {})
        rdl_refs=set();via_refs=set();between_refs=set();staged_boxes=[];actions={}
        def tag(ref,label):
            items=actions.setdefault(ref,[])
            if label not in items:items.append(label)
        cur_ignored=set(cfg.reconstruction_ignored);prev_ignored=set(previous.reconstruction_ignored)
        cur_follow=set(cfg.reconstruction_following);prev_follow=set(previous.reconstruction_following)
        for ref in sorted(cur_ignored-prev_ignored):
            rdl_refs.add(ref);tag(ref,'忽略·随动' if ref in cur_follow else '忽略·静止')
        for ref in sorted(prev_ignored-cur_ignored):
            rdl_refs.add(ref);tag(ref,'取消忽略')
        for ref in sorted(cur_follow^prev_follow):
            rdl_refs.add(ref)
            if ref in cur_ignored:tag(ref,'忽略·随动' if ref in cur_follow else '忽略·静止')
        from .manual_regions import ordered_boxes
        old_boxes=Counter(ordered_boxes(previous))
        for row in ordered_boxes(cfg):
            if old_boxes[row]:
                old_boxes[row]-=1
            else:
                _,layer,vertices=row
                staged_boxes.append((layer,shapely.Polygon(vertices)))
        for name in ('ignored','following','forced','angles','intervals','added','deleted','regions','boxes','angle_boxes','box_starts','box_excluded','cuts','extra_cuts','second_cuts','dropped_cuts','fixed_via_follows','between_overrides','endpoint_overrides','via_crossing_overrides','hinge_edge_overrides'):
            field='reconstruction_'+name
            cur=set(getattr(cfg,field));prev=set(getattr(previous,field))
            for row in cur^prev:
                if name in ('boxes','angle_boxes','regions'):
                    g=shapely.Polygon(row[1]) if name!='regions' else shapely.box(*row[1]);layer=row[0]
                    if layer in geo:
                        for i in np.flatnonzero(shapely.intersects(geo[layer]['geometry'],g)):
                            ref=(layer,int(i));rdl_refs.add(ref);tag(ref,'框选动区')
                elif name=='fixed_via_follows':
                    ref=(str(row[0]),int(row[1]));via_refs.add(ref)
                    tag(ref,'固定过孔随动' if row in cur else '固定过孔静止')
                elif name in ('between_overrides','endpoint_overrides'):
                    ref=(str(row[0]),int(row[1]));between_refs.add(ref);rdl_refs.add(ref)
                    tag(ref,'动区间随动' if name=='between_overrides' else '端点随动')
                else:
                    ref=(str(row[0]),int(row[1]));rdl_refs.add(ref)
                    if name=='deleted' and row in cur:tag(ref,'删除动区')
                    elif name=='added' and row in cur:tag(ref,'新增动区')
                    elif name=='angles':tag(ref,'旋转边界')
                    elif name=='via_crossing_overrides':tag(ref,'边界过孔位置限制')
                    elif name=='hinge_edge_overrides':tag(ref,'单侧边线随动')
                    elif name in ('intervals','cuts','extra_cuts','second_cuts'):tag(ref,'调整动区')
                    elif name=='box_excluded' and row in cur:tag(ref,'删除动区')
        if cfg.reconstruction_two_moving_zones!=previous.reconstruction_two_moving_zones and solver is not None:
            for ref,vias in solver.vias_by_target.items():
                if len(vias)==2:
                    rdl_refs.add(ref);tag(ref,'调整动区')
        all_refs=rdl_refs|via_refs
        self.staged_overlay=dict(refs=all_refs,between_refs=between_refs,boxes=tuple(staged_boxes),actions={k:tuple(v) for k,v in actions.items()},key=key,previous=previous)
        if frame and frame.get('reconstruction') and solver is not None and rdl_refs and not getattr(w,'_in_animation',False):
            data=frame['reconstruction']
            draft_refs=all_refs
            # Only recompute refs whose per-ref settings changed since the last draft
            # on this same frame, instead of rebuilding every previously staged shape.
            def ref_sig(target):
                return (target in cfg.reconstruction_ignored,target in cfg.reconstruction_following,target in cfg.reconstruction_forced,target in cfg.reconstruction_box_excluded,
                        tuple(r for r in cfg.reconstruction_intervals if (r[0],r[1])==target),
                        tuple(r for r in cfg.reconstruction_angles if (r[0],r[1])==target),
                        tuple(r for r in cfg.reconstruction_via_crossing_overrides if r[:2]==target),
                        tuple(r for r in cfg.reconstruction_hinge_edge_overrides if r[:2]==target),
                        tuple(r for r in cfg.reconstruction_added if (r[0],r[1])==target),
                        tuple(r for r in cfg.reconstruction_deleted if (r[0],r[1])==target),
                        tuple(r for r in cfg.reconstruction_cuts if (r[0],r[1])==target),
                        tuple(r for r in cfg.reconstruction_extra_cuts if (r[0],r[1])==target),
                        tuple(r for r in cfg.reconstruction_second_cuts if (r[0],r[1])==target),
                        tuple(r for r in cfg.reconstruction_dropped_cuts if (r[0],r[1])==target),
                        tuple(r for r in cfg.reconstruction_between_overrides if (r[0],r[1])==target),
                        tuple(r for r in cfg.reconstruction_endpoint_overrides if (r[0],r[1])==target),
                        tuple(r for r in cfg.reconstruction_box_starts if (r[0],r[1])==target),
                        cfg.reconstruction_between_motion,
                        cfg.reconstruction_boxes,cfg.reconstruction_angle_boxes,cfg.reconstruction_box_order,cfg.reconstruction_regions,
                        cfg.reconstruction_style,cfg.reconstruction_boundary_mode,cfg.reconstruction_allow_moving_pad)
            reuse_draft=(self.draft_frame is frame and self.draft_data is not None and self._stage_ref_keys.keys()<=rdl_refs)
            base_frame=dict(frame,reconstruction=self.draft_data) if reuse_draft else frame
            prev_sigs=self._stage_ref_keys if reuse_draft else {}
            new_sigs={ref:ref_sig(ref) for ref in rdl_refs}
            dirty_refs=sorted(ref for ref in rdl_refs if prev_sigs.get(ref)!=new_sigs[ref])
            drag=w.cut_drag
            retained=drag.retained
            if retained is not None and retained['frame'] is frame and retained.get('live_key', (None,))[0]==key:
                edited=set(dirty_refs)==retained['refs']
                if edited and self.draft_frame is frame and self.draft_key==key:
                    self._stage_ref_keys=new_sigs
                    self.draft_data=dict(self.draft_data,draft_refs=draft_refs)
                    dirty_refs=[]
                    reuse_draft=True
                if edited and (drag.worker is not None or drag.pending is not None):
                    # Pointer release and its already running local preview
                    # share the same inputs. Paint tags now and let it publish
                    # the draft, without a second synchronous solver call.
                    self._cancel_stage_worker();self.stamp=None
                    return
            if not dirty_refs and reuse_draft:
                self.draft_key=key
                self.draft_data=dict(self.draft_data,draft_refs=draft_refs)
            else:
                piece_count=sum(1 for q in data['pieces'] if (q['layer'],q['index']) in dirty_refs)
                if (piece_count>8 or between_refs.intersection(dirty_refs) or drag.worker is not None or after_failed_drag) and not getattr(w,'_closing',False):
                    # Heavy multi-zone polygon: paint staged markers immediately on the main
                    # thread and compute the local draft asynchronously so the UI never hangs.
                    self._stage_pending=(frame,base_frame,solver,cfg,dirty_refs,new_sigs,draft_refs,key)
                    self._start_stage_worker()
                else:
                    self._cancel_stage_worker()
                    from .reconstruction_zones import live_serial
                    local=base_frame
                    for ref in dirty_refs:
                        try:local=live_serial(solver,cfg,local,ref,draft=True)
                        except (ValueError,shapely.errors.GEOSException) as exc:w.log_bus.emit(f'待算局部预览 {ref[0]} #{ref[1]+1}：{exc}')
                    self.draft_frame=frame;self.draft_key=key;self._stage_ref_keys=new_sigs
                    self.draft_data=dict(local['reconstruction'],draft_refs=draft_refs)
        elif frame and frame.get('reconstruction') and solver is not None:
            self._cancel_stage_worker()
            data=frame['reconstruction']
            self.draft_frame=frame;self.draft_key=key;self._stage_ref_keys={}
            general=('reconstruction_style','reconstruction_boundary_mode','reconstruction_die_mode')
            draft_refs={ (q['layer'],q['index']) for q in data['pieces']} if any(getattr(cfg,name)!=getattr(previous,name) for name in general) else all_refs
            self.draft_data=dict(data,draft_refs=draft_refs)
        self.stamp=None

    def _cancel_stage_worker(self):
        self._stage_pending=None
        if self._stage_worker is not None:
            self._stage_worker.cancelled.set()

    def _start_stage_worker(self):
        if self._stage_worker is not None:
            self._stage_worker.cancelled.set()
            return
        if self._stage_pending is None or getattr(self.w,'_closing',False):return
        from .gui import Worker
        from .reconstruction_zones import live_serial
        frame,base_frame,solver,cfg,dirty_refs,new_sigs,draft_refs,key=self._stage_pending
        self._stage_pending=None
        def work(_):
            local=base_frame
            for ref in dirty_refs:
                local=live_serial(solver,cfg,local,ref,draft=True)
            return local
        worker=Worker(work,self.w)
        self._stage_worker=worker
        def accepted(local):
            if worker.cancelled.is_set() or getattr(self.w,'_closing',False):return
            if self.w.current_frame is not frame or not getattr(self.w,'reconstruction_pending',False):return
            if self.w.view_settings.reconstruction_key()!=key:return
            self.draft_frame=frame;self.draft_key=key;self._stage_ref_keys=new_sigs
            self.draft_data=dict(local['reconstruction'],draft_refs=draft_refs)
            try:
                self.stamp=None;self.draw();self.w.selection.draw(redraw=False);self.w.render_scene()
            except Exception:
                from traceback import format_exc
                rejected(format_exc());return
            self.w.finish_reconstruction_edit(key,local)
        def finished():
            if self._stage_worker is worker:self._stage_worker=None
            worker.deleteLater()
            if getattr(self.w,'_closing',False):
                QtCore.QTimer.singleShot(0,self.w.close)
            elif self._stage_pending is not None:
                self._start_stage_worker()
        worker.done.connect(accepted)
        def rejected(message):
            if worker.cancelled.is_set() or self.w.current_frame is not frame or self.w.view_settings.reconstruction_key()!=key:return
            if not self.w.rollback_reconstruction_edit(message,key):
                self.w.log_bus.emit('待计算动区预览未生成：\n'+message,'ERROR')
        worker.failed.connect(rejected)
        worker.finished.connect(finished)
        worker.start()

    def pieces(self):return [q for q in (self.data() or {}).get('pieces',()) if self.active() and (box:=self.w.visible_boxes.get(q['layer'])) is not None and box.isChecked()]
    def piece_for(self,key):return next((q for q in self.pieces() if self._key(q)==key),None)

    def linked_regions(self,piece):
        """Return the visible regions connected by the same box selection."""
        if piece.get('independent_cut'):return [piece],set()
        unlinked=set(self.w.view_settings.reconstruction_unlinked_boxes)
        groups=set(piece.get('box_groups',()))-unlinked
        regions=[piece]
        if not groups:return regions,groups
        source=piece['layer'],piece['index']
        pending=[q for q in self.pieces() if (q['layer'],q['index'])!=source and q.get('box_groups')
                 and not q.get('box_invalid') and not q.get('independent_cut')]
        while pending:
            matched=[q for q in pending if groups.intersection(q['box_groups'])]
            if not matched:break
            regions.extend(matched)
            groups.update(g for q in matched for g in q['box_groups'] if g not in unlinked)
            used={id(q) for q in matched}
            pending=[q for q in pending if id(q) not in used]
        return regions,groups
    def handle_geometries(self,pieces):
        frame=self.w.current_frame or {};result={};groups={}
        for q in pieces:
            plan=q.get('route_plan')
            for kind,side,name in (('moved',0,'moved_cut'),('extra',1,'extra_cut')):
                g=q.get(name);key=(self._key(q),kind)
                if getattr(self.w,'reconstruction_pending',False) and not self.w.view_settings.reconstruction_auto and getattr(self,'draft_frame',None) is not frame:
                    staged=[];changed=False
                    for member in q.get('graph_members',(q,)):
                        route=member.get('route_plan')
                        if route is None:continue
                        saved=next((row for row in self.w.view_settings.reconstruction_intervals if (row[0],row[1],row[2],normalize_via_refs(row[3]),row[4])==(*route.key,route.identity)),None)
                        part=None
                        if saved is not None:
                            from .reconstruction_edits import apply_via_crossing,via_crossing_map,blade_angles
                            cfg=self.w.view_settings
                            route=apply_via_crossing(route,via_crossing_map(cfg))
                            angles,_=blade_angles(cfg,route,*saved[-2:],member.get('boundary_angles',(0.,0.)))
                            part=route.partition(*saved[-2:],angles,tight=True)
                        if part is None:
                            if member.get(name) is not None:staged.append(member[name])
                            continue
                        staged.append(transform(part['far' if side else 'near'],*boundary_pose(q,frame,side)));changed=True
                    if changed:g=shapely.union_all(staged)
                if g is None:continue
                if q.get('graph_members'):
                    # The merged zone owns this blade/dot. Its first member may
                    # start at an unrelated port on the other end of a plane.
                    result[key]=g
                elif plan is not None and g.geom_type=='Point':
                    local=plan.pad_handle(side)
                    local=transform(local,*boundary_pose(q,frame,side))
                    result[key]=local
                    anchor=tuple(np.round(np.asarray(plan.route.coords[0 if side==0 else -1]),7))
                    groups.setdefault((q['layer'],kind,q['die'] if side==0 else -1,anchor),[]).append((key,g,local))
                else:result[key]=g
        # Same-pad branch handles must remain individually pickable at any zoom.
        self._last_handles_spread=False
        for rows in groups.values():
            if len(rows)<2:continue
            self._last_handles_spread=True
            center=np.asarray(self.w.ax.transData.transform(rows[0][1].coords[0]))
            angles=[]
            for key,actual,display in rows:
                d=self.w.ax.transData.transform(display.coords[0])-center
                angles.append(float(np.arctan2(d[1],d[0])))
            order=np.argsort(angles);angles=np.unwrap(np.array(angles)[order])
            for i in range(1,len(angles)):
                if angles[i]-angles[i-1]<min(1.,2*np.pi/max(3,len(rows))):angles[i]=angles[i-1]+min(1.,2*np.pi/max(3,len(rows)))
            radius=max(20.,9*len(rows))
            placed=[]
            for j,angle in zip(order,angles):
                direction=np.array([np.cos(angle),np.sin(angle)]);distance=radius
                point=center+distance*direction
                # Angular spreading can wrap for many branches; retain a strict
                # screen-space pick distance even in that degenerate case.
                while any(np.linalg.norm(point-other)<23. for other in placed):
                    distance+=24.;point=center+distance*direction
                placed.append(point)
                result[rows[j][0]]=shapely.Point(self.w.ax.transData.inverted().transform(point))
        return result

    def dragged_handle(self):
        drag=getattr(self.w,'cut_drag',None)
        if drag is None:return None
        edit=drag.state or drag.retained
        if edit is None or edit.get('marker') is None:return None
        frame=self.w.current_frame
        if drag.state is None and self.draft_frame is frame and self.draft_data is not None:
            if self.draft_key==self.w.view_settings.reconstruction_key():
                # The solved merge owns its new outer blades. A retained
                # pointer marker must not hide them, even in manual mode.
                drag.retained=None
                return None
        if frame is edit['frame'] or frame is edit.get('live_frame'):return edit
        drag.retained=None
        return None

    @staticmethod
    def original_handles(q,kind,edit):
        if edit is None:return ()
        identities={getattr(member.get('route_plan'),'identity',None) for member in q.get('graph_members',(q,))}
        return tuple(row for row in edit['edited_handles'] if row['kind']==kind and row['ref']==(q['layer'],q['index'])
                     and not identities.isdisjoint(row['identities']))

    @staticmethod
    def owns_handle(q,kind,edit):
        return bool(ReconstructionOverlay.original_handles(q,kind,edit))

    def risk_bank(self):
        evidence=getattr(getattr(self.w,'reconstruction_yield',None),'evidence',None)
        if evidence and evidence.get('configuration')==(self.data() or {}).get('configuration'):
            return evidence
        return None

    def draw_stationary_pattern(self,clips,viewport):
        ax=self.w.ax
        if clips:
            width,height,dpi=viewport
            pitch=14*dpi/72
            xs,ys=np.meshgrid(np.arange(pitch/4,width+pitch,pitch),np.arange(pitch/2,height,pitch/2))
            xs[1::2]+=pitch/2
            offsets=np.column_stack((xs.ravel()/width,ys.ravel()/height))
        for layer,paths in clips.items():
            artist=self.stationary_artists.get(layer)
            if artist is None:
                diamond=MarkerStyle('D')
                marker=diamond.get_path().transformed(diamond.get_transform())
                artist=PathCollection([marker],sizes=[5.],offset_transform=ax.transAxes,
                                      facecolors='#696d73',edgecolors='none',alpha=.68)
                artist.set_transform(IdentityTransform())
                ax.add_collection(artist,autolim=False)
                artist.set_clip_box(ax.bbox)
                self.stationary_artists[layer]=artist
            artist.set_offsets(offsets)
            artist.set_clip_path(Path.make_compound_path(*paths),ax.transData)
            artist.set_zorder(self.artists[layer,'C'].get_zorder()+.0005)
            artist.set_visible(True)
        for layer,artist in self.stationary_artists.items():
            if layer not in clips:artist.set_visible(False)

    def handle_color(self,piece,kind,policies=None):
        from .reconstruction_edits import key,via_crossing_map
        cfg=self.w.view_settings
        if policies is None:policies=via_crossing_map(cfg)
        side=1 if kind=='extra' else 0
        plan=piece.get('route_plan')
        allowed=policies.get((key(plan),side),plan.crosses_vias(side)) if plan is not None else False
        return FREE_CUT_COLOR if allowed else SECOND_CUT_COLOR if side else CUT_COLOR

    def draw(self):
        w=self.w
        if self.cuts is None or self.cuts.axes is not w.ax:
            self.artists={};self.stationary_artists={};self._scene_cache.clear()
            self.staged=PatchCollection([],facecolor='#5992b62a',edgecolor='#44698c',linestyles='--',linewidths=1.3,zorder=10);w.ax.add_collection(self.staged)
            self.warning=PatchCollection([],facecolor='none',edgecolor=WARNING_COLOR,linestyles='--',linewidths=.8,zorder=9.4);w.ax.add_collection(self.warning)
            self.problems=LineCollection([],colors='#b92d39',alpha=.7,linestyles='--',linewidths=.9,zorder=9.7);w.ax.add_collection(self.problems)
            self.low_problems=LineCollection([],colors='#b92d39',alpha=.28,linestyles=':',linewidths=.7,zorder=9.6);w.ax.add_collection(self.low_problems)
            self.cuts=LineCollection([],colors=CUT_COLOR,linewidths=2.2,zorder=11.5);w.ax.add_collection(self.cuts)
            self.second_cuts=LineCollection([],colors=SECOND_CUT_COLOR,linewidths=2.2,zorder=11.6);w.ax.add_collection(self.second_cuts)
            self.points=Line2D([],[],ls='none',marker='o',markersize=8,color=CUT_COLOR,markeredgecolor='white',markeredgewidth=.8,zorder=12);w.ax.add_line(self.points)
            self.second_points=Line2D([],[],ls='none',marker='o',markersize=8,color=SECOND_CUT_COLOR,markeredgecolor='white',markeredgewidth=.8,zorder=12);w.ax.add_line(self.second_points)
            self.free_points=Line2D([],[],ls='none',marker='o',markersize=8,color=FREE_CUT_COLOR,markeredgecolor='white',markeredgewidth=.8,zorder=12);w.ax.add_line(self.free_points)
            self.hinge_points=Line2D([],[],ls='none',marker='o',markersize=5,markerfacecolor='white',markeredgecolor='#36536e',markeredgewidth=1.,zorder=12.2);w.ax.add_line(self.hinge_points)
            self.painted_hinges=None
            self.edge_lines=LineCollection([],linewidths=1.7,zorder=11.8);w.ax.add_collection(self.edge_lines)
            self.edge_selected=LineCollection([],colors='#147dad',linewidths=3.2,zorder=12.4);w.ax.add_collection(self.edge_selected)
            self.edge_artwork=None
            self.stamp=None
        if self.active() and getattr(w,'reconstruction_pending',False) and self._stage_frame is not w.current_frame:
            self.stage()
        data=self.data() if self.active() else None;bank=self.risk_bank() if self.active() else None
        vis=tuple(k for k,v in w.visible_boxes.items() if v.isChecked());order=tuple(w.ordered_layers())
        nominal=bool((w.current_frame or {}).get('nominal_global'))
        threshold=w.params().failure_threshold if self.active() else None
        edit=self.dragged_handle() if data else None
        # During the gesture the moving handle is a single animated artist.
        # After release it is painted once in the static collection until the
        # committed frame takes ownership.
        dragging=edit is not None and w.cut_drag.state is edit
        edit_stamp=(id(edit),dragging,0 if dragging else id(edit['marker'])) if edit else None
        staged_info=self.staged_overlay if (self.active() and getattr(w,'reconstruction_pending',False)) else None
        allow_pad=w.view_settings.reconstruction_allow_moving_pad
        deleted=getattr(w,'pending_deleted_shapes',None) if self.active() and getattr(w,'reconstruction_pending',False) else None
        restored=getattr(w,'pending_restored_shapes',None) if self.active() and getattr(w,'reconstruction_pending',False) else None
        nodes=getattr(w,'pending_node_shapes',None) if self.active() and getattr(w,'reconstruction_pending',False) else None
        cleared=getattr(w,'_drc_cleared_figures',())
        catalogue_waivers=w.drc_waiver_summary()[2] if nominal and hasattr(w,'drc_waiver_summary') else {}
        waiver_stamp=(id(bank),cleared,tuple(sorted(catalogue_waivers.items())))
        if getattr(self,'waiver_stamp',None)!=waiver_stamp:
            self.waiver_stamp=waiver_stamp;self._nominal_waiver_cache={}
        viewport=(max(1.,w.ax.bbox.width),max(1.,w.ax.bbox.height),w.ax.figure.dpi)
        cfg=w.view_settings
        stamp=(id(data),id(bank),vis,w.view_bounds,order,nominal,threshold,edit_stamp,repr(w.layer_styles),id(staged_info),allow_pad,tuple(sorted(deleted)) if deleted else (),tuple(sorted(restored)) if restored else (),id(nodes),waiver_stamp,viewport,cfg.reconstruction_via_crossing_overrides)
        if stamp==self.stamp:self.draw_labels();return
        if getattr(self,'painted_reconstruction',None)!=id(data) and edit is None:
            if self.hover is not None:self.hover.set_visible(False)
            self.pulse_timer.stop();self.hover_key=None
        w.scene_renderer.invalidate_feedback()
        roles_map=w.roles()
        clean_scene=(data is not None and edit is None and staged_info is None and not deleted and not restored and not nodes
                     and not getattr(w,'reconstruction_pending',False) and not data.get('draft_refs'))
        scene_key=(stamp,tuple((k,roles_map.get(k)) for k in order)) if clean_scene else None
        if scene_key is not None:
            cached=self._scene_cache.get(scene_key)
            if (cached is not None and cached['data'] is data and cached['bank'] is bank
                    and (cached['spread_view'] is None or cached['spread_view']==(tuple(w.ax.get_xlim()),tuple(w.ax.get_ylim())))):
                self._scene_cache.move_to_end(scene_key)
                self.between_views=cached['between_views'];self.endpoint_views=cached['endpoint_views']
                self.edge_views=cached['edge_views'];self.zone_views=cached['zone_views'];self.zone_low=cached['zone_low']
                self.handles=cached['handles'];self.hit_items=cached['hit_items'];self.hit_geometry=cached['hit_geometry']
                c_paths=cached['paths'];c_colors=cached['colors']
                for key in c_paths:
                    if key not in self.artists:
                        artist=PatchCollection([],linewidths=0);w.ax.add_collection(artist);self.artists[key]=artist
                for (layer,k),artist in self.artists.items():
                    shapes=c_paths.get((layer,k),[]);artist.set_paths(shapes);artist.set_visible(bool(shapes));artist.set_facecolors(c_colors.get((layer,k),[]));artist.set_edgecolors('none')
                    artist.set_alpha(None)
                    artist.set_zorder(2+(order.index(layer) if layer in order else 0)/max(1,len(order))+.001*('BCA'.index(k)+1))
                self.draw_stationary_pattern(cached['stationary_clips'],viewport)
                self.staged.set_paths([]);self.staged.set_visible(False)
                for t in self.staged_tags:t.set_visible(False)
                self.problems.set_segments(cached['red']);self.problems.set_visible(bool(cached['red']))
                self.low_problems.set_segments(cached['low_red']);self.low_problems.set_visible(bool(cached['low_red']))
                self.warning.set_paths(cached['warnings']);self.warning.set_visible(bool(cached['warnings']))
                self.cuts.set_segments(cached['first']);self.cuts.set_visible(bool(cached['first']));self.second_cuts.set_segments(cached['second']);self.second_cuts.set_visible(bool(cached['second']))
                self.cuts.set_colors(cached['first_colors']);self.second_cuts.set_colors(cached['second_colors'])
                self.points.set_data(cached['dots']);self.points.set_visible(bool(cached['dots_vis']))
                self.second_points.set_data(cached['far_dots']);self.second_points.set_visible(bool(cached['far_dots_vis']))
                self.free_points.set_data(cached['free_dots']);self.free_points.set_visible(bool(cached['free_dots_vis']))
                self.show_hinges(cached['hinges'])
                edge_rows=cached['edge_rows']
                previous=self.edge_artwork
                same=previous is not None and len(previous)==len(edge_rows) and all(
                    a['id']==b['id'] and a['mode']==b['mode'] and a['geometry'] is b['geometry']
                    for a,b in zip(previous,edge_rows))
                if not same:
                    self.edge_artwork=edge_rows
                    self.edge_index=cached['edge_index'];self.edge_ids=cached['edge_ids']
                    self.edge_lines.set_segments(cached['edge_seg_xy'])
                    self.edge_lines.set_colors(cached['edge_seg_colors'])
                    self.edge_lines.set_linestyle(cached['edge_seg_styles'])
                self.edge_lines.set_visible(bool(cached['edge_seg_xy']))
                self.edge_selection(self.selected_edge if self.selected_edge in self.edge_views else None,redraw=False)
                self.draw_labels()
                self.painted_reconstruction=id(data)
                self.stamp=stamp
                return
        self.stamp=None;paths={};colors={};first=[];second=[];dots=[];far_dots=[];warnings=[];region_groups={};red=[];low_red=[];hinges=set()
        from .reconstruction_edits import key as plan_key,via_crossing_map
        from .branch_regions import editable_piece
        policies=via_crossing_map(cfg);first_colors=[];second_colors=[];free_dots=[]
        def add_handle(piece,kind,component):
            members=piece.get('graph_members')
            if policies and members:
                side=1 if kind=='extra' else 0
                allowed_vals=set()
                for m in members:
                    mp=m.get('route_plan')
                    allowed_vals.add(policies.get((plan_key(mp),side),mp.crosses_vias(side)) if mp is not None else False)
                    if len(allowed_vals)>1:break
                if len(allowed_vals)>1:
                    piece=editable_piece(piece,component.centroid.coords[0],kind)
                    color=self.handle_color(piece,kind,policies)
                else:
                    allowed=next(iter(allowed_vals),False)
                    color=FREE_CUT_COLOR if allowed else SECOND_CUT_COLOR if side else CUT_COLOR
            else:
                color=self.handle_color(piece,kind,policies)
            if component.geom_type in ('Point','MultiPoint'):
                dots_for_cut=free_dots if color==FREE_CUT_COLOR else far_dots if kind=='extra' else dots
                dots_for_cut.extend(shapely.get_coordinates(component))
            else:
                lines=_lines(component)
                segments,palette=(second,second_colors) if kind=='extra' else (first,first_colors)
                segments.extend(lines);palette.extend([color]*len(lines))
        self.between_views={};self.endpoint_views={};self.edge_views={};active_by_ref=defaultdict(list)
        self.zone_views={};self.zone_low={}
        _CACHE_LIMIT=2048
        def patch(g):
            gid=id(g);previous=self.path_cache.get(gid)
            if previous is not None and previous[0] is g:
                self.path_cache.move_to_end(gid);return previous[1]
            item=(g,w.geometry_patch(g))
            self.path_cache[gid]=item
            if len(self.path_cache)>_CACHE_LIMIT:self.path_cache.popitem(last=False)
            return item[1]
        if not self.active():self.clear_hover()
        current=self.pieces();self.handles=self.handle_geometries(current)
        self.hit_items=[]
        # Draw the exact final replacement once. Independently filling A/B/C
        # creates seams and omits copper added by continuity compensation.
        copper,following=display_material(data,vis)
        verified=bool((data or {}).get('constraints_complete'))
        unchecked=set((data or {}).get('draft_refs',()))
        for q in current:
            ref=(q['layer'],q['index'])
            edited=bool(edit and ref in edit['refs'])
            status=color_for(q,bank,nominal,checked=verified or bool(unchecked and ref not in unchecked))
            waived=False
            if status=='yellow':
                if nominal and bank and ref in catalogue_waivers:
                    from .extreme_filter import ProblemIndex
                    zk=zone_key(q)
                    if zk not in self._nominal_waiver_cache:
                        risk=bank['zones'][zk]
                        index=ProblemIndex(bank['grid'],risk['clauses'],catalogue_waivers[ref])
                        self._nominal_waiver_cache[zk]=not (index.total or index.zero)
                    waived=self._nominal_waiver_cache[zk]
                elif not nominal and ref in cleared:waived=True
                if waived:status='green'
            if ref in unchecked or (edited and (dragging or not verified)):status='pending'
            is_low=False
            if status in ('red','yellow') and bank and 0<threshold<1:
                prob=(bank.get('zones',{}).get(zone_key(q)) or {}).get('probability')
                is_low=bool(prob and prob.get('upper',1.)<=threshold)
            gactive=active_region(q)
            material=copper.get(ref)
            if material is not None and not gactive.is_empty and not q.get('connection_failed'):
                key=(id(material),id(gactive))
                clip=self.zone_clips.get(key)
                if clip is not None and clip[0] is material and clip[1] is gactive:
                    self.zone_clips.move_to_end(key)
                else:
                    clip=(material,gactive,gactive if material.covers(gactive) else material.intersection(gactive))
                    self.zone_clips[key]=clip
                    if len(self.zone_clips)>_CACHE_LIMIT:self.zone_clips.popitem(last=False)
                gactive=clip[2]
            zk=zone_key(q)
            self.zone_views[zk]=(q,status,gactive);self.zone_low[zk]=is_low
            paint_status=('low_'+status) if is_low else status
            if not q.get('connection_failed') and not gactive.is_empty:active_by_ref[ref].append(gactive)
            if not gactive.is_empty and _in_view(gactive.bounds,w.view_bounds):
                region_groups.setdefault((*ref,'A',paint_status),{})[id(gactive)]=gactive
                if status=='red':
                    outline=q.get('diagnostic_outline') if not nominal else None
                    (low_red if is_low else red).extend(_lines(gactive.boundary if outline is None else outline))
                if q.get('routing_recovered') and not waived:warnings.append(patch(gactive))
            if q.get('box_invalid'):continue
            for edge in q.get('hinge_edges',()):
                if not edge['geometry'].is_empty and _in_view(edge['geometry'].bounds,w.view_bounds):self.edge_views[edge['id']]=edge
            if (pin:=q.get('posed_hinge',q.get('hinge'))) is not None and not any(self.original_handles(q,kind,edit) for kind in ('moved','extra')):
                hinges.add(tuple(pin.coords[0]))
            for kind,target in (('moved','moved_cut'),('extra','extra_cut')):
                face=self.handles.get((self._key(q),kind),q.get(target))
                if face is not None and not allow_pad:
                    if face.geom_type in ('Point','MultiPoint'):continue
                    if face.geom_type=='GeometryCollection':
                        face=shapely.GeometryCollection([part for part in face.geoms if part.geom_type not in ('Point','MultiPoint')])
                handles=self.original_handles(q,kind,edit)
                if handles:
                    if face is None:continue
                    components=list(shapely.get_parts(face))
                    markers=[row.get('painted_marker',row['original_marker']) if ref in unchecked else row['original_marker'] for row in handles]
                    removed={min(range(len(components)),key=lambda i:components[i].distance(marker))
                             for marker in markers if components}
                    components=[face for i,face in enumerate(components) if i not in removed]
                    face=shapely.GeometryCollection(components)
                if face is not None and not face.is_empty:
                    if q.get('route_plan') is not None:self.hit_items.append((q,kind,face))
                    for component in shapely.get_parts(face):add_handle(q,kind,component)
        if edit is not None and not dragging:
            for handle in edit['edited_handles']:
                face=handle.get('marker');kind=handle['kind']
                if face is None:continue
                self.hit_items.append((handle['piece'],kind,face))
                add_handle(handle['piece'],kind,face)
        if edit is not None:
            hinges.update(tuple(part['hinge'].coords[0]) for item in edit['edited_handles']
                          if (part:=item.get('part')) is not None and part.get('hinge') is not None)
        self.hit_geometry=shapely.STRtree([g for _,_,g in self.hit_items])
        paint_by_ref=defaultdict(list);staged_between=[]
        previous=(staged_info or {}).get('previous')
        dbu=(data or {}).get('dbu_um',.001)

        def clip_rigid(geometry, masks, base=None):
            # Yield evidence can change the colours without moving any copper.
            # Retain the input objects so their ids stay unique across redraws.
            inputs=(geometry,base,*masks)
            key=tuple(map(id,inputs))
            entry=self.rigid_clips.get(key)
            if entry is not None and len(entry[0])==len(inputs) and all(a is b for a,b in zip(entry[0],inputs)):
                self.rigid_clips.move_to_end(key)
                return entry[1]
            region=geometry
            try:
                if base is not None and not base.covers(region):
                    region=base.intersection(region)
                if masks:
                    mask=masks[0] if len(masks)==1 else shapely.union_all(masks)
                    region=region.difference(mask)
            except shapely.errors.GEOSException:
                # Sub-grid coincident seams can fail exact intersection.
                # Use the layout grid for this display mask, preserving
                # physical copper and the shared hit-geometry coordinates.
                from .reconstruction_route import union_region_masks
                region=union_region_masks([geometry],dbu)
                if base is not None:
                    region=shapely.intersection(union_region_masks([base],dbu),region,grid_size=dbu)
                if masks:
                    region=shapely.difference(region,union_region_masks(masks,dbu),grid_size=dbu)
            self.rigid_clips[key]=(inputs,region)
            if len(self.rigid_clips)>_CACHE_LIMIT:self.rigid_clips.popitem(last=False)
            return region

        for block in (data or {}).get('between_blocks',()):
            ref=block['ref']
            base=copper.get(ref);g=block['geometry']
            if base is None or g.is_empty or not _in_view(g.bounds,w.view_bounds):continue
            g=clip_rigid(g,active_by_ref.get(ref,()),base)
            if g.area<=dbu**2:continue
            self.between_views[block['id']]=dict(block,geometry=g)
            if block['mode']!='average':
                paint_by_ref[ref].append(g)
                region_groups.setdefault((*ref,'C',block['mode']),{})[id(g)]=g
            if previous is not None and not block.get('locked'):
                before=lookup_mode(previous,ref,block['nominal'])
                after=lookup_mode(w.view_settings,ref,block['nominal'])
                if before!=after:
                    staged_between.append((ref,g,mode_label(after[0])))
        for block in (data or {}).get('endpoint_blocks',()):
            ref=block['ref']
            base=copper.get(ref);g=block['geometry']
            if base is None or g.is_empty or not _in_view(g.bounds,w.view_bounds):continue
            g=clip_rigid(g,active_by_ref.get(ref,()),base)
            if g.area<=dbu**2:continue
            self.endpoint_views[block['id']]=dict(block,geometry=g)
            if block.get('custom') or block['mode']!=block.get('default_mode'):
                paint_by_ref[ref].append(g)
                paint_key='follow_ep' if block['mode']=='follow' else STATIONARY
                region_groups.setdefault((*ref,'C',paint_key),{})[id(g)]=g
            if previous is not None:
                default_m=block.get('default_mode',STATIONARY)
                before=endpoint_modes(previous,ref,{0:block['nominal']},{0:default_m})[0]
                after=endpoint_modes(w.view_settings,ref,{0:block['nominal']},{0:default_m})[0]
                if before!=after:
                    staged_between.append((ref,g,ENDPOINT_LABELS.get(after[0],after[0])))
        for (layer,index),g in copper.items():
            if not _in_view(g.bounds,w.view_bounds):continue
            middle=paint_by_ref.get((layer,index))
            if middle:g=clip_rigid(g,middle)
            if not g.is_empty:
                region_groups[layer,index,'B','following' if (layer,index) in following else '']={id(g):g}
        stationary_clips=defaultdict(list);style_cache={}
        for (layer,index,kind,status),values in sorted(region_groups.items(),key=lambda item:RANK.get(item[0][3].removeprefix('low_'),-1)):
            geos=tuple(values.values());cache_key=(layer,index,kind,status,tuple(values));previous=self.union_cache.get(cache_key)
            if previous is not None and len(previous[0])==len(geos) and all(a is b for a,b in zip(previous[0],geos)):
                self.union_cache.move_to_end(cache_key);g=previous[1]
            else:
                g=geos[0] if len(geos)==1 else shapely.union_all(geos)
                self.union_cache[cache_key]=(geos,g)
                if len(self.union_cache)>_CACHE_LIMIT:self.union_cache.popitem(last=False)
            if kind=='A':
                low=status.startswith('low_');base=status.removeprefix('low_')
                color=LOW_PALETTE[base] if low else PALETTE[base]
                alpha=.24 if low else .66
            else:
                if status=='following':
                    color=FOLLOW_COLOR;alpha=FOLLOW_ALPHA
                else:
                    sty=style_cache.get(layer)
                    if sty is None:sty=w.style_for(layer);style_cache[layer]=sty
                    color=sty['color'];alpha=sty['alpha']
                if kind=='C':color=between_color(to_rgba(color)[:3],status)
            shape=patch(g)
            if kind=='C' and status==STATIONARY:stationary_clips[layer].append(shape.get_path())
            paths.setdefault((layer,kind),[]).append(shape);colors.setdefault((layer,kind),[]).append(to_rgba(color,alpha))
        for key in paths:
            if key not in self.artists:
                artist=PatchCollection([],linewidths=0);w.ax.add_collection(artist);self.artists[key]=artist
        for (layer,k),artist in self.artists.items():
            shapes=paths.get((layer,k),[]);artist.set_paths(shapes);artist.set_visible(bool(shapes));artist.set_facecolors(colors.get((layer,k),[]));artist.set_edgecolors('none')
            artist.set_alpha(None)
            artist.set_zorder(2+(order.index(layer) if layer in order else 0)/max(1,len(order))+.001*('BCA'.index(k)+1))
        self.draw_stationary_pattern(stationary_clips,viewport)
        staged=[];staged_faces=[];staged_edges=[];tag_items=[]
        staged_refs=set((data or {}).get('draft_refs',()))
        staged_actions=(staged_info or {}).get('actions',{})
        if staged_info:staged_refs.update(staged_info.get('refs',()))
        placed_between=set()
        for ref,g,mode_text in staged_between:
            face,edge=STAGED_STYLE['动区间随动'];placed_between.add(ref)
            staged.append(patch(g));staged_faces.append(to_rgba(face));staged_edges.append(to_rgba(edge))
            if len(tag_items)<12:
                anchor=g.representative_point()
                tag_items.append((anchor.x,anchor.y,'待算：'+mode_text,edge))
        solver=getattr(getattr(w,'engine',None),'reconstructor',None)
        geo_layers=solver.model.cache.layers if solver is not None else (w.geometry_cache.layers if getattr(w,'geometry_cache',None) is not None else {})
        marked_refs=staged_refs|((staged_info or {}).get('between_refs',set())-placed_between)
        for layer,index in sorted(marked_refs):
            if layer in vis:
                ref=(layer,index);ops=tuple(op for op in staged_actions.get(ref,()) if op not in ('动区间随动','端点随动') or ref not in placed_between)
                if ref in placed_between and not ops:continue
                face,edge=STAGED_STYLE.get(ops[-1],('#5992b633','#2b6ea3')) if ops else ('#5992b62a','#44698c')
                gs=[g for (l,i,kind,status),parts in region_groups.items() if (l,i)==ref and kind=='A' for g in parts.values()]
                if not gs and layer in geo_layers and index<len(geo_layers[layer]['geometry']):
                    gs=[geo_layers[layer]['geometry'][index]]
                visible_gs=[g for g in gs if not g.is_empty and _in_view(g.bounds,w.view_bounds)]
                for g in visible_gs:
                    staged.append(patch(g));staged_faces.append(to_rgba(face));staged_edges.append(to_rgba(edge))
                if visible_gs and ops and len(tag_items)<12:
                    anchor=visible_gs[0].representative_point()
                    tag_items.append((anchor.x,anchor.y,'待算：'+' + '.join(ops),edge))
        if staged_info:
            for layer,box_poly in staged_info.get('boxes',()):
                if layer in vis and not box_poly.is_empty and _in_view(box_poly.bounds,w.view_bounds):
                    staged.append(patch(box_poly));staged_faces.append(to_rgba('#5992b628'));staged_edges.append(to_rgba('#2b6ea3'))
        for (layer,_),g in (deleted or {}).items():
            if layer not in vis or g.is_empty or not _in_view(g.bounds,w.view_bounds):continue
            face,edge='#d3848138','#a14747'
            staged.append(patch(g));staged_faces.append(to_rgba(face));staged_edges.append(to_rgba(edge))
            if len(tag_items)<12:
                point=g.representative_point();tag_items.append((point.x,point.y,'待算：删除图形',edge))
        for (layer,_),g in (restored or {}).items():
            if layer not in vis or g.is_empty or not _in_view(g.bounds,w.view_bounds):continue
            face,edge='#5eb38238','#277a4d'
            staged.append(patch(g));staged_faces.append(to_rgba(face));staged_edges.append(to_rgba(edge))
            if len(tag_items)<12:
                point=g.representative_point();tag_items.append((point.x,point.y,'待算：撤销删除',edge))
        for (layer,_),g in (nodes or {}).items():
            if layer not in vis or g.is_empty or not _in_view(g.bounds,w.view_bounds):continue
            face,edge='#5992b638','#2b6ea3'
            staged.append(patch(g));staged_faces.append(to_rgba(face));staged_edges.append(to_rgba(edge))
            if len(tag_items)<12:
                point=g.representative_point();tag_items.append((point.x,point.y,'待算：节点修改',edge))
        self.staged.set_paths(staged);self.staged.set_visible(bool(staged))
        if staged:
            self.staged.set_facecolors(staged_faces);self.staged.set_edgecolors(staged_edges);self.staged.set_alpha(None)
        for i,(tx,ty,label_text,edge_color) in enumerate(tag_items):
            if i==len(self.staged_tags) or self.staged_tags[i].axes is not w.ax:
                t=w.ax.text(tx,ty,label_text,fontsize=7.5,ha='center',va='center',zorder=16,clip_on=True,
                            bbox=dict(boxstyle='round,pad=0.18',facecolor='white',edgecolor=edge_color,alpha=.90,lw=.9))
                if i==len(self.staged_tags):self.staged_tags.append(t)
                else:self.staged_tags[i]=t
            else:
                t=self.staged_tags[i];t.set_position((tx,ty));t.set_text(label_text)
                t.get_bbox_patch().set_edgecolor(edge_color);t.set_visible(True)
            t.set_color(edge_color)
        for t in self.staged_tags[len(tag_items):]:t.set_visible(False)
        self.problems.set_segments(red);self.problems.set_visible(bool(red))
        self.low_problems.set_segments(low_red);self.low_problems.set_visible(bool(low_red))
        self.warning.set_paths(warnings);self.warning.set_visible(bool(warnings))
        self.cuts.set_segments(first);self.cuts.set_visible(bool(first));self.second_cuts.set_segments(second);self.second_cuts.set_visible(bool(second))
        self.cuts.set_colors(first_colors);self.second_cuts.set_colors(second_colors)
        dots_xy=np.array(dots).T if dots else [[],[]]
        far_dots_xy=np.array(far_dots).T if far_dots else [[],[]]
        free_dots_xy=np.array(free_dots).T if free_dots else [[],[]]
        self.points.set_data(dots_xy);self.points.set_visible(bool(dots))
        self.second_points.set_data(far_dots_xy);self.second_points.set_visible(bool(far_dots))
        self.free_points.set_data(free_dots_xy);self.free_points.set_visible(bool(free_dots))
        self.show_hinges(hinges)
        edge_rows=tuple(self.edge_views.values())
        previous=self.edge_artwork
        same=previous is not None and len(previous)==len(edge_rows) and all(
            a['id']==b['id'] and a['mode']==b['mode'] and a['geometry'] is b['geometry']
            for a,b in zip(previous,edge_rows))
        if not same:
            self.edge_artwork=edge_rows
            self.edge_index=shapely.STRtree([edge['geometry'] for edge in edge_rows])
            self.edge_ids=tuple(edge['id'] for edge in edge_rows)
            segments=[(xy,*hinge_style(edge['mode'])) for edge in edge_rows if edge['mode'] is not None
                      for xy in _lines(edge['geometry'])]
            edge_seg_xy=[xy for xy,_,_ in segments]
            edge_seg_colors=[color for _,color,_ in segments]
            edge_seg_styles=[style for _,_,style in segments] or '-'
            self.edge_lines.set_segments(edge_seg_xy)
            self.edge_lines.set_colors(edge_seg_colors)
            self.edge_lines.set_linestyle(edge_seg_styles)
            self.edge_lines.set_visible(bool(edge_seg_xy))
        else:
            edge_seg_xy=None;edge_seg_colors=None;edge_seg_styles=None
            self.edge_lines.set_visible(any(edge['mode'] is not None for edge in edge_rows))
        if scene_key is not None:
            if edge_seg_xy is None:
                segments=[(xy,*hinge_style(edge['mode'])) for edge in edge_rows if edge['mode'] is not None
                          for xy in _lines(edge['geometry'])]
                edge_seg_xy=[xy for xy,_,_ in segments]
                edge_seg_colors=[color for _,color,_ in segments]
                edge_seg_styles=[style for _,_,style in segments] or '-'
            self._scene_cache[scene_key]=dict(
                data=data,bank=bank,
                spread_view=(tuple(w.ax.get_xlim()),tuple(w.ax.get_ylim())) if self._last_handles_spread else None,
                between_views=self.between_views,endpoint_views=self.endpoint_views,
                edge_views=self.edge_views,zone_views=self.zone_views,zone_low=self.zone_low,
                handles=self.handles,hit_items=self.hit_items,hit_geometry=self.hit_geometry,
                paths=paths,colors=colors,stationary_clips=dict(stationary_clips),
                red=red,low_red=low_red,warnings=warnings,
                first=first,first_colors=first_colors,second=second,second_colors=second_colors,
                dots=dots_xy,dots_vis=bool(dots),far_dots=far_dots_xy,far_dots_vis=bool(far_dots),
                free_dots=free_dots_xy,free_dots_vis=bool(free_dots),hinges=frozenset(hinges),
                edge_rows=edge_rows,edge_index=self.edge_index,edge_ids=self.edge_ids,
                edge_seg_xy=edge_seg_xy,edge_seg_colors=edge_seg_colors,edge_seg_styles=edge_seg_styles,
            )
            self._scene_cache.move_to_end(scene_key)
            while len(self._scene_cache)>8:self._scene_cache.popitem(last=False)
        self.edge_selection(self.selected_edge if self.selected_edge in self.edge_views else None,redraw=False)
        self.draw_labels()
        self.painted_reconstruction=id(data)
        self.stamp=stamp

    def pick_edge(self,point,tolerance):
        if not self.active() or not getattr(self,'edge_ids',()):return None
        target=shapely.Point(point)
        index,distance=self.edge_index.query_nearest(target,max_distance=tolerance,return_distance=True)
        if not len(index):return None
        if any(self.edge_views[self.edge_ids[i]].get('shared_run') for i in index):
            # Reversed copies of the same perimeter can differ by a few ULP.
            # Include both before choosing the closest starting control.
            tie=max(1.e-9,abs(float(distance.min()))*1.e-10)
            index=self.edge_index.query(target,predicate='dwithin',distance=float(distance.min())+tie)
            distance=shapely.distance(self.edge_index.geometries[index],target)
        def priority(item):
            gap,i=item;row=self.edge_views[self.edge_ids[i]]
            station=row['geometry'].project(target) if row.get('shared_run') else 0.
            return round(gap,8),station,row['id']
        hit=min(zip(distance,index),key=priority)[1]
        return self.edge_views[self.edge_ids[hit]]

    def edge_selection(self,identity,*,redraw=True):
        if self.selected_edge==identity and redraw:return
        self.selected_edge=identity
        artist=getattr(self,'edge_selected',None)
        if artist is None:return
        edge=self.edge_views.get(identity)
        artist.set_segments(_lines(edge['geometry']) if edge else [])
        artist.set_visible(edge is not None)
        if edge is not None:
            color,style=hinge_style(edge['mode']);artist.set_color(color);artist.set_linestyle(style)
        if redraw:self.w.selection.draw()

    def show_hinges(self,points):
        points=frozenset(points)
        if points==getattr(self,'painted_hinges',None) and self.hinge_points.get_visible()==bool(points):return
        self.painted_hinges=points
        self.hinge_points.set_data(np.asarray(list(points)).T if points else [[],[]])
        self.hinge_points.set_visible(bool(points))
        self.w.scene_renderer.invalidate_feedback()
        self.w.canvas.draw_idle()

    def draw_labels(self):
        w=self.w;selection=getattr(w,'selection',None)
        selected=set(getattr(selection,'selected',()));candidates=[];boxes=[]
        subregion=getattr(selection,'selected_between',None)
        if subregion is not None:selected.add(subregion['ref'])
        bank=self.risk_bank();nominal=bool((w.current_frame or {}).get('nominal_global'))
        hidden_outside=0
        if self.active() and selected:
            from .width_witness import pose_text
            from .reconstruction_tail import probability_text
            from .drc_waivers import refs
            labels={'red':'线路无法保持连通','yellow':'线路连通，有 DRC 违例','green':'通过检查','pending':'核验尚未完成'}
            vx0,vy0,vx1,vy1=w.view_bounds
            vcx,vcy=(vx0+vx1)*.5,(vy0+vy1)*.5
            visible_zones=[]
            for key,(q,status,g) in self.zone_views.items():
                if (q['layer'],q['index']) not in selected or q.get('ignored'):continue
                if g.is_empty:g=q['source']
                if g.is_empty:continue
                gb=g.bounds
                if not _in_view(gb,w.view_bounds):
                    hidden_outside+=1;continue
                cx,cy=(gb[0]+gb[2])*.5,(gb[1]+gb[3])*.5
                visible_zones.append(((-RANK.get(status,0),(cx-vcx)**2+(cy-vcy)**2),key,q,status,g,gb))
            visible_zones.sort(key=lambda item:item[0])
            rules=(self.data() or {}).get('rules',{})
            places=w.view_settings.width_yield_decimals
            figure_probabilities=(bank or {}).get('figure_probabilities',{})
            unobserved=(bank or {}).get('no_observed_event')
            def probability_line(probability):
                value=probability_text(probability,places,level_filter=True)
                prefix='≈ ' if value!='--%' and value.endswith('%') and not probability['certified'] else ''
                return prefix+value
            shown=set()
            for _,key,q,status,g,gb in visible_zones[:32]:
                row=(bank or {}).get('zones',{}).get(key,{})
                kinds=q.get('problem_reasons',()) if not nominal else row.get('kinds',q.get('problem_reasons',()))
                if not kinds and status=='yellow':kinds=row.get('kinds',())
                text=f"{q['layer']} #{q['index']+1} · DIE{q['die']+1} · {labels[status]}"
                detail='、'.join(kinds) if kinds else q.get('warning')
                if detail:text+='\n'+detail
                if q.get('routing_note') and kinds:text+='\n'+q['routing_note']
                if rules:text+=f"\n要求线宽≥{rules['width_um']:g} μm，线距≥{rules['space_um']:g} μm"
                angles=q.get('boundary_angles',(0.,0.));text+=f"\n边界角度 {math.degrees(angles[0]):.1f}° / {math.degrees(angles[1]):.1f}°"
                ref=q['layer'],q['index'];shown.add(ref)
                if unobserved is not None:
                    text+=f"\n图形失效概率 {probability_line(figure_probabilities.get(ref,unobserved))}"
                witness=row.get('witness')
                if witness and (nominal or not q.get('problem_reasons')):text+='\n代表工况：'+pose_text(bank['grid_key'],witness['index'])
                else:
                    state=w.current_frame['states'][q['die']];text+=f"\nDX {state[0]:.2f} μm, DY {state[1]:.2f} μm, θ {math.degrees(state[2]):.2f}°"
                if self.zone_low.get(key):
                    text+='\n低概率工况（低于良率级别要求，已低亮显示）'
                candidates.append((status,text));boxes.append(shapely.box(*gb))
            # A fixed end or rigid figure can violate DRC without having an A region.
            remaining=selected-shown
            for issue in getattr(w,'drc_issue_catalogue',()) if remaining else ():
                g=issue['geometry']
                if g.is_empty or not _in_view(g.bounds,w.view_bounds):continue
                for ref in sorted(remaining.intersection(refs(issue))):
                    remaining.remove(ref)
                    text=f"{ref[0]} #{ref[1]+1} · {issue['kind']}"
                    if unobserved is not None:
                        text+=f"\n图形失效概率 {probability_line(figure_probabilities.get(ref,unobserved))}"
                    status='green' if issue.get('ignored') else 'red' if issue.get('connection_failure') else 'yellow'
                    candidates.append((status,text));boxes.append(shapely.box(*g.bounds))
                if not remaining:break
        from .width_labels import LabelLayout
        from .canvas_callouts import put
        from matplotlib.colors import to_rgb
        count=0
        if candidates:
            size=w.view_settings.width_label_font_pt;layout=LabelLayout(w.ax,boxes,size,self.text_sizes)
            if w.legend is not None and w.legend.get_visible():
                b=w.legend.get_window_extent(w.canvas.get_renderer());layout.labels.append((np.array([b.x0,b.y0])/layout.scale,np.array([b.x1,b.y1])/layout.scale))
            allow_pinned=len(candidates)<=4
            max_labels=16
            for i,(status,text) in enumerate(candidates):
                if count>=max_labels:break
                near=layout.place_selected(i,text)
                position=(*near,size) if near else (layout.place_pinned(i,text) if (allow_pinned or count==0) else None)
                if position is None:continue
                _,tip,offset,font=position;color=PALETTE[status]
                put(w,self.labels,count,text,tip,offset,font,color,np.asarray(to_rgb(color))*.64,color);count+=1
        for a in self.labels[count:]:a.set_visible(False)
    def pick(self,x,y,tolerance,*,handles_only=False):
        if not self.active():return None
        point=shapely.Point(x,y)
        hit_geometry=getattr(self,'hit_geometry',None)
        if hit_geometry is not None:
            best=None
            for index in hit_geometry.query(shapely.box(x-tolerance,y-tolerance,x+tolerance,y+tolerance)):
                q,kind,g=self.hit_items[int(index)]
                for xy in _lines(g):
                    distance=_segment_distance(xy,x,y)
                    if best is None or distance<best[0]:best=(distance,q,xy,kind)
            if best and best[0]<=tolerance:return best[1:]
        if handles_only:return None
        for q in self.pieces():
            pr=q.get('problem_region') if self.zone_views.get(zone_key(q),(None,'pending'))[1]!='green' else None
            if pr is not None and not pr.is_empty:
                b=pr.bounds
                if b[0]<=x<=b[2] and b[1]<=y<=b[3] and pr.covers(point):return q,None,'problem'
            br=q['bridge']
            if not br.is_empty:
                b=br.bounds
                if b[0]<=x<=b[2] and b[1]<=y<=b[3] and br.covers(point):return q,None,'bridge'
        return None
    def highlight(self,picked,linked=()):
        if self.hover is None or self.hover.axes is not self.w.ax:
            self.hover=Line2D([],[],color=CUT_COLOR,lw=4,alpha=.7,zorder=13);self.w.ax.add_line(self.hover)
        if picked is None or picked[2] in ('bridge','problem'):
            visible=self.hover.get_visible();self.hover.set_visible(False);self.pulse_timer.stop();self.hover_key=None
            if visible and hasattr(self.w,'scene_renderer'):
                if not self.w.scene_renderer.clear_feedback((id(self.data()),self.stamp),self.w.legend):
                    self.w.render_scene()
            return False
        q,xy,kind=picked
        new_key=(self._key(q),kind)
        if self.hover_key==new_key and self.hover.get_visible() and self.w.cut_drag.state is None:
            return True
        xys=[xy,*linked]
        self.hover.set_data(np.concatenate([np.vstack((segment,[np.nan,np.nan])) for segment in xys]).T if linked else xy.T)
        self.hover.set_visible(True)
        members=q.get('graph_members')
        if members:
            from .reconstruction_edits import key as plan_key,via_crossing_map
            policies=via_crossing_map(self.w.view_settings);side=1 if kind=='extra' else 0
            allowed_vals=set()
            for m in members:
                mp=m.get('route_plan')
                allowed_vals.add(policies.get((plan_key(mp),side),mp.crosses_vias(side)) if mp is not None else False)
                if len(allowed_vals)>1:break
            if len(allowed_vals)>1:
                from .branch_regions import editable_piece
                q=editable_piece(q,np.mean(xy,axis=0),kind)
                color=self.handle_color(q,kind,policies)
            else:
                allowed=next(iter(allowed_vals),False)
                color=FREE_CUT_COLOR if allowed else SECOND_CUT_COLOR if side else CUT_COLOR
        else:
            color=self.handle_color(q,kind)
        self.hover.set_color(color)
        self.hover.set_linestyle('-')
        points=[];offset=0
        for segment in xys:
            if np.linalg.norm(segment[-1]-segment[0])<1e-8:points.append(offset)
            offset+=len(segment)+1
        self.hover.set_marker('o' if points else '');self.hover.set_markevery(points or None);self.hover.set_markersize(9)
        self.hover_key=new_key
        if self.w.cut_drag.state is None and hasattr(self.w,'scene_renderer'):self.pulse()
        if not self.pulse_timer.isActive():self.pulse_timer.start()
        return True

    def highlight_edge(self,edge):
        key=('hinge',edge['id'])
        if (self.hover_key==key and self.hover_edge_geometry is edge['geometry']
                and self.hover is not None and self.hover.get_visible()):return
        if self.hover is None or self.hover.axes is not self.w.ax:
            self.hover=Line2D([],[],lw=2.5,alpha=.7,zorder=13);self.w.ax.add_line(self.hover)
        segments=_lines(edge['geometry'])
        self.hover.set_data(np.concatenate([np.vstack((xy,[np.nan,np.nan])) for xy in segments]).T)
        color,style=hinge_style(edge['mode'])
        self.hover.set_color(color);self.hover.set_linestyle(style);self.hover.set_marker('')
        self.hover.set_visible(True);self.hover_key=key;self.hover_edge_geometry=edge['geometry']
        self.pulse();self.pulse_timer.start()
    def pulse(self):
        if self.hover is None or not self.hover.get_visible() or not self.active() or self.w._closing or not hasattr(self.w,'scene_renderer'):
            self.pulse_timer.stop();return
        if getattr(getattr(self.w,'navigation',None),'drag',None) is not None:
            return
        wave=.5+.5*math.sin(time.monotonic()*7)
        self.hover.set_alpha(.68+.12*wave);self.hover.set_linewidth(2.5+.35*wave)
        self.hover.set_markersize(9.+.6*wave)
        self.w.scene_renderer.draw_feedback(self.hover,(id(self.data()),self.stamp),self.w.legend)
    def clear_hover(self):self.highlight(None)
    def hide(self):
        self._cancel_stage_worker();self._stage_ref_keys={}
        self.w.cut_drag.retained=None
        self.staged_overlay=None;self._stage_frame=None;self.between_views={};self.endpoint_views={};self.edge_views={};self.zone_low={};self.edge_artwork=None
        self.clear_hover();self.stamp=None;self.handles={};self.zone_views={};self.zone_clips.clear();self.rigid_clips.clear();self._scene_cache.clear();self.hit_items=[];self.hit_geometry=None
        for artist in [*self.artists.values(),*self.stationary_artists.values(),*self.labels,*self.staged_tags,*self.end_artists,*self.region_artists,*self.arrow_artists,*[getattr(self,n,None) for n in ('staged','warning','problems','low_problems','cuts','second_cuts','points','second_points','free_points','hinge_points','edge_lines','edge_selected')]]:
            if artist is not None:artist.set_visible(False)
        self.w.scene_renderer.external_draw(None)

    def release_artwork(self):
        """Forget detached artists and their geometry when replacing the drawing."""
        self.draft_frame=self.draft_data=self.draft_key=None
        self.artists.clear();self.stationary_artists.clear();self.path_cache.clear();self.union_cache.clear();self.zone_clips.clear();self.rigid_clips.clear();self._scene_cache.clear()
        for items in (self.labels,self.staged_tags,self.end_artists,self.region_artists,self.arrow_artists):items.clear()
        self.cuts=self.second_cuts=self.points=self.second_points=self.free_points=self.warning=self.problems=self.low_problems=self.staged=self.hover=None
        self.selected_edge=None;self.edge_views={};self.edge_ids=();self.edge_index=None;self.edge_artwork=None


class CutDrag:
    def __init__(self,window):
        self.w=window;self.state=None;self.line=None;self.latest=None;self._last_tick=0.
        self.worker=None;self.pending=None;self.retained=None;self._live_started=0.
        self.timer=QtCore.QTimer(window);self.timer.setInterval(16);self.timer.timeout.connect(self._tick)
        for event,fn in [('button_press_event',self.press),('motion_notify_event',self.move),('button_release_event',self.release),('figure_leave_event',self.leave),('scroll_event',self.scroll)]:window.canvas.mpl_connect(event,fn)
    def _tolerance(self):
        t=self.w.ax.transData.inverted();return float(np.linalg.norm(t.transform((12,0))-t.transform((0,0))))
    def press(self,event):
        if getattr(self.w.canvas,"ruler_active",False) or getattr(getattr(self.w,'region_select',None),'mode',None) is not None:return
        if getattr(self.w,"remote_locked",False):return
        w=self.w
        if event.button!=1:return
        if not w.reconstruction_toggle.isChecked() or event.inaxes is not w.ax or event.xdata is None or getattr(w.canvas,'die_move_active',False):return
        picked=w.reconstruction_overlay.pick(event.xdata,event.ydata,self._tolerance())
        if picked is None:return
        overlay=w.reconstruction_overlay
        region,xy,kind=picked
        edge=overlay.pick_edge((event.xdata,event.ydata),self._tolerance()*.42)
        if edge is not None and kind in ('moved','extra'):
            probe=shapely.Point(event.xdata,event.ydata)
            if edge['geometry'].distance(probe)+self._tolerance()*.04<shapely.LineString(xy).distance(probe):
                return
        from .branch_regions import editable_piece
        piece=editable_piece(region,(event.xdata,event.ydata),kind)
        if kind in ('moved','extra') and piece.get('route_plan') is None:return
        if piece.get('route_plan') is not None:
            plan=piece['route_plan']
            if not w.view_settings.reconstruction_allow_moving_pad and plan.allows_pad_point:return
            if overlay.dragged_handle() is not None:
                # A provisional pointer marker can be ahead of the solver.
                # Once a merged draft is ready, its outer section, including
                # the other constituent's endpoint, is authoritative.
                from .reconstruction_edits import key
                saved=next((row for row in w.view_settings.reconstruction_intervals if row[:5]==key(plan)),None)
                if saved is not None:
                    part=plan.partition(saved[-2],saved[-1])
                    if part is not None:piece=dict(piece,interval=(part['a'],part['b']))
        overlay.selected=overlay._key(piece);overlay.selected_kind=kind
        if kind in ('bridge','problem'):return
        if event.button!=1:return
        if w.toolbar.mode:
            if 'pan' in str(w.toolbar.mode).lower():
                if getattr(w.toolbar,'_pan_info',None) is not None:w.toolbar.release_pan(event)
                w.toolbar.pan()
            else:w.toolbar.zoom()
        event.reconstruction_cut_handled=True
        resume=bool(w.preview_pending or any(not q.cancelled.is_set() for q in w.preview_workers) or w.transition.timer.isActive())
        engine=w.engine
        displayed=(w.current_frame or {}).get('reconstruction',{}).get('configuration')
        solver=getattr(engine,'reconstructors',{}).get(displayed,getattr(engine,'reconstructor',None))
        w.stop_animation();w.cancel_previews();w.constraint_feedback.cancel()
        w.preview_ticket+=1;w.preview_pending=None;w._prepared_motion=None
        self._cancel_live();self.retained=None
        if event.dblclick:self.clear(overlay._key(piece),piece,kind);return
        if getattr(w,'selection',None):
            w.selection.press=None
            if w.selection.rubber is not None:w.selection.rubber.remove();w.selection.rubber=None
        self.state=dict(piece=piece,kind=kind,start=np.array([event.x,event.y]),moved=False,settings=w.view_settings,
                        frame=w.current_frame,solver=solver,resume_preview=resume,updated=w.view_settings,part=None,
                        original_marker=shapely.LineString(xy) if np.linalg.norm(xy[-1]-xy[0])>1e-8 else shapely.Point(xy[0]))
        self.state['draft']=(overlay.draft_frame,overlay.draft_data,overlay.draft_key)
        # Drag from the actual press point, not the projection of a tilted or
        # widened handle. Absolute projection made one direction stay clamped.
        side=1 if kind=='extra' else 0;owner=piece['die']
        plan=piece['route_plan']
        self.state['node_snap_cache']={}
        self.state['press_world']=np.array([event.xdata,event.ydata])
        from .reconstruction_edits import key
        linked,_=overlay.linked_regions(region)
        handles=[];seen=set()
        primary=plan.tangent(piece['interval'][side])
        for other_region in linked:
            if other_region is region:
                main,other_side,visible=piece,side,self.state['original_marker']
            else:
                other_plan=other_region.get('route_plan')
                if other_plan is None:continue
                tangent=other_plan.tangent(sum(other_region['interval'])/2)
                other_side=side if primary@tangent>=0 else 1-side
                visible=other_region.get('extra_cut' if other_side else 'moved_cut')
                if visible is None or visible.is_empty:continue
                main=editable_piece(other_region,visible.centroid.coords[0],('extra' if other_side else 'moved'))
            members=[main,*main.get('drag_members',())]
            controls=[]
            for member in members:
                route=member['route_plan'];identity=key(route)
                if identity in seen:continue
                seen.add(identity)
                station=member['interval'][other_side]
                origin=np.asarray(route._point_at(station))
                controls.append(dict(piece=member,identity=identity,press=station,origin=origin,
                                     projection=station,cursor=origin.copy()))
            if controls:
                handles.append(dict(piece=main,side=other_side,kind='extra' if other_side else 'moved',
                                    ref=(main['layer'],main['index']),controls=controls,
                                    identities={control['identity'][-1] for control in controls},original_marker=visible))
        self.state['edited_handles']=handles
        self.state['refs']={handle['ref'] for handle in handles}
        from .zone_limits import LimitIndex
        edited={zone_key(row) for row in linked}
        peers=defaultdict(list)
        for row in overlay.pieces():
            ref=(row['layer'],row['index'])
            if ref not in self.state['refs'] or zone_key(row) in edited or row.get('box_invalid'):continue
            active=(row.get('nominal_regions') or {}).get('A')
            near,far=row.get('cut'),row.get('nominal_extra_cut')
            if active is None or active.is_empty or near is None or far is None:continue
            peers[ref].append(dict(A=active,near=near,far=far))
        self.state['zone_limits']={ref:LimitIndex(rows,plan.tolerance) for ref,rows in peers.items()}
        if w.view_settings.reconstruction_align_drag:
            self.state['alignment_input']=(overlay.hit_items,{id(q) for q in linked})
        w.canvas.reconstruction_drag_active=True
        from .resources import set_ui_interaction
        set_ui_interaction(True,self)
        self.latest=None;self._last_tick=0.;self.timer.start();overlay.highlight(picked)
        w.statusBar().showMessage('拖动共用动区边界；另一端保持不动，松开后更新所有工况。')
    def move(self,event):
        if self.w.navigation.drag is not None:return
        if self.state is None:
            w=self.w;overlay=w.reconstruction_overlay
            if w.reconstruction_toggle.isChecked() and event.inaxes is w.ax and event.xdata is not None and not w.navigation.busy():
                tol=self._tolerance();point=(event.xdata,event.ydata)
                picked=overlay.pick(*point,tol,handles_only=True)
                edge=overlay.pick_edge(point,tol*.42)
                hit=shapely.Point(point) if edge is not None and picked is not None else None
                if edge is not None and (hit is None or edge['geometry'].distance(hit)+tol*.04<shapely.LineString(picked[1]).distance(hit)):
                    overlay.highlight_edge(edge)
                else:overlay.highlight(picked)
            else:overlay.clear_hover()
            return
        if event.xdata is None or event.ydata is None:return
        if not self.state['moved'] and np.linalg.norm(np.array([event.x,event.y])-self.state['start'])<4:return
        self.state['moved']=True;self.state['rotated_only']=False;self.latest=np.array([event.xdata,event.ydata])
        if time.monotonic()-self._last_tick>=.016:
            self._tick()
    def _tick(self):
        state=self.state
        if state is None or self.latest is None:return
        self._last_tick=time.monotonic()
        world=self.latest;self.latest=None
        try:
            self._move_boundaries(state,world)
        except (ValueError,shapely.errors.GEOSException) as exc:
            if state.get('last_drag_warning')!=str(exc):
                state['last_drag_warning']=str(exc)
                self.w.log_bus.emit(f'重构边界保留上一次有效草稿：{exc}','WARNING')
        except Exception:
            from traceback import format_exc
            self.w.log_bus.emit('拖动动区已回撤\n'+format_exc(),'ERROR')
            self.cancel()
            self.w.error('本次拖动未完成，已恢复操作前状态。详情见运行信息。')

    def _move_boundaries(self,state,world):
        from .reconstruction_edits import apply_via_crossing,blade_angles,rotate,via_crossing_map
        from .reconstruction_snap import AlignmentGuides,node_snap
        options=state['settings'];frame=state['frame'];cfg=state['updated']
        displacement=world-state['press_world']
        pixel_um=abs(self.w.ax.get_xlim()[1]-self.w.ax.get_xlim()[0])/max(1.,self.w.ax.bbox.width)
        radius=options.reconstruction_node_snap_um
        if radius==0:radius=5*pixel_um
        if (snap_input:=state.pop('alignment_input',None)) is not None:
            state['alignment_guides']=AlignmentGuides(*snap_input)
        guides=state.get('alignment_guides');group_shift=np.zeros(2)
        preview=[];updates={};policies=via_crossing_map(cfg);pending_controls=[]
        explicit={(row[:5],row[5]):row[6] for row in cfg.reconstruction_angles}
        claims=defaultdict(list)
        for item in state['edited_handles']:
            side=item['side'];primary_part=None
            for control in item['controls']:
                piece=control['piece']
                route=control.get('_drag_plan')
                if route is None:
                    from copy import copy
                    from itertools import islice
                    route=copy(apply_via_crossing(piece['route_plan'],policies))
                    route.cache={k:route.cache[k] for k in islice(reversed(route.cache),256)}
                    route.cut_mode='manual'
                    control['_drag_plan']=route
                center,pose=boundary_pose(piece,frame,side)
                origin=control['origin']
                dx,dy=displacement+group_shift;co,si=math.cos(pose[2]),math.sin(pose[2])
                cursor=origin+np.array([co*dx+si*dy,-si*dx+co*dy])
                projected=route.drag_projection(cursor,control['projection'],control['cursor'],side)
                target=projected
                # Free boxes retain their two nominal blade orientations. The
                # rectangle is used to associate routes even after a boundary
                # moves beyond its original range.
                if (piece.get('strict_box') is not None or piece.get('guard_aligned')) and not getattr(route,'floating_span',False):
                    for endpoint in (0,1):
                        if (control['identity'],endpoint) not in explicit:
                            cfg=rotate(cfg,piece,endpoint,0.)
                            explicit[control['identity'],endpoint]=cfg.reconstruction_angles[-1][6]
                angle=explicit.get((control['identity'],side))
                if angle is not None:
                    from .manual_regions import translated_station
                    target=translated_station(route,origin,cursor-origin,angle,projected)
                unsnapped=target
                relative_angle=piece.get('boundary_angles',(0.,0.))[side]
                if angle is not None:
                    tangent=route.tangent(target)
                    relative_angle=(angle-math.atan2(tangent[1],tangent[0]))%math.pi-math.pi/2
                target=node_snap(route,target,radius,options.reconstruction_node_snap_strength,
                                 state['node_snap_cache'].setdefault(control['identity'],{}),
                                 relative_angle)
                previous=control.get('part')
                interval=(previous['a'],previous['b']) if previous is not None else piece['interval']
                defaults=(previous or {}).get('angles',piece.get('boundary_angles',(0.,0.)))
                angle_at=(lambda a,b:blade_angles(cfg,route,a,b,defaults)[0]) if angle is not None or any(defaults) or (control['identity'],1-side) in explicit else None
                aligned=None
                if guides is not None and not pending_controls:
                    def blade_at(s):
                        stations=(interval[0],s) if side else (s,interval[1])
                        return angle_at(*stations)[side] if angle_at is not None else 0.
                    snapped=guides.station(route,unsnapped,blade_at,center,pose,pixel_um,
                                           capture_px=options.reconstruction_align_capture_px,
                                           neighbor_px=options.reconstruction_align_neighbor_px)
                    if snapped!=unsnapped and (target==unsnapped or abs(snapped-unsnapped)<abs(target-unsnapped)):
                        aligned,target=snapped,snapped
                if not getattr(cfg,'reconstruction_cross_corner',True):
                    nodes=route.node_stations(relative_angle)
                    if len(nodes):
                        eps=max(route.tolerance*8,1e-3)
                        a0,b0=piece['interval']
                        mid=.5*(a0+b0)
                        if route.interior_corner_count(a0,b0)==0:
                            below=nodes[nodes<mid-eps];above=nodes[nodes>mid+eps]
                            seg_lo=float(below[-1]) if len(below) else 0.
                            seg_hi=float(above[0]) if len(above) else float(route.length)
                        else:
                            origin_s=control['press']
                            below=nodes[nodes<origin_s-eps];above=nodes[nodes>origin_s+eps]
                            seg_lo=float(below[-1]) if len(below) else 0.
                            seg_hi=float(above[0]) if len(above) else float(route.length)
                        target=max(seg_lo,min(seg_hi,target))
                limits=state['zone_limits'].get(item['ref'])
                accept=None if limits is None else lambda part:not limits.conflicts(part)
                placements=tuple(boundary_pose(piece,frame,k) for k in (0,1)) if getattr(route,'floating_span',False) else None
                part,_=route.edit_pose(*interval,side,target,*relative_pose(piece,frame),
                                       options.reconstruction_style,cursor=cursor,corner_snap=0.,
                                       angles_at=angle_at,accept=accept,placements=placements)
                if part is None:return
                actual_station=part['b'] if side else part['a']
                if aligned is not None and abs(actual_station-aligned)<=route.tolerance:
                    from .preview import rigid_transform
                    positions=np.asarray([route._point_at(unsnapped),route._point_at(aligned)])
                    displayed=rigid_transform(positions,center,pose)
                    group_shift=displayed[1]-displayed[0]
                pending_controls.append((control,projected,cursor,part))
                claims[item['ref']].append(dict(part,zone_owner=piece['die']))
                updates[control['identity']]=(*control['identity'],part['a'],part['b'])
                if primary_part is None:primary_part=part
            preview.append((item,primary_part))
        from .zone_limits import first_conflict
        if any(first_conflict(parts,self.w.data.dbu_um,aliases=True) is not None
               for parts in claims.values() if len(parts)>1):return
        for control,projected,cursor,part in pending_controls:
            control.update(projection=projected,cursor=cursor,part=part)
        intervals={row[:5]:row for row in cfg.reconstruction_intervals}
        if cfg is state['updated'] and all(intervals.get(k)==v for k,v in updates.items()):return
        intervals.update(updates)
        state['updated']=replace(cfg,reconstruction_intervals=tuple(intervals.values()))
        self._show_dragged_boundaries(preview)

    def _show_dragged_boundaries(self,preview):
        state=self.state;w=self.w;overlay=w.reconstruction_overlay
        first=state.get('marker') is None
        segments=[]
        for item,part in preview:
            piece=item['piece'];side=item['side']
            face=part['far' if side else 'near']
            placement=boundary_pose(piece,state['frame'],side)
            if face.geom_type=='Point':
                pad_handle=piece['route_plan'].pad_handle(side)
                if not pad_handle.is_empty:face=pad_handle
            line=transform(face,*placement)
            if (pin:=part.get('hinge')) is not None and face.geom_type=='LineString':
                xy=np.asarray(line.coords).copy()
                end=int(np.argmin(shapely.distance(shapely.points(face.coords),pin)))
                xy[end]=pin.coords[0]
                line=shapely.LineString(xy)
            item['marker']=line;item['part']=part
            segments.extend(_lines(line))
        if not segments:return
        item,part=preview[0]
        state['marker']=item['marker'];state['part']=part
        if first:overlay.draw()
        visible={tuple(q.get('posed_hinge',q['hinge']).coords[0]) for q in overlay.pieces() if q.get('hinge') is not None
                 and not any(overlay.original_handles(q,kind,state) for kind in ('moved','extra'))}
        visible.update(tuple(part['hinge'].coords[0]) for _,part in preview if part.get('hinge') is not None)
        overlay.show_hinges(visible)
        overlay.highlight((state['piece'],segments[0],state['kind']),segments[1:])
        overlay.pulse()
        if w.view_settings.reconstruction_live:self._live(part)

    def scroll(self,event):
        if self.state is None:return
        event.reconstruction_cut_handled=True
        # Apply a queued cursor move first. Otherwise the next timer tick can
        # paint the old boundary over the newly rotated one.
        if self.latest is not None:self._tick()
        if self.state is None:return
        state=self.state
        from .reconstruction_edits import rotate,apply_angles,apply_via_crossing,via_crossing_map
        updated=state['updated'];preview=[];changed=[];claims=defaultdict(list)
        policies=via_crossing_map(updated)
        intervals={row[:5]:row for row in updated.reconstruction_intervals}
        for item in state['edited_handles']:
            primary=None
            side=item['side']
            for control in item['controls']:
                piece=control['piece'];plan=apply_via_crossing(piece['route_plan'],policies)
                part=control.get('part') or plan.partition(*piece['interval'],piece.get('boundary_angles',(0.,0.)))
                if part is None:return
                current=dict(piece,interval=(part['a'],part['b']),boundary_angles=part.get('angles',(0.,0.)))
                if piece.get('strict_box') is not None:
                    updated=rotate(updated,current,1-side,0.)
                original=updated
                delta=-math.radians(2)*event.step
                updated=rotate(original,current,side,delta)
                angled=apply_angles(updated,plan,part)
                limits=state['zone_limits'].get(item['ref'])
                if angled is None or (limits is not None and limits.conflicts(angled)):
                    lo,hi=0.,1.
                    updated,angled=original,part
                    for _ in range(17):
                        fraction=(lo+hi)/2.
                        trial=rotate(original,current,side,delta*fraction)
                        candidate=apply_angles(trial,plan,part)
                        if candidate is None or (limits is not None and limits.conflicts(candidate)):hi=fraction
                        else:lo=fraction;updated,angled=trial,candidate
                if primary is None:primary=angled
                changed.append((control,angled))
                claims[item['ref']].append(dict(angled,zone_owner=piece['die']))
                identity=control['identity']
                intervals[identity]=(*identity,angled['a'],angled['b'])
            preview.append((item,primary))
        from .zone_limits import first_conflict
        if any(first_conflict(parts,self.w.data.dbu_um,aliases=True) is not None
               for parts in claims.values() if len(parts)>1):return
        for control,part in changed:control['part']=part
        state.update(updated=replace(updated,reconstruction_intervals=tuple(intervals.values())),moved=True,rotated_only=True)
        self._show_dragged_boundaries(preview)
        side=preview[0][0]['side'];part=preview[0][1]
        self.w.statusBar().showMessage(f"边界旋转 {math.degrees(part['angles'][side]):.1f}°；右键可撤销旋转")

    def _live(self,part):
        state=self.state
        if state['solver'] is None:return
        from .reconstruction_route import part_key
        key=(state['updated'].reconstruction_key(),part_key(part))
        if state.get('live_key')==key:return
        state['live_key']=key
        self.pending=(state,key,state['updated'],state['solver'],tuple(row.get('marker') for row in state['edited_handles']))
        # A complex polygon can keep a superseded frame running well after
        # the cursor has moved. Leave short jobs time to finish and reclaim
        # the worker when a newer frame has already made a long job obsolete.
        if self.worker is not None and time.monotonic()-self._live_started>.18:
            self.worker.cancelled.set()
        self._start_live()

    def _start_live(self):
        if self.worker is not None or self.pending is None or self.w._closing:return
        from .gui import Worker
        from .resources import serial_scope
        from .reconstruction_zones import live_serial
        state,key,settings,solver,markers=self.pending
        self.pending=None
        original=state['frame']
        draft_frame,draft_data,_=state['draft']
        base=dict(original,reconstruction=draft_data) if draft_frame is original and draft_data is not None else original
        refs=state['refs']

        def work(_):
            from .resources import ui_priority_scope
            frame=base
            with ui_priority_scope(), serial_scope():
                for ref in sorted(refs):
                    frame=live_serial(solver,settings,frame,ref,draft=True)
            return frame

        worker=Worker(work,self.w)
        worker.report_progress=False
        self.worker=worker
        self._live_started=time.monotonic()
        failed=False

        def accepted(frame):
            active=self.state is state
            if worker.cancelled.is_set() or self.w._closing or not (active or self.retained is state):return
            if key!=state.get('live_key'):return
            if not active and key[0]!=self.w.view_settings.reconstruction_key():return
            current=self.w.current_frame
            if current is not original and current is not state.get('live_frame'):return
            from .reconstruction_edits import missing_drag_handles
            if missing_drag_handles(state['settings'],settings,frame['reconstruction']):return
            for handle,marker in zip(state['edited_handles'],markers):
                if marker is not None:handle['painted_marker']=marker
            frame['reconstruction']['draft_refs']=tuple(sorted(refs|set(base['reconstruction'].get('draft_refs',()))))
            if self.w.view_settings.reconstruction_auto:
                if not active:return
                frame=dict(frame,drc=[],drc_locations=[],drc_pending=True)
                self.w.current_frame=frame
                state['live_frame']=frame
                self.w.fill_issues();self.w.drc_overlay.draw()
            else:
                overlay=self.w.reconstruction_overlay
                overlay.draft_frame=current
                overlay.draft_key=settings.reconstruction_key()
                overlay.draft_data=frame['reconstruction']
            state['live_result_key']=key
            state['live_result']=frame['reconstruction']
            overlay=self.w.reconstruction_overlay
            overlay.draw()
            self.w.selection.draw(redraw=False)
            if active and overlay.hover is not None and overlay.hover.get_visible():
                overlay.hover.set_visible(False)
                self.w.render_scene()
                overlay.hover.set_visible(True)
                overlay.pulse()
            else:
                self.w.render_scene()

        def finished():
            self.worker=None
            worker.deleteLater()
            if self.w._closing:
                QtCore.QTimer.singleShot(0,self.w.close)
            else:
                self._start_live()
                if failed and self.worker is None and self.retained is state and self.w.reconstruction_pending:
                    self.w.reconstruction_overlay.stage(after_failed_drag=True)

        def report(message):
            nonlocal failed
            failed=True
            self.w.log_bus.emit('拖动预演：'+message,'ERROR')

        worker.done.connect(accepted)
        worker.failed.connect(report)
        worker.finished.connect(finished)
        worker.start()

    def _cancel_live(self):
        self.pending=None
        if self.worker is not None:self.worker.cancelled.set()

    def release(self,event):
        if self.state is None or event.button!=1:return
        if event.xdata is not None and event.ydata is not None and self.state['moved'] and not self.state.get('rotated_only'):
            self.latest=np.array([event.xdata,event.ydata])
        self._tick();state=self.state;w=self.w;overlay=w.reconstruction_overlay
        if state is None:return
        w.canvas.reconstruction_drag_active=False
        from .resources import set_ui_interaction
        set_ui_interaction(False,self)
        self.state=None;self.latest=None;self.timer.stop()
        if hasattr(w,'reconstruction_yield'):w.reconstruction_yield.flush_deferred()
        updated=state['updated']
        if state.get('live_result_key') and state['live_result_key']==state['live_key']:
            from .reconstruction_edits import commit_merges
            updated=commit_merges(updated,{'reconstruction':state['live_result']},refs=state['refs'])
        changed=updated.reconstruction_key()!=w.view_settings.reconstruction_key()
        if not changed:
            self._cancel_live();overlay.clear_hover();overlay.draw();w.render_scene()
            if not state['moved'] and event.inaxes is w.ax and event.xdata is not None:
                # A 12 px handle target can cover a very short rigid strip.
                # Actual movement is a drag; a stationary click still selects
                # the physical strip underneath that generous hit target.
                point=(event.xdata,event.ydata)
                finder=getattr(w.selection,'find_subregion',None) or w.selection.find_between_block
                if finder(point) is not None:
                    w.selection.click(point,(event.x,event.y))
            if state['resume_preview']:w.request_preview(quiet=True,pose_change=True)
            return
        self.retained=state
        if updated.reconstruction_auto:
            self._cancel_live()
        if w._reconstruction_edit is None:
            w.begin_reconstruction_edit(w.view_settings,'拖动动区')
            w._reconstruction_edit['frame']=state['frame']
        w.apply_reconstruction_edit(updated,'拖动动区')
        overlay.clear_hover();overlay.draw();w.render_scene()

    def cancel(self,redraw=True):
        self._cancel_live()
        self.retained=None
        if self.state is None:return False
        w=self.w;overlay=w.reconstruction_overlay
        w.canvas.reconstruction_drag_active=False
        from .resources import set_ui_interaction
        set_ui_interaction(False,self)
        original=self.state['frame'];saved=self.state['draft'];resume=self.state['resume_preview']
        self.state=None;self.latest=None;self.timer.stop()
        if hasattr(w,'reconstruction_yield'):w.reconstruction_yield.flush_deferred()
        w.current_frame=original
        overlay.draft_frame,overlay.draft_data,overlay.draft_key=saved
        overlay.clear_hover();overlay.stamp=None
        if redraw:
            overlay.draw();w.fill_issues();w.drc_overlay.draw();w.render_scene()
            if resume:w.request_preview(quiet=True,pose_change=True)
        return True
    def leave(self,event=None):
        if self.state is None:self.w.reconstruction_overlay.clear_hover()
    def clear(self,key,piece,kind='cut'):
        which=1 if kind=='extra' else 0;plan=piece.get('route_plan')
        if plan is None:return
        a,b=piece['interval'];target=plan.nominal_second if which else plan.nominal_first
        settings=_store_cut(self.w.view_settings,piece,None,plan.route.interpolate(target).coords[0],'extra' if which else 'cut')
        if settings==self.w.view_settings:return
        record(self.w)
        self.w.view_settings=settings;self.w.invalidate_reconstruction_edit();self.w.request_preview(quiet=True)


def _buttons(window,enabled):
    for name in ('cut_left','cut_right'):
        if hasattr(window,name):getattr(window,name).setEnabled(bool(enabled))


def _store_cut(settings,piece,normal,origin,kind='cut'):
    from .reconstruction_edits import apply_via_crossing,via_crossing_map
    plan=piece.get('route_plan')
    if plan is None:return settings
    plan=apply_via_crossing(plan,via_crossing_map(settings))
    a,b=piece['interval'];which=1 if kind=='extra' else 0
    part,_=plan.edit(a,b,which,float(plan.stations([origin])[0]))
    if part is None:return settings
    rows=[r for r in settings.reconstruction_intervals if (r[0],r[1],r[2],normalize_via_refs(r[3]),r[4])!=(*plan.key,plan.identity)]
    rows.append((*plan.key,plan.identity,part['a'],part['b']))
    return replace(settings,reconstruction_intervals=tuple(rows))


def nudge_cut(settings,piece,step,kind='cut'):
    plan=piece.get('route_plan')
    if plan is None:return settings
    value=piece['interval'][1 if kind=='extra' else 0]+step
    return _store_cut(settings,piece,None,plan._point_at(value),kind)
class RegionSelect:
    """Draw an oriented selection and seed cuts on the intersected sources."""
    def __init__(self,window):
        self.w=window;self.mode=None;self.state=None;self.rect=None;self.cursor=None;self.marker=None;self.anchor_marker=None
        for name,fn in [('button_press_event',self.press),('motion_notify_event',self.move),('scroll_event',self.scroll),('axes_leave_event',self.leave),('figure_leave_event',self.leave)]:window.canvas.mpl_connect(name,fn)
    def set_mode(self,mode):
        if mode is not None and self.mode is None:
            self.previous_cursor=self.w.canvas.cursor()
            self.w.canvas.setCursor(getattr(Qt,'CursorShape',Qt).CrossCursor)
        if mode is None:
            if self.mode is not None:self.w.canvas.setCursor(self.previous_cursor)
            self._drop(clear_cursor=True)
        self.mode=mode
    def _ensure_markers(self):
        if self.marker is None or self.marker.axes is not self.w.ax:
            self.marker=Line2D([],[],marker='+',ms=10,mew=1.1,color='#263d52',ls='none',zorder=32,visible=False)
            self.w.ax.add_line(self.marker)
        if self.anchor_marker is None or self.anchor_marker.axes is not self.w.ax:
            self.anchor_marker=Line2D([],[],marker='+',ms=9,mew=1.1,color='#287bb2',ls='none',zorder=31,visible=False)
            self.w.ax.add_line(self.anchor_marker)
    def _drop(self,clear_cursor=False):
        self.w.canvas.region_rotating=False
        removed=False
        for attr in ('rect','anchor_marker') if not clear_cursor else ('rect','marker','anchor_marker'):
            artist=getattr(self,attr,None)
            if artist is not None:
                try:artist.remove()
                except ValueError:pass
                setattr(self,attr,None);removed=True
        if clear_cursor:self.cursor=None
        self.state=None
        if removed:
            self.w.scene_renderer.invalidate_feedback()
            self.w.canvas.draw_idle()
    def _point(self,event):
        return np.array([event.xdata,event.ydata],float) if event.xdata is not None and event.ydata is not None else None
    def vertices(self):
        s=self.state;c,t=np.cos(s['angle']),np.sin(s['angle']);rotation=np.array([[c,-t],[t,c]])
        x,y=(s['current']-s['anchor'])@rotation
        return s['anchor']+np.array([[0,0],[x,0],[x,y],[0,y]])@rotation.T
    def draw(self):
        self._ensure_markers()
        artists=[]
        if self.rect is not None and self.state is not None:
            self.rect.set_xy(self.vertices());self.rect.set_visible(True);artists.append(self.rect)
        if self.state is not None:
            self.anchor_marker.set_data([self.state['anchor'][0]],[self.state['anchor'][1]]);self.anchor_marker.set_visible(True);artists.append(self.anchor_marker)
        else:
            self.anchor_marker.set_visible(False)
        if self.cursor is not None and self.mode is not None:
            self.marker.set_data([self.cursor[0]],[self.cursor[1]]);self.marker.set_visible(True);artists.append(self.marker)
        else:
            self.marker.set_visible(False)
        self.w.scene_renderer.draw_feedback(artists or [self.marker],('region',id(self.rect),id(self.marker)),self.w.legend)
    def leave(self,event=None):
        if self.mode is None:return
        self.cursor=None
        if self.marker is not None and self.marker.get_visible():
            self.marker.set_visible(False);self.draw()
    def press(self,event):
        if self.mode is None or event.button!=1 or event.inaxes is not self.w.ax or getattr(event,'reconstruction_cut_handled',False):return
        if getattr(self.w,'remote_locked',False) or getattr(self.w.canvas,'ruler_active',False):return
        if self.w.shown_states is not None and np.any(self.w.shown_states):
            self.w.statusBar().showMessage('请等待名义零位复原后框选动区');return
        point=self._point(event)
        if point is None or not self.w.reconstruction_toggle.isChecked():return
        self.cursor=point
        selection=getattr(self.w,'selection',None)
        if selection is not None:
            selection.press=None
            if selection.rubber is not None:selection.rubber.remove();selection.rubber=None
        if self.state is not None:
            self._finish(point)
            return
        self.state=dict(anchor=point,current=point,angle=0.);self.w.canvas.region_rotating=True
        from matplotlib.patches import Polygon
        self.rect=Polygon(np.repeat(point[None,:],4,axis=0),facecolor='#6ca5ce',edgecolor='#287bb2',alpha=.25,lw=1,linestyle='--',zorder=20)
        self.w.ax.add_patch(self.rect);self.draw()
    def move(self,event):
        if self.mode is None or self.w.navigation.drag is not None:return
        if event.inaxes is not self.w.ax:self.leave();return
        point=self._point(event)
        if point is None:return
        self.cursor=point
        if self.state is not None:self.state['current']=point
        self.draw()
    def scroll(self,event):
        if self.state is None or self._point(event) is None:return
        point=self._point(event);delta=-math.radians(2)*event.step;c,t=math.cos(delta),math.sin(delta)
        self.state['anchor']=point+np.array([[c,-t],[t,c]])@(self.state['anchor']-point)
        self.state['current']=point;self.cursor=point;self.state['angle']+=delta;self.draw()
    def _finish(self,point):
        self.state['current']=point
        vertices=self.vertices();layers=self._layers();self._drop(clear_cursor=False)
        if abs(shapely.Polygon(vertices).area)<1e-12 or not layers:return
        settings=self.w.view_settings
        from .manual_regions import box_order
        mode=settings.reconstruction_box_mode
        field='reconstruction_angle_boxes' if mode=='aligned' else 'reconstruction_boxes'
        rows=(*getattr(settings,field),*((layer,tuple(tuple(map(float,v)) for v in vertices)) for layer in layers))
        geometry=self.w.geometry_cache.layers
        polygon=shapely.Polygon(vertices)
        def selected(ref):
            key,index=ref
            return key in layers and index<len(geometry[key]['geometry']) and geometry[key]['geometry'][index].intersects(polygon)
        reboxed={ref for ref in settings.reconstruction_box_excluded if selected(ref)}
        removed=tuple(ref for ref in settings.reconstruction_box_excluded if ref not in reboxed)
        unfollowed=tuple(ref for ref in settings.reconstruction_following if not selected(ref))
        order=box_order(settings)
        starts={(layer,index):start for layer,index,start in settings.reconstruction_box_starts}
        # Previously deleted boxes still apply to other conductors hit by the
        # same rectangle. Only these specific conductors start a new sequence.
        for ref in reboxed:
            if order:starts[ref]=len(order)
        # Additive & expanding box selection (V71): never wipe existing intervals,
        # angles or unrelated zones on the selected shape. Keep ignored shapes
        # marked in reconstruction_ignored so expand() seeds only the boxed zone(s).
        changes={field:rows,'reconstruction_box_order':(*order,*(mode for _ in layers)),
                 'reconstruction_box_starts':tuple((*ref,start) for ref,start in sorted(starts.items())),
                 'reconstruction_box_excluded':removed,'reconstruction_following':unfollowed}
        updated=replace(settings,**changes)
        if updated==settings:return
        if not self.w.apply_reconstruction_edit(updated,'框选动区'):return
        if self.w.view_settings.reconstruction_auto:
            self.w.statusBar().showMessage('已提交框选动区；必要时在原选框周围延伸至可用边界')
        else:
            self.w.statusBar().showMessage('已暂存框选动区并标记图形；点击“重构计算”统一计算')
    def _layers(self):
        return sorted(k for k,role in self.w.roles().items() if role=='固定RDL' and self.w.visible_boxes[k].isChecked())
