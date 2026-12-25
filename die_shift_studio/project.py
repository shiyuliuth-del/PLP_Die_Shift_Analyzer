"""Project compatibility; geometry always comes from the referenced GDS."""
from copy import deepcopy
import math
from .core import Parameters


def _has_nonfinite_float(obj):
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, dict):
        return any(_has_nonfinite_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_nonfinite_float(v) for v in obj)
    return False

# Optional schema-5 fields. Older GDS-backed jobs use the same view defaults
# as a newly opened drawing, independent of the previously open project.

OVERLAY_DEFAULTS = dict(drc=True, space=False,
                        width=False, width_sufficient=False, reconstruction=False, footprint=False)


def restored_width_ignores(project,data,name='ignored_width_lines'):
    saved=project.get(name) or {}
    if (saved.get('sha256'),saved.get('top_cell'))!=(data.sha256,data.top_name):
        return frozenset()
    return frozenset((key,i) for key,i in saved['refs'] if key in data.layers and 0<=i<len(data.layers[key]))


def project_overlays(project):
    options = dict(OVERLAY_DEFAULTS)
    legacy = (project.get('settings') or {}).get('reconstruction_enabled',False)
    saved = project.get('overlays') or {}
    if not isinstance(saved,dict):
        raise ValueError('工程图形选项必须为对象')
    for key in options:
        default=(project.get('settings') or {}).get('show_contact_markers',True) if key=='drc' else legacy if key=='reconstruction' else options[key]
        value = saved.get(key,default)
        if not isinstance(value,bool):
            raise ValueError(f'工程图形选项 {key} 必须为布尔值')
        options[key] = value
    if options['reconstruction']:options['width']=False
    options['footprint']=bool(saved.get('footprint',False) or saved.get('probability',False))
    return options


