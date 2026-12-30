"""Match local preview instances by exact project, never retarget another window."""
import hashlib
import json
import os
from pathlib import Path
import re
import time

from .storage import Lease, is_lock_held
from .transport import (
    BACKEND_DIE_SHIFT, BackendMismatch, RemoteError, Transport, backend_display_name, default_endpoint,
    match_backend_name, normalize_backend, update_linked_backend,
)

_CLEANABLE_ENDPOINT_RE = re.compile(
    r'^endpoint-(?:project-.+|plan-.+|\d+(?:-.+)?)\.json$',
    re.IGNORECASE,
)


def _is_cleanable_endpoint_name(name):
    return bool(_CLEANABLE_ENDPOINT_RE.match(str(name or '')))


def project_endpoint(project, backend=BACKEND_DIE_SHIFT):
    key = hashlib.sha256(os.path.normcase(str(Path(project).resolve())).encode()).hexdigest()[:24]
    return default_endpoint(backend).parent / ('endpoint-project-' + key + '.json')


def _descriptor_pid_alive(descriptor):
    """Return True if descriptor's PID is alive (or conservatively unknown), False if definitely exited."""
    if not isinstance(descriptor, dict):
        return None
    pid = descriptor.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        import psutil
        try:
            proc = psutil.Process(pid)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return False
            if 'process_created' in descriptor:
                raw_created = descriptor['process_created']
                if isinstance(raw_created, bool):
                    return True
                try:
                    recorded = float(raw_created)
                except (TypeError, ValueError):
                    return True
                if abs(proc.create_time() - recorded) >= 0.05:
                    return False
            return True
        except psutil.NoSuchProcess:
            return False
        except psutil.AccessDenied:
            return True
    except ImportError:
        if os.name == 'nt':
            try:
                import ctypes
                kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
                PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                STILL_ACTIVE = 259
                handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
                if not handle:
                    return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED -> conservatively alive
                try:
                    code = ctypes.c_ulong(0)
                    if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                        return int(code.value) == STILL_ACTIVE
                    return True
                finally:
                    kernel32.CloseHandle(handle)
            except Exception:
                return True
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False


def cleanup_stale_project_endpoints(folder, *, protect=(), corrupt_age_seconds=60.0):
    """Remove stale ``endpoint-project-*.json``, ``endpoint-plan-*.json``, and ``endpoint-<pid>-*.json`` files
    belonging to exited PIDs so the 256-file cap never trips."""
    folder = Path(folder)
    if not folder.is_dir():
        return 0
    protected = set()
    for item in protect or ():
        try:
            protected.add(Path(item).resolve())
        except OSError:
            continue
    removed = 0
    now = time.time()
    for ep in list(folder.glob('endpoint-*.json')):
        try:
            if not _is_cleanable_endpoint_name(ep.name):
                continue
            if ep.is_symlink() or not ep.is_file():
                continue
            resolved = ep.resolve()
            if resolved in protected:
                continue
            if is_lock_held(str(ep) + '.startup') or is_lock_held(ep):
                continue
            # Phase 1: non-intrusive peek so live endpoints never create extra .startup.lock files.
            try:
                desc = json.loads(ep.read_text(encoding='utf-8-sig'))
            except (OSError, ValueError):
                desc = None
            alive = _descriptor_pid_alive(desc)
            if alive is True:
                continue
            if alive is None:
                try:
                    if (now - ep.stat().st_mtime) < float(corrupt_age_seconds):
                        continue
                except OSError:
                    continue
            # Phase 2: hold the startup Lease and double-check before unlinking to prevent TOCTOU races.
            try:
                startup_lease = Lease(str(ep) + '.startup')
            except (RuntimeError, OSError):
                continue
            with startup_lease:
                if ep.is_symlink() or not ep.is_file() or is_lock_held(ep):
                    continue
                try:
                    desc2 = json.loads(ep.read_text(encoding='utf-8-sig'))
                except (OSError, ValueError):
                    desc2 = None
                alive2 = _descriptor_pid_alive(desc2)
                if alive2 is False:
                    ep.unlink(missing_ok=True)
                    removed += 1
                elif alive2 is None:
                    try:
                        age2 = time.time() - ep.stat().st_mtime
                    except OSError:
                        continue
                    if age2 >= float(corrupt_age_seconds):
                        ep.unlink(missing_ok=True)
                        removed += 1
        except OSError:
            continue
    return removed


def project_matches(info, project):
    return bool(info.get('project')) and Path(info['project']).resolve() == Path(project).resolve()


