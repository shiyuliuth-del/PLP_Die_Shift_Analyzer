"""Completely windowless (zero-Qt) CLI & JSON-driven runner for RealDataAnalyse.

Provides full command-line control over project inspection, measurement/supplement/theory-coords
import, full-panel batch computation, and safe resumption across all three calculation backends
([方案一]DieShiftAnalyze, [方案二]DieShiftMethod, [方案三]DieWarpStudio) without importing Qt
or creating any GUI windows or modal dialogs.

Structured real-time feedback is delivered through:
  1. stdout (human + machine-parseable markers, or ``--log-format jsonl`` JSON Lines)
  2. Single-file truncating UTF-8 run log (``--log`` / ``REALDATA_LOG_PATH``)
  3. Atomic ``status.json`` progress/state file (``--status-file`` / ``PLP_WF_STATUS_FILE``)
  4. Atomic final result JSON (``--result``)
  5. Standard deterministic exit codes (0=success, 1=runtime error, 2=config/arg error, 130=cancelled)
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import threading
import time
import uuid

from die_shift_studio import __version__
from die_shift_studio.jobs import REALDATA_DIRECTORY
from die_shift_studio.startup_config import (
    MAX_MEMORY_MB,
    MAX_WORKERS,
    MIN_MEMORY_MB,
    MIN_WORKERS,
    find_startup_config,
    load_env_automation_defaults,
    load_startup_config,
    resolve_startup_folder,
)
from die_shift_studio.user_errors import describe
from die_shift_studio.worker_health import cleanup_registered_resources, cleanup_temp_artifacts

from .excel import DEFAULT_PROFILE, import_files
from .layer_def_common import (
    _is_valid_layer_definition_dict,
    discover_workbench_layer_definition,
    extract_required_via_route_layers,
    load_layer_definition_file,
    persist_project_layer_definition,
    resolve_layer_definition,
    summarize_layer_definition,
)
from .mark_info import (
    DEFAULT_MARK_ARC_POINTS,
    MAX_MARK_ARC_POINTS,
    MIN_MARK_ARC_POINTS,
    normalize_mark_list,
)
from .measurements import nominal_geometry
from .pose_bin import normalize_pose_bin_limits
from .projects import (
    format_templates_text,
    inside,
    load_folder,
    save_folder,
    split_template_spec,
    template_files,
)
from .progress_model import overall_progress_units, parse_stage_tag
from .result_geometry import settings as geometry_settings
from .runner import Runner, nominal_limits
from .storage import atomic_replace, configure_logging, read_task_metadata, sha256
from .supplement import classify_supplement_table
from .transport import (
    BACKEND_DIE_SHIFT,
    BACKEND_LAYER,
    backend_display_name,
    default_endpoint,
    detach_linked_backends,
    env_backend_dir,
    installation,
    match_backend_name,
    resolve_app,
    shutdown_linked_backends,
)
from .ws_policy import (
    STRATEGY_NONE,
    STRATEGY_SPEC1_FILL_ORIGINAL,
    normalize_ws_gate,
)

APP_NAME = 'RealDataAnalyse'
ENV_HEADLESS = ('RDA_HEADLESS', 'REALDATA_HEADLESS', 'PLP_WF_HEADLESS')
ENV_LOG_PATH = 'REALDATA_LOG_PATH'
ENV_STATUS_FILE = 'PLP_WF_STATUS_FILE'
ENV_RESULT_FILE = 'PLP_WF_RESULT_FILE'
ENV_CONFIG_PATH = 'REALDATA_CONFIG_PATH'
ENV_CANCEL_FILE = 'REALDATA_CANCEL_FILE'
ENV_CANCEL_FILES = ('REALDATA_CANCEL_FILE', 'PLP_WF_CANCEL_FILE')

EXIT_OK = 0
EXIT_RUNTIME_ERROR = 1
EXIT_CONFIG_ERROR = 2
EXIT_CANCELLED = 130

VALID_ACTIONS = ('auto', 'import-and-run', 'import', 'run', 'inspect')
VALID_LOG_FORMATS = ('text', 'jsonl')

_SECTION_ALIASES = (
    'realdataanalyse',
    'realdataanalyze',
    'real_data_analyse',
    'real_data_analyze',
    'real_data',
    'realdata',
)
_HEADLESS_CLI_FLAGS = frozenset({
    '--headless', '--no-gui', '--no-window', '--cli',
    '--run', '--import-data', '--inspect', '--dump-config', '--version',
    '-h', '--help',
    '--action', '--config', '-c', '--status-file', '--log', '--log-format',
    '--json-events', '--cancel-file', '--resume', '--no-resume', '--result',
    '--quiet', '--no-quiet', '--keep-backends', '--no-keep-backends',
    '--save-project', '--no-save-project', '--no-ws-gate',
})
_INT_STR_RE = re.compile(r'^[+-]?\d+$')


class HeadlessConfigError(ValueError):
    """Raised when CLI arguments, JSON config, or project inputs fail pre-run validation."""


def _norm_key(key) -> str:
    return str(key).strip().lower().replace('-', '_').replace(' ', '_')


def is_env_headless() -> bool:
    for key in ENV_HEADLESS:
        raw = os.environ.get(key)
        if raw is not None and str(raw).strip().lower() in ('1', 'true', 'yes', 'on'):
            return True
    return False


def is_linux_no_display() -> bool:
    """Return True on Linux servers when neither DISPLAY/WAYLAND_DISPLAY nor QT_QPA_PLATFORM is set."""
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
    """Return True when CLI args or env indicate a strictly windowless invocation."""
    if is_env_headless():
        return True
    tokens = list(sys.argv[1:] if argv is None else argv)
    for tok in tokens:
        head = str(tok).split('=', 1)[0]
        if head in _HEADLESS_CLI_FLAGS:
            return True
    return False


def ensure_stdio_for_headless() -> None:
    """Attach parent console on frozen Windows GUI EXE when stdio is missing; configure UTF-8."""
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


def _atomic_write_json(path: Path, payload: dict) -> None:
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f'.{target.name}.{uuid.uuid4().hex[:8]}.tmp'
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        atomic_replace(tmp, target, None, replace_fn=os.replace, attempts=6)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class HeadlessRunLog:
    """Thread-safe single-file truncating run log + stdout emitter (text or jsonl).

    Text format aligns with MapSplitStudio / GerberSlim / DieShiftWorkbench V30+ parsers:
      YYYY-MM-DD HH:MM:SS [STATUS] STATUS 启动/运行中/完成/失败/已取消/退出 · ...
      YYYY-MM-DD HH:MM:SS [STAGE] [1/8] ...
      YYYY-MM-DD HH:MM:SS [PROGRESS] 42% | ...
      YYYY-MM-DD HH:MM:SS [OUTPUT] OUTPUT_OAS=/abs/path
    """

    def __init__(self, path: Path | None = None, *, log_format: str = 'text', quiet: bool = False, stream=None):
        self.path: Path | None = Path(path).resolve() if path else None
        self.log_format = log_format if log_format in VALID_LOG_FORMATS else 'text'
        self.quiet = bool(quiet)
        self._stream = stream
        self._fp = None
        self._lock = threading.Lock()
        self._pending: list[tuple[str, str, bool]] = []

    def open(self, fallback_dir: Path | None = None) -> 'HeadlessRunLog':
        pid = os.getpid()
        candidates: list[Path] = []
        if self.path is not None:
            candidates.append(self.path)
        else:
            env_log = os.environ.get(ENV_LOG_PATH, '').strip()
            if env_log and '\x00' not in env_log:
                candidates.append(Path(os.path.expandvars(os.path.expanduser(env_log))).resolve())
            if fallback_dir is not None:
                candidates.append((Path(fallback_dir).resolve() / 'logs' / f'RealDataAnalyse_headless_{pid}.log').resolve())
            candidates.append((Path(tempfile.gettempdir()) / f'RealDataAnalyse_headless_{pid}.log').resolve())

        for cand in candidates:
            try:
                cand.parent.mkdir(parents=True, exist_ok=True)
                fp = open(cand, 'w', encoding='utf-8', buffering=1)
            except OSError:
                continue
            self.path = cand
            header = [
                '=' * 72,
                f'{APP_NAME} {__version__} headless run log',
                f'started={time.strftime("%Y-%m-%d %H:%M:%S")}',
                f'pid={os.getpid()}',
                f'log={cand}',
                '=' * 72,
            ]
            with self._lock:
                self._fp = fp
                for line in header:
                    try:
                        fp.write(line + '\n')
                    except OSError:
                        break
                pending = self._pending
                self._pending = []
                for text, level, stamp in pending:
                    self._write_fp_locked(text, level, stamp=stamp)
                try:
                    fp.flush()
                except OSError:
                    pass
            return self
        self._fp = None
        return self

    def _emit_stdout_locked(self, formatted_lines: list[str], level: str, raw_text: str, data: dict | None = None) -> None:
        if self.quiet:
            return
        out = self._stream if self._stream is not None else sys.stdout
        if out is None:
            return
        try:
            if self.log_format == 'jsonl':
                rec = {
                    'ts': time.strftime('%Y-%m-%d %H:%M:%S'),
                    'level': level,
                    'message': raw_text,
                }
                if data:
                    rec['data'] = data
                out.write(json.dumps(rec, ensure_ascii=False) + '\n')
            else:
                for line in formatted_lines:
                    out.write(line + '\n')
            out.flush()
        except (OSError, ValueError):
            pass

    def _write_fp_locked(self, text: str, level: str, *, stamp: bool = True) -> list[str]:
        stamp_text = time.strftime('%Y-%m-%d %H:%M:%S')
        lines = text.splitlines() or ['']
        formatted = [f'{stamp_text} [{level}] {ln}' if stamp else ln for ln in lines]
        fp = self._fp
        if fp is None:
            if len(self._pending) < 5000:
                self._pending.append((text, level, stamp))
        else:
            try:
                for fl in formatted:
                    fp.write(fl + '\n')
                fp.flush()
            except (OSError, ValueError):
                self._fp = None
        return formatted

    def write(self, message: str = '', level: str = 'INFO', *, data: dict | None = None, stamp: bool = True) -> None:
        text = '' if message is None else str(message)
        with self._lock:
            formatted = self._write_fp_locked(text, level, stamp=stamp)
            self._emit_stdout_locked(formatted, level, text, data=data)

    def status(self, state: str, detail: str = '', *, data: dict | None = None) -> None:
        msg = f'STATUS {state}' + (f' · {detail}' if detail else '')
        self.write(msg, level='STATUS', data=dict(status=state, **(data or {})))

    def stage(self, text: str, *, stage_index: int = 0, stage_total: int = 0) -> None:
        self.write(text, level='STAGE', data=dict(stage_index=stage_index, stage_total=stage_total))

    def progress(self, pct: int, detail: str = '', *, metrics: dict | None = None) -> None:
        p = max(0, min(100, int(pct)))
        msg = f'{p}%' + (f' | {detail}' if detail else '')
        self.write(msg, level='PROGRESS', data=dict(progress=p, **(metrics or {})))

    def output(self, key: str, value) -> None:
        if value:
            resolved = str(Path(value).resolve())
            self.write(f'{key}={resolved}', level='OUTPUT', data={key: resolved})

    def close(self) -> None:
        with self._lock:
            fp = self._fp
            self._fp = None
            if fp is not None:
                try:
                    fp.flush()
                    fp.close()
                except (OSError, ValueError):
                    pass


class HeadlessStatusReporter:
    """Atomic status.json reporter compatible with DieShiftWorkbench and external AI monitors."""

    def __init__(self, status_path: Path | None = None, log_path: Path | None = None, *, mode: str = 'headless'):
        env_raw = os.environ.get(ENV_STATUS_FILE, '').strip()
        if status_path is not None:
            self.path: Path | None = Path(status_path).resolve()
        elif env_raw and '\x00' not in env_raw:
            self.path = Path(os.path.expandvars(os.path.expanduser(env_raw))).resolve()
        else:
            self.path = None
        self.log_path: Path | None = Path(log_path).resolve() if log_path else None
        self.mode: str = str(mode or 'headless')
        self._lock = threading.Lock()
        self._last_write = 0.0
        self._last_key = None
        self.last_progress: int = 0
        self.last_stage_index: int = 0
        self.last_stage_total: int = 0
        self.last_database: str = ''
        self.last_metrics: dict = {}
        self.last_warnings: list[str] = []

    def set_log_path(self, log_path: Path | None) -> None:
        self.log_path = Path(log_path).resolve() if log_path else None

    def update(
        self,
        *,
        state: str,
        action: str = 'auto',
        backend: str = BACKEND_DIE_SHIFT,
        progress: int | None = 0,
        stage: str = '',
        stage_index: int | None = None,
        stage_total: int | None = None,
        message: str = '',
        project_folder: str = '',
        project_file: str = '',
        database: str | None = None,
        result_path: str = '',
        outputs: dict | None = None,
        metrics: dict | None = None,
        warnings: list[str] | None = None,
        errors: list[str] | None = None,
        force: bool = False,
    ) -> None:
        with self._lock:
            pct = self.last_progress if progress is None else max(0, min(100, int(progress)))
            s_idx = self.last_stage_index if stage_index is None else int(stage_index)
            s_tot = self.last_stage_total if stage_total is None else int(stage_total)
            db_str = self.last_database if database is None else str(database or '')
            eff_metrics = dict(self.last_metrics) if metrics is None else dict(metrics)
            eff_warnings = list(self.last_warnings) if warnings is None else list(warnings)

            self.last_progress = pct
            self.last_stage_index = s_idx
            self.last_stage_total = s_tot
            if db_str:
                self.last_database = db_str
            if metrics is not None:
                self.last_metrics = dict(metrics)
            if warnings is not None:
                self.last_warnings = list(warnings)

            if self.path is None:
                return
            now = time.monotonic()
            key = (state, stage, pct)
            if not force and state == 'running' and key == self._last_key and (now - self._last_write) < 0.5:
                return
            if not force and state == 'running' and (now - self._last_write) < 0.25 and stage == (self._last_key[1] if self._last_key else ''):
                return
            payload = {
                'schema_version': 1,
                'app': APP_NAME,
                'version': __version__,
                'mode': self.mode,
                'action': action,
                'backend': backend,
                'backend_display': backend_display_name(backend),
                'state': state,
                'progress': pct,
                'stage': stage,
                'stage_index': s_idx,
                'stage_total': s_tot,
                'message': str(message or ''),
                'project_folder': str(project_folder or ''),
                'project_file': str(project_file or ''),
                'database': db_str,
                'log_path': str(self.log_path) if self.log_path else '',
                'result_path': str(result_path or ''),
                'outputs': dict(outputs or {}),
                'metrics': eff_metrics,
                'warnings': eff_warnings,
                'errors': list(errors or []),
                'pid': os.getpid(),
                'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            }
            try:
                _atomic_write_json(self.path, payload)
                self._last_write = now
                self._last_key = key
            except OSError:
                pass


def _safe_nominal_limits(raw, name: str) -> tuple[float, float, float]:
    try:
        return nominal_limits(raw)
    except (ValueError, TypeError) as exc:
        raise HeadlessConfigError(f'{name} 阈值无效：{exc}') from exc


def _parse_triple_floats(text: str, flag_name: str) -> tuple[float, float, float]:
    parts = [p.strip() for p in str(text).replace('，', ',').split(',') if p.strip()]
    if len(parts) != 3:
        raise HeadlessConfigError(f'{flag_name} 须为逗号分隔的 3 个非负数值（例如 2.5,2.5,0.1），当前为：{text!r}')
    try:
        vals = tuple(float(p) for p in parts)
    except ValueError as exc:
        raise HeadlessConfigError(f'{flag_name} 包含无效数值：{text!r}') from exc
    return _safe_nominal_limits(vals, flag_name)


def _resolve_path_rel(raw: str, base_dir: Path) -> Path:
    text = str(raw).strip()
    if '\x00' in text:
        raise HeadlessConfigError('路径包含非法空字符')
    p = Path(os.path.expandvars(text)).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return p.resolve()


def _parse_bool_strict(val, name: str, *, default: bool | None = None) -> bool:
    if val is None and default is not None:
        return bool(default)
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ('1', 'true', 'yes', 'on'):
            return True
        if low in ('0', 'false', 'no', 'off'):
            return False
    raise HeadlessConfigError(f'配置项 {name} 须为布尔值，当前为：{val!r}')


def _norm_dict_keys(mapping: dict) -> dict:
    return {_norm_key(k): v for k, v in mapping.items()}


def _load_headless_json(path: Path) -> tuple[dict, Path]:
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_file():
        raise HeadlessConfigError(f'指定的配置文件不存在：{resolved}')
    try:
        data = json.loads(resolved.read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise HeadlessConfigError(f'配置文件读取或 JSON 解析失败（{resolved.name}）：{exc}') from exc
    if not isinstance(data, dict):
        raise HeadlessConfigError(f'配置文件顶层须为 JSON 对象：{resolved.name}')
    top_norm = _norm_dict_keys(data)
    # Merge optional real_data / realdataanalyse section and nested options (section > top, top > options).
    merged: dict = {}
    if isinstance(top_norm.get('options'), dict):
        merged.update(_norm_dict_keys(top_norm['options']))
    for k, v in top_norm.items():
        if k != 'options':
            merged[k] = v
    for sec_key in _SECTION_ALIASES:
        sub = top_norm.get(sec_key)
        if isinstance(sub, dict):
            sub_norm = _norm_dict_keys(sub)
            if isinstance(sub_norm.get('options'), dict):
                merged.update(_norm_dict_keys(sub_norm['options']))
            for k, v in sub_norm.items():
                if k != 'options':
                    merged[k] = v
            break
    return merged, resolved.parent


def _resolve_backend_dir(backend: str, cli_dir: str | None, cfg_backend_dirs: dict | None, cfg_backend_dir: str | None,
                         controls_backend_dir: str | None) -> str | None:
    def _valid_soft(folder: str | None) -> str | None:
        if not folder or not str(folder).strip():
            return None
        try:
            p = Path(str(folder).strip()).expanduser().resolve()
            if not p.is_dir():
                return None
            resolve_app(backend, p)
            return str(p)
        except (OSError, ValueError, FileNotFoundError):
            return None

    def _valid_strict(folder: str, source_label: str) -> str:
        if '\x00' in str(folder):
            raise HeadlessConfigError(f'{source_label} 路径包含非法空字符')
        p = Path(str(folder).strip()).expanduser().resolve()
        if not p.is_dir():
            raise HeadlessConfigError(f'{source_label} 指定的后端程序目录不存在：{p}')
        try:
            resolve_app(backend, p)
        except FileNotFoundError as exc:
            raise HeadlessConfigError(f'{source_label} 中未找到 {backend_display_name(backend)}：{exc}') from exc
        return str(p)

    if cli_dir and str(cli_dir).strip():
        return _valid_strict(cli_dir, '--backend-dir')
    if cfg_backend_dir and str(cfg_backend_dir).strip():
        return _valid_strict(cfg_backend_dir, 'config.backend_dir')
    if isinstance(cfg_backend_dirs, dict):
        for k, v in cfg_backend_dirs.items():
            if match_backend_name(k) == backend and isinstance(v, str) and v.strip():
                return _valid_strict(v, f'config.backend_dirs[{k}]')
    env_hit = _valid_soft(env_backend_dir(backend))
    if env_hit:
        return env_hit
    ctrl_hit = _valid_soft(controls_backend_dir)
    if ctrl_hit:
        return ctrl_hit
    return None


def example_headless_config() -> dict:
    """Return a clean, self-documenting headless configuration template.

    Fields set to ``null`` automatically inherit project/environment defaults (for example,
    auto-discovered ``Template/`` files, ``PKG_Coords`` theory coordinates, and Workbench
    ``PLP_WF_WORKERS`` / ``PLP_WF_MEMORY_LIMIT_GB`` limits). Set ``templates`` to ``[]`` or
    ``theory_coords`` to ``""`` only when you want to explicitly disable auto-discovery.
    """
    return {
        'schema_version': 1,
        'headless': True,
        'action': 'auto',
        'project': 'Jobs/SH22',
        'backend': 'DieShiftAnalyze',
        'backend_dirs': {
            'DieShiftAnalyze': '',
            'LayerCompensation': '',
            'DieWarpStudio': '',
        },
        'resume': False,
        'workers': None,
        'memory_mb': None,
        'retries': 3,
        'timeout': 0,
        'skip_failed_measurements': False,
        'omit_error_packages': False,
        'create_cells': False,
        'compress_output': True,
        'result_options': {
            'optimize_drawing': True,
            'tolerance_um': 0.05,
            'corner_angle_deg': 20.0,
            'enable_arc_uniform': True,
            'enable_curve_uniform': True,
            'compact': True,
            'level': 6,
        },
        'bypass_limits': None,
        'skip_drc_limits': None,
        'pose_bin_limits': None,
        'ws_gate': None,
        'save_final_map': True,
        'mark_arc_points': DEFAULT_MARK_ARC_POINTS,
        'marks': None,
        'templates': None,
        'theory_coords': None,
        'layer_definition_file': None,
        'output': '',
        'database': '',
        'log_file': '',
        'log_format': 'text',
        'status_file': '',
        'result_file': '',
        'cancel_file': '',
        'quiet': False,
        'keep_backends': False,
        'save_project': False,
        'no_global_queue': None,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=APP_NAME,
        description='RealDataAnalyse 命令行与无窗口批处理运行入口（完全无 Qt 窗口，支持三大后端与实时日志/状态反馈）。',
    )
    p.add_argument('--headless', '--no-gui', '--no-window', '--cli', dest='headless', action='store_true',
                   help='以完全无窗口模式启动运行（不初始化 Qt，不弹出任何窗口/提示框）')
    p.add_argument('--action', choices=VALID_ACTIONS, default=None,
                   help='无窗口动作：auto（默认，新导入或配合 --resume 续算）、import-and-run、import、run、inspect')
    p.add_argument('--inspect', action='store_true',
                   help='等同于 --headless --action inspect：只检查项目与环境并输出 JSON 摘要')
    p.add_argument('-p', '--project', help='项目文件夹路径（或其中工程 JSON / RealDataAnalyse.project.json）')
    p.add_argument('-c', '--config', help='无窗口 JSON 配置文件路径（兼容 RealDataAnalyse.startup.json）')
    p.add_argument('--backend', help='计算后端：DieShiftAnalyze / LayerCompensation / DieWarpStudio（或 方案一/方案二/方案三）')
    p.add_argument('--backend-dir', help='显式指定当前后端的程序目录')
    p.add_argument('--endpoint', help='显式指定后端 IPC 入口文件路径')
    p.add_argument('--database', help='任务 SQLite 数据库路径（import 目标或 run/resume 源）')
    p.add_argument('-o', '--output', help='最终输出 .oas 路径（默认项目 RealDataAnalyse/Output/<项目名>.oas）')
    p.add_argument('--excel', action='append', default=None,
                   help='显式指定测量/补充 Excel 或 CSV 文件（可重复传入多个）')
    p.add_argument('--dies', type=int, default=None, help='旧式 Measurements Excel 模式的 DIE 数量')
    p.add_argument('--template', action='append', default=None,
                   help='模板图纸路径（.oas/.gds，可重复传入或分号分隔）')
    p.add_argument('--no-template', action='store_true', help='禁用自动发现的模板图纸')
    p.add_argument('--theory-coords', default=None, help='芯片理论位置坐标 Excel（MapSplitStudio PKG_Coords）路径')
    p.add_argument('--no-theory-coords', action='store_true', help='禁用自动发现的理论坐标 Excel')
    p.add_argument('--layer-definition', '--layer-def', dest='layer_definition', default=None,
                   help='显式指定图层定义 .layerdef.json 路径（所有过孔/线路层将自动确保写入结果 OAS 的 G_COMMON）')
    p.add_argument('--resume', dest='resume', action='store_true', default=None,
                   help='若项目存在未完成任务数据库，优先继续续算而非重新导入')
    p.add_argument('--no-resume', dest='resume', action='store_false',
                   help='忽略配置中的 resume=true，强制按全新任务执行')
    p.add_argument('--workers', type=int, default=None, help='并发工作数（0=自动，1～64）')
    p.add_argument('--memory-mb', type=int, default=None, help='内存上限 MB（0=自动，128～1048576）')
    p.add_argument('--retries', type=int, default=None, help='异常自动重试次数（0～10）')
    p.add_argument('--timeout', type=int, default=None, help='任务超时秒数（0=不限计算超时）')

    p.add_argument('--skip-failed-measurements', dest='skip_failed_measurements', action='store_true', default=None,
                   help='启用「忽略测量失败」')
    p.add_argument('--no-skip-failed-measurements', dest='skip_failed_measurements', action='store_false',
                   help='关闭「忽略测量失败」')
    p.add_argument('--omit-error-packages', dest='omit_error_packages', action='store_true', default=None,
                   help='启用「不输出失效封装」')
    p.add_argument('--no-omit-error-packages', dest='omit_error_packages', action='store_false',
                   help='关闭「不输出失效封装」')
    p.add_argument('--create-cells', dest='create_cells', action='store_true', default=None,
                   help='启用「结果自动建Cell」')
    p.add_argument('--no-create-cells', dest='create_cells', action='store_false',
                   help='关闭「结果自动建Cell」')
    p.add_argument('--compress-output', dest='compress_output', action='store_true', default=None,
                   help='启用「结果图纸压缩」')
    p.add_argument('--no-compress-output', dest='compress_output', action='store_false',
                   help='关闭「结果图纸压缩」')
    p.add_argument('--optimize-drawing', dest='optimize_drawing', action='store_true', default=None,
                   help='启用「图纸优化」')
    p.add_argument('--no-optimize-drawing', dest='optimize_drawing', action='store_false',
                   help='关闭「图纸优化」')
    p.add_argument('--opt-tolerance', type=float, default=None, help='图纸优化边界容差 μm（默认 0.05）')
    p.add_argument('--opt-corner-angle', type=float, default=None, help='图纸优化拐角保留阈值 °（默认 20.0）')
    p.add_argument('--opt-arc-uniform', dest='opt_arc_uniform', action='store_true', default=None, help='启用圆弧均匀化')
    p.add_argument('--no-opt-arc-uniform', dest='opt_arc_uniform', action='store_false', help='关闭圆弧均匀化')
    p.add_argument('--opt-curve-uniform', dest='opt_curve_uniform', action='store_true', default=None, help='启用曲线均匀化')
    p.add_argument('--no-opt-curve-uniform', dest='opt_curve_uniform', action='store_false', help='关闭曲线均匀化')
    p.add_argument('--compact', dest='compact', action='store_true', default=None, help='启用「紧凑编码」')
    p.add_argument('--no-compact', dest='compact', action='store_false', help='关闭「紧凑编码」')
    p.add_argument('--compression-level', type=int, default=None, help='紧凑编码压缩等级（1～9）')

    p.add_argument('--bypass-limits', default=None, help='「忽略重构」阈值 X,Y,角度（μm,μm,°），如 2.5,2.5,0.1')
    p.add_argument('--skip-drc-limits', default=None, help='「忽略DRC」阈值 X,Y,角度（μm,μm,°），如 5.0,5.0,0.2')
    p.add_argument('--pose-bin-limits', default=None,
                   help='启用「姿态量化分桶（Cell复用）」步长 X,Y,角度（μm,μm,°），如 2.0,2.0,0.2（最大单DIE偏差±步长/2）')
    p.add_argument('--no-pose-bin', action='store_true', help='禁用项目/配置中的「姿态量化分桶（Cell复用）」')
    p.add_argument('--ws-gate-strategy', choices=(STRATEGY_NONE, STRATEGY_SPEC1_FILL_ORIGINAL), default=None,
                   help='启用「线宽/线距卡控策略」（none 或 spec1_fill_original）')
    p.add_argument('--no-ws-gate', action='store_true', help='禁用项目/配置中的「线宽/线距卡控策略」')
    p.add_argument('--ws-gate-width', type=float, default=None, help='线宽卡控下限 μm')
    p.add_argument('--ws-gate-spacing', type=float, default=None, help='线距卡控下限 μm')
    p.add_argument('--ws-spec1-width', type=float, default=None, help='规格1 线宽下限 μm')
    p.add_argument('--ws-spec1-spacing', type=float, default=None, help='规格1 线距下限 μm')
    p.add_argument('--save-final-map', dest='save_final_map', action='store_true', default=None,
                   help='启用「结束保存Map」（默认开启：整版输出完成后保存高清最终状态 Map PNG 截图）')
    p.add_argument('--no-save-final-map', dest='save_final_map', action='store_false',
                   help='关闭「结束保存Map」（不输出最终状态 Map PNG 截图）')
    p.add_argument('--mark-arc-points', type=int, default=None,
                   help=f'Mark 圆弧精度（完整圆周多段线边数，{MIN_MARK_ARC_POINTS}～{MAX_MARK_ARC_POINTS}，默认 {DEFAULT_MARK_ARC_POINTS}）')

    p.add_argument('--log', help='单文件实时运行日志路径（默认写入项目 logs/RealDataAnalyse_headless_<pid>.log）')
    p.add_argument('--no-global-queue', dest='no_global_queue', action='store_true', default=None,
                   help='绕过机器级 GlobalRunQueue 串行锁（仍保留单任务 SQLite 租约锁和按 endpoint 隔离的后端锁）')
    p.add_argument('--log-format', choices=VALID_LOG_FORMATS, default=None,
                   help='stdout 日志格式：text（默认，可读且正则可解析）或 jsonl（JSON Lines）')
    p.add_argument('--json-events', action='store_true', help='等同于 --log-format jsonl')
    p.add_argument('--status-file', help='原子状态文件 status.json 路径（亦读取 PLP_WF_STATUS_FILE）')
    p.add_argument('--result', help='最终结构化结果 JSON 输出路径')
    p.add_argument('--cancel-file', help='外部安全停止触发文件路径（该文件出现时安全中止并退出码 130）')
    p.add_argument('--quiet', dest='quiet', action='store_true', default=None,
                   help='静默 stdout 输出（日志文件、status.json 与 result JSON 照常写入）')
    p.add_argument('--no-quiet', dest='quiet', action='store_false',
                   help='覆盖配置中的 quiet=true，恢复 stdout 输出')
    p.add_argument('--keep-backends', dest='keep_backends', action='store_true', default=None,
                   help='退出时不关闭联动启动的计算后端进程（默认自动关闭）')
    p.add_argument('--no-keep-backends', dest='keep_backends', action='store_false',
                   help='覆盖配置中的 keep_backends=true，退出时自动关闭联动后端')
    p.add_argument('--save-project', dest='save_project', action='store_true', default=None,
                   help='将新生成的任务数据库/输出路径写回 RealDataAnalyse.project.json')
    p.add_argument('--no-save-project', dest='save_project', action='store_false',
                   help='覆盖配置中的 save_project=true，不写回 RealDataAnalyse.project.json')
    p.add_argument('--dump-config', help='导出标准无窗口配置 JSON 模板到指定路径并退出')
    p.add_argument('--version', action='version', version=f'{APP_NAME} {__version__}')

    # Legacy low-level JSON automation flags (preserved for 100% backward compatibility)
    legacy = p.add_mutually_exclusive_group()
    legacy.add_argument('--run', help='[兼容旧版] 直接按低层运行 JSON 启动 Runner')
    legacy.add_argument('--import-data', help='[兼容旧版] 直接按低层导入 JSON 启动 import_files')
    return p


class _CancelFileWatcher:
    """Watches an optional external cancel-file path and triggers stop_event cleanly."""

    def __init__(self, path: Path | None, stop_event: threading.Event, on_cancel):
        self.path = Path(path).resolve() if path else None
        self.stop_event = stop_event
        self.on_cancel = on_cancel
        self._done = threading.Event()
        self._thread = None
        self.triggered = False

    def start(self) -> None:
        if self.path is None:
            return
        if self.path.exists():
            self.triggered = True
            self.stop_event.set()
            self.on_cancel(f'检测到外部取消文件已存在：{self.path}')
            return

        def _loop():
            while not self._done.wait(0.25):
                if self.stop_event.is_set():
                    return
                try:
                    if self.path.exists():
                        self.triggered = True
                        self.stop_event.set()
                        self.on_cancel(f'检测到外部取消文件，正在安全停止：{self.path}')
                        return
                except OSError:
                    continue

        self._thread = threading.Thread(target=_loop, name='rda-cancel-watch', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._done.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None


def _compute_percent(stage_index: int, stage_total: int, stage_fraction: float = 0.0,
                     completed: int = 0, total: int = 0, *, sealed: int | None = None,
                     published: bool = False) -> int:
    units = overall_progress_units(
        stage_index=stage_index,
        stage_total=stage_total,
        stage_fraction=stage_fraction,
        completed=completed,
        total=total,
        sealed=sealed,
        published=published,
    )
    return max(0, min(100, int(round(units / 100.0))))


def _peek_early_sinks(args: argparse.Namespace) -> dict:
    """Best-effort inspect --config / env JSON for log/status/result/format/quiet before full validation."""
    cfg_raw: dict = {}
    cfg_base = Path.cwd()
    candidates: list[str] = []
    if args.config:
        candidates.append(args.config)
    else:
        for env_key in (ENV_CONFIG_PATH, 'PLP_WF_STARTUP_CONFIG'):
            ev = os.environ.get(env_key, '').strip()
            if ev:
                candidates.append(ev)
                break
        if not candidates:
            try:
                adj = find_startup_config('real_data', base_dir=installation())
                if adj is not None and adj.is_file():
                    candidates.append(str(adj))
            except Exception:
                pass
    for raw_p in candidates:
        try:
            if '\x00' in raw_p:
                continue
            p = Path(os.path.expandvars(raw_p)).expanduser().resolve()
            if p.is_file():
                cfg_raw, cfg_base = _load_headless_json(p)
                break
        except Exception:
            break

    def _safe_path(cli_val, cfg_key, env_key=None) -> Path | None:
        try:
            if cli_val and '\x00' not in str(cli_val):
                return Path(os.path.expandvars(str(cli_val))).expanduser().resolve()
            cv = cfg_raw.get(cfg_key)
            if isinstance(cv, str) and cv.strip() and '\x00' not in cv:
                return _resolve_path_rel(cv, cfg_base)
            if env_key:
                keys = env_key if isinstance(env_key, (tuple, list)) else (env_key,)
                for ek in keys:
                    ev = os.environ.get(ek, '').strip()
                    if ev and '\x00' not in ev:
                        return Path(os.path.expandvars(ev)).expanduser().resolve()
        except (OSError, ValueError):
            pass
        return None

    fmt = 'jsonl' if args.json_events else (args.log_format or str(cfg_raw.get('log_format') or 'text').strip().lower())
    if fmt not in VALID_LOG_FORMATS:
        fmt = 'text'
    quiet = bool(args.quiet) if args.quiet is not None else bool(cfg_raw.get('quiet') in (True, 1, '1', 'true', 'yes', 'on'))
    return dict(
        log_file=_safe_path(args.log, 'log_file', ENV_LOG_PATH),
        status_file=_safe_path(args.status_file, 'status_file', ENV_STATUS_FILE),
        result_file=_safe_path(args.result, 'result_file', ENV_RESULT_FILE),
        log_format=fmt,
        quiet=quiet,
    )


def _find_latest_resumable_db(workspace: Path, saved_db: str) -> Path | None:
    """Find the most appropriate resumable (non-completed) task SQLite DB in workspace."""
    if saved_db:
        cand = Path(saved_db)
        if cand.is_file():
            try:
                m = read_task_metadata(cand)
                if m.get('state') not in ('', 'completed'):
                    return cand.resolve()
            except Exception:
                pass
    tasks_dir = Path(workspace) / 'Tasks'
    if not tasks_dir.is_dir():
        return None
    db_files = []
    for p in tasks_dir.glob('*.sqlite'):
        if p.is_file():
            try:
                db_files.append((p.stat().st_mtime, p))
            except OSError:
                continue
    db_files.sort(key=lambda item: item[0], reverse=True)
    for _, cand in db_files:
        try:
            m = read_task_metadata(cand)
            if m.get('state') not in ('', 'completed'):
                return cand.resolve()
        except Exception:
            continue
    return None


def _resolve_plan(args: argparse.Namespace) -> dict:
    """Merge CLI flags, JSON config, env fallbacks, and project folder config into one validated plan."""
    cfg_raw: dict = {}
    cfg_base = Path.cwd()
    cfg_path: Path | None = None
    cfg_from_implicit_startup = False
    implicit_startup_disabled = False

    explicit_cfg = args.config or os.environ.get(ENV_CONFIG_PATH, '').strip()
    if explicit_cfg:
        if '\x00' in explicit_cfg:
            raise HeadlessConfigError('配置文件路径包含非法空字符')
        cfg_path = Path(os.path.expandvars(explicit_cfg)).expanduser().resolve()
        cfg_raw, cfg_base = _load_headless_json(cfg_path)
    else:
        env_wf_cfg = os.environ.get('PLP_WF_STARTUP_CONFIG', '').strip()
        if env_wf_cfg and '\x00' not in env_wf_cfg:
            p = Path(os.path.expandvars(env_wf_cfg)).expanduser().resolve()
            if p.is_file():
                cfg_path = p
                cfg_raw, cfg_base = _load_headless_json(p)
        if cfg_path is None:
            sc = load_startup_config('real_data', base_dir=installation())
            if sc.config_path is not None and sc.config_path.is_file():
                try:
                    cfg_raw, cfg_base = _load_headless_json(sc.config_path)
                    cfg_path = sc.config_path
                    cfg_from_implicit_startup = True
                    implicit_startup_disabled = bool(sc.explicit_disable)
                except HeadlessConfigError:
                    if not args.project:
                        raise

    env_auto = load_env_automation_defaults()

    # Boolean run modifiers needed early for action resolution
    def _pick_flag_bool(cli_val, cfg_key, default=False) -> bool:
        if cli_val is not None:
            return bool(cli_val)
        if cfg_key in cfg_raw:
            return _parse_bool_strict(cfg_raw[cfg_key], cfg_key, default=default)
        return bool(default)

    resume = _pick_flag_bool(args.resume, 'resume', False)
    keep_backends = _pick_flag_bool(args.keep_backends, 'keep_backends', False)
    save_project = _pick_flag_bool(args.save_project, 'save_project', False)
    quiet = _pick_flag_bool(args.quiet, 'quiet', False)

    action = args.action
    if args.inspect:
        action = 'inspect'
    if action is None:
        raw_action = cfg_raw.get('action')
        if isinstance(raw_action, str) and raw_action.strip():
            action = raw_action.strip().lower()
        else:
            # Honor DieShiftWorkbench V17/V30 auto_start / auto_create_task / auto_compute_panel flags in JSON or env.
            has_auto_start = 'auto_start' in cfg_raw or 'auto_run' in cfg_raw
            auto_start_val = (
                _parse_bool_strict(cfg_raw.get('auto_start', cfg_raw.get('auto_run')), 'auto_start', default=False)
                if has_auto_start else False
            )
            has_auto_create = 'auto_create_task' in cfg_raw or 'PLP_WF_AUTO_CREATE_TASK' in os.environ
            has_auto_compute = 'auto_compute_panel' in cfg_raw or 'PLP_WF_AUTO_COMPUTE_PANEL' in os.environ
            if has_auto_create or has_auto_compute or auto_start_val:
                ac = (
                    _parse_bool_strict(cfg_raw['auto_create_task'], 'auto_create_task', default=env_auto['auto_create_task'])
                    if 'auto_create_task' in cfg_raw else (True if auto_start_val else bool(env_auto['auto_create_task']))
                )
                acp = (
                    _parse_bool_strict(cfg_raw['auto_compute_panel'], 'auto_compute_panel', default=env_auto['auto_compute_panel'])
                    if 'auto_compute_panel' in cfg_raw else (True if auto_start_val else bool(env_auto['auto_compute_panel']))
                )
                if ac and not acp:
                    action = 'import'
                elif (not ac) and acp:
                    action = 'run'
                elif ac and acp:
                    action = 'auto' if resume else 'import-and-run'
                else:
                    action = 'auto'
            else:
                action = 'auto'
    if action not in VALID_ACTIONS:
        raise HeadlessConfigError(f'不支持的 action={action!r}，可选值：{", ".join(VALID_ACTIONS)}')

    log_format = 'jsonl' if args.json_events else (args.log_format or str(cfg_raw.get('log_format') or 'text').strip().lower())
    if log_format not in VALID_LOG_FORMATS:
        raise HeadlessConfigError(f'不支持的 log_format={log_format!r}，可选 text 或 jsonl')

    def _opt_path(cli_val, cfg_key, env_key=None) -> Path | None:
        if cli_val:
            if '\x00' in str(cli_val):
                raise HeadlessConfigError(f'参数 {cfg_key} 路径包含非法空字符')
            return Path(os.path.expandvars(str(cli_val))).expanduser().resolve()
        cv = cfg_raw.get(cfg_key)
        if isinstance(cv, str) and cv.strip():
            return _resolve_path_rel(cv, cfg_base)
        if env_key:
            keys = env_key if isinstance(env_key, (tuple, list)) else (env_key,)
            for ek in keys:
                ev = os.environ.get(ek, '').strip()
                if ev:
                    if '\x00' in ev:
                        raise HeadlessConfigError(f'环境变量 {ek} 路径包含非法空字符')
                    return Path(os.path.expandvars(ev)).expanduser().resolve()
        return None

    log_file = _opt_path(args.log, 'log_file', ENV_LOG_PATH)
    status_file = _opt_path(args.status_file, 'status_file', ENV_STATUS_FILE)
    result_file = _opt_path(args.result, 'result_file', ENV_RESULT_FILE)
    cancel_file = _opt_path(args.cancel_file, 'cancel_file', ENV_CANCEL_FILES)

    # Resolve project folder
    raw_project = args.project
    from_cli_project = bool(raw_project)
    from_env_project = False
    if not raw_project and not implicit_startup_disabled:
        for key in ('project', 'project_folder', 'project_path', 'folder', 'path'):
            v = cfg_raw.get(key)
            if isinstance(v, str) and v.strip():
                raw_project = v.strip()
                break
    if not raw_project:
        for env_key in ('PLP_WF_JOB_DIR', 'PLP_WF_INPUT_DIR'):
            env_job = os.environ.get(env_key, '').strip()
            if env_job:
                raw_project = env_job
                from_env_project = True
                break
    if not raw_project:
        env_name = os.environ.get('PLP_WF_JOB_NAME', '').strip()
        if env_name and '\x00' not in env_name:
            cand = installation() / 'Jobs' / env_name
            if cand.is_dir():
                raw_project = str(cand)
                from_env_project = True
    if not raw_project:
        raise HeadlessConfigError('未指定项目文件夹：请传入 --project <项目目录> 或在 --config JSON 中配置 project')
    if '\x00' in str(raw_project):
        raise HeadlessConfigError('项目路径包含非法空字符')

    if from_cli_project or from_env_project:
        folder = resolve_startup_folder(raw_project, base_dir=Path.cwd(), allow_cwd=True)
        if folder is None or not folder.is_dir():
            folder = resolve_startup_folder(raw_project, base_dir=installation(), allow_cwd=False)
    else:
        folder = resolve_startup_folder(raw_project, base_dir=cfg_base, allow_cwd=False)
        if (folder is None or not folder.is_dir()) and cfg_path is None:
            folder = resolve_startup_folder(raw_project, base_dir=installation(), allow_cwd=False)
    if folder is None or not folder.is_dir():
        raise HeadlessConfigError(f'项目文件夹不存在或无效：{raw_project}')

    # Resolve backend
    raw_backend = args.backend or cfg_raw.get('backend')
    if raw_backend is not None and str(raw_backend).strip():
        matched = match_backend_name(str(raw_backend).strip())
        if matched is None:
            raise HeadlessConfigError(
                f'无法识别的后端名称：{raw_backend!r}（支持 DieShiftAnalyze / LayerCompensation / DieWarpStudio 或 方案一/方案二/方案三）'
            )
        backend = matched
    else:
        saved_manifest = folder / REALDATA_DIRECTORY / 'RealDataAnalyse.project.json'
        saved_be = None
        if saved_manifest.is_file():
            try:
                saved_obj = json.loads(saved_manifest.read_text(encoding='utf-8-sig'))
                saved_be = match_backend_name((saved_obj.get('controls') or {}).get('backend'))
            except (OSError, ValueError, AttributeError):
                saved_be = None
        backend = saved_be or BACKEND_DIE_SHIFT

    try:
        proj_cfg = load_folder(folder, backend=backend)
    except (OSError, ValueError) as exc:
        raise HeadlessConfigError(f'载入项目文件夹失败（{folder}）：{exc}') from exc

    controls = dict(proj_cfg.get('controls') or {})

    # Backend directory (supports backend_dirs and backend_directories aliases)
    raw_backend_dirs = cfg_raw.get('backend_dirs')
    if not isinstance(raw_backend_dirs, dict):
        raw_backend_dirs = cfg_raw.get('backend_directories')
    if not isinstance(raw_backend_dirs, dict):
        raw_backend_dirs = {}
    resolved_backend_dirs = {}
    for k, v in raw_backend_dirs.items():
        if isinstance(v, str) and v.strip():
            resolved_backend_dirs[k] = str(_resolve_path_rel(v, cfg_base))
    cfg_be_dir = cfg_raw.get('backend_dir')
    if isinstance(cfg_be_dir, str) and cfg_be_dir.strip():
        cfg_be_dir = str(_resolve_path_rel(cfg_be_dir, cfg_base))
    else:
        cfg_be_dir = None
    app_dir = _resolve_backend_dir(backend, args.backend_dir, resolved_backend_dirs, cfg_be_dir, controls.get('backend_dir'))

    # Endpoint
    if args.endpoint and str(args.endpoint).strip():
        if '\x00' in args.endpoint:
            raise HeadlessConfigError('--endpoint 路径包含非法空字符')
        endpoint = str(Path(os.path.expandvars(args.endpoint)).expanduser().resolve())
    elif isinstance(cfg_raw.get('endpoint'), str) and cfg_raw['endpoint'].strip():
        endpoint = str(_resolve_path_rel(cfg_raw['endpoint'], cfg_base))
    else:
        endpoint = str(default_endpoint(backend))

    # Resource limits: CLI > config JSON (including aliases) > env > saved controls > 0 (auto)
    def _pick_int(cli_val, cfg_keys, env_val, ctrl_key, lo, hi, allow_zero=True, default=0, allow_float_str=False):
        primary_key = cfg_keys[0] if isinstance(cfg_keys, tuple) else cfg_keys
        keys = cfg_keys if isinstance(cfg_keys, tuple) else (cfg_keys,)
        val = None
        if cli_val is not None:
            val = cli_val
        else:
            for k in keys:
                if k in cfg_raw:
                    raw_v = cfg_raw[k]
                    if raw_v is None or (isinstance(raw_v, str) and not raw_v.strip()):
                        continue
                    val = raw_v
                    break
            if val is None:
                if env_val is not None:
                    val = env_val
                elif ctrl_key in controls and controls[ctrl_key] is not None:
                    val = controls[ctrl_key]
                else:
                    val = default
        if isinstance(val, bool):
            raise HeadlessConfigError(f'参数 {primary_key} 须为整数：{val!r}')
        if isinstance(val, str):
            s = val.strip()
            if _INT_STR_RE.match(s):
                ival = int(s)
            elif allow_float_str:
                try:
                    fv = float(s)
                except ValueError as exc:
                    raise HeadlessConfigError(f'参数 {primary_key} 须为数值：{val!r}') from exc
                if not math.isfinite(fv):
                    raise HeadlessConfigError(f'参数 {primary_key} 须为有限数值：{val!r}')
                ival = int(round(fv))
            else:
                raise HeadlessConfigError(f'参数 {primary_key} 须为整数：{val!r}')
        elif isinstance(val, int):
            ival = val
        elif isinstance(val, float):
            if not math.isfinite(val):
                raise HeadlessConfigError(f'参数 {primary_key} 须为有限数值：{val!r}')
            ival = int(round(val))
        else:
            raise HeadlessConfigError(f'参数 {primary_key} 须为整数：{val!r}')
        if allow_zero and ival == 0:
            return 0
        if not (lo <= ival <= hi):
            raise HeadlessConfigError(f'参数 {primary_key}={ival} 超出有效范围（{lo}～{hi}）')
        return ival

    workers = _pick_int(args.workers, ('workers', 'max_workers'), env_auto['workers'], 'workers', MIN_WORKERS, MAX_WORKERS, True, 0)
    memory_mb = _pick_int(args.memory_mb, ('memory_mb', 'max_memory_mb'), env_auto['memory_mb'], 'memory', MIN_MEMORY_MB, MAX_MEMORY_MB, True, 0, allow_float_str=True)
    retries = _pick_int(args.retries, ('retries',), None, 'retries', 0, 10, True, 3)
    timeout = _pick_int(args.timeout, ('timeout',), None, 'timeout', 0, 86400 * 7, True, 0)

    def _pick_bool(cli_val, cfg_key, ctrl_key, default):
        if cli_val is not None:
            return bool(cli_val)
        if cfg_key in cfg_raw and cfg_raw[cfg_key] is not None:
            return _parse_bool_strict(cfg_raw[cfg_key], cfg_key)
        if ctrl_key in controls and controls[ctrl_key] is not None:
            return bool(controls[ctrl_key])
        return bool(default)

    skip_failed = _pick_bool(args.skip_failed_measurements, 'skip_failed_measurements', 'skip_failed_measurements', False)
    omit_error = _pick_bool(args.omit_error_packages, 'omit_error_packages', 'omit_error_packages', False)
    create_cells = _pick_bool(args.create_cells, 'create_cells', 'create_cells', False)
    compress_output = _pick_bool(args.compress_output, 'compress_output', 'compress_output', True)
    save_final_map = _pick_bool(args.save_final_map, 'save_final_map', 'save_final_map', True)
    no_global_queue = None
    if args.no_global_queue is not None:
        no_global_queue = bool(args.no_global_queue)
    elif 'no_global_queue' in cfg_raw and cfg_raw['no_global_queue'] is not None:
        no_global_queue = _parse_bool_strict(cfg_raw['no_global_queue'], 'no_global_queue')
    elif 'disable_global_queue' in cfg_raw and cfg_raw['disable_global_queue'] is not None:
        no_global_queue = _parse_bool_strict(cfg_raw['disable_global_queue'], 'disable_global_queue')

    def _is_blank_opt(val) -> bool:
        return val is None or (isinstance(val, str) and not val.strip())

    raw_mark_arc = args.mark_arc_points
    explicit_mark_arc_source = raw_mark_arc is not None
    if raw_mark_arc is None and 'mark_arc_points' in cfg_raw and not _is_blank_opt(cfg_raw['mark_arc_points']):
        raw_mark_arc = cfg_raw['mark_arc_points']
        explicit_mark_arc_source = True
    saved_ctrl_mark_arc = (
        controls['mark_arc_points']
        if ('mark_arc_points' in controls and not _is_blank_opt(controls['mark_arc_points']))
        else None
    )
    mark_arc_points_explicit = bool(explicit_mark_arc_source or saved_ctrl_mark_arc is not None)
    if explicit_mark_arc_source:
        if isinstance(raw_mark_arc, (bool, float)):
            raise HeadlessConfigError(f'mark_arc_points 须为整数：{raw_mark_arc!r}')
        try:
            arc_int = int(raw_mark_arc)
        except (TypeError, ValueError, OverflowError) as exc:
            raise HeadlessConfigError(f'mark_arc_points 无效：{raw_mark_arc!r}') from exc
        if not (MIN_MARK_ARC_POINTS <= arc_int <= MAX_MARK_ARC_POINTS):
            raise HeadlessConfigError(
                f'mark_arc_points 超出允许范围（{MIN_MARK_ARC_POINTS}～{MAX_MARK_ARC_POINTS}）：{arc_int}'
            )
        mark_arc_points = arc_int
    elif saved_ctrl_mark_arc is not None:
        # Saved project.json controls follow GUI's forgiving normalization so legacy/edited JSON never blocks runs.
        from .mark_info import normalize_mark_arc_points
        mark_arc_points = normalize_mark_arc_points(saved_ctrl_mark_arc, DEFAULT_MARK_ARC_POINTS)
    else:
        mark_arc_points = DEFAULT_MARK_ARC_POINTS

    if 'marks' in cfg_raw and not _is_blank_opt(cfg_raw['marks']):
        if not isinstance(cfg_raw['marks'], list):
            raise HeadlessConfigError('配置项 marks 须为 JSON 数组')
        marks_list = normalize_mark_list(cfg_raw['marks'])
        marks_explicit = True
    elif 'marks' in cfg_raw and isinstance(cfg_raw['marks'], str) and not cfg_raw['marks'].strip():
        marks_list = []
        marks_explicit = True
    else:
        marks_list = normalize_mark_list(proj_cfg.get('marks') or [])
        marks_explicit = bool(proj_cfg.get('marks_customized')) or bool(marks_list)

    # Result / geometry options (supports both top-level and nested cfg_raw['controls'] from startup/project JSON)
    raw_cfg_controls = cfg_raw.get('controls') if isinstance(cfg_raw.get('controls'), dict) else {}
    cfg_controls = _norm_dict_keys(raw_cfg_controls) if raw_cfg_controls else {}
    saved_ro = controls.get('result_options') if isinstance(controls.get('result_options'), dict) else {}
    raw_cfg_ro = cfg_raw.get('result_options') if 'result_options' in cfg_raw else cfg_controls.get('result_options')
    if raw_cfg_ro is not None and not isinstance(raw_cfg_ro, dict):
        raise HeadlessConfigError('配置项 result_options 须为 JSON 对象')
    cfg_ro = _norm_dict_keys(raw_cfg_ro) if isinstance(raw_cfg_ro, dict) else {}

    def _ro_bool(key: str, default: bool) -> bool:
        if key in cfg_ro and cfg_ro[key] is not None:
            return _parse_bool_strict(cfg_ro[key], f'result_options.{key}')
        if key in saved_ro and saved_ro[key] is not None:
            return bool(saved_ro[key])
        return bool(default)

    def _ro_float(key: str, default: float) -> float:
        raw_v = cfg_ro.get(key) if (key in cfg_ro and cfg_ro[key] is not None) else saved_ro.get(key, default)
        if isinstance(raw_v, bool):
            raise HeadlessConfigError(f'配置项 result_options.{key} 须为数值：{raw_v!r}')
        try:
            fv = float(raw_v)
        except (TypeError, ValueError) as exc:
            raise HeadlessConfigError(f'配置项 result_options.{key} 须为数值：{raw_v!r}') from exc
        if not math.isfinite(fv):
            raise HeadlessConfigError(f'配置项 result_options.{key} 须为有限数值：{raw_v!r}')
        return fv

    def _ro_int(key: str, default: int) -> int:
        raw_v = cfg_ro.get(key) if (key in cfg_ro and cfg_ro[key] is not None) else saved_ro.get(key, default)
        if isinstance(raw_v, bool):
            raise HeadlessConfigError(f'配置项 result_options.{key} 须为整数：{raw_v!r}')
        try:
            iv = int(raw_v)
        except (TypeError, ValueError) as exc:
            raise HeadlessConfigError(f'配置项 result_options.{key} 须为整数：{raw_v!r}') from exc
        return iv

    ro = dict(
        angle=0,
        area=0,
        edge=False,
        share_fixed_rdl=False,
        optimize_drawing=_ro_bool('optimize_drawing', True),
        tolerance_um=_ro_float('tolerance_um', 0.05),
        corner_angle_deg=_ro_float('corner_angle_deg', 20.0),
        enable_arc_uniform=_ro_bool('enable_arc_uniform', True),
        enable_curve_uniform=_ro_bool('enable_curve_uniform', True),
        compact=_ro_bool('compact', True),
        level=_ro_int('level', 6),
    )
    if args.optimize_drawing is not None:
        ro['optimize_drawing'] = bool(args.optimize_drawing)
    if args.opt_tolerance is not None:
        ro['tolerance_um'] = float(args.opt_tolerance)
    if args.opt_corner_angle is not None:
        ro['corner_angle_deg'] = float(args.opt_corner_angle)
    if args.opt_arc_uniform is not None:
        ro['enable_arc_uniform'] = bool(args.opt_arc_uniform)
    if args.opt_curve_uniform is not None:
        ro['enable_curve_uniform'] = bool(args.opt_curve_uniform)
    if args.compact is not None:
        ro['compact'] = bool(args.compact)
    if args.compression_level is not None:
        if not (1 <= args.compression_level <= 9):
            raise HeadlessConfigError(f'--compression-level 须在 1～9 之间，当前为：{args.compression_level}')
        ro['level'] = int(args.compression_level)
    if not (1 <= ro['level'] <= 9):
        raise HeadlessConfigError(f'result_options.level 须在 1～9 之间，当前为：{ro["level"]}')
    try:
        geometry_settings(**ro)
    except (ValueError, TypeError) as exc:
        raise HeadlessConfigError(f'图纸优化/编码参数无效：{exc}') from exc
    explicit_compress_false = (
        args.compress_output is False
        or (cfg_raw.get('compress_output') is False)
        or (cfg_controls.get('compress_output') is False)
    )
    if (not compress_output and not explicit_compress_false
            and (cfg_ro.get('optimize_drawing') is True or cfg_ro.get('compact') is True
                 or args.optimize_drawing is True or args.compact is True)):
        compress_output = True

    # Bypass / skip DRC / pose quantization binning thresholds
    def _cfg_has(key: str) -> bool:
        return key in cfg_raw or key in cfg_controls

    def _cfg_get(key: str, default=None):
        return cfg_raw[key] if key in cfg_raw else cfg_controls.get(key, default)

    def _resolve_triple_threshold(cli_val, *, cli_flag: str, en_key: str, lim_key: str,
                                  disable_cli: bool = False, validator=_safe_nominal_limits):
        if disable_cli:
            return (0.0, 0.0, 0.0)
        if cli_val is not None:
            return _parse_triple_floats(cli_val, cli_flag)
        cfg_en = None
        if _cfg_has(en_key) and _cfg_get(en_key) is not None:
            cfg_en = _parse_bool_strict(_cfg_get(en_key), en_key)
        if cfg_en is False:
            return (0.0, 0.0, 0.0)
        if _cfg_has(lim_key) and _cfg_get(lim_key) is not None:
            raw_lim = _cfg_get(lim_key)
            return _parse_triple_floats(raw_lim, lim_key) if isinstance(raw_lim, str) else validator(raw_lim, lim_key)
        if cfg_en is True or controls.get(en_key) is True:
            return validator(controls.get(lim_key, (0, 0, 0)), lim_key)
        return (0.0, 0.0, 0.0)

    def _safe_pose_bin_limits(raw_val, name: str):
        try:
            return tuple(normalize_pose_bin_limits(raw_val))
        except (ValueError, TypeError) as exc:
            raise HeadlessConfigError(f'参数 {name} 无效：{exc}') from exc

    bypass_limits = _resolve_triple_threshold(
        args.bypass_limits, cli_flag='--bypass-limits', en_key='bypass_enabled', lim_key='bypass_limits',
    )
    skip_drc_limits = _resolve_triple_threshold(
        args.skip_drc_limits, cli_flag='--skip-drc-limits', en_key='skip_drc_enabled', lim_key='skip_drc_limits',
    )
    pose_bin_limits = _resolve_triple_threshold(
        args.pose_bin_limits, cli_flag='--pose-bin-limits', en_key='pose_bin_enabled', lim_key='pose_bin_limits',
        disable_cli=bool(args.no_pose_bin), validator=_safe_pose_bin_limits,
    )

    # W/S gate policy
    raw_cfg_ws = cfg_raw.get('ws_gate')
    if raw_cfg_ws is not None and not isinstance(raw_cfg_ws, dict):
        raise HeadlessConfigError('配置项 ws_gate 须为 JSON 对象或 null')
    ws_base = raw_cfg_ws if isinstance(raw_cfg_ws, dict) else controls.get('ws_gate')
    try:
        ws_gate = normalize_ws_gate(ws_base)
    except (ValueError, TypeError) as exc:
        raise HeadlessConfigError(f'线宽/线距卡控策略配置无效：{exc}') from exc

    if args.no_ws_gate:
        ws_gate = normalize_ws_gate(dict(ws_gate, enabled=False))
    elif any(x is not None for x in (args.ws_gate_strategy, args.ws_gate_width, args.ws_gate_spacing,
                                     args.ws_spec1_width, args.ws_spec1_spacing)):
        ws_upd = dict(ws_gate, enabled=True)
        if args.ws_gate_strategy is not None:
            ws_upd['strategy'] = args.ws_gate_strategy
        if args.ws_gate_width is not None:
            ws_upd['width_um'] = float(args.ws_gate_width)
        if args.ws_gate_spacing is not None:
            ws_upd['spacing_um'] = float(args.ws_gate_spacing)
        if args.ws_spec1_width is not None:
            ws_upd['spec1_width_um'] = float(args.ws_spec1_width)
        if args.ws_spec1_spacing is not None:
            ws_upd['spec1_spacing_um'] = float(args.ws_spec1_spacing)
        try:
            ws_gate = normalize_ws_gate(ws_upd)
        except (ValueError, TypeError) as exc:
            raise HeadlessConfigError(f'线宽/线距卡控参数无效：{exc}') from exc

    # Templates (null in JSON = inherit auto-discovered project templates; [] / "" / no_template=true = disabled)
    cfg_no_tpl = _parse_bool_strict(cfg_raw.get('no_template', False), 'no_template', default=False)
    if args.no_template or cfg_no_tpl:
        templates_list: list[str] = []
    elif args.template:
        raw_parts = []
        for item in args.template:
            raw_parts.extend(split_template_spec(item))
        resolved_parts = []
        for item in raw_parts:
            if '\x00' in str(item):
                raise HeadlessConfigError('--template 路径包含非法空字符')
            cand = Path(os.path.expandvars(str(item))).expanduser()
            if not cand.is_absolute():
                cwd_cand = (Path.cwd() / cand).resolve()
                cand_str = str(cwd_cand) if cwd_cand.exists() else str(item)
            else:
                cand_str = str(cand.resolve())
            resolved_parts.append(cand_str)
        try:
            resolved_tpls = template_files(folder, resolved_parts)
        except (OSError, ValueError) as exc:
            raise HeadlessConfigError(f'模板图纸参数无效：{exc}') from exc
        templates_list = [str(p) for p in resolved_tpls]
    elif ('templates' in cfg_raw and cfg_raw['templates'] is not None) or ('template' in cfg_raw and cfg_raw['template'] is not None):
        raw_t = cfg_raw['templates'] if ('templates' in cfg_raw and cfg_raw['templates'] is not None) else cfg_raw.get('template')
        if not raw_t:
            templates_list = []
        else:
            try:
                parts = raw_t if isinstance(raw_t, list) else split_template_spec(raw_t)
            except ValueError as exc:
                raise HeadlessConfigError(f'模板图纸配置无效：{exc}') from exc
            resolved_parts = []
            for p in parts:
                if not str(p).strip():
                    continue
                if '\x00' in str(p):
                    raise HeadlessConfigError('模板图纸路径包含非法空字符')
                cand = Path(os.path.expandvars(str(p).strip())).expanduser()
                if not cand.is_absolute():
                    cand_proj = (folder / cand).resolve()
                    cand = cand_proj if cand_proj.exists() else (cfg_base / cand).resolve()
                resolved_parts.append(str(cand))
            try:
                templates_list = [str(p) for p in template_files(folder, resolved_parts)]
            except (OSError, ValueError) as exc:
                raise HeadlessConfigError(f'模板图纸配置无效：{exc}') from exc
    else:
        templates_list = list(proj_cfg.get('templates') or [])

    # Theory coordinates Excel (null in JSON = inherit auto-discovered; "" / no_theory_coords=true = disabled)
    cfg_no_tc = _parse_bool_strict(cfg_raw.get('no_theory_coords', False), 'no_theory_coords', default=False)
    if args.no_theory_coords or cfg_no_tc:
        theory_coords = ''
    elif args.theory_coords is not None:
        if '\x00' in args.theory_coords:
            raise HeadlessConfigError('--theory-coords 路径包含非法空字符')
        tc_p = Path(os.path.expandvars(args.theory_coords)).expanduser().resolve()
        if not tc_p.is_file():
            raise HeadlessConfigError(f'指定的理论坐标 Excel 不存在：{tc_p}')
        theory_coords = str(tc_p)
    elif ('theory_coords' in cfg_raw and cfg_raw['theory_coords'] is not None) or (
        'pkg_coords_excel' in cfg_raw and cfg_raw['pkg_coords_excel'] is not None
    ):
        raw_tc = (
            cfg_raw['theory_coords']
            if ('theory_coords' in cfg_raw and cfg_raw['theory_coords'] is not None)
            else cfg_raw['pkg_coords_excel']
        )
        if not isinstance(raw_tc, str):
            raise HeadlessConfigError(f'配置项 theory_coords 须为字符串或 null，当前为：{raw_tc!r}')
        if not raw_tc.strip():
            theory_coords = ''
        else:
            if '\x00' in raw_tc:
                raise HeadlessConfigError('配置项 theory_coords 路径包含非法空字符')
            cand = Path(os.path.expandvars(raw_tc.strip())).expanduser()
            if not cand.is_absolute():
                cand_proj = (folder / cand).resolve()
                cand = cand_proj if cand_proj.is_file() else (cfg_base / cand).resolve()
            if not cand.is_file():
                raise HeadlessConfigError(f'配置中的理论坐标 Excel 不存在：{cand}')
            theory_coords = str(cand.resolve())
    else:
        theory_coords = str(proj_cfg.get('theory_coords') or '')

    # Layer definition (CLI --layer-definition > JSON layer_definition / layer_definition_file > auto-discovery)
    # Guard against cross-project leakage from an implicit EXE-adjacent RealDataAnalyse.startup.json
    # when CLI --project targets a different project folder.
    cfg_layer_def_applies = True
    if cfg_from_implicit_startup and from_cli_project:
        cfg_proj_raw = ''
        for key in ('project', 'project_folder', 'project_path', 'folder', 'path'):
            val = cfg_raw.get(key)
            if isinstance(val, str) and val.strip():
                cfg_proj_raw = val.strip()
                break
        if cfg_proj_raw:
            cfg_proj_folder = resolve_startup_folder(cfg_proj_raw, base_dir=cfg_base, allow_cwd=False)
            if cfg_proj_folder is None or cfg_proj_folder.resolve() != folder.resolve():
                cfg_layer_def_applies = False

    def _has_nonfinite(obj):
        if isinstance(obj, float):
            return not math.isfinite(obj)
        if isinstance(obj, dict):
            return any(_has_nonfinite(v) for v in obj.values())
        if isinstance(obj, list):
            return any(_has_nonfinite(v) for v in obj)
        return False

    explicit_layer_def = None
    explicit_layer_def_path = ''
    layer_def_is_external = False
    if args.layer_definition is not None:
        raw_cli_ld = str(args.layer_definition).strip()
        if not raw_cli_ld:
            raise HeadlessConfigError('--layer-definition 路径不能为空')
        if '\x00' in raw_cli_ld:
            raise HeadlessConfigError('--layer-definition 路径包含非法空字符')
        ld_p = Path(os.path.expandvars(raw_cli_ld)).expanduser().resolve()
        try:
            explicit_layer_def = load_layer_definition_file(ld_p)
            explicit_layer_def_path = str(ld_p)
            layer_def_is_external = True
        except (OSError, ValueError) as exc:
            raise HeadlessConfigError(f'指定的图层定义文件无效：{exc}') from exc
    elif cfg_layer_def_applies and (
        ('layer_definition' in cfg_raw and cfg_raw['layer_definition'] is not None)
        or ('layer_def' in cfg_raw and isinstance(cfg_raw['layer_def'], dict))
    ):
        raw_ld = (
            cfg_raw['layer_definition']
            if ('layer_definition' in cfg_raw and cfg_raw['layer_definition'] is not None)
            else cfg_raw['layer_def']
        )
        if not isinstance(raw_ld, dict):
            raise HeadlessConfigError('配置项 layer_definition 须为 JSON 对象或 null')
        if _has_nonfinite(raw_ld):
            raise HeadlessConfigError('配置项 layer_definition 包含非有限数值（NaN/Infinity）')
        if not _is_valid_layer_definition_dict(raw_ld):
            raise HeadlessConfigError('配置项 layer_definition 缺少有效的 layers 列表')
        explicit_layer_def = copy.deepcopy(raw_ld)
        layer_def_is_external = True
    elif cfg_layer_def_applies:
        for ld_key in ('layer_definition_file', 'layerdef_path', 'layer_def_file', 'layer_definition_path', 'layerdef_file', 'layer_def'):
            if ld_key not in cfg_raw or cfg_raw[ld_key] is None:
                continue
            raw_ldp = cfg_raw[ld_key]
            if not isinstance(raw_ldp, str):
                raise HeadlessConfigError(f'配置项 {ld_key} 须为字符串或 null')
            if not raw_ldp.strip():
                continue
            if '\x00' in raw_ldp:
                raise HeadlessConfigError(f'配置项 {ld_key} 路径包含非法空字符')
            cand = Path(os.path.expandvars(raw_ldp.strip())).expanduser()
            if not cand.is_absolute():
                cand_proj = (folder / cand).resolve()
                cand = cand_proj if cand_proj.is_file() else (cfg_base / cand).resolve()
            try:
                explicit_layer_def = load_layer_definition_file(cand)
                explicit_layer_def_path = str(cand.resolve())
                layer_def_is_external = True
            except (OSError, ValueError) as exc:
                raise HeadlessConfigError(f'配置项 {ld_key} 指定的图层定义文件无效：{exc}') from exc
            break
    if explicit_layer_def is None:
        wb_ld, _wb_src, wb_path = discover_workbench_layer_definition(project_root=folder)
        if wb_ld is not None:
            explicit_layer_def = wb_ld
            explicit_layer_def_path = str(wb_path) if wb_path is not None else ''
            layer_def_is_external = True

    # Measurement / Supplement Excel files
    file_entries = copy.deepcopy(proj_cfg.get('files') or [])
    eff_measurement = proj_cfg.get('measurement')
    eff_supplement = proj_cfg.get('supplement')
    explicit_excel_override = False

    if args.excel:
        explicit_excel_override = True
        explicit_files = []
        for p in args.excel:
            if '\x00' in str(p):
                raise HeadlessConfigError('--excel 路径包含非法空字符')
            ep = Path(os.path.expandvars(str(p))).expanduser().resolve()
            if not ep.is_file():
                raise HeadlessConfigError(f'指定的测量/补充文件不存在：{ep}')
            explicit_files.append(str(ep))
        selected_files = explicit_files
        file_profiles = None
    elif isinstance(cfg_raw.get('files'), list) and cfg_raw['files']:
        explicit_excel_override = True
        selected_files = []
        for item in cfg_raw['files']:
            raw_f = item['path'] if isinstance(item, dict) else item
            if isinstance(item, dict) and not item.get('enabled', True):
                continue
            if not isinstance(raw_f, str) or '\x00' in raw_f:
                raise HeadlessConfigError(f'配置中的测量文件路径无效：{raw_f!r}')
            cand = Path(os.path.expandvars(raw_f)).expanduser()
            if not cand.is_absolute():
                cand_proj = (folder / cand).resolve()
                cand = cand_proj if cand_proj.is_file() else (cfg_base / cand).resolve()
            if not cand.is_file():
                raise HeadlessConfigError(f'配置中的测量文件不存在：{cand}')
            selected_files.append(str(cand.resolve()))
        file_profiles = None
    else:
        selected_files = [entry['path'] for entry in file_entries if entry.get('enabled', True) and Path(entry['path']).is_file()]
        shared_mapping = bool(proj_cfg.get('shared_mapping', True))
        if shared_mapping:
            file_profiles = None
        else:
            shared_prof = proj_cfg.get('profile') or DEFAULT_PROFILE
            file_profiles = {
                entry['path']: copy.deepcopy(entry.get('profile', shared_prof))
                for entry in file_entries if entry.get('enabled', True) and Path(entry['path']).is_file()
            }

    # Re-classify measurement/supplement mode cleanly whenever explicit --excel / JSON files override project discovery.
    if explicit_excel_override:
        if any(classify_supplement_table(p) is not None for p in selected_files):
            eff_measurement = None
            eff_supplement = eff_supplement or dict(mode='supplement')
        else:
            eff_supplement = None
            if eff_measurement:
                meas_roots = set()
                for key in ('root', 'folder'):
                    rv = eff_measurement.get(key)
                    if rv:
                        try:
                            meas_roots.add(Path(rv).resolve())
                        except OSError:
                            pass
                proj_known_files = {str(Path(e['path']).resolve()) for e in file_entries if e.get('path')}
                if not (selected_files and all(p in proj_known_files for p in selected_files)):
                    eff_measurement = None

    # DIE count
    explicit_dies = None
    if args.dies is not None:
        explicit_dies = args.dies
    elif 'dies' in cfg_raw and cfg_raw['dies'] is not None:
        explicit_dies = cfg_raw['dies']
    elif 'die_count' in cfg_raw and cfg_raw['die_count'] is not None:
        explicit_dies = cfg_raw['die_count']

    if explicit_dies is not None:
        if isinstance(explicit_dies, bool):
            raise HeadlessConfigError(f'参数 dies 须为正整数：{explicit_dies!r}')
        try:
            die_count = int(explicit_dies)
        except (TypeError, ValueError) as exc:
            raise HeadlessConfigError(f'参数 dies 须为正整数：{explicit_dies!r}') from exc
        if die_count < 1:
            raise HeadlessConfigError(f'参数 dies 须 >= 1，当前为：{die_count}')
    elif explicit_excel_override and not eff_measurement and not eff_supplement:
        die_count = len(selected_files)
    else:
        die_count = int(controls.get('dies', 0) or 0)
        if die_count <= 0 and not eff_measurement and not eff_supplement and selected_files:
            die_count = len(selected_files)

    # Database & Output paths
    workspace = Path(proj_cfg['workspace']).resolve()
    raw_db = args.database or (cfg_raw.get('database') if isinstance(cfg_raw.get('database'), str) and cfg_raw.get('database').strip() else '')
    if raw_db:
        if '\x00' in str(raw_db):
            raise HeadlessConfigError('任务数据库路径包含非法空字符')
        db_p = Path(os.path.expandvars(str(raw_db))).expanduser()
        if not db_p.is_absolute():
            db_p = (Path.cwd() / db_p).resolve() if args.database else (cfg_base / db_p).resolve()
        explicit_database = str(db_p.resolve())
    else:
        explicit_database = ''

    explicit_output = False
    raw_out = args.output or (cfg_raw.get('output') if isinstance(cfg_raw.get('output'), str) and cfg_raw.get('output').strip() else '')
    if raw_out:
        explicit_output = True
        if '\x00' in str(raw_out):
            raise HeadlessConfigError('输出路径包含非法空字符')
        out_p = Path(os.path.expandvars(str(raw_out))).expanduser()
        if not out_p.is_absolute():
            out_p = (Path.cwd() / out_p).resolve() if args.output else (cfg_base / out_p).resolve()
        output_oas = str(out_p.resolve())
    else:
        env_out_dir = (os.environ.get('PLP_WF_OUTPUT_DIR') or '').strip()
        default_stem = folder.name
        if from_env_project or env_out_dir:
            env_jname = (os.environ.get('PLP_WF_JOB_NAME') or '').strip()
            if env_jname and not re.search(r'[\\/:*?"<>|\x00-\x1f]', env_jname) and env_jname not in ('.', '..'):
                default_stem = env_jname
        if env_out_dir:
            if '\x00' in env_out_dir:
                raise HeadlessConfigError('环境变量 PLP_WF_OUTPUT_DIR 路径包含非法空字符')
            env_out_p = Path(os.path.expandvars(env_out_dir)).expanduser()
            if not env_out_p.is_absolute():
                env_out_p = (Path.cwd() / env_out_p).resolve()
            else:
                env_out_p = env_out_p.resolve()
            output_oas = str((env_out_p / f'{default_stem}.oas').resolve())
            explicit_output = True
        else:
            try:
                output_oas = str(inside(workspace, Path('Output') / f'{default_stem}.oas'))
            except ValueError as exc:
                raise HeadlessConfigError(f'无法生成默认输出路径：{exc}') from exc

    return dict(
        action=action,
        config_path=str(cfg_path) if cfg_path else '',
        folder=str(folder),
        workspace=str(workspace),
        project=str(proj_cfg['project']),
        proj_cfg=proj_cfg,
        backend=backend,
        app_dir=app_dir,
        endpoint=endpoint,
        explicit_database=explicit_database,
        saved_database=str(proj_cfg['database']),
        output=output_oas,
        explicit_output=explicit_output,
        selected_files=selected_files,
        file_entries=file_entries,
        profile=proj_cfg.get('profile') or DEFAULT_PROFILE,
        profiles=file_profiles,
        measurement=eff_measurement,
        supplement=eff_supplement,
        die_count=die_count,
        templates=templates_list,
        template_text=format_templates_text(templates_list),
        theory_coords=theory_coords,
        layer_definition=explicit_layer_def,
        layer_definition_path=explicit_layer_def_path,
        layer_definition_is_external=layer_def_is_external,
        workers=workers,
        memory_mb=memory_mb,
        retries=retries,
        timeout=timeout,
        skip_failed_measurements=skip_failed,
        omit_error_packages=omit_error,
        create_cells=create_cells,
        compress_output=compress_output,
        result_options=ro,
        bypass_limits=bypass_limits,
        skip_drc_limits=skip_drc_limits,
        pose_bin_limits=pose_bin_limits,
        ws_gate=ws_gate,
        save_final_map=save_final_map,
        marks=marks_list,
        marks_explicit=marks_explicit,
        mark_arc_points=mark_arc_points,
        mark_arc_points_explicit=mark_arc_points_explicit,
        resume=resume,
        keep_backends=keep_backends,
        save_project=save_project,
        no_global_queue=no_global_queue,
        log_file=log_file,
        log_format=log_format,
        status_file=status_file,
        result_file=result_file,
        cancel_file=cancel_file,
        quiet=quiet,
    )


def _inspect_project(plan: dict) -> dict:
    """Return read-only diagnostic summary of project inputs, backend availability, and task state."""
    backend = plan['backend']
    backend_app = ''
    backend_found = False
    backend_error = ''
    try:
        app = resolve_app(backend, plan['app_dir'])
        backend_app = str(app)
        backend_found = True
    except FileNotFoundError as exc:
        backend_error = str(exc)

    resumable_cand = _find_latest_resumable_db(Path(plan['workspace']), plan['saved_database'])
    db_candidate = Path(plan['explicit_database'] or (str(resumable_cand) if resumable_cand else plan['saved_database']))
    task_info = dict(exists=False, path=str(db_candidate), state='', count=0, completed=0, failed=0, resumable=False)
    ledger_ld_fallback = None
    if db_candidate.is_file():
        try:
            meta = read_task_metadata(db_candidate)
            if isinstance(meta.get('layer_definition'), dict):
                ledger_ld_fallback = meta['layer_definition']
            disp = meta.get('display_progress') or [0, 0]
            st = str(meta.get('state') or '')
            task_info = dict(
                exists=True,
                path=str(db_candidate),
                state=st,
                count=int(meta.get('count') or 0),
                completed=int(disp[0]) if len(disp) >= 1 else 0,
                failed=int(disp[1]) if len(disp) >= 2 else 0,
                elapsed_seconds=float(meta.get('elapsed_seconds', 0.0) or 0.0),
                resumable=st not in ('', 'completed'),
            )
        except Exception as exc:
            task_info['error'] = str(exc)

    resolved_ld, resolved_ld_src = resolve_layer_definition(
        plan['project'],
        explicit_layer_def=plan.get('layer_definition'),
        project_root=Path(plan['folder']),
        ledger_layer_def=ledger_ld_fallback,
    )
    ld_sum = summarize_layer_definition(resolved_ld)
    req_vr = ld_sum['rows']

    return dict(
        state='completed',
        action='inspect',
        exit_code=EXIT_OK,
        version=__version__,
        folder=plan['folder'],
        project=plan['project'],
        backend=backend,
        backend_display=backend_display_name(backend),
        backend_found=backend_found,
        backend_app=backend_app,
        backend_error=backend_error,
        measurement_mode=(
            plan['measurement'].get('format', 'production_2level') if plan['measurement']
            else ('supplement' if plan['supplement'] else 'legacy_excel')
        ),
        no_layout_output=bool(
            isinstance(plan.get('measurement'), dict)
            and (
                plan['measurement'].get('format') == 'partitions_only'
                or plan['measurement'].get('no_layout_output') is True
            )
        ),
        die_count=plan['die_count'],
        selected_files=list(plan['selected_files']),
        templates=list(plan['templates']),
        theory_coords=plan['theory_coords'],
        layer_definition_source=resolved_ld_src,
        required_via_route_layers=[r['layer_key'] for r in req_vr],
        non_reconstructed_via_route_layers=list(ld_sum['non_recon_layers']),
        mark_layer=ld_sum.get('mark_layer'),
        marks_count=len(plan.get('marks') or ()),
        mark_arc_points=int(plan.get('mark_arc_points', DEFAULT_MARK_ARC_POINTS)),
        output=plan['output'],
        existing_task=task_info,
    )


def _new_task_database_path(workspace: Path, explicit_db: str) -> Path:
    if explicit_db:
        target = Path(explicit_db).resolve()
        if target.exists():
            raise HeadlessConfigError(f'指定的导入任务数据库已存在（如需续算请改用 --action run 或 --resume）：{target}')
        return target
    target = inside(workspace, 'Tasks/measurements.sqlite')
    if target.exists():
        target = target.with_name(
            f'{target.stem}_{time.strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:6]}.sqlite'
        )
    return target


def _run_plan(plan: dict, runlog: HeadlessRunLog, reporter: HeadlessStatusReporter, stop: threading.Event,
              *, transport_override=None) -> tuple[dict, int]:
    """Execute validated headless plan (inspect / import / run / import-and-run / auto)."""
    action = plan['action']
    backend = plan['backend']
    folder = Path(plan['folder'])
    workspace = Path(plan['workspace'])
    project = plan['project']
    output = plan['output']
    result_path_str = str(plan['result_file']) if plan['result_file'] else ''
    started_mono = time.monotonic()

    configure_logging(workspace)

    if action == 'inspect':
        info = _inspect_project(plan)
        runlog.status('完成', f'检查完成 · 后端={info["backend_display"]}（{"就绪" if info["backend_found"] else "未找到"}）· 输入 {len(info["selected_files"])} 文件')
        reporter.update(
            state='success',
            action=action,
            backend=backend,
            progress=100,
            stage='inspect',
            message=f'项目检查完成（输入 {len(info["selected_files"])} 文件）',
            project_folder=plan['folder'],
            project_file=project,
            database=info['existing_task']['path'],
            result_path=result_path_str,
            metrics={'selected_files': len(info['selected_files']), 'die_count': info['die_count']},
            force=True,
        )
        return info, EXIT_OK

    # Shared live state for progress & status.json updates
    live = dict(
        stage='',
        stage_index=0,
        stage_total=6 if backend == BACKEND_LAYER else 8,
        stage_fraction=0.0,
        completed=0,
        sealed=0,
        total=0,
        max_units=0,
        failed=0,
        errors=0,
        spec1=0,
        min_w=None,
        min_s=None,
        last_log_pct=-1,
        last_log_t=0.0,
        warnings=[],
        database='',
    )

    def _monotonic_pct(*, published: bool = False) -> int:
        units = overall_progress_units(
            stage_index=live['stage_index'],
            stage_total=live['stage_total'],
            stage_fraction=live['stage_fraction'],
            completed=live['completed'],
            total=live['total'],
            sealed=live['sealed'] if live['stage_total'] == 8 else None,
            published=published,
        )
        if units > live['max_units']:
            live['max_units'] = units
        return max(0, min(100, int(round(live['max_units'] / 100.0))))

    def _current_metrics() -> dict:
        return dict(
            packages_completed=int(live['completed']),
            packages_total=int(live['total']),
            pass_packages=max(0, int(live['completed']) - int(live['errors'])),
            error_packages=int(live['errors']),
            failed_packages=int(live['failed']),
            spec1_packages=int(live['spec1']),
            min_width_um=live['min_w'],
            min_spacing_um=live['min_s'],
            elapsed_sec=round(max(0.0, time.monotonic() - started_mono), 2),
        )

    def on_progress(update) -> None:
        if isinstance(update, dict):
            if 'backend_busy' in update:
                txt = update.get('text')
                if txt:
                    runlog.write(str(txt), level='INFO')
                return
            if update.get('import_summary'):
                runlog.write(str(update.get('text') or ''), level='INFO')
                return
            if update.get('package_count'):
                live['completed'] = max(live['completed'], int(update.get('current', live['completed']) or 0))
                if update.get('sealed') is not None:
                    live['sealed'] = max(live['sealed'], int(update['sealed']))
                live['total'] = int(update.get('total', live['total']) or 0)
                live['failed'] = int(update.get('failed_packages', live['failed']) or 0)
                err_v = update.get('error_packages')
                if err_v is not None:
                    live['errors'] = max(live['failed'], int(err_v))
                if update.get('spec1_packages') is not None:
                    live['spec1'] = int(update['spec1_packages'])
                if update.get('min_width_um') is not None:
                    live['min_w'] = float(update['min_width_um'])
                if update.get('min_spacing_um') is not None:
                    live['min_s'] = float(update['min_spacing_um'])
                if update.get('stage'):
                    live['stage'] = str(update['stage'])
                    s_idx, s_tot = parse_stage_tag(live['stage'])
                    if s_idx > 0:
                        live['stage_index'] = s_idx
                    if s_tot > 0:
                        live['stage_total'] = s_tot
                pct = _monotonic_pct(published=bool(update.get('published')))
                ws_part = (
                    f' · W/S:{live["min_w"]:.2f}/{live["min_s"]:.2f}'
                    if live['min_w'] is not None and live['min_s'] is not None else ''
                )
                spec1_part = f' · 超规格1 {live["spec1"]}' if live['spec1'] else ''
                detail = (
                    f'{live["stage"]} · 已完成 {live["completed"]}/{live["total"]}'
                    f' · ERROR {live["errors"]} · FAIL {live["failed"]}{spec1_part}{ws_part}'
                ).strip(' ·')
                now = time.monotonic()
                if (pct != live['last_log_pct'] and (pct - live['last_log_pct'] >= 2 or pct in (0, 100))) or (now - live['last_log_t'] >= 2.0):
                    live['last_log_pct'] = pct
                    live['last_log_t'] = now
                    runlog.progress(pct, detail, metrics=_current_metrics())
                reporter.update(
                    state='running',
                    action=action,
                    backend=backend,
                    progress=pct,
                    stage=live['stage'],
                    stage_index=live['stage_index'],
                    stage_total=live['stage_total'],
                    message=detail,
                    project_folder=plan['folder'],
                    project_file=project,
                    database=live['database'],
                    result_path=result_path_str,
                    metrics=_current_metrics(),
                    warnings=live['warnings'],
                )
                return
            if update.get('phase'):
                txt = str(update.get('text') or '')
                has_stage = bool(update.get('stage_index'))
                if has_stage:
                    live['stage_index'] = int(update['stage_index'])
                if update.get('stage_total'):
                    live['stage_total'] = int(update['stage_total'])
                if update.get('stage_fraction') is not None:
                    live['stage_fraction'] = float(update['stage_fraction'])
                if 'completed' in update and update['completed'] is not None:
                    live['completed'] = max(live['completed'], int(update['completed']))
                    if update.get('total') is not None and int(update['total']) > 0:
                        live['total'] = int(update['total'])
                if 'sealed' in update and update['sealed'] is not None:
                    live['sealed'] = max(live['sealed'], int(update['sealed']))
                if txt.startswith('['):
                    live['stage'] = txt.split(' · ')[0]
                if update.get('min_width_um') is not None:
                    live['min_w'] = float(update['min_width_um'])
                if update.get('min_spacing_um') is not None:
                    live['min_s'] = float(update['min_spacing_um'])
                # Unstaged advisory phase (e.g. GlobalRunQueue waiting) must not jump progress via idx==0 fallback.
                if live['stage_index'] > 0 and has_stage:
                    pct = _monotonic_pct()
                else:
                    pct = max(0, min(100, int(round(live['max_units'] / 100.0))))
                runlog.stage(txt, stage_index=live['stage_index'], stage_total=live['stage_total'])
                reporter.update(
                    state='running',
                    action=action,
                    backend=backend,
                    progress=pct,
                    stage=live['stage'] or txt,
                    stage_index=live['stage_index'],
                    stage_total=live['stage_total'],
                    message=txt,
                    project_folder=plan['folder'],
                    project_file=project,
                    database=live['database'],
                    result_path=result_path_str,
                    metrics=_current_metrics(),
                    warnings=live['warnings'],
                )
                return
            txt = str(update.get('text') or '').strip()
            if txt:
                now = time.monotonic()
                if now - live['last_log_t'] >= 0.5:
                    live['last_log_t'] = now
                    runlog.write(txt, level='INFO')
            return
        txt = str(update or '').strip()
        if txt:
            runlog.write(txt, level='INFO')

    # Determine whether to resume existing DB or import fresh task DB
    do_import_step = False
    do_run_step = False
    target_db: Path | None = None

    if action == 'import':
        do_import_step = True
        target_db = _new_task_database_path(workspace, plan['explicit_database'])
    elif action == 'run':
        do_run_step = True
        if plan['explicit_database']:
            cand = Path(plan['explicit_database'])
            if not cand.is_file():
                raise HeadlessConfigError(f'--action run 指定的任务数据库不存在：{cand}')
            target_db = cand.resolve()
        else:
            resumable = _find_latest_resumable_db(workspace, plan['saved_database'])
            if plan['resume'] and resumable is not None:
                target_db = resumable
            else:
                saved_p = Path(plan['saved_database'])
                if saved_p.is_file():
                    target_db = saved_p.resolve()
                elif resumable is not None:
                    target_db = resumable
                else:
                    raise HeadlessConfigError(f'--action run 指定的任务数据库不存在：{saved_p}')
    elif action == 'import-and-run':
        do_import_step = True
        do_run_step = True
        target_db = _new_task_database_path(workspace, plan['explicit_database'])
    else:
        # action == 'auto'
        resumable_db = None
        if plan['explicit_database']:
            cand = Path(plan['explicit_database'])
            if cand.is_file():
                try:
                    m = read_task_metadata(cand)
                    if m.get('state') != 'completed':
                        resumable_db = cand.resolve()
                except Exception as exc:
                    raise HeadlessConfigError(f'任务数据库无法读取：{cand}（{exc}）') from exc
        elif plan['resume']:
            resumable_db = _find_latest_resumable_db(workspace, plan['saved_database'])
        if resumable_db is not None:
            do_import_step = False
            do_run_step = True
            target_db = resumable_db
            runlog.write(f'检测到未完成任务数据库，进入续算模式：{target_db}')
        else:
            do_import_step = True
            do_run_step = True
            target_db = _new_task_database_path(workspace, plan['explicit_database'])

    from .quadrants import is_partitions_only_measurement
    plan_no_layout = is_partitions_only_measurement(plan.get('measurement'))
    live['database'] = str(target_db)
    out_desc = '仅统计良率与失效分布（不输出图纸）' if plan_no_layout else f'输出 {output}'
    runlog.status('运行中', f'项目 {folder.name} · 后端 {backend_display_name(backend)} · {out_desc}')
    reporter.update(
        state='running',
        action=action,
        backend=backend,
        progress=1,
        stage='[0/8] 初始化任务' if backend != BACKEND_LAYER else '[0/6] 初始化任务',
        stage_index=0,
        stage_total=live['stage_total'],
        message=f'准备执行 {action}（后端：{backend_display_name(backend)}）',
        project_folder=plan['folder'],
        project_file=project,
        database=str(target_db),
        result_path=result_path_str,
        metrics=_current_metrics(),
        force=True,
    )
    if stop.is_set():
        raise InterruptedError('检测到外部取消请求，任务已安全中止')

    # Persist ONLY externally supplied (CLI/config/Workbench) layer_definition before import/run
    # so both 2-stage (`--action import` then `--action run`) and resumed runs retain it cleanly.
    synced_ext_ld_path = None
    if plan.get('layer_definition_is_external') and plan.get('layer_definition') is not None:
        synced_ext_ld_path = persist_project_layer_definition(
            folder,
            plan['layer_definition'],
            existing_path=plan.get('layer_definition_path') or None,
        )

    import_result = None
    if do_import_step:
        selected = list(plan['selected_files'])
        if not selected:
            raise HeadlessConfigError(f'项目目录中未发现可用的测量/补充 Excel 或 CSV 文件：{folder}')
        eff_supplement = plan['supplement']
        if not eff_supplement and any(classify_supplement_table(p) is not None for p in selected):
            eff_supplement = dict(mode='supplement')
        geometry = None
        if plan['measurement'] or eff_supplement:
            if transport_override is not None:
                info = transport_override.request('info', stop=stop)['result']
                geometry = nominal_geometry(info)
            else:
                from .instances import connect
                from .transport import adopt_linked_backend
                runlog.write(f'正在启动/连接 {backend_display_name(backend)} 获取工程名义几何…')
                t, info, _ = connect(
                    project, plan['endpoint'], stop, on_progress, plan['timeout'],
                    backend=backend, app_dir=plan['app_dir'],
                    workers=plan['workers'], memory_mb=plan['memory_mb'],
                )
                adopt_linked_backend(t, info)
                geometry = nominal_geometry(info)
                plan['endpoint'] = str(t.endpoint)
        runlog.stage(f'导入测量数据并创建任务数据库：{target_db.name}')
        import_result = import_files(
            selected,
            target_db,
            plan['die_count'],
            plan['workers'],
            stop,
            on_progress,
            plan['profile'],
            plan['profiles'],
            measurement=plan['measurement'],
            project=project,
            endpoint=plan['endpoint'],
            geometry=geometry,
            supplement=eff_supplement,
            skip_failed_measurements=plan['skip_failed_measurements'],
            backend=backend,
            app_dir=plan['app_dir'],
            theory_coords=plan['theory_coords'] or None,
        )
        for w in import_result.get('warnings', ()):
            live['warnings'].append(str(w))
            runlog.write(f'导入警告 · {w}', level='WARNING')
        # Record active layer_definition and marks into the newly created ledger so standalone `--action run` retains them.
        if not plan_no_layout:
            try:
                imp_ld, imp_ld_src = resolve_layer_definition(
                    project,
                    explicit_layer_def=plan.get('layer_definition'),
                    project_root=folder,
                )
                if target_db.is_file():
                    from .storage import Ledger
                    imp_ledger = Ledger(target_db)
                    try:
                        if imp_ld is not None:
                            imp_ledger.set('layer_definition', imp_ld)
                            if imp_ld_src:
                                imp_ledger.set('layer_def_source', imp_ld_src)
                        if plan.get('marks_explicit') or plan.get('marks'):
                            imp_ledger.set('marks', list(plan.get('marks') or []))
                        imp_ledger.set('mark_arc_points', int(plan.get('mark_arc_points', DEFAULT_MARK_ARC_POINTS)))
                    finally:
                        imp_ledger.close()
            except Exception:
                pass
        if plan['save_project']:
            try:
                manifest_output = output
                try:
                    inside(folder, manifest_output)
                except ValueError:
                    manifest_output = str(inside(workspace, Path('Output') / f'{folder.name}.oas'))
                saved_ld_path = (
                    str(synced_ext_ld_path) if synced_ext_ld_path is not None
                    else (plan['proj_cfg'].get('layer_definition_file') or None)
                )
                save_folder(
                    folder, project, plan['file_entries'], str(target_db), manifest_output,
                    plan['profile'], plan['proj_cfg'].get('controls') or {},
                    shared_mapping=bool(plan['proj_cfg'].get('shared_mapping', True)),
                    template=plan['template_text'],
                    measurement=plan['measurement'],
                    excluded_excel=plan['proj_cfg'].get('excluded_excel') or (),
                    theory_coords=plan['theory_coords'],
                    layer_definition_file_path=saved_ld_path,
                    marks=plan['proj_cfg'].get('marks') if plan['proj_cfg'].get('marks_customized') else None,
                    marks_customized=True if plan['proj_cfg'].get('marks_customized') else None,
                )
            except (OSError, ValueError) as exc:
                runlog.write(f'保存项目配置失败（不影响本次运行）：{exc}', level='WARNING')

    if not do_run_step:
        elapsed = round(max(0.0, time.monotonic() - started_mono), 2)
        runlog.output('TASK_DATABASE', target_db)
        imp_no_layout = bool(plan_no_layout or (import_result or {}).get('no_layout_output'))
        summary = f'任务导入完成 · 共 {import_result["packages"]} 封装 · {import_result["dies"]} DIE · 耗时 {elapsed:.2f}s'
        runlog.status('完成', summary)
        out_payload = dict(
            state='imported',
            action=action,
            exit_code=EXIT_OK,
            backend=backend,
            database=str(target_db),
            output='' if imp_no_layout else output,
            no_layout_output=imp_no_layout,
            packages=import_result['packages'],
            dies=import_result['dies'],
            elapsed_sec=elapsed,
            import_result=import_result,
            warnings=list(live['warnings']),
        )
        reporter.update(
            state='warning' if live['warnings'] else 'success',
            action=action,
            backend=backend,
            progress=100,
            stage='import_done',
            message=summary,
            project_folder=plan['folder'],
            project_file=project,
            database=str(target_db),
            result_path=result_path_str,
            outputs={'database': str(target_db)},
            metrics={'packages_total': import_result['packages'], 'elapsed_sec': elapsed},
            warnings=live['warnings'],
            force=True,
        )
        return out_payload, EXIT_OK

    # Run / Resume full panel computation
    meta = read_task_metadata(target_db)
    frozen = meta.get('config') or {}
    # Seed initial resume counts for resumable backends (LayerRunner always recomputes from 0).
    live['total'] = int(meta.get('count', 0) or 0)
    if backend != BACKEND_LAYER:
        prior_sealed = int(meta.get('local_bypass_count', 0) or 0) + sum(
            seg.get('logical_cells', seg.get('receipt', {}).get('cells', 0))
            for seg in (meta.get('sealed_segments') or [])
        )
        prior_disp = meta.get('display_progress') or [0, 0]
        live['sealed'] = max(live['sealed'], int(prior_sealed))
        live['completed'] = max(live['completed'], int(prior_disp[0]) if len(prior_disp) >= 1 else 0, live['sealed'])
        if live['total'] > 0 and live['completed'] > 0:
            live['stage_index'] = 1
            _monotonic_pct()
    # Verify measurement sources have not changed on disk (same guard as GUI do_run)
    for src in [*meta.get('sources', []), *meta.get('coordinate_sources', [])]:
        if sha256(src['path'], stop) != src['sha256']:
            raise HeadlessConfigError(f'测量输入文件已修改（{Path(src["path"]).name}），请重新导入新任务')

    no_layout_mode = bool(
        plan_no_layout
        or meta.get('no_layout_output')
        or is_partitions_only_measurement(meta.get('measurement'))
        or frozen.get('no_layout_output')
    )
    if no_layout_mode:
        warn_msg = (
            '未检测到 TransInfo 坐标换算信息，仅包含 Partition 分区目录：'
            '本次计算将逐象限、逐封装计算并仅输出良率报表与失效分布，不输出正式 OAS 图纸'
        )
        if warn_msg not in live['warnings']:
            live['warnings'].append(warn_msg)
        runlog.write(warn_msg, level='WARNING')

    runner_kwargs = dict(
        database=str(target_db),
        endpoint=plan['endpoint'],
        project=project,
        output=output,
        workers=plan['workers'],
        memory_mb=plan['memory_mb'],
        retries=plan['retries'],
        timeout=plan['timeout'],
        stop=stop,
        progress=on_progress,
        template=plan['template_text'],
        templates=list(plan['templates']) if plan['templates'] else None,
        theory_coords=plan['theory_coords'],
        bypass_limits=plan['bypass_limits'],
        skip_drc_limits=plan['skip_drc_limits'],
        pose_bin_limits=plan['pose_bin_limits'],
        ws_gate=plan['ws_gate'],
        save_final_map=plan.get('save_final_map', True),
        marks=(
            list(plan.get('marks') or [])
            if (plan.get('marks_explicit') or not isinstance(meta.get('marks'), list))
            else None
        ),
        mark_arc_points=(
            int(plan.get('mark_arc_points', DEFAULT_MARK_ARC_POINTS))
            if (plan.get('mark_arc_points_explicit') or meta.get('mark_arc_points') is None)
            else None
        ),
        omit_error_packages=plan['omit_error_packages'],
        create_cells=plan['create_cells'],
        compress_output=plan['compress_output'],
        result_options=dict(plan['result_options']),
        layer_definition=plan.get('layer_definition'),
        backend=backend,
        app_dir=plan['app_dir'],
        track_running_state=False,
        no_layout_output=True if no_layout_mode else None,
        no_global_queue=plan.get('no_global_queue'),
    )
    if transport_override is not None:
        runner_kwargs['transport'] = transport_override
    if backend == BACKEND_LAYER:
        runner_kwargs.update(
            compress_output=None,
            result_options=dict(
                compact=bool(plan['result_options'].get('compact', True)),
                level=int(plan['result_options'].get('level', 6)),
            ),
        )
    if frozen and frozen.get('project') == project:
        if frozen.get('endpoint'):
            runner_kwargs['endpoint'] = frozen['endpoint']
        if frozen.get('output') and not plan['explicit_output']:
            runner_kwargs['output'] = frozen['output']
        if meta.get('state') != 'completed':
            runner_kwargs['create_cells'] = frozen.get('create_cells', True)
            runner_kwargs['omit_error_packages'] = frozen.get('omit_error_packages', False)
            runner_kwargs['compress_output'] = frozen.get('compress_output')
            if 'result_options' in frozen:
                runner_kwargs['result_options'] = frozen['result_options']
            runner_kwargs['bypass_limits'] = frozen.get('bypass_limits', (0, 0, 0))
            runner_kwargs['skip_drc_limits'] = frozen.get('skip_drc_limits', (0, 0, 0))
            runner_kwargs['pose_bin_limits'] = frozen.get('pose_bin_limits', (0, 0, 0))
            runner_kwargs['ws_gate'] = frozen.get('ws_gate')
            if 'templates' in frozen:
                runner_kwargs['templates'] = frozen['templates']
                runner_kwargs['template'] = format_templates_text(frozen['templates'])
            else:
                runner_kwargs['templates'] = None
                runner_kwargs['template'] = frozen.get('template', '')
            runner_kwargs['theory_coords'] = frozen.get('theory_coords', '')
            if frozen.get('output'):
                runner_kwargs['output'] = frozen['output']
        else:
            # Completed DB re-run/re-verify: match frozen policy so Runner.run() does not raise a spurious mismatch.
            runner_kwargs['create_cells'] = frozen.get('create_cells', runner_kwargs['create_cells'])
            runner_kwargs['omit_error_packages'] = frozen.get('omit_error_packages', runner_kwargs['omit_error_packages'])
            if 'compress_output' in frozen:
                runner_kwargs['compress_output'] = frozen['compress_output']
            elif not runner_kwargs['compress_output']:
                runner_kwargs['compress_output'] = None
            if 'result_options' in frozen:
                runner_kwargs['result_options'] = frozen['result_options']
            if 'bypass_limits' in frozen:
                runner_kwargs['bypass_limits'] = frozen['bypass_limits']
            if 'skip_drc_limits' in frozen:
                runner_kwargs['skip_drc_limits'] = frozen['skip_drc_limits']
            if 'pose_bin_limits' in frozen:
                runner_kwargs['pose_bin_limits'] = frozen['pose_bin_limits']
            if 'ws_gate' in frozen:
                runner_kwargs['ws_gate'] = frozen['ws_gate']
            if 'templates' in frozen:
                runner_kwargs['templates'] = frozen['templates']
                runner_kwargs['template'] = format_templates_text(frozen['templates'])
            elif 'template' in frozen:
                runner_kwargs['templates'] = None
                runner_kwargs['template'] = frozen['template']
            if 'theory_coords' in frozen:
                runner_kwargs['theory_coords'] = frozen['theory_coords']

    resolved_run_ld, resolved_run_ld_src = resolve_layer_definition(
        project,
        explicit_layer_def=plan.get('layer_definition'),
        project_root=folder,
        ledger_layer_def=meta.get('layer_definition') if isinstance(meta.get('layer_definition'), dict) else None,
    )
    if resolved_run_ld_src == '任务账本恢复' and meta.get('layer_def_source'):
        resolved_run_ld_src = str(meta['layer_def_source'])
    run_ld_sum = summarize_layer_definition(resolved_run_ld)

    run_res = Runner(**runner_kwargs).run()
    elapsed = round(max(0.0, time.monotonic() - started_mono), 2)

    out_oas = run_res.get('output', '')
    is_no_layout = bool(run_res.get('no_layout_output') or no_layout_mode)
    if is_no_layout:
        out_oas = ''
    comp_xlsx = run_res.get('compensation_excel', '')
    yield_xlsx = run_res.get('yield_excel', '')
    txt_maps = list(run_res.get('txt_maps') or [])
    map_image = run_res.get('map_image', '')

    runlog.output('OUTPUT_OAS', out_oas)
    runlog.output('COMPENSATION_EXCEL', comp_xlsx)
    runlog.output('YIELD_EXCEL', yield_xlsx)
    for tm in txt_maps:
        runlog.output('TXT_MAP', tm)
    runlog.output('MAP_IMAGE', map_image)
    runlog.output('TASK_DATABASE', target_db)

    total_pkgs = int((run_res.get('chip_summary') or {}).get('packages', 0) or meta.get('count', 0) or 0)
    err_pkgs = int(run_res.get('issue_packages', 0) or 0)
    fail_pkgs = int(run_res.get('failed_packages', 0) or 0)
    spec1_pkgs = int(run_res.get('spec1_packages', 0) or 0)
    unm_pkgs = int(run_res.get('unmeasured_original_packages', 0) or 0)
    bypass_orig_pkgs = int(run_res.get('bypass_original_packages', 0) or 0)
    pb_summary = run_res.get('pose_bin_summary') if isinstance(run_res.get('pose_bin_summary'), dict) else None
    pass_pkgs = max(0, total_pkgs - err_pkgs)
    mw = run_res.get('min_width_um')
    ms = run_res.get('min_spacing_um')
    ws_note = f' · W/S:{mw:.2f}/{ms:.2f}' if mw is not None and ms is not None else ''
    unm_note = f' · 无量测原图 {unm_pkgs}' if unm_pkgs else ''
    pb_note = (
        f' · 姿态分桶 {pb_summary.get("eligible_packages", 0)}->{pb_summary.get("unique_bins", 0)} '
        f'({pb_summary.get("compression_ratio", 1.0):.2f}x)'
        if pb_summary and pb_summary.get('eligible_packages') else ''
    )
    mode_note = ' · 仅统计良率与失效分布（未输出图纸）' if is_no_layout else ''
    summary = (
        f'封装 {total_pkgs} · PASS {pass_pkgs} · ERROR {err_pkgs} · FAIL {fail_pkgs}'
        f'{unm_note}{pb_note}{ws_note}{mode_note} · 耗时 {elapsed:.2f}s'
    )

    outputs_map = {
        'output_oas': out_oas,
        'no_layout_output': is_no_layout,
        'error_excel': '',
        'compensation_excel': comp_xlsx,
        'yield_excel': yield_xlsx,
        'txt_maps': txt_maps,
        'map_image': map_image,
        'database': str(target_db),
    }
    final_metrics = {
        'packages_completed': total_pkgs,
        'packages_total': total_pkgs,
        'pass_packages': pass_pkgs,
        'error_packages': err_pkgs,
        'failed_packages': fail_pkgs,
        'spec1_packages': spec1_pkgs,
        'nominal_packages': int(run_res.get('nominal_packages', 0) or 0),
        'bypass_original_packages': bypass_orig_pkgs,
        'pose_bin_summary': pb_summary,
        'unmeasured_original_packages': unm_pkgs,
        'no_layout_output': is_no_layout,
        'layer_definition_source': resolved_run_ld_src,
        'required_via_route_layers': [r['layer_key'] for r in run_ld_sum['rows']],
        'non_reconstructed_via_route_layers': list(run_ld_sum['non_recon_layers']),
        'injected_common_layers': list(run_res.get('injected_common_layers') or []),
        'mark_cell': str(run_res.get('mark_cell') or ''),
        'mark_count': int(run_res.get('mark_count', 0) or 0),
        'mark_sub_cells': int(run_res.get('mark_sub_cells', 0) or 0),
        'mark_layer_key': str(run_res.get('mark_layer_key') or ''),
        'mark_layer_name': str(run_res.get('mark_layer_name') or ''),
        'min_width_um': mw,
        'min_spacing_um': ms,
        'elapsed_sec': elapsed,
    }
    runlog.progress(100, summary, metrics=final_metrics)
    runlog.status('完成', summary)

    run_state = run_res.get('state', 'completed')
    status_state = 'success' if run_state == 'completed' else 'warning'
    exit_code = EXIT_OK if run_state in ('completed', 'completed_with_errors') else EXIT_RUNTIME_ERROR

    full_result = dict(
        run_res,
        action=action,
        exit_code=exit_code,
        backend=backend,
        backend_display=backend_display_name(backend),
        folder=plan['folder'],
        project=project,
        database=str(target_db),
        elapsed_sec=elapsed,
        log_path=str(runlog.path) if runlog.path else '',
        outputs=outputs_map,
        metrics=final_metrics,
        warnings=list(live['warnings']),
    )
    if import_result is not None:
        full_result['import_result'] = import_result

    reporter.update(
        state=status_state,
        action=action,
        backend=backend,
        progress=100,
        stage='done',
        stage_index=live['stage_total'],
        stage_total=live['stage_total'],
        message=summary,
        project_folder=plan['folder'],
        project_file=project,
        database=str(target_db),
        result_path=result_path_str,
        outputs=outputs_map,
        metrics=final_metrics,
        warnings=live['warnings'],
        force=True,
    )
    return full_result, exit_code


def run_cli(argv=None, *, transport_override=None, stdout_stream=None) -> int:
    """Main entry point for completely windowless CLI execution."""
    ensure_stdio_for_headless()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_CONFIG_ERROR

    if args.dump_config:
        dest = Path(os.path.expandvars(args.dump_config)).expanduser().resolve()
        try:
            _atomic_write_json(dest, example_headless_config())
        except OSError as exc:
            print(f'[ERROR] 无法写出配置模板（{dest}）：{exc}', file=sys.stderr, flush=True)
            return EXIT_RUNTIME_ERROR
        print(f'已导出无窗口配置模板：{dest}', flush=True)
        return EXIT_OK

    # Best-effort peek sinks from CLI or --config JSON so even early validation errors report cleanly.
    sinks = _peek_early_sinks(args)
    runlog = HeadlessRunLog(sinks['log_file'], log_format=sinks['log_format'], quiet=sinks['quiet'], stream=stdout_stream)
    reporter = HeadlessStatusReporter(sinks['status_file'])
    early_result = sinks['result_file']

    try:
        plan = _resolve_plan(args)
    except (HeadlessConfigError, ValueError, TypeError) as exc:
        runlog.open()
        reporter.set_log_path(runlog.path)
        err_text = str(exc)
        runlog.status('启动', f'版本 {__version__} · 模式 HEADLESS')
        runlog.write(f'配置或参数校验失败：{err_text}', level='ERROR')
        runlog.status('失败', err_text)
        err_payload = dict(state='error', error_type='ConfigError', message=err_text, exit_code=EXIT_CONFIG_ERROR)
        if early_result is not None:
            try:
                _atomic_write_json(early_result, err_payload)
            except OSError:
                pass
        reporter.update(
            state='failed',
            progress=0,
            stage='config',
            message=err_text,
            result_path=str(early_result) if early_result else '',
            errors=[err_text],
            force=True,
        )
        runlog.status('退出', f'exit_code={EXIT_CONFIG_ERROR}', data={'exit_code': EXIT_CONFIG_ERROR})
        runlog.close()
        return EXIT_CONFIG_ERROR

    # Re-configure log/status/result from merged plan
    runlog.log_format = plan['log_format']
    runlog.quiet = plan['quiet']
    if plan['log_file'] is not None:
        runlog.path = plan['log_file']
    if plan['status_file'] is not None:
        reporter.path = plan['status_file']
    result_file = plan['result_file']

    stop_event = threading.Event()
    cancel_reason = ['']
    cancel_logged = [False]
    installed_signals = {}
    watcher = None
    result_payload = None
    exit_code = EXIT_RUNTIME_ERROR
    prev_limits = None

    def _request_stop_from_thread(reason: str) -> None:
        if not cancel_reason[0]:
            cancel_reason[0] = reason
        stop_event.set()
        cancel_logged[0] = True
        runlog.write(reason, level='WARNING')

    try:
        runlog.open(fallback_dir=Path(plan['workspace']))
        reporter.set_log_path(runlog.path)

        cfg_note = f' · 配置 {Path(plan["config_path"]).name}' if plan['config_path'] else ''
        runlog.status(
            '启动',
            f'版本 {__version__} · 模式 HEADLESS · 动作 {plan["action"]} · 后端 {backend_display_name(plan["backend"])}{cfg_note}',
        )
        if runlog.path is not None:
            runlog.write(f'运行日志：{runlog.path}')

        reporter.update(
            state='starting',
            action=plan['action'],
            backend=plan['backend'],
            progress=0,
            stage='starting',
            message='正在启动无窗口任务',
            project_folder=plan['folder'],
            project_file=plan['project'],
            result_path=str(result_file) if result_file else '',
            force=True,
        )

        # Install lock-free graceful signal handlers (only in main thread).
        if threading.current_thread() is threading.main_thread():
            def _sig_handler(signum, _frame):
                if stop_event.is_set():
                    raise KeyboardInterrupt('收到重复中止信号，立即退出')
                sig_name = signal.Signals(signum).name if hasattr(signal, 'Signals') else str(signum)
                if not cancel_reason[0]:
                    cancel_reason[0] = f'收到系统信号 {sig_name}，正在等待安全点中止任务…'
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

        watcher = _CancelFileWatcher(plan['cancel_file'], stop_event, _request_stop_from_thread)
        watcher.start()

        from die_shift_studio.resources import configure_limits, get_configured_limits
        prev_limits = get_configured_limits()
        if plan['workers'] or plan['memory_mb']:
            eff_w = min(prev_limits[0], int(plan['workers'])) if (prev_limits[0] and plan['workers']) else int(plan['workers'] or prev_limits[0] or 0)
            eff_mb = min(prev_limits[1], int(plan['memory_mb'])) if (prev_limits[1] and plan['memory_mb']) else int(plan['memory_mb'] or prev_limits[1] or 0)
            configure_limits(eff_w, eff_mb)

        result_payload, exit_code = _run_plan(
            plan, runlog, reporter, stop_event, transport_override=transport_override,
        )
    except (InterruptedError, KeyboardInterrupt) as exc:
        reason = cancel_reason[0] or str(exc) or '任务已安全取消'
        if not cancel_logged[0]:
            runlog.write(reason, level='WARNING')
        exit_code = EXIT_CANCELLED
        result_payload = dict(
            state='cancelled',
            action=plan['action'],
            backend=plan['backend'],
            folder=plan['folder'],
            database=reporter.last_database,
            metrics=dict(reporter.last_metrics),
            message=reason,
            exit_code=exit_code,
        )
        runlog.status('已取消', reason)
        reporter.update(
            state='cancelled',
            action=plan['action'],
            backend=plan['backend'],
            progress=None,
            stage='cancelled',
            message=reason,
            project_folder=plan['folder'],
            project_file=plan['project'],
            database=None,
            result_path=str(result_file) if result_file else '',
            metrics=None,
            warnings=None,
            force=True,
        )
    except HeadlessConfigError as exc:
        err_text = str(exc)
        exit_code = EXIT_CONFIG_ERROR
        result_payload = dict(
            state='error',
            error_type='ConfigError',
            action=plan['action'],
            backend=plan['backend'],
            folder=plan['folder'],
            database=reporter.last_database,
            metrics=dict(reporter.last_metrics),
            message=err_text,
            exit_code=exit_code,
        )
        runlog.write(err_text, level='ERROR')
        runlog.status('失败', err_text)
        reporter.update(
            state='failed',
            action=plan['action'],
            backend=plan['backend'],
            progress=None,
            stage='validate',
            message=err_text,
            project_folder=plan['folder'],
            project_file=plan['project'],
            database=None,
            result_path=str(result_file) if result_file else '',
            metrics=None,
            warnings=None,
            errors=[err_text],
            force=True,
        )
    except Exception as exc:
        logging.getLogger('RealDataAnalyse').exception('无窗口运行失败')
        impact = '本次无窗口任务未完成，旧输出图纸已保护未覆盖，已完成封存的封装可继续续算。'
        detail = describe(f'无窗口执行({plan["action"]})', exc, impact)
        first_line = (detail.splitlines() or [str(exc) or type(exc).__name__])[0]
        exit_code = EXIT_RUNTIME_ERROR
        result_payload = dict(
            state='error',
            error_type=type(exc).__name__,
            action=plan['action'],
            backend=plan['backend'],
            folder=plan['folder'],
            database=reporter.last_database,
            metrics=dict(reporter.last_metrics),
            message=str(exc) or type(exc).__name__,
            detail=detail,
            exit_code=exit_code,
        )
        runlog.write(detail, level='ERROR')
        runlog.status('失败', first_line)
        reporter.update(
            state='failed',
            action=plan['action'],
            backend=plan['backend'],
            progress=None,
            stage='failed',
            message=first_line,
            project_folder=plan['folder'],
            project_file=plan['project'],
            database=None,
            result_path=str(result_file) if result_file else '',
            metrics=None,
            warnings=None,
            errors=[detail],
            force=True,
        )
    finally:
        if prev_limits is not None:
            try:
                from die_shift_studio.resources import configure_limits
                configure_limits(prev_limits[0], prev_limits[1])
            except Exception:
                pass
        if watcher is not None:
            watcher.stop()
        for sig, prev in installed_signals.items():
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass
        if plan['keep_backends']:
            try:
                detach_linked_backends()
            except Exception:
                pass
        else:
            try:
                shutdown_linked_backends(log=lambda m: runlog.write(m, level='INFO'))
            except Exception as exc:
                runlog.write(f'关闭联动后端进程时出现告警：{exc}', level='WARNING')
        try:
            cleanup_registered_resources()
        except Exception:
            pass
        if exit_code == EXIT_CANCELLED:
            try:
                private_dirs = [
                    Path(plan['workspace']) / 'Output',
                    Path(plan['workspace']) / 'Cache',
                ]
                scoped_targets = [
                    Path(plan['output']),
                    reporter.path,
                    result_file,
                ]
                cleanup_temp_artifacts(private_dirs, target_files=scoped_targets)
            except Exception:
                pass
        if result_file is not None and result_payload is not None:
            try:
                _atomic_write_json(result_file, result_payload)
                runlog.output('RESULT_JSON', result_file)
            except OSError as exc:
                runlog.write(f'写出结果 JSON 失败（{result_file}）：{exc}', level='WARNING')
        elif plan['action'] == 'inspect' and result_payload is not None and not runlog.quiet:
            if runlog.log_format == 'jsonl':
                runlog.write('INSPECT_RESULT', level='RESULT', data=result_payload)
            else:
                out = stdout_stream if stdout_stream is not None else sys.stdout
                if out is not None:
                    try:
                        out.write(json.dumps(result_payload, ensure_ascii=False, indent=2) + '\n')
                        out.flush()
                    except OSError:
                        pass
        runlog.status('退出', f'exit_code={exit_code}', data={'exit_code': exit_code})
        runlog.close()
    return exit_code


if __name__ == '__main__':
    import multiprocessing
    if any(arg == '--multiprocessing-fork' or arg.startswith('--multiprocessing-fork') for arg in sys.argv[1:]):
        for _blas_var in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
            if not str(os.environ.get(_blas_var, '')).strip():
                os.environ[_blas_var] = '1'
    multiprocessing.freeze_support()
    # Prevent spawned same-EXE ProcessPoolExecutor workers from re-extracting a fresh _MEI* temp dir.
    os.environ.pop('PYINSTALLER_RESET_ENVIRONMENT', None)
    raise SystemExit(run_cli())
