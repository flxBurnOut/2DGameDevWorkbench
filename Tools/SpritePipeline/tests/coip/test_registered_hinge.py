"""Independent pixel fixtures for the optional registered hinge and local recovery."""
from dataclasses import replace
from itertools import product

import numpy as np
from PIL import Image
import pytest

from sprite_pipeline.coip.dual_track import Observation
from sprite_pipeline.coip.event_delivery import _visible_projection
from sprite_pipeline.coip.event_sampling import _grip_slots
from sprite_pipeline.coip.hidden_grip import recover_hidden, sections
from sprite_pipeline.coip.hinge_contact import track
from sprite_pipeline.coip.hinge_rig import HingeRig, Projection, library
from sprite_pipeline.coip.joint_motion import solve_registered
from sprite_pipeline.coip.kinematic_recovery import reconstruct_kinematic_prop
from sprite_pipeline.coip.prop_kinematics import split_prop
from sprite_pipeline.coip.sam_bridge import VisibleLayers


def rect(box, color):
    image = Image.new("RGBA", (64, 40))
    image.paste(color, box)
    return image


def leaf(left, right, dx):
    # Analytic scene. No library call or production projection used as truth.
    leaf = rect((left, 4, right+1, 36), "#765129")
    leaf.alpha_composite(rect((34, 4, 36, 36), "#251932"))
    leaf.alpha_composite(rect((17+dx, 17, 25+dx, 21), "#fcde47"))
    return leaf


def hand(dx):
    return rect((15+dx, 16, 20+dx, 21), "#cc8866")


def rig():
    base = rect((34, 4, 36, 36), "#251932")
    mask = rect((17, 17, 25, 21), "#fcde47")
    parts = split_prop(leaf(24,35,0), base=base.getchannel("A"), attachments={"handle": mask.getchannel("A")})
    return HingeRig(parts, rect((24,4,34,36), "#765129"), 34,
                    Projection(34,48,16), Projection(34,42,11))


def seen(actor, prop, *, unknown=None):
    visible = Image.composite(Image.new("RGBA", prop.size), prop, actor.getchannel("A"))
    return Observation(Image.alpha_composite(prop, actor),
                       VisibleLayers(actor, visible, unknown or Image.new("L", prop.size)))


def clip():
    truth = [leaf(24,35,0), leaf(24,35,0), leaf(26,35,2), leaf(28,36,4),
             leaf(30,38,6), leaf(32,40,8), leaf(34,42,11), leaf(34,45,14),
             leaf(34,48,16), leaf(34,48,16)]
    obs = [seen(hand(dx), p) for dx,p in zip([-9,0,2,4,6,8,11,14,7,5],truth)]
    return truth, obs


def run(obs, **kw):
    spec = rig()
    return reconstruct_kinematic_prop(
        obs, a0=hand(-9), p0=leaf(24,35,0), p1=leaf(34,48,16), stationary=spec.parts.base,
        motion="hinge_swing", pivot=(34,35), amount=14, hinge_rig=spec,
        grip_reference=hand(0), joint={}, pts_seconds=[i/24 for i in range(len(obs))], **kw)


def test_material_layer_order_and_replayable_anchors():
    spec = rig()
    truth, obs = clip()
    assert np.array_equal(spec.render(spec.start), truth[0])
    assert np.array_equal(spec.render(spec.middle), truth[6])
    assert np.array_equal(spec.render(spec.finish), truth[-1])
    # Fitting stays in front of the jamb, but the jamb remains in front of wood.
    assert truth[6].getpixel((34,18)) == (252,222,71,255)
    assert truth[6].getpixel((34,8)) == (37,25,50,255)
    bank = library(spec, obs, truth[0], truth[-1], spec.parts.base.getchannel("A"))
    assert all(any(np.array_equal(p, image) for _,image in bank) for p in truth)
    with pytest.raises(ValueError, match="endpoints"):
        library(spec, obs, truth[0], truth[-2].transpose(Image.Transpose.FLIP_TOP_BOTTOM),
                spec.parts.base.getchannel("A"))
    with pytest.raises(ValueError):
        spec.render(Projection(34,38,1))


def test_no_nearby_unrelated_or_duplicate_material_as_a_grasp():
    spec = rig()
    prop = leaf(24,35,0)
    duplicate = prop.copy()
    duplicate.alpha_composite(rect((38,17,46,21), "#fcde47"))
    other = hand(0)
    other.alpha_composite(hand(14))
    for actor,p in [(hand(-9), prop), (other,prop), (hand(0),duplicate),
                    (rect((15,4,20,9), "#cc8866"),prop)]:
        assert not track([seen(actor,p)]*4, spec, hand(0))["held"]
    with pytest.raises(ValueError):
        track([seen(hand(0),prop)],spec,hand(-9))


