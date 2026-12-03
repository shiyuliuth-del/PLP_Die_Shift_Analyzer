"""Writable installation directories and startup diagnostics."""
from pathlib import Path
import json,os,sys,traceback
from .jobs import installation_root

_fault_stream=None

def hide_owned_console():
    """Hide only a private Python launcher console, never the caller's terminal."""
    if sys.platform!='win32':return
    import ctypes
    kernel=ctypes.windll.kernel32
    members=(ctypes.c_uint32*2)()
    if kernel.GetConsoleProcessList(members,len(members))==1 and members[0]==os.getpid():
        kernel.GetConsoleWindow.restype=ctypes.c_void_p
        window=kernel.GetConsoleWindow()
        if window:ctypes.windll.user32.ShowWindow(ctypes.c_void_p(window),0)


def prepare_runtime():
    # Both pythonw and the windowed EXE can start without console streams.
    for name in ('stdout','stderr'):
        if getattr(sys,name,None) is None:setattr(sys,name,open(os.devnull,'w',encoding='utf-8'))
    root=installation_root()
    for name in ('Jobs','logs'):
        (root/name).mkdir(parents=True,exist_ok=True)
    global _fault_stream
    if sys.platform=='win32' and _fault_stream is None:
        # A windowed binary has no stderr. Keep native faults diagnosable even
        # if the vendor DLL exits before Python can write startup-error.log.
        import faulthandler
        _fault_stream=(root/'logs'/'native-fault.log').open('a',encoding='utf8')
        faulthandler.enable(_fault_stream,all_threads=True)

def _reconstruction_spawn_smoke():
    """One synthetic layout, identical source and spawned DRC results."""
    import numpy as np
    from shapely.geometry import Point,box
    from .core import GDSData,Parameters,build_case
    from .contact import ContactModel
    from .reconstruction import Reconstructor
    from .reconstruction_sampling import PoseCheck
    from .reconstruction_workers import pose_lanes
    from .settings import ViewSettings
    roles=dict(zip(('127/0','128/0','3/0','4/0','5/0','6/0'),
                   ('封装边框','芯片边框','运动RDL','运动过孔','固定RDL','固定过孔')))
    shapes=[box(-100,-100,230,100),box(-45,-45,45,45),box(-12,-12,12,12),
            Point(0,0).buffer(6),box(-12,-12,172,12),Point(160,0).buffer(6)]
    data=GDSData('spawn-smoke.gds','spawn-smoke','SMOKE',['SMOKE'],.001,
                 {key:[np.asarray(g.exterior.coords)] for key,g in zip(roles,shapes)},roles)
    case=build_case(data,roles,layer_order=list(reversed(roles)))
    p=Parameters(line_width_um=26.,annulus_um=3.,moving_annulus_um=3.)
    model=ContactModel(data,case,roles,case['connections'],parameters=p)
    solver=Reconstructor(model,p,ViewSettings(drc_checks=('width','space','enclosure')))
    try:
        solver._plans_for_all_poses(None)
        states=np.array([[[0.,0.,0.]],[[2.,1.,0.]],[[4.,-2.,.001]],[[-2.,.1,-.001]]])
        checker=PoseCheck(solver)
        expected=[checker.evaluate(i,pose) for i,pose in enumerate(states)]
        assert any(row[1] for row in expected),expected
        with pose_lanes(solver,2) as lanes:
            first=sorted(lanes.run(enumerate(states[:2])))
            second=sorted(lanes.run(enumerate(states[2:],2)))
        assert first+second==expected
    finally:solver.close()


