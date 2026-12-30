# 当前设计合同

## V184 多实例并行 OAS 线程池配额、全口径过期 endpoint 清理与预热前 CLI 配额转发合同

1. **OAS 线程池配额钳制合同**：`die_shift_studio/resources.py:effective_resource_quota()` 返回兼容二元组解包的 `ResourceQuota`（含 `.max_threads`/`.max_memory_mb`）；`die_shift_studio/oas_stream.py`（`Store.compressed_layout`）与 `die_shift_studio/oas_fixed_copper.py`（`FixedCopper.shared`）创建线程池时严禁绕过 `effective_resource_quota().max_threads`，须严格受 `PLP_WF_WORKERS` / `configure_limits` 钳制（配额为 1 时零线程池纯串行）。
2. **过期 endpoint 全口径清理合同**：`RealDataAnalyse/instances.py:cleanup_stale_project_endpoints()` 须覆盖全部自动生成的死 PID 入口文件（`endpoint-project-*.json`、`endpoint-plan-*.json` 与 `endpoint-<pid>(-*)?.json`），与 `connect()` 256 文件上限检查口径一致，同时在删除前双检 `.startup` 租约锁与 `local_ipc.Server` 的 `.lock` 锁，严禁误删默认 `endpoint.json`、活进程入口或未超时的 mid-write 文件。
3. **独立 CLI 配额在 `session.prepare` 前转发合同**：未设置外层 `PLP_WF_*` 环境变量而仅通过 CLI `--workers`/`--memory-mb` 启动时，`RealDataAnalyse/transport.py:_clean_child_env()` 须按 `effective_resource_quota()` 向后端子进程注入 `PLP_WF_WORKERS`/`PLP_WF_MEMORY_LIMIT_GB`（不放松已有更严外层环境），`RealDataAnalyse/instances.py:prepare()` 须在 `project.open` 与 `session.prepare` 之前先行发送 `output.configure`，且 `die_shift_studio/measured_ui.py` 须在收到 `output.configure` 时立即更新 `configure_limits()`（不被历史陈旧 `output_directory` 阻断，关闭实测输出时恢复基准限制）。

## V183 DieShiftAnalyze & RealDataAnalyse 多实例并行防冲突与资源配额上限合同

1. **RealDataAnalyse 全局串行锁可绕过且保留局部安全锁合同**：支持环境变量 `RDA_DISABLE_GLOBAL_QUEUE=1`、CLI `--no-global-queue`、启动 JSON `no_global_queue` 及自定义锁目录 `RDA_QUEUE_LOCK_DIR`。绕过机器级 `global-compute.lock` / `global-finalize.lock`（及关联全局锁探测）时，严禁绕过单任务 SQLite `Lease` 锁或按 IPC 入口隔离的 `<endpoint>.batch-run` 后端锁（`Runner` 与 `LayerRunner` 均须持有）。
2. **PyInstaller Onefile 子进程免重复解压与 BLAS 单线程合同**：双软件入口调用 `multiprocessing.freeze_support()` 之后及全部内部 `ProcessPoolExecutor('spawn')`/`ctx.Process` 启动前须移除环境变量 `PYINSTALLER_RESET_ENVIRONMENT`（仅在 `clean_pyinstaller_env()` 启动外部独立后端或 KLayout 时向子进程环境副本按需重新注入）；所有内部 `spawn` 工作进程必须在反序列化或导入 `numpy`/`scipy`/`gdstk` 之前将未由外层显式覆盖的 `OMP_NUM_THREADS`、`OPENBLAS_NUM_THREADS`、`MKL_NUM_THREADS`、`NUMEXPR_NUM_THREADS` 固定为 `1`。
3. **全链路工作台资源配额遵守合同**：`die_shift_studio/resources.py`、`die_shift_studio/startup_config.py`（同时涵盖 `app == 'die_shift'` 与 `app == 'real_data'`）、`die_shift_studio/gui.py`、`die_shift_studio/headless.py`、`die_shift_studio/measured_core.py`、`die_shift_studio/measured_ui.py`、`RealDataAnalyse/sealed_oas.py`（`compose_streamed`/`compose_cblock`）、`RealDataAnalyse/rigid_backend.py`、`RealDataAnalyse/runner.py` 与 `RealDataAnalyse/layer_runner.py` 均须统一受 `PLP_WF_WORKERS`/`PLP_WF_MEMORY_LIMIT_GB` 与启动 JSON `workers`/`memory_mb` 约束，且 GUI 后续修改设置或重开工程不得突破启动配额上限。
4. **全局状态隔离、死 PID 入口清理与 PID 隔离默认日志合同**：当 `DIE_SHIFT_WORKBENCH=1` 时，`RealDataAnalyse/gui.py` 严禁向全局 `QSettings` 读写 `backend/selected`、`endpoint`、`backend/.../dir` 或表格高度；`RealDataAnalyse/instances.py` 须在检查 256 文件上限前经 `.startup` 租约双检安全清理已退出死 PID 的 `endpoint-project-*.json`（支持 UTF-8 BOM，Windows 禁止误用 `os.kill(pid, 0)`）；`die_shift_studio/headless.py` 与 `RealDataAnalyse/headless.py` 的默认无窗口日志路径须附带 `_<pid>.log` 后缀，且显式传入 `--log` 时严禁向固定 `%TEMP%/DieShiftAnalyze_headless.log` 写入。

## V182 DieShiftAnalyze 层叠用途全项多层合并与复杂多对多拓扑手动框选动区保真合同

1. **层叠表格全部用途多层合并合同**：层叠表内任一用途（`封装边框`、`芯片边框`、`运动RDL`、`运动过孔`、`固定RDL`、`固定过孔`、`禁布区`、`网络信息`、`一并导出`）均须支持同时为多个图层指定并在全流程合并叠加生效：多个 `封装边框` 经 `union_all` 合并（支持 `Polygon`/`MultiPolygon`）；多个 `芯片边框` 经 `dedup_chip_borders()`（`STRtree`/流式 `limit`，`O(N log N)` 防密层阻塞）合并去重并拒收真实面积重叠；`Connections` 按 `(layer_num, role)` 分面、仅在 RDL 夹层区间内合并同类过孔层，禁止跨中间 `运动RDL` 桥接，连续 `运动RDL` 之间不得因交叉走线短路或串芯片归属，Fan-In `固定过孔` 不得抢占 `芯片边框` 内的运动芯片端根；`WidthAnalyzer` 须合并同平面接触叠加的同类过孔为单墙；GUI 切换 `芯片边框` 导致芯片数变化时须自动清理陈旧预演状态与标签防越界崩溃。
2. **复杂多对多拓扑手动框选动区保真与最小微调合同**：在过孔多对多、带孔多臂及分支铜皮上，草稿预演与正式重构计算须严格保持同一条最优路径与同一组用户选框边界，严禁正式计算将单个选框喷洒到多条冗余路径、随意将用户精确选框外扩/重拟合或令自动动区覆盖/顶走用户选框；跨路由自动动区抑制仅允许作用于被用户有效手动选框实际切断路径的同芯片兄弟路由，严禁误删未切断的邻近分支；二次 `floating_span` 路径严禁在死端桩或单缝擦边碎片上生成虚假动区或破坏双 DIE `mirrored` 识别；`auto_ignored`/`auto_following` 图形被框选时，草稿与正式计算须统一构建真实路由并经 `auto_ignored_boxed` 隔离自动动区（不永久污染 `reconstruction_ignored`，清除选框后无损恢复原自动忽略/随动状态）；`loop_cut` 不得静默吞并选框内部小孔洞；`zone_limits.resolve()` 须优先保护用户精确手动选框，仅在存在真实几何冲突时才允许保持用户刀角执行最小单侧局部微调。

## V181 RealDataAnalyse 无 TransInfo 多 Partition 仅统计良率与失效分布合同

1. **无 TransInfo 多 Partition 自动发现与导入合同**：当输入目录缺少 `TransInfo.txt` 且包含 2 个及以上含有效测量表的 `Partition*` 目录（至少 1 个正分区 `Partition1+`）时，`RealDataAnalyse/quadrants.py` 与 `projects.py` 须自动识别为 `format='partitions_only'`、`no_layout_output=True`（跳过 `Partition0` 参照与 `*Tolerance*.csv`，支持 `.csv`/`.xlsx` 含浮点 `1.0`/`0.0` 成功标志、机台 TXT Map `@@@` 掩膜及跨象限有效位推断、安全拦截越界符号链接与重复分区目录，同时 100% 保持单 `Partition0` 归档外层目录与标准四象限模式不变）。
2. **启动计算前警告弹窗合同**：GUI 须在「信息读取」展示无 TransInfo 仅统计模式提示条，并在点击运行启动计算前弹出模态警告对话框（含「继续计算」与默认「取消」按钮）；用户选择「取消」时不得启动计算后端或修改任务状态；选择「继续计算」时须强制以 `no_layout_output=True` 执行；无窗口 CLI（`--headless`）与工作台无人值守模式不得弹出阻塞模态框，改以 `[WARNING]` 日志及 `status.json`/`result.json` 字段声明。
3. **全后端不输出正式图纸、完整输出统计报告与分布合同**：`Runner`（方案一/三）、`LayerRunner`（方案二）与 `RigidRunner` 在 `no_layout_output=True` 下须逐象限、逐封装完成计算，**严禁在 `Output/` 生成或覆盖任何 `.oas`/`.gds` 文件**，不得启动 `CBlockJoin`/图纸优化/模板合并/`G_COMMON`/`G_MARK` 并须在结束/失败/取消后清理全部临时缓存；必须正常输出良率报表 Excel（未计算象限留空）、已算象限 TXT Map、高清最终状态 Map 截图、实时 Map（忽略全局理论坐标 Excel 防错位）及方案二补偿表，且在主报表导出失败或中止时不得误标任务 `completed`。

## V180 RealDataAnalyse 大板输出图纸深度压缩与 Cell 复用合同

1. **Minimax 平衡圆弧与平滑曲线边界优化合同**：`RealDataAnalyse/boundary_optimizer.py` 的 `_optimize_arc()` 须采用双侧平衡半径 $R'=\min(\frac{2R}{1+\cos(\Delta\theta/2)}, R+\varepsilon_{\text{eff}})$ 与 $\cos(\Delta\theta/2)=\frac{R-\varepsilon_{\text{eff}}}{R+\varepsilon_{\text{eff}}}$ 重采样（固定起止端点、采用 $\sqrt{3}/2$ 端弦权重、同步更新整圆早退下界），经双向偏差（`<= tol_dbu`）、绕向与非退化检查并与原内接算法择优比较，确保任意容差下顶点数不劣于原内接算法且在 `0.10–0.50 μm` 显著更优；`_optimize_general()` 须向下探测更少段数并支持有界弦中点法向半偏移，同样严格受限于 `<= tol_dbu` 与同层防碰触校验。
2. **「忽略重构 (`bypass_limits`)」共享 `G_ORIGINAL` 与原图优化合同**：方案三与方案一命中 `bypass_limits` 且无 `rigid_base` 覆盖的封装，须跳过冗余后端重构与多边形展开，在最终 OAS 中复用单一共享 `G_ORIGINAL` Cell（`create_cells=False` 直接 `TopCell` `SREF` 绝不展平；`create_cells=True` 写 `Package_* -> SREF(G_ORIGINAL)`；100% 命中时须完整合并单模板/`G_MARK` 且无需后端算铜），同时在启用 `optimize_drawing` 时对 `G_ORIGINAL` 执行共线点清理与同容差边界优化（带同层防碰触保护），SQLite 台账、良率报表、TXT Map 与日志完整保留命中计数与占比。
3. **可选「姿态量化分桶（Cell 复用）」合同**：默认关闭（`controls.pose_bin_enabled=False`），仅在三项步长 `[dx_um, dy_um, dtheta_deg]` 均严格大于 0 时启用，自动跳过 `rigid_base` 与 `bypass` 封装并将 `skip_drc` 纳入桶键；同桶封装仅向后端提交量化代表姿态计算 1 次，其输出封装为共享 Cell `G_BIN_<hash>`（归入 `G_` 共享前缀，无论 `create_cells` 开/关均不展平），按精确 `ref_delta` 摆放至每个存活成员理论原点；SQLite `payload` 严格保留真实实测偏移/旋转，`result` 与日志/完成报告记录 `bin_key` 与压缩比，ERROR/FAIL/Spec-1/`omit_error_packages`/断点续算冻结与批次重试计数均须精确一致。
4. **工作台配置全通道透传与方案二+方案三级联共享 Cell 保护合同**：`die_shift_studio/startup_config.py`、`RealDataAnalyse/gui.py` 与 `RealDataAnalyse/headless.py` 须全通道透传 `result_options`、`bypass_*`、`skip_drc_*`、`pose_bin_*`（严守范围校验、新工程优先生效且不被旧默认值静默覆盖、未完成任务续算严格保留冻结设置、按工程作用域严格隔离防泄漏）；方案二+方案三级联中无论两阶段 `create_cells` 开关组合为何，方案二达标封装的共享物理层 Cell（`RDA_LAYER_*`）均须严格以 `SREF` 保留而不展平。

## V179 RealDataAnalyse「实时Map显示」防顶出屏幕与无 Mark 安全跳过合同

1. **「实时Map显示」窗口工作区钳制与常驻最小化/关闭入口**：`LiveMapWindow` 须作为独立顶层窗口（`parent=None, owner=self`，主窗关闭时同步关闭并销毁）运行，具备完整系统标题栏标志，并在首次打开（优先定位至 `owner.screen()`）、`showEvent`、`WindowActivate`/`ApplicationActivate`、`WindowStateChange`、`moveEvent`/`resizeEvent`、`QScreen` 分辨率/屏幕变更事件及再次点击「实时Map显示」时自动将窗口钳制在所在显示器 `availableGeometry()` 内，确保顶部标题栏与右上角最小化/关闭按钮永不被顶出屏幕或挤入异形多屏死区，同时兼容 Windows 10/11 最大化/Aero Snap 不可见边框、上下堆叠屏正常拖拽与最小化保持，且删除 `QScreen` 包装对象不得阻断关闭清理；窗口顶部工具栏右侧须常驻「最小化」「关闭」按钮（禁 `autoDefault`）并支持 `Ctrl+W` 与空选中 `Esc` 关闭。
2. **无 Mark 文件或 Mark 异常永不阻断其他功能与计算**：Mark 解析（`safe_analyze_panel_marks`）、工程载入/重载、GUI 刷新、无窗口配置解析及三大后端/本地 `RigidRunner` 的最终 OAS 后处理对 Mark 均须严格遵循「有则按表输出 `G_MARK`，无或异常则安全跳过、记录清晰日志并继续完整计算与出图」原则；即使工作台图层定义存在 `G_MARK` 行且项目内无任何 Mark 文件，亦不得拒绝项目打开、任务创建或整版计算；`inject_g_mark_into_oas` 遇异常须回滚新建 Cell 防止孤儿 Cell 残留，`Runner` 在 `rewrote_oas=False` 路径亦须上报 `mark_info` 告警，`--action import` 须持久化显式空 `marks: []`。

## V178 RealDataAnalyse Mark 形状下拉/圆弧精度、独立 `G_MARK` OAS 输出与工作台 `G_MARK` 图层名联动合同

1. **Mark 表格形状 3 选 1 下拉菜单与多边形 bbox 尺寸**：GUI「信息读取 → Mark信息」表格的「形状」列须采用防误滚轮下拉菜单，仅允许选择 `圆形`、`矩形`、`多边形` 三种（缺省未定形态时显示空白不填入非法文本，行删改时须按控件对象身份动态寻行严禁闭包行号错位）。`多边形` 的 `DX`/`DY` 须严格表示大板坐标系下的外接包围盒（bbox）宽和高；解析多顶点 `MoveMark` 时须保留有效非退化局部顶点并在用户编辑 `DX`/`DY` 后按 bbox 等比缩放，手动新增无顶点多边形须输出精确贴合 `DX × DY` bbox 的正八边形。「重新解析Mark」按钮右侧须移除文字状态标签，并在其右侧放置默认值为 `128`（范围 `8～4096`，同 KLayout 圆弧边数）的「Mark圆弧精度」数值输入框（完整持久化并同步提供无窗口 CLI `--mark-arc-points`）。
2. **输出 OAS 独立 `G_MARK` 分级 Cell、共享子 Cell 与 `[0]DieShiftWorkbench` `G_MARK` 独立新层**：全部计算后端（`Runner`、`LayerRunner`、`RigidRunner`）与无窗口 CLI 在输出最终 OAS 时，须于图纸优化、封装展平及模板合并之后在 `TopCell` 下输出独立顶层 Cell `G_MARK`（即使未勾选「结果自动建Cell」亦不得展平，且圆形边数须严格等于「Mark圆弧精度」不被简化），下一级为按相同形状与尺寸合并复用的共享子 Cell；Mark 图形须位于单独的新层，实际输出的 OASIS 图层名须优先采用 `[0]DieShiftWorkbench` 图层定义中功能列名称为 `G_MARK` 的行所定义的层名（未配置时默认 `G_MARK`），层号若与现有图形/保留诊断层/异名层冲突须自动分配全新未占用层号，补充模式须通过全图 BFS 清理旧 `G_MARK`/`G_TPL*_G_MARK` 并复用旧 Mark 层号避免层号递增漂移。

