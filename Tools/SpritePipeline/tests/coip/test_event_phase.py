"""Absolute time and playback phase are separate for long native sources."""
import pytest

from sprite_pipeline.coip.event_sampling import sample_branch


def select(pts, onset, *, phase=True, invalid=()):
    frames = [dict(index=i, scope="silhouette_proxy", span=None, position=None, activation=int(i >= onset),
                   contact=dict(status="adjacent", empty_columns=0), axis_gap=0)
              for i in range(len(pts))]
    actual = dict(frames=frames, failures=[dict(index=i, code="lost_contact") for i in invalid],
                  required=[], response=onset)
    return sample_branch(pts, actual, dict(delivered_prop_mode="sam_fallback"),
                         dict(motion="in_place", experiments=dict(sampling=True, phase_clock=phase)))


@pytest.mark.parametrize("seconds,offset", [(1, 0.), (2, 0.), (3, 4.5)])
def test_phase_onset_uses_clip_relative_pts_and_preserves_wall_clock(seconds, offset):
    pts = [offset+i/24 for i in range(24*seconds+1)]
    s = select(pts, 12*seconds)
    assert s["target_slot"] == s["activation_slot"] == 4
    assert s["indices"][4] == 12*seconds and not s["held_slots"]
    assert s["activation_phase_error_ms"] == 0
    assert s["activation_error_ms"] == (1-seconds)*500
    assert s["source_span_ms"] == 1000*seconds


def test_original_clock_is_still_available_and_hard_exclusions_still_win():
    pts = [i/24 for i in range(49)]
    original = select(pts, 24, phase=False)
    assert original["target_slot"] == 7 and "activation_phase_error_ms" not in original
    filtered = select(pts, 24, invalid=[24])
    assert 24 not in filtered["indices"] and not filtered["selected_risks"]
    assert filtered["indices"][3] < 24 < filtered["indices"][4]


def test_irregular_pts_use_elapsed_time_instead_of_frame_count():
    pts = [i/18 for i in range(19)]+[1+i/30 for i in range(1,31)]
    s = select(pts, 18)
    assert s["target_slot"] == s["activation_slot"] == 4
    assert s["activation_phase_error_ms"] == 0 and s["activation_error_ms"] == -500
