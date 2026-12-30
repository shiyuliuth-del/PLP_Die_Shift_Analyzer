"""Zero-Qt headless CLI & DieShiftWorkbench V30+ runner for DieShiftAnalyze.

Runs completely without PyQt / QApplication / QMessageBox on Linux servers (no DISPLAY)
and Windows, supporting:
  - Startup JSON (Die_Shift_Analyze.startup.json / startup_config.json / PLP_WF_STARTUP_CONFIG)
  - DieShiftWorkbench V30+ env vars & collaborative files (status_file, result_file, cancel_file)
  - Console-safe UTF-8 line-buffered logs ([INFO], [WARN], [ERR], [PROGRESS] N% | ..., [STATUS])
  - Cooperative cancel_file polling and POSIX SIGTERM/SIGINT graceful cleanup (exit code 130)
  - Applying V166 layer-definition overrides to projects or raw GDS/OAS drawings
  - Headless actions: auto / evaluate / apply-layers / inspect
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
import uuid

from . import __version__
from .jobs import atomic_save, installation_root, local_source, project_drawing, resolve_project_path
from .startup_config import (
    _DIE_SHIFT_DRAWING_SUFFIXES,
    _SECTION_ALIASES,
    _resolve_target_path,
    apply_startup_layer_overrides,
    load_startup_config,
)

APP_NAME = 'DieShiftAnalyze'
ENV_HEADLESS = ('PLP_WF_HEADLESS', 'DSA_HEADLESS', 'DIE_SHIFT_HEADLESS')
ENV_STATUS_FILE = 'PLP_WF_STATUS_FILE'
ENV_RESULT_FILE = 'PLP_WF_RESULT_FILE'
ENV_CANCEL_FILES = ('PLP_WF_CANCEL_FILE', 'DSA_CANCEL_FILE')
ENV_LOG_PATH = 'DSA_LOG_PATH'

EXIT_OK = 0
EXIT_RUNTIME_ERROR = 1
EXIT_CONFIG_ERROR = 2
EXIT_CANCELLED = 130

VALID_ACTIONS = ('auto', 'evaluate', 'apply-layers', 'inspect')

_HEADLESS_CLI_FLAGS = frozenset({
    '--headless', '--no-window', '--no-gui', '--cli',
    '--action', '--config', '-c',
    '--status-file', '--result', '--cancel-file', '--log',
    '--output', '-o', '--save-project', '--version',
    '-h', '--help',
})


def _env_truthy(name: str) -> bool:
    raw = os.environ.get(name)
    return raw is not None and str(raw).strip().lower() in ('1', 'true', 'yes', 'on')


def is_env_headless() -> bool:
    return any(_env_truthy(key) for key in ENV_HEADLESS)


def is_linux_no_display() -> bool:
    """Return True on Linux when neither X11/Wayland display nor explicit QT_QPA_PLATFORM is set."""
    if not sys.platform.startswith('linux'):
        return False
    if (os.environ.get('DISPLAY') or '').strip():
        return False
    if (os.environ.get('WAYLAND_DISPLAY') or '').strip():
        return False
    if (os.environ.get('QT_QPA_PLATFORM') or '').strip():
        return False
    return True


def is_headless_argv(argv=None) -> bool:
    tokens = list(sys.argv[1:] if argv is None else argv)
    for tok in tokens:
        head = str(tok).split('=', 1)[0]
        if head in _HEADLESS_CLI_FLAGS:
            return True
    return False


def startup_requests_headless(base_dir=None) -> bool:
    try:
        if base_dir is None:
            env_cfg = (os.environ.get('PLP_WF_STARTUP_CONFIG') or '').strip()
            if env_cfg and '\x00' not in env_cfg:
                p = Path(os.path.expandvars(env_cfg)).expanduser().resolve()
                if p.is_file():
                    cfg = load_startup_config('die_shift', config_path=p)
                    return bool(cfg.headless)
            if str(os.environ.get('DIE_SHIFT_WORKBENCH', '')).strip().lower() in ('1', 'true', 'yes', 'on'):
                return False
        cfg = load_startup_config('die_shift', base_dir=base_dir)
        return bool(cfg.headless)
    except Exception:
        return False


def should_run_headless(argv=None, *, base_dir=None) -> bool:
    """Return True when DieShiftAnalyze should run via zero-Qt headless CLI rather than GUI."""
    tokens = list(sys.argv[1:] if argv is None else argv)
    # --measured-output / --ipc-endpoint / --smoke-test use dedicated Qt/IPC or smoke entry points.
    for tok in tokens:
        head = str(tok).split('=', 1)[0]
        if head in ('--measured-output', '--ipc-endpoint', '--smoke-test'):
            return False
    return (
        is_headless_argv(tokens)
        or is_env_headless()
        or startup_requests_headless(base_dir=base_dir)
        or is_linux_no_display()
    )


def ensure_stdio_utf8() -> None:
    """Configure UTF-8 line-buffered stdout/stderr safely across frozen Windows and Linux."""
    if getattr(sys, 'frozen', False) and sys.platform == 'win32':
        if sys.stdout is None or sys.stderr is None:
            attached = False
            try:
                import ctypes
                if ctypes.windll.kernel32.AttachConsole(-1):
                    attached = True
            except Exception:
                attached = False
            if attached:
                try:
                    if sys.stdout is None:
                        sys.stdout = open('CONOUT$', 'w', encoding='utf-8', errors='replace', buffering=1)
                    if sys.stderr is None:
                        sys.stderr = open('CONOUT$', 'w', encoding='utf-8', errors='replace', buffering=1)
                except OSError:
                    pass
    for name in ('stdout', 'stderr'):
        stream = getattr(sys, name, None)
        if stream is None:
            setattr(sys, name, open(os.devnull, 'w', encoding='utf-8'))
        elif hasattr(stream, 'reconfigure'):
            try:
                stream.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
            except Exception:
                pass


def _atomic_write_json(path: Path, payload: dict, temp_registry: set[Path] | None = None) -> None:
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f'.{target.name}.{uuid.uuid4().hex[:8]}.tmp'
    if temp_registry is not None:
        temp_registry.add(tmp)
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, target)
    finally:
        if temp_registry is not None:
            temp_registry.discard(tmp)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class HeadlessLog:
    """Console-safe UTF-8 logger using standard ASCII tags ([INFO]/[WARN]/[ERR]/[PROGRESS]/[STATUS])."""

    def __init__(self, path: Path | None = None, *, stream=None):
        self.path = Path(path).resolve() if path else None
        self._stream = stream
        self._fp = None
        self._lock = threading.Lock()

    def open(self, fallback_dir: Path | None = None) -> 'HeadlessLog':
        pid = os.getpid()
        candidates: list[Path] = []
        if self.path is not None:
            candidates.append(self.path)
        else:
            env_log = (os.environ.get(ENV_LOG_PATH) or '').strip()
            if env_log and '\x00' not in env_log:
                candidates.append(Path(os.path.expandvars(env_log)).expanduser().resolve())
            if fallback_dir is not None:
                candidates.append((Path(fallback_dir).resolve() / 'logs' / f'DieShiftAnalyze_headless_{pid}.log').resolve())
            candidates.append((Path(tempfile.gettempdir()) / f'DieShiftAnalyze_headless_{pid}.log').resolve())
        for cand in candidates:
            try:
                cand.parent.mkdir(parents=True, exist_ok=True)
                self._fp = open(cand, 'w', encoding='utf-8', buffering=1)
                self.path = cand
                return self
            except OSError:
                continue
        self._fp = None
        return self

    def emit(self, tag: str, message: str) -> None:
        ts = time.strftime('%Y-%m-%d %H:%M:%S')
        lines = ('' if message is None else str(message)).splitlines() or ['']
        formatted = [f'{ts} [{tag}] {line}' for line in lines]
        out = self._stream if self._stream is not None else sys.stdout
        with self._lock:
            if self._fp is not None:
                try:
                    for line in formatted:
                        self._fp.write(line + '\n')
                    self._fp.flush()
                except OSError:
                    self._fp = None
            if out is not None:
                try:
                    for line in formatted:
                        out.write(line + '\n')
                    out.flush()
                except OSError:
                    pass

    def info(self, msg: str) -> None:
        self.emit('INFO', msg)

    def warn(self, msg: str) -> None:
        self.emit('WARN', msg)

    def err(self, msg: str) -> None:
        self.emit('ERR', msg)

    def status(self, state: str, detail: str = '') -> None:
        self.emit('STATUS', f'{state} | {detail}' if detail else state)

    def progress(self, pct: int, detail: str = '') -> None:
        p = max(0, min(100, int(pct)))
        self.emit('PROGRESS', f'{p}% | {detail}' if detail else f'{p}%')

    def output(self, key: str, value) -> None:
        if value:
            self.emit('OUTPUT', f'{key}={Path(value).resolve()}')

    def close(self) -> None:
        with self._lock:
            if self._fp is not None:
                try:
                    self._fp.flush()
                    self._fp.close()
                except OSError:
                    pass
                self._fp = None


class StatusReporter:
    """Atomic status.json writer compatible with DieShiftWorkbench V30+."""

    def __init__(self, path: Path | None, temp_registry: set[Path]):
        self.path = Path(path).resolve() if path else None
        self.log_path: Path | None = None
        self._temps = temp_registry
        self._lock = threading.Lock()
        self.last_progress = 0

    def update(
        self,
        *,
        state: str,
        action: str = 'auto',
        progress: int | None = None,
        stage: str = '',
        message: str = '',
        project: str = '',
        outputs: dict | None = None,
        errors: list[str] | None = None,
    ) -> None:
        with self._lock:
            pct = self.last_progress if progress is None else max(0, min(100, int(progress)))
            self.last_progress = pct
            if self.path is None:
                return
            payload = {
                'schema_version': 1,
                'app': APP_NAME,
                'version': __version__,
                'mode': 'headless',
                'action': action,
                'state': state,
                'progress': pct,
                'stage': stage,
                'message': str(message or ''),
                'project': str(project or ''),
                'log_path': str(self.log_path) if self.log_path else '',
                'outputs': dict(outputs or {}),
                'errors': list(errors or []),
                'pid': os.getpid(),
                'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            }
            try:
                _atomic_write_json(self.path, payload, temp_registry=self._temps)
            except OSError:
                pass


class CancelFileWatcher:
    """Polls cancel_file and triggers stop_event immediately on presence."""

    def __init__(self, path: Path | None, stop_event: threading.Event, on_cancel):
        self.path = Path(path).resolve() if path else None
        self.stop_event = stop_event
        self.on_cancel = on_cancel
        self._done = threading.Event()
        self._thread = None

    def start(self) -> None:
        if self.path is None:
            return
        if self.path.exists():
            self.stop_event.set()
            self.on_cancel(f'检测到取消文件已存在：{self.path}')
            return

        def _loop():
            while not self._done.wait(0.2):
                if self.stop_event.is_set():
                    return
                try:
                    if self.path.exists():
                        self.stop_event.set()
                        self.on_cancel(f'检测到取消文件，正在安全中止：{self.path}')
                        return
                except OSError:
                    continue

        self._thread = threading.Thread(target=_loop, name='dsa-cancel-watch', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._done.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=APP_NAME,
        description='Die Shift Analyze 无窗口命令行与工作台协同运行入口（零 Qt 窗口）。',
    )
    p.add_argument('--headless', '--no-window', '--no-gui', '--cli', dest='headless', action='store_true',
                   help='以无窗口模式运行（不初始化 QApplication，不弹窗）')
    p.add_argument('--action', choices=VALID_ACTIONS, default=None,
                   help='无窗口动作：auto（默认，评估工程）、evaluate、apply-layers、inspect')
    p.add_argument('-p', '--project', help='工程 JSON、工程目录或 GDS/OAS 图纸路径')
    p.add_argument('-c', '--config', help='启动配置 JSON 路径（兼容 Die_Shift_Analyze.startup.json）')
    p.add_argument('-o', '--output', help='评估结果 JSON 或保存工程输出路径')
    p.add_argument('--status-file', help='原子状态文件 status.json 路径（亦读取 PLP_WF_STATUS_FILE）')
    p.add_argument('--result', help='最终结构化结果 JSON 路径（亦读取 PLP_WF_RESULT_FILE）')
    p.add_argument('--cancel-file', help='协同取消文件路径（出现即优雅中止并以退出码 130 退出）')
    p.add_argument('--log', help='运行日志文件路径')
    p.add_argument('--save-project', action='store_true', help='将应用图层定义后的工程配置写回 .dshift.json')
    p.add_argument('--version', action='version', version=f'{APP_NAME} {__version__}')
    return p


def _opt_path(cli_val, cfg_val, env_keys=()) -> Path | None:
    if cli_val and '\x00' not in str(cli_val):
        return Path(os.path.expandvars(str(cli_val))).expanduser().resolve()
    if cfg_val is not None:
        return Path(cfg_val).resolve()
    for key in env_keys:
        raw = (os.environ.get(key) or '').strip()
        if raw and '\x00' not in raw:
            return Path(os.path.expandvars(raw)).expanduser().resolve()
    return None


def _extract_die_shift_section(raw_json: dict) -> dict:
    """Return nested Die_Shift_Analyze section dict (case-insensitive) if present, else {}."""
    if not isinstance(raw_json, dict):
        return {}
    by_lower = {str(k).strip().lower(): v for k, v in raw_json.items() if isinstance(k, str)}
    for alias in _SECTION_ALIASES.get('die_shift', ()):
        val = by_lower.get(alias)
        if isinstance(val, dict):
            return val
    return {}


def _resolve_single_candidate(raw: str, search_base: Path, *, allow_cwd: bool) -> Path | None:
    try:
        cand = _resolve_target_path(raw, search_base, app='die_shift', allow_cwd=allow_cwd)
    except (OSError, ValueError):
        return None
    if cand.is_file() and cand.suffix.lower() in _DIE_SHIFT_DRAWING_SUFFIXES:
        return cand.resolve()
    if cand.exists():
        try:
            resolved = resolve_project_path(cand)
            if resolved.is_file():
                return resolved.resolve()
        except (OSError, ValueError):
            if cand.is_dir():
                drawings = sorted(
                    p for p in cand.iterdir()
                    if p.is_file() and p.suffix.lower() in _DIE_SHIFT_DRAWING_SUFFIXES
                )
                if len(drawings) == 1:
                    return drawings[0].resolve()
    return None


def _resolve_input_target(cli_project, cfg, base_dir: Path | None) -> Path | None:
    root = Path(base_dir).resolve() if base_dir is not None else installation_root()
    if cli_project is not None and str(cli_project).strip():
        raw_cli = str(cli_project).strip()
        if '\x00' in raw_cli:
            raise ValueError('命令行 --project 路径包含非法空字符')
        resolved_cli = _resolve_single_candidate(raw_cli, root, allow_cwd=True)
        if resolved_cli is None:
            raise ValueError(f'命令行 --project 指定的工程或图纸不存在或无效：{raw_cli}')
        return resolved_cli

    if cfg is not None and cfg.project is not None:
        return Path(cfg.project).resolve()

    candidates: list[tuple[str, Path, bool]] = []
    if cfg is not None and cfg.raw_project:
        cfg_root = cfg.config_path.parent if cfg.config_path is not None else root
        candidates.append((cfg.raw_project, cfg_root, False))
    for env_key in ('PLP_WF_JOB_DIR', 'PLP_WF_INPUT_DIR'):
        raw = (os.environ.get(env_key) or '').strip()
        if raw and '\x00' not in raw:
            candidates.append((raw, root, True))
    job_name = (os.environ.get('PLP_WF_JOB_NAME') or '').strip()
    if job_name and '\x00' not in job_name:
        candidates.append((job_name, root, False))

    for raw, search_base, allow_cwd in candidates:
        resolved = _resolve_single_candidate(raw, search_base, allow_cwd=allow_cwd)
        if resolved is not None:
            return resolved
    return None


def run_headless(argv=None, *, base_dir=None, stdout_stream=None) -> int:
    """Execute DieShiftAnalyze in pure zero-Qt headless mode."""
    ensure_stdio_utf8()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_CONFIG_ERROR

    action = args.action or 'auto'
    status_file = _opt_path(args.status_file, None, (ENV_STATUS_FILE,))
    result_file = _opt_path(args.result, None, (ENV_RESULT_FILE,))
    cancel_file = _opt_path(args.cancel_file, None, ENV_CANCEL_FILES)
    log_path = _opt_path(args.log, None, (ENV_LOG_PATH,))
    if log_path is None:
        peek_cfg = args.config or (os.environ.get('PLP_WF_STARTUP_CONFIG') or '').strip()
        if peek_cfg and '\x00' not in peek_cfg:
            try:
                peek_p = Path(os.path.expandvars(peek_cfg)).expanduser().resolve()
                if peek_p.is_file():
                    peek_loaded = load_startup_config('die_shift', config_path=peek_p)
                    if peek_loaded.log_file is not None:
                        log_path = peek_loaded.log_file
            except (OSError, ValueError):
                pass
        elif not (base_dir is None and str(os.environ.get('DIE_SHIFT_WORKBENCH', '')).strip().lower() in ('1', 'true', 'yes', 'on')):
            try:
                peek_loaded = load_startup_config('die_shift', base_dir=base_dir)
                if peek_loaded.log_file is not None:
                    log_path = peek_loaded.log_file
            except (OSError, ValueError):
                pass

    temp_files: set[Path] = set()
    log = HeadlessLog(log_path, stream=stdout_stream)
    reporter = StatusReporter(status_file, temp_files)
    stop_event = threading.Event()
    cancel_reason = ['']
    installed_signals = {}
    watcher = None
    result_payload: dict | None = None
    exit_code = EXIT_RUNTIME_ERROR
    prev_limits = None

    def _on_cancel(reason: str) -> None:
        if not cancel_reason[0]:
            cancel_reason[0] = reason
        stop_event.set()
        log.warn(reason)

    try:
        fallback_log_dir = Path(base_dir).resolve() if base_dir is not None else installation_root()
        log.open(fallback_dir=fallback_log_dir)
        reporter.log_path = log.path

        cfg = None
        cfg_path: Path | None = None
        cfg_from_implicit_startup = False
        raw_json: dict = {}

        if args.config:
            if '\x00' in args.config:
                raise ValueError('配置文件路径包含非法空字符')
            cfg_path = Path(os.path.expandvars(args.config)).expanduser().resolve()
            if not cfg_path.is_file():
                raise ValueError(f'指定的启动配置文件不存在：{cfg_path}')
            try:
                parsed = json.loads(cfg_path.read_text(encoding='utf-8-sig'))
            except (OSError, UnicodeError, ValueError) as exc:
                raise ValueError(f'启动配置文件 JSON 解析失败（{cfg_path.name}）：{exc}') from exc
            if not isinstance(parsed, dict):
                raise ValueError(f'启动配置文件顶层须为 JSON 对象（{cfg_path.name}）')
            raw_json = parsed
            cfg = load_startup_config('die_shift', config_path=cfg_path)
        else:
            if base_dir is None:
                env_cfg = (os.environ.get('PLP_WF_STARTUP_CONFIG') or '').strip()
                if env_cfg and '\x00' not in env_cfg:
                    try:
                        p = Path(os.path.expandvars(env_cfg)).expanduser().resolve()
                        if p.is_file():
                            cfg_path = p
                            cfg = load_startup_config('die_shift', config_path=p)
                    except (OSError, ValueError):
                        cfg = None
            if cfg is None:
                cfg = load_startup_config('die_shift', base_dir=base_dir)
                cfg_path = cfg.config_path
                cfg_from_implicit_startup = bool(cfg_path is not None)
            if cfg_path is not None and cfg_path.is_file():
                try:
                    parsed = json.loads(cfg_path.read_text(encoding='utf-8-sig'))
                    if isinstance(parsed, dict):
                        raw_json = parsed
                except (OSError, UnicodeError, ValueError):
                    raw_json = {}

        # Re-resolve collaborative paths now that cfg has been loaded (CLI still has top precedence).
        status_file = _opt_path(args.status_file, cfg.status_file if cfg else None, (ENV_STATUS_FILE,))
        result_file = _opt_path(args.result, cfg.result_file if cfg else None, (ENV_RESULT_FILE,))
        cancel_file = _opt_path(args.cancel_file, cfg.cancel_file if cfg else None, ENV_CANCEL_FILES)
        reporter.path = status_file

        section_json = _extract_die_shift_section(raw_json)

        if args.action is None:
            raw_action = section_json.get('action') if 'action' in section_json else raw_json.get('action')
            if raw_action is not None and str(raw_action).strip():
                cand_action = str(raw_action).strip().lower()
                if cand_action not in VALID_ACTIONS:
                    raise ValueError(f'不支持的 action={raw_action!r}，可选值：{", ".join(VALID_ACTIONS)}')
                action = cand_action
            elif cfg is not None and cfg.auto_start:
                action = 'evaluate'
            else:
                action = 'auto'
        else:
            action = args.action

        log.status('starting', f'{APP_NAME} {__version__} headless action={action}')
        log.progress(0, '初始化无窗口运行环境')
        reporter.update(state='starting', action=action, progress=0, stage='starting', message='正在初始化无窗口任务')

        if cfg is not None and cfg.warning:
            log.warn(cfg.warning)

        from .resources import configure_limits, get_configured_limits
        from .startup_config import load_env_automation_defaults
        env_auto = load_env_automation_defaults()
        use_cfg_quota = (cfg is not None and cfg.config_path is not None and not cfg.fatal_error)
        eff_workers = cfg.workers if use_cfg_quota else env_auto['workers']
        eff_memory_mb = cfg.memory_mb if use_cfg_quota else env_auto['memory_mb']
        prev_limits = get_configured_limits()
        if eff_workers is not None or eff_memory_mb is not None:
            configure_limits(int(eff_workers or 0), int(eff_memory_mb or 0))
            log.info(
                f'已应用资源配额限制：workers={eff_workers or "自动"}，memory_mb={eff_memory_mb or "自动"}'
            )

        # Install lock-free POSIX SIGTERM / SIGINT handlers in main thread.
        if threading.current_thread() is threading.main_thread():
            def _sig_handler(signum, _frame):
                if stop_event.is_set():
                    raise KeyboardInterrupt('收到重复终止信号，立即退出')
                sig_name = signal.Signals(signum).name if hasattr(signal, 'Signals') else str(signum)
                if not cancel_reason[0]:
                    cancel_reason[0] = f'收到系统信号 {sig_name}，正在停止任务并清理资源'
                stop_event.set()

            for sig_name in ('SIGINT', 'SIGTERM'):
                sig = getattr(signal, sig_name, None)
                if sig is None:
                    continue
                try:
                    installed_signals[sig] = signal.getsignal(sig)
                    signal.signal(sig, _sig_handler)
                except (OSError, ValueError):
                    pass

        watcher = CancelFileWatcher(cancel_file, stop_event, _on_cancel)
        watcher.start()

        if stop_event.is_set():
            raise InterruptedError(cancel_reason[0] or '任务已取消')

        target = _resolve_input_target(args.project, cfg, base_dir)
        if target is None:
            raise ValueError('未指定有效的工程文件、工程目录或 GDS/OAS 图纸路径（请通过 --project、启动配置 project 或 PLP_WF_JOB_DIR 指定）')

        # Never leak implicit EXE-adjacent startup JSON overrides/save_project onto an unrelated CLI --project.
        cfg_targets_same = (
            cfg is not None
            and not cfg.explicit_disable
            and cfg.project is not None
            and cfg.project.resolve() == target.resolve()
        )
        allow_cfg_overrides = False
        if cfg is not None and cfg.has_layer_overrides:
            if not args.project:
                allow_cfg_overrides = True
            elif not cfg.raw_project:
                allow_cfg_overrides = not cfg.explicit_disable
            elif cfg_targets_same:
                allow_cfg_overrides = True

        cfg_save_project_raw = (
            section_json.get('save_project')
            if 'save_project' in section_json
            else raw_json.get('save_project')
        )
        cfg_save_project = bool(cfg_save_project_raw) and (
            (not cfg_from_implicit_startup) or (not args.project) or cfg_targets_same
        )

        log.info(f'目标输入：{target}')
        log.progress(15, '读取图纸与工程配置')
        reporter.update(state='running', action=action, progress=15, stage='load', message='正在读取图纸与工程配置', project=str(target))

        from .core import Parameters, clean_json, evaluate, read_gds
        from .gds_merge import restore_project_geometry
        from .project import normalize_project, restored_width_ignores
        from .recognition import automatic_parameters
        from .resources import cancellation_scope
        from .settings import ViewSettings
        from .stack import resolve_stages, stack_order

        with cancellation_scope(stop_event):
            is_drawing = target.suffix.lower() in _DIE_SHIFT_DRAWING_SUFFIXES
            project_path: Path | None = None
            if is_drawing:
                data = read_gds(target)
                if isinstance(data, dict):
                    top_name = data['top_names'][0]
                    data = read_gds(target, top_name)
                project: dict = {
                    'schema_version': 5,
                    'gds_path': target.name,
                    'top_cell': data.top_name,
                    'sha256': data.sha256,
                    'roles': dict(data.auto_roles),
                    'parameters': asdict(Parameters()),
                }
            else:
                project_path = target
                raw_project = json.loads(project_path.read_text(encoding='utf-8-sig'))
                project = normalize_project(raw_project)
                source_path = project_drawing(project_path, project['gds_path'], project.get('sha256'))
                data = read_gds(source_path, project.get('top_cell'))
                if isinstance(data, dict):
                    raise ValueError('工程未指定唯一顶层 Cell：' + ', '.join(data['top_names'][:10]))
                if project.get('sha256') and data.sha256 != project['sha256']:
                    from .project_reconcile import reconcile
                    reconciled, report = reconcile(data, project)
                    if report is None:
                        raise ValueError('源 GDS 已改变且无法自动对齐，请先在图纸中核对图层设置')
                    project = reconciled
                    log.warn(f'源 GDS 已更新并自动增量对齐：{report["figures_kept"]} 个图形保持一致，{report["figures_changed"]} 个图形有变更')

            ov_changed = False
            if allow_cfg_overrides:
                project, ov_changed, _ = apply_startup_layer_overrides(
                    project,
                    cfg,
                    available_layers=data.layers,
                    auto_roles=data.auto_roles,
                    is_new_project=is_drawing,
                )
                project = normalize_project(project)
                log.info('已按启动配置应用图层定义覆写')

            data, project = restore_project_geometry(data, project)
            for warning in data.import_warnings:
                log.warn(warning)

            roles = dict(project.get('roles') or data.auto_roles)
            order = stack_order(data, roles, project.get('layer_order'))
            roles = resolve_stages(data, roles, order, project.get('stage_hints'))
            auto_params = automatic_parameters(data, roles)[0]
            base_params = asdict(Parameters.from_dict(project.get('parameters', {}), require_rdl=False))
            params = Parameters.from_dict({**base_params, **auto_params}, require_rdl=False)

            outputs: dict[str, str] = {}
            out_dir_env = (os.environ.get('PLP_WF_OUTPUT_DIR') or '').strip()

            if action == 'inspect':
                log.progress(100, '只读体检完成')
                result_payload = {
                    'state': 'completed',
                    'action': 'inspect',
                    'app': APP_NAME,
                    'version': __version__,
                    'exit_code': EXIT_OK,
                    'target': str(target),
                    'top_cell': data.top_name,
                    'layers': list(order),
                    'roles': dict(roles),
                    'parameters': clean_json(asdict(params)),
                    'layer_overrides_applied': bool(allow_cfg_overrides),
                    'outputs': outputs,
                }
                exit_code = EXIT_OK
            elif action == 'apply-layers':
                save_dest: Path | None = None
                if args.output:
                    save_dest = Path(os.path.expandvars(args.output)).expanduser().resolve()
                elif project_path is not None:
                    save_dest = project_path
                elif out_dir_env and '\x00' not in out_dir_env:
                    out_dir = Path(os.path.expandvars(out_dir_env)).expanduser().resolve()
                    save_dest = out_dir / f'{target.stem}.dshift.json'
                else:
                    save_dest = target.with_suffix('.dshift.json')
                if is_drawing:
                    project['gds_path'] = local_source(save_dest, target)
                project['roles'] = dict(roles)
                project['layer_order'] = list(order)
                project['parameters'] = clean_json(asdict(params))
                atomic_save(save_dest, clean_json(project))
                outputs['project'] = str(save_dest)
                log.output('PROJECT_JSON', save_dest)
                log.progress(100, '图层定义应用并保存完成')
                result_payload = {
                    'state': 'completed',
                    'action': 'apply-layers',
                    'app': APP_NAME,
                    'version': __version__,
                    'exit_code': EXIT_OK,
                    'project': str(save_dest),
                    'roles': dict(roles),
                    'layer_order': list(order),
                    'outputs': outputs,
                }
                exit_code = EXIT_OK
            else:
                if (args.save_project or cfg_save_project or ov_changed) and project_path is not None:
                    project['roles'] = dict(roles)
                    project['layer_order'] = list(order)
                    atomic_save(project_path, clean_json(project))
                    outputs['project'] = str(project_path)
                    log.output('PROJECT_JSON', project_path)

                log.progress(45, '执行偏移方案评估与极端姿态校验')
                reporter.update(state='running', action=action, progress=45, stage='evaluate', message='正在执行偏移方案评估', project=str(target))
                view_cfg = replace(
                    ViewSettings.from_dict(project.get('settings')),
                    reconstruction_ignored=tuple(sorted(restored_width_ignores(project, data, 'ignored_reconstruction'))),
                )
                eval_result = evaluate(
                    data,
                    roles,
                    params,
                    layer_order=order,
                    motions=project.get('motions'),
                    settings=view_cfg,
                    validate_extremes=True,
                )
                if stop_event.is_set():
                    raise InterruptedError(cancel_reason[0] or '任务已取消')

                eval_out: Path | None = None
                if args.output:
                    eval_out = Path(os.path.expandvars(args.output)).expanduser().resolve()
                elif out_dir_env and '\x00' not in out_dir_env:
                    out_dir = Path(os.path.expandvars(out_dir_env)).expanduser().resolve()
                    eval_out = out_dir / f'{target.stem}_evaluation.json'
                if eval_out is not None:
                    _atomic_write_json(eval_out, clean_json(eval_result), temp_registry=temp_files)
                    outputs['evaluation_json'] = str(eval_out)
                    log.output('EVALUATION_JSON', eval_out)

                rec_name = (eval_result.get('recommendation') or {}).get('name', '')
                checked = bool((eval_result.get('extreme_factors') or {}).get('checked', True))
                log.info(f'评估完成：初筛建议={rec_name}，极端校验={checked}')
                log.progress(100, '无窗口评估完成')
                result_payload = {
                    'state': 'completed',
                    'action': action,
                    'app': APP_NAME,
                    'version': __version__,
                    'exit_code': EXIT_OK,
                    'target': str(target),
                    'recommendation': rec_name,
                    'extreme_checked': checked,
                    'outputs': outputs,
                }
                exit_code = EXIT_OK

        log.status('completed', f'action={action} exit_code={exit_code}')
        reporter.update(
            state='completed',
            action=action,
            progress=100,
            stage='done',
            message='无窗口任务已完成',
            project=str(target),
            outputs=outputs,
        )
    except (InterruptedError, KeyboardInterrupt) as exc:
        reason = cancel_reason[0] or str(exc) or '任务已安全取消'
        exit_code = EXIT_CANCELLED
        result_payload = {
            'state': 'cancelled',
            'action': action,
            'app': APP_NAME,
            'version': __version__,
            'exit_code': exit_code,
            'message': reason,
        }
        log.warn(reason)
        log.status('cancelled', reason)
        reporter.update(state='cancelled', action=action, stage='cancelled', message=reason)
    except ValueError as exc:
        err_msg = str(exc)
        exit_code = EXIT_CONFIG_ERROR
        result_payload = {
            'state': 'failed',
            'action': action,
            'app': APP_NAME,
            'version': __version__,
            'exit_code': exit_code,
            'error_type': 'ConfigError',
            'message': err_msg,
        }
        log.err(err_msg)
        log.status('failed', err_msg)
        reporter.update(state='failed', action=action, stage='config', message=err_msg, errors=[err_msg])
    except Exception as exc:
        err_msg = str(exc) or type(exc).__name__
        exit_code = EXIT_RUNTIME_ERROR
        result_payload = {
            'state': 'failed',
            'action': action,
            'app': APP_NAME,
            'version': __version__,
            'exit_code': exit_code,
            'error_type': type(exc).__name__,
            'message': err_msg,
        }
        log.err(err_msg)
        log.status('failed', err_msg)
        reporter.update(state='failed', action=action, stage='failed', message=err_msg, errors=[err_msg])
    finally:
        if watcher is not None:
            watcher.stop()
        for sig, prev in installed_signals.items():
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass
        # Always close any spawned native KLayout backend or worker pools and clean temp files.
        native = sys.modules.get('die_shift_studio.native_backend')
        if native is not None:
            try:
                native.close()
            except Exception:
                pass
        try:
            from .worker_health import cleanup_registered_resources
            cleanup_registered_resources()
        except Exception:
            pass
        if prev_limits is not None:
            try:
                from .resources import configure_limits
                configure_limits(prev_limits[0], prev_limits[1])
            except Exception:
                pass
        for tmp_path in list(temp_files):
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        temp_files.clear()
        if result_file is not None and result_payload is not None:
            try:
                _atomic_write_json(result_file, result_payload)
                log.output('RESULT_JSON', result_file)
            except OSError as exc:
                log.warn(f'写出结果 JSON 失败（{result_file}）：{exc}')
        log.status('exit', f'exit_code={exit_code}')
        log.close()
    return exit_code
