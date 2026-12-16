"""General DXF drawing import using KLayout's native DXF reader."""
from collections import defaultdict
import math
from pathlib import Path
from tempfile import mkdtemp
import shutil

UNITS = {1:25400.,2:304800.,4:1000.,5:10000.,6:1e6,8:.0254,9:25.4,
         10:914400.,13:1.,14:1e5,15:1e7,16:1e9,21:1200e6/3937}


def _canonical_loop(pts):
    """Canonicalize a closed sequence of (qx, qy, qb) up to cyclic shift and reversal."""
    # Drop consecutive identical zero-bulge vertices.
    cleaned = []
    n = len(pts)
    for i, item in enumerate(pts):
        nxt = pts[(i + 1) % n]
        if item[0] == nxt[0] and item[1] == nxt[1] and item[2] == 0:
            continue
        cleaned.append(item)
    if len(cleaned) < 2:
        return None
    m = len(cleaned)

    def best_rot(seq):
        min_val = min(seq)
        return min(tuple(seq[idx:] + seq[:idx]) for idx, val in enumerate(seq) if val == min_val)

    fwd = best_rot(cleaned)
    # Reverse cyclic loop: edge (v_k -> v_{k-1}) reverses bulge of (v_{k-1} -> v_k).
    rev_list = [(cleaned[k][0], cleaned[k][1], -cleaned[(k - 1) % m][2]) for k in range(m - 1, -1, -1)]
    rev = best_rot(rev_list)
    return fwd if fwd <= rev else rev


