"""Layer-definition resolution & G_COMMON injection for non-reconstructed via/route layers.

Ensures that every via (``过孔``) and route (``线路``) layer declared in the DieShiftWorkbench
Layer Definition (``plp_layer_definition.v1``) — even layers whose ``reconstruct`` attribute is
``不参与`` (not reconstructed by Scheme 1/2/3 backends) — is guaranteed to appear in the final
panel OAS inside the shared ``G_COMMON`` Cell (and in ``G_ORIGINAL`` for unmeasured / Spec-1
packages) with its configured signed layer compensation and layer name intact.

Resolution priority for ``layer_definition``:
  1. Explicit dict or ``.layerdef.json`` path (e.g. from ``RealDataAnalyse.startup.json``,
     CLI ``--layer-definition`` / ``--layer-def``, or headless JSON config),
  2. DieShiftWorkbench environment variables (``PLP_WF_LAYER_DEF_FILE`` /
     ``PLP_WF_LAYER_DEFINITION_FILE`` / ``PLP_WF_LAYER_DEFINITION``) and project-scoped
     ``PLP_WF_INPUT_DIR/layer_def/*.layerdef.json`` staging directory,
  3. Explicit ``layer_definition_file`` saved in ``RealDataAnalyse/RealDataAnalyse.project.json``,
  4. Discovered ``*.layerdef.json`` staged inside the project folder
     (``RealDataAnalyse/LayerDef/``, ``RealDataAnalyse/layer_def/``, ``LayerDef/``,
     ``layer_def/``, ``RealDataAnalyse/``, or project root),
  5. Embedded ``layer_definition`` inside the loaded project JSON
     (``.dshift.json`` / ``.dmethod.json`` / ``.re_gds.json`` / ``.lcomp.json`` / ``.dwarp.json``),
  6. Optional persisted task-ledger ``layer_definition`` snapshot (for seamless task resume).
"""
from collections import deque
from copy import deepcopy
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import tempfile

import numpy as np

MAX_LAYERDEF_BYTES = 16 * 1024 * 1024
_LAYER_KEY_RE = re.compile(r'^\s*(\d+)\s*[/,:]\s*(\d+)\s*$')
_LAYER_ONLY_RE = re.compile(r'^\s*(\d+)\s*$')

_VIA_FUNCTIONS = frozenset({
    '过孔', '过孔层', 'via', 'vias', 'via_layer', '固定过孔', '运动过孔',
})
_ROUTE_FUNCTIONS = frozenset({
    '线路', '线路层', 'rdl', 'rdl_layer', 'trace', 'route', 'routing',
    'metal', '重布线', '固定rdl', '运动rdl',
})
_RECONSTRUCT_VIA_ROLES = frozenset({'固定过孔', '运动过孔'})
_RECONSTRUCT_ROUTE_ROLES = frozenset({'固定RDL', '运动RDL', '固定rdl', '运动rdl'})
_BORDER_FUNCTIONS = frozenset({'封装边框', '封装边界', 'pkg_ref', 'pkg_edge', 'package_border', 'package'})
_BORDER_LAYER_NAME_HINTS = frozenset({'pkg_ref', 'pkg_edge', 'package_border', '封装边框', '封装边界'})
_MARK_FUNCTIONS = frozenset({'g_mark', 'gmark'})

_ENV_LAYERDEF_FILE_KEYS = (
    'PLP_WF_LAYER_DEF_FILE',
    'PLP_WF_LAYER_DEFINITION_FILE',
    'PLP_WF_LAYER_DEFINITION',
)
_SUPPORTED_DRAWING_SUFFIXES = frozenset({'.gds', '.gdsii', '.oas', '.oasis'})


def _has_nonfinite_float(obj):
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, dict):
        return any(_has_nonfinite_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_nonfinite_float(v) for v in obj)
    return False


def _parse_int_field(val):
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        m = _LAYER_ONLY_RE.match(val)
        if m:
            return int(m.group(1))
    return None


def _parse_layer_pair(row):
    """Extract canonical ``(layer, datatype, 'layer/datatype')`` from a layer_definition row, or ``None``."""
    if not isinstance(row, dict):
        return None
    raw_key = row.get('layer_key')
    if isinstance(raw_key, str):
        m = _LAYER_KEY_RE.match(raw_key)
        if m:
            l_i, d_i = int(m.group(1)), int(m.group(2))
            if 0 <= l_i <= 65535 and 0 <= d_i <= 65535:
                return l_i, d_i, f'{l_i}/{d_i}'
        m_only = _LAYER_ONLY_RE.match(raw_key)
        if m_only:
            l_i = int(m_only.group(1))
            d_i = _parse_int_field(row.get('datatype', 0))
            if d_i is None:
                d_i = 0
            if 0 <= l_i <= 65535 and 0 <= d_i <= 65535:
                return l_i, d_i, f'{l_i}/{d_i}'
    l_raw = _parse_int_field(row.get('layer'))
    d_raw = _parse_int_field(row.get('datatype', 0))
    if l_raw is not None and d_raw is not None and 0 <= l_raw <= 65535 and 0 <= d_raw <= 65535:
        return l_raw, d_raw, f'{l_raw}/{d_raw}'
    return None


def _safe_comp_um(value):
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(num) or not -1000.0 <= num <= 1000.0:
        return 0.0
    rounded = round(num, 3)
    return 0.0 if rounded == 0.0 else rounded


def _extract_layer_rows(obj):
    if not isinstance(obj, dict):
        return ()
    layers = obj.get('layers')
    if isinstance(layers, list) and any(isinstance(r, dict) for r in layers):
        return layers
    spatial = obj.get('spatial_stack')
    if isinstance(spatial, dict):
        sp_layers = spatial.get('spatial_layers')
        if isinstance(sp_layers, list) and any(isinstance(r, dict) for r in sp_layers):
            return sp_layers
    return ()


def _is_valid_layer_definition_dict(obj):
    return isinstance(obj, dict) and bool(_extract_layer_rows(obj))


def _unwrap_layer_definition_dict(obj):
    if not isinstance(obj, dict):
        return None
    if _is_valid_layer_definition_dict(obj):
        return deepcopy(obj)
    nested = obj.get('layer_definition')
    if _is_valid_layer_definition_dict(nested):
        return deepcopy(nested)
    nested_m = obj.get('die_shift_method')
    if isinstance(nested_m, dict) and _is_valid_layer_definition_dict(nested_m.get('layer_definition')):
        return deepcopy(nested_m['layer_definition'])
    return None


def load_layer_definition_file(path):
    """Read and validate a ``.layerdef.json`` (or JSON carrying ``layer_definition``) file."""
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f'图层定义文件不存在：{p}')
    if p.stat().st_size > MAX_LAYERDEF_BYTES:
        raise ValueError(f'图层定义文件体积过大：{p.name}')
    data = json.loads(p.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'图层定义文件顶层须为 JSON 对象：{p.name}')
    if _has_nonfinite_float(data):
        raise ValueError(f'图层定义文件包含非有限数值（NaN/Infinity）：{p.name}')
    unwrapped = _unwrap_layer_definition_dict(data)
    if unwrapped is not None:
        return unwrapped
    raise ValueError(f'图层定义文件缺少有效的 layers 列表：{p.name}')


