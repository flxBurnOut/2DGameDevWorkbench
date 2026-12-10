# 交互事件 · 人物与物件协同动画

用户要生成“角色推箱子”“守灯人点亮灯柱”这样的一次配合动作时，用 `workbench_interaction_event`。角色和物件共用起止画面和时钟。只制作物件自身的过渡用 `motion`，只检查已有片段用[联合预览](../../docs/sprite-generator.md#联合预览)，只实现游戏触发用 `interactables` 或 `engineering`。

## 先看上下文，再决定从哪一步继续

| 用户的要求 | 入口与停止点 |
| --- | --- |
| 了解做法、只讨论 | 可读指导和已有记录，不创建任务或冻结版本 |
| 看上一次结果、恢复作业 | 用原事件 ID 做 `get`。只有名称时先 `list` 匹配标题、版本和时间。已有交付也可在资产库查 `kind=event` |
| 新建并看摆位 | 选原图，`reference` → `preview`。只要预览就停在此处 |
| 准备制作 | `freeze` 后展示首末帧、请求、预算，等待用户对这一版的明确授权 |
| 使用现成交付 | 核对判定、文件和目标项目，读 `delivery`。不重复生成 |

## 绑定素材与本地预览

1. 用 `workbench_get_environment` 查看 `pipeline.online` 和 `pipeline.capabilities.interactionEvent.compatible`。其中 `pipeline.keyConfigured` 只表示 PixelLab 配置。检查事件后端模式用 `{"operation":"list"}` 的 `offline`。凭据仅通过服务端设置管理。
2. 从 `workbench_list_assets` 选择可用的 `character` 与 `prop`。用 `workbench_get_asset` 核对每个原件的 `asset.id` 和 `asset.revision`。分两次提交 `reference`，分别传 `role=actor`、`role=prop`，以及 `assetId`、`assetRevision`。已登记原图可按 `sha256` 复读。也可直接提供单帧透明 PNG 的 Base64 字段 `png`，不带 data URI 前缀。每次只给一种来源，不用缩略图。
3. 从每次响应**只取** `sha256`、`version`、`box`、`part` 组成绑定。矩形为原图像素坐标 `[left,top,right,bottom]`，右下边界不包含在内。修改框时设 `part=null`。不猜测不可见部件。复用结构失效时重读原图。
4. `spec` 至少包含两个绑定 `actor`、`prop` 和非空的 `intent`。按需求选 `translate`、`rotate_2d`、`hinge_swing` 或 `in_place`。其中 `translate` 支持水平 `amount` 与垂直 `amount_y`；`hinge_swing` 支持轴向 `axis`（`vertical` / `horizontal`）、自由边内缩 `tip_inset` 与同网格底面参考图 `surface_reference`（可用 `role=surface_reference` 登记）；分部物件支持 `base_on_top` 层序与刚性附件框 `attachments`；`side` 支持 `left`、`right`、`top` 或预配准原画布 `stage`；原位切换可直接绑定同网格 `terminal`，几何运动（`translate`、`rotate_2d`、`hinge_swing`）亦可附带同网格 `terminal`（其 `box` 为允许变更区域）与 `approved_new_colors` 构成“几何运动 + 局部外观变化”。参数及范围见[事件契约](../../lib/workbench/interaction-event-contract.mjs)和[舞台校验](../../Tools/SpritePipeline/sprite_pipeline/coip/event_stage.py)。
5. 用 `operation=preview` 和 `spec` 查看本机首末图。若 `valid=false`，修正重叠、越界或部件问题。首帧两块区域尚未接触可以是正常的起势。看不到作用点时保留未知。预览不调用绘图、规划或视频服务。

## 冻结、授权和中断

- 首次 `freeze` 传 `revision=0` 与有效 `spec`。保留返回的 `id`、`revision`、完整规范化 `spec`、`request.request_id`、`approval`。给用户看实际首末图、动作和站位、服务与模型、时长、预计调用数及 Token。离线模拟和归档回放标明来源。
- 取得本版明确授权后，仅一次传 `operation=submit`、原 `id`、原 `revision`、原样的完整 `spec`、顶层 `approval` 与 `authorized=true`。不要把内部 `request.approval_token` 当作顶层授权，不在聊天中贴出授权值。授权查看、修改、选用或导出均不等同于批准付费请求。
- 编辑已冻结输入时先用原 `id`、`revision` 做 `invalidate`，重新预览和冻结，更新确认。版本冲突先 `get` 核对。WorkBuddy 的 `preview_required` 表示这次尚未提交，按 `presentation` 主题处理。
- 提交断线先 `get` 原事件。已受理的 `submitted` 或 `processing` 用同一 `id`、`revision` 单独 `poll`。中断、`unknown` 或 `attention_required` 用 `recover` 核对原请求或继续本机处理。证据不足仍为未知时停止并交代缺口。失败不重试，不建替代任务，不换通道补发。

## 看图与交付

- 在 MCP 上用 `media="images"` 读取 PNG 内容块，按 `images` 中的角色与顺序解释。只查状态可用 `media="metadata"`。需要原始 JSON 时用 `media="raw"`。这些显示参数只在 MCP 层生效，不写入 `spec`。
- 要展示已保存事件，用 `workbench_present({eventId})`，值取返回的 `id`。检查 `workbench_get_frontend_context({requestId})`，仅 `displayed` 代表页面已到达。Codex、Antigravity 与 OpenCode 可按需使用宿主浏览器或提供精确链接。尊重暂停、关闭和未保存编辑。
- 完成后先看 `result.verdict`。用 `playback` 加 `id`、`media="images"`、`track="merged"` 按顺序看合体帧，末尾单列的 `terminal` 是物件终态。仅 `PASS_DUAL_TRACK` 再分别看 `actor` 和 `prop`。遇到 `FALLBACK_MERGED` 说明 `result.reasons`，交互期间只播放合体轨，结束后交接独立终态。仅拿到文字时明确说尚未目视。
- 按 `visual-review` 复核动作、交接与遮挡。分开报告 `Pre_Calibration`、`Post_L1`、`after_local_repair` 及交付审计 `kinematic_reconstruction`（若存在，核对 `delivered_source`、`visible_region_fidelity`、`occlusion_coverage` 与 `fallback_audit`；交付门禁退步时自动回退至 `after_local_repair_fallback`）。真实视频无被遮挡真值时 `recovery_accuracy` 保持 `unknown`。局修与运动学重建均须保持 `applied_to_measured_tracks=false`。未知值不补零。
- 用 `result.assetId` 定位[实际播放包](../../docs/asset-packages.md#交互事件包)。资产清单仅供核对，用户可在事件页或资产库下载。普通 Godot 安装器不接收此包。接入目标游戏见[双节点交接](../../docs/godot-delivery.md#交互事件播放包)。
