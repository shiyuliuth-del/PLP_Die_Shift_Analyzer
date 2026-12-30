# RealDataAnalyse 完全无窗口模式（Headless CLI）对接与集成指南

> 本文档面向需要以**完全无窗口 / 无 Qt 界面**方式启动、控制、监控与回收 **`RealDataAnalyse`** 的 AI 模型、自动化脚本与 **`[0]DieShiftWorkbench`** 集成研发工程师。  
> 适用版本：`RealDataAnalyse V165+`  
> 核心源码：`RealDataAnalyse/headless.py`、`RealDataAnalyse/main.py`、`die_shift_studio/startup_config.py`。

---

## 1. 模式特性与核心保证

- **零 GUI / 零 Qt 依赖启动**：无窗口模式下**不导入 PyQt5 / PyQt6**、不创建任何窗口或模态对话框；即使发生未捕获异常，Windows 下也**绝不弹出 `MessageBoxW`**。
- **全流程命令行控制**：一条命令即可完成「检查项目 → 导入实测/补充/理论坐标 Excel → 启动隐藏计算后端 → 整版计算与封存 → 图形优化与无量测原图摆放 → 输出 OAS / 方案二补偿 Excel / 良率报表 Excel / 芯片失效 TXT Map → 自动关停全部联动后端进程」。
- **四路结构化反馈**：
  1. `stdout` 实时流式日志（支持可读且正则可解析的 `text` 与机器原生 `jsonl` 两种格式）；
  2. 单文件截断式 UTF-8 运行日志（`--log` / `REALDATA_LOG_PATH`）；
  3. 原子写入 `status.json`（`--status-file` / `PLP_WF_STATUS_FILE`，与 `DieShiftWorkbench` / `MapSplitStudio` / `GerberSlim` 同构；异常失败或取消时自动保留中断前的 `progress`、`database` 与 `metrics`）；
  4. 原子写入最终结果 JSON（`--result`，所有分支均统一包含 `exit_code` 字段）。
- **确定性退出码与协作式安全停止**：支持 `SIGINT`、`SIGTERM`（无锁安全信号处理）及外部 `--cancel-file <路径>` 触发安全点封存退出（退出码 `130`），旧输出 OAS 与已封存进度零破坏。

---

## 2. 启动方式与触发条件

### 2.1 推荐启动命令（同步等待并获取退出码）

> **重要（Windows 打包版注意事项）**：
> - **请直接调用 `RealDataAnalyse_V165.exe` 或 `python RealDataAnalyse/main.py`**，不要通过 `RealDataAnalyze_RUN.bat` 调用无窗口模式（`.bat` 内部使用 `start ""` / `pythonw.exe` 异步拉起桌面 GUI，不会等待退出码）。
> - `RealDataAnalyse_V165.exe` 虽为无控制台窗口的 GUI 子系统程序，但通过 `subprocess.Popen(..., stdout=PIPE, stderr=PIPE)` 或命令行重定向 `> run.log` 启动时，Windows 会直接把标准输出接入管道/文件；在交互式 CMD/PowerShell 中无重定向运行时，程序亦会尝试 `AttachConsole(-1)` 附加父控制台输出日志。为 100% 跨平台稳妥，建议在自动化中同时传入 `--log`、`--status-file` 与 `--result`。

```bash
# 方式 1：源码 Python 启动（Linux / Windows 通用）
python RealDataAnalyse/main.py --headless --project "D:/Jobs/SH22" --backend DieShiftAnalyze --log run.log --status-file status.json --result result.json

# 方式 2：直接运行模块入口（等价于方式 1）
python -m RealDataAnalyse.headless --project "D:/Jobs/SH22" --backend 方案一 --log-format jsonl

# 方式 3：Windows 打包 EXE 直接无窗口运行
RealDataAnalyse_V165.exe --headless --project "D:/Jobs/SH22" --backend DieShiftMethod --workers 8 --log "D:/Jobs/SH22/run.log" --status-file "D:/Jobs/SH22/status.json" --result "D:/Jobs/SH22/result.json"

# 方式 4：通过统一 JSON 配置文件启动（兼容 RealDataAnalyse.startup.json）
RealDataAnalyse_V165.exe --headless --config "D:/stage/headless_job.json"

# 方式 5：只读体检项目与环境（不启动计算后端、不改文件）
RealDataAnalyse_V165.exe --inspect --project "D:/Jobs/SH22" --result inspect.json

# 方式 6：导出标准无窗口配置 JSON 模板
RealDataAnalyse_V165.exe --dump-config headless_template.json
```

### 2.2 触发无窗口模式的全部条件（命中任一即进入无窗口，绝不加载 Qt）

