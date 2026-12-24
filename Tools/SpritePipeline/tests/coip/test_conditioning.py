"""Offline tests for Route A Phase 1: upstream conditioning, Template T, immutable studio plate
contract, strict HTTP/live isolation (R2-H4), tamper detection, and 4-consumer plate-aware keying.

Zero network access, zero paid calls (paid_calls == 0).
"""
from __future__ import annotations

import ast
import base64
from fractions import Fraction
import hashlib
import io
import json
from pathlib import Path
import socket
import subprocess

import httpx
import numpy as np
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
import pytest

from sprite_pipeline.api_app import create_api
from sprite_pipeline.coip import cli, conditioning, event_delivery, event_stage, event_video, vidu_cli
from sprite_pipeline.coip.backends.tokenhub_video import (
    VIDU,
    SpritePostprocess,
    SpriteVideo,
    TokenHubVideoBackend,
    boundary_foreground,
    extract_video_frames,
    pixelize_video,
)
from sprite_pipeline.coip.conditioning import (
    DEFAULT_MAX_PROMPT_CHARS,
    DEFAULT_STUDIO_FLOOR,
    DEFAULT_STUDIO_HORIZON,
    DEFAULT_STUDIO_WALL,
    BackgroundPlateContract,
    ConditioningProfile,
    RouteAResearchConditioningOptions,
    RouteAResearchConditioningRequest,
    boundary_foreground_plate,
    build_studio_plate_contract,
    compile_conditioning_prompt,
    compose_anchor_on_plate,
    find_conserved_plate_holes,
    has_duplicate_cue,
    narrow_band_unmix_plate,
    render_studio_plate,
    select_studio_palette,
    verify_native_plate_bytes,
)
from sprite_pipeline.coip.contracts import FileRef
from sprite_pipeline.coip.event_stage import EventSpec, References, stage_images, stage_research_preview
from sprite_pipeline.coip.events import Command, Events
from sprite_pipeline.coip.interaction_policy import InteractionPolicy
from sprite_pipeline.coip.kinematic_recovery import (
    purify_and_project_hd_frame,
    purify_merged_sequence,
    run_kinematic_recovery,
)
from sprite_pipeline.coip import dual_track as dual
from sprite_pipeline.coip.ledger import ExperimentLedger, LedgerConflict
from sprite_pipeline.coip.vidu_export import export_sprites
from sprite_pipeline.service import SpritePipelineService


@pytest.fixture(autouse=True)
def strict_offline_guard(monkeypatch):
    """Fail immediately on any external socket or real HTTP transport."""
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected external network call during offline Phase 1 test")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.delenv("TOKENHUB_API_KEY", raising=False)
    monkeypatch.setenv("FORGE_COIP_OFFLINE", "1")


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_sprite(color: tuple[int, int, int, int], box: tuple[int, int, int, int], size=(32, 32)) -> bytes:
    im = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(im).rectangle(box, fill=color)
    return _png_bytes(im)


def _encode_rgb_clip(path: Path, frames: list[Image.Image], fps: int = 8) -> Path:
    w, h = frames[0].size
    raw = b"".join(im.convert("RGB").tobytes() for im in frames)
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe",
            "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", f"{w}x{h}",
            "-framerate", str(fps), "-i", "pipe:0",
            "-an", "-c:v", "libx264rgb", "-crf", "0", "-threads", "1", "-y", str(path),
        ],
        input=raw,
        capture_output=True,
        timeout=45,
        check=True,
    )
    return path


def _setup_workspace_and_draft(tmp_path: Path):
    service = SpritePipelineService(tmp_path)
    ws = Events(service)
    actor_data = _make_sprite((40, 175, 65, 255), (4, 6, 14, 25))
    prop_data = _make_sprite((45, 95, 215, 255), (4, 6, 14, 25))
    a_rec = ws.handle(Command(operation="reference", role="actor", png=base64.b64encode(actor_data).decode()))
    p_rec = ws.handle(Command(operation="reference", role="prop", png=base64.b64encode(prop_data).decode()))
    draft = dict(
        actor={k: a_rec[k] for k in ("sha256", "version", "box", "part")},
        prop={k: p_rec[k] for k in ("sha256", "version", "box", "part")},
        size=[64, 48],
        ground=40,
        intent="The actor pushes the blue crate to the right.",
        amount=8,
        actor_dx=8,
        gap=2,
    )
    return service, ws, draft


# ---------------------------------------------------------------------------
# 1. Zero V3 Imports & G1 Legacy Serialization / Fingerprint Bit-Identity
# ---------------------------------------------------------------------------


def test_conditioning_has_zero_v3_imports():
    path = Path(conditioning.__file__)
    tree = ast.parse(path.read_text(encoding="utf8"))
    forbidden_v3 = {
        "interleaving_25d", "visibility_atlas", "pixel_restoration",
        "v3_observation", "pipeline_v3", "upstream_scaffolding",
        "rhythm_distiller", "micro_state_machine",
    }
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.update(node.module.split("."))
            for alias in node.names:
                imported.add(alias.name)
    assert not (imported & forbidden_v3), f"Forbidden V3 imports found: {imported & forbidden_v3}"


def test_g1_legacy_serialization_and_fingerprints_unchanged(tmp_path):
    _, _, draft = _setup_workspace_and_draft(tmp_path)
    spec = EventSpec.model_validate(draft)
    dumped = spec.model_dump(mode="json")
    assert set(dumped.keys()) == {
        "actor", "prop", "terminal", "intent", "motion", "gap", "amount",
        "actor_dx", "actor_dy", "moving", "pivot", "side", "size", "ground", "sample",
    }
    for forbidden_key in ("conditioning", "background_mode", "prompt_template", "research_offline", "plate_contract"):
        assert forbidden_key not in dumped

    # Legacy VideoSession omits conditioning and ground_y when defaulted to None
    zero_sha = "a" * 64
    session = vidu_cli.VideoSession(
        id="legacy-job",
        plan_sha256=zero_sha,
        source_plan_sha256=None,
        literal=True,
        orientations={},
    )
    session_dump = session.model_dump(mode="json")
    assert "conditioning" not in session_dump
    assert "ground_y" not in session_dump
    assert "interaction" not in session_dump
    expected_canonical = json.dumps(
        session_dump, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
    ).encode()
    assert session.fingerprint() == hashlib.sha256(expected_canonical).hexdigest()

    # Legacy TokenHubVideoBackend.variant unchanged
    mock_backend = TokenHubVideoBackend(tmp_path)
    assert mock_backend.variant == "tokenhub-video/mock-wire-v1"
    vidu_backend = TokenHubVideoBackend(tmp_path, model=VIDU, duration=1, literal_prompt="Push right.")
    expected_options = (1, "540p", False, None, 512, 40, None, None, "Push right.")
    expected_hash = hashlib.sha256(
        json.dumps(expected_options, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()
    assert vidu_backend.variant == f"tokenhub-video/vidu-v1/{VIDU}/{expected_hash}"

    # Legacy SpriteVideo omits plate_contract_sha256 when None
    ref = FileRef(path="coip-video/test.json", sha256=zero_sha)
    frame_ref = FileRef(path="coip-media/f.png", sha256=zero_sha)
    sv = SpriteVideo(
        native_manifest=ref, width=32, height=32, fps=8.0, span=(0, 1),
        frames=(frame_ref,), source_indices=(0,), background=(0, 200, 0),
        key_tolerance=32, palette=None, foreground_masks=None,
    )
    sv_dump = sv.model_dump(mode="json")
    assert "plate_contract_sha256" not in sv_dump
    assert "processing" not in sv_dump


# ---------------------------------------------------------------------------
# 2. Strict Offline/Research Isolation (HTTP /v1/interaction-events + Live CLI)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_top_field", [
    {"conditioning": {"prompt_template": "T"}},
    {"research_offline": True},
    {"background_mode": "neutral_studio"},
    {"prompt_template": "T"},
    {"plate_contract": {}},
    {"schema_version": "route-a-research-conditioning-v1"},
])
def test_http_interaction_events_rejects_top_level_route_a_fields(tmp_path, bad_top_field):
    service, _, draft = _setup_workspace_and_draft(tmp_path)
    client = TestClient(create_api(service=service))
    payload = {"operation": "preview", "spec": draft, **bad_top_field}
    resp = client.post("/v1/interaction-events", json=payload)
    assert resp.status_code == 422


@pytest.mark.parametrize("bad_spec_field", [
    {"conditioning": {"prompt_template": "T"}},
    {"research_offline": True},
    {"background_mode": "neutral_studio"},
    {"prompt_template": "T"},
    {"plate_contract": {}},
])
def test_http_interaction_events_rejects_nested_spec_route_a_fields(tmp_path, bad_spec_field):
    service, _, draft = _setup_workspace_and_draft(tmp_path)
    client = TestClient(create_api(service=service))
    payload = {"operation": "preview", "spec": {**draft, **bad_spec_field}}
    resp = client.post("/v1/interaction-events", json=payload)
    assert resp.status_code == 422


