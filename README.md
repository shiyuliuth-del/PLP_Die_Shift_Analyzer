# Die Shift Analyze V184

## V184 DieShiftAnalyze & RealDataAnalyse 多实例并行剩余 3 处并发问题定向修复

基于 V183（`5cccbae`）完成多工作区并行运行下 3 处剩余并发问题定向修复与回归测试（`tests/test_v184.py`）：(1) **OAS 线程池配额钳制**（`die_shift_studio/resources.py`、`oas_stream.py`、`oas_fixed_copper.py`）：`effective_resource_quota()` 升级为兼容元组解包的 `ResourceQuota`（提供 `.max_threads`/`.max_memory_mb`），`Store.compressed_layout`（`oas-zlib`）与 `FixedCopper.shared`（`oas-fixed`）线程池严格受 `effective_resource_quota().max_threads`（`PLP_WF_WORKERS`/`configure_limits`）钳制，避免多实例并行大板 OAS 处理 CPU 超卖；(2) **过期 endpoint 清理全覆盖**（`RealDataAnalyse/instances.py`）：将死 PID 清理范围扩展至 `endpoint-project-*.json`、`endpoint-plan-*.json` 与 `endpoint-<pid>(-*)?.json`（对齐 256 上限检查并同时尊重 `.startup.lock` 与 `local_ipc.Server` `.lock`，不误删默认 `endpoint.json`）；(3) **独立 CLI 配额在 `session.prepare` 前转发**（`RealDataAnalyse/transport.py`、`instances.py`、`runner.py`、`layer_runner.py`、`headless.py`、`gui.py`、`die_shift_studio/measured_ui.py`）：仅传命令行 `--workers`/`--memory-mb` 启动时，既在 `_clean_child_env()` 向新启后端子进程注入 `PLP_WF_WORKERS`/`PLP_WF_MEMORY_LIMIT_GB`，又在 `instances.py:prepare()` 发送 `project.open`/`session.prepare` 前预先发送 `output.configure` 并由 `measured_ui.py` 立即生效于 `configure_limits()`。 [V184 使用说明](docs/V184_使用说明.md)

[V183 使用说明](docs/V183_使用说明.md) · 基于 V182（`3d74066`）同时改造 **DieShiftAnalyze** 与 **RealDataAnalyse**，支持 `DieShiftWorkbench` V40 多工作区并行运行，并经独立只读代码审计子代理（`Fast V183 Code Auditor`）闭环修复全部 13 项问题（1 P0 / 7 P1 / 5 P2）：(1) **解除 RealDataAnalyse 全局串行队列锁阻塞**（`storage.py`、`worker_health.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`、`sealed_oas.py`、`headless.py`、`main.py`、`gui.py`、`startup_config.py`）：支持 `RDA_DISABLE_GLOBAL_QUEUE=1`、`--no-global-queue`、启动 JSON `no_global_queue` 及 `RDA_QUEUE_LOCK_DIR` 自定义锁目录，绕过机器级 `global-compute.lock` / `global-finalize.lock` 的同时始终保留单任务 SQLite 租约锁与按入口隔离的 `<endpoint>.batch-run` 后端锁；(2) **修复 PyInstaller Onefile 多进程重复解压与 BLAS 线程风暴**（`main.py`、`RealDataAnalyse/main.py`、`RealDataAnalyse/headless.py`、`worker_health.py`、`resources.py`、`measured_workers.py`、`reconstruction_workers.py`、`runner.py`、`rigid_backend.py`、`sealed_oas.py`、`result_geometry.py`）：`freeze_support()` 后与全部内部 `spawn` 进程池启动前弹出 `PYINSTALLER_RESET_ENVIRONMENT`（仅外部独立子进程由 `clean_pyinstaller_env()` 按需回注），并在反序列化/导入 `numpy` 前固定 `OMP`/`OPENBLAS`/`MKL`/`NUMEXPR_NUM_THREADS=1`（尊重外层覆盖）；(3) **全链路遵守工作台资源配额**（`resources.py`、`startup_config.py`、`die_shift_studio/gui.py`、`die_shift_studio/headless.py`、`measured_core.py`、`measured_ui.py`、`sealed_oas.py`、`rigid_backend.py`、`runner.py`、`layer_runner.py`）：全链路统一遵守 `PLP_WF_WORKERS`/`PLP_WF_MEMORY_LIMIT_GB` 与启动 JSON `workers`/`memory_mb`（同步覆盖 `app == 'die_shift'` 与 `sealed_oas.py` / `rigid_backend.py`）；(4) **隔离全局状态与日志路径**（`RealDataAnalyse/gui.py`、`instances.py`、`storage.py`、`die_shift_studio/headless.py`、`RealDataAnalyse/headless.py`）：`DIE_SHIFT_WORKBENCH=1` 下不污染全局 `QSettings`，`instances.py` 通过租约锁安全清理死 PID 的 `endpoint-project-*.json` 防止触发 256 文件上限，双软件默认无窗口日志路径统一附加 `_<pid>.log` 且传入 `--log` 时绝不写固定临时目录。

[V182 使用说明](docs/V182_使用说明.md) · 基于 V181（`13894be`）聚焦 **DieShiftAnalyze** 完成两项核心升级，并经独立只读代码审计子代理（`V182 Code Auditor`）两轮对抗审查闭环修复全部 17 项问题（第 1 轮 1 P0 / 4 P1 / 4 P2；第 2 轮 5 P1 / 3 P2）：(1) **层叠表格全部用途允许同时设置多层并合并考虑**（`core.py`、`stack.py`、`gui.py`、`width_analysis.py`、`preview.py`、`fast_preview.py`、`region_export.py`、`reconstruction.py`、`ignored_motion.py`、`screening.py`、`project_reconcile.py`）：支持多个 `运动过孔`、`固定过孔`、`芯片边框`、`封装边框`、`运动RDL`、`固定RDL`、`禁布区`、`网络信息` 与 `一并导出` 层同时配置并叠加分析——同区间多过孔层协同合并、接触叠孔合并单孔盘墙不误拆双孔、多芯片边框 `O(N log N)` 去重汇合并拒收真实重叠、多封装边框并集融合、同层号异用途 datatype 严格分面、连续 `运动RDL` 不因交叉走线短路、Fan-In `固定过孔` 不抢占芯片端根、切换芯片边框导致芯片数变化时自动重置陈旧预演缓存防止越界崩溃。(2) **复杂多对多过孔拓扑下手动框选动区保真，正式计算不轻易移位**（`manual_regions.py`、`manual_spans.py`、`reconstruction_zones.py`、`zone_limits.py`、`branch_regions.py`、`reconstruction.py`、`reconstruction_status.py`、`ignored_motion.py`）：修复多对多分支与带孔网格中无关运动过孔误判 `ambiguous`、选框被过度外扩/重拟合、正式计算展开全路径喷洒重复选框以及自动动区挤走手动选框的根因；统一草稿预演与正式计算的最优单路选取与 `auto_ignored_boxed` 真实路由构建（支持拖动保真与清除后干净恢复自动忽略/随动状态），保护用户手动选框绝对优先并仅在真实几何冲突时执行 `2%～10%` 最小单侧局部微调（3×3 / 4×4 带孔网格与真实 `XD46_SC9211` 草稿===正式 100% 精确一致）。

[V181 使用说明](docs/V181_使用说明.md) · 基于 V180（`10ddae3`）聚焦 **RealDataAnalyse** 新增「无 TransInfo 多 Partition 分区目录仅统计良率与失效分布（不输出正式图纸）」模式，并经独立只读代码审计子代理（`Fast V181 Code Auditor`）闭环修复全部 13 项问题（2 P0 / 6 P1 / 5 P2）：(1) **无 TransInfo 多 Partition 自动发现与逐象限导入**（`RealDataAnalyse/quadrants.py`、`projects.py`、`excel.py`）：输入目录缺少 `TransInfo.txt` 且包含多个 `Partition*` 分区目录时自动识别为 `partitions_only` 模式（跳过 `Partition0` 参照与 `*Tolerance*.csv`，兼容 `.csv`/`.xlsx`、嵌套目录、按需勾选子集及重叠本地分区坐标自动分象限排布），100% 保持标准四象限与单 `Partition0` 归档目录兼容。(2) **启动计算前弹窗警告确认**（`RealDataAnalyse/gui.py`）：在「信息读取」显示模式提示条，并在点击运行启动计算前弹窗明确警告「缺少 TransInfo 信息，继续计算将逐象限、逐封装统计良率与失效分布，不输出正式 OAS 图纸」，支持「取消」中止或「继续计算」（无窗口 CLI 与工作台无人值守模式不弹窗阻塞，改写 `[WARNING]` 日志）。(3) **全后端仅输出统计报表与分布图、零图纸落盘**（`runner.py`、`layer_runner.py`、`rigid_backend.py`、`panel_reports.py`、`live_map.py`、`headless.py`）：全三大后端与 `RigidRunner` 均跳过 `CBlockJoin`/图纸优化/模板合并/OAS 落盘并清理临时缓存（`Output/` 零 `.oas`/`.gds` 文件），完整输出单面良率报表 Excel、已算象限芯片失效检查 TXT Map、高清最终状态 Map 截图、实时 Map 与方案二补偿表，支持断点续算与 100% 忽略重构。

[V180 使用说明](docs/V180_使用说明.md) · 基于 V179（`52b34a9`）聚焦 **RealDataAnalyse**（同步增强 `die_shift_studio/startup_config.py`）实施四项大板图纸压缩与 Cell 复用升级，并经独立只读代码审计子代理（`Fast V180 Code Auditor`）闭环修复全部 8 项问题（2 P0 / 2 P1 / 4 P2）：(1) **圆弧 Minimax 双侧平衡半径重采样与平滑曲线均匀化**（`RealDataAnalyse/boundary_optimizer.py`）：`_optimize_arc` 升级为双侧平衡半径 $R'=\min(\frac{2R}{1+\cos(\Delta\theta/2)}, R+\varepsilon_{\text{eff}})$ + $\sqrt{3}/2$ 端弦权重 Minimax 算法并同步升级整圆早退下界，在 `0.10–0.50 μm` 下相比传统内接圆弧进一步削减约 **21%–27%** 顶点数（严格 `<= tol_dbu`、绕向保真且零退化）；`_optimize_general` 增加更少段数探测与有界弦中点法向半偏移。(2) **「忽略重构 (`bypass_limits`)」共享单一 `G_ORIGINAL` Cell 与原图边界优化**（`ws_policy.py`、`result_geometry.py`、`runner.py`、`backend_template.py`、`layer_runner.py`、`rigid_backend.py`）：启用「图纸优化」时对 `G_ORIGINAL` 执行共线点清理与同容差边界优化（含同层防碰触）；方案三与方案一命中 `bypass_limits`（无 `rigid_base`）的封装跳过冗余后端重构并统一摆放单一共享 `G_ORIGINAL` `SREF`（`create_cells=False` 亦不展平，支持 100% 忽略重构零后端计算并保留单模板与 `G_MARK`）。(3) **可选「姿态量化分桶（Cell 复用）」全链路**（新增零 Qt `RealDataAnalyse/pose_bin.py`，更新 `runner.py`、`backend_template.py`、`storage.py`、`gui.py`、`headless.py`）：默认关闭，勾选并设正步长 `[dx_um, dy_um, dtheta_deg]` 后同桶封装仅提交后端计算 1 次并复用共享 `G_BIN_<hash>` Cell（`create_cells=False` 亦不展平，最大单 DIE 姿态偏差 ±步长/2），SQLite/报表/日志完整保留真实姿态与压缩比，支持 ERROR/FAIL 留空、续算冻结与 CLI `--pose-bin-limits` / `--no-pose-bin`。(4) **工作台启动配置全通道透传与方案二+方案三级联 `RDA_LAYER_*` 保护**（`startup_config.py`、`gui.py`、`headless.py`、`layer_runner.py`、`backend_template.py`）：GUI 与 `--headless` 完整透传 `result_options`、`bypass_*`、`skip_drc_*`、`pose_bin_*`（未完成续算严守冻结配置，不跨工程泄漏），且方案二+方案三级联中无论 `create_cells` 开/关均严格以 `SREF` 保留 `RDA_LAYER_*` 而不展平。

