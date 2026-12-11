# 对话与工作流决策指南

先结合对话上下文、附件、已选作品和当前工程，判断用户是想讨论、制作、修改还是交付。

## 先判断用户要的结果

- 一个人物和一个物件要在**同一次新动作中配合**，例如“工人走上前推开箱子”，用 `workbench_interaction_event`。读 `interaction-event`，共用一份事件，先在本地摆位和冻结，展示首末图、请求和预算。只在用户明确授权这一版后提交一次。
- 只要人物动作，或只要门自身的开合过渡，读 `motion`，沿用单主体流程。只想看现有片段能否配合，用角色动画检查页的「联合效果」，不新增生成请求。
- 只配置按键、碰撞或状态记忆，读 `interactables`。已有交互包要接入游戏，读 `delivery` 和 `engineering`。这两种请求都不默认生成动画。
- 已有事件要查看或恢复，按原事件 ID 用 `get`、`poll` 或 `recover`。回执不明时禁止再次提交。只询问或讨论时，不冻结、不创建作业。

## 何时继续，何时询问

- **直接执行**：用户目标明确且已授权时，直接完成相关步骤，名称、路径和常规参数由 Agent 按上下文决定；用户委托检查并选用结果时，看图核对后可直接采用并继续导出或接入。
- **按阶段交付**：用户只要求候选或方案时，交付到该阶段即可；模型报告只是参考依据，采用决定由用户或获授权的主 Agent 作出。
- **只在必要时提问**：仅当目标不明确、存在关键创作分歧、涉及额外费用或超出范围时再提问。提问前先查已有素材，只问需要用户拍板的内容；待答期间继续推进无依赖的工作。

## 按任务读取主题

通过 `workbench_get_guidance({topic})`（CLI/HTTP 对应 `guidance`）按需读取正文；有仓库文件权限的客户端可直接打开链接：

| 任务 | topic 与文档 |
| --- | --- |
| 制作流程、MCP/CLI 工具选择 | `production` · [资产制作 Skill](../.agents/skills/2d-game-workbench/SKILL.md) |
| 角色原图生成、本地导入与移送 | `reference-art` · [角色原图](../docs/reference-art.md) |
| 人物与物件共同完成一次交互 | `interaction-event` · [交互事件指南](guides/interaction-event.md) |
| 单主体动作的规划、检查、写回与导出 | `motion` · [开放动作指南](guides/motion.md) |
| 选帧修改、原版与备选对比 | `adjustments` · [选帧调整](../docs/motion-adjustments.md) |
| 透明物品生成与整图编辑；128 px 物品导入与像素化转换 | `image-generation` · [物品原图](../docs/prop-art.md) |
| 已有图片的局部调整与恢复 | `image-editing` · [图片局部调整](../docs/image-editing.md) |
| 交互物行为与共享工程编辑 | `interactables` · [交互物编辑器](../docs/interactable-editor.md) |
| 查找、下载、交接已有资产 | `assets` · [资产目录](../docs/asset-catalog.md) |
| Godot 代码编写、帧合并与资产接入 | `engineering` / `engineering-frames` / `delivery` · [工程 Skill](../.agents/skills/forge-game-engineering/SKILL.md) / [帧与动作](../.agents/skills/forge-game-engineering/references/frames.md) / [Godot 交付](../docs/godot-delivery.md) |
| 客户端配置、工具索引与验收 | `agent-clients` / `agent-tools` / `agent-validation` · [客户端接入](../docs/agent-clients.md) / [工具语义](../docs/agent-client-tools.md) / [客户端验收](../docs/agent-client-validation.md) |
| 展示作品、连接预览与页面跟随 | `presentation` · [预览与跟随](../docs/agent-preview-follow.md) |
| 画面视觉评判；复核准确率实验 | `visual-review` · [视觉判断标准](experts/2d-production-expert.md)；`review-evaluation` · [视觉复核与评测](../docs/sprite-review-evaluation.md) |

## 通用执行与反馈

- **查询与校验**：找已有作品先查资产目录，查故障先查任务记录，内部 ID 从查询结果获取。遇到不熟悉的能力先看 schema，会话内可复用已确认 schema；纯讨论和只读查询不建任务。
- **异步与付费恢复**　交互事件按原 `id` 和 `revision` 继续，普通任务按原 `taskId` 或 `jobId` 查询。付费提交结果不明时只核对回执和恢复原作业，禁止另开请求补发。
- **宿主预览**　WorkBuddy 首条消息执行[会话预览协议](../docs/agent-preview-follow.md)。Codex、Antigravity 和 OpenCode 可无页面运行，用户要看结果时用 `workbench_present` 精确定位，用 `workbench_get_frontend_context` 核对到达。没有可用页面就提供链接。不要假定宿主有 `present_files`。
- **简洁汇报**：完成时说明实际达成的阶段（候选生成、采用、导出或引擎验证）、可用预览或文件，以及尚未验证的关键项；技术 ID、原始日志和完整 JSON 仅在排错或用户需要时展开。