def _quota_configure_args(transport, workers=0, memory_mb=0):
    from die_shift_studio.resources import effective_resource_quota
    t_w = getattr(transport, 'workers', 0) if transport is not None else 0
    t_mb = getattr(transport, 'memory_mb', 0) if transport is not None else 0
    req_w = int(workers) if (workers and not isinstance(workers, bool) and int(workers) > 0) else int(t_w or 0)
    req_mb = int(memory_mb) if (memory_mb and not isinstance(memory_mb, bool) and int(memory_mb) > 0) else int(t_mb or 0)
    eff_w, eff_mb = effective_resource_quota(workers=req_w, memory_mb=req_mb)
    args = {}
    if eff_w:
        args['max_threads'] = int(eff_w)
    if eff_mb:
        args['max_memory_mb'] = int(eff_mb)
    return args


def _apply_pre_prepare_quota(transport, info, quota_args, stop):
    if not quota_args or info.get('batch') or info.get('running'):
        return False
    cfg_extra = {'timeout': min(max(transport.timeout, 15), 60)} if isinstance(transport, Transport) else {}
    try:
        transport.request('output.configure', dict(quota_args), stop=stop, **cfg_extra)
        return True
    except (RemoteError, ValueError, RuntimeError):
        return False


def prepare(transport, project, stop, progress, timeout=0, on_launch=None, *, workers=0, memory_mb=0):
    from die_shift_studio.worker_health import STALL_SECONDS
    if isinstance(transport, Transport):
        if workers and not isinstance(workers, bool) and int(workers) > 0:
            transport.workers = min(transport.workers, int(workers)) if transport.workers else int(workers)
        if memory_mb and not isinstance(memory_mb, bool) and int(memory_mb) > 0:
            transport.memory_mb = min(transport.memory_mb, int(memory_mb)) if transport.memory_mb else int(memory_mb)
    quota_args = _quota_configure_args(transport, workers=workers, memory_mb=memory_mb)
    until = time.monotonic() + (timeout or STALL_SECONDS)
    requested = False
    opened = False
    quota_configured = False
    empty_since = None
    restarts = 0
    emitted_busy = False
    try:
        while time.monotonic() < until:
            if stop.is_set():
                raise InterruptedError('已停止连接工程')
            try:
                info = transport.request('info', stop=stop, retries=0)['result']
            except (OSError, EOFError, TimeoutError, json.JSONDecodeError):
                known = transport.process is not None or transport.starting or transport.descriptor
                if known and not transport.alive():
                    if restarts >= 3:
                        raise RuntimeError('预演软件准备阶段连续退出，自动重启已耗尽；请查看项目日志')
                    restarts += 1
                    label = backend_display_name(getattr(transport, 'backend', BACKEND_DIE_SHIFT))
                    if not emitted_busy:
                        emitted_busy = True
                        progress(dict(backend_busy='starting', text=f'正在重新启动 {label}（{restarts}/3），请稍候…'))
                    progress(f'预演软件已退出，重新启动目标程序（{restarts}/3）')
                    transport.launch(project)
                    if on_launch: on_launch(transport)
                    requested = False
                    opened = False
                    quota_configured = False
                    empty_since = None
                    continue
                if stop.wait(.2):
                    raise InterruptedError('已停止连接工程')
                continue
            if info.get('project') and not project_matches(info, project):
                raise ValueError('IPC入口属于其他工程，未发送切换或计算指令')
            if project_matches(info, project) and info.get('ready'):
                if quota_args and not quota_configured:
                    _apply_pre_prepare_quota(transport, info, quota_args, stop)
                    quota_configured = True
                transport.expected_instance = info.get('instance_id')
                update_linked_backend(transport, info)
                return info
            if info.get('last_error'):
                raise RuntimeError(str(info['last_error']))
            progress(dict(text='连接对应工程 · 等待载入 / 实测准备', current=0, total=1))
            if not info.get('project') and not info.get('ready') and not info.get('running') and not info.get('preparing_task'):
                if empty_since is None:
                    empty_since = time.monotonic()
                grace = .5 if info.get('backend') == 'DieWarpStudio' else 1.5
                if not opened and time.monotonic() - empty_since >= grace:
                    if quota_args and not quota_configured:
                        _apply_pre_prepare_quota(transport, info, quota_args, stop)
                        quota_configured = True
                    reply = transport.request('project.open', {'path': str(Path(project).resolve())}, stop=stop)
                    opened = True
                    if reply.get('task_id'):
                        wait_cap = max(30, min(timeout, 300)) if timeout else 300
                        transport.wait_task(reply['task_id'], stop, timeout=wait_cap, progress=progress)
                    continue
            # V47 may enable IPC without automatically preparing geometry.
            if project_matches(info, project) and not requested and not info.get('running') and not info.get('preparing_task'):
                if quota_args and not quota_configured:
                    _apply_pre_prepare_quota(transport, info, quota_args, stop)
                    quota_configured = True
                prep_extra = {'timeout': max(transport.timeout, 60)} if isinstance(transport, Transport) else {}
                transport.request('session.prepare', stop=stop, **prep_extra)
                requested = True
            stop.wait(.25)
        raise TimeoutError('等待工程准备超时')
    finally:
        if emitted_busy:
            progress(dict(backend_busy=None))


