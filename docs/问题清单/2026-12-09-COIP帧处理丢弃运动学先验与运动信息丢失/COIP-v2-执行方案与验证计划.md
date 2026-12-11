> 返回[本批次问题记录](./README.md) · [问题清单索引](../README.md)。

# COIP v2 帧处理与非模态重建执行方案与验证计划

| 项目 | 内容 |
| --- | --- |
| 制定时间 | `2026-12-09T16:40:35-05:00` |
| 关联问题 | `COIP-01`（及灯冠内洞洋红残留、角色逐帧闪烁、宝箱/地压板静态门槛） |
| 基准提交 | `b7e5e61c4fdb`（`paper-COIP`） |
| 评审状态 | 已完成三方（主代理 + `pro` 子代理 + `inherit` 子代理）两轮源码级对抗审查与收敛定稿 |
| 架构影响级别 | **局部增量改造**（核心改动收口在 `Tools/SpritePipeline/sprite_pipeline/coip/` 后处理与先验透传，不改动三进程拓扑、MCP/Bridge/Web 协议、单笔付费账本状态机、ZIP 播放契约与 Godot 接入） |

---

## 一、总体目标与边界

### 1.1 核心目的
在不破坏现有 Forge 工作台架构、不增加云端视频预算、不污染 IEEE CoG 论文原始评测口径的前提下，系统性解决 `COIP-core-art` / `COIP-all-art` 实测暴露的 4 类真实画面与交付缺陷：
1. **底层信号脏污**：港灯封闭灯冠内洞残留洋红、底色漂移帧去背失灵、H.264 块边缘压缩糊边；
2. **动态物件运动信息丢失（`COIP-01`）**：高低木门中段去人后门板留手形遮挡缺口（94/73 像素）、红柄拉杆 Push 因强重叠拆层降级为 `FALLBACK_MERGED`；
3. **角色逐帧微闪**：角色静止躯干/帽子/胡子因视频压缩产生的像素沸腾闪烁；
4. **静态前置止损**：宝箱底座透视接缝（`STOP_STATIC_SEAM`）与地压板 3/4 固定石框凹槽（`STOP_STATIC_VISUAL`）。

### 1.2 明确不做的事项（防范围蔓延与学术红线）
经两轮三方对抗审查，以下 5 项设计存在明确工程或学术风险，**不纳入本计划**：
- ❌ **砍掉「零成本因果硬锁（$t < t_{\text{touch}}$ 强制锁死物件为 0）」**：无法解决港灯晚亮（$t > t_{\text{touch}}$），在高门抢跑时会造成角色手臂穿模插进闭门与单帧瞬移，且构成论文 PAR 指标污染。
- ❌ **暂缓「三锚点两段视频接力（`Start → Contact → End`）」**：Vidu 整数秒限制使 Token 翻倍（`43,750`），抹平路线 A 相比 B+ 省 50% 请求的优势，缺少无损 `Contact` 姿势锚图来源，且需重写单笔授权账本状态机。
- ❌ **砍掉「港灯亮度 $\beta_t$ 线性插值」**：会生成不在 `C_P ∪ C_new`（17 色）内的非法中间色，破坏 `EntityPalettes` 门禁；港灯已 `3/3 PASS_DUAL_TRACK`，仅需模块 A 清理内洞洋红。
- ❌ **砍掉「用参数化物件 $\tilde{F}^P_t$ 对角色轨做全局反向 RGB 差分抠人」**：视频 1 px 尺度/位置漂移会导致物件外描边粘到角色手上形成双重残影。
- ❌ **砍掉「原版方案 5（原画躯干 + 视频肢体硬拼接）」**：像素画 1 px 错位即出现断臂/双肩穿帮，大范围弯腰动作会大面积退化，且易产生皮影戏僵硬感。

---

## 二、学术防作弊口径与交付契约兼容性

