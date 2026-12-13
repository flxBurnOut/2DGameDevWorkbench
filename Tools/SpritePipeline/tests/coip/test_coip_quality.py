"""Regression probes for geometry, contact visibility and recovery. No service needed."""
from __future__ import annotations

import numpy as np
import pytest
from PIL import Image, ImageChops, ImageDraw

from sprite_pipeline.coip import kinematic_recovery as kr, prop_kinematics as motion
from sprite_pipeline.coip.dual_track import Observation
from sprite_pipeline.coip.sam_bridge import split_visible
from sprite_pipeline.coip.stage_ops import visible_mask


def rect(box, color, size=(64, 40)):
    image = Image.new("RGBA", size)
    ImageDraw.Draw(image).rectangle(box, fill=color)
    return image


def observe(a, p):
    fg = Image.alpha_composite(p, a)
    am = visible_mask(a)
    return Observation(fg, split_visible(fg, am, ImageChops.subtract(visible_mask(p), am)))


@pytest.mark.parametrize("reversed_clock", [False, True])
def test_visible_contact_recovery_uses_current_frame_and_never_copies_a_pose(reversed_clock):
    actor = rect((4, 12, 14, 25), "blue")
    prop = rect((19, 12, 23, 25), "orange")
    reach = actor.copy()
    reach.paste("blue", (15, 16, 19, 20))
    confirmed = observe(reach, prop)
    lost = observe(actor, prop)
    unknown = kr.measure_visible(confirmed.foreground, visible_mask(actor),
                                 visible_mask(prop), visible_mask(confirmed.foreground))
    # Same visible current sample with SAM ownership lost in two different stages.
    raw = confirmed.foreground.copy()
    raw.paste((7, 5, 249, 255), (15, 16, 19, 20))
    frames = [confirmed.foreground, raw, raw, lost.foreground]
    obs = [confirmed, unknown, lost, lost]
    if reversed_clock:
        frames.reverse()
        obs.reverse()
    out, audit = kr._protect_contact(frames, obs, [{"background_used": (255,0,255)}]*4,
                                     (0, 0), actor, kr.extract_palette(prop))
    assert audit["restored_pixels"] == 32 and not audit["uncertain_frames"]
    assert sum(r["source_only"] for r in audit["per_frame"]) == 16
    assert out[1 if reversed_clock else 2].measured.actor.getpixel((16,17)) == (7,5,249,255)
    for i in [1,2]:
        assert out[i].measured.unresolved.getbbox() is None
        assert out[i].measured.actor.getpixel((16,17))[3] == 255
    assert out[0 if reversed_clock else -1].measured.actor.getpixel((16,17))[3] == 0
    assert lost.foreground.getpixel((16,17))[3] == 0
    assert unknown.measured.unresolved.histogram()[255] == 16


def test_ambiguous_contact_does_not_invent_ownership_or_erase_merged_evidence():
    actor = rect((4, 12, 14, 25), "blue")
    prop = rect((19, 12, 23, 25), "orange")
    obs = observe(actor, prop)
    raw = obs.foreground.copy()
    raw.paste("blue", (15, 16, 19, 20))
    obs_out, audit = kr._protect_contact([raw], [obs], [{"background_used": (255,0,255)}],
                                         (0,0), actor, kr.extract_palette(prop))
    assert audit["uncertain_frames"] == [0] and not audit["restored_pixels"]
    assert obs_out[0].foreground.getpixel((16,17)) == (0,0,255,255)
    assert obs_out[0].measured.actor.getpixel((16,17))[3] == 0
    assert obs_out[0].measured.unresolved.histogram()[255] == 16


