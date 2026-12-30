"""Convert a sequence on one fixed stage directly to a rectangular RGBA pixel grid."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from functools import lru_cache, reduce
from struct import iter_unpack

from PIL import Image, ImageChops, ImageOps
from pixel_prop.quantize import oklab, palette_search
from pixel_prop.recipe import color

from .frame_ops import _canvas_size, _mask_channel


def _axis_overlaps(source: int, target: int) -> list[list[tuple[int, int]]]:
    """Source indices and exact overlap lengths per target cell, in units of 1/target."""
    cells = []
    for dest in range(target):
        start, stop = dest * source, (dest + 1) * source
        spans = []
        for index in range(start // target, (stop - 1) // target + 1):
            overlap = min(stop, (index + 1) * target) - max(start, index * target)
            spans.append((index, overlap))
        cells.append(spans)
    return cells


def _foreground(frame: Image.Image, mask: Image.Image | None, key: tuple[int, ...] | None,
                alpha_threshold: int) -> Image.Image:
    rgba = frame.convert("RGBA")
    alpha = rgba.getchannel("A")
    if mask is not None:
        alpha = ImageChops.multiply(alpha, _mask_channel(mask, frame.size))
    if key is not None:
        delta = ImageChops.difference(rgba.convert("RGB"), Image.new("RGB", frame.size, key))
        non_key = reduce(ImageChops.lighter, delta.split()).point([0] + [255] * 255)
        alpha = ImageChops.darker(alpha, non_key)
    visible = alpha.point([0] * alpha_threshold + [255] * (256 - alpha_threshold))
    rgba.putalpha(255)
    rgba.paste((0, 0, 0, 0), mask=ImageOps.invert(visible))
    return rgba


def _area_sample_array(image: Image.Image, columns: list[list[tuple[int, int]]],
                       rows: list[list[tuple[int, int]]], minimum: float) -> Image.Image | None:
    try:
        import numpy as np
    except ImportError:
        return None

    def axis(cells):
        starts, indices, weights = [], [], []
        for spans in cells:
            starts.append(len(indices))
            for index, weight in spans:
                indices.append(index)
                weights.append(weight)
        return starts, np.asarray(indices), np.asarray(weights, dtype=np.int32)

    left, x, widths = axis(columns)
    top, y, heights = axis(rows)

    def weighted_sum(channel):
        # Keep the exact integer overlap weights through both passes. Only
        # round after summing all visible pixels in a destination cell.
        vertical = np.add.reduceat(channel[y, :] * heights[:, None], top, axis=0, dtype=np.int32)
        return np.add.reduceat(vertical[:, x] * widths, left, axis=1, dtype=np.int32)

    rgba = np.asarray(image)
    covered = rgba[:, :, 3] != 0
    area = weighted_sum(covered)
    visible = (area > 0) & (area >= minimum)
    result = np.zeros((*area.shape, 4), dtype=np.uint8)
    result[:, :, 3] = visible * 255
    for i in range(3):
        total = weighted_sum(rgba[:, :, i] * covered)
        result[:, :, i] = np.where(visible, (total + area // 2) // np.maximum(area, 1), 0)
    # Keep the writable Pillow buffer returned by the scalar implementation.
    return Image.frombytes("RGBA", (len(columns), len(rows)), result)


def _area_sample(image: Image.Image, columns: list[list[tuple[int, int]]],
                 rows: list[list[tuple[int, int]]], min_coverage: float) -> Image.Image:
    # With overlap lengths in target-grid units, every output footprint has
    # numerator area source_width * source_height, even at fractional ratios.
    minimum = min_coverage * image.width * image.height
    if image.getbbox() is None:
        return Image.new("RGBA", (len(columns), len(rows)))
    # Bound temporary planes to video-sized inputs and sprite-sized outputs.
    # The largest rounded channel sum is below 256 * 2048 ** 2, safe in int32.
    if (max(image.size) <= 2048 and image.width * image.height >= 128 ** 2
            and len(columns) <= min(image.width, 512) and len(rows) <= min(image.height, 512)):
        sampled = _area_sample_array(image, columns, rows, minimum)
        if sampled is not None:
            return sampled
    pixels = image.load()
    output = []
    for row in rows:
        for column in columns:
            area = red = green = blue = 0
            for y, height in row:
                for x, width in column:
                    r, g, b, a = pixels[x, y]
                    if a:
                        weight = width * height
                        area += weight
                        red += r * weight
                        green += g * weight
                        blue += b * weight
            if area and area >= minimum:
                half = area // 2
                output.append(((red + half) // area, (green + half) // area, (blue + half) // area, 255))
            else:
                output.append((0, 0, 0, 0))
    result = Image.new("RGBA", (len(columns), len(rows)))
    result.putdata(output)
    return result


def _palette_lookup(entries: Sequence[str]) -> Callable[[tuple[int, int, int]], tuple[int, int, int, int]]:
    if not entries or isinstance(entries, str):
        raise ValueError("palette must be a nonempty sequence of #RRGGBB colours")
    colours = [tuple(bytes.fromhex(color(entry)[1:])) for entry in entries]
    # Build one exact, full-palette search tree for the whole animation.
    nearest = palette_search([oklab(rgb) for rgb in colours])

    @lru_cache(maxsize=65536)
    def lookup(rgb: tuple[int, int, int]) -> tuple[int, int, int, int]:
        return (*colours[nearest(oklab(rgb))], 255)

    return lookup


def pixelize_frames(frames: Sequence[Image.Image], target_size: tuple[int, int], *,
                    palette: Sequence[str] | None = None, chroma_key: str | None = None,
                    foreground_masks: Sequence[Image.Image] | None = None,
                    alpha_threshold: int = 128, min_coverage: float = 0.5) -> tuple[Image.Image, ...]:
    """Map the full source stage edge-to-edge onto the same grid for every frame.

    An optional foreground mask per frame (1/L, source resolution) multiplies
    its alpha; an exact #RRGGBB key removes that colour. Without either, RGB
    input stays opaque. Threshold alpha before sampling; average RGB only over
    covered area. At least half a cell is visible by default (ties included);
    min_coverage=0 keeps any positive coverage. Output alpha is binary.

    A supplied #RRGGBB palette is shared by all frames, in full, with stable
    nearest-colour mapping. Empty frames retain their place on the timeline.
    """
    sw, sh = _canvas_size(frames)
    if len(target_size) != 2 or any(type(n) is not int or n < 1 for n in target_size):
        raise ValueError("target_size requires two positive integers")
    if type(alpha_threshold) is not int or not 1 <= alpha_threshold <= 255:
        raise ValueError("alpha_threshold must be an integer in 1..255")
    if type(min_coverage) not in (int, float) or not 0 <= min_coverage <= 1:
        raise ValueError("min_coverage must be in 0..1")
    if foreground_masks is not None:
        if len(foreground_masks) != len(frames) or any(mask is None for mask in foreground_masks):
            raise ValueError("expected one foreground mask per frame")
    lookup = _palette_lookup(palette) if palette is not None else None
    key = tuple(bytes.fromhex(color(chroma_key)[1:])) if chroma_key is not None else None

    tw, th = target_size
    # For whole-pixel enlargement every target cell lies inside one source
    # pixel, so nearest-neighbour gives the exact area result.
    whole_pixels = tw % sw == 0 and th % sh == 0
    if not whole_pixels:
        columns, rows = _axis_overlaps(sw, tw), _axis_overlaps(sh, th)
    output = []
    for i, frame in enumerate(frames):
        mask = foreground_masks[i] if foreground_masks is not None else None
        image = _foreground(frame, mask, key, alpha_threshold)
        if not whole_pixels:
            image = _area_sample(image, columns, rows, min_coverage)
        elif frame.size != target_size:
            image = image.resize(target_size, Image.Resampling.NEAREST)
        if lookup is not None:
            pixels = iter_unpack("4B", image.tobytes())
            image.putdata([lookup((r, g, b)) if a else (0, 0, 0, 0) for r, g, b, a in pixels])
        output.append(image)
    return tuple(output)