def discover_layer_definition_files(directories):
    """Find ``*.layerdef.json`` files across candidate directories (newest mtime first)."""
    found = []
    seen = set()
    for folder in directories:
        if not folder:
            continue
        d = Path(folder)
        if not d.is_dir():
            continue
        try:
            entries = sorted(d.iterdir(), key=lambda x: (x.name.casefold(), x.name))
        except OSError:
            continue
        for path in entries:
            if not path.is_file() or path.name.startswith('.'):
                continue
            if not path.name.casefold().endswith('.layerdef.json'):
                continue
            try:
                resolved = path.resolve()
                st = resolved.stat()
            except OSError:
                continue
            if resolved in seen or st.st_size <= 0 or st.st_size > MAX_LAYERDEF_BYTES:
                continue
            seen.add(resolved)
            found.append((st.st_mtime_ns, resolved))
    found.sort(key=lambda item: (-item[0], str(item[1])))
    return [p for _, p in found]


def _project_candidate_layerdef_dirs(project_root=None, proj_file=None):
    roots = []
    for base in (project_root, proj_file.parent if proj_file is not None else None):
        if base is None:
            continue
        try:
            r = Path(base).resolve()
        except OSError:
            continue
        if not r.is_dir():
            continue
        roots.extend([
            r / 'RealDataAnalyse' / 'LayerDef',
            r / 'RealDataAnalyse' / 'layer_def',
            r / 'LayerDef',
            r / 'layer_def',
            r / 'RealDataAnalyse',
            r,
        ])
    return roots


def _same_path_safe(a, b):
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except OSError:
        return False


def _is_relative_safe(child, parent):
    try:
        return Path(child).expanduser().resolve().is_relative_to(Path(parent).expanduser().resolve())
    except OSError:
        return False


def discover_workbench_layer_definition(*, project_root=None):
    """Discover a DieShiftWorkbench-provided ``layer_definition`` via env vars or staged input_dir.

    Strictly scoped to the Workbench-launched project (``PLP_WF_JOB_DIR`` / ``PLP_WF_INPUT_DIR``)
    so opening a different manual project in the same GUI session never inherits stale Workbench
    layer definitions.

    Returns ``(layer_def_dict, source_label, source_path_or_None)`` or ``(None, '', None)``.
    """
    raw_job_dir = (os.environ.get('PLP_WF_JOB_DIR') or '').strip()
    raw_in_dir = (os.environ.get('PLP_WF_INPUT_DIR') or '').strip()
    job_dir = None
    in_dir = None
    if raw_job_dir:
        if '\x00' in raw_job_dir:
            return None, '', None
        try:
            job_dir = Path(os.path.expandvars(raw_job_dir)).expanduser().resolve()
        except (OSError, ValueError):
            return None, '', None
    if raw_in_dir and '\x00' not in raw_in_dir:
        try:
            cand = Path(os.path.expandvars(raw_in_dir)).expanduser().resolve()
            if cand.is_dir():
                in_dir = cand
        except (OSError, ValueError):
            in_dir = None

    eff_root = None
    if project_root is not None:
        try:
            eff_root = Path(project_root).expanduser().resolve()
        except (OSError, ValueError):
            eff_root = None

    # Fail-closed project scoping whenever PLP_WF_JOB_DIR is set (even if deleted/uncreated).
    if eff_root is not None and job_dir is not None:
        if not (_same_path_safe(eff_root, job_dir) or _is_relative_safe(eff_root, job_dir)):
            return None, '', None

    for env_key in _ENV_LAYERDEF_FILE_KEYS:
        raw_val = (os.environ.get(env_key) or '').strip()
        if not raw_val or '\x00' in raw_val:
            continue
        if raw_val.startswith('{'):
            try:
                parsed = json.loads(raw_val)
                if isinstance(parsed, dict) and not _has_nonfinite_float(parsed):
                    unwrapped = _unwrap_layer_definition_dict(parsed)
                    if unwrapped is not None:
                        return unwrapped, f'环境变量 {env_key}', None
            except ValueError:
                continue
        else:
            try:
                cand = Path(os.path.expandvars(raw_val)).expanduser()
                if not cand.is_absolute() and in_dir is not None:
                    cand = in_dir / cand
                loaded = load_layer_definition_file(cand)
                resolved = cand.resolve()
                return loaded, resolved.name, resolved
            except (OSError, ValueError):
                continue

    if in_dir is not None:
        # Allow PLP_WF_INPUT_DIR/layer_def strictly when this run targets the Workbench job
        # (never match unrelated sibling folders under in_dir.parent).
        in_scope = (
            eff_root is None
            or job_dir is not None  # already verified above that eff_root matches job_dir
            or _same_path_safe(eff_root, in_dir)
            or _is_relative_safe(eff_root, in_dir)
            or _is_relative_safe(in_dir, eff_root)
        )
        if in_scope:
            for cand in discover_layer_definition_files([in_dir / 'layer_def', in_dir / 'LayerDef', in_dir]):
                try:
                    loaded = load_layer_definition_file(cand)
                    return loaded, f'工作台输入/{cand.name}', cand
                except (OSError, ValueError):
                    continue

    return None, '', None


def _saved_manifest_layer_definition_path(project_root):
    if project_root is None:
        return None
    try:
        root = Path(project_root).expanduser().resolve()
    except OSError:
        return None
    for cand_manifest in (
        root / 'RealDataAnalyse' / 'RealDataAnalyse.project.json',
        root / 'RealDataAnalyse.project.json',
    ):
        if not cand_manifest.is_file():
            continue
        try:
            if cand_manifest.stat().st_size > MAX_LAYERDEF_BYTES:
                continue
            saved = json.loads(cand_manifest.read_text(encoding='utf-8-sig'))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(saved, dict):
            continue
        raw_ld = saved.get('layer_definition_file')
        if isinstance(raw_ld, str) and raw_ld.strip() and '\x00' not in raw_ld:
            hint = Path(raw_ld.strip()).expanduser()
            p = hint if hint.is_absolute() else (root / hint)
            try:
                p = p.resolve()
                if p.is_file():
                    return p
            except OSError:
                continue
    return None


