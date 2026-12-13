"""Independent raster fixtures: no COIP forward renderer generates these frames."""
from __future__ import annotations

import itertools
import json

import numpy as np
import pytest
from PIL import Image

from sprite_pipeline.coip.dual_track import Observation
from sprite_pipeline.coip.kinematic_recovery import (
    evaluate_heldout_occlusion_recovery, reconstruct_kinematic_prop,
)
from sprite_pipeline.coip.sam_bridge import VisibleLayers


def _sprite(mask, rgb):
    rgba = np.zeros((*mask.shape, 4), dtype=np.uint8)
    rgba[mask] = (*rgb, 255)
    return Image.fromarray(rgba)


def measure_case(kind, timing, occlusion, *, joint=None, **options):
    """Sample analytic silhouettes at pixel centres, with known independent front layers."""
    y, x = np.indices((48, 72))
    clock = list(range(15))
    if timing == "pause":
        clock = [0, 0, 1, 2, 4, 6, 7, 7, 7, 8, 10, 12, 13, 14, 14]
    elif timing == "wrong":
        clock[3:12] = [-6] * 9
    hidden = {"clear": (), "brief": (6, 7), "long": range(4, 11)}[occlusion]
    truth, actors, observations = [], [], []
    for t, u in enumerate(clock):
        if kind == "translate":
            offset = 24 + u
            prop = (x >= offset) & (x < offset + 12) & (y >= 18) & (y < 31)
            amount = 14
        elif kind == "hinge_swing":
            prop = (x >= 30) & (x <= 30 + 8 + u) & (y >= 9) & (y < 34)
            amount = 22
        else:
            angle = np.deg2rad(u * 4)
            axis = (x - 30) * np.cos(angle) + (y - 32) * np.sin(angle)
            along = (x - 30) * np.sin(angle) - (y - 32) * np.cos(angle)
            prop = (np.abs(axis) < 3.5) & (along >= -0.5) & (along < 19.5)
            amount = 56
        actor = (x >= 3) & (x <= 12) & (y >= 8) & (y <= 40)
        if t in hidden:
            actor |= (x >= 11) & (x <= 56) & (y >= 6) & (y <= 38)
        a = _sprite(actor, (25, 60, 205))
        p = _sprite(prop, (182, 116, 40))
        truth.append(p)
        actors.append(actor)
        observations.append(Observation(
            Image.alpha_composite(p, a),
            VisibleLayers(a, _sprite(prop & ~actor, (182, 116, 40)), Image.new("L", a.size)),
        ))

    result = reconstruct_kinematic_prop(
        observations, a0=observations[0].measured.actor, p0=truth[0], p1=truth[-1],
        stationary=None, motion=kind, pivot=(30, 32), amount=amount, joint=joint,
        pts_seconds=[i/14 for i in range(15)], **options,
    )
    score = evaluate_heldout_occlusion_recovery(result.props, truth, actors)
    return dict(kind=kind, timing=timing, occlusion=occlusion, mode=result.mode,
                reason=result.fallback_reason, low=result.max_consec_low_obs,
                hidden_pixels=score["occluded_gt_px"],
                hidden_iou=score["occluded_iou"],
                misses=score["occluded_missed_px"], false_fills=score["occluded_false_fill_px"])


CASES = list(itertools.product(("translate", "hinge_swing", "rotate_2d"),
                               ("uniform", "pause", "wrong"), ("clear", "brief", "long")))


@pytest.mark.parametrize("kind,timing,occlusion", CASES)
def test_analytic_motion(kind, timing, occlusion):
    row = measure_case(kind, timing, occlusion)
    if timing == "wrong" or occlusion == "long":
        assert row["mode"] == "sam_fallback", row
    else:
        assert row["mode"] == "parametric", row
    if occlusion == "clear":
        assert row["hidden_iou"] is None
    elif occlusion == "long":
        assert row["low"] >= 7


@pytest.mark.parametrize("kind,timing,occlusion", CASES)
def test_second_order_recovery(kind, timing, occlusion):
    row = measure_case(kind, timing, occlusion, joint={"motion": kind})
    if timing == "wrong" or occlusion == "long":
        assert row["mode"] == "sam_fallback", row
    else:
        assert row["mode"] == "parametric", row
        if occlusion == "brief":
            baseline = measure_case(kind, timing, occlusion)
            assert row["misses"] <= baseline["misses"]
            assert row["false_fills"] <= baseline["false_fills"]
            if kind in ("translate", "hinge_swing"):
                assert row["hidden_iou"] == 1


if __name__ == "__main__":
    print(json.dumps([measure_case(*case) for case in CASES], indent=2))
