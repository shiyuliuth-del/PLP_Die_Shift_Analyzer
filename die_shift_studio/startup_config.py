"""Executable-adjacent JSON startup configuration for auto-opening a project.

Both ``Die_Shift_Analyze.exe`` and ``RealDataAnalyse.exe`` look for an optional
JSON configuration file placed next to the executable (or repository root in
source mode). When no configuration file exists, both applications start in
their normal default state.
"""
from copy import deepcopy
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import sys

from .jobs import REALDATA_DIRECTORY, installation_root, resolve_project_path, stored_path

SHARED_CONFIG_NAME = 'startup_config.json'
MAX_CONFIG_BYTES = 1024 * 1024
MAX_PROJECT_INSPECT_BYTES = 64 * 1024 * 1024

APP_CONFIG_NAMES = {
    'die_shift': (
        'Die_Shift_Analyze.startup.json',
        'DieShiftAnalyze.startup.json',
        SHARED_CONFIG_NAME,
    ),
    'real_data': (
        'RealDataAnalyse.startup.json',
        'RealDataAnalyze.startup.json',
        SHARED_CONFIG_NAME,
    ),
}

# Ordered tuples guarantee deterministic precedence independent of PYTHONHASHSEED.
_SECTION_ALIASES = {
    'die_shift': (
        'die_shift_analyze',
        'dieshiftanalyze',
        'die_shift',
        'dieshift',
        'die_shift_studio',
        'dieshiftstudio',
    ),
    'real_data': (
        'realdataanalyse',
        'realdataanalyze',
        'real_data_analyse',
        'real_data_analyze',
        'real_data',
        'realdata',
    ),
}

_ENABLE_KEYS = ('auto_open', 'auto_open_project', 'enabled', 'enable')
_PROJECT_KEYS = ('project', 'project_path', 'project_folder', 'folder', 'path')
_LINK_KEYS = ('link', 'auto_link')
_BACKEND_KEYS = ('backend',)
_INITIAL_TAB_KEYS = ('initial_tab', 'default_tab', 'tab')
_BACKEND_DIRS_KEYS = ('backend_dirs', 'backend_directories')
_AUTO_CREATE_TASK_KEYS = ('auto_create_task',)
_AUTO_COMPUTE_PANEL_KEYS = ('auto_compute_panel',)
_AUTO_START_KEYS = ('auto_start', 'auto_run')
_AUTO_CLOSE_ON_FINISH_KEYS = ('auto_close_on_finish',)
_AUTO_CLOSE_ON_ERROR_KEYS = ('auto_close_on_error',)
_HEADLESS_KEYS = ('headless', 'no_gui', 'no_window')
_STATUS_FILE_KEYS = ('status_file',)
_RESULT_FILE_KEYS = ('result_file',)
_CANCEL_FILE_KEYS = ('cancel_file',)
_LOG_FILE_KEYS = ('log_file',)
_WORKERS_KEYS = ('workers', 'max_workers')
_MEMORY_MB_KEYS = ('memory_mb', 'max_memory_mb')
_NO_GLOBAL_QUEUE_KEYS = ('no_global_queue', 'disable_global_queue')
_RESULT_OPTIONS_KEYS = ('result_options',)
_BYPASS_ENABLED_KEYS = ('bypass_enabled',)
_BYPASS_LIMITS_KEYS = ('bypass_limits',)
_SKIP_DRC_ENABLED_KEYS = ('skip_drc_enabled',)
_SKIP_DRC_LIMITS_KEYS = ('skip_drc_limits',)
_POSE_BIN_ENABLED_KEYS = ('pose_bin_enabled',)
_POSE_BIN_LIMITS_KEYS = ('pose_bin_limits',)
_ROLES_KEYS = ('roles',)
_LAYER_ORDER_KEYS = ('layer_order',)
_VISIBILITY_KEYS = ('visibility',)
_LAYER_EXPORTS_KEYS = ('layer_exports',)
_LAYER_COMPENSATION_KEYS = ('layer_compensation',)
_LAYER_DEFINITION_KEYS = ('layer_definition',)
_LAYER_DEFINITION_FILE_KEYS = (
    'layer_definition_file',
    'layerdef_path',
    'layer_def_file',
    'layer_definition_path',
    'layerdef_file',
)
_LAYER_DEF_HYBRID_KEYS = ('layer_def',)
_DIE_SHIFT_DRAWING_SUFFIXES = ('.gds', '.gdsii', '.oas', '.oasis')
_GDS_LAYER_KEY_RE = re.compile(r'^\d+/\d+$')

MIN_WORKERS = 1
MAX_WORKERS = 64
MIN_MEMORY_MB = 128
MAX_MEMORY_MB = 1048576

_INT_STR_RE = re.compile(r'^[+-]?\d+$')
_INITIAL_TAB_ALIASES = {
    'task': 'task',
    'tasks': 'task',
    'task_run': 'task',
    'run': 'task',
    '任务运行': 'task',
    'info': 'info',
    'read': 'info',
    '信息读取': 'info',
    'conversation': 'conversation',
    'ipc': 'conversation',
    '对话与命令': 'conversation',
    'shift': 'shift',
    'offset': 'shift',
    'die_shift': 'shift',
    '偏移': 'shift',
    'process': 'process',
    'proc': 'process',
    '工艺': 'process',
    'settings': 'settings',
    'setting': 'settings',
    '设置': 'settings',
    'output': 'output',
    'export': 'output',
    '输出': 'output',
}
_BACKEND_DIR_KEY_ALIASES = {
    'dieshiftanalyze': 'DieShiftAnalyze',
    'die_shift_analyze': 'DieShiftAnalyze',
    'die_shift': 'DieShiftAnalyze',
    'dieshift': 'DieShiftAnalyze',
    '[方案一]dieshiftanalyze': 'DieShiftAnalyze',
    '【方案一】dieshiftanalyze': 'DieShiftAnalyze',
    '方案一': 'DieShiftAnalyze',
    'scheme1': 'DieShiftAnalyze',
    'layercompensation': 'LayerCompensation',
    'layer_compensation': 'LayerCompensation',
    'dieshiftmethod': 'LayerCompensation',
    'dieshiftmethod2': 'LayerCompensation',
    'die_shift_method': 'LayerCompensation',
    '[方案二]dieshiftmethod': 'LayerCompensation',
    '【方案二】dieshiftmethod': 'LayerCompensation',
    '[方案二]layercompensation': 'LayerCompensation',
    '【方案二】layercompensation': 'LayerCompensation',
    '方案二': 'LayerCompensation',
    'scheme2': 'LayerCompensation',
    'diewarpstudio': 'DieWarpStudio',
    'die_warp_studio': 'DieWarpStudio',
    '[方案三]diewarpstudio': 'DieWarpStudio',
    '【方案三】diewarpstudio': 'DieWarpStudio',
    '方案三': 'DieWarpStudio',
    'scheme3': 'DieWarpStudio',
}
_RDA_SETTINGS_FILE = 'realdataanalyse.project.json'
_RDA_PROJECT_SUFFIXES = ('.dshift.json', '.dwarp.json', '.dmethod.json', '.re_gds.json', '.lcomp.json')