def test_unknown_never_confirms_hold_or_release():
    spec = rig()
    _, obs = clip()
    opened = leaf(34,48,16)
    hidden = seen(hand(7), opened, unknown=Image.new("L", opened.size, 255))
    tr = track(obs[:8]+[hidden, hidden]+obs[8:], spec, hand(0))
    assert tr["first_hold"] == tr["first_touch"] == 1
    assert tr["held"] == list(range(1,8)) and tr["release"] == 10
    assert tr["frames"][8]["phase"] == tr["frames"][9]["phase"] == "unknown"
    # A one-frame interruption and a return to contact do not imply release.
    assert track(obs[:8]+obs[8:9]+obs[6:8], spec, hand(0))["release"] is None


def test_hidden_fitting_recovery_against_independent_pixels_and_visible_copy():
    truth, obs = clip()
    frozen = [o.measured.prop.tobytes() for o in obs]
    result = run(obs)
    assert result.recovery_accuracy == "unknown" and not result.applied_to_measured_tracks
    assert result.mode == "parametric"
    assert result.oom_frames == ()
    actors = [o.measured.actor for o in obs]
    filled, audit = recover_hidden(rig(), result, obs, obs, actors)
    assert audit["segments"] == [list(range(1, 8))]
    assert audit["added_total"] == 7*3*4
    for i, (p, o) in enumerate(zip(filled, obs)):
        assert np.array_equal(Image.alpha_composite(p, actors[i]), o.foreground)
        assert np.array_equal(p, truth[i])
    assert frozen == [o.measured.prop.tobytes() for o in obs]
    assert sections(replace(result, oom_frames=(3,4)))[1] == [[5,6,7]]
    assert sections(replace(result, rejection_reasons=("low_observability_exceeded",))) == ([], [])
    # Unresolved pixels or a changed actor matte must never cause a visible write.
    actors[3] = Image.new("RGBA", actors[3].size)
    uncertain = list(obs)
    uncertain[4] = seen(actors[4], truth[4], unknown=Image.new("L", truth[4].size, 255))
    _, guarded = recover_hidden(rig(), result, obs, uncertain, actors)
    assert guarded["added"][3:5] == [0, 0]


@pytest.mark.parametrize("c,p,a", list(product([False,True],repeat=3)))
def test_comotion_ablation_and_strong_contradiction(c,p,a):
    poses = [Projection(24,35,0),Projection(26,35,2),Projection(26,35,3)]
    rows = [dict(hand_dx=v,marker_dx=v,phase="push")for v in [0,0,2,2,2]]
    args = dict(original=[0,0,2,1,1],poses=poses,evidence={"held":[1,2,3],"frames":rows},
                pts=[0,.1,.2,.3,.4],coordinates=[0,2,2],smooth=.01,backward=.01,
                contact=c,phase=p,acceleration=a)
    costs = np.array([[0,1,1],[0,1,1],[1,.01,0],[1,0,1],[1,0,1]])
    chosen, info = solve_registered(costs, **args)
    assert chosen == [0,0,1 if c else 2,1,1]
    assert info["changed"] == ([2] if c else [])
    costs[2,1] = .15
    assert solve_registered(costs, **args)[0] == args["original"]
    args["evidence"]["held"] = []
    assert not solve_registered(costs, **args)[1]["applied"]


def test_unsupported_registration_and_state_budget():
    _, obs = clip()
    with pytest.raises(ValueError):
        run(obs, axis="horizontal")
    with pytest.raises(ValueError):
        run(obs, rig_level=1)
    path, audit = solve_registered(np.zeros((6,200)), [0]*6, [],
                                   {"frames":[],"held":[1,2]}, list(range(6)),
                                   coordinates=[], smooth=0, backward=0)
    assert audit["reason"] == "state_budget_or_short_clip" and path == [0]*6


def test_hidden_handle_must_not_change_visible_contact_audit():
    truth, obs = clip()
    layers = [VisibleLayers(o.measured.actor, p, o.measured.unresolved)
              for o,p in zip(obs,truth,strict=True)]
    projected = _visible_projection(layers)
    for p,l,o in zip(projected,layers,obs,strict=True):
        assert np.array_equal(p.prop, o.measured.prop)
        assert np.array_equal(Image.alpha_composite(l.prop, l.actor), o.foreground)
    assert layers[3].prop.tobytes() != projected[3].prop.tobytes()


def test_sampling_preserves_reach_then_stationary_grip_then_drive_and_release():
    pts = [i/24 for i in range(53)]
    positions = [min(12,max(0,i-11)) for i in range(53)]
    grip = dict(held=list(range(11,29)), first_touch=10, release=32, closed=[11,12],
                frames=[dict(marker_dx=v) for v in positions])
    unsafe = set(range(16,23))
    selected = _grip_slots(pts,positions,unsafe,grip,grip)
    assert selected and not selected["selected_risks"]
    _,reach,hold,drive,follow,release,_,_ = selected["indices"]
    assert 0 < reach < 11 and hold == 11 and 13 <= drive < 16
    assert follow > 22 and release == 32
    assert _grip_slots(pts,positions,unsafe | {11,12},grip,grip) is None
    assert _grip_slots(pts,positions,unsafe,grip,dict(grip,release=None)) is None
    assert _grip_slots(pts,positions,unsafe,grip,dict(grip,held=[])) is None
    assert _grip_slots(pts,positions,unsafe,grip,dict(grip,closed=[])) is None
