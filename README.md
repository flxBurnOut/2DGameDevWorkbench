# Forge · 2D 游戏动画工作台

**用一张角色图、一张物件图和一句动作描述，制作一次完整的交互。** 例如，让工人向右推箱子，跟着走两步，松手后让箱子留在新位置。

在 `paper_COIP` 分支，Forge 先把角色和物件放进同一画面，固定交互前后的姿态，再生成中间动作。通过拆层检查后，角色和物件各有一套可独立播放的透明序列帧。拆层不可靠时，工作台会标明原因并保留合体动画。两种结果都提供角色离开后可继续显示的物件终态图。

[开始使用](#开始使用) · [免费试一次交互预览](#免费试一次交互预览) · [文档中心](docs/README.md) · [研究问题与边界](RESEARCH.md) · [Agent 接入](docs/agent-clients.md)

## 开始使用

准备 Node.js 22.13+、Python 3.11+ 和 Git。需要本机拆层时，建议直接用 Python 3.12。首次安装依赖需要联网。在仓库根目录运行以下命令。

```sh
npm ci
npm run sprite-pipeline:setup
npm run dev
```

打开 [Forge 工作台](http://localhost:3000)。以后启动只需 `npm run dev`。启动器负责网页、Runtime Bridge（默认 `8790`）和 SpritePipeline（默认 `7860`）。如果只用交互物编辑器和静态图片工具，可用 `npm run dev:interactable` 跳过 Python 服务。

| 要做的事 | 还需要准备什么 |
| --- | --- |
| 导入透明图、调整站位、查看首末帧 | 无需模型密钥 |
| 生成角色原图、单主体动画或物件状态过渡 | 在对应工具设置中配置 PixelLab。动作规划和视觉复核另用所选模型的服务端凭据 |
| 生成一段交互事件视频 | 在服务端配置有 Vidu Q3 Turbo 权限的 TokenHub 凭据，确保 `ffmpeg` 和 `ffprobe` 在 PATH 中 |
| 将新视频拆成独立角色轨和物件轨 | 生成前安装并检查 [VisualStructure 与 SAM 2.1](Tools/VisualStructure/README.zh-CN.md)。缺少运行时或权重时只能交付合体播放 |
| 把现有资产接入游戏 | 目标项目使用 Godot 4.7。工作台预览无需启动引擎 |

需要在线生成时，在「交互事件」页右上角打开 **模型设置 → API Key 与服务状态**，填写 TokenHub API Key 并点击「保存配置」。密钥保存在本机受保护存储。服务端也支持 `TOKENHUB_API_KEY` 与 `PIXELLAB_API_KEY`。不要把密钥填入交互意图、提交到仓库或附在问题报告里。详见[安全策略](SECURITY.md)。

## 免费试一次交互预览

顶栏中「交互物编辑」右侧就是 **[交互事件](http://localhost:3000/tools/interaction-event)**。首页仍保留原有四张工具卡。

1. 分别从「资产库」选取角色和交互物，或点击各自的「导入」。如果尚无素材，可以用仓库里的 [测试角色](Tools/SpritePipeline/presets/characters/diagnostic_dummy/idle_reference.png) 和 [电池](Tools/PixelProp/examples/battery-128.png)。每张图需要有透明背景，使用单帧 PNG，长边不超过 1024 px，文件不超过 8 MB。
2. 在「交互意图」中填写“角色把电池向右推开”。选「平移」，保留 4 px 站位间距和 12 px 物件位移。在「舞台与终态站位」中选 **192×128**，给这组示例留出移动空间。
3. 对照首帧和末帧。工作台会复用匹配的部件记录，缺少记录时先按透明轮廓定位。拖动框可调整位置，在框外拖动或按住 Shift 可重画。首帧还没接触可以是正常的伸手前姿态。
4. 点 **冻结预览** 保存当前版本，核对画面、模型和预算。到这里可以停下，全程不调用付费模型。未冻结的编辑不会自动保存。

如果按钮置灰，旁边会说明缺少的输入或摆位问题。点击「请先填写交互意图」可直接定位输入框。若预览越界，可扩大舞台或减小位移。若像素重叠，可调整间距或角色终态站位。

## 生成与交付

核对冻结版本后，勾选本次授权并点击「确认并生成」才会提交在线请求。当前事件工作区使用 Vidu Q3 Turbo 生成 1 秒、540p 的静音视频，交付 8 帧、8 FPS。修改输入后需重新冻结和确认。**提交后断线时，从「制作记录」读取原事件，使用「恢复原作业」，避免重复计费。**

| 播放包判定 | 在工作台检查 | 在游戏中使用 |
| --- | --- | --- |
| `PASS_DUAL_TRACK` | 分别隐藏角色和物件，检查接触段有没有缺口或串色 | 两个节点共用舞台与时钟，可在中间插入遮挡物 |
| `FALLBACK_MERGED` | 查看降级原因和合体回放 | 交互期间播放合体轨，结束后恢复独立节点 |

两种结果都可在事件页或[资产库](http://localhost:3000/assets)下载。[交互事件包](docs/asset-packages.md#交互事件包)含独立初末图、预览、测量记录和 `dual-track.zip`。正常结束时，角色只应用一次站位偏移 `actor_delta`，物件切到独立终态 `P_S1`。接入现有游戏需要[按播放包协议挂载](docs/godot-delivery.md#交互事件播放包)，不能直接把这个 ZIP 当作 Godot 工程打开。

需要复核角色中途退出时的物件画面和开关状态，可启用[中断同步诊断（实验）](docs/coip-interruption.md)。该选项默认关闭，提供独立的位移范围、歧义反例与选帧模拟，保留实际播放包。文档附有无需模型或项目素材的离线样例。

## 其他制作入口

| 工作目标 | 入口与说明 |
| --- | --- |
| 生成或导入一张角色参考图 | [角色原图](docs/reference-art.md) · `/tools/reference-art` |
| 让角色独立完成动作，检查候选、选帧调整并导出 SpriteFrames | [角色动画](docs/sprite-generator.md) · `/tools/sprite-generator` |
| 让一个物件在多个状态之间过渡 | [交互物动画](docs/workbench-interface.md#交互物动画) · `/tools/interactable-motion` |
| 制作物品原图，配置碰撞、行为和游戏触发 | [交互物编辑](docs/interactable-editor.md) · `/tools/interactable-editor` |
| 把已有动画和物件放在一起检查配合 | 角色动画检查页的[联合预览](docs/sprite-generator.md#联合预览)，只使用已有帧 |
| 查找、导入、下载作品或检查服务 | [资产库](docs/asset-catalog.md) · `/assets`，工作台管理 · `/advanced` |

本分支聚焦角色、物件和交互动画。地图拼接与场景组装不在本分支的制作入口中。

## 工具与自动化

| 工具 | 职责 |
| --- | --- |
| [SpritePipeline](Tools/SpritePipeline/README.zh-CN.md) | 单主体动画、COIP 交互事件、逐笔请求与恢复、帧处理和交付。内含无需密钥的离线演练 |
| [PixelProp](Tools/PixelProp/README.zh-CN.md) | 在本机把独立物品原图转换成透明像素图，提供配方和像素校验 |
| [VisualStructure](Tools/VisualStructure/README.zh-CN.md) | 在独立环境中运行 SAM 2.1，提供部件分割与跨帧跟踪 |

[MCP 接入说明](docs/agent-clients.md)提供 Codex 和 Antigravity 的项目配置生成命令，以及 WorkBuddy 的连接与预览步骤。[资产制作 Skill](.agents/skills/2d-game-workbench/SKILL.md)负责制作与检查，[游戏工程 Skill](.agents/skills/forge-game-engineering/SKILL.md)负责将已有成果接入目标工程。Web、MCP 工具 `workbench_interaction_event` 和 [Forge CLI](docs/agent-client-tools.md#交互事件)共用事件记录与授权规则。查看事件参数可运行以下只读命令。

```sh
node scripts/workbench.mjs describe interaction-event --json
```

## 数据与许可

默认情况下，工作台将任务写在 `work/tasks/`，原生作业和事件写在 `work/sprite-pipeline/`，导出文件另存于 `outputs/`。交互物编辑器的浏览器草稿还需单独保存。迁移前请[导出素材并备份本地数据](docs/operations-manual.md)。公开仓库不包含个人作品、实验原片、模型权重或本地账本。

[MIT 许可](LICENSE) · [第三方声明](THIRD_PARTY_NOTICES.md) · [安全策略](SECURITY.md) · [系统架构](docs/architecture.md)
