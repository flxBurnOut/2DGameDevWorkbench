"""Publish self-contained offline comparison boards. GIF rounding affects presentation only."""
from __future__ import annotations

from bisect import bisect_right
from contextlib import closing
import html
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import tempfile

from PIL import Image, ImageDraw

from ..jsonio import inside
from .contracts import FileRef
from .evaluator import Scorecard, evaluate
from .ledger import ExperimentLedger, LedgerConflict, readonly_uri


def compare_heights(high: Scorecard, low: Scorecard) -> dict:
    """Signed low-minus-high vertical displacement on a stage whose y axis points down."""
    def controls(card):
        s, c = card.plan.spec, card.plan.choreography
        return (s.prompt, s.interaction_kind, s.actor_image.sha256, s.stage_width, s.stage_height, s.fps,
                s.total_frames, c.stage, card.case.arm, card.case.backend_name, card.case.backend_variant,
                card.case.seed, card.case.call_limit, card.case.observation_source, card.policy)
    if controls(high) != controls(low):
        raise ValueError("high/low comparison requires matched actor, stage, instruction, backend, arm, seed and policy")
    h, l = high.plan.choreography.prop_target, low.plan.choreography.prop_target
    delta = l.xy[1]-h.xy[1]
    if (high.plan.spec.prop_image.sha256 == low.plan.spec.prop_image.sha256 or h.name != l.name
            or h.source != "visible" or l.source != "visible" or h.xy[0] != l.xy[0] or delta <= 0):
        raise ValueError("expected distinct object references and the same visible target at high/low positions")
    result = {"target_delta_y_px": delta, "high_event": high.report.event_id, "low_event": low.report.event_id,
              "backend": high.case.backend_name, "variant": high.case.backend_variant, "arm": high.case.arm}
    for name in ("pre_calibration", "post_l1", "after_local_repair"):
        a, b = getattr(high.report,name), getattr(low.report,name)
        dy = b.reach_y_px-a.reach_y_px if a and b and a.reach_y_px is not None and b.reach_y_px is not None else None
        result[name] = {"reach_delta_y_px": dy, "direction_matches": dy > 0 if dy is not None else None}
    return result


def _gif(root: Path, path: Path, passes: list, size: tuple[int, int], labels: tuple[str,...]) -> None:
    # Merge visual boundaries before quantizing absolute timestamps to GIF centiseconds.
    # The JSON retains the exact interval times and frame identities for every panel.
    edges = sorted({t for p in passes for s in p.samples for t in (s.start, s.end)})
    starts = [[s.start for s in p.samples] for p in passes]
    scale = min(6, 260/size[0], 200/size[1])
    if scale >= 1:
        scale = int(scale)
    w, h = max(1, round(size[0]*scale)), max(1, round(size[1]*scale))
    frames, durations = [], []
    cache = {}
    for lo, hi in zip(edges,edges[1:]):
        duration = (round(hi*100)-round(lo*100))*10
        if duration <= 0 and not (not frames and hi == edges[-1]):
            continue
        panel = Image.new("RGB", (len(passes)*(w+2)-2,h+18), (28,32,41))
        draw = ImageDraw.Draw(panel)
        for i,p in enumerate(passes):
            left = i*(w+2)
            if i:
                draw.line((left-1,0,left-1,h+17),fill=(79,89,110))
            draw.text((left+3,h+1),labels[i],fill=(207,217,232))
            pos = bisect_right(starts[i],lo)-1
            if pos < 0 or lo >= p.samples[pos].end:
                continue
            ref = p.samples[pos].image
            if ref not in cache:
                with Image.open(BytesIO(ref.read_bytes(root))) as im:
                    cache[ref] = im.convert("RGBA").resize((w,h), Image.Resampling.NEAREST)
            image = cache[ref]
            panel.paste(image, (i*(w+2),0), image)
        frames.append(panel)
        durations.append(max(10,duration))
    frames[0].save(path, format="GIF", save_all=True, append_images=frames[1:], duration=durations,
                   loop=0, optimize=False, disposal=1)


_METRICS = (("visible_contact_frames", "可见接触帧"), ("planned_contact_frames","计划接触帧"),
            ("cpe","接触误差 CPE"), ("par","物件抢跑率 PAR"), ("onset_offset_frames","响应偏差（帧）"),
            ("reach_y_px","接触时手部 Y（px）"), ("foot_drift_px","脚底偏差（px）"),
            ("detachment_frames","观测到的脱手帧"), ("unknown_occlusion_ratio","接触不可判读比例"),
            ("static_region_drift","静止区变化比例"), ("layer_bleed_ratio","已审图层混色比例"))
