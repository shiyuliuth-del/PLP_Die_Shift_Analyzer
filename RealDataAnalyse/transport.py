"""Bounded local IPC deadlines and installation-local process recovery."""
from concurrent.futures import Future, wait
import atexit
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
BACKEND_DISPLAY_ORDER = (BACKEND_DIE_SHIFT, BACKEND_LAYER, BACKEND_DIE_WARP)
BACKEND_DISPLAY_NAMES = {
    BACKEND_DIE_SHIFT: '[方案一]DieShiftAnalyze',
    BACKEND_LAYER: '[方案二]DieShiftMethod',
    BACKEND_DIE_WARP: '[方案三]DieWarpStudio',
}

_BACKEND_ALIAS_MAP = {
    'dieshiftanalyze': BACKEND_DIE_SHIFT,
    '方案一': BACKEND_DIE_SHIFT,
    'scheme1': BACKEND_DIE_SHIFT,
    '方案一dieshiftanalyze': BACKEND_DIE_SHIFT,
    '[方案一]dieshiftanalyze': BACKEND_DIE_SHIFT,
    '【方案一】dieshiftanalyze': BACKEND_DIE_SHIFT,
    'layercompensation': BACKEND_LAYER,
    'dieshiftmethod': BACKEND_LAYER,
    'dieshiftmethod2': BACKEND_LAYER,
    '方案二': BACKEND_LAYER,
    'scheme2': BACKEND_LAYER,
    '方案二dieshiftmethod': BACKEND_LAYER,
    '[方案二]dieshiftmethod': BACKEND_LAYER,
    '【方案二】dieshiftmethod': BACKEND_LAYER,
    '方案二layercompensation': BACKEND_LAYER,
    '[方案二]layercompensation': BACKEND_LAYER,
    'diewarpstudio': BACKEND_DIE_WARP,
    '方案三': BACKEND_DIE_WARP,
    'scheme3': BACKEND_DIE_WARP,
    '方案三diewarpstudio': BACKEND_DIE_WARP,
    '[方案三]diewarpstudio': BACKEND_DIE_WARP,
    '【方案三】diewarpstudio': BACKEND_DIE_WARP,
}


def match_backend_name(raw):
    """Resolve canonical backend ID from canonical ID, display name, or alias; returns None if unrecognized."""
    if not isinstance(raw, str):
        return None
    if raw in BACKENDS:
        return raw
    cleaned = ''.join(ch for ch in raw.strip() if ch not in ' \t_-').casefold()
    if cleaned in _BACKEND_ALIAS_MAP:
        return _BACKEND_ALIAS_MAP[cleaned]
    stripped = cleaned.replace('[', '').replace(']', '').replace('【', '').replace('】', '')
    return _BACKEND_ALIAS_MAP.get(stripped)


def normalize_backend(backend=None):
    return match_backend_name(backend) or BACKEND_DIE_SHIFT


def backend_display_name(backend=None):
    return BACKEND_DISPLAY_NAMES[normalize_backend(backend)]


def installation():
    return Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[1]


_BACKEND_EXE_STEMS = {
    BACKEND_DIE_SHIFT: ('Die_Shift_Analyze', 'DieShiftAnalyze'),
    BACKEND_DIE_WARP: ('DieWarpStudio',),
    BACKEND_LAYER: ('DieShiftMethod', 'LayerCompensation'),
}

BACKEND_DIR_ENV_VARS = {
    BACKEND_DIE_SHIFT: ('PLP_WF_BACKEND_DIR_DIESHIFT',),
    BACKEND_LAYER: ('PLP_WF_BACKEND_DIR_METHOD',),
    BACKEND_DIE_WARP: ('PLP_WF_BACKEND_DIR_DIEWARP',),
}


def env_backend_dir(backend=BACKEND_DIE_SHIFT):
    """Return an existing backend directory specified via Workbench environment variables, or ''."""
    name = normalize_backend(backend)
    for key in BACKEND_DIR_ENV_VARS.get(name, ()):
        raw = (os.environ.get(key) or '').strip()
        if not raw:
            continue
        try:
            if '\x00' in raw:
                continue
            candidate = Path(raw).expanduser().resolve()
            if candidate.is_dir():
                return str(candidate)
        except (OSError, ValueError):
            continue
    return ''


def _current_version_number():
    try:
        from die_shift_studio import __version__
    except Exception:
        return None
    match = re.fullmatch(r'v(\d+)', str(__version__).strip(), re.IGNORECASE)
    return int(match.group(1)) if match else None


def _backend_script_names(backend):
    if normalize_backend(backend) == BACKEND_LAYER:
        return ('layer_compensation_service.py', 'main.py')
    return ('main.py',)


def _is_elf_file(path):
    """Return True if ``path`` starts with the 4-byte Linux ELF magic header."""
    try:
        with open(path, 'rb') as fp:
            return fp.read(4) == b'\x7fELF'
    except OSError:
        return False


def _is_pe_file(path):
    """Return True if ``path`` starts with the 2-byte Windows PE/MZ header."""
    try:
        with open(path, 'rb') as fp:
            return fp.read(2) == b'MZ'
    except OSError:
        return False


def _is_real_windows_pe(path):
    """Return True only for genuine Windows PE binaries (MZ + valid PE\\0\\0 header)."""
    try:
        st = Path(path).stat()
        if st.st_size < 64:
            return False
        with Path(path).open('rb') as fp:
            hdr = fp.read(64)
            if len(hdr) < 64 or hdr[:2] != b'MZ':
                return False
            pe_off = int.from_bytes(hdr[60:64], 'little')
            if pe_off < 64 or pe_off + 4 > st.st_size:
                return False
            fp.seek(pe_off)
            return fp.read(4) == b'PE\x00\x00'
    except OSError:
        return False


def _ensure_executable(path):
    """Ensure a non-script native binary has POSIX execute permission on Linux/Unix."""
    if os.name == 'nt':
        return
    try:
        p = Path(path)
        if p.is_file() and not _is_pe_file(p) and not os.access(p, os.X_OK):
            mode = p.stat().st_mode
            os.chmod(p, mode | 0o111)
    except OSError:
        pass


def _backend_candidates(backend, frozen):
    backend = normalize_backend(backend)
    stems = _BACKEND_EXE_STEMS[backend]
    if sys.platform == 'win32':
        exes = tuple(item for stem in stems for item in (f'{stem}_V*.exe', f'{stem}.exe'))
    else:
        exes = tuple(item for stem in stems for item in (f'{stem}_V*.exe', f'{stem}.exe', f'{stem}_V*', stem))
    scripts = _backend_script_names(backend)
    return (*exes, *scripts) if frozen else (*scripts, *exes)


