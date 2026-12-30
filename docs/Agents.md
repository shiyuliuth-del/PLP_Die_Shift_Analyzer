# 轮次协作记录

## V184 DieShiftAnalyze & RealDataAnalyse 多实例并行剩余 3 处并发问题定向修复

基于最新 `origin/main`（V183 `5cccbae`，核验 `BEHIND=0`）定向修复多工作区并行运行下的 3 处剩余并发问题：(1) 将 `die_shift_studio/resources.py:effective_resource_quota()` 升级为兼容元组解包的 `ResourceQuota(NamedTuple)`（含 `.max_threads`/`.max_memory_mb`），改造 `die_shift_studio/oas_stream.py:510` 与 `die_shift_studio/oas_fixed_copper.py:363` 线程池严格遵循 `effective_resource_quota().max_threads`；(2) 在 `RealDataAnalyse/instances.py` 将死 PID 过期文件清理范围扩展至 `endpoint-project-*.json`、`endpoint-plan-*.json` 与 `endpoint-<pid>(-*)?.json`，同步核验 `local_ipc.Server` `.lock` 与 `.startup` 双检租约锁并保留 `endpoint.json`；(3) 在 `RealDataAnalyse/transport.py`、`_clean_child_env()`、`instances.py:prepare()`/`connect()`、`runner.py`、`layer_runner.py`、`headless.py`、`gui.py` 与 `die_shift_studio/measured_ui.py` 实现独立 CLI `--workers`/`--memory-mb` 启动时同时通过子进程环境注入与 `session.prepare` 前置 `output.configure` 转发配额（自审同步修复 GUI 后台线程安全传参、headless 既有 `configure_limits` 保留与 `measured_ui` 陈旧 `output_directory` 兼容及停用恢复）。新增 `tests/test_v184.py`（5 项专项回归），全部关联回归测试、`bash -n BUILD_LINUX.sh` 与 `tools/check_contribution.py` 均验证通过。

## V183 DieShiftAnalyze & RealDataAnalyse 多实例并行防冲突与资源配额上限适配（支持 DieShiftWorkbench V40）

基于最新 `origin/main`（V182 `3d74066`，核验 `BEHIND=0`）同时对 `DieShiftAnalyze` 与 `RealDataAnalyse` 实施 4 项多实例并行隔离与资源配额适配改造：(1) 在 `RealDataAnalyse/storage.py`、`die_shift_studio/worker_health.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`、`sealed_oas.py`、`headless.py`、`main.py`、`gui.py` 与 `startup_config.py` 实现 `RDA_DISABLE_GLOBAL_QUEUE=1`、`--no-global-queue`、`no_global_queue` 与 `RDA_QUEUE_LOCK_DIR`，绕过机器级 `global-compute.lock`/`global-finalize.lock` 同时保留单任务 SQLite 租约锁与按入口隔离的 `<endpoint>.batch-run` 锁；(2) 在入口 `freeze_support()` 后与全部内部 `spawn` 进程池启动前清除 `PYINSTALLER_RESET_ENVIRONMENT`（仅外部独立后端/KLayout 通过 `clean_pyinstaller_env()` 按需回注），并通过 `pin_worker_blas_threads()` + `pickle` 延迟反序列化与 `--multiprocessing-fork` 前置兜底确保在 `numpy` 导入前固定 4 项 BLAS/OpenMP 线程数为 `1`；(3) 在 `resources.py`、`startup_config.py`、`die_shift_studio/gui.py`、`die_shift_studio/headless.py`、`measured_core.py`、`measured_ui.py`、`sealed_oas.py`、`rigid_backend.py`、`runner.py`、`layer_runner.py` 全链路统一接入 `PLP_WF_WORKERS`/`PLP_WF_MEMORY_LIMIT_GB` 与启动 JSON `workers`/`memory_mb` 配额；(4) 在 `RealDataAnalyse/gui.py` 隔离 `DIE_SHIFT_WORKBENCH=1` 全局 `QSettings`，在 `RealDataAnalyse/instances.py` 增加死 PID `endpoint-project-*.json` 自动清理防触达 256 文件上限，并为双软件无窗口默认日志附加 `_<pid>.log` 后缀。调用独立只读代码审计子代理（`Fast V183 Code Auditor`）审查全量 diff 并闭环修复全部 13 项问题（1 P0：`startup_config.py` `_coerce_bool` 改为 `_parse_bool`；7 P1：`die_shift_studio/gui.py:settings_changed()` 保留启动配额上限、`measured_workers`/`reconstruction_workers` 字节预封装先固定 BLAS 再反序列化 `numpy`、`LayerRunner` 补齐 `<endpoint>.batch-run` 入口锁、`compose_cblock` 透传 `no_global_queue`、`RealDataAnalyse/gui.py` 隔离 `backend/.../dir` 与 `table_frame` `QSettings`、`instances.py` 双检 `.startup` 租约防 TOCTOU + Win32 `OpenProcess` 回退 + `storage.is_lock_held` `PermissionError` fail-closed、`startup_config.py` 支持省略 `project` 的配额 JSON 与 `die_shift` `auto_open: false` 显式配额；5 P2：`RigidRunner`/`LayerRunner`/`Runner` 补齐 `workers`/`memory_mb` 严格校验、`example_headless_config()` `no_global_queue: None` 及 `_run_legacy_json` 透传 `--no-global-queue`、`measured_ui.py` `finalize_busy` 内存上限防膨胀、`die_shift_studio/headless.py` 支持隐式 `base_dir` `log_file`、`instances.py` 拒收 `bool` `process_created` 与兼容 UTF-8 BOM）。新增 `tests/test_v183.py`（9 项含全部 13 项审计回归），同步更新 `tests/test_v159.py` 与三份无窗口对接指南，全部关联回归测试、`bash -n BUILD_LINUX.sh` 与 `tools/check_contribution.py` 均验证通过。

## V182 DieShiftAnalyze 层叠用途全项多层合并与复杂多对多拓扑手动框选动区保真

基于最新 `origin/main`（V181 `13894be`，在独立工作目录检出避免干扰并列 RealDataAnalyse 窗口）完成全部 3 项用户需求：(1) 层叠表格全部用途支持同时设置多层并合并考虑——改造 `core.py`（`dedup_chip_borders` / `match_die_index` / 多 `封装边框` `union_all` / 多 `芯片边框` 合并去重）、`stack.py`（`(layer_num, role)` 分面、区间内同用途过孔合并、连续 `运动RDL` 隔离、双向跨空行接口推断、`_fixed_below` 止步于 `运动RDL` 与 `固定RDL` 块、`resolve_ownership` 优先 `MOVING` 叶节点）、`width_analysis.py`（同平面接触叠孔合并单墙）、`gui.py`（芯片数变化清理陈旧预演状态与标签防越界、`apply_automatic` 异常兜底）、`preview.py`、`fast_preview.py`、`region_export.py`、`reconstruction.py`、`ignored_motion.py`、`screening.py` 与 `project_reconcile.py`；(2) 复杂多对多过孔拓扑手动框选动区保真与最小微调——改造 `manual_regions.py`（局部端孔分类、带孔 `loop_cut` 识别与内孔/孔盘守卫、轻量法向步长与优先原框贴合）、`manual_spans.py`（二次分片活分支双缝+无死端桩门控）、`reconstruction_zones.py`（多分支精确贴合单路择优、精确子框 `cid` 排序、带路由穿越守卫的跨路自动动区抑制、`mirrored` 忽略 `floating_span`、`live_serial` 对 `auto_ignored` 框选重建真实路由）、`zone_limits.py`（精确手动选框最高优先、同源重叠去重与 `2%～10%` 极小单侧微调）、`branch_regions.py`（`keep_loop` 保护手动框）、`reconstruction.py`（`auto_ignored_boxed` 与 `_all_vias_by_target`）、`reconstruction_status.py` 与 `ignored_motion.py`。调用独立只读代码审计子代理（`V182 Code Auditor`）进行两轮全面对抗审计并闭环修复全部 17 项问题（第 1 轮 9 项：1 P0 / 4 P1 / 4 P2；第 2 轮 8 项：5 P1 / 3 P2）。新增 `tests/test_v182.py`（21 项专项、实图 `XD46_SC9211` 及两轮 17 项审计回归测试），关联回归测试与 `tools/check_contribution.py` 均验证通过。

## V181 RealDataAnalyse 无 TransInfo 多 Partition 仅统计良率与失效分布模式

基于最新 `origin/main`（V180 `10ddae3`，核验 `BEHIND=0`）完成用户需求——当输入量测信息无 `TransInfo` 相关信息、仅有数个 `Partition` 文件夹时，在启动计算前弹窗警告，选择继续后逐象限、逐封装计算以查看良率与失效分布，正常输出良率报表等已有信息且不输出正式图纸文件：(1) 在 `RealDataAnalyse/quadrants.py`、`projects.py`、`excel.py` 新增 `partitions_only` 发现与导入管线（`SH22_四象限验证` 无 `TransInfo.txt` 跨象限有效位识别达成 `TP=22808, FP=0, FN=0, TN=7720` 精确匹配）；(2) 在 `runner.py`、`layer_runner.py`、`rigid_backend.py`、`panel_reports.py`、`live_map.py` 实现全后端 `no_layout_output` 仅统计模式（零 `.oas`/`.gds` 落盘，完整输出良率报表 Excel、TXT Map、高清 Map 截图、实时 Map 与方案二补偿表，同步修复 `runner.py` 缺失 `BACKEND_DIE_SHIFT` 导入）；(3) 在 `gui.py` 与 `headless.py` 接入启动前警告弹窗（取消中止/继续计算）、琥珀色横幅、无图纸完成提示与无窗口 CLI 状态反馈。调用独立只读代码审计子代理（`Fast V181 Code Auditor`）审查全量 diff 并闭环修复全部 13 项问题（2 P0：阻断 `no_layout_output` 下 `_finalize_seal`/`_advance_join` 启动 `CBlockJoin` 并在收尾前 `_close_join`、`publish_reports_only` 及 `LayerRunner`/`RigidRunner` 在报告导出失败或取消时不误标 `completed`；6 P1：`LayerRunner` `finally:` 清理临时 `LayerCells`、`.xlsx` 浮点 `1.0`/`0.0` 成功标志兼容、`LiveMap` 屏蔽无 TransInfo 库全局理论坐标、有效位边界框免疫哨兵坐标、`_PartitionNotMatched` 防止吞掉越界/重名安全错误 + `inputs()` 大小写不敏感、优先复用机台 TXT Map `@@@` 掩膜；5 P2：清理无图纸模式残留 `layer_definition`/`marks` 日志与文案、仅输出已算象限 TXT Map、补齐 GUI/headless 统计文案与 `packages` 兜底、坏 CSV 诊断 + 冲突行排除 + `q > 4` 分区排布、跳过无图纸模式陈旧模板校验）。新增 `tests/test_v181.py`（11 项含全部审计闭环回归），全部 RealDataAnalyse 关联回归测试与 `tools/check_contribution.py` 均通过。

## V180 RealDataAnalyse 大板输出图纸深度压缩与 Cell 复用升级

基于最新 `origin/main`（V179 `52b34a9`，核验 `BEHIND=0`）完成全部 4 项大板输出图纸深度压缩与 Cell 复用需求：(1) 在 `RealDataAnalyse/boundary_optimizer.py` 将 `_optimize_arc()` 升级为双侧平衡半径（Minimax）重采样（含 $\sqrt{3}/2$ 端弦权重与整圆 Minimax 早退下界，保留严格 `<= tol_dbu`、绕向校验与内接防退化），在 `_optimize_general()` 增加少段数探测与有界弦中点法向半偏移；(2) 在 `result_geometry.py`、`ws_policy.py`、`backend_template.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py` 实现 `G_ORIGINAL` 共线点清理与边界优化（同层防碰触），并让方案三/方案一命中 `bypass_limits`（无 `rigid_base`）的封装统一复用单一共享 `G_ORIGINAL` `SREF`（零多边形膨胀、支持 100% 忽略重构零后端计算）；(3) 新增零 Qt 模块 `RealDataAnalyse/pose_bin.py`（已入 `tools/package_release.py` 白名单与 `RealDataAnalyse.spec` 隐藏导入），在 `runner.py`、`backend_template.py`、`storage.py`、`gui.py`、`headless.py` 打通可选「姿态量化分桶（Cell 复用）」（默认关闭，同桶仅提交后端计算 1 次并复用 `G_BIN_<hash>` 共享 Cell，`create_cells=False` 亦不展平，完整保留真实实测偏移、`bin_key`、压缩比及 ERROR/FAIL/留空/Spec-1/续算冻结）；(4) 在 `die_shift_studio/startup_config.py`、`gui.py`、`headless.py` 全通道打通工作台 `result_options`/`bypass_*`/`skip_drc_*`/`pose_bin_*` 启动配置透传并核验方案二+方案三级联 `RDA_LAYER_*` `SREF` 保真。调用独立只读代码审计子代理（`Fast V180 Code Auditor`）审查全量 diff 并闭环修复全部 8 项问题（2 P0：批次重试/恢复未封存待算计数改用与 `reset=True` 一致的过滤条件、100% 忽略重构面板通过 `merge_all_templates=True` 保留单模板；2 P1：`_advance_join` 改用逻辑封装数防单段多起 `CBlockJoin`、GUI 启动计算覆写对齐 `layer_definition` 工程作用域防 `explicit_disable`/缺失工程跨项目泄漏；4 P2：`optimize_ring` 整圆早退升级为 Minimax 步长 + `_eval_curve_cand` 固定首尾 `fallback_orig_idx`、GUI 续算冻结无条件复原禁用阈值、GUI/headless `prior_sealed` 计入本地忽略重构与分桶逻辑数、`startup_config` 收紧容差/拐角边界 + 显式 `result_options` 自动启 `compress_output` + `_one()` 剥离 `measured_max` + `LayerRunner` 提示）。新增 `tests/test_v180.py`（14 项含全部审计闭环回归），同步更新 `RealDataAnalyse/README.md` 与两份无窗口集成文档，全套 RealDataAnalyse 回归测试与 `tools/check_contribution.py` 全部通过。

## V179 RealDataAnalyse「实时Map显示」防顶出屏幕与无 Mark 信息安全跳过容错加固

基于最新 `origin/main`（V178 `4cad2b8`，核验 `BEHIND=0`）完成两项 RealDataAnalyse 修复：(1) 针对外部窗口抢占全屏或高 DPI 导致「实时Map显示」窗口顶端最小化/关闭按钮被顶出屏幕外的问题，在 `RealDataAnalyse/live_map.py` 与 `gui.py` 将 `LiveMapWindow` 改为独立顶层窗口（`parent=None, owner=self`）、按屏幕 `availableGeometry()` 自适应初始尺寸并收紧图例/标签最小宽度，新增 `compute_clamped_window_geometry()` 与 `titlebar_controls_visible_on_screens()` 在显示/激活/移动/缩放/分辨率变化与再次点击入口时自动钳制标题栏回工作区，并在工具栏右侧常驻「最小化」「关闭」按钮与 `Ctrl+W`/空选中 `Esc` 快捷键；(2) 针对无 Mark 相关文件信息须跳过添加 Mark 环节且绝不拒绝计算的要求，在 `mark_info.py`/`projects.py`/`gui.py`/`headless.py`/`backend_template.py`/`runner.py`/`layer_runner.py`/`rigid_backend.py` 实现全链路非致命 Mark 扫描、无 Mark 静默跳过（即便存在 `G_MARK` 图层定义）、异常回滚与空白/历史配置容错。调用独立只读代码审计子代理（`Fast V179 Code Auditor`）审查全量 diff 并闭环修复全部 8 项问题（0 P0；4 P1：`QScreen` 销毁 `RuntimeError` 防阻断关闭清理、上下堆叠屏与 L 型死区多屏标题栏可达性检测与拖拽保护、`runner.py` `rewrote_oas=False` 下提前记录 `mark_info` 告警 + `inject_g_mark_into_oas` 异常回滚、`headless.py` 兼容纯空格参数与历史浮点 `controls.mark_arc_points`；4 P2：未显示前 `_target_screen()` 优先 `owner.screen()`、`source_label` 限宽与 `LiveMapCanvas` 最小尺寸收敛、Windows 10/11 Aero Snap DWM 边距保真 + 退出特殊态异步二次复核 + 禁 `autoDefault`、`--action import` 持久化显式空 `marks: []`）。新增 `tests/test_v179.py`（8 项专项与全部 8 项审计回归测试），全套 20 个 RealDataAnalyse 回归测试套件（190 项）+ `test_v175`/`test_v170`（9 项）+ 审计后 58 项核心复测与 `tools/check_contribution.py` 全部通过。

## V178 RealDataAnalyse Mark 形状下拉/圆弧精度、独立 `G_MARK` 分级共享 Cell OAS 输出与工作台 `G_MARK` 图层名联动

基于最新 `origin/main`（V177 `85ab9e1`，核验 `BEHIND=0`）并对照本地 `DieShiftWorkbench/plp_workflow/layout_io.py` 图层定义数据结构，完成全部 3 项用户需求：(1) 将 Mark 表格「形状」列改为 3 选 1 下拉菜单（仅支持 `圆形`、`矩形`、`多边形`），`多边形` 的 `DX`/`DY` 严格对应大板 bbox 尺寸并保留解析顶点缩放，删除「重新解析Mark」右侧文字状态标签并新增默认 `128` 的「Mark圆弧精度」输入框（CLI 同步新增 `--mark-arc-points`）；(2) 新增零 Qt 的 `mark_info.inject_g_mark_into_oas()` 并经 `backend_template.merge_templates_into_oas(..., mark_injector=...)` 接入 `Runner`/`LayerRunner`/`RigidRunner`/`headless.py`，在展平、模板合并与图纸优化后输出独立总 Cell `G_MARK` 与按尺寸形状合并的共享子 Cell（位于单独新层）；(3) 在 `layer_def_common.py` 新增 `extract_mark_layer_from_layer_def()` 自动读取 `[0]DieShiftWorkbench` 图层定义中功能列为 `G_MARK` 的层名（通过重赋值 `out_lib.layer_names` 经 `gdstk` 与 `klayout.db` 实测回读 UTF-8 中文层名完全一致）。调用独立只读代码审计子代理（`Fast V178 Code Auditor`）审查全量 diff 并闭环修复全部 6 项问题（1 P0：恢复 `_BackendComboBox.findText()` 归属不误入 `_NoWheelComboBox`；2 P1：独立 `--action run` 通过 `marks_explicit`/`mark_arc_points_explicit` 避免覆写账本保存的 Mark/圆弧精度、加固显式层号与保留诊断层/异名空层冲突检测及补充模式全图 BFS 清理 `G_TPL*_G_MARK` 原地复用层号防漂移；3 P2：补齐 `RigidRunner` 与全后端全跳过 Mark 告警、鞋带零面积共线多边形拦截 + `tan(π/8)` 正八边形、CLI 拒绝非整数浮点 `mark_arc_points`）。新增 `tests/test_v178.py`（8 项专项、KLayout 真图回读与全部 6 项审计回归测试），全套 20 个 RealDataAnalyse 回归测试套件（164 项）与 `tools/check_contribution.py` 全部通过。

## V177 RealDataAnalyse Mark 信息自动解析/可编辑 6 列表格、实时 Map `F` 快捷键/微米坐标与「结束保存Map」高清终态截图

基于最新 `origin/main`（V176 `a07ec41`，核验 `BEHIND=0`）完成两项 RealDataAnalyse 用户需求：(1) 对照 `PGD181PQ0013`、`PGD181PQ0A12`、`Jobs/SH22_四象限验证` 真实扫描包与原图 DXF 完整逆向并验证 `Partition0..4_MoveMarkPos.csv`、`*_MarkPos.csv`、`TransInfo.txt`、`OrigTransInfo.txt` 与 `TransRecord.csv` 的大板 μm 坐标换算与 2 点闭合圆/矩形尺寸提取（误差 `0.00～0.16 μm`），新增零 Qt 模块 `RealDataAnalyse/mark_info.py`，在 `projects.py`/`measurements.py`/`gui.py`/`headless.py` 完成 Mark 信息自动补齐、侧车 CSV 隔离、6 列可编辑表格（最右侧新增 `DX (μm)` / `DY (μm)`）与「添加Mark」「删除选中Mark」「重新解析Mark」及项目持久化（严格遵守本轮仅展示与编辑、不绘制、不改动下游计算）；(2) 在 `RealDataAnalyse/live_map.py` 新增按 `F` 适应整版快捷键并将左下角指针实时位置改为 `μm` 保留 3 位小数；新增零 Qt NumPy+Pillow 高清渲染模块 `RealDataAnalyse/map_snapshot.py`（52,224 封装 `4060×4256` 实测 `0.70 s`，经视觉检视确认栅格、颜色与排版清晰无重叠），在 `gui.py`「线宽/线距卡控策略」右侧新增默认勾选的「结束保存Map」复选框，并在 `runner.py`/`layer_runner.py`/`rigid_backend.py`/`headless.py`/`tools/package_release.py`/`RealDataAnalyse.spec` 全链路接入。调用独立只读代码审计子代理（`Fast V177 Code Auditor`）审查全量变更并闭环修复全部 9 项问题（5 P1：Linux CJK 字体先于 DejaVu、UTF-16/NUL/异常 CSV 容错、`_find_csv_col` 排除 `DX`/`DY`/`Layer`/`Index`、`load_folder` 清理预 V177 已保存侧车、后置 `InterruptedError` 非致命保账本提交与禁用时归档旧 `*_Map.png`；4 P2：`-0.000` 归零、多分区 `OrigTransInfo` 保持 Partition 0 `Rotate`、窄高板字号/图例自适应防裁剪、空白 `add_mark_row` 不误置 `_marks_customized` 与 CLI 参数分组）。新增 `tests/test_v177.py`（9 项含实测解析、GUI 交互、52k 渲染、零 Qt 子进程与全部 9 项审计回归测试），全套 156 项 RealDataAnalyse 专项与回归测试及 `tools/check_contribution.py` 全部通过。

## V176 RealDataAnalyse 彻底修复未参与重构过孔/线路层空白缺失与 DieShiftWorkbench 图层定义全通道接入