@dataclass(frozen=True)
class StartupConfig:
    config_path: Path | None = None
    enabled: bool = False
    project: Path | None = None
    raw_project: str = ''
    link: bool = True
    backend: str | None = None
    initial_tab: str | None = None
    backend_dirs: dict[str, str] = field(default_factory=dict)
    auto_create_task: bool = False
    auto_compute_panel: bool = False
    auto_start: bool = False
    auto_close_on_finish: bool = False
    auto_close_on_error: bool = False
    headless: bool = False
    status_file: Path | None = None
    result_file: Path | None = None
    cancel_file: Path | None = None
    log_file: Path | None = None
    workers: int | None = None
    memory_mb: int | None = None
    no_global_queue: bool | None = None
    result_options: dict | None = None
    bypass_enabled: bool | None = None
    bypass_limits: list[float] | None = None
    skip_drc_enabled: bool | None = None
    skip_drc_limits: list[float] | None = None
    pose_bin_enabled: bool | None = None
    pose_bin_limits: list[float] | None = None
    explicit_disable: bool = False
    roles: dict[str, str] | None = None
    layer_order: list[str] | None = None
    visibility: dict[str, bool] | None = None
    layer_exports: dict[str, bool] | None = None
    layer_compensation: dict[str, float] | None = None
    layer_definition: dict | None = None
    layer_definition_path: Path | None = None
    fatal_error: bool = False
    warning: str = ''

    @property
    def has_layer_overrides(self) -> bool:
        return any(
            val is not None
            for val in (
                self.roles,
                self.layer_order,
                self.visibility,
                self.layer_exports,
                self.layer_compensation,
                self.layer_definition,
            )
        )

    @property
    def has_compute_overrides(self) -> bool:
        return any(
            val is not None
            for val in (
                self.result_options,
                self.bypass_enabled,
                self.bypass_limits,
                self.skip_drc_enabled,
                self.skip_drc_limits,
                self.pose_bin_enabled,
                self.pose_bin_limits,
            )
        )


def _lookup_with_controls(section, top, keys):
    """Look up keys across section, section['controls'], top, top['controls'] in priority order."""
    sec_ctrl = section.get('controls') if isinstance(section, dict) else None
    top_ctrl = top.get('controls') if isinstance(top, dict) else None
    for mapping in (section, sec_ctrl, top, top_ctrl):
        if isinstance(mapping, dict):
            norm_map = {_norm_key(k): v for k, v in mapping.items()}
            matches = _lookup_all(norm_map, keys)
            if matches:
                return matches
    return []


def _parse_optional_bool_any(section, top, keys, *, field, filename, warnings):
    matches = _lookup_with_controls(section, top, keys)
    if not matches:
        return None
    val = matches[0][1]
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    parsed, warn = _parse_bool(val, None, field=field, filename=filename)
    if warn:
        warnings.append(warn)
        return None
    return parsed


def _parse_optional_triple_limits(section, top, keys, *, field, filename, warnings):
    matches = _lookup_with_controls(section, top, keys)
    if not matches:
        return None
    raw = matches[0][1]
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace('，', ',').split(',')]
        if len(parts) != 3:
            warnings.append(f'启动配置 {filename} 中 {field} 须为 3 个逗号分隔数值，已忽略。')
            return None
        try:
            vals = [float(p) for p in parts]
        except ValueError:
            warnings.append(f'启动配置 {filename} 中 {field} 含有无效数值，已忽略。')
            return None
    elif isinstance(raw, (list, tuple)) and len(raw) == 3:
        vals = []
        for item in raw:
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                warnings.append(f'启动配置 {filename} 中 {field} 须为 3 个非负有限数值，已忽略。')
                return None
            vals.append(float(item))
    else:
        warnings.append(f'启动配置 {filename} 中 {field} 须为 3 元列表 [X, Y, 角度]，已忽略。')
        return None
    for v, hi in zip(vals, (1e9, 1e9, 360.0)):
        if not math.isfinite(v) or not (0.0 <= v <= hi):
            warnings.append(f'启动配置 {filename} 中 {field} 超出有效范围，已忽略。')
            return None
    return [0.0 if v == 0.0 else v for v in vals]


def _parse_result_options(section, top, *, filename, warnings):
    matches = _lookup_with_controls(section, top, _RESULT_OPTIONS_KEYS)
    if not matches:
        return None
    raw = matches[0][1]
    if raw is None:
        return None
    if not isinstance(raw, dict):
        warnings.append(f'启动配置 {filename} 中 result_options 须为 JSON 对象，已忽略。')
        return None
    norm = {_norm_key(k): v for k, v in raw.items()}
    out = {}
    for bkey in ('optimize_drawing', 'enable_arc_uniform', 'enable_curve_uniform', 'compact'):
        if bkey in norm and norm[bkey] is not None:
            parsed, warn = _parse_bool(norm[bkey], None, field=f'result_options.{bkey}', filename=filename)
            if warn:
                warnings.append(warn)
            elif parsed is not None:
                out[bkey] = parsed
    for fkey, lo, hi, inclusive_hi in (('tolerance_um', 0.0, 100.0, True), ('corner_angle_deg', 0.0, 180.0, False)):
        if fkey in norm and norm[fkey] is not None:
            v = norm[fkey]
            fv = float(v) if (not isinstance(v, bool) and isinstance(v, (int, float))) else float('nan')
            ok_hi = (fv <= hi) if inclusive_hi else (fv < hi)
            if not math.isfinite(fv) or not (fv > lo and ok_hi):
                warnings.append(f'启动配置 {filename} 中 result_options.{fkey} 无效（{v!r}），已忽略。')
            else:
                out[fkey] = fv
    if 'level' in norm and norm['level'] is not None:
        lv = norm['level']
        if isinstance(lv, bool) or not isinstance(lv, int) or not (1 <= lv <= 9):
            warnings.append(f'启动配置 {filename} 中 result_options.level 须为 1～9 整数（{lv!r}），已忽略。')
        else:
            out['level'] = int(lv)
    return out if out else None


def _parse_real_data_compute_overrides(section, top, *, filename, warnings):
    ro = _parse_result_options(section, top, filename=filename, warnings=warnings)
    bypass_en = _parse_optional_bool_any(section, top, _BYPASS_ENABLED_KEYS, field='bypass_enabled', filename=filename, warnings=warnings)
    bypass_lim = _parse_optional_triple_limits(section, top, _BYPASS_LIMITS_KEYS, field='bypass_limits', filename=filename, warnings=warnings)
    if bypass_en is None and bypass_lim is not None:
        bypass_en = all(v > 0.0 for v in bypass_lim)
    skip_en = _parse_optional_bool_any(section, top, _SKIP_DRC_ENABLED_KEYS, field='skip_drc_enabled', filename=filename, warnings=warnings)
    skip_lim = _parse_optional_triple_limits(section, top, _SKIP_DRC_LIMITS_KEYS, field='skip_drc_limits', filename=filename, warnings=warnings)
    if skip_en is None and skip_lim is not None:
        skip_en = all(v > 0.0 for v in skip_lim)
    pb_en = _parse_optional_bool_any(section, top, _POSE_BIN_ENABLED_KEYS, field='pose_bin_enabled', filename=filename, warnings=warnings)
    pb_lim = _parse_optional_triple_limits(section, top, _POSE_BIN_LIMITS_KEYS, field='pose_bin_limits', filename=filename, warnings=warnings)
    if pb_en is None and pb_lim is not None:
        pb_en = all(v > 0.0 for v in pb_lim)
    return dict(
        result_options=ro,
        bypass_enabled=bypass_en,
        bypass_limits=bypass_lim,
        skip_drc_enabled=skip_en,
        skip_drc_limits=skip_lim,
        pose_bin_enabled=pb_en,
        pose_bin_limits=pb_lim,
    )


def _norm_key(key):
    return str(key).strip().lower().replace('-', '_').replace(' ', '_')


def _index_mapping(mapping, *, filename):
    """Map normalized keys to values, recording any normalized-key collisions."""
    indexed = {}
    warnings = []
    for k, v in mapping.items():
        nk = _norm_key(k)
        if nk in indexed:
            warnings.append(f'启动配置 {filename} 存在重复键 {k!r}，已保留先出现的配置项')
            continue
        indexed[nk] = v
    return indexed, warnings


def _lookup_all(indexed, keys):
    return [(key, indexed[key]) for key in keys if key in indexed]


def _parse_bool(value, default, *, field, filename):
    if isinstance(value, bool):
        return value, ''
    if isinstance(value, int) and value in (0, 1):
        return bool(value), ''
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ('true', '1', 'yes', 'on'):
            return True, ''
        if text in ('false', '0', 'no', 'off'):
            return False, ''
    return default, f'启动配置 {filename} 中 {field} 字段无效（{value!r}），已按默认状态处理。'


