# SpritePipeline · 角色、物件与交互动画

[English](README.md) · [Forge 首页](../../README.md) · [文档中心](../../docs/README.md)

SpritePipeline 是 Forge 的本机 Python 动画服务。制作角色动作和物件状态过渡时，它管理方案、候选、检查和导出。制作 **COIP 交互事件** 时，它把两张独立原图放在同一舞台，冻结首末帧，生成合体视频，再尝试拆成两条同步的透明序列帧。

## 选对入口

| 想做什么 | 从哪里开始 | 得到什么 |
| --- | --- | --- |
| 制作一次人物与物件的配合动作 | Forge 顶栏「交互事件」或 [Agent 事件命令](../../docs/agent-client-tools.md#交互事件) | 共享时钟的播放包、独立物件终态、预览和测量记录 |
| 制作一个角色的动作 | [角色动画](../../docs/sprite-generator.md) | 分段候选、检查与[选帧调整](../../docs/motion-adjustments.md)、PNG 与 Godot SpriteFrames |
| 制作一个物件的状态变化 | [交互物动画](../../docs/workbench-interface.md#交互物动画) | 状态与过渡，可以写回交互物编辑器 |
| 叠放已有动画，检查时序和接触 | 角色动画检查页的[联合预览](../../docs/sprite-generator.md#联合预览) | 带素材版本的摆位和观测记录，无需重新生成 |
| 验证算法、后端或测量方法 | `python -m sprite_pipeline.coip.cli` | 独立实验目录、逐笔账本、分数和离线报告 |
| 打开旧作业或手工修像素 | 原生 Gradio 页面或 `cli.py` | 兼容原有任务、预设和逐帧检查流程 |

## 安装与启动

在**仓库根目录**执行。需要 Node.js 22.13+ 和 Python 3.11+。另装 [SAM 2.1](../VisualStructure/README.zh-CN.md) 时需 Python 3.12。视频解码和离线演练需要 PATH 中有 `ffmpeg` 与 `ffprobe`。

```sh
npm ci
npm run sprite-pipeline:setup
npm run dev
```

安装器使用 `Tools/SpritePipeline/.venv`、[锁定依赖](requirements.lock)和仓库内的 [PixelProp](../PixelProp/README.zh-CN.md)。只用 Forge 网页和 API 时，可将后两步换为 `npm run sprite-pipeline:setup -- --api-only` 和 `npm run dev -- --api-only`。

- [Forge 网页](http://localhost:3000)提供交互事件和单主体制作。Python 服务默认在 `127.0.0.1:7860`，可用 `GET /health` 检查连接。
- 只启动 Python 服务时，`npm run sprite-pipeline` 提供原生 UI 和 API，`npm run sprite-pipeline:api` 仅提供 API。两条 npm 命令默认都用 7860。直接运行 `python cli.py serve-api` 时默认用 8765。请只在本机监听。
- 单独安装 Python 包时，从仓库根目录在目标虚拟环境中运行 `python -m pip install -c Tools/SpritePipeline/requirements.lock -e Tools/PixelProp -e "Tools/SpritePipeline[api,dev]"`。需要 Gradio 时加上 `ui` 依赖组。

## 先做一次离线演练

从仓库根目录进入工具目录。

```sh
cd Tools/SpritePipeline
```

Windows PowerShell 运行 `.\.venv\Scripts\Activate.ps1`，macOS 或 Linux 运行 `source .venv/bin/activate`。也可直接用虚拟环境内的 Python 可执行文件替代 `python`。选择一个新的实验目录运行以下命令。

```sh
python -m sprite_pipeline.coip.cli --root ../../work/readme-demo demo
```

打开返回的 `dashboard` 路径。预期为 16 个合成用例、8 对高低目标对照，`external_calls=0`、`paid_calls=0`。演练使用本地规划应答、两种离线后端和 FFmpeg，只验证流程。装好 SAM 后可另用新目录运行 `demo --sam` 检查本地分割与跟踪。请勿在历史实验或生产作业目录中运行演练。

## 交互事件的处理过程

网页、MCP 和 Forge CLI 共用 [事件适配器](../../lib/workbench/adapters/interaction-event.mjs)。Python 服务处理 `POST /v1/interaction-events`。在仓库根目录执行 `node scripts/workbench.mjs describe interaction-event --json` 可查看公共参数。资产库的 ID 与版本由适配器解析，Python 的 `reference` 接收原始 PNG 的 Base64 或已登记的 SHA-256。

1. **摆位**　[参考图与舞台](sprite_pipeline/coip/event_stage.py)按来源哈希、结构版本和掩码检查可复用的部件。无匹配结构时使用可见轮廓。传入角色、物件和交互意图，选择平移、平面旋转、铰接展开或原位切换。原位切换可以提供同网格终态图。
2. **冻结**　网页可以先看摆位。正式冻结需要非空意图和有效预览。首帧距离提示只说明两个框选区域的关系。越界或重叠会阻止冻结。修改冻结输入将作废原确认。
3. **单笔生成**　[事件视频模块](sprite_pipeline/coip/event_video.py)以冻结的两张同框图和意图准备 TokenHub Vidu Q3 Turbo 请求。默认 1 秒、540p、静音、seed 2101。工作台的预计 Token 用量只供确认，实际用量以回执为准。此路径无需先调用规划模型、Seedream 或 PixelLab。
4. **恢复**　[事件状态机](sprite_pipeline/coip/events.py)绑定 ID、修订号和授权。先检查 `get`，已受理作业用 `poll`，提交不明用 `recover` 核对原始凭证。不得重发状态不明的付费请求。版本冲突先读取当前事件。
5. **拆层与交付**　[双轨处理](sprite_pipeline/coip/dual_track.py)在缩回精灵网格前跟踪两方，工作台采用 `auto-subparts`。[交付检查](sprite_pipeline/coip/event_delivery.py)核验轨道、文件哈希与终态，再按时间戳采样为 8 帧、8 FPS。缺少 SAM 运行时或权重、出现空主体、未定区域过大或端点轮廓不符时，按原因标明合体降级。

[播放包](../../docs/asset-packages.md#交互事件包)内的 `PASS_DUAL_TRACK` 允许独立播放 `F_A` 和 `F_P`。`FALLBACK_MERGED` 仅播放 `merged_comparator`。两者均按[引擎交接约定](../../docs/godot-delivery.md#交互事件播放包)使用独立 `P_S1` 和 `actor_delta`。裸分、对时与平移校准、局部修复分开记录。修复只写副本，无法判读的接触保留 `unknown`。通过拆层检查仍需人工观看动作与接缝。

## 三种命令行入口

| 入口 | 适用范围 |
| --- | --- |
| `node scripts/workbench.mjs agent interaction-event --input command.json --json` | 从仓库根目录操作与网页相同的事件。命令对象见[事件操作](../../docs/agent-client-tools.md#交互事件) |
| `python -m sprite_pipeline.coip.cli --root DIR` | 从本工具目录操作独立研究目录。`plan`、`run`、`eval`、`report` 与 `compare` 用于实验。`vidu` 处理单段视频 |
| `python cli.py` | 从本工具目录管理原生单主体作业。用 `list-presets`、`list-jobs`、`storage-status` 查询环境与记录 |

### 单段视频

在相同的 `--root` 下沿用原会话 `--id`。输入路径可写绝对路径，或相对该实验目录。

| `vidu` 子命令 | 何时使用 |
| --- | --- |
| `preview` | 用 `--first`、可选 `--last` 与 `--prompt` 或冻结的 `--plan` 核对请求。此步不提交。用 `--mock-video` 指定本地模拟片 |
| `submit`、`poll` | 明确授权当前请求后，才用本笔 `--approve` 提交一次。单独轮询。若下载域名待核实，核对后用 `poll --download-host HOST` 恢复下载 |
| `recover` | 已取得原始受理证据时用 `--proof` 对账。缺少证据时保留未知状态 |
| `export`、`compare` | 已完成的作业可离线重导出 PNG、横向图集、GIF 与清单。可选 `--adaptive-key`、`--despill`、`--sampling active`、`--palette source` 与 `--foreground-masks`，再对比各版 |

单段导出只处理视频精灵，完整角色与物件双轨包请走工作台事件流程。

### 原生单主体作业

可用 [fixture 请求](examples/create_job.json)和[测试预设](presets/characters/README.md)练习。在已激活环境的 PowerShell 中运行以下命令。

```powershell
$created = python cli.py create --request examples/create_job.json | ConvertFrom-Json
$jobId = $created.data.job.job_id
python cli.py generate --job $jobId
python cli.py safety --job $jobId --candidate 1
```

此示例明确使用 `fixture`，结果仅用于诊断。实际制作时先看完整候选和检查结果，再决定采用、修补或导出。旧作业可使用[原图画布与播放器](docs/reference-canvas-and-playback.md)。已受理的 PixelLab 候选用 `recover` 查询。`attach-provider-job` 只用于已核实的原服务作业号。

| 原生作业需求 | 操作 |
| --- | --- |
| 检查消耗并避免重复建单 | 用 `estimate` 估算 PixelLab 用量。每个候选可单独计费。相同创建请求沿用同一个 `--request-key` |
| 导入已有动画 | 创建 `--provider import` 作业，使用 `ingest` 导入 PNG 目录、GIF 或图集。图集指定 `--kind sheet --columns N` |
| 修改与导出 | `pixel-edit-frame` 和 `replace-frame` 要求所选帧的 `--base-sha256`。重新检查当前版本，明确采用后再导出 |

若 Windows 阻止执行 PowerShell 脚本，可在本工具目录用 `.\harness.cmd list-presets` 等命令。

## 数据与配置

- Forge 启动器默认使用 `work/sprite-pipeline/` 与 `outputs/sprite-pipeline/`。事件参考图在数据目录下的 `coip/sources/`，版本、锚图、账本和交付结果位于 `coip/events/<id>/<revision>/`。
- 原生 CLI 单独运行时默认使用[系统用户目录](../../docs/desktop-compatibility.md)。若要读取同一份记录，请对齐 `SPRITE_PIPELINE_DATA_DIR` 和 `SPRITE_PIPELINE_EXPORTS_DIR`。原生 `cli.py --root` 还会切换预设目录，与 COIP 的实验 `--root` 用途不同。
- 事件视频读取服务端 `TOKENHUB_API_KEY` 或本机受保护的 TokenHub 凭据。单主体 PixelLab 使用 `PIXELLAB_API_KEY` 或已保存的凭据。规划与视觉复核见[模型设置](../../docs/sprite-generator.md)。不要把密钥或带签名的下载地址写入命令示例。
- 在新启动的测试服务上设置 `FORGE_COIP_OFFLINE=1`，可用本机首末帧模拟片检查事件流程。只有同时配置 `FORGE_COIP_FIXTURES` 才能读取已登记的归档样例。该开关只覆盖工作台交互事件，其他工具与独立实验仍需分别核对后端。

在已激活的工具目录运行 `python -m pytest -q tests/coip` 可检查 COIP。完整测试使用 `python -m pytest -q`。安装来源与许可见[组件许可](LICENSE)和[第三方声明](../../THIRD_PARTY_NOTICES.md)。
