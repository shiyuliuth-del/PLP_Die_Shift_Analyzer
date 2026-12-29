"""Portable client settings; every project-owned path stays below its folder."""
import copy
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import tempfile

from die_shift_studio.jobs import REALDATA_DIRECTORY, atomic_save, project_drawing, provision_project, stored_path
from .excel import DEFAULT_PROFILE
from .measurements import HEADINGS, folders, measurement_root, table_file
from .storage import sha256
from .supplement import (
    deduplicate_supplement_entries,
    discover_supplement_files,
    parse_compensation_report,
    parse_error_excel,
)
from . import quadrants
from .re_project_format import is_project as is_layer_project
from .mark_info import is_mark_sidecar_file
from .theory_coords import discover_theory_coords_files, is_theory_coords_excel

SETTINGS = 'RealDataAnalyse.project.json'
GD55_INPUTS = ('GD55_1105.gds', 'GD55.dshift.json',
               *(f'{REALDATA_DIRECTORY}/{name}' for name in (
                   SETTINGS, 'Template/GD55_Template.gds',
                   *(f'Excel/GD55_SYNTHETIC_DIE{die}.xlsx' for die in range(1, 4)),
               )))
SH22_INPUTS = ('sh22.gds', 'SH22.dshift.json', f'{REALDATA_DIRECTORY}/{SETTINGS}',
               *(f'{REALDATA_DIRECTORY}/Excel/{die}/Measurements_{part}.csv'
                 for die in ('101', '102') for part in (1, 2)))
XD46_SC9211_INPUTS = ('PDS-XD46-SC9211CFCPLR-A0_.gds', 'xd46-sc9211cfcplr.dshift.json')
XD46_SC58512_INPUTS = ('PDS-XD46-SCT85330CPLR-A0.gds', 'xd46-sc58512acplr.dshift.json')
XJ88_INPUTS = ('XJ88_GDM32311_Final5.gds', 'xj88.dshift.json')
CASE_INPUTS = {'GD55': GD55_INPUTS, 'SH22': SH22_INPUTS,
               'XD46_SC9211': XD46_SC9211_INPUTS, 'XD46_SC58512': XD46_SC58512_INPUTS,
               'XJ88_GDM32311': XJ88_INPUTS}
# Only SH22 is provisioned as the shipped example; other cases remain in the
# source package for reproduction and are copied on demand by tests/admins.
EXAMPLE_CASES = ('SH22',)


def inside(folder, value):
    root = Path(folder).resolve()
    path = Path(value)
    path = (root / path).resolve() if not path.is_absolute() else path.resolve()
    if path == root or not path.is_relative_to(root):
        raise ValueError(f'文件必须位于所选项目文件夹内：{value}')
    return path


def is_diewarp_project(path, data):
    return (isinstance(data, dict) and 'gds_path' in data
            and (Path(path).name.lower().endswith('.dwarp.json')
                 or str(data.get('schema', '')).startswith('die_warp_studio')
                 or ('material' in data and 'solver' in data)))


def is_dieshift_project(path, data):
    return isinstance(data, dict) and 'gds_path' in data and 'parameters' in data


def is_layer_method_project(path, data):
    return (
        is_layer_project(data)
        or (
            isinstance(data, dict)
            and 'gds_path' in data
            and (
                Path(path).name.lower().endswith(('.dmethod.json', '.re_gds.json', '.lcomp.json'))
                or 'die_shift_method' in data
            )
        )
    )


def resolve_project_source(root, project, data, *, allow_external=False):
    return project_drawing(project, data['gds_path'], data.get('sha256'), root=root,
                           allow_external=allow_external or is_diewarp_project(project, data))


def relocated_setting(root, value):
    """Recover references stored by an older installation as absolute paths."""
    path = stored_path(value)
    foreign = os.name != 'nt' and bool(PureWindowsPath(str(value)).drive)
    if not foreign and (not path.is_absolute() or path.resolve().is_relative_to(root)):
        return inside(root, path)
    parts = path.parts
    for anchor in (root.name, REALDATA_DIRECTORY, 'Template', 'Excel', 'Tasks', 'Output', 'Cache'):
        indices = [i for i, name in enumerate(parts) if name.casefold() == anchor.casefold()]
        if not indices:
            continue
        suffix = parts[indices[-1]+(1 if anchor == root.name else 0):]
        if suffix:
            local = inside(root, Path(*suffix))
            if local.exists() or anchor in (root.name, REALDATA_DIRECTORY):
                return local
            return inside(root, Path(REALDATA_DIRECTORY, *suffix))
    return inside(root, path.name)


