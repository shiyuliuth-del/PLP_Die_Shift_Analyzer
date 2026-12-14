"""Preserve saved figure edits whose original geometry can still be verified."""
from hashlib import sha256
import re

from .gds_shapes import node_fingerprint, shape_nodes
from .resources import cancel_check

HASH_VERSION = 2

# Coordinate-based boxes/regions are stored and redetected against the current
# drawing. These other rows attach to an indexed figure or a specific route.
FIGURE_FIELDS = (
    'reconstruction_trace_widths','drc_waived_refs', 'drc_retained_refs',
    'reconstruction_box_starts', 'reconstruction_box_excluded',
    'reconstruction_fixed_via_follows', 'reconstruction_between_overrides',
    'reconstruction_endpoint_overrides', 'reconstruction_ignored',
    'reconstruction_following', 'reconstruction_forced', 'reconstruction_added',
)
CUT_FIELDS = ('reconstruction_cuts', 'reconstruction_extra_cuts',
              'reconstruction_second_cuts', 'reconstruction_dropped_cuts')
ROUTE_FIELDS = ('reconstruction_angles', 'reconstruction_deleted',
                'reconstruction_intervals', 'reconstruction_via_crossing_overrides', 'reconstruction_hinge_edge_overrides')
IGNORE_FIELDS = ('ignored_width_lines', 'ignored_reconstruction')


def validate_hashes(project):
    version = project.get('figure_hash_version', 1)
    rows = project.get('figure_hashes', [])
    if type(version) is not int or version not in (1, HASH_VERSION) or not isinstance(rows, list):
        raise ValueError('工程图形指纹格式无效')
    seen = set()
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 3 or not _is_ref(row[:2]):
            raise ValueError('工程图形指纹引用无效')
        ref = tuple(row[:2])
        if ref in seen or not isinstance(row[2], str) or re.fullmatch(r'[0-9a-f]{64}', row[2]) is None:
            raise ValueError('工程图形指纹无效或重复')
        seen.add(ref)


def _is_ref(row):
    return (isinstance(row, (list, tuple)) and len(row) == 2
            and isinstance(row[0], str) and type(row[1]) is int and row[1] >= 0)


def _setting_refs(name, row):
    ref = tuple(row[:2])
    if name in CUT_FIELDS or name in ROUTE_FIELDS:
        vias = row[2 if name in CUT_FIELDS else 3]
        # Old cuts can contain bare via indices without enough information
        # to validate the original layer on a different source drawing.
        if (not vias and name in CUT_FIELDS) or not all(_is_ref(via) for via in vias):
            return None
        return (ref, *(tuple(via) for via in vias))
    return (ref,)


def _source(data):
    base = getattr(data, '_area_base', data)
    return getattr(base, '_source_snapshot', base)


def _fingerprints(data, refs, version):
    base = _source(data)
    result = {}
    for count, (key, index) in enumerate(refs):
        if count % 256 == 0:
            cancel_check()
        if not 0 <= index < len(base.layers.get(key, ())):
            continue
        kind, nodes, meta = shape_nodes(base, key, index)
        digest = node_fingerprint(kind, nodes)
        if meta is not None and meta.get('kind') != 'polygon':
            # A PATH can change width/caps without changing its centreline.
            if version != HASH_VERSION:
                continue
            contour = node_fingerprint(kind, base.layers[key][index])
            digest = sha256((digest + contour).encode('ascii')).hexdigest()
        result[key, index] = digest
    return result


def figure_hashes(data, project):
    settings = project.get('settings', {})
    refs = {ref for name in (*FIGURE_FIELDS, *CUT_FIELDS, *ROUTE_FIELDS)
            for row in settings.get(name, ()) for ref in (_setting_refs(name, row) or ())}
    refs.update((entry['layer'], entry['index']) for entry in project.get('node_edits', ()))
    refs.update(tuple(row[:2]) for row in project.get('deleted_shapes', ()))
    for name in IGNORE_FIELDS:
        refs.update(map(tuple, (project.get(name) or {}).get('refs', ())))
    return [[*ref, digest] for ref, digest in sorted(_fingerprints(data, refs, HASH_VERSION).items())]


def reconcile(data, project):
    """Return a project for the new drawing, or the old project if unverified."""
    if (project.get('geometry_indexing') != 'merged-v39'
            or project.get('top_cell') != data.top_name or 'figure_hashes' not in project):
        return project, None
    version = project.get('figure_hash_version', 1)
    stored = {(layer, index): digest for layer, index, digest in project['figure_hashes']}
    if not stored and version != HASH_VERSION:
        return project, None
    active = _fingerprints(data, stored, version)
    unchanged = {ref for ref, digest in stored.items() if active.get(ref) == digest}
    settings = dict(project.get('settings', {}))
    rows_dropped = 0
    for name in (*FIGURE_FIELDS, *CUT_FIELDS, *ROUTE_FIELDS):
        rows = settings.get(name, ())
        kept = []
        for row in rows:
            refs = _setting_refs(name, row)
            if refs and unchanged.issuperset(refs):
                kept.append(row)
        if len(kept) != len(rows):
            rows_dropped += len(rows) - len(kept)
            settings[name] = kept

    original_edits = project.get('node_edits', ())
    edits = [row for row in original_edits if (row['layer'], row['index']) in unchanged]
    original_deletions = project.get('deleted_shapes', ())
    deletions = [row for row in original_deletions if tuple(row[:2]) in unchanged]

    updated = dict(project, settings=settings, node_edits=edits, deleted_shapes=deletions,
                   legacy_node_edits=[], sha256=data.sha256, ignored_drc={}, dxf_outlines=[])
    # Old results and individual DRC witnesses were verified on a different
    # geometry revision. Per-figure DRC preferences above remain applicable.
    updated.pop('saved_results', None)
    for name in IGNORE_FIELDS:
        block = project.get(name)
        if block is not None:
            refs = block['refs'] if (block['sha256'], block['top_cell']) == (project['sha256'], data.top_name) else ()
            updated[name] = dict(sha256=data.sha256, top_cell=data.top_name,
                                 refs=[ref for ref in refs if tuple(ref) in unchanged])
    updated['figure_hash_version'] = HASH_VERSION
    updated['figure_hashes'] = figure_hashes(data, updated)
    report = dict(figures_kept=len(unchanged), figures_changed=len(stored) - len(unchanged),
                  rows_dropped=rows_dropped, node_edits_dropped=len(original_edits) - len(edits),
                  deletions_dropped=len(original_deletions) - len(deletions),
                  legacy_edits_dropped=len(project.get('legacy_node_edits', ())))
    return updated, report
