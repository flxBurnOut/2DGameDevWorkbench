"""Offline two-colour fixtures for the raw marker profile and real delivery path."""
from __future__ import annotations

import base64
import json
from io import BytesIO
from itertools import product
from types import SimpleNamespace
from zipfile import ZipFile

import numpy as np
import pytest
from PIL import Image, ImageDraw

from sprite_pipeline.coip import event_delivery
from sprite_pipeline.coip.dual_track import Observation
from sprite_pipeline.coip.interruption import Replay, analyze
from sprite_pipeline.coip.interruption.markers import _background, measure
from sprite_pipeline.coip.interruption.observer import (
    InterruptionObserver, _admitted, _disagreement, _retained, _rgba,
)
from sprite_pipeline.coip.sam_bridge import VisibleLayers
from sprite_pipeline.jsonio import atomic_write_json, sha256_file

SIZE = (64, 48)
BG = (216, 0, 250)
WHITE = (232, 244, 250)
RED = (237, 69, 67)
BASE = [0, 3, 7, 10, 14, 17, 21, 24]


def sprites(dx=0):
    actor, prop = (Image.new("RGBA", SIZE) for _ in range(2))
    pen = ImageDraw.Draw(actor)
    pen.rectangle((10 + dx, 12, 19 + dx, 32), fill=(36, 68, 92))
    pen.rectangle((20 + dx, 16, 23 + dx, 20), fill=WHITE)
    pen = ImageDraw.Draw(prop)
    pen.rectangle((24 + dx, 16, 36 + dx, 32), fill=(36, 118, 80))
    pen.rectangle((24 + dx, 16, 28 + dx, 20), fill=RED)
    return actor, prop


def sequence():
    frames, pure = [], []
    for t in range(25):
        actor, prop = sprites(0 if t < 12 else 8)
        fg = Image.alpha_composite(prop, actor)
        frames.append(Image.alpha_composite(Image.new("RGBA", SIZE, BG), fg))
        pure.append(Observation(fg, VisibleLayers(actor, prop, Image.new("L", SIZE))))
    monitor = InterruptionObserver()
    monitor(pure, [sprites(i)[1] for i in range(9)])
    kin = dict(motion="translate", amount=8, effector_box=[20, 16, 24, 21],
               target_box=[24, 16, 29, 21], pivot=[24, 32], interaction=dict(
                   version=1, contact=[0, 1], interruption=dict(physics_hz=120, fault_budget=0)))
    return monitor, dict(frames=frames, shift=(0, 0), actor=sprites()[0], prop=sprites()[1],
                         kin=kin, pts=[round(i / 24, 6) for i in range(25)],
                         sampling=dict(indices=BASE), branch="parametric", layers=[o.measured for o in pure])


def test_regret_keeps_shared_ownership_switches_and_ties():
    fixed = np.array([5, 4, 2, 2], dtype=np.int64)
    optional = np.array([[8, 1, 2], [4, 3, 4], [0, 5, 0], [0, 5, 0]], dtype=np.int64)
    costs = [fixed + optional @ bits for bits in product([0, 1], repeat=3)]
    exact = [q for q in range(4) if all(min(row[q] - row[r] for row in costs) <= 0 for r in range(4))]
    assert _admitted(fixed, optional) == exact
    assert _admitted(fixed, optional[:, :0]) == [2, 3]


def test_background_flood_does_not_erase_enclosed_background_coloured_hole():
    rgb = np.full((12, 12, 3), BG, dtype=float)
    rgb[3:9, 3:9] = RED
    rgb[5:7, 5:7] = BG
    border = np.ones((12, 12), bool)
    border[1:-1, 1:-1] = False
    _, _, live, edge = _background(rgb, border)
    assert live[3, 3] and edge[3, 3]
    assert not live[5, 5] and not edge[4, 4]