def persist_project_layer_definition(project_root, layer_def, *, filename='workbench.layerdef.json', existing_path=None):
    """Synchronize an active Workbench/CLI ``layer_definition`` into ``RealDataAnalyse/LayerDef/``.

    Ensures reopening the project or resuming a paused task retains the exact layer definition even
    after DieShiftWorkbench deletes or restores ``RealDataAnalyse.startup.json``.
    Guarantees the persisted file is strictly newest across all project layer-def candidate folders
    (avoiding coarse Windows/Linux mtime ties) and updates any stale ``layer_definition_file`` pointer
    already present in ``RealDataAnalyse.project.json``.
    """
    if project_root is None or not _is_valid_layer_definition_dict(layer_def):
        return None
    try:
        root = Path(project_root).expanduser().resolve()
        if not root.is_dir():
            return None
        ld_dir = root / 'RealDataAnalyse' / 'LayerDef'
        serialized = json.dumps(layer_def, ensure_ascii=False, indent=2, sort_keys=True)
        all_existing = discover_layer_definition_files(_project_candidate_layerdef_dirs(project_root=root))

        def _sync_manifest_if_stale(active_path):
            manifest = root / 'RealDataAnalyse' / 'RealDataAnalyse.project.json'
            if not manifest.is_file():
                return
            try:
                raw_m = json.loads(manifest.read_text(encoding='utf-8-sig'))
                if not isinstance(raw_m, dict) or not raw_m.get('layer_definition_file'):
                    return
                rel_new = active_path.resolve().relative_to(root).as_posix()
                if raw_m.get('layer_definition_file') == rel_new:
                    return
                raw_m['layer_definition_file'] = rel_new
                from die_shift_studio.jobs import atomic_save
                atomic_save(manifest, raw_m)
            except Exception:
                pass

        # Skip write ONLY if the single newest .layerdef.json across ALL project dirs already matches identically.
        if all_existing:
            newest = all_existing[0]
            try:
                if newest.name.casefold().endswith('.layerdef.json'):
                    cur = load_layer_definition_file(newest)
                    if json.dumps(cur, ensure_ascii=False, indent=2, sort_keys=True) == serialized:
                        if existing_path is None:
                            _sync_manifest_if_stale(newest)
                            return newest
                        try:
                            ep = Path(existing_path).expanduser().resolve()
                            if ep == newest or newest.is_relative_to(ld_dir):
                                _sync_manifest_if_stale(newest)
                                return newest
                        except OSError:
                            _sync_manifest_if_stale(newest)
                            return newest
            except (OSError, ValueError):
                pass

        ld_dir.mkdir(parents=True, exist_ok=True)
        target = (ld_dir / filename).resolve()
        fd, tmp = tempfile.mkstemp(prefix='.layerdef-', suffix='.tmp', dir=ld_dir)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                fh.write(serialized)
            try:
                from die_shift_studio.worker_health import resilient_replace
                resilient_replace(tmp, target)
            except Exception:
                os.replace(tmp, target)
        finally:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass

        # Prevent coarse OS mtime ties across directories/names by ensuring target is strictly newest.
        try:
            max_other_ns = 0
            for other in all_existing:
                if other != target and other.is_file():
                    try:
                        max_other_ns = max(max_other_ns, other.stat().st_mtime_ns)
                    except OSError:
                        pass
            if max_other_ns and target.stat().st_mtime_ns <= max_other_ns:
                bump = max_other_ns + 1_000_000
                os.utime(target, ns=(bump, bump))
        except OSError:
            pass
        _sync_manifest_if_stale(target)
        return target
    except OSError:
        return None


def resolve_layer_definition(
    project_path,
    *,
    explicit_layer_def=None,
    explicit_path=None,
    project_root=None,
    ledger_layer_def=None,
    allow_workbench_env=True,
):
    """Resolve active ``layer_definition`` dict for a project/run.

    Returns ``(layer_def_dict, source_label)`` or ``(None, '')``.
    Priority:
      1. Explicit dict / path,
      2. Workbench env / scoped ``PLP_WF_INPUT_DIR/layer_def`` (when ``allow_workbench_env=True``),
      3. Saved ``layer_definition_file`` in ``RealDataAnalyse.project.json``,
      4. Discovered ``*.layerdef.json`` inside project folder,
      5. Embedded ``layer_definition`` inside project JSON,
      6. Task SQLite ledger ``ledger_layer_def`` fallback (for interrupted resume).
    """
    if isinstance(explicit_layer_def, (str, Path)):
        text = str(explicit_layer_def).strip()
        if text:
            explicit_path = text
        explicit_layer_def = None

    unwrapped_explicit = _unwrap_layer_definition_dict(explicit_layer_def)
    if unwrapped_explicit is not None:
        return unwrapped_explicit, '启动配置/参数传入'

    proj_file = Path(project_path).resolve() if project_path else None
    eff_root = Path(project_root).resolve() if project_root is not None else (
        proj_file.parent if (proj_file is not None and proj_file.parent.is_dir()) else None
    )

    if explicit_path:
        p = Path(str(explicit_path)).expanduser()
        if not p.is_absolute() and eff_root is not None:
            cand_r = eff_root / p
            p = cand_r if cand_r.is_file() else (proj_file.parent / p if proj_file is not None else cand_r)
        elif not p.is_absolute() and proj_file is not None:
            p = proj_file.parent / p
        try:
            loaded = load_layer_definition_file(p)
            return loaded, p.name
        except (OSError, ValueError):
            pass

    if allow_workbench_env:
        wb_ld, wb_src, _ = discover_workbench_layer_definition(project_root=eff_root)
        if wb_ld is not None:
            return wb_ld, wb_src

    manifest_ld_path = _saved_manifest_layer_definition_path(eff_root)
    if manifest_ld_path is not None:
        try:
            loaded = load_layer_definition_file(manifest_ld_path)
            return loaded, manifest_ld_path.name
        except (OSError, ValueError):
            pass

    roots = _project_candidate_layerdef_dirs(project_root=project_root, proj_file=proj_file)
    for cand in discover_layer_definition_files(roots):
        try:
            loaded = load_layer_definition_file(cand)
            return loaded, cand.name
        except (OSError, ValueError):
            continue

    if proj_file is not None and proj_file.is_file():
        try:
            if proj_file.stat().st_size <= 64 * 1024 * 1024:
                pdata = json.loads(proj_file.read_text(encoding='utf-8-sig'))
                if isinstance(pdata, dict):
                    embedded = _unwrap_layer_definition_dict(pdata)
                    if embedded is not None:
                        return embedded, proj_file.name
        except (OSError, UnicodeError, ValueError):
            pass

    unwrapped_ledger = _unwrap_layer_definition_dict(ledger_layer_def)
    if unwrapped_ledger is not None:
        return unwrapped_ledger, '任务账本恢复'

    return None, ''


def extract_required_via_route_layers(layer_def):
    """Return ordered deduplicated list of all via (``过孔``) & route (``线路``) rows from ``layer_def``."""
    rows = _extract_layer_rows(layer_def)
    if not rows:
        return []
    out = []
    seen = set()
    for row in rows:
        parsed = _parse_layer_pair(row)
        if parsed is None:
            continue
        l_i, d_i, lk = parsed
        fn = str(row.get('function') or '').strip()
        rec = str(row.get('reconstruct') or '').strip()
        fn_cf = fn.casefold()
        rec_cf = rec.casefold()
        kind = ''
        if fn_cf in _VIA_FUNCTIONS or rec in _RECONSTRUCT_VIA_ROLES or rec_cf in _RECONSTRUCT_VIA_ROLES:
            kind = '过孔'
        elif fn_cf in _ROUTE_FUNCTIONS or rec in _RECONSTRUCT_ROUTE_ROLES or rec_cf in _RECONSTRUCT_ROUTE_ROLES:
            kind = '线路'
        if not kind:
            continue
        if (l_i, d_i) in seen:
            continue
        seen.add((l_i, d_i))
        out.append(dict(
            layer=l_i,
            datatype=d_i,
            layer_key=lk,
            name=str(row.get('name') or '').strip(),
            function=kind,
            reconstruct=rec or '不参与',
            compensation_um=_safe_comp_um(row.get('compensation_um', 0.0)),
        ))
    return out


