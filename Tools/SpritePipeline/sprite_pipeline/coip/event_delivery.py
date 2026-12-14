"""Publish the existing coip-dual-track-v1 contract without treating merged fallback as two usable layers."""
from __future__ import annotations

import base64
import hashlib
import json
import shutil
from io import BytesIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image, ImageChops

from ..jsonio import read_json, sha256_file
from . import dual_track as dual
from .backends.tokenhub_video import boundary_foreground, resample_indices
from .contracts import FileRef
from .frame_ops import L1Budget
from .event_sampling import sample_branch
from .hinge_contact import track_layers
from .hinge_rig import visible_interval
from .interaction_quality import change_support, inspect_sequence, quality_report, source_diagnostics
from .interruption.observer import InterruptionObserver
from .interruption.markers import registered_frame
from .quality_metrics import validate_clock
from .render_quality import handoff
from .kinematic_recovery import purify_merged_sequence, run_kinematic_recovery
from .sam_bridge import SamBridge, VisibleLayers
from .stage_ops import visible_mask

ACCOUNTS = ("Pre_Calibration", "Post_L1", "after_local_repair")
PASS = "PASS_DUAL_TRACK"
FALLBACK = "FALLBACK_MERGED"


def inspect_delivery(path: Path, *, playback=False):
    """Read only referenced members. Resolve nested FileRefs relative to their own manifest."""
    with ZipFile(path) as archive:
        entries = archive.infolist()
        names = {entry.filename.casefold() for entry in entries}
        if (len(entries) != len(names) or len(entries) > 1024
                or sum(entry.file_size for entry in entries) > 128 * 1024 * 1024):
            raise ValueError("交互包文件重复或过大")
        seen = {"manifest.json"}

        def get(ref, prefix=""):
            target = FileRef.model_validate(ref)
            name = prefix + target.path
            if str(PurePosixPath(name)) != name or name in seen:
                raise ValueError("交互包路径冲突")
            content = archive.read(name)
            if hashlib.sha256(content).hexdigest() != target.sha256:
                raise ValueError("交互包文件哈希不匹配")
            seen.add(name)
            return content

        manifest = json.loads(archive.read("manifest.json"))
        if (manifest["format"] != "coip-dual-track-v1" or manifest["verdict"] not in (PASS, FALLBACK)
                or manifest["applied_to_measured_tracks"] is not False):
            raise ValueError("交互包版本、门禁或原始测量标记无效")
        dual_playable = manifest["verdict"] == PASS
        capabilities = ("dual_tracks_playable", "actor_track_status", "prop_track_status",
                        "uncertainty_semantics", "terminal_requires_actor_restore")
        explicit = any(k in manifest for k in capabilities)
        if explicit and (manifest.get("dual_tracks_playable") is not dual_playable
                         or manifest.get("uncertainty_semantics") != "ownership_audit_only"
                         or manifest.get("terminal_requires_actor_restore") is not True):
            raise ValueError("交互包轨道能力与交付判定矛盾")
        stage = json.loads(get(manifest["S"]))
        size = tuple(stage["size"])
        indices, pts = stage["source_indices"], stage["pts_seconds"]
        count = len(indices)
        delta = [b-a for a,b in zip(stage["actor_origin_start"], stage["actor_origin_end"], strict=True)]
        if (len(size) != 2 or min(size) < 1 or max(size) > 1024 or not 1 <= count <= 256
                or not 0 < stage["fps"] <= 240 or len(pts) != count or sorted(pts) != pts
                or any(type(i) is not int or i < 0 for i in indices)
                or any(type(t) not in (float, int) or not 0 <= t < float("inf") for t in pts)
                or any((a == b) != (t == u) for a,b,t,u in zip(indices,indices[1:],pts,pts[1:]))
                or sorted(indices) != indices or len(manifest["uncertainty"]) != count
                or len(delta) != 2 or delta != stage["actor_delta"]):
            raise ValueError("共享舞台或时钟无效")

        def raster(data):
            with Image.open(BytesIO(data)) as picture:
                if picture.format != "PNG" or picture.size != size:
                    raise ValueError("分轨尺寸与舞台不一致")
                picture.verify()
            return base64.b64encode(data).decode("ascii") if playback else None

        raster(get(stage["sweep"]))
        expected_sweep = None
        if "sweep_regions" in stage:
            regions = stage["sweep_regions"]
            if (not isinstance(regions, dict) or set(regions) != {"observed", "clean_native", "playback"}
                    or regions["observed"] != "sweep" or stage["sweep"]["path"] != "sweep.png"):
                raise ValueError("扫掠范围定义无效")
            for key in ("clean_native", "playback"):
                ref = regions[key]
                if not isinstance(ref, dict) or ref.get("path") != f"sweep-{key}.png":
                    raise ValueError("扫掠范围路径错误")
                blob = get(ref)
                raster(blob)
                with Image.open(BytesIO(blob)) as im:
                    mask = dual._binary(im, size)
                    if key == "playback":
                        expected_sweep = mask.copy()
            actual_sweep = Image.new("L", size)
        for ref in manifest["uncertainty"]:
            raster(get(ref))
        terminal = raster(get(manifest["P_S1"]))
        tracks = {}
        comparators = {}
        preview = None
        roles = [("actor", "F_A"), ("prop", "F_P"), ("merged", "merged_comparator")]
        if "raw_observed_comparator" in manifest:
            roles.append(("raw_observed", "raw_observed_comparator"))
        for role, key in roles:
            ref = manifest[key]
            if not isinstance(ref, dict) or ref.get("path") != role + "/manifest.json":
                raise ValueError("轨道路径无效")
            track = json.loads(get(ref))
            if (track["role"] != role or track["format"] != "coip-role-playback-v1"
                    or len(track["frames"]) != count or track["fps"] != stage["fps"]
                    or (track["width"], track["height"]) != size):
                raise ValueError("轨道顺序与共享时钟不匹配")
            prefix = role + "/"
            frames = []
            nonempty = False
            for index, item in enumerate(track["frames"], 1):
                if item["path"] != f"frames/{index:04}.png":
                    raise ValueError("交互包帧序错误")
                payload = get(item, prefix)
                frames.append(raster(payload))
                if role == "merged" and expected_sweep is not None:
                    with Image.open(BytesIO(payload)) as im:
                        actual_sweep = ImageChops.lighter(actual_sweep, visible_mask(im.convert("RGBA")))
                if explicit and role in ("actor", "prop") and not nonempty:
                    with Image.open(BytesIO(payload)) as im:
                        nonempty = bool(im.convert("RGBA").getchannel("A").getbbox())
            if explicit and role in ("actor", "prop"):
                expected = "playable" if dual_playable else "diagnostic_only" if nonempty else "empty_placeholder"
                if manifest.get(role+"_track_status") != expected or (dual_playable and not nonempty):
                    raise ValueError("交互包角色或物件轨道状态与内容不符")
            get(track["spritesheet"], prefix)
            gif = get(track["preview"], prefix)
            if role == "merged":
                preview = gif
            if playback:
                if role == "raw_observed":
                    comparators["raw_observed"] = frames
                elif role == "merged" or manifest["verdict"] == PASS:
                    tracks[role] = frames
        if expected_sweep is not None and ImageChops.difference(expected_sweep, actual_sweep).getbbox():
            raise ValueError("播放扫掠与合体播放帧不符")
        if seen != set(archive.namelist()):
            raise ValueError("交互包包含未登记文件")
        media = dict(tracks=tracks, terminal=terminal)
        if comparators:
            media["comparators"] = comparators
        if "merged_source" in manifest:
            ms = manifest["merged_source"]
            if ms not in (
                "recomposited_dual_tracks",
                "purified_merged_fallback",
                "legacy_observed_foreground",
            ):
                raise ValueError("合体轨来源标记无效")
            if (ms == "recomposited_dual_tracks" and manifest["verdict"] != PASS) or (
                ms == "purified_merged_fallback" and manifest["verdict"] != FALLBACK
            ):
                raise ValueError("合体轨来源标记与门禁判定不一致")
            media["merged_source"] = ms
        return dict(verdict=manifest["verdict"], stage=stage, applied_to_measured_tracks=False,
                    dual_tracks_playable=dual_playable,
                    sha256=sha256_file(path), verified_files=len(seen)), preview, media


