# paper-v2 架构改造与实施计划（方案 A：GPT-6-Astra 审查收敛与一等公民重构版）

> 状态：**2026-11-30 经 GPT-6-Astra (xhigh) 两轮深度审查收敛 + 重构策略定型版（`paper-v2` 分支）**。本文档记录采用**方案 A（合体透明交互序列帧 $F_{1..T}$ + 单张干净交互物终态静图 $P(S_1)$）**、**剔除游戏引擎层**且**不做开源视频模型微调**后的完整技术研判、源码暗雷清单、大刀阔斧的一等公民重构方案，以及“补间上限优先”的一周 Spike 实战计划。配套论文主蓝图见 [论文大纲-事件驱动交互动画生成.md](论文大纲-事件驱动交互动画生成.md)。

---

## 1. 核心范围与工程立场裁决（已拍板）

1. **聚焦纯动画生成本身，剔除引擎层，且不走开源视频模型微调路线**：Godot 节点运行、吸附走位、碰撞体状态机、`InteractionEventContract` 引擎交付等全部移出 `paper-v2` 论文与本次重构范围；全部立足商业/开放 API 编排与确定性像素算法。
2. **一期范围收敛为「持久状态切换交互」（解决 Type III 合同矛盾）**：
   - 经 GPT-6-Astra 审查指出：原大纲将 Type III（拾取火把）纳入三元组输出 $(F_{1..T}, P(S_1), \mathcal{S})$ 但在盲评回放 `I_A + P_1`（原空手角色 + 空地），会导致播完瞬间火把凭空消失；同时自复位按钮满足 `P_1 == P_0`、火盆火焰非静止终态。
   - **最终裁决**：一期显式限定为**不发生持有权转移、角色回归原站位与原待机姿态（$A_1 = I_A$）、交互物留下持久静态终态 $P(S_1)$** 的交互——覆盖 **Type I 几何状态切换（推门、掀箱、拉杆、推石碑）** 与 **持久态 Type II 外观状态切换（开关、亮灯，支持批准新增色白名单 $\mathcal{C}_{\text{new}}$）**。
   - **Type III 拾取（需升级四元组 $(F_{1..T}, A_1, P_1, \mathcal{S})$ 输出持物角色静图 $A_1$）**与**瞬时自复位 / 持续火焰循环**统一划归二期扩展与论文 Limitations，不污染一期合同。
3. **重构魄力立场：新分支可大刀阔斧做“事件交互一等公民”重构，不背历史兼容包袱**：
   - 原单主体长动作论文 *VBYC* 已完整封版冻结在 `paper-vbyc` 分支，**`paper-v2` 本就是专为全新研究方向开辟的分支，不必为了迁就旧单主体黄金哈希或旧 64/128 方图限制而处处打补丁、维护两张皮**。
   - **正确的克制只留在“时间顺序”上**：**先用 7 天隔离 Spike 把补间上限验明正身（Go/No-Go），一旦确认主力补间后端，就放开手脚直接对 `Tools/PixelProp`、`processing/`、`providers/` 与核心工作流做彻底、干净的一等公民重构**（论文对照所需的 `Isolated-Dual` 单主体基线可直接复用精简后的单主体模式或从冻结的 `paper-vbyc` 分支产出，无需让旧约束捆绑新架构）。

---

## 2. GPT-6-Astra (xhigh) 两轮深度审查挖出的真实源码与算法暗雷

在进入任何工程重构前，两轮只读源码审查 + 内存反例复现 + PixelLab OpenAPI 在线核验，暴露出以下 **9 项必须正面根治的关键事实**：

### 2.1 算法与视觉层的 5 个 P0/P1 暗雷

1. **`static_lock_mask` 硬覆写会直接削断遮挡手臂（P0）**：
   - 门框在物理世界静止，不代表对应屏幕像素始终属于门框——手臂从门框前扫过时，硬覆写首帧像素会把门框盖在手臂上、直接截断肢体；且 `F_start` 局部可能已被角色遮挡，洁净静止像素必须来自独立原图 `I_P` 而非 `F_start`。
   - **定案**：严格分离“检测范围”与“允许自动修复范围”，仅在安全可见静止掩码 $L_t$ 内从独立原图回填完整 RGBA：
     $$L_t = S_{\phi(t)} \cap V_t \setminus \operatorname{dilate}(O_t \cup U_t, r)$$
     第一版先用**2–3 张关键帧轻量标注 + 保守全过程扫掠运动包络 $\Omega_{\text{sweep}}$**，仅允许锁定包络外的持续可见静止区；中间帧一旦出现越界轮廓或疑似遮挡，立刻停止该区域回填并转复核/拒收，**目标 L1 误伤率为 0**。
