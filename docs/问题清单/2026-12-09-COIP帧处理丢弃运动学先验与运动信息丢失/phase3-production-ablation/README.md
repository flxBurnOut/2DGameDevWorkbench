# Phase 3 生产级配对消融与独立基准复现说明

本目录包含 COIP v2 在 **13 个独立归档视频 / 14 组评测配置**（`lantern-2101` 分别以 `registered-parts` 和 `auto-subparts` 两组 SAM 提示评测，其余 12 个视频各 1 组配置）上的生产级配对消融脚本、独立遮挡/残影基准、代表性交付包与单文件离线展示页构建脚本。

> **重要声明**：全部实验严格遵循 **0 付费 API 调用** 约束；`Pre_Calibration`、`Post_L1` 与 `after_local_repair` 均以只读方式按字节核验并保留，`applied_to_measured_tracks = false`。

## 1. 环境与依赖版本

使用仓库内 `Tools/SpritePipeline/.venv` Python 环境即可直接复现（参考 `Tools/SpritePipeline/pyproject.toml`）：

- Python: `3.13`（最低兼容 `>= 3.11`）
- 核心依赖：`Pillow`, `numpy`, `pydantic`, `fastapi`, `ffmpeg`（用于离线 `Events` 交付测试生成本地合成 mp4）
- 仓库模块：`Tools/SpritePipeline/sprite_pipeline` 与 `Tools/PixelProp/pixel_prop`

## 2. 期望的归档目录结构 (`--archive-root`)

运行消融与展示页构建脚本时，请通过 `--archive-root /path/to/COIP-all-art`（或环境变量 `COIP_ARCHIVE_ROOT`）指向冻结的 COIP 归档根目录，目录内需包含以下相对路径：

```text
<COIP_ARCHIVE_ROOT>/
├── B/14/                                       # 首批 5 原片 / 6 配置（未归档 coip-video/<token>.json）
│   ├── lantern/   (inputs/, registered-parts/, auto-subparts/)
│   ├── crate/     (inputs/, auto-subparts/)
│   ├── high/      (inputs/, auto-subparts/)
│   ├── low/       (inputs/, auto-subparts/)
│   └── lever-push/(inputs/, auto-subparts/)
├── B/18/                                       # 多种子 4 原片（未归档 coip-video/<token>.json）
│   ├── lantern-2102/dual/lantern/
│   ├── lantern-2103/dual/lantern/
│   ├── crate-2102/dual/crate/
│   └── crate-2103/dual/crate/
├── B/19/                                       # 高低门扩展 4 原片（未归档 coip-video/<token>.json）
│   ├── high-2102/dual/high/
│   ├── high-2103/dual/high/
│   ├── low-2102/dual/low/
│   └── low-2103/dual/low/
└── B/22/db/coip/events/*/*/coip-vidu/*/sprites.json  # 真实冻结底色记录（用于验证 frozen_record 优先加载链路）
```

## 3. 完整复现命令

在仓库根目录执行：

```bash
# 1) 运行 14 组生产级配对消融 + 独立遮挡/残影 Oracle 基准 + 4 份代表性交付包导出
Tools/SpritePipeline/.venv/bin/python \
  docs/问题清单/2026-12-09-COIP帧处理丢弃运动学先验与运动信息丢失/phase3-production-ablation/run_phase3_ablation.py \
  --archive-root /path/to/COIP-all-art \
  --output-dir docs/问题清单/2026-12-09-COIP帧处理丢弃运动学先验与运动信息丢失/phase3-production-ablation

# 如需干净隔离复现验证（不覆盖仓库文件）：
Tools/SpritePipeline/.venv/bin/python \
  docs/问题清单/2026-12-09-COIP帧处理丢弃运动学先验与运动信息丢失/phase3-production-ablation/run_phase3_ablation.py \
  --archive-root /path/to/COIP-all-art \
  --output-dir /tmp/coip_phase3_repro

# 2) 重建 100% 单文件离线自包含 HTML 总览页（全部 14 组互动逐帧播放器 + 图库全部 base64 内嵌，0 外部资源）
Tools/SpritePipeline/.venv/bin/python \
  docs/问题清单/2026-12-09-COIP帧处理丢弃运动学先验与运动信息丢失/phase3-production-ablation/build_showcase_html.py \
  --archive-root /path/to/COIP-all-art \
  --ablation-json docs/问题清单/2026-12-09-COIP帧处理丢弃运动学先验与运动信息丢失/phase3-production-ablation/phase3_ablation_results.json \
  --oracle-json docs/问题清单/2026-12-09-COIP帧处理丢弃运动学先验与运动信息丢失/phase3-production-ablation/oracle_benchmarks.json \
  --output-html docs/问题清单/2026-12-09-COIP帧处理丢弃运动学先验与运动信息丢失/COIP-v2-实验结果对比总览.html
```