def extract_mark_layer_from_layer_def(layer_def):
    """Return the ``G_MARK`` layer definition row (layer name & optional layer/datatype), or ``None``.

    Matches any row in ``layer_def['layers']`` (or ``spatial_stack.spatial_layers``) whose
    ``function`` column is ``G_MARK`` (case-insensitive). Even if the Workbench layer row is a
    newly added virtual layer without a numeric ``layer``/``layer_key`` yet, its configured
    ``name`` is still extracted so RealDataAnalyse uses that exact layer name on the new Mark layer.
    """
    rows = _extract_layer_rows(layer_def)
    if not rows:
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_fn = str(row.get('function') or '').strip()
        if raw_fn.casefold() not in _MARK_FUNCTIONS:
            continue
        parsed = _parse_layer_pair(row)
        raw_name = str(row.get('name') or row.get('layer_name') or '').strip()
        return dict(
            layer=parsed[0] if parsed is not None else None,
            datatype=parsed[1] if parsed is not None else None,
            layer_key=parsed[2] if parsed is not None else '',
            name=raw_name,
            function=raw_fn,
        )
    return None


def summarize_layer_definition(layer_def):
    """Summarize required via/route layers, highlight non-reconstructed layers, and include G_MARK layer."""
    rows = extract_required_via_route_layers(layer_def)
    non_recon = [r for r in rows if str(r.get('reconstruct') or '').strip() in ('', '不参与')]
    recon = [r for r in rows if str(r.get('reconstruct') or '').strip() not in ('', '不参与')]
    return dict(
        rows=rows,
        total_via_route=len(rows),
        via_layers=[r['layer_key'] for r in rows if r['function'] == '过孔'],
        route_layers=[r['layer_key'] for r in rows if r['function'] == '线路'],
        recon_layers=[r['layer_key'] for r in recon],
        non_recon_layers=[r['layer_key'] for r in non_recon],
        mark_layer=extract_mark_layer_from_layer_def(layer_def),
    )


def extract_border_layers_from_layer_def(layer_def):
    """Return set of ``(layer, datatype)`` pairs marked as ``封装边框`` in ``layer_def``."""
    rows = _extract_layer_rows(layer_def)
    if not rows:
        return set()
    out = set()
    for row in rows:
        parsed = _parse_layer_pair(row)
        if parsed is None:
            continue
        fn_cf = str(row.get('function') or '').strip().casefold()
        if fn_cf in _BORDER_FUNCTIONS:
            out.add((parsed[0], parsed[1]))
    return out


def _is_g_common_name(name):
    return name == 'G_COMMON' or name.startswith('G_COMMON_S')


def _is_original_cell_name(name):
    return name == 'G_ORIGINAL' or name.startswith('G_ORIGINAL_')


def _is_template_or_orig_name(name):
    return (
        name == 'G_TEMPLATE'
        or name.startswith('G_TEMPLATE_')
        or name.startswith('G_TPL')
        or name.startswith('TEMPLATE_')
        or name.startswith('RDA_TEMPLATE_')
        or name == 'G_MARK'
        or name.startswith('G_MARK_')
        or _is_original_cell_name(name)
    )


def has_likely_missing_via_route_layers(project_path, required_layers):
    """Fast pre-check estimating whether the backend will omit at least one required via/route layer.

    Used only as an optimization hint (e.g. choosing intermediate compression level before Stage 6
    postprocessing). Actual injection always inspects the real polygons inside the generated OAS.
    """
    if not required_layers:
        return False
    pdata = None
    if project_path:
        try:
            p = Path(project_path)
            if p.is_file() and p.stat().st_size <= 64 * 1024 * 1024:
                loaded = json.loads(p.read_text(encoding='utf-8-sig'))
                if isinstance(loaded, dict):
                    pdata = loaded
        except (OSError, UnicodeError, ValueError):
            pdata = None
    if pdata is None:
        return True
    exports = pdata.get('layer_exports') if isinstance(pdata.get('layer_exports'), dict) else None
    if not exports and isinstance(pdata.get('export_flags'), dict):
        exports = pdata.get('export_flags')
    roles = pdata.get('roles') if isinstance(pdata.get('roles'), dict) else None
    for row in required_layers:
        lk = row['layer_key']
        if exports:
            if exports.get(lk) is True:
                continue
            if exports.get(lk) is False:
                return True
        if str(row.get('reconstruct') or '').strip() in ('', '不参与'):
            return True
        if roles and str(roles.get(lk) or '').strip() in ('', '不参与'):
            return True
    return False


def _select_source_top_cell(src_lib, top_name=None, preferred_layers=()):
    """Select the real package top cell from ``src_lib`` reliably even with multi-top GDS/OAS files."""
    tops = src_lib.top_level()
    if not tops:
        return None
    if top_name:
        exact = next((c for c in tops if c.name == top_name), None)
        if exact is not None:
            return exact
        exact_any = next((c for c in src_lib.cells if c.name == top_name), None)
        if exact_any is not None:
            return exact_any
    if len(tops) == 1:
        return tops[0]
    pref_set = set(preferred_layers or ())
    best_cell = tops[0]
    best_score = (-1, -1)
    for cell in tops:
        polys = cell.get_polygons(apply_repetitions=True, include_paths=True, depth=None)
        if pref_set:
            layers_hit = len({(int(p.layer), int(p.datatype)) for p in polys} & pref_set)
        else:
            layers_hit = 0
        score = (layers_hit, len(polys))
        if score > best_score:
            best_score = score
            best_cell = cell
    return best_cell


def _infer_border_layers_from_lib_names(src_lib):
    out = set()
    for pair, names in (getattr(src_lib, 'layer_names', None) or {}).items():
        if not isinstance(pair, tuple) or len(pair) != 2:
            continue
        geom_name = names[0] if isinstance(names, (tuple, list)) and names else names
        if isinstance(geom_name, str) and geom_name.strip().casefold() in _BORDER_LAYER_NAME_HINTS:
            out.add((int(pair[0]), int(pair[1])))
    return out