[V179 使用说明](docs/V179_使用说明.md) · 基于 V178（`4cad2b8`）聚焦 **RealDataAnalyse** 完成两项可靠性与交互修复，并经独立只读代码审计子代理（`Fast V179 Code Auditor`）闭环修复全部 8 项问题（0 P0 / 4 P1 / 4 P2）：(1) **「实时Map显示」防顶出画面外、随时可最小化/关闭**（`RealDataAnalyse/live_map.py`、`RealDataAnalyse/gui.py`）：改为独立顶层窗口（`parent=None, owner=self`，具备完整系统标题栏与任务栏入口，主窗关闭仍同步回收），按所在屏幕 `availableGeometry()` 自适应初始尺寸与紧凑布局避免高 DPI 撑破宽度；在显示、外部全屏切回激活（`WindowActivate`/`ApplicationActivate`）、移动/缩放及屏幕分辨率变化时自动钳制标题栏与关闭按钮回屏幕工作区内（兼容多屏、上下堆叠屏、L 型死区检测与 Windows 10/11 Aero Snap），同时在窗口顶部工具栏右侧常驻 **「最小化」** 与 **「关闭」** 按钮并支持 `Ctrl+W` 及空选中 `Esc` 关闭。(2) **无 Mark 文件或 Mark 异常时自动跳过添加 Mark 环节，绝不拒绝后续计算**（`mark_info.py`、`projects.py`、`gui.py`、`headless.py`、`backend_template.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`）：全链路对 Mark 文件扫描、不完整行、无窗口空白参数及 OAS `G_MARK` 注入做非致命隔离与回滚保护，无 Mark 文件（即便图层定义包含 `G_MARK` 行）时干净跳过 `G_MARK` 并正常完成整版计算与全部其余图层输出。

[V178 使用说明](docs/V178_使用说明.md) · 基于 V177（`85ab9e1`）聚焦 **RealDataAnalyse** 完成三项升级，并经独立只读代码审计子代理（`Fast V178 Code Auditor`）闭环修复全部 6 项问题（1 P0 / 2 P1 / 3 P2）：(1) **Mark 表格「形状」3 选 1 下拉菜单与多边形 bbox 尺寸**（`RealDataAnalyse/gui.py`、`mark_info.py`）：「形状」列改为仅支持 `圆形`、`矩形`、`多边形` 的下拉菜单，多边形的 `DX`/`DY` 严格对应大板外接包围盒（bbox）尺寸并保留真实顶点缩放（手动多边形输出精确 bbox 正八边形）；删除「重新解析Mark」右侧状态文字标签并在右侧新增 **「Mark圆弧精度」** 输入框（默认 `128`，同 KLayout 圆弧边数，CLI 支持 `--mark-arc-points`）。(2) **输出 OAS 独立 `G_MARK` 分级 Cell 与相同尺寸形状共享子 Cell**（`mark_info.py`、`backend_template.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`、`headless.py`）：全三大后端与无窗口 CLI 按 Mark 表格在最终 OAS 中输出独立总 Cell `G_MARK`（展平封装时亦保留层次、圆弧精度不被优化简化），相同尺寸形状的 Mark 复用同一子 Cell 并位于单独的新层。(3) **联动 `[0]DieShiftWorkbench` 图层定义 `G_MARK` 行层名**（`layer_def_common.py`、`mark_info.py`、`gui.py`）：自动读取图层定义中功能列名称为 `G_MARK` 的行，将实际输出的 Mark 独立新层命名为该行定义的层名（支持 UTF-8 中文层名与冲突自动重分配新层，KLayout 精确回读）。

[V177 使用说明](docs/V177_使用说明.md) · 基于 V176（`a07ec41`）聚焦 **RealDataAnalyse** 完成两项核心升级，并经独立只读代码审计子代理（`Fast V177 Code Auditor`）审查闭环修复全部 9 项问题（0 P0 / 5 P1 / 4 P2）：(1) **「信息读取 → Mark信息」大板 Mark 自动解析与 6 列可编辑表格**（`RealDataAnalyse/mark_info.py`、`projects.py`、`measurements.py`、`gui.py`、`headless.py`）：自动读取输入文件夹内的 `*_MoveMarkPos.csv`、`*_MarkPos.csv`、`TransInfo.txt`、`OrigTransInfo.txt` 与 `TransRecord.csv` 换算真实大板 Mark 坐标（μm）与宽高尺寸 `DX`/`DY`（缺失字段留空，50 μm 去重，不误认成量测表）；表格右侧新增 `DX (μm)` 与 `DY (μm)` 列并支持手动增删改、数值校验回滚、项目持久化与「重新解析Mark」（本轮严格仅展示与编辑，不做任何绘制操作，暂不关联后续计算）。(2) **「实时Map显示」`F` 适应整版、微米坐标与默认勾选「结束保存Map」高清终态截图**（`RealDataAnalyse/live_map.py`、`RealDataAnalyse/map_snapshot.py`、`gui.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`、`headless.py`）：实时 Map 窗口新增按 `F` 适应整版快捷键，左下角指针位置改为微米（`μm`）保留 3 位小数；在「线宽/线距卡控策略」右侧新增默认勾选的「结束保存Map」复选框（无窗口 CLI 支持 `--save-final-map`/`--no-save-final-map`），整版输出结束后由纯零 Qt NumPy+Pillow 引擎于同一 `Output/` 目录高速生成 2.5K～4K 高清 `<输出名>_Map.png`（1:1 长宽比、52k 封装 `< 1 s`、严格严重度 Z 序与 CJK 字体自适应，清晰可辨）。

[V176 使用说明](docs/V176_使用说明.md) · 基于 V175（`23dd587`）聚焦 **RealDataAnalyse**（同步增强 `die_shift_studio/startup_config.py`），彻底根治用户实测中「未参与重构的过孔与线路层在结果 OAS 中空白丢失」及工作台图层定义接入问题，并经独立只读代码审计子代理（`Fast V176 Code Auditor`）闭环修复全部 12 项问题（7 P1 / 5 P2）：(1) **全通道接入 `[0]DieShiftWorkbench`「图层定义 → RealDataAnalyse」、持久化与 GUI 可视化**（`RealDataAnalyse/layer_def_common.py`、`die_shift_studio/startup_config.py`、`projects.py`、`gui.py`、`headless.py`）：支持 CLI `--layer-definition`/`--layer-def`、启动 JSON `layer_definition`/`layer_definition_file`/`layerdef_file`/`layer_def`、环境变量 `PLP_WF_LAYER_DEF_FILE`/`PLP_WF_LAYER_DEFINITION_FILE`/`PLP_WF_LAYER_DEFINITION`、受 `PLP_WF_JOB_DIR` 严格作用域隔离的 `PLP_WF_INPUT_DIR/layer_def/*.layerdef.json`、`RealDataAnalyse.project.json`、项目 6 处 `*.layerdef.json`、工程 JSON 内嵌与 SQLite 任务账本 6 级解析，兼容 `spatial_stack.spatial_layers` 及多种层键/用途格式；工作台传入后自动持久化至 `RealDataAnalyse/LayerDef/workbench.layerdef.json` 与账本；GUI「信息读取」页新增「图层定义」文件栏与实时状态徽标。(2) **彻底修复默认展平+压缩+优化、模板子 Cell、多顶层与裁切源图导致的空白层缺陷**（`layer_def_common.py`、`ws_policy.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`）：改用从 `out_top` 出发并止步于模板/`G_ORIGINAL` 的受控 BFS 防任意模板子 Cell 毒化层检测；以全局均值平移 + `O(N)` 空间哈希一对一双射匹配与真实非矩形边框质心彻底根治默认展平模式下的同列亚 DBU 抖动错配及混合 `G_NOMINAL` 漏放；多顶层源图自动择优非空顶层，并支持主源图缺层时自动回退至 `layer_definition['source_drawing']` 补齐 `G_COMMON` 与 `G_ORIGINAL`；全三大后端与无窗口 CLI 输出清晰图层补全诊断信息。

[V175 使用说明](docs/V175_使用说明.md) · 基于 V174（`474731b`）彻底根治从 `[0]DieShiftWorkbench` 联动启动 `DieShiftAnalyze` 且开启「错误自动关闭」时无任何错误仍自动关闭窗口的问题，并经独立只读代码审计子代理（`V175 Code Auditor`）闭环修复全部 6 项问题（0 P0 / 2 P1 / 4 P2）：(1) **根治 Windows 启动即创建 0 字节 `logs/native-fault.log` 触发工作台误杀**（`die_shift_studio/frozen_support.py`）：将 `faulthandler` 路由至按进程隔离的隐藏文件 `logs/.native-fault-active-<pid>.tmp`，健康启动与正常退出全程不创建/不触碰工作台监控的 `logs/native-fault.log`（仅在真实原生崩溃非空时归档，且工作台下历史崩溃转存 `logs/native-fault-prev-<pid>.log` 防误杀新窗口）；(2) **清理历史残留终态 `status.json` 与 `fatal_error` 门控**（`frozen_support.py`、`die_shift_studio/gui.py`、`RealDataAnalyse/gui.py`）：启动最早阶段即清理其他 PID 残留的终态 `PLP_WF_STATUS_FILE`（独立校验 `state`/`status`），非致命配置告警不关窗，仅真实致命错误才原子写 `state='failed'` 并按 `auto_close_on_error` 退出；(3) **工作台空白/CLI 启动隔离陈旧 EXE 同目录 `*.startup.json`**（`die_shift_studio/gui.py`、`headless.py`、`RealDataAnalyse/gui.py`、`main.py`）：`DIE_SHIFT_WORKBENCH=1` 且未传 `PLP_WF_STARTUP_CONFIG` 时忽略同目录陈旧配置文件防止误触发 `headless`/自动关窗，同时保留 CLI `--project` 传入损坏工程时的 `PLP_WF_AUTO_CLOSE_ON_ERROR=1` 正常错误自动关闭闭环。

[V174 使用说明](docs/V174_使用说明.md) · 基于 V173（`47bb786`）修复从 `[0]DieShiftWorkbench` 联动启动 `RealDataAnalyse` 且开启「错误自动关闭」时无错误即自动关闭窗口的全部根因（`RealDataAnalyse/gui.py`、`die_shift_studio/startup_config.py`）：(1) 仅自动创建任务（`auto_compute_panel=false`）完成后不再误写 `status.json` 终态 `state='success'`，防止工作台误判整版完成而立即关窗，并在 `do_run()` 实际完成时统一写出 `completed`/`completed_with_errors`；(2) 交互式启动（`auto_compute_panel=false`）下尚未放入测量 Excel/CSV、工程已载入但可选后端联动失败、交互式预导入待调整校验与 `not auto_create` 跳过均仅界面提示并保持窗口打开，绝不写 `failed` 或自动关闭（无人值守 `auto_compute_panel=true` 与真实致命启动错误仍按 `auto_close_on_error` 自动关闭）；(3) `StartupConfig` 新增 `fatal_error` 区分致命启动错误与非致命字段告警；(4) GUI 启动时自动清理历史其他 PID 残留的终态 `status.json`，避免工作台误读旧失败/旧完成状态关闭新窗口。

[V173 使用说明](docs/V173_使用说明.md) · 基于 V172（`df63c81`）聚焦 **RealDataAnalyse** 与共享跨平台支撑完成 `DieShiftWorkbench` V30+ 协同协议与 Linux 边界加固（100% 保持 V172 `DieShiftAnalyze` 无窗口引擎、`BUILD_LINUX.sh` 与 Windows 打包兼容）：(1) **标准进度行与作用域临时文件清理**（`RealDataAnalyse/headless.py`、`main.py`、`die_shift_studio/worker_health.py`）：统一输出 `[PROGRESS] N% | 描述`（完整匹配工作台 V30 `runner.py` 与 `adapters.py` 解析器）与 UTF-8 行缓冲；新增按作用域防跨任务误删的 `cleanup_temp_artifacts(directories, target_files=...)`，覆盖 `SIGTERM`/`SIGINT`/`cancel_file` 安全清理与启动前已取消即时退出（退出码 `130`）。(2) **全三大后端支持外部 `PLP_WF_OUTPUT_DIR` + `PLP_WF_JOB_NAME`**（`headless.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`）：方案一/二/三全链路支持工作台外部输出目录与自定义主名，非托管输出时 `Cache` 隔离于项目 `measured_workspace/Cache`、`out_root` 与 `--save-project` 清单均安全不越界；同步尊重隐式 `auto_open: false` 并兼容 `pkg_coords_excel`。(3) **RealDataAnalyse GUI 协同钩子、Linux 字体/ELF 精选与 Spec 补齐**（`RealDataAnalyse/gui.py`、`transport.py`、`startup_config.py`、`RealDataAnalyse.spec`、`LicenseManager/LicenseManager.spec`）：GUI 补齐实时 `status_file`、原子 `result_file`、`cancel_file` 轮询、`auto_close_on_error` 闭环、POSIX 信号清理与 Linux CJK 字体回退；Linux 后端发现跳过混放的真实 Windows PE（便于回退源码 `main.py`）并优先同版本无后缀 ELF；畸形启动 JSON 保留环境协同字段；补全 `RealDataAnalyse.spec` 动态子模块与 `LicenseManager.spec` Linux 支持。