def connect(project, preferred, stop, progress, timeout=0, trace=None, exact=False, on_launch=None,
            backend=BACKEND_DIE_SHIFT, app_dir=None, *, workers=0, memory_mb=0):
    backend = normalize_backend(backend)
    project = Path(project).resolve()
    if not project.is_file():
        raise FileNotFoundError('工程文件不存在')
    preferred = Path(preferred).resolve()
    base_default = default_endpoint(backend)
    dedicated = project_endpoint(project, backend)
    candidates = [preferred] if exact else [preferred, dedicated, base_default]
    if not exact:
        folder = base_default.parent
        cleanup_stale_project_endpoints(folder, protect=(preferred, dedicated))
        others = list(folder.glob('endpoint*.json')) if folder.is_dir() else []
        if len(others) > 256:
            raise ValueError('IPC入口过多，请明确选择目标实例入口')
        candidates.extend(others)
    matches = []
    idle_matches = []
    for endpoint in dict.fromkeys(candidates):
        if stop.is_set():
            raise InterruptedError('已停止查找实例')
        if not endpoint.is_file():
            continue
        transport = Transport(endpoint, timeout=2, trace=trace, backend=backend, app_dir=app_dir,
                              workers=workers, memory_mb=memory_mb)
        if not transport.alive():
            continue
        try:
            info = transport.request('info', stop=stop, retries=0)['result']
        except BackendMismatch:
            if endpoint == preferred:
                raise
            continue
        except (OSError, EOFError, TimeoutError, json.JSONDecodeError):
            if endpoint == preferred:
                raise RuntimeError('指定实例仍存活但未响应，未重复启动或接管其他窗口')
            continue
        if project_matches(info, project):
            matches.append((transport, info))
            if endpoint == preferred:
                break
        elif (not info.get('project') and not info.get('batch') and not info.get('running')
              and (match_backend_name(info.get('backend')) in ('DieWarpStudio', 'LayerCompensation')) and exact):
            idle_matches.append((transport, info))
        elif exact and info.get('project'):
            raise ValueError('指定IPC入口属于其他工程，未发送指令')
    chosen = next((item for item in matches if item[0].endpoint == preferred), None)
    if chosen is None and len(matches) > 1:
        raise ValueError('多个实例打开了同一工程，请在IPC入口中明确选择一个')
    chosen = chosen or (matches[0] if matches else (idle_matches[0] if idle_matches else None))
    if chosen:
        transport, info = chosen
        transport.timeout = 15
        return transport, prepare(transport, project, stop, progress, timeout, on_launch,
                                  workers=workers, memory_mb=memory_mb), transport.process is not None
    custom_new = preferred != base_default and preferred.parent != base_default.parent and not preferred.exists()
    endpoint = preferred if exact or custom_new else dedicated
    endpoint.parent.mkdir(parents=True, exist_ok=True)
    # A lifetime file lock covers the descriptor's startup gap across clients.
    with Lease(str(endpoint) + '.startup'):
        transport = Transport(endpoint, trace=trace, backend=backend, app_dir=app_dir,
                              workers=workers, memory_mb=memory_mb)
        if transport.alive():
            info = transport.request('info', stop=stop)['result']
            if not project_matches(info, project):
                raise ValueError('项目专用入口已被其他工程占用，未重复启动')
            return transport, prepare(transport, project, stop, progress, timeout, on_launch,
                                      workers=workers, memory_mb=memory_mb), transport.process is not None
        if transport.find_starting(project):
            progress(dict(backend_busy='starting', text=f'正在等待 {backend_display_name(backend)} 启动就绪，请稍候…'))
            try:
                return transport, prepare(transport, project, stop, progress, timeout, on_launch,
                                          workers=workers, memory_mb=memory_mb), transport.process is not None
            finally:
                progress(dict(backend_busy=None))
        if stop.is_set():
            raise InterruptedError('已停止连接工程')
        progress(dict(backend_busy='starting', text=f'正在启动 {backend_display_name(backend)}，请稍候…'))
        try:
            transport.launch(project)
            if on_launch: on_launch(transport)
            info = prepare(transport, project, stop, progress, timeout, on_launch,
                           workers=workers, memory_mb=memory_mb)
        finally:
            progress(dict(backend_busy=None))
        return transport, info, True