为严格遵守 `RESEARCH.md` 与 `docs/coip-evidence.md` 的三账红线，并兼容 [event_delivery.py 第 23、227 行](../../../Tools/SpritePipeline/sprite_pipeline/coip/event_delivery.py#L227) 的硬校验（`set(score["accounts"]) != set(ACCOUNTS)`）：

1. **`score["accounts"]` 保持原有 3 键绝对不变**：
   - `Pre_Calibration`：100% 沿用原始解码 + 原始可见分割，专供 RQ1（原生 CPE、PAR、响应时差、左侵、原生 `#23` 接缝 MAE），**严禁模块 A/B/C 写入**。
   - `Post_L1`：100% 沿用现有 `L1Budget(2, 1)` 整场平移校准。
   - `after_local_repair`：保留为纯像素保守局修消融基线（可按配对开关独立对比模块 A 净增益）。
2. **新增独立顶层字段 `score["kinematic_reconstruction"]`**（承载 COIP v2 交付审计，`applied_to_measured_tracks` 强制为 `false`），必报 **5 项反作弊审计指标**：
   - `visible_region_fidelity`：未遮挡可见区 $V_t$ 内参数化物件 $\tilde{F}^P_t$ 与真实视频的轮廓 IoU 与 RGB MAE（自证忠实跟随视频运动）；
   - `occlusion_hole_reduction`：隐藏角色后动态物件遮挡缺口像素减少量（目标：高低门 `94/73 px → 0 px`）；
   - `recomposited_coupling_delta`：重合成后角色与物件的新增穿模像素数及 $\Delta\text{gap}_x$（自证未引入假穿模/假脱手）；
   - `actor_cross_entity_pre_quant`：模块 C 色板量化**之前**的角色轨 `cross_entity` 统计（防止色板量化掩盖串色）；
   - `fallback_audit`：记录 `mode`（`"parametric"` 或 `"sam_fallback"`）、`fallback_reason`、每帧 $\hat{\theta}_t$ 轨迹与 `bridged_low_obs_frames`。

---

## 三、分阶段详细执行步骤

### Phase 0：零 API 成本离线验证（不改动一行生产代码，先用数据拍板）

- **阶段目的**：直接读取本地 `<COIP_ARCHIVE_ROOT>`（`COIP-all-art` 归档目录）中已有的 25 帧原生解码原片与 SAM 掩码，以 **0 元 API 成本、0 仓库侵入** 验证模块 A / B / C 的真实视觉与定量收益，用实测结果确定各参数阈值及每个原型的启用策略。
- **执行载体**：在临时工作/实验目录编写独立离线验证脚本（输出并排帧表 PNG + JSON 指标汇总，不写入 `work/` 既有归档）。

#### Step 0.1 — 实验 A：模块 A（底层信号安全净化）离线对比
- **目的**：验证在彻底消除港灯灯冠洋红洞的同时，不吃掉 1 px 细铁丝、不误杀任何合法内部前景像素。
- **核心细节**：
  1. **动态背景观测**：对每帧调用 `tokenhub_video._observe_key` 计算动态 `border_rgb` 与 `safe_tolerance`（仅 `separated=True` 帧生效）；
  2. **保守内洞扣减**：构造去洞保护色板 `C_guard = palette(a0) | palette(p0) | palette(p1)`；检测所有封闭内部背景连通域，仅当紧贴当帧 `border_rgb` 且远离 `C_guard` 时，**同步从 `witness` 以及 SAM 的 `actor`/`prop` 掩码中扣减**；
  3. **窄带邻域 Alpha 解混**：仅对背景接触边（含内洞边）1–2 HD px（至多 `ceil(scale/2)` HD px）运行；$F_k$ 限于局部 `5×5` 前景邻域颜色与原画色板，带垂距残差上限；**仅 `alpha* < 0.25` 时删透明，`0.25 ≤ alpha* < 1` 仅做 RGB 去溢色而不缩 Alpha**；
  4. **双路径混合采样**：`alpha` / `actor` / `prop` / `unresolved` 全部保留精确 `_area_sample(min_coverage=0.5)`；仅对 `scale ≥ 3` 且覆盖率 `≥ 0.9` 的满覆盖格，用中心核**矢量中位数（medoid）**采样 RGB。
- **验证样本**：港灯 3 种子（`B/18` + `Core/samples/lantern`）+ 拉杆 Push（`Core/samples/lever-push`）。
- **通过门槛（Go Gate）**：
  - 港灯灯冠封闭洋红洞残留像素 = `0`；
  - 拉杆 1–2 px 细杆像素存活率 ≥ 旧路径；
  - 合法内部前景像素误杀数 = `0`。

#### Step 0.2 — 实验 B：模块 B（COIP-01 物件参数化非模态重建）离线盲测
- **目的**：验证 1D 运动参数反推 + `prop_kinematics` 重渲染能否在高低门上实现 0 手形洞、在门板左侵视频上准确触发诚实回退、以及拆解拉杆 Push 的降级瓶颈。
- **核心细节**：
  1. **门板（`hinge_swing`）**：候选库严格限定在物理合法有向区间 `[extent_start, extent_end]`（禁止反向负宽度）；在未遮挡观测区 $V_t$ 并集上算对称残差 + 1D Viterbi 平滑；若超阈值帧 > 10% 或连续 ≥ 2 帧越界，**整段诚实回退 `sam_fallback`**（严禁逐帧混拼）。
  2. **木箱（`translate`）**：对比 `λ_smooth = 0`（无平滑纯逐帧整数匹配）与微弱破平局平滑（`≤ 0.01`）。
  3. **拉杆 Push（`rotate_2d`）**：
     - 先拆解旧版降级指标：`endpoint_iou ≈ 0.859` 掉在 `prop` 还是 `actor`？`unresolved_ratio = 12.63%` 里有多少来自 `SAM_actor ∩ SAM_prop`？
     - 使用 `rotate_2d(..., supersample=4)`（RotSprite 多数投票降采样）+ `base_on_top=False` 生成干净候选库；
     - 观测能量项 = `gates.color_mask` 独占可动色（$C_{\text{moving}} \setminus (C_A \cup C_{\text{base}})$ 安全半径）+ **非对称遮挡似然**（未遮挡处缺失前景重罚；位于 `SAM_actor` 手掌下方记 0 惩罚）；
     - 短遮挡桥接上限：单帧有效像素 $< N_{\min}$ 记 `low_observability`，仅允许连续 `≤ 3` 原生帧平滑桥接，超限（> 3 帧或 > 15%）强制整段回退；
     - 单独测试「仅在 `SAM_actor ∩ SAM_prop` 交集内用独占角色色 $C_A \setminus C_P$ 保守救回手部像素」对 `F_A` 完整度与 `unresolved_ratio` 的影响（绝不触碰 `SAM_actor` 之外像素）。
- **验证样本**：高/低把手木门 6 条原片（`B/19`）、木箱 3 种子（`B/18`）、拉杆 Push（`B/09` / `B/14`）。
- **通过门槛（Go Gate）**：
  - 正常正向开门视频：门板中段手形洞归零，重合成 $\Delta\text{CPE}$ 与新增穿模像素 = `0`；
  - A3b 3 条向左侵入（17.5–26.5 px）的异常门视频：残差门禁准确拦截并触发整段回退（不洗白错误）；
  - 木箱：必须维持 `0/25` 脱手与 `max_gap_x ≤ 0.5 px`，否则木箱关闭参数化平滑、留守 SAM + 模块 A；
  - 拉杆：凭实测拆解决定是否启用参数化 + 交集手部救回，或诚实保留 `FALLBACK_MERGED`。

#### Step 0.3 — 实验 C：模块 C（角色运动门控 Voronoi 窄带去闪）拖影体检
- **目的**：验证在完全不做躯干硬拼接的前提下，既显著降低角色静止部位逐帧闪烁，又对快速挥臂与整体推箱平移做到零拖影。
- **核心细节**：
  1. 帧间角色刚体位移估计：整数搜索 `|dx| ≤ 3, |dy| ≤ 1` 最小化原始 Oklab 块差（覆盖推木箱平移场景）；
  2. 掩码稳定性：`actor_mask[t]` 与平移对齐后的 `actor_mask[t-1]` 在 `3×3` 邻域完全一致；
  3. 局部静止门控：中心像素与 `3×3` 块 Oklab 帧差 `< δ_motion`（运动区立刻清空滞回记忆，退回瞬时最近邻量化）；
  4. Voronoi 窄带 + 绝对距离天花板：仅当次近色为 $c_{t-1}$、$d(I_t, c_2) - d(I_t, c_1) < \delta_{\text{hyst}}$（`0.015–0.025`）且 $d(I_t, c_{t-1}) \le \tau_{\max}$（`≤ 0.12`）时保持旧色。
- **验证样本**：木箱 2101（整人平移 +18 px）、高低门 2101（快速抬臂/弯腰 + 躯干静止）、港灯 2101（原地抬手）。
- **通过门槛（Go Gate）**：目视及像素差确认手臂/腿部零拖影残影，同时静止帽/胡子/躯干逐帧跳色率显著下降；确定最终默认参数 $(\delta_{\text{motion}}, \delta_{\text{hyst}}, \tau_{\max})$。

---

### Phase 1：Python 内部增量改造（仅在 Phase 0 验证通过后启动）

- **阶段目的**：将 Phase 0 验证通过的模块以**最小侵入、100% 向后兼容**的方式合入 `Tools/SpritePipeline/sprite_pipeline/coip/`。

#### Step 1.1 — 补强 [prop_kinematics.py](../../../Tools/SpritePipeline/sprite_pipeline/coip/prop_kinematics.py)
- **改动点**：
  1. `PropParts` 新增可选字段 `base_on_top: bool = True`（默认 `True` 保持既有渲染序不变）；
  2. `rotate_2d` 新增可选参数 `supersample: int = 1`（默认 `1` 保证 `test_stage_and_kinematics.py:196-203` 逐字节兼容；`>1` 时使用超采样旋转 + 多数投票降采样，保证输出色板 $\subseteq$ 原图色板）；
  3. `hinge_swing` 增加对小宽度/跨 0 连续扫掠与附件遇 `base` 安全裁切的可选支持（默认校验严格性不变，新增参数化扫掠辅助接口）。
- **验收**：既有 `tests/coip/test_stage_and_kinematics.py` 全绿 + 新增 RotSprite 与小宽度连续扫掠单测通过。

#### Step 1.2 — 打通 [event_stage.py](../../../Tools/SpritePipeline/sprite_pipeline/coip/event_stage.py)、[events.py](../../../Tools/SpritePipeline/sprite_pipeline/coip/events.py) 与 [event_video.py](../../../Tools/SpritePipeline/sprite_pipeline/coip/event_video.py) 先验透传
- **改动点**：
  1. `EventSpec` 新增向后兼容可选字段：`axis`、`tip_inset`、`surface_reference`、`amount_y`、`base_on_top`；使用 `@model_serializer` 在默认值/`None` 时省略序列化键，确保既有事件与归档样例 `fingerprint()` 哈希零变化；
  2. 修复 `event_stage.py:194` 调用 `split_prop` 时透传 `attachments`（支持 `VisualStructures` 部件像素掩码）；支持 `translate((spec.amount, spec.amount_y))` 垂直位移；
  3. `events.py:119-125` `freeze()` 将 `PropParts` 二值掩码（`prop-body.png` / 附件掩码）及运动参数落盘并写入 `record` 哈希锚定，透传给 `event_delivery.publish()` → `split_video()`。
- **验收**：既有 `tests/coip/test_event_workspace.py` 与 `tests/agent-acceptance/events.mjs` 全绿，旧事件 `event.json` 哈希校验无回归。

#### Step 1.3 — 新增内聚模块 `kinematic_recovery.py` 并接入 [dual_track.py](../../../Tools/SpritePipeline/sprite_pipeline/coip/dual_track.py) / [event_delivery.py](../../../Tools/SpritePipeline/sprite_pipeline/coip/event_delivery.py)
- **改动点**：
  1. 新建 `Tools/SpritePipeline/sprite_pipeline/coip/kinematic_recovery.py`，集中封装：
     - 模块 A（HD 双路投影、动态 `_observe_key`、`C_guard` 同步扣 SAM 内洞、0.25 细丝保护窄带解混、满格中心核 medoid）；
     - 模块 B（离散候选库、$V_t$ 对称残差、拉杆非对称遮挡似然、1D Viterbi、整段诚实回退、交集手部保守救回）；
     - 模块 C（平移补偿 + 运动门控 Voronoi 窄带滞回 + `tau_max` 上限）；
  2. 在 `event_delivery.py` 中：
     - `Pre_Calibration` / `Post_L1` / `after_local_repair` 保持原 3 键不变（零破坏兼容 `event_delivery.py:227` 与 `inspect_delivery`）；
     - 新增独立顶层字段 `score["kinematic_reconstruction"]`，完整写入 5 项防作弊审计指标与 `applied_to_measured_tracks: false`；
     - 交付包内 `uncertainty/*.png` 与交付帧保持同步一致，`prop-terminal.png` 仍严格等于冻结独立终态 `prop-end`。
- **验收**：全量 `Tools/SpritePipeline/tests/coip/` + `tests/test_paper_experiment.py` + `tests/workbench-shell/run.mjs` 全通过。

---

### Phase 2：静态前置门槛打通（模块 D2：宝箱 & 地压板）

- **阶段目的**：补齐此前因静态止损未能进入视频与 Godot 验证的两类原型（混合型宝箱、持续接触型地压板），补强论文原型多样性。

#### Step 2.1 — 木宝箱（解除 `STOP_STATIC_SEAM`）
- **步骤**：
  1. 在 `1024×1024` 闭箱原图上锁定底座蒙版、关闭 `preserveAlpha`（绕开 `image-edits.mjs` 的 `655,360 px` 最小像素限制与透明区截断），附加箱口后内壁/箱沿结构引导生成开箱终态；
  2. 经 `PixelProp` 下采样回 `128×128` 时**禁用独立 bbox 裁切**，强制锁定底座像素与 $C_P$ 调色板（仅箱口金币区放行 `C_new`）；
  3. 复跑静态接缝与目视检查，通过后再提交视频实验与双轨交付测试。

#### Step 2.2 — 石质地压板（解除 `STOP_STATIC_VISUAL`）
- **步骤**：
  1. 用程序生成 2D 正交侧视初态几何草图（扁平基座 + 顶部高出 4 px、左右与后沿无凸起围栏的纯平踩踏块）；
  2. **仅对初态做单次 AI 风格化**，经 `PixelProp` 定稿为 `128×128` 像素初态图 `plate-up.png`；
  3. 直接调用 `prop_kinematics.split_prop` + `translate((0, +3))` + 正面符文换色确定性生成 `plate-down.png`（保证 `stationary` 底座逐字节一致）；
  4. 结合 Phase 1 补齐的 `amount_y` 与 `actor_dy = +3`，进入视频生成与 Godot 4.7 踩踏留存验证。

---

### Phase 3：论文证据汇总与归档闭环

- **目的**：把 Phase 0–2 的配对消融数据按严谨四账口径正式沉淀进研究文档。
- **交付物**：
  1. 更新 [docs/coip-evidence.md](../../coip-evidence.md)：补充「旧基线（Account 3a） vs COIP v2 非模态重建（`kinematic_reconstruction`）」配对消融表（同报 5 项防作弊审计指标、零越权回退统计、宝箱与地压板新原型结果）；
  2. 同步更新 [RESEARCH.md](../../../RESEARCH.md) 方法贡献与当前证据边界；
  3. 回填归档提交哈希，关闭 `COIP-01` 问题条目。

---

## 四、架构影响评估（为什么这不是又一次架构大动干戈）

| 系统层 | 是否需要重构 | 具体说明 |
| --- | --- | --- |
| **三进程服务拓扑**（Web 3000 / Bridge 8790 / Python 7860） | **完全不动（0 改动）** | 进程启动、代理路由、端口与健康检查全部保持原样 |
| **三端接入协议**（Web UI / STDIO MCP / Forge CLI） | **基本不动** | 仅 Phase 2 需垂直位移时向 `EventSpec` 增 1 个可选字段，不改工作流与交互范式 |
| **付费安全与账本状态机**（`events.py` / `ledger.db` / Vidu 单笔授权） | **完全不动（0 改动）** | 砍掉两段接力后仍严格保持 1 笔请求、1 套冻结与断线恢复逻辑 |
| **播放包交付契约与 Godot 4.7 引擎端**（`coip-dual-track-v1`） | **完全不动（0 改动）** | ZIP 结构、`stage.json`、`inspect_delivery` 与 Godot 播放脚本零破坏兼容 |
| **VBYC 单主体工作区 / 交互物编辑器 / 资产库** | **完全不动（0 改动）** | 完全隔离，零触碰 |
| **Python `coip/` 内部后处理与运动学透传** | **精准局部增量** | 集中改动 `prop_kinematics.py`、`event_stage.py`、`events.py`、`event_delivery.py`、`dual_track.py` + 新增 1 个内聚模块 `kinematic_recovery.py` |
