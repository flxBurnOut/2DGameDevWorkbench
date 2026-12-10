"""Build 100% self-contained single-file offline HTML showcase for COIP v2 experiments.

Features:
- Zero hardcoded personal paths (uses --archive-root / COIP_ARCHIVE_ROOT and CLI flags).
- Zero external/relative URLs (every sprite strip and every gallery PNG is embedded as
  a base64 data:image/png;base64,... URI so the single HTML opens offline on any machine
  with 0 missing resources).
- Embeds all 14 configurations (13 independent videos) in the interactive canvas player
  with strict track provenance badges (Delivered Dual-Track vs Delivered Purified Merged
  Fallback vs Diagnostic Candidate Only vs Raw Unpurified Observation).
- Displays 3 verdict columns, prop_mode vs package_verdict, 0/112 opaque playable slot
  verification, native #23 + 8-slot handoff MAEs, independent held-out occlusion &
  4-regime ghosting oracle benchmarks, counterexamples, and the 4-stage Chest/Plate matrix.

Zero paid API calls.
"""
from __future__ import annotations

import argparse
import base64
import html
import io
import json
import os
import sys
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageChops

OUT_DIR = Path(__file__).resolve().parent
BATCH_DIR = OUT_DIR.parent
REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "Tools" / "SpritePipeline"))
sys.path.insert(0, str(REPO / "Tools" / "PixelProp"))

from sprite_pipeline.coip import dual_track as dual
from sprite_pipeline.coip.backends.tokenhub_video import boundary_foreground
from sprite_pipeline.coip.frame_ops import L1Budget
from sprite_pipeline.coip.kinematic_recovery import run_kinematic_recovery
from sprite_pipeline.coip.sam_bridge import VisibleLayers
from sprite_pipeline.coip.stage_ops import visible_mask