1. 命令行传入 `--headless`、`--no-gui`、`--cli`、`--inspect`、`--dump-config`、`--version`、`--help`；
2. 命令行传入无窗口专用参数：`--action`、`-c`/`--config`、`--status-file`、`--log`、`--log-format`、`--json-events`、`--cancel-file`、`--resume`/`--no-resume`、`--result`、`--quiet`/`--no-quiet`、`--keep-backends`/`--no-keep-backends`、`--save-project`/`--no-save-project`、`--no-ws-gate`；
3. 环境变量 `RDA_HEADLESS=1` 或 `REALDATA_HEADLESS=1`；
4. 启动/配置文件 JSON（`REALDATA_CONFIG_PATH`、`PLP_WF_STARTUP_CONFIG` 或程序同目录 `RealDataAnalyse.startup.json`）中包含 `"headless": true`（或 `"no_gui": true`，即使 `"auto_open": false` 或未写 `"project"` 亦会生效并保持零 Qt）；
5. 旧版低层自动化入口 `--import-data <json>` 或 `--run <json>`（100% 向后兼容）。

---

## 3. 参数优先级与完整命令行参数表

配置按以下确定性优先级合并（高 → 低）：

`命令行参数` > `--config` / `REALDATA_CONFIG_PATH` / `PLP_WF_STARTUP_CONFIG` / 程序同目录 `RealDataAnalyse.startup.json` > `环境变量兜底` > 项目目录 `RealDataAnalyse/RealDataAnalyse.project.json` > 内置安全默认值。

### 3.1 动作与核心路径参数

| 参数 | 类型 / 可选值 | 默认值 | 说明 |
| :--- | :--- | :---: | :--- |
| `--headless` / `--no-gui` / `--cli` | 开关 | 关闭 | 显式启用完全无窗口模式 |
| `--action` | `auto` / `import-and-run` / `import` / `run` / `inspect` | `auto` | `auto`：若显式 `--database` 存在未完成库或启用 `--resume` 且项目 `Tasks/` 存在未完成库则续算，否则新导入并计算整版；`import-and-run`：强制新建任务并计算；`import`：仅导入建库；`run`：仅运行/续算既有库；`inspect`：只读体检 |
| `--inspect` | 开关 | 关闭 | 等价于 `--headless --action inspect` |
| `-p`, `--project` | 路径 | — | 项目文件夹（或其中 `.dshift.json`/`.dwarp.json`/`.dmethod.json`/`.re_gds.json`/`.lcomp.json`/`RealDataAnalyse.project.json`），支持当前工作目录相对路径与程序目录 `Jobs/<名>` |
| `-c`, `--config` | 路径 | — | JSON 配置文件路径（同时兼容 `RealDataAnalyse.startup.json` 及 `real_data`/`RealDataAnalyse` 嵌套节） |
| `--backend` | 文本 | 项目已存或 `DieShiftAnalyze` | 支持 `DieShiftAnalyze`/`方案一`/`scheme1`、`LayerCompensation`/`DieShiftMethod`/`方案二`/`scheme2`、`DieWarpStudio`/`方案三`/`scheme3` |
| `--backend-dir` | 目录路径 | 自动发现 | 显式指定当前后端 EXE/源码所在目录（覆盖环境变量与自动发现；目录无效立即返回退出码 `2`） |
| `--endpoint` | 文件路径 | 后端默认 | 显式指定后端 IPC 入口文件 |
| `--database` | `.sqlite` 路径 | 自动生成/项目库 | 任务账本路径（命令行相对路径按 CWD 解析；`import` 时不得已存在；`run`/`auto` 时存在未完成库即续算） |
| `-o`, `--output` | `.oas` 路径 | `<项目>/RealDataAnalyse/Output/<项目名>.oas` | 最终输出 OAS 路径（配套良率报表 Excel、芯片失效 TXT Map 及方案二补偿 Excel 同目录输出；V168 起不再自动生成 `*_ERROR.xlsx`；注意：**方案二 `LayerCompensation` 要求输出路径必须位于所选项目文件夹内**） |
| `--resume` / `--no-resume` | 开关 | 关闭 | 在 `--action auto`/`run` 下优先查找项目默认库或 `Tasks/*.sqlite` 中最新未完成任务数据库进行零重算续算；`--no-resume` 可覆盖 JSON 中的 `resume: true` |

### 3.2 输入与工艺策略覆盖参数