2. **$\mathcal{C}_A \cup \mathcal{C}_P$ 联合色板 ≠ “双主体防串色”，且与 $P(S_1)$ 合法新增色冲突（P0）**：
   - 合并色板无法拦截“门板被染成骑士披风红”，还会把打开宝箱露出的金色内部、点亮的黄色灯光误杀成越界色。
   - **定案**：两级防串色——2–3 张关键帧明确归属区分别锁 `actor_palette` / `prop_palette`；补间接触不确定区检查联合色板与外观；终态新增色须经显式白名单 $\mathcal{C}_{\text{new}}$ 批准并限定到对应区域与阶段。
3. **“平移 + 缩放”是相似变换而非刚体变换，且全局变换修不了局部重绘（P0）**：
   - 门框对准不代表角色没被单独放大 10%；无门框锚点时单条地面线无法稳定反算缩放。
   - **定案**：分级配准（先撤销已知画布留白/缩放 $\to$ 分散静态锚区鲁棒拟合平移/相似变换 $\to$ 残差超限或局部形变直接拒收重修关键帧）；**无可靠静止锚点时默认关闭相似变换估计**，走固定画布对齐 + 残差拒收。
4. **“终态先行”需配合确定性末帧构造，不能盲信参考图硬锁（P0）**：
   - 把 `P_1` 作为参考让图像模型重画 `K_end`，门的角度与边缘仍可能微漂；可分离终态应直接**确定性合成 `K_end = Compose(I_A, P_1; S)`**，同时重点检查倒数第二帧到该终帧的接缝过渡。
5. **评测诚信红线（P0）**：
   - L1 回填前（Pre-L1）与回填后（Post-L1）的指标必须分开统计，同时报告锁定覆盖率与不确定区比例；论文消融必须把**“序列固定画布像素化”**与**“确定性守卫/L1 回填”**彻底拆开独立评估。

### 2.2 现有源码与 PixelLab API 的 4 个实测硬坑

