# 已知边界与后续重点

## V184 DieShiftAnalyze & RealDataAnalyse 多实例并行剩余 3 处并发问题定向修复

本版本闭环修复了 V183 后排查出的 3 处多工作区并发遗留问题：`oas_stream.py` 与 `oas_fixed_copper.py` 线程池现严格遵循 `effective_resource_quota().max_threads`；`instances.py` 死 PID 清理已完整覆盖 `endpoint-project-*.json`、`endpoint-plan-*.json` 与 `endpoint-<pid>(-*)?.json`；独立 CLI `--workers`/`--memory-mb` 在启动子进程与 `session.prepare` 之前即完成配额注入与 `output.configure` 转发。说明：在独立外部后端（如旧版 `DieWarpStudio`）若拒绝未携带 `output_directory` 的前置 `output.configure`，`instances.py` 会安全降级依赖启动时注入的 `PLP_WF_*` 环境变量并在 `Runner.batch()` 阶段补发完整 `output.configure`。本轮新增 `tests/test_v184.py`（5 项专项回归），全部关联回归套件、`bash -n BUILD_LINUX.sh` 与 `tools/check_contribution.py` 均验证通过。

## V183 DieShiftAnalyze & RealDataAnalyse 多实例并行防冲突与资源配额上限适配

在 `DieShiftWorkbench` V40 多工作区并行运行时，建议由工作台向每个 `RealDataAnalyse` 实例传入 `RDA_DISABLE_GLOBAL_QUEUE=1`（或 `--no-global-queue` / 启动 JSON `"no_global_queue": true`），并统一通过 `PLP_WF_WORKERS` / `PLP_WF_MEMORY_LIMIT_GB`（或启动 JSON `workers` / `memory_mb`）分配单实例资源配额；如需保留工作区内排队而非全局排队，可传入按工作区隔离的 `RDA_QUEUE_LOCK_DIR`。当外部环境显式设置了 `OMP_NUM_THREADS` / `OPENBLAS_NUM_THREADS` / `MKL_NUM_THREADS` / `NUMEXPR_NUM_THREADS` 时，内部 `spawn` 工作进程会尊重外层显式覆盖，未设置时默认固定为 `1`。独立非工作台启动时（未设 `DIE_SHIFT_WORKBENCH=1` 与 `RDA_DISABLE_GLOBAL_QUEUE=1`），原有机器级排队、`QSettings` 记忆与单实例资源策略 100% 保持不变。说明：回归自查时确认 `tests/test_v59.py:test_crashed_lane_retries_only_unreturned_pose_results` 存在既有 mock 参数签名不匹配（V182 基线即如此，与 V183 无关）。本轮新增 `tests/test_v183.py`（9 项含全部 13 项独立审计回归），全部关联回归套件、`bash -n BUILD_LINUX.sh` 与 `tools/check_contribution.py` 均验证通过；Windows 10 Onefile PyInstaller 实机多实例并发压测与 `DieShiftWorkbench` V40 联调观感待 CI 及用户侧确认。

## V182 DieShiftAnalyze 层叠用途全项多层合并与复杂多对多拓扑手动框选动区保真

多层堆叠合并中，同类过孔层仅在相邻 RDL 平面之间合并，跨越中间 `运动RDL` 的上下过孔仍保持独立堆叠层级；多个 `芯片边框` 层的完全相同轮廓自动去重，若两层芯片边框存在真实部分面积重叠仍严格报错提示修正图纸；多个 `封装边框` 层合并后允许为连续或分块 `MultiPolygon`，要求所有芯片均完全位于合并后的封装边框内。在复杂多对多带孔拓扑中，若用户绘制的手动选框本身包住孤立内部小孔洞或未切断运动-固定连通路径，系统仍会按既有严格规则拒绝静默吞洞并标记诊断；当两条用户手动选框存在真实几何冲突时，算法优先保持首条精确选框不动，仅对冲突选框按 `2%～10%` 最小单侧局部微调。说明：回归自查时确认 `tests/test_v114_branch_and_yield.py` 的 `test_sh22_shrinking_bounds_to_3_5_preserves_partition_and_geometry`（`('2/0', 7)` 48 vs 47）为 V181 基线既有行为（A/B 对照 `HEAD` 完全一致），未在本轮越界改写 `paired_vias` 既有合同。本轮新增 `tests/test_v182.py`（21 项含全部两轮 17 项审计回归与 `XD46_SC9211` 真图验算），关联回归套件与 `tools/check_contribution.py` 均在 Linux `QT_QPA_PLATFORM=offscreen` 验证通过；Windows 实机交互框选与层叠表操作观感待 CI 及用户侧确认。

## V181 RealDataAnalyse 无 TransInfo 多 Partition 仅统计良率与失效分布模式

当量测目录无 `TransInfo.txt` 且仅含多个 `Partition*` 目录时，因缺少全局大板坐标换算与旋转参数，系统默认仅做逐象限、逐封装计算以输出良率报表（Excel）、芯片失效检查 TXT Map、实时/最终状态 Map 截图及方案二补偿表，**严禁输出正式 `.oas`/`.gds` 生产图纸**；待补齐 `TransInfo.txt` 后重新载入工程即可自动切换回标准四象限正式出图流程。若目录中同时存在机台导出的分象限 TXT Map，导入会优先采用其 `@@@` 边框掩膜判定有效封装位；否则按跨象限有效位合并推断（对称多象限在 `SH22_四象限验证` 上达到 100% 精确匹配，若仅勾选单一象限且无 TXT Map，全零失败空位与实测失败位在几何上不可区分，将按空位处理以免误算假良率）。本轮新增 `tests/test_v181.py`（11 项含全部 13 项独立审计闭环回归），全部 RealDataAnalyse 关联回归套件与 `tools/check_contribution.py` 均通过；Windows 实机弹窗交互观感待 CI 与用户侧确认。

## V180 RealDataAnalyse 大板输出图纸深度压缩与 Cell 复用升级

「姿态量化分桶（Cell 复用）」默认关闭，开启后每颗 DIE 的姿态量化偏差上限为 `±步长/2`，建议结合工艺过孔 overlap 与 RDL 线距余量谨慎设定步长；方案二（`LayerCompensation`）原生已按物理层共享 `RDA_LAYER_*` Cell，启用姿态量化分桶时仅提示并沿用原生分层共享机制。在真实 52k 双 DIE 大板上，结合 Minimax 圆弧重采样、共享 `G_ORIGINAL`（已清理冗余共线点）与可选姿态量化分桶，可在严格维持容差与 DRC 可靠性的前提下大幅削减最终 OAS 与下游拆分 GDS 体积。本轮新增 `tests/test_v180.py`（14 项含全部 8 项独立代码审计闭环回归），全部 RealDataAnalyse 关联回归套件（`V142`～`V180`、`test_realdata_errors`、`test_realdata_stability`）与 `tools/check_contribution.py` 均验证通过；Windows 实机大板端到端压测与最终 GDS 体积实测待用户侧与 CI 确认。

## V179 RealDataAnalyse「实时Map显示」防顶出屏幕与无 Mark 信息安全跳过容错加固

在无 Mark 文件的项目中（无论是否传入含 `G_MARK` 行的工作台图层定义），RealDataAnalyse 会自动跳过 `G_MARK` 输出并在运行日志给出「未检测到 Mark 信息，已跳过添加 G_MARK 环节」提示，不影响量测导入、非重构过孔/线路层 `G_COMMON` 补层、理论坐标原始图形填充及最终 OAS/报表/终态 Map 截图输出；若项目内存在损坏或被其他软件锁定的 Mark 侧车文件，加载与计算同样会降级跳过 Mark 并以非致命警告继续运行。在 Windows 多屏与外部全屏抢占场景下，`LiveMapWindow` 已同时部署独立顶层窗口、多屏工作区标题栏钳制、DWM 延迟复核以及窗口内常驻「最小化」「关闭」按钮与 `Ctrl+W`/空选中 `Esc` 快捷键。本轮新增 `tests/test_v179.py`（8 项专项及全部 8 项独立审计闭环回归测试），全套 20 套 RealDataAnalyse 回归测试（190 项）+ `test_v175`/`test_v170`（9 项）+ 审计修复后 58 项核心复测与 `tools/check_contribution.py` 均验证通过；Windows 实机外部全屏抢占与多屏观感待 CI 及用户侧确认。

## V178 RealDataAnalyse Mark 形状下拉/圆弧精度、独立 `G_MARK` 分级共享 Cell OAS 输出与工作台 `G_MARK` 图层名联动

Mark 表格内若存在缺少形状、坐标或正 `DX`/`DY` 的不完整行（例如仅来自 `*_MarkPos.csv` 而无尺寸定义的全局对位 Mark），输出最终 OAS 时会自动跳过这些不完整行并在运行日志发出明确提醒，其余完整 Mark 行正常写入独立 `G_MARK` Cell；用户可在表格下拉框选定形状并补齐 `DX`/`DY` 后直接输出。对于手动新增且未附带多边形顶点的「多边形」Mark，软件默认生成精确贴合 `DX × DY` 包围盒的正八边形（若源 `TransInfo.txt`/`OrigTransInfo.txt` 包含真实多顶点轮廓则按真实轮廓输出并随 `DX`/`DY` 等比缩放）。当 `[0]DieShiftWorkbench` 图层定义中的 `G_MARK` 行尚未正式落盘或未指定层号时，RealDataAnalyse 会自动分配独立未占用新层并应用该行定义的层名（若未配置 `G_MARK` 行则默认层名 `G_MARK`）。本轮 20 套 RealDataAnalyse 专项与关联回归测试（164 项，含 `tests/test_v178.py` 8 项专项、KLayout 真图回读与全部 6 项独立代码审计闭环回归）及 `tools/check_contribution.py` 均验证通过；Windows 实机与 `[0]DieShiftWorkbench` 最新 `G_MARK` 图层定义连线联调观感待 CI 及用户侧确认。

## V177 RealDataAnalyse Mark 信息自动解析/可编辑 6 列表格、实时 Map `F` 快捷键/微米坐标与「结束保存Map」高清终态截图

