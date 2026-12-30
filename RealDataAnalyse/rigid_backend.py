"""Measured-panel adapter for the RE_gds_analysis rigid layer solver.

Measurements, package matching and their SQLite audit stay in RealDataAnalyse.
No reconstruction or automatic pad enlargement is performed here.
"""
from concurrent.futures import ProcessPoolExecutor, wait, FIRST_COMPLETED
from contextlib import closing
from dataclasses import replace, asdict
import copy
import csv
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import uuid

import gdstk
import numpy as np

from .storage import GlobalRunQueue, Ledger, Lease, dumps, is_global_queue_disabled, sha256
from .re_project_format import is_project as is_re_project,manufacturing_settings
from .rigid_engine.core import Document, Pose, center, move
from .rigid_engine.dual import DualConfig, analyze_dual, prepare, solve_dual, origins, body_pose

BACKEND = 'LayerCompensation'
CONFIG_NAME = 'LayerCompensation.json'


def config_path(project):
    p=Path(project).resolve()
    if p.is_file() and is_re_project(json.loads(p.read_bytes())):return p
    return Path(project).resolve().parent / 'RealDataAnalyse' / CONFIG_NAME


def load_config(project, override=None):
    path = config_path(project)
    if override is None:
        if not path.is_file():
            raise ValueError(f'请先配置分层补偿：{path}')
        data = json.loads(path.read_bytes())
        settings = manufacturing_settings(data) if is_re_project(data) else data
    else:
        settings = copy.deepcopy(override)
    if settings.get('schema') != 1:
        raise ValueError('不支持的分层补偿配置版本')
    source = Path(settings['source'])
    source = (Path(project).resolve().parent / source).resolve() if not source.is_absolute() else source.resolve()
    if source.suffix.lower() != '.gds' or not source.is_file():
        raise ValueError('分层补偿源图纸须为已有 GDS 文件')
    doc = Document(source, settings.get('top_cell'))
    key = lambda value: tuple(map(int, value))
    pkg, die, v0 = [key(settings[name]) for name in ('package_layer', 'die_layer', 'v0_layer')]
    for layer in (pkg, die, v0):
        if layer not in doc.layers:
            raise ValueError(f'图纸缺少指定层 {layer[0]}/{layer[1]}')
    dies = doc.dies(die)
    if len(dies) not in (1, 2):
        raise ValueError('当前补偿后端支持单芯或双芯封装')
    main = max(range(len(dies)), key=lambda index: dies[index].area)
    sub = 1-main if len(dies) == 2 else None
    if 'main_index' in settings:
        main=settings['main_index'];sub=settings.get('sub_index')
        if type(main) is not int or not 0<=main<len(dies) or (len(dies)==2 and (type(sub) is not int or not 0<=sub<len(dies) or sub==main)):
            raise ValueError('项目主、副 DIE 编号与图纸不符')
    rdls = {name:key(value) for name,value in settings['rdl_layers'].items()}
    vias = {name:key(value) for name,value in settings['via_layers'].items()}
    n = len(vias)+1
    if set(vias) != {f'V{i}:{i+1}' for i in range(1,n)}:
        raise ValueError('过孔命名须连续，例如 V1:2、V2:3')
    expected = {f'RDL{i}' for i in range(1,n)}
    if set(rdls) not in (expected, expected|{'UBM'}):
        raise ValueError('RDL 层须连续；末端 UBM 可选')
    if settings.get('input_angle_direction', 'ccw') not in ('ccw', 'cw'):
        raise ValueError('测量正角方向须为 ccw（逆时针）或 cw（顺时针）')
    locked = settings.get('disabled_bodies', [])
    names = (set(rdls)|set(vias))-{'UBM'}
    if set(locked)-names:
        raise ValueError('禁用补偿列表含未知运动层')
    edge = float(settings.get('edge_min_um', 30))
    minimum = float(settings.get('default_min_um',15))
    priority = float(settings.get('main_priority',2))
    minima = {k:float(v) for k,v in settings.get('minima_um',{}).items()}
    if any(not math.isfinite(v) or v < 0 for v in [edge,minimum,*minima.values()]) or not math.isfinite(priority) or priority<=0:
        raise ValueError('边距与 overlap 最小值须非负、主 DIE 优先系数须为正数')
    initial=settings.get('initial_bodies',{})
    bodies={}
    for name in sorted(names):
        values=[float(initial.get(name,{}).get(k,0)) for k in ('dx','dy','angle')]
        if not all(map(math.isfinite,values)):raise ValueError('项目初始补偿须为有限数值')
        bodies[name]=Pose(disabled=True) if name in locked else Pose(*values)
    cfg = DualConfig(pkg,die,main,sub,v0,rdls,vias,Pose(),Pose(),bodies,
                     main_priority=priority,edge_min=edge)
    specs = prepare(doc,cfg)
    allowed = {s['name'] for s in specs}
    if set(minima)-allowed:
        raise ValueError('孔口最小值包含未知名称：'+', '.join(sorted(set(minima)-allowed)))
    cfg.minima = {name:minima.get(name,minimum) for name in allowed}
    # No two moving bodies can share a physical layer; frame/DIE never overlap mappings.
    mapped = [pkg,die,v0,*rdls.values(),*vias.values()]
    if len(set(mapped)) != len(mapped):
        raise ValueError('封装、DIE、V0、RDL、过孔必须映射到不同的物理层')
    fail = tuple(settings.get('fail_layer',[900,0]))
    if fail in doc.layers or len(fail)!=2 or any(type(v) is not int or not 0<=v<=65535 for v in fail):
        raise ValueError('FAIL 标记层须为未占用的有效 GDS 层')
    settings['fail_layer'] = list(fail)
    return settings,doc,cfg


