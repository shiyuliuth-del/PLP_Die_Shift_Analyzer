"""Executable-adjacent JSON startup configuration for auto-opening a project.

Both ``Die_Shift_Analyze.exe`` and ``RealDataAnalyse.exe`` look for an optional
JSON configuration file placed next to the executable (or repository root in
source mode). When no configuration file exists, both applications start in
their normal default state.
"""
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
_AUTO_CLOSE_ON_FINISH_KEYS = ('auto_close_on_finish',)
_HEADLESS_KEYS = ('headless', 'no_gui')
_WORKERS_KEYS = ('workers', 'max_workers')
_MEMORY_MB_KEYS = ('memory_mb', 'max_memory_mb')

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
    auto_close_on_finish: bool = False
    headless: bool = False
    workers: int | None = None
    memory_mb: int | None = None
    explicit_disable: bool = False
    warning: str = ''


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
    """Read optional DieShiftWorkbench V17 automation & resource budget env fallbacks."""
    auto_create = _parse_env_bool('PLP_WF_AUTO_CREATE_TASK', False)
    auto_compute = _parse_env_bool('PLP_WF_AUTO_COMPUTE_PANEL', False)
    return dict(
        auto_create_task=auto_create,
        auto_compute_panel=auto_compute,
        auto_close_on_finish=auto_compute,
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
        exe_stem = Path(sys.executable).stem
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
    stripped = val.strip()
    return _INITIAL_TAB_ALIASES.get(stripped.lower()) or _INITIAL_TAB_ALIASES.get(_norm_key(stripped)) or stripped.lower()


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

    try:
        size = path.stat().st_size
        if size > MAX_CONFIG_BYTES:
            return StartupConfig(
                config_path=path,
                warning=f'启动配置 {path.name} 体积超过 1 MB，已忽略并按默认状态启动。',
            )
        raw_text = path.read_text(encoding='utf-8-sig')
        payload = json.loads(raw_text)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        return StartupConfig(
            config_path=path,
            warning=f'启动配置 {path.name} 读取或解析失败，已按默认状态启动：{exc}',
        )

    if not isinstance(payload, dict):
        return StartupConfig(
            config_path=path,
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
                warning=f'启动配置 {path.name} 中 {alias} 节须为 JSON 对象，已按默认状态启动。',
            )

    # Parse optional UI & backend directory hints even when auto_open is false
    # or no project is specified (e.g., blank Workbench launch).
    initial_tab = _parse_initial_tab(section, top, filename=path.name, warnings=warnings)
    backend_dirs = _parse_backend_dirs(section, top, path.parent, filename=path.name, warnings=warnings)
    headless = (
        _resolve_bool_field(section, top, _HEADLESS_KEYS, False, field='headless', filename=path.name, warnings=warnings)
        if app == 'real_data' else False
    )

    # Determine enable flag: section overrides top-level; defaults to True when omitted.
    enabled = _resolve_bool_field(section, top, _ENABLE_KEYS, True, field='auto_open', filename=path.name, warnings=warnings)
    if not enabled:
        return StartupConfig(
            config_path=path,
            enabled=False,
            initial_tab=initial_tab,
            backend_dirs=backend_dirs,
            headless=headless,
            explicit_disable=True,
            warning='；'.join(warnings),
        )

    # Determine target project: section overrides top-level (even empty string / null disables).
    sec_proj_matches = _lookup_all(section, _PROJECT_KEYS)
    top_proj_matches = _lookup_all(top, _PROJECT_KEYS)
    proj_matches = sec_proj_matches if sec_proj_matches else top_proj_matches
    if len(proj_matches) > 1:
        warnings.append(
            f'启动配置 {path.name} 包含多个工程路径字段（{" / ".join(k for k, _ in proj_matches)}），已采用 {proj_matches[0][0]}。'
        )
    proj_val = proj_matches[0][1] if proj_matches else None

    if proj_val is None or (isinstance(proj_val, str) and not proj_val.strip()):
        return StartupConfig(
            config_path=path,
            enabled=False,
            initial_tab=initial_tab,
            backend_dirs=backend_dirs,
            headless=headless,
            warning='；'.join(warnings),
        )
    if not isinstance(proj_val, str):
        warnings.append(f'启动配置 {path.name} 的工程路径字段须为字符串，已按默认状态启动。')
        return StartupConfig(
            config_path=path,
            enabled=False,
            initial_tab=initial_tab,
            backend_dirs=backend_dirs,
            headless=headless,
            warning='；'.join(warnings),
        )

    raw_project = proj_val.strip()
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
            headless=headless,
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
                    headless=headless,
                    warning='；'.join(warnings),
                )
            target = resolve_project_path(target)
            if not target.is_file():
                warnings.append(f'启动配置 {path.name} 指定的工程文件不存在，已按默认状态启动：{target}')
                return StartupConfig(
                    config_path=path,
                    enabled=False,
                    raw_project=raw_project,
                    initial_tab=initial_tab,
                    backend_dirs=backend_dirs,
                    headless=headless,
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
                    headless=headless,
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
                    headless=headless,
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
            headless=headless,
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

    auto_create_task = False
    auto_compute_panel = False
    auto_close_on_finish = False
    workers = None
    memory_mb = None
    if app == 'real_data':
        env_defaults = load_env_automation_defaults()
        auto_create_task = _resolve_optional_bool_with_env(
            section, top, _AUTO_CREATE_TASK_KEYS,
            field='auto_create_task', filename=path.name, warnings=warnings,
            env_fallback=env_defaults['auto_create_task'], default=False,
        )
        auto_compute_panel = _resolve_optional_bool_with_env(
            section, top, _AUTO_COMPUTE_PANEL_KEYS,
            field='auto_compute_panel', filename=path.name, warnings=warnings,
            env_fallback=env_defaults['auto_compute_panel'], default=False,
        )
        auto_close_on_finish = _resolve_optional_bool_with_env(
            section, top, _AUTO_CLOSE_ON_FINISH_KEYS,
            field='auto_close_on_finish', filename=path.name, warnings=warnings,
            env_fallback=auto_compute_panel, default=auto_compute_panel,
        )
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
        auto_close_on_finish=auto_close_on_finish,
        headless=headless,
        workers=workers,
        memory_mb=memory_mb,
        warning='；'.join(warnings),
    )
