# DieWarpStudio 接入说明：基于方案二（DieShiftMethod）刚体基底的补充扭曲变形 IPC 接口（V154）

本文档定义 `RealDataAnalyse`（V154+）在**补充运行模式**下，将 **`[方案二]DieShiftMethod`（`LayerCompensation`）** 输出的最接近理想刚体补偿位置传递给 **`[方案三]DieWarpStudio`**，并以其为基础继续进行弹性扭曲变形（Warp）的完整 IPC 协议、数学推导、接入步骤与验收用例。

---

## 1. 业务场景与工作流

1. **第一轮（`[方案二]DieShiftMethod`）**：
   - 使用 `[方案二]DieShiftMethod` 运行整板（可选勾选「不输出失效封装」使 `ERROR/FAIL` 封装在首轮结果 `.oas` 中留空）。
   - 流程结束后，`RealDataAnalyse` 自动在 `Output/` 生成两份 Excel：
     1. `Output/<图名>_ERROR.xlsx`（工作表 `ERROR`，记录所有 `ERROR/FAIL` 封装的 `序号 / 封装ID / 坐标 / Cell / 各DIE偏移 / 状态 / 摘要`）。
     2. `Output/<图名>_compensation.xlsx`（工作表 `compensation`，记录每个封装各物理层 `RDL1 / V1:2 / ...` 搜索到的最接近理想刚体补偿量 `dx_um / dy_um / rotation_deg_input_convention / disabled` 及精确 `panel_x_um / panel_y_um`、`die*_initial_*`）。
2. **第二轮（补充运行模式：`[方案三]DieWarpStudio`）**：
   - 用户将首轮 `Output/` 输出的这两份 Excel 放入当前项目 `RealDataAnalyse/Excel/`，并将首轮输出 `.oas`（及任意 Mark `.gds`/`.oas`）放入 `RealDataAnalyse/Template/`。
   - `RealDataAnalyse` 自动进入**补充运行模式（方案二→方案三）**，按两份 Excel 逐封装解析精确坐标、DIE 原始实测偏移与方案二各层最接近理想刚体位置，推算刚体基底 `rigid_base`（含精确 SE(2) 残差姿态），发送给 `[方案三]DieWarpStudio` 仅补充计算 `ERROR/FAIL` 封装，最后自动合并 `Template/` 中所有图纸并替换旧失败封装输出最终 `.oas`。

---

## 2. 坐标系、转角符号与数学定义（100% 精确）

### 2.1 旋转方向与基准点
- **角度方向**：全部角度均采用标准数学 **逆时针（CCW）为正**（单位：度 `°`），与 `DieWarpStudio` `solver.py:rigid_motion()`、实测 `dies[*].angle_deg` 以及 `[方案二]DieShiftMethod` 报告列 `rotation_deg_input_convention`（在标准 `input_angle_direction='ccw'` 下）完全一致。
- **方案二旋转基准点**：
  - 每颗 DIE $i$（及其上 `V0` 运动过孔）以自身名义中心 $c_i = (c_{i,x}, c_{i,y})$（即 `info['dies'][i-1]['center_um']`）为旋转中心：
    $$T_{\text{DIE}_i}(X) = c_i + t_i + R(\theta_i)(X - c_i)$$
  - 方案二中所有板级物理层（`RDL1`、`V1:2` 等非 DIE 刚体）统一以**封装边框中心** $p_{\text{board}} = \big(\tfrac{x_{\min}+x_{\max}}{2}, \tfrac{y_{\min}+y_{\max}}{2}\big)$（对应 `info['board_bounds_um']`）为旋转中心：
    $$T_{\text{body}}(X) = p_{\text{board}} + t_{\text{body}} + R(\theta_{\text{body}})(X - p_{\text{board}})$$
    其中当 `disabled=true` 时，有效补偿量为 $(0, 0, 0)$。

### 2.2 在方案二 RDL 刚体基底坐标系下的精确残差公式
令 $T_{\text{base}} = T_{\text{RDL}}$ 为方案二对目标 RDL 层（默认优先 `RDL1`）找到的最接近理想刚体位姿：
$$T_{\text{base}}(X) = p_{\text{board}} + t_b + R(\theta_b)(X - p_{\text{board}})$$

