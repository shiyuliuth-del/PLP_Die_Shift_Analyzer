"""Cancellable resource waits, resilient temp cleanup, and process-tree supervision."""
import atexit
from contextlib import contextmanager
import logging
import os
from pathlib import Path
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time

_log = logging.getLogger(__name__)
STALL_SECONDS = max(10, int(os.environ.get('REALDATA_STALL_SECONDS', '300') or 300))

_REG_LOCK = threading.Lock()
_ACTIVE_POOLS = set()
_ACTIVE_PROCS = set()
_DLL_DIR_LOCK = threading.Lock()

BLAS_THREAD_ENV_VARS = (
    'OMP_NUM_THREADS',
    'OPENBLAS_NUM_THREADS',
    'MKL_NUM_THREADS',
    'NUMEXPR_NUM_THREADS',
)


def clear_pyinstaller_reset_env():
    """Remove PYINSTALLER_RESET_ENVIRONMENT so spawned same-EXE workers reuse _MEIPASS."""
    return os.environ.pop('PYINSTALLER_RESET_ENVIRONMENT', None)


def pin_worker_blas_threads(env=None):
    """Pin BLAS/OpenMP worker thread counts to 1 unless already explicitly set by outer env."""
    target = os.environ if env is None else env
    for var in BLAS_THREAD_ENV_VARS:
        if not str(target.get(var, '')).strip():
            target[var] = '1'
    return target


def init_spawn_worker():
    """Default ProcessPoolExecutor('spawn') worker initializer preventing BLAS thread storms."""
    pin_worker_blas_threads()


def bootstrap_spawn_worker(module_name, func_name, initargs=()):
    """Pin BLAS/OpenMP threads BEFORE importing heavy numpy/scipy/gdstk worker modules."""
    pin_worker_blas_threads()
    if module_name and func_name:
        import importlib
        mod = importlib.import_module(module_name)
        fn = getattr(mod, func_name)
        fn(*initargs)


def _refresh_atexit():
    """Keep cleanup_registered_resources at the top of Python's LIFO atexit stack."""
    try:
        atexit.unregister(cleanup_registered_resources)
    except Exception:
        pass
    atexit.register(cleanup_registered_resources)


def register_pool(pool):
    if pool is not None:
        with _REG_LOCK:
            _ACTIVE_POOLS.add(pool)
            _refresh_atexit()
    return pool


def unregister_pool(pool):
    if pool is not None:
        with _REG_LOCK:
            _ACTIVE_POOLS.discard(pool)


def register_process(proc):
    if proc is not None:
        with _REG_LOCK:
            _ACTIVE_PROCS.add(proc)
            _refresh_atexit()
    return proc


def unregister_process(proc):
    if proc is not None:
        with _REG_LOCK:
            _ACTIVE_PROCS.discard(proc)


def _is_under_dir(entry_path, parent_path):
    try:
        a = Path(entry_path).resolve()
        b = Path(parent_path).resolve()
        return a == b or a.is_relative_to(b)
    except (OSError, ValueError):
        return os.path.normcase(os.path.normpath(str(entry_path))) == os.path.normcase(os.path.normpath(str(parent_path)))


