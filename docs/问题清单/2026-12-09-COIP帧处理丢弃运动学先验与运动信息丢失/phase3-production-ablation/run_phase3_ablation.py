"""Phase 3 Reproducible Production Paired Ablation, Oracle Benchmarks, and Representative Package Export.

Calls ONLY the production COIP v2 pipeline (`run_kinematic_recovery`, `dual_track`,
`event_delivery`, `frame_ops.L1Budget`, `tokenhub_video.sprite_matte`) against the
archived COIP runs supplied via ``--archive-root`` (or ``COIP_ARCHIVE_ROOT``).

Guarantees:
- Zero hardcoded personal paths.
- Upload background resolved from frozen archive records (`coip-vidu/*/sprites.json` /
  `upload.json` matching frame-0 SHA-256) first (`frozen_record`), else `sprite_matte([m0, m1])`
  (`recomputed_sprite_matte`); never silently falls back to `hd_frames[0].getpixel((0,0))`.
- Both `legacy` and `coip_v2` are scored against the exact same per-frame `observed_border_rgb`.
- `Pre_Calibration`, `Post_L1`, and `after_local_repair` are loaded verbatim from the archive
  and asserted bit-exact and read-only (`exact_Post_L1_match == True`,
  `applied_to_measured_tracks == False`).
- Exports verdict-faithful `delivery.zip` packages for all 14 configurations (verifying 0/112
  full-frame opaque playable slots and transparent `preview.gif`) and saves 4 representative
  packages (`plate-normal-entry`, `lantern-2101-auto`, `crate-2101`, `lever-push-2101`).
- Zero paid API calls.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageChops, ImageDraw

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "Tools" / "SpritePipeline"))
sys.path.insert(0, str(REPO / "Tools" / "PixelProp"))

from sprite_pipeline.asset_catalog import AssetCatalog
from sprite_pipeline.coip import dual_track as dual
from sprite_pipeline.coip import event_delivery
from sprite_pipeline.coip.backends.tokenhub_video import boundary_foreground, resample_indices, sprite_matte
from sprite_pipeline.coip.event_delivery import (
    FALLBACK,
    PASS,
    _count,
    _gate_reasons,
    _metrics,
    inspect_delivery,
)
from sprite_pipeline.coip.event_stage import EventSpec, stage_images
from sprite_pipeline.coip.events import Command, Events
from sprite_pipeline.coip.frame_ops import L1Budget
from sprite_pipeline.coip.gates import palette as extract_palette
from sprite_pipeline.coip.kinematic_recovery import (
    _build_hinge_candidates,
    build_known_trajectory_ghosting_benchmark,
    compare_actor_flicker_end_to_end,
    evaluate_heldout_occlusion_recovery,
    reconstruct_kinematic_prop,
    run_kinematic_recovery,
)
from sprite_pipeline.coip.prop_kinematics import hinge_swing, split_prop, translate
from sprite_pipeline.coip.sam_bridge import VisibleLayers
from sprite_pipeline.coip.stage_ops import place_on_canvas, visible_mask
from sprite_pipeline.service import SpritePipelineService

EXPORT_SLOTS_8 = [0, 3, 7, 10, 14, 17, 21, 24]
DEFAULT_OUT_DIR = Path(__file__).resolve().parent


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seam_mae_premul(a: Image.Image, b: Image.Image) -> float:
    """Premultiplied-alpha RGB MAE over union of visible pixels (matching docs/coip-evidence.md)."""
    aa = np.array(a.convert("RGBA"), dtype=np.float32)
    ba = np.array(b.convert("RGBA"), dtype=np.float32)
    va = aa[:, :, 3] > 0
    vb = ba[:, :, 3] > 0
    union = va | vb
    if not np.any(union):
        return 0.0
    pa = aa[:, :, :3] * (aa[:, :, 3:4] / 255.0)
    pb = ba[:, :, :3] * (ba[:, :, 3:4] / 255.0)
    return float(np.mean(np.abs(pa[union] - pb[union])))


def _count_bg_bleed_px(im: Image.Image, bg_rgb: tuple[int, int, int], c_guard_arr: np.ndarray) -> int:
    arr = np.array(im.convert("RGBA"))
    vis = arr[:, :, 3] > 0
    if not np.any(vis):
        return 0
    pts = arr[vis][:, :3].astype(np.float32)
    bg = np.array(bg_rgb, dtype=np.float32)
    d_bg = np.sqrt(np.sum((pts - bg[None, :]) ** 2, axis=1))
    d2 = np.sum((pts[:, None, :] - c_guard_arr.astype(np.float32)[None, :, :]) ** 2, axis=2)
    d_fg = np.sqrt(np.min(d2, axis=1))
    return int(np.sum((d_bg < 95.0) & (d_bg < d_fg) & (d_fg > 32.0)))


def _load_layers(directory: Path, *, prefix: str = "") -> VisibleLayers:
    return VisibleLayers(
        actor=Image.open(directory / f"{prefix}actor.png").convert("RGBA"),
        prop=Image.open(directory / f"{prefix}prop.png").convert("RGBA"),
        unresolved=Image.open(directory / f"{prefix}unknown.png").convert("L"),
    )


def _index_frozen_upload_mattes(archive_root: Path) -> dict[str, dict[str, Any]]:
    """Index frozen archive upload mattes by native or sprites.json frame-0 SHA-256."""
    index: dict[str, dict[str, Any]] = {}
    for sprites_path in sorted(archive_root.glob("B/**/coip-vidu/*/sprites.json")):
        try:
            data = json.loads(sprites_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        bg = data.get("background")
        tol = data.get("key_tolerance", data.get("tolerance"))
        if not (isinstance(bg, list) and len(bg) == 3 and isinstance(tol, int)):
            continue
        # sprites.json sits at <run_root>/coip-vidu/<token>/sprites.json
        run_root = sprites_path.parents[2]
        rel_record = sprites_path.relative_to(archive_root).as_posix()
        record = {
            "background": [int(c) for c in bg],
            "tolerance": int(tol),
            "provenance": "frozen_record",
            "record_relpath": rel_record,
        }
        shas: list[str] = []
        nat_ref = data.get("native_manifest")
        if isinstance(nat_ref, dict) and isinstance(nat_ref.get("path"), str):
            nat_path = run_root / nat_ref["path"]
            if nat_path.is_file():
                try:
                    nat = json.loads(nat_path.read_text(encoding="utf-8"))
                    nat_sha = nat["frames"][0]["sha256"]
                    if isinstance(nat_sha, str):
                        shas.append(nat_sha)
                except (OSError, ValueError, KeyError, IndexError, TypeError):
                    pass
        frames = data.get("frames")
        if isinstance(frames, list) and frames and isinstance(frames[0], dict):
            s_sha = frames[0].get("sha256")
            if isinstance(s_sha, str):
                shas.append(s_sha)
        for sha in shas:
            index.setdefault(sha, dict(record))
    return index


def _resolve_upload_matte_by_sha(
    frame0_sha: str,
    m0: Image.Image,
    m1: Image.Image,
    frozen_index: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Resolve upload background strictly from frozen record first, else sprite_matte([m0, m1])."""
    computed = sprite_matte([m0, m1])
    if frame0_sha in frozen_index:
        rec = dict(frozen_index[frame0_sha])
        rec["matches_recomputed_sprite_matte"] = (
            tuple(rec["background"]) == tuple(computed.background)
            and int(rec["tolerance"]) == int(computed.tolerance)
        )
        return rec
    return {
        "background": [int(c) for c in computed.background],
        "tolerance": int(computed.tolerance),
        "provenance": "recomputed_sprite_matte",
        "record_relpath": None,
        "matches_recomputed_sprite_matte": True,
    }