def _count(mask):
    return mask.histogram()[255]


def _iou(a, b):
    ma, mb = visible_mask(a), visible_mask(b)
    return _count(ImageChops.darker(ma, mb)) / max(1, _count(ImageChops.lighter(ma, mb)))


def _metrics(layers, registered):
    a, p = layers.actor, layers.prop
    uncertain = _count(layers.unresolved)
    area = _count(visible_mask(a)) + _count(visible_mask(p)) + uncertain
    return dict(actor_pixels=_count(visible_mask(a)), prop_pixels=_count(visible_mask(p)),
                unresolved=uncertain, unresolved_ratio=uncertain / max(1, area),
                endpoint_iou=[_iou(a, registered[0]), _iou(p, registered[1])] if registered else None,
                contact="unknown")


def _gate_reasons(rows):
    reasons = []
    if any(min(item["actor_pixels"], item["prop_pixels"]) == 0 for item in rows):
        reasons.append("至少一帧缺少可见主体。")
    if any(item["unresolved_ratio"] > .12 for item in rows):
        reasons.append("单帧未定区域超过 12%。")
    if any(min(row["endpoint_iou"]) < .88 for row in (rows[0], rows[-1])):
        reasons.append("起止主体轮廓与独立原图的重合度低于 88%。")
    return reasons