def project_info(project):
    settings,doc,cfg = load_config(project)
    dies = doc.dies(cfg.die_layer)
    return dict(backend=BACKEND,ready=True,running=False,batch=None,
                project=str(Path(project).resolve()),instance_id='local-layer-compensation',
                die_count=len(dies),board_bounds_um=list(doc.frame(cfg.pkg_layer).bounds),
                dies=[dict(die=i+1,center_um=list(center(d)),bounds_um=list(d.bounds)) for i,d in enumerate(dies)],
                source=doc.path,top_cell=doc.top_name,source_sha256=sha256(doc.path),config=str(config_path(project)))


class LocalTransport:
    """Local project inspection; deliberately does not impersonate a remote IPC service."""
    backend = BACKEND
    process = None
    def __init__(self, endpoint, **kwargs):
        self.endpoint = Path(endpoint)
        self.project = kwargs.get('project')
    def request(self, command, args=None, **kwargs):
        if command in ('project.open','app.start'):
            self.project = (args or {}).get('path', self.project)
        if command in ('info','ping','project.open','session.prepare','output.configure') and self.project:
            return {'result':project_info(self.project)}
        raise ValueError('分层补偿直接在本程序内运行；请使用创建任务/运行任务按钮')
    def alive(self): return False
    def owns_descriptor(self,*args): return False


_worker = None
def _init_worker(project, frozen, marker):
    global _worker
    from die_shift_studio.worker_health import pin_worker_blas_threads
    pin_worker_blas_threads()
    settings,doc,cfg = load_config(project,frozen)
    raw = gdstk.read_gds(doc.path)
    top = next(c for c in raw.top_level() if c.name==doc.top_name)
    polys = top.get_polygons(apply_repetitions=True,include_paths=True,depth=None)
    scale = raw.unit*1e6
    for poly in polys:
        if scale!=1: poly.scale(scale)
    labels = top.get_labels(apply_repetitions=True,depth=None)
    for label in labels:
        label.origin = tuple(np.array(label.origin)*scale)
    _worker = (settings,doc,cfg,prepare(doc,cfg),polys,labels,Path(marker))


def _check_cancel():
    if _worker[-1].exists():
        raise InterruptedError('已停止分层补偿计算')


def _pose_config(payload, context=None):
    settings,doc,cfg,*_ = _worker if context is None else context
    dies = payload['dies']
    if len(dies)!=len(doc.dies(cfg.die_layer)) or {p['die'] for p in dies}!=set(range(1,len(dies)+1)):
        raise ValueError('任务 DIE 编号与分层图纸不一致，请重新导入测量数据')
    direction = -1 if settings.get('input_angle_direction','ccw')=='ccw' else 1
    poses = {}
    for p in dies:
        values = [float(p[k]) for k in ('dx_um','dy_um','angle_deg')]
        if not all(map(math.isfinite,values)):raise ValueError('测量偏移必须是有限数值')
        expected = center(doc.dies(cfg.die_layer)[p['die']-1])
        if 'rotation_center_um' in p and math.dist(p['rotation_center_um'],expected)>1e-6:
            raise ValueError('任务旋转中心与分层图纸不一致，请重新导入测量数据')
        poses[p['die']-1] = Pose(values[0],values[1],direction*values[2])
    return replace(cfg,main_pose=poses[cfg.main_index],sub_pose=poses.get(cfg.sub_index,Pose()))


def _emit_package(payload,cfg,result,feasible,path):
    settings,doc,_,specs,polys,labels,_ = _worker
    lib = gdstk.Library(unit=1e-6,precision=max(1e-12,doc.grid_um*1e-6))
    cell = lib.new_cell(payload['cell'])
    origin = doc.frame(cfg.pkg_layer).bounds[:2]
    expected={}
    if not feasible:
        # Reject the complete package: no failing copper is released as manufacturing data.
        box = doc.frame(cfg.pkg_layer).bounds
        cell.add(gdstk.rectangle((box[0]-origin[0],box[1]-origin[1]),
                                (box[2]-origin[0],box[3]-origin[1]),layer=settings['fail_layer'][0],datatype=settings['fail_layer'][1]))
    else:
        org = origins(doc,cfg)
        mapping = {key:name for name,key in [*cfg.rdl_layers.items(),*cfg.via_layers.items()]}
        dies = doc.dies(cfg.die_layer)
        def body_for(layer,shape):
            if layer in mapping:return mapping[layer]
            if layer not in (cfg.die_layer,cfg.v0_layer):return None
            owners = [i for i,d in enumerate(dies) if d.buffer(1e-7).covers(shape)]
            if len(owners)!=1:raise ValueError('输出图元无法唯一归属 DIE')
            return 'DIE1' if owners[0]==cfg.main_index else 'DIE2'
        from shapely.geometry import Polygon,Point
        for poly in polys:
            q = poly.copy(); layer = (q.layer,q.datatype)
            body = body_for(layer,Polygon(q.points))
            if body:
                p = body_pose(cfg,body); pivot = org[body] if body in ('DIE1','DIE2') else org['board']
                q.rotate(-math.radians(p.angle),pivot);q.translate(p.dx,p.dy)
            q.translate(-origin[0],-origin[1]);cell.add(q)
            expected.setdefault(layer,[]).append(Polygon(q.points))
        for label in labels:
            q = label.copy(); body = body_for((q.layer,q.texttype),Point(q.origin))
            if body:
                p = body_pose(cfg,body); pivot = org[body] if body in ('DIE1','DIE2') else org['board']
                from .rigid_engine.core import move_points
                q.origin = tuple(move_points(np.asarray([q.origin]),p,pivot)[0])
                q.rotation = (q.rotation or 0)-math.radians(p.angle)
            q.origin = tuple(np.asarray(q.origin)-origin);cell.add(q)
    lib.write_oas(path,validation='crc32')
    if feasible and not _verify_written(path,cfg,result,expected):
        _emit_package(payload,cfg,result,False,path)
        return False
    return feasible