| 参数 | 类型 / 示例 | 说明 |
| :--- | :--- | :--- |
| `--excel <path>` | 可重复传入 | 显式覆盖测量/补充 Excel 或 CSV 文件列表（自动重新识别补充模式/旧式模式并重置默认 DIE 数） |
| `--dies <int>` | 正整数 (`>= 1`) | 旧式 `Measurements` Excel 模式的 DIE 数量 |
| `--template <path>` | 可重复或 `;` 分隔 | 显式指定一份或多份模板 `.oas`/`.gds`（须位于项目目录内且在 `Output` 外；相对路径支持 CWD 或项目目录） |
| `--no-template` | 开关 | 禁用项目内自动发现的模板图纸 |
| `--theory-coords <xlsx>` | `.xlsx` 路径 | 指定 `MapSplitStudio` 输出的 `PKG_Coords` 理论坐标 Excel（无量测位自动摆放共享 `G_ORIGINAL` Cell） |
| `--no-theory-coords` | 开关 | 禁用自动发现的理论坐标 Excel |
| `--layer-definition <json>` / `--layer-def <json>` | `.layerdef.json` 路径 | 显式传入图层定义（`plp_layer_definition.v1`），保证其中所有`过孔`/`线路`层（含 `reconstruct="不参与"` 层）均写入结果 OAS 的 `G_COMMON` 与 `G_ORIGINAL` |
| `--skip-failed-measurements` / `--no-skip-failed-measurements` | 开关 | 对应界面「忽略测量失败」 |
| `--omit-error-packages` / `--no-omit-error-packages` | 开关 | 对应界面「不输出失效封装」（存在 ERROR/FAIL 留空） |
| `--create-cells` / `--no-create-cells` | 开关 | 对应界面「结果自动建Cell」 |
| `--compress-output` / `--no-compress-output` | 开关 | 对应界面「结果图纸压缩」（方案一/三） |
| `--optimize-drawing` / `--no-optimize-drawing` | 开关 | 对应界面「图纸优化」 |
| `--opt-tolerance <float>` | μm（`0 < tol <= 100`，默认 `0.05`） | 图纸优化容差 |
| `--opt-corner-angle <float>` | °（`0 < deg < 180`，默认 `20.0`） | 图纸优化拐角保留阈值 |
| `--opt-arc-uniform` / `--no-opt-arc-uniform` | 开关 | 圆弧均匀化 |
| `--opt-curve-uniform` / `--no-opt-curve-uniform` | 开关 | 曲线均匀化 |
| `--compact` / `--no-compact` | 开关 | 对应界面「紧凑编码」 |
| `--compression-level <1..9>` | 整数（默认 `6`） | 压缩等级 |
| `--bypass-limits <X,Y,A>` | 例 `2.5,2.5,0.1` | 「忽略重构（原图直出）」阈值（μm, μm, °）；方案一与方案三命中封装直接摆放单一共享 `G_ORIGINAL` Cell（无多边形展开） |
| `--skip-drc-limits <X,Y,A>` | 例 `5.0,5.0,0.2` | 「忽略DRC」阈值（μm, μm, °） |
| `--pose-bin-limits <X,Y,A>` | 例 `2.0,2.0,0.2` | 启用「姿态量化分桶（Cell 复用）」步长（μm, μm, °）；同桶封装仅提交后端计算 1 次并复用共享 `G_BIN_*` Cell（关闭 `create_cells` 亦不展开；最大单 DIE 姿态量化偏差 ±步长/2，默认关闭） |
| `--no-pose-bin` | 开关 | 显式禁用项目/配置中的「姿态量化分桶（Cell 复用）」 |
| `--ws-gate-strategy` | `none` / `spec1_fill_original` | 启用「线宽/线距卡控策略」（`none` 仅检查并记 ERROR；`spec1_fill_original` 超规格 1 自动摆放共享 `G_ORIGINAL`） |
| `--no-ws-gate` | 开关 | 显式关闭项目/配置中的「线宽/线距卡控策略」 |
| `--ws-gate-width` / `--ws-gate-spacing` | μm | 线宽/线距卡控下限 |
| `--ws-spec1-width` / `--ws-spec1-spacing` | μm | 规格 1 线宽/线距下限（低于此值填充共享 `G_ORIGINAL`） |
| `--save-final-map` / `--no-save-final-map` | 开关 | 对应界面「结束保存Map」（默认开启，完成后在 `Output/` 输出高清最终状态 Map 截图 `*_Map.png`） |
| `--mark-arc-points <int>` | 整数（`8..4096`，默认 `128`） | 对应界面「Mark圆弧精度」（同 KLayout 圆弧边数，输出至独立总 Cell `G_MARK` 及共享子 Cell，层名优先取图层定义 `function=="G_MARK"` 行） |

### 3.3 资源、日志与控制参数

