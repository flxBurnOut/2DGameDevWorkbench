"""Offline G1/G2 acceptance on rectangular grids, asymmetric sprites and part masks."""
from __future__ import annotations

import socket

import pytest
from PIL import Image, ImageChops

from sprite_pipeline.coip.prop_kinematics import hinge_swing, in_place, rotate_2d, split_prop, translate
from sprite_pipeline.coip.stage_ops import compose_stage, merge_layers, place_on_canvas, visible_mask


INK = (24, 8, 89, 255)
FILL = (32, 191, 103, 255)
GRAIN = (171, 237, 42, 255)
METAL = (239, 60, 116, 255)
PIN = (68, 195, 251, 255)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("pixel geometry attempted a network connection")
    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    monkeypatch.setattr(socket.socket, "connect_ex", unexpected)


def solid(size, bounds, color=FILL):
    image = Image.new("RGBA", size)
    image.paste(color, bounds)
    return image


def marker_mask(size, *points):
    image = Image.new("L", size)
    for p in points:
        image.putpixel(p, 255)
    return image


def palette(image):
    return {p for _, p in image.getcolors(image.width * image.height) if p[3]}


def test_native_padding_alpha_one_offsets_and_sam_png_masks(tmp_path):
    actor = solid((11, 9), (5, 2, 8, 7))
    actor.putpixel((4, 6), (*INK[:3], 1))
    actor.putpixel((0, 0), (*PIN[:3], 0))
    prop = Image.new("P", (9, 11))
    prop.putpalette([0, 0, 0, *METAL[:3]])
    prop.info["transparency"] = 0
    prop.paste(1, (1, 6, 5, 9))
    mask = marker_mask(prop.size, (3, 7))
    paths = [tmp_path / (s + ".png") for s in ("actor", "prop", "part")]
    actor.save(paths[0])
    prop.save(paths[1])
    mask.convert("1").save(paths[2])
    stage = compose_stage(*paths[:2], size=(23, 17), ground_y=13, motion=(3, 0),
                          gap=2, insets=(2, 1, 1, 1), prop_masks={"tip": paths[2]},
                          actor_masks={"foot": marker_mask(actor.size, (4, 6))})
    assert stage.actor.offset == (-2, 6) and stage.prop.offset == (7, 4)
    assert stage.actor.image.getbbox() == (2, 8, 6, 13)
    assert stage.prop.image.getbbox() == (8, 10, 12, 13)
    assert stage.actor.masks["foot"].getpixel((2, 12)) == 255
    assert stage.merged_start.getpixel((2, 12)) == (*INK[:3], 1)
    assert stage.prop.masks["tip"].getbbox() == (10, 11, 11, 12)
    assert stage.merged_start.getpixel((10, 11)) == METAL


@pytest.mark.parametrize("dx,dy", [(3, 0), (-3, 0), (0, 4), (0, -4), (0, 0),
                                   (3, 4), (-3, 4), (3, -4), (-3, -4)])
def test_signed_clearance_and_ground(dx, dy):
    actor = solid((6, 9), (2, 3, 5, 8))
    prop = solid((8, 8), (1, 3, 5, 6))
    stage = compose_stage(actor, prop, size=(31, 23), motion=(dx, dy),
                          gap=2, insets=(1, 1, 1, 1))
    a, p = stage.actor.image.getbbox(), stage.prop.image.getbbox()
    if dx > 0:
        assert a[0] == 1 and p[0] == a[2] + 2
    elif dx < 0:
        assert a[2] == 30 and p[2] + 2 == a[0]
    else:
        assert abs(a[0] - (31 - p[2])) <= 1
    assert a[3] == p[3] == stage.ground_y == (6 if dy > 0 else 22)
    assert p[0]+dx >= 1 and p[2]+dx <= 30 and p[1]+dy >= 1 and p[3]+dy <= 22


