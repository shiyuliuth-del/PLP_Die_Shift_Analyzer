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


def inspect_dxf_scale_mismatch(doc, header_scale, *, entity_limit=20000):
    """Detect DXFs whose header declares mm/cm/in while coordinates are already in μm.

    Many IC/PLP CAD tools export micrometer coordinates in an AutoCAD metric (mm)
    template (``$INSUNITS=4``). Multiplying by 1000 turns a 2.5 mm package into a
    2.5 m board and causes automatic active/static zone partitioning to classify
    every trace as stationary.

    Returns ``(suggested_scale, note, stats)`` where ``stats`` also tracks zero-width
    closed contours vs nonzero-width polylines for ``polyline_mode`` suggestion.
    """
    header_scale = float(header_scale or 1.0)
    min_x = min_y = math.inf
    max_x = max_y = -math.inf
    min_circle_diam = math.inf
    zero_width_closed = 0
    nonzero_width = 0
    line_arc_count = 0

    def add_pt(x, y):
        nonlocal min_x, min_y, max_x, max_y
        if math.isfinite(x) and math.isfinite(y):
            if x < min_x: min_x = x
            if x > max_x: max_x = x
            if y < min_y: min_y = y
            if y > max_y: max_y = y

    visited = 0
    def _visit(entity, depth=0):
        nonlocal min_circle_diam, zero_width_closed, nonzero_width, line_arc_count, visited
        if visited >= entity_limit:
            return
        visited += 1
        kind = entity.dxftype()
        if kind == 'CIRCLE':
            try:
                c = entity.ocs().to_wcs(entity.dxf.center)
                r = float(entity.dxf.radius)
                if math.isfinite(r) and r > 0:
                    add_pt(c[0] - r, c[1] - r)
                    add_pt(c[0] + r, c[1] + r)
                    d = 2.0 * r
                    if d < min_circle_diam:
                        min_circle_diam = d
            except Exception:
                pass
        elif kind == 'LWPOLYLINE':
            try:
                cw = float(entity.dxf.get('const_width', 0.0) or 0.0)
                raw = list(entity.get_points('xyseb'))
                if not raw:
                    return
                has_w = cw != 0.0 or any(float(sw or 0.0) != 0.0 or float(ew or 0.0) != 0.0 for _, _, sw, ew, _ in raw)
                closed = bool(entity.closed) or (
                    len(raw) >= 3 and abs(raw[0][0] - raw[-1][0]) < 1e-6 and abs(raw[0][1] - raw[-1][1]) < 1e-6
                )
                if has_w:
                    nonzero_width += 1
                elif closed:
                    zero_width_closed += 1
                elev = float(entity.dxf.get('elevation', 0.0) or 0.0)
                ocs = entity.ocs()
                for x, y, _, _, _ in raw:
                    p = ocs.to_wcs((float(x), float(y), elev))
                    add_pt(p[0], p[1])
            except Exception:
                pass
        elif kind == 'POLYLINE':
            try:
                if getattr(entity, 'is_2d_polyline', False):
                    has_w = (float(entity.dxf.get('default_start_width', 0.0) or 0.0) != 0.0
                             or float(entity.dxf.get('default_end_width', 0.0) or 0.0) != 0.0)
                    verts = list(entity.vertices)
                    if verts:
                        if not has_w:
                            has_w = any(
                                float(v.dxf.get('start_width', 0.0) or 0.0) != 0.0
                                or float(v.dxf.get('end_width', 0.0) or 0.0) != 0.0
                                for v in verts
                            )
                        closed = bool(entity.is_closed)
                        if not closed and len(verts) >= 3:
                            p0, p1 = verts[0].dxf.location, verts[-1].dxf.location
                            closed = abs(p0.x - p1.x) < 1e-6 and abs(p0.y - p1.y) < 1e-6
                        if has_w:
                            nonzero_width += 1
                        elif closed:
                            zero_width_closed += 1
                        ocs = entity.ocs()
                        for v in verts:
                            loc = v.dxf.location
                            p = ocs.to_wcs((float(loc.x), float(loc.y), float(loc.z)))
                            add_pt(p[0], p[1])
            except Exception:
                pass
        elif kind == 'LINE':
            try:
                s, e = entity.dxf.start, entity.dxf.end
                add_pt(float(s.x), float(s.y))
                add_pt(float(e.x), float(e.y))
                line_arc_count += 1
            except Exception:
                pass
        elif kind == 'ARC':
            try:
                c = entity.ocs().to_wcs(entity.dxf.center)
                r = float(entity.dxf.radius)
                if math.isfinite(r) and r > 0:
                    add_pt(c[0] - r, c[1] - r)
                    add_pt(c[0] + r, c[1] + r)
                line_arc_count += 1
            except Exception:
                pass
        elif kind == 'INSERT':
            expanded = False
            if depth < 4:
                try:
                    for sub in entity.virtual_entities():
                        expanded = True
                        _visit(sub, depth + 1)
                        if visited >= entity_limit:
                            break
                except Exception:
                    pass
            if not expanded:
                try:
                    ins = entity.dxf.insert
                    add_pt(float(ins.x), float(ins.y))
                except Exception:
                    pass

    try:
        for entity in doc.modelspace():
            _visit(entity)
            if visited >= entity_limit:
                break
    except Exception:
        pass

    if not math.isfinite(min_x) or (max_x <= min_x and max_y <= min_y):
        try:
            extmin = doc.header.get('$EXTMIN')
            extmax = doc.header.get('$EXTMAX')
            if extmin is not None and extmax is not None:
                if extmax[0] > extmin[0] and extmax[1] > extmin[1]:
                    add_pt(float(extmin[0]), float(extmin[1]))
                    add_pt(float(extmax[0]), float(extmax[1]))
        except Exception:
            pass

    span_x = max(0.0, max_x - min_x) if math.isfinite(min_x) else 0.0
    span_y = max(0.0, max_y - min_y) if math.isfinite(min_y) else 0.0
    raw_span = max(span_x, span_y)
    stats = dict(
        span_x=span_x,
        span_y=span_y,
        raw_span=raw_span,
        min_circle_diam=min_circle_diam if math.isfinite(min_circle_diam) else None,
        zero_width_closed=zero_width_closed,
        nonzero_width=nonzero_width,
        line_arc_count=line_arc_count,
    )

    suggested_scale = header_scale
    note = ''
    if header_scale > 1.0 and raw_span > 0.0:
        scaled_span = raw_span * header_scale
        # Even the largest 600mm x 600mm PLP panel is 600,000 um (< 1,000,000 um = 1 m).
        # If scaling by header_scale produces a >1 m drawing while raw coordinates are
        # squarely in micrometer package scale (and any circles match um-scale vias/pads),
        # the drawing was authored directly in um inside a metric/imperial CAD template.
        circles_ok = (
            stats['min_circle_diam'] is None
            or (1.0 <= stats['min_circle_diam'] <= 2000.0 and stats['min_circle_diam'] * header_scale >= 2000.0)
        )
        if scaled_span > 1_000_000.0 and 100.0 <= raw_span <= 1_000_000.0 and circles_ok:
            suggested_scale = 1.0
            note = (
                f'检测到 DXF 头部单位按 {header_scale:g} μm/单位换算后尺寸约 '
                f'{scaled_span / 1e6:.2f} m（原始跨度约 {span_x:.0f}×{span_y:.0f}），'
                f'已自动建议 1 DXF 单位 = 1 μm（可按实际图纸修改）。'
            )
    return suggested_scale, note, stats