## V177 RealDataAnalyse Mark 信息自动解析/可编辑 6 列表格与实时 Map 快捷键/微米坐标/高清终态截图合同

1. **「信息读取 → Mark信息」自动解析、侧车隔离与 6 列手动编辑（本轮仅展示与编辑）**：`RealDataAnalyse/mark_info.py`（须保持 100% 零 Qt）须自动发现并解析输入目录中的 `Partition0..4_MoveMarkPos.csv`、`*_MarkPos.csv`、`TransInfo.txt`、`OrigTransInfo.txt` 与 `TransRecord.csv`，将真实 Mark 位置统一换算至大板坐标系（μm）并提取形状与宽高 `DX`/`DY`（缺失字段严格留空，50 μm 物理去重，缺少坐标换算文件时不得填入裸机台坐标，UTF-16/NUL/畸形 CSV 不得崩溃，`_find_csv_col()` 严禁误匹配 `DX`/`DY`/`Layer`/`Index`）；Mark/坐标/统计侧车 CSV 须严格隔离于量测表及二层 DIE 目录之外（含清理预 V177 历史工程中的已保存侧车）。GUI「Mark信息」表格须为 6 列（`Mark名称`、`形状`、`X (μm)`、`Y (μm)`、`DX (μm)`、`DY (μm)`），支持手动添加/删除/双击编辑调整、非法数值与负尺寸自动回滚、随工程持久化及一键「重新解析Mark」（空白加行在未录入内容前不覆盖自动解析状态）；本轮严禁对 Mark 执行任何 OAS/GDS 绘制或修改下游重构计算行为。
2. **「实时Map显示」交互与默认勾选「结束保存Map」高清截图**：`RealDataAnalyse/live_map.py` 须支持按 `F`（忽略 `Ctrl`/`Alt`/`Meta`，含画布按键与窗口级 `QShortcut`）适应整版，左下角指针位置须以微米（`μm`）保留 3 位小数显示且不出现 `-0.000`。GUI「任务运行」页须在「线宽/线距卡控策略」复选框右侧提供默认勾选的「结束保存Map」复选框（完整持久化并同步暴露无窗口 CLI `--save-final-map`/`--no-save-final-map`）；勾选时三大后端与本地 `RigidRunner` 须在整版 OAS 输出后通过零 Qt 模块 `RealDataAnalyse/map_snapshot.py` 同目录原子保存 2.5K～4K 高清 `<输出名>_Map.png`（严格 1:1 长宽比、升序严重度 Z 序、CJK 字体先于拉丁回退、长窄板自动缩放防文字截断），未勾选时须归档历史残留 `*_Map.png`，且切开关不得破坏已有任务的冻结配置续算、后置截图阶段的取消或异常不得阻断已保存 OAS 与任务账本提交。

## V176 RealDataAnalyse 图层定义全通道接入与非重构过孔/线路层保真合同

1. **全通道发现、严格作用域隔离与持久化**：`RealDataAnalyse` 须按 `显式传入（CLI --layer-definition/--layer-def 或 startup.json/config 的 layer_definition/layer_definition_file/layerdef_file/layer_def）> 工作台环境变量（PLP_WF_LAYER_DEF_FILE/PLP_WF_LAYER_DEFINITION_FILE/PLP_WF_LAYER_DEFINITION 或受 PLP_WF_JOB_DIR fail-closed 隔离的 PLP_WF_INPUT_DIR/layer_def/*.layerdef.json）> RealDataAnalyse.project.json 的 layer_definition_file > 项目 6 处目录 *.layerdef.json > 工程 JSON 内嵌 > SQLite 任务账本` 的优先级解析 `plp_layer_definition.v1`（同步支持 `spatial_stack.spatial_layers` 及 `/`/`:`/`,`/裸层号格式，保持 `layer_def_common.py` 零 Qt、零 `scipy`）。工作台或启动配置传入的图层定义须原子同步至 `RealDataAnalyse/LayerDef/workbench.layerdef.json`（处理粗粒度 `mtime` 冲突并同步清单）与 SQLite 账本以保障重启/续算不丢层；GUI「信息读取」页须可视化展示并允许手动切换、清空与刷新重载。
2. **默认展平、多模板、多顶层与裁切源图几何不丢层**：检测测量封装是否已含必需过孔/线路层时，须从 `out_top` 执行 BFS 并在模板/`G_ORIGINAL` 边界停止，严禁任意命名的模板子 Cell 毒化缺失判定；默认展平（`create_cells=False`）+ 压缩 + 图纸优化管线须采用全局均值平移 + `O(N)` 空间哈希一对一双射匹配与真实非矩形封装边框质心对齐 `G_COMMON`（并完整覆盖混合展平 + `G_NOMINAL` 旁路封装）；多顶层源图须自动选取非空有效顶层，主源图因上游裁切缺少非重构过孔/线路层时须自动回退至 `layer_definition['source_drawing']` 补齐 `G_COMMON` 与 `G_ORIGINAL`（保留层名元数据与边框原点对齐）。

## V175 DieShiftAnalyze 与工作台「错误自动关闭」零误杀合同

1. **禁止健康启动创建或修改工作台监控的崩溃日志**：`die_shift_studio/frozen_support.py:prepare_runtime()` 在 Windows 启动挂载 `faulthandler` 时严禁直接创建、截断或写入 `logs/native-fault.log`（该路径属于 `DieShiftWorkbench` 的 `startup_error_logs` 监控目标，新建哪怕 0 字节都会在开启「错误自动关闭」时导致工作台自动杀掉健康窗口）；运行期须写入按 PID 隔离的隐藏文件 `logs/.native-fault-active-<pid>.tmp`，正常退出经 `atexit` 清理空文件，仅在真实发生原生崩溃（文件非空）时归档至 `logs/native-fault.log`；历史死进程遗留的非空崩溃文件在工作台环境下（`DIE_SHIFT_WORKBENCH` / `PLP_WF_AUTO_CLOSE_ON_ERROR`）须转存至 `logs/native-fault-prev-<pid>.log` 严防误杀新窗口。
2. **启动期清理陈旧 `status.json`、`fatal_error` 门控与旧同目录启动配置隔离**：启动最早阶段（`prepare_runtime()`）与 GUI 初始化须清理 `PLP_WF_STATUS_FILE` 中由历史其他 PID 遗留的终态 `status.json`（须同时独立检查 `state` 与 `status` 字段）；`DieShiftAnalyze` GUI 仅在 `cfg.fatal_error=True` 或工程/图纸本身真实致命载入失败时才原子写出 `state='failed'` 的 `status.json` 并按 `auto_close_on_error` 退出（含工作台 CLI `--project` 回退损坏工程时沿用 `PLP_WF_AUTO_CLOSE_ON_ERROR=1`）；当 `DIE_SHIFT_WORKBENCH=1` 且未传入 `PLP_WF_STARTUP_CONFIG` 时，双软件 GUI 与无窗口入口须忽略 EXE 同目录历史残留的 `*.startup.json`，避免陈旧配置误触发无窗口或自动关窗。

## V174 RealDataAnalyse 工作台「错误自动关闭」无错防误关合同

1. **交互式启动与无人值守错误边界分离**：当 `RealDataAnalyse` 以交互式 GUI 模式启动（`auto_compute_panel=false`）且工作台开启「错误自动关闭」（`auto_close_on_error=true`）时，仅在发生真实致命启动错误（`StartupConfig.fatal_error=True`，如启动 JSON 无法解析或指定工程目录不存在/无效，或 `open_folder` 工程本身载入失败 `project_loaded=False`）时才允许写出 `status.json` `state='failed'` 并自动关闭窗口；尚未放置测量 Excel/CSV、项目已载入仅可选后端联动失败、交互式预导入待人工调整或 `not auto_create` 跳过均须仅界面提示并保持窗口打开。
2. **禁止导入阶段误写整版完成态与自动清理历史残留 `status.json`**：`auto_create_task=true` 且 `auto_compute_panel=false` 导入完成后严禁向 `PLP_WF_STATUS_FILE` 写入终态 `success`/`completed`/`done`（防止工作台「运行完成自动关闭」误杀）；仅在 `do_run()` 整版计算真正完成时统一写出 `completed` 或 `completed_with_errors`（`progress=100`）；GUI 启动配置工作台钩子时须自动清理历史不同 PID 遗留的终态 `status.json`。

## V173 RealDataAnalyse 工作台 V30+ 协同协议加固、全后端外部输出目录贯通与 Linux ELF/GUI 完善

1. **标准进度标记与作用域临时文件清理**：`RealDataAnalyse` 无窗口日志须以 `[PROGRESS] N% | 描述` 输出进度行（同时匹配 `DieShiftWorkbench` V30 `runner.py` 与 `adapters.py`），启动阶段开启 UTF-8 行缓冲；收到 `SIGTERM`/`SIGINT` 或 `cancel_file` 取消退出（`exit_code=130`）时，仅清理当前任务私有目录及自身目标文件对应的 `.tmp`/`.part` 残留，严禁清理外部共享目录中并发兄弟任务的临时文件；若启动前已存在 `cancel_file`，须在写入初始任务状态后立即以退出码 `130` 中止。
2. **全三大后端外部 `PLP_WF_OUTPUT_DIR` 贯通与隔离**：`[方案一]DieShiftAnalyze`、`[方案二]DieShiftMethod`、`[方案三]DieWarpStudio` 均须支持工作台传入的 `PLP_WF_OUTPUT_DIR` 与 `PLP_WF_JOB_NAME`；外部输出时 `Runner.cache` 须留在项目 `measured_workspace/Cache`（严禁在共享输出目录生成 `Cache/`），`LayerRunner`/`RigidRunner` 仅在项目内回溯 `out_root`，`--save-project` 清单路径须保持在项目目录内。
3. **RealDataAnalyse GUI 协同钩子、Linux ELF/PE 精准排序与 Spec 完备性**：`RealDataAnalyse` GUI 模式须完整支持 `status_file`/`result_file`/`cancel_file`/`auto_close_on_error`（含畸形启动 JSON 保留环境字段）、`PLP_WF_INITIAL_TAB`、`PLP_WF_JOB_DIR`/`PLP_WF_INPUT_DIR` 兜底与 Linux CJK 字体回退；Linux 下后端自动发现须跳过真实 64 字节以上 Windows PE（确保同目录源码 `main.py` 可正常回退）且在同版本无后缀 ELF 与 `.exe` 后缀 ELF 共存时优先选择无后缀 ELF；`RealDataAnalyse.spec` 与 `LicenseManager/LicenseManager.spec` 须完整覆盖 Linux 与 Windows 双平台打包且保持既有测试契约。

## V172 完整 Linux 兼容适配、离线一键 Linux 打包脚本与 DieShiftWorkbench V30+ 无图形界面协同协议

1. **Linux 打包产物命名与离线脚本**：`Die_Shift_Analyze.spec` 与 `RealDataAnalyse/RealDataAnalyse.spec` 须同时支持 Windows 与 Linux 离线打包，Linux 输出与 Windows `.exe` 完全同前缀且带版本号的单文件 ELF（`Die_Shift_Analyze_Vxx`、`RealDataAnalyse_Vxx`），Linux 下须置 `icon=None`、`console=True` 并赋予可执行权限（Windows 须 100% 保留 `icon=str(icon)`、`console=False` 与 `.exe` 输出）。根目录 `BUILD_LINUX.sh` 须为纯 LF、具备可执行权限且严格离线（严禁执行 `pip install` 或联网下载），清理 `dist/` 旧版 Linux 产物时须通过非软链、文件名正则与 `\x7fELF` 魔数校验，绝不得误删同目录共存的 Windows `*.exe` 或任何非 ELF 文件。
2. **跨平台路径定位、子进程净化与 ELF 后端发现**：冻结运行（`getattr(sys, 'frozen', False)`）定位同目录配置与同级目录须严格使用 `Path(sys.executable).resolve().parent`（严禁依赖 `sys._MEIPASS` 或 `os.getcwd()`）。全部 Windows 专属 API（`startfile`、`winreg`、`msvcrt`、`ctypes.windll`、`CREATE_NO_WINDOW`、`STARTUPINFO`、`.bat`/`pythonw.exe`）须隔离在 `sys.platform == 'win32'` 分支下，并提供 Linux CJK/等宽字体回退。启动外部子进程（KLayout、IPC 计算后端等）时必须经 `clean_pyinstaller_env()` 还原 `LD_LIBRARY_PATH_ORIG`（无则仅剔除 `_MEIPASS` 路径项）并清除 `_MEIPASS2`/`_PYI_*`/`QT_PLUGIN_PATH` 以及继承自父工作台的会话变量（`PLP_WF_HEADLESS`/`PLP_WF_STARTUP_CONFIG`/`PLP_WF_STATUS_FILE`/`PLP_WF_RESULT_FILE`/`PLP_WF_CANCEL_FILE` 等）。Linux 下发现外部后端可执行文件须兼容无扩展名与 `.exe` 后缀 ELF，原生 ELF 须跨目录优先于 Windows PE 文件并自动补齐 `+x` 权限，严禁对 Windows PE 盲目 `chmod +x`。
3. **无图形界面（无 `DISPLAY`）与工作台 V30+ 协同协议**：当收到 `--headless`/`--no-window`、`PLP_WF_HEADLESS=1`、启动 JSON `"headless": true`/`"no_window": true`，或 Linux 未设置 `DISPLAY`/`WAYLAND_DISPLAY`/`QT_QPA_PLATFORM` 时，`DieShiftAnalyze` 与 `RealDataAnalyse` 均须走纯零 Qt 无窗口路径（不初始化 `QApplication`，零 `QMessageBox`/`QFileDialog`），CLI `--project` 须严格优先且不得泄漏无关隐式启动配置的图层覆写，显式环境配置 JSON 的 `headless=false` 不得被同目录配置覆写；`DieShiftAnalyze --measured-output`/`--smoke-test` 在无 `DISPLAY` Linux 环境下须在导入 PyQt 前自动置 `QT_QPA_PLATFORM=offscreen`。无窗口模式须开启 UTF-8 行缓冲并输出控制台安全纯文本标签（`[INFO]`、`[WARN]`、`[ERR]`、`[PROGRESS] N% | ...`、`[STATUS]`、`[OUTPUT]`），完整支持 `status_file`/`result_file`/`cancel_file`/`auto_start`/`auto_close_on_error`（全部早期错误返回分支亦须保留）与 `PLP_WF_*` 环境变量，`Runner.managed_output` 仅针对项目自身 `Output` 目录生效以防误归档外部工作台文件；GUI 与无窗口模式均须响应 POSIX `SIGTERM`/`SIGINT` 优雅停止计算、终止子进程并清理 `.tmp`/`.part` 临时文件后安全退出。

## V171 RealDataAnalyse 图层定义全量过孔/线路层自动入 `G_COMMON`、实时 Map 小缩放显示优化与有量测原位/无量测对齐恢复

