"""Place native sprites and their segmentation masks on one integer pixel grid."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from PIL import Image, ImageChops

ImageSource = Image.Image | str | Path
XY = tuple[int, int]


def read_image(source: ImageSource) -> Image.Image:
    if isinstance(source, Image.Image):
        return source
    with Image.open(source) as image:
        return image.copy()


def integers(*values: int) -> None:
    if any(type(value) is not int for value in values):
        raise ValueError("pixel coordinates, dimensions and offsets must be integers")


def visible_mask(rgba: Image.Image) -> Image.Image:
    return rgba.getchannel("A").point([0] + [255] * 255)


def part_mask(source: ImageSource, visible: Image.Image) -> Image.Image:
    """Accept native 1/L PNG masks as emitted by VisualStructure and SamBridge."""
    image = read_image(source)
    if image.mode not in ("1", "L") or image.size != visible.size:
        raise ValueError("expected a native-sized 1/L part mask")
    channel = image.convert("L")
    if any(channel.histogram()[1:255]):
        raise ValueError("part mask must be binary (0 or 255)")
    if ImageChops.subtract(channel, visible).getbbox():
        raise ValueError("part mask extends outside visible source pixels")
    return channel


def place_on_canvas(image: Image.Image, size: XY, offset: XY) -> Image.Image:
    """Translate an RGBA layer or an L mask, allowing only empty padding to clip."""
    w, h = size
    dx, dy = offset
    integers(w, h, dx, dy)
    if min(w, h) < 1 or image.mode not in ("RGBA", "L"):
        raise ValueError("expected a positive canvas and an RGBA layer or L mask")
    bounds = image.getchannel("A").getbbox() if image.mode == "RGBA" else image.getbbox()
    canvas = Image.new(image.mode, size)
    if bounds:
        l, t, r, b = bounds
        if l + dx < 0 or t + dy < 0 or r + dx > w or b + dy > h:
            raise ValueError("placement would clip visible pixels")
        canvas.paste(image.crop(bounds), (l + dx, t + dy))
    return canvas


def merge_layers(actor: Image.Image, prop: Image.Image, *, allow_overlap: bool = False) -> Image.Image:
    """Default to zero shared visible pixels. Explicit occlusion draws the actor in front."""
    if actor.mode != "RGBA" or prop.mode != "RGBA" or actor.size != prop.size:
        raise ValueError("expected two RGBA layers on the same stage")
    if not allow_overlap:
        overlap = ImageChops.darker(visible_mask(actor), visible_mask(prop))
        count = overlap.histogram()[255]
        if count:
            raise ValueError(f"actor and prop overlap at {count} visible pixels")
    return Image.alpha_composite(prop, actor)


@dataclass(frozen=True)
class PlacedSprite:
    image: Image.Image
    offset: XY
    masks: dict[str, Image.Image]


@dataclass(frozen=True)
class Stage:
    actor: PlacedSprite
    prop: PlacedSprite
    merged_start: Image.Image
    ground_y: int

    def merged_end(self, prop_end: Image.Image, *, actor_delta: XY = (0, 0),
                   allow_overlap: bool = False) -> Image.Image:
        """Combine a stage-space prop endpoint and the original or translated actor."""
        actor = place_on_canvas(self.actor.image, self.merged_start.size, actor_delta)
        return merge_layers(actor, prop_end, allow_overlap=allow_overlap)


def compose_stage(actor: ImageSource, prop: ImageSource, *, size: XY, motion: XY,
                  ground_y: int | None = None, gap: int = 0,
                  insets: tuple[int, int, int, int] = (0, 0, 0, 0),
                  actor_side: Literal["left", "right", "top"] | None = None,
                  actor_masks: Mapping[str, ImageSource] | None = None,
                  prop_masks: Mapping[str, ImageSource] | None = None) -> Stage:
    """Align both alpha bottoms to the exclusive ground line.

    motion is a signed pixel clearance for the prop. Spare horizontal space goes
    to its travel side; zero horizontal motion centers the pair. With no fixed
    ground, downward motion gets space below and other motion gets space above.
    Insets are left, top, right, bottom. Negative gap allows interlocking bounds
    only if their actual pixels remain disjoint. Offsets map native to stage pixels.
    """
    w, h = size
    dx, dy = motion
    left, top, right, bottom = insets
    integers(w, h, dx, dy, gap, left, top, right, bottom)
    if min(insets) < 0 or w <= left + right or h <= top + bottom:
        raise ValueError("insets must leave a positive stage interior")
    if actor_side not in (None, "left", "right", "top"):
        raise ValueError("actor_side must be left, right, or top")

    a, p = (read_image(source).convert("RGBA") for source in (actor, prop))
    ab, pb = a.getchannel("A").getbbox(), p.getchannel("A").getbbox()
    if not ab or not pb:
        raise ValueError("actor and prop must both contain visible pixels")
    aw, ah = ab[2] - ab[0], ab[3] - ab[1]
    pw, ph = pb[2] - pb[0], pb[3] - pb[1]
    if actor_side == "top":
        min_rel_top = min(-ph, -ph - gap - ah)
        max_rel_bottom = max(0, -ph - gap)
        if ground_y is None:
            ground_y = top - min_rel_top if dy > 0 else (h - bottom) - max_rel_bottom
        integers(ground_y)
        if ground_y + min_rel_top < top or ground_y + max_rel_bottom > h - bottom:
            raise ValueError("sprites do not fit at the requested ground line")
        pair_w = max(aw, pw)
        spare = w - right - left - pair_w
        if spare < 0:
            raise ValueError("sprite widths and gap exceed the stage")
        origin = left + (spare if dx < 0 else (spare // 2 if dx == 0 else 0))
        px = origin + (pair_w - pw) // 2
        ax = origin + (pair_w - aw) // 2
        if (px + dx < left or px + pw + dx > w - right
                or ground_y - ph + dy < top or ground_y + dy > h - bottom):
            raise ValueError("insufficient clearance for the requested motion and ground line")
        ay_off = (ground_y - ph) - gap - ab[3]
        py_off = ground_y - pb[3]
    else:
        height = max(ah, ph)
        if ground_y is None:
            ground_y = top + height if dy > 0 else h - bottom
        integers(ground_y)
        if ground_y - height < top or ground_y > h - bottom:
            raise ValueError("sprites do not fit at the requested ground line")

        if actor_side == "left" or (actor_side is None and dx >= 0):
            ax, px = 0, aw + gap
        else:
            ax, px = pw + gap, 0
        start, stop = min(ax, px), max(ax + aw, px + pw)
        spare = w - right - left - (stop - start)
        if spare < 0:
            raise ValueError("sprite widths and gap exceed the stage")
        origin = left - start
        if dx < 0:
            origin += spare
        elif dx == 0:
            origin += spare // 2
        ax, px = origin + ax, origin + px
        if (px + dx < left or px + pw + dx > w - right
                or ground_y - ph + dy < top or ground_y + dy > h - bottom):
            raise ValueError("insufficient clearance for the requested motion and ground line")
        ay_off = ground_y - ab[3]
        py_off = ground_y - pb[3]

    def place(image, offset, masks):
        visible = visible_mask(image)
        placed = {name: place_on_canvas(part_mask(mask, visible), size, offset)
                  for name, mask in (masks or {}).items()}
        return PlacedSprite(place_on_canvas(image, size, offset), offset, placed)

    actor_layer = place(a, (ax - ab[0], ay_off), actor_masks)
    prop_layer = place(p, (px - pb[0], py_off), prop_masks)
    merged = merge_layers(actor_layer.image, prop_layer.image)
    return Stage(actor_layer, prop_layer, merged, ground_y)
