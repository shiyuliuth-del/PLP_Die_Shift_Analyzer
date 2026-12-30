

## V184 DieShiftAnalyze & RealDataAnalyse 多实例并行剩余 3 处并发问题定向修复

基于 V183（`5cccbae`）定向修复多工作区并行下的 3 处剩余并发问题：(1) **`die_shift_studio/resources.py`、`oas_stream.py`、`oas_fixed_copper.py`**：将 `effective_resource_quota()` 返回值升级为兼容元组解包的 `ResourceQuota(NamedTuple)`（含 `.max_threads`/`.max_memory_mb`），`Store.compressed_layout` 与 `FixedCopper.shared` 线程池改为按 `effective_resource_quota().max_threads` 严格钳制（`PLP_WF_WORKERS=1` 时保持串行零线程池）；(2) **`RealDataAnalyse/instances.py`**：`_CLEANABLE_ENDPOINT_RE` 将死 PID 清理范围由仅 `endpoint-project-*.json` 扩展至 `endpoint-project-*.json`、`endpoint-plan-*.json` 与 `endpoint-<pid>(-*)?.json`（对齐 `endpoint*.json` 256 上限，同时在 Phase 1/2 核验 `is_lock_held(str(ep) + '.startup')` 与 `local_ipc.Server` 的 `is_lock_held(ep)` 生命周期锁，严格保留 `endpoint.json` 与活进程）；(3) **`RealDataAnalyse/transport.py`、`instances.py`、`runner.py`、`layer_runner.py`、`headless.py`、`gui.py`、`die_shift_studio/measured_ui.py`**：独立 CLI `--workers`/`--memory-mb`（无 `PLP_WF_*` 环境）经 `Transport(..., workers, memory_mb)` -> `_clean_child_env()` 注入子进程 `PLP_WF_WORKERS`/`PLP_WF_MEMORY_LIMIT_GB`，且 `instances.py:prepare()` 在 `project.open`/`session.prepare` 前先行调用 `output.configure`（`gui.py` 在 GUI 线程预采控件值防 QThread 竞态，`headless.py` 收紧并恢复 `configure_limits`，`measured_ui.py` 即时落入 `configure_limits()` 且仅在显式传 `output_directory` 时校验目录存在性，停用 IPC 时恢复基准限制）。

## V183 DieShiftAnalyze & RealDataAnalyse 多实例并行防冲突与资源配额上限适配（支持 DieShiftWorkbench V40）

基于 V182（`3d74066`）同时改造 `die_shift_studio/`、`main.py` 与 `RealDataAnalyse/`，并经独立只读代码审计子代理（`Fast V183 Code Auditor`）闭环修复全部 13 项问题（1 P0 / 7 P1 / 5 P2）：(1) **解除机器级全局串行锁阻塞**（`RealDataAnalyse/storage.py`、`die_shift_studio/worker_health.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`、`sealed_oas.py`、`headless.py`、`main.py`、`gui.py`、`startup_config.py`）：新增 `is_global_queue_disabled()`、`RDA_DISABLE_GLOBAL_QUEUE`、`RDA_QUEUE_LOCK_DIR`、`--no-global-queue`（GUI/CLI/legacy `--run` 全通）与启动 JSON `no_global_queue`；跳过机器级 `global-compute.lock`/`global-finalize.lock` 与 `compose_cblock`/`measured_ui` 全局探测时，严格保留 SQLite 任务 `Lease` 与按入口隔离的 `<endpoint>.batch-run` 锁（同步为 `LayerRunner._run_panel()` 补齐 `ExitStack` + `.batch-run` 锁与 `compose_cblock(..., no_global_queue=...)`）。(2) **PyInstaller Onefile 重复解压与 BLAS 线程风暴修复**（`main.py`、`RealDataAnalyse/main.py`、`RealDataAnalyse/headless.py`、`worker_health.py`、`resources.py`、`measured_workers.py`、`reconstruction_workers.py`、`runner.py`、`rigid_backend.py`、`sealed_oas.py`、`result_geometry.py`）：入口 `freeze_support()` 后与全部内部 `spawn` 进程池启动前弹出 `PYINSTALLER_RESET_ENVIRONMENT`（仅 `clean_pyinstaller_env()` 启动外部独立后端/KLayout 时按需回注），并通过 `pin_worker_blas_threads()`/`init_spawn_worker()`/`bootstrap_spawn_worker()`、`pickle.dumps`/`loads` 预封装与 `--multiprocessing-fork` 前置兜底确保在导入/反序列化 `numpy` 前固定 `OMP`/`OPENBLAS`/`MKL`/`NUMEXPR_NUM_THREADS=1`。(3) **全链路工作台资源配额遵守**（`resources.py`、`startup_config.py`、`die_shift_studio/gui.py`、`die_shift_studio/headless.py`、`measured_core.py`、`measured_ui.py`、`sealed_oas.py`、`rigid_backend.py`、`runner.py`、`layer_runner.py`）：新增 `get_configured_limits()`/`env_resource_quota()`/`effective_resource_quota()`，`sealed_oas.py`（`compose_streamed`/`compose_cblock`）、`RigidRunner`、`Runner`、`LayerRunner` 及 `app == 'die_shift'`（含无 `project` 配额 JSON、`apply_startup_resource_limits`、`settings_changed`、`load_view_settings`、`measured_ui` `finalize_busy` 内存上限防膨胀及 `headless.py` 退出恢复）均严格受 `PLP_WF_WORKERS`/`PLP_WF_MEMORY_LIMIT_GB` 与启动 JSON `workers`/`memory_mb` 约束，并统一补齐 `RigidRunner`/`LayerRunner`/`Runner` 的参数类型与范围校验。(4) **全局状态与日志路径隔离**（`RealDataAnalyse/gui.py`、`RealDataAnalyse/instances.py`、`RealDataAnalyse/storage.py`、`die_shift_studio/headless.py`、`RealDataAnalyse/headless.py`）：`DIE_SHIFT_WORKBENCH=1` 下隔离 `QSettings`（`backend/selected`/`endpoint`/`backend/.../dir`/表高）；`instances.py` 新增 `_descriptor_pid_alive()`（拒收 `bool` `process_created`，Win32 回退 `OpenProcess`/`GetExitCodeProcess`）与两阶段 `.startup` 租约双检 `cleanup_stale_project_endpoints()`（支持 UTF-8 BOM，`is_lock_held` 对 `PermissionError` fail-closed）防触发 256 文件上限；双软件无窗口默认日志附加 `_<pid>.log`，`die_shift_studio/headless.py` 支持隐式 `base_dir` 启动配置 `log_file` 且显式 `--log` 绝不触碰临时目录。

## V182 DieShiftAnalyze 层叠用途全项多层合并与复杂多对多拓扑手动框选动区保真

基于 V181（`13894be`）在 `die_shift_studio/` 完成两项用户需求，并经独立只读代码审计子代理（`V182 Code Auditor`）两轮审查闭环修复全部 17 项问题（第 1 轮 9 项：1 P0 / 4 P1 / 4 P2；第 2 轮 8 项：5 P1 / 3 P2）：(1) **层叠表格全部用途多层合并**：`core.py` 新增 `dedup_chip_borders(..., limit=None)`（流式 `limit` + `STRtree` 去重，`O(N log N)`）与 `match_die_index()`（含畸形轮廓 `make_valid` 容错），`build_case()` 经 `union_all` 合并多 `封装边框`、调用 `dedup_chip_borders(limit=257)` 合并去重多 `芯片边框` 并用包围盒预滤重叠校验；`stack.py` 按 `(layer_num, role)` 分组、以 `flush_zone()` 在各 RDL 夹层区间内合并同类过孔并记录 `_group_of`、`between()` 跳过相邻 `运动RDL` 直连、双向向量化跨空行接口推断、`_fixed_below()` 止步于 `运动RDL` 与离开 `固定RDL` 块、`resolve_ownership()` 优先 `MOVING` 叶节点防 Fan-In `固定过孔` 抢根；`width_analysis.py` 按 `(comp, role)` 合并同平面接触叠加过孔为单墙；`reconstruction.py` 对同 DIE 接触叠孔跳过 `paired` 拆分；`ignored_motion.py` 穿透同平面 `固定过孔` 随动链；`gui.py` 新增 `_reset_stale_die_state()` 在芯片数变化或 `case is None` 时清理陈旧预演状态与标签并对 `apply_automatic()` 畸形轮廓捕获 `ValueError`；同步更新 `preview.py`、`fast_preview.py`、`region_export.py`、`screening.py` 与 `project_reconcile.py`。(2) **复杂多对多拓扑手动框选动区保真**：`manual_regions.py` 新增多对多局部端孔残余分类、带孔 `loop_cut` 识别（严格校验 `not active.interiors` 与 `not whole_moving_pad`）、轻量法向优先步长及 `aligned_partition` 原框先验；`manual_spans.py` 为多组件选框按 `any_crossed` + 双切缝聚类 + 无死端桩守卫避免虚假 `floating_span`；`reconstruction_zones.py` 在 `assigned_boxes()` 对 `graph_branch` 多路源按精确贴合度与精确子框 `cid`（置于有效/贴合之后）唯一择优、`mirrored` 忽略 `floating_span`、跨路自动动区抑制严格校验 `plan.route.intersection(mp['A']).length > r.tol`、`had_only_boxes` 纳入 `auto_ignored_boxed`、`live_serial` 与 `reconstruction_status.py` 在此前 `auto_ignored` 图形被框选或清除最后一框时重建单 ref 真实路由（借助 `reconstruction.py` 的 `non_box_manual` / `auto_ignored_boxed` / `_all_vias_by_target` 与 `ignored_motion.py` 保持全芯片邻网包络一致，无需污染 `reconstruction_ignored`）；`branch_regions.py` 的 `keep_loop` 纳入 `boxed`；`zone_limits.py` 优先保护精确手动选框、处理同源重叠显式切口并在 `_alternates(..., preserve_manual=True)` 优先保留用户刀角以 `2%～10%` 极小局部微调消解真实冲突。

## V181 RealDataAnalyse 无 TransInfo 多 Partition 仅统计良率与失效分布模式

基于 V180（`10ddae3`）完成无 TransInfo 多 Partition 分区目录仅统计模式，并经独立只读代码审计子代理（`Fast V181 Code Auditor`）审查闭环修复全部 13 项问题（2 P0 / 6 P1 / 5 P2）：(1) **`RealDataAnalyse/quadrants.py`、`projects.py`、`excel.py`**：新增 `PARTITIONS_ONLY_FORMAT = 'partitions_only'`、`is_partitions_only_measurement()`、`is_quadrant_measurement()`、`partition_only_inputs()`、`discover_partitions_only()`、`selected_partition_tables()` 与 `ingest_partitions_only()`；使用 `_PartitionNotMatched` 精准区分非分区目录与符号链接越界/重复分区安全错误，在 `inputs()` 统一大小写不敏感匹配 `TransInfo.txt`/`TransRecord.csv`，在 `_parse_success_flag()` 兼容 `.xlsx` 浮点 `1.0`/`0.0`，在 `_read_partition_table()` 记录坏行诊断，在 `_infer_partition_die_indices()` 排除冲突行，在 `_txt_map_valid_rcs_by_quadrant()` 优先复用机台 TXT Map `@@@` 掩膜，且仅基于有效点计算 `_separate_overlapping_quadrant_positions()`（`q > 4` 走统一二维网格防重叠）。(2) **`RealDataAnalyse/runner.py`、`layer_runner.py`、`rigid_backend.py`、`panel_reports.py`、`live_map.py`**：三套后端统一新增 `no_layout_output` 参数与账本自动识别，跳过陈旧模板校验、`CBlockJoin`（`_advance_join` 与 `_finalize_seal` 双重门控并在 `publish_reports_only` 前 `_close_join`）、图纸优化、`G_COMMON`/`G_MARK`/OAS 落盘，并将 `LayerRunner` 临时 `Cache/LayerCells/<owner>` 清理移至 `finally:`；`publish_reports_only()` 与 `LayerRunner`/`RigidRunner` 在 `no_layout_output=True` 下如 `export_panel_reports` 失败或被停止须透传异常不误标 `completed`；`panel_reports.py` 仅输出已算象限的 TXT Map 并将未算象限在良率 Excel 留空；`live_map.py` 自动屏蔽 `no_layout_output` 任务库的外部理论坐标 Excel；同步修复 `runner.py` 缺失 `BACKEND_DIE_SHIFT` 导入。(3) **`RealDataAnalyse/gui.py`、`headless.py`**：GUI 展示琥珀色模式提示条、`do_run()` 启动前弹出 `_confirm_no_transinfo_run()` 警告确认（默认「取消」，无窗口与 `suppress_completion_dialog=True` 不弹窗阻塞）、完成对话框显示无图纸统计摘要与良率报表路径、自动化 `_after_run` 与无窗口 `--action inspect`/`import`/`import-and-run` 完整输出 `no_layout_output: true` 与 `output_oas: ""`。

## V180 RealDataAnalyse 大板输出图纸深度压缩与 Cell 复用升级

基于 V179（`52b34a9`）完成四项大板输出图纸深度压缩与 Cell 复用改造，并经独立只读代码审计子代理（`Fast V180 Code Auditor`）闭环修复全部 8 项问题（2 P0 / 2 P1 / 4 P2）：(1) **`RealDataAnalyse/boundary_optimizer.py`**：`_optimize_arc()` 升级为双侧平衡半径（Minimax）重采样 $R'=\min(\frac{2R}{1+\cos(\Delta\theta/2)}, R+\varepsilon_{\text{eff}})$、步长 $\cos(\Delta\theta/2)=\frac{R-\varepsilon_{\text{eff}}}{R+\varepsilon_{\text{eff}}}$ 与两端弦 $\sqrt{3}/2$ 权重（同步更新 `_optimize_arc` 与 `optimize_ring` 整圆早退下界为 Minimax 步长），保持端点精确、绕向/面积非退化、严格双向 `<= tol_dbu` 及与原内接择优比较防退化；`_optimize_general()` 增加 `max(2, segments-2)` 更少段数探测与向量化有界弦中点法向半偏移 `_balanced_normal_curve_candidate()`（去重后固定 `fallback_orig_idx` 首尾索引）。(2) **`RealDataAnalyse/result_geometry.py`、`ws_policy.py`、`backend_template.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`**：新增 `optimize_single_cell()` 接入 `build_original_cell_in_library(..., result_options=...)` 在启用 `optimize_drawing` 时对 `G_ORIGINAL` 执行共线点清理、Minimax 边界优化与同层防碰触保护；`Runner._prepare_compression_plan()` 将方案三/方案一命中 `bypass_limits`（无 `rigid_base`）的封装转本地直出，经 `merge_templates_into_oas(..., add_bypass_original_cells=..., create_cells=...)` 复用单一共享 `G_ORIGINAL` `SREF`（100% 忽略重构零后端计算并通过 `merge_all_templates=True` 保留单模板与 `G_MARK`）。(3) **新增 `RealDataAnalyse/pose_bin.py`（零 Qt，已入 `tools/package_release.py` 与 `RealDataAnalyse.spec`）与 `runner.py` / `backend_template.py` / `storage.py` / `gui.py` / `headless.py`**：实现可选「姿态量化分桶（Cell 复用）」（默认关闭；`controls.pose_bin_enabled` / `controls.pose_bin_limits`；CLI `--pose-bin-limits` / `--no-pose-bin`；跳过 `rigid_base` 与 `bypass`，`skip_drc` 入桶键，同桶仅计算 1 次并封装为 `G_BIN_<hash>` 共享 Cell、`create_cells=False` 不展平、精确按 `ref_dx/ref_dy` 摆放，分离 `backend_counts` 与逻辑 `counts` 扇出全部成员及 Stage-5 W/S、ERROR/FAIL/留空/Spec-1/续算冻结/重试未封存计数）。(4) **`die_shift_studio/startup_config.py`、`RealDataAnalyse/gui.py`、`RealDataAnalyse/headless.py`、`layer_runner.py`**：全通道透传 `result_options`（严格校验 `0 < tolerance_um <= 100`、`0 < corner_angle_deg < 180`、`1 <= level <= 9`）、`bypass_*`、`skip_drc_*`、`pose_bin_*`，GUI/headless 自动为显式 `optimize_drawing`/`compact` 激活 `compress_output`、恢复未完成任务严格沿用冻结设置且严防跨工程/缺失工程泄漏；验证方案二+方案三级联全部 4 种 `create_cells` 组合均保留 `RDA_LAYER_*` 为 `SREF`。

## V179 RealDataAnalyse「实时Map显示」防顶出屏幕与无 Mark 信息安全跳过容错加固

基于 V178（`4cad2b8`）完成两项 RealDataAnalyse 修复，并经独立只读代码审计子代理（`Fast V179 Code Auditor`）审查闭环修复全部 8 项问题（0 P0 / 4 P1 / 4 P2）：(1) **`RealDataAnalyse/live_map.py` 与 `RealDataAnalyse/gui.py`**：新增纯函数 `compute_clamped_window_geometry()`（支持 `allow_shrink`、Windows 10/11 最大化/Aero Snap ~7–8 px 不可见 DWM 边框保真与异常裁切自动 `showNormal()` 恢复）及多屏标题栏可达性检测 `titlebar_controls_visible_on_screens()`（精确处理上下堆叠屏、负坐标副屏与 L 型死区）；`LiveMapWindow` 改为由 `gui.open_live_map()` 以 `parent=None, owner=self` 创建的独立顶层窗口（主窗 `closeEvent` 同步关闭并 `deleteLater()`），补全完整系统窗口标志、首次显示前按 `owner.screen()` 定位主窗所在显示器并按 `availableGeometry()` 比例初始化尺寸、图例改 2×3 网格且设置 `summary_label`/`hover_label`/`source_label` 为 `Ignored` 策略与 `LiveMapCanvas` 最小 `320×200` 彻底消除高 DPI 宽度撑爆；顶部工具栏右侧常驻「最小化」「关闭」按钮（均禁 `autoDefault`）及 `Ctrl+W`、空选中 `Esc` 关闭；全量绑定 `showEvent`（含拥有者 `QTimer` 延迟 DWM 复核）、`WindowActivate`/`ApplicationActivate`、`WindowStateChange`、`moveEvent`/`resizeEvent` 及 `QScreen` 信号（对已销毁 `QScreen` C++ 对象做安全异常隔离与自动剪枝，鼠标拖拽中延后钳制，绝不误唤醒已最小化窗口）。(2) **`RealDataAnalyse/mark_info.py` / `projects.py` / `gui.py` / `headless.py` / `backend_template.py` / `runner.py` / `layer_runner.py` / `rigid_backend.py`**：新增 `safe_analyze_panel_marks()` 统一兜底项目加载/重载与 GUI「重新解析Mark」，并在 `analyze_panel_marks()` 放宽单文件解析异常捕获；`inject_g_mark_into_oas()` 预构建全量几何并对 Cell 创建加装 `try/except` 回滚防止泄漏孤儿 `G_MARK` Cell；`merge_templates_into_oas()` 对 `mark_injector` 异常非致命捕获并由 `Runner`（提前至 `if not rewrote_oas` 之前防漏报）、`LayerRunner`、`RigidRunner` 输出明确日志；无 Mark 信息（即使图层定义存在 `G_MARK` 行）时干净跳过 `G_MARK` 并输出清晰日志；`headless.py` 兼容空白/纯空格 `marks`/`mark_arc_points` 与历史浮点 `controls.mark_arc_points`，并在 `--action import` 持久化显式空 `marks: []`。

## V178 RealDataAnalyse Mark 形状下拉/圆弧精度、独立 `G_MARK` 分级共享 Cell OAS 输出与工作台 `G_MARK` 图层名联动

基于 V177（`85ab9e1`）完成全部 3 项 Mark 交互与 OAS 输出需求，并经独立只读代码审计子代理（`Fast V178 Code Auditor`）闭环修复全部 6 项问题（1 P0 / 2 P1 / 3 P2）：(1) **`RealDataAnalyse/layer_def_common.py`**：新增 `_MARK_FUNCTIONS = frozenset({'g_mark', 'gmark'})` 与 `extract_mark_layer_from_layer_def(layer_def)`（解析功能列为 `G_MARK` 的行，同时兼容有层号与无层号虚拟行），在 `summarize_layer_definition()` 中暴露 `mark_layer`，并将 `G_MARK`/`G_MARK_*` 纳入 `_is_template_or_orig_name()` 防止污染 `G_COMMON` 检测。(2) **`RealDataAnalyse/mark_info.py`（零 Qt，懒加载 `gdstk`）**：新增 `MARK_SHAPES = ('圆形', '矩形', '多边形')`、`DEFAULT_MARK_ARC_POINTS = 128`、`normalize_mark_shape()`、`normalize_mark_arc_points()`、`drawable_marks()`、`has_drawable_marks()` 与 `inject_g_mark_into_oas()`；多顶点非矩形 `MoveMark` 识别为 `多边形` 并保存大板坐标 bbox `DX`/`DY` 及中心化 `vertices_um`（带鞋带面积校验拒收共线零面积退化顶点；手动多边形默认输出 `tan(π/8)` 正八边形精确贴合 bbox）；`inject_g_mark_into_oas()` 在 `TopCell` 下创建独立 `G_MARK` 并按 `(shape, dx, dy, geometry/arc_points)` 去重共享子 Cell（`G_MARK_CIRCLE_*`/`G_MARK_RECT_*`/`G_MARK_POLY_*`），经全图可达性 BFS 清理补充模式旧 `G_MARK`/`G_TPL*_G_MARK` 并原地复用旧空 Mark 层防层号漂移，检测 `shape_layers`/`diag_named_layers`/`_RESERVED_DIAG_LAYERS` 及异名空层冲突自动分配全新未占用层号，并通过重赋值 `out_lib.layer_names` 保证 `gdstk` 与 KLayout 精确回读 UTF-8 层名。(3) **`RealDataAnalyse/backend_template.py` / `runner.py` / `layer_runner.py` / `rigid_backend.py` / `headless.py` / `gui.py`**：`merge_templates_into_oas()` 新增 `mark_injector` 并在 `flatten_packages`、模板合并及 `out_lib.layer_names = merged_layer_names` 之后执行；三大后端与无窗口 CLI 全链路接收 `marks`/`mark_arc_points`（独立 `--action run` 通过 `marks_explicit`/`mark_arc_points_explicit` 无损保留账本中已存 Mark 与精度，拒绝非整数浮点），统一日志告警与回执统计；GUI 将 Mark 表格「形状」列升级为 `_NoWheelComboBox`（独立于 `_BackendComboBox` 保留其 `findText()`），删除 `mark_status_label`，在「重新解析Mark」右侧新增「Mark圆弧精度」输入框（默认 `128`），持久化并在图层定义状态栏展示 `G_MARK` 层。

## V177 RealDataAnalyse Mark 信息自动解析/可编辑 6 列表格、实时 Map `F` 快捷键/微米坐标与「结束保存Map」高清终态截图

基于 V176（`a07ec41`）完成两项 RealDataAnalyse 功能升级，并经独立只读代码审计子代理（`Fast V177 Code Auditor`）闭环修复全部 9 项问题（0 P0 / 5 P1 / 4 P2）：(1) **`RealDataAnalyse/mark_info.py`（零 Qt）与 `projects.py`/`measurements.py`/`gui.py`/`headless.py`**：新增 `MARK_TABLE_HEADERS = ('Mark名称', '形状', 'X (μm)', 'Y (μm)', 'DX (μm)', 'DY (μm)')`、`analyze_panel_marks()`、`discover_mark_sources()`、`format_mark_number()`、`normalize_mark_record()`、`normalize_mark_list()` 与 `is_mark_sidecar_file()`；完整解析 `Partition0..4_MoveMarkPos.csv`、`*_MarkPos.csv`、`TransInfo.txt`、`OrigTransInfo.txt`（仅取 `PartitionType=0` `Rotate` 并保留未旋转精确 `DX`/`DY`）与 `TransRecord.csv` 并换算至统一大板 μm 坐标，支持 UTF-16 BOM/NUL/异常 CSV 容错、词边界安全 `_find_csv_col()`（排除 `DX`/`DY`/`Layer`/`Index`）、`-0.000` 归零与 50 μm 物理去重；在 `measurements.py`/`projects.py` 严格排除 Mark/统计侧车 CSV（含清理预 V177 已保存侧车）；GUI 升级 6 列可编辑表格、增加「添加Mark」「删除选中Mark」「重新解析Mark」、数值校验回滚、`marks`/`marks_customized` 持久化（空行添加不置 `_marks_customized`）及 `--save-project` 保护；本轮严格仅展示与编辑，不做任何绘制或下游计算联动。(2) **`RealDataAnalyse/live_map.py`、`RealDataAnalyse/map_snapshot.py`（零 Qt NumPy+Pillow）、`gui.py`/`runner.py`/`layer_runner.py`/`rigid_backend.py`/`headless.py`**：`live_map.py` 新增按 `F` 适应整版快捷键（画布按键忽略 Ctrl/Alt/Meta + 窗口 `QShortcut`）并将左下角悬停坐标改为 `μm` 保留 3 位小数；`gui.py` 在「线宽/线距卡控策略」右侧新增默认勾选的「结束保存Map」复选框（持久化至 `controls.save_final_map`，`headless.py` 新增 `--save-final-map`/`--no-save-final-map`）；`map_snapshot.py` 导出 `final_map_image_path()`、`render_final_map_image()`、`export_final_map_image()` 与 `archive_stale_final_map_image()`，按 2.5K～4K 自适应分辨率、1:1 长宽比、升序严重度 Z 序、Linux/Windows CJK 字体优先与窄板自适应字号原子写出 `<输出名>_Map.png`（不勾选时归档旧图，后置阶段 `InterruptedError`/异常非致命不阻断 OAS 与账本提交）；同步纳入 `tools/package_release.py` `client_files` 与 `RealDataAnalyse.spec` `hiddenimports`。

## V176 RealDataAnalyse 彻底修复未参与重构过孔/线路层空白缺失与 DieShiftWorkbench 图层定义全通道接入

基于 V175（`23dd587`）彻底根治用户实测中「未参与重构的过孔与线路层结果空白」的全部系统性与几何缺陷，并经独立只读代码审计子代理（`Fast V176 Code Auditor`）审查闭环修复全部 12 项问题（7 P1 / 5 P2）：(1) **`RealDataAnalyse/layer_def_common.py`（零 Qt / 零 `scipy`）**：扩展 `_parse_layer_pair()`（支持 `L/D`、`L:D`、`L,D`、裸 `L`、整型字符串）、用途映射与 `spatial_stack.spatial_layers` 兜底；新增 `discover_workbench_layer_definition()`（支持 `PLP_WF_LAYER_DEF_FILE`/`PLP_WF_LAYER_DEFINITION_FILE`/`PLP_WF_LAYER_DEFINITION` 及严格按 `PLP_WF_JOB_DIR.resolve()` fail-closed 隔离的 `PLP_WF_INPUT_DIR/layer_def/*.layerdef.json`，杜绝跨工程泄漏）；升级 `resolve_layer_definition()` 至 6 级优先级（显式 > 工作台环境 > `RealDataAnalyse.project.json` `layer_definition_file` > 项目 6 处目录 `*.layerdef.json` > 工程 JSON 内嵌 > SQLite `ledger_layer_def`）；新增 `persist_project_layer_definition()`（基于 `resilient_replace` 原子写盘、扫描全部项目候选目录确保最新 `mtime` +1 ms 获胜并同步更新陈旧 `RealDataAnalyse.project.json`）与 `summarize_layer_definition()`；重构 `_collect_present_measured_layers(out_lib, out_top=...)` 为从 `out_top` 出发并在模板/`G_ORIGINAL` 子树停止的受控 BFS；新增 `_select_source_top_cell()` 避开多顶层空 `tops[0]`、`_extract_border_bounds_and_centroid()` 真实多边形质心、`_match_flat_g_common_refs()` 均值平移 + `O(N)` 空间哈希一对一双射匹配、`_resolve_secondary_layerdef_drawing()` 主源图缺层时回退至 `layer_definition['source_drawing']`、`_has_geom_name()` 非空层名检查及混合展平 + `G_NOMINAL` 旁路处理。(2) **`RealDataAnalyse/ws_policy.py`**：扩展 `_resolve_project_source_and_options()` 探测 `gds_path`/`source`/`gds`/`source_gds`/`config.source`、跨系统文件名同目录回退、`layer_definition['source_drawing']` 与 `封装边界` 别名；`build_original_cell_in_library()` 使用 `_select_source_top_cell()`、基于 `layer_names` 推导 `border_layers` 并支持从备用 `source_drawing` 补全 `G_ORIGINAL` 缺失过孔/线路层。(3) **`die_shift_studio/startup_config.py`**：新增 `layerdef_file`、混合 `layer_def`（字典或路径，类型非法告警）与 `_has_valid_layer_def_rows()`，并仅在成功解析文件时设置 `layer_definition_path`。(4) **`projects.py` / `gui.py` / `headless.py` / `runner.py` / `layer_runner.py` / `rigid_backend.py`**：`projects.py` 支持 `layer_definition_file` 发现、校验、`save_folder(..., layer_definition_file_path=...)`、`copy_inputs` 建目录与保留 `.layerdef.json` 复合后缀；`gui.py` 新增「图层定义」行与状态徽标，自动同步工作台图层定义至 `RealDataAnalyse/LayerDef/workbench.layerdef.json`、任何编辑或刷新即清 `_startup_layer_definition` 并向 `do_run()` 透传显式路径；`headless.py` 新增 `--layer-def` 与 `layer_def`/`layerdef_file` 别名、避免项目内文件幽灵复制、于 `save_folder`/`--action import` 提前持久化并写入 SQLite 账本、在 `--inspect` 与最终指标中透传完整图层摘要；三大后端持久化并恢复 SQLite `layer_definition`/`layer_def_source` 且输出明确诊断日志。

