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
├── B/08/coip-vidu/*/sprites.json               # 冻结上传底色记录（可选，缺失时回退至 sprite_matte([m0, m1])）
├── B/09/coip-vidu/*/sprites.json
├── B/11/coip-vidu/*/sprites.json
├── B/12/coip-vidu/*/sprites.json
├── B/14/
│   ├── lantern/   (inputs/, registered-parts/, auto-subparts/)
│   ├── crate/     (inputs/, auto-subparts/)
│   ├── high/      (inputs/, auto-subparts/)
│   ├── low/       (inputs/, auto-subparts/)
│   └── lever-push/(inputs/, auto-subparts/)
├── B/18/
│   ├── lantern-2102/dual/lantern/
│   ├── lantern-2103/dual/lantern/
│   ├── crate-2102/dual/crate/
│   └── crate-2103/dual/crate/
└── B/19/
    ├── high-2102/dual/high/
    ├── high-2103/dual/high/
    ├── low-2102/dual/low/
    └── low-2103/dual/low/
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
| `phase3_ablation_results.json` | 顶层含 `schema_version`、`summary`（13 独立视频 / 14 组配置汇总、0/112 满画幅不透明槽位核验、反例清单、三列判定汇总）与 `cases[]`（每组含 `background_provenance`、`verdicts`、`legacy`、`coip_v2`、`end_to_end_actor_flicker`、`module_c_internal_ablation`、`delivery_package_audit`）。 |
| `oracle_benchmarks.json` | 独立真值基准：（1）石质地压板 25 帧与含中段刚性附件+`surface_reference` 铰链门的遮挡真值恢复评测及 3 组对抗负对照（`shift_0_plus2px`、`deleted_handle`、`wrong_color_occluded_fill`）；（2）4 机制已知轨迹残影基准（`slow_creep`、`fast_arm_swing`、`disocclusion_reappear`、`low_contrast_boundary`）及滞留负对照（`stale_hold_negative_control`）。 |
| `representative-packages/` | 4 份实际导出的 `delivery.zip`（含 `preview.gif`、`measurements.json` 与首末锚图）：`plate-normal-entry`、`lantern-2101-auto`、`crate-2101`、`lever-push-2101`。 |
| `boards/` | 8 槽位生产对比审阅图（明确区分“实际交付双轨 / 实际交付合体降级轨 / 仅诊断候选，未交付”）。 |

### 关键字段口径说明

- **`background_provenance`**：严格区分 `upload_background`（优先来自冻结记录 `frozen_record`，其次 `recomputed_sprite_matte`）、`frame0_observed_border_rgb` 与 `frame0_background_used`。`legacy` 与 `coip_v2` 的 `bg_bleed_total_px` 均按同一逐帧 `observed_border_rgb` 计算。
- **`verdicts`**：独立报告 `archived_verdict`（历史归档记录）、`workbench_legacy_verdict`（当前 Workbench 门禁跑旧 `after_local_repair`）与 `coip_v2_verdict`，并将 `prop_mode`（`parametric` / `sam_fallback`）与 `package_verdict`（`PASS_DUAL_TRACK` / `FALLBACK_MERGED`）严格解耦。
- **`occlusion_coverage`**：真实视频无角色遮挡后真值，因此仅报告 `added_occluded_coverage_px_total`（遮挡区新增覆盖像素）并将 `recovery_accuracy` 标记为 `"unknown"`；真实准确度仅在 `oracle_benchmarks.json` 的已知遮挡真值基准中评测。
- **`end_to_end_actor_flicker` vs `module_c_internal_ablation`**：前者在同一共享静止掩码上端到端对比 `legacy after_local_repair -> coip_v2 delivered`；后者度量 Module C 内部 `instantaneous -> motion-gated` 跳色变化，并附带 `gate_rule_violation_px`（门控规则违规数）与阈值无关的几何轮廓运动带滞回命中率 `hysteresis_holds_in_silhouette_motion_px / silhouette_motion_denom_px`。