def test_marker_channel_is_independent_and_keeps_hand_when_target_disappears():
    monitor, args = sequence()
    args["frames"][7].paste(BG, (24, 16, 29, 21))
    args["frames"][9].paste(BG, (20, 16, 24, 21))
    args["frames"][10].paste(WHITE, (20, 16, 24, 21))
    xs, hands, gaps = measure(*(args[k] for k in ["frames", "shift", "actor", "prop", "kin"]), monitor.bank)
    assert xs == list(range(28000, 37000, 1000))
    assert hands[7] == 21500 and gaps[7] is None
    assert hands[9] is None and gaps[9] is None
    assert hands[10] == 21500 and gaps[10] == 1000
    assert hands[-1] == 29500
    shifted = [Image.new("RGBA", SIZE, BG) for _ in hands]
    for raw, dst in zip(args["frames"], shifted):
        dst.paste(raw, (1, -2))
    assert measure(shifted, (-1, 2), args["actor"], args["prop"], args["kin"],
                   monitor.bank) == (xs, hands, gaps)


def test_transparency_consensus_and_retained_material_are_independent_of_outline():
    monitor, args = sequence()
    p = args["prop"]
    transparent = p.copy()
    transparent.putpixel((0, 0), (128, 99, 33, 0))
    altered = p.copy()
    altered.putpixel((25, 19), (211, 80, 80, 255))
    bank = np.stack([_rgba(x) for x in (p, transparent, altered)])
    diff = _disagreement(bank, [[0, 1], [0, 1, 2]], monitor.purified)
    assert [d["total"] for d in diff] == [0, 1]
    assert _retained(bank, (0, 0, 1), args["layers"][:1]) == [0]
    assert _retained(bank, (0, 1, 2), args["layers"][:1]) is None
    old = monitor.report(**args)
    assert old["synchronization"]["action"] == "direct"
    args["layers"][4] = SimpleNamespace(prop=altered)
    new = monitor.report(**args)
    assert new["synchronization"] == dict(action="review", reason="unverified_layer")
    assert new["replay"]["evidence"] == old["replay"]["evidence"]
    assert new["prefix_mpx"] == old["prefix_mpx"]


def test_replay_preserves_sampled_events_and_separately_witnessed_contact():
    monitor, args = sequence()
    args["sampling"].update(events=dict(reach=[2, 3], transition=[10, 11, 12]),
                            contact_coverage=dict(witnessed=[13, 14]))
    report = monitor.report(**args)
    assert report["replay"]["required_groups"] == [[2, 3], [10, 11, 12], [13, 14]]
    assert analyze(Replay.model_validate(report["replay"]))["synchronization"] == report["synchronization"]


def test_review_reads_only_the_original_content_addressed_source(tmp_path):
    from sprite_pipeline.coip.backends import _blob
    raw = Image.new("RGB", (128, 96), BG)
    raw.paste(RED, (20, 18, 30, 32))
    blob = BytesIO()
    raw.save(blob, format="PNG")
    ref = _blob(tmp_path, blob.getvalue(), "png")
    report = dict(sensor="light_glove_red_marker_v1", registration=[1, -1],
                  reading_sha256={"9": ref.sha256}, slot_question={"frame": 9},
                  synchronization={"question": {"frame": 8}})
    frames = event_delivery.reading_frames(tmp_path, report, SIZE)
    assert list(frames) == ["9"]
    with Image.open(BytesIO(base64.b64decode(frames["9"]))) as projected:
        assert projected.size == SIZE and projected.getpixel((11, 8)) == RED
    (tmp_path / ref.path).write_bytes(b"changed")
    assert not event_delivery.reading_frames(tmp_path, report, SIZE)


@pytest.mark.parametrize("branch", ["merged_only", "sam_fallback", "sam_hidden_grip", "legacy_repair"])
def test_only_parametric_dual_track_can_get_a_schedule(branch):
    monitor, args = sequence()
    args.update(branch=branch, layers=[])
    report = monitor.report(**args)
    assert report["decision"] == "yes"
    assert report["synchronization"]["action"] == "review"
    assert report["replay"]["retained_mpx"] is None