[V172 使用说明](docs/V172_使用说明.md) · 面向 **DieShiftAnalyze** 与 **RealDataAnalyse** 完成完整 Linux（含无 `DISPLAY` 服务器）兼容适配与离线一键打包，同时 100% 保持 Windows 10 原有功能与打包方式不变，并经独立只读代码审计子代理（`V172 Code Auditor`）闭环修复全部 15 项问题（3 P0 / 8 P1 / 4 P2）：(1) **Linux 规范化打包与离线一键脚本 `BUILD_LINUX.sh`**（`Die_Shift_Analyze.spec`、`RealDataAnalyse/RealDataAnalyse.spec`、`BUILD_LINUX.sh`、`.gitattributes`、`tools/package_release.py`、`die_shift_studio/dependencies.py`）：Linux 产出与 Windows `.exe` 同前缀带版本号单文件 ELF（`Die_Shift_Analyze_V172`、`RealDataAnalyse_V172`，`icon=None`、`console=True`、自动 `chmod +x`）；纯 LF 可执行离线脚本 `BUILD_LINUX.sh` 自动检测 Python/`.venv`、严禁 `pip install`/联网，并按文件名正则与 `\x7fELF` 魔数仅清理旧版 Linux ELF（完整保留同目录共存 Windows `*.exe` 及其他档案）。(2) **可执行文件同目录定位、跨平台路径与子进程净化**（`worker_health.py`、`native_backend.py`、`ipc_client.py`、`launch_source.py`、`license_core.py`、`style.py`、`RealDataAnalyse/transport.py`）：冻结模式统一基于 `Path(sys.executable).resolve().parent`；隔离全部 Windows 专属 API 并补齐 Linux CJK/等宽字体回退；新增 `clean_pyinstaller_env()` 还原/清洗 `LD_LIBRARY_PATH`（优先 `LD_LIBRARY_PATH_ORIG`）、`_MEIPASS2`/`_PYI_*`/`QT_PLUGIN_PATH` 并剥离父工作台会话变量；Linux 后端发现原生支持无后缀与 `.exe` 后缀 ELF（原生 ELF 严格优先于 Windows PE 并自动补 `+x`）。(3) **DieShiftWorkbench V30+ 无窗口协议与 POSIX 信号优雅中止**（新增 `die_shift_studio/headless.py`，更新 `main.py`、`startup_config.py`、`gui.py`、`RealDataAnalyse/main.py`、`headless.py`、`runner.py`、`gui.py`）：双软件响应 `--headless`/`--no-window`、`PLP_WF_HEADLESS=1`、启动 JSON `headless`/`no_window` 与 Linux 无 `DISPLAY` 自动零 Qt 无窗口运行（`--measured-output` 自动 `QT_QPA_PLATFORM=offscreen`），支持 UTF-8 行缓冲控制台安全日志（`[INFO]`/`[WARN]`/`[ERR]`/`[PROGRESS]`/`[STATUS]`）、`status_file`/`result_file`/`cancel_file`/`auto_start`/`auto_close_on_error`、`PLP_WF_*` 环境变量与 `SIGTERM`/`SIGINT` 安全收尾清理。

[V171 使用说明](docs/V171_使用说明.md) · 聚焦 **RealDataAnalyse**（同步扩展共享 `die_shift_studio/startup_config.py`）完成三项用户需求，并经独立只读代码审计子代理（`Fast V171 Code Auditor`）闭环修复全部 5 项 P1 与 10+ 项 P2 问题：(1) **图层定义全量过孔/线路层自动写入 `G_COMMON`（与 `G_ORIGINAL`）**：新增零 Qt/零 `scipy` 模块 `RealDataAnalyse/layer_def_common.py`（已入 `tools/package_release.py` 白名单），支持 `DieShiftWorkbench`「图层定义 → RealDataAnalyse」通过 `RealDataAnalyse.startup.json`（`layer_definition` / `layer_definition_file`，带跨工程隔离）、命令行 `--layer-definition`、项目自动发现 `*.layerdef.json` 及工程 JSON 内嵌解析 `plp_layer_definition.v1`；全三大计算后端（`DieShiftAnalyze` / `DieShiftMethod` / `DieWarpStudio`，含建 Cell/展平、分段与补充模式）批量输出最终 OAS 时，将所有功能为「过孔」或「线路」的未参与重构层按图层定义补偿与层名元数据自动写入共享 `G_COMMON`（无量测/超规格 1 位同步写入 `G_ORIGINAL`），确保结果 OAS 必然包含全部过孔与线路层。(2) **「实时Map显示」小缩放颜色失真修复与显示优化**（`RealDataAnalyse/live_map.py`）：引入 HiDPI 感知三级自适应缩放渲染、半开物理像素区间、透明背景保网格、`1～2 px` 纯状态色 / `3～5 px` 同色系和谐网格边、大框分流切片及严格严重度 Z 序（`UNMEASURED < PENDING < PASS < RUNNING < ERROR < FAIL`），彻底解决缩小后深蓝边框吞噬绿/橙/红状态色的问题并保持 52,224 封装流畅渲染。(3) **回退有量测封装坐标至原实测算法，仅对齐位移无量测封装**（`RealDataAnalyse/theory_coords.py` `ALIGN_VERSION = 4`、`excel.py`、`live_map.py`、`gui.py`）：有量测封装位置 100% 保持原实测大板坐标不动，仅对无量测 `G_ORIGINAL` 对齐位移至实测大板坐标系（纯平移板自动退化为单一全局位移零误差，`CPGD181` 缩水板由 `61.374 / 85.821 μm` 降至 `0.1 / 0.2 μm` 步距连续），同时自动无损自愈未开始的 V169 任务库并保护 V169 中途续算。

[V170 使用说明](docs/V170_使用说明.md) · 聚焦 **DieShiftAnalyze** 补充工作流联动启动自动切换左侧「工艺」标签页及默认偏移/旋转参数支持，全量变更经独立只读代码审计子代理（`V170 Code Auditor`）审查并闭环修复全部 3 项问题（1 P1 / 2 P2）：(1) **启动配置与环境变量左侧标签页自动切换**（`die_shift_studio/startup_config.py`、`die_shift_studio/gui.py`）：在 `_INITIAL_TAB_ALIASES` 中新增 `"process"`/`"工艺"` → `"process"`、`"shift"`/`"偏移"` → `"shift"`、`"settings"`/`"设置"` → `"settings"`、`"output"`/`"输出"` → `"output"` 别名并抽出 `normalize_initial_tab()`；`MainWindow` 初始化及 `apply_startup_config()` 完成后在非量测/IPC 后台模式下命中 `cfg.initial_tab == "process"` 或 `PLP_WF_INITIAL_TAB=process`/`工艺` 时自动调用 `self.controls.setCurrentIndex(self.process_index)` 切至「工艺」标签页（启动 JSON 显式设置优先于环境变量，独立启动默认停留在「偏移」页，实测/IPC 后台模式严格跳过）。(2) **默认芯片偏移/旋转参数统一调整**（`die_shift_studio/core.py`）：将 `Parameters` 的 `single_bound_x_um`、`single_bound_y_um`、`multi_bound_x_um`、`multi_bound_y_um` 默认值统一改为 `15.0`，`bound_angle_deg` 保持 `1.0`，新建图纸与重置工程生效且已有保存工程的 `parameters` 完全不受影响。

[V169 使用说明](docs/V169_使用说明.md) · 聚焦 **RealDataAnalyse** 彻底消除 V168 在有量测与无量测封装交界处仍残留的约 `1 μm` 微小错位与重叠，并经独立只读代码审计子代理（`Fast V169 Code Auditor`）闭环修复全部 6 项问题（2 P1 / 4 P2）：明确原因在于 V168 将无量测封装对齐到 EMC 缩水后的机台网格（约 `1749.3 × 2503.8 μm`）而单颗封装尺寸为 `1750.0 × 2505.0 μm`，造成相邻拼缝必然重叠 `0.6～1.5 μm`；自 V169（`ALIGN_VERSION = 3`，`strict_theory_coords`）起，加载 `MapSplitStudio` 输出的芯片理论位置坐标 Excel（非补充模式）后，默认**将全部匹配的有量测封装（`packages.payload['position_um']`，原始坐标无损留存于 `measured_position_um` 且内部各 DIE 实测偏移 `dx_um/dy_um/angle_deg` 原样保留）与无量测共享原始封装 Cell（`G_ORIGINAL`）全部严格摆放于 Excel 中的 `(package_x_um, package_y_um)`**，覆盖三大计算后端（`Runner`、`LayerRunner`、`RigidRunner`）、`excel.py`、无窗口 CLI 与「实时Map显示」（`live_map.py`），并确保 `measured_position_um` 不透传至 `batch.submit` IPC、补充模式自动保原坐标、预 V169 中途续算安全回退 `warped_fallback` 防分段错位、清空或更换 Excel 无损恢复原始坐标；在真实 `CPGD181PQ0A12` 全板（52,224 封装，1,648 处交界）与局部 OAS 拼版实测验证，全板及交界拼缝误差均为 **`0.000000 μm`**。

[V168 使用说明](docs/V168_使用说明.md) · 聚焦 **RealDataAnalyse** 完成两项核心修复与改动，并经独立只读代码审计子代理（`Fast V168 Code Auditor`）闭环修复全部 10 项问题（4 P1 / 6 P2）：(1) **根治有量测封装与无量测理论封装坐标错位（CPGD181 案例 `ΔX=+61.374 μm / ΔY=-85.821 μm`）**：验证确认 `MapSplitStudio` 输出的 `PKG_Coords.xlsx` 严格对齐原始理想 CAD DXF（`0.0000 μm`），错位源于解键合后大板真实 EMC 缩水与非线性翘曲（`-137～-401 ppm`）导致实测封装位于机台实测大板坐标系而无量测 `G_ORIGINAL` 直接套用未形变 CAD 坐标；在 `RealDataAnalyse/quadrants.py`（`board_sites` 新增 `placement_um` 列）、`RealDataAnalyse/theory_coords.py`（三级对齐：四象限 `board_sites` 精确匹配 + 旧 10 列库成对中位差恢复 → 受条件数/IRLS/同掩膜 RMS/四角雅可比/外推域保护的纯 NumPy 分象限及整板 `quadratic`/`affine`/`shift` 形变拟合 → 无形变 `raw` 保留，含 Pass-2 高翘曲补配与预 V168 账本只读 `realign` 升级）与 `RealDataAnalyse/live_map.py`（对齐渲染）全链路闭环修复，真实 `CPGD181` 52,224 封装 1,648 处交界步距连续性误差由 **`61.374 / 85.821 μm`（最大 `96.841 μm`）降至 `0.100 / 0.000 μm`**（无 `board_sites` 仅靠二阶曲面拟合最大偏差亦仅 **`0.071 μm`**）。(2) **停止自动输出 `*_ERROR.xlsx`，完整保留良率报表 Excel 与芯片失效检查 TXT Map**：`runner.py`、`layer_runner.py`、`rigid_backend.py`、`headless.py` 与 `gui.py` 全路径不再生成 `<输出名>_ERROR.xlsx` 并将历史残留旧文件自动归档至 `Cache/History/`（含自定义非 `Output` 输出目录），保留良率报表 Excel、`*_001.txt` Map 及方案二 `*_compensation.xlsx` 输出与补充模式历史导入兼容；同步消除 V167 `_finalize_seal` 的重复 `package_count` 推送与 Stage 3 阶段号闪烁。

[V167 使用说明](docs/V167_使用说明.md) · 聚焦 **RealDataAnalyse** 完成两项核心体验与性能升级，并经独立只读代码审计子代理（`Fast V167 Code Auditor`）闭环修复全部 8 项问题（1 P0 / 4 P1 / 3 P2）：(1) **按实际全部工程内容加权的统一进度模型**（`RealDataAnalyse/progress_model.py`、`gui.py`、`headless.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`、`tools/package_release.py`）：8 阶段后端将全部封装的批量计算与分段封存统一占整条进度条 **`92%`**（`1% → 93%`，按 `0.95 × 已完成/总数 + 0.05 × 已封存/总数` 连续推进），6 阶段方案二占 **`93%`**（`1% → 94%`），彻底根治大板多段运行首段封存即误跳 80% 并卡死以及无窗口 CLI 按阶段均分 12.5% 的失真问题；GUI 进度条采用 1 位小数平滑百分比显示，续算自动按真实已封存进度起步，多实例排队等待与方案二全板重算均严格单调零误跳。(2) **「实时Map显示」与可选界面严格按需惰性运算**（`RealDataAnalyse/live_map.py`、`gui.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`）：三大后端派发期 `state='running'` SQLite 写入通过线程安全事件门控，仅在用户主动打开且未最小化「实时Map显示」时执行（中途打开即时上升沿回填在途封装），未开启与无窗口模式零额外磁盘同步写；「实时Map显示」最小化即停轮询并关闭句柄，关闭或按 `Esc` 立即调用 `release_memory()` 释放全部 5 万+ 封装数组/Excel/位图缓存；主窗口任务表改为变更驱动（空闲零句柄签名防 Windows 文件锁、运行期 `PRAGMA data_version` 节流防全表扫描竞争、最小化/切页即停）。

