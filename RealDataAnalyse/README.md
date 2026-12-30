# RealDataAnalyse

Windows 中文图纸路径需要 gdstk 1.0.2 或更高版本。工程文件夹、测量文件及芯片目录、工作表、模板路径与输出文件名可使用中文。实测结果可保留模板内的中文图层名和标注。

与 Die Shift Analyze 同包发布的 Python/Qt 实测客户端。Windows 双击项目根目录或 `dist` 中的 `RealDataAnalyze_RUN.bat`。启动脚本优先使用同目录或 `dist` 中版本号最高的 `RealDataAnalyse_V*.exe`（并兼容旧版 `RealDataAnalyse.exe`），源码模式使用现有环境的 Python。根目录 `BUILD.bat` 一次构建带当前版本号的 `dist/Die_Shift_Analyze_Vxx.exe` 与 `dist/RealDataAnalyse_Vxx.exe`。两个 EXE 都是无控制台的 GUI 程序，保持同目录；只在同目录寻找预演软件，不检索系统其他程序目录。构建会将随包 `Jobs/GD55` 复制到 `dist/Jobs/GD55`，已有同名项目不会被覆盖。

## 项目文件夹

点击“选择项目文件夹”，例如根目录 `Jobs/GD55`。文件夹应包含唯一的 Die Shift Analyze 工程JSON及其相对引用的 GDS/OAS。客户端自动将 `RealDataAnalyse/Excel` 下的测量文件加入界面，读取该项目保存的勾选项、列映射与资源设置，并通过本地 IPC 联动打开对应工程；服务未运行时启动同目录程序；根据工程路径和实例身份匹配已有窗口，不自动切换其他窗口工程。同工程多个实例时应明确选择IPC入口。连接与启动按钮成功为绿色，失败为红色；详细原因在底部进度条及可选信息输出内。

Die Shift Analyze 新建项目时创建下列目录。将每颗DIE的Excel放入 `RealDataAnalyse/Excel/`，将固定切割道或MARK的GDS/OAS放入 `RealDataAnalyse/Template/`。模板目录只有一份图纸时，客户端可自动选用。已有项目首次选择时会补齐目录。

```text
项目/
  工程.dshift.json
  源图纸.gds
  Cache/                        预演软件工程缓存
  RealDataAnalyse/
    Excel/
    Template/
    Tasks/                      任务运行记录
    Output/                     最终 OAS 与配套 Excel
    Cache/                      中间文件、历史 OAS 与诊断目录
    logs/                       客户端、IPC 会话和子进程日志
    RealDataAnalyse.project.json
```

客户端设置以项目根目录为基准保存相对路径。添加外部Excel时复制原文件，相同文件名而内容不同会加摘要后缀，不覆盖原数据。删除表格行只移除引用。旧项目仍可读取原位置的输入，已有任务可沿原记录和输出路径续算。新建任务使用 `RealDataAnalyse/` 内的记录和输出目录。工程和输入可整目录复制到另一电脑，迁移后需在新位置创建任务。IPC认证入口属于本机服务信息，保存在用户私有目录。

## Excel到OAS

生产测量把芯片目录直接放在 `RealDataAnalyse/Excel/` 下，或保留解压产生的一个外层目录，例如 `Excel/Partition0/101`。每个芯片目录里的 CSV/XLSX 均参与合并。软件按理论芯片中心匹配图纸位置和封装，按实际全局中心与测量转角生成 OAS。样表默认坐标单位为毫米，内部为 μm，角度为度。可在项目设置 `measurement` 中配置 `scale_um` 与 `match_tolerance_um`。旧工程顺序与实际匹配不符时提示警告。

**无 TransInfo 多 Partition 仅统计模式（V181+）**：当输入目录缺少 `TransInfo.txt` 坐标换算文件、仅包含多个 `Partition*` 分区目录（如 `Partition1`～`Partition4`，可含参照目录 `Partition0`）时，软件自动识别为 `partitions_only` 仅统计模式并在「信息读取」页显示提示条；点击启动计算前会弹窗警告确认，用户选择「继续计算」后逐象限、逐封装计算以查看良率与失效分布，正常输出良率报表 Excel、芯片失效检查 TXT Map、实时/最终状态 Map 截图及方案二补偿表，**不输出正式 OAS 图纸文件**（自动跳过 `CBlockJoin`/图纸优化/模板合并并清理临时缓存）。