本版本中「信息读取 → Mark信息」严格按照用户要求仅做真实大板 Mark 位置与 `DX`/`DY` 的自动解析、表格展示与手动增删编辑持久化，**暂不执行任何 OAS/GDS 绘制操作，亦暂不与后续重构或输出流程关联**；待用户核对解析结果并明确后续 Mark 绘制规范后再接入出图阶段。当输入目录仅包含裸机台坐标的 `*_MarkPos.csv` 而缺少任何坐标换算文件（`TransInfo.txt` / `OrigTransInfo.txt` / `TransRecord.csv`）时，软件会明确提示「缺少坐标换算文件」而不填入未换算的错误机台坐标。高清最终状态截图 `<输出名>_Map.png` 基于零 Qt 的 NumPy + Pillow 渲染（2.5K～4K 自适应分辨率、1:1 长宽比、52,224 封装约 `0.7 s`），在 Linux 服务器若未安装任何 CJK 字体则会自动回退至 DejaVu 无衬线字体并保证坐标数字/英文状态正常渲染；在 Windows 上自动优先选用微软雅黑/黑体/等线等系统 CJK 字体。本轮 156 项全量 RealDataAnalyse 专项与回归测试（含 `tests/test_v177.py` 9 项专项、52k 高清渲染、零 Qt 子进程及全部 9 项独立代码审计闭环回归测试）与 `tools/check_contribution.py` 均验证通过；Windows 实机大板端到端观感待 CI 及用户侧确认。

## V176 RealDataAnalyse 彻底修复未参与重构过孔/线路层空白缺失与 DieShiftWorkbench 图层定义全通道接入

`RealDataAnalyse` 现已全面打通与 `[0]DieShiftWorkbench`「图层定义」卡片的全部投递渠道（`RealDataAnalyse.startup.json` 内联/路径、`PLP_WF_LAYER_DEF_FILE`、`PLP_WF_INPUT_DIR/layer_def/*.layerdef.json`、`RealDataAnalyse/LayerDef/*.layerdef.json`、CLI `--layer-definition`/`--layer-def`、GUI 手动选择与工程 JSON 内嵌）并彻底修复默认展平+压缩+优化、模板子 Cell、多顶层源图及 Stage-2 裁切源图下漏注 `G_COMMON`/`G_ORIGINAL` 的几何缺陷；后续仅需在 `[0]DieShiftWorkbench` 流程引擎侧将「图层定义」输出连线投递至上述任一渠道（推荐同步落盘至 `RealDataAnalyse/LayerDef/` 或写入 `RealDataAnalyse.startup.json`），即可全自动补齐全部未参与重构的过孔与线路层。若运行日志提示「未检测到图层定义（`layer_definition`）」，说明上游既未传入 `.layerdef.json` 且工程 JSON 内亦未携带该字段，此时可在 GUI「信息读取 → 图层定义」栏直接选择对应 `.layerdef.json` 后运行。本轮 154 项全量专项与关联回归测试（含 `tests/test_v176.py` 9 项真实二进制 OAS 管线与 12 项独立审计闭环回归测试）及 `tools/check_contribution.py` 均验证通过；Windows 实机大板输出与 `[0]DieShiftWorkbench` 连线联调观感待 CI 及用户侧确认。

## V175 修复从 DieShiftWorkbench 开启「错误自动关闭」联动启动 DieShiftAnalyze 无错仍自动退出

本版本彻底消除了 `DieShiftAnalyze`（及工作台空白/CLI 启动场景下 `RealDataAnalyse`）在 `[0]DieShiftWorkbench` 开启「错误自动关闭」联动启动后无错自动退出的全部根因：Windows 健康运行全程不再创建或触碰 `logs/native-fault.log`（仅真实发生原生崩溃时在非空文件归档，工作台下历史死进程崩溃转存 `logs/native-fault-prev-<pid>.log`），启动早期自动清理历史其他 PID 残留终态 `status.json`，并在工作台未下发 `PLP_WF_STARTUP_CONFIG` 时隔离陈旧同目录 `*.startup.json`。当真正发生致命启动错误（损坏启动配置、损坏或不存在的目标工程/图纸，含工作台 CLI `--project` 回退）时，`auto_close_on_error=true` / `PLP_WF_AUTO_CLOSE_ON_ERROR=1` 仍可靠原子写出 `state="failed"` 的 `status.json` 并安全关闭窗口。全部 65 项专项与关联回归测试（`test_v175`/`test_v30`/`test_v170`/`test_v166`/`test_v172`/`test_v150`/`test_v173`/`test_v174`/`test_v157`/`test_v159`）、6 项独立代码审计闭环修复及 `tools/check_contribution.py` 均验证通过；Windows 10 打包 EXE 与 `DieShiftWorkbench` 实机联动观感待 CI 及用户侧确认。

## V174 修复从 DieShiftWorkbench 开启「错误自动关闭」联动启动 RealDataAnalyse 无错仍自动退出

本版本已彻底消除 `RealDataAnalyse` 从 `[0]DieShiftWorkbench` 交互式启动（`auto_compute_panel=false`）时在开启「错误自动关闭」或「运行完成自动关闭」下的全部无错误关路径（含无测量表跳过、仅创建任务完成误写 `success`、可选后端联动失败、非致命启动警告与历史残留 `status.json`）。当用户显式勾选「启动自动运行」（`auto_compute_panel=true`）或无窗口模式运行时，真实错误仍会正常遵循 `auto_close_on_error=true` 写盘退出。全部 89 项专项与关联回归测试（`test_v174`/`test_v173`/`test_v172`/`test_v171`/`test_v170`/`test_v166`/`test_v165`/`test_v159`/`test_v157`/`test_v149`）及 `tools/check_contribution.py` 均验证通过。

## V173 RealDataAnalyse 工作台 V30+ 协同协议加固、全后端外部输出目录贯通与 Linux ELF/GUI 完善

本版本在 V172 基础上补齐了 `RealDataAnalyse` 侧 `[PROGRESS] N% | 描述` 标准进度格式、全三大后端（含 `[方案二]DieShiftMethod`）外部 `PLP_WF_OUTPUT_DIR` + `PLP_WF_JOB_NAME` 贯通、GUI 协同钩子（`status_file`/`result_file`/`cancel_file`/`auto_close_on_error`）、作用域 `.tmp`/`.part` 临时文件清理、真实 Windows PE 跳过回退 `main.py`、Linux CJK 字体回退及 `LicenseManager.spec` Linux 适配。因当前测试主机未预装离线 `PyInstaller` 轮子，Linux 单文件 ELF 实际封装（`./BUILD_LINUX.sh` 产出 `dist/Die_Shift_Analyze_V173` 与 `dist/RealDataAnalyse_V173`）需在预装 `PyInstaller` 与依赖的离线 Linux 构建环境执行。全部 183 项自动化测试（含无 `DISPLAY` 零 Qt 子进程测试与 V149～V173 全系列回归）、`bash -n BUILD_LINUX.sh` 与 `tools/check_contribution.py` 均验证通过。

## V172 完整 Linux 兼容适配、离线一键 Linux 打包脚本与 DieShiftWorkbench V30+ 无图形界面协同协议

当前测试容器环境未预装离线 `PyInstaller` 轮子，因此本轮对 `BUILD_LINUX.sh` 与两份 `.spec` 完成了 `bash -n`、纯 LF/可执行位校验、`ast.parse` 语法与命名检查、`clean_old_linux_artifacts` 真实 Bash 清理测试、冻结模式路径与 `clean_pyinstaller_env()` 单元测试，以及纯无 `DISPLAY` 零 Qt 子进程实测（`DieShiftAnalyze` `apply-layers`/`inspect`/`evaluate`/`cancel_file`、`--measured-output` `SIGTERM` 与 `RealDataAnalyse` `inspect`）；完整 Linux 单文件 ELF 实际打包（`./BUILD_LINUX.sh`）需在预装 `PyInstaller` 与应用依赖的离线 Linux 构建机执行，Windows 10 原有 `BUILD.bat` 与实机打包验证待 CI 及用户侧确认。在 Linux 无 `DISPLAY` 服务器上，若通过 `RealDataAnalyse` 联动方案一 `DieShiftAnalyze`（`--measured-output`），系统会自动设置 `QT_QPA_PLATFORM=offscreen` 启动后台 IPC 服务（要求 Qt 环境中存在 `offscreen` 平台插件，默认 PyQt5/PyQt6 发行包均已内置）。本轮全部 73 项回归测试（含新增 `tests/test_v172.py` 12 项专项与 15 项独立代码审计闭环回归测试，以及 V149/V150/V153/V155/V159/V165/V166/V170/V171 关联套件）、`bash -n BUILD_LINUX.sh`、`python3 -m die_shift_studio.dependencies` 与 `tools/check_contribution.py` 均验证通过。

## V171 RealDataAnalyse 图层定义全量过孔/线路层自动入 `G_COMMON`、实时 Map 小缩放显示优化与有量测原位/无量测对齐恢复

`RealDataAnalyse` 已完整开放 `DieShiftWorkbench`「图层定义 → RealDataAnalyse」接入契约（支持 `RealDataAnalyse.startup.json` 内联 `layer_definition`、`layer_definition_file`/`layerdef_path`、`--layer-definition` 及项目 `RealDataAnalyse/LayerDef/*.layerdef.json` 自动发现）；`DieShiftAnalyze`（`.dshift.json`）与 `DieShiftMethod`（`.dmethod.json`/`.re_gds.json`）内嵌的 `layer_definition` 现已即刻自动生效，对于不内嵌 `layer_definition` 的 `[方案三]DieWarpStudio`（`.dwarp.json`），后续在 `DieShiftWorkbench` 侧连线「图层定义 → RealDataAnalyse」并将 `layer_definition` 或 `.layerdef.json` 写入 `RealDataAnalyse.startup.json` 或投递至项目 `RealDataAnalyse/LayerDef/` 即可无缝自动补齐全部未参与重构的过孔与线路层。坐标策略方面，V171 已彻底回退有量测封装至原始实测位置并仅对齐位移无量测封装；对于 `CPGD181PQ0A12` 类存在真实 EMC 物理缩水的大板，因实测物理网格步距（约 `1749.3 × 2503.8 μm`）固有略小于理想单颗封装尺寸（`1750.0 × 2505.0 μm`），相邻封装拼缝处仍存在约 `0.7～1.2 μm` 的物理缩水固有步距差（有量测与无量测交界处与相邻有量测封装完全一致，步距连续性误差 `≤ 0.2 μm`）。本轮全部 139 项单元与集成回归测试（112 项 RealDataAnalyse + 5 项 V170 + 13 项 V166 + 9 项 V153）、全部 5 项 P1 与 10+ 项 P2 独立审计闭环修复及 `tools/check_contribution.py` 均在 Linux `QT_QPA_PLATFORM=offscreen` 环境验证通过，Windows 实机大板输出、KLayout `G_COMMON` 图层查验与实时 Map 缩览观感待 CI 及用户侧确认。

## V170 DieShiftAnalyze 工作流联动自动切换左侧「工艺」菜单与默认偏移/旋转参数更新

