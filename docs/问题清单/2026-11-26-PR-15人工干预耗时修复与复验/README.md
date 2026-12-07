> 返回[问题清单索引](../README.md)。

# PR #15 人工干预耗时修复与复验

| 项目 | 内容 |
| --- | --- |
| 记录时间 | `2026-11-26T22:35:40-05:00` |
| 基准提交 | `66360c817df4`（工作区基于该提交） |
| 归档提交 | —（本地工作区待提交） |
| 登记问题 | — |
| 跟进问题 | `PAPER-13`、`PAPER-14` |

## 记录

对 [PR #15 耗时审查](../2026-11-26-PR-15人工干预耗时审查/README.md) 中登记的两项 RQ3 耗时缺陷完成隔离复现、代码修复、同源缺口顺带补齐与回归验证。

### 1. 问题复现确认

- **`PAPER-13`（P1）确认存在**：固定检查点就绪时间为 `t0`、`t0 + 20s` 执行 `accept_state` 后，`state_checkpoint.accepted_at` 已写入，但 `retrospective.escalation` 中 `human_checkpoint_decisions` 与 `human_interventions` 从 `0` 增至 `1`，而 `measured_wall_decisions` 与 `known_wall_seconds` 仍为 `0`。
- **`PAPER-14`（P2）确认存在**：作业在 `reviewing` 中断后经恢复进入 `awaiting_review`，`review.state == 'unknown'`，但 `review.reviewed_at` 为 `None` 且无 `open_motion_checkpoint_ready` 事件；在 `t0 + 30s` 执行人工裁决后 `human_decision.decided_at` 已写入，但导出 `measured_wall_decisions` 与 `known_wall_seconds` 仍为 `0`。

### 2. 修复内容

1. **修复 `PAPER-13`（状态确认计时与防同轮双计）**：
   - 在 [experiment.py](../../../Tools/SpritePipeline/sprite_pipeline/collaboration/experiment.py#L686-L760) 的 `_escalation_summary()` 中新增 `_safe_wall_seconds()` 与 `report_starts` 预解析，将 `stage_run.state_checkpoint` 纳入墙钟耗时计算：
     - 沿用现有 `current_protocol` 下的 `MODEL_ONLY_REVIEWER` 过滤口径；
     - 按 `state_checkpoint['token'] == rep['token']` 精准归属至对应审核轮次（历史缺 `token` 且仅单轮报告时回退索引 `0`），确保一次确认最多入账一次；缺失有效时间戳或时区不匹配时沿用缺测口径；
     - 若同一审核轮次（同 `token`）随后继续产生 `human_decision`（`accept`/`reject`），将后续裁决的计时起点顺延为 `state_checkpoint.accepted_at`，避免 `[t0, t1]` 区间被重叠双计；跨局部修复或阶段调整形成新 `token` 轮次时各自独立计时。
   - 在 [checkpoints.py](../../../Tools/SpritePipeline/sprite_pipeline/collaboration/checkpoints.py#L288-L299) 将 `state_checkpoint['accepted_at']` 统一为 `utc_now().isoformat()`，与 `reviewed_at`/`decided_at` 格式一致。
2. **修复 `PAPER-14`（中断恢复持久化计时起点）**：
   - 在 [checkpoints.py](../../../Tools/SpritePipeline/sprite_pipeline/collaboration/checkpoints.py#L16-L27) 新增 `_has_valid_timestamp()`，校验已有时间戳是否为有效 `datetime` 或可解析 ISO 字符串。
   - 在 [checkpoints.py](../../../Tools/SpritePipeline/sprite_pipeline/collaboration/checkpoints.py#L133-L147) 的 `run.state == 'reviewing'` 恢复分支中，若原 `r.review` 尚无有效 `reviewed_at`，则写入 `utc_now().isoformat()` 并触发 `current.touch('open_motion_checkpoint_ready', candidate_index=index, stage=stage, recovered=True)`；若已有有效 `reviewed_at`，原样保留且不重复追加就绪事件。重复恢复幂等，不重置时间。
   - 同步加固正常检查结束分支（[checkpoints.py](../../../Tools/SpritePipeline/sprite_pipeline/collaboration/checkpoints.py#L210-L214)）的 `reviewed_at` 校验逻辑。
3. **顺带补齐同源缺口（`adopt_stage` 就绪起点）**：
   - 在 [adjustment_delivery.py](../../../Tools/SpritePipeline/sprite_pipeline/collaboration/adjustment_delivery.py#L42-L43) 的 `adopt_stage()` 绑定新阶段报告并切入 `awaiting_review` 时同步写入 `'reviewed_at': utc_now().isoformat()`，避免采用阶段级局部修改/备选后的后续阶段确认缺少计时起点。

### 3. 隔离验证证据（未接触真实素材与付费接口）

- 新增 / 增强回归测试：
  - [test_paper_experiment.py](../../../Tools/SpritePipeline/tests/test_paper_experiment.py#L1239-L1525)：
    - `test_escalation_accounts_for_state_checkpoint_wall_time_without_double_counting`：验证隔离 `accept_state`（20s）、幂等重放不双计、同轮续接 `accept` 增量计时（20s + 30s = 50s）、历史缺 `accepted_at` 缺测口径、跨修复双轮按 `token` 独立计时（20s + 15s = 35s）及 `model_only` 过滤；
    - `test_interrupted_reviewing_recovery_records_wall_clock_start_without_resetting`：验证中断在 `reviewing` 后恢复持久化 `reviewed_at` 与 `open_motion_checkpoint_ready(recovered=True)`、重复恢复与重入均不重置起点、30s 后人工裁决准确导出 `measured_wall_decisions=1, known_wall_seconds=30.0`；
    - `test_adopt_stage_persists_reviewed_at_for_follow_up_checkpoint_decision`：验证 `accept_state`（20s）→ `local-frame-edits` 经 `adopt_stage` 写入新 `reviewed_at` → 15s 后阶段确认，导出 `measured_wall_decisions=2, known_wall_seconds=35.0`。
  - [test_open_motion_checkpoints.py](../../../Tools/SpritePipeline/tests/test_open_motion_checkpoints.py#L158-L176)：在 `test_interrupted_visual_call_does_not_repeat` 补充校验恢复后持久化 `reviewed_at`、`open_motion_checkpoint_ready` 仅发一次以及重复恢复不改写起点。
- 回归执行命令（沙箱内仅跳过需真实回环端口的 `test_archive_writeback_to_shared_document`）：
  ```sh
  PYTHONPATH=Tools/SpritePipeline Tools/SpritePipeline/.venv/bin/python -m pytest -q \
    Tools/SpritePipeline/tests/test_open_motion_checkpoints.py \
    Tools/SpritePipeline/tests/test_interactable_state_chain.py \
    Tools/SpritePipeline/tests/test_interactable_motion.py \
    Tools/SpritePipeline/tests/test_production_review.py \
    Tools/SpritePipeline/tests/test_paper_experiment.py \
    Tools/SpritePipeline/tests/test_motion_adjustments.py \
    Tools/SpritePipeline/tests/test_adjustment_attempts.py \
    -k "not test_archive_writeback_to_shared_document"
  ```
  结果：**`115 passed, 1 deselected in 32.89s`**。`PAPER-13` 与 `PAPER-14` 验证通过，均已关闭。
