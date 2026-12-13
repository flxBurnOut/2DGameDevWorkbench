import pytest

from sprite_pipeline.coip.contact_order import order_risks
from sprite_pipeline.coip.event_sampling import sample_branch


def sequence(xs, first, *, lamp=False, proxy=True):
    rows = []
    for i, x in enumerate(xs):
        gap = 5 if i < first else 0
        rows.append(dict(index=i, scope="silhouette_proxy" if proxy else "projected_boxes",
                         position=x if not lamp else None, activation=x if lamp else None,
                         span=[max(0, -x), max(0, x)], axis_gap=gap,
                         contact=dict(status="separated" if gap else "adjacent", valid=3,
                                      empty_columns=gap, shared_edge=0 if gap else 3)))
    return dict(frames=rows, failures=[], required=[], response=xs.index(1) if lamp else 1)


def pick(actual, *, source=None, motion="hinge_swing", enabled=True, policy=None):
    return sample_branch([i/24 for i in range(25)], actual, dict(delivered_prop_mode="sam_fallback"),
                         dict(motion=motion, interaction=policy, experiments=dict(sampling=enabled)),
                         source=source)


def test_door_width_before_arm_reaches_never_wins_smoothing():
    observed = sequence([-23, -26, -26]+[-28]*16+[28]*6, 3)
    assert pick(observed)["before_contact"] == [1, 2]
    # Repairing or hallucinating proximity cannot clear independent negative evidence.
    repaired = sequence([-23, -26, -26]+[-28]*16+[28]*6, 1)
    for seq in (observed, repaired):
        result = pick(seq, source=observed)
        assert result["indices"] == result["uniform"] == [0, 3, 7, 10, 14, 17, 21, 24]
        assert result["needs_review"] and not result["selected_risks"]
    assert order_risks(observed["frames"], dict(motion="hinge_swing"))["first_part_edge"] is None


def test_source_alert_survives_safe_sampling_and_missing_parts():
    from sprite_pipeline.coip.contact_order import source_review
    seq = sequence([-23, -26, -26]+[-28]*16+[28]*6, 3)
    seq["order"] = order_risks(seq["frames"], dict(motion="hinge_swing"))
    review = source_review(seq, pick(seq)["indices"])
    assert review["first_part_edge"] is None and review["status"] == "review"
    assert review["warnings"] == [
        dict(code="motion_before_possible_contact", frames=[1, 2], selected=[]),
        dict(code="abrupt_step", frames=[19], selected=[])]
    assert source_review(None, [])["status"] == "unknown"
    assert not order_risks(seq["frames"], dict(motion="hinge_swing",
                                               interaction=dict(contact_first=False)))["before_contact"]


def test_activation_with_uncertain_scan_lines_keeps_visible_separation_warning():
    from sprite_pipeline.coip.contact_order import source_review
    seq = sequence([0]*23 + [1, 1], 7, lamp=True)
    seq["frames"][23].update(axis_gap=8)
    seq["frames"][23]["contact"].update(status="unknown", empty_columns=None)
    seq["order"] = order_risks(seq["frames"], dict(motion="in_place"))
    assert source_review(seq, [0, 24])["warnings"] == [
        dict(code="separated_at_activation", frames=[23], selected=[])]
    seq["frames"][23]["axis_gap"] = None
    assert not source_review(seq, [0, 24])["warnings"]


def test_isolated_flash_is_vetoed_even_without_sustained_onset():
    seq = sequence([0]*10 + [1] + [0]*14, 6, lamp=True)
    seq["response"] = None
    r = pick(seq, motion="in_place")
    assert 10 in r["risks"] and 10 not in r["indices"]
    assert 10 in pick(seq, motion="in_place", enabled=False)["indices"]


def test_short_reach_is_kept_in_playback_before_release():
    seq = sequence([-23]*6+[28]*19, 5)
    for row in seq["frames"][6:]:
        row["contact"].update(status="separated", empty_columns=8)
        row["axis_gap"] = 8
    # A brief reach outside the neighbourhood is disclosed, never counted as a grip.
    assert pick(seq)["missing"] == ["reach"]
    seq["frames"][6]["contact"].update(status="adjacent", empty_columns=0)
    seq["frames"][6]["axis_gap"] = 0
    assert 6 in pick(seq)["indices"]


def test_wrong_hand_never_turns_an_entire_clip_into_a_hold():
    seq = sequence([-23, -26, -26]+[-28]*16+[28]*6, 25, proxy=False)
    for i, row in enumerate(seq["frames"]):
        row["outline_gap"] = 5 if i < 3 else 0
    r = pick(seq)
    assert r["reason"] == "unverified_part_contact"
    assert r["indices"] == r["uniform"] and not r["held_slots"]
    assert r["needs_review"] and r["selected_risks"] == r["indices"][1:]


def test_blocked_slots_are_held_without_admitting_new_crossings():
    seq = sequence([-23]*11+[-33]*6+[22]+[28]*7, 9)
    seq["frames"][17]["span"] = [4, 26]
    r = pick(seq)
    assert r["indices"] == [0, 3, 7, 10, 10, 18, 21, 24]
    assert r["held_slots"] == [4] and r["needs_review"] and not r["selected_risks"]
    assert pick(seq, enabled=False)["indices"] == r["uniform"]
    seq["required"] = [9, 10]
    assert pick(seq)["missing"] == ["contact"]
    assert not pick(seq)["selected_risks"]


@pytest.mark.parametrize("onset,tick,expected", [(15, 5, 15), (16, 5, 16), (23, 7, 24)])
def test_activation_separates_playback_clock_and_native_onset(onset, tick, expected):
    seq = sequence([0]*onset+[1]*(25-onset), 7, lamp=True)
    r = pick(seq, motion="in_place")
    assert r["activation_slot"] == r["target_slot"] == tick
    assert r["indices"][tick] == expected
    assert all(j < onset for j in r["indices"][:tick])
    assert r["activation_error_ms"] == round((tick/8-onset/24)*1000, 3)