def _visible_projection(layers):
    """Hidden pixels in the rear node cannot witness contact or change the sampling clock."""
    projected = []
    for layer in layers:
        opaque = layer.actor.getchannel("A").point(lambda a: 255 if a == 255 else 0)
        prop = Image.composite(Image.new("RGBA", layer.prop.size), layer.prop, opaque)
        projected.append(VisibleLayers(actor=layer.actor, prop=prop, unresolved=layer.unresolved))
    return projected


def split_video(root, token, anchors, ground, actor_delta, *, kinematics=None):
    """Track at native resolution, retain measurement and L1, then repair only a copy."""
    native = read_json(root / "coip-video" / (token + ".json"))
    frames = [FileRef.model_validate(f) for f in native["frames"]]
    pts = native["pts_seconds"]
    validate_clock(pts, len(frames))
    kin = kinematics or {}
    a0, p0 = anchors["actor-start"], anchors["prop-start"]
    a1, p1 = anchors["actor-end"], anchors["prop-end"]
    size = a0.size
    matte = read_json(root / "coip-vidu" / token / "upload.json")
    bridge = SamBridge(root)
    base_reasons = []
    tracking = None
    if bridge.weights.is_file() and bridge.python.is_file():
        tracking = dual.track_owners(bridge, frames, a0, p0, native["fps"], mode="auto-subparts")
    else:
        base_reasons.append("本机缺少 SAM 2.1 运行时或权重，使用合体轨道。")
    observed = []
    hd_frames = []
    sam_actor_masks = []
    sam_prop_masks = []
    for i, ref in enumerate(frames):
        with Image.open(BytesIO(ref.read_bytes(root))) as image:
            hd_rgba = image.convert("RGBA")
            hd_frames.append(hd_rgba)
            witness = boundary_foreground(image, tuple(matte["background"]), matte["tolerance"])
            if tracking:
                masks = tracking.owner_masks(root, frame_index=i)
                actor, prop = (tracking.grid.native_mask(masks[k]) for k in ("actor", "prop"))
                sam_actor_masks.append(actor)
                sam_prop_masks.append(prop)
            else:
                actor = prop = Image.new("L", image.size)
            observed.append(dual.project_visible(dual.measure_visible(image, actor, prop, witness), size))
    alignment, registered = dual.calibrate_stage(observed, anchors["merged-start"], budget=L1Budget(2, 1))
    priors = dual.PropPriors(p0, p1, "geometry", visible_mask(anchors["stationary"]))
    blank = Image.new("L", size)
    palettes = dual.EntityPalettes(a0, p0, tolerance=32)
    accounts = {name: [] for name in ACCOUNTS}
    tracks = []
    sweep = blank
    for i, frame in enumerate(registered):
        endpoint = (a0, p0) if i == 0 else (a1, p1) if i == len(registered)-1 else None
        sweep = ImageChops.lighter(sweep, visible_mask(frame.foreground))
        nearby = registered[max(0, i-1):i+2]
        block = frame.measured.unresolved
        for near in nearby:
            block = ImageChops.lighter(block, visible_mask(near.measured.actor))
        # Only declared immobile material with consecutive visible evidence can be written.
        window = [visible_mask(v.measured.prop) for v in registered[i-1:i+1]] if i else []
        repaired = dual.repair_frame(frame, a0, priors, state="terminal" if i == len(registered)-1 else "initial",
                                     confirmed_hidden=blank, visibility_window=window, sweep=block, palettes=palettes)
        if repaired.applied_to_measured_tracks or _count(ImageChops.darker(block, repaired.static_writes)):
            raise ValueError("静态回填触及受保护区域")
        tracks.append(repaired.layers)
        for name, layers in zip(ACCOUNTS, (observed[i].measured, frame.measured, repaired.layers)):
            accounts[name].append(dict(index=i, pts=pts[i], **_metrics(layers, endpoint)))
        accounts[ACCOUNTS[-1]][-1]["static_writes"] = _count(repaired.static_writes)
    coarse = source_diagnostics(hd_frames, pts)
    source = inspect_sequence([obs.measured for obs in registered], anchors, kin, pts) if tracking else None
    candidate = None
    legacy_gate_reasons = _gate_reasons(accounts[ACCOUNTS[-1]])
    delivered_tracks = tracks
    reasons = list(base_reasons) + list(legacy_gate_reasons)
    recovery = None
    monitor = (InterruptionObserver() if (kin.get("interaction") or {}).get("interruption") is not None
               else None)
    if tracking:
        recovery = run_kinematic_recovery(
            hd_frames,
            sam_actor_masks,
            sam_prop_masks,
            registered,
            alignment.l1_shift_xy_px,
            a0=a0,
            a1=a1,
            p0=p0,
            p1=p1,
            stationary=anchors.get("stationary"),
            surface_reference=anchors.get("surface-reference"),
            kinematics=kinematics,
            pts_seconds=pts,
            on_candidates=monitor,
            base_background=tuple(matte["background"]),
            base_tolerance=matte["tolerance"],
        )
        if recovery.get("applied_to_measured_tracks") is not False:
            raise ValueError("运动学重建不能写入测量层")
        recovered_layers = recovery["layers"]
        # A rear surface is useful after the actor leaves. It cannot witness visible contact.
        audit_layers = _visible_projection(recovered_layers)
        delivery_metrics, visible_metrics = [], []
        for i, (layers, visible) in enumerate(zip(recovered_layers, audit_layers, strict=True)):
            endpoint = (a0, p0) if i == 0 else (a1, p1) if i == len(recovered_layers)-1 else None
            # Complete rear-layer coverage is distinct from what can be seen on stage.
            seen_metrics = _metrics(visible, endpoint)
            visible_metrics.append(seen_metrics)
            delivery_metrics.append(dict(index=i, pts=pts[i], **_metrics(layers, endpoint),
                                         visible_prop_pixels=seen_metrics["prop_pixels"],
                                         visible_endpoint_iou=seen_metrics["endpoint_iou"],
                                         visible_unresolved_ratio=seen_metrics["unresolved_ratio"]))
        candidate = inspect_sequence(audit_layers, anchors, kin, pts)
        if kin.get("experiments", {}).get("grip_timing") and kin.get("grip_reference") is not None:
            rig = kin["hinge_rig"]
            seen = track_layers(audit_layers, rig, kin["grip_reference"])
            closed = (rig.start.left, rig.start.right)
            seen["closed"] = [i for i in seen["held"]
                              if visible_interval(registered[i].measured.prop, rig) == closed
                              and visible_interval(audit_layers[i].prop, rig) == closed]
            candidate["visible_grip"] = seen
        for row, assessment in zip(delivery_metrics, candidate["frames"], strict=True):
            row["contact_geometry"] = assessment["contact"]
            if assessment["scope"] != "silhouette_proxy":
                row["contact"] = assessment["contact"]["status"]
        v2_gate_reasons = _gate_reasons(visible_metrics)
        contact = recovery.get("contact_preservation", {})
        if contact.get("uncertain_frames"):
            v2_gate_reasons.append("接触区域存在无法确认归属的角色材质，保留合体前景。")
        if contact.get("uncertain_frames") or (v2_gate_reasons and contact.get("restored_pixels")):
            # A legacy pass has no proof for recovered contact material.
            legacy_gate_reasons.append("旧局修未验证接触区域的角色材质。")
        kinematic_audit = {
            k: v for k, v in recovery.items() if k not in ("layers", "purified_foregrounds", "clean_native_sweep")
        }
        kinematic_audit["candidate_metrics"] = delivery_metrics
        kinematic_audit["delivery_metrics"] = delivery_metrics
        kinematic_audit["delivery_gate_reasons"] = v2_gate_reasons
        kinematic_audit["legacy_gate_reasons"] = legacy_gate_reasons
        # Keep a passing legacy delivery only when it also clears the contact guard.
        if v2_gate_reasons and not legacy_gate_reasons:
            kinematic_audit["delivered_source"] = "after_local_repair_fallback"
            kinematic_audit["delivery_metrics"] = accounts[ACCOUNTS[-1]]
        else:
            delivered_tracks = recovered_layers
            reasons = list(base_reasons) + list(v2_gate_reasons)
            kinematic_audit["delivered_source"] = (
                "purified_merged_fallback" if reasons else "kinematic_recovery"
            )
    else:
        kinematic_audit = {
            "applied_to_measured_tracks": False,
            "delivered_source": "merged-only",
            "candidate_metrics": None,
            "visible_region_fidelity": {
                "scope": "not_applicable", "measured_iou_frames": 0, "measured_mae_frames": 0,
                "mean_vt_iou": None, "min_vt_iou": None, "mean_vt_mae": None,
            },
            "fallback_audit": {
                "mode": "sam_fallback",
                "fallback_reason": "missing_sam_runtime",
                "motion": (kinematics or {}).get("motion", "in_place"),
            },
        }
    # v1 only supports a globally frontmost actor. Never erase rear fingers to fake independence.
    wrapped = (kin.get("interaction") or {}).get("grip") == "wrapped"
    if wrapped:
        reasons.append("绕握需要局部遮挡，现有双节点格式仅可使用合体画面。")
        if recovery is not None:
            kinematic_audit["delivered_source"] = "purified_merged_fallback"
    verdict = FALLBACK if reasons else PASS
    used_recovery = verdict == PASS and delivered_tracks is not tracks
    kinematic_audit["delivered_prop_mode"] = (
        kinematic_audit["fallback_audit"]["mode"] if used_recovery
        else "legacy_repair" if verdict == PASS else "merged_only")
    if used_recovery and "local_recovery" in kinematic_audit["fallback_audit"]:
        local = kinematic_audit["fallback_audit"]["local_recovery"]
        kinematic_audit["delivered_prop_mode"] = "sam_hidden_grip" if local["added_total"] else "sam_fallback"
    actual = (candidate if used_recovery else inspect_sequence(_visible_projection(tracks), anchors, kin, pts)
              if verdict == PASS else None)
    sampling = sample_branch(pts, actual, kinematic_audit, kin, source=source)
    indices = sampling["indices"]
    kinematic_audit["package_source_indices"] = list(indices)
    kinematic_audit["sampling"] = sampling
    if verdict != PASS:
        kinematic_audit["delivery_metrics"] = None  # No independent layers to score.
    if "occlusion_coverage" in kinematic_audit:
        coverage = kinematic_audit["occlusion_coverage"]
        added = coverage["added_occluded_coverage_per_frame"]
        coverage["scope"] = "recovery_candidate"
        coverage["package_added_coverage_px"] = (
            sum(added[i] for i in indices) if used_recovery else None)
        coverage["package_native_coverage_px"] = sum(added) if used_recovery else None
    quality = quality_report(source, candidate, actual, branch=kinematic_audit["delivered_prop_mode"],
                             reasons=reasons, slots=list(indices), dual=verdict == PASS)
    quality["coarse"] = coarse
    raw_observed_slots = [observed[i].foreground for i in indices]
    if verdict == PASS:
        merged_native = [Image.alpha_composite(layer.prop, layer.actor) for layer in delivered_tracks]
        merged_source = "recomposited_dual_tracks"
    else:
        if recovery is not None and "purified_foregrounds" in recovery:
            purified_fgs = recovery["purified_foregrounds"]
        else:
            purified_fgs, sig_audit = purify_merged_sequence(
                hd_frames,
                alignment.l1_shift_xy_px,
                a0=a0,
                p0=p0,
                p1=p1,
                base_background=tuple(matte["background"]),
                base_tolerance=matte["tolerance"],
            )
            kinematic_audit["signal_purification"] = sig_audit
        merged_native = purified_fgs
        merged_source = "purified_merged_fallback"
    playable_merged = [merged_native[i] for i in indices]
    clean_sweep = (recovery.get("clean_native_sweep") if recovery is not None
                   else dual.alpha_sweep(merged_native))
    if clean_sweep is not None:
        quality["sweep_pixels"] = dict(observed=_count(sweep), clean_native=_count(clean_sweep),
                                       playback=_count(dual.alpha_sweep(playable_merged)))
    quality["local_depth"] = "merged_required" if wrapped else "global_actor_front"
    kinematic_audit["package_verdict"] = verdict
    kinematic_audit["merged_source"] = merged_source
    origin = a0.getbbox()[:2]
    finish = tuple(x+d for x,d in zip(origin, actor_delta))
    with TemporaryDirectory(dir=root) as temp:
        folder = Path(temp) / "tracks"
        dual.export_dual_tracks(
            folder,
            [delivered_tracks[i] for i in indices],
            playable_merged,
            p1,
            native_size=(native["width"], native["height"]),
            source_indices=indices,
            pts_seconds=[pts[i] for i in indices],
            fps=8.,
            ground_y=ground,
            actor_origins=(origin, finish),
            sweep=sweep,
            clean_native_sweep=clean_sweep,
            verdict=verdict,
            raw_comparator=raw_observed_slots,
            merged_source=merged_source,
            color_focus=change_support(p0, p1) if kin.get("motion") == "in_place" else None,
        )
        with ZipFile(folder.parent / "delivery.zip", "w", ZIP_DEFLATED) as z:
            for file in sorted(folder.rglob("*")):
                if file.is_file():
                    z.write(file, file.relative_to(folder).as_posix())
        verified, _, _ = inspect_delivery(folder.parent / "delivery.zip")
        if verified["stage"]["source_indices"] != list(indices) or verified["verdict"] != verdict:
            raise ValueError("交付包与候选分支或采样时钟不一致")
        quality["handoff"] = handoff(folder.parent / "delivery.zip", {
            "actor": [v.actor for v in delivered_tracks], "prop": [v.prop for v in delivered_tracks],
            "merged": merged_native}, anchors, list(indices), dual=verdict == PASS)
        quality["dimensions"]["engineering"] = "readback_pass"
        if monitor is not None:
            diagnostic = monitor.report(
                hd_frames, alignment.l1_shift_xy_px, a0, p0, kin, pts, sampling,
                kinematic_audit["delivered_prop_mode"], delivered_tracks)
            questions = [diagnostic.get("slot_question"), diagnostic["synchronization"].get("question")]
            diagnostic["reading_sha256"] = {
                str(q["frame"]): frames[q["frame"]].sha256 for q in questions if q}
            quality["interruption"] = diagnostic
        (folder.parent / "delivery.zip").replace(root / "delivery.zip")
    return dict(accounts=accounts, reasons=reasons, registration=list(alignment.l1_shift_xy_px),
                source="sam-auto-subparts" if tracking else "merged-only",
                kinematic_reconstruction=kinematic_audit, interaction_quality=quality)