def _find_backend_exe(folder, stems, *, prefer_version=None):
    """Find ``<stem>_V<N>[.exe]`` (preferring native ELF on Linux, matching version, highest N, then stem priority)."""
    stem_list = (stems,) if isinstance(stems, str) else tuple(stems)
    is_win = (sys.platform == 'win32')
    specs = []
    for idx, stem in enumerate(stem_list):
        priority = len(stem_list) - idx
        if is_win:
            ver_re = re.compile(rf'^{re.escape(stem)}[_-]?v(\d+)\.exe$', re.IGNORECASE)
            legacy_names = (f'{stem}.exe'.casefold(),)
        else:
            ver_re = re.compile(rf'^{re.escape(stem)}[_-]?v(\d+)(?:\.exe)?$', re.IGNORECASE)
            legacy_names = (stem.casefold(), f'{stem}.exe'.casefold())
        specs.append((priority, ver_re, legacy_names))
    candidates = []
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
        folded = name.casefold()
        for priority, pattern, legacy_names in specs:
            match = pattern.match(name)
            is_legacy = (not match) and (folded in legacy_names)
            if not match and not is_legacy:
                continue
            if is_win:
                native_rank = 1
                extless_pref = 0
            else:
                if _is_real_windows_pe(entry):
                    break
                is_elf = _is_elf_file(entry)
                if not folded.endswith('.exe') and not is_elf and not os.access(entry, os.X_OK):
                    continue
                native_rank = 1 if is_elf else 0
                extless_pref = 0 if folded.endswith('.exe') else 1
            if match:
                ver = int(match.group(1))
                exact = 1 if (prefer_version is not None and ver == prefer_version) else 0
                candidates.append((native_rank, 1, exact, ver, priority, extless_pref, folded, entry))
            else:
                candidates.append((native_rank, 0, 0, -1, priority, extless_pref, folded, entry))
            break
    if candidates:
        candidates.sort(key=lambda item: item[:7], reverse=True)
        return candidates[0][7]
    return None


def _is_dieshift_checkout(folder):
    try:
        return (folder / 'die_shift_studio').is_dir()
    except OSError:
        return False


def _is_realdata_package_dir(folder):
    try:
        return (folder / 'transport.py').is_file() and (folder / 'gui.py').is_file() and not _is_dieshift_checkout(folder)
    except OSError:
        return False


def _unique_existing_dirs(folders):
    result = []
    seen = set()
    for folder in folders:
        try:
            if not folder.is_dir():
                continue
            resolved = folder.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        result.append(folder)
    return result


def _resolve_in_folder(folder, backend, frozen, *, allow_main=True):
    stems = _BACKEND_EXE_STEMS[backend]
    prefer = _current_version_number() if backend == BACKEND_DIE_SHIFT else None
    order = ('exe', 'main') if frozen else ('main', 'exe')
    for kind in order:
        if kind == 'main':
            for script_name in _backend_script_names(backend):
                if script_name == 'main.py' and not allow_main:
                    continue
                app = folder / script_name
                if app.is_file():
                    return app
        else:
            exe = _find_backend_exe(folder, stems, prefer_version=prefer)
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
        ('.venv/bin/python3', '.venv/bin/python', 'venv/bin/python3', 'venv/bin/python')
    )
    for base in roots:
        for rel in rel_paths:
            exe = base / rel
            if exe.is_file():
                return [str(exe)]
    fallback_stub = None
    py_names = ('python', 'python3') if os.name == 'nt' else ('python3', 'python')
    for name in py_names:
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


def _search_roots(folders, backend, frozen, *, block_main_dirs=()):
    blocked = {Path(d).resolve() for d in block_main_dirs if d is not None}
    dirs = _unique_existing_dirs(folders)
    stems = _BACKEND_EXE_STEMS[backend]
    prefer = _current_version_number() if backend == BACKEND_DIE_SHIFT else None

    def _allow_main(folder):
        resolved = folder.resolve()
        if resolved in blocked:
            return False
        if backend == BACKEND_DIE_SHIFT:
            return not _is_realdata_package_dir(folder)
        if _is_dieshift_checkout(folder):
            return False
        return True

    if frozen:
        if sys.platform != 'win32':
            for folder in dirs:
                exe = _find_backend_exe(folder, stems, prefer_version=prefer)
                if exe is not None and _is_elf_file(exe):
                    return exe
        for folder in dirs:
            exe = _find_backend_exe(folder, stems, prefer_version=prefer)
            if exe is not None:
                return exe
        for folder in dirs:
            allow_main = _allow_main(folder)
            for script_name in _backend_script_names(backend):
                if script_name == 'main.py' and not allow_main:
                    continue
                app = folder / script_name
                if app.is_file():
                    return app
        return None
    for folder in dirs:
        app = _resolve_in_folder(folder, backend, frozen, allow_main=_allow_main(folder))
        if app is not None:
            return app
    return None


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
            roots = (base, base / 'dist', base / 'DieWarpStudio', base / 'DieWarpStudio' / 'dist')
            has_sub = (base / 'DieWarpStudio').is_dir()
        elif backend == BACKEND_LAYER:
            roots = (
                base,
                base / 'dist',
                base / 'DieShiftMethod',
                base / 'DieShiftMethod' / 'dist',
                base / 'DieShiftMethod2',
                base / 'DieShiftMethod2' / 'RE_gds_analysis',
                base / 'DieShiftMethod2' / 'RE_gds_analysis' / 'dist',
                base / 'RE_gds_analysis',
                base / 'RE_gds_analysis' / 'dist',
                base / 'LayerCompensation',
                base / 'LayerCompensation' / 'dist',
            )
            has_sub = any(
                (base / sub).is_dir()
                for sub in ('DieShiftMethod', 'DieShiftMethod2', 'RE_gds_analysis', 'LayerCompensation')
            )
        else:
            roots = (
                base,
                base / 'dist',
                base / 'DieShiftAnalyze',
                base / 'DieShiftAnalyze' / 'dist',
            )
            has_sub = (base / 'DieShiftAnalyze').is_dir() and not _is_dieshift_checkout(base)
        app = _search_roots(roots, backend, frozen, block_main_dirs=(base,) if has_sub else ())
        if app is not None:
            return app
        raise FileNotFoundError(f'在所选目录中未找到 {backend_display_name(backend)} 程序（需要 {" / ".join(names)}）：{base}')
    env_dir = env_backend_dir(backend)
    if env_dir:
        try:
            return resolve_app(backend, env_dir)
        except FileNotFoundError:
            pass
    root = installation()
    if backend == BACKEND_LAYER:
        roots = (
            root,
            root / 'dist',
            root / 'DieShiftMethod',
            root / 'DieShiftMethod' / 'dist',
            root.parent / 'DieShiftMethod',
            root.parent / 'DieShiftMethod' / 'dist',
            root / 'DieShiftMethod2',
            root.parent / 'DieShiftMethod2',
            root / 'DieShiftMethod2' / 'RE_gds_analysis',
            root / 'DieShiftMethod2' / 'RE_gds_analysis' / 'dist',
            root.parent / 'DieShiftMethod2' / 'RE_gds_analysis',
            root.parent / 'DieShiftMethod2' / 'RE_gds_analysis' / 'dist',
            root / 'LayerCompensation',
            root / 'LayerCompensation' / 'dist',
            root.parent / 'LayerCompensation',
            root.parent / 'LayerCompensation' / 'dist',
        )
        app = _search_roots(roots, backend, frozen, block_main_dirs=(root,))
        if app is not None:
            return app
        raise FileNotFoundError(f'未找到 {backend_display_name(backend)} 程序（需要 {" / ".join(names)}）；请点击「选择程序目录」手动指定所在目录')
    if backend == BACKEND_DIE_WARP:
        roots = (
            root,
            root / 'dist',
            root / 'DieWarpStudio',
            root / 'DieWarpStudio' / 'dist',
            root.parent / 'DieWarpStudio',
            root.parent / 'DieWarpStudio' / 'dist',
        )
        app = _search_roots(roots, backend, frozen, block_main_dirs=(root,))
        if app is not None:
            return app
        raise FileNotFoundError(f'未找到 {backend_display_name(backend)} 程序；请点击「选择程序目录」手动指定 {backend_display_name(backend)} 所在目录')
    roots = (
        root,
        root / 'dist',
        root / 'DieShiftAnalyze',
        root / 'DieShiftAnalyze' / 'dist',
        root.parent / 'DieShiftAnalyze',
        root.parent / 'DieShiftAnalyze' / 'dist',
    )
    block_root = (
        (root,)
        if (not _is_dieshift_checkout(root) and (
            _is_realdata_package_dir(root)
            or (root / 'DieShiftAnalyze').is_dir()
            or (root.parent / 'DieShiftAnalyze').is_dir()
        ))
        else ()
    )
    app = _search_roots(roots, backend, frozen, block_main_dirs=block_root)
    if app is not None:
        return app
    raise FileNotFoundError(f'未找到 {backend_display_name(backend)} 程序（需要 {" / ".join(names)}）；请点击「选择程序目录」手动指定 {backend_display_name(backend)} 所在目录')


