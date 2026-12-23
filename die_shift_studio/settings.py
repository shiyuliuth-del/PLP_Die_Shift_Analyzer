"""Saved numerical/display settings, independent of process acceptance parameters."""
from dataclasses import dataclass,asdict,fields,field
import math


ELEMENTS={'固定RDL':'原始固定 RDL 线路','运动RDL':'原始运动 RDL 线路','固定过孔':'固定过孔实体','运动过孔':'运动过孔实体',
          '封装边框':'封装边框','芯片边框':'芯片边框','其他':'其他 GDS 图形','运动过孔孔盘':'运动孔盘',
          '固定过孔孔盘':'固定孔盘','固定障碍':'整块固定障碍','禁布区':'禁布区','截面':'通道矩形','描边':'风险线路描边',
          '标注':'文字和箭头','边距':'封装边缘与禁布区违规'}
DEFAULTS={k:'dim' if k in ('固定RDL','运动RDL') else 'show' for k in ELEMENTS}
FIXED_VIA_MODES=(('关闭','off'),('全局随动','global'),('全局静止','global_static'),('分别处理','individual'))
UI_SCALE_LEVELS=tuple(range(10,301,10))


def normalize_display(values):
    if not isinstance(values,dict):raise ValueError('宽度分析显示设置必须是对象')
    result={k:values.get(k,v) for k,v in DEFAULTS.items()}
    if any(v not in ('show','dim','hide') for v in result.values()):raise ValueError('宽度分析元素仅支持显示、低亮或隐藏')
    return result