1. **图层定义全量过孔/线路层必入 `G_COMMON` 与最终 OAS**：`RealDataAnalyse` 须按 `显式传入（CLI --layer-definition / startup.json layer_definition 或 layer_definition_file，严格防跨工程泄漏）> 项目目录自动发现 *.layerdef.json（RealDataAnalyse/LayerDef/ → RealDataAnalyse/ → 项目根）> 工程 JSON 内嵌 layer_definition` 的优先级解析 `plp_layer_definition.v1`（保持零 Qt、零 `scipy` 依赖）。批量输出最终 OAS 时，无论采用 `[方案一]DieShiftAnalyze`、`[方案二]DieShiftMethod`（含 `LayerRunner`/`RigidRunner`）还是 `[方案三]DieWarpStudio`，亦无论「结果自动建Cell」开/关、分段或补充模式，图层定义中所有功能为「过孔」或「线路」的层（即使 `reconstruct == "不参与"`）均须按图层定义的有符号补偿与层名元数据出现在结果 OAS 的共享 Cell `G_COMMON`（以及无量测/超规格 1 位的共享 `G_ORIGINAL`）中，不得重复叠加已导出层，亦不得对 `Template/` 既有封装重复写图，且不得以未重压缩的 `level=1` 中间 `Joined.oas` 替代目标压缩等级输出。
2. **「实时Map显示」全缩放范围颜色保真**：`RealDataAnalyse/live_map.py` 须在任意封装数量与任意缩放倍率（含亚像素极小缩放、`1～5 px` 小框缩览、`6～12 px` 过渡缩放及 `≥ 12 px` 高细节矢量视图）保持鲜明准确的状态配色（`PASS` 绿、`ERROR` 橙、`FAIL` 红、`RUNNING` 青蓝、`PENDING` 浅蓝、`UNMEASURED` 浅灰/空心框），严禁深蓝边框覆盖吞噬小框内部状态色，并在全部缩放级别采用严格升序严重度 Z 序（`UNMEASURED < PENDING < PASS < RUNNING < ERROR < FAIL`）、HiDPI `dpr` 清晰绘制、透明背景保网格与混合尺寸防性能悬崖分流。
3. **有量测封装坐标不可移动，仅对齐位移无量测封装（`ALIGN_VERSION = 4`）**：`RealDataAnalyse` 加载 `MapSplitStudio` `PKG_Coords.xlsx` 时默认严禁修改任何有量测封装的 `packages.payload['position_um']`（严格保持原始实测大板输出位置算法）；仅对无量测理论位（`G_ORIGINAL` 刚体不变形）按四象限实测 `board_sites` 或受保护纯 NumPy 形变/平移模型对齐位移至实测大板坐标系（纯整体平移板自动退化为单一全局平移零误差，对称缩水板将边界阶梯降至物理网格步距连续）。未启动计算的 V169 历史账本在首次运行时须自动无损恢复 `measured_position_um` 回到原实测位置，已存在 V169 封存分段的中途续算任务须保持原分段坐标系并明确告警。

## V170 DieShiftAnalyze 工作流联动自动切换左侧「工艺」菜单与默认偏移/旋转参数更新

`die_shift_studio/startup_config.py` 的 `_INITIAL_TAB_ALIASES` 须支持 DieShiftAnalyze 左侧 `controls` 标签页映射（至少覆盖 `"process"`/`"工艺"` → `"process"`、`"shift"`/`"偏移"` → `"shift"`、`"settings"`/`"设置"` → `"settings"`、`"output"`/`"输出"` → `"output"`）且不得与 `RealDataAnalyse` 既有标签页别名冲突，确保 `Die_Shift_Analyze.startup.json` 中 `"initial_tab": "process"`（含 `auto_open: false`、`PLP_WF_STARTUP_CONFIG` 与分节覆写）及环境变量 `PLP_WF_INITIAL_TAB=process`/`工艺` 均规范化为 `"process"`。`DieShiftAnalyze` 主窗口初始化及 `apply_startup_config()` 完成后，当且仅当处于非量测/非 IPC 后台模式（`measured=False`、`ipc_endpoint=None`、`remote_locked=False`）时，若启动配置 `initial_tab` 为 `"process"` 或（在启动配置未指定有效 DieShiftAnalyze 标签页时）环境变量 `PLP_WF_INITIAL_TAB` 为 `"process"`/`"工艺"`，须自动调用 `self.controls.setCurrentIndex(self.process_index)` 切换至左侧「工艺」页；未传该字段（独立启动）或传入非 DieShiftAnalyze 标签页时须保持默认停留在「偏移」页。`die_shift_studio/core.py` 中 `Parameters` 的默认芯片偏移幅度（`single_bound_x_um`、`single_bound_y_um`、`multi_bound_x_um`、`multi_bound_y_um`）须统一为 `15.0`，默认芯片旋转幅度（`bound_angle_deg`）须为 `1.0`，且已有保存工程的 `parameters` 必须按原值无损恢复、不受默认值变更影响。

## V169 RealDataAnalyse 默认严格按理论坐标 Excel（`PKG_Coords`）摆放全部封装

当 `RealDataAnalyse` 启用 `MapSplitStudio` 输出的芯片理论位置坐标 Excel（`PKG_Coords`）且不处于补充运行模式时，默认须采用严格理论坐标摆放模式（`strict_theory_coords`，`ALIGN_VERSION = 3`）：通过 Pass-1 + Pass-2 形变辅助匹配完成理论封装与实测封装的一对一关联后，全部匹配的有量测封装（`packages.payload['position_um']`）与全部无量测封装（`G_ORIGINAL`）均须严格摆放于 Excel 中对应的 `(package_x_um, package_y_um)`（零拼缝误差、零相邻重叠），同时将实测原始原点无损保存在 `measured_position_um` 中且严禁修改各封装内部芯片局部偏移 `dies`（`dx_um / dy_um / angle_deg`）或向后端 `batch.submit` 透传 `measured_position_um`。三大计算后端（`Runner`、`LayerRunner`、`RigidRunner`）、`excel.py`、无窗口 CLI 与「实时Map显示」（`live_map.py`）须保持严格一致；首次运行前显式清空（`theory_coords=''`）或更换理论坐标 Excel 时须以原始 `measured_position_um` 重新匹配并无损恢复未匹配/清空封装的原坐标。补充运行模式（`is_supplement=True`）严禁改写实测封装坐标以保持与既有 `Template/` 底图对齐；若恢复的是预 V169 且已有实测坐标封存分段的 `Runner` 中途任务，须自动回退至 `warped_fallback` 并明确告警，严禁在中途切换坐标系割裂前后分段；`prepare_run_theory_coords()` 在冻结配置校验通过前须严格保持只读。

## V168 RealDataAnalyse 有/无量测封装大板坐标系对齐与停止输出 `*_ERROR.xlsx`

`RealDataAnalyse` 在使用 `MapSplitStudio` 导出的芯片理论位置坐标 Excel（`PKG_Coords`）为无量测封装摆放共享原始封装 Cell（`G_ORIGINAL`）及在「实时Map显示」渲染整板边框时，必须将无量测理论坐标精确对齐至实测封装所在的物理大板坐标系，消除因 EMC 缩水或大板非线性翘曲造成的有/无量测交界错位或重叠：四象限测量数据须在 `board_sites` 持久化与实测封装同口径的 `placement_um` 并优先精确匹配（同时通过成对中位差兼容历史 10 列 `board_sites` 旧账本）；无 `board_sites` 或未命中位须基于已匹配 `(CAD 理论 → 实测)` 点对按条件数、单步 IRLS、同掩膜 RMS、物理尺度/四角雅可比及外推域守卫拟合分象限/整板 `quadratic`/`affine`/`shift` 形变模型（退化象限回退全局模型，理想无形变网格与纯随机零均值抖动保持 `raw` 原坐标不动）；预 V168 账本续算时须在不违反冻结配置前提下自动完成只读校验与延迟提交升级。自 V168 起，全部计算后端（`[方案一]DieShiftAnalyze`、`[方案二]DieShiftMethod`、`[方案三]DieWarpStudio`、`RigidRunner`）及无窗口 CLI 完成整版输出后均不再自动生成 `<输出名>_ERROR.xlsx`（也不发射 `[OUTPUT] ERROR_EXCEL=` 标记），发布时须自动归档并清理输出目录中历史遗留的 `*_ERROR.xlsx` 并清空账本中陈旧 `error_excel` 字段，同时继续完整输出良率报表 Excel、芯片失效检查 TXT Map 及方案二补偿报表 Excel；底层 `export_error_excel`/`parse_error_excel` 工具函数保留以向后兼容历史补充运行模式。

## V167 RealDataAnalyse 整体工程内容加权进度条与可选界面严格按需惰性运算

`RealDataAnalyse` 图形进度条与无窗口 CLI（`stdout`/`--log`/`status.json`）均须共用同一按实际全部工程内容加权的进度模型（`RealDataAnalyse/progress_model.py`），不得采用阶段等宽切分，亦严禁在多段大板首段封存时提前跳至阶段末段并卡死：8 阶段后端（`DieShiftAnalyze`/`DieWarpStudio`）全部封装的批量计算与分段封存须占整条进度条 `92%`（`1% → 93%`，按全板已完成与已封存封装数连续单调推进），6 阶段后端（`LayerCompensation`/`RigidRunner`）批量计算须占 `93%`（`1% → 94%`），准备与后处理/报告阶段按真实比重平滑补齐至 `100%`；无 `stage_index` 的队列等待提示严禁改变进度值，方案二全板重算须从 `0%` 起步不得沿用旧 `display_progress`，可续算后端续算须按真实已封存进度起步。所有可选可视化与辅助监控功能（如「实时Map显示」）须遵循严格按需惰性原则：用户未主动打开（含无窗口模式、关闭后或最小化状态）时不得启动定时轮询、不得占用常驻画布/数组/Excel 缓存内存，且计算后端须通过线程安全标志跳过派发期 `state='running'` SQLite 写入；用户运行中途主动打开时须立即在上升沿回填当前在途封装并实时刷新，按 `Esc` 或点击关闭须完整释放内存与句柄并支持再次打开；主窗口任务表在空闲态不得持有常驻 SQLite 句柄（防 Windows 删除/归档锁冲突），隐藏/最小化/非任务页时停止查询，运行期按 `PRAGMA data_version` 变更驱动并节流刷新。

## V166 DieShiftAnalyze 启动配置原生支持 DieShiftWorkbench「图层定义」卡片

`DieShiftAnalyze` 加载启动配置文件（`Die_Shift_Analyze.startup.json`、`startup_config.json` 或 `PLP_WF_STARTUP_CONFIG`）时，除原有 `project` 与 `auto_open` 外，须原生支持 `DieShiftWorkbench`「图层定义」卡片传入的可选顶层（及 `Die_Shift_Analyze` 分节覆写）字段：`roles`（`dict[str, str]`）、`layer_order`（`list[str]`，按表从上到下即实物由下到上）、`visibility`（`dict[str, bool]`）、`layer_exports`（`dict[str, bool]`）、`layer_compensation`（`dict[str, float]`，单位 `μm`，显式 `0.0` 须能覆盖已有非零值或新图 RDL 默认 `+1.5 μm`）及 `layer_definition`（`dict`，须拒绝 `NaN`/`Infinity` 非有限数值，原样随工程保存与重载，缺失时不注入该键）。打开新建图纸（`.gds`/`.gdsii`/`.oas`/`.oasis` 或空白启动后首次打开）或已有 `.dshift.json` 工程后，仅覆写已传入字段，省略字段须严格保留原工程设置或新建图纸默认值；若 `roles` 或 `layer_order` 实际发生变更，须同步清除陈旧 `partition_snapshot` 与 `saved_results` 缓存（避免跨角色错配与无效恢复），并在 `refresh_jobs()` 后正确武装自动保存；遇源 GDS 未对齐变更时严禁覆写原 `.dshift.json`；损坏图纸自动打开须静默在日志与状态栏告警而不弹阻塞框。`--measured-output`/`--ipc-endpoint` 实测联动模式须继续加载 CLI `--project` 并严格跳过启动图层覆写；启动配置中已指定 `project`（含 `auto_open: false` 或路径无效）时，其图层覆写严禁泄漏至其他无关工程；缺失全部 6 项字段时行为须与 V165 100% 一致，且 `RealDataAnalyse` 须零告警忽略上述字段并保持零额外打包依赖。

## V165 RealDataAnalyse 完全无窗口模式（Headless CLI）与 AI 对接文档

`RealDataAnalyse` 须提供严格零 Qt、零 GUI 窗口、零 Windows `MessageBoxW` 弹窗的完全无窗口命令行与 JSON 驱动运行模式：命中无窗口 CLI 参数、环境变量（`RDA_HEADLESS`/`REALDATA_HEADLESS`）、`REALDATA_CONFIG_PATH`、`PLP_WF_STARTUP_CONFIG` 或同目录 `RealDataAnalyse.startup.json` 的 `"headless": true`/`"no_gui": true`（含 `auto_open: false` 或缺 `project` 的早期返回）时，严禁导入 `PyQt5`/`PyQt6`/`RealDataAnalyse.gui` 或弹出任何界面提示框；同时须 100% 保持对原有 GUI 启动、Workbench V15～V17 启动配置及旧版 `--import-data`/`--run` 入口的向后兼容。无窗口模式须支持 `auto`/`import-and-run`/`import`/`run`/`inspect` 五类动作、三大计算后端及全部输入/工艺/压缩/W-S 卡控/理论坐标参数覆盖，严格按 `CLI > --config/启动 JSON > 环境变量 > 项目配置 > 默认值` 合并（`--dump-config` 导出 `null` 继承模板，不得静默清空模板、理论坐标或环境资源预算）；提供 `stdout`（`text` 机器正则标记或线程安全 `--log-format jsonl`）、单文件截断 UTF-8 日志（`--log`）、原子 `status.json`（`--status-file`，异常或取消时须保留中断前 `progress`/`database`/`metrics`）及统一含 `exit_code` 的原子 `--result` JSON，并返回确定性退出码（`0` 成功、`1` 运行期错误、`2` 配置/参数校验错误、`130` 信号或 `--cancel-file` 协作取消）；信号处理严禁加锁或执行缓冲 I/O；默认退出时同步关停全部联动后端进程树，启用 `--keep-backends` 时须同步解除 `atexit` 关停钩子；项目内须随源码包提供面向 AI 与外部系统对接的完整 Markdown 集成指南（`RealDataAnalyse/HEADLESS_INTEGRATION_GUIDE.md` 与 `docs/REALDATA_HEADLESS_INTEGRATION.md`）。

## V164 RealDataAnalyse 芯片理论位置坐标 Excel（无量测位原图 Cell 摆放）与「实时Map显示」交互窗口

`RealDataAnalyse` 须提供「理论坐标Excel」输入（兼容 `MapSplitStudio` 输出的 `PKG_Coords` 工作表及 `*_pkg_coords.xlsx` 格式），支持手动浏览选择与在项目目录/`RealDataAnalyse/Excel/`/测量目录内自动发现，且严禁将理论坐标 Excel 误识别为实测偏移表或阻断二层 DIE 目录自动发现；该模块与打包配置均不得引入被 `RealDataAnalyse.spec` 排除的 `scipy`/`pandas` 依赖。对理论坐标 Excel 中有坐标记录但无对应实测数据的封装位，三大计算后端（`[方案一]DieShiftAnalyze`、`[方案二]DieShiftMethod`、`[方案三]DieWarpStudio`）及 `RigidRunner` 在非补充运行模式下须于最终 OAS 中在精确理论原点 `(package_x_um, package_y_um)` 自动摆放唯一共享的未偏移原始封装 Cell（`G_ORIGINAL`，遵循工程导出层与图层补偿，与超规格1原图共用同一 Cell，且兼容「结果自动建Cell」开关与「不输出失效封装」）；补充运行模式须沿用 `Template/` 既有的整版底图，严禁重复叠加无量测 `G_ORIGINAL`；任务续算配置校验未通过前严禁修改既有账本，且用户显式清空理论坐标输入时须同步清理账本中陈旧的 `theory_packages`。在「任务运行」页「安全停止」按钮右侧须提供「实时Map显示」按钮（任务运行期间保持可点击），点击弹出独立非模态窗口：绘制整版全部理论封装的空心边框（无填充），以独立边框颜色标示具备量测数据的封装，以不同填充图案明确区分未处理（斜纹）、正在处理（交叉网格）与已处理完（实心），绘制带刻度的笛卡尔 XY 坐标轴，并以不同实心颜色实时标记 `PASS` / `ERROR` / `FAIL`；用户左键点击选中任意封装后，窗口画布右上角须叠加显示该封装的状态与问题数量统计卡片；窗口须具备损坏/锁定文件异常容错、`PRAGMA data_version` 实时更新、中止/异常不残留 `running` 状态与 5 万+ 封装流畅渲染交互能力。

## V163 修复 RealDataAnalyse 联动 DieWarpStudio 15 秒预热超时、陈旧取消标记与二级 `list index out of range` 崩溃

