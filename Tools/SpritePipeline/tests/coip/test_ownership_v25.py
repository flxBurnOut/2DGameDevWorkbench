import numpy as np
from PIL import Image
import pytest

from sprite_pipeline.coip.dual_track import measure_visible
from sprite_pipeline.coip.kinematic_recovery import purify_and_project_hd_frame
from sprite_pipeline.coip.temporal_ownership import restore_visible


def observation(x, kind):
    a = Image.new("RGBA", (20, 10))
    p = a.copy()
    a.paste((200, 30, 30, 255), (x, 1, x+6, 8))
    p.paste((30, 50, 140, 255), (13, 1, 18, 8))
    raw = Image.alpha_composite(p, a)
    ma, mp = a.getchannel("A"), p.getchannel("A")
    pt = (x+5, 4)
    if kind:
        ma.putpixel(pt, 0)
    if kind == "misowned":
        mp.putpixel(pt, 255)
    if kind == "missing":
        raw.putpixel(pt, (193, 29, 29, 255))
    if kind == "opening":
        raw.putpixel(pt, (0, 0, 0, 0))
    if kind == "ambiguous":
        raw.putpixel(pt, (100, 20, 80, 255))
    return measure_visible(raw, ma, mp, raw.getchannel("A"))


@pytest.mark.parametrize("kind", ["missing", "misowned", "opening", "ambiguous", None])
def test_temporal_only_observed_pixels(kind):
    seq = [observation(2, None), observation(3, kind), observation(4, None)]
    a, p = seq[0].measured.actor, seq[0].measured.prop
    before = [(v.measured.actor.tobytes(), v.measured.unresolved.tobytes()) for v in seq]
    result, edits = restore_visible(seq, seq, a, p, p, None, allow_prop=True)
    assert before == [(v.measured.actor.tobytes(), v.measured.unresolved.tobytes()) for v in seq]
    if kind in ("missing", "misowned"):
        assert len(edits) == 1 and edits[0]["witnesses"] == [0, 2]
        assert result[1].measured.actor.getpixel((8, 4)) == seq[1].foreground.getpixel((8, 4))
        assert not result[1].measured.prop.getpixel((8, 4))[3]
    else:
        assert edits == []


def test_no_self_reinforcement_or_hidden_write():
    seq = [observation(i, k) for i, k in enumerate([None, "missing", "missing", None])]
    a, p = seq[0].measured.actor, seq[0].measured.prop
    assert not restore_visible(seq, seq, a, p, p, None, allow_prop=True)[1]
    seq = [observation(2, None), observation(3, "misowned"), observation(4, None)]
    assert not restore_visible(seq, seq, a, p, p, None, allow_prop=False)[1]


def test_long_gap_uses_original_observations_or_matching_endpoints():
    seq = [observation(2, k) for k in (None, "missing", "missing", None, "missing")]
    a, p = seq[0].measured.actor, seq[0].measured.prop
    result, edits = restore_visible(seq, seq, a, p, p, None, allow_prop=True, a1=a)
    assert [e["witnesses"] for e in edits] == [[0, 3], [0, 3], []]
    assert edits[-1]["evidence"] == "matching_actor_anchors"
    assert all(v.measured.actor.getpixel((7, 4))[3] for v in result)
    assert all(not seq[i].measured.actor.getpixel((7, 4))[3] for i in (1, 2, 4))


@pytest.mark.parametrize("kind", ["opening", "misowned", "ambiguous", "changed_anchor"])
def test_terminal_requires_agreement_and_unowned_visible_foreground(kind):
    seq = [observation(2, None), observation(2, kind if kind != "changed_anchor" else "missing")]
    a, p = seq[0].measured.actor, seq[0].measured.prop
    end = a.copy()
    if kind == "changed_anchor":
        end.putpixel((7, 4), (0, 0, 0, 0))
    assert not restore_visible(seq, seq, a, p, p, None, allow_prop=True, a1=end)[1]


def test_background_hysteresis_retains_dark_edges_and_exits_at_low_gap():
    prev = False
    results = []
    for gap in (22, 26, 22, 19, 22):
        frame = Image.new("RGBA", (16, 16), (0, 0, 0, 255))
        frame.paste((gap, gap, gap, 255), (5, 3, 6, 12))
        mask = Image.new("L", frame.size)
        mask.paste(255, (5, 3, 6, 12))
        obs, stats = purify_and_project_hd_frame(
            frame, mask, Image.new("L", frame.size), base_background=(0, 0, 0),
            base_tolerance=20, c_guard={(gap, gap, gap)}, stage_size=frame.size, previous_key=prev)
        prev = stats["used_adaptive_key"]
        results.append(prev)
        assert np.count_nonzero(np.asarray(obs.measured.actor)[..., 3]) == 9
    assert results == [False, True, True, False, False]