def _parse_env_bool(env_name, default=False):
    raw = os.environ.get(env_name)
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if text in ('1', 'true', 'yes', 'on'):
        return True
    if text in ('0', 'false', 'no', 'off', ''):
        return False
    return default


def _parse_env_workers(env_name='PLP_WF_WORKERS'):
    raw = os.environ.get(env_name)
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or not _INT_STR_RE.match(text):
        return None
    try:
        val = int(text)
    except ValueError:
        return None
    return val if MIN_WORKERS <= val <= MAX_WORKERS else None


def _parse_env_memory_mb(env_name='PLP_WF_MEMORY_LIMIT_GB'):
    raw = os.environ.get(env_name)
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        gb = float(text)
    except ValueError:
        return None
    if not math.isfinite(gb) or gb <= 0.0:
        return None
    mb = int(round(gb * 1024.0))
    return mb if MIN_MEMORY_MB <= mb <= MAX_MEMORY_MB else None


def load_env_automation_defaults():
    """Read optional DieShiftWorkbench V17/V30 automation & resource budget env fallbacks."""
    auto_create = _parse_env_bool('PLP_WF_AUTO_CREATE_TASK', False)
    auto_compute = _parse_env_bool('PLP_WF_AUTO_COMPUTE_PANEL', False)
    auto_close_finish = (
        _parse_env_bool('PLP_WF_AUTO_CLOSE_ON_FINISH', auto_compute)
        if 'PLP_WF_AUTO_CLOSE_ON_FINISH' in os.environ else auto_compute
    )
    auto_close_on_error = _parse_env_bool('PLP_WF_AUTO_CLOSE_ON_ERROR', False)
    headless = _parse_env_bool('PLP_WF_HEADLESS', False)
    return dict(
        auto_create_task=auto_create,
        auto_compute_panel=auto_compute,
        auto_close_on_finish=auto_close_finish,
        auto_close_on_error=auto_close_on_error,
        headless=headless,
        workers=_parse_env_workers(),
        memory_mb=_parse_env_memory_mb(),
    )


_EXE_PREFIXES = {
    'die_shift': ('die_shift_analyze', 'dieshiftanalyze', 'die_shift'),
    'real_data': ('realdataanalyse', 'realdataanalyze', 'real_data_analyse', 'real_data_analyze'),
}


def find_startup_config(app, base_dir=None):
    """Return the highest-priority startup JSON file in ``base_dir``, or ``None``."""
    if app not in APP_CONFIG_NAMES:
        raise ValueError(f'Unknown startup config app: {app!r}')
    try:
        root = Path(base_dir).resolve() if base_dir is not None else installation_root()
    except OSError:
        return None
    names = list(APP_CONFIG_NAMES[app])
    if getattr(sys, 'frozen', False):
        exe_stem = Path(sys.executable).resolve().stem
        low = exe_stem.casefold()
        if exe_stem and any(low.startswith(prefix) for prefix in _EXE_PREFIXES[app]):
            exe_cfg = f'{exe_stem}.startup.json'
            if exe_cfg.casefold() not in {n.casefold() for n in names}:
                names.insert(0, exe_cfg)
    for name in names:
        candidate = root / name
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _resolve_target_path(raw, base_dir, *, app, allow_cwd=False):
    text = raw.strip()
    if '\x00' in text:
        raise ValueError('路径包含非法空字符')
    hint = stored_path(text).expanduser()
    # Reject Windows drive-relative paths like "C:Jobs\\Demo" (drive without root).
    if bool(hint.drive) and not bool(hint.root):
        raise ValueError(f'不支持相对盘符路径（{text}），请使用完整路径或相对程序目录的路径')
    if hint.is_absolute():
        candidate = hint.resolve()
    else:
        cwd_hit = None
        if allow_cwd:
            probe = (Path.cwd() / hint).resolve()
            if probe.exists():
                cwd_hit = probe
        direct = (base_dir / hint).resolve()
        if cwd_hit is not None:
            candidate = cwd_hit
        elif direct.exists():
            candidate = direct
        elif len(hint.parts) == 1:
            job_entry = (base_dir / 'Jobs' / hint.name).resolve()
            job_sub_file = (job_entry / f'{hint.name}.dshift.json').resolve()
            job_file = (base_dir / 'Jobs' / f'{hint.name}.dshift.json').resolve()
            if app == 'real_data' and job_entry.is_dir():
                candidate = job_entry
            elif app == 'die_shift' and job_entry.is_file():
                candidate = job_entry
            elif app == 'die_shift' and job_sub_file.is_file():
                candidate = job_sub_file
            elif app == 'die_shift' and job_entry.is_dir():
                candidate = job_entry
            elif app == 'die_shift' and job_file.is_file():
                candidate = job_file
            else:
                candidate = direct
        else:
            candidate = direct
    if app == 'real_data' and candidate.is_file():
        if candidate.name.casefold() == _RDA_SETTINGS_FILE and candidate.parent.name == REALDATA_DIRECTORY:
            return candidate.parent.parent
        if candidate.suffix.lower() != '.json':
            raise ValueError(f'RealDataAnalyse 启动配置须指向项目文件夹或工程 JSON 文件：{candidate.name}')
        return candidate.parent
    return candidate


def _validate_die_shift_project_file(path):
    """Verify ``path`` is a readable Die Shift Analyze project JSON before GUI load."""
    size = path.stat().st_size
    if size > MAX_PROJECT_INSPECT_BYTES:
        raise ValueError('工程 JSON 体积异常过大')
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict) or 'gds_path' not in data or 'parameters' not in data:
        raise ValueError('不是有效的 Die Shift Analyze 工程 JSON（缺少 gds_path 或 parameters）')
    if data.get('schema_version') not in (1, 2, 3, 4, 5):
        raise ValueError('工程版本不受支持')


def _has_real_data_project(folder):
    """Return True if ``folder`` contains a recognizable RealDataAnalyse project manifest."""
    if (folder / REALDATA_DIRECTORY / 'RealDataAnalyse.project.json').is_file():
        return True
    for child in folder.glob('*.json'):
        try:
            if not child.is_file():
                continue
            low = child.name.casefold()
            if low.endswith(_RDA_PROJECT_SUFFIXES):
                return True
            if child.stat().st_size <= MAX_PROJECT_INSPECT_BYTES:
                data = json.loads(child.read_text(encoding='utf-8-sig'))
                if isinstance(data, dict) and 'gds_path' in data and 'parameters' in data:
                    return True
        except (OSError, UnicodeError, ValueError):
            continue
    return False


