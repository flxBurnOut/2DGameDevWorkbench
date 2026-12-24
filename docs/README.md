# Forge 文档中心

[仓库首页与安装](../README.md) · [免费试一次交互预览](../README.md#免费试一次交互预览) · [COIP 研究说明](../RESEARCH.md)

[COIP 学术论文总纲与冻结基线（IEEE CoG 2027）](COIP-COG2027-PAPER-CHARTER.md)定义当前冻结版本（`paper-COIP` @ `6aa86be`）的核心机制释义、学术叙事基调、最强合体基线反驳框架及待补证据链评测协议。

[实验数据与评测口径（V2 历史对照）](coip-evidence.md)收录合体与分轨对照、高低把手反事实、逐种子结果、拆层消融、静态止损和引擎验证。

[中断同步诊断（实验 · V2 历史对照）](coip-interruption.md)介绍如何复核共同位移、开关时机和中断后留下的物件画面，并提供可离线复算的合成样例。

## 我该用哪个入口？

| 你手里有什么 | 想做什么 | 从哪里开始 |
| --- | --- | --- |
| 一张角色图和一张物件图 | 让角色与物件在一次动作中配合 | 顶栏「交互物编辑」右侧的[交互事件](workbench-interface.md#交互事件) |
| 已做好的角色动画和物件 | 改摆放、对时间、观察接触 | 角色动画检查页的[联合预览](sprite-generator.md#联合预览) |
| 一个角色 | 生成并调整走路、转身等动作 | [角色原图](reference-art.md) → [角色动画](sprite-generator.md) → [选帧修改](motion-adjustments.md) |
| 一个物件 | 设计开关、点亮等状态变化 | [物品原图](prop-art.md) → [交互物动画](workbench-interface.md#交互物动画) |
| 一张已有图片 | 改颜色、擦除或局部重绘 | [图片局部调整](image-editing.md) |
| 一个游戏内可操作的物件 | 定义触发、反馈、碰撞和状态记忆 | [交互物编辑器](interactable-editor.md) |

## 从交互事件到游戏

1. **准备和预览**　[界面说明](workbench-interface.md#交互事件)介绍透明 PNG、部件框、站位与物件运动。摆位可以先看，冻结前需要填写交互意图并解决越界和重叠。
2. **授权与恢复**　[事件命令](agent-client-tools.md#交互事件)说明 Web、MCP 与 CLI 如何绑定一个版本和一次请求。回执不明时按原事件 ID 恢复。
3. **回读和下载**　到[资产库](asset-catalog.md)找到已交付事件。[素材包格式](asset-packages.md#交互事件包)说明独立初末图、测量记录和内层播放包的关系。需要把其他作品带到编辑器时，见[内部素材导入](internal-imports.md)。
4. **接入 Godot 4.7**　按[事件播放包协议](godot-delivery.md#交互事件播放包)选择独立双轨或合体降级播放。普通 SpriteFrames 和交互物资源包使用[项目交付流程](godot-delivery.md)。接入与脚本编写见[游戏工程 Skill 说明](game-engineering.md)。

## 安装、运行和排错

| 说明 | 适用范围 |
| --- | --- |
| [使用与操作手册](operations-manual.md) | 安装启动、[免费首末图预览](operations-manual.md#第一次做交互事件)、单主体制作和两种交付方式 |
| [模型与运行配置](operations-manual.md#模型与运行配置) · [环境变量样例](../.env.example) | TokenHub、PixelLab、图片服务、独立数据目录与本机离线演练 |
| [恢复原作业](operations-manual.md#恢复原作业) · [故障排查](operations-manual.md#常见故障排查) · [备份](operations-manual.md#备份与迁移) | 冻结置灰、旧版本冲突、回执未知、拆层降级和换机 |
| [工作台界面](workbench-interface.md) | 顶栏、四张首页工具卡、制作记录、草稿与页面路由 |
| [桌面兼容性](desktop-compatibility.md) | Windows 与 macOS 的凭据、路径和迁移 |
| [系统架构](architecture.md) · [连接器契约](connector-contract.md) | 服务拓扑与生产流程图、[事件授权和恢复协议](connector-contract.md#交互事件命令与恢复)、通用任务与适配器 |
| [安全策略](../SECURITY.md) · [第三方声明](../THIRD_PARTY_NOTICES.md) | 凭据隔离、公开范围、依赖与许可 |

## 三个本地工具

| 工具 | 用它解决的问题 | 使用说明 |
| --- | --- | --- |
| SpritePipeline | 动画制作、事件服务、离线演练与视频抽帧 | [中文](../Tools/SpritePipeline/README.zh-CN.md) · [English](../Tools/SpritePipeline/README.md) |
| PixelProp | 透明物品缩图、调色板和可复现配方 | [中文](../Tools/PixelProp/README.zh-CN.md) · [English](../Tools/PixelProp/README.md) |
| VisualStructure | SAM 2.1 安装与检查、自动细部提示、部件跟踪 | [中文](../Tools/VisualStructure/README.zh-CN.md) · [English](../Tools/VisualStructure/README.md) |

角色原图的预设格式见[角色包](../Tools/SpritePipeline/presets/characters/README.md)。原生界面保留[像素画布与播放检查](../Tools/SpritePipeline/docs/reference-canvas-and-playback.md)。结构核对与单主体动画评测分别见[角色视觉结构](sprite-generator.md#角色视觉结构)和[视觉复核与离线评估](sprite-review-evaluation.md)。

## Agent 接入

- [客户端接入](agent-clients.md)与[客户端验收](agent-client-validation.md)覆盖 Codex、Antigravity 和 WorkBuddy 的 MCP 配置、连接与跨客户端接手。
- [工具索引](agent-client-tools.md)与[页面跟随](agent-preview-follow.md)说明工具选择、任务查询、事件定位和宿主预览。
- [资产制作 Skill](../.agents/skills/2d-game-workbench/SKILL.md)用于制作与检查。[游戏工程 Skill](../.agents/skills/forge-game-engineering/SKILL.md)用于在选定工程中接入已有资产。
