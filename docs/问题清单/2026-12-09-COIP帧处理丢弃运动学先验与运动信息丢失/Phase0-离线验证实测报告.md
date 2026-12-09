> 返回[本批次问题记录](./README.md) · [COIP v2 执行方案与验证计划](./COIP-v2-执行方案与验证计划.md) · [问题清单索引](../README.md)。

# COIP v2 Phase 0 零成本离线验证实测报告

| 项目 | 内容 |
| --- | --- |
| 实测时间 | `2026-12-09T17:12:13-05:00` |
| 关联问题 | `COIP-01` |
| 基准提交 | `b7e5e61c4fdb`（零生产代码修改、零 API 费用） |
| 数据来源 | `COIP-all-art` 既有 25 帧原生解码原片与 SAM 2.1 掩码（`B/14`、`B/18`、`B/19`） |
| 归档产物 | 解压目录：[phase0-offline-results/](./phase0-offline-results/) · 完整打包：[phase0-offline-results.zip](./phase0-offline-results.zip)（1.1 MB） |

---

## 一、总体实测裁决（Go / No-Go）

| 模块 | 实验范围 | 核心量化结果 | Phase 1 拍板 |
| --- | --- | --- | --- |
| **模块 A（底层信号净化）** | 港灯 3 种子 + 拉杆 Push（4 视频 / 100 帧） | 港灯 `2101` 灯冠洋红 `11 → 0 px`（`-100%`）；`2102`/`2103` 降幅 `93.3%`/`96.6%`（`#24` 全归零）；拉杆 1–2 px 细杆存活率 **`99.87%`** | ✅ **直接进入 Phase 1** |
| **模块 B（COIP-01 参数化重建）** | 高低木门 6 视频 + 木箱 3 种子 + 拉杆 Push（10 视频 / 250 帧） | 物理合规木门（`high/low-2103`）`V_t IoU = 0.980/0.986`，手形/把手遮挡缺口 **`302 → 0`、`492 → 0`**；4 条左侵/异常门视频 100% 被残差门禁诚实拦截回退；木箱 3 种子 `V_t IoU = 0.994–0.999`，严格保持 **`0/25` 脱手与 `0` 穿模**；拉杆拆出真实降级根因（纯黑背景撞角色黑描边） | ✅ **门 / 箱合入主线；拉杆保留引擎能力、不硬切交集** |
| **模块 C（运动门控去闪）** | 木箱 + 高/低门 + 港灯（4 视频 / 100 帧） | 静止躯干/帽子/胡子跳色闪烁下降 **`35%–78%`**，全部 4 个样本移动肢体拖影 **`0 px (0.0%)`**（对比朴素固定坐标滞回产生 172–232 px 严重残影） | ✅ **直接进入 Phase 1** |

---

## 二、实验 A：模块 A（底层信号安全净化）详细结果

脚本：[exp_a_signal.py](./phase0-offline-results/exp_a_signal.py) · 原始 JSON：[exp_a_results.json](./phase0-offline-results/exp_a/exp_a_results.json)

| 样本 | 舞台 | 背景色 | 漂移帧数 | 旧版背景渗漏像素 | 新版模块 A 渗漏像素 | `#0 / #24` 对比 | 物件像素存活率（均 / 最低） | 视觉证据 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `lantern-2101` | `128×128` | `[255,0,255]` | 23 / 25 | 11 | **0**（-100%） | `2/9 → 0/0` | `99.92% / 98.36%` | [8×灯冠](./phase0-offline-results/exp_a/lantern_2101_crown_8x.png) · [8帧条](./phase0-offline-results/exp_a/lantern_2101_compare.png) |
| `lantern-2102` | `128×128` | `[255,0,255]` | 23 / 25 | 30 | **2**（-93.3%） | `11/19 → 2/0` | `99.77% / 96.41%` | [8×灯冠](./phase0-offline-results/exp_a/lantern_2102_crown_8x.png) · [8帧条](./phase0-offline-results/exp_a/lantern_2102_compare.png) |
| `lantern-2103` | `128×128` | `[255,0,255]` | 21 / 25 | 59 | **2**（-96.6%） | `10/19 → 2/0` | `99.10% / 96.41%` | [8×灯冠](./phase0-offline-results/exp_a/lantern_2103_crown_8x.png) · [8帧条](./phase0-offline-results/exp_a/lantern_2103_compare.png) |
| `lever-push-2101` | `87×45` | `[0,0,0]` | 0 / 25 | 8 | **0**（-100%） | `0/1 → 0/0` | `99.87% / 99.59%` | [8帧条](./phase0-offline-results/exp_a/lever_push_2101_compare.png) |

