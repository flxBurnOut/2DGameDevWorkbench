> 返回[问题清单索引](../README.md)。

# PR #15 人工干预耗时问题

| 项目 | 内容 |
| --- | --- |
| 记录时间 | `2026-11-26T21:51:12-05:00` |
| 基准提交 | `66360c817df4`（本地工作区基于该提交） |
| 归档提交 | —（本地登记） |
| 登记问题 | `PAPER-13`、`PAPER-14` |
| 跟进问题 | — |

## 问题条目

| 编号 | 影响环节 | 登记现象 | 验证方法 |
| --- | --- | --- | --- |
| PAPER-13 | RQ3 交互物状态链的人工决策耗时 | P1。状态确认计入人工干预次数，导出漏掉该次确认的耗时 | 隔离一笔间隔 20 秒的状态确认，核对导出的计时次数增加 1、累计耗时增加 20 秒 |
| PAPER-14 | RQ3 中断后恢复的检查点耗时 | P2。恢复审查缺少计时起点，后续人工裁决无法计入实测耗时 | 将作业中断在 `reviewing`，恢复后用固定时钟裁决，核对该次耗时进入导出 |

## 记录

目标分支为 `paper_vbyc`。审查差异的 Base 为 `1f2f855b27c4c716a6dcaca9b75f0967419693f4`，Head 为 `66360c817df4842df8d64ebeb009b34e881a9d4e`。当运行包含状态确认或中断恢复时，两项缺陷会减少 RQ3 导出的计时样本，并低估累计的人工决策耗时。复现步骤依据静态审查结果编写，待实测。[PR #15](https://github.com/flxBurnOut/2DGameDevWorkbench/pull/15) · [RQ3 导出登记](../2026-11-26-项目方法架构封版与升级率导出收口/README.md)

### PAPER-13（P1）状态确认漏计耗时

`accept_state` 将确认时间写入 `state_checkpoint.accepted_at` 后提前返回，没有生成 `human_decision`。`_escalation_summary()` 将该状态确认纳入 `human_checkpoint_decisions` 和 `human_interventions`，但计时循环只处理 `human_decision`。导出因此少记一笔 `measured_wall_decisions`，`known_wall_seconds` 也少加这次确认所耗的秒数。[Tools/SpritePipeline/sprite_pipeline/collaboration/experiment.py:709](https://github.com/flxBurnOut/2DGameDevWorkbench/blob/66360c817df4842df8d64ebeb009b34e881a9d4e/Tools/SpritePipeline/sprite_pipeline/collaboration/experiment.py#L709)

1. 让一条 `human_verified` 交互物状态链停在等待人工确认的状态检查点。在测试中固定检查点可确认的时间为 `t0`。
2. 在 `t0 + 20 秒` 执行 `accept_state`，确认回执写入 `state_checkpoint.accepted_at`。在这段时间内只执行这一次人工操作，再导出 `retrospective.escalation`。
3. 对比确认前后的汇总。当前实现会让两项人工决策计数各增加 1，计时样本数和累计耗时缺少对应增量。修复后 `measured_wall_decisions` 应增加 1，`known_wall_seconds` 应增加 20 秒。

可用检查点开放时间与 `accepted_at` 计算该次耗时。验收时核对一次确认只入账一次，历史记录缺少有效时间戳时沿用缺测口径，`model_only` 规则裁决沿用现有过滤规则。

### PAPER-14（P2）恢复审查缺少计时起点

作业停留在 `run.state == 'reviewing'` 时，恢复分支提前返回，未写入正常复核路径生成的 `reviewed_at`，也未发出 `open_motion_checkpoint_ready`。随后即使人工裁决写入 `human_decision.decided_at`，`_escalation_summary()` 仍找不到起点，无法将该笔决策计入实测耗时。[Tools/SpritePipeline/sprite_pipeline/collaboration/checkpoints.py:193](https://github.com/flxBurnOut/2DGameDevWorkbench/blob/66360c817df4842df8d64ebeb009b34e881a9d4e/Tools/SpritePipeline/sprite_pipeline/collaboration/checkpoints.py#L193)

1. 让一个需要人工裁决的检查点进入 `reviewing`，在写入 `reviewed_at` 或发出就绪事件之前模拟进程中断。
2. 从同一作业恢复。将检查点实际可裁决的时间固定为 `t0`，在 `t0 + 30 秒` 只执行一次人工裁决，然后导出 `retrospective.escalation`。
3. 查看裁决回执和导出。当前实现会写入 `decided_at`，计时起点仍缺失，该笔裁决被跳过。修复后 `measured_wall_decisions` 应增加 1，`known_wall_seconds` 应增加 30 秒。

可在恢复检查点时持久化其实际就绪时间。已有有效起点时应沿用原值，并验证重复恢复不会重置该时间。