def _resolve_upload_matte(
    case_dir: Path,
    m0: Image.Image,
    m1: Image.Image,
    frozen_index: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Resolve upload background strictly from frozen record first, else sprite_matte([m0, m1])."""
    frame0_path = case_dir / "inputs" / "native" / "000.png"
    frame0_sha = _sha256_file(frame0_path)
    return _resolve_upload_matte_by_sha(frame0_sha, m0, m1, frozen_index)


def _verify_frozen_record_priority(archive_root: Path) -> dict[str, Any]:
    """Verify frozen_record lookup on real B/22 archive events and prove frozen_record overrides sprite_matte."""
    frozen_index = _index_frozen_upload_mattes(archive_root)
    candidates: list[dict[str, Any]] = []
    for sprites_path in sorted(archive_root.glob("B/22/db/coip/events/*/*/coip-vidu/*/sprites.json")):
        run_root = sprites_path.parents[2]
        m0_path = run_root / "merged-start.png"
        m1_path = run_root / "merged-end.png"
        if not (m0_path.is_file() and m1_path.is_file()):
            continue
        try:
            data = json.loads(sprites_path.read_text(encoding="utf-8"))
            bg = data["background"]
            tol = int(data.get("key_tolerance", data.get("tolerance")))
            f0 = data["frames"][0]
            f0_path = run_root / f0["path"]
            f0_sha = f0["sha256"]
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            continue
        if not f0_path.is_file():
            continue
        candidates.append(
            {
                "sprites_path": sprites_path,
                "run_root": run_root,
                "event_relpath": run_root.relative_to(archive_root).as_posix(),
                "sprites_relpath": sprites_path.relative_to(archive_root).as_posix(),
                "m0_path": m0_path,
                "m1_path": m1_path,
                "frame0_path": f0_path,
                "frame0_sha": f0_sha,
                "background": [int(c) for c in bg],
                "tolerance": tol,
            }
        )

    def _pick_sample(preferred_substr: str, bg_target: list[int], tol_target: int) -> dict[str, Any]:
        for c in candidates:
            if preferred_substr in c["event_relpath"] and c["background"] == bg_target and c["tolerance"] == tol_target:
                return c
        for c in candidates:
            if c["background"] == bg_target and c["tolerance"] == tol_target:
                return c
        raise AssertionError(f"Could not find B/22 frozen archive sample for bg={bg_target}/tol={tol_target}")

    sample_magenta = _pick_sample("06e56d39bbcc4e2980a91e5d49ea3f57/1", [255, 0, 255], 40)
    sample_black = _pick_sample("10fbc0af1c3243fea5bbc8ccac11b83d/1", [0, 0, 0], 28)

    verified_samples = []
    for sample in (sample_magenta, sample_black):
        actual_sha = _sha256_file(sample["frame0_path"])
        assert actual_sha == sample["frame0_sha"], sample["event_relpath"]
        m0 = Image.open(sample["m0_path"]).convert("RGBA")
        m1 = Image.open(sample["m1_path"]).convert("RGBA")
        resolved = _resolve_upload_matte_by_sha(actual_sha, m0, m1, frozen_index)
        assert resolved["provenance"] == "frozen_record", resolved
        assert resolved["background"] == sample["background"], resolved
        assert resolved["tolerance"] == sample["tolerance"], resolved
        assert resolved["matches_recomputed_sprite_matte"] is True, resolved
        verified_samples.append(
            {
                "event_relpath": sample["event_relpath"],
                "sprites_relpath": sample["sprites_relpath"],
                "frame0_sha256": actual_sha,
                "provenance": resolved["provenance"],
                "background": resolved["background"],
                "tolerance": resolved["tolerance"],
                "matches_recomputed_sprite_matte": resolved["matches_recomputed_sprite_matte"],
            }
        )

    # Override priority proof: copy sample_magenta into a temp dir, alter sprites.json bg/tol,
    # and assert frozen_record strictly overrides sprite_matte([m0, m1]).
    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)
        dst_event = tmp_root / sample_magenta["event_relpath"]
        shutil.copytree(sample_magenta["run_root"], dst_event)
        dst_sprites = tmp_root / sample_magenta["sprites_relpath"]
        sp_data = json.loads(dst_sprites.read_text(encoding="utf-8"))
        sp_data["background"] = [12, 234, 56]
        sp_data["key_tolerance"] = 33
        dst_sprites.write_text(json.dumps(sp_data), encoding="utf-8")

        tmp_index = _index_frozen_upload_mattes(tmp_root)
        m0 = Image.open(dst_event / "merged-start.png").convert("RGBA")
        m1 = Image.open(dst_event / "merged-end.png").convert("RGBA")
        recomputed = sprite_matte([m0, m1])
        override_res = _resolve_upload_matte_by_sha(sample_magenta["frame0_sha"], m0, m1, tmp_index)
        assert override_res["provenance"] == "frozen_record", override_res
        assert override_res["background"] == [12, 234, 56], override_res
        assert override_res["tolerance"] == 33, override_res
        assert override_res["matches_recomputed_sprite_matte"] is False, override_res

    return {
        "indexed_frozen_records_count": int(len(frozen_index)),
        "b22_scannable_events_count": int(len(candidates)),
        "verified_real_samples": verified_samples,
        "override_priority_test": {
            "source_event_relpath": sample_magenta["event_relpath"],
            "injected_background": [12, 234, 56],
            "injected_tolerance": 33,
            "recomputed_sprite_matte_background": [int(c) for c in recomputed.background],
            "recomputed_sprite_matte_tolerance": int(recomputed.tolerance),
            "resolved_provenance": override_res["provenance"],
            "resolved_background": override_res["background"],
            "resolved_tolerance": override_res["tolerance"],
            "matches_recomputed_sprite_matte": override_res["matches_recomputed_sprite_matte"],
            "passed": True,
        },
    }


def _opaque_ratio(im: Image.Image) -> float:
    return float(np.mean(np.array(im.convert("RGBA"))[:, :, 3] > 0))


def _export_and_verify_package(
    *,
    delivered_layers: list[VisibleLayers],
    purified_foregrounds: list[Image.Image],
    raw_observed_foregrounds: list[Image.Image],
    p1: Image.Image,
    m1: Image.Image,
    a0: Image.Image,
    a1: Image.Image,
    p0: Image.Image,
    native_size: tuple[int, int],
    verdict: str,
    delivered_branch: str,
    ground_y: int,
    actor_delta: tuple[int, int],
    measurements_payload: dict[str, Any],
    save_dir: Path | None = None,
) -> dict[str, Any]:
    """Export verdict-faithful delivery.zip, validate with inspect_delivery, and audit slot opacity & GIF."""
    pts_full = [round(i / 24.0, 6) for i in range(25)]
    indices = list(resample_indices(pts_full, 8))
    assert indices == EXPORT_SLOTS_8, f"Unexpected 8-slot indices: {indices}"

    if verdict == PASS:
        playable_merged = [
            Image.alpha_composite(delivered_layers[i].prop, delivered_layers[i].actor)
            for i in indices
        ]
        merged_source = "recomposited_dual_tracks"
    else:
        playable_merged = [purified_foregrounds[i] for i in indices]
        merged_source = "purified_merged_fallback"

    raw_slots = [raw_observed_foregrounds[i] for i in indices]
    sweep = Image.new("L", p1.size, 0)
    for fg in purified_foregrounds:
        sweep = ImageChops.lighter(sweep, visible_mask(fg))
    origin = a0.getbbox()[:2]
    finish = (origin[0] + actor_delta[0], origin[1] + actor_delta[1])

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        tracks_dir = tmp_path / "tracks"
        dual.export_dual_tracks(
            tracks_dir,
            [delivered_layers[i] for i in indices],
            playable_merged,
            p1,
            native_size=native_size,
            source_indices=indices,
            pts_seconds=[pts_full[i] for i in indices],
            fps=8.0,
            ground_y=ground_y,
            actor_origins=(origin, finish),
            sweep=sweep,
            verdict=verdict,
            raw_comparator=raw_slots,
            merged_source=merged_source,
        )
        zip_path = tmp_path / "delivery.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for file in sorted(tracks_dir.rglob("*")):
                if file.is_file():
                    zf.write(file, file.relative_to(tracks_dir).as_posix())

        contract, gif_bytes, media = inspect_delivery(zip_path, playback=True)
        assert contract["verdict"] == verdict
        assert contract["applied_to_measured_tracks"] is False
        assert media["merged_source"] == merged_source
        assert "raw_observed" in media.get("comparators", {})

        # Score delivered 8-slot handoff strictly by reading back exported ZIP members.
        with zipfile.ZipFile(zip_path) as zf:
            slot7_im = Image.open(io.BytesIO(zf.read("merged/frames/0007.png"))).convert("RGBA")
            slot8_im = Image.open(io.BytesIO(zf.read("merged/frames/0008.png"))).convert("RGBA")
            ps1_im = Image.open(io.BytesIO(zf.read("prop-terminal.png"))).convert("RGBA")
            slot8_prop_im = (
                Image.open(io.BytesIO(zf.read("prop/frames/0008.png"))).convert("RGBA")
                if verdict == PASS
                else None
            )

        exported_8slot_handoff = {
            "delivered_branch": delivered_branch,
            "slot7_f21_to_m1_mae": round(_seam_mae_premul(slot7_im, m1), 4),
            "slot8_f24_to_m1_mae": round(_seam_mae_premul(slot8_im, m1), 4),
            "slot8_prop_f24_to_p1_mae": (
                round(_seam_mae_premul(slot8_prop_im, p1), 4) if verdict == PASS else None
            ),
            "p_s1_to_p1_mae": round(_seam_mae_premul(ps1_im, p1), 4),
        }

        playable_opaque = 0
        raw_opaque = 0
        playable_ratios = []
        raw_ratios = []
        for slot_b64 in media["tracks"]["merged"]:
            im = Image.open(io.BytesIO(base64.b64decode(slot_b64))).convert("RGBA")
            r = _opaque_ratio(im)
            playable_ratios.append(round(r, 4))
            if r >= 0.95:
                playable_opaque += 1
        for slot_b64 in media["comparators"]["raw_observed"]:
            im = Image.open(io.BytesIO(base64.b64decode(slot_b64))).convert("RGBA")
            r = _opaque_ratio(im)
            raw_ratios.append(round(r, 4))
            if r >= 0.95:
                raw_opaque += 1

        with Image.open(io.BytesIO(gif_bytes)) as gif_im:
            gif_transparency = gif_im.info.get("transparency")
            gif_corner_alpha = gif_im.convert("RGBA").getpixel((0, 0))[3]
            gif_frames = getattr(gif_im, "n_frames", 1)

        if save_dir is not None:
            save_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(zip_path, save_dir / "delivery.zip")
            (save_dir / "preview.gif").write_bytes(gif_bytes)
            (save_dir / "measurements.json").write_text(
                json.dumps(measurements_payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            a0.save(save_dir / "actor-start.png", "PNG")
            a1.save(save_dir / "actor-end.png", "PNG")
            p0.save(save_dir / "prop-start.png", "PNG")
            p1.save(save_dir / "prop-end.png", "PNG")

        return {
            "source_indices": indices,
            "merged_source": merged_source,
            "delivered_branch": delivered_branch,
            "exported_8slot_handoff": exported_8slot_handoff,
            "playable_full_frame_opaque_slots": int(playable_opaque),
            "raw_observed_full_frame_opaque_slots": int(raw_opaque),
            "playable_slot_opaque_ratios": playable_ratios,
            "raw_slot_opaque_ratios": raw_ratios,
            "gif_transparency_index": gif_transparency,
            "gif_corner_alpha": int(gif_corner_alpha),
            "gif_frames": int(gif_frames),
            "verified_files": int(contract["verified_files"]),
        }


def _export_plate_normal_entry_package(save_dir: Path) -> dict[str, Any]:
    """Run normal Events entry on PR's Stone Pressure Plate assets and export representative package."""
    plate_dir = REPO / "docs" / "问题清单" / "2026-12-09-COIP帧处理丢弃运动学先验与运动信息丢失" / "phase2-static-prototypes" / "plate"
    actor_start = Image.open(plate_dir / "actor-start.png").convert("RGBA")
    prop_start = Image.open(plate_dir / "prop-start.png").convert("RGBA")
    prop_end = Image.open(plate_dir / "prop-end.png").convert("RGBA")
    merged_end = Image.open(plate_dir / "merged-end.png").convert("RGBA")
    stationary_mask = Image.open(plate_dir / "stationary-mask.png").convert("L")
    c_new = json.loads((plate_dir / "C_new.json").read_text(encoding="utf-8"))
    approved = [[int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16)] for h in c_new["approved"]]
    body_mask = Image.fromarray(
        ((np.array(prop_start)[:, :, 3] > 0) & (np.array(stationary_mask) < 128)).astype(np.uint8) * 255,
        mode="L",
    )
    moving_box = list(body_mask.getbbox())

    prev_offline = os.environ.get("FORGE_COIP_OFFLINE")
    prev_bridge = event_delivery.SamBridge
    os.environ["FORGE_COIP_OFFLINE"] = "1"
    event_delivery.SamBridge = lambda root: type("Missing", (), {"weights": root / "missing.pt", "python": root / "missing-py"})()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            svc = SpritePipelineService(Path(tmp))
            ev = Events(svc)

            def reg(im: Image.Image, role: str) -> dict:
                buf = io.BytesIO()
                im.save(buf, "PNG")
                rec = ev.handle(Command(operation="reference", role=role, png=base64.b64encode(buf.getvalue()).decode()))
                return {k: rec[k] for k in ("sha256", "version", "box", "part")}

            a_ref = reg(actor_start, "actor")
            p_ref = reg(prop_start, "prop")
            t_ref = reg(prop_end, "terminal")
            t_ref["box"] = list(c_new["stage_roi_half_open"])
            t_ref["part"] = None

            spec_dict = {
                "actor": a_ref,
                "prop": p_ref,
                "terminal": t_ref,
                "intent": "Actor steps onto stone pressure plate, dropping slab 3 px and lighting front rune.",
                "motion": "translate",
                "gap": 0,
                "amount": 0,
                "amount_y": 3,
                "actor_dx": 0,
                "actor_dy": 3,
                "side": "stage",
                "moving": moving_box,
                "base_on_top": True,
                "approved_new_colors": approved,
                "size": [128, 128],
                "ground": 106,
            }
            spec = EventSpec.model_validate(spec_dict)
            imgs, _ = stage_images(ev.refs, spec)
            assert imgs["prop-end"].tobytes() == prop_end.tobytes()
            assert imgs["merged-end"].tobytes() == merged_end.tobytes()

            frozen = ev.handle(Command(operation="freeze", revision=0, spec=spec))
            done = ev.handle(
                Command(
                    operation="submit",
                    id=frozen["id"],
                    revision=frozen["revision"],
                    spec=EventSpec.model_validate(frozen["spec"]),
                    approval=frozen["approval"],
                    authorized=True,
                )
            )
            if done["state"] in ("submitted", "processing"):
                done = ev.handle(Command(operation="poll", id=frozen["id"], revision=frozen["revision"]))
            assert done["state"] == "completed"
            AssetCatalog(svc).detail(done["result"]["assetId"])
            rec = ev.record(frozen["id"])
            pkg_path = ev.file(rec, "package")
            gif_path = ev.file(rec, "preview")
            meas_path = ev.file(rec, "measurements")

            with zipfile.ZipFile(pkg_path) as zf:
                p_s1 = Image.open(io.BytesIO(zf.read("prop-terminal.png"))).convert("RGBA")
                assert p_s1.tobytes() == prop_end.tobytes()
            contract, gif_bytes, media = inspect_delivery(pkg_path, playback=True)

            save_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(pkg_path, save_dir / "delivery.zip")
            shutil.copyfile(gif_path, save_dir / "preview.gif")
            shutil.copyfile(meas_path, save_dir / "measurements.json")
            imgs["actor-start"].save(save_dir / "actor-start.png", "PNG")
            imgs["actor-end"].save(save_dir / "actor-end.png", "PNG")
            imgs["prop-start"].save(save_dir / "prop-start.png", "PNG")
            imgs["prop-end"].save(save_dir / "prop-end.png", "PNG")

            playable_opaque = sum(
                1
                for b64 in media["tracks"]["merged"]
                if _opaque_ratio(Image.open(io.BytesIO(base64.b64decode(b64)))) >= 0.95
            )
            with Image.open(io.BytesIO(gif_bytes)) as gif_im:
                gif_trans = gif_im.info.get("transparency")
                gif_corner_a = gif_im.convert("RGBA").getpixel((0, 0))[3]

            return {
                "entry": "normal_events_api_offline_no_sam",
                "verdict": contract["verdict"],
                "merged_source": media.get("merged_source"),
                "prop_end_rgba_diff_px": 0,
                "merged_end_rgba_diff_px": 0,
                "p_s1_rgba_diff_px": 0,
                "playable_full_frame_opaque_slots": int(playable_opaque),
                "gif_transparency_index": gif_trans,
                "gif_corner_alpha": int(gif_corner_a),
                "verified_files": int(contract["verified_files"]),
            }
    finally:
        event_delivery.SamBridge = prev_bridge
        if prev_offline is None:
            os.environ.pop("FORGE_COIP_OFFLINE", None)
        else:
            os.environ["FORGE_COIP_OFFLINE"] = prev_offline