def _infer_supplement_die_count(supp_info):
    for path in supp_info.get('error_files', ()):
        try:
            return parse_error_excel(path)['die_count']
        except Exception:
            continue
    for path in supp_info.get('compensation_files', ()):
        try:
            cnt = parse_compensation_report(path).get('die_count')
            if cnt:
                return cnt
        except Exception:
            continue
    return None


def discover_templates(root):
    """Return sorted deduplicated GDS/OAS template files inside project Template folders."""
    root = Path(root).resolve()
    workspace = inside(root, REALDATA_DIRECTORY)
    template_dirs = []
    ws_tpl = workspace / 'Template'
    if ws_tpl.is_dir():
        template_dirs.append(ws_tpl)
    if root.is_dir():
        for entry in sorted(root.iterdir()):
            if entry.is_dir() and entry.name.casefold() == 'template' and entry.resolve() != ws_tpl.resolve():
                template_dirs.append(entry)
    found = []
    seen = set()
    for folder in template_dirs:
        for path in sorted(folder.iterdir()):
            if path.is_file() and not path.name.startswith('.') and path.suffix.lower() in ('.gds', '.oas', '.oasis'):
                resolved = template_file(root, path)
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)
    return found


def split_template_spec(value):
    """Split a template specification (None, str, ';'-joined str, or sequence) into raw path items."""
    if not value:
        return []
    if isinstance(value, Path):
        return [str(value)]
    if isinstance(value, str):
        return [part.strip() for part in value.replace('；', ';').split(';') if part.strip()]
    if isinstance(value, (list, tuple)):
        items = []
        for entry in value:
            items.extend(split_template_spec(entry))
        return items
    raise ValueError(f'模板图纸参数类型无效：{type(value).__name__}')


def template_files(root, value):
    """Resolve one or more template GDS/OAS files (or a Template directory) inside ``root``."""
    raw_items = split_template_spec(value)
    resolved = []
    seen = set()
    for item in raw_items:
        candidate = inside(root, item)
        if candidate.is_dir():
            for child in sorted(candidate.iterdir()):
                if child.is_file() and not child.name.startswith('.') and child.suffix.lower() in ('.gds', '.oas', '.oasis'):
                    tpath = template_file(root, child)
                    if tpath not in seen:
                        seen.add(tpath)
                        resolved.append(tpath)
        else:
            tpath = template_file(root, item)
            if tpath not in seen:
                seen.add(tpath)
                resolved.append(tpath)
    return resolved


def format_templates_text(paths):
    items = [str(p) for p in paths if p]
    if not items:
        return ''
    if len(items) == 1:
        return items[0]
    return '; '.join(items)