`RealDataAnalyse` 的 `Transport` 须支持按调用覆写的 IPC 超时与 `0.25 s` 级 `stop` 取消响应，严禁对同步构建网格、工作池或加载大模板的 `session.prepare` 与 `batch.begin` 硬编码 `15 s` 客户端超时（任务超时为 `0` 时预热类命令上限须达 `300 s`，`DieWarpStudio` 非批量 `wait_task` 轮询默认 `60 s`），同时须保持对历史 3 参 Mock `rpc` 的向后兼容。当 `DieWarpStudio` 因前次 `compute.cancel` 残留 `cancel_event` 使非用户中止场景下的 `session.prepare` 返回 `status='cancelled'` 时，`Runner` 须记录告警并直接交由 `batch.begin` 复位求解器继续运行。`Runner._error_brief()`、`_is_memory_error()`、`RemoteError.__init__()` 与 `gui.py` 错误首行提取在面对 `error=None`、空消息 `""`、纯空白多行或字符串形态 `error` 时均须安全降级，严禁再抛出 `IndexError: list index out of range` 或 `AttributeError`。

## V162 RealDataAnalyse 单面良率报表 Excel、芯片失效检查 TXT Map 与最终图纸输出/优化深度提速

`RealDataAnalyse` 任一计算后端（`[方案一]DieShiftAnalyze`、`[方案二]DieShiftMethod`、`[方案三]DieWarpStudio` 与 `RigidRunner`）在整版最终 OAS 发布完成后，须在同一个 `Output/` 目录自动输出当前单面（A 面或 B 面）的良率报表 Excel 与芯片失效检查 TXT Map，严禁将另一面文件混入单面运行输出中。良率报表 Excel 须严格遵循 `DSM良率与map模板2.xlsx` 的 `62 × 8` `Sheet1` 结构、单元格格式、汇总/分象限良率指标与样式，缺失的厂务元数据（如 `Machine ID`）须保持留空，所有字符串/文件名须做 XML 控制字符与公式注入净化；TXT Map 须严格遵循 12 行 CRLF 头 + `RowData:` 矩阵格式（4 象限 A 面输出 `*001.txt～*004.txt`、B 面输出 `*011.txt～*014.txt`，非 4 象限输出单份 `.txt`），优先自动发现同面同 Lot 原始机台 TXT Map 按有效行列边界精确叠写 `053`（线宽违例）/ `054`（线距违例）/ `000`（通过）并完整保留原图 `@@@`/`___` 与外围边框，缺失原始机台图时按封装实测坐标自动聚类合成；报告生成须直接复用已完成的 W/S 卡控标记与 DRC 分类结果（严禁增加额外 DRC 复算），在磁盘占用或权限异常时采用改名回退与日志提示且绝不破坏已发布的最终 OAS，并须完整透传 `InterruptedError` 取消信号。最终 OAS 输出与图形优化/压缩提速（C++ GEOS RDP、连通分量变更边包围盒、DBU 整数相对差集缓存 + `1e-9 μm` 接缝防漏守卫、批量展平及阶段 6 中间合图 `join_level=1`）须保证与既有几何容差、同层防碰精度、零 ULP 漂移与最终输出压缩等级严格等价。

## V161 DieShiftAnalyze 动静区 DXF 多芯片复杂拓扑归类修复与 DIE1/DIE2…、_A_1/_A_2… 分层输出

动静区 DXF 输出对任意单芯片及多芯片复杂拓扑（单动区双芯片、双动区多芯片、3-DIE 及以上串联/星型分叉、双芯片+固定过孔 T 型分叉、跨 Voronoi 接缝断片、孤立/整块随动及 ABC 回读图形）均须保证每个连接单颗芯片运动过孔且无固定过孔的刚体铜区域正确归类至该芯片对应的运动侧图层，严禁将跟随 DIE2/DIE3 等非首颗芯片运动的端误归类至静止 `_B` 层，同时须严格尊重用户显式设置的 `custom=True` 动区间/端点覆写与 `box_invalid` 不泄漏约束。自 V161 起，动静区 DXF 芯片边框不再合并输出至单一 `DIE_REF` 层，而须按与 `core.build_case` 一致的芯片编号（`(centroid.x, centroid.y)`，局部芯片层导出经 `die_centroids` 保号、正负图层补偿逐芯片独立执行）分别输出至独立闭合参考层 `DIE1`、`DIE2`、`DIE3`…（封装边框保持 `PKG_REF`）；固定 RDL 运动侧不再合并输出至 `xxx_A`，而须按所跟随芯片编号追加 `_<芯片号>` 后缀输出至 `xxx_A_1`、`xxx_A_2`、`xxx_A_3`…（静止侧保持 `xxx_B`，形变区保持 `xxx_C`）。所有导出须通过 `verify_written_contours` 闭合与零重叠核验；动静区与独立 DXF 导入（`region_import`、`dxf_input`、`drawing_input`）须同时兼容新格式（`DIE<n>`、`xxx_A_<n>`）与 V160 及更早历史格式（`DIE_REF`、`xxx_A`），`outline_id`/`recover_metadata`/`validate_rebuild` 须能检出 `_A_<n>` 芯片归属互换，且同图出现 `_A_1` 与 `_A_2` 而缺少 `_C` 动区时须明确报错拒绝。

## V160 DieShiftAnalyze 动静区 DXF 导出修复、改图增量保留动静区、重构提速与移除全部显卡/CUDA 加速

导出动静区 DXF 与交互拖拽限位时，须安全跳过已忽略重构（`ignored`）、孤立（`orphan`）、无效选框（`box_invalid`）以及 `cut`/`nominal_extra_cut` 为 `None`、空或点状的分区，严禁触发 `NoneType` 属性崩溃；重新导入包含 `_A/_B/_C` 轮廓的动静区 DXF 时须以 `minimum_edge_um=0.` 保留原始圆角细边避免轮廓失配。当用户手动修改项目文件夹内的源图纸（增删图形、顺序重排、索引偏移、绕向翻转、起点轮换、局部改形、过孔微移或删减 DIE）后重新打开工程时，不得整板废弃既有动静区划分：阶段 1 须通过精确与规范几何指纹精准匹配未变图形并重映射所有索引、过孔引用与 DIE 归属（含删减 DIE 时的部分映射且不得二次重映射）；阶段 2 须以目标级局部求解校验受过孔影响的未变图形及修改/拆分/合并图形，凡保存的切口仍能合法切割铜面且严格分离动/静终端（动区 `A` 不得吞并固定孔或非圆点运动孔）须优先还原为原生可编辑区间（次选校验通过的可编辑 ABC 切口并绑定逐网络 `FixedRules` 线宽），仅确实无法还原的单个图形允许自动重新生成动静区；`validate_hashes()` 须严格校验 `partition_snapshot` 结构与数值合法性。本软件自 V160 起全面采用纯 CPU 多核计算，不得保留任何 CUDA/GPU 驱动、内核、PTX、检测线程、CLI 参数（`--gpu-info`）或界面选项，同时须保持对含 `"acceleration": "cuda"|"auto"|"cpu"` 历史 `.dshift.json` 工程的无报错向后兼容加载。

## V159 RealDataAnalyse 联动 DieShiftWorkbench V17 启动自动化与会话级并行资源调度

`die_shift_studio/startup_config.py` 对 `real_data` 须向后兼容 V15/V16 启动配置并新增可选 `auto_create_task`、`auto_compute_panel`、`auto_close_on_finish`（缺省与 `auto_compute_panel` 一致）、`workers`（`1～64`）与 `memory_mb`（`128～1048576`）字段，且在启动 JSON 省略或置 `null` 时从环境变量 `PLP_WF_AUTO_CREATE_TASK`、`PLP_WF_AUTO_COMPUTE_PANEL`、`PLP_WF_WORKERS`、`PLP_WF_MEMORY_LIMIT_GB` 兜底读取（缺省、`auto_open=false` 或 `die_shift` 应用下全部关闭/默认；越界或非法值须安全回退默认且不得抛错）。`RealDataAnalyse/gui.py` 在 `open_folder()` 成功后须以会话级方式应用启动 `workers`/`memory_mb`（不得永久覆写 `RealDataAnalyse.project.json` 中已存配置）；当 `auto_create_task=true` 且存在启用且存在的测量文件时须自动切至「任务运行」页并触发一次 `do_import()`（缺文件或失败仅日志/状态栏提示、不崩溃且不继续计算）；当 `auto_compute_panel=true` 且建任务生成有效 SQLite 后须自动触发 `do_run()`，并在正常完成（含 `completed_with_errors`）时严禁弹出阻塞模态完成弹窗，正常落盘 `Output/`、SQLite 账本与日志，且当 `auto_close_on_finish=true` 时经 `closeEvent()` 同步关停联动后端后干净退出（任意阶段失败均保留窗口展示错误信息）。

## V158 RealDataAnalyse 全后端通用「线宽/线距卡控策略」、超规格1共享原始图形填充与零重复计数/零重复DRC

`RealDataAnalyse` 主界面须在「忽略DRC」行正下方提供全三大计算后端通用的「线宽/线距卡控策略」复选框（默认不勾选）及展开参数行：含应对策略下拉框（`无`、`超出规格1自动填充原始图形`）、保留两位小数的 `线宽`/`线距` 输入框，以及仅在选择 `超出规格1自动填充原始图形` 时自动显示于线宽/线距右侧的两位小数 `规格1 线宽`/`规格1 线距` 输入框；选择 `超出规格1自动填充原始图形` 时，底部进度条须在 `FAIL` 数量后实时显示 `超规格1 <N>`。`ERROR` 数量须统计全部内部存在 DRC 问题或连接失败的封装（无论来自本软件线宽/线距卡控还是计算后端汇报的 DRC/断连），且严禁重复计数（每个封装至多计 1 次）。当非原图直出封装的实际线宽或线距低于规格1阈值且启用了 `超出规格1自动填充原始图形` 时，须抛弃计算后端输出的重构图形与该位全部诊断标记（`ERROR`/`ERROR2`/`FAIL`），在对应封装位摆放遵循工程导出层与图层补偿的原始名义图形，且全部触发封装须共享最终 OAS 中的唯一一个 Cell（`G_ORIGINAL`）；此类封装计入 `超规格1` 与 `ERROR`（包含于 `筛选ERROR` 与 `Output/*_ERROR.xlsx`），不计入 `FAIL`（从 `筛选FAIL` 排除），且在同时勾选「不输出失效封装」时不得被留空。全链路须避免重复 DRC/W/S 计算：后端回执已提供所需维度有效 W/S 时必须直接复用零复算，方案二纯刚性 RDL 层须直接复用独立源图 `_source_ws`（不得被面板动态最小值污染），缺失回执 W/S 的后端须在既有单遍去重扫描中同步产出逐封装 W/S 且在暂停/异常时不得误标分段扫描完成。

## V157 RealDataAnalyse 方案一兄弟目录发现、工作台启动配置与默认任务页联动及三后端隐藏/后台启动

`RealDataAnalyse/transport.py:resolve_app(BACKEND_DIE_SHIFT)` 在未指定有效目录时须按 `root`、`root/dist`、`root/DieShiftAnalyze`、`root/DieShiftAnalyze/dist`、`root.parent/DieShiftAnalyze`、`root.parent/DieShiftAnalyze/dist` 顺序自动探测方案一程序（支持 `Die_Shift_Analyze*.exe` / `DieShiftAnalyze*.exe` 数值版本排序与源码 `main.py`，并避免误选 `RealDataAnalyse/main.py` 或外部套件根 `main.py`）。`RealDataAnalyse` 须兼容工作台经 `RealDataAnalyse.startup.json` 传入的 `"backend_dirs"` 及环境变量 `PLP_WF_BACKEND_DIR_DIESHIFT`、`PLP_WF_BACKEND_DIR_METHOD`、`PLP_WF_BACKEND_DIR_DIEWARP`：若用户已在 `QSettings` 保存有效手动目录则必须保留手动目录，否则优先采用工作台目录（会话级生效，不得覆写 `QSettings`）。`die_shift_studio/startup_config.py` 须允许 `initial_tab` 与 `backend_dirs` 可选字段且在 `auto_open: false` 时零警告完整透传并严格向后兼容旧版配置；当 `startup_config.initial_tab == "task"`、`PLP_WF_INITIAL_TAB == "task"` 或检测到工作台启动标记（`DIE_SHIFT_WORKBENCH` / `PLP_WF_WORKSPACE` / `PLP_WF_NODE_ID` / `PLP_WF_TOOL_KEY` / `PLP_WF_STARTUP_CONFIG`）时，`RealDataAnalyse` 主界面须默认进入「任务运行」标签页（显式指定其他 `initial_tab` 时优先尊重显式值）。联动启动三大方案计算后端时，不得弹出窗口覆盖或抢占 `RealDataAnalyse` 焦点：方案一（`V157+`）须通过 `RDA_HIDDEN_BACKEND=1` 以无可见窗口隐藏模式运行并在 `app.shutdown`/异常时干净退出；方案二保持无界面运行并叠加 `SW_HIDE`；方案三及旧版可执行文件须通过非 Windows `offscreen` 或 Windows `SW_SHOWMINNOACTIVE` + 私有强类型 `WinDLL('user32')`（含防陈旧 `endpoint.json` PID 复用校验）最小化并压至 `HWND_BOTTOM`，同时保障 `app.shutdown` 优雅退出不受影响。

## V156 RealDataAnalyse 方案二建 Cell 与紧凑编码、删除计划任务、后端启停加载遮罩、补充模式多余 Excel 自动去重与 Workbench 默认任务页

`[方案二]DieShiftMethod` 须提供「结果自动建Cell」（界面默认不勾选，按后端独立追踪，取消勾选时须递归溶解 `Package_*` 及 `Package_*_L*` 封装子 Cell 至 `TopCell` 并保留共享 `G_L*`/`G_TEMPLATE`/`RDA_*` Cell）与「紧凑编码」+ 压缩等级（默认勾选、等级 `6`，与其他后端一致），且不再展示原「按封装 / 物理层建立 Cell…」文字标签。`RealDataAnalyse` 彻底退役计划任务功能（不再包含 `plans.py`/`plan_ui.py`/计划按钮/`--run-plans`）。后台启动、连接、重启或关闭联动计算后端期间，须展示旋转圆环加载遮罩并锁定所有参数与调试控件编辑，确保 `closeEvent` 同步关停期间动画不冻结且结束后遮罩必回收。补充运行模式在 `Excel/` 发现多份方案二补偿表或错误表时，须自动按匹配主名/`.xlsx`/最新时间保留唯一最优配对为勾选状态并自动取消勾选多余项，同时保留用户单选切换。通过 `DieShiftWorkbench` 启动时（检测到 `PLP_WF_*` 环境变量或工作台父进程）须默认直接进入「任务运行」标签页。

## V155 RealDataAnalyse 支持方案二打包程序 `DieShiftMethod_V*.exe` 自动发现、联动运行与 `.dmethod.json` 项目兼容

`RealDataAnalyse` 对 `[方案二]DieShiftMethod`（`BACKEND_LAYER`）的程序发现与启动须原生支持打包后的 `DieShiftMethod_V<N>.exe`（及无版本号 `DieShiftMethod.exe`），并继续向后兼容旧版 `LayerCompensation_V<N>.exe`、`LayerCompensation.exe` 及源码脚本 `layer_compensation_service.py` / `main.py`；多版本并存时须按数值 `N` 优先选用最高版本，同版本时优先 `DieShiftMethod_V<N>.exe`。未手动指定程序目录时，须支持在 `RealDataAnalyse` 同一安装目录、`dist/` 及标准 `DieShiftMethod` / `DieShiftMethod2/RE_gds_analysis` / `LayerCompensation` 子目录与同级目录自动发现，同时严禁误选 `DieShiftAnalyze` 自身的 `main.py`。界面后端状态栏须直观显示命中的可执行文件名。同一项目文件夹同时存在 `.dshift.json` 与 `.dmethod.json`（或 `.re_gds.json`）时，须按所选后端自动消歧，不得误报工程不唯一。

## V154 RealDataAnalyse 方案一/二/三后端命名、补充运行模式（含方案二→方案三刚体基准 IPC）、多模板合并与「不输出失效封装」