[V166 使用说明](docs/V166_使用说明.md) · 聚焦 **DieShiftAnalyze** 增强 `Die_Shift_Analyze.startup.json`（及 `startup_config.json` / `PLP_WF_STARTUP_CONFIG`）对 **DieShiftWorkbench「图层定义」卡片**的原生支持，全量变更经独立只读代码审计子代理（`V166 Code Auditor`）审查并闭环修复全部 11 项问题（1 P0 / 6 P1 / 4 P2）：(1) **6 项可选顶层图层定义字段解析**（`die_shift_studio/startup_config.py`）：新增 `roles`（兼容历史用途别名与 `一并导出`）、`layer_order`、`visibility`、`layer_exports`、`layer_compensation`（精确保留显式 `0.0`）及 `layer_definition`（拒绝非有限浮点 `NaN`/`Infinity`）字段解析与 `apply_startup_layer_overrides()` 增量覆写工具，支持分节优先、直接指向 `.gds`/`.oas` 图纸及空白启动一次性待应用，且对 `RealDataAnalyse` 零告警、零跨包依赖。(2) **新建与已有工程自动应用及持久化**（`die_shift_studio/gui.py`、`die_shift_studio/project.py`）：在打开已有 `.dshift.json` 工程、新建 GDS/OAS 图纸、CLI `--project` 匹配目录/文件及 DXF 导入后自动增量覆写层叠配置表（省略字段保留工程原值，新图未指定 RDL 保持 `+1.5 μm` 默认而显式 `0.0` 生效）；`roles`/`layer_order` 实际变化时自动清理陈旧 `partition_snapshot`/`saved_results`、及时 `refresh_jobs()` 武装定时与关闭自动保存，且在工程保存/重载时完整留存 `layer_definition`。(3) **向后兼容与严格边界隔离**：缺失上述字段时行为与 V165 100% 一致；严格保障 `--measured-output`/`--ipc-endpoint` 仍正常打开 CLI `--project` 且跳过覆写、`auto_open: false` 指定 `project` 时绝不跨工程泄漏、未对齐 GDS 变更不覆写原工程、损坏 GDS 自动打开静默告警不弹阻塞框。

[V165 使用说明](docs/V165_使用说明.md) · 聚焦 **RealDataAnalyse** 新增**完全无窗口 / 零 Qt 命令行模式**并输出面向外部 AI 模型与自动化调度的完整对接 MD 文档，全量变更经独立只读代码审计子代理（`Fast V165 Code Auditor`）闭环修复全部 17 项问题（3 P0 / 8 P1 / 4 P2 / 2 项文档与测试补齐）：(1) **完全无窗口 CLI 引擎**（`RealDataAnalyse/headless.py`、`RealDataAnalyse/main.py`、`die_shift_studio/startup_config.py`、`RealDataAnalyse/transport.py`、`RealDataAnalyse/RealDataAnalyse.spec`、`tools/package_release.py`）：支持 `--headless`/`--no-gui`/`--cli`/`--inspect`/`--dump-config`、`--action auto|import-and-run|import|run|inspect`、`--config`（原生兼容 `DieShiftWorkbench` `RealDataAnalyse.startup.json` 与 `headless: true`）与环境变量触发，**零 PyQt 导入、零界面窗口、零 Windows `MessageBoxW` 弹窗**；完整覆盖三大后端（`[方案一]DieShiftAnalyze` / `[方案二]DieShiftMethod` / `[方案三]DieWarpStudio`）及全部输入/工艺/压缩/W-S 卡控/理论坐标参数；提供 `stdout`（`text` 正则标记或 `--log-format jsonl`）、单文件 UTF-8 日志（`--log`）、原子 `status.json`（`--status-file`）、原子结果 JSON（`--result`）四路实时反馈与确定性退出码（`0`/`1`/`2`/`130`）；支持无锁 `SIGINT`/`SIGTERM` 与 `--cancel-file` 协作式安全停止、`--resume` 自动发现时间戳未完成库零重算续算，以及默认自动关停联动后端与 `--keep-backends` 解除 `atexit` 钩子保留后端。(2) **AI 友好对接 MD 文档**：同步交付 [RealDataAnalyse/HEADLESS_INTEGRATION_GUIDE.md](RealDataAnalyse/HEADLESS_INTEGRATION_GUIDE.md)（随源码包发布）与 [docs/REALDATA_HEADLESS_INTEGRATION.md](docs/REALDATA_HEADLESS_INTEGRATION.md)。

[V164 使用说明](docs/V164_使用说明.md) · 聚焦 **RealDataAnalyse** 完成两项核心功能并经独立只读代码审计子代理（`Fast V164 Code Auditor`）闭环修复全部 8 项问题（1 P0 / 4 P1 / 3 P2）：(1) **芯片理论位置坐标 Excel（`MapSplitStudio` `PKG_Coords`）全链路支持**（`RealDataAnalyse/theory_coords.py`、`projects.py`、`measurements.py`、`excel.py`、`backend_template.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`、`gui.py`）：新增「理论坐标Excel」输入栏及项目目录自动发现（严防混入实测表或干扰二层 DIE 目录发现）；采用零 `scipy` 依赖的 `O(N)` 空间网格一对一匹配（52,224 封装 `< 0.5 s`），对大板理论坐标中有记录但无实测数据的封装，在最终 OAS 中于精确理论原点自动摆放共享未偏移原始封装 Cell（`G_ORIGINAL`，与超规格1原图共享同一 Cell，兼容三大后端/本地 `RigidRunner`/建 Cell 与展平/不输出失效封装，并在补充运行模式自动避让 `Template/` 底图）。(2) **「实时Map显示」独立可视化窗口**（`RealDataAnalyse/live_map.py`、`gui.py`）：在「安全停止」按钮右侧新增始终可点击的「实时Map显示」按钮，弹出独立非模态窗口实时绘制全板理论封装边框（仅画框不填充）、以不同边框色突出有量测封装、以不同填充图案（斜线 / 交叉网格 / 实心）区分未处理 / 正在处理 / 已处理完、绘制带自适应刻度的 XY 坐标轴、以绿/橙/红实时着色 `PASS` / `ERROR` / `FAIL`，鼠标点选封装后在右上角叠加展示状态与问题统计卡片；采用 `PRAGMA data_version` + SQL 侧状态分类、高密缩览向量化光栅化及拖拽直绘，52,224 封装流畅无卡顿。

[V163 使用说明](docs/V163_使用说明.md) · 聚焦 **RealDataAnalyse 联动 `[方案三]DieWarpStudio`** 完成两项根因级稳定性修复（`RealDataAnalyse/transport.py`、`runner.py`、`instances.py`、`gui.py`）：(1) **解除同步预热 15 秒 IPC 超时限制**：`Transport._rpc()`/`request()` 新增按调用覆写的 `timeout` 参数与 `0.25 s` 轮询响应 `stop` 取消（保持 3 参 Mock `rpc` 完全兼容），`wait_task()` 对 `DieWarpStudio` 非批量控制任务默认 60 s 轮询防模型持锁误超时；`Runner.batch()` 为 `session.prepare` 与同步执行的 `batch.begin` 提供最高 300 s 预热超时（`output.configure`/`batch.end` 及 `instances.prepare()` 同步放宽至 60 s），并补齐「校验并转换模板图纸」「初始化批次与后端计算池」阶段提示。(2) **根治 `list index out of range` 与陈旧取消自愈**：修复 `DieWarpStudio` 经 `compute.cancel` 后 `cancel_event` 未复位导致 `session.prepare` 返回 `status='cancelled', error=None` 时，`Runner._error_brief()` 执行 `"".splitlines()[0]` 抛出 `IndexError: list index out of range` 的崩溃；同步加固 `RemoteError`/`_is_memory_error()`/`gui.py` 对空消息及字符串 `error` 的容错，并在非用户停止的 `session.prepare` `cancelled` 时自动交由 `batch.begin` 复位求解器继续运行。

[V162 使用说明](docs/V162_使用说明.md) · 聚焦 **RealDataAnalyse** 完成两项核心升级并经独立只读代码审计闭环修复全部 8 项问题（0 P0 / 4 P1 / 4 P2）：(1) **整版输出同目录自动生成单面良率报表 Excel 与芯片失效检查 TXT Map**（`RealDataAnalyse/panel_reports.py`、`ws_policy.py`、`runner.py`、`layer_runner.py`、`rigid_backend.py`、`tools/package_release.py`）：三大计算后端及 `RigidRunner` 完整发布最终 OAS 后，在同一 `Output/` 目录严格按当前运行的单面（A 面或 B 面）输出完全对齐 `DSM良率与map模板2.xlsx` 的 `62 × 8` 良率报表 Excel（缺失机台元数据留空，直接复用既有 W/S 与 DRC 分类结果零冗余复算）以及规范 12 行 CRLF 头 + `RowData:` 芯片失效检查 TXT Map（4 象限自动输出 `001～004` 或 `011～014`，支持自动识别同面原始机台 TXT Map 按边框偏移精准叠写 `053`/`054`/`000` 并保留 `@@@`/`___`，无原图时按实测坐标自动合成网格）。(2) **最终 OAS 输出与图形优化/压缩深度提速**（`RealDataAnalyse/boundary_optimizer.py`、`result_geometry.py`、`backend_template.py`、`runner.py`）：引入 C++ GEOS `_geos_rdp_indices`（9.0× 提速）、标量零分配混合直曲优化与 `O(n+m)` 单调圆弧上界快验、零边界连通分量变更边包围盒 + 平移不变 DBU 整数缓存 `_cached_rel_delta_dbu` + 4 级渐进筛选（将 `symmetric_difference` 削减 50× 以上）、批量 `flatten` 展平（512 封装仅 `7.7 ms`）及消除阶段 6/7 双重高压缩，真实 16 封装变形 `sh22_quadrants.gds` 整理重写由 **`45.53 s` 降至 `5.17 s～5.91 s`**（提速 **7.7×～8.8×**，体积同步缩至 `548.8 KB`），64 封装重叠版图提速 **17.7×**。

[V161 使用说明](docs/V161_使用说明.md) · 聚焦 **DieShiftAnalyze** 动静区 DXF 输出与往返导入完成两项核心升级并经独立只读代码审计闭环修复全部 15 项问题（1 P0 / 8 P1 / 6 P2）：(1) **彻底修复多芯片复杂拓扑动静区归类错误**（`reconstruction.py`、`branch_regions.py`、`region_abc.py`、`region_export.py`）：根治单动区双芯片、双动区多芯片、3-DIE 链、双芯片+固定过孔 T 型分叉、跨 Voronoi 接缝断片与 ABC 回读拓扑中跟随 DIE2/DIE3 运动的端被误归入静止 `_B` 层的问题，引入按芯片偏移幅度的 `_pick_multi_die_owner`、基于 `source \ active_union` 连通刚体单元的全拓扑完备校验（保留 `custom=True` 用户动区间/端点覆写与 `box_invalid` 隔离）、多芯片多切口 ABC 独立 `local_source` 及四级优先级逐芯片运动掩膜（真实 `Jobs/SH22` 13 个跨芯片固定 RDL 图形误分类由 **7/13 降至 0/13**）。(2) **动静区 DXF 新图层拆分规范与全面向后兼容**（`region_contract.py`、`region_export.py`、`region_import.py`、`dxf_input.py`、`drawing_input.py`、`dxf_controls.py`、`export_ui.py`）：芯片边框由单一 `DIE_REF` 按芯片拆分为 `DIE1`、`DIE2`、`DIE3`…（与 `build_case` 芯片号严格对应，逐芯片补偿与局部导出均保号，封装边框仍为 `PKG_REF`）；固定 RDL 运动侧由 `xxx_A` 按所跟随芯片拆分为 `xxx_A_1`、`xxx_A_2`、`xxx_A_3`…（静止 `xxx_B`、形变区 `xxx_C`）；往返导入、元数据哈希校验（可检出 `_A_1`/`_A_2` 互换）及端点/动区间覆写恢复全面支持新格式并保持对历史 V160 DXF（`DIE_REF` / `xxx_A`）的零报错向后兼容。

[V160 使用说明](docs/V160_使用说明.md) · 聚焦 **DieShiftAnalyze** 完成四项核心更新并经独立只读代码审计两轮闭环修复全部 16 项问题：(1) **修复动静区 DXF 导出报错与回读闭环**（`region_import.py`、`reconstruction_overlay.py`、`dxf_input.py`）：修复含「忽略重构」或孤立图形（`cut=None`）时导出动静区 DXF 触发 `AttributeError: 'NoneType' object has no attribute 'geom_type'` 的崩溃，并修复 ABC DXF 回读时默认 `minimum_edge_um` 收缩微米圆角细边导致的 `_A` 匹配失败（`gd55v1222` 零告警 100% 闭环回读 122 动区 + 1 忽略图形）。(2) **手动修改项目图纸按图形增量保留动静区**（`project_reconcile.py`、`gui.py`）：新增绕向/起点/浮噪共线点无关的规范几何指纹 `figure_geometry_hashes` 与姿态无关切口快照 `partition_snapshot`，采用两阶段按图对齐（阶段 1 重排/翻转/删 DIE 重映射；阶段 2 目标级局部校验与原生/ABC 切口恢复），未受影响与可还原图形保留原动静区，仅确实无法还原的被修改图形重新生成动静区（`gd55v1222` 全图乱序重排仅 `0.71 s`）。(3) **重构路由与预演提速**（`reconstruction_route.py`、`reconstruction.py`）：引入 O(V) 单切半平面快路径、预准备几何 + KDTree + 欧氏 A* 路径追踪、单段截面宽度批算与冻结查找表恢复固定区间 `_try_fixed_plan` 跳过冗余 `choose()` 扫描。(4) **彻底删除全部显卡/CUDA 加速代码与功能**：移除 `cuda_driver.py`/`cuda_kernels.*`/`--gpu-info`/「显卡加速」UI 选项与后台检测线程，全面纯 CPU 运行，同时 `ViewSettings.from_dict()` 无缝向后兼容加载含 `"acceleration": "cuda"` 的历史工程。