def load_folder(folder, backend='DieShiftAnalyze'):
    from .transport import BACKEND_DIE_WARP, normalize_backend
    backend = normalize_backend(backend)
    root = Path(folder).resolve()
    if not root.is_dir():
        raise ValueError('请选择已有项目文件夹')
    workspace = inside(root, REALDATA_DIRECTORY)
    had_workspace = workspace.is_dir()
    manifest = inside(workspace, SETTINGS)
    if not manifest.is_file():
        manifest = inside(root, SETTINGS)  # V51 and earlier
    saved = json.loads(manifest.read_bytes()) if manifest.exists() else {}
    if not isinstance(saved, dict) or saved.get('schema', 1) != 1:
        raise ValueError('不支持的客户端项目配置')
    project = None
    if saved.get('project'):
        saved_project = relocated_setting(root, saved['project'])
        if saved_project.is_file():
            try:
                saved_data = json.loads(saved_project.read_bytes())
            except (OSError, ValueError):
                saved_data = None
            if (is_dieshift_project(saved_project, saved_data)
                    or is_diewarp_project(saved_project, saved_data)
                    or (backend == 'LayerCompensation' and is_layer_method_project(saved_project, saved_data))):
                project = saved_project
    if project is None:
        warp_candidates = []
        layer_candidates = []
        shared_layer_candidates = []
        shift_candidates = []
        for path in sorted(root.glob('*.json')):
            try:
                data = json.loads(path.read_bytes())
            except (OSError, ValueError):
                continue
            if is_diewarp_project(path, data):
                warp_candidates.append(path)
            elif is_layer_method_project(path, data):
                layer_candidates.append(path)
                if is_dieshift_project(path, data):
                    shared_layer_candidates.append(path)
            elif is_dieshift_project(path, data):
                shift_candidates.append(path)
        if backend == BACKEND_DIE_WARP:
            candidates = warp_candidates or shift_candidates or shared_layer_candidates
            if len(candidates) != 1:
                raise ValueError('项目文件夹须包含唯一的 DieWarpStudio (.dwarp.json) 或 Die Shift Analyze 工程JSON，或在客户端项目配置中明确指定')
        elif backend == 'LayerCompensation':
            candidates = layer_candidates or shift_candidates or warp_candidates
            if len(candidates) != 1:
                raise ValueError('项目文件夹须包含唯一的 DieShiftMethod (.dmethod.json / .re_gds.json) 或 Die Shift Analyze 工程JSON，或在客户端项目配置中明确指定')
        else:
            candidates = shift_candidates or shared_layer_candidates or warp_candidates
            if len(candidates) != 1:
                raise ValueError('项目文件夹须包含唯一的 Die Shift Analyze 工程JSON，或在客户端项目配置中明确指定')
        project = candidates[0]
    project = inside(root, project)
    data = json.loads(project.read_bytes())
    source = resolve_project_source(root, project, data, allow_external=(backend == BACKEND_DIE_WARP))
    if backend == BACKEND_DIE_WARP and source.is_relative_to(root):
        recorded = Path(data['gds_path']).expanduser()
        recorded = (project.parent / recorded).resolve()
        if recorded != source:
            # An external backend still reads the JSON directly. Repair only
            # the resolved drawing reference, without touching the drawing.
            repaired = dict(data, gds_path=Path(os.path.relpath(source, project.parent)).as_posix())
            if json.loads(project.read_bytes()) != data:
                raise ValueError('工程在重定位期间被修改，请重新打开项目')
            atomic_save(project, repaired)
    for key in ('template', 'database', 'output', 'theory_coords', 'layer_definition_file'):
        if saved.get(key):
            if key == 'template':
                saved[key] = format_templates_text(relocated_setting(root, part) for part in split_template_spec(saved[key]))
            else:
                saved[key] = str(relocated_setting(root, saved[key]))
    if isinstance(saved.get('templates'), list):
        saved['templates'] = [str(relocated_setting(root, item)) for item in saved['templates'] if item]
    workspace = provision_project(root)
    files = [dict(item, path=str(relocated_setting(root, item['path']))) for item in saved.get('files', ())]
    known = {inside(root,item['path']) for item in files}
    excluded = {relocated_setting(root,path) for path in saved.get('excluded_excel',[])}
    excel = workspace / 'Excel'
    legacy_excel = inside(root, 'Excel')
    supp_dirs = [excel]
    if legacy_excel.is_dir():
        supp_dirs.append(legacy_excel)
    supp_found = discover_supplement_files(supp_dirs, excluded=excluded)
    supplement = None
    die_folders = []
    if supp_found['error_files'] or supp_found['compensation_files']:
        measurement = None
        prev_by_path = {inside(root, item['path']): item for item in files}
        supp_paths = [Path(p) for p in (*supp_found['error_files'], *supp_found['compensation_files'])]
        raw_files = []
        for sp in supp_paths:
            prev = prev_by_path.get(sp)
            raw_files.append(dict(path=str(sp), enabled=bool(prev.get('enabled', True)) if prev else True))
        files, auto_disabled = deduplicate_supplement_entries(
            raw_files, supp_found['error_files'], supp_found['compensation_files'],
        )
        enabled_paths = {Path(item['path']).resolve() for item in files if item['enabled']}
        active_err = [p for p in supp_found['error_files'] if Path(p).resolve() in enabled_paths]
        active_comp = [p for p in supp_found['compensation_files'] if Path(p).resolve() in enabled_paths]
        supplement = dict(
            mode='supplement',
            error_files=active_err,
            compensation_files=active_comp,
            all_error_files=list(supp_found['error_files']),
            all_compensation_files=list(supp_found['compensation_files']),
            auto_disabled=list(auto_disabled),
        )
        inferred_dies = _infer_supplement_die_count(
            dict(error_files=active_err or supp_found['error_files'],
                 compensation_files=active_comp or supp_found['compensation_files'])
        )
        die_count = inferred_dies or int(saved.get('controls', {}).get('dies', 0) or 0)
    else:
        panel = quadrants.discover(root, workspace)
        if panel is not None:
            _, tables = quadrants.inputs(panel)
            measurement = dict(saved.get('measurement') or {}, root=str(panel), format=quadrants.FORMAT)
            measurement.pop('partitions', None)
            measurement.pop('no_layout_output', None)
            primary = [path.resolve() for (q, _), path in tables.items() if q]
            files_by_path = {inside(root, item['path']): item for item in files}
            files = [files_by_path.get(path, dict(path=str(path), enabled=True)) for path in primary]
            die_count = len({chip for q, chip in tables if q})
        else:
            po_panel = quadrants.discover_partitions_only(root, workspace)
            if po_panel is not None:
                part_qs, tables = quadrants.partition_only_inputs(po_panel, project_root=root)
                measurement = dict(
                    saved.get('measurement') or {},
                    root=str(po_panel),
                    format=quadrants.PARTITIONS_ONLY_FORMAT,
                    partitions=list(part_qs),
                    no_layout_output=True,
                )
                primary = [
                    path.resolve()
                    for (q, _), plist in sorted(tables.items())
                    if q >= 1
                    for path in plist
                ]
                files_by_path = {inside(root, item['path']): item for item in files}
                files = [files_by_path.get(path, dict(path=str(path), enabled=True)) for path in primary]
                die_count = len({chip for q, chip in tables if q >= 1})
            else:
                die_root = measurement_root(excel)
                die_folders = [inside(excel, path) for path in folders(die_root)] if die_root else []
                measurement = None
                if die_folders:
                    measurement = dict(saved.get('measurement') or {}, root=str(die_root))
                    measurement.pop('format', None)
                    measurement.pop('partitions', None)
                    measurement.pop('no_layout_output', None)
                    files = [item for item in files if inside(root, item['path']).parent in die_folders]
                    known = {inside(root, item['path']) for item in files}
                directories = [excel]
                legacy_selection = any(path.parent == legacy_excel for path in known)
                if legacy_excel.is_dir() and (manifest.parent == root or legacy_selection):
                    directories.append(legacy_excel)
                elif not had_workspace and 'files' not in saved and not manifest.is_file():
                    directories.append(legacy_excel if legacy_excel.is_dir() else root)
                for directory in die_folders or directories:
                    for path in sorted(directory.iterdir()):
                        if table_file(path) and (measurement or path.suffix.lower() == '.xlsx') and not is_theory_coords_excel(path) and not is_mark_sidecar_file(path):
                            path = inside(directory,path)
                            if path not in known and path not in excluded:
                                files.append(dict(path=str(path),enabled=True))
                                known.add(path)
                die_count = len(die_folders)
    theory_dirs = [excel]
    if legacy_excel.is_dir():
        theory_dirs.append(legacy_excel)
    if measurement and measurement.get('root'):
        mroot = Path(measurement['root'])
        if mroot.is_dir():
            theory_dirs.append(mroot)
    theory_dirs.append(root)
    discovered_theory = discover_theory_coords_files(theory_dirs)
    theory_coords = ''
    explicitly_cleared_theory = ('theory_coords' in saved and saved.get('theory_coords') == '')
    if saved.get('theory_coords'):
        try:
            tc_path = theory_coords_file(root, saved['theory_coords'])
            if tc_path is not None:
                theory_coords = str(tc_path)
        except ValueError:
            theory_coords = ''
    if not theory_coords and not explicitly_cleared_theory and discovered_theory:
        theory_coords = str(discovered_theory[0])
    from .layer_def_common import _project_candidate_layerdef_dirs, discover_layer_definition_files
    discovered_layerdefs = discover_layer_definition_files(
        _project_candidate_layerdef_dirs(project_root=root, proj_file=project)
    )
    layer_def_path = ''
    if saved.get('layer_definition_file'):
        try:
            ld_p = layer_definition_file(root, saved['layer_definition_file'])
            if ld_p is not None:
                layer_def_path = str(ld_p)
        except ValueError:
            layer_def_path = ''
    if not layer_def_path and discovered_layerdefs:
        layer_def_path = str(discovered_layerdefs[0])
    saved_templates = []
    raw_saved_tpl = saved.get('templates') if 'templates' in saved else saved.get('template')
    if raw_saved_tpl:
        for item in split_template_spec(raw_saved_tpl):
            try:
                tpath = template_file(root, item)
            except ValueError:
                continue
            if tpath and tpath not in saved_templates:
                saved_templates.append(tpath)
    discovered_templates = discover_templates(root)
    if saved_templates:
        templates = list(saved_templates)
        for tpath in discovered_templates:
            if tpath not in templates:
                templates.append(tpath)
    elif 'template' not in saved and 'templates' not in saved:
        templates = discovered_templates
    elif len(discovered_templates) >= 1 and supplement is not None:
        templates = discovered_templates
    else:
        templates = []
    template = format_templates_text(templates)
    normalized = []
    for item in files:
        path = inside(root, item['path'])
        if path.parent in (excel, legacy_excel, *die_folders) and not path.is_file():
            continue
        if path.is_file() and is_theory_coords_excel(path):
            if not theory_coords and 'theory_coords' not in saved:
                theory_coords = str(path)
            continue
        if path.is_file() and is_mark_sidecar_file(path):
            continue
        entry = dict(path=str(path), enabled=bool(item.get('enabled', True)))
        if 'profile' in item:
            entry['profile'] = copy.deepcopy(item['profile'])
        normalized.append(entry)
    database = inside(root, saved.get('database') or root / 'Tasks/measurements.sqlite')
    output = inside(root, saved.get('output') or root / 'Output' / f'{root.name}.oas')
    if not database.is_file():
        database = inside(workspace, 'Tasks/measurements.sqlite')
        output = inside(workspace, Path('Output') / f'{root.name}.oas')
    controls = dict(saved.get('controls', {}))
    if measurement or (supplement and die_count):
        controls['dies'] = die_count
    default_profile = dict(DEFAULT_PROFILE, columns={label: label for label in HEADINGS}) if measurement else DEFAULT_PROFILE
    profile = copy.deepcopy(saved.get('profile', default_profile))
    if not measurement or not set(profile['columns']).intersection(HEADINGS):
        profile = copy.deepcopy(default_profile if measurement else profile)
    from .mark_info import normalize_mark_list, safe_analyze_panel_marks
    mark_search_dirs = []
    if measurement and measurement.get('root'):
        mark_search_dirs.append(Path(measurement['root']))
    mark_search_dirs.append(excel)
    if legacy_excel.is_dir():
        mark_search_dirs.append(legacy_excel)
    mark_search_dirs.append(root)
    auto_mark_info = safe_analyze_panel_marks(mark_search_dirs, project_root=root)
    marks_customized = bool(saved.get('marks_customized', False))
    if marks_customized and isinstance(saved.get('marks'), list):
        marks_rows = normalize_mark_list(saved.get('marks'))
        mark_info = dict(
            auto_mark_info,
            marks=marks_rows,
            customized=True,
            summary=(f'已载入 {len(marks_rows)} 个已保存 Mark（大板坐标，单位 μm；可手动编辑或点击「重新解析Mark」）'
                     if marks_rows else '已保存为空 Mark 列表（可手动添加或点击「重新解析Mark」）'),
        )
    else:
        marks_rows = list(auto_mark_info['marks'])
        mark_info = dict(auto_mark_info, marks=marks_rows, customized=False)
    return dict(folder=str(root), workspace=str(workspace), project=str(project), files=normalized,
                template=template, templates=[str(p) for p in templates], theory_coords=theory_coords,
                layer_definition_file=layer_def_path,
                marks=marks_rows, mark_info=mark_info, marks_customized=marks_customized,
                database=str(database), output=str(output),
                profile=profile, controls=controls, shared_mapping=bool(saved.get('shared_mapping', True)),
                measurement=measurement, supplement=supplement, excluded_excel=sorted(map(str,excluded)))


