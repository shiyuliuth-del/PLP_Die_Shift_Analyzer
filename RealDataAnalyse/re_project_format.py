"""Portable RE project format shared with the RealDataAnalyse adapter.

The GUI's config is the single authority for physical layers and minima.
Manufacturing settings are derived, never stored as a second conflicting copy.
"""
import copy

SCHEMA='re_gds_project_v1'

def is_project(data):
    return isinstance(data,dict) and data.get('schema')==SCHEMA and data.get('mode') in ('single','dual','multi')

def manufacturing_settings(data):
    if not is_project(data):raise ValueError('不是 RE 分层补偿项目')
    c=data['config'];dual=data['mode']=='dual'
    if dual:
        rdls,via=c['rdl_layers'],c['via_layers'];v0=c['v0_layer'];minima=c.get('minima',{})
    else:
        ports=[p for p in c['interfaces'] if p['name']!='V0:1_down']
        rdls={p['metal_body']:p['metal_layer'] for p in ports if p['metal_body']!='DIE'}
        via={p['via_body']:p['via_layer'] for p in ports if p['via_body']!='DIE'}
        v0=next(p['via_layer'] for p in ports if p['name']=='V0:1_up')
        minima={('主DIE_V0:1_up' if p['name']=='V0:1_up' else p['name']):p['minimum'] for p in ports}
        required={'V0:1_up'}|{f'{name}_{mouth}' for name in via for mouth in ('up','down')}
        if {p['name'] for p in ports}!=required:
            raise ValueError('批量制造出图须启用完整层栈的上下孔口；V0:1_down 除外')
    return dict(schema=1,source=data['gds_path'],top_cell=data.get('top'),
        package_layer=c['pkg_layer'],die_layer=c['die_layer'],v0_layer=v0,
        rdl_layers=copy.deepcopy(rdls),via_layers=copy.deepcopy(via),
        main_index=c.get('main_index',c.get('die_index',0)),sub_index=c.get('sub_index'),
        disabled_bodies=[n for n,p in c['bodies'].items() if p.get('disabled')],
        initial_bodies=copy.deepcopy(c['bodies']),default_min_um=15,minima_um=copy.deepcopy(minima),
        edge_min_um=c['edge_min'],main_priority=c.get('main_priority',1),
        input_angle_direction=data.get('measurement_angle_direction','ccw'),
        fail_layer=data.get('fail_layer',[900,0]))

def update_manufacturing(data,settings):
    """Apply edits from the manufacturing UI back to the same canonical config."""
    result=copy.deepcopy(data);c=result['config']
    result['gds']=result['gds_path']=settings['source'];result['top']=settings.get('top_cell')
    result['measurement_angle_direction']=settings.get('input_angle_direction','ccw')
    result['fail_layer']=settings.get('fail_layer',[900,0])
    c['pkg_layer']=settings['package_layer'];c['die_layer']=settings['die_layer'];c['edge_min']=settings['edge_min_um']
    names=(set(settings['rdl_layers'])|set(settings['via_layers']))-{'UBM'}
    c['bodies']={name:copy.deepcopy(c['bodies'].get(name,dict(dx=0,dy=0,angle=0,disabled=False))) for name in sorted(names)}
    for name,p in c['bodies'].items():
        p['disabled']=name in settings.get('disabled_bodies',[])
        if p['disabled']:p.update(dx=0,dy=0,angle=0)
    default=settings.get('default_min_um',15);mins=settings.get('minima_um',{})
    if result['mode']=='dual':
        c['v0_layer']=settings['v0_layer'];c['rdl_layers']=settings['rdl_layers'];c['via_layers']=settings['via_layers']
        c['main_priority']=settings.get('main_priority',2)
        for key in ('main_index','sub_index'):
            if key in settings:c[key]=settings[key]
        ports=['主DIE_V0:1_up','副DIE_V0:1_up']+[f'{n}_{mouth}' for n in settings['via_layers'] for mouth in ('down','up')]
        c['minima']={name:mins.get(name,default) for name in ports}
    else:
        specs=[dict(name='V0:1_up',via_layer=settings['v0_layer'],metal_layer=settings['rdl_layers']['RDL1'],via_body='DIE',metal_body='RDL1',minimum=mins.get('主DIE_V0:1_up',default),die_only=True)]
        n=len(settings['via_layers'])+1
        for i in range(1,n):
            name=f'V{i}:{i+1}'
            for mouth,metal in [('down',f'RDL{i}'),('up','UBM' if i==n-1 else f'RDL{i+1}')]:
                if metal not in settings['rdl_layers']:continue
                specs.append(dict(name=name+'_'+mouth,via_layer=settings['via_layers'][name],metal_layer=settings['rdl_layers'][metal],via_body=name,metal_body=metal,minimum=mins.get(name+'_'+mouth,default),die_only=False))
        old=next((p for p in result.get('interfaces',[]) if p['name']=='V0:1_down'),None)
        c['interfaces']=specs;result['interfaces']=([dict(old,enabled=False)] if old else [])+[dict(p,enabled=True) for p in specs];result['n']=n
    return result
