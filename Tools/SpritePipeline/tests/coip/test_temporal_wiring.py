"""Wave 2 (Phase 2 Pipeline Wiring) end-to-end integration tests."""
from __future__ import annotations

from copy import deepcopy
from fractions import Fraction
import hashlib
from io import BytesIO
import itertools
import json
import os
from pathlib import Path
import runpy
import subprocess
from zipfile import ZIP_DEFLATED, ZipFile

import numpy as np
from PIL import Image
import pytest

from sprite_pipeline.coip import dual_track as dual
from sprite_pipeline.coip import event_delivery as delivery
from sprite_pipeline.coip import temporal_rd as trd
from sprite_pipeline.coip.backends.tokenhub_video import (
    VideoFrames,
    extract_video_clock,
    extract_video_frames,
    load_video_clock,
)
from sprite_pipeline.coip.contracts import FileRef
from sprite_pipeline.coip.event_stage import Binding, EventSpec, stage_images
from sprite_pipeline.coip.events import Command, Events, create_event_router
from sprite_pipeline.coip.interaction_policy import InteractionPolicy
from sprite_pipeline.coip.interruption import clock_unsupported
from sprite_pipeline.coip.interruption.observer import InterruptionObserver
from sprite_pipeline.coip.sam_bridge import VisibleLayers
from sprite_pipeline.coip.vidu_export import write_sprite_files
from sprite_pipeline.jsonio import atomic_write_json
from sprite_pipeline.processing.preview import build_gif


# ---------------------------------------------------------------------------
# Synthetic Fixtures
# ---------------------------------------------------------------------------


def _make_mp4(path: Path, *, num_frames: int, fps: int = 24, width: int = 16, height: int = 16) -> bytes:
    raw = bytearray()
    for i in range(num_frames):
        r = (20 + i * 4) % 256
        g = (220 - i * 3) % 256
        b = 128
        raw.extend(bytes((r, g, b)) * (width * height))
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-y",
            "-f", "rawvideo", "-pixel_format", "rgb24",
            "-video_size", f"{width}x{height}", "-framerate", str(fps),
            "-i", "pipe:0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-video_track_timescale", "12288",
            "-frames:v", str(num_frames), "-threads", "1", str(path),
        ],
        input=bytes(raw),
        capture_output=True,
        timeout=30,
        check=True,
    )
    return path.read_bytes()


def _solid_box(size: tuple[int, int], box: tuple[int, int, int, int], rgba: tuple[int, int, int, int]) -> Image.Image:
    im = Image.new("RGBA", size, (0, 0, 0, 0))
    arr = np.asarray(im, dtype=np.uint8).copy()
    x0, y0, x1, y1 = box
    arr[y0:y1, x0:x1] = rgba
    return Image.fromarray(arr, mode="RGBA")