def reload_folder_files(folder, previous_files=(), previous_measurement=None):
    """Rescan the project folder on disk and refresh Excel / measurement / supplement / template files cleanly."""
    root = Path(folder).resolve()
    if not root.is_dir():
        raise ValueError('请选择已有项目文件夹')
    workspace = provision_project(root)
    excel = workspace / 'Excel'
    legacy_excel = inside(root, 'Excel')
    prev_by_path = {}
    for item in previous_files:
        try:
            prev_by_path[inside(root, item['path'])] = item
        except ValueError:
            continue

    supp_dirs = [excel]
    if legacy_excel.is_dir():
        supp_dirs.append(legacy_excel)
    supp_found = discover_supplement_files(supp_dirs)
    supplement = None
    die_folders = []
    if supp_found['error_files'] or supp_found['compensation_files']:
        measurement = None
        raw_files = []
        for raw_path in (*supp_found['error_files'], *supp_found['compensation_files']):
            sp = Path(raw_path).resolve()
            prev = prev_by_path.get(sp)
            raw_files.append(dict(path=str(sp), enabled=bool(prev.get('enabled', True)) if prev else True))
        files, auto_disabled = deduplicate_supplement_entries(
            raw_files, supp_found['error_files'], supp_found['compensation_files'],
        )
        enabled_paths = {Path(item['path']).resolve() for item in files if item['enabled']}
        active_err = [p for p in supp_found['error_files'] if Path(p).resolve() in enabled_paths]
        active_comp = [p for p in supp_found['compensation_files'] if Path(p).resolve() in enabled_paths]
        supplement = dict(
            mode='supplement',
            error_files=active_err,
            compensation_files=active_comp,
            all_error_files=list(supp_found['error_files']),
            all_compensation_files=list(supp_found['compensation_files']),
            auto_disabled=list(auto_disabled),
        )
        die_count = _infer_supplement_die_count(
            dict(error_files=active_err or supp_found['error_files'],
                 compensation_files=active_comp or supp_found['compensation_files'])
        ) or 0
    else:
        panel = quadrants.discover(root, workspace)
        if panel is not None:
            _, tables = quadrants.inputs(panel)
            measurement = dict(previous_measurement or {}, root=str(panel), format=quadrants.FORMAT)
            measurement.pop('partitions', None)
            measurement.pop('no_layout_output', None)
            primary = [path.resolve() for (q, _), path in tables.items() if q]
            files = []
            for path in primary:
                prev = prev_by_path.get(path)
                entry = dict(path=str(path), enabled=bool(prev.get('enabled', True)) if prev else True)
                if prev and 'profile' in prev:
                    entry['profile'] = copy.deepcopy(prev['profile'])
                files.append(entry)
            die_count = len({chip for q, chip in tables if q})
        else:
            po_panel = quadrants.discover_partitions_only(root, workspace)
            if po_panel is not None:
                part_qs, tables = quadrants.partition_only_inputs(po_panel, project_root=root)
                measurement = dict(
                    previous_measurement or {},
                    root=str(po_panel),
                    format=quadrants.PARTITIONS_ONLY_FORMAT,
                    partitions=list(part_qs),
                    no_layout_output=True,
                )
                primary = [
                    path.resolve()
                    for (q, _), plist in sorted(tables.items())
                    if q >= 1
                    for path in plist
                ]
                files = []
                for path in primary:
                    prev = prev_by_path.get(path)
                    entry = dict(path=str(path), enabled=bool(prev.get('enabled', True)) if prev else True)
                    if prev and 'profile' in prev:
                        entry['profile'] = copy.deepcopy(prev['profile'])
                    files.append(entry)
                die_count = len({chip for q, chip in tables if q >= 1})
            else:
                die_root = measurement_root(excel)
                die_folders = [inside(excel, path) for path in folders(die_root)] if die_root else []
                measurement = None
                if die_folders:
                    measurement = dict(previous_measurement or {}, root=str(die_root))
                    measurement.pop('format', None)
                    measurement.pop('partitions', None)
                    measurement.pop('no_layout_output', None)
                    scan_dirs = die_folders
                else:
                    scan_dirs = [excel]
                    if legacy_excel.is_dir():
                        scan_dirs.append(legacy_excel)
                discovered = []
                seen = set()
                for directory in scan_dirs:
                    if not directory.is_dir():
                        continue
                    for path in sorted(directory.iterdir()):
                        if table_file(path) and (measurement or path.suffix.lower() == '.xlsx') and not is_theory_coords_excel(path) and not is_mark_sidecar_file(path):
                            resolved = inside(directory, path)
                            if resolved not in seen:
                                seen.add(resolved)
                                discovered.append(resolved)
                if not discovered and not measurement:
                    for path in sorted(root.iterdir()):
                        if table_file(path) and path.suffix.lower() == '.xlsx' and not is_theory_coords_excel(path):
                            resolved = inside(root, path)
                            if resolved not in seen:
                                seen.add(resolved)
                                discovered.append(resolved)
                files = []
                for path in discovered:
                    prev = prev_by_path.get(path)
                    entry = dict(path=str(path), enabled=bool(prev.get('enabled', True)) if prev else True)
                    if prev and 'profile' in prev:
                        entry['profile'] = copy.deepcopy(prev['profile'])
                    files.append(entry)
                die_count = len(die_folders)

    theory_dirs = [excel]
    if legacy_excel.is_dir():
        theory_dirs.append(legacy_excel)
    if measurement and measurement.get('root'):
        mroot = Path(measurement['root'])
        if mroot.is_dir():
            theory_dirs.append(mroot)
    theory_dirs.append(root)
    discovered_theory = discover_theory_coords_files(theory_dirs)
    theory_coords = str(discovered_theory[0]) if discovered_theory else ''

    from .layer_def_common import _project_candidate_layerdef_dirs, discover_layer_definition_files
    discovered_layerdefs = discover_layer_definition_files(_project_candidate_layerdef_dirs(project_root=root))
    layer_def_path = str(discovered_layerdefs[0]) if discovered_layerdefs else ''

    templates = discover_templates(root)
    from .mark_info import safe_analyze_panel_marks
    mark_search_dirs = []
    if measurement and measurement.get('root'):
        mark_search_dirs.append(Path(measurement['root']))
    mark_search_dirs.append(excel)
    if legacy_excel.is_dir():
        mark_search_dirs.append(legacy_excel)
    mark_search_dirs.append(root)
    mark_info = safe_analyze_panel_marks(mark_search_dirs, project_root=root)
    default_profile = dict(DEFAULT_PROFILE, columns={label: label for label in HEADINGS}) if measurement else DEFAULT_PROFILE
    return dict(
        files=files, measurement=measurement, supplement=supplement, die_count=die_count,
        default_profile=copy.deepcopy(default_profile),
        template=format_templates_text(templates), templates=[str(p) for p in templates],
        theory_coords=theory_coords,
        layer_definition_file=layer_def_path,
        marks=list(mark_info['marks']),
        mark_info=mark_info,
    )