def reading_frames(root, report, size):
    """Load up to two hash-pinned native readings, even outside the playback slots.

    Raw source media stays local. Missing or changed originals cannot be
    substituted with a fitted pose, a nearby frame or a repaired image.
    """
    readings = {}
    if not report or report.get("sensor") != "light_glove_red_marker_v1":
        return readings
    for question in (report.get("slot_question"), report.get("synchronization", {}).get("question")):
        if not question:
            continue
        index = str(question["frame"])
        digest = report.get("reading_sha256", {}).get(index)
        if not digest or index in readings:
            continue
        try:
            ref = FileRef(path=f"coip-media/{digest}.png", sha256=digest)
            with Image.open(BytesIO(ref.read_bytes(root))) as frame:
                image = registered_frame(frame, tuple(size), report["registration"])
            buf = BytesIO()
            image.save(buf, format="PNG")
            readings[index] = base64.b64encode(buf.getvalue()).decode("ascii")
        except (OSError, ValueError):
            continue
    return readings


def file_descriptor(path, key):
    return dict(key=key, name=path.name, bytes=path.stat().st_size, sha256=sha256_file(path), available=True)


def publish(root, record, replay=None):
    anchors = {}
    for key, expected in record["anchors"].items():
        path = root / (key + ".png")
        if sha256_file(path) != expected:
            raise ValueError("冻结锚图已变化")
        with Image.open(path) as im:
            anchors[key] = im.convert("RGBA")
    spec = record["spec"]
    pack = root / "delivery.zip"
    if replay:
        # The replay is an operator-installed, hash-pinned archive, never a client path.
        shutil.copyfile(replay / "dual-track.zip", pack)
        score = read_json(replay / "measurements.json")
    else:
        kinematics = record.get("preview", {}).get("kinematics")
        if kinematics is None:
            kinematics = {
                "motion": spec.get("motion", "in_place"),
                "pivot": record.get("preview", {}).get("pivot"),
                "amount": spec.get("amount", 0),
                "amount_y": spec.get("amount_y", 0),
                "axis": spec.get("axis", "vertical"),
                "tip_inset": spec.get("tip_inset", 0),
                "base_on_top": spec.get("base_on_top", True),
                "attachments": sorted(spec["attachments"]) if spec.get("attachments") else [],
                **(
                    {"attachment_boxes": {k: list(v) for k, v in spec["attachments"].items()}}
                    if spec.get("attachments")
                    else {}
                ),
            }
        score = split_video(root, record["request"]["approval_token"], anchors, record["preview"]["ground"],
                            (spec["actor_dx"], spec["actor_dy"]), kinematics=kinematics)
    contract, gif, _ = inspect_delivery(pack)
    stage = contract["stage"]
    if (stage["size"] != spec["size"] or stage["actor_delta"] != [spec["actor_dx"], spec["actor_dy"]]
            or stage["ground_y_exclusive"] != record["preview"]["ground"]):
        raise ValueError("交付舞台与冻结输入不一致")
    with ZipFile(pack) as z, Image.open(BytesIO(z.read("prop-terminal.png"))) as im:
        if im.convert("RGBA").tobytes() != anchors["prop-end"].tobytes():
            raise ValueError("交互包终态与冻结终态不一致")
    if set(score["accounts"]) != set(ACCOUNTS) or (contract["verdict"] == FALLBACK and not score["reasons"]):
        raise ValueError("缺少三账或降级原因")
    (root / "preview.gif").write_bytes(gif)
    from ..jsonio import atomic_write_json
    if score.get("applied_to_measured_tracks", False) is not False:
        raise ValueError("局修不能写入测量层")
    atomic_write_json(root / "measurements.json", {**score, "applied_to_measured_tracks": False})
    files = [file_descriptor(root / name, key) for name, key in (
        ("delivery.zip", "package"), ("preview.gif", "preview"), ("measurements.json", "measurements"),
        ("actor-start.png", "actor-start"), ("actor-end.png", "actor-end"), ("prop-start.png", "prop-start"),
        ("prop-end.png", "prop-end"))]
    return dict(**contract, files=files, source=score["source"], reasons=score["reasons"],
                accounts=list(ACCOUNTS), assetId="event:" + record["id"])
