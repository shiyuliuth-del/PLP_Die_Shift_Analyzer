"""Bounded local IPC deadlines and installation-local process recovery."""
from concurrent.futures import Future, wait
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import uuid

from die_shift_studio.local_ipc import call
from die_shift_studio.jobs import measured_workspace


BACKEND_DIE_SHIFT = 'DieShiftAnalyze'
BACKEND_DIE_WARP = 'DieWarpStudio'
BACKEND_LAYER = 'LayerCompensation'
BACKENDS = (BACKEND_DIE_SHIFT, BACKEND_DIE_WARP, BACKEND_LAYER)


def normalize_backend(backend=None):
    return backend if backend in BACKENDS else BACKEND_DIE_SHIFT


def installation():
    return Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[1]


_BACKEND_EXE_STEMS = {
    BACKEND_DIE_SHIFT: 'Die_Shift_Analyze',
    BACKEND_DIE_WARP: 'DieWarpStudio',
    BACKEND_LAYER: 'LayerCompensation',
}


def _current_version_number():
    try:
        from die_shift_studio import __version__
    except Exception:
        return None
    match = re.fullmatch(r'v(\d+)', str(__version__).strip(), re.IGNORECASE)
    return int(match.group(1)) if match else None


def _backend_candidates(backend, frozen):
    stem = _BACKEND_EXE_STEMS[normalize_backend(backend)]
    exes = (f'{stem}_V*.exe', f'{stem}.exe')
    return (*exes, 'main.py') if frozen else ('main.py', *exes)


def _find_backend_exe(folder, stem, *, prefer_version=None):
    """Find ``<stem>_V<N>.exe`` (preferring matching version, then highest N) or legacy ``<stem>.exe``."""
    pattern = re.compile(rf'^{re.escape(stem)}_v(\d+)\.exe$', re.IGNORECASE)
    legacy_name = f'{stem}.exe'.casefold()
    versioned = []
    legacy = None
    try:
        entries = list(folder.iterdir())
    except OSError:
        return None
    for entry in entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        name = entry.name
        match = pattern.match(name)
        if match:
            ver = int(match.group(1))
            exact = 1 if (prefer_version is not None and ver == prefer_version) else 0
            versioned.append((exact, ver, name.casefold(), entry))
        elif name.casefold() == legacy_name:
            legacy = entry
    if versioned:
        versioned.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        return versioned[0][3]
    return legacy


def _resolve_in_folder(folder, backend, frozen, *, allow_main=True):
    stem = _BACKEND_EXE_STEMS[backend]
    prefer = _current_version_number() if backend == BACKEND_DIE_SHIFT else None
    order = ('exe', 'main') if frozen else ('main', 'exe')
    for kind in order:
        if kind == 'main':
            if not allow_main:
                continue
            app = folder / 'main.py'
            if app.is_file():
                return app
        else:
            exe = _find_backend_exe(folder, stem, prefer_version=prefer)
            if exe is not None:
                return exe
    return None


def _resolve_python_command(app_dir=None):
    """Return a command prefix capable of running a backend main.py (works both unfrozen and frozen)."""
    import shutil
    if not getattr(sys, 'frozen', False):
        return [sys.executable]
    for env_key in ('RDA_PYTHON', 'DIE_SHIFT_PYTHON', 'PYTHON_EXECUTABLE'):
        candidate = (os.environ.get(env_key) or '').strip()
        if candidate and Path(candidate).is_file():
            return [candidate]
    roots = []
    if app_dir:
        roots.append(Path(app_dir).resolve())
    inst = installation()
    if inst not in roots:
        roots.append(inst)
    rel_paths = (
        ('.venv/Scripts/python.exe', 'venv/Scripts/python.exe', 'python/python.exe', '.venv/Scripts/pythonw.exe')
        if os.name == 'nt' else
        ('.venv/bin/python3', '.venv/bin/python', 'venv/bin/python3')
    )
    for base in roots:
        for rel in rel_paths:
            exe = base / rel
            if exe.is_file():
                return [str(exe)]
    fallback_stub = None
    for name in ('python', 'python3'):
        found = shutil.which(name)
        if found:
            if os.name == 'nt' and 'windowsapps' in found.lower():
                fallback_stub = fallback_stub or found
                continue
            return [found]
    if os.name == 'nt':
        py_launcher = shutil.which('py')
        if py_launcher:
            return [py_launcher, '-3']
    if fallback_stub:
        return [fallback_stub]
    raise FileNotFoundError('已找到 main.py，但当前打包环境未检测到可用的 Python 解释器（请将 python 加入 PATH 或配置 .venv / DIE_SHIFT_PYTHON）')


