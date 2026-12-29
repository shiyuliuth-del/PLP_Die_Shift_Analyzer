"""Translate bridged template polygons and merge multi-file templates into final OAS."""
from collections import deque
import math
import os
from pathlib import Path
import tempfile
import uuid

from .storage import atomic_replace, sha256


def compatible_template(path, digest, cache, stop):
    import gdstk
    import numpy as np
    import shapely
    from die_shift_studio.oas_template import simple_template_faces

    source = Path(path)
    cache = cache / 'Templates'
    target = cache / f'{digest}-simple-v1.oas'
    reader = gdstk.read_gds if source.suffix.lower() == '.gds' else gdstk.read_oas
    layout = reader(source)
    # The DieWarpStudio template writer accepts ASCII strings. Carry distinct
    # tokens through its output and restore the original strings at publication.
    prefix = f'RDA_{digest}_'
    restore = {}

    def portable(value):
        if value is None or (value.isascii() and not value.startswith(prefix)):
            return value
        token = prefix + value.encode('utf-8').hex()
        restore[token] = value
        return token

    for cell in layout.cells:
        for label in cell.labels:
            label.text = portable(label.text)
    layout.layer_names = {
        key: tuple(portable(name) for name in names)
        for key, names in layout.layer_names.items()
    }
    if restore:
        target = cache / f'{digest}-portable-v1.oas'
    changed = bool(restore)
    for cell in layout.cells:
        shapes = cell.polygons
        for start in range(0, len(shapes), 2048):
            if stop.is_set():
                raise InterruptedError('已停止读取模板图纸')
            batch = shapes[start:start+2048]
            polygons = [shapely.Polygon(item.points) for item in batch]
            for shape, polygon, valid in zip(batch, polygons, shapely.is_valid(polygons)):
                if valid:
                    continue
                changed = True
                simple = []
                for piece in simple_template_faces(polygon):
                    converted = gdstk.Polygon(np.asarray(piece.exterior.coords)[:-1],
                                              layer=shape.layer, datatype=shape.datatype)
                    converted.properties = shape.properties
                    converted.repetition = shape.repetition
                    simple.append(converted)
                cell.remove(shape)
                cell.add(*simple)
    if sha256(path, stop) != digest:
        raise ValueError('读取过程中模板图纸发生变化')
    if not changed:
        return path, digest, restore
    cache.mkdir(parents=True, exist_ok=True)
    fd, scratch = tempfile.mkstemp(prefix='.template-', suffix='.oas', dir=cache)
    os.close(fd)
    try:
        layout.write_oas(scratch, detect_rectangles=False, validation='crc32')
        normalized = sha256(scratch, stop)
        # A fresh deterministic encoding verifies the cache before the vendor
        # opens it; a modified file with the same name is never trusted.
        if not target.is_file() or sha256(target, stop) != normalized:
            os.replace(scratch, target)
    finally:
        Path(scratch).unlink(missing_ok=True)
    return str(target), normalized, restore


def _prune_unreachable_cells(lib, keep_tops):
    """Remove all cells in ``lib`` not reachable from ``keep_tops``."""
    import gdstk

    keep_ids = {id(c) for c in keep_tops}
    by_name = {c.name: c for c in lib.cells}
    queue = deque(keep_tops)
    while queue:
        cur = queue.popleft()
        for ref in cur.references:
            target = ref.cell if isinstance(ref.cell, gdstk.Cell) else by_name.get(ref.cell_name)
            if target is not None and id(target) not in keep_ids:
                keep_ids.add(id(target))
                queue.append(target)
    dead = [c for c in list(lib.cells) if id(c) not in keep_ids]
    if dead:
        lib.remove(*dead)
    return len(dead)