def save_folder(folder, project, files, database, output, profile, controls, shared_mapping=True, template=None,
                measurement=None, excluded_excel=(), theory_coords=None, layer_definition_file_path=None,
                marks=None, marks_customized=None):
    root = Path(folder).resolve()
    workspace = provision_project(root)
    def relative(path):
        return inside(root, path).relative_to(root).as_posix()
    payload = dict(schema=1, project=relative(project), files=[dict(path=relative(p['path']), enabled=p['enabled'], **({'profile': p['profile']} if 'profile' in p else {})) for p in files],
                   database=relative(database), output=relative(output), profile=profile, controls=controls, shared_mapping=shared_mapping)
    resolved_templates = template_files(root, template) if template else []
    if len(resolved_templates) == 1:
        payload['template'] = relative(resolved_templates[0])
    elif len(resolved_templates) > 1:
        payload['templates'] = [relative(p) for p in resolved_templates]
        payload['template'] = '; '.join(payload['templates'])
    if theory_coords is not None:
        tc_text = str(theory_coords).strip()
        if tc_text:
            tc_path = theory_coords_file(root, tc_text)
            payload['theory_coords'] = relative(tc_path)
        else:
            tc_dirs = [workspace / 'Excel']
            leg = inside(root, 'Excel')
            if leg.is_dir():
                tc_dirs.append(leg)
            if measurement and measurement.get('root'):
                mroot = Path(measurement['root'])
                if mroot.is_dir():
                    tc_dirs.append(mroot)
            tc_dirs.append(root)
            if discover_theory_coords_files(tc_dirs):
                payload['theory_coords'] = ''
    if layer_definition_file_path is not None:
        ld_text = str(layer_definition_file_path).strip()
        if ld_text:
            ld_path = layer_definition_file(root, ld_text)
            payload['layer_definition_file'] = relative(ld_path)
    if marks is not None:
        from .mark_info import normalize_mark_list
        payload['marks'] = normalize_mark_list(marks)
    if marks_customized is not None:
        payload['marks_customized'] = bool(marks_customized)
    if measurement:
        payload['measurement'] = {key: value for key, value in measurement.items() if key != 'root'}
    selected = {inside(root,item['path']) for item in files}
    payload['excluded_excel'] = sorted(relative(path) for path in excluded_excel if inside(root, path) not in selected)
    atomic_save(inside(workspace, SETTINGS), payload)