为了使 `DieWarpStudio` **无需重划分网格**即可直接从 $T_{\text{base}}$ 出发进行局部扭曲变形，`RealDataAnalyse` 已预先按精确 2D 刚体群逆复合 $T_{\text{base}}^{-1} \circ T_{\text{target}}$ 计算好残差位姿：

1. **各 DIE 相对 RDL 刚体基底的残差位姿**（仍以各 DIE 自身名义中心 $c_i$ 为旋转中心）：
   $$T_{\text{DIE}_i}^{\text{res}} = T_{\text{base}}^{-1} \circ T_{\text{DIE}_i}$$
   $$\begin{pmatrix} dx_i^{\text{res}} \\ dy_i^{\text{res}} \end{pmatrix} = p_{\text{board}} - c_i + R(-\theta_b)\Big((c_i - p_{\text{board}}) + t_i - t_b\Big), \qquad \theta_i^{\text{res}} = \theta_i - \theta_b$$
   **恒等性校验**：对任意点 $X \in \mathbb{R}^2$ 严格满足
   $$T_{\text{base}}\Big(c_i + t_i^{\text{res}} + R(\theta_i^{\text{res}})(X - c_i)\Big) \equiv T_{\text{DIE}_i}(X)$$
2. **上层固定过孔（如 `V1:2`）相对 RDL 刚体基底的残差位姿**（以 $p_{\text{board}}$ 为旋转中心）：
   $$T_{\text{via}}^{\text{res}} = T_{\text{base}}^{-1} \circ T_{\text{via}}: \qquad t_{\text{via}}^{\text{res}} = R(-\theta_b)(t_{\text{via}} - t_b), \qquad \theta_{\text{via}}^{\text{res}} = \theta_{\text{via}} - \theta_b$$
   同样严格满足 $T_{\text{base}} \circ T_{\text{via}}^{\text{res}} \equiv T_{\text{via}}$。

---

## 3. IPC 协议规范（Protocol 1 扩展）

### 3.1 能力声明（`info` 响应）
`DieWarpStudio` 在 `measured_server.py:_info()` 的返回结果中增加 `capabilities` 字段：

```json
{
  "backend": "DieWarpStudio",
  "version": "V30",
  "capabilities": {
    "rigid_base_compensation": true
  }
}
```

- `RealDataAnalyse` 在「方案二→方案三」补充运行前检查 `info.get('capabilities', {}).get('rigid_base_compensation')`。
- 若为 `true`，启用刚体基底模式；若缺失或为 `false`，`RealDataAnalyse` 会明确报错提示尚未接入，绝不静默丢弃方案二补偿数据。

### 3.2 批次声明（`batch.begin` 请求）
当启用方案二刚体基底时，`RealDataAnalyse` 在 `batch.begin` 请求参数中额外附带：

```json
{
  "filename": "...",
  "client_id": "...",
  "output_policy": "omit_failed_regions",
  "rigid_base_mode": "scheme2_best_candidate"
}
```

`DieWarpStudio` 收到 `rigid_base_mode == "scheme2_best_candidate"` 时：
- 在 `MeasuredBatch` 中记录 `rigid_base_mode = "scheme2_best_candidate"`。
- 注意：由于不同封装的 `rdl_pose` / `fixed_via_pose` 各自不同，**禁止将固定过孔（如 `V1:2`）或固定 RDL 放入跨封装静态共享的 `G_COMMON`**（或仅将保持静止的封装边框放入 `G_COMMON`），以免不同封装的 `V1:2` 位置串扰。

### 3.3 逐封装提交（`batch.submit` 及可选 `preview.submit` 请求）
`RealDataAnalyse` 保持 `dies` 为**原始真实实测偏移**不变，并在同一请求对象中新增 `rigid_base` 字段（`schema = 1`）：

