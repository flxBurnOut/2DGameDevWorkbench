"""Deterministic poses of a segmented pixel-art prop in native stage coordinates."""
from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import ceil, cos, floor, isfinite, radians, sin
from typing import Literal

from PIL import Image, ImageChops

from .stage_ops import ImageSource, XY, integers, part_mask, place_on_canvas, read_image


@dataclass(frozen=True)
class PropParts:
    """Full-size transparent layers. Static foreground pixels take precedence at a joint unless base_on_top is False."""
    base: Image.Image
    body: Image.Image
    attachments: dict[str, Image.Image]
    base_on_top: bool = True

    def render(self) -> Image.Image:
        if self.base_on_top:
            image = self.body.copy()
            for part in self.attachments.values():
                image.paste(part, mask=part.getchannel("A"))
            image.paste(self.base, mask=self.base.getchannel("A"))
            return image
        image = self.base.copy()
        image.paste(self.body, mask=self.body.getchannel("A"))
        for part in self.attachments.values():
            image.paste(part, mask=part.getchannel("A"))
        return image


def split_prop(source: ImageSource, *, base: ImageSource | None = None,
               body: ImageSource | None = None,
               attachments: Mapping[str, ImageSource] | None = None,
               base_on_top: bool = True) -> PropParts:
    """Partition the visible sprite. Supplied masks must be disjoint.

    With no body mask the remainder moves; with only a body mask the remainder
    is fixed. Supplying both is an explicit partition and may leave no orphan
    pixels. Pixelize soft-alpha artwork before using rigid pixel primitives.
    """
    image = read_image(source).convert("RGBA")
    alpha = image.getchannel("A")
    if not alpha.getbbox() or any(alpha.histogram()[1:255]):
        raise ValueError("prop must have visible pixels and binary alpha")
    available = alpha.copy()

    def take(mask: ImageSource) -> Image.Image:
        nonlocal available
        region = part_mask(mask, alpha)
        if ImageChops.subtract(region, available).getbbox():
            raise ValueError("prop part masks overlap")
        available = ImageChops.subtract(available, region)
        return region

    blank = Image.new("RGBA", image.size)

    def layer(mask: Image.Image) -> Image.Image:
        return Image.composite(image, blank, mask)

    details = {}
    for name, mask in (attachments or {}).items():
        region = take(mask)
        if not region.getbbox():
            raise ValueError(f"attachment {name!r} is empty")
        details[name] = layer(region)
    base_region = take(base) if base is not None else None
    body_region = take(body) if body is not None else None
    if body_region is None:
        body_region = available
        if base_region is None:
            base_region = Image.new("L", image.size)
    elif base_region is None:
        base_region = available
    elif available.getbbox():
        raise ValueError("explicit prop masks leave unassigned visible pixels")
    return PropParts(layer(base_region), layer(body_region), details, base_on_top=base_on_top)


def _move(parts: PropParts, transform: Callable[[Image.Image], Image.Image]) -> PropParts:
    return PropParts(parts.base.copy(), transform(parts.body),
                     {name: transform(part) for name, part in parts.attachments.items()},
                     base_on_top=parts.base_on_top)


def in_place(parts: PropParts) -> PropParts:
    """Return an independent pose at the original coordinates."""
    return _move(parts, Image.Image.copy)


def translate(parts: PropParts, delta: XY) -> PropParts:
    """Move the body and all attachments by the same integer vector."""
    return _move(parts, lambda image: place_on_canvas(image, image.size, delta))


def _majority_downsample(image: Image.Image, width: int, height: int, factor: int) -> Image.Image:
    """Downsample a supersampled RGBA image by factor via opaque majority vote without blending."""
    raw = image.tobytes()
    row_bytes = width * factor * 4
    area = factor * factor
    threshold = (area + 1) // 2
    block_bytes = factor * 4
    out = bytearray(width * height * 4)
    for by in range(height):
        y_base = by * factor
        out_row = by * width * 4
        for bx in range(width):
            x_byte = bx * block_bytes
            opaque = []
            for dy in range(factor):
                start = (y_base + dy) * row_bytes + x_byte
                for dx in range(0, block_bytes, 4):
                    if raw[start + dx + 3]:
                        opaque.append(raw[start + dx:start + dx + 4])
            if len(opaque) >= threshold:
                winner = (opaque[0] if len(opaque) == area and opaque.count(opaque[0]) == area
                          else Counter(opaque).most_common(1)[0][0])
                pos = out_row + bx * 4
                out[pos:pos + 4] = winner
    return Image.frombytes("RGBA", (width, height), bytes(out))