def layer_definition_file(root, value):
    if not value:
        return None
    path = inside(root, value)
    if path.suffix.lower() != '.json' or not path.is_file():
        raise ValueError(f'图层定义须为已有 .layerdef.json / .json 文件：{value}')
    if any(path.is_relative_to(inside(root, directory)) for directory in (
            'Output', f'{REALDATA_DIRECTORY}/Output')):
        raise ValueError('图层定义文件须存放在 Output 目录之外')
    return path


def theory_coords_file(root, value):
    if not value:
        return None
    path = inside(root, value)
    if path.suffix.lower() != '.xlsx' or not path.is_file():
        raise ValueError(f'理论坐标 Excel 须为已有 .xlsx 文件：{value}')
    if any(path.is_relative_to(inside(root, directory)) for directory in (
            'Output', f'{REALDATA_DIRECTORY}/Output')):
        raise ValueError('理论坐标 Excel 须存放在 Output 目录之外')
    return path


def template_file(root, value):
    if not value:
        return None
    path = inside(root,value)
    if path.suffix.lower() not in ('.gds','.oas','.oasis') or not path.is_file():
        raise ValueError(f'模板图纸须为已有GDS/OAS文件：{value}')
    if any(path.is_relative_to(inside(root, directory)) for directory in (
            'Output', f'{REALDATA_DIRECTORY}/Output')):
        raise ValueError('模板图纸须存放在Output目录之外')
    return path