def _collect_present_measured_layers(out_lib, out_top=None):
    """Return set of ``(layer, datatype)`` with real geometry in measured (non-template, non-G_ORIGINAL) cells.

    When ``out_top`` is provided, traverses only cells reachable from ``out_top`` while stopping at
    any template or ``G_ORIGINAL`` cell so template subcells with arbitrary names can never poison
    layer presence detection.
    """
    import gdstk

    present = set()
    if out_top is not None:
        by_name = {c.name: c for c in out_lib.cells}
        seen_ids = {id(out_top)}
        queue = deque([out_top])
        while queue:
            cell = queue.popleft()
            if cell is not out_top and _is_template_or_orig_name(cell.name):
                continue
            for poly in cell.polygons:
                if len(poly.points) >= 3:
                    present.add((int(poly.layer), int(poly.datatype)))
            for path_obj in cell.paths:
                present.add((int(path_obj.layer), int(path_obj.datatype)))
            for ref in cell.references:
                if _is_template_or_orig_name(ref.cell_name):
                    continue
                child = ref.cell if isinstance(ref.cell, gdstk.Cell) else by_name.get(ref.cell_name)
                if child is not None and id(child) not in seen_ids:
                    if _is_template_or_orig_name(child.name):
                        continue
                    seen_ids.add(id(child))
                    queue.append(child)
        return present

    for cell in out_lib.cells:
        if _is_template_or_orig_name(cell.name):
            continue
        for poly in cell.polygons:
            if len(poly.points) >= 3:
                present.add((int(poly.layer), int(poly.datatype)))
        for path_obj in cell.paths:
            present.add((int(path_obj.layer), int(path_obj.datatype)))
    return present


def _unique_cell_name(preferred, existing):
    if preferred not in existing:
        existing.add(preferred)
        return preferred
    seq = 1
    while f'{preferred}_{seq}' in existing:
        seq += 1
    final = f'{preferred}_{seq}'
    existing.add(final)
    return final


def _add_local_shapes_to_cell(cell, polys_by_layer, labels_list, shift_xy=(0.0, 0.0)):
    import gdstk

    sx, sy = float(shift_xy[0]), float(shift_xy[1])
    shift_vec = np.array([sx, sy], dtype=np.float64)
    count = 0
    for (layer, datatype), poly_list in sorted(polys_by_layer.items()):
        for pts in poly_list:
            pts_shifted = (pts + shift_vec) if (sx or sy) else pts
            cell.add(gdstk.Polygon(np.asarray(pts_shifted, dtype=np.float64), layer=layer, datatype=datatype))
            count += 1
    for label in labels_list:
        clone = label.copy()
        clone.origin = (float(clone.origin[0]) + sx, float(clone.origin[1]) + sy)
        cell.add(clone)
    return count


def _match_flat_g_common_refs(g_refs, positions, candidate_shifts, tol_um=0.05):
    """Match flattened TopCell ``G_COMMON*`` references to surviving package positions.

    Returns ``(shift_D, matched_pos_indices)`` where ``ref.origin ≈ pos + D``, or ``(None, set())``
    if no consistent constant shift maps every ``G_COMMON*`` ref onto a unique surviving position.
    """
    if not g_refs or not positions:
        return None, set()
    ref_xy = [(float(r.origin[0]), float(r.origin[1])) for r in g_refs]
    pos_xy = [(float(p[0]), float(p[1])) for p in positions]

    step = max(tol_um * 4.0, 1.0)
    pos_grid = {}
    for idx, (px, py) in enumerate(pos_xy):
        pos_grid.setdefault((math.floor(px / step), math.floor(py / step)), []).append((idx, px, py))

    def _try_shift(dx, dy):
        used = set()
        for rx, ry in ref_xy:
            tx = rx - dx
            ty = ry - dy
            gx = math.floor(tx / step)
            gy = math.floor(ty / step)
            best = None
            best_d = tol_um
            for ox in (-1, 0, 1):
                for oy in (-1, 0, 1):
                    for idx, px, py in pos_grid.get((gx + ox, gy + oy), ()):
                        if idx in used:
                            continue
                        d = math.hypot(px - tx, py - ty)
                        if d <= best_d:
                            best_d = d
                            best = idx
            if best is None:
                return None
            used.add(best)
        return used

    # Exact 1-to-1 bijection check using mean-shift (immune to column-X sort tie-break jitter
    # and works for arbitrary non-rectangular board centroids).
    if len(ref_xy) == len(pos_xy):
        n = float(len(ref_xy))
        mean_dx = (sum(p[0] for p in ref_xy) - sum(p[0] for p in pos_xy)) / n
        mean_dy = (sum(p[1] for p in ref_xy) - sum(p[1] for p in pos_xy)) / n
        if math.isfinite(mean_dx) and math.isfinite(mean_dy):
            matched = _try_shift(mean_dx, mean_dy)
            if matched is not None:
                return (mean_dx, mean_dy), matched

    for cand_dx, cand_dy in candidate_shifts:
        if not (math.isfinite(cand_dx) and math.isfinite(cand_dy)):
            continue
        matched = _try_shift(float(cand_dx), float(cand_dy))
        if matched is not None:
            return (float(cand_dx), float(cand_dy)), matched
    return None, set()


def _resolve_secondary_layerdef_drawing(layer_def, primary_src_path, project_root=None):
    """Return an alternate existing GDS/OAS drawing referenced by ``layer_def['source_drawing']`` if distinct."""
    if not isinstance(layer_def, dict):
        return None
    from die_shift_studio.jobs import stored_path
    for key in ('source_drawing', 'source_file', 'drawing_path'):
        raw = layer_def.get(key)
        if not isinstance(raw, str) or not raw.strip() or '\x00' in raw:
            continue
        text = raw.strip()
        cand_list = []
        p = stored_path(text).expanduser()
        if p.is_absolute():
            cand_list.append(p)
        else:
            if project_root is not None:
                cand_list.append(Path(project_root) / p)
            if primary_src_path is not None:
                cand_list.append(Path(primary_src_path).parent / p)
        base_name = PureWindowsPath(text).name if ('\\' in text or ':' in text) else p.name
        if base_name:
            if project_root is not None:
                cand_list.append(Path(project_root) / base_name)
            if primary_src_path is not None:
                cand_list.append(Path(primary_src_path).parent / base_name)
        for cand in cand_list:
            try:
                if not cand.is_file():
                    continue
                if cand.suffix.lower() not in _SUPPORTED_DRAWING_SUFFIXES:
                    continue
                resolved = cand.resolve()
                if primary_src_path is not None and resolved == Path(primary_src_path).resolve():
                    continue
                return resolved
            except OSError:
                continue
    return None


def _extract_border_bounds_and_centroid(raw_polys, border_layers):
    if not border_layers:
        return None, None
    border_pts = []
    min_xs, min_ys, max_xs, max_ys = [], [], [], []
    for poly in raw_polys:
        if (int(poly.layer), int(poly.datatype)) in border_layers and len(poly.points) >= 3:
            pts = np.asarray(poly.points, dtype=np.float64)
            border_pts.append(pts)
            min_xs.append(float(np.min(pts[:, 0])))
            min_ys.append(float(np.min(pts[:, 1])))
            max_xs.append(float(np.max(pts[:, 0])))
            max_ys.append(float(np.max(pts[:, 1])))
    if not border_pts:
        return None, None
    bounds = (min(min_xs), min(min_ys), max(max_xs), max(max_ys))
    centroid = None
    try:
        import shapely
        geoms = []
        for pts in border_pts:
            g = shapely.Polygon(pts)
            if not g.is_valid:
                g = g.buffer(0)
            if not g.is_empty:
                geoms.append(g)
        if geoms:
            merged = shapely.union_all(geoms)
            if not merged.is_empty:
                c = merged.centroid
                if math.isfinite(c.x) and math.isfinite(c.y):
                    centroid = (float(c.x), float(c.y))
    except Exception:
        centroid = None
    return bounds, centroid


