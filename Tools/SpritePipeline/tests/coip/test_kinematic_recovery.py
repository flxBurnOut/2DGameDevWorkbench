"""Unit tests for COIP v2 kinematic_recovery (Modules A, B, C and run_kinematic_recovery)."""
from __future__ import annotations

import json
import numpy as np
import pytest
from PIL import Image, ImageChops, ImageDraw

from sprite_pipeline.coip.dual_track import Observation, measure_visible, project_visible, translate_observation
from sprite_pipeline.coip.gates import clean_unresolved, palette as extract_palette
from sprite_pipeline.coip.kinematic_recovery import (
    KinematicPropResult,
    deflicker_actor_sequence,
    purify_and_project_hd_frame,
    reconstruct_kinematic_prop,
    run_kinematic_recovery,
)
from sprite_pipeline.coip.prop_kinematics import hinge_swing, split_prop, translate
from sprite_pipeline.coip.sam_bridge import VisibleLayers, split_visible
from sprite_pipeline.coip.stage_ops import visible_mask


def _rect_rgba(size: tuple[int, int], box: tuple[int, int, int, int], color: tuple[int, int, int, int]) -> Image.Image:
    im = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(im).rectangle(box, fill=color)
    return im


def _make_obs(actor_im: Image.Image, prop_im: Image.Image) -> Observation:
    """Build a synthetic stage-resolution Observation where actor occludes prop."""
    size = actor_im.size
    fg = prop_im.copy()
    fg.paste(actor_im, (0, 0), actor_im)
    am = visible_mask(actor_im)
    # Visible SAM prop only sees pixels not occluded by the actor.
    pm = Image.fromarray(
        ((np.array(prop_im)[:, :, 3] > 0) & (~(np.array(actor_im)[:, :, 3] > 0))).astype(np.uint8) * 255,
        mode="L",
    )
    return Observation(fg, split_visible(fg, am, pm))


# ---------------------------------------------------------------------------
# Module A Tests
# ---------------------------------------------------------------------------

def test_module_a_enclosed_magenta_hole_punched_from_witness_and_sam():
    stage_size = (32, 32)
    scale = 4
    hd_size = (stage_size[0] * scale, stage_size[1] * scale)
    base_bg = (255, 0, 255)
    drifted_bg = (248, 8, 246)  # slight video background drift within safe separation

    iron = (50, 58, 70)
    legal_pink = (212, 62, 208)  # legitimate interior foreground color in c_guard
    actor_blue = (45, 95, 195)
    c_guard = {iron, legal_pink, actor_blue}

    hd = Image.new("RGBA", hd_size, (*drifted_bg, 255))
    draw = ImageDraw.Draw(hd)
    # Closed iron crown ring on stage coords x=14..24, y=8..20 (HD x=56..99, y=32..83)
    draw.rectangle((14 * scale, 8 * scale, 25 * scale - 1, 21 * scale - 1), fill=(*iron, 255))
    # Enclosed background hole inside the crown: stage x=17..21, y=11..15
    draw.rectangle((17 * scale, 11 * scale, 22 * scale - 1, 16 * scale - 1), fill=(*drifted_bg, 255))
    # Legitimate pinkish gem embedded inside the iron body: stage x=18..20, y=18..19
    draw.rectangle((18 * scale, 18 * scale, 21 * scale - 1, 20 * scale - 1), fill=(*legal_pink, 255))
    # Actor block on the left: stage x=4..9, y=10..20
    draw.rectangle((4 * scale, 10 * scale, 10 * scale - 1, 21 * scale - 1), fill=(*actor_blue, 255))

    # SAM prop mask mistakenly covers the entire crown bbox INCLUDING the enclosed hole!
    prop_sam = Image.new("L", hd_size, 0)
    ImageDraw.Draw(prop_sam).rectangle((14 * scale, 8 * scale, 25 * scale - 1, 21 * scale - 1), fill=255)
    actor_sam = Image.new("L", hd_size, 0)
    ImageDraw.Draw(actor_sam).rectangle((4 * scale, 10 * scale, 10 * scale - 1, 21 * scale - 1), fill=255)

    obs, stats = purify_and_project_hd_frame(
        hd,
        actor_sam,
        prop_sam,
        base_background=base_bg,
        base_tolerance=40,
        c_guard=c_guard,
        stage_size=stage_size,
    )

    assert stats["used_adaptive_key"] is True
    assert stats["background_used"] == list(drifted_bg)
    assert stats["holes_punched_hd"] == (5 * scale) * (5 * scale)
    assert stats["sam_prop_holes_punched_hd"] == (5 * scale) * (5 * scale)

    # Every pixel inside the enclosed hole must be transparent in BOTH witness/foreground AND SAM prop!
    fg_arr = np.array(obs.foreground)
    prop_arr = np.array(obs.measured.prop)
    unres_arr = np.array(obs.measured.unresolved)
    assert np.all(fg_arr[11:16, 17:22, 3] == 0)
    assert np.all(prop_arr[11:16, 17:22, 3] == 0)
    assert np.all(unres_arr[11:16, 17:22] == 0)

    # Legitimate interior foreground (including pink gem in c_guard) must have 0 false kills!
    assert np.all(prop_arr[18:20, 18:21, 3] == 255)
    assert tuple(prop_arr[18, 19, :3]) == legal_pink
    assert np.all(fg_arr[10:21, 4:10, 3] == 255)


def test_module_a_thin_wire_survives_and_faint_halo_removed_with_medoid():
    stage_size = (24, 24)
    scale = 4
    hd_size = (stage_size[0] * scale, stage_size[1] * scale)
    bg = (255, 0, 255)
    iron = (40, 44, 52)
    steel = (70, 90, 120)
    c_guard = {iron, steel}

    hd = Image.new("RGBA", hd_size, (*bg, 255))
    arr = np.array(hd)

    # 1) 1-stage-px vertical thin wire at stage x=5, y=4..16 blended with magenta at alpha=0.45 (>= 0.25)
    wire_rgb = tuple(int(round(0.45 * f + 0.55 * b)) for f, b in zip(iron, bg))
    arr[4 * scale:17 * scale, 5 * scale:6 * scale, :3] = wire_rgb

    # 2) Solid steel block at stage x=12..17, y=6..14 with H.264 ringing on outer 1 HD px of each 4x4 cell
    for sy in range(6, 15):
        for sx in range(12, 18):
            y0, x0 = sy * scale, sx * scale
            # Outer ring noisy ringing color
            arr[y0:y0 + scale, x0:x0 + scale, :3] = (120, 130, 150)
            # Center 2x2 core pure steel
            arr[y0 + 1:y0 + scale - 1, x0 + 1:x0 + scale - 1, :3] = steel

    # 3) Faint magenta halo (alpha=0.12 < 0.25) along the right edge of steel block (2 HD px = 50% of cell x=18)
    halo_rgb = tuple(int(round(0.12 * f + 0.88 * b)) for f, b in zip(steel, bg))
    arr[6 * scale:15 * scale, 18 * scale:18 * scale + 2, :3] = halo_rgb

    hd = Image.fromarray(arr, mode="RGBA")
    actor_sam = Image.new("L", hd_size, 0)
    prop_sam = Image.new("L", hd_size, 0)
    d = ImageDraw.Draw(prop_sam)
    d.rectangle((5 * scale, 4 * scale, 6 * scale - 1, 17 * scale - 1), fill=255)
    # SAM mistakenly includes the 2-HD-px faint halo strip on x=18 (which would pass min_coverage=0.5 without unmix)
    d.rectangle((12 * scale, 6 * scale, 18 * scale + 1, 15 * scale - 1), fill=255)

    obs, stats = purify_and_project_hd_frame(
        hd,
        actor_sam,
        prop_sam,
        base_background=bg,
        base_tolerance=12,  # low tolerance so faint halo enters narrow-band unmix instead of boundary_foreground
        c_guard=c_guard,
        stage_size=stage_size,
        alpha_delete_thresh=0.25,
    )

    assert stats["medoid_enabled"] is True
    assert stats["unmix_despilled_hd"] > 0
    assert stats["unmix_punched_hd"] > 0

    prop_arr = np.array(obs.measured.prop)
    # 1-px thin wire must NOT be erased, and its RGB must be despilled back to iron!
    assert np.all(prop_arr[4:17, 5, 3] == 255)
    assert np.max(np.abs(prop_arr[10, 5, :3].astype(int) - np.array(iron))) <= 2

    # Faint halo (alpha=0.12 < 0.25) must be punched transparent
    assert np.all(prop_arr[6:15, 18, 3] == 0)

    # Full-coverage interior cells of steel block must pick exact center-core medoid (steel)
    assert tuple(prop_arr[10, 14, :3]) == steel

    # Observation consistency: clean_unresolved must accept obs without RGB disagreement error
    actor_ref = _rect_rgba(stage_size, (0, 0, 2, 2), (20, 80, 180, 255))
    prop_ref = _rect_rgba(stage_size, (12, 6, 17, 14), (*steel, 255))
    repair = clean_unresolved(
        obs.foreground, obs.measured, actor_ref, prop_ref, isolation_px=2, seam_px=2, rgb_margin=12
    )
    assert repair.applied_to_measured_tracks is False


def test_module_a_falls_back_to_base_bg_when_border_not_separated():
    stage_size = (16, 16)
    hd_size = (32, 32)
    base_bg = (255, 0, 255)
    fg_col = (40, 120, 60)
    # Fill entire frame border with fg_col so _observe_key returns low_separation
    hd = Image.new("RGBA", hd_size, (*fg_col, 255))
    ImageDraw.Draw(hd).rectangle((8, 8, 23, 23), fill=(*base_bg, 255))
    actor_sam = Image.new("L", hd_size, 0)
    prop_sam = Image.new("L", hd_size, 255)

    obs, stats = purify_and_project_hd_frame(
        hd,
        actor_sam,
        prop_sam,
        base_background=base_bg,
        base_tolerance=30,
        c_guard={fg_col},
        stage_size=stage_size,
    )
    assert stats["used_adaptive_key"] is False
    assert stats["background_used"] == list(base_bg)
    assert stats["tolerance_used"] == 30
    assert stats["medoid_enabled"] is False
    # Center magenta hole was punched cleanly using fallback base_bg
    assert np.all(np.array(obs.measured.prop)[5:11, 5:11, 3] == 0)


# ---------------------------------------------------------------------------
# Module B Tests
# ---------------------------------------------------------------------------

def test_module_b_translate_reconstructs_occluded_crate_with_zero_holes():
    stage_size = (48, 32)
    actor_col = (40, 90, 200, 255)
    crate_col = (160, 110, 55, 255)

    a0 = _rect_rgba(stage_size, (6, 10, 15, 25), actor_col)
    p0 = _rect_rgba(stage_size, (16, 14, 27, 25), crate_col)
    parts = split_prop(p0)
    p1 = translate(parts, (14, 0)).render()

    dxs = [0, 2, 4, 6, 8, 10, 12, 14]
    registered = []
    for i, dx in enumerate(dxs):
        prop_gt = translate(parts, (dx, 0)).render()
        actor_im = _rect_rgba(stage_size, (6 + dx, 10, 15 + dx, 25), actor_col)
        # On mid frames, actor's hand reaches 3 px into the crate's left face, occluding it!
        if 2 <= i <= 5:
            ImageDraw.Draw(actor_im).rectangle((16 + dx, 16, 18 + dx, 21), fill=actor_col)
        registered.append(_make_obs(actor_im, prop_gt))

    res = reconstruct_kinematic_prop(
        registered,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=None,
        motion="translate",
        pivot=None,
        amount=14,
    )

    assert isinstance(res, KinematicPropResult)
    assert res.applied_to_measured_tracks is False
    assert res.mode == "parametric"
    assert res.fallback_reason is None
    assert res.theta_path == tuple((dx, 0) for dx in dxs)
    assert res.mean_vt_iou >= 0.99
    assert res.added_occluded_coverage_px_total == 4 * (3 * 6)  # 4 frames x 18 occluded pixels
    assert res.recovery_accuracy == "unknown"
    assert res.candidate_added_occluded_coverage_px_total == res.added_occluded_coverage_px_total
    assert res.recomposited_coupling_delta["delta_detach_gt2"] == 0
    assert res.recomposited_coupling_delta["delta_pen_gt2"] == 0