## 4. 输出文件与字段 Schema

| 文件 / 目录 | 说明 |
| --- | --- |
| `phase3_ablation_results.json` | 顶层含 `schema_version`、`summary`（13 独立视频 / 14 组配置汇总、0/112 满画幅不透明槽位核验、反例清单、四列判定汇总、6 扇门 `door_grasp_and_handle_audit` 与 `frozen_record` 来源核验）与 `cases[]`（每组含 `background_provenance`、`verdicts`、`legacy`、`coip_v2`、`recomposited_coupling_delta`、`end_to_end_actor_flicker`、`module_c_internal_ablation`、`delivery_package_audit`；合体降级样本按 `delivery.zip` 实际回读记分，未交付双轨候选取证置于 `diagnostic_undelivered_dual_candidate`）。 |
| `oracle_benchmarks.json` | 独立真值基准：（1）分项报告石质地压板 25 帧遮挡真值恢复（`168/168`，`1.0000` IoU）与独立合成 `64×40` 铰链门（含中段刚性附件 + `surface_reference`，`1.0000` IoU），并明确区分木宝箱（仅验证静态前置门槛与 `in_place` 正常 `Events` 离线交付，二阶段运动学遮挡补全为 `未实测`）及真实归档视频（`unknown`），附 3 组对抗负对照（`shift_0_plus2px`、`deleted_handle`、`wrong_color_occluded_fill`）；（2）4 机制已知轨迹残影基准（`slow_creep`、`fast_arm_swing`、`disocclusion_reappear`、`low_contrast_boundary`），同时度量前景滞留与透明腾空区拖影指标 `transparent_ghost_px`，附滞留负对照（`stale_hold_negative_control`）与腾空区透明拖影负对照（`vacated_pixel_ghost_negative_control`）。 |
| `representative-packages/` | 4 份实际导出的 `delivery.zip`（含 `preview.gif`、`measurements.json` 与首末锚图）：`plate-normal-entry`、`lantern-2101-auto`、`crate-2101`、`lever-push-2101`。所有代表性交付包的 `measurements.json` 均保留完整 25 帧 `Pre_Calibration`、`Post_L1` 与 `after_local_repair` 测量数据及可核验归档引用（零 stub 占位字典）。 |
| `boards/` | 8 槽位生产对比审阅图（明确区分“实际交付双轨 / 实际交付合体降级轨 / 仅诊断候选，未交付”）。 |

### 关键字段口径说明

- **`verdicts`（四列独立判定，严格解耦 `prop_mode` 与 `package_verdict`）**：
  1. `archived_verdict`（`13/14`）：历史归档记录的原始交付判定。
  2. `archived_repaired_regate_verdict`（`13/14`）：用当前门禁对归档 `after_local_repair` 序列帧直接复判的结果。
  3. `workbench_legacy_rerun_verdict`（`0/14`）：从原始输入重跑 Workbench 旧路径 `split_video`（静态底色，无 COIP v2 净化与重建）的判定结果，14/14 组均输出非空 `workbench_legacy_rerun_reasons`。
  4. `coip_v2_verdict`（`13/14`）：COIP v2 完整管线输出判定；其中 `prop_mode`（`parametric` / `sam_fallback`）与 `package_verdict`（`PASS_DUAL_TRACK` / `FALLBACK_MERGED`）严格分离。