## V175 修复从 DieShiftWorkbench 开启「错误自动关闭」联动启动 DieShiftAnalyze 无错仍自动退出

基于 V174（`474731b`）定位并彻底根治 `DieShiftAnalyze` 从 `[0]DieShiftWorkbench` 开启「错误自动关闭」联动启动后无错自动退出的问题，并经独立只读代码审计子代理（`V175 Code Auditor`）闭环修复全部 6 项问题（0 P0 / 2 P1 / 4 P2）：(1) **`die_shift_studio/frozen_support.py` & `tools/windows_acceptance.py`**：Windows `prepare_runtime()` 不再直接创建或打开 `logs/native-fault.log`（`DieShiftWorkbench` `startup_error_logs` 监控新建/修改即使 0 字节也会在 0.8 s 后杀窗），改用按 PID 隔离的隐藏文件 `logs/.native-fault-active-<pid>.tmp` 与 `atexit` 清理函数 `_close_fault_stream()`（0 字节直接删，非空才追加 `logs/native-fault.log`）；新增 `_pid_is_alive()`（含 Win32 `ctypes` `OpenProcess`/`GetExitCodeProcess` 回退）、`_reap_stale_fault_files()`（工作台下非空旧崩溃转存 `logs/native-fault-prev-<pid>.log` 防误杀新窗，独立启动追加 `logs/native-fault.log`）、`faulthandler.enable()` 异常防句柄泄漏与最早阶段 `_clear_stale_env_status_file()`；`windows_acceptance.py` 同步收集 `.native-fault-active-*.tmp` 诊断日志。(2) **`die_shift_studio/gui.py`**：新增 `_is_workbench_env()`、`_clear_stale_workbench_status_file()`（独立检查 `state` 与 `status`）与 `_write_workbench_fatal_status()`（基于 `worker_health.resilient_replace` 原子落盘）；`apply_startup_config()` 在 `base_dir is None and _is_workbench_env() and not from_env_cfg` 时直接忽略 EXE 同目录陈旧 `*.startup.json`，并在 `cfg.config_path is None` 时回退读取 `load_env_automation_defaults()['auto_close_on_error']` 保障工作台 CLI `--project` 传入损坏工程仍按错误自动关闭，配置警告改用 `cfg.fatal_error` 门控；多 TopCell 递归 `load_gds()` 透传 `close_on_error`。(3) **`die_shift_studio/headless.py`、`RealDataAnalyse/main.py` & `RealDataAnalyse/gui.py`**：`startup_requests_headless()`/`_startup_requests_headless()` 在 `DIE_SHIFT_WORKBENCH` 置位且无 `PLP_WF_STARTUP_CONFIG` 时直接返回 `False` 防止陈旧同目录配置劫持 GUI；`RealDataAnalyse/gui.py` 同步独立检查 `state`/`status` 清理残留 `status.json`、工作台无 `PLP_WF_STARTUP_CONFIG` 隔离陈旧 `RealDataAnalyse.startup.json`（保留 `PLP_WF_JOB_DIR` 与 CLI `--project` `eff_auto_close_err`）并在兜底 `elif cfg.fatal_error` 分支写出失败 `status.json`/`result.json`。

## V174 修复从 DieShiftWorkbench 开启「错误自动关闭」联动启动 RealDataAnalyse 无错仍自动退出

基于 V173（`47bb786`）排查并彻底闭环 `RealDataAnalyse` 在 `[0]DieShiftWorkbench` 开启「错误自动关闭」联动启动后无错自动关闭的 5 处交互式误判：(1) `RealDataAnalyse/gui.py:_after_import()` 在 `auto_compute=False` 时不再写入终态 `status.json` `state='success', progress=100`（原会触发工作台默认「运行完成自动关闭」立即关窗），并仅在 `auto_compute=True` 时于导入前写 `running`；在 `do_run()` 实际完成时统一向 `status.json` 写出 `completed`/`completed_with_errors`（匹配工作台 `_DONE_STATES`）；(2) `_run_post_open_automation()` 引入 `project_loaded` 参数（`open_folder` 精确跟踪 `connection_only_error` 区分工程载入失败与仅后端连接失败），在交互式模式（`auto_compute=False`）下未放测量 Excel/CSV、仅后端未连上、交互式预导入校验失败及 `not auto_create` 跳过均走 `_note_interactive_skip()` 保持窗口打开、不写 `state='failed'`；仅在无人值守 `auto_compute=True` 或工程本身无法载入（`project_loaded=False`）时才按 `auto_close_on_error` 退出；(3) `die_shift_studio/startup_config.py` 新增 `StartupConfig.fatal_error` 标志，仅对不可读/畸形/超限 JSON 或无效目标工程置 `True`，防止空白启动非致命字段警告误关窗口；(4) `Window.configure_workbench_hooks()` 新增 `_clear_stale_workbench_status_file()` 清理历史其他 PID 残留终态 `status.json`，防止工作台读取陈旧失败/完成状态误杀新启动窗口。

## V173 RealDataAnalyse 工作台 V30+ 协同协议加固、全后端外部输出目录贯通与 Linux ELF/GUI 完善

基于 V172（`df63c81`）聚焦 **RealDataAnalyse** 与共享跨平台支撑完成 V30+ 协同协议与 Linux 边界加固，完整保留 V172 `DieShiftAnalyze` 无窗口引擎、`BUILD_LINUX.sh` 与 Windows 打包行为：(1) **`RealDataAnalyse/headless.py` 与 `main.py`**：`HeadlessRunLog.progress()` 改发标准 `[PROGRESS] N% | 描述`（匹配工作台 V30 `runner.py` 与 `adapters.py`），`HeadlessStatusReporter` 支持 `mode` 参数；`main.py` 新增 `_configure_stdio_utf8()` 启用 UTF-8 行缓冲；`run_cli()` 在写入初始 `status.json` 后即刻检测 `stop.is_set()` 响应已有 `cancel_file` 并在 `EXIT_CANCELLED` 时调用 `cleanup_temp_artifacts(private_dirs, target_files=...)` 精准清理当前任务 `.tmp`/`.part`；尊重隐式 `RealDataAnalyse.startup.json` 的 `auto_open: false`、早期 sink 探测纳入同目录配置、兼容 `pkg_coords_excel` 别名，并全三大后端贯通 `PLP_WF_OUTPUT_DIR` + `PLP_WF_JOB_NAME` 及外部输出 `--save-project` 清单回退。(2) **`runner.py` / `layer_runner.py` / `rigid_backend.py`**：`Runner` 非 `managed_output` 时将 `self.cache` 指向 `ws_dir / 'Cache'` 杜绝污染共享外部输出目录；`LayerRunner` 允许外部 `.oas` 输出（守卫不覆盖工程与数据库）且与 `RigidRunner` 同步收紧 `out_root` 仅在项目内回溯。(3) **`RealDataAnalyse/gui.py` / `transport.py` / `startup_config.py` / `worker_health.py` / `.spec`**：`gui.py` 新增 `configure_workbench_hooks()`（实时 `status_file`、原子 `result_file`、`cancel_file` 轮询、`auto_close_on_error` 闭环含畸形配置、POSIX 信号桥与作用域清理）、`_apply_linux_cjk_font()`、`PLP_WF_INITIAL_TAB` 及 `PLP_WF_JOB_DIR`/`PLP_WF_INPUT_DIR` 兜底；`transport.py` 新增 `_is_real_windows_pe()` 跳过真实 64B+ Windows PE 使混放目录回退 `main.py`，并优先同版本无后缀 ELF；`worker_health.py` 新增 `force_clean`、`ensure_executable_bit()`、`open_path_in_file_manager()` 与 `cleanup_temp_artifacts()`；`startup_config.py` 畸形 JSON 早退保留环境协同字段并支持 `log_file`/`PLP_WF_AUTO_CLOSE_ON_FINISH`/符号链接主名解析/去同义告警；补齐 `RealDataAnalyse.spec` 动态子模块 `hiddenimports` 与 `LicenseManager/LicenseManager.spec` Linux 打包支持。

## V172 完整 Linux 兼容适配、离线一键 Linux 打包脚本与 DieShiftWorkbench V30+ 无图形界面协同协议

基于 V171（`fb5126d`）完成全套 Linux 兼容适配、离线一键打包脚本与 `DieShiftWorkbench`（V30+）无窗口协同协议，并经独立只读代码审计子代理（`V172 Code Auditor`）审查闭环修复全部 15 项问题（3 P0 / 8 P1 / 4 P2）：(1) **Linux 打包与构建脚本**：`Die_Shift_Analyze.spec`（保持 `exe_name=f'Die_Shift_Analyze_{__version__}'`、`libcutensor` 禁用、Linux `icon=None`/`console=True`/`chmod 0o755` 及可选 `klayout` 模块提示）与 `RealDataAnalyse/RealDataAnalyse.spec`（跨平台 ELF、收集 `gdstk` 动态库与 `shapely.lib`）；根目录新增纯 LF 可执行离线脚本 `BUILD_LINUX.sh`（严格零联网、`ezdxf`/`openpyxl`/`PyInstaller` 校验、基于非软链+文件名正则+`\x7fELF` 魔数的 `clean_old_linux_artifacts` 不删共存 `*.exe`），更新 `.gitattributes`（`*.sh text eol=lf`）、`tools/package_release.py`（白名单加入 `BUILD_LINUX.sh` 与 `0o100755` ZIP 权限）及 `die_shift_studio/dependencies.py`（仅在 Windows 强制 `gdstk >= 1.0.2`）。(2) **跨平台路径、环境净化与 ELF 发现**：`die_shift_studio/worker_health.py` 新增 `clean_pyinstaller_env()`（优先还原 `LD_LIBRARY_PATH_ORIG`，无则剔除 `_MEIPASS`，并清 `_MEIPASS2`/`_PYI_*`/`QT_PLUGIN_PATH`/`PYTHONHOME`），全链路接入 `native_backend.py`（Linux 优先可执行 `klayout` + 常见路径）、`ipc_client.py`（补 `+x`、`offscreen`、剥离父工作台变量）与 `RealDataAnalyse/transport.py`（新增 `_is_elf_file`/`_is_pe_file`/`_ensure_executable`、`_find_backend_exe` 统一按 `(native_rank, is_versioned, exact, ver, priority, folded)` 排序使原生 ELF 严格优先于 Windows PE、`_search_roots` 跨目录优先原生 ELF、PE 执行报错友好提示、`_clean_child_env` 剥离 `_WORKBENCH_SESSION_ENV_VARS`、`_resolve_python_command` Linux 优先 `python3` 并补 `venv/bin/python`）；隔离 `launch_source.py`/`license_core.py` Windows 标志并在 `gui.py`/`style.py` 补齐 Linux 字体回退。(3) **无 `DISPLAY` 零 Qt 运行与工作台 V30+ 协同协议**：新增零 Qt 模块 `die_shift_studio/headless.py`（支持 `auto`/`evaluate`/`apply-layers`/`inspect`、`--help`、嵌套节解析、CLI `--project` 严格优先与防隐式配置图层覆写泄漏、UTF-8 控制台安全标记、`StatusReporter`/`CancelFileWatcher`/`SIGTERM`/`SIGINT` 与退出码 `0/1/2/130`）；更新 `main.py`（统一外层异常处理 + 零导入 `_quick_is_headless_hint` 防 `MessageBoxW` + 无 `DISPLAY` 自动为 `--measured-output`/`--smoke-test` 设 `offscreen`）、`die_shift_studio/startup_config.py`（支持 `no_window`/`status_file`/`result_file`/`cancel_file`/`auto_start`/`auto_close_on_error`/`PLP_WF_AUTO_CLOSE_ON_ERROR`，并在 4 处工程校验早期返回补齐 `**wf_common`）、`die_shift_studio/gui.py`（`expandvars`、`auto_close_on_error` 全路径、`WA_DeleteOnClose` 前记录 `_startup_status['failed']`、独立无父 `QTimer` 信号轮询）、`RealDataAnalyse/main.py`（环境配置早退防跌落、无 `DISPLAY` 自动无窗口）、`RealDataAnalyse/headless.py`（`PLP_WF_HEADLESS`/`--no-window`/`PLP_WF_*`/`auto_start`/安装根兜底）、`RealDataAnalyse/runner.py`（`managed_output` 限定项目自有目录并保护活动工作台协同文件）及 `RealDataAnalyse/gui.py`（`expandvars`、`auto_close_on_error` 全路径与独立无父 `QTimer` 信号轮询）。

## V171 RealDataAnalyse 图层定义全量过孔/线路层自动入 `G_COMMON`、实时 Map 小缩放显示优化与有量测原位/无量测对齐恢复

基于 V170（`71847e5`）完成三项 RealDataAnalyse 升级与修复，并经独立只读代码审计子代理（`Fast V171 Code Auditor`）闭环修复全部 5 项 P1 与 10+ 项 P2 问题：(1) `RealDataAnalyse/layer_def_common.py`（零 Qt/零 `scipy`，已入 `tools/package_release.py` `client_files`）提供 `resolve_layer_definition()`、`extract_required_via_route_layers()`、`has_likely_missing_via_route_layers()` 与 `inject_missing_via_route_into_g_common()`，统一适配方案一（`package_center` `G_COMMON` / `G_NOMINAL` / 无 `G_COMMON` / 展平）、方案二（本地 `(0,0)` `Package_*` 含 `retain_best_candidate` FAIL 保留）与方案三（`(0,0)` `G_COMMON` / 展平），并在 `ws_policy.py` 为 `G_ORIGINAL` 并入全部过孔/线路层及 `layer_definition` 对非重构层补偿的优先覆写；`backend_template.py` 在 `flatten_packages` 与模板合并前执行 `extra_common_injector` 且全层已备时返回 `rewrote_oas=False`；`runner.py` 跟踪 `joined_fast_level` 防止降级 `level=1` 透出；`startup_config.py`/`gui.py`/`headless.py`/`main.py` 完整支持 `layer_definition`/`layer_definition_file`/`--layer-definition`（含项目相对路径、缺失/非法告警、`test_v166` 共享配置兼容及严格跨工程隔离）。(2) `RealDataAnalyse/live_map.py` 重写 `_rasterize_dense_overview()`（半开物理像素区间、透明背景保网格、大框分流切片防性能悬崖、`1～2 px` 纯色 / `3～5 px` 同色系和谐边、严格严重度 Z 序 `UNMEASURED < PENDING < PASS < RUNNING < ERROR < FAIL`）与 `LiveMapCanvas._render_base_pixmap()`（HiDPI `dpr`、`<6 px` / `6～12 px` / `≥12 px` 三级自适应缩放）。(3) `RealDataAnalyse/theory_coords.py`（`ALIGN_VERSION = 4`、`PLACEMENT_MODE_UNMEASURED_ALIGNED`）、`excel.py`、`live_map.py` 与 `gui.py` 回退 V169 对有量测封装坐标的改写，默认 `snap_measured=False` 严格保持有量测封装原实测位置不变，仅对无量测 `G_ORIGINAL` 对齐位移至实测大板坐标系，同时在首次运行前自动无损恢复 V169 账本 `measured_position_um` 并保护已有 V169 封存分段的中途续算。

## V170 DieShiftAnalyze 工作流联动自动切换左侧「工艺」菜单与默认偏移/旋转参数更新

基于 V169（`2c4f6cd`）落地工作流联动自动切换左侧「工艺」菜单与默认芯片偏移/旋转参数调整，并经独立只读代码审计子代理（`V170 Code Auditor`）闭环修复全部 3 项问题（1 P1 / 2 P2）：(1) `die_shift_studio/startup_config.py`：`_INITIAL_TAB_ALIASES` 新增 `shift`/`offset`/`die_shift`/`偏移` → `shift`、`process`/`proc`/`工艺` → `process`、`settings`/`setting`/`设置` → `settings`、`output`/`export`/`输出` → `output`，新增共享规范化函数 `normalize_initial_tab()` 并由 `_parse_initial_tab()` 与 `gui.py` 共用（零新导入，与 `RealDataAnalyse` 零冲突）。(2) `die_shift_studio/gui.py`：`MainWindow.__init__` 新增可选 `ipc_endpoint=None`（在 `launch()` 中透传）并记录 `shift_index`/`process_index`/`settings_index`/`output_index`；新增 `MainWindow.apply_initial_tab(initial_tab=None)`，在 `__init__` 末尾与 `apply_startup_config()`（含 CLI `--project` 与自动打开/空白启动路径）调用，优先使用 `cfg.initial_tab`、次选 `PLP_WF_INITIAL_TAB`，并在 `measured`/`ipc_endpoint`/`remote_locked`/`requested_measured`/`requested_ipc_endpoint` 任一成立时统一跳过；未传入时默认停留「偏移」页。(3) `die_shift_studio/core.py`：`Parameters` 默认 `single_bound_x_um`/`single_bound_y_um`/`multi_bound_x_um`/`multi_bound_y_um` 均由 `25.0`/`35.0` 调整为 `15.0`，`bound_angle_deg` 保持 `1.0`；已有保存工程按显式 `parameters` 无损载入，同步更新 `tests/test_v8.py` 显式传 `25/35` 并新增 `tests/test_v170.py`。

## V169 RealDataAnalyse 默认严格按理论坐标 Excel（`PKG_Coords`）摆放全部封装

基于 V168（`2163322`）完成默认严格理论坐标 Excel 摆放升级，彻底消除 EMC 缩水导致的 ~1 μm 相邻封装拼缝重叠，并经独立只读代码审计子代理（`Fast V169 Code Auditor`）闭环修复全部 6 项问题（2 P1 / 4 P2）：(1) `RealDataAnalyse/theory_coords.py`：升级 `ALIGN_VERSION = 3`，新增 `PLACEMENT_MODE_STRICT = 'strict_theory_coords'` / `PLACEMENT_MODE_WARPED = 'warped_fallback'`、`_parse_xy_pair()`（拦截 `bool`/`NaN`/`Inf` 并规范化 `-0.0 -> 0.0`）、`_ledger_has_computed_or_sealed()`、`_compute_strict_placements()`、`_apply_measured_snap_updates_in_tx()`、`_restore_measured_positions_in_tx()`、`_decide_run_placement()`（计入 `compared > 0` 防 0 匹配误判）及 `_extract_unmeasured_board_sites()` 坐标系一致性校验；默认 `snap_measured=True` 将全部匹配有量测封装的 `packages.payload['position_um']` 严格对齐至 `PKG_Coords.xlsx`（原坐标保存于 `measured_position_um`，内部 `dies` 偏移原样保留），所有无量测位同样严格摆放于 `(package_x_um, package_y_um)`，清空/更换 Excel 时基于 `measured_position_um` 重新匹配并无损还原未匹配或清空封装；补充模式（`is_supplement=True`）不改写原坐标，预 V169 中途中断任务续算安全回退 `warped_fallback` 并告警。(2) 全链路接入：`excel.py`（普通导入 `snap_measured=True`，补充导入 `snap_measured=False`）、`runner.py`（`batch.submit` 弹出 `measured_position_um`、传递 `is_supplement`、透传告警、`_postprocess_final_stage` 兜底 `nominal_geometry`）、`layer_runner.py`（传递 `is_supplement` 与 `allow_snap_when_computed=True` 并弹出 `measured_position_um`）、`rigid_backend.py`（前置 `resolve_run_theory_coords` 至 `jobs` 读取前并统一 `is_supplement` 判定）、`live_map.py`（默认直绘严格 Excel 网格、`geom_key` 含 `placement_mode`、支持补充预览对齐与 `measured_position_um` 锚点及未匹配还原预览）与 `gui.py`（更新工具提示）。

## V168 RealDataAnalyse 有/无量测封装大板坐标系对齐修复与停止输出 `*_ERROR.xlsx`

基于 V167（`15650f1`）完成两项 RealDataAnalyse 修复与变更，并经独立只读代码审计子代理（`Fast V168 Code Auditor`）闭环修复全部 10 项问题（4 P1 / 6 P2）：(1) **修复有量测封装与无量测理论封装坐标错位**：对 `CPGD181PQ0A12` 原图 DXF 与四象限实测扫描实测确认 `MapSplitStudio` `PKG_Coords.xlsx` 零误差（`0.0000 μm`），错位（`Q2(6,9)` `ΔX=+61.374 μm, ΔY=-85.821 μm`）源于大板 EMC 缩水/非线性翘曲使实测封装位于机台实测坐标系而无量测 `G_ORIGINAL` 使用原始未形变 CAD 坐标；在 `RealDataAnalyse/quadrants.py` 为 `board_sites` 新增 `placement_um` 列，在 `RealDataAnalyse/theory_coords.py` 新增 `ALIGN_VERSION=2`、Pass-2 形变辅助补配、`align_unmeasured_theory_positions()` 三级对齐（`board_sites` 精确匹配 + 旧 10 列库成对中位差恢复 → 受条件数/IRLS/同掩膜 RMS/四角雅可比/外推域保护的纯 NumPy 分象限与整板 `quadratic`/`affine`/`shift` 拟合及退化象限回退全局 → 无形变 `raw`）、`theory_packages` 的 `place_x_um`/`place_y_um`/`align_source` 自动迁移与预 V168 账本只读 `_build_realign_plan()` 升级（保持冻结 `config` 兼容），并在 `RealDataAnalyse/live_map.py` 同步使用对齐坐标（含 `sqlite3.Error` 降级保护与 `align_version` 键刷新）。(2) **停止自动输出 `*_ERROR.xlsx`，保留良率报表 Excel 与芯片失效检查 TXT Map**：移除 `runner.py`、`layer_runner.py`、`rigid_backend.py` 的自动 `export_error_excel()` 调用与 `headless.py` 的 `[OUTPUT] ERROR_EXCEL=` 发射，在全路径（含非 `Output` 自定义目录）自动归档并移除旧版残留 `*_ERROR.xlsx`、清空陈旧 `publish['error_excel']`；保留 `export_error_excel`/`parse_error_excel` 供历史补充模式兼容；同步更新 `runner.py:_finalize_seal()` 改发保持当前阶段号的 `phase=True` 事件并同步 `gui.py` `_sealed_packages`，修复 `test_realdata_errors.py` 重复 `package_count` 回归。

## V167 RealDataAnalyse 整体工程内容加权进度条与可选界面严格按需惰性运算

基于 V166（`da7cc43`）完成两项 RealDataAnalyse 体验与性能优化，并经独立只读代码审计子代理（`Fast V167 Code Auditor`）闭环修复全部 8 项问题（1 P0 / 4 P1 / 3 P2）：(1) 新增 `RealDataAnalyse/progress_model.py`（`overall_progress_units()`、`overall_progress_percent()`、`parse_stage_tag()`、`format_progress_percent()`，已加入 `tools/package_release.py` `client_files`），统一驱动 `gui.py:ProgressBar` 与 `headless.py:_compute_percent()`：8 阶段后端（`DieShiftAnalyze`/`DieWarpStudio`）将 Stage 3+4 批量计算与分段封存按 `0.95*completed/total + 0.05*sealed/total` 连续映射至 `100..9300`（`1%..93%`），Stage 5/6/7 占 `9300..9960`，6 阶段后端（`LayerCompensation`/`RigidRunner`）批量计算占 `100..9400`（`1%..94%`）；在 `runner.py` 维护 `self.sealed_count` 并在 `_finalize_seal`、Stage 5/6/7 及 `layer_runner.py`/`rigid_backend.py` 透传完整包数与子阶段比例；修复无 `stage_index` 提示（`GlobalRunQueue`）误触 `idx<=0` 跳至 `99%`、方案二重算误读旧 `display_progress` 锁死 `94%/99%`、`headless.py` 续算未设 `stage_index=1` 污染 `max_units` 及 `ProgressBar.begin()` 未归零 `value()`。(2) 落地严格按需惰性 UI 与零空闲开销：`Window._live_map_active`（`threading.Event`）透传至 `Runner`/`LayerRunner`/`RigidRunner` 的 `track_running_state`（无窗口默认 `False`），未打开「实时Map显示」时完全跳过派发期 `state='running'` SQLite 写入，中途打开在上升沿一次性回填在途封装；`LiveMapWindow` 新增 `active_event`、`changeEvent()` 最小化暂停、`_release_on_close()`/`reject()` 彻底释放 `PanelMapModel`（数组/Excel 缓存）与 `LiveMapCanvas`（位图/选中缓存）内存并兼容关闭后重开；主窗口任务表采用空闲零句柄 `_db_file_sig()` 防 Windows `WinError 32` 锁、运行期持久 RO + `PRAGMA data_version` 节流（`1.5 s` / 大板筛选 `3.0 s`）、`changeEvent()`/`hideEvent()`/`_on_tab_changed()`/`finished()` 全面隔离隐藏/最小化/关闭态查询。

## V166 DieShiftAnalyze 启动配置原生支持 DieShiftWorkbench「图层定义」卡片

基于 V165（`3561bbc`）落地 `Die_Shift_Analyze.startup.json` 对 `DieShiftWorkbench`「图层定义」卡片 6 项可选顶层字段的原生支持，并经独立只读代码审计子代理（`V166 Code Auditor`）闭环修复全部 11 项问题（1 P0 / 6 P1 / 4 P2）：(1) `die_shift_studio/startup_config.py`：`StartupConfig` 新增可选 `roles`、`layer_order`、`visibility`、`layer_exports`、`layer_compensation`、`layer_definition` 与 `has_layer_overrides` 属性，仅在 `app == 'die_shift'` 路径延迟导入 `layer_roles`（`RealDataAnalyse.spec` 零新依赖）；新增 `_pick_field_value()`、`_parse_roles()`（兼容别名/`EXPORT_ONLY` 及去重覆写）、`_parse_layer_order()`、`_parse_bool_layer_map()`、`_parse_layer_compensation()`（保留显式 `0.0`）、`_has_nonfinite_float()`、`_parse_layer_definition()` 与 `apply_startup_layer_overrides()`（使用 `orig_roles` 基线、仅改传入字段、`topology_changed` 自动剥离陈旧 `partition_snapshot`/`saved_results`）；`load_startup_config()` 支持 `die_shift` 直接 `.gds`/`.gdsii`/`.oas`/`.oasis` 目标并在 `if not enabled:` 前提取 `raw_project` 防止跨工程泄漏。(2) `die_shift_studio/project.py`：`normalize_project()` 新增 `_has_nonfinite_float()` 与可选 `layer_definition` 校验（非 `dict` 或含 `NaN`/`Infinity` 抛 `ValueError`，缺失时不注入键）。(3) `die_shift_studio/gui.py`：`MainWindow` 新增 `self.layer_definition` 与 `self._pending_startup_layer_overrides`，在 `project_settings()`/`reset_project()` 读写/清理 `layer_definition`；`start_worker()` 新增 `on_error`、`load_gds()` 新增 `quiet_error` 与 `is_new_drawing`/`gds_changed_unreconciled` 防护（先 `refresh_jobs()` 再武装定时自动保存，避免未对齐 GDS 变更覆写原 `.dshift.json`，并在 `report` 与拓扑覆写冲突时置 `report=None`）；`set_data()` 新增 `is_new_drawing`/`allow_pending`/`startup_explicit_comp` 准确区分新图 RDL 默认 `+1.5 μm` 与显式 `0.0`；`apply_startup_config()` 先处理 `measured or ipc_endpoint` 保留 CLI `--project` 正常载入且跳过启动覆写，支持 `PLP_WF_STARTUP_CONFIG`、CLI 目录/文件/图纸匹配、直接图纸 `quiet_error=True` 及空白启动一次性待应用覆写；`watch_worker` 结束时保留并展示非空 `_startup_warning`。

## V165 RealDataAnalyse 完全无窗口模式（Headless CLI）与 AI 对接文档