def test_unsupported_conditions_and_failed_diagnostic_never_pass(monkeypatch):
    monitor, args = sequence()
    assert InterruptionObserver().report(**args)["reason"] == "missing_bank"
    args["kin"]["interaction"]["reversible"] = True
    assert monitor.report(**args)["reason"] == "unsupported_motion"
    args["kin"]["interaction"]["reversible"] = False
    args["pts"][1] += .002
    assert monitor.report(**args)["reason"] == "unsupported_clock"
    args["pts"][1] -= .002
    args["sampling"]["selected_risks"] = [3]
    assert monitor.report(**args)["synchronization"]["reason"] == "sampling_review"
    args["kin"]["target_box"] = list(args["prop"].getbbox())
    assert monitor.report(**args)["reason"] == "missing_parts"
    monkeypatch.setattr(monitor, "_report", lambda *a: 1 / 0)
    broken = monitor.report(**args)
    assert broken["decision"] == "unavailable" and broken["reason"] == "observation_failed"


def test_real_split_only_adds_diagnostic_to_measurements(tmp_path, monkeypatch):
    _, data = sequence()
    a0, p0 = sprites()
    a1, p1 = sprites(8)
    anchors = {"actor-start": a0, "actor-end": a1, "prop-start": p0, "prop-end": p1,
               "merged-start": Image.alpha_composite(p0, a0), "merged-end": Image.alpha_composite(p1, a1),
               "stationary": Image.new("RGBA", SIZE)}
    video = tmp_path / "coip-video"
    upload = tmp_path / "coip-vidu" / "clip"
    video.mkdir()
    upload.mkdir(parents=True)
    atomic_write_json(upload / "upload.json", dict(background=list(BG), tolerance=40))
    refs = []
    for t, frame in enumerate(data["frames"]):
        path = video / f"{t}.png"
        frame.save(path)
        refs.append(dict(path=f"coip-video/{t}.png", sha256=sha256_file(path)))
    atomic_write_json(video / "clip.json", dict(width=SIZE[0], height=SIZE[1], fps=24,
                                               pts_seconds=data["pts"], frames=refs))

    def masks(root, *, frame_index):
        frame = data["layers"][frame_index]
        return {"actor": frame.actor.getchannel("A"), "prop": frame.prop.getchannel("A")}

    monkeypatch.setattr(event_delivery, "SamBridge", lambda root: SimpleNamespace(
        weights=video / "clip.json", python=video / "clip.json"))
    fake = SimpleNamespace(grid=SimpleNamespace(native_mask=lambda im: im), owner_masks=masks)
    monkeypatch.setattr(event_delivery.dual, "track_owners", lambda *a, **kw: fake)

    def split(kin):
        score = event_delivery.split_video(tmp_path, "clip", anchors, 33, (8, 0), kinematics=kin,
                                           legacy_scalar_upload_sha256=sha256_file(upload / "upload.json"))
        with ZipFile(tmp_path / "delivery.zip") as package:
            members = {name: package.read(name) for name in package.namelist()}
        return json.loads(json.dumps(score)), members

    kin = data["kin"]
    before, old = split({**kin, "interaction": dict(version=1, contact=[0, 1])})
    after, new = split(kin)
    assert before["kinematic_reconstruction"]["delivered_prop_mode"] == "parametric"
    assert new == old
    report = after["interaction_quality"].pop("interruption")
    assert report["decision"] == "yes" and report["native_range"] == [12, 12]
    assert report["source_indices"] == BASE
    assert report["synchronization"]["action"] == "direct"
    assert report["applied_to_playback"] is report["applied_to_measured_tracks"] is False
    assert analyze(Replay.model_validate(report["replay"]))["synchronization"] == report["synchronization"]
    assert after == before
    kin["interaction"]["grip"] = "wrapped"
    merged, _ = split(kin)
    report = merged["interaction_quality"]["interruption"]
    assert report["branch"] == "merged_only"
    assert report["synchronization"] == dict(action="review", reason="merged_only")