def test_research_gate_rejects_live_backend_live_cli_and_non_offline(tmp_path, capsys, monkeypatch):
    service, ws, draft = _setup_workspace_and_draft(tmp_path)
    # 1. Request schema strictly rejects research_offline=False
    with pytest.raises(ValueError):
        RouteAResearchConditioningRequest(research_offline=False, spec=draft)

    # 2. Backend constructor rejects Route A conditioning without MockTransport
    with pytest.raises(ValueError, match="offline mock/fixture transports"):
        TokenHubVideoBackend(tmp_path, model=VIDU, conditioning=ConditioningProfile())

    # 3. Live vidu CLI rejects --conditioning or --ground-y without --research-offline + --mock-video
    img_path = tmp_path / "a.png"
    img_path.write_bytes(_make_sprite((220, 120, 40, 255), (4, 4, 16, 16), size=(32, 24)))
    for extra_args in (
        ["--conditioning", ConditioningProfile().canonical_json()],
        ["--ground-y", "20"],
        ["--research-offline"],
        ["--research-offline", "--conditioning", ConditioningProfile().canonical_json()],
    ):
        rc = cli.main([
            "--root", str(tmp_path / "cli_reject"), "vidu", "preview",
            "--id", "reject-live", "--first", str(img_path), "--prompt", "Move right.",
            *extra_args,
        ])
        assert rc == 1
        err_payload = json.loads(capsys.readouterr().err)
        assert "research-offline" in err_payload["error"] or "mock-video" in err_payload["error"]

    # 4. event_video.prepare_research rejects when FORGE_COIP_OFFLINE is not "1"
    req = RouteAResearchConditioningRequest(spec=draft)
    images, preview = stage_images(ws.refs, req.spec)
    monkeypatch.setenv("FORGE_COIP_OFFLINE", "0")
    with pytest.raises(PermissionError, match="FORGE_COIP_OFFLINE=1"):
        event_video.prepare_research(tmp_path / "live_reject", "ev1", req, images, preview)


# ---------------------------------------------------------------------------
# 3. Unified Template T Prompt Compiler (All 4 Motions + Single cue() + <=950)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("motion,kwargs,expected_fragment", [
    ("translate", {}, "plant the hands against the object"),
    ("rotate_2d", {}, "along one smooth arc about the pivot"),
    ("in_place", {}, "Keep the feet and device planted"),
    (
        "hinge_swing",
        {"axis": "vertical", "pivot": (30, 40), "amount": 14, "target": (42, 32), "target_end": (44, 32)},
        "vertical hinge fixed at (30,40)",
    ),
    (
        "hinge_swing",
        {"axis": "horizontal", "pivot": (20, 18), "amount": -10},
        "Swing the leaf upward across the horizontal hinge by 10 px",
    ),
])
def test_template_t_compiles_all_four_motion_families(motion, kwargs, expected_fragment):
    prompt = compile_conditioning_prompt("The hero operates the prop", motion, **kwargs)
    assert expected_fragment in prompt
    assert "continuous full-body side view" in prompt
    assert len(prompt) <= DEFAULT_MAX_PROMPT_CHARS


def test_template_t_hinge_validation_and_single_cue_composition():
    # hinge_swing requires registered pivot and nonzero extent
    with pytest.raises(ValueError, match="pivot"):
        compile_conditioning_prompt("Open the door.", "hinge_swing", axis="vertical", pivot=None, amount=12)
    with pytest.raises(ValueError, match="nonzero"):
        compile_conditioning_prompt("Open the door.", "hinge_swing", axis="vertical", pivot=(10, 20), amount=0)
    with pytest.raises(ValueError, match="hinge_swing"):
        compile_conditioning_prompt("Push box.", "translate", template="T+hinge")

    # T+hinge succeeds for hinge_swing and binds endpoints
    p_hinge = compile_conditioning_prompt(
        "Open the hatch", "hinge_swing", template="T+hinge",
        axis="vertical", pivot=(24, 36), amount=12, target=(34, 28), target_end=(36, 28),
    )
    assert "Guide the grip point from (34,28) to (36,28)" in p_hinge
    assert len(p_hinge) <= DEFAULT_MAX_PROMPT_CHARS

    # Combined with InteractionPolicy.cue() ONCE, never duplicated
    policy = InteractionPolicy(
        version=1, contact=(0.2, 0.8), response=(0.3, 0.6), max_delay_ms=250,
        send_timing=True, contact_first=True,
    )
    combined = compile_conditioning_prompt("Push the cart right", "translate", interaction=policy)
    cue = policy.cue()
    assert cue in combined
    assert combined.count(cue) == 1
    assert not has_duplicate_cue(combined, policy)
    assert len(combined) <= DEFAULT_MAX_PROMPT_CHARS

    # Passing an already-cued prompt does not double-append cue()
    combined_again = compile_conditioning_prompt(combined, "translate", template="literal", interaction=policy)
    assert combined_again.count(cue) == 1


def test_prompt_length_950_boundary_and_pre_freeze_overflow_rejection():
    policy = InteractionPolicy(
        version=1, contact=(0.2, 0.8), response=(0.3, 0.6), max_delay_ms=250,
        send_timing=True, contact_first=True,
    )
    # Build an exact 950-char literal prompt + cue and a 951-char overflow
    cue = policy.cue()
    overhead = 1 + len(cue)  # "\n" + cue
    exact_intent = "a" * (950 - overhead)
    ok_prompt = compile_conditioning_prompt(exact_intent, "translate", template="literal", interaction=policy)
    assert len(ok_prompt) == 950

    overflow_intent = "a" * (951 - overhead)
    with pytest.raises(ValueError, match="exceeds maximum 950"):
        compile_conditioning_prompt(overflow_intent, "translate", template="literal", interaction=policy)

    # Template T + long intent + cue() overflow rejected pre-freeze
    long_intent = "Push the heavy timber supply cart across the workshop floor " * 6
    with pytest.raises(ValueError, match="exceeds maximum 950"):
        compile_conditioning_prompt(long_intent, "translate", template="T", interaction=policy)


# ---------------------------------------------------------------------------
# 4. Rectangular Stage ground_y, Boundary ground_y, Shared Plate & Palette Fallback
# ---------------------------------------------------------------------------


def test_rectangular_studio_plate_ground_y_boundaries_and_shared_anchors():
    # Rectangular stage (96 x 64) with changing anchor bounding boxes (actor-only upward shift)
    a_start = Image.new("RGBA", (96, 64), (0, 0, 0, 0))
    ImageDraw.Draw(a_start).rectangle((16, 20, 30, 51), fill=(40, 160, 70, 255))
    a_end = Image.new("RGBA", (96, 64), (0, 0, 0, 0))
    # Actor shifted up and right -> different bottom bbox, yet MUST share the exact same frozen plate!
    ImageDraw.Draw(a_end).rectangle((32, 12, 46, 43), fill=(40, 160, 70, 255))

    contract, native_plate, plate_bytes, _ = build_studio_plate_contract(
        [a_start, a_end], ground_y=52, min_short_side=256
    )
    assert contract.native_size == (96, 64)
    assert contract.ground_y == 52
    assert contract.palette.wall == DEFAULT_STUDIO_WALL
    assert contract.palette.floor == DEFAULT_STUDIO_FLOOR
    assert contract.palette.horizon == DEFAULT_STUDIO_HORIZON
    assert contract.palette.fallback_used is False
    assert contract.decode_transform.scale == 4
    assert contract.upload_size == (384, 256)

    arr = np.asarray(native_plate)
    assert tuple(arr[0, 0]) == DEFAULT_STUDIO_WALL
    assert tuple(arr[51, 95]) == DEFAULT_STUDIO_WALL
    assert tuple(arr[52, 0]) == DEFAULT_STUDIO_HORIZON
    assert tuple(arr[52, 95]) == DEFAULT_STUDIO_HORIZON
    assert tuple(arr[53, 0]) == DEFAULT_STUDIO_FLOOR
    assert tuple(arr[63, 95]) == DEFAULT_STUDIO_FLOOR

    # Both anchors share exact same frozen plate pixels outside sprites
    up0 = compose_anchor_on_plate(a_start, native_plate, scale=1)
    up1 = compose_anchor_on_plate(a_end, native_plate, scale=1)
    assert up0.getpixel((0, 52)) == up1.getpixel((0, 52)) == DEFAULT_STUDIO_HORIZON
    assert up0.getpixel((90, 60)) == up1.getpixel((90, 60)) == DEFAULT_STUDIO_FLOOR

    # Verify plate bytes integrity check passes
    verified = verify_native_plate_bytes(contract, plate_bytes)
    assert verified.tobytes() == native_plate.tobytes()

    # Boundary ground_y values: 0, h-1, h
    pal = contract.palette
    p_zero = np.asarray(render_studio_plate((40, 20), 0, pal))
    assert tuple(p_zero[0, 0]) == DEFAULT_STUDIO_HORIZON
    assert tuple(p_zero[1, 0]) == DEFAULT_STUDIO_FLOOR

    p_last = np.asarray(render_studio_plate((40, 20), 19, pal))
    assert tuple(p_last[18, 0]) == DEFAULT_STUDIO_WALL
    assert tuple(p_last[19, 0]) == DEFAULT_STUDIO_HORIZON

    p_full = np.asarray(render_studio_plate((40, 20), 20, pal))
    assert tuple(p_full[0, 0]) == DEFAULT_STUDIO_WALL
    assert tuple(p_full[19, 0]) == DEFAULT_STUDIO_WALL

    with pytest.raises(ValueError):
        render_studio_plate((40, 20), 21, pal)