同姿态重复记录可合并，偏移可从有效中心恢复。坏行与无法完成配对的单个封装会跳过，其余封装继续创建任务。进度条和任务页显示跳过及警告计数，任务数据库的 `events` 保留完整文件与行号。旧式 `Measurements` 流程仍可使用。

新项目的「忽略测量失败」默认不勾选。失败行按填写的「偏移X」「偏移Y」「旋转角度」参与输出，芯片中心取理论中心加本行偏移。勾选时跳过有芯片测量失败的封装。自动化导入 JSON 使用 `skip_failed_measurements: true` 跳过。已有项目和任务沿用保存的规则，采用的失败行会在任务日志标记。

1. 选择项目文件夹，等预演软件完成图纸加载和实测连接快照冻结；V47不自动进行完整方案评估或良率计算，首条偏移命令才准备路径。GD55随包提供工程、图纸与三份合成Excel，客户端不再提供生成示例按钮。
2. 在Excel表格勾选要使用的文件；每颗DIE一个Excel。可添加或删除行。
3. “Excel列映射”标题左侧checkbox默认勾选，所有文件共用一份映射；取消勾选后，点击上方Excel行切换并编辑该文件自己的映射。各文件可有不同的工作表、表头行号和列名；切回共用模式不会删除已编辑的独立映射。映射和模式随项目保存。长度为μm、角度为度；中心XY成对提供，留空沿用工程中心。未提供真实产线模板，当前适配器支持.xlsx，旧.xls须先转换。
4. 在“连接与工程”底部核对DIE数量、并发线程、内存、重试和超时。线程和内存默认0（自动），超时默认0（无计算超时）。生产导入根据芯片目录数自动设定DIE数量。旧式数据按文本封装ID匹配各DIE。全零测量保留，现有任务记录不会覆盖。
5. “运行 / 继续补算”生成最终OAS，保存成功后弹窗显示输出路径。改变勾选项、映射或DIE数量后须新建任务。

底部进度条常驻显示开始时间和总耗时，运行期间每秒更新，结束后保留最终耗时。批量运行显示已完成封装数和总数。自动补算期间保留已达到的计数，输出成功后填满。悬停可查看结束时间。信息输出默认隐藏，通过进度条左侧无文字复选框展开。

勾选「忽略重构」才可设定三位小数的 X/Y 位移（μm）和旋转（°），默认关闭。封装内每颗 DIE 的绝对位移与角度都严格低于各自阈值（且无方案二→方案三 `rigid_base` 覆盖）时，方案一与方案三均直接跳过冗余重构并在最终拼版阶段摆放单一共享原始图形 Cell（`G_ORIGINAL`）`SREF`（即便关闭「结果自动建Cell」亦不展平展开，同时支持在启用「图纸优化」时对 `G_ORIGINAL` 执行共线点清理与同容差边界优化），显著减小最终大板 OAS 体积；SQLite 台账、良率报表、TXT Map 与运行日志完整保留命中计数与占比。自动化运行 JSON 可选 `bypass_enabled` / `bypass_limits: [X, Y, 旋转]`。

「姿态量化分桶」默认关闭，位于「忽略重构 / 忽略DRC」下方。勾选并设定 X（μm）、Y（μm）、旋转（°）三个正步长后，系统对无 `rigid_base` 且未命中「忽略重构」的待重构封装按每颗 DIE 相对偏移/旋转四舍五入量化到步长网格（最大单 DIE 姿态量化偏差为 ±步长/2，建议结合过孔 overlap 余量谨慎开启）。同桶内多个封装仅向后端提交计算 1 次，其重构结果封装为共享 Cell `G_BIN_<hash>`（归入 `G_` 共享前缀，关闭「结果自动建Cell」时亦不展开），同桶其余封装直接以 `SREF` 摆放在各自理论封装原点；SQLite `packages` 表、良率报表 Excel、TXT Map 与运行日志仍完整保留每颗封装的真实实测偏移/旋转、所属 `bin_key` 及桶压缩比，ERROR/FAIL 桶成员状态同步记录并在启用「不输出失效封装」时完整剔除。项目配置保存在 `controls.pose_bin_enabled` / `controls.pose_bin_limits`，无窗口 CLI 支持 `--pose-bin-limits X,Y,角度` 与 `--no-pose-bin`。