def resolve_startup_folder(raw, *, base_dir=None, allow_cwd=False):
    """Resolve a CLI or configured project path to a RealDataAnalyse project folder."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        root = Path(base_dir).resolve() if base_dir is not None else installation_root()
        target = _resolve_target_path(raw, root, app='real_data', allow_cwd=allow_cwd)
        return target if target.is_dir() else None
    except (OSError, ValueError):
        return None


def _resolve_bool_field(section, top, keys, default, *, field, filename, warnings):
    matches = _lookup_all(section, keys)
    if not matches:
        matches = _lookup_all(top, keys)
    if not matches:
        return default
    parsed = []
    for k, v in matches:
        val, w = _parse_bool(v, default, field=k, filename=filename)
        if w:
            warnings.append(w)
        parsed.append((k, val))
    if len(parsed) > 1:
        distinct = {val for _, val in parsed}
        if len(distinct) > 1:
            names = ' / '.join(k for k, _ in parsed)
            warnings.append(f'启动配置 {filename} 中 {names} 开关值冲突，已按保守默认关闭自动打开。')
            return False if field == 'auto_open' else default
        if field != 'headless':
            warnings.append(f'启动配置 {filename} 中存在多个同义开关字段（{" / ".join(k for k, _ in parsed)}）。')
    return parsed[0][1]


def _resolve_optional_bool_with_env(section, top, keys, *, field, filename, warnings, env_fallback=False, default=False):
    """Resolve bool field with section > top-level > env_fallback precedence.

    Invalid JSON values fall back safely to ``default`` (never to ``env_fallback``).
    """
    matches = _lookup_all(section, keys)
    if not matches:
        matches = _lookup_all(top, keys)
    if not matches:
        return bool(env_fallback)
    if len(matches) == 1 and matches[0][1] is None:
        return bool(env_fallback)
    return _resolve_bool_field(section, top, keys, bool(default), field=field, filename=filename, warnings=warnings)


def _resolve_optional_int_limit(section, top, keys, *, lo, hi, field, filename, warnings, env_fallback=None, allow_float=False):
    """Resolve optional positive bounded integer limit with section > top-level > env_fallback precedence.

    - Omitted or JSON ``null`` / empty string falls back to ``env_fallback``.
    - Explicit exact ``0`` means default/auto (``None``, zero warnings, overrides env).
    - Non-zero out-of-range or malformed values warn and fall back to ``None``.
    """
    matches = _lookup_all(section, keys)
    if not matches:
        matches = _lookup_all(top, keys)
    if not matches:
        return env_fallback
    if len(matches) > 1:
        warnings.append(
            f'启动配置 {filename} 包含多个同义字段（{" / ".join(k for k, _ in matches)}），已采用 {matches[0][0]}。'
        )
    key_used, raw = matches[0]
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return env_fallback
    if isinstance(raw, bool):
        warnings.append(f'启动配置 {filename} 中 {key_used} 字段无效（{raw!r}），已回退为默认自动设置。')
        return None
    fval = None
    if isinstance(raw, int):
        if raw == 0:
            return None
        fval = float(raw)
    elif allow_float and isinstance(raw, float) and math.isfinite(raw):
        if raw == 0.0:
            return None
        fval = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if _INT_STR_RE.match(text):
            try:
                ival = int(text)
            except ValueError:
                ival = None
            if ival == 0:
                return None
            if ival is not None:
                fval = float(ival)
        elif allow_float:
            try:
                parsed = float(text)
            except ValueError:
                parsed = None
            if parsed is not None and math.isfinite(parsed):
                if parsed == 0.0:
                    return None
                fval = parsed
    if fval is None:
        warnings.append(f'启动配置 {filename} 中 {key_used} 字段无效（{raw!r}），已回退为默认自动设置。')
        return None
    if lo <= fval <= hi:
        return int(round(fval))
    warnings.append(f'启动配置 {filename} 中 {key_used}={raw!r} 超出有效范围（{lo}～{hi}），已回退为默认自动设置。')
    return None


def normalize_initial_tab(value):
    """Normalize an initial_tab string (from startup JSON or env) to its canonical name."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return _INITIAL_TAB_ALIASES.get(stripped.lower()) or _INITIAL_TAB_ALIASES.get(_norm_key(stripped)) or stripped.lower()


def _parse_initial_tab(section, top, *, filename, warnings):
    matches = _lookup_all(section, _INITIAL_TAB_KEYS) or _lookup_all(top, _INITIAL_TAB_KEYS)
    if not matches:
        return None
    val = matches[0][1]
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    if not isinstance(val, str):
        warnings.append(f'启动配置 {filename} 中 initial_tab 字段须为字符串，已忽略。')
        return None
    return normalize_initial_tab(val)


def _parse_backend_dirs(section, top, base_dir, *, filename, warnings):
    top_matches = _lookup_all(top, _BACKEND_DIRS_KEYS)
    sec_matches = _lookup_all(section, _BACKEND_DIRS_KEYS)
    merged = {}
    for matches in (top_matches, sec_matches):
        if not matches:
            continue
        raw_map = matches[0][1]
        if raw_map is None:
            continue
        if not isinstance(raw_map, dict):
            warnings.append(f'启动配置 {filename} 中 backend_dirs 字段须为 JSON 对象，已忽略。')
            continue
        for raw_key, raw_val in raw_map.items():
            key_text = str(raw_key).strip()
            if not key_text:
                continue
            canonical = (
                _BACKEND_DIR_KEY_ALIASES.get(key_text.lower())
                or _BACKEND_DIR_KEY_ALIASES.get(_norm_key(key_text))
                or key_text
            )
            if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
                merged.pop(canonical, None)
                continue
            if not isinstance(raw_val, str):
                warnings.append(f'启动配置 {filename} 中 backend_dirs[{raw_key!r}] 须为字符串路径，已忽略。')
                continue
            cleaned = raw_val.strip()
            if '\x00' in cleaned:
                warnings.append(f'启动配置 {filename} 中 backend_dirs[{raw_key!r}] 包含非法字符，已忽略。')
                continue
            if len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ':' and (
                len(cleaned) == 2 or cleaned[2] not in ('/', '\\')
            ):
                warnings.append(f'启动配置 {filename} 中 backend_dirs[{raw_key!r}] 不支持盘符相对路径，已忽略。')
                continue
            try:
                hint = stored_path(cleaned).expanduser()
                if bool(hint.drive) and not bool(hint.root):
                    warnings.append(f'启动配置 {filename} 中 backend_dirs[{raw_key!r}] 不支持盘符相对路径，已忽略。')
                    continue
                candidate = hint if hint.is_absolute() else (base_dir / hint)
                resolved = str(candidate.resolve())
            except (OSError, ValueError):
                warnings.append(f'启动配置 {filename} 中 backend_dirs[{raw_key!r}] 路径无效，已忽略。')
                continue
            merged[canonical] = resolved
    return merged


def _pick_field_value(section, top, keys):
    matches = _lookup_all(section, keys)
    if not matches:
        matches = _lookup_all(top, keys)
    if not matches:
        return False, None
    return True, matches[0][1]


def _parse_optional_file_path(section, top, keys, base_dir, *, field_name, filename, warnings, env_keys=()):
    found, raw_val = _pick_field_value(section, top, keys)
    cleaned = None
    if found and raw_val is not None:
        if isinstance(raw_val, str) and not raw_val.strip():
            return None
        if not isinstance(raw_val, str):
            warnings.append(f'启动配置 {filename} 中 {field_name} 字段须为字符串路径，已忽略。')
            return None
        cleaned = raw_val.strip()
    else:
        for env_key in env_keys:
            ev = (os.environ.get(env_key) or '').strip()
            if ev:
                cleaned = ev
                break
    if not cleaned:
        return None
    if '\x00' in cleaned:
        warnings.append(f'启动配置 {filename} 中 {field_name} 包含非法字符，已忽略。')
        return None
    if len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ':' and (
        len(cleaned) == 2 or cleaned[2] not in ('/', '\\')
    ):
        warnings.append(f'启动配置 {filename} 中 {field_name} 不支持盘符相对路径，已忽略。')
        return None
    try:
        hint = stored_path(os.path.expandvars(cleaned)).expanduser()
        if bool(hint.drive) and not bool(hint.root):
            warnings.append(f'启动配置 {filename} 中 {field_name} 不支持盘符相对路径，已忽略。')
            return None
        candidate = hint if hint.is_absolute() else (base_dir / hint)
        return candidate.resolve()
    except (OSError, ValueError):
        warnings.append(f'启动配置 {filename} 中 {field_name} 路径无效，已忽略。')
        return None