def _deduplicate_space(space, grid):
    """Remove duplicate zero-width closed contours and duplicate LINE/ARC cycles in one DXF space.

    KLayout's DXF polyline_mode 3/4 uses even-odd (XOR) edge merging per cell/space, so any
    even-multiplicity duplicate closed contour (e.g. stacked duplicate CIRCLE vias) cancels out
    and disappears. Removing exact grid-coincident duplicates per space rescues those shapes
    while preserving genuine holes (concentric contours) and shared interior edges of adjacent
    shapes.
    """
    inv_grid = 1.0 / max(grid, 1e-12)

    def q(v):
        return int(round(float(v) * inv_grid))

    def q_bulge(b):
        return int(round(float(b) * 1e6))

    def wcs_xy(entity, x, y, elev=0.0):
        try:
            p = entity.ocs().to_wcs((float(x), float(y), float(elev)))
            return (q(p[0]), q(p[1]))
        except Exception:
            return (q(x), q(y))

    seen_closed = set()
    to_delete = []
    # Track LINE/ARC edges per layer for 2-core duplicate-cycle peeling.
    edge_groups = defaultdict(list)  # (layer, edge_key) -> [(entity, u_node, v_node)]

    for entity in list(space):
        kind = entity.dxftype()
        layer = str(entity.dxf.get('layer', '0')).upper()
        if kind == 'CIRCLE':
            try:
                c = entity.ocs().to_wcs(entity.dxf.center)
                r = float(entity.dxf.radius)
                if not (math.isfinite(c[0]) and math.isfinite(c[1]) and math.isfinite(r) and r > 0):
                    continue
                key = ('CIRCLE', layer, q(c[0]), q(c[1]), q(r))
            except Exception:
                continue
            if key in seen_closed:
                to_delete.append(entity)
            else:
                seen_closed.add(key)
        elif kind == 'LWPOLYLINE':
            try:
                if float(entity.dxf.get('const_width', 0.0) or 0.0) != 0.0:
                    continue
                raw = list(entity.get_points('xyseb'))
                if len(raw) < 2:
                    continue
                if any(float(sw or 0.0) != 0.0 or float(ew or 0.0) != 0.0 for _, _, sw, ew, _ in raw):
                    continue
                elev = float(entity.dxf.get('elevation', 0.0) or 0.0)
                bsign = -1.0 if entity.ocs().uz.z < 0 else 1.0
                pts = [(*wcs_xy(entity, x, y, elev), q_bulge(b * bsign)) for x, y, _, _, b in raw]
                is_closed = bool(entity.closed)
            except Exception:
                continue
            if not is_closed and len(pts) >= 3 and pts[0][:2] == pts[-1][:2]:
                is_closed = True
                pts = pts[:-1]
            if not is_closed:
                continue
            loop = _canonical_loop(pts)
            if loop is None:
                continue
            key = ('POLY', layer, loop)
            if key in seen_closed:
                to_delete.append(entity)
            else:
                seen_closed.add(key)
        elif kind == 'POLYLINE':
            try:
                if not getattr(entity, 'is_2d_polyline', False):
                    continue
                if (float(entity.dxf.get('default_start_width', 0.0) or 0.0) != 0.0
                        or float(entity.dxf.get('default_end_width', 0.0) or 0.0) != 0.0):
                    continue
                verts = list(entity.vertices)
                if len(verts) < 2:
                    continue
                if any(float(v.dxf.get('start_width', 0.0) or 0.0) != 0.0
                       or float(v.dxf.get('end_width', 0.0) or 0.0) != 0.0 for v in verts):
                    continue
                bsign = -1.0 if entity.ocs().uz.z < 0 else 1.0
                pts = [(*wcs_xy(entity, v.dxf.location.x, v.dxf.location.y, v.dxf.location.z),
                        q_bulge(float(v.dxf.get('bulge', 0.0) or 0.0) * bsign)) for v in verts]
                is_closed = bool(getattr(entity, 'is_closed', False))
            except Exception:
                continue
            if not is_closed and len(pts) >= 3 and pts[0][:2] == pts[-1][:2]:
                is_closed = True
                pts = pts[:-1]
            if not is_closed:
                continue
            loop = _canonical_loop(pts)
            if loop is None:
                continue
            key = ('POLY', layer, loop)
            if key in seen_closed:
                to_delete.append(entity)
            else:
                seen_closed.add(key)
        elif kind == 'ELLIPSE':
            try:
                sp = float(entity.dxf.start_param)
                ep = float(entity.dxf.end_param)
                c = entity.dxf.center
                m = entity.dxf.major_axis
                ratio = float(entity.dxf.ratio)
                if not (math.isfinite(sp) and math.isfinite(ep) and math.isfinite(ratio) and ratio > 0
                        and math.isfinite(c[0]) and math.isfinite(c[1])
                        and math.isfinite(m[0]) and math.isfinite(m[1])):
                    continue
                if abs(ep - sp) < 2.0 * math.pi - 1e-5:
                    continue
                mx, my = q(m[0]), q(m[1])
                if (mx, my) < (0, 0):
                    mx, my = -mx, -my
                key = ('ELLIPSE', layer, q(c[0]), q(c[1]), mx, my, int(round(ratio * 1e6)))
            except Exception:
                continue
            if key in seen_closed:
                to_delete.append(entity)
            else:
                seen_closed.add(key)
        elif kind == 'SPLINE':
            try:
                ctrl = list(entity.control_points)
                if len(ctrl) < 3:
                    continue
                pts = [(q(p[0]), q(p[1])) for p in ctrl]
                periodic = bool(getattr(entity, 'closed', False))
                is_closed = periodic or pts[0] == pts[-1]
                if not is_closed:
                    continue
                deg = int(entity.dxf.get('degree', 3))
                raw_weights = [float(w) for w in getattr(entity, 'weights', ())]
                if raw_weights and len(raw_weights) == len(pts):
                    if not all(math.isfinite(w) for w in raw_weights):
                        continue
                    w_fwd = tuple(int(round(w * 1e6)) for w in raw_weights)
                    w_rev = tuple(reversed(w_fwd))
                else:
                    w_fwd = w_rev = ()
                raw_knots = [float(k) for k in getattr(entity, 'knots', ())]
                if raw_knots:
                    if not all(math.isfinite(k) for k in raw_knots):
                        continue
                    k0, k1 = raw_knots[0], raw_knots[-1]
                    kspan = k1 - k0
                    if abs(kspan) <= 1e-12:
                        continue
                    k_fwd = tuple(int(round(((k - k0) / kspan) * 1e6)) for k in raw_knots)
                    k_rev = tuple(int(round(((k1 - k) / kspan) * 1e6)) for k in reversed(raw_knots))
                else:
                    k_fwd = k_rev = ()
            except Exception:
                continue
            fwd_sig = (tuple(pts), w_fwd, k_fwd)
            rev_sig = (tuple(reversed(pts)), w_rev, k_rev)
            key = ('SPLINE', layer, deg, periodic, fwd_sig if fwd_sig <= rev_sig else rev_sig)
            if key in seen_closed:
                to_delete.append(entity)
            else:
                seen_closed.add(key)
        elif kind == 'LINE':
            try:
                s, e = entity.dxf.start, entity.dxf.end
                u = (q(s[0]), q(s[1]))
                v = (q(e[0]), q(e[1]))
            except Exception:
                continue
            if u == v:
                continue
            ekey = ('L', u, v) if u <= v else ('L', v, u)
            edge_groups[(layer, ekey)].append((entity, u, v))
        elif kind == 'ARC':
            try:
                ocs = entity.ocs()
                oc = entity.dxf.center
                c = ocs.to_wcs(oc)
                r = float(entity.dxf.radius)
                if not (math.isfinite(c[0]) and math.isfinite(c[1]) and math.isfinite(r) and r > 0):
                    continue
                # In ezdxf, ARC.start_point / end_point are already in WCS.
                sp = entity.start_point
                ep = entity.end_point
                # Compute mid-point in WCS so CW/CCW OCS mirrored arcs match cleanly.
                sa = float(entity.dxf.start_angle)
                ea = float(entity.dxf.end_angle)
                if not (math.isfinite(sa) and math.isfinite(ea)):
                    continue
                delta = (ea - sa) % 360.0
                is_full = abs(ea - sa) >= 360.0 - 1e-4 and (delta < 1e-4 or delta > 360.0 - 1e-4)
                sweep = 360.0 if is_full else delta
                mid_rad = math.radians(sa + sweep * 0.5)
                mp = ocs.to_wcs((oc[0] + r * math.cos(mid_rad), oc[1] + r * math.sin(mid_rad), oc[2]))
                u = (q(sp[0]), q(sp[1]))
                v = (q(ep[0]), q(ep[1]))
                m_pt = (q(mp[0]), q(mp[1]))
                cx, cy, qr = q(c[0]), q(c[1]), q(r)
            except Exception:
                continue
            if u == v:
                if m_pt == u:
                    # Degenerate near-zero-length arc; never confuse with a full circle.
                    continue
                # Degenerate full-circle arc.
                key = ('CIRCLE', layer, cx, cy, qr)
                if key in seen_closed:
                    to_delete.append(entity)
                else:
                    seen_closed.add(key)
                continue
            ekey = ('A', cx, cy, qr, m_pt, u if u <= v else v, v if u <= v else u)
            edge_groups[(layer, ekey)].append((entity, u, v))

    # Deduplicate LINE/ARC closed contours strictly on connected components of the
    # full per-layer graph where EVERY edge has multiplicity >= 2. Any component with
    # a multiplicity-1 edge (including valid tiled/adjacent meshes like 2x1 or 3x3
    # grids whose interior seams have multiplicity 2) is left untouched so holes are
    # never punched into solid copper.
    layer_edges = defaultdict(dict)
    for (layer, ekey), items in edge_groups.items():
        layer_edges[layer][ekey] = [items[0][1], items[0][2], [it[0] for it in items]]

    for layer, edges in layer_edges.items():
        full_adj = defaultdict(list)
        for ekey, (u, v, _) in edges.items():
            full_adj[u].append((v, ekey))
            full_adj[v].append((u, ekey))
        seen_nodes = set()
        for start_node in list(full_adj):
            if start_node in seen_nodes:
                continue
            comp_nodes = [start_node]
            seen_nodes.add(start_node)
            comp_ekeys = set()
            i_bfs = 0
            while i_bfs < len(comp_nodes):
                curr = comp_nodes[i_bfs]
                i_bfs += 1
                for nxt, ekey in full_adj[curr]:
                    comp_ekeys.add(ekey)
                    if nxt not in seen_nodes:
                        seen_nodes.add(nxt)
                        comp_nodes.append(nxt)
            if any(len(edges[ek][2]) < 2 for ek in comp_ekeys):
                continue
            mults = [len(edges[ek][2]) for ek in comp_ekeys]
            g = math.gcd(*mults)
            if g >= 2:
                # Exact g-fold duplicated contour or duplicated adjacent mesh:
                # divide every edge multiplicity by g to preserve interior seams.
                for ek in comp_ekeys:
                    ents = edges[ek][2]
                    keep = len(ents) // g
                    to_delete.extend(ents[keep:])
                continue
            # Mixed multiplicities (all >= 2, gcd == 1): peel redundant simple cycles.
            active = {ek: [edges[ek][0], edges[ek][1], list(edges[ek][2])] for ek in comp_ekeys}
            while active:
                changed = True
                while changed and active:
                    changed = False
                    deg = defaultdict(int)
                    for u, v, _ in active.values():
                        deg[u] += 1
                        deg[v] += 1
                    drop = [k for k, (u, v, _) in active.items() if deg[u] < 2 or deg[v] < 2]
                    if drop:
                        for k in drop:
                            del active[k]
                        changed = True
                if not active:
                    break
                adj = defaultdict(list)
                for k, (u, v, _) in active.items():
                    adj[u].append((v, k))
                    adj[v].append((u, k))
                start = next(iter(adj))
                visited = {start: 0}
                path_nodes = [start]
                path_edges = []
                cycle = None
                stack = [(start, None, iter(adj[start]))]
                while stack and cycle is None:
                    node, prev_edge, it = stack[-1]
                    try:
                        nxt, ekey = next(it)
                    except StopIteration:
                        stack.pop()
                        popped = path_nodes.pop()
                        visited.pop(popped, None)
                        if path_edges:
                            path_edges.pop()
                        continue
                    if ekey == prev_edge:
                        continue
                    if nxt in visited:
                        idx = visited[nxt]
                        cycle = path_edges[idx:] + [ekey]
                        break
                    visited[nxt] = len(path_nodes)
                    path_nodes.append(nxt)
                    path_edges.append(ekey)
                    stack.append((nxt, ekey, iter(adj[nxt])))
                if not cycle:
                    break
                for ekey in cycle:
                    _, _, ents = active[ekey]
                    to_delete.append(ents.pop())
                    if len(ents) < 2:
                        del active[ekey]

    for entity in to_delete:
        try:
            space.delete_entity(entity)
        except Exception:
            pass
    return len(to_delete)