基于最新 `origin/main`（V175 `23dd587`，核验 `BEHIND=0`）排查用户实测中「不参与重构的过孔和线路层结果空白，且工作台流程卡片尚未接入图层定义」的问题，定位双层根因：(1) 外部接入链路中 `[0]DieShiftWorkbench` 尚未把 `LAYER_DEF` 传入 `RealDataAnalyse`，且 `[方案三]DieWarpStudio`（`.dwarp.json`）及工作台初始工程不内嵌 `layer_definition`；(2) 即便存在 `layer_definition`，`RealDataAnalyse` 内部仍存在 6 处实战失效点（缺工作台 `PLP_WF_INPUT_DIR/layer_def` 与环境变量发现及持久化、默认展平+优化模式同列亚 DBU 抖动错配与非矩形质心偏移、任意命名模板子 Cell 毒化层检测、多顶层空 `tops[0]`、Stage-2 裁切源图缺少回退 `source_drawing`、以及混合展平+`G_NOMINAL` 漏放）。在 `RealDataAnalyse/layer_def_common.py`、`ws_policy.py`、`projects.py`、`gui.py`、`headless.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`、`die_shift_studio/startup_config.py` 及两份无窗口对接文档完成全链路修复，并调用独立只读代码审计子代理（`Fast V176 Code Auditor`）审查全量 diff，闭环修复全部 12 项问题（7 P1 / 5 P2，涵盖 `PLP_WF_JOB_DIR` fail-closed 防兄弟目录泄漏、`copy_inputs` 建目录与 `.layerdef.json` 复合后缀保真、GUI 任一编辑与刷新清 `_startup_layer_definition`、多候选目录 `mtime` +1 ms 同步与陈旧清单回写、`headless` 避免项目内文件幽灵复制与早持久化写入账本、`_has_geom_name` 非空判断、非空 `spatial_stack.spatial_layers` 及多顶层/备用源图闭环）。新增 `tests/test_v176.py`（9 项含真实二进制 `oas_stream.Store` + Stage 5 `result_geometry.rewrite` + Stage 6 `merge_templates_into_oas` 真图验证与全部 12 项审计回归测试），154 项全量专项与关联回归测试及 `tools/check_contribution.py` 全部通过。

## V175 修复从 DieShiftWorkbench 开启「错误自动关闭」联动启动 DieShiftAnalyze 无错仍自动退出

基于最新 `origin/main`（V174 `474731b`，于独立工作目录开发避免干扰并列窗口）对照 `[0]DieShiftWorkbench` `plp_workflow/adapters.py` 与 `runner.py` 逐链路定位 `DieShiftAnalyze` 在开启「错误自动关闭」联动启动后无错自动退出的根本原因：工作台监控 `startup_error_logs=("startup-error.log", "logs/native-fault.log")` 并在检测到新建/修改（即使 0 字节）0.8 s 后自动关闭窗口，而 `die_shift_studio/frozen_support.py:prepare_runtime()` 此前每次 Windows 启动都会无条件创建 0 字节 `logs/native-fault.log`；同步排查出 `DieShiftAnalyze` GUI 未清理历史残留终态 `status.json`、未用 `cfg.fatal_error` 门控、以及工作台空白/CLI 启动误读陈旧 EXE 同目录 `*.startup.json` 等隐患。在 `die_shift_studio/frozen_support.py`、`die_shift_studio/gui.py`、`die_shift_studio/headless.py`、`RealDataAnalyse/gui.py`、`RealDataAnalyse/main.py` 与 `tools/windows_acceptance.py` 完成全链路修复，并调用独立只读代码审计子代理（`V175 Code Auditor`）审查全量 diff，闭环修复全部 6 项问题（0 P0 / 2 P1 / 4 P2：工作台无 `PLP_WF_STARTUP_CONFIG` 全面隔离双软件陈旧同目录配置、恢复工作台 CLI `--project` 损坏工程沿用 `PLP_WF_AUTO_CLOSE_ON_ERROR=1`、`status.json` 原子写与 `state`/`status` 独立校验及 `prepare_runtime` 提前清理、Win32 `ctypes` `_pid_is_alive` 回退与 `faulthandler.enable` 防泄漏、多 TopCell 递归 `load_gds` 透传 `close_on_error`、`RealDataAnalyse/gui.py` 兜底致命分支状态写出）。新增 `tests/test_v175.py`，全部 65 项专项与关联回归测试及 `tools/check_contribution.py` 均验证通过。

## V174 修复从 DieShiftWorkbench 开启「错误自动关闭」联动启动 RealDataAnalyse 无错仍自动退出

针对用户反馈从 `[0]DieShiftWorkbench` 开启「错误自动关闭」联动启动后无错误也自动关闭的问题，结合工作台 `adapters.py`/`runner.py` 实际启动载荷与检测逻辑逐项复现并定位 5 处触发链路：交互式无测量表跳过误走 `_fail_auto()` 关窗、导入完成（`auto_compute_panel=false`）误写 `status.json` `state='success'` 触发工作台误关、工程已载入但可选后端联动失败或交互式预导入待调整误关、空白启动非致命配置警告误关、以及历史其他 PID 残留终态 `status.json` 被工作台误判；在 `die_shift_studio/startup_config.py` 新增 `fatal_error` 标志，在 `RealDataAnalyse/gui.py` 修复 `_clear_stale_workbench_status_file()`、`_run_post_open_automation(project_loaded=...)`、`open_folder` `connection_only_error`、`do_run()` 终态回报与 `apply_startup_config()` 判定；新增 `tests/test_v174.py` 覆盖全部 6 类交互式保活与无人值守真实错误自动关闭场景，89 项专项与关联回归测试及 `tools/check_contribution.py` 全部通过。

## V173 RealDataAnalyse 工作台 V30+ 协同协议加固、全后端外部输出目录贯通与 Linux ELF/GUI 完善

同步拉取远端最新 `origin/main`（V172 `df63c81`）并比对先前独立审计成果，在 100% 保留 V172 全部 `DieShiftAnalyze` 无窗口引擎、`BUILD_LINUX.sh` 与 Windows 兼容性的基础上，于新分支聚焦 **RealDataAnalyse** 与共享跨平台模块补齐全部 V30+ 协同与 Linux 边界修复：将 `RealDataAnalyse/headless.py` 进度行统一为 `[PROGRESS] N% | 描述`（同步更新两份无窗口对接指南与 `tests/test_v165.py`）、贯通全三大后端外部 `PLP_WF_OUTPUT_DIR` + `PLP_WF_JOB_NAME`（含 `Runner.cache` 隔离、`LayerRunner` 外部 `.oas` 支持、`out_root` 守卫与 `--save-project` 清单回退）、补齐 `worker_health.cleanup_temp_artifacts()` 作用域 `.tmp`/`.part` 清理与 `headless.py`/`gui.py` 信号/取消闭环、为 `RealDataAnalyse/gui.py` 增加工作台协同钩子与 Linux CJK 字体回退、在 `transport.py` 中通过 `_is_real_windows_pe()` 跳过真实 Windows PE 实现 `main.py` 回退并优先无后缀 ELF、在 `startup_config.py` 中实现畸形 JSON 早退保留环境变量协同字段与 `log_file`/`PLP_WF_AUTO_CLOSE_ON_FINISH` 支持，并补齐 `RealDataAnalyse.spec` 动态模块隐藏导入与 `LicenseManager/LicenseManager.spec` Linux 支持。新增 `tests/test_v173.py`（8 项专项测试），全部 183 项回归测试（`test_v173` 8 项 + `test_v172` 12 项 + RealDataAnalyse 124 项 + DieShiftAnalyze 39 项）、`bash -n BUILD_LINUX.sh` 与 `tools/check_contribution.py` 全部通过。

## V172 完整 Linux 兼容适配、离线一键 Linux 打包脚本与 DieShiftWorkbench V30+ 无图形界面协同协议

基于最新 `origin/main`（V171 `fb5126d`，于独立工作目录开发避免干扰并列窗口）完成全部 4 大类 Linux 兼容与 DieShiftWorkbench V30+ 联动需求：更新 `Die_Shift_Analyze.spec` 与 `RealDataAnalyse/RealDataAnalyse.spec` 跨平台支持 Linux 单文件 ELF（同前缀带版本号、`icon=None`、`console=True`、`chmod +x`；Windows 100% 不变），新增纯 LF 可执行离线打包脚本 `BUILD_LINUX.sh` 并纳入 `.gitattributes` 与 `tools/package_release.py`（ZIP 保留 `0o100755` 权限）；在 `worker_health.py` 新增 `clean_pyinstaller_env()` 并在 `native_backend.py`/`ipc_client.py`/`launch_source.py`/`license_core.py`/`style.py`/`gui.py`/`RealDataAnalyse/transport.py` 全链路隔离 Windows 专属 API、补齐 Linux 字体回退、清洗 `LD_LIBRARY_PATH`/`_PYI_*` 与父工作台环境变量、支持跨平台 Linux ELF 自动发现与 `+x` 赋权；新增零 Qt 模块 `die_shift_studio/headless.py` 并更新双软件 `main.py`、`startup_config.py`、`gui.py` 与 `RealDataAnalyse/headless.py`/`runner.py` 完整落地无 `DISPLAY` 自动零 Qt 无窗口运行、UTF-8 控制台安全日志、`status_file`/`result_file`/`cancel_file`/`auto_start`/`auto_close_on_error`、`PLP_WF_*` 协同字段及 `SIGTERM`/`SIGINT` 安全收尾。调用独立只读代码审计子代理（`V172 Code Auditor`）审查全量变更并闭环修复全部 15 项问题（3 P0 / 8 P1 / 4 P2，涵盖 CLI `--project` 严格优先防回退、`Die_Shift_Analyze.spec` `exe_name=` 字面兼容、`startup_config` 4 处错误早期返回保留 `**wf_common`、隐式启动 JSON 防跨工程图层覆写泄漏、环境配置 `headless=false` 防跌落、`main.py` 统一异常兜底与防 `MessageBoxW`、`headless.py` `--help`/分节解析/严格配置校验、`Runner.managed_output` 防误归档外部 `PLP_WF_OUTPUT_DIR`、原生 ELF 跨版本与跨目录优先于 Windows PE 并剥离父工作台变量、`BUILD_LINUX.sh` 正则 + ELF 魔数防误删、`gui.py` `auto_close_on_error` 全路径闭环与 `WA_DeleteOnClose` 竞态修复及 `dependencies.py` Linux `gdstk` 版本兼容），新增 `tests/test_v172.py`（12 项专项、真实零 Qt 无 DISPLAY 子进程与审计回归测试），全部 73 项回归测试、`bash -n BUILD_LINUX.sh`、`python3 -m die_shift_studio.dependencies` 与 `tools/check_contribution.py` 均验证通过。

## V171 RealDataAnalyse 图层定义全量过孔/线路层自动入 `G_COMMON`、实时 Map 小缩放显示优化与有量测原位/无量测对齐恢复

基于最新 `origin/main`（V170 `71847e5`，核验 `BEHIND=0`）完成全部 3 项 RealDataAnalyse 用户需求：(1) 新增 `RealDataAnalyse/layer_def_common.py`（已入 `tools/package_release.py` 白名单）并全链路接入 `startup_config.py`、`ws_policy.py`、`backend_template.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`、`gui.py`、`headless.py`、`main.py` 及两份无窗口集成文档，支持 `DieShiftWorkbench`「图层定义 → RealDataAnalyse」通过 `RealDataAnalyse.startup.json`（`layer_definition`/`layer_definition_file`）、`--layer-definition`、`*.layerdef.json` 自动发现及工程 JSON 内嵌解析，保证最终 OAS 的 `G_COMMON` 与 `G_ORIGINAL` 包含图层定义中全部过孔与线路层（含 `reconstruct="不参与"` 层）；(2) 重构 `RealDataAnalyse/live_map.py` 小缩放光栅化与三级 HiDPI 自适应渲染，彻底根治缩小后深蓝边框吞噬 PASS/ERROR/FAIL 颜色的问题；(3) 经对 `CPGD181PQ0A12` 全板实测核验并与用户确认，回退 V169 改写有量测封装坐标的行为（`ALIGN_VERSION = 4`），100% 保持有量测封装原实测坐标不变、仅将无量测 `G_ORIGINAL` 按 V168 物理网格/形变平移模型对齐，并自动无损自愈未开始的 V169 任务库。调用独立只读代码审计子代理（`Fast V171 Code Auditor`）全面审查并闭环修复全部 5 项 P1（跨工程 `layer_definition` 防泄漏、方案二保留 FAIL 封装不漏 `G_COMMON`、多段降级 `level=1` 自动 `force_rewrite`、`startup_config` 相对工程路径与缺失/非法告警及 `die_shift` 透传、`live_map` 大框分流切片防性能悬崖）与全部相关 P2 细节，新增 `tests/test_v171.py`（13 项全链路、像素配色与审计回归测试）并更新 `tests/test_v168.py`/`tests/test_v169.py`，139 项回归测试（112 项 RealDataAnalyse + 5 项 V170 + 13 项 V166 + 9 项 V153）与 `tools/check_contribution.py` 全部通过。

## V170 DieShiftAnalyze 工作流联动自动切换左侧「工艺」菜单与默认偏移/旋转参数更新

基于最新 `origin/main`（V169 `2c4f6cd`，于独立工作目录开发避免干扰并列 RealDataAnalyse 窗口）完成全部 4 项用户需求：在 `die_shift_studio/startup_config.py` 扩展 `_INITIAL_TAB_ALIASES` 并抽出 `normalize_initial_tab()`；在 `die_shift_studio/gui.py` 为 `MainWindow` 增加 `ipc_endpoint` 参数、`shift_index`/`settings_index`/`output_index` 与 `apply_initial_tab()`，在初始化及 `apply_startup_config()` 后按配置或 `PLP_WF_INITIAL_TAB` 自动切换左侧「工艺」标签页（独立启动默认保持「偏移」，量测/IPC 后台模式严格跳过）；在 `die_shift_studio/core.py` 将 `Parameters` 默认 `single_bound_x_um`/`single_bound_y_um`/`multi_bound_x_um`/`multi_bound_y_um` 统一设为 `15.0`、`bound_angle_deg` 保持 `1.0`（保留已有工程原值）。调用独立只读代码审计子代理（`V170 Code Auditor`）审查全量 diff 并闭环修复全部 3 项问题（P1：`tests/test_v8.py` 显式传 `25/35` 解除对旧隐式默认值的耦合；P2：统一 `apply_startup_config()` 对 `remote_locked`/`requested_measured`/`requested_ipc_endpoint` 的后台门控并补齐 `PLP_WF_STARTUP_CONFIG`、分节 `null` 清空、跨软件共享配置、`settings`/`output` 标签、新图 `per_die_table` 与非字符串告警覆盖），新增 `tests/test_v170.py`，65 项单元/GUI 回归测试与 `tools/check_contribution.py` 全部通过。

## V169 RealDataAnalyse 默认严格按理论坐标 Excel（`PKG_Coords`）摆放全部封装

基于最新 `origin/main`（V168 `2163322`，核验 `BEHIND=0`）响应用户对 V168 交界约 `1 μm` 错位的反馈及「默认严格以图纸拆分输出的坐标 Excel 进行摆放」要求：定位 V168 残留 `~1 μm` 源于大板 EMC 缩水使机台实测网格步距（`1749.3 × 2503.8 μm`）小于封装本体尺寸（`1750.0 × 2505.0 μm`），导致有/无量测交界处必然重叠 `0.6～1.5 μm`；在 `theory_coords.py`（`ALIGN_VERSION=3`、`strict_theory_coords` 默认模式、保留 `measured_position_um` 与内部 `dies` 偏移、清空/换表无损还原、补充模式禁改、预 V169 中途续算安全回退 `warped_fallback`）、`excel.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`、`live_map.py` 与 `gui.py` 完成全链路升级。在真实 `CPGD181PQ0A12` 全板（52,224 封装，39,640 有量测 + 12,584 无量测，1,648 处交界）与局部 OAS 拼版实测验证，全板与 `PKG_Coords.xlsx` 最大偏差及全部拼缝误差均为 **`0.000000 μm`**。调用独立只读代码审计子代理（`Fast V169 Code Auditor`）审查全量变更并闭环修复全部 6 项问题（2 P1：`_parse_xy_pair` 拦截异常/`bool`/非有限值/`-0.0` 及零匹配中途续算误判守卫；4 P2：`LiveMap` 换表未匹配预览与 SQLite 降级、补充模式预览一致性、`_extract_unmeasured_board_sites` 坐标系一致校验、`_stored_needs_realign`/`_load_records_from_ledger`/`format_alignment_note`/`rigid_backend` 防御细节），新增 `tests/test_v169.py`（9 项专项与审计回归测试），全部 11 个测试套件（88 项测试）与 `tools/check_contribution.py` 均验证通过。

## V168 RealDataAnalyse 有/无量测封装大板坐标系对齐修复与停止输出 `*_ERROR.xlsx`

基于最新 `origin/main`（V167 `15650f1`，核验 `BEHIND=0`）完成两项用户需求：(1) 针对 `CPGD181PQ0A12` 原图 DXF 与四象限实测扫描包精确定位 `ΔX=+61.374 μm / ΔY=-85.821 μm` 错位根因——确认 `MapSplitStudio` 输出的 `PKG_Coords.xlsx` 严格对齐 CAD DXF（`0.0000 μm`），错位来自解键合大板真实 EMC 缩水与非线性翘曲（`-137～-401 ppm`）导致实测封装位于机台实测坐标系而无量测 `G_ORIGINAL` 仍用未形变 CAD 坐标；在 `quadrants.py`、`theory_coords.py`、`live_map.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py` 落地三级坐标对齐与旧库无缝升级，真实 `CPGD181` 52,224 封装 1,648 处有/无量测交界步距连续性误差降至 `0.100 / 0.000 μm`（无 `board_sites` 仅二阶曲面拟合最大偏差 `0.071 μm`）；(2) 全后端及无窗口 CLI 停止自动输出 `*_ERROR.xlsx`（保留良率报表 Excel、芯片失效 TXT Map 与方案二补偿 Excel，历史残留旧 `*_ERROR.xlsx` 自动归档）。调用独立只读代码审计子代理（`Fast V168 Code Auditor`）审查全量变更并闭环修复全部 10 项问题（4 P1 / 6 P2：同掩膜 RMS 公平比较与 IRLS 掩膜复位、退化象限回退全局模型、补全 3 份旧测试、自定义目录归档旧 `*_ERROR.xlsx` 与清空陈旧 `publish.error_excel`、成对中位差去 `board_size_um` 依赖、`n=1` 禁平移/纯弯翘放行/四角雅可比守卫、空 `theory_packages` 回退重载、`LiveMap` SQLite 容错、`_finalize_seal` 阶段号保稳与 `gui.py` `_sealed_packages` 同步及文档/测试补全），新增 `tests/test_v168.py`（8 项专项与审计回归），全部 10 个测试套件（79 项测试）与 `tools/check_contribution.py` 均验证通过。

## V167 RealDataAnalyse 整体工程内容加权进度条与可选界面严格按需惰性运算

基于最新 `origin/main`（V166 `da7cc43`，核验 `BEHIND=0`）完成全部 2 项用户需求：新增共享零 Qt 模块 `RealDataAnalyse/progress_model.py` 并全链路接入 `gui.py`、`headless.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py` 与 `tools/package_release.py`，按全部工程内容实际占比（大板批量计算+封存占 92%～93%）连续驱动图形进度条（1 位小数平滑百分比）与无窗口 CLI 进度，彻底根治多段首段封存即跳 80% 并冻结的问题；重构「实时Map显示」与主窗口任务表为严格按需惰性计算（未打开实时 Map 时三大后端跳过派发期 `state='running'` SQLite 同步写，中途打开上升沿即时回填，最小化即停轮询并关库，关闭及按 `Esc` 彻底释放内存缓存；任务表空闲态零文件句柄签名防 Windows 锁，运行期 `PRAGMA data_version` 变更驱动+节流）。调用独立只读代码审计子代理（`Fast V167 Code Auditor`）审查全量变更并闭环修复全部 8 项问题（含 `GlobalRunQueue` 无阶段号提示防误跳 99%、方案二重算清零防锁死 94%/99%、`headless.py` 续算 `stage_index=1` 权重防污染、Windows 空闲零句柄防锁、上升沿回填在途封装、`QDialog.reject()` `Esc` 释放内存与重开兼容及 `ProgressBar.begin()` 复位），新增 `tests/test_v167.py`，全部关联回归套件与 `tools/check_contribution.py` 均验证通过。

## V166 DieShiftAnalyze 启动配置原生支持 DieShiftWorkbench「图层定义」卡片

基于最新 `origin/main`（V165 `3561bbc`，于独立工作目录开发避免干扰并列 RealDataAnalyse 窗口）完成全部 3 项用户需求：在 `die_shift_studio/startup_config.py`、`die_shift_studio/project.py` 与 `die_shift_studio/gui.py` 为 `Die_Shift_Analyze.startup.json`（及 `startup_config.json` / `PLP_WF_STARTUP_CONFIG`）新增 `roles`、`layer_order`、`visibility`、`layer_exports`、`layer_compensation` 与 `layer_definition` 原生解析、自动覆写层叠配置表及工程保存留存支持，并保持缺省时 100% 向后兼容。调用独立只读代码审计子代理（`V166 Code Auditor`）进行全量对抗审查并闭环修复全部 11 项问题（1 P0：`--measured-output`/`--ipc-endpoint` 保留 CLI `--project` 加载；6 P1：`auto_open=false` 提前提取 `raw_project` 防跨工程泄漏、CLI 目录/图纸路径解析、角色/层序变更清旧 `partition_snapshot`/`saved_results` 与 `reconcile` 对齐防护、未对齐 GDS 变更防覆写原工程、`refresh_jobs()` 前置武装 2 s 自动保存、新图 RDL 恢复默认 `+1.5 μm` 与显式 `0.0` 生效；4 P2：空映射/列表规范化、拒绝非有限浮点 `layer_definition`、`load_gds(quiet_error=True)` 静默告警防弹窗及 `orig_roles`/重复键/`allow_pending`/CLI 告警细节），新增 `tests/test_v166.py`（13 项单元、GUI 集成与审计回归测试），45 项关联与回归测试（V149/V153/V157/V159/V160/V165/V166）及 `tools/check_contribution.py` 全部通过。