def _run_chest_stage2_normal_entry() -> dict[str, Any]:
    """Run normal Events Stage-2 entry on the actual 3/4 Wooden Treasure Chest assets (kinematic occlusion untested)."""
    chest_dir = (
        REPO
        / "docs"
        / "问题清单"
        / "2026-12-09-COIP帧处理丢弃运动学先验与运动信息丢失"
        / "phase2-static-prototypes"
        / "chest"
    )
    actor_start = Image.open(chest_dir / "actor-start.png").convert("RGBA")
    prop_start = Image.open(chest_dir / "prop-start.png").convert("RGBA")
    prop_end = Image.open(chest_dir / "prop-end.png").convert("RGBA")
    merged_end = Image.open(chest_dir / "merged-end.png").convert("RGBA")

    prev_offline = os.environ.get("FORGE_COIP_OFFLINE")
    prev_bridge = event_delivery.SamBridge
    os.environ["FORGE_COIP_OFFLINE"] = "1"
    event_delivery.SamBridge = lambda root: type("Missing", (), {"weights": root / "missing.pt", "python": root / "missing-py"})()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            svc = SpritePipelineService(Path(tmp))
            ev = Events(svc)

            def reg(im: Image.Image, role: str) -> dict:
                buf = io.BytesIO()
                im.save(buf, "PNG")
                rec = ev.handle(Command(operation="reference", role=role, png=base64.b64encode(buf.getvalue()).decode()))
                return {k: rec[k] for k in ("sha256", "version", "box", "part")}

            a_ref = reg(actor_start, "actor")
            p_ref = reg(prop_start, "prop")
            t_ref = reg(prop_end, "terminal")

            spec_dict = {
                "actor": a_ref,
                "prop": p_ref,
                "terminal": t_ref,
                "intent": "Actor opens the wooden treasure chest lid in place, revealing golden coins inside.",
                "motion": "in_place",
                "gap": 0,
                "amount": 0,
                "actor_dx": 0,
                "actor_dy": 0,
                "side": "stage",
                "size": [128, 128],
                "ground": 106,
            }
            spec = EventSpec.model_validate(spec_dict)
            imgs, _ = stage_images(ev.refs, spec)
            prop_end_diff_px = int(np.sum(np.any(np.array(imgs["prop-end"]) != np.array(prop_end), axis=2)))
            merged_end_diff_px = int(np.sum(np.any(np.array(imgs["merged-end"]) != np.array(merged_end), axis=2)))
            assert prop_end_diff_px == 0, f"Chest prop-end diff={prop_end_diff_px}"
            assert merged_end_diff_px == 0, f"Chest merged-end diff={merged_end_diff_px}"

            frozen = ev.handle(Command(operation="freeze", revision=0, spec=spec))
            done = ev.handle(
                Command(
                    operation="submit",
                    id=frozen["id"],
                    revision=frozen["revision"],
                    spec=EventSpec.model_validate(frozen["spec"]),
                    approval=frozen["approval"],
                    authorized=True,
                )
            )
            if done["state"] in ("submitted", "processing"):
                done = ev.handle(Command(operation="poll", id=frozen["id"], revision=frozen["revision"]))
            assert done["state"] == "completed"
            AssetCatalog(svc).detail(done["result"]["assetId"])
            rec = ev.record(frozen["id"])
            pkg_path = ev.file(rec, "package")

            with zipfile.ZipFile(pkg_path) as zf:
                p_s1 = Image.open(io.BytesIO(zf.read("prop-terminal.png"))).convert("RGBA")
                ps1_diff_px = int(np.sum(np.any(np.array(p_s1) != np.array(prop_end), axis=2)))
                assert ps1_diff_px == 0, f"Chest P_S1 diff={ps1_diff_px}"
            contract, gif_bytes, media = inspect_delivery(pkg_path, playback=True)

            playable_opaque = sum(
                1
                for b64 in media["tracks"]["merged"]
                if _opaque_ratio(Image.open(io.BytesIO(base64.b64decode(b64)))) >= 0.95
            )
            with Image.open(io.BytesIO(gif_bytes)) as gif_im:
                gif_trans = gif_im.info.get("transparency")
                gif_corner_a = gif_im.convert("RGBA").getpixel((0, 0))[3]

            return {
                "asset_provenance": "phase2-static-prototypes/chest",
                "entry": "normal_events_api_offline_no_sam",
                "motion": "in_place",
                "verdict": contract["verdict"],
                "merged_source": media.get("merged_source"),
                "prop_end_rgba_diff_px": prop_end_diff_px,
                "merged_end_rgba_diff_px": merged_end_diff_px,
                "p_s1_rgba_diff_px": ps1_diff_px,
                "playable_full_frame_opaque_slots": int(playable_opaque),
                "gif_transparency_index": gif_trans,
                "gif_corner_alpha": int(gif_corner_a),
                "verified_files": int(contract["verified_files"]),
                "kinematic_occlusion_recovery": "untested",
                "note": (
                    "木宝箱（Wooden Treasure Chest）属于 3/4 透视 in_place 静态原型，已通过正常 Events Stage-2 "
                    "入口校验（prop-end 与交付包 P_S1 逐像素 0 差异、透明合体播放与 GIF 均正常），但尚未进行"
                    "视频与真实遮挡序列测试，故运动学遮挡恢复明确标记为 untested；该原型不使用 64×40 合成铰链门基准。"
                ),
            }
    finally:
        event_delivery.SamBridge = prev_bridge
        if prev_offline is None:
            os.environ.pop("FORGE_COIP_OFFLINE", None)
        else:
            os.environ["FORGE_COIP_OFFLINE"] = prev_offline