| 参数 | 类型 / 说明 |
| :--- | :--- |
| `--workers <0..64>` | 并发线程/进程数，`0` 为自动（兜底读取 `PLP_WF_WORKERS`） |
| `--memory-mb <0 \| 128..1048576>` | 内存上限 MB，`0` 为自动（兜底读取 `PLP_WF_MEMORY_LIMIT_GB`） |
| `--retries <0..10>` | 异常自动重试次数（默认 `3`） |
| `--timeout <int>` | 计算超时秒数（`0` 为不限制计算超时） |
| `--log <path>` | 单文件截断式 UTF-8 运行日志路径（兜底读取 `REALDATA_LOG_PATH`，默认 `<项目>/RealDataAnalyse/logs/RealDataAnalyse_headless_<pid>.log`） |
| `--no-global-queue` / `--global-queue` | 跳过/强制启用机器级 `global-compute.lock`/`global-finalize.lock` 全局串行队列（支持多工作区并行；始终保留单任务 SQLite 租约锁与按入口隔离的 `<endpoint>.batch-run` 后端锁；兜底读取 `RDA_DISABLE_GLOBAL_QUEUE=1`） |
| `--log-format <text \| jsonl>` | `stdout` 格式：`text`（默认）或 `jsonl`（每行一个 JSON 对象）；`--json-events` 为 `jsonl` 简写 |
| `--status-file <path>` | 原子 `status.json` 输出路径（兜底读取 `PLP_WF_STATUS_FILE`） |
| `--result <path>` | 最终完整结果 JSON 输出路径（原子写入） |
| `--cancel-file <path>` | 外部协作停止触发文件路径（兜底读取 `REALDATA_CANCEL_FILE`）；外部创建该文件即安全中止 |
| `--quiet` / `--no-quiet` | 静默/恢复 `stdout` 输出（日志文件、`status.json`、`--result` 仍完整写入） |
| `--keep-backends` / `--no-keep-backends` | 退出时保留/自动关停联动启动的计算后端（启用 `--keep-backends` 会同步解除 `atexit` 关停钩子；默认自动优雅关停全部后端进程树，零残留） |
| `--save-project` / `--no-save-project` | 是否将新建任务数据库与输出路径写回 `RealDataAnalyse.project.json`（默认关闭，便于多任务隔离） |
| `--dump-config <path>` | 导出标准 JSON 配置模板并退出（退出码 `0`） |
| `--version` | 打印版本号并退出（退出码 `0`） |

---

## 4. JSON 配置文件规范 (`--config`)

可通过 `RealDataAnalyse --dump-config job.json` 直接生成标准模板。

> **`null` 继承语义（重要）**：
> - `templates: null`、`theory_coords: null`、`workers: null`、`memory_mb: null`、`bypass_limits: null`、`skip_drc_limits: null`、`pose_bin_limits: null`、`ws_gate: null` 表示**自动继承**项目目录自动发现结果、已保存控件或 `PLP_WF_*` 环境变量预算；
> - 仅当需要**显式禁用**模板、理论坐标或姿态量化分桶时，才写 `"templates": []`（或 `"no_template": true`）、`"theory_coords": ""`（或 `"no_theory_coords": true`）或 `"pose_bin_enabled": false`（CLI 对应 `--no-pose-bin`）。
> - JSON 内相对路径统一相对 **JSON 文件所在目录** 解析（若模板/理论坐标/Excel 位于项目文件夹内，亦会自动优先匹配项目目录）。
> - 支持直接复用 `DieShiftWorkbench` 生成的 `RealDataAnalyse.startup.json`（支持 `real_data` / `realdataanalyse` / `real_data_analyse` 等配置节与嵌套 `controls`，全通道透传 `result_options`、`bypass_enabled`/`bypass_limits`、`skip_drc_enabled`/`skip_drc_limits`、`pose_bin_enabled`/`pose_bin_limits`，以及 `max_workers`、`max_memory_mb`、`backend_directories`、`no_gui`、`auto_create_task`、`auto_compute_panel`、`layer_definition`、`layer_definition_file` 字段）；亦支持在 JSON 中配置 `files`、`dies`/`die_count`、`endpoint`、`backend_dir`、`log_format`、`quiet`、`no_template`、`no_theory_coords`。
> - **图层定义接入（`DieShiftWorkbench`「图层定义 → RealDataAnalyse」连线契约，V176 增强）**：支持按优先级解析 `layer_definition`（`plp_layer_definition.v1`，同时兼容 `layers` 与 `spatial_stack.spatial_layers`、`/`/`:`/`,` 层键格式及多顶层/备用 `source_drawing` 回退）：① 命令行 `--layer-definition` / `--layer-def` 或 `RealDataAnalyse.startup.json` / `--config` 内联 `layer_definition`（别名 `layer_def` 对象）与 `layer_definition_file`（别名 `layerdef_path` / `layer_def_file` / `layer_definition_path` / `layerdef_file` / `layer_def` 路径）；② 工作台环境变量 `PLP_WF_LAYER_DEF_FILE` / `PLP_WF_LAYER_DEFINITION_FILE` / `PLP_WF_LAYER_DEFINITION` 及项目作用域内的 `PLP_WF_INPUT_DIR/layer_def/*.layerdef.json`（严格按 `PLP_WF_JOB_DIR` 隔离防跨工程泄漏）；③ `RealDataAnalyse.project.json` 已存 `layer_definition_file`；④ 项目目录自动发现 `*.layerdef.json`（依次查找 `RealDataAnalyse/LayerDef/`、`RealDataAnalyse/layer_def/`、`LayerDef/`、`layer_def/`、`RealDataAnalyse/`、项目根）；⑤ 工程 JSON（`.dshift.json` / `.dmethod.json` / `.re_gds.json` / `.lcomp.json` / `.dwarp.json`）内嵌的 `layer_definition`；⑥ 续算任务 SQLite 账本持久化快照。启动/工作台传入的图层定义会自动同步至 `RealDataAnalyse/LayerDef/workbench.layerdef.json` 与任务账本，并在 GUI「信息读取」页「图层定义」行实时展示。批量输出最终 OAS 时，图层定义中所有功能为「过孔」或「线路」的层（即使 `reconstruct == "不参与"`）都会自动写入 `G_COMMON`（无量测与超规格 1 位则同步写入 `G_ORIGINAL`），确保结果 OAS 必然包含全部过孔与线路层；若图层定义中包含功能列为 `G_MARK` 的行，输出 Mark 总单元 `G_MARK`（下挂按形状与尺寸去重的共享子 Cell）时将自动采用该行定义的层名（位于独立新层）。