- **按实际交付分支回读记分（Delivered-Branch Scoring from `delivery.zip` Readback）**：`delivery_package_audit` 与主汇总指标均直接从实际导出的 `delivery.zip` 回读计分。对于 `FALLBACK_MERGED` 样本（如纯黑底 `lever-push-2101`），主分支直接回读合体净化交付轨（`#21 = 2.4262`、`#24 = 1.3511`、`P_S1 = 0.0000`、`slot8_prop_f24_to_p1_mae = null`，原生 `#23 = 2.3384` purified merged），未交付的双轨诊断候选单独移至 `diagnostic_undelivered_dual_candidate`，不混入已交付双轨口径。
- **诚实底色溯源（`background_provenance`）**：严格区分 `upload_background`、`frame0_observed_border_rgb` 与 `frame0_background_used`。由于 `B/14`、`B/18`、`B/19` 历史归档省略了 `coip-video/<token>.json`，14 组归档消融均诚实报告 `upload_background_source = "recomputed_sprite_matte"`；同时，`frozen_record` 优先加载链路在真实 `B/22` 冻结记录（`B/22/db/coip/events/*/*/coip-vidu/*/sprites.json`）与 `plate-normal-entry` 的 `upload.json` 上得到独立验证。`legacy` 与 `coip_v2` 的 `bg_bleed_total_px` 均按同一逐帧 `observed_border_rgb` 计算。
- **交互耦合审计（`recomposited_coupling_delta` 与 6 扇门 `door_grasp_and_handle_audit`）**：
  - `recomposited_coupling_delta` 显式输出评估状态标志：`coupling_check_executed`、`handle_coupling_evaluated` 与 `coupling_regression: bool | null`（避免把未执行检查误报为 `false`）。
  - 6 扇木门专项输出 `door_grasp_and_handle_audit`，在握持期（`#8–#10`）检验角色手部与门把手距离；当手部或把手不可观测时记 `unknown`。其中 `high-2102` 检出握持期间距退化回退（`grasp_coupling_regression` → `sam_fallback`，避免额外拉开 `10 px`，恢复原有 `5 px` 间隙；现有证据不能确认手已握住把手），同时保留 `#11+` 放手后的自然分离；`high-2103` 与 `low-2103` 保持 `parametric`（新增遮挡区覆盖 `+302 / +492 px`，合计 `+794 px`，`V_t IoU ≥ 0.986`）；`high-2101`、`low-2101`、`low-2102` 因超出运动流形触发 `out_of_manifold_motion` → `sam_fallback`。
- **独立遮挡真值与残影负对照分项口径**：
  - 遮挡恢复真值基准严格分项汇报：石质地压板 `168/168`（`1.0000` IoU）、独立合成 `64×40` 铰链门 `1.0000` IoU、木宝箱仅验证静态前置门槛与 `in_place` 正常 `Events` 离线交付（二阶段运动学遮挡补全为 `未实测`）、真实归档视频遮挡区准确度标记为 `"unknown"`（仅统计 `added_occluded_coverage_px_total`）。
  - 残影基准与端到端评估同步区分 `end_to_end_actor_flicker`（共享静止掩码下 `legacy after_local_repair -> coip_v2 delivered`）与 `module_c_internal_ablation`（Module C 内部 `instantaneous -> motion-gated` 跳色变化、`gate_rule_violation_px` 与几何轮廓运动带滞回命中率 `hysteresis_holds_in_silhouette_motion_px / silhouette_motion_denom_px`），并引入透明腾空区拖影度量 `transparent_ghost_px` 与 `vacated_pixel_ghost_negative_control` 负对照。