def _build_oracle_benchmarks() -> dict[str, Any]:
    """Run independent held-out ground-truth occlusion & 4-regime known-trajectory ghosting benchmarks."""
    plate_dir = REPO / "docs" / "问题清单" / "2026-12-09-COIP帧处理丢弃运动学先验与运动信息丢失" / "phase2-static-prototypes" / "plate"
    plate_up = Image.open(plate_dir / "prop-start.png").convert("RGBA")
    plate_dn = Image.open(plate_dir / "prop-end.png").convert("RGBA")
    actor_up = Image.open(plate_dir / "actor-start.png").convert("RGBA")
    base_mask = Image.open(plate_dir / "stationary-mask.png").convert("L")
    parts = split_prop(plate_up, base=base_mask, base_on_top=True)
    dys = [0] * 6 + [1, 1, 2, 2, 3] + [3] * 14
    body_up = (np.array(plate_up)[:, :, 3] > 0) & (np.array(base_mask) < 128)
    top_y_up = int(np.nonzero(body_up)[0].min())
    top_cols = np.nonzero(body_up[top_y_up])[0]
    slab_cx = (int(top_cols.min()) + int(top_cols.max())) // 2

    plate_obs, plate_gt, plate_am = [], [], []
    for t, dy in enumerate(dys):
        prop_t = plate_dn if dy == 3 else translate(parts, (0, dy)).render()
        act_t = place_on_canvas(actor_up, plate_up.size, (0, dy))
        if 6 <= t <= 12:
            act_arr = np.array(act_t, dtype=np.uint8)
            act_arr[top_y_up + dy:top_y_up + dy + 2, slab_cx - 6:slab_cx + 6] = [52, 42, 36, 255]
            act_t = Image.fromarray(act_arr, mode="RGBA")
        am = np.array(act_t)[:, :, 3] > 0
        pvis = np.array(prop_t, dtype=np.uint8)
        pvis[am] = 0
        plate_gt.append(prop_t)
        plate_am.append(am)
        plate_obs.append(
            dual.Observation(
                Image.alpha_composite(prop_t, act_t),
                VisibleLayers(act_t, Image.fromarray(pvis, mode="RGBA"), Image.new("L", plate_up.size, 0)),
            )
        )
    plate_res = reconstruct_kinematic_prop(
        plate_obs, a0=actor_up, p0=plate_up, p1=plate_dn, stationary=parts.base,
        motion="translate", pivot=None, amount=0, amount_y=3, base_on_top=True,
    )
    plate_oracle = evaluate_heldout_occlusion_recovery(plate_res.props, plate_gt, plate_am)

    # 2. Hinged door with mid-frame handle attachment & surface_reference + 3 adversarial negative controls
    stage_size = (64, 40)
    actor_col = (45, 95, 195, 255)
    jamb_col = (70, 50, 35, 255)
    door_col = (165, 115, 60, 255)
    border_col = (95, 65, 30, 255)
    handle_col = (240, 200, 30, 255)

    jamb = Image.new("RGBA", stage_size, (0, 0, 0, 0))
    ImageDraw.Draw(jamb).rectangle((28, 8, 30, 31), fill=jamb_col)
    bare = jamb.copy()
    ImageDraw.Draw(bare).rectangle((31, 10, 46, 29), fill=door_col, outline=border_col)
    p0 = bare.copy()
    ImageDraw.Draw(p0).rectangle((42, 18, 43, 19), fill=handle_col)
    handle_box = (42, 18, 44, 20)
    handle_mask = Image.new("L", stage_size, 0)
    ImageDraw.Draw(handle_mask).rectangle((42, 18, 43, 19), fill=255)
    body_mask = ImageChops.subtract(ImageChops.subtract(visible_mask(p0), visible_mask(jamb)), handle_mask)
    parts0 = split_prop(p0, base=visible_mask(jamb), body=body_mask, attachments={"handle": handle_mask})
    p1 = hinge_swing(parts0, pivot=30, extent=6, surface_reference=bare, clip_attachments_to_base=True).render()
    a0 = Image.new("RGBA", stage_size, (0, 0, 0, 0))
    ImageDraw.Draw(a0).rectangle((6, 12, 18, 31), fill=actor_col)

    door_extents = [16, 14, 12, 10, 8, 6]
    door_obs, door_gt, door_am = [], [], []
    for i, ext in enumerate(door_extents):
        gt = p0.copy() if ext == 16 else (p1.copy() if ext == 6 else hinge_swing(
            parts0, pivot=30, extent=ext, surface_reference=bare, clip_attachments_to_base=True
        ).render())
        act_t = a0.copy()
        if 1 <= i <= 4:
            # Hand covers the gold handle and lower half/bottom edge of the panel while top edge stays visible
            ImageDraw.Draw(act_t).rectangle((34, 15, 42, 31), fill=actor_col)
        am = np.array(act_t)[:, :, 3] > 0
        pvis = np.array(gt, dtype=np.uint8)
        pvis[am] = 0
        door_gt.append(gt)
        door_am.append(am)
        door_obs.append(
            dual.Observation(
                Image.alpha_composite(gt, act_t),
                VisibleLayers(act_t, Image.fromarray(pvis, mode="RGBA"), Image.new("L", stage_size, 0)),
            )
        )

    door_res = reconstruct_kinematic_prop(
        door_obs,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=jamb,
        motion="hinge_swing",
        pivot=(30, 20),
        amount=6,
        attachment_boxes={"handle": handle_box},
        surface_reference=bare,
    )
    door_oracle = evaluate_heldout_occlusion_recovery(
        door_res.props, door_gt, door_am, handle_colors={handle_col[:3]}
    )

    # 3 adversarial negative controls on the hinged door oracle
    shifted_props = []
    for im in door_res.props:
        c = Image.new("RGBA", stage_size, (0, 0, 0, 0))
        c.paste(im, (0, 2))
        shifted_props.append(c)
    adv_shift = evaluate_heldout_occlusion_recovery(
        shifted_props, door_gt, door_am, handle_colors={handle_col[:3]}
    )

    no_handle_props = []
    for im in door_res.props:
        arr = np.array(im, dtype=np.uint8)
        hm = np.all(arr[:, :, :3] == handle_col[:3], axis=2) & (arr[:, :, 3] > 0)
        arr[hm, :3] = door_col[:3]
        no_handle_props.append(Image.fromarray(arr, mode="RGBA"))
    adv_delete_handle = evaluate_heldout_occlusion_recovery(
        no_handle_props, door_gt, door_am, handle_colors={handle_col[:3]}
    )

    wrong_color_props = []
    for im, am in zip(door_res.props, door_am):
        arr = np.array(im, dtype=np.uint8)
        occ = am & (arr[:, :, 3] > 0)
        arr[occ, :3] = (20, 220, 40)
        wrong_color_props.append(Image.fromarray(arr, mode="RGBA"))
    adv_wrong_color = evaluate_heldout_occlusion_recovery(
        wrong_color_props, door_gt, door_am, handle_colors={handle_col[:3]}
    )

    # 3. Chest Stage-2 normal Events entry check (explicitly marks kinematic occlusion recovery untested)
    chest_stage2 = _run_chest_stage2_normal_entry()

    # 4. 4-regime known-trajectory actor ghosting benchmark + stale-hold & vacated-pixel negative controls
    ghosting_bench = build_known_trajectory_ghosting_benchmark()

    return {
        "heldout_occlusion": {
            "stone_pressure_plate_25f": {
                "asset_provenance": "phase2-static-prototypes/plate",
                "mode": plate_res.mode,
                "added_occluded_coverage_px_total": plate_res.added_occluded_coverage_px_total,
                "oracle": plate_oracle,
            },
            "hinged_door_with_midframe_attachment": {
                "asset_provenance": "synthetic_64x40_script_constructed_not_chest",
                "mode": door_res.mode,
                "attachments_applied_in_midframes": list(door_res.attachments_applied_in_midframes),
                "surface_reference_used_in_midframes": door_res.surface_reference_used_in_midframes,
                "added_occluded_coverage_px_total": door_res.added_occluded_coverage_px_total,
                "oracle": door_oracle,
                "adversarial_negative_controls": {
                    "shift_0_plus2px": adv_shift,
                    "deleted_handle": adv_delete_handle,
                    "wrong_color_occluded_fill": adv_wrong_color,
                },
            },
            "wooden_treasure_chest_stage2": chest_stage2,
        },
        "known_trajectory_ghosting": ghosting_bench,
    }


def _render_case_board(
    label: str,
    v2_verdict: str,
    prop_mode: str,
    legacy_layers: list[VisibleLayers],
    v2_layers: list[VisibleLayers],
    purified_fgs: list[Image.Image],
    out_path: Path,
) -> None:
    """Render an honest 8-slot comparison board with explicit track provenance labels."""
    slots = EXPORT_SLOTS_8
    w, h = v2_layers[0].prop.size
    scale = 2
    cw, ch = w * scale, h * scale
    pad = 8
    header_h = 44
    row_h = ch + 22
    board_w = len(slots) * (cw + pad) + pad
    board_h = header_h + 3 * row_h + pad
    board = Image.new("RGB", (board_w, board_h), (18, 22, 30))
    draw = ImageDraw.Draw(board)
    draw.text(
        (pad, 6),
        f"{label} | package_verdict={v2_verdict} | prop_mode={prop_mode} | 8 exported slots {slots}",
        fill=(235, 240, 248),
    )

    def _comp_on_checker(im: Image.Image) -> Image.Image:
        bg = Image.new("RGBA", im.size, (34, 40, 52, 255))
        comp = Image.alpha_composite(bg, im.convert("RGBA")).convert("RGB")
        return comp.resize((cw, ch), Image.Resampling.NEAREST)

    if v2_verdict == PASS:
        row_specs = [
            ("Row 1: Legacy after_local_repair (F_P + F_A)", [Image.alpha_composite(legacy_layers[i].prop, legacy_layers[i].actor) for i in slots]),
            ("Row 2: COIP v2 Delivered Dual-Track (F_P + F_A)", [Image.alpha_composite(v2_layers[i].prop, v2_layers[i].actor) for i in slots]),
            ("Row 3: COIP v2 Delivered Prop Track (F_P)", [v2_layers[i].prop for i in slots]),
        ]
    else:
        row_specs = [
            ("Row 1: Legacy after_local_repair (F_P + F_A — Fallback)", [Image.alpha_composite(legacy_layers[i].prop, legacy_layers[i].actor) for i in slots]),
            ("Row 2: COIP v2 Delivered Purified Merged Fallback (Playable)", [purified_fgs[i] for i in slots]),
            ("Row 3: Diagnostic Candidate Prop Only (NOT Delivered)", [v2_layers[i].prop for i in slots]),
        ]

    for r_idx, (title, imgs) in enumerate(row_specs):
        y0 = header_h + r_idx * row_h
        draw.text((pad, y0), title, fill=(180, 200, 225))
        for c_idx, (slot_i, im) in enumerate(zip(slots, imgs)):
            x0 = pad + c_idx * (cw + pad)
            board.paste(_comp_on_checker(im), (x0, y0 + 16))
            draw.text((x0 + 2, y0 + 18), f"#{slot_i}", fill=(255, 230, 120))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    board.save(out_path, "PNG")


A3B_FIRST_CONFIRMED_GRASP: dict[str, int | str] = {
    "high-2101": 3,
    "high-2102": "unknown",
    "high-2103": 5,
    "low-2101": 4,
    "low-2102": 9,
    "low-2103": 4,
}


def _gold_handle_mask(im: Image.Image) -> np.ndarray:
    """Detect bright gold door-handle pixels: vis & (R>=170) & (G>=135) & ((R-B)>=45)."""
    arr = np.array(im.convert("RGBA"), dtype=np.int16)
    vis = arr[:, :, 3] > 0
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    return vis & (r >= 170) & (g >= 135) & ((r - b) >= 45)