**关键结论**：
1. 必须将确认后的封闭背景内洞**同时从 `witness` 以及 SAM 的 `actor`/`prop` 掩码扣减**，才能彻底清除 `dual_track.py:312` `union` 带来的灯冠洋红洞。
2. 窄带 Alpha 解混的 **`alpha* < 0.25` 删透明护栏**（`0.25 ≤ alpha* < 0.96` 仅做 RGB 去溢色、不缩 Alpha）成功防止了 1 px 铁丝与 2 px 拉杆被 `_area_sample` 误抹。
3. 接入 `_observe_key` 动态逐帧背景估计至关重要：不接时，漂移帧会让静态 `boundary_foreground` 在门/箱上大面积失灵（实验 B 初期对照组中 IoU 直接跌至 `0.20`），接上后立刻恢复至 `0.99+`。

---

## 三、实验 B：模块 B（COIP-01 物件参数化非模态重建）详细结果

脚本：[exp_b_kinematic.py](./phase0-offline-results/exp_b_kinematic.py) · 原始 JSON：[exp_b_results.json](./phase0-offline-results/exp_b/exp_b_results.json)

### 3.1 高/低把手木门（6 条原片）

| 样本 | A3b 记录左侵 | 判定模式 | 未遮挡 `mean V_t IoU` | `mean V_t MAE` | 越界帧数（最大连续） | 遮挡缺口（旧 → 新） | 对比图 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `door-high-2103` | `0 px` | **`parametric`** | **`0.9804`** | `2.88` | 1（1） | **`302 → 0 px`** | [对比图](./phase0-offline-results/exp_b/door_high-2103_compare.png) |
| `door-low-2103` | `0 px` | **`parametric`** | **`0.9862`** | `3.19` | 1（1） | **`492 → 0 px`** | [对比图](./phase0-offline-results/exp_b/door_low-2103_compare.png) |
| `door-high-2101` | `17.5 px` | `sam_fallback` | `0.6007` | `7.99` | 18（18） | 诚实回退 | [对比图](./phase0-offline-results/exp_b/door_high-2101_compare.png) |
| `door-low-2101` | `26.5 px` | `sam_fallback` | `0.8989` | `4.05` | 4（4） | 诚实回退 | [对比图](./phase0-offline-results/exp_b/door_low-2101_compare.png) |
| `door-low-2102` | `22.5 px` | `sam_fallback` | `0.8596` | `4.80` | 7（7） | 诚实回退 | [对比图](./phase0-offline-results/exp_b/door_low-2102_compare.png) |
| `door-high-2102` | `0 px`（中段变形） | `sam_fallback` | `0.9582` | `4.25` | 3（3） | 诚实回退 | [对比图](./phase0-offline-results/exp_b/door_high-2102_compare.png) |

**关键结论**：
- 物理合规视频（`high-2103`、`low-2103`）在参数化重建下，中段被手掌挡断的金色把手与门板 **100% 恢复完整（0 缺口）**，且 `V_t IoU > 0.98`；
- 所有违背物理向左反开的门视频（`high-2101`、`low-2101`、`low-2102`）全部被未遮挡残差门禁准确拦截为 `out_of_manifold_motion` 整段回退，彻底避免“把右开门板硬贴到左开视频上导致手抓空气”的穿帮。

### 3.2 木箱（3 种子，对比 `smooth_w = 0.0` vs `0.01`）