def test_palette_collision_avoidance_fallback():
    # Exact collision with default wall color (214, 221, 230)
    colliding_palette = {(214, 221, 230), (185, 198, 213), (30, 40, 50)}
    pal_fb = select_studio_palette(colliding_palette, allow_palette_fallback=True)
    assert pal_fb.fallback_used is True
    assert pal_fb.min_palette_gap_before == 0
    assert pal_fb.min_palette_gap_after >= 16
    assert pal_fb.wall != DEFAULT_STUDIO_WALL

    # When fallback is disabled, default palette is kept faithfully
    pal_fixed = select_studio_palette(colliding_palette, allow_palette_fallback=False)
    assert pal_fixed.fallback_used is False
    assert pal_fixed.wall == DEFAULT_STUDIO_WALL


# ---------------------------------------------------------------------------
# 5. Plate-Aware Keying vs Scalar (Studio Floor, Near-Wall Sprite, Bounded Drift, Displaced Horizon)
# ---------------------------------------------------------------------------


def test_plate_keying_vs_scalar_on_studio_floor_near_wall_and_drift():
    # Build 64x48 native stage with ground_y=36 and a near-wall sprite (6 levels from wall!)
    near_wall_coat = (208, 215, 224)  # exactly 6 levels below wall (214, 221, 230)
    boot_color = (52, 42, 38)
    anchor = Image.new("RGBA", (64, 48), (0, 0, 0, 0))
    draw = ImageDraw.Draw(anchor)
    draw.rectangle((20, 12, 34, 30), fill=(*near_wall_coat, 255))  # upper body against wall
    draw.rectangle((22, 31, 32, 42), fill=(*boot_color, 255))  # boots crossing horizon & standing on floor

    # Force default studio palette (allow_palette_fallback=False) to exercise H01-like near-wall protection
    contract, native_plate, _, src_pal = build_studio_plate_contract(
        [anchor], ground_y=36, min_short_side=192, allow_palette_fallback=False
    )
    scale = contract.decode_transform.scale
    hd = compose_anchor_on_plate(anchor, native_plate, scale=scale)
    gt_fg = np.asarray(anchor.resize(hd.size, Image.Resampling.NEAREST).getchannel("A")) > 0

    # Legacy scalar keying against wall color fails catastrophically on the floor (distance = 29 > 18)
    scalar_mask = np.asarray(boundary_foreground(hd, DEFAULT_STUDIO_WALL, 18)) > 127
    floor_false_positives_scalar = int(np.sum(scalar_mask & (~gt_fg)))
    assert floor_false_positives_scalar > 1000

    # Plate-aware keying cleanly keys wall + horizon + floor AND preserves the 6-level near-wall coat!
    plate_res = boundary_foreground_plate(hd, contract, native_plate, foreground_palette=src_pal)
    plate_mask = np.asarray(plate_res.foreground_mask) > 127
    assert plate_res.sufficient_confidence is True
    assert plate_res.status == "separated"
    assert np.array_equal(plate_mask, gt_fg)

    # Apply bounded independent per-region drift (wall +10/-8/+6, floor -12/+9/-7) + 1-px horizon AA blur
    drifted = np.asarray(hd, dtype=np.int16).copy()
    h_row = 36 * scale
    bg_gt = ~gt_fg
    wall_bg = bg_gt.copy()
    wall_bg[h_row:, :] = False
    floor_bg = bg_gt.copy()
    floor_bg[: h_row + scale, :] = False
    drifted[wall_bg] = np.clip(drifted[wall_bg] + np.array([10, -8, 6]), 0, 255)
    drifted[floor_bg] = np.clip(drifted[floor_bg] + np.array([-12, 9, -7]), 0, 255)
    # Blend a 1-px AA transition row right above the horizon
    aa_row = max(0, h_row - 1)
    aa_bg = bg_gt[aa_row]
    drifted[aa_row, aa_bg] = (
        (np.array(DEFAULT_STUDIO_WALL) + np.array([10, -8, 6]) + np.array(DEFAULT_STUDIO_HORIZON)) // 2
    )
    drifted_img = Image.fromarray(drifted.astype(np.uint8), mode="RGB")

    drift_res = boundary_foreground_plate(drifted_img, contract, native_plate, foreground_palette=src_pal)
    assert drift_res.sufficient_confidence is True
    assert drift_res.status == "drift_compensated"
    assert drift_res.wall_drift_max == 10
    assert drift_res.floor_drift_max == 12
    drift_mask = np.asarray(drift_res.foreground_mask) > 127
    # Exact foreground preserved and background (including drifted floor and AA horizon) cleanly removed
    assert int(np.sum(drift_mask & (~gt_fg))) == 0
    assert int(np.sum(gt_fg & (~drift_mask))) == 0

    # Excessive drift (> max_drift_rgb) and large horizon displacement MUST downgrade confidence explicitly
    bad_drift = np.asarray(hd, dtype=np.int16).copy()
    bad_drift[bg_gt] = np.clip(bad_drift[bg_gt] - 60, 0, 255)
    bad_res = boundary_foreground_plate(
        Image.fromarray(bad_drift.astype(np.uint8), mode="RGB"),
        contract, native_plate, foreground_palette=src_pal,
    )
    assert bad_res.sufficient_confidence is False
    assert bad_res.status in ("excessive_drift", "low_confidence")

    # Large displaced horizon (+10 native rows -> far outside horizon_shift_px=2)
    displaced_plate = render_studio_plate((64, 48), 46, contract.palette)
    displaced_hd = compose_anchor_on_plate(anchor, displaced_plate, scale=scale)
    disp_res = boundary_foreground_plate(displaced_hd, contract, native_plate, foreground_palette=src_pal)
    assert disp_res.sufficient_confidence is False
    assert disp_res.status in ("horizon_displaced", "low_confidence")


def test_plate_aware_holes_and_narrow_band_unmix():
    # Hollow green O-ring crossing both wall and floor, with interior wall & floor holes and blended rim
    stage = (48, 48)
    sprite = Image.new("RGBA", stage, (0, 0, 0, 0))
    d = ImageDraw.Draw(sprite)
    d.rectangle((10, 10, 38, 42), fill=(30, 170, 60, 255))
    d.rectangle((18, 16, 30, 36), fill=(0, 0, 0, 0))  # interior hole spanning wall (y<30) and floor (y>30)!

    contract, native_plate, _, src_pal = build_studio_plate_contract([sprite], ground_y=30, min_short_side=144)
    scale = contract.decode_transform.scale
    hd = compose_anchor_on_plate(sprite, native_plate, scale=scale)
    hd_arr = np.asarray(hd, dtype=np.uint8).copy()
    # Contaminate one outer rim pixel on the floor with 50% blend toward floor color
    rim_y, rim_x = 38 * scale, 10 * scale
    hd_arr[rim_y, rim_x] = ((np.array([30, 170, 60]) + np.array(DEFAULT_STUDIO_FLOOR)) // 2).astype(np.uint8)
    hd_mod = Image.fromarray(hd_arr, mode="RGB")

    c_guard = np.array(sorted(src_pal), dtype=np.uint8)
    pres = boundary_foreground_plate(hd_mod, contract, native_plate, foreground_palette=c_guard)
    holes = find_conserved_plate_holes(
        hd_arr, pres.exterior_bg_mask, pres.effective_plate_rgb, pres.local_tolerance_map, c_guard
    )
    # Interior hole pixels in BOTH wall region and floor region are cleanly punched!
    assert holes[20 * scale, 24 * scale]
    assert holes[34 * scale, 24 * scale]
    assert not holes[12 * scale, 12 * scale]

    # Narrow-band plate unmix despills the floor-blended rim pixel back toward pure green
    fg_union = ~(pres.exterior_bg_mask | holes)
    unmixed_rgb, _, ustats = narrow_band_unmix_plate(
        hd_arr, fg_union, pres.effective_plate_rgb, c_guard, band_px=2
    )
    assert ustats["despilled"] >= 1
    assert np.linalg.norm(unmixed_rgb[rim_y, rim_x].astype(float) - np.array([30, 170, 60])) < 5.0


# ---------------------------------------------------------------------------
# 6. End-to-End Compile / Submit / Cached Poll / Archive Reprocessing / Tamper
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0,
                    reason="FFmpeg required")