@pytest.mark.parametrize("horizontal", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_legal_hinge_sweep_round_trips_without_losing_narrow_extents(horizontal, reverse):
    door = rect((16, 11, 28, 29), "brown")
    actor = rect((1, 11, 5, 29), "blue")
    axis = "horizontal" if horizontal else "vertical"
    if horizontal:
        door, actor = (x.transpose(Image.Transpose.TRANSPOSE) for x in (door, actor))
    parts = motion.split_prop(door)
    seq = motion.hinge_sweep_candidates(parts, pivot=28, start_extent=-12, end_extent=8, axis=axis)
    assert len(seq) == 20
    if reverse:
        seq.reverse()
    p0, p1 = seq[0][1], seq[-1][1]
    params = dict(pivot=(28, 28), axis=axis, amount=seq[-1][0], tip_inset=0, base_on_top=True)
    extents, _, _, _ = kr._build_hinge_candidates(p0, p1, Image.new("L", door.size), **params)
    assert extents == [x for x, _ in seq]
    res = kr.reconstruct_kinematic_prop([observe(actor, image) for _, image in seq],
                                       a0=actor, p0=p0, p1=p1, motion="hinge_swing", stationary=None, **params)
    assert res.mode == "parametric" and res.min_vt_iou == 1
    assert list(res.theta_path) == extents


def test_same_width_hinge_preserves_distinct_terminal_candidate():
    actor = rect((1, 11, 5, 29), "blue")
    door = rect((28, 11, 40, 29), "brown")
    end = motion.hinge_swing(motion.split_prop(door), pivot=28, extent=12, tip_inset=2).render()
    seq = [observe(actor, door)] * 8 + [observe(actor, end)] * 17
    res = kr.reconstruct_kinematic_prop(seq, a0=actor, p0=door, p1=end, motion="hinge_swing",
                                       stationary=None, pivot=(28, 29), amount=12, tip_inset=2)
    assert res.mode == "parametric"
    assert res.candidate_indices == (0,) * 8 + (1,) * 17
    assert res.props[-1].tobytes() == end.tobytes()


@pytest.mark.parametrize("kind", ["translate", "hinge_swing"])
def test_occluded_sequence_not_scored_as_perfect_and_no_temporal_mix(kind):
    actor = rect((2, 11, 8, 25), "blue")
    cover = rect((14, 9, 49, 26), "blue")
    prop = rect((20, 13, 25, 18), "brown")
    parts = motion.split_prop(prop)
    p1 = (motion.translate(parts, (18, 0)) if kind == "translate"
          else motion.hinge_swing(parts, pivot=20, extent=18)).render()
    seq = [observe(actor, prop)] + [observe(cover, prop)] * 23 + [observe(actor, p1)]
    fit = kr.reconstruct_kinematic_prop(seq, a0=actor, p0=prop, p1=p1, motion=kind,
                                       amount=18, stationary=None, pivot=(20, 18))
    assert fit.mode == "sam_fallback" and fit.fallback_reason == "low_observability_exceeded"
    assert fit.max_consec_low_obs == 23 and fit.vt_iou_per_frame[12] is None
    assert fit.motion_evidence[12]["moving_iou"] is None
    assert fit.added_occluded_coverage_px_total == 0
    assert all(p is obs.measured.prop for p, obs in zip(fit.props, seq))


def test_static_pedestal_cannot_hide_reversed_motion():
    actor = rect((1, 4, 8, 21), "blue")
    base = rect((10, 24, 58, 38), "gray")
    p0 = Image.alpha_composite(base, rect((18, 15, 28, 18), "brown"))
    parts = motion.split_prop(p0, base=visible_mask(base))
    p1 = motion.translate(parts, (0, 3)).render()
    wrong = motion.translate(parts, (0, -3)).render()
    seq = [observe(actor, p) for p in [p0]*6 + [wrong]*13 + [p1]*6]
    res = kr.reconstruct_kinematic_prop(seq, a0=actor, p0=p0, p1=p1, stationary=base, motion="translate",
                                       pivot=None, amount=0, amount_y=3)
    assert res.min_vt_iou > .82 and res.motion_evidence[12]["moving_iou"] < .82
    assert res.fallback_reason == "out_of_manifold_motion"
    assert res.recomposited_coupling_delta["delta_bg_intrusion_px"] == 0


def test_color_only_regression_and_not_applicable_metrics():
    actor = rect((2, 11, 8, 25), "green")
    p0 = rect((20, 13, 25, 18), "brown")
    p1 = motion.translate(motion.split_prop(p0), (18, 0)).render()
    seq = [observe(actor, p0)]
    for i in range(1, 24):
        x = 20 + round(i * 18 / 24)
        seq.append(observe(actor, rect((x,13,x+5,18), "blue")))
    seq.append(observe(actor, p1))
    opts = dict(a0=actor, p0=p0, p1=p1, stationary=None, pivot=None, amount=18)
    fit = kr.reconstruct_kinematic_prop(seq, motion="translate", **opts)
    assert fit.min_vt_iou == 1 and fit.mean_vt_mae > 100
    assert fit.fallback_reason == "visible_appearance_regression"
    assert fit.appearance_error_frames == tuple(range(1,24))
    idle = kr.reconstruct_kinematic_prop(seq, motion="in_place", **opts)
    assert idle.mean_vt_iou is None and idle.mean_vt_mae is None
    assert idle.vt_iou_per_frame == (None,)*25 and not idle.candidate_indices


def test_mild_color_drift_and_approved_terminal_response_are_retained():
    actor = rect((1, 8, 6, 30), "blue")
    p0 = rect((15, 12, 22, 23), (150, 90, 60, 255))
    p1 = rect((23, 12, 30, 23), (150, 90, 60, 255))
    p1.paste("gold", (23, 12, 31, 24))
    frames = [p0] + [rect((15+x, 12, 22+x, 23), (156, 83, 69, 255))
                     for x in range(1, 9)] + [p1] * 4
    fit = kr.reconstruct_kinematic_prop([observe(actor, p) for p in frames], a0=actor, p0=p0, p1=p1,
                                       motion="translate", amount=8, stationary=None, pivot=None)
    assert fit.mode == "parametric" and not fit.appearance_error_frames
    assert fit.props[-1].tobytes() == p1.tobytes()
    assert fit.theta_path[-5] == fit.theta_path[-1] == (8, 0)
    assert fit.candidate_indices[-5] != fit.candidate_indices[-1]


def test_nonempty_visible_patch_cannot_disambiguate_hidden_door_width():
    actor = rect((1, 11, 5, 28), "blue")
    cover = rect((27, 6, 46, 32), "blue")
    p0 = rect((20, 10, 30, 28), "brown")
    p1 = rect((20, 10, 41, 28), "brown")
    seq = [observe(actor, p0)] + [observe(cover, p0)] * 10 + [observe(actor, p1)]
    result = kr.reconstruct_kinematic_prop(seq, a0=actor, p0=p0, p1=p1, stationary=None,
                                          motion="hinge_swing", pivot=(20, 28), amount=21)
    assert result.fallback_reason == "low_observability_exceeded"
    assert result.max_consec_low_obs == 10
    assert all(m["observed_px"] > 0 and m["ambiguous_projection"] for m in result.motion_evidence[1:-1])
    assert not result.motion_evidence[-1]["ambiguous_projection"]


def test_empty_holdout_has_no_score_and_false_fill_still_counts():
    prop = rect((10, 12, 14, 25), "brown")
    occluder = visible_mask(rect((2, 1, 5, 30), "blue"))
    score = kr.evaluate_heldout_occlusion_recovery([prop], [prop], [occluder])
    assert score["occluded_iou"] is None and score["occluded_texture_mae"] is None
    assert score["occluded_union_px"] == score["occluded_intersection_px"] == 0
    wrong = prop.copy()
    wrong.putpixel((4, 4), (180, 80, 80, 255))
    score = kr.evaluate_heldout_occlusion_recovery([wrong], [prop], [occluder])
    assert score["occluded_iou"] == 0 and score["occluded_false_fill_px"] == 1
