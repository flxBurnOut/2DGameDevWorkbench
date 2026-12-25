# Forge 素材包导入合同

本页是素材包格式与导入 API 的规范文档。统一清单定义在 `lib/workbench/asset-package-contract.mjs`，检查、提交与 Web 代理共用 `lib/workbench/asset-packages.mjs`。导入仅保存已有文件与源数据，不创建生成任务、不执行包内脚本。

## 1. 检查、预览与提交接口

- **上传检查**：`POST /api/workbench/assets/packages/inspect`（Bridge `/v1/assets/packages/inspect`）接收单个文件的原始二进制请求体，请求头 `x-forge-filename` 传 URI 编码文件名。多文件逐个检查、提交时可组合。
- **检查响应**：返回 `inspectionId`、`filename`、`packageHash`、`expiresAt` 与 `candidates`（含 `id`、`kind`、`label`、`status`、`metadata`、`recoverable`、`warnings`、`missing`、`requiredParameters`）。状态为 `editable`、`material`、`needs-input` 或 `incomplete`；交互物按同项目内容分组返回 `objects[{definitionId,displayName}]`；`duplicate{assetId,exact}` 仅按明确来源 ID 与规范化内容比对（包内附带的审核文字仅作来源说明）。
- **预览**：`GET /api/workbench/assets/packages/preview?inspectionId=...&candidateId=...&frame=0` 读取暂存帧并重校验 SHA-256。
- **提交入库**：`POST /api/workbench/assets/packages/commit`：

```json
{
  "commandId": "stable-client-command",
  "inspectionIds": ["inspection-32hex"],
  "selections": [
    {
      "inspectionId": "inspection-32hex",
      "candidateId": "candidate-24hex",
      "parameters": { "fps": 12, "loop": false }
    }
  ]
}
```

- `parameters` 仅填写 `requiredParameters` 要求的缺项（`fps`、`loop` 或 `definitionIds`）。缺参或含不完整项返回 `400`，不发布部分资产。
- 成功返回 `{commandId, status:"completed", assets:[{id,kind,label,reused,viewPath}], importedCount, reusedCount}`。同 `commandId` 同选择安全幂等重试，改动选择返回 `409`；`GET .../commit?commandId=...` 可找回原回执（不存在返回 `404`）。

## 2. 包格式与恢复规则

- **格式识别**：优先读根目录 `forge-assets.json`（`format=forge-asset-archive`, `version=1`），其次识别旧分类目录或独立源包；统一清单损坏时直接报错，不降级解析。所有文件的相对路径、长度与 SHA-256 均重新校验。
- **角色与物品原图**：保留原文件。
- **动画恢复**：
  - 原始帧按清单或自然序号排序，缺 `fps` / `loop` 时须补齐；
  - Godot 动画按 `sprite-pipeline-godot` 精灵表哈希与精确像素区域恢复，独立保留播放配置、锚点与角色朝向；
  - 清单的 `object_id` / `object_type` 映射为导入元数据 `objectId` / `objectType`（与旧 `character_id` 核对）；交互物动画省略 `source_facing`，对象类型或帧表示与随附引擎包不一致时拒绝关联。
- **交互物与引擎包**：校验项目及其图片、动画、音效引用，缺外部依赖时标为不完整。已知 Godot 清单为 `forge-godot-export`、`sprite-pipeline-godot` 与 `workbench-interaction-kit`（源数据决定可编辑恢复，脚本与节点原样保留；无已知清单的容器不登记为可交付 Godot 包）。PSD 仅作原始附件保存。

## 3. 安全限制、原子发布与隔离

- **体积与解压上限**：单文件上传 ≤ 768 MiB；单 ZIP 展开 ≤ 768 MiB（单项 ≤ 512 MiB，既有源格式维持 256 MiB）；嵌套深度 ≤ 3，跨层累计展开 ≤ 3 GiB、≤ 24,000 条目（不递归探索任意附件 ZIP）。
- **ZIP 安全解析**：解压前校验中央目录，拒绝越界路径、重名（含大小写与 Unicode 碰撞）、文件/目录冲突、符号链接、加密、ZIP64、分卷、重叠数据区与坏头；仅支持 STORE 与 DEFLATE，校验 CRC 与实际长度。
- **暂存与持久化**：
  - 暂存目录默认 `work/asset-package-imports`，未提交检查保留 24 小时后清理；
  - 持久目录默认 `work/imported-assets`（含 `batches/<command-sha256>/commit.json`、`assets/<id>/record.json`、`assets/<id>/files/...`、`uploads/<upload-sha256>.bin`）；
  - 跨进程提交锁经目录重命名原子写入 PID 与所有权标记，确认进程退出后自动回收遗留锁；提交通过目录重命名一次发布。
- **本机 ID 隔离**：导入资产 ID 为 `imported:<32hex>`。打开编辑副本时分配新的本机工程 ID，保留包内引用与原件；编辑新副本后，原随包 Godot 附件仍属于原导入快照。