_ARMS = {"isolated":"独立生成","text_only":"仅共享文字","coupled_dual_track":"共享条件 · 分轨生成",
         "coupled_merged":"共享条件 · 合体生成"}


def _value(value):
    if value is None:
        return "未知"
    return f"{value:.4g}" if isinstance(value,float) else str(value)


def _study_receipts(root: Path, ledger: ExperimentLedger, cards: list[Scorecard]) -> list[dict]:
    """Read D's frozen study designs and M0's receipts, including failed or unresolved sibling steps."""
    design_db = inside(root,root/"coip-runs.sqlite3")
    if not design_db.is_file():
        return []  # Imported/manual test receipts have no registered trial budget.
    selected = {key for card in cards for clip in card.case.clips for key in clip.segment_ids or (clip.request_id,)}
    trials = []
    with closing(sqlite3.connect(readonly_uri(design_db), uri=True)) as db:
        for (snapshot,) in db.execute("SELECT manifest FROM trials ORDER BY id"):
            design = json.loads(snapshot)
            if (root/design["ledger"]).resolve() != ledger.file.resolve():
                continue
            keys = {step["request_id"] for step in design["steps"]}
            if not selected & keys:
                continue
            for card in cards:
                group = {key for clip in card.case.clips for key in clip.segment_ids or (clip.request_id,)}
                if group & keys and (not group <= keys or card.case.call_limit != design["max_billable_calls_per_arm"]):
                    raise LedgerConflict("scorecard tracks or budget disagree with the frozen trial")
            steps = []
            for step in design["steps"]:
                key = step["request_id"]
                history = ledger.history(key)
                last = history[-1] if history else None
                result = ledger.result(key) if last and last.state=="completed" else None
                failure = last.failure_evidence if last else None
                steps.append({**step,"history":[r.state for r in history],"state":last.state if last else "not_submitted",
                              "job_id":last.job_id if last else None,"reason":last.reason if last else None,
                              "cost_usd":result.cost_usd if result else failure.cost_usd if failure else None,
                              "failed_evidence":failure.model_dump(mode="json") if failure else None})
            trials.append({**design,"steps":steps})
    return trials