基于 V164（`70e6434`）完成全部无窗口运行与 AI 集成文档需求，并经独立只读代码审计子代理（`Fast V165 Code Auditor`）审查闭环修复全部 17 项问题（3 P0 / 8 P1 / 4 P2 / 2 项文档与测试补齐）：(1) 新增 `RealDataAnalyse/headless.py`（已加入 `RealDataAnalyse/RealDataAnalyse.spec` `hiddenimports` 与 `tools/package_release.py` `client_files`），提供零 Qt 的 `run_cli()`、`_resolve_plan()`、`_inspect_project()`、`_run_plan()`、`HeadlessRunLog`（加锁同步文件与 `stdout` `text`/`jsonl` 发射，含 `[STATUS]`/`[STAGE]`/`[PROGRESS]`/`[OUTPUT]`/`RESULT` 标记）、`HeadlessStatusReporter`（原子 `status.json` 且在 `cancelled`/`failed` 保留中断前 `progress`/`database`/`metrics`）、`_CancelFileWatcher` 与无锁 `SIGINT`/`SIGTERM` 信号处理（退出码 `130`）、`_peek_early_sinks()`（早期校验失败亦按 `--config` 落盘报错）、`_find_latest_resumable_db()`（`--resume` 自动发现 `Tasks/*.sqlite` 未完成库）、`example_headless_config()`（`null` 自动继承项目/环境）以及 `ensure_stdio_for_headless()`（Windows 冻结 `console=False` EXE 兼容管道及 `AttachConsole(-1)`）。(2) 更新 `RealDataAnalyse/main.py` 统一 CLI/环境变量/`REALDATA_CONFIG_PATH`/`PLP_WF_STARTUP_CONFIG`/同目录 `RealDataAnalyse.startup.json` 的无窗口分发，加入 `_HEADLESS_ACTIVE` 与零导入兜底 `_should_suppress_messagebox()` 杜绝任何无窗口异常触发 Windows `MessageBoxW`。(3) 更新 `die_shift_studio/startup_config.py` 新增向后兼容 `headless` 字段（在全部早期返回分支保留 `headless=headless` 并在 `_RDA_PROJECT_SUFFIXES` 补充 `.lcomp.json`）；更新 `RealDataAnalyse/transport.py` 增加方案短别名并新增 `detach_linked_backends()` 使 `--keep-backends` 同步解除 `atexit` 关停钩子。(4) 同步输出完整对接规范至 `RealDataAnalyse/HEADLESS_INTEGRATION_GUIDE.md`、`docs/REALDATA_HEADLESS_INTEGRATION.md` 与工作区根目录 `REALDATA_HEADLESS_INTEGRATION_GUIDE.md`。

## V164 RealDataAnalyse 芯片理论位置坐标 Excel（无量测位原图 Cell 摆放）与「实时Map显示」交互窗口

基于 V163（`cea30e0`）完成全部 3 项用户需求并经独立只读代码审计子代理（`Fast V164 Code Auditor`）审查闭环修复全部 8 项问题（1 P0 / 4 P1 / 3 P2）：(1) **理论坐标 Excel 支持与无量测位共享 `G_ORIGINAL`**：新增 `RealDataAnalyse/theory_coords.py`（`is_theory_coords_excel()`、`discover_theory_coords_files()`、`load_theory_coords_excel(..., verify_sha256=...)`、`match_theory_to_measured()`、`store_theory_coords_in_ledger()`、`clear_theory_coords_in_ledger()`、`prepare_run_theory_coords()`/`commit_run_theory_coords()`/`resolve_run_theory_coords()`），兼容 `MapSplitStudio` `PKG_Coords` 契约且零 `scipy` 依赖（兼容 `RealDataAnalyse.spec` 打包排除列表）；`measurements.py:measurement_root()` 与 `projects.py`（`load_folder()`、`reload_folder_files()`、`save_folder()`、`theory_coords_file()`）完整隔离并自动发现理论坐标表（覆盖 `Excel/`、旧 `Excel/`、4Q/2 层测量父目录及项目根，支持文件替换自动回退与显式清空持久化）；`excel.py:import_files()` 持久化 `theory_packages` 表与 `meta['theory_coords']`；`backend_template.py:merge_templates_into_oas()` 新增 `add_unmeasured_original_cells` 复用唯一共享 `G_ORIGINAL` Cell 批量放置（兼容 Spec-1、`omit_error_packages`、`flatten_packages`）；`runner.py`（校验 `config` 兼容性后再提交账本，续算冻结 `theory_coords`，补充模式禁用重铺）、`layer_runner.py`（批量刷写 `state='running'` 避免逐包 `fsync` 并在中止/异常时复位 `running->pending`）与 `rigid_backend.py`（`project_info()` 透传 `top_cell`，批量刷写并复位 `running`，汇总 `unmeasured_original_packages`）全链路接入。(2) **「实时Map显示」独立可视化窗口**：新增 `RealDataAnalyse/live_map.py`（`PanelMapModel`、`LiveMapCanvas`、`LiveMapWindow`、`classify_package_status()`、`_rasterize_dense_overview()`），在 `gui.py` 「安全停止」右侧新增「实时Map显示」按钮（`busy(True)` 时保持启用）；展示无量测理论位空心框、有量测深蓝边框、未处理（`BDiagPattern`）/正在处理（`DiagCrossPattern`）/已处理完（`SolidPattern`）图案、自适应 `mm`/`μm` XY 坐标轴、`PASS`/`ERROR`/`FAIL` 实时配色与单击封装右上角统计 HUD；审计加固后实现全异常兜底（损坏/锁定 `.xlsx` 零崩溃）、持久只读 SQLite 连接 + `PRAGMA data_version`（规避 Windows NTFS WAL 缓存停滞）+ SQL 侧状态分类（跳过 5 万行 JSON 传输）、高密缩览向量化 RGBA 光栅化 + 拖拽缓存位图直绘、首开布局后自适应缩放、重点保缩放与切板清空陈旧选框。(3) `tools/package_release.py` 已将 `theory_coords.py` 与 `live_map.py` 加入 `client_files` 白名单。

## V163 修复 RealDataAnalyse 联动 DieWarpStudio 15 秒预热超时、陈旧取消标记与二级 `list index out of range` 崩溃

基于 V162（`e5d667c`）根治用户更新后联动 `DieWarpStudio V35` 触发 `TimeoutError: IPC reply timed out`（15 s）及二级 `IndexError: list index out of range` 的完整故障链：(1) `RealDataAnalyse/transport.py` 在 `Transport` 新增 `_rpc(..., timeout=None, stop=None)`（支持按调用覆写 `local_ipc.call` 超时并在 `slots.acquire` 与 `result.get` 内每 `0.25 s` 响应 `stop` 取消），`request()` 通过 `type(self).rpc is Transport.rpc and 'rpc' not in self.__dict__` 保持对历史 3 参 Mock `rpc` 100% 兼容，`wait_task()` 新增 `poll_timeout`（`DieWarpStudio` 非批量任务默认 `60 s`），`RemoteError.__init__()` 安全兼容 `None`/空 dict/字符串 `error`；(2) `RealDataAnalyse/runner.py` 新增 `_setup_rpc_timeout()`（默认 `300 s`，显式 `self.timeout > 0` 按 `max(base, min(timeout, 300))`）并在 `batch()` 中应用于 `session.prepare` 与同步 `batch.begin`（`output.configure`/`batch.end` 为 `min(setup_timeout, 60)`），新增 `校验并转换模板图纸` 与 `初始化批次与后端计算池` 阶段提示；当 `is_diewarp` 且 `not self.stop.is_set()` 时捕获 `session.prepare` 的陈旧 `status=='cancelled'` `RemoteError` 并交由 `batch.begin` 清零 `cancel_event`；彻底加固 `_error_brief()`、`_is_memory_error()` 与 `gui.py:1003` 消除空消息 `splitlines()[0]` 引发的 `IndexError: list index out of range`；(3) `RealDataAnalyse/instances.py` 为连接阶段的 `session.prepare` 传入 `timeout=max(transport.timeout, 60)`。

## V162 RealDataAnalyse 单面良率报表 Excel、芯片失效检查 TXT Map 与最终图纸输出/优化深度提速

基于 V161（`df4107d`）完成全部用户需求并经独立只读代码审计子代理（`Fast V161 Code Auditor`）闭环修复全部 8 项问题（0 P0 / 4 P1 / 4 P2）：(1) **单面良率报表 Excel 与芯片失效检查 TXT Map**：新增 `RealDataAnalyse/panel_reports.py`（已入 `tools/package_release.py` `client_files`），实现 `export_panel_reports()`、`yield_excel_path()`、`discover_input_txt_maps()`、`parse_input_txt_map()`、`_apply_ws_to_input_map()`、`_synthesize_quadrant_grid()`、`_write_yield_excel()`、`_write_txt_atomic()` 与 `_classify_package()`；`RealDataAnalyse/ws_policy.py:evaluate_package_ws()` 增写幂等 `ws_width_violated`/`ws_spacing_violated`；`RealDataAnalyse/runner.py` 在 `task.issues` 分页期同步记录紧凑 `drc_kinds` 并在 `publish()` 与 `completed_result()` 接入报告输出；`RealDataAnalyse/layer_runner.py:_run_panel()` 与 `RealDataAnalyse/rigid_backend.py:run()` 全链路同步接入。严格按单面（A/B）在与最终 OAS 相同的 `Output/` 目录写出 `62 × 8` `Sheet1` 模板格式 Excel 与 12 行 CRLF 头 `RowData:` TXT Map（缺失机台信息留空，支持同面原始机台 Map 自动发现、外框偏移对齐、多空格/Tab 解析与缺图自动网格合成，严防 A/B 串面与目录重复溢出，内置 XML/公式/文件名净化、Windows 占用改名回退与 `InterruptedError` 透传）。(2) **最终 OAS 输出与图形优化提速**：`RealDataAnalyse/boundary_optimizer.py` 新增 `_geos_rdp_indices()`（C++ GEOS `shapely.simplify` + `O(N)` 单调索引回溯，9.0× 提速）、零分配标量 `_optimize_mixed_straight_curved()`（向 `_optimize_general()` 透传 `sub_rdp`/`sub_d2`）、`_uniform_resample_precomputed()` 与 `n >= 256` 向量化 `_local_monotone_dev2()`；`RealDataAnalyse/result_geometry.py` 新增 `_changed_edge_component_bboxes()`、`_cached_rel_delta_dbu()` + `_shift_scale_delta()`（单步 `(c + base) * grid` + `1e-9 μm` 接缝守卫）、4 级 `simplify()`/`touches_layer()` 预筛（规避 `STRtree.query(..., predicate='dwithin')` 百倍慢路并将 `symmetric_difference` 削减 >50×）及批量 `flatten`；`RealDataAnalyse/backend_template.py` 批量 `flatten_packages` 与模板并入；`RealDataAnalyse/runner.py` 新增 `_will_postprocess_stage()` 使阶段 6 中间合图在阶段 7 必重写时采用 `join_level=1` 避免双重高压缩。

## V161 DieShiftAnalyze 动静区 DXF 多芯片复杂拓扑归类修复与 DIE1/DIE2…、_A_1/_A_2… 分层输出

基于 V160（`e80e714`）完成全部 2 项用户需求并经独立只读代码审计子代理（`V161 Code Auditor`）审查闭环修复全部 15 项问题（1 P0 / 8 P1 / 6 P2）：(1) **新图层契约与验证**：`die_shift_studio/region_contract.py` 新增 `PACKAGE_LAYER='PKG_REF'`、`DIE_LAYER_RE`、`RDL_REGION_RE`、`die_layer_name(index)`、`public_layer_name(base, kind)`、`parse_region_layer(name)`、`region_layer_base(name)`、`is_export_region_layer(name)`、`is_export_reference_layer(name)`、`is_reference_layer(name)`，升级 `verify_written_contours()` 支持 `*_A_<n>` / `*_B` / `*_C` 块与 `PKG_REF` / `DIE<n>` 闭合参考框并通过 `region_layer_base()` 聚合拓扑。(2) **多芯片复杂拓扑归类与逐芯片掩膜导出**：`die_shift_studio/branch_regions.py` 升级 `fixed_between_owners(..., moving_vias=())` 跳过含真实运动过孔单元、`_nominal_graph()` 过滤他芯片运动过孔伪静止端点（通过 `r._stays_by_net` `O(1)` 索引）、`assemble()` 在 `hinge_edges` 附带显式 `owner` 并补全 2-DIE `PairFrame` `can_move`、`shared_blocks()` 携带 `candidate_owners`；`die_shift_studio/region_abc.py` 为多芯片多切口 ABC 图形按单元邻接图构造各芯片互不重叠的 `local_source` 与 `ownership_seam`（彻底消除多 DIE 归属重叠报错与超集覆盖），并为纯 2-DIE 单切口恢复 `paired_vias`；`die_shift_studio/reconstruction.py` 在 `__init__` 预缓存 `_die_mean_bounds` 与 `_stays_by_net`，新增 `_die_bound_amp`/`_pick_multi_die_owner`（`statistics_only=True` 跳过零开销），为所有 `between_blocks` 写入准确 0-based `owner`、`b_nom` 按 `source \ active_a` 连通刚体判定、`PairFrame` 对端用 `source \ (A ∪ C ∪ between)` 计算，增加全连通刚体单元完备校验（深拷贝 `graph_eps` 防 `geometry_pool` 污染、超集裁切并重算几何、按未覆盖余量 `needed` 消除跨 Voronoi 接缝断片遗留 `_B`、尊重解锁/自定义 `between_blocks` 与 `custom=True` 端点、跳过 `box_invalid`），并在 `result` 附带 `die_centroids`；`die_shift_studio/region_export.py` 新增 `_die_reference_groups(..., die_centroids=...)` 与 `layer_contours` 逐芯片独立补偿排序生成 `DIE1`/`DIE2`/`DIE3`…，按四级优先级（默认动区间 → 默认端点 → 自定义动区间 → 自定义端点）维护互不相交 `C:0`/`C:1`/… 掩膜、支持 `use_live` 指针短路兼容动态帧、对齐 `edge_policies` 显式 `die:k` 与 `partition_ring` `dtype=object` 避免截断。(3) **往返导入与向后兼容**：`die_shift_studio/region_import.py` 新增 `parse_abc_layer`、`ContourMap` 与保留 `A_<die>` 标签的 `prepared_outline_id`/`_contour_outline_id`（`recover_metadata`/`validate_rebuild`/`saved_sections` 可检出 `_A_1`/`_A_2` 互换并兼容 V160 元数据）、`cuts()` 改用 `O(|A|+|D|)` WKB 集合支持分芯片端点配对、`read_domains()` 自动透传路径 `die_contours` 并拒绝同图 `A_1 + A_2` 缺 `_C`、`configure_portable()` 锁定 `die_mode` 并同步恢复 `reconstruction_endpoint_overrides`；`die_shift_studio/dxf_input.py` 将 `DIE1/DIE2…` 归并至 `128/0`（`芯片边框`）、要求非 `L<n>_D<m>` 层茎至少含 2 种不同 ABC 类别防误并普通层（如 `METAL_A_1`/`METAL_A_2`）并向 `saved_sections`/`read_domains`/`configure_portable` 透传 `die_contours`；`die_shift_studio/drawing_input.py`、`dxf_controls.py` 与 `export_ui.py` 同步更新。

## V160 DieShiftAnalyze 动静区 DXF 导出修复、改图增量保留动静区、重构提速与移除全部显卡/CUDA 加速

基于 V159（`72d4b37`）完成全部 5 项用户需求并经独立只读代码审计子代理（`V160 Code Auditor`）两轮审查闭环修复全部 16 项问题：(1) **DXF 动静区导出与回读修复**：`die_shift_studio/region_import.py:portable_sections()` 与 `die_shift_studio/reconstruction_overlay.py` 防护 `None`/空/点状/`ignored`/`orphan`/`box_invalid` 切口；`die_shift_studio/dxf_input.py:load()` 在存在 ABC 轮廓时设置 `minimum_edge_um: 0.` 避免短边收缩破坏圆角细边匹配。(2) **改图增量保留动静区**：`die_shift_studio/project_reconcile.py` 新增 `canonical_polygon_digest`（`simplify(1e-6)` 去 GDS 浮噪共线点）、`figure_geometry_hashes`、`partition_snapshot(..., settings_filtered=...)`、`_validate_partition_snapshot`、五级 `_match_layer_shapes`、支持部分/空映射的 `_match_dies`（避免删 DIE 失效且给 Step 2A 标记 `_die_remapped` 防二次映射）、按点分派支持拆分/合并多边形的 Step 2C、强化动/静孔分离校验的 `_validate_zones_on_shape` 与 `_try_install_abc`，以及基于 `_scoped_solver`（裁剪 `vias_by_target` + 共享 `shared_plan_pool`）与 `FixedRules` 的 `recover_modified_partitions()`；`die_shift_studio/gui.py` 接入 `_partition_snapshot_key()`、Stage 2 恢复、精准中文日志与保存时快照更新。(3) **重构路由提速**：`die_shift_studio/reconstruction_route.py` 新增 `_fast_single_split()`（含精确端点吸附与 `('prefix-fast', ...)` 门控 `fast_clean`）、`shapely.prepare` + 缓存 `_medial_kdtree()` + 欧氏 A* 不可变图 `trace()` 与单段投影批算；`die_shift_studio/reconstruction.py` 冻结 `manual_routes`/`manual_roots`/`added_roots` 并定义 `deleted_set` 恢复 `_try_fixed_plan` 跳过冗余 `choose()` 扫描与多候选早停；`die_shift_studio/reconstruction_zones.py:_clone_child()` 重置 `child.via_crossing_overrides=(None,None)` 防父区越孔策略泄漏。(4) **彻底删除显卡/CUDA 加速**：删除 `cuda_driver.py`、`cuda_kernels.cu`、`cuda_kernels.ptx`、`tools/generate_cuda_ptx.py`、`tools/benchmark_acceleration_v32.py`、`tests/cuda_test_driver.cpp`、`tests/gui_v32.py`；精简 `acceleration.py` 为纯 CPU FP64 变换与 `fftconvolve`；移除 `ViewSettings.acceleration`（`from_dict()` 静默 `pop('acceleration', None)` 保旧工程兼容）、`gui.py`「显卡加速」控件与 `hardware_worker`/`discover_hardware()`、`main.py --gpu-info`、10 个计算模块的 `acceleration`/`backend` 传参、19 处历史测试/工具 `hardware_worker` 与 4 份旧脚本失效调用，并同步清理 `Die_Shift_Analyze.spec`、`tools/package_release.py`、`tools/windows_acceptance.py` 及 `.github/workflows/windows-runtime.yml`。

## V159 RealDataAnalyse 联动 DieShiftWorkbench V17 启动自动化与会话级并行资源调度

基于 V158（`8a79e5a`）完成 DieShiftWorkbench V17 启动自动化联动并闭环修复 7 项独立审计问题：(1) `die_shift_studio/startup_config.py`：`StartupConfig` 新增 `auto_create_task`、`auto_compute_panel`、`auto_close_on_finish`、`workers`、`memory_mb` 与 `explicit_disable`，新增 `load_env_automation_defaults()`、`_resolve_optional_bool_with_env()`（区分 `default` 与 `env_fallback`，非法 JSON 回退安全 `False`）与 `_resolve_optional_int_limit()`（`null`/空串回退环境变量，精确 `0` 显式默认自动，取整前按 `1～64` / `128～1048576` 区间校验并安全回退 `None`）；`auto_open=false` 或非 `real_data` 严格关闭全部自动化字段。(2) `RealDataAnalyse/gui.py`：`Worker.run()` 防空异常串、`Window.execute()` 新增线程结束后 `QTimer.singleShot(0, ...)` `on_finished(ok, val)` 回调、`Window._startup_resource_baseline` 保持工作台 `workers`/`memory_mb` 仅会话生效不覆写 `RealDataAnalyse.project.json`（用户手动改动仍落盘）、`Window._run_post_open_automation()` 串行衔接 `open_folder()` → 校验 `_has_enabled_measurement_files()` → 切至 `task_tab` → `do_import()` → 校验 SQLite 文件存在 → `do_run(suppress_completion_dialog=True)` → `auto_close_on_finish` 调用 `self.close()` 同步清理联动后端进程（失败或 `auto_close_on_finish=false` 保留窗口）；`apply_startup_config()` 兼容 `PLP_WF_STARTUP_CONFIG` 与 CLI `--project`（结合 `explicit_disable` 保留环境变量兜底）且对无自动化参数的旧配置保持原 `open_folder(p, link=lnk)` 调用签名完全兼容。

## V158 RealDataAnalyse 全后端通用「线宽/线距卡控策略」、超规格1共享原始图形填充与零重复计数/零重复DRC

基于 V157（`a8f07d5`）完成全部需求并闭环修复 7 项独立审计问题（5 高危 / 2 中危）：(1) 新增 `RealDataAnalyse/ws_policy.py`（已入 `tools/package_release.py` 白名单）：实现 `normalize_ws_gate()`、`ws_gate_config_entry()`、`ws_gate_search_limits()`、`ws_gate_needs_per_package_ws()`、`receipt_has_required_ws()`、`format_ws_pair()`、幂等去重判定 `evaluate_package_ws()`，以及遵循工程 `layer_exports`/`export_flags`/`default_export(role)` 与先平移后补偿的单一共享 Cell 构建器 `build_original_cell_in_library()`（支持方案二 `'top'`/`'source'`/`pkg_layer` 及 `.gdsii`）。(2) `RealDataAnalyse/gui.py` 在「忽略DRC」行正下方新增全后端通用 `ws_gate_enabled`（「线宽/线距卡控策略」）与参数行（`应对策略` 下拉框 `无`/`超出规格1自动填充原始图形`、2 位小数 `线宽`/`线距` 及自动显隐 `规格1 线宽`/`规格1 线距`），在 `ProgressBar` 启用超规格1策略时于 `FAIL` 后实时展示 `超规格1 <N>`，同步 `controls`/`open_folder`/`do_run`/`busy` 与 `FAIL_FILTER_WHERE` 表格筛选及方案二完成弹窗 `PASS` 统计。(3) `die_shift_studio/drc_ws.py` 扩展 `measure_layout_packages_ws(..., return_per_package=True, gate_limits=...)` 以无损上界 `max(min_w, gate_w + 0.01)` 在单遍去重扫描内同步返回逐封装 W/S；`RealDataAnalyse/result_geometry.py` 透传单遍结果；`RealDataAnalyse/backend_template.py` 在 `merge_templates_into_oas()` 支持 `replace_with_original_cells` + `original_cell_builder`（构建唯一 `G_ORIGINAL`、剥离重构几何与 `ERROR`/`ERROR2`/`FAIL` 标记、兼容 `create_cells=True/False` 并豁免 `omit_error_packages`）。(4) `RealDataAnalyse/runner.py`、`layer_runner.py`、`excel.py`、`storage.py` 全链路接入：方案一零冗余扫描直接 `O(1)` 复用回执 W/S，方案二使用独立 `_source_ws`（与面板动态 `min_width_um` 隔离并支持非 RE 工程回退）实现纯刚性层 `O(1)` 复用，方案三单遍复用且在 `strategy='无'` 跳过阶段 6 重写；同步加固 `batch()` 后台整理后刷新 `prior` 账本计数及暂停/异常绝不误标 `ws_fallback_done=True`。

## V157 RealDataAnalyse 方案一兄弟目录发现、工作台启动配置与默认任务页联动及三后端隐藏/后台启动

基于 V156（`062543d`）落地四项需求并闭环修复 8 项独立审计问题：(1) **方案一自动发现与工作台目录透传**：`RealDataAnalyse/transport.py` 将 `_BACKEND_EXE_STEMS[BACKEND_DIE_SHIFT]` 扩展为 `('Die_Shift_Analyze', 'DieShiftAnalyze')`（regex 兼容 `[_-]?v(\d+)`），新增 `BACKEND_DIR_ENV_VARS` / `env_backend_dir()` 与 `_is_realdata_package_dir()`，在 `resolve_app(BACKEND_DIE_SHIFT)` 中依次探测 `root`、`root/dist`、`root/DieShiftAnalyze(/dist)`、`root.parent/DieShiftAnalyze(/dist)` 并屏蔽非方案一 `main.py`；`RealDataAnalyse/gui.py` 新增 `_is_valid_backend_dir()`、`_current_backend_dir_with_source()` 与 `set_startup_backend_dirs()`，按「有效手动 `QSettings` 目录 > `startup.json` `backend_dirs` > `PLP_WF_BACKEND_DIR_*` > 兄弟目录自动发现」解析且绝不覆盖用户 `QSettings`。(2) **启动配置与默认「任务运行」页**：`die_shift_studio/startup_config.py` 在 `StartupConfig` 新增 `initial_tab` 与 `backend_dirs`（零跨包依赖），在 `auto_open=False`/缺工程早期返回前解析并零警告透传，支持别名规范化、分节 `null`/`""` 清空顶层键及 NUL/相对盘符保护；`RealDataAnalyse/gui.py` 新增 `_should_open_task_tab()` 与 `apply_initial_tab()`（显式 `initial_tab` 优先，缺省回退 `PLP_WF_INITIAL_TAB`/`_launched_from_workbench()`），`apply_startup_config()` 优先识别 `PLP_WF_STARTUP_CONFIG` 并对 `auto_open=False` 及 CLI `--project` 均保留透传。(3) **三后端隐藏/后台启动**：`RealDataAnalyse/transport.py` 新增 `_show_backend_gui_override()`、`_windows_hidden_startupinfo()`、私有强类型 `_get_win32_user32()`、`_lower_backend_windows_win32()`、`_fresh_endpoint_pid()` 与 `_suppress_backend_foreground_win32()`（防陈旧 `endpoint.json` PID 复用校验、45 s 冷启窗口与就绪 2 s 早退），`_clean_child_env()` 注入 `RDA_HIDDEN_BACKEND=1`（非 Windows 方案三设 `QT_QPA_PLATFORM=offscreen`）；`die_shift_studio/gui.py` 与 `main.py` 支持方案一真隐藏运行（不调用 `window.show()`、`closeEvent` 触发 `app.quit()`、缺 KLayout 走 `startup_error` 不挂死、崩溃不弹 `MessageBoxW`）。

## V156 RealDataAnalyse 方案二建 Cell 与紧凑编码、删除计划任务、后端启停加载遮罩、补充模式多余 Excel 自动去重与 Workbench 默认任务页

基于 V155（`db2b948`）落地五项需求并闭环修复 7 项独立审计缺陷：(1) **方案二建 Cell 与紧凑编码**：`RealDataAnalyse/backend_template.py` 在 `merge_templates_into_oas()` 新增 `force_rewrite` 并将 `flatten_packages` 改为最多 16 层递归溶解（保留 `G_`/`RDA_LAYER_`/`RDA_TEMPLATE_` 共享 Cell，彻底溶解 `Package_*` 及 `Package_*_L*`）；`RealDataAnalyse/layer_runner.py` 接收 `create_cells` 与 `result_options`（`compact`/`level`）并在关闭建 Cell 或开启紧凑编码时走整理写出；`RealDataAnalyse/gui.py` 删除 `native_output_label`，方案二显示「结果自动建Cell」（默认不勾选，通过 `_create_cells_by_backend` 隔离并随 `open_folder` 重置）与「紧凑编码」/「压缩等级」（默认勾选、等级 6）。(2) **彻底删除计划任务**：删除 `RealDataAnalyse/plans.py`、`plan_ui.py`、`tests/test_realdata_plans.py`、`gui_realdata_plans.py`、`gui_realdata_plans_process.py`，清理 `gui.py`、`main.py`（移除 `--run-plans`）、`package_release.py`、`windows_acceptance.py`、`.github/workflows/windows-runtime.yml`、`RealDataAnalyse/README.md` 与 `tests/test_realdata_errors.py`。(3) **后端启停圆圈旋转加载动画与参数锁**：`RealDataAnalyse/widgets.py` 新增 `_SpinnerRing` 与 `LoadingOverlay`（`QPainter` 抗锯齿圆环、`30 ms` 定时器、`setFocus()` 与鼠标/键盘事件拦截）；`gui.py` 维护 `_backend_spinner_depth` 嵌套计数并锁定全部参数与调试控件，`closeEvent` 通过后台线程执行 `shutdown_linked_backends()` 并以 `ExcludeUserInputEvents` 泵动动画；`instances.py`、`runner.py`、`layer_runner.py`、`gui.py` 全路径成对发出 `backend_busy` 信号。(4) **补充模式多余 Excel 自动去重**：`RealDataAnalyse/supplement.py` 新增 `select_active_supplement_files()` 与 `deduplicate_supplement_entries()`（有界 16 KB CSV 嗅探、同路径去重、同主名/`.xlsx`/最新 `mtime` 排序），接入 `projects.py`（`load_folder`/`reload_folder_files`）与 `gui.py`（含生产测量模式免读盘快退）。(5) **`DieShiftWorkbench` 默认进入「任务运行」页**：`gui.py:_launched_from_workbench()` 检测 `PLP_WF_*` 环境变量及 3 层父进程，命中时 `Window.__init__` 默认切至 `self.task_tab`。

## V155 RealDataAnalyse 支持方案二打包程序 `DieShiftMethod_V*.exe` 自动发现、联动运行与 `.dmethod.json` 项目兼容