def resolve_app(backend=BACKEND_DIE_SHIFT, app_dir=None):
    backend = normalize_backend(backend)
    frozen = bool(getattr(sys, 'frozen', False))
    names = _backend_candidates(backend, frozen)
    if app_dir:
        base = Path(app_dir).expanduser().resolve()
        if not base.is_dir():
            # An installation copied to a new directory can still carry a
            # saved path from the old one. Use the current sibling in that case.
            return resolve_app(backend)
        if backend == BACKEND_DIE_WARP:
            roots = (base, base / 'dist', base / 'DieWarpStudio')
        elif backend == BACKEND_LAYER:
            roots = (base, base / 'dist', base / 'LayerCompensation')
        else:
            roots = (base, base / 'dist')
        has_sub = backend in (BACKEND_DIE_WARP, BACKEND_LAYER) and (base / backend).is_dir()
        if frozen:
            stem = _BACKEND_EXE_STEMS[backend]
            prefer = _current_version_number() if backend == BACKEND_DIE_SHIFT else None
            for root in roots:
                if not root.is_dir():
                    continue
                exe = _find_backend_exe(root, stem, prefer_version=prefer)
                if exe is not None:
                    return exe
            for root in roots:
                if not root.is_dir() or (has_sub and root == base):
                    continue
                app = root / 'main.py'
                if app.is_file():
                    return app
        else:
            for root in roots:
                if not root.is_dir():
                    continue
                app = _resolve_in_folder(root, backend, frozen, allow_main=not (has_sub and root == base))
                if app is not None:
                    return app
        raise FileNotFoundError(f'在所选目录中未找到 {backend} 程序（需要 {" / ".join(names)}）：{base}')
    root = installation()
    if backend == BACKEND_LAYER:
        for folder in (root / 'LayerCompensation', root.parent / 'LayerCompensation'):
            if not folder.is_dir():
                continue
            app = _resolve_in_folder(folder, backend, frozen)
            if app is not None:
                return app
        raise FileNotFoundError('未找到 LayerCompensation。请点击「选择程序目录」指定分层服务所在文件夹')
    if backend == BACKEND_DIE_WARP:
        roots = (root, root / 'DieWarpStudio', root.parent / 'DieWarpStudio')
        for folder in roots:
            if not folder.is_dir():
                continue
            # Avoid picking DieShiftAnalyze's own main.py when folder == installation()
            app = _resolve_in_folder(folder, backend, frozen, allow_main=(folder != root))
            if app is not None:
                return app
        raise FileNotFoundError('未找到 DieWarpStudio 程序；请点击「选择程序目录」手动指定 DieWarpStudio 所在目录')
    app = _resolve_in_folder(root, backend, frozen)
    if app is not None:
        return app
    raise FileNotFoundError(f'未找到同目录程序（需要 {" / ".join(names)}）；请点击「选择程序目录」手动指定 {backend} 所在目录')


def sibling_app(backend=BACKEND_DIE_SHIFT, app_dir=None):
    return resolve_app(backend, app_dir)


def default_endpoint(backend=BACKEND_DIE_SHIFT):
    name = normalize_backend(backend)
    return Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local' / 'state')) / name / 'ipc' / 'endpoint.json'