`RealDataAnalyse` 面向用户的全部计算后端名称须统一显示为 `[方案一]DieShiftAnalyze`、`[方案二]DieShiftMethod`、`[方案三]DieWarpStudio`，同时内部协议 ID、持久化配置与启动配置须保持对历史 ID 及别名的完全兼容。当项目 `Excel/` 文件夹中存在上一轮 RealDataAnalyse 输出的 `*_ERROR.xlsx`（或 `[方案二]DieShiftMethod` 在 `Output/` 同步直接生成的 `*_ERROR.xlsx` + `*_compensation.xlsx`）时，须自动切换为补充运行模式，仅对 `ERROR` / `FAIL` 封装以当前参数和后端重算，并自动合并 `Template/` 中全部图纸同时剔除被补充封装的旧失败 Cell；当上一轮为方案二且补充轮选用 `[方案三]DieWarpStudio` 时，须按精确 SE(2) 刚体基准（`T_base^{-1} ∘ T_DIE_i`）计算并经版本化 IPC（`rigid_base_mode` + `rigid_base`）下发，并在批前强校验 `info.capabilities.rigid_base_compensation`（缺失时明确报错引导接入，严禁静默丢弃基准，规范见 `docs/DIEWARP_SCHEME2_BASE_IPC.md`）。`Output/*_ERROR.xlsx` 的大板坐标与 DIE 偏移须采用固定小数位输出以杜绝 `≥ 100,000 μm` 截断，且须兼容旧版截断/原点导出的表格。`Template/` 中存在多个 `.oas`/`.gds`/`.oasis` 文件时须全部自动发现并无冲突、跨单位保精度合并至最终 OAS。任务运行区须提供默认不勾选的「不输出失效封装」复选框；勾选后全后端（含 `Runner`、`LayerRunner`、`RigidRunner`、`PlanRunner` 及 `create_cells=False` 组合）须在最终 OAS 中留空全部 `ERROR`/`FAIL` 封装并保留有效封装及共享 `G_*` Cell，同时保持任务表、账本与 `Output/` Excel 记录完整。

## V153 DieShiftAnalyze 关闭时自动保存未保存工程与 RealDataAnalyse 全后端自动输出 Output ERROR Excel

关闭 `Die Shift Analyze` 窗口时，若当前已打开现有命名工程且存在尚未保存的设置变动（含修改最小面积/边长、聚焦数值框未失焦文本与暂存删除/节点编辑）或已全部完成且尚未落盘（或 `.dsresults` 侧车缺失）的评估结果，须自动执行工程保存（不受定时 `autosave_enabled` 开关关闭影响）；未打开命名工程、无未保存改动以及 `RealDataAnalyse` 实测联动/IPC 托管退出（`--measured-output` / `remote_locked` / `app.shutdown`）严禁写盘，关闭前须先回滚未校验重构编辑且不因挂起良率任务而覆写或抹除有效 `saved_results`，任何磁盘异常不得阻止窗口正常关闭。`RealDataAnalyse` 任一计算后端（`DieShiftAnalyze`、`DieWarpStudio`、`LayerCompensation`、`RigidRunner` 及计划队列）在完整流程发布最终 OAS 结束后，均须自动在 `Output/` 目录输出配套 `<输出名>_ERROR.xlsx`，内容须与「任务运行」表勾选「筛选ERROR」后的全部行逐单元格一致（覆盖全部页而非仅前 200 行，流式低内存写出、显式文本单元格防公式注入、被占用时自动改名回退而不影响已发布 OAS）；若 0 行匹配则仍须输出含表头的空 Excel。

## V152 RealDataAnalyse 全部三个后端联动软件（DieShiftAnalyze / DieWarpStudio / LayerCompensation（DieShiftMethod））同步自动关闭

`RealDataAnalyse` 关闭（含 GUI 窗口关闭、CLI 无界面运行结束及 `atexit` 退出）时的同步自动关闭与零残留进程树清理合同须统一覆盖全部三个后端——`DieShiftAnalyze`、`DieWarpStudio` 与 `LayerCompensation`（`DieShiftMethod` / `RE_gds_analysis`）：凡经由本进程联动拉起（含项目载入、启动按钮、实测导入、批量计算、`LayerRunner`、计划队列与回收重启）或原启动器已退出的孤立专用 `--measured-output` 端点，均须预拍完整进程树（含 bootloader、内层 Python 及工作池子孙进程）、同步发送 `app.shutdown` 并在宽限期内等待全进程退出，超时或遇父退子留顽固进程按先子后父、`create_time` 防 PID 复用校验强杀并安全清理归属端点；严禁关闭用户手动打开的外部后端窗口（默认 `endpoint.json` 无 `--measured-output`）、另一存活 `RealDataAnalyse`（含源码 `python3` 模式）启动的实例、持有 `.batch-run` 外锁的活跃批次或回报活跃 `batch`/`running`/`sealing_tasks` 的非本进程启动接管实例。`BACKEND_LAYER` 解析脚本入口时须优先匹配 `layer_compensation_service.py` 并回退 `main.py`（打包态仍优先版本化 EXE）。

## V151 RealDataAnalyse 同步关闭联动 DieWarpStudio（零残留进程）与阶段 5 深度提速

`RealDataAnalyse` 关闭（含 GUI 窗口关闭、CLI 无界面运行结束及 `atexit` 退出）时，凡由本进程联动拉起（或原启动器已退出的孤立专用 `--measured-output` 端点）的 `DieWarpStudio` 实例均须同步自动关闭且不得遗留任何残留进程（含 PyInstaller `--onefile` bootloader、内层 Python 主进程及所有工作池/子孙进程）：关闭前须预拍全递归进程树 `(pid, create_time)` 快照，仅向已确认身份绑定的端点发送 `app.shutdown` 给予优雅退出窗口，超时或异常时按先子后父顺序以 `create_time` 防 PID 复用校验强杀并回收 `Popen` 句柄与归属端点；严禁关闭用户手动独立打开的 `DieWarpStudio`、异主实例或正由其他客户端持有 `.batch-run` 锁的活跃批次，`closeEvent` 期间须禁止重入并阻断 `execute()` 新建后台线程。阶段 5「图形优化与过孔整理」优化须保持几何容差、同层防碰、孔桥拓扑、过孔同形命名及 W/S 校验上界 100% 严谨等价（`_shapely_geom_min_ws` 验证上界严禁超过实际检索半径或早停上限，圆/圆弧早退须同时校验局部 3 点弦偏以不漏压非均匀采样冗余点）。

## V150 打包 EXE 文件名带版本号 Vxx、中键拖动无白边露馅优化与代码审计闭环

所有 Windows PyInstaller 打包输出的可执行文件（`Die_Shift_Analyze_{__version__}.exe`、`RealDataAnalyse_{__version__}.exe`、`LicenseManager_{__version__}.exe`）文件名均须自动携带当前 `die_shift_studio.__version__` 版本号 `Vxx`；构建脚本（`BUILD.bat` / `LicenseManager_BUILD.bat`）、启动脚本（`DieShiftAnalyze_RUN.bat` / `RealDataAnalyze_RUN.bat`）、`RealDataAnalyse/transport.py` 后端自动发现、`die_shift_studio/startup_config.py` 启动配置查找、`tools/windows_acceptance.py` 及 Windows CI 均须全链路适配带版本号的 EXE（按数值版本号优先，保留旧版无版本号 EXE 与源码回退兼容，并兼容含空格/括号/`&` 的 Python 路径及防范含 `;` 的异常文件名）。中键拖动画面平移期间不得采用单视口位图移位并填充空白边缘，须实时矢量重绘视口内全部几何与动态网格并在触达或越过预加载 `view_bounds` 边界前同步重载视口几何，保证任意缩放与连续长拖零未加载白边露馅；平移期间 `CutDrag.move` 与 `WidthOverlay.hover` 须短路避免抢占重绘，未裁剪标注与坐标轴边框线须临时裁剪至 `ax.bbox` 防污染刻度区，空画布松开平移须刷新刻度，且异常/退化坐标轴绝不得令 `set_ui_interaction(True)` 永久泄漏。

## V149 DieShiftAnalyze 与 RealDataAnalyse 支持 EXE 同目录 JSON 配置启动自动打开工程

`Die_Shift_Analyze` 与 `RealDataAnalyse` 均须在交互式界面启动时检查与可执行文件同目录（源码模式为仓库根目录）的可选启动配置 JSON（优先匹配分软件 `*.startup.json`，其次匹配共用 `startup_config.json`）：未检测到配置文件、配置关闭 `"auto_open"` 或工程路径为空时，两款软件均须保持原有默认启动状态且零副作用（不得写 `QSettings`、不得报错弹窗）；检测到有效配置时自动打开指定工程。命令行 `--project` 始终优先于 JSON 配置；`Die_Shift_Analyze` 在 `--measured-output`/`--ipc-endpoint` 实测联动模式下及 `RealDataAnalyse` 在 `--run`/`--import-data`/`--run-plans` 无界面批处理模式下严禁读取启动自动打开配置。配置文件解析失败、目录无访问权限、目标不存在、工程类型不匹配或关联图纸缺失时均须安全降级为默认状态并记录非阻塞中文告警，绝不得导致软件启动崩溃或阻塞于模态弹窗；`RealDataAnalyse` 会话级 `backend` 配置不得污染用户持久化 `QSettings`。

## V148 DieShiftAnalyze 修复 DXF 自动建动静区、取消缺边框弹窗并全面提速重构与交互

DXF 导入（含 KLayout 对话框与动静区 DXF 加载）面对头部声明 mm/cm/in 但实体实际按微米绘制的非 ABC 图纸时，须自动检测比例失配并建议/采用 `1 μm/单位` 与零宽闭合多段线合并模式（真实毫米图纸仍保留 `1000 μm/单位`，块引用与大文件 `> 20 MB` 均须兼顾正确性与界面响应）。勾选「重构预演」（无未提交暂存编辑时）及手动点击「重置划分」（含未勾选或旧编辑异常后）均须可靠触发自动动静区划分；「重置划分」须通过退休旧缓存组而非原地关闭后台线程可能持有的 `Reconstructor` SQLite 连接来清缓存，且取消或失败时可完整回滚 `engine` 与 `dxf_outlines`；未设置封装边框或芯片边框时，任何层叠调整、几何校验、评估、预演或重置均不得弹出 `QMessageBox.warning` 模态警告窗，仅在状态栏与日志提示（已设置边框的真实几何错误与实测 `remote_locked` 错误汇报须保留）。重构路由规划、线距测量、中键实时平移 blit 与姿态场景缓存均须保持与基线一致的物理结果、缓存一致性及界面无闪烁。

## V147 RealDataAnalyse 根治阶段 5 卡死、`Failed to remove temporary directory` 与进程/文件并发冲突

无 KLayout 环境（如 Windows 打包版 `RealDataAnalyse.exe`）下阶段 5 整面最小线宽/线距测量须通过小半径倍增渐进探测与向量化几何核验在秒级/单封装亚秒级完成，同时保持与 KLayout 等价的真实最窄线宽/线距下界、有效处理 GDSII 孔桥多边形、支持随时取消与实时进度/心跳上报，绝不得在阶段 5 无限卡死。PyInstaller `--onefile` 环境下，主进程与所有工作进程池、后端子进程及合图子进程在正常退出、异常中止、超时回收或窗口关闭时均须先批量终止完整后代进程树再释放父进程，并确保自定义清理钩子在 `atexit` LIFO 中先于标准库进程池钩子执行；父进程拉起外部后端 EXE 时须净化 `_MEIPASS*`/`_PYI_*`/`PATH` 与 `SetDllDirectoryW` 避免跨进程共享 `_MEI*` 目录。所有临时目录清理与关键文件替换须经 `SafeTemporaryDirectory`/`safe_rmtree`/`resilient_replace` 对 Windows 瞬态占用退避重试且不得令已完成工作因清理尾声异常失败；多实例并发时流式合图临时路径须实例唯一，`batch.begin`、`compose_cblock` 与后台整理须检测全局锁并主动预留 CPU/内存裕量互不争抢。

## V146 DieShiftAnalyze DXF 导入去重防丢孔、实测输出与界面流畅度优化及代码审计闭环

DXF 导入在所有 KLayout XOR 合并模式（`polyline_mode in (0, 3, 4)`）下，均须在读取前对临时副本执行按空间、按 DBU 网格的重复闭合轮廓去重（宿主机进程执行，绝不修改用户源图纸；无重复时零拷贝直读），确保完全重合的重复过孔/轮廓不因偶重抵消而丢失，同时严格保护同心孔、非零宽导线、不同 NURBS 权重/节点的样条曲线以及含单重边的正常拼接网格（不得向实心铜打孔）。实测输出 W/S 复用 DRC 边对结果与 `kdb.Region` 时须与无缓存整面测量严格数值一致，并安全跳过省略后为空的网络；`oas_fixed_copper` 切分检验须以任意精度整数面积与拓扑关系确保大面板无损重拼；批次 `IssueWriter` 须在批次结束、异步封存交接、取消及异常退出全路径显式关闭以杜绝 Windows 文件锁；UI 反馈与图例缓存须在脏帧与属性变更时立即失效，避免残影与图层串绘。

## V145 RealDataAnalyse 阶段 7 最终保存死锁根治、Windows 原子替换加固与全链路审计修复

阶段 7 最终保存（及 `LayerRunner` 阶段 5 整板发布）在暂存最终 OAS 已就绪时，不得因 `previous_output` 与当前磁盘文件不一致或旧目标已被删除而永久拒绝发布：若目标路径为普通文件且与启动印记不符，须先完整归档当前旧目标至 `Cache/History/<run_id>/`（不覆盖已有不同历史归档并记录 `archive_stamp` 避免重试重复拷贝），记录明确告警后再原子替换发布新结果；符号链接与同名文件夹仍须拒绝。所有 OAS 最终与中间原子替换须通过 `storage.atomic_replace()` 兼容 Windows 瞬态占用退避重试与 `EXDEV` 跨卷原子落盘，且 `OtherOutputFiles` 中无关附属文件被外部程序锁定时须记录告警而非中止已完成的主 OAS 发布。`CBlockJoin`、`compose_cblock` 与段内整理池须避免退出竞态与异常阻塞，并保证 `InterruptedError` 取消语义不被吞没。

## V144 RealDataAnalyse 阶段 4/5 深度提速、全链路多核并行与代码审计闭环

阶段 4（`OAS 分段封存`）不得因外部后端补算 W/S 而单核阻塞主流程：启用图纸优化时须将 W/S 统计并入并发阶段 5 复用已加载版图与多核进程池计算，未启用时须通过有界后台执行器异步补算并在最终合图前同步完成。`SharedGeometry` 须在保持 `private_layers` 不入 `G_COMMON` 的前提下对私有层同样启用名义/动态 WKB 缓存。所有采用 `START` `offset-flag=0` 与 `validation_scheme=0` 的 OASIS 输出文件须严格写出 256 字节 SEMI P39 `END` 尾记录（`b'\x02' + uint(252) + b'\x00'*252 + b'\x00'`）并保证 `gdstk` 与 `KLayout` 双引擎无损读回。阶段 5 图纸优化同层防碰检验须严格满足 `(B Δ A) ⊆ (B ∪ A)` 精确无损语义，单段或尾段整理须在系统核数与内存允许时自动启用段内多核并行，且全程由跨进程整型心跳 `PoolWatch` 护航，不得在正常高负载计算中误杀工作池或因取消/异常遗留孤儿进程。

## V143 RealDataAnalyse 取消慢速 CRC/SHA-256、512 分段、后台并行封存流水线与全链路提速

OAS 分段封存、图形整理、多段合并与最终发布环节不得执行慢速全文件 CRC32/SHA-256 回读校验，须采用 `O(1)` 文件印记与非空落盘检查并输出 `gdstk` 与 `KLayout` 均可无损读取的标准 SEMI P39 OASIS 文件；旧输出归档须优先同卷零拷贝硬链接且兼容历史 SHA-256 账本记录。默认分段封存上限须为 `512` 封装。支持 `async_seal` 的后端在非末段封存时须立即释放批次并复用计算进程池，使下一段封装在后台封存期间并行计算并按 FIFO 顺序排队封存与合图，同时保证异常中断后未封存封装可安全回退重算且已封存分段零损失。

## V142 RealDataAnalyse 零重压缩并行合图、整理提速、卡死自恢复、分层阈值与实时整面 W/S