def test_plate_contract_compile_submit_cached_poll_export_and_joint_tamper(tmp_path, capsys):
    root = tmp_path / "job"
    assets = tmp_path / "assets"
    assets.mkdir()
    a0 = Image.new("RGBA", (48, 36), (0, 0, 0, 0))
    ImageDraw.Draw(a0).rectangle((6, 10, 16, 29), fill=(40, 170, 60, 255))
    ImageDraw.Draw(a0).rectangle((18, 12, 28, 29), fill=(40, 95, 210, 255))
    a1 = Image.new("RGBA", (48, 36), (0, 0, 0, 0))
    ImageDraw.Draw(a1).rectangle((12, 10, 22, 29), fill=(40, 170, 60, 255))
    ImageDraw.Draw(a1).rectangle((24, 12, 34, 29), fill=(40, 95, 210, 255))
    (assets / "0.png").write_bytes(_png_bytes(a0))
    (assets / "1.png").write_bytes(_png_bytes(a1))

    contract, native_plate, _, _ = build_studio_plate_contract([a0, a1], ground_y=30, min_short_side=144)
    f0 = compose_anchor_on_plate(a0, native_plate, scale=contract.decode_transform.scale)
    f1 = compose_anchor_on_plate(a1, native_plate, scale=contract.decode_transform.scale)
    clip_path = _encode_rgb_clip(tmp_path / "studio.mp4", [f0, f0, f1, f1], fps=4)

    policy = InteractionPolicy(version=1, contact=(0.25, 0.75), send_timing=True, contact_first=True)
    compiled_prompt = compile_conditioning_prompt(
        "The hero pushes the blue block right", "translate", template="T", interaction=policy
    )
    profile = ConditioningProfile(research_offline=True, prompt_template="T", background_mode="neutral_studio")

    def run_cli(*args, code=0):
        rc = cli.main(["--root", str(root), "vidu", *map(str, args)])
        io_out = capsys.readouterr()
        assert rc == code, io_out.err or io_out.out
        return json.loads(io_out.err if code else io_out.out)

    # Preview freezes plate contract into compiled canvas & prevents duplicate cue()
    preview = run_cli(
        "preview", "--id", "studio1",
        "--first", assets / "0.png", "--last", assets / "1.png",
        "--prompt", compiled_prompt,
        "--duration", "2", "--seed", "2101", "--frames", "4", "--fps", "4",
        "--interaction", policy.canonical_json(),
        "--research-offline", "--conditioning", profile.canonical_json(), "--ground-y", "30",
        "--mock-video", clip_path,
    )
    step, = preview["steps"]
    token = step["approval_token"]
    req_id = step["request_id"]
    conds = {c["name"]: c["applied"] for c in step["conditions"]["conditions"]}
    assert conds["prompt"].count(policy.cue()) == 1
    assert len(conds["prompt"]) <= DEFAULT_MAX_PROMPT_CHARS
    canvas_meta = json.loads(conds["canvas"])
    assert canvas_meta["background_mode"] == "neutral_studio"
    assert canvas_meta["ground_y"] == 30
    assert canvas_meta["plate_contract_sha256"]
    assert canvas_meta["native_plate_sha256"]

    # Submit + poll + cached poll
    assert run_cli("submit", "--id", "studio1", "--approve", token)["steps"][0]["state"] == "submitted"
    assert run_cli("poll", "--id", "studio1")["steps"][0]["state"] == "completed"
    # Cached poll hit succeeds while intact
    assert run_cli("poll", "--id", "studio1")["steps"][0]["state"] == "completed"

    upload_path = root / "coip-vidu" / token / "upload.json"
    upload_data = json.loads(upload_path.read_bytes())
    assert upload_data["plate_contract"]["ground_y"] == 30
    plate_ref = FileRef.model_validate(upload_data["plate_png"])
    plate_file = root / plate_ref.path
    assert plate_file.is_file()

    sprites_path = root / "coip-vidu" / token / "sprites.json"
    sprites = SpriteVideo.model_validate_json(sprites_path.read_bytes())
    assert sprites.plate_contract_sha256 == canvas_meta["plate_contract_sha256"]

    # Verify exported sprite frames are clean transparent sprites (floor keyed out!)
    exp_dir = tmp_path / "export_ok"
    exp = run_cli("export", "--id", "studio1", "--out", exp_dir)
    assert exp["frames"] == 4
    with Image.open(exp_dir / "frames/0001.png") as sp0:
        sp0_rgba = sp0.convert("RGBA")
        # Floor corner pixel MUST be transparent (alpha == 0)
        assert sp0_rgba.getpixel((0, 35))[3] == 0
        # Wall corner pixel MUST be transparent (alpha == 0)
        assert sp0_rgba.getpixel((0, 0))[3] == 0
        # Sprite interior pixel MUST be opaque (alpha == 255)
        assert sp0_rgba.getpixel((10, 20))[3] == 255

    # Reprocess export with adaptive-key + despill works through plate archive validation
    exp_reproc = tmp_path / "export_reproc"
    reproc = run_cli("export", "--request-id", req_id, "--adaptive-key", "--despill", "0.5", "--out", exp_reproc)
    assert reproc["frames"] == 4

    # --- Adversarial Tamper Fixtures (R2-H4) ---
    orig_upload_bytes = upload_path.read_bytes()
    orig_plate_bytes = plate_file.read_bytes()
    orig_sprites_bytes = sprites_path.read_bytes()

    # Tamper 1: corrupt plate PNG -> cached poll AND export MUST fail cleanly!
    plate_file.write_bytes(b"corrupted-png-bytes")
    session, _ = vidu_cli._read_job(root, "studio1")
    ledger = ExperimentLedger(root / "ledger.db")
    plan = ledger.plan(session.plan_sha256)
    backend = vidu_cli.LocalVideoFixture(
        root, session.mock_video, model=VIDU, duration=session.duration, resolution=session.resolution,
        audio=session.audio, literal_prompt=plan.spec.prompt if session.literal else None,
        conditioning=session.conditioning, ground_y=session.ground_y,
    )
    job_id = ledger.result(req_id).provider_job_id
    with pytest.raises(LedgerConflict):
        backend.poll(job_id)
    with pytest.raises(LedgerConflict):
        export_sprites(root, req_id, tmp_path / "export_tamper1")
    plate_file.write_bytes(orig_plate_bytes)

    # Tamper 2: replace BOTH plate PNG AND upload.json together (different ground_y + matching SHA)
    alt_plate = render_studio_plate((48, 36), 24, contract.palette)
    alt_plate_bytes = _png_bytes(alt_plate)
    alt_sha = hashlib.sha256(alt_plate_bytes).hexdigest()
    alt_rel = f"coip-media/{alt_sha}.png"
    (root / alt_rel).write_bytes(alt_plate_bytes)
    tampered_upload = json.loads(orig_upload_bytes)
    tampered_upload["plate_contract"]["ground_y"] = 24
    tampered_upload["plate_contract"]["native_plate_sha256"] = alt_sha
    tampered_upload["plate_png"] = {"path": alt_rel, "sha256": alt_sha}
    upload_path.write_bytes(json.dumps(tampered_upload).encode())
    with pytest.raises(LedgerConflict):
        backend.poll(job_id)
    with pytest.raises(LedgerConflict):
        export_sprites(root, req_id, tmp_path / "export_tamper2")
    with pytest.raises(LedgerConflict):
        export_sprites(root, req_id, tmp_path / "export_tamper2_reproc", adaptive=True)
    upload_path.write_bytes(orig_upload_bytes)

    # Tamper 3: missing plate PNG -> fails cleanly
    plate_file.unlink()
    with pytest.raises(LedgerConflict):
        export_sprites(root, req_id, tmp_path / "export_tamper3")
    plate_file.write_bytes(orig_plate_bytes)

    # Tamper 4: sprites.json plate_contract_sha256 mismatch -> fails cleanly
    bad_sprites = json.loads(orig_sprites_bytes)
    bad_sprites["plate_contract_sha256"] = "0" * 64
    sprites_path.write_bytes(json.dumps(bad_sprites).encode())
    with pytest.raises(LedgerConflict):
        export_sprites(root, req_id, tmp_path / "export_tamper4")
    sprites_path.write_bytes(orig_sprites_bytes)


# ---------------------------------------------------------------------------
# 7. Full Offline Research Flow Across All 4 Consumers (incl. event_delivery + kinematic_recovery)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0,
                    reason="FFmpeg required")
