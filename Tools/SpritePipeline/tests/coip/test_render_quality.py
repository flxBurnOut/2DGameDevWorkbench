import numpy as np
from PIL import Image, ImageDraw
import pytest

from sprite_pipeline.coip.gates import components
from sprite_pipeline.coip.kinematic_recovery import _rotate_supersampled
from sprite_pipeline.coip.render_quality import local_composite, stabilize_local


@pytest.mark.parametrize("supported", [False, True])
def test_edge_mix_only_removes_an_unsupported_third_color(supported):
    gold = Image.new("RGBA", (5, 5), (222, 174, 84, 255))
    dark = Image.new("RGBA", gold.size, (37, 44, 65, 255))
    raw, quantized = gold.copy(), gold.copy()
    raw.putpixel((2, 2), (129, 105, 56, 255))
    wrong = (182, 101, 85, 255)
    quantized.putpixel((2, 2), wrong)
    if supported:
        dark.putpixel((1, 2), wrong)
    out, edits = stabilize_local([gold, raw, dark], [gold, quantized, dark], [(0, 0)]*3)
    assert bool(edits) != supported
    assert out[1].getpixel((2, 2)) == (wrong if supported else dark.getpixel((2, 2)))


def test_local_layer_order_requires_overlap_preserves_both_sprites():
    a = Image.new("RGBA", (16, 12))
    p = a.copy()
    a.paste("green", (2, 2, 11, 10))
    p.paste("blue", (6, 0, 9, 12))
    allowed = Image.new("L", a.size)
    allowed.paste(255, (6, 2, 9, 10))
    front = Image.new("L", a.size)
    front.paste(255, (6, 7, 9, 10))
    originals = a.tobytes(), p.tobytes()
    result = local_composite(a, p, allowed, front)
    assert result.getpixel((7, 8)) == p.getpixel((7, 8))
    assert result.getpixel((7, 3)) == a.getpixel((7, 3))
    assert (a.tobytes(), p.tobytes()) == originals
    front.putpixel((1, 1), 255)
    with pytest.raises(ValueError):
        local_composite(a, p, allowed, front)


@pytest.mark.parametrize("center,change", [(120, True), (140, False), (200, False)])
def test_palette_witness_does_not_erase_genuine_changes(center, change):
    im = Image.new("RGBA", (9, 9), (100, 50, 30, 255))
    source, quant = im.copy(), im.copy()
    source.putpixel((5, 5), (center, 50, 30, 255))
    quant.putpixel((5, 5), (140, 50, 30, 255))
    frames, edits = stabilize_local([im, source, im], [im, quant, im], [(0,0)]*3)
    assert bool(edits) == change
    assert frames[1].getpixel((5, 5))[0] == (100 if change else 140)
    assert frames[1].getchannel("A").tobytes() == quant.getchannel("A").tobytes()


@pytest.mark.parametrize("angle", [-70, -32, -7, 0, 13, 45, 90])
def test_connected_raster_keeps_ring_and_axis(angle):
    picture = Image.new("RGBA", (48, 48))
    draw = ImageDraw.Draw(picture)
    draw.rectangle((23, 10, 25, 25), fill="tomato")
    draw.ellipse((19, 3, 29, 13), outline="tomato", width=2)
    rot = _rotate_supersampled(picture, (24,24), angle, supersample=8, connected=True)
    assert rot.getpixel((24,24))[3] == 255
    point = (round(24+16*np.sin(np.deg2rad(angle))), round(24-16*np.cos(np.deg2rad(angle))))
    assert rot.getpixel(point)[3] == 0
    assert len(components(rot.getchannel("A"))) == 1
    assert set(rot.getdata()) <= set(picture.getdata())