def test_module_b_hinge_swing_recovers_hand_occluded_door():
    stage_size = (64, 40)
    actor_col = (45, 95, 195, 255)
    jamb_col = (70, 50, 35, 255)
    door_col = (165, 115, 60, 255)
    border_col = (95, 65, 30, 255)

    jamb = _rect_rgba(stage_size, (30, 8, 32, 31), jamb_col)

    # Closed door on left of jamb (x=25..29) + jamb (x=30..32)
    p0 = jamb.copy()
    ImageDraw.Draw(p0).rectangle((25, 10, 29, 29), fill=door_col, outline=border_col)

    # Open door on right of jamb (x=33..48) + jamb (x=30..32)
    p1 = jamb.copy()
    ImageDraw.Draw(p1).rectangle((33, 10, 48, 29), fill=door_col, outline=border_col)
    parts1 = split_prop(p1, base=visible_mask(jamb))

    a0 = _rect_rgba(stage_size, (10, 12, 22, 31), actor_col)
    # Door stays closed for frames 0..2, swings open smoothly through extents 5, 9, 13, then full open 15
    seq_extents = [-7, -7, -7, 5, 9, 13, 15, 15, 15, 15]
    registered = []
    for i, ext in enumerate(seq_extents):
        if ext == -7:
            prop_gt = p0.copy()
        elif ext == 15:
            prop_gt = p1.copy()
        else:
            prop_gt = hinge_swing(parts1, pivot=33, extent=ext).render()
        actor_im = a0.copy()
        # Hand reaches across the door panel during frames 3..7, occluding a 5x5 patch!
        if 3 <= i <= 7:
            ImageDraw.Draw(actor_im).rectangle((34, 17, 38, 21), fill=actor_col)
        registered.append(_make_obs(actor_im, prop_gt))

    res = reconstruct_kinematic_prop(
        registered,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=jamb,
        motion="hinge_swing",
        pivot=(33, 20),
        amount=15,
    )

    assert res.applied_to_measured_tracks is False
    assert res.mode == "parametric"
    assert res.fallback_reason is None
    assert res.mean_vt_iou >= 0.95
    assert res.added_occluded_coverage_px_total > 0
    assert res.recovery_accuracy == "unknown"
    assert res.candidate_added_occluded_coverage_px_total == res.added_occluded_coverage_px_total


def test_module_b_hinge_swing_reverse_motion_triggers_whole_sequence_oom_fallback():
    stage_size = (64, 40)
    actor_col = (45, 95, 195, 255)
    jamb_col = (70, 50, 35, 255)
    door_col = (165, 115, 60, 255)
    border_col = (95, 65, 30, 255)

    jamb = _rect_rgba(stage_size, (30, 8, 32, 31), jamb_col)
    p0 = jamb.copy()
    ImageDraw.Draw(p0).rectangle((26, 10, 29, 29), fill=door_col, outline=border_col)
    p1 = jamb.copy()
    ImageDraw.Draw(p1).rectangle((33, 10, 48, 29), fill=door_col, outline=border_col)
    a0 = _rect_rgba(stage_size, (4, 12, 12, 31), actor_col)

    # Video violates physics: on frames 3..6 the door intrudes LEFTWARD (x=15..29) instead of opening right!
    registered = []
    for i in range(10):
        if i < 3:
            prop_obs = p0.copy()
        elif i <= 6:
            prop_obs = jamb.copy()
            ImageDraw.Draw(prop_obs).rectangle((15, 10, 29, 29), fill=door_col, outline=border_col)
        else:
            prop_obs = p1.copy()
        registered.append(_make_obs(a0, prop_obs))

    res = reconstruct_kinematic_prop(
        registered,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=jamb,
        motion="hinge_swing",
        pivot=(33, 20),
        amount=15,
    )

    assert res.mode == "sam_fallback"
    assert res.fallback_reason == "out_of_manifold_motion"
    assert res.max_consec_oom >= 2
    assert res.added_occluded_coverage_px_total == 0
    # Whole-sequence fallback iron rule: NEVER mix parametric & SAM per frame!
    for t in range(len(registered)):
        assert res.props[t].tobytes() == registered[t].measured.prop.tobytes()


def test_module_b_in_place_immediate_fallback_without_brightness_interpolation():
    stage_size = (32, 32)
    a0 = _rect_rgba(stage_size, (4, 8, 11, 24), (40, 80, 180, 255))
    p0 = _rect_rgba(stage_size, (18, 8, 25, 24), (70, 65, 60, 255))  # unlit lantern
    p1 = _rect_rgba(stage_size, (18, 8, 25, 24), (255, 220, 90, 255))  # lit lantern

    registered = [_make_obs(a0, p0), _make_obs(a0, p0), _make_obs(a0, p1), _make_obs(a0, p1)]
    res = reconstruct_kinematic_prop(
        registered,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=p0,
        motion="in_place",
        pivot=None,
        amount=0,
    )

    assert res.mode == "sam_fallback"
    assert res.fallback_reason == "in_place_no_kinematics"
    assert res.applied_to_measured_tracks is False
    for t, obs in enumerate(registered):
        assert res.props[t].tobytes() == obs.measured.prop.tobytes()
    # Confirm zero invented brightness-interpolated colors
    allowed_colors = extract_palette(p0) | extract_palette(p1)
    for prop_im in res.props:
        assert extract_palette(prop_im) <= allowed_colors


def test_module_b_rotate_2d_rotsprite_bridge_and_low_obs_cap():
    from sprite_pipeline.coip.kinematic_recovery import _rotate_supersampled

    stage_size = (48, 48)
    actor_col = (40, 90, 190, 255)
    base_col = (80, 80, 88, 255)
    shaft_col = (145, 145, 155, 255)
    knob_col = (225, 40, 40, 255)  # exclusive red knob color

    base = _rect_rgba(stage_size, (20, 30, 28, 36), base_col)
    mov0 = Image.new("RGBA", stage_size, (0, 0, 0, 0))
    d = ImageDraw.Draw(mov0)
    d.rectangle((23, 14, 25, 29), fill=shaft_col)
    d.rectangle((22, 11, 26, 14), fill=knob_col)

    pivot = (24, 30)
    p0 = mov0.copy()
    p0.paste(base, (0, 0), base)

    rot_end = _rotate_supersampled(mov0, pivot, -60.0, supersample=4)
    p1 = rot_end.copy()
    p1.paste(base, (0, 0), base)

    a0 = _rect_rgba(stage_size, (4, 16, 12, 36), actor_col)
    angles = [0, 0, 0, -6, -12, -18, -24, -30, -36, -42, -48, -54, -60, -60, -60]

    def make_seq(occlude_frames: set[int]) -> list[Observation]:
        seq = []
        for i, ang in enumerate(angles):
            if ang == 0:
                prop_gt = p0.copy()
            elif ang == -60:
                prop_gt = p1.copy()
            else:
                r = _rotate_supersampled(mov0, pivot, float(ang), supersample=4)
                r.paste(base, (0, 0), base)
                prop_gt = r
            actor_im = a0.copy()
            if i in occlude_frames:
                # Actor hand completely covers the moving lever arm on these frames
                ImageDraw.Draw(actor_im).rectangle((6, 8, 30, 29), fill=actor_col)
            seq.append(_make_obs(actor_im, prop_gt))
        return seq

    # Case 1: 2 consecutive occluded frames (<= 3 cap and 2/15 <= 15%) -> bridged cleanly in parametric mode!
    res_ok = reconstruct_kinematic_prop(
        make_seq({6, 7}),
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=base,
        motion="rotate_2d",
        pivot=pivot,
        amount=-60,
    )
    assert res_ok.mode == "parametric"
    assert res_ok.fallback_reason is None
    assert res_ok.max_consec_low_obs <= 3
    assert len(res_ok.bridged_low_obs_frames) == 2
    assert res_ok.added_occluded_coverage_px_total > 0
    # RotSprite majority voting must never invent colors outside p0 | p1
    legal_prop_pal = extract_palette(p0) | extract_palette(p1)
    for prop_im in res_ok.props:
        assert extract_palette(prop_im) <= legal_prop_pal

    # Case 2: 4 consecutive occluded frames (> 3 cap) -> honest whole-sequence fallback!
    res_fail = reconstruct_kinematic_prop(
        make_seq({5, 6, 7, 8}),
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=base,
        motion="rotate_2d",
        pivot=pivot,
        amount=-60,
    )
    assert res_fail.mode == "sam_fallback"
    assert res_fail.fallback_reason == "low_observability_exceeded"
    assert res_fail.max_consec_low_obs == 4


def test_module_b_translate_coupling_regression_triggers_fallback():
    stage_size = (48, 32)
    actor_col = (40, 90, 200, 255)
    crate_col = (160, 110, 55, 255)

    a0 = _rect_rgba(stage_size, (6, 10, 15, 25), actor_col)
    p0 = _rect_rgba(stage_size, (16, 14, 25, 25), crate_col)
    parts = split_prop(p0)
    p1 = translate(parts, (10, 0)).render()

    # Construct a sequence where on frame 2, actor sits at x=6..15 and visible prop has a 1-px touch
    # at x=16, while the bulk of the crate jumped to dx=4 (x=20..29) so candidate dx=4 creates gap=5 > 2!
    registered = []
    for i, dx in enumerate([0, 2, 4, 6, 8, 10]):
        prop_gt = translate(parts, (dx, 0)).render()
        actor_im = _rect_rgba(stage_size, (6 + dx, 10, 15 + dx, 25), actor_col)
        if i == 2:
            # Actor stayed back at dx=0 while crate body is at dx=4, except old SAM prop had 1-px bridge at x=17
            actor_im = _rect_rgba(stage_size, (6, 10, 15, 25), actor_col)
            prop_with_bridge = prop_gt.copy()
            prop_with_bridge.putpixel((17, 18), crate_col)
            registered.append(_make_obs(actor_im, prop_with_bridge))
        else:
            registered.append(_make_obs(actor_im, prop_gt))

    res = reconstruct_kinematic_prop(
        registered,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=None,
        motion="translate",
        pivot=None,
        amount=10,
        max_oom_ratio=0.25,
    )
    assert res.mode == "sam_fallback"
    assert res.fallback_reason == "coupling_regression"
    assert res.recomposited_coupling_delta["coupling_regression"] is True
    for t in range(len(registered)):
        assert res.props[t].tobytes() == registered[t].measured.prop.tobytes()


# ---------------------------------------------------------------------------
# Module C Tests
# ---------------------------------------------------------------------------