def test_end_to_end_research_prepare_delivery_and_merged_purification(tmp_path, monkeypatch):
    _, ws, draft = _setup_workspace_and_draft(tmp_path)
    policy = InteractionPolicy(version=1, contact=(0.2, 0.8), send_timing=True, contact_first=True)
    req = RouteAResearchConditioningRequest(
        spec={**draft, "interaction": policy.model_dump(mode="json")},
        conditioning=RouteAResearchConditioningOptions(
            prompt_template="T",
            background_mode="neutral_studio",
            duration=2,
            seed=2101,
        ),
    )

    images, preview = stage_research_preview(ws.refs, req)
    assert preview["valid"] is True
    assert preview["ground"] == 40
    rc_meta = preview["research_conditioning"]
    assert rc_meta["compiled_prompt"].count(policy.cue()) == 1
    assert len(rc_meta["compiled_prompt"]) <= DEFAULT_MAX_PROMPT_CHARS
    assert rc_meta["plate_contract"]["ground_y"] == 40

    run_root = tmp_path / "research_run"
    run_root.mkdir()
    for key, im in images.items():
        im.save(run_root / f"{key}.png")

    prepared = event_video.prepare_research(run_root, "res-event-1", req, images, preview)
    assert prepared["offline"] is True
    assert prepared["max_paid_calls"] == 0
    assert prepared["estimated_tokens"] == 0
    assert prepared["compiled_prompt"].count(policy.cue()) == 1

    # Submit and poll offline
    token = prepared["approval_token"]
    sub = event_video.execute(run_root, "submit", "res-event-1", ["--approve", token])
    assert sub["steps"][0]["state"] == "submitted"
    polled = event_video.execute(run_root, "poll", "res-event-1")
    assert polled["steps"][0]["state"] == "completed"

    # Consumer 1 & Consumer 4: event_delivery.split_video (SAM absent -> FALLBACK_MERGED with plate purification)
    monkeypatch.setattr(
        "sprite_pipeline.coip.event_delivery.SamBridge",
        lambda root: type("MissingSam", (), {"weights": root / "missing.pt", "python": root / "missing_py"})(),
    )
    score = event_delivery.split_video(
        run_root, token, images, preview["ground"], (req.spec.actor_dx, req.spec.actor_dy),
        kinematics=preview["kinematics"],
    )
    kin_audit = score["kinematic_reconstruction"]
    assert kin_audit["package_verdict"] == event_delivery.FALLBACK
    expected_plate_fp = BackgroundPlateContract.model_validate(rc_meta["plate_contract"]).fingerprint()
    assert kin_audit["plate_contract_sha256"] == expected_plate_fp
    assert kin_audit["plate_low_confidence_frames"] == []
    sig_pur = kin_audit["signal_purification"]
    assert sig_pur["per_frame"][0]["plate_mode"] == "neutral_studio"
    assert sig_pur["per_frame"][0]["background_used_source"] == "plate_contract"

    # Inspect delivered package: merged frames must have clean transparent wall & floor!
    contract, _, media = event_delivery.inspect_delivery(run_root / "delivery.zip", playback=True)
    assert contract["verdict"] == event_delivery.FALLBACK
    merged0_bytes = base64.b64decode(media["tracks"]["merged"][0])
    with Image.open(io.BytesIO(merged0_bytes)) as m0:
        m0_rgba = m0.convert("RGBA")
        # Floor pixel at bottom-left must be transparent (no opaque floor slab!)
        assert m0_rgba.getpixel((0, 47))[3] == 0
        # Wall pixel at top-left must be transparent
        assert m0_rgba.getpixel((0, 0))[3] == 0
        # Foreground must be present
        assert m0_rgba.getchannel("A").getbbox() is not None

    # Consumer 3 direct check: purify_and_project_hd_frame + purify_merged_sequence with plate contract
    upload_data = json.loads((run_root / "coip-vidu" / token / "upload.json").read_bytes())
    plate_contract = BackgroundPlateContract.model_validate(upload_data["plate_contract"])
    plate_ref = FileRef.model_validate(upload_data["plate_png"])
    native_plate = verify_native_plate_bytes(plate_contract, plate_ref.read_bytes(run_root))
    hd0 = compose_anchor_on_plate(
        images["merged-start"], native_plate, scale=plate_contract.decode_transform.scale
    )
    purified_list, pur_summary = purify_merged_sequence(
        [hd0], (0, 0),
        a0=images["actor-start"], p0=images["prop-start"], p1=images["prop-end"],
        base_background=plate_contract.palette.wall,
        base_tolerance=plate_contract.keying.wall_tolerance,
        plate_contract=plate_contract, native_plate=native_plate,
    )
    assert pur_summary["per_frame"][0]["plate_mode"] == "neutral_studio"
    assert purified_list[0].getpixel((0, 47))[3] == 0
    assert purified_list[0].getchannel("A").getbbox() is not None

    # Consumer 3 low-confidence SAM union fallback check
    blank_sam = Image.new("L", hd0.size, 0)
    actor_sam = images["actor-start"].resize(hd0.size, Image.Resampling.NEAREST).getchannel("A")
    prop_sam = images["prop-start"].resize(hd0.size, Image.Resampling.NEAREST).getchannel("A")
    bad_hd = Image.fromarray(np.clip(np.asarray(hd0, dtype=np.int16) - 65, 0, 255).astype(np.uint8), mode="RGB")
    _, low_stats = purify_and_project_hd_frame(
        bad_hd, actor_sam, prop_sam,
        base_background=plate_contract.palette.wall,
        base_tolerance=plate_contract.keying.wall_tolerance,
        c_guard=set(conditioning._visible_colors(images["merged-start"])),
        stage_size=images["actor-start"].size,
        plate_contract=plate_contract, native_plate=native_plate,
    )
    assert low_stats["witness_fallback_sam_union"] is True
    assert low_stats["background_used_source"] == "plate_low_confidence_sam_fallback"

    # Consumer 3 full run_kinematic_recovery with SAM masks on studio plate (zero paid calls)
    hd1 = compose_anchor_on_plate(
        images["merged-end"], native_plate, scale=plate_contract.decode_transform.scale
    )
    a0_sam = images["actor-start"].resize(hd0.size, Image.Resampling.NEAREST).getchannel("A")
    p0_sam = images["prop-start"].resize(hd0.size, Image.Resampling.NEAREST).getchannel("A")
    a1_sam = images["actor-end"].resize(hd1.size, Image.Resampling.NEAREST).getchannel("A")
    p1_sam = images["prop-end"].resize(hd1.size, Image.Resampling.NEAREST).getchannel("A")
    w0 = boundary_foreground_plate(hd0, plate_contract, native_plate).foreground_mask
    w1 = boundary_foreground_plate(hd1, plate_contract, native_plate).foreground_mask
    reg = [
        dual.project_visible(dual.measure_visible(hd0, a0_sam, p0_sam, w0), images["actor-start"].size),
        dual.project_visible(dual.measure_visible(hd1, a1_sam, p1_sam, w1), images["actor-start"].size),
    ]
    rec = run_kinematic_recovery(
        [hd0, hd1], [a0_sam, a1_sam], [p0_sam, p1_sam], reg, (0, 0),
        a0=images["actor-start"], a1=images["actor-end"],
        p0=images["prop-start"], p1=images["prop-end"],
        stationary=images.get("stationary"),
        kinematics=preview["kinematics"],
        pts_seconds=[0.0, 1.0],
        base_background=plate_contract.palette.wall,
        base_tolerance=plate_contract.keying.wall_tolerance,
        plate_contract=plate_contract,
        native_plate=native_plate,
    )
    assert rec["applied_to_measured_tracks"] is False
    assert rec["signal_purification"]["per_frame"][0]["plate_mode"] == "neutral_studio"
    assert rec["signal_purification"]["per_frame"][0]["background_used_source"] == "plate_contract"

    # Consumer 1 tamper check 1: corrupting plate PNG causes event_delivery.split_video to fail cleanly
    plate_file = run_root / plate_ref.path
    orig_plate = plate_file.read_bytes()
    plate_file.write_bytes(b"bad-plate-bytes")
    with pytest.raises(LedgerConflict):
        event_delivery.split_video(
            run_root, token, images, preview["ground"], (req.spec.actor_dx, req.spec.actor_dy),
            kinematics=preview["kinematics"],
        )
    plate_file.write_bytes(orig_plate)

    # Consumer 1 tamper check 2 (R2-H4): jointly replacing BOTH upload.json AND plate_png together
    # MUST still fail in split_video() against the immutable CompiledRequest in ledger.db!
    upload_path = run_root / "coip-vidu" / token / "upload.json"
    orig_upload = upload_path.read_bytes()
    alt_plate = render_studio_plate(plate_contract.native_size, 24, plate_contract.palette)
    alt_plate_bytes = _png_bytes(alt_plate)
    alt_sha = hashlib.sha256(alt_plate_bytes).hexdigest()
    alt_rel = f"coip-media/{alt_sha}.png"
    (run_root / alt_rel).write_bytes(alt_plate_bytes)
    tampered_upload = json.loads(orig_upload)
    tampered_upload["plate_contract"]["ground_y"] = 24
    tampered_upload["plate_contract"]["native_plate_sha256"] = alt_sha
    tampered_upload["plate_png"] = {"path": alt_rel, "sha256": alt_sha}
    upload_path.write_bytes(json.dumps(tampered_upload).encode())
    with pytest.raises(LedgerConflict):
        event_delivery.split_video(
            run_root, token, images, preview["ground"], (req.spec.actor_dx, req.spec.actor_dy),
            kinematics=preview["kinematics"],
        )
    upload_path.write_bytes(orig_upload)


@pytest.mark.skipif(not subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0,
                    reason="FFmpeg required")