def _header_extents_fallback(path, header_scale):
    """Fast streaming scan of $EXTMIN/$EXTMAX in ASCII DXF header for huge files."""
    if header_scale <= 1.0:
        return header_scale, ''
    ext = {}
    cur = None
    try:
        with open(path, encoding='latin1', errors='replace') as stream:
            for _ in range(40000):
                code = stream.readline()
                if not code:
                    break
                val = stream.readline()
                if not val:
                    break
                c = code.strip()
                v = val.strip()
                if c == '0' and v == 'ENDSEC':
                    break
                if c == '9':
                    cur = v if v in ('$EXTMIN', '$EXTMAX') else None
                elif cur is not None and c in ('10', '20'):
                    ext.setdefault(cur, {})[c] = float(v)
    except (OSError, ValueError):
        return header_scale, ''
    lo = ext.get('$EXTMIN'); hi = ext.get('$EXTMAX')
    if lo and hi and '10' in lo and '20' in lo and '10' in hi and '20' in hi:
        sx = hi['10'] - lo['10']; sy = hi['20'] - lo['20']
        raw_span = max(sx, sy)
        if sx > 0 and sy > 0 and raw_span * header_scale > 1_000_000.0 and 100.0 <= raw_span <= 1_000_000.0:
            note = (
                f'检测到 DXF 头部单位按 {header_scale:g} μm/单位换算后尺寸约 '
                f'{raw_span * header_scale / 1e6:.2f} m（原始跨度约 {sx:.0f}×{sy:.0f}），'
                f'已自动建议 1 DXF 单位 = 1 μm（可按实际图纸修改）。'
            )
            return 1.0, note
    return header_scale, ''