「图纸优化」在 V180 将圆弧重采样升级为双侧平衡半径（Minimax）算法并增强非圆平滑曲线的少段数 + 弦中点法向半偏移探测，保持严格 `<= tol_dbu` 双向偏差、绕向与同层防碰触保护，在 `0.10–0.50 μm` 容差下相比传统内接圆弧进一步减少约 21%–27% 顶点数。`RealDataAnalyse.startup.json` 全通道支持透传 `result_options`、`bypass_enabled`/`bypass_limits`、`skip_drc_enabled`/`skip_drc_limits`、`pose_bin_enabled`/`pose_bin_limits`（新工程/未启动任务优先生效，未完成续算任务严格沿用冻结配置），且方案二+方案三级联中方案二共享物理层 Cell（`RDA_LAYER_*`）无论是否勾选「结果自动建Cell」均严格以 `SREF` 保留而不展平。

「结果自动建Cell」默认关闭。勾选时每个封装只建一个 Cell。右侧的「结果图纸压缩」默认勾选，将整批封装在同一相对位置完全一致的图形集中到唯一的 `G_COMMON`，每个封装位置引用一次。平铺时引用写在 TopCell，逐封装建 Cell 时引用写在对应封装内。变化图形和诊断标记留在各自位置，模板图纸使用独立 Cell。项目保存上述开关，继续任务使用各自的已记录设置。自动化可分别传入 `create_cells` 和 `compress_output`。

固定 RDL 按最终输出铜面识别未变化的区域。即使封装中既有名义直出，也有偏移后重构，处于相同位置的铜面仍可复用。分割出的铜面和余铜须在 OAS 格点上完整还原各封装的实际形状。

「实时命令信息」仅在标签页打开时刷新。隐藏期间继续写入项目的 `logs/IPC-conversation.log`。

「信息读取」中的三个勾选框控制 Excel 文件、列映射和 Mark 信息的显示。列映射默认收起，导入仍使用已经配置的映射。Mark 信息当前提供预留表格和模板图纸入口。任务创建、恢复和「忽略测量失败」位于「任务运行」。

「忽略DRC」默认关闭。全部 DIE 的绝对偏移与转角均严格低于阈值时，仍按实测姿态重构，跳过普通 DRC，并保留连通、异网接触和禁布区核验。符合原图直出条件的包优先按原图输出。自动化运行 JSON 支持 `skip_drc_limits: [X, Y, 旋转]`。

进度条显示 FAIL 封装数。点击「安全停止」后等待在途封装完成并封存。完全关闭客户端和后端后，重开原项目并点「运行 / 继续补算」，程序校验封存图纸，只重新提交未封存的封装。异常退出前尚未封存的封装需补算。旧 OAS 保留到新结果通过校验。

## 恢复与数据边界

SQLite WAL/FULL保存输入摘要/源行号、任务状态、回执及事件；输入按文件并行、封装在磁盘关联，提交Future有界，界面每页200条。日志8MiB轮转保留8份备份。停止在安全点取消自己的批次，不强杀几何线程。

崩溃后先核对PID创建时间和冻结工程身份，确认服务已退出才重启；仍存活而无响应时停止并保留任务。未最终提交的批次完整重放；不能按computed计数跳过已丢失几何。新OAS完成计数、CRC、摘要及旧目标保护检查后才原子替换。无法解释的几何错误不通过allow_failed绕过。每个指定姿态检查完整实际铜DRC与连接，不计算无关姿态或概率；已定位的连接失败仅在明确的局部输出策略下移除，输出成功不等于生产签核。

## 手动IPC与自动化

第二页保留16个命令及JSON参数编辑：ping、info、app.start、project.open、project.close、session.prepare、output.configure、preview.submit、export.gds、batch.begin、batch.submit、batch.end、task.get、task.issues、compute.cancel、app.shutdown。支持异步等待，批次ID/任务ID自动填入模板；项目和输出目录仍限定在所选文件夹。app.start使用同目录启动规则。

自动化兼容原有入口：`python RealDataAnalyse/main.py --import-data import.json --result imported.json`，导入JSON字段为paths、database、die_count、workers及可选profile、profiles（文件绝对路径到独立映射的字典）；随后 `--run config.json --result result.json`，运行JSON字段为database、endpoint、project、output及workers、memory_mb、retries、timeout。EXE接受相同参数。这些无界面接口保持兼容已有完整路径配置。

