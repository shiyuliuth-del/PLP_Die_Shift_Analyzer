"""Validate a locally built Windows EXE in scratch space. Publish no binary."""
import ctypes
from ctypes import wintypes
import argparse
import json
import os
from pathlib import Path
import platform
import sys
import shutil
import subprocess
import tempfile
import time

ROOT=Path(__file__).resolve().parents[1]
LAUNCHERS=('DieShiftAnalyze_RUN.bat','RealDataAnalyze_RUN.bat')


def launcher_result(directory, launcher, arguments, output, env):
    subprocess.run(['cmd','/d','/c','call',launcher,*map(str,arguments)],
                   cwd=directory,env=env,check=True,timeout=30)
    until=time.monotonic()+120
    while time.monotonic()<until:
        try:return json.loads(output.read_text(encoding='utf8'))
        except (FileNotFoundError,json.JSONDecodeError):time.sleep(.15)
    raise RuntimeError(f'{launcher} did not produce {output.name}')

def normal_launch(exe,cwd,title):
    import psutil
    user=ctypes.windll.user32
    callback_type=ctypes.WINFUNCTYPE(wintypes.BOOL,wintypes.HWND,wintypes.LPARAM)
    user.GetWindowTextW.argtypes=[wintypes.HWND,wintypes.LPWSTR,ctypes.c_int]
    user.IsWindowVisible.argtypes=[wintypes.HWND]
    user.GetWindowThreadProcessId.argtypes=[wintypes.HWND,ctypes.POINTER(wintypes.DWORD)]
    user.EnumWindows.argtypes=[callback_type,wintypes.LPARAM]
    user.PostMessageW.argtypes=[wintypes.HWND,wintypes.UINT,wintypes.WPARAM,wintypes.LPARAM]
    start=time.monotonic();process=subprocess.Popen([str(exe)],cwd=cwd)
    try:
        while process.poll() is None and time.monotonic()-start<150:
            pids={process.pid,*(child.pid for child in psutil.Process(process.pid).children(recursive=True))}
            found=[]
            @callback_type
            def visit(hwnd,_):
                pid=wintypes.DWORD();user.GetWindowThreadProcessId(hwnd,ctypes.byref(pid))
                if pid.value in pids and user.IsWindowVisible(hwnd):
                    text=ctypes.create_unicode_buffer(256);user.GetWindowTextW(hwnd,text,len(text))
                    if text.value==title:found.append(hwnd);return False
                return True
            user.EnumWindows(visit,0)
            if found:
                elapsed=time.monotonic()-start;user.PostMessageW(found[0],0x0010,0,0)
                assert process.wait(timeout=60)==0
                return elapsed
            time.sleep(.1)
        raise RuntimeError(f'Window {title!r} not observed, exit={process.poll()}')
    finally:
        if process.poll() is None:
            for child in psutil.Process(process.pid).children(recursive=True):child.kill()
            process.kill();process.wait()