```json
{
  "batch_id": "a1b2c3d4e5f60708",
  "cell": "Package_00000042",
  "position_um": [12000.0, 24000.0],
  "dies": [
    {"die": 1, "dx_um": 30.0, "dy_um": 20.0, "angle_deg": 0.2},
    {"die": 2, "dx_um": 26.0, "dy_um": 18.0, "angle_deg": 0.1}
  ],
  "rigid_base": {
    "schema": 1,
    "source_backend": "LayerCompensation",
    "angle_convention": "ccw",
    "pivot_um": [700.0, 500.0],
    "rdl_body": "RDL1",
    "rdl_pose": {
      "dx_um": 28.0,
      "dy_um": 19.0,
      "angle_deg": 0.15,
      "disabled": false
    },
    "fixed_via_body": "V1:2",
    "fixed_via_pose": {
      "dx_um": 15.0,
      "dy_um": 10.0,
      "angle_deg": 0.08,
      "disabled": false
    },
    "bodies": {
      "RDL1": {"dx_um": 28.0, "dy_um": 19.0, "angle_deg": 0.15, "disabled": false},
      "V1:2": {"dx_um": 15.0, "dy_um": 10.0, "angle_deg": 0.08, "disabled": false}
    },
    "residual_dies": [
      {
        "die": 1,
        "dx_um": 1.938275,
        "dy_um": 1.845693,
        "angle_deg": 0.05,
        "pivot_um": [375.0, 475.0]
      },
      {
        "die": 2,
        "dx_um": -2.134539,
        "dy_um": -1.779987,
        "angle_deg": -0.05,
        "pivot_um": [1000.0, 450.0]
      }
    ],
    "residual_fixed_via": {
      "dx_um": -13.023517,
      "dy_um": -8.965935,
      "angle_deg": -0.07,
      "pivot_um": [700.0, 500.0]
    },
    "scheme2_status": "FAIL",
    "scheme2_bad_ports": 2,
    "scheme2_bad_edges": 0,
    "scheme2_min_actual_um": 12.45,
    "scheme2_min_edge_um": 35.12
  }
}
```

#### 字段说明
| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `rigid_base.schema` | `int` | 协议版本号，当前固定为 `1` |
| `rigid_base.source_backend` | `str` | 来源后端，固定 `"LayerCompensation"` |
| `rigid_base.angle_convention` | `str` | 角度符号约定，固定 `"ccw"`（逆时针为正） |
| `rigid_base.pivot_um` | `[float, float]` | 封装边框名义中心 $p_{\text{board}}$（μm） |
| `rigid_base.rdl_body` | `str \| null` | 主 RDL 层名（优先 `"RDL1"`） |
| `rigid_base.rdl_pose` | `object` | `rdl_body` 的方案二刚体位姿（`disabled=true` 时 `dx_um=dy_um=angle_deg=0`） |
| `rigid_base.fixed_via_body` | `str \| null` | 对应上层过孔名（如 `"V1:2"`） |
| `rigid_base.fixed_via_pose` | `object` | `fixed_via_body` 的方案二刚体位姿（`disabled=true` 时全为 0） |
| `rigid_base.bodies` | `dict[str, pose]` | 补偿报告中的全部物理层位姿，供多层工程按层名精确查询 |
| `rigid_base.residual_dies` | `list[object]` | 预计算好的 $T_{\text{RDL}}^{-1} \circ T_{\text{DIE}_i}$，可直接构造 `DiePose` 输入 FEM 求解 |
| `rigid_base.residual_fixed_via` | `object` | 预计算好的 $T_{\text{RDL}}^{-1} \circ T_{\text{via}}$（绕 `pivot_um`），用于固定过孔边界条件 |
| `rigid_base.scheme2_*` | 诊断字段 | 方案二原失败统计（仅日志/诊断参考，不参与几何计算） |

---

## 4. `DieWarpStudio` 侧推荐实现步骤（零重划网格）

推荐采用**残差参考系求解 + 终态刚体还原**方案，无需为每个封装重建 FEM 网格，速度与常规单封装求解完全同级：

1. **`measured_server.py:_info()`**：
   - 在返回字典中新增 `capabilities=dict(rigid_base_compensation=True)`。
2. **`measured_server.py:_batch_begin()`**：
   - 读取 `rigid_base_mode = args.get('rigid_base_mode')` 并保存到 `MeasuredBatch`。
   - 当 `rigid_base_mode == 'scheme2_best_candidate'` 时，固定过孔图层不再划入静态 `static_layers`（避免被放入跨封装共享 `G_COMMON`）。