def suggest_dxf_import_defaults(path):
    """Infer sensible unit scale and polyline_mode defaults for a DXF file."""
    from ezdxf.lldxf.validator import dxf_info
    from ezdxf.lldxf.const import DXFError
    header_scale = 1.0
    header_parsed = False
    try:
        with open(path, encoding='latin1', errors='replace') as stream:
            header_scale = UNITS.get(dxf_info(stream).insert_units, 1.0)
            header_parsed = True
    except (OSError, ValueError, AttributeError, DXFError):
        header_scale = 1.0
    defaults = dict(unit=header_scale, polyline_mode=0, unit_note='')
    try:
        if Path(path).stat().st_size > 20 * 1024 * 1024:
            u, note = _header_extents_fallback(path, header_scale)
            defaults['unit'] = u; defaults['unit_note'] = note
            return defaults
    except OSError:
        pass
    try:
        import ezdxf
        from ezdxf import recover
        try:
            doc = ezdxf.readfile(path)
        except (DXFError, OSError, UnicodeError):
            doc, audit = recover.readfile(path)
            if audit.has_errors:
                return defaults
        if not header_parsed or header_scale == 1.0:
            header_scale = UNITS.get(int(doc.header.get('$INSUNITS', 0) or 0), header_scale)
            defaults['unit'] = header_scale
        suggested_scale, note, stats = inspect_dxf_scale_mismatch(doc, header_scale)
        defaults['unit'] = suggested_scale
        defaults['unit_note'] = note
        if stats['zero_width_closed'] > 0 and stats['nonzero_width'] == 0:
            defaults['polyline_mode'] = 3
    except Exception:
        pass
    return defaults


def options_dialog(window,path):
    from .qt_compat import QtWidgets as W, run_dialog, ACCEPTED
    defaults=suggest_dxf_import_defaults(path)
    scale=defaults['unit']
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
    if defaults['unit_note']:
        hint=W.QLabel(defaults['unit_note'])
        hint.setWordWrap(True)
        hint.setStyleSheet('color:#8a5614;font-size:11px;')
        form.addRow('',hint)
    number('dbu','数据库网格 / μm',.000000001,1000,.001,9)
    mode=W.QComboBox();mode.addItems(['自动','保留线','零宽闭合多段线转面','合并零宽线为面','合并并闭合开口轮廓'])
    mode.setCurrentIndex(int(defaults['polyline_mode']))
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
        from .region_contract import DIE_LAYER_RE
        outline={'PKG_REF':'封装边框','RKG_REF':'封装边框','DIE_REF':'芯片边框'}
        def _role_for(name):
            if name in ROLES:return name
            upper=name.upper()
            if upper in outline:return outline[upper]
            if DIE_LAYER_RE.fullmatch(upper):return '芯片边框'
            return TAGS.get(upper,'不参与')
        roles={k:_role_for(name) for k,name in names.items() if name}
        metadata=dict(dxf_source=str(source),dxf_layer_names=names,drawing_import_options=options)
        window.load_gds(output,source_metadata=metadata,layer_role_hints={k:v for k,v in roles.items() if v!='不参与'})
    # A worker delivers success before releasing the main worker slot.
    from .qt_compat import QtCore
    window.start_worker(convert,lambda result:QtCore.QTimer.singleShot(0,lambda:opened(result)),operation='DXF 转换')