## V165 RealDataAnalyse 完全无窗口模式（Headless CLI）与 AI 对接文档

基于最新 `origin/main`（V164 `70e6434`，核验 `BEHIND=0`）完成全部无窗口 CLI 启动运行与 AI 集成文档需求：新增 `RealDataAnalyse/headless.py`、改造 `RealDataAnalyse/main.py`、扩展 `die_shift_studio/startup_config.py` 与 `RealDataAnalyse/transport.py` 并更新 `RealDataAnalyse/RealDataAnalyse.spec` 与 `tools/package_release.py`，落地严格零 PyQt 导入、零窗口、零 Windows `MessageBoxW` 的命令行控制与四路实时反馈体系（`stdout` `text`/`jsonl`、单文件 `--log`、原子 `--status-file`、原子 `--result`、确定性退出码 `0/1/2/130`、无锁信号与 `--cancel-file` 协作停止、`--resume` 自动续算与三后端全覆盖）；同步在 `RealDataAnalyse/HEADLESS_INTEGRATION_GUIDE.md`、`docs/REALDATA_HEADLESS_INTEGRATION.md` 与本地工作区根目录 `REALDATA_HEADLESS_INTEGRATION_GUIDE.md` 输出完整对接 MD 文档。调用独立只读代码审计子代理（`Fast V165 Code Auditor`）审查全量变更并闭环修复全部 17 项问题（含 `startup_config` 早期返回丢 `headless`、`main.py` `MessageBoxW` 兜底、`--keep-backends` 解除 `atexit`、`--dump-config` `null` 继承语义、无锁信号处理器、早期配置校验落盘、`status.json` 保留中断指标、`--resume` 发现时间戳未完成库、Workbench 别名及 `--action run` 冻结恢复），新增 `tests/test_v165.py`（含拦截 `PyQt5`/`PyQt6`/`RealDataAnalyse.gui` 的真实子进程零 Qt 实测与全量审计回归），全部关联测试套件与 `tools/check_contribution.py` 均验证通过。

## V164 RealDataAnalyse 芯片理论位置坐标 Excel（无量测位原图 Cell 摆放）与「实时Map显示」交互窗口

基于最新 `origin/main`（V163 `cea30e0`，同步核验 `BEHIND=0`）并对照本地 `[5]MapSplitStudio` 源码及 `INTEGRATION_GUIDE.md` 契约完成全部 3 项用户需求：新增 `RealDataAnalyse/theory_coords.py`（`MapSplitStudio` `PKG_Coords` 识别、校验、零 `scipy` 依赖 `O(N)` 空间匹配与 SQLite 账本持久化），全链路接入 `measurements.py`、`projects.py`、`excel.py`、`backend_template.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`、`gui.py` 与 `tools/package_release.py`，使无量测理论封装位在最终 OAS 精确坐标自动摆放唯一共享未偏移原始封装 Cell（`G_ORIGINAL`）；新增 `RealDataAnalyse/live_map.py` 并在「任务运行」页「安全停止」右侧新增始终可用的「实时Map显示」按钮，弹出独立非模态窗口实时绘制全板理论封装空心框、有量测边框色、未处理/处理中/已完成填充图案、XY 坐标轴、`PASS`/`ERROR`/`FAIL` 实时着色及点选右上角状态与问题统计 HUD。调用独立只读代码审计子代理（`Fast V164 Code Auditor`）审查全量变更并闭环修复全部 8 项问题（1 P0 损坏/锁定 Excel 异常崩溃防护、4 P1 含 52k 封装 SQL 侧轮询/高密光栅化与拖拽优化、`PRAGMA data_version` 规避 Windows WAL 停滞、续算配置防预写账本与显式清空同步、`LayerRunner`/`RigidRunner` 批刷与中止复位 `running` 状态，以及 3 P2 首开布局缩放/切板清选框/替换文件发现回退/`RigidRunner` 统计与 `top_cell`），新增 `tests/test_v164.py`（11 项全链路与审计回归测试），V158–V164 81 项单元测试与 `tools/check_contribution.py` 全部通过。

## V163 修复 RealDataAnalyse 联动 DieWarpStudio 15 秒预热超时、陈旧取消标记与二级 `list index out of range` 崩溃

基于最新 `origin/main`（V162 `e5d667c`）复现并根治 RealDataAnalyse 联动 `DieWarpStudio V35` 报错：`13:42:37 -> 13:42:52` 精确 15 秒 `TimeoutError: IPC reply timed out` 与随后的 `IndexError: list index out of range`。定位完整因果链：(1) `DieWarpStudio` 同步 `_batch_begin()`（V35 新增紧间距加密节点叠加补偿/WKB/模型序列化/多进程池拉起与 `_get_warp_plan`）在大板上可超过 RealDataAnalyse 硬编码 15 秒客户端 `Transport.timeout`；(2) 超时触发 `compute.cancel` 后 `DieWarpStudio` 的 `cancel_event` 保持置位直至下次 `batch.begin`，导致重试调用 `session.prepare` 立即返回 `status='cancelled', error=None`，触发 `Runner._error_brief()` 的 `"".splitlines()[0]` 抛出 `IndexError: list index out of range`。在 `transport.py`、`runner.py`、`instances.py`、`gui.py` 完成全链路修复并新增 `tests/test_v163.py`（4 项专项回归，含真实 `local_ipc.Server` 慢 `batch.begin`、长超时 `stop` 响应及连接真实 `DieWarpStudio V35` 取消恢复实测），全部关联回归测试（84+ 项）与 `tools/check_contribution.py` 均验证通过。

## V162 RealDataAnalyse 单面良率报表 Excel、芯片失效检查 TXT Map 与最终图纸输出/优化深度提速

基于最新 `origin/main`（V161 `df4107d`，全程同步确认 `BEHIND=0`）完成全部 3 项用户需求：对照用户随附模板（`DSM良率与map模板2.xlsx` 与 `map及良率报表.zip`）新增 `RealDataAnalyse/panel_reports.py` 并全链路接入 `ws_policy.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py` 与 `tools/package_release.py`，在大板 OAS 输出完成的同一 `Output/` 目录自动输出单面良率报表 Excel 与芯片失效检查 TXT Map（严格单面隔离、缺失元数据留空、零冗余 DRC 复算）；深度定位并优化最终图纸输出与图形优化/压缩瓶颈（`boundary_optimizer.py` C++ GEOS RDP 9.0× 提速与标量混合优化、`result_geometry.py` 连通分量变更边包围盒 + DBU 整数缓存 + 4 级渐进预筛 + 批量展平、`backend_template.py` 批量 `flatten_packages`、`runner.py` 阶段 6/7 消除双重高压缩），实测真实 16 封装变形 `sh22_quadrants.gds` 整理重写提速 **7.7×～8.8×**（`45.533 s → 5.167 s～5.908 s`，体积 `566.3 KB → 548.8 KB`），64 封装重叠版图提速 **17.7×**（`2.812 s → 0.159 s`），512 封装批量展平仅 **`7.7 ms`**。调用独立只读代码审计子代理（`Fast V161 Code Auditor`）审查全量变更并闭环修复全部 8 项问题（0 P0 / 4 P1 / 4 P2），新增 `tests/test_v162.py`（9 项专项、模板保真、性能与审计回归测试）并同步更新 6 份校验 `Output/` 目录产物的既有测试，全部核心回归测试与 `tools/check_contribution.py` 均验证通过。

## V161 DieShiftAnalyze 动静区 DXF 多芯片复杂拓扑归类修复与 DIE1/DIE2…、_A_1/_A_2… 分层输出

基于最新 `origin/main`（V160 `e80e714`，于独立工作目录开发避免干扰并列 RealDataAnalyse 窗口）完成全部 2 项用户需求：复现 `Jobs/SH22` 13 个跨芯片固定 RDL 图形中 7 个 DIE2 运动端被误归类至 `L2_D0_B` 的根因，并在 `branch_regions.py`、`reconstruction.py`、`region_abc.py`、`region_export.py` 完成全拓扑完备归类与四级覆写优先级重构（`SH22` 误分类由 7/13 降至 0/13，且 `statistics_only=True` 保持零额外开销）；在 `region_contract.py`、`region_export.py`、`region_import.py`、`dxf_input.py`、`drawing_input.py`、`dxf_controls.py`、`export_ui.py` 落地芯片边框拆分 `DIE1`/`DIE2`/`DIE3`… 与固定 RDL 运动侧按芯片分后缀 `xxx_A_1`/`xxx_A_2`/`xxx_A_3`…（支持双位数、正负补偿、局部导出保号与历史 V160 `DIE_REF`/`xxx_A` 向后兼容）。调用独立只读代码审计子代理（`V161 Code Auditor`）进行全量对抗审查并闭环修复全部 15 项问题（1 P0 / 8 P1 / 6 P2，涵盖 3-DIE 2-cut ABC 互不重叠 `local_source`、非原地拷贝防 `geometry_pool` 污染、跨 Voronoi 接缝断片归属、四级覆写优先级、`box_invalid` 防泄漏、含芯片号 `outline_id`、`read_domains` 缺 `_C` 拦截、`configure_portable` 恢复 `endpoint_overrides`、`METAL_A_1`/`METAL_A_2` 防误并及热路径性能优化），新增 `tests/test_v161.py`（14 项专项、实测与审计回归测试），同步更新 9 份断言旧层名的既有测试，全部回归测试与 `tools/check_contribution.py` 均验证通过。

## V160 DieShiftAnalyze 动静区 DXF 导出修复、改图增量保留动静区、重构提速与移除全部显卡/CUDA 加速

基于最新 `origin/main`（V159 `72d4b37`，于独立工作目录开发避免干扰并列 RealDataAnalyse 窗口）完成全部 5 项用户需求：复现并根治用户 `REBUG.zip`（`gd55v1222`）动静区 DXF 导出 `NoneType.geom_type` 崩溃及含圆角细边 ABC 回读失配；在 `project_reconcile.py` 与 `gui.py` 实现两阶段按图增量对齐与局部动静区恢复（`figure_geometry_hashes` + `partition_snapshot` + 局部 `vias_by_target` 求解，保留未变与可还原图形的动静区，仅重生确实无法还原的修改图形，`gd55v1222` 全图乱序重排仅 `0.71 s`）；优化 `reconstruction_route.py`（O(V) `_fast_single_split`、`shapely.prepare` + KDTree + 欧氏 A* `trace`、单段宽度批算）与 `reconstruction.py`（冻结查找表恢复 `_try_fixed_plan` 并补齐 `deleted_set` 校验、多路由早停）；彻底删除全部显卡/CUDA 加速文件、运行时、内核、PTX、UI 选项、`--gpu-info` 与测试/CI 引用，同时在 `ViewSettings.from_dict()` 保持旧版 `"acceleration": "cuda"` 工程无缝打开。调用独立只读代码审计子代理（`V160 Code Auditor`）进行初审与复核两轮审查并闭环修复全部 16 项问题（初审 12 项 + 复核 4 项），新增 `tests/test_v160.py`（18 项专项与审计回归测试），通过 105 项单元回归、`tests/gui_branch_integration.py`、`gd55v1222` 实测导出/回读/乱序核验及 `tools/check_contribution.py`。

## V159 RealDataAnalyse 联动 DieShiftWorkbench V17 启动自动化与会话级并行资源调度

基于最新 `origin/main`（V158 `8a79e5a`，并对照 `PLP_Workflow_Workbench/plp_workflow/adapters.py` V17 协议）完成全部 3 项需求：扩展 `die_shift_studio/startup_config.py` 支持 `auto_create_task`、`auto_compute_panel`、`auto_close_on_finish`、`workers`、`memory_mb` 及 `PLP_WF_AUTO_CREATE_TASK` / `PLP_WF_AUTO_COMPUTE_PANEL` / `PLP_WF_WORKERS` / `PLP_WF_MEMORY_LIMIT_GB` 兜底与越界安全回退；在 `RealDataAnalyse/gui.py` 实现线程安全的 `open_folder()` → `do_import()` → `do_run()` 自动衔接、会话级资源上限隔离、无人值守抑制阻塞完成弹窗及完成后干净退出（异常保留窗口）。调用独立只读代码审计子代理（`Fast V159 Code Auditor`）审查全量 diff 并闭环修复全部 7 项问题，新增 `tests/test_v159.py`（14 项专项与审计回归测试），通过 `tools/check_contribution.py` 及 18 组 185 项全套回归测试。

## V158 RealDataAnalyse 全后端通用「线宽/线距卡控策略」、超规格1共享原始图形填充与零重复计数/零重复DRC

基于最新 `origin/main`（V157 `a8f07d5`）完成全部用户需求：在「忽略DRC」行正下方新增全后端通用「线宽/线距卡控策略」复选框及参数行（`应对策略`：`无` / `超出规格1自动填充原始图形`、2 位小数 `线宽`/`线距` 与按策略自动显隐的 `规格1 线宽`/`规格1 线距`）；启用超规格1策略时进度条在 `FAIL` 后实时显示 `超规格1 <N>`；落地严格零重复计数的 `ERROR`/`FAIL`/`超规格1` 语义（与 `筛选ERROR`/`筛选FAIL` 及 `*_ERROR.xlsx` 一致）；超规格1封装抛弃重构结果与诊断标记并全部复用唯一共享 `G_ORIGINAL` Cell（遵循工程导出层与图层补偿，三后端与展平/建 Cell 均精确对齐，且不被「不输出失效封装」留空）；严控重复 DRC 计算（方案一直用回执 W/S 零复算，方案二复用回执或隔离 `_source_ws` `O(1)` 复用，方案三合入既有单遍扫描并在 `无` 策略跳过阶段 6 重写）。调用独立只读代码审计子代理（`Fast V158 Code Auditor`）审查全量 diff 并闭环修复全部 7 项问题（5 高危 / 2 中危），新增 `tests/test_v158.py`（11 项专项与审计回归测试），通过 `tools/check_contribution.py` 及全部回归测试。

## V157 RealDataAnalyse 方案一兄弟目录发现、工作台启动配置与默认任务页联动及三后端隐藏/后台启动

基于最新 `origin/main`（V156 `062543d`，对照 `PLP_Workflow_Workbench/plp_workflow/adapters.py`、`DieShiftMethod2` 与 `DieWarpStudio` 启动入口）完成全部 4 项用户需求：为 `resolve_app(BACKEND_DIE_SHIFT)` 补齐 `DieShiftAnalyze(/dist)` 同级/兄弟目录探测与 `DieShiftAnalyze*.exe` 数值排序，兼容工作台 `RealDataAnalyse.startup.json` `"backend_dirs"` 与 `PLP_WF_BACKEND_DIR_*`（保留有效手动 `QSettings` 目录）；扩展 `startup_config.py` 与 `RealDataAnalyse/gui.py` 在 `auto_open=False` 空白启动与带工程启动下均零警告透传 `initial_tab`/`backend_dirs` 并默认进入「任务运行」页；落地三大计算后端联动无打扰后台启动（方案一真隐藏无窗口运行且优雅退出、方案二原生无界面 + `SW_HIDE`、方案三及旧版 EXE 在非 Windows `offscreen` 而在 Windows 以 `SW_SHOWMINNOACTIVE` + 私有强类型 `WinDLL('user32')` 压至 `HWND_BOTTOM`）。调用独立只读代码审计子代理（`Fast V157 Code Auditor`）审查并闭环修复全部 8 项问题（3 高危 / 3 中危 / 2 低危），新增 `tests/test_v157.py`（8 项专项与实进程隐藏启动测试），通过 `tools/check_contribution.py` 及 16 组 160 项回归测试。

## V156 RealDataAnalyse 方案二建 Cell 与紧凑编码、删除计划任务、后端启停加载遮罩、补充模式多余 Excel 自动去重与 Workbench 默认任务页

基于最新 `origin/main`（V155 `db2b948`，并核对 `DieShiftMethod2` `layer_cells.py` 与 `PLP_Workflow_Workbench` `adapters.py` 启动环境变量）完成全部 5 项用户需求：方案二开放「结果自动建Cell」（默认不勾选，递归溶解 2 级封装 Cell 保留 `G_L*`）与「紧凑编码」（默认勾选、等级 6）并删除 `native_output_label`；彻底删除计划任务模块、按钮、CLI 与测试；新增后端启停/关停圆圈旋转加载动画并锁定参数修改；实现补充模式多余补偿/错误 Excel 自动识别取消勾选；支持经由 `DieShiftWorkbench` 启动默认进入「任务运行」标签页。调用独立只读代码审计子代理（`Fast V156 Code Auditor`）审查全量变更并闭环修复全部 7 项缺陷（3 P1 / 4 P2），新增 `tests/test_v156.py`（5 项专项测试），通过 `tools/check_contribution.py` 及 178 项全套回归测试。

## V155 RealDataAnalyse 支持方案二打包程序 `DieShiftMethod_V*.exe` 自动发现、联动运行与 `.dmethod.json` 项目兼容

基于最新 `origin/main`（V154 `bcf95ae`，对照 `DieShiftMethod2` V6/V7 `DieShiftMethod.spec`、`main.py` 及 `gds_analysis/__init__.py`）落地 `[方案二]DieShiftMethod` 打包产物 `DieShiftMethod_V*.exe` 的完整自动发现、版本排序、直接联动启动、界面文件名展示与 `.dmethod.json` / `mode='multi'` 项目兼容支持；新增 `tests/test_v155.py`（5 项专项测试，含面向真实 `DieShiftMethod2/RE_gds_analysis/main.py` IPC 入口的握手与零残留退出实测），并通过 `tools/check_contribution.py` 及全套关联回归验证。

## V154 RealDataAnalyse 方案一/二/三后端命名、补充运行模式（含方案二→方案三刚体基准 IPC）、多模板合并与「不输出失效封装」

基于最新 `origin/main`（V153 `fb9e687`，参考同级仓库 `DieShiftMethod2` V5 `1abec19` 补偿报告格式与 `DieWarpStudio` V29 `5fbb158` IPC 结构）完成全部 5 项用户需求：统一三大后端方案名（`[方案一]DieShiftAnalyze` / `[方案二]DieShiftMethod` / `[方案三]DieWarpStudio`）；落地补充运行模式、`LayerRunner` 直接输出 `Output/*_compensation.xlsx` 与精确 SE(2) 方案二 → 方案三 `rigid_base` IPC 接口（同步输出 `docs/DIEWARP_SCHEME2_BASE_IPC.md` 与本地工作区副本）；实现 `Template/` 多图纸跨单位无冲突自动合并及补充模式旧失败 Cell 替换；新增默认不勾选的「不输出失效封装」复选框并打通全后端及计划队列。调用独立只读代码审计子代理（`V154 Code Auditor`）审查全量变更并闭环修复全部 12 项缺陷（4 P0 / 5 P1 / 2 P2 + 1 项 Mock 回归，含 `result_geometry.rewrite` 提前展平、`gdstk.Reference.repetition.size <= 1` 保护 `G_COMMON`、510 mm 大板坐标精度、`LayerRunner` `server_info`、mm→μm 模板精度与 `DIE101` 位置映射等），通过 `tools/check_contribution.py` 及 196 项回归测试（含新增 `tests/test_v154.py` 6 项专项与审计回归测试）。

## V153 DieShiftAnalyze 关闭时自动保存未保存工程与 RealDataAnalyse 全后端自动输出 Output ERROR Excel

基于最新 `origin/main`（V152 `a3d1ecf`，完整合入并列窗口 V151/V152 改动）完成两项用户需求：(1) `die_shift_studio/project_autosave.py` 新增 `save_on_close()` 并在 `gui.py:closeEvent()` 尾声接入，覆盖打开的命名工程未保存设置改动、暂存编辑、`area_changed()` 改动及完整未保存评估结果的关闭自动保存，同时严格隔离未命名图纸、无变更工程与 `measured_ui.py` 实测联动退出；(2) `RealDataAnalyse/excel.py` 抽出与 `gui.py` 共用的 `ERROR_FILTER_WHERE`、`format_task_table_row()` 与流式低内存 `export_error_excel()` 并全量接入 `Runner.publish()`、`LayerRunner.run()` 与 `RigidRunner.run()`，完整流程结束后自动在 `Output/` 输出 `<输出名>_ERROR.xlsx`（0 行输出空表头 Excel）。调用独立只读代码审计子代理（`V153 Code Auditor`）审查全量变更并闭环修复全部 12 项缺陷（2 P0 / 5 P1 / 5 P2），通过 `tools/check_contribution.py` 及 38 项精简高速回归测试（含新增 `tests/test_v153.py` 9 项专项测试，覆盖全部 4 套后端与关闭自动保存边界）。

## V152 RealDataAnalyse 全部三个后端联动软件（DieShiftAnalyze / DieWarpStudio / LayerCompensation（DieShiftMethod））同步自动关闭

基于最新 `origin/main`（V151 `fe2dbdd`）将 V151 的联动同步关闭与零残留进程树清理机制全面扩展至另外两个后端软件 `DieShiftAnalyze` 与 `LayerCompensation`（`DieShiftMethod` / `RE_gds_analysis`）：统一 `transport.py`、`runner.py`、`layer_runner.py`、`excel.py`、`plans.py` 与 `gui.py` 全链路注册/接管/注销与同步关闭逻辑，同步排查并修复源码模式 `python3` 父进程防误判为 PyInstaller bootloader、活动接管实例（含 `sealing_tasks`）防误杀保护、PID `create_time` 防复用校验，以及 `LayerCompensation` 优先发现 `layer_compensation_service.py` 与 `DieShiftMethod` 别名映射。通过 `tools/check_contribution.py` 及 181 项单元/GUI/稳定/计划/容错/分层/压缩回归测试（含新增 `tests/test_v152.py` 7 项专项测试，验证全部三个后端同时同步关闭零残留进程）。

## V151 RealDataAnalyse 同步关闭联动 DieWarpStudio（零残留进程）与阶段 5 深度提速