def deduplicate_dxf(source, destination, *, unit=1.0, dbu=0.001, polyline_mode=3):
    """Deduplicate coincident closed contours on a copy when KLayout uses XOR merge modes.

    Returns ``(path_to_read, removed_count, recovered)``. Never modifies ``source``.
    When no duplicates are present and the file parses cleanly, returns ``(source, 0, False)``
    without writing a copy.
    """
    source = Path(source)
    if int(polyline_mode or 0) not in (0, 3, 4):
        return source, 0, False
    import ezdxf
    from ezdxf import recover
    from ezdxf.lldxf.const import DXFError
    recovered = False
    try:
        doc = ezdxf.readfile(source)
    except (DXFError, OSError, UnicodeError):
        try:
            doc, audit = recover.readfile(source)
            if audit.has_errors:
                return source, 0, False
            recovered = True
        except (DXFError, OSError, UnicodeError, ValueError):
            return source, 0, False
    scale = float(unit or 1.0)
    grid = float(dbu or 0.001) / max(scale, 1e-12)
    removed = _deduplicate_space(doc.modelspace(), grid)
    for block in doc.blocks:
        bname = block.name
        if bname.upper().startswith(('*MODEL_SPACE', '*PAPER_SPACE')):
            continue
        removed += _deduplicate_space(block, grid)
    if removed <= 0 and not recovered:
        return source, 0, False
    destination = Path(destination)
    doc.saveas(destination)
    return destination, removed, recovered