def rotate_2d(parts: PropParts, *, pivot: XY, degrees: float, supersample: int = 1) -> PropParts:
    """Rotate moving layers clockwise around the center of the named stage pixel."""
    integers(*pivot)
    if type(supersample) is not int or not 1 <= supersample <= 8:
        raise ValueError("supersample must be an integer between 1 and 8")
    if not isfinite(degrees):
        raise ValueError("rotation must be a finite angle")
    angle = radians(degrees % 360)
    c, s = round(cos(angle), 15), round(sin(angle), 15)
    px, py = pivot[0] + 0.5, pivot[1] + 0.5

    def rotate(image):
        bounds = image.getchannel("A").getbbox()
        if not bounds:
            return image.copy()
        l, t, r, b = bounds
        corners = [(px + c*(x-px) - s*(y-py), py + s*(x-px) + c*(y-py))
                   for x in (l, r) for y in (t, b)]
        x0 = floor(min(x for x, _ in corners))
        y0 = floor(min(y for _, y in corners))
        w = ceil(max(x for x, _ in corners)) - x0
        h = ceil(max(y for _, y in corners)) - y0
        # Render the full transformed footprint first so bounds checks see clipping.
        if supersample == 1:
            inverse = (c, s, px + c*(x0-px) + s*(y0-py),
                       -s, c, py - s*(x0-px) + c*(y0-py))
            patch = image.transform((w, h), Image.Transform.AFFINE, inverse, Image.Resampling.NEAREST)
        else:
            hi_res = image.resize((image.width * supersample, image.height * supersample),
                                  Image.Resampling.NEAREST)
            px_hi, py_hi = px * supersample, py * supersample
            x0_hi, y0_hi = x0 * supersample, y0 * supersample
            inverse_hi = (c, s, px_hi + c*(x0_hi-px_hi) + s*(y0_hi-py_hi),
                          -s, c, py_hi - s*(x0_hi-px_hi) + c*(y0_hi-py_hi))
            hi_patch = hi_res.transform((w * supersample, h * supersample),
                                        Image.Transform.AFFINE, inverse_hi, Image.Resampling.NEAREST)
            patch = _majority_downsample(hi_patch, w, h, supersample)
        if not patch.getchannel("A").getbbox():
            raise ValueError("rotation on the pixel grid erased a moving part")
        return place_on_canvas(patch, image.size, (x0, y0))

    return _move(parts, rotate)


def _material(body: Image.Image) -> tuple[Image.Image, Image.Image]:
    """Return separate donors for the panel interior and its one-pixel outside stroke."""
    crop = body.crop(body.getchannel("A").getbbox())
    w, h = crop.size
    pixels = crop.load()
    rim = Counter(pixels[x, y] for y in range(h) for x in range(w)
                  if (x in (0, w-1) or y in (0, h-1)) and pixels[x, y][3])
    # A missing border pixel takes an observed border color, never an attachment.
    border = Image.new("RGBA", crop.size, rim.most_common(1)[0][0])
    border.paste(crop, mask=crop.getchannel("A"))
    ix, iy = int(w > 2), int(h > 2)
    texture = crop.crop((ix, iy, w-ix, h-iy))
    if not texture.getchannel("A").getbbox():
        texture = crop
    if texture.getchannel("A").getextrema()[0] == 255:
        return texture, border

    # Covered pixels have no observed texture. Extend the nearest surviving
    # material (Manhattan distance, row-major ties) without mixing colors.
    pixels = texture.load()
    w, h = texture.size
    seeds = deque((x, y) for y in range(h) for x in range(w) if pixels[x, y][3])
    while seeds:
        x, y = seeds.popleft()
        for nx, ny in ((x-1, y), (x+1, y), (x, y-1), (x, y+1)):
            if 0 <= nx < w and 0 <= ny < h and not pixels[nx, ny][3]:
                pixels[nx, ny] = pixels[x, y]
                seeds.append((nx, ny))
    return texture, border


