"""Conservative opt-in handling of protruding hardware on a vertical door."""
from copy import deepcopy

import pytest
from PIL import Image, ImageDraw

from sprite_pipeline.coip.contact_order import order_risks, source_review
from sprite_pipeline.coip.event_sampling import sample_branch
from sprite_pipeline.coip.interaction_quality import projecting_handle


def fixture():
    jamb = Image.new("RGBA", (48, 40))
    ImageDraw.Draw(jamb).rectangle((24, 1, 25, 38), fill="#30231d")
    first, live = jamb.copy(), jamb.copy()
    for img, start, end, x in [(first, 14, 23, 6), (live, 26, 34, 18)]:
        paint = ImageDraw.Draw(img)
        paint.rectangle((start, 1, end, 38), fill="#864126")
        paint.rectangle((x, 15, x+8, 20), fill="#201c18")
        paint.rectangle((x+1, 16, x+7, 19), fill="#ffdd67")
    return live, first, jamb, [6, 15, 15, 21], 24


def test_handle_alone_projects_and_does_not_modify_layers():
    args = fixture()
    old = [i.tobytes() for i in args[:3]]
    assert projecting_handle(*args)
    assert old == [i.tobytes() for i in args[:3]]


@pytest.mark.parametrize("case", ["leaf", "duplicate", "missing", "missing_jamb", "wood", "outlier",
                                  "wide_band", "unbound", "wrong_y"])
def test_unexplained_straddling_remains_a_risk(case):
    img, ref, jamb, box, pivot = fixture()
    d = ImageDraw.Draw(img)
    if case == "leaf":
        d.rectangle((20, 1, 23, 38), fill="#824836")
    if case == "duplicate":
        d.rectangle((30, 16, 36, 19), fill="#ffdd67")
    if case == "missing":
        d.rectangle((19, 16, 25, 19), fill="#534537")
    if case == "missing_jamb":
        jamb = None
    if case == "wood":
        d.rectangle((24, 1, 25, 14), fill="#864126")
    if case == "outlier":
        d.point((12, 16), fill="#864126")
    if case == "wide_band":
        box = [6, 4, 15, 36]
    if case == "unbound":
        box = None
    if case == "wrong_y":
        box = [6, 10, 15, 16]
    assert not projecting_handle(img, ref, jamb, box, pivot)


def sample(*, enabled=True, witness=True, failure=False, excessive=False, isolated=False, sudden=False):
    rows = []
    for i in range(25):
        span = [12, 0] if i < 9 else [0, 18] if i > 15 else [5, 19 if excessive else 8]
        rows.append(dict(index=i, position=span[1]-span[0], span=span, scope="silhouette_proxy",
                         axis_gap=0, activation=None, contact=dict(status="adjacent", empty_columns=0),
                         projecting_handle=9 <= i <= 15))
    if isolated:
        for row in rows:
            row["projecting_handle"] = row["index"] == 10
    if sudden:
        rows[8]["position"] = -33
    kin = dict(motion="hinge_swing", target_box=[6, 15, 15, 21],
               experiments=dict(sampling=True, hinge_panel=enabled))
    obs = dict(frames=rows, failures=[], required=[], response=9, order=order_risks(rows, kin))
    actual = deepcopy(obs)
    if not witness:
        for row in obs["frames"]:
            row.pop("projecting_handle")
    if failure:
        actual["failures"] = [dict(index=i, code="lost_contact") for i in range(9, 16)]
    result = sample_branch([i/24 for i in range(25)], actual, dict(delivered_prop_mode="sam_fallback"),
                           kin, source=obs)
    return result, source_review(obs, result["indices"])


def test_proven_handle_still_keeps_original_warning_and_needs_review():
    result, review = sample()
    assert result["indices"] == result["uniform"]
    assert result["projecting_handle"] == result["hinge_envelope"] == list(range(9, 16))
    assert result["needs_review"] and review["warnings"][0]["selected"] == [10, 14]
    assert not result["held_slots"]


@pytest.mark.parametrize("args", [dict(enabled=False), dict(witness=False), dict(failure=True),
                                  dict(excessive=True), dict(isolated=True)])
def test_handle_never_removes_other_risks(args):
    result, _ = sample(**args)
    assert set(range(9, 16)).isdisjoint(result["indices"])
    assert result["held_slots"]


def test_large_jump_is_not_explained_by_adjacent_hardware():
    result, _ = sample(sudden=True)
    assert 9 in result["risks"] and 9 not in result["projecting_handle"]