@dataclass(frozen=True)
class ViewSettings:
    max_undo_steps:int=10
    ui_scale_percent:int=100
    autosave_enabled:bool=False
    autosave_interval_minutes:int=5
    reconstruction_two_moving_zones:int=1
    space_export_interval_um:float=100.
    from .drc_policy import ALL
    drc_checks:tuple=ALL
    drc_visible:tuple=ALL
    table_page_limit:int=500
    max_threads:int=0
    max_memory_mb:int=0
    reconstruction_pad_trigger_um:float=5.
    reconstruction_node_snap_um:float=0.
    reconstruction_align_drag:bool=True
    reconstruction_align_capture_px:int=8
    reconstruction_align_neighbor_px:int=192
    drc_waived_refs:tuple=()
    drc_retained_refs:tuple=()
    reconstruction_node_snap_strength:float=0.4
    save_project_results:bool=True
    result_cache_directory:str=''
    width_display:dict=field(default_factory=lambda:dict(DEFAULTS),hash=False)
    width_label_font_pt:float=8.
    width_label_decimals:int=2
    width_yield_decimals:int=6
    width_yield_method:str='grid'
    width_show_probability:bool=True
    width_yield_exponent:int=12
    width_yield_seed:int=510
    width_grid_nodes:int=5
    show_contact_markers:bool=True
    show_low_contact:bool=False
    show_low_width:bool=True
    cache_max_entries:int=2000
    drc_min_angle_deg:float=90.
    drc_tolerance_um:float=0.1
    # Cut placement: a seam must meet a straight copper edge at least this long,
    # and two seams must leave a reconstruction bridge at least this long.
    drc_cut_edge_um:float=20.
    drc_cut_bridge_um:float=40.
    probability_method:str='sobol'
    sample_exponent:int=12
    random_seed:int=510
    quadrature_order:int=25
    tail_sigma:float=8.
    probability_cell_um:float=0.
    angle_bins:int=24
    footprint_samples:int=4
    probability_alpha:float=.42
    probability_show_ranges:bool=False
    probability_ranges:tuple=()
    probability_target_color:str="#bf526d"
    show_annulus_range:bool=True
    show_spacing_range:bool=True
    contact_marker_color:str="#bc243e"
    contact_marker_size:float=5.0
    contact_marker_absolute:bool=False
    unadapted_marker_color:str="#ba7628"
    unadapted_marker_size:float=7.0
    unadapted_marker_absolute:bool=False
    space_resolution:int=101
    space_cmap:str='pastel'
    space_interpolation:str='bilinear'
    space_alpha:float=.65
    intrusion_alpha:float=.52
    probability_cmap:str='blue'
    probability_gamma:float=.35
    probability_interpolation:str='nearest'
    space_scope:str='moving'
    animation_enabled:bool=False
    animation_return_zero:bool=True
    animation_strategy:str='prepared'
    evaluation_scope:str='all'
    reconstruction_die_mode:str='follow'
    animation_duration_ms:int=1000
    animation_steps:int=12  # legacy project field, ignored by V9 animation
    animation_fps:int=30
    animation_speed:int=3
    camera_speed:int=4
    contact_box_budget:int=2048
    reconstruction_regions:tuple=()
    reconstruction_boxes:tuple=()
    reconstruction_angle_boxes:tuple=()
    reconstruction_box_order:tuple=()
    reconstruction_box_starts:tuple=()
    reconstruction_unlinked_boxes:tuple=()
    reconstruction_box_mode:str="aligned"
    reconstruction_fixed_via_mode:str="off"
    reconstruction_fixed_via_follows:tuple=()
    reconstruction_between_motion:str="max"
    reconstruction_between_overrides:tuple=()
    reconstruction_hinge_edge_overrides:tuple=()
    reconstruction_endpoint_overrides:tuple=()
    reconstruction_box_excluded:tuple=()

    # 重构预演初始参数
    # Manual cut planes, one per chain, written as
    # (layer, feature index, (via indices,), nx, ny, ox, oy).
    reconstruction_cuts:tuple=()
    reconstruction_extra_cuts:tuple=()
    reconstruction_second_cuts:tuple=()
    reconstruction_dropped_cuts:tuple=()
    reconstruction_enabled:bool=False
    reconstruction_auto:bool=True
    reconstruction_live:bool=True
    reconstruction_allow_moving_pad:bool=False
    reconstruction_via_crossing_overrides:tuple=()  # layer,index,owner,via refs,route,side,allowed
    reconstruction_drc_trim:bool=False
    reconstruction_cross_corner:bool=True
    reconstruction_style:str="linear"
    reconstruction_boundary_mode:str="perpendicular"
    reconstruction_ignored:tuple=()
    reconstruction_following:tuple=() # ignored whole-source rigid following; absent means static
    reconstruction_forced:tuple=()  # explicit edits override enclosure-based auto-ignore
    reconstruction_angles:tuple=() # layer,index,owner,refs,route,side,absolute nominal blade angle
    reconstruction_deleted:tuple=() # stable zone keys
    reconstruction_added:tuple=() # source layer,index,nominal x,y,stable id
    reconstruction_grid_nodes:int=3
    reconstruction_trace_widths:tuple=()
    reconstruction_intervals:tuple=()  # layer,index,owner,via refs,route fingerprint,s0,s1
    reconstruction_auto_waive_drc:bool=False
    reconstruction_waiver_mantissa:int=1
    reconstruction_waiver_exponent:int=-6
    yield_method:str='monte_carlo'
    yield_sample_exponent:int=12
    yield_box_budget:int=4096
    yield_tolerance:float=.001
    safe_box_precision:float=.01
    safe_box_budget:int=512
    safe_box_starts:int=3
    safe_box_passes:int=2

    @staticmethod
    def _normalize_cuts(rows):
        cuts={}
        if not isinstance(rows,(list,tuple)):return ()
        for row in rows:
            try:
                layer,index,vias,nx,ny,ox,oy=row
                index=int(index)
                if all(isinstance(v,(list,tuple)) for v in vias):
                    refs=tuple(sorted((str(key),int(i)) for key,i in vias))
                else:
                    refs=tuple(sorted(int(i) for i in vias))
                nx,ny,ox,oy=map(float,(nx,ny,ox,oy))
                normal=math.hypot(nx,ny)
                if not refs or index<0 or not normal or not all(map(math.isfinite,(normal,ox,oy))):continue
            except (TypeError,ValueError,OverflowError):
                continue
            cuts[str(layer),index,refs]=(nx/normal,ny/normal,ox,oy)
        return tuple((*key,*plane) for key,plane in cuts.items())

    @staticmethod
    def _normalize_regions(rows):
        """Normalize finite manual boxes, preserving override order."""
        if not isinstance(rows,(list,tuple)):return ()
        regions=[]
        for row in rows:
            try:
                layer,bounds,role=row
                x0,y0,x1,y1=map(float,bounds)
                if role not in ('move','stay') or not all(map(math.isfinite,(x0,y0,x1,y1))):continue
                if x0==x1 or y0==y1:continue
            except (TypeError,ValueError,OverflowError):continue
            regions.append((str(layer),(min(x0,x1),min(y0,y1),max(x0,x1),max(y0,y1)),role))
        return tuple(regions)

    @staticmethod
    def _normalize_dropped(rows):
        if not isinstance(rows,(list,tuple)):return ()
        normalized=[]
        for row in rows:
            try:
                # Older files may contain a full cut plane rather than an identity.
                layer,index,vias=row[:3]
                cut=ViewSettings._normalize_cuts(((layer,index,vias,1.,0.,0.,0.),))
                if cut and cut[0][:3] not in normalized:normalized.append(cut[0][:3])
            except (TypeError,ValueError,IndexError):continue
        return tuple(normalized)

    @classmethod
    def from_dict(cls,values=None):
        values=dict(values or {})
        values.pop('acceleration',None)  # retired GPU/CUDA setting; CPU-only from V160
        old_corner=values.pop('reconstruction_corner_guard_um',0.)
        if not values.get('reconstruction_node_snap_um',0.):
            values['reconstruction_node_snap_um']=old_corner
        from .drc_policy import ALL
        for name in ('drc_checks','drc_visible'):
            raw=values.get(name,ALL)
            if not isinstance(raw,(tuple,list)) or any(v not in ALL for v in raw):raise ValueError('DRC类别无效')
            values[name]=tuple(k for k in ALL if k in raw)
        values.setdefault('drc_min_angle_deg',values.get('deformation_min_angle_deg',90.))
        traces={}
        for layer,index,width in values.get('reconstruction_trace_widths',()):
            if not isinstance(layer,str) or type(index)!=int or index<0 or not math.isfinite(width) or width<=0:
                raise ValueError('手动动区寻路宽度无效')
            traces[layer,index]=float(width)
        values['reconstruction_trace_widths']=tuple((*k,v) for k,v in sorted(traces.items()))
        intervals=[]
        for row in values.get('reconstruction_intervals',()):
            try:
                layer,index,owner,refs,fingerprint,a,b=row
                refs=tuple(sorted((str(k),int(i)) for k,i in refs))
                a,b=float(a),float(b)
                if (refs or str(fingerprint).startswith('abc-')) and math.isfinite(a) and math.isfinite(b) and a<b:
                    intervals.append((str(layer),int(index),int(owner),refs,str(fingerprint),a,b))
            except (TypeError,ValueError):continue
        values['reconstruction_intervals']=tuple(intervals)
        if 'reconstruction_fixed_via_mode' not in values and values.get('reconstruction_link_fixed_vias') is True:
            values['reconstruction_fixed_via_mode']='global'
        for name in ('reconstruction_ignored','reconstruction_following','reconstruction_fixed_via_follows','reconstruction_box_excluded',
                     'drc_waived_refs','drc_retained_refs'):
            refs=values.get(name,())
            if not isinstance(refs,(list,tuple)) or any(not isinstance(r,(list,tuple)) or len(r)!=2 or not isinstance(r[0],str) or type(r[1]) is not int or r[1]<0 for r in refs):raise ValueError('忽略重构图形编号无效')
            values[name]=tuple(sorted(set(tuple(r) for r in refs)))
        from .reconstruction_edits import normalize_edits
        values.update(normalize_edits(values))
        if 'reconstruction_cuts' in values:
            values['reconstruction_cuts']=cls._normalize_cuts(values['reconstruction_cuts'])
        for key in ('reconstruction_extra_cuts','reconstruction_second_cuts'):
            if key in values:
                values[key]=cls._normalize_cuts(values[key])
        from .manual_regions import normalize as normalize_boxes
        for name in ('reconstruction_boxes','reconstruction_angle_boxes'):
            values[name]=normalize_boxes(values.get(name,()))
        order=values.get('reconstruction_box_order',())
        if not isinstance(order,(tuple,list)) or any(mode not in ('free','aligned') for mode in order):
            raise ValueError('框选动区顺序无效')
        if order and (order.count('free')!=len(values['reconstruction_boxes']) or order.count('aligned')!=len(values['reconstruction_angle_boxes'])):
            raise ValueError('框选动区顺序和选框数量不一致')
        values['reconstruction_box_order']=tuple(order)
        unlinked=values.get('reconstruction_unlinked_boxes',())
        total=len(values['reconstruction_boxes'])+len(values['reconstruction_angle_boxes'])
        if not isinstance(unlinked,(tuple,list)) or any(type(i) is not int or i<0 or i>=total for i in unlinked):
            raise ValueError('拆分绑定的动区编号无效')
        values['reconstruction_unlinked_boxes']=tuple(sorted(set(unlinked)))
        starts=values.get('reconstruction_box_starts',())
        if not isinstance(starts,(list,tuple)) or any(
            not isinstance(row,(list,tuple)) or len(row)!=3 or not isinstance(row[0],str)
            or type(row[1]) is not int or row[1]<0 or type(row[2]) is not int
            or not 0<=row[2]<=len(values['reconstruction_boxes'])+len(values['reconstruction_angle_boxes'])
            for row in starts):
            raise ValueError('框选动区起点无效')
        values['reconstruction_box_starts']=tuple((*ref,start) for ref,start in sorted({(k,i):s for k,i,s in starts}.items()))
        from .between_motion import MODES,normalize_endpoint_overrides,normalize_overrides
        values['reconstruction_between_overrides']=normalize_overrides(values.get('reconstruction_between_overrides',()))
        values['reconstruction_endpoint_overrides']=normalize_endpoint_overrides(values.get('reconstruction_endpoint_overrides',()))
        values['reconstruction_regions']=cls._normalize_regions(values.get('reconstruction_regions',()))
        values['reconstruction_dropped_cuts']=cls._normalize_dropped(values.get('reconstruction_dropped_cuts',()))
        values['width_display']=normalize_display(values.get('width_display',{}))
        for new,old in (('width_yield_exponent','yield_sample_exponent'),('width_yield_seed','random_seed')):
            if new not in values and old in values:values[new]=values[old]
        if 'width_yield_method' not in values and values.get('yield_method')=='partition':values['width_yield_method']='grid'
        known={f.name for f in fields(cls)};q=cls(**{k:v for k,v in (values or {}).items() if k in known})
        if not isinstance(q.result_cache_directory,str):raise ValueError('结果临时文件目录必须为文本')
        choices={'reconstruction_boundary_mode':('perpendicular','wide','balanced'),'reconstruction_style':('linear','c1','c2','arc'),'width_yield_method':('importance','grid'),'yield_method':('monte_carlo','partition'),'probability_method':('sobol','monte_carlo','quadrature'),
                 'ui_scale_percent':UI_SCALE_LEVELS,
                 'space_cmap':('pastel','YlGnBu','BuPu','viridis','cividis'),
                 'space_interpolation':('nearest','bilinear','bicubic'),
                 'probability_interpolation':('nearest','bilinear','bicubic'),
                 'probability_cmap':('blue','teal','amber','rose','YlGnBu','BuPu','viridis','cividis','plasma','magma','turbo'),
                 'animation_strategy':('prepared','stream'),'evaluation_scope':('all','focus','risk'),'reconstruction_die_mode':('auto','follow','stationary'),
                 'space_scope':('moving','package'),'reconstruction_box_mode':('free','aligned'),'reconstruction_fixed_via_mode':tuple(mode for _,mode in FIXED_VIA_MODES),'reconstruction_between_motion':MODES}
        for key,allowed in choices.items():
            if getattr(q,key) not in allowed:raise ValueError('无效设置：'+key)
        limits={'width_yield_decimals':(0,12),'width_label_decimals':(0,6),'width_label_font_pt':(6,24),'drc_tolerance_um':(-10000,10000),'probability_gamma':(.1,1.),'contact_marker_size':(.1,10000),'unadapted_marker_size':(.1,10000),'drc_min_angle_deg':(1,179),'drc_cut_edge_um':(0,10000),'drc_cut_bridge_um':(0,10000),'sample_exponent':(8,18),'random_seed':(0,2147483647),'quadrature_order':(5,81),
                'tail_sigma':(4,10),'probability_cell_um':(0,1000),'angle_bins':(4,128),
                'footprint_samples':(1,8),'space_resolution':(31,401),
                'animation_fps':(10,120),'animation_speed':(1,5),'camera_speed':(1,5),'contact_box_budget':(128,32768),'animation_duration_ms':(80,3000),'animation_steps':(2,60),'probability_alpha':(.05,.95),'space_alpha':(.05,.95),'intrusion_alpha':(.05,.85)}
        integers={'width_yield_decimals','width_label_decimals','animation_fps','animation_speed','camera_speed','contact_box_budget','sample_exponent','random_seed','quadrature_order','angle_bins','footprint_samples','space_resolution','animation_duration_ms','animation_steps'}
        integers.update(('max_threads','max_memory_mb','table_page_limit','ui_scale_percent','reconstruction_two_moving_zones'))
        limits.update(table_page_limit=(2,2000),max_threads=(0,1024),max_memory_mb=(0,16777216),reconstruction_two_moving_zones=(0,3))
        limits['max_undo_steps']=(0,1000);integers.add('max_undo_steps')
        limits['autosave_interval_minutes']=(1,120);integers.add('autosave_interval_minutes')
        limits['space_export_interval_um']=(.001,10000.)
        limits.update(reconstruction_node_snap_um=(-1,1000),reconstruction_node_snap_strength=(0,1))
        limits.update(reconstruction_align_capture_px=(1,24),reconstruction_align_neighbor_px=(24,1200))
        integers.update(('reconstruction_align_capture_px','reconstruction_align_neighbor_px'))
        if -1 < q.reconstruction_node_snap_um < 0:raise ValueError('边界节点拖动吸附可填写 −1、0 或正距离')
        limits.update(reconstruction_waiver_mantissa=(1,9),reconstruction_waiver_exponent=(-99,0))
        integers.update(('reconstruction_waiver_mantissa','reconstruction_waiver_exponent'))
        if q.reconstruction_waiver_exponent==0 and q.reconstruction_waiver_mantissa!=1:
            raise ValueError('DRC 自动忽略概率不得大于 1')
        if type(q.reconstruction_auto_waive_drc) is not bool:raise ValueError('自动忽略低概率DRC必须为布尔值')
        limits.update(width_yield_exponent=(8,20),width_yield_seed=(0,2147483647),width_grid_nodes=(3,21))
        limits.update(reconstruction_pad_trigger_um=(0,1000),reconstruction_grid_nodes=(3,9),cache_max_entries=(10,100000),yield_sample_exponent=(8,20),yield_box_budget=(64,65536),yield_tolerance=(.000001,.1),

                      safe_box_precision=(.0001,.1),
                      safe_box_budget=(32,32768),safe_box_starts=(1,6),safe_box_passes=(1,8))
        integers.update(('reconstruction_grid_nodes','width_yield_exponent','width_yield_seed','width_grid_nodes','cache_max_entries','yield_sample_exponent','yield_box_budget','safe_box_budget','safe_box_starts','safe_box_passes'))
        for key,(lo,hi) in limits.items():
            v=getattr(q,key)
            if not isinstance(v,(int,float)) or not math.isfinite(v) or not lo<=v<=hi or (key in integers and int(v)!=v):
                raise ValueError(f'设置 {key} 超出范围 {lo}—{hi}')
        for key in ('autosave_enabled','reconstruction_auto','save_project_results','show_contact_markers','reconstruction_live','reconstruction_align_drag','reconstruction_allow_moving_pad','reconstruction_drc_trim','reconstruction_cross_corner','width_show_probability','show_annulus_range','show_spacing_range','show_low_contact','show_low_width','animation_enabled','animation_return_zero','probability_show_ranges','contact_marker_absolute','unadapted_marker_absolute'):
            if not isinstance(getattr(q,key),bool):raise ValueError(key+'必须为布尔值')
        import re
        color=lambda v:isinstance(v,str) and re.fullmatch(r'#[0-9a-fA-F]{6}',v)
        for key in ('contact_marker_color','unadapted_marker_color','probability_target_color'):
            if not color(getattr(q,key)):raise ValueError('颜色须为 #RRGGBB')
        if not isinstance(q.probability_ranges,(list,tuple)) or any(not isinstance(row,(list,tuple)) or len(row)!=2 or row[0] not in range(1,13) or not color(row[1]) for row in q.probability_ranges):raise ValueError('覆盖范围须为1～12整数与颜色')
        data=asdict(q)
        for key in integers:data[key]=int(data[key])
        data["probability_ranges"]=tuple((int(level),color) for level,color in q.probability_ranges)
        return cls(**data)

    @property
    def links_fixed_vias(self):
        return self.reconstruction_fixed_via_mode in ('global','individual')

    def width_key(self):
        return (True,'nominal-physical-throat-v50-pair-focus',self.drc_checks,self.drc_tolerance_um,self.evaluation_scope)

    def drc_key(self):
        """Everything that changes the DRC catalogue computed for one pose."""
        return (self.drc_min_angle_deg,self.drc_tolerance_um,self.drc_checks,
                self.drc_cut_edge_um,self.drc_cut_bridge_um,'nominal-physical-seams-v129')

    def numeric_key(self):
        return tuple(getattr(self,k) for k in ('drc_checks','probability_method','sample_exponent','random_seed',
            'quadrature_order','probability_cell_um','angle_bins','space_resolution','contact_box_budget','safe_box_precision','safe_box_budget','safe_box_starts','safe_box_passes','yield_method','yield_sample_exponent','yield_box_budget','yield_tolerance'))

    def bind_trace_widths(self,width_for):
        """Keep the discretization that generated edited route fingerprints."""
        from dataclasses import replace
        refs={row[:2] for rows in (self.reconstruction_intervals,self.reconstruction_angles,
              self.reconstruction_added,self.reconstruction_deleted,self.reconstruction_forced,
              self.reconstruction_cuts,self.reconstruction_extra_cuts,self.reconstruction_second_cuts,
              self.reconstruction_box_starts) for row in rows}
        known={(l,i):w for l,i,w in self.reconstruction_trace_widths}
        for ref in refs-known.keys():
            width=width_for(ref)
            if width>0:known[ref]=float(width)
        return replace(self,reconstruction_trace_widths=tuple((*k,known[k]) for k in sorted(known.keys()&refs)))

    def reconstruction_key(self):
        """Everything the reconstruction result depends on besides the pose."""
        return (True,'nominal-route-continuity-v139',self.reconstruction_die_mode,self.reconstruction_fixed_via_mode,self.reconstruction_fixed_via_follows,self.reconstruction_between_motion,self.reconstruction_between_overrides,self.reconstruction_box_excluded,self.drc_checks,self.evaluation_scope,self.reconstruction_style,self.reconstruction_boundary_mode,self.reconstruction_allow_moving_pad,self.reconstruction_drc_trim,self.reconstruction_cross_corner,self.reconstruction_pad_trigger_um,self.reconstruction_ignored,self.reconstruction_following,self.drc_tolerance_um,self.drc_min_angle_deg,self.drc_cut_edge_um,self.drc_cut_bridge_um,self.reconstruction_hinge_edge_overrides,
                tuple(self.reconstruction_intervals),self.reconstruction_trace_widths,
                self.reconstruction_forced,self.reconstruction_angles,self.reconstruction_deleted,self.reconstruction_added,self.reconstruction_via_crossing_overrides,
                tuple(self.reconstruction_regions),tuple(self.reconstruction_boxes),tuple(self.reconstruction_angle_boxes),self.reconstruction_box_order,self.reconstruction_box_starts,tuple(self.reconstruction_cuts),
                tuple(self.reconstruction_extra_cuts),tuple(self.reconstruction_second_cuts),
                tuple(self.reconstruction_dropped_cuts),self.reconstruction_unlinked_boxes,self.reconstruction_two_moving_zones,
                *((self.reconstruction_endpoint_overrides,) if self.reconstruction_endpoint_overrides else ()))
    def deformation_key(self):
        return ('retired-v38',)