`DieShiftAnalyze` 左侧控制面板的自动切页仅作用于正常桌面启动（包含 `Die_Shift_Analyze.startup.json`、`startup_config.json`、`PLP_WF_STARTUP_CONFIG`、`PLP_WF_INITIAL_TAB` 与普通 CLI `--project`），在 `--measured-output`、`--ipc-endpoint` 或 `remote_locked` 实测后台模式下刻意保持默认「偏移」页而不受工作台环境变量影响。`Parameters` 默认单/多芯片偏移幅度调整为 `15.0 μm`（旋转保持 `1.0°`）后，仅对新建空白会话、直接导入的新 GDS/DXF 及「重置工程」生效，历史上所有已保存的 `.dshift.json` 工程均已显式持久化完整 `parameters` 字段，重新打开时原样保留不受影响。本轮全部 65 项单元与 GUI 回归测试（含新增 `tests/test_v170.py`、修复后的 `tests/test_v8.py` 以及 V149/V153/V157/V159/V160/V161/V165/V166 关联套件）、3 项独立审计闭环修复与 `tools/check_contribution.py` 均在 Linux `QT_QPA_PLATFORM=offscreen` 环境验证通过，Windows 实机与 `DieShiftWorkbench` 联动自动切页观感待 CI 及用户侧确认。

## V169 RealDataAnalyse 默认严格按理论坐标 Excel（`PKG_Coords`）摆放全部封装

自 V169 起，启用 `MapSplitStudio` `PKG_Coords.xlsx` 时默认将所有有量测封装与无量测 `G_ORIGINAL` 封装严格摆放于 Excel 的理想 CAD 坐标（`0.000000 μm` 拼缝误差，同时完整保留每颗实测封装内部的局部 DIE 偏移与旋转重构）。若需对预 V169 已运行一半（已存在旧版实测坐标封存分段）的 `Runner` 任务继续执行，软件会为防止分段间出现 60+ μm 错位而安全沿用旧实测坐标系并输出明确警告；如需将此类旧任务切换至 V169 严格 Excel 坐标，请重新创建任务后运行（方案二因整板重算会自动无缝升级）。补充运行模式仍保持上一轮 `Template/` 底图对应封装原点，不会擅自改写原坐标。本轮全部 88 项单元与集成回归测试（含 `tests/test_v169.py` 9 项专项与全部 6 项独立审计回归、真实 `CPGD181PQ0A12` 52,224 封装与局部 OAS 零误差拼缝验证及 `tools/check_contribution.py`）均在 Linux `QT_QPA_PLATFORM=offscreen` 环境验证通过，Windows 实机大板输出与 KLayout 放大检视待 CI 及用户侧确认。

## V168 RealDataAnalyse 有/无量测封装大板坐标系对齐与停止输出 `*_ERROR.xlsx`

对于同时存在 `Template/`（如原始 CAD `玻璃MARK`/`镭射MARK` 边框）与大板缩水/翘曲的实测项目，本版本将无量测封装（`G_ORIGINAL`）对齐至与有量测封装完全一致的物理大板实测坐标系（交界连续性误差 `≤ 0.1 μm`），避免测量区与无量测边缘区之间出现数十至上百微米的错位阶梯或重叠；若大板缩水极小或为理想 CAD 网格，无量测封装保持原始 CAD 坐标零扰动。V168 起全后端不再自动生成 `*_ERROR.xlsx`，需查看单颗问题明细时可在 GUI 任务表使用「筛选ERROR / 筛选FAIL」或在无窗口模式查阅 SQLite 任务库与良率报表 Excel / 芯片失效检查 TXT Map；若用户仍需对历史运行产生的 `*_ERROR.xlsx` 执行补充运行模式，现有导入与解析逻辑保持 100% 兼容。本轮全部 79 项单元与集成回归测试（含 `tests/test_v168.py` 8 项专项与全部 10 项审计回归、真实 `CPGD181PQ0A12` 52,224 封装坐标核验及 `tools/check_contribution.py`）均在 Linux `QT_QPA_PLATFORM=offscreen` 环境验证通过，Windows 实机大板输出与 KLayout 叠加检视待 CI 及用户侧确认。

## V167 RealDataAnalyse 整体工程内容加权进度条与可选界面严格按需惰性运算

整体工程内容加权进度条当前以 8 阶段后端 `1%` 准备 + `92%` 全部封装批量计算/封存 + `7%` 后处理整理/合图/报告（6 阶段方案二为 `1%` + `93%` + `6%`）作为固定工程内容权重，覆盖常规数百至数万封装大板的核心耗时分布；对于极小样例（如仅 1～2 颗封装且开启复杂多模板合并）后处理时间占比高于大板，仍会在 `93% → 100%` 区间按子阶段平滑推进。未主动打开「实时Map显示」时，任务数据库不再频繁将派发封装翻写为 `running` 状态，任务表内已计算完成的封装仍会随回执批量入库实时显示为「已计算 / 存在问题 / 已封存」；用户一旦点击打开「实时Map显示」，当前在途封装会立即在上升沿回填为「正在处理」供实时查看。本轮全部回归测试（含 `tests/test_v167.py` 6 项专项与 8 项审计回归测试，以及 V142/V158/V159/V164/V165/V166 关联套件）与 `tools/check_contribution.py` 均在 Linux `QT_QPA_PLATFORM=offscreen` 环境验证通过，Windows 实机超大板连续进度观感与关闭/最小化资源回收待 CI 及用户侧确认。

## V166 DieShiftAnalyze 启动配置原生支持 DieShiftWorkbench「图层定义」卡片

`Die_Shift_Analyze.startup.json` 传入的图层定义仅作用于当前图纸中实际存在的层号（图纸中不存在的多余层号会安全跳过，而 `layer_definition` 原始字典则完整原样保留供工程保存时回写）；空白启动（未指定 `project`）时附带的图层定义作为一次性待应用配置，在首次打开图纸或工程后即消费清空，避免影响后续手动切换的其他工程。当配置文件显式指定 `project`（即使 `auto_open: false` 或路径暂时不可达）时，图层定义严格绑定该工程而不作用于其他工程；若启动配置的 `roles`/`layer_order` 相对已有工程发生了拓扑变化，系统会自动清理原 `partition_snapshot` 与 `saved_results` 缓存并标记待自动保存。本轮全部 45 项回归测试（含新增 `tests/test_v166.py` 13 项解析、GUI 集成、持久化与 11 项审计回归测试，以及 V149/V153/V157/V159/V160/V165 关联套件）与 `tools/check_contribution.py` 均在 Linux `QT_QPA_PLATFORM=offscreen` 环境验证通过，Windows 实机打包 EXE 与 `DieShiftWorkbench`「图层定义」卡片联调体验待 CI 及用户侧确认。

## V165 RealDataAnalyse 完全无窗口模式（Headless CLI）与 AI 对接文档

在 Windows 打包版（`RealDataAnalyse_V*.exe`，PyInstaller `console=False`）下以无窗口模式运行时，须直接调用 `RealDataAnalyse_V*.exe --headless ...`（或源码 `python RealDataAnalyse/main.py --headless ...`），不可通过 `RealDataAnalyze_RUN.bat` 间接拉起（`.bat` 使用 `start ""` / `pythonw.exe` 异步启动桌面 GUI 且不等待退出码）；自动化系统通过管道捕获 `stdout` 时建议同步传入 `--log`、`--status-file` 与 `--result` 以获得最强跨平台可观测性。与 GUI 规则一致，使用 `[方案二]DieShiftMethod`（`LayerCompensation`）时 `-o/--output` 输出路径须位于所选项目文件夹内部。本轮全部测试（含拦截 `PyQt5`/`PyQt6`/`RealDataAnalyse.gui` 的真实子进程零 Qt 验证、`tests/test_v165.py` 7 组端到端与 17 项审计回归测试，以及 V157～V164 关联回归套件）与 `tools/check_contribution.py` 均在 Linux 环境验证通过，Windows 打包 EXE 实机 `AttachConsole(-1)` 交互台与 `DieShiftWorkbench` 托管无窗口联调待 CI 及用户侧确认。

## V164 RealDataAnalyse 芯片理论位置坐标 Excel（无量测位原图 Cell 摆放）与「实时Map显示」交互窗口

芯片理论位置坐标 Excel 遵循 `MapSplitStudio` 的 `PKG_Coords` 契约，以封装左下角原点 `(package_x_um, package_y_um)` 与实测任务 `position_um` 做 `O(N)` 一对一空间最近邻匹配（默认容差严格小于半颗封装尺寸以防跨邻误匹配）；若加载的理论坐标 Excel 与实测大板坐标体系完全不重合（匹配数为 `0`），系统会在导入警告与日志中明确提示核对文件而不静默崩溃。在补充运行模式下，因 `Template/` 已承载上一轮完整大板底图，运行器主动跳过无量测位 `G_ORIGINAL` 叠加（仅在「实时Map显示」中展示全板理论框架）。当大板封装数超过 6,000 且整版缩览单颗封装小于 `4.5 px` 时，「实时Map显示」自动启用向量化 RGBA 缩览渲染保障 52,224 封装流畅缩放/刷新，放大检视局部后自动切换高细节矢量填充图案。本轮全部 81 项单元与 GUI 回归测试（含 `tests/test_v164.py` 11 项专项、52k 性能及 8 项独立审计修复回归）与 `tools/check_contribution.py` 均在 Linux `QT_QPA_PLATFORM=offscreen` 环境验证通过，Windows 实机大板交互显示与 `MapSplitStudio` + `DieShiftWorkbench` 联调观感待 CI 及用户侧确认。

## V163 修复 RealDataAnalyse 联动 DieWarpStudio 15 秒预热超时、陈旧取消标记与二级 `list index out of range` 崩溃

`RealDataAnalyse` 现已对 `DieWarpStudio` 的 `session.prepare` 与同步 `batch.begin` 提供最高 `300 s` 可随时取消的预热等待，并能在 `DieWarpStudio` 因上次 `compute.cancel` 残留 `cancel_event` 导致 `session.prepare` 返回 `cancelled` 时自动交由 `batch.begin` 复位。后续建议同步在 `DieWarpStudio` 仓库侧补充两项改进以进一步提升体验：(1) 在 `measured_server.py` 的 `session.prepare` 入口清除陈旧 `cancel_event`；(2) 将 `_ensure_model()` 耗时 FEM 网格/LU 构建移出持有 `self.lock` 的临界区（改用独立模型构建锁）以免阻塞 `info`/`task.get`。本轮全部专项测试（含连接真实本地 `DieWarpStudio V35` 的取消恢复实测）、关联回归套件与 `tools/check_contribution.py` 均在 Linux 环境验证通过，Windows 实机大板联调体验待用户侧确认。