def _registered_surface(parts: PropParts, reference: ImageSource) -> Image.Image:
    """Only borrow observed material behind a known fitting inside the measured body bounds."""
    body = parts.body
    donor = read_image(reference).convert("RGBA")
    if donor.size != body.size or any(donor.getchannel("A").histogram()[1:255]):
        raise ValueError("surface reference must share the native grid and have binary alpha")
    if Image.composite(donor, body, body.getchannel("A")).tobytes() != body.tobytes():
        raise ValueError("surface reference disagrees with visible body pixels")
    eligible = Image.new("L", body.size)
    for part in parts.attachments.values():
        eligible = ImageChops.lighter(eligible, part.getchannel("A"))
    bounds = body.getbbox()
    if not bounds:
        return body
    recovered = Image.new("RGBA", body.size)
    recovered.paste(donor.crop(bounds), bounds, eligible.crop(bounds))
    def colors(image):
        return {color for _, color in image.getcolors(image.width * image.height) if color[3]}
    if not colors(recovered) <= colors(parts.render()):
        raise ValueError("surface reference would introduce a color outside the source palette")
    return Image.alpha_composite(body, recovered)


def hinge_coordinate(value: float, pivot: int, source_tip: int, extent: int) -> float:
    """Same projection for a receiving point and a rigid attachment's centre."""
    fraction = (value - pivot) / (source_tip - pivot) if source_tip != pivot else 0
    return pivot + extent * max(0, min(1, fraction))