def merge_templates_into_oas(
    base_oas,
    template_paths=(),
    destination=None,
    stop=None,
    *,
    omit_package_cells=(),
    replace_package_cells=(),
    replace_with_original_cells=None,
    add_bypass_original_cells=None,
    add_unmeasured_original_cells=None,
    pose_bin_groups=None,
    original_cell_builder=None,
    extra_common_injector=None,
    mark_injector=None,
    flatten_packages=False,
    create_cells=None,
    level=3,
    compact=False,
    force_rewrite=False,
    on_progress=None,
):
    """Strip omitted ERROR/FAIL packages, replace Spec-1 packages with one shared original Cell,
    place unmeasured theoretical package positions with that same shared original Cell,
    and/or hierarchically merge GDS/OAS templates into final OAS.

    - When ``replace_with_original_cells`` is non-empty (Spec-1 W/S gate fallback), builds ONE shared
      original cell via ``original_cell_builder`` (e.g. ``G_ORIGINAL``), discards all reconstructed
      copper and diagnostic markers for those package slots, and places references to that single
      shared cell at each package's exact placement origin (preserved even if ``omit_package_cells``
      or ``flatten_packages`` is active).
    - When ``add_unmeasured_original_cells`` is non-empty (theoretical coordinates sites with no
      measurement data), reuses that exact same shared ``G_ORIGINAL`` cell and places direct
      references at each unmeasured ``(x_um, y_um)`` origin on ``TopCell`` in one fast batch.
    - When ``omit_package_cells`` is non-empty (``不输出失效封装``), drops references matching those
      package cell names from ``TopCell`` and prunes their unreferenced cells/subcells so those
      package slots remain completely empty in the output OAS.
    - When ``template_paths`` is non-empty, preserves full cell hierarchies (including large prior-run
      panel OAS files) without flattening, guarantees zero cell-name collisions via ``G_TPL<k>_``
      prefixes, and when ``replace_package_cells`` is provided (Supplement Mode), drops stale
      references matching those package cell names from template top-level cells and prunes their
      unreferenced stale subcells.
    """
    import gdstk

    templates = [Path(p).resolve() for p in (template_paths or ()) if p]
    if isinstance(replace_with_original_cells, dict):
        orig_map = {str(k): (float(v[0]), float(v[1])) for k, v in replace_with_original_cells.items() if k and v is not None}
    elif replace_with_original_cells:
        orig_map = {str(k): (float(v[0]), float(v[1])) for k, v in replace_with_original_cells if k and v is not None}
    else:
        orig_map = {}

    if isinstance(add_bypass_original_cells, dict):
        bypass_orig_map = {
            str(k): (float(v[0]), float(v[1]))
            for k, v in add_bypass_original_cells.items()
            if k and v is not None and str(k) not in orig_map
        }
    elif add_bypass_original_cells:
        bypass_orig_map = {
            str(k): (float(v[0]), float(v[1]))
            for k, v in add_bypass_original_cells
            if k and v is not None and str(k) not in orig_map
        }
    else:
        bypass_orig_map = {}

    bin_groups = dict(pose_bin_groups) if isinstance(pose_bin_groups, dict) and pose_bin_groups else {}

    unmeasured_origins = []
    seen_unmeasured = set()
    raw_unmeasured = (
        add_unmeasured_original_cells.values()
        if isinstance(add_unmeasured_original_cells, dict)
        else (add_unmeasured_original_cells or ())
    )
    for item in raw_unmeasured:
        if item is None:
            continue
        if (isinstance(item, (tuple, list)) and len(item) == 2
                and isinstance(item[1], (tuple, list)) and len(item[1]) == 2):
            origin_xy = (float(item[1][0]), float(item[1][1]))
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            origin_xy = (float(item[0]), float(item[1]))
        else:
            continue
        if not (math.isfinite(origin_xy[0]) and math.isfinite(origin_xy[1])):
            continue
        dedup_key = (round(origin_xy[0], 6), round(origin_xy[1], 6))
        if dedup_key not in seen_unmeasured:
            seen_unmeasured.add(dedup_key)
            unmeasured_origins.append(origin_xy)

    # Packages actively filled with the shared original drawing are never omitted by omit_error_packages.
    omit_set = {str(name) for name in (omit_package_cells or ()) if name} - set(orig_map) - set(bypass_orig_map)
    has_other_ops = bool(
        templates or omit_set or orig_map or bypass_orig_map or unmeasured_origins
        or bin_groups or flatten_packages or force_rewrite
    )
    if not has_other_ops and extra_common_injector is None and mark_injector is None:
        return dict(
            merged_templates=0,
            replaced_packages=0,
            omitted_packages=0,
            replaced_with_original=0,
            added_bypass_original=0,
            added_unmeasured_original=0,
            pose_bin_unique_cells=0,
            pose_bin_expanded_packages=0,
            original_cell_name='',
            injected_common_layers=[],
            injected_common_cell='',
            injected_common_polygons=0,
            empty_source_common_layers=[],
            unmatched_flat_templates=[],
            mark_info={},
            rewrote_oas=False,
        )
    if stop is not None and stop.is_set():
        raise InterruptedError('已停止整理最终 OAS 图纸')

    base_path = Path(base_oas).resolve()
    dest_path = Path(destination or base_path).resolve()
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    out_lib = gdstk.read_oas(str(base_path))
    tops = out_lib.top_level()
    out_top = next((c for c in tops if c.name == 'TopCell'), None)
    if out_top is None:
        if len(tops) == 1:
            out_top = tops[0]
        else:
            out_top = out_lib.new_cell('TopCell')
            for cell in tops:
                out_top.add(gdstk.Reference(cell))

    replaced_orig_total = 0
    added_bypass_total = 0
    added_unmeasured_total = 0
    pose_bin_unique_cells = 0
    pose_bin_expanded_packages = 0
    original_cell_name = ''
    g_orig = None
    if orig_map or bypass_orig_map or unmeasured_origins:
        if original_cell_builder is None:
            raise ValueError('填充共享原始封装图形缺少 original_cell_builder')
        used_init = {c.name for c in out_lib.cells}
        g_orig = original_cell_builder(out_lib, used_init)
        original_cell_name = g_orig.name
    direct_shared_refs = bool(flatten_packages) if create_cells is None else (not bool(create_cells))
    if orig_map:
        if on_progress:
            on_progress(f'正在将 {len(orig_map)} 个超规格1封装替换为共享原始图形 Cell')
        # Remove existing reconstructed references for these package slots first.
        old_refs = [ref for ref in list(out_top.references) if ref.cell_name in orig_map]
        if old_refs:
            out_top.remove(*old_refs)
        old_cells = [c for c in list(out_lib.cells) if c.name in orig_map]
        if old_cells:
            out_lib.remove(*old_cells)
        if direct_shared_refs:
            out_top.add(*(gdstk.Reference(g_orig, origin=origin_xy) for origin_xy in orig_map.values()))
            replaced_orig_total = len(orig_map)
        else:
            wrapper_refs = []
            for pkg_name, origin_xy in orig_map.items():
                wrapper = out_lib.new_cell(pkg_name)
                wrapper.add(gdstk.Reference(g_orig, origin=(0.0, 0.0)))
                wrapper_refs.append(gdstk.Reference(wrapper, origin=origin_xy))
                replaced_orig_total += 1
            if wrapper_refs:
                out_top.add(*wrapper_refs)
        _prune_unreachable_cells(out_lib, [out_top])

    if bypass_orig_map:
        if on_progress:
            on_progress(f'正在为 {len(bypass_orig_map)} 个忽略重构封装摆放共享原始图形 Cell（{original_cell_name}）')
        old_brefs = [ref for ref in list(out_top.references) if ref.cell_name in bypass_orig_map]
        if old_brefs:
            out_top.remove(*old_brefs)
        old_bcells = [c for c in list(out_lib.cells) if c.name in bypass_orig_map]
        if old_bcells:
            out_lib.remove(*old_bcells)
        if direct_shared_refs:
            out_top.add(*(gdstk.Reference(g_orig, origin=origin_xy) for origin_xy in bypass_orig_map.values()))
            added_bypass_total = len(bypass_orig_map)
        else:
            b_wrapper_refs = []
            for pkg_name, origin_xy in bypass_orig_map.items():
                wrapper = out_lib.new_cell(pkg_name)
                wrapper.add(gdstk.Reference(g_orig, origin=(0.0, 0.0)))
                b_wrapper_refs.append(gdstk.Reference(wrapper, origin=origin_xy))
                added_bypass_total += 1
            if b_wrapper_refs:
                out_top.add(*b_wrapper_refs)
        _prune_unreachable_cells(out_lib, [out_top])

    if unmeasured_origins:
        if on_progress:
            on_progress(f'正在为 {len(unmeasured_origins)} 个无量测理论封装位置摆放共享原始封装 Cell（{original_cell_name}）')
        out_top.add(*(gdstk.Reference(g_orig, origin=origin_xy) for origin_xy in unmeasured_origins))
        added_unmeasured_total = len(unmeasured_origins)

    omitted_total = 0
    if omit_set:
        if on_progress:
            on_progress(f'正在从最终 OAS 剔除 {len(omit_set)} 个失效封装（不输出失效封装）')
        stale_out = [ref for ref in list(out_top.references) if ref.cell_name in omit_set]
        if stale_out:
            out_top.remove(*stale_out)
            omitted_total = len(stale_out)
        _prune_unreachable_cells(out_lib, [out_top])

    injected_common_info = dict(
        injected_layers=[], injected_polygons=0, common_cell_name='', empty_source_layers=[], modified=False,
    )
    if extra_common_injector is not None:
        if on_progress:
            on_progress('正在核对图层定义过孔与线路层并写入 G_COMMON')
        res_inj = extra_common_injector(out_lib, out_top)
        if isinstance(res_inj, dict):
            injected_common_info = res_inj
        if not has_other_ops and mark_injector is None and not injected_common_info.get('modified'):
            return dict(
                merged_templates=0,
                replaced_packages=0,
                omitted_packages=0,
                replaced_with_original=0,
                added_bypass_original=0,
                added_unmeasured_original=0,
                pose_bin_unique_cells=0,
                pose_bin_expanded_packages=0,
                original_cell_name='',
                injected_common_layers=list(injected_common_info.get('injected_layers') or ()),
                injected_common_cell=str(injected_common_info.get('common_cell_name') or ''),
                injected_common_polygons=int(injected_common_info.get('injected_polygons') or 0),
                empty_source_common_layers=list(injected_common_info.get('empty_source_layers') or ()),
                unmatched_flat_templates=[],
                mark_info={},
                rewrote_oas=False,
            )

    if bin_groups:
        if on_progress:
            on_progress(f'正在将 {len(bin_groups)} 个姿态量化桶展开为共享 Cell（G_BIN_*）')
        top_refs_by_name = {}
        for ref in list(out_top.references):
            top_refs_by_name.setdefault(ref.cell_name, []).append(ref)
        cells_by_name = {c.name: c for c in out_lib.cells}
        used_bin_names = set(cells_by_name)
        for rep_name, grp in bin_groups.items():
            if stop is not None and stop.is_set():
                raise InterruptedError('已停止展开姿态量化分桶 Cell')
            rep_refs = top_refs_by_name.get(rep_name)
            if not rep_refs:
                continue
            rep_ref = rep_refs[0]
            rep_cell = rep_ref.cell if isinstance(rep_ref.cell, gdstk.Cell) else cells_by_name.get(rep_name)
            members = list(grp.get('members') or ())
            if rep_cell is None or not members:
                continue
            rep_orig = grp.get('rep_origin')
            if isinstance(rep_orig, (list, tuple)) and len(rep_orig) == 2:
                ref_dx = float(rep_ref.origin[0]) - float(rep_orig[0])
                ref_dy = float(rep_ref.origin[1]) - float(rep_orig[1])
            else:
                ref_dx = ref_dy = 0.0
            pref_bin = str(grp.get('bin_cell') or f'G_BIN_{rep_name}')
            if not pref_bin.startswith('G_'):
                pref_bin = f'G_BIN_{pref_bin}'
            bin_name = pref_bin
            if bin_name in used_bin_names:
                seq_b = 1
                while f'{pref_bin}_{seq_b}' in used_bin_names:
                    seq_b += 1
                bin_name = f'{pref_bin}_{seq_b}'
            used_bin_names.add(bin_name)

            g_bin = out_lib.new_cell(bin_name)
            if rep_cell.polygons:
                g_bin.add(*(p.copy() for p in rep_cell.polygons))
            if rep_cell.paths:
                g_bin.add(*(p.copy() for p in rep_cell.paths))
            if rep_cell.labels:
                g_bin.add(*(lb.copy() for lb in rep_cell.labels))
            if rep_cell.references:
                g_bin.add(*(r.copy() for r in rep_cell.references))
            cells_by_name[bin_name] = g_bin

            out_top.remove(*rep_refs)
            out_lib.remove(rep_cell)
            cells_by_name.pop(rep_name, None)
            used_bin_names.discard(rep_name)

            ref_rot = rep_ref.rotation
            ref_mag = rep_ref.magnification
            ref_xref = rep_ref.x_reflection
            new_top_refs = []
            for m_name, m_pos in members:
                m_xy = (float(m_pos[0]) + ref_dx, float(m_pos[1]) + ref_dy)
                if direct_shared_refs:
                    new_top_refs.append(gdstk.Reference(
                        g_bin, origin=m_xy, rotation=ref_rot,
                        magnification=ref_mag, x_reflection=ref_xref,
                    ))
                else:
                    old_m = cells_by_name.pop(m_name, None)
                    if old_m is not None:
                        out_lib.remove(old_m)
                    m_wrap = out_lib.new_cell(m_name)
                    m_wrap.add(gdstk.Reference(g_bin, origin=(0.0, 0.0)))
                    cells_by_name[m_name] = m_wrap
                    used_bin_names.add(m_name)
                    new_top_refs.append(gdstk.Reference(
                        m_wrap, origin=m_xy, rotation=ref_rot,
                        magnification=ref_mag, x_reflection=ref_xref,
                    ))
                pose_bin_expanded_packages += 1
            if new_top_refs:
                out_top.add(*new_top_refs)
            pose_bin_unique_cells += 1
        if pose_bin_unique_cells:
            _prune_unreachable_cells(out_lib, [out_top])

    if flatten_packages:
        shared_prefixes = ('G_', 'RDA_LAYER_', 'RDA_TEMPLATE_')
        dissolved_any = False
        for _ in range(16):
            pkg_refs = [
                ref for ref in list(out_top.references)
                if not ref.cell_name.startswith(shared_prefixes)
            ]
            if not pkg_refs:
                break
            dissolved_any = True
            add_polys = []
            add_paths = []
            add_labels = []
            add_refs = []
            for ref in pkg_refs:
                child = ref.cell if isinstance(ref.cell, gdstk.Cell) else None
                simple_translate = (
                    child is not None
                    and not ref.rotation
                    and not ref.x_reflection
                    and (ref.magnification is None or abs(float(ref.magnification) - 1.0) <= 1e-12)
                    and (ref.repetition is None or ref.repetition.size <= 1)
                )
                if simple_translate:
                    ox, oy = float(ref.origin[0]), float(ref.origin[1])
                    for poly in child.polygons:
                        add_polys.append(poly.copy().translate(ox, oy))
                    for path_obj in child.paths:
                        add_paths.append(path_obj.copy().translate(ox, oy))
                    for label in child.labels:
                        clone = label.copy()
                        clone.origin = (float(clone.origin[0]) + ox, float(clone.origin[1]) + oy)
                        add_labels.append(clone)
                    for link in child.references:
                        clone = link.copy()
                        clone.origin = (float(clone.origin[0]) + ox, float(clone.origin[1]) + oy)
                        add_refs.append(clone)
                else:
                    add_polys.extend(ref.get_polygons(apply_repetitions=True, include_paths=True))
                    add_labels.extend(ref.get_labels(apply_repetitions=True))
            out_top.remove(*pkg_refs)
            if add_polys:
                out_top.add(*add_polys)
            if add_paths:
                out_top.add(*add_paths)
            if add_labels:
                out_top.add(*add_labels)
            if add_refs:
                out_top.add(*add_refs)
        if dissolved_any:
            _prune_unreachable_cells(out_lib, [out_top])

    used_names = {cell.name for cell in out_lib.cells}
    merged_layer_names = dict(out_lib.layer_names)
    replace_set = {str(name) for name in (replace_package_cells or ()) if name}
    replaced_total = 0
    unmatched_flat_templates = []

    def _unique_name(preferred, prefix):
        if preferred not in used_names:
            used_names.add(preferred)
            return preferred
        candidate = f'{prefix}_{preferred}'
        if candidate not in used_names:
            used_names.add(candidate)
            return candidate
        seq = 1
        while f'{candidate}_{seq}' in used_names:
            seq += 1
        final = f'{candidate}_{seq}'
        used_names.add(final)
        return final

    for idx, tpl_path in enumerate(templates):
        if stop is not None and stop.is_set():
            raise InterruptedError('已停止合并模板图纸')
        if not tpl_path.is_file():
            raise FileNotFoundError(f'模板图纸不存在：{tpl_path}')
        if tpl_path.suffix.lower() not in ('.gds', '.oas', '.oasis'):
            raise ValueError(f'不支持的模板图纸格式：{tpl_path.name}')
        if on_progress:
            on_progress(f'正在合并模板图纸 {idx + 1}/{len(templates)}：{tpl_path.name}')

        reader = gdstk.read_gds if tpl_path.suffix.lower() == '.gds' else gdstk.read_oas
        # Load natively rescaled into out_lib.unit to preserve full float64 precision across unit differences (e.g. mm -> um).
        tpl_lib = reader(str(tpl_path), unit=out_lib.unit)
        tpl_tops = tpl_lib.top_level()
        if not tpl_tops:
            raise ValueError(f'模板图纸没有顶层单元：{tpl_path.name}')
        if tpl_lib.precision and math.isfinite(tpl_lib.precision) and tpl_lib.precision > 0:
            out_lib.precision = max(1e-12, min(out_lib.precision, float(tpl_lib.precision)))
        for key, names in tpl_lib.layer_names.items():
            merged_layer_names.setdefault(key, names)

        # In Supplement Mode, strip stale references to packages that are being replaced.
        tpl_replaced = 0
        if replace_set:
            for tpl_top in tpl_tops:
                stale_refs = [ref for ref in list(tpl_top.references) if ref.cell_name in replace_set]
                if stale_refs:
                    tpl_top.remove(*stale_refs)
                    tpl_replaced += len(stale_refs)
            replaced_total += tpl_replaced
            if tpl_replaced == 0 and any(t.name == 'TopCell' and t.polygons and not any(r.cell_name.startswith('Package_') for r in t.references) for t in tpl_tops):
                unmatched_flat_templates.append(tpl_path.name)

        # Collect only reachable non-top cells from surviving references so pruned stale packages are omitted.
        top_ids = {id(c) for c in tpl_tops}
        by_name = {c.name: c for c in tpl_lib.cells}
        reachable = []
        seen_ids = set(top_ids)
        queue = deque(tpl_tops)
        while queue:
            cur = queue.popleft()
            for ref in cur.references:
                target_cell = ref.cell if isinstance(ref.cell, gdstk.Cell) else by_name.get(ref.cell_name)
                if target_cell is None or id(target_cell) in seen_ids:
                    continue
                seen_ids.add(id(target_cell))
                reachable.append(target_cell)
                queue.append(target_cell)

        prefix = f'G_TPL{idx + 1}'
        for cell in reachable:
            if cell.name in used_names:
                cell.name = _unique_name(cell.name, prefix)
            else:
                used_names.add(cell.name)
            out_lib.add(cell)

        for tpl_top in tpl_tops:
            if tpl_top.references:
                out_top.add(*(ref.copy() for ref in tpl_top.references))
            has_direct = bool(tpl_top.polygons or tpl_top.paths or tpl_top.labels)
            if has_direct:
                preferred = 'G_TEMPLATE' if idx == 0 and 'G_TEMPLATE' not in used_names else f'G_TEMPLATE_{idx + 1}'
                wrapper = out_lib.new_cell(_unique_name(preferred, prefix))
                if tpl_top.polygons:
                    wrapper.add(*(poly.copy() for poly in tpl_top.polygons))
                if tpl_top.paths:
                    wrapper.add(*(path_obj.copy() for path_obj in tpl_top.paths))
                if tpl_top.labels:
                    wrapper.add(*(label.copy() for label in tpl_top.labels))
                out_top.add(gdstk.Reference(wrapper))

    out_lib.layer_names = merged_layer_names

    mark_info_stats = {}
    if mark_injector is not None:
        if on_progress:
            on_progress('正在写入独立 Mark 总单元 G_MARK 与共享子 Cell')
        try:
            res_mark = mark_injector(out_lib, out_top)
            if isinstance(res_mark, dict):
                mark_info_stats = res_mark
        except (InterruptedError, KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:
            mark_info_stats = dict(modified=False, error=str(exc))
    if (not has_other_ops and not injected_common_info.get('modified')
            and not mark_info_stats.get('modified')):
        return dict(
            merged_templates=0,
            replaced_packages=0,
            omitted_packages=0,
            replaced_with_original=0,
            added_bypass_original=0,
            added_unmeasured_original=0,
            pose_bin_unique_cells=0,
            pose_bin_expanded_packages=0,
            original_cell_name='',
            injected_common_layers=list(injected_common_info.get('injected_layers') or ()),
            injected_common_cell=str(injected_common_info.get('common_cell_name') or ''),
            injected_common_polygons=int(injected_common_info.get('injected_polygons') or 0),
            empty_source_common_layers=list(injected_common_info.get('empty_source_layers') or ()),
            unmatched_flat_templates=[],
            mark_info=mark_info_stats,
            rewrote_oas=False,
        )

    tmp_path = dest_path.parent / f'.merge-tpl-{uuid.uuid4().hex}.oas'
    try:
        if stop is not None and stop.is_set():
            raise InterruptedError('已停止整理最终 OAS 图纸')
        out_lib.write_oas(
            str(tmp_path),
            compression_level=max(0, min(9, int(level))),
            detect_rectangles=bool(compact),
            detect_trapezoids=False,
            validation=None,
        )
        if not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
            raise ValueError('整理后的最终 OAS 文件缺失或为空')
        atomic_replace(tmp_path, dest_path, stop)
    finally:
        tmp_path.unlink(missing_ok=True)
    return dict(
        merged_templates=len(templates),
        replaced_packages=replaced_total,
        omitted_packages=omitted_total,
        replaced_with_original=replaced_orig_total,
        added_bypass_original=added_bypass_total,
        added_unmeasured_original=added_unmeasured_total,
        pose_bin_unique_cells=pose_bin_unique_cells,
        pose_bin_expanded_packages=pose_bin_expanded_packages,
        original_cell_name=original_cell_name,
        injected_common_layers=list(injected_common_info.get('injected_layers') or ()),
        injected_common_cell=str(injected_common_info.get('common_cell_name') or ''),
        injected_common_polygons=int(injected_common_info.get('injected_polygons') or 0),
        empty_source_common_layers=list(injected_common_info.get('empty_source_layers') or ()),
        unmatched_flat_templates=unmatched_flat_templates,
        mark_info=mark_info_stats,
        rewrote_oas=True,
    )