def smoke(output):
    from .gui import MainWindow,W,QtCore
    from .core import read_gds,evaluate,Parameters
    from .recognition import automatic_parameters
    from .fast_preview import GeometryCache,PreviewEngine
    from .stack import Connections
    from .preview import default_motion
    import numpy as np
    root=installation_root();app=W.QApplication.instance() or W.QApplication([]);window=MainWindow();window.show()
    record=dict(status='FAIL',frozen=bool(getattr(sys,'frozen',False)),platform=sys.platform)
    fixtures=Path(os.environ.get('DIE_SHIFT_SMOKE_EXAMPLES',root/'examples'))
    try:
        if not fixtures.is_dir():
            from .native_backend import backend
            from .geometry_rules import width_ok
            from shapely.geometry import box
            window.canvas.draw();app.processEvents()
            assert not window.windowIcon().isNull() and width_ok(box(0,0,50,50),10,.001)
            record.update(status='PASS',jobs=str(window.jobs_dir),standalone=True,native_drc=backend().info)
        else:
            path=fixtures/'示例C_多芯片晶圆接口.gds';data=read_gds(path);project=json.loads(path.with_suffix('.json').read_text(encoding='utf-8'));order=project['layer_order'];roles=project['roles'];window.set_data(data,project)
            p=Parameters.from_dict(dict(interdie='present',**automatic_parameters(data,roles)[0]))
            result=evaluate(data,roles,p,layer_order=order);window.display_result(result)
            import time
            deadline=time.monotonic()+60
            while window._tasks and time.monotonic()<deadline:app.processEvents();time.sleep(.005)
            if window._tasks:raise RuntimeError('Initial current-pose DRC did not complete')
            window.tabs.setCurrentWidget(window.analysis_page);window.render_analysis_result(result);app.processEvents();window.tabs.setCurrentIndex(0);window.canvas.draw()
            cache=GeometryCache(data);con=Connections(data,roles,order);motions={k:default_motion(v) for k,v in roles.items()}
            engine=PreviewEngine(cache,window.case,roles,motions,p,result,con)
            frame=engine.frame(np.zeros((2,3)))
            from .space_map import space_maps
            from .probability_overlay import probability_maps
            window.engine=engine;window.geometry_cache=cache;window.current_frame=frame
            window.space_data=space_maps(engine.contact,p);window.loading=True;window.space_toggle.setChecked(True)
            window.probability_data=probability_maps(cache,engine.bound,roles,p,masks=engine.contact.interface_masks)
            window.probability_toggle.setChecked(True);window.loading=False;window.plot_layout(preserve=True);app.processEvents();window.canvas.draw()
            assert len(window.space_artists)==2 and len(frame['contact']['regions'])==64
            masses=[q['probability'] for q in window.probability_data['maps']]
            from .statistics import statistical_state
            np.testing.assert_allclose(window.probability_data['sample_standard_deviations'],np.sqrt(np.diag(statistical_state(p,2)[1])),rtol=.04,atol=1e-12,err_msg='Sobol runtime resource or normal sample distribution is invalid')
            assert masses and all(np.isfinite(a).all() and a.min()>=0 and a.max()<=1 and np.count_nonzero(a)>10 for a in masses),'Sobol probability grid is invalid or degenerate'
            assert all(abs(q['integrated_area_um2']/q['via_area_um2']-1)<.04 for q in window.probability_data['maps'])
            from .settings import ViewSettings
            from .contact import ContactModel
            external=read_gds(fixtures/'示例D_芯片外扇出.gds')
            from .core import build_case
            external_project=json.loads((fixtures/'示例D_芯片外扇出.json').read_text(encoding='utf-8'))
            external_case=build_case(external,external_project['roles'],layer_order=external_project['layer_order']);model=ContactModel(external,external_case,external_project['roles'],external_case['connections'])
            deterministic=probability_maps(model.cache,model.bound,model.roles,p,masks=model.interface_masks,settings=ViewSettings(probability_method='quadrature'))
            assert len(deterministic['maps'])==2 and deterministic['samples']==0
            assert model.current([[65,0,0],[0,0,0]],p)['intrusions']
            from .geometry_rules import width_ok
            from shapely.geometry import box
            from .native_backend import backend
            assert width_ok(box(-25,-25,25,25),20,.001) and not width_ok(box(-5,-25,5,25),20,.001)
            trace_path=fixtures/'示例G_小偏移与三段追溯.gds'
            trace_project=json.loads(trace_path.with_suffix('.json').read_text(encoding='utf-8'))
            td=read_gds(trace_path);tc=build_case(td,trace_project['roles'],layer_order=trace_project['layer_order']);tp=Parameters.from_dict(trace_project['parameters'])
            te=PreviewEngine(GeometryCache(td),tc,trace_project['roles'],{},tp,{},tc['connections'])
            te.configure_reconstruction(True,ViewSettings())
            pose=np.array([[1.,1,0],[0,35,0]]);tf=te.frame(pose)
            assert tf['reconstruction']['complete'] and tf['reconstruction']['pieces']
            assert all(q['geometry'].is_valid for rows in tf['reconstruction']['replacements'].values() for q in rows)
            te.configure_reconstruction(False,ViewSettings());te.frame(pose);te.configure_reconstruction(True,ViewSettings())
            assert te.frame(pose)['reconstruction']['complete']
            record.update(reconstruction_routes=len(tf['reconstruction']['pieces']),configuration_retry=True)
            te.close()
            record.update(native_drc=backend().info,status='PASS',version=result['version'],jobs=str(window.jobs_dir),analysis_checked=True,regions=len(frame['contact']['regions']),space_maps=len(window.space_artists),probability_maps=len(masses),sample_standard_deviations=window.probability_data['sample_standard_deviations'],min_occupied_probability_cells=min(int(np.count_nonzero(a)) for a in masses))
        if getattr(sys,'frozen',False):
            _reconstruction_spawn_smoke()
            record['reconstruction_spawn_checked']=True
    except Exception:record.update(status='FAIL',error=traceback.format_exc())
    finally:
        import time
        window.close();deadline=time.monotonic()+30
        while window._tasks and time.monotonic()<deadline:app.processEvents();time.sleep(.005)
        if window._tasks:record.update(status='FAIL',shutdown_error='Background workers did not stop within 30 seconds')
        app.processEvents()
        if not window._tasks:
            QtCore.QCoreApplication.sendPostedEvents(None,getattr(QtCore.QEvent,'Type',QtCore.QEvent).DeferredDelete)
        if record['status']=='PASS':
            try:
                from .dxf_export import Snapshot,write
                from shapely.geometry import box
                import tempfile
                with tempfile.TemporaryDirectory(prefix='dsa-dxf-smoke-') as folder:
                    exported=write(Snapshot({'5/0':(box(0,0,30,20).difference(box(5,5,10,10)).wkb,)},'SMOKE',None,0),Path(folder)/'straight.dxf')
                    record['dxf_export']=dict(polygons=exported['polygons'],sha256=exported['sha256'],units='um',arc_restore=False)
            except Exception:record.update(status='FAIL',dxf_error=traceback.format_exc())
        Path(output).write_text(json.dumps(record,ensure_ascii=False,indent=2),encoding='utf-8')
    return 0 if record['status']=='PASS' else 1