class RemoteError(RuntimeError):
    def __init__(self, response):
        self.response = response
        self.kind = (response.get('error') or {}).get('type', 'RemoteError')
        error = response.get('error') or {}
        detail = error.get('message') or response.get('message') or response.get('status') or '服务没有返回详细原因'
        identity = response.get('task_id') or response.get('id')
        suffix = f'（任务 {identity}）' if identity else ''
        super().__init__(f'{self.kind} · {detail}{suffix}')


class BackendMismatch(RuntimeError):
    pass


def stop_reason(stop, default='用户停止'):
    """Return the explicit abort reason attached to a stop signal, or default for user stop."""
    reason = getattr(stop, 'reason', None)
    if callable(reason):
        reason = reason()
    return str(reason) if reason else default


def _clean_child_env(backend):
    """Build an isolated child environment free of parent PyInstaller _MEIPASS leakage."""
    frozen = bool(getattr(sys, 'frozen', False))
    if not frozen and backend == BACKEND_DIE_SHIFT:
        return None
    env = dict(os.environ)
    if backend != BACKEND_DIE_SHIFT or frozen:
        env.pop('PYTHONPATH', None)
    if frozen:
        env['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
        for key in (
            '_MEIPASS2', '_PYI_APPLICATION_HOME_DIR', '_PYI_PARENT_PROCESS_LEVEL',
            '_PYI_ARCHIVE_FILE', '_PYI_SPLASH_IPC', 'PYTHONHOME',
            'QT_PLUGIN_PATH', 'QT_QPA_PLATFORM_PLUGIN_PATH', 'QML2_IMPORT_PATH',
            'TCL_LIBRARY', 'TK_LIBRARY',
        ):
            env.pop(key, None)
        meipass = getattr(sys, '_MEIPASS', None)
        if meipass and 'PATH' in env:
            mei_norm = os.path.normcase(os.path.normpath(str(meipass)))
            parts = [p for p in env['PATH'].split(os.pathsep)
                     if os.path.normcase(os.path.normpath(p)) != mei_norm]
            env['PATH'] = os.pathsep.join(parts)
        if 'LD_LIBRARY_PATH_ORIG' in env:
            env['LD_LIBRARY_PATH'] = env['LD_LIBRARY_PATH_ORIG']
        else:
            env.pop('LD_LIBRARY_PATH', None)
    return env


class Transport:
    def __init__(self, endpoint, timeout=15, capacity=128, trace=None, expected_instance=None,
                 backend=BACKEND_DIE_SHIFT, app_dir=None):
        self.trace = trace
        self.expected_instance = expected_instance
        self.endpoint = Path(endpoint).resolve()
        self.timeout = timeout
        self.slots = threading.BoundedSemaphore(capacity)
        self.process = None
        self.starting = None
        self.descriptor = None
        self._cached_descriptor = None
        self.backend = normalize_backend(backend)
        self.app_dir = str(Path(app_dir).expanduser().resolve()) if app_dir else ''

    def read_descriptor(self):
        st = self.endpoint.stat()
        stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        cached = self._cached_descriptor
        if cached is not None and cached[0] == stamp:
            return cached[1]
        descriptor = json.loads(self.endpoint.read_text(encoding='utf8'))
        self._cached_descriptor = stamp, descriptor
        return descriptor

    def rpc(self, command, args=None, request_id=None):
        # Client() authentication itself has no timeout. Bound it too; stuck
        # daemon workers are capped and never keep GUI shutdown alive.
        if not self.slots.acquire(timeout=self.timeout):
            raise TimeoutError('IPC连接槽已耗尽；服务可能无响应')
        request_id = request_id or uuid.uuid4().hex
        result = queue.Queue(maxsize=1)
        def invoke():
            try:
                descriptor = self.read_descriptor()
                if self.expected_instance and descriptor.get('instance_id') != self.expected_instance:
                    raise RuntimeError('IPC实例已更换，请重新连接；未向新实例发送指令')
                self.descriptor = descriptor
                if self.trace:
                    self.trace.record('send', self.endpoint, dict(id=request_id, command=command, args=args or {}, instance=descriptor.get('instance_id')))
                response = call(self.endpoint, command, args, self.timeout, request_id, descriptor)
                if self.trace:
                    self.trace.record('receive', self.endpoint, response)
                result.put((True, response))
            except Exception as exc:
                if self.trace:
                    self.trace.record('error', self.endpoint, dict(id=request_id, command=command, error=str(exc)))
                result.put((False, exc))
            finally:
                self.slots.release()
        threading.Thread(target=invoke, name='rda-ipc', daemon=True).start()
        try:
            ok, value = result.get(timeout=self.timeout + .5)
        except queue.Empty:
            raise TimeoutError('IPC连接、认证或响应超时') from None
        if not ok:
            raise value
        return value

    def request(self, command, args=None, request_id=None, stop=None, retries=5):
        key = request_id or uuid.uuid4().hex
        for attempt in range(retries + 1):
            if stop is not None and stop.is_set():
                raise InterruptedError(stop_reason(stop))
            try:
                response = self.rpc(command, args, key)
            except (OSError, EOFError, TimeoutError, json.JSONDecodeError):
                if attempt == retries:
                    raise
            else:
                if response.get('status') != 'error':
                    if command == 'info':
                        actual = response['result'].get('backend') or BACKEND_DIE_SHIFT
                        if actual != self.backend:
                            raise BackendMismatch(f'IPC入口属于 {actual}，当前选择的是 {self.backend}')
                    return response
                if response.get('error', {}).get('type') != 'Busy' or attempt == retries:
                    raise RemoteError(response)
            delay = min(2., .2 * 2**attempt)
            if stop is not None:
                if stop.wait(delay):
                    raise InterruptedError(stop_reason(stop))
            else:
                time.sleep(delay)
        raise AssertionError('unreachable')

    def find_starting(self, project):
        """Inspect only argv for this exact target backend program/endpoint, not disk paths."""
        import psutil
        app = sibling_app(self.backend, self.app_dir or None).resolve()
        for process in psutil.process_iter(['pid','cmdline','create_time']):
            args = process.info['cmdline'] or []
            try:
                if '--ipc-endpoint' not in args or '--project' not in args:
                    continue
                if Path(args[args.index('--ipc-endpoint')+1]).resolve() != self.endpoint:
                    continue
                if Path(args[args.index('--project')+1]).resolve() != Path(project).resolve():
                    raise RuntimeError('同一IPC入口已有其他工程正在启动')
                program_matches = any(Path(arg).resolve() == app for arg in args[:3])
                if program_matches and process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
                    self.starting = (process.pid, process.info['create_time'])
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied, IndexError, OSError):
                continue
        return False

    def starting_alive(self):
        if not self.starting:return False
        import psutil
        try:
            process = psutil.Process(self.starting[0])
            return process.is_running() and process.status() != psutil.STATUS_ZOMBIE and abs(process.create_time()-self.starting[1]) < .01
        except psutil.NoSuchProcess:return False
        except psutil.AccessDenied:return True

    def owns_descriptor(self, pid=None, birth=None):
        import psutil
        pid = pid or (self.process.pid if self.process is not None else None)
        if not pid or not self.descriptor:return False
        try:
            process = psutil.Process(self.descriptor['pid'])
            owner = process if process.pid == pid else process.parent()
            return bool(owner and owner.pid == pid and (birth is None or abs(owner.create_time()-birth)<.01))
        except (psutil.Error, KeyError):return False

    def alive(self):
        import psutil
        if (self.process is not None and self.process.poll() is None) or self.starting_alive():
            return True
        descriptor = self.descriptor
        if self.endpoint.exists():
            try:
                descriptor = json.loads(self.endpoint.read_text(encoding='utf8'))
            except (OSError, ValueError):
                pass
        if descriptor:
            try:
                p = psutil.Process(descriptor['pid'])
                # Legacy descriptors without a birth time are conservatively alive.
                return p.is_running() and p.status() != psutil.STATUS_ZOMBIE and (
                    'process_created' not in descriptor or abs(p.create_time() - descriptor['process_created']) < .01)
            except psutil.NoSuchProcess:
                return False
            except (psutil.AccessDenied, KeyError):
                return True
        return (self.process is not None and self.process.poll() is None) or self.starting_alive()

    def launch(self, project):
        if self.alive():
            raise RuntimeError(f'{self.backend} 进程仍在；等待安全恢复，不重复启动或强杀')
        self.expected_instance = None
        self.starting = None
        app = sibling_app(self.backend, self.app_dir or None).resolve()
        project = Path(project).resolve()
        if not project.is_file():
            raise FileNotFoundError('重启需要已保存的工程文件')
        self.endpoint.parent.mkdir(parents=True, exist_ok=True)
        command = [str(app)] if app.suffix.lower() == '.exe' else [*_resolve_python_command(app.parent), str(app)]
        command += ['--measured-output', '--ipc-endpoint', str(self.endpoint), '--project', str(project)]
        logs = measured_workspace(project) / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        env = _clean_child_env(self.backend)
        from die_shift_studio.worker_health import dll_directory_reset_context
        with dll_directory_reset_context():
            with (logs / 'RealDataAnalyse-child.log').open('ab') as stream:
                self.process = subprocess.Popen(command, cwd=app.parent, env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        if self.trace:
            self.trace.record('lifecycle', self.endpoint, dict(action='launch', pid=self.process.pid, project=str(project), program=str(app), backend=self.backend))
        return self.process.pid

    def recycle(self, stop=None, timeout=20, *, allow_terminate_idle_child=False):
        """Gracefully shut down a backend instance so the next prepare() launches a clean process."""
        requested = False
        try:
            self.request('app.shutdown', stop=stop, retries=0)
            requested = True
        except (OSError, EOFError, TimeoutError, json.JSONDecodeError, RemoteError):
            requested = False
        if not requested and allow_terminate_idle_child and self.process is not None and self.process.poll() is None:
            if self.owns_descriptor() or not self.endpoint.exists():
                try:
                    from die_shift_studio.worker_health import terminate_process_tree
                    terminate_process_tree(self.process.pid, grace_seconds=0.8, wait_seconds=2.5)
                    try:
                        self.process.wait(timeout=2)
                    except Exception:
                        pass
                    requested = True
                except OSError:
                    requested = False
        if not requested:
            return not self.alive()
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            if not self.alive():
                self.process = None
                self.starting = None
                self.descriptor = None
                self._cached_descriptor = None
                self.expected_instance = None
                return True
            if stop is not None and stop.wait(.2):
                raise InterruptedError(stop_reason(stop))
            elif stop is None:
                time.sleep(.2)
        return False

    def wait_ready(self, stop, timeout=0, progress=None):
        from die_shift_studio.worker_health import STALL_SECONDS
        until = time.monotonic() + (timeout or STALL_SECONDS)
        last = None
        while time.monotonic() < until:
            if stop.is_set():
                raise InterruptedError('已停止等待工程')
            try:
                response = self.request('info', stop=stop, retries=0)
                info = response['result']
                if info.get('ready'):
                    return info
                if info.get('last_error'):
                    raise RemoteError(dict(error=info['last_error']))
                last = '工程仍在准备'
                if progress:
                    task_id = info.get('preparing_task')
                    task = self.request('task.get', {'task_id': task_id}, stop=stop)['result'] if task_id else {}
                    progress(dict(text='工程准备 · ' + str(task.get('message') or '加载图纸 / 评估 / 冻结'), current=task.get('progress', 0), total=100))
            except (OSError, EOFError, TimeoutError, json.JSONDecodeError) as exc:
                last = str(exc)
                if self.process is not None and self.process.poll() is not None:
                    raise ConnectionError(f'程序启动退出 {self.process.returncode}；见RealDataAnalyse-child.log') from exc
                if self.starting and not self.starting_alive():
                    raise ConnectionError('预演软件在准备工程时退出；见RealDataAnalyse-child.log') from exc
            stop.wait(.3)
        raise TimeoutError(f'等待工程ready超时：{last}')

    def wait_task(self, task_id, stop, timeout=0, progress=None, *, batch_poll=False):
        until = time.monotonic() + timeout if timeout else float('inf')
        # A faster bounded cadence is useful for the external backend's
        # package path. Interactive and long-running control commands keep
        # their existing cadence.
        from die_shift_studio.worker_health import STALL_SECONDS
        changed = time.monotonic()
        previous = None
        delay, max_delay = (.025, .12) if batch_poll else (.05, .25)
        while time.monotonic() < until:
            task = self.request('task.get', {'task_id': task_id}, stop=stop)['result']
            signature = (task['status'], task.get('progress'), task.get('message'))
            if signature != previous:
                previous, changed = signature, time.monotonic()
            elif time.monotonic() - changed >= STALL_SECONDS:
                raise TimeoutError(f'后端任务 {task_id} 已 {STALL_SECONDS} 秒无进展，请检查后端资源和进程状态')
            if progress:
                progress(dict(text=str(task.get('message') or task['status']), current=task.get('progress', 0), total=100))
            if task['status'] == 'completed':
                return task['result']
            if task['status'] in ('error', 'cancelled'):
                raise RemoteError(task)
            if stop.wait(delay):
                raise InterruptedError(stop_reason(stop))
            delay = min(max_delay, delay * 1.6)
        raise TimeoutError(f'任务 {task_id} 超时；软件可能仍在安全点前运行')



class BatchPoller:
    """Collect multiple package receipts in one request; the submitters keep their own deadlines."""

    def __init__(self, transport, stop):
        self.transport, self.stop = transport, stop
        self.pending = {}
        self.condition = threading.Condition()
        self.closed = False
        self.error = None

    def __enter__(self):
        self.worker = threading.Thread(target=self.collect, name='rda-receipts', daemon=True)
        self.worker.start()
        return self

    def __exit__(self, *_):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        self.worker.join()

    def wait_task(self, task_id, timeout):
        receipt = Future()
        with self.condition:
            if self.error is not None:
                raise self.error
            self.pending[task_id] = receipt
            self.condition.notify()
        try:
            from die_shift_studio.worker_health import STALL_SECONDS
            deadline = time.monotonic() + (timeout or STALL_SECONDS)
            while not receipt.done():
                if self.stop.is_set():
                    raise InterruptedError(stop_reason(self.stop))
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                wait([receipt], timeout=min(.25, left))
            task = receipt.result()
            if task['status'] != 'completed':
                raise RemoteError(task)
            return task['result']
        except TimeoutError:
            raise TimeoutError(f'任务 {task_id} 超时；软件可能仍在安全点前运行') from None
        finally:
            with self.condition:
                self.pending.pop(task_id, None)

    def collect(self):
        # One observer connection leaves the other named pipe slots available
        # for submissions and cancellation. Wait when no submitted tasks exist.
        try:
            delay = .02
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.pending or self.closed)
                    if self.closed:
                        return
                if self.stop.wait(delay):
                    raise InterruptedError(stop_reason(self.stop))
                with self.condition:
                    keys = [key for key, receipt in self.pending.items() if not receipt.done()]
                if not keys:
                    delay = .02
                    continue
                states = self.transport.request('task.get_many', {'task_ids': keys}, stop=self.stop)['result']
                completed_any = False
                with self.condition:
                    for key in keys:
                        receipt = self.pending.get(key)
                        if receipt is None or receipt.done():
                            continue
                        state = states.get(key)
                        if state is None:
                            raise ValueError(f'任务不存在或历史已过期：{key}')
                        if state['status'] in ('completed', 'error', 'cancelled'):
                            receipt.set_result(state)
                            completed_any = True
                delay = .02 if completed_any else min(.08, delay * 1.5)
        except Exception as exc:
            with self.condition:
                self.error = exc
                for receipt in self.pending.values():
                    if not receipt.done():
                        receipt.set_exception(exc)