def sibling_app(backend=BACKEND_DIE_SHIFT, app_dir=None):
    return resolve_app(backend, app_dir)


def default_endpoint(backend=BACKEND_DIE_SHIFT):
    name = normalize_backend(backend)
    return Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local' / 'state')) / name / 'ipc' / 'endpoint.json'


class RemoteError(RuntimeError):
    def __init__(self, response):
        if isinstance(response, dict):
            self.response = response
        else:
            self.response = {'error': {'type': 'RemoteError', 'message': str(response)}}
        raw_err = self.response.get('error')
        if isinstance(raw_err, dict):
            error = raw_err
        elif raw_err:
            error = {'type': 'RemoteError', 'message': str(raw_err)}
        else:
            error = {}
        self.kind = error.get('type') or 'RemoteError'
        detail = error.get('message') or self.response.get('message') or self.response.get('status') or '服务没有返回详细原因'
        identity = self.response.get('task_id') or self.response.get('id')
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


def _show_backend_gui_override():
    return str(os.environ.get('RDA_SHOW_BACKEND_GUI', '')).strip().lower() in ('1', 'true', 'yes', 'on')


_WORKBENCH_SESSION_ENV_VARS = (
    'PLP_WF_HEADLESS', 'DSA_HEADLESS', 'DIE_SHIFT_HEADLESS', 'RDA_HEADLESS', 'REALDATA_HEADLESS',
    'PLP_WF_STARTUP_CONFIG', 'REALDATA_CONFIG_PATH',
    'PLP_WF_STATUS_FILE', 'PLP_WF_RESULT_FILE',
    'PLP_WF_CANCEL_FILE', 'REALDATA_CANCEL_FILE', 'DSA_CANCEL_FILE',
    'REALDATA_LOG_PATH', 'DSA_LOG_PATH',
)


def _clean_child_env(backend, *, workers=0, memory_mb=0):
    """Build an isolated child environment free of parent PyInstaller _MEIPASS and Workbench session leakage."""
    from die_shift_studio.resources import effective_resource_quota
    from die_shift_studio.worker_health import clean_pyinstaller_env
    backend = normalize_backend(backend)
    frozen = bool(getattr(sys, 'frozen', False))
    extra_pop = list(_WORKBENCH_SESSION_ENV_VARS)
    if backend != BACKEND_DIE_SHIFT or frozen:
        extra_pop.append('PYTHONPATH')
    env = clean_pyinstaller_env(os.environ, extra_pop=tuple(extra_pop))
    eff_w, eff_mb = effective_resource_quota(workers=workers, memory_mb=memory_mb)
    if eff_w:
        env['PLP_WF_WORKERS'] = str(int(eff_w))
    if eff_mb:
        env['PLP_WF_MEMORY_LIMIT_GB'] = f'{int(eff_mb) / 1024.0:.12g}'
    no_display = (
        sys.platform != 'win32'
        and not (env.get('DISPLAY') or '').strip()
        and not (env.get('WAYLAND_DISPLAY') or '').strip()
    )
    if _show_backend_gui_override():
        env.pop('RDA_HIDDEN_BACKEND', None)
        if no_display and backend in (BACKEND_DIE_SHIFT, BACKEND_DIE_WARP):
            env.setdefault('QT_QPA_PLATFORM', 'offscreen')
    else:
        env['RDA_HIDDEN_BACKEND'] = '1'
        if sys.platform != 'win32' and backend in (BACKEND_DIE_SHIFT, BACKEND_DIE_WARP):
            env['QT_QPA_PLATFORM'] = 'offscreen'
    return env


def _windows_hidden_startupinfo(backend):
    """Build a Windows STARTUPINFO so launched backend processes start hidden/minimized without stealing focus."""
    if os.name != 'nt' or _show_backend_gui_override():
        return None
    si_cls = getattr(subprocess, 'STARTUPINFO', None)
    flag = getattr(subprocess, 'STARTF_USESHOWWINDOW', 0)
    if si_cls is None or not flag:
        return None
    si = si_cls()
    si.dwFlags |= flag
    # SW_HIDE (0) for pure headless/console backends; SW_SHOWMINNOACTIVE (7) for GUI backends
    # so even legacy builds that ignore RDA_HIDDEN_BACKEND start minimized without stealing focus.
    si.wShowWindow = 0 if normalize_backend(backend) == BACKEND_LAYER else 7
    return si


_WIN32_USER32_CACHE = None