| 位置 | 实测确认的硬坑 | 根治方案 |
| --- | --- | --- |
| PixelLab 官方 API (`https://api.pixellab.ai/v2/openapi.json`) | ① `animate-with-text-v3` 的 `last_frame` 只是**终点引导**，不承诺末帧像素硬复制；<br>② 官方另有专用 **`interpolation-v2`**（输入 `start_image`、`end_image`、`action`，无 `frame_count`，长边 $\le 64$ 出 14 中间帧、$>64$ 固定出 2 中间帧，不含端点） | 在 Spike D2–D3 中以完美原生关键帧正面同口径对比 `interpolation-v2` vs `v3-4帧` vs `v3-6帧`，再锁定主力补间后端；不提前臆断哪个最优 |
| [attack_timeline.py](../Tools/SpritePipeline/sprite_pipeline/attack_timeline.py#L61) / `drawing_frames.py` | `is_context_frame()` 按全前景平均误差 `0.006` 识别多余输入首帧；内存复现：1 万前景像素里改变 10 个局部像素（如合体画布中门不动、仅手指/按钮微动）仍被判为“输入帧”直接删掉 | 合体路径弃用全图平均误差判定，改为**规范化可见 RGBA 精确相等**识别额外首帧；显式区分请求帧、原始返回帧、有效运动帧与端点帧并全部留档 |
| [Tools/PixelProp/pixel_prop/pipeline.py](../Tools/PixelProp/pixel_prop/pipeline.py) / `recipe.py` / `report.py` | ① `size` 写死 `64/128` 方图；`report.py` 强制拉成正方形预览；<br>② `convert()` 在 Alpha 阈值前算 bbox，1 个远处 `alpha=1` 噪点把主体压成 1/9；<br>③ `dominant` 把 1/256 孤立噪点放大成整格；`removeIsolated=True` 抹掉 1 px 眼睛/指尖；`outline` 在量化后注入越界色 | 升版重构 `Tools/PixelProp`：原生支持任意 `W×H` 矩形固定画布、**单次覆盖率重采样**（合并配准与下采样）、默认关闭 `removeIsolated/dither/outline`、真实宽高比预览、精确覆写放最后一步 |
| [adjustment_regions.py](../Tools/SpritePipeline/sprite_pipeline/collaboration/adjustment_regions.py#L17) / [frame_checks.py](../Tools/SpritePipeline/sprite_pipeline/processing/frame_checks.py#L20) | ① `rgba()` 写死 `64/128` 方图且 `PixelSpan` 上限 `16,384` px，`192×128` 直接报错；<br>② `frame_checks.py` 显式色表截断 64 色（第 65 色误报越界），`ground_y` 取整图底边（静止门框会掩盖角色脚底浮空），连帧相同报 hard failure | 直接解除 `64/128` 与 `16,384` 硬编码，全面参数化为任意 `W×H`；显式白名单色表完整保留不截断；事件 QA 按静止锚区、角色脚部、主体色板与阶段时序分项检测 |

---

## 3. 目标架构与大刀阔斧重构蓝图（Spike 过关后全面实施）

基于**“新分支直接面向事件交互动画做一等公民重构”**的裁决，Spike 通过后不再保留臃肿的双轨兼容包袱，而是直接将 `paper-v2` 的动画核心重构为清爽统一的四层架构：

```mermaid
flowchart TB
    subgraph Interaction["核心领域层 · sprite_pipeline/interaction/（一等公民）"]
        Contract["contracts.py<br/>持久状态切换事件合同（显式 A_1=I_A、Ω_sweep、C_new）"]
        Stage["stage.py & registration.py<br/>全运动包络舞台 · 确定性首末帧 Compose · 分级相似变换配准（含拒收）"]
        Choreo["choreographer.py<br/>四阶段事件编排（Φ1 不注入终态防抢演）"]
        KFSynth["keyframe_synthesizer.py<br/>终态先行 P(S1) + 2~3 张多图关键原画 + 轻量区域标注"]
        Pipeline["event_pipeline.py<br/>分段补间编排 + 精确 RGBA 端点协议 + 失效级联"]
        Guards["event_guards.py<br/>检测与修复解耦 · 安全覆写掩码 L_t · 两级色板守卫"]
        Exp["experiment.py<br/>独立拆分消融 · Pre/Post-L1 双口径报告 · 起止衔接匿名盲评包"]
    end

    subgraph SharedCore["彻底重构的共享像素与执行底座（解除历史硬编码）"]
        PixelProp["Tools/PixelProp/（升版重构）<br/>原生矩形固定画布 · 单次覆盖率重采样 · 区域色板与 C_new · 关有毒默认项"]
        Regions["processing/pixel_regions.py & frame_metrics.py<br/>解除 64/128 与 16384 限制 · 不截断显式色表 · 拆分角色脚底与静态区指标"]
        Runner["generation/segment_runner.py<br/>统一提交意图 · 未知结果防重发护栏 · 轮询归档与断点恢复"]
    end

    subgraph Providers["统一多模型 Provider 层（Python 侧独立自治）"]
        KFProv["providers/keyframe_base.py & openai_image.py (+ gemini_image.py)<br/>完整移植多图参考、原图存证、尺寸校验与本地 mask 保护"]
        PLProv["providers/pixellab.py（扩展）<br/>并行支持 animate-with-text-v3 与 interpolation-v2 独立请求合同"]
    end

    Choreo --> Stage --> KFSynth --> Pipeline --> Guards
    KFSynth --> KFProv
    KFSynth --> PixelProp
    Pipeline --> Runner --> PLProv
    Guards --> Regions
    Exp --> Pipeline
```

### 各模块具体大改清单（告别两张皮，一次重构到位）

| 模块 | 大幅重构内容 | 说明与收益 |
| --- | --- | --- |
| **块 A：`Tools/PixelProp/`** | 直接升级主算法版本（`ALGORITHM_VERSION = 3`）：<br>1. `recipe.py` 原生支持任意 `width × height <= 256×256`、`crop_to_alpha` 开关、主体区域色板映射与批准新增色 $\mathcal{C}_{\text{new}}$；<br>2. 新增 `register.py`（分级平移/相似变换配准 + 残差拒收门控，无锚点自动降级）；<br>3. `pipeline.py` 实现**单次覆盖率重采样**（合并仿射与缩放）、先有效 Alpha 阈值再处理、序列模式默认关闭 `removeIsolated / dither / outline`、安全覆写放最后；<br>4. `report.py` 改为真实宽高比对比图 | 彻底告别旧单图正方形约束与 `dominant`/噪点/描边暗坑；若旧单图转换仍需保留，仅保留一层极薄默认参数包装 |
| **块 B：`providers/`** | 1. 在 `providers/pixellab.py` 新增 **`interpolation-v2` 独立请求合同与输出解析**（不硬塞进 `v3` 偶数帧 `ProviderRequest`），复用 HTTP/账号槽/回执；<br>2. **正式阶段在 Python 侧原生落地 `StaticKeyframeProvider`（`openai_image.py` + 预留 `gemini_image.py`）**，完整移植 Node 侧 [image-assets.mjs](../lib/workbench/adapters/image-assets.mjs) 的原图存证、尺寸校验与本地 mask 外像素保护（*仅在 7 天 Spike 阶段允许快速桥接 Node 省时间，正式重构收归 Python 独立自治*） | 彻底让 Python 动画与实验管线独立运行，不再依赖 Node 侧桥接，也便于横向插拔多图模型 |
| **公共底座：`processing/` & `generation/`** | 1. **直接重构 `adjustment_regions.py` 与 `frame_checks.py`**，抽出/重构为 `processing/pixel_regions.py`（解除 `64/128` 与 `16,384` 上限，按 `W×H` 校验）与 `processing/frame_metrics.py`（完整保留显式白名单不截断 64 色，支持按掩码分项测角色脚底/静止区/接触区）；<br>2. 抽出 `generation/segment_runner.py` 统一承担提交意图、未知结果防重发、轮询归档与断点恢复；<br>3. 合体时间轴用**规范化可见 RGBA 精确相等**替代 `input_pose_v1` 全图误差判定 | 消灭重复状态机与旧代码里的正方形/单主体暗坑，大幅降低维护成本 |
| **块 C：`sprite_pipeline/interaction/`** | 作为 `paper-v2` 一等公民领域包全新落地：<br>- `contracts.py`（持久状态切换合同，显式 $A_1=I_A$、$\Omega_{\text{sweep}}$、$\mathcal{C}_{\text{new}}$）；<br>- `stage.py`（全运动包络舞台、确定性首帧 $F_{\text{start}}$ 与可分离终帧 `Compose(I_A, P_1; S)`）；<br>- `choreographer.py`（四阶段事件编排，分阶段供图防 $\Phi_1$ 抢演）；<br>- `keyframe_synthesizer.py`（终态先行 + 多图关键帧 + 轻量区域标注 + 前置门控 + 关键帧修改触发相邻段失效）；<br>- `event_pipeline.py`（基于 `segment_runner` 的分段补间调度与接缝验证）；<br>- `event_guards.py`（安全可见覆写掩码 $L_t$、两级防串色、倒数第二帧接缝校验、Pre/Post-L1 双口径记账）；<br>- `experiment.py`（独立拆分消融、五组基线对照与起止衔接匿名盲评包） | 清晰聚焦事件级交互生成主线；如后续需要工作台界面，直接以事件交互页作为新分支主工作区 |

> **工程估算说明**：原初稿中估算的复用度百分比（约 50%–65%）仅作前期参考；在采用“大刀阔斧一等公民重构”后，将以**代码简洁度、无历史包袱与实验可复现性**为第一目标，实际模块边界与工期在 7 天 Spike 锁定补间后端后正式冻结。

---

## 4. 一周 Spike 实战计划（D1–D7：先验补间上限，再动手大改）

**核心原则：先用 7 天隔离脚本把最致命的底层风险（补间上限）控制变量测透，绝不在未知后端能力前盲目大改正式代码。**

| 天数 | 执行任务 | 核心验证目标 |
| --- | --- | --- |
| **D1** | 冻结 **推门（Type I）、掀箱（Type I）、亮灯（持久态 Type II）** 3 例；人工确认绝对干净的原生像素关键帧、`P_1`、2–3 张关键帧轻量区域标注与接触时刻；每例选 2 个典型区间（接触前小动作 + 接触后状态变化） | 剥离高分关键帧误差，建立零误差基准考卷 |
| **D2–D3** | 在统一 **`128×128`** 舞台跑 **`3 事件 × 2 区间 × 3 seeds × 3 配置 = 54 次`**：`interpolation-v2`、`v3-4帧`、`v3-6帧`；**全程关闭本地回填与重新量化**，另对 `192×128` / `256×128` 矩形大画布单独跑契约探针 | 裸考补间后端真实上限（即便关键帧完美，能否稳住接触、遮挡与刚体结构？） |
| **D4** | 补间达标后，测试已知平移/缩放扰动、无锚点退路，以及真实高分关键帧（Spike 期间直接桥接 Node GPT Image）的固定画布单次像素化；加入**手臂扫过静止门框、>64 色、`192×128` 掩码、10 像素微动首帧**等回归反例 | 单独量化高分像素化误差，验证安全覆写 $L_t$ 零误伤 |
| **D5** | 3 例端到端串通，检查 `初态静图(I_A+P_0) → 合体动画 → 终态静图(I_A+P_1)`；每个失败片段最多补救一次，首次通过与修复后通过分开记录 | 验证端到端闭环与倒数第二帧接缝流畅度 |
| **D6** | 同批原始结果跑**独立拆分消融**（“联合色板 vs 区域色板”、“安全回填开 vs 关”、“旧 PixelProp vs 单次序列 PixelProp”）；检查端点规范化与 Pre/Post-L1 双口径报告 | 验证每个模块的真实独立贡献 |
| **D7** | 匿名播放评审，正式冻结补间后端与大重构方案 | 执行下方 Go/No-Go 硬门槛裁决 |

### 两条 PixelLab 补间接口的精确比较口径

| 比较项 | `interpolation-v2` | `animate-with-text-v3` |
| --- | --- | --- |
| **输入** | `start_image`、`end_image`、`action` | `first_frame`、`last_frame`、`action` |
| **返回帧数** | 无 `frame_count`；长边 $\le 64$ 返回 **14 张中间帧**，$>64$ 返回 **2 张中间帧**（不含端点） | 请求 4 / 6 帧；实际返回数与额外首帧另行记录 |
| **端点语义** | 本地拼入输入关键帧（不把本地拼入的端点算作模型端点保真成绩） | `last_frame` 仅为软引导，必须实测原始到达误差 |

- **对齐规则**：固定同一对关键帧、同一段动作文本（$\le 500$ 字符）、同一透明设置与尝试次数；`v2` 色板选项与 `v3` 提示增强首轮均关闭；**统一片段播放时长、保留原生帧数、严禁抽掉失败帧凑“等帧数”**；同 seed 仅作复现编号。
- **一期 Go/No-Go 硬门槛**：选定配置的 18 段中 **$\ge 15$ 段首次可用**、推门/掀箱/亮灯三类均有成功案例、**安全回填误伤为 0**。若连完美原生关键帧都补不好，立刻止损更换补间后端（如商用首尾帧插值 I2V + 序列像素化）或缩小动作跨度，再启动正式重构。

---

## 5. Spike 过关后的正式大重构路线（Phase 2–Phase 4）

- **Phase 2（底座彻底升版，3–4 天）**：升版重构 `Tools/PixelProp/`（`v3` 矩形固定画布 + `register.py` + 单次重采样）、重构 `processing/pixel_regions.py` & `frame_metrics.py`、落地 Python 原生 `StaticKeyframeProvider`（完整移植 mask 保护与用量回执）与 `interpolation-v2` 契约、抽出 `generation/segment_runner.py`。
- **Phase 3（事件交互一等公民核心落地，4–6 天）**：完整落地 `sprite_pipeline/interaction/` 全链路（`contracts`、`stage`、`choreographer`、`keyframe_synthesizer`、`event_pipeline`、`event_guards`）及离线全套反例回归测试。
- **Phase 4（基准实验与工作区升级，4–6 天）**：构建 24–30 组持久状态切换基准集、跑完多组基线与独立拆分消融、输出 Pre/Post-L1 双口径主表与起止衔接匿名盲评包，并按需将工作台前端升级为事件交互主工作区。