多段任务在计算与整理期间须支持将已校验分段以 C++ CBLOCK 预压缩并 `O(1)` 内存流式写入最终 OAS，异常或遇不支持记录时自动回退原生/流式合图且不损已封存段。系统内存不足时须可取消等待至内存释放后继续；计算、整理与合图子进程长时间无进展须自动强制回收并降级重启续算而非无限卡死。所有面向用户的报错须包含「阶段 / 问题 / 后果 / 解决建议」四要素，进度条须按子阶段真实进度连续推进。`LayerCompensation` 须开放并实际应用「忽略重构」与「忽略DRC」阈值参数行（旧服务自动走内置分层兜底）。进度条须实时显示当前已完成全部封装中整面最窄线宽与线距（`W/S:xx.xx/yy.yy`，保留两位小数，支持断点恢复）。

## V141 RealDataAnalyse 16× 整理提速、错峰自动排队与 `[1/8]` 全流程阶段编号

「图纸优化」邻域碰撞检查须在同层 `(layer, datatype)` 保护相邻图形不接触，不得因无关其他金属层跨层投影误拦截合法优化。多段任务在批量计算期间并行后台整理，终期合图须输出逐段实时进度信息。多实例自动排队按「计算（`global-compute`）」与「整理保存（`global-finalize`）」两级错峰调度：前任务进入最终整理保存时须立即释放计算锁让队列后任务开始批量计算，同时在内存偏低或双阶段重叠时自动限流防止资源争抢与 `bad allocation`。任务运行全流程所有阶段、日志与进度提示须归属明确的 `[k/N]` 编号阶段，完成末阶段 `[N/N]` 即代表本轮任务完成。

## V140 边界拖动与实测反馈

解除过孔限制仍需保留可分割的端部金属。拖动预览和重新计算均采用实际角度与越孔设置。分层报告固定写入同级的 图纸名_reports/compensation.csv。

## V139 极端补线区普适修复、计算缓存与 DXF/OAS/GDS/工程保存深度提速

单条非共点补线区两端直接相邻的刚体面在极端偏移下发生局部压缩压穿（相对位移足以闭合名义间距且接触区完全位于两截面凸包内）时，须以两截面凸包完成无缝补线合并，不得误判为非相邻支路碰撞，且最终铜仍须通过过孔覆盖、原拓扑孔洞数、异网隔离与禁布区全部硬门禁；真实非相邻支路或分叉碰撞仍须严格阻断。斜向切口上的中间裁剪节点不得因独立格点量化出现亚 DBU 裂缝断开。显式设置共点边线随动向外扩展并完整包覆原交点时，交点覆盖于连续铜内视为合法。计算缓存与 DXF/OAS/GDS/工程结果保存优化必须保持输出几何、回读校验与校验和 100% 完整一致。

## V138 RealDataAnalyse 合入 v1215、斜线两点优化、默认选项、Excel 重读与双启动加速

`LayerCompensation` 后端由 `LayerRunner` 执行原生分层 Cell 整板输出并纳入源码打包白名单。「图纸优化」须在容差约束下将直边、任意角度斜线、微阶梯斜线及直曲混合链中的直线段精简为首尾两点，同时保护真实拐角与孔桥拓扑。新建窗口或新打开工程默认勾选「图纸优化」与「紧凑编码」（中断续算任务仍严格沿用冻结配置）。「Excel文件」复选框右侧提供「重新读取」按钮，点击后重新扫描当前项目文件夹并刷新文件列表。RealDataAnalyse 查找并启动计算后端时，无论打包 `.exe` 还是源码运行，均同时支持 `.exe` 与 `main.py`（Python 解释器运行）两种形态。

## V137 小圆点边界线刚性平移优先级、显示完整性修复、重构良率提速与 EXE WinError 5 修复

小圆点（共点）周围单独设置了边界线随动时，边界线随动必须严格优先于中心图形随动及相邻共点未设置控件；设为静止的边界线在大偏移/旋转及限幅回退下始终保持世界坐标静止。运动边界线须整体刚性平移/变换、不得发生形状扭曲或夹角畸变，仅允许在两端以直线延伸/裁剪/补线适配，最终围合范围即中心刚性图形边界。边界线追踪显示须完整匹配对应侧实际铜轮廓，不得因窄走线或大偏移出现残缺或跨边异常连接。重构统计快速路径须保证最终成铜与完整路径完全一致。Windows 打包 EXE 下进程池正常关闭与子进程拉起不得因 `PermissionError: [WinError 5]` 崩溃，受阻时后台良率自动降级进程内完成。

## V136 过孔同形嵌套 Cell、图纸优化参数与加速、DieShiftAnalyze 管道修复

启用「结果图纸压缩」时，所有过孔层（`固定过孔`、`运动过孔`）中任意形状完全相同的过孔（允许不规则多边形、不同绕向与循环起点）必须归类嵌套进共享 `G_VIA_*` Cell，关闭「结果图纸压缩」时同步禁用；合并多段 OAS 时必须保持几何整格一致并跨段去重嵌套 Cell。「图纸优化」参数行须置于复选框下一行并随功能开关自动显示/隐藏。后台重构良率子进程正常结束关闭管道时不得因 Windows `WinError 109` 报错中断。

## V135 共点边线和内置 KLayout

静止边线按世界坐标约束，邻边位移不能通过距离加权传入。圆点连接双侧共点，开口侧遵循样式。通用设置的无文字内置开关默认关闭，开启时路径不可编辑，缺包不得静默回退。

## V134 RealDataAnalyse 总耗时持久化、阶段性写图与「图纸优化」

任务总耗时须持久化并在中断或重开软件后恢复继续累计。`G_COMMON` 仅含固定过孔（不含手动设为运动的固定过孔）和封装静止图形，不再拆分固定 RDL 到公共 Cell；界面提供「图纸优化」开关，勾选时按关键点保真 + 圆弧/曲线均匀化算法压缩边界。多段运行优先在独立进程阶段性写入最终 OAS，并在发布成功后清理本次分片缓存（保留 `Cache/History`）。

## V133 RealDataAnalyse 多实例自动排队、原生高速合图与全场景续算恢复

多个 RealDataAnalyse 实例同时启动计算或保存时须通过全机协作锁自动排队而非互相争抢导致 `bad allocation`。无论因内存不足、异常中断或重开软件，恢复未完成任务须自动沿用冻结配置、持久化降级参数并安全回收空闲膨胀后端，确保点击继续运行即可顺利完成。

## V132 RealDataAnalyse 任务表坐标/筛选与终期 OAS 合图保存提速

任务表在「封装ID」右侧展示封装中心「坐标」`(x,y)`，翻页按钮右侧提供互斥「筛选FAIL」与「筛选ERROR」复选框按封装级筛选。终期 OAS 流式合图与发布在保证 CRC32、SHA-256 及旧输出原子保护不降级的前提下，并行编码各段并避免同次运行重复哈希。

## V131 RealDataAnalyse 常驻栏 ERROR 封装数显示

RealDataAnalyse 运行常驻进度栏须在 `FAIL` 前显示 `ERROR` 封装数；`ERROR` 计存在 DRC/断连问题的封装数（非 DRC 条目数），且必须包含 `FAIL` 封装数（`ERROR >= FAIL`）。

## V130 RealDataAnalyse 整理加速、内存恢复与真实中止原因

仅用户主动触发停止才允许记录“用户停止”与 `paused` 状态；批次内因前序封装失败中止的在途封装必须记录真实前序失败摘要并标记 `blocked`。`MemoryError` / `BrokenProcessPool` 降级后的并发与分段上限须持久化至任务账本供重启继续使用，并在安全持有批次锁且无他方占用时优雅回收后端进程。批中后台 OAS 整理异常不得中断主计算。

## V129 切口与量测统计

共点模式按名义铜面开口外轮廓判断最小长度。普通切口间距不变。实测分区统计按封装去重，失败行即使入队也算问题。项目无象限信息时不推测分区。

## V128 量测配准与动区保留

新工程默认关闭补线区按尺寸 DRC 修整。重新评估、重开工程与导入 ABC 须保护原划分，用户可主动重置。名义路径宽度不替代当前网络规则。交叉重排不绕过异网、电连接和拓扑检查。

## V127 分支整合

Die Shift Analyze 与 RealDataAnalyse 采用 NoLock 启动方式，源码和打包程序均免授权。分层补偿入口为 RealDataAnalyse 的 LayerCompensation 后端。分支缺失的求解器已按接口补写至 `RealDataAnalyse/rigid_engine`，按名义铜归属校验孔口和边距，出图后再次读取 OAS 验证。原分支所述六层 SH22 和物理配置未随分支提交，随包 SH22 为原有重构工程。验证使用临时构造的完整分层图纸。见 [V127 使用说明](V127_使用说明.md)。


无孔框选必须以两侧真实截面提供可拖动路径。可用路径依据实际连续铜延伸，配合切口及邻区限制。共点边线的悬停和选中沿最终铜轮廓。

自动保存只写入当前选中的已命名工程，使用同一工程原子写入接口，保留可匹配的结果缓存。开关及分钟间隔随工程保存。

矩形框选的无孔侧由实际相接的刚性铜控制截面及型变，静止状态使用图纸坐标。各动区截面不交叉，两块不相接的动区也须检查真实截面的交叉。经修复分开的同源区域独立拖动。

共点四条可编辑边线沿原图轮廓追溯到下一真实切口，可绕过图形端部。预演选中和 DXF 换层共用该区间。共点截面始终以直线连接真实变换后的端点，外侧连接按连接样式生成。拖动吸附使用可保存的触发距离和搜索距离。

动静区 DXF 在具备芯片及封装边框时恢复可编辑的 ABC 分区。缺失共点坐标的情况下按 C 侧轮廓和实际源铜推断。跨孔型变按最终铜检查包围量，真实不足保留 DRC。连接失败姿态显示完整诊断轮廓并保留失败信息。

打开随附工程后，初次预演及后台良率回填应正常绘制静止铜、重构动区和规则颜色。仅成功完成的绘制可登记为当前画布状态。

同一层的同一源铜上，独立动区面积与边界不得交叉或重叠。相同物理分区可供同侧支路共用。自动、框选和拖动统一使用实际截面校验。

手动框选缺少真实过孔的动区时，优先保留选框穿越铜形的位置和角度。过孔位置限制为单边状态，支持同一动区两侧同时解除。共点周围四段邻接轮廓可单独选中并设为静止或指定随动，实际预演铜应用对应位移，名义交点保持不动。

边界拖动对齐吸附默认开启。附近的主轴及 45° 对角边可共线对齐，也支持单端对齐延长线。有效距离以屏幕尺度计，保留实际截面、过孔限位和共点检查。

手动框选和右键增加动区可使用无过孔端的固定 RDL。实际过孔才产生端点编辑。无孔铜段可以独立设定动区间随动，默认静止。两条动区边界只允许在外轮廓单点接触。单侧型变固定该点，最终铜及名义 DXF 保持共点侧边界连续。

固定 RDL 拆分到 Cell 默认为开启。关闭后固定 RDL 随封装输出，其他图形维持各自压缩方式。分段整理完成就保存独立校验值，恢复时复用。搬迁后优先解析工程相对路径，重定位有原图校验值时须验证。不同项目的实测服务使用独立入口，同一入口只执行一个客户端批次。

工程、输入输出文件及 IPC 路径保留 Unicode。模板的图层名与文字以 UTF-8 写入 OAS，生成的 Cell 标识仍使用稳定的 ASCII 编号。DieWarpStudio 的兼容副本放在 Cache，发布时恢复模板原文。

V117 固定 RDL 可共享完整形状及其外边界上的大块。余铜孔洞与分块数不能增加，重组后应为同一实际成铜。文件体积须小于同编码的未共享基线。

环路补偿必须沿用名义区的角色。固定端铜和截面保留原位，真实移动端孔按芯片刚体变换。在指定过渡区不能容纳相对位移时，可向运动侧借用长度并复核实际连接、原孔洞及工艺约束。


V115 优先适用。连续良率在独立后台进程中完成，进度条用于当前预演等前台任务，良率阶段写入运行信息，画布良率标签显示十档进度。概率低于当前良率级别或精度未分辨时显示“--%”。最终有效铜继续保留真实端孔和原有铜面孔洞，DRC 仍根据实际铜判定。


V114 含孔洞并联分支环路允许用户依次右键增加动区或通过对齐框/自由框手动框选动区，多割线同步切分后按支路隔离运动端与固定端；已有手动动区编辑的图形不受自动忽略或 `safe_vias` 丢孔影响，自动忽略必须满足完整输入盒内与邻网线距余量无违例（`margin >= -tol`）。

V113 实测输出支持边界精简、边缘优化与紧凑编码。四象限案例位于 `Jobs/SH22_四象限验证`，机台文件放入项目的 `RealDataAnalyse/Excel`。

## V112 四象限坐标

同一测量项目仅识别一个四象限数据根。理论坐标决定封装位置，分区原表偏移列决定芯片平移，独立保留实际坐标点和失败标记。对照表及筛选表不得进入生产姿态。

良率必须保留每个样本及其电连接、异网隔离和 DRC 结果。画布运动分区的叠加计算独立于统计帧。

V110 保连通组织失败时先恢复动区两端的有效铜面，再进行实际连接和 DRC 核验。不能形成有效连接的姿态仍保留为失效。连续良率使用原先的抽样和权重。如果仍有几何异常，运行信息须列出抽样姿态及各 DIE 的位置和角度。极端情况表仅在有效行、页码或源组合改变时重建，复用单元格时仍更新结果状态。

V109 安全停止完成时，封装几何和回执必须共同持久化。关掉客户端和后端再打开后，只计算未封存封装。CRC、SHA-256、工程身份及诊断层核对通过后才能发布。固定 RDL 公共区来自实际格点铜，拆分前后每包铜、孔洞和诊断语义一致。

V108 补线分区在姿态变换后仍须可用于布尔运算。自相交的辅助面以有效多边形重建。实际铜、原设定规则和样本权重继续用于联合核验，失败姿态计入对应的良率事件。良率任务失败后可以按同一输入重新计算。

V107 当前画面与位移表引用同一个已交付姿态。DRC 显隐只影响显示。切口规则同时参与当前重构、极端目录与连续良率；原始规则问题已修复时不计入当前姿态。连接失败、物理短接和禁布侵入保持不可忽略。逐姿态忽略按当前图纸、工艺与切口参数核对。

V98 工作线程按四步更新重构任务进度。先完成当前姿态与名义路线，再准备离散组合几何、联合核验极端、计算连续良率。重用名义图形及过渡的固定权重须保持几何与规则共用语义。工况表范围继续控制离散极端，连续良率仍使用输入的有界相关正态分布。实测模式继续关闭界面进度。

V97 DXF 导出可将完整圆周转换成圆形实体，默认开启。普通 DXF 和动静区附加图层共用；ABC 块及参考边框保留原线段。GDS/OAS 源图变更后，已存数字指纹的工程按未过滤源图重验图形与关联过孔，复用一致的图形编辑。整图缓存与逐姿态 DRC 忽略失效。

V97 实测压缩对全批次相对格点记录取交集，只创建一个公共 Cell。逐包或平铺均保持每位置一次引用；从公共集合移除的记录须写回真实位置。详见 [V97 使用说明](V97_使用说明.md)。

V96 实测「结果图纸压缩」默认开启，公共图形按实际内容和图层复用。固定 RDL 的复用必须以原 OAS 整数格点的几何等价为前提，不能补回变形或失败裁除的铜。「结果自动建Cell」开启时每个封装只建一层，公共图形从封装 Cell 直接引用。平铺压缩从 TopCell 引用公共图形。名义直出、阶段与最终输出遵循同一规则。参见 [V96 使用说明](V96_使用说明.md)。

V95 优先适用。连续良率根据选定级别划分有界联合正态的尾部，并对接近判定门限的概率分层追加姿态。按分层概率质量与置信界区分超限、低于门限及待确认。只有证据支持低于门限才按低概率降级，具体姿态的 DRC 不受概率显示影响。

V95 逐边界默认可拖到对应过孔中心；右键禁用位置限制后青色边界可沿连通源铜延伸到孔另一侧。源路由身份不变，路径两端允许保存有符号站点。全局跨孔设置退役，旧工程显式逐边界开关继续使用。

V94 重构失效概率优先适用。图形概率是该源铜及相关端孔的规则或电连接失效事件的并集，无须与动区裁剪结果重合。整包、图形和规则的估计均按输入均值、标准差和 XY 相关性建立有界联合正态，以实际姿态重构与核验；极端行保持当前姿态的二值结论。尾部通过重要性补样估算，随机样本未命中显示「未检出」，正小概率保留科学计数法。