def _get_win32_user32():
    """Return a private typed ctypes.WinDLL('user32') handle with explicit 32/64-bit Win32 signatures."""
    global _WIN32_USER32_CACHE
    if _WIN32_USER32_CACHE is not None:
        return _WIN32_USER32_CACHE
    import ctypes
    from ctypes import wintypes
    dll = ctypes.WinDLL('user32', use_last_error=True)
    wnd_enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    dll.EnumWindows.argtypes = [wnd_enum_proc, wintypes.LPARAM]
    dll.EnumWindows.restype = wintypes.BOOL
    dll.IsWindowVisible.argtypes = [wintypes.HWND]
    dll.IsWindowVisible.restype = wintypes.BOOL
    dll.IsIconic.argtypes = [wintypes.HWND]
    dll.IsIconic.restype = wintypes.BOOL
    dll.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    dll.GetWindowThreadProcessId.restype = wintypes.DWORD
    dll.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]
    dll.SetWindowPos.restype = wintypes.BOOL
    dll.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
    dll.ShowWindowAsync.restype = wintypes.BOOL
    _WIN32_USER32_CACHE = (dll, wnd_enum_proc, wintypes.DWORD)
    return _WIN32_USER32_CACHE


def _lower_backend_windows_win32(target_pids, user32=None):
    """Minimize without activating and push visible top-level windows of target_pids to HWND_BOTTOM."""
    own_pid = os.getpid()
    pids = {int(p) for p in target_pids if p and int(p) != own_pid}
    if not pids:
        return []
    import ctypes
    native_win32 = user32 is None
    if native_win32:
        if sys.platform != 'win32':
            return []
        user32, wnd_enum_proc, dword_type = _get_win32_user32()
    else:
        wnd_enum_proc = None
        dword_type = ctypes.c_ulong
    SW_SHOWMINNOACTIVE = 7
    HWND_BOTTOM = 1
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOACTIVATE = 0x0010
    SWP_ASYNCWINDOWPOS = 0x4000
    flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS
    handled = []

    def _visit(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return 1
            pid_val = dword_type(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
            if int(pid_val.value) not in pids:
                return 1
            user32.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, flags)
            if not user32.IsIconic(hwnd):
                user32.ShowWindowAsync(hwnd, SW_SHOWMINNOACTIVE)
            handled.append(int(hwnd))
        except Exception:
            pass
        return 1

    if native_win32 and wnd_enum_proc is not None:
        user32.EnumWindows(wnd_enum_proc(_visit), 0)
    else:
        user32.EnumWindows(_visit, 0)
    return handled


def _fresh_endpoint_pid(endpoint_path, launch_wall_ts, root_pid):
    """Return descriptor PID only when endpoint.json was freshly created by this launch (prevents stale PID reuse)."""
    try:
        st = endpoint_path.stat()
    except OSError:
        return None
    if st.st_mtime < launch_wall_ts - 1.0:
        return None
    try:
        desc = json.loads(endpoint_path.read_text(encoding='utf8'))
    except (OSError, ValueError):
        return None
    if not isinstance(desc, dict):
        return None
    try:
        dpid = int(desc.get('pid') or 0)
    except (TypeError, ValueError):
        return None
    if dpid <= 0 or dpid == os.getpid():
        return None
    if dpid == int(root_pid):
        return dpid
    raw_birth = desc.get('process_created')
    if raw_birth is None:
        return None
    try:
        birth = float(raw_birth)
    except (TypeError, ValueError):
        return None
    if birth < launch_wall_ts - 5.0:
        return None
    actual_birth = _proc_create_time(dpid)
    if actual_birth is None or abs(actual_birth - birth) > 0.1:
        return None
    return dpid


def _suppress_backend_foreground_win32(proc, endpoint, backend, *, launch_wall_ts=None, max_seconds=45.0, settle_seconds=2.5):
    """On Windows, keep any visible GUI window of a newly launched backend minimized and behind RealDataAnalyse."""
    if sys.platform != 'win32' or _show_backend_gui_override():
        return
    if normalize_backend(backend) == BACKEND_LAYER:
        return
    root_pid = getattr(proc, 'pid', None)
    if not root_pid:
        return
    ep = Path(endpoint)
    started_wall = time.time() if launch_wall_ts is None else float(launch_wall_ts)

    def _watch():
        import psutil
        start_mono = time.monotonic()
        deadline = start_mono + max_seconds
        first_seen = None
        endpoint_ready_at = None
        while time.monotonic() < deadline:
            pids = set()
            if proc.poll() is None:
                pids.add(int(root_pid))
                try:
                    parent = psutil.Process(int(root_pid))
                    for child in parent.children(recursive=True):
                        pids.add(int(child.pid))
                except Exception:
                    pass
            fresh_pid = _fresh_endpoint_pid(ep, started_wall, root_pid)
            if fresh_pid is not None:
                pids.add(fresh_pid)
                if endpoint_ready_at is None:
                    endpoint_ready_at = time.monotonic()
            if not pids:
                break
            try:
                found = _lower_backend_windows_win32(pids)
            except Exception:
                found = []
            now = time.monotonic()
            if found:
                if first_seen is None:
                    first_seen = now
                elif now - first_seen >= settle_seconds:
                    break
            elif first_seen is not None and now - first_seen >= settle_seconds:
                break
            elif endpoint_ready_at is not None and now - endpoint_ready_at >= 2.0:
                # Backend IPC is up and no visible window appeared (e.g., hidden Scheme 1).
                break
            time.sleep(0.08 if now - start_mono < 5.0 else 0.25)

    threading.Thread(target=_watch, name=f'rda-bg-window-{root_pid}', daemon=True).start()


class _LinkedBackendRecord:
    """Tracks a linked backend process tree (DieShiftAnalyze / DieWarpStudio / LayerCompensation) for clean shutdown."""

    def __init__(self, backend, endpoint, app_dir='', process=None, pid=None, create_time=None,
                 descriptor_pid=None, descriptor_created=None, instance_id=None, launched_by_us=True):
        self.backend = normalize_backend(backend)
        self.endpoint = Path(endpoint).resolve()
        self.app_dir = app_dir or ''
        self.process = process
        self.pid = int(pid) if pid else None
        self.create_time = float(create_time) if create_time is not None else None
        self.descriptor_pid = int(descriptor_pid) if descriptor_pid else None
        self.descriptor_created = float(descriptor_created) if descriptor_created is not None else None
        self.instance_id = instance_id or None
        self.launched_by_us = bool(launched_by_us)


_LINKED_LOCK = threading.Lock()
_LINKED_BACKENDS = []


def _proc_create_time(pid):
    if not pid:
        return None
    try:
        import psutil
        p = psutil.Process(int(pid))
        if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
            return float(p.create_time())
    except Exception:
        pass
    return None


def _refresh_linked_atexit():
    try:
        atexit.unregister(_atexit_shutdown_linked_backends)
    except Exception:
        pass
    atexit.register(_atexit_shutdown_linked_backends)


def _atexit_shutdown_linked_backends():
    try:
        shutdown_linked_backends(graceful_timeout=5.0, force_timeout=2.0)
    except Exception:
        pass


def _pid_in_tree(pid, root_pid):
    if not pid or not root_pid:
        return False
    if int(pid) == int(root_pid):
        return True
    try:
        import psutil
        cur = psutil.Process(int(pid))
        for _ in range(4):
            cur = cur.parent()
            if cur is None:
                return False
            if cur.pid == int(root_pid):
                return True
    except Exception:
        return False
    return False


def _record_matches_transport(rec, transport):
    proc = getattr(transport, 'process', None)
    if proc is not None:
        if rec.process is proc:
            return True
        if rec.pid is not None:
            if rec.pid != proc.pid:
                return False
            pbirth = _proc_create_time(proc.pid)
            if pbirth is not None and rec.create_time is not None:
                return abs(rec.create_time - pbirth) <= 0.05
            return True
    desc = getattr(transport, 'descriptor', None) or {}
    inst = desc.get('instance_id') or getattr(transport, 'expected_instance', None)
    if inst and rec.instance_id:
        return inst == rec.instance_id
    dpid = desc.get('pid')
    if dpid and rec.descriptor_pid:
        if int(dpid) != rec.descriptor_pid:
            return False
        dbirth = desc.get('process_created')
        if dbirth is not None and rec.descriptor_created is not None:
            return abs(float(dbirth) - rec.descriptor_created) <= 0.05
        return True
    # Only bind by endpoint when the record has not yet learned its descriptor/instance identity,
    # AND (if rec.pid is known) the descriptor belongs to rec.pid's process tree.
    if rec.descriptor_pid is None and rec.instance_id is None and rec.endpoint == Path(transport.endpoint).resolve():
        if rec.pid is None:
            return proc is None
        if dpid:
            return _pid_in_tree(dpid, rec.pid)
        return proc is None
    return False


def register_linked_backend(transport, *, launched=True, info=None, boot_pid=None, boot_birth=None):
    """Register any linked backend (DieShiftAnalyze / DieWarpStudio / LayerCompensation) so RealDataAnalyse closes it cleanly on exit."""
    if transport is None or not isinstance(getattr(transport, 'endpoint', None), (str, os.PathLike)):
        return None
    backend = normalize_backend(getattr(transport, 'backend', None))
    proc = getattr(transport, 'process', None)
    pid = proc.pid if proc is not None else (int(boot_pid) if boot_pid else None)
    birth = _proc_create_time(pid) if (proc is not None and pid) else (float(boot_birth) if boot_birth is not None else None)
    if pid is not None and birth is None and (proc is None or proc.poll() is not None):
        pid = None
    desc = getattr(transport, 'descriptor', None) or {}
    dpid = desc.get('pid')
    dbirth = desc.get('process_created')
    if dpid and dbirth is None:
        dbirth = _proc_create_time(dpid)
    if dpid is not None and dbirth is None:
        dpid = None
    inst_id = (info or {}).get('instance_id') or desc.get('instance_id') or getattr(transport, 'expected_instance', None)
    endpoint = Path(transport.endpoint).resolve()
    if pid is None and dpid is None and inst_id is None:
        return None
    with _LINKED_LOCK:
        for rec in _LINKED_BACKENDS:
            same_proc = proc is not None and (rec.process is proc or (
                rec.pid is not None and rec.pid == pid and (
                    birth is None or rec.create_time is None or abs(rec.create_time - birth) <= 0.05
                )
            ))
            same_boot = proc is None and pid is not None and rec.pid == pid and (
                birth is None or rec.create_time is None or abs(rec.create_time - birth) <= 0.05
            )
            same_desc = dpid is not None and rec.descriptor_pid == int(dpid) and (
                dbirth is None or rec.descriptor_created is None or abs(rec.descriptor_created - float(dbirth)) <= 0.05
            )
            same_inst = inst_id is not None and rec.instance_id == inst_id
            if same_proc or same_boot or same_desc or same_inst:
                if proc is not None:
                    rec.process = proc
                if pid is not None and birth is not None:
                    rec.pid = int(pid)
                    rec.create_time = float(birth)
                if dpid is not None and dbirth is not None:
                    rec.descriptor_pid = int(dpid)
                    rec.descriptor_created = float(dbirth)
                if inst_id:
                    rec.instance_id = inst_id
                if launched:
                    rec.launched_by_us = True
                _refresh_linked_atexit()
                return rec
        rec = _LinkedBackendRecord(
            backend=backend,
            endpoint=endpoint,
            app_dir=getattr(transport, 'app_dir', '') or '',
            process=proc,
            pid=pid,
            create_time=birth,
            descriptor_pid=dpid,
            descriptor_created=dbirth,
            instance_id=inst_id,
            launched_by_us=launched,
        )
        _LINKED_BACKENDS.append(rec)
        _refresh_linked_atexit()
        return rec


def update_linked_backend(transport, info=None):
    """Refresh descriptor PID / instance_id on an already-tracked linked backend record."""
    if transport is None or not isinstance(getattr(transport, 'endpoint', None), (str, os.PathLike)):
        return False
    desc = getattr(transport, 'descriptor', None) or {}
    dpid = desc.get('pid')
    dbirth = desc.get('process_created')
    if dpid and dbirth is None:
        dbirth = _proc_create_time(dpid)
    if dpid is not None and dbirth is None:
        dpid = None
    inst_id = (info or {}).get('instance_id') or desc.get('instance_id') or getattr(transport, 'expected_instance', None)
    with _LINKED_LOCK:
        for rec in _LINKED_BACKENDS:
            if _record_matches_transport(rec, transport):
                if transport.process is not None and rec.process is None:
                    pbirth = _proc_create_time(transport.process.pid)
                    if pbirth is not None or transport.process.poll() is None:
                        rec.process = transport.process
                        rec.pid = transport.process.pid
                        if pbirth is not None:
                            rec.create_time = pbirth
                if dpid is not None and dbirth is not None:
                    rec.descriptor_pid = int(dpid)
                    rec.descriptor_created = float(dbirth)
                if inst_id:
                    rec.instance_id = inst_id
                return True
    return False


def _orphaned_linked_backend_root(endpoint, dpid):
    """If dpid is a dedicated --measured-output linked backend whose launcher is dead/us, return (root_pid, root_birth)."""
    name = Path(endpoint).name
    if not (name.startswith('endpoint-project-') or name.startswith('endpoint-plan-')):
        return None
    if not dpid:
        return None
    try:
        import psutil
        proc = psutil.Process(int(dpid))
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return None
        args = proc.cmdline() or []
        if '--measured-output' not in args or '--ipc-endpoint' not in args:
            return None
        try:
            ep_idx = args.index('--ipc-endpoint') + 1
            if Path(args[ep_idx]).resolve() != Path(endpoint).resolve():
                return None
        except (IndexError, OSError):
            return None
        # Walk up past a PyInstaller --onefile bootloader (same non-python executable)
        # while checking for a live RealDataAnalyse launcher BEFORE climbing so source
        # python3 -> python3 launches never mistake another RealDataAnalyse for a bootloader.
        self_pid = os.getpid()
        cur = proc
        cur_name = (proc.name() or '').casefold()
        try:
            cur_exe = os.path.normcase(os.path.normpath(proc.exe()))
        except Exception:
            cur_exe = ''
        is_python_proc = cur_name.startswith(('python', 'py.exe', 'pyw.exe'))
        for _ in range(3):
            parent = cur.parent()
            if parent is None:
                return (cur.pid, float(cur.create_time()))
            if parent.pid == self_pid:
                return (cur.pid, float(cur.create_time()))
            if not parent.is_running() or parent.status() == psutil.STATUS_ZOMBIE:
                return (cur.pid, float(cur.create_time()))
            pname = (parent.name() or '').casefold()
            pcmd = ' '.join(parent.cmdline() or ()).casefold()
            if 'realdataanalyse' in pname or 'realdataanalyse' in pcmd:
                return None
            if not is_python_proc and pname == cur_name:
                try:
                    pexe = os.path.normcase(os.path.normpath(parent.exe()))
                except Exception:
                    pexe = cur_exe
                if not cur_exe or pexe == cur_exe:
                    cur = parent
                    continue
            return (cur.pid, float(cur.create_time()))
        return (cur.pid, float(cur.create_time()))
    except Exception:
        return None


_orphaned_linked_diewarp_root = _orphaned_linked_backend_root


def adopt_linked_backend(transport, info=None):
    """Update tracked backend metadata, or adopt an orphaned dedicated --measured-output instance."""
    if transport is None or not isinstance(getattr(transport, 'endpoint', None), (str, os.PathLike)):
        return False
    if update_linked_backend(transport, info):
        return True
    if getattr(transport, 'process', None) is not None:
        register_linked_backend(transport, launched=True, info=info)
        return True
    desc = getattr(transport, 'descriptor', None) or {}
    if not desc and Path(transport.endpoint).is_file():
        try:
            desc = json.loads(Path(transport.endpoint).read_text(encoding='utf8'))
            transport.descriptor = desc
        except (OSError, ValueError):
            desc = {}
    dpid = desc.get('pid') or (transport.starting[0] if getattr(transport, 'starting', None) else None)
    root = _orphaned_linked_backend_root(transport.endpoint, dpid)
    if root is not None:
        boot_pid, boot_birth = root
        register_linked_backend(transport, launched=False, info=info, boot_pid=boot_pid, boot_birth=boot_birth)
        return True
    return False


def unregister_linked_backend(transport):
    """Remove a backend record once its process is confirmed dead (e.g. after recycle)."""
    if transport is None or not isinstance(getattr(transport, 'endpoint', None), (str, os.PathLike)):
        return
    with _LINKED_LOCK:
        _LINKED_BACKENDS[:] = [rec for rec in _LINKED_BACKENDS if not _record_matches_transport(rec, transport)]


def detach_linked_backends():
    """Detach all tracked linked backends and disarm the atexit shutdown hook (for --keep-backends)."""
    with _LINKED_LOCK:
        count = len(_LINKED_BACKENDS)
        _LINKED_BACKENDS.clear()
    try:
        atexit.unregister(_atexit_shutdown_linked_backends)
    except Exception:
        pass
    return count


def has_linked_backends():
    with _LINKED_LOCK:
        return bool(_LINKED_BACKENDS)


def linked_backend_names(*, display=False):
    """Return ordered unique names of currently tracked linked backends."""
    with _LINKED_LOCK:
        names = list(dict.fromkeys(rec.backend for rec in _LINKED_BACKENDS))
    return [backend_display_name(name) for name in names] if display else names


def _refresh_record_descriptor(rec):
    if not rec.endpoint.is_file():
        return
    try:
        desc = json.loads(rec.endpoint.read_text(encoding='utf8'))
    except (OSError, ValueError):
        return
    dpid = desc.get('pid')
    if not dpid:
        return
    # Only bind a descriptor that matches our instance_id or belongs to our spawned process tree.
    if rec.instance_id and desc.get('instance_id') and desc.get('instance_id') != rec.instance_id:
        return
    if rec.descriptor_pid is None:
        if rec.pid is not None:
            try:
                import psutil
                cur = psutil.Process(int(dpid))
                matched = (cur.pid == rec.pid)
                for _ in range(3):
                    if matched:
                        break
                    cur = cur.parent()
                    if cur is None:
                        break
                    if cur.pid == rec.pid:
                        matched = True
                if not matched:
                    return
            except Exception:
                return
        rec.descriptor_pid = int(dpid)
        if 'process_created' in desc:
            rec.descriptor_created = float(desc['process_created'])
        else:
            rec.descriptor_created = _proc_create_time(dpid)
    if not rec.instance_id and desc.get('instance_id'):
        rec.instance_id = desc.get('instance_id')


def _pid_still_alive(pid, birth, birth_tol=0.05):
    if not pid or int(pid) == os.getpid() or birth is None:
        return False
    try:
        import psutil
        p = psutil.Process(int(pid))
        if not p.is_running() or p.status() == psutil.STATUS_ZOMBIE:
            return False
        if abs(p.create_time() - float(birth)) > birth_tol:
            return False
        return True
    except Exception:
        return False


def _record_live_pids(rec, tracked_descendants):
    """Return {pid: create_time} of all currently live processes belonging to rec (including orphans)."""
    from die_shift_studio.worker_health import snapshot_process_tree
    roots = []
    proc_exited = rec.process is not None and rec.process.poll() is not None
    if rec.pid and not proc_exited:
        if rec.create_time is None and rec.process is not None:
            rec.create_time = _proc_create_time(rec.pid)
        if _pid_still_alive(rec.pid, rec.create_time):
            roots.append(rec.pid)
            tracked_descendants.setdefault(rec.pid, rec.create_time)
    if rec.descriptor_pid and _pid_still_alive(rec.descriptor_pid, rec.descriptor_created):
        roots.append(rec.descriptor_pid)
        tracked_descendants.setdefault(rec.descriptor_pid, rec.descriptor_created)
    if roots:
        snap = snapshot_process_tree(roots)
        for p, bt in snap.items():
            tracked_descendants.setdefault(p, bt)
    live = {}
    for p, bt in list(tracked_descendants.items()):
        if _pid_still_alive(p, bt):
            live[p] = bt
    return live


def shutdown_linked_backends(*, graceful_timeout=10.0, force_timeout=3.0, log=None):
    """Synchronously close all linked backend instances (DieShiftAnalyze / DieWarpStudio / LayerCompensation) with zero residuals."""
    from die_shift_studio.worker_health import is_lock_held, terminate_tracked_pids

    with _LINKED_LOCK:
        records = list(_LINKED_BACKENDS)
        _LINKED_BACKENDS.clear()

    summary = dict(total=len(records), graceful=0, forced=0, skipped=0, remaining=0)
    if not records:
        return summary

    active = []
    for rec in records:
        _refresh_record_descriptor(rec)
        tracked = {}
        live = _record_live_pids(rec, tracked)
        if not live:
            if rec.process is not None and rec.process.poll() is None:
                try:
                    rec.process.wait(timeout=0.2)
                except Exception:
                    pass
            summary['graceful'] += 1
            continue
        # Never disturb an active batch currently owned by another running RealDataAnalyse process.
        if is_lock_held(str(rec.endpoint) + '.batch-run'):
            if log:
                log(f'跳过关闭 {backend_display_name(rec.backend)}（{rec.endpoint.name}）：检测到其他客户端正在执行批次')
            summary['skipped'] += 1
            continue
        active.append((rec, tracked))

    if not active:
        return summary

    any_ipc_sent = False
    to_wait = []
    for rec, tracked in active:
        if log:
            log(f'正在同步关闭联动 {backend_display_name(rec.backend)}（PID={rec.descriptor_pid or rec.pid}）')
        # Only send IPC if endpoint has been positively bound to this record (never signal a foreign instance).
        if not rec.endpoint.is_file() or (rec.descriptor_pid is None and rec.instance_id is None):
            to_wait.append((rec, tracked))
            continue
        t = Transport(rec.endpoint, timeout=2.5, expected_instance=rec.instance_id,
                      backend=rec.backend, app_dir=rec.app_dir)
        info = None
        try:
            info = t.request('info', retries=0)['result']
        except Exception:
            info = None
        if info is not None:
            if rec.instance_id and info.get('instance_id') and info.get('instance_id') != rec.instance_id:
                to_wait.append((rec, tracked))
                continue
            if not rec.instance_id and rec.descriptor_pid is not None:
                if (t.descriptor or {}).get('pid') != rec.descriptor_pid:
                    to_wait.append((rec, tracked))
                    continue
            if info.get('batch') or info.get('running') or info.get('sealing_tasks'):
                if not rec.launched_by_us:
                    if log:
                        log(f'跳过关闭接管实例 {backend_display_name(rec.backend)}（{rec.endpoint.name}）：检测到正在执行活动任务')
                    summary['skipped'] += 1
                    continue
                try:
                    t.request('compute.cancel', retries=0)
                    time.sleep(0.2)
                except Exception:
                    pass
        elif not rec.instance_id and rec.descriptor_pid is not None:
            try:
                disk_desc = t.read_descriptor()
                if disk_desc.get('pid') != rec.descriptor_pid:
                    to_wait.append((rec, tracked))
                    continue
            except Exception:
                to_wait.append((rec, tracked))
                continue
        try:
            t.request('app.shutdown', retries=0)
            any_ipc_sent = True
        except (EOFError, ConnectionResetError, BrokenPipeError):
            # Server may close the socket immediately upon accepting app.shutdown.
            any_ipc_sent = True
        except Exception:
            if info is not None and not rec.endpoint.is_file():
                any_ipc_sent = True
        to_wait.append((rec, tracked))

    if not to_wait:
        return summary

    # Wait for graceful exit of BOTH inner Python and PyInstaller bootloader + worker children.
    wait_budget = float(graceful_timeout) if any_ipc_sent else min(0.5, float(graceful_timeout))
    deadline = time.monotonic() + max(0.0, wait_budget)
    while time.monotonic() < deadline:
        still_any = False
        for rec, tracked in to_wait:
            if _record_live_pids(rec, tracked):
                still_any = True
        if not still_any:
            break
        time.sleep(0.1)

    # Guarantee zero residual processes: force-terminate any surviving roots or orphaned descendants.
    for rec, tracked in to_wait:
        live = _record_live_pids(rec, tracked)
        if not live:
            summary['graceful'] += 1
        else:
            if log:
                log(f'联动 {backend_display_name(rec.backend)} 未在宽限期内完全退出，正在强制清理残留进程树（{sorted(live)}）')
            terminate_tracked_pids(live, grace_seconds=0.8, wait_seconds=force_timeout)
            if rec.process is not None and rec.process.poll() is None:
                try:
                    rec.process.kill()
                except OSError:
                    pass
            summary['forced'] += 1
        if rec.process is not None:
            try:
                rec.process.wait(timeout=1.5)
            except Exception:
                pass
        leftover = _record_live_pids(rec, tracked)
        summary['remaining'] += len(leftover)
        # Remove stale endpoint descriptor only if it positively belonged to our now-dead instance.
        if not leftover and rec.endpoint.is_file():
            try:
                desc = json.loads(rec.endpoint.read_text(encoding='utf8'))
                desc_inst = desc.get('instance_id')
                same_inst = rec.instance_id is not None and desc_inst == rec.instance_id
                no_inst_conflict = not (rec.instance_id and desc_inst and desc_inst != rec.instance_id)
                same_dpid = (
                    rec.descriptor_pid is not None
                    and desc.get('pid') == rec.descriptor_pid
                    and rec.descriptor_created is not None
                    and 'process_created' in desc
                    and abs(float(desc['process_created']) - rec.descriptor_created) <= 0.05
                )
                if same_inst or (same_dpid and no_inst_conflict):
                    rec.endpoint.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
    return summary


class Transport:
    def __init__(self, endpoint, timeout=15, capacity=128, trace=None, expected_instance=None,
                 backend=BACKEND_DIE_SHIFT, app_dir=None, workers=0, memory_mb=0):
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
        self.workers = int(workers) if (workers and not isinstance(workers, bool) and int(workers) > 0) else 0
        self.memory_mb = int(memory_mb) if (memory_mb and not isinstance(memory_mb, bool) and int(memory_mb) > 0) else 0

    def read_descriptor(self):
        st = self.endpoint.stat()
        stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        cached = self._cached_descriptor
        if cached is not None and cached[0] == stamp:
            return cached[1]
        descriptor = json.loads(self.endpoint.read_text(encoding='utf8'))
        self._cached_descriptor = stamp, descriptor
        return descriptor

    def _rpc(self, command, args=None, request_id=None, *, timeout=None, stop=None):
        eff_timeout = self.timeout if timeout is None else max(0.1, float(timeout))
        # Client() authentication itself has no timeout. Bound it too; stuck
        # daemon workers are capped and never keep GUI shutdown alive.
        if stop is None:
            if not self.slots.acquire(timeout=eff_timeout):
                raise TimeoutError('IPC连接槽已耗尽；服务可能无响应')
        else:
            slot_deadline = time.monotonic() + eff_timeout
            acquired = False
            while True:
                if stop.is_set():
                    raise InterruptedError(stop_reason(stop))
                rem = slot_deadline - time.monotonic()
                if rem <= 0:
                    break
                if self.slots.acquire(timeout=min(0.25, rem)):
                    acquired = True
                    break
            if not acquired:
                raise TimeoutError('IPC连接槽已耗尽；服务可能无响应')
        request_id = request_id or uuid.uuid4().hex
        result = queue.Queue(maxsize=1)
        def invoke():
            try:
                descriptor = self.read_descriptor()
                if self.expected_instance and descriptor.get('instance_id') != self.expected_instance:
                    raise RuntimeError('IPC实例已更换，请重新连接；未向新实例发送指令')
                self.descriptor = descriptor
                update_linked_backend(self)
                if self.trace:
                    self.trace.record('send', self.endpoint, dict(id=request_id, command=command, args=args or {}, instance=descriptor.get('instance_id')))
                response = call(self.endpoint, command, args, eff_timeout, request_id, descriptor)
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
        if stop is None:
            try:
                ok, value = result.get(timeout=eff_timeout + .5)
            except queue.Empty:
                raise TimeoutError('IPC连接、认证或响应超时') from None
        else:
            deadline = time.monotonic() + eff_timeout + .5
            while True:
                if stop.is_set():
                    raise InterruptedError(stop_reason(stop))
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError('IPC连接、认证或响应超时') from None
                try:
                    ok, value = result.get(timeout=min(0.25, rem))
                    break
                except queue.Empty:
                    continue
        if not ok:
            raise value
        return value

    def rpc(self, command, args=None, request_id=None, *, timeout=None, stop=None):
        return self._rpc(command, args, request_id, timeout=timeout, stop=stop)

    def request(self, command, args=None, request_id=None, stop=None, retries=5, timeout=None):
        key = request_id or uuid.uuid4().hex
        use_native_rpc = type(self).rpc is Transport.rpc and 'rpc' not in self.__dict__
        for attempt in range(retries + 1):
            if stop is not None and stop.is_set():
                raise InterruptedError(stop_reason(stop))
            try:
                if use_native_rpc:
                    response = self._rpc(command, args, key, timeout=timeout, stop=stop)
                else:
                    response = self.rpc(command, args, key)
            except (OSError, EOFError, TimeoutError, json.JSONDecodeError):
                if attempt == retries:
                    raise
            else:
                if response.get('status') != 'error':
                    if command == 'info':
                        raw_actual = response['result'].get('backend') or BACKEND_DIE_SHIFT
                        actual = match_backend_name(raw_actual) or raw_actual
                        if actual != self.backend:
                            actual_label = BACKEND_DISPLAY_NAMES.get(actual, str(actual))
                            raise BackendMismatch(f'IPC入口属于 {actual_label}，当前选择的是 {backend_display_name(self.backend)}')
                    return response
                raw_err = response.get('error')
                err_type = raw_err.get('type') if isinstance(raw_err, dict) else None
                if err_type != 'Busy' or attempt == retries:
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
            raise RuntimeError(f'{backend_display_name(self.backend)} 进程仍在；等待安全恢复，不重复启动或强杀')
        self.expected_instance = None
        self.starting = None
        self.descriptor = None
        self._cached_descriptor = None
        app = sibling_app(self.backend, self.app_dir or None).resolve()
        project = Path(project).resolve()
        if not project.is_file():
            raise FileNotFoundError('重启需要已保存的工程文件')
        self.endpoint.parent.mkdir(parents=True, exist_ok=True)
        if app.suffix.lower() in ('.py', '.pyw'):
            command = [*_resolve_python_command(app.parent), str(app)]
        else:
            _ensure_executable(app)
            command = [str(app)]
        command += ['--measured-output', '--ipc-endpoint', str(self.endpoint), '--project', str(project)]
        logs = measured_workspace(project) / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        env = _clean_child_env(self.backend, workers=self.workers, memory_mb=self.memory_mb)
        popen_kwargs = dict(
            cwd=app.parent,
            env=env,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        if os.name == 'nt':
            popen_kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
        startupinfo = _windows_hidden_startupinfo(self.backend)
        if startupinfo is not None:
            popen_kwargs['startupinfo'] = startupinfo
        from die_shift_studio.worker_health import dll_directory_reset_context
        launch_wall_ts = time.time()
        with dll_directory_reset_context():
            with (logs / 'RealDataAnalyse-child.log').open('ab') as stream:
                try:
                    self.process = subprocess.Popen(command, stdout=stream, **popen_kwargs)
                except OSError as exc:
                    if sys.platform != 'win32' and app.suffix.lower() not in ('.py', '.pyw') and _is_pe_file(app):
                        raise RuntimeError(
                            f'无法在 Linux 上直接运行 Windows 可执行文件 {app.name}，请在同一目录提供对应的 Linux ELF 可执行文件（如 {app.stem}）'
                        ) from exc
                    raise
        _suppress_backend_foreground_win32(self.process, self.endpoint, self.backend, launch_wall_ts=launch_wall_ts)
        register_linked_backend(self, launched=True)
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
            owns = self.owns_descriptor()
            if owns or not self.endpoint.exists():
                try:
                    from die_shift_studio.worker_health import terminate_tracked_pids
                    kill_map = {}
                    pbirth = _proc_create_time(self.process.pid)
                    if pbirth is not None:
                        kill_map[self.process.pid] = pbirth
                    if owns and self.descriptor and self.descriptor.get('pid'):
                        dpid = int(self.descriptor['pid'])
                        dbirth = self.descriptor.get('process_created')
                        if dbirth is None:
                            dbirth = _proc_create_time(dpid)
                        if dbirth is not None:
                            kill_map[dpid] = float(dbirth)
                    if kill_map:
                        terminate_tracked_pids(kill_map, grace_seconds=0.8, wait_seconds=2.5)
                    try:
                        self.process.wait(timeout=2)
                    except Exception:
                        pass
                    requested = True
                except OSError:
                    requested = False
        if not requested:
            dead = not self.alive()
            if dead:
                unregister_linked_backend(self)
            return dead
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            if not self.alive():
                unregister_linked_backend(self)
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

    def wait_task(self, task_id, stop, timeout=0, progress=None, *, batch_poll=False, poll_timeout=None):
        until = time.monotonic() + timeout if timeout else float('inf')
        # A faster bounded cadence is useful for the external backend's
        # package path. Interactive and long-running control commands keep
        # their existing cadence.
        from die_shift_studio.worker_health import STALL_SECONDS
        changed = time.monotonic()
        previous = None
        delay, max_delay = (.025, .12) if batch_poll else (.05, .25)
        rpc_poll_timeout = poll_timeout
        if rpc_poll_timeout is None and not batch_poll and self.backend == BACKEND_DIE_WARP:
            rpc_poll_timeout = max(self.timeout, 60)
            if timeout and timeout > 0:
                rpc_poll_timeout = min(rpc_poll_timeout, max(self.timeout, timeout))
        while time.monotonic() < until:
            if rpc_poll_timeout is not None:
                task = self.request('task.get', {'task_id': task_id}, stop=stop, timeout=rpc_poll_timeout)['result']
            else:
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