## V162 RealDataAnalyse 单面良率报表 Excel、芯片失效检查 TXT Map 与最终图纸输出/优化深度提速

`RealDataAnalyse` 每次运行仅对应单一加工面（A 面或 B 面），因此良率报表 Excel 与芯片失效检查 TXT Map 仅输出当前运行面的单面结果；模板头部的 `Machine ID` 及（若输入源中未提供时的）部分工厂级元数据按要求保持留空待上游 MES/机台补齐。与实产模板一致，A 面与 B 面良率报表 Excel 内部区块标题均保持 `A1A2A3A4` / `A1`～`A4`，通过文件名后缀（`-A.xlsx` / `-B.xlsx`）与 TXT Map 头 `WAFER:<LOT>-A` / `-B` 及象限编号（`001～004` / `011～014`）区分面别。若上游目录未提供原始机台 TXT Map，程序会基于封装中心坐标自动聚类推算网格步距与行列位置，此时无外部缺料信息（`Missing` 计为 0）。当运行补充模式时，若新旧目录同时存在多份原始机台 TXT Map，程序只取首个有效目录并按当前 `preferred_lot` 与单面标识去重匹配，避免跨目录重复或 A/B 串面。本轮全部核心回归测试套（含新增 `tests/test_v162.py` 9 项专项与审计回归测试）、真实 `sh22_quadrants.gds` / 64 封装 / 512 封装性能基准、8 项独立代码审计闭环修复及 `tools/check_contribution.py` 均在 Linux 环境验证通过，Windows 实机打开生成的良率报表 Excel、TXT Map 及大规模满板输出耗时待 CI 及用户侧实机确认。

## V161 DieShiftAnalyze 动静区 DXF 多芯片复杂拓扑归类修复与 DIE1/DIE2…、_A_1/_A_2… 分层输出

V161 动静区 DXF 输出将芯片边框由 `DIE_REF` 拆分为 `DIE1`、`DIE2`、`DIE3`…、将固定 RDL 运动侧由 `xxx_A` 拆分为 `xxx_A_1`、`xxx_A_2`、`xxx_A_3`…；外部下游脚本若硬编码读取旧层名 `DIE_REF` 或 `*_A`，需同步适配新正则 `^DIE[1-9]\d*$` 与 `_A_[1-9]\d*$`，而本软件自身导入链路对 V160 及更早历史 DXF（`DIE_REF` / `xxx_A`）保持 100% 向后兼容。若单颗多边形内同时包含两颗以上不同芯片的运动过孔且中间未建立任何 `_C` 形变区（物理上无法同时做不同刚体平移），对应整体铜块仍按既有合同保守保留在静止侧避免虚构错位。历史遗留测试 `tests/test_v38.py::test_two_edits_are_independent_shared_and_persisted`、`tests/test_v39_extra.py::test_multibranch_land_has_independent_shared_intervals_and_point_handles`、`tests/test_v62.py`/`tests/test_v83.py` 中 2 处 `shape_menu.py` 旧 Mock 桩、`tests/test_v75.py::test_sh22_auto_section_and_between_owner_selection` 与 `tests/gui_v42.py` 行 58 缓存断言均为 V160 及之前既有历史用例差异，与本次改动无关。本轮 `tests/test_v161.py` 14 项专项/实测/审计回归测试、70+ 项既有动静区导出/导入/补偿/增量重构回归测试、真实 `Jobs/SH22` 零误分类与往返导入实测、15 项独立代码审计闭环修复及 `tools/check_contribution.py` 均在 Linux 环境验证通过，Windows 实机 AutoCAD/KLayout 打开分芯片分层 DXF 的展示体验待用户侧确认。

## V160 DieShiftAnalyze 动静区 DXF 导出修复、改图增量保留动静区、重构提速与移除全部显卡/CUDA 加速

手动修改项目内源图纸后的局部动静区恢复依赖工程保存时记录的 `figure_geometry_hashes` 与 `partition_snapshot`：对 V160 及以后保存的工程可覆盖索引偏移、绕向/起点变化、局部改形、过孔微移、删减 DIE 及多区拆分/合并等场景；对 V159 及更早未含快照的旧工程，Stage 1 仍支持未变图形的索引偏移与绕向/起点轮换保留（并对已存 ABC 行做兼容恢复），而被修改图形在首次重开并重新保存后即拥有完整快照能力。自 V160 起已彻底移除显卡/CUDA 加速代码与设置项，旧工程中残留的 `"acceleration": "cuda"` 字段在加载时会被静默忽略且重新保存时自动清理；历史遗留测试 `tests/test_branch_integration.py` 仍有 2 项 NoLock 合并前关于旧授权拦截的断言待后续统一清理。本轮 105 项单元回归（含 `tests/test_v160.py` 18 项专项与审计测试）、`tests/gui_branch_integration.py`、`gd55v1222` 实测导出/回读/乱序核验、两轮共 16 项独立审计修复及 `tools/check_contribution.py` 均在 Linux 环境验证通过，Windows 实机打包 EXE（不含 CUDA 资源）与交互流畅度待 CI 及用户侧确认。

## V159 RealDataAnalyse 联动 DieShiftWorkbench V17 启动自动化与会话级并行资源调度

`auto_compute_panel=true` 须配合 `auto_create_task=true` 使用；若单独设置 `auto_compute_panel=true` 而 `auto_create_task=false`，`RealDataAnalyse` 会在日志与状态栏给出明确提示并保持窗口打开等待人工确认，不会盲目对历史任务启动整版计算。工作台注入的 `workers`/`memory_mb` 按会话级隔离生效（不覆写 `RealDataAnalyse.project.json`），若用户随后在界面中主动改动对应数值框，则解除会话基线隔离并持久化用户手动设定。本轮全部 18 组 185 项回归测试（含 `tests/test_v159.py` 14 项专项与审计回归）、7 项独立审计修复及 `tools/check_contribution.py` 均在 Linux 环境验证通过，Windows 实机与 DieShiftWorkbench V17 多实例并行调度及 GerberSlim 自动衔接体验待 CI 与用户侧确认。

## V158 RealDataAnalyse 全后端通用「线宽/线距卡控策略」、超规格1共享原始图形填充与零重复计数/零重复DRC

当启用「线宽/线距卡控策略」且选择 `超出规格1自动填充原始图形` 时，若后端回执已提供完整 `min_width_um`/`min_spacing_um`（如 `[方案一]DieShiftAnalyze`）或方案二源图 RDL 层为纯刚性，阶段 3 实时即刻完成 `超规格1` 判定与计数零额外扫描；若使用省略回执 W/S 的外部 `[方案三]DieWarpStudio` 后端，则封装级 W/S 卡控与 `超规格1` 计数会在既有单遍分段整理/回退扫描完成时同步更新并在阶段 6 统一替换为共享 `G_ORIGINAL` Cell（无额外二次扫描）。已命中「忽略重构（原图直出）」的封装本身即输出名义原图，刻意不触发卡控违例或重复替换。本轮全部 11 项 `tests/test_v158.py` 专项测试、全量回归测试、7 项独立代码审计修复及 `tools/check_contribution.py` 均在 Linux 环境验证通过，Windows 打包 EXE 界面排版与实机大板体验待 CI 及用户侧确认。

## V157 RealDataAnalyse 方案一兄弟目录发现、工作台启动配置与默认任务页联动及三后端隐藏/后台启动

联动启动方案一（`V157+`）与方案二现均实现零可见窗口隐藏/无界面运行；方案三（`DieWarpStudio`）为外部同级仓库，在 Windows 打包 `.exe` 场景下 `RealDataAnalyse` 不强设 `QT_QPA_PLATFORM=offscreen` 以防外部定制打包缺失 `qoffscreen.dll` 导致启动失败，而是通过 `RDA_HIDDEN_BACKEND=1`（待 `DieWarpStudio` 后续版本原生消费）叠加 `STARTUPINFO(SW_SHOWMINNOACTIVE)` 与 Win32 后台窗口守护（`SW_SHOWMINNOACTIVE` + `HWND_BOTTOM`）在窗口出现瞬间最小化并压至主界面之下（不阻断其 `app.shutdown` 优雅退出）；若需排查后端界面状态，可设置环境变量 `RDA_SHOW_BACKEND_GUI=1` 临时恢复显示。本轮全部 16 组 160 项回归测试（含方案一真实子进程隐藏启动 + IPC + `app.shutdown` 验证）、8 项独立审计修复与 `tools/check_contribution.py` 均在 Linux 环境验证通过，Windows 实机三后端打包 EXE 隐藏/置底观感与 `DieShiftWorkbench` 联调体验待 CI 及用户侧确认。

## V156 RealDataAnalyse 方案二建 Cell 与紧凑编码、删除计划任务、后端启停加载遮罩、补充模式多余 Excel 自动去重与 Workbench 默认任务页

方案二在界面默认取消勾选「结果自动建Cell」并开启「紧凑编码（等级 6）」后，最终 OAS 写出需经 `gdstk` 重编码溶解封装 Cell 并应用 CBLOCK 压缩，在极大封装数面板上会增加少量阶段 4 整理时间以换取展平顶层结构与更小文件体积；若与上游 `DieShiftWorkbench` 级联补充流程联用，工作台写入的 `controls.create_cells = true` 仍会被完整尊重以保留独立 `Package_*` Cell 供下游替换。计划任务功能已按需求彻底移除，历史旧版 `Jobs/.RealDataAnalyse/plans.sqlite` 文件不再被读取。本轮全部 178 项回归测试、7 项代码审计修复及 `tools/check_contribution.py` 均在 Linux `QT_QPA_PLATFORM=offscreen` 环境验证通过，Windows 实机旋转加载遮罩流畅度及通过 `DieShiftWorkbench` 启动默认落页体验待用户侧实机确认。

## V155 RealDataAnalyse 支持方案二打包程序 `DieShiftMethod_V*.exe` 自动发现、联动运行与 `.dmethod.json` 项目兼容

`DieShiftMethod_V*.exe` 须内置 `--measured-output` / `--ipc-endpoint` 无界面 IPC 启动分发（对应 `DieShiftMethod2` V6/V7 的 `main.py` 入口）；若目录中仅放置不含 IPC 分发的极早期纯 GUI `DieShiftMethod.exe`，仍需选择含 `layer_compensation_service.py` 或 `LayerCompensation_V*.exe` 的目录。本轮全部自动化回归测试（含 Linux 环境下直接面向 `DieShiftMethod2/RE_gds_analysis/main.py` 入口的真实 IPC 握手与零残留退出验证）及 `tools/check_contribution.py` 均已通过，Windows 实机放置真实打包产物 `DieShiftMethod_V*.exe` 联动实测待用户侧确认。