def hinge_swing(parts: PropParts, *, pivot: int, extent: int,
                axis: Literal["vertical", "horizontal"] = "vertical", tip_inset: int = 0,
                attachment_positions: Mapping[str, int] | None = None,
                surface_reference: ImageSource | None = None,
                clip_attachments_to_base: bool = False) -> PropParts:
    """Project a panel between the fixed axis pixel and free-edge pixel pivot + extent.

    A vertical axis uses stage x; a horizontal axis uses stage y. tip_inset
    symmetrically tapers the free edge. Attachments are translated, never scaled
    or skewed. Their axis-parallel coordinates are invariant. An explicit target
    is the left/top of the attachment's visible bounds on the travel axis;
    otherwise its observed distance from the hinge determines its position.
    An optional registered bare surface can supply original-palette material
    under fittings. All directly observed body pixels must match it exactly.
    """
    integers(pivot, extent, tip_inset)
    if axis not in ("vertical", "horizontal") or not extent or tip_inset < 0:
        raise ValueError("expected a hinge axis, nonzero signed extent and nonnegative tip inset")
    positions = attachment_positions or {}
    if positions.keys() - parts.attachments.keys():
        raise ValueError("unknown attachment position")
    integers(*positions.values())

    def orient(image):
        return image.transpose(Image.Transpose.TRANSPOSE) if axis == "horizontal" else image

    body = orient(parts.body if surface_reference is None else _registered_surface(parts, surface_reference))
    bounds = body.getchannel("A").getbbox()
    if not bounds:
        raise ValueError("hinge requires a visible body")
    l, top, r, bottom = bounds
    if not l - 1 <= pivot <= r:
        raise ValueError("hinge axis must meet or adjoin the source body")
    height = bottom - top
    far = pivot + extent
    lo, hi = sorted((pivot, far))
    if lo < 0 or hi >= body.width or height <= 2 * tip_inset:
        raise ValueError("hinge would clip or collapse the panel")
    source_tip = l if abs(pivot-l) > abs(r-1-pivot) else r-1
    texture, border = _material(body)
    if source_tip < pivot:
        texture = texture.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        border = border.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    width = hi - lo + 1
    nearest = Image.Resampling.NEAREST
    strips = texture.resize((max(1, width-2), texture.height), nearest)
    rim = border.resize((width, height), nearest)
    face = Image.new("RGBA", body.size)
    direction = 1 if extent > 0 else -1
    taper = [(2 * tip_inset * i + width - 1) // (2 * (width - 1)) for i in range(width)]
    for i in range(width):
        x, y = pivot + direction*i, top + taper[i]
        column_height = height - 2*taper[i]
        if i in (0, width-1):
            stroke = rim.crop((i, 0, i+1, height)).resize((1, column_height), nearest)
            face.paste(stroke, (x, y))
            continue
        # Vertical steps on a tapered edge also expose border pixels.
        edge_depth = min(column_height, max(1, taper[i+1] - taper[i]))
        face.paste(rim.getpixel((i, 0)), (x, y, x+1, y+edge_depth))
        face.paste(rim.getpixel((i, height-1)), (x, y+column_height-edge_depth, x+1, y+column_height))
        interior = column_height - 2*edge_depth
        if interior > 0:
            strip = strips.crop((i-1, 0, i, strips.height)).resize((1, interior), nearest)
            face.paste(strip, (x, y+edge_depth))
    silhouette = face.getchannel("A")

    base_mask = orient(parts.base).getchannel("A")
    occupied_attachments = Image.new("L", body.size)
    blank = Image.new("RGBA", body.size)
    details = {}
    for name, part in parts.attachments.items():
        native = orient(part)
        x0, _, x1, _ = native.getchannel("A").getbbox()
        if name in positions:
            left = positions[name]
        else:
            center = (x0 + x1 - 1) / 2
            projected = hinge_coordinate(center, pivot, source_tip, extent)
            left = round(projected - (x1-x0-1)/2)
            if x1-x0 <= width:
                left = max(lo, min(hi+1-(x1-x0), left))
        moved = place_on_canvas(native, body.size, (left-x0, 0))
        mask = moved.getchannel("A")
        if not ImageChops.darker(mask, silhouette).getbbox():
            raise ValueError(f"attachment {name!r} misses the panel")
        if parts.base_on_top and ImageChops.darker(mask, base_mask).getbbox():
            if not clip_attachments_to_base:
                raise ValueError(f"attachment {name!r} would be occluded")
            mask = ImageChops.subtract(mask, base_mask)
            if not mask.getbbox() or not ImageChops.darker(mask, silhouette).getbbox():
                raise ValueError(f"attachment {name!r} would be occluded")
            moved = Image.composite(moved, blank, mask)
        if ImageChops.darker(mask, occupied_attachments).getbbox():
            raise ValueError(f"attachment {name!r} would be occluded")
        occupied_attachments = ImageChops.lighter(occupied_attachments, mask)
        details[name] = orient(moved)
    return PropParts(parts.base.copy(), orient(face), details, base_on_top=parts.base_on_top)


def hinge_sweep_candidates(
    parts: PropParts,
    *,
    pivot: int,
    start_extent: int,
    end_extent: int,
    axis: Literal["vertical", "horizontal"] = "vertical",
    tip_inset: int = 0,
    surface_reference: ImageSource | None = None,
) -> list[tuple[int, Image.Image]]:
    """Generate rendered RGBA candidates for every valid integer extent from start_extent to end_extent.

    Steps monotonically in the signed direction from start_extent toward end_extent,
    skipping zero and any narrow/degenerate extents where hinge_swing raises ValueError.
    Attachments are clipped against the static base layer instead of aborting on partial overlap.
    """
    integers(pivot, start_extent, end_extent, tip_inset)
    if axis not in ("vertical", "horizontal") or tip_inset < 0:
        raise ValueError("expected a hinge axis and nonnegative tip inset")
    resolved = (
        parts if surface_reference is None
        else PropParts(parts.base, _registered_surface(parts, surface_reference),
                       parts.attachments, base_on_top=parts.base_on_top)
    )
    oriented_body = (
        resolved.body.transpose(Image.Transpose.TRANSPOSE) if axis == "horizontal" else resolved.body
    )
    bounds = oriented_body.getchannel("A").getbbox()
    if not bounds:
        raise ValueError("hinge requires a visible body")
    l, top, r, bottom = bounds
    if not l - 1 <= pivot <= r:
        raise ValueError("hinge axis must meet or adjoin the source body")
    if bottom - top <= 2 * tip_inset:
        raise ValueError("hinge would clip or collapse the panel")

    min_extent = -pivot
    max_extent = oriented_body.width - 1 - pivot
    clamped_start = max(min_extent, min(max_extent, start_extent))
    clamped_end = max(min_extent, min(max_extent, end_extent))
    step = 1 if end_extent >= start_extent else -1
    if (clamped_end - clamped_start) * step < 0:
        return []
    candidates: list[tuple[int, Image.Image]] = []
    for extent in range(clamped_start, clamped_end + step, step):
        if extent == 0:
            continue
        try:
            posed = hinge_swing(
                resolved,
                pivot=pivot,
                extent=extent,
                axis=axis,
                tip_inset=tip_inset,
                clip_attachments_to_base=True,
            )
        except ValueError:
            continue
        candidates.append((extent, posed.render()))
    return candidates