3. **`measured_server.py:_batch_submit()` / `_worker_solve()`**：
   - 读取 `rigid_base = args.get('rigid_base')`（若为空则保持原有流程 100% 不变）。
   - 当 `rigid_base` 存在时：
     1. **构造残差 DIE 姿态**：直接用 `rigid_base['residual_dies']` 构造 `res_poses: list[DiePose]`（其中 `pivot_dx = pivot_um[0] - info['cx']`，`pivot_dy = pivot_um[1] - info['cy']`，通常为 `0`）。
     2. **固定过孔（`V1:2`）边界条件**：
        - 若项目将 `V1:2` 设为 `固定过孔` 且 `rigid_base['residual_fixed_via']` 非零，在 `solver.py` Dirichlet 边界条件中将未设 `follow` 的固定过孔节点位移设为 `rigid_motion(X, pivot_um, residual_fixed_via) - X`（不再固定为 `0`）；同时外边界 `material.boundary` 建议设为自由边界或按 `T_RDL^-1` 同步平移，防止边框硬拉扯 RDL。
     3. **求解与变形**：在原名义网格上执行 `res = model.solve(res_poses, fixed_via_pose=...)` 与 `deformed = deform_scene_layers(...)`，此时 FEM 仅需吸收极小的残差形变，应力和线宽失真大幅降低。
     4. **刚体还原到封装真实坐标系**：
        - 对变形后的 **`固定RDL`、`运动RDL`、`运动过孔`、`固定过孔`、`芯片边框`** 等图形应用刚体变换 $T_{\text{RDL}}$（参数 `rigid_base['rdl_pose']`，旋转中心 `rigid_base['pivot_um']`）：
          - 变换后：`运动过孔 / 芯片边框` 精确落于实测位姿 $T_{\text{DIE}_i}(X)$；
          - `固定过孔` 精确落于方案二补偿位姿 $T_{\text{via}}(X)$；
          - `固定RDL` 以方案二最佳刚体位姿 $T_{\text{RDL}}$ 为起点并叠加最小弹性扭曲变形。
        - **`封装边框` 与 `禁布区` 保持静止（不乘 $T_{\text{RDL}}$）**。
     5. **世界坐标系 DRC 校核**：在刚体还原后的真实世界坐标系中对最终 `deformed` 与静止 `封装边框` 执行 `check_drc(...)`（包括线宽/线距、过孔包围量、RDL 距封装边框安全边距等），并照常输出 `drc_count / drc_issues / ERROR / ERROR2 / FAIL` 与 OAS 封装 Cell。

---

## 5. 自检验证用例

接入完成后，建议在 `DieWarpStudio` 单元测试中验证以下 4 条硬约束：

1. **恒等还原测试**：当 `rdl_pose = (0, 0, 0)` 且 `fixed_via_pose = (0, 0, 0)` 时，带 `rigid_base` 的结果与不带 `rigid_base` 的结果逐点完全一致（误差 `< 1e-6 μm`）。
2. **纯刚体零应变测试**：单 DIE 封装中，令 `DIE1 = (dx, dy, θ)`，并令 `RDL1` 与 `V1:2` 同样取围绕 `DIE1` 同步刚体运动（或令 `c_1 = p_board`、`RDL1 = V1:2 = DIE1`），此时 `residual_dies == 0`、`residual_fixed_via == 0`，FEM 求解最大应变 `max_strain_pct == 0.0`，最终世界坐标下所有图形精确平移旋转至 `(dx, dy, θ)`。
3. **双 DIE 差分减载测试**：`DIE1 = (+30, +20, +0.2°)`、`DIE2 = (+26, +18, +0.1°)`、`RDL1 = (+28, +19, +0.15°)`、`V1:2 = (+15, +10, +0.08°)`：
   - 验证变形后 `DIE1`/`DIE2` 上所有运动过孔质心与精确 $T_{\text{DIE}_1}$/$T_{\text{DIE}_2}$ 偏差 `< 1e-3 μm`；
   - 验证 `V1:2` 固定过孔质心与精确 $T_{\text{via}}$ 偏差 `< 1e-3 μm`；
   - 验证 `封装边框` 坐标纹丝不动，且 `max_strain_pct` 显著低于无 `rigid_base` 基准。
4. **端到端联调测试**：使用 `RealDataAnalyse` 选 `[方案三]DieWarpStudio`，将方案二输出的 `*_ERROR.xlsx` + `*_compensation.xlsx` 放入 `Excel/`、首轮 `.oas` 放入 `Template/`，完整跑通补充计算与自动合并输出。