## V154 RealDataAnalyse 方案一/二/三后端命名、补充运行模式（含方案二→方案三刚体基准 IPC）、多模板合并与「不输出失效封装」

当补充运行模式采用「上一轮 `[方案二]DieShiftMethod` 补偿报告 → 补充轮 `[方案三]DieWarpStudio`」工作流时，`RealDataAnalyse` 侧已完成全部 SE(2) 刚体基准计算、IPC 下发与能力校验，但需在 `DieWarpStudio` 侧按 `docs/DIEWARP_SCHEME2_BASE_IPC.md`（已同步复制至工作区根 `DIEWARP_SCHEME2_BASE_IPC.md`）接入 `capabilities.rigid_base_compensation = True` 与 `rigid_base` 消费后方可端到端运行（未接入的旧版 `DieWarpStudio` 会在批前明确提示接入指引而不会静默退化）。若上一轮结果 OAS 在输出时未勾选「结果自动建Cell」且未勾选「不输出失效封装」（全部封装已展平至顶层 `TopCell`），放入 `Template/` 作为补充模式模板合并时无法按 Cell 名自动删去旧失败封装图形，系统会给出明确警告提示（建议首轮勾选「结果自动建Cell」或「不输出失效封装」）。原 V153 遗留的 `tests/test_realdata_errors.py::test_plan_warning_message_preserves_numeric_progress` Mock 端点适配问题已在 V154 同步修复。本轮全部 196 项回归测试（含 `tests/test_v154.py` 6 项专项与审计回归）、12 项审计修复与 `tools/check_contribution.py` 均在 Linux 环境验证通过，Windows 实机打包 EXE、多模板大板合并及与接入新协议后的 `DieWarpStudio` 联调待 CI 及用户侧实机确认。

## V153 DieShiftAnalyze 关闭时自动保存未保存工程与 RealDataAnalyse 全后端自动输出 Output ERROR Excel

DieShiftAnalyze 关闭自动保存仅针对已打开且磁盘文件仍在的命名工程（`.dshift.json`）；未命名图纸（直接打开 GDS/DXF 未曾保存为工程）关闭时不弹命名框也不静默新建工程；实测联动 IPC 模式（`--measured-output` / `app.shutdown`）关闭时刻意跳过自动保存以防覆写快照或叠加层。RealDataAnalyse 流程结束后在 `Output/` 生成 `<输出名>_ERROR.xlsx`，若该 Excel 正被外部软件（如 Microsoft Excel）独占打开，则自动改存为带时间戳的 `<输出名>_ERROR_<时间戳>.xlsx` 并在日志告警，不影响已发布的最终 OAS。`tests/test_realdata_errors.py::test_plan_warning_message_preserves_numeric_progress` 存在 V152 合入的既有 Mock 端点适配问题（`Mock` 无 `endpoint` 路径属性）。本轮 38 项回归测试、12 项审计修复与 `tools/check_contribution.py` 均在 Linux 环境验证通过，Windows 实机打开/关闭与 Microsoft Excel 打开生成表格的体验待 CI 及用户侧实机确认。

## V152 RealDataAnalyse 全部三个后端联动软件（DieShiftAnalyze / DieWarpStudio / LayerCompensation（DieShiftMethod））同步自动关闭

`RealDataAnalyse` 现已对 `DieShiftAnalyze`、`DieWarpStudio` 与 `LayerCompensation`（`DieShiftMethod`）全部三个后端统一启用关闭时同步自动关闭与零残留进程树清理；与 V151 保持一致，对用户手动独立打开的外部窗口（默认 `endpoint.json` 且无 `--measured-output`）、另一存活 `RealDataAnalyse` 窗口拉起的实例、持有 `.batch-run` 外锁或回报活跃 `batch`/`running`/`sealing_tasks` 的非本进程启动接管实例均刻意保留以免误伤。若通过 Windows 任务管理器强杀 `RealDataAnalyse_Vxx.exe`（`TerminateProcess`），操作系统不触发进程内 `closeEvent`/`atexit` 钩子，但下次重新打开 `RealDataAnalyse` 联动到该孤立专用端点时可自动接管并在正常关闭时清理。本轮全部 181 项回归测试与 `tools/check_contribution.py` 均在 Linux 环境验证通过，Windows 实机下三后端打包 EXE 同步联动关闭表现待 CI 及用户侧实机确认。

## V151 RealDataAnalyse 同步关闭联动 DieWarpStudio（零残留进程）与阶段 5 深度提速

`RealDataAnalyse` 关闭时仅自动关闭由联动方式打开（`Transport.launch()` 或原启动器已退出的专用 `--measured-output` 端点）的 `DieWarpStudio` 实例；若用户在 `RealDataAnalyse` 外部手动双击打开了 `DieWarpStudio`（默认 `endpoint.json` 且无 `--measured-output`）或另一 `RealDataAnalyse` 窗口正持有 `.batch-run` 锁执行批次，关闭当前窗口会刻意保留该外部实例以免误伤。若用户直接通过 Windows 任务管理器强杀 `RealDataAnalyse_Vxx.exe`（`TerminateProcess`），操作系统本身不触发进程内 `closeEvent`/`atexit` 钩子；后续重新打开 `RealDataAnalyse` 联动到该孤立专用端点时可自动接管并在正常关闭时一并清理。在 Linux offscreen 环境下，同时于同一进程中运行 `tests/test_v149.py`（含 `MainWindow` Matplotlib Agg）与 `tests/test_v150.py`（`QApplication` 桩）时需分进程执行以避免 PyQt offscreen 跨用例销毁冲突。本轮全部 174 项回归测试、4 组真实版图阶段 5 基准与 11 项审计修复均在 Linux 环境验证通过，Windows 实机 PyInstaller `--onefile` `DieWarpStudio_Vxx.exe` 联动关闭与阶段 5 大板表现待 CI 及用户侧实机确认。

## V150 打包 EXE 文件名带版本号 Vxx、中键拖动无白边露馅优化与代码审计闭环

Windows 打包产物现为 `Die_Shift_Analyze_Vxx.exe`、`RealDataAnalyse_Vxx.exe` 与 `LicenseManager_Vxx.exe`；若用户从旧版本升级并保留了旧版无版本号 `.exe`，启动脚本与 `RealDataAnalyse/transport.py` 会自动优先选用数值版本号最高的 `*_V<N>.exe`，但建议清理同目录过期旧版 `.exe` 以免混淆。`Navigation._draw_live_pan()` 在中键拖动过程中跳过坐标轴外侧刻度文本 FreeType 重排以保证亚 10 ms 帧率，外侧刻度数值会在停顿 140 ms、越过预加载 `view_bounds` 重载或松开中键时即时同步刷新。本轮全部 41 项单元与 Qt 像素级回归测试、9 项审计修复与 `tools/check_contribution.py` 均在 Linux 环境验证通过，Windows 实机 PyInstaller 打包带版本号 EXE、`.bat` 脚本含空格/括号路径启动与高 DPI 中键平移手感待 CI 及用户侧实机确认。

## V149 DieShiftAnalyze 与 RealDataAnalyse 支持 EXE 同目录 JSON 配置启动自动打开工程

启动配置 JSON 为纯可选部署文件，不随源码包或默认构建产物分发（缺失即保持默认空白启动状态）；单文件体积上限设为 `1 MiB`，仅支持标准 JSON（不含注释与尾逗号，兼容 Windows 记事本 UTF-8 BOM）。`RealDataAnalyse` 若在启动配置中启用默认 `"link": true` 且同目录尚未就绪对应后端程序，项目仍会正常加载至界面并在日志与状态栏提示联动失败原因（如仅需打开项目目录不立即启动后端，可配置 `"link": false`）。`tests/test_realdata_projects.py::test_escape_missing_source_and_ambiguity` 为既有历史断言差异（`jobs.py:162` 抛出 `FileNotFoundError` 而旧用例匹配 `ValueError`）。本轮双软件单元测试、真实 Qt 窗口端到端集成与 11 项审计修复均在 Linux 环境完成，Windows 实机打包 EXE 同目录放置 `startup_config.json` 与中文/盘符路径表现待 CI 及用户侧验证。

## V148 DieShiftAnalyze 修复 DXF 自动建动静区、取消缺边框弹窗并全面提速重构与交互

DXF 比例失配自动识别仅在头部单位 `> 1 μm` 且按头单位换算跨度超过 `1 m`（`> 1,000,000 μm`）同时原始跨度处于微米封装尺度（`100～1,000,000`）时触发，对极大文件（`> 20 MB`）在导入对话框中改为轻量头部 `$EXTMIN`/`$EXTMAX` 流式扫描以避免阻塞主线程；用户仍可在导入对话框随时覆写实际比例。`Navigation` 中键实时平移 blit 在单次连续拖动超出视口 65% 或停顿超过 140 ms 时自动触发一次完整矢量重绘以刷新屏外铜与坐标刻度；在非 Agg 或无缓冲后端下平滑回退原始同步重绘。`tests/test_v114_branch_and_yield.py` 中 1 项依赖旧版 `Jobs/SH22/SH22.dshift.json` 的断言（`48 != 47`）及 `tests/test_branch_integration.py` 中 2 项旧授权弹窗断言为 V146/V147 既有历史用例。本轮 179 项回归测试、16 项代码审计修复、SH22/A12 基准与 `P0BJ87PQ0001.dxf` 端到端核验均在 Linux 环境完成，Windows 实机高 DPI 显示器中键平移手感与打包 EXE 待 CI 及用户侧确认。

## V147 RealDataAnalyse 根治阶段 5 卡死、`Failed to remove temporary directory` 与进程/文件并发冲突

纯 Shapely 回退 `_shapely_geom_min_ws()` 采用 50%/5% 内缩中点与小半径倍增探测，对常规及变形走线/焊盘与 KLayout 误差 `< 0.003 μm`；若极端图形出现超出 `max(500 μm, explicit_caps)` 才存在唯一相邻金属平面的孤立大间距情况，其线距上界按该封顶返回（所有真实制造窄距均远小于 `500 μm` 且全覆盖）。`SafeTemporaryDirectory`/`safe_rmtree` 在 Windows 遭遇持续超过退避窗口（约 1 秒）的第三方独占锁时，会安全放行当前已完成任务并仅留下待操作系统下次回收的孤立临时目录，不再弹出 `Failed to remove temporary directory` 中断输出；若用户手动使用系统任务管理器强杀 `RealDataAnalyse.exe`（`TerminateProcess`），操作系统本身无法执行进程内 `atexit` 钩子。本轮全部 149 项回归测试、禁用 KLayout 的 `PGD181`/`sh22V33` 阶段 5 基准与 12 项审计修复均在 Linux 环境完成，Windows 实机 PyInstaller `--onefile` 打包 EXE 与后台并发重任务表现待 CI 及用户侧验证。