def _parse_roles(section, top, *, filename, warnings):
    found, raw_map = _pick_field_value(section, top, _ROLES_KEYS)
    if not found or raw_map is None:
        return None, set()
    if not isinstance(raw_map, dict):
        warnings.append(f'启动配置 {filename} 中 roles 字段须为 JSON 对象，已忽略。')
        return None, set()
    from .layer_roles import EXPORT_ONLY, ROLES, canonical_roles
    out = {}
    implied_exports = set()
    for raw_k, raw_v in raw_map.items():
        if not isinstance(raw_k, str) or not raw_k.strip():
            warnings.append(f'启动配置 {filename} 中 roles 包含无效层号键 {raw_k!r}，已忽略。')
            continue
        key = raw_k.strip()
        if not isinstance(raw_v, str) or not raw_v.strip():
            warnings.append(f'启动配置 {filename} 中 roles[{key!r}] 须为非空用途字符串，已忽略。')
            continue
        role_raw = raw_v.strip()
        canon = canonical_roles({key: role_raw})[key]
        if canon not in ROLES:
            warnings.append(f'启动配置 {filename} 中 roles[{key!r}]={role_raw!r} 不是有效的图层用途，已忽略。')
            continue
        out[key] = canon
        if role_raw == EXPORT_ONLY:
            implied_exports.add(key)
        else:
            implied_exports.discard(key)
    if not out:
        return None, set()
    return out, implied_exports


def _parse_layer_order(section, top, *, filename, warnings):
    found, raw_list = _pick_field_value(section, top, _LAYER_ORDER_KEYS)
    if not found or raw_list is None:
        return None
    if not isinstance(raw_list, list):
        warnings.append(f'启动配置 {filename} 中 layer_order 字段须为层号字符串列表，已忽略。')
        return None
    out = []
    seen = set()
    for item in raw_list:
        if not isinstance(item, str) or not item.strip():
            warnings.append(f'启动配置 {filename} 中 layer_order 包含无效层号 {item!r}，已忽略。')
            continue
        key = item.strip()
        if key not in seen:
            seen.add(key)
            out.append(key)
    if not out:
        return None
    return out


def _parse_bool_layer_map(section, top, keys, *, field_name, filename, warnings):
    found, raw_map = _pick_field_value(section, top, keys)
    if not found or raw_map is None:
        return None
    if not isinstance(raw_map, dict):
        warnings.append(f'启动配置 {filename} 中 {field_name} 字段须为 JSON 对象，已忽略。')
        return None
    out = {}
    for raw_k, raw_v in raw_map.items():
        if not isinstance(raw_k, str) or not raw_k.strip():
            warnings.append(f'启动配置 {filename} 中 {field_name} 包含无效层号键 {raw_k!r}，已忽略。')
            continue
        key = raw_k.strip()
        val, warn = _parse_bool(raw_v, None, field=f'{field_name}[{key!r}]', filename=filename)
        if warn or val is None:
            warnings.append(f'启动配置 {filename} 中 {field_name}[{key!r}]={raw_v!r} 不是有效布尔值，已忽略。')
            continue
        out[key] = bool(val)
    if not out:
        return None
    return out


def _parse_layer_compensation(section, top, *, filename, warnings):
    found, raw_map = _pick_field_value(section, top, _LAYER_COMPENSATION_KEYS)
    if not found or raw_map is None:
        return None
    if not isinstance(raw_map, dict):
        warnings.append(f'启动配置 {filename} 中 layer_compensation 字段须为 JSON 对象，已忽略。')
        return None
    out = {}
    for raw_k, raw_v in raw_map.items():
        if not isinstance(raw_k, str) or not _GDS_LAYER_KEY_RE.fullmatch(raw_k.strip()):
            warnings.append(f'启动配置 {filename} 中 layer_compensation 层号键 {raw_k!r} 无效（须为如 "10/0"），已忽略。')
            continue
        key = raw_k.strip()
        val = None
        if isinstance(raw_v, bool):
            val = None
        elif isinstance(raw_v, (int, float)):
            val = float(raw_v)
        elif isinstance(raw_v, str) and raw_v.strip():
            try:
                val = float(raw_v.strip())
            except ValueError:
                val = None
        if val is None or not math.isfinite(val) or not -1000.0 <= val <= 1000.0:
            warnings.append(f'启动配置 {filename} 中 layer_compensation[{key!r}]={raw_v!r} 无效（须为 −1000 至 +1000 μm），已忽略。')
            continue
        rounded = round(val, 3)
        if rounded == 0.0:
            rounded = 0.0
        out[key] = rounded
    if not out:
        return None
    return out


def _has_nonfinite_float(obj):
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, dict):
        return any(_has_nonfinite_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_nonfinite_float(v) for v in obj)
    return False


def _has_valid_layer_def_rows(candidate):
    if not isinstance(candidate, dict):
        return False
    layers = candidate.get('layers')
    if isinstance(layers, list) and any(isinstance(r, dict) for r in layers):
        return True
    spatial = candidate.get('spatial_stack')
    if isinstance(spatial, dict):
        sp_layers = spatial.get('spatial_layers')
        if isinstance(sp_layers, list) and any(isinstance(r, dict) for r in sp_layers):
            return True
    return False


def _parse_layer_definition(section, top, *, filename, warnings):
    found, raw_val = _pick_field_value(section, top, _LAYER_DEFINITION_KEYS)
    if not found or raw_val is None:
        h_found, h_val = _pick_field_value(section, top, _LAYER_DEF_HYBRID_KEYS)
        if h_found and h_val is not None:
            if isinstance(h_val, dict):
                found, raw_val = True, h_val
            elif isinstance(h_val, str):
                return None
            else:
                warnings.append(f'启动配置 {filename} 中 layer_def 字段须为 JSON 对象或文件路径字符串，已忽略。')
                return None
        else:
            return None
    if not isinstance(raw_val, dict):
        warnings.append(f'启动配置 {filename} 中 layer_definition 字段须为 JSON 对象，已忽略。')
        return None
    if _has_nonfinite_float(raw_val):
        warnings.append(f'启动配置 {filename} 中 layer_definition 包含非有限数值（NaN/Infinity），已忽略。')
        return None
    return deepcopy(raw_val)


def _parse_layer_definition_file(section, top, base_dir, *, filename, warnings, project_base=None):
    found, raw_val = _pick_field_value(section, top, _LAYER_DEFINITION_FILE_KEYS)
    if not found or raw_val is None:
        h_found, h_val = _pick_field_value(section, top, _LAYER_DEF_HYBRID_KEYS)
        if h_found and isinstance(h_val, str):
            found, raw_val = True, h_val
        else:
            return None
    if not isinstance(raw_val, str):
        warnings.append(f'启动配置 {filename} 中 layer_definition_file 字段须为字符串，已忽略。')
        return None
    text = raw_val.strip()
    if not text:
        return None
    if '\x00' in text:
        warnings.append(f'启动配置 {filename} 中 layer_definition_file 包含非法空字符，已忽略。')
        return None
    hint = stored_path(text).expanduser()
    if bool(hint.drive) and not bool(hint.root):
        warnings.append(f'启动配置 {filename} 中 layer_definition_file 不支持相对盘符路径，已忽略。')
        return None
    try:
        if hint.is_absolute():
            resolved = hint.resolve()
        else:
            cand_proj = (project_base / hint).resolve() if project_base is not None else None
            resolved = cand_proj if (cand_proj is not None and cand_proj.is_file()) else (base_dir / hint).resolve()
    except OSError as exc:
        warnings.append(f'启动配置 {filename} 中 layer_definition_file 路径无法解析，已忽略：{exc}')
        return None
    return resolved


def _load_layer_definition_from_file(def_path, *, filename, warnings, require_layers_list=True):
    if def_path is None:
        return None
    if not def_path.is_file():
        warnings.append(f'启动配置 {filename} 指定的图层定义文件不存在，已忽略：{def_path}')
        return None
    try:
        if def_path.stat().st_size > 16 * 1024 * 1024:
            warnings.append(f'启动配置 {filename} 指定的图层定义文件体积超过 16 MB，已忽略：{def_path.name}')
            return None
        loaded_ld = json.loads(def_path.read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, ValueError) as exc:
        warnings.append(f'启动配置 {filename} 指定的图层定义文件读取失败，已忽略：{exc}')
        return None
    if not isinstance(loaded_ld, dict) or _has_nonfinite_float(loaded_ld):
        warnings.append(f'启动配置 {filename} 指定的图层定义文件格式无效或含非有限数值，已忽略：{def_path.name}')
        return None
    candidate = loaded_ld
    if not _has_valid_layer_def_rows(candidate) and isinstance(loaded_ld.get('layer_definition'), dict):
        candidate = loaded_ld['layer_definition']
    if require_layers_list and not _has_valid_layer_def_rows(candidate):
        warnings.append(f'启动配置 {filename} 指定的图层定义文件缺少有效的 layers 列表，已忽略：{def_path.name}')
        return None
    return deepcopy(candidate)