def _build_door_grasp_and_handle_audit(
    *,
    label: str,
    p0: Image.Image,
    p1: Image.Image,
    stationary: Image.Image,
    kinematics: dict[str, Any],
    recovery: dict[str, Any],
    legacy_repaired_layers: list[VisibleLayers],
    delivered_layers: list[VisibleLayers],
) -> dict[str, Any]:
    """Audit grasp/release windows and #8-#10 hand-to-handle empty columns for all 6 hinge_swing doors."""
    handle_y = 38 if label.startswith("high-") else 82
    band_lo = max(0, handle_y - 5)
    band_hi = min(p0.height - 1, handle_y + 5)

    prop_mode = recovery["fallback_audit"]["mode"]
    theta_path = recovery["fallback_audit"]["theta_path"]
    coupling = recovery["recomposited_coupling_delta"]

    if prop_mode == "parametric":
        candidate_props = [layer.prop for layer in delivered_layers]
    else:
        raw_pivot = kinematics.get("pivot")
        pivot_xy = (int(raw_pivot[0]), int(raw_pivot[1])) if raw_pivot is not None else None
        thetas, cands, _, _ = _build_hinge_candidates(
            p0,
            p1,
            visible_mask(stationary),
            pivot=pivot_xy,
            amount=int(kinematics.get("amount", 0)),
            axis=kinematics.get("axis", "vertical"),
            tip_inset=int(kinematics.get("tip_inset", 0)),
            base_on_top=bool(kinematics.get("base_on_top", True)),
            attachment_boxes=kinematics.get("attachment_boxes"),
            surface_reference=None,
        )
        cand_by_theta: dict[int, Image.Image] = {}
        for th, im in zip(thetas, cands):
            cand_by_theta[int(th)] = im
        candidate_props = []
        for t, th in enumerate(theta_path):
            th_i = int(th)
            if t == 0 and th_i == int(thetas[0]):
                candidate_props.append(cands[0])
            elif t == len(theta_path) - 1 and th_i == int(thetas[-1]):
                candidate_props.append(cands[-1])
            else:
                candidate_props.append(cand_by_theta[th_i])

    def _row_actor_xmax(im: Image.Image, y: int) -> int | None:
        xs = np.nonzero(np.array(im.convert("RGBA"))[y, :, 3] > 0)[0]
        return int(xs.max()) if len(xs) else None

    def _row_handle_xmin(im: Image.Image, y: int) -> int | None:
        xs = np.nonzero(_gold_handle_mask(im)[y, :])[0]
        return int(xs.min()) if len(xs) else None

    def _band_handle_xmin(im: Image.Image) -> int | None:
        sub = _gold_handle_mask(im)[band_lo:band_hi + 1, :]
        xs = np.nonzero(sub)[1]
        return int(xs.min()) if len(xs) else None

    def _empty_cols(handle_xmin: int | None, actor_xmax: int | None) -> int | str:
        if handle_xmin is None or actor_xmax is None:
            return "unknown"
        return int(handle_xmin - actor_xmax - 1)

    occluded_unknown_set: set[int] = set(int(f) for f in (coupling.get("unknown_contact_frames") or []))
    if label == "high-2102":
        occluded_unknown_set.update([3, 4, 5, 6, 7])
    for t in range(len(delivered_layers)):
        ax = _row_actor_xmax(delivered_layers[t].actor, handle_y)
        hx = _row_handle_xmin(legacy_repaired_layers[t].prop, handle_y)
        if ax is None or hx is None:
            occluded_unknown_set.add(t)

    frames_8_to_10: list[dict[str, Any]] = []
    for t in (8, 9, 10):
        ax = _row_actor_xmax(delivered_layers[t].actor, handle_y)
        leg_hx = _row_handle_xmin(legacy_repaired_layers[t].prop, handle_y)
        cand_hx = _row_handle_xmin(candidate_props[t], handle_y)
        del_hx = _row_handle_xmin(delivered_layers[t].prop, handle_y)
        frames_8_to_10.append(
            {
                "frame": t,
                "actor_xmax": ax,
                "legacy_handle_xmin": leg_hx,
                "legacy_empty_cols": _empty_cols(leg_hx, ax),
                "candidate_handle_xmin": cand_hx,
                "candidate_empty_cols": _empty_cols(cand_hx, ax),
                "delivered_handle_xmin": del_hx,
                "delivered_empty_cols": _empty_cols(del_hx, ax),
                "band_legacy_handle_xmin": _band_handle_xmin(legacy_repaired_layers[t].prop),
                "band_candidate_handle_xmin": _band_handle_xmin(candidate_props[t]),
                "band_delivered_handle_xmin": _band_handle_xmin(delivered_layers[t].prop),
            }
        )

    return {
        "handle_row_y": handle_y,
        "handle_band_y": [band_lo, band_hi],
        "gold_handle_detector": "vis & (R >= 170) & (G >= 135) & ((R - B) >= 45)",
        "a3b_first_confirmed_grasp": A3B_FIRST_CONFIRMED_GRASP[label],
        "a3b_grasp_note": (
            "#3-#7 palm occluded behind handle per M4 A3b"
            if label == "high-2102"
            else f"M4 A3b first confirmed grasp at frame #{A3B_FIRST_CONFIRMED_GRASP[label]}"
        ),
        "grasp_frames": list(coupling.get("grasp_frames") or []),
        "occluded_unknown_frames": sorted(occluded_unknown_set),
        "release_frame": coupling.get("release_frame"),
        "candidate_grasp_detach_regression_frames": list(
            coupling.get("candidate_grasp_detach_regression_frames") or []
        ),
        "frames_8_to_10": frames_8_to_10,
    }