[V159 使用说明](docs/V159_使用说明.md) · 聚焦 **RealDataAnalyse 与 DieShiftWorkbench V17 启动自动化联动**（`die_shift_studio/startup_config.py`、`RealDataAnalyse/gui.py`）并经独立只读代码审计闭环修复全部 7 项问题：(1) **启动配置与环境变量扩展**：`RealDataAnalyse.startup.json` 新增 `auto_create_task`、`auto_compute_panel`、`auto_close_on_finish`（默认与 `auto_compute_panel` 一致）、`workers`（`1～64`）与 `memory_mb`（`128～1048576`），支持 `PLP_WF_AUTO_CREATE_TASK`、`PLP_WF_AUTO_COMPUTE_PANEL`、`PLP_WF_WORKERS`、`PLP_WF_MEMORY_LIMIT_GB` 环境变量兜底（缺省或 `auto_open=false` 全关，越界值安全回退默认，与 V15/V16 完全向后兼容）。(2) **GUI 无竞态自动衔接**：`open_folder()` 完成后按配置会话级应用 `workers`/`memory_mb`（不覆写磁盘 `RealDataAnalyse.project.json` 原设置）；开启 `auto_create_task` 且存在可用测量文件时自动切至「任务运行」页并触发 `do_import()`（缺文件或失败仅提示不崩溃）；开启 `auto_compute_panel` 且建任务成功后自动触发 `do_run()`。(3) **无人值守防卡死保护**：自动整版计算正常完成（含 `completed_with_errors`）时不弹任何阻塞模态完成框，结果正常落盘并支持按 `auto_close_on_finish` 同步关停联动后端后干净退出（异常失败保留窗口供排查）。

[V158 使用说明](docs/V158_使用说明.md) · 聚焦 **RealDataAnalyse 全后端通用线宽/线距卡控、超规格1自动填充共享原始图形 Cell、ERROR 零重复计数及避免重复 DRC 校验** 完成升级并经独立只读代码审计闭环修复全部 7 项问题：(1) **全后端通用「线宽/线距卡控策略」**（`RealDataAnalyse/gui.py`、`ws_policy.py`）：在「忽略DRC」行正下方新增复选框「线宽/线距卡控策略」（默认不勾选，方案一/二/三通用），下一行展开应对策略下拉框（`无` / `超出规格1自动填充原始图形`）、两位小数 `线宽`/`线距` 输入框及按策略自动显隐的 `规格1 线宽`/`规格1 线距` 输入框，完整持久化与续算冻结。(2) **进度条实时「超规格1」与 ERROR 零重复计数**（`gui.py`、`ws_policy.py`、`excel.py`、`runner.py`、`layer_runner.py`、`storage.py`）：启用「超出规格1自动填充原始图形」时进度条在 `FAIL` 后实时显示 `超规格1 <N>`；`ERROR` 严格按封装去重统计所有存在本软件卡控违例或计算后端 DRC/断连问题的封装（零重复计数），超规格1封装计入 `超规格1` 与 `ERROR` 但不计入 `FAIL`（`筛选FAIL` 自动排除，`筛选ERROR` 与 `*_ERROR.xlsx` 完整包含）。(3) **超规格1共享原始图形 Cell（`G_ORIGINAL`）替换**（`ws_policy.py`、`backend_template.py`）：触发超规格1时抛弃重构结果与诊断标记，在对应封装位摆放复用唯一共享 Cell `G_ORIGINAL` 的名义原始图纸（遵循工程导出层与图层补偿，三后端及建 Cell/展平全对齐，且不受「不输出失效封装」留空影响）。(4) **避免重复 DRC 校验**（`runner.py`、`layer_runner.py`、`result_geometry.py`、`drc_ws.py`）：方案一直用回执 W/S `O(1)` 判定零复算；方案二优先用回执或纯刚性源图独立 `_source_ws` `O(1)` 复用；方案三合入既有单遍去重扫描并在 `无` 策略下跳过阶段 6 冗余重写。

[V157 使用说明](docs/V157_使用说明.md) · 聚焦 **RealDataAnalyse 与 DieShiftWorkbench 深度联动及计算后端无打扰后台启动** 完成四项升级并经独立只读代码审计闭环修复全部 8 项问题：(1) **方案一自动发现与工作台目录联动**（`RealDataAnalyse/transport.py`、`gui.py`）：`resolve_app(BACKEND_DIE_SHIFT)` 补齐 `root`、`root/dist`、`root/DieShiftAnalyze(/dist)`、`root.parent/DieShiftAnalyze(/dist)` 自动探测并支持 `Die_Shift_Analyze*.exe` / `DieShiftAnalyze*.exe` 数值版本排序与源码 `main.py`（规避误选外层或自身 `main.py`）；同步兼容 `RealDataAnalyse.startup.json` 的 `"backend_dirs"` 与 `PLP_WF_BACKEND_DIR_DIESHIFT`/`_METHOD`/`_DIEWARP` 环境变量（已有有效手动 `QSettings` 目录时优先保留手动目录，否则优先工作台目录，且不覆写 `QSettings`）。(2) **工作台启动默认进入「任务运行」页**（`die_shift_studio/startup_config.py`、`RealDataAnalyse/gui.py`）：支持可选 `"initial_tab"` 与 `"backend_dirs"` 且在 `"auto_open": false` 时零警告完整透传；命中 `initial_tab == "task"`、`PLP_WF_INITIAL_TAB == "task"` 或任一工作台环境变量时自动切换至「任务运行」页。(3) **完全向后兼容**：旧版 `startup.json` 零报错零警告。(4) **三大计算后端隐藏/后台启动不挡主界面**（`transport.py`、`die_shift_studio/gui.py`、`main.py`）：方案一注入 `RDA_HIDDEN_BACKEND=1` 真隐藏无窗口运行并确保 `app.shutdown`/异常干净退出；方案二原生无界面加 `SW_HIDE`；方案三及旧版 EXE 在非 Windows 自动 `offscreen`、在 Windows 叠加 `SW_SHOWMINNOACTIVE` 与私有强类型 `WinDLL('user32')` 后台守护即时最小化并压至 `HWND_BOTTOM`（含防陈旧 `endpoint.json` PID 复用校验）。

[V156 使用说明](docs/V156_使用说明.md) · 聚焦 RealDataAnalyse 完成五项升级并经独立只读代码审计闭环修复全部 7 项缺陷（3 P1 / 4 P2）：(1) **`[方案二]DieShiftMethod` 输出选项升级**（`gui.py`、`layer_runner.py`、`backend_template.py`）：新增「结果自动建Cell」（默认不勾选，关闭时递归溶解 `Package_*` 及 `Package_*_L*` 至 `TopCell` 并保留共享 `G_L*` / `G_TEMPLATE`）与「紧凑编码」+ 压缩等级（默认勾选、等级 6，与其他后端一致），删除原「按封装 / 物理层建立 Cell…」标签。(2) **彻底删除计划任务功能**：移除 `plans.py`、`plan_ui.py`、「计划任务」/「创建计划任务」按钮、`--run-plans` 及全部测试/打包/CI 引用。(3) **后端启停圆圈旋转加载动画与参数锁定**（`widgets.py:LoadingOverlay`、`gui.py`、`instances.py`、`runner.py`、`layer_runner.py`）：后台启动、连接、重启或关闭联动后端（含 `closeEvent` 异步线程关停保动画）时展示平滑旋转圆环遮罩并禁止修改参数。(4) **补充运行模式多余 Excel 自动取消勾选**（`supplement.py`、`projects.py`、`gui.py`）：当 `Excel/` 存在多份 `*_compensation` 或 `*_ERROR` 表格时自动选取最佳配对并取消勾选多余项，避免报「检测到多个方案二补偿表格」。(5) **`DieShiftWorkbench` 启动默认进入「任务运行」标签页**：自动识别工作台启动环境直接切至「任务运行」页。

[V155 使用说明](docs/V155_使用说明.md) · 为 `[方案二]DieShiftMethod` 补齐打包后可执行文件 `DieShiftMethod_V*.exe` 的全链路发现与应用支持：`RealDataAnalyse/transport.py` 将 `BACKEND_LAYER` 可执行文件主名扩展为 `('DieShiftMethod', 'LayerCompensation')`（按数值版本号 `V<N>` 降序匹配，同版本优先 `DieShiftMethod_V*.exe`，兼容旧版 `LayerCompensation_V*.exe`/`*.exe` 及源码脚本），并新增 `installation()` 同目录与 `dist/`、`DieShiftMethod/`、`DieShiftMethod2/RE_gds_analysis/dist/` 等多级目录自动发现（严格隔离 `DieShiftAnalyze` 自身 `main.py`）；`transport.py`/`instances.py` 同步兼容后端回报 `LayerCompensation`/`DieShiftMethod`；`gui.py` 在程序目录栏与日志直接显示命中的具体 EXE 文件名；`projects.py`/`re_project_format.py`/`startup_config.py` 补齐 `.dmethod.json` 工程共存消歧、`mode='multi'` 及启动配置识别。

[V154 使用说明](docs/V154_使用说明.md) · 聚焦 RealDataAnalyse 落地四项核心升级并经独立代码审计闭环修复全部 12 项缺陷：(1) **三大计算后端统一方案命名**：界面、日志与联动提示统一展示为 `[方案一]DieShiftAnalyze`、`[方案二]DieShiftMethod`、`[方案三]DieWarpStudio`（兼容旧内部 ID 与别名）。(2) **补充运行模式与方案二 → 方案三刚体基准衔接**（`RealDataAnalyse/supplement.py`）：`Excel/` 放入上一轮 `Output/*_ERROR.xlsx`（或方案二同步直接导出的 `*_ERROR.xlsx` + `*_compensation.xlsx`）时自动切换为补充运行模式，仅重算 `ERROR`/`FAIL` 封装并与 `Template/` 下旧结果 OAS 自动合并替换旧失败 Cell；上一轮为方案二且补充轮为 `[方案三]DieWarpStudio` 时，按精确 SE(2) 合成计算刚体基准与残差 DIE 位姿经 `rigid_base` 传入，完整协议规范见 [DIEWARP_SCHEME2_BASE_IPC.md](docs/DIEWARP_SCHEME2_BASE_IPC.md)。(3) **`Template/` 多图纸自动合并**（`RealDataAnalyse/backend_template.py`）：支持自动发现与多选全部 `.oas`/`.gds`/`.oasis` 模板，零命名冲突、跨单位保精度合并至最终 OAS。(4) **新增「不输出失效封装」复选框**（默认不勾选）：勾选后全后端输出最终 OAS 时自动留空全部 `ERROR`/`FAIL` 封装（不建 Cell 时亦保留 `G_COMMON` 共享引用），同时保留任务表与 `Output/` Excel 记录。

[V153 使用说明](docs/V153_使用说明.md) · 新增两项高频易用性功能并完成独立代码审计闭环：(1) **DieShiftAnalyze 关闭时自动保存工程**（`die_shift_studio/project_autosave.py:save_on_close()` + `gui.py:closeEvent()`）：已打开命名工程且存在未保存的设置改动、暂存编辑、最小面积/边长调整（`load_gds(preserve_autosave=True)`）或完整未落盘评估结果时，关闭窗口自动落盘（即使已关闭定时自动保存亦生效，先提交焦点 `QAbstractSpinBox` 文本并回滚未校验重构编辑）；未命名图纸、无修改工程与 `RealDataAnalyse` 实测 IPC 托管退出（`_close_skip_autosave`）严格跳过写盘且绝不弹窗或阻塞关闭。(2) **RealDataAnalyse 全后端自动输出 `Output/<输出名>_ERROR.xlsx`**（`RealDataAnalyse/excel.py:export_error_excel()`，流式 `Workbook(write_only=True)` 低内存写出并强制文本单元格防公式解析异常）：与界面 `gui.py` 共用 `ERROR_FILTER_WHERE` 与 `format_task_table_row()`，完整流程结束后自动在 `Output/` 输出「任务运行」表勾选「筛选ERROR」后的全部行（无 200 行分页截断，0 行时输出仅含表头的空 Excel），统一覆盖 `DieShiftAnalyze`、`DieWarpStudio`、`LayerCompensation`、`RigidRunner` 及计划队列。发布前经独立代码审计子代理审查并闭环修复全部 12 项缺陷（2 P0 / 5 P1 / 5 P2）。

