"""Publish the existing coip-dual-track-v1 contract without treating merged fallback as two usable layers."""
from __future__ import annotations

import base64
from contextlib import closing
from fractions import Fraction
import hashlib
import json
import shutil
import sqlite3
from io import BytesIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image, ImageChops

from ..jsonio import read_json, sha256_file
from . import dual_track as dual
from .backends.tokenhub_video import TokenHubVideoBackend, boundary_foreground, load_video_clock, resample_indices
from .conditioning import BackgroundPlateContract, boundary_foreground_plate, verify_native_plate_bytes
from .contracts import CompiledRequest, FileRef
from .gates import palette as extract_palette
from .ledger import LedgerConflict, readonly_uri
from .frame_ops import L1Budget
from .event_sampling import sample_branch, sample_branch_rd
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
from .temporal_rd import RationalClock, build_rational_clock

_V2_CLOCK_KEYS = ("clock_version", "base_hz", "total_ticks", "hold_ticks", "frame_durations")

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
        is_v1 = manifest.get("format") == "coip-dual-track-v1"
        is_v2 = manifest.get("format") == "coip-dual-track-v2"
        if (not (is_v1 or is_v2) or manifest["verdict"] not in (PASS, FALLBACK)
                or manifest["applied_to_measured_tracks"] is not False):
            raise ValueError("交互包版本、门禁或原始测量标记无效")
        dual_playable = manifest["verdict"] == PASS
        capabilities = ("dual_tracks_playable", "actor_track_status", "prop_track_status",
                        "uncertainty_semantics", "terminal_requires_actor_restore")
        explicit = is_v2 or any(k in manifest for k in capabilities)
        if is_v2 and not all(k in manifest for k in capabilities):
            raise ValueError("coip-dual-track-v2 缺少轨道能力声明")
        if explicit and (manifest.get("dual_tracks_playable") is not dual_playable
                         or manifest.get("uncertainty_semantics") != "ownership_audit_only"
                         or manifest.get("terminal_requires_actor_restore") is not True):
            raise ValueError("交互包轨道能力与交付判定矛盾")
        stage = json.loads(get(manifest["S"]))
        size = tuple(stage["size"])
        indices, pts = stage["source_indices"], stage["pts_seconds"]
        count = len(indices)

        def _has_any_v2_clock(obj):
            return isinstance(obj, dict) and any(k in obj for k in _V2_CLOCK_KEYS)

        def _validate_v2_clock(obj, expected=None):
            if not isinstance(obj, dict):
                raise ValueError("变拍时钟对象无效")
            if (type(obj.get("clock_version")) is not int or obj["clock_version"] != 1
                    or type(obj.get("base_hz")) is not int or not 0 < obj["base_hz"] <= 240
                    or type(obj.get("total_ticks")) is not int or obj["total_ticks"] < 1):
                raise ValueError("变拍时钟版本、基准帧率或总拍数无效")
            holds = obj.get("hold_ticks")
            durs = obj.get("frame_durations")
            if (not isinstance(holds, list) or not isinstance(durs, list)
                    or len(holds) != count or len(durs) != count):
                raise ValueError("变拍停留拍数与帧数不匹配")
            if (any(type(h) is not int or h < 1 for h in holds)
                    or any(type(d) is not int or d != h for d, h in zip(durs, holds))
                    or sum(holds) != obj["total_ticks"]):
                raise ValueError("变拍停留拍数、帧时长或总拍数不一致")
            if expected is not None and (
                obj["base_hz"] != expected["base_hz"]
                or obj["total_ticks"] != expected["total_ticks"]
                or holds != expected["hold_ticks"]
            ):
                raise ValueError("变拍时钟在舞台与角色轨道之间不一致")
            return dict(clock_version=1, base_hz=obj["base_hz"], total_ticks=obj["total_ticks"],
                        hold_ticks=list(holds), frame_durations=list(durs))

        stage_clock = None
        if is_v1:
            if _has_any_v2_clock(manifest) or _has_any_v2_clock(stage):
                raise ValueError("coip-dual-track-v1 不得包含 v2 变拍时钟字段")
        else:
            stage_clock = _validate_v2_clock(stage)
            if stage["fps"] != stage_clock["base_hz"]:
                raise ValueError("coip-dual-track-v2 舞台 fps 必须等于 base_hz")
            if _has_any_v2_clock(manifest):
                if "clock_version" in manifest and manifest["clock_version"] != stage_clock["clock_version"]:
                    raise ValueError("清单 clock_version 与舞台不一致")
                if "base_hz" in manifest and manifest["base_hz"] != stage_clock["base_hz"]:
                    raise ValueError("清单 base_hz 与舞台不一致")
                if "total_ticks" in manifest and manifest["total_ticks"] != stage_clock["total_ticks"]:
                    raise ValueError("清单 total_ticks 与舞台不一致")
                if "hold_ticks" in manifest and manifest["hold_ticks"] != stage_clock["hold_ticks"]:
                    raise ValueError("清单 hold_ticks 与舞台不一致")
                if "frame_durations" in manifest and manifest["frame_durations"] != stage_clock["frame_durations"]:
                    raise ValueError("清单 frame_durations 与舞台不一致")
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
            valid_role_format = (
                track.get("format") in ("coip-role-playback-v2", "coip-role-playback-v1")
                if is_v2 else track.get("format") == "coip-role-playback-v1"
            )
            if (track["role"] != role or not valid_role_format
                    or len(track["frames"]) != count or track["fps"] != stage["fps"]
                    or (track["width"], track["height"]) != size):
                raise ValueError("轨道顺序与共享时钟不匹配")
            if is_v1:
                if _has_any_v2_clock(track):
                    raise ValueError("coip-dual-track-v1 角色轨道不得包含 v2 变拍时钟字段")
            else:
                _validate_v2_clock(track, stage_clock)
                if track["fps"] != stage_clock["base_hz"]:
                    raise ValueError("coip-dual-track-v2 角色轨道 fps 必须等于 base_hz")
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
        return dict(format=manifest["format"], verdict=manifest["verdict"], stage=stage,
                    applied_to_measured_tracks=False, dual_tracks_playable=dual_playable,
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


def _compiled_for_digest(root: Path, token: str) -> CompiledRequest | None:
    """Read immutable CompiledRequest matching approval digest from ledger.db (read-only), if present."""
    ledger_file = root / "ledger.db"
    if not ledger_file.is_file():
        return None
    try:
        with closing(sqlite3.connect(readonly_uri(ledger_file), uri=True)) as db:
            rows = db.execute("SELECT snapshot FROM requests WHERE digest = ?", (token,)).fetchall()
    except sqlite3.Error as exc:
        raise LedgerConflict("unable to verify compiled request in ledger.db") from exc
    if not rows:
        return None
    try:
        compiled = CompiledRequest.model_validate_json(rows[0][0])
    except Exception as exc:
        raise LedgerConflict("corrupt CompiledRequest snapshot in ledger.db") from exc
    if compiled.fingerprint() != token:
        raise LedgerConflict("compiled request digest does not match approval token")
    return compiled


def _load_plate_from_upload(
    root: Path,
    token: str,
    matte: dict,
) -> tuple[BackgroundPlateContract | None, Image.Image | None]:
    """Validate optional studio plate contract against compiled ledger approval and frozen plate PNG."""
    compiled = _compiled_for_digest(root, token)
    if compiled is not None:
        return TokenHubVideoBackend.validate_plate_archive(root, compiled, require_sprites=False)
    has_contract = "plate_contract" in matte
    has_png = "plate_png" in matte
    if not has_contract and not has_png:
        return None, None
    if has_contract != has_png:
        raise LedgerConflict("upload.json studio plate metadata is incomplete")
    try:
        contract = BackgroundPlateContract.model_validate(matte["plate_contract"])
        plate_ref = FileRef.model_validate(matte["plate_png"])
    except Exception as exc:
        raise LedgerConflict("invalid studio plate contract in upload.json") from exc
    if plate_ref.sha256 != contract.native_plate_sha256:
        raise LedgerConflict("upload.json plate_png SHA-256 differs from BackgroundPlateContract")
    try:
        native_plate = verify_native_plate_bytes(contract, plate_ref.read_bytes(root))
    except Exception as exc:
        raise LedgerConflict("frozen studio plate PNG is missing, corrupt, or tampered") from exc
    return contract, native_plate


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
    plate_contract, native_plate = _load_plate_from_upload(root, token, matte)
    fg_palette = (
        extract_palette(a0) | extract_palette(p0) | extract_palette(a1) | extract_palette(p1)
        if plate_contract is not None
        else None
    )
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
    plate_low_confidence_frames = []
    for i, ref in enumerate(frames):
        with Image.open(BytesIO(ref.read_bytes(root))) as image:
            hd_rgba = image.convert("RGBA")
            hd_frames.append(hd_rgba)
            if plate_contract is not None:
                plate_res = boundary_foreground_plate(
                    hd_rgba, plate_contract, native_plate, foreground_palette=fg_palette
                )
                witness = plate_res.foreground_mask
                if not plate_res.sufficient_confidence:
                    plate_low_confidence_frames.append(i)
            else:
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
            plate_contract=plate_contract,
            native_plate=native_plate,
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
    if plate_low_confidence_frames:
        reasons.append("演播室底图分割置信度不足（漂移过大或地平线偏移），使用合体轨道。")
        if recovery is not None:
            kinematic_audit["delivered_source"] = "purified_merged_fallback"

    use_rd = (kin.get("interaction") or {}).get("sampling") == "rd_variable_hold"
    rd_hold_ticks: list[int] | None = None
    rd_base_hz: int | None = None
    rd_total_ticks: int | None = None

    if not use_rd:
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
                    plate_contract=plate_contract,
                    native_plate=native_plate,
                )
                kinematic_audit["signal_purification"] = sig_audit
            merged_native = purified_fgs
            merged_source = "purified_merged_fallback"
    else:
        # Explicit 7-stage variable-hold RD pipeline (H15, H16, R2-H7):
        # Stage 1: Freeze measured observations, rational clock, and V2 vetoes.
        source_digest = (native.get("source") or {}).get("sha256")
        rational_clock: RationalClock | None = None
        if isinstance(source_digest, str) and len(source_digest) == 64:
            rational_clock = load_video_clock(root, source_digest, expected_frame_count=len(frames))
        if rational_clock is None:
            pts_us = [int(round(float(t) * 1_000_000)) for t in pts]
            fps_frac = Fraction(str(native.get("fps", 24.0)))
            step_us = max(1, int(round(1_000_000 / float(fps_frac)))) if len(pts_us) == 1 else max(1, pts_us[-1] - pts_us[-2])
            rational_clock = build_rational_clock(
                Fraction(1, 1_000_000),
                pts_us,
                frame_durations_ticks=[*(b - a for a, b in zip(pts_us, pts_us[1:])), step_us],
                cfr_frame_rate=fps_frac,
            )
        v2_vetoes = list(reasons)

        # Stage 2: Build candidate dual tracks + independent purified merged reference.
        v2_candidate_pass = len(v2_vetoes) == 0
        cand_used_recovery = v2_candidate_pass and delivered_tracks is not tracks
        candidate_actual = (
            candidate if cand_used_recovery
            else inspect_sequence(_visible_projection(tracks), anchors, kin, pts) if v2_candidate_pass
            else None
        )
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
                plate_contract=plate_contract,
                native_plate=native_plate,
            )
            kinematic_audit["signal_purification"] = sig_audit
        dual_recomp = [Image.alpha_composite(layer.prop, layer.actor) for layer in delivered_tracks]
        rd_frames = dual_recomp if v2_candidate_pass else purified_fgs

        # Per-frame V2 eligibility (strictly monotonic: defective frames cannot be promoted).
        eval_metrics = (
            kinematic_audit.get("delivery_metrics")
            if cand_used_recovery else accounts[ACCOUNTS[-1]]
        )
        frame_eligible = [True] * len(frames)
        if eval_metrics and len(eval_metrics) == len(frames):
            for idx, row in enumerate(eval_metrics):
                if (
                    min(row.get("actor_pixels", 0), row.get("visible_prop_pixels", row.get("prop_pixels", 0))) == 0
                    or row.get("visible_unresolved_ratio", row.get("unresolved_ratio", 0.0)) > 0.12
                ):
                    frame_eligible[idx] = False
                ep = row.get("visible_endpoint_iou", row.get("endpoint_iou"))
                if ep is not None and min(ep) < 0.88:
                    frame_eligible[idx] = False

        # Stage 3 & Stage 4: V2 -> Temporal timeline, constrained RD DP, and external C4 audit.
        cand_prop_mode = (
            kinematic_audit["fallback_audit"]["mode"] if cand_used_recovery
            else "legacy_repair" if v2_candidate_pass else "merged_only"
        )
        if cand_used_recovery and "local_recovery" in kinematic_audit["fallback_audit"]:
            local = kinematic_audit["fallback_audit"]["local_recovery"]
            cand_prop_mode = "sam_hidden_grip" if local["added_total"] else "sam_fallback"
        kinematic_audit["delivered_prop_mode"] = cand_prop_mode

        sampling = sample_branch_rd(
            rational_clock,
            rd_frames,
            source,
            candidate_actual,
            kinematic_audit,
            kin,
            v2_vetoes=v2_vetoes,
            frame_eligible=frame_eligible,
        )
        sheet = sampling.pop("sheet")
        sampling["exposure_sheet"] = sheet.to_dict()

        # Stage 5: Single authoritative final verdict combining V2 + temporal/C4 vetoes.
        temporal_reasons = list(sampling.get("temporal_reasons", ()))
        temporal_ok = bool(sampling["dual_track_feasible"]) and bool(
            (sampling.get("temporal_audit") or {}).get("causal_ok")
        )
        if not temporal_ok:
            for tr in temporal_reasons:
                if tr not in reasons:
                    reasons.append(tr)
            if not reasons:
                reasons.append("infeasible_causal_sheet")
        verdict = FALLBACK if (reasons or not temporal_ok) else PASS
        used_recovery = verdict == PASS and delivered_tracks is not tracks
        if verdict != PASS:
            kinematic_audit["delivered_source"] = "purified_merged_fallback"
            kinematic_audit["delivered_prop_mode"] = "merged_only"
            kinematic_audit["delivery_metrics"] = None
        else:
            kinematic_audit["delivered_prop_mode"] = cand_prop_mode

        # Stage 6: Rebuild selected branch frames, coverage, quality report & metadata.
        indices = list(sheet.source_indices)
        rd_hold_ticks = list(sheet.hold_ticks)
        rd_base_hz = int(sheet.base_hz)
        rd_total_ticks = int(sheet.total_ticks)
        kinematic_audit["package_source_indices"] = list(indices)
        kinematic_audit["sampling"] = sampling
        kinematic_audit["temporal_rd"] = {
            "clock_version": sheet.clock_version,
            "base_hz": sheet.base_hz,
            "total_ticks": sheet.total_ticks,
            "hold_ticks": list(sheet.hold_ticks),
            "frame_durations": list(sheet.frame_durations),
            "boundaries_ticks": list(sheet.boundaries_ticks),
            "dual_track_feasible": bool(sampling["dual_track_feasible"]),
            "fallback_mode": sampling["fallback_mode"],
            "temporal_reasons": temporal_reasons,
            "audit": sampling["temporal_audit"],
        }
        if "occlusion_coverage" in kinematic_audit:
            coverage = kinematic_audit["occlusion_coverage"]
            added = coverage["added_occluded_coverage_per_frame"]
            coverage["scope"] = "recovery_candidate"
            coverage["package_added_coverage_px"] = (
                sum(added[i] for i in indices) if used_recovery else None)
            coverage["package_native_coverage_px"] = sum(added) if used_recovery else None
        actual = candidate_actual if verdict == PASS else None
        quality = quality_report(source, candidate, actual, branch=kinematic_audit["delivered_prop_mode"],
                                 reasons=reasons, slots=list(indices), dual=verdict == PASS)
        quality["coarse"] = coarse
        raw_observed_slots = [observed[i].foreground for i in indices]
        if verdict == PASS:
            merged_native = dual_recomp
            merged_source = "recomposited_dual_tracks"
        else:
            merged_native = purified_fgs
            merged_source = "purified_merged_fallback"
    if plate_contract is not None:
        kinematic_audit["plate_contract_sha256"] = plate_contract.fingerprint()
        kinematic_audit["plate_low_confidence_frames"] = list(plate_low_confidence_frames)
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
            fps=rd_base_hz if use_rd else 8.,
            ground_y=ground,
            actor_origins=(origin, finish),
            sweep=sweep,
            clean_native_sweep=clean_sweep,
            verdict=verdict,
            raw_comparator=raw_observed_slots,
            merged_source=merged_source,
            color_focus=change_support(p0, p1) if kin.get("motion") == "in_place" else None,
            hold_ticks=rd_hold_ticks if use_rd else None,
            base_hz=rd_base_hz if use_rd else None,
            clock_version=1 if use_rd else None,
        )
        with ZipFile(folder.parent / "delivery.zip", "w", ZIP_DEFLATED) as z:
            for file in sorted(folder.rglob("*")):
                if file.is_file():
                    z.write(file, file.relative_to(folder).as_posix())
        verified, _, _ = inspect_delivery(folder.parent / "delivery.zip")
        if verified["stage"]["source_indices"] != list(indices) or verified["verdict"] != verdict:
            raise ValueError("交付包与候选分支或采样时钟不一致")
        if use_rd:
            st = verified["stage"]
            if (
                verified["format"] != "coip-dual-track-v2"
                or st.get("hold_ticks") != rd_hold_ticks
                or st.get("frame_durations") != rd_hold_ticks
                or st.get("base_hz") != rd_base_hz
                or st.get("total_ticks") != rd_total_ticks
                or verified["dual_tracks_playable"] != (verdict == PASS)
            ):
                raise ValueError("交付包 v2 变拍时钟或分支身份与已审曝光表不一致")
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