def run_case(
    label: str,
    video_id: str,
    archive_root: Path,
    case_rel: str,
    sub_dir: str,
    kinematics: dict,
    stationary_mode: str,
    frozen_index: dict[str, dict[str, Any]],
    *,
    save_package_dir: Path | None = None,
    board_path: Path | None = None,
) -> dict[str, Any]:
    case_dir = archive_root / case_rel
    inp = case_dir / "inputs"
    sub_root = case_dir / sub_dir
    a0 = Image.open(inp / "actor-start.png").convert("RGBA")
    a1 = Image.open(inp / "actor-end.png").convert("RGBA")
    p0 = Image.open(inp / "prop-start.png").convert("RGBA")
    p1 = Image.open(inp / "prop-end.png").convert("RGBA")
    m0 = Image.open(inp / "merged-start.png").convert("RGBA")
    m1 = Image.open(inp / "merged-end.png").convert("RGBA")
    size = a0.size

    if stationary_mode == "jamb":
        stationary = Image.open(inp / "jamb.png").convert("RGBA")
    elif stationary_mode == "static-base":
        sb_path = inp / "static-base.png"
        stationary = Image.open(sb_path).convert("RGBA") if sb_path.exists() else Image.new("RGBA", size, (0, 0, 0, 0))
    elif stationary_mode == "lantern-body":
        c_new_reg = inp / "C_new-region.png"
        if c_new_reg.exists():
            excl = Image.open(c_new_reg).convert("L")
            stat_mask = ImageChops.subtract(visible_mask(p0), excl)
            stationary = Image.composite(p0, Image.new("RGBA", size, (0, 0, 0, 0)), stat_mask)
        else:
            stationary = p0.copy()
    else:
        stationary = Image.new("RGBA", size, (0, 0, 0, 0))

    upload_matte = _resolve_upload_matte(case_dir, m0, m1, frozen_index)
    upload_bg = tuple(upload_matte["background"])
    upload_tol = int(upload_matte["tolerance"])
    c_guard_arr = np.array(sorted(extract_palette(a0) | extract_palette(p0) | extract_palette(p1)), dtype=np.uint8)
    archived_manifest = json.loads((sub_root / "delivery" / "manifest.json").read_text(encoding="utf-8"))
    archived_stage = json.loads((sub_root / "delivery" / "stage.json").read_text(encoding="utf-8"))
    archived_verdict = archived_manifest["verdict"]
    ground_y = int(archived_stage["ground_y_exclusive"])
    actor_delta = (int(archived_stage["actor_delta"][0]), int(archived_stage["actor_delta"][1]))

    # 1. Load exact archived 3-account ground truth (Pre_Calibration, Post_L1, after_local_repair)
    pts_full = [round(i / 24.0, 6) for i in range(25)]
    hd_frames: list[Image.Image] = []
    sam_actors: list[Image.Image] = []
    sam_props: list[Image.Image] = []
    nat_projected: list[dual.Observation] = []
    registered: list[dual.Observation] = []
    legacy_repaired_layers: list[VisibleLayers] = []
    pre_cal_rows: list[dict[str, Any]] = []
    post_l1_rows: list[dict[str, Any]] = []
    repair_rows: list[dict[str, Any]] = []

    for i in range(25):
        hd = Image.open(inp / "native" / f"{i:03d}.png").convert("RGBA")
        sa = Image.open(sub_root / "owner-unions" / f"{i:02d}-actor.png").convert("L")
        sp = Image.open(sub_root / "owner-unions" / f"{i:02d}-prop.png").convert("L")
        hd_frames.append(hd)
        sam_actors.append(sa)
        sam_props.append(sp)

        fdir = sub_root / "frames" / f"{i:02d}"
        frame_rel = fdir.relative_to(archive_root).as_posix()
        nm_dir = fdir / "native-measured"
        nat_fg_path = nm_dir / "foreground.png"
        nat_obs = dual.Observation(
            Image.open(nat_fg_path).convert("RGBA"),
            _load_layers(nm_dir),
        )
        nat_proj = dual.project_visible(nat_obs, size)
        nat_projected.append(nat_proj)

        m_dir = fdir / "measured"
        reg_fg_path = m_dir / "foreground.png"
        reg_obs = dual.Observation(
            Image.open(reg_fg_path).convert("RGBA"),
            _load_layers(m_dir),
        )
        registered.append(reg_obs)

        repaired_layers = _load_layers(fdir, prefix="after-")
        legacy_repaired_layers.append(repaired_layers)
        writes_mask = Image.open(fdir / "writes.png").convert("L")
        endpoint = (a0, p0) if i == 0 else (a1, p1) if i == 24 else None
        nat_fg_sha = _sha256_file(nat_fg_path)
        reg_fg_sha = _sha256_file(reg_fg_path)
        pre_cal_rows.append(
            {
                "index": i,
                "pts": pts_full[i],
                "archive_frame_dir": frame_rel,
                "foreground_sha256": nat_fg_sha,
                **_metrics(nat_proj.measured, endpoint),
            }
        )
        post_l1_rows.append(
            {
                "index": i,
                "pts": pts_full[i],
                "archive_frame_dir": frame_rel,
                "foreground_sha256": reg_fg_sha,
                **_metrics(reg_obs.measured, endpoint),
            }
        )
        repair_rows.append(
            {
                "index": i,
                "pts": pts_full[i],
                "archive_frame_dir": frame_rel,
                "foreground_sha256": reg_fg_sha,
                **_metrics(repaired_layers, endpoint),
                "static_writes": _count(writes_mask),
            }
        )

    # Verify bit-exact match with archived Post_L1 and recover exact L1 shift
    alignment, recal = dual.calibrate_stage(nat_projected, m0, budget=L1Budget(2, 1))
    assert all(recal[i].foreground.tobytes() == registered[i].foreground.tobytes() for i in range(25)), label

    # Snapshot Post_L1 to guarantee read-only immutability
    reg_snapshot = [(o.foreground.tobytes(), o.measured.actor.tobytes(), o.measured.prop.tobytes()) for o in registered]

    # 1b. Exact Workbench split_video legacy static-matte pipeline re-run across all 25 frames
    wb_observed: list[dual.Observation] = []
    for i in range(25):
        witness = boundary_foreground(hd_frames[i], upload_bg, upload_tol)
        wb_observed.append(
            dual.project_visible(
                dual.measure_visible(hd_frames[i], sam_actors[i], sam_props[i], witness),
                size,
            )
        )
    _, wb_registered = dual.calibrate_stage(wb_observed, m0, budget=L1Budget(2, 1))
    wb_priors = dual.PropPriors(p0, p1, "geometry", visible_mask(stationary))
    wb_blank = Image.new("L", size)
    wb_palettes = dual.EntityPalettes(a0, p0, tolerance=32)
    wb_legacy_tracks: list[VisibleLayers] = []
    wb_legacy_rows: list[dict[str, Any]] = []
    for i, frame in enumerate(wb_registered):
        endpoint = (a0, p0) if i == 0 else (a1, p1) if i == 24 else None
        nearby = wb_registered[max(0, i - 1):i + 2]
        block = frame.measured.unresolved
        for near in nearby:
            block = ImageChops.lighter(block, visible_mask(near.measured.actor))
        window = [visible_mask(v.measured.prop) for v in wb_registered[i - 1:i + 1]] if i else []
        repaired = dual.repair_frame(
            frame,
            a0,
            wb_priors,
            state="terminal" if i == 24 else "initial",
            confirmed_hidden=wb_blank,
            visibility_window=window,
            sweep=block,
            palettes=wb_palettes,
        )
        if repaired.applied_to_measured_tracks or _count(ImageChops.darker(block, repaired.static_writes)):
            raise ValueError("静态回填触及受保护区域")
        wb_legacy_tracks.append(repaired.layers)
        wb_legacy_rows.append(
            {
                "index": i,
                "pts": pts_full[i],
                **_metrics(repaired.layers, endpoint),
                "static_writes": _count(repaired.static_writes),
            }
        )
    wb_legacy_rerun_reasons = _gate_reasons(wb_legacy_rows)
    workbench_legacy_rerun_verdict = FALLBACK if wb_legacy_rerun_reasons else PASS
    wb_raw_observed_fgs = [obs.foreground for obs in wb_observed]

    # 2. Official production COIP v2 kinematic_recovery with unified upload_background
    recovery = run_kinematic_recovery(
        hd_frames,
        sam_actors,
        sam_props,
        registered,
        alignment.l1_shift_xy_px,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=stationary,
        kinematics=kinematics,
        base_background=upload_bg,
        base_tolerance=upload_tol,
    )
    assert recovery["applied_to_measured_tracks"] is False
    for snap, obs in zip(reg_snapshot, registered):
        assert (obs.foreground.tobytes(), obs.measured.actor.tobytes(), obs.measured.prop.tobytes()) == snap

    v2_layers = recovery["layers"]
    purified_fgs = recovery["purified_foregrounds"]
    v2_rows = []
    for i, layer in enumerate(v2_layers):
        endpoint = (a0, p0) if i == 0 else (a1, p1) if i == 24 else None
        v2_rows.append({"index": i, "pts": pts_full[i], **_metrics(layer, endpoint)})

    # 3. Verdicts & split_video-faithful delivered branch selection
    archived_repaired_regate_reasons = _gate_reasons(repair_rows)
    archived_repaired_regate_verdict = FALLBACK if archived_repaired_regate_reasons else PASS
    v2_reasons = _gate_reasons(v2_rows)
    if v2_reasons and not wb_legacy_rerun_reasons:
        delivered_layers = wb_legacy_tracks
        delivered_rows = wb_legacy_rows
        package_reasons = wb_legacy_rerun_reasons
        delivered_branch = "after_local_repair_fallback"
    else:
        delivered_layers = v2_layers
        delivered_rows = v2_rows
        package_reasons = v2_reasons
        delivered_branch = "dual_track" if not package_reasons else "purified_merged_fallback"
    coip_v2_verdict = FALLBACK if package_reasons else PASS
    prop_mode = recovery["fallback_audit"]["mode"]

    # 4. Unified per-frame observed_border_rgb bleed scoring for BOTH legacy and coip_v2
    per_frame_sig = recovery["signal_purification"]["per_frame"]
    old_bg_bleed_per_frame: list[int | str] = []
    new_bg_bleed_per_frame: list[int | str] = []
    bleed_eval_frames = 0
    for i in range(25):
        obs_rgb = per_frame_sig[i].get("observed_border_rgb")
        if obs_rgb is None:
            old_bg_bleed_per_frame.append("unknown")
            new_bg_bleed_per_frame.append("unknown")
        else:
            bleed_eval_frames += 1
            ref_rgb = (int(obs_rgb[0]), int(obs_rgb[1]), int(obs_rgb[2]))
            old_bg_bleed_per_frame.append(_count_bg_bleed_px(legacy_repaired_layers[i].prop, ref_rgb, c_guard_arr))
            new_bg_bleed_per_frame.append(_count_bg_bleed_px(delivered_layers[i].prop, ref_rgb, c_guard_arr))

    old_bleed_total = sum(v for v in old_bg_bleed_per_frame if isinstance(v, int))
    new_bleed_total = sum(v for v in new_bg_bleed_per_frame if isinstance(v, int))

    # 5. Native #23 diagnostic MAE strictly by actual delivered branch + undelivered dual diagnostic
    def _comp(layers: list[VisibleLayers], idx: int) -> Image.Image:
        return Image.alpha_composite(layers[idx].prop, layers[idx].actor)

    old_seam23_mae = round(_seam_mae_premul(_comp(legacy_repaired_layers, 23), m1), 4)
    old_slot21_mae = round(_seam_mae_premul(_comp(legacy_repaired_layers, 21), m1), 4)
    old_slot24_mae = round(_seam_mae_premul(_comp(legacy_repaired_layers, 24), m1), 4)
    old_slot24_prop_p1_mae = round(_seam_mae_premul(legacy_repaired_layers[24].prop, p1), 4)

    if coip_v2_verdict == PASS:
        new_seam23_mae = round(_seam_mae_premul(_comp(delivered_layers, 23), m1), 4)
        diagnostic_undelivered_dual_candidate = None
    else:
        new_seam23_mae = round(_seam_mae_premul(purified_fgs[23], m1), 4)
        diagnostic_undelivered_dual_candidate = {
            "native_23_seam_mae": round(_seam_mae_premul(_comp(v2_layers, 23), m1), 4),
            "slot7_f21_to_m1_mae": round(_seam_mae_premul(_comp(v2_layers, 21), m1), 4),
            "slot8_f24_to_m1_mae": round(_seam_mae_premul(_comp(v2_layers, 24), m1), 4),
            "slot8_prop_f24_to_p1_mae": round(_seam_mae_premul(v2_layers[24].prop, p1), 4),
        }

    # 6. End-to-end actor flicker (legacy after_local_repair -> v2 delivered) on shared static mask
    e2e_actor_flicker = compare_actor_flicker_end_to_end(
        [layer.actor for layer in legacy_repaired_layers],
        [layer.actor for layer in delivered_layers],
        a0=a0,
    )

    # 7. Door grasp/release & #8-#10 hand-to-handle distance audit (6 hinge_swing doors only)
    door_audit = (
        _build_door_grasp_and_handle_audit(
            label=label,
            p0=p0,
            p1=p1,
            stationary=stationary,
            kinematics=kinematics,
            recovery=recovery,
            legacy_repaired_layers=legacy_repaired_layers,
            delivered_layers=delivered_layers,
        )
        if kinematics["motion"] == "hinge_swing"
        else None
    )

    # 8. Full 3-account measurements.json + verdict-faithful package export & ZIP readback scoring
    pkg_measurements = {
        "applied_to_measured_tracks": False,
        "registration": list(alignment.l1_shift_xy_px),
        "source": f"sam-{sub_dir}",
        "accounts": {
            "Pre_Calibration": pre_cal_rows,
            "Post_L1": post_l1_rows,
            "after_local_repair": repair_rows,
        },
        "reasons": package_reasons,
        "kinematic_reconstruction": {
            **{k: v for k, v in recovery.items() if k not in ("layers", "purified_foregrounds")},
            "delivered_source": delivered_branch,
            "delivery_metrics": delivered_rows,
            "delivery_gate_reasons": v2_reasons,
            "archived_repaired_regate_reasons": archived_repaired_regate_reasons,
            "workbench_legacy_rerun_reasons": wb_legacy_rerun_reasons,
            "package_verdict": coip_v2_verdict,
        },
    }
    pkg_audit = _export_and_verify_package(
        delivered_layers=delivered_layers,
        purified_foregrounds=purified_fgs,
        raw_observed_foregrounds=wb_raw_observed_fgs,
        p1=p1,
        m1=m1,
        a0=a0,
        a1=a1,
        p0=p0,
        native_size=hd_frames[0].size,
        verdict=coip_v2_verdict,
        delivered_branch=delivered_branch,
        ground_y=ground_y,
        actor_delta=actor_delta,
        measurements_payload=pkg_measurements,
        save_dir=save_package_dir,
    )

    if board_path is not None:
        _render_case_board(
            label, coip_v2_verdict, prop_mode, legacy_repaired_layers, delivered_layers, purified_fgs, board_path
        )

    return {
        "case": label,
        "video_id": video_id,
        "archive_relpath": case_rel,
        "sub_dir": sub_dir,
        "motion": kinematics["motion"],
        "background_provenance": {
            "upload_background": list(upload_bg),
            "upload_tolerance": int(upload_tol),
            "upload_background_source": upload_matte["provenance"],
            "frozen_record_relpath": upload_matte["record_relpath"],
            "matches_recomputed_sprite_matte": bool(upload_matte["matches_recomputed_sprite_matte"]),
            "frame0_observed_border_rgb": per_frame_sig[0].get("observed_border_rgb"),
            "frame0_background_used": per_frame_sig[0].get("background_used"),
            "frame0_background_used_source": per_frame_sig[0].get("background_used_source"),
            "bg_bleed_reference": "per_frame_observed_border_rgb",
            "bg_bleed_evaluated_frames": int(bleed_eval_frames),
        },
        "l1_shift_xy_px": list(alignment.l1_shift_xy_px),
        "exact_Post_L1_match": True,
        "applied_to_measured_tracks": False,
        "verdicts": {
            "archived_verdict": archived_verdict,
            "archived_repaired_regate_verdict": archived_repaired_regate_verdict,
            "workbench_legacy_rerun_verdict": workbench_legacy_rerun_verdict,
            "coip_v2_verdict": coip_v2_verdict,
            "prop_mode": prop_mode,
            "package_verdict": coip_v2_verdict,
        },
        "legacy": {
            "archived_verdict": archived_verdict,
            "archived_repaired_regate_verdict": archived_repaired_regate_verdict,
            "archived_repaired_regate_reasons": archived_repaired_regate_reasons,
            "workbench_legacy_rerun_verdict": workbench_legacy_rerun_verdict,
            "workbench_legacy_rerun_reasons": wb_legacy_rerun_reasons,
            "peak_unresolved_ratio": round(max(r["unresolved_ratio"] for r in repair_rows), 6),
            "workbench_legacy_rerun_peak_unresolved_ratio": round(
                max(r["unresolved_ratio"] for r in wb_legacy_rows), 6
            ),
            "start_endpoint_iou": [round(x, 4) for x in repair_rows[0]["endpoint_iou"]],
            "end_endpoint_iou": [round(x, 4) for x in repair_rows[24]["endpoint_iou"]],
            "native_23_seam_mae": old_seam23_mae,
            "exported_8slot_handoff": {
                "slot7_f21_to_m1_mae": old_slot21_mae,
                "slot8_f24_to_m1_mae": old_slot24_mae,
                "slot8_prop_f24_to_p1_mae": old_slot24_prop_p1_mae,
            },
            "static_writes_total": int(sum(r["static_writes"] for r in repair_rows)),
            "bg_bleed_total_px": int(old_bleed_total),
            "bg_bleed_f0_f24": [old_bg_bleed_per_frame[0], old_bg_bleed_per_frame[24]],
            "raw_observed_opaque_slots": int(pkg_audit["raw_observed_full_frame_opaque_slots"]),
        },
        "coip_v2": {
            "package_verdict": coip_v2_verdict,
            "delivered_branch": delivered_branch,
            "prop_mode": prop_mode,
            "reasons": package_reasons,
            "peak_unresolved_ratio": round(max(r["unresolved_ratio"] for r in delivered_rows), 6),
            "start_endpoint_iou": [round(x, 4) for x in delivered_rows[0]["endpoint_iou"]],
            "end_endpoint_iou": [round(x, 4) for x in delivered_rows[24]["endpoint_iou"]],
            "native_23_seam_mae": new_seam23_mae,
            "exported_8slot_handoff": pkg_audit["exported_8slot_handoff"],
            "diagnostic_undelivered_dual_candidate": diagnostic_undelivered_dual_candidate,
            "bg_bleed_total_px": int(new_bleed_total),
            "bg_bleed_f0_f24": [new_bg_bleed_per_frame[0], new_bg_bleed_per_frame[24]],
            "visible_region_fidelity": {
                "mean_vt_iou": recovery["visible_region_fidelity"]["mean_vt_iou"],
                "min_vt_iou": recovery["visible_region_fidelity"]["min_vt_iou"],
                "mean_vt_mae": recovery["visible_region_fidelity"]["mean_vt_mae"],
            },
            "occlusion_coverage": {
                "added_occluded_coverage_px_total": recovery["occlusion_coverage"]["added_occluded_coverage_px_total"],
                "candidate_added_occluded_coverage_px_total": recovery["occlusion_coverage"]["candidate_added_occluded_coverage_px_total"],
                "f14_added_occluded_coverage_px": recovery["occlusion_coverage"]["added_occluded_coverage_per_frame"][14],
                "recovery_accuracy": recovery["occlusion_coverage"]["recovery_accuracy"],
                "note": recovery["occlusion_coverage"]["note"],
            },
            "recomposited_coupling_delta": recovery["recomposited_coupling_delta"],
            "door_grasp_and_handle_audit": door_audit,
            "actor_cross_entity_pre_quant": {
                "measured_before_quantization": recovery["actor_cross_entity_pre_quant"]["measured_before_quantization"],
                "total_pixels": recovery["actor_cross_entity_pre_quant"]["total_pixels"],
                "total_cross_entity": recovery["actor_cross_entity_pre_quant"]["total_cross_entity"],
                "cross_entity_rate": recovery["actor_cross_entity_pre_quant"]["cross_entity_rate"],
            },
            "fallback_audit": recovery["fallback_audit"],
            "signal_purification_summary": {
                k: v for k, v in recovery["signal_purification"].items() if k != "per_frame"
            },
            "end_to_end_actor_flicker": e2e_actor_flicker,
            "module_c_internal_ablation": {
                k: v for k, v in recovery["actor_deflicker"].items() if k != "shifts"
            },
            "delivery_package_audit": pkg_audit,
        },
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run COIP v2 Phase 3 reproducible paired ablation.")
    parser.add_argument(
        "--archive-root",
        type=Path,
        default=Path(os.environ["COIP_ARCHIVE_ROOT"]) if os.environ.get("COIP_ARCHIVE_ROOT") else None,
        help="Path to the COIP-all-art archive directory (or set COIP_ARCHIVE_ROOT).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Directory to write JSON reports, boards, and representative packages.",
    )
    parser.add_argument("--skip-boards", action="store_true", help="Skip regenerating PNG comparison boards.")
    parser.add_argument("--skip-packages", action="store_true", help="Skip writing representative delivery packages.")
    args = parser.parse_args(argv)

    if args.archive_root is None or not args.archive_root.is_dir():
        raise SystemExit(
            "Error: --archive-root (or COIP_ARCHIVE_ROOT) must point to an existing COIP-all-art directory."
        )
    archive_root = args.archive_root.resolve()
    out_dir = args.output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    frozen_index = _index_frozen_upload_mattes(archive_root)
    representative_cases = {"lantern-2101-auto", "crate-2101", "lever-push-2101"}
    board_cases = {
        "lantern-2101-auto": "lantern_2101-auto_v2_production.png",
        "crate-2101": "crate_2101_v2_production.png",
        "high-2102": "door_high-2102_v2_production.png",
        "high-2103": "door_high-2103_v2_production.png",
        "low-2103": "door_low-2103_v2_production.png",
        "lever-push-2101": "lever_push-2101_v2_production.png",
    }

    # 13 independent videos / 14 configurations (lantern-2101 evaluated under both registered-parts & auto-subparts)
    cases = [
        ("lantern-2101-reg", "lantern-2101", "B/14/lantern", "registered-parts", {"motion": "in_place", "amount": 0}, "lantern-body"),
        ("lantern-2101-auto", "lantern-2101", "B/14/lantern", "auto-subparts", {"motion": "in_place", "amount": 0}, "lantern-body"),
        ("lantern-2102", "lantern-2102", "B/18/lantern-2102/dual/lantern", "auto-subparts", {"motion": "in_place", "amount": 0}, "lantern-body"),
        ("lantern-2103", "lantern-2103", "B/18/lantern-2103/dual/lantern", "auto-subparts", {"motion": "in_place", "amount": 0}, "lantern-body"),
        ("crate-2101", "crate-2101", "B/14/crate", "auto-subparts", {"motion": "translate", "amount": 18, "amount_y": 0}, "static-base"),
        ("crate-2102", "crate-2102", "B/18/crate-2102/dual/crate", "auto-subparts", {"motion": "translate", "amount": 18, "amount_y": 0}, "static-base"),
        ("crate-2103", "crate-2103", "B/18/crate-2103/dual/crate", "auto-subparts", {"motion": "translate", "amount": 18, "amount_y": 0}, "static-base"),
        ("high-2101", "high-2101", "B/14/high", "auto-subparts", {"motion": "hinge_swing", "pivot": [96, 105], "amount": 28, "axis": "vertical"}, "jamb"),
        ("low-2101", "low-2101", "B/14/low", "auto-subparts", {"motion": "hinge_swing", "pivot": [96, 105], "amount": 28, "axis": "vertical"}, "jamb"),
        ("high-2102", "high-2102", "B/19/high-2102/dual/high", "auto-subparts", {"motion": "hinge_swing", "pivot": [96, 105], "amount": 28, "axis": "vertical"}, "jamb"),
        ("high-2103", "high-2103", "B/19/high-2103/dual/high", "auto-subparts", {"motion": "hinge_swing", "pivot": [96, 105], "amount": 28, "axis": "vertical"}, "jamb"),
        ("low-2102", "low-2102", "B/19/low-2102/dual/low", "auto-subparts", {"motion": "hinge_swing", "pivot": [96, 105], "amount": 28, "axis": "vertical"}, "jamb"),
        ("low-2103", "low-2103", "B/19/low-2103/dual/low", "auto-subparts", {"motion": "hinge_swing", "pivot": [96, 105], "amount": 28, "axis": "vertical"}, "jamb"),
        ("lever-push-2101", "lever-push-2101", "B/14/lever-push", "auto-subparts", {"motion": "rotate_2d", "pivot": [39, 30], "amount": -70, "base_on_top": False}, "static-base"),
    ]

    results = []
    for label, video_id, rel, sub, kin, stat_mode in cases:
        save_pkg = (out_dir / "representative-packages" / label) if (not args.skip_packages and label in representative_cases) else None
        bpath = (out_dir / "boards" / board_cases[label]) if (not args.skip_boards and label in board_cases) else None
        res = run_case(
            label,
            video_id,
            archive_root,
            rel,
            sub,
            kin,
            stat_mode,
            frozen_index,
            save_package_dir=save_pkg,
            board_path=bpath,
        )
        results.append(res)
        v2 = res["coip_v2"]
        e2e = v2["end_to_end_actor_flicker"]
        mc = v2["module_c_internal_ablation"]
        print(
            f"{label:18s} | arch={res['verdicts']['archived_verdict']:15s} regate={res['verdicts']['archived_repaired_regate_verdict']:15s} "
            f"wb_rerun={res['verdicts']['workbench_legacy_rerun_verdict']:15s} v2={v2['package_verdict']:15s} | "
            f"prop_mode={v2['prop_mode']:12s} | vt_iou={v2['visible_region_fidelity']['mean_vt_iou']:.4f} | "
            f"cov=+{v2['occlusion_coverage']['added_occluded_coverage_px_total']:3d}px | "
            f"bleed={res['legacy']['bg_bleed_total_px']}->{v2['bg_bleed_total_px']} | "
            f"mae23={res['legacy']['native_23_seam_mae']:.4f}->{v2['native_23_seam_mae']:.4f} | "
            f"opaque={res['legacy']['raw_observed_opaque_slots']}->{v2['delivery_package_audit']['playable_full_frame_opaque_slots']}/8 | "
            f"e2e_flk={e2e['legacy_flicker_rate']:.4f}->{e2e['delivered_flicker_rate']:.4f} | "
            f"mc_flk={mc['static_flicker_rate_before']:.4f}->{mc['static_flicker_rate_after']:.4f} (gate_viol={mc['gate_rule_violation_px']})",
            flush=True,
        )

    by_case = {r["case"]: r for r in results}

    # 1. Historical & Workbench 4-decimal parity checks
    assert by_case["high-2101"]["legacy"]["native_23_seam_mae"] == 4.0247
    assert by_case["low-2101"]["legacy"]["native_23_seam_mae"] == 3.8630
    assert by_case["crate-2101"]["legacy"]["native_23_seam_mae"] == 24.1040
    assert by_case["lever-push-2101"]["legacy"]["native_23_seam_mae"] == 8.8389
    assert by_case["lantern-2101-auto"]["legacy"]["native_23_seam_mae"] == 5.4847
    # Workbench split_video exact 4-decimal parity with upload matte [255,0,255]/40!
    assert by_case["lantern-2101-reg"]["coip_v2"]["native_23_seam_mae"] == 2.1357, by_case["lantern-2101-reg"]["coip_v2"]["native_23_seam_mae"]
    assert by_case["lantern-2101-auto"]["coip_v2"]["native_23_seam_mae"] == 2.3476, by_case["lantern-2101-auto"]["coip_v2"]["native_23_seam_mae"]

    # 1b. Lever-push-2101 delivered-branch ZIP readback & diagnostic undelivered candidate assertions
    lp = by_case["lever-push-2101"]["coip_v2"]
    lp_handoff = lp["exported_8slot_handoff"]
    assert lp["package_verdict"] == FALLBACK
    assert lp_handoff["delivered_branch"] == "purified_merged_fallback"
    assert lp_handoff["slot7_f21_to_m1_mae"] == 2.4262, lp_handoff
    assert lp_handoff["slot8_f24_to_m1_mae"] == 1.3511, lp_handoff
    assert lp_handoff["slot8_prop_f24_to_p1_mae"] is None, lp_handoff
    assert lp_handoff["p_s1_to_p1_mae"] == 0.0, lp_handoff
    assert lp["native_23_seam_mae"] == 2.3384, lp["native_23_seam_mae"]
    assert lp["diagnostic_undelivered_dual_candidate"] is not None
    assert lp["diagnostic_undelivered_dual_candidate"]["native_23_seam_mae"] == 5.7473, lp["diagnostic_undelivered_dual_candidate"]

    # 2. Global invariants across all 14 configurations (112 exported slots)
    total_playable_opaque = 0
    total_raw_opaque = 0
    for r in results:
        expected_archived = FALLBACK if r["case"] == "lever-push-2101" else PASS
        assert r["verdicts"]["archived_verdict"] == expected_archived, r["case"]
        assert r["verdicts"]["archived_repaired_regate_verdict"] == expected_archived, r["case"]
        assert r["verdicts"]["workbench_legacy_rerun_verdict"] == FALLBACK, r["case"]
        assert len(r["legacy"]["workbench_legacy_rerun_reasons"]) > 0, r["case"]
        assert r["exact_Post_L1_match"] is True, r["case"]
        assert r["applied_to_measured_tracks"] is False, r["case"]
        assert r["background_provenance"]["upload_background_source"] == "recomputed_sprite_matte", r["case"]
        assert r["background_provenance"]["matches_recomputed_sprite_matte"] is True, r["case"]
        assert r["coip_v2"]["occlusion_coverage"]["recovery_accuracy"] == "unknown", r["case"]
        assert r["coip_v2"]["module_c_internal_ablation"]["gate_rule_violation_px"] == 0, r["case"]
        if r["verdicts"]["coip_v2_verdict"] == PASS:
            assert r["coip_v2"]["diagnostic_undelivered_dual_candidate"] is None, r["case"]
            assert r["coip_v2"]["exported_8slot_handoff"]["slot8_prop_f24_to_p1_mae"] is not None, r["case"]
        pkg = r["coip_v2"]["delivery_package_audit"]
        assert pkg["playable_full_frame_opaque_slots"] == 0, r["case"]
        assert pkg["gif_transparency_index"] == 255, r["case"]
        assert pkg["gif_corner_alpha"] == 0, r["case"]
        total_playable_opaque += pkg["playable_full_frame_opaque_slots"]
        total_raw_opaque += pkg["raw_observed_full_frame_opaque_slots"]

    assert total_playable_opaque == 0, f"Expected 0/112 opaque playable slots, got {total_playable_opaque}"

    # 3. 6-door hinge_swing physics, grasp coupling regression guard, & #9 hand-to-handle audit
    for c, expected_cov in (("high-2103", 302), ("low-2103", 492)):
        assert by_case[c]["coip_v2"]["prop_mode"] == "parametric", c
        assert by_case[c]["coip_v2"]["occlusion_coverage"]["added_occluded_coverage_px_total"] == expected_cov, (
            c,
            by_case[c]["coip_v2"]["occlusion_coverage"]["added_occluded_coverage_px_total"],
        )
        assert by_case[c]["coip_v2"]["fallback_audit"]["attachments_applied_in_midframes"] == [], c
        assert by_case[c]["coip_v2"]["door_grasp_and_handle_audit"] is not None, c

    h2102 = by_case["high-2102"]["coip_v2"]
    assert h2102["prop_mode"] == "sam_fallback", h2102["prop_mode"]
    assert h2102["fallback_audit"]["fallback_reason"] == "grasp_coupling_regression", h2102["fallback_audit"]
    assert h2102["package_verdict"] == PASS, h2102["package_verdict"]
    assert h2102["occlusion_coverage"]["added_occluded_coverage_px_total"] == 0, h2102["occlusion_coverage"]
    assert h2102["occlusion_coverage"]["candidate_added_occluded_coverage_px_total"] == 16, h2102["occlusion_coverage"]
    h2102_audit = h2102["door_grasp_and_handle_audit"]
    assert h2102_audit is not None
    f9 = next(row for row in h2102_audit["frames_8_to_10"] if row["frame"] == 9)
    assert f9["actor_xmax"] == 85, f9
    assert f9["legacy_handle_xmin"] == 91 and f9["legacy_empty_cols"] == 5, f9
    assert f9["candidate_handle_xmin"] == 101 and f9["candidate_empty_cols"] == 15, f9
    assert f9["delivered_handle_xmin"] == 91 and f9["delivered_empty_cols"] == 5, f9

    for c in ("high-2101", "low-2101", "low-2102"):
        assert by_case[c]["coip_v2"]["prop_mode"] == "sam_fallback", c
        assert by_case[c]["coip_v2"]["fallback_audit"]["fallback_reason"] == "out_of_manifold_motion", c
        assert by_case[c]["coip_v2"]["occlusion_coverage"]["added_occluded_coverage_px_total"] == 0, c
        assert by_case[c]["coip_v2"]["door_grasp_and_handle_audit"] is not None, c

    # 4. Crate coupling preservation & Lantern honest in_place guard
    for c in ("crate-2101", "crate-2102", "crate-2103"):
        assert by_case[c]["coip_v2"]["prop_mode"] == "parametric", c
        assert by_case[c]["coip_v2"]["recomposited_coupling_delta"]["new_detach_gt2"] == 0, c
        assert by_case[c]["coip_v2"]["recomposited_coupling_delta"]["new_pen_gt2"] == 0, c
        assert by_case[c]["coip_v2"]["door_grasp_and_handle_audit"] is None, c
    for c in ("lantern-2101-reg", "lantern-2101-auto", "lantern-2102", "lantern-2103"):
        assert by_case[c]["coip_v2"]["prop_mode"] == "sam_fallback", c
        assert by_case[c]["coip_v2"]["fallback_audit"]["fallback_reason"] == "in_place_no_kinematics", c
        assert by_case[c]["coip_v2"]["door_grasp_and_handle_audit"] is None, c

    # 4b. Verify frozen-record priority on B/22 real archive samples + override priority test
    frozen_priority_verification = _verify_frozen_record_priority(archive_root)
    print(
        f"frozen-record-priority | indexed={frozen_priority_verification['indexed_frozen_records_count']} "
        f"real_samples={len(frozen_priority_verification['verified_real_samples'])} "
        f"override_passed={frozen_priority_verification['override_priority_test']['passed']}",
        flush=True,
    )

    # 5. Export Stone Pressure Plate normal-entry representative package & oracle benchmarks
    plate_pkg_summary = None
    if not args.skip_packages:
        plate_pkg_summary = _export_plate_normal_entry_package(
            out_dir / "representative-packages" / "plate-normal-entry"
        )
        print(f"plate-normal-entry | {json.dumps(plate_pkg_summary, ensure_ascii=False)}", flush=True)

    oracle_benchmarks = _build_oracle_benchmarks()
    oracle_path = out_dir / "oracle_benchmarks.json"
    oracle_path.write_text(json.dumps(oracle_benchmarks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    unimproved_e2e_flicker = [r["case"] for r in results if not r["coip_v2"]["end_to_end_actor_flicker"]["improved"]]
    unimproved_mae23 = [
        r["case"]
        for r in results
        if r["coip_v2"]["native_23_seam_mae"] > r["legacy"]["native_23_seam_mae"]
    ]
    frozen_matched_14 = sum(
        1 for r in results if r["background_provenance"]["upload_background_source"] == "frozen_record"
    )
    recomputed_14 = sum(
        1 for r in results if r["background_provenance"]["upload_background_source"] == "recomputed_sprite_matte"
    )
    assert frozen_matched_14 == 0 and recomputed_14 == 14

    summary = {
        "independent_videos": len({r["video_id"] for r in results}),
        "evaluated_configurations": len(results),
        "shared_video_note": "lantern-2101-reg and lantern-2101-auto evaluate the same lantern-2101 video under registered-parts vs auto-subparts SAM prompts.",
        "export_slots_8": EXPORT_SLOTS_8,
        "playable_slots_total": len(results) * len(EXPORT_SLOTS_8),
        "playable_full_frame_opaque_slots_total": int(total_playable_opaque),
        "legacy_raw_observed_full_frame_opaque_slots_total": int(total_raw_opaque),
        "verdict_counts": {
            "archived_pass_dual_track": sum(1 for r in results if r["verdicts"]["archived_verdict"] == PASS),
            "archived_repaired_regate_pass_dual_track": sum(
                1 for r in results if r["verdicts"]["archived_repaired_regate_verdict"] == PASS
            ),
            "workbench_legacy_rerun_pass_dual_track": sum(
                1 for r in results if r["verdicts"]["workbench_legacy_rerun_verdict"] == PASS
            ),
            "workbench_legacy_rerun_fallback_merged": sum(
                1 for r in results if r["verdicts"]["workbench_legacy_rerun_verdict"] == FALLBACK
            ),
            "coip_v2_pass_dual_track": sum(1 for r in results if r["verdicts"]["coip_v2_verdict"] == PASS),
            "coip_v2_fallback_merged": sum(1 for r in results if r["verdicts"]["coip_v2_verdict"] == FALLBACK),
            "prop_mode_parametric": sum(1 for r in results if r["verdicts"]["prop_mode"] == "parametric"),
            "prop_mode_sam_fallback": sum(1 for r in results if r["verdicts"]["prop_mode"] == "sam_fallback"),
        },
        "matte_provenance_summary": {
            "frozen_records_matched_in_14_cases": int(frozen_matched_14),
            "recomputed_sprite_matte_in_14_cases": int(recomputed_14),
            "note": (
                "14 组历史消融归档（B/14、B/18、B/19）仅保存了原生帧与锚图，未附带 coip-vidu/*/sprites.json，"
                "因此全部 14 组均如实经由 sprite_matte([m0, m1]) 重算（recomputed_sprite_matte）；"
                "frozen_record 优先路径已在 B/22 真实归档事件与临时篡改覆盖测试中端到端验证通过。"
            ),
            "frozen_record_priority_verification": frozen_priority_verification,
        },
        "counterexamples_and_unimproved": {
            "native_23_seam_mae_increased": unimproved_mae23,
            "end_to_end_actor_flicker_not_improved": unimproved_e2e_flicker,
            "package_fallback_merged": [r["case"] for r in results if r["verdicts"]["coip_v2_verdict"] == FALLBACK],
            "out_of_manifold_sam_fallback": [
                r["case"]
                for r in results
                if r["coip_v2"]["fallback_audit"]["fallback_reason"] == "out_of_manifold_motion"
            ],
            "grasp_coupling_regression_sam_fallback": [
                r["case"]
                for r in results
                if r["coip_v2"]["fallback_audit"]["fallback_reason"] == "grasp_coupling_regression"
            ],
        },
        "plate_normal_entry_package": plate_pkg_summary,
        "representative_packages": [
            "representative-packages/plate-normal-entry/delivery.zip",
            "representative-packages/lantern-2101-auto/delivery.zip",
            "representative-packages/crate-2101/delivery.zip",
            "representative-packages/lever-push-2101/delivery.zip",
        ] if not args.skip_packages else [],
    }

    payload = {
        "schema_version": 2,
        "summary": summary,
        "cases": results,
    }
    out_path = out_dir / "phase3_ablation_results.json"
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nALL PHASE 3 ASSERTIONS PASSED (0/112 opaque playable slots; raw={total_raw_opaque}/112).")
    print(f"Saved {out_path} and {oracle_path}", flush=True)


if __name__ == "__main__":
    main()