def test_nested_transparent_bounds_can_interlock_but_one_faint_pixel_blocks():
    a, p = (Image.new("RGBA", (3, 3)) for _ in range(2))
    for xy in [(0, 0), (2, 2)]:
        a.putpixel(xy, FILL)
    for xy in [(2, 0), (0, 2)]:
        p.putpixel(xy, METAL)
    assert compose_stage(a, p, size=a.size, motion=(0, 0), gap=-3).merged_start.getbbox() == (0, 0, 3, 3)
    p.putpixel((0, 0), (*INK[:3], 1))
    with pytest.raises(ValueError, match="overlap at 1 visible"):
        compose_stage(a, p, size=a.size, motion=(0, 0), gap=-3)
    assert merge_layers(a, p, allow_overlap=True).getpixel((0, 0)) == FILL


@pytest.mark.parametrize("change", [dict(size=(3, 10)), dict(ground_y=1), dict(motion=(90, 0)),
                                    dict(ground_y=10, motion=(0, 1)), dict(insets=(-1, 0, 0, 0)),
                                    dict(gap=1.5), dict(actor_side="up")])
def test_stage_rejects_impossible_or_nonintegral_placement(change):
    a = solid((5, 5), (1, 1, 4, 4))
    with pytest.raises(ValueError):
        compose_stage(a, a, **(dict(size=(10, 10), motion=(0, 0)) | change))


def test_empty_sprite_and_explicit_actor_side():
    a = solid((5, 5), (1, 1, 4, 4))
    with pytest.raises(ValueError, match="visible"):
        compose_stage(a, Image.new("RGBA", a.size), size=(10, 10), motion=(0, 0))
    result = compose_stage(a, a, size=(16, 7), motion=(1, 0), actor_side="right", gap=2)
    assert result.prop.image.getbbox()[2] + 2 == result.actor.image.getbbox()[0]


@pytest.mark.parametrize("defect", ["size", "mode", "fraction", "outside"])
def test_native_mask_contract(defect):
    a = solid((5, 7), (1, 1, 4, 6))
    mask = marker_mask(a.size, (1, 1))
    if defect == "size":
        mask = mask.crop((1, 1, 4, 6))
    elif defect == "mode":
        mask = mask.convert("RGB")
    else:
        mask.putpixel((0, 0) if defect == "outside" else (1, 1), 255 if defect == "outside" else 127)
    with pytest.raises(ValueError):
        compose_stage(a, a, size=(10, 10), motion=(0, 0), actor_masks={"x": mask})
    with pytest.raises(ValueError):
        split_prop(a, body=mask)


def panel():
    image = solid((35, 24), (13, 5, 19, 16), INK)
    image.paste(FILL, (14, 6, 18, 15))
    image.paste(GRAIN, (15, 6, 16, 15))
    image.paste(PIN, (13, 16, 15, 18))
    base = solid(image.size, (13, 16, 15, 18)).getchannel("A")
    detail = marker_mask(image.size, (16, 9), (17, 9), (16, 10))
    image.paste(METAL, (0, 0, *image.size), detail)
    return image, base, detail


def test_partition_inference_roundtrip_and_independent_in_place():
    image, base, detail = panel()
    body = ImageChops.subtract(visible_mask(image), ImageChops.lighter(base, detail))
    for options in [dict(base=base), dict(body=body), dict(base=base, body=body)]:
        parts = split_prop(image, attachments={"tab": detail}, **options)
        assert parts.render().tobytes() == image.tobytes()
        assert parts.base.getchannel("A").tobytes() == base.tobytes()
        still = in_place(parts)
        assert still.render().tobytes() == image.tobytes()
        still.attachments["tab"].putpixel((16, 9), FILL)
        assert parts.attachments["tab"].getpixel((16, 9)) == METAL
    with pytest.raises(ValueError, match="overlap"):
        split_prop(image, body=visible_mask(image), attachments={"tab": detail})
    with pytest.raises(ValueError, match="unassigned"):
        split_prop(image, base=base, body=detail)
    with pytest.raises(ValueError, match="empty"):
        split_prop(image, attachments={"tab": Image.new("1", image.size)})
    image.putpixel((16, 9), (*FILL[:3], 128))
    with pytest.raises(ValueError, match="binary alpha"):
        split_prop(image)


