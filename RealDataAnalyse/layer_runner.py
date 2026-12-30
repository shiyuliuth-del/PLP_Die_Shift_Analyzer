"""LayerCompensation-only coordinator: one panel, native per-layer cells."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import closing
from pathlib import Path
import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import uuid

from .storage import GlobalRunQueue, Ledger, Lease, archive_file, atomic_replace, dumps, file_matches, file_stamp, is_global_queue_disabled, sha256
from .instances import connect
from .layer_def_common import (
    extract_required_via_route_layers,
    inject_missing_via_route_into_g_common,
    resolve_layer_definition,
    summarize_layer_definition,
)
from .mark_info import (
    DEFAULT_MARK_ARC_POINTS,
    has_drawable_marks,
    inject_g_mark_into_oas,
    normalize_mark_arc_points,
    normalize_mark_list,
)
from .ws_policy import (
    build_original_cell_in_library,
    evaluate_package_ws,
    is_spec1_strategy,
    is_ws_gate_enabled,
    normalize_ws_gate,
    receipt_has_required_ws,
    ws_gate_needs_per_package_ws,
    ws_gate_search_limits,
)


def compensation_excel_path(output_path):
    """Return the companion Scheme 2 compensation Excel path placed in Output/ next to the final OAS."""
    out = Path(output_path)
    return out.with_name(f'{out.stem}_compensation.xlsx')


def _csv_cell_value(text):
    if text is None:
        return None
    s = str(text)
    if s == '':
        return None
    stripped = s.strip()
    low = stripped.casefold()
    if low == 'true':
        return True
    if low == 'false':
        return False
    # Preserve leading-zero text IDs (e.g. "000123") as strings instead of stripping zeros via int().
    digits = stripped[1:] if stripped.startswith(('-', '+')) else stripped
    if digits.isdigit():
        if len(digits) > 1 and digits.startswith('0'):
            return s
        return int(stripped)
    try:
        val = float(stripped)
        import math
        if math.isfinite(val):
            return val
    except ValueError:
        pass
    return s


def publish_compensation_xlsx(output_path, source_xlsx, source_csv, stop, *, cache=None, owner='', log=None):
    """Publish ``Output/<stem>_compensation.xlsx`` from backend xlsx or legacy csv with lock fallback."""
    import csv
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell

    target = compensation_excel_path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and cache is not None and owner:
        history_dir = Path(cache) / 'History' / owner
        history_dir.mkdir(parents=True, exist_ok=True)
        try:
            archive_file(target, history_dir / target.name, stop)
        except OSError:
            pass
    tmp_path = target.parent / f'.comp-{uuid.uuid4().hex}.xlsx'
    final_target = target
    try:
        if source_xlsx and Path(source_xlsx).is_file():
            shutil.copy2(source_xlsx, tmp_path)
        elif source_csv and Path(source_csv).is_file():
            book = Workbook(write_only=True)
            sheet = book.create_sheet(title='compensation')
            try:
                with Path(source_csv).open('r', encoding='utf-8-sig', newline='') as stream:
                    for row_idx, raw in enumerate(csv.reader(stream)):
                        if row_idx == 0:
                            cells = []
                            for val in raw:
                                c = WriteOnlyCell(sheet, value=str(val))
                                c.data_type = 's'
                                cells.append(c)
                            sheet.append(cells)
                        else:
                            row_cells = []
                            for val in raw:
                                parsed = _csv_cell_value(val)
                                if isinstance(parsed, str) and parsed.startswith('='):
                                    c = WriteOnlyCell(sheet, value=parsed)
                                    c.data_type = 's'
                                    row_cells.append(c)
                                else:
                                    row_cells.append(parsed)
                            sheet.append(row_cells)
                book.save(tmp_path)
            finally:
                book.close()
        else:
            return None
        if final_target.is_symlink() or (final_target.exists() and not final_target.is_file()):
            fallback = target.with_name(f'{Path(output_path).stem}_compensation_{time.strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:6]}.xlsx')
            if log:
                log(f'目标补偿 Excel 路径被异常占用，已改存为：{fallback.name}', 'WARNING')
            final_target = fallback
        try:
            atomic_replace(tmp_path, final_target, None, replace_fn=os.replace, attempts=6)
        except OSError as exc:
            fallback = target.with_name(f'{Path(output_path).stem}_compensation_{time.strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:6]}.xlsx')
            atomic_replace(tmp_path, fallback, None, replace_fn=os.replace, attempts=4)
            if log:
                log(f'{target.name} 正被占用，方案二补偿表已改存为 {fallback.name}（{exc}）', 'WARNING')
            final_target = fallback
        return final_target
    finally:
        tmp_path.unlink(missing_ok=True)


def publish_panel(stage, output, source_report, stop):
    """Publish the stable report and restore its predecessor on OAS failure."""
    folder = output.parent / (output.stem + '_reports')
    folder.mkdir(exist_ok=True)
    report = folder / 'compensation.csv'
    from die_shift_studio.worker_health import SafeTemporaryDirectory
    with SafeTemporaryDirectory(prefix='.compensation-', dir=folder) as work:
        pending, backup = Path(work)/'new.csv', Path(work)/'old.csv'
        shutil.copy2(source_report, pending)
        if report.exists():
            shutil.copy2(report, backup)
        if stop.is_set():
            raise InterruptedError('分层补偿已取消，原图纸和报告均未替换。')
        atomic_replace(pending, report, stop, replace_fn=os.replace)
        try:
            atomic_replace(stage, output, stop, replace_fn=os.replace)
        except InterruptedError:
            if backup.exists():
                try:
                    atomic_replace(backup, report, None, replace_fn=os.replace)
                except OSError:
                    pass
            else:
                try:
                    report.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        except OSError as exc:
            if backup.exists():
                try:
                    atomic_replace(backup, report, None, replace_fn=os.replace)
                except OSError:
                    pass
            else:
                try:
                    report.unlink(missing_ok=True)
                except OSError:
                    pass
            raise OSError(f'分层补偿图纸保存失败，旧图纸和报告已保留。请检查写入权限及文件占用。{exc}') from exc
    return report


def publish_panel_report_only(output, source_report, stop):
    """Publish only the compensation CSV report (without writing or touching any OAS file)."""
    folder = output.parent / (output.stem + '_reports')
    folder.mkdir(parents=True, exist_ok=True)
    report = folder / 'compensation.csv'
    from die_shift_studio.worker_health import SafeTemporaryDirectory
    with SafeTemporaryDirectory(prefix='.compensation-', dir=folder) as work:
        pending = Path(work) / 'new.csv'
        shutil.copy2(source_report, pending)
        if stop.is_set():
            raise InterruptedError('分层补偿已取消，原报告未替换。')
        atomic_replace(pending, report, stop, replace_fn=os.replace)
    return report


class LayerRunner:
    def __init__(self, database, endpoint, project, output, workers=0, memory_mb=0, retries=3, timeout=0,
                 stop=None, progress=lambda _: None, transport=None, trace=None, template=None,
                 expected_template_sha256=None, on_launch=None, app_dir=None, bypass_limits=(0,0,0), skip_drc_limits=(0,0,0),
                 pose_bin_limits=(0,0,0),
                 templates=None, omit_error_packages=False, create_cells=True, result_options=None, ws_gate=None,
                 theory_coords=None, track_running_state=False, layer_definition=None, save_final_map=True,
                 marks=None, mark_arc_points=None, no_layout_output=None, no_global_queue=None, **unused):
        from .pose_bin import is_pose_bin_active, normalize_pose_bin_limits
        from .runner import nominal_limits
        bypass_limits = nominal_limits(bypass_limits)
        skip_drc_limits = nominal_limits(skip_drc_limits)
        self.bypass = bypass_limits if all(bypass_limits) else None
        self.skip = skip_drc_limits if all(skip_drc_limits) else None
        pb_norm = normalize_pose_bin_limits(pose_bin_limits)
        self.pose_bin_limits = pb_norm if is_pose_bin_active(pb_norm) else None
        if type(omit_error_packages) is not bool:
            raise ValueError('不输出失效封装须为布尔值')
        if type(create_cells) is not bool:
            raise ValueError('结果自动建Cell须为布尔值')
        self.omit_error_packages = omit_error_packages
        self.create_cells = create_cells
        self.ws_gate = normalize_ws_gate(ws_gate)
        self._ws_spec1 = is_spec1_strategy(self.ws_gate)
        self._ws_gate_limits = ws_gate_search_limits(self.ws_gate)
        self._pure_rigid_rdl_layers = False
        self._source_rdl_layers = ()
        opts = result_options if isinstance(result_options, dict) else {}
        self.result_options = dict(opts) if opts else None
        self.compact = bool(opts.get('compact', False))
        raw_level = opts.get('level', 6)
        try:
            lvl = int(raw_level)
        except (TypeError, ValueError):
            lvl = 6
        self.compact_level = max(1, min(9, lvl)) if self.compact else 0
        self.database = Path(database).resolve()
        self.project = str(Path(project).resolve())
        raw_output = Path(output)
        if raw_output.is_symlink():
            raise ValueError('分层 Cell 输出路径不能为符号链接')
        self.output = raw_output.resolve()
        self.endpoint = str(Path(endpoint).resolve())
        if self.output.suffix.lower() != '.oas':
            raise ValueError('分层 Cell 输出须为 .oas 文件')
        if self.output in (Path(self.project), self.database):
            raise ValueError('分层 Cell 输出不能覆盖工程或任务数据库文件')
        if self.output.exists() and not self.output.is_file():
            raise ValueError('目标输出路径已被同名文件夹占用')
        if (isinstance(workers, bool) or not isinstance(workers, int) or not 0 <= workers <= 64
                or isinstance(memory_mb, bool) or not isinstance(memory_mb, int)
                or (memory_mb != 0 and not 128 <= memory_mb <= 1048576)
                or isinstance(retries, bool) or not 0 <= retries <= 10 or timeout < 0):
            raise ValueError('并发、内存、重试或超时设置超出范围')
        from die_shift_studio.resources import effective_resource_quota
        quota_w, quota_mb = effective_resource_quota(workers=workers, memory_mb=memory_mb)
        eff_workers = min(64, quota_w) if quota_w else workers
        eff_memory_mb = max(128, min(1048576, quota_mb)) if quota_mb else memory_mb
        self.workers, self.memory_mb, self.retries, self.timeout = eff_workers, eff_memory_mb, retries, timeout
        self._no_global_queue_explicit = no_global_queue
        self.stop = stop if stop is not None else threading.Event()
        self.progress = progress
        self.transport = transport
        self.trace = trace
        self.app_dir = app_dir
        self.on_launch = on_launch
        self.theory_coords = theory_coords
        self.save_final_map = bool(save_final_map)
        self._no_layout_output_explicit = no_layout_output
        self.no_layout_output = bool(no_layout_output)
        self._marks_explicit = marks is not None
        self._marks = normalize_mark_list(marks) if marks is not None else []
        self._mark_arc_points_explicit = mark_arc_points is not None
        self._mark_arc_points = normalize_mark_arc_points(
            mark_arc_points if mark_arc_points is not None else DEFAULT_MARK_ARC_POINTS
        )
        self._theory_meta = None
        self._unmeasured_original_sites = []
        self.layer_definition = layer_definition
        from die_shift_studio.jobs import REALDATA_DIRECTORY
        proj_parent = Path(self.project).parent
        out_root = (
            self.output.parent.parent
            if (self.output.parent.name.lower() == 'output' and self.output.is_relative_to(proj_parent))
            else proj_parent
        )
        if out_root.name == REALDATA_DIRECTORY:
            out_root = out_root.parent
        self._project_root = out_root if out_root.is_dir() else proj_parent
        self._layer_definition, self._layer_def_source = resolve_layer_definition(
            self.project,
            explicit_layer_def=layer_definition,
            project_root=self._project_root,
        )
        self._required_via_route_layers = extract_required_via_route_layers(self._layer_definition)
        self.templates = []
        self.template = None
        self.template_sha = expected_template_sha256 if isinstance(expected_template_sha256, str) else None
        self.expected_template_digests = (
            {str(Path(k).resolve()): v for k, v in expected_template_sha256.items()}
            if isinstance(expected_template_sha256, dict) else {}
        )
        raw_templates = None if no_layout_output is True else (templates if templates is not None else template)
        if raw_templates:
            skip_tpl_check = False
            if no_layout_output is None and self.database.is_file():
                try:
                    from .quadrants import is_partitions_only_measurement
                    from .storage import read_task_metadata
                    _m = read_task_metadata(self.database)
                    skip_tpl_check = bool(
                        _m.get('no_layout_output')
                        or is_partitions_only_measurement(_m.get('measurement'))
                    )
                except Exception:
                    skip_tpl_check = False
            if not skip_tpl_check:
                from .projects import template_files
                resolved = template_files(Path(self.project).parent, raw_templates)
                for tpath in resolved:
                    if Path(tpath) == self.output:
                        raise ValueError('输出不得覆盖模板图纸')
                self.templates = [str(p) for p in resolved]
                if len(self.templates) == 1:
                    self.template = self.templates[0]
        self.ledger = None
        self.total = 0
        self.completed_count = 0
        self._track_running_state = track_running_state
        self._elapsed_base = 0.0
        self._run_started = None
        self.min_width_um = None
        self.min_spacing_um = None
        self._source_ws = (None, None)
        self._source_rdl_layers = ()
        self._pure_rigid_rdl_layers = False
        self._stage = (1, 6, '核对配置与输入')

    TOTAL_STAGES = 6

    def _global_queue_disabled(self):
        return is_global_queue_disabled(self._no_global_queue_explicit)

    def _update_ws(self, width_um, spacing_um):
        import math
        if isinstance(width_um, (int, float)) and not isinstance(width_um, bool) and math.isfinite(width_um) and width_um >= 0:
            val = float(width_um)
            if self.min_width_um is None or val < self.min_width_um:
                self.min_width_um = val
        if isinstance(spacing_um, (int, float)) and not isinstance(spacing_um, bool) and math.isfinite(spacing_um) and spacing_um >= 0:
            val = float(spacing_um)
            if self.min_spacing_um is None or val < self.min_spacing_um:
                self.min_spacing_um = val

    def _measure_source_ws(self, info):
        """Measure full-face RDL min width/spacing once from the rigid layer source GDS."""
        self._source_ws = (None, None)
        self._source_rdl_layers = ()
        self._pure_rigid_rdl_layers = False
        try:
            import gdstk
            from die_shift_studio.drc_ws import measure_polygons_min_ws
            source_path = None
            top_name = None
            rdl_layers = set()
            moving_die_layers = set()
            try:
                from .rigid_backend import load_config
                _, doc, cfg = load_config(self.project)
                source_path = Path(info.get('source') or doc.path)
                top_name = doc.top_name
                rdl_layers = set(cfg.rdl_layers.values())
                moving_die_layers = {
                    lk for lk in (
                        getattr(cfg, 'die_layer', None),
                        getattr(cfg, 'v0_layer', None),
                        getattr(cfg, 'die_rdl_layer', None),
                    )
                    if lk is not None
                }
            except Exception:
                # Fallback for non-RE Scheme 2 project files (.dmethod.json / .dshift.json).
                proj = json.loads(Path(self.project).read_text(encoding='utf-8-sig'))
                raw_src = info.get('source') or proj.get('gds_path') or proj.get('source') or ''
                if raw_src:
                    cand = Path(raw_src).expanduser()
                    if not cand.is_absolute():
                        cand = Path(self.project).parent / cand
                    source_path = cand
                top_name = info.get('top_cell') or proj.get('top_cell') or proj.get('top_name') or proj.get('top')
                if isinstance(proj.get('roles'), dict):
                    from die_shift_studio.layer_roles import canonical_roles
                    roles = canonical_roles(proj['roles'], proj.get('layer_motions'))
                    for k, role in roles.items():
                        parts = str(k).split('/')
                        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                            pair = (int(parts[0]), int(parts[1]))
                            if role in ('固定RDL', '运动RDL'):
                                rdl_layers.add(pair)
                            if role in ('运动RDL', '运动过孔', '芯片边界'):
                                moving_die_layers.add(pair)
            if source_path is None or not source_path.is_file():
                return
            self._source_rdl_layers = tuple(sorted(rdl_layers))
            self._pure_rigid_rdl_layers = bool(rdl_layers) and rdl_layers.isdisjoint(moving_die_layers)
            if not rdl_layers:
                return
            reader = gdstk.read_gds if source_path.suffix.lower() in ('.gds', '.gdsii') else gdstk.read_oas
            lib = reader(str(source_path), unit=1e-6)
            tops = lib.top_level()
            if not tops:
                return
            top = next((c for c in tops if top_name and c.name == top_name), tops[0])
            dbu = lib.precision / lib.unit
            by_plane = {}
            for poly in top.get_polygons(apply_repetitions=True, include_paths=True, depth=None):
                if (poly.layer, poly.datatype) in rdl_layers:
                    by_plane.setdefault(poly.layer, []).append(poly.points)
            if by_plane:
                mw, ms = measure_polygons_min_ws(by_plane, dbu)
                self._source_ws = (mw, ms)
                self._update_ws(mw, ms)
        except Exception:
            pass

    def _should_track_running(self):
        flag = self._track_running_state
        if isinstance(flag, threading.Event):
            return flag.is_set()
        if callable(flag):
            try:
                return bool(flag())
            except Exception:
                return False
        return bool(flag)

    def set_stage(self, index, title, detail=None, *, stage_fraction=0.0):
        self._stage = (index, self.TOTAL_STAGES, title)
        label = f'[{index}/{self.TOTAL_STAGES}] {title}'
        text = f'{label} · {detail}' if detail else label
        if self.ledger is not None:
            self.ledger.event(text)
        self.progress(dict(
            phase=True, stage_index=index, stage_total=self.TOTAL_STAGES,
            stage_fraction=float(stage_fraction), text=text,
            completed=self.completed_count, total=self.total,
            min_width_um=self.min_width_um, min_spacing_um=self.min_spacing_um,
        ))

    def phase(self, text, *, stage_fraction=None):
        tagged = str(text) if str(text).startswith('[') else f'{self._stage_prefix()} · {text}'
        if self.ledger is not None:
            self.ledger.event(tagged)
        payload = dict(
            phase=True, stage_index=self._stage[0], stage_total=self.TOTAL_STAGES, text=tagged,
            completed=self.completed_count, total=self.total,
            min_width_um=self.min_width_um, min_spacing_um=self.min_spacing_um,
        )
        if stage_fraction is not None:
            payload['stage_fraction'] = max(0.0, min(1.0, float(stage_fraction)))
        self.progress(payload)

    def _stage_prefix(self):
        idx, total, title = self._stage
        return f'[{idx}/{total}] {title}'

    def _current_elapsed(self):
        if self._run_started is None:
            return round(self._elapsed_base, 2)
        return round(self._elapsed_base + max(0.0, time.monotonic() - self._run_started), 2)

    def note(self, text, level='INFO'):
        tagged = str(text) if str(text).startswith('[') else f'{self._stage_prefix()} · {text}'
        if self.ledger is not None:
            self.ledger.event(tagged, level)
        self.progress(tagged)

    def cancel_owned(self, owner):
        t = self.transport
        fresh = threading.Event()
        info = t.request('info', stop=fresh, retries=0)['result']
        if not info.get('batch'):
            return
        if info.get('batch_owner') != owner:
            raise ValueError('服务正在计算其他任务')
        t.request('compute.cancel', stop=fresh, retries=0)
        until = time.monotonic() + 120
        while time.monotonic() < until:
            if not t.request('info', stop=fresh, retries=0)['result'].get('batch'):
                return
            time.sleep(.1)
        raise TimeoutError('服务仍在安全停止，旧图纸未替换')

    def run(self):
        from die_shift_studio.worker_health import wait_memory
        from .runner import Runner
        from .transport import RemoteError
        from die_shift_studio.user_errors import describe

        for attempt in range(self.retries + 1):
            wait_memory(self.stop, self.progress)
            try:
                return self._run_panel()
            except InterruptedError:
                raise
            except Exception as exc:
                resource = Runner._is_memory_error(exc)
                transient = resource or isinstance(exc, (TimeoutError, ConnectionError, EOFError)) or (
                    isinstance(exc, RemoteError) and exc.kind in ('Busy', 'TimeoutError', 'BrokenProcessPool'))
                if not transient or attempt >= self.retries or self._stage[0] >= 5:
                    impact = ('整板分层任务未完成，旧输出图纸与历史补偿报告均已保留未覆盖；'
                              '排除故障后重新点击运行即可重新生成整板。')
                    raise RuntimeError(describe(self._stage_prefix(), exc, impact)) from exc
                if self.transport is not None and getattr(self.transport, 'process', None) is not None:
                    if self.transport.owns_descriptor():
                        self.progress(dict(backend_busy='closing', text='正在关闭并重启 [方案二]DieShiftMethod，请稍候…'))
                        try:
                            recycled = self.transport.recycle(stop=self.stop, allow_terminate_idle_child=True)
                            proc = getattr(self.transport, 'process', None)
                            if not recycled and proc is not None and proc.poll() is None:
                                try:
                                    from die_shift_studio.worker_health import terminate_process_tree
                                    terminate_process_tree(proc.pid, grace_seconds=0.8, wait_seconds=2.5)
                                    proc.wait(timeout=2)
                                except Exception:
                                    try:
                                        proc.kill()
                                        proc.wait(timeout=2)
                                    except Exception:
                                        pass
                                if not self.transport.alive():
                                    from .transport import unregister_linked_backend
                                    unregister_linked_backend(self.transport)
                        finally:
                            self.progress(dict(backend_busy=None))
                self.workers = max(1, (self.workers or 4) // 2)
                self.phase(f'{exc}，整板未提交。已自动回收后端并降级到 {self.workers} 路，'
                           f'准备第 {attempt+1}/{self.retries} 次整板重试')
                self.ledger = None
                if self.stop.wait(min(10, 2**attempt)):
                    raise InterruptedError('已停止分层重试')

    def _run_panel(self):
        if not self.database.is_file():
            raise FileNotFoundError('任务数据库不存在')
        self.output.parent.mkdir(parents=True, exist_ok=True)
        cache = self.output.parent.parent / 'Cache' if self.output.parent.name.lower() == 'output' else self.output.parent / 'Cache'
        locks = cache / 'Locks'
        locks.mkdir(parents=True, exist_ok=True)
        key = self.output.parent if self.output.parent.name.lower() == 'output' else self.output
        lock = locks / hashlib.sha256(os.path.normcase(str(key)).encode()).hexdigest()
        owner = uuid.uuid4().hex
        directory = cache / 'LayerCells' / owner
        directory.mkdir(parents=True)
        with Lease(str(self.database) + '.layer-native'), Lease(lock), closing(Ledger(self.database)) as ledger:
            self.ledger = ledger
            self._elapsed_base = float(ledger.get('elapsed_seconds', 0.0) or 0.0)
            self._run_started = time.monotonic()
            self.set_stage(1, '核对配置与输入', '校验任务账本与测量文件')
            from .quadrants import is_partitions_only_measurement
            self.no_layout_output = bool(
                self._no_layout_output_explicit
                or ledger.get('no_layout_output')
                or is_partitions_only_measurement(ledger.get('measurement'))
            )
            if self.no_layout_output:
                ledger.set('no_layout_output', True)
                self._layer_definition = None
                self._layer_def_source = ''
                self._required_via_route_layers = []
                self._marks = []
                self._marks_explicit = False
                self._unmeasured_original_sites = []
                self._theory_meta = None
                self.theory_coords = None
                self.templates = []
                self.template = None
                self.note('当前为「无 TransInfo 仅统计模式」：将逐象限、逐封装计算并输出良率报表与失效分布，不输出正式 OAS 图纸')
            if not self.no_layout_output:
                if self._layer_definition is None:
                    saved_ledger_ld = ledger.get('layer_definition')
                    if isinstance(saved_ledger_ld, dict):
                        self._layer_definition, self._layer_def_source = resolve_layer_definition(
                            self.project,
                            ledger_layer_def=saved_ledger_ld,
                            project_root=self._project_root,
                        )
                        if self._layer_def_source == '任务账本恢复' and ledger.get('layer_def_source'):
                            self._layer_def_source = str(ledger.get('layer_def_source'))
                        self._required_via_route_layers = extract_required_via_route_layers(self._layer_definition)
                if self._layer_definition is not None:
                    ledger.set('layer_definition', self._layer_definition)
                    if self._layer_def_source and self._layer_def_source != '任务账本恢复':
                        ledger.set('layer_def_source', self._layer_def_source)
                if self._marks_explicit:
                    ledger.set('marks', self._marks)
                else:
                    saved_marks = ledger.get('marks')
                    if isinstance(saved_marks, list):
                        self._marks = normalize_mark_list(saved_marks)
                if self._mark_arc_points_explicit:
                    ledger.set('mark_arc_points', self._mark_arc_points)
                else:
                    saved_arc = ledger.get('mark_arc_points')
                    if saved_arc is not None:
                        self._mark_arc_points = normalize_mark_arc_points(saved_arc)
                if self._required_via_route_layers:
                    ld_sum = summarize_layer_definition(self._layer_definition)
                    src_tag = f'（{self._layer_def_source}）' if self._layer_def_source else ''
                    non_rec = ld_sum['non_recon_layers']
                    non_rec_tag = (
                        f'；其中未参与重构层 {len(non_rec)} 个（{"、".join(non_rec)}）将核验并写入 G_COMMON'
                        if non_rec else '（全部过孔/线路层均已核验）'
                    )
                    mark_row = ld_sum.get('mark_layer')
                    mark_tag = (
                        f'；G_MARK 层名：{mark_row.get("name") or "G_MARK"}'
                        if isinstance(mark_row, dict) else ''
                    )
                    self.note(f'已载入图层定义{src_tag}：共 {ld_sum["total_via_route"]} 个过孔/线路层{non_rec_tag}{mark_tag}')
                elif self._layer_definition is not None:
                    ld_sum = summarize_layer_definition(self._layer_definition)
                    mark_row = ld_sum.get('mark_layer')
                    src_tag = f'（{self._layer_def_source}）' if self._layer_def_source else ''
                    if isinstance(mark_row, dict):
                        self.note(
                            f'已载入图层定义{src_tag}：已配置 G_MARK 层名 {mark_row.get("name") or "G_MARK"}'
                            + (f'（{mark_row["layer_key"]}）' if mark_row.get('layer_key') else '')
                        )
                else:
                    self.note('未检测到图层定义（.layerdef.json / 启动配置 / 工程内嵌），将仅输出分层服务自身导出的图层')
            total = ledger.get('count', 0)
            if not total:
                raise ValueError('任务没有完整导入的封装')
            for source in [*ledger.get('sources', []), *ledger.get('coordinate_sources', [])]:
                if sha256(source['path'], self.stop) != source['sha256']:
                    raise ValueError('测量文件已改变，请重新导入')
            self.set_stage(2, '排队与连接后端', '等待计算队列并连接分层补偿服务')
            finished = False
            abort = threading.Event()
            from contextlib import ExitStack
            with ExitStack() as run_stack:
                run_stack.enter_context(GlobalRunQueue(role='compute', stop=self.stop, progress=self.progress,
                                                       disabled=self._global_queue_disabled()))
                t, info, launched = connect(self.project, self.endpoint, self.stop, self.progress, self.timeout,
                                            trace=self.trace, backend='LayerCompensation', app_dir=self.app_dir,
                                            on_launch=self.on_launch, workers=self.workers, memory_mb=self.memory_mb)
                self.transport = t
                self.endpoint = str(t.endpoint)
                from .transport import Transport, adopt_linked_backend
                if isinstance(t, Transport):
                    adopt_linked_backend(t, info)
                    ep_path = Path(t.endpoint)
                    ep_path.parent.mkdir(parents=True, exist_ok=True)
                    run_stack.enter_context(GlobalRunQueue(
                        str(ep_path) + '.batch-run',
                        stop=self.stop,
                        progress=self.progress,
                        label='同一后端入口已有其他任务运行',
                        disabled=False,
                    ))
                    if info.get('batch'):
                        info = t.request('info', stop=self.stop)['result']
                if not info.get('capabilities', {}).get('native_layer_cells'):
                    raise ValueError('请重启分层补偿外部服务以启用分层 Cell 整板输出')
                if info['die_count'] != ledger.get('die_count'):
                    raise ValueError('任务 DIE 数量与工程不符')
                from .measurements import nominal_geometry
                nominal = ledger.get('nominal_geometry')
                if nominal is not None and nominal != nominal_geometry(info):
                    raise ValueError('任务封装原点或 DIE 中心已改变，请重新导入')
                if Path(info['source']).resolve() == self.output:
                    raise ValueError('输出不能覆盖源图纸')
                if info.get('batch'):
                    raise ValueError('外部服务已有活动任务')
                if self.output.exists() and not self.output.is_file():
                    raise ValueError('目标输出路径已被同名文件夹占用')
                ledger.set('server_info', info)
                previous = file_stamp(self.output) if self.output.is_file() else None
                ledger.set('layer_native', dict(run_id=owner, session_identity=info['session_identity'],
                                                output=str(self.output), output_mode='per_layer_cells'))
                ledger.set('state', 'running')
                self.min_width_um = None
                self.min_spacing_um = None
                self._source_ws = (None, None)
                self._source_rdl_layers = ()
                self._pure_rigid_rdl_layers = False
                for key_reset, val_reset in (
                    ('display_progress', [0, 0]),
                    ('effective_error_packages', 0),
                    ('effective_failed_packages', 0),
                    ('spec1_packages', 0),
                    ('min_ws', [None, None]),
                ):
                    ledger.set(key_reset, val_reset)
                with ledger.db:
                    ledger.db.execute("update packages set state='pending',task=null,result=null")
                args = dict(filename='Panel_' + owner + '.oas', client_id=owner,
                            output_policy='retain_best_candidate', output_mode='per_layer_cells')
                if self.bypass and info['capabilities'].get('nominal_bypass'):
                    args['nominal_bypass'] = True
                if self.skip and info['capabilities'].get('allow_drc_skip'):
                    args['allow_drc_skip'] = True
                if self.pose_bin_limits:
                    self.note('方案二已原生按物理层共享 RDA_LAYER_* Cell，无需额外执行姿态量化分桶')
                supplement_meta = ledger.get('supplement')
                is_supplement = isinstance(supplement_meta, dict) and supplement_meta.get('mode') == 'supplement'
                from .theory_coords import format_alignment_note, resolve_run_theory_coords
                if self.no_layout_output:
                    self._theory_meta, self._unmeasured_original_sites = None, []
                else:
                    self._theory_meta, self._unmeasured_original_sites = resolve_run_theory_coords(
                        ledger, self.theory_coords, stop=self.stop, progress=self.progress,
                        is_supplement=is_supplement, allow_snap_when_computed=True,
                    )
                if self._theory_meta is not None:
                    if is_supplement:
                        self.note('补充运行模式沿用 Template 整板底图，保持原封装坐标且不重复叠加无量测原始封装 Cell')
                    else:
                        self.note(
                            f'已加载芯片理论位置坐标：理论封装 {self._theory_meta["count"]} 颗，'
                            f'匹配实测 {self._theory_meta["matched"]} 颗，'
                            f'待摆共享原始封装 Cell {len(self._unmeasured_original_sites)} 颗'
                            f'{format_alignment_note(self._theory_meta)}'
                        )
                        align_warn = (self._theory_meta.get('align_summary') or {}).get('warning')
                        if align_warn:
                            self.note(align_warn, 'WARNING')
                post_merge_templates = len(self.templates) >= 2 or (bool(self.templates) and is_supplement)
                active_single_template = None if post_merge_templates else self.template
                template_digests = {}
                root = Path(self.project).parent
                for tpath in self.templates:
                    if not Path(tpath).is_relative_to(root):
                        raise ValueError('模板须位于项目文件夹内')
                    tdig = sha256(tpath, self.stop)
                    exp = self.expected_template_digests.get(tpath)
                    if exp is None and len(self.templates) == 1:
                        exp = self.template_sha
                    if exp and tdig != exp:
                        raise ValueError(f'模板已改变：{Path(tpath).name}')
                    template_digests[tpath] = tdig
                digest = template_digests.get(active_single_template) if active_single_template else None
                if active_single_template:
                    args.update(template_path=active_single_template, template_sha256=digest)
                t.request('output.configure', dict(output_directory=str(directory), max_threads=self.workers,
                                                   max_memory_mb=self.memory_mb), stop=self.stop)
                begin = t.request('batch.begin', args, stop=self.stop)['result']
                batch = begin['batch_id']
                if begin.get('output_mode') != 'per_layer_cells' or begin.get('segmented_output') is not False:
                    self.cancel_owned(owner)
                    raise ValueError('外部服务未确认整板分层 Cell 输出')
                requested = {'nominal_bypass': self.bypass, 'allow_drc_skip': self.skip}
                fallback = {flag for flag, limits in requested.items()
                            if limits and not (args.get(flag) and begin.get(flag, True))}
                local = None
                lock = threading.Lock()
                if fallback:
                    self.note('分层服务未声明阈值支持。命中阈值的封装使用内置分层算法，其余封装由原服务计算')
                self._measure_source_ws(info)
                window = max(1, min(16, begin['queue_limit']))
                self.total = total
                self.completed_count = 0
                completed = raw_failed = eff_failed = eff_errors = spec1_count = 0
                rectangles = edge_rectangles = nominal_count = skipped_count = 0
                missing_gate_ws = False
                self.set_stage(3, '批量计算封装', f'分层 Cell 整板 · {total} 封装 · {begin["threads"]} 进程')

                def calculate(raw):
                    nonlocal local
                    payload = json.loads(raw)
                    payload.pop('measured_position_um', None)
                    payload.pop('scheme2_compensation', None)
                    payload.pop('rigid_base', None)
                    from .runner import apply_thresholds
                    nominal, skip = apply_thresholds(payload, self.bypass, self.skip, False)
                    if (nominal and 'nominal_bypass' in fallback) or (skip and 'allow_drc_skip' in fallback):
                        with lock:
                            if local is None:
                                local = LocalThresholds(self.project, directory, info, self.stop)
                            return None, local.calculate(payload)
                    reply = t.request('batch.submit', dict(payload, batch_id=batch), stop=abort, retries=self.retries)
                    result = t.wait_task(reply['task_id'], abort, self.timeout)
                    if result.get('cell') != payload['cell'] or result.get('output_mode') != 'per_layer_cells':
                        raise ValueError('分层补偿回执不匹配')
                    if result.get('use_nominal', False) is not nominal or result.get('skip_drc', False) is not skip:
                        raise ValueError('分层服务未按阈值执行，整板未发布。请核对分层服务版本')
                    if nominal or skip:
                        result.update(fixed_rdl_drc_checked=False, drc_passed=None)
                    return reply['task_id'], result

                try:
                    with closing(ledger.db.execute('select seq,payload from packages order by seq')) as cursor, ThreadPoolExecutor(max_workers=window) as pool:
                        pending = {}
                        exhausted = False
                        pending_rows = []
                        running_seqs = []
                        last_flush = time.monotonic()
                        flush_batch = max(8, min(32, window))

                        def flush_rows():
                            nonlocal last_flush
                            if not pending_rows and not running_seqs:
                                return
                            done_seqs = {row[3] for row in pending_rows}
                            to_mark_running = [(seq,) for seq in running_seqs if seq not in done_seqs]
                            with ledger.db:
                                if to_mark_running:
                                    ledger.db.executemany(
                                        "update packages set state='running' where seq=? and state='pending'",
                                        to_mark_running,
                                    )
                                if pending_rows:
                                    ledger.db.executemany('update packages set state=?,task=?,result=? where seq=?', pending_rows)
                                    ledger.db.execute(
                                        'insert or replace into meta(key,value) values(?,?),(?,?),(?,?),(?,?),(?,?)',
                                        ('display_progress', dumps([completed, eff_failed]),
                                         'effective_error_packages', dumps(eff_errors),
                                         'effective_failed_packages', dumps(eff_failed),
                                         'spec1_packages', dumps(spec1_count),
                                         'elapsed_seconds', dumps(self._current_elapsed())),
                                    )
                            pending_rows.clear()
                            running_seqs.clear()
                            last_flush = time.monotonic()

                        try:
                            from die_shift_studio.worker_health import is_memory_low, wait_memory
                            last_mem_check = time.monotonic()
                            was_tracking_running = False
                            while pending or not exhausted:
                                if self.stop.is_set():
                                    raise InterruptedError('已停止整板计算，旧图纸未替换')
                                if not exhausted and time.monotonic() - last_mem_check >= 2.0:
                                    last_mem_check = time.monotonic()
                                    if is_memory_low(512):
                                        if not pending:
                                            wait_memory(self.stop, self.phase, 512, label='分层计算')
                                        else:
                                            self.phase('系统可用内存偏低，等待在途封装释放内存后再继续派发')
                                            wait(pending, timeout=.5, return_when=FIRST_COMPLETED)
                                            continue
                                tracking_now = self._should_track_running()
                                if tracking_now and not was_tracking_running and pending:
                                    running_seqs.extend(pending.values())
                                was_tracking_running = tracking_now
                                while not exhausted and len(pending) < window:
                                    row = cursor.fetchone()
                                    if row is None:
                                        exhausted = True
                                        break
                                    seq, raw = row
                                    if tracking_now:
                                        running_seqs.append(seq)
                                    pending[pool.submit(calculate, raw)] = seq
                                if running_seqs and (len(running_seqs) >= flush_batch or time.monotonic() - last_flush >= .25):
                                    flush_rows()
                                done = wait(pending, timeout=.1, return_when=FIRST_COMPLETED).done if pending else []
                                for future in done:
                                    seq = pending.pop(future)
                                    task, result = future.result()
                                    completed += 1
                                    self.completed_count = completed
                                    self._update_ws(result.get('min_width_um'), result.get('min_spacing_um'))
                                    has_rec_ws = receipt_has_required_ws(self.ws_gate, result)
                                    nominal_count += int(result.get('use_nominal', False))
                                    skipped_count += int(result.get('skip_drc', False))
                                    raw_failed += result['failed_packages']
                                    rectangles += result['error_rectangles']
                                    edge_rectangles += result['error2_rectangles']
                                    pkg_w = result.get('min_width_um')
                                    pkg_s = result.get('min_spacing_um')
                                    use_rigid_source = (
                                        not has_rec_ws
                                        and self._pure_rigid_rdl_layers
                                        and not result.get('use_nominal')
                                        and self._source_ws != (None, None)
                                    )
                                    if use_rigid_source:
                                        if pkg_w is None:
                                            pkg_w = self._source_ws[0]
                                        if pkg_s is None:
                                            pkg_s = self._source_ws[1]
                                    if is_ws_gate_enabled(self.ws_gate) and not result.get('use_nominal'):
                                        if has_rec_ws or use_rigid_source:
                                            ev = evaluate_package_ws(self.ws_gate, result, min_width_um=pkg_w, min_spacing_um=pkg_s)
                                            result = ev['receipt']
                                            is_err = ev['is_error']
                                            is_fail = ev['is_fail']
                                            is_spec1 = ev['is_spec1']
                                        else:
                                            missing_gate_ws = True
                                            is_fail = bool(result['failed_packages'] or result['feasible'] is False)
                                            is_err = is_fail
                                            is_spec1 = False
                                    else:
                                        is_fail = bool(result['failed_packages'] or result['feasible'] is False)
                                        is_err = is_fail
                                        is_spec1 = False
                                    eff_failed += int(is_fail)
                                    eff_errors += int(is_err)
                                    spec1_count += int(is_spec1)
                                    if task is None:
                                        local.rows.append((seq, result))
                                    state = 'computed_with_issues' if is_err else 'computed'
                                    pending_rows.append((state, task, dumps(result), seq))
                                    self.progress(dict(
                                        current=completed, total=total, package_count=True, published=False,
                                        failed_packages=eff_failed, error_packages=eff_errors,
                                        spec1_packages=spec1_count, show_spec1=self._ws_spec1,
                                        min_width_um=self.min_width_um, min_spacing_um=self.min_spacing_um,
                                        elapsed_seconds=self._current_elapsed(),
                                        text=f'已完成 {completed} / {total}',
                                        stage=self._stage_prefix(),
                                    ))
                                if (pending_rows or running_seqs) and (len(pending_rows) >= flush_batch or time.monotonic() - last_flush >= .25 or not pending):
                                    flush_rows()
                            flush_rows()
                        except BaseException:
                            abort.set()
                            self.cancel_owned(owner)
                            raise
                    if completed != total:
                        raise ValueError('整板封装数量不一致')
                    self.note(f'已按阈值原图直出 {nominal_count} 个封装，跳过普通 DRC {skipped_count} 个封装')
                    self.set_stage(4, '生成整板分层 Cell 图纸', f'正在写出 {total} 封装分层 Cell OAS')
                    remote_count = total - (len(local.rows) if local else 0)
                    receipt = None
                    report_xlsx_source = None
                    if remote_count:
                        answer = t.request('batch.end', dict(batch_id=batch), stop=self.stop)
                        receipt = t.wait_task(answer['task_id'], self.stop, self.timeout)
                        if receipt['cells'] != remote_count or receipt['failed_packages'] != raw_failed:
                            raise ValueError('整板完成回执不匹配')
                        stage = Path(receipt['path']).resolve()
                        if stage.parent != directory or receipt.get('segmented_output') is not False:
                            raise ValueError('整板输出路径或模式不符')
                        report_source = Path(receipt['compensation_report'])
                        if receipt.get('compensation_report_xlsx'):
                            report_xlsx_source = Path(receipt['compensation_report_xlsx'])
                    else:
                        self.cancel_owned(owner)
                    if local:
                        self.phase(f'正在合入内置算法处理的 {len(local.rows)} 个封装与分层记录', stage_fraction=0.6)
                        if active_single_template and sha256(active_single_template, self.stop) != digest:
                            raise ValueError('分层补偿期间模板已改变，请重新创建任务')
                        stage, report_source = local.combine(receipt, active_single_template)
                        report_xlsx_source = None
                    from .excel import ERROR_FILTER_WHERE, FAIL_FILTER_WHERE, SPEC1_FILTER_WHERE
                    # Fallback per-package W/S check ONLY when non-nominal packages lacked required W/S
                    # and could not reuse O(1) pure-rigid source RDL W/S.
                    if (ws_gate_needs_per_package_ws(self.ws_gate) and missing_gate_ws
                            and self._source_rdl_layers):
                        import gdstk
                        from die_shift_studio.drc_ws import measure_layout_packages_ws
                        self.phase('正在按线宽/线距卡控策略复核整板各封装线宽与线距', stage_fraction=0.65)
                        lib_ws = gdstk.read_oas(str(stage))
                        mw, ms, per_pkg_ws = measure_layout_packages_ws(
                            lib_ws, self._source_rdl_layers, stop=self.stop,
                            w_ceiling_um=self.min_width_um, s_ceiling_um=self.min_spacing_um,
                            return_per_package=True, gate_limits=self._ws_gate_limits,
                        )
                        del lib_ws
                        if self.stop.is_set():
                            raise InterruptedError('已停止整板线宽/线距卡控复核，旧图纸未替换')
                        self._update_ws(mw, ms)
                        updates = []
                        for cell_name, (pw, ps) in per_pkg_ws.items():
                            row = ledger.db.execute('select seq, state, result from packages where cell=?', (cell_name,)).fetchone()
                            if row is None or not row[2]:
                                continue
                            seq_i, st_i, res_s = row
                            try:
                                rec_i = json.loads(res_s)
                            except (TypeError, ValueError):
                                continue
                            ev_i = evaluate_package_ws(self.ws_gate, rec_i, min_width_um=pw, min_spacing_um=ps)
                            st_new = 'computed_with_issues' if ev_i['is_error'] else st_i
                            updates.append((st_new, dumps(ev_i['receipt']), seq_i))
                        if updates:
                            with ledger.db:
                                ledger.db.executemany('update packages set state=?, result=? where seq=?', updates)
                    eff_errors = ledger.db.execute(f'select count(*) from packages where {ERROR_FILTER_WHERE}').fetchone()[0]
                    eff_failed = ledger.db.execute(f'select count(*) from packages where {FAIL_FILTER_WHERE}').fetchone()[0]
                    spec1_count = ledger.db.execute(f'select count(*) from packages where {SPEC1_FILTER_WHERE}').fetchone()[0]
                    eff_errors = max(eff_failed, eff_errors)
                    spec1_orig_map = {}
                    if self._ws_spec1:
                        for cell_name, raw_payload in ledger.db.execute(
                            f'select cell, payload from packages where {SPEC1_FILTER_WHERE} order by seq'
                        ):
                            try:
                                pos = json.loads(raw_payload).get('position_um')
                            except (TypeError, ValueError):
                                pos = None
                            if isinstance(pos, (list, tuple)) and len(pos) == 2:
                                spec1_orig_map[cell_name] = (float(pos[0]), float(pos[1]))
                    omit_cells = (
                        [
                            row[0] for row in ledger.db.execute(
                                f"select cell from packages where ({ERROR_FILTER_WHERE}) "
                                "and coalesce(json_extract(result,'$.ws_spec1_filled'),0)=0 order by seq"
                            )
                        ]
                        if self.omit_error_packages else []
                    )
                    post_templates = list(self.templates) if post_merge_templates else []
                    replace_cells = (
                        [row[0] for row in ledger.db.execute('select cell from packages order by seq')]
                        if (is_supplement and post_templates) else []
                    )
                    need_flatten = not self.create_cells
                    unmeasured_sites = [] if is_supplement else list(self._unmeasured_original_sites)
                    unmeasured_added_count = 0
                    injected_common_layers = []
                    mark_stats = {}
                    need_layer_def_check = bool(self._required_via_route_layers) and not self.no_layout_output
                    need_mark_inject = has_drawable_marks(self._marks) and not self.no_layout_output
                    if not self.no_layout_output and not need_mark_inject:
                        if self._marks:
                            from .mark_info import drawable_marks
                            _, skipped_m = drawable_marks(self._marks)
                            if skipped_m:
                                self.note(
                                    f'Mark 表格中 {len(skipped_m)} 行因缺少形状/坐标/有效尺寸已跳过添加 G_MARK 环节，继续输出大板 OAS',
                                    'WARNING',
                                )
                        else:
                            self.note('未检测到 Mark 信息，已跳过添加 G_MARK 环节')
                    if not self.no_layout_output and (spec1_orig_map or omit_cells or post_templates or need_flatten
                            or self.compact or unmeasured_sites or need_layer_def_check or need_mark_inject):
                        for tpath in post_templates:
                            if sha256(tpath, self.stop) != template_digests[tpath]:
                                raise ValueError(f'分层补偿期间模板已改变（{Path(tpath).name}），请重新创建任务')
                        from .backend_template import merge_templates_into_oas
                        actions = []
                        if need_layer_def_check:
                            actions.append(f'核对图层定义 {len(self._required_via_route_layers)} 层写入 G_COMMON')
                        if need_mark_inject:
                            actions.append('写入 G_MARK')
                        if spec1_orig_map:
                            actions.append(f'超规格1填充原始图形 {len(spec1_orig_map)} 封装')
                        if unmeasured_sites:
                            actions.append(f'无量测理论位摆放原始封装 {len(unmeasured_sites)} 颗')
                        if omit_cells:
                            actions.append(f'留空 {len(omit_cells)} 个失效封装')
                        if need_flatten:
                            actions.append('输出至顶层')
                        if post_templates:
                            actions.append(f'合并 {len(post_templates)} 份模板')
                        if self.compact:
                            actions.append(f'紧凑编码（等级 {self.compact_level}）')
                        if actions:
                            self.phase('正在整理最终分层 OAS（' + ' / '.join(actions) + '）', stage_fraction=0.8)
                        merged_stage = stage.with_name('FinalLayer.oas')
                        orig_builder = (
                            (lambda out_lib, used: build_original_cell_in_library(
                                out_lib, self.project, info, used_names=used,
                                layer_definition=self._layer_definition, project_root=self._project_root,
                                result_options=self.result_options,
                            ))
                            if (spec1_orig_map or unmeasured_sites) else None
                        )
                        extra_common_injector = None
                        if need_layer_def_check:
                            excluded_cells = set(omit_cells) | set(spec1_orig_map)
                            surviving_positions = {}
                            for cname, raw_payload, raw_res in ledger.db.execute(
                                'select cell, payload, result from packages order by seq'
                            ):
                                if cname in excluded_cells:
                                    continue
                                try:
                                    rec_obj = json.loads(raw_res) if raw_res else {}
                                except (TypeError, ValueError):
                                    rec_obj = {}
                                # LayerRunner uses output_policy='retain_best_candidate': only exclude FAIL
                                # packages whose copper was explicitly omitted (retained_failed_geometry is False).
                                if isinstance(rec_obj, dict) and (
                                    (rec_obj.get('feasible') is False or (rec_obj.get('failed_packages') or 0) > 0)
                                    and rec_obj.get('retained_failed_geometry') is False
                                ):
                                    continue
                                try:
                                    pos = json.loads(raw_payload).get('position_um')
                                except (TypeError, ValueError):
                                    pos = None
                                if isinstance(pos, (list, tuple)) and len(pos) == 2:
                                    surviving_positions[cname] = (float(pos[0]), float(pos[1]))
                            extra_common_injector = lambda out_lib, out_top: inject_missing_via_route_into_g_common(
                                out_lib,
                                out_top,
                                self.project,
                                info,
                                self._required_via_route_layers,
                                surviving_package_positions=surviving_positions,
                                layer_definition=self._layer_definition,
                                project_root=self._project_root,
                            )
                        mark_injector = (
                            (lambda out_lib, out_top: inject_g_mark_into_oas(
                                out_lib,
                                out_top,
                                self._marks,
                                arc_points=self._mark_arc_points,
                                layer_definition=self._layer_definition,
                            ))
                            if need_mark_inject else None
                        )
                        post_stats = merge_templates_into_oas(
                            stage,
                            post_templates,
                            merged_stage,
                            self.stop,
                            omit_package_cells=omit_cells,
                            replace_package_cells=replace_cells,
                            replace_with_original_cells=spec1_orig_map,
                            add_unmeasured_original_cells=unmeasured_sites,
                            original_cell_builder=orig_builder,
                            extra_common_injector=extra_common_injector,
                            mark_injector=mark_injector,
                            flatten_packages=need_flatten,
                            create_cells=self.create_cells,
                            level=self.compact_level if self.compact else 0,
                            compact=self.compact,
                            force_rewrite=self.compact,
                            on_progress=self.phase,
                        )
                        mark_stats = post_stats.get('mark_info') if isinstance(post_stats.get('mark_info'), dict) else {}
                        if mark_stats.get('error'):
                            self.note(
                                f'写入 G_MARK 失败（已跳过添加 Mark 环节并继续输出大板 OAS）：{mark_stats["error"]}',
                                'WARNING',
                            )
                        if mark_stats.get('collision_reallocated'):
                            self.note(
                                f'图层定义中 G_MARK 指定层 {mark_stats.get("requested_key")} 已被其他图形占用，'
                                f'已自动改分配独立新层 {mark_stats.get("layer_key")}（层名：{mark_stats.get("layer_name")}）',
                                'WARNING',
                            )
                        if mark_stats.get('skipped_count'):
                            self.note(f'Mark 表格中有 {mark_stats["skipped_count"]} 行缺少完整形状/坐标/有效尺寸，已跳过绘制', 'WARNING')
                        if mark_stats.get('modified'):
                            self.note(
                                f'已输出独立 Mark 总单元 {mark_stats.get("cell_name", "G_MARK")}（共 {mark_stats.get("mark_count", 0)} 个 Mark，'
                                f'合并为 {mark_stats.get("sub_cell_count", 0)} 个共享子 Cell，独立图层 {mark_stats.get("layer_name", "")} '
                                f'({mark_stats.get("layer_key", "")})，圆弧精度 {mark_stats.get("arc_points", self._mark_arc_points)} 边）'
                            )
                        if post_stats.get('empty_source_common_layers'):
                            empty_names = '、'.join(post_stats['empty_source_common_layers'])
                            self.note(
                                f'图层定义中的以下过孔/线路层在源图纸内无有效图形，仅保留图层名元数据：{empty_names}',
                                'WARNING',
                            )
                        if post_stats.get('rewrote_oas', True):
                            stage = merged_stage
                        injected_common_layers = list(post_stats.get('injected_common_layers') or [])
                        if injected_common_layers:
                            common_cname = post_stats.get('injected_common_cell') or 'G_COMMON'
                            src_tag = f'（来源：{self._layer_def_source}）' if self._layer_def_source else ''
                            self.note(
                                f'已按图层定义{src_tag}将未参与重构的 {len(injected_common_layers)} 个过孔/线路层'
                                f'（{"、".join(injected_common_layers)}）写入共享 Cell {common_cname}'
                                f'（共 {post_stats.get("injected_common_polygons", 0)} 图元）'
                            )
                        unmeasured_added_count = int(post_stats.get('added_unmeasured_original', 0) or 0)
                        if post_stats.get('replaced_with_original'):
                            self.note(
                                f'已按「超出规格1自动填充原始图形」将 {post_stats["replaced_with_original"]} 个超规格1封装'
                                f'替换为共享原始图形 Cell（{post_stats.get("original_cell_name") or "G_ORIGINAL"}）'
                            )
                        if unmeasured_added_count:
                            self.note(
                                f'已按芯片理论位置坐标 Excel 为 {unmeasured_added_count} 个无量测封装'
                                f'在理论位置摆放共享原始封装 Cell（{post_stats.get("original_cell_name") or "G_ORIGINAL"}）'
                            )
                        if post_stats['omitted_packages']:
                            self.note(f'已按「不输出失效封装」从最终 OAS 留空 {post_stats["omitted_packages"]} 个 ERROR/FAIL 封装')
                        if need_flatten:
                            self.note('已按「结果自动建Cell」未勾选展平封装 Cell 至顶层（保留共享物理层 Cell）')
                        if self.compact:
                            self.note(f'已按「紧凑编码」压缩写出最终分层 OAS（等级 {self.compact_level}）')
                        if post_stats['merged_templates']:
                            extra = f'（自动替换旧失败封装 {post_stats["replaced_packages"]} 个）' if post_stats['replaced_packages'] else ''
                            self.note(f'已合并 {post_stats["merged_templates"]} 份模板图纸至最终 OAS{extra}')
                        if post_stats.get('unmatched_flat_templates'):
                            names = '、'.join(post_stats['unmatched_flat_templates'])
                            self.note(f'模板 {names} 为展平顶层图纸，未找到可替换的独立封装 Cell', 'WARNING')
                    self.phase('整板分层 Cell 图纸已生成并校验通过', stage_fraction=1.0)
                except BaseException:
                    abort.set()
                    self.cancel_owned(owner)
                    try:
                        ledger.set('elapsed_seconds', self._current_elapsed())
                    except Exception:
                        pass
                    ledger.set('state', 'interrupted' if self.stop.is_set() else 'error')
                    if self.no_layout_output:
                        from die_shift_studio.worker_health import safe_rmtree
                        safe_rmtree(directory, ignore_errors=True)
                    raise
            # Compute queue lock released; publish under finalize lock so the next instance can compute!
            try:
                with GlobalRunQueue(role='finalize', stop=self.stop, progress=self.progress,
                                    disabled=self._global_queue_disabled()):
                    if self.no_layout_output:
                        self.set_stage(5, '报告发布（不输出图纸）', '缺少 TransInfo 信息，跳过正式 OAS 图纸保存并发布统计报告')
                        if self.stop.is_set():
                            raise InterruptedError('已停止发布，统计报告未替换')
                        report = publish_panel_report_only(self.output, report_source, self.stop)
                    else:
                        self.set_stage(5, '原子替换与报告发布', '核对目标图纸并发布结果与补偿报告')
                        if self.stop.is_set():
                            raise InterruptedError('已停止发布，旧图纸未替换')
                        if self.output.is_symlink():
                            raise ValueError('目标输出路径为符号链接，已保留旧图纸未覆盖')
                        if self.output.exists() and not self.output.is_file():
                            raise ValueError('目标输出路径已被同名文件夹占用，未覆盖')
                        if self.output.is_file():
                            same_as_previous = (previous is not None and file_matches(self.output, previous, self.stop))
                            if not same_as_previous:
                                history_dir = cache / 'History' / owner
                                history_dir.mkdir(parents=True, exist_ok=True)
                                archive = history_dir / self.output.name
                                if archive.exists():
                                    archive = history_dir / f'{self.output.stem}_{uuid.uuid4().hex[:8]}{self.output.suffix}'
                                archive_file(self.output, archive, self.stop)
                                self.note(
                                    f'检测到目标图纸在计算期间发生变化，已自动归档当前旧图纸至 {archive} 后继续发布新结果',
                                    'WARNING',
                                )
                        elif previous is not None:
                            self.note('任务启动时的旧目标图纸已不存在，直接发布新结果', 'INFO')
                        report = publish_panel(stage, self.output, report_source, self.stop)
                    if not self.no_layout_output:
                        finished = True
                    self.phase(
                        '正在输出补偿报告与良率报表（不输出正式 OAS 图纸）' if self.no_layout_output
                        else '最终 OAS 已落盘 · 正在输出补偿报告与良率报表',
                        stage_fraction=0.35,
                    )
                    with ledger.db:
                        ledger.db.execute("update packages set state=case when state='computed_with_issues' then 'committed_with_issues' else 'committed' end")
                    # Archive any stale legacy *_ERROR.xlsx from older versions; V168+ no longer emits *_ERROR.xlsx.
                    try:
                        from .excel import error_excel_path
                        prev_excel = error_excel_path(self.output)
                        if prev_excel.is_file():
                            history_dir = cache / 'History' / owner
                            history_dir.mkdir(parents=True, exist_ok=True)
                            try:
                                archive_file(prev_excel, history_dir / prev_excel.name, self.stop)
                                prev_excel.unlink(missing_ok=True)
                            except OSError:
                                pass
                    except Exception:
                        pass
                    oas_saved_suffix = '' if self.no_layout_output else '（最终 OAS 已成功保存）'
                    comp_excel = None
                    try:
                        comp_excel = publish_compensation_xlsx(
                            self.output, report_xlsx_source, report_source, self.stop,
                            cache=cache, owner=owner, log=self.note,
                        )
                    except Exception as exc:
                        self.note(f'自动导出方案二补偿 Excel 失败{oas_saved_suffix}：{exc}', 'WARNING')
                    self.phase('正在输出良率报表与芯片失效检查 Map', stage_fraction=0.75)
                    panel_reports = None
                    try:
                        from .panel_reports import export_panel_reports
                        panel_reports = export_panel_reports(
                            ledger, self.output, project_path=self.project,
                            archive_dir=cache / 'History' / owner, stop=self.stop, log=self.note,
                        )
                    except Exception as exc:
                        if self.no_layout_output:
                            raise
                        self.note(f'自动导出良率报表/芯片失效检查 Map 失败{oas_saved_suffix}：{exc}', 'WARNING')
                    finished = True
                    map_image_path = ''
                    if self.save_final_map:
                        self.phase('正在保存高清最终状态 Map 截图', stage_fraction=0.85)
                        try:
                            from .map_snapshot import export_final_map_image
                            written_map = export_final_map_image(
                                ledger,
                                self.output,
                                theory_coords_path=str(self.theory_coords or ''),
                                min_width_um=self.min_width_um,
                                min_spacing_um=self.min_spacing_um,
                                spec1_packages=spec1_count,
                                stop=self.stop,
                                log=self.note,
                            )
                            map_image_path = str(written_map) if written_map is not None else ''
                        except InterruptedError:
                            self.note(f'收到停止信号，已跳过最终状态 Map 截图保存{oas_saved_suffix}', 'WARNING')
                        except Exception as exc:
                            self.note(f'自动保存最终状态 Map 截图失败{oas_saved_suffix}：{exc}', 'WARNING')
                    else:
                        from .map_snapshot import archive_stale_final_map_image
                        archive_stale_final_map_image(
                            self.output, cache / 'History' / owner, stop=self.stop, log=self.note,
                        )
                    self.phase('正在提交任务账本与汇总统计', stage_fraction=0.95)
                    for key_name, value in dict(
                        state='completed', failed_packages=eff_failed, issue_packages=eff_errors,
                        effective_error_packages=eff_errors, effective_failed_packages=eff_failed,
                        spec1_packages=spec1_count,
                        error_rectangles=rectangles, error2_rectangles=edge_rectangles,
                        nominal_packages=nominal_count, skip_drc_packages=skipped_count, elapsed_seconds=self._current_elapsed(),
                    ).items():
                        ledger.set(key_name, value)
                    ledger.set('layer_native_output', dict(
                        output='' if self.no_layout_output else str(self.output),
                        no_layout_output=bool(self.no_layout_output),
                        compensation_report=str(report), output_mode='per_layer_cells',
                        compensation_excel=str(comp_excel) if comp_excel is not None else '',
                        error_excel='',
                        error_excel_rows=0,
                        unmeasured_original_packages=unmeasured_added_count,
                        injected_common_layers=injected_common_layers,
                        mark_cell=str(mark_stats.get('cell_name') or ''),
                        mark_count=int(mark_stats.get('mark_count', 0) or 0),
                        mark_sub_cells=int(mark_stats.get('sub_cell_count', 0) or 0),
                        mark_layer_key=str(mark_stats.get('layer_key') or ''),
                        mark_layer_name=str(mark_stats.get('layer_name') or ''),
                        yield_excel=panel_reports['yield_excel'] if panel_reports is not None else '',
                        txt_maps=panel_reports['txt_maps'] if panel_reports is not None else [],
                        map_image=map_image_path,
                    ))
                    stats = ledger.completion_counts()
                    from .storage import completion_text
                    self.note('完成报告\n' + completion_text(stats))
                    if comp_excel is not None:
                        self.note(f'方案二补偿报告 Excel 已输出：{comp_excel}')
                    if panel_reports is not None:
                        self.note(f'良率报表已输出：{panel_reports["yield_excel"]}；芯片失效检查 Map {len(panel_reports["txt_maps"])} 份')
                    if map_image_path:
                        self.note(f'最终状态 Map 截图已保存：{map_image_path}')
                    self.set_stage(
                        6,
                        '本轮任务完成',
                        (f'共 {total} 封装 · 仅输出良率报表与失效分布（未输出图纸）' if self.no_layout_output
                         else f'共 {total} 封装 · 整板图纸已保存'),
                        stage_fraction=1.0,
                    )
                    self.progress(dict(
                        current=total, total=total, package_count=True, published=True,
                        failed_packages=eff_failed, error_packages=eff_errors,
                        spec1_packages=spec1_count, show_spec1=self._ws_spec1,
                        min_width_um=self.min_width_um, min_spacing_um=self.min_spacing_um,
                        elapsed_seconds=self._current_elapsed(),
                        text=f'已完成 {total} / {total}',
                        stage=self._stage_prefix(),
                    ))
                    return dict(
                        state='completed',
                        output='' if self.no_layout_output else str(self.output),
                        no_layout_output=bool(self.no_layout_output),
                        chip_summary=stats,
                        failed_packages=eff_failed, issue_packages=eff_errors, spec1_packages=spec1_count,
                        unmeasured_original_packages=unmeasured_added_count,
                        injected_common_layers=injected_common_layers,
                        mark_cell=str(mark_stats.get('cell_name') or ''),
                        mark_count=int(mark_stats.get('mark_count', 0) or 0),
                        mark_sub_cells=int(mark_stats.get('sub_cell_count', 0) or 0),
                        mark_layer_key=str(mark_stats.get('layer_key') or ''),
                        mark_layer_name=str(mark_stats.get('layer_name') or ''),
                        error_rectangles=rectangles, error2_rectangles=edge_rectangles,
                        min_width_um=self.min_width_um, min_spacing_um=self.min_spacing_um,
                        compensation_report=str(report), output_mode='per_layer_cells',
                        compensation_excel=str(comp_excel) if comp_excel is not None else '',
                        error_excel='',
                        yield_excel=panel_reports['yield_excel'] if panel_reports is not None else '',
                        txt_maps=panel_reports['txt_maps'] if panel_reports is not None else [],
                        map_image=map_image_path,
                    )
            finally:
                if self.no_layout_output:
                    from die_shift_studio.worker_health import safe_rmtree
                    safe_rmtree(directory, ignore_errors=True)
                try:
                    ledger.set('elapsed_seconds', self._current_elapsed())
                except Exception:
                    pass
                if not finished:
                    try:
                        with ledger.db:
                            ledger.db.execute("update packages set state='pending' where state='running'")
                    except Exception:
                        pass
                    ledger.set('state', 'interrupted' if self.stop.is_set() else 'error')


class LocalThresholds:
    """Place requested bypasses for an older external per-layer service."""
    def __init__(self, project, directory, info, stop):
        from .rigid_backend import load_config, project_info
        from .measurements import nominal_geometry
        self.project, self.directory, self.stop = project, directory, stop
        self.settings, self.doc, self.base = load_config(project)
        self.identity = project_info(project)
        if (Path(info['source']).resolve() != Path(self.doc.path).resolve()
                or nominal_geometry(info) != nominal_geometry(self.identity)):
            raise ValueError('分层工程与服务的图纸或芯片中心不一致，请重新载入同一工程')
        self.source_hash = self.identity['source_sha256']
        self.project_hash = sha256(project, stop)
        self.rows = []
        self.specs = None

    def calculate(self, payload):
        from dataclasses import asdict
        from .rigid_engine.core import Pose
        from .rigid_engine.dual import prepare, solve_dual
        from .rigid_backend import _pose_config
        nominal = payload.get('use_nominal', False)
        if nominal:
            poses = {name: Pose(disabled=p.disabled) for name, p in self.base.bodies.items()}
        else:
            cfg = _pose_config(payload, (self.settings, self.doc, self.base))
            if self.specs is None:
                self.specs = prepare(self.doc, self.base)
            def check():
                if self.stop.is_set():
                    raise InterruptedError('已停止分层求解')
            poses = solve_dual(self.doc, cfg, prepared=self.specs, cancel_check=check)['poses']
        return dict(cell=payload['cell'], position_um=payload['position_um'], input_dies=payload['dies'],
                    poses={k: asdict(v) for k,v in poses.items()}, output_mode='per_layer_cells',
                    feasible=None, bad_ports=None, bad_edges=None, failed_packages=0, error_rectangles=0, error2_rectangles=0,
                    use_nominal=nominal, skip_drc=not nominal, fixed_rdl_drc_checked=False, drc_passed=None)

    def combine(self, receipt, template):
        import csv
        import gdstk
        import math
        from shapely.geometry import Polygon, Point
        from .rigid_engine.core import center
        from .rigid_engine.dual import origins
        from .rigid_backend import _pose_config

        cfg = self.base
        if receipt:
            lib = gdstk.read_oas(receipt['path'])
            panel, = lib.top_level()
            if not math.isclose(lib.unit, 1e-6) or not math.isclose(lib.precision, self.doc.grid_um*1e-6):
                raise ValueError('外部整板与源图纸单位或格点不同，无法安全合并，请升级分层服务')
        else:
            lib = gdstk.Library(unit=1e-6, precision=self.doc.grid_um*1e-6)
            panel = lib.new_cell('TopCell')
            if template:
                source = (gdstk.read_gds if Path(template).suffix.lower()=='.gds' else gdstk.read_oas)(template)
                lib.layer_names = source.layer_names
                for i, cell in enumerate(source.cells):
                    cell.name = f'RDA_TEMPLATE_{i}'
                lib.add(*source.cells)
                for cell in source.top_level():
                    panel.add(gdstk.Reference(cell, magnification=source.unit/lib.unit))

        source = gdstk.read_gds(self.doc.path, unit=1e-6)
        top = next(c for c in source.top_level() if c.name == self.doc.top_name)
        dies = self.doc.dies(cfg.die_layer)
        bodies = {key: name for name,key in {**cfg.rdl_layers, **cfg.via_layers}.items()}
        origin = self.doc.frame(cfg.pkg_layer).bounds[:2]
        board = origins(self.doc, cfg)['board']
        groups = {}
        names = {c.name for c in lib.cells}
        def new_cell(name):
            if name in names:
                raise ValueError(f'合并分层图形时 Cell 名称冲突：{name}，请检查模板或服务输出')
            names.add(name)
            return lib.new_cell(name)
        for items, is_text in ((top.get_polygons(),False),(top.get_labels(),True)):
            for shape in items:
                key = (shape.layer, shape.texttype if is_text else shape.datatype)
                body = bodies.get(key)
                pivot = board
                if key in (cfg.die_layer, cfg.v0_layer):
                    geom = Point(shape.origin) if is_text else Polygon(shape.points)
                    owners = [i for i, die in enumerate(dies) if die.buffer(1e-7).covers(geom)]
                    if len(owners) != 1:
                        raise ValueError('分层输出中的芯片或过孔归属不唯一，请检查芯片边框及层映射')
                    body = owners[0]
                    pivot = center(dies[body])
                group = (key, body)
                if group not in groups:
                    groups[group] = (new_cell(f'RDA_LAYER_{len(groups)}'), pivot)
                if is_text:
                    shape.origin = tuple(x-y for x,y in zip(shape.origin,pivot))
                else:
                    shape.translate(-pivot[0], -pivot[1])
                groups[group][0].add(shape)

        report = self.directory/'combined.csv'
        direction = -1 if self.settings.get('input_angle_direction','ccw') == 'ccw' else 1
        fields = ['cell','panel_x_um','panel_y_um','status','body','dx_um','dy_um','rotation_deg_input_convention']
        with report.open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.writer(stream)
            if receipt:
                with open(receipt['compensation_report'], encoding='utf-8-sig', newline='') as src:
                    reader = csv.reader(src)
                    header = next(reader)
                    additional = [key for key in fields if key not in header]
                    header.extend(additional)
                    writer.writerow(header)
                    writer.writerows(row + [''] * len(additional) for row in reader)
            else:
                header = fields
                writer.writerow(header)
            for seq, result in sorted(self.rows):
                if self.stop.is_set():
                    raise InterruptedError('已停止合并分层图纸')
                cell = new_cell(result['cell'])
                posed = _pose_config({'dies':result['input_dies']}, (self.settings,self.doc,cfg))
                for (_,body), (layer,pivot) in groups.items():
                    dx = dy = angle = 0.
                    if not result['use_nominal']:
                        if isinstance(body,int):
                            pose = posed.main_pose if body == cfg.main_index else posed.sub_pose
                            dx,dy,angle = pose.dx,pose.dy,pose.angle
                        elif body in result['poses']:
                            pose = result['poses'][body]
                            dx,dy,angle = pose['dx'],pose['dy'],pose['angle']
                    cell.add(gdstk.Reference(layer, (pivot[0]-origin[0]+dx,pivot[1]-origin[1]+dy),
                                             rotation=-math.radians(angle)))
                panel.add(gdstk.Reference(cell, result['position_um']))
                for body, pose in result['poses'].items():
                    values = dict(cell=result['cell'],package=result['cell'],seq=seq,body=body,layer=body,
                                  status='NOMINAL' if result['use_nominal'] else 'UNCHECKED',
                                  dx_um=pose['dx'],dy_um=pose['dy'],angle_deg=direction*pose['angle'],
                                  rotation_deg_input_convention=direction*pose['angle'],
                                  panel_x_um=result['position_um'][0],panel_y_um=result['position_um'][1])
                    writer.writerow([values.get(key,'') for key in header])
        target = self.directory/'combined.oas'
        lib.write_oas(target, compression_level=3, detect_rectangles=True, detect_trapezoids=False, validation=None)
        if not target.is_file() or target.stat().st_size <= 0:
            raise ValueError('合并后的分层 OAS 文件缺失或为空，旧图纸保留，请检查磁盘')
        if sha256(self.doc.path,self.stop)!=self.source_hash or sha256(self.project,self.stop)!=self.project_hash:
            raise ValueError('分层工程或原图已改变，请重新创建任务')
        return target, report