def options_dialog(window,path):
    from .qt_compat import QtWidgets as W, run_dialog, ACCEPTED
    from ezdxf.lldxf.validator import dxf_info
    from ezdxf.lldxf.const import DXFError
    try:
        with open(path,encoding='latin1',errors='replace') as stream:
            scale=UNITS.get(dxf_info(stream).insert_units,1.)
    except (OSError,ValueError,AttributeError,DXFError):
        scale=1.
    dialog=W.QDialog(window);dialog.setWindowTitle('DXF 导入参数 · KLayout')
    form=W.QFormLayout(dialog)
    fields={}
    def number(key,label,lo,hi,value,digits):
        field=W.QSpinBox() if digits==0 else W.QDoubleSpinBox()
        if digits:field.setDecimals(digits)
        field.setRange(lo,hi);field.setValue(value);fields[key]=field.value;form.addRow(label,field)
    def flag(key,label,value):
        field=W.QCheckBox(label);field.setChecked(value);fields[key]=field.isChecked;form.addRow(field)
    number('unit','每 DXF 单位对应 / μm',.000000001,1e12,scale,9)
    number('dbu','数据库网格 / μm',.000000001,1000,.001,9)
    mode=W.QComboBox();mode.addItems(['自动','保留线','零宽闭合多段线转面','合并零宽线为面','合并并闭合开口轮廓'])
    fields['polyline_mode']=mode.currentIndex;form.addRow('多段线处理',mode)
    number('circle_points','整圆插值点数',4,16384,100,0)
    number('circle_accuracy','圆弧近似精度 / μm',0.,1e6,0.,6)
    number('contour_accuracy','轮廓闭合容差 / μm',0.,1e6,0.,6)
    flag('keep_layer_names','保留 DXF 图层名称',True)
    flag('keep_other_cells','保留未被顶层引用的 Cell',False)
    flag('render_texts_as_polygons','文字转换为多边形',False)
    number('text_scaling','文字比例 / %',.01,10000,100,2)
    buttons=W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Ok|W.QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept);buttons.rejected.connect(dialog.reject);form.addRow(buttons)
    if run_dialog(dialog)!=ACCEPTED:return None
    return {k:read() for k,read in fields.items()}