def _verify_written(path,cfg,result,expected):
    """Check enclosures on the re-read OAS, keeping each nominal copper owner.

    OAS may reorder polygons, so restore correspondence by contour equality
    within the writing grid, rather than relying on its polygon order.
    """
    import shapely
    from shapely.geometry import Polygon
    from shapely.strtree import STRtree
    from shapely.ops import unary_union
    from shapely import affinity
    from .rigid_engine.core import overlap,clearance_pass
    _,doc,_,specs,*_=_worker
    decoded={}
    for p in gdstk.read_oas(path).top_level()[0].get_polygons(apply_repetitions=True):
        decoded.setdefault((p.layer,p.datatype),[]).append(Polygon(p.points))
    matched={};tolerance=max(doc.grid_um*2,1e-7)
    for layer,geoms in expected.items():
        if len(geoms)!=len(decoded.get(layer,[])):raise ValueError('输出图元数量不一致')
        tree=STRtree(decoded[layer]);matched[layer]=[]
        for shape in geoms:
            indices=tree.query(shape.buffer(tolerance))
            distances=[(shape.hausdorff_distance(decoded[layer][int(i)]),int(i)) for i in indices]
            if not distances or min(distances)[0]>tolerance:raise ValueError('输出图元与计算姿态不一致')
            matched[layer].append(decoded[layer][min(distances)[1]])
    owner_indices=getattr(doc,'_export_owners',None)
    if owner_indices is None:
        owner_indices={}
        for spec in specs:
            for _,_,owner,copper in spec['items']:
                identity=(spec['metal_key'],owner)
                if identity not in owner_indices:
                    ids=[i for i,p in enumerate(doc.layers[spec['metal_key']]) if copper.buffer(1e-7).covers(p)]
                    if not ids:raise ValueError('输出时丢失名义铜皮归属')
                    owner_indices[identity]=ids
        doc._export_owners=owner_indices
    metals={identity:unary_union([matched[identity[0]][i] for i in ids]) for identity,ids in owner_indices.items()}
    for row in result.rows:
        via=matched[row['via_key']][row['via_index']]
        actual,inside=overlap(via,metals[(row['metal_key'],row['owner'])])
        row.update(actual=actual,inside=inside,ok=inside and clearance_pass(actual,row['minimum']))
    org=doc.frame(cfg.pkg_layer).bounds[:2]
    pkg=affinity.translate(doc.frame(cfg.pkg_layer),xoff=-org[0],yoff=-org[1])
    for edge in result.edges:
        gap,inside=overlap(unary_union(matched[edge['layer']]),pkg)
        edge.update(gap=gap,inside=inside,ok=inside and clearance_pass(gap,cfg.edge_min))
    return result.feasible


def _solve_package(seq,package,payload,path):
    _check_cancel()
    settings,doc,base,specs,*_ = _worker
    cfg = _pose_config(payload)
    solved = solve_dual(doc,cfg,prepared=specs,cancel_check=_check_cancel)
    _check_cancel()
    cfg = replace(cfg,bodies=solved['poses'])
    # Recheck the exact final rounded poses before allowing any copper in the output.
    result = analyze_dual(doc,cfg,specs)
    feasible = _emit_package(payload,cfg,result,result.feasible,path)
    bad = [r for r in result.rows if not r['ok']]
    edges = [e for e in result.edges if not e['ok']]
    record = dict(seq=seq,package=package,cell=payload['cell'],position_um=payload['position_um'],
                  input_dies=payload['dies'],feasible=feasible,poses={k:asdict(v) for k,v in cfg.bodies.items()},
                  bad_ports=len(bad),bad_edges=len(edges),
                  min_actual_um=min(r['actual'] for r in result.rows),
                  min_edge_um=min(e['gap'] for e in result.edges),
                  ports={s['name']:dict(actual_min_um=min(r['actual'] for r in result.rows if r['port']==s['name']),minimum_um=s['minimum']) for s in specs},
                  issues=[{k:r[k] for k in ('port','via_index','minimum','actual','inside','x','y')} for r in bad],
                  edge_issues=edges,
                  reason='' if feasible else '未找到全部达标方案；本封装仅输出 FAIL 标记，未输出制造铜皮')
    return record


def engine_hashes():
    import sys
    if getattr(sys,'frozen',False):
        return {Path(sys.executable).name:sha256(sys.executable)}
    root=Path(__file__).parent
    return {p.name:sha256(p) for p in (Path(__file__),root/'rigid_engine'/'core.py',root/'rigid_engine'/'dual.py')}