[V152 使用说明](docs/V152_使用说明.md) · 在 V151 基础上将 `RealDataAnalyse` 关闭时的同步自动关闭与零残留进程树清理机制全面扩展至全部三个后端——`DieShiftAnalyze`、`DieWarpStudio` 与 `LayerCompensation`（`DieShiftMethod` / `RE_gds_analysis` 分层补偿服务）：凡经由打开项目、启动配置自动打开、「启动预演软件」、实测导入、批量计算（含 `Runner`/`LayerRunner`/`PlanRunner` 及回收重启）或无界面 CLI 拉起及孤立接管的专用 `--measured-output` 后端均统一追踪 PyInstaller `--onefile` bootloader + 内层 Python + 递归工作池进程树，在窗口关闭、CLI 退出或 `atexit` 时同步优雅发送 `app.shutdown`（宽限期提升至 10 s，全进程退出即刻返回）并对顽固或父退子留残留进程按 `create_time` 校验先子后父批量强杀回收与清理陈旧端点；同步修复源码模式 `python3` 父进程不被误判为 PyInstaller bootloader、为非本进程拉起的活动接管实例（含 `batch`/`running`/`sealing_tasks`）新增跳过保护，并在 `LayerCompensation` 源码发现中优先识别 `layer_compensation_service.py` 与支持 `DieShiftMethod` 启动配置别名。

[V151 使用说明](docs/V151_使用说明.md) · RealDataAnalyse 新增联动 `DieWarpStudio` 全生命周期托管与零残留进程树关闭机制，同步深度加速阶段 5（`图形优化与过孔整理`）：无 KLayout `drc_ws` 改用纯 C++ AABB `STRtree` 盒查（单层提速 **10×～24×**）、`boundary_optimizer` 单调圆弧偏差检验与向量化快筛、`result_geometry` 变更边包围盒过滤与批处理 `factor_vias`（512 封装 GD55 过孔归类提速 **4.50×**，禁用 KLayout 单核基准 `PGD181` 提速 **5.28×**、`sh22V33` 提速 **2.21×**），并闭环修复独立代码审计 11 项问题。

[V150 使用说明](docs/V150_使用说明.md) · 打包输出全线带版本号 `Vxx`（`Die_Shift_Analyze_V150.exe`、`RealDataAnalyse_V150.exe`、`LicenseManager_V150.exe`）：三份 PyInstaller `.spec` 动态读取 `die_shift_studio.__version__`，`BUILD.bat` / `LicenseManager_BUILD.bat`（通过 `die_shift_studio.dependencies --version` 并防含括号/`&` 路径引号剥离）、`DieShiftAnalyze_RUN.bat` / `RealDataAnalyze_RUN.bat`（纯 CMD 数值优先选最高 `V<N>` 并兼容旧版无版本号 EXE 与 `eol=:` 防异常文件名）、`RealDataAnalyse/transport.py`（版本感知后端发现与软链 `.resolve()`）、`RealDataAnalyse/rigid_backend.py`、`die_shift_studio/startup_config.py`（优先支持 `<EXE主名>.startup.json`）、`tools/windows_acceptance.py` 及 GitHub Actions Windows CI 全链路同步适配。彻底修复中键拖动画面边缘出现未加载空白区域（"露馅"）的问题：`die_shift_studio/navigation.py` 改为直接实时矢量平移 `_draw_live_pan()`（动态轻量化网格 + 离屏透明图例缓存 + 标注/边框临时防溢出裁剪，单帧 `1.16～2.71 ms`，5000 多边形 `6.83 ms`），联动 `die_shift_studio/gui.py` 的 `flush_pan_viewport()` / `prepare_pan_viewport()` / `commit_pan_viewport()` 在触达 `±35%` 预加载 `view_bounds` 前同步重载下一块视口几何，任意缩放与跨多屏长拖均零白边露馅；`CutDrag.move` 与 `WidthOverlay.hover` 在拖动期间短路防重绘闪烁。发布前经独立只读代码审计子代理审查并闭环修复全部 9 项问题（1 P0 / 5 P1 / 3 P2）。

[V149 使用说明](docs/V149_使用说明.md) · DieShiftAnalyze 与 RealDataAnalyse 双软件新增可执行文件同目录启动配置 JSON 支持（`die_shift_studio/startup_config.py`，默认读取 `startup_config.json`，并支持分软件覆写文件 `Die_Shift_Analyze.startup.json` / `RealDataAnalyse.startup.json`）：检测到有效配置且开启自动打开（`"auto_open": true` + `"project"`）时在启动后自动打开指定工程（支持相对 EXE 目录路径、绝对路径、Windows 反斜杠、中文路径、UTF-8 BOM、`Jobs/` 工程名及共用/分软件独立节，RealDataAnalyse 同时支持 `"link"` 与不覆写 `QSettings` 的会话级 `"backend"`）；未检测到配置文件、关闭 `"auto_open"` 或配置路径为空/无效时均保证原有默认启动状态且零启动阻塞弹窗，同时严格绕过 `--measured-output`/`--ipc-endpoint` 实测联动与无界面批处理模式；发布前经独立代码审计子代理审查并闭环修复全部 11 项问题。

[V148 使用说明](docs/V148_使用说明.md) · DieShiftAnalyze 彻底修复 DXF 导入后无法自动建立动静区的问题并打通全部触发入口：新增 `inspect_dxf_scale_mismatch()` 与 `suggest_dxf_import_defaults()`（支持 `INSERT` 块展开、`$EXTMIN`/`$EXTMAX` 回退与大文件头部流式扫描），自动识别头部声明 mm（`$INSUNITS=4`）但实际为 μm 坐标的 CAD 图纸并建议 `1 μm/单位` 与 `polyline_mode=3` 合并零宽轮廓（保留真实毫米图纸 `1000 μm/单位`，`dxf_input.load` 同步提速 **39.7×**）；确保勾选「重构预演」与手动点击「重置划分」（含取消勾选或失败回滚后）均可靠触发自动动静区划分（`P0BJ87PQ0001.dxf` 稳定自动生成 12/12 动区），并修复无旧帧/新指派运动过孔 `KeyError` 与重置缓存并发关库竞态；未设置封装边框或芯片边框时改为状态栏与日志温和提示，**不再弹出 `QMessageBox.warning` 警告框**（同时保留已设边框的真实几何报错与实测 IPC 失败回报）。同步深度优化计算与操作流畅性：`RoutePlan` 失败缓存与半平面单切快路径、`build_source` 分层惰性规划、`spacing()` 向量化批查与包围盒剪枝、`Navigation` 中键平移实时 RGBA 零分配 blit、`ReconstructionOverlay` 8 槽姿态场景 LRU 缓存及刻度/空轴标签优化（SH22 冷启动提速 **1.95×**、`spacing` **4.87×**、稳态切姿态 **1.74×**、中键实时平移 **8.71×**；A12 冷启动 **2.05×**、中键实时平移 **8.82×**）；发布前经独立代码审计子代理审查并闭环修复全部 16 项问题。

[V147 使用说明](docs/V147_使用说明.md) · RealDataAnalyse 彻底根治阶段 5（`图纸优化与过孔整理`）在 Windows 打包版（无内置 `klayout` 模块）下的长时间卡死问题：全面重写纯 Shapely 线宽/线距测量 `_shapely_geom_min_ws()`（向量化边段提取 + `20 μm` 倍增渐进半径探测 + 向量化投影重叠距离与内缩点 `contains_xy` 早退 + 非对称 `w_done`/`s_done` 上界剪枝 + GDSII 孔桥预修复 + 取消响应），在禁用 KLayout 单核基准下 16 封装唯一变形 `PGD181` / `sh22V33` 整套阶段 5 仅 **`2.88 s` / `4.74 s`**（与 KLayout 误差 `< 0.003 μm`），并补齐阶段 5 全子阶段实时进度与心跳保活；同时彻底修复 `Failed to remove temporary directory` 报错与后台重任务并发冲突：新增 PyInstaller `--onefile` 进程树级批量清理（`terminate_process_trees` + `atexit` LIFO 优先回收 + 窗口关闭排空）、`_clean_child_env()` 与加锁 `SetDllDirectoryW` 重置杜绝父子 EXE 共享 `_MEI*` 目录、`SafeTemporaryDirectory`/`safe_rmtree`/`resilient_replace` 全链路 Windows 瞬态锁重试、唯一 `.writing.oas` 临时路径及跨实例锁自适应退让调度；发布前经独立代码审计子代理专项审查进程与文件保存链路并闭环修复全部 12 项缺陷。

[V146 使用说明](docs/V146_使用说明.md) · DieShiftAnalyze 普世修复 DXF 导入过孔/闭合轮廓缺失缺陷：针对 CAD 图纸中同一空间存在完全重合的重复闭合实体导致 KLayout XOR 合并模式（`polyline_mode=0/3/4`）奇偶抵消丢孔的问题，新增按空间与 DBU 精确网格规范化去重（覆盖 `CIRCLE`、零宽闭合 `LWPOLYLINE`/2D `POLYLINE`、全闭合 `ELLIPSE`、含权重与节点向量的 `SPLINE`、退化整圆 `ARC` 及纯重复 `LINE`/`ARC` 连通分量按 `gcd` 降重，绝不破坏正常 2×1/3×3 拼接网格与同心孔，`P0BJ87PQ0001.dxf` 14/14 过孔完整恢复）；同步深度优化实测输出与 UI 交互流畅性：`native_ops`/`drc_ws` 复用 DRC 边对下界与 `kdb.Region`（`measure_nets_min_ws` 提速 **>5×** 且 100% 数值等价）、`oas_fixed_copper` 精确整数面积校验与多源并发切分（SH22 `Store.write` 提速 **5.17×**）、`measured_issues` 批次持久 WAL `IssueWriter`（问题入库提速 **8.9×～13.6×**）、`session_cache` 有界体积估算，以及 `SceneRenderer` 零重绘悬停 blit / 离屏图例缓存与 `ReconstructionOverlay` 有界 LRU 缓存（SH22 悬停提速 **6.4×**、平移提速 **2.14×**、姿态切换提速 **1.73×**）；发布前经独立代码审计子代理审查并闭环修复全部 17 项问题。

[V145 使用说明](docs/V145_使用说明.md) · RealDataAnalyse 彻底修复阶段 7 最终保存误报「目标文件被其他程序修改，保留新旧输出等待人工处理」导致的永久死锁（包括已卡在阶段 7 的历史任务可直接继续保存）：目标文件变化或新出现时自动归档至 `Cache/History/<run_id>/`（零数据丢失，重试零重复多 GB 拷贝）后顺利发布，旧目标已删除时直接发布不再误报；新增 `atomic_replace()` 支持 Windows 瞬态文件占用退避重试与跨卷 `EXDEV` 原子移动，加固 `archive_file()` 跨文件系统兼容性与 `OtherOutputFiles` 锁定容错；同步修复 `LayerRunner` 同类发布缺陷与 `InterruptedError` 透传、`CBlockJoin` 退出码 0 队列竞态、`compose_cblock`/`rpool` 异常快速回收与超时续写、末段后台整理调度及 `G_*` 邻域去重性能问题，并经独立代码审计子代理审查闭环修复全部 12 项缺陷。

[V144 使用说明](docs/V144_使用说明.md) · RealDataAnalyse 彻底消除 5712 封装大板阶段 4（`OAS 分段封存`）与阶段 5（`图形优化与过孔整理`）超时卡点：将 `DieWarpStudio` 阻塞式单核 W/S 校验并入并行阶段 5（配合严格上界裁剪、RDL 去重与多进程并行），阶段 4 阻塞归零；为 `DieShiftAnalyze` 私有层（固定 RDL）接入 `SharedGeometry.encode_private` 批量与动态缓存，启用 `Store(write_crc=False)` 标准 256 字节 END 记录与多线程并发 C zlib 压缩；阶段 5 以数学等价的 `(B Δ A) ⊆ (B ∪ A)` `PreparedGeometry` 预筛替代高开销预拆 sliver（较 `dwithin` 快 **9.4×**），叠加 `boundary_optimizer` 标量快路径、段内多核并行池及跨进程整型心跳 `PoolWatch`（杜绝慢尾超时误杀）；全面抬升阶段 3/4/5/6 多核利用率（8～12 核下 5712 封装后处理附加耗时由 `> 1.5 小时` 压降至 **`~2～6 分钟`**），并经独立代码审计子代理审查修复全部 9 项缺陷。

[V143 使用说明](docs/V143_使用说明.md) · RealDataAnalyse 全面取消 OAS 分段封存/整理/合图/发布环节的慢速 CRC32 与 SHA-256 全量回读校验（改用 `O(1)` 文件印记与同卷硬链接归档，`gdstk`/`KLayout` 原生兼容）；默认分段上限由 `256` 提升至 **`512` 封装**；新增服务端 `async_seal` 后台异步封存与 `BatchWorkers` 热池复用，分段封存期间后台无缝继续计算下一段封装并按 FIFO 排队流水推进；同步向量化 `oas_stream.polygon_rings` 与批量缓存 `SharedGeometry`（16 封装 GD55 `Store.prepare` 提速 **65.7×**），1024 封装 GD55 终期 `CBlockJoin` 收尾仅 **`1.24 s`**（较 V141/V142 等级 9 + 梯形检测 + CRC32 提速 **12.8×**）。