V94 逐边界过孔位置限制存于 `reconstruction_via_crossing_overrides`，缺省继承全局允许边界跨过孔。放行边界画青色。除共同实体边界的分支成员外，不更改其他端点。规则、连通与相序检查均保留。

V93 界面行为继续适用。右键保持当前选中类型与对象。重构零位按已核验的离散组合给动区着色，标签使用对应正态模型抽样得到的单值失效概率估计。内部概率区间仅用于自动忽略与低亮判定。宽度分析与重构预演互斥，旧工程同时启用时优先恢复重构预演。详见 [V93 使用说明](V93_使用说明.md)。

V92 图层导出、命名、跨孔与良率规则优先于下文所引用的历史行为。导出采用工程中的 `layer_exports`，不受图层显隐或分析范围影响。当前姿态和名义动静区分别输出，未勾选的图纸层两者均不写入。文字名称只给已有连通组命名。重构极端目录仍按所选组合检查，生产良率另按实际有界正态分布联合抽样并给出置信区间。实测任务只对指定姿态调用同一规则检查。

V91 让 `python -m die_shift_studio` 命令行入口与 GUI 共用调试授权开关：`DSA_DEBUG` 或 `DIESHIFT_SKIP_LICENSE` 为真时跳过离线 `.lic`，否则仍执行原有签名授权检查。V90 的重构预演、DXF 输出和 DRC 切口合同不变。

V90 在 V87 逐网络工艺之上增加三项可保存设置：重构预演的「补线区按尺寸DRC修整」（默认开启；关闭后补线不再为线宽/线距/内角裁剪铜皮，但短路、包围量、封装边缘和禁布区仍是硬约束，DRC 报告照常）；DXF 输出的「修复接近180°的折线」（默认开启，阈值 1°，最大 45°，普通与动静区输出共用）；DRC 的「切口位置 / 切口间距」类别及直边、补线区两项阈值（默认 20/40 μm，0 关闭对应项）。图形右键的逐图形线宽线距入口已删除，逐网络规则是唯一工艺入口。

详细实现与公式见[AI交接](AI_HANDOFF.md)，操作见[V92 使用说明](V92_使用说明.md)。最新用户要求优先；历史版本合同在对应tag查阅。本文件不继续叠加已废弃版本的描述。

V87 在名义铜连接上记录逐网络规则。默认关闭，选择空白后编辑一项应清除所有网络对此项的覆盖。不同网络的间距由两者较大值约束。芯片距离、板边距和其他工艺始终全局。DXF 路径由 KLayout 读入 OAS，再走同一导入、保存和分析流程。缺失 KLayout 时禁用依赖原生检查的功能，GDS/OAS 仍可查看。手动 KLayout 位置保存在本机设置。正吸附距离是节点捕获和释放的阈值。

V86 的 Windows 启动脚本优先查找 EXE。进入源码路径且 `DSA_DEBUG=1` 时在当前控制台运行 Python 并返回退出码。KLayout 离线预检仍可选择 Python 模块或已安装桌面版，EXE 仍按原签名许可证流程启动。

V85 打包后的程序只在 `Jobs/` 自动生成 `SH22` 示例，其余 GD55/GD55_1119/XD46/XJ88 案例仅随源码包提供；手动拖动或框选边界可贴近至与实际过孔相切（自动动区仍从孔盘外缘开始）；型变失败时仅动区以红色虚线标识，随动铜按所属 DIE 偏移、固定铜保持原位。XJ88_GDM32311 的 `(5,-800)`、`(408,-398)` 整块静止已逐姿态验收。

V84 随源码包公开 `Jobs/XD46_SC9211` 与 `Jobs/XD46_SC58512` 案例；双侧多过孔聚类与无固定端孔线路采用中间单连接段重构；已忽略图形手动框选仅在框选位置生成动区；重构良率在独立后台线程异步执行并支持即时中断重算（未完成时保持「计算中…」）；单图形与单线失效概率统一按正态分布无条件细胞概率计算，与展示组合条数无关；单芯片三轴有效时极端组合覆盖全部 `2^3 = 8` 个角点；任意新生成的两动区间间隔均拆分为独立的无毛刺连通区段并支持单独点选。

V83 连接固定过孔的固定 RDL 在极限工况保持静止；左右键可单独选中靠近固定/运动过孔的端点子区域（重复左键同点可循环切换整块图形）并强制设置随动/静止；未打包源码运行时跳过授权校验，独立 EXE 不依赖同目录 `.bat`；`LicenseManager` 支持按月限时授权（默认 `0` 无期限）；动区间右键菜单在「静止不动」下方按芯片顺序提供「跟随DIE1/2…移动」（ABC DXF 归 `_A`）并将三项通用策略移入「特殊随动跟随」子菜单，超长菜单支持自动缩小和滚轮滚动；修复多分支图形在分支+主干创建动区后其余分支无法继续添加或框选的问题。

V82 在「工艺 → 系统偏差与相关性」新增正态分布标准差参数（`sigma_x_um=3.0`、`sigma_y_um=3.0`、`sigma_angle_deg=0.02`，支持全局与「逐 DIE 标准差」，均值默认 `0`），所有概率分布、良率与叠加计算统一使用该标准差而非 `bounds / target_nsigma`；`LicenseManager` 的默认工作、密钥与签发目录均位于 `.exe` 同目录；重构预演将「两侧运动的动区生成数量」更名为「两侧运动动区数量」，并在切换动区数量、多端过孔簇与分叉窄缝场景下保持中间刚性铜段可选及最近端孔约束单动区。

V81 保持 Windows Machine ID 算法。两个用户程序在 GUI 和 CLI 启动时使用同一内置公钥和软件目录的 `.lic`。原用户目录许可保留作为回退。管理员独立构建、生成并保管私钥，正式构建只读取公钥。


「设置 → 通用 → 界面缩放级别」为 10%–300% 的离散选项，步长 10%，即时调整 Qt 逻辑像素。保存工程时记录，旧工程缺省 100%。缩放不触发工程计算或使结果缓存失效。

「静止不动」为动区间随动菜单和全局下拉框的首项，固定在名义图纸坐标。其填充深于「跟随幅度小的一侧」，灰色菱形点阵限制在实际可见铜内。动静区 DXF 将静止区的源轮廓及补偿后对应轮廓归到 `_B`。电连接补偿须保留指定静止铜。右键菜单仅显示信息的行使用灰底且不可操作。

串联路径依据实际端点和相邻刚性段的随动策略，先确定同动边界，再由确实需要型变的动区均分端到端差量。共同框选的不同线路联动预览移动边界，拆分后各自编辑。关闭自动计算时，草稿合并只更新当前编辑，正式几何在手动计算时更新。

选框沿相同路径的多次穿越分别求名义区间，分支分区在姿态合并前核验非名义接触。真正共用的结点保留，新增同网接触是硬失败且保留实际位置。锁定的刚性段允许选中，端点约束决定其运动。动静区 DXF 只输出实体外轮廓和孔洞轮廓，无效分区不改变这些轮廓的 ABC 归类。

DXF 在同一源边上恢复浮点舍入造成的遗漏接缝，区段归属依据名义材料分区。锚点只绑定一段刚性铜。未能正常执行的重构编辑回撤至操作前的设置及可用画面，冲突和异常原因写入运行信息。

手动框选按操作顺序建立名义动区，重叠手动区域可合并，原自动动区与选框冲突时由手动范围接管。一个源图形的两个方向追溯同一物理铜段时，共用一次有效框选分区。关闭自动计算只显示草稿及随动策略标记，「重构计算」正式应用，切换姿态时选择按名义锚点定位当前铜。

动区间填充以图层颜色为基准。跟随幅度小侧稍深、跟随幅度大侧稍浅、两侧平均沿用基色，动区本身继续按 DRC 着色。名义 DXF 动区间归到 `_A`，仅小侧为零或两侧均静止且使用平均时归到 `_B`。

图形客户端默认平铺实测封装。勾选「结果自动建Cell」保留逐封装层级。平铺模式保持原放置、图层、检查回执、检查点及原子发布。模板图纸保留单独 Cell。继续任务和计划使用原输出方式。「忽略测量失败」新项目默认勾选，现有设置按保存的值恢复。

V68 实测生产的「忽略阈值」「忽略DRC」均默认关闭，分别按完整封装内全部 DIE 的绝对位移和绝对转角严格比较。原图直出优先。忽略普通 DRC 仍按实测姿态重构并校验连通、异网隔离和禁布区。信息读取页的栏目开关仅调整可见性，列映射仍参与导入。任务恢复以原配置、实例归属和已验证提交回执为准，FAIL 数与进度和作业回执同步持久化。

V67 RealDataAnalyse 进度条常驻显示开始时间和总耗时，运行期间每秒刷新，结束后保留最终时间。批量封装与计划任务继续使用整次运行的完成数。

V67 工程兼容要求。旧工程保留已显式设置的 DRC、动画、边界角度及 JOIN。补偿和吸附按默认值迁移，补偿仅影响输出；DRC 忽略仅改变匹配姿态的问题呈现与通过状态，不跳过检查或连接门禁。具体操作见 [V67 使用说明](V67_使用说明.md)。

## 输入与归属

只从GDS/OAS导入；用户指定封装边框、芯片边框、运动/固定RDL、运动/固定过孔、禁布区及不参与层，并手工排序。显隐与层色仅影响显示。修复/合并可恢复图形，单点有宽PATH转圆，零宽PATH忽略并警告，不可识别形状以随层显隐的枚红虚线标记并跳过。

「一并导出」层按名义几何处理，作为标准 DXF 实体附入动静区文件，并进入实测 GDS 和 OAS。两种输出均使用保存的图层补偿。DXF 一并导出不受显隐或分析范围筛选。补偿列允许原位拖选和输入。切换用途时运动与固定 RDL 补偿为 +1.500 μm，其余为 0.000 μm。旧工程值保留。

连接按层序和几何相交追溯，非金属层不参与。局部空白纯过孔层可以补连至最近RDL，不越过真实金属或中间RDL。先追溯运动侧连到的真实端口。缺少进一步运动侧端口时，完全位于单颗 DIE 内的运动过孔可定义本地归属，固定 RDL 的远端不覆盖这项证据。芯片外扇出仍随真实所属 DIE 运动。跨 DIE 网络只根据运动侧的芯片归属识别。

Q编辑作用于源绑定工程节点；源GDS只读。芯片/封装边框不参与选择；Shift追加、Ctrl扣除，Esc清空，右键选集菜单。滚轮在画布缩放、在表格滚行，不改变输入控件；M手动DIE模式普通滚轮旋转、Ctrl滚轮缩放。F复原视野，右键拖框缩放，普通右键不再移动中心。

Delete 将选中图形记录为工程删除，使用源索引与轮廓指纹，显示、连接、分析和输出共用过滤后的几何。关闭重构自动计算时叠加待算标记。U 和 Shift+U 分别撤销和重做界面编辑，不改变工艺及选项。历史按工程保留，默认 10 步，可随缓存清除。

## 工艺与概率

长度μm，角度输入°、内部rad。运动/固定线宽、线距、包围量分别设置，默认15μm；新增图形距边框默认10μm，是独立参数。DRC共用带符号“尺寸容差”，默认+0.1μm，正值放宽，负值收紧；同时应用于包围量、机械净距和图形边距；不改变偏移分布。

最短边长、最小铜图形内角和尺寸容差位于「工艺 → 其他」。各类 DRC 的检查、显示及标记样式仍在「设置 → DRC」。

单边幅度为硬最大范围；支持逐DIE和实际旋转中心。有限良率级别k用母尺度B/k，分布在硬输入范围内截断；0用最近有限尺度且不做级别筛选；∞当前接触为二值，联合良率仍用最近有限尺度。活动轴取0、均值±B，零幅度轴固定0；完整目录保留全部混合进制组合；重点/全部选择控制实际计算范围，过滤无问题仅控制显示，不改变范围。重点包含首行零位，只计算选中组合；全部才合成全范围。

宽度与动区事件概率只有在上界已证低于2Φ(−k)时才低亮/灰显；未知不能当安全。当前整层DRC始终按实际姿态二值判定，不按概率隐藏违规。实体概率含过孔面积；极端足迹同时显示离散实体与覆盖概率。避让空间表示满足偏移补偿的线距需求，随源层显隐，图例在图外。

APD 输出使用避让空间当前范围、姿态及目标良率。以格内需求的保守上界向上分档，固定 RDL 各层独立处理，重叠处按最大需求。全封装范围用原工艺线距填充非运动区域。同名 Region 的线距值与版图坐标分别由 DCFX 和 SKILL 承载。

## 评估、宽度和重构

「允许运动孔盘随动」默认关闭。关闭时自动划分、框选和拖动均使用直线截面，已有运动端圆点沿所属路径迁移到最近可用截面。开启时仅实际相连的运动过孔侧允许转为整孔盘圆点。

未有有效评估时，分析开关先排队完成方案评估及全极端目录。已有结果在参数变动时保留，过期任务不得覆盖新上下文。安全盒中任意组合安全需要独立验证，有限网格不能冒称连续穷尽。

宽度分析仅保留刚性孔盘、完全不涉及运动孔的固定铜、边框和禁布区作为障碍；名义贯穿线路提供需求。相邻孔两两比较，孔盘不可收窄，不把无穿线处当通道。原宽足够/需收窄/最小宽仍不足为绿黄红；第一档默认隐藏。封装壁用独立边距，禁布壁允许共边。标签自动避让、视野外箭头贴近最近边缘，概率行可隐藏。两项良率为全修正未忽略红黄、不修正全部；重点模式按选中组合的代表单元概率质量归一化；全部模式按完整输入联合事件计算，默认完整有限网格。忽略集合改变不等于失效独立。

重构默认直线连接，另有一阶、二阶、圆弧。动区绑定原图，所有姿态共用。分叉需覆盖运动—固定连接路径；拖动可跨分叉，候选域相接或重叠则合并并重新取外边界。两端控制柄均为蓝色。边界角度默认重构区优先，另有垂直/两侧平均；拖动实时反馈，完整原生检查异步补齐。手动旋转是源坐标绝对方向，下滚逆时针、上滚顺时针，右键撤销。

圆点只允许实际相连的对应端孔，须拖过触发余量（默认5μm），无关孔不吸附；普通末端先限位。新增动区必须包含点击映射回原图的位置，不能默默换到另一处。删除合并区删除其全部路径身份，删完自动忽略；添加恢复，取消忽略无动区时重建。

A 填充按实际动区核验判级。连线失败为红，连通且有 DRC 违例为黄，通过为绿，待核验为浅灰。首行按当前组合目录汇总最严重结果。两侧独立违规仍纳入全局规则和良率。画布用最终替换铜绘制底图，A 区作为着色叠层。

忽略铜默认整块静止；右键可选择整块随动并用浅紫色区分。随动时全部所连DIE必须给出同一刚体变换；不同变换不可将整块随动伪装成分支随动，保留源图并明确失败。移动/固定过孔的包围量仍检查。自动忽略须充分包围证明。不能将几何有效/已识别连接当成工艺通过；无解须标记，不能输出伪造连接。

## 工程与导出

schema5向前兼容，新字段缺失用默认值，旧显式参数保留。修复补块已彻底退役，旧相关设置忽略。工程可将已完成评估、当前图形和统计保存至自定义 `.dsresults` 侧车；纯数据编码，不执行pickle。绑定软件发布版本、GDS、节点、参数与图层配置，校验不符只丢结果。未完成任务及已修改参数下的旧评估不能作为当前完成快照。

Windows 的两个启动入口和统一打包脚本位于根目录。启动脚本优先运行同目录或 dist 内的 EXE；无 EXE 时才查找源码和现有 Python。正式Release只有源码和SHA，无EXE/图片/私人运行产物；明确授权的GD55图纸、工程、合成Excel与RealDataAnalyse同包。不锁定Python/依赖版本，不联网补装，缺失KLayout模块可调用已安装桌面KLayout。

普通 DXF 输出当前完成几何。动静区 DXF 输出名义零位。PKG_REF 和 DIE_REF 各保留完整闭合边框。固定 RDL 按 _A 运动侧、_B 固定侧、_C 动区输出。同一源图形在同一输出层的轮廓放入一个 CAD 块，块内实体均赋予该块对应的 ABC 图层；默认保留开放分段，勾选「动静区自动JOIN」时合并块内首尾相接的多段线（闭合环输出闭合多段线）。只输出真实外缘和孔洞边缘，共享坐标精确一致，完全或局部重叠的边仅保留一份。临时文件回读核验后才替换目标。GDS/OAS、普通 DXF、动静区 DXF 导出与工程保存/重开必须反映用户的节点编辑和图形删除，且不得修改原 GDS/OAS 文件。