@pytest.mark.parametrize("delta", [(3, 0), (-3, 0), (0, -2), (0, 2), (-2, 2)])
def test_translate_moves_only_the_assigned_material(delta):
    image, base, detail = panel()
    start = split_prop(image, base=base, attachments={"tab": detail})
    end = translate(start, delta)
    assert end.base.tobytes() == start.base.tobytes()
    for before, after in [(start.body, end.body), (start.attachments["tab"], end.attachments["tab"])]:
        assert after.tobytes() == place_on_canvas(before, before.size, delta).tobytes()
    assert palette(end.render()) <= palette(image)
    assert start.render().tobytes() == image.tobytes()


def test_merged_endpoint_actor_follow_and_collision():
    a = solid((7, 6), (2, 1, 6, 6), GRAIN)
    p = solid((3, 4), (0, 1, 3, 4), METAL)
    stage = compose_stage(a, p, size=(19, 12), motion=(3, 0), ground_y=9)
    moved = translate(split_prop(stage.prop.image), (3, 0)).render()
    assert stage.merged_end(moved, actor_delta=(3, 0)).tobytes() == place_on_canvas(
        stage.merged_start, stage.merged_start.size, (3, 0)).tobytes()
    with pytest.raises(ValueError, match="overlap"):
        stage.merged_end(moved, actor_delta=(4, 0))
    with pytest.raises(ValueError, match="clip"):
        stage.merged_end(moved, actor_delta=(-10, 0))
    with pytest.raises(ValueError, match="clip"):
        translate(split_prop(moved), (19, 0))


@pytest.mark.parametrize("angle", [0, 31, 90, -53, -90, 180, 360])
def test_rotation_matches_full_canvas_nearest_and_keeps_base(angle):
    image, base, detail = panel()
    start = split_prop(image, base=base, attachments={"tab": detail})
    pivot = (15, 12)
    end = rotate_2d(start, pivot=pivot, degrees=angle)
    for before, after in [(start.body, end.body), (start.attachments["tab"], end.attachments["tab"])]:
        expected = before.rotate(-angle, Image.Resampling.NEAREST, center=(15.5, 12.5))
        assert after.tobytes() == expected.tobytes()
    assert end.base.tobytes() == start.base.tobytes()
    assert end.body.getpixel(pivot) == start.body.getpixel(pivot)
    assert palette(end.render()) <= palette(image)


def test_rotation_rejects_clipping_before_native_canvas_crop():
    image = solid((9, 5), (1, 1, 8, 3))
    with pytest.raises(ValueError, match="clip"):
        rotate_2d(split_prop(image), pivot=(1, 1), degrees=90)


@pytest.mark.parametrize("extent", [-9, 9])
@pytest.mark.parametrize("axis", ["vertical", "horizontal"])
@pytest.mark.parametrize("inset", [0, 2])
def test_signed_hinge_shape_stroke_material_and_exact_accessory(axis, extent, inset):
    image, base, detail = panel()
    def orient(im):
        return im if axis == "vertical" else im.transpose(Image.Transpose.TRANSPOSE)
    start = split_prop(orient(image), base=orient(base), attachments={"tab": orient(detail)})
    target = 7 if extent < 0 else 18
    end = hinge_swing(start, pivot=13, extent=extent, axis=axis, tip_inset=inset,
                      attachment_positions={"tab": target})
    face = orient(end.body)
    for x in range(min(13, 13+extent), max(13, 13+extent)+1):
        taper = round(inset * abs(x-13) / abs(extent))
        column = face.crop((x, 0, x+1, face.height)).getbbox()
        assert column == (0, 5+taper, 1, 16-taper)
        assert face.getpixel((x, 5+taper)) == face.getpixel((x, 15-taper)) == INK
    assert face.getbbox() == (min(13, 13+extent), 5, max(13, 13+extent)+1, 16)
    assert set(face.getpixel((13, y)) for y in range(5, 16)) == {INK}
    assert face.getpixel((13 + (1 if extent > 0 else -1), 8)) in {FILL, GRAIN}
    assert end.base.tobytes() == start.base.tobytes()
    moved = orient(end.attachments["tab"])
    assert moved.getbbox() == (target, 9, target+2, 11)
    original = orient(start.attachments["tab"])
    assert moved.crop(moved.getbbox()).tobytes() == original.crop(original.getbbox()).tobytes()
    assert palette(end.render()) == palette(image)
    assert orient(end.render()).getpixel((target, 9)) == METAL


