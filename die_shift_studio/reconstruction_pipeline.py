"""One numbered reconstruction flow for current copper and the two catalogues."""
from dataclasses import asdict

STAGES = ('当前姿态与名义路线', '准备离散组合几何', '极端姿态联合核验', '连续良率与结果汇总')


def stage_progress(progress, number, stages=STAGES):
    """Keep progress ordered within a phase even when a subtask restarts at 0."""
    current = 0
    label = f'阶段{number}/{len(stages)} {stages[number-1]}'
    def report(percent, detail=''):
        nonlocal current
        current = max(current, min(100, percent))
        overall = round(100 * (number - 1 + current / 100) / len(stages))
        if progress is not None:
            progress(overall, f'{label} · {detail}' if detail else label)
    return report


def analyse(engine,p,cfg,cache,level,progress,*,threshold=0.,publish=None):
    from .drc_waivers import needs_events
    from .evaluation_scope import focused_catalog
    from .reconstruction_events import scan
    from .reconstruction_joint import prepare,scan as joint_scan
    from .reconstruction_sampling import attach_probabilities,measure
    from .reconstruction_workers import PipelineLanes
    from .session_cache import logical_fingerprint
    from .statistics import ExtremeCatalog

    model=engine.model;data=model.data
    config=(data.geometry_id,data.top_name,model.roles,model.connections.order,asdict(p),
            cfg.reconstruction_key(),cfg.drc_key())
    classify_events=threshold>0.
    event_key=('reconstruction-extreme-events-v117',logical_fingerprint(
        (*config,classify_events,needs_events(cfg),cfg.reconstruction_auto_waive_drc,cfg.drc_waived_refs,cfg.drc_retained_refs)))
    physical_key=('reconstruction-physical-v117',logical_fingerprint(
        (*config,cfg.reconstruction_grid_nodes,cfg.random_seed,cfg.drc_waived_refs,cfg.drc_retained_refs,level)))

    preparation = stage_progress(progress,2)
    verification = stage_progress(progress,3)
    yield_progress = stage_progress(progress,4)
    lanes=PipelineLanes(engine)
    def discrete():
        preparation(0)
        if cfg.evaluation_scope=='all':
            def report(n,message):
                if n<=40:preparation(n*2.5,message)
                else:verification((n-40)/.6,message)
            return scan(engine,ExtremeCatalog(model.case,p),report,source_cache=cache,pipeline=lanes,
                        classify_events=classify_events)
        grid,indices=focused_catalog(model,p,scope=cfg.evaluation_scope)
        bundles=prepare(engine,grid,preparation,indices=indices) if len(indices)>1 else None
        preparation(100,'组合几何已就绪')
        verification(0)
        return joint_scan(engine,grid,bundles,indices=indices,progress=verification,pipeline=lanes,
                          classify_events=classify_events)
    def continuous():
        return measure(engine,p,cfg,yield_progress,evidence=evidence,target_level=level,pipeline=lanes)

    try:
        if cache is not None and event_key in cache:
            preparation(100,'复用已完成的离散几何')
            verification(100,'复用已完成的极端核验')
        evidence=discrete() if cache is None else cache.get_or_compute(event_key,discrete)
        verification(100,'极端核验已就绪')
        evidence=dict(evidence,configuration=cfg.reconstruction_key())
        evidence.pop('drc_event_probability',None)
        if publish is not None:publish({'evidence':evidence})
        yield_progress(0,'按输入分布准备抽样')
        if cache is not None and physical_key in cache:yield_progress(0,'读取已核验的良率缓存')
        bank=continuous() if cache is None else cache.get_or_compute(physical_key,continuous)
        result={'yield':bank,'evidence':attach_probabilities(evidence,bank,threshold)}
        yield_progress(100,'结果已汇总')
        return result
    finally:lanes.close()