## 开发验收

算法、画布、图内详情、工程、缓存必须共用几何与参数。单源编辑复用其他源的型变，仍复核实际邻网。Qt在主线程；几何线程有界并支持合作取消，发布结果检查版本。改动有独立期望测试；完整离散因子与全帧原生规则对照，真实图纸/Windows/工厂GPU证据分开记录。详细提交发布规则在[Agent.md](../Agent.md)。

## 实测IPC与输入过滤

最小图形面积默认0.5μm²，严格小于阈值的实体移除、小孔洞填去。原图只读；保存工程转换回未过滤源索引，显示/计算/导出共用过滤后的几何。支持GDS/OAS格式自动识别。自动动区优先等宽候选，在风险优先后比较宽度变化及长度；拖动采用按下点的相对弧长，不能让倾斜边界的点击偏置造成死区。修复补块标签与代码不恢复。

实测输出默认关闭且不随工程自动开启。允许无工程启用；已有工程先保存并加载连接快照，不先做方案评估或良率，首条姿态命令才准备路径。只开放本地认证IPC，命令、错误、任务状态见[独立接口文档](MEASURED_OUTPUT_API.md)。单姿态显示实际铜并允许GDS导出；批量检查每个指定姿态完整实际铜DRC与连接，跳过画布、无关统计与良率，复用共用动区，使用有界外层线程、内层串行，流式写同一OAS并复用几何Cell。TopCell位置以封装边框左下角为基准。输出目录/资源上限保存，服务开启状态不保存。

## V44 联合客户端与恢复

RealDataAnalyse独立目录/Qt界面/启动BAT/构建BAT，同包同版本发布。根BUILD一次生成两个相邻EXE；冻结客户端只启动自身目录Die_Shift_Analyze.exe，源码客户端只启动父目录main.py。Excel默认.xlsx每DIE一文件，按文本封装ID关联，必填/重复/缺DIE/公式/坐标冲突拒绝；模板列名可映射，中心成对可选，μm/度不猜测。GD55图纸、相对路径工程及合成偏移Excel为本轮明确授权的随包案例。

SQLite持久任务、输入哈希及行号、回执与事件；有界文件解析和批量提交，GUI主线程只展示分页。正常输出不allow_failed，整批数量/CRC/身份一致才原子提交。故障恢复以冻结工程身份和client_id归属约束；未提交批次完整重放，绝不按已算计数跳过丢失几何。PID创建时间确认退出后才重启相邻软件；仍活着的无响应服务不强杀或启动第二份。停止、不可恢复原因与未提交项留档。

V65「忽略阈值」默认关闭，关闭时禁用 X、Y、旋转三个输入，数值统一三位小数。框选状态与参数分别保存。实测进度在整次运行中按封装计数，重试不清零或重复累加，最终 OAS 原子替换成功后填满。计划主进度按已完成计划数计。实时命令页可见时开启显示队列与定时刷新，隐藏期间只写轮转日志。

V66 工艺菜单全部栏目默认展开，避让空间默认输出间隔为 100 μm。关闭自动计算时，删除与撤销删除图形同样暂存并保持画布特殊标记，待点击「重构计算」时按顺序统一应用。实测模式复用每线程模型与名义静态几何缓存、提升多进程 CPU 利用率，并对零平移零旋转 DIE 跳过对应静止重构位置（带异网碰撞回退保护）。

## V44最终电连接门禁

重构最终铜应保持来源组件/孔洞拓扑、真实过孔正面积连接并避免异网接触。尽量保留线宽/线距；无足够规则空间时允许局部收窄/异形连通补偿并标记尺寸违规。固定障碍或不可移动端孔导致不可行时必须拒绝新姿态输出、保留上一个已完成结果，不得伪称100%可布通。GUI、IPC、缓存、过滤及良率引用同一补偿后几何。

## V45界面与按需计算

主页面仅结果图形/结果分析，下方仅极端情况/信息；信息只留当前芯片状态。报告及其代码、宽度/重构专用表、图层随动/逐芯片结果表、层数量列退役。工程/进度/取消/运行信息在主结果页签右侧同行；无重复品牌行。图纸路径为只读单行可复制输入框。

工艺各组可折叠，DRC在工艺内；图形距边框在运动线距后。方案说明/快捷键在设置→通用。手动偏移按钮在过滤开关右侧，弹窗支持全部DIE的XY/角度/旋转中心、预览/复原，沿用渐变/缓存。

方案评估建立连接与完整懒目录，按重点/全部选择核验预演规则，不把未选组合标成已检查。三方案空间初筛、连续安全内盒、全输入无接触模型概率与统计图均待主动进入结果分析才计算；完成后复用，切换工程取消过期分析。宽度/重构图内必要良率不因删除专用表而被停算。

显示接触位置是唯一当前整层DRC开关，覆盖实际运动/固定RDL尺寸、异网间距、孔盘包围、封装边距和禁布区，重构后用替换铜。名义/极端/手动/实测交互统一；每个连通违规见证一个表格行和画布定位，隐藏层只隐藏图上相应标记。拖动异步检查未完成时不保留旧姿态的违规坐标。A自身概率着色不等于全层DRC。

重构开启时运动RDL临时#aaffff、alpha .30，关闭恢复保存样式；整块随动忽略铜浅紫alpha .20。当前DRC复用经逐坐标证明的同一刚体变换，非刚体用实际铜；零位缓存须包含尺寸容差/最小角度。滚轮旋转立即更新真实边界和背景，不等待鼠标移动。

实测资源max_memory_mb/max_threads默认0自动；内存取当前可用量35%，显式预算也受可用量约束。实测开关即栏目标题，移除重复“本地IPC”说明。交互预览检查整层DRC，批量保留完整实际铜DRC目录，跳过画布显示与无关概率计算，详见接口文档。

## V46 客户端项目入口

RealDataAnalyse以Jobs内每项目独立文件夹为基础；选择文件夹自动读取工程、Excel及该项目的相对路径设置，并联动空闲的预演软件打开对应工程。任务、OAS、Excel副本和日志留在项目内，IPC认证入口仍为本机私有信息。旧任务绑定原路径和工程身份，迁移后新建任务。Excel勾选表与可编辑列映射表是唯一批量输入入口，变更选择后不能继续使用不一致任务；随包案例仅位于Jobs/GD55。信息输出缺省隐藏，进度始终在窗口底部，以真实阶段/任务回执给出连续填充及居中文字。

新建工程时创建项目根目录的主程序Cache，以及 `RealDataAnalyse/` 下的Excel、Template、Tasks、Output、Cache、logs和固定子目录。客户端自动发现Excel和唯一模板；新任务和计划的记录、诊断、日志、快照和结果写入该目录。旧任务可按原记录和输出路径继续。普通任务成功提交OAS后弹窗显示路径，计划任务由队列表格报告完成。
## V46修订

工艺与设置共用折叠控件。点击重构边界优先于残留框选模式/工具栏平移，原手工区间不能跳过后设区域框。Jobs按项目文件夹组织，保存复制源图并使用相对路径，Cache保存结果和运行缓存；旧平铺工程可读并在保存时迁移，旧文件保留。复杂多孔网络优先比较经全输入盒包围/空间证明的整体静止和随动，手工强制区优先。阶段OAS独立有效、原子替换，取消保留阶段、最终文件只在完整成功时替换。

V46客户端最新界面指令：删除工程、任务记录和最终OAS三行输入；仅选择项目文件夹，工程自动推断，任务和输出使用该项目内默认路径。手动IPC模板仍自动填充对应路径，正常工作流无需用户输入。

V46客户端追加：无文字信息checkbox位于进度条左侧；DIE数量/线程/内存/重试/超时置于连接与工程底部。列映射标题的checkbox默认共用；取消后按Excel行切换独立的工作表/表头/列名映射，切回共用保留各文件配置，保存到项目并进入任务身份核对。

## V46计算范围

重点组合（含零位）同时限定原铜DRC、宽度首行汇总/两项模型良率、重构线路/DRC/颜色/筛选/重构良率。条件良率标题明确“重点组合”，不外推到未选组合。全部范围保留全输入有限网格/联合积分算法与精度说明。当前单个姿态（含手动偏移）仍作实际几何检查。范围入缓存和工程身份，切换自动更新并拒绝旧代次结果；旧工程的extreme_view.mode继续有效。

## V47增量合同

实测输出允许无工程启用；忙时开关置灰排队，任务结束自动应用。有工程先保存，未打开则等IPC。启动/切换仅加载工程与连接快照，不执行方案评估、结果恢复自动分析、整包良率或无关叠加；按指令构建路径并求解指定姿态。快速铜仍校验电连接/拓扑/隔离/禁布区；V49每个指定姿态完整检查尺寸DRC并提供全部问题目录；不计算其他姿态或良率。

重点组合覆盖任意两颗活动DIE完整局部状态的全部交叉（含零位、靠近/远离及反向旋转）；三轴锁定DIE不动。三颗各27状态时采用GF(27)配对覆盖729行，完整目录仍19683行。重点概率在所选代表单元内归一化。

同属运动端的孔盘自动规划优先共同主干，手工仍可跨叉。重合固定端不能虚构无法拖回的极短路径，但固定端真实连接及包围量必须保留。禁布区允许共边、拒绝正面积侵入，不能因隐藏图层或IPC快速路径跳过。图层表高度保存到工程，旧工程用300像素。

## V48 客户端调度与项目输出

按V48说明执行不可变配置计划，顺序跨项目/内部并行，持久状态/百分比/时刻和颜色警示。实例绑定工程与实例ID，不自动接管其他窗口；已完成项不重复。实时命令展示有界并保留轮转完整日志；表格可拖动高度、只有行标题编号、记录自动刷新并显示各DIE偏移；默认任务等待无限但连接有界。成功后Output仅最终OAS，暂存/锁/旧结果在Cache，旧目标保护和发布中断恢复必须验证。

## V49当前新增约束

以[V49使用说明](V49_使用说明.md)为准：测量、尺寸容差统一、两表分页行号及规则配色、严格旋转框、失败局部诊断、实际候选严重度、平行排线共用截面、完整实测DRC目录/ERROR矩形、子格点碎片删除。显式部分输出保留失败事实，不得把断连部分结果标为完整电连接通过。

## V50当前合同

以[V50说明](V50_使用说明.md)为准。关闭自动重构计算时仅暂存修改，显式按钮一次应用。当前姿态GDS/OAS出口使用同一完成帧、真实芯片边框、旋转ERROR四角；不替代零位ABC出口。DRC类别检查关闭不计算不统计，显示关闭仅过滤表格/画布；电连接完整性仍是制造输出前提。分叉由实体端孔赋刚体归属，包围量掩膜的数值碎片不能吞掉独立切口。每个失败动区局部标记；换项目清除全部旧控制柄与绘制缓存。K标尺只在第二次单击提交，按当前完成几何吸附。

V51：[当前使用说明](V51_使用说明.md)。方向键仅在版图画布内平移，K 标尺与中键平移共存。手工框选的直线边界优先，草稿与已核验铜分开；旧工程布尔筛选迁移到三态筛选。

## V54 外轮廓与分叉

最小内角按最终合并铜形的外环检查，配合整图 DRC 显示同样的实际角度。动区内部界面及孔洞不参与此项。名义归属接缝给独立刚体分支提供固定端。分叉连接使用完整材料截面，经过裁剪的短控制柄只负责交互。逐孔确认正面积接触并保留名义端孔分组；任何补偿仍走原拓扑与异网隔离检查。


## V55 动区、固定过孔与零位行

固定过孔端保留材料截面和独立拖动，旧整孔盘端点转换为孔盘前的有效截面。运动端仅绑定本路径的实际运动孔。名义固定侧等势区域没有运动过渡，无需绘制动区。相邻不同网的同向直段在满足等宽和长度约束时共用轴向截面。框选明确声明自由或符合边界角度，两个模式分别持久化。删除全部动区仅作用到被选铜形，旧框覆盖同一源的部分不自动恢复。

联动固定过孔只沿名义金属连接追踪至整块随动的固定 RDL。「全局随动」作用于全部关联固定孔。「全局静止」使固定过孔保持原位，已保存的逐孔随动设置在切回「分别处理」后恢复。多个不同刚体要求作用到同一个实体孔时，输出明确的连接冲突。实际位置参与电连接、DRC、画布及当前姿态输出。

零位表格行按当前生效的极端、重点、全部组合范围排序汇总，跨页、有问题筛选不改变计算范围。存在连接失败优先红色，其次 DRC 黄色，完整通过为绿色。计算中存在未知且没有已证问题时保持待核验。

## V56 交互反馈、弹窗与随包案例

## V57 随动、低概率低亮、忽略清区与层叠选中列

整块随动图形失联诊断必须标注在实际移动后位置；离散极端扫描与单态预演同样遵循固定过孔联动模式。宽铜面相邻窄刚体条自动合并为单个动区，且姿态斜切受跨度/切口高度约束、禁止不同成员切口在铜内交叉。重构预演极端工况概率低于良率门限 `2Φ(-k)` 时，动区填充与 DRC 标记采用低亮虚线样式区分。被忽略的固定 RDL 图形自动删除其上全部动区。关闭自动计算时对同一图形的多步操作须以分类高亮与文字标签给出明确反馈。层叠显示表新增「选中」列（默认仅固定 RDL 勾选），仅勾选层可被鼠标点选或框选。

## V59 双运动端孔与孔盘保护

- 两个运动过孔直接落在同一块固定 RDL 上且没有固定过孔时，默认每个端孔对应一个可编辑动区。同一 DIE 的两端随同一刚体移动。删除一个动区后，另一侧保持原名义切口，并用两个真实端孔的相对位姿完成型变。手工删除、撤销和位置沿用已有工程字段。
- 保留源孔盘和工艺要求的包围量。先排除异网实体接触、禁止布线与拓扑变化，在可行铜形中优先保留孔盘；连接完成后才允许局部扩宽、修整内角。尺寸不足及硬失联仍进入最终铜的检查。
- 界面与实测批量共享连接核验。严格制造输出需要有效的电连接，显式允许省略失败区的实测批量输出相应 ERROR 或 ERROR2 区域。只在实际任务进行时显示左下角后台进度，结束信息保留在运行日志。

V58生产导入合同：Excel直接子目录数为DIE数，目录名为芯片名，每颗芯片可合并多个CSV/XLSX，共用工程冻结的名义芯片中心。相同行列号按理论中心推导的封装锚点配对。以实际全局中心定位芯片，默认毫米输入、微米模型、角度为度。失败测量封装需显式计数，重复、缺失与歧义拒绝，兼容旧式封装ID导入。线程和内存默认0自动，结束后进度保留时间；普通/严重诊断分别用ERROR/ERROR2的最小外包方向Polygon，FAIL与结构性连接失败关联。无效几何与文件失败保留旧目标。

V60生产导入：按跨位置理论中心证据推断各目录对应的图纸芯片。芯片目录名及旧 `die_order` 配置仅用于标识或警告。只采用可验证的实测中心与角度。可派生的偏移补齐，同姿态重复去重，孤立坏行和无法可靠定位的封装隔离，其他封装继续。全部警告持久保存，整批对应关系不明确、源文件变化、无完整封装或磁盘故障保留原任务。

V62 默认框选边界遵循边界角度，显式保存的自由框继续有效。设置中 DRC 栏目同时管理类别和接触标记。固定过孔菜单隐藏增加动区，运动过孔通过连接追溯到固定 RDL。首次保存工程时建立 RealDataAnalyse 工作区。

V63 实测阈值默认关闭。封装内全 DIE 的绝对位移和角度严格小于对应阈值时按名义位置共用一个完整封装 Cell。正常重构仍检查实际铜；直出回执单列，不视为实测 DRC 通过。项目打开自动发现工作区 Excel 内未排除的测量表，支持解压外层目录。

V68 生产导入的「忽略测量失败」勾选时跳过有芯片测量失败的封装。默认不勾选时，失败行使用理论中心加所填 X/Y 偏移及转角。成功行继续使用实际中心。有可用成功记录时优先采用。缺少有效数值的封装仍隔离并记录。旧任务和计划继续使用原导入规则。