**完全无窗口模式（V165+）**：支持通过 `RealDataAnalyse_V*.exe --headless ...` 或 `python RealDataAnalyse/main.py --headless ...` 以严格零 Qt 方式直接执行项目体检（`--inspect`）、导入（`--action import`）、整版运行/续算（`--action auto|import-and-run|run`、`--resume`），支持 `--config` 配置文件（兼容 `RealDataAnalyse.startup.json` `"headless": true`）、`--log-format text|jsonl`、单文件日志 `--log`（默认日志名附带 PID 后缀 `RealDataAnalyse_headless_<pid>.log`）、原子 `--status-file`、原子 `--result` 与 `--cancel-file` 安全停止。完整参数与对接协议见 [HEADLESS_INTEGRATION_GUIDE.md](HEADLESS_INTEGRATION_GUIDE.md)。

**多实例并行隔离与工作台 V40 资源配额（V183/V184）**：支持通过 `RDA_DISABLE_GLOBAL_QUEUE=1`、`--no-global-queue`（或启动 JSON `"no_global_queue": true`）或自定义锁目录 `RDA_QUEUE_LOCK_DIR` 解除机器级 `global-compute.lock`/`global-finalize.lock` 串行阻塞，同时始终保留单任务 SQLite 租约锁与按入口隔离的 `<endpoint>.batch-run` 后端锁；全链路（含 `sealed_oas.py`、`rigid_backend.py`、`oas_stream.py` 与 `oas_fixed_copper.py`）严格遵守 `PLP_WF_WORKERS`/`PLP_WF_MEMORY_LIMIT_GB` 与启动 JSON/CLI `--workers`/`--memory-mb`（在启动子进程前注入环境且于 `session.prepare` 前转发 `output.configure`）；在 `DIE_SHIFT_WORKBENCH=1` 下完全隔离全局 `QSettings` 读写，自动清理已退出死 PID 残留的 `endpoint-project-*.json`、`endpoint-plan-*.json` 与 `endpoint-<pid>-*.json`，并在全部内部 `spawn` 子进程池前清除 `PYINSTALLER_RESET_ENVIRONMENT` 及固定 `OMP`/`OPENBLAS`/`MKL`/`NUMEXPR_NUM_THREADS=1` 避免重复解压 `_MEI*` 与 BLAS 线程风暴。

图形界面启动支持同目录 JSON 自动打开工程配置（`RealDataAnalyse.startup.json` / `RealDataAnalyze.startup.json` 或共用 `startup_config.json`，详见根目录 `docs/V149_使用说明.md`），并支持可选命令行参数 `--project <项目文件夹或工程JSON>`；未检测到配置文件时保持原有默认启动状态，无界面批处理模式忽略该配置。

## 实时命令和输出整理

成功后项目Output保留最终OAS及其配套的良率报表Excel与芯片失效检查TXT Map（方案二另保留 `*_compensation.xlsx`；V168起不再自动输出 `<输出名>_ERROR.xlsx`，旧有残留 `*_ERROR.xlsx` 自动归档至Cache/History）；中间OAS、partial、锁及导入暂存均位于Cache。旧结果和旧Output附属文件归档Cache/History，失败保留旧输出。每个表格下缘双线支持拖动高度，左侧行标题编号；封装记录实时刷新并展示各DIE偏移，长内容双击查看。

“实时命令信息”显示真实双向请求/回复和异常，默认2000行，可设100–10000。完整脱敏会话日志16MiB轮转保留5份；界面队列1000条，单条界面内容有上限。任务超时0不限制计算，连接仍有限超时。

## 问题封装继续与ERROR标记（V49）

批量明确请求配套预演软件的`omit_failed_regions`策略。无法重构的局部位置移除后，其他正常铜和后续封装继续输出；存在尺寸DRC但能够正常生成的铜保留并标记。客户端核对完整DRC检查、局部移除回执和实际标记计数，不把服务异常或缺失回执当成功。通信、磁盘或无法表示的非法几何仍保留任务进入恢复流程。