基于 V154（`bcf95ae`）补齐 `[方案二]DieShiftMethod` 打包程序 `DieShiftMethod_V*.exe` 的全链路发现与应用：`RealDataAnalyse/transport.py` 将 `_BACKEND_EXE_STEMS` 升级为多主名元组（`BACKEND_LAYER: ('DieShiftMethod', 'LayerCompensation')`），重构 `_find_backend_exe()`（按 `(exact, ver, stem_priority, folded)` 数值排序且版本化 EXE 优先于无版本号旧 EXE）、新增 `_is_dieshift_checkout()`/`_unique_existing_dirs()`/`_search_roots()`，使 `resolve_app(BACKEND_LAYER)` 既支持 `installation()` 同目录与多级 `dist/` / `DieShiftMethod` / `DieShiftMethod2/RE_gds_analysis` / `LayerCompensation` 自动与手动发现，又绝不误选 `DieShiftAnalyze` 的 `main.py`；`Transport.request('info')` 与 `instances.py:connect()` 通过 `match_backend_name()` 兼容 `LayerCompensation`/`DieShiftMethod` 回报并保留未知后端拒绝；`RealDataAnalyse/gui.py` 在 `backend_dir_label` 与 `select_backend_dir` 日志中直接显示实际命中的 EXE 文件名；`RealDataAnalyse/projects.py`（新增 `is_layer_method_project()` 并在 `load_folder` 中对 `.dshift.json` 与 `.dmethod.json`/`.re_gds.json` 共存按所选后端消歧）、`RealDataAnalyse/re_project_format.py`（支持 `mode='multi'`）与 `die_shift_studio/startup_config.py`（`_RDA_PROJECT_SUFFIXES` 加入 `.dmethod.json`）同步适配方案二 V6/V7 项目格式。

## V154 RealDataAnalyse 方案一/二/三后端命名、补充运行模式（含方案二→方案三刚体基准 IPC）、多模板合并与「不输出失效封装」

基于 V153（`fb9e687`）落地 RealDataAnalyse 四项核心功能并闭环修复 12 项审计/回归缺陷：(1) **后端方案命名**：`RealDataAnalyse/transport.py` 新增 `BACKEND_DISPLAY_ORDER`、`BACKEND_DISPLAY_NAMES`、`backend_display_name()`、`match_backend_name()` 与 `linked_backend_names(display=...)`，升级 `normalize_backend()` 统一兼容 `[方案一]DieShiftAnalyze` / `[方案二]DieShiftMethod` / `[方案三]DieWarpStudio` 与旧内部 ID 及别名，并为非路径 Mock 端点添加 `isinstance(..., (str, os.PathLike))` 守卫；`RealDataAnalyse/gui.py` 通过 `_BackendComboBox` 展示方案名并透明兼容旧 `setCurrentText()`/`findText()`。(2) **补充运行模式与方案二 → 方案三刚体基准**：新增 `RealDataAnalyse/supplement.py`（并加入 `tools/package_release.py` `client_files`），提供 `classify_supplement_table()`、`discover_supplement_files()`、`parse_coord()`、`parse_dies_text()`（按位置顺序 `1..N` 映射避免 `DIE101`/`DIE2` 错位）、`parse_error_excel()`（跳过前导空行与公式/非法 Cell 防护）、`parse_compensation_report()`（支持 `.xlsx` 与 UTF-8-SIG/GB18030/GBK `.csv`）、精确 SE(2) `compose_inv_rigid()`/`compute_scheme2_rigid_base()` 与 `build_supplement_packages()`（支持 1 份 ERROR Excel、ERROR + 方案二补偿 Excel 或单补偿报告排除 `PASS`/`NOMINAL`/`UNCHECKED`，并向后兼容旧版 `:g` 截断/原点导出的 ERROR Excel）；`RealDataAnalyse/excel.py` 新增 `_format_fixed_num()` 固定 3/6 位小数消除 510 mm 大板坐标截断；`RealDataAnalyse/layer_runner.py` 新增 `compensation_excel_path()`、`_csv_cell_value()`（保留前导零文本 ID）与 `publish_compensation_xlsx()` 直接输出 `Output/<stem>_compensation.xlsx` 并持久化 `server_info` 保证 `*_ERROR.xlsx` 输出真实封装中心；`RealDataAnalyse/runner.py` 在 `prepare()` 强制校验 `DieWarpStudio` `capabilities.rigid_base_compensation`、在 `batch()` 发送 `rigid_base_mode='scheme2_best_candidate'`、在 `_one()` 对非 DieWarp 后端剥离 `rigid_base`/`scheme2_compensation` 且禁用刚体基准封装的 `nominal_bypass`；完整接口文档同时写入仓库 `docs/DIEWARP_SCHEME2_BASE_IPC.md` 与本地工作区根 `DIEWARP_SCHEME2_BASE_IPC.md`。(3) **多模板自动合并与「不输出失效封装」**：`RealDataAnalyse/projects.py` 新增 `discover_templates()`、`split_template_spec()`、`template_files()`、`format_templates_text()` 并在 `load_folder()`/`reload_folder_files()` 自动识别补充 Excel 与全部模板；`RealDataAnalyse/backend_template.py` 新增 `_prune_unreachable_cells()` 与 `merge_templates_into_oas(..., omit_package_cells, replace_package_cells, flatten_packages)`（按 `out_lib.unit` 原生重缩放读入并收紧 `precision`、`G_TPL<k>_` 零冲突重命名、`flatten_packages` 仅以 `ref.repetition.size <= 1` 溶解非 `G_*` 封装引用保留 `G_COMMON`、检出展平旧模板未匹配替换并告警）；`runner.py`（保持 `keep_cells` 直至阶段 6 再剔除与可选溶解）、`layer_runner.py`、`rigid_backend.py`、`plans.py` 与 `gui.py`（新增默认不勾选的 `omit_error_packages`「不输出失效封装」、多选模板按钮与补充模式横幅）全链路接入。

## V153 DieShiftAnalyze 关闭时自动保存未保存工程与 RealDataAnalyse 全后端自动输出 Output ERROR Excel

基于 V152（`a3d1ecf`）落地两项需求并闭环修复 12 项独立审计缺陷：(1) DieShiftAnalyze 关闭自动保存：`die_shift_studio/project_autosave.py` 新增 `_close_path()` 与 `save_on_close()`（关闭前先 `interpretText()` 提交焦点 `QAbstractSpinBox`、检测设置指纹变更、`_staged_node_edits`/`_staged_restored_edits` 及完整未落盘/侧车缺失的 `saved_results`，有未保存完整结果时走 `write_project(..., autosave=False)` 否则走 `autosave=True` 保留既有匹配结果）；`die_shift_studio/gui.py` 在 `area_changed()` → `load_gds(preserve_autosave=True)` 保留原自动保存基线、在 `write_project(autosave=True)` 加固非字典 JSON 防护、在 `closeEvent()` 首行锁存 `_close_skip_autosave`（覆盖 `remote_locked`/`requested_measured`/`measured_output` 活跃态）、Pass 1 仅停定时器与取消运行中良率线程而不提前 `reset()`（并锁存 `_close_results_incomplete`）、终轮先回滚未校验 `_reconstruction_edit` 再调用 `autosave.save_on_close()` 最后 `reset()`；`die_shift_studio/measured_ui.py` 在 `app.shutdown` 置 `_close_skip_autosave=True` 并在 `tick()` 关闭期间停止翻转 `remote_locked` 与叠加层。(2) RealDataAnalyse 全后端 `Output/` ERROR Excel：`RealDataAnalyse/excel.py` 抽出共享 `TASK_TABLE_HEADERS` / `ERROR_EXCEL_HEADERS`、`ERROR_FILTER_WHERE`（含 `sealing_with_issues`）、`_PACKAGE_STATE_LABELS`、`package_center_offset()`、`format_package_coord()`、`format_die_pose()`、`layer_result_text()`、`format_task_table_row()`、`error_excel_path()` 与流式 `export_error_excel()`（`Workbook(write_only=True)` + `WriteOnlyCell` `data_type='s'` 防公式解析 + 剔除非法 XML 控制字符 + 占用自动时间戳改名回退 + 0 行仅写表头）；`RealDataAnalyse/gui.py` 复用共享常量与行格式化函数保证界面与 Excel 100% 一致；`runner.py:Runner.publish()`（`OtherOutputFiles` 归档及状态提交之后）、`layer_runner.py:LayerRunner.run()` 与 `rigid_backend.py:RigidRunner.run()`（含历史备份与日志回调）全量接入；同步更新 8 个既有测试中 `Output.iterdir()` 断言并新增 `tests/test_v153.py`。

## V152 RealDataAnalyse 全部三个后端联动软件（DieShiftAnalyze / DieWarpStudio / LayerCompensation（DieShiftMethod））同步自动关闭

基于 V151（`fe2dbdd`）将同步联动关闭与零残留进程树清理全面扩展至 `BACKENDS = ('DieShiftAnalyze', 'DieWarpStudio', 'LayerCompensation')` 全部三个后端：`RealDataAnalyse/transport.py` 移除 `register_linked_backend()`、`update_linked_backend()`、`adopt_linked_backend()`、`Transport.rpc()`、`Transport.launch()`、`Transport.recycle()` 中仅限 `BACKEND_DIE_WARP` 的过滤条件，新增 `linked_backend_names()`，默认 `graceful_timeout` 调整为 `10.0 s` 供 `DieShiftAnalyze` 排空 `BatchWorkers` 与 `_MEI*`；将 `_orphaned_linked_diewarp_root` 重命名为 `_orphaned_linked_backend_root`（保留旧名别名）并改为先检测父进程是否为另一存活 `RealDataAnalyse` 再仅对非 Python 同 `exe()` 可执行文件上溯 bootloader；`shutdown_linked_backends()` 新增 `to_wait` 过滤，对非本进程启动且回报活跃 `batch`/`running`/`sealing_tasks` 的接管实例安全跳过，`_record_matches_transport()` 与 `register_linked_backend()` 补齐 PID `create_time` 防复用校验；`_backend_script_names()` 在 `BACKEND_LAYER` 优先发现 `layer_compensation_service.py`（兼容 `DieShiftMethod2/RE_gds_analysis` 并回退 `main.py`，冻结态仍优先 `LayerCompensation_V*.exe`）；`RealDataAnalyse/runner.py`、`layer_runner.py`、`excel.py`、`plans.py` 全路径补齐 `adopt_linked_backend()` 与死亡确认后的 `unregister_linked_backend()`；`RealDataAnalyse/gui.py` 在 `Window.closeEvent()` 动态展示所有已追踪后端名称并在 `_match_backend_name()` 映射 `DieShiftMethod`/`DieShiftMethod2 → LayerCompensation`。

## V151 RealDataAnalyse 同步关闭联动 DieWarpStudio（零残留进程）与阶段 5 深度提速

基于 V150（`91014e4`）落地两项需求并闭环修复 11 项代码审计缺陷：(1) 联动 `DieWarpStudio` 同步关闭与零残留进程树清理：`die_shift_studio/worker_health.py` 新增 `snapshot_process_tree()` 与要求非空 `create_time` 的 `terminate_tracked_pids()`，并扩展 `cleanup_registered_resources()` 兼容 `Popen`；`RealDataAnalyse/transport.py` 新增 `_LinkedBackendRecord` / `_LINKED_BACKENDS` 进程级注册表、`register_linked_backend()`、`update_linked_backend()`（严格按进程/实例身份匹配，杜绝陈旧记录按端点劫持外部实例）、`adopt_linked_backend()`（`_orphaned_linked_diewarp_root()` 返回最上层同名 PyInstaller bootloader `(boot_pid, boot_birth)` 并检查 `transport.starting`）、`unregister_linked_backend()`、`has_linked_backends()`、`shutdown_linked_backends()`（发令前预拍全递归进程树快照、仅向已绑定端点发送 `compute.cancel` + `app.shutdown(retries=0)` 并将 `EOFError`/端点消失计入优雅宽限、跳过 `.batch-run` 外锁活跃批次、共享宽限期后以 `terminate_tracked_pids()` 先子后父清理全部顽固与孤儿孙进程并按 `instance_id`/`process_created` 安全清理陈旧端点）与 `atexit` LIFO 钩子，同时在 `Transport.launch()` 清空旧 `descriptor`/`_cached_descriptor` 并在 `Transport.recycle()` 对 `descriptor['pid']` 仅在 `owns_descriptor()` 下按 `terminate_tracked_pids()` 校验强杀；联动接入 `instances.py`、`runner.py`、`plans.py`、`main.py` 及 `gui.py`（`execute()` 与 `closeEvent()` 同步置 `pending_close=True` + `ExcludeUserInputEvents`）。(2) 阶段 5 提速：`die_shift_studio/drc_ws.py` `_shapely_geom_min_ws()` 改用 `STRtree(shapely.box)` 盒查并以钳位 `eff_search` 精确更新 `probe_ver`/`w_verified`/`s_verified`；`RealDataAnalyse/boundary_optimizer.py` 新增 `_local_monotone_dev2()`（内联标量点段距 + `orig_indices`）、带局部 3 点弦偏校验的圆/圆弧早退、`_collapse_straight_runs()` 向量化 3 点快筛与惰性 `orig_f`、`_duplicate_vertex_mask()` 32 位 `int64` 位打包排序、`_rdp_indices_with_dev()` 惰性 `.tolist()` 及 `optimize_ring()` 复用 `turn_metrics`/`dup_mask`；`RealDataAnalyse/result_geometry.py` 新增 `_changed_edges_bbox()` + `q_allowed_t` 精确过滤、`_fast_hausdorff_le()` 及按顶点数批量 `np.stack` + 整数 `key_id` 的 `factor_vias()`。

## V150 打包 EXE 文件名带版本号 Vxx、中键拖动无白边露馅优化与代码审计闭环