def test_split_video_downgrades_displaced_horizon_low_confidence_to_fallback(tmp_path, monkeypatch, capsys):
    """Low plate confidence (displaced horizon) MUST downgrade verdict to FALLBACK_MERGED even with SAM."""
    _, ws, draft = _setup_workspace_and_draft(tmp_path)
    req = RouteAResearchConditioningRequest(
        spec=draft,
        conditioning=RouteAResearchConditioningOptions(
            prompt_template="T",
            background_mode="neutral_studio",
            duration=2,
            seed=2101,
        ),
    )
    images, preview = stage_research_preview(ws.refs, req)
    assert preview["valid"] is True

    # Build a fixture clip whose horizon is displaced by -24 native rows (ground_y=16 vs registered 40)
    contract, _, _, _ = build_studio_plate_contract(
        [images["merged-start"], images["merged-end"]], ground_y=preview["ground"]
    )
    displaced_plate = render_studio_plate(contract.native_size, 16, contract.palette)
    scale = contract.decode_transform.scale
    f0 = compose_anchor_on_plate(images["merged-start"], displaced_plate, scale=scale)
    f1 = compose_anchor_on_plate(images["merged-end"], displaced_plate, scale=scale)
    clip_path = _encode_rgb_clip(tmp_path / "displaced.mp4", [f0] * 4 + [f1] * 4, fps=4)

    run_root = tmp_path / "displaced_run"
    run_root.mkdir()
    for key, im in images.items():
        im.save(run_root / f"{key}.png")

    prepared = event_video.prepare_research(
        run_root, "disp-event", req, images, preview, fixture_video=clip_path
    )
    token = prepared["approval_token"]
    assert event_video.execute(run_root, "submit", "disp-event", ["--approve", token])["steps"][0]["state"] == "submitted"
    assert event_video.execute(run_root, "poll", "disp-event")["steps"][0]["state"] == "completed"

    for adaptive in (False, True):
        target = tmp_path / f"low-confidence-{adaptive}"
        with pytest.raises(ValueError, match=r"plate_low_confidence_indices=\[0, 1, 2, 3, 4, 5, 6, 7\]"):
            export_sprites(run_root, prepared["request_id"], target, adaptive=adaptive)
        assert not target.exists()
    capsys.readouterr()
    assert cli.main(["--root", str(run_root), "vidu", "export", "--id", "disp-event",
                     "--out", str(tmp_path / "blocked")]) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["plate_low_confidence_indices"] == error["sam_recommended_indices"] == list(range(8))
    # Provide exact synthetic SAM tracking masks so SAM alone would pass dual-track;
    # low plate confidence on displaced horizon MUST still veto PASS_DUAL_TRACK -> FALLBACK_MERGED!
    native_size = f0.size
    a0_hd = images["actor-start"].resize(native_size, Image.Resampling.NEAREST).getchannel("A")
    p0_hd = images["prop-start"].resize(native_size, Image.Resampling.NEAREST).getchannel("A")
    a1_hd = images["actor-end"].resize(native_size, Image.Resampling.NEAREST).getchannel("A")
    p1_hd = images["prop-end"].resize(native_size, Image.Resampling.NEAREST).getchannel("A")

    class _FakeGrid:
        def native_mask(self, mask):
            return mask

    class _FakeTracking:
        grid = _FakeGrid()

        def owner_masks(self, _root, *, frame_index):
            return {"actor": a0_hd, "prop": p0_hd} if frame_index < 4 else {"actor": a1_hd, "prop": p1_hd}

    fake_weights = run_root / "fake_sam.pt"
    fake_py = run_root / "fake_py"
    fake_weights.write_bytes(b"ok")
    fake_py.write_bytes(b"ok")
    monkeypatch.setattr(
        "sprite_pipeline.coip.event_delivery.SamBridge",
        lambda _root: type("FakeSam", (), {"weights": fake_weights, "python": fake_py})(),
    )
    monkeypatch.setattr(
        "sprite_pipeline.coip.event_delivery.dual.track_owners",
        lambda *_args, **_kwargs: _FakeTracking(),
    )

    score = event_delivery.split_video(
        run_root, token, images, preview["ground"], (req.spec.actor_dx, req.spec.actor_dy),
        kinematics=preview["kinematics"],
    )
    kin_audit = score["kinematic_reconstruction"]
    assert kin_audit["plate_low_confidence_frames"] == list(range(8))
    assert kin_audit["package_verdict"] == event_delivery.FALLBACK
    assert kin_audit["delivered_source"] == "purified_merged_fallback"
    assert any("置信度不足" in r for r in score["reasons"])


def test_hinge_swing_research_preview_and_prepare(tmp_path):
    _, ws, draft = _setup_workspace_and_draft(tmp_path)
    hinge_spec = {
        **draft,
        "motion": "hinge_swing",
        "axis": "vertical",
        "amount": 10,
        "actor_dx": 0,
        "intent": "The actor pushes the hinged door panel open to the right.",
    }
    req = RouteAResearchConditioningRequest(
        spec=hinge_spec,
        conditioning=RouteAResearchConditioningOptions(
            prompt_template="T+hinge",
            background_mode="neutral_studio",
            duration=2,
            seed=2101,
        ),
    )
    images, preview = stage_research_preview(ws.refs, req)
    assert preview["valid"] is True
    prompt = preview["research_conditioning"]["compiled_prompt"]
    assert "vertical hinge fixed at" in prompt
    assert "rightward across the vertical hinge by 10 px" in prompt
    assert len(prompt) <= DEFAULT_MAX_PROMPT_CHARS
    assert preview["research_conditioning"]["plate_contract"]["ground_y"] == 40


# ---------------------------------------------------------------------------
# 8. Codex Review Remediation Regression Tests (CR-H2, CR-H3, CR-M1..M3, CR-L1)
# ---------------------------------------------------------------------------


def _solid_rgba_box(size: tuple[int, int], box: tuple[int, int, int, int], rgba: tuple[int, int, int, int]) -> Image.Image:
    im = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(im).rectangle([box[0], box[1], box[2] - 1, box[3] - 1], fill=rgba)
    return im


def test_cr_h2_rd_variable_hold_requires_research_offline_and_mock_video(tmp_path, capsys):
    """CR-H2: CLI vidu preview MUST reject rd_variable_hold without --research-offline + --mock-video."""
    root = tmp_path / "cli_rd_guard"
    root.mkdir()
    a0 = _solid_rgba_box((32, 32), (8, 12, 16, 28), (220, 40, 40, 255))
    a1 = _solid_rgba_box((32, 32), (14, 12, 22, 28), (220, 40, 40, 255))
    start_p = root / "start.png"
    end_p = root / "end.png"
    a0.save(start_p)
    a1.save(end_p)
    rd_policy = InteractionPolicy(version=1, contact=(0.3, 0.8), sampling="rd_variable_hold")

    # Direct dispatch raises ValueError before touching live TokenHubVideoBackend.
    with pytest.raises(ValueError, match="rd_variable_hold"):
        event_video.execute(
            root, "preview", "rd-unguarded",
            [
                "--first", "start.png", "--last", "end.png",
                "--prompt", "push crate", "--duration", "2", "--seed", "2101",
                "--interaction", rd_policy.canonical_json(),
            ],
        )

    # Full CLI entry point returns exit code 1 with the exact research-guard error (not argparse exit 2).
    rc = cli.main([
        "--root", str(root), "vidu", "preview", "--id", "rd-unguarded",
        "--first", "start.png", "--last", "end.png",
        "--prompt", "push crate", "--duration", "2", "--seed", "2101",
        "--interaction", rd_policy.canonical_json(),
    ])
    err = capsys.readouterr().err
    assert rc == 1
    assert "rd_variable_hold" in err


@pytest.mark.skipif(not subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0,
                    reason="FFmpeg required")