OAS内有实际名称为ERROR的数值层，默认从65535/0向下选择未占用层，不覆盖原图层。每个封装内的G_ERROR_封装名_DIE_编号子Cell直接保存对应DIE的矩形标记；跨DIE问题在相关DIE分别标注，无唯一DIE归属的公共问题在DIE_0。标记使用当前姿态坐标并随封装TopCell引用摆放。正常制造层保留原层号，ERROR为诊断层，输出完成不代表工艺通过。

完成记录显示“已输出（含问题）”及DRC、连接失败、ERROR矩形数；计划完成信息也保留问题计数。完整问题目录保存在项目Cache，`task.issues`可在IPC调试页分页查询，每页最多512项；单条回执仅附前128项，不代表目录截断。

随包GD55在项目的Excel目录下提供三份测量输入，每份只有Measurements。共有6×6封装及108组独立DIE姿态。客户端打开项目时自动发现Excel目录中的新工作簿，保留已保存的勾选与列映射。程序只读测量文件；计算参数采用项目内保存的DRC尺寸容差0.5 μm和最小图形面积1 μm²。已有用户项目不会被BUILD覆盖，验证新版案例请使用新源码包中的Jobs/GD55。

项目文件夹下方的“模板图纸”可选择GDS或OAS，载入成功后会保存项目相对路径。从项目外浏览选择时复制到Template目录。固定切割道、MARK图形及文字标记按模板坐标放入最终TopCell一次。任务重试、继续和计划核对模板摘要。诊断层避让模板使用的层号。批量ERROR使用四边多边形，角度在整数格点间会消失时，通过局部多边形的旋转引用保留实际方向。

批次根据封装数、CPU和内存预算选择线程或独立进程。工作队列有界，几何在独立计算路执行，OAS仍由一个有序提交端流式写入。运行日志记录使用的方式和实际并发数。

## 实测旋转与断开封装筛选（V50）

芯片边框由预演软件按各DIE实测偏移、旋转和实际旋转中心生成。ERROR使用当前问题的旋转矩形四角，客户端不重复旋转；跨DIE问题按同一实际几何分别标注到相关DIE的子Cell。

最终OAS另有FAIL层，只放存在不可修复线路断开的封装的真实封装边框，不放正常封装、仅尺寸DRC问题封装、芯片边框或铜。它随TopCell封装位置摆放，独立于单颗DIE姿态。任务、进度及计划完成信息显示FAIL封装数。缺少FAIL回执的断开输出会被拒绝，旧输出保留；旧版本未含FAIL的断开任务应新建任务，不能通过继续提交绕过此约定。

V58 随包 `Jobs/SH22` 采用实际生产目录结构，提供 400 个虚拟量测封装。普通 DRC 写入 ERROR，严重连接问题写入 ERROR2，封装断连的真实边框仍写入 FAIL。诊断多边形沿各问题区域自身的最小外包方向绘制。

## 分层刚体补偿接入（LayerCompensation，2026-12-11）

双击根目录 `RealDataAnalyze_RUN.bat`，从后端下拉框选择 `LayerCompensation`。不需要启动重构软件，也不使用 `DieShiftAnalyze_RUN.bat`。原来的两个计算后端仍可在界面下拉框选择。

选择项目文件夹 `Jobs/SH22`，点击「分层补偿设置」可查看或修改完整图纸、物理层号、各层禁用补偿、默认/特定孔口最小 overlap、RDL 最小边距，以及测量角度的正方向。按界面的「校验Excel并创建任务」和运行任务按钮，生成大板 OAS。修改源图纸或层映射后应重新创建任务。

分层补偿需要用户提供完整分层 GDS。分支未附 `SH22-layer-source.gds` 及对应配置，随附 SH22 工程用于常规预演。以下是外部分层图的映射示例。原 `sh22.gds` 与 `.dshift.json` 保留。完整图纸映射：1/0=RDL1，2/0=UBM，3/0=V0:1，4/0=V1:2，5/0=封装边框，6/0=DIE边框。UBM 固定，RDL1、V1:2 分层共享补偿，每个物理层只能有一组补偿量。配置文件为项目 `RealDataAnalyse/LayerCompensation.json`。支持单/双 DIE、连续的 N≥2 层栈，双 DIE 按面积识别主芯片。

### 测量数据和坐标