## V146 DieShiftAnalyze DXF 导入去重防丢孔、实测输出与界面流畅度优化及代码审计闭环

DXF 去重按实体类型在同一空间（ModelSpace 或单个 `BLOCK`）内处理，不对跨不同实体类型（如一个 `CIRCLE` 与一个由两段半圆 `ARC` 拼成的同心圆）或跨 `INSERT` 块引用层级做跨类型合并；当 `native_ops.convert_dxf` 遇到极端超大坐标触发 `dxf_dbu *= 10` 溢出重试时，去重沿用原始请求 `dbu` 网格。`FixedCopper.shared` 多线程并发切分在封装数 ≤ 2000 时启用以控制内存峰值，超大封装数批次自动回退低内存流式 `try_split`（仍保留 `c.grid` 聚类、整数校验与 `shapely.prepare` 加速）。历史遗留测试 `tests/test_oas_compression.py` 中 2 项基于 V113 之前非收益门控行为的旧断言在 V145 主线即已被 `tests/test_v113_compression.py` 取代。本轮全部 131 项目标测试、SH22/A12 基准与一致性校验及 17 项审计修复均在 Linux 环境完成，Windows 端实机 UI 帧率、桌面版 KLayout 后端及打包 EXE 表现待 CI 与用户侧验证。

## V145 RealDataAnalyse 阶段 7 最终保存死锁根治、Windows 原子替换加固与全链路审计修复

若目标输出文件本身在阶段 7 替换瞬间正被外部程序（如 KLayout）以独占写锁持续占用超过约 3.5 秒退避重试窗口，系统仍会安全保留暂存最终 OAS 与已归档旧输出并提示关闭占用软件后点击继续；此时再次点击继续会复用已归档备份并直接完成原子替换，不会产生重复大文件归档或重算封装。已发布完成的任务（`state == 'completed'` 且暂存批次目录已清理）若事后在外部被人为篡改输出文件，再次误点运行仍会按合同拒绝覆盖外部修改。本轮在 Linux 环境完成 129 项回归测试（含模拟 Windows 权限锁、跨卷 `EXDEV` 与跨文件系统时间戳截断）及独立代码审计子代理 12 项缺陷闭环，Windows 实机大板最终保存表现待 CI 与用户侧验证。

## V144 RealDataAnalyse 阶段 4/5 深度提速、全链路多核并行与代码审计闭环

本轮性能基准遵循快速验证约束，在 Linux 8 核环境使用真实工程（`FX_PGD181PQ0A12`、`FX_sh22V33`、`GD55`）的 32～64 封装唯一变形样本实测并外推 5712 封装耗时；实际 Windows 整板总耗时同时取决于阶段 3 后端（`DieShiftAnalyze` 或外部 `DieWarpStudio`）单封装求解速度、CPU 散热持续睿频及系统可用内存余量（Windows 打包 EXE 单任务段内整理池封顶 `6` 路以控制 `spawn` 启动开销）。未启用图纸优化且外部后端未回报 W/S 时，有界后台补算线程在阶段 7 原子替换前强制排空以确保进度条 `W/S` 完整。本轮通过独立代码审计子代理审查并修复全部 9 项问题，完成 121 项回归测试与 `gdstk`/`KLayout` 读回验证，Windows 端实机大板与 EXE 打包表现待 CI 与用户侧验证。

## V143 RealDataAnalyse 取消慢速 CRC/SHA-256、512 分段、后台并行封存流水线与全链路提速

取消 OAS 保存与发布阶段的 CRC32/SHA-256 校验后，文件完整性依赖操作系统正常落盘与非空/元数据印记核对（输入工程、模板图纸与测量表格仍保留 SHA-256 防篡改核对）；历史遗留账本中记录的 64 位 SHA-256 仍可通过 `file_matches` 兼容恢复。后台异步封存 `async_seal` 与 `BatchWorkers` 跨段热池复用在配套 `DieShiftAnalyze` 后端自动启用，旧版或外部 `DieWarpStudio` 后端自动平滑回退同步封存；并发后台封存数限制在 `1～2` 段以控制峰值内存。本轮在 Linux 环境完成真实 GD55 1024 封装阶段 4–7 基准、`gdstk` 与 `KLayout` 读回校验及 117 项回归测试，Windows 端大板实机与打包验证待 CI 及用户侧确认。

## V142 RealDataAnalyse 零重压缩并行合图、整理提速、卡死自恢复、分层阈值与实时整面 W/S

整面最小线宽/线距（`W/S:xx.xx/yy.yy`）对 `DieShiftAnalyze` 后端由 `drc_ws.py` 在每封装计算时精确返回，对未返回 `min_width_um`/`min_spacing_um` 的外部 `DieWarpStudio` 后端在分段封存后按工程 RDL 层回读补算，对 `LayerCompensation` 结合源图刚性金属层与回执汇总；微米级圆弧离散产生的 `≤5 DBU` 且间距 `≤20 DBU` 的极微小阶梯噪点会被过滤以免干扰真实最窄线宽，异网间短接始终严格报 `0.00`。本轮在 Linux 环境完成真实 GD55/SH22 `Session.run()` 整面 W/S 实测、8 段 512 封装 CBLOCK 零重压缩基准及 83 项回归验证，Windows 端 EXE 打包与实机大板体验待 CI 及用户侧确认。

## V141 RealDataAnalyse 16× 整理提速、错峰自动排队与 `[1/8]` 全流程阶段编号

同层邻域保护在 `optimize_drawing=True` 时保障同金属层图形不接触、不短路，跨层过孔与焊盘的容差由用户设定的「容差（默认 0.05 μm）」控制。错峰自动排队在多窗口同时指向同一任务数据库或同一 Output 目录时仍由文件锁严格互斥，避免写入冲突。本轮在 Linux 环境完成真实 GD55 64 封装性能剖析与 72 项回归验证，Windows 端多窗口错峰与整板实测待用户侧确认。

## V140 边界拖动与实测反馈

边界投影加速不代表复杂网络的整帧刷新率。分层输出遇到普通写入错误会恢复旧报告，两个独立文件无法保证掉电时同步提交。

## V139 极端补线区普适修复、计算缓存与 DXF/OAS/GDS/工程保存深度提速

当单条补线区压穿后导致刚体凸出到两截面凸包之外、触发异网接触或产生额外孔洞时，仍按安全合同阻断并保留诊断。远端新推送的 `origin/v1215`（`d54766c`，仅涉及 `RealDataAnalyse/layer_runner.py`）按协作分工保留给并列 RealDataAnalyse 窗口处理。本轮在 Linux 环境完成 A12 316 组极端姿态复测、导出保存基准及 100 项专项回归验证，Windows 端 EXE 打包与实机体验待用户侧确认。

## V138 RealDataAnalyse 合入 v1215、斜线两点优化、默认选项、Excel 重读与双启动加速

打包后的 `RealDataAnalyse.exe` 通过 `main.py` 启动后端时，依赖目标目录虚拟环境（`.venv`/`venv`）、环境变量 `DIE_SHIFT_PYTHON`/`RDA_PYTHON` 或系统 `PATH` 中的可用 Python 解释器。本轮在 Linux 环境完成 58 项专项回归、斜线与 256 封装合图基准验证及源码打包发布，Windows 端 EXE 打包与现场实测待用户侧确认。

## V137 小圆点边界线刚性平移优先级、显示完整性修复、重构良率提速与 EXE WinError 5 修复

当小圆点相邻两侧显式设置相反大位移导致中心围合轮廓自相交或翻转时，仍按合同仅缩减运动侧位移比例（静止边线始终零位移）并保留诊断，最终铜继续接受完整连通与 DRC 核验。本轮在 Linux 环境完成 A12、SH22、10,368 合成组合及 52 项单元回归与源码发布验证；Windows PyInstaller EXE 构建及实际 Windows 环境下 `WinError 5` 复现验证待用户侧确认。

## V136 过孔同形嵌套 Cell、图纸优化参数与加速、DieShiftAnalyze 管道修复

过孔同形归类仅识别整格平移等价（含绕向与顶点起点差异）的完全相同形状，不合并发生微小旋转变形的过孔以保证 100% 整格保真。本轮在 Linux 环境完成专项回归、基准验证与源码打包发布，Windows 端 EXE 打包与用户 SH22 GUI 后台良率实测待用户侧确认。

## V135 共点边线和内置 KLayout

局部位移无法同时满足全部边线约束时允许限幅提示。合成铜面组合检查不能代替实际图纸 DRC。手工安装路径保留在本机，不随工程迁移。

## V134 RealDataAnalyse 总耗时持久化、阶段性写图与「图纸优化」

从已部分封存的中断任务续算时，阶段性写图仅在新启多段任务生效，续算任务自动回退至批后原生 C++ `compose()` / 流式 `compose_streamed()` 合图。本轮在 Linux 完成专项回归与源码打包发布，Windows 端打包与整板实测待用户侧验证。

## V133 RealDataAnalyse 多实例自动排队、原生高速合图与全场景续算恢复

若用户手动在外部提前打开了独立的 `DieWarpStudio` 窗口（非 RealDataAnalyse 子进程启动），`recycle()` 仅发送 `app.shutdown` 而不会强杀外部进程。本轮在 Linux 环境完成专项测试与源码发布，Windows 端多实例实测与构建待用户侧确认。

## V132 RealDataAnalyse 任务表坐标/筛选与终期 OAS 合图保存提速

任务表筛选在超大账本（数万行）下走 SQLite `json_extract` 扫描；若后续需要毫秒级筛选数万行，可在任务数据库新增持久化 `has_error` / `has_fail` 索引列。本轮在 Linux 环境完成专项回归与源码打包发布，Windows 端构建待用户侧实测。

## V131 RealDataAnalyse 常驻栏 ERROR 封装数显示

本轮在 Linux 环境完成专项回归及外部双芯片大板 4 封装抽样端到端验证，完整大板与 Windows 端打包由用户后续实测确认。

## V130 RealDataAnalyse 整理加速、内存恢复与真实中止原因