def clean_pyinstaller_env(env=None, *, extra_pop=(), force_clean=False):
    """Return a child-process environment scrubbed of PyInstaller _MEIPASS / LD_LIBRARY_PATH leakage."""
    cleaned = dict(os.environ if env is None else env)
    for key in extra_pop:
        cleaned.pop(key, None)
    if getattr(sys, 'frozen', False) or force_clean:
        cleaned['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
        for key in (
            '_MEIPASS2',
            'PYTHONHOME',
            'QT_PLUGIN_PATH',
            'QT_QPA_PLATFORM_PLUGIN_PATH',
            'QML2_IMPORT_PATH',
            'TCL_LIBRARY',
            'TK_LIBRARY',
        ):
            cleaned.pop(key, None)
        for key in [k for k in cleaned if k.startswith('_PYI_')]:
            cleaned.pop(key, None)
        meipass = getattr(sys, '_MEIPASS', None)
        if meipass and 'PATH' in cleaned:
            parts = [p for p in cleaned['PATH'].split(os.pathsep) if p and not _is_under_dir(p, meipass)]
            cleaned['PATH'] = os.pathsep.join(parts)
        if 'LD_LIBRARY_PATH_ORIG' in cleaned:
            orig_ld = cleaned.pop('LD_LIBRARY_PATH_ORIG')
            if orig_ld:
                cleaned['LD_LIBRARY_PATH'] = orig_ld
            else:
                cleaned.pop('LD_LIBRARY_PATH', None)
        elif 'LD_LIBRARY_PATH' in cleaned:
            if meipass:
                ld_parts = [
                    p for p in cleaned['LD_LIBRARY_PATH'].split(os.pathsep)
                    if p and not _is_under_dir(p, meipass)
                ]
                if ld_parts:
                    cleaned['LD_LIBRARY_PATH'] = os.pathsep.join(ld_parts)
                else:
                    cleaned.pop('LD_LIBRARY_PATH', None)
            else:
                cleaned.pop('LD_LIBRARY_PATH', None)
    return cleaned


def ensure_executable_bit(path):
    """Best-effort add POSIX +x permission bits on non-Windows platforms."""
    if sys.platform == 'win32':
        return False
    target = Path(path)
    try:
        if not target.is_file():
            return False
        mode = target.stat().st_mode
        new_mode = mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        if new_mode != mode:
            os.chmod(target, new_mode)
        return True
    except OSError:
        return False


def open_path_in_file_manager(path):
    """Open a local file or directory in the OS file manager (Windows Explorer / Linux xdg-open)."""
    target = Path(path).resolve()
    if sys.platform == 'win32':
        os.startfile(str(target))
        return True
    import subprocess
    opener = 'open' if sys.platform == 'darwin' else 'xdg-open'
    if not shutil.which(opener):
        return False
    subprocess.Popen(
        [opener, str(target)],
        env=clean_pyinstaller_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return True


def cleanup_temp_artifacts(directories, *, target_files=(), suffixes=('.tmp', '.part')):
    """Best-effort removal of stale .tmp / .part files on signal termination or cancellation.

    ``directories`` should only contain task-private directories (e.g. a job's own Output/Cache),
    where all matching temp files are removed. For potentially shared directories (e.g. external
    status/result/output directories), pass the specific file paths via ``target_files`` so only
    temp siblings belonging to those files are cleaned without disturbing concurrent sibling jobs.
    """
    removed = 0
    seen = set()
    low_suffixes = tuple(str(s).lower() for s in suffixes)

    def _try_unlink(item):
        nonlocal removed
        try:
            key = str(item)
            if key in seen:
                return
            seen.add(key)
            if not item.is_file() or item.is_symlink():
                return
            item.unlink()
            removed += 1
        except OSError:
            pass

    for raw_dir in directories or ():
        if not raw_dir:
            continue
        folder = Path(raw_dir)
        try:
            if not folder.is_dir():
                continue
            for item in list(folder.iterdir()):
                if not item.is_file() or item.is_symlink():
                    continue
                low = item.name.lower()
                if any(low.endswith(sfx) for sfx in low_suffixes):
                    _try_unlink(item)
        except OSError:
            continue

    for raw_target in target_files or ():
        if not raw_target:
            continue
        target = Path(raw_target)
        parent = target.parent
        name = target.name
        stem = target.stem
        try:
            if not parent.is_dir():
                continue
            for item in list(parent.iterdir()):
                if not item.is_file() or item.is_symlink():
                    continue
                low = item.name.lower()
                if not any(low.endswith(sfx) for sfx in low_suffixes):
                    continue
                if item.name.startswith(f'.{name}.') or item.name.startswith(f'{name}.') or item.name.startswith(f'{stem}.'):
                    _try_unlink(item)
        except OSError:
            continue
    return removed


@contextmanager
def dll_directory_reset_context():
    """Thread-safely clear Windows SetDllDirectoryW(_MEIPASS) while spawning an external EXE."""
    meipass = getattr(sys, '_MEIPASS', None) if (sys.platform == 'win32' and getattr(sys, 'frozen', False)) else None
    if not meipass:
        yield
        return
    import ctypes
    with _DLL_DIR_LOCK:
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        set_dll = kernel32.SetDllDirectoryW
        set_dll.argtypes = [ctypes.c_wchar_p]
        set_dll.restype = ctypes.c_int
        set_dll(None)
        try:
            yield
        finally:
            set_dll(str(meipass))


def is_global_queue_disabled(explicit=None):
    """Return True when machine-wide GlobalRunQueue should be bypassed."""
    if explicit is not None:
        return bool(explicit)
    return str(os.environ.get('RDA_DISABLE_GLOBAL_QUEUE', '')).strip().lower() in ('1', 'true', 'yes', 'on')


def default_queue_lock_path(role='compute'):
    custom_dir = (os.environ.get('RDA_QUEUE_LOCK_DIR') or '').strip()
    if custom_dir and '\x00' not in custom_dir:
        folder = Path(os.path.expandvars(custom_dir)).expanduser()
    else:
        base = Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local' / 'state'))
        folder = base / 'RealDataAnalyse' / 'locks'
    folder.mkdir(parents=True, exist_ok=True)
    name = 'global-finalize' if role == 'finalize' else 'global-compute'
    return folder / name


def is_lock_held(path):
    """Non-blocking OS probe indicating whether another process currently holds a Lease on path."""
    lock_file = Path(str(Path(path)) + '.lock')
    if not lock_file.exists():
        return False
    stream = None
    try:
        stream = open(lock_file, 'a+b')
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(stream, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _clear_readonly_and_retry(func, path, exc_info):
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    # Must NOT swallow failure here: re-running func(path) raises if still locked so
    # safe_rmtree's retry loop executes instead of silently succeeding on Attempt 0.
    func(path)


def safe_rmtree(path, *, attempts=8, delay=0.05, ignore_errors=True):
    """Remove a directory tree with Windows sharing-lock retry; never crash completed work."""
    target = Path(path)
    if not target.exists():
        return True
    max_attempts = max(1, int(attempts))
    for attempt in range(max_attempts):
        try:
            try:
                shutil.rmtree(target, onexc=lambda f, p, e: _clear_readonly_and_retry(f, p, e))
            except TypeError:
                shutil.rmtree(target, onerror=_clear_readonly_and_retry)
            if not target.exists():
                return True
            raise PermissionError(13, f'Directory remained after rmtree: {target}')
        except FileNotFoundError:
            return True
        except OSError as exc:
            transient = (
                isinstance(exc, PermissionError)
                or getattr(exc, 'winerror', None) in (5, 32, 33, 145)
                or getattr(exc, 'errno', None) in (13, 16, 39, 66)
            )
            if not transient or attempt + 1 >= max_attempts:
                if not ignore_errors:
                    raise
                _log.warning('临时目录暂无法清理（%s）：%s', target, exc)
                return False
            time.sleep(min(0.4, delay * (attempt + 1)))
    return not target.exists()


class SafeTemporaryDirectory:
    """Drop-in TemporaryDirectory whose cleanup retries transient Windows locks and never throws on exit."""

    def __init__(self, suffix=None, prefix=None, dir=None):
        self.name = tempfile.mkdtemp(suffix=suffix, prefix=prefix, dir=dir)
        self._closed = False

    def __enter__(self):
        return self.name

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.cleanup()
        return False

    def cleanup(self):
        if self._closed:
            return
        self._closed = True
        safe_rmtree(self.name, ignore_errors=True)

    def __del__(self):
        try:
            if not getattr(self, '_closed', True):
                self.cleanup()
        except Exception:
            pass


def resilient_replace(source, destination, *, attempts=10):
    """Replace destination with source, retrying transient Windows AV/Explorer locks."""
    max_attempts = max(1, int(attempts))
    for attempt in range(max_attempts):
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            transient = isinstance(exc, PermissionError) or getattr(exc, 'winerror', None) in (5, 32, 33)
            if not transient or attempt + 1 >= max_attempts:
                raise
            time.sleep(min(0.4, 0.05 * (attempt + 1)))


def terminate_process_trees(pids, *, expected_parent=None, grace_seconds=0.8, wait_seconds=2.5):
    """Batch-terminate process trees (descendants first) in one wait pass, guarding against self-kill & PID reuse."""
    self_pid = os.getpid()
    clean_pids = [int(p) for p in pids if p and int(p) != self_pid]
    if not clean_pids:
        return
    try:
        import psutil
    except ImportError:
        for pid in clean_pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        return

    roots = []
    targets = []
    seen_pids = {self_pid}
    for pid in clean_pids:
        if pid in seen_pids:
            continue
        try:
            root = psutil.Process(pid)
            if expected_parent is not None and root.ppid() != int(expected_parent):
                continue
        except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
            continue
        roots.append(root)
        try:
            descendants = root.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            descendants = []
        # Terminate leaf descendants BEFORE parent so PyInstaller bootloader children are never orphaned.
        for proc in list(reversed(descendants)) + [root]:
            if proc.pid not in seen_pids:
                seen_pids.add(proc.pid)
                targets.append(proc)

    live = []
    for proc in targets:
        try:
            if proc.is_running():
                proc.terminate()
                live.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if live and grace_seconds > 0:
        _, live = psutil.wait_procs(live, timeout=grace_seconds)

    # Re-scan surviving roots in case a child spawned during termination.
    for root in roots:
        try:
            if root.is_running():
                for extra in root.children(recursive=True):
                    if extra.pid != self_pid and extra not in live:
                        live.append(extra)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    still_live = []
    for proc in live:
        try:
            if proc.is_running():
                proc.kill()
                still_live.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if still_live and wait_seconds > 0:
        psutil.wait_procs(still_live, timeout=wait_seconds)


def snapshot_process_tree(pids):
    """Return {pid: create_time} for all live processes in pids and their recursive descendants."""
    self_pid = os.getpid()
    clean_pids = [int(p) for p in pids if p and int(p) != self_pid]
    result = {}
    if not clean_pids:
        return result
    try:
        import psutil
    except ImportError:
        return result
    for pid in clean_pids:
        if pid in result:
            continue
        try:
            root = psutil.Process(pid)
            if not root.is_running() or root.status() == psutil.STATUS_ZOMBIE:
                continue
            result[root.pid] = root.create_time()
            for child in root.children(recursive=True):
                if child.pid == self_pid or child.pid in result:
                    continue
                try:
                    if child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
                        result[child.pid] = child.create_time()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
            continue
    return result


def terminate_tracked_pids(pid_births, *, grace_seconds=0.8, wait_seconds=2.5, birth_tol=0.05):
    """Terminate verified (pid, create_time) processes and all descendants (leaves first), guarding PID reuse."""
    self_pid = os.getpid()
    items = list(pid_births.items()) if isinstance(pid_births, dict) else list(pid_births)
    clean_items = [(int(pid), birth) for pid, birth in items if pid and int(pid) != self_pid and birth is not None]
    if not clean_items:
        return True
    try:
        import psutil
    except ImportError:
        for pid, _ in clean_items:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        return True

    roots = []
    targets = []
    seen_pids = {self_pid}
    for pid, birth in clean_items:
        if pid in seen_pids:
            continue
        try:
            root = psutil.Process(pid)
            if not root.is_running() or root.status() == psutil.STATUS_ZOMBIE:
                continue
            if birth is not None and abs(root.create_time() - float(birth)) > birth_tol:
                continue
        except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
            continue
        roots.append(root)
        try:
            descendants = root.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            descendants = []
        for proc in list(reversed(descendants)) + [root]:
            if proc.pid not in seen_pids:
                seen_pids.add(proc.pid)
                targets.append(proc)

    live = []
    for proc in targets:
        try:
            if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                proc.terminate()
                live.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if live and grace_seconds > 0:
        _, live = psutil.wait_procs(live, timeout=grace_seconds)

    for root in roots:
        try:
            if root.is_running() and root.status() != psutil.STATUS_ZOMBIE:
                for extra in root.children(recursive=True):
                    if extra.pid != self_pid and extra not in live:
                        live.append(extra)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    still_live = []
    for proc in live:
        try:
            if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                proc.kill()
                still_live.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if still_live and wait_seconds > 0:
        _, still_live = psutil.wait_procs(still_live, timeout=wait_seconds)
    for proc in still_live:
        try:
            if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                return False
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return True


def terminate_process_tree(pid, *, expected_parent=None, grace_seconds=0.8, wait_seconds=2.5):
    """Terminate a single process and ALL its descendants (critical for PyInstaller --onefile bootloaders)."""
    if pid:
        terminate_process_trees(
            [pid], expected_parent=expected_parent,
            grace_seconds=grace_seconds, wait_seconds=wait_seconds,
        )


def memory_threshold_mb(profile, minimum_mb=512):
    return min(minimum_mb, max(64, profile.get('total_memory_mb', 4096) // 5))


def is_memory_low(minimum_mb=512):
    from .resources import resource_profile
    profile = resource_profile()
    return profile['available_memory_mb'] < memory_threshold_mb(profile, minimum_mb)


def wait_memory(stop, report, minimum_mb=512, *, label=''):
    from .resources import resource_profile

    started = last = time.monotonic()
    waiting = False
    prefix = f'{label} · ' if label else ''
    while True:
        profile = resource_profile()
        available = profile['available_memory_mb']
        threshold = memory_threshold_mb(profile, minimum_mb)
        if available >= threshold:
            if waiting:
                report(f'{prefix}系统可用内存已恢复至 {available} MB（阈值 {threshold} MB），自动继续执行')
            return profile
        now = time.monotonic()
        if not waiting or now - last >= 5:
            report(
                f'{prefix}系统可用内存偏低（剩余 {available} MB < 安全阈值 {threshold} MB，已等待 {int(now - started)} 秒），'
                '暂缓新任务派发，待内存释放后自动继续（可随时安全停止）'
            )
            last = now
        waiting = True
        if stop.wait(1):
            raise InterruptedError('等待系统内存释放时已安全停止')


def stop_pool(pool):
    """Batch-terminate live workers AND their full process trees owned by this disposable pool, then reap."""
    if pool is None:
        return
    unregister_pool(pool)
    if hasattr(pool, 'kill_workers'):
        pool.kill_workers()
        return
    processes = list((getattr(pool, '_processes', None) or {}).copy().values())
    live_children = [child for child in processes if child.is_alive() and getattr(child, 'pid', None)]
    if live_children:
        try:
            terminate_process_trees(
                [c.pid for c in live_children],
                expected_parent=os.getpid(), grace_seconds=0.3, wait_seconds=2.0,
            )
        except Exception:
            pass
        for child in live_children:
            if child.is_alive():
                try:
                    child.kill()
                except Exception:
                    pass
        for child in live_children:
            try:
                child.join(timeout=0.5)
            except Exception:
                pass
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except Exception:
        pass


def cleanup_registered_resources():
    """Ensure all registered child pools/processes are terminated before PyInstaller removes _MEI."""
    with _REG_LOCK:
        pools = list(_ACTIVE_POOLS)
        procs = list(_ACTIVE_PROCS)
        _ACTIVE_POOLS.clear()
        _ACTIVE_PROCS.clear()
    for pool in pools:
        try:
            stop_pool(pool)
        except Exception:
            pass
    live_procs = [
        p for p in procs
        if getattr(p, 'pid', None) and (
            (hasattr(p, 'is_alive') and p.is_alive())
            or (hasattr(p, 'poll') and p.poll() is None)
        )
    ]
    if live_procs:
        try:
            terminate_process_trees(
                [p.pid for p in live_procs],
                expected_parent=os.getpid(), grace_seconds=0.3, wait_seconds=2.0,
            )
        except Exception:
            pass
        for proc in live_procs:
            try:
                if hasattr(proc, 'join'):
                    proc.join(timeout=0.5)
                elif hasattr(proc, 'wait'):
                    proc.wait(timeout=0.5)
            except Exception:
                pass


atexit.register(cleanup_registered_resources)


def tick_heartbeat(heartbeat):
    """Increment a cross-process monotonic integer heartbeat counter safely."""
    if heartbeat is None:
        return
    try:
        lock = getattr(heartbeat, 'get_lock', None)
        if lock is not None:
            with lock():
                heartbeat.value += 1
        else:
            heartbeat.value += 1
    except Exception:
        pass


class PoolWatch:
    def __init__(self, stall_seconds=None, label='子进程', heartbeat=None):
        self.stall_seconds = STALL_SECONDS if stall_seconds is None else max(1, float(stall_seconds))
        self.label = label
        self.heartbeat = heartbeat
        self._last_hb = None
        self.reset()

    def _read_hb(self):
        if self.heartbeat is None:
            return None
        try:
            return int(self.heartbeat.value)
        except Exception:
            return None

    def reset(self):
        now = time.monotonic()
        self.last = self.reported = now
        self._last_hb = self._read_hb()

    def check(self, pool, report):
        now = time.monotonic()
        hb = self._read_hb()
        if hb is not None and hb != self._last_hb:
            # Refresh using strictly the parent process's own monotonic clock.
            self._last_hb = hb
            self.last = now
        elapsed = now - self.last
        if elapsed >= self.stall_seconds:
            stop_pool(pool)
            raise TimeoutError(
                f'{self.label}已连续 {int(elapsed)} 秒无进展或无回执，已强制终止卡死进程池以便重启重试'
            )
        if now - self.reported >= 15:
            report(
                f'等待{self.label}回执已 {int(elapsed)} 秒'
                f'（超过 {int(self.stall_seconds)} 秒将自动回收重启并续算）'
            )
            self.reported = now