SH22 的 `Excel/101` 和 `Excel/102` 是两种芯片编号，不是象限编号。各有 `Measurements_1.csv` 和 `Measurements_2.csv`，每表200行；同一芯片的两个表覆盖上半板和下半板，每半板包含左右两个象限。合计800条芯片记录，配成400个双芯封装，四象限各100个。没有 `TransInfo.txt/TransRecord.csv`，因此走原软件的理论中心配对流程，而不是另一个带坐标变换侧文件的四象限格式。

CSV 表头为 `行,列,是否成功,理论坐标X,理论坐标Y,实际坐标X,实际坐标Y,偏移X,偏移Y,旋转角度`。坐标/平移原单位 mm，导入乘1000转 μm；角度是度。目录102匹配主DIE，101匹配副DIE，按理论芯片相对位置匹配，不按目录名猜顺序。上下半板行列号可能重复，通过理论中心区分封装。85 μm / 1.4° 等原始偏差保留，不截断到 ±15 μm / ±1°。

默认测量正角为逆时针，沿用原 RealDataAnalyse。内部 RE 引擎正角为顺时针，接口对 DIE 输入和补偿明细的输出进行正负转换。DIE 各绕自身名义中心转动，板段各层绕封装中心转动；大板放置位置按理论封装左下角计算。

### 计算、任务和输出

沿用原 `excel.import_files` 的导入、配对和源文件摘要校验。`Tasks/*.sqlite` 的 `measurements` 保存来源文件、行号和单芯实测姿态；`packages.payload` 保存封装全局位置与全部 DIE 姿态；`packages.result` 保存每层补偿、实际 overlap、边距和失败位置；`meta` 保存源图纸/引擎摘要、单位约定、进度及输出路径；`events` 保存导入与运行日志。

计算使用当前姿态的分层多尺度坐标搜索：不枚举8/64个端点。步长0.05 μm / 0.05°，每一项补偿的范围取两颗DIE该分量绝对值的最大值；禁用层锁为零，UBM固定。名义过孔与铜皮的归属固定；V0:1_down随DIE共同运动，不校核。按封装并行计算，最终仍经原逐孔精确计算及写出后 OAS 几何复核。合格判据为实际 overlap ≥ min−0.01 μm 且完整包围；RDL边距采用同一0.01 μm容差且不得出框。默认 min=15 μm，边距=30 μm。

搜索未找到全部达标方案不等于数学上不存在方案。该封装在制造 OAS 中仅输出900/0层 FAIL 矩形，不输出该封装任何制造铜皮；候选补偿及失败原因仍完整记录。不会自动扩大铜皮，也不会调用重构算法。当前检查覆盖既有铜皮对名义过孔的包围量及 RDL 对封装的边距，不包含完整线宽/线距/跨层短路制造 DRC。

最终结果在 `RealDataAnalyse/Output`。每次出图旁生成独立的 `*_reports_<编号>` 文件夹：`compensation.csv` 为逐封装逐层补偿表，角度与测量数据同一方向；`packages.json` 包含孔口最小值和不达标位置；`manifest.json` 包含输入/引擎摘要、参数、PASS/FAIL数量与OAS摘要。OAS校验完成后才原子替换目标，旧结果备份到 `Cache/LayerCompensation/History`。停止或失败不会替换已有图纸；重新运行任务将重新校核全部封装。

运行环境按 `requirements-realdata.lock.txt` 固定版本。重建时先以 Python3.12创建 `.venv`，再用 `.venv/Scripts/python.exe setup_realdata_environment.py` 显式安装；启动软件不会自动联网安装。安装包缓存于 `EnvironmentCache/wheels`。`IntegrationBackup` 保存此次修改前的原文件。

任务表以中文显示「已计算（达标）」「已计算（未达标）」「已输出（达标）」「已输出 FAIL 标记」。右侧为孔口/边距问题数量摘要，双击可查看各层补偿及逐孔实际值；不再直接显示内部 JSON。

首次整板验证：400封装完整配对，四象限各100封装；默认 min=15 μm、边距30 μm下，94个封装找到达标方案，306个未找到全部达标方案。最终OAS逐封装回读确认：94个保留完整层栈，306个仅含FAIL标记；DIE轮廓与实测姿态独立核对的最大写出误差0.000703 μm。此数量是当前搜索和阈值的结果，不表示306个封装已经被数学证明不可补偿。