```json
{
  "schema_version": 1,
  "headless": true,
  "action": "auto",
  "project": "D:/Workspaces/JobA/02_RealData/project/SH22",
  "backend": "DieShiftAnalyze",
  "backend_dirs": {
    "DieShiftAnalyze": "D:/apps/DieShiftAnalyze",
    "LayerCompensation": "D:/apps/DieShiftMethod",
    "DieWarpStudio": "D:/apps/DieWarpStudio"
  },
  "resume": false,
  "workers": null,
  "memory_mb": null,
  "retries": 3,
  "timeout": 0,
  "skip_failed_measurements": false,
  "omit_error_packages": false,
  "create_cells": false,
  "compress_output": true,
  "result_options": {
    "optimize_drawing": true,
    "tolerance_um": 0.05,
    "corner_angle_deg": 20.0,
    "enable_arc_uniform": true,
    "enable_curve_uniform": true,
    "compact": true,
    "level": 6
  },
  "bypass_limits": null,
  "skip_drc_limits": null,
  "pose_bin_limits": null,
  "ws_gate": null,
  "save_final_map": true,
  "templates": null,
  "theory_coords": null,
  "layer_definition_file": null,
  "output": "",
  "database": "",
  "log_file": "D:/Workspaces/JobA/02_RealData/RealDataAnalyse_headless.log",
  "log_format": "text",
  "status_file": "D:/Workspaces/JobA/02_RealData/status.json",
  "result_file": "D:/Workspaces/JobA/02_RealData/result.json",
  "cancel_file": "D:/Workspaces/JobA/02_RealData/cancel.flag",
  "quiet": false,
  "keep_backends": false,
  "save_project": false,
  "no_global_queue": null
}
```

---

## 5. 环境变量协议

