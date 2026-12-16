"""Native KLayout API, or a persistent installed-desktop batch process. Offline."""
import atexit,importlib,json,logging,math,os,secrets,shutil,socket,struct,subprocess,sys,tempfile,threading,hashlib,time
from collections import OrderedDict
from pathlib import Path
from functools import lru_cache
import numpy as np
import shapely
from shapely.geometry import Polygon
from . import native_ops
from .session_cache import EphemeralCache

_log=logging.getLogger(__name__)
_packed_cache=EphemeralCache(budget=24*1024**2,max_entries=2048)
_ws_bounds_lock=threading.Lock()
_ws_bounds_cache=OrderedDict()
_WS_BOUNDS_LIMIT=4096
_EXECUTABLES=('klayout_app.exe','klayout.exe','klayout')
_INSTALL_VARIABLES=('DIE_SHIFT_KLAYOUT','KLAYOUT_EXE','KLAYOUT_BIN','KLAYOUT_INSTALL_DIR',
                    'KLAYOUT_ROOT','KLAYOUT_PATH','KLAYOUT_HOME')


def _windows_install_environment(registry):
    # Explorer and a previously running GUI can retain an older PATH than
    # the one just saved through Windows' Environment Variables dialog.
    for hive,location in (
        (registry.HKEY_CURRENT_USER,r'Environment'),
        (registry.HKEY_LOCAL_MACHINE,r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment'),
    ):
        try:
            with registry.OpenKey(hive,location) as key:
                for name in (*_INSTALL_VARIABLES,'Path'):
                    try:value,kind=registry.QueryValueEx(key,name)
                    except OSError:continue
                    if kind in (registry.REG_SZ,registry.REG_EXPAND_SZ):yield value
        except OSError:continue

def executable_candidates(manual=None):
    """PATH, explicit installation variables, App Paths and usual install roots."""
    out=[];seen=set()
    def add(value):
        if not value:return
        p=Path(os.path.expandvars(str(value).strip().strip('"'))).expanduser()
        try:paths=[p/name for name in _EXECUTABLES] if p.is_dir() else [p]
        except OSError:return
        for candidate in paths:
            try:
                if not candidate.is_file():continue
                resolved=str(candidate.resolve())
            except OSError:continue
            key=os.path.normcase(resolved)
            if key not in seen:seen.add(key);out.append(resolved)
    def add_paths(value):
        if not value:return
        for part in os.path.expandvars(value).split(os.pathsep):
            if part.strip().strip('"'):add(part)
    if manual is not None:
        add(manual)
        return out
    for key in _INSTALL_VARIABLES:add_paths(os.environ.get(key))
    for name in _EXECUTABLES:add(shutil.which(name))
    if sys.platform=='win32':
        try:
            import winreg
            for value in _windows_install_environment(winreg):add_paths(value)
            for hive in (winreg.HKEY_CURRENT_USER,winreg.HKEY_LOCAL_MACHINE):
                for name in ('klayout_app.exe','klayout.exe'):
                    for flags in (winreg.KEY_READ,winreg.KEY_READ|winreg.KEY_WOW64_32KEY):
                        try:
                            with winreg.OpenKey(hive,r'Software\Microsoft\Windows\CurrentVersion\App Paths'+'\\'+name,0,flags) as key:add(winreg.QueryValue(key,None))
                        except OSError:pass
        except ImportError:pass
        for key in ('ProgramFiles','ProgramFiles(x86)','LOCALAPPDATA','APPDATA'):
            base=os.environ.get(key)
            if base:
                for folder in ('KLayout','Programs/KLayout'):add(Path(base)/folder)
        try:
            home = Path.home()
        except RuntimeError:
            home = None
        if home:
            add(home/'KLayout')
    return out

class DesktopBackend:
    def __init__(self,executable):
        self.lock=threading.RLock();self.sock=None;self.process=None;self.log_file=None
        self.executable=executable
        self._start()

    def _start(self):
        executable=self.executable
        # This process owns the directory. A TemporaryDirectory finalizer can
        # run before our atexit handler while Windows still has the log open.
        self.directory=Path(tempfile.mkdtemp(prefix='die-shift-klayout-'))
        self.log_path=self.directory/'batch.log'
        listener=None
        try:
            listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen(1);listener.settimeout(.25)
            token=secrets.token_hex(32);config=self.directory/'connection.json'
            config.write_text(json.dumps(dict(port=listener.getsockname()[1],token=token)),encoding='utf-8')
            macro=Path(getattr(sys,'_MEIPASS',Path(__file__).resolve().parent.parent))/'die_shift_studio/klayout_worker.py'
            # Keep macro and config arguments ASCII even if Windows installs
            # Python, the bundle or the user's TEMP directory in a Chinese path.
            shutil.copyfile(macro,self.directory/macro.name)
            shutil.copyfile(macro.with_name('native_ops.py'),self.directory/'native_ops.py')
            env=os.environ.copy()
            # A frozen Qt/Python installation must not override KLayout's runtime.
            for name in ('PYTHONHOME','PYTHONPATH','QT_PLUGIN_PATH','QT_QPA_PLATFORM_PLUGIN_PATH'):env.pop(name,None)
            if getattr(sys,'frozen',False) and 'LD_LIBRARY_PATH_ORIG' in env:env['LD_LIBRARY_PATH']=env['LD_LIBRARY_PATH_ORIG']
            self.log_file=self.log_path.open('wb')
            kwargs=dict(stdin=subprocess.DEVNULL,stdout=self.log_file,stderr=subprocess.STDOUT,env=env,cwd=self.directory)
            if sys.platform=='win32':kwargs['creationflags']=subprocess.CREATE_NO_WINDOW
            restore_dll=None
            if sys.platform=='win32' and getattr(sys,'frozen',False):
                import ctypes
                restore_dll=ctypes.windll.kernel32.SetDllDirectoryW
                restore_dll(None)
            try:self.process=subprocess.Popen([executable,'-b','-r',macro.name,'-rd','dsa_connection='+config.name],**kwargs)
            finally:
                if restore_dll is not None:restore_dll(str(sys._MEIPASS))
            deadline=time.monotonic()+30
            while self.sock is None:
                try:self.sock,_=listener.accept()
                except socket.timeout:
                    if self.process.poll() is not None:raise RuntimeError(f'KLayout 提前退出，退出码 {self.process.returncode}')
                    if time.monotonic()>=deadline:raise RuntimeError('等待 KLayout 批处理启动超时')
            self.sock.settimeout(120)
            hello=self._receive()
            if hello.pop('token',None)!=token:raise RuntimeError('KLayout IPC authentication failed')
            self.info=dict(hello,backend='installed desktop',executable=executable)
            _log.info('KLayout 离线桌面后端：%s',executable)
        except Exception as exc:
            try:details=self.log_path.read_text(encoding='utf-8',errors='replace')[-6000:]
            except OSError:details=''
            self.close();raise RuntimeError(f'KLayout 批处理启动失败：{executable}\n{details}\n{exc}') from exc
        finally:
            if listener is not None:listener.close()
    def _read(self,n):
        data=[]
        while n:
            value=self.sock.recv(n)
            if not value:raise EOFError('KLayout 批处理连接已断开')
            data.append(value);n-=len(value)
        return b''.join(data)
    def _receive(self):
        n=struct.unpack('!I',self._read(4))[0]
        if n>256*1024*1024:raise RuntimeError('KLayout response too large')
        return json.loads(self._read(n))
    def execute(self,request):
        temp_dxf=None
        if request.get('op')=='dxf_to_oas':
            opts=request.get('options') or {}
            if not opts.get('_deduped',False) and int(opts.get('polyline_mode',0) or 0) in (0,3,4):
                try:
                    from .drawing_input import deduplicate_dxf
                    fd,temp_name=tempfile.mkstemp(prefix='.dsa-dedup-',suffix='.dxf')
                    os.close(fd)
                    temp_dxf=temp_name
                    dedup_path,removed,recovered=deduplicate_dxf(
                        request['path'],temp_name,
                        unit=opts.get('unit',1.),
                        dbu=opts.get('dbu',.001),
                        polyline_mode=opts.get('polyline_mode',0),
                    )
                    if removed>0 or recovered:
                        request=dict(request,path=str(dedup_path),options=dict(opts,_deduped=True))
                    else:
                        os.unlink(temp_name);temp_dxf=None
                        request=dict(request,options=dict(opts,_deduped=True))
                except Exception:
                    if temp_dxf and os.path.exists(temp_dxf):
                        try:os.unlink(temp_dxf)
                        except OSError:pass
                    temp_dxf=None
        data=json.dumps(request,separators=(',',':')).encode('utf-8')
        payload=struct.pack('!I',len(data))+data
        try:
            with self.lock:
                for attempt in range(2):
                    if self.sock is None:self._start()
                    try:
                        self.sock.sendall(payload)
                        response=self._receive()
                        break
                    except (OSError,EOFError) as exc:
                        self.close()
                        if attempt:raise RuntimeError(f'KLayout 批处理重新连接后仍失败：{self.executable}') from exc
                        _log.warning('KLayout 批处理连接中断，重新启动：%s',self.executable)
                if not response['ok']:raise RuntimeError('KLayout 后端计算失败：\n'+response['error'])
                return response['result']
        finally:
            if temp_dxf and os.path.exists(temp_dxf):
                try:os.unlink(temp_dxf)
                except OSError:pass
    def close(self):
        with self.lock:
            if self.sock is not None:
                try:self.sock.close()
                except OSError:pass
                self.sock=None
            if self.process is not None:
                try:self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.process.kill();self.process.wait(timeout=3)
                self.process=None
            if self.log_file is not None:
                self.log_file.close();self.log_file=None
            for attempt in range(5):
                try:
                    shutil.rmtree(self.directory)
                    break
                except FileNotFoundError:break
                except PermissionError:
                    if attempt==4:
                        _log.warning('KLayout 临时目录暂时无法清理：%s',self.directory)
                        break
                    time.sleep(.05*(attempt+1))

class ModuleBackend:
    def __init__(self):
        self.kdb=importlib.import_module('klayout.db');self.lock=threading.RLock()
        self.info=dict(native_ops.execute(self.kdb,{'op':'info'}),backend='Python module')
    def execute(self,request):
        with self.lock:return native_ops.execute(self.kdb,request)
    def close(self):pass

def preference_path():
    from .license_core import local_directory
    return local_directory('DieShiftAnalyze')/'klayout.json'


def module_only():
    try:
        return json.loads(preference_path().read_text(encoding='utf8')).get('module_only') is True
    except (OSError,ValueError,AttributeError,TypeError):
        return False


def configured_path():
    try:
        value=json.loads(preference_path().read_text(encoding='utf8'))
        return value['path'] if isinstance(value.get('path'),str) else ''
    except (OSError,ValueError,AttributeError,TypeError):
        return ''


def select_module(enabled):
    """Select the engine before any desktop discovery, also in spawned workers."""
    from .jobs import atomic_save
    with _lock:
        target=preference_path()
        target.parent.mkdir(parents=True,exist_ok=True)
        atomic_save(target,dict(path=configured_path(),module_only=bool(enabled)))
        close()
        return backend().info


def apply_path(path):
    """Test the chosen executable before changing machine-wide settings."""
    from .jobs import atomic_save
    if module_only():return backend().info
    path=path.strip().strip('"')
    choices=executable_candidates(path) if path else []
    if path and not choices:raise ValueError('此位置找不到 KLayout 可执行文件')
    new=None
    if choices:
        for choice in choices:
            try:new=DesktopBackend(choice);break
            except RuntimeError as exc:error=exc
        if new is None:raise error
    global _backend
    with _lock:
        try:
            target=preference_path();target.parent.mkdir(parents=True,exist_ok=True)
            atomic_save(target,{'path':path})
        except Exception:
            if new is not None:new.close()
            raise
        close()
        _backend=new
    return backend().info


_backend=None;_lock=threading.RLock()
def backend():
    global _backend
    with _lock:
        if _backend is not None:return _backend
        if module_only():
            try:_backend=ModuleBackend()
            except (ImportError,OSError,RuntimeError) as exc:
                raise RuntimeError(f'内置 KLayout Python 包不可用：{exc}') from exc
            return _backend
        failures=[]
        manual=executable_candidates(configured_path())
        for path in manual:
            try:_backend=DesktopBackend(path);return _backend
            except RuntimeError as exc:failures.append(str(exc))
        if os.environ.get('DIE_SHIFT_NATIVE_BACKEND')!='desktop':
            try:_backend=ModuleBackend();return _backend
            except (ImportError,OSError,RuntimeError) as exc:failures.append(str(exc))
        for path in executable_candidates():
            try:_backend=DesktopBackend(path);return _backend
            except Exception as exc:failures.append(str(exc))
        raise RuntimeError('未能启动 KLayout 几何后端。请在“设置 → 通用 → KLayout 安装位置”填写可执行文件或所在目录。\n'+'\n'.join(failures))

def close():
    global _backend
    with _lock:
        old=_backend
        _backend=None
        if old is not None:
            if isinstance(old,ModuleBackend):
                with old.lock:native_ops.clear_regions()
            old.close()
        else:
            native_ops.clear_regions()
    compute.cache_clear();compute_width_space.cache_clear();subtract_areas.cache_clear();any_violation.cache_clear()
    _packed_cache.clear()
    with _ws_bounds_lock:_ws_bounds_cache.clear()
atexit.register(close)

def _encode(geometry,dbu):
    out=[];pending=list(shapely.get_parts(geometry));inv=1./dbu
    while pending:
        p=pending.pop()
        if p.geom_type in ('MultiPolygon','GeometryCollection'):pending.extend(shapely.get_parts(p));continue
        if p.geom_type!='Polygon':continue
        rings=[]
        for ring in (p.exterior,*p.interiors):
            xy=np.rint(shapely.get_coordinates(ring)[:-1]*inv).astype(np.int64)
            if len(xy)>3:
                xy=xy[np.any(xy!=np.roll(xy,1,axis=0),axis=1)]
                if len(xy)>3:
                    a=xy-np.roll(xy,1,axis=0);b=np.roll(xy,-1,axis=0)-xy
                    if np.max(abs(np.r_[a,b]),initial=0)<2e9:
                        keep=(a[:,0]*b[:,1]-a[:,1]*b[:,0]!=0)|(np.sum(a*b,axis=1)<0)
                        if keep.sum()>=3:xy=xy[keep]
            rings.append(xy.tolist())
        out.append(rings)
    return out

def packed(wkb,dbu,geometry=None):
    """Reuse the immutable DBU conversion and its native Region identity."""
    key=wkb,dbu
    hit=_packed_cache.get(key)
    if hit is not None:return hit
    value=_encode(shapely.from_wkb(wkb) if geometry is None else geometry,dbu)
    identity=float(dbu).hex()+':'+hashlib.sha256(wkb).hexdigest()
    if len(wkb)>256000:return value,identity
    result=value,identity
    # Each encoded coordinate consists of two Python integers and a list.
    # Include the WKB retained by the key and any small ring containers.
    _packed_cache.put(key,result,size=len(wkb)*9+512)
    return result

_EMPTY_POLY=Polygon()

def _decode_result(result,dbu):
    raw_polys=result['polygons']
    if not raw_polys:return _EMPTY_POLY,result['area']*dbu*dbu
    polygons=[]
    for rings in raw_polys:
        p=Polygon(np.asarray(rings[0])*dbu,[np.asarray(r)*dbu for r in rings[1:]])
        polygons.append(p if p.is_valid else shapely.make_valid(p))
    return (polygons[0] if len(polygons)==1 else shapely.union_all(polygons)),result['area']*dbu*dbu

@lru_cache(maxsize=4096)
def compute(op,wkb,dbu,distance=0.,other=None):
    a,akey=packed(wkb,dbu);request=dict(op=op,a=a,akey=akey)
    if op.removesuffix('_any') in ('width','space','notch','separation'):request['distance']=max(1,math.ceil(distance/dbu-1e-9))
    if op=='round':request['radius']=round(distance/dbu)
    if other is not None:request['b'],request['bkey']=packed(other,dbu)
    return _decode_result(backend().execute(request),dbu)

def _record_ws_bounds(wkb,dbu,w_min,s_min,w_chk,s_chk):
    key=(wkb,float(dbu))
    with _ws_bounds_lock:
        old=_ws_bounds_cache.get(key)
        if old is not None:
            ow,os_,owc,osc=old
            if ow is not None and (w_min is None or ow<w_min):w_min=ow
            if os_ is not None and (s_min is None or os_<s_min):s_min=os_
            w_chk=max(owc,w_chk);s_chk=max(osc,s_chk)
            _ws_bounds_cache.move_to_end(key)
        _ws_bounds_cache[key]=(w_min,s_min,w_chk,s_chk)
        while len(_ws_bounds_cache)>_WS_BOUNDS_LIMIT:
            _ws_bounds_cache.popitem(last=False)


def cached_ws_bounds(wkb,dbu):
    """Return (w_min_um, s_min_um, w_checked_dbu, s_checked_dbu) from recent DRC width_space checks."""
    key=(wkb,float(dbu))
    with _ws_bounds_lock:
        val=_ws_bounds_cache.get(key)
        if val is not None:_ws_bounds_cache.move_to_end(key)
        return val


def cached_kdb_region(wkb,dbu):
    """Reuse an already-merged in-process KLayout Region for `(wkb, dbu)` when present."""
    hit=_packed_cache.get((wkb,float(dbu)))
    if hit is None:return None
    akey=hit[1]
    b=_backend
    if not isinstance(b,ModuleBackend):return None
    with b.lock:
        entry=native_ops._REGIONS.get(akey)
        if entry is None:return None
        native_ops._REGIONS.move_to_end(akey)
        return entry[0].dup()


@lru_cache(maxsize=4096)
def compute_width_space(wkb,dbu,width,space):
    a,akey=packed(wkb,dbu)
    w_dist=max(1,math.ceil(width/dbu-1e-9)) if width>0 else 0
    s_dist=max(1,math.ceil(space/dbu-1e-9)) if space>0 else 0
    request=dict(op='width_space',a=a,akey=akey,
                 width_distance=w_dist,
                 space_distance=s_dist)
    raw=backend().execute(request)
    w_raw=raw.get('width');s_raw=raw.get('space')
    if w_raw is not None or s_raw is not None:
        w_min=None if (w_raw is None or w_raw.get('min_dbu') is None) else float(w_raw['min_dbu'])*dbu
        s_min=None if (s_raw is None or s_raw.get('min_dbu') is None) else float(s_raw['min_dbu'])*dbu
        w_chk=int(w_raw.get('checked_dbu',w_dist)) if w_raw is not None else 0
        s_chk=int(s_raw.get('checked_dbu',s_dist)) if s_raw is not None else 0
        _record_ws_bounds(wkb,dbu,w_min,s_min,w_chk,s_chk)
    return (
        _decode_result(w_raw,dbu)[0] if w_raw is not None else shapely.Polygon(),
        _decode_result(s_raw,dbu)[0] if s_raw is not None else shapely.Polygon(),
    )

def geometry(op,poly,dbu,distance=0.,other=None):
    wkb=poly.wkb;f_dbu=float(dbu)
    packed(wkb,f_dbu,poly)
    owkb=None
    if other is not None:
        owkb=other.wkb
        packed(owkb,f_dbu,other)
    return compute(op,wkb,f_dbu,float(distance),owkb)[0]


@lru_cache(maxsize=2048)
def subtract_areas(pads,copper,dbu):
    """Exact KLayout pad differences, with one copy of the copper per call."""
    other,key=packed(copper,dbu)
    request=dict(op='subtract_areas',pads=[packed(blob,dbu) for blob in pads],b=other,bkey=key)
    return tuple(area*dbu*dbu for area in backend().execute(request))

@lru_cache(maxsize=4096)
def any_violation(op,wkb,dbu,distance,other=None):
    # Native early-exit preserves the exact edge-pair predicates while avoiding
    # marker polygon construction/union/serialization for probability decisions.
    return compute(op+'_any',wkb,float(dbu),float(distance),other)[1]>0