def test_module_c_reduces_static_flicker_with_zero_moving_limb_ghosting():
    stage_size = (48, 32)
    coat_dark = (40, 44, 52)
    coat_mid = (52, 57, 67)  # close in Oklab (~0.036 apart) so small noise flips Voronoi boundary
    skin = (235, 190, 155)
    glove = (210, 45, 45)

    a0 = Image.new("RGBA", stage_size, (0, 0, 0, 0))
    d0 = ImageDraw.Draw(a0)
    d0.rectangle((6, 6, 15, 21), fill=(*coat_dark, 255))
    d0.rectangle((8, 8, 13, 12), fill=(*coat_mid, 255))
    d0.rectangle((9, 2, 12, 5), fill=(*skin, 255))
    d0.rectangle((16, 12, 18, 15), fill=(*glove, 255))

    # Midpoint jitter colors oscillating narrowly across the coat_dark / coat_mid Voronoi boundary
    # Midpoint in RGB is ~(46, 50, 59): +/- 2 flips nearest swatch while frame diff stays tiny (< 0.02 Oklab)
    jitter_a = (45, 49, 58)  # slightly closer to coat_dark
    jitter_b = (47, 52, 61)  # slightly closer to coat_mid

    frames: list[Image.Image] = []
    for t in range(10):
        im = Image.new("RGBA", stage_size, (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        # Actor translates rigidly +1 px/frame in X (testing translation compensation)
        ox = t
        fill_torso = jitter_a if t % 2 == 0 else jitter_b
        d.rectangle((6 + ox, 6, 15 + ox, 21), fill=(*fill_torso, 255))
        d.rectangle((9 + ox, 2, 12 + ox, 5), fill=(*skin, 255))
        # Fast moving red glove sweeps vertically across the torso interior every frame!
        gy = 7 + (t * 2) % 10
        d.rectangle((10 + ox, gy, 12 + ox, gy + 2), fill=(*glove, 255))
        frames.append(im)

    out_frames, stats = deflicker_actor_sequence(frames, a0, delta_motion=0.045, delta_hyst=0.022, tau_max=0.12)

    assert len(out_frames) == len(frames)
    assert stats["total_estimated_shift_xy"] == [9, 0]
    assert stats["static_flicker_rate_before"] > 0.2
    assert stats["static_flicker_rate_after"] < stats["static_flicker_rate_before"] * 0.25
    assert stats["gate_rule_violation_px"] == 0
    assert stats["gate_rule_violation_rate"] == 0.0
    assert "silhouette_motion_denom_px" in stats
    assert stats["hysteresis_holds_px"] > 0
    # Every delivered frame must strictly stay inside a0's palette
    a0_pal = extract_palette(a0)
    for out_im in out_frames:
        assert extract_palette(out_im) <= a0_pal


def test_module_c_tau_max_ceiling_prevents_holding_out_of_gamut_color():
    stage_size = (16, 16)
    c_a = (30, 30, 30)
    c_b = (38, 38, 38)
    a0 = Image.new("RGBA", stage_size, (0, 0, 0, 0))
    ImageDraw.Draw(a0).rectangle((2, 2, 7, 13), fill=(*c_a, 255))
    ImageDraw.Draw(a0).rectangle((8, 2, 13, 13), fill=(*c_b, 255))

    # Build 2 static frames whose interior pixel is bright neon green (far from both c_a and c_b: d2 >> 0.12)
    # Frame 0 slightly closer to c_a, Frame 1 slightly closer to c_b, with tiny frame diff (< delta_motion)
    f0 = _rect_rgba(stage_size, (2, 2, 13, 13), (20, 230, 20, 255))
    f1 = _rect_rgba(stage_size, (2, 2, 13, 13), (25, 232, 25, 255))
    # Force frame 0 to pick c_a by starting on c_a, wait: both neon greens have d2 > 0.50 >> tau_max=0.12.
    # Use a low tau_max=0.05 with moderately distant color to verify hysteresis_holds_px == 0!
    f0_mid = _rect_rgba(stage_size, (2, 2, 13, 13), (33, 33, 33, 255))
    f1_far = _rect_rgba(stage_size, (2, 2, 13, 13), (120, 120, 120, 255))
    # Also test exact tiny diff around (95, 180, 95) where d2 >> tau_max=0.12
    f_hi_0 = _rect_rgba(stage_size, (2, 2, 13, 13), (32, 180, 32, 255))
    f_hi_1 = _rect_rgba(stage_size, (2, 2, 13, 13), (36, 180, 36, 255))

    _, stats = deflicker_actor_sequence([f_hi_0, f_hi_1], a0, delta_motion=0.045, delta_hyst=0.022, tau_max=0.12)
    assert stats["hysteresis_holds_px"] == 0
    assert stats["gate_rule_violation_px"] == 0

    # Verify with f0_mid -> f1_far that large motion diff also produces 0 holds
    _, stats2 = deflicker_actor_sequence([f0_mid, f1_far], a0, delta_motion=0.045, delta_hyst=0.022, tau_max=0.12)
    assert stats2["hysteresis_holds_px"] == 0


# ---------------------------------------------------------------------------
# End-to-End Orchestrator Test: run_kinematic_recovery
# ---------------------------------------------------------------------------

def test_run_kinematic_recovery_full_pipeline_and_five_audit_metrics():
    stage_size = (48, 32)
    scale = 4
    hd_size = (stage_size[0] * scale, stage_size[1] * scale)
    bg = (255, 0, 255)
    actor_dark = (40, 44, 52)
    actor_mid = (52, 57, 67)
    crate_wood = (175, 115, 45)
    crate_trim = (110, 68, 25)

    # Reference sprites on registered stage
    a0 = Image.new("RGBA", stage_size, (0, 0, 0, 0))
    da = ImageDraw.Draw(a0)
    da.rectangle((6, 8, 15, 24), fill=(*actor_dark, 255))
    da.rectangle((8, 10, 13, 14), fill=(*actor_mid, 255))

    # Crate with a genuine 2x2 enclosed hole in the middle so Module A punches it out of SAM prop!
    p0 = Image.new("RGBA", stage_size, (0, 0, 0, 0))
    dp = ImageDraw.Draw(p0)
    dp.rectangle((16, 12, 27, 24), fill=(*crate_wood, 255), outline=(*crate_trim, 255))
    dp.rectangle((21, 17, 22, 18), fill=(0, 0, 0, 0))  # enclosed window hole
    parts = split_prop(p0)
    p1 = translate(parts, (10, 0)).render()

    l1_shift = (1, 0)  # HD content is shifted by (-1, 0) in stage coords; L1 shift (+1, 0) registers it!
    dxs = [0, 2, 4, 6, 8, 10]
    hd_frames: list[Image.Image] = []
    sam_actors: list[Image.Image] = []
    sam_props: list[Image.Image] = []
    registered: list[Observation] = []

    jitter_a = (45, 49, 58)
    jitter_b = (47, 52, 61)

    for i, dx in enumerate(dxs):
        # Build stage-space unshifted frame (shifted by -l1_shift before upscaling to HD)
        sx_off = -l1_shift[0]
        prop_gt = translate(parts, (dx, 0)).render()
        actor_st = Image.new("RGBA", stage_size, (0, 0, 0, 0))
        d_act = ImageDraw.Draw(actor_st)
        torso_col = jitter_a if i % 2 == 0 else jitter_b
        d_act.rectangle((6 + dx + sx_off, 8, 15 + dx + sx_off, 24), fill=(*torso_col, 255))
        # On frames 2..4, actor hand overlaps crate left face -> occlusion hole in SAM prop!
        if 2 <= i <= 4:
            d_act.rectangle((16 + dx + sx_off, 14, 18 + dx + sx_off, 20), fill=(*actor_dark, 255))
        # Inject 2 prop-colored pixels into actor on frame 1 to prove pre-quantization cross_entity catches them!
        if i == 1:
            d_act.rectangle((9 + dx + sx_off, 12, 10 + dx + sx_off, 12), fill=(*crate_wood, 255))

        prop_st = Image.new("RGBA", stage_size, (0, 0, 0, 0))
        prop_st.paste(prop_gt, (sx_off, 0))

        comp_st = Image.new("RGBA", stage_size, (*bg, 255))
        comp_st.paste(prop_st, (0, 0), prop_st)
        comp_st.paste(actor_st, (0, 0), actor_st)

        hd = comp_st.resize(hd_size, Image.Resampling.NEAREST)
        hd_frames.append(hd)

        a_mask_st = visible_mask(actor_st)
        # SAM prop mask covers visible crate bbox INCLUDING its enclosed magenta hole!
        p_vis_st = Image.fromarray(
            ((np.array(prop_st)[:, :, 3] > 0) & (~(np.array(actor_st)[:, :, 3] > 0))).astype(np.uint8) * 255,
            mode="L",
        )
        p_sam_st = p_vis_st.copy()
        ImageDraw.Draw(p_sam_st).rectangle(
            (21 + dx + sx_off, 17, 22 + dx + sx_off, 18), fill=255
        )
        sam_a_hd = a_mask_st.resize(hd_size, Image.Resampling.NEAREST)
        sam_p_hd = p_sam_st.resize(hd_size, Image.Resampling.NEAREST)
        sam_actors.append(sam_a_hd)
        sam_props.append(sam_p_hd)

        # Build baseline Post_L1 registered observation (read-only input!)
        witness_hd = ImageChops.lighter(sam_a_hd, sam_p_hd)
        obs_stage = project_visible(measure_visible(hd, sam_a_hd, sam_p_hd, witness_hd), stage_size)
        registered.append(translate_observation(obs_stage, l1_shift))

    # Snapshot Post_L1 bytes to prove registered is strictly read-only
    reg_snapshot = [(o.foreground.tobytes(), o.measured.actor.tobytes(), o.measured.prop.tobytes()) for o in registered]

    result = run_kinematic_recovery(
        hd_frames,
        sam_actors,
        sam_props,
        registered,
        l1_shift,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=None,
        kinematics={"motion": "translate", "amount": 10, "amount_y": 0},
        base_background=bg,
        base_tolerance=40,
    )

    # 1. Core contract & read-only guard
    assert result["applied_to_measured_tracks"] is False
    assert len(result["layers"]) == len(dxs)
    assert all(isinstance(layer, VisibleLayers) for layer in result["layers"])
    for snap, obs in zip(reg_snapshot, registered):
        assert (obs.foreground.tobytes(), obs.measured.actor.tobytes(), obs.measured.prop.tobytes()) == snap

    # 2. All 5 anti-cheating audit metrics + signal_purification + actor_deflicker present & JSON-serializable
    audit_keys = (
        "applied_to_measured_tracks",
        "visible_region_fidelity",
        "occlusion_coverage",
        "recomposited_coupling_delta",
        "actor_cross_entity_pre_quant",
        "fallback_audit",
        "signal_purification",
        "actor_deflicker",
    )
    for k in audit_keys:
        assert k in result
    serialized = json.dumps({k: result[k] for k in audit_keys}, allow_nan=False)
    assert '"applied_to_measured_tracks": false' in serialized

    # 3. Verify real gains on every module
    assert result["signal_purification"]["l1_shift_xy_px"] == [1, 0]
    assert result["signal_purification"]["holes_punched_hd_total"] > 0
    assert result["signal_purification"]["sam_prop_holes_punched_hd_total"] > 0

    assert result["fallback_audit"]["mode"] == "parametric"
    assert result["fallback_audit"]["fallback_reason"] is None
    assert result["visible_region_fidelity"]["mean_vt_iou"] >= 0.99
    assert result["occlusion_coverage"]["added_occluded_coverage_px_total"] > 0
    assert result["occlusion_coverage"]["recovery_accuracy"] == "unknown"
    assert result["recomposited_coupling_delta"]["delta_detach_gt2"] == 0
    assert result["recomposited_coupling_delta"]["delta_pen_gt2"] == 0

    # Pre-quantization audit MUST catch the 2 crate-colored pixels injected into actor on frame 1!
    assert result["actor_cross_entity_pre_quant"]["measured_before_quantization"] is True
    assert result["actor_cross_entity_pre_quant"]["total_cross_entity"] == 2

    # Module C de-flicker stats
    assert result["actor_deflicker"]["gate_rule_violation_px"] == 0
    assert result["actor_deflicker"]["static_flicker_rate_after"] < result["actor_deflicker"]["static_flicker_rate_before"]


def test_module_b_translate_vertical_amount_y_with_stationary_base():
    stage_size = (32, 32)
    actor_col = (40, 90, 200, 255)
    base_col = (75, 75, 82, 255)
    plate_col = (145, 145, 155, 255)

    base = _rect_rgba(stage_size, (6, 22, 26, 26), base_col)
    p0 = base.copy()
    ImageDraw.Draw(p0).rectangle((8, 18, 24, 21), fill=plate_col)
    parts = split_prop(p0, base=visible_mask(base))
    p1 = translate(parts, (0, 3)).render()
    a0 = _rect_rgba(stage_size, (13, 6, 19, 17), actor_col)

    dys = [0, 1, 2, 3, 3]
    registered = []
    for i, dy in enumerate(dys):
        prop_gt = translate(parts, (0, dy)).render()
        actor_im = _rect_rgba(stage_size, (13, 6 + dy, 19, 17 + dy), actor_col)
        if i in (1, 2):
            # Actor boot overlaps top row of plate
            ImageDraw.Draw(actor_im).rectangle((14, 18 + dy, 18, 19 + dy), fill=actor_col)
        registered.append(_make_obs(actor_im, prop_gt))

    res = reconstruct_kinematic_prop(
        registered,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=base,
        motion="translate",
        pivot=None,
        amount=0,
        amount_y=3,
    )
    assert res.mode == "parametric"
    assert res.fallback_reason is None
    assert res.theta_path == tuple((0, dy) for dy in dys)
    assert res.added_occluded_coverage_px_total > 0
    assert res.recovery_accuracy == "unknown"


def test_module_b_hinge_swing_horizontal_axis():
    stage_size = (32, 32)
    actor_col = (40, 90, 200, 255)
    base_col = (75, 55, 40, 255)
    lid_col = (170, 120, 60, 255)
    rim_col = (95, 65, 30, 255)

    base = _rect_rgba(stage_size, (10, 18, 22, 25), base_col)
    p0 = base.copy()
    ImageDraw.Draw(p0).rectangle((10, 15, 22, 17), fill=lid_col, outline=rim_col)
    p1 = base.copy()
    ImageDraw.Draw(p1).rectangle((10, 9, 22, 17), fill=lid_col, outline=rim_col)
    parts1 = split_prop(p1, base=visible_mask(base))
    a0 = _rect_rgba(stage_size, (2, 10, 7, 25), actor_col)

    extents = [-2, -4, -6, -8, -8]
    registered = []
    for i, ext in enumerate(extents):
        if i == 0:
            prop_gt = p0.copy()
        elif ext == -8:
            prop_gt = p1.copy()
        else:
            prop_gt = hinge_swing(parts1, pivot=17, extent=ext, axis="horizontal").render()
        registered.append(_make_obs(a0, prop_gt))

    res = reconstruct_kinematic_prop(
        registered,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=base,
        motion="hinge_swing",
        pivot=(10, 17),
        amount=-8,
        axis="horizontal",
    )
    assert res.mode == "parametric"
    assert res.fallback_reason is None
    assert res.mean_vt_iou >= 0.95


# ---------------------------------------------------------------------------
# Integration Tests: event_delivery.split_video & publish with COIP v2
# ---------------------------------------------------------------------------

def _build_delivery_fixture(tmp_path):
    """Create a minimal frozen event root with 8 HD frames (magenta hole + mid-frame occlusion)."""
    from sprite_pipeline.jsonio import atomic_write_json, sha256_file

    root = tmp_path / "event"
    root.mkdir(parents=True)
    token = "tok123"
    stage_size = (48, 32)
    scale = 4
    hd_size = (stage_size[0] * scale, stage_size[1] * scale)
    bg = (255, 0, 255)
    actor_dark = (40, 44, 52)
    actor_mid = (52, 57, 67)
    crate_wood = (175, 115, 45)
    crate_trim = (110, 68, 25)

    a0 = Image.new("RGBA", stage_size, (0, 0, 0, 0))
    da = ImageDraw.Draw(a0)
    da.rectangle((6, 8, 15, 24), fill=(*actor_dark, 255))
    da.rectangle((8, 10, 13, 14), fill=(*actor_mid, 255))

    a1 = Image.new("RGBA", stage_size, (0, 0, 0, 0))
    a1.paste(a0, (8, 0))

    p0 = Image.new("RGBA", stage_size, (0, 0, 0, 0))
    dp = ImageDraw.Draw(p0)
    dp.rectangle((16, 12, 27, 24), fill=(*crate_wood, 255), outline=(*crate_trim, 255))
    dp.rectangle((21, 17, 22, 18), fill=(0, 0, 0, 0))
    parts = split_prop(p0)
    p1 = translate(parts, (8, 0)).render()

    m0 = Image.alpha_composite(p0, a0)
    m1 = Image.alpha_composite(p1, a1)
    stationary = Image.new("RGBA", stage_size, (0, 0, 0, 0))

    anchors_img = {
        "actor-start": a0,
        "actor-end": a1,
        "prop-start": p0,
        "prop-end": p1,
        "merged-start": m0,
        "merged-end": m1,
        "stationary": stationary,
    }
    anchors_sha = {}
    for name, im in anchors_img.items():
        path = root / f"{name}.png"
        im.save(path, format="PNG")
        anchors_sha[name] = sha256_file(path)

    (root / "coip-vidu" / token).mkdir(parents=True)
    atomic_write_json(
        root / "coip-vidu" / token / "upload.json",
        {"background": list(bg), "tolerance": 40},
    )

    frame_dir = root / "coip-video" / token
    frame_dir.mkdir(parents=True)
    dxs = [0, 1, 2, 4, 5, 6, 7, 8]
    frame_refs = []
    pts = []
    sam_actor_hd_list = []
    sam_prop_hd_list = []

    for i, dx in enumerate(dxs):
        prop_gt = translate(parts, (dx, 0)).render()
        actor_st = Image.new("RGBA", stage_size, (0, 0, 0, 0))
        actor_st.paste(a0, (dx, 0))
        if 2 <= i <= 5:
            # Hand overlaps crate left face on middle frames -> occlusion hole in raw SAM prop
            ImageDraw.Draw(actor_st).rectangle((16 + dx, 14, 18 + dx, 20), fill=(*actor_dark, 255))

        comp = Image.new("RGBA", stage_size, (*bg, 255))
        comp.paste(prop_gt, (0, 0), prop_gt)
        comp.paste(actor_st, (0, 0), actor_st)
        hd = comp.resize(hd_size, Image.Resampling.NEAREST)
        rel = f"coip-video/{token}/frame-{i:04d}.png"
        fpath = root / rel
        hd.save(fpath, format="PNG")
        frame_refs.append({"path": rel, "sha256": sha256_file(fpath)})
        pts.append(round(i / 8.0, 6))

        a_m = visible_mask(actor_st)
        p_vis = Image.fromarray(
            ((np.array(prop_gt)[:, :, 3] > 0) & (~(np.array(actor_st)[:, :, 3] > 0))).astype(np.uint8) * 255,
            mode="L",
        )
        # SAM prop mask covers the enclosed magenta window hole too
        ImageDraw.Draw(p_vis).rectangle((21 + dx, 17, 22 + dx, 18), fill=255)
        sam_actor_hd_list.append(a_m.resize(hd_size, Image.Resampling.NEAREST))
        sam_prop_hd_list.append(p_vis.resize(hd_size, Image.Resampling.NEAREST))

    atomic_write_json(
        root / "coip-video" / f"{token}.json",
        {
            "width": hd_size[0],
            "height": hd_size[1],
            "fps": 8.0,
            "pts_seconds": pts,
            "frames": frame_refs,
        },
    )

    record = {
        "id": "a" * 32,
        "anchors": anchors_sha,
        "spec": {
            "size": list(stage_size),
            "actor_dx": 8,
            "actor_dy": 0,
            "motion": "translate",
            "amount": 8,
        },
        "preview": {
            "ground": 25,
            "pivot": [16, 24],
            "kinematics": {
                "motion": "translate",
                "pivot": [16, 24],
                "amount": 8,
                "amount_y": 0,
                "axis": "vertical",
                "tip_inset": 0,
                "base_on_top": True,
                "attachments": [],
            },
        },
        "request": {"approval_token": token, "legacy_scalar_upload_sha256": sha256_file(root / "coip-vidu" / token / "upload.json")},
    }
    return root, record, sam_actor_hd_list, sam_prop_hd_list


def test_event_delivery_publish_integrates_kinematic_recovery_with_mocked_sam(tmp_path, monkeypatch):
    from sprite_pipeline.coip import event_delivery
    from sprite_pipeline.jsonio import read_json

    root, record, sam_a, sam_p = _build_delivery_fixture(tmp_path)
    dummy_weights = root / "sam.pt"
    dummy_python = root / "python"
    dummy_weights.write_bytes(b"weights")
    dummy_python.write_bytes(b"python")

    class FakeBridge:
        def __init__(self, _root):
            self.weights = dummy_weights
            self.python = dummy_python

    class FakeGrid:
        def native_mask(self, mask):
            return mask

    class FakeTracking:
        def __init__(self):
            self.grid = FakeGrid()

        def owner_masks(self, _root, *, frame_index):
            return {"actor": sam_a[frame_index], "prop": sam_p[frame_index]}

    monkeypatch.setattr(event_delivery, "SamBridge", FakeBridge)
    monkeypatch.setattr(event_delivery.dual, "track_owners", lambda *args, **kwargs: FakeTracking())

    published = event_delivery.publish(root, record)
    assert published["verdict"] == event_delivery.PASS
    assert published["applied_to_measured_tracks"] is False
    assert published["source"] == "sam-auto-subparts"
    assert published["accounts"] == list(event_delivery.ACCOUNTS)

    measurements = read_json(root / "measurements.json")
    assert set(measurements["accounts"]) == set(event_delivery.ACCOUNTS)
    assert measurements["applied_to_measured_tracks"] is False

    kr = measurements["kinematic_reconstruction"]
    assert kr["applied_to_measured_tracks"] is False
    assert kr["delivered_source"] == "kinematic_recovery"
    assert kr["fallback_audit"]["mode"] == "parametric"
    assert kr["fallback_audit"]["fallback_reason"] is None
    assert kr["visible_region_fidelity"]["mean_vt_iou"] >= 0.99
    assert kr["occlusion_coverage"]["added_occluded_coverage_px_total"] > 0
    assert kr["occlusion_coverage"]["recovery_accuracy"] == "unknown"
    assert kr["signal_purification"]["holes_punched_hd_total"] > 0
    assert kr["actor_cross_entity_pre_quant"]["measured_before_quantization"] is True
    assert kr["actor_deflicker"]["gate_rule_violation_px"] == 0
    # Post_L1 raw measurement remained strictly untouched (occluded frame 3 still shows fewer prop pixels than delivered)
    assert measurements["accounts"]["Post_L1"][3]["prop_pixels"] < kr["delivery_metrics"][3]["prop_pixels"]

    contract, gif, media = event_delivery.inspect_delivery(root / "delivery.zip", playback=True)
    assert contract["verdict"] == event_delivery.PASS
    assert contract["applied_to_measured_tracks"] is False
    assert len(gif) > 0
    assert len(media["tracks"]["actor"]) == 8
    assert len(media["tracks"]["prop"]) == 8
    assert len(media["tracks"]["merged"]) == 8


def test_event_delivery_publish_without_sam_emits_honest_fallback_stub(tmp_path, monkeypatch):
    from sprite_pipeline.coip import event_delivery
    from sprite_pipeline.jsonio import read_json

    root, record, _, _ = _build_delivery_fixture(tmp_path)

    class MissingBridge:
        def __init__(self, r):
            self.weights = r / "missing.pt"
            self.python = r / "missing-python"

    monkeypatch.setattr(event_delivery, "SamBridge", MissingBridge)

    published = event_delivery.publish(root, record)
    assert published["verdict"] == event_delivery.FALLBACK
    assert published["applied_to_measured_tracks"] is False
    assert published["source"] == "merged-only"

    measurements = read_json(root / "measurements.json")
    assert set(measurements["accounts"]) == set(event_delivery.ACCOUNTS)
    kr = measurements["kinematic_reconstruction"]
    assert kr["applied_to_measured_tracks"] is False
    assert kr["delivered_source"] == "merged-only"
    assert kr["visible_region_fidelity"]["mean_vt_iou"] is None
    assert kr["delivered_prop_mode"] == "merged_only"
    assert kr["delivery_metrics"] is kr["candidate_metrics"] is None
    assert kr["fallback_audit"]["mode"] == "sam_fallback"
    assert kr["fallback_audit"]["fallback_reason"] == "missing_sam_runtime"


def test_module_a_drifted_low_separation_frame_falls_back_to_sam_union_without_unresolved_flood():
    stage_size = (32, 32)
    scale = 4
    hd_size = (stage_size[0] * scale, stage_size[1] * scale)
    base_bg = (255, 0, 255)
    drifted_bg = (168, 85, 127)
    fg_close = (155, 80, 115)  # Close to drifted_bg -> triggers low_separation!
    prop_col = (180, 120, 60)

    hd = Image.new("RGBA", hd_size, (*drifted_bg, 255))
    d = ImageDraw.Draw(hd)
    d.rectangle((20, 20, 55, 95), fill=(*fg_close, 255))
    d.rectangle((64, 24, 100, 95), fill=(*prop_col, 255))

    a_sam = Image.new("L", hd_size, 0)
    ImageDraw.Draw(a_sam).rectangle((20, 20, 55, 95), fill=255)
    p_sam = Image.new("L", hd_size, 0)
    ImageDraw.Draw(p_sam).rectangle((64, 24, 100, 95), fill=255)

    obs, stats = purify_and_project_hd_frame(
        hd,
        a_sam,
        p_sam,
        base_background=base_bg,
        base_tolerance=40,
        c_guard={fg_close, prop_col},
        stage_size=stage_size,
    )
    unres_px = int(np.sum(np.array(obs.measured.unresolved) > 127))
    assert stats["adaptive_status"] != "separated"
    assert stats["witness_fallback_sam_union"] is True
    assert unres_px < 50


def test_module_b_hinge_swing_two_pixel_jamb_accepts_closed_side_pivot():
    stage_size = (64, 40)
    actor_col = (45, 95, 195, 255)
    jamb_col = (70, 50, 35, 255)
    door_col = (165, 115, 60, 255)
    border_col = (95, 65, 30, 255)

    # 2-px wide stationary jamb at x=30..31; closed door at x=24..29, open door at x=32..46
    jamb = _rect_rgba(stage_size, (30, 8, 31, 31), jamb_col)
    p0 = jamb.copy()
    ImageDraw.Draw(p0).rectangle((24, 10, 29, 29), fill=door_col, outline=border_col)
    p1 = jamb.copy()
    ImageDraw.Draw(p1).rectangle((32, 10, 46, 29), fill=door_col, outline=border_col)
    parts1 = split_prop(p1, base=visible_mask(jamb))
    a0 = _rect_rgba(stage_size, (4, 12, 12, 31), actor_col)

    extents = [-6, -6, 4, 8, 12, 15, 15]
    registered = []
    for i, ext in enumerate(extents):
        if ext < 0:
            prop_gt = p0.copy()
        elif ext == 15:
            prop_gt = p1.copy()
        else:
            prop_gt = hinge_swing(parts1, pivot=31, extent=ext).render()
        registered.append(_make_obs(a0, prop_gt))

    # Pass closed-side jamb coordinate pivot=(30, 29) -> must still find p1 adjoining x=31!
    res = reconstruct_kinematic_prop(
        registered,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=jamb,
        motion="hinge_swing",
        pivot=(30, 29),
        amount=16,
    )
    assert res.mode == "parametric"
    assert res.fallback_reason is None
    assert len(set(res.theta_path)) >= 4
    assert res.mean_vt_iou >= 0.95


def test_event_delivery_drifted_background_forced_fallback_both_sam_and_no_sam(tmp_path, monkeypatch):
    """Drifted background + forced FALLBACK_MERGED must yield 0 full-frame opaque slots and transparent GIF
    both when SAM fails gate AND when SAM is absent, while retaining raw_observed_comparator separately."""
    import base64
    import io
    from sprite_pipeline.coip import event_delivery
    from sprite_pipeline.jsonio import atomic_write_json, sha256_file

    def make_drifted_root(sub: str):
        root, record, sam_a, sam_p = _build_delivery_fixture(tmp_path / sub)
        token = record["request"]["approval_token"]
        drifted_bg = (135, 5, 223)
        frame_dir = root / "coip-video" / token
        native_path = root / "coip-video" / f"{token}.json"
        import json
        native = json.loads(native_path.read_text(encoding="utf-8"))
        # Rewrite HD frames with drifted background (135,5,223) far from upload (255,0,255) tolerance 40!
        for item in native["frames"]:
            fpath = root / item["path"]
            im = Image.open(fpath).convert("RGBA")
            arr = np.array(im, dtype=np.uint8)
            is_bg = (arr[:, :, 0] == 255) & (arr[:, :, 1] == 0) & (arr[:, :, 2] == 255)
            arr[is_bg, :3] = drifted_bg
            Image.fromarray(arr, mode="RGBA").save(fpath, format="PNG")
            item["sha256"] = sha256_file(fpath)
        atomic_write_json(native_path, native)
        return root, record, sam_a, sam_p

    # Case A: SAM present but deliberately failing endpoint gate -> forced FALLBACK_MERGED
    root_a, record_a, sam_a, sam_p = make_drifted_root("sam_fallback_drifted")
    dummy_weights = root_a / "sam.pt"
    dummy_python = root_a / "python"
    dummy_weights.write_bytes(b"weights")
    dummy_python.write_bytes(b"python")

    class FakeBridge:
        def __init__(self, _root):
            self.weights = dummy_weights
            self.python = dummy_python

    class FakeGrid:
        def native_mask(self, mask):
            return mask

    class FailingSamTracking:
        def __init__(self):
            self.grid = FakeGrid()

        def owner_masks(self, _root, *, frame_index):
            if frame_index == len(sam_a) - 1:
                # Corrupt terminal SAM mask so endpoint IoU < 0.88 -> forces FALLBACK_MERGED
                return {"actor": Image.new("L", sam_a[0].size, 0), "prop": sam_p[frame_index]}
            return {"actor": sam_a[frame_index], "prop": sam_p[frame_index]}

    monkeypatch.setattr(event_delivery, "SamBridge", FakeBridge)
    monkeypatch.setattr(event_delivery.dual, "track_owners", lambda *args, **kwargs: FailingSamTracking())

    pub_a = event_delivery.publish(root_a, record_a)
    assert pub_a["verdict"] == event_delivery.FALLBACK
    contract_a, gif_a, media_a = event_delivery.inspect_delivery(root_a / "delivery.zip", playback=True)
    assert contract_a["verdict"] == event_delivery.FALLBACK
    assert media_a["merged_source"] == "purified_merged_fallback"
    assert "raw_observed" in media_a["comparators"]
    for b64_png in media_a["tracks"]["merged"]:
        im = Image.open(io.BytesIO(base64.b64decode(b64_png))).convert("RGBA")
        opaque_ratio = float(np.mean(np.array(im)[:, :, 3] > 0))
        assert opaque_ratio < 0.90  # No full-frame opaque slab!
    # Raw observed comparator faithfully preserves the unpurified drifted full-frame observation
    raw_im0 = Image.open(io.BytesIO(base64.b64decode(media_a["comparators"]["raw_observed"][0]))).convert("RGBA")
    assert float(np.mean(np.array(raw_im0)[:, :, 3] > 0)) > 0.95
    with Image.open(io.BytesIO(gif_a)) as gif_im:
        assert gif_im.info.get("transparency") == 255
        assert gif_im.convert("RGBA").getpixel((0, 0))[3] == 0

    # Case B: SAM absent -> FALLBACK_MERGED on drifted background must still be transparent!
    root_b, record_b, _, _ = make_drifted_root("no_sam_drifted")

    class MissingBridge:
        def __init__(self, r):
            self.weights = r / "missing.pt"
            self.python = r / "missing-python"

    monkeypatch.setattr(event_delivery, "SamBridge", MissingBridge)
    pub_b = event_delivery.publish(root_b, record_b)
    assert pub_b["verdict"] == event_delivery.FALLBACK
    contract_b, gif_b, media_b = event_delivery.inspect_delivery(root_b / "delivery.zip", playback=True)
    assert contract_b["verdict"] == event_delivery.FALLBACK
    assert media_b["merged_source"] == "purified_merged_fallback"
    for b64_png in media_b["tracks"]["merged"]:
        im = Image.open(io.BytesIO(base64.b64decode(b64_png))).convert("RGBA")
        assert float(np.mean(np.array(im)[:, :, 3] > 0)) < 0.90
    with Image.open(io.BytesIO(gif_b)) as gif_im:
        assert gif_im.info.get("transparency") == 255
        assert gif_im.convert("RGBA").getpixel((0, 0))[3] == 0


def test_heldout_occlusion_oracle_and_three_adversarial_controls():
    from sprite_pipeline.coip.kinematic_recovery import evaluate_heldout_occlusion_recovery

    stage_size = (48, 32)
    actor_col = (40, 90, 200, 255)
    crate_col = (165, 110, 50, 255)
    handle_col = (240, 205, 40, 255)

    p0 = _rect_rgba(stage_size, (16, 12, 27, 24), crate_col)
    ImageDraw.Draw(p0).rectangle((16, 16, 17, 18), fill=handle_col)
    parts = split_prop(p0)
    a0 = _rect_rgba(stage_size, (4, 8, 15, 24), actor_col)
    dxs = [0, 2, 4, 6, 8, 10]
    p1 = translate(parts, (10, 0)).render()

    gt_props = []
    actor_masks = []
    registered = []
    for i, dx in enumerate(dxs):
        prop_gt = translate(parts, (dx, 0)).render()
        actor_im = _rect_rgba(stage_size, (4 + dx, 8, 15 + dx, 24), actor_col)
        if 1 <= i <= 4:
            # Actor hand covers the 2-px gold handle AND spans top & bottom edges of the crate (penetration <= 2 px)
            ImageDraw.Draw(actor_im).rectangle((16 + dx, 10, 17 + dx, 26), fill=actor_col)
        gt_props.append(prop_gt)
        actor_masks.append(visible_mask(actor_im))
        registered.append(_make_obs(actor_im, prop_gt))

    res = reconstruct_kinematic_prop(
        registered, a0=a0, p0=p0, p1=p1, stationary=None, motion="translate", pivot=None, amount=10
    )
    assert res.mode == "parametric"

    # Exact oracle pass
    exact = evaluate_heldout_occlusion_recovery(
        res.props, gt_props, actor_masks, handle_colors={handle_col[:3]}
    )
    assert exact["occluded_gt_px"] > 0
    assert exact["occluded_missed_px"] == 0
    assert exact["occluded_false_fill_px"] == 0
    assert exact["occluded_texture_mae"] == 0.0
    assert exact["unoccluded_tamper_px"] == 0
    assert exact["missing_handle_frames"] == 0
    assert exact["mean_handle_centroid_error_px"] == 0.0

    # Adversarial control 1: shift predicted prop by (0, +2) px -> misses top & false-fills bottom under occlusion!
    shifted = []
    for im in res.props:
        c = Image.new("RGBA", stage_size, (0, 0, 0, 0))
        c.paste(im, (0, 2))
        shifted.append(c)
    adv_shift = evaluate_heldout_occlusion_recovery(
        shifted, gt_props, actor_masks, handle_colors={handle_col[:3]}
    )
    assert adv_shift["occluded_missed_px"] > 0
    assert adv_shift["occluded_false_fill_px"] > 0
    assert adv_shift["mean_handle_centroid_error_px"] >= 1.5

    # Adversarial control 2: delete handle pixels -> caught!
    no_handle = []
    for im in res.props:
        arr = np.array(im, dtype=np.uint8)
        hm = np.all(arr[:, :, :3] == handle_col[:3], axis=2) & (arr[:, :, 3] > 0)
        arr[hm, :3] = crate_col[:3]
        no_handle.append(Image.fromarray(arr, mode="RGBA"))
    adv_del = evaluate_heldout_occlusion_recovery(
        no_handle, gt_props, actor_masks, handle_colors={handle_col[:3]}
    )
    assert adv_del["missing_handle_frames"] == len(dxs)

    # Adversarial control 3: wrong color fill under occlusion -> caught by texture MAE!
    wrong_col = []
    for im, am in zip(res.props, actor_masks):
        arr = np.array(im, dtype=np.uint8)
        occ = (np.array(am) > 127) & (arr[:, :, 3] > 0)
        arr[occ, :3] = (20, 220, 40)
        wrong_col.append(Image.fromarray(arr, mode="RGBA"))
    adv_col = evaluate_heldout_occlusion_recovery(
        wrong_col, gt_props, actor_masks, handle_colors={handle_col[:3]}
    )
    assert adv_col["occluded_texture_mae"] > 30.0


def test_module_b_hinge_swing_midframe_attachments_and_surface_reference():
    stage_size = (64, 40)
    actor_col = (45, 95, 195, 255)
    jamb_col = (70, 50, 35, 255)
    door_col = (165, 115, 60, 255)
    under_col = (130, 88, 42, 255)
    border_col = (95, 65, 30, 255)
    handle_col = (240, 200, 30, 255)

    jamb = _rect_rgba(stage_size, (28, 8, 30, 31), jamb_col)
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
    a0 = _rect_rgba(stage_size, (6, 12, 18, 31), actor_col)

    extents = [16, 14, 12, 10, 8, 6]
    registered = []
    for ext in extents:
        if ext == 16:
            gt = p0.copy()
        elif ext == 6:
            gt = p1.copy()
        else:
            gt = hinge_swing(parts0, pivot=30, extent=ext, surface_reference=bare, clip_attachments_to_base=True).render()
        registered.append(_make_obs(a0, gt))

    res = reconstruct_kinematic_prop(
        registered,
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
    assert res.mode == "parametric"
    assert res.attachments_applied_in_midframes == ("handle",)
    assert res.surface_reference_used_in_midframes is True
    # Verify handle survives intact on mid-frame 2!
    mid_arr = np.array(res.props[2], dtype=np.uint8)
    handle_px = int(np.sum(np.all(mid_arr[:, :, :3] == handle_col[:3], axis=2) & (mid_arr[:, :, 3] > 0)))
    assert handle_px == 4


def test_module_c_four_regime_known_trajectory_ghosting_benchmark_and_negative_control():
    from sprite_pipeline.coip.kinematic_recovery import (
        build_known_trajectory_ghosting_benchmark,
        compare_actor_flicker_end_to_end,
    )

    bench = build_known_trajectory_ghosting_benchmark()
    assert bench["low_contrast_pair_oklab"] < 0.045
    assert set(bench["regimes"]) == {
        "slow_creep",
        "fast_arm_swing",
        "disocclusion_reappear",
        "low_contrast_boundary",
    }
    for name in ("slow_creep", "fast_arm_swing", "disocclusion_reappear"):
        reg = bench["regimes"][name]["motion_gated"]
        assert reg["moving_denom_px"] > 0
        assert reg["stale_color_lag_px"] == 0
    # Static flicker drops in slow_creep without inducing stale color lag
    slow = bench["regimes"]["slow_creep"]
    assert slow["motion_gated"]["static_flicker_px"] < slow["instantaneous"]["static_flicker_px"]
    # Negative control: deliberate 1-frame stale hold MUST trigger stale_color_lag_px > 0!
    assert bench["stale_hold_negative_control"]["stale_color_lag_px"] > 0

    # Negative control 2: vacated transparent coordinate retaining stale opaque pixel!
    vac = bench["vacated_pixel_ghost_negative_control"]
    assert vac["moving_color_error_px"] == 0
    assert vac["stale_color_lag_px"] == 0
    assert vac["vacated_transparent_denom_px"] == 1
    assert vac["transparent_ghost_px"] == 1
    assert vac["stale_transparent_ghost_px"] == 1
    assert vac["transparent_ghost_rate"] == 1.0
    for name in bench["regimes"]:
        assert bench["regimes"][name]["motion_gated"]["transparent_ghost_px"] == 0

    # End-to-end actor flicker helper sanity check
    f0 = _rect_rgba((16, 16), (2, 2, 12, 12), (80, 90, 110, 255))
    f1_jit = _rect_rgba((16, 16), (2, 2, 12, 12), (82, 92, 112, 255))
    e2e = compare_actor_flicker_end_to_end([f0, f1_jit, f0], [f0, f0, f0])
    assert e2e["shared_static_denom_px"] > 0
    assert e2e["legacy_flips"] > 0
    assert e2e["delivered_flips"] == 0
    assert e2e["improved"] is True


@pytest.mark.parametrize(
    "gap,advance,release_at",
    [
        pytest.param(0, 1, 4, id="advancing-contact"),
        pytest.param(0, 0, 4, id="paused-contact"),
        pytest.param(2, 0, 4, id="within-contact-tolerance"),
        pytest.param(3, 0, 3, id="visible-separation"),
    ],
)
def test_hinge_release_requires_visible_separation(gap, advance, release_at):
    size = (64, 40)
    hand_color = (45, 95, 195, 255)
    idle = _rect_rgba(size, (4, 12, 14, 31), hand_color)
    jamb = _rect_rgba(size, (40, 8, 41, 31), (70, 50, 35, 255))

    def panel(x):
        image = _rect_rgba(size, (x, 10, x + 15, 29), (165, 115, 60, 255))
        ImageDraw.Draw(image).rectangle((x, 10, x + 15, 29), outline=(95, 65, 30, 255))
        return Image.alpha_composite(image, jamb)

    closed, crossing, opened = (panel(x) for x in (24, 39, 42))
    tip = 38 - gap
    frames = []
    for hand_x, prop in [(None, closed), (23, closed), (tip - advance, closed), (tip, crossing)]:
        actor = idle.copy()
        if hand_x is not None:
            ImageDraw.Draw(actor).rectangle((14, 17, hand_x, 21), fill=hand_color)
        frames.append(_make_obs(actor, prop))
    frames.extend([_make_obs(idle, opened)] * 21)

    result = reconstruct_kinematic_prop(
        frames, a0=idle, p0=closed, p1=opened, stationary=jamb,
        motion="hinge_swing", pivot=(40, 29), amount=17,
    )
    audit = result.recomposited_coupling_delta
    assert audit["release_frame"] == release_at
    if release_at == 4:
        assert 3 in audit["grasp_frames"]
        # A reconstructed panel must stay within tolerance of the observed gap.
        visible_panel = np.asarray(result.props[3])[18, :, 3] > 0
        moving = visible_panel & (np.asarray(jamb)[18, :, 3] == 0)
        pixels_after_tip = np.flatnonzero(moving[tip + 1:])
        assert pixels_after_tip.size and pixels_after_tip[0] <= gap + 2
    else:
        assert 3 not in audit["grasp_frames"]


def test_module_b_hinge_grasp_coupling_regression_and_post_release_preservation():
    stage_size = (64, 40)
    actor_col = (45, 95, 195, 255)
    jamb_col = (70, 50, 35, 255)
    door_col = (165, 115, 60, 255)
    border_col = (95, 65, 30, 255)

    # Jamb at x=40..41, closed door left of jamb x=24..39, open door right of jamb x=42..57
    jamb = _rect_rgba(stage_size, (40, 8, 41, 31), jamb_col)
    p0 = jamb.copy()
    ImageDraw.Draw(p0).rectangle((24, 10, 39, 29), fill=door_col, outline=border_col)
    p1 = jamb.copy()
    ImageDraw.Draw(p1).rectangle((42, 10, 57, 29), fill=door_col, outline=border_col)
    parts1 = split_prop(p1, base=visible_mask(jamb))
    a0 = _rect_rgba(stage_size, (4, 12, 14, 31), actor_col)

    # Case 1: Active advancing push where observed mid-swing door straddles x=32..53 (touching hand at x=31),
    # while 1D hinge candidate puts door strictly on x>=42 -> +10 px gap widening triggers grasp_coupling_regression!
    reg_detach = []
    for t in range(10):
        act = a0.copy()
        if t in (1, 2):
            ImageDraw.Draw(act).rectangle((14, 17, 24, 21), fill=actor_col)
            prop_obs = p0.copy()
        elif t == 3:
            ImageDraw.Draw(act).rectangle((14, 17, 31, 21), fill=actor_col)
            prop_obs = jamb.copy()
            ImageDraw.Draw(prop_obs).rectangle((32, 10, 53, 29), fill=door_col, outline=border_col)
        elif t == 4:
            ImageDraw.Draw(act).rectangle((14, 17, 32, 21), fill=actor_col)
            prop_obs = jamb.copy()
            ImageDraw.Draw(prop_obs).rectangle((34, 10, 53, 29), fill=door_col, outline=border_col)
        elif t >= 5:
            prop_obs = p1.copy()
        else:
            prop_obs = p0.copy()
        reg_detach.append(_make_obs(act, prop_obs))

    res_detach = reconstruct_kinematic_prop(
        reg_detach,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=jamb,
        motion="hinge_swing",
        pivot=(40, 29),
        amount=17,
        oom_iou_thresh=0.50,  # Isolate coupling regression check from OOM threshold
    )
    assert res_detach.mode == "sam_fallback"
    assert res_detach.fallback_reason == "grasp_coupling_regression"
    cd = res_detach.recomposited_coupling_delta
    assert cd["coupling_check_executed"] is True
    assert cd["handle_coupling_evaluated"] is False
    assert cd["handle_coupling_status"] == "unevaluated_unregistered_attachment"
    assert cd["coupling_regression"] is True
    assert 3 in cd["candidate_grasp_detach_regression_frames"]
    assert cd["release_frame"] == 5

    # Case 2: Hand grasps closed door on frames 1..3, releases/retracts at frame 4 while door swings open ->
    # post-release natural separation MUST NOT trigger fallback!
    reg_release = []
    for t in range(8):
        act = a0.copy()
        if t in (1, 2, 3):
            ImageDraw.Draw(act).rectangle((14, 17, 25, 21), fill=actor_col)
            prop_obs = p0.copy()
        elif t == 4:
            # Hand retracts leftward to x=18 while door swings open to x=42..52
            ImageDraw.Draw(act).rectangle((14, 17, 18, 21), fill=actor_col)
            prop_obs = hinge_swing(parts1, pivot=41, extent=11).render()
        elif t >= 5:
            prop_obs = p1.copy()
        else:
            prop_obs = p0.copy()
        reg_release.append(_make_obs(act, prop_obs))

    res_rel = reconstruct_kinematic_prop(
        reg_release,
        a0=a0,
        p0=p0,
        p1=p1,
        stationary=jamb,
        motion="hinge_swing",
        pivot=(40, 29),
        amount=17,
    )
    assert res_rel.mode == "parametric"
    assert res_rel.fallback_reason is None
    assert res_rel.recomposited_coupling_delta["coupling_check_executed"] is True
    assert res_rel.recomposited_coupling_delta["coupling_regression"] is False
    assert res_rel.recomposited_coupling_delta["release_frame"] == 4

    # Case 3: in_place and rotate_2d explicitly report coupling_check_executed=False & coupling_regression=None
    res_in_place = reconstruct_kinematic_prop(
        [_make_obs(a0, p0), _make_obs(a0, p0)],
        a0=a0,
        p0=p0,
        p1=p0,
        stationary=jamb,
        motion="in_place",
        pivot=None,
        amount=0,
    )
    assert res_in_place.recomposited_coupling_delta["coupling_check_executed"] is False
    assert res_in_place.recomposited_coupling_delta["coupling_regression"] is None


def test_event_delivery_three_branch_regression_dual_fallback_and_legacy_fallback(tmp_path, monkeypatch):
    """Cover all 3 split_video delivery paths:
    (a) PASS_DUAL_TRACK via kinematic_recovery,
    (b) FALLBACK_MERGED via purified_merged_fallback (ZIP readback matches purified merged, not candidate),
    (c) after_local_repair_fallback when v2 fails gate while legacy after_local_repair passes."""
    import io
    import zipfile
    from sprite_pipeline.coip import event_delivery
    from sprite_pipeline.jsonio import read_json

    def setup_mock(sub_name: str):
        root, record, sam_a, sam_p = _build_delivery_fixture(tmp_path / sub_name)
        dummy_weights = root / "sam.pt"
        dummy_python = root / "python"
        dummy_weights.write_bytes(b"weights")
        dummy_python.write_bytes(b"python")

        class FakeBridge:
            def __init__(self, _root):
                self.weights = dummy_weights
                self.python = dummy_python

        class FakeGrid:
            def native_mask(self, mask):
                return mask

        class FakeTracking:
            def __init__(self):
                self.grid = FakeGrid()

            def owner_masks(self, _root, *, frame_index):
                return {"actor": sam_a[frame_index], "prop": sam_p[frame_index]}

        return root, record, FakeBridge, FakeTracking, sam_a, sam_p

    # Path (a): Normal PASS_DUAL_TRACK via kinematic_recovery
    root_a, rec_a, BridgeA, TrackA, _, _ = setup_mock("path_dual")
    monkeypatch.setattr(event_delivery, "SamBridge", BridgeA)
    monkeypatch.setattr(event_delivery.dual, "track_owners", lambda *args, **kwargs: TrackA())
    pub_a = event_delivery.publish(root_a, rec_a)
    assert pub_a["verdict"] == event_delivery.PASS
    meas_a = read_json(root_a / "measurements.json")
    assert meas_a["kinematic_reconstruction"]["delivered_source"] == "kinematic_recovery"
    assert meas_a["kinematic_reconstruction"]["merged_source"] == "recomposited_dual_tracks"
    audit = meas_a["kinematic_reconstruction"]
    assert audit["candidate_metrics"] == audit["delivery_metrics"]
    coverage = audit["occlusion_coverage"]
    assert coverage["package_added_coverage_px"] == sum(
        coverage["added_occluded_coverage_per_frame"][i] for i in audit["package_source_indices"])

    # Path (b): FALLBACK_MERGED via purified_merged_fallback — verify ZIP 0007/0008 match purified merged, NOT dual candidate!
    root_b, rec_b, BridgeB, TrackB, sam_a_b, sam_p_b = setup_mock("path_fallback")

    class BrokenEndTracking(TrackB):
        def owner_masks(self, _root, *, frame_index):
            if frame_index == len(sam_a_b) - 1:
                return {"actor": Image.new("L", sam_a_b[0].size, 0), "prop": sam_p_b[frame_index]}
            return super().owner_masks(_root, frame_index=frame_index)

    monkeypatch.setattr(event_delivery, "SamBridge", BridgeB)
    monkeypatch.setattr(event_delivery.dual, "track_owners", lambda *args, **kwargs: BrokenEndTracking())
    pub_b = event_delivery.publish(root_b, rec_b)
    assert pub_b["verdict"] == event_delivery.FALLBACK
    meas_b = read_json(root_b / "measurements.json")
    assert meas_b["kinematic_reconstruction"]["merged_source"] == "purified_merged_fallback"
    audit = meas_b["kinematic_reconstruction"]
    assert audit["candidate_metrics"] and audit["delivery_metrics"] is None
    assert audit["delivered_prop_mode"] == "merged_only"
    assert audit["occlusion_coverage"]["package_added_coverage_px"] is None
    with zipfile.ZipFile(root_b / "delivery.zip") as zf:
        merged_08 = Image.open(io.BytesIO(zf.read("merged/frames/0008.png"))).convert("RGBA")
        actor_08 = Image.open(io.BytesIO(zf.read("actor/frames/0008.png"))).convert("RGBA")
        prop_08 = Image.open(io.BytesIO(zf.read("prop/frames/0008.png"))).convert("RGBA")
        # Actor mask on terminal frame was empty, so dual candidate composite lacks actor pixels while purified merged keeps them!
        dual_cand_08 = Image.alpha_composite(prop_08, actor_08)
        assert int(np.sum(np.array(merged_08)[:, :, 3] > 0)) > int(np.sum(np.array(dual_cand_08)[:, :, 3] > 0))

    # Path (c): after_local_repair_fallback (v2 fails gate while legacy after_local_repair passes!)
    root_c, rec_c, BridgeC, TrackC, _, _ = setup_mock("path_legacy_fallback")
    real_run_kr = event_delivery.run_kinematic_recovery

    def failing_v2_kr(*args, **kwargs):
        out = real_run_kr(*args, **kwargs)
        # Blank out terminal actor layer in v2 output so v2 fails _gate_reasons while legacy passes!
        layers = list(out["layers"])
        w, h = layers[-1].actor.size
        layers[-1] = VisibleLayers(
            actor=Image.new("RGBA", (w, h), (0, 0, 0, 0)),
            prop=layers[-1].prop,
            unresolved=layers[-1].unresolved,
        )
        out["layers"] = layers
        return out

    monkeypatch.setattr(event_delivery, "SamBridge", BridgeC)
    monkeypatch.setattr(event_delivery.dual, "track_owners", lambda *args, **kwargs: TrackC())
    monkeypatch.setattr(event_delivery, "run_kinematic_recovery", failing_v2_kr)
    pub_c = event_delivery.publish(root_c, rec_c)
    assert pub_c["verdict"] == event_delivery.PASS
    meas_c = read_json(root_c / "measurements.json")
    assert meas_c["kinematic_reconstruction"]["delivered_source"] == "after_local_repair_fallback"
    assert meas_c["kinematic_reconstruction"]["merged_source"] == "recomposited_dual_tracks"
    assert meas_c["kinematic_reconstruction"]["delivery_gate_reasons"]
    assert meas_c["kinematic_reconstruction"]["legacy_gate_reasons"] == []
    audit = meas_c["kinematic_reconstruction"]
    assert audit["delivery_metrics"] == meas_c["accounts"][event_delivery.ACCOUNTS[-1]]
    assert audit["delivery_metrics"] != audit["candidate_metrics"]
    assert audit["delivered_prop_mode"] == "legacy_repair"
    assert audit["occlusion_coverage"]["package_native_coverage_px"] is None
    with zipfile.ZipFile(root_c / "delivery.zip") as zf:
        # Terminal actor frame delivered in ZIP must be non-empty (from after_local_repair, NOT blank v2!)
        actor_08_c = Image.open(io.BytesIO(zf.read("actor/frames/0008.png"))).convert("RGBA")
        assert int(np.sum(np.array(actor_08_c)[:, :, 3] > 0)) > 0


def test_p0_donor_hinge_candidates_expand_and_shrink_monotonically():
    """Regression: _build_hinge_candidates must not overwrite donor_target_ext with start_ext when donor is p0."""
    size = (64, 32)
    wood = (160, 105, 55, 255)
    handle = (240, 200, 70, 255)
    jamb = (90, 60, 40, 255)
    actor_col = (40, 90, 210, 255)

    # Case A: Expanding on same side (p0 extent=6 -> p1 extent=16) with p0 donor forced by attachment_boxes
    p0_narrow = _rect_rgba(size, (28, 6, 30, 25), jamb)
    ImageDraw.Draw(p0_narrow).rectangle((31, 6, 36, 25), fill=wood)
    ImageDraw.Draw(p0_narrow).rectangle((34, 14, 35, 16), fill=handle)
    base_mask = Image.new("L", size, 0)
    ImageDraw.Draw(base_mask).rectangle((28, 6, 30, 25), fill=255)
    handle_mask = Image.new("L", size, 0)
    ImageDraw.Draw(handle_mask).rectangle((34, 14, 35, 16), fill=255)
    parts_n = split_prop(p0_narrow, base=base_mask, attachments={"handle": handle_mask})
    p1_wide = hinge_swing(parts_n, pivot=30, extent=16, clip_attachments_to_base=True).render()

    a0 = _rect_rgba(size, (6, 8, 16, 25), actor_col)
    extents_exp = [6, 9, 12, 14, 16]
    reg_exp = [
        _make_obs(a0, hinge_swing(parts_n, pivot=30, extent=ext, clip_attachments_to_base=True).render())
        for ext in extents_exp
    ]
    res_exp = reconstruct_kinematic_prop(
        reg_exp,
        a0=a0,
        p0=p0_narrow,
        p1=p1_wide,
        stationary=base_mask,
        motion="hinge_swing",
        pivot=(30, 25),
        amount=16,
        attachment_boxes={"handle": [34, 14, 36, 17]},
    )
    assert res_exp.mode == "parametric"
    assert list(res_exp.theta_path) == extents_exp

    # Case B: Shrinking on same side (p0 extent=16 -> p1 extent=6) with p0 donor
    p0_wide = _rect_rgba(size, (28, 6, 30, 25), jamb)
    ImageDraw.Draw(p0_wide).rectangle((31, 6, 46, 25), fill=wood)
    ImageDraw.Draw(p0_wide).rectangle((42, 14, 43, 16), fill=handle)
    handle_mask_w = Image.new("L", size, 0)
    ImageDraw.Draw(handle_mask_w).rectangle((42, 14, 43, 16), fill=255)
    parts_w = split_prop(p0_wide, base=base_mask, attachments={"handle": handle_mask_w})
    p1_narrow = hinge_swing(parts_w, pivot=30, extent=6, clip_attachments_to_base=True).render()
    extents_shr = [16, 13, 10, 8, 6]
    reg_shr = [
        _make_obs(a0, hinge_swing(parts_w, pivot=30, extent=ext, clip_attachments_to_base=True).render())
        for ext in extents_shr
    ]
    res_shr = reconstruct_kinematic_prop(
        reg_shr,
        a0=a0,
        p0=p0_wide,
        p1=p1_narrow,
        stationary=base_mask,
        motion="hinge_swing",
        pivot=(30, 25),
        amount=6,
        attachment_boxes={"handle": [42, 14, 44, 17]},
    )
    assert res_shr.mode == "parametric"
    assert list(res_shr.theta_path) == extents_shr


def test_translate_full_edge_occlusion_and_midframe_total_occlusion_bridge():
    """Regression: full-edge >=4px actor occlusion must not trigger false coupling_regression, and total midframe occlusion must bridge."""
    stage_size = (48, 32)
    actor_col = (40, 90, 200, 255)
    crate_col = (160, 110, 55, 255)
    a0 = _rect_rgba(stage_size, (4, 8, 15, 26), actor_col)
    p0 = _rect_rgba(stage_size, (16, 12, 26, 22), crate_col)
    parts = split_prop(p0)
    p1 = translate(parts, (8, 0)).render()

    # Actor overlaps 5px of crate's full leading edge on mid-frames (x=16+dx..20+dx)
    registered = []
    for i, dx in enumerate([0, 2, 4, 6, 8]):
        prop_gt = translate(parts, (dx, 0)).render()
        right = (20 + dx) if 1 <= i <= 3 else (15 + dx)
        actor_im = _rect_rgba(stage_size, (4 + dx, 8, right, 26), actor_col)
        registered.append(_make_obs(actor_im, prop_gt))

    res = reconstruct_kinematic_prop(
        registered, a0=a0, p0=p0, p1=p1, stationary=None, motion="translate", pivot=None, amount=8
    )
    assert res.mode == "parametric"
    assert res.fallback_reason is None
    assert res.added_occluded_coverage_px_total > 0

    # Vertical pressure plate whose entire moving slab is covered on frame 2 must bridge (0,2), not snap back to (0,0)
    base_col = (100, 100, 110, 255)
    slab_col = (180, 130, 70, 255)
    p0_v = _rect_rgba(stage_size, (16, 22, 28, 25), base_col)
    ImageDraw.Draw(p0_v).rectangle((18, 16, 26, 18), fill=slab_col)
    base_m = Image.new("L", stage_size, 0)
    ImageDraw.Draw(base_m).rectangle((16, 22, 28, 25), fill=255)
    parts_v = split_prop(p0_v, base=base_m)
    p1_v = translate(parts_v, (0, 3)).render()
    a0_v = _rect_rgba(stage_size, (18, 2, 26, 12), actor_col)
    reg_v = []
    for i, dy in enumerate([0, 1, 2, 3, 3]):
        prop_gt = translate(parts_v, (0, dy)).render()
        if i == 2:
            # Cover entire moving slab on frame 2
            actor_im = _rect_rgba(stage_size, (16, 12, 28, 21), actor_col)
        else:
            actor_im = _rect_rgba(stage_size, (18, 2 + dy, 26, 12 + dy), actor_col)
        reg_v.append(_make_obs(actor_im, prop_gt))
    res_v = reconstruct_kinematic_prop(
        reg_v, a0=a0_v, p0=p0_v, p1=p1_v, stationary=base_m, motion="translate", pivot=None, amount=0, amount_y=3
    )
    assert res_v.mode == "parametric"
    assert res_v.theta_path[2] != (0, 0)


def test_rotate_2d_coupling_audit_and_zero_motion_and_scoring_guards():
    """Regression: rotate_2d reports coupling_check_executed=False/None, zero-amount exits cleanly, and scoring checks alpha/shapes."""
    import pytest
    from sprite_pipeline.coip.kinematic_recovery import compare_actor_flicker_end_to_end, evaluate_known_trajectory_ghosting
    from sprite_pipeline.coip.prop_kinematics import rotate_2d

    stage_size = (32, 32)
    actor_col = (40, 90, 200, 255)
    lever_col = (200, 160, 70, 255)
    a0 = _rect_rgba(stage_size, (4, 10, 10, 24), actor_col)
    p0 = _rect_rgba(stage_size, (15, 8, 17, 22), lever_col)
    p1 = rotate_2d(split_prop(p0), pivot=(16, 22), degrees=30, supersample=4).render()
    reg = [_make_obs(a0, p0), _make_obs(a0, p1)]

    res_rot = reconstruct_kinematic_prop(
        reg, a0=a0, p0=p0, p1=p1, stationary=None, motion="rotate_2d", pivot=(16, 22), amount=30
    )
    assert res_rot.recomposited_coupling_delta["coupling_check_executed"] is False
    assert res_rot.recomposited_coupling_delta["coupling_regression"] is None

    # Zero-motion guard for rotate_2d ignores non-zero amount_y
    res_zero = reconstruct_kinematic_prop(
        reg, a0=a0, p0=p0, p1=p0, stationary=None, motion="rotate_2d", pivot=(16, 22), amount=0, amount_y=5
    )
    assert res_zero.fallback_reason == "in_place_no_kinematics"

    # evaluate_known_trajectory_ghosting catches transparent pixel on black static GT and invalid shifts
    black_gt = _rect_rgba((8, 8), (2, 2, 5, 5), (0, 0, 0, 255))
    blank_pred = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    sc = evaluate_known_trajectory_ghosting([black_gt, black_gt], [black_gt, blank_pred])
    assert sc["static_color_error_px"] == 16
    assert sc["static_flicker_px"] == 16
    with pytest.raises(ValueError, match="shifts"):
        evaluate_known_trajectory_ghosting([black_gt, black_gt], [black_gt, black_gt], shifts=[(0, 0)])
    with pytest.raises(ValueError, match="stage size"):
        compare_actor_flicker_end_to_end([black_gt], [Image.new("RGBA", (10, 10), (0, 0, 0, 0))])


def _build_hinge_occlusion_sequence(missing):
    size = (64, 40)
    actor = Image.new("RGBA", size)
    ImageDraw.Draw(actor).rectangle((4, 12, 14, 31), fill=(45, 95, 195, 255))
    jamb = Image.new("RGBA", size)
    ImageDraw.Draw(jamb).rectangle((40, 8, 41, 31), fill=(70, 50, 35, 255))

    def panel(x0, x1):
        out = jamb.copy()
        ImageDraw.Draw(out).rectangle(
            (x0, 10, x1, 29), fill=(165, 115, 60, 255), outline=(95, 65, 30, 255)
        )
        return out

    closed, swing, opened = panel(24, 39), panel(32, 53), panel(42, 57)
    frames = []
    for index in range(25):
        pose = actor.copy()
        if index in (1, 2):
            ImageDraw.Draw(pose).rectangle((14, 17, 24, 18), fill=(45, 95, 195, 255))
        elif index == 3:
            ImageDraw.Draw(pose).rectangle((14, 17, 31, 21), fill=(45, 95, 195, 255))
        item = closed if index < 3 else swing if index == 3 else opened
        source = Image.alpha_composite(item, pose)
        am = visible_mask(pose)
        pm = ImageChops.subtract(visible_mask(item), am)
        if index == 2 and missing:
            # Lose only the prop labels, never the RGB foreground or hand.
            rect = (25, 17, 39, 18) if missing == "band" else (24, 10, 39, 29)
            ImageDraw.Draw(pm).rectangle(rect, fill=0)
        frames.append(measure_visible(source, am, pm, visible_mask(source)))

    result = reconstruct_kinematic_prop(
        frames,
        a0=actor,
        p0=closed,
        p1=opened,
        stationary=jamb,
        motion="hinge_swing",
        pivot=(40, 29),
        amount=17,
    )
    # The fixed jamb is not the moving panel.
    panel_row = (np.asarray(result.props[3])[17, :, 3] > 0) & (np.asarray(jamb)[17, :, 3] == 0)
    gap = int(np.flatnonzero(panel_row)[0]) - 31 - 1
    return frames, result, gap


@pytest.mark.parametrize("missing,unknown_px", [(None, 0), ("band", 30), ("whole", 318)])
def test_unknown_is_not_a_release(missing, unknown_px):
    frames, result, gap = _build_hinge_occlusion_sequence(missing)
    if missing:
        control, _, _ = _build_hinge_occlusion_sequence(None)
        assert all(
            a.foreground.tobytes() == b.foreground.tobytes()
            and a.measured.actor.tobytes() == b.measured.actor.tobytes()
            for a, b in zip(frames, control)
        )
    assert np.count_nonzero(np.asarray(frames[2].measured.unresolved)) == unknown_px
    audit = result.recomposited_coupling_delta
    details = dict(
        case=missing or "visible",
        mode=result.mode,
        reason=result.fallback_reason,
        release=audit["release_frame"],
        unknown=audit["unknown_contact_frames"],
        regressed=audit["candidate_grasp_detach_regression_frames"],
        gap_at_3=gap,
    )
    assert gap <= 2, details
    if missing:
        assert 2 in audit["unknown_contact_frames"], details
    assert audit["release_frame"] in (None, 4), details
    if 3 in audit["candidate_grasp_detach_regression_frames"]:
        assert result.mode == "sam_fallback", details


def test_hinge_grasp_hold_on_open_side_short_reach_and_translate_missing_frame():
    """Second-order adversarial regressions:
    1) Holding still while touching an open-side door (obs_gap==0, crossed_to_open) must NOT trigger premature release.
    2) Short approach (<= 4 px reach from obs_gap_0==3 to contact) must still enter grasp auditing.
    3) Missing SAM prop on an approach frame in translate must NOT inflate unpaired cand_gaps into false coupling_regression.
    """
    from sprite_pipeline.coip.kinematic_recovery import _evaluate_hinge_grasp_coupling

    size = (64, 40)
    actor_col = (45, 95, 195, 255)
    jamb_col = (70, 50, 35, 255)
    door_col = (165, 115, 60, 255)
    jamb = _rect_rgba(size, (40, 8, 41, 31), jamb_col)
    p0 = jamb.copy()
    ImageDraw.Draw(p0).rectangle((24, 10, 39, 29), fill=door_col)
    p1 = jamb.copy()
    ImageDraw.Draw(p1).rectangle((42, 10, 57, 29), fill=door_col)

    # 1) Actor touches door at t=1 (x=24), pushes onto open side at t=2 (x=41, obs_near=42, obs_gap=0),
    # holds STILL touching open door at t=3 (x=41, obs_near=42, obs_gap=0 -> must NOT release!),
    # then at t=4 candidate detaches to x=52 (cand_gap=10) while observed still touches at x=42 -> must catch t=4!
    a0 = _rect_rgba(size, (4, 12, 20, 31), actor_col)  # starts 3 px away (short reach <= 4 px to x=24!)
    actor_masks = []
    old_props = []
    cand_props = []
    for t in range(6):
        pose = a0.copy()
        if t == 1:
            ImageDraw.Draw(pose).rectangle((20, 17, 24, 21), fill=actor_col)
            op, cp = p0.copy(), p0.copy()
        elif t in (2, 3):
            ImageDraw.Draw(pose).rectangle((20, 17, 41, 21), fill=actor_col)
            op, cp = p1.copy(), p1.copy()
        elif t == 4:
            ImageDraw.Draw(pose).rectangle((20, 17, 41, 21), fill=actor_col)
            op = p1.copy()
            cp = jamb.copy()
            ImageDraw.Draw(cp).rectangle((52, 10, 57, 29), fill=door_col)
        elif t == 5:
            op, cp = p1.copy(), p1.copy()  # retracted back to x=20 -> obs_gap=21 > 6 -> real release at t=5
        else:
            op, cp = p0.copy(), p0.copy()
        actor_masks.append(np.asarray(pose)[:, :, 3] > 0)
        old_props.append(op)
        cand_props.append(cp)

    hc = _evaluate_hinge_grasp_coupling(
        actor_masks,
        old_props,
        cand_props,
        p0_rgba=p0,
        stat_mask=visible_mask(jamb),
        axis="vertical",
        pivot=(40, 29),
        amount=17,
        attachment_boxes=None,
    )
    assert 1 in hc["grasp_frames"] and 3 in hc["grasp_frames"], hc
    assert 4 in hc["candidate_grasp_detach_regression_frames"], hc
    assert hc["release_frame"] == 5, hc

    # 3) Translate with SAM dropping old_props[0] on an approach frame (gap=4 > 2) must stay parametric
    t_size = (48, 32)
    crate_col = (160, 110, 55, 255)
    ta0 = _rect_rgba(t_size, (4, 10, 11, 24), actor_col)
    tp0 = _rect_rgba(t_size, (16, 14, 24, 24), crate_col)
    tparts = split_prop(tp0)
    tp1 = translate(tparts, (8, 0)).render()
    reg_t = []
    for i, dx in enumerate([0, 2, 4, 6, 8]):
        pgt = translate(tparts, (dx, 0)).render()
        aim = ta0.copy() if i == 0 else _rect_rgba(t_size, (8 + dx, 10, 15 + dx, 24), actor_col)
        am = visible_mask(aim)
        pm = Image.new("L", t_size, 0) if i == 0 else ImageChops.subtract(visible_mask(pgt), am)
        src = Image.alpha_composite(pgt, aim)
        reg_t.append(measure_visible(src, am, pm, visible_mask(src)))
    res_t = reconstruct_kinematic_prop(
        reg_t, a0=ta0, p0=tp0, p1=tp1, stationary=None, motion="translate", pivot=None, amount=8
    )
    assert res_t.mode == "parametric", (res_t.mode, res_t.fallback_reason, res_t.recomposited_coupling_delta)