| 环境变量 | 说明 |
| :--- | :--- |
| `RDA_HEADLESS` / `REALDATA_HEADLESS` | 设为 `"1"` / `"true"` 强制无窗口模式 |
| `REALDATA_CONFIG_PATH` | 无窗口配置文件路径（未传 `--config` 时读取；其中 `"headless": true` 亦自动触发无窗口） |
| `PLP_WF_STARTUP_CONFIG` | `DieShiftWorkbench` 注入的启动 JSON 路径 |
| `PLP_WF_JOB_DIR` | 未传 `--project` 且配置未写 `project` 时的项目目录兜底 |
| `PLP_WF_AUTO_CREATE_TASK` / `PLP_WF_AUTO_COMPUTE_PANEL` | 未显式指定 `--action` / JSON `action` 时的动作兜底（`1/0` → `import`，`0/1` → `run`，`1/1` → `import-and-run`） |
| `REALDATA_LOG_PATH` | 单文件运行日志路径（未传 `--log` 时读取） |
| `PLP_WF_STATUS_FILE` | 原子 `status.json` 路径（未传 `--status-file` 时读取） |
| `REALDATA_CANCEL_FILE` | 外部取消文件路径（未传 `--cancel-file` 时读取） |
| `PLP_WF_WORKERS` | 正整数并发上限（`1～64`，全链路作用于 `Runner`/`LayerRunner`/`RigidRunner`/`sealed_oas.py` 及 `DieShiftAnalyze`） |
| `PLP_WF_MEMORY_LIMIT_GB` | 正浮点内存上限（GB，自动换算为 MB，全链路约束并发估算与进程预算） |
| `RDA_DISABLE_GLOBAL_QUEUE` | 设为 `"1"` / `"true"` 时绕过机器级 `global-compute.lock` / `global-finalize.lock` 串行队列（仍严格保留单任务 SQLite 租约锁与 `<endpoint>.batch-run` 后端锁） |
| `RDA_QUEUE_LOCK_DIR` | 自定义全局队列锁文件目录（按工作区隔离队列锁而不完全关闭排队） |
| `DIE_SHIFT_WORKBENCH` | 设为 `"1"` 时隔离 GUI 全局 `QSettings` 读写，防止多实例并行相互覆写后端选择/入口/目录 |
| `PLP_WF_INPUT_DIR` | 工作台暂存输入目录（含 `layer_def/*.layerdef.json`，严格按当前工作台工程作用域隔离读取） |
| `PLP_WF_LAYER_DEF_FILE` / `PLP_WF_LAYER_DEFINITION_FILE` / `PLP_WF_LAYER_DEFINITION` | 工作台传入的图层定义 `.layerdef.json` 路径或内联 JSON 字符串 |
| `PLP_WF_BACKEND_DIR_DIESHIFT` | `[方案一]DieShiftAnalyze` 目录兜底 |
| `PLP_WF_BACKEND_DIR_METHOD` | `[方案二]DieShiftMethod` 目录兜底 |
| `PLP_WF_BACKEND_DIR_DIEWARP` | `[方案三]DieWarpStudio` 目录兜底 |

---

## 6. 日志格式、原子 `status.json` 与退出码契约

### 6.1 文本日志机器解析正则（`--log` 与默认 `stdout` 一致）

- **状态行**：`\[STATUS\] STATUS (启动|运行中|完成|失败|已取消|退出)(?:\s*·\s*(.*))?$`
- **阶段行**：`\[STAGE\] (.+)$`
- **进度行**：`\[PROGRESS\] (\d{1,3})%(?:\s*\|\s*(.*))?$`（兼容旧式 `PROGRESS N%` 解析）
- **产物行**：`\[OUTPUT\] (OUTPUT_OAS|COMPENSATION_EXCEL|YIELD_EXCEL|TXT_MAP|MAP_IMAGE|TASK_DATABASE|RESULT_JSON)=(.+)$`

示例输出：
```text
2026-12-26 08:30:00 [STATUS] STATUS 启动 · 版本 V173 · 模式 HEADLESS · 动作 auto · 后端 [方案一]DieShiftAnalyze
2026-12-26 08:30:00 [INFO] 运行日志：/work/Jobs/SH22/RealDataAnalyse/logs/RealDataAnalyse_headless.log
2026-12-26 08:30:00 [STATUS] STATUS 运行中 · 项目 SH22 · 后端 [方案一]DieShiftAnalyze · 输出 /work/Jobs/SH22/RealDataAnalyse/Output/SH22.oas
2026-12-26 08:30:01 [STAGE] [1/8] 核对配置与输入 · 载入任务账本与冻结设置
2026-12-26 08:30:04 [STAGE] [3/8] 批量计算封装 · 批次 1 · 待算 400 · 已封存 0 · 8 路
2026-12-26 08:30:08 [PROGRESS] 35% | [3/8] 批量计算封装 · 已完成 320/400 · ERROR 4 · FAIL 0 · W/S:11.52/12.10
2026-12-26 08:30:15 [STAGE] [8/8] 本轮任务完成 · 共 400 封装 · 最终 OAS 已保存
2026-12-26 08:30:15 [OUTPUT] OUTPUT_OAS=/work/Jobs/SH22/RealDataAnalyse/Output/SH22.oas
2026-12-26 08:30:15 [OUTPUT] YIELD_EXCEL=/work/Jobs/SH22/RealDataAnalyse/Output/SH22-A.xlsx
2026-12-26 08:30:15 [OUTPUT] TXT_MAP=/work/Jobs/SH22/RealDataAnalyse/Output/SH22001.txt
2026-12-26 08:30:15 [OUTPUT] MAP_IMAGE=/work/Jobs/SH22/RealDataAnalyse/Output/SH22_Map.png
2026-12-26 08:30:15 [OUTPUT] TASK_DATABASE=/work/Jobs/SH22/RealDataAnalyse/Tasks/measurements.sqlite
2026-12-26 08:30:15 [PROGRESS] 100% | 封装 400 · PASS 396 · ERROR 4 · FAIL 0 · W/S:11.52/12.10 · 耗时 15.20s
2026-12-26 08:30:15 [STATUS] STATUS 完成 · 封装 400 · PASS 396 · ERROR 4 · FAIL 0 · W/S:11.52/12.10 · 耗时 15.20s
2026-12-26 08:30:15 [OUTPUT] RESULT_JSON=/work/Jobs/SH22/result.json
2026-12-26 08:30:15 [STATUS] STATUS 退出 · exit_code=0
```