def apply_startup_layer_overrides(project, cfg, *, available_layers=None, auto_roles=None, is_new_project=False):
    """Apply optional DieShiftWorkbench layer-definition overrides onto a project dict.

    Returns ``(updated_project, changed, explicit_compensation)`` where:
    - Fields omitted (``None``) in ``cfg`` leave the original project values untouched.
    - ``explicit_compensation`` retains explicit ``0.0`` overrides so GUI spinboxes
      reflect ``0.0`` instead of falling back to role defaults.
    """
    if cfg is None or not cfg.has_layer_overrides:
        return project, False, {}
    out = deepcopy(project) if project else {'schema_version': 5}
    layer_list = list(available_layers) if available_layers is not None else None
    layer_set = set(layer_list) if layer_list is not None else None
    orig_roles = dict(out.get('roles') or (auto_roles or {}))
    changed = False
    topology_changed = False

    if cfg.roles is not None:
        base_roles = dict(orig_roles)
        stage_hints = dict(out.get('stage_hints') or {}) if 'stage_hints' in out else None
        selectability = dict(out.get('selectability') or {}) if 'selectability' in out else None
        for k, role in cfg.roles.items():
            if layer_set is not None and k not in layer_set:
                continue
            if base_roles.get(k) != role:
                changed = True
                topology_changed = True
                if stage_hints is not None:
                    stage_hints.pop(k, None)
                if selectability is not None:
                    selectability[k] = (role == '固定RDL')
            base_roles[k] = role
        out['roles'] = base_roles
        if stage_hints is not None:
            out['stage_hints'] = stage_hints
        if selectability is not None:
            out['selectability'] = selectability

    if cfg.layer_order is not None:
        old_saved = list(out.get('layer_order') or ())
        override_order = [k for k in cfg.layer_order if layer_set is None or k in layer_set]
        if override_order:
            if layer_list is not None:
                old_effective = list(dict.fromkeys([k for k in old_saved if k in layer_set] + layer_list))
                tail = [k for k in old_effective if k not in override_order]
            else:
                old_effective = list(dict.fromkeys(old_saved))
                tail = [k for k in old_effective if k not in override_order]
            new_order = list(dict.fromkeys([*override_order, *tail]))
            if new_order != old_effective:
                changed = True
                topology_changed = True
            out['layer_order'] = new_order

    if topology_changed:
        out.pop('partition_snapshot', None)
        out.pop('saved_results', None)

    if cfg.visibility is not None:
        from .layer_roles import NON_PARTICIPATING
        vis = dict(out.get('visibility') or {})
        for k, flag in cfg.visibility.items():
            if layer_set is not None and k not in layer_set:
                continue
            old_vis = vis.get(k, orig_roles.get(k, '不参与') not in NON_PARTICIPATING)
            if old_vis is not bool(flag):
                changed = True
            vis[k] = bool(flag)
        out['visibility'] = vis

    if cfg.layer_exports is not None:
        exp = dict(out.get('layer_exports') or {})
        if not exp and not is_new_project and orig_roles:
            from .layer_roles import default_export
            exp = {k: default_export(r) for k, r in orig_roles.items()}
        for k, flag in cfg.layer_exports.items():
            if layer_set is not None and k not in layer_set:
                continue
            if exp.get(k) is not bool(flag):
                changed = True
            exp[k] = bool(flag)
        out['layer_exports'] = exp

    explicit_comp = {}
    if cfg.layer_compensation is not None:
        comp = dict(out.get('layer_compensation') or {})
        for k, val in cfg.layer_compensation.items():
            if layer_set is not None and k not in layer_set:
                continue
            rounded = round(float(val), 3)
            if rounded == 0.0:
                rounded = 0.0
            old_val = round(float(comp.get(k, 0.0)), 3)
            if old_val != rounded:
                changed = True
            explicit_comp[k] = rounded
            if rounded:
                comp[k] = rounded
            else:
                comp.pop(k, None)
        out['layer_compensation'] = comp

    if cfg.layer_definition is not None:
        if out.get('layer_definition') != cfg.layer_definition:
            changed = True
        out['layer_definition'] = deepcopy(cfg.layer_definition)

    return out, changed, explicit_comp