基于最新 `origin/main`（V150 `91014e4`）完成全部三项用户需求：同步拉取 V150 最新主线；落地 `RealDataAnalyse` 关闭时（含 GUI `closeEvent`、CLI `main.py` 与 `atexit`）同步自动关闭联动打开及孤立接管的 `DieWarpStudio` 完整进程树（优雅 `app.shutdown` + 预拍递归快照 + 先子后父 `create_time` 校验强杀，零残留进程、零误杀手动窗口或外锁活跃批次）；通过真实版图 `cProfile` 定位并消除阶段 5（`drc_ws`、`boundary_optimizer`、`result_geometry`、`factor_vias`）全部热点（512 封装 GD55 `factor_vias` `15.44 s → 3.43 s` 提速 **4.50×**；禁用 KLayout 单核基准 `PGD181` `2.88 s → 0.55 s` 提速 **5.28×**、`sh22V33` `4.74 s → 2.15 s` 提速 **2.21×**、`GD55` 64 封装/32 唯一 `12.51 s`、`sh22` 64 封装/32 唯一 `3.39 s`）。调用独立代码审计子代理审查全部 V151 改动并闭环修复全部 11 项缺陷（6 高危 / 3 中危 / 2 低危），通过 `tools/check_contribution.py` 及 174 项单元/GUI/稳定/计划/容错/压缩回归测试（含新增 `tests/test_v151.py` 13 项专项测试）。

## V150 打包 EXE 文件名带版本号 Vxx、中键拖动无白边露馅优化与代码审计闭环

基于最新 `origin/main`（V149 `9af1783`）完成全部三项用户需求：三份 `.spec` 文件（`Die_Shift_Analyze.spec`、`RealDataAnalyse/RealDataAnalyse.spec`、`LicenseManager/LicenseManager.spec`）均动态读取 `die_shift_studio.__version__` 生成 `*_Vxx.exe`，全链路更新 `die_shift_studio/dependencies.py`、`BUILD.bat`、`LicenseManager_BUILD.bat`、`DieShiftAnalyze_RUN.bat`、`RealDataAnalyze_RUN.bat`、`RealDataAnalyse/transport.py`、`RealDataAnalyse/rigid_backend.py`、`die_shift_studio/startup_config.py`、`tools/windows_acceptance.py` 与 `.github/workflows/windows-*.yml`；将 `die_shift_studio/navigation.py` 中键平移从单视口 RGBA 移位白边填充重构为直接实时矢量平移 `_draw_live_pan()` 并联动 `die_shift_studio/gui.py` 的 `flush_pan_viewport()` / `prepare_pan_viewport()` / `commit_pan_viewport()` 实现触边前同步重载零露馅白边（同步在 `CutDrag.move` 与 `WidthOverlay.hover` 短路防重绘闪烁）。调用独立只读代码审计子代理审查全部 V150 改动并闭环修复全部 9 项缺陷（1 P0 退化坐标轴与异常提交 `set_ui_interaction` 泄漏、5 P1 悬停抢绘/`cmd /c` 含括号路径引号剥离/`for /f` `eol=:`/空画布刻度未刷/退出与缩放双绘、3 P2 垂直边缘测试方向/`transport.py` 软链与冻结 `app_dir` 优先级/网格样式缓存与边框裁剪），通过 `tools/check_contribution.py` 及 41 项单元与 Qt GUI 回归测试（含新增 `tests/test_v150.py` 像素级四向边缘校验）。

## V149 DieShiftAnalyze 与 RealDataAnalyse 支持 EXE 同目录 JSON 配置启动自动打开工程

基于最新 `origin/main`（V148 `7d766f4`）完成双软件 EXE 同目录 JSON 配置自动打开工程功能：新增 `die_shift_studio/startup_config.py` 并集成至 `die_shift_studio/gui.py`、`RealDataAnalyse/gui.py`、`RealDataAnalyse/main.py` 及双份 PyInstaller `.spec`；保证无配置文件时严格维持默认状态、实测 IPC 与批处理模式完全免疫、CLI `--project` 优先、会话级 `backend` 不覆盖 `QSettings`。调用独立只读代码审计子代理审查并闭环修复全部 11 项问题（1 P0 权限异常处理、5 P1 非模态容错/有序别名/状态栏告警持久化/CLI 路径与报错可见/目标有效性校验、5 P2 跨后端陈旧入口/Windows 路径边界/键冲突保守降级/后端别名与测试隔离），通过 `tools/check_contribution.py`、`tests/test_v149.py` 全部专项测试及 16 模块跨软件回归验证。

## V148 DieShiftAnalyze 修复 DXF 自动建动静区、取消缺边框弹窗并全面提速重构与交互

基于最新 `origin/main`（V147 `9fdf5ba`，完整合入并行 RealDataAnalyse 窗口发布的 V147 改动）完成全部用户需求（仅改动 `die_shift_studio/` 与 `tests/test_v148.py`）：定位并修复 `P0BJ87PQ0001.dxf` 因 `$INSUNITS=4` 与零宽闭合线默认模式导致被放大至 2.48 m 且无法自动建立动静区的根因，同时修通勾选「重构预演」与手动点击「重置划分」触发自动动静区划分的全路径（含 `update_connector_segments` 防 `KeyError` 与失败回滚防死锁）；落地未设置封装边框或芯片边框零模态弹窗提示；深度优化重构路由（`RoutePlan` 失败缓存/半平面单切快路径、`build_source` 分层惰性规划）、`spacing()` 批量向量化及 UI 交互（中键平移实时 RGBA blit、`ReconstructionOverlay` 8 槽场景缓存、`DistanceMinorLocator` 缓存与空轴标签优化，SH22 冷启动 1.95×、`spacing` 4.87×、切姿态 1.74×、中键平移 8.71×；A12 冷启动 2.05×、中键平移 8.82×；`dxf_input.load` 39.7×）。调用独立只读代码审计子代理审查全部修改并闭环修复全部 16 项问题（1 P0 / 9 P1 / 6 P2），通过 `tools/check_contribution.py`、`P0BJ87PQ0001.dxf` 端到端实测、SH22/A12 一致性校验及 34 模块 179 项回归测试（含新增 `tests/test_v148.py` 11 项专项测试）。

## V147 RealDataAnalyse 根治阶段 5 卡死、`Failed to remove temporary directory` 与进程/文件并发冲突

基于 `origin/main`（V146 `12b7363`）完成全部 3 项用户需求：定位到 Windows 打包版 `RealDataAnalyse.exe` 排除 `klayout` 后阶段 5 落入 `_shapely_geom_min_ws()` 整封装对角线千万级边对遍历的根因并彻底重写（禁用 KLayout 单核 16 封装唯一变形基准：`PGD181` **`2.88 s`**、`sh22V33` **`4.74 s`**，误差 `< 0.003 μm`，并接入实时细分进度与心跳保活）；针对 `Failed to remove temporary directory` 与后台重任务并发冲突落地 PyInstaller `--onefile` 进程树级批量清理、`_clean_child_env()` 与加锁 `SetDllDirectoryW` 重置、全链路 `SafeTemporaryDirectory`/`safe_rmtree`/`resilient_replace`、`atexit` LIFO 优先清理、唯一 `.writing.oas` 写入路径及跨实例锁退让调度；调用独立代码审计子代理重点审查进程管理与文件保存路径并闭环修复全部 12 项范围内缺陷（3 严重 / 4 高 / 4 中 / 1 低）。通过 `tools/check_contribution.py` 及 149 项单元/稳定/集成回归测试（含新增 `tests/test_v147.py` 8 项专项测试）。

## V146 DieShiftAnalyze DXF 导入去重防丢孔、实测输出与界面流畅度优化及代码审计闭环

基于 `origin/main`（V145 `6749c1d`）完成全部 3 项用户需求（仅改动 `die_shift_studio/` 与 `tests/test_v146.py`，未触碰 `RealDataAnalyse/`）：根因定位并普世修复 DXF 导入过孔缺失（`P0BJ87PQ0001.dxf` 14/14 过孔及 12/12 动区全流程恢复，覆盖 `polyline_mode=0/3/4`、镜像 OCS、NURBS 权重/节点及纯重复 `LINE`/`ARC` 连通分量 `gcd` 去重）；针对 SH22/A12 实测剖析并落地 DRC-W/S 复用与 `kdb.Region` 共享、`oas_fixed_copper` 整数校验与多线程切分、`IssueWriter` 批次 WAL 连接、`session_cache` 有界体积估算、`SceneRenderer` 零重绘悬停 blit 与透明离屏图例缓存及 `ReconstructionOverlay` 有界 LRU 缓存。调用独立代码审计子代理审查全部修改并闭环修复 17 项缺陷（4 严重/6 高/4 中/3 低），通过 `tools/check_contribution.py`、SH22/A12 100% W/S 一致性核验、`P0BJ87PQ0001.dxf` 端到端验证及 131 项单元/稳定/集成回归测试（含新增 `tests/test_v146.py` 12 项测试）。

## V145 RealDataAnalyse 阶段 7 最终保存死锁根治、Windows 原子替换加固与全链路审计修复

基于 `origin/main`（V144 `62e19b5`）针对用户实测阶段 7 报错「目标文件被其他程序修改，保留新旧输出等待人工处理」进行根因定位与全链路加固：重构 `runner.py` 与 `layer_runner.py` 发布阶段自动安全归档旧目标策略（消除续算永久死锁，新旧结果零丢失），引入 `storage.atomic_replace()` 处理 Windows 瞬态占用重试与 `EXDEV` 跨卷原子替换，同步修复 `CBlockJoin` 退出码 0 竞态、`compose_cblock`/`rpool` 异常回收与超时续写、末段后台整理误投、无优化多段 W/S 并行回退及 `G_*` 邻域去重等性能与稳定性问题。调用独立代码审计子代理审查并全部修复其指出的 12 项缺陷（4 高/6 中/2 低），通过 `tools/check_contribution.py` 及 129 项单元/稳定/集成回归测试（含新增 `tests/test_v145.py` 8 项专项测试）。

## V144 RealDataAnalyse 阶段 4/5 深度提速、全链路多核并行与代码审计闭环

基于 `origin/main`（V143 `dc071a4`）完成全部 3 项用户需求：定位并消除 5712 封装大板卡在阶段 4（`DieWarpStudio` 单核无界 W/S 阻塞 + `DieShiftAnalyze` 私有固定 RDL 未进缓存 + 单线程 C zlib/CRC32）与阶段 5（预算 `symmetric_difference` 及数万 sliver 建树 + 尾段单核超时触发 300s 误杀回退串行）的核心瓶颈；分析全阶段 CPU/RAM 占用并全面提升阶段 3/4/5/6 多核并行度（32 封装唯一变形快速基准：`PGD181` 6 核含 W/S `3.62 s`、`sh22V33` `11.33 s`、`GD55` `9.34 s`，推算 5712 封装后处理附加耗时由 `> 1.5 小时` 压降至 `~2～6 分钟`）；调用独立代码审计子代理快速全量 diff 审查并全部修复其指出的 9 项缺陷（3 高/3 中/3 低）。通过 `tools/check_contribution.py`、121 项单元/稳定/集成回归测试（含新增 `tests/test_v144.py`）及全部 OAS 写出路径的 `gdstk` 与 `KLayout` 双引擎无损读回校验。

## V143 RealDataAnalyse 取消慢速 CRC/SHA-256、512 分段、后台并行封存流水线与全链路提速

基于 `origin/main`（V142 `4b765b1`）完成 4 项用户需求：取消 OAS 保存/封存/发布全链路慢速 CRC32 与 SHA-256 校验改用 `O(1)` 文件印记与硬链接归档；默认分段容量提升至 `512` 封装；实现服务端 `async_seal` + `BatchWorkers` 热池复用与客户端流水线后台封存（分段封存期间无缝并行计算下一段封装并 FIFO 排队推进）；向量化 `oas_stream.polygon_rings` 与 `SharedGeometry` 批量/LRU 编码（真实 GD55 16 封装 `Store.prepare` 由 14.00s 降至 0.21s 提速 65.7×，1024 封装 `CBlockJoin` 收尾 1.24s、`gdstk` 与 `KLayout` 双重无损读回验证通过）。通过 `tools/check_contribution.py` 及 117 项单元/集成回归测试（含新增 `tests/test_v143.py` 5 项专项测试）。

## V142 RealDataAnalyse 零重压缩并行合图、整理提速、卡死自恢复、分层阈值与实时整面 W/S

基于 `origin/main`（V141 `8d38bec`）合入 `origin/codex/v142-output-recovery`（`4f796ea`）并完成全部 5 项升级：C++ CBLOCK 零重压缩并行流式合图（`CBlockJoin`/`compose_cblock`，8 段 512 封装 GD55 收尾提速 6.7×）、`result_geometry`/`boundary_optimizer` 跨段缓存与包围盒预滤（GD55 多段整理热段提速 4.0×）、子进程卡死强制回收重启与低内存可取消等待、四要素结构化报错与连续细化进度条、`LayerCompensation` 「忽略重构」「忽略DRC」显隐与执行（含旧服务内置兜底），以及进度条实时整面最窄线宽/线距 `W/S:xx.xx/yy.yy`（`drc_ws.py` 刚性缓存 + 变形上界裁剪，经真实 GD55 与 SH22 实测验证）。通过 `tools/check_contribution.py` 及 83 项单元/GUI/集成专项回归测试。

## V141 RealDataAnalyse 16× 整理提速、错峰自动排队与 `[1/8]` 全流程阶段编号

基于 `origin/main`（V140 `5631503`）迭代。用真实 GD55_1105.gds 64 封装剖析定位到全开优化时 72% 耗时来自重复 `symmetric_difference` 与跨层逐片 Python `intersects` 循环，优化为相对差集缓存 + 同层单次批量 C++ `STRtree.query` + 标量 RDP，实测耗时由 54.58s 降至 3.33s（16.4× 提速）且压缩收益提升 2.8×；移除单核串行 `IncrementalOasWriter` 瓶颈，改为批中 1–2 路并行整理 + 批后多路补齐 + 原生 C++ `compose()` 高速合图并实时汇报逐段进度；实现 `global-compute` / `global-finalize` 错峰自动排队与自适应资源限流；全流程统一 `[1/8]..[8/8]`（`LayerRunner` 为 `[1/6]..[6/6]`）阶段编号。通过 `tools/check_contribution.py` 及 72 项回归测试（含 `test_v140` 与 `test_layer_compensation`）。

## V140 边界拖动与实测反馈

SH22 的 54 次局部边界重建中，缺失从 11 次降至 0 次。另测越孔、共点、限位、分层报告回退和图标透明度。拖动投影独立计时不代表整帧。

## V139 极端补线区普适修复、计算缓存与 DXF/OAS/GDS/工程保存深度提速

基于 `origin/main`（V138 `9af9f39`）开展 DieShiftAnalyze 专项迭代（未改动 `RealDataAnalyse/`，保留外部刚推送的 `origin/v1215` 交由并列窗口处理）。使用新上传 `A12.zip`（仅于临时目录，未入库）复现并普适修复三类极端补线区异常（单区压缩压穿误判、斜向接缝半 DBU 独立量化裂缝、显式共点外扩及亚 2-DBU 交点误报），复测 316 组极端姿态（20/25/35 μm 及单芯片/随机连续）硬失败 0/316。同时优化 `session_cache`、`branch_regions`、`project_results`、`layout_export`、`oas_stream`、`short_edges`、`dxf_export`/`dxf_document`/`region_export`/`dxf_circles`/`dxf_straighten`，实测 A12 10 帧提速 3.54×、各导出与保存链路提速 2.51×–3.69×。通过 `tools/check_contribution.py` 及 `tests/test_v139.py` 等 100 项专项回归。

## V138 RealDataAnalyse 合入 v1215、斜线两点优化、默认选项、Excel 重读与双启动加速

基于 `origin/main`（V137 `ad08961`）合入 `origin/v1215` 的 `LayerRunner` 与 GUI/Runner 联动功能（保留 V130–V137 全部特性并清理 `v1215` 分支）；升级 `boundary_optimizer.py` 实现斜线/阶梯/直曲混合链两点精简与孔桥保护；GUI 默认勾选「图纸优化」和「紧凑编码」并在「Excel文件」复选框右侧新增「重新读取」按钮；`transport.py` 支持 `.exe` 与 `main.py` 双启动；加速 `sealed_oas.py` 编码查表与 `IncrementalOasWriter` 内存复用。通过 `tools/check_contribution.py` 及 58 项专项回归测试。

## V137 小圆点边界线刚性平移优先级、显示完整性修复、重构良率提速与 EXE WinError 5 修复

基于 `origin/main`（V136 `32f55eb`）开展 DieShiftAnalyze 专项迭代（与 RealDataAnalyse 对话并列，未改动 `RealDataAnalyse/`，未触碰远端 `v1215`）。实现小圆点边界线显式随动覆盖中心图形与相邻未设控件、刚性整体变换与两端直线补线适配、静止边线严格零位移及 `actual_runs` 完整性修复；重构预演与良率热路径全面提速并核对快慢路径最终成铜 100% 一致；修复 Windows PyInstaller EXE `PermissionError: [WinError 5]` 与进程池关闭竞态。在临时目录使用 A12（45 μm / 5°）、随附 SH22（72 帧组合，40 μm / 4°）、10,368 合成组合及 `tests/test_v137.py` 等 52 项回归验证全部通过；私有测试数据未进入仓库。

## V136 过孔同形嵌套 Cell、图纸优化参数与加速、DieShiftAnalyze 管道修复

基于 `origin/main`（V135 `87d4eea`）开发。删除远端已合并分支 `v1214` 仅保留 `main`；在 `RealDataAnalyse/result_geometry.py`、`sealed_oas.py`、`runner.py` 实现全过孔层同形归类嵌套 `G_VIA_*` 共享 Cell 及跨段嵌套 `G_*` 拓扑合图；在 `gui.py` 复选框下一行新增随开关自动显隐的图纸优化参数行；优化 `boundary_optimizer.py` 与 `result_geometry.py` 热路径（256 封装模拟段整理 316.4 ms，体积压缩 75.8%）；修复 `die_shift_studio/reconstruction_workers.py` Windows `WinError 109` 管道异常。通过 `tools/check_contribution.py` 及 51 项单元测试回归。

## V135 共点边线和内置 KLayout

基于 V134 发布提交 6776c6f。A12 三姿态无硬断连。合成双 DIE 四边六策略，四连接样式、两组位移共 10368 项几何组合，修复后复验受影响组。测试入口为 test_v135，完整组合可设置 DSA_FULL_HINGE_MATRIX=1。

## V134 RealDataAnalyse 合入 v1214、总耗时持久化、阶段性写图与「图纸优化」

基于 `main`（V133）合并 `origin/v1214` 有效功能（保留全部 V130–V133 优化），新增 `RealDataAnalyse/boundary_optimizer.py`（移植 `poly_boundary_optimizer` 算法）、`IncrementalOasWriter` 阶段性写图进程与完结缓存清理、`elapsed_seconds` 断点持久化累计计时，并将 UI 几何选项精简为「图纸优化」+「紧凑编码」。已通过 `tools/check_contribution.py` 及 30 项专项单元测试回归。

## V133 RealDataAnalyse 多实例自动排队、原生高速合图与全场景续算恢复

改动限定在 `RealDataAnalyse/` 与对应测试（版本号同步至 `die_shift_studio/__init__.py`）。实现 `GlobalRunQueue` 多实例自动排队、`publish_segments()` 内存感知原生 C++ `gdstk` 高速合图（带 `bad allocation` 流式回退）、`bad allocation` 识别与 `DieWarpStudio` 空闲自启回收、残留 `running` 排空、缺失 `Joined.oas` 自愈及 GUI 冻结配置全量自动恢复。已通过 `tools/check_contribution.py` 及 37 项专项单元测试回归。

## V132 RealDataAnalyse 任务表坐标/筛选与终期 OAS 合图保存提速

改动限定在 `RealDataAnalyse/` 与对应测试（版本号同步至 `die_shift_studio/__init__.py`）。在任务表「封装ID」右侧新增封装中心「坐标」列 `(x,y)`，翻页按钮右侧新增互斥「筛选FAIL / 筛选ERROR」复选框；将 `compose_streamed` 升级为有界多进程并行编码并消除 `publish` 阶段对段文件、合图与旧输出的重复哈希读盘。已通过 `tools/check_contribution.py` 及 `test_realdata_stability`、`test_realdata_errors`、`test_oas_template` 20 项专项回归。

## V131 RealDataAnalyse 常驻栏 ERROR 封装数显示与大板核查

改动限定在 `RealDataAnalyse/` 与对应测试（版本号同步至 `die_shift_studio/__init__.py`）。在进度条常驻信息 `FAIL` 前新增 `ERROR` 封装数（包含 `FAIL` 封装数），贯通 `gui.py`、`runner.py`、`plans.py`、`rigid_backend.py` 及断点恢复。在临时目录核查用户提供的两组外部新案例，确认芯片位置不匹配报错系真实产品/扫描数据差异，并对匹配大板抽样 4 封装（四象限各 1）通过 `DieWarpStudio` 完成端到端 OAS 回读验证；用户私有数据未进入仓库。

## V130 RealDataAnalyse 整理加速、内存恢复与真实中止原因

本次改动严格限定在 `RealDataAnalyse/` 与对应测试（版本号更新同步 `die_shift_studio/__init__.py`）。实现批中单进程后台同步整理 OAS、批后动态并发整理及 `result_geometry` 向量化早退与 `STRtree` 邻域去重；持久化 `MemoryError` 降级参数并通过 `app.shutdown` 安全回收膨胀后端；引入 `_BatchAbort` / `stop_reason` 彻底消除失败后误报“用户停止”。已通过 `tools/check_contribution.py` 及 `test_realdata_stability`、`test_realdata_errors`、`test_realdata_plans`、`test_v113_compression`、`test_oas_template` 专项回归。

## V129 切口与量测统计

A12 零位两处切口异常均不属于共点类型。相同名义划分及 12 个姿态对照重构良率事件。FX_XD46 源码读取 22808 个封装，其中 4 个有异常。未把用户工程和数据加入仓库。

## V128 量测配准与动区保留

实测 FX_XD46 四象限各一个封装，OAS 回读四引用，八颗芯片无 DRC 或断连。A12 全程 232 个连续样本，零位仍有两类切口问题。SH22 验证手动路径和共用铜段。用户附件只在临时目录使用。