def test_cr_h2_and_h3_fixture_reverification_accounting_and_fail_closed_delivery(tmp_path):
    """CR-H2/CR-H3: Fixture re-verification on submit/poll, completed CLI poll tamper rejection, and fail-closed split_video."""
    _, ws, draft = _setup_workspace_and_draft(tmp_path)
    req = RouteAResearchConditioningRequest(
        spec=draft,
        conditioning=RouteAResearchConditioningOptions(
            prompt_template="T",
            background_mode="neutral_studio",
            duration=2,
            seed=2101,
        ),
    )
    images, preview = stage_research_preview(ws.refs, req)
    run_root = tmp_path / "studio_fail_closed"
    run_root.mkdir()
    for key, im in images.items():
        im.save(run_root / f"{key}.png")

    with pytest.raises(ValueError, match="ground_y|studio plate"):
        event_video.prepare_research(run_root, "fc-event", req, images, {**preview, "ground": 39})
    prepared = event_video.prepare_research(run_root, "fc-event", req, images, preview)
    token = prepared["approval_token"]

    # CR-H2: Tampering mock video fixture before submit MUST fail verification immediately!
    session, _ = vidu_cli._read_job(run_root, "fc-event")
    mock_file = run_root / session.mock_video.path
    orig_mock_bytes = mock_file.read_bytes()
    mock_file.write_bytes(b"corrupted-video-fixture")
    with pytest.raises((ValueError, LedgerConflict)):
        event_video.execute(run_root, "submit", "fc-event", ["--approve", token])
    mock_file.write_bytes(orig_mock_bytes)

    assert event_video.execute(run_root, "submit", "fc-event", ["--approve", token])["steps"][0]["state"] == "submitted"
    assert event_video.execute(run_root, "poll", "fc-event")["steps"][0]["state"] == "completed"

    # CR-H3: Completed CLI poll MUST reject a tampered plate PNG + upload.json (cannot bypass via cached preview)!
    upload_path = run_root / "coip-vidu" / token / "upload.json"
    orig_upload = upload_path.read_bytes()
    upload_data = json.loads(orig_upload)
    plate_ref = FileRef.model_validate(upload_data["plate_png"])
    plate_file = run_root / plate_ref.path
    orig_plate = plate_file.read_bytes()
    plate_file.write_bytes(b"tampered-plate-after-completion")
    with pytest.raises(LedgerConflict):
        event_video.execute(run_root, "poll", "fc-event")
    for op, arg in (("submit", ["--approve", token]), ("recover", ["--proof", "absent.json"])):
        with pytest.raises(LedgerConflict):
            event_video.execute(run_root, op, "fc-event", arg)
    plate_file.write_bytes(orig_plate)

    # CR-H3: Deleting ledger.db MUST cause split_video() to fail closed (never trust replaceable upload.json)!
    ledger_path = run_root / "ledger.db"
    orig_ledger = ledger_path.read_bytes()
    ledger_path.unlink()
    with pytest.raises(LedgerConflict):
        event_delivery.split_video(
            run_root, token, images, preview["ground"], (req.spec.actor_dx, req.spec.actor_dy),
            kinematics=preview["kinematics"],
        )

    # Even if attacker also removes plate metadata from upload.json, expect_studio=True still fails closed!
    stripped = {k: v for k, v in upload_data.items() if k not in ("plate_contract", "plate_png")}
    upload_path.write_bytes(json.dumps(stripped).encode())
    with pytest.raises(LedgerConflict):
        event_delivery._load_plate_from_upload(run_root, token, stripped)
    nested = {"research_conditioning": {"options": {"background_mode": "neutral_studio"}}}
    assert event_delivery._frozen_plate({}, nested) == (True, None)
    pinned = hashlib.sha256(upload_path.read_bytes()).hexdigest()
    with pytest.raises(LedgerConflict):
        event_delivery.publish(run_root, dict(
            anchors={k: hashlib.sha256((run_root / f"{k}.png").read_bytes()).hexdigest() for k in images},
            request={"approval_token": token, "legacy_scalar_upload_sha256": pinned},
            preview={**preview, **nested}, spec=req.spec.model_dump(mode="json")))
    with pytest.raises(LedgerConflict):
        event_delivery.split_video(
            run_root, token, images, preview["ground"], (req.spec.actor_dx, req.spec.actor_dy),
            kinematics=preview["kinematics"], expect_studio=True,
        )
    upload_path.write_bytes(orig_upload)
    ledger_path.write_bytes(orig_ledger)

    # CR-M2: Disagreement between delivery ground_y and frozen studio plate ground_y MUST be rejected!
    with pytest.raises(ValueError, match="ground_y"):
        event_delivery.split_video(
            run_root, token, images, preview["ground"] - 4, (req.spec.actor_dx, req.spec.actor_dy),
            kinematics=preview["kinematics"],
        )