def copy_excel(folder, paths, stop):
    return copy_inputs(folder,paths,stop,'Excel',('.xlsx',))


def copy_inputs(folder, paths, stop, subfolder, suffixes):
    """Copy external inputs without altering originals or replacing existing data."""
    root = Path(folder).resolve()
    destination = inside(provision_project(root), subfolder)
    destination.mkdir(parents=True, exist_ok=True)
    result = []
    for raw in paths:
        if stop.is_set():
            raise InterruptedError('已停止添加输入文件')
        source = Path(raw).resolve()
        if not source.is_file() or source.suffix.lower() not in suffixes:
            raise ValueError(f'输入文件格式无效：{source}')
        if source.is_relative_to(destination):
            result.append(str(source))
            continue
        digest = sha256(source, stop)
        target = inside(destination, source.name)
        if target.exists() and sha256(target, stop) != digest:
            if source.name.casefold().endswith('.layerdef.json'):
                base_stem = source.name[:-len('.layerdef.json')]
                target = inside(destination, f'{base_stem}-{digest[:16]}.layerdef.json')
            else:
                target = inside(destination, source.stem + '-' + digest[:16] + source.suffix)
        if not target.exists():
            fd, name = tempfile.mkstemp(prefix='.excel-', dir=destination)
            try:
                with os.fdopen(fd, 'wb') as out, source.open('rb') as inp:
                    while chunk := inp.read(1024 * 1024):
                        if stop.is_set():
                            raise InterruptedError('已停止复制输入文件')
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())
                if sha256(name, stop) != digest:
                    raise ValueError('复制过程中输入文件发生变化，请关闭编辑后重试')
                try:
                    os.link(name, target)
                except FileExistsError:
                    if sha256(target, stop) != digest:
                        raise ValueError('目标输入文件被其他程序修改')
            finally:
                Path(name).unlink(missing_ok=True)
        elif sha256(target, stop) != digest:
            raise ValueError('目标输入文件摘要冲突')
        result.append(str(target))
    return result


def install_case(destination, cases=EXAMPLE_CASES):
    """Place the example project next to built EXEs; never alter an existing project.

    Only SH22 is provisioned by default. Other shipped cases can be installed by name.
    """
    root_jobs = Path(__file__).resolve().parents[1] / 'Jobs'
    jobs = Path(destination).resolve() / 'Jobs'
    jobs.mkdir(parents=True, exist_ok=True)
    for folder in cases:
        inputs = CASE_INPUTS.get(folder)
        if inputs is None:
            raise ValueError(f'未知测试案例：{folder}')
        source = root_jobs / folder
        target = jobs / folder
        if target.exists() or not source.is_dir():
            continue
        from die_shift_studio.worker_health import SafeTemporaryDirectory
        with SafeTemporaryDirectory(prefix='.case-', dir=jobs) as temp:
            stage = Path(temp) / folder
            provision_project(stage)
            # Only the reviewed case inputs, never copy a developer's task outputs.
            for name in inputs:
                (stage / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / name, stage / name)
            if not target.exists():
                os.rename(stage, target)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--install-case', required=True)
    install_case(parser.parse_args().install_case)