def _build_split_video_fixture(
    root: Path,
    *,
    num_frames: int = 25,
    early_motion_before_contact: bool = False,
) -> tuple[str, dict[str, Image.Image], dict, list[tuple[Image.Image, Image.Image]]]:
    """Build an offline 25-frame synthetic translation clip + anchors + exact SAM mask sequence."""
    size = (32, 32)
    bg = (255, 0, 255)
    actor_color = (40, 120, 220, 255)
    prop_color = (220, 170, 40, 255)

    # Actor starts at x=[2, 10), prop starts at x=[12, 20) (gap=2 px).
    # During approach (frames 0..4), actor moves right to touch prop at x=[4, 12) (adjacent to x=[12, 20)).
    # During push (frames 5..18), actor+prop travel right by +6 px: actor [10, 18), prop [18, 26).
    # During release (frames 19..24), actor pulls left to [6, 14) while prop stays at [18, 26) (gap=4 px).
    def _boxes(i: int) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
        if early_motion_before_contact:
            # Prop starts moving at frame 2 while actor is still separated (triggers native_pre_contact_response!).
            if i < 2:
                return (2, 12, 10, 28), (12, 14, 20, 28)
            if i < 6:
                dx = i - 1
                return (2, 12, 10, 28), (12 + dx, 14, 20 + dx, 28)
            dx = min(6, (i - 5) // 2 + 4)
            return (4 + dx - 4, 12, 12 + dx - 4, 28), (12 + dx, 14, 20 + dx, 28)

        if i < 4:
            ax = 2 + (i // 2)  # 2, 2, 3, 3 -> separated from prop at 12
            return (ax, 12, ax + 8, 28), (12, 14, 20, 28)
        if i < 6:
            return (4, 12, 12, 28), (12, 14, 20, 28)  # exact adjacency at x=12, no movement yet
        if i <= 18:
            # Smooth push +6 px across frames 6..18
            dx = min(6, (i - 5 + 1) // 2)
            return (4 + dx, 12, 12 + dx, 28), (12 + dx, 14, 20 + dx, 28)
        # Release: actor backs off to x=6 (gap=4 px from prop at x=18)
        return (6, 12, 14, 28), (18, 14, 26, 28)

    a0_box, p0_box = _boxes(0)
    a1_box, p1_box = _boxes(num_frames - 1)
    a0 = _solid_box(size, a0_box, actor_color)
    p0 = _solid_box(size, p0_box, prop_color)
    a1 = _solid_box(size, a1_box, actor_color)
    p1 = _solid_box(size, p1_box, prop_color)
    stationary = Image.new("RGBA", size, (0, 0, 0, 0))
    anchors = {
        "actor-start": a0,
        "prop-start": p0,
        "actor-end": a1,
        "prop-end": p1,
        "merged-start": Image.alpha_composite(p0, a0),
        "merged-end": Image.alpha_composite(p1, a1),
        "stationary": stationary,
    }

    token = "tok" + ("a" if not early_motion_before_contact else "b") * 29
    frame_refs: list[dict] = []
    sam_masks: list[tuple[Image.Image, Image.Image]] = []
    media_dir = root / "coip-media"
    media_dir.mkdir(parents=True, exist_ok=True)
    for i in range(num_frames):
        ab, pb = _boxes(i)
        af = _solid_box(size, ab, actor_color)
        pf = _solid_box(size, pb, prop_color)
        canvas = Image.new("RGBA", size, (*bg, 255))
        canvas = Image.alpha_composite(canvas, pf)
        canvas = Image.alpha_composite(canvas, af)
        buf = BytesIO()
        canvas.save(buf, format="PNG")
        data = buf.getvalue()
        digest = hashlib.sha256(data).hexdigest()
        rel = f"coip-media/{digest}.png"
        (root / rel).write_bytes(data)
        frame_refs.append({"path": rel, "sha256": digest})
        sam_masks.append((af.getchannel("A"), pf.getchannel("A")))

    source_mp4 = media_dir / f"{token}.mp4"
    _make_mp4(source_mp4, num_frames=num_frames, fps=24, width=size[0], height=size[1])
    source_ref = FileRef.capture(root, source_mp4)
    clock = extract_video_clock(root, source_ref, allow_cfr_inference=False, allow_vfr=False, publish=True)
    pts_sec = [round(t, 6) for t in clock.pts_floats]

    atomic_write_json(
        root / "coip-video" / f"{token}.json",
        {
            "source": source_ref.model_dump(),
            "width": size[0],
            "height": size[1],
            "fps": 24.0,
            "frames": frame_refs,
            "pts_seconds": pts_sec,
        },
    )
    atomic_write_json(
        root / "coip-vidu" / token / "upload.json",
        {"background": list(bg), "tolerance": 16},
    )
    kin = {
        "motion": "translate",
        "pivot": [16, 21],
        "amount": p1_box[0] - p0_box[0],
        "amount_y": 0,
        "axis": "vertical",
        "tip_inset": 0,
        "base_on_top": True,
        "attachments": [],
        "effector_box": list(a0_box),
        "target_box": list(p0_box),
        "effector_part": "hand",
        "target_part": "crate",
        "delivery_total_ticks": 24 if num_frames <= 25 else 48,
        "interaction": {
            "version": 1,
            "contact": [0.16, 0.76],
            "contact_first": True,
            "reversible": False,
            "sampling": "rd_variable_hold",
            "interruption": {},
        },
    }
    return token, anchors, kin, sam_masks


class _MockTracking:
    def __init__(self, masks: list[tuple[Image.Image, Image.Image]]) -> None:
        self._masks = masks
        self.grid = self

    def native_mask(self, im: Image.Image) -> Image.Image:
        return im

    def owner_masks(self, root: Path, *, frame_index: int) -> dict[str, Image.Image]:
        a, p = self._masks[frame_index]
        return {"actor": a, "prop": p}


def _patch_sam(monkeypatch: pytest.MonkeyPatch, root: Path, masks: list[tuple[Image.Image, Image.Image]]) -> None:
    fake_weights = root / "fake-sam.pt"
    fake_python = root / "fake-sam-python"
    fake_weights.write_bytes(b"weights")
    fake_python.write_bytes(b"python")

    class _FakeBridge:
        def __init__(self, _root: Path) -> None:
            self.weights = fake_weights
            self.python = fake_python

    monkeypatch.setattr(delivery, "SamBridge", _FakeBridge)
    monkeypatch.setattr(dual, "track_owners", lambda *args, **kwargs: _MockTracking(masks))


# ---------------------------------------------------------------------------
# 1. Real 25/49-Frame MP4 Extraction + Clock Sidecar Zero-LedgerConflict
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("num_frames,expected_ticks,expected_last_weight", [
    (25, 24, Fraction(24, 25)),
    (49, 48, Fraction(48, 49)),
])
def test_extract_video_frames_publishes_independent_clock_sidecar_no_ledger_conflict(
    tmp_path: Path, num_frames: int, expected_ticks: int, expected_last_weight: Fraction,
):
    mp4_path = tmp_path / f"clip_{num_frames}.mp4"
    _make_mp4(mp4_path, num_frames=num_frames, fps=24)
    source = FileRef.capture(tmp_path, mp4_path)

    vf1 = extract_video_frames(tmp_path, source)
    # Repeated extraction MUST remain bit-identical with zero LedgerConflict!
    vf2 = extract_video_frames(tmp_path, source)
    assert vf1 == vf2
    assert len(vf1.frames) == num_frames
    # Legacy VideoFrames schema stays untouched (no extra clock fields injected).
    assert set(vf1.model_dump().keys()) == {"source", "width", "height", "fps", "frames", "pts_seconds"}

    # Independent source-digest clock sidecar exists and decodes exact rational weights!
    clock = load_video_clock(tmp_path, source.sha256, expected_frame_count=num_frames)
    assert clock is not None
    assert clock.num_frames == num_frames
    assert clock.time_base == Fraction(1, 12288)
    assert clock.duration_seconds == Fraction(num_frames, 24)
    w = trd.interval_overlap_weights_exact(clock, expected_ticks)
    last_col_sum = sum((w[m][-1] for m in range(expected_ticks)), Fraction(0))
    assert last_col_sum == expected_last_weight

    # Strict extract_video_clock agrees identically and is idempotent on re-publish.
    strict_clock = extract_video_clock(tmp_path, source, publish=True)
    assert strict_clock == clock


# ---------------------------------------------------------------------------
# 2. Narrow Contact Window (R2-M1) & HTTP /v1/interaction-events Guard (R2-H4)
# ---------------------------------------------------------------------------


def test_narrow_contact_window_allowed_for_rd_variable_hold_and_blocked_at_http(tmp_path: Path):
    # Narrow normalized window [0.48, 0.52] has zero hits on uniform 8-slot grid range(8),
    # so legacy uniform policy rejects it via slots(8), while rd_variable_hold defers to RD clock.
    narrow_uniform = InteractionPolicy(version=1, contact=(0.48, 0.52), sampling="uniform")
    with pytest.raises(ValueError, match="接触时窗未覆盖任何播放槽"):
        narrow_uniform.slots(8)

    narrow_rd = InteractionPolicy(version=1, contact=(0.48, 0.52), sampling="rd_variable_hold")
    size = (32, 32)
    a0 = _solid_box(size, (2, 12, 10, 28), (40, 120, 220, 255))
    p0 = _solid_box(size, (12, 14, 20, 28), (220, 170, 40, 255))
    a_sha = hashlib.sha256(b"actor-ref").hexdigest()
    p_sha = hashlib.sha256(b"prop-ref").hexdigest()

    class _FakeRefs:
        def resolve(self, binding: Binding) -> tuple[Image.Image, Image.Image]:
            im = a0 if binding.sha256 == a_sha else p0
            return im, im.getchannel("A")

    spec_rd = EventSpec(
        actor=Binding(sha256=a_sha, version="v1", box=(2, 12, 10, 28), part="hand"),
        prop=Binding(sha256=p_sha, version="v1", box=(12, 14, 20, 28), part="crate"),
        size=size,
        side="stage",
        gap=0,
        motion="translate",
        amount=6,
        actor_dx=4,
        intent="push crate",
        interaction=narrow_rd,
    )
    images, meta = stage_images(_FakeRefs(), spec_rd)
    assert images["actor-start"].size == size
    assert meta["kinematics"]["interaction"]["sampling"] == "rd_variable_hold"

    # Legacy uniform EventSpec with the same narrow window still fails slots(8).
    spec_uniform = spec_rd.model_copy(update={"interaction": narrow_uniform})
    with pytest.raises(ValueError, match="接触时窗未覆盖任何播放槽"):
        stage_images(_FakeRefs(), spec_uniform)

    # HTTP /v1/interaction-events MUST reject rd_variable_hold requests!
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sprite_pipeline.errors import ValidationHarnessError

    class _DummySettings:
        data_root = tmp_path

    class _DummyService:
        settings = _DummySettings()

    app = FastAPI()
    app.include_router(create_event_router(_DummyService()))
    client = TestClient(app, raise_server_exceptions=True)
    with pytest.raises(ValidationHarnessError, match="离线研究变拍采样"):
        client.post(
            "/v1/interaction-events",
            json={"operation": "preview", "spec": spec_rd.model_dump(mode="json")},
        )


# ---------------------------------------------------------------------------
# 3. 7-Stage Event Delivery Pipeline: PASS_DUAL_TRACK & Temporal FALLBACK
# ---------------------------------------------------------------------------


def test_seven_stage_rd_delivery_pass_and_temporal_veto_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Case A: Clean 25-frame translation -> PASS_DUAL_TRACK + coip-dual-track-v2 + interruption unsupported_clock
    pass_root = tmp_path / "pass_case"
    pass_root.mkdir()
    tok_ok, anchors_ok, kin_ok, masks_ok = _build_split_video_fixture(pass_root, early_motion_before_contact=False)
    _patch_sam(monkeypatch, pass_root, masks_ok)

    res_ok = delivery.split_video(pass_root, tok_ok, anchors_ok, ground=28, actor_delta=(4, 0), kinematics=kin_ok,
        legacy_scalar_upload_sha256=hashlib.sha256((pass_root / "coip-vidu" / tok_ok / "upload.json").read_bytes()).hexdigest())
    assert res_ok["reasons"] == []
    assert res_ok["kinematic_reconstruction"]["package_verdict"] == delivery.PASS
    assert res_ok["kinematic_reconstruction"]["merged_source"] == "recomposited_dual_tracks"
    rd_meta = res_ok["kinematic_reconstruction"]["temporal_rd"]
    assert rd_meta["clock_version"] == 1
    assert rd_meta["base_hz"] == 24
    assert rd_meta["total_ticks"] == 24
    assert rd_meta["hold_ticks"] == rd_meta["frame_durations"]
    assert sum(rd_meta["hold_ticks"]) == 24
    assert rd_meta["dual_track_feasible"] is True
    assert rd_meta["audit"]["causal_ok"] is True

    verified_ok, _, _ = delivery.inspect_delivery(pass_root / "delivery.zip", playback=True)
    assert verified_ok["format"] == "coip-dual-track-v2"
    assert verified_ok["verdict"] == delivery.PASS
    assert verified_ok["stage"]["hold_ticks"] == rd_meta["hold_ticks"]
    assert verified_ok["stage"]["frame_durations"] == rd_meta["hold_ticks"]
    assert verified_ok["stage"]["fps"] == 24

    # Interruption diagnostic on variable-hold clock MUST return status="experimental" + unsupported_clock!
    inter_ok = res_ok["interaction_quality"]["interruption"]
    assert inter_ok["status"] == "experimental"
    assert inter_ok["decision"] == "unavailable"
    assert inter_ok["reason"] == "unsupported_clock"
    assert inter_ok["synchronization"] == {"action": "review", "reason": "unsupported_clock"}

    # Case B: Early motion before contact -> V2 layers pass, Stage 3-5 temporal solver vetoes to FALLBACK_MERGED!
    fb_root = tmp_path / "fallback_case"
    fb_root.mkdir()
    tok_fb, anchors_fb, kin_fb, masks_fb = _build_split_video_fixture(fb_root, early_motion_before_contact=True)
    _patch_sam(monkeypatch, fb_root, masks_fb)

    res_fb = delivery.split_video(fb_root, tok_fb, anchors_fb, ground=28, actor_delta=(4, 0), kinematics=kin_fb,
        legacy_scalar_upload_sha256=hashlib.sha256((fb_root / "coip-vidu" / tok_fb / "upload.json").read_bytes()).hexdigest())
    assert res_fb["kinematic_reconstruction"]["package_verdict"] == delivery.FALLBACK
    assert res_fb["kinematic_reconstruction"]["merged_source"] == "purified_merged_fallback"
    assert res_fb["kinematic_reconstruction"]["delivered_prop_mode"] == "merged_only"
    assert res_fb["kinematic_reconstruction"]["delivery_metrics"] is None
    assert res_fb["kinematic_reconstruction"]["temporal_rd"]["dual_track_feasible"] is False
    assert "native_pre_contact_response" in res_fb["reasons"]

    verified_fb, _, _ = delivery.inspect_delivery(fb_root / "delivery.zip", playback=True)
    assert verified_fb["format"] == "coip-dual-track-v2"
    assert verified_fb["verdict"] == delivery.FALLBACK
    assert verified_fb["dual_tracks_playable"] is False


# ---------------------------------------------------------------------------
# 4. coip-dual-track-v2 round-trip through Python, Node and Godot staging
# ---------------------------------------------------------------------------


def _node_test_env(source):
    # Windows needs SYSTEMROOT to initialize Node. Keep host credentials out.
    allowed = ("PATH", "SYSTEMROOT", "HOME", "TMPDIR", "LANG", "LC_ALL")
    env = {key: source[key] for key in allowed if key in source}
    env["WORKBENCH_TEST_RUN"] = "route-a-p2w-js-check"
    return env


def test_node_env_preserves_windows_systemroot_without_inheriting_credentials():
    env = _node_test_env({"SYSTEMROOT": r"C:\Windows", "TOKENHUB_API_KEY": "dummy", "NODE_OPTIONS": "--inspect"})
    assert env["SYSTEMROOT"] == r"C:\Windows"
    assert "TOKENHUB_API_KEY" not in env and "NODE_OPTIONS" not in env


def test_coip_dual_track_v2_python_and_js_validator_roundtrip_and_tamper_rejection(tmp_path: Path):
    size = (16, 16)
    holds_2s = [4, 6, 5, 8, 7, 5, 6, 7]
    indices_2s = [0, 6, 12, 18, 25, 32, 40, 48]
    pts_2s = [round(i / 24.0, 6) for i in indices_2s]
    tracks = []
    merged = []
    blank_u = Image.new("L", size, 0)
    for k in range(8):
        a = _solid_box(size, (1 + k, 4, 5 + k, 12), (40 + k * 20, 120, 220, 255))
        p = _solid_box(size, (6 + k // 2, 6, 10 + k // 2, 12), (220, 180 - k * 15, 40, 255))
        tracks.append(VisibleLayers(actor=a, prop=p, unresolved=blank_u))
        merged.append(Image.alpha_composite(p, a))
    p_end = tracks[-1].prop
    sweep = dual.alpha_sweep(merged)

    pkg_dir = tmp_path / "tracks_v2"
    dual.export_dual_tracks(
        pkg_dir,
        tracks,
        merged,
        p_end,
        native_size=(32, 32),
        source_indices=indices_2s,
        pts_seconds=pts_2s,
        fps=24,
        ground_y=12,
        actor_origins=((1, 4), (8, 4)),
        sweep=sweep,
        clean_native_sweep=sweep,
        verdict=delivery.PASS,
        merged_source="recomposited_dual_tracks",
        hold_ticks=holds_2s,
        base_hz=24,
        clock_version=1,
    )
    zip_path = tmp_path / "dual-track.zip"
    with ZipFile(zip_path, "w", ZIP_DEFLATED) as zf:
        for file in sorted(pkg_dir.rglob("*")):
            if file.is_file():
                zf.write(file, file.relative_to(pkg_dir).as_posix())

    # 1) Python inspect_delivery accepts valid v2 package & verifies exact boundaries
    verified, preview_gif, _ = delivery.inspect_delivery(zip_path, playback=True)
    assert verified["format"] == "coip-dual-track-v2"
    assert verified["stage"]["hold_ticks"] == holds_2s
    assert verified["stage"]["frame_durations"] == holds_2s
    assert verified["stage"]["base_hz"] == 24
    assert verified["stage"]["total_ticks"] == 48
    assert verified["stage"]["fps"] == 24
    assert [0, *itertools.accumulate(verified["stage"]["hold_ticks"])] == [0, 4, 10, 15, 23, 30, 35, 41, 48]

    # 2) Build outer 7-file event package and verify with real Node `lib/workbench/asset-packages.mjs`!
    outer_dir = tmp_path / "outer"
    outer_dir.mkdir()
    (outer_dir / "preview.gif").write_bytes(preview_gif)
    (outer_dir / "dual-track.zip").write_bytes(zip_path.read_bytes())
    tracks[0].actor.save(outer_dir / "actor-start.png")
    tracks[-1].actor.save(outer_dir / "actor-end.png")
    tracks[0].prop.save(outer_dir / "prop-start.png")
    p_end.save(outer_dir / "prop-end.png")
    measurements = {
        "applied_to_measured_tracks": False,
        "accounts": {"Pre_Calibration": [], "Post_L1": [], "after_local_repair": []},
        "reasons": [],
        "kinematic_reconstruction": {
            "applied_to_measured_tracks": False,
            "package_verdict": delivery.PASS,
            "merged_source": "recomposited_dual_tracks",
            "package_source_indices": indices_2s,
            "temporal_rd": {
                "clock_version": 1,
                "base_hz": 24,
                "total_ticks": 48,
                "hold_ticks": holds_2s,
                "frame_durations": holds_2s,
                "boundaries_ticks": list(itertools.accumulate(holds_2s, initial=0)),
            },
            "sampling": {
                "fps": 24,
                "exposure_sheet": dict(source_indices=indices_2s, clock_version=1, base_hz=24,
                                       total_ticks=48, hold_ticks=holds_2s, frame_durations=holds_2s),
                "indices": indices_2s,
                "clock_version": 1,
                "base_hz": 24,
                "total_ticks": 48,
                "hold_ticks": holds_2s,
                "frame_durations": holds_2s,
            },
        },
        "interaction_quality": {
            "applied_to_measured_tracks": False,
            "source_indices": indices_2s,
            "interruption": clock_unsupported(indices_2s, hold_ticks=holds_2s, base_hz=24, total_ticks=48, clock_version=1),
        },
    }
    delivery.inspect_delivery(zip_path, measurements=measurements)
    for field, invalid in (
        ("applied_to_playback", True), ("applied_to_measured_tracks", True),
        ("mode", "live"), ("status", "active"), ("version", 2),
        ("synchronization", {"action": "direct"}), ("replay", []),
        ("source_indices", indices_2s[::-1]),
    ):
        bad = deepcopy(measurements)
        bad["interaction_quality"]["interruption"][field] = invalid
        with pytest.raises(ValueError, match="interruption|source_indices"):
            delivery.inspect_delivery(zip_path, measurements=bad)
    for key, field, invalid in (
        ("temporal_rd", "boundaries_ticks", [0, 48]),
        ("temporal_rd", "clock_version", True),
        ("temporal_rd", "base_hz", False),
        ("sampling", "fps", True),
        ("sampling", "total_ticks", 24),
        ("sampling", "indices", [1, *indices_2s[1:]]),
        ("sampling", "hold_ticks", [True, *holds_2s[1:]]),
        ("sampling", "frame_durations", [True, *holds_2s[1:]]),
    ):
        bad = deepcopy(measurements)
        bad["kinematic_reconstruction"][key][field] = invalid
        with pytest.raises(ValueError):
            delivery.inspect_delivery(zip_path, playback=True, measurements=bad)
    for key in ("merged_source", "package_source_indices", "temporal_rd"):
        bad = deepcopy(measurements)
        del bad["kinematic_reconstruction"][key]
        with pytest.raises(ValueError):
            delivery.inspect_delivery(zip_path, measurements=bad)
    # The user-facing playback path must inspect the measurement bytes it returns.
    service = Events.__new__(Events)
    service.root = tmp_path
    service.record = lambda identity: {"fixture": True, "result": verified}
    service.file = lambda row, key: zip_path if key == "package" else outer_dir / "measurements.json"
    command = Command(operation="playback", id="a" * 32)
    bad = deepcopy(measurements)
    bad["kinematic_reconstruction"]["sampling"]["fps"] = 12
    (outer_dir / "measurements.json").write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError, match="fps"):
        service.handle(command)
    (outer_dir / "measurements.json").write_text(json.dumps(measurements), encoding="utf-8")
    assert service.handle(command)["measurements"] == measurements
    outer_files = [
        ("preview.gif", "preview", "image/gif"),
        ("dual-track.zip", "source", "application/zip"),
        ("measurements.json", "metadata", "application/json"),
        ("actor-start.png", "reference", "image/png"),
        ("actor-end.png", "reference", "image/png"),
        ("prop-start.png", "reference", "image/png"),
        ("prop-end.png", "reference", "image/png"),
    ]

    def build_outer_zip():
        entry_files = []
        for name, role, mime in outer_files:
            raw = (outer_dir / name).read_bytes()
            entry_files.append({
                "path": f"event/v2-demo/{name}",
                "role": role,
                "bytes": len(raw),
                "mime": mime,
                "sha256": hashlib.sha256(raw).hexdigest(),
            })
        forge_manifest = {
            "format": "forge-asset-archive",
            "version": 1,
            "packageId": "pkg-route-a-v2-roundtrip",
            "exportedAt": "2026-12-22T00:00:00Z",
            "entries": [{
                "key": "event/v2-demo",
                "kind": "event",
                "title": "v2-demo",
                "files": entry_files,
            }],
        }
        outer_zip = tmp_path / "event-v2-outer.zip"
        with ZipFile(outer_zip, "w", ZIP_DEFLATED) as zf:
            zf.writestr("forge-assets.json", json.dumps(forge_manifest).encode("utf-8"))
            for name, _, _ in outer_files:
                zf.write(outer_dir / name, f"event/v2-demo/{name}")
        return outer_zip

    js_root = tmp_path / "js_root"
    js_root.mkdir()
    repo_root = Path(__file__).resolve().parents[4]
    js_script = (
        "import fs from 'node:fs/promises';\n"
        "import { inspectAssetPackage } from './lib/workbench/asset-packages.mjs';\n"
        "const manifest = JSON.parse(await fs.readFile('./workbench/manifest.json', 'utf8'));\n"
        "const bytes = await fs.readFile(process.argv[1]);\n"
        "const res = await inspectAssetPackage(process.argv[2], manifest, { bytes, filename: 'event-v2-outer.zip' });\n"
        "const cand = res.candidates[0];\n"
        "console.log(JSON.stringify({ kind: cand.kind, status: cand.status, missing: cand.missing, count: res.candidates.length, format: cand.metadata?.format, verdict: cand.metadata?.verdict, hold_ticks: cand.metadata?.hold_ticks, total_ticks: cand.metadata?.total_ticks }));\n"
    )

    def inspect_js(outer_zip):
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", js_script, str(outer_zip), str(js_root)],
            cwd=repo_root,
            env=_node_test_env(os.environ),
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return json.loads(proc.stdout.strip().splitlines()[-1])

    staging_script = repo_root / ".agents/skills/forge-game-engineering/scripts/stage_assets.py"
    stage_event = runpy.run_path(str(staging_script))["stage_event"]
    outer_zip = build_outer_zip()
    assert stage_event(outer_zip, tmp_path / "valid", "Assets/Event")["eventFormat"] == "coip-dual-track-v2"
    js_out = inspect_js(outer_zip)
    assert js_out["kind"] == "event"
    assert js_out["status"] == "material", js_out
    assert js_out["count"] == 1
    assert js_out["verdict"] == delivery.PASS

    # The optional exposure timestamps can mix integer and fractional seconds.
    # Legacy interruption advice cannot be replayed on a variable-hold clock.
    with_pts = deepcopy(measurements)
    with_pts["kinematic_reconstruction"]["sampling"]["exposure_sheet"]["pts_seconds"] = [0, *pts_2s[1:]]
    delivery.inspect_delivery(zip_path, measurements=with_pts)
    standalone = tmp_path / "stage_assets.py"
    standalone.write_bytes(staging_script.read_bytes())
    stage_copy = runpy.run_path(str(standalone))["stage_event"]
    for field, value in (("pts_seconds", [0.01, *pts_2s[1:]]), ("pts_seconds", [False, *pts_2s[1:]]),
                         ("interruption", "ask"), ("interruption", "direct")):
        bad = deepcopy(with_pts)
        kr = bad["kinematic_reconstruction"]
        if field == "pts_seconds":
            kr["sampling"]["exposure_sheet"][field] = value
        else:
            kr["delivered_prop_mode"] = "parametric"
            bad["interaction_quality"]["interruption"].update(
                branch="parametric", replay={"retained_mpx": [0] * 49}, synchronization={"action": value},
            )
        with pytest.raises(ValueError, match=field):
            delivery.inspect_delivery(zip_path, measurements=bad)
        (outer_dir / "measurements.json").write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ValueError, match=field):
            stage_copy(build_outer_zip(), tmp_path / "invalid", "Assets/Event")
    (outer_dir / "measurements.json").write_text(json.dumps(measurements), encoding="utf-8")

    # Rebuild both layers so the validators see the same stage, with valid hashes.
    def rewrite_stage(**changes):
        path = outer_dir / "dual-track.zip"
        with ZipFile(zip_path) as zin, ZipFile(path, "w", ZIP_DEFLATED) as zout:
            stage_obj = json.loads(zin.read("stage.json"))
            stage_bytes = json.dumps({**stage_obj, **changes}).encode("utf-8")
            manifest_obj = json.loads(zin.read("manifest.json"))
            manifest_obj["S"]["sha256"] = hashlib.sha256(stage_bytes).hexdigest()
            zout.writestr("stage.json", stage_bytes)
            zout.writestr("manifest.json", json.dumps(manifest_obj))
            for name in zin.namelist():
                if name not in ("stage.json", "manifest.json"):
                    zout.writestr(name, zin.read(name))
        return path

    with pytest.raises(ValueError, match="变拍停留拍数"):
        delivery.inspect_delivery(rewrite_stage(frame_durations=[1] * 8))

    for changes in (
        dict(actor_origin_start=[1.5, 4], actor_origin_end=[8.5, 4]),
        dict(actor_origin_start=[1, 4, 0], actor_origin_end=[8, 4, 0]),
        dict(actor_origin_start=[True, 4]),
        dict(actor_origin_end=["8", 4]),
        dict(actor_origin_start={"0": 1, "1": 4}),
        dict(actor_delta=[7, False]),
        dict(actor_delta=[7.0, 0]),
        dict(actor_delta=[6, 0]),
    ):
        inner = rewrite_stage(**changes)
        outer = build_outer_zip()
        with pytest.raises(ValueError, match="actor_"):
            stage_event(outer, tmp_path / "invalid", "Assets/Event")
        assert inspect_js(outer)["status"] == "incomplete", changes
        with pytest.raises(ValueError, match="角色"):
            delivery.inspect_delivery(inner)


# ---------------------------------------------------------------------------
# 5. Decoded GIF Observable Timeline (w/ Coalescing) & Spritesheet Pixel Order
# ---------------------------------------------------------------------------


def _decode_coalesced_gif_timeline(gif_path: Path) -> list[tuple[bytes, int]]:
    """Decode GIF frames and coalesce consecutive identical RGBA frames by summing durations."""
    runs: list[tuple[bytes, int]] = []
    with Image.open(gif_path) as im:
        for i in range(getattr(im, "n_frames", 1)):
            im.seek(i)
            rgba = im.convert("RGBA").tobytes()
            dur = int(im.info.get("duration", 0))
            if runs and runs[-1][0] == rgba:
                runs[-1] = (rgba, runs[-1][1] + dur)
            else:
                runs.append((rgba, dur))
    return runs


@pytest.mark.parametrize("holds,loop", [(None, False), ([3, 5, 2, 1, 6, 7], True)])
def test_preview_keeps_fully_transparent_intervals_and_timing(tmp_path, holds, loop):
    paths = []
    positions = [None, 1, None, None, 5, None]
    for i, x in enumerate(positions):
        frame = Image.new("RGBA", (13, 8))
        if x is not None:
            frame.putpixel((x, 3), (40, 44, 52, 255))
        paths.append(tmp_path / f"{i}.png")
        frame.save(paths[-1])
    path = tmp_path / "preview.gif"
    report = build_gif(paths, path, fps=8, hold_ticks=holds, base_hz=24, loop=loop)
    with Image.open(path) as gif:
        assert ("loop" in gif.info) is loop
        assert gif.size == (13, 8)
    runs = _decode_coalesced_gif_timeline(path)
    delays = report["durations_ms"]
    assert [ms for _, ms in runs] == [delays[0], delays[1], delays[2]+delays[3], delays[4], delays[5]]
    for (rgba, _), x in zip(runs, (None, 1, None, 5, None), strict=True):
        image = Image.frombytes("RGBA", (13, 8), rgba)
        assert image.getbbox() == (None if x is None else (x, 3, x + 1, 4))


def test_decoded_gif_variable_hold_observable_timeline_and_spritesheet_order(tmp_path: Path):
    size = (8, 8)
    holds_2s = [4, 6, 5, 8, 7, 5, 6, 7]
    # Intentionally make slots 3 & 4 identical to exercise Pillow duplicate-frame coalescing!
    colors = [
        (220, 40, 40, 255),
        (40, 220, 40, 255),
        (40, 40, 220, 255),
        (220, 220, 40, 255),
        (220, 220, 40, 255),  # duplicate of slot 3!
        (220, 40, 220, 255),
        (40, 220, 220, 255),
        (240, 240, 240, 255),
    ]
    png_bytes = []
    raw_images = []
    for idx, rgba in enumerate(colors):
        im = _solid_box(size, (1, 1, 7, 7), rgba)
        raw_images.append(im)
        buf = BytesIO()
        im.save(buf, format="PNG")
        png_bytes.append(buf.getvalue())

    pkg = tmp_path / "role_pkg"
    info = write_sprite_files(pkg, png_bytes, fps=24, hold_ticks=holds_2s, base_hz=24)
    assert info["gif_durations_ms"] == [170, 250, 210, 330, 290, 210, 250, 290]
    assert info["gif_total_duration_ms"] == 2000

    # Decode GIF and verify coalesced observable transitions!
    runs = _decode_coalesced_gif_timeline(pkg / "preview.gif")
    # 8 slots with slots 3 & 4 identical -> 7 coalesced visual runs; merged run duration = 330 + 290 = 620 ms!
    assert len(runs) == 7
    assert [dur for _, dur in runs] == [170, 250, 210, 620, 210, 250, 290]
    cum_gif_ms = [0, *itertools.accumulate(dur for _, dur in runs)]
    # Expected coalesced tick boundaries: [0, 4, 10, 15, 30, 35, 41, 48]
    expected_ticks = [0, 4, 10, 15, 30, 35, 41, 48]
    assert cum_gif_ms[3] == 630  # tick 15 = 62.5 cs -> 63 cs = 630 ms!
    max_err = max(
        abs(Fraction(obs_ms, 1) - Fraction(1000 * t, 24))
        for obs_ms, t in zip(cum_gif_ms, expected_ticks)
    )
    assert max_err <= Fraction(5, 1)

    # Verify spritesheet pixel order matches frames/0001.png .. 0008.png exactly!
    with Image.open(pkg / "spritesheet.png") as sheet_im:
        sheet_rgba = sheet_im.convert("RGBA")
        assert sheet_rgba.size == (size[0] * 8, size[1])
        for slot, expected_im in enumerate(raw_images):
            crop = sheet_rgba.crop((slot * size[0], 0, (slot + 1) * size[0], size[1]))
            assert crop.tobytes() == expected_im.tobytes()

    # Verify legacy build_gif (hold_ticks=None) stays bit-identical to V2 scalar FPS!
    frame_paths = [pkg / "frames" / f"{i:04}.png" for i in range(1, 9)]
    legacy_gif = build_gif(frame_paths, tmp_path / "legacy.gif", fps=8.0)
    assert legacy_gif["durations_ms"] == [120, 130, 130, 120, 120, 130, 130, 120]
    assert legacy_gif["total_duration_ms"] == 1000


# ---------------------------------------------------------------------------
# 6. Interruption Unsupported-Clock Gate (R2-M1)
# ---------------------------------------------------------------------------


def test_interruption_observer_gates_variable_hold_and_non_1s_before_running(monkeypatch: pytest.MonkeyPatch):
    observer = InterruptionObserver()

    def _must_not_run(*args, **kwargs):
        raise AssertionError("legacy 1s observer._report must not be invoked on variable-hold or non-1s clocks")

    monkeypatch.setattr(observer, "_report", _must_not_run)

    # 1) 1s variable-hold [2,4,2,4,4,2,3,3] @ 24 Hz (same 1.0s span, but variable hold!)
    indices = [0, 3, 7, 10, 14, 18, 21, 24]
    pts_1s = [i / 24.0 for i in range(25)]
    res_var = observer.report(
        [], (0, 0), None, None, {}, pts_1s,
        {"indices": indices, "hold_ticks": [2, 4, 2, 4, 4, 2, 3, 3], "base_hz": 24, "total_ticks": 24},
        "parametric", [],
    )
    assert res_var["status"] == "experimental"
    assert res_var["decision"] == "unavailable"
    assert res_var["reason"] == "unsupported_clock"
    assert res_var["synchronization"] == {"action": "review", "reason": "unsupported_clock"}
    assert res_var["source_indices"] == indices

    # 2) 2s uniform clock (non-1s duration)
    pts_2s = [i / 24.0 for i in range(49)]
    res_2s = observer.report(
        [], (0, 0), None, None, {}, pts_2s,
        {"indices": [0, 6, 12, 18, 25, 32, 40, 48]},
        "parametric", [],
    )
    assert res_2s["status"] == "experimental"
    assert res_2s["decision"] == "unavailable"
    assert res_2s["reason"] == "unsupported_clock"
    assert res_2s["synchronization"] == {"action": "review", "reason": "unsupported_clock"}

    # CR-L1: Genuine 24-frame 24fps 1s clip (span = 23/24 s) MUST NOT be falsely rejected as unsupported_clock,
    # while an equal-hold v2 clock (clock_version=1) MUST be rejected!
    pts_24f_1s = [i / 24.0 for i in range(24)]
    assert clock_unsupported([0, 3, 6, 9, 12, 16, 20, 23], pts=pts_24f_1s) is None
    assert clock_unsupported(indices, pts=pts_1s, duration_seconds=25 / 24, base_hz=24) is None
    for duration in (None, 1, 26 / 24):
        assert clock_unsupported(indices, pts=[i / 24 for i in range(26)],
                                 duration_seconds=duration)["reason"] == "unsupported_clock"
    assert clock_unsupported(indices, pts=pts_1s, hold_ticks=[3] * 8, base_hz=24,
                             total_ticks=24)["reason"] == "unsupported_clock"
    v2_equal = clock_unsupported(indices, pts=pts_1s, hold_ticks=[3] * 8, base_hz=24, total_ticks=24, clock_version=1)
    assert v2_equal is not None and v2_equal["reason"] == "unsupported_clock"


# ---------------------------------------------------------------------------
# 7. Codex Review Remediation Regression Tests (CR-H4..CR-H9, CR-M5, CR-L1)
# ---------------------------------------------------------------------------


def test_cr_h5_explicit_total_ticks_and_scalar_research_duration(tmp_path: Path):
    """CR-H5: sample_branch_rd rejects missing/mismatched total_ticks; scalar research generates 49f@24Hz for 2s."""
    from sprite_pipeline.coip.event_sampling import sample_branch_rd

    clock_1s = trd.build_rational_clock(
        Fraction(1, 12288), [i * 512 for i in range(25)], frame_durations_ticks=[512] * 25, cfr_frame_rate=Fraction(24, 1),
    )
    frames_1s = [_solid_box((16, 16), (2, 2, 10, 10), (40, 120, 220, 255)) for _ in range(25)]

    # Missing total_ticks / delivery_total_ticks MUST fail (no heuristic guessing from source length).
    with pytest.raises(ValueError, match="total_ticks"):
        sample_branch_rd(clock_1s, frames_1s, None, None, {}, {"motion": "in_place"})

    # Mismatched 1s source vs 48-tick (2s) delivery MUST fail!
    with pytest.raises(ValueError, match="incompatible"):
        sample_branch_rd(clock_1s, frames_1s, None, None, {}, {"motion": "in_place"}, total_ticks=48)

    # Unsupported 3s (72-tick) delivery MUST fail!
    with pytest.raises(ValueError, match="unsupported RD total_ticks"):
        sample_branch_rd(clock_1s, frames_1s, None, None, {}, {"motion": "in_place"}, total_ticks=72)


def test_cr_h6_unknown_contact_vetoes_rd_to_fallback_merged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """CR-H6: Unbound silhouette references (100% unknown contact) + required window MUST veto to FALLBACK_MERGED."""
    root = tmp_path / "unknown_contact"
    root.mkdir()
    tok, anchors, kin, masks = _build_split_video_fixture(root, early_motion_before_contact=False)
    # Remove effector/target part bindings so inspect_sequence() yields 100% unknown contact!
    kin.pop("effector_box", None)
    kin.pop("target_box", None)
    kin["interaction"]["contact_first"] = False
    _patch_sam(monkeypatch, root, masks)

    res = delivery.split_video(root, tok, anchors, ground=28, actor_delta=(4, 0), kinematics=kin,
        legacy_scalar_upload_sha256=hashlib.sha256((root / "coip-vidu" / tok / "upload.json").read_bytes()).hexdigest())
    kr = res["kinematic_reconstruction"]
    assert kr["package_verdict"] == delivery.FALLBACK
    assert kr["merged_source"] == "purified_merged_fallback"
    assert kr["temporal_rd"]["dual_track_feasible"] is False
    assert any("contact" in r for r in res["reasons"])


def test_cr_h7_hinge_envelope_exclusions_enforced_on_rd_path():
    """CR-H7: Invalid hinge_envelope interior frames from order_risks() are excluded on RD path (<8 safe -> fallback)."""
    from sprite_pipeline.coip.event_sampling import sample_branch_rd

    n = 25
    clock = trd.build_rational_clock(
        Fraction(1, 12288), [i * 512 for i in range(n)], frame_durations_ticks=[512] * n, cfr_frame_rate=Fraction(24, 1),
    )
    frames = [_solid_box((16, 16), (2, 2, 10, 10), (40, 120, 220, 255)) for _ in range(n)]
    # Synthetic hinge observation where order_risks reports hinge_envelope = [1..23] (<8 safe frames remain!).
    obs_frames = [
        {
            "index": i,
            "scope": "part_edge",
            "position": -6.0 if i == 0 else (6.0 if i == n - 1 else (-6.0 + 12.0 * i / (n - 1))),
            "span": (-6, 0) if i == 0 else ((0, 6) if i == n - 1 else (-5, 5)),
            "activation": None,
            "contact": {"valid": True, "status": "adjacent" if 4 <= i <= 18 else "separated", "shared_edge": 8},
        }
        for i in range(n)
    ]
    obs = {
        "frames": obs_frames,
        "failures": [],
        "required": list(range(4, 19)),
        "response": None,
        "order": {"contact_first": True, "first_possible": 4, "before_contact": [], "hinge_envelope": list(range(1, 24))},
    }
    kin = {
        "motion": "hinge_swing",
        "amount": 12,
        "delivery_total_ticks": 24,
        "interaction": {"version": 1, "contact": [0.16, 0.76], "contact_first": True, "sampling": "rd_variable_hold"},
    }
    res = sample_branch_rd(clock, frames, obs, obs, {"delivered_prop_mode": "sam_fallback"}, kin)
    assert res["dual_track_feasible"] is False
    assert res["hinge_envelope"] == list(range(1, 24))
    assert set(range(1, 24)).issubset(set(res["risks"]))
    corrected = deepcopy(obs)
    corrected["order"]["hinge_envelope"] = []
    for source, actual in ((obs, corrected), (corrected, obs)):
        one_sided = sample_branch_rd(clock, frames, source, actual, {"delivered_prop_mode": "sam_fallback"}, kin)
        assert one_sided["hinge_envelope"] == list(range(1, 24))
        assert not one_sided["dual_track_feasible"]
        diag = one_sided["rejected_candidate_diagnostics"]
        for key in ("indices", "hold_ticks", "objective_cost", "contact_coverage", "audit"):
            assert diag["candidate_" + key] is None
        assert diag["candidate_reasons"] and "missing_required_contact_coverage" not in diag["candidate_reasons"]
        assert one_sided["fallback_schedule_audit"]["schedule_ok"]


def test_cr_h8_fallback_resolves_against_purified_reference_and_reports_delivered_distortion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """CR-H8: Temporal fallback clears candidate dual-track witnesses, preserves diagnostics, and logs RGB+Alpha distortion."""
    fb_root = tmp_path / "fallback_h8"
    fb_root.mkdir()
    tok_fb, anchors_fb, kin_fb, masks_fb = _build_split_video_fixture(fb_root, early_motion_before_contact=True)
    _patch_sam(monkeypatch, fb_root, masks_fb)

    res_fb = delivery.split_video(fb_root, tok_fb, anchors_fb, ground=28, actor_delta=(4, 0), kinematics=kin_fb,
        legacy_scalar_upload_sha256=hashlib.sha256((fb_root / "coip-vidu" / tok_fb / "upload.json").read_bytes()).hexdigest())
    kr = res_fb["kinematic_reconstruction"]
    trd_meta = kr["temporal_rd"]
    samp = kr["sampling"]

    assert kr["package_verdict"] == delivery.FALLBACK
    assert kr["merged_source"] == "purified_merged_fallback"
    diag = trd_meta["rejected_candidate_diagnostics"]
    assert diag is not None
    assert trd_meta["temporal_reasons"] == diag["candidate_reasons"]
    if diag["candidate_contact_coverage"] is None:
        assert "missing_required_contact_coverage" not in res_fb["reasons"]
    assert trd_meta["fallback_schedule_audit"]["schedule_ok"] is True
    # Merged fallback MUST NOT retain candidate dual-track contact witnesses!
    assert samp["contact_coverage"]["retained"] == []
    assert samp["contact_coverage"]["witnessed"] == []
    # Delivered distortion computed from decoded PNGs reports both RGB L1 and Alpha L1!
    dd = trd_meta["delivered_distortion"]
    assert set(("total_rgb_l1", "mean_rgb_l1", "total_alpha_l1", "mean_alpha_l1")).issubset(dd.keys())
    assert dd["mean_rgb_l1"] >= 0.0 and dd["mean_alpha_l1"] >= 0.0


def test_cr_h9_and_m5_inspect_delivery_rejects_mixed_v1_role_non24hz_mismatch_measurements_and_unsafe_dirs(tmp_path: Path):
    """CR-H9 & CR-M5: Freeze canonical v2 schema, measurement hold parity, and safe ZIP directory policy."""
    size = (16, 16)
    holds_2s = [4, 6, 5, 8, 7, 5, 6, 7]
    indices_2s = [0, 6, 12, 18, 25, 32, 40, 48]
    pts_2s = [round(i / 24.0, 6) for i in indices_2s]
    tracks = []
    merged = []
    blank_u = Image.new("L", size, 0)
    for k in range(8):
        a = _solid_box(size, (1 + k, 4, 5 + k, 12), (40 + k * 20, 120, 220, 255))
        p = _solid_box(size, (6 + k // 2, 6, 10 + k // 2, 12), (220, 180 - k * 15, 40, 255))
        tracks.append(VisibleLayers(actor=a, prop=p, unresolved=blank_u))
        merged.append(Image.alpha_composite(p, a))
    p_end = tracks[-1].prop
    sweep = dual.alpha_sweep(merged)

    pkg_dir = tmp_path / "v2_strict"
    dual.export_dual_tracks(
        pkg_dir, tracks, merged, p_end, native_size=(32, 32),
        source_indices=indices_2s, pts_seconds=pts_2s, fps=24, ground_y=12,
        actor_origins=((1, 4), (8, 4)), sweep=sweep, clean_native_sweep=sweep,
        verdict=delivery.PASS, merged_source="recomposited_dual_tracks",
        hold_ticks=holds_2s, base_hz=24, clock_version=1,
    )
    base_zip = tmp_path / "base.zip"
    with ZipFile(base_zip, "w", ZIP_DEFLATED) as zf:
        for file in sorted(pkg_dir.rglob("*")):
            if file.is_file():
                zf.write(file, file.relative_to(pkg_dir).as_posix())

    def _rebuild_with_edits(out_zip: Path, mutator, *, extra_dirs: tuple[str, ...] = ()) -> Path:
        with ZipFile(base_zip) as zin:
            blobs = {item.filename: zin.read(item.filename) for item in zin.infolist() if not item.is_dir()}
        mutator(blobs)
        # Refresh manifest hashes for edited JSONs
        manifest = json.loads(blobs["manifest.json"])
        manifest["S"]["sha256"] = hashlib.sha256(blobs["stage.json"]).hexdigest()
        for role, key in (("actor", "F_A"), ("prop", "F_P"), ("merged", "merged_comparator")):
            manifest[key]["sha256"] = hashlib.sha256(blobs[f"{role}/manifest.json"]).hexdigest()
        blobs["manifest.json"] = json.dumps(manifest).encode("utf-8")
        with ZipFile(out_zip, "w", ZIP_DEFLATED) as zout:
            for d in extra_dirs:
                zout.writestr(d, b"")
            for name, data in sorted(blobs.items()):
                zout.writestr(name, data)
        return out_zip

    # Keep both layers of hashes valid so these failures exercise the media decoder.
    def replace_media(role, field, payload):
        def edit(blobs):
            key = f"{role}/manifest.json"
            track = json.loads(blobs[key])
            ref = track[field]
            blobs[f"{role}/{ref['path']}"] = payload
            ref["sha256"] = hashlib.sha256(payload).hexdigest()
            blobs[key] = json.dumps(track).encode()
        return _rebuild_with_edits(tmp_path / "media.zip", edit)

    def image_bytes(fmt, dimensions):
        output = BytesIO()
        Image.new("RGB", dimensions).save(output, format=fmt)
        return output.getvalue()

    gif = image_bytes("GIF", size)
    for role, field, payload, pattern in (
        ("merged", "preview", b"GIF89a", "GIF"),
        ("actor", "preview", image_bytes("GIF", (16, 15)), "GIF"),
        ("prop", "preview", gif[:-8] + b";", "GIF"),
        ("merged", "preview", gif[:-1] + b",\x00\x00;", "GIF"),
        ("merged", "spritesheet", image_bytes("PNG", size), "spritesheet"),
        ("actor", "spritesheet", image_bytes("PNG", (129, 16)), "spritesheet"),
        ("prop", "spritesheet", image_bytes("GIF", (128, 16)), "spritesheet"),
    ):
        with pytest.raises(ValueError, match=pattern):
            delivery.inspect_delivery(replace_media(role, field, payload), playback=True)
    # Coalesced GIFs and grids with a partially filled last row remain valid.
    assert delivery.inspect_delivery(replace_media("merged", "preview", gif))[1] == gif
    delivery.inspect_delivery(replace_media("actor", "spritesheet", image_bytes("PNG", (48, 48))))

    for member, field, value in (
        ("stage.json", "source_indices", None), ("stage.json", "pts_seconds", [0, None, *pts_2s[2:]]),
        ("stage.json", "size", [16, False]), ("stage.json", "fps", "24"),
        ("manifest.json", "uncertainty", None), ("actor/manifest.json", "frames", None),
        ("prop/manifest.json", "frames", [None] * 8),
    ):
        def corrupt_container(blobs):
            obj = json.loads(blobs[member])
            obj[field] = value
            blobs[member] = json.dumps(obj).encode()
        with pytest.raises(ValueError, match="舞台|轨道|帧序"):
            delivery.inspect_delivery(_rebuild_with_edits(tmp_path / "structure.zip", corrupt_container))

    for field, value in (("clock_version", True), ("merged_source", None),
                         ("merged_source", "legacy_observed_foreground")):
        def change_manifest(blobs):
            obj = json.loads(blobs["manifest.json"])
            if value is None:
                del obj[field]
            else:
                obj[field] = value
            blobs["manifest.json"] = json.dumps(obj).encode()
        with pytest.raises(ValueError):
            delivery.inspect_delivery(_rebuild_with_edits(tmp_path / "invalid.zip", change_manifest))

    for extra, pattern in (({"event/C:/": b""}, "路径"), ({"actor/": b"x"}, "payload"),
                           ({"a/b": b"b", "a": b"a"}, "collision"),
                           ({"a": b"a", "a/b": b"b"}, "collision")):
        bad = tmp_path / "malformed.zip"
        with ZipFile(bad, "w") as archive:
            for name, data in extra.items():
                archive.writestr(name, data)
        with pytest.raises(ValueError, match=pattern):
            delivery.inspect_delivery(bad)

    # 1) CR-H9: Actor manifest declaring coip-role-playback-v1 inside v2 MUST be rejected!
    def _mut_mixed_v1(blobs):
        actor = json.loads(blobs["actor/manifest.json"])
        actor["format"] = "coip-role-playback-v1"
        blobs["actor/manifest.json"] = json.dumps(actor).encode("utf-8")

    with pytest.raises(ValueError, match="轨道顺序与共享时钟不匹配"):
        delivery.inspect_delivery(_rebuild_with_edits(tmp_path / "mixed_v1.zip", _mut_mixed_v1))

    # 2) CR-H9: Changing all clocks to 12 Hz (48 ticks -> 4.0s) MUST be rejected!
    def _mut_12hz(blobs):
        for key in ("manifest.json", "stage.json", "actor/manifest.json", "prop/manifest.json", "merged/manifest.json"):
            obj = json.loads(blobs[key])
            if "base_hz" in obj:
                obj["base_hz"] = 12
            if "fps" in obj:
                obj["fps"] = 12
            blobs[key] = json.dumps(obj).encode("utf-8")

    with pytest.raises(ValueError, match="变拍时钟"):
        delivery.inspect_delivery(_rebuild_with_edits(tmp_path / "hz12.zip", _mut_12hz))

    # 3) CR-H9: Mismatched measurement holds [6,4,5,8,7,5,6,7] vs canonical stage MUST be rejected!
    bad_measurements = {
        "kinematic_reconstruction": {
            "package_verdict": delivery.PASS,
            "merged_source": "recomposited_dual_tracks",
            "package_source_indices": indices_2s,
            "temporal_rd": {
                "clock_version": 1,
                "base_hz": 24,
                "total_ticks": 48,
                "hold_ticks": [6, 4, 5, 8, 7, 5, 6, 7],
                "frame_durations": [6, 4, 5, 8, 7, 5, 6, 7],
            },
        }
    }
    with pytest.raises(ValueError, match="不一致"):
        delivery.inspect_delivery(base_zip, measurements=bad_measurements)

    # 4) CR-M5: Validated parent directory entries (actor/, actor/frames/, etc.) are accepted,
    #    while traversal "../" or stray directories are rejected!
    ok_dirs_zip = _rebuild_with_edits(
        tmp_path / "ok_dirs.zip", lambda _b: None,
        extra_dirs=("actor/", "actor/frames/", "prop/", "prop/frames/", "merged/", "merged/frames/", "uncertainty/"),
    )
    ok_contract, _, _ = delivery.inspect_delivery(ok_dirs_zip)
    assert ok_contract["format"] == "coip-dual-track-v2"

    bad_dir_zip = _rebuild_with_edits(tmp_path / "bad_dir.zip", lambda _b: None, extra_dirs=("../escape/",))
    with pytest.raises(ValueError, match="交互包路径"):
        delivery.inspect_delivery(bad_dir_zip)

    # 5) CR-L1: Legacy v1 package omits "format" key from inspect_delivery() contract dict.
    v1_dir = tmp_path / "v1_legacy"
    dual.export_dual_tracks(
        v1_dir, tracks, merged, p_end, native_size=(32, 32),
        source_indices=indices_2s, pts_seconds=pts_2s, fps=8.0, ground_y=12,
        actor_origins=((1, 4), (8, 4)), sweep=sweep, clean_native_sweep=sweep,
        verdict=delivery.PASS, merged_source="recomposited_dual_tracks",
    )
    v1_zip = tmp_path / "v1.zip"
    with ZipFile(v1_zip, "w", ZIP_DEFLATED) as zf:
        for file in sorted(v1_dir.rglob("*")):
            if file.is_file():
                zf.write(file, file.relative_to(v1_dir).as_posix())
    v1_contract, _, _ = delivery.inspect_delivery(v1_zip)
    assert set(v1_contract) == {"verdict", "stage", "applied_to_measured_tracks", "dual_tracks_playable",
                                "sha256", "verified_files"}
    audit = dict(version=1, mode="shadow", status="experimental", source_indices=indices_2s,
                 applied_to_playback=False, applied_to_measured_tracks=False, branch="parametric",
                 synchronization={"action": "ask"}, replay={"retained_mpx": 0, "source_indices": indices_2s})
    score = dict(interaction_quality=dict(interruption=audit, applied_to_measured_tracks=False),
                 kinematic_reconstruction=dict(delivered_prop_mode="parametric"))
    delivery.inspect_delivery(v1_zip, measurements=score)
    audit["applied_to_playback"] = True
    with pytest.raises(ValueError, match="interruption"):
        delivery.inspect_delivery(v1_zip, measurements=score)


def test_cr_h4_extract_video_frames_surfaces_clock_value_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """CR-H4: extract_video_frames MUST propagate RationalClock.from_ffprobe ValueError rather than swallowing it."""
    clip = tmp_path / "clip.mp4"
    _make_mp4(clip, num_frames=8, fps=24, width=16, height=16)
    ref = FileRef.capture(tmp_path, clip)

    def _bad_clock(*args, **kwargs):
        raise ValueError("contradictory stream.duration vs duration_ts")

    monkeypatch.setattr(trd.RationalClock, "from_ffprobe", classmethod(_bad_clock))
    with pytest.raises(ValueError, match="contradictory"):
        extract_video_frames(tmp_path, ref, strict_clock=True)


def test_frozen_request_duration_wins_before_publish_or_replay(tmp_path):
    kin = {"interaction": {"sampling": "rd_variable_hold"}, "delivery_total_ticks": 24}
    preview = {"kinematics": kin}
    assert delivery._frozen_rd_ticks({"generation": {"duration": 1}}, preview, kin) == 24
    for request in ({"expected_total_ticks": 48}, {"generation": {"duration": 2}},
                    {"generation": {"duration": 2}, "expected_total_ticks": 24},
                    {"generation": {"duration": True}}, {}):
        with pytest.raises(ValueError, match="duration|expected_total_ticks"):
            delivery.publish(tmp_path, dict(anchors={}, spec={}, request=request, preview=preview))
    with pytest.raises(ValueError, match="duration"):
        delivery._frozen_rd_ticks({"expected_total_ticks": 24},
                                  {"research_conditioning": {"options": {"duration": 2}}}, kin)
