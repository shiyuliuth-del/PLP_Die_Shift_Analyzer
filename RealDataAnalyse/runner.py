"""Transactional batch orchestration with durable geometry checkpoints."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import closing, nullcontext
import gc
import json
import logging
import math
import os
import shutil
import sys
import hashlib
from pathlib import Path
import threading
import time
import uuid

from die_shift_studio.worker_health import (
    PoolWatch, bootstrap_spawn_worker, clear_pyinstaller_reset_env, init_spawn_worker,
    is_memory_low, register_pool, safe_rmtree, stop_pool,
    terminate_process_tree, unregister_pool, wait_memory,
)
from .storage import (
    GlobalRunQueue, Ledger, Lease, archive_file, atomic_replace, completion_text, copy_and_sha256,
    default_queue_lock_path, dumps, file_matches, file_stamp, is_global_queue_disabled, is_lock_held, sha256,
)
from .transport import (
    BACKEND_DIE_SHIFT, BACKEND_DIE_WARP, BatchPoller, Transport, RemoteError, normalize_backend, stop_reason,
)

from .layer_def_common import (
    extract_required_via_route_layers,
    has_likely_missing_via_route_layers,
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
from .pose_bin import (
    is_pose_bin_active,
    normalize_pose_bin_limits,
    quantize_package_poses,
)
from .ws_policy import (
    build_original_cell_in_library,
    evaluate_package_ws,
    is_spec1_strategy,
    is_ws_gate_enabled,
    normalize_ws_gate,
    receipt_has_required_ws,
    ws_gate_config_entry,
    ws_gate_needs_per_package_ws,
    ws_gate_search_limits,
)

DEFAULT_SHARD_LIMIT = 512


def nominal_limits(values):
    if (not isinstance(values,(tuple,list)) or len(values)!=3
            or any(type(value) not in (int,float) or not 0<=value<=limit
                   for value,limit in zip(values,(1e9,1e9,360)))):
        raise ValueError('原图直出阈值须为非负的X/Y偏移量和旋转角度')
    return list(values)


def apply_thresholds(payload, bypass_limits, skip_drc_limits, production):
    payload.pop('use_nominal', None)
    payload.pop('skip_drc', None)
    measured_max = payload.pop('measured_max', None)
    use_nominal = skip_drc = False
    if bypass_limits or skip_drc_limits:
        if measured_max is None:
            if production:
                raise ValueError('实测偏移摘要缺失，请重新创建任务')
            measured_max = [max(abs(pose[key]) for pose in payload['dies'])
                            for key in ('dx_um', 'dy_um', 'angle_deg')]
        if (not isinstance(measured_max,list) or len(measured_max)!=3
                or any(type(v) not in (int,float) or v<0 or not math.isfinite(v) for v in measured_max)):
            raise ValueError('实测偏移摘要无效，请重新创建任务')
        use_nominal = bool(bypass_limits) and all(value < limit for value, limit in zip(measured_max, bypass_limits))
        skip_drc = not use_nominal and bool(skip_drc_limits) and all(
            value < limit for value, limit in zip(measured_max, skip_drc_limits))
        if use_nominal:
            payload['use_nominal'] = True
        elif skip_drc:
            payload['skip_drc'] = True
    return use_nominal, skip_drc


COUNT_FIELDS = (
    'issue_packages', 'error_rectangles', 'error2_rectangles',
    'failed_packages', 'nominal_packages',
    'effective_error_packages', 'effective_failed_packages', 'spec1_packages',
)


class _BatchAbort(threading.Event):
    """Internal batch-abort signal carrying the real failure reason (never mislabeled as user stop)."""
    def __init__(self):
        super().__init__()
        self.reason = ''
        self._lock = threading.Lock()

    def trigger(self, reason):
        with self._lock:
            if not self.reason:
                self.reason = reason
            self.set()


class _BackgroundPolisher:
    """Overlap OAS boundary/via/common-geometry polishing in background processes while compute runs."""
    def __init__(self, runner):
        self.runner = runner
        self.ctx = None
        self.cancel = None
        self.heartbeat = None
        self.pool = None
        self.lanes = 1
        self.pending = {}
        self.watch = PoolWatch(label='后台图纸整理进程')
        self.submitted = set()
        self.disabled = False

    def _ensure_pool(self, largest_bytes):
        if self.disabled:
            return False
        if self.pool is not None:
            return True
        from concurrent.futures import ProcessPoolExecutor
        import multiprocessing
        from die_shift_studio.resources import resource_profile
        from .result_geometry import initialize_rewrite

        if not self.runner._global_queue_disabled() and is_lock_held(default_queue_lock_path('finalize')):
            # Another RealDataAnalyse instance is finalizing/saving OAS; defer polishing to Stage 5.
            return False
        profile = resource_profile()
        per_worker = max(192, math.ceil(largest_bytes * 20 / 1024**2))
        avail = profile['available_memory_mb']
        if self.runner.memory_mb:
            avail = min(avail, self.runner.memory_mb)
        if avail < max(1024, per_worker * 2):
            return False
        cpu_target = max(1, min(4, profile['cpu'] // 3)) if profile['cpu'] >= 6 else 1
        mem_target = max(1, (avail - 768) // per_worker)
        bg_lanes = max(1, min(cpu_target, mem_target))
        if self.runner.workers:
            bg_lanes = min(bg_lanes, max(1, self.runner.workers))
        try:
            clear_pyinstaller_reset_env()
            self.ctx = multiprocessing.get_context('spawn')
            self.cancel = self.ctx.Event()
            self.heartbeat = self.ctx.Value('q', 0)
            self.watch.heartbeat = self.heartbeat
            self.watch.reset()
            self.lanes = bg_lanes
            self.pool = register_pool(ProcessPoolExecutor(
                bg_lanes,
                mp_context=self.ctx,
                initializer=bootstrap_spawn_worker,
                initargs=('RealDataAnalyse.result_geometry', 'initialize_rewrite', (self.cancel, self.heartbeat)),
            ))
            self.runner.note(f'已启动后台进程（{bg_lanes} 路），在批量计算期间并行优化已封存 OAS 段')
            return True
        except Exception as exc:
            self.disabled = True
            self.runner.note(f'后台图纸整理进程启动受限，将在计算完成后统一整理：{exc}', 'WARNING')
            return False

    def submit(self, index, segment, *, multi_segment=True):
        if (self.disabled or not self.runner.result_options or 'optimize' not in segment
                or index in self.submitted or segment.get('optimized_sha256')):
            return
        if is_memory_low(768):
            # Preserve RAM headroom for active compute; Stage 5 will polish once RAM frees up.
            return
        from .result_geometry import rewrite_shard
        args = self.runner._polish_args(segment, multi_segment=multi_segment)
        try:
            size = args[0].stat().st_size
        except OSError:
            return
        if not self._ensure_pool(size):
            return
        try:
            future = self.pool.submit(rewrite_shard, *args)
        except Exception as exc:
            self.disabled = True
            self.runner.note(f'后台图纸整理提交失败，将在计算完成后统一整理：{exc}', 'WARNING')
            self.close(cancel=True)
            return
        if not self.pending:
            self.watch.reset()
        self.pending[future] = (index, args[1])
        self.submitted.add(index)

    def _finish_future(self, future, segments):
        index, target = self.pending.pop(future)
        ws_res = future.result()
        self.watch.reset()
        if isinstance(ws_res, tuple) and len(ws_res) >= 2:
            self.runner._apply_ws_update(ws_res[0], ws_res[1])
            if len(ws_res) >= 3 and isinstance(ws_res[2], dict) and ws_res[2]:
                self.runner._apply_per_package_ws(ws_res[2])
        if not target.is_file() or target.stat().st_size <= 0:
            raise ValueError('后台整理后 OAS 文件缺失或为空')
        digest = file_stamp(target)
        if index < len(segments):
            segments[index]['optimized_sha256'] = digest
            self.runner._remember_digest(target, digest)
            self.runner.ledger.set('sealed_segments', segments)
            done_cnt = sum(1 for seg in segments if seg.get('optimized_sha256'))
            self.runner.note(f'后台图纸整理完成：第 {index + 1} 段已保存（累计 {done_cnt}/{len(segments)} 段）')

    def collect_ready(self, segments, *, block=False, report_phase=False):
        if not self.pending:
            return
        try:
            if block:
                while self.pending:
                    self.runner.check_publication_stop()
                    done = wait(self.pending, timeout=.25, return_when=FIRST_COMPLETED).done
                    if not done:
                        self.watch.check(self.pool, self.runner.phase)
                    for future in done:
                        self._finish_future(future, segments)
                        self.runner._advance_join(segments)
                        if report_phase:
                            done_cnt = sum(1 for seg in segments if seg.get('optimized_sha256'))
                            self.runner.phase(
                                f'等待批中后台整理 · 已完成 {done_cnt}/{len(segments)} 段',
                                stage_fraction=done_cnt / max(1, len(segments)),
                            )
            else:
                if not any(f.done() for f in self.pending):
                    self.watch.check(self.pool, self.runner.phase)
                for future in [f for f in list(self.pending) if f.done()]:
                    self._finish_future(future, segments)
                    self.runner._advance_join(segments)
        except InterruptedError:
            self.close(cancel=True)
            raise
        except Exception as exc:
            self.disabled = True
            self.runner.note(f'后台图纸整理已回退至批后统一整理：{exc}', 'WARNING')
            self.close(cancel=True)

    def close(self, *, cancel=False):
        if cancel and self.cancel is not None:
            self.cancel.set()
        if self.pool is not None:
            pool = self.pool
            self.pool = None
            try:
                if cancel and self.pending:
                    stop_pool(pool)
                else:
                    unregister_pool(pool)
                    pool.shutdown(wait=True, cancel_futures=cancel)
            except Exception:
                stop_pool(pool)
        self.pending.clear()


class Runner:
    def __new__(cls,*args,**kwargs):
        if cls is Runner and normalize_backend(kwargs.get('backend')) == 'LayerCompensation':
            from .layer_runner import LayerRunner
            from inspect import signature
            bound = signature(cls.__init__).bind(None,*args,**kwargs)
            bound.apply_defaults()
            values = dict(bound.arguments);values.pop('self')
            return LayerRunner(**values)
        return super().__new__(cls)

    def __init__(self, database, endpoint, project, output, workers=0, memory_mb=0,
                 retries=3, timeout=0, stop=None, progress=lambda _: None, transport=None, trace=None, template=None,
                 expected_template_sha256=None, bypass_limits=(0,0,0), skip_drc_limits=(0,0,0),
                 pose_bin_limits=(0,0,0), on_launch=None,
                 create_cells=True, compress_output=None, backend='DieShiftAnalyze', app_dir=None, result_options=None,
                 templates=None, omit_error_packages=False, ws_gate=None, theory_coords=None,
                 track_running_state=False, layer_definition=None, save_final_map=True,
                 marks=None, mark_arc_points=None, no_layout_output=None, no_global_queue=None):
        backend = normalize_backend(backend)
        self.database = Path(database).resolve()
        self.output = Path(output).absolute()
        if self.output.suffix.lower() != '.oas' or self.output.is_symlink():
            raise ValueError('输出必须为普通 .oas 文件')
        self.output = self.output.resolve()
        self.project = str(Path(project).resolve())
        proj_parent = Path(self.project).parent
        from die_shift_studio.jobs import measured_workspace
        ws_dir = measured_workspace(self.project).resolve()
        managed_roots = {proj_parent, ws_dir}
        if self.database.parent.name.lower() == 'tasks':
            managed_roots.add(self.database.parent.parent)
        self.managed_output = (
            self.output.parent.name.lower() == 'output'
            and self.output.parent.parent in managed_roots
        )
        self.cache = self.output.parent.parent / 'Cache' if self.managed_output else ws_dir / 'Cache'
        self.templates = []
        self.template = None
        self.template_sha256 = expected_template_sha256 if isinstance(expected_template_sha256, str) else None
        self.expected_template_digests = (
            {str(Path(k).resolve()): v for k, v in expected_template_sha256.items()}
            if isinstance(expected_template_sha256, dict) else {}
        )
        self.template_digests = {}
        self.backend_template = None
        self.backend_template_sha256 = None
        self._warp_template = None
        self._post_merge_templates = False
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
                from die_shift_studio.jobs import REALDATA_DIRECTORY
                from .projects import template_files
                root = self.output.parent.parent if self.managed_output else Path(self.project).parent
                if self.managed_output and root.name == REALDATA_DIRECTORY and root != Path(self.project).parent:
                    root = root.parent
                resolved = template_files(root, raw_templates)
                for tpath in resolved:
                    if Path(tpath) == self.output:
                        raise ValueError('输出不得覆盖模板图纸')
                self.templates = [str(p) for p in resolved]
                if len(self.templates) == 1:
                    self.template = self.templates[0]
                elif len(self.templates) > 1:
                    self._post_merge_templates = True
        self.endpoint = str(Path(endpoint).resolve())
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
        limits = nominal_limits(bypass_limits)
        self.bypass_limits = limits if all(limits) else None
        limits = nominal_limits(skip_drc_limits)
        self.skip_drc_limits = limits if all(limits) else None
        pb_limits = normalize_pose_bin_limits(pose_bin_limits)
        self.pose_bin_limits = pb_limits if is_pose_bin_active(pb_limits) else None
        if type(create_cells) is not bool:
            raise ValueError('结果自动建Cell须为布尔值')
        self.create_cells = create_cells
        if type(omit_error_packages) is not bool:
            raise ValueError('不输出失效封装须为布尔值')
        self.omit_error_packages = omit_error_packages
        self.ws_gate = normalize_ws_gate(ws_gate)
        self._ws_spec1 = is_spec1_strategy(self.ws_gate)
        self._ws_gate_limits = ws_gate_search_limits(self.ws_gate)
        if compress_output is not None and type(compress_output) is not bool:
            raise ValueError('结果图纸压缩须为布尔值')
        self.compress_output = compress_output
        from .result_geometry import settings
        self.result_options = settings(**(result_options or {})) if compress_output else None
        self.on_launch = on_launch
        self.stop = stop if stop is not None else threading.Event()
        self.progress = progress
        self.transport = transport or Transport(endpoint, timeout=min(15, timeout) if timeout else 15, trace=trace,
                                                backend=backend, app_dir=app_dir,
                                                workers=self.workers, memory_mb=self.memory_mb)
        if isinstance(self.transport, Transport):
            if self.workers:
                self.transport.workers = min(self.transport.workers, self.workers) if self.transport.workers else self.workers
            if self.memory_mb:
                self.transport.memory_mb = min(self.transport.memory_mb, self.memory_mb) if self.transport.memory_mb else self.memory_mb
        self._is_diewarp = getattr(self.transport, 'backend', backend) == BACKEND_DIE_WARP
        self._needs_post_package_cells = bool(
            self.omit_error_packages or self._ws_spec1 or self.pose_bin_limits
        )
        self._local_bypass_seqs = set()
        self._has_legacy_backend_bypass = False
        self._bin_rep_for_seq = {}
        self._bin_members_by_rep = {}
        self._bin_meta_by_rep = {}
        self._bin_follower_seqs = set()
        self._pose_bin_stats = None
        self._needs_package_cells = bool(
            self._needs_post_package_cells
            or (ws_gate_needs_per_package_ws(self.ws_gate) and (
                self._is_diewarp or getattr(self.transport, 'backend', backend) != BACKEND_DIE_SHIFT
            ))
        )
        self.backend_cells = self.create_cells or bool(self.result_options) or self._needs_package_cells
        self._is_supplement = False
        self._supplement_meta = None
        self._has_scheme2_base = False
        self._rigid_base_enabled = False
        self._rigid_base_geom = None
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
        out_root = self.output.parent.parent if self.managed_output else proj_parent
        if self.managed_output and out_root.name == REALDATA_DIRECTORY:
            out_root = out_root.parent
        self._project_root = out_root if out_root.is_dir() else proj_parent
        self._layer_definition, self._layer_def_source = resolve_layer_definition(
            self.project,
            explicit_layer_def=layer_definition,
            project_root=self._project_root,
        )
        self._required_via_route_layers = extract_required_via_route_layers(self._layer_definition)
        self._join_used_fast_level = False
        self.ledger = None
        self.total = 0
        self.completed_count = 0
        self.sealed_count = 0
        self.failed_count = 0
        self.error_count = 0
        self.spec1_count = 0
        self._track_running_state = track_running_state
        self.min_width_um = None
        self.min_spacing_um = None
        self._verified_digests = {}
        self._pending_seals = []
        self._ws_executor = None
        self._ws_futures = []
        self._ws_lock = threading.Lock()
        self._elapsed_base = 0.0
        self._run_started = None
        self._stage = (1, 8, '核对配置与输入')

    TOTAL_STAGES = 8

    def _global_queue_disabled(self):
        return is_global_queue_disabled(self._no_global_queue_explicit)

    def _stage_impact(self):
        idx = self._stage[0]
        if idx <= 2:
            return '当前尚未提交任何新输出，旧输出图纸与已封存进度均保持原样未受影响。'
        if idx <= 4:
            return '当前批次未提交；此前已封存分段与旧输出图纸均已完整保留，排查后可直接继续续算。'
        if idx <= 6:
            return '全部封装已封存未丢失，旧输出图纸未覆盖；修复问题后可直接继续完成整理与合图保存。'
        if idx == 7:
            return '已校验的暂存最终图纸与旧输出图纸均已保护；解除文件占用后可直接继续完成最终发布。'
        return '任务未全部完成，旧输出图纸已保护。'

    def _update_ws(self, width_um, spacing_um):
        changed = False
        if isinstance(width_um, (int, float)) and not isinstance(width_um, bool) and math.isfinite(width_um) and width_um >= 0:
            val = float(width_um)
            if self.min_width_um is None or val < self.min_width_um:
                self.min_width_um = val
                changed = True
        if isinstance(spacing_um, (int, float)) and not isinstance(spacing_um, bool) and math.isfinite(spacing_um) and spacing_um >= 0:
            val = float(spacing_um)
            if self.min_spacing_um is None or val < self.min_spacing_um:
                self.min_spacing_um = val
                changed = True
        return changed

    def _current_ws(self):
        with self._ws_lock:
            return self.min_width_um, self.min_spacing_um

    def _apply_ws_update(self, width_um, spacing_um):
        with self._ws_lock:
            changed = self._update_ws(width_um, spacing_um)
            mw, ms = self.min_width_um, self.min_spacing_um
        if changed and self.ledger is not None:
            self.ledger.set('min_ws', [mw, ms])
            self.report_packages(self.completed_count, self.failed_count, self.error_count, spec1_packages=self.spec1_count)

    def _sync_effective_counts_from_ledger(self):
        """Recompute exact deduplicated (ERROR, FAIL, Spec1) counts directly from SQLite packages."""
        if self.ledger is None:
            return self.error_count, self.failed_count, self.spec1_count
        from .excel import ERROR_FILTER_WHERE, FAIL_FILTER_WHERE, SPEC1_FILTER_WHERE
        err_cnt = self.ledger.db.execute(f'select count(*) from packages where {ERROR_FILTER_WHERE}').fetchone()[0]
        fail_cnt = self.ledger.db.execute(f'select count(*) from packages where {FAIL_FILTER_WHERE}').fetchone()[0]
        spec1_cnt = self.ledger.db.execute(f'select count(*) from packages where {SPEC1_FILTER_WHERE}').fetchone()[0]
        err_cnt = max(fail_cnt, err_cnt)
        self.ledger.set('effective_error_packages', err_cnt)
        self.ledger.set('effective_failed_packages', fail_cnt)
        self.ledger.set('spec1_packages', spec1_cnt)
        self.ledger.set('display_progress', [self.completed_count, fail_cnt])
        return err_cnt, fail_cnt, spec1_cnt

    def _apply_per_package_ws(self, per_pkg_ws):
        """Apply shard-measured per-package W/S against ws_gate idempotently (for backends omitting receipt W/S)."""
        if not per_pkg_ws or not is_ws_gate_enabled(self.ws_gate) or self.ledger is None:
            return
        updates = []
        spec1_hits = 0
        primary_hits = 0
        for cell_name, pair in per_pkg_ws.items():
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                continue
            mw, ms = pair
            row = self.ledger.db.execute(
                'select seq, state, result from packages where cell=?', (cell_name,)
            ).fetchone()
            if row is None or not row[2]:
                continue
            seq, state, raw_res = row
            try:
                receipt = json.loads(raw_res)
            except (TypeError, ValueError):
                continue
            if not isinstance(receipt, dict):
                continue
            target_seqs = [seq]
            if seq in self._bin_members_by_rep:
                target_seqs = [m[0] for m in self._bin_members_by_rep[seq]]
            for t_seq in target_seqs:
                if t_seq == seq:
                    t_state, t_rec = state, receipt
                else:
                    frow = self.ledger.db.execute(
                        'select state, result from packages where seq=?', (t_seq,)
                    ).fetchone()
                    if frow is None or not frow[1]:
                        continue
                    t_state = frow[0]
                    try:
                        t_rec = json.loads(frow[1])
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(t_rec, dict):
                        continue
                ev = evaluate_package_ws(self.ws_gate, t_rec, min_width_um=mw, min_spacing_um=ms)
                if ev['spec1_violated']:
                    spec1_hits += 1
                elif ev['primary_violated']:
                    primary_hits += 1
                new_state = t_state
                if ev['is_error']:
                    new_state = {
                        'computed': 'computed_with_issues',
                        'sealing': 'sealing_with_issues',
                        'saved': 'saved_with_issues',
                        'committed': 'committed_with_issues',
                    }.get(t_state, t_state)
                updates.append((new_state, dumps(ev['receipt']), t_seq))
        if updates:
            with self.ledger.db:
                self.ledger.db.executemany('update packages set state=?, result=? where seq=?', updates)
            err_cnt, fail_cnt, spec1_cnt = self._sync_effective_counts_from_ledger()
            self.report_packages(self.completed_count, fail_cnt, err_cnt, spec1_packages=spec1_cnt)
            if spec1_hits or primary_hits:
                self.note(
                    f'线宽/线距卡控核验：本段检出超卡控阈值 {primary_hits + spec1_hits} 封装'
                    + (f'（其中超规格1将填充原始图形 {spec1_hits} 封装）' if spec1_hits else ''),
                    'WARNING',
                )

    def _measure_segment_ws_fallback(self, stage_path, rdl_layers=None):
        """Deduplicated, running-ceiling full-face RDL min W/S for external backends omitting W/S.

        Returns ``(ok, mw, ms, per_pkg)`` where ``ok`` is True ONLY when measurement ran cleanly
        without error or cancellation (so interrupted runs never mark ``ws_fallback_done=True``).
        """
        need_pkg = ws_gate_needs_per_package_ws(self.ws_gate)
        if self.stop.is_set():
            return (False, None, None, {})
        try:
            import gdstk
            from die_shift_studio.drc_ws import measure_layout_packages_ws
            if rdl_layers is None:
                from die_shift_studio.layer_roles import canonical_roles
                project_data = json.loads(Path(self.project).read_bytes())
                roles = canonical_roles(project_data.get('roles', {}), project_data.get('layer_motions'))
                rdl_layers = [tuple(map(int, k.split('/'))) for k, r in roles.items() if r in ('固定RDL', '运动RDL')]
            if not rdl_layers:
                return (True, None, None, {})
            lib = gdstk.read_oas(stage_path)
            cw, cs = self._current_ws()
            res = measure_layout_packages_ws(
                lib, rdl_layers, stop=self.stop, w_ceiling_um=cw, s_ceiling_um=cs,
                return_per_package=need_pkg, gate_limits=self._ws_gate_limits,
            )
            del lib
            if self.stop.is_set():
                return (False, None, None, {})
            mw, ms = res[0], res[1]
            per_pkg = res[2] if (need_pkg and len(res) >= 3 and isinstance(res[2], dict)) else {}
            with self._ws_lock:
                self._update_ws(mw, ms)
            return (True, mw, ms, per_pkg)
        except Exception:
            return (False, None, None, {})

    def _submit_ws_fallback(self, stage_path, rdl_layers, *, segment_index=None):
        """Queue non-blocking W/S fallback on a single-worker executor (bounded RAM + tight ceilings)."""
        if self._ws_executor is None:
            self._ws_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='rda-ws')
        fut = self._ws_executor.submit(self._measure_segment_ws_fallback, stage_path, rdl_layers)
        self._ws_futures.append((segment_index, fut))

    def _drain_ws_threads(self):
        items = list(self._ws_futures)
        self._ws_futures.clear()
        executor = self._ws_executor
        self._ws_executor = None
        per_pkg_merged = {}
        done_indices = []
        for seg_idx, fut in items:
            if self.stop.is_set():
                fut.cancel()
                continue
            while not fut.done():
                if self.stop.is_set():
                    fut.cancel()
                    break
                wait([fut], timeout=0.25)
            if self.stop.is_set() or fut.cancelled():
                continue
            try:
                res = fut.result()
                if isinstance(res, tuple) and len(res) == 4:
                    ok, _mw, _ms, per_pkg = res
                    if ok and not self.stop.is_set():
                        if isinstance(per_pkg, dict) and per_pkg:
                            per_pkg_merged.update(per_pkg)
                        if seg_idx is not None:
                            done_indices.append(seg_idx)
            except Exception:
                pass
        if executor is not None:
            try:
                executor.shutdown(wait=not self.stop.is_set(), cancel_futures=self.stop.is_set())
            except Exception:
                pass
        if per_pkg_merged and not self.stop.is_set():
            self._apply_per_package_ws(per_pkg_merged)
        if done_indices and self.ledger is not None and not self.stop.is_set():
            segments = self.ledger.get('sealed_segments', [])
            changed = False
            for idx in done_indices:
                if 0 <= idx < len(segments) and not segments[idx].get('ws_fallback_done'):
                    segments[idx]['ws_fallback_done'] = True
                    changed = True
            if changed:
                self.ledger.set('sealed_segments', segments)
        mw, ms = self._current_ws()
        if items and self.ledger is not None and not self.stop.is_set() and (mw is not None or ms is not None):
            self.ledger.set('min_ws', [mw, ms])
            self.report_packages(self.completed_count, self.failed_count, self.error_count, spec1_packages=self.spec1_count)

    def _ensure_ws_fallback_complete(self):
        """Guarantee any resumed un-scanned fallback segments are measured before final post-processing."""
        if self.ledger is None or not ws_gate_needs_per_package_ws(self.ws_gate):
            return
        segments = self.ledger.get('sealed_segments', [])
        changed = False
        per_pkg_merged = {}
        for seg in segments:
            if self.stop.is_set():
                raise InterruptedError('已停止线宽/线距卡控复核，已封存分段可继续复用')
            if 'optimize' in seg or seg.get('ws_fallback_done'):
                continue
            raw_layers = seg.get('ws_fallback_layers')
            if not raw_layers:
                continue
            layers = [tuple(pair) for pair in raw_layers]
            ok, _mw, _ms, per_pkg = self._measure_segment_ws_fallback(Path(seg['stage']), layers)
            if self.stop.is_set():
                raise InterruptedError('已停止线宽/线距卡控复核，已封存分段可继续复用')
            if not ok:
                raise RuntimeError('分段线宽/线距卡控复核失败，已保留封存分段供重试')
            if per_pkg:
                per_pkg_merged.update(per_pkg)
            seg['ws_fallback_done'] = True
            changed = True
        if per_pkg_merged:
            self._apply_per_package_ws(per_pkg_merged)
        if changed:
            self.ledger.set('sealed_segments', segments)
            mw, ms = self._current_ws()
            if mw is not None or ms is not None:
                self.ledger.set('min_ws', [mw, ms])
                self.report_packages(self.completed_count, self.failed_count, self.error_count, spec1_packages=self.spec1_count)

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
            completed=self.completed_count, sealed=self.sealed_count, total=self.total,
            min_width_um=self.min_width_um, min_spacing_um=self.min_spacing_um,
        ))

    def _stage_prefix(self):
        idx, total, title = self._stage
        return f'[{idx}/{total}] {title}'

    def _with_stage(self, message):
        text = str(message)
        if text.startswith('['):
            return text
        return f'{self._stage_prefix()} · {text}'

    def _current_elapsed(self):
        if self._run_started is None:
            return round(self._elapsed_base, 2)
        return round(self._elapsed_base + max(0.0, time.monotonic() - self._run_started), 2)

    def _remember_digest(self, path, digest):
        try:
            st = Path(path).stat()
            self._verified_digests[(str(Path(path).resolve()), st.st_size, st.st_mtime_ns)] = digest
        except OSError:
            pass

    def _cached_sha256(self, path):
        p = Path(path).resolve()
        try:
            st = p.stat()
            key = (str(p), st.st_size, st.st_mtime_ns)
            cached = self._verified_digests.get(key)
            if cached is not None:
                return cached
        except OSError:
            key = None
        digest = sha256(p, self.stop)
        if key is not None:
            self._verified_digests[key] = digest
        return digest

    def note(self, message, level='INFO'):
        tagged = self._with_stage(message)
        if self.ledger is not None:
            self.ledger.event(tagged, level)
        self.progress(tagged)

    def phase(self, message, *, stage_fraction=None):
        tagged = self._with_stage(message)
        if self.ledger is not None:
            self.ledger.event(tagged)
        payload = dict(
            phase=True, stage_index=self._stage[0], stage_total=self._stage[1], text=tagged,
            completed=self.completed_count, sealed=self.sealed_count, total=self.total,
            min_width_um=self.min_width_um, min_spacing_um=self.min_spacing_um,
        )
        if stage_fraction is not None:
            payload['stage_fraction'] = max(0.0, min(1.0, float(stage_fraction)))
        self.progress(payload)

    def report_packages(self, completed, failed_packages, error_packages=None, *, published=False, spec1_packages=None):
        # A replay replaces the failed temporary OAS. Its work catches up to
        # the previous attempt without adding the same packages twice.
        if completed >= self.completed_count:
            self.completed_count = completed
            self.failed_count = failed_packages
            self.error_count = max(failed_packages, error_packages if error_packages is not None else failed_packages)
            if spec1_packages is not None:
                self.spec1_count = int(spec1_packages)
        self.progress(dict(text=f'已完成 {self.completed_count} / {self.total}',
                           stage=self._stage_prefix(),
                           current=self.completed_count, sealed=self.sealed_count, total=self.total,
                           package_count=True, published=published,
                           failed_packages=self.failed_count, error_packages=self.error_count,
                           spec1_packages=self.spec1_count, show_spec1=self._ws_spec1,
                           min_width_um=self.min_width_um, min_spacing_um=self.min_spacing_um,
                           elapsed_seconds=self._current_elapsed()))

    def prepare(self):
        self.note('连接预演软件 · 核对工程与任务身份')
        t = self.transport
        try:
            info = t.request('info', stop=self.stop, retries=1)['result']
        except (OSError, EOFError, TimeoutError, json.JSONDecodeError):
            if t.alive():
                raise TimeoutError('服务仍存活但暂未响应，等待原实例恢复')
            from .transport import backend_display_name
            label = backend_display_name(getattr(t, 'backend', 'DieShiftAnalyze'))
            self.note(f'服务已退出，尝试启动 {label}', 'WARNING')
            self.progress(dict(backend_busy='starting', text=f'正在启动 {label}，请稍候…'))
            try:
                if isinstance(t, Transport):
                    t.endpoint.parent.mkdir(parents=True, exist_ok=True)
                    with Lease(str(t.endpoint) + '.startup'):
                        if self.stop.is_set():
                            raise InterruptedError(stop_reason(self.stop))
                        if not t.alive() and not t.find_starting(self.project):
                            t.launch(self.project)
                            if self.on_launch:
                                self.on_launch(t)
                else:
                    t.launch(self.project)
                info = {}
                if isinstance(t, Transport):
                    from .instances import prepare
                    info = prepare(t, self.project, self.stop, self.progress, self.timeout, self.on_launch,
                                   workers=self.workers, memory_mb=self.memory_mb)
                else:
                    info = t.wait_ready(self.stop, self.timeout)
            finally:
                self.progress(dict(backend_busy=None))
        if not info.get('ready'):
            if isinstance(t, Transport):
                from .instances import prepare
                info = prepare(t, self.project, self.stop, self.progress, self.timeout, self.on_launch,
                               workers=self.workers, memory_mb=self.memory_mb)
            else:
                info = t.wait_ready(self.stop, self.timeout)
        if Path(info.get('project') or '').resolve() != Path(self.project):
            raise ValueError('已打开的软件工程与本任务不符；请先用调试界面打开正确工程')
        identity = self._session_identity(info)
        if not identity:
            raise ValueError('可靠批量恢复需要V44或以上服务；旧版可用手动命令调试')
        self._is_diewarp = info.get('backend') == BACKEND_DIE_WARP
        if self._is_diewarp and ws_gate_needs_per_package_ws(self.ws_gate) and not self._needs_package_cells:
            self._needs_package_cells = True
            self.backend_cells = True
        if isinstance(t, Transport):
            from .transport import adopt_linked_backend
            adopt_linked_backend(t, info)
        if self._is_diewarp and self._has_scheme2_base:
            caps = info.get('capabilities') or {}
            if not caps.get('rigid_base_compensation'):
                raise ValueError(
                    '当前连接的 [方案三]DieWarpStudio 尚未接入方案二刚体基底补偿接口'
                    '（info.capabilities.rigid_base_compensation != true）。'
                    '请参考 docs/DIEWARP_SCHEME2_BASE_IPC.md 完成 DieWarpStudio 侧接入后重试，'
                    '或仅在 Excel 文件夹保留 *_ERROR.xlsx 以普通补充模式运行。'
                )
            self._rigid_base_enabled = True
            from .measurements import nominal_geometry
            geom = nominal_geometry(info)
            self._rigid_base_geom = (geom.get('board_bounds_um'), geom.get('centers_um'))
        if info['die_count'] != self.ledger.get('die_count'):
            raise ValueError('Excel DIE数量与冻结工程不符')
        nominal = self.ledger.get('nominal_geometry')
        if nominal:
            import math
            positions = [info['board_bounds_um'][:2], *(row['center_um'] for row in info['dies'])]
            expected = [nominal['board_origin_um'], *nominal['centers_um']]
            if len(expected) != len(positions) or any(math.dist(a, b) > 1e-6 for a, b in zip(expected, positions)):
                raise ValueError('冻结工程的芯片中心或封装原点与导入时不一致，请重新创建任务')
        old = self.ledger.get('session_identity')
        if old and old != identity:
            raise ValueError('工程几何、参数或软件版本已改变；禁止将旧任务混入新工程，请新建任务')
        source_path = info.get('source') or info.get('source_path') or ''
        if self._is_diewarp and source_path and Path(source_path).is_file():
            inputs = [sha256(path, self.stop) for path in (self.project, source_path)]
            if self.ledger.get('backend_input_sha256', inputs) != inputs:
                raise ValueError('DieWarpStudio 的工程或图纸已改变，不能继续旧批次')
            self.ledger.set('backend_input_sha256', inputs)
        if self.managed_output and source_path and Path(source_path).resolve().is_relative_to(self.output.parent):
            raise ValueError('服务图纸位于Output内，拒绝移动输入；请重新组织项目输入')
        if source_path and self.output == Path(source_path).resolve():
            raise ValueError('输出不得覆盖源图纸')
        self.ledger.set('session_identity', identity)
        self.ledger.set('server_info', info)
        if info.get('batch'):
            if info.get('batch_owner') != self.ledger.get('run_id'):
                raise ValueError('服务正在处理其他客户端的批次；不会取消该批次')
            self.note('接管本任务未封存的批次，安全取消后补算缺失封装', 'WARNING')
            self.cancel_owned()
        elif info.get('running'):
            sealing_tasks = set(info.get('sealing_tasks') or ())
            own_sealing_only = (
                bool(sealing_tasks)
                and info.get('sealing_owner') == self.ledger.get('run_id')
                and set(info['running']).issubset(sealing_tasks)
            )
            if not own_sealing_only:
                # After an abnormal stop, a previous cancellation may still be draining for a few seconds.
                until = time.monotonic() + 10
                while info.get('running') and not info.get('batch') and time.monotonic() < until:
                    if self.stop.wait(.25):
                        raise InterruptedError('用户停止')
                    info = t.request('info', stop=self.stop, retries=0)['result']
                    sealing_tasks = set(info.get('sealing_tasks') or ())
                    if (sealing_tasks and info.get('sealing_owner') == self.ledger.get('run_id')
                            and set(info['running']).issubset(sealing_tasks)):
                        break
                else:
                    if info.get('running'):
                        raise ValueError('服务有其他活动任务，请完成或手动取消后继续')
        return info

    def cancel_owned(self):
        t = self.transport
        info = t.request('info', retries=0)['result']
        owned_run = self.ledger.get('run_id')
        has_batch = bool(info.get('batch'))
        has_sealing = bool(info.get('sealing_tasks')) and info.get('sealing_owner') == owned_run
        if not has_batch and not has_sealing:
            return
        if has_batch and info.get('batch_owner') != owned_run:
            raise ValueError('不能取消其他客户端批次')
        t.request('compute.cancel', retries=1)
        until = time.monotonic() + (min(self.timeout, 120) if self.timeout else 120)
        while time.monotonic() < until:
            info = t.request('info', retries=0)['result']
            if not info.get('batch') and not info.get('running'):
                return
            time.sleep(.25)
        raise TimeoutError('取消仍未到安全点；任务保留，不能开启下一批')

    def _setup_rpc_timeout(self):
        """Return bounded IPC reply timeout for synchronous backend warm-up (session.prepare / batch.begin)."""
        base = max(15.0, float(getattr(self.transport, 'timeout', 15) or 15))
        if self.timeout and self.timeout > 0:
            return max(base, min(float(self.timeout), 300.0))
        return 300.0

    def batch_request(self, command, args, key, stop, *, timeout=None):
        # DieWarpStudio V11 does not deduplicate operations by request ID.
        # After a lost reply, recover the owned batch before issuing new work.
        extra = {'timeout': timeout} if (timeout is not None and isinstance(self.transport, Transport)) else {}
        if self._is_diewarp:
            return self.transport.request(command, args, request_id=key, stop=stop, retries=0, **extra)
        return self.transport.request(command, args, request_id=key, stop=stop, **extra)

    @staticmethod
    def _error_brief(exc):
        if isinstance(exc, RemoteError):
            resp = exc.response if isinstance(getattr(exc, 'response', None), dict) else {}
            raw_err = resp.get('error')
            err = raw_err if isinstance(raw_err, dict) else {}
            kind = err.get('type') or getattr(exc, 'kind', None) or 'RemoteError'
            raw_msg = (
                err.get('message')
                or (raw_err if isinstance(raw_err, str) else '')
                or resp.get('message')
                or resp.get('status')
                or ''
            )
            lines = [ln.strip() for ln in str(raw_msg).splitlines() if ln.strip()]
            msg = lines[0] if lines else ''
            return f'{kind}: {msg}' if msg else str(kind)
        lines = [ln.strip() for ln in str(exc).splitlines() if ln.strip()]
        text = lines[0] if lines else ''
        return f'{type(exc).__name__}: {text}' if text else type(exc).__name__

    @staticmethod
    def _is_memory_error(exc):
        if isinstance(exc, OSError) and (exc.errno in (11, 12) or getattr(exc, 'winerror', None) in (8, 14, 1450, 1455)):
            return True
        if isinstance(exc, (ConnectionError, EOFError, MemoryError)):
            return True
        if isinstance(exc, RemoteError):
            if exc.kind in ('MemoryError', 'BrokenProcessPool'):
                return True
            resp = exc.response if isinstance(getattr(exc, 'response', None), dict) else {}
            raw_err = resp.get('error')
            msg = str(raw_err.get('message') if isinstance(raw_err, dict) else (raw_err or '')).lower()
            if 'bad alloc' in msg or 'bad_alloc' in msg or 'memoryerror' in msg or 'out of memory' in msg:
                return True
        if isinstance(exc, RuntimeError):
            msg = str(exc).lower()
            if 'bad alloc' in msg or 'bad_alloc' in msg or 'out of memory' in msg:
                return True
        return False

    def _recycle_backend_if_safe(self, reason):
        """Gracefully recycle an idle backend process after a MemoryError/bad_alloc to release retained RSS."""
        t = self.transport
        if not isinstance(t, Transport):
            return False
        if not t.alive():
            self._configured_server = None
            return True
        t.endpoint.parent.mkdir(parents=True, exist_ok=True)
        try:
            with Lease(str(t.endpoint) + '.batch-run'):
                try:
                    info = t.request('info', stop=self.stop, retries=0)['result']
                except (OSError, EOFError, TimeoutError, json.JSONDecodeError, RemoteError):
                    self._configured_server = None
                    proc = getattr(t, 'process', None)
                    if proc is not None and proc.poll() is None and t.owns_descriptor():
                        from .transport import backend_display_name
                        label = backend_display_name(getattr(t, 'backend', 'DieShiftAnalyze'))
                        self.note(f'自启后端进程无响应（{reason}），正在强制结束以便重启恢复', 'WARNING')
                        self.progress(dict(backend_busy='closing', text=f'正在结束无响应的 {label} 进程，请稍候…'))
                        try:
                            try:
                                terminate_process_tree(proc.pid, grace_seconds=0.8, wait_seconds=2.5)
                                proc.wait(timeout=2)
                            except Exception:
                                try:
                                    proc.kill()
                                    proc.wait(timeout=2)
                                except Exception:
                                    pass
                            try:
                                t.endpoint.unlink(missing_ok=True)
                            except OSError:
                                pass
                            if not t.alive():
                                from .transport import unregister_linked_backend
                                unregister_linked_backend(t)
                        finally:
                            self.progress(dict(backend_busy=None))
                        return True
                    return not t.alive()
                run_id = self.ledger.get('run_id') if self.ledger else None
                if info.get('batch'):
                    if info.get('batch_owner') != run_id:
                        return False
                    try:
                        self.cancel_owned()
                    except Exception:
                        return False
                elif info.get('running'):
                    return False
                from .transport import backend_display_name
                label = backend_display_name(getattr(t, 'backend', 'DieShiftAnalyze'))
                self.note(f'正在安全重启预演后端以释放内存（{reason}）', 'WARNING')
                self.progress(dict(backend_busy='closing', text=f'正在关闭并重启 {label}，请稍候…'))
                try:
                    recycled = t.recycle(stop=self.stop, timeout=20, allow_terminate_idle_child=True)
                finally:
                    self.progress(dict(backend_busy=None))
                if recycled:
                    self._configured_server = None
                    self.note('已安全重启预演后端进程，准备使用清洁内存继续计算', 'WARNING')
                return recycled
        except RuntimeError:
            return False

    def _prepare_compression_plan(self):
        """Classify packages for local shared G_ORIGINAL bypass and optional pose-quantization Cell reuse."""
        ledger = self.ledger
        self._local_bypass_seqs = set()
        self._has_legacy_backend_bypass = False
        self._bin_rep_for_seq = {}
        self._bin_members_by_rep = {}
        self._bin_meta_by_rep = {}
        self._bin_follower_seqs = set()
        self._pose_bin_stats = None

        if not self.bypass_limits and not self.pose_bin_limits:
            return

        newly_bypassed = []
        buckets_by_key = {}
        existing_backend_nominal = 0
        for seq, cell, state, raw_payload, raw_res in ledger.db.execute(
            'select seq, cell, state, payload, result from packages order by seq'
        ):
            try:
                payload = json.loads(raw_payload)
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            saved_res = None
            if raw_res:
                try:
                    parsed_res = json.loads(raw_res)
                    if isinstance(parsed_res, dict):
                        saved_res = parsed_res
                except (TypeError, ValueError):
                    saved_res = None
            pos = payload.get('position_um')
            has_pos = (
                isinstance(pos, (list, tuple)) and len(pos) == 2
                and math.isfinite(float(pos[0])) and math.isfinite(float(pos[1]))
            )
            has_rigid_base = bool(
                self._is_diewarp and (
                    payload.get('rigid_base')
                    or (self._has_scheme2_base and payload.get('scheme2_compensation') is not None)
                )
            )
            use_nominal, skip_drc = apply_thresholds(
                dict(payload),
                None if has_rigid_base else self.bypass_limits,
                self.skip_drc_limits,
                self.production,
            )
            if use_nominal and not has_rigid_base:
                if has_pos and (
                    state not in ('saved', 'saved_with_issues', 'committed', 'committed_with_issues')
                    or (saved_res is not None and saved_res.get('bypass_shared_original') is True)
                ):
                    self._local_bypass_seqs.add(seq)
                    if state not in ('saved', 'saved_with_issues', 'committed', 'committed_with_issues'):
                        rec = dict(
                            cell=cell,
                            use_nominal=True,
                            skip_drc=False,
                            bypass_shared_original=True,
                            fixed_rdl_drc_checked=False,
                            drc_passed=None,
                            connection_failure_count=0,
                            drc_count=0,
                            error_rectangles=0,
                            error2_rectangles=0,
                            failed_packages=0,
                            partial_output=False,
                            omitted_region_count=0,
                        )
                        newly_bypassed.append(('saved', None, dumps(rec), seq))
                    continue
                if state in ('saved', 'saved_with_issues', 'committed', 'committed_with_issues'):
                    existing_backend_nominal += 1
                else:
                    self._has_legacy_backend_bypass = True
                continue

            if (self.pose_bin_limits and not has_rigid_base and has_pos
                    and isinstance(payload.get('dies'), list) and payload['dies']):
                qinfo = quantize_package_poses(payload['dies'], self.pose_bin_limits, skip_drc=skip_drc)
                bkey = qinfo['bin_key']
                pos_xy = (float(pos[0]), float(pos[1]))
                if bkey not in buckets_by_key:
                    buckets_by_key[bkey] = seq
                    self._bin_members_by_rep[seq] = [(seq, cell, pos_xy)]
                    self._bin_meta_by_rep[seq] = qinfo
                    self._bin_rep_for_seq[seq] = seq
                else:
                    rep_seq = buckets_by_key[bkey]
                    self._bin_members_by_rep[rep_seq].append((seq, cell, pos_xy))
                    self._bin_rep_for_seq[seq] = rep_seq
                    self._bin_follower_seqs.add(seq)

        if newly_bypassed:
            with ledger.db:
                ledger.db.executemany(
                    'update packages set state=?, task=?, result=? where seq=?',
                    newly_bypassed,
                )
        if self._local_bypass_seqs:
            local_cnt = len(self._local_bypass_seqs)
            ledger.set('local_bypass_count', local_cnt)
            prev_nom = int(ledger.get('nominal_packages', 0) or 0)
            eff_nom = max(prev_nom, local_cnt + existing_backend_nominal)
            ledger.set('nominal_packages', eff_nom)
            ratio_pct = 100.0 * local_cnt / max(1, self.total)
            self.note(
                f'忽略重构命中 {local_cnt}/{self.total} 个封装（占比 {ratio_pct:.1f}%），'
                f'将直接摆放单一共享原始图形 Cell（G_ORIGINAL），跳过冗余重构与多边形展开'
            )
        if self._bin_members_by_rep:
            total_binned = sum(len(v) for v in self._bin_members_by_rep.values())
            unique_bins = len(self._bin_members_by_rep)
            reused = total_binned - unique_bins
            ratio = round(total_binned / max(1, unique_bins), 3)
            sx, sy, sa = self.pose_bin_limits
            self._pose_bin_stats = dict(
                limits=[sx, sy, sa],
                eligible_packages=total_binned,
                unique_bins=unique_bins,
                reused_packages=reused,
                compression_ratio=ratio,
            )
            ledger.set('pose_bin_summary', self._pose_bin_stats)
            self.note(
                f'姿态量化分桶已启用（步长 X={sx} μm / Y={sy} μm / 角度={sa}°）：'
                f'{total_binned} 个待重构封装归并为 {unique_bins} 个共享桶 Cell（G_BIN_*），'
                f'复用 {reused} 个封装，压缩比 {ratio:.2f}x'
            )

    def _synthesize_empty_base_oas(self, dest_path: Path) -> Path:
        """Create a minimal empty TopCell OAS matching project source unit/precision (for 100% bypassed panels)."""
        import gdstk

        unit, precision = 1e-6, 1e-9
        try:
            from .ws_policy import _resolve_project_source_and_options
            spec = _resolve_project_source_and_options(
                self.project,
                self.ledger.get('server_info') or {},
                layer_definition=self._layer_definition,
                project_root=self._project_root,
            )
            src_path = spec['source_path']
            reader = gdstk.read_gds if src_path.suffix.lower() in ('.gds', '.gdsii') else gdstk.read_oas
            src_lib = reader(str(src_path))
            if src_lib.unit and src_lib.precision:
                unit, precision = float(src_lib.unit), float(src_lib.precision)
            del src_lib
        except Exception:
            pass
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        lib = gdstk.Library(unit=unit, precision=precision)
        lib.new_cell('TopCell')
        lib.write_oas(str(dest_path), compression_level=1, validation=None)
        return dest_path

    def _one(self, seq, payload, batch, attempt, abort, poller=None, submit_slots=None):
        if abort.is_set():
            raise InterruptedError(stop_reason(abort, '批次已中止，停止提交'))
        key = uuid.uuid5(uuid.UUID(self.run_id), f'{attempt}:{seq}').hex
        stop = abort
        rpc_payload = dict(payload)
        rpc_payload.pop('measured_position_um', None)
        rpc_payload.pop('measured_max', None)
        scheme2_comp = rpc_payload.pop('scheme2_compensation', None)
        has_explicit_rigid = bool(rpc_payload.get('rigid_base'))
        if self._is_diewarp and (self._rigid_base_enabled or has_explicit_rigid):
            if 'rigid_base' not in rpc_payload and scheme2_comp is not None and self._rigid_base_geom is not None:
                from .supplement import compute_scheme2_rigid_base
                rpc_payload['rigid_base'] = compute_scheme2_rigid_base(
                    rpc_payload['dies'], scheme2_comp, self._rigid_base_geom[0], self._rigid_base_geom[1],
                )
        else:
            rpc_payload.pop('rigid_base', None)
        bin_meta = self._bin_meta_by_rep.get(seq)
        if bin_meta is not None:
            rpc_payload['dies'] = [dict(d) for d in bin_meta['quantized_dies']]
            rpc_payload.pop('use_nominal', None)
            use_nominal = False
            skip_drc = bool(bin_meta['skip_drc'])
            if skip_drc:
                rpc_payload['skip_drc'] = True
            else:
                rpc_payload.pop('skip_drc', None)
        else:
            use_nominal, skip_drc = apply_thresholds(
                rpc_payload,
                None if rpc_payload.get('rigid_base') else self.bypass_limits,
                self.skip_drc_limits,
                self.production,
            )
        if getattr(self, '_center_translation', False) and not any('rotation_center_um' in pose for pose in rpc_payload['dies']):
            rpc_payload['translation_at_die_center'] = True
            rpc_payload['dies'] = [{key: value for key, value in pose.items() if key != 'rotation_center_um'}
                                   for pose in rpc_payload['dies']]
        # SQLite belongs to coordinator; worker receives immutable data only.
        with submit_slots if submit_slots is not None else nullcontext():
            if stop.is_set():
                raise InterruptedError(stop_reason(stop, '批次已中止，停止提交'))
            response = self.batch_request('batch.submit', dict(rpc_payload, batch_id=batch), key, stop)
        if response.get('status') != 'accepted':
            raise RemoteError(response)
        task = response['task_id']
        if poller is not None:
            result = poller.wait_task(task, self.timeout)
        elif self._is_diewarp and isinstance(self.transport, Transport):
            result = self.transport.wait_task(task, stop, self.timeout, batch_poll=True)
        else:
            result = self.transport.wait_task(task, stop, self.timeout)
        self.validate_pose(result, payload['cell'], use_nominal, skip_drc,
                           allow_diewarp=getattr(self, '_legacy_diewarp', False),
                           allow_retained=getattr(self.transport, 'backend', None) == 'LayerCompensation')
        if self._is_diewarp and 'die_issue_summary' not in result and (
                result.get('drc_count') or result.get('connection_failure_count')):
            from die_shift_studio.measured_issues import summarize_dies

            rows = list(result.get('drc_issues') or ())
            total = max(result.get('drc_count', 0), result.get('connection_failure_count', 0))
            complete = len(rows) >= total and result.get('issues_complete') is not False
            if not complete:
                try:
                    while True:
                        page = self.transport.request('task.issues', {
                            'task_id': task, 'offset': len(rows), 'limit': 256,
                        }, stop=stop, retries=0)['result']
                        rows.extend(page['items'])
                        complete = page.get('complete') is True and len(rows) == page.get('total')
                        if complete or page.get('next_offset') != len(rows) or not page['items']:
                            break
                except InterruptedError:
                    raise
                except (RemoteError, OSError, EOFError, KeyError, TypeError):
                    pass  # The pose receipt remains valid when the catalogue is unavailable.
            result['die_issue_summary'] = summarize_dies(dict(result, issues_complete=complete), rows)
            if rows and 'drc_kinds' not in result:
                kinds = sorted({str(r.get('kind', '')).strip() for r in rows if isinstance(r, dict) and r.get('kind')})
                if kinds:
                    result['drc_kinds'] = kinds
        return task, result

    @staticmethod
    def _session_identity(info):
        identity = info.get('session_identity')
        if identity:
            return identity
        if info.get('backend') == 'DieWarpStudio' and info.get('instance_id'):
            return f"DieWarpStudio:{info.get('version', '')}:{Path(info.get('project') or '').resolve()}"
        return None

    @staticmethod
    def validate_pose(result, cell, use_nominal=False, skip_drc=False, *, allow_diewarp=False, allow_retained=False):
        if result.get('cell') != cell:
            raise ValueError('封装回执名称不匹配')
        for key in ('connection_failure_count', 'drc_count', 'error_rectangles', 'error2_rectangles', 'omitted_region_count', 'failed_packages'):
            value=result.get(key,0)
            if type(value) is not int or value<0:raise ValueError('问题回执计数无效：'+key)
        if result.get('use_nominal',False) is not use_nominal:
            raise ValueError('封装原图直出回执与请求不一致')
        if result.get('skip_drc',False) is not skip_drc:
            raise ValueError('封装忽略DRC回执与请求不一致')
        if use_nominal:
            if (result.get('fixed_rdl_drc_checked') is not False or result.get('drc_passed') is not None
                    or result.get('partial_output') or any(result.get(key,0) for key in (
                        'connection_failure_count','drc_count','error_rectangles','error2_rectangles',
                        'omitted_region_count','failed_packages'))):
                raise ValueError('原图直出回执不能包含实际铜检查结果')
            return
        if skip_drc:
            if result.get('fixed_rdl_drc_checked') is not False or result.get('drc_passed') is not None:
                raise ValueError('忽略DRC回执缺少有效检查状态')
        elif result.get('fixed_rdl_drc_checked') is not True:
            raise ValueError('服务未完成当前姿态DRC，不能把未知问题数当作零')
        retained = (allow_retained and result.get('retained_failed_geometry') is True
                    and result.get('partial_output') is False and result.get('omitted_region_count') == 0)
        if result.get('connection_failure_count',0) and not retained and (result.get('partial_output') is not True or not result.get('omitted_region_count')):
            raise ValueError('连接失败但未确认移除失败位置，保留记录等待正确服务回执')
        failed=int(bool(result.get('connection_failure_count',0)))
        if result.get('failed_packages',0)!=failed:
            raise ValueError('FAIL封装边框回执与连接失败状态不符，请使用配套新版本')
        if failed and (not isinstance(result.get('failure_layer'),dict) or result['failure_layer'].get('name')!='FAIL'):
            raise ValueError('断开封装缺少FAIL命名层回执')
        if not allow_diewarp and (result.get('drc_count',0) or result.get('connection_failure_count',0)) and not result.get('error_rectangles'):
            raise ValueError('存在DRC或连接问题但没有ERROR矩形，拒绝静默遗漏')
        if result.get('error2_layer') and (result['error2_layer'].get('name') != 'ERROR2'
                or result.get('error2_rectangles', 0) > result.get('error_rectangles', 0)
                or (failed and not result.get('error2_rectangles'))):
            raise ValueError('严重问题的ERROR2回执不完整')

    def _finalize_seal(self, seal, receipt, *, submit_polisher=True):
        ledger = self.ledger
        stage = seal['stage']
        completed = seal['completed']
        backend_completed = seal.get('backend_completed', completed)
        counts = seal['counts']
        backend_counts = seal.get('backend_counts', counts)
        begin = seal['begin']
        locked = seal['locked']
        legacy_diewarp = seal['legacy_diewarp']
        is_diewarp = seal['is_diewarp']
        receipt_had_ws = seal['receipt_had_ws']
        receipt_missing_gate_ws = bool(seal.get('receipt_missing_gate_ws'))
        if receipt.get('cells') != backend_completed or Path(receipt['path']).resolve() != stage:
            raise ValueError('OAS完成回执与请求数量或路径不符')
        if not legacy_diewarp and (not isinstance(receipt.get('error_layer'), dict) or receipt['error_layer'].get('name') != 'ERROR'):
            raise ValueError('OAS完成回执没有ERROR命名层')
        if not legacy_diewarp and (receipt.get('error_packages', 0) != backend_counts['issue_packages'] or receipt.get('error_rectangles', 0) != backend_counts['error_rectangles']):
            raise ValueError('OAS的ERROR标记数量与逐封装回执不一致')
        if begin.get('error2_layer') and (receipt.get('error2_layer') != begin['error2_layer']
                or receipt.get('error2_rectangles', 0) != backend_counts['error2_rectangles']):
            raise ValueError('OAS的ERROR2图层或标记数量与逐封装回执不一致')
        self.validate_failure_receipt(receipt, backend_counts, backend=True)
        if self.template and receipt.get('template_sha256') != self.backend_template_sha256:
            raise ValueError('最终OAS缺少匹配的模板回执')
        if not stage.is_file() or stage.stat().st_size <= 0:
            raise ValueError('封存 OAS 文件缺失或为空')
        digest = file_stamp(stage)
        self._remember_digest(stage, digest)
        part = dict(
            stage=str(stage), sha256=digest, receipt=receipt,
            counts=counts, backend_counts=backend_counts, logical_cells=completed,
        )
        rdl_ws_layers = ()
        need_ws_fallback = (
            (not receipt_had_ws and getattr(self, '_is_diewarp', False))
            or (ws_gate_needs_per_package_ws(self.ws_gate) and receipt_missing_gate_ws)
        )
        if self.result_options or need_ws_fallback:
            from die_shift_studio.layer_roles import canonical_roles
            project = json.loads(Path(self.project).read_bytes())
            roles = canonical_roles(project.get('roles', {}), project.get('layer_motions'))
            if need_ws_fallback:
                rdl_ws_layers = [tuple(map(int, key.split('/'))) for key, role in roles.items()
                                 if role in ('固定RDL', '运动RDL')]
            if self.result_options:
                layers = [tuple(map(int, key.split('/'))) for key, role in roles.items() if role == '固定RDL']
                via_layers = [tuple(map(int, key.split('/'))) for key, role in roles.items()
                              if role in ('固定过孔', '运动过孔')]
                needs_rewrite = (
                    is_diewarp or not self.create_cells
                    or bool(self.result_options.get('optimize_drawing'))
                    or bool(self.result_options.get('compact'))
                    or self.result_options.get('angle', 0) > 0
                    or bool(self.result_options.get('edge'))
                    or self.result_options.get('share_fixed_rdl', True)
                    or bool(via_layers)
                )
                if needs_rewrite:
                    part['optimize'] = dict(warp=is_diewarp, layers=layers, via_layers=via_layers,
                                            bounds=locked.get('board_bounds_um'),
                                            ws_rdl_layers=rdl_ws_layers if need_ws_fallback else ())
        segments = ledger.get('sealed_segments', [])
        prior_sealed = len(self._local_bypass_seqs) + sum(
            seg.get('logical_cells', seg['receipt']['cells']) for seg in segments
        )
        if need_ws_fallback and 'optimize' not in part and rdl_ws_layers:
            # Never block Stage 4 sealing on W/S fallback: queue sequentially on 1 background worker.
            part['ws_fallback_layers'] = [list(pair) for pair in rdl_ws_layers]
            self._submit_ws_fallback(stage, rdl_ws_layers, segment_index=len(segments))
        segments.append(part)
        new_sealed = prior_sealed + completed
        if is_ws_gate_enabled(self.ws_gate):
            from .excel import FAIL_FILTER_WHERE
            sealed_eff_failed = ledger.db.execute(
                f"select count(*) from packages where state in ('saved','saved_with_issues','sealing','sealing_with_issues','computed','computed_with_issues') and ({FAIL_FILTER_WHERE})"
            ).fetchone()[0]
        else:
            prior_failed = sum(seg['counts'].get('effective_failed_packages', seg['counts']['failed_packages']) for seg in segments[:-1])
            sealed_eff_failed = prior_failed + counts.get('effective_failed_packages', counts['failed_packages'])
        ledger.seal_segment(segments, new_sealed, sealed_eff_failed, seqs=seal.get('seqs'))
        self.sealed_count = max(self.sealed_count, new_sealed)
        cur_stage = self._stage[0] if self._stage[0] in (3, 4) else 4
        self.progress(dict(
            phase=True, stage_index=cur_stage, stage_total=self.TOTAL_STAGES,
            text=f'[{cur_stage}/{self.TOTAL_STAGES}] OAS 分段封存校验 · 已封存 {self.sealed_count}/{self.total} 封装',
            completed=max(self.completed_count, self.sealed_count),
            sealed=self.sealed_count, total=self.total,
            min_width_um=self.min_width_um, min_spacing_um=self.min_spacing_um,
        ))
        recovery = ledger.get('recovery_limits')
        if recovery and recovery.get('recycle_backend'):
            ledger.set('recovery_limits', dict(recovery, recycle_backend=False))
        if seal.get('async_mode'):
            self.note(f'后台分段封存完成：第 {len(segments)} 段（{completed} 封装，累计已封存 {new_sealed}/{self.total}）')
        polisher = getattr(self, '_polisher', None)
        if not self.no_layout_output and submit_polisher and polisher is not None and not self.stop.is_set() and new_sealed < self.total:
            self._advance_join(segments)
            if self.result_options:
                polisher.submit(len(segments) - 1, segments[-1], multi_segment=True)
        return segments

    def _poll_pending_seals(self, *, block=False, max_keep=0, submit_polisher=True):
        while len(self._pending_seals) > max_keep:
            seal = self._pending_seals[0]
            if block:
                receipt = self.transport.wait_task(seal['task_id'], threading.Event(), 0)
                self._pending_seals.pop(0)
                self._finalize_seal(seal, receipt, submit_polisher=submit_polisher)
                continue
            job = self.transport.request('task.get', {'task_id': seal['task_id']}, retries=0)['result']
            status = job.get('status')
            if status == 'completed':
                self._pending_seals.pop(0)
                self._finalize_seal(seal, job['result'], submit_polisher=submit_polisher)
            elif status == 'cancelled':
                self._pending_seals.pop(0)
                raise InterruptedError('后台分段封存已取消')
            elif status == 'error':
                self._pending_seals.pop(0)
                raise RemoteError({'error': job.get('error') or {'type': 'SealError', 'message': '后台分段封存失败'}})
            else:
                break

    def batch(self, attempt):
        ledger, t = self.ledger, self.transport
        run = ledger.get('run_id')
        self.run_id = run
        if self._pending_seals:
            self._poll_pending_seals(block=False)
            max_pending_seals = 1 if is_memory_low(2048) else 2
            if len(self._pending_seals) >= max_pending_seals:
                self.phase(f'等待前序分段后台封存完成（队列中 {len(self._pending_seals)} 段）')
                self._poll_pending_seals(block=True, max_keep=max_pending_seals - 1)
        stage_name = f'RDA_{run}_{attempt}.oas'
        directory = self.cache / 'Batches' / run
        directory.mkdir(parents=True, exist_ok=True)
        stage = directory / stage_name
        if stage.exists():
            raise FileExistsError('批次暂存名已经存在，拒绝覆盖')
        ledger.set('stage', str(stage))
        from die_shift_studio.resources import resource_profile
        # If another instance is concurrently finalizing/saving an OAS and free RAM is tight,
        # pause briefly before launching a new compute batch so neither process hits bad allocation.
        if isinstance(self.transport, Transport) and not self._global_queue_disabled():
            finalize_lock = default_queue_lock_path('finalize')
            waited_mem = False
            while is_lock_held(finalize_lock) and resource_profile()['available_memory_mb'] < 1536:
                if not waited_mem:
                    waited_mem = True
                    self.phase('另一实例正在保存最终图纸且可用内存偏低，短暂等待内存释放')
                if self.stop.wait(.5):
                    raise InterruptedError('用户停止')
        budget_mb = resource_profile()['memory_budget_mb']
        if self.memory_mb:
            budget_mb = min(budget_mb, self.memory_mb)
        lanes_requested = self.workers
        if self.total > DEFAULT_SHARD_LIMIT:
            lanes_requested = max(1, min(self.workers or 64, budget_mb // 256))
        server = ledger.get('server_info', {})
        is_diewarp = self._is_diewarp
        setup_timeout = self._setup_rpc_timeout()
        configuration = (server.get('instance_id'), str(directory), lanes_requested, self.memory_mb)
        if not configuration[0] or getattr(self, '_configured_server', None) != configuration:
            cfg_extra = {'timeout': min(setup_timeout, 60.0)} if isinstance(t, Transport) else {}
            t.request('output.configure', {'output_directory': str(directory), 'max_threads': lanes_requested,
                                           'max_memory_mb': self.memory_mb}, stop=self.stop, **cfg_extra)
            if is_diewarp:
                self.phase('准备 DieWarpStudio 求解器')
                prep_extra = {'timeout': setup_timeout} if isinstance(t, Transport) else {}
                try:
                    preparing = t.request('session.prepare', stop=self.stop, retries=0, **prep_extra)
                    if preparing.get('task_id'):
                        if isinstance(t, Transport):
                            t.wait_task(preparing['task_id'], self.stop, self.timeout,
                                        poll_timeout=min(setup_timeout, 60.0))
                        else:
                            t.wait_task(preparing['task_id'], self.stop, self.timeout)
                except RemoteError as exc:
                    # DieWarpStudio's compute.cancel leaves cancel_event set until batch.begin clears it.
                    # If session.prepare was rejected solely by a stale cancel_event while user did not stop,
                    # proceed to batch.begin which calls _ensure_model() and clears cancel_event cleanly.
                    if (not self.stop.is_set()
                            and isinstance(getattr(exc, 'response', None), dict)
                            and exc.response.get('status') == 'cancelled'):
                        self.note('DieWarpStudio 上次取消标记尚未复位，跳过预热并由 batch.begin 自动复位求解器', 'WARNING')
                    else:
                        raise
            self._configured_server = configuration
        segments = ledger.get('sealed_segments', [])
        sealed_count = len(self._local_bypass_seqs) + sum(
            segment.get('logical_cells', segment['receipt']['cells']) for segment in segments
        )
        sealing_count = sum(item['completed'] for item in self._pending_seals)
        base_count = sealed_count + sealing_count
        skip_seqs = self._local_bypass_seqs | self._bin_follower_seqs
        unsealed_where = (
            "state not in ('saved','saved_with_issues','sealing','sealing_with_issues','committed','committed_with_issues')"
            if self._pending_seals
            else "state not in ('saved','saved_with_issues','committed','committed_with_issues')"
        )
        if skip_seqs:
            pending_backend = sum(
                1 for (p_seq,) in ledger.db.execute(f"select seq from packages where {unsealed_where}")
                if p_seq not in skip_seqs
            )
        else:
            pending_backend = ledger.db.execute(f"select count(*) from packages where {unsealed_where}").fetchone()[0]
        remaining = self.total - base_count
        limit = min(pending_backend, getattr(self, 'shard_limit', DEFAULT_SHARD_LIMIT),
                    max(16, min(DEFAULT_SHARD_LIMIT, budget_mb // 2)))
        self.last_shard_limit = limit
        expected_policy = 'retain_best_candidate' if getattr(t, 'backend', None) == 'LayerCompensation' else 'omit_failed_regions'
        request = dict(filename=stage_name,client_id=run,output_policy=expected_policy,package_count=limit)
        if not is_diewarp:
            request['write_partial_oas'] = False
            request['skip_crc'] = True
        if not self.backend_cells:
            request['create_cells'] = False
        if self.compress_output is not None:
            request['compress_output'] = self.compress_output
        if not is_diewarp and self.result_options and not self.result_options.get('share_fixed_rdl', True):
            request['share_fixed_rdl'] = False
        need_backend_nominal = bool(self.bypass_limits and self._has_legacy_backend_bypass)
        if need_backend_nominal:
            request['nominal_bypass'] = True
        if self.skip_drc_limits:
            request['allow_drc_skip'] = True
        if is_diewarp and self._rigid_base_enabled:
            request['rigid_base_mode'] = 'scheme2_best_candidate'
        self.backend_template, self.backend_template_sha256 = self.template, self.template_sha256
        if self.template and is_diewarp:
            self.phase('校验并转换模板图纸')
            self.backend_template, self.backend_template_sha256, _ = self.warp_template()
        if self.template:
            request.update(template_path=self.backend_template,template_sha256=self.backend_template_sha256)
        if is_diewarp:
            self.phase('初始化批次与后端计算池（首次加载网格/模板可能需要数十秒）')
        begin = self.batch_request(
            'batch.begin', request, uuid.uuid5(uuid.UUID(run), f'begin:{attempt}').hex, self.stop,
            timeout=setup_timeout,
        )['result']
        batch = begin['batch_id']
        self._center_translation = (self.production or self._is_supplement) and begin.get('translation_at_die_center') is True
        actual_threads = int(begin.get('threads') or begin.get('workers') or 1)
        lanes = max(1, min(self.workers or 64, actual_threads))
        self.actual_lanes = lanes
        # Keep a small server-side queue filled while completed receipts are
        # delivered and persisted. The server still owns the compute limit.
        queue_limit = int(begin.get('queue_limit', lanes))
        grouped_polling = begin.get('task_get_many') is True
        # Keep legacy solo polling within half of the 32 named-pipe slots.
        # With grouped receipts, queued work can grow while submission RPCs
        # remain under that same connection limit.
        max_window = 64 if grouped_polling else 16
        depth = lanes * (3 if is_diewarp else 2)
        window = max(1, min(max_window, queue_limit, lanes if self.timeout and not is_diewarp else depth))
        submit_slots = threading.BoundedSemaphore(12) if grouped_polling else None
        if self.template and begin.get('template_sha256') != self.backend_template_sha256:
            raise ValueError('配套预演软件未确认模板图纸')
        ledger.set('batch', batch)
        if begin.get('create_cells',True) is not self.backend_cells:
            raise ValueError('配套预演软件未确认所选的结果Cell输出方式')
        if begin.get('compress_output') is not self.compress_output:
            raise ValueError('配套预演软件未确认所选的结果图纸压缩方式')
        if need_backend_nominal and begin.get('nominal_bypass') is not True:
            raise ValueError('预演软件不支持原图直出，请使用配套新版本')
        if self.skip_drc_limits and begin.get('allow_drc_skip') is not True:
            raise ValueError('预演软件不支持忽略DRC，请使用配套新版本')
        legacy_diewarp = getattr(self, '_is_diewarp', False) and begin.get('output_policy') != 'omit_failed_regions'
        self._legacy_diewarp = legacy_diewarp
        if not legacy_diewarp and begin.get('output_policy') != expected_policy:
            raise ValueError('预演软件不支持局部问题输出与ERROR层，请使用配套新版本')
        counts = dict.fromkeys(COUNT_FIELDS, 0)
        backend_counts = dict.fromkeys(COUNT_FIELDS, 0)
        prior = {
            key: sum(segment['counts'].get(key, 0) for segment in segments)
                 + sum(item['counts'].get(key, 0) for item in self._pending_seals)
            for key in COUNT_FIELDS
        }
        prior['nominal_packages'] += len(self._local_bypass_seqs)
        if not prior['effective_error_packages'] and prior['issue_packages']:
            prior['effective_error_packages'] = max(prior['failed_packages'], prior['issue_packages'])
        if not prior['effective_failed_packages'] and prior['failed_packages'] and not prior['spec1_packages']:
            prior['effective_failed_packages'] = prior['failed_packages']
        def _refresh_prior_ws_counts():
            if not is_ws_gate_enabled(self.ws_gate):
                return
            from .excel import ERROR_FILTER_WHERE, FAIL_FILTER_WHERE, SPEC1_FILTER_WHERE
            done_filter = "state in ('saved','saved_with_issues','sealing','sealing_with_issues')"
            prior['effective_error_packages'] = ledger.db.execute(
                f'select count(*) from packages where {done_filter} and ({ERROR_FILTER_WHERE})'
            ).fetchone()[0]
            prior['effective_failed_packages'] = ledger.db.execute(
                f'select count(*) from packages where {done_filter} and ({FAIL_FILTER_WHERE})'
            ).fetchone()[0]
            prior['spec1_packages'] = ledger.db.execute(
                f'select count(*) from packages where {done_filter} and ({SPEC1_FILTER_WHERE})'
            ).fetchone()[0]
            prior['effective_error_packages'] = max(prior['effective_failed_packages'], prior['effective_error_packages'])

        if segments or self._pending_seals:
            _refresh_prior_ws_counts()
        # A second client could open another project after prepare() but before
        # batch.begin. Once the batch owns the service, project switching is
        # locked: verify that frozen identity again before submitting any copper.
        locked = t.request('info', stop=self.stop)['result']
        if ((not legacy_diewarp and locked.get('batch') != batch) or locked.get('batch_owner') != run
                or self._session_identity(locked) != ledger.get('session_identity')
                or Path(locked.get('project') or '').resolve() != Path(self.project)):
            raise ValueError('批次开始时工程身份或归属已变化，未提交任何封装；请确认正确工程后重试')
        ledger.set('state', 'running')
        ledger.store_receipts([], prior, reset=True, keep_sealing=bool(self._pending_seals))
        sealing_note = f' · 后台封存中 {len(self._pending_seals)} 段' if self._pending_seals else ''
        self.set_stage(3, '批量计算封装', f'批次 {attempt} · 待算 {remaining} · 已封存 {sealed_count} · {actual_threads} 路{sealing_note}')
        abort = _BatchAbort()
        error = None
        pending = {}
        batch_seqs = []
        pending_query = "select seq,payload from packages where state='pending'"
        if not is_diewarp and self.production and self.bypass_limits:
            # Fill the compute lanes before queuing nominal copies. With sparse
            # outliers, input order otherwise leaves most lanes idle while it
            # walks a long run of nominal packages between reconstructions.
            cursor = ledger.db.execute(pending_query + """
                order by case when json_extract(payload,'$.measured_max[0]') < ?
                               and json_extract(payload,'$.measured_max[1]') < ?
                               and json_extract(payload,'$.measured_max[2]') < ?
                              then 1 else 0 end, seq
                """, self.bypass_limits)
        else:
            cursor = ledger.db.execute(pending_query + ' order by seq')
        dispatched = 0
        backend_completed = 0
        completed = 0
        # Only O(workers) Futures; never enqueue the entire lot in Python.
        # An interrupted SELECT can retain a Windows file handle through the
        # exception traceback even after Connection.close(). Finalize it here.
        collect = BatchPoller(t, abort) if grouped_polling else nullcontext()
        with closing(cursor), collect as poller, ThreadPoolExecutor(max_workers=window, thread_name_prefix='rda-package') as pool:
            exhausted = False
            pending_receipts = []
            last_flush = time.monotonic()
            flush_batch = max(8, min(32, window))
            flush_interval = .25
            last_reported_ws = [self.min_width_um, self.min_spacing_um]
            def flush_receipts():
                nonlocal last_flush
                if not pending_receipts:
                    return
                current = base_count + completed
                totals = {key: prior[key] + counts[key] for key in COUNT_FIELDS}
                ws_meta = dict(min_ws=[self.min_width_um, self.min_spacing_um])
                if current >= self.completed_count:
                    eff_failed = totals['effective_failed_packages']
                    eff_errors = max(eff_failed, totals['effective_error_packages'])
                    spec1_cnt = totals['spec1_packages']
                    ledger.store_receipts(pending_receipts, dict(totals, display_progress=[current, eff_failed],
                                                                 elapsed_seconds=self._current_elapsed(), **ws_meta))
                    ws_changed = [self.min_width_um, self.min_spacing_um] != last_reported_ws
                    if (current, eff_failed, eff_errors, spec1_cnt) != (
                            self.completed_count, self.failed_count, self.error_count, self.spec1_count) or ws_changed:
                        last_reported_ws[:] = [self.min_width_um, self.min_spacing_um]
                        self.report_packages(current, eff_failed, eff_errors, spec1_packages=spec1_cnt)
                else:
                    ledger.store_receipts(pending_receipts, dict(totals, **ws_meta))
                pending_receipts.clear()
                last_flush = time.monotonic()
            last_feedback = time.monotonic()
            last_polish = last_feedback
            last_mem_check = last_feedback
            receipt_had_ws = False
            receipt_missing_gate_ws = False
            was_tracking_running = False
            while pending or not exhausted:
                if (self._pending_seals or getattr(self, '_polisher', None)) and time.monotonic() - last_polish >= .5:
                    last_polish = time.monotonic()
                    if self._pending_seals:
                        try:
                            before_seals = len(self._pending_seals)
                            self._poll_pending_seals(block=False)
                            if len(self._pending_seals) < before_seals:
                                _refresh_prior_ws_counts()
                        except Exception as exc:
                            if error is None:
                                error = exc
                                abort.trigger(f'前序后台封存失败（{self._error_brief(exc)}）')
                            exhausted = True
                    polisher = getattr(self, '_polisher', None)
                    if polisher and polisher.pending:
                        cur_segments = ledger.get('sealed_segments', [])
                        before = len(polisher.pending)
                        polisher.collect_ready(cur_segments)
                        if len(polisher.pending) < before:
                            _refresh_prior_ws_counts()
                            self._advance_join(cur_segments)
                if pending and time.monotonic() - last_feedback >= 15:
                    self.phase(f'正在等待 {len(pending)} 个封装回执，最早在途序号 {min(pending.values())}（超时将自动回收并补算）')
                    last_feedback = time.monotonic()
                if self.stop.is_set():
                    if not exhausted:
                        self.note('安全停止 · 等待在途封装完成并封存图纸')
                    exhausted = True
                # Pause dispatching new packages when system RAM drops below safety threshold.
                if not exhausted and not abort.is_set() and time.monotonic() - last_mem_check >= 2.0:
                    last_mem_check = time.monotonic()
                    if is_memory_low(512):
                        if not pending:
                            wait_memory(self.stop, self.phase, 512, label='批量计算')
                        else:
                            # Drain active inflight tasks first so RAM can drop before dispatching more.
                            self.phase('系统可用内存偏低，等待当前在途封装释放内存后再继续派发')
                            wait(pending, timeout=.5, return_when=FIRST_COMPLETED)
                            continue
                ready = []
                while not exhausted and not abort.is_set() and len(pending) + len(ready) < window:
                    row = cursor.fetchone()
                    while row is not None and row[0] in skip_seqs:
                        row = cursor.fetchone()
                    if row is None:
                        exhausted = True
                        break
                    ready.append(row)
                    dispatched += 1
                    if dispatched >= limit:
                        exhausted = True
                tracking_now = self._should_track_running()
                if tracking_now and not was_tracking_running and pending:
                    # Rising edge (user just opened LiveMap mid-run): backfill currently in-flight packages once.
                    with ledger.db:
                        ledger.db.executemany(
                            "update packages set state='running' where seq=? and state='pending'",
                            ((seq,) for seq in pending.values()),
                        )
                was_tracking_running = tracking_now
                if ready:
                    if tracking_now:
                        with ledger.db:
                            ledger.db.executemany("update packages set state='running' where seq=?", ((seq,) for seq, _ in ready))
                    for seq, text in ready:
                        pending[pool.submit(self._one, seq, json.loads(text), batch, attempt, abort, poller, submit_slots)] = seq
                if not pending:
                    break
                # Persist sparse arrivals on time too, even when the next
                # package takes several seconds. Group nearby receipts to
                # avoid an SQLite transaction per package on Windows.
                wait_for = max(0., flush_interval - (time.monotonic() - last_flush)) if pending_receipts else .25
                done, _ = wait(pending, timeout=wait_for, return_when=FIRST_COMPLETED)
                for future in done:
                    last_feedback = time.monotonic()
                    seq = pending.pop(future)
                    try:
                        task, result = future.result()
                    except Exception as exc:
                        is_primary = error is None
                        if is_primary:
                            error = exc
                            abort.trigger(f'因前序封装序号{seq}失败中止（{self._error_brief(exc)}）')
                            pending_receipts.append(('error', None, str(exc), seq))
                            self.note(f'封装序号{seq}失败：{exc}', 'ERROR')
                        else:
                            reason = str(exc)
                            if isinstance(exc, InterruptedError) and (not reason or reason == '用户停止'):
                                reason = abort.reason or f'因前序封装失败中止（{self._error_brief(error)}）'
                            pending_receipts.append(('error', None, reason, seq))
                            if isinstance(exc, InterruptedError):
                                self.note(f'封装序号{seq}已中止：{reason}', 'WARNING')
                            else:
                                self.note(f'封装序号{seq}失败：{reason}', 'ERROR')
                        exhausted = True
                    else:
                        backend_completed += 1
                        bin_members = self._bin_members_by_rep.get(seq)
                        bin_meta = self._bin_meta_by_rep.get(seq)
                        member_count = len(bin_members) if bin_members else 1
                        completed += member_count
                        if bin_members:
                            batch_seqs.extend(m[0] for m in bin_members)
                        else:
                            batch_seqs.append(seq)
                        before_ws = (self.min_width_um, self.min_spacing_um)
                        self._update_ws(result.get('min_width_um'), result.get('min_spacing_um'))
                        has_any_valid_ws = (
                            (self.min_width_um, self.min_spacing_um) != before_ws
                            or receipt_has_required_ws(None, result)
                        )
                        if has_any_valid_ws:
                            receipt_had_ws = True
                        has_gate_ws = receipt_has_required_ws(self.ws_gate, result)
                        if not result.get('use_nominal') and not has_gate_ws:
                            receipt_missing_gate_ws = True
                        had_backend_issues = bool(result.get('drc_count', 0) or result.get('connection_failure_count', 0))
                        raw_failed = result.get('failed_packages', 0)
                        if has_gate_ws and is_ws_gate_enabled(self.ws_gate):
                            ev = evaluate_package_ws(self.ws_gate, result)
                            result = ev['receipt']
                            eff_error = ev['is_error']
                            eff_fail = ev['is_fail']
                            eff_spec1 = ev['is_spec1']
                            if ev['spec1_violated']:
                                logging.getLogger('RealDataAnalyse').warning(
                                    '封装%s超规格1（实际 W/S=%s/%s μm），将抛弃重构结果并填充共享原始图形 Cell',
                                    seq, result.get('min_width_um'), result.get('min_spacing_um'),
                                )
                            elif ev['primary_violated']:
                                logging.getLogger('RealDataAnalyse').warning(
                                    '封装%s线宽/线距超卡控阈值（实际 W/S=%s/%s μm）',
                                    seq, result.get('min_width_um'), result.get('min_spacing_um'),
                                )
                        else:
                            eff_error = bool(had_backend_issues or raw_failed)
                            eff_fail = bool(raw_failed or result.get('connection_failure_count', 0))
                            eff_spec1 = False
                        pkg_state = 'computed_with_issues' if eff_error else 'computed'
                        if bin_members and bin_meta is not None:
                            rep_cell_name = bin_members[0][1]
                            result = dict(
                                result,
                                bin_key=bin_meta['bin_key'],
                                bin_cell=bin_meta['bin_cell'],
                                bin_representative=rep_cell_name,
                                bin_is_representative=True,
                                bin_size=member_count,
                                bin_quantized_dies=bin_meta['quantized_dies'],
                            )
                            pending_receipts.append((pkg_state, task, dumps(result), seq))
                            for f_seq, f_cell, _f_pos in bin_members[1:]:
                                f_rec = dict(result, cell=f_cell, bin_is_representative=False)
                                pending_receipts.append((pkg_state, task, dumps(f_rec), f_seq))
                        else:
                            pending_receipts.append((pkg_state, task, dumps(result), seq))
                        backend_counts['failed_packages'] += raw_failed
                        backend_counts['nominal_packages'] += int(result.get('use_nominal', False))
                        backend_counts['effective_error_packages'] += int(eff_error)
                        backend_counts['effective_failed_packages'] += int(eff_fail)
                        backend_counts['spec1_packages'] += int(eff_spec1)
                        counts['failed_packages'] += raw_failed * member_count
                        counts['nominal_packages'] += int(result.get('use_nominal', False)) * member_count
                        counts['effective_error_packages'] += int(eff_error) * member_count
                        counts['effective_failed_packages'] += int(eff_fail) * member_count
                        counts['spec1_packages'] += int(eff_spec1) * member_count
                        if had_backend_issues:
                            backend_counts['issue_packages'] += 1
                            backend_counts['error_rectangles'] += result.get('error_rectangles', 0)
                            backend_counts['error2_rectangles'] += result.get('error2_rectangles', 0)
                            counts['issue_packages'] += member_count
                            counts['error_rectangles'] += result.get('error_rectangles', 0) * member_count
                            counts['error2_rectangles'] += result.get('error2_rectangles', 0) * member_count
                            logging.getLogger('RealDataAnalyse').warning(
                                '封装%s：DRC %s项，连接失败 %s项，诊断矩形 %s个（ERROR2 %s个）', seq,
                                result.get('drc_count', 0), result.get('connection_failure_count', 0),
                                result.get('error_rectangles', 0), result.get('error2_rectangles', 0))
                        if backend_completed == 1 or backend_completed % 50 == 0 or backend_completed == limit:
                            self.note(f'计算完成 {base_count + completed}/{self.total}；等待图纸提交')
                if pending_receipts and (len(pending_receipts) >= flush_batch or time.monotonic() - last_flush >= flush_interval or abort.is_set() or not pending):
                    flush_receipts()
            flush_receipts()
        if error:
            raise error
        if not backend_completed:
            if self._pending_seals:
                self._poll_pending_seals(block=True)
            if self.stop.is_set():
                raise InterruptedError('已停止，保留此前封存的图纸')
            raise ValueError('批次没有可封存的封装')
        more_remaining = (base_count + completed) < self.total
        use_async_seal = bool(begin.get('async_seal')) and more_remaining and not self.stop.is_set()
        seg_no = len(ledger.get('sealed_segments', [])) + len(self._pending_seals) + 1
        seal_info = dict(
            stage=stage, completed=completed, backend_completed=backend_completed,
            counts=counts, backend_counts=backend_counts, begin=begin, locked=locked,
            legacy_diewarp=legacy_diewarp, is_diewarp=is_diewarp, receipt_had_ws=receipt_had_ws,
            receipt_missing_gate_ws=receipt_missing_gate_ws,
            seqs=batch_seqs, async_mode=use_async_seal,
        )
        # Once sealing starts, a stop waits for the OAS and its ledger row.
        sealing = threading.Event()
        if use_async_seal:
            self.set_stage(4, 'OAS 分段封存', f'第 {seg_no} 段（{completed} 封装）转入后台封存，同时继续计算后续封装')
            ledger.mark_sealing(batch_seqs)
            reply = self.batch_request(
                'batch.end', {'batch_id': batch, 'async_seal': True},
                uuid.uuid5(uuid.UUID(run), f'end:{attempt}').hex, sealing,
                timeout=min(setup_timeout, 60.0),
            )
            seal_info['task_id'] = reply['task_id']
            self._pending_seals.append(seal_info)
            if backend_completed != limit:
                raise ValueError('实际封装数量与待算数量不符')
            return
        self.set_stage(4, 'OAS 分段封存', f'封存第 {seg_no} 段（{completed} 封装）')
        reply = self.batch_request(
            'batch.end', {'batch_id': batch}, uuid.uuid5(uuid.UUID(run), f'end:{attempt}').hex, sealing,
            timeout=min(setup_timeout, 60.0),
        )
        if self._pending_seals:
            self._poll_pending_seals(block=True, submit_polisher=False)
        receipt = t.wait_task(reply['task_id'], sealing, 0)
        segments = self._finalize_seal(seal_info, receipt)
        total_sealed = len(self._local_bypass_seqs) + sum(
            seg.get('logical_cells', seg['receipt']['cells']) for seg in segments
        )
        if self.stop.is_set():
            raise InterruptedError(f'已封存 {total_sealed}/{self.total} 个封装，继续时只计算缺失封装')
        if backend_completed != limit:
            raise ValueError('实际封装数量与待算数量不符')

    def validate_failure_receipt(self, receipt, counts=None, *, backend=False):
        failed=counts['failed_packages'] if counts is not None else self.ledger.get('failed_packages')
        if failed is None:
            # Legacy pending commits must not publish a disconnected package
            # without FAIL after upgrade. This bounded-memory audit is only for
            # old journals; new runs maintain the count during computation.
            with closing(self.ledger.db.execute('select result from packages')) as cursor:
                for row in cursor:
                    if self.stop.is_set():raise InterruptedError('已停止核对旧任务')
                    try:result=json.loads(row[0])
                    except (TypeError,ValueError):raise ValueError('旧任务缺少完整FAIL回执，请新建任务；原文件已保留') from None
                    if not isinstance(result,dict) or result.get('connection_failure_count',0):
                        raise ValueError('旧断开任务没有FAIL约定，请新建任务；原文件已保留')
            failed=0
        if type(failed) is not int or failed<0 or not isinstance(receipt,dict):
            raise ValueError('FAIL任务记录无效；原文件已保留')
        if receipt.get('create_cells',True) is not (self.backend_cells if backend else self.create_cells):
            raise ValueError('OAS的结果Cell输出方式与任务不一致')
        if receipt.get('compress_output') is not self.compress_output:
            raise ValueError('OAS的结果图纸压缩方式与任务不一致')
        if type(receipt.get('failed_packages',0)) is not int or receipt.get('failed_packages',0)!=failed:
            raise ValueError('OAS的FAIL封装数量与逐封装回执不一致')
        nominal=receipt.get('nominal_packages',0)
        expected_nominal = counts['nominal_packages'] if counts is not None else self.ledger.get('nominal_packages',0)
        if type(nominal) is not int or nominal!=expected_nominal:
            raise ValueError('OAS的原图直出封装数量与逐封装回执不一致')
        if failed and (not isinstance(receipt.get('failure_layer'),dict) or receipt['failure_layer'].get('name')!='FAIL'):
            raise ValueError('OAS完成回执缺少FAIL命名层')

    def sealed_segments(self):
        ledger = self.ledger
        directory = self.cache / 'Batches' / ledger.get('run_id')
        segments = ledger.get('sealed_segments', [])
        for segment in segments:
            path = Path(segment['stage'])
            if path.resolve().parent != directory.resolve() or not path.is_file() or not file_matches(path, segment.get('sha256'), self.stop):
                raise ValueError('封存图纸缺失或校验不符，保留旧输出')
        saved = ledger.db.execute("select count(*) from packages where state in ('saved','saved_with_issues')").fetchone()[0]
        expected_saved = len(self._local_bypass_seqs) + sum(
            segment.get('logical_cells', segment['receipt']['cells']) for segment in segments
        )
        if saved != expected_saved:
            raise ValueError('封存图纸与任务记录的封装数不一致')
        saved_backend = ledger.db.execute(
            "select count(*) from packages where state in ('saved','saved_with_issues') "
            "and coalesce(json_extract(result,'$.bypass_shared_original'),0)=0 "
            "and coalesce(json_extract(result,'$.bin_is_representative'),1)!=0"
        ).fetchone()[0]
        if saved_backend != sum(segment['receipt']['cells'] for segment in segments):
            raise ValueError('封存图纸与任务记录的后端封装数不一致')
        return saved

    def _polish_args(self, segment, *, multi_segment=False):
        geometry = segment['optimize']
        stage = Path(segment['stage'])
        target = stage.with_name(stage.stem + '_result.oas')
        # For multi-segment runs, write intermediate _result.oas at fast compression level 1
        # (no trapezoid detection); the final merged Joined.oas applies the full compact level.
        w_level = 1 if multi_segment else None
        w_traps = False if multi_segment else None
        ws_layers = tuple(tuple(pair) for pair in geometry.get('ws_rdl_layers', ()))
        ws_ceiling = self._current_ws() if ws_layers else (None, None)
        need_per_pkg = bool(ws_layers and ws_gate_needs_per_package_ws(self.ws_gate))
        keep_cells = bool(self.create_cells or self._needs_post_package_cells)
        return (stage, target, self.result_options, geometry['warp'], geometry['layers'],
                geometry['bounds'], keep_cells, segment['receipt'], geometry.get('via_layers', ()),
                w_level, w_traps, ws_layers, ws_ceiling, self._ws_gate_limits, need_per_pkg)

    def _polish_worker_count(self, job_count, largest_bytes):
        from die_shift_studio.resources import resource_profile
        profile = resource_profile()
        cpu = profile['cpu']
        compute_active = (not self._global_queue_disabled()) and is_lock_held(default_queue_lock_path('compute'))
        if compute_active:
            # Another RealDataAnalyse instance is computing packages in parallel;
            # leave generous CPU and RAM headroom so neither instance stalls or OOMs.
            cpu_cap = max(1, min(4, cpu // 3))
            mem_fraction = .35
        else:
            cpu_cap = max(1, cpu - 2) if cpu >= 8 else (max(1, cpu - 1) if cpu >= 3 else 1)
            mem_fraction = .60
        frozen = bool(getattr(sys, 'frozen', False))
        max_procs = min(cpu_cap, 12 if frozen else 16)
        if self.workers:
            max_procs = min(max_procs, self.workers)
        per_worker = max(192, math.ceil(largest_bytes * 20 / 1024**2))
        avail_budget = max(256, int(profile['available_memory_mb'] * mem_fraction))
        budget = min(avail_budget, self.memory_mb) if self.memory_mb else avail_budget
        mem_cap = max(1, budget // per_worker)
        backoff_cap = getattr(self, '_polish_lanes', max_procs)
        return max(1, min(job_count, max_procs, mem_cap, backoff_cap))

    def optimized_segments(self, segments):
        """Polish sealed shards with full multi-core parallelism (segment-level or intra-segment)."""
        from .result_geometry import rewrite

        jobs = []
        result = list(segments)
        multi_segment = len(segments) > 1

        def accepted(index, target, digest):
            segment = segments[index]
            receipt = dict(segment['receipt'], create_cells=bool(self.create_cells or self._needs_post_package_cells),
                           path=str(target), bytes=target.stat().st_size)
            receipt.pop('unique_geometry_cells', None)
            result[index] = dict(segment, stage=str(target), sha256=digest, receipt=receipt)

        def verified(index, target, ws_res=None):
            if isinstance(ws_res, tuple) and len(ws_res) >= 2:
                self._apply_ws_update(ws_res[0], ws_res[1])
                if len(ws_res) >= 3 and isinstance(ws_res[2], dict) and ws_res[2]:
                    self._apply_per_package_ws(ws_res[2])
            if not target.is_file() or target.stat().st_size <= 0:
                raise ValueError('整理后 OAS 文件缺失或为空')
            digest = file_stamp(target)
            self._remember_digest(target, digest)
            segments[index]['optimized_sha256'] = digest
            self.ledger.set('sealed_segments', segments)
            accepted(index, target, digest)

        for index, segment in enumerate(segments):
            self.check_publication_stop()
            if 'optimize' not in segment:
                continue
            args = self._polish_args(segment, multi_segment=multi_segment)
            target = args[1]
            digest = segment.get('optimized_sha256')
            if digest and target.is_file() and file_matches(target, digest, self.stop):
                accepted(index, target, digest)
            else:
                jobs.append((index, args))

        if not jobs:
            self.phase(f'全部 {len(segments)} 段已整理就绪', stage_fraction=1.0)
            return result

        largest = max(args[0].stat().st_size for _, args in jobs)
        max_lanes = self._polish_worker_count(max(len(jobs), 16), largest)
        lanes = min(len(jobs), max_lanes)
        finished = len(segments) - len(jobs)
        total_segs = max(1, len(segments))

        def run_serial(todo_jobs, *, ring_workers=1, ring_pool=None):
            nonlocal finished
            mode_note = f'{ring_workers} 核段内并行' if ring_workers >= 2 else '单路'
            for index, args in todo_jobs:
                self.check_publication_stop()
                wait_memory(self.stop, self.phase, 384, label='图纸整理')
                self.phase(
                    f'正在整理第 {finished + 1}/{total_segs} 段（{mode_note}）',
                    stage_fraction=finished / total_segs,
                )
                ws_layers = args[11] if len(args) > 11 else ()
                ws_ceiling = self._current_ws() if ws_layers else (None, None)
                ws_gate_lim = args[13] if len(args) > 13 else (0.0, 0.0)
                ws_ret_pkg = bool(args[14]) if len(args) > 14 else False
                seg_label = f'正在整理第 {finished + 1}/{total_segs} 段（{mode_note}）'
                sub_steps = [0]
                def _sub_progress(detail, _lbl=seg_label, _fin=finished, _tot=total_segs, _cnt=sub_steps):
                    _cnt[0] += 1
                    sub_frac = min(0.92, _cnt[0] * 0.18)
                    self.phase(f'{_lbl} · {detail}', stage_fraction=(_fin + sub_frac) / _tot)
                ws_res = rewrite(
                    *args[:8], self.stop,
                    via_layers=args[8] if len(args) > 8 else (),
                    write_level=args[9] if len(args) > 9 else None,
                    write_trapezoids=args[10] if len(args) > 10 else None,
                    ws_rdl_layers=ws_layers, ws_ceiling=ws_ceiling,
                    ws_gate_limits=ws_gate_lim, ws_return_per_package=ws_ret_pkg,
                    ring_workers=ring_workers, ring_pool=ring_pool,
                    on_progress=_sub_progress,
                )
                verified(index, args[1], ws_res)
                finished += 1
                self._advance_join(segments)
                self.phase(f'已完成 {finished}/{total_segs} 段', stage_fraction=finished / total_segs)

        has_opt_drawing = bool(self.result_options and self.result_options.get('optimize_drawing'))
        has_ws_only = (not has_opt_drawing) and len(jobs) == 1 and any(len(args) > 11 and args[11] for _, args in jobs)
        use_intra_parallel = (
            max_lanes >= 2
            and ((has_opt_drawing and 1 <= len(jobs) <= max(1, max_lanes // 2)) or has_ws_only)
            and any(segments[idx]['receipt'].get('cells', 0) >= 16 for idx, _ in jobs)
        )
        if use_intra_parallel:
            from concurrent.futures import ProcessPoolExecutor
            from concurrent.futures.process import BrokenProcessPool
            import multiprocessing

            frozen = bool(getattr(sys, 'frozen', False))
            rpool_workers = min(max_lanes, 6) if (frozen and len(jobs) == 1) else max_lanes
            clear_pyinstaller_reset_env()
            ctx = multiprocessing.get_context('spawn')
            done_set = set()
            rpool = register_pool(ProcessPoolExecutor(
                max_workers=rpool_workers,
                mp_context=ctx,
                initializer=init_spawn_worker,
            ))
            completed_ok = False
            stopped = False
            try:
                for index, args in jobs:
                    run_serial([(index, args)], ring_workers=rpool_workers, ring_pool=rpool)
                    done_set.add(index)
                completed_ok = True
            except InterruptedError:
                stopped = True
                stop_pool(rpool)
                raise
            except (BrokenProcessPool, TimeoutError, MemoryError, OSError) as exc:
                stopped = True
                stop_pool(rpool)
                remaining_jobs = [item for item in jobs if item[0] not in done_set]
                if remaining_jobs:
                    self.note(f'段内并行整理降级为单路完成剩余 {len(remaining_jobs)} 段（{self._error_brief(exc)}）', 'WARNING')
                    run_serial(remaining_jobs)
            finally:
                if completed_ok:
                    unregister_pool(rpool)
                    rpool.shutdown(wait=True, cancel_futures=False)
                elif not stopped:
                    stop_pool(rpool)
        elif lanes >= 2 or (isinstance(self.transport, Transport) and self.total > DEFAULT_SHARD_LIMIT):
            from concurrent.futures import ProcessPoolExecutor
            from concurrent.futures.process import BrokenProcessPool
            import multiprocessing
            from .result_geometry import rewrite_shard, initialize_rewrite

            todo = list(jobs)
            max_pool_restarts = max(2, self.retries + 1)
            for restart_idx in range(max_pool_restarts):
                if not todo:
                    break
                if lanes <= 1 and restart_idx > 0:
                    run_serial(todo)
                    todo.clear()
                    break
                wait_memory(self.stop, self.phase, 512, label='图纸整理')
                remaining = iter(todo)
                pending = {}
                completed_indices = set()
                clear_pyinstaller_reset_env()
                ctx = multiprocessing.get_context('spawn')
                cancel = ctx.Event()
                heartbeat = ctx.Value('q', 0)
                try:
                    pool = register_pool(ProcessPoolExecutor(
                        lanes,
                        mp_context=ctx,
                        initializer=bootstrap_spawn_worker,
                        initargs=('RealDataAnalyse.result_geometry', 'initialize_rewrite', (cancel, heartbeat)),
                    ))
                    pool_completed = False
                    pool_stopped = False
                    try:
                        def submit():
                            item = next(remaining, None)
                            if item is not None:
                                index, args = item
                                if len(args) > 12 and args[11]:
                                    args = (*args[:12], self._current_ws(), *args[13:])
                                pending[pool.submit(rewrite_shard, *args)] = (index, args[1])

                        self.phase(
                            f'已完成 {finished}/{total_segs} 段，{lanes} 并发整理中',
                            stage_fraction=finished / total_segs,
                        )
                        for _ in range(lanes):
                            submit()
                        watch = PoolWatch(label='图纸整理子进程', heartbeat=heartbeat)
                        while pending:
                            if self.stop.is_set():
                                pool_stopped = True
                                stop_pool(pool)
                            self.check_publication_stop()
                            done = wait(pending, timeout=.25, return_when=FIRST_COMPLETED).done
                            if done:
                                watch.reset()
                            else:
                                watch.check(pool, self.phase)
                            for future in done:
                                index, target = pending.pop(future)
                                ws_pair = future.result()
                                verified(index, target, ws_pair)
                                completed_indices.add(index)
                                finished += 1
                                self._advance_join(segments)
                                self.phase(
                                    f'已完成 {finished}/{total_segs} 段，{lanes} 并发整理中',
                                    stage_fraction=finished / total_segs,
                                )
                                submit()
                        pool_completed = True
                    finally:
                        cancel.set()
                        if pool_completed:
                            unregister_pool(pool)
                            pool.shutdown(wait=True, cancel_futures=False)
                        elif not pool_stopped:
                            stop_pool(pool)
                    todo = [item for item in todo if item[0] not in completed_indices]
                except InterruptedError:
                    raise
                except (BrokenProcessPool, TimeoutError, MemoryError, OSError) as exc:
                    todo = [item for item in todo if item[0] not in completed_indices]
                    lanes = max(1, lanes // 2)
                    self._polish_lanes = lanes
                    gc.collect()
                    if restart_idx + 1 >= max_pool_restarts:
                        self.note(
                            f'多进程整理子进程反复异常（{self._error_brief(exc)}），已回收子进程并切换单路继续完成剩余 {len(todo)} 段',
                            'WARNING',
                        )
                        run_serial(todo)
                        todo.clear()
                    else:
                        self.note(
                            f'整理子进程卡死或中断（{self._error_brief(exc)}），已强制回收并降级为 {lanes} 路重启续算剩余 {len(todo)} 段',
                            'WARNING',
                        )
                        wait_memory(self.stop, self.phase, 512, label='整理子进程重启')
        else:
            run_serial(jobs)
        gc.collect()
        return result

    def check_publication_stop(self):
        if self.stop.is_set():
            raise InterruptedError('已停止图纸整理，封存封装可继续使用')

    def warp_template(self):
        if self._warp_template is None:
            from .backend_template import compatible_template
            self._warp_template = compatible_template(self.template, self.template_sha256, self.cache, self.stop)
        elif sha256(self.template, self.stop) != self.template_sha256:
            raise ValueError('模板图纸已改变，请重新创建任务')
        return self._warp_template

    def _close_join(self):
        join = getattr(self, '_join', None)
        if join is not None:
            join.close()
            self._join = None

    def _will_postprocess_stage(self):
        """Return True when Stage 6 Joined.oas will definitely be rewritten by _postprocess_final_stage."""
        need_flatten = bool(
            (self._needs_post_package_cells or (not self.result_options and self._needs_package_cells))
            and not self.create_cells
        )
        return bool(
            self._post_merge_templates
            or need_flatten
            or bool(self._local_bypass_seqs)
            or bool(self._bin_members_by_rep)
            or (self._unmeasured_original_sites and not self._is_supplement)
            or has_likely_missing_via_route_layers(self.project, self._required_via_route_layers)
            or has_drawable_marks(self._marks)
        )

    def _advance_join(self, segments, *, final=False):
        """Stream verified ready segments into a background O(1)-RAM C++ CBLOCK assembler."""
        from die_shift_studio.resources import resource_profile
        from .sealed_oas import CBlockJoin

        if self.no_layout_output or not segments or getattr(self, '_join_disabled', False) or not isinstance(self.transport, Transport):
            return None
        join = getattr(self, '_join', None)
        if not join and final and len(segments) < 2:
            return None
        if (not final and join is None and not getattr(self, '_holding_finalize', False)
                and not self._global_queue_disabled()
                and is_lock_held(default_queue_lock_path('finalize'))):
            # Another RealDataAnalyse instance is currently finalizing/saving OAS; defer background join until Stage 6.
            return None
        profile = resource_profile()
        available = profile['available_memory_mb']
        if self.memory_mb:
            available = min(available, self.memory_mb)
        count = len(self._local_bypass_seqs) + sum(
            s.get('logical_cells', s['receipt']['cells']) for s in segments
        )
        # CBlockJoin streams segments straight to disk in O(1) RAM (only 1 segment in memory at a time).
        if available < 384:
            if join:
                self._close_join()
                self._join_disabled = True
                self.phase('系统可用内存过低，已暂停后台流式合图并保留全部封存分段，将在内存释放后合并')
            return None
        try:
            if join is None:
                if not final and (self.workers == 1 or profile['cpu'] < 2 or self.total <= count):
                    return None
                path = Path(segments[0]['stage']).with_name('Joined.oas')
                template = self.warp_template()[2] if self._is_diewarp and self.template else {}
                join_opts = dict(self.result_options or {})
                orig_level = join_opts.get('level', 6) if join_opts.get('compact') else 3
                if self._will_postprocess_stage():
                    # Joined.oas is an intermediate input to FinalPost.oas; fast level=1 avoids double heavy zlib!
                    join_opts['compact'] = True
                    join_opts['level'] = 1
                    self._join_used_fast_level = bool(orig_level > 1)
                else:
                    self._join_used_fast_level = False
                join = self._join = CBlockJoin(path, join_opts, template)
            join.poll()
            for index, segment in enumerate(segments):
                if index < len(join.submitted) and not final:
                    continue
                path, digest = Path(segment['stage']), segment['sha256']
                if not final and 'optimize' in segment:
                    digest = segment.get('optimized_sha256')
                    if not digest:
                        break
                    path = self._polish_args(segment, multi_segment=True)[1]
                if index < len(join.submitted):
                    if join.submitted[index] != (str(path), digest):
                        raise ValueError('后台合图所用分段已更新')
                else:
                    join.append(path, digest)
            if final:
                return join.finish(self.stop, self.phase)
            if join.submitted:
                self.phase(f'后台流式合图已写入 {join.loaded}/{len(join.submitted)} 段（{join.size / 1024**2:.1f} MB）')
        except InterruptedError:
            raise
        except (RuntimeError, OSError, EOFError, MemoryError, ValueError, TimeoutError) as exc:
            self._join_disabled = True
            self._close_join()
            self.note(f'后台流式合图中断（{self._error_brief(exc)}），将改用已校验分段重新合并；封存封装无损失', 'WARNING')
        return None

    def _postprocess_final_stage(self, stage, digest, receipt, *, force_rewrite=False, merge_all_templates=False):
        """Apply optional Spec-1 shared original cell fill, omit_error_packages stripping, and/or multi-template merge."""
        from .excel import ERROR_FILTER_WHERE, SPEC1_FILTER_WHERE
        if is_ws_gate_enabled(self.ws_gate):
            err_cnt, fail_cnt, spec1_cnt = self._sync_effective_counts_from_ledger()
            self.report_packages(self.completed_count, fail_cnt, err_cnt, spec1_packages=spec1_cnt)
        spec1_orig_map = {}
        if self._ws_spec1:
            for cell_name, raw_payload in self.ledger.db.execute(
                f'select cell, payload from packages where {SPEC1_FILTER_WHERE} order by seq'
            ):
                try:
                    pos = json.loads(raw_payload).get('position_um')
                except (TypeError, ValueError):
                    pos = None
                if isinstance(pos, (list, tuple)) and len(pos) == 2:
                    spec1_orig_map[cell_name] = (float(pos[0]), float(pos[1]))
        bypass_orig_map = {}
        for cell_name, raw_payload in self.ledger.db.execute(
            "select cell, payload from packages where coalesce(json_extract(result,'$.bypass_shared_original'),0)=1 order by seq"
        ):
            if cell_name in spec1_orig_map:
                continue
            try:
                pos = json.loads(raw_payload).get('position_um')
            except (TypeError, ValueError):
                pos = None
            if isinstance(pos, (list, tuple)) and len(pos) == 2:
                bypass_orig_map[cell_name] = (float(pos[0]), float(pos[1]))
        omit_cells = []
        if self.omit_error_packages:
            omit_cells = [
                row[0]
                for row in self.ledger.db.execute(
                    f"select cell from packages where ({ERROR_FILTER_WHERE}) "
                    "and coalesce(json_extract(result,'$.ws_spec1_filled'),0)=0 "
                    "and coalesce(json_extract(result,'$.bypass_shared_original'),0)=0 order by seq"
                )
            ]
        pose_bin_groups = {}
        bin_follower_cells = set()
        if self._bin_members_by_rep:
            excluded_bin = set(omit_cells) | set(spec1_orig_map) | set(bypass_orig_map)
            for rep_seq, members in self._bin_members_by_rep.items():
                if not members:
                    continue
                rep_cell = members[0][1]
                rep_origin = members[0][2]
                qinfo = self._bin_meta_by_rep[rep_seq]
                for _s, f_cell, _pos in members[1:]:
                    bin_follower_cells.add(f_cell)
                surviving = [(m_cell, m_pos) for (_s, m_cell, m_pos) in members if m_cell not in excluded_bin]
                if surviving:
                    pose_bin_groups[rep_cell] = dict(
                        bin_cell=qinfo['bin_cell'],
                        rep_origin=rep_origin,
                        members=surviving,
                    )
        post_templates = list(self.templates) if (self._post_merge_templates or merge_all_templates) else []
        replace_cells = (
            [row[0] for row in self.ledger.db.execute('select cell from packages order by seq')]
            if (self._is_supplement and post_templates)
            else []
        )
        need_flatten = bool(
            (self._needs_post_package_cells or (not self.result_options and self._needs_package_cells))
            and not self.create_cells
        )
        unmeasured_sites = [] if self._is_supplement else list(self._unmeasured_original_sites)
        need_layer_def_check = bool(self._required_via_route_layers)
        need_mark_inject = has_drawable_marks(self._marks)
        if not need_mark_inject:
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
        if (not spec1_orig_map and not bypass_orig_map and not pose_bin_groups and not omit_cells
                and not post_templates and not need_flatten and not unmeasured_sites
                and not need_layer_def_check and not need_mark_inject and not force_rewrite):
            return stage, digest, receipt
        for tpath in post_templates:
            expected = self.template_digests.get(tpath)
            if expected and sha256(tpath, self.stop) != expected:
                raise ValueError(f'合并期间模板图纸发生变化：{Path(tpath).name}，请重新创建任务')
        from .backend_template import merge_templates_into_oas
        options = self.result_options or {}
        compact = bool(options.get('compact'))
        level = options.get('level', 6) if compact else 3
        final_stage = Path(stage).with_name('FinalPost.oas')
        server_info = self.ledger.get('server_info') or self.ledger.get('nominal_geometry') or {}
        orig_builder = (
            (lambda out_lib, used: build_original_cell_in_library(
                out_lib, self.project, server_info, used_names=used,
                layer_definition=self._layer_definition, project_root=self._project_root,
                result_options=self.result_options,
            ))
            if (spec1_orig_map or bypass_orig_map or unmeasured_sites) else None
        )
        extra_common_injector = None
        if need_layer_def_check:
            excluded_cells = set(omit_cells) | set(spec1_orig_map) | set(bypass_orig_map) | bin_follower_cells
            surviving_positions = {}
            for cname, raw_payload in self.ledger.db.execute('select cell, payload from packages order by seq'):
                if cname in excluded_cells:
                    continue
                try:
                    pos = json.loads(raw_payload).get('position_um')
                except (TypeError, ValueError):
                    pos = None
                if isinstance(pos, (list, tuple)) and len(pos) == 2:
                    surviving_positions[cname] = (float(pos[0]), float(pos[1]))
            if surviving_positions:
                extra_common_injector = lambda out_lib, out_top: inject_missing_via_route_into_g_common(
                    out_lib,
                    out_top,
                    self.project,
                    server_info,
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
        self.phase('正在后处理最终 OAS（G_COMMON 补层 / G_ORIGINAL / G_BIN / G_MARK / 模板合并 / 展平）', stage_fraction=0.82)
        stats = merge_templates_into_oas(
            stage,
            post_templates,
            final_stage,
            self.stop,
            omit_package_cells=omit_cells,
            replace_package_cells=replace_cells,
            replace_with_original_cells=spec1_orig_map,
            add_bypass_original_cells=bypass_orig_map,
            add_unmeasured_original_cells=unmeasured_sites,
            pose_bin_groups=pose_bin_groups,
            original_cell_builder=orig_builder,
            extra_common_injector=extra_common_injector,
            mark_injector=mark_injector,
            flatten_packages=need_flatten,
            create_cells=self.create_cells,
            level=level,
            compact=compact,
            force_rewrite=bool(force_rewrite),
            on_progress=lambda detail: self.phase(detail, stage_fraction=0.92),
        )
        if stats.get('empty_source_common_layers'):
            empty_names = '、'.join(stats['empty_source_common_layers'])
            self.note(f'图层定义中的以下过孔/线路层在源图纸内无有效图形，仅保留图层名元数据：{empty_names}', 'WARNING')
        m_stats = stats.get('mark_info') if isinstance(stats.get('mark_info'), dict) else {}
        if m_stats.get('error'):
            self.note(
                f'写入 G_MARK 失败（已跳过添加 Mark 环节并继续输出大板 OAS）：{m_stats["error"]}',
                'WARNING',
            )
        if m_stats.get('skipped_count'):
            self.note(f'Mark 表格中有 {m_stats["skipped_count"]} 行缺少完整形状/坐标/有效尺寸，已跳过绘制', 'WARNING')
        if not stats.get('rewrote_oas', True):
            self.phase('最终 OAS 图层核验通过（无需重写）', stage_fraction=1.0)
            return stage, digest, receipt
        self.phase('最终 OAS 后处理完成', stage_fraction=1.0)
        digest = file_stamp(final_stage)
        self._remember_digest(final_stage, digest)
        receipt = dict(receipt, path=str(final_stage), bytes=final_stage.stat().st_size, create_cells=self.create_cells)
        if stats.get('added_bypass_original'):
            receipt['bypass_original_packages'] = stats['added_bypass_original']
            receipt['nominal_packages'] = int(receipt.get('nominal_packages', 0) or 0) + int(stats['added_bypass_original'])
            receipt['cells'] = int(receipt.get('cells', 0) or 0) + int(stats['added_bypass_original'])
            receipt['original_cell_name'] = stats.get('original_cell_name', '')
            self.note(
                f'已将 {stats["added_bypass_original"]} 个忽略重构封装摆放为单一共享原始图形 Cell'
                f'（{stats.get("original_cell_name") or "G_ORIGINAL"}）'
            )
        if stats.get('pose_bin_unique_cells') or self._pose_bin_stats:
            receipt['pose_bin_unique_cells'] = int(stats.get('pose_bin_unique_cells', 0) or 0)
            receipt['pose_bin_expanded_packages'] = int(stats.get('pose_bin_expanded_packages', 0) or 0)
            if self._pose_bin_stats:
                receipt['pose_bin_summary'] = dict(
                    self._pose_bin_stats,
                    output_unique_cells=receipt['pose_bin_unique_cells'],
                    output_expanded_packages=receipt['pose_bin_expanded_packages'],
                )
            # Align final logical failure count with expanded bucket members for validate_failure_receipt.
            receipt['failed_packages'] = int(self.ledger.get('failed_packages', 0) or 0)
            receipt['cells'] = int(self.total)
            self.note(
                f'姿态量化分桶已展开写入最终 OAS：{receipt["pose_bin_expanded_packages"]} 个封装共享 '
                f'{receipt["pose_bin_unique_cells"]} 个 G_BIN_* Cell'
            )
        elif self._local_bypass_seqs:
            receipt['cells'] = int(self.total)
        if stats.get('injected_common_layers'):
            injected_list = list(stats['injected_common_layers'])
            common_cname = stats.get('injected_common_cell') or 'G_COMMON'
            receipt['injected_common_layers'] = injected_list
            receipt['injected_common_cell'] = common_cname
            src_tag = f'（来源：{self._layer_def_source}）' if self._layer_def_source else ''
            self.note(
                f'已按图层定义{src_tag}将未参与重构的 {len(injected_list)} 个过孔/线路层'
                f'（{"、".join(injected_list)}）写入共享 Cell {common_cname}（共 {stats.get("injected_common_polygons", 0)} 图元）'
            )
        if stats.get('replaced_with_original'):
            receipt['spec1_packages'] = stats['replaced_with_original']
            receipt['original_cell_name'] = stats.get('original_cell_name', '')
            self.note(
                f'已按「超出规格1自动填充原始图形」将 {stats["replaced_with_original"]} 个超规格1封装'
                f'替换为共享原始图形 Cell（{stats.get("original_cell_name") or "G_ORIGINAL"}）'
            )
        if stats.get('added_unmeasured_original'):
            receipt['unmeasured_original_packages'] = stats['added_unmeasured_original']
            receipt['original_cell_name'] = stats.get('original_cell_name', '')
            self.note(
                f'已按芯片理论位置坐标 Excel 为 {stats["added_unmeasured_original"]} 个无量测封装'
                f'在理论位置摆放共享原始封装 Cell（{stats.get("original_cell_name") or "G_ORIGINAL"}）'
            )
        if stats['omitted_packages']:
            receipt['omitted_error_packages'] = stats['omitted_packages']
            self.note(f'已按「不输出失效封装」从最终 OAS 留空 {stats["omitted_packages"]} 个 ERROR/FAIL 封装')
        if stats['merged_templates']:
            receipt['merged_templates'] = stats['merged_templates']
            if merge_all_templates and self.template and self.template_sha256:
                receipt['template_sha256'] = self.template_sha256
            extra = f'（自动替换旧失败封装 {stats["replaced_packages"]} 个）' if stats['replaced_packages'] else ''
            self.note(f'已合并 {stats["merged_templates"]} 份模板图纸至最终 OAS{extra}')
        if stats.get('unmatched_flat_templates'):
            names = '、'.join(stats['unmatched_flat_templates'])
            self.note(f'模板 {names} 为展平顶层图纸，未找到可替换的独立封装 Cell（请确认首轮输出是否已勾选「不输出失效封装」或「结果自动建Cell」）', 'WARNING')
        if m_stats.get('collision_reallocated'):
            self.note(
                f'图层定义中 G_MARK 指定层 {m_stats.get("requested_key")} 已被其他图形占用，'
                f'已自动改分配独立新层 {m_stats.get("layer_key")}（层名：{m_stats.get("layer_name")}）',
                'WARNING',
            )
        if m_stats.get('modified'):
            receipt['mark_cell'] = m_stats.get('cell_name', 'G_MARK')
            receipt['mark_count'] = int(m_stats.get('mark_count', 0))
            receipt['mark_sub_cells'] = int(m_stats.get('sub_cell_count', 0))
            receipt['mark_layer_key'] = str(m_stats.get('layer_key', ''))
            receipt['mark_layer_name'] = str(m_stats.get('layer_name', ''))
            receipt['mark_arc_points'] = int(m_stats.get('arc_points', self._mark_arc_points))
            self.note(
                f'已输出独立 Mark 总单元 {receipt["mark_cell"]}（共 {receipt["mark_count"]} 个 Mark，'
                f'合并为 {receipt["mark_sub_cells"]} 个共享子 Cell，独立图层 {receipt["mark_layer_name"]} '
                f'({receipt["mark_layer_key"]})，圆弧精度 {receipt["mark_arc_points"]} 边）'
            )
        return final_stage, digest, receipt

    def publish_segments(self, *, premerged_stage=None):
        ledger = self.ledger
        segments = ledger.get('sealed_segments', [])
        logical_sealed = len(self._local_bypass_seqs) + sum(
            segment.get('logical_cells', segment['receipt']['cells']) for segment in segments
        )
        if logical_sealed != self.total:
            raise ValueError('还有封装未封存，不能提交最终图纸')
        if not segments:
            # 100% of measured packages hit local bypass_limits -> synthesize minimal base OAS
            # and assemble all shared G_ORIGINAL references (plus templates/unmeasured/G_MARK).
            self.set_stage(6, '合并最终 OAS 图纸', f'全部 {self.total} 个封装命中忽略重构，直接摆放共享 G_ORIGINAL Cell', stage_fraction=0.5)
            run_dir = self.cache / 'Batches' / ledger.get('run_id')
            base_stage = self._synthesize_empty_base_oas(run_dir / 'BypassBase.oas')
            digest = file_stamp(base_stage)
            self._remember_digest(base_stage, digest)
            receipt = dict(
                path=str(base_stage),
                bytes=base_stage.stat().st_size,
                cells=0,
                nominal_packages=0,
                failed_packages=0,
                error_packages=0,
                error_rectangles=0,
                error2_rectangles=0,
                create_cells=self.create_cells,
                compress_output=self.compress_output,
            )
            stage, digest, receipt = self._postprocess_final_stage(
                base_stage, digest, receipt, force_rewrite=True, merge_all_templates=True,
            )
            self.validate_failure_receipt(receipt)
            ledger.set('publish', dict(stage=str(stage), sha256=digest, receipt=receipt))
            self.publish()
            return
        template_text = self.warp_template()[2] if self._is_diewarp and self.template else {}
        if premerged_stage is not None and Path(premerged_stage).is_file() and (len(segments) > 1 or template_text):
            stage = Path(premerged_stage)
            receipt = dict(segments[0]['receipt'], create_cells=self.create_cells)
            for field in ('error_layer', 'error2_layer', 'failure_layer', 'template_sha256'):
                if any(segment['receipt'].get(field) != receipt.get(field) for segment in segments):
                    raise ValueError('封存图纸的诊断图层或模板不一致')
            self.set_stage(6, '合并最终 OAS 图纸', '阶段性合图已保存 · 准备发布', stage_fraction=1.0)
            if not stage.is_file() or stage.stat().st_size <= 0:
                raise ValueError('阶段性合图 OAS 文件缺失或为空')
            digest = file_stamp(stage)
            self._remember_digest(stage, digest)
            for field in ('cells', 'nominal_packages', 'failed_packages', 'error_packages',
                          'error_rectangles', 'error2_rectangles', 'discarded_subgrid_fragments'):
                receipt[field] = sum(segment['receipt'].get(field, 0) for segment in segments)
            receipt.update(path=str(stage), bytes=stage.stat().st_size)
            if template_text:
                receipt['template_sha256'] = self.template_sha256
            receipt.pop('unique_geometry_cells', None)
            self._drain_ws_threads()
            self._ensure_ws_fallback_complete()
            stage, digest, receipt = self._postprocess_final_stage(stage, digest, receipt)
            self.validate_failure_receipt(receipt)
            ledger.set('publish', dict(stage=str(stage), sha256=digest, receipt=receipt))
            self.publish()
            return
        self.set_stage(5, '图形优化与过孔整理', f'准备整理 {len(segments)} 段')
        segments = self.optimized_segments(segments)
        receipt = dict(segments[0]['receipt'])
        stage = Path(segments[0]['stage'])
        digest = segments[0]['sha256']
        self.set_stage(6, '合并最终 OAS 图纸', f'共 {len(segments)} 段')
        joined_fast_level = False
        if len(segments) > 1 or template_text:
            from die_shift_studio.resources import resource_profile
            from .sealed_oas import _CBlockUnsupported, compose, compose_cblock, compose_streamed
            stage = stage.with_name('Joined.oas')
            for field in ('error_layer', 'error2_layer', 'failure_layer', 'template_sha256'):
                if any(segment['receipt'].get(field) != receipt.get(field) for segment in segments):
                    raise ValueError('封存图纸的诊断图层或模板不一致')
            options = self.result_options or {}
            compact = bool(options.get('compact'))
            level = options.get('level', 6) if compact else 3
            # If _postprocess_final_stage will definitely rewrite Joined.oas (flatten / post-templates /
            # omit_error / spec1), use fast level=1 for the intermediate Joined.oas to avoid double heavy zlib!
            will_post = self._will_postprocess_stage()
            if not will_post and (self.omit_error_packages or self._ws_spec1):
                from .excel import ERROR_FILTER_WHERE, SPEC1_FILTER_WHERE
                if self._ws_spec1 and ledger.db.execute(f'select 1 from packages where {SPEC1_FILTER_WHERE} limit 1').fetchone():
                    will_post = True
                elif self.omit_error_packages and ledger.db.execute(
                    f"select 1 from packages where ({ERROR_FILTER_WHERE}) and coalesce(json_extract(result,'$.ws_spec1_filled'),0)=0 limit 1"
                ).fetchone():
                    will_post = True
            join_level = 1 if will_post else level
            seg_bytes = sum(Path(segment['stage']).stat().st_size for segment in segments)
            prof_join = resource_profile()
            avail_mb_join = prof_join['available_memory_mb']
            if self.memory_mb:
                avail_mb_join = min(avail_mb_join, self.memory_mb)
            avail_bytes = avail_mb_join * 1024**2
            ram_ratio = .35 if (not self._global_queue_disabled() and is_lock_held(default_queue_lock_path('compute'))) else .45
            use_fast_compose = (self.total <= DEFAULT_SHARD_LIMIT) or (seg_bytes * 48 <= avail_bytes * ram_ratio)
            # If 1-core background CBlockJoin still has most segments un-loaded AND multi-core
            # compose_cblock can actually use >=2 workers, prefer parallel compose_cblock.
            bg_join = getattr(self, '_join', None)
            if bg_join is not None and len(segments) >= 4:
                try:
                    bg_join.poll()
                except Exception as exc:
                    self._close_join()
                    self._join_disabled = True
                    self.note(f'后台流式合图状态异常（{self._error_brief(exc)}），改用并行合图合并全部分段', 'WARNING')
                    bg_join = None
            if bg_join is not None and len(segments) >= 4:
                prof = resource_profile()
                largest_seg = max((Path(s['stage']).stat().st_size for s in segments), default=0)
                est_per_worker = max(192, math.ceil(largest_seg * 18 / 1024**2))
                cblock_avail_mb = min(prof['available_memory_mb'], self.memory_mb) if self.memory_mb else prof['available_memory_mb']
                cblock_cpu_ok = (self.workers >= 2) if self.workers else (prof['cpu'] >= 3)
                cblock_can_parallel = (cblock_cpu_ok and int(cblock_avail_mb * 0.45) // est_per_worker >= 2)
                if cblock_can_parallel and len(segments) - bg_join.loaded >= 4 and bg_join.loaded < len(segments) // 2:
                    self._close_join()
                    self._join_disabled = True
            early = self._advance_join(segments, final=True)
            if early is not None:
                stage = early
                joined_fast_level = bool(self._join_used_fast_level)
            else:
                joined_fast_level = bool(will_post and join_level < level)
                self._close_join()
                merged_ok = False
                if len(segments) >= 2:
                    try:
                        compose_cblock(
                            segments, stage, self.stop, level=join_level, compact=compact,
                            template_text=template_text,
                            on_progress=lambda text: self.phase(text, stage_fraction=0.5),
                            workers=self.workers, memory_mb=self.memory_mb,
                            no_global_queue=self._global_queue_disabled(),
                        )
                        merged_ok = True
                    except InterruptedError:
                        raise
                    except (_CBlockUnsupported, MemoryError, TimeoutError, RuntimeError, OSError) as exc:
                        gc.collect()
                        self.note(f'并行 CBLOCK 合图已切换至原生合图（{self._error_brief(exc)}）', 'WARNING')
                if not merged_ok:
                    if use_fast_compose:
                        try:
                            compose(segments, stage, self.stop, level=join_level, compact=compact,
                                    template_text=template_text, on_progress=self.phase)
                        except (MemoryError, RuntimeError) as exc:
                            if isinstance(exc, RuntimeError) and not self._is_memory_error(exc):
                                raise
                            gc.collect()
                            self.note(f'内存受限，自动切换流式低内存模式合并图纸：{exc}', 'WARNING')
                            compose_streamed(segments, stage, self.stop, join_level,
                                             template_text=template_text, on_progress=self.phase,
                                             workers=self.workers, memory_mb=self.memory_mb)
                    else:
                        compose_streamed(segments, stage, self.stop, join_level,
                                         template_text=template_text, on_progress=self.phase,
                                         workers=self.workers, memory_mb=self.memory_mb)
            if not stage.is_file() or stage.stat().st_size <= 0:
                raise ValueError('整合后的最终 OAS 文件缺失或为空')
            digest = file_stamp(stage)
            self._remember_digest(stage, digest)
            self.phase('最终 OAS 已保存 · 准备发布', stage_fraction=0.75 if self._will_postprocess_stage() else 1.0)
            for field in ('cells', 'nominal_packages', 'failed_packages', 'error_packages',
                          'error_rectangles', 'error2_rectangles', 'discarded_subgrid_fragments'):
                receipt[field] = sum(segment['receipt'].get(field, 0) for segment in segments)
            receipt.update(path=str(stage), bytes=stage.stat().st_size)
            if template_text:
                receipt['template_sha256'] = self.template_sha256
            receipt.pop('unique_geometry_cells', None)
        else:
            will_post_single = self._will_postprocess_stage() or self.omit_error_packages or self._ws_spec1
            self.phase('单段无需合并 · 已保存就绪', stage_fraction=0.75 if will_post_single else 1.0)
        self._drain_ws_threads()
        self._ensure_ws_fallback_complete()
        stage, digest, receipt = self._postprocess_final_stage(
            stage, digest, receipt, force_rewrite=joined_fast_level,
        )
        self.validate_failure_receipt(receipt)
        ledger.set('publish', dict(stage=str(stage), sha256=digest, receipt=receipt))
        self.publish()

    def publish(self):
        ledger = self.ledger
        record = ledger.get('publish')
        if not record:
            return False
        self.validate_failure_receipt(record.get('receipt'))
        if self.stop.is_set():
            raise InterruptedError('已停止发布；暂存文件保留供继续')
        self.set_stage(7, '原子替换与缓存清理', '归档旧结果并原子替换最终 OAS')
        stage = Path(record['stage'])
        digest = record['sha256']
        if self.output.is_file() and file_matches(self.output, digest, self.stop):
            pass  # previous rename succeeded before the journal commit
        elif stage.is_file() and file_matches(stage, digest, self.stop):
            previous = ledger.get('previous_output')
            if self.output.is_symlink():
                raise ValueError('目标输出路径为符号链接，已保留新旧输出等待人工处理')
            if self.output.exists() and not self.output.is_file():
                raise ValueError('目标输出路径已被同名文件夹占用，已保留暂存结果等待处理')
            if self.stop.is_set():
                raise InterruptedError('已停止发布；旧输出未替换')

            def _archive_existing_output():
                st = self.output.stat()
                out_stat = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                out_size = st.st_size
                current_stamp = f'file:{st.st_size}:{st.st_mtime_ns}'
                same_as_previous = (previous is not None and file_matches(self.output, previous, self.stop))
                archived_token = previous if same_as_previous else current_stamp
                if self.managed_output or not same_as_previous:
                    history_dir = self.cache / 'History' / ledger.get('run_id')
                    history_dir.mkdir(parents=True, exist_ok=True)
                    prev_entry = (record.get('archived_outputs') or {}).get(str(self.output)) or {}
                    archive = history_dir / self.output.name
                    need_archive = True
                    if prev_entry.get('path') and prev_entry.get('sha256') == archived_token:
                        prev_path = Path(prev_entry['path'])
                        prev_astamp = prev_entry.get('archive_stamp')
                        if prev_path.is_file() and (
                            (prev_astamp and file_matches(prev_path, prev_astamp, self.stop))
                            or file_matches(prev_path, archived_token, self.stop)
                            or file_matches(prev_path, current_stamp, self.stop)
                        ):
                            archive = prev_path
                            need_archive = False
                    if need_archive and archive.exists():
                        if archive.is_file() and (
                            file_matches(archive, archived_token, self.stop)
                            or file_matches(archive, current_stamp, self.stop)
                        ):
                            need_archive = False
                        else:
                            archive = history_dir / f'{self.output.stem}_{uuid.uuid4().hex[:8]}{self.output.suffix}'
                    if need_archive:
                        arch_stamp = archive_file(self.output, archive, self.stop)
                        if not archive.is_file() or archive.stat().st_size != out_size:
                            raise ValueError('旧结果归档大小校验不符，未覆盖目标')
                    else:
                        arch_stamp = file_stamp(archive)
                    self._remember_digest(archive, archived_token)
                    archived_map = dict(record.get('archived_outputs') or {})
                    archived_map[str(self.output)] = dict(
                        path=str(archive), sha256=archived_token, archive_stamp=arch_stamp,
                    )
                    record['archived_outputs'] = archived_map
                    ledger.set('publish', record)
                    if not same_as_previous:
                        self.note(
                            f'检测到目标输出与任务启动时不一致，已自动将当前旧目标完整归档至 {archive} 后继续发布新结果',
                            'WARNING',
                        )
                return out_stat

            out_stat = None
            if self.output.is_file():
                out_stat = _archive_existing_output()
            elif previous is not None:
                self.note('任务启动时的旧目标文件已不存在，直接发布新结果', 'INFO')
            if self.stop.is_set():
                raise InterruptedError('已停止发布；旧输出未替换')
            # Guard against a concurrent write landing on self.output during archive_file().
            if self.output.is_file():
                st_now = self.output.stat()
                now_stat = (st_now.st_dev, st_now.st_ino, st_now.st_size, st_now.st_mtime_ns)
                if out_stat is None or now_stat != out_stat:
                    _archive_existing_output()
            if self.stop.is_set():
                raise InterruptedError('已停止发布；旧输出未替换')
            atomic_replace(stage, self.output, self.stop, replace_fn=os.replace, unlink_source=False)
            if self.output.is_file():
                post_stamp = file_stamp(self.output)
                if post_stamp != digest:
                    record['sha256'] = post_stamp
                    ledger.set('publish', record)
            # Only unlink stage (when EXDEV copied instead of renaming) after publish receipt is updated.
            if stage.exists() and stage != self.output:
                try:
                    stage.unlink(missing_ok=True)
                except OSError:
                    pass
        else:
            raise ValueError('已完成批次文件缺失或校验不符，请保留日志检查磁盘')
        if self.managed_output:
            # Legacy partials and ancillary files are retained in Cache, never
            # deleted. Repeat safely after a crash between rename and receipt.
            protected_wf = set()
            for env_key in ('PLP_WF_STATUS_FILE', 'PLP_WF_RESULT_FILE', 'PLP_WF_CANCEL_FILE', 'REALDATA_CANCEL_FILE'):
                raw_p = (os.environ.get(env_key) or '').strip()
                if raw_p and '\x00' not in raw_p:
                    try:
                        protected_wf.add(Path(os.path.expandvars(raw_p)).expanduser().resolve())
                    except (OSError, ValueError):
                        pass
            archive = self.cache / 'History' / ledger.get('run_id') / 'OtherOutputFiles'
            for extra in list(self.output.parent.iterdir()):
                if extra == self.output:
                    continue
                try:
                    if extra.resolve() in protected_wf:
                        continue
                except OSError:
                    pass
                if self.stop.is_set():
                    break
                archive.mkdir(parents=True, exist_ok=True)
                destination = archive / extra.name
                if destination.exists():
                    destination = archive / (uuid.uuid4().hex + '_' + extra.name)
                try:
                    atomic_replace(extra, destination, self.stop, replace_fn=os.replace, attempts=4)
                    self.note(f'旧Output附属文件归档：{extra.name} → {destination}')
                except InterruptedError:
                    break
                except OSError as exc:
                    self.note(
                        f'旧Output附属文件暂无法归档（{extra.name}：{self._error_brief(exc)}），最终 OAS 已成功保存',
                        'WARNING',
                    )
        else:
            # Even for custom non-Output directories, archive any stale legacy *_ERROR.xlsx (V168+ no longer emits it).
            try:
                from .excel import error_excel_path
                prev_err = error_excel_path(self.output)
                if prev_err.is_file():
                    archive = self.cache / 'History' / ledger.get('run_id') / 'OtherOutputFiles'
                    archive.mkdir(parents=True, exist_ok=True)
                    destination = archive / prev_err.name
                    if destination.exists():
                        destination = archive / (uuid.uuid4().hex + '_' + prev_err.name)
                    atomic_replace(prev_err, destination, self.stop, replace_fn=os.replace, attempts=4)
                    self.note(f'旧 ERROR 筛选表已归档：{prev_err.name} → {destination}')
            except Exception:
                pass
        with ledger.db:
            ledger.db.execute("update packages set state=case when state in ('computed_with_issues','saved_with_issues','committed_with_issues') then 'committed_with_issues' else 'committed' end")
        record['error_excel'] = ''
        record['error_excel_rows'] = 0
        ledger.set('publish', record)
        self.phase('最终 OAS 已落盘 · 正在输出良率报表与芯片失效检查 Map', stage_fraction=0.55)
        panel_reports = None
        try:
            from .panel_reports import export_panel_reports
            panel_reports = export_panel_reports(
                ledger, self.output, project_path=self.project, stop=self.stop, log=self.note,
            )
            record['yield_excel'] = panel_reports['yield_excel']
            record['txt_maps'] = panel_reports['txt_maps']
            ledger.set('publish', record)
        except Exception as exc:
            self.note(f'自动导出良率报表/芯片失效检查 Map 失败（最终 OAS 已成功保存）：{self._error_brief(exc)}', 'WARNING')
        map_image_path = ''
        if self.save_final_map:
            self.phase('正在保存高清最终状态 Map 截图', stage_fraction=0.82)
            try:
                from .map_snapshot import export_final_map_image
                written_map = export_final_map_image(
                    ledger,
                    self.output,
                    theory_coords_path=str(self.theory_coords or ''),
                    min_width_um=self.min_width_um,
                    min_spacing_um=self.min_spacing_um,
                    spec1_packages=int(ledger.get('spec1_packages', 0) or 0),
                    stop=self.stop,
                    log=self.note,
                )
                map_image_path = str(written_map) if written_map is not None else ''
            except InterruptedError:
                self.note('收到停止信号，已跳过最终状态 Map 截图保存（最终 OAS 已成功保存）', 'WARNING')
            except Exception as exc:
                self.note(f'自动保存最终状态 Map 截图失败（最终 OAS 已成功保存）：{self._error_brief(exc)}', 'WARNING')
        elif not self.managed_output:
            from .map_snapshot import archive_stale_final_map_image
            archive_stale_final_map_image(
                self.output, self.cache / 'History' / ledger.get('run_id') / 'OtherOutputFiles',
                stop=self.stop, log=self.note,
            )
        record['map_image'] = map_image_path
        ledger.set('publish', record)
        self.phase('正在清理临时缓存并提交任务状态', stage_fraction=0.95)
        ledger.set('recovery_limits', None)
        ledger.set('elapsed_seconds', self._current_elapsed())
        ledger.set('state', 'completed')
        # Clean up temporary per-run batch shards now that the final OAS
        # is atomically published. Cache/History is preserved untouched.
        run_id = ledger.get('run_id')
        if run_id:
            safe_rmtree(self.cache / 'Batches' / run_id, ignore_errors=True)
        nominal=ledger.get('nominal_packages',0)
        self.set_stage(8, '本轮任务完成', f'共 {ledger.get("count")} 封装 · 最终 OAS 已保存')
        self.note(f'完成：{ledger.get("count")}封装（原图直出{nominal}），{self.output}')
        if panel_reports is not None:
            self.note(f'良率报表已输出：{panel_reports["yield_excel"]}；芯片失效检查 Map {len(panel_reports["txt_maps"])} 份')
        if map_image_path:
            self.note(f'最终状态 Map 截图已保存：{map_image_path}')
        serious = ledger.get('error2_rectangles', 0)
        ordinary = ledger.get('error_rectangles', 0) - serious
        eff_errors = ledger.get('effective_error_packages')
        if eff_errors is None:
            eff_errors = max(ledger.get('failed_packages', 0), ledger.get('issue_packages', 0))
        eff_failed = ledger.get('effective_failed_packages')
        if eff_failed is None:
            eff_failed = ledger.get('failed_packages', 0)
        spec1_cnt = ledger.get('spec1_packages', 0)
        ws_note = (f' · 整面最窄 W/S:{self.min_width_um:.2f}/{self.min_spacing_um:.2f} μm'
                   if self.min_width_um is not None and self.min_spacing_um is not None else '')
        spec1_note = f' · 超规格1 {spec1_cnt}封装' if self._ws_spec1 or spec1_cnt else ''
        self.note(f'含问题{eff_errors}封装 · ERROR {ordinary} · ERROR2 {serious} · FAIL {eff_failed}封装{spec1_note}{ws_note}')
        self.report_packages(self.total, eff_failed, eff_errors, published=True, spec1_packages=spec1_cnt)
        return True

    def publish_reports_only(self):
        """Finalize a TransInfo-less partitions-only run: export yield reports & failure maps without writing any OAS."""
        ledger = self.ledger
        segments = ledger.get('sealed_segments', [])
        logical_sealed = len(self._local_bypass_seqs) + sum(
            segment.get('logical_cells', segment['receipt']['cells']) for segment in segments
        )
        if logical_sealed != self.total:
            raise ValueError('还有封装未完成计算，不能输出最终统计报告')
        self.set_stage(5, '跳过正式图纸优化（仅统计模式）', '缺少 TransInfo 信息，跳过图纸优化与合图环节', stage_fraction=0.5)
        self._drain_ws_threads()
        self._ensure_ws_fallback_complete()
        self.set_stage(7, '输出良率报表与失效分布（不输出图纸）', '正在汇总逐象限良率与失效分布统计', stage_fraction=0.25)

        from .excel import ERROR_FILTER_WHERE, FAIL_FILTER_WHERE, SPEC1_FILTER_WHERE
        eff_errors = ledger.db.execute(f'select count(*) from packages where {ERROR_FILTER_WHERE}').fetchone()[0]
        eff_failed = ledger.db.execute(f'select count(*) from packages where {FAIL_FILTER_WHERE}').fetchone()[0]
        spec1_cnt = ledger.db.execute(f'select count(*) from packages where {SPEC1_FILTER_WHERE}').fetchone()[0]
        eff_errors = max(eff_failed, spec1_cnt, eff_errors)
        raw_failed = int(ledger.get('failed_packages', 0) or 0)
        raw_issue = int(ledger.get('issue_packages', 0) or 0)
        ledger.set('effective_error_packages', eff_errors)
        ledger.set('effective_failed_packages', eff_failed)
        ledger.set('spec1_packages', spec1_cnt)
        ledger.set('issue_packages', max(raw_issue, eff_errors))
        ledger.set('failed_packages', max(raw_failed, eff_failed))
        ledger.set('display_progress', [self.total, eff_failed])

        with ledger.db:
            ledger.db.execute(
                "update packages set state=case when state in "
                "('computed_with_issues','saved_with_issues','committed_with_issues') "
                "then 'committed_with_issues' else 'committed' end"
            )

        run_id = ledger.get('run_id') or uuid.uuid4().hex
        history_dir = self.cache / 'History' / run_id
        record = dict(
            no_layout_output=True,
            output='',
            error_excel='',
            error_excel_rows=0,
            receipt=dict(
                cells=self.total,
                bypass_original_packages=len(self._local_bypass_seqs),
                pose_bin_summary=self._pose_bin_stats or ledger.get('pose_bin_summary'),
            ),
        )
        ledger.set('publish', record)

        self.phase('正在输出良率报表与芯片失效检查 Map（不输出正式 OAS 图纸）', stage_fraction=0.55)
        from .panel_reports import export_panel_reports
        panel_reports = export_panel_reports(
            ledger, self.output, project_path=self.project,
            archive_dir=history_dir, stop=self.stop, log=self.note,
        )
        record['yield_excel'] = panel_reports['yield_excel']
        record['txt_maps'] = panel_reports['txt_maps']
        ledger.set('publish', record)

        map_image_path = ''
        if self.save_final_map:
            self.phase('正在保存高清最终状态 Map 截图', stage_fraction=0.82)
            try:
                from .map_snapshot import export_final_map_image
                written_map = export_final_map_image(
                    ledger,
                    self.output,
                    theory_coords_path='',
                    min_width_um=self.min_width_um,
                    min_spacing_um=self.min_spacing_um,
                    spec1_packages=spec1_cnt,
                    stop=self.stop,
                    log=self.note,
                )
                map_image_path = str(written_map) if written_map is not None else ''
            except InterruptedError:
                self.note('收到停止信号，已跳过最终状态 Map 截图保存', 'WARNING')
            except Exception as exc:
                self.note(f'自动保存最终状态 Map 截图失败：{self._error_brief(exc)}', 'WARNING')
        record['map_image'] = map_image_path
        ledger.set('publish', record)

        self.phase('正在清理临时计算缓存并提交任务状态', stage_fraction=0.95)
        ledger.set('recovery_limits', None)
        ledger.set('elapsed_seconds', self._current_elapsed())
        ledger.set('state', 'completed')
        if run_id:
            safe_rmtree(self.cache / 'Batches' / run_id, ignore_errors=True)

        nominal = ledger.get('nominal_packages', 0)
        self.set_stage(8, '本轮任务完成', f'共 {ledger.get("count")} 封装 · 仅输出良率报表与失效分布（未输出图纸）')
        self.note(f'完成（仅统计模式，未输出正式 OAS 图纸）：共 {ledger.get("count")} 封装（原图直出 {nominal}）')
        if panel_reports is not None:
            self.note(f'良率报表已输出：{panel_reports["yield_excel"]}；芯片失效检查 Map {len(panel_reports["txt_maps"])} 份')
        if map_image_path:
            self.note(f'最终状态 Map 截图已保存：{map_image_path}')
        serious = ledger.get('error2_rectangles', 0)
        ordinary = ledger.get('error_rectangles', 0) - serious
        ws_note = (f' · 整面最窄 W/S:{self.min_width_um:.2f}/{self.min_spacing_um:.2f} μm'
                   if self.min_width_um is not None and self.min_spacing_um is not None else '')
        spec1_note = f' · 超规格1 {spec1_cnt}封装' if self._ws_spec1 or spec1_cnt else ''
        self.note(f'含问题{eff_errors}封装 · ERROR {ordinary} · ERROR2 {serious} · FAIL {eff_failed}封装{spec1_note}{ws_note}')
        self.report_packages(self.total, eff_failed, eff_errors, published=True, spec1_packages=spec1_cnt)
        return True

    def completed_result(self):
        ledger = self.ledger
        stats = ledger.completion_counts()
        self.note('完成报告\n' + completion_text(stats))
        eff_errors = ledger.get('effective_error_packages')
        if eff_errors is None:
            eff_errors = max(ledger.get('failed_packages', 0), ledger.get('issue_packages', 0))
        eff_failed = ledger.get('effective_failed_packages')
        if eff_failed is None:
            eff_failed = ledger.get('failed_packages', 0)
        pub = ledger.get('publish') or {}
        is_no_layout = bool(self.no_layout_output or pub.get('no_layout_output') or ledger.get('no_layout_output'))
        return {'state': 'completed', 'output': '' if is_no_layout else str(self.output),
                'no_layout_output': is_no_layout,
                'chip_summary': stats,
                'error_excel': '',
                'yield_excel': pub.get('yield_excel', ''),
                'txt_maps': pub.get('txt_maps', []),
                'map_image': pub.get('map_image', ''),
                'min_width_um': self.min_width_um, 'min_spacing_um': self.min_spacing_um,
                'issue_packages': eff_errors, 'failed_packages': eff_failed,
                'spec1_packages': ledger.get('spec1_packages', 0),
                'nominal_packages': ledger.get('nominal_packages', 0),
                'bypass_original_packages': int((pub.get('receipt') or {}).get('bypass_original_packages', 0) or 0),
                'pose_bin_summary': (pub.get('receipt') or {}).get('pose_bin_summary') or ledger.get('pose_bin_summary'),
                'unmeasured_original_packages': int((pub.get('receipt') or {}).get('unmeasured_original_packages', 0) or 0),
                'injected_common_layers': list((pub.get('receipt') or {}).get('injected_common_layers') or []),
                'mark_cell': str((pub.get('receipt') or {}).get('mark_cell') or ''),
                'mark_count': int((pub.get('receipt') or {}).get('mark_count', 0) or 0),
                'mark_sub_cells': int((pub.get('receipt') or {}).get('mark_sub_cells', 0) or 0),
                'mark_layer_key': str((pub.get('receipt') or {}).get('mark_layer_key') or ''),
                'mark_layer_name': str((pub.get('receipt') or {}).get('mark_layer_name') or ''),
                'error_rectangles': ledger.get('error_rectangles', 0),
                'error2_rectangles': ledger.get('error2_rectangles', 0)}

    def run(self):
        if not self.database.is_file():
            raise FileNotFoundError('任务数据库不存在')
        self.output.parent.mkdir(parents=True, exist_ok=True)
        locks = self.cache / 'Locks'
        locks.mkdir(parents=True, exist_ok=True)
        key = str(self.output.parent if self.managed_output else self.output)
        lock = locks / hashlib.sha256(os.path.normcase(key).encode()).hexdigest()
        task_root = next((parent.parent for parent in self.database.parents if parent.name == 'Tasks'), self.database.parent)
        task_locks = task_root / 'Cache' / 'Locks'
        task_locks.mkdir(parents=True, exist_ok=True)
        task_lock = task_locks / ('task-' + hashlib.sha256(os.path.normcase(str(self.database)).encode()).hexdigest())
        with Lease(task_lock), Lease(lock):
            self.ledger = Ledger(self.database)
            ledger = self.ledger
            try:
                self.set_stage(1, '核对配置与输入', '载入任务账本与冻结设置')
                from .quadrants import is_partitions_only_measurement
                self.no_layout_output = bool(
                    self._no_layout_output_explicit
                    or ledger.get('no_layout_output')
                    or is_partitions_only_measurement(ledger.get('measurement'))
                )
                if self.no_layout_output:
                    ledger.set('no_layout_output', True)
                    self.compress_output = None
                    self.result_options = None
                    self.template = None
                    self.templates = []
                    self._post_merge_templates = False
                    self._layer_definition = None
                    self._layer_def_source = ''
                    self._required_via_route_layers = []
                    self._marks = []
                    self._marks_explicit = False
                    self._unmeasured_original_sites = []
                    self._theory_meta = None
                    self.theory_coords = None
                    self.backend_cells = (
                        self.create_cells
                        or self._needs_package_cells
                        or ws_gate_needs_per_package_ws(self.ws_gate)
                    )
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
                            f'；其中未参与重构层 {len(non_rec)} 个（{"、".join(non_rec)}）将自动写入 G_COMMON'
                            if non_rec else '（全部过孔/线路层均已核验）'
                        )
                        mark_row = ld_sum.get('mark_layer')
                        mark_tag = (
                            f'；G_MARK 层名：{mark_row.get("name") or "G_MARK"}'
                            if isinstance(mark_row, dict) else ''
                        )
                        self.note(
                            f'已载入图层定义{src_tag}：共 {ld_sum["total_via_route"]} 个过孔/线路层{non_rec_tag}{mark_tag}'
                        )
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
                        self.note('未检测到图层定义（.layerdef.json / 启动配置 / 工程内嵌），将仅输出计算后端自身导出的图层')
                self.total = ledger.get('count', 0)
                if not self.total:
                    raise ValueError('数据库没有完整导入的封装')
                self.completed_count = 0
                self.sealed_count = int(ledger.get('local_bypass_count', 0) or 0) + sum(
                    seg.get('logical_cells', seg.get('receipt', {}).get('cells', 0))
                    for seg in (ledger.get('sealed_segments') or [])
                )
                self.failed_count = 0
                self.error_count = 0
                self.spec1_count = 0
                saved_ws = ledger.get('min_ws')
                if isinstance(saved_ws, list) and len(saved_ws) == 2:
                    self._update_ws(saved_ws[0], saved_ws[1])
                self._elapsed_base = float(ledger.get('elapsed_seconds', 0.0) or 0.0)
                self._run_started = time.monotonic()
                init_completed, init_failed = ledger.get('display_progress', [0, 0])
                init_completed = max(init_completed, self.sealed_count)
                init_errors = ledger.get('effective_error_packages')
                if init_errors is None:
                    init_errors = ledger.get('issue_packages', 0)
                self.report_packages(init_completed, init_failed, init_errors, spec1_packages=ledger.get('spec1_packages', 0))
                self.production = bool(ledger.get('measurement'))
                if self.managed_output:
                    protected = [Path(self.project), self.database]
                    protected.extend(Path(item['path']) for item in ledger.get('sources', []))
                    try:
                        project_data = json.loads(Path(self.project).read_bytes())
                        source = Path(project_data.get('gds_path', ''))
                        protected.append(source if source.is_absolute() else Path(self.project).parent / source)
                    except (OSError, ValueError):
                        pass  # Service validates the actual source before compute.
                    if any(path.resolve().is_relative_to(self.output.parent) for path in protected):
                        raise ValueError('输入或任务记录位于Output内；请移至项目输入目录后创建任务')
                supplement_meta = ledger.get('supplement')
                self._supplement_meta = (
                    supplement_meta
                    if isinstance(supplement_meta, dict) and supplement_meta.get('mode') == 'supplement'
                    else None
                )
                self._is_supplement = self._supplement_meta is not None
                self._has_scheme2_base = bool(
                    self._is_supplement and self._supplement_meta.get('has_compensation_report')
                )
                self._post_merge_templates = (
                    False if self.no_layout_output
                    else (len(self.templates) >= 2 or (bool(self.templates) and self._is_supplement))
                )
                if self._post_merge_templates:
                    self.template = None
                from .theory_coords import commit_run_theory_coords, prepare_run_theory_coords
                theory_plan = (
                    dict(summary=None, sites=[], commit_kind='none')
                    if self.no_layout_output else
                    prepare_run_theory_coords(
                        ledger, self.theory_coords, stop=self.stop, progress=self.progress,
                        is_supplement=self._is_supplement,
                    )
                )
                self._theory_meta = theory_plan['summary']
                self._unmeasured_original_sites = list(theory_plan['sites'])
                config = dict(endpoint=self.endpoint, project=self.project, output=str(self.output))
                if self.no_layout_output:
                    config['no_layout_output'] = True
                if not self.create_cells:
                    config['create_cells'] = False
                if self.omit_error_packages:
                    config['omit_error_packages'] = True
                if self.compress_output is not None:
                    config['compress_output'] = self.compress_output
                if self.bypass_limits:
                    if self.production and not ledger.get('measured_max_available'):
                        raise ValueError('旧实测任务缺少原始偏移摘要，请重新创建任务后使用原图直出')
                    config['bypass_limits'] = self.bypass_limits
                if self.skip_drc_limits:
                    if self.production and not ledger.get('measured_max_available'):
                        raise ValueError('旧实测任务缺少原始偏移摘要，请重新创建任务后使用忽略DRC')
                    config['skip_drc_limits'] = self.skip_drc_limits
                if self.pose_bin_limits:
                    config['pose_bin_limits'] = list(self.pose_bin_limits)
                ws_entry = ws_gate_config_entry(self.ws_gate)
                if ws_entry is not None:
                    config['ws_gate'] = ws_entry
                if self._theory_meta is not None:
                    config['theory_coords'] = self._theory_meta['path']
                    config['theory_coords_sha256'] = self._theory_meta['sha256']
                if self._post_merge_templates:
                    digests = {}
                    for tpath in self.templates:
                        digest = sha256(tpath, self.stop)
                        expected = self.expected_template_digests.get(tpath)
                        if expected is None and len(self.templates) == 1:
                            expected = self.template_sha256
                        if expected is not None and digest != expected:
                            raise ValueError(f'模板图纸内容已改变（{Path(tpath).name}），请重新创建任务')
                        digests[tpath] = digest
                    self.template_digests = digests
                    config.update(templates=list(self.templates), template_digests=dict(digests))
                elif self.template:
                    digest = sha256(self.template,self.stop)
                    expected = self.template_sha256 or self.expected_template_digests.get(self.template)
                    if expected is not None and digest != expected:
                        raise ValueError('模板图纸内容已改变，请重新创建任务')
                    self.template_sha256 = digest
                    self.template_digests = {self.template: digest}
                    config.update(template=self.template,template_sha256=digest)
                previous = ledger.get('config')
                if self.result_options and (not previous or 'result_options' in previous):
                    config['result_options'] = self.result_options
                elif previous and self.result_options:
                    # A resumed V112 task keeps its original geometry policy.
                    self.result_options = None
                    self.backend_cells = self.create_cells or self._needs_package_cells
                if previous and previous != config:
                    raise ValueError('继续任务须使用原入口、工程、输出路径、阈值和结果图纸设置')
                # Only mutate packages / theory_packages / meta['theory_coords'] AFTER config compatibility passes.
                self._theory_meta, self._unmeasured_original_sites = commit_run_theory_coords(ledger, theory_plan)
                if self._theory_meta is not None:
                    if self._is_supplement:
                        self.note('补充运行模式沿用 Template 整板底图，保持原封装坐标且不重复叠加无量测原始封装 Cell')
                    else:
                        from .theory_coords import format_alignment_note
                        self.note(
                            f'已加载芯片理论位置坐标：理论封装 {self._theory_meta["count"]} 颗，'
                            f'匹配实测 {self._theory_meta["matched"]} 颗，'
                            f'待摆共享原始封装 Cell {len(self._unmeasured_original_sites)} 颗'
                            f'{format_alignment_note(self._theory_meta)}'
                        )
                        align_warn = (self._theory_meta.get('align_summary') or {}).get('warning')
                        if align_warn:
                            self.note(align_warn, 'WARNING')
                if not ledger.get('config'):
                    ledger.set('previous_output', file_stamp(self.output) if self.output.is_file() else None)
                    # Config is the initialization commit marker; cancellation
                    # during initialization must leave this retryable.
                    ledger.set('config', config)
                self._prepare_compression_plan()
                if ledger.get('publish'):
                    if self.no_layout_output:
                        if ledger.get('state') == 'completed':
                            return self.completed_result()
                        finalize_guard = (GlobalRunQueue(role='finalize', stop=self.stop, progress=self.progress,
                                                         disabled=self._global_queue_disabled())
                                          if isinstance(self.transport, Transport) else nullcontext())
                        with finalize_guard:
                            if self.publish_reports_only():
                                return self.completed_result()
                    finalize_guard = (GlobalRunQueue(role='finalize', stop=self.stop, progress=self.progress,
                                                     disabled=self._global_queue_disabled())
                                      if isinstance(self.transport, Transport) else nullcontext())
                    with finalize_guard:
                        try:
                            if self.publish():
                                return self.completed_result()
                        except ValueError as exc:
                            # If the temporary Joined.oas was lost after a crash but all
                            # sealed segments remain intact on disk, recover by re-merging.
                            if '已完成批次文件缺失' in str(exc):
                                try:
                                    if self.sealed_segments() == self.total:
                                        self.note('上次合图暂存已缺失，已确认封存段完整，自动重新合并并发布', 'WARNING')
                                        ledger.set('publish', None)
                                    else:
                                        raise
                                except Exception:
                                    raise exc from None
                            else:
                                raise
                recovery = ledger.get('recovery_limits')
                if isinstance(recovery, dict):
                    if recovery.get('workers'):
                        self.workers = min(self.workers, recovery['workers']) if self.workers else recovery['workers']
                    if recovery.get('shard_limit'):
                        self.shard_limit = min(getattr(self, 'shard_limit', DEFAULT_SHARD_LIMIT), recovery['shard_limit'])
                    if recovery.get('polish_lanes'):
                        self._polish_lanes = min(getattr(self, '_polish_lanes', 8), int(recovery['polish_lanes']))
                    self.note(
                        f'沿用上次内存保护降级配置继续：并发上限 {self.workers or "自动"}，每段上限 {getattr(self, "shard_limit", DEFAULT_SHARD_LIMIT)}',
                        'WARNING')
                    if recovery.get('recycle_backend'):
                        self._recycle_backend_if_safe(recovery.get('reason') or '上次任务因内存不足中断')
                for retry in range(self.retries + 1):
                    if self.stop.is_set():
                        raise InterruptedError('用户停止')
                    attempt = ledger.get('attempt', 0) + 1
                    ledger.set('attempt', attempt)
                    self._polisher = bg_polisher = _BackgroundPolisher(self)
                    try:
                        wait_memory(self.stop, self.phase)
                        saved = self.sealed_segments()
                        self._join_disabled = False
                        self._pending_seals = []
                        if saved < self.total:
                            self.set_stage(2, '排队与连接后端', '等待计算队列并连接预演服务')
                            compute_queue = (GlobalRunQueue(role='compute', stop=self.stop, progress=self.progress,
                                                            disabled=self._global_queue_disabled())
                                             if isinstance(self.transport, Transport) else nullcontext())
                            backend_lock = nullcontext()
                            if isinstance(self.transport, Transport):
                                endpoint = self.transport.endpoint
                                endpoint.parent.mkdir(parents=True, exist_ok=True)
                                backend_lock = GlobalRunQueue(str(endpoint) + '.batch-run', stop=self.stop,
                                                              progress=self.progress, label='同一后端入口已有其他任务运行',
                                                              disabled=False)
                            with compute_queue, backend_lock:
                                while saved + sum(s['completed'] for s in self._pending_seals) < self.total:
                                    self.set_stage(2, '排队与连接后端', '核对后端工程与任务身份')
                                    wait_memory(self.stop, self.phase)
                                    self.prepare()
                                    self.batch(attempt)
                                    if self._pending_seals:
                                        self._poll_pending_seals(block=False)
                                    segments = ledger.get('sealed_segments', [])
                                    saved = len(self._local_bypass_seqs) + sum(
                                        part.get('logical_cells', part['receipt']['cells']) for part in segments
                                    )
                                    bg_polisher.collect_ready(segments, block=False)
                                    in_flight = saved + sum(s['completed'] for s in self._pending_seals)
                                    if in_flight < self.total:
                                        if not self._pending_seals and not self.no_layout_output:
                                            self._advance_join(segments)
                                            if self.result_options and segments:
                                                bg_polisher.submit(len(segments) - 1, segments[-1], multi_segment=True)
                                        attempt += 1
                                        ledger.set('attempt', attempt)
                                        if self.stop.is_set():
                                            raise InterruptedError('用户停止')
                                if self._pending_seals:
                                    self.set_stage(4, 'OAS 分段封存', f'等待剩余 {len(self._pending_seals)} 段后台封存完成')
                                    self._poll_pending_seals(block=True, submit_polisher=False)
                            # Compute queue lock is now RELEASED so the next waiting instance can
                            # start batch computing packages while this instance polishes & saves OAS.
                        segments = ledger.get('sealed_segments', [])
                        finalize_queue = (GlobalRunQueue(role='finalize', stop=self.stop, progress=self.progress,
                                                         disabled=self._global_queue_disabled())
                                          if isinstance(self.transport, Transport) else nullcontext())
                        with finalize_queue:
                            self._holding_finalize = True
                            try:
                                if self.no_layout_output:
                                    self._close_join()
                                    bg_polisher.close(cancel=False)
                                    self.publish_reports_only()
                                else:
                                    if segments:
                                        self._advance_join(segments)
                                    if bg_polisher.pending:
                                        self.set_stage(5, '图形优化与过孔整理', f'回收批中后台整理任务（{len(bg_polisher.pending)} 段在途）')
                                        bg_polisher.collect_ready(segments, block=True, report_phase=True)
                                    bg_polisher.close(cancel=False)
                                    if segments:
                                        self._advance_join(segments)
                                    wait_memory(self.stop, self.phase, 512, label='合图与保存')
                                    self.publish_segments()
                            finally:
                                self._holding_finalize = False
                        return self.completed_result()
                    except InterruptedError:
                        raise
                    except (MemoryError, OSError, EOFError, TimeoutError, json.JSONDecodeError, RemoteError, RuntimeError) as exc:
                        is_memory = self._is_memory_error(exc)
                        if isinstance(exc, RuntimeError) and not isinstance(exc, RemoteError) and not is_memory:
                            raise
                        self._close_join()
                        bg_polisher.close(cancel=True)
                        self.note(f'本次处理未完成（{self._error_brief(exc)}），已封存分段可复用', 'WARNING')
                        if ledger.get('publish'):
                            raise  # never overwrite a pending publication record
                        # Deterministic input/geometry failures need correction.
                        if isinstance(exc, RemoteError) and not is_memory and exc.kind not in ('Busy', 'TimeoutError'):
                            raise
                        try:
                            self.cancel_owned()
                        except Exception:
                            pass
                        if is_memory:
                            lanes = getattr(self, 'actual_lanes', self.workers or 4)
                            self.workers = max(1, lanes // 2)
                            floor = 16 if isinstance(exc, (ConnectionError, EOFError)) else 1
                            self.shard_limit = max(floor, getattr(self, 'last_shard_limit', DEFAULT_SHARD_LIMIT) // 2)
                            ledger.set('recovery_limits', dict(
                                workers=self.workers,
                                shard_limit=self.shard_limit,
                                polish_lanes=getattr(self, '_polish_lanes', None),
                                recycle_backend=True,
                                reason=self._error_brief(exc),
                            ))
                        if retry >= self.retries:
                            raise
                        if is_memory or isinstance(exc, TimeoutError) or getattr(exc, 'kind', '') == 'TimeoutError':
                            self._recycle_backend_if_safe(self._error_brief(exc))
                        wait_memory(self.stop, self.phase, 512, label='自动重试前内存检查')
                        self.note(f'等待后补算未封存封装（剩余自动重试{self.retries - retry}次）', 'WARNING')
                        if self.stop.wait(min(5, retry + 1)):
                            raise InterruptedError('用户停止')
                    finally:
                        self._pending_seals = []
                        self._polisher = None
                        self._close_join()
                        bg_polisher.close(cancel=True)
                        self._drain_ws_threads()
                raise RuntimeError('自动恢复耗尽')
            except Exception as exc:
                user_stopped = isinstance(exc, InterruptedError) and self.stop.is_set()
                ledger.set('elapsed_seconds', self._current_elapsed())
                ledger.set('state', 'paused' if user_stopped else 'blocked')
                if user_stopped:
                    self.note(f'已安全暂停：{exc}', 'INFO')
                else:
                    from die_shift_studio.user_errors import describe
                    message = describe(self._stage_prefix(), exc, self._stage_impact())
                    self.note(message, 'ERROR')
                try:
                    self.cancel_owned()
                except Exception as cleanup:
                    self.note(f'安全取消未确认：{cleanup}；不强杀原生计算', 'WARNING')
                raise
            finally:
                try:
                    if self._run_started is not None:
                        ledger.set('elapsed_seconds', self._current_elapsed())
                except Exception:
                    pass
                ledger.close()