`Transport.recycle()` 依赖 `DieShiftAnalyze` 的 `app.shutdown` IPC；外部 `DieWarpStudio` 后端发生内存不足时仅执行取消与降级参数持久化，不主动关闭外部进程。本次在 Linux 环境完成专项回归，未在本机执行 Windows EXE 打包。

## V129 切口与量测统计

切口规则使用名义几何。电连接成功仍可能因切口 DRC 影响所有姿态的联合良率。日志中的测量异常不等于重构失败。

## V128 量测配准与动区保留

无 TransRecord.csv 时必须有可靠的 Partition0 理论位置。配准或芯片身份不明确会拒绝导入。附件 FX_XD46 在 Linux 下使用外部 DieWarpStudio V22 验证四个封装，没有整板出图。

## V127 分支整合

Die Shift Analyze 与 RealDataAnalyse 采用 NoLock 启动方式，源码和打包程序均免授权。分层补偿入口为 RealDataAnalyse 的 LayerCompensation 后端。分支缺失的求解器已按接口补写至 `RealDataAnalyse/rigid_engine`，按名义铜归属校验孔口和边距，出图后再次读取 OAS 验证。原分支所述六层 SH22 和物理配置未随分支提交，随包 SH22 为原有重构工程。验证使用临时构造的完整分层图纸。见 [V127 使用说明](V127_使用说明.md)。


外部 DXF 若仅给出共点三角区的外侧 C 线，会按实际源铜推断不可见的共点位置。需要精确保留这一位置时，使用包含截面信息的本软件 DXF。若输入缺少必要的封装或芯片边框，仍可查看重建轮廓。

V122 的「预演无法显示」若伴随 `STATIONARY` 未赋值异常，可使用 V123 打开原工程继续预演。

共点边线的相反随动要求可能使局部铜形折叠。遇到该姿态时缩减局部额外位移并保留诊断，后续连通和 DRC 核验继续检查最终铜。

整批公共铜取决于实际成铜的共同外边界。包含更多极端姿态或失败线路时，可共享固定 RDL 会减少。

- 环路过渡极短时，挤压姿态可能需要在运动侧额外铜区吸收位移。固定端保留原位，尺寸或间距冲突继续通过 DRC 报告。


- 共用位移场用于单个 DIE 驱动且带固定端的环路铜。多 DIE 与显式端点约束产生真实几何冲突时，仍保留失败及 DRC 诊断。


V113 实测输出支持边界精简、边缘优化与紧凑编码。四象限案例位于 `Jobs/SH22_四象限验证`，机台文件放入项目的 `RealDataAnalyse/Excel`。

## V112 四象限项目

四象限导入要求冻结工程的名义 DIE 相对坐标与机台坐标相符。案例使用配准后的 SH22 验证工程。无芯片条目的网格保留审计位置。

- XD46 的 V106 日志和 SH22 的 V109 日志均未写出触发异常时逐颗 DIE 的完整姿态，原机失败样本无法从旧日志精确回放。

- V110 修复的是组装发生布尔异常后的二次异常。几何内核遇到仍无法核验的情况时，程序保留错误和每颗 DIE 的抽样姿态，便于用原输入复现。

- 强制结束进程或断电时，尚未封存的在途封装需要补算。分次封存的 OAS 如包含不同的公共铜，会分别保留对应的公共 Cell。最终合并需要能读入各段 OAS 的可用内存。

- V108 已处理 SH22 连通补偿阶段的分区自相交。几何内核仍无法完成的布尔运算会保留异常和调用栈，便于按实际姿态复现。

- 实测 OAS 的体积取决于共有图形与余铜边界的复杂度。拆分产生的细碎余铜可能使短批次文件增大。固定 RDL 无法在输出格点上安全分割时，按实际轮廓写出。关闭「结果图纸压缩」时，各位置按原方式写出完整封装几何。

- V95 使用随良率级别加密的正态分层与统计置信界。任意极窄或不连续的失效区域仍可能未解析，软件保留相关 DRC 并标记门限待确认。孔后没有连续源铜或会造成边界交错时，允许拖动范围在有效截面处结束。

- V92 的生产良率与逐动区或逐规则来源概率为抽样估计。稀有事件在默认积分精度下可能无法判定达到良率门限，保留置信上界和 DRC 记录。仅含文本的 OAS 层保存字符串和位置，OAS TEXT 不保留 GDS 的字形比例及旋转。
- DXF 的零宽开口和歧义标签按导入规则保留警告。遇到输入坐标超出指定整数网格时会自动放宽最小格点，实际网格写入运行信息。

- V91 的调试授权绕过只面向开发机：源码 CLI 在 `DSA_DEBUG=1` 或 `DIESHIFT_SKIP_LICENSE=1` 时跳过 `.lic`；打包 EXE 仍需 `DIESHIFT_ALLOW_FROZEN_DEBUG=1`，普通分发不得设置这些变量。

- V90 的 DXF 折线修复默认开启（1°），会删除接近 180° 的中间折点；需要逐点核对 CAD 原始节点时请关闭该选项。DRC 切口检查依赖重构预演产生的切口信息，没有重构结果时不会报告该类条目；逐图形线宽线距旧入口已删除，旧工程中的该字段会被忽略。

- V88 的 `DSA_DEBUG` 调试授权只面向开发机：源码运行直接生效，打包 EXE 必须额外设置 `DIESHIFT_ALLOW_FROZEN_DEBUG=1`；普通分发不得设置该变量。`openssl_compat` 仅清理无效 `OPENSSL_CONF`，不会修复系统 OpenSSL 安装损坏。
- V87 逐网络规则绑定名义成员轮廓；同网络几何或连接发生变化后，新身份需重新确认。DXF 的无宽开放线无法直接作为有效铜面，导入时通过 KLayout 的多段线、闭合容差或原图线宽确定面。无 KLayout 时原生 DRC、重构、普通 DXF 导入、动静区和实测暂不可用。

- V86 控制台诊断用于源码启动。若同目录或 `dist` 已有 EXE，启动脚本优先启动 EXE。已有 Python KLayout 模块通常优先使用。排查桌面后端时可设置 `DIE_SHIFT_NATIVE_BACKEND=desktop` 和 `DIE_SHIFT_KLAYOUT`。

- V85 手动边界可贴近至与过孔相切（会切过孔盘环形包围区），此时候选不再满足矩形平移连续概率证书，按有限离散与最终 DRC 复核；自动动区仍从孔盘外缘开始。失败姿态只显示随动/固定刚体铜与动区虚线，严格制造输出仍拒绝。XJ88 的 `(5,-800)`、`(408,-398)` 已在全部 27 个离散极端复核为整块静止。
- V82 未合入 `/home/niubi/Download/CRT.7z` 中的遗留异形 DXF 导入适配（`DIE*` 混存边框与圆孔、`_A_1/_A_2` 与非标 `RDL_A_1` 命名及 3 万余片 `PKG` 矩形聚合等），按优先级暂缓以便 V82 按期发布；现行 ABC 动静区 DXF 读写合同不变。
- V81 如遇公钥缺失，先运行 `LicenseManager_BUILD.bat` 后在签发工具生成密钥。更换网卡地址时，如果原绑定 IPv4 已不在本机网卡上，需按当前 Machine ID 重新签发逐机许可。
- V75 的联动边界受各线路可用截面限制。一处越过端孔或找不到合法截面时，保留最近一次有效草稿，实际型变冲突仍按当前姿态核验。

- 与真实端孔或既定刚性归属界面连在一起的铜段仍受这些位置约束。任意复杂几何的型变受连续性、净距和通道空间限制，实际冲突须依据当前姿态的日志和规则诊断处理。

- V73 对框选后仍找不到有效截面的局部，以及姿态下出现的同网非名义接触保留失败诊断。这样的姿态须修改动区或布局才能用于有效铜输出。
- V72 已验证 SH22 的指定局部可构造动区。其他偏移和邻网仍可能产生真实间距、短接或其他 DRC，按实际姿态报告。没有工程记录的外部 DXF 只能恢复可从轮廓识别的分区，不能恢复生成该轮廓的随动策略。
- V71 动静区输入在无注释的外部 DXF 中仅能确定含 `_A`/`_B`/`_C` 轮廓的层为 `固定RDL` 并补齐缺失的封装/芯片边框，其他未出现在 DXF 中的层继续保留软件当前用途；含 V71 注释的 DXF 会完整同步所有层用途、层序与输出补偿。

- 实测平铺 OAS 按封装位置直接写入重叠或重复的图形，重复封装可能比共享 Cell 的文件更大。平铺诊断多边形按输出 DBU 保守量化，格点以下的细小角度受文件精度限制。

- GD55_1119 的 5/0 第 25 个图形在所附工程的零位配置下会产生两个动区。V57 历史测试要求为一个。已用独立 V66 标签检出复现，V67 的输出补偿不更改该布局。

- V66 实测零位 DIE 跳过在 GD55、GD55_1119 与 SH22 上通过零 XOR 及 DRC 目录一致性校验并伴随异网碰撞自动回退，但大批量生产仍应以实际产线数据与 Windows 端验收为准。多动区单金属编辑在超大规模铜面上已改为后台异步草稿刷新以防主线程卡死，完整重构计算耗时仍与几何复杂度和规则数量相关。

- 自动重试重建未提交批次期间，进度条保留已经达到的完成数，等补算追平后继续更新。批次与提交的诊断信息仍可在任务日志中查阅。

- V63 原图直出按用户阈值使用名义铜与边框，该封装的实测姿态未经 DRC 或连接检查。阈值只处理测量完整的封装。旧版生产格式任务需要重新创建，才能使用按实际与理论中心差值判断的阈值。
- 「忽略测量失败」未勾选时会采用机台失败行填写的零值。该数值用于输出，实际芯片位置或旋转仍以有效测量为准。

V48联合功能与源码验收见[V48验证](V48_VALIDATION.md)，预演算法基线见[V47验证](V47_VALIDATION.md)；V45历史记录见[V45验证](V45_VALIDATION.md)。全层DRC覆盖范围扩大，首次规则扫描可能比旧接口窗口检查耗时；未完成时显示检查中，不复用错误姿态坐标。V49尺寸容差同时用于包围量、机械净距和铜边距。原图规则不合格可使重构模型良率为0，不能当作电连接适配率。

V44联合验收见[V44验证](V44_VALIDATION.md)及[全部离散电连接记录](V44_CONTINUITY.json)。V43历史验收见[V43验证](V43_VALIDATION.md)。上一版实图基线见[V42验证](V42_VALIDATION.md)与[详细数据](V42_cases.json)，不能直接当V43实测输出的最终验收。历史问题在对应Git标签保留。

