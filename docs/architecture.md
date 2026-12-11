# 系统架构

Forge 在同一个工作台提供两类动画制作。单个角色或物件使用开放动作工作区。角色和物件需要在生成时配合则使用交互事件工作区。两者共用素材和服务，分别维护作品、授权与恢复记录。

[启动与配置](operations-manual.md#安装与启动) · [连接器契约](connector-contract.md) · [交互事件工作区](workbench-interface.md#交互事件) · [研究边界](../RESEARCH.md)

## 1. 服务拓扑与调用边界

```mermaid
flowchart TB
    Web["Forge 网页 · 3000"] -->|"同源 API"| Proxy["Web 服务端代理"]
    Proxy -->|"事件、资产和任务"| Bridge["Runtime Bridge · 8790"]
    Proxy -->|"开放动作白名单"| Pipeline["SpritePipeline · 7860"]
    Host["WorkBuddy / Codex / Antigravity"] --> MCP["STDIO MCP"]
    MCP --> Core["共享操作与适配器"]
    CLI["Forge CLI"] --> Core
    MCP -->|"共享编辑"| Bridge
    CLI -->|"共享编辑"| Bridge
    Bridge --> Core
    Bridge --> Shared[("共享文档与图片会话")]
    Core -->|"事件、原图和动画"| Pipeline
    Core --> Image["静态图片服务"]
    Core --> Tasks[("通用任务、资产目录与交付索引")]
    Pipeline --> Event["COIP 事件服务"]
    Pipeline --> Single["单主体工作区"]
    Event -->|"逐笔授权"| Vidu["TokenHub Vidu"]
    Event -->|"本机拆层"| SAM["VisualStructure / SAM 2.1"]
    Event --> Records[("事件版本、账本和播放包")]
    Single --> Models["规划、绘图与视觉服务"]
    Single --> Works[("动作作品、候选与检查点")]
    Web --> Drafts[("浏览器编辑器草稿")]
```

[启动器](../scripts/dev.mjs)按 Bridge → SpritePipeline → Web 的顺序启动或复用服务。默认地址分别为 `127.0.0.1:8790`、`127.0.0.1:7860` 和 `localhost:3000`。外部端点、API-only 模式与各进程的配置来源见[操作手册](operations-manual.md#自定义路径与端口)。

- **交互事件**　[Web 代理](../app/api/workbench/interaction-event/route.ts) → [Bridge](../scripts/workbench-http.mjs) → `agentRequest` → [事件适配器](../lib/workbench/adapters/interaction-event.mjs) → `POST /v1/interaction-events`。MCP 和 Forge CLI 可直接从 `agentRequest` 进入同一适配器。三个客户端指向同一份服务和数据时，能按原事件 ID 接手。
- **单主体与通用任务**　Web 经[开放动作白名单代理](../app/api/workbench/open-motion/route.ts)访问 Python。通用任务入口通过 `task-runtime` 保存任务并调用适配器。工作台任务号与 Python 作业号分开使用。
- **共享编辑**　共享文档与图片会话经长驻 Bridge 操作。每个数据目录只用一个写入 Bridge。连接失败时停止共享写入，浏览器草稿保留在原来源。
- **连接与授权**　使用 Bridge 的请求核对服务名、协议与工作区指纹。Web 提交事件还要核对付费数据目录身份。Python 独立核验事件版本、冻结输入和逐笔授权。见[事件命令与恢复](connector-contract.md#交互事件命令与恢复)。
- **宿主与部署**　Browser WebMCP 依赖打开的页面和宿主的 `document.modelContext`。仓库 STDIO MCP 可独立运行。远程服务不能直接访问用户电脑上的回环服务与浏览器草稿。独立部署需另行提供认证、TLS 与访问控制。

## 2. 模块分层与注册能力

| 层 | 主要目录 | 职责 |
| --- | --- | --- |
| Agent 指导 | `.agents/skills/`、`workbench/guides/`、MCP discovery | 能力选择、主题路由、制作与工程交接规范 |
| 能力清单 | [workbench/manifest.json](../workbench/manifest.json) | 能力 ID、schema、连接器、页面路由、工作流与目录声明 |
| 接入层 | `scripts/workbench*.mjs`、`app/api/workbench/` | STDIO MCP、CLI、HTTP Bridge 与 Web 同源代理 |
| 共用业务层 | `lib/workbench/agent-api.mjs`、`task-runtime.mjs`、`adapters/` | Agent 操作分派、任务校验持久化与异步恢复 |
| Web 外壳与界面 | `components/workbench/`、`components/ui/`、`app/`、`features/` | 统一顶栏与首页、交互状态、主题同步、图形编辑与预览（页面细节见[界面说明](workbench-interface.md)） |
| 交互事件层 | `components/interaction-event/`、`Tools/SpritePipeline/sprite_pipeline/coip/` | 预览、冻结、授权、恢复、分层和交付 |
| 单主体生产层 | `Tools/SpritePipeline/sprite_pipeline/`（开放动作在 `collaboration/`） | 对象预设、规划编译、生成、QA、复核、检查点、修正与导出 |
| 像素化工具 | `Tools/PixelProp/`（独立包 `forge-pixel-prop`） | 确定性 64/128 px 像素化转换、配方哈希与对比图 |
| 共享编辑与交付 | `lib/workbench/editor-documents.mjs`、`image-edits.mjs`、`asset-*.mjs`、`game-export.mjs` | 文档事务、图片会话、资产目录、回收站与 Godot 交付 |

`workbench/manifest.json` 注册 5 项 `local-adapter` 能力（由 [adapters/index.mjs](../lib/workbench/adapters/index.mjs) 绑定）；交互物动画面板 `interactable-motion` 登记在 `editorModules` 中，共用 `sprite-generator` 作品数据。共享文档、图片会话、资产与交付则通过各自的类型化 `*-contract.mjs` 与 `agentRequest` 暴露（完整工具表见[工具与任务语义](agent-client-tools.md)）。

- `interaction-event` 经共享的事件适配器连接 SpritePipeline。参考图按内容哈希存放在数据目录 `coip/sources`，事件按 `coip/events/<id>/<revision>` 隔离。每版保留舞台锚图、原生 Vidu 会话、独立账本、三账及交付文件。模型凭据仅在服务端读取。

- `reference-art`：PixelLab 角色/物品原图生成、本地 PNG 导入、PixelProp 转换与对象移送。
- `sprite-generator`：角色与交互物开放动作规划、生成、检查、修改与导出。
- `image-assets`：GPT Image 透明物品生成、蒙版 AI 编辑与本地图像处理。
- `interactable-editor`：交互物项目校验与 Godot 资源包本地导出（字段由 `features/interactable-editor/contract.mjs` 经 `npm run schema:interactable` 同步至 manifest）。

## 3. 数据与持久化模型

下表采用仓库启动器的默认布局。交互物编辑器有浏览器草稿。交互事件以服务端冻结版本为保存边界，未冻结的界面输入不会自动保存。

| 数据对象 | 含义 | 默认位置 |
| --- | --- | --- |
| runtime Task（`taskId`） | 一次工作台能力调用、回执与声明产物 | `work/tasks/<task-id>.json`，产物在 `outputs/<task-id>/` |
| 交互事件原图（SHA-256） | 透明原图按内容寻址，部件绑定指向来源和结构版本 | `work/sprite-pipeline/coip/sources/` |
| 交互事件（`id` + `revision`） | `event.json` 保存当前状态，各版本子目录隔离锚图、视频会话、`ledger.db`、原片和交付 | `work/sprite-pipeline/coip/events/<id>/` |
| 动画 Work（`workId` + revision） | 原始需求、参考快照、冻结规划与作品版本 | `work/sprite-pipeline/open-motion/` |
| 原生 Job（`jobId`） | 候选、真实帧、技术 QA、复核与检查点 | `work/sprite-pipeline/jobs/` |
| 交互物 Document（`documentId` + revision） | 已提交共享工程与不可变历史快照 | `work/editor-documents/` |
| 图片 Session（`editId` + revision） | 源图、区域、属性计划、候选、复核与采用 | `work/image-edits/` |
| 浏览器 Draft | 未提交本地编辑与笔划恢复副本 | IndexedDB `workbench-production-v1` |
| 导入、回收站与交付 | 素材包收件、可见性索引、安装计划与证据 | `work/imported-assets/`、`work/asset-package-imports/`、`work/asset-trash/`、`work/game-exports/` |

> 仓库的 `npm run dev`、`npm run sprite-pipeline` 与 `npm run sprite-pipeline:api` 默认使用 `work/sprite-pipeline/` 和 `outputs/sprite-pipeline/`。直接启动独立 Python 工具时默认使用系统用户目录。`SPRITE_PIPELINE_HOME` 为旧便携布局，优先级高于 `SPRITE_PIPELINE_DATA_DIR`。迁移时见[备份与迁移](operations-manual.md#备份与迁移)。

任务生命周期状态（`prepared` / `running` / `awaiting_configuration` / `attention_required` / `completed` / `failed`）、摘要缓存 `.summaries-v1/` 及历史分页契约详见[连接器契约](connector-contract.md#2-公共任务模型)。

## 4. 核心生产与交付数据流

### 交互事件

```mermaid
flowchart TD
    Input["角色图、物件图、交互意图"] --> Bind["绑定原图与部件框"]
    Bind --> Preview["本机首末帧预览"]
    Preview -->|"越界或重叠"| Bind
    Preview -->|"几何通过且意图非空"| Freeze["冻结事件版本和请求"]
    Freeze -->|"修改输入，原确认失效"| Bind
    Freeze -->|"确认本次请求"| Ledger["逐笔账本"]
    Ledger -->|"已受理"| Poll["查询原作业"]
    Ledger -->|"状态不明"| Receipt["核对原请求回执"]
    Receipt -->|"取得原作业证据"| Poll
    Receipt -->|"证据不足"| Unknown["保留 unknown，停止提交"]
    Poll -->|"视频已取回"| Decode["原生帧与时间戳"]
    Decode --> Check{"本机拆层与交付检查"}
    Check -->|"通过"| Dual["角色轨、物件轨与合体对照"]
    Check -->|"缺少 SAM 或未通过分层检查"| Merged["合体降级与原因"]
    Dual --> Package["共享时钟、独立终态和测量记录"]
    Merged --> Package
    Package --> Library["事件回放与资产库 ZIP"]
```

1. [舞台计算](../Tools/SpritePipeline/sprite_pipeline/coip/event_stage.py)把两张原图放到同一网格，根据平移、平面旋转、铰接展开或原位切换计算终态。复用结构时校验原图哈希、解析版本、修订和掩码。界面按最新输入接收预览。首帧最近距离不能证明中段已经发生接触。
2. [事件状态](../Tools/SpritePipeline/sprite_pipeline/coip/events.py)与[视频请求](../Tools/SpritePipeline/sprite_pipeline/coip/event_video.py)共同处理冻结、一次性授权与回执恢复。在线默认提交一次合体首尾帧视频。离线模拟使用 FFmpeg，已登记的归档样例允许只读复用签收的原片和分轨。
3. [交付服务](../Tools/SpritePipeline/sprite_pipeline/coip/event_delivery.py)核验轨道、时间、位移与终态。逐帧归属、整体校准和局修副本分别记为 `Pre_Calibration`、`Post_L1` 和 `after_local_repair`。当本机 SAM 2.1 可用时，交付阶段另在独立副本上运行[运动学重建](../Tools/SpritePipeline/sprite_pipeline/coip/kinematic_recovery.py)（信号净化、参数化非模态物件重建与运动门控角色去闪），将审计指标与 `delivered_source` 记入顶层 `kinematic_reconstruction`（若重建门禁相对既有局修退步，则自动回退 `after_local_repair_fallback`）。局修与运动学重建均不覆盖测量层（`applied_to_measured_tracks=false`），无法判读的值保持未知。工作台判定与[研究门禁](coip-evidence.md#研究门禁与安全写入)的检查范围不同。
4. 有有效合体结果但分层不可靠时，按 `FALLBACK_MERGED` 交付。打包本身失败时保留 `attention_required`，等待恢复本地处理。两种成功交付都按[素材包契约](asset-packages.md#交互事件包)保留独立终态，游戏接入遵循[双轨与降级协议](godot-delivery.md#交互事件播放包)。

### 单主体动作和交互物工程

```mermaid
flowchart TD
    Input["角色或交互物参考图"] --> Plan["需求合同与规划方案<br/>冻结模型、预算和目标图"]
    Plan --> Generate["分段生成"]
    Generate --> Review{"技术 QA、视觉复核<br/>用户或获授权 Agent 裁决"}
    Review -->|"接受过渡 / 片段"| Checkpoint["真实像素检查点<br/>锁定快照、状态图与哈希"]
    Checkpoint -->|"下一段的真实输入"| Generate
    Review -->|"局部修正"| Edit["确定性编辑 / 受限生成 / 重画"]
    Edit --> Alternative["保存完整播放备选<br/>保留原版"]
    Alternative --> Review
    Checkpoint -->|"已确认状态图与过渡"| Document["资产目录 → 共享交互物工程<br/>行为、碰撞、文本与音效"]
    Checkpoint -->|"全段确认后"| Export["PNG / SpriteFrames / Godot 包"]
    Document --> Export
    Export --> Delivery["交付记录与安装计划"]
    Delivery --> Godot["目标 Godot 工程<br/>由工程 Skill 接入"]
```

各子系统职责与专题文档：

- **原图与对象预设**（[角色原图](reference-art.md) · [物品原图](prop-art.md)）：`reference-art` 与 `object_identity.py` 统一管理 `character` 与 `interactable` 对象；物品原图支持 PixelLab 生成、128×128 导入与 `PixelProp` 转换三种来源并在 `provenance.json` 记录来源摘要。
- **开放动作、检查点与选帧修正**（[序列帧生成](sprite-generator.md) · [选帧调整](motion-adjustments.md) · [视觉复核](sprite-review-evaluation.md)）：`contracts.py`、`workspace.py`、`job_execution.py`、`candidate_artifacts.py` 与 `checkpoints.py` 管理冻结规划、异步执行恢复、多视角复核、交互物状态链与外部目标图；`local_frame_edits.py` 与 `adjustments.py` 负责确定性及生成式备选。
- **共用模型配置**：Python `model_config.py`（`open_motion_models.json`）统一维护各角色模型，Node 经 `motion-vision-profile.mjs` 与 OS 受保护凭据共享读取，用于图片部件定位与独立候选复核。
- **静态图生成与局部调整**（[图片局部调整](image-editing.md)）：`image-edits.mjs` 统一管理交互物静态槽、独立图片任务与 `motion-frame` 三类目标，复用无 DOM 像素核心提供本地工具，并以冻结快照支持原尺寸 `ai-edit` 与 `recompose-ai`。
- **交互物共享文档与独立面板**（[交互物编辑器](interactable-editor.md) · [交互物动画面板](workbench-interface.md#交互物动画) · [内部素材导入](internal-imports.md)）：Bridge 管理带 `expectedRevision` 与 `commandId` 的原子事务，支持事件模拟、`import-motion-asset` 槽位写回与 `/tools/interactable-motion` 专用工具及派生素材。
- **资产目录、素材包与 Godot 交付**（[资产目录](asset-catalog.md) · [素材包导入](asset-packages.md) · [Godot 交付](godot-delivery.md) · [游戏工程](game-engineering.md)）：聚合任务产物、原生候选、状态图/派生素材与导入包，提供独立回收站与带备份锁的 Godot 交付管线。
- **预览跟随**（[预览与页面跟随](agent-preview-follow.md)）：`workbench_present` 经 Bridge 心跳通道在原标签切换视图。
- **可选视觉结构与离线实验**（[角色视觉结构](sprite-generator.md#角色视觉结构)）：`Tools/VisualStructure/worker.py` 在独立环境提供 SAM 2.1 分割追踪；`collaboration/experiment.py` 提供冻结协议、对照组回放、客观漂移导出与盲评打包。

## 5. 安全边界与扩展原则

- **凭据隔离**：密钥仅存于环境变量或 OS 受保护存储，不回显到页面，不写入任务、产物或日志。
- **受控代理与路径校验**：Bridge 与默认 Python 监听回环地址；Web 代理严格按路径与方法白名单转发；所有读取、上传、产物与安装路径均校验位于受控目录内并核对哈希。
- **幂等与版本保护**　通用任务和共享编辑按各自契约使用稳定的 `commandId`、修订或哈希。事件专用命令绑定 `id`、`revision`、冻结输入和授权值。未知付费提交只恢复原作业。
- **单一实现**：扩展能力时分别维护适配器、manifest 与对应契约，不把业务规则复制散落在 Web、MCP、CLI 与 Python 之间。