[V142 使用说明](docs/V142_使用说明.md) · RealDataAnalyse 新增 `CBlockJoin` / `compose_cblock` 零重压缩并行 C++ CBLOCK 流式合图（`O(1)` 内存，8 段 GD55 收尾提速 **6.7×**）与 `result_geometry` / `boundary_optimizer` 跨段缓存 + 包围盒预滤（多段整理热段再提速 **4.0×**）；全面落地子进程卡死强制回收重启重试与低内存可取消等待机制；全部错误信息统一为「阶段 / 问题 / 后果 / 解决建议」四要素并细化全流程连续进度条；为 `LayerCompensation` 显示并生效「忽略重构」「忽略DRC」阈值行（兼容新旧服务）；进度条新增实时整面最窄线宽/线距显示（`W/S:11.51/12.12`，断点持久化）。

[V141 使用说明](docs/V141_使用说明.md) · RealDataAnalyse 彻底解决 OAS 收尾卡顿（图纸优化同层批量 C++ `STRtree` 提速 **16.4×** 且压缩率提升 **2.8×**，计算期多进程并行整理 + 终期原生 C++ 高速合图并实时汇报每段进度）、自动排队拆分为计算/保存错峰并行（前任务整理保存时后任务立即开始批量计算，内存/CPU 自适应护航）、全流程统一 `[1/8]..[8/8]` 编号阶段显示（分层补偿为 `[1/6]..[6/6]`）。

[V140 使用说明](docs/V140_使用说明.md) · 改善多孔附近的边界拖动，保留分层补偿报告，RealDataAnalyse 使用绿色图标。

[V139 使用说明](docs/V139_使用说明.md) · 普适修复极端偏移下补线区压缩压穿误报、斜向接缝半格微缝断开及共点外扩交点误报（A12 316 组极端姿态硬失败归零），并全面提速重构计算与 DXF / OAS / GDS / 动静区 DXF / 工程缓存保存速度（实测提速 2.5×–3.7×）。

[V138 使用说明](docs/V138_使用说明.md) · RealDataAnalyse 合入 `v1215` 分支（`LayerRunner` 原生分层 Cell 整板输出）、图纸优化斜线两点化彻底去除冗余边界点、默认勾选「图纸优化」与「紧凑编码」、Excel 复选框旁新增「重新读取」按钮、同时支持 `.exe` 与 `main.py` 方式启动后端，并持续优化 OAS 编码与保存速度。

[V137 使用说明](docs/V137_使用说明.md) · 小圆点边界线随动优先于中心图形且保持刚性整体平移与两端补线适配、静止边线严格保静、修复边界线显示不完整与异常连接、重构预演及良率全流程提速，并修复 Windows 打包 EXE `multiprocessing` `PermissionError: [WinError 5]` 报错。

[V136 使用说明](docs/V136_使用说明.md) · RealDataAnalyse 全过孔层同形归类嵌套共享 Cell（与结果图纸压缩同步开关）、图纸优化参数独立行自动显隐、图纸优化输出速度深度提速、清理远端多余合并分支，并修复 DieShiftAnalyze Windows 后台良率管道 `WinError 109` 崩溃。

[V135 使用说明](docs/V135_使用说明.md) · 小圆点边线独立约束，支持强制使用内置 KLayout Python 包。

[V134 使用说明](docs/V134_使用说明.md) · 合入 `v1214` 分支功能、总耗时断点持久化累计、独立进程阶段性写入最终 OAS 与缓存清理、替换为「图纸优化」边界优化插件算法。

[V133 使用说明](docs/V133_使用说明.md) · RealDataAnalyse 多实例自动排队防争抢、原生 C++ OAS 合并大幅提速、异常中断/内存不足/重开软件无缝续算恢复。

[V132 使用说明](docs/V132_使用说明.md) · RealDataAnalyse 任务表新增「坐标」列与互斥「筛选FAIL / 筛选ERROR」复选框，并行流式 OAS 合并与校验/保存提速。

[V131 使用说明](docs/V131_使用说明.md) · RealDataAnalyse 常驻进度栏在 FAIL 前新增 ERROR 封装数（存在 DRC/断连问题的封装数，包含 FAIL），并完成两组新实测大板案例核查。

[V130 使用说明](docs/V130_使用说明.md) · RealDataAnalyse OAS 边界与公共图形整理加速及批中后台单进程同步整理、MemoryError 恢复与后端安全重启、真实中止原因与调度稳定性优化。

[V129 使用说明](docs/V129_使用说明.md) · 切口共点量测和局部交叉恢复、分区日志、重构预演提速。

[使用说明](docs/V128_使用说明.md) · 支持无 TransRecord.csv 的四象限大板配准，保留重构划分，新增“重置划分”。

V127 合并 NoLock 和 method2gds。两个程序启动时均免授权。RealDataAnalyse 增加分层刚体补偿后端。[V127 使用说明](docs/V127_使用说明.md)

V126 修复无孔动区的拖动、直线补偿与共点边线高亮，同步支持已命名工程的自动保存。[V126 使用说明](docs/V126_使用说明.md)

V123 修复随附工程重构预演无法显示的问题，并减少绘图和重构候选角度计算的重复工作。[V123 使用说明](docs/V123_使用说明.md)

V122 修复 XD46 截面及多动区限位，优化实测输出并精简随附案例。[V122 使用说明](docs/V122_使用说明.md)

V121 改进无孔动区框选，支持双侧过孔限位和共点四边独立随动。[V121 使用说明](docs/V121_使用说明.md)

V120 支持无过孔端的手动动区、边界碰合后的单侧型变，并完善 Windows 中文安装及图纸路径兼容。[V120 使用说明](docs/V120_使用说明.md)

V118 支持 Windows 中文工程、图纸、测量表及输出路径，并在实测 OAS 中保留模板中文图层名和标注。[V118 使用说明](docs/V118_使用说明.md)

V117 修复 SH22 大批次阶段切换，按写出体积筛选固定 RDL 公共区。[V117 使用说明](docs/V117_使用说明.md)

V116 修复 XJ88 环路补偿时固定端随动，并缩短极端姿态的联合核验时间。[V116 使用说明](docs/V116_使用说明.md)


V115 修复 XJ88 环形铜面增区后的极端姿态断线，重构良率改由独立后台进程运行。[V115 使用说明](docs/V115_使用说明.md)


V114 修复含孔洞分支环路图形无法手动框选动区与右键增加动区的问题，并修复相同动静区划分下调小偏移范围（如 SH22 `3.5, 3.5, 0.4`）时因自动忽略及 `safe_vias` 丢孔导致的异常良率下降。[V114 使用说明](docs/V114_使用说明.md)

V113 实测输出支持边界精简、边缘优化与紧凑编码。四象限案例位于 `Jobs/SH22_四象限验证`，机台文件放入项目的 `RealDataAnalyse/Excel`。[V113 使用说明](docs/V113_使用说明.md)

V112 支持 RealDataAnalyse 四象限机台坐标导入，随包提供 SH22 四象限验证工程、原始测量表和模板。批处理按后端能力调整回执和任务队列。[V112 使用说明](docs/V112_使用说明.md)

V111 修复 SH22 连续良率计算中的运动分区合并异常，并复用多姿态共用的名义铜形。[V111 使用说明](docs/V111_使用说明.md)

V110 修复 SH22 良率计算的几何回退异常，并减少异网裁剪、线宽线距候选检查和极端情况表重复刷新。[V110 使用说明](docs/V110_使用说明.md)

V109 改进实测 OAS 的固定 RDL 复用，并支持两个后端在安全停止、完全退出后按封装续算。Die Shift Analyze 与 RealDataAnalyse 同包发布。[V109 使用说明](docs/V109_使用说明.md)

V106 修复实测批量输出运行数个封装后卡死的问题：限制客户端在途并发窗口避免 IPC 槽位饥饿、优化轮询退避间隔、`ping`/`task.get` 脱离 Qt 主线程直接线程安全响应，并限制计算子进程 BLAS 线程数避免多核争抢，与 RealDataAnalyse 联合发布。[V106 使用说明](docs/V106_使用说明.md)

V104 补齐 RealDataAnalyse 接入 DieWarpStudio 时的完整功能（`ERROR`/`ERROR2` DRC 标记、`FAIL` 问题封装标记、结果自动建 Cell、结果图纸压缩、忽略重构/忽略 DRC、模板图纸）并优化多进程资源调度与自适应 IPC 轮询，显著提升批量输出吞吐与资源利用率，与 RealDataAnalyse 联合发布。[V104 使用说明](docs/V104_使用说明.md)

V103 完善 RealDataAnalyse 与 DieWarpStudio 双端联动：切换后端或手动选择程序目录时自动刷新 IPC 入口位置、选择项目文件夹自动打开对应后端的 `Jobs` 目录、修复连接 DieWarpStudio 无限轮询 `info` 并完整跑通批处理 OAS 输出，与 RealDataAnalyse 联合发布。[V103 使用说明](docs/V103_使用说明.md)

V102 为 RealDataAnalyse 新增「计算后端」下拉菜单（`DieShiftAnalyze` / `DieWarpStudio`）及「选择程序目录」配置功能，完整兼容 Protocol 1 本地 IPC 接口与双后端启动路径约定，与 RealDataAnalyse 联合发布。[V102 使用说明](docs/V102_使用说明.md)

V101 修复打开旧工程或切换「跨拐角拖动」时大孔盘短走线触发 `'NoneType' object is not subscriptable` 的重构回撤报错，并优化阶段 4/4 连续良率核验的暖进程池复用与实时逐姿态进度反馈，与 RealDataAnalyse 联合发布。[V101 使用说明](docs/V101_使用说明.md)

V100 修复工程切换闪退与多次拖动后重构计算卡死，改进 RealDataAnalyse 压缩按动静区边界干净切割杜绝自相交，新增「跨拐角拖动」设置并提升自动重构区优先落直边的权重，同时进一步提速重构预演与良率计算，与 RealDataAnalyse 联合发布。[V100 使用说明](docs/V100_使用说明.md)

V96 实测输出默认复用封装的公共图形，减小 OAS 体积。[V96 使用说明](docs/V96_使用说明.md)

V94 按实际铜与图形来源归并失效概率，补采极端附近的低概率姿态，并行执行联合核验。[V94 使用说明](docs/V94_使用说明.md)

V93 保留右键前的选集，恢复重构零位状态和单值失效概率，将重构预演与宽度分析设为互斥。逐网络工艺输入用浅蓝底区分。[V93 使用说明](docs/V93_使用说明.md)

V92 支持用图纸文字标记网络，并由层叠表统一控制图纸输出。重构良率在用户设置的 X/Y/角度正态分布上抽取实际姿态，联合检查型变铜及 DRC。另修复 DXF 图形碎片导入和多段切口检查。[V92 使用说明](docs/V92_使用说明.md)

V90 合并完整 v120111 源码中的重构预演设置、DXF 输出设置和 DRC 设置：新增「补线区按尺寸DRC修整」开关、DXF 近 180° 折线修复（默认 1°）以及切口位置/补线区间距检查；图形右键仍不提供「设置特定线宽线距」，逐网络工艺继续使用 V87 的「网络 → 修改设计规则」。见 [V90 使用说明](docs/V90_使用说明.md)。

V89 修复 V88 合并后 `.bat` 仅 LF 换行导致的双击闪退（恢复 CRLF 并固定 `*.bat -text`），其余功能与 V88 相同：`DSA_DEBUG` 调试启动/授权跳过、OpenSSL 3 兼容、KLayout 可选预检；图形右键不再提供特定线宽线距，统一使用 V87 逐网络「修改设计规则」。见 [V89 使用说明](docs/V89_使用说明.md)。


V88 合并 `v1203` 协作分支：`DSA_DEBUG=1` 源码调试启动可跳过离线授权并在控制台查看启动错误，打包 EXE 需显式 `DIESHIFT_ALLOW_FROZEN_DEBUG=1` 才允许调试授权；增加 OpenSSL 3 兼容与 KLayout 可选预检。图形右键不再设置特定线宽线距，统一使用 V87 的逐网络「修改设计规则」。见 [V88 使用说明](docs/V88_使用说明.md)。


V87 支持逐网络设置线宽、线距和包围量、通过 KLayout 打开普通 DXF，并支持在软件启动后补配 KLayout 安装位置。拖动吸附距离同时用于捕获和释放。[V87 使用说明](docs/V87_使用说明.md)

V86 合并三条协作分支，并为 Windows 源码启动增加可选的控制台诊断。设置 `DSA_DEBUG=1` 后，从终端运行 `DieShiftAnalyze_RUN.bat` 可看到解释器、启动异常和退出码。设置桌面版 KLayout 路径仍使用 `DIE_SHIFT_KLAYOUT`。见 [V86 使用说明](docs/V86_使用说明.md)。

