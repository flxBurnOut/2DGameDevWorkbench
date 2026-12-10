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
from .kinematic_recovery import purify_merged_sequence, run_kinematic_recovery
from .sam_bridge import SamBridge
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
        stage = json.loads(get(manifest["S"]))
        size = tuple(stage["size"])
        indices, pts = stage["source_indices"], stage["pts_seconds"]
        count = len(indices)
        delta = [b-a for a,b in zip(stage["actor_origin_start"], stage["actor_origin_end"], strict=True)]
        if (len(size) != 2 or min(size) < 1 or max(size) > 1024 or not 1 <= count <= 256
                or not 0 < stage["fps"] <= 240 or len(pts) != count or sorted(pts) != pts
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
            for index, item in enumerate(track["frames"], 1):
                if item["path"] != f"frames/{index:04}.png":
                    raise ValueError("交互包帧序错误")
                frames.append(raster(get(item, prefix)))
            get(track["spritesheet"], prefix)
            gif = get(track["preview"], prefix)
            if role == "merged":
                preview = gif
            if playback:
                if role == "raw_observed":
                    comparators["raw_observed"] = frames
                elif role == "merged" or manifest["verdict"] == PASS:
                    tracks[role] = frames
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


def split_video(root, token, anchors, ground, actor_delta, *, kinematics=None):
    """Track at native resolution, retain measurement and L1, then repair only a copy."""
    native = read_json(root / "coip-video" / (token + ".json"))
    frames = [FileRef.model_validate(f) for f in native["frames"]]
    pts = native["pts_seconds"]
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
    legacy_gate_reasons = _gate_reasons(accounts[ACCOUNTS[-1]])
    delivered_tracks = tracks
    reasons = list(base_reasons) + list(legacy_gate_reasons)
    recovery = None
    if tracking:
        recovery = run_kinematic_recovery(
            hd_frames,
            sam_actor_masks,
            sam_prop_masks,
            registered,
            alignment.l1_shift_xy_px,
            a0=a0,
            p0=p0,
            p1=p1,
            stationary=anchors.get("stationary"),
            surface_reference=anchors.get("surface-reference"),
            kinematics=kinematics,
            base_background=tuple(matte["background"]),
            base_tolerance=matte["tolerance"],
        )
        if recovery.get("applied_to_measured_tracks") is not False:
            raise ValueError("运动学重建不能写入测量层")
        recovered_layers = recovery["layers"]
        delivery_metrics = []
        for i, layers in enumerate(recovered_layers):
            endpoint = (a0, p0) if i == 0 else (a1, p1) if i == len(recovered_layers)-1 else None
            delivery_metrics.append(dict(index=i, pts=pts[i], **_metrics(layers, endpoint)))
        v2_gate_reasons = _gate_reasons(delivery_metrics)
        kinematic_audit = {
            k: v for k, v in recovery.items() if k not in ("layers", "purified_foregrounds")
        }
        kinematic_audit["delivery_metrics"] = delivery_metrics
        kinematic_audit["delivery_gate_reasons"] = v2_gate_reasons
        kinematic_audit["legacy_gate_reasons"] = legacy_gate_reasons
        # Never regress a passing legacy delivery into FALLBACK_MERGED.
        if v2_gate_reasons and not legacy_gate_reasons:
            kinematic_audit["delivered_source"] = "after_local_repair_fallback"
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
            "fallback_audit": {
                "mode": "sam_fallback",
                "fallback_reason": "missing_sam_runtime",
                "motion": (kinematics or {}).get("motion", "in_place"),
            },
        }
    verdict = FALLBACK if reasons else PASS
    indices = resample_indices(pts, 8)
    raw_observed_slots = [observed[i].foreground for i in indices]
    if verdict == PASS:
        playable_merged = [
            Image.alpha_composite(delivered_tracks[i].prop, delivered_tracks[i].actor)
            for i in indices
        ]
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
        playable_merged = [purified_fgs[i] for i in indices]
        merged_source = "purified_merged_fallback"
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
            verdict=verdict,
            raw_comparator=raw_observed_slots,
            merged_source=merged_source,
        )
        with ZipFile(folder.parent / "delivery.zip", "w", ZIP_DEFLATED) as z:
            for file in sorted(folder.rglob("*")):
                if file.is_file():
                    z.write(file, file.relative_to(folder).as_posix())
        (folder.parent / "delivery.zip").replace(root / "delivery.zip")
    return dict(accounts=accounts, reasons=reasons, registration=list(alignment.l1_shift_xy_px),
                source="sam-auto-subparts" if tracking else "merged-only",
                kinematic_reconstruction=kinematic_audit)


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