| 样本 | `smooth_w` | `mean V_t IoU`（最低） | 旧 / 新脱手（`gap > 2`） | 旧 / 新最大间隙 | 旧 / 新穿模 | 对比图 |
| --- | --- | --- | --- | --- | --- | --- |
| `crate-2101` | `0.0` / `0.01` | `0.9943` (`0.9717`) | `0 / 0` | `2 / 2 px` | `0 / 0` | [对比图](./phase0-offline-results/exp_b/crate_2101_sw0.0_compare.png) |
| `crate-2102` | `0.0` / `0.01` | `0.9957` (`0.9693`) | `0 / 0` | `2 / 2 px` | `0 / 0` | [对比图](./phase0-offline-results/exp_b/crate_2102_sw0.0_compare.png) |
| `crate-2103` | `0.0` / `0.01` | `0.9989` (`0.9717`) | `0 / 0` | `2 / 2 px` | `0 / 0` | [对比图](./phase0-offline-results/exp_b/crate_2103_sw0.0_compare.png) |

**关键结论**：3 种子全部高保真通过硬门禁（`V_t IoU ≥ 0.994`，0 脱手、0 穿模），且彻底清除了木箱斜木条上的白色去背噪点。

### 3.3 红柄拉杆 Push（真实降级根因拆解）

- **参数化物件本身成功**：拟合转轴 `(39, 30)`、终角 `-70°`，RotSprite 4× 重渲染后 `endpoint_prop_iou` 从 `[0.9405, 0.9647]` 升至 **`[1.0, 1.0]`**，全程无 `low_obs` 帧（最低有效观测 `143 px`），对比图见 [lever_push_compare.png](./phase0-offline-results/exp_b/lever_push_compare.png)。
- **实测拆出的真正降级根因**：
  1. 触发 `< 0.88` 端点门禁的是**角色轨 `actor`**（`old_endpoint_actor_iou = [0.8586, 0.8660]`），而非拉杆 `prop`；
  2. 未定像素峰值（`13.26% → 12.12%`）中，`SAM_actor ∩ SAM_prop` 重叠占比为 **`0.0%`**，真正根源是 `sprite_matte` 给拉杆选了**纯黑 `[0, 0, 0]` 背景色**，与工人黑描边/黑靴子发生撞色。
- **工程决策**：Phase 1 不为拉杆引入额外的“交集手部硬切”，既有纯黑底原片诚实维持 `FALLBACK_MERGED`。

---

## 四、实验 C：模块 C（角色运动门控 Voronoi 窄带去闪）详细结果

脚本：[exp_c_deflicker.py](./phase0-offline-results/exp_c_deflicker.py) · 原始 JSON：[exp_c_results.json](./phase0-offline-results/exp_c/exp_c_results.json)

默认参数：`delta_motion = 0.045`、`delta_hyst = 0.022`、`tau_max = 0.12`，配合帧间整数平移估计（`|dx| ≤ 3, |dy| ≤ 1`）。

| 样本 | 调色板数 | 估计累计位移 `dx` | 瞬时 Oklab 静止跳色 | 朴素固定坐标滞回（移动残影） | **v2 运动门控滞回静止跳色** | **v2 移动残影** | 对比图 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `crate-2101` | 8 | `+21 px` | `17 (0.25%)` | **172 px (`11.68%`)** | **`11 (0.16%, -35%)`** | **`0 px (0.0%)`** | [对比图](./phase0-offline-results/exp_c/actor_crate-2101_deflicker.png) |
| `high-2101` | 20 | `0 px` | `394 (0.92%)` | `0 px (0.0%)` | **`87 (0.20%, -78%)`** | **`0 px (0.0%)`** | [对比图](./phase0-offline-results/exp_c/actor_high-2101_deflicker.png) |
| `low-2101` | 20 | `0 px` | `483 (1.12%)` | **14 px (`13.08%`)** | **`146 (0.34%, -70%)`** | **`0 px (0.0%)`** | [对比图](./phase0-offline-results/exp_c/actor_low-2101_deflicker.png) |
| `lantern-2101` | 20 | `0 px` | `499 (1.22%)` | **232 px (`23.92%`)** | **`195 (0.48%, -61%)`** | **`0 px (0.0%)`** | [对比图](./phase0-offline-results/exp_c/actor_lantern-2101_deflicker.png) |

**关键结论**：运动门控 + 帧间平移补偿 + Voronoi 窄带与 `tau_max` 上限完全消除了朴素滞回的 172–232 px 运动拖影，同时把角色静止区闪烁压低 **35%–78%**，可直接合入 Phase 1 交付表现层（量化前保留 `cross_entity` 审计）。
