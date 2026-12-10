> 返回[问题清单索引](../README.md)。

# COIP 帧处理丢弃运动学先验与运动信息丢失

| 项目 | 内容 |
| --- | --- |
| 记录时间 | `2026-12-09T14:34:31-05:00` |
| 基准提交 | `b7e5e61c4fdb`（工作区基于该提交） |
| 归档提交 | `d996f34`（Phase 0/1 `2f25beb` → Phase 2 `c4f7aa6` → Phase 3 闭环与跨栈校验同步 `d996f34`） |
| 登记问题 | `COIP-01` |
| 跟进问题 | — |

## 问题条目

| 编号 | 影响环节 | 登记现象 | 验证方法 |
| --- | --- | --- | --- |
| COIP-01 | COIP 帧处理、双轨拆层与局部修复（`event_delivery.py` / `dual_track.py` / `sam_bridge.py` / `frame_ops.py`） | 交互事件第 1 棒已通过 `prop_kinematics.py` 持有物件完整几何运动学模型，但仅用于生成首末两张静态锚图，进入 `split_video()` 后运动学先验被丢弃；下游按无先验纯 2D 像素袋做互斥切分与静止区局修，导致运动物件被角色手部遮挡时必然留洞（高低木门中段手形缺口，中途打断去人露出 94/73 见证缺口像素）、细长强重叠受力件拆层失真并被迫降级（拉杆 Push 峰值未定比例 12.63%、端点 IoU ~0.859 → `FALLBACK_MERGED`） | 使用 `COIP-all-art` 既有 25 帧原生解码原片（高低木门、木箱、拉杆 Push、港灯）进行零 API 成本离线对照：对比现行 SAM 纯像素抠图与「运动先验反推 1D 参数 + `prop_kinematics` 正向重渲染」，检验门板中段遮挡缺口是否归零、拉杆是否通过双轨门禁且未遮挡观测区残差受控、三账口径仍保持 `applied_to_measured_tracks=false` |

## 记录

### 1. 现象与实测证据

对 `COIP-core-art` / `COIP-all-art`（`e0e68ae` 归档）及 [实验数据与评测口径](../../coip-evidence.md) 进行目视帧表与代码联合核查，确认以下系统性差异：

- **静止物件（港口灯柱 `lantern`）整体完成度最高**：轮廓全程不变，角色仅侧触点亮，安全静止写入覆盖 5,167 像素帧且 0 违规。
- **运动物件（高低木门、木箱、红柄拉杆）存在结构性缺陷**：
  - 高/低把手木门 `prop` 独立轨在中段接触帧（高门 #2–6、低门 #5）留有清晰的手掌半圆遮挡缺口；Godot 4.7 中途打断隐藏角色后分别露出 94、73 个背景缺口像素；安全静止写入量为 `0 / 0`。
  - 木箱安全静止写入量为 `0 / 0`，依赖纯视频像素拆层，表面偶有去背小白点。
  - 红柄拉杆 Push 在细杆与手部强重叠处拆层崩坏（峰值未定比例 12.63%，端点 IoU 约 0.859），即使换用自动细部提示仍降级为 `FALLBACK_MERGED`。

### 2. 根因拆解：当前帧处理流水线的 4 次不可逆运动信息丢失

本质原因在于：**系统把一个“已知低维几何与运动规律的刚体物件”，在进入帧处理后降级当成了“无先验的纯 2D 像素袋”去逐帧硬抠。** 信息在 4 个环节连续丢失：