class RigidRunner:
    def __init__(self,database,project,output,stop=None,progress=lambda _:None,workers=0,memory_mb=0,template=None,
                 bypass_limits=(0,0,0),skip_drc_limits=(0,0,0),create_cells=True,templates=None,
                 omit_error_packages=False,theory_coords=None,track_running_state=False,layer_definition=None,
                 save_final_map=True,marks=None,mark_arc_points=None,no_layout_output=None,no_global_queue=None,**kwargs):
        from .layer_def_common import extract_required_via_route_layers, resolve_layer_definition
        from .mark_info import DEFAULT_MARK_ARC_POINTS, normalize_mark_arc_points, normalize_mark_list
        from die_shift_studio.resources import effective_resource_quota, resource_profile
        self.database=Path(database).resolve(); self.project=str(Path(project).resolve())
        self.output=Path(output).resolve(); self.stop=stop if stop is not None else threading.Event()
        self.progress=progress
        if (isinstance(workers,bool) or not isinstance(workers,int) or not 0<=workers<=64
                or isinstance(memory_mb,bool) or not isinstance(memory_mb,int)
                or (memory_mb!=0 and not 128<=memory_mb<=1048576)):
            raise ValueError('并发或内存设置超出范围')
        quota_w,quota_mb=effective_resource_quota(workers=workers,memory_mb=memory_mb)
        self.memory_mb=int(quota_mb) if quota_mb else 0
        base_workers=int(quota_w) if quota_w else min(4,os.cpu_count() or 1)
        profile=resource_profile()
        avail_mb=profile['available_memory_mb']
        eff_mem_mb=min(avail_mb,self.memory_mb) if self.memory_mb else avail_mb
        mem_cap=max(1,int(eff_mem_mb*0.75)//256)
        self.workers=max(1,min(8,base_workers,mem_cap))
        self._no_global_queue_explicit=no_global_queue
        self.template=template;self.templates=templates;self.create_cells=create_cells
        if type(omit_error_packages) is not bool:raise ValueError('不输出失效封装须为布尔值')
        self.omit_error_packages=omit_error_packages
        self.theory_coords=theory_coords
        self.save_final_map=bool(save_final_map)
        self._no_layout_output_explicit=no_layout_output
        self.no_layout_output=bool(no_layout_output)
        self._marks_explicit=marks is not None
        self._marks=normalize_mark_list(marks) if marks is not None else []
        self._mark_arc_points_explicit=mark_arc_points is not None
        self._mark_arc_points=normalize_mark_arc_points(
            mark_arc_points if mark_arc_points is not None else DEFAULT_MARK_ARC_POINTS
        )
        self._track_running_state=track_running_state
        self.layer_definition=layer_definition
        from die_shift_studio.jobs import REALDATA_DIRECTORY
        proj_parent = Path(self.project).parent
        out_root = (
            self.output.parent.parent
            if (self.output.parent.name.lower() == 'output' and self.output.is_relative_to(proj_parent))
            else proj_parent
        )
        if out_root.name == REALDATA_DIRECTORY:
            out_root = out_root.parent
        self._project_root = out_root if out_root.is_dir() else proj_parent
        self._layer_definition,self._layer_def_source=resolve_layer_definition(
            self.project,explicit_layer_def=layer_definition,project_root=self._project_root,
        )
        self._required_via_route_layers=extract_required_via_route_layers(self._layer_definition)
        if self.output.suffix.lower()!='.oas':raise ValueError('制造图纸输出须为 .oas')
        if any(bypass_limits) or any(skip_drc_limits):raise ValueError('分层补偿逐封装完整校核，不支持原图直出或跳过校核阈值')

    def _global_queue_disabled(self):
        return is_global_queue_disabled(self._no_global_queue_explicit)

    def _should_track_running(self):
        flag = self._track_running_state
        if isinstance(flag, threading.Event):
            return flag.is_set()
        if callable(flag):
            try:
                return bool(flag())
            except Exception:
                return False
        return bool(flag)

    def run(self):
        settings,doc,base = load_config(self.project)
        self.output.parent.mkdir(parents=True,exist_ok=True)
        if self.output in (Path(doc.path),Path(self.project),self.database):raise ValueError('输出不能覆盖输入文件')
        from .projects import template_files
        raw_templates = self.templates if self.templates is not None else self.template
        cache=Path(self.project).parent/'RealDataAnalyse'/'Cache'/'LayerCompensation'
        cache.mkdir(parents=True,exist_ok=True)
        with Lease(str(self.database)+'.layer-lock'),Lease(str(self.output)+'.layer-lock'),GlobalRunQueue(stop=self.stop,progress=self.progress,disabled=self._global_queue_disabled()),closing(Ledger(self.database)) as ledger:
            from .quadrants import is_partitions_only_measurement
            self.no_layout_output = bool(
                self._no_layout_output_explicit
                or ledger.get('no_layout_output')
                or is_partitions_only_measurement(ledger.get('measurement'))
            )
            if self.no_layout_output:
                resolved_templates = []
                ledger.set('no_layout_output', True)
                self._layer_definition = None
                self._layer_def_source = ''
                self._required_via_route_layers = []
                self._marks = []
                self._marks_explicit = False
                self.theory_coords = None
                self.progress('当前为「无 TransInfo 仅统计模式」：将逐象限、逐封装计算并输出良率报表与失效分布，不输出正式 OAS 图纸')
            else:
                resolved_templates = template_files(Path(self.project).parent, raw_templates) if raw_templates else []
                if any(Path(p).resolve()==self.output for p in resolved_templates):raise ValueError('输出不能覆盖模板')
            from .mark_info import has_drawable_marks, inject_g_mark_into_oas, normalize_mark_arc_points, normalize_mark_list
            if not self.no_layout_output:
                if self._layer_definition is None:
                    saved_ledger_ld = ledger.get('layer_definition')
                    if isinstance(saved_ledger_ld, dict):
                        from .layer_def_common import extract_required_via_route_layers, resolve_layer_definition
                        self._layer_definition, self._layer_def_source = resolve_layer_definition(
                            self.project,
                            ledger_layer_def=saved_ledger_ld,
                            project_root=self._project_root,
                        )
                        if self._layer_def_source == '任务账本恢复' and ledger.get('layer_def_source'):
                            self._layer_def_source = str(ledger.get('layer_def_source'))
                        self._required_via_route_layers = extract_required_via_route_layers(self._layer_definition)
                if self._layer_definition is not None:
                    ledger.set('layer_definition', self._layer_definition)
                    if self._layer_def_source and self._layer_def_source != '任务账本恢复':
                        ledger.set('layer_def_source', self._layer_def_source)
                if self._marks_explicit:
                    ledger.set('marks', self._marks)
                else:
                    saved_marks = ledger.get('marks')
                    if isinstance(saved_marks, list):
                        self._marks = normalize_mark_list(saved_marks)
                if self._mark_arc_points_explicit:
                    ledger.set('mark_arc_points', self._mark_arc_points)
                else:
                    saved_arc = ledger.get('mark_arc_points')
                    if saved_arc is not None:
                        self._mark_arc_points = normalize_mark_arc_points(saved_arc)
                if self._required_via_route_layers:
                    from .layer_def_common import summarize_layer_definition
                    ld_sum = summarize_layer_definition(self._layer_definition)
                    src_tag = f'（{self._layer_def_source}）' if self._layer_def_source else ''
                    non_rec = ld_sum['non_recon_layers']
                    non_rec_tag = f'；未参与重构层 {len(non_rec)} 个（{"、".join(non_rec)}）将写入 G_COMMON' if non_rec else ''
                    mark_row = ld_sum.get('mark_layer')
                    mark_tag = (
                        f'；G_MARK 层名：{mark_row.get("name") or "G_MARK"}'
                        if isinstance(mark_row, dict) else ''
                    )
                    self.progress(f'已载入图层定义{src_tag}：共 {ld_sum["total_via_route"]} 个过孔/线路层{non_rec_tag}{mark_tag}')
                elif self._layer_definition is not None:
                    from .layer_def_common import summarize_layer_definition
                    ld_sum = summarize_layer_definition(self._layer_definition)
                    mark_row = ld_sum.get('mark_layer')
                    src_tag = f'（{self._layer_def_source}）' if self._layer_def_source else ''
                    if isinstance(mark_row, dict):
                        self.progress(
                            f'已载入图层定义{src_tag}：已配置 G_MARK 层名 {mark_row.get("name") or "G_MARK"}'
                            + (f'（{mark_row["layer_key"]}）' if mark_row.get('layer_key') else '')
                        )
            if ledger.get('die_count')!=len(doc.dies(base.die_layer)):raise ValueError('任务芯片数量与补偿图纸不一致')
            from .measurements import nominal_geometry
            if ledger.get('nominal_geometry')!=nominal_geometry(project_info(self.project)):
                raise ValueError('任务不是按当前完整分层图纸导入，请校验 Excel 并创建新任务')
            for source in [*ledger.get('sources',[]),*ledger.get('coordinate_sources',[])]:
                if sha256(source['path'],self.stop)!=source['sha256']:raise ValueError('测量输入发生变化，请重新导入')
            snapshot = dict(settings=settings,source_sha256=sha256(doc.path,self.stop),
                            project_sha256=sha256(self.project,self.stop),
                            engine_sha256=engine_hashes())
            run_id=uuid.uuid4().hex
            ledger.set('layer_compensation',dict(snapshot,run_id=run_id))
            elapsed_base = float(ledger.get('elapsed_seconds', 0.0) or 0.0)
            run_started = time.monotonic()
            ledger.set('state','running');ledger.set('display_progress',[0,0])
            supplement_meta = ledger.get('supplement')
            is_supplement = isinstance(supplement_meta, dict) and supplement_meta.get('mode') == 'supplement'
            from .theory_coords import format_alignment_note, resolve_run_theory_coords
            if self.no_layout_output:
                _theory_meta, unmeasured_sites = None, []
            else:
                _theory_meta, unmeasured_sites = resolve_run_theory_coords(
                    ledger, self.theory_coords, stop=self.stop, progress=self.progress,
                    is_supplement=is_supplement, allow_snap_when_computed=True,
                )
            if is_supplement:
                unmeasured_sites = []
                if _theory_meta is not None:
                    self.progress('补充运行模式沿用 Template 整板底图，保持原封装坐标且不重复叠加无量测原始封装 Cell')
            elif _theory_meta is not None:
                self.progress(
                    f'已加载芯片理论位置坐标：理论封装 {_theory_meta["count"]} 颗，'
                    f'匹配实测 {_theory_meta["matched"]} 颗，'
                    f'待摆共享原始封装 Cell {len(unmeasured_sites)} 颗'
                    f'{format_alignment_note(_theory_meta)}'
                )
            jobs=ledger.db.execute('select seq,package,payload from packages order by seq').fetchall()
            if not jobs:raise ValueError('任务没有封装记录')
            with ledger.db:
                ledger.db.execute("update packages set state='pending',task=null,result=null")
            self.progress(f'分层刚体补偿 · {len(jobs)} 个封装 · {self.workers} 个计算进程 · 0.05 μm / 0.05° 网格')
            from die_shift_studio.worker_health import (
                SafeTemporaryDirectory, bootstrap_spawn_worker, clear_pyinstaller_reset_env,
                register_pool, stop_pool, unregister_pool,
            )
            with SafeTemporaryDirectory(prefix='run-',dir=cache) as scratch:
                stage=Path(scratch);marker=stage/'cancel';results=[];pending={};index=0
                clear_pyinstaller_reset_env()
                pool=register_pool(ProcessPoolExecutor(
                    max_workers=self.workers,
                    mp_context=multiprocessing.get_context('spawn'),
                    initializer=bootstrap_spawn_worker,
                    initargs=('RealDataAnalyse.rigid_backend','_init_worker',(self.project,settings,str(marker))),
                ))
                completed_ok=False
                running_buf=[]
                last_running_flush=time.monotonic()
                was_tracking_running=False
                try:
                    while index<len(jobs) or pending:
                        if self.stop.is_set():marker.touch();raise InterruptedError('已停止；原输出未替换')
                        tracking_now=self._should_track_running()
                        if tracking_now and not was_tracking_running and pending:
                            running_buf.extend(s for s, _ in pending.values())
                        was_tracking_running=tracking_now
                        while index<len(jobs) and len(pending)<self.workers*2:
                            seq,package,raw=jobs[index];index+=1
                            payload=json.loads(raw);path=str(stage/f'{seq}.oas')
                            future=pool.submit(_solve_package,seq,package,payload,path);pending[future]=(seq,path)
                            if tracking_now:
                                running_buf.append(seq)
                        if running_buf and (len(running_buf)>=max(4,self.workers) or time.monotonic()-last_running_flush>=.25 or index>=len(jobs)):
                            with ledger.db:
                                ledger.db.executemany("update packages set state='running' where seq=? and state='pending'",((s,) for s in running_buf))
                            running_buf.clear();last_running_flush=time.monotonic()
                        done,_=wait(pending,timeout=.25,return_when=FIRST_COMPLETED)
                        for future in done:
                            seq,path=pending.pop(future);record=future.result();results.append(record)
                            if seq in running_buf:
                                running_buf.remove(seq)
                            with ledger.db:
                                ledger.db.execute('update packages set state=?,result=? where seq=?',
                                                  ('computed' if record['feasible'] else 'computed_with_issues',dumps(record),seq))
                            failed=sum(not r['feasible'] for r in results)
                            cur_elapsed=round(elapsed_base+max(0.0,time.monotonic()-run_started),2)
                            ledger.set('display_progress',[len(results),failed])
                            ledger.set('elapsed_seconds',cur_elapsed)
                            self.progress(dict(current=len(results),total=len(jobs),package_count=True,published=False,
                                               stage='[3/6] 分层刚体补偿',
                                               failed_packages=failed,error_packages=failed,elapsed_seconds=cur_elapsed,
                                               text=f'分层补偿 {len(results)}/{len(jobs)} · FAIL {failed}'))
                    completed_ok=True
                finally:
                    if not completed_ok or self.stop.is_set():
                        try:
                            with ledger.db:
                                ledger.db.execute("update packages set state='pending' where state='running'")
                        except Exception:
                            pass
                    ledger.set('elapsed_seconds',round(elapsed_base+max(0.0,time.monotonic()-run_started),2))
                    if pending or self.stop.is_set():marker.touch()
                    if completed_ok and not self.stop.is_set():
                        unregister_pool(pool)
                        pool.shutdown(wait=True,cancel_futures=False)
                    else:
                        stop_pool(pool)
                if self.stop.is_set():raise InterruptedError('已停止；原输出未替换')
                results.sort(key=lambda r:r['seq'])
                unmeasured_added_count = 0
                injected_common_layers = []
                mark_stats = {}
                staged = None
                if not self.no_layout_output:
                    self.progress(dict(phase=True,stage_index=4,stage_total=6,stage_fraction=0.1,
                                       completed=len(results),total=len(jobs),
                                       text='[4/6] 生成整板分层 Cell 图纸 · 校验并合成大板 OAS 与补偿明细'))
                    lib=gdstk.Library(unit=1e-6,precision=max(1e-12,doc.grid_um*1e-6));panel=lib.new_cell('LAYER_COMPENSATED_PANEL')
                    emitted_count = 0
                    for record in results:
                        if self.omit_error_packages and not record['feasible']:
                            continue
                        sub=gdstk.read_oas(stage/f'{record["seq"]}.oas')
                        cell=sub.top_level()[0];lib.add(*sub.cells)
                        panel.add(gdstk.Reference(cell,origin=record['position_um']))
                        emitted_count += 1
                    if resolved_templates:
                        if len(resolved_templates) == 1 and not is_supplement:
                            path=resolved_templates[0]
                            template_lib=(gdstk.read_gds if path.suffix.lower()=='.gds' else gdstk.read_oas)(path)
                            scale=template_lib.unit*1e6
                            existing={c.name for c in lib.cells}
                            # Rename template cells consistently; references keep their object identity.
                            for i,cell in enumerate(template_lib.cells):
                                name=f'TEMPLATE_{i:06d}'
                                if name in existing:raise ValueError('模板 Cell 名称冲突')
                                cell.name=name
                            lib.add(*template_lib.cells)
                            for cell in template_lib.top_level():panel.add(gdstk.Reference(cell,magnification=scale))
                            snapshot['template_sha256']=sha256(path,self.stop)
                    staged=stage/'panel.oas';lib.write_oas(staged,validation='crc32')
                    need_layer_def_check = bool(self._required_via_route_layers)
                    need_mark_inject = has_drawable_marks(self._marks)
                    if not need_mark_inject:
                        if self._marks:
                            from .mark_info import drawable_marks
                            _, skipped_m = drawable_marks(self._marks)
                            if skipped_m:
                                self.progress(
                                    f'Mark 表格中 {len(skipped_m)} 行因缺少形状/坐标/有效尺寸已跳过添加 G_MARK 环节，继续输出大板 OAS'
                                )
                        else:
                            self.progress('未检测到 Mark 信息，已跳过添加 G_MARK 环节')
                    if (resolved_templates and (len(resolved_templates) > 1 or is_supplement)) or unmeasured_sites or need_layer_def_check or need_mark_inject:
                        from .backend_template import merge_templates_into_oas
                        from .layer_def_common import inject_missing_via_route_into_g_common
                        from .ws_policy import build_original_cell_in_library
                        replace_cells = [r['cell'] for r in results] if is_supplement else []
                        post_tpls = resolved_templates if (len(resolved_templates) > 1 or is_supplement) else []
                        p_info = project_info(self.project) if (unmeasured_sites or need_layer_def_check) else None
                        orig_builder = (
                            (lambda out_lib, used: build_original_cell_in_library(
                                out_lib, self.project, p_info, used_names=used,
                                layer_definition=self._layer_definition, project_root=self._project_root,
                                result_options=getattr(self, 'result_options', None),
                            ))
                            if unmeasured_sites else None
                        )
                        extra_common_injector = None
                        if need_layer_def_check:
                            surviving_positions = {
                                r['cell']: (float(r['position_um'][0]), float(r['position_um'][1]))
                                for r in results if r.get('feasible')
                            }
                            extra_common_injector = lambda out_lib, out_top: inject_missing_via_route_into_g_common(
                                out_lib, out_top, self.project, p_info,
                                self._required_via_route_layers,
                                surviving_package_positions=surviving_positions,
                                layer_definition=self._layer_definition,
                                project_root=self._project_root,
                            )
                        mark_injector = (
                            (lambda out_lib, out_top: inject_g_mark_into_oas(
                                out_lib,
                                out_top,
                                self._marks,
                                arc_points=self._mark_arc_points,
                                layer_definition=self._layer_definition,
                            ))
                            if need_mark_inject else None
                        )
                        merged_staged = stage / 'panel_merged.oas'
                        merge_stats = merge_templates_into_oas(
                            staged, post_tpls, merged_staged, self.stop,
                            replace_package_cells=replace_cells,
                            add_unmeasured_original_cells=unmeasured_sites,
                            original_cell_builder=orig_builder,
                            extra_common_injector=extra_common_injector,
                            mark_injector=mark_injector,
                            level=0, compact=False,
                        )
                        mark_stats = merge_stats.get('mark_info') if isinstance(merge_stats.get('mark_info'), dict) else {}
                        if mark_stats.get('error'):
                            self.progress(
                                f'写入 G_MARK 失败（已跳过添加 Mark 环节并继续输出大板 OAS）：{mark_stats["error"]}'
                            )
                        if mark_stats.get('collision_reallocated'):
                            self.progress(
                                f'图层定义中 G_MARK 指定层 {mark_stats.get("requested_key")} 已被其他图形占用，'
                                f'已自动改分配独立新层 {mark_stats.get("layer_key")}（层名：{mark_stats.get("layer_name")}）'
                            )
                        if mark_stats.get('skipped_count'):
                            self.progress(f'Mark 表格中有 {mark_stats["skipped_count"]} 行缺少完整形状/坐标/有效尺寸，已跳过绘制')
                        if mark_stats.get('modified'):
                            self.progress(
                                f'已输出独立 Mark 总单元 {mark_stats.get("cell_name", "G_MARK")}（共 {mark_stats.get("mark_count", 0)} 个 Mark，'
                                f'合并为 {mark_stats.get("sub_cell_count", 0)} 个共享子 Cell，独立图层 {mark_stats.get("layer_name", "")} '
                                f'({mark_stats.get("layer_key", "")})，圆弧精度 {mark_stats.get("arc_points", self._mark_arc_points)} 边）'
                            )
                        if merge_stats.get('empty_source_common_layers'):
                            empty_names = '、'.join(merge_stats['empty_source_common_layers'])
                            self.progress(
                                f'图层定义中的以下过孔/线路层在源图纸内无有效图形，仅保留图层名元数据：{empty_names}'
                            )
                        if merge_stats.get('rewrote_oas', True):
                            staged = merged_staged
                        else:
                            verified=gdstk.read_oas(staged)
                            if len(verified.top_level())!=1 or verified.top_level()[0].name!=panel.name:
                                raise ValueError('输出 OAS 顶层验证失败')
                            if len([r for r in verified.top_level()[0].references if r.cell_name.startswith('Package_')])!=emitted_count:
                                raise ValueError('输出 OAS 封装数量验证失败')
                        injected_common_layers = list(merge_stats.get('injected_common_layers') or [])
                        if injected_common_layers:
                            common_cname = merge_stats.get('injected_common_cell') or 'G_COMMON'
                            self.progress(
                                f'已按图层定义将未参与重构的 {len(injected_common_layers)} 个过孔/线路层'
                                f'（{"、".join(injected_common_layers)}）写入共享 Cell {common_cname}'
                            )
                        unmeasured_added_count = int(merge_stats.get('added_unmeasured_original', 0) or 0)
                        if unmeasured_added_count:
                            self.progress(
                                f'已按芯片理论位置坐标 Excel 为 {unmeasured_added_count} 个无量测封装'
                                f'在理论位置摆放共享原始封装 Cell（{merge_stats.get("original_cell_name") or "G_ORIGINAL"}）'
                            )
                        if post_tpls:
                            snapshot['template_digests'] = {str(p): sha256(p, self.stop) for p in post_tpls}
                    else:
                        verified=gdstk.read_oas(staged)
                        if len(verified.top_level())!=1 or verified.top_level()[0].name!=panel.name:
                            raise ValueError('输出 OAS 顶层验证失败')
                        if len([r for r in verified.top_level()[0].references if r.cell_name.startswith('Package_')])!=emitted_count:
                            raise ValueError('输出 OAS 封装数量验证失败')
                if sha256(doc.path,self.stop)!=snapshot['source_sha256'] or sha256(self.project,self.stop)!=snapshot['project_sha256']:
                    raise ValueError('计算过程中输入图纸或工程发生变化，未发布结果')
                # Unique reports are published before the final atomic OAS replacement.
                report_dir=self.output.parent/(self.output.stem+'_reports_'+run_id[:10]);report_dir.mkdir()
                direction=-1 if settings.get('input_angle_direction','ccw')=='ccw' else 1
                with (report_dir/'compensation.csv').open('w',encoding='utf-8-sig',newline='') as stream:
                    writer=csv.writer(stream);writer.writerow(['package','cell','panel_x_um','panel_y_um','status','body','dx_um','dy_um','rotation_deg_input_convention','disabled','bad_ports','bad_edges','min_actual_um','min_edge_um','reason'])
                    for r in results:
                        for name,p in sorted(r['poses'].items()):
                            writer.writerow([r['package'],r['cell'],*r['position_um'],'PASS' if r['feasible'] else 'FAIL',name,p['dx'],p['dy'],direction*p['angle'],p['disabled'],r['bad_ports'],r['bad_edges'],r['min_actual_um'],r['min_edge_um'],r['reason']])
                (report_dir/'packages.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
                failed=sum(not r['feasible'] for r in results)
                manifest=dict(snapshot,run_id=run_id,database=str(self.database),
                              output='' if self.no_layout_output else str(self.output),
                              no_layout_output=bool(self.no_layout_output),
                              output_sha256='' if self.no_layout_output else sha256(staged,self.stop),
                              packages=len(results),passed_packages=len(results)-failed,
                              failed_packages=failed,skip_packages=ledger.get('skipped_packages',0),
                              unmeasured_original_packages=unmeasured_added_count,
                              injected_common_layers=injected_common_layers,
                              angle_convention=settings.get('input_angle_direction','ccw'),tolerance_um=.01,
                              search_step_um=.05,search_step_deg=.05,fail_policy='omit_package_copper_and_mark_FAIL',
                              checks='nominal-owner actual via enclosure and RDL package clearance; not full manufacturing DRC')
                (report_dir/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
                if self.stop.is_set():raise InterruptedError('已停止；原输出未替换')
                if not self.no_layout_output:
                    if self.output.exists():
                        history=cache/'History';history.mkdir(exist_ok=True)
                        shutil.copy2(self.output,history/(self.output.stem+'_'+run_id[:10]+'.oas'))
                    # The temp file must share the destination volume for atomic replacement.
                    from die_shift_studio.worker_health import resilient_replace
                    fd,name=tempfile.mkstemp(prefix='.layer-',suffix='.oas',dir=self.output.parent);os.close(fd)
                    try:
                        shutil.copyfile(staged,name);resilient_replace(name,self.output)
                    finally:
                        try:Path(name).unlink(missing_ok=True)
                        except OSError:pass
                with ledger.db:
                    ledger.db.execute("update packages set state=case when state='computed' then 'committed' else 'committed_with_issues' end")
                self.progress(dict(phase=True,stage_index=5,stage_total=6,stage_fraction=0.5,
                                   completed=len(results),total=len(jobs),
                                   text='[5/6] 原子替换与报告发布 · 正在输出良率报表与芯片失效检查 Map'))
                # Archive any stale legacy *_ERROR.xlsx from older versions; V168+ no longer emits *_ERROR.xlsx.
                try:
                    from .excel import error_excel_path
                    prev_excel = error_excel_path(self.output)
                    if prev_excel.is_file():
                        history = cache / 'History'; history.mkdir(exist_ok=True)
                        try:
                            shutil.move(str(prev_excel), str(history / (self.output.stem + '_ERROR_' + run_id[:10] + '.xlsx')))
                        except OSError:
                            pass
                except Exception:
                    pass
                panel_reports = None
                try:
                    from .panel_reports import export_panel_reports
                    panel_reports = export_panel_reports(
                        ledger, self.output, project_path=self.project,
                        archive_dir=cache / 'History', stop=self.stop,
                        log=lambda msg, level='INFO': self.progress(msg),
                    )
                except Exception as exc:
                    if self.no_layout_output:
                        raise
                    self.progress(f'自动导出良率报表/芯片失效检查 Map 失败（最终 OAS 已成功保存）：{exc}')
                map_image_path = ''
                oas_saved_suffix = '' if self.no_layout_output else '（最终 OAS 已成功保存）'
                if self.save_final_map:
                    try:
                        from .map_snapshot import export_final_map_image
                        written_map = export_final_map_image(
                            ledger,
                            self.output,
                            theory_coords_path=str(self.theory_coords or ''),
                            stop=self.stop,
                            log=lambda msg, level='INFO': self.progress(msg),
                        )
                        map_image_path = str(written_map) if written_map is not None else ''
                    except InterruptedError:
                        self.progress(f'收到停止信号，已跳过最终状态 Map 截图保存{oas_saved_suffix}')
                    except Exception as exc:
                        self.progress(f'自动保存最终状态 Map 截图失败{oas_saved_suffix}：{exc}')
                else:
                    from .map_snapshot import archive_stale_final_map_image
                    archive_stale_final_map_image(
                        self.output, cache / 'History', stop=self.stop,
                        log=lambda msg, level='INFO': self.progress(msg),
                    )
                ledger.set('failed_packages',failed);ledger.set('state','completed')
                ledger.set('publish',dict(path='' if self.no_layout_output else str(self.output),
                                          no_layout_output=bool(self.no_layout_output),
                                          sha256=manifest['output_sha256'],reports=str(report_dir),
                                          unmeasured_original_packages=unmeasured_added_count,
                                          injected_common_layers=injected_common_layers,
                                          mark_cell=str(mark_stats.get('cell_name') or ''),
                                          mark_count=int(mark_stats.get('mark_count', 0) or 0),
                                          mark_sub_cells=int(mark_stats.get('sub_cell_count', 0) or 0),
                                          mark_layer_key=str(mark_stats.get('layer_key') or ''),
                                          mark_layer_name=str(mark_stats.get('layer_name') or ''),
                                          error_excel='',
                                          error_excel_rows=0,
                                          yield_excel=panel_reports['yield_excel'] if panel_reports is not None else '',
                                          txt_maps=panel_reports['txt_maps'] if panel_reports is not None else [],
                                          map_image=map_image_path))
                ledger.set('display_progress',[len(results),failed])
                self.progress(dict(current=len(results),total=len(results),package_count=True,published=True,failed_packages=failed))
                done_head = ('仅统计模式完成（未输出正式 OAS 图纸）' if self.no_layout_output else f'已保存：{self.output}')
                self.progress(f'{done_head}；PASS {len(results)-failed} / FAIL {failed}；补偿明细：{report_dir}'
                              + (f'；良率报表：{panel_reports["yield_excel"]}（Map {len(panel_reports["txt_maps"])} 份）' if panel_reports is not None else '')
                              + (f'；最终Map截图：{map_image_path}' if map_image_path else ''))
                return dict(state='completed',output='' if self.no_layout_output else str(self.output),
                            no_layout_output=bool(self.no_layout_output),
                            reports=str(report_dir),packages=len(results),
                            failed_packages=failed,passed_packages=len(results)-failed,
                            unmeasured_original_packages=unmeasured_added_count,
                            injected_common_layers=injected_common_layers,
                            mark_cell=str(mark_stats.get('cell_name') or ''),
                            mark_count=int(mark_stats.get('mark_count', 0) or 0),
                            mark_sub_cells=int(mark_stats.get('sub_cell_count', 0) or 0),
                            mark_layer_key=str(mark_stats.get('layer_key') or ''),
                            mark_layer_name=str(mark_stats.get('layer_name') or ''),
                            error_excel='',
                            yield_excel=panel_reports['yield_excel'] if panel_reports is not None else '',
                            txt_maps=panel_reports['txt_maps'] if panel_reports is not None else [],
                            map_image=map_image_path)
