> 返回[本批次问题记录](./README.md) · [执行方案与验证计划](./COIP-v2-执行方案与验证计划.md) · [问题清单索引](../README.md)。

# Phase 2 实测报告：D2 静态前置门槛打通（木宝箱 & 石质地压板）

| 项目 | 内容 |
| --- | --- |
| 验证日期 | `2026-12-09` |
| 关联阶段 | Phase 2（Step 2.1 木宝箱解除 `STOP_STATIC_SEAM` + Step 2.2 石质地压板解除 `STOP_STATIC_VISUAL`） |
| 基准提交 | `2f25beb`（Phase 1 全量代码与 619 项回归通过） |
| 产物目录 | [phase2-static-prototypes/](./phase2-static-prototypes/) |
| 视频 API 消耗 | **0 tokens**（全部为静态锚图、像素化、确定性运动学合成与离线静态门禁验证） |

---

## 一、总览结论：两项历史静态止损已全部解除

| 原型 | 历史止损原因（`docs/coip-evidence.md`） | Phase 2 实测门禁 | 核心突破数据 |
| --- | --- | --- | --- |
| **木宝箱（Step 2.1）** | `STOP_STATIC_SEAM`（刚性对齐底座 IoU 仅 `0.8319` / F1 `0.7191`；硬拼底座后左右箱口留明显洋红透底缺缝与 3/4 透视错位，未量化产生 1,285 杂色） | **`PASS_STATIC_ALL`（11 / 11）** | 锚定前原生下半箱体 IoU **`0.9965`** / F1 **`0.9982`**；锁定底座 IoU = **`1.0`**、`changed_rgba = 0`；原生与 128 舞台透底接缝 = **`0 / 0 px`**；`C_P` 收敛至 **43 色**、非金币像素越界 = **`0 px`** |
| **石质地压板（Step 2.2）** | `STOP_STATIC_VISUAL`（3/4 固定石框左右与后沿比下压活动面高 4 px，无零重叠上方踩踏面；原尺寸有重复横纹） | **`PASS_STATIC_ALL`（14 / 14）** | 纯 2D 正交侧视；活动踩踏板顶面严格高于固定基座（抬起净高 **+9 px**，下压 `dy=+3 px` 后净高仍 **+6 px**）；无遮挡平直可踩踏宽 **`38 px`**（覆盖船长 25 px 战靴，起止重迭 **`0 px`**、接触距离 **`1.0 px`**）；固定非符文底座差异 **`0 px`**；Phase 1 `EventSpec(amount_y=3)` + Module B 25 帧遮挡重建 **`168 → 0 px` 洞** |

---

## 二、Step 2.1 — 木宝箱（解除 `STOP_STATIC_SEAM`）

### 2.1 构造方法与工程约束
脚本：[build_chest_prototype.py](./phase2-static-prototypes/build_chest_prototype.py) · 指标报告：[chest/static_gate_report.json](./phase2-static-prototypes/chest/static_gate_report.json) · 8x 视觉审核图：[chest/chest_static_review.png](./phase2-static-prototypes/chest/chest_static_review.png)

1. **透视锁定开箱生成**：以原 `chest-closed.png` 下半箱体（木板、铁护角、四足、正面锁体、右侧搭扣与 3/4 机位）为绝对几何锚点，结合 `chest-open.png` 的翻盖与金币材质风格生成对齐开箱图，**未做任何像素平移前**下半箱体在 1024×1024 网格上即达到 `IoU = 0.99648`、`F1 = 0.998237`（旧 `B/17` 仅 `0.7944 / 0.6595`，刚性平移后也仅 `0.8319 / 0.7191`）。
2. **禁止独立 bbox 裁切 + 共享网格下采样**：闭箱与开箱复用完全一致的 `1024×1024 → 72×72 → offset (49, 51)` 冻结配准与 `ground_y = 106`（与 `B/17/initial-registration.json` 逐像素一致）。
3. **色板锁定（`PixelProp` 43 色 `C_P` + 8 色 `C_new`）**：
   - `prop-start.png` 经 `PixelProp` 量化为 43 色清晰像素色板 `C_P`（较旧版 1,285 杂色压缩 **96.7%**）；
   - `prop-end.png` 下半固定底座 997 个像素与 `prop-start.png` **逐字节一致**（`fixed_base_changed_rgba = 0`）；
   - 翻开木盖与箱口内壁严格 Oklab 投影回 `C_P`（`non_coin_outside_cp_px = 0`）；
   - 仅箱口内部金币区 `[71, 81, 98, 84]` 放行 8 个暖金 `C_new` 色值（对 `C_P` 最小 $L_\infty$ 距离 `25–56`，初态出现 `0 px`，ROI 外出现 `0 px`，终态有效可检 `45 px`）。

### 2.2 量化对比（旧 `B/17` vs Phase 2）

