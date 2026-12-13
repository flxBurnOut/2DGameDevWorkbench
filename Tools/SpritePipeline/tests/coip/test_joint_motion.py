from itertools import product

import numpy as np
from PIL import Image
import pytest

from sprite_pipeline.coip.dual_track import Observation
from sprite_pipeline.coip.joint_motion import second_order, solve
from sprite_pipeline.coip.sam_bridge import VisibleLayers


@pytest.mark.parametrize("clock", [[0, .1, .2, .3, .4], [0, .08, .2, .24, .5]])
@pytest.mark.parametrize("boundary", [(), (2, 3)])
def test_unpruned_pair_search_matches_exhaustive(clock, boundary):
    costs = np.random.default_rng(321).random((5, 4))
    dt = np.diff(clock)
    dt /= np.median(dt)
    def reference(path):
        v = np.diff(path) / dt
        loss = sum(costs[i, k] for i, k in enumerate(path))
        loss += .03*abs(v).sum() + .1*np.maximum(0, -v).sum()
        for i in range(1, len(v)):
            if i+1 not in boundary:
                loss += .035*abs(2*(v[i]-v[i-1])/(dt[i]+dt[i-1]))
        return loss
    expected = min(product(range(4), repeat=5), key=reference)
    assert tuple(second_order(costs, clock, smooth=.03, backward=.1, acceleration=.035,
                              boundaries=boundary)) == expected


def test_all_interaction_ablation_arms_and_absent_parts():
    def rect(x):
        im = Image.new("RGBA", (16, 12))
        im.paste("green", (x, 3, x+4, 7))
        return im
    poses = [rect(x) for x in (6, 7, 8)]
    actors = [rect(x) for x in (2, 3, 4)]
    observations = [Observation(Image.alpha_composite(p, a), VisibleLayers(a, p, Image.new("L", a.size)))
                    for p,a in zip(poses,actors)]
    frozen = [v.measured.actor.tobytes() for v in observations]
    anchors = {"actor-start":actors[0], "prop-start":poses[0]}
    kin = dict(motion="translate", amount=2, effector_box=[2,3,6,7], target_box=[6,3,10,7],
               interaction=dict(contact=[.2, .8]))
    costs = np.array([[0,1,1],[.15,.02,.01],[1,1,0]])
    args = (costs, [0,2,2], poses, observations, anchors)
    for c, p, a in product((False, True), repeat=3):
        path, audit = solve(*args, kin, [0,.1,.2], smooth=.005, backward=.002,
                            contact=c, phase=p, acceleration=a)
        # When phase control is enabled the middle frame is both onset and release.
        # Acceleration alone must not smooth across these declared boundaries.
        assert path == ([0,1,2] if c or (a and not p) else [0,2,2])
        assert audit["observed_frames"] == ([1] if c else [])
    assert frozen == [v.measured.actor.tobytes() for v in observations]
    kin.pop("target_box")
    path, audit = solve(*args, kin, [0,.1,.2], smooth=.005, backward=.002, acceleration=False)
    assert audit["observed_frames"] == [] and path == [0,2,2]


def test_equal_edge_length_cannot_slide_to_different_fingers():
    actor = Image.new("RGBA", (16, 12))
    actor.paste("orange", (1, 2, 5, 8))
    prop = Image.new("RGBA", actor.size)
    prop.paste("blue", (5, 2, 9, 5))
    slipped = Image.new("RGBA", actor.size)
    slipped.paste("blue", (5, 5, 9, 8))
    obs = Observation(Image.alpha_composite(prop, actor), VisibleLayers(actor, prop, Image.new("L", actor.size)))
    path, audit = solve(np.array([[0, 1], [.01, 0], [0, 1]]), [0, 1, 0], [prop, slipped],
                        [obs]*3, {"actor-start": actor, "prop-start": prop},
                        dict(motion="translate", effector_box=[1, 2, 5, 8], target_box=[5, 2, 9, 5]),
                        [0, .1, .2], smooth=0, backward=0, acceleration=False, occluded=[])
    assert path == [0, 0, 0] and audit["part_witnesses"][1]["rows"] == [2, 3, 4]


def test_unbound_full_silhouettes_are_not_hand_evidence():
    from sprite_pipeline.coip.interaction_quality import part_masks
    actor = Image.new("RGBA", (16, 12))
    actor.paste("orange", (1, 2, 5, 8))
    prop = Image.new("RGBA", actor.size)
    prop.paste("blue", (5, 2, 9, 5))
    masks = part_masks(actor, prop, {"actor-start": actor, "prop-start": prop},
                       dict(motion="translate", effector_box=actor.getbbox(), target_box=prop.getbbox(),
                            effector_part=None, target_part=None))
    assert masks[-1] == "silhouette_proxy"


def test_glove_registration_ignores_stance_and_ambiguous_handles():
    from sprite_pipeline.coip.interaction_quality import follow_effector, attachment_mask, bounds
    start = Image.new("RGBA", (32, 16))
    start.paste("green", (4, 3, 9, 15))
    start.paste("gold", (9, 6, 12, 9))
    current = Image.new("RGBA", start.size)
    current.paste("green", (3, 3, 11, 15))
    current.paste("gold", (13, 5, 16, 8))
    assert bounds(follow_effector(current, start, (9, 6, 12, 9), "right")) == [13, 5, 16, 8]
    prop = Image.new("RGBA", start.size)
    prop.paste((249, 210, 9, 255), (16, 5, 19, 8))
    assert bounds(attachment_mask(start, prop, (9, 6, 12, 9))) == [16, 5, 19, 8]
    prop.paste("gold", (22, 5, 25, 8))
    assert not attachment_mask(start, prop, (9, 6, 12, 9)).any()


def test_complexity_guard_falls_back_before_allocating_pairs():
    old = [0]*9
    path, audit = solve(np.zeros((9, 501)), old, [], [], {}, {}, list(range(9)),
                        smooth=.005, backward=.002)
    assert path == old and not audit["applied"]