## V127 分支整合

Die Shift Analyze 与 RealDataAnalyse 采用 NoLock 启动方式，源码和打包程序均免授权。分层补偿入口为 RealDataAnalyse 的 LayerCompensation 后端。分支缺失的求解器已按接口补写至 `RealDataAnalyse/rigid_engine`，按名义铜归属校验孔口和边距，出图后再次读取 OAS 验证。原分支所述六层 SH22 和物理配置未随分支提交，随包 SH22 为原有重构工程。验证使用临时构造的完整分层图纸。见 [V127 使用说明](V127_使用说明.md)。


## 2026-12-10 V126 无孔拖动、直线补偿和自动保存

专项覆盖直线和折线铜的单侧及双侧无孔框选、XD46 ABC 两个坐标的极端预演和共点轮廓命中，以及自动保存对未命名、已命名、拖动中和切换工程的处理。

## 2026-12-10 V125 ABC 恢复、截面与后台良率

以原始 XD46 分区 DXF 执行导入、两侧边界拖动、偏移预演、再导出回读。专项覆盖绕行点选、剧烈位移下两条直线截面、诊断铜的完整轮廓及后台良率进度。

## 2026-12-10 V124 单侧过孔、截面与共点边线

专项覆盖 XD46 SC9211 `(6501, 4105)`、单侧过孔的静止和随动、框选截面物理相接、吸附捕获与释放、共点悬停和点选、完整 DXF 边线归层。用固定路径核对重复姿态下复用的名义映射。

## 2026-12-10 V123 随附工程预演与发布格式

从附件定位静止铜绘制和良率回填异常。专项验收使用实际 Qt 窗口打开 XJ88 随附工程并等待连续良率完成。后续 GitHub Release 仅使用版本标题并上传联合源码和校验文件。

## 2026-12-10 V122 XD46 完整截面与实测提速

核验 XD46 SC9211 的指定位置、相邻动区限位、从限位回拖和五个随附工程的零位及偏移预演。实测按同批封装检查发布文件和诊断。SH22 四象限工程仅保留开发输入，GD55_1119 由历史标签提供。

## 2026-12-10 V121 框选、双侧过孔限制与共点边线

验收覆盖一侧或两侧无孔、离轴分支、双侧跨孔恢复、四边独立 GUI 点选、工程序列化及多动区连续调整。性能对照使用同一名义图形、相同鼠标操作序列和实际最终铜。

## 2026-12-10 V120 手动动区、限位和中文路径

从 V119 主线同步。验收包含单侧运动孔、单侧固定孔、两侧无孔及过孔路径外分支。反向斜切在共点处限位，抽查带平移与旋转的铜及 DXF 原轮廓。跨孔窄动区复验四种样式的实际铜、孔覆盖和画布所用截面。Windows 从中文目录构建并验证中文工程，原有实测协议不变。

## 2026-12-09 V119 OAS 整理与多实例

同一组 SH22 400 封装的两段原始 OAS，对照整理耗时与整段 SHA-256。两套后端分别同时运行两份迁移工程，验证默认入口分配、固定 RDL 开关、各自的 OAS 及完成报告。

## 2026-12-09 V118 中文工程

使用 SH22 的四个代表封装验证中文多级路径、UTF-8 BOM 工程、GB18030 和 UTF-16 CSV、中文工作表、模板图层与标注、IPC、任务记录及最终 OAS。Windows 在中文目录从正式候选源码构建两个 EXE，分别运行源码与打包链路。

## 2026-12-09 V117 实测调度与公共铜

SH22 400 封装通过两段衔接。先检查封存后是否立即继续派发，再比较无共享与共享的体积以及固定 RDL 格点材料。

## 2026-12-09 V116 XJ88 环路固定端

同一工程顺序增加用户指定两个动区。以固定端截面坐标、外端铜形窗口、端孔覆盖及孔洞计数核对八个极端姿态，记录相同输入的整轮耗时。附图仅用于本机验收。


## 2026-12-09 V115 XJ88 环路重构及良率进程

使用 XJ88 5/0 层两个实际增区点检查极端姿态、孔洞及两类端孔。附件只用于本机验证。回归需覆盖低资源下的独立良率进程、阶段消息及取消。


## 2026-12-08 V114 分支环路动区编辑与缩小偏移良率一致性

基于 `XJ88_1208` 环路平面 `(474, -190)` / `(164, -506)` 与 `Jobs/SH22` 偏移范围 `(15, 15, 1.0)` vs `(3.5, 3.5, 0.4)` 复现并修复两项问题：引入多割线同步分割支持环路支路手动框选及依次右键增加动区；收紧 `classify()` 手动区保护与 `complex_mode()` 邻网线距零赤字门槛。

V113 实测输出支持边界精简、边缘优化与紧凑编码。四象限案例位于 `Jobs/SH22_四象限验证`，机台文件放入项目的 `RealDataAnalyse/Excel`。

## 2026-12-08 V112 实测四象限

用原始设备测量、整板对照和模板验证坐标。验收选取典型封装，包含四个象限及测量失败替代；以同一图纸与输入核对双后端输出。

## 2026-12-08 V111 运动分区与连续良率

分开追踪 XD46 离散阶段和 SH22 连续阶段的日志。用真实图纸检查从姿态准备到连续积分的结果，用刚体变换后的自交多边形检查修复保留的实体。

## 2026-12-08 V110 SH22 良率与响应

源自用户的 Windows 日志。在 V109 重现 `_posed_failure_geometry` 的故障恢复二次异常，修复后用同一回归输入和真实 SH22 铜形验证。按固定姿态对照结果和时间，验收极端情况分页、相同页面的单元格复用以及重构、宽度分析相互切换。圆点测试按 V95 的孔中心捕获规则核对。

SH22 2/0 第 28 个图形的跨芯片归属接缝不能产生虚拟固定端点。复验右键增区后的草稿、重开工程和非零姿态。

## 2026-12-08 V109 固定 RDL 与封装续算

- 从 V108 复现 SH22 实测公共铜不足。按实际格点铜求交，补充整数边界截取并逐包验证余铜。拒绝会增加私有记录的截取结果。
- 以两套后端真实进程测试安全停止和恢复。封存时需要几何与回执共同持久化，复验旧目标保护、模板及全部诊断层。

## 2026-12-07 V108 SH22 良率

SH22 反复新增、删除及实际拖动动区后，连续姿态探针在固定 RDL 2/0 第 22 个图形复现 GEOS 自相交异常。以同一姿态在仓库自带工程也能复现。修复补线分区掩模，核对实际铜与 DRC 输入一致，并允许一次失败后按原输入重算。

## 2026-12-07 V107 计算响应与显示核对

- 两个窗口同步 V106。主程序审计画布、重构核验及 DRC 目录，RealDataAnalyse 窗口审计双后端实测输出。
- 同一已完成姿态驱动位移表、标记与统计。同图层且同位置的不同规则来源仍保留，各姿态的忽略记录须与当前图纸和规则匹配。
- 回归集中于真实 SH22 平移与标记、重构切口目录、位移与 DRC 表、取消响应、原生缓存边界及联合实测。

## 2026-12-07 V106 实测输出多封装卡死问题排查与修复

- 排查并修复实测输出运行数个封装后卡死的根因：客户端在途窗口封顶 `16`（避免超过 `local_ipc.Server` 32 槽上限的一半）、`wait_task` 起始轮询调整为 `50ms`、`MeasuredOutput` 在 IPC 线程加锁直接响应只读 `ping`/`task.get` 解除 Qt 主线程拥堵、并在 `measured_workers` 子进程固定 BLAS 单线程避免多核争抢。详情见 [V106 使用说明](V106_使用说明.md)。

## 2026-12-07 V105 DieWarpStudio 纯工程文件夹支持与高并发批量提交优化

- `RealDataAnalyse` 在 `DieWarpStudio` 后端下支持仅含 `.dwarp.json`（或 `die_warp_studio.*`）的项目文件夹，不再要求 `.dshift.json`，兼容外部相对 `gds_path` 及双 JSON 共存自动按后端择优。
- 优化高并发批处理协调循环：合并 SQLite 回执刷盘、保持深在途提交窗口、15ms 起步自适应轮询，减少协调线程磁盘与空等瓶颈。详情见 [V105 使用说明](V105_使用说明.md)。

## 2026-12-07 V104 RealDataAnalyse ↔ DieWarpStudio 全功能对齐与多进程资源调度优化

- `RealDataAnalyse` 改为 20ms 起步的自适应 `wait_task` 轮询并扩大在途并发窗口，配合 `DieWarpStudio` 完整实现 `ERROR`/`ERROR2` DRC 标记、`FAIL` 问题封装边框、`create_cells`、`compress_output`（`G_COMMON`）、`nominal_bypass`、`allow_drc_skip`、模板图纸与可复用多进程预分解 LU 池（子进程 BLAS 单线程隔离）。详情见 [V104 使用说明](V104_使用说明.md)。

## 2026-12-07 V103 RealDataAnalyse ↔ DieWarpStudio 联调完善

- 切换计算后端或手动选择程序目录后自动刷新 IPC 入口路径；选择项目文件夹自动定位当前后端（如 `DieWarpStudio/Jobs`）的项目目录。
- 修复连接空闲 `DieWarpStudio` 时的无限 `info` 轮询并在 `Runner` 中完整适配 `DieWarpStudio` Protocol 1 批处理回执，已完成 `RealDataAnalyse` ↔ `DieWarpStudio V7` 端到端联调与 OAS 输出验证。详情见 [V103 使用说明](V103_使用说明.md)。

## 2026-12-04 V102 RealDataAnalyse 后端选择下拉菜单与手动选目录

- 按 `REALDATA_INTEGRATION.md` Protocol 1 规范，在 `RealDataAnalyse` 新增「计算后端」下拉菜单（`DieShiftAnalyze` 默认 / `DieWarpStudio`）与「选择程序目录」按钮（持久化至 `QSettings`），支持同目录/兄弟目录自动发现、按后端隔离默认与项目专用 IPC 入口，以及计划任务与批量运行全链路贯通。详情见 [V102 使用说明](V102_使用说明.md)。

## 2026-12-04 V101 修复旧工程/跨拐角开关回撤报错与阶段 4/4 暖进程复用

- 修复 `RoutePlan.choose` 大孔盘短走线 `tight=True` 回退与自动模式 `partition()` 失配引发的 `'NoneType' object is not subscriptable` 报错，覆盖 `GD55`、`GD55_1119`、`SH22`、`xd46-sc58512acplr`、`xd46-sc9211cfcplr`、`xj88`、`示例A_小芯片大孔盘` 全部工程在跨拐角开/关两种状态下的全量回归。
- 阶段 4/4 连续良率复用阶段 3 暖进程池并免重建 `ContactModel`/`Reconstructor`，消除跨阶段冷启停顿并实时逐姿态输出进度。详情见 [V101 使用说明](V101_使用说明.md)。

## 2026-12-04 V100 稳定性、按动静区干净切割、跨拐角控制与良率再提速

- 修复来回切换工程闪退（统一取消后台线程 + `cleanup_retired_sessions` 等待全部 `Worker` 退出）及多次拖动后重构计算卡死（`_ProcessLanes.close` 有界终止、`compute_reconstruction` 取消拖动/草稿线程、`launch_preview` 排除已取消任务）。
- 实测 OAS 压缩改按重构静区 `B` 边界干净切割并校验简单环，杜绝自相交与锯齿碎片；新增「跨拐角拖动」复选框（默认勾选）并提升自动重构区优先落无拐角直边的权重；前置 `covers`/`intersects` 与单图形免 `union_all` 进一步加速良率核验。详情见 [V100 使用说明](V100_使用说明.md)。

## 2026-12-04 V99 重构/良率提速、前台流畅性与逐芯片旋转 Cell 压缩

- 优化 KLayout 原生 DRC 缓存与合并查询、`topology_routing.resolve`、`current_drc.frame`、`_warp_geometry` 与名义路线剪枝；GD55_1119 单姿态连续核验（`PoseCheck` 串行）由 3.38 s/pose 降至 2.18 s/pose（提速 ~36%），阶段 1 由 23.40 s 降至 20.25 s。
- 前台交互期间后台线程让出 GIL，后台良率线程使用 `LowPriority` 且拖动期间暂缓表格/画布重绘；`CutDrag` 提升至 16 ms 响应且仅在合法截面后更新游标状态，修复拖动时鼠标与边界线不一致。
- 实测 OAS 压缩新增以 DieShiftAnalyze 旋转中心为原点的逐芯片 Cell（`G_DIE_1..N`，含芯片边框与运动过孔），兼容平铺和自动建 Cell 两种模式；修复冻结单文件 EXE 过度派生与压缩批次中段持锁检查点导致的进度停滞突增。详情见 [V99 使用说明](V99_使用说明.md)。

## 2026-12-04 V98 重构阶段和连续良率

- 编号进度涵盖当前姿态、离散几何、联合核验、连续良率。实测模式保持无界面进度。
- 重构与连续统计复用名义分支几何和隔离进程。相同样本、规则、端点连接、概率区间及结果归属须逐项对比。
- 阶段分配、切换与发布口径见 [V98 使用说明](V98_使用说明.md)。

## 2026-12-03 V97 合作改动整合

- 逐文件比较合作方的 V93 源码压缩包和 Git 标签 V93。将 DXF 整圆与源图变更后的工程保留逻辑移植到 V96 主线。压缩包的运行日志和 Python 缓存不进入仓库。
- 整圆识别校验整圈采样与孔洞净距。圆参数只在导出阶段生成，普通 DXF 与动静区的标准附加层复用；ABC 分层与边框沿用原折线。
- 工程的图形指纹增量记录涉及编辑的源对象，路径类设置还须核验涉及的过孔。对 PATH 同时核验中心线与物理轮廓。源码基线、V93 旧工程兼容与重新核验行为见 [V97 使用说明](V97_使用说明.md)。

- SH22 的双运动端采用实际参考刚体生成另一侧选区。锁定中段与有编辑动作的端点重合时共同比较命中优先级。旧帧缓存随重构身份更新。
- 只用一个按封装局部坐标交集建立的公共 Cell。批处理产物核对 CRC 和 SHA-256 时共用一次顺序读。良率和实测的孔盘缺损校验共用原生批量差集，保留逐姿态电气证据。

## 2026-12-03 V96 实测 OAS 压缩

- 从 GitHub V95 主线及同一发布标签 `4db7b47` 开工。新增默认开启的实测图纸压缩，独立于逐封装 Cell。工程与计划保存开关，旧计划使用省略该参数的兼容路径。
- 通过格点分割完整性约束复用固定 RDL。显式建 Cell 时每包一层，新建立的公共 Cell 由封装直接引用。两种层级和压缩开关组合用独立 OAS 阅读器对照图层、坐标、文字、模板、诊断层及检查点。
- 同轮合入主程序切口 DRC，按原图识别节点落边和补线长度，按当前实际切口位置放诊断标记。实际 PGD 工程覆盖 9 个姿态，核验 36 处落边和 8 处间距标记。见 [V96 切口 DRC](V96_DRC.md)。

## 2026-12-03 V95 良率分层与过孔中心限位

- 从 V94 主线开发。使用按良率级别分层及补样的连续概率，保留实际几何 DRC。旧工程不再使用全局跨孔设置，逐边界显式设置及源路径身份继续有效。
- 良率工作进程跨轮保留，同一两芯片图纸的 232 姿态由 131.4 秒降至 33.5 秒；实际多轮进程输出与完整前台核验逐姿态一致。
- 验收优先检查 6σ、12σ 解析尾概率、相关与截断、越过两侧端孔后的原图分区、跨视图右键状态、设置布局和 Windows 双程序启动。

## 2026-12-03 V94 重构概率与加速

- 从 V93 主线开发，旧工程缺省继承全局跨孔设置。新的逐边界限制跟踪源路径和侧别，支持草稿、撤销、保存及源索引迁移。联合概率缓存升版，旧工程触发新统计。
- 私有两芯片图纸采用相同的 CPU 预算和 64 个主样本，连续 DRC 核验由 39.3 秒降为 9.6 秒。加入尾部补样后约 12.1 秒，实际核验 74 个姿态。V85 离散目录作为单独对照。
- 验收覆盖有偏、相关截断正态、完全相关、已知概率尾部、源图形归属、Qt 状态和 Windows 双程序启动。

## 2026-12-03 V93 重构选择、零位核验与分析互斥

- 从 V92 主线开发。右键不修改已有选集。重构核验发布带配置键的证据，零位着色和选中标签即时更新；估计值回填后写为单个百分比。
- 双分析模式改为互斥，旧工程中两者均启用时保留重构。V42 的双开断言改为检查重构单模式恢复。组合范围的 GUI 回归分别验证两种模式，重构保留连续良率与离散姿态数。
- 逐网络的六个工艺输入采用浅蓝底，选中具体网络时颜色略深。入口及旧工程兼容见 [V93 使用说明](V93_使用说明.md)。

## 2026-12-03 V92 网络信息、统一导出和重构良率

- 基线为 V91 主线 `44f9676`。相接 TEXT 命名，导出勾选、跨孔设置和旧工程迁移见 [V92 使用说明](V92_使用说明.md)。
- 私有验收只记录结论。333 的默认 DXF 转换恢复有效碎片；过细格点可自动放宽。1203 工程在零位及两个有符号偏移通过多段切口检查。在相同工艺下对正态标准差 3 μm、0.02° 抽取 64 个实际整包姿态，64 个均报告至少一项 DRC，失效概率 95% 区间约 94.4%–100%。
- 同一轮只运行有必要的专项检查；发布引用已有结果。

## 2026-12-03 V91 命令行调试授权

- 补上 `python -m die_shift_studio` 的 `DSA_DEBUG`/`DIESHIFT_SKIP_LICENSE` 授权绕过；V90 的三项功能与 V88/V89 启动修复不变。见 [V91 使用说明](V91_使用说明.md)。

## 2026-12-03 V90 重构预演、DXF 输出与 DRC 切口设置

- 合并完整 `v120111/v1201v3` 源码中的三项功能：重构预演「补线区按尺寸DRC修整」、DXF「修复接近180°的折线」、DRC 切口位置/补线区间距。图形右键「特定线宽线距」及 `drc_specific_rules` 删除，逐网络规则保留。
- 修复用户日志中的多部件切口 `.coords` 崩溃：`drc_cuts` 对多部件 `moved_cut` 安全跳过。`tests/test_v90.py` 覆盖设置、折线、切口与旧入口缺席；`tests/test_v73.py` 精确几何断言关闭折线修复。
- 见 [V90 使用说明](V90_使用说明.md)。

历史完整记录保留在V41及更早标签；主线仅保留最近轮次与当前开发状态。

## 2026-12-03 V87 逐网络与图纸导入

基于 V86 后的主线 `e37b06c`。schema5 新增可选网络别名、逐网络规则和 DXF 导入参数。原工程缺省为全局。规则调整参与评估、预演与实测的数值身份。KLayout 路径属于本机设置。节点吸附测试改为验证阈值内捕获及穿过阈值后释放。

## 2026-12-03 V89 启动脚本 CRLF 修复

- V88 合并后 `.bat` 为 LF-only，Windows 双击启动闪退。V89 恢复 CRLF 字节并固定 `*.bat -text`；调试提示改 ASCII。仅验证 `main.py --smoke-test`、`test_v88`、`test_v86_startup`、分支集成与 ZIP 内 CRLF，按用户要求精简回归。见 [V89 使用说明](V89_使用说明.md)。

## 2026-12-03 V88 v1203 分支整合与调试启动

- 合并 GitHub 子分支 `v1203`（基于 V87）：`DSA_DEBUG` 源码调试启动跳过离线授权、失败打印 `startup-error.log`；打包 EXE 需 `DIESHIFT_ALLOW_FROZEN_DEBUG=1` 才接受调试授权；`openssl_compat` 防御性兼容；KLayout 预检可选。旧「图形右键设置特定线宽线距」不再存在，统一走 V87 逐网络「修改设计规则」。见 [V88 使用说明](V88_使用说明.md) 与 `tests/test_v88.py`。

## 2026-12-02 V86 协作分支整合

- 从 `main`（V85，`d68aa1d`）保留三条在途分支的提交历史。两条 12 月 1 日分支的文件相同，合并时采用同一套源码控制台诊断。保留原有离线 KLayout 预检与正式 EXE 签名授权。工程 schema5 沿用 V85，见 [V86 使用说明](V86_使用说明.md)。

## 2026-11-26 V85 示例精简、过孔相切限位、XJ88 静止与失败姿态刚体铜

- 从 `main`（V84 `b3aabf6`）完成 V85：打包程序仅生成 SH22 示例；手动边界可贴近至过孔相切（自动动区不变）；随包新增 XJ88_GDM32311 验证工程并逐姿态确认 `(5,-800)`、`(408,-398)` 整块静止；型变失败时仅动区红色虚线，随动/固定铜保持真实偏移。见 [V85 使用说明](V85_使用说明.md) 与 `tests/test_v85.py`。测试迁移：`test_v64` 的边界位置改为过孔相切限位并允许 1e-6 边界浮点差；`test_v42` 固定端限位与数值失败断言改为姿态刚体契约；`test_v55`/`test_reconstruction_continuity` 的固定侧上限改用 `via_limits()[1]`。

## 2026-11-26 V84 双侧多过孔聚类、框选隔离、后台良率、无条件概率与单芯片8极端

- 从 `main`（V83 `2bd6b59`）完成 V84。
- 修复 `xd46-sc9211cfcplr` `(6069,3153)` 双侧多过孔聚类重构、`xd46-sc58512acplr` `(5315,2258)` 框选隔离并随包纳入 `Jobs/XD46_SC9211` 与 `Jobs/XD46_SC58512`；重构良率后台独立计算支持即时中断并保留「计算中…」；单图形/单线失效概率改为无条件正态细胞概率；单芯片极端组合包含 `2^3 = 8` 角点；优化重构空间索引并修复 `GD55_1119 (-999,-822)` 手动框选后动区间点选问题。见 [V84 使用说明](V84_使用说明.md) 与 `tests/test_v84.py`。V57 首项断言随 V83 起的固定过孔合同更新；`test_v56` 的 `5/0 #4` 两处失败为 V81 起的既有失败。