基于 V149（`9af1783`）落地两项需求并完成独立代码审计闭环：(1) 版本化 EXE 打包与全链路适配：`Die_Shift_Analyze.spec`、`RealDataAnalyse/RealDataAnalyse.spec`、`LicenseManager/LicenseManager.spec` 动态导入 `die_shift_studio.__version__` 产出 `Die_Shift_Analyze_{__version__}.exe` / `RealDataAnalyse_{__version__}.exe` / `LicenseManager_{__version__}.exe`（`size-report.json` 增记 `exe_name`）；`die_shift_studio/dependencies.py` 支持 `--version` CLI 输出；`BUILD.bat` / `LicenseManager_BUILD.bat` 用外层双引号 `""%DSA_PYTHON%" -m die_shift_studio.dependencies --version"` 读取版本号并校验版本化产物；`DieShiftAnalyze_RUN.bat` / `RealDataAnalyze_RUN.bat` 以纯 CMD 数值比较选出同目录或 `dist\` 中最高 `V<N>` 版本 EXE（全 `for /f` 加 `eol=:` 防含 `;` 文件名并回退旧版无版本号 EXE 与源码）；`RealDataAnalyse/transport.py` 新增 `_find_backend_exe()` / `_resolve_in_folder()` 支持版本感知发现（`DieShiftAnalyze` 优先同版本号其次最高 `V<N>`，`DieWarpStudio`/`LayerCompensation` 按数值 `V<N>` 降序，冻结 `app_dir` 优先所有候选目录 EXE 并过滤主目录 `main.py`，`find_starting()`/`launch()` 统一 `.resolve()`）；`RealDataAnalyse/rigid_backend.py` 记录 `Path(sys.executable).name`；`die_shift_studio/startup_config.py` 在冻结态按软件前缀隔离并优先匹配 `<exe_stem>.startup.json`；`tools/windows_acceptance.py` 与 `.github/workflows/windows-runtime.yml` / `windows-v79.yml` 同步使用带版本号 EXE。(2) 中键平移无白边露馅：`die_shift_studio/navigation.py` 以直接实时矢量重绘 `_draw_live_pan()`（缓存样式动态轻量化 `LineCollection` 网格、`_clip_for_live_pan()` 临时裁剪无裁剪标注与 `ax.spines` 防污染刻度区、复用 `SceneRenderer._cached_legend` 离屏透明图例）取代单视口 RGBA 移位白边填充，前置 `transData.inverted()` 校验并将 `cancel(commit=...)` 释放纳入 `try...finally` 杜绝 `set_ui_interaction(True)` 泄漏；`die_shift_studio/gui.py` 接入 `flush_pan_viewport()` / `prepare_pan_viewport()`（触达 `view_bounds` 前同步重载下一块 `±35%` 视口几何并重锚）/ `commit_pan_viewport()`（空画布走 `draw_idle()`）并在关闭/`reset_plot`/`_cancel_project_workers` 传 `commit=False` 且清空 `view_bounds`；`die_shift_studio/reconstruction_overlay.py`（`CutDrag.move`）与 `die_shift_studio/width_overlay.py`（`WidthOverlay.hover`）在 `navigation.drag is not None` 时短路防闪烁与整帧重绘。

## V149 DieShiftAnalyze 与 RealDataAnalyse 支持 EXE 同目录 JSON 配置启动自动打开工程

基于 V148（`7d766f4`）新增双软件 EXE 同目录 JSON 启动自动打开工程能力：`die_shift_studio/startup_config.py` 实现 `StartupConfig`、`find_startup_config()`、`resolve_startup_folder()`、`load_startup_config()`（仅依赖标准库与 `die_shift_studio.jobs`，按分软件 `*.startup.json` → `startup_config.json` 顺序读取，支持 UTF-8 BOM、有序 `_SECTION_ALIASES`、同义开关冲突保守关闭、`OSError`/`PermissionError` 全面兜底、拒绝 Windows 相对盘符路径、绝对软链 `.resolve()`、`RealDataAnalyse.project.json` 与 `Jobs/` 平铺/子目录工程解析、以及预校验 DieShiftAnalyze `schema_version`/必填键与 RealDataAnalyse 有效工程清单）；`die_shift_studio/gui.py` 新增 `apply_startup_config()` 并在 `launch()` 调用（CLI `--project` 优先、`measured`/`ipc_endpoint` 跳过、启动自动打开走 `load_project(..., quiet_error=True)` 零弹窗并由 `watch_worker.finish()` 恢复 `_startup_warning` 状态栏提示，同时 `load_project` 改用 `utf-8-sig` 读工程）；`RealDataAnalyse/gui.py` 新增 `_match_backend_name()`、`_is_foreign_default_endpoint()`、`apply_startup_config()` 并在 `launch(project=None)` 调用（会话级 `backend` 不写 `QSettings`、修正跨后端陈旧默认 `endpoint`、`Window._closed` 防关闭后 `singleShot` 触发、CLI `--project` 优先 CWD 解析且保留可见错误提示）；`RealDataAnalyse/main.py` 新增可选 `--project` 参数（无参仍调用 0 参 `launch()` 保兼容）；`Die_Shift_Analyze.spec` 与 `RealDataAnalyse/RealDataAnalyse.spec` 均在 `hiddenimports` 加入 `die_shift_studio.startup_config`。

## V148 DieShiftAnalyze 修复 DXF 自动建动静区、取消缺边框弹窗并全面提速重构与交互

基于 V147（`9fdf5ba`）完成 DieShiftAnalyze DXF 自动建动静区修复、取消缺边框弹窗与计算/UI 全链路提速（仅改动 `die_shift_studio/` 与 `tests/test_v148.py`，未触碰 `RealDataAnalyse/`）：`die_shift_studio/drawing_input.py` 新增 `inspect_dxf_scale_mismatch()`（含 4 层 `INSERT.virtual_entities()` 展开与 `$EXTMIN`/`$EXTMAX` 回退）、`_header_extents_fallback()`（`> 20 MB` 大文件流式扫描）与 `suggest_dxf_import_defaults()`（支持二进制 DXF 头部回读及零宽闭合线 `polyline_mode=3` 推荐），接入 `options_dialog()`；`die_shift_studio/dxf_input.py` 以与成层一致的严格 ABC 判定（`LAYER.fullmatch` 或 `stems >= 2`）保护普通 `_A/_B/_C` 层名并自动修正无元数据非 ABC DXF 比例；`die_shift_studio/gui.py` 新增 `_missing_border_info()`/`_matches_missing_border()`/`_notify_missing_borders()` 消除缺封装/芯片边框时的全部模态弹窗（保留已设边框报错与 `remote_locked` `fail_transition`），修复 `reconstruction_changed()`（无暂存编辑时自动清除旧 `pending` 并触发首帧，有暂存删除/节点/设置编辑时严格保留）、`reset_partition()`（先 `begin_reconstruction_edit` 保存 `dxf_outlines` 与完整 `engine`，再调用 `reset_session_cache()` 安全退休旧缓存组防后台线程 `sqlite3` 并发崩溃并清 `_scene_cache`）、`start_worker`/`finish_worker`（覆盖 `方案评估` 与 `更新图形节点` 回滚）、`update_connector_segments()` 防 `KeyError`、`display_result()` 首帧补发、`closeEvent()` 取消 `navigation` 及 `_plot_layout()` 固定空轴标签坐标与禁用冗余刻度标签；`die_shift_studio/reconstruction_route.py` 增加 `_PARTITION_MISS` 负缓存、`_side_coords()`（含 `source.covers(land)` 预检与 `__getstate__` 剔除）、`prefix()` 与 `partition()` 单弦半平面快路径及 `choose()` `seen_spans` 去重；`die_shift_studio/reconstruction.py` 在 `build_source()` 外提循环不变量并改为严格等价的分层惰性 `plan.choose()`（非锚定多段线后置 `alignment` 过滤并保 `traced` 顺序）；`die_shift_studio/topology_routing.py` 重写 `spacing()` 为按平面批量 `intersects`/`dwithin`/渐进查询 + 对称 `pair_dist` 缓存 + 尺度自适应包围盒早退与精确 `min_d` 平局；`die_shift_studio/navigation.py` 新增中键平移实时 RGBA 零分配直写 blit（140 ms 停顿定时重绘、`SceneRenderer` 缓存同步失效、画布尺寸校验与 `resize`/`re-entrant press` 保护）；`die_shift_studio/reconstruction_overlay.py` 优化 `_lines()`（`get_type_id` + `get_coordinates`）、本地缓存 `style_for`、新增 8 槽强引用 LRU `_scene_cache`（修复 `move_to_end` 与 `hide()` 后 `edge_lines` 可见性）并在中键平移时暂停 `pulse()`；`die_shift_studio/ticks.py` 为 `DistanceMinorLocator` 增加防御拷贝缓存。

## V147 RealDataAnalyse 根治阶段 5 卡死、`Failed to remove temporary directory` 与进程/文件并发冲突

基于 V146（`12b7363`）完成阶段 5 无 KLayout 卡死根治与全链路进程/临时目录/多任务冲突加固：`die_shift_studio/drc_ws.py` 重写 `_shapely_geom_min_ws()`（向量化 `_geom_segments_fast()`、`start_um=20` 倍增渐进探测至 `min(diag, max(500, max(caps)))`、向量化投影重叠 + 50%/5% 内缩点 `contains_xy` 升序早退、非对称 `w_done`/`s_done` 与 `return_caps=True`、非法 GDSII 孔桥 `buffer(0)` 预修与 `cancel_check`），`measure_layout_packages_ws()` 跳过无 RDL 子 Cell 引用、展开 `apply_repetition()`/`paths`、限块 `chunk_size <= 16`、串行逐封装续命 `heartbeat` 并上报实时 `on_progress`；`RealDataAnalyse/result_geometry.py` 为 `factor_vias` 与 `restore_warp_copper`（加层缓存）补齐 `heartbeat`、`on_progress` 细分进度及 `symmetric_difference` `GEOSException` `.buffer(0)` 重试；`die_shift_studio/worker_health.py` 新增 `SafeTemporaryDirectory`、`safe_rmtree()`（`_clear_readonly_and_retry` 正确抛出以驱动真重试）、`resilient_replace()`、批量先子后父 `terminate_process_trees()`/`terminate_process_tree()`（防自杀与 `expected_parent` PID 复用保护）、刷新 `atexit` LIFO 顺序的 `register_pool`/`register_process`/`cleanup_registered_resources`、加锁 `dll_directory_reset_context()` 与供冻结双程序共用的 `default_queue_lock_path`/`is_lock_held`；`RealDataAnalyse/transport.py` 新增 `_clean_child_env()` 剥离 `_MEIPASS2`/`_PYI_*`/`PYTHONHOME`/`PYTHONPATH`/`QT_*` 与 `PATH` 中 `_MEI*` 并配 `dll_directory_reset_context()`；全链路接入抗占用临时目录、进程树强杀与池注册（含 `oas_stream.Store.close()` 嵌套释放、`measured_workers.BatchWorkers` `init_lock` 同步、`measured_ui.stop(disable=True)` 异步线程释放与 `gui.py:closeEvent` 排空、`RealDataAnalyse/gui.py:closeEvent` 注册资源清理、`sealed_oas.py` 唯一 `.writing.oas` 路径与 `NativeJoin` 守护标记，以及 `batch.begin`/`compose_cblock`/`_BackgroundPolisher`/`_advance_join(self._holding_finalize)` 跨实例锁感知退让）。

## V146 DieShiftAnalyze DXF 导入去重防丢孔、实测输出与界面流畅度优化及代码审计闭环

基于 V145（`6749c1d`）完成 DXF 去重防丢孔、实测输出与 UI 流畅度优化（严格隔离于 `die_shift_studio/` 与 `tests/test_v146.py`，未改动 `RealDataAnalyse/`）：`die_shift_studio/drawing_input.py` 新增 `_canonical_loop`（多最小顶点精确旋转）、`_deduplicate_space`（WCS/OCS 镜像兼容、2D `POLYLINE` 首部线宽排除、`ELLIPSE` 有限性校验、`SPLINE` 权重/节点/周期性指纹、`ARC` 360° 折返区分及全边连通分量 `gcd` / 2-core 去重）与 `deduplicate_dxf(..., polyline_mode in (0,3,4))`，接入 `open_dxf`、`native_backend.DesktopBackend.execute` 与 `native_ops.convert_dxf`；`native_ops.py` 与 `drc_ws.py` 修正 `_edge_pair_dist_dbu`（改用 `Edge.intersects` + 精确段距），`native_ops.width_space` 顺带回报 `min_dbu`/`checked_dbu`，`native_backend.py` 新增 `cached_ws_bounds`/`cached_kdb_region` 并在 `close()` 持锁清理 `_REGIONS`；`drc_ws.measure_nets_min_ws` 跳过空几何并防 `NaN` 死循环、增加包围盒剪枝、复用 DRC 边对下界/Region 并返回真实已证上界；`measured_core.py` 延迟 `omit_failed_regions` 的 `ws_out` 至省略后铜并补齐 `_zero_die_index` `serial_modes` 与邻域安全回退；`reconstruction.py` 在 `measured_only` 透传 `targets` 并保留联动固定过孔；`oas_fixed_copper.py` 优化 `clean_simple`、以 `shapely.prepare` + `relate_pattern('F********')` + 任意精度 `_exact_area2` 替代高开销 `union/equals/intersection`、`add()` 缓存已见 WKB、`try_split` 按 `c.grid` 排序并用 zlib level 1、`shared()` 波次多线程并发切分；`measured_issues.py`/`measured_ui.py` 新增批次 WAL `IssueWriter` 并全路径显式关闭；`session_cache.py` 改用深度有界抽样 `_estimate_size`；`plot_geometry.py` 向量化 `geometry_path`；`render_cache.py` 新增 `invalidate_feedback`/`clear_feedback`/`_scene_drawn` 与透明离屏 `_cached_legend`；`gui.py` 将 `_path_cache` 改为有界 `OrderedDict` LRU 并修复 `reset_plot()`；`reconstruction_overlay.py` 将四类渲染缓存改为有界 `OrderedDict` LRU、`add_handle`/`highlight` 同色短路避开 `editable_piece` 并接入 `clear_feedback`/`invalidate_feedback`。

## V145 RealDataAnalyse 阶段 7 最终保存死锁根治、Windows 原子替换加固与全链路审计修复

基于 V144（`62e19b5`）修复阶段 7 最终保存与合图/整理链路潜在缺陷：`RealDataAnalyse/storage.py` 新增 `atomic_replace(..., replace_fn=None, attempts=12, unlink_source=True)` 处理 Windows 瞬态占用（`PermissionError`/`WinError 5/32/33`）退避重试及 `EXDEV`/`WinError 17` 跨卷原子拷贝替换，并加固 `archive_file()` 统一校验 `st_after` 且返回 `file_stamp(dst)`；`RealDataAnalyse/runner.py` 重构 `publish()` 自动归档变更或新出现的旧目标至 `Cache/History/<run_id>/`（记录 `archive_stamp` 避免跨文件系统重试重复归档、替换前二次 `stat` 防并发写覆盖、仅在账本落盘后清理 `EXDEV` 源 `stage`、允许启动旧目标已删除、容忍 `OtherOutputFiles` 外部占用与 `InterruptedError` 退出），修复 `batch()` 末段 `_poll_pending_seals(block=True, submit_polisher=False)`、`use_intra_parallel` W/S 单段门控、`rpool` `completed_ok` 异常立即 `stop_pool()` 及 `bg_join` 多核切换校验；`RealDataAnalyse/layer_runner.py` 同步自动归档旧目标、`LayerRunner.note(..., level='INFO')`、初始化阶段符号链接/目录快速拒绝及 `publish_panel` 透传 `InterruptedError`；`RealDataAnalyse/sealed_oas.py` 修复 `CBlockJoin.poll()` 退出码 0 队列排空与 `self._error` 保真、`compose_cblock` `cf_wait` + `TimeoutError` 续写 + `completed_ok` 快速回收、`finalize(stop)` 与 `close()` 安全 `unlink`；`RealDataAnalyse/result_geometry.py` 将 `G_*` `touches_layer` 改为 NumPy 平移精确去重并改用随机临时文件 + `atomic_replace` 写出；`RealDataAnalyse/plans.py` 兼容跨版本归档回填，`die_shift_studio/user_errors.py` 扩充文件占用模式。

## V144 RealDataAnalyse 阶段 4/5 深度提速、全链路多核并行与代码审计闭环

基于 V143（`dc071a4`）深度剖析并根除大板（5712 封装）阶段 4/5 耗时卡点：`die_shift_studio/drc_ws.py` 修正 `measure_polygons_min_ws` 上界为严格小于当前最小值 `max(1, int(math.ceil(ceiling_um / dbu - 1e-6)))` 并改用 `.tolist()` 构造 KLayout `Point`，新增 `_measure_ws_chunk` 与 `measure_layout_packages_ws(..., pool=..., workers=..., heartbeat=...)` 支持 SHA-1 封装 RDL 去重与多进程并行；`die_shift_studio/oas_compression.py` 新增 `SharedGeometry.encode_private()` 并改为无锁清空缓存与补全 `nonlocal discarded, dyn`；`die_shift_studio/oas_stream.py` 新增 `write_crc=False`（精确 256 字节 `b'\x02' + uint(252) + b'\0'*252 + b'\x00'` END 记录）、私有层经 `encode_private` 编码及 `ThreadPoolExecutor`（最多 4 线程 FIFO）并发 C zlib 压缩；`die_shift_studio/measured_ui.py` 放宽 Windows 打包版 `BatchWorkers` 上限至 `min(16, max(2, cpu-2))` 并支持 `batch.begin(skip_crc=True)`；`die_shift_studio/worker_health.py` 新增 `tick_heartbeat` 与基于共享整型计数器的跨进程 `PoolWatch` 心跳机制；`RealDataAnalyse/boundary_optimizer.py` 扩展 `_rdp_indices_with_dev`（`span <= 64` 标量快路径）、新增 `_max_seg_dist2_slice`/`_max_seg_dist2_cyclic`/`_fit_circle_scalar`、复用 `orig_indices` 并消除残余 `np.roll`；`RealDataAnalyse/result_geometry.py` 取消预算 `symmetric_difference` 与 sliver 拆分，改用 `(B Δ A) ⊆ (B ∪ A)` `PreparedGeometry` `intersects` 极速无损预筛并集成 `ws_rdl_layers`、`tick_heartbeat` 及段内多核 `ring_pool`；`RealDataAnalyse/runner.py` 取消阶段 4 同步 W/S 阻塞（优先随阶段 5 并行执行，否则走有界单线程执行器并由 `_ws_lock` 同步）、将最终尾段留给大池、为段内/段间整理统一接入 `PoolWatch` 与心跳并抬升各阶段并发上限；`RealDataAnalyse/sealed_oas.py` 抬升 `compose_cblock` 上限至 `min(8, max(1, cpu-1))` 并修正精确 256 字节 END 记录。

## V143 RealDataAnalyse 取消慢速 CRC/SHA-256、512 分段、后台并行封存流水线与全链路提速

基于 V142（`4b765b1`）继续优化输出与封存吞吐。`RealDataAnalyse/storage.py` 新增 `file_stamp`、`file_matches`（兼容历史 64 位 SHA-256）、`archive_file`（同卷 `os.link` 零拷贝硬链接 + 跨卷 8 MB 复制保时间戳）与 `Ledger.mark_sealing` / `store_receipts(..., keep_sealing=...)` / `seal_segment(..., seqs=...)`。`die_shift_studio/measured_ui.py` 新增 `batch.end(async_seal=True)` 后台 `batch.seal` 线程封存与 `self._worker_pool` 跨段热池复用，并在 `info` 返回 `sealing_tasks`/`sealing_owner` 保证并发归属隔离。`RealDataAnalyse/runner.py` 将 `DEFAULT_SHARD_LIMIT` 提升至 `512`，新增 `_finalize_seal`/`_poll_pending_seals` 支持封存与下一段计算重叠及内存自适应背压（1～2 段），全面移除阶段 4/5/6/7 的 `verify_crc_and_sha256` 与全文件 `sha256` 校验，多段中间 `_result.oas` 压缩等级设为 `1`。`result_geometry.py`、`sealed_oas.py` 与 `layer_runner.py` 改写标准 256 字节 `validation_scheme=0` END 记录、取消 `os.fsync` 与 `detect_trapezoids`；`gui.py` 默认压缩等级改为 `6`；`plans.py` 适配 `file_matches`。`die_shift_studio/oas_stream.py` 向量化 `polygon_rings`、预建 `uint`/`sint` 查表、去 `np.roll`、zlib level 1 + 4 MB 缓冲并移除落盘后重复 `verify_crc`/`fsync`；`oas_compression.py` 为 `SharedGeometry` 增加整层批量编码与 16384 条动态 WKB 缓存，并优化 `BatchGeometry.packages()` 位图缓存。

## V142 RealDataAnalyse 零重压缩并行合图、整理提速、卡死自恢复、分层阈值与实时整面 W/S

基于 V141（`8d38bec`）合并 `codex/v142-output-recovery`（`4f796ea`）继续深度优化。`sealed_oas.py` 保留 `NativeJoin` 兼容并新增 `_extract_gdstk_cblocks`、`_pack_segment_cblocks`、`_CBlockStreamAssembler`、`compose_cblock` 与 `CBlockJoin`：通过原地剥离引用/文本后调用 C++ `gdstk.write_oas` 生成位置无关的压缩 CBLOCK，后台以 `O(1)` 内存流式拼接写入 `Joined.writing.oas` 并同步计算 CRC32/SHA-256（遇属性/路径等不支持实体自动回退 `compose()`/`compose_streamed()`）。`result_geometry.py` 升级模块级跨段持久缓存 `_cached_optimize_rel_ring(maxsize=32768)`、`_bbox_overlap_pairs` 包围盒预滤与 `factor_vias` 相对形状缓存；`boundary_optimizer.py` 去除热路径 `np.roll` 与 2D `np.unique`。`die_shift_studio/worker_health.py` 提供 `is_memory_low`/`wait_memory`/`PoolWatch`/`stop_pool`；`runner.py` 在派发、整理与合图全程接入低内存等待，`optimized_segments` 支持多进程卡死/崩溃自动降级重启并单路兜底，`_recycle_backend_if_safe` 支持回收确认无响应的自启后端。`die_shift_studio/user_errors.py` 统一输出四要素错误；`gui.py` `ProgressBar` 接入连续 `stage_value()` 插值及实时 `W/S:xx.xx/yy.yy` 展示。`die_shift_studio/drc_ws.py` 与 `current_drc.py`/`measured_core.py`/`measured_ui.py` 实现全金属面最窄线宽线距（刚性网/对会话级缓存 + 变形网自适应上界裁剪），回执携带 `min_width_um`/`min_spacing_um` 并在 `Ledger` `min_ws` 键持久化。`LayerRunner` 支持「忽略重构」与「忽略DRC」（含 `LocalThresholds` 旧服务兜底）及源图刚性层 W/S 汇总。
## V141 RealDataAnalyse 16× 整理提速、错峰自动排队与 `[1/8]` 全流程阶段编号

`RealDataAnalyse/boundary_optimizer.py` 的 `_rdp_indices` 为 `span <= 24` 引入纯 Python 标量快路径并在 `optimize_chain` 复用 `rdp_keep`；`result_geometry.py` 在 `optimize_rel_ring` 中缓存相对差集 `rel_delta` 及 `sliver_parts` 数组，`simplify()` 改按同层 `(layer, datatype)` 合并所有变更分片并执行单次 C++ `STRtree.query(flat_parts, predicate='intersects')`，同时支持 `write_level`/`write_trapezoids` 以便多段中间文件使用快速压缩档（最终 `Joined.oas` 仍使用用户完整紧凑编码等级）。`sealed_oas.py` 为 `compose()`、`compose_streamed()` 与 `IncrementalOasWriter.finish()` 增加 `on_progress` 实时逐段进度回调。`storage.py` 新增 `default_queue_lock_path(role='compute'|'finalize')` 与非阻塞 `is_lock_held()`，支持 `GlobalRunQueue(role=...)` 错峰排队。`runner.py` 拆出计算期 `global-compute` 与收尾期 `global-finalize` 锁，并按对手锁状态自适应调节整理并发与内存占用；`Runner` 引入 `set_stage(1..8)` 统一 `[1/8]..[8/8]` 阶段编号（`LayerRunner` 为 `[1/6]..[6/6]`），`gui.py` 的 `ProgressBar.package_status` 同步展示阶段编号前缀。

## V140 边界拖动与实测反馈

在 reconstruction_route 中按有序里程查找局部线段。branch_regions 保留手动边界所依附的刚性铜。missing_drag_handles 承认合并路径别名，缺边界则撤回本次拖动。详见 V140_使用说明.md。

## V139 极端补线区普适修复、计算缓存与 DXF/OAS/GDS/工程保存深度提速

`die_shift_studio/connection_curves.py` 新增 `compressed_faces(near, far, moved_cut, extra_cut, tolerance)`，按相对位移可行性（`near.distance(far) <= rel_disp + 8*tol` 与 `moved_cut.distance(extra_cut) <= rel_disp + 8*tol`）及最小有向间距（`gap_min <= 2*tol`）识别单条非共点补线区完全压穿场景，由 `reconstruction._compose_feature` 采纳截面凸包与局部 `join_patches` 放行相邻两刚体接缝重叠（仍由 `_incident_fold`、孔洞数、异网与禁布区门禁严格保护）；`hinge_edges.triangle_patch` 新增 `cut_nodes` 在切口斜边显式插入相邻 `built_cells` 共线裁剪点，同时 `_compose_feature` 在独立格点量化导致图分支分片数增加时回退至未量化联合并集再统一 `set_precision`，彻底消除半 DBU 斜缝断开；`topology_routing.preserves_pins` 容差调整为 `r.tol * 2` 并在 `hinge_moved=True` 时允许交点位于实心铜内部；`settings.reconstruction_key` 升至 `nominal-route-continuity-v139`。性能与导出方面：`session_cache.EphemeralCache.put` 改用 `_estimate_size` 替代 `pickle.dumps` 并保护 `SessionCache.__del__`；`branch_regions.consolidate` 缓存名义几何 `.wkb`；`project_results` 缓存类型表并改用紧凑 JSON + `zlib-3`；`layout_export` 免除 GDS 冗余 WKB 往返、无孔直取 `get_coordinates`、矢量鞋带面积及复用帧内已有 DRC；`oas_stream` 内联变长整数与批量 WKB / 矢量面积；`short_edges`、`dxf_circles`（2×2 闭式圆拟合）、`dxf_straighten`（未变环直通）、`dxf_export`/`dxf_document`/`region_export`（缓冲 `PairWriter` + 单遍 `_verify` 与 SHA-256）全面提速。

## V138 RealDataAnalyse 合入 v1215、斜线两点优化、默认选项、Excel 重读与双启动加速

新增 `RealDataAnalyse/layer_runner.py`（合自 `origin/v1215`，补充 `GlobalRunQueue`、`error_packages`、批量 SQLite 刷新与 `elapsed_seconds` 持久化），同步加入 `tools/package_release.py` 打包白名单；`runner.py` 将 `LayerCompensation` 分发至 `LayerRunner` 并保留 `allow_retained`/`expected_policy` 校验；`gui.py` 合并 `native_output_label` 与 `backend_threshold_widgets` 联动，默认勾选 `optimize_drawing` 与 `encoding`（新建/首次打开生效，断点续算仍沿用冻结配置），在 `Excel文件` 复选框旁新增「重新读取」按钮调用 `projects.reload_folder_files()`。`boundary_optimizer.py` 新增 `_prune_straight_keys`、`_optimize_mixed_straight_curved`、`_assemble_ring_with_origins`、`_collapse_straight_runs` 与 `_duplicate_vertex_mask` 孔桥锁点，实现任意斜线两点化与 O(1) 预筛提速；`result_geometry.py` 兼容有效 GDSII 孔桥多边形（`.buffer(0)` + Hausdorff 门禁）、复用 `pkg_own_boxes`、按 `cell.bounding_box()` 预滤邻域盒并支持 `return_layout=True`。`sealed_oas.py` 为 `_encode_cell_blocks` 引入 `_UINT_TABLE`/`_SINT_TABLE` 查表编码与零重复读盘。`transport.py` 新增 `_resolve_python_command()` 并在冻结/源码模式下均支持 `.exe` 与 `main.py` 两种启动方式。

## V137 小圆点边界线刚性平移优先级、显示完整性修复、重构良率提速与 EXE WinError 5 修复

`die_shift_studio/hinge_edges.py` 新增 `_decompose_cell_perimeter`、`_adapt_pin_start` 与 `build_hinged_cells`，由 `branch_regions.assemble` 调用（缓存键 `branch-assembly-edges-v137`，`settings.reconstruction_key` 升至 `nominal-route-continuity-v137`）：按物理外轮廓边合并同边控件，显式边界线策略（`static` 或指定 DIE）严格覆盖 `motions[cell]` 及相邻共点未配置控件；动边纯刚体变换保持原形状/夹角，仅在两端直线裁剪/延长/补线并检验 CCW 有效性；`_split_rigid_run` 不再裁剪静止半边，折叠限幅仅缩放运动侧。`actual_runs` 改为精确边界快路径 + 17 点双向距离评分 + 扩半径/期望值兜底，修复窄走线跨边与残缺显示。性能方面：`reconstruction_route.py` 引入单弦半平面切分与 NumPy `_section_width`；`reconstruction.py` 新增 `_within_seams` 向量化预筛、`_FULL_UNION_CACHE` 与 `fast_warp_scope(statistics_only)`；`branch_regions.py` 缓存名义面并以 `relate_pattern(..., '2********')` 预筛重叠；`native_ops.py` 增加 `readonly=True` 避免 `.dup()`；`native_backend.py` 减少 WKB 往返；`drc.py`/`current_drc.py` 为刚性静态网建独立常驻缓存并增加快速面积/顶点数预筛；`routing_quality.py` 为 `pad_loss` 增加 `prepare` 与精确差集预筛。`main.py` 保护 `--multiprocessing-fork` 的 `freeze_support()` 遇 `WinError 5` 静默退出；`reconstruction_workers.py` 修复 `_ProcessLanes.close()` 在无挂起任务时正常 `shutdown(wait=True)`，并对 `PermissionError`/`WinError 5` 提供 `_run_background_inprocess` 自动回退。

## V136 过孔同形嵌套 Cell、图纸优化参数与加速、DieShiftAnalyze 管道修复

`RealDataAnalyse/result_geometry.py` 新增 `_canonical_via_shape` 与 `factor_vias`，对所有过孔层（通过 `canonical_roles` 识别 `固定过孔`/`运动过孔`）中完全相同形状（忽略平移、绕向与循环起点）且出现 ≥2 次的任意多边形建立确定性哈希命名子 Cell `G_VIA_<layer>_<dtype>_<hash10>` 并嵌套引用；与「结果图纸压缩」同步启停。`sealed_oas.py` 新增 `_ordered_g_cells` 并在 `definition()`、`compose()`、`_encode_segment_worker()`、`compose_streamed()`、`IncrementalOasWriter` 全面支持嵌套 `G_*` 拓扑排序与跨段去重。`boundary_optimizer.py` 优化 2×2 闭式圆拟合、直接线段距离和偏差短路；`result_geometry.py` 实现平移无关整数格点缓存、精确并集包围盒预筛与 `G_*` 扁平化邻域盒索引。`gui.py` 在「图纸优化」下方新增自动显隐的参数行（`tolerance_um`、`corner_angle_deg`、`enable_arc_uniform`、`enable_curve_uniform`）。`die_shift_studio/reconstruction_workers.py` 在 `run_background()` 收到 `'done'` 后立即 `break` 并捕获 `poll`/`recv` 的 `BrokenPipeError`/`EOFError`/`OSError`。

## V135 共点边线和内置 KLayout

hinge_edges.run_constraints 建立边线顶点映射，triangle_patch 连接开口侧。branch_regions.assemble 在合铜前验证折叠。native_ui.NativeTools 控制本机偏好，native_backend.backend 在扫描安装路径前处理强制模块模式。

## V134 RealDataAnalyse 合入 v1214、总耗时持久化、阶段性写图与「图纸优化」

新增 `RealDataAnalyse/boundary_optimizer.py` 移植 `poly_boundary_optimizer` 纯 NumPy 边界优化核心，由 `result_geometry.py` 在 `optimize_drawing=True` 时调用；默认 `share_fixed_rdl=False`，未开启优化/紧凑编码且非 Warp 时跳过重写。`sealed_oas.py` 新增 `IncrementalOasWriter` 后台进程在多段计算间阶段性写出 `Joined.oas`，`publish()` 成功后自动清理 `Cache/Batches/<run_id>`。`runner.py`/`rigid_backend.py`/`gui.py` 持久化并恢复 `elapsed_seconds`。同步合入 `origin/v1214` 的 `LayerCompensation` IPC 及 `preserve_layers` 支持。

## V133 RealDataAnalyse 多实例自动排队、原生高速合图与全场景续算恢复

`RealDataAnalyse/storage.py` 新增 `GlobalRunQueue` 协作文件锁，在 `Runner.run()`、`RigidRunner.run()` 及同入口 `backend_lock` 处自动排队。`RealDataAnalyse/runner.py` 新增 `_is_memory_error` 识别 `bad allocation` 并持久化 `polish_lanes`，`Transport.recycle()` 支持对空闲自启 `DieWarpStudio` 子进程安全 `terminate()`；`publish_segments()` 在内存预算内优先使用原生 C++ `sealed_oas.compose()`（4096 封装实测 0.31s），遇内存异常自动回退 `compose_streamed()`；`gui.py` 在 `do_run` 自动补齐恢复未完成任务的全部冻结配置项。

## V132 RealDataAnalyse 任务表坐标/筛选与终期 OAS 合图保存提速

`RealDataAnalyse/gui.py` 任务表扩展至 6 列（`封装ID / 坐标 / Cell / 各DIE偏移 / 状态 / 计算结果`），新增互斥 `filter_fail` / `filter_error` 复选框按 SQLite `json_extract` 条件分页过滤。`RealDataAnalyse/sealed_oas.py` 的 `compose_streamed` 新增 `_encode_segment_worker` 有界多进程预编码（遇 `G_*` 冲突自动回退单段重编），`RealDataAnalyse/storage.py` 新增 8 MB `sha256` 与 `copy_and_sha256`，`RealDataAnalyse/runner.py` 以 `(path, size, mtime_ns)` 缓存同次运行已验摘要避免重复读盘。

## V131 RealDataAnalyse 常驻栏 ERROR 封装数显示

`RealDataAnalyse/gui.py` 的 `ProgressBar` 新增 `error_packages`，常驻标签格式更新为 `ERROR {error_packages} · FAIL {failed_packages}`；`runner.py`、`plans.py` 与 `rigid_backend.py` 通过 `error_packages` 字段上报含问题封装数（`max(failed_packages, issue_packages)`），账本 `display_progress` 仍保持 `[completed, failed]` 兼容旧结构，`ERROR` 恢复读取既有 `issue_packages`。

## V130 RealDataAnalyse 整理加速、内存恢复与真实中止原因

`RealDataAnalyse/runner.py` 新增 `_BatchAbort` 与 `_BackgroundPolisher`，在多段计算间重叠执行单进程后台 OAS 整理，批后由 `_polish_worker_count` 动态计算多进程并发（单路退回进程内）。遭遇 `MemoryError` / `BrokenProcessPool` 时持久化 `recovery_limits` 并通过 `Transport.recycle()` (`app.shutdown`) 安全重启 `DieShiftAnalyze` 释放碎片 RSS。`RealDataAnalyse/transport.py` 通过 `stop_reason()` 区分用户停止与批次异常中止，并将 `BatchPoller` 改为 `20ms–80ms` 自适应轮询。`RealDataAnalyse/result_geometry.py` 向量化 `ring()` 锁定早退并对公共 Cell 邻域按封装签名去重。

## V129 切口与量测统计

drc_cuts._open_side 识别共点，reconstruction_route 校验局部折叠，topology_checks 检查非相邻铜，topology_routing 按 DIE 批量变换。分区统计由 quadrants.ingest 汇总，通过 excel.import_summary 同时传递到计划及手工日志。

## V128 量测配准与动区保留

quadrants.reference_frames 处理四象限理论对照。reconstruction_edits.preserve_partition 和 ViewSettings.reconstruction_trace_widths 保存源路径，branch_regions.shared_blocks 为跨归属铜建立共用变换。connection_curves.ordered_faces 重排相交截面。不要在复杂多段线路上跳过候选生成。

## V127 分支整合

Die Shift Analyze 与 RealDataAnalyse 采用 NoLock 启动方式，源码和打包程序均免授权。分层补偿入口为 RealDataAnalyse 的 LayerCompensation 后端。分支缺失的求解器已按接口补写至 `RealDataAnalyse/rigid_engine`，按名义铜归属校验孔口和边距，出图后再次读取 OAS 验证。原分支所述六层 SH22 和物理配置未随分支提交，随包 SH22 为原有重构工程。验证使用临时构造的完整分层图纸。见 [V127 使用说明](V127_使用说明.md)。

## V126 无孔边界拖动、直线补偿与自动保存

`manual_spans` 优先选择同时经过两条真实截面的路径，必要时沿相邻铜延伸。已有路径编辑继续按保存身份读取。`CutDrag` 使用实际两侧的刚体姿态验证直线截面顺序。`branch_regions` 的直线模式保留实际边线拐点，避免把直边细分为曲线。连通补偿按连接样式生成线段并复核电气连接。共点边线在最终铜上恢复，绘制、悬停和点选使用同一坐标。

`ProjectAutosave` 在已命名工程上运行，使用正常工程的原子写入。关键编辑及连续调整延迟保存，达到间隔时检查是否有参数变化。切换工程、拖动、手动保存及实测锁定期间保护原工程。自动保存复用匹配的结果快照，不重新生成快照。

## V125 ABC 恢复与共点截面

`dxf_input` 由轮廓重建名义铜和参考层。明确的圆孔层可按芯片范围与固定 RDL 的相交证据识别。 `region_import` 根据 A/B/C 边界及源铜生成名义分区，`region_abc` 将实际直线截面注册到独立可编辑路径。软件导出的 DXF 含源轮廓校验值和可恢复的截面，几何变化时从实际轮廓恢复。共点边线沿源铜环直到下一截面，重合的反向运行按起点距离选择。

`branch_regions` 缓存截面对应的刚性铜，使用同一对变换后的端点生成边界和相邻铜。包围量保护只使用名义满足约束且连通、禁布区及邻网复核通过的实际孔盘铜。失败姿态保留完整诊断轮廓和错误标记。良率子进程发出四阶段进度并映射到画布十档。

## V124 截面、吸附与共点轮廓

`zone_limits` 索引动区面和真实截面，脱离动区的截面重新找位。修正后的同源动区独立编辑，`branch_regions` 使用实际相接刚性铜生成截面状态及两端连线。多姿态共用名义分支与动区映射。边界对齐的触发及搜索距离存于工程，只影响拖动。

`hinge_edges` 按源铜轮廓和其余切口计算四条完整边线。`ReconstructionOverlay` 缓存命中索引，选中用画布局部更新。名义 DXF 通过完整边线的两个端点在输出轮廓上设置换层位置，保留 ABC 拼合闭合。

## V123 随附工程预演

`ReconstructionOverlay.draw()` 使用模块级 `STATIONARY`。完整绘制后才提交画布状态键。按几何对象与遮罩复用上次绘制的刚性铜裁剪，姿态改变后重新求交。`reconstruction_angles.measure()` 一次计算两个切口两侧的实际铜边切向，保留最近边判定和候选排序权重。

## V122 动区限位与实测局部裁剪

`zone_limits` 按源铜做实际截面和面积检查。共用支路的有效分区可由同归属路径引用；邻区检查不阻止单个动区的外缘共点。拖动与旋转共用邻区索引。实测仅导出所需坐标，裁剪后按受影响铜网复查 DRC，完整格点异网检查保留。

## V121 框选和共点四边随动

`manual_spans` 用框选轴及候选截面与选中铜形的差异选路径；`manual_regions` 使用路线两端实际铜和边界相交保留分支外段。`reconstruction_edits` 按各边界保存和推断过孔限制。`hinge_edges` 获取共点切口的四段名义轮廓，`branch_regions` 以同一位移场生成过渡铜、刚性铜与可点选轮廓，并把显式 DIE 纳入姿态依赖。

`reconstruction_snap.AlignmentGuides` 在拖动中索引手势开始时的可见相邻边界。共线和端点对齐都返回候选名义站位，继续通过 `RoutePlan.edit_pose` 验证。工程保存开关，开关本身不进入姿态缓存身份。

## V120 手动无孔跨度和单侧型变

`manual_spans.add_explicit_paths` 只在有手动框或增区种子时为实际固定 RDL 补足路径。图形几何与种子坐标用于复用名义路径。支路合并按物理过孔定端点，单侧连通的无孔铜块进入动区间随动，默认静止。独立指定的 DIE 纳入离散几何依赖。

`RoutePlan.partition` 区分截面内部相交与外缘共点。拖动和旋转沿可用截面限位。支路组装以共点约束局部形变，并保留姿态变换前后的截面。DXF 仍按名义铜轮廓分类，型变区在共点侧无额外线段。

## V119 实测整理与程序搬迁

RealDataAnalyse 启动有界进程池并保留每段已验证的整理结果。共享固定 RDL 的开关进入工程配置和计划快照。Die Shift Analyze 写入时隔离固定 RDL，旧实测后端由客户端展开对应图层。工程目录以原图校验值重定位，程序目录选择按安装位置保存。见 [V119 使用说明](V119_使用说明.md)。

## V118 中文工程

Windows 原生 GDS/OAS 路径依赖 gdstk 1.0.2 及以上。实测模板沿用应用的 UTF-8 标签约定。外部 DieWarpStudio 使用缓存中的 ASCII 兼容模板，发布单段或多段图纸时恢复原文。见 [V118 使用说明](V118_使用说明.md)。

## V117 DRC 概率与后台核验

极端情况和 DRC 表以实际铜的规则事件为概率键。同一规则和源图形的多个位置共享事件概率。有限良率级别下，事件概率的统计上界低于门限才标浅青。名义行按当前组合范围汇总，连接失败、普通 DRC、低概率 DRC、通过依次由高到低。

良率子进程中串行的拓扑核验直接使用现有资源配额。系统内存查询暂时失败时采用保守资源配置，进程池遇到 Windows 资源错误会减少并行数并重试未完成姿态。KLayout 桌面后端也读取 Windows 用户和系统环境设置，批处理连接中断时重启一次。

## V116 环路补偿的固定端约束

V117 实测段保留原始校验值及独立的整理校验值。具备合法的原始后端回执即可开始下一段。整理和合并可暂停并复用已封存文件。

`loop_recovery.recover` 从名义 B 区和真实固定端孔构造静止约束，移动端孔维持刚体运动。共用位移场缓存名义测距，只在窄区出现挤压时向运动侧扩大过渡。画布的截面、动区间和端点按同一映射，`topology_routing` 继续核验实际铜并保护固定区。

## V115 环路重构与后台良率

`loop_recovery.recover` 使用真实端孔包围区域约束位移场，同步恢复实际铜和编辑截面。整姿态电气检查仍在 `topology_routing`。界面以 `run_background` 启动私有良率进程，经管道接收离散结果、最终统计和阶段日志。工程切换及结束通过取消事件终止请求，迟到结果按当前工程与设置键拒绝。

## V114 分支环路动区编辑与缩小偏移良率一致性

- `reconstruction_route.split_blades` 与 `RoutePlan._loop_partition` 对含内部孔洞的多边形提供多割线同步分割，`branch_regions.transition_domains` 同步切分环路支路并保留单侧已切动区，使环路分支支持对齐框/自由框框选与依次右键「增加动区」。
- `reconstruction.Reconstructor` 的 `classify()` 跳过一切已有手动编辑的图形（不触发自动忽略或 `safe_vias` 丢孔），`ignored_motion.complex_mode()` 要求完整输入盒邻网线距余量 `margin >= -tol` 方可自动忽略，确保缩小偏移范围时不出现反常良率下跌。

## V111 双端运动铜形

V113 实测输出支持边界精简、边缘优化与紧凑编码。四象限案例位于 `Jobs/SH22_四象限验证`，机台文件放入项目的 `RealDataAnalyse/Excel`。

## V112 四象限测量与异步回执

四象限入口集中在 `RealDataAnalyse/quadrants.py`，TXT/CSV 对照将整板审计持久化进任务库。几何端继续按名义封装左下角及工程实测旋转中心解释提交。DieShiftAnalyze 批次回执宣告 `task_get_many` 后启用聚合收取。

`moving_pair.frames` 按当前动区目录复用同一原图形的名义中段铜。`repose` 在每次世界坐标变换内复用共享铜形并修复无效面。`Reconstructor._raw_frame` 为完整画布帧另行合并运动分区。统计使用最终铜及逐动区诊断。比较性能时同时核对姿态、失效事件及 DRC 结果。

`branch_regions._nominal_graph` 用接缝约束局部位移，但只有实际端孔才产生端点菜单；跨所有者的中间铜沿用接缝约束。局部增区的工程记录须保留基础路线、起止站位及 local 标志。

- `PairFrame` 为单动区双端运动路线保留对侧真实端孔所属 DIE。端点覆盖与鼠标命中均使用当前铜；同处的锁定中段不抢端点命中。

## V110 良率故障恢复与界面

- `compose_feature` 的诊断回退先通过 `union_region_masks` 修复自相交的动、静分区。独立的最终成铜检查仍负责连接、拓扑、禁布和异网接触；良率按该姿态的真实检查登记。`PoseCheck.evaluate` 在仍无法完成布尔运算时写入每颗 DIE 的姿态和计算调用栈。
- `FixedRules.quality` 一次请求取实际线宽、线距见证。异网避让候选必须通过一侧的拓扑和端孔检查后才裁剪另一侧。位姿、候选优先级和 DRC 判定口径沿用原规则。
- `show_extreme_page` 按组合目录、页码、容量及行编号复用单元格。零位、工况颜色和选择状态随着当前核验结果更新。

## V108 SH22 补线分区

`topology_routing._adopt` 把已选实际铜分回各动区和两侧铜区。SH22 固定 RDL 2/0 的第 22 个图形在特定姿态下，旋转后的固定区存在自相交。先修复参与布尔运算的面掩模，保留实际铜和随后对该铜执行的连通、短接及尺寸检查。专项用例 `tests/test_sh22_yield_repair.py` 记录实际姿态并比对补线选中的 WKB 与交给 DRC 的最终 WKB。

## V109 实测图纸与跨进程续算

- `FixedCopper` 从逐封装最终格点铜提取源图形共同部分。在实际铜轮廓相交产生分数格点时，可以沿共享整数边界闭合候选。用 SQLite 预先存储每包经并集等价检查的余铜。候选边界需要节省编码空间，失败直接沿用原完整铜。
- `Runner` 安全停止先停派发并等待在途回执，再用原批次的 `batch.end` 封存 OAS。校验 CRC 和 SHA-256 后，同一事务登记几何文件与封装状态。恢复阶段只派发未封存封装。合并多个封存文件时合并顶层，保留命名层、每包坐标、共享 Cell 及模板，校验后原子发布。

## V107 主程序响应与结果一致性

- 实测 B 区拓扑异常只影响对应来源的可选复用，`oas_fixed_copper` 回退完整实际铜。DieShiftAnalyze 用冻结工程的实测旋转中心，分别对齐封装和 DIE 公共 Cell。DieWarpStudio V11 的修改类 IPC 命令禁止盲目重复发送，在批次前用 `session.prepare`异步预热；回执进度来自已持久化封装。
- `resources` 按拖动来源保持交互状态，工作线程最多每 16 ms 让出 1 ms。只要取消令牌置位，检查立即退出。实时预演仍处于交互优先范围。
- `gui._plot_layout` 和 `DRCOverlay` 复用同姿态、同扩展视域的图层与诊断路径。数值没有发布前保留已显示的姿态与信息表，插值帧有独立标识。
- `FixedRules.cut_violations` 给实测姿态全核验和离散重构目录提供同一切口见证。全组合的分解路径按本地图形姿态检查，联合路径检查修补后在画布上可见的切口。原始违规只作对照，修复后不再令姿态失败。
- DRC 位置按规则事件、来源和实际标记去重。物理短接、连接失败及禁布区保持强制状态。逐姿态忽略的旧指纹需要按实际图纸及新规则重新确认，旧工程中的记录字段继续可读。
- KLayout DBU 编码按估算字节限制，已合并 Region 按顶点限制。邻近 DRC 不重复编码；逐姿态规则仍使用同一整数格点。

## V106 实测输出多封装卡死问题排查与修复

- `RealDataAnalyse/runner.py` 将在途提交窗口上限定为 `max_window = 16`（不超过 `local_ipc.Server` `BoundedSemaphore(32)` 的一半），`RealDataAnalyse/transport.py:wait_task` 起始轮询间隔由 `15ms` 调整为 `50ms`（`50ms→250ms`），避免高并发轮询打满 Windows `AF_PIPE` 管道与连接槽位导致 `batch.submit`/`complete`/`compute.cancel` 饿死。
- `die_shift_studio/measured_ui.py` 新增 `self._jobs_lock` 保护 `self.jobs`，只读 `ping` 与 `task.get` 直接在 IPC 线程返回快照而不再派发至 Qt 主线程事件循环，避免主线程拥塞。
- `die_shift_studio/measured_workers.py:_initialize` 设置 `OMP_NUM_THREADS`/`OPENBLAS_NUM_THREADS`/`MKL_NUM_THREADS`/`NUMEXPR_NUM_THREADS=1`，防止多进程并行计算时 BLAS 线程过载争抢。

## V105 DieWarpStudio 纯工程文件夹支持与高并发批量提交优化

- `RealDataAnalyse/projects.py` 新增 `is_diewarp_project` / `is_dieshift_project` / `resolve_project_source`，`load_folder(folder, backend=...)` 在 `DieWarpStudio` 后端下只需 `.dwarp.json`（或 `die_warp_studio.*` schema），优先匹配当前后端工程文件并兼容未复制进目录的 `gds_path`；`gui.py` 与 `plans.py` 同步接入。
- `RealDataAnalyse/runner.py` 在 `DieWarpStudio` 高并发批处理下保持深在途窗口（不受非零 `timeout` 截断为单路）并按批/250ms 合并 SQLite `store_receipts` 刷盘，`transport.py:wait_task` 起始轮询间隔降至 15ms，减少协调线程 fsync 与空等开销。

## V104 RealDataAnalyse ↔ DieWarpStudio 全功能对齐与资源调度优化

- `RealDataAnalyse/transport.py:wait_task` 改为自适应轮询（20ms→250ms），大幅降低单姿态 IPC 往返等待；`RealDataAnalyse/runner.py` 扩大在途提交窗口至 `min(lanes*4, queue_limit)` 并对支持 `output_policy='omit_failed_regions'` 的 DieWarpStudio 恢复严格的 `ERROR`/`ERROR2`/`FAIL` 核对。
- 配套 `DieWarpStudio/die_warp_studio/measured_server.py` 接入 `OasStore` 完整参数（`create_cells`、`compress_output`、`template`、`ERROR`/`ERROR2`/`FAIL` 图层）、引入按 `output.configure` CPU/内存预算动态调度的可复用多进程预分解 LU 池（子进程内 `OMP/OPENBLAS/MKL_NUM_THREADS=1` 避免线程争抢）以及锁外 `store.prepare`。

## V103 RealDataAnalyse ↔ DieWarpStudio 联动联调完善

- `RealDataAnalyse/gui.py` 在切换后端及「选择程序目录」后无条件刷新 `self.endpoint` 至目标后端默认 IPC 入口，`select_folder()` 按 `backend_jobs_dir()` 自动定位当前后端的 `Jobs` 目录。
- `RealDataAnalyse/instances.py` 在 `prepare()` 检测到空闲服务端（`project == ''`）时主动发送 `project.open` 并等待就绪，消除无限轮询；`connect()` 可复用空闲 `DieWarpStudio` 服务端；`RealDataAnalyse/runner.py` 兼容 `DieWarpStudio` Protocol 1 回执字段（`workers`、`source_path`、派生 `session_identity` 与可选 ERROR 层计数），实测 `Runner.run()` 端到端出图通过。

## V102 RealDataAnalyse 计算后端选择与手动目录配置

- `RealDataAnalyse/transport.py` 新增 `BACKENDS = ('DieShiftAnalyze', 'DieWarpStudio')`、`resolve_app(backend, app_dir)` 与 `default_endpoint(backend)`，按规范自动查找同目录或兄弟目录程序，支持手动目录覆盖及隔离 `PYTHONPATH`；`instances.py`、`runner.py`、`plans.py`、`projects.py` 贯通后端参数与 `.dwarp.json` / `.dshift.json` 工程发现。
- `RealDataAnalyse/gui.py` 在「连接与工程」新增「计算后端」下拉菜单、自动/手动路径状态显示与「选择程序目录」按钮，后端与各后端自定义目录保存至 `QSettings`，切换后端时自动切换默认 IPC 入口路径。

## V101 修复旧工程/跨拐角开关报错与阶段 4/4 暖进程复用

- `RoutePlan.choose` 回退 `tight=True` 时记录 `self.tight_auto=True`，`RoutePlan.partition` 在 `tight is None` 时遵循 `cut_mode=='manual' or tight_auto`；`reconstruction.build_source` 过滤 `part is None` 并在全部候选无效时安全回退，`reconstruction_events.build_uncached` 防御性读取 `f['replacements'].get(ref[0])`。
- `reconstruction_sampling.measure` 放宽阶段 3→4 进程池复用条件（`pipeline.pool.workers >= max(2, workers // 2)`），`_pipeline_task` 直接复用已有 `solver` 包装 `PoseCheck` 不再销毁重建 `ContactModel`；阶段 4/4 启动即汇报并行路数与总姿态数，逐姿态实时刷新进度并缩短空闲心跳至 1.5s。

## V100 工程切换稳定、动静区干净压缩与跨拐角控制

- `gui._cancel_project_workers` 在切换工程、重置和重新导入时统一取消全部后台线程；`cleanup_retired_sessions` 检查 `any(w.isRunning() for w in self.findChildren(Worker))` 并在有在途线程时延迟重试，避免线程未退出时释放 KLayout 原生后端或停放缓存组。`reconstruction_workers._ProcessLanes.close` 在无 pending 任务或强停后也确保有界退出，防止多次拖动后重算卡死。
- `oas_fixed_copper` 移除三角剖分与 `buffer(-1)` 细条回退，新增 `clean_simple` 简单环/无重复顶点校验；`measured_core._fast_snapshot` 为重构固定 RDL 提供静区 `B` 轮廓，压缩优先沿 A/B 边界干净切割，不可安全分割时完整保留原铜。
- `ViewSettings.reconstruction_cross_corner`（默认 `True`）接入设置面板「跨拐角拖动」、`reconstruction_key`、`RoutePlan.node_stations`、`RoutePlan.choose` 与 `CutDrag._move_boundaries`；自动规划大幅提高无拐角直边区间的排序权重。
- `current_drc.frame`、`drc.separation_region` 与 `topology_routing.resolve` 跳过单图形 `union_all` 并前置 `covers`/`intersects` 谓词，进一步减少良率单姿态耗时。

## V99 性能优化、交互流畅与逐芯片旋转 Cell 压缩

- `native_ops` 新增 `width_space` 合并检查并扩大 `_REGIONS` 上限至 1024；`native_backend` 扩大 `encoded`/`compute`/`subtract_areas`/`any_violation` 缓存；`drc.GlobalDRC.cached` 同几何线宽线距单次调用；`current_drc.frame` 增加包围盒快速预筛。
- `reconstruction._plans_for_all_poses` 优先执行 `candidate_mass` 剪枝；`reconstruction_route._warp_geometry` 跳过不相交区域冗余求交；`topology_routing.resolve` / `topology_checks.inspect_many` 缓存原铜 WKB、跳过不可变图形保护区与 `statistics_only` 展示裁剪。
- `resources.set_ui_interaction` / `ui_priority_scope` 让后台工作线程在拖动边界或平移画布时主动让出 GIL；`ReconstructionYieldDisplay` 以 `LowPriority` 启动并在拖动中暂缓界面回填；`CutDrag` 改为 16 ms 响应且仅在合法截面后提交 `projection`/`cursor`。
- `measured_core.Session.die_cell_specs` 按每颗芯片创建以 DieShiftAnalyze 配置旋转中心（对齐 DBU 格点）为原点的 `G_DIE_1..N` Cell（含芯片边框与运动过孔），`oas_compression.BatchGeometry` 与 `oas_stream.Store` 在平铺与自动建 Cell 两种模式下均通过旋转摆放复用。
- `measured_ui` 在冻结单文件 EXE 模式下限制 `process_cap` 并提高派生门槛，避免数十个单文件 EXE 同时解压 `_MEI` 阻塞；压缩批次中段改用 `flush(checkpoint=False)` 避免持锁重放导致进度长时间停滞后突增约百个结果，`local_ipc.Server` 槽位增至 32。

## V98 重构流水线与进程复用

- `oas_fixed_copper` 按固定 RDL 的源索引对各封装的最终格点铜求交集，`oas_stream` 将可无损分割的公共铜和不变记录放入同一个 `G_COMMON`。各封装只引用一次；无法精确分割时沿用原实体。实测记录、ERROR 和 FAIL 与压缩方式无关。
- `reconstruction_pipeline` 统一调度四个阶段。离散证据先交给界面绘色；连续概率完成后合并。进度在每阶段内单调增加，短阶段也发出首条运行信息。
- `branch_regions` 的名义材料图和位移权重与姿态独立，按源图、控制截面和分区缓存。变化后重新建立；每个实际姿态仍运行几何与规则核验。
- 本地组合几何以图形和本地姿态分片，GEOS 操作使用线程。大型联合核验按解码几何大小估算进程内存。连续良率沿用相同规模的工作进程，切换时重建每进程检验器并清空旧阶段的可变核验状态。不同规模时重新按良率需求分配，避免把良率限制为上阶段的并行度。
- 样本和随机种子保持原样。计算先投递预估位移较大的姿态，原始索引保持不变。只在名义阶段和终局发布间复用相容状态，后台取消仍通过既有令牌传播。
- `BatchGeometry` 对按封装局部坐标编码的完整记录取全批交集，计入重复实体。压缩层级仅使用 `G_COMMON`。按阶段批量落盘并恢复旧结果时仍保留 CRC、摘要和原子提交。同一原生格点下批量计算孔盘缺损，复用同一姿态已检验的当前铜损失。

# V96 实测 OAS 公共图形

## V97 圆形 DXF 与源图编辑恢复

- `dxf_circles` 在局部坐标拟合闭合轮廓，拒绝采样间隔异常、圆缺口或会导致 HATCH 边界接触的圆拟合。普通导出与附加层共用 `dxf_export.PolygonEntity`，由同一个实体描述写出与核对。ABC 块的坐标和闭合要求不变。
- `project_reconcile` 保存已引用的未过滤源图索引与轮廓指纹。源图变更后，只有目标图形及路径引用的过孔全部匹配才恢复对应的编辑。V93 合作版的节点指纹可验证多边形；V97 的 PATH 指纹额外绑定物理外廓。坐标框选保留并重算，旧统计和逐姿态忽略记录清空。

服务端 `batch.begin.compress_output` 是可选布尔值。省略时保留旧调用的输出方式。GUI 新任务默认发送 true，项目配置和计划保存显式布尔值，恢复及发布分别核对冻结配置与 begin/end 回执。

`oas_compression` 将冻结图层中的固定图形与文字按实际输出内容组成公共 Cell。名义 WKB 精确相等的其他图形按层复用。重构的固定 RDL 可用名义 B 区作为分割候选，只有实际格点铜包含候选、剩余边界仍为整数格点且分割几何等价时才应用。未通过的图形直接按实际结果编码，包括失败后裁除的图形。压缩平铺将 TopCell 的 CBLOCK 放在独立磁盘暂存中，检查点与最终发布先写公共 Cell，再追加顶层。保留同一套取消、CRC、SQLite 回执和原子替换。

# V95 良率分层与过孔限位

- `GaussianStrata` 在去相关的标准正态坐标内用最大绝对值划分嵌套盒，按首个越出内盒的轴对每层去重。层概率质量通过稳定的正态尾概率计算；超出实际输入界的样本以零权重事件计，不运行几何。
- `reconstruction_sampling.measure` 根据目标良率级别放置分层边界并按观察事件追加样本。每层的二项置信界按物理质量相加，跨阶段作多重修正。未抽取的小尾层全额计入上界，跳过的总质量最多为门限的 0.5%。有限几何核验无法覆盖任意微小区域，区分未命中、低于门限和门限待确认。旧统计缓存失效。
- 良率工作进程跨补样阶段复用；按几何工作集估算进程内存。后台统计延迟构造失败替代铜，只在失效时调用原求解。端点覆盖规则仍执行。私有进程重用单姿态刚体变换，铜邻居候选通过空间索引查询，已编辑来源仍按当前形状复核。
- `RoutePlan.cut_limits` 缺省投影相接端孔中心。解锁只改变指定一侧的站点范围。延伸线取同一源铜连通截段，手动拖动、旋转、工程保存和撤销共享原路径身份。验收覆盖两端带符号位置、直线及二阶型变。
# V94 重构概率与性能

- `reconstruction_sampling.PoseCheck` 在同一姿态上做完整重构、整层 DRC 和电连接检查。规则见证按实际几何分配到发生局部失效的源图形，动区状态仍通过 A 区见证识别。全包和图形概率分别统计事件并集。
- `reconstruction_tail.GaussianSupport` 将独立标准正态变量映射到各 DIE 的有界相关姿态，支持锁轴和完全相关。尾部提议由离散见证生成，按联合密度和实际提议密度计算对数权重。自动忽略的置信上界只用独立主样本。
- `reconstruction_workers` 将连续姿态分给独立的原生进程，受既有调度、内存和取消约束。前台完成的名义路线以独立快照交接，避免概率计算重新规划。默认垂直直线仅执行单一候选，组装后仍完整核验。

# V93 选集、重构结果显示和工艺配色

- `shape_menu.show_shape_menu` 先沿用已有选集；只有空选集才在右键位置点选。已有局部选集时保留其模式菜单。批量操作的目标始终来自选集。
- `ReconstructionYieldDisplay` 先发布带重构配置键的离散核验，再把实际正态采样的概率合并到同一目录。零位画布与标签共用配置匹配。设置更改后的后到结果仍按任务键和取消状态丢弃。
- 重构总体、动区标签及 DRC 提示统一显示单个概率估计。自动忽略和低亮继续使用内部概率上界。
- 两分析开关的切换同时取消退出模式的后台显示与绘制。旧工程的双开状态优先恢复重构。逐网络颜色由 `NetworkEditor.display` 设置，各项计算及工艺存储仍服从现有网络规则。

# V92 图层导出、网名和重构统计

- `core.read_gds` 扁平读取铜和文字，`Connections.network_catalogue` 从指定层的文字落点为名义连通组命名。若多个平面正好重叠，优先数字层号相同的铜。歧义组用自动名称并记录警告。名称与几何网络指纹分离，用户重命名优先。
- `layer_exports` 是 schema 5 可选的布尔映射。`dxf_export.snapshot` 预先限制图纸层，动静区导出只拆勾选的固定 RDL。实测 `Session` 冻结选层和补偿，批量平铺及 Cell 模式共享该集合。ERROR、ERROR2、FAIL 和独立模板仍服从既有实测协议。
- `reconstruction_allow_via_crossing` 纳入路线和结果缓存。关闭时切口不得进入相接端孔的内部，开启时按路径定义直线分区，最终铜仍独立核验。节点吸附排除孔盘顶点，整孔盘圆点仍受专用开关控制。
- `reconstruction_sampling` 对有界联合正态抽取整包实际姿态。每个姿态通过重构完成后的铜和规则检查归并成一次试验。列出二项置信区间，零次命中仍显示概率上界。极端目录按所选范围核验，画布不再将离散极端代表单元概率当成位置失效概率。
- 图形规则走 `network_rules.for_net`。两网发生尺寸冲突时取双方较严格的线距。实测端复用 `GlobalDRC.frame` 并传入实际切口。DXF 解析可尝试临时修复拷贝，坐标溢出时逐级调整网格；若铜碎片无法形成单个有效面，保留有效源轮廓和索引。多段切口按物理线段分别检查。

# V91 命令行调试授权

- `die_shift_studio/__main__.py` 使用 `license_debug.enabled()`；调试环境变量为真时跳过 `installed_authorization()`，并向 stderr 打印调试提示；否则保持原授权检查。
- 这是 V90 发布后发现的唯一遗漏入口；GUI `main.py`、`gui.launch` 与启动脚本的调试逻辑已在 V88/V90 中。回归见 `tests/test_v91.py` 与 `tests/test_v88.py`。

# V90 重构预演、DXF 输出与 DRC 切口设置

- 来源：完整 `v120111/v1201v3` 源码；只合并重构预演、DXF 输出和 DRC 新功能，删除图形右键「特定线宽线距」及其 `drc_specific_rules`/`drc_specific_dialog` 实现。
- 重构预演：`reconstruction_drc_trim` 默认 True；关闭时 `FixedRules.adjust=False`，线宽/线距/内角不参与补线取舍，`topology_routing.clearances()` 只保留 0 间距，DRC 仍完整报告。
- DXF：`DxfSettings.straighten_vertices=True`、`straighten_tolerance_deg=1.`；`dxf_straighten.py` 合并近共线折点；普通输出与动静区输出均调用，结果返回 `straightened`。
- DRC：新增 `cut` 类别、`drc_cut_edge_um=20`、`drc_cut_bridge_um=40`、`drc_cuts.py`；`current_drc.frame(...,pieces=...)` 汇总切口条目。V92 起检查其中的有效线段。
- 缓存身份：`ViewSettings.drc_key()` 包含切口阈值；`reconstruction_key()` 升为 v77 并包含 `reconstruction_drc_trim`。
- 回归：`tests/test_v90.py`；`tests/test_v73.py` 的精确几何断言显式关闭折线修复。V88/V89 启动与 CRLF 行为不变。

# V89 启动脚本换行修复

- V88 合并时 `DieShiftAnalyze_RUN.bat` 被写为 LF-only，`cmd.exe` 在括号块/标签处退出。V89 恢复全部 `.bat` 的 CRLF 字节并用 `*.bat -text` 禁止换行转换；`git archive`/Release ZIP 已核对为 CRLF。调试输出改为 ASCII，避免旧代码页控制台异常。回归见 `tests/test_v88.py` 与 `tests/test_v86_startup.py`。

# V88 调试启动、OpenSSL 兼容与 v1203 分支整合

- `die_shift_studio/license_debug.py`：`DSA_DEBUG`/`DIESHIFT_SKIP_LICENSE` 为真时返回调试 `Authorization`（`machine_id='*'`, `payload.debug=True`）；打包环境还需 `DIESHIFT_ALLOW_FROZEN_DEBUG=1`。
- `die_shift_studio/openssl_compat.py`：`disable_legacy_provider()` 只清理无效 `OPENSSL_CONF` 并验证默认 SSL 上下文，永不抛出。
- `dependencies.verify(require_klayout=False)`：KLayout 延迟检查；`main.py` 采用 v1203 的调试授权顺序，同时保留 V86 的 `console_mode` 启动错误输出。
- `DieShiftAnalyze_RUN.bat`：`DSA_DEBUG` 控制台模式、许可跳过提示、失败时打印 `startup-error.log` 并等待按键。
- `Die_Shift_Analyze.spec`：v1203 的 `klayout_setup/klayout_ui` 隐藏导入在本主线不存在，改用实际存在的 `native_ui/network_ui`。
- 图形右键的「设置特定线宽线距」旧入口不再提供；V87 的逐网络「修改设计规则」保留。回归见 `tests/test_v88.py`。

# V87 逐网络工艺与 DXF 导入
# V87 逐网络规则、图纸打开与 KLayout 运行时设置

`Connections.network_catalogue` 合并同平面交叠和实际上下层连接。成员的层和归一化名义铜指纹定义身份。工程保存名称及逐项覆盖，方案评估快照保存连通成员与自动名。拓扑变化不把旧覆盖误赋给不同的网络。异网线距取双方较大值；接口窗口另加本网络本侧包围量。宽度分析以通道实际线宽与相邻线距优先，避让空间按局部涉及网络的较严条件显示。

普通 DXF `drawing_input` 调用桌面或 Python KLayout 中统一的 `native_ops.convert_dxf`，通过 OAS 持久化同一几何。动静区轮廓输入继续独立。核心依赖预检不要求原生后端，`native_ui` 异步探测并管理实际可用能力。切换后端后，数值缓存身份考虑后端。节点吸附在配置距离内完全命中，越界释放。吸附强度只处理候选竞争，不扩大距离。

# V86 协作分支整合与源码启动诊断

- 基线为 `main` 的 `d68aa1d`。通过合并提交保留 `v1126_klayoutpath`（`e61e3e3`）、`v1201_bridgeDRC`（`bb4768f`）和 `v1201_specialDRC&DXFoptim`（`b0779fc`）。12 月两条分支的文件树相同。改动集中在启动和打包入口。
- `DieShiftAnalyze_RUN.bat` 在正常 EXE 查找和 Python 选择后识别 `DSA_DEBUG=1`。`main.py` 在源码诊断时保留控制台并输出异常，仍写入 `startup-error.log`。KLayout 沿用 `native_backend.executable_candidates()` 与启动预检。整合时移除了上传版本对缺失模块的引用与不支持的预检参数，正式客户端沿用签名授权。
- RealDataAnalyse 共用 V86 版本号。schema5、项目参数及文件格式沿用 V85，旧版结果侧车按现有版本校验重算。

# V85 示例精简、过孔相切限位、XJ88 静止与失败姿态刚体铜

- `RealDataAnalyse/projects.py` 新增 `CASE_INPUTS` 与 `EXAMPLE_CASES=('SH22',)`；`install_case(destination,cases=EXAMPLE_CASES)` 只复制示例，测试按需指定 `GD55_1119`。`BUILD.bat` 无需改动。
- `reconstruction_route.py` 新增 `RoutePlan.via_limits()` 与 `_moving_cover()`：手动 `snap`/`moving_line_partition`/`partition(...,tight=True)` 以实际过孔为硬限位（运动侧 `via_end`、固定侧 `via_start`），可进入孔盘环形区域；`choose()` 显式 `tight=False` 保持自动动区从孔盘外缘开始，连续概率证书与历史行为不变。`PlaneRoute.partition` 同步接受 `tight`。
- XJ88（`Jobs/XJ88_GDM32311`）作为验证案例随源码包提供；`tests/test_v85.py` 逐 27 个极端断言 `5/0 #3`、`#13` 替换铜与源铜一致且 `ignored_following=False`。
- 失败显示：`reconstruction._posed_failure_geometry` 与 `branch_regions` 的 GEOS 异常路径保留 B（固定名义）与 C（随动姿态）铜，`reconstruction_diagnostic.display` 对失败图形以 B∪C 重建替换铜、仅绘制动区虚线；`tests/test_v85.py` 覆盖合成诊断与 GD55_1119 真实失败姿态。

# V84 双侧多过孔聚类、框选隔离、后台良率、无条件概率与单芯片8极端

- `reconstruction.py`：在 `paired` / `paired_clusters` 中推广双侧聚类过孔配对（0 固定过孔、双 DIE 各自成簇时以最近 `(va, vb)` 为主路径并保留全簇 `cluster_moving`/`cluster_fixed`）；单层间距复核共用单个 `STRtree(copper)`；使用模块级 `_PRIORITY_GRID_CACHE` 并复用 `reference.rules._nominal_rows`；将 `MultiPairFrame.nominal_core` 扣除 `serial_between_block` 后按连通部件逐段生成 `between_blocks`。
- `moving_pair.py` & `reconstruction_overlay.py`：`MultiPairFrame` 对 `core` 使用 `mitre` 开运算清除亚 DBU 边缘毛刺；`CutDrag` 使用 4px 拖动门限并在短按点击时调用 `find_subregion`，修复 `GD55_1119 (-999,-822)` 手动框选后新间隔不可点选。
- `reconstruction_zones.py`：`had_only_boxes` 改为 `(ref in ignored_set and ref in r.box_refs and ref not in box_excluded)`，防止已忽略多分支图形在未框支路生成自动动区。
- `risk_scope.py`、`reconstruction_probability.py`、`evaluation_scope.py`、`width_risk_probability.py`：单芯片时 `indices_for` 返回全部 `2^k`（三轴时 8 个）极端角点；`attach` 与 `focused_width` / `enrich` 的单图形/单线失效概率统一改用无条件正态细胞概率 `extreme_weights`，与展示组合数无关。
- `reconstruction_status.py`、`reconstruction_yield.py`、`gui.py`：在 `measure_reconstruction_yield` 内置 `cancel_check()`，保持 `defer_reconstruction` / 取消期间的「计算中…」标签，独立于重构预演主路径执行。
- `RealDataAnalyse/projects.py`、`tools/package_release.py`、`Jobs/XD46_SC9211`、`Jobs/XD46_SC58512`：随 Release 附带两个 XD46 公开测试案例。回归见 `tests/test_v84.py`。
- 测试迁移：`tests/test_v57.py` 的首项断言按 V83 起的合同更新——连接固定过孔的固定 RDL 现在重建为有效过渡区而不整块随动，因此断言改为「忽略块必须无原位红影；重建块必须有效、A 非空且 C 有面积」，其余 GD55_1119 断言不变。`tests/test_v56.py` 的两处 `5/0 #4` 失败为 V81 起的既有失败，与本轮无关。

# V83 端点随动控制、源码免鉴权、限时授权、按 DIE 动区间菜单与多分支重构

- 授权与启动：`main.py`、`RealDataAnalyse/main.py` 与 `gui.launch` 仅在 `getattr(sys, 'frozen', False)` 时执行授权校验，源码模式直接启动；打包后 windowed EXE 补齐空 `stdout/stderr` 守卫且无需同级 `.bat`。`license_core.verify` 与 `LicenseManager/manager.py` 新增可选 `duration_months`/`issued_at`/`expires_at` 签名字段，`duration_months=0` 保持原永久载荷结构。
- 固定过孔防误判与端点子区域：`ignored_motion.fixed_enclosures_safe` / `complex_mode` 改用目标 RDL 的 `rdl_net` 检索 `r.stays`，`reconstruction.py` 在 `die_internal` 排除连接固定过孔的图形。`branch_regions.assemble` 与 `reconstruction.py` 输出 `endpoint_blocks`，新增 `ViewSettings.reconstruction_endpoint_overrides` 与 `between_motion.endpoint_modes`、`MainWindow.change_endpoint_motion`、`GeometrySelection.find_endpoint_block` / 同位点击循环、`shape_menu.py` 端点菜单，并贯通 `region_export` ABC 分类与 `ReconstructionOverlay.endpoint_views`。
- 按 DIE 动区间与滚轮菜单：`between_motion` 支持 `die:<owner>`、`equivalent_pose` 与 `mode_label`，贯穿 `MultiPairFrame`、`serial_poses`、`graph_poses`、`branch_regions`、`region_export`（归入 `_A`）与 `ReconstructionOverlay`；`shape_menu.py` 调整动区间菜单层级并新增 `_configure_scrollable_menu` + `_MenuWheelFilter`（使用 `menu-scrollable: 1` 与滚轮步进）。
- 多分支区创建：`reconstruction.py` 将 `self.box_refs` 计入 `edited`；`reconstruction_edits.change_zone('add')` 检索 `solver._base_plans` 未使用分支并在区间外新增 `'local'` 独立区；`reconstruction_zones.expand` 支持 `local_extras`、全路由 `seed` 局部化与未跨中心线框选的最近路由回退。回归见 `tests/test_v83.py`。

# V82 正态标准差、授权默认目录、性能与重构边界修复

- `Parameters` 新增 `sigma_x_um=3.0`、`sigma_y_um=3.0`、`sigma_angle_deg=0.02`、`per_die_sigma_enabled=False`、`die_sigmas=[]`，与硬范围 `bounds` 及 `target_nsigma` 解耦；`statistics.statistical_state`、`distribution`、`model_yield`、`width_probability`、`width_yield`、`width_sampling`、`contact_probability`、`probability_overlay`、`reconstruction_probability`、`result_analysis` 统一通过 `Parameters.for_die()` 消费该标准差。旧工程默认 `3.0 / 3.0 / 0.02`，均值默认 `0`。
- `LicenseManager/main.py` 将 `home`、`data`、`output`（`licenses/`）、`universal_dir` 及 `default_key_dir()`（`keys/`）全部指向 `admin_directory()`（冻结为 `.exe` 所在目录）；`license_core.build_public_key_path` 新增 `dist_admin/keys/public_key.pem` 与 `dist_admin/public_key.pem` 查找路径，保留 `admin_key_directory()` 兼容既有接口。
- 性能与交互：`fast_preview.compiled_polygons` 缓存源多边形对象并在 `gds_merge.merge_import`、`area_filter.apply`、`stack.Connections` 与 `GeometryCache` 间复用；`stack.Connections` 批量查询固定过孔相交；`project_results.preload` 支持后台预解码；`MainWindow.save_project` 通过 `progress` 回调驱动界面进度条；`gui.py` 将「两侧运动的动区生成数量」更名为「两侧运动动区数量」。
- 重构边界：`reconstruction_incremental.source_settings` 补入 `reconstruction_two_moving_zones`，`ReconstructionOverlay.stage` 同步标记双侧动区数量变化，`moving_pair.frames` 与 `reconstruction_zones` 清理零面积碎片；`reconstruction.py` 在 `paired` 检查目标 RDL 网络 `ref_net`，候选筛选先保留可达锚点路径再筛选对齐路径，`branch_regions.assemble` 吸收跨越窄缝的非端孔微片，并在两侧均存在聚集多过孔簇且满足单侧 MST 铜内直连或短弧长条件时仅保留受最近 `(va, vb)` 制约的单中间动区。回归见 `tests/test_v82.py`。

# V81 共享离线授权

`license_core` 保持 V80 的 Windows UUID 与本机 IPv4 机器码算法。启动按两个 EXE 所在目录扫描 `.lic`，再回退到用户目录。错误许可不会遮盖有效许可。Die Shift Analyze 的 GUI、诊断、CLI 与 RealDataAnalyse 的 GUI、CLI 共用授权验证和内置公钥。独立启动授权窗口即使缺少公钥也会尝试显示 Machine ID。

`LicenseManager_BUILD.bat` 独立构建签发工具，生成密钥后再运行 `BUILD.bat`。两份用户程序 spec 通过 `frozen_public_key_data` 使用相同的公钥查找顺序。当前签发仅使用 Machine ID，验签继续接受既有签名载荷。正式私钥和通用许可均由管理员在部署环境生成。重点回归见 `tests/test_v81_license.py` 和 `tests/test_v80_license.py`。

# V79 永久离线授权与工程切换

授权验证在正常 GUI、实测启动、诊断和命令行入口之前。客户端固定内置 Ed25519 公钥，私钥与签发逻辑仅在独立 LicenseManager。通用证书使用已签名的 `machine_id="*"`，仍需成功读取并验证本机硬件信息。生成正式密钥与通用证书属于管理员首次部署。

DXF 转为工程可保存的 OAS 源与 ABC 轮廓，忽略当前图纸。空白工程命令调用统一的 `reset_project`。旧工程缓存组在最后一个后台任务结束时 park，释放旧引擎与热缓存。双端动孔自动动区数加入重构缓存键，历史设置沿 schema5 读入。

# V78 界面缩放

`ViewSettings.ui_scale_percent` 使用 schema5 可选字段。`interface_scale.InterfaceScale` 从窗口原始 Qt 样式、控件约束和表格行高应用比例，可往返恢复；动态表格列和工具栏图标沿用同一比例。大字号时可滚动访问超出窗口的界面。`settings_changed` 直接处理缩放，不进入数值更新，`project_results.identity` 排除该字段。[V78 使用说明](V78_使用说明.md)

# V77 静止区样式与固定过孔随动

`ReconstructionOverlay` 从最终铜裁剪静止动区间，再用同一轮廓裁剪画布灰色菱形点阵。点距以屏幕尺度生成，跟随图层显隐和姿态更新。导出仍使用名义铜，`region_export.layer_contours` 从运动与过渡掩膜中排除静止区，使原轮廓及补偿后轮廓归 `_B`。`ViewSettings.links_fixed_vias` 统一固定孔联动门禁。保留旧 `global` 值，新增 `global_static`。见 [V77 使用说明](V77_使用说明.md)。

# V76 图纸坐标静止的动区间

`between_motion.STATIONARY` 是全局默认选项与按区段覆盖使用的同一个策略值。中段在图纸坐标中固定。串联求解以零姿态为约束，分叉图的已固定节点不参与随动迭代。若参考端也随 DIE 运动，`PairFrame.local_pose` 先把零姿态换到参考系再求几何。最终电连接修补不得移除该段铜，动静区 DXF 归于 `_B`。旧工程的随动选项保持原值。详见 [V76 使用说明](V76_使用说明.md)。

# V75 串联型变与框选联动

`between_motion.solve_serial_weights` 先以 max/min 与 average 约束确定同动边界，再将端到端差量分配给其余有效过渡，`motion_order` 处理双运动端参考系里的大小侧互换。分叉装配按材料邻接处理，固定过孔和静止归属接缝保留各自的运动约束。

`manual_regions.ordered_boxes_by_source` 为每次框选提供顺序来源。重构区、分支和合并结果保存该来源，`CutDrag` 同时编辑关联控制柄并在后台重算受影响源图形。自由模式保持已有的直线边界方向。计算完成后以实际合并结果作为下一次拖动的起点。拆分绑定记录存于 `reconstruction_unlinked_boxes`，类型为原框选顺序编号列表。旧工程缺省仍绑定，原有 schema 5、撤销和 DXF 元数据均可读取。

`branch_regions.display_blade` 在真实材料接口能支持整条截面时恢复完整控制柄，`fixed_between_owners` 补足两个归属间静止铜的点击区域。针对 SH22 两处坐标、实际联动合并和拆分的 Qt 测试在 `tests/test_v75.py`。

# V74 刚性铜段策略、DXF 接缝和编辑回撤

`between_motion.component_modes` 在同一来源的实际刚性分区中为每条名义锚点选择唯一目标。分叉装配按材料边接触统计相邻动区，保留虽然当前位移权重为零但仍可编辑的中间段。Qt 右键在段内部选择铜段，停在实际截面上仍能访问边界。编辑草稿重新计算受影响的源铜。GUI 通过图纸和重构配置标识确认计算回执，保存最近有效画面、编辑字段和撤销栈以处理异常回撤。

`region_export.partition_ring` 将 ULP 容差内的掩膜端点投影回源边，再对边的参数区间分类。补偿前排除动态区下方重复的随动掩膜，避免延伸不属于真实材料分区的接缝。CAD 输出沿同一环生成接点，不写内部隔断。SH22 回归见 `tests/test_v74.py`，短段菜单及后台回撤见 `tests/test_v73.py`。

# V73 网内独立分支、短段点选与 DXF 分层

`manual_regions.route_box_spans` 保留平行及回绕路线的各次通过选框的区间。自由框在归属接缝或分支缺少完整截面时，用该路段中可用的局部截面补齐。无有效自由或沿线截面时，受影响的动区输出诊断，继续处理同网络的其他路段。 `branch_regions.assemble` 保存真实刚性邻接关系及动区间铜，手工动区的数量不因短间隔自动压缩。连接固定或运动端点的段可以选中，运动仍由端点约束。

`topology_checks.branch_contacts` 在铜合并前检测名义不相邻的支路新接触及超出名义接缝的明显重叠。 `topology_routing.resolve` 延续失败并限制候选修补，`reconstruction_events._compact` 保留实际见证用于逐姿态核验。DXF 只按可用分区分类源轮廓。回归覆盖 SH22 两个实际坐标、同网两支边缘接触、失效诊断与 DXF 回读，以及真实 Qt 短段点选，见 `tests/test_v73.py`。

# V72 动区草稿、姿态选择与 DXF 随动分层

`manual_regions.ordered_boxes_by_source` 按工程记录的框选顺序索引两类选框，`reconstruction_box_starts` 表示单个源图形重新框选后忽略旧框的起点。字段进入源索引映射、撤销、缓存和 DXF 记录。相向追溯同一条路径只给一个入口分配同一个框，分叉保留真正穿过选框的路线。斜线若穿过框角，先扩展至真实接口可由两个直线截面表达。首个手动范围可接管重叠的自动范围。

`ReconstructionOverlay` 以已应用设置为比较基线，草稿与已核验铜分离，异步写入同时匹配画面与设置。动区间高亮使用名义锚点，每次按当前显示铜定位；无选择的渲染缓存不得烘焙选中效果。分区元数据随增量复用，零位 DXF 根据各 DIE 配置幅度判定 `_A` 与 `_B`，继续以 `_C` 表示实际动区。回归入口为 `tests/test_v72.py`。

# V71 框选叠加扩展、动区间随动、层叠自动同步与右键样式

`manual_regions.box_list_by_source` 按源保留不相交的选框连通分量；`reconstruction_zones.expand` 与 `RegionSelect._finish` 将框选改为叠加与重叠扩展，不再清除同图形已有的 `reconstruction_intervals`、`reconstruction_angles` 或其他动区（单图形支持任意数量手动动区，自动规划在单线段区间仍最多 2 个）。

新增 `between_motion.py` 与 `ViewSettings.reconstruction_between_motion`（默认 `'max'`：跟随幅度大的一侧；可选 `'min'`：跟随幅度小的一侧、`'average'`：两侧平均）及 `reconstruction_between_overrides`（按 `(layer, index, ax, ay, mode)` 持久化并参与 `reconstruction_key`、`edit_history`、`area_filter.remap_project`、`reconstruction_incremental`）。`reconstruction_zones.expand`、`moving_pair.MultiPairFrame`（双 DIE 共有刚性核）与 `branch_regions.assemble`（分叉浮动刚体块）统一求解并输出 `between_blocks`。画布 `GeometrySelection` 支持左键单独选中动区间刚性块，`shape_menu.py` 提供右键逐段切换三种随动逻辑；重构预演面板将原「整块随动联动固定过孔」更名为「固定过孔随动逻辑」并置于「动区间随动逻辑」左侧。

`region_import.metadata_for` 保存 `roles` 与 `layer_order`，`region_import.resolve_stackup` 与 `export_ui.import_regions`、`MainWindow.apply_stackup` 在动静区输入时忽略软件当前层叠差异，读取后自动将软件层叠用途、层序与输出补偿更新为 DXF 状态（无注释 DXF 自动将 `_A/_B/_C` 层设为 `固定RDL`）。

`layer_controls.LayerDrag` 保持左键选择/拖行，改用右键单击层叠表格行（含单元格内控件）弹出 `LayerStyleDialog`。性能优化方面，向量化 `stack.Connections.resolve_ownership`（12,000 图形构建提速约 3.2×）、缓存 `RoutePlan.moving_line_partition`、扩大路径缓存并前置 `covers` 检查，同时在 `region_import.assign` 预处理轮廓缓冲。回归见 `tests/test_v71.py`，说明见 [V71 使用说明](V71_使用说明.md)。

# V70 主程序动静区输入与图形 DRC

动静区 DXF 按名义零偏移设计导出。`region_import` 读入平面 ASCII CAD 块与直线实体，区分 `_A` 运动侧、`_B` 固定侧、`_C` 动区。新版导出附加有界 JSON 注释。导入必须核对当前几何和工艺，按记录重建名义铜并比对真实输出轮廓。旧版按端点、真实铜范围及走线路径恢复可编辑切口。带补偿时尝试匹配原铜或补偿后的对应外轮廓。含歧义的输入整笔不应用。

`drc_waivers` 的图形策略绑定源索引，过滤几何时与其他图形编辑共同重映射。目录只在启用自动或图形忽略时采集全层 DRC 的事件归属。新增手工选择使用已有事件证据，仍显示原始位置。恢复图形 DRC 覆盖自动忽略及该图形的旧位置忽略，电连接失败及实际短接继续保留。

大局部姿态集合在 `reconstruction_joint.prepare` 按工作量排序后拆块，重任务的块使用私有路径对象。保持标识、铜与联合作业的确定性汇总。资源预算先使用 Python 整数计算字节数，防止 NumPy 与 Windows C long 混算。运行日志只在显示时由界面定时批量取增量，实测期间停用整个缓冲及文件追加。

# V69 层叠输入与一并导出

`layer_controls.LayerDrag` 只在显示、选中、层号列处理拖动。用途交由 Qt 下拉框处理，补偿始终使用原位数值框，用户单击后可以拖选文字。改变用途依 `output_compensation.default_amount` 赋值，恢复旧工程沿用已有补偿。

`layer_roles.EXPORT_ONLY` 跳过金属连通、随动和分析。动静区 DXF 在名义零位冻结版图，将此类图层逐层补偿后用普通 DXF 的图层编码、合并、实体及孔洞规则写入同一文件。ABC 闭合及重复边检查与附加标准实体回读分别执行。实测 `Session` 直接复用准备阶段的名义 WKB，单姿态 GDS 和原图直出、常规重构批量 OAS 均使用此图形。

# V70 实测 OAS 层级开关

`batch.begin.create_cells` 缺省为 true，图形客户端新任务默认发送 false。平铺模式在打开 TopCell 后直接逐包写 CBLOCK。各要素先在源坐标按原 DBU 量化，再施加整数封装平移，避免半格值重复取整造成铜或边框偏移。诊断层、名义直出、模板和阶段文件均保留。阶段检查点直接封尾，最终输出继续做版本、模式、计数及 CRC 核验。

工程和新计划分别保存输出模式，旧任务和旧计划缺键时保留层级。手动项目路径通过同一个工程验证与联动入口，校验时不误用上一个项目的界面状态。

# V67 DRC 忽略、输出补偿和边界吸附

`drc_waivers` 使用姿态摘要和检查见证指纹存储编辑。只有完整见证均被忽略、分析身份仍匹配且无硬连接失败，极端组合才从 DRC 风险索引中排除。保留底层缓存和实际问题目录。工程恢复、历史撤销和右键菜单使用同一状态。

`output_compensation` 经 `native_ops.size_groups` 调用 KLayout mode 2 偏置。GDS/OAS 与 DXF 冻结后逐层应用；ABC 对名义外轮廓偏置，继续原分界到偏置后的轮廓，再按共享节点分层。实测在冻结工程时预处理源形并复用到各计算进程，新的型变铜单独偏置。同步启动器和 RealDataAnalyse 计时见 [V67 使用说明](V67_使用说明.md)。

`reconstruction_snap` 根据当前路径段沿截面法向投影实际外轮廓节点，排除远端分支，应用衰减吸力。保留原鼠标投影用于下一帧，端孔与拐角几何约束仍由原切口逻辑判定。

# V68 实测工作区与恢复

「信息读取」分为 Excel 文件、Excel 列映射、Mark 信息。显示状态独立于导入，旧的共用/逐文件映射设置仍有效。Mark 预留名称、形状和物理坐标，模板图纸仍走既有输出流程。任务控件与「忽略测量失败」位于「任务运行」。

Runner 按同一来源位移摘要判断两组阈值。名义直出优先。其他包可用协商后的 `skip_drc` 执行实测重构及硬规则核验，回执以空的普通 DRC 通过状态体现。执行阈值写入任务配置，计划沿用创建时的设置。`display_progress` 与逐封装回执在同一事务保存，重放追平后继续更新。重开工程复用未完成任务的 IPC 入口，重启前确认进程已退出。计划实例在 Runner 重启时登记新的 PID 和程序启动时间。

「忽略测量失败」用正向键 `skip_failed_measurements` 表示。默认采用失败行的有效偏移和旋转，勾选时跳过该封装。已有任务和计划读取旧反向键，保留创建时的行为。旧 CLI 参数显式指定时保持原语义。

# V67 进度条常驻计时

RealDataAnalyse 的进度条同时显示开始时间、总耗时与完成数量。独立的 Qt 定时器在任务开始后每秒刷新文字，计时以单调时钟为准。任务结束时停止定时器并保留最终耗时，结束时刻可悬停查看。

# V66 动静区图层/JOIN、延迟删除、实测高并发与多动区性能

`dxf_document._write_blocks` 将动静区 CAD 块内部实体写入块对应的 `_A` / `_B` / `_C` 图层，`region_contract.verify_written_contours` 核对块内所有实体图层与块 INSERT 图层一致。`DxfSettings.region_auto_join`（默认 `False`）在 `dxf_controls.py` 暴露为「动静区自动JOIN」，勾选时 `region_export._join_block_paths` 合并块内首尾相接的多段线并允许闭合环通过回读校验。

`ViewSettings.space_export_interval_um` 默认值调整为 `100.0`。新建/未显式指定 `expanded_process` 的工程默认展开「工艺」全部 5 个栏目。

关闭「自动计算」且处于重构预演时，`MainWindow.delete_selected_shapes` 与 `EditHistory.step` 对删除及撤销删除操作仅记录有序暂存队列（`pending_layout_ops`、`_staged_deletions`）并绘制「待算：删除图形 / 待算：撤销删除」标记，不触发几何重建或计算，直至「重构计算」按顺序应用。`export_ui.py` 与 `layout_export.py` 在存在待算修改时阻止导出旧图；GDS/OAS、DXF、动静区导出及工程保存/重开均完整反映节点编辑与图形删除且保持原 GDS 只读。

实测输出方面，`measured_core.Session.model` 在每封装变化的 `rotation_center_um` 下复用线程内 `ContactModel`、`Reconstructor` 与 `GlobalDRC`，`Session._fast_snapshot` 缓存名义静态多边形 WKB，`current_drc.frame` 缓存同归属孔盘缓冲与名义包围校验；对平移和旋转均为 0 的 DIE 跳过静止源重构（附异网碰撞回退保护），实测对比 GD55/GD55_1119/SH22 提速 3.6×～6.2×（全零位 >12×）且几何 XOR 为 0、DRC 目录完全一致。`measured_ui.py` 在实测模式下停用无关界面定时器、按状态节流锁定刷新并扩大多进程并发上限（`requested_count>=4` 即支持多进程，兼顾 `strict` 与 `omit_failed_regions`）。

大型图纸与多动区单金属编辑：`area_filter.apply` 采用批量 C 多边形构建与向量化短边检测（6000 图形提速约 9×）；`region_export.partition_ring` 与 `region_contract.overlapping_edges` 跳过纯静态边与非共线邻边；`branch_regions` 复用单次外框缓冲并以 `STRtree` 替换二次循环；`reconstruction_zones.live_serial` 复用 `geometry_pool` 与 `plan.cache` 并避免单图形线程池开销；`ReconstructionOverlay.stage` 按脏源增量刷新，对多动区（>8 区）采用后台 `Worker` 异步更新草稿防止主线程卡死。

修复 `reconstruction_route._warp_geometry` 与 `plane_route.partition` 中布尔运算返回 `GeometryCollection` 导致 `reconstruction_angles.measure` 在 SH22 拐角一阶连接拖动时抛出 `AttributeError: 'NoneType' object has no attribute 'difference'` 弹窗的问题，以及 `reconstruction_joint.prepare` 在替换表缺层时抛出 `KeyError` 的问题。回归见 `tests/test_v66.py`，操作见 [V66 使用说明](V66_使用说明.md)。

# V65 实测阈值开关、进度与命令显示

项目设置分别保存 `bypass_enabled` 和 `bypass_limits`。缺少开关的旧项目默认关闭，已冻结的旧计划和无界面配置沿用各自原有阈值。未启用的项目或计划向 Runner 传入全零阈值。数值先按三位小数呈现，再保存或执行。

Runner 保留一次运行中最高的封装完成数。重试仍按原事务规则完整重放，追平后才推进计数。CRC、摘要和原子提交都沿用统一计数，进度填满以成功发布回执为准。计划表继续显示每行进度，主进度显示本轮执行队列的完成数。IPC 会话的显示队列由标签页 Show/Hide 事件控制，磁盘持续记录。

# V64 运动孔盘圆点许可

`ViewSettings.reconstruction_allow_moving_pad` 控制运动端整孔盘模式，旧工程缺项取关闭。名义路径的 `pad_modes` 同时检查该设置和路径端点的过孔归属。`RoutePlan.moving_line_partition` 将零弧长切口移至孔盘外最近可用截面。二维铜面、手动框选和多分支共享同一限制。预演缓存、逐源复用和动静区 DXF 按新设置区分。改变许可会刷新当前姿态，同时保留已暂存的其他重构编辑。

`apd_export` 先按固定 RDL 和线距分档合并有效区域，输出与 23.100 样例一致的 Region 线距覆盖及创建同名几何的 SKILL。导出不复制样例的 Net、Stackup 或全局开关。

`area_filter` 在源图形进入计算前应用工程删除记录，并重新映射活动图形索引。`edit_history` 保存待恢复的源绑定状态，工艺参数不进入历史。几何删除和撤销走同一个异步几何提交流程，重构暂存标记与已删除的实际铜分开。

# V63 实测阈值与输入发现

`measurements.package_rows` 在分组完整后记录所有 DIE 源偏移绝对值的逐轴最大值，避免分组拟合余差跨过阈值。`Runner` 在批次提交前比较阈值，发送 `use_nominal`，同时核对该回执及最终数量。共享 OAS Cell 在第一个直出封装提交时冻结，后续仅写参考。正常任务保留实际铜 DRC、局部失败裁剪和所有诊断层。既有发布和重试逻辑仍保护旧 OAS。

`projects.load_folder` 查找 Excel 的 DIE 目录所在层级。项目保存仅排除用户明确从表格删除的文件，不将尚未扫描的新文件误删。工作区及 Windows 构建沿用 V62。详见 [V63 使用说明](V63_使用说明.md) 和 [IPC约定](MEASURED_OUTPUT_API.md)。

生产导入的 `ignore_measurement_failure` 默认关闭。仅在启用时按机台失败行填报的偏移和角度恢复姿态，优先保留同一芯片的有效成功行。任务库记录选项和实际采用的失败行，普通继续任务比对选项，计划任务从冻结设置导入。

# V63 工艺参数、实测模式与重构预演

三项几何阈值由 `MainWindow.build_settings` 挂载到「工艺 → 其他」。工程继续用原设置键保存。「设置 → DRC」仍由 `drc_policy.build` 生成。

`MeasuredOutput.submit` 及进程池调用 `Session.run` 时不传进度回调。底层按需传递回调，避免计算百分比、拼接进度字符串和跨线程发送进度信号。内存监控通过独立检查点执行，取消和 DRC 目录仍通过 IPC 返回。

名义动区在同一重构计划内按条目复用。切口分区按弧长与角度精确缓存，边缘切向量复用原图形的线段数组。计划或设置变化时重新准备，实际铜仍按当前姿态做规则与连通检查。

动静区 DXF 恢复 V61 分段规则。ABC 块中的实体都是开放多段线，整圈属于同层时由两段拼出原轮廓。重复轮廓仍去重，边框作为独立闭合实体输出。

# V62 启动入口、工程目录和 DXF 轮廓拼接

根目录 `BUILD.bat` 一次构建两个 EXE，复制两份独立启动脚本到 `dist`。启动脚本检查同目录和 `dist` 的可执行文件，再检查源码和解释器。项目目录继续通过 `jobs.provision_project` 管理，首次保存工程并预置实测目录。Windows 验收用源码、只有 EXE 的目录和含 `dist` 的源码目录分别调用两个脚本。

`drc_policy.build` 返回 DRC 栏目的表单，接触标记显示参数复用现有设置键。`shape_menu.py` 依据选中用途提供菜单，运动过孔的增加动区按固定 RDL 接口选择目标。`region_export.py` 在重复区间去除后按源图形及输出层拼接，相接端点按精确坐标连接，分叉保持独立，完整环通过 DXF 闭合位记录。封装参考层为 `PKG_REF`。详见 [V62 使用说明](V62_使用说明.md)。

# V61 动静区 DXF 和 SH22 运动归属

`stack.py` 保留完整电气连接与原有深层根，并优先采用固定 RDL 之前可追溯的运动侧芯片端口。没有更深运动端口时，完整落入单颗 DIE 内的运动过孔提供本地证据。`ContactModel`、预演、重构及实测共用该归属，跨 DIE 网络只根据运动侧的端口归属识别，不把远端固定孔计为运动端。测试覆盖 SH22 三个命中实体和旧例中的跨 DIE 扇出。

`region_export.py` 以原始外轮廓边的参数分割名义区域，并按源图形、输出层组成块。重叠检测及实际文件核验在 `region_contract.py`，内部键到 DXF 后缀只在此映射。参考边框以完整闭合折线输出。共边时复用最先保留的线段，部分重叠仅去掉共有区间，回读核对插入、原点、块内节点、闭合、重合。两套输出必须继续区分普通 DXF 的当前几何与动静区 DXF 的零位轮廓。详见 [V61 使用说明](V61_使用说明.md)。

# V59 双运动端孔、孔盘保留与联合输出

`moving_pair.py` 将单动区的近端位姿转换至对端真实刚体坐标系，求解后的铜、控制柄与失败见证再统一转回全局。`reconstruction.py` 保留真实端孔对应的两个源路由身份。`routing_quality.py` 从源铜提取可识别孔盘，并在已通过连通核验的活跃区域内尝试扩宽和修整内角。`topology_routing.py` 以完整孔盘、完整包围、局部覆盖为候选顺序，并用实际异网铜和端孔复核。概率目录同时记录两端的 DIE 依赖，必要时联合计算最终铜。`gui.py` 只在后台任务仍在运行时显示任务状态。

验证与配合 RealDataAnalyse 输出见 [V59 使用说明](V59_使用说明.md)。

# V57 随动诊断、复杂铜面动区、低概率低亮与层叠选中列

`reconstruction.py` 与 `reconstruction_events.py` 修复整块随动图形失联时的 `missing_region`（改用移动后的 `regions['C']` 而非原位 `source`），并在离散扫描中接入 `ignored_motion.linked_owners`。`ignored_motion.entries` 与 `gui.py` 确保被忽略的图形自动清除全部动区并覆盖旧选框，同时在 `die_internal` 保留所属 DIE 与显式静止/随动优先级。

`branch_regions.py` 吸收被同一 DIE 相邻动区夹住的狭窄无端孔刚体条，并在 `transition_domains` 检出跨成员相交斜切时自动回退垂直切口；`plane_route.live_part` 按跨度与切口高度比例限制最大倾角，避免宽面边界横竖交错及虚假内角 DRC；`reconstruction_route.choose` 在无安全余量段时优先长度达到 `max_travel` 的直段而非亚位移窄条。

`reconstruction_probability.pose_probability` 计算离散极端姿态物理概率质量，`gui.is_low_probability_pose`、`reconstruction_overlay.py`（`LOW_PALETTE`、`low_problems`）与 `drc_overlay.py` 对低于 `2Φ(-k)` 的极端工况进行低亮弱化处理。`ReconstructionOverlay.stage` 记录逐图形累计待算操作（`actions`）并用分类虚线色与画布 `staged_tags` 标注；随动填充提升至 `#c9b3eb`（alpha `0.45`）。`gui.py` 层叠表扩展为 4 列（`显示 / 选中 / 层·类型 / 用途`），`selectable_boxes` 默认仅勾选固定 RDL，由 `selection.py` 过滤并随工程持久化 `selectability`。`reconstruction.frame` 跳过仅含忽略图形硬失败的冗余 `quick` 回退。回归见 `tests/test_v57.py`，操作说明见 [V57 使用说明](V57_使用说明.md)。

# V56 GD55_1119 交互、反馈与性能

`Jobs/GD55_1119`（`GD55_1119.gds`、`GD55_1119.dshift.json`）纳入 `.gitattributes`、`RealDataAnalyse/projects.py` 与 `tools/package_release.py` 随包白名单。

`reconstruction.py` 为双 DIE 无固定过孔线路保留整条源路径，以 `default_fixed_start` 约束自动初始分区、以 `ownership_domain` 归属手动框选，`CutDrag` 按对端 DIE 实际 `A∪C` 支承限位，支持跨 50% 名义缝拖动。`reaches_anchor` 同时覆盖实体固定过孔与归属缝/对端锚点，防止 `inward_routes` 短弦在拐角前截断路径。`reconstruction_zones.expand` 与 `change_zone('delete')` 同步处理 `box_refs` 的删除与重框选。

`RegionSelect` 新增十字落点标记与起点标记，由 `render_cache.SceneRenderer.draw_feedback` 多图元局部增量重绘。`ReconstructionOverlay.stage` 覆盖全部重构字段（含 `fixed_via_follows` 与新增选框），关闭自动计算时通过 `staged_overlay` 与 `defer_reconstruction -> render_scene` 即时高亮标记受影响图形、过孔与选框，`shape_menu` 读取叠加草稿状态。

`ReconstructionOverlay.draw_labels` 先剔除视野外动区并按严重度排序，多动区时不强行叠加；`width_labels.LabelLayout` 对轴对齐矩形采用 NumPy 向量化 AABB 碰撞与面积计算。`RoutePlan.section` 改用向量化射线-边求交（顶点/共线退回 exact shapely），`partition` 先做面积守恒快速验证，`choose` 跳过已等宽段的 25 点重采样，`FixedRules` 按物理层共享 `STRtree` 并按 `active` 邻域过滤异网查询，`native_backend.compute` LRU 增至 1024。回归见 `tests/test_v56.py`，操作说明见 [V56 使用说明](V56_使用说明.md)。

# V55 导入、分叉与固定孔联动

gds_merge.merge_import 分层处理、以有界查询块识别同层实体接触并维护稳定源索引。geometry_errors.sanitize_data 批量校验规则多边形，逐形状保留孔洞修复和错误见证。stack.Connections 复用已编译的图层几何。大批量实测进程上限来自 CPU、可用内存、工程上限与预计任务数量。

branch_regions.assemble 排除固定侧之间的等势区域和没有相对控制截面的残余铜。parallel_zones.coordinate 给相邻等宽长直段协调切口，只更新当前预演中的路线副本。固定侧禁用圆点，旧端点通过 RoutePlan.fixed_side 转成实际截面。

manual_regions 分别持久化自由框及符合角度框。右键删除全部动区移除该源的手动区间、角度和添加记录，并记录对该源的框覆盖例外，避免误删其他图形的框。ignored_motion.linked_fixed_vias 按连接追踪，联动位姿单独加入最终铜替换列表。topology_routing 在补偿前已按最终过孔位置校核端孔。

extreme_validation.catalogue_status 从未分页的计算范围及事件目录折叠零位行状态。开发回归见 tests/test_v55.py，GD55_1119 使用用户原始工程，交接说明见[V55使用说明](V55_使用说明.md)。

# V54 外轮廓与重构分叉

`geometry_rules.corner_angles` 只测已合并铜形的外环，`current_drc` 按物理网络共享角度见证。候选布局的边界横截面仍用于切口样式评分，二者输入不同。

`branch_regions` 将 `reconstruction_ownership` 的归属接缝保留为名义锚点。去掉数值毛边的控制柄只负责显示和命中；连线选用匹配的完整原始截面。串联和分叉动区按各自刚体边界求位移。零位不重新构造连线形状。

`topology_checks.same_connections` 按原材料分量核对孔洞及端孔分组。`topology_routing` 在近邻接缝可以补实际铜并重新验收。最终最近线距按物理层建索引、按网复用，避免每个动区都重建树。

# V53 重构预演交接

`reconstruction_overlay.display_material` 从 `replacements` 获取画布底图，和当前全层 DRC、GDS/OAS 出口使用同一份实际铜。A 区着色裁到实际铜；诊断断口单独绘制。ABC 导出仍使用各区定义。

`CutDrag` 按下时作废旧视图代次，立即更新移动端控制柄并从静态绘图移除该柄。局部计算只使用本源名义线路、端孔和当前姿态。鼠标松开时提交设置，手动模式的最后一帧可异步补画。禁止把拖动草稿用于电连接通过判定或制造输出。`reconstruction_events` / `reconstruction_joint` 在当前目录内聚合 A 区最严重状态，共用同一规则指纹。`FixedRules.check` 按物理层分批查询空间索引，独立求解器复用只读名义规则数据和端孔定义。

V50续检优化：extreme_validation把大重点目录按真实DIE依赖分解，只投影所选行；不构造729份带表格量测的显示帧。检查类别也用于旧机械/接口状态计数，不能仅从新DRC表隐藏。实际值量测仅交互显示，measured_core批量保留全部规则/见证但不量表格尺寸。完整删空铜的boundary可为None，partial_output先判断差集为空。

nul7123复现入口：tools/verify_v50_nul.py与tools/verify_v50_nul_mouse.py，均传入用户外部工程JSON；不附私人图纸。具体本轮证据和首次失败保留于V50_VALIDATION，不为发布而循环扩大检查。

# V50 增量交接

本轮以V50_使用说明为准，旧版同步重点组合已替代。focus_cover.py使用GF(3^m)覆盖完整DIE状态配对；不是仅两条轴的覆盖。branch_regions.transition_domains按全截面分割实体，再依据真实端孔分类；避免包围掩膜亚格点重叠吞并分支。topology_checks.py只并行私有WKB解码后的只读核验，联合改线仍确定性串行；不可再共享原生prepared查询对象并发修改。local_failures.py按真实断口/接触见证定位失败动区，正常动区不连带染色。

layout_export.py负责GUI当前姿态GDS/OAS（参数保存、ERROR、原子提交）；名义ABC保持原出口。drc_policy.py控制分类检查/显示，drc_actual.py只在真实见证附近量值。ruler_snap.py按当前实际铜查询几何，方向锁定优先。Settings.reconstruction_auto是调度开关，不是几何参数；pending时保留上个完成帧并拒绝输出待应用状态。新缓存键含检查类别，显示类别不影响数值身份。

实测ERROR四角已含真实姿态，OAS不能再重复施加DIE旋转；legacy bounds保留。客户端相关代码由协作窗口提交后merge，不能复制工作树。V50验收按用户只做一轮集中检查；失败修复仅重跑相关项。下方历史代码地图供定位，冲突以V50合同为准。

# V49 软件交接

新增入口：`ruler.py/measurement_data.py`测量和纯数据持久化；`manual_regions.py`严格旋转框；`parallel_zones.py`自动方向与相邻截面；`drc_rules.py`有效规则/生成余量/冲突严重度；`reconstruction_diagnostic.py`失败局部及双侧虚线；`measured_issues.py`完整SQLite问题目录；`partial_output.py`明确局部删铜及量化核验；`oas_errors.py`逐DIE ERROR矩形。`current_drc.locations`是画布、表格和IPC的统一问题组件目录。

最新规范见[V49说明](V49_使用说明.md)。本轮不再适用旧版“实测不检查尺寸DRC”和“缓存次数决定行颜色”；测量与框选字段缺省兼容旧工程。安全范围是仍存活的懒计算功能，不应删除。

V48客户端调度/输出与最终验收见[V48验证](V48_VALIDATION.md)和[V48说明](V48_使用说明.md)。以下V47预演合同完整保留；本轮没有重写其几何算法。

measured_ui在空闲启用/忙时pending、冻结工程及单指令之间区分状态；不能从tick调用run_evaluation。set_data在requested_measured/remote_locked时不恢复结果侧车或自动叠加。Session.ensure_plans只首任务追溯，线程私有求解器共享克隆的名义plan_pool；measured_only路径规划不调用概率candidate_mass。普通交互仍执行完整选定范围。

representatives只生成max(n_i)条同步非零状态，不引入静止活动DIE；零位由调用方加一次。不要把该条件良率说成全输入良率。新增layout高度schema5可选字段layer_table_height；实测设置展开状态用expanded_settings。

GD55两处根因：近重合固定/运动端产生0.37μm虚短路径；多运动孔的逐对候选缺少共用刚体侧偏好。重叠端孔仅从运动学锚点过滤（有其他分离锚点时），不删实际via/FixedRules/topology终端；RoutePlan.choose临时优先共同land，之后恢复单路径land及弧长边界，保持手工跨叉自由。topology_routing最终铜必须避开禁布区，允许共边。

当前验收见[V47验证](V47_VALIDATION.md)。下文保留V46基础代码地图；冲突以V47及最新用户要求为准。

# V46 开发交接

V46最新范围合同：extreme_view.mode经GUI同步到ViewSettings.evaluation_scope；重点不是纯显示。evaluation_scope.py统一所选目录、代表单元权重与条件概率，零位包含在内。focused_reconstruction绕过全联合网格准备，复用直接姿态求解；width的汇总和两项良率共享focus bundle；原铜DRC保存显式已检查姿态，未访问状态必须checked=False。范围加入评估/重构/宽度缓存；切换触发代次更新。全部模式仍是原完整输入算法。

当前分支修复用户新增的nul17123两处问题：首行(8914,5497)真实鼠标圆点触发过GEOS prepared STRtree原生崩溃；(8633,2284)部分姿态把源外周误画成分叉边界。`topology_routing.resolve`用调用私有的查询几何，不能改回跨工作线程共享prepared对象；`branch_regions.interior_interfaces`只提取内部材料分界，裁掉数DBU外周带只影响控制柄，不修改实际铜。混合分叉的线与整孔盘圆点同时保留；点击圆点从真实端点弧长开始。`CutDrag._live`相同吸附状态复用，发布前运行外部案例工具并确认进程退出码。

V46入口变化：`jobs.py`兼容平铺JSON和项目目录；保存图纸副本+相对引用，结果在`Cache/`，运行缓存随项目迁移。`oas_stream.Store`支持阶段专属partial OAS，首次/每64项/内存阶段耐久刷新；最终目标仍全成功后原子替换。阶段文件可独立读取，客户端暂不从几何检查点自动续算，未提交批次仍重放。`ignored_motion.complex_mode`只在整个输入盒得到空间/端孔约束证明后自动选择复杂铜刚体模式；不可证明时保留局部求解。

RealDataAnalyse在另一窗口协作，合并其已提交历史，不能复制未提交工作树或单独丢掉客户端发布。最终说明见V46使用说明，验证见V46_VALIDATION；以下V45基础合同继续适用。

# V45基础行为（V46覆盖项除外）

V45基础UI与计算合同见[V45说明](V45_使用说明.md)，验收见[V45验证](V45_VALIDATION.md)。V44已独立发布，不能回改标签。

新增模块：current_drc.py统一实际铜规则/电连接依赖，drc_overlay.py画布定位，analysis_ui.py延迟任务控制，result_analysis.py概率与安全盒，manual_preview.py逐DIE弹窗。GlobalDRC缓存静态/同刚体检查，extreme_validation加入跨DIE规则因子；改变容差须改变零位帧缓存键。旧report.py/formula_render.py/width_yield_report.py已删除。

注意：A颜色只反映A自身违规，当前DRC表检查全层，两者不相等；V49批量和交互IPC均按指令检查完整实际铜DRC/连接，跳过无关姿态和良率。不要重新加入报告、图形数量扫描或表格专用统计。

# Die Shift Analyze：项目与算法交接

## 项目来由和用途

Die-first封装中，贴片、塑封模流和材料热变形使DIE平移/旋转。软件从GDS/OAS建立几何连接，比较三种重构路径，并预览偏移造成的接触、布线通道风险及固定RDL的适配假设。长度μm、界面角度°、内部rad。它不是签核布线器，也不能以模型良率替代生产数据。

V22导入1102附件形成规范主线；历史版本在Git tag保留。后续逐步增加实体概率、全组合、通道分析、工程节点、离线Windows后端、精确DXF、源绑定动区。V38删除旧预演分析，V42进一步删除“修复补块”；**重构预演**是当前独立功能，不要把已退役算法重新接回来。

## 用户工作流

```mermaid
flowchart LR
 G[GDS与工程节点] --> L[手动用途/层序]
 L --> C[几何连通与DIE归属]
 C --> E[方案评估与完整离散目录]
 E --> P[姿态/极端足迹/避让空间]
 E -->|用户进入分析页| A[三方案/安全盒/模型概率]
 E --> W[宽度分析和联合模型良率]
 E --> R[重构预演与原生规则]
 W --> S[工程结果侧车]
 R --> S
 R --> D[名义零位ABC轮廓DXF]
```

源文件只读。边框、用途、层序由用户设置；显示checkbox只影响画布。金属为运动/固定RDL与运动/固定过孔；非参与和边框不进入金属电连接。Q菜单工程节点改变名义几何，保存指纹，所有计算入口共用编辑后的快照。

## 核心代码地图

| 责任 | 主要文件 |
|---|---|
| 参数/导入/三方案初筛 | core.py、screening.py、gds_merge.py、geometry_errors.py |
| 相邻金属连通与真实DIE归属 | stack.py、contact.py、preview.py |
| 偏移分布/离散目录/积分 | statistics.py、distribution.py、model_yield.py、width_grid.py |
| 条件事件并集与混合进制分页 | extreme_filter.py、reconstruction_events.py |
| 通道、刚性孔盘、原线宽需求 | width_analysis.py、width_summary.py、landing_geometry.py |
| 边距/禁布区 | edge_clearance.py、width_keepout.py、width_yield_geometry.py |
| 路径/名义动静区/分叉合并 | reconstruction.py、reconstruction_route.py、plane_route.py、branch_regions.py、reconstruction_zones.py |
| 边界角度/手动编辑/忽略随动 | reconstruction_angles.py、reconstruction_edits.py、ignored_motion.py、reconstruction_ownership.py |
| 最终原生规则与良率 | reconstruction_rules.py、reconstruction_yield.py、native_backend.py、native_ops.py |
| 工程参数、结果恢复 | project.py、settings.py、project_results.py、gds_merge.py |
| GUI、后台调度、取消 | gui.py、reconstruction_status.py、task_control.py、scheduling.py |
| 交互叠加与缓存 | reconstruction_overlay.py、width_overlay.py、render_cache.py、session_cache.py |
| 导出 | export_ui.py、dxf_export.py、region_export.py、region_contract.py |
| CPU/GPU资源与Windows | resources.py、acceleration.py及CUDA模块、RUN.bat、BUILD.bat、Die_Shift_Analyze.spec |

文件路径均相对die_shift_studio，BAT/spec在根目录。先用rg确认现有入口；不要另建第二份主窗口、模型或导出算法。

## 数学与统计口径

点P相对实际旋转中心C的姿态变换是 `T(P)=C+R(θ)(P−C)+D`，D为XY平移，θ为rad。旋转中心可为DIE中心、四角或用户相对中心偏移，不能用它代替物理DIE边框。

输入幅度B为最大单边随机范围，有限k级使用母尺度σ=B/k，并在输入范围截断。0沿用最近有限尺度且不做级别筛选；∞接触显示为当前实体二值，新联合良率仍用最近有限尺度。零幅度轴锁在0，即使另有系统均值。每个活动轴取0、均值−B、均值+B；所有DIE用混合进制组合，不把对角几组当成全组合。

有限k低概率门限为 `2Φ(−k)`；只有事件上界已证低于门限才淡显/灰显。有限网格零失败不是连续安全证明。连续证明仅覆盖被证明的特殊几何/变换，其他情况保留未知。

三方案初筛以空间需求/可用空间的无量纲指标比较，详见screening与result_analysis；初筛可行不等于布线/DRC可行。只在主动访问结果分析时计算，报告模块已删除。

宽度通道保留实际过孔孔盘及固定障碍，忽略运动网络的普通线作为障碍，但保留其名义贯穿需求。孔盘尺寸刚性；线宽可收窄部分不能跨过孔。通道两端普通壁需线距，封装壁用独立边距c，禁布壁允许共边但不允许正面积侵入。按原宽可通过、仅收窄可通过、最小线宽仍不足分绿/黄/红。两个宽度良率是全修正未忽略红黄和完全不修正，按整包关联事件并集积分，不按问题数量乘独立概率。

## 重构数据模型

名义源路径和端点跨全部姿态共享。内部旧键B是固定、C是移动；公共输出映射恰好相反，统一在region_contract中转换。A始终为适配区。

普通路径按弧长两端切分，短线/拐角/孔盘需有效拓扑。串联区按有效长度分摊位移，不能每段都重复移动完整前缀。碰接区合并，已吸收的身份保存删除记录以免后续编辑复活。所有控制柄为蓝色；整孔盘模式只允许真实相连端孔且需要触发余量。

分叉构造运动端到固定端的路径集合。大网络用覆盖全部端点的集合减少重复路径；从铜中去除候选A域后，剩余连通分量按运动/固定端归属。若一个分量仍同时含运动和固定端，将其纳入A，从而不能有运动—固定路径绕过适配域。相接A域合并；多DIE先做源连通分界，各分支仍使用各自DIE姿态。

多端合并域采用连续位移场连接刚性端，单端普通路径保留四种原有曲线候选。分叉域先把刚性连通块视为节点，以相邻域的间距倒数为权重求解Laplace位移势；运动端为1、固定端为0，中间悬浮块的平移与转角按势值分配。域内部用到相邻刚体的距离倒数权重插值，直线/C1/C2分别使用1/2/3次幂；这不是任意多端区域的精确圆弧布线证明。原生线宽、线距、包围量、连接、封装边距与禁布区检查实际最终铜，失败须保留原因，不能只检查控制点。

A颜色仅由A自身型变前/后的见证决定。两侧铜默认图层颜色；独立违规不污染A，但仍影响全局规则。V43忽略铜默认整块静止，右键显式选择整块随动；同块多DIE刚体矩阵不一致则保留原铜并失败，不再默认按分支运动。这条最新用户合同覆盖V42默认。两端包围量仍检查。

默认边界角度为重构区优先；两侧平均同时考虑两边切向。拖动先给实时几何反馈、后台补完整角度与规则，代次不符不能发布。用户手动角度是源坐标中的绝对方向；移动端点后保持，右键可撤销。

## 缓存和持久状态

运行缓存是有限LRU，读取不增加计数，零位保留，动画可正反复用；控制项、几何、工艺、姿态要进入对应缓存身份。单源编辑复用其他源的型变；全离散目录也按源设置、工艺及局部姿态缓存每源几何，邻网规则仍以更新后的完整布局验证。拖动中的分叉只展开当前源路径，快速显示不运行完整原生候选搜索，后台检查完成前保持constraints_complete=False。原生检查缓存按实际几何和规则，邻网变动仍须验证。

工程JSON为schema5。`.dsresults`保存已完成的评估、当前帧、宽度统计、重构证据和路径数据，绑定源码版本、几何、参数并校验摘要。使用有限类型的JSON+Zlib/WKB/数组编码，不执行用户pickle。未完成任务不写成完成快照。过期/损坏缓存只丢弃结果，工程设置仍恢复；没有有效历史时先评估再分析。

## 导出与开发要点

普通 DXF 冻结当前完成姿态。动静区 DXF 固定使用名义零位，输出完整边框及固定 RDL 的 _A 运动侧、_B 固定侧、_C 动区。三层共享坐标源，开放轮廓按原图形和输出层各自组块。实际临时文件回读通过后原子替换。

线程仅处理数据快照；Qt与Matplotlib在主线程。拖动后台任务在请求时捕获对应求解器；不得等防抖计时器触发后再读取可能已被前台清空的engine。共享几何键必须含实际旋转中心。原生KLayout访问有锁，增加线程不一定提速，须实测相同输入/规则/缓存状态。大量只读GEOS与数组批次可以并行；候选和缓存有界，循环检查取消。保留离线模块/桌面后端与CPU回退。

## 后续计划和验收优先级

每轮先复现用户图纸对应工况，再做合成独立期望。重点：多端合并域的实际宽度与局部可逆性、跨叉反向拆分、真实端孔与A工程指定坐标、增删/保存的稳定身份、仅单源重算的计数、结果跨程序恢复、全部离散因子与完整帧一致、零位DXF字节及拓扑。性能记录冷规划、局部编辑、缓存命中、显示耗时分别列出。

尚未完成的内容必须写KNOWN_ISSUES和轮次记录。正式发布仍按Agent.md的Windows、源码包回下载、GitHub合并规则执行；测试代码和报告不构成工厂签认。


## V43 IPC / 大批量实现入口

- `measured_ui.py`：输出栏目、自动保存/评估、GUI锁定、任务注册表、命令调度、批次资源门控；Qt对象只由主线程操作。
- `local_ipc.py` / `ipc_client.py`：HMAC本地UnixSocket/WindowsPipe、JSON bytes（不recv pickle）、生命周期文件锁、CLI启动器及任务等待。入口含密钥，默认用户私有目录，不能入Git。
- `measured_core.py`：冻结工程Session，统一实际中心，线程私有求解器/缓存及共用名义计划。等价中心必须归一为同一身份，防止每条命令重新规划。快批明确diagnostics=False，不等于全DRC签核。
- `oas_stream.py`：显式OAS基本记录、通用点列、CBLOCK、CRC；量化后平移等价图形复用Cell。SQLite仅存去重索引/实例位置，几何按块直接写同一临时OAS，end补TopCell与尾记录，验证后原子替换。不能为方便把几万Cell重新全部读入内存。
- `area_filter.py`：显示索引↔未过滤合并源索引，统一实体/孔洞阈值；Q节点回写工程必须先canonical_project，不能把过滤后的编号错绑定到原图。
- 接口合同/限额/错误见[MEASURED_OUTPUT_API](MEASURED_OUTPUT_API.md)，独立[GD55脚本](../tools/verify_measured_gd55.py)只用标准库调用。

资源上限是增量工作预算，原生调用只能安全点取消，不能宣传操作系统硬隔离；记录队列Busy、错误项不替换旧文件、整个批次失败后重开。批次期间其他工程变更禁止。后续优先用相同图纸/状态测量准备与稳态吞吐，区分首次规划、每姿态几何、流式I/O，而非只报总时长。既有分析/普通DXF不因为IPC开关而改变算法。

## V44 RealDataAnalyse

独立客户端目录：excel.py只读解析/磁盘join及可替换列映射；storage.py SQLite WAL/FULL日志与OS文件锁；transport.py有界认证/响应截止、同目录进程启动与PID出生时间检查；runner.py批次回执、冻结身份、整批重放与write-ahead发布；gui.py后台QThread和200行分页；main.py图形/自动化入口。新本地接口字段为info.session_identity、instance_id、batch_owner及batch.begin.client_id，协议1向后兼容，可靠客户端要求这些字段。Busy不缓存为最终回执，同request_id通信重试不重复接受命令。

发布白名单增RealDataAnalyse全部运行必需文件与Jobs/GD55六文件；GD55公开授权来自本轮用户后续明确指令，其余私人数据仍禁止发布。新回归test_v44/gui_v44/gui_v44_process；Windows验收实际两个相邻EXE及从非安装cwd启动。未提交批次必须整批重放，单项computed不是成品。日志不写IPC密钥。真实Excel模板尚待提供；在excel适配层扩展而不是更改姿态/几何内核。

## V44重构内核增量

`topology_routing.py`检查最终整面铜而非单条候选：同网组件/孔洞数量、真实端孔正面积相接、异网铜/过孔隔离。先共享窄口切分，再有界收窄/自由空间绕接；真实尺寸违规仍由原生DRC标记。无法满足硬约束时GUI显示局部断连诊断，严格制造输出拒绝；显式实测部分输出删除失败局部并保留失败记录，不能把断线/警示画成铜。`continuous_warp.py`逐步推移复杂多端域，防止一步位移场折叠。

`branch_regions.terminal_tree`为新自动方案构造连通端点树；有旧手工位置的图形保留完整旧路径身份。动区标识区分同一源的多个域；共享端柄同步对应分支，弧长沿本地指针步进，不跳到相邻回头段。整孔盘圆点按真实端孔中心而非中间权重变换。

`reconstruction_joint.py`在跨网络补偿会耦合几何时，复用局部原始形状并联合执行与画布相同的补偿/检查。扫描和良率复用完成判定；不能继续乘单网边际概率。无耦合时保留原有因子分解。可用`tools/verify_reconstruction_continuity.py <工程> --all --output <JSON>`验证完整离散目录，`tools/verify_nu_handles.py <nu17123工程>`复验真实鼠标。外部图纸不会写入报告。

V45用户清单单独排期：必须先完成V44双方联合发布，再做新的UI精简/统一当前态DRC/按需结果分析等改动。不得提前更改V44缺省值。

## V48 RealDataAnalyse后续入口

计划持久化/捕获/执行见plans.py，独立面板plan_ui.py；实例匹配instances.py，传输身份/追踪transport.py，脱敏有界会话conversation.py，可调表格widgets.py。Runner将批次定向Cache，发布前CRC/SHA与旧目标保护，Output唯一最终文件。发布后恢复使用write-ahead记录；旧结果归档映射同步计划行。新单元测试test_realdata_plans、Qt测试gui_realdata_plans与真实进程gui_realdata_plans_process进入聚合/Windows双EXE验收。
V47最终资产和测试证据见V47_RELEASE_VERIFICATION与V47_VALIDATION。正式tag e51df6e不可改写；PR34后续分页草稿未纳入，保留来源历史。下一轮从最新main同步，勿因Release补文档而重打同名tag。

V48已发布：PR39、标签8536446；实际资产验证见V48_RELEASE_VERIFICATION.json。PR34分页草稿完整历史已纳入V48，不再单独发布该草稿。V48后续改动须从最新main递增版本，不能重写V48标签；运行代码/测试/构建与已通过双Windows的7be169d一致。
V49最终发布范围：b0299ad功能头包含目录并发/完整分页修复；485核心（2外部另验）、38GUI/进程、两后端、17工程/58命令通过。用户要求停止追加复核并直接发布，最终Windows44045057121已请求取消，不冒称完成，不做发布后回下载。后续维护从main/V49继续，双方历史及既有V48标签保持，详细范围见V49_VALIDATION。

V51：[当前使用说明](V51_使用说明.md)。方向键仅在版图画布内平移，K 标尺与中键平移共存。手工框选的直线边界优先，草稿与已核验铜分开；旧工程布尔筛选迁移到三态筛选。

V58实测生产路径在RealDataAnalyse/measurements.py与excel.py。按表读取的理论锚点匹配重复行列号及芯片目录，任务绑定预演工程的名义几何。几何由经认证的同目录预演服务提供，客户端冻结包无需装载KLayout/Scipy。SH22例题通过tools/generate_sh22_measurements.py从授权工程生成；任何真实附件测量都不能入Git。ERROR/ERROR2的严重度来源为实铜短接与重构连接失败，最小外包Polygon由measured_issues记录，oas_stream按当前姿态与层写入。测试覆盖生产规模导入、真实两程序读回和两层诊断。

V60按机台理论中心匹配图纸DIE。在 `RealDataAnalyse/measurements.py` 按重复行列号提取完整候选匹配，多组一致证据确定目录到图纸的物理映射，在局部分组选取可靠记录。目录及旧顺序不控制摆放。警告持久保存于 SQLite events。仅用本机临时副本核对真实机台附件，随包测试用合成数据。用户确认其 KLayout 报错来自环境变量缺失并停止故障复现，本轮不改几何后端。