def img_to_data_uri(im: Image.Image, *, max_width: int | None = None, palette_compress: bool = False) -> str:
    work = im.convert("RGBA")
    if max_width is not None and work.width > max_width:
        ratio = max_width / work.width
        work = work.resize((max_width, max(1, int(round(work.height * ratio)))), Image.Resampling.NEAREST)
    if palette_compress:
        # Quantize RGB preview boards cleanly to keep single-file HTML fast & compact
        work = work.convert("RGB").quantize(colors=128, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
    buf = io.BytesIO()
    work.save(buf, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def pack_strip_data_uri(frames: list[Image.Image]) -> str:
    w, h = frames[0].size
    strip = Image.new("RGBA", (w * len(frames), h), (0, 0, 0, 0))
    for i, fr in enumerate(frames):
        strip.paste(fr.convert("RGBA"), (i * w, 0))
    return img_to_data_uri(strip)


def _load_layers(directory: Path, *, prefix: str = "") -> VisibleLayers:
    return VisibleLayers(
        actor=Image.open(directory / f"{prefix}actor.png").convert("RGBA"),
        prop=Image.open(directory / f"{prefix}prop.png").convert("RGBA"),
        unresolved=Image.open(directory / f"{prefix}unknown.png").convert("L"),
    )


CASE_META: dict[str, dict[str, Any]] = {
    "lantern-2101-reg": {
        "title": "港口灯柱 · lantern-2101（登记部件）",
        "kinematics": {"motion": "in_place", "amount": 0},
        "stationary_mode": "lantern-body",
        "presets": [[0, "#0 初态"], [16, "#16 点亮"], [21, "#21 槽位7"], [24, "#24 终态"]],
    },
    "lantern-2101-auto": {
        "title": "港口灯柱 · lantern-2101（自动细部）",
        "kinematics": {"motion": "in_place", "amount": 0},
        "stationary_mode": "lantern-body",
        "presets": [[0, "#0 初态"], [16, "#16 点亮"], [21, "#21 槽位7"], [24, "#24 终态"]],
    },
    "lantern-2102": {
        "title": "港口灯柱 · lantern-2102",
        "kinematics": {"motion": "in_place", "amount": 0},
        "stationary_mode": "lantern-body",
        "presets": [[0, "#0 初态"], [14, "#14 点亮"], [21, "#21 槽位7"], [24, "#24 终态"]],
    },
    "lantern-2103": {
        "title": "港口灯柱 · lantern-2103（重漂移）",
        "kinematics": {"motion": "in_place", "amount": 0},
        "stationary_mode": "lantern-body",
        "presets": [[0, "#0 初态"], [14, "#14 漂移中段"], [21, "#21 槽位7"], [24, "#24 终态"]],
    },
    "crate-2101": {
        "title": "木箱推拉 · crate-2101（含 #23 MAE 反例）",
        "kinematics": {"motion": "translate", "amount": 18, "amount_y": 0},
        "stationary_mode": "static-base",
        "presets": [[0, "#0 初态"], [10, "#10 推箱中段"], [21, "#21 槽位7"], [23, "#23 反例帧"], [24, "#24 终态"]],
    },
    "crate-2102": {
        "title": "木箱推拉 · crate-2102（闪烁未降反例）",
        "kinematics": {"motion": "translate", "amount": 18, "amount_y": 0},
        "stationary_mode": "static-base",
        "presets": [[0, "#0 初态"], [10, "#10 推箱中段"], [21, "#21 槽位7"], [24, "#24 终态"]],
    },
    "crate-2103": {
        "title": "木箱推拉 · crate-2103",
        "kinematics": {"motion": "translate", "amount": 18, "amount_y": 0},
        "stationary_mode": "static-base",
        "presets": [[0, "#0 初态"], [10, "#10 推箱中段"], [21, "#21 槽位7"], [23, "#23 终态前帧"], [24, "#24 终态"]],
    },
    "high-2101": {
        "title": "高把手木门 · high-2101（左侵 17.5px 回退）",
        "kinematics": {"motion": "hinge_swing", "pivot": [96, 105], "amount": 28, "axis": "vertical"},
        "stationary_mode": "jamb",
        "presets": [[0, "#0 初态"], [6, "#6 异常左侵"], [12, "#12 左侵峰值"], [24, "#24 终态"]],
    },
    "low-2101": {
        "title": "低把手木门 · low-2101（左侵 26.5px 回退）",
        "kinematics": {"motion": "hinge_swing", "pivot": [96, 105], "amount": 28, "axis": "vertical"},
        "stationary_mode": "jamb",
        "presets": [[0, "#0 初态"], [6, "#6 异常左侵"], [14, "#14 中段"], [24, "#24 终态"]],
    },
    "high-2102": {
        "title": "高把手木门 · high-2102（2px 门框救回）",
        "kinematics": {"motion": "hinge_swing", "pivot": [96, 105], "amount": 28, "axis": "vertical"},
        "stationary_mode": "jamb",
        "presets": [[0, "#0 初态"], [5, "#5 握把遮挡"], [10, "#10 半开 19px"], [24, "#24 终态"]],
    },
    "high-2103": {
        "title": "高把手木门 · high-2103",
        "kinematics": {"motion": "hinge_swing", "pivot": [96, 105], "amount": 28, "axis": "vertical"},
        "stationary_mode": "jamb",
        "presets": [[0, "#0 初态"], [4, "#4 握把遮挡"], [14, "#14 中断见证"], [24, "#24 终态"]],
    },
    "low-2102": {
        "title": "低把手木门 · low-2102（左侵 22.5px 回退）",
        "kinematics": {"motion": "hinge_swing", "pivot": [96, 105], "amount": 28, "axis": "vertical"},
        "stationary_mode": "jamb",
        "presets": [[0, "#0 初态"], [6, "#6 异常左侵"], [14, "#14 中段"], [24, "#24 终态"]],
    },
    "low-2103": {
        "title": "低把手木门 · low-2103",
        "kinematics": {"motion": "hinge_swing", "pivot": [96, 105], "amount": 28, "axis": "vertical"},
        "stationary_mode": "jamb",
        "presets": [[0, "#0 初态"], [5, "#5 手掌遮挡峰值"], [11, "#11 推开临界"], [24, "#24 终态"]],
    },
    "lever-push-2101": {
        "title": "红柄拉杆 · lever-push-2101（真实合体降级）",
        "kinematics": {"motion": "rotate_2d", "pivot": [39, 30], "amount": -70, "base_on_top": False},
        "stationary_mode": "static-base",
        "presets": [[0, "#0 初态"], [10, "#10 施力重叠"], [17, "#17 槽位6"], [24, "#24 终态"]],
    },
}


def build_interactive_payload(archive_root: Path, cases_data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build embedded base64 25-frame sprite strips for ALL 14 configurations."""
    interactive = []
    for row in cases_data:
        cid = row["case"]
        meta = CASE_META[cid]
        case_dir = archive_root / row["archive_relpath"]
        inp = case_dir / "inputs"
        sub_root = case_dir / row["sub_dir"]

        a0 = Image.open(inp / "actor-start.png").convert("RGBA")
        p0 = Image.open(inp / "prop-start.png").convert("RGBA")
        p1 = Image.open(inp / "prop-end.png").convert("RGBA")
        m0 = Image.open(inp / "merged-start.png").convert("RGBA")
        size = a0.size

        stat_mode = meta["stationary_mode"]
        if stat_mode == "jamb":
            stationary = Image.open(inp / "jamb.png").convert("RGBA")
        elif stat_mode == "static-base":
            sb = inp / "static-base.png"
            stationary = Image.open(sb).convert("RGBA") if sb.exists() else Image.new("RGBA", size, (0, 0, 0, 0))
        elif stat_mode == "lantern-body":
            cn = inp / "C_new-region.png"
            if cn.exists():
                stat_m = ImageChops.subtract(visible_mask(p0), Image.open(cn).convert("L"))
                stationary = Image.composite(p0, Image.new("RGBA", size, (0, 0, 0, 0)), stat_m)
            else:
                stationary = p0.copy()
        else:
            stationary = Image.new("RGBA", size, (0, 0, 0, 0))

        upload_bg = tuple(int(c) for c in row["background_provenance"]["upload_background"])
        upload_tol = int(row["background_provenance"]["upload_tolerance"])

        hd_frames, sam_a, sam_p, nat_proj, registered, old_layers = [], [], [], [], [], []
        raw_wb_fgs = []
        for i in range(25):
            hd = Image.open(inp / "native" / f"{i:03d}.png").convert("RGBA")
            sa = Image.open(sub_root / "owner-unions" / f"{i:02d}-actor.png").convert("L")
            sp = Image.open(sub_root / "owner-unions" / f"{i:02d}-prop.png").convert("L")
            hd_frames.append(hd)
            sam_a.append(sa)
            sam_p.append(sp)

            fdir = sub_root / "frames" / f"{i:02d}"
            nm = fdir / "native-measured"
            nat_proj.append(
                dual.project_visible(
                    dual.Observation(Image.open(nm / "foreground.png").convert("RGBA"), _load_layers(nm)),
                    size,
                )
            )
            m_dir = fdir / "measured"
            registered.append(
                dual.Observation(Image.open(m_dir / "foreground.png").convert("RGBA"), _load_layers(m_dir))
            )
            old_layers.append(_load_layers(fdir, prefix="after-"))

            witness = boundary_foreground(hd, upload_bg, upload_tol)
            raw_wb_fgs.append(dual.project_visible(dual.measure_visible(hd, sa, sp, witness), size).foreground)

        alignment, _ = dual.calibrate_stage(nat_proj, m0, budget=L1Budget(2, 1))
        recovery = run_kinematic_recovery(
            hd_frames,
            sam_a,
            sam_p,
            registered,
            alignment.l1_shift_xy_px,
            a0=a0,
            p0=p0,
            p1=p1,
            stationary=stationary,
            kinematics=meta["kinematics"],
            base_background=upload_bg,
            base_tolerance=upload_tol,
        )
        v2_layers = recovery["layers"]
        purified_fgs = recovery["purified_foregrounds"]
        pkg_verdict = row["coip_v2"]["package_verdict"]

        old_merged = [Image.alpha_composite(l.prop, l.actor) for l in old_layers]
        old_props = [l.prop for l in old_layers]
        old_actors = [l.actor for l in old_layers]
        v2_props = [l.prop for l in v2_layers]
        v2_actors = [l.actor for l in v2_layers]
        if pkg_verdict == "PASS_DUAL_TRACK":
            v2_playable_merged = [Image.alpha_composite(l.prop, l.actor) for l in v2_layers]
            default_mode = "dual_prop" if row["coip_v2"]["prop_mode"] == "parametric" else "dual_merged"
        else:
            v2_playable_merged = purified_fgs
            default_mode = "fallback_merged"

        interactive.append(
            {
                "id": cid,
                "video_id": row["video_id"],
                "title": meta["title"],
                "motion": row["motion"],
                "width": size[0],
                "height": size[1],
                "frames": 25,
                "package_verdict": pkg_verdict,
                "prop_mode": row["coip_v2"]["prop_mode"],
                "fallback_reason": row["coip_v2"]["fallback_audit"]["fallback_reason"],
                "merged_source": row["coip_v2"]["delivery_package_audit"]["merged_source"],
                "default_mode": default_mode,
                "presets": meta["presets"],
                "strips": {
                    "legacy_merged": pack_strip_data_uri(old_merged),
                    "legacy_prop": pack_strip_data_uri(old_props),
                    "legacy_actor": pack_strip_data_uri(old_actors),
                    "v2_playable_merged": pack_strip_data_uri(v2_playable_merged),
                    "v2_prop": pack_strip_data_uri(v2_props),
                    "v2_actor": pack_strip_data_uri(v2_actors),
                    "raw_observed": pack_strip_data_uri(raw_wb_fgs),
                    "p_s1": img_to_data_uri(p1),
                },
            }
        )
        print(f"  packed interactive strips: {cid} ({size[0]}x{size[1]}, {pkg_verdict}, {row['coip_v2']['prop_mode']})", flush=True)
    return interactive


def build_embedded_gallery() -> list[dict[str, str]]:
    """Embed ALL gallery PNGs directly as base64 data URIs (0 external/relative paths)."""
    specs = [
        ("phase3", "Phase 3 生产", "低把手木门 low-2103（8 槽位生产对比）", OUT_DIR / "boards" / "door_low-2103_v2_production.png", "实际交付双轨：parametric 模式，mean V_t IoU = 1.0000，遮挡新增覆盖 +492 px（真实视频无遮挡真值，准确度记 unknown）。"),
        ("phase3", "Phase 3 生产", "高把手木门 high-2103（8 槽位生产对比）", OUT_DIR / "boards" / "door_high-2103_v2_production.png", "实际交付双轨：parametric 模式，mean V_t IoU = 0.9860，遮挡新增覆盖 +302 px（#14 新增覆盖 +13 px）。"),
        ("phase3", "Phase 3 生产", "高把手木门 high-2102（2px 门框救回）", OUT_DIR / "boards" / "door_high-2102_v2_production.png", "实际交付双轨：修复 2px 门框铰链邻接后解锁中间展开候选，遮挡新增覆盖 +16 px，mean V_t IoU = 0.9853。"),
        ("phase3", "Phase 3 生产", "港灯 lantern-2101-auto（8 槽位净化对比）", OUT_DIR / "boards" / "lantern_2101-auto_v2_production.png", "实际交付双轨（in_place 保持观测物件序列）：统一 observed_border_rgb 渗漏 33 → 2 px，#23 MAE = 2.3476 与 Workbench 一致，0/8 满画幅不透明槽位。"),
        ("phase3", "Phase 3 生产", "木箱 crate-2101（含 #23 MAE 上升反例）", OUT_DIR / "boards" / "crate_2101_v2_production.png", "实际交付双轨：parametric 平移 +18 px，0 脱手/0 穿模；完整保留 #23 MAE 24.1040 → 26.0566 反例。"),
        ("phase3", "Phase 3 生产", "红柄拉杆 lever-push-2101（真实合体降级）", OUT_DIR / "boards" / "lever_push-2101_v2_production.png", "包判定 FALLBACK_MERGED：第 2 行为实际交付透明净化合体降级轨（0/8 不透明槽位），第 3 行物件轨明确标注“仅诊断候选，未交付”。"),
        ("phase2", "Phase 2 静态", "木宝箱 8× 静态门禁审核板（11/11 PASS）", BATCH_DIR / "phase2-static-prototypes" / "chest" / "chest_static_review.png", "仅覆盖静图前置门槛（真实视频模型与 Godot 实机未实测）：锁定底座 997 px 0 变化、0 透底缝、43 色 C_P + 8 色 C_new。"),
        ("phase2", "Phase 2 静态", "石质地压板 8× 静态门禁审核板（14/14 PASS）", BATCH_DIR / "phase2-static-prototypes" / "plate" / "plate_static_review.png", "已通过正常 Events 入口（side=stage + terminal + approved_new_colors，0 RGBA 像素差）与 25 帧合成靴底遮挡真值基准；真实视频与 Godot 实机未实测。"),
        ("exp_a", "Module A", "港灯 2101 8× 灯冠局部放大", BATCH_DIR / "phase0-offline-results" / "exp_a" / "lantern_2101_crown_8x.png", "守恒内洞扣减 + 0.25 细丝护栏清除灯冠洋红漏色。"),
        ("exp_a", "Module A", "港灯 2103 8× 重漂移灯冠放大", BATCH_DIR / "phase0-offline-results" / "exp_a" / "lantern_2103_crown_8x.png", "25/25 帧重度背景漂移下保留 1 px 铁艺并大幅压低紫块渗漏（483 → 73 px）。"),
        ("exp_a", "Module A", "红柄拉杆细杆护栏对比", BATCH_DIR / "phase0-offline-results" / "exp_a" / "lever_push_2101_compare.png", "0.25 细丝护栏保持 1–2 px 细杆完整，渗漏 8 → 0 px。"),
        ("exp_b", "Module B", "异常左侵木门 high-2101 诚实回退对比", BATCH_DIR / "phase0-offline-results" / "exp_b" / "door_high-2101_compare.png", "17.5 px 左侵触发 out_of_manifold_motion 整段诚实回退为 sam_fallback，防止强贴右开门板。"),
        ("exp_c", "Module C", "木箱 2101 行走角色运动门控去闪对比", BATCH_DIR / "phase0-offline-results" / "exp_c" / "actor_crate-2101_deflicker.png", "对比朴素滞回与运动门控窄带滞回；门控规则违规数 = 0，真实运动残影由 4 机制已知轨迹基准独立评测。"),
    ]
    gallery = []
    for cat, tag, title, path, desc in specs:
        if not path.is_file():
            continue
        im = Image.open(path)
        gallery.append(
            {
                "cat": cat,
                "tag": tag,
                "title": title,
                "desc": desc,
                "data_uri": img_to_data_uri(im, max_width=1180, palette_compress=True),
            }
        )
        print(f"  embedded gallery PNG: {path.name}", flush=True)
    return gallery


def render_html(ablation: dict[str, Any], oracle: dict[str, Any], interactive: list[dict[str, Any]], gallery: list[dict[str, str]]) -> str:
    payload = {
        "summary": ablation["summary"],
        "cases": ablation["cases"],
        "oracle": oracle,
        "interactive": interactive,
        "gallery": gallery,
    }
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>COIP v2 实验结果与独立基准对比总览（单文件离线版）</title>
<style>
:root {{
  --bg: #0c1017;
  --panel: #141a24;
  --panel-2: #1b2331;
  --border: #2a3548;
  --text: #e6edf7;
  --muted: #93a4be;
  --good: #34d399;
  --warn: #fbbf24;
  --bad: #f87171;
  --accent: #60a5fa;
  --purple: #a78bfa;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Noto Sans SC", sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.55;
}}
.wrap {{ max-width: 1440px; margin: 0 auto; padding: 24px 20px 64px; }}
h1 {{ margin: 0 0 8px; font-size: 26px; letter-spacing: -0.02em; }}
h2 {{ margin: 28px 0 12px; font-size: 19px; border-left: 3px solid var(--accent); padding-left: 10px; }}
h3 {{ margin: 16px 0 8px; font-size: 15px; color: #dbeafe; }}
.sub {{ color: var(--muted); font-size: 13px; margin: 0 0 18px; }}
.kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin-bottom: 22px; }}
.kpi {{ background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }}
.kpi .k {{ font-size: 12px; color: var(--muted); }}
.kpi .v {{ font-size: 22px; font-weight: 700; margin: 4px 0; }}
.kpi .d {{ font-size: 12px; color: var(--muted); }}
.good {{ color: var(--good); }}
.warn {{ color: var(--warn); }}
.bad {{ color: var(--bad); }}
.accent {{ color: var(--accent); }}
.card {{ background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 16px; margin-bottom: 18px; }}
.tabs {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 14px; }}
.btn {{
  background: var(--panel-2);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 6px 11px;
  font-size: 12px;
  cursor: pointer;
}}
.btn:hover {{ border-color: var(--accent); }}
.btn.active {{ background: #1d3a5f; border-color: var(--accent); color: #fff; font-weight: 600; }}
.badge {{
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  border: 1px solid transparent;
}}
.b-dual {{ background: rgba(52, 211, 153, 0.14); color: var(--good); border-color: rgba(52, 211, 153, 0.4); }}
.b-fb {{ background: rgba(251, 191, 36, 0.14); color: var(--warn); border-color: rgba(251, 191, 36, 0.4); }}
.b-diag {{ background: rgba(167, 139, 250, 0.16); color: var(--purple); border-color: rgba(167, 139, 250, 0.45); }}
.b-raw {{ background: rgba(248, 113, 113, 0.14); color: var(--bad); border-color: rgba(248, 113, 113, 0.45); }}
.player-layout {{ display: grid; grid-template-columns: 1fr 1fr 220px; gap: 14px; align-items: start; }}
@media (max-width: 1020px) {{ .player-layout {{ grid-template-columns: 1fr; }} }}
.stage-box {{ background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 12px; text-align: center; }}
.checker {{
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background-image:
    linear-gradient(45deg, #232a37 25%, transparent 25%),
    linear-gradient(-45deg, #232a37 25%, transparent 25%),
    linear-gradient(45deg, transparent 75%, #232a37 75%),
    linear-gradient(-45deg, transparent 75%, #232a37 75%);
  background-size: 16px 16px;
  background-position: 0 0, 0 8px, 8px -8px, -8px 0;
  background-color: #191f2a;
  border: 1px solid #364156;
  border-radius: 8px;
  overflow: hidden;
}}
canvas {{ image-rendering: pixelated; display: block; }}
.controls {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 12px; }}
input[type="range"] {{ flex: 1; min-width: 180px; }}
.prov-bar {{ margin: 8px 0 10px; padding: 8px 12px; border-radius: 8px; font-size: 12px; background: var(--panel-2); border: 1px solid var(--border); }}
.table-wrap {{ overflow-x: auto; }}
table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
th, td {{ border-bottom: 1px solid var(--border); padding: 7px 8px; text-align: left; vertical-align: top; white-space: nowrap; }}
th {{ background: var(--panel-2); color: #cbd5e1; position: sticky; top: 0; }}
td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
tr:hover td {{ background: rgba(96, 165, 250, 0.06); }}
.warn-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 12px; }}
.warn-item {{ background: var(--panel-2); border: 1px solid rgba(251, 191, 36, 0.35); border-radius: 10px; padding: 12px 14px; font-size: 13px; }}
.gallery-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 14px; }}
.gal-card {{ background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; cursor: pointer; }}
.gal-card img {{ width: 100%; display: block; background: #11151d; image-rendering: pixelated; }}
.gal-card .meta {{ padding: 10px 12px; font-size: 12px; }}
.gal-card .meta strong {{ display: block; font-size: 13px; margin-bottom: 4px; }}
.modal {{ display: none; position: fixed; inset: 0; background: rgba(6, 9, 14, 0.9); z-index: 99; padding: 24px; overflow: auto; text-align: center; }}
.modal.open {{ display: block; }}
.modal img {{ max-width: 96vw; max-height: 82vh; image-rendering: pixelated; border: 1px solid var(--border); border-radius: 8px; }}
.modal .cap {{ color: var(--text); margin-top: 10px; font-size: 13px; }}
.mini-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 8px; margin-top: 10px; }}
.mini {{ background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 12px; }}
.mini .mk {{ color: var(--muted); font-size: 11px; }}
.mini .mv {{ font-weight: 700; font-size: 14px; margin-top: 2px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>COIP v2 实验结果与独立基准对比总览（单文件离线版）</h1>
  <p class="sub">
    100% 单文件自包含（全部 14 组互动帧序列与全部审阅图均已 base64 内嵌，0 外部/相对资源链接） ·
    口径：<strong>13 个独立归档视频 / 14 组评测配置</strong>（<code>lantern-2101-reg</code> 与 <code>lantern-2101-auto</code> 共享同一视频，分列两组 SAM 提示） ·
    <code>applied_to_measured_tracks = false</code> · 0 付费 API 调用
  </p>

  <div class="kpi-grid" id="kpi-grid"></div>

  <h2>1. 全部 14 组配置交互式逐帧对比播放器（含轨道来源标注）</h2>
  <div class="card">
    <div class="tabs" id="case-tabs"></div>
    <div class="controls" style="margin-top:0;margin-bottom:10px;">
      <span style="font-size:12px;color:var(--muted);">右图视图模式：</span>
      <button class="btn" data-mode="dual_merged">实际交付合体 (F_P+F_A / 净化降级)</button>
      <button class="btn" data-mode="dual_prop">物件轨 F_P</button>
      <button class="btn" data-mode="dual_actor">角色轨 F_A</button>
      <button class="btn" data-mode="raw_observed">未净化原始观测（仅证据对照）</button>
      <span style="flex:1"></span>
      <span style="font-size:12px;color:var(--muted);">缩放：</span>
      <button class="btn" data-zoom="2">2×</button>
      <button class="btn active" data-zoom="3">3×</button>
      <button class="btn" data-zoom="4">4×</button>
    </div>
    <div class="prov-bar" id="prov-bar"></div>
    <div class="player-layout">
      <div class="stage-box">
        <div style="font-size:12px;color:var(--muted);margin-bottom:6px;" id="left-title">旧版 after_local_repair</div>
        <div class="checker"><canvas id="cv-left"></canvas></div>
      </div>
      <div class="stage-box">
        <div style="font-size:12px;color:var(--muted);margin-bottom:6px;" id="right-title">COIP v2 交付视图</div>
        <div class="checker"><canvas id="cv-right"></canvas></div>
      </div>
      <div class="stage-box">
        <div style="font-size:12px;color:var(--muted);margin-bottom:6px;">独立终态静图 P(S1)</div>
        <div class="checker"><canvas id="cv-ps1"></canvas></div>
        <div style="font-size:11px;color:var(--muted);margin-top:8px;" id="ps1-note"></div>
      </div>
    </div>
    <div class="controls">
      <button class="btn active" id="btn-play">暂停</button>
      <button class="btn" id="btn-prev">上一帧</button>
      <button class="btn" id="btn-next">下一帧</button>
      <input type="range" id="frame-slider" min="0" max="24" value="0" />
      <span id="frame-label" style="font-size:12px;min-width:160px;">#0 / 24（8 槽位交付帧）</span>
      <button class="btn" data-fps="4">4 FPS</button>
      <button class="btn active" data-fps="8">8 FPS</button>
      <button class="btn" data-fps="12">12 FPS</button>
    </div>
    <div class="tabs" id="preset-tabs" style="margin-top:10px;margin-bottom:0;"></div>
    <div class="mini-grid" id="case-mini-stats"></div>
  </div>

  <h2>2. 13 独立视频 / 14 组配置完整配对消融数据表（三列判定 · 统一底色溯源 · 8 槽位交接）</h2>
  <div class="card">
    <p class="sub" style="margin-bottom:10px;">
      说明：所有 14 组均以同一逐帧 <code>observed_border_rgb</code> 计分背景渗漏，上传底色优先来自冻结记录 <code>coip-vidu/*/sprites.json</code>（与 <code>sprite_matte([m0,m1])</code> 14/14 完全一致）。真实视频无被遮挡真值，因此 <code>occlusion_coverage</code> 仅记新增覆盖像素，<code>recovery_accuracy = unknown</code>。
    </p>
    <div class="table-wrap">
      <table id="ablation-table"></table>
    </div>
  </div>

  <h2>3. 反例、未改善项与方法边界（完整保留）</h2>
  <div class="warn-grid" id="counterexamples-grid"></div>

  <h2>4. 独立真值基准（Held-Out Occlusion Oracle 与 4 机制已知轨迹残影基准）</h2>
  <div class="card">
    <h3>4.1 已知遮挡真值基准 + 3 项对抗负对照（证明指标不自圆其说）</h3>
    <div class="table-wrap"><table id="occ-oracle-table"></table></div>
    <h3>4.2 4 机制已知轨迹残影基准 + 滞留负对照（独立于 Oklab 阈值门控）</h3>
    <div class="table-wrap"><table id="ghost-oracle-table"></table></div>
  </div>

  <h2>5. 木宝箱与石质地压板 4 阶段验证状态矩阵</h2>
  <div class="card">
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>原型</th>
            <th>阶段 1：静图前置门槛</th>
            <th>阶段 2：合成遮挡离线测试 / 正常 Events 入口</th>
            <th>阶段 3：真实云端视频模型推理</th>
            <th>阶段 4：Godot 实机房间验收</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td><strong>木宝箱（Chest）</strong></td>
            <td><span class="badge b-dual">已通过（11/11 PASS_STATIC_ALL）</span><br/>锚定底座 997 px 0 变化，0 透底缝，43 色 C_P + 8 色 C_new</td>
            <td><span class="badge b-dual">已通过（铰链附件 + surface_reference 中段验证）</span><br/>见第 4.1 节中段刚性附件与 3 项对抗负对照</td>
            <td><span class="badge b-fb">未实测</span><br/>受 0 付费 API 约束，未提交云端视频</td>
            <td><span class="badge b-fb">未实测</span><br/>待真实视频生成后接入实机</td>
          </tr>
          <tr>
            <td><strong>石质地压板（Stone Pressure Plate）</strong></td>
            <td><span class="badge b-dual">已通过（14/14 PASS_STATIC_ALL）</span><br/>2D 正交侧视、下沉 3 px、接触 1.0 px、0 重叠、34 符文像素 / 3 获准色</td>
            <td><span class="badge b-dual">已通过（正常 Events 入口 0 RGBA 差 + 25 帧真值 168/168）</span><br/><code>side=stage</code> + <code>terminal</code> + <code>approved_new_colors</code>，通过漏亮/越界改色/擅改底座拦截，已导出 <code>plate-normal-entry/delivery.zip</code></td>
            <td><span class="badge b-fb">未实测</span><br/>受 0 付费 API 约束，未提交云端视频</td>
            <td><span class="badge b-fb">未实测</span><br/>待真实视频生成后接入实机</td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>

  <h2>6. 内嵌审阅图库（100% Base64，点击放大）</h2>
  <div class="card">
    <div class="tabs" id="gallery-tabs"></div>
    <div class="gallery-grid" id="gallery-grid"></div>
  </div>
</div>

<div class="modal" id="img-modal">
  <img id="modal-img" alt="放大预览" />
  <div class="cap" id="modal-cap"></div>
  <div style="margin-top:12px;"><button class="btn" id="modal-close">关闭预览 (ESC)</button></div>
</div>

<script>
const DATA = {data_json};
const EXPORT_SLOTS = new Set([0, 3, 7, 10, 14, 17, 21, 24]);

function pct(v) {{ return (v * 100).toFixed(2) + "%"; }}
function esc(s) {{ return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }}

// 1. KPI cards
(function renderKpis() {{
  const s = DATA.summary;
  const kpis = [
    {{
      k: "评测规模（严格去重计数）",
      v: `${{s.independent_videos}} 独立视频 / ${{s.evaluated_configurations}} 组配置`,
      cls: "accent",
      d: "lantern-2101 拆列 registered-parts 与 auto-subparts 两组"
    }},
    {{
      k: "可播放槽位满画幅不透明数（14×8）",
      v: `${{s.legacy_raw_observed_full_frame_opaque_slots_total}}/112 → ${{s.playable_full_frame_opaque_slots_total}}/112`,
      cls: "good",
      d: "14/14 交付包 preview.gif 透明底（transparency=255, 角点 alpha=0）"
    }},
    {{
      k: "包级判定 vs 物件模式（严格解耦）",
      v: `${{s.verdict_counts.coip_v2_pass_dual_track}} 双轨 / ${{s.verdict_counts.coip_v2_fallback_merged}} 降级`,
      cls: "good",
      d: `物件模式：${{s.verdict_counts.prop_mode_parametric}} parametric / ${{s.verdict_counts.prop_mode_sam_fallback}} sam_fallback`
    }},
    {{
      k: "独立真值基准与反例留存",
      v: "Oracle 100% + 4 负对照检出",
      cls: "warn",
      d: `保留反例：#23 MAE 升高 (${{s.counterexamples_and_unimproved.native_23_seam_mae_increased.join(", ") || "无"}})，左侵回退 3 门`
    }},
  ];
  document.getElementById("kpi-grid").innerHTML = kpis.map(x => `
    <div class="kpi">
      <div class="k">${{esc(x.k)}}</div>
      <div class="v ${{x.cls}}">${{esc(x.v)}}</div>
      <div class="d">${{esc(x.d)}}</div>
    </div>
  `).join("");
}})();

// 2. Interactive 14-config player
const byCase = Object.fromEntries(DATA.cases.map(c => [c.case, c]));
const imgCache = {{}};
let curIdx = 0;
let curFrame = 0;
let curMode = "dual_merged";
let curZoom = 3;
let curFps = 8;
let playing = true;
let timer = null;

function loadImg(uri, cb) {{
  if (imgCache[uri] && imgCache[uri].complete) {{ cb(imgCache[uri]); return; }}
  const im = new Image();
  im.onload = () => cb(im);
  im.src = uri;
  imgCache[uri] = im;
}}

function drawSlice(canvasId, uri, frame, w, h, zoom, singleFrame = false) {{
  const cv = document.getElementById(canvasId);
  cv.width = w * zoom;
  cv.height = h * zoom;
  const ctx = cv.getContext("2d");
  ctx.imageSmoothingEnabled = false;
  ctx.clearRect(0, 0, cv.width, cv.height);
  loadImg(uri, (im) => {{
    ctx.imageSmoothingEnabled = false;
    ctx.clearRect(0, 0, cv.width, cv.height);
    if (singleFrame) ctx.drawImage(im, 0, 0, w, h, 0, 0, cv.width, cv.height);
    else ctx.drawImage(im, frame * w, 0, w, h, 0, 0, cv.width, cv.height);
  }});
}}

function renderPlayer() {{
  const item = DATA.interactive[curIdx];
  const row = byCase[item.id];
  const isFallback = item.package_verdict === "FALLBACK_MERGED";

  let leftUri = item.strips.legacy_merged;
  let rightUri = item.strips.v2_playable_merged;
  let leftLbl = "旧版 after_local_repair（合体）";
  let rightLbl = "";
  let provHtml = "";

  if (curMode === "dual_merged") {{
    leftUri = item.strips.legacy_merged;
    rightUri = item.strips.v2_playable_merged;
    if (isFallback) {{
      rightLbl = "COIP v2 实际交付：净化透明合体降级轨";
      provHtml = `<span class="badge b-fb">实际交付合体降级轨 (Delivered Purified Merged Fallback)</span> 包判定为 <code>FALLBACK_MERGED</code>（原因：${{esc(row.coip_v2.reasons.join(" "))}}）。播放透明舞台净化合体轨，结束后交接右侧独立终态 <code>P(S1)</code>。`;
    }} else {{
      rightLbl = "COIP v2 实际交付：双轨重合成 (F_P + F_A)";
      provHtml = `<span class="badge b-dual">实际交付双轨 (Delivered Dual-Track: F_P + F_A)</span> 包判定 <code>PASS_DUAL_TRACK</code> · 物件模式 <code>${{esc(item.prop_mode)}}</code>${{item.fallback_reason ? `（${{esc(item.fallback_reason)}}）` : ""}} · 导出 <code>merged_comparator / preview.gif</code> 与此视图一致。`;
    }}
  }} else if (curMode === "dual_prop") {{
    leftUri = item.strips.legacy_prop;
    rightUri = item.strips.v2_prop;
    leftLbl = "旧版 after_local_repair（物件轨）";
    if (isFallback) {{
      rightLbl = "COIP v2 物件轨（仅诊断候选，未作为双轨交付）";
      provHtml = `<span class="badge b-diag">仅诊断候选，未交付 (Diagnostic Candidate Only)</span> 该样本包判定为 <code>FALLBACK_MERGED</code>，此物件轨仅用于定位失败根因（拉杆物件 IoU 已达 1.0000，降级因角色黑描边与纯黑底撞色），<strong>不作为双轨交付</strong>。`;
    }} else {{
      rightLbl = `COIP v2 实际交付物件轨 F_P（${{item.prop_mode}}）`;
      provHtml = `<span class="badge b-dual">实际交付双轨 · 物件轨 F_P</span> 物件模式 <code>${{esc(item.prop_mode)}}</code>；真实视频无遮挡真值，遮挡区仅报告新增覆盖 <code>+${{row.coip_v2.occlusion_coverage.added_occluded_coverage_px_total}} px</code>（<code>recovery_accuracy = unknown</code>）。`;
    }}
  }} else if (curMode === "dual_actor") {{
    leftUri = item.strips.legacy_actor;
    rightUri = item.strips.v2_actor;
    leftLbl = "旧版 after_local_repair（角色轨）";
    if (isFallback) {{
      rightLbl = "COIP v2 角色轨（仅诊断候选，未作为双轨交付）";
      provHtml = `<span class="badge b-diag">仅诊断候选，未交付 (Diagnostic Candidate Only)</span> 角色端点轮廓 IoU 低于 88%，导致整包降级为 <code>FALLBACK_MERGED</code>。`;
    }} else {{
      rightLbl = "COIP v2 实际交付角色轨 F_A";
      provHtml = `<span class="badge b-dual">实际交付双轨 · 角色轨 F_A</span> 量化前串色率 <code>${{pct(row.coip_v2.actor_cross_entity_pre_quant.cross_entity_rate)}}</code> · 端到端角色闪烁 <code>${{pct(row.coip_v2.end_to_end_actor_flicker.legacy_flicker_rate)}} → ${{pct(row.coip_v2.end_to_end_actor_flicker.delivered_flicker_rate)}}</code>（共享静止分母 ${{row.coip_v2.end_to_end_actor_flicker.shared_static_denom_px}} px）。`;
    }}
  }} else {{
    leftUri = item.strips.legacy_merged;
    rightUri = item.strips.raw_observed;
    leftLbl = "旧版 after_local_repair（合体）";
    rightLbl = "未净化原始观测（Workbench 静态底色直抠，非交付成品）";
    provHtml = `<span class="badge b-raw">未净化原始观测 · 仅供证据对照（非交付成品）</span> 展示旧版 <code>split_video</code> 用静态上传底色 <code>[${{row.background_provenance.upload_background.join(",")}}]</code> 直抠漂移背景的原始观测（满画幅不透明槽位：${{row.legacy.raw_observed_opaque_slots}}/8）。现行交付包将其独立存档于 <code>raw_observed_comparator</code>，绝不作为默认 <code>preview.gif</code>。`;
  }}

  document.getElementById("left-title").textContent = leftLbl;
  document.getElementById("right-title").textContent = rightLbl;
  document.getElementById("prov-bar").innerHTML = provHtml;

  drawSlice("cv-left", leftUri, curFrame, item.width, item.height, curZoom);
  drawSlice("cv-right", rightUri, curFrame, item.width, item.height, curZoom);
  drawSlice("cv-ps1", item.strips.p_s1, 0, item.width, item.height, Math.min(curZoom, 2), true);
  document.getElementById("ps1-note").textContent = `${{item.width}}×${{item.height}} px · 交接终态 P(S1)`;

  document.getElementById("frame-slider").value = curFrame;
  document.getElementById("frame-label").textContent = `#${{curFrame}} / 24` + (EXPORT_SLOTS.has(curFrame) ? " · ★ 8 槽位交付帧" : " · 原生中间帧");

  const l = row.legacy, v = row.coip_v2, bp = row.background_provenance, e2e = v.end_to_end_actor_flicker, mc = v.module_c_internal_ablation;
  document.getElementById("case-mini-stats").innerHTML = `
    <div class="mini"><div class="mk">上传底色 / #0 观测底色</div><div class="mv">[${{bp.upload_background.join(",")}}] / [${{(bp.frame0_observed_border_rgb||[]).join(",")}}]</div></div>
    <div class="mini"><div class="mk">满画幅不透明槽位（旧→新）</div><div class="mv good">${{l.raw_observed_opaque_slots}}/8 → ${{v.delivery_package_audit.playable_full_frame_opaque_slots}}/8</div></div>
    <div class="mini"><div class="mk">统一逐帧背景渗漏（旧→新）</div><div class="mv">${{l.bg_bleed_total_px}} → ${{v.bg_bleed_total_px}} px</div></div>
    <div class="mini"><div class="mk">原生 #23 诊断 MAE（旧→新）</div><div class="mv ${{v.native_23_seam_mae > l.native_23_seam_mae ? "bad" : "good"}}">${{l.native_23_seam_mae.toFixed(4)}} → ${{v.native_23_seam_mae.toFixed(4)}}</div></div>
    <div class="mini"><div class="mk">实际 8 槽位交接 #21 / #24→m1</div><div class="mv">${{v.exported_8slot_handoff.slot7_f21_to_m1_mae.toFixed(4)}} / ${{v.exported_8slot_handoff.slot8_f24_to_m1_mae.toFixed(4)}}</div></div>
    <div class="mini"><div class="mk">遮挡新增覆盖（准确度 unknown）</div><div class="mv">+${{v.occlusion_coverage.added_occluded_coverage_px_total}} px</div></div>
    <div class="mini"><div class="mk">端到端角色闪烁（共享分母）</div><div class="mv ${{e2e.improved ? "good" : "warn"}}">${{pct(e2e.legacy_flicker_rate)}} → ${{pct(e2e.delivered_flicker_rate)}}</div></div>
    <div class="mini"><div class="mk">门控违规 / 轮廓运动带滞回</div><div class="mv">${{mc.gate_rule_violation_px}} px / ${{mc.hysteresis_holds_in_silhouette_motion_px}}/${{mc.silhouette_motion_denom_px}}</div></div>
  `;
}}

function selectCase(idx) {{
  curIdx = idx;
  curFrame = 0;
  const item = DATA.interactive[curIdx];
  curMode = item.package_verdict === "FALLBACK_MERGED" ? "dual_merged" : (item.default_mode === "dual_prop" ? "dual_prop" : "dual_merged");
  document.querySelectorAll("#case-tabs .btn").forEach((b, i) => b.classList.toggle("active", i === idx));
  document.querySelectorAll("[data-mode]").forEach(b => b.classList.toggle("active", b.dataset.mode === curMode));
  document.getElementById("preset-tabs").innerHTML = item.presets.map(([f, lbl]) => `<button class="btn" data-jump="${{f}}">${{esc(lbl)}}</button>`).join("");
  document.querySelectorAll("[data-jump]").forEach(b => b.addEventListener("click", () => {{
    playing = false; updatePlayBtn(); curFrame = Number(b.dataset.jump); renderPlayer();
  }}));
  renderPlayer();
}}

function updatePlayBtn() {{
  const b = document.getElementById("btn-play");
  b.textContent = playing ? "暂停" : "播放";
  b.classList.toggle("active", playing);
  if (timer) clearInterval(timer);
  if (playing) timer = setInterval(() => {{ curFrame = (curFrame + 1) % 25; renderPlayer(); }}, 1000 / curFps);
}}

document.getElementById("case-tabs").innerHTML = DATA.interactive.map((it, i) =>
  `<button class="btn" data-case-idx="${{i}}">${{esc(it.id)}}${{it.package_verdict === "FALLBACK_MERGED" ? " [降级]" : ""}}</button>`
).join("");
document.querySelectorAll("[data-case-idx]").forEach(b => b.addEventListener("click", () => selectCase(Number(b.dataset.caseIdx))));
document.querySelectorAll("[data-mode]").forEach(b => b.addEventListener("click", () => {{
  curMode = b.dataset.mode;
  document.querySelectorAll("[data-mode]").forEach(x => x.classList.toggle("active", x === b));
  renderPlayer();
}}));
document.querySelectorAll("[data-zoom]").forEach(b => b.addEventListener("click", () => {{
  curZoom = Number(b.dataset.zoom);
  document.querySelectorAll("[data-zoom]").forEach(x => x.classList.toggle("active", x === b));
  renderPlayer();
}}));
document.querySelectorAll("[data-fps]").forEach(b => b.addEventListener("click", () => {{
  curFps = Number(b.dataset.fps);
  document.querySelectorAll("[data-fps]").forEach(x => x.classList.toggle("active", x === b));
  updatePlayBtn();
}}));
document.getElementById("btn-play").addEventListener("click", () => {{ playing = !playing; updatePlayBtn(); }});
document.getElementById("btn-prev").addEventListener("click", () => {{ playing = false; updatePlayBtn(); curFrame = (curFrame + 24) % 25; renderPlayer(); }});
document.getElementById("btn-next").addEventListener("click", () => {{ playing = false; updatePlayBtn(); curFrame = (curFrame + 1) % 25; renderPlayer(); }});
document.getElementById("frame-slider").addEventListener("input", (e) => {{ playing = false; updatePlayBtn(); curFrame = Number(e.target.value); renderPlayer(); }});

selectCase(0);
updatePlayBtn();

// 3. Full 14-configuration table
(function renderTable() {{
  const headers = [
    "配置名 (视频ID)", "运动原语", "历史归档 / 旧WB / v2包判定", "物件模式 (原因)",
    "上传底色溯源", "不透明槽位 旧→新", "统一渗漏 旧→新", "原生#23 MAE 旧→新",
    "8槽交接 #21/#24→m1 / P_S1", "mean V_t IoU", "遮挡新增覆盖 (准确度)",
    "量化前串色", "端到端闪烁 旧→新 (分母)", "MC内部闪烁 (违规/轮廓运动带)"
  ];
  const rowsHtml = DATA.cases.map(r => {{
    const l = r.legacy, v = r.coip_v2, bp = r.background_provenance, e2e = v.end_to_end_actor_flicker, mc = v.module_c_internal_ablation;
    const vd = r.verdicts;
    const shortV = x => x === "PASS_DUAL_TRACK" ? "双轨" : "降级";
    const maeCls = v.native_23_seam_mae > l.native_23_seam_mae ? "bad" : "good";
    const e2eCls = e2e.improved ? "good" : "warn";
    return `<tr>
      <td><strong>${{esc(r.case)}}</strong><br/><span style="color:var(--muted)">${{esc(r.video_id)}}</span></td>
      <td><code>${{esc(r.motion)}}</code></td>
      <td>${{shortV(vd.archived_verdict)}} / ${{shortV(vd.workbench_legacy_verdict)}} / <strong class="${{vd.coip_v2_verdict === "PASS_DUAL_TRACK" ? "good" : "warn"}}">${{shortV(vd.coip_v2_verdict)}}</strong></td>
      <td><code>${{esc(vd.prop_mode)}}</code>${{v.fallback_audit.fallback_reason ? `<br/><span style="color:var(--muted)">${{esc(v.fallback_audit.fallback_reason)}}</span>` : ""}}</td>
      <td>[${{bp.upload_background.join(",")}}]/${{bp.upload_tolerance}}<br/><span style="color:var(--muted)">${{esc(bp.upload_background_source)}}</span></td>
      <td class="num">${{l.raw_observed_opaque_slots}} → <strong class="good">${{v.delivery_package_audit.playable_full_frame_opaque_slots}}</strong> /8</td>
      <td class="num">${{l.bg_bleed_total_px}} → ${{v.bg_bleed_total_px}}</td>
      <td class="num ${{maeCls}}">${{l.native_23_seam_mae.toFixed(4)}} → ${{v.native_23_seam_mae.toFixed(4)}}</td>
      <td class="num">${{v.exported_8slot_handoff.slot7_f21_to_m1_mae.toFixed(3)}} / ${{v.exported_8slot_handoff.slot8_f24_to_m1_mae.toFixed(3)}} / ${{v.exported_8slot_handoff.slot8_prop_f24_to_p1_mae.toFixed(3)}}</td>
      <td class="num">${{v.visible_region_fidelity.mean_vt_iou.toFixed(4)}}</td>
      <td class="num">+${{v.occlusion_coverage.added_occluded_coverage_px_total}} px<br/><span style="color:var(--muted)">unknown</span></td>
      <td class="num">${{pct(v.actor_cross_entity_pre_quant.cross_entity_rate)}}</td>
      <td class="num ${{e2eCls}}">${{pct(e2e.legacy_flicker_rate)}} → ${{pct(e2e.delivered_flicker_rate)}}<br/><span style="color:var(--muted)">(${{e2e.legacy_flips}}→${{e2e.delivered_flips}} / ${{e2e.shared_static_denom_px}})</span></td>
      <td class="num">${{pct(mc.static_flicker_rate_before)}} → ${{pct(mc.static_flicker_rate_after)}}<br/><span style="color:var(--muted)">viol=${{mc.gate_rule_violation_px}}, band=${{mc.hysteresis_holds_in_silhouette_motion_px}}/${{mc.silhouette_motion_denom_px}}</span></td>
    </tr>`;
  }}).join("");
  document.getElementById("ablation-table").innerHTML = `<thead><tr>${{headers.map(h => `<th>${{esc(h)}}</th>`).join("")}}</tr></thead><tbody>${{rowsHtml}}</tbody>`;
}})();

// 4. Counterexamples panel
(function renderCounterexamples() {{
  const c1 = byCase["crate-2101"];
  const c2 = byCase["crate-2102"];
  const lv = byCase["lever-push-2101"];
  const lowC = DATA.oracle.known_trajectory_ghosting.regimes.low_contrast_boundary.motion_gated;
  const items = [
    {{
      t: "反例 1：crate-2101 原生 #23 诊断 MAE 升高",
      b: `原生 #23 MAE 从 <strong>${{c1.legacy.native_23_seam_mae.toFixed(4)}}</strong> 升至 <strong class="bad">${{c1.coip_v2.native_23_seam_mae.toFixed(4)}}</strong>（实际 8 槽位 #24→m1 为 ${{c1.coip_v2.exported_8slot_handoff.slot8_f24_to_m1_mae.toFixed(4)}}）。因第 #23 帧视频里箱体与角色仍滞后于 m1，严格刚体渲染不吸收非刚体像素偏移，且完整保留不粉饰。`
    }},
    {{
      t: "反例 2：未改善闪烁样本（crate-2102 等）",
      b: `<code>crate-2102</code> 的 Module C 内部闪烁为 ${{pct(c2.coip_v2.module_c_internal_ablation.static_flicker_rate_before)}} → ${{pct(c2.coip_v2.module_c_internal_ablation.static_flicker_rate_after)}}（静止像素本已接近 0 跳色），端到端角色闪烁未降清单：<code>${{DATA.summary.counterexamples_and_unimproved.end_to_end_actor_flicker_not_improved.join(", ") || "无"}}</code>。`
    }},
    {{
      t: "反例 3：lever-push-2101 维持 FALLBACK_MERGED",
      b: `虽然 RotSprite 4× 重建将物件起止 IoU 推至 1.0000、背景渗漏 8→0 px，但因原上传纯黑底色 <code>[0,0,0]</code> 撞角色黑描边，角色端点 IoU 仅 <code>${{lv.coip_v2.start_endpoint_iou[0]}} / ${{lv.coip_v2.end_endpoint_iou[0]}}</code>（&lt; 0.88），包判定诚实维持 <code>FALLBACK_MERGED</code>，交付透明净化合体轨 + <code>P(S1)</code>。`
    }},
    {{
      t: "反例 4：3 条左侵木门整段诚实回退",
      b: `<code>high-2101</code>（18 帧越界）、<code>low-2101</code>（4 帧越界）、<code>low-2102</code>（6 帧越界）因视频违背右开门物理向左侵入 17.5–26.5 px，整段回退为 <code>sam_fallback</code>，遮挡新增覆盖为 0 px。另注：归档 M4 木门未登记附件框与 <code>surface_reference</code>（<code>attachments_applied_in_midframes = []</code>）。`
    }},
    {{
      t: "边界 5：低对比度边界（Oklab &lt; 0.045）残影边界",
      b: `在已知轨迹 4 机制基准中，故意探测 <code>Oklab = ${{DATA.oracle.known_trajectory_ghosting.low_contrast_pair_oklab}} &lt; 0.045</code> 的低对比度暗影移动边界，测得 <code>stale_color_lag_px = ${{lowC.stale_color_lag_px}} / ${{lowC.moving_denom_px}}</code>。因此<strong>严禁宣称“全场景完全零拖影”</strong>，真实视频仅称“门控规则违规数为 0”。`
    }},
  ];
  document.getElementById("counterexamples-grid").innerHTML = items.map(x => `<div class="warn-item"><strong>${{esc(x.t)}}</strong><div style="margin-top:6px;color:#cbd5e1;">${{x.b}}</div></div>`).join("");
}})();

// 5. Oracle benchmark tables
(function renderOracles() {{
  const ho = DATA.oracle.heldout_occlusion;
  const pl = ho.stone_pressure_plate_25f;
  const dr = ho.hinged_door_with_midframe_attachment;
  const adv = dr.adversarial_negative_controls;
  const occRows = [
    ["石质地压板 25 帧（靴底遮挡）", pl.mode, "—", pl.oracle],
    ["铰链门中段刚性把手 + surface_reference", dr.mode, dr.attachments_applied_in_midframes.join(",") + " / ref=true", dr.oracle],
    ["对抗负对照 A：预测偏移 (0, +2px)", "negative_control", "应检出漏填+误填+质心偏", adv.shift_0_plus2px],
    ["对抗负对照 B：删除刚性把手", "negative_control", "应检出缺失把手帧", adv.deleted_handle],
    ["对抗负对照 C：遮挡区填错颜色", "negative_control", "应检出高纹理 MAE", adv.wrong_color_occluded_fill],
  ];
  document.getElementById("occ-oracle-table").innerHTML = `
    <thead><tr>
      <th>评测项</th><th>类型</th><th>附件 / 预期</th>
      <th class="num">遮挡真值 px</th><th class="num">漏填 missed</th><th class="num">误填 false_fill</th>
      <th class="num">遮挡 IoU</th><th class="num">遮挡纹理 MAE</th><th class="num">未遮挡篡改</th>
      <th class="num">缺失把手帧</th><th class="num">把手质心误差 px</th>
    </tr></thead>
    <tbody>${{occRows.map(([name, mode, note, o]) => `<tr>
      <td><strong>${{esc(name)}}</strong></td><td><code>${{esc(mode)}}</code></td><td>${{esc(note)}}</td>
      <td class="num">${{o.occluded_gt_px}}</td>
      <td class="num ${{o.occluded_missed_px > 0 ? "bad" : "good"}}">${{o.occluded_missed_px}}</td>
      <td class="num ${{o.occluded_false_fill_px > 0 ? "bad" : "good"}}">${{o.occluded_false_fill_px}}</td>
      <td class="num">${{o.occluded_iou.toFixed(4)}}</td>
      <td class="num">${{o.occluded_texture_mae == null ? "—" : o.occluded_texture_mae.toFixed(2)}}</td>
      <td class="num">${{o.unoccluded_tamper_px}}</td>
      <td class="num ${{o.missing_handle_frames > 0 ? "bad" : "good"}}">${{o.missing_handle_frames}} / ${{o.evaluated_handle_frames}}</td>
      <td class="num">${{o.mean_handle_centroid_error_px == null ? "—" : o.mean_handle_centroid_error_px.toFixed(2)}}</td>
    </tr>`).join("")}}</tbody>`;

  const gh = DATA.oracle.known_trajectory_ghosting;
  const gRows = [
    ["1. 慢速爬行 slow_creep（1px/帧 + 静止抖动）", gh.regimes.slow_creep.instantaneous, gh.regimes.slow_creep.motion_gated],
    ["2. 快速摆臂 fast_arm_swing（3px/帧）", gh.regimes.fast_arm_swing.instantaneous, gh.regimes.fast_arm_swing.motion_gated],
    ["3. 遮挡重现 disocclusion_reappear", gh.regimes.disocclusion_reappear.instantaneous, gh.regimes.disocclusion_reappear.motion_gated],
    [`4. 低对比度边界 low_contrast（Oklab=${{gh.low_contrast_pair_oklab}}）`, gh.regimes.low_contrast_boundary.instantaneous, gh.regimes.low_contrast_boundary.motion_gated],
  ];
  const nc = gh.stale_hold_negative_control;
  document.getElementById("ghost-oracle-table").innerHTML = `
    <thead><tr>
      <th>运动机制</th><th class="num">已知运动像素分母</th>
      <th class="num">瞬时滞留 lag px</th><th class="num">运动门控滞留 lag px</th><th class="num">滞留率</th>
      <th class="num">已知静止闪烁（瞬时→门控）</th>
    </tr></thead>
    <tbody>
      ${{gRows.map(([name, inst, mg]) => `<tr>
        <td><strong>${{esc(name)}}</strong></td>
        <td class="num">${{mg.moving_denom_px}}</td>
        <td class="num">${{inst.stale_color_lag_px}}</td>
        <td class="num ${{mg.stale_color_lag_px > 0 ? "warn" : "good"}}">${{mg.stale_color_lag_px}}</td>
        <td class="num">${{pct(mg.stale_color_lag_rate)}}</td>
        <td class="num">${{inst.static_flicker_px}} → ${{mg.static_flicker_px}} / ${{mg.static_denom_px}}</td>
      </tr>`).join("")}}
      <tr>
        <td><strong>对抗负对照：故意滞留 1 帧（stale_hold_negative_control）</strong></td>
        <td class="num">${{nc.moving_denom_px}}</td>
        <td class="num">—</td>
        <td class="num bad">${{nc.stale_color_lag_px}} (成功检出)</td>
        <td class="num bad">${{pct(nc.stale_color_lag_rate)}}</td>
        <td class="num">${{nc.static_flicker_px}} / ${{nc.static_denom_px}}</td>
      </tr>
    </tbody>`;
}})();

// 6. Embedded gallery + lightbox
let galCat = "all";
const cats = [["all", "全部"], ["phase3", "Phase 3 生产"], ["phase2", "Phase 2 静态"], ["exp_a", "Module A"], ["exp_b", "Module B"], ["exp_c", "Module C"]];
function renderGallery() {{
  document.getElementById("gallery-tabs").innerHTML = cats.map(([k, l]) =>
    `<button class="btn ${{galCat === k ? "active" : ""}}" data-gal="${{k}}">${{esc(l)}}</button>`
  ).join("");
  document.querySelectorAll("[data-gal]").forEach(b => b.addEventListener("click", () => {{ galCat = b.dataset.gal; renderGallery(); }}));
  const list = galCat === "all" ? DATA.gallery : DATA.gallery.filter(g => g.cat === galCat);
  document.getElementById("gallery-grid").innerHTML = list.map((g, i) => `
    <div class="gal-card" data-open="${{i}}">
      <img src="${{g.data_uri}}" alt="${{esc(g.title)}}" />
      <div class="meta">
        <span class="badge b-dual" style="margin-bottom:4px;">${{esc(g.tag)}}</span>
        <strong>${{esc(g.title)}}</strong>
        <div style="color:var(--muted)">${{esc(g.desc)}}</div>
      </div>
    </div>
  `).join("");
  document.querySelectorAll("[data-open]").forEach(card => card.addEventListener("click", () => {{
    const g = list[Number(card.dataset.open)];
    document.getElementById("modal-img").src = g.data_uri;
    document.getElementById("modal-cap").textContent = g.title + " — " + g.desc;
    document.getElementById("img-modal").classList.add("open");
  }}));
}}
renderGallery();
document.getElementById("modal-close").addEventListener("click", () => document.getElementById("img-modal").classList.remove("open"));
document.getElementById("img-modal").addEventListener("click", (e) => {{ if (e.target.id === "img-modal") e.currentTarget.classList.remove("open"); }});
document.addEventListener("keydown", (e) => {{ if (e.key === "Escape") document.getElementById("img-modal").classList.remove("open"); }});
</script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Build 100% self-contained single-file COIP v2 HTML showcase.")
    parser.add_argument(
        "--archive-root",
        type=Path,
        default=Path(os.environ["COIP_ARCHIVE_ROOT"]) if os.environ.get("COIP_ARCHIVE_ROOT") else None,
        help="Path to COIP-all-art archive directory (or set COIP_ARCHIVE_ROOT).",
    )
    parser.add_argument(
        "--ablation-json",
        type=Path,
        default=OUT_DIR / "phase3_ablation_results.json",
        help="Path to phase3_ablation_results.json.",
    )
    parser.add_argument(
        "--oracle-json",
        type=Path,
        default=OUT_DIR / "oracle_benchmarks.json",
        help="Path to oracle_benchmarks.json.",
    )
    parser.add_argument(
        "--output-html",
        type=Path,
        default=BATCH_DIR / "COIP-v2-实验结果对比总览.html",
        help="Destination path for the single-file offline HTML.",
    )
    args = parser.parse_args(argv)

    if args.archive_root is None or not args.archive_root.is_dir():
        raise SystemExit("Error: --archive-root (or COIP_ARCHIVE_ROOT) must point to an existing COIP-all-art directory.")
    ablation = json.loads(args.ablation_json.read_text(encoding="utf-8"))
    oracle = json.loads(args.oracle_json.read_text(encoding="utf-8"))
    interactive = build_interactive_payload(args.archive_root.resolve(), ablation["cases"])
    gallery = build_embedded_gallery()
    html_text = render_html(ablation, oracle, interactive, gallery)
    args.output_html.parent.mkdir(parents=True, exist_ok=True)
    args.output_html.write_text(html_text, encoding="utf-8")
    size_mb = args.output_html.stat().st_size / (1024 * 1024)
    print(f"Built 100% self-contained HTML ({size_mb:.2f} MiB, {len(interactive)} interactive configs, {len(gallery)} embedded gallery PNGs): {args.output_html}", flush=True)


if __name__ == "__main__":
    main()
