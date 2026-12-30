"""Frame selection, static-surface evidence, and level-1 playback calibration."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import reduce
from math import ceil, floor
import re

from PIL import Image, ImageChops, ImageFilter, ImageOps


def _canvas_size(frames: Sequence[Image.Image]) -> tuple[int, int]:
    if not frames:
        raise ValueError("expected at least one frame")
    size = frames[0].size
    if min(size) < 1 or any(frame.size != size for frame in frames):
        raise ValueError("frames must share a nonempty canvas")
    return size


def _mask_channel(mask: Image.Image, size: tuple[int, int]) -> Image.Image:
    if mask.size != size or mask.mode not in ("1", "L"):
        raise ValueError("expected a 1 or L mask on the same canvas")
    return mask.convert("L")


def exterior_mask(candidate: Image.Image) -> Image.Image:
    """Four-connected white pixels reachable from the edge of a binary L mask."""
    # The white ring joins every border seed; a black sentinel on either side bounds
    # each scanline. Visit whole spans rather than enqueueing every HD background pixel.
    padded = ImageOps.expand(ImageOps.expand(candidate, 1, 255), 1, 0)
    stride = padded.width
    data = bytearray(padded.tobytes())
    runs = re.compile(b"\xff+")
    stack = [stride + 1]
    while stack:
        p = stack.pop()
        if data[p] != 255:
            continue
        row = p // stride * stride
        left = data.rfind(b"\x00", row, p) + 1
        right = data.find(b"\x00", p, row + stride)
        data[left:right] = b"\x80" * (right-left)
        for offset in (-stride, stride):
            stack.extend(m.start() for m in runs.finditer(data, left+offset, right+offset))
    filled = Image.frombytes("L", padded.size, bytes(data)).crop((2, 2, candidate.width+2, candidate.height+2))
    return filled.point([0]*128 + [255] + [0]*127)


def _visible_rgba(image: Image.Image) -> Image.Image:
    rgba = image.convert("RGBA")
    invisible = rgba.getchannel("A").point([255] + [0] * 255)
    rgba.paste((0, 0, 0, 0), mask=invisible)
    return rgba


def visible_rgba_equal(left: Image.Image, right: Image.Image) -> bool:
    """Ignore hidden RGB at alpha zero. Even a one-unit change at alpha one counts."""
    return left.size == right.size and _visible_rgba(left).tobytes() == _visible_rgba(right).tobytes()


@dataclass(frozen=True)
class FrameSelection:
    requested_frames: int
    raw_count: int
    effective_indices: tuple[int, ...]
    ambiguous_endpoints: bool


def select_effective_frames(raw_frames: Sequence[Image.Image], requested_frames: int, *,
                            start_context: Image.Image | None = None,
                            end_context: Image.Image | None = None) -> FrameSelection:
    """Select raw indices before pixelization. Supply only known, extra context references.

    At most one copy per supplied edge can be removed. An in-budget hold, an
    unexplained surplus or a short return is kept as observed. If both edges
    match but there is only one spare frame, neither is identifiable as extra.
    """
    _canvas_size(raw_frames)
    if type(requested_frames) is not int or requested_frames < 1:
        raise ValueError("requested_frames must be a positive integer")
    count = len(raw_frames)
    first, stop = 0, count
    ambiguous = False
    if count > requested_frames:
        start = start_context is not None and visible_rgba_equal(raw_frames[0], start_context)
        end = end_context is not None and visible_rgba_equal(raw_frames[-1], end_context)
        ambiguous = start and end and count == requested_frames + 1
        if not ambiguous:
            first, stop = int(start), count - int(end)
    return FrameSelection(requested_frames, count, tuple(range(first, stop)), ambiguous)


def detect_static_changes(reference: Image.Image, frame: Image.Image, static_region: Image.Image) -> Image.Image:
    """Binary diagnostic mask. A changed static location can also be an occluding hand."""
    size = _canvas_size((reference, frame))
    region = _mask_channel(static_region, size).point([0] * 255 + [255])
    difference = ImageChops.difference(_visible_rgba(reference), _visible_rgba(frame))
    changed = reduce(ImageChops.lighter, difference.split()).point([0] + [255] * 255)
    return ImageChops.darker(changed, region)


def safe_static_mask(static_region: Image.Image, visibility_window: Sequence[Image.Image | None] | None, *,
                     occluder_mask: Image.Image | None = None, guard_px: int = 1) -> Image.Image:
    """Return L_t on the stage grid. Only 255 is positive evidence of surface visibility.

    Supply a consecutive window through the current frame, including at least
    one earlier observation. Missing observations authorize zero pixels. Any
    nonzero current occluder vetoes a write. The guard excludes the neighbourhood
    of uncertainty, moving parts and the unobserved exterior of the canvas.
    """
    if type(guard_px) is not int or guard_px < 0:
        raise ValueError("guard_px must be a nonnegative integer")
    size = static_region.size
    confirmed = _mask_channel(static_region, size)
    if visibility_window is None or len(visibility_window) < 2:
        return Image.new("L", size)
    for mask in visibility_window:
        if mask is None:
            return Image.new("L", size)
        confirmed = ImageChops.darker(confirmed, _mask_channel(mask, size))
    if occluder_mask is not None:
        clear = ImageOps.invert(_mask_channel(occluder_mask, size))
        confirmed = ImageChops.darker(confirmed, clear)
    confirmed = confirmed.point([0] * 255 + [255])
    if guard_px == 0:
        return confirmed
    if min(size) <= 2 * guard_px:
        return Image.new("L", size)
    padded = ImageOps.expand(confirmed, border=guard_px, fill=0)
    eroded = padded.filter(ImageFilter.MinFilter(2 * guard_px + 1))
    return eroded.crop((guard_px, guard_px, guard_px + size[0], guard_px + size[1]))


def restore_static(reference: Image.Image, frame: Image.Image, static_region: Image.Image,
                   visibility_window: Sequence[Image.Image | None] | None, *,
                   occluder_mask: Image.Image | None = None, guard_px: int = 1) -> Image.Image:
    """Create a separate repair using changed, persistently visible pixels with an opaque donor."""
    changed = detect_static_changes(reference, frame, static_region)
    donor = reference.convert("RGBA")
    supported = ImageChops.darker(_mask_channel(static_region, frame.size), donor.getchannel("A"))
    safe = safe_static_mask(supported, visibility_window, occluder_mask=occluder_mask, guard_px=guard_px)
    return Image.composite(donor, frame.convert("RGBA"), ImageChops.darker(changed, safe))


@dataclass(frozen=True)
class L1Budget:
    """Use one spatial (|dx| + |dy|) and temporal limit for all experimental arms."""
    max_shift_px: int
    max_timing_frames: int

    def __post_init__(self) -> None:
        for limit in (self.max_shift_px, self.max_timing_frames):
            if type(limit) is not int or limit < 0:
                raise ValueError("L1 limits must be nonnegative integers")


@dataclass(frozen=True)
class L1Alignment:
    frames: tuple[Image.Image, ...]
    source_indices: tuple[int, ...]
    l1_shift_xy_px: tuple[int, int]
    l1_timing_shift_frames: int


def _available_timing_shift(frames: Sequence[Image.Image], requested: int,
                            pre_pixel_frames: Sequence[Image.Image] | None) -> int:
    if pre_pixel_frames is not None:
        if len(pre_pixel_frames) != len(frames):
            raise ValueError("pre_pixel_frames must match the effective timeline")
        _canvas_size(pre_pixel_frames)
    step = 1 if requested > 0 else -1
    edge = len(frames) - 1 if requested > 0 else 0
    timing = 0
    for distance in range(1, min(abs(requested), len(frames) - 1) + 1):
        index = edge - step * distance
        if not visible_rgba_equal(frames[edge], frames[index]):
            break
        if pre_pixel_frames is not None and not visible_rgba_equal(pre_pixel_frames[edge], pre_pixel_frames[index]):
            break
        timing = step * distance
    return timing


def align_l1(frames: Sequence[Image.Image], *, budget: L1Budget, shift_xy_px: tuple[int, int] = (0, 0),
             timing_shift_frames: int = 0, pre_pixel_frames: Sequence[Image.Image] | None = None) -> L1Alignment:
    """Apply one bounded placement and playback offset, returning a separate same-length sequence.

    Positive time delays the motion. Source indices address the supplied sequence.
    Supply the corresponding pre-pixelization frames on a lossy grid; a hold
    must then be exact in both sequences. Clipping and erasing poses are rejected.
    """
    size = _canvas_size(frames)
    dx, dy = shift_xy_px
    if any(type(value) is not int for value in (dx, dy, timing_shift_frames)):
        raise ValueError("L1 offsets must be integers")
    if abs(dx) + abs(dy) > budget.max_shift_px or abs(timing_shift_frames) > budget.max_timing_frames:
        raise ValueError("L1 adjustment exceeds the shared budget")
    if _available_timing_shift(frames, timing_shift_frames, pre_pixel_frames) != timing_shift_frames:
        raise ValueError("timing shift would discard motion or the last endpoint frame")
    # Keep duration fixed by exchanging exact endpoint holds.
    count = len(frames)
    shift = timing_shift_frames
    if shift >= 0:
        indices = (0,) * shift + tuple(range(count - shift))
    else:
        indices = tuple(range(-shift, count)) + (count - 1,) * -shift
    output = []
    for i in indices:
        rgba = frames[i].convert("RGBA")
        if dx or dy:
            bbox = rgba.getchannel("A").getbbox()
            if bbox and (bbox[0] + dx < 0 or bbox[1] + dy < 0
                         or bbox[2] + dx > size[0] or bbox[3] + dy > size[1]):
                raise ValueError("translation would clip visible pixels")
            canvas = Image.new("RGBA", size)
            canvas.paste(rgba, (dx, dy))
            rgba = canvas
        output.append(rgba)
    return L1Alignment(tuple(output), indices, (dx, dy), timing_shift_frames)


def fit_l1(frames: Sequence[Image.Image], *, observed: tuple[float, float, int],
           target: tuple[float, float, int], budget: L1Budget,
           pre_pixel_frames: Sequence[Image.Image] | None = None) -> L1Alignment:
    """Fit a single observed (x, y, frame) to its declared counterpart on the shared grid.

    Among non-clipping integer translations minimize squared anchor distance,
    then total movement, then absolute vertical movement. Move the observation
    as close as possible in time using only available endpoint holds. Selecting
    corresponding visible anchors belongs to the caller. Grid cell (i, j)
    contains the half-open square [i, i+1) x [j, j+1).
    """
    width, height = _canvas_size(frames)
    for x, y, index in (observed, target):
        if (type(x) not in (int, float) or type(y) not in (int, float)
                or not (0 <= x < width and 0 <= y < height)
                or type(index) is not int or not 0 <= index < len(frames)):
            raise ValueError("L1 anchors require stage coordinates and an in-range frame index")
    observed_alpha = frames[observed[2]].convert("RGBA").getchannel("A")
    if not observed_alpha.getpixel((floor(observed[0]), floor(observed[1]))):
        raise ValueError("the observed anchor must lie on a visible pixel")
    alphas = (frame.convert("RGBA").getchannel("A") for frame in frames)
    left, top, right, bottom = reduce(ImageChops.lighter, alphas).getbbox()
    goal_x, goal_y = target[0] - observed[0], target[1] - observed[1]
    nearest_y = min((floor(goal_y), ceil(goal_y)), key=lambda dy: (abs(dy - goal_y), abs(dy)))
    best_xy = (0, 0)
    best = (goal_x ** 2 + goal_y ** 2, 0, 0)
    limit = budget.max_shift_px
    # For each admissible x the nearest admissible y minimizes spatial error.
    for dx in range(max(-left, -limit), min(width - right, limit) + 1):
        remaining = limit - abs(dx)
        low_y, high_y = max(-top, -remaining), min(height - bottom, remaining)
        dy = max(low_y, min(nearest_y, high_y))
        rank = ((dx - goal_x) ** 2 + (dy - goal_y) ** 2, abs(dx) + abs(dy), abs(dy))
        if rank < best:
            best_xy, best = (dx, dy), rank

    delta = target[2] - observed[2]
    requested = max(-budget.max_timing_frames, min(delta, budget.max_timing_frames))
    timing = _available_timing_shift(frames, requested, pre_pixel_frames)
    return align_l1(frames, budget=budget, shift_xy_px=best_xy, timing_shift_frames=timing,
                    pre_pixel_frames=pre_pixel_frames)