- 三个实图的全部需要追溯接口已覆盖，但部分极端仍有规则失败、折叠或连接候选失败。不得把覆盖率、几何有效或绿色区域当成生产良率。
- 多端合并域采用连续位移场；圆弧选项在多端域使用C1权重，不是任意多端精确圆弧。复杂回路、多DIE共网、窄区域仍可能需要人工调节或后续候选优化；最终仍不可行时显示局部断连诊断，严格制造输出拒绝；显式实测部分输出只保留正常铜并标记被删失败范围。
- 有限离散/网格不等于连续空间穷尽；灰色必须有充分概率上界，未知仍保留风险。
- 首次规划、新的强制/工艺配置和完整统计仍可耗时；局部拖动与缓存优化不构成整体速度或30 FPS保证。后续优先缓存跨DIE组合内重复的分支组装，再以相同几何/规则测量独立原生进程收益。
- V63 复用已建立的重构名义分区及边界线段。首次读取和最终全层核验的耗时仍取决于源图纸和规则规模。
- V64 关闭整孔盘圆点后，需要在图形上找到可分离孔盘和余下动区的直线截面。极短的颈部或没有可分离截面的拓扑仍可能需要重新选择动区。
- V64 APD 规则导出已以 23.1 样例回读核对文件结构及 Region 名称，目标机器的 APD 区域创建、规则合并及实际 DRC 仍需在目标软件回读确认。
- 旧通用ABC后端遇到极小退化边会拒绝偏移铜输出并保留旧文件。V42产品入口固定输出名义零位，三个实图文件均通过闭合/重复/重合检查。
- 结果侧车需与工程一起保留；缺失、损坏、版本/几何/参数变化、未完成时恢复设置并重算。新工程图纸采用项目内相对路径、结果位于Cache；旧工程的外部绝对引用换电脑可能需重新定位。持久快照与运行缓存清理不同。
- Windows托管验证不替代工厂离线镜像或物理GPU验收。保留CPU回退，本轮没有GPU提速证据。V41曾有一次未重现Linux退出异常，检查器继续按退出码和错误日志判定失败。

- V49实测逐姿态返回完整DRC/连接位置目录，不计算无关姿态或概率；严格输出与显式部分输出必须明确区别，不能忽略失败事实。增量内存预算非操作系统硬隔离。当前输入/输出以物理多边形为主，不保留原GDS/OAS文字、属性和命名层级。接口详细边界见MEASURED_OUTPUT_API。
- nul7123（附件名nu17123）指定（7379,2933）的长单向死区在提供的保存状态/偏移探查中尚未完整复现。已修正倾斜柄点击位置引入的弧长偏置；邻近真实柄向下2/5/10μm均正确运动。不能据此宣称用户原工况已逐步复现；后续优先取得具体姿态和边界设置复查。

- V44 RealDataAnalyse的产线Excel模板尚未提供；当前.xlsx列映射和GD55合成例不代表任意Excel自动识别。旧.xls需转换。未提交OAS崩溃后整批重放，尚无跨进程几何检查点。仍存活但无响应的服务不能安全强杀，任务持久保留等待人工处理。用户修改冻结工程须新建任务，不能混用旧记录。
- 新增用户明确授权随包公开的GD55图纸/工程/合成Excel；小偏移链路案例不代表原工艺输入范围全部适配。最终发布验收见V44_VALIDATION。

- V44本地5bab2c7干净回归中，gui_v42_saved_process在保存完成后的子进程关闭阶段出现一次无Python栈的Linux原生Segmentation fault；聚合正确判失败。同用例独立重跑未复现。Windows实际EXE重复启动/退出通过，不据此宣称Linux问题已修复。

- V44新增连通补偿仍是有界几何搜索，不是任意平面拓扑的完备求解器。不可移动异网端孔相碰、封闭阻挡等可能无可用解；明确拒绝提交比伪造连通图形优先。正面积电连接通过不代表最小包围量、线宽或线距通过。跨网络补偿启用时需联合核验，首次完整目录仍可能较慢。

- V46客户端支持项目目录内相对输入/配置迁移；已创建SQLite任务仍绑定原路径及冻结身份，移动项目目录后需新建任务。该限制避免复用其他目录的旧回执；旧输出与任务文件不删除。项目必须包含明确的工程JSON和目录内图纸；历史平铺工程先由主程序另存到项目文件夹。

- V46：nul17123首行圆点拖动原生崩溃已复现，私有查询几何修复后通过重复真实Qt与Windows源码构建回归。此前的单次Linux退出异常不能据此一并宣称修复。(8633,2284)控制线错位是显示界面提取混入源外轮廓，不是更改原始铜绕过DRC。

- 重点模式为所选代表单元内归一化条件概率，未选组合不参与、也不标成通过；全部模式的有限网格也不是连续空间穷尽。代表单元中未采到的细小违规仍受离散精度限制。

V47：重点改为同步逐DIE覆盖，不再覆盖所有近远配对；跨DIE相对运动需选全部。快速实测ready不是方案评估通过。V47当时不做完整尺寸DRC；V49已增加指定姿态完整DRC，仍不提供概率或生产签核证书。详细新增验证与限制见[V47验证](V47_VALIDATION.md)。

- V48计划在创建时固定工程配置和输入摘要，执行前输入变化会失败，须重新创建。Cache中的历史OAS为追溯保留，长期运行需按产线保留策略管理磁盘容量。计划快照实例与原工程实例相互独立，不自动接管任意已打开窗口。所有任务可安全停止；无计算超时不代表无网络连接超时。

- V49主程序14项与客户端8项的联合验收见V49_VALIDATION、V49_CLIENT_VALIDATION。旧曲线拖动长流程在并行联调负载下曾超过600秒，已减少分析帧序列化、缓存实际局部修复并优化可见图搜索；共享求解器的联合场景串行，逐源并行保留，最终干净源码已在原600秒限时通过。超大穷尽组合仍可能耗时，不承诺固定帧率或全局路由最优。

- V49目录首次并发建库的SQLITE_BUSY已定位并修复，采用短写事务门控及可取消、有界锁等待；超时可由客户端整批恢复。最终源码已完整通过；最终修复头的Windows六轮验收依用户直接发布指令停止，未计作完成，且未做发布后回下载复核。详见V49_VALIDATION发布范围。


V50：旧同步重点目录已被完整DIE配对覆盖替代。729行覆盖三颗27状态DIE的任意两颗配对，并不等于19683个整包组合或连续空间穷尽。手工框内可能没有能分离真实端点的区域，此时严格保留范围并局部报连接问题，不擅自扩大。不同网络物理接触不能靠关闭尺寸DRC转为制造成功。

V50本机集中检查中空几何局部输出与实际值量测耗时问题已修；首次失败轮的关闭超时仍记录在V50_VALIDATION，修复后真实六封装客户端退出0。尺寸实际值只对可可靠量测的条目显示，无法量测为—，批量不计算表格专用数值。物理GPU和产线Windows镜像仍未实测。

V51：多端铜仅显示一个近端控制柄，不将其他电气端口移除。nul7123 已检查生成的边界几何；实际操作人员在工厂 Windows 设备逐端拖动的反馈仍待验证。

V52 极端组合是预筛后的有限姿态。未入选的姿态仍可能成为最坏情况；要求完整离散覆盖时使用「全部组合」。短边过滤遇到无法形成有效铜轮廓的情况记录源位置；输出会拒绝无效轮廓。

V53 在 nul7123（6924, 3397）区分显示接缝与真实断连。旧绘图在一些姿态遗漏电连接补偿铜，已改用最终铜绘制。复现集中仍有真实断连姿态，保留诊断状态与局部失败标记，按现有规则禁止当作成功输出。

V54 已复核 nul7123 三个目标铜形的零位、同步和反向代表姿态。其他组合和工艺配置仍须以该次完整 DRC 与实体连接核验为准。相接为单点的铜块仍不能判为连通，未能生成有效实体补偿时继续记录局部失败。


V55 在 GD55_1119 名义零位复核了四个指定位置的动区和控制柄。两组额外反向代表姿态仍分别有 3 和 6 个实际连接失败引用，继续由完整连通检查标记。现场验收以当前规则和所选组合目录为准。

V56 在 `Jobs/GD55_1119` 上复核了 `(670, -1854)` 跨缝拖动、`(1211, -1769)` 跨拐角拖动/删除/左边框选、框选十字落点标记、关闭自动计算时的图形/过孔/选框即时标记，以及 `5/0 #24` 视野外弹窗自动隐藏与快速点击。单张复杂铜面在冷规划与非零姿态下仍有可继续优化的空间；工厂 Windows 环境实机体验与大批量实测仍需以现场实测为准。

V57 在 `Jobs/GD55_1119` 上复核了 `(-1858, 237)` 与 `(-1149, -229)` 随动诊断与固定过孔联动、 `(-1875, -2227)` 消除虚假内角 DRC、 `(-1696, -2198)` / `(-1698, -1919)` 合并为单动区且无边界交错、低概率极端低亮样式、忽略自动删动区、多步待算标签及层叠表「选中」列。`GD55_1119` 在固定过孔联动关闭时，DIE2 极端角位仍存在 7 处固定过孔物理失联，须按工艺实际情况开启联动或调整设计。

V59 的 SH22 批量验收使用合成姿态。相向／背向偏移会产生真实空间冲突。程序在有限候选内争取保留孔盘，仍可能存在尺寸违例或找不到可维持拓扑且无短路的铜形。实测输出用 `ERROR`、`ERROR2` 和 `FAIL` 保留这些信息；严格制造输出仍需通过连接核验。参考 [V59 使用说明](V59_使用说明.md)。

V58：生产样表表头没有注明长度单位，默认按毫米解释。若来源为μm，项目配置填写 `measurement.scale_um=1` 后重新创建任务。未提供同一套真实多芯片量测与配套工程，SH22用合成数据验证。诊断层表示实际测量姿态的几何或连通问题，结果须按现场工艺核验。

V60：如果全部理论匹配候选同样成立，软件需要可区分的机台理论中心或正确的工程图纸，避免将不同芯片的实际姿态互换。旧目录顺序设置仅用于警告。

V61：参考边框之间若存在正长度共边，完整独立闭合与线段唯一两个条件无法同时满足。动静区 DXF 在这种输入时明确报出并保留现有文件。同一参考层完全重复的闭合轮廓只输出一份。
- V67 的补偿属于输出后处理，DRC 与实测问题目录仍基于补偿前原始检查。正负补偿可改变最小线距、孔盘或连接，工艺签核需针对输出几何。