| 指标 | 旧 `B/17`（`STOP_STATIC_SEAM`） | Phase 2 实测（`PASS_STATIC_ALL`） |
| --- | --- | --- |
| 锚定前下半箱体 IoU / F1 | `0.7944 / 0.6595`（刚性平移后 `0.8319 / 0.7191`） | **`0.9965 / 0.9982`**（`dx=0, dy=0`） |
| 锁定底座 IoU / `changed_rgba` | `1.0 / 0`（但强拼出左右缝隙） | **`1.0 / 0`**（997 固定像素全绿） |
| 原生 / 128 舞台封闭透底接缝 | 左右两侧存在可见洋红三角形透底缝 | **`0 px / 0 px`**（`#FF00FF` 拷打图零漏色） |
| `prop-start` / `prop-end` 唯一色数 | `1,285 / 1,305`（523 新增杂色） | **`43 / 47`**（非金币新增色 **`0 px`**） |
| 合法金币 `C_new`（$L_\infty \ge 24$） | 46 px（混有未量化边噪） | **`45 px`（8 色，$L_\infty \in [25, 56]$，ROI 外 `0 px`）** |
| `EventSpec(motion="in_place", terminal)` 舞台兼容性 | 未过静态门禁 | **通过**（与港长起止重叠 `0 px`） |

---

## 三、Step 2.2 — 石质地压板（解除 `STOP_STATIC_VISUAL`）

### 3.1 构造方法与工程约束
脚本：[build_plate_prototype.py](./phase2-static-prototypes/build_plate_prototype.py) · 指标报告：[plate/static_gate_report.json](./phase2-static-prototypes/plate/static_gate_report.json) · 8x 视觉审核图：[plate/plate_static_review.png](./phase2-static-prototypes/plate/plate_static_review.png)

1. **纯 2D 正交侧视几何草图 + 单次初态 AI 风格化**：程序生成无后墙、无两侧高围栏的双层正交石质地压板草图 [plate-sketch.png](./phase2-static-prototypes/inputs/plate-sketch.png)，仅对抬起初态做单次风格化（继承原石材质感与北欧符文风格，完全去除 3/4 凹槽围栏）。
2. **`PixelProp` 定稿初态 `plate-up.png`**：按 `ground_y = 106`、宽 `54 px`（`x = 58..112, y = 84..106`）定稿为 18 色清晰石质像素图；活动顶板位于 `y = 84..93`，固定石座位于 `y = 93..106`，正面刻入 3 枚清晰 5×5 像素北欧暗色符文。
3. **Phase 1 `prop_kinematics` 100% 确定性生成终态 `plate-down.png`**：
   - 直接调用 Phase 1 升级的 `split_prop(plate_up, base=base_mask, base_on_top=True)` + `translate(parts, (0, +3)).render()`，使活动踩踏板精确垂直下沉 **`3 px`**（`y = 84 → 87`），底边干净隐入固定石座插槽；
   - 仅点亮正面符文槽 `[73, 96, 97, 104]` 内 34 个像素为 3 个暖琥珀金 `C_new` 色值（对初态石板最小 $L_\infty$ 距离高达 **`91–107`**，初态与 ROI 外均 **`0 px`**）。

### 3.2 量化对比（旧 `A4` vs Phase 2）

| 指标 | 旧 `A4`（`STOP_STATIC_VISUAL`） | Phase 2 实测（`PASS_STATIC_ALL`） |
| --- | --- | --- |
| 活动顶板垂直下沉量 | 初版 1 px（不达标）→ 补丁 3 px | **`3 px`**（`y=84 → 87`，`>= 2 px` 门槛） |
| 固定框相对活动面顶缘净高（UP / DOWN） | 后沿与侧墙反高于活动面 **−4 px**（无法踩踏） | **`+9 px`（UP）/ `+6 px`（DOWN）** |
| 上方零重叠无遮挡平直可踩踏宽度 | `0 px` | **`38 px`（UP & DOWN）**（完整容纳船长 25 px 战靴） |
| 角色站立接触与重叠（起 / 止） | 必然与固定石墙穿模 | **起止重叠 `0 / 0 px`，接触距离 `1.0 / 1.0 px`** |
| 固定非符文底座 IoU / F1 / RGBA 差异 | 受修图残留横纹影响 | **`1.0 / 1.0 / 0 px`** |
| 接缝透明空洞（UP / DOWN） | 存在亮痕与凹缝 | **`0 px / 0 px`** |
| 符文 `C_new`（$L_\infty \ge 24$） | 25 色（`L_inf` 40–87） | **3 精简色（34 px，$L_\infty \in [91, 107]$，ROI 外 `0 px`）** |
| Phase 1 `EventSpec(amount_y=3, actor_dy=3)` | 早期引擎不支持垂直位移 | **原生通过**（`stage_images` 校验全绿） |
| Phase 1 Module B 25 帧靴底遮挡压测 | 未验证 | **`mode = "parametric"`，`mean_vt_iou = 1.0`，遮挡洞 `168 → 0 px`** |

---

## 四、下一步衔接（Phase 3 / 可选视频实测）

- **木宝箱**与**石质地压板**的静态前置止损均已彻底解除，已生成可直接投入 Forge 交互事件工作台冻结与 Vidu 视频实验的 128×128 规范锚图组（`actor-start/end`、`prop-start/end`、`merged-start/end`、`stationary-mask`、`C_new-region`、`C_new.json`）。
- 接下来可根据需要二选一或顺序推进：
  1. **进入 Phase 3**：汇总 Phase 0–2 完整数据，更新 `docs/coip-evidence.md` 与 `RESEARCH.md`，收口 `COIP-01`；
  2. **先执行真实视频生成 + Godot 4.7 验收**（若授权使用 Vidu API，为宝箱与地压板各跑 1 条 1 秒视频，走完 COIP v2 全链路实测后再写入 Phase 3 论文文档）。