def open_dxf(window,path):
    if window.native_tools.available is False:
        window.error('DXF 导入需要 KLayout。请在“设置 → 通用”配置安装位置。');return
    options=options_dialog(window,path)
    if options is None:return
    source=Path(path).resolve()
    def convert(progress):
        from .native_backend import backend
        from .resources import cancel_check
        folder=Path(mkdtemp(prefix='dsa-dxf-'))
        output=folder/(source.stem+'.oas')
        try:
            progress(5,'检查 DXF 重复闭合轮廓')
            dedup_target=folder/'deduped.dxf'
            input_path,deduped_count,recovered=deduplicate_dxf(
                source,dedup_target,
                unit=options.get('unit',1.),
                dbu=options.get('dbu',.001),
                polyline_mode=options.get('polyline_mode',0),
            )
            progress(15,'KLayout 正在将 DXF 转换为 OAS')
            backend_options=dict(options,_deduped=True)
            request=dict(op='dxf_to_oas',path=str(input_path),output=str(output),options=backend_options)
            try:
                names=backend().execute(request)
            except RuntimeError as original:
                if recovered:raise original
                # A native parse error may be repairable as DXF structure.
                # Retry from a temporary copy and never rewrite the user's drawing.
                from ezdxf import recover
                from ezdxf.lldxf.const import DXFError
                try:
                    drawing,audit=recover.readfile(source)
                    if audit.has_errors:raise original
                    if int(options.get('polyline_mode',0)) in (0,3,4):
                        scale=float(options.get('unit',1.) or 1.)
                        grid=float(options.get('dbu',.001) or .001)/max(scale,1e-12)
                        deduped_count=_deduplicate_space(drawing.modelspace(),grid)
                        for blk in drawing.blocks:
                            if not blk.name.upper().startswith(('*MODEL_SPACE','*PAPER_SPACE')):
                                deduped_count+=_deduplicate_space(blk,grid)
                    repaired=folder/'recovered.dxf'
                    drawing.saveas(repaired)
                    names=backend().execute(dict(request,path=str(repaired)))
                    recovered=True
                except (DXFError,OSError,ValueError):
                    raise original from None
            cancel_check()
            return output,names,recovered,deduped_count
        except BaseException:
            shutil.rmtree(folder,ignore_errors=True);raise
    def opened(result):
        output,names,recovered,deduped_count=result
        if window._closing:
            shutil.rmtree(output.parent,ignore_errors=True);return
        if window.worker is not None:
            from .qt_compat import QtCore
            QtCore.QTimer.singleShot(20,lambda:opened(result));return
        window._drawing_temp_dirs.append(output.parent)
        if recovered:window.log_bus.emit('已从临时修复副本读取 DXF。','WARNING')
        if deduped_count:window.log_bus.emit(f'DXF 导入前已自动去除 {deduped_count} 个完全重合的重复闭合轮廓，避免合并丢孔。','INFO')
        from .layer_roles import ROLES
        from .recognition import TAGS
        outline={'PKG_REF':'封装边框','RKG_REF':'封装边框','DIE_REF':'芯片边框'}
        roles={k:(name if name in ROLES else outline.get(name.upper(),TAGS.get(name.upper(),'不参与'))) for k,name in names.items() if name}
        metadata=dict(dxf_source=str(source),dxf_layer_names=names,drawing_import_options=options)
        window.load_gds(output,source_metadata=metadata,layer_role_hints={k:v for k,v in roles.items() if v!='不参与'})
    # A worker delivers success before releasing the main worker slot.
    from .qt_compat import QtCore
    window.start_worker(convert,lambda result:QtCore.QTimer.singleShot(0,lambda:opened(result)),operation='DXF 转换')