def test_hinge_projects_multiple_attachments_and_preserves_flat_panel_without_holes():
    image, base, tab = panel()
    second = marker_mask(image.size, (15, 12))
    start = split_prop(image, base=base, attachments={"tab": tab, "second": second})
    end = hinge_swing(start, pivot=13, extent=14)
    assert end.attachments["tab"].getbbox() == (22, 9, 24, 11)
    assert end.attachments["second"].getbbox() == (19, 12, 20, 13)
    assert end.body.getchannel("A").histogram()[255] == 15*11
    assert palette(end.render()) <= palette(image)


@pytest.mark.parametrize("kwargs,match", [
    (dict(extent=29), "clip"), (dict(extent=0), "extent"),
    (dict(pivot=1), "axis"), (dict(tip_inset=7), "collapse"),
    (dict(attachment_positions={"unknown": 5}), "unknown"),
    (dict(attachment_positions={"tab": 3}), "misses"),
    (dict(attachment_positions={"tab": 34}), "clip"),
])
def test_hinge_refuses_invalid_geometry(kwargs, match):
    image, base, detail = panel()
    start = split_prop(image, base=base, attachments={"tab": detail})
    with pytest.raises(ValueError, match=match):
        hinge_swing(start, **(dict(pivot=13, extent=9) | kwargs))


def test_hinge_rejects_attachment_hiding_another():
    image, base, detail = panel()
    second = marker_mask(image.size, (14, 9))
    start = split_prop(image, base=base, attachments={"a": detail, "b": second})
    with pytest.raises(ValueError, match="occluded"):
        hinge_swing(start, pivot=13, extent=12, attachment_positions={"a": 17, "b": 17})


def test_registered_material_keeps_a_paired_surface_identical_at_two_fitting_heights():
    clean = solid((23, 19), (6, 2, 11, 17), FILL)
    for y in (5, 12):
        clean.paste(GRAIN, (6, y, 9, y+1))
    common = hinge_swing(split_prop(clean), pivot=10, extent=11).body
    for y in (5, 12):
        fitting = marker_mask(clean.size, (5, y), (6, y), (7, y))
        sprite = clean.copy()
        sprite.paste(METAL, (0, 0, *sprite.size), fitting)
        parts = split_prop(sprite, attachments={"fitting": fitting})
        result = hinge_swing(parts, pivot=10, extent=11, surface_reference=clean)
        assert result.body.tobytes() == common.tobytes()
        assert palette(result.render()) <= palette(sprite)
        assert result.attachments["fitting"].getbbox()[1] == y
        assert not result.render().getpixel((5, y))[3]


@pytest.mark.parametrize("error", ["disagrees", "palette", "grid", "alpha"])
def test_surface_reference_validates_visible_pixels_and_only_borrows_source_colors(error):
    image, base, detail = panel()
    parts = split_prop(image, base=base, attachments={"tab": detail})
    donor = image.copy()
    if error == "grid":
        donor = donor.crop((0, 0, 32, 23))
    else:
        xy = (14, 7) if error == "disagrees" else (16, 9)
        donor.putpixel(xy, (28, 31, 89, 170 if error == "alpha" else 255))
    with pytest.raises(ValueError, match=error):
        hinge_swing(parts, pivot=13, extent=7, surface_reference=donor)


def test_one_pixel_source_at_canvas_boundary_uses_its_observed_color():
    line = solid((8, 6), (7, 0, 8, 6), GRAIN)
    end = hinge_swing(split_prop(line), pivot=7, extent=-7, tip_inset=2)
    assert end.render().getbbox() == (0, 0, 8, 6)
    assert palette(end.render()) == {GRAIN}
    assert end.render().getpixel((0, 2)) == GRAIN and end.render().getpixel((7, 0)) == GRAIN