def load_startup_config(app, base_dir=None, *, config_path=None):
    """Load executable-adjacent startup JSON config for ``app`` ('die_shift' | 'real_data').

    Never raises on missing files, permission errors, malformed JSON, or invalid targets;
    returns ``StartupConfig(enabled=False)`` (with an optional ``warning``)
    so the caller stays cleanly in default startup state.
    """
    if app not in APP_CONFIG_NAMES:
        raise ValueError(f'Unknown startup config app: {app!r}')
    if config_path is not None:
        try:
            path = Path(config_path).resolve()
            if not path.is_file():
                return StartupConfig()
        except OSError as exc:
            return StartupConfig(warning=f'启动配置路径无法访问，已按默认状态启动：{exc}')
    else:
        path = find_startup_config(app, base_dir=base_dir)
        if path is None:
            return StartupConfig()

    env_defaults = load_env_automation_defaults()
    cancel_env_keys = ('REALDATA_CANCEL_FILE', 'PLP_WF_CANCEL_FILE') if app == 'real_data' else ('PLP_WF_CANCEL_FILE',)
    log_env_keys = ('REALDATA_LOG_PATH',) if app == 'real_data' else ()
    early_env_fields = dict(
        auto_close_on_error=env_defaults['auto_close_on_error'],
        headless=env_defaults['headless'],
        status_file=_parse_optional_file_path(
            {}, {}, (), Path.cwd(),
            field_name='status_file', filename=path.name, warnings=[], env_keys=('PLP_WF_STATUS_FILE',),
        ),
        result_file=_parse_optional_file_path(
            {}, {}, (), Path.cwd(),
            field_name='result_file', filename=path.name, warnings=[], env_keys=('PLP_WF_RESULT_FILE',),
        ),
        cancel_file=_parse_optional_file_path(
            {}, {}, (), Path.cwd(),
            field_name='cancel_file', filename=path.name, warnings=[], env_keys=cancel_env_keys,
        ),
        log_file=_parse_optional_file_path(
            {}, {}, (), Path.cwd(),
            field_name='log_file', filename=path.name, warnings=[], env_keys=log_env_keys,
        ),
    )

    try:
        size = path.stat().st_size
        if size > MAX_CONFIG_BYTES:
            return StartupConfig(
                config_path=path,
                **early_env_fields,
                fatal_error=True,
                warning=f'启动配置 {path.name} 体积超过 1 MB，已忽略并按默认状态启动。',
            )
        raw_text = path.read_text(encoding='utf-8-sig')
        payload = json.loads(raw_text)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        return StartupConfig(
            config_path=path,
            **early_env_fields,
            fatal_error=True,
            warning=f'启动配置 {path.name} 读取或解析失败，已按默认状态启动：{exc}',
        )

    if not isinstance(payload, dict):
        return StartupConfig(
            config_path=path,
            **early_env_fields,
            fatal_error=True,
            warning=f'启动配置 {path.name} 顶层须为 JSON 对象，已按默认状态启动。',
        )

    top, warnings = _index_mapping(payload, filename=path.name)
    matched_sections = [alias for alias in _SECTION_ALIASES[app] if alias in top]
    if len(matched_sections) > 1:
        warnings.append(
            f'启动配置 {path.name} 包含多个同义应用配置节（{" / ".join(matched_sections)}），已按优先级采用 {matched_sections[0]}。'
        )
    section = {}
    if matched_sections:
        alias = matched_sections[0]
        sub = top[alias]
        if sub is None:
            section = {}
        elif isinstance(sub, dict):
            section, sec_warns = _index_mapping(sub, filename=path.name)
            warnings.extend(sec_warns)
        else:
            return StartupConfig(
                config_path=path,
                **early_env_fields,
                fatal_error=True,
                warning=f'启动配置 {path.name} 中 {alias} 节须为 JSON 对象，已按默认状态启动。',
            )

    # Parse optional UI, backend directory, headless/workflow control, and DieShiftWorkbench
    # layer-definition hints even when auto_open is false or no project is specified.
    initial_tab = _parse_initial_tab(section, top, filename=path.name, warnings=warnings)
    backend_dirs = _parse_backend_dirs(section, top, path.parent, filename=path.name, warnings=warnings)
    headless = _resolve_optional_bool_with_env(
        section, top, _HEADLESS_KEYS,
        field='headless', filename=path.name, warnings=warnings,
        env_fallback=env_defaults['headless'], default=False,
    )
    status_file = _parse_optional_file_path(
        section, top, _STATUS_FILE_KEYS, path.parent,
        field_name='status_file', filename=path.name, warnings=warnings, env_keys=('PLP_WF_STATUS_FILE',),
    )
    result_file = _parse_optional_file_path(
        section, top, _RESULT_FILE_KEYS, path.parent,
        field_name='result_file', filename=path.name, warnings=warnings, env_keys=('PLP_WF_RESULT_FILE',),
    )
    cancel_file = _parse_optional_file_path(
        section, top, _CANCEL_FILE_KEYS, path.parent,
        field_name='cancel_file', filename=path.name, warnings=warnings, env_keys=cancel_env_keys,
    )
    log_file = _parse_optional_file_path(
        section, top, _LOG_FILE_KEYS, path.parent,
        field_name='log_file', filename=path.name, warnings=warnings, env_keys=log_env_keys,
    )
    auto_close_on_error = _resolve_optional_bool_with_env(
        section, top, _AUTO_CLOSE_ON_ERROR_KEYS,
        field='auto_close_on_error', filename=path.name, warnings=warnings,
        env_fallback=env_defaults['auto_close_on_error'], default=False,
    )
    wf_common = dict(
        headless=headless,
        status_file=status_file,
        result_file=result_file,
        cancel_file=cancel_file,
        log_file=log_file,
        auto_close_on_error=auto_close_on_error,
    )
    # Extract target project raw string early so relative layer_definition_file paths
    # can resolve against the target project folder as well as the startup JSON directory,
    # and callers always know whether this config targets a specific project.
    sec_proj_matches = _lookup_all(section, _PROJECT_KEYS)
    top_proj_matches = _lookup_all(top, _PROJECT_KEYS)
    proj_matches = sec_proj_matches if sec_proj_matches else top_proj_matches
    proj_val = proj_matches[0][1] if proj_matches else None
    if isinstance(proj_val, str):
        raw_project = proj_val.strip()
    elif proj_val is not None:
        raw_project = str(proj_val)
    else:
        raw_project = ''
    project_base_hint = None
    if raw_project and '\x00' not in raw_project:
        try:
            pb = resolve_startup_folder(raw_project, base_dir=path.parent, allow_cwd=False)
            if pb is not None and pb.is_dir():
                project_base_hint = pb
        except Exception:
            project_base_hint = None

    layer_fields = {}
    if app == 'die_shift':
        parsed_roles, implied_exports = _parse_roles(section, top, filename=path.name, warnings=warnings)
        parsed_order = _parse_layer_order(section, top, filename=path.name, warnings=warnings)
        parsed_visibility = _parse_bool_layer_map(
            section, top, _VISIBILITY_KEYS, field_name='visibility', filename=path.name, warnings=warnings,
        )
        parsed_exports = _parse_bool_layer_map(
            section, top, _LAYER_EXPORTS_KEYS, field_name='layer_exports', filename=path.name, warnings=warnings,
        )
        if implied_exports:
            merged_exports = dict(parsed_exports or {})
            for k in implied_exports:
                merged_exports.setdefault(k, True)
            parsed_exports = merged_exports
        parsed_comp = _parse_layer_compensation(section, top, filename=path.name, warnings=warnings)
        parsed_def = _parse_layer_definition(section, top, filename=path.name, warnings=warnings)
        parsed_def_path = _parse_layer_definition_file(
            section, top, path.parent, filename=path.name, warnings=warnings, project_base=project_base_hint,
        )
        effective_def_path = None
        if parsed_def is None and parsed_def_path is not None:
            parsed_def = _load_layer_definition_from_file(
                parsed_def_path, filename=path.name, warnings=warnings, require_layers_list=False,
            )
            if parsed_def is not None:
                effective_def_path = parsed_def_path
        layer_fields = dict(
            roles=parsed_roles,
            layer_order=parsed_order,
            visibility=parsed_visibility,
            layer_exports=parsed_exports,
            layer_compensation=parsed_comp,
            layer_definition=parsed_def,
            layer_definition_path=effective_def_path,
        )
    else:
        parsed_def = _parse_layer_definition(section, top, filename=path.name, warnings=warnings)
        # Shared startup_config.json may carry an arbitrary die_shift-only layer_definition stub
        # without a plp_layer_definition.v1 'layers' / 'spatial_stack.spatial_layers' list; ignore cleanly.
        if parsed_def is not None and not _has_valid_layer_def_rows(parsed_def):
            parsed_def = None
        parsed_def_path = _parse_layer_definition_file(
            section, top, path.parent, filename=path.name, warnings=warnings, project_base=project_base_hint,
        )
        effective_def_path = None
        if parsed_def is None and parsed_def_path is not None:
            parsed_def = _load_layer_definition_from_file(
                parsed_def_path, filename=path.name, warnings=warnings, require_layers_list=True,
            )
            if parsed_def is not None:
                effective_def_path = parsed_def_path
        layer_fields = dict(
            layer_definition=parsed_def,
            layer_definition_path=effective_def_path,
            **_parse_real_data_compute_overrides(section, top, filename=path.name, warnings=warnings),
        )

    no_global_queue = None
    if app == 'real_data':
        ngq_matches = _lookup_all(section, _NO_GLOBAL_QUEUE_KEYS) or _lookup_all(top, _NO_GLOBAL_QUEUE_KEYS)
        if ngq_matches:
            raw_ngq = ngq_matches[0][1]
            if raw_ngq is not None:
                parsed_ngq, ngq_warn = _parse_bool(raw_ngq, None, field='no_global_queue', filename=path.name)
                if ngq_warn:
                    warnings.append(ngq_warn)
                else:
                    no_global_queue = parsed_ngq

    # Determine enable flag: section overrides top-level; defaults to True when omitted.
    enabled = _resolve_bool_field(section, top, _ENABLE_KEYS, True, field='auto_open', filename=path.name, warnings=warnings)
    if not enabled:
        ds_workers = None
        ds_memory_mb = None
        if app == 'die_shift':
            ds_workers = _resolve_optional_int_limit(
                section, top, _WORKERS_KEYS,
                lo=MIN_WORKERS, hi=MAX_WORKERS,
                field='workers', filename=path.name, warnings=warnings,
                env_fallback=None,
                allow_float=False,
            )
            ds_memory_mb = _resolve_optional_int_limit(
                section, top, _MEMORY_MB_KEYS,
                lo=MIN_MEMORY_MB, hi=MAX_MEMORY_MB,
                field='memory_mb', filename=path.name, warnings=warnings,
                env_fallback=None,
                allow_float=True,
            )
        return StartupConfig(
            config_path=path,
            enabled=False,
            raw_project=raw_project,
            initial_tab=initial_tab,
            backend_dirs=backend_dirs,
            workers=ds_workers,
            memory_mb=ds_memory_mb,
            no_global_queue=no_global_queue,
            **wf_common,
            explicit_disable=True,
            **layer_fields,
            warning='；'.join(warnings),
        )

    # Parse resource quotas before project-presence early returns so quota-only startup JSONs
    # paired with CLI --project still apply workers/memory_mb cleanly for both apps.
    workers = _resolve_optional_int_limit(
        section, top, _WORKERS_KEYS,
        lo=MIN_WORKERS, hi=MAX_WORKERS,
        field='workers', filename=path.name, warnings=warnings,
        env_fallback=env_defaults['workers'],
        allow_float=False,
    )
    memory_mb = _resolve_optional_int_limit(
        section, top, _MEMORY_MB_KEYS,
        lo=MIN_MEMORY_MB, hi=MAX_MEMORY_MB,
        field='memory_mb', filename=path.name, warnings=warnings,
        env_fallback=env_defaults['memory_mb'],
        allow_float=True,
    )

    # Determine target project: section overrides top-level (even empty string / null disables).
    if len(proj_matches) > 1:
        warnings.append(
            f'启动配置 {path.name} 包含多个工程路径字段（{" / ".join(k for k, _ in proj_matches)}），已采用 {proj_matches[0][0]}。'
        )

    if proj_val is None or (isinstance(proj_val, str) and not raw_project):
        return StartupConfig(
            config_path=path,
            enabled=False,
            initial_tab=initial_tab,
            backend_dirs=backend_dirs,
            workers=workers,
            memory_mb=memory_mb,
            no_global_queue=no_global_queue,
            **wf_common,
            **layer_fields,
            warning='；'.join(warnings),
        )
    if not isinstance(proj_val, str):
        warnings.append(f'启动配置 {path.name} 的工程路径字段须为字符串，已按默认状态启动。')
        return StartupConfig(
            config_path=path,
            enabled=False,
            raw_project=raw_project,
            initial_tab=initial_tab,
            backend_dirs=backend_dirs,
            **wf_common,
            **layer_fields,
            fatal_error=True,
            warning='；'.join(warnings),
        )

    try:
        target = _resolve_target_path(raw_project, path.parent, app=app)
    except (OSError, ValueError) as exc:
        warnings.append(f'启动配置 {path.name} 的工程路径无效，已按默认状态启动：{exc}')
        return StartupConfig(
            config_path=path,
            enabled=False,
            raw_project=raw_project,
            initial_tab=initial_tab,
            backend_dirs=backend_dirs,
            **wf_common,
            **layer_fields,
            fatal_error=True,
            warning='；'.join(warnings),
        )

    try:
        if app == 'die_shift':
            if not target.exists():
                warnings.append(f'启动配置 {path.name} 指定的工程不存在，已按默认状态启动：{target}')
                return StartupConfig(
                    config_path=path,
                    enabled=False,
                    raw_project=raw_project,
                    initial_tab=initial_tab,
                    backend_dirs=backend_dirs,
                    **wf_common,
                    **layer_fields,
                    fatal_error=True,
                    warning='；'.join(warnings),
                )
            if target.is_file() and target.suffix.lower() in _DIE_SHIFT_DRAWING_SUFFIXES:
                pass
            else:
                target = resolve_project_path(target)
                if not target.is_file():
                    warnings.append(f'启动配置 {path.name} 指定的工程文件不存在，已按默认状态启动：{target}')
                    return StartupConfig(
                        config_path=path,
                        enabled=False,
                        raw_project=raw_project,
                        initial_tab=initial_tab,
                        backend_dirs=backend_dirs,
                        **wf_common,
                        **layer_fields,
                        fatal_error=True,
                        warning='；'.join(warnings),
                    )
                _validate_die_shift_project_file(target)
        else:
            if not target.is_dir():
                warnings.append(f'启动配置 {path.name} 指定的项目文件夹不存在，已按默认状态启动：{target}')
                return StartupConfig(
                    config_path=path,
                    enabled=False,
                    raw_project=raw_project,
                    initial_tab=initial_tab,
                    backend_dirs=backend_dirs,
                    **wf_common,
                    fatal_error=True,
                    warning='；'.join(warnings),
                )
            if not _has_real_data_project(target):
                warnings.append(f'启动配置 {path.name} 指定的文件夹中未发现有效工程配置，已按默认状态启动：{target}')
                return StartupConfig(
                    config_path=path,
                    enabled=False,
                    raw_project=raw_project,
                    initial_tab=initial_tab,
                    backend_dirs=backend_dirs,
                    **wf_common,
                    fatal_error=True,
                    warning='；'.join(warnings),
                )
    except (OSError, UnicodeError, ValueError) as exc:
        warnings.append(f'启动配置 {path.name} 指定的工程无法使用，已按默认状态启动：{exc}')
        return StartupConfig(
            config_path=path,
            enabled=False,
            raw_project=raw_project,
            initial_tab=initial_tab,
            backend_dirs=backend_dirs,
            **wf_common,
            **layer_fields,
            fatal_error=True,
            warning='；'.join(warnings),
        )

    link = _resolve_bool_field(section, top, _LINK_KEYS, True, field='link', filename=path.name, warnings=warnings)

    be_matches = _lookup_all(section, _BACKEND_KEYS) or _lookup_all(top, _BACKEND_KEYS)
    be_val = be_matches[0][1] if be_matches else None
    backend = None
    if isinstance(be_val, str) and be_val.strip():
        backend = be_val.strip()
    elif be_val is not None and not (isinstance(be_val, str) and not be_val.strip()):
        warnings.append(f'启动配置 {path.name} 中 backend 字段须为字符串，已忽略。')

    auto_start = _resolve_bool_field(section, top, _AUTO_START_KEYS, False, field='auto_start', filename=path.name, warnings=warnings)
    auto_create_task = False
    auto_compute_panel = False
    auto_close_on_finish = False
    if app == 'real_data':
        auto_create_task = _resolve_optional_bool_with_env(
            section, top, _AUTO_CREATE_TASK_KEYS,
            field='auto_create_task', filename=path.name, warnings=warnings,
            env_fallback=(True if auto_start else env_defaults['auto_create_task']), default=False,
        )
        auto_compute_panel = _resolve_optional_bool_with_env(
            section, top, _AUTO_COMPUTE_PANEL_KEYS,
            field='auto_compute_panel', filename=path.name, warnings=warnings,
            env_fallback=(True if auto_start else env_defaults['auto_compute_panel']), default=False,
        )
        finish_env_fallback = (
            env_defaults['auto_close_on_finish']
            if 'PLP_WF_AUTO_CLOSE_ON_FINISH' in os.environ
            else auto_compute_panel
        )
        auto_close_on_finish = _resolve_optional_bool_with_env(
            section, top, _AUTO_CLOSE_ON_FINISH_KEYS,
            field='auto_close_on_finish', filename=path.name, warnings=warnings,
            env_fallback=finish_env_fallback, default=auto_compute_panel,
        )
    else:
        auto_close_on_finish = _resolve_bool_field(
            section, top, _AUTO_CLOSE_ON_FINISH_KEYS, auto_start,
            field='auto_close_on_finish', filename=path.name, warnings=warnings,
        )

    return StartupConfig(
        config_path=path,
        enabled=True,
        project=target,
        raw_project=raw_project,
        link=link,
        backend=backend,
        initial_tab=initial_tab,
        backend_dirs=backend_dirs,
        auto_create_task=auto_create_task,
        auto_compute_panel=auto_compute_panel,
        auto_start=auto_start,
        auto_close_on_finish=auto_close_on_finish,
        workers=workers,
        memory_mb=memory_mb,
        no_global_queue=no_global_queue,
        **wf_common,
        **layer_fields,
        warning='；'.join(warnings),
    )