1. **第 1 次丢失 —— 运动学先验在跨棒交接时被主动丢弃**
   - 第 1 棒 [event_stage.py](../../../Tools/SpritePipeline/sprite_pipeline/coip/event_stage.py#L194-L215) 已经通过 [prop_kinematics.py](../../../Tools/SpritePipeline/sprite_pipeline/coip/prop_kinematics.py) 持有完整的物件拆分（固定底座 `base` + 可动主体 `body` + 刚性附件 `attachments`）及确定性运动原语（`translate`、`rotate_2d`、`hinge_swing`、`in_place`），甚至已具备无把手裸门板纹理支持 `_registered_surface`。
   - 但该引擎仅被用于生成 `prop-start` / `prop-end` 两张锚图。进入第 4 棒 [event_delivery.py `split_video()`](../../../Tools/SpritePipeline/sprite_pipeline/coip/event_delivery.py#L123-L150) 时，接口签名 `split_video(root, token, anchors, ground, actor_delta)` **未传递 `motion`、`pivot`、`amount` 或物件分部结构**，下游帧处理对物件运动规律完全“失忆”。

2. **第 2 次丢失 —— 2D 单层合体视频的物理遮挡销毁中间态像素**
   - Vidu 输出为单层 2D RGB 视频，无 Z-buffer 或独立图层。当第 $t$ 帧手部位于运动门板前方时，前景手部像素直接覆盖并销毁门板像素。
   - **静止物件 vs 运动物件的本质差异**：港灯被挡住的位置在第 0 帧与第 24 帧同一坐标处原样存在（信息仅被暂遮）；而半开门板处于中间展开态，手掌背后那约 90 个像素在第 0 帧原本是透明背景，在第 24 帧又对应另一展开宽度下的不同位置——**在全片 25 帧与首末两张静图中均不存在直接像素供体**。

3. **第 3 次丢失 —— 像素级互斥减法与面积阈值下采样进一步削空受力区**
   - [sam_bridge.py `split_visible()`](../../../Tools/SpritePipeline/sprite_pipeline/coip/sam_bridge.py#L230-L239) 采用严格互斥减法（`actor - prop`、`prop - actor`）：
     - 推门时手掌覆盖区划归 `actor`，`prop` 层在此直接置为透明（形成手形洞）；
     - 扳拉杆时 2–3 px 细杆与手部掩码高度重叠，互斥减法把重叠受力段同时从双方剔除，全部打入 `unresolved`。
   - [dual_track.py `project_visible()`](../../../Tools/SpritePipeline/sprite_pipeline/coip/dual_track.py#L317-L332) 与 [pixelize.py `_area_sample()`](../../../Tools/SpritePipeline/sprite_pipeline/coip/pixelize.py#L44-L68) 按 50% 覆盖率缩回目标网格，并从 `actor`/`prop` 中再次减去 `unresolved` 占比 ≥ 50% 的像素格，进一步削弱细长运动件轮廓。

4. **第 4 次丢失 —— 局部修复规则仅保护静止区，对运动区永久锁死**
   - 工序 1 [gates.py `clean_unresolved()`](../../../Tools/SpritePipeline/sprite_pipeline/coip/gates.py#L419-L488)：仅对视频里仍残留的 `unresolved` 像素做单轮归属分配，无法凭空恢复已被划归 `actor` 的门板被遮像素。
   - 工序 2 [dual_track.py `PropPriors.material()`](../../../Tools/SpritePipeline/sprite_pipeline/coip/dual_track.py#L396-L407) 与 [sam_bridge.py `restore_hidden_prop()`](../../../Tools/SpritePipeline/sprite_pipeline/coip/sam_bridge.py#L241-L252)：对 `kind == "geometry"` 强制扣除初末态发生变化的像素（严禁把旧位静图复制回运动区），且工作台默认调用 [event_delivery.py 第 151、165 行](../../../Tools/SpritePipeline/sprite_pipeline/coip/event_delivery.py#L151-L166) 传入的 `confirmed_hidden` 为全空掩码 `blank`。
   - 工序 3 [frame_ops.py `safe_static_mask()` / `restore_static()`](../../../Tools/SpritePipeline/sprite_pipeline/coip/frame_ops.py#L80-L120)：仅允许在 `stationary` 固定底座、连续两帧可见、且排除邻近 3 帧角色扫过区并向内腐蚀 `guard_px=1` 后的安全区 $L_t$ 内写入，因此运动门板与移动木箱的静态写入均为 `0`。

### 3. 拟定改进方向（方案 1：视频作为运动先知 + 参数化物件重合成）

**核心逻辑转换**：被手部遮挡时，丢失的只是“局部像素”，而不是“运动状态”——只要物件未遮挡的可见部分（如门板上下 85% 区域、拉杆露出杆身、木箱右侧）仍在画面中，其低维刚体运动参数 $\hat{\theta}_t$ 在视频里并未丢失。

1. **打通第 1 棒到第 4 棒的先验传递**：将 `motion`、`pivot`、`amount` 及 `PropParts` 正式透传至交付拆层管线。
2. **离散参数候选库 + 未遮挡区反推 + 时序 DP 平滑**：
   - 利用现有 `prop_kinematics.py` 离线预渲染合法范围内的完整干净候选图（木门展开宽度 `extent_t`、木箱整数位移 `x_t`、拉杆旋转角 `θ_t`、港灯灯芯亮度 `β_t`）；
   - 逐帧排除膨胀后的角色掩码，仅在可信未遮挡观测区 $V_t$ 内计算各候选图的轮廓/颜色匹配误差；
   - 经 1D Viterbi 动态规划消抖得到每帧最优参数 $\hat{\theta}_t$，直接用干净原画候选图作为物件轨 $\tilde{F}^P_t$，从物理上消除动态遮挡手形洞并有望使拉杆升级为 `PASS_DUAL_TRACK`。
3. **反向赋能角色轨与非刚体兜底**：
   - 已知精确物件像素 $\tilde{F}^P_t(x,y)$ 后，可在接触重叠区把角色像素从物件上差分分离，降低 `unresolved` 比例；
   - 保留观测残差门禁：若未遮挡区重建残差超阈值（例如自由形变非刚体物件），自动回退至现有 SAM 拆层路径；
   - 严格沿用三账分计制度，独立记录原生观测、参数化重合成与门禁审计结果，绝不覆盖 `Pre_Calibration` 原始测量层。

## 本目录文档

- [COIP-v2-执行方案与验证计划.md](./COIP-v2-执行方案与验证计划.md)：经三方两轮源码级对抗审查定稿的完整分阶段执行步骤、源码护栏、四账防作弊口径与架构影响评估。
- [Phase0-离线验证实测报告.md](./Phase0-离线验证实测报告.md)：零 API 成本离线验证（实验 A / B / C）完整量化表、目视结论与 Phase 1 拍板依据。
- [phase0-offline-results/](./phase0-offline-results/) 与 [phase0-offline-results.zip](./phase0-offline-results.zip)：Phase 0 全部脚本、原始 JSON 数据与 18 张并排/放大对比图打包归档。
- [Phase2-D2静态前置门槛实测报告.md](./Phase2-D2静态前置门槛实测报告.md) 与 [phase2-static-prototypes/](./phase2-static-prototypes/)：Phase 2 木宝箱（解除 `STOP_STATIC_SEAM`，11/11 通过）与石质地压板（解除 `STOP_STATIC_VISUAL`，14/14 通过）的完整构建脚本、128×128 规范锚图组、静态门禁报告与 8x 视觉审核板。
- [phase3-production-ablation/run_phase3_ablation.py](./phase3-production-ablation/run_phase3_ablation.py)、[phase3-production-ablation/README.md](./phase3-production-ablation/README.md)、[phase3_ablation_results.json](./phase3-production-ablation/phase3_ablation_results.json) 与 [oracle_benchmarks.json](./phase3-production-ablation/oracle_benchmarks.json)：无个人路径的 CLI 可复现生产级配对消融（**13 独立视频 / 14 组配置**）、独立真值遮挡/残影基准及 4 份代表性实导交付包（`representative-packages/`，每份完整保留三账逐帧读数与可核验归档引用）。逐字节核验 `Post_L1` 不变与 `applied_to_measured_tracks=false`；14 组底色诚实标为 `recomputed_sprite_matte`，并在真实 `B/22` 冻结 `sprites.json` 与 `plate-normal-entry` `upload.json` 上验证 `frozen_record` 优先读取逻辑；明确拆列四类判定（历史归档交付 `13/14` / 归档局修重判 `13/14` / 工作台旧流程原片复跑 `0/14` / COIP v2 包判定 `13/14`）；可播放槽位满画幅不透明数 `74/112 → 0/112`；实际 8 槽交接由 `delivery.zip` 直接回读评分（`lever-push-2101` 净化合体 `#21=2.4262 / #24=1.3511 / 原生#23=2.3384`，双轨候选 `5.7473` 仅记诊断）；6 条木门区分“物件完整”与“手仍贴住把手”（`high-2103` `+302 px`、`low-2103` `+492 px` 合计 `+794 px` 且真实准确度记 `unknown`，`high-2102` 在 `#8–#10` 握持推进期触发 `grasp_coupling_regression` 诚实回退保住 `y=38` `5` 空列贴合，左侵 3 门触发 `out_of_manifold_motion`）；独立真值基准分列压板（`168/168`, `1.0000` IoU）、脚本构造 `64×40` 合成门（`0.8750` IoU，非宝箱素材）、木宝箱（`in_place` 离线交付已核验，运动遮挡恢复记 `未实测`）与旧位透明区残留负对照（`transparent_ghost_px = 1` 成功检出）。
- [COIP-v2-实验结果对比总览.html](./COIP-v2-实验结果对比总览.html)：100% 单文件离线自包含交互式对比总览页（全部 14 组配置逐帧播放器与全部审阅图 base64 内嵌，0 外部/相对链接，明确区分双轨成品 / 净化合体降级 / 诊断候选 / 未净化原始观测）。
- 论文证据同步：[docs/coip-evidence.md](../../coip-evidence.md)、[docs/asset-packages.md](../../asset-packages.md) 与 [RESEARCH.md](../../../RESEARCH.md) 已同步更新上述口径、四列判定、ZIP 回读交接误差、铰链握持期审计、独立真值基准与宝箱/地压板 4 阶段验证状态矩阵。
- 跨栈输入校验与正常入口同步：除既有 6 项运动参数外，新增通用“几何运动 + 局部外观变化”合同字段（`side: left | right | top | stage` 与 `approved_new_colors`）并同步至纯 Zod 契约 [interaction-event-contract.mjs](../../../lib/workbench/interaction-event-contract.mjs)、Runtime Bridge / CLI 适配器 [interaction-event.mjs](../../../lib/workbench/adapters/interaction-event.mjs)、MCP 清单 [manifest.json](../../../workbench/manifest.json)、资产包校验 [asset-packages.mjs](../../../lib/workbench/asset-packages.mjs)（支持可选 `raw_observed_comparator`）、前端工作区与播放器 [components/interaction-event/](../../../components/interaction-event/)（支持 `approved_new_colors` 原始文本逐字输入、整串粘贴、退格改错、非法值拦截与首次编辑使冻结失效）与 Python 后端。石质地压板已走通真实浏览器与正常 `Events` 入口（`prop-end` / `merged-end` / `P_S1` 均 `0` RGBA 差）并通过漏亮 / 越界改色 / 擅改底座拦截测试。