## 2026-11-26 V83 端点随动控制、源码免鉴权、限时授权、按 DIE 动区间菜单与多分支重构

- 从 `main`（V82 `b2dfb51`）创建 `codex/v83-endpoint-follow-license-menu-multibranch` 完成 V83。
- 修复 `ignored_motion` 与 `die_internal` 固定过孔防误判；新增固定/运动端点子区域点选、同点循环切换整图与右键强制随动/静止；源码运行时跳过授权校验且 EXE 不依赖 `.bat`；`LicenseManager` 新增按月授权时长（默认 `0` 无期限）；动区间菜单增加「跟随DIE1/2…移动」与「特殊随动跟随」子菜单并支持超长菜单自动缩放和滚轮滚动；修复多分支图形在分支+主干创建动区后其余分支无法继续添加或框选的问题。见 [V83 使用说明](V83_使用说明.md) 与 `tests/test_v83.py`。

## 2026-11-26 V82 标准差参数、授权目录、加载保存性能与重构修复

- 从 `main`（V81 `79c68e6`）创建 `codex/v82-sigma-ux-perf-dxf-recon` 完成 V82。
- 新增 `sigma_x_um`/`sigma_y_um`/`sigma_angle_deg` 与逐 DIE `per_die_sigma_enabled`/`die_sigmas` 并贯通全概率链路；`LicenseManager` 默认目录统一至 `.exe` 目录；更名「两侧运动动区数量」；优化加载多边形缓存与异步结果预解码并新增工程保存进度条；修复 `GD55_1119` 双侧动区切换增量缓存与中间段碎片、`XD46` 多过孔聚类单动区及拐角/分叉窄缝边界问题。遗留 `CRT.7z` 异形 DXF 适配按优先级暂缓。见 [V82 使用说明](V82_使用说明.md) 与 `tests/test_v82.py`。

## 2026-11-13 V41 开工