def export_dashboard(root: Path, ledger: ExperimentLedger, destination: Path, cards: list[Scorecard],
                     pairs: tuple[tuple[int,int], ...] = (), *, playback_reader=None) -> Path:
    """Reverify pixels, observations and receipts before atomically publishing a portable directory."""
    if not cards or len({card.fingerprint() for card in cards}) != len(cards):
        raise ValueError("supply distinct completed scorecards")
    comparisons = []
    for a,b in pairs:
        if not (0 <= a < len(cards) and 0 <= b < len(cards)):
            raise ValueError("invalid comparison indices")
        comparisons.append(compare_heights(cards[a],cards[b]))
    target = inside(root, root / destination)
    if target == root.resolve():
        raise ValueError("choose a report subdirectory")
    target.parent.mkdir(parents=True, exist_ok=True)
    sections, entries = [], []
    esc = html.escape
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".board-") as scratch:
        out = Path(scratch) / "publish"
        out.mkdir()
        for i,card in enumerate(cards):
            if evaluate(root,ledger,card.case,card.policy,repaired=card.repaired_case,playback_reader=playback_reader) != card:
                raise LedgerConflict("scorecard does not reproduce from its source observations")
            receipts = []
            for key in (k for clip in card.case.clips for k in clip.segment_ids or (clip.request_id,)):
                req = ledger.request(key)
                result = ledger.result(key)
                receipts.append({"request_id": key, "job_id": result.provider_job_id,
                                 "condition_report": req.condition_report.model_dump(mode="json"),
                                 "raw_frames": [r.model_dump() for r in result.raw_frames],
                                 "effective_indices": result.effective_indices, "cost_usd": result.cost_usd})
            name = f"sample-{i+1:02d}.gif"
            passes = [card.pre,card.post] + ([card.repaired] if card.repaired else [])
            _gif(root,out/name,passes,(card.plan.spec.stage_width,card.plan.spec.stage_height),("RAW","L1","REPAIR"))
            entries.append({"scorecard_sha256": card.fingerprint(), "scorecard": card.model_dump(mode="json"),
                            "receipts": receipts, "gif": name})
            label = f"{card.report.event_id} · {_ARMS[card.case.arm]}"
            columns = ["原始","L1 校准"] + (["局部修复"] if card.repaired else [])
            rows = "".join("<tr><th>"+title+"</th>"+"".join(f"<td>{_value(getattr(p.metrics,key))}</td>"
                           for p in passes)+"</tr>" for key,title in _METRICS)
            if any(c.origins for c in card.case.clips):
                rows += "<tr><th>仅生成帧 CPE（排除输入锚点）</th>"+"".join(
                    f"<td>{_value(p.generated_only_cpe)}（{p.generated_visible_contact_frames} 帧）</td>" for p in passes)+"</tr>"
            sections.append(f'<article><h3>{esc(label)}</h3><p>{esc(card.case.backend_variant)} · {esc(card.case.observation_source)}</p>'
                f'<figure><img src="{name}" alt="{esc(label)} 同步播放"><figcaption>{"　／　".join(columns)}</figcaption></figure>'
                f'<details><summary>逐项指标与校准量</summary><table><tr><th>指标</th>'
                + "".join(f"<th>{col}</th>" for col in columns)+f'</tr>{rows}</table><p>平移 {card.report.l1_shift_xy_px} px · '
                f'对时 {card.report.l1_timing_shift_frames} 帧</p></details></article>')
        paired = []
        for i,((a,b),comparison) in enumerate(zip(pairs,comparisons,strict=True)):
            high, low = cards[a], cards[b]
            name = f"height-{i+1:02d}.gif"
            _gif(root,out/name,[high.pre,low.pre,high.post,low.post],(high.plan.spec.stage_width,high.plan.spec.stage_height),
                 ("RAW HIGH","RAW LOW","L1 HIGH","L1 LOW"))
            comparison.update(high_index=a,low_index=b,gif=name)
            dy = comparison["pre_calibration"]["reach_delta_y_px"]
            outcome = {True:"同向",False:"未随目标同向变化",None:"未知"}[comparison["pre_calibration"]["direction_matches"]]
            paired.append(f'<article><h3>{_ARMS[high.case.arm]}</h3><p>{esc(high.case.backend_variant)}</p>'
                f'<figure><img src="{name}" alt="高低接触目标的同步对比"><figcaption>原始高／低　·　校准高／低</figcaption></figure>'
                f'<p>目标高度差 {_value(comparison["target_delta_y_px"])} px · 原始手部差 {_value(dy)} px · {outcome}</p></article>')
        trials = _study_receipts(root,ledger,cards)
        unfinished = sum(s["state"]!="completed" for trial in trials for s in trial["steps"])
        data = {"version":1, "samples": entries, "comparisons": comparisons,"trials":trials}
        (out/"dashboard.json").write_text(json.dumps(data, ensure_ascii=False, separators=(",",":"),allow_nan=False),
                                         encoding="utf-8")
        css = """body{margin:auto;max-width:1200px;padding:28px;background:#10131b;color:#e3e7ef;font:16px/1.55 Inter,system-ui,sans-serif}
        h1,h2,h3{line-height:1.2}h1{margin-bottom:8px}p,figcaption{color:#bec7d8}a,summary{color:#b3c5ff}
        .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,440px),1fr));gap:16px}
        article{border:1px solid #374055;border-radius:8px;padding:16px;background:#191e29}h3{margin-top:0}
        img{max-width:100%;image-rendering:pixelated}figure{margin:12px 0}table{border-collapse:collapse;width:100%;text-align:left}
        td,th{border-bottom:1px solid #3b4255;padding:4px}details{margin-top:10px}summary{cursor:pointer}"""
        diagnostic = all(c.case.observation_source=="离线诊断标记的实得像素" for c in cards)
        doc = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
               '<title>COIP 交互动画评测</title><style>'+css+'</style><main><h1>交互动画评测</h1>'
               + ('<p>离线演练 · 小点标记角色，方块标记物件接触部位。高度差取低把手组减高把手组。</p>' if diagnostic else '')
               + '<p>Y 轴向下 · 未知值保留 · <a href="dashboard.json">完整数据与回执</a></p>'
               + (f'<p>所选试验有 {unfinished} 笔未完成操作，状态与失败证据见数据文件。</p>' if unfinished else '')
               + ('<h2>高低目标对照</h2><section class="grid">'+"".join(paired)+'</section>' if paired else '')
               + '<h2>动画与观测</h2><section class="grid">'+"".join(sections)+'</section></main></html>')
        (out/"index.html").write_text(doc,encoding="utf-8")
        try:
            out.rename(target)
        except OSError:
            if not target.is_dir():
                raise
            if sorted(p.name for p in target.iterdir()) != sorted(p.name for p in out.iterdir()) or any(
                not (target/p.name).is_file() or FileRef.capture(root,target/p.name).sha256 != FileRef.capture(root,p).sha256
                for p in out.iterdir()
            ):
                raise LedgerConflict("report destination already contains a different publication") from None
    return target / "index.html"