def inject_missing_via_route_into_g_common(
    out_lib,
    out_top,
    project_path,
    server_info,
    required_layers,
    *,
    surviving_package_positions=None,
    layer_definition=None,
    project_root=None,
):
    """Inject all missing ``过孔`` / ``线路`` layers from ``required_layers`` into ``G_COMMON``.

    Works uniformly across Scheme 1 (``DieShiftAnalyze``), Scheme 2 (``DieShiftMethod`` /
    ``RigidRunner``), and Scheme 3 (``DieWarpStudio``), both with ``create_cells=True`` and
    already-flattened ``TopCell``, and both with and without an existing ``G_COMMON`` cell.

    Returns a summary dict:
        ``{injected_layers, injected_polygons, common_cell_name, empty_source_layers, modified}``.
    """
    import gdstk
    from .ws_policy import _resolve_project_source_and_options, _size_layer_polygons

    if not required_layers:
        return dict(injected_layers=[], injected_polygons=0, common_cell_name='', empty_source_layers=[], modified=False)

    present = _collect_present_measured_layers(out_lib, out_top=out_top)
    missing = [row for row in required_layers if (int(row['layer']), int(row['datatype'])) not in present]
    if not missing:
        return dict(injected_layers=[], injected_polygons=0, common_cell_name='', empty_source_layers=[], modified=False)

    spec = _resolve_project_source_and_options(
        project_path, server_info, layer_definition=layer_definition, project_root=project_root,
    )
    src_path = spec['source_path']
    reader = gdstk.read_gds if src_path.suffix.lower() in ('.gds', '.gdsii') else gdstk.read_oas
    src_lib = reader(str(src_path), unit=out_lib.unit)
    missing_map = {(int(r['layer']), int(r['datatype'])): r for r in missing}
    missing_pairs = set(missing_map)

    border_layers = set(spec['border_layers'])
    if not border_layers:
        border_layers = _infer_border_layers_from_lib_names(src_lib)

    top = _select_source_top_cell(src_lib, spec['top_name'], preferred_layers=border_layers | missing_pairs)
    if top is None:
        raise ValueError(f'源图纸没有顶层单元：{src_path.name}')

    raw_polys = top.get_polygons(apply_repetitions=True, include_paths=True, depth=None)
    raw_labels = top.get_labels(apply_repetitions=True, depth=None)

    origin = spec['board_origin']
    inferred_bounds, board_centroid = _extract_border_bounds_and_centroid(raw_polys, border_layers)
    if origin is None and inferred_bounds is not None:
        origin = (inferred_bounds[0], inferred_bounds[1])
    if origin is None:
        origin = (0.0, 0.0)
    ox, oy = float(origin[0]), float(origin[1])
    origin_vec = np.array([ox, oy], dtype=np.float64)

    comp_map = spec['compensation']
    dbu_um = (out_lib.precision / out_lib.unit) if (out_lib.precision and out_lib.unit) else 1e-3

    polys_by_layer = {}
    for poly in raw_polys:
        pair = (int(poly.layer), int(poly.datatype))
        if pair not in missing_pairs:
            continue
        pts = np.asarray(poly.points, dtype=np.float64)
        if len(pts) < 3:
            continue
        polys_by_layer.setdefault(pair, []).append(pts - origin_vec)

    local_labels = []
    for label in raw_labels:
        pair = (int(label.layer), int(label.texttype))
        if pair not in missing_pairs:
            continue
        clone = label.copy()
        clone.origin = (float(clone.origin[0]) - ox, float(clone.origin[1]) - oy)
        local_labels.append(clone)

    # Secondary fallback: if primary project drawing lacks some required layers (e.g. a layer-filtered
    # drawing was loaded into Stage 2), recover those layers from layer_definition['source_drawing'].
    still_missing_pairs = missing_pairs - set(polys_by_layer)
    secondary_layer_names = {}
    if still_missing_pairs:
        resolved_ldef = layer_definition if isinstance(layer_definition, dict) else None
        if resolved_ldef is None:
            resolved_ldef, _ = resolve_layer_definition(project_path, project_root=project_root)
        sec_path = _resolve_secondary_layerdef_drawing(resolved_ldef, src_path, project_root=project_root)
        if sec_path is not None:
            try:
                sec_reader = gdstk.read_gds if sec_path.suffix.lower() in ('.gds', '.gdsii') else gdstk.read_oas
                sec_lib = sec_reader(str(sec_path), unit=out_lib.unit)
                sec_borders = set(border_layers) or _infer_border_layers_from_lib_names(sec_lib)
                sec_top = _select_source_top_cell(sec_lib, None, preferred_layers=sec_borders | still_missing_pairs)
                if sec_top is not None:
                    sec_polys = sec_top.get_polygons(apply_repetitions=True, include_paths=True, depth=None)
                    sec_labels = sec_top.get_labels(apply_repetitions=True, depth=None)
                    sec_bounds, _ = _extract_border_bounds_and_centroid(sec_polys, sec_borders)
                    sec_origin = (sec_bounds[0], sec_bounds[1]) if sec_bounds is not None else origin
                    sec_ox, sec_oy = float(sec_origin[0]), float(sec_origin[1])
                    sec_vec = np.array([sec_ox, sec_oy], dtype=np.float64)
                    for poly in sec_polys:
                        pair = (int(poly.layer), int(poly.datatype))
                        if pair not in still_missing_pairs:
                            continue
                        pts = np.asarray(poly.points, dtype=np.float64)
                        if len(pts) < 3:
                            continue
                        polys_by_layer.setdefault(pair, []).append(pts - sec_vec)
                    for label in sec_labels:
                        pair = (int(label.layer), int(label.texttype))
                        if pair not in still_missing_pairs:
                            continue
                        clone = label.copy()
                        clone.origin = (float(clone.origin[0]) - sec_ox, float(clone.origin[1]) - sec_oy)
                        local_labels.append(clone)
                    secondary_layer_names = dict(sec_lib.layer_names or {})
            except Exception:
                pass

    sized_by_layer = {}
    for pair, poly_list in sorted(polys_by_layer.items()):
        lk = f'{pair[0]}/{pair[1]}'
        amount = float(comp_map.get(lk, missing_map[pair].get('compensation_um', 0.0)) or 0.0)
        if amount:
            poly_list = _size_layer_polygons(poly_list, amount, dbu_um)
        if poly_list:
            sized_by_layer[pair] = [np.asarray(pts, dtype=np.float64) for pts in poly_list]

    # Always register missing layer names on out_lib so OAS metadata preserves them cleanly.
    def _has_geom_name(entry):
        if isinstance(entry, (tuple, list)):
            return bool(entry) and bool(entry[0])
        return bool(entry)

    merged_names = dict(out_lib.layer_names)
    names_changed = False
    for pair, row in missing_map.items():
        if _has_geom_name(merged_names.get(pair)):
            continue
        prim_name = (src_lib.layer_names or {}).get(pair)
        sec_name = secondary_layer_names.get(pair)
        src_name = prim_name if _has_geom_name(prim_name) else (sec_name if _has_geom_name(sec_name) else (prim_name or sec_name))
        if _has_geom_name(src_name):
            merged_names[pair] = src_name
            names_changed = True
        elif row.get('name'):
            existing_entry = merged_names.get(pair)
            text_part = (
                str(existing_entry[1])
                if isinstance(existing_entry, (tuple, list)) and len(existing_entry) >= 2 and existing_entry[1]
                else (
                    str(src_name[1])
                    if isinstance(src_name, (tuple, list)) and len(src_name) >= 2 and src_name[1]
                    else ''
                )
            )
            merged_names[pair] = (str(row['name']), text_part)
            names_changed = True
    if names_changed:
        out_lib.layer_names = merged_names

    empty_source_layers = [
        missing_map[pair]['layer_key']
        for pair in sorted(missing_pairs)
        if pair not in sized_by_layer and not any((int(lb.layer), int(lb.texttype)) == pair for lb in local_labels)
    ]
    if not sized_by_layer and not local_labels:
        return dict(
            injected_layers=[],
            injected_polygons=0,
            common_cell_name='',
            empty_source_layers=empty_source_layers,
            modified=names_changed,
        )

    pos_by_cell = {}
    pos_list = []
    if isinstance(surviving_package_positions, dict):
        for cname, xy in surviving_package_positions.items():
            if xy is not None and len(xy) == 2:
                px, py = float(xy[0]), float(xy[1])
                if math.isfinite(px) and math.isfinite(py):
                    pos_by_cell[str(cname)] = (px, py)
                    pos_list.append((px, py))
    elif surviving_package_positions:
        for item in surviving_package_positions:
            if item is None:
                continue
            if (isinstance(item, (tuple, list)) and len(item) == 2
                    and isinstance(item[1], (tuple, list)) and len(item[1]) == 2):
                px, py = float(item[1][0]), float(item[1][1])
                if math.isfinite(px) and math.isfinite(py):
                    pos_by_cell[str(item[0])] = (px, py)
                    pos_list.append((px, py))
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                px, py = float(item[0]), float(item[1])
                if math.isfinite(px) and math.isfinite(py):
                    pos_list.append((px, py))

    # Inspect surviving package cells on out_top (before flatten_packages).
    by_name = {c.name: c for c in out_lib.cells}
    filter_by_dict = isinstance(surviving_package_positions, dict)
    if filter_by_dict:
        pkg_refs = [
            ref for ref in out_top.references
            if ref.cell_name in pos_by_cell and not _is_template_or_orig_name(ref.cell_name)
        ]
    else:
        pkg_refs = [
            ref for ref in out_top.references
            if (
                ref.cell_name.startswith('Package_')
                or ref.cell_name in pos_by_cell
            )
            and not _is_template_or_orig_name(ref.cell_name)
        ]

    existing_names = {c.name for c in out_lib.cells}
    injected_polygons = 0
    primary_common_name = ''
    touched_any_cell = False

    def _simple_ref(ref):
        return (
            not ref.rotation
            and not ref.x_reflection
            and (ref.magnification is None or abs(float(ref.magnification) - 1.0) <= 1e-12)
            and (ref.repetition is None or ref.repetition.size <= 1)
        )

    # Legacy DieShiftAnalyze bypass packages may reference G_NOMINAL directly on out_top
    # (either alongside Package_* cells OR as the sole cells when 100% of packages bypassed).
    nom_refs = [
        ref for ref in out_top.references
        if (ref.cell_name == 'G_NOMINAL' or ref.cell_name.startswith('G_NOMINAL_S')) and _simple_ref(ref)
    ]

    if pkg_refs:
        # Case A: Hierarchical Package_* cells exist on out_top.
        # Compute exact per-G_COMMON* offset from matched (Package_i, G_COMMON_ref) pairs.
        common_cell_offsets = {}  # id(cell) -> [cell, [offset_items], [owner_pkgs]]
        uncovered_pkgs = []       # [(pkg_cell, dx_pkg, dy_pkg)]
        inferred_pkg_deltas = []

        for ref in pkg_refs:
            pkg_cell = ref.cell if isinstance(ref.cell, gdstk.Cell) else by_name.get(ref.cell_name)
            if pkg_cell is None:
                continue
            # A wrapper pointing to G_ORIGINAL already carries all via/route layers from layer_definition.
            if any(_is_original_cell_name(cr.cell_name) for cr in pkg_cell.references):
                continue
            rx, ry = float(ref.origin[0]), float(ref.origin[1])
            pos = pos_by_cell.get(ref.cell_name)
            if pos is not None:
                dx_pkg = pos[0] - rx
                dy_pkg = pos[1] - ry
                inferred_pkg_deltas.append((dx_pkg, dy_pkg))
            else:
                dx_pkg = dy_pkg = None

            crefs = [
                cr for cr in pkg_cell.references
                if _is_g_common_name(cr.cell_name) and _simple_ref(cr)
            ]
            if len(crefs) == 1:
                cr = crefs[0]
                c_cell = cr.cell if isinstance(cr.cell, gdstk.Cell) else by_name.get(cr.cell_name)
                if c_cell is not None:
                    cx, cy = float(cr.origin[0]), float(cr.origin[1])
                    entry = common_cell_offsets.setdefault(id(c_cell), [c_cell, [], []])
                    entry[1].append((dx_pkg, dy_pkg, cx, cy))
                    entry[2].append((pkg_cell, dx_pkg, dy_pkg))
                    continue
            uncovered_pkgs.append((pkg_cell, dx_pkg, dy_pkg))

        fallback_dx = 0.0
        fallback_dy = 0.0
        if inferred_pkg_deltas:
            xs_d = sorted(p[0] for p in inferred_pkg_deltas)
            ys_d = sorted(p[1] for p in inferred_pkg_deltas)
            fallback_dx = xs_d[len(xs_d) // 2]
            fallback_dy = ys_d[len(ys_d) // 2]

        for c_cell, items, owners in common_cell_offsets.values():
            valid_offsets = [
                ((dx_p if dx_p is not None else fallback_dx) - cx,
                 (dy_p if dy_p is not None else fallback_dy) - cy)
                for dx_p, dy_p, cx, cy in items
            ]
            off0 = valid_offsets[0]
            if all(math.hypot(ox_i - off0[0], oy_i - off0[1]) <= 0.05 for ox_i, oy_i in valid_offsets):
                injected_polygons += _add_local_shapes_to_cell(c_cell, sized_by_layer, local_labels, off0)
                touched_any_cell = True
                if not primary_common_name or c_cell.name == 'G_COMMON':
                    primary_common_name = c_cell.name
            else:
                # Inconsistent G_COMMON reference origin across packages: fall back to dedicated cell.
                for pkg_cell, dx_p, dy_p in owners:
                    uncovered_pkgs.append((pkg_cell, dx_p, dy_p))

        if uncovered_pkgs:
            # Prefer exact name 'G_COMMON' whenever not already taken by another cell.
            preferred = 'G_COMMON' if 'G_COMMON' not in existing_names else 'G_COMMON_STATIC'
            new_name = _unique_cell_name(preferred, existing_names)
            g_static = out_lib.new_cell(new_name)
            injected_polygons += _add_local_shapes_to_cell(g_static, sized_by_layer, local_labels, (0.0, 0.0))
            touched_any_cell = True
            if not primary_common_name or new_name == 'G_COMMON':
                primary_common_name = new_name
            seen_pkg_ids = set()
            for pkg_cell, dx_p, dy_p in uncovered_pkgs:
                if id(pkg_cell) in seen_pkg_ids:
                    continue
                seen_pkg_ids.add(id(pkg_cell))
                off_x = dx_p if dx_p is not None else fallback_dx
                off_y = dy_p if dy_p is not None else fallback_dy
                pkg_cell.add(gdstk.Reference(g_static, origin=(off_x, off_y)))

        if nom_refs:
            seen_nom = set()
            for ref in nom_refs:
                n_cell = ref.cell if isinstance(ref.cell, gdstk.Cell) else by_name.get(ref.cell_name)
                if n_cell is not None and id(n_cell) not in seen_nom:
                    seen_nom.add(id(n_cell))
                    injected_polygons += _add_local_shapes_to_cell(n_cell, sized_by_layer, local_labels, (ox, oy))
                    touched_any_cell = True
                    if not primary_common_name:
                        primary_common_name = n_cell.name
    else:
        # Case A2 + Case B: out_top has no Package_* cells (flattened and/or legacy G_NOMINAL bypass).
        # Handle G_NOMINAL refs independently first, then pass any uncovered positions into Case B!
        remaining_pos_list = list(pos_list)
        if nom_refs:
            seen_nom = set()
            for ref in nom_refs:
                n_cell = ref.cell if isinstance(ref.cell, gdstk.Cell) else by_name.get(ref.cell_name)
                if n_cell is not None and id(n_cell) not in seen_nom:
                    seen_nom.add(id(n_cell))
                    injected_polygons += _add_local_shapes_to_cell(n_cell, sized_by_layer, local_labels, (ox, oy))
                    touched_any_cell = True
                    if not primary_common_name:
                        primary_common_name = n_cell.name
            if remaining_pos_list:
                # Each G_NOMINAL ref sits at shift = pos - (ox, oy) -> pos = ref.origin + (ox, oy).
                _, nom_covered = _match_flat_g_common_refs(nom_refs, remaining_pos_list, [(-ox, -oy)])
                if nom_covered:
                    remaining_pos_list = [
                        remaining_pos_list[i] for i in range(len(remaining_pos_list)) if i not in nom_covered
                    ]
                elif len(nom_refs) >= len(remaining_pos_list):
                    remaining_pos_list = []

        if remaining_pos_list:
            top_g_refs = [
                ref for ref in out_top.references
                if _is_g_common_name(ref.cell_name) and _simple_ref(ref)
            ]
            # Build canonical candidate shifts D = ref.origin - position_um for all 3 backends:
            #   - DieShiftAnalyze: package_center (board.centroid) - board_origin
            #   - DieWarpStudio:   -board_origin
            #   - LayerRunner:     (0, 0)
            candidates = []
            if board_centroid is not None:
                candidates.append((board_centroid[0] - ox, board_centroid[1] - oy))
                if dbu_um > 0:
                    cx_c = round(board_centroid[0] / dbu_um) * dbu_um
                    cy_c = round(board_centroid[1] / dbu_um) * dbu_um
                    candidates.append((cx_c - ox, cy_c - oy))
            bounds = (server_info or {}).get('board_bounds_um') or inferred_bounds
            if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
                bw = float(bounds[2]) - float(bounds[0])
                bh = float(bounds[3]) - float(bounds[1])
                candidates.append((0.5 * bw, 0.5 * bh))
                # DieShiftAnalyze rounds package_center to DBU before subtracting.
                if dbu_um > 0:
                    cx_r = round((float(bounds[0]) + float(bounds[2])) / (2.0 * dbu_um)) * dbu_um
                    cy_r = round((float(bounds[1]) + float(bounds[3])) / (2.0 * dbu_um)) * dbu_um
                    candidates.append((cx_r - ox, cy_r - oy))
            candidates.append((-ox, -oy))
            candidates.append((0.0, 0.0))

            matched_shift, matched_pos_indices = (
                _match_flat_g_common_refs(top_g_refs, remaining_pos_list, candidates)
                if top_g_refs else (None, set())
            )
            if matched_shift is not None:
                dx_c, dy_c = matched_shift
                touched_cells = {}
                for ref in top_g_refs:
                    c_cell = ref.cell if isinstance(ref.cell, gdstk.Cell) else by_name.get(ref.cell_name)
                    if c_cell is not None and id(c_cell) not in touched_cells:
                        touched_cells[id(c_cell)] = c_cell
                for c_cell in touched_cells.values():
                    injected_polygons += _add_local_shapes_to_cell(c_cell, sized_by_layer, local_labels, (-dx_c, -dy_c))
                    touched_any_cell = True
                    if not primary_common_name or c_cell.name == 'G_COMMON':
                        primary_common_name = c_cell.name
                uncovered_positions = [
                    remaining_pos_list[i] for i in range(len(remaining_pos_list)) if i not in matched_pos_indices
                ]
            else:
                uncovered_positions = list(remaining_pos_list)

            if uncovered_positions:
                preferred = 'G_COMMON' if 'G_COMMON' not in existing_names else 'G_COMMON_STATIC'
                new_name = _unique_cell_name(preferred, existing_names)
                g_static = out_lib.new_cell(new_name)
                injected_polygons += _add_local_shapes_to_cell(g_static, sized_by_layer, local_labels, (0.0, 0.0))
                touched_any_cell = True
                if not primary_common_name or new_name == 'G_COMMON':
                    primary_common_name = new_name
                out_top.add(*(gdstk.Reference(g_static, origin=xy) for xy in uncovered_positions))

    injected_layers = (
        [
            missing_map[pair]['layer_key']
            for pair in sorted(missing_pairs)
            if pair in sized_by_layer or any((int(lb.layer), int(lb.texttype)) == pair for lb in local_labels)
        ]
        if touched_any_cell else []
    )
    return dict(
        injected_layers=injected_layers,
        injected_polygons=int(injected_polygons),
        common_cell_name=primary_common_name,
        empty_source_layers=empty_source_layers,
        modified=bool(injected_layers or names_changed),
    )