def test_cr_m1_narrow_rd_policy_apply_and_expanded_wire_duplicate_cue(tmp_path):
    """CR-M1: RD narrow window passes InteractionPolicy.apply(); expanded wire duplicate cue is rejected."""
    from types import SimpleNamespace

    root = tmp_path / "m1_root"
    root.mkdir()
    _solid_rgba_box((32, 32), (2, 12, 10, 28), (220, 40, 40, 255)).save(root / "first.png")
    _solid_rgba_box((32, 32), (14, 12, 22, 28), (220, 40, 40, 255)).save(root / "last.png")
    args = SimpleNamespace(id="m1-event", first="first.png", last="last.png", prompt="push crate", frames=8, fps=8.0)

    # CR-M1: Narrow [0.48, 0.52] RD policy works in both slots(8) and apply(), while uniform still rejects it.
    narrow_rd = InteractionPolicy(version=1, contact=(0.48, 0.52), sampling="rd_variable_hold", send_timing=True)
    assert narrow_rd.slots(8) == [3, 4]
    with pytest.raises(ValueError, match="接触时窗未覆盖任何播放槽"):
        InteractionPolicy(version=1, contact=(0.48, 0.52), sampling="uniform").slots(8)
    base_plan = vidu_cli._direct_plan(root, args, canonical_ground=28)
    assert base_plan.choreography.stage.ground_y == 28
    applied = narrow_rd.apply(base_plan, literal=False)
    assert applied.spec.prompt.count(narrow_rd.cue()) == 1

    # Inject duplicate cue into phase actor_motion so expanded wire prompt duplicates it.
    dup_phase = applied.choreography.phases[0].model_copy(
        update={"actor_motion": f"{applied.choreography.phases[0].actor_motion}. {narrow_rd.cue()}"}
    )
    dup_plan = applied.model_copy(
        update={"choreography": applied.choreography.model_copy(update={"phases": (dup_phase, *applied.choreography.phases[1:])})}
    )
    backend = TokenHubVideoBackend(
        root,
        model=VIDU,
        duration=2,
        resolution="720p",
        audio=False,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})),
        conditioning=ConditioningProfile(prompt_template="T", background_mode="neutral_studio", research_offline=True),
        ground_y=28, interaction=narrow_rd,
    )
    req = dup_plan.for_track(request_id="req-m1", arm="coupled_merged", track="merged", seed=2101)
    with pytest.raises(ValueError, match="timing cue"):
        backend.compile_request(req)
    wrong_ground = vidu_cli._direct_plan(root, args, canonical_ground=27)
    with pytest.raises(ValueError, match="ground_y"):
        backend.compile_request(wrong_ground.for_track(request_id="req-m2", arm="coupled_merged", track="merged", seed=1))

    # Legacy text can contain the same fragment twice without an active timing policy.
    args.prompt = "Maintain contact during ascent. Maintain contact during descent."
    literal = vidu_cli._direct_plan(root, args)
    backend = TokenHubVideoBackend(root, model=VIDU, literal_prompt=args.prompt,
                                   transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    compiled = backend.compile_request(literal.for_track(request_id="legacy", arm="coupled_merged",
                                                         track="merged", seed=1))
    assert compiled.request.prompt.startswith(args.prompt)


def test_cr_m3_empty_foreground_collision_zero_horizon_tolerance_and_canvas_digest(tmp_path):
    """CR-M3/CR-L1: Wall-colored foreground with fallback disabled -> low_confidence; horizon_shift_px=0 is strict."""
    wall_rgba = (*DEFAULT_STUDIO_WALL, 255)
    anchor = _solid_rgba_box((32, 32), (10, 4, 15, 9), wall_rgba)

    contract, native_plate, _, _ = build_studio_plate_contract(
        [anchor, anchor],
        ground_y=24,
        allow_palette_fallback=False,
    )
    composed = compose_anchor_on_plate(anchor, native_plate, scale=contract.decode_transform.scale)
    res = boundary_foreground_plate(composed, contract, native_plate)
    assert res.foreground_mask.getbbox() is None
    assert res.sufficient_confidence is False
    assert res.confidence == 0.0
    assert res.status == "low_confidence"

    # Zero horizon tolerance MUST reject even a 1-decoded-pixel displaced horizon (not accept as drift_compensated)!
    strict_contract = contract.model_copy(
        update={
            "keying": contract.keying.model_copy(
                update={"horizon_shift_px": 0, "horizon_aa_band_px": 0}
            )
        }
    )
    solid_anchor = _solid_rgba_box((32, 32), (10, 8, 18, 22), (220, 40, 40, 255))
    exact_frame = compose_anchor_on_plate(solid_anchor, native_plate, scale=contract.decode_transform.scale).convert("RGBA")
    arr = np.asarray(exact_frame, dtype=np.uint8).copy()
    # Shift entire frame up by 1 HD decoded pixel (row y -> y - 1, fill bottom with floor color)
    arr[:-1] = arr[1:]
    arr[-1, :, :3] = contract.palette.floor
    arr[-1, :, 3] = 255
    shifted_1px = Image.fromarray(arr, mode="RGBA")
    res_zero = boundary_foreground_plate(shifted_1px, strict_contract, native_plate)
    assert res_zero.status == "horizon_displaced"
    assert res_zero.sufficient_confidence is False


@pytest.mark.skipif(not subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0,
                    reason="FFmpeg required")
def test_cr_h1_h2_h3_m2_l1_fixture_accounting_runner_guard_joint_tamper_ground_alignment_and_emitted_conditioning(tmp_path):
    """CR-H1/H2/H3/M2/L1: LocalVideoFixture accounting, VideoSession.runner guard, joint tamper, studio ground alignment, emitted canvas conditioning."""
    import os
    from types import SimpleNamespace
    import tests.coip.conftest as coip_conftest

    # CR-H1: No shadowed _isolated_macos_keychain in tests/coip/conftest.py; SPRITE_PIPELINE_HOME neutralized.
    assert not hasattr(coip_conftest, "_isolated_macos_keychain")
    assert "SPRITE_PIPELINE_HOME" not in os.environ

    root = tmp_path / "h1_h2_m2"
    root.mkdir()
    a0 = _solid_rgba_box((32, 32), (4, 10, 12, 30), (220, 40, 40, 255))
    a1 = _solid_rgba_box((32, 32), (16, 10, 24, 30), (220, 40, 40, 255))
    a0.save(root / "first.png")
    a1.save(root / "last.png")
    clip_path = _encode_rgb_clip(root / "clip.mp4", [a0.convert("RGB")] * 4 + [a1.convert("RGB")] * 4, fps=8)

    # CR-M2: Studio mode with NO explicit --ground-y aligns choreography ground_y == plate ground_y == 30 (exclusive, not 29 vs 30)!
    cond_prof = ConditioningProfile(prompt_template="T", background_mode="neutral_studio", research_offline=True)
    prep_out = event_video.execute(
        root, "preview", "m2-align",
        [
            "--first", "first.png", "--last", "last.png",
            "--prompt", "push crate", "--duration", "2", "--seed", "2101",
            "--research-offline", "--mock-video", str(clip_path),
            "--conditioning", cond_prof.canonical_json(),
        ],
    )
    assert prep_out["id"] == "m2-align"
    session, _ = vidu_cli._read_job(root, "m2-align")
    assert session.ground_y == 30

    # CR-H1: Direct LocalVideoFixture.accounting() verifies paid_calls == 0 and exact submit/poll/download counts.
    args = SimpleNamespace(id="m2-align", first="first.png", last="last.png", prompt="push crate", frames=8, fps=8.0)
    plan = vidu_cli._direct_plan(root, args, studio_exclusive_ground=True)
    assert plan.choreography.stage.ground_y == 30
    ledger = ExperimentLedger(root / "ledger.db")
    fixture_backend = vidu_cli.LocalVideoFixture(
        root, session.mock_video, model=VIDU, duration=2, resolution="540p",
        audio=False, conditioning=cond_prof, ground_y=30,
    )
    req = plan.for_track(request_id="req-acc", arm="coupled_merged", track="merged", seed=2101)
    compiled = fixture_backend.compile_request(req)
    # CR-L1: Emitted canvas condition includes conditioning metadata.
    canvas_cond = next(c.applied for c in compiled.condition_report.conditions if c.name == "canvas")
    canvas_obj = json.loads(canvas_cond)
    assert canvas_obj["conditioning_sha256"] == cond_prof.fingerprint()
    assert canvas_obj["background_mode"] == "neutral_studio"
    assert canvas_obj["prompt_template"] == "T"
    assert canvas_obj["research_offline"] is True
    assert canvas_obj["ground_y"] == 30

    assert fixture_backend.accounting()["paid_calls_measured"] is False
    assert fixture_backend.accounting()["paid_calls"] is None
    receipt = fixture_backend.submit(compiled, ledger, authorized=True)
    assert receipt.job_id is not None
    polled = fixture_backend.poll(receipt.job_id)
    assert polled.status == "succeeded"
    acc = fixture_backend.accounting()
    assert acc["paid_calls"] == 0
    assert acc["paid_calls_measured"] is True
    assert acc["submit"] == 1
    assert acc["poll"] == 1
    assert acc["download"] == 1
    assert acc["total_mock_calls"] == 3
    with pytest.raises(PermissionError):
        fixture_backend.transport = None
    assert fixture_backend.accounting()["paid_calls"] == 1

    # CR-H2: VideoSession.runner() directly rejects rd_variable_hold without mock_video/research_offline!
    bad_session = session.model_copy(
        update={
            "id": "rd-escape",
            "conditioning": None,
            "ground_y": None,
            "mock_video": None,
            "interaction": InteractionPolicy(version=1, contact=(0.3, 0.8), sampling="rd_variable_hold"),
        }
    )
    with pytest.raises(ValueError, match="rd_variable_hold"):
        bad_session.runner(root, ledger, plan)

    # CR-H3: Joint consistent replacement of BOTH upload.json and plate.png is rejected by completed CLI poll!
    submit_out = event_video.execute(root, "submit", "m2-align", ["--approve", prep_out["steps"][0]["approval_token"]])
    assert submit_out["steps"][0]["state"] == "submitted"
    poll_out = event_video.execute(root, "poll", "m2-align")
    assert poll_out["steps"][0]["state"] == "completed"

    token = prep_out["steps"][0]["approval_token"]
    upload_path = root / "coip-vidu" / token / "upload.json"
    upload_data = json.loads(upload_path.read_bytes())
    alt_contract, _, alt_plate_raw, _ = build_studio_plate_contract([a0, a1], ground_y=25)
    alt_ref = vidu_cli._blob(root, alt_plate_raw, "png")
    upload_data["plate_contract"] = alt_contract.model_dump(mode="json")
    upload_data["plate_png"] = alt_ref.model_dump(mode="json")
    upload_path.write_bytes(json.dumps(upload_data).encode())
    with pytest.raises(LedgerConflict):
        event_video.execute(root, "poll", "m2-align")


@pytest.mark.skipif(not subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0,
                    reason="FFmpeg required")
def test_cr_h5_scalar_research_local_clip_matches_requested_duration_24hz(tmp_path):
    """CR-H5: Scalar research _local_clip emits 25/49-frame 24Hz clips matching opts.duration (not 8f@8fps)."""
    from sprite_pipeline.coip.backends.tokenhub_video import extract_video_clock

    for dur, expected_frames, expected_ticks in ((1, 25, 24), (2, 49, 48)):
        _, ws, draft = _setup_workspace_and_draft(tmp_path / f"dur_{dur}")
        req = RouteAResearchConditioningRequest(
            spec=draft,
            conditioning=RouteAResearchConditioningOptions(
                prompt_template="T",
                background_mode="legacy_scalar",
                duration=dur,
                seed=2101,
            ),
        )
        images, preview = stage_research_preview(ws.refs, req)
        run_root = tmp_path / f"scalar_{dur}"
        run_root.mkdir()
        for key, im in images.items():
            im.save(run_root / f"{key}.png")
        prepared = event_video.prepare_research(run_root, f"sc-{dur}", req, images, preview)
        assert prepared["expected_total_ticks"] == expected_ticks
        session, _ = vidu_cli._read_job(run_root, f"sc-{dur}")
        clk = extract_video_clock(run_root, session.mock_video, allow_cfr_inference=False, allow_vfr=False, publish=False)
        assert clk.num_frames == expected_frames
        assert clk.is_vfr is False
        assert clk.duration_seconds == Fraction(expected_frames, 24)


@pytest.mark.parametrize("state", ["reserved", "unknown", "submitted"])
def test_reconciliation_verifies_archive_before_reading_proof(tmp_path, monkeypatch, state):
    from types import SimpleNamespace as NS

    job = {"approval_token": "frozen", "request_id": "r"}
    step = NS(**job, compiled=object(), state=state)
    session = NS(plan_sha256="a", runner=lambda *args: NS(preview=lambda: [step]))
    monkeypatch.setattr(vidu_cli, "_read_job", lambda *args: (session, job))
    monkeypatch.setattr(vidu_cli, "ExperimentLedger", lambda path: NS(plan=lambda digest: None))

    def verify(root, compiled, require_sprites):
        assert root == tmp_path and compiled is step.compiled and require_sprites is False
        raise LedgerConflict("reconciliation verification")

    monkeypatch.setattr(TokenHubVideoBackend, "validate_plate_archive", staticmethod(verify))
    with pytest.raises(LedgerConflict, match="reconciliation verification"):
        vidu_cli.advance(tmp_path, NS(action="recover", id="i", download_host=[]), None, None)


def test_offline_allowlist_child_audit_and_live_rejection(tmp_path, monkeypatch):
    import os
    import sys
    from forge_offline import environment
    from sprite_pipeline.coip.backends import _guard_transport

    injected = ("SPRITE_PIPELINE_HOME", "SPRITE_PIPELINE_INSTALL_ROOT", "SPRITE_PIPELINE_DATA_DIR",
                "SPRITE_PIPELINE_EXPORTS_DIR", "HTTPS_PROXY", "TOKENHUB_API_KEY", "PYTHONPATH", "NODE_OPTIONS")
    env = environment(tmp_path, {**os.environ, **dict.fromkeys(injected, "/foreign")})
    assert all(env.get(key) != "/foreign" for key in injected)
    assert Path(env["SPRITE_PIPELINE_DATA_DIR"]).is_relative_to(tmp_path)
    log = tmp_path / "ops"
    env["FORGE_TRANSPORT_LOG"] = str(log)
    child = subprocess.run([sys.executable, "-c",
                            "import sys; sys.audit('socket.connect', None, ('192.0.2.1', 443))"],
                           env=env, capture_output=True, text=True)
    assert child.returncode != 0 and "PermissionError" in child.stderr
    monkeypatch.setenv("FORGE_TRANSPORT_LOG", str(log))
    with pytest.raises(PermissionError):
        _guard_transport(None)
    first = tmp_path / "actor.png"
    first.write_bytes(_make_sprite((200, 5, 5, 255), (2, 3, 10, 16)))
    with pytest.raises(PermissionError):
        event_video.execute(tmp_path, "preview", "live-selection",
                            ["--first", str(first), "--prompt", "Push the crate"])
    assert log.read_text().splitlines() == ["egress", "live", "live"]