V85 打包后的程序只在 `Jobs/` 生成 `SH22` 一个示例（不再自动生成 GD55/GD55_1119 等）；手动拖动或框选动区边界可贴近到与实际过孔相切（自动动区仍从孔盘外缘开始），并随包新增 `XJ88_GDM32311` 验证工程（`(5,-800)`、`(408,-398)` 整块静止已逐姿态核对）；型变失败时仅动区画红色虚线，随动/固定铜仍按真实姿态偏移，不再整块冻结。见 [V85 使用说明](docs/V85_使用说明.md)。


V84 修复 `xd46-sc9211cfcplr` `(6069,3153)` 双侧多过孔聚类连接断开问题与 `xd46-sc58512acplr` `(5315,2258)` 已忽略多分支框选在未框支路额外生成动区的问题，并将这两个案例随 `Jobs/` 纳入 Release；重构良率保持独立后台计算、即时中断并在未算完前保留「计算中…」提示；单图形失效概率统一按正态分布无条件计算（与所选极端/重点组合条数无关）；单芯片极端组合完整包含 `2^3 = 8` 种角点；优化重构间距空间索引与缓存，并修复 `GD55_1119` `(-999,-822)` 手动框选后新生成动区间无法单独点选的问题。见 [V84 使用说明](docs/V84_使用说明.md)。

V83 修复连接固定过孔的固定 RDL 在极限工况下误判随动的问题，新增靠近固定/运动过孔端点的子区域独立点选、同位点击循环切换整块图形及右键强制随动/静止控制；未打包源码运行时跳过授权校验，双击 EXE 无需同级 `.bat` 脚本；`LicenseManager` 新增按月授权时长（默认 `0` 永久）；动区间右键菜单新增按芯片顺序的「跟随DIE1/2…移动」（ABC 归入 `_A`）与「特殊随动跟随」子菜单并支持超长菜单自动缩放和滚轮滚动；同时修复多分支图形在分支+主干创建动区后无法在其余分支继续创建和框选的问题。见 [V83 使用说明](docs/V83_使用说明.md)。

V82 在「系统偏差与相关性」新增 X/Y 偏移与角度正态分布标准差参数（支持全局与逐 DIE，默认 `3.0 / 3.0 μm`、`0.02°`，均值默认 `0`）并贯通全部概率算法；将 `LicenseManager` 默认工作/密钥/签发目录统一为 `.exe` 同目录；优化图纸加载速度并新增保存工程进度条；将「两侧运动的动区生成数量」更名为「两侧运动动区数量」；修复双侧多动区中间区段刷新选中以及双侧聚类过孔与拐角/分叉窄缝的重构边界问题。见 [V82 使用说明](docs/V82_使用说明.md)。

V81 增加独立的 `LicenseManager_BUILD.bat`。Die Shift Analyze 和 RealDataAnalyse 从同目录自动读取共享的 `.lic`，沿用 V80 的 Windows Machine ID。见 [V81 使用说明](docs/V81_使用说明.md)。

V79 集成离线永久授权和独立管理员签发工具，支持直接导入 DXF 及配置双运动端自动动区数量。见 [V79 使用说明](docs/V79_使用说明.md)。

V78 在「设置 → 通用」加入「界面缩放级别」，10% 到 300%，每档 10%，默认 100%。见 [V78 使用说明](docs/V78_使用说明.md)。

V77 加深静止动区间的填充，叠加灰色菱形点阵，动静区 DXF 归入 `_B`。固定过孔随动提供「全局随动」和「全局静止」。见 [V77 使用说明](docs/V77_使用说明.md)。

V76 新增「静止不动」动区间随动策略，纯信息菜单行用灰色背景显示。见 [V76 使用说明](docs/V76_使用说明.md)。

V75 按两侧随动关系识别需要型变的串联动区，再均分型变量，支持绑定动区联动预览与拆分，修复 SH22 自动边界缺段和跨归属铜段点选。见 [V75 使用说明](docs/V75_使用说明.md)。

V74 修复 SH22 手动框选后动静区 DXF 的两侧归属，改善短动区间的右键切换与草稿预览，并在重构编辑遇到异常时恢复操作前状态。见 [V74 使用说明](docs/V74_使用说明.md)。

V73 按实际通过选框的路径分别建立分支动区，核验同网新接触，恢复短动区间点选，并从动静区 DXF 排除无效动区的分类。见 [V73 使用说明](docs/V73_使用说明.md)。

V72 修复关闭自动计算时的动区草稿和姿态切换时的图形选中。动区间按随动策略着色，动静区 DXF 按两侧可达偏移或静止状态归类。SH22 三处铜区用于复现跨 DIE 重复、分叉被旧动区吞并和框选无反应。见 [V72 使用说明](docs/V72_使用说明.md)。

V71 改用叠加与重叠扩展的框选动区逻辑（单图形支持任意数量动区），新增「动区间随动逻辑」（跟随幅度大的一侧/跟随幅度小的一侧/两侧平均，支持单独选中动区间图形右键切换）并将「整块随动联动固定过孔」更名为「固定过孔随动逻辑」置于左侧，动静区输入自动同步 DXF 层叠状态而不报错，层叠表格改用右键单击打开颜色样式弹窗，并进一步优化大规模图纸导入与重构预演性能。详见 [V71 使用说明](docs/V71_使用说明.md)。

V70 支持 RealDataAnalyse 顶层直接输出封装几何。项目路径可手动输入并显示验证状态。详见 [V70 使用说明](docs/V70_使用说明.md)。

V69 修正层叠表格的补偿编辑和用途单击选取。运动及固定 RDL 在更改用途时默认补偿 +1.500 μm，并新增「一并导出」用途。详见 [V69 使用说明](docs/V69_使用说明.md)。

V68 将 RealDataAnalyse 分为「信息读取」和「任务运行」，增加按封装跳过普通 DRC 的阈值，常驻显示 FAIL 封装数，并在恢复时重新绑定原任务的 IPC 入口。详见 [V68 使用说明](docs/V68_使用说明.md)。

V67 支持在 DRC 表格按姿态忽略问题，新增 GDS/OAS、DXF、动静区和实测输出的逐层轮廓补偿。重构边界可按缩放或指定距离轻吸附到铜轮廓节点。RealDataAnalyse 进度条常驻显示开始时间和总耗时。详见 [V67 使用说明](docs/V67_使用说明.md)。

V66 完善动静区 DXF 块内 ABC 图层与「动静区自动JOIN」选项，默认展开工艺栏目并将避让空间间隔默认设为 100 μm，优化关闭自动计算时的延迟删除/撤销删除标记与按序应用，确保 GDS/DXF/动静区导出与工程保存重开完整反映版图编辑与删除（不改源 GDS），并大幅优化实测输出并发/零位 DIE 跳过、大型图纸导入与多动区单金属编辑流畅度，同时修复一阶拐角重构弹窗与良率 `KeyError`。详见 [V66 使用说明](docs/V66_使用说明.md)。

V65 为 RealDataAnalyse 增加「忽略阈值」开关，统一批量任务进度计数，并在实时命令页隐藏时暂停界面刷新。详见 [V65 使用说明](docs/V65_使用说明.md)。

V64 增加 APD 23.1 避让空间规则输出、图形删除和全局撤销。运动孔盘圆点改为默认关闭，可在重构预演设置中启用。详见 [V64 使用说明](docs/V64_使用说明.md)。

V63 增加实测原图直出、测量表自动发现、逐封装跳过日志和可选的「忽略测量失败」。Die Shift Analyze 将三项几何规则移到「工艺 → 其他」，停用实测模式的主窗口进度计算，复用重构的名义动区及边界，并恢复动静区 DXF 的 V61 分段轮廓。两个软件共用根目录打包入口。详见 [V63 使用说明](docs/V63_使用说明.md)。

V61 更新动静区 DXF 的图层、闭合边框、CAD 块和重复轮廓处理，并修复 SH22 跨 DIE 固定布线造成的运动过孔归属错误。详见 [V61 使用说明](docs/V61_使用说明.md)。

V60 修复生产测量对旧芯片目录顺序的依赖。芯片放置由机台理论坐标和图纸决定，支持任意目录名。少数坏行、重复或缺测封装可隔离并记录警告。详见 [V60 使用说明](docs/V60_使用说明.md)。

V59 为双运动过孔线路提供两个独立动区，并支持删除任一侧后按端孔相对位移重构。重构优先保留孔盘。联合发布的 RealDataAnalyse 支持按芯片目录导入多份 CSV/XLSX；SH22 随包附带 400 个合成封装。OAS 分层标注普通 DRC 和严重连接问题。详见 [V58 使用说明](docs/V59_使用说明.md)。

V56 随包新增 `Jobs/GD55_1119` 测试案例，修复双 DIE 跨中点拖动、拐角截断、框选动区删除与重框选问题，新增框选动区落点标记、关闭自动计算时的图形暂存标记、视野外弹窗自动隐藏与重构预演性能优化。详见 [V56 使用说明](docs/V56_使用说明.md)。

V55 加快 GDS/OAS 导入与金属连通识别，修复分叉、平行排线及拐角的动区边界，并增加固定过孔联动设置。详见 [V55 使用说明](docs/V55_使用说明.md)。

V53 修复重构铜形预演接缝、后台计算期间的切口拖动与圆点反馈，并统一动区和极端情况表的严重度。详见 [V53 使用说明](docs/V53_使用说明.md)。

V52 默认采用高风险极端组合，支持实时分页、导入和导出最短边长、框选动区局部扩展以及 DIE 内固定 RDL 随动策略。详见 [V52 使用说明](docs/V52_使用说明.md)。

V51 新增画布方向键平移、单直线边界编辑、三种极端情况筛选与计算资源上限。见[V51 使用说明](docs/V51_使用说明.md)。

V50：芯片对重点组合、分叉边界修正、当前姿态GDS/OAS与旋转ERROR输出、手动重构计算、分类DRC与吸附标尺。详见[使用说明](docs/V50_使用说明.md)。按本轮要求只进行一轮集中检查；失败项仅检查受影响部分。

本轮同时更新主程序测量/尺寸容差/DRC分页、重构失败诊断与规则排序，以及实测完整问题目录、RealDataAnalyse的ERROR矩形输出和GD55扩展案例。实现与操作见[V49说明](docs/V49_使用说明.md)。

保留V46的圆点拖动稳定性、边界显示修复和按源复用重构路径；重点/全部组合统一控制实际评估与良率范围。工程采用独立Jobs目录，实测OAS增加阶段文件；与[RealDataAnalyse](RealDataAnalyse/README.md)及[GD55案例](docs/GD55_MEASURED_CASE.md)同包发布。实际验证与限制见[V49记录](docs/V49_VALIDATION.md)。

软件分析Die-first封装的DIE平移与旋转，提供三方案初筛、实体覆盖与极端足迹、通道宽度风险、重构动区编辑、规则/联合模型良率、工程结果保存、GDS/OAS导入、实测IPC及批量OAS输出。长度均为μm，GDS/OAS只读，工程节点可编辑。

- [实测IPC接口与注意事项](docs/MEASURED_OUTPUT_API.md) · [GD55-1105独立验证脚本](tools/verify_measured_gd55.py)
- [用户操作](docs/V86_使用说明.md)
- [AI交接：主要功能、代码地图、算法和后续重点](docs/AI_HANDOFF.md)
- [现行设计合同](docs/DESIGN_REQUIREMENTS.md)
- [已知边界](docs/KNOWN_ISSUES.md)
- [每轮记录](docs/Agents.md)

开发者先读[AGENTS.md](AGENTS.md)与[Agent.md](Agent.md)。唯一长期主线为main；短期任务经PR集成，不覆盖其他Agent工作，不重写历史tag。旧版重复说明从主线清理，可在相应tag中查阅。

Windows 解压后，用根目录的 `DieShiftAnalyze_RUN.bat` 和 `RealDataAnalyze_RUN.bat` 启动。两个脚本优先使用同目录或 `dist` 内的 EXE。`BUILD.bat` 使用已有 Python 和 PyInstaller 构建两个单文件 EXE，并把启动脚本一并复制到 `dist`。Linux 使用 `python3 main.py`。依赖不锁定版本，运行不联网补装。缺少Python KLayout模块可调用已安装桌面KLayout，不捆绑整套软件。GPU失败回退CPU。

正式Release为两个软件的联合源码ZIP与SHA-256，不单独发布RealDataAnalyse。随包提供 GD55、SH22、XD46 和 XJ88 验证工程。新建工程时自动创建主程序的 `Cache/` 和实测客户端的 `RealDataAnalyse/` 目录树。用户把实测输入放入 `RealDataAnalyse/Excel/` 和 `RealDataAnalyse/Template/`，实测结果保存在 `RealDataAnalyse/Output/`。工程JSON引用的.dsresults侧车需随用户项目保留。旧平铺工程可打开并在保存时迁移。

PR 自动检查文档入口和文件卫生。按改动范围做专项验证，需要完整源码调查时可运行 `tools/package_release.py verify-source`。Windows 托管验证与工厂设备验收分别记录。详见 [Agent.md](Agent.md)。
