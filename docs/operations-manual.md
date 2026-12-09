# Forge 使用与操作手册

想让人物和物件完成同一次动作，请从顶栏「交互物编辑」右侧进入 **[交互事件](http://localhost:3000/tools/interaction-event)**。首页仍是四张单项工具卡。已有两段动画、只想检查配合效果时，用角色动画的「联合效果」。

[安装与启动](#安装与启动) · [第一次做交互事件](#第一次做交互事件) · [模型与运行配置](#模型与运行配置) · [恢复原作业](#恢复原作业) · [备份与迁移](#备份与迁移) · [常见故障排查](#常见故障排查)

## 安装与启动

在仓库根目录运行。准备 Git、Node.js 22.13+ 和带 venv 的 Python 3.11+。需要本机 SAM 2.1 拆层时，建议直接使用 Python 3.12。首次安装需要联网下载依赖。

```sh
npm ci
npm run sprite-pipeline:setup
npm run dev
```

打开 [Forge 首页](http://localhost:3000)。日常启动只需 `npm run dev`。启动器会尝试复用已就绪的本机服务。按 Ctrl+C 结束本次启动的子进程，已被复用的进程保留。切换分支、数据目录或离线模式前，先保存编辑、核对进行中的任务，确认原服务归属后再重启对应进程。

| 使用方式 | 命令与范围 |
| --- | --- |
| 完整工作台 | 上述三条命令。初始化在 `Tools/SpritePipeline/.venv` 安装依赖和 PixelProp |
| 使用 Forge 网页和 API，省去原生 Gradio 面板 | 把安装和启动两步分别换成 `npm run sprite-pipeline:setup -- --api-only`、`npm run dev -- --api-only` |
| 只用交互物编辑、静态图片本地工具 | `npm ci` 后执行 `npm run dev:interactable`。它跳过 Python 启动，交互事件、原图导入转换与动画仍需 SpritePipeline |
| 分开管理进程 | 分别启动 `npm run workbench:http`、`npm run sprite-pipeline`、`npm run dev:web`。Python 只需 API 时改用 `npm run sprite-pipeline:api` |

**确认接上了哪套服务。** 默认依次检查 [Web 健康页](http://localhost:3000/api/workbench/health)、[Runtime Bridge](http://127.0.0.1:8790/health) 和 [SpritePipeline](http://127.0.0.1:7860/health)。也可在根目录执行下列只读诊断。

```sh
npm run workbench -- doctor --json
node scripts/workbench.mjs agent environment --json
node scripts/workbench.mjs describe interaction-event --json
```

`doctor` 检查本地配置。制作事件时还要看 `pipeline.online` 和 `pipeline.capabilities.interactionEvent.compatible`。`pipeline.keyConfigured` 仅表示 PixelLab 配置状态，不能据此判断 TokenHub 的 Vidu 权限或余额。

## 第一次做交互事件

### 先免费检查首末图

1. 点击「新事件」。在「参考素材」里分别点「资产库」选角色原图和物件原图，也可以点「导入」。使用带可见主体与透明背景的单帧 PNG，长边 ≤1024 px、单张 ≤8 MiB。不要选播放 GIF、交互物工程或动画包作原图。
2. 没有现成素材时用仓库内的[测试角色](../Tools/SpritePipeline/presets/characters/diagnostic_dummy/idle_reference.png)和[电池](../Tools/PixelProp/examples/battery-128.png)。两侧都应显示原图和部件框。可以拖动框，在框外拖动或按住 Shift 重画。已有结构只在原图和结构版本匹配时复用。
3. 在必填的「交互意图」输入“角色把电池向右推开”。选择「平移」，站位间距 4 px，物件位移 12 px。在「舞台与终态站位」选 **192×128**。这是这组素材的演示尺寸。旋转物件可另设转轴，原位切换可提供与物件初态同网格的独立终态图。
4. 比对「同框预览」里的首帧和末帧。检查角色朝向、脚底、物件运动方向和画布余量。两张图即使在意图为空时也可能出现。首帧尚未接触、接触距离未知均可继续核对，越界和重叠必须先解决。
5. 点「冻结预览」。核对本版首末图、模型、时长、请求和预算。**只体验到这里即可，全程没有付费模型调用。** 冻结版本可从本页「制作记录」找回。未冻结的改动不会自动保存，改图、改框、改意图或摆位后需重新冻结并授权。

### 确认后生成

先检查本机能执行 `ffmpeg -version` 和 `ffprobe -version`。需要双轨时按 [VisualStructure 安装说明](../Tools/VisualStructure/README.zh-CN.md)执行 `npm run visual-structure:setup`，再用 `npm run visual-structure:check` 验证独立环境与权重。仅 CPU 环境可按平台说明安装。安装会下载依赖与权重，检查不会补下载。

- **在线生成**　页头显示「TokenHub · Vidu Q3 Turbo」。当前每个事件版本预计提交 1 笔视频，1 秒、540p、静音、种子 2101，预计 21,875 tokens。实际用量以服务回执为准。确认是要制作的版本后才勾选本次授权，点击「确认并生成」。
- **本机演练**　页头必须显示「离线验证 · 0 付费」，确认区显示本地模拟。普通演练用 FFmpeg 将两张锚图制成本机测试片。选择已登记的「归档样例」会读取旧片和分轨结果。两者只用于检查流程，均不评价新生成质量。
- **跨窗口操作**　一个窗口提交后，其他窗口只查原事件。提交中断时按下表恢复，避免重复扣费。

### 检查并下载

交付默认 8 帧、8 FPS。拖动帧条时同时看交付帧号、原帧索引和时间。检查触碰之前物件有没有先动，中段是否脱手或穿插，倒数第二帧到终态是否跳变，最后核对独立物件终态和角色偏移。

| 页面判定 | 怎么检查 | 游戏如何交接 |
| --- | --- | --- |
| 双轨联合预览 `PASS_DUAL_TRACK` | 分别隐藏「角色轨」「物件轨」，再看「对照合体原帧」。隐藏人物后尤其要看物件是否留洞 | 两个节点共用舞台和时钟。正常结束后角色恢复待机并只应用一次 `actor_delta`，物件显示 `P_S1` |
| 合体播放 · 已降级 `FALLBACK_MERGED` | 阅读原因，检查合体回放和独立物件终态。缺少本地 SAM 或拆层未过检查时可能出现 | 交互期间播放合体轨，无法在角色和物件之间插层。正常结束后仍可让物件独立留存 |

点击「下载交互包」或从资产库下载「交互事件」。核对[外层素材包](asset-packages.md#交互事件包)内的四张独立初末图、`preview.gif`、`measurements.json` 和 `dual-track.zip`。将内层包按[事件播放协议](godot-delivery.md#交互事件播放包)接入游戏。两种判定都需要读取清单，不能按 ZIP 文件名判断是否有可用双轨。

## 模型与运行配置

| 需要的能力 | 在哪里设置 | 生效范围 |
| --- | --- | --- |
| 事件视频 | 交互事件右上角「模型设置 → API Key 与服务状态」，保存 TokenHub Key。服务端也可设 `TOKENHUB_API_KEY` | 当前事件入口使用 Vidu Q3 Turbo。更改单主体规划专家不会改用另一款视频模型 |
| 像素角色原图、PixelLab 物品图与单主体绘图 | 角色原图或动画设置中保存 PixelLab Key，或设 `PIXELLAB_API_KEY` | 共享 SpritePipeline 保存的凭据。导入已有图片和本地预览无需该额度 |
| 单主体动作规划、视觉复核 | 在动画页「模型设置」选择默认模型、专家覆盖和服务凭据 | 详见[角色动画](sprite-generator.md)。模型意见供检查时参考，采用前仍要看实际帧 |
| GPT Image 透明物品与图片 AI 修改 | 交互物编辑器的图片设置，或为执行图片任务的 Node 进程设置 `OPENAI_API_KEY` | 图片生成与 AI 编辑可能收费，画笔、换色和本地转换不调用生成模型 |

密钥保存后输入框留空正常。检查已配置状态及服务端环境覆盖。不要将 Key、授权值或带签名的下载地址贴进提示、日志、截图或 Git。换机后重新配置凭据，见[桌面兼容性](desktop-compatibility.md)。

### 自定义路径与端口

默认安装不需要创建 `.env`。需要覆盖时复制[根目录样例](../.env.example)为本机 `.env`，只填写需要的值。`npm run dev` 与两个 `sprite-pipeline` 启动命令会读取根目录文件。单独启动 Bridge、MCP 或 CLI 时，确认相应进程实际继承了所需环境。修改配置不会更新已在运行的旧进程。

| 变量 | 何时使用 |
| --- | --- |
| `SPRITE_PIPELINE_PYTHON` | 初次创建环境时指定 Python 可执行文件。已有环境会优先复用 |
| `SPRITE_PIPELINE_DATA_DIR` / `SPRITE_PIPELINE_EXPORTS_DIR` | 分别覆盖数据、导出位置。建议使用绝对路径。旧 `SPRITE_PIPELINE_HOME` 会启用另一套目录布局，避免混设 |
| `SPRITE_PIPELINE_API_URL` / `NEXT_PUBLIC_SPRITE_PIPELINE_UI_URL` | 本机自动启动要求两者同源、同根路径、回环地址。地址分离、带路径或指向外部服务时需自行启动对应服务 |
| `SPRITE_PIPELINE_API_TOKEN` | 受保护的上游 API 所需的服务端 Bearer 凭据。它不负责为本机部署开启认证 |
| `WORKBENCH_RUNTIME_URL` / `WORKBENCH_RUNTIME_PORT` | 客户端目标地址与 Bridge 监听端口。改端口时两者配套设置，非默认 URL 下要另启 `npm run workbench:http` |
| `WORKBENCH_FRONTEND_URL` / `WORKBENCH_RUNTIME_WORKSPACE_ID` | 前者配置可信 Web 来源，不改变监听端口。后者用于反向代理等场景，取自目标 Bridge 的 `/health`，变更目录后重新核对 |
| `FORGE_COIP_OFFLINE` / `FORGE_COIP_FIXTURES` | 前者设为 `1` 时进入事件模拟，后者可选，指向含各样例子目录和 `sample.json` 的服务端目录。两者同时生效才有归档回放 |

**离线开关只管交互事件。** 它不会禁用其他工具的在线模型，也不改变独立实验 CLI 的后端。需要隔离演练时，先确认没有继续使用已有服务。用新的终端，在根目录执行以下命令。导出的测试片会写入对应的数据目录。

```powershell
$env:FORGE_COIP_OFFLINE = '1'
$env:SPRITE_PIPELINE_IMPORT_USER_ASSETS = '0'
$env:SPRITE_PIPELINE_IMPORT_USER_CREDENTIALS = '0'
$env:SPRITE_PIPELINE_DATA_DIR = Join-Path (Get-Location) 'work/event-demo'
$env:SPRITE_PIPELINE_EXPORTS_DIR = Join-Path (Get-Location) 'outputs/event-demo'
npm run dev
```

此示例单独存放 Python 事件数据，Bridge 和浏览器仍使用现有工作区。演练时直接导入两张测试 PNG。**若页头仍显示在线模型，立即停止，检查复用进程。** 恢复日常使用时关闭本次启动的进程和终端，从原环境重新启动，确认已切回日常数据目录。

## 恢复原作业

优先打开「交互事件 → 制作记录」或保存的 `/tools/interaction-event?event=<id>`。遇到提示时用「读取原事件」核对最新状态。已交付事件也能从资产库返回。不要把普通任务号、事件 ID、资产 ID 混用。

| 页面状态 | 下一步 |
| --- | --- |
| 待调整 / 待确认 | 核对当前输入。待调整需重新冻结，待确认须核对本版预算。没有明确授权就停在这里 |
| 需要刷新结构 | 点「刷新结构」，复核新框和首末图，重新冻结。另一窗口已改版时先读取最新版本 |
| 已提交 / 拆分图层中 | 页面会查询原作业。中断后回到同一条记录，按提示使用「恢复原作业」 |
| 回执待核对 | 仅恢复原作业。若仍缺受理证据，保留未知状态和原账本，核对服务商记录。不要换窗口、入口或事件 ID 再次提交 |
| 交付待恢复 | 原片已取回。按提示检查本机解码、拆层环境和存储后恢复原作业，不需重新绘制 |
| 生成失败 | 保留原记录，核对错误及实际用量。新请求需要重新确认 |
| 已交付 | 打开播放检查和下载。导入已有素材包不会恢复原事件的生成授权 |

## 单主体制作与游戏交付

| 想做什么 | 操作 |
| --- | --- |
| [角色原图](reference-art.md) | 选择朝向与尺寸生成，或导入已有 PNG。核对透明边缘，点击「用于制作序列帧」移送角色 |
| [角色动画](sprite-generator.md) | 准备与描述 → 查看制作方案 → 自动制作 → 检查与调整 → 导出与使用。分段确认后真实末帧成为后续输入。单段或整段可[调整部分帧](motion-adjustments.md)，比较原版和备选后再采用 |
| [物品原图](prop-art.md)与[局部调整](image-editing.md) | 在「交互物编辑」选择 GPT Image、PixelLab 或本地导入。大图可用 PixelProp 转换，确认后移送动画对象 |
| [交互物动画](workbench-interface.md#交互物动画) | 为一个物件定义状态和过渡，检查后写回切换或序列物件。要合看现成角色片段，使用[联合预览](sprite-generator.md#联合预览) |
| [交互物编辑](interactable-editor.md) | 配置外观、碰撞、触发与状态记忆，模拟后保存到资产库，或导出工程 JSON |
| [标准 Godot 包](godot-delivery.md) | 从已采用角色动作或交互物打开交付窗口，选择含 `project.godot` 的已有项目。「导出到此项目」写入 `forge_imports/<delivery-id>/`。也可仅下载 ZIP。多动作角色按[工程接入说明](game-engineering.md)合并，避免覆盖其他动作 |

**Agent 协作。** WorkBuddy、Codex 和 Antigravity 使用同一套 [MCP 工具](agent-client-tools.md)。[客户端接入](agent-clients.md)说明项目配置和连接检查。WorkBuddy 使用会话内预览，另两个客户端可按需展示。打开已有事件要传精确 `eventId`，参见[页面跟随](agent-preview-follow.md)。

## 备份与迁移

- **只带走成品**　从[资产库](asset-catalog.md)勾选后下载真实文件 ZIP。一次最多 100 件、源文件合计 128 MiB。导入时先核对清单和哈希。交互物若要继续编辑，额外保存源工程 JSON。
- **保留制作记录与恢复能力**　先暂停写入，再成套备份下列位置，包含隐藏文件及账本。自定义数据目录也要一起保留。恢复后先只读检查事件、回执和文件。更换机器或系统账户后，受保护凭据与加密回执可能仍需原环境才能读取。
- **浏览器草稿**　IndexedDB 与浏览器、来源绑定。回收站只改变资产可见性。管理页清理浏览器草稿前先导出要保留的内容，未冻结的事件输入不会靠磁盘备份找回。

| 默认位置 | 需要保留的内容 |
| --- | --- |
| `work/sprite-pipeline/`、`outputs/sprite-pipeline/` | 角色与物件、动画、配置、导出。事件依赖 `coip/sources/` 和 `coip/events/` 两部分，保留各版本的锚图、账本、原片及交付 |
| `work/tasks/`、`outputs/`、`work/image-edits/` | 工作台任务、实际文件和图片会话。保留两个数据目录中的 `.paid-workspace-id`，切勿自行新建或替换标识 |
| `work/editor-documents/`、`work/imported-assets/`、`work/asset-trash/` | 共享工程、已导入素材、回收站索引 |
| `work/game-exports/`、目标游戏工程 | 导出记录与实际安装结果。工程和工作台分别备份 |

## 常见故障排查

| 现象 | 先检查什么 |
| --- | --- |
| 首页找不到交互事件 | 看顶栏「交互物编辑」右侧，或直达 `/tools/interaction-event`。确认 Web 来自当前检出目录 |
| 页面提示动态模块加载失败 | 先保存可导出的草稿，检查 Web 进程是否中断或刚切换版本。重启对应前端后刷新页面，保留浏览器站点数据和素材目录 |
| API 拒绝当前网页来源 | 核对浏览器地址的协议、主机和端口。使用自定义地址时，给 Web 与 Bridge 配置相同的可信 `WORKBENCH_FRONTEND_URL` 并重启，保留来源校验 |
| 素材选中后没有载入 | 确认所选为角色或物件的透明 PNG 原件。刷新列表重读当前版本，检查 Bridge 与 Python 均在线。可先用示例文件直接导入定位问题 |
| 已经看到首末图，仍无法冻结 | 看按钮旁的具体原因。点「请先填写交互意图」可定位输入框。调整重叠或越界后等待当前预览完成 |
| 事件接口返回 422 或提示不兼容 | 看原始提示，检查图片和输入是否合法，再核对当前 Python 服务是否包含 `POST /v1/interaction-events`。更新后若旧进程被复用，先保存工作再重启 |
| 409、工作区不匹配、其他窗口已更新 | 先读取原事件和版本。确认 Web、Bridge 和 Python 使用同一套目录。不要清空任务或账本来绕过冲突 |
| 事件出现 503 或提交后断线 | 检查 Bridge 健康页、服务地址和工作区配对。恢复连接后先查原事件，按[恢复原作业](#恢复原作业)处理 |
| 已保存 Key 仍报缺失 | 核对报错的是哪个服务、实际数据目录、是否有非空环境变量覆盖。服务已配置不保证目标模型有权限 |
| 无原生面板或旧作业页显示 Not Found | 检查是否以 API-only 启动。需要原生 UI 时安装完整依赖，保存工作后重启完整服务 |
| 合体降级或终态附近有缺口 | 先读降级原因并核对本机 SAM。已有双轨也要隐藏人物检查遮挡边缘。重新安装依赖不会自动改写已交付包 |
| 资产库缺旧作品 | 查筛选和回收站，确认使用相同数据目录。未交付的事件先查事件页制作记录。不要删除 `work/` |
| Godot 包无法直接打开或播放 | 先分清播放包与标准 Godot 资源包。核对[播放包协议](godot-delivery.md#交互事件播放包)、共享时钟与终态切换。安装锁异常按[并发恢复](godot-delivery.md#5-并发锁gitignore-与异常恢复)处理 |
| Godot 角色缺动作或动画卡在第一帧 | 核对是否合并了多动作 `SpriteFrames`，检查控制器有没有每帧重置播放位置 |
| 已导出的交互物靠近后无响应 | 检查实际角色是否为带碰撞形状的 `PhysicsBody2D`、加入 `interaction_actor` 组，且物件的检测掩码包含角色层。也可按[交互物说明](interactable-editor.md)指定运行时角色 |

维护入口见[系统架构](architecture.md)、[连接器契约](connector-contract.md)、[安全策略](../SECURITY.md)和[文档中心](README.md)。
