import numpy as np
from PIL import Image
import pytest

from sprite_pipeline.coip.quality_metrics import (
    compare_rasters, contact_band, response_checks, validate_clock,
)


def fixture():
    a = Image.new("RGBA", (12, 10))
    a.paste((60, 20, 10, 255), (1, 1, 8, 8))
    a.putpixel((3, 2), (0, 0, 0, 0))  # real ironwork opening
    return a


@pytest.mark.parametrize("region,color,metric,amount", [
    ((5, 2, 6, 7), (0, 0, 0, 0), "missing", 5),
    ((2, 4, 7, 5), (0, 0, 0, 0), "missing", 5),
    ((4, 2, 5, 3), (255, 160, 0, 255), "wrong_color", 1),
    ((8, 1, 9, 3), (60, 20, 10, 255), "extra", 2),
    ((8, 7, 9, 8), (250, 2, 251, 255), "near_background", 1),
    ((3, 2, 4, 3), (20, 30, 40, 255), "extra", 1),
])
def test_injections(region, color, metric, amount):
    a = fixture()
    b = a.copy()
    b.paste(color, region)
    series = [compare_rasters(a, im, tolerance=5, background=(255, 0, 255)) for im in [a, b, a]]
    assert [(i, r["bounds"], r[metric]) for i, r in enumerate(series) if r[metric]] == [(1, list(region), amount)]


def test_transparent_and_swept_support():
    a = fixture()
    blank = Image.new("RGBA", a.size)
    assert compare_rasters(a, a)["bounds"] is None
    assert compare_rasters(blank, blank)["iou"] is None
    assert compare_rasters(a, blank)["rgb_mae"] is None
    assert compare_rasters(a, blank)["missing"] == 48
    assert compare_rasters(blank, a, allowed_sweep=a.getchannel("A"))["extra"] == 0
    assert compare_rasters(a, blank, support=blank.getchannel("A"))["support"] == 0


@pytest.mark.parametrize("gap", [0, 1, 2, -1])
@pytest.mark.parametrize("direction", ["right", "left", "up", "down"])
def test_scanline_geometry(gap, direction):
    a, b = np.zeros((2, 8, 15), bool)
    for y in range(2, 6):
        a[y, :y+1], b[y, y+1+gap:] = True, True
    def orient(m):
        if direction in ("left", "up"):
            m = m[:, ::-1]
        return m.T if direction in ("up", "down") else m
    r = contact_band(orient(a), orient(b), direction=direction)
    assert r["empty_columns"] == max(gap, 0)
    assert r["penetration"] == max(-gap, 0)
    assert r["shared_edge"] == (4 if gap == 0 else 0)
    assert r["status"] == ("separated" if gap > 0 else "overlap" if gap < 0 else "adjacent")
    assert contact_band(a, b, uncertain=a | b)["status"] == "unknown"
    assert contact_band(a[2:3], b[2:3])["status"] == "unknown"
    assert contact_band(a, ~np.ones_like(a))["fraction"] is None


@pytest.mark.parametrize("times", [[0, 0], [1, 0], [0, float("nan")], [0], [-1, 0], [0, True]])
def test_invalid_pts(times):
    with pytest.raises(ValueError):
        validate_clock(times, 2)


def test_response_and_release():
    pts = [0, .1, .2, .3, .4]
    contact = ["separated", "adjacent", "adjacent", "adjacent", "separated"]
    args = pts, [0, 0, 1, 1, 0], contact
    assert response_checks(*args, reversible=True, delay=200, response=3, required=range(1, 4))["failures"] == []
    assert response_checks(*args, delay=150, response=3, required=[4])["failures"] == [
        dict(index=4, code="reverse"), dict(index=4, code="lost_contact"), dict(index=3, code="late_response")]
    assert response_checks(*args, response=0, reversible=True)["failures"] == [dict(index=0, code="early_response")]
    contact[0] = "unknown"
    assert response_checks(*args, response=0, reversible=True)["failures"] == []