启用 `--log-format jsonl`（或 `--json-events`）时，`stdout` 每行输出标准 JSON 对象（同时 `--log` 文件仍保留人类可读文本；终态 `PROGRESS 100%` 亦携带完整统计 `data`；`--inspect --log-format jsonl` 未传 `--result` 时会输出 `level="RESULT"` 事件携带体检 JSON）：
```json
{"ts": "2026-12-26 08:30:08", "level": "PROGRESS", "message": "35% | [3/8] 批量计算封装 · 已完成 320/400 · ERROR 4 · FAIL 0 · W/S:11.52/12.10", "data": {"progress": 35, "packages_completed": 320, "packages_total": 400, "pass_packages": 316, "error_packages": 4, "failed_packages": 0, "spec1_packages": 0, "min_width_um": 11.52, "min_spacing_um": 12.1, "elapsed_sec": 8.1}}
```

### 6.2 原子状态文件 (`status.json`)

通过临时文件 + `os.replace` 原子更新，任何时刻读取都不会读到半截 JSON：

```json
{
  "schema_version": 1,
  "app": "RealDataAnalyse",
  "version": "V165",
  "mode": "headless",
  "action": "auto",
  "backend": "DieShiftAnalyze",
  "backend_display": "[方案一]DieShiftAnalyze",
  "state": "success",
  "progress": 100,
  "stage": "done",
  "stage_index": 8,
  "stage_total": 8,
  "message": "封装 400 · PASS 396 · ERROR 4 · FAIL 0 · W/S:11.52/12.10 · 耗时 15.20s",
  "project_folder": "D:/Jobs/SH22",
  "project_file": "D:/Jobs/SH22/SH22.dshift.json",
  "database": "D:/Jobs/SH22/RealDataAnalyse/Tasks/measurements.sqlite",
  "log_path": "D:/Jobs/SH22/RealDataAnalyse/logs/RealDataAnalyse_headless.log",
  "result_path": "D:/Jobs/SH22/result.json",
  "outputs": {
    "output_oas": "D:/Jobs/SH22/RealDataAnalyse/Output/SH22.oas",
    "no_layout_output": false,
    "error_excel": "",
    "compensation_excel": "",
    "yield_excel": "D:/Jobs/SH22/RealDataAnalyse/Output/SH22-A.xlsx",
    "txt_maps": ["D:/Jobs/SH22/RealDataAnalyse/Output/SH22001.txt"],
    "map_image": "D:/Jobs/SH22/RealDataAnalyse/Output/SH22_Map.png",
    "database": "D:/Jobs/SH22/RealDataAnalyse/Tasks/measurements.sqlite"
  },
  "metrics": {
    "packages_completed": 400,
    "packages_total": 400,
    "pass_packages": 396,
    "error_packages": 4,
    "failed_packages": 0,
    "spec1_packages": 0,
    "unmeasured_original_packages": 0,
    "no_layout_output": false,
    "min_width_um": 11.52,
    "min_spacing_um": 12.1,
    "elapsed_sec": 15.2
  },
  "warnings": [],
  "errors": [],
  "pid": 12345,
  "updated_at": "2026-12-24 21:10:15"
}
```

> **无 TransInfo 多 Partition 仅统计模式（V181+）**：当输入目录缺少 `TransInfo.txt` 且仅含多个 `Partition*` 目录时，`--inspect` 返回 `measurement_mode="partitions_only"`、`no_layout_output=true`；执行计算时无窗口模式不弹出阻塞确认框，而是记录 `[WARNING]` 日志并自动以仅统计模式运行，完成后输出良率报表 Excel、已算象限 TXT Map、高清 Map 截图（及方案二补偿表），**不生成任何 `.oas`/`.gds` 文件**，且 `outputs.no_layout_output=true`、`outputs.output_oas=""`。

`state` 枚举值：`starting` → `running` → `success` | `warning` | `failed` | `cancelled`。

### 6.3 退出码规范