验证入口：`npm run test:asset-packages`（覆盖混合包、真实交互物导出、损坏包、原子幂等提交与 > 50 MiB 二进制上传）。

## 交互事件包

`forge-assets.json` 中的 `kind=event` 条目包含 7 个文件。四张 PNG 分别为角色与物件的独立初末图，另有合体预览 `preview.gif`、分账 `measurements.json` 和实际播放包 `dual-track.zip`。导入时先核验外层清单的相对路径、字节数和 SHA-256，再校验内层 FileRef、轨道角色、尺寸、帧序、共享时钟、终态像素和降级原因。检查未通过时保留不完整标记，不能恢复为有效交付。

`coip-dual-track-v1` 和 `coip-dual-track-v2` 共用同一套舞台坐标规则。`stage.json` 中的 `actor_origin_start`、`actor_origin_end` 和 `actor_delta` 都必须是恰好包含两个整数的数组 `[x, y]`，单位为像素。每个轴的位移等于终点减起点。即使位移不变，起止坐标也不能带小数。请将整数写成 `7`，避免使用 `7.0` 或 `7e0`。

两种版本均按判定生成 `merged_comparator` 与 `preview.gif`（均为透明舞台）：`PASS_DUAL_TRACK` 写入实际交付双轨重合成 `F_P + F_A`（`merged_source = "recomposited_dual_tracks"`）；`FALLBACK_MERGED` 写入净化后的透明舞台合体降级轨（`merged_source = "purified_merged_fallback"`），同时保留独立终态 `P_S1`。未净化的原始观测序列可作为可选字段 `raw_observed_comparator`（`raw_observed/manifest.json`）独立随包留证，导入校验同样覆盖其全部哈希与帧序，但绝不作为默认 `preview.gif` 或降级成品。

重新导入保存可播放和可再次下载的素材。它不创建原始生产任务，也不恢复旧授权。用原机的事件 ID 可返回原始联合预览。检查结果按 `Pre_Calibration`、`Post_L1`、`after_local_repair` 分列，当前管线交付另附独立顶层字段 `kinematic_reconstruction`（记录 `delivered_source`、`package_verdict`、可见区保真度、遮挡新增覆盖 `occlusion_coverage` 及 `recovery_accuracy = "unknown"`、回退审计与信号净化溯源）；局修与运动学重建的 `applied_to_measured_tracks` 必须为 false。unknown 保留未判读含义。

### 扫掠区域

交互事件播放包的 `stage.json` 保留旧的 `sweep` 和 `sweep.png`。原观测可能含背景，甚至覆盖整张画布。新增可选的 `sweep_regions` 需要三个字段齐全。

| 字段 | 含义与用途 |
| --- | --- |
| `observed` | 值为 `"sweep"`，指向原观测。用于追溯分割噪声 |
| `clean_native` | `sweep-clean_native.png` 的文件引用。净化并配准后，全部原生时刻的前景并集，用于检查动作范围 |
| `playback` | `sweep-playback.png` 的文件引用。最终合体播放槽中所有非透明像素的并集，包含合体降级分支。可用于实播占用检查 |

三张图均为舞台尺寸的二值掩码。导入时从实播轨复算 `playback`。原生帧不全在包内，核对 `clean_native` 的来源需回到生成记录。旧包缺少整组字段时保持原有读法。上述区域均不表示碰撞体、接触判定或打断后独立终态的范围。

### v2.5 兼容字段

新导出在内层清单中同时提供以下字段。旧包缺少整组时按原判定读取。若字段只出现一部分、与判定冲突或把透明占位声明为可播，内外包检查均会拒绝。

| 字段 | 消费方式 |
| --- | --- |
| `dual_tracks_playable` | 仅双轨通过时为真。降级包的播放器只提供合体画面 |
| `actor_track_status`、`prop_track_status` | `playable` 表示独立播放。合体时有内容的层标为 `diagnostic_only`，全透明占位为 `empty_placeholder` |
| `uncertainty_semantics` | `ownership_audit_only` 用于归属审计。不能将此图从重建层扣除 |
| `terminal_requires_actor_restore` | 结束时恢复独立角色，应用一次位移，并交接 `P_S1` |

按舞台 FPS 播放，`source_indices` 与 `pts_seconds` 用于追溯原片。源索引允许非均匀分布，重复索引与时间戳须对应。角色清单中的 `gif_durations_ms` 表示各源槽分配的 GIF 毫秒数，`gif_total_duration_ms` 表示总时长，旧字段 `gif_duration_ms` 仅给出首槽时长。GIF 编码可合并相同画面，逐帧判色仍用无损 PNG。

`measurements.json` 的 `interaction_quality` 分开记录原片、候选、实交分支、四维诊断和实包尾段。该诊断在旁路运行，`legacy_gate_pass` 仅代表既有分层指标通过。未登记部件时保留轮廓代理值，未知不作成功计数。末帧和恢复待机的差值不等于独立终态文件错误。