V40已完成Release回下载/7-Zip与自动zip/tar逐文件核对，标签不再修改。按用户明确顺序从其main开codex/v41-editable-regions，导入Jobs.zip只读复现。十项合同、案例参数、初步证据和剩余工作见[V41工作记录](https://github.com/shiyuliuth-del/PLP_Die_Shift_Analyzer/blob/V41/docs/V41_WORK.md)。已发现nu17123有40处固定过孔与RDL几何相接但网络漏连；正在补齐局部空白过孔行的最近RDL接口，保持真实金属/RDL阻挡及用户层序。未宣称V41已完成或已发布。

### V41 实现与阶段验证（未发布）

新增精确DXF回读、B/C公共映射、固定孔局部空层连接、连续包围量证书、串联动区、角度/增删工程字段及取消控制器。所有接口拓扑探查已覆盖附件两新案例：GD55-1105和nu17123均无未生成路径的需重构接口；该探查跳过候选DRC，仅用于定位，不能作为适配/规则通过证据。真实几何与原生规则仍在独立执行。用户后续明确动区颜色只看A区型变前后，因此移除B/C独立违规的染色影响；全局DRC与最终铜良率保持独立。

阶段回归：V38–V41核心53项通过（随后追加A区独立颜色回归）；真实Qt V40、V41通过手动旋转、菜单、串联区、保存恢复、取消及关闭叠加清理。V38静区输出名/孔洞层断言按新ABC合同迁移；V40无关DIE量化回归显式强制重构，另新增自动忽略正反例，不能删除原安全断言。

V41补充：真实多DIE共网发现重复占用已由名义路径共用静态分界修正；端部位置按路径与孔盘的真实交集取得，不能用远处枝杈顶点向路径的投影缩短动区。浮点overlay产生的远小于DBU的毛刺仅在派生分区/刚体结果中以有面积界限的清理处理，源GDS/Q节点不改。新增两项独立回归。第一次Windows两环境通过V41专项，旧V39提示前缀回归失败，已恢复兼容文本，须等待新提交完整验证。

V41末轮修正：新增区首次定位保存为原图seed，已有区按当前完成图形的连接路径映射回名义弧长；手动旋转在圆点模式仍累积已保存方向。A区归因不向相邻B/C扩张。发现nu17123#13分支并集出现数值窄缝，改用“原图减去其他分支”直接构造并在清理后重新验证连通类型；中轴无连通路径时提供铜内可见性后备。私人两个案例需用新源码再次整图验收，不沿用早期纯拓扑探查或旧运行摘要。

### V41 最终本地验收与发布门禁

- 功能头ce37137，运行模块摘要eedbbe9d9483f7aa0b959c1c85e6848454bc7c517c5d843b62922aee53b75398。350核心（348＋两项外部实图补测）、21GUI、两种KLayout后端、17工程，干净聚合41命令通过。矩形连续证书新增斜切/改变零位轮廓的排除条件，未知风险不降灰。
- 两新工程按其保存参数±15μm/±1°及15/15/15μm执行。nu17123的235/235、GD55-1105的155/155接口全部有动区或充分包围证书；名义65/64区有效。整包729/19683组合按完整实际铜依赖合成，12个整包姿态各逐区对照一致。四样式整面刷新；保留真实失败，不将接口覆盖率称为良率。原生KLayout0.30.8，Python3.12.3、Shapely2.1.2。
- 真实Qt复验GD55指定两点与nu17123左侧38个柄，关闭后无残留可见柄/脉冲。完整GUI验证角度保存、菜单、串联区域、取消旧投递与工程重开；A颜色独立于两侧铜，原始和型变后见证分别定位。
- 实际DXF仅边框和A动区/B平移/C静区，零/混合四份文件联合闭合、无重复/正长度重合；所有实体开放。最大边界距离1.14e-13μm。nu17123混合帧一处未连接如实报告，不能把闭合轮廓当已连通线路。
- 源包123文件、1,216,850字节，SHA-256 e5944c542b260ea4ac94bf250171d81d39da8deeed8bac78a170b70b32d4dd55。本地CRC/7-Zip通过。最终Windows头检查及发布回下载必须完成后才合并/交付；记录放PR #25与Release说明，不改写V40标签。性能与未解决边界见V41_VALIDATION.md、KNOWN_ISSUES.md。


## V42 开工与合同变更

基线V41已同步。用户两批共19项要求及确认口径见[V42记录](V42_WORK.md)。新交接集中于[AI_HANDOFF](AI_HANDOFF.md)，旧版重复使用说明从主线删除，在历史tag保留。RUN.bat和BUILD.bat为两个必要入口，未发现额外BAT，不能为清理而删除构建入口。

### 2026-11-16 V42 验收与交接

本轮19项合同及边界修正已实现。规范集中为Agent.md、AI_HANDOFF、DESIGN_REQUIREMENTS、KNOWN_ISSUES；历史重复文档在标签保留，主线保留RUN.bat和BUILD.bat。修复补块实现及专属入口退役。

实图数值头8ae77e5，签名9943f36e075ad5b927f03ff2eaec3582f0423bf4987aebe1f55524782454a53d。A/nu17123/GD55-1105分别158/158、235/235、155/155接口覆盖，152/64/64名义动区有效；19683/729/19683全离散组合各与12整包姿态一致。名义ABC634/250/429条开放折线，两种视图字节一致，闭合无重合。仍有失败候选，不能将覆盖数当适配率；实际时序与范围见V42_VALIDATION。

指定A坐标的真实鼠标验证不误吸附。空铜和浮点布尔失败保留源图并标记；后台在请求时捕获计划，避免前台engine重置后重新规划。共享几何含实际旋转中心；每源离散缓存重复读取不重建。保存门控不把排队/未评估写成完成快照；损坏、空旧侧车恢复设置并连锁评估，跨盘可保存绝对路径引用。最后门控仅影响IO，不改变实图几何规则。

355核心（含外部补测）、23GUI、两后端、17工程与Windows分列记录。发布后把合并SHA、ZIP/SHA及回下载结论追加到研究工作区AGENTS和Release说明，不改历史标签；其他Agent在途分支和旧脏工作树保持原样。

V42最终本地聚合：运行签名`9efcb750740870a3c222a637143b146a48e13f683fa746bf84266a09c6112ccc`，43条命令通过，含355核心、23GUI、两后端和17工程。独立OS进程重开恢复证明不依赖前一进程缓存；源码最终发布仍需等待同头Windows检查。


## 2026-11-16 V43 实测IPC与输入/交互修正

从V42规范main开分支，用户十三项新需求见V43_WORK。最新忽略默认静止、整块随动为显式选项，覆盖V42默认分支随动。实测IPC本地HMAC/JSON，开启先保存并冻结工程，协议/返回状态/批次范围见MEASURED_OUTPUT_API。面积过滤需源索引映射与Q编辑兼容，OAS/GDS共用导入。新输出设置schema5可选，旧工程缺失保持默认。首轮真实GD55调用完成并定位等价中心重规划开销；最终门禁与发布结果见V43_VALIDATION和V43 Release，不能用首轮数据替代最终证据。


### V43 功能冻结与接口交接

功能冻结2371741，运行摘要4344538a1dd2e7a6474003b89bfa7703146875c7c0f38be970b325255b632286。Windows clean/with-cupy工作流43810908425均通过，包括实际打包EXE的命名管道、中心、GDS/OAS、退出及非模态错误。最终同运行摘要的本地45命令聚合通过：366核心（两项外部补测另列）、25GUI、两后端和17工程，记录见package_verification.json。

GD55-1105末次接口验收使用644ff0f，后续只改变接口开启顺序/解除启动保护，几何与输出内核相同。8姿态连接失败0/4/4/3/3/3/3/1，必须保留诊断语义；生产默认拒绝未连接输出。50,000封装I/O专项是层级/内存验证，不能称为50,000姿态重构性能。nul7123原报告死区未在保存状态完整复现；倾斜柄偏置修复和附近真实2/5/10μm下拖已测，不作超范围结论。

新字段缺省兼容schema5；工程开关默认关闭，不能存成IPC自启。批次有独立ID，旧请求不得混入新批次。WindowsOAS校验使用显式关闭的CRC实现，避免gdstk.oas_validate持有句柄导致替换失败；独立读者放验证进程。Linux/Windows和源/冻结EXE均须延续这些回归。只提交源码和匿名化验收摘要，私有GDS、图片、日志和IPC密钥不进Git。正式源码132文件/1,300,594字节，SHA-256 e1e8fecba25ad53de26688e2ab4b859f1d0aad6a4307adec6faa147c3e63d4b8；另附独立接口MD和GD55脚本。

## 2026-11-16 V44 RealDataAnalyse联合发布

从最新V43规范main开codex/v44-realdataanalyse。用户要求独立图形Excel客户端、全部IPC调试、并发与可靠恢复；后续明确直接GitHub联合发布、同包附GD55测试案例，覆盖历史不附图纸规则，仅公开cases/GD55指定六文件。未改其他Agent分支或旧脏工作树。根BUILD构建相邻两EXE，客户端子目录独立RUN/BUILD，冻结启动只查同目录。

关键合同：每DIE Excel按封装ID严格join，输入与任务持久化；输出整批原子提交，丢服务必须重放未提交整批，不能只跳过已完成回执。工程/批次归属检查、同请求ID重试、Busy退避、PID创建时间、有限恢复与日志。正常批量遇确定性几何失败留档停止，不allow_failed。新字段不改变旧schema5工程默认；冻结身份是运行会话辅助字段。20项专项与真实Qt/独立进程崩溃恢复已通过，完整回归与Windows最终头另行记录。

### 双窗口集成门禁

用户已在两个窗口明确要求合并双方进展。另一分支为`codex/reconstruction-continuity`，独立工作树`reconstruction-connectivity`，进行动区/圆点/连续重构与性能修正；当前客户端分支为`codex/v44-realdataanalyse`，PR #28。不能复制或提交另一工作树未提交内容，等待其形成提交后以Git合并保留来源历史。客户端版本号跟随主程序唯一版本。正式联合Release必须包含双方最终提交，重新验证合并后的IPC/工程/实际GD55/两EXE与源码归档；不能把本分支基于V43几何的结果当成新重构算法验收。案例Diagnostic表中的旧失败可能被另一分支修复，发布时须重测并据实际结果更新说明。

客户端功能头b611584的Windows clean/with-cupy完整通过（43827668951），含两个实际EXE、命名管道、Excel到OAS、同目录自动重启与安全退出。26项客户端专项通过。随后以真实merge合入另一窗口已提交的c83c405，联合头626e3d8，未改其工作树未提交文件；42项联合专项/独立进程IPC通过，GD55默认12封装再次完成并逐层XOR=0，Diagnostic仍有折叠失败且旧输出保留。另一窗口后续修复仍进行中，联合最终验收/发布未完成。

626e3d8联合头完整干净聚合47命令通过且父驱动退出0，397核心（2外部条件另测）、27GUI、两后端、17工程，摘要`c47b12de03be82ebdd9e65b8a892f411574a5a6a24f549fc8745fb541bf1680a`。对应Windows两环境43828822278通过。正式Release仍等待另一窗口剩余修复；已完成双方内容不会丢失。

PR #28已普通合并main d93110a，包含双方首批提交，尚未创建正式Release。补查恢复边界：入口JSON直接写出期间可能被读到半段，RealDataAnalyse的RPC及ready等待现在将JSONDecodeError纳入同请求ID的有界重试；非有限数据等其他ValueError仍拒绝。27项客户端回归及实际跨进程崩溃恢复通过，工程schema和IPC协议不变。后续仍与重构分支联合验收发布。

## V44联合收口中的重构增量（待最终验收）

独立工作树codex/reconstruction-continuity合入PR #28/#29主线8c17362，保留完整RealDataAnalyse目录、上下文身份/重试、双程序构建与案例，尚未发布。用户要求本轮联合V44，新增15项UI/DRC需求在V44发布后另做V45。

增加最终铜电连接门禁、局部收窄/绕接、复杂域逐步型变和补偿后联合统计；端点真实归属、共享分支拖动、域身份及浮点缝隙修复。nu17123（8911,5514）真实Qt鼠标线→点→线、另一端不动及既有多分支GUI已通过，完整729离散目录仍在运行。

测试迁移：旧测试要求双运动孔盘继续短接/失败连接保留缺口，已按用户新要求改为验证最终隔离连通铜；固定异网障碍被过孔侵入则明确拒绝提交并要求过滤仍报风险。多端M×F候选数量断言改为全部端点连通覆盖，旧手工身份仍保留。没有把规则违规改为通过，尺寸DRC和电连接分别验收。

V44性能：跳过互相重叠却要求不同刚体位移的积分约束，复用每步点集合，独立纯几何按硬件许可并行；碰撞先做共享窄口切分，避免先进入大型可视图搜索。保留有界CPU回退，本轮无物理GPU提速证据。补偿A/B/C显示拆分采用去除低维交集与DBU网格回退，实际已验证铜不被替换。

聚合发现GUI测试过早退出解释器导致QThread仍运行，迁移测试finally为等待真实窗口和全部线程完成；不强杀，不删功能断言。新的具体证据在V44_VALIDATION；最终验收尚未完成。

独立验收副本cef1017（不读取另一工作树未提交修改）：GD55基线12封装和Diagnostic 12封装全部正常完成；Diagnostic逐个预览/GDS与批量OAS逐层展开XOR=0。两组±15μm/±1°已知异网接触姿态在preview和batch一致报硬失败，batch.end拒绝输出。随包三份Excel仅修改Diagnostic!K1为stress cases，数值、工作表、格式、尺寸、冻结窗格逐项不变；修正案例说明，不再把已修复的旧失败输入写成必须失败。最新几何分支的其他目录/交互问题仍由原窗口继续验证，尚未正式发布。

### V44联合发布候选冻结

双方历史以真实merge保留：PR #28/#29客户端主线及PR #31案例说明，PR #30为本轮重构收口。最终程序摘要`dca2e2dca9f7d57c8e7e0cc49bbbfe206417f42c8583b707d618e806cc73d2ce`；404核心（2外部另测）、27GUI、两后端、17工程且独立父驱动确认聚合退出0；6303cf0 Windows两环境通过。nu17123全部729离散姿态电连接门禁通过（579补偿），12完整帧XOR对照通过；不等于规则/生产良率通过。当前源码包154文件2,092,374字节，7-Zip/CRC通过，实际发布回下载与最终Windows状态在Release记录。

下一轮用户要求先发布联合V44再开发V45；不提前更改V44默认值或UI。V45范围为默认值/工艺折叠与布局、统一当前实际几何DRC、报告移除、结果分析按需计算、避让空间命名、手动偏移对话框、实测自动资源与重构显示/交互性能。保持客户端IPC、工程schema5和双方源包。

为验证实际冻结客户端的Excel依赖，补充--import-data无界面入口，调用与GUI完全相同的适配器；与--run互斥，不改变原GUI或协议。新增gui_v44_gd55：客户端进程自行导入随包三份XLSX，启动同目录服务并输出12封装OAS，独立校验CRC/实例坐标/源GDS哈希，安全退出。Linux源码链路通过；Windows验收将对实际两个EXE执行相同链路，未提前声称通过。

V44最终客户端功能为8ab7735（含无界面Excel导入），PR #31已正常合并main 96da8aa；本分支将main历史并入，双方所有已完成程序保持原提交来源。0c2c047完整48命令退出0：404核心、28GUI/进程、两后端、17工程；客户端摘要`9ee2109eeb879c1c73d1eec5dff881d30ec98906d86f04fdc778a368942476fc`，DSA摘要不变。最终源码包154文件2,093,283字节，SHA-256 6423028156f5ed1b760b2f325f8fadf1049da0a5cd1d83e7cf7d9c07cd6bcf0c。正式Release仍在最终Windows与回下载门禁后发布，不上传EXE或图片。

## 2026-11-16 V45进行中

已先联合发布V44（264218e），保留RealDataAnalyse PR31。V45由codex/v45-current-drc-ui独立开发，未覆盖其他窗口检出。统一当前铜DRC，去除报告和表格专用任务，三方案分析完全延迟到页签访问。新默认和旧值兼容、手动弹窗、资源自动设置同步工程；修复名义帧缓存缺少容差及滚轮即时画面刷新。退役断言迁移见V45_VALIDATION，最终验收/交付随后追加。

V45兼容补充：面积过滤后运行态node_edits会迁回源命名空间；测试比较实际节点和canonical_project保存值，不误以运行态列表为空就认定编辑丢失。两项外部GD55图纸检查另跑通过。当前DRC过滤迁移为真实规则因子，旧概率淡显接触断言退役，宽度概率风格保留。

## V45交付候选与验收

功能头1449b76完成49条干净源包验收及Windows工作流43861651960两种环境；详见V45_VALIDATION。保留V44标签和RealDataAnalyse完整提交。最后只读DIE编号修正已通过GUI V45，最终头等待同一Windows验收；联合源码156文件、2,035,886字节，SHA-256 41b686a99f7fe777a48292bcd566418288c93afe110b728576b2ec411e3c5940。仅源码+SHA和IPC文档/脚本，图片/EXE不发布。后续合并前必须确认主线未前进和最后功能提交检查，实际Release/自动ZIP/tar逐文件回下载后再记录完成。

## V45发布完成（2026-11-16）

PR #32合并main为45b4f6d，标签V45。最终功能头ffb4d06：407核心（2外部另测）、29 GUI/进程、两后端、17工程共49命令全部通过；最终Windows双环境43864525551通过。源码156文件、2,035,886字节，SHA-256 41b686a99f7fe777a48292bcd566418288c93afe110b728576b2ec411e3c5940。Release及自动ZIP/tar逐文件回下载、CRC/7-Zip通过，另附IPC MD/PY。V44不改写；RealDataAnalyse及授权GD55案例完整保留。当前图形整层DRC与A区风险配色是两个概念，切勿重新混用；报告/底部专用表已退役。发布之后只补验收文档，代码/资产不变。

## V46 RealDataAnalyse 项目目录与界面（联合开发分支）

从V45发布验收主线43761e5开codex/v46-realdata-project-ui，负责客户端、同包GD55迁移及相关构建/验收。另一窗口codex/v46-interaction-jobs负责主程序工程/缓存目录、交互与OAS阶段文件；不修改其未提交工作树，后续只合并已提交历史共同发布。

客户端移除品牌/底部说明/生成示例控件，Excel选择与列映射均改表格；信息输出默认隐藏，checkbox控制；工程下方是任务和OAS路径，连接/启动按钮移到栏目底部并以红绿显示结果。源码RUN用pythonw，两个EXE保持GUI子系统。连续进度条自行绘制色带和居中单行文字，按实际阶段与封装任务回执报告，长文本省略并保留tooltip，避免Windows分块/文字错位。

Jobs/GD55取代cases/GD55，六份授权案例输入原样保留（README更新）。客户端选项目文件夹后自动发现工程与Excel，联动同目录预演软件；项目运行中禁止切换。相对路径清单保存勾选/映射/资源参数；外部Excel安全复制到项目，删除行只移除引用；任务、输出和日志均位于项目内。旧任务的运行身份/路径仍严格绑定，项目迁移后新建任务。IPC密钥继续位于用户私有目录，不打包。

局部验证：原27项客户端恢复契约、4项项目目录/移动/输入冲突/真实导入测试通过；真实Qt从选择项目、自动启动/联动服务、勾选与映射保存到12封装OAS完整通过，输入GDS哈希不变，红绿状态/隐藏日志/Fusion和Windows连续填充检查通过。最终联合源码/Windows与发布校验须在双方提交合并后另行记录，不以本次Linux证据代替Windows验收。

### V46 nul17123追加修复（验证中）

- 首行(8914,5497)真实Qt鼠标重复拖入圆点两次复现SIGSEGV，GEOS PreparedPolygonIntersects/STRtree原生栈；不能以仅函数级拖动PASS代替实际事件循环验收。拓扑查询改用每次调用私有几何副本，路径搜索和测距不再给共享源几何附加prepared索引。保留异步约束/良率工作进行回归。
- (8633,2284)在2/0 #5复现把源外周细碎边误当动静界面的长控制线；分叉控制柄排除源外轮廓的数DBU带，仅修正显示，不改变分区铜或导出。27个本DIE离散姿态专项核验。
- 局部约束克隆同时复制auto_following，保持复杂铜整块随动分类。原型修复仍待最终联合源码和Windows验收，不发布。
## 2026-11-17 V46开发中

分支codex/v46-interaction-jobs。统一工艺/设置折叠构造；修复已有区间提前返回跳过手工框选、框选改动使用重构证据失效入口。拖动主动退出工具栏平移状态。Jobs子目录和源文件安全复制、Cache侧车；批次阶段OAS独立读取测试已通过。复杂多孔刚体空间证明及并行包围量预检已接入，尚需实图与完整回归；没有发布或声称7项全部验收完成。

V46客户端最新界面指令：删除工程、任务记录和最终OAS三行输入；仅选择项目文件夹，工程自动推断，任务和输出使用该项目内默认路径。手动IPC模板仍自动填充对应路径，正常工作流无需用户输入。

V46联合补充：7a9e18a移除工程/任务/OAS三行；0c6e42d已合入另一窗口2900b92及工程目录识别修正，双方历史保留。首联合Windows94fae5b检查在旧GUI工程保存用例失败；只读刷盘句柄改为rb+（两窗口独立定位到同一修复），保留原失败证据，新头重跑。新增客户端5项项目契约通过，手动勾选变化必须重新导入，读入前再次核对Excel摘要。GUI和自动化日志均归对应项目。

Windows后续验收暴露测试根目录的8.3短路径与resolve后的长路径比较不一致；生产代码两端均resolve，已将两个项目测试的临时根目录也先resolve，保持“文件必须仍位于新项目内”的断言，未跳过检查。

V46追加：私有几何查询后nul17123首行10次真实Qt圆点拖动正常退出；外周控制线27本DIE姿态无脱铜。往返测试发现混合分叉的圆点被线优先返回遮蔽，现同时保留线和点，并从真实端孔弧长开始编辑。新增独立点选不跳转回归，GUI V41通过；最终联合Windows/干净源码仍在进行。
V46客户端追加界面要求：底部无文字checkbox与进度条同行，资源参数上移至连接与工程最下方；默认共用列映射，取消后按所选Excel行分别编辑与保存映射。import_files新增可选profiles映射表，旧profile入口兼容，SQLite记录实际每文件映射并在继续任务前核对。新增真实不同工作表/表头行/列名导入与Qt点击行切换、模式来回切换、重新打开项目验证。

客户端无路径输入后的失败恢复补充：新任务导入成功后才更新项目的当前任务指针；列名/工作表错误或读取失败保留上一有效任务入口，避免用户因隐藏任务路径而失去继续旧任务的入口。真实GUI增加错误导入后保留原记录、修正后继续的回归。

V46客户端验收汇总：7e66532干净源码50命令退出0，420核心（2外部GD55另测通过）、30GUI/进程、两后端、17工程，运行摘要98655362e7fac0dd219222d451cc99603896aa565ec6684ec0c4ead307f49b67。7486634客户端功能头的Windows clean/with-cupy（43997048900）均通过，实际双EXE与GD55全链路完成。完整范围与失败修正见[V46客户端验收](V46_CLIENT_VALIDATION.md)；该记录不替代另一窗口后续重点组合范围等新增功能的最终联合验收，尚未单独创建Release。
V46最后专项：混合控制柄修复后nul17123真实Qt三轮“入圆点→反向拖回→再入圆点”正常退出。松手后的forced变更曾使整面名义路径失效，现以源索引/owner/mine/all-via/几何/工艺分键缓存，未变源不重新追溯并保留路径身份；容量有界。复杂铜判定同时计入相连固定孔，新增一运动孔+多固定孔的整块随动证明用例。完整源包回归发现旧点选合成夹具缺interval/length，已补齐真实描述字段，保留原“选中侧正确”断言，11项连续性与40项本轮/旧版核心通过。

V46用户追加范围合同：重点/全部用于原铜DRC、宽度/重构汇总与模型良率。用户确认重点含零位并归一化组合权重，不外推全输入。新增evaluation_scope与4项独立数学/访问集合测试；真实Qt双DIE重点7/全部9切换、旧结果拒绝、工程重开通过。前一功能头f583ad7的Windows clean/with-cupy已通过43996347436；新范围修改须重新完整验收，暂不发布。

新增范围后的Windows43999381492揭示旧GUI V35/V36夹具隐式使用默认重点范围，却断言完整grid算法。将这两个专测完整积分/采样控件的夹具显式切为“全部情况”，原grid、帧对象复用、概率标签及导出断言保留；默认重点与7/9切换仍由独立gui_evaluation_scope验证。不是把重点模式误标为全范围来通过测试。

同一范围迁移还影响GUI V27的稀有尾部淡显夹具：保留默认重点分页断言，随后显式进入全部情况再执行原尾概率上界/淡显/显隐不重算断言。重点离散归一化概率不再冒充原全输入连续尾概率，默认重点权重已有独立数学回归。
重点范围补充回归：∞条件良率沿用最近有限分布（与当前姿态二值接触分离）；重点宽度事件以32姿态分块编码，避免大目录单个超大整数影响工程持久化。6项范围测试通过，包含17 DIE多块概率聚合。

客户端最后并发复核：批次取得服务独占权后、首个封装提交前再次核对工程冻结身份、项目路径和batch_owner，关闭另一客户端恰好在prepare与batch.begin间切换工程的空窗。独立竞争测试确认零封装提交、旧OAS字节不变并安全取消本客户端空批次；不修改别人的批次。
新范围合同迁移：GUI V27的连续概率证书、V33–V36的全输入采样/网格与V39的全输入重构良率现在显式选择全部组合，保留原数值/显示断言；默认重点与重点条件良率由gui_evaluation_scope覆盖，不能把两种概率口径混为一谈。

V46重点模式下全范围积分网格/采样控制置灰，切回全部恢复原值；计算键也排除重点模式不用的积分节点。范围与竞态Qt回归通过。ce37ac0 Windows失败定位为V35旧GUI断言仍默认重点却期待全范围grid，已按新合同显式设置all，保留原断言；V27/V33/V35/V36/V39逐项重跑通过。

发布冻结后的可选分页优化（仅保留在本分支，未进入V46）：记录刷新只读取元数据和按主键定位的200行，不再在GUI线程逐秒GROUP BY扫描整份封装表；深页用seq主键范围替代OFFSET扫描。实时计算计数继续由后台任务回执更新进度条，分页显示持久任务状态和总条数。原403条/3页GUI回归保持。
V46最终功能验收：双方功能头5d22a7b；运行摘要0f313ea3f678cbce7e16126d5f3efdb2fdcf747622856b1a9c4e75240c0162a9。最终冻结副本430核心（2外部另测）、31GUI、2后端、17工程共51命令退出0，已核对与当前代码一致；Windows44002632393和44002366720双环境成功。最终重点模式nul17123三轮真实圆点往返退出0，三个异常非零姿态在最终补偿铜上无控制线脱离或硬连接失败。源码158文件2092436字节，SHA eabb59883a0c7155ac6b7d5e67be41eb95fadce6edfc1da2fec69483ecadfbc8；待正式发布回下载后再写资产完成记录。

V46已发布（2026-11-17）：PR35合并d693a7d，V46标签不改写。Release源码/SHA/API文档/验证脚本和自动ZIP/tar回下载逐文件匹配标签，CRC/7-Zip通过；158文件2092436字节，SHA eabb59883a0c7155ac6b7d5e67be41eb95fadce6edfc1da2fec69483ecadfbc8。本提交仅发布审计，不改运行代码。另一窗口冻结后新增7529ff4台账分页优化仍在PR34，未纳入V46，不删除该分支，留后续版本处理。
V46客户端窗口最终回下载：标签d693a7d包含所有用户要求的界面/逐Excel映射/项目目录功能及双方提交。正式158文件ZIP、自动ZIP/tar、独立MD/PY逐文件匹配标签，SHA/CRC/7-Zip通过；V46 SHA为eabb59883a0c7155ac6b7d5e67be41eb95fadce6edfc1da2fec69483ecadfbc8。7529ff4额外分页查询优化晚于联合冻结，保留后续草稿，不改已发布标签与资产；其未完成宽回归不计入V46验收。

## 2026-11-17 V47开发

从主线e9c91f7建立codex/v47-measured-reconstruction，保留PR34分页草稿。实测改为空工程可启用、忙时排队、连接快照就绪后等待单指令，不再先完整评估。GD55两处已在旧算法复现并用真实Qt往返拖动验证；调整共同运动端自动主干但保留手工分叉自由。禁布区进入实际铜快速门禁。重点新合同只同步覆盖各DIE非零局部状态；解析权重、GUI范围/保存与旧测试迁移见V47_VALIDATION。待最终干净源码与Windows验证后发布，不提前声称完成。

## 2026-11-17 V48客户端开发

从V46主线保留并合入PR34的台账分页草稿，再合并另一窗口V47主线e51df6e（PR37），未复制在途工作树或改旧标签。本轮实现计划任务、实时会话、表格拖动/行号/逐DIE偏移、默认无超时、精确实例匹配及Output唯一结果；临时OAS/锁/快照与旧结果留Cache。已通过19项客户端目录/计划专项、真实Qt交互、双项目24封装实际客户端顺序输出。完整聚合与Windows结果另行补记。
V47发布完成：PR37合并e51df6e，标签V47。最终18d9104的437核心（2外部另验）、32GUI、2后端、17工程/52命令退出0；Windows44011582820双环境成功。源码158文件2097713字节，SHA beb7c1813778e03ebf2cf09e156c2fb620928d7fbe0f8a821e20ec715d687cfb，实际Release及自动ZIP/tar逐文件回下载验证通过。当前仅补验收文档，不改已发布程序。保留PR34草稿和所有旧tag。

V48最终验收：功能代码0e59a09，运行摘要0f7029b52165ea81b6fef1532725b195368e36753fab03bd69dc0e5fc126691f。451核心（2项原始外部图纸另验）、35GUI/进程、两后端、17工程，共55命令退出0。7be169d的Windows44016068299 clean/with-cupy全部通过，含双EXE两项目计划/三实例和GD55 OAS。首次Windows失败为测试8.3路径及日志句柄清理，修正后完整重跑；不降低断言。源码163文件、2119979字节，SHA aadace500c667c0d1a621b78472d41f11148b45e8e13d59b8aa51ee0c01a6c56。后续仅验收文档，正式资产发布后回下载复核，不改旧tag。

V48发布回下载完成：PR39合并main为8536446d86c2329e743eade38a951488c11734d2，标签V48。实际Release ZIP/SHA、自动ZIP/tar、独立API MD/PY逐文件匹配标签，CRC/SHA/7-Zip通过；163文件、2119979字节，SHA aadace500c667c0d1a621b78472d41f11148b45e8e13d59b8aa51ee0c01a6c56。验证记录见V48_RELEASE_VERIFICATION.json。PR34的1c3b859与V47 c62287f均为V48祖先，双方历史已保留；本提交只有发布审计，不改标签或运行代码。

## V49联合开发（2026-11-17，尚未验收/发布）

本窗口基于main30224fb，分支codex/v49-drc-rulers-reconstruction，进行用户14项测量/尺寸容差/失败诊断/分页/严格旋转框选/自动截面及并行排线选区。另一窗口已发布V48，标签不改写。当前7项新核心针对性回归通过；全量回归出现旧合同断言，正迁移并补GUI，不能宣称完成。GD55两处原因为中心到代表点的方向偏置与分叉独立斜切；轴向/沿源边界选路和真实固定孔中心优先后两处已生成正确方向的相对截面，实图全交互仍待验收。

直接读取另一聊天用户原文确认“允许直接同步并协调合并”。双方V49文件归属：本窗口measured_core.py/measured_ui.py/measured_issues.py/partial_output.py及其测试；另一窗口oas_stream.py/oas_errors.py/RealDataAnalyse/Jobs/GD55。批量显式output_policy=omit_failed_regions保留未失败铜，partial_output/omitted_region_count记录真实局部删除；严格默认保留。DRC条目bounds_um为当前GDS坐标，die_ids为1起编号，无归属静态[0]；package_relative_bounds_um以名义封装左下角为原点，批量有top_cell_bounds_um。task.get首128条+issue_catalog，task.issues(offset,limit≤512)读全部SQLite持久目录；不按2MB消息上限截断结果。待接口提交后对方只merge已提交历史，双方共同通过最终Linux/Windows/真实压力用例再发布。
## 2026-11-17 V49 RealDataAnalyse问题标记协作

用户授权两窗口直接同步并协调合并。客户端窗口分支codex/v49-realdata-error-output负责oas_stream/oas_errors、RealDataAnalyse和GD55扩展案例；预演窗口负责完整实测DRC/连接问题目录、明确DIE归属和移除失败位置后的可输出快照。已向该窗口发送具体接口约定，正式发布共同用V49，不能改V48。本轮旧严格门禁须保留默认；客户端明确请求output_policy=omit_failed_regions，不能把allow_failed当成成功绕过。Store的可选error_layer及add(errors,die_count)已通过KLayout/gdstk双读者验证，完整应用接线及联合验收仍待完成。

V49客户端/案例进展：Store.add返回逐封装ERROR矩形数，客户端显式协商omit_failed_regions，检查完整DRC/已裁剪证据及逐项与最终标记计数，只把完成的局部输出列为“已输出（含问题）”，不吞通信/磁盘异常。27项旧客户端契约、3项新续跑契约、3项双读者OAS标记检查通过。用户补充普通偏移后，三份GD55 Excel新增Ordinary60（180个独立DIE XYZ）、Stress42和FailureRecovery6，原Measurements/Diagnostic值、样式、格式和窗格逐项相同；实际解析器核对所有表/坐标/中心。三组ForeignPadContact在V48严格模式真实失败，参数及复现步骤见Jobs/GD55/README；未提前把尚待联合实测的新接口说成已通过。

V49主程序补验：旧合同断言已迁移至当前尺寸容差/完整实测DRC/失败可见诊断，不删除有效边界。修复未configure的PreviewEngine与开宽度后的默认容差差异；机械净距进入完整DRC及跨DIE因子，远端包络证明独立以免额外笛卡尔积。DRC分页保留完整画布目录。实际GD55两点源方向和两端独立拖动/滚轮已Qt通过。有限候选native严重度只比较动区/接缝，不把固定端原有不可修规则误当成每个候选都失败；全层DRC仍检查全部铜。实测共享有界64MB几何缓存；联合场景有界流式并行，失败回退不写完整分析帧磁盘缓存。完整468核心候选和追加47联合专项通过，长GUI/Windows尚未最终验收。另一窗口负责最后PR/双Windows/联合V49 Release，必须等待双方明确可冻结。

V49客户端补充验收：候选Ordinary60实际客户端完整通过，180组独立XYZ、60个摆放坐标和20971个ERROR矩形逐项匹配全部问题分页与DIE子Cell，无连接失败，源图不变。Stress候选40/42已计算，035/036（DIE2/3的100,-100,3°）拓扑求解耗时较长，保留全部案例交主程序优化，不删除慢例。为避免晚导入版本混用，用受管v49-final-integration检出、codex/v49-joint-release分支合入后续主程序；原规范检出中的候选压力进程保留运行。最新RDA真实Qt再次验证默认Ordinary及八项清单，尚待主程序冻结与完整最终验收。
V49性能追加：STRESS035/036旧候选长时间停在拓扑修复。cProfile定位visibility回退；实际端点在域外或分属不连通域时仍构造大量边，新增严格covers/分量的数学提前拒绝；有效域仍以原图覆盖核验。可见邻接图改为按需A*校验边，不预先穷查所有远边。STRESS035在开启cProfile及并行机器负载下63.879秒完成，DRC554/连接失败4，部分输出明确保留失败事实；DIE3仍验证。共享求解器联合scene并发已撤回，避免新原生风险，逐源并行保持；拓扑检查增加阶段进度。68针对性测试通过。两次带异步线程栈采样的退出139原因尚未最终确认，停用异步采样后须以正常运行重复验收，不能把无重现等同根因已修复。

V49主程序d0d4397已确认功能冻结：476核心（2外部另验），gui39原600秒限时内正常退出0；新GUI/实图两点及38/40/41/42/42_branches/45/47专项通过。STRESS035/036新算法完整完成，约64/61秒含cProfile；不删除慢案例。联合集成窗口接管最终干净聚合/全实图/双Windows/PR/Release，冻结后本窗口仅补文档；最终失败才解冻修复。

V49最终GUI旧合同迁移（仅测试）：gui_v26改为从独立缓存清单验证缓存仍复用/清除，取消旧tooltip数量和渐深色断言，实际行色不受缓存数量影响；四列及729状态分页/锁定DIE/足迹工程恢复保留。gui_branch_integration按已删除静区/清空/左右按钮验证其不存在，保留真实框选、工程保存、清除手工切口和派生证据失效断言。两套真实Qt均PASS且正常退出，运行代码仍d0d4397。

V49冻结生命周期追加：f901c56 Windows clean双EXE全通过，但with-cupy一次客户端批量返回1，旧用例未保留错误回执，根因未知。ac11a6c增加失败result.json/项目日志，独立附件去掉无效allow_failed示例并通过GD55八姿态。验收驱动再增加六轮全新两批次/关闭/同目录重启，任一轮失败即整体失败，不能以重试通过掩盖先前失败；运行代码保持冻结，待Windows证据后决定后续修复。

V49六轮复现：44040022940 with-cupy通过，clean第6轮抓到OperationalError: database is locked，batch.submit进度38。根因范围已收窄到共享问题目录首次初始化/并发短写；主程序窗口负责目录锁等待/事务/取消测试，本窗口新增客户端TimeoutError整批无重复补算与非锁磁盘错误保护旧输出回归。正式发布继续等待实际修复后的完整重验，不能以另一环境成功代替本环境失败。

V49再次解冻仅目录并发：强化六轮真实Windows在clean第6轮复现SQLITE_BUSY，旧write本机30×8首次写入复现4次并定位journal_mode=WAL。采用按路径短事务门控、已WAL不重设、跨进程锁有界且可取消等待、原子回滚/显式关闭；非锁错误保持错误。export.gds须复用预览完整catalog，不能把首128行二次持久化为全部。19项专项及GUI43通过，窗口间配合补客户端TimeoutError恢复与非锁磁盘错误保护。后续必须跑新完整源码及双Windows，不以先前PASS覆盖该已复现缺陷。

V49发布决定：用户明确要求停止检查/复核并直接发布。最终功能头b0299ad，目录锁竞争已修并通过240次首次并发写入、19目录相关专项及真实GD55导出347条完整分页；485核心（2外部另验）、38 GUI/进程、两后端、17工程，共58条干净源命令正常退出0。向最终Windows44045057121发出取消请求，不将其宣称完成；按用户决定不做发布后回下载。保留此前失败、修复及已完成Windows候选记录，联合PR41正常合并发布，双方提交完整保留。

V50客户端适配：用户要求实测OAS芯片边框随DIE偏移/旋转，ERROR带实际方向。与主程序窗口约定marker_corners_um为当前姿态绝对四角、marker_angle_deg为说明；主程序负责边框变换/见证方向，本窗口oas_errors/oas_stream直接保留四角，不再旋转。跨DIE共同标记几何一致、各归属子Cell分别写；旧bounds回执兼容，坏四角拒绝；格点极细标记沿自身轴保守扩展，方向及覆盖保留。15项一次针对性检查正常退出0，含双读者/自定义中心/边框整数XOR/TopCell平移/持久回执；完整应用与Windows留给V50统一集中验收。详见V50_OAS_CLIENT_CONTRACT；不单独发布，不覆盖其他窗口未提交内容。

## V50开发（2026-11-17）

PR42先保留旧上传分支2ae38a3历史，以main文件树合并（旧入口/CuPy全量打包会回退修复）；删除已合并远端，只留main，然后基于9a639e6开发。合入客户端275f7d7旋转ERROR四角/旧回执兼容。用户新增DRC实际列、两次单击吸附标尺及全局分类显示/检查，均同轮处理。发布前仅一轮集中检查，失败只补受影响项；不反复全量回下载。
V50客户端追加FAIL层：按用户新要求仅为connection_failure_count>0的断开封装写真实封装轮廓，Store新增failure_layer/failure_outline及逐包/汇总failed_packages；ERROR与FAIL不占用源层、不相互重叠编号。正常/DRC-only不进FAIL，TopCell只施加封装摆放平移。客户端检查逐包、最终及恢复提交回执，显示FAIL计数，旧断开任务缺FAIL不得覆盖旧输出。19项针对性检查通过，补旧任务恢复门禁后FAIL专项5项通过；非矩形封装/阶段与最终文件/双读者/旧目标保护均覆盖。真实GD55检查已补FAIL轮廓XOR，由另一窗口合并后统一集中运行和发布V50，本窗口不单独发布。

V50集中轮：核心497项首次包含5个失败（3项旧同步重点/缓存字符串断言，实际宽度取值及无动区刚体断开2项实现问题），修复后仅12项相关检查补验。新Qt及范围/分叉/严格框选旧Qt通过；nul7123四源27姿态与两点真实鼠标通过。实测完整删空铜boundary=None已修，GUI实际量测不再拖慢批量且带取消。GD55 FailureRecovery6补验退出0，3个FAIL封装、2424 ERROR矩形、全分页/真实边框/零位XOR通过。Windows待本轮单次CI，不重复扩大压力/复验。
V50 Windows首轮44059517126在旧GD55界面测试的729重点评估超时，新V50/IPC均通过。针对热点将重点状态计数因子化，仅投影所选DIE依赖组合，并避免生成表格量测；原完整帧729逐项一致及相关8项、本机实图GUI通过。补查同时修复关闭DRC类别后旧机械/窗口计数仍可能残留的问题。继续CI采用resume_v50跳过已通过套件，不增加完整重验。

V50收口：Windows首轮/续检通过的阶段保留，44064547813仅尾部与失败项，clean/with-cupy均success。最终仅补双DRC栏目展开状态保存兼容的本机单项验证，以及文档/复现脚本；不再追加全面检查。PR43合并与V50源码Release由主窗口执行，不改V49标签。

V51实测/客户端协作：GD55测量输入移入Excel/，单表Measurements、三份工作簿各36个相同封装ID、6×6；依次递增有效偏移、随机方向和角度，034/035/036使用实图异网孔碰接，原输入只读。工程保存容差0.5μm与最小面积1μm²；模板GD55_Template.gds以原坐标附一次分道和MARK。计划/恢复绑定模板摘要，项目移植、隔离旧目标和Output唯一OAS保持。ERROR用四边多边形，极细形状直接量化丢角时用精确角度的局部Polygon引用。客户端保持有界前置队列，OAS形状编码在写锁外；大批次以独立进程隔离几何后端，模组内锁不跨进程，遵守CPU/内存预算及合作取消。线程基线36包约533秒，实际FAIL仅034/035/036，模板一次，直接斜边ERROR 250/644；首次几何运行完成，随后检查脚本变量覆盖问题已修，进程版完整新回读仍在执行。受影响67项专项已通过，最终统一合入主程序独立开发后再发布V51，见GD55_MEASURED_CASE。

V51客户端定稿证据：在同目录两个实际源码程序走Excel导入与出图，线程基线532.69秒，最终名义路径只预热一次的独立6进程483.15秒；形状编码锁外、共享内存限额和有界预提交，内存耗尽按实际路数降并发。早期按单路限额导致最大偏移触发MemoryError，已改为共享限额；真实18包成功、合作取消保留旧输出。最终GD55成品36包，只有034/035/036 FAIL，644 ERROR中250个直接斜边及80个微角旋转多边形引用，完整IPC分页36份；模板一次/4项文字、输入摘要、518次非ERROR图层整数XOR全部核对。旧观察脚本的KLayout区域计数会合并覆盖，改为gdstk原始多边形计数，并对保存成品与在线分页重放通过；不冒称旧脚本自身退出0。最终证据与时间见GD55_MEASURED_CASE；功能代码交主窗口合入后完成联合验收及发布。

V51：[当前使用说明](V51_使用说明.md)。方向键仅在版图画布内平移，K 标尺与中键平移共存。手工框选的直线边界优先，草稿与已核验铜分开；旧工程布尔筛选迁移到三态筛选。
V51兼容修复：用户在没有Python klayout模块的环境中创建Excel任务成功，但模板引入的直接导入令batch.begin中断，V50仍可用桌面KLayout。模板读取改为复用现有native_backend的固定template_shapes操作，保留绝对坐标、层号/层名、路径轮廓、孔洞和文字。实际隐藏模块、自动选择已安装桌面后端，旧版复现ModuleNotFoundError；修复版以同一SQLite任务和相同工程身份继续，两个封装及GD55模板一次输出、4个文字、CRC、旧输出归档和输入摘要全部核对，两个应用正常退出。17项诊断/模板定向测试通过，另外强制桌面后端通过原有命名层与层级模板回读，交联合V51合并。

V51 收口：保留 PR #44 首轮 Windows clean/with-cupy 验收 44219952296，后续改动只执行受影响的 Windows 验收 44224056447。本地 Qt 验证关闭自动计算仍能在有未应用编辑时切换极端姿态和复原，使用已应用的重构设置。拖动仅保留最新后台请求，指针控制柄先更新；真实中键事件在人工暂停几何线程时仍能平移，Escape 后不会应用晚到的几何。另做双端、四种连接样式、合并分叉与模板专项检查。

V52实测客户端：新建工程预建主程序Cache与RealDataAnalyse固定目录。GD55三份Excel和模板按字节原样迁入，客户端自动发现Excel和唯一模板。新任务及计划的记录、快照、诊断目录、日志和最终OAS按项目归档，已有任务保留原路径续算。普通任务成功提交OAS弹窗，计划任务在队列表格报告完成。55项专项单测、普通与计划Qt界面回归、Linux双项目真实IPC队列（4封装、模板、OAS CRC、源图不变）通过。实际主程序保存已走通固定目录断言；该入口之后的既有gui_smoke极端范围断言由V52主程序分支统一处理。

V52：高风险筛选保持零位、单 DIE 风险、DIE 对靠近/远离及同包风险组合。两个表格实时分页默认 500 行。短边过滤绑定几何版本，重构默认 DIE 内随动并保留实际拓扑核验。局部几何只准备选中组合的投影状态，补偿核验批量序列化并分别查询物理层的异网图形。

V52 核对：GD55 极端/重点/全部含零位为 14/729/19683；极端重构本机约 130.12s，联合扫描约 17s。36 封装批次回读通过，FAIL 仍为 GD55_034～036。首轮 Windows 44243232379 已通过模板与联合批次，V52 单轴专项 44243982919 两环境通过。续检复用了已通过步骤；GD55 旧切口用例显式选择自动策略，短边后的 Q 编辑保留显示索引与源索引之间的映射，单独检查保存重开及清除编辑。

V53：拖动反馈从完整核验解耦，关自动计算仍可获得绘图草稿，迟到帧不能覆盖当前编辑。最终铜形只绘制一次，零位按当前离散目录聚合动区严重度。nul7123（6924, 3397）检查覆盖私有图纸的零位与两颗 DIE 同步的 26 种局部状态。旧图层 2/0 的目标铜在部分姿态存在显示接缝，也有真实连接失败；用最终铜和动区状态分别验证。

V53 实图交叉验证：两颗 DIE 同时取 DX −15 μm、DY 0 μm、θ −1° 时，旧分片绘制留下约 0.302 μm² 未绘制铜，并将一整块铜画成两部分。新版实际 Qt 图元与最终铜轮廓逐顶点一致，三段动区均为绿色。两颗 DIE 同时取 DX 0 μm、DY −15 μm、θ +1° 时，同位置所属铜仍有一段连接失败，Qt 保留红色诊断。本机同图纸 16 次独立求解器构造的中位数约由 125 ms 降至 1.3 ms，仅计构造时间。

V54：最小内角走最终铜外环，候选只判首个相关角度见证。nul7123 的三个目标铜形为 2/0 的第 6、12、14 个图形。检查零位及 26 种同步、26 种反向姿态，共 53 种。目标铜形均保持单片、原孔洞数、真实端孔接触和各动区可辨的控制柄。实图 Qt 检查在一个原先异常的姿态分别拖动了两处动区的四个柄，另一端区间均保持。有限姿态不代表整个图纸无 DRC 违例。

本机对同一组五种非零实图姿态比较 V53 与 V54。预热后单姿态中位数从 4.18 s 降到 2.86 s，六个代表姿态含首次初始化用时从 41.05 s 降到 34.41 s。近邻线距阶段在相同铜形上对照相同线距与冲突状态，中位数约 185 ms 降到 160 ms。


## V55 导入、边界与固定过孔

同步 V54 主线开发。GD55_1119 用户图纸保持在校验环境，源码包继续只含两套应用、Windows 构建入口和此前明确授权的 GD55 示例。旧工程显式自动计算选项按原值恢复，V55 新导入未保存图纸默认关闭。联动策略新增字段缺省为关闭，原自由框按原方式加载。

## V56 GD55_1119 随包案例、交互反馈与重构性能

基于最新 `main`（`e32fe80`）开分支 `codex/v56-gd55-1119-fixes`。按用户指令将 `Jobs/GD55_1119` 纳入公开随包案例；修复 `(670, -1854)` 双 DIE 跨缝拖动与 `(1211, -1769)` 拐角短弦截断、框选动区删除与左边框选创建；新增框选模式十字落点标记；完善关闭自动计算时各类编辑的画布虚线标记与状态栏反馈；单击多动区图形自动隐藏视野外弹窗并向量化布局；优化 `RoutePlan.section/partition/choose`、`FixedRules` 共享层索引及 `native_backend` 缓存，在 `GD55_1119` 上将冷规划由 24.3s 降至 9.1s（2.67x）、非零姿态由 27.0s 降至 8.4~10.7s（2.5~3.2x）、多动区缩放点击降至 ~48ms。新增独立回归 `tests/test_v56.py`。PR #50（`4c10be1`）已合并并发布 `V56` Release（Windows clean/with-cupy 双通过）。

## V57 随动诊断、复杂铜面动区、低概率低亮与层叠选中列

基于 `V56`（`4c10be1`）开分支 `codex/v57-follow-lowprob-select`。修复 `GD55_1119` `(-1858, 237)`、`(-1149, -229)` 随动失联原位红影与离散扫描固定过孔联动；合并 `(-1696, -2198)` / `(-1698, -1919)` 相邻窄动区并限制宽面斜切倾角，消除边界交错及 `(-1875, -2227)` 虚假 `最小内角不足` DRC；实现重构低概率极端工况填充与 DRC 低亮弱化；被忽略图形自动清除全部动区；完善关闭自动计算时的多步操作分类高亮/画布标签与随动浅紫配色；层叠表新增「选中」列（默认仅固定 RDL 勾选）；跳过仅含忽略图形失败的冗余回退求解（`GD55_1119` 3-DIE 非零姿态降至 8.0s，较 V55 提速 3.37x）。新增回归 `tests/test_v57.py`。

## V59 双运动端孔、孔盘保留与后台状态

从已发布的 V58 主线合入。名义双动区和删去任一侧使用同一套运动端孔身份；右键删除和工程恢复保留旧字段。合成偏移可通过 RealDataAnalyse 独立实测进程驱动 SH22，回读 OAS 实例及 ERROR。联合包内提供合成 SH22 工程和测量表，实跑输出另行交付。

V58 实测：按芯片目录读取 CSV/XLSX，使用重复行列号与名义锚点配对，自动匹配工程 DIE，保留原始偏移、用实际全局中心生成姿态。对用户单芯片附件本机复验读取 13,924 行，10,396 有效、3,528 明确测量失败跳过；原始测量未入库。SH22 随包为 400 合成封装，真实双程序导入全部并抽样回读芯片中心。线程/内存0自动，完成进度保留时间。诊断按最小外包 Polygon 分 ERROR/ERROR2 并保留 FAIL。13,924 封装的独立写盘测试中阶段全文件复制从219次、138,281,396字节降到10次、2,738,913字节。该测试仅衡量OAS写盘。修订V50用于手动切口的测试夹具，保留直线/材料范围断言并明确验证V57忽略线路移除动区的现行行为。

V58补充本机验收：GD55原36封装的生产入口仍完整提交，034/035/036进入FAIL，ERROR与ERROR2按完整分页目录分别回读，580个诊断Polygon中541个直接格点斜边。界面确认生产DIE数量来自芯片目录，即使预演工程返回不一致数量也不会覆盖。

V58 Windows clean/with-cupy 首轮实测与前置回归通过，停在 V54 把相邻窄区视作两个动区的旧断言。用户确认现行合并行为符合要求。只迁移该测试，继续核验合并区域、材料分区守恒、固定归属缝、端点权重和远端控制柄，预演算法保持不变。

V58 Windows 从源码包构建两软件并通过 SH22 的 400 封装导入与抽样实际芯片中心回读。测试随后遇到 PyInstaller 启动进程尚未释放项目日志和 EXE 文件的清理竞态。SH22 验收脚本按已验证的 V44 做法，等服务与启动进程退出才删除临时目录，软件本体不变。

V60：SH22机器数据的文件夹标识顺序与先前合成工程保存顺序不同。改为从机台理论中心确认物理DIE，不依赖名字和静态顺序。导入局部坏行和缺测有隔离，重复合并、偏移恢复和完整警告持久化。用用户提供的原始CSV本机验证了创建任务及逐条姿态，真实输入不纳入Git。SH22样例仍400个合成封装。KLayout环境变量问题按用户确认不再复现，本轮无后端改动。

## V61 动静区 DXF 与 SH22 运动归属

从 V60 主线同步后开发。工程 schema5 无需迁移，旧图层、参数和节点设置保留。前版本结果缓存重算。Linux 用实际 SH22 工程分别移动两颗 DIE，三处运动过孔按预期归属，抽查的两组姿态均无连接硬失败。SH22 名义 DXF 回读含 92 个 CAD 块和 3 条独立闭合边框，ezdxf 审计无错误、无修复。合成回归覆盖重复及部分重叠、多轮廓同块、源图形隔离。Windows 与正式发布另外记录。

## V62 统一构建与图层多段线

基于 V61 主线。根目录提供联合打包入口及两个独立启动脚本。工程 schema5 保持，显式框选设置保留，旧接触标记展开状态迁移到 DRC。名义 DXF 保留每源图形每层的 CAD 块，同块内的相接线段合成长折线，闭合环无需人为切成两段。回归覆盖实际 DXF 回读、过孔类型与连接目标、新工程工作区以及两个启动脚本的 Windows 运行路径。

## V63 实测直出与测量表发现

基于 V62 统一启动器，在实测批次增加可选名义 Cell 引用、项目及计划阈值、测量表自动发现与封装跳过日志。SH22 联调包含共享原图引用与严格阈值边界的重构引用，验证实际 OAS 位置、输出 CRC 和预演进程退出。生产测量附件使用正式导入入口逐行核对，完整成功的封装与入库记录一致，数据只在本地读取。

## V63 工艺栏目、实测执行与重构耗时

从 V62 主线开始。三项工艺规则的位置变更无需工程迁移。实测模式的中间进度计算退役，保留 IPC 任务终态、后台取消和内存检查。重构复用计划内的名义分区、截面与切向量，再按姿态做铜形检查。Linux 回归覆盖工艺栏目、工程恢复、进度条显示事件、GDS 与 OAS 实测输出、并发和取消。

按本轮追加要求撤回 V62 的块内拼接，恢复 V61 的开放多段线实体输出。边框名称、闭合参考轮廓、CAD 块、重叠去除和写出回读校验保留。

## V64 运动孔盘随动开关

单独接续 V63 联合版本。新增默认关闭的工程选项，直线截面限制覆盖自动规划、手动框选、拖动与导出。旧工程零弧长圆点沿原连通路径迁移，固定侧切口在仍然有效时保持原位。缓存包含该选择，关闭自动计算时仍单独应用这项限制。

追加 APD 23.100 配对导出、Delete 源图形编辑和按工程缓存的撤销记录。用用户的 APD 模板和 GD55_1119 检查运动范围及全封装输出，分别得到 14 和 15 个区域，规则与轮廓名称一致。原始模板未提交。Linux 交互回归检查删除标记、恢复、重做、参数保留、工程重开及缓存清除。

## V65 实测客户端交互

在 V64 主线保留最新版两个启动脚本。新增默认未勾选的忽略阈值开关与三位小数输入。Qt 回归覆盖保存重开、阈值禁用、可见标签刷新和隐藏时仅写日志。重试回归在第三个封装超时后完整重放，进度计数保持单调且发布前保护旧文件。

## V66 动静区图层/自动JOIN、延迟删除、实测提速、多动区流畅度与一阶拐角修复

在 V65 主线基础上完成 9 项 V66 需求及 SH22 一阶拐角弹窗修复：动静区 CAD 块内部实体赋予对应 ABC 图层并新增默认关闭的「动静区自动JOIN」；工艺菜单默认全展开、避让空间默认间隔改为 100 μm；关闭自动计算时删除与撤销删除延迟至「重构计算」按顺序应用并保留特殊标记；GDS/OAS、DXF、动静区导出及工程保存重开完整持久化并反映版图编辑与删除（源 GDS 只读）；实测输出复用 `rotation_center_um` 变化下的模型/DRC/静态 WKB 缓存、提升多进程并发并采用经零 XOR 与 DRC 一致性验证的零位 DIE 跳过加速；优化大型图纸导入、动静区轮廓拆分及多动区单金属编辑流畅度；修复布尔差 `GeometryCollection` 引起的 `measure()` `AttributeError` 弹窗及 `reconstruction_joint.prepare` `KeyError`。新增 `tests/test_v66.py` 与真实案例对比基准。

## V67 实测进度条常驻计时

基于 V66 主线。RealDataAnalyse 在进度条常驻显示开始时间和总耗时。Qt 回归验证没有新封装回执时仍更新耗时，任务结束后保留时间和完成数。
## V67 DRC 忽略与输出补偿

基于 V66 主线开发，同时合入 RealDataAnalyse 进度计时和工艺展开回归修订。新增每姿态 DRC 忽略与通过筛选、源层轮廓补偿、待算修改的双快捷键重做和边界吸附。补偿前后的工程身份分离，保存字段兼容旧工程。

## V70 主程序动静区输入、DRC 和计算

核对附件的 Windows 内存预算整数溢出。新增图形 DRC 级联、实时日志按需更新、动静区 DXF 输入和两列单击复选框。DXF 用斜切口、补偿和真实 GD55_1119 比对验证。双 DIE 单铜 729 局部姿态的对比为 20.37 秒与 10.60 秒，规范化几何摘要一致。说明见 [V70 主程序](V70_DIE_SHIFT.md)。

## V69 层叠编辑与一并导出

从 V68 主线开始。补偿保留原位数值框，用途单击展开。按层保存补偿和用途，旧工程隐式零值保持。动静区 DXF 的附带图层沿用普通实体规则，实测复用补偿后的静态轮廓。回归覆盖 Qt 悬停、拖选、重绘及工程重开，另对标准 DXF、实测 GDS、批量 OAS 和日志格式做实际回读。

## V68 实测工作区、忽略普通 DRC 和任务恢复

以 V67 主线同步两个窗口。客户端新增三种可折叠输入、独立任务标签页、逐封装 DRC 跳过阈值和 FAIL 计数。Linux 独立进程回归在客户端持久化回执后强制退出，重开同一任务接管现有服务并完整补算。另在服务退出后重新启动，复验封装数、原目标保护和身份一致。

## V70 实测 OAS 平铺与项目界面

从 V69 主线同步。新增结果 Cell 输出开关，保留旧使用方式。回归以 KLayout 对比同一批次的平铺、层级和检查点。铜孔、负坐标、半 DBU 平移、名义直出和诊断层逐层异或为空。真实 IPC 同时输出两种格式并验证故障恢复。Qt 回归覆盖手输路径颜色、测量失败默认、阈值标签及表格随窗口变高。

## V71 框选叠加扩展、动区间随动逻辑、层叠自动同步与右键样式

从 V70 主线同步并清理 GitHub 上已合入的多余远程分支，仅保留 `main`。完成 7 项需求：框选动区改为叠加新增/重叠扩展（不删除原有动区，单图形支持任意数量手动动区，自动规划单线段不超过两个）；「整块随动联动固定过孔」更名为「固定过孔随动逻辑」置于「动区间随动逻辑」（默认跟随幅度大的一侧，支持跟随幅度小的一侧、两侧平均）左侧，且多动区之间的铜段可单独左键选中并右键切换随动逻辑；动静区输入忽略当前层叠不一致并自动更新软件层叠至 DXF 状态；层叠表格保持当前左键行为并改为右键单击弹出颜色样式弹窗；向量化 `stack.resolve_ownership` 并缓存 `RoutePlan.moving_line_partition` 提升大规模图纸性能。新增 `tests/test_v71.py` 全量回归与源码打包校验。

## V72 动区草稿、姿态选择与 DXF 随动分层

基于 V71 主线同步。草稿框选与动区间随动联合标记，操作顺序、撤销和工程重开共用同一组设置。选中按名义锚点重新定位到当前姿态，DXF 零位轮廓按运动侧策略分层。SH22 使用三个指定坐标复现并验证局部分区。见 [V72 使用说明](V72_使用说明.md) 与新增真实案例、Qt、DXF 回读回归。

## V73 SH22 独立分支与短段可选

从 V72 主线开始。各路段按真实穿越选框的区间建立动区，同网新接触带实际见证进入全图与离散姿态的硬门禁。短动区间允许点击，拖动仍用于边界。无效分区不产生 DXF ABC 切片。设置项只调整名称与布局，旧工程保存的值沿用。见 [V73 使用说明](V73_使用说明.md) 和 `test_v73`。

## V74 SH22 同段两侧 DXF 标签与短动区间操作

从 V73 主线同步。新增 SH22（−241967，245577）实体的三种补偿量 DXF 回读，以及短动区间右键与计算异常回撤的 Qt 回归。锚点按刚性铜单归属解析，解决相邻分支共享覆盖记录及零权重时丢失动区间的问题。工程格式继续使用 schema 5，重构结果缓存使用新的版本标识。见 [V74 使用说明](V74_使用说明.md)。

## V75 串联均分与联动动区编辑

从 V74 主线同步。新增串联型变量均分、绑定长边批量预览、拆分、草稿合并后再拖、边界角度和旧工程缺省迁移回归。SH22（−241037，246512）的自动截面恢复完整显示，（−242643，246126）框选后的跨归属铜段可单独点选。见 [V75 使用说明](V75_使用说明.md)。

## V76 静止动区间与只读菜单样式

从 V75 同步主线。新增世界坐标静止、局部参考系换算、串联和分叉约束、DXF 固定侧和灰底菜单行。旧工程沿用显式策略，新工程默认保持原选项。按本轮交付范围做随动、菜单及保存回读专项 [V76 使用说明](V76_使用说明.md)。

## V77 静止区显示与固定过孔全局选项

从 V76 同步主线。静止动区间加深填充，将菱形点阵裁剪到真实铜。动静区 DXF 专项核对补偿为零、放大和缩小时的 `_B` 归属。固定过孔区分全局随动与全局静止，保留旧工程和逐孔配置。见 [V77 使用说明](V77_使用说明.md)。

## V78 通用界面缩放

从 V77 同步主线。新增 10%–300%、每档 10% 的实时缩放，默认 100%。专项覆盖控件及字号、两端档位、恢复 100%、工程回读与既有画布交互。见 [V78 使用说明](V78_使用说明.md)。


## V79 授权、独立 DXF 与工程生命周期

从 V78 主线开始。加入本机硬件指纹、客户端验签、独立管理员工具及硬件门禁。空项目重置，工程切换停放旧引擎，DXF 独立转为 OAS 源，由文件重建层叠。双运动端生成数量范围 0–3。见 [V79 使用说明](V79_使用说明.md)。


## V80 IPv4 授权与构建清理

新 Windows 逐机许可使用 HWID V2，旧 V79 逐机许可和通用许可保留兼容。更新管理员签发工具并在 Release 作为独立资产。KLayout 进程退出后再释放日志和临时目录，完整构建提前检查正式公钥。见 [V80 使用说明](V80_使用说明.md)。

## V81 共享离线授权

签发工具独立构建，Windows 机器码沿用 V80，两套用户程序自动验证同一份根目录许可。详见 [V81 使用说明](V81_使用说明.md)。