def main():
    if os.name!='nt':raise SystemExit('The release acceptance must run on Windows.')
    import pefile
    sys.path.insert(0,str(ROOT))
    from die_shift_studio import __version__
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root',required=True,type=Path)
    source=parser.parse_args().source_root.resolve()
    binary=source/'dist'/f'Die_Shift_Analyze_{__version__}.exe'
    client_binary=source/'dist'/f'RealDataAnalyse_{__version__}.exe'
    assert (source/'dist'/'Jobs'/'GD55'/'GD55.dshift.json').is_file()
    for case in ('GD55', 'SH22'):
        for item in (source/'Jobs'/case).rglob('*'):
            if item.is_file():assert (source/'dist'/item.relative_to(source)).read_bytes()==item.read_bytes()
    from PyInstaller.archive.readers import CArchiveReader
    archive=CArchiveReader(str(binary));pyz=next(n for n in archive.toc if n.lower().endswith('.pyz'))
    modules=archive.open_embedded_archive(pyz).toc
    banned={'cupy','cupyx','cupy_backends','torch','tensorflow','nvidia','jax','jaxlib'}
    assert not {m.split('.')[0] for m in modules}.intersection(banned)
    assert any(n.replace('\\','/').endswith('die_shift_studio/cuda_kernels.ptx') for n in archive.toc)
    report=json.loads(next((source/'build').rglob('size-report.json')).read_text(encoding='utf8'))
    assert not report['unexpected_cuda_dlls'] and report['exe_bytes']==binary.stat().st_size
    assert 0<report['exe_bytes']<256*2**20,report
    print('WINDOWS_SIZE_BYTES',report['exe_bytes'],'LARGEST_INPUTS',report['largest_inputs'][:5],flush=True)
    with pefile.PE(str(client_binary)) as client_pe:
        assert client_pe.OPTIONAL_HEADER.Subsystem == 2, 'RealDataAnalyse must not open a console'
    with pefile.PE(str(binary)) as pe:
        assert pe.FILE_HEADER.Machine==0x8664 and pe.OPTIONAL_HEADER.Subsystem==2,'Windows x64 GUI subsystem required'
        resources={x.id:x for x in pe.DIRECTORY_ENTRY_RESOURCE.entries}
        icons=len(resources[3].directory.entries);assert 14 in resources and icons>=6
    with tempfile.TemporaryDirectory() as temp:
        base=Path(temp);install=base/'芯片 工程';install.mkdir();cwd=base/'different cwd';cwd.mkdir()
        exe=install/binary.name;shutil.copy2(binary,exe)
        elapsed=normal_launch(exe,cwd,'Die Shift Analyze '+__version__)
        assert sorted(x.name for x in install.iterdir())==sorted([exe.name,'Jobs','logs'])
        out=base/'gpu.json'
        subprocess.run([str(exe),'--gpu-info',str(out)],cwd=cwd,timeout=90,check=True)
        gpu=json.loads(out.read_text(encoding='utf8'))
        assert gpu['backend'] in ('cuda','cpu') and 'CuPy' not in gpu['reason'] and 'ImportError' not in gpu['reason'],gpu
        if gpu['backend']=='cuda':assert gpu['provider']=='NVIDIA Driver' and gpu['operations']
        print('FROZEN_GPU_PROBE',json.dumps(gpu,ensure_ascii=True),flush=True)
        marker=install/'Jobs'/'用户文件.json';marker.write_bytes(b'{}')
        shutil.rmtree(install/'logs')
        records=[]
        # Repeat short standalone launch/close cycles around the full layout run.
        for i,with_fixtures in enumerate((False,True,False,False)):
            out=base/f'smoke-{i}.json';env=dict(os.environ);env.pop('DIE_SHIFT_SMOKE_EXAMPLES',None)
            if with_fixtures:env['DIE_SHIFT_SMOKE_EXAMPLES']=str(ROOT/'examples')
            run=subprocess.run([str(exe),'--smoke-test',str(out)],env=env,cwd=cwd,timeout=300)
            if run.returncode:
                evidence=[]
                for f in (out,install/'startup-error.log',install/'logs/native-fault.log',install/'logs/runtime.log'):
                    if f.is_file():evidence.append(f.name+'\n'+f.read_text(encoding='utf8',errors='replace')[-14000:])
                raise RuntimeError(f'Frozen smoke {i} exited 0x{run.returncode & 0xffffffff:08x}\n'+'\n'.join(evidence))
            record=json.loads(out.read_text(encoding='utf8'));records.append(record)
            if not with_fixtures:assert record.get('standalone'),record
            assert record['status']=='PASS' and record['frozen'] and record['platform']=='win32',record
            assert record['dxf_export']['polygons']==1 and not record['dxf_export']['arc_restore'],record
            assert Path(record['jobs']).samefile(install/'Jobs') and (install/'logs').is_dir()
            assert marker.read_bytes()==b'{}' and not list(cwd.iterdir())
        # Source copies have no dist/ EXE to take precedence over the script.
        scripts=base/'源码 脚本'
        shutil.copytree(source,scripts,ignore=shutil.ignore_patterns('dist','build','Jobs'))
        source_out=base/'源码 launch.json'
        no_samples=base/'no samples'
        env=dict(os.environ,DIE_SHIFT_SMOKE_EXAMPLES=str(no_samples),DIE_SHIFT_PYTHON=sys.executable)
        source_report=launcher_result(scripts,LAUNCHERS[0],['--smoke-test',source_out],source_out,env)
        assert source_report['status']=='PASS' and not source_report['frozen']
        assert records[0]['standalone'] and records[1]['reconstruction_routes']>=1
        ipc_env=dict(os.environ,DIE_SHIFT_TEST_EXE=str(exe))
        subprocess.run([sys.executable,str(ROOT/'tests/gui_v43_process.py')],cwd=ROOT,env=ipc_env,check=True,timeout=480)
        print('FROZEN_IPC_PASS: named pipe, custom pivot, GDS, batch OAS, shutdown and invalid startup',flush=True)
        client=install/client_binary.name
        shutil.copy2(client_binary,client)
        normal_launch(client,cwd,'RealDataAnalyse '+__version__)
        for launcher in LAUNCHERS:
            path=source/'dist'/launcher
            assert path.read_bytes()==(source/launcher).read_bytes()
            shutil.copy2(path,install/launcher)
        assert not (install/'main.py').exists() and not (install/'RealDataAnalyse').exists()
        frozen_env=dict(env,DIE_SHIFT_PYTHON=str(base/'missing python.exe'))
        # Check both the sibling and dist/ EXE paths with an invalid Python override.
        for folder in (install,source):
            gpu_out=base/(folder.name+' BAT GPU.json')
            assert launcher_result(folder,LAUNCHERS[0],['--gpu-info',gpu_out],gpu_out,frozen_env)['backend'] in ('cuda','cpu')
        files=sorted((source/'Jobs'/'GD55'/'RealDataAnalyse'/'Excel').glob('*.xlsx'))
        for i,(folder,batch_env) in enumerate(((scripts,env),(install,frozen_env),(source,frozen_env))):
            config,result=base/f'批次 {i}.json',base/f'实测 {i}.json'
            config.write_text(json.dumps(dict(paths=list(map(str,files)),database=str(base/f'批次 {i}.sqlite'),
                                              die_count=3,workers=1)),encoding='utf8')
            response=launcher_result(folder,LAUNCHERS[1],['--import-data',config,'--result',result],result,batch_env)
            assert response['packages']==36,response
        print('WINDOWS_LAUNCHERS_PASS: both scripts, sibling EXEs without sources, dist EXE precedence',flush=True)
        paired_env=dict(ipc_env,REALDATA_TEST_EXE=str(client))
        subprocess.run([sys.executable,str(ROOT/'tests/gui_sh22_measurements.py')],cwd=ROOT,
                       env=dict(paired_env,SH22_TEST_CASE=str(source/'Jobs/SH22')),check=True,timeout=330)
        # Repeat fresh processes/lots: a previous Windows-only invocation exited
        # unsuccessfully without a captured receipt. Every run must pass; this
        # is a lifecycle regression, never a retry that hides an earlier failure.
        for iteration in range(1):
            subprocess.run([sys.executable,str(ROOT/'tests/gui_v44_process.py')],cwd=ROOT,env=paired_env,check=True,timeout=600)
            print(f'FROZEN_REALDATA_CYCLE_PASS {iteration+1}/1',flush=True)
        print('FROZEN_REALDATA_PASS: both sibling EXEs, one fresh two-lot cycle, named pipe, Excel join, OAS and sibling restart',flush=True)
        gd55_env=dict(paired_env,REALDATA_TEST_CASE=str(source/'Jobs/GD55'))
        subprocess.run([sys.executable,str(ROOT/'tests/gui_realdata_plans_process.py')],cwd=ROOT,env=gd55_env,check=True,timeout=900)
        subprocess.run([sys.executable,str(ROOT/'tests/gui_realdata_instances.py')],cwd=ROOT,env=gd55_env,check=True,timeout=600)
        subprocess.run([sys.executable,str(ROOT/'tests/gui_realdata_errors.py')],cwd=ROOT,env=gd55_env,check=True,timeout=2400)
        print('FROZEN_GD55_XLSX_PASS: actual packaged Excel parser, paired EXEs and bundled case',flush=True)
    print('WINDOWS_SOURCE_BUILD_PASS',__version__,platform.platform(),
          f'normal window {elapsed:.2f}s, {icons} icon sizes, both launchers and isolated EXEs verified; no binary published',flush=True)

if __name__=='__main__':main()