| 退出码 | 含义 | 推荐调用方处理策略 |
| :---: | :--- | :--- |
| `0` | 执行成功（整版完成含 `completed`/`completed_with_errors`，或 `import`/`inspect`/`dump-config` 成功） | 读取 `--result` / `status.json` 中的 `outputs` 与 `metrics`，流转至下游（如 `GerberSlim`） |
| `1` | 运行期错误（后端通信、几何计算、磁盘写入或内存不足等） | 读取 `status.json.errors` 或 `result.json.detail`，排查后直接传 `--resume`（会自动定位 `Tasks/` 下最新未完成库）零重算继续 |
| `2` | 命令行参数、JSON 配置或项目输入校验失败（尚未启动后端；即使 `--config` 校验失败也会按其中配置的 `log_file`/`status_file`/`result_file` 落盘报错） | 修正配置/路径/参数后重试 |
| `130` | 收到 `SIGINT` / `SIGTERM` 或 `--cancel-file` 触发的安全取消 | 旧输出完好，`status.json` 保留中断时进度与 `database`，直接传 `--resume` 即可零重算续算 |

---

## 7. 外部程序 / AI 模型调用范例（Python）

```python
import json
import subprocess
from pathlib import Path

cmd = [
    "python", "RealDataAnalyse/main.py",  # Windows 打包版替换为 RealDataAnalyse_V165.exe
    "--headless",
    "--project", "D:/Jobs/SH22",
    "--backend", "DieShiftAnalyze",
    "--workers", "8",
    "--theory-coords", "D:/Jobs/SH22/RealDataAnalyse/Excel/SH22_pkg_coords.xlsx",
    "--log", "D:/Jobs/SH22/headless.log",
    "--status-file", "D:/Jobs/SH22/status.json",
    "--result", "D:/Jobs/SH22/result.json",
    "--cancel-file", "D:/Jobs/SH22/cancel.flag",
    "--log-format", "jsonl",
]

proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
for raw_line in proc.stdout:
    raw_line = raw_line.strip()
    if not raw_line:
        continue
    try:
        ev = json.loads(raw_line)
    except json.JSONDecodeError:
        print(raw_line)
        continue
    if ev["level"] == "PROGRESS":
        d = ev.get("data", {})
        print(f"进度 {d.get('progress')}% | 完成 {d.get('packages_completed')}/{d.get('packages_total')} | ERROR={d.get('error_packages')} FAIL={d.get('failed_packages')}")
    elif ev["level"] in ("STATUS", "STAGE", "OUTPUT", "ERROR", "RESULT"):
        print(f"[{ev['level']}] {ev['message']}")

exit_code = proc.wait()
result = json.loads(Path("D:/Jobs/SH22/result.json").read_text(encoding="utf-8"))
print("退出码:", exit_code, "输出 OAS:", result.get("outputs", {}).get("output_oas"))
```

### 安全停止正在运行的无窗口任务
无需强杀进程（强杀可能残留后端子进程或丢弃当前批次进度），只需创建 `--cancel-file` 指定的文件即可：
```python
Path("D:/Jobs/SH22/cancel.flag").write_text("stop", encoding="utf-8")
# 进程会在安全点封存当前进度、优雅关闭联动后端，并以退出码 130 退出。
# 后续只需加 --resume 即可自动发现 Tasks/ 下未完成数据库并零重算继续完成剩余封装！
```

---

## 8. 接入 `[0]DieShiftWorkbench` 的最小联动建议

当 `DieShiftWorkbench` 希望以完全无窗口模式托管运行 `RealDataAnalyse` 节点（避免弹出窗口并直接采集实时日志与 `status.json`）时，仅需在 `adapters.py` 中：
1. 在 `RealDataAnalyse.startup.json` 中写入 `"headless": true`（或在启动命令参数追加 `--headless --config <startup.json> --log <stage_dir>/RealDataAnalyse.log --status-file <stage_dir>/status.json --result <stage_dir>/result.json --cancel-file <stage_dir>/cancel.flag`）；
2. 停止节点时优先写入 `cancel.flag` 等待安全退出（超时后再终止进程树）；
3. 实时读取 `status.json` 的 `progress` / `stage` / `metrics` / `state` 或解析 `RealDataAnalyse.log` 的 `[STATUS]`/`[PROGRESS]`/`[OUTPUT]` 行（与 `MapSplitStudio` / `GerberSlim` 解析器完全同构）；
4. 现有 GUI 自动化字段（`auto_create_task`、`auto_compute_panel`、`workers`/`max_workers`、`memory_mb`/`max_memory_mb`、`backend_dirs`/`backend_directories`、`backend`）在无窗口模式下**100% 自动兼容生效**。