def normalize_project(project):
    p=deepcopy(project)
    if p.get('schema_version') not in (1,2,3,4,5):
        raise ValueError('不支持此工程版本')
    if p.get('geometry'):
        raise ValueError('旧工程含手动边框。本版本仅支持GDS，请在源GDS补齐边框后重新导入')
    from .layer_roles import canonical_roles, default_export, EXPORT_ONLY
    old_roles=p.get('roles',{})
    p['roles']=canonical_roles(old_roles,p.get('motions'))
    exports=p.setdefault('layer_exports',{k:default_export(r) or old_roles[k]==EXPORT_ONLY for k,r in p['roles'].items()})
    if not isinstance(exports,dict) or any(not isinstance(k,str) or type(v) is not bool for k,v in exports.items()):
        raise ValueError('图层导出状态须为布尔映射')
    pars=p.get('parameters',{})
    if 'bga_assignment' in pars:
        pars['fixed_via_assignment']=pars.pop('bga_assignment')
    from dataclasses import asdict
    p['parameters']=asdict(Parameters.from_dict(pars,require_rdl=False))
    p.setdefault('stage_hints',{k:r for k,r in p['roles'].items() if r in ('运动过孔','晶圆段输出接口')} if p.get('schema_version',1)<3 else {})
    if p.get('geometry_indexing','legacy') not in ('legacy','merged-v39'):raise ValueError('工程图形索引模式无效')
    legacy_edits=p.get('legacy_node_edits',[])
    if not isinstance(legacy_edits,list) or any(not isinstance(q,dict) or not {'layer','index','original','nodes'}<=q.keys() for q in legacy_edits):raise ValueError('旧源片节点编辑格式无效')
    from .settings import ViewSettings
    from dataclasses import asdict
    edits=p.setdefault('node_edits',[])
    if not isinstance(edits,list) or any(not isinstance(q,dict) or not {'layer','index','original','nodes'}<=q.keys() for q in edits):
        raise ValueError('工程节点编辑必须为含图层、图形编号、源指纹与坐标的列表')
    from .area_filter import normalize_deletions
    p['deleted_shapes']=list(normalize_deletions(p.get('deleted_shapes',())))
    apd=p.get('apd_export',{})
    if (not isinstance(apd,dict) or not isinstance(apd.get('template',''),str)
        or not isinstance(apd.get('layers',{}),dict)
        or any(not isinstance(k,str) or not isinstance(v,str) for k,v in apd.get('layers',{}).items())):
        raise ValueError('APD 导出设置格式无效')
    for ignore_name in ('ignored_width_lines','ignored_reconstruction'):
        saved=p.get(ignore_name)
        if saved is not None:
            if (not isinstance(saved,dict) or not all(isinstance(saved.get(k),str) for k in ('sha256','top_cell'))
                or not isinstance(saved.get('refs'),list) or any(not isinstance(r,(list,tuple)) or len(r)!=2
                or not isinstance(r[0],str) or type(r[1]) is not int or r[1]<0 for r in saved['refs'])):
                raise ValueError('忽略线路须绑定源 GDS、顶层 Cell 及有效的图层和图形编号')
    height=p.get('layer_table_height',300)
    if type(height) is not int or not 110<=height<=10000:raise ValueError('图层表高度须为110～10000像素')
    p['layer_table_height']=height
    if 'selectability' in p:
        sel=p['selectability']
        if not isinstance(sel,dict) or any(not isinstance(k,str) or not isinstance(v,bool) for k,v in sel.items()):
            raise ValueError('图层选中状态须为布尔映射')
    from .measurement_data import normalize as ruler_rows
    p['rulers']=ruler_rows(p.get('rulers',[]))
    sections=p.setdefault('expanded_settings',[])
    if not isinstance(sections,list) or any(not isinstance(title,str) for title in sections):
        raise ValueError('工程设置栏目列表必须由标题字符串组成')
    titles={'全输入无接触模型良率':'结果分析','全输入良率计算':'结果分析','无接触良率计算':'结果分析',
            '宽度分析 · 良率计算':'宽度分析','宽度分析 · 元素显示':'宽度分析','DXF':'DXF输出参数','实测输出设置':'实测输出参数','安全范围':'结果分析','无接触良率':'结果分析',
            '缓存管理':'硬件与计算资源','过孔实体覆盖概率':'极端足迹','视图与预演运动':'动画',
            '连续无异常接触范围':'结果分析','固定RDL重构预演':'重构预演','DRC检查':'DRC','Space Map':'避让空间','SpaceMap':'避让空间'}
    p['expanded_settings']=list(dict.fromkeys(titles.get(title,title) for title in sections if not title.startswith('预演分析')))
    default_process=['线宽线距','过孔包围量','芯片距离','其他']
    process=p.get('expanded_process',default_process if 'expanded_process' not in p else [])
    if not isinstance(process,list) or any(not isinstance(v,str) for v in process):raise ValueError('工艺栏目列表必须由标题字符串组成')
    p['expanded_process']=list(dict.fromkeys({'DRC':'其他','图形过滤':'其他','机械净距':'芯片距离'}.get(title,title) for title in process))
    # V50 has a separate DRC category panel in Settings as well as process
    # dimensions. Only legacy projects relocate the old single DRC panel.
    if not any(k in p.get('settings',{}) for k in ('drc_checks','drc_visible')):
        p['expanded_settings']=[v for v in p['expanded_settings'] if v!='DRC']
    p['expanded_settings']=list(dict.fromkeys('DRC' if v=='接触标记' else v for v in p['expanded_settings']))
    from .measured_core import Options
    p['measured_output']=asdict(Options.from_dict(p.get('measured_output')))
    from .layout_export import OutputOptions
    p['layout_output']=asdict(OutputOptions.from_dict(p.get('layout_output')))
    from .dxf_settings import DxfSettings
    p['dxf_options']=asdict(DxfSettings.from_dict(p.get('dxf_options')))
    from .output_compensation import normalize as normalize_compensation
    p['layer_compensation']=normalize_compensation(p.get('layer_compensation'))
    if 'layer_definition' in p and p['layer_definition'] is not None:
        if not isinstance(p['layer_definition'],dict):
            raise ValueError('工程图层定义必须为对象')
        if _has_nonfinite_float(p['layer_definition']):
            raise ValueError('工程图层定义包含无效数值')
    from .drc_waivers import normalize as normalize_waivers
    p['ignored_drc']=normalize_waivers(p.get('ignored_drc'))
    if not isinstance(p.setdefault('dxf_directory',''),str):raise ValueError('DXF输出目录必须为文本')
    aliases=p.setdefault('network_names',{})
    if not isinstance(aliases,dict) or any(not isinstance(k,str) or not isinstance(v,str) or not v.strip() or len(v)>120 for k,v in aliases.items()):
        raise ValueError('工程网络名格式无效')
    if not isinstance(p.setdefault('drawing_import_options',{}),dict):raise ValueError('DXF 输入参数必须为对象')
    if not isinstance(p.setdefault('dxf_source',''),str):raise ValueError('DXF 来源路径必须为文本')
    names=p.setdefault('dxf_layer_names',{})
    if not isinstance(names,dict) or any(not isinstance(k,str) or not isinstance(v,str) for k,v in names.items()):
        raise ValueError('DXF 图层名称格式无效')
    paths=p.setdefault('dxf_outlines',[])
    if not isinstance(paths,list) or any(not isinstance(row,(list,tuple)) or len(row)!=3 or
                row[0] not in p['roles'] or row[1] not in ('A','B','C') or not isinstance(row[2],(list,tuple)) or len(row[2])<2
                for row in paths):
        raise ValueError('DXF 动静区轮廓格式无效')
    if paths:
        import numpy as np
        for _,_,vertices in paths:
            xy=np.asarray(vertices,dtype=float)
            if xy.shape!=(len(vertices),2) or not np.isfinite(xy).all():raise ValueError('DXF 动静区轮廓坐标无效')
    from .project_reconcile import validate_hashes
    validate_hashes(p)
    view=p.get('extreme_view',{})
    if not isinstance(view,dict):raise ValueError('工程极端情况视图必须是对象')
    view={'mode':'risk','page':1,'page_size':64,**view}
    if view['mode'] not in ('all','focus','risk') or any(type(view[k]) is not int or view[k]<1 for k in ('page','page_size')):
        raise ValueError('工程极端情况视图须包含有效目录类型、正整数页码及页大小')
    # Keep the old first pose on screen when the larger pages absorb a V26 page.
    filtered=view.get('filter_problems',True)
    if type(filtered) is not bool:raise ValueError('过滤无问题情况必须为布尔值')
    mode=view.get('filter_mode','drc' if filtered else 'all')
    if mode not in ('all','drc','failed'):raise ValueError('极端情况筛选模式无效')
    settings=ViewSettings.from_dict(p.get('settings'))
    settings=settings.bind_trace_widths(lambda ref:p['parameters']['line_width_um'])
    page_size=settings.table_page_limit-1
    p['extreme_view']=dict(filter_mode=mode,filter_problems=mode!='all',mode=view['mode'],page=1+(view['page']-1)*view['page_size']//page_size,page_size=page_size)
    p['overlays']=project_overlays(p)
    p['settings']=asdict(settings)
    p['settings']['show_contact_markers']=p['overlays']['drc']
    p['schema_version']=5;p.pop('geometry',None)
    return p
