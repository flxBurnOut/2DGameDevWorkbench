"""TokenHub async video, native decoding and separately registered sprite playback."""
from __future__ import annotations

import base64
import binascii
from bisect import bisect_left
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
import hashlib
from io import BytesIO
from itertools import product
import json
import math
import os
from pathlib import Path
import re
from statistics import median
import subprocess
import tempfile
from typing import Literal
from uuid import uuid4

import httpx
from PIL import Image, ImageChops, ImageFilter, ImageOps
from pydantic import Field, StrictBool, model_serializer
from pixel_prop.quantize import oklab, palette_search
from pixel_prop.recipe import color

from ...jsonio import inside
from ...credential_store import CredentialStore
from ..interaction_policy import InteractionPolicy
from ..contracts import (BackendCapabilities, BackendRequest, BackendResult, CompiledRequest,
                         Contract, FailureEvidence, FileRef, Rate, Size)
from ..conditioning import (BackgroundPlateContract, ConditioningProfile, boundary_foreground_plate,
                            build_studio_plate_contract, compose_anchor_on_plate, despill_edge_plate,
                            has_duplicate_cue, verify_native_plate_bytes)
from ..ledger import ExperimentLedger, LedgerConflict
from ..pixelize import pixelize_frames
from ..prompt_compiler import MotionProgram, phase_cue
from ..sam_bridge import _binary
from ..temporal_rd import (
    CLOCK_SCHEMA_VERSION,
    RationalClock,
    clock_sidecar_path,
    load_clock_sidecar,
    publish_clock_sidecar,
)
from . import (_RecordedBackend, _ResponseTooLarge, _blob, _compiled, _cost, _endpoints, _http,
               _job_id, _json_response, _publish, _upload_bytes)
from .base import PollResult, SubmissionRejected
from .tokenhub_image import _encoded_image, _media_url


_MOCK_JOBS = "https://coip-video.invalid/jobs"
_MAX_BYTES = 96 << 20
_MAX_PIXELS = 16_777_216
_TOTAL_PIXELS = 128_000_000
VIDU = "vidu-video-q3-turbo"
_VIDU_API = "https://tokenhub.tencentmaas.com/v1/wand/vidu"
VideoModel = Literal["vidu-video-q3-turbo"]
RGB = tuple[int, int, int]
Palette = Literal["source"] | tuple[str, ...] | None


class VideoFrames(Contract):
    source: FileRef
    width: Size
    height: Size
    fps: Rate  # stream rate; pts_seconds retains individual presentation times
    frames: tuple[FileRef, ...]
    pts_seconds: tuple[float, ...]


class _Clip(Contract):
    source: FileRef
    cost_usd: float | None


# The same linear-sRGB -> LMS and cube-root LMS -> OKLab matrices as pixel_prop.quantize.oklab.
# LMS is monotone in all three sRGB coordinates. Its corner extrema therefore bound a whole
# RGB cell, including when an OKLab output coefficient is negative.
_LMS = ((.4122214708,.5363325363,.0514459929), (.2119034982,.6806995451,.1073969566),
        (.0883024619,.2817188376,.6299787005))
_LAB = ((.2104542553,.793617785,-.0040720468), (1.9779984951,-2.428592205,.4505937099),
        (.0259040371,.7827717662,-.808675766))
_LINEAR = tuple(v/255/12.92 if v/255 <= .04045 else ((v/255+.055)/1.055)**2.4 for v in range(256))


@lru_cache(maxsize=16)
def _contrast_key(palette: tuple[RGB, ...]) -> RGB:
    """Maximize nearest-swatch OKLab distance over the entire byte sRGB cube, with deterministic ties."""
    if not palette:
        raise ValueError("no visible colours in the supplied reference images")
    labs = [oklab(rgb) for rgb in palette]
    nearest = palette_search(labs)
    def sample(rgb):
        lab = oklab(rgb)
        witness = labs[nearest(lab)]
        return math.dist(lab, witness), witness
    best, winner = max((sample(rgb)[0], rgb) for rgb in product((0,64,128,192,255), repeat=3))

    @lru_cache(maxsize=8192)
    def lms(rgb):
        linear = tuple(_LINEAR[v] for v in rgb)
        return tuple(sum(a*b for a,b in zip(row,linear))**(1/3) for row in _LMS)

    def search(lo, hi):
        nonlocal best, winner
        mid = tuple((a+b)//2 for a,b in zip(lo,hi))
        distance, witness = sample(mid)
        if (distance, mid) > (best, winner):
            best, winner = distance, mid
        if lo == hi:
            return
        # The nearest-swatch distance anywhere here is at most its distance to this
        # one witness. Prune only if even that upper bound cannot beat the incumbent.
        low, high = lms(lo), lms(hi)
        sq = 0.
        for coeff, point in zip(_LAB, witness):
            lower = sum(k*(a if k>=0 else b) for k,a,b in zip(coeff,low,high))
            upper = sum(k*(b if k>=0 else a) for k,a,b in zip(coeff,low,high))
            sq += max(abs(lower-point), abs(upper-point))**2
        if sq + 1e-14 < best*best:
            return
        axis = max(range(3), key=lambda i: hi[i]-lo[i])
        left, right = list(hi), list(lo)
        left[axis], right[axis] = mid[axis], mid[axis]+1
        search(lo, tuple(left))
        search(tuple(right), hi)
    search((0,0,0), (255,255,255))
    return winner


@dataclass(frozen=True)
class SpriteMatte:
    background: RGB
    scale: int
    source_size: tuple[int, int]
    source_palette: tuple[RGB, ...]
    tolerance: int


def _visible_colors(image: Image.Image) -> set[RGB]:
    return {rgba[:3] for _, rgba in image.convert("RGBA").getcolors(image.width * image.height) if rgba[3]}


def _palette_gap(rgb: RGB, palette: Collection[RGB]) -> int:
    # Same L-infinity RGB metric as the inclusive per-channel flood tolerance.
    return min(max(abs(x - y) for x, y in zip(rgb, swatch)) for swatch in palette)


def sprite_matte(images: Sequence[Image.Image], *, min_short_side: int = 512, key_tolerance: int = 40) -> SpriteMatte:
    """One palette, integer scale and compression tolerance shared by all supplied anchors."""
    if type(min_short_side) is not int or min_short_side < 1 or type(key_tolerance) is not int or not 0 <= key_tolerance <= 255:
        raise ValueError("expected a positive upload size and a byte RGB key tolerance")
    if not images or any(im.size != images[0].size for im in images):
        raise ValueError("video anchors must share the same native canvas")
    w,h = images[0].size
    if min(w,h) < 1:
        raise ValueError("empty video canvas")
    scale = max(1, (min_short_side + min(w,h)-1)//min(w,h))
    if w*h*scale**2 > _MAX_PIXELS:
        raise ValueError("video anchor exceeds the upload pixel budget")
    colours = tuple(sorted(set().union(*(_visible_colors(im) for im in images))))
    background = _contrast_key(colours)
    separation = _palette_gap(background, colours)
    if not separation:
        raise ValueError("no distinct background colour exists in the input gamut")
    return SpriteMatte(background, scale, (w,h), colours, min(key_tolerance, separation//2))


def opaque_anchor(image: Image.Image, matte: SpriteMatte) -> Image.Image:
    if image.size != matte.source_size:
        raise ValueError("anchor canvas differs from the registered matte")
    rgba = image.convert("RGBA")
    out = Image.new("RGB", rgba.size, matte.background)
    out.paste(rgba.convert("RGB"), mask=rgba.getchannel("A"))
    return out.resize(tuple(v*matte.scale for v in out.size), Image.Resampling.NEAREST)


def _exterior(candidate: Image.Image) -> Image.Image:
    """Only the four-connected component reachable from outside a binary image."""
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


def boundary_foreground(frame: Image.Image, background: RGB, tolerance: int) -> Image.Image:
    """4-connected exterior key, using inclusive maximum per-channel sRGB error on decoded pixels."""
    if type(tolerance) is not int or not 0 <= tolerance <= 255:
        raise ValueError("invalid RGB key tolerance")
    rgba = frame.convert("RGBA")
    delta = ImageChops.difference(rgba.convert("RGB"), Image.new("RGB", frame.size, background))
    r,g,b = delta.split()
    close = ImageChops.lighter(r, ImageChops.lighter(g,b)).point([255]*(tolerance+1) + [0]*(255-tolerance))
    close = ImageChops.lighter(close, rgba.getchannel("A").point([255]+[0]*255))
    # Unreached key-colour islands enclosed by the sprite retain foreground ownership.
    return ImageOps.invert(_exterior(close))


def resample_indices(pts_seconds: Sequence[float], count: int) -> tuple[int, ...]:
    """Nearest presentation time on an inclusive uniform grid. Ties choose the earlier native frame."""
    if type(count) is not int or count < 1 or not pts_seconds or not all(map(math.isfinite, pts_seconds)):
        raise ValueError("expected at least one finite timestamp and a positive target count")
    pts = [Fraction(str(v)) for v in pts_seconds]
    if any(b<=a for a,b in zip(pts,pts[1:])):
        raise ValueError("presentation timestamps must strictly increase")
    step = (pts[-1]-pts[0])/max(count-1,1)
    indices = []
    for i in range(count):
        t = pts[0]+i*step
        j = bisect_left(pts,t)
        indices.append(j-1 if j and t-pts[j-1] <= pts[j]-t else j)
    return tuple(indices)


class SpritePostprocess(Contract):
    """Local derivation settings. Sensitivities are fractions of visible sprite area and byte RGB units."""
    adaptive_key: StrictBool = False
    despill: float = Field(default=0, ge=0, le=1, strict=True)
    sampling: Literal["uniform", "active"] = "uniform"
    motion_fraction: float = Field(default=.015, gt=0, le=1, strict=True)
    motion_color_delta: int = Field(default=20, ge=0, le=255, strict=True)
    minimum_hold_steps: int = Field(default=3, ge=1, strict=True)


class FrameKey(Contract):
    border_rgb: RGB | None
    palette_gap: int | None
    safe_tolerance: int
    border_support: float
    status: Literal["separated", "low_separation", "border_disagreement", "transparent_border"]
    mask_source: Literal["fixed", "border", "original_alpha", "sam", "unavailable"]


class SpriteDerivation(Contract):
    version: Literal[1] = 1
    options: SpritePostprocess
    reference_images: tuple[FileRef, ...]
    frame_keys: tuple[FrameKey, ...]  # Always indexed by the untrimmed native timeline.
    sam_recommended_indices: tuple[int, ...]
    native_span: tuple[int, int]  # Half-open. Slot zero still uses original native frame zero.
    selection: Literal["uniform", "trimmed", "static", "gradual_motion", "no_stable_ends", "foreground_unobservable"]
    motion_from_previous: tuple[float | None, ...]  # First or unobservable transitions have no score.


def _observe_key(frame: Image.Image, palette: set[RGB], tolerance: int, *, masked: bool,
                 adaptive: bool) -> FrameKey:
    # Equal weight to all four sides, even on a panorama. Sample actual visible colours;
    # if the coordinate-wise median falls between clusters, the support test catches it.
    w, h = frame.size
    count = min(96, max(w, h))
    pixels = frame.load()
    samples = []
    for i in range(count):
        x = (2*i + 1)*w // (2*count)
        y = (2*i + 1)*h // (2*count)
        samples.extend((pixels[x, 0], pixels[x, h-1], pixels[0, y], pixels[w-1, y]))
    visible = [p[:3] for p in samples if p[3] >= 128]
    rgb, gap, safe, support = None, None, 0, 0.
    if len(visible) * 2 <= len(samples):
        status = "transparent_border"
    else:
        center = tuple(median(channel) for channel in zip(*visible))
        rgb = min(visible, key=lambda p: sum((v-c)**2 for v,c in zip(p,center)))
        gap = _palette_gap(rgb, palette)
        safe = min(tolerance, gap // 2)
        support = sum(max(abs(x-y) for x,y in zip(p,rgb)) <= safe for p in visible) / len(visible)
        # A codec-sized colour error could erase real material connected to the exterior.
        # With insufficient separation even an exact flood is unsafe. Keep native ownership.
        if gap <= max(8, tolerance):
            status = "low_separation"
        elif support <= .5:
            status = "border_disagreement"
        else:
            status = "separated"
    source = "sam" if masked else "fixed"
    if adaptive and not masked:
        source = "border" if status == "separated" else "original_alpha"
    return FrameKey(border_rgb=rgb, palette_gap=gap, safe_tolerance=safe, border_support=support,
                    status=status, mask_source=source)


def _despill_edge(frame: Image.Image, mask: Image.Image, background: RGB, palette: set[RGB],
                  strength: float) -> Image.Image:
    """Undo only a witnessed mixture toward the backdrop, on the exterior-facing native rim."""
    owned = ImageChops.multiply(frame.getchannel("A"), mask).point([0]*128 + [255]*128)
    outside = _exterior(ImageOps.invert(owned))
    rim = ImageChops.darker(owned, outside.filter(ImageFilter.MaxFilter(3)))
    inside = ImageChops.subtract(owned, rim).load()
    source = frame.load()
    corrected = frame.copy()
    dest = corrected.load()
    w, h = frame.size
    edge = rim.tobytes()
    at = edge.find(b"\xff")
    while at >= 0:
        x, y = at % w, at // w
        at = edge.find(b"\xff", at + 1)
        rgb = source[x, y][:3]
        if rgb in palette:
            continue
        # Select an *observed* inward colour, never one propagated from a corrected rim
        # pixel. Thin features with no inward witness, and unrelated edge hues, stay intact.
        best = None
        for yy in range(max(0, y-1), min(h, y+2)):
            for xx in range(max(0, x-1), min(w, x+2)):
                if not inside[xx, yy]:
                    continue
                witness = source[xx, yy][:3]
                line = tuple(b-f for b,f in zip(background,witness))
                shift = tuple(c-f for c,f in zip(rgb,witness))
                length = sum(v*v for v in line)
                dot = sum(v*d for v,d in zip(line,shift))
                if not 0 < dot < length:
                    continue
                fraction = dot / length
                error = sum((d-fraction*v)**2 for d,v in zip(shift,line))
                if error > .0625 * sum(d*d for d in shift):
                    continue
                candidate = (error, fraction, line)
                if best is None or candidate < best:
                    best = candidate
        if best is not None:
            _, fraction, line = best
            value = tuple(max(0, min(255, round(c-strength*fraction*v))) for c,v in zip(rgb,line))
            dest[x, y] = (*value, source[x, y][3])
    return corrected


def _motion_view(frame: Image.Image, mask: Image.Image, size: tuple[int,int], key: FrameKey, colors: set[RGB]):
    # Premultiplied area resampling prevents hidden/background RGB from entering the signature.
    rgba = frame.copy()
    rgba.putalpha(ImageChops.multiply(frame.getchannel("A"), mask))
    small = rgba.resize(size, Image.Resampling.BOX)
    visible = small.getchannel("A").point([0]*128 + [255]*128)
    if key.status == "separated":
        # A static silhouette can still contain antialiased mixtures of a flashing
        # background. Remove witnessed rim spill in the analysis copy independently
        # of whether the caller wants colour correction in the delivered sprite.
        small = _despill_edge(small, visible, key.border_rgb, colors, 1.)
    return small.convert("RGB"), visible


def _motion_difference(a, b, delta: int) -> float:
    rgb_a, mask_a = a
    rgb_b, mask_b = b
    union_area = ImageChops.lighter(mask_a, mask_b).histogram()[255]
    if not union_area:
        return 0.
    xor = ImageChops.difference(mask_a, mask_b)
    common = ImageChops.darker(mask_a, mask_b)
    r, g, blue = ImageChops.difference(rgb_a, rgb_b).split()
    # Count silhouette changes once. Within common material, a small residual above
    # codec noise contributes proportionally, not as much as a completely different pixel.
    contrast = ImageChops.lighter(r, ImageChops.lighter(g, blue))
    weights = contrast.point([0 if d <= delta else round(255*(d-delta)/(255-delta)) for d in range(256)])
    histogram = ImageChops.darker(common, weights).histogram()
    changed_area = xor.histogram()[255] + sum(level*n for level, n in enumerate(histogram)) / 255
    return changed_area / union_area


def _active_span(previous, from_first, from_last, options: SpritePostprocess):
    """Trim only supported boundary plateaus; keep all interior holds and separate motion bursts."""
    n = len(previous)
    full = (0, n)
    if any(v is None for v in from_first) or any(v is None for v in from_last):
        return full, "foreground_unobservable"
    quiet = options.motion_fraction
    if not any(v > quiet for v in previous[1:]):
        return full, "static" if max(from_first) <= quiet else "gradual_motion"
    start, end = 0, n-1
    while start < n-1 and max(previous[start+1], from_first[start+1]) <= quiet:
        start += 1
    while end > 0 and max(previous[end], from_last[end-1]) <= quiet:
        end -= 1
    if start < options.minimum_hold_steps:
        start = 0
    if n-1-end < options.minimum_hold_steps:
        end = n-1
    if start >= end or (start, end+1) == full:
        return full, "no_stable_ends"
    return (start, end+1), "trimmed"


class SpriteVideo(Contract):
    """Delivery copy on the event clock; all frames trace back to an unchanged native decode."""
    native_manifest: FileRef
    width: Size
    height: Size
    fps: Rate
    span: tuple[int, int]
    frames: tuple[FileRef, ...]
    source_indices: tuple[int, ...]
    background: RGB
    key_tolerance: int
    palette: tuple[str, ...] | None
    foreground_masks: tuple[FileRef | None, ...] | None
    processing: SpriteDerivation | None = None
    plate_contract_sha256: str | None = None
    plate_low_confidence_indices: tuple[int, ...] | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if self.processing is None:
            data.pop("processing", None)  # Preserve the original manifest bytes and fingerprints.
        if self.plate_contract_sha256 is None:
            data.pop("plate_contract_sha256", None)
        if self.plate_low_confidence_indices is None:
            data.pop("plate_low_confidence_indices", None)
        return data


def _png(image: Image.Image) -> bytes:
    out = BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def pixelize_video(root: Path, native_manifest: FileRef, *, grid: tuple[int,int], span: tuple[int,int],
                   fps: float, background: RGB, key_tolerance: int, palette: Sequence[str] | None = None,
                   foreground_masks: Sequence[FileRef | None] | None = None,
                   postprocess: SpritePostprocess | None = None,
                   reference_images: Sequence[FileRef] = (), output_root: Path | None = None,
                   mask_root: Path | None = None,
                   plate_contract: BackgroundPlateContract | None = None,
                   native_plate: Image.Image | None = None) -> SpriteVideo:
    """Derive a local copy. Masks index native PTS slots; references are the original upload anchors.

    Adaptive separation uses visible anchor colours independently of the output palette. Request
    palette="source" to also lock delivery colours. Without new options the v1 result is byte-identical.
    """
    native = VideoFrames.model_validate_json(native_manifest.read_bytes(root))
    native.source.verify(root)
    if plate_contract is not None:
        plate_contract = BackgroundPlateContract.model_validate(plate_contract)
        if native_plate is None or native_plate.size != plate_contract.native_size:
            raise ValueError("plate-aware pixelization requires a verified native_plate matching plate_contract")
    start,stop = span
    if type(start) is not int or type(stop) is not int or not 0 <= start < stop or not math.isfinite(fps) or fps <= 0:
        raise ValueError("invalid sprite playback clock")
    if len(background)!=3 or any(type(c) is not int or not 0<=c<=255 for c in background):
        raise ValueError("expected a byte RGB background")
    if type(key_tolerance) is not int or not 0 <= key_tolerance <= 255:
        raise ValueError("invalid RGB key tolerance")
    if len(native.frames) != len(native.pts_seconds):
        raise ValueError("native frame and timestamp counts differ")
    if foreground_masks is not None and len(foreground_masks) != len(native.frames):
        raise ValueError("one mask slot per original video timestamp is required")
    native_size = (native.width, native.height)
    if (len(grid) != 2 or any(type(v) is not int or v < 1 for v in grid)
            or math.prod(grid) > _MAX_PIXELS):
        raise ValueError("invalid sprite delivery grid")
    indices = resample_indices(native.pts_seconds, stop-start)
    options = SpritePostprocess.model_validate(postprocess) if postprocess is not None else SpritePostprocess()
    enhanced = options.adaptive_key or options.despill > 0 or options.sampling == "active"
    colors = set()
    refs = tuple(dict.fromkeys(reference_images))
    if enhanced or palette == "source" or (plate_contract is not None and refs):
        for ref in refs:
            with Image.open(BytesIO(ref.read_bytes(root))) as anchor:
                if anchor.width * anchor.height > _MAX_PIXELS or getattr(anchor, "n_frames", 1) != 1:
                    raise ValueError("expected a bounded single reference image")
                colors.update(_visible_colors(anchor))
        if (enhanced or palette == "source") and not colors:
            raise ValueError("visible source reference colours are required for sprite postprocessing")
    if palette == "source":
        palette = tuple("#%02x%02x%02x" % c for c in sorted(colors))

    def read_mask(ref: FileRef) -> Image.Image:
        with Image.open(BytesIO(ref.read_bytes(mask_root or root))) as source:
            return _binary(source, native_size)

    def read_frame(i: int) -> Image.Image:
        with Image.open(BytesIO(native.frames[i].read_bytes(root))) as decoded:
            if decoded.size != native_size:
                raise ValueError("decoded frame differs from the registered native grid")
            return decoded.convert("RGBA")

    plate_cache = {}

    def plate_key(i: int, frame: Image.Image):
        res = plate_cache.get(i)
        if res is None:
            res = boundary_foreground_plate(
                frame, plate_contract, native_plate, foreground_palette=colors or None
            )
            plate_cache[i] = res
        return res

    plate_low_conf: list[int] = []

    def ownership(i, frame, method, key):
        if method == "sam":
            mask = read_mask(foreground_masks[i])
            if plate_contract is not None and mask.getextrema() != (0, 255):
                raise ValueError(f"invalid studio foreground mask at native frame {i}")
            return mask
        if method == "original_alpha" and plate_contract is None:
            # Leave existing alpha intact when pixelize_frames multiplies it by this mask.
            return frame.getchannel("A").point([0] + [255]*255)
        if plate_contract is not None:
            pres = plate_key(i, frame)
            if not pres.sufficient_confidence:
                if i not in plate_low_conf:
                    plate_low_conf.append(i)
                # Retain the native evidence for reconstruction. A transparent diagnostic
                # placeholder is never eligible for sprite export without a validated matte.
                return Image.new("L", frame.size)
            return pres.foreground_mask
        if method == "border":
            return boundary_foreground(frame, key.border_rgb, key.safe_tolerance)
        return boundary_foreground(frame, background, key_tolerance)

    processing = None
    if enhanced:
        active = options.sampling == "active"
        scale = min(1., 128 / max(grid))
        view_size = tuple(min(limit, max(1, round(v*scale))) for v, limit in zip(grid, native_size))

        def observe(i):
            frame = read_frame(i)
            masked = foreground_masks is not None and foreground_masks[i] is not None
            if plate_contract is not None:
                pres = plate_key(i, frame)
                gap = _palette_gap(pres.wall_rgb, colors) if colors else 255
                status = "separated" if pres.sufficient_confidence else (
                    "low_separation" if pres.status == "excessive_drift" else "border_disagreement"
                )
                source = "sam" if masked else ("border" if options.adaptive_key else "fixed")
                if not masked and not pres.sufficient_confidence:
                    source = "unavailable"
                key = FrameKey(
                    border_rgb=pres.wall_rgb,
                    palette_gap=gap,
                    safe_tolerance=plate_contract.keying.wall_tolerance,
                    border_support=pres.border_support,
                    status=status,
                    mask_source=source,
                )
            else:
                key = _observe_key(frame, colors, key_tolerance, masked=masked, adaptive=options.adaptive_key)
            view = None
            if active and (masked or key.status in ("separated", "transparent_border")):
                method = "sam" if masked else ("border" if key.status == "separated" else "original_alpha")
                view = _motion_view(frame, ownership(i, frame, method, key), view_size, key, colors)
            return key, view

        def difference(a, b):
            return None if a is None or b is None else _motion_difference(a, b, options.motion_color_delta)

        end_index = len(native.frames) - 1
        final = observe(end_index) if active else None
        first_view = previous_view = None
        keys, movement, from_first, from_last = [], [], [], []
        for i in range(len(native.frames)):
            key, view = final if active and i == end_index else observe(i)
            keys.append(key)
            if active:
                if i == 0:
                    first_view = view
                movement.append(difference(previous_view, view))
                from_first.append(difference(first_view, view))
                from_last.append(difference(view, final[1]))
                previous_view = view
        bounds, selection = (0, len(native.frames)), "uniform"
        if active:
            bounds, selection = _active_span(movement, from_first, from_last, options)
            lo, hi = bounds
            offsets = resample_indices(native.pts_seconds[lo:hi], stop-start)
            # Keep the actual first PNG even when its long leading hold is skipped.
            indices = (0, *(lo + j for j in offsets[1:]))
        needs_mask = tuple(i for i, key in enumerate(keys) if key.mask_source != "sam"
                           and key.status in ("low_separation", "border_disagreement"))
        processing = SpriteDerivation(options=options, reference_images=refs, frame_keys=keys,
                                      sam_recommended_indices=needs_mask, native_span=bounds,
                                      selection=selection, motion_from_previous=movement)

    if foreground_masks is not None and options.sampling != "active":
        # The manifest records every supplied mask, including timestamps skipped in delivery.
        for i in set(range(len(native.frames))).difference(indices):
            if foreground_masks[i] is not None:
                read_mask(foreground_masks[i])
    rendered = {}
    for i in dict.fromkeys(indices):
        frame = read_frame(i)
        key = processing.frame_keys[i] if processing else None
        method = key.mask_source if key else ("sam" if foreground_masks is not None and foreground_masks[i] else "fixed")
        mask = ownership(i, frame, method, key)
        if key is not None and options.despill and key.status == "separated":
            if plate_contract is not None:
                frame = despill_edge_plate(frame, mask, plate_key(i, frame).effective_plate_rgb, colors, options.despill)
            else:
                frame = _despill_edge(frame, mask, key.border_rgb, colors, options.despill)
        sprite, = pixelize_frames((frame,), grid, foreground_masks=(mask,), palette=palette)
        rendered[i] = _blob(output_root or root, _png(sprite), "png")
    return SpriteVideo(native_manifest=native_manifest, width=grid[0], height=grid[1], fps=fps, span=span,
                       frames=tuple(rendered[i] for i in indices), source_indices=indices, background=background,
                       key_tolerance=key_tolerance, palette=tuple(palette) if palette is not None else None,
                       foreground_masks=tuple(foreground_masks) if foreground_masks is not None else None,
                       processing=processing,
                       plate_contract_sha256=plate_contract.fingerprint() if plate_contract is not None else None,
                       plate_low_confidence_indices=(
                           tuple(sorted(plate_low_conf)) if plate_contract is not None and plate_low_conf else None
                       ))


def _run(args: list[str], folder: Path) -> bytes:
    try:
        result = subprocess.run(args, cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, timeout=90,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("local ffmpeg/ffprobe unavailable or timed out") from exc
    if result.returncode:
        raise ValueError("local video decoder rejected the clip")
    return result.stdout


def extract_video_frames(root: Path, source: FileRef, *, max_frames: int = 600,
                         ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                         max_total_pixels: int = _TOTAL_PIXELS,
                         strict_clock: bool = False) -> VideoFrames:
    """Extract native presentation-order frames to verified PNGs without scaling or fps conversion."""
    if any(type(n) is not int or n < 1 for n in (max_frames, max_total_pixels)):
        raise ValueError("frame and pixel budgets must be positive integers")
    if inside(root, root / source.path).stat().st_size > _MAX_BYTES:
        raise ValueError("clip exceeds the byte limit")
    data = source.read_bytes(root)
    if len(data) > _MAX_BYTES:
        raise ValueError("clip exceeds the byte limit")
    if data[4:8] == b"ftyp":
        demux = ["-f", "mov", "-enable_drefs", "0"]
    elif data.startswith(b"\x1a\x45\xdf\xa3"):
        demux = ["-f", "matroska"]
    else:
        raise ValueError("expected a self-contained MP4, MOV, WebM or Matroska clip")
    with tempfile.TemporaryDirectory(dir=root, prefix=".frames-") as tmp:
        folder = Path(tmp)
        (folder / "clip").write_bytes(data)  # decode precisely the bytes verified by FileRef
        input_args = ["-protocol_whitelist", "file", *demux, "-max_pixels", str(_MAX_PIXELS), "-i", "clip"]
        probe = [ffprobe, "-v", "error", "-select_streams", "v:0", "-of", "json"]
        metadata = json.loads(_run([*probe, "-show_entries",
                                    "stream=width,height,avg_frame_rate,r_frame_rate,time_base,start_pts,duration_ts,duration",
                                    *input_args], folder))
        if not metadata.get("streams"):
            raise ValueError("clip has no video stream")
        stream = metadata["streams"][0]
        width, height = stream["width"], stream["height"]
        if min(width, height) < 1 or width * height > _MAX_PIXELS:
            raise ValueError("video canvas exceeds decode limits")
        limit = min(max_frames, max_total_pixels // (width * height))
        _run([ffmpeg, "-nostdin", "-v", "error", "-noautorotate", *input_args, "-map", "0:v:0", "-an", "-sn",
              "-dn", "-noautoscale", "-fps_mode", "passthrough", "-frames:v", str(limit + 1), "-threads", "1",
              "-c:v", "png", "-pix_fmt", "rgba", "%08d.png"], folder)
        files = sorted(folder.glob("*.png"))
        if not 0 < len(files) <= limit:
            raise ValueError("empty video or frame/pixel budget exceeded")
        timing = json.loads(_run([*probe, "-show_frames", "-show_entries",
                                  "frame=width,height,best_effort_timestamp_time,pts,best_effort_timestamp,duration,pkt_duration",
                                  *input_args], folder))
        try:
            times = tuple(float(f["best_effort_timestamp_time"]) for f in timing["frames"])
            rate = stream["avg_frame_rate"]
            fps = float(Fraction(stream["r_frame_rate"] if rate in ("0/0", "0") else rate))
        except (ValueError, KeyError, ZeroDivisionError):
            raise ValueError("unusable video timestamps or frame rate") from None
        if (fps <= 0 or len(times) != len(files) or not all(map(math.isfinite, times))
                or any(right <= left for left, right in zip(times, times[1:]))):
            raise ValueError("video timing does not describe the extracted sequence")
        if any((f["width"], f["height"]) != (width, height) for f in timing["frames"]):
            raise ValueError("source canvas changed within the clip")
        frames = []
        for file in files:
            with Image.open(file) as image:
                if image.size != (width, height) or image.mode != "RGBA":
                    raise ValueError("decoded canvas changed within the clip")
                image.verify()
            frames.append(_blob(root, file.read_bytes(), "png"))
        # Publish independent source-digest rational clock sidecar without breaking legacy MKV ms-rounded
        # extraction (CR-H4). Strict Route A extraction (`strict_clock=True`) and RD delivery (`extract_video_clock`)
        # never swallow clock ValueError and never fabricate float-us clocks.
        if "time_base" in stream:
            if strict_clock:
                rational_clock = RationalClock.from_ffprobe(
                    stream,
                    timing["frames"],
                    allow_cfr_inference=False,
                    allow_vfr=False,
                )
                publish_clock_sidecar(root, source.sha256, rational_clock)
            else:
                try:
                    rational_clock = RationalClock.from_ffprobe(
                        stream,
                        timing["frames"],
                        allow_cfr_inference=True,
                        allow_vfr=False,
                    )
                except ValueError:
                    rational_clock = None
                if rational_clock is not None:
                    publish_clock_sidecar(root, source.sha256, rational_clock)
        elif strict_clock:
            raise ValueError("strict clock extraction requires stream time_base")
    return VideoFrames(source=source, width=width, height=height, fps=fps, frames=frames, pts_seconds=times)


def extract_video_clock(
    root: Path,
    source: FileRef,
    *,
    ffprobe: str = "ffprobe",
    allow_cfr_inference: bool = False,
    allow_vfr: bool = False,
    publish: bool = True,
) -> RationalClock:
    """Strictly probe and optionally publish the versioned rational clock sidecar for `source`."""
    if inside(root, root / source.path).stat().st_size > _MAX_BYTES:
        raise ValueError("clip exceeds the byte limit")
    data = source.read_bytes(root)
    if len(data) > _MAX_BYTES:
        raise ValueError("clip exceeds the byte limit")
    if data[4:8] == b"ftyp":
        demux = ["-f", "mov", "-enable_drefs", "0"]
    elif data.startswith(b"\x1a\x45\xdf\xa3"):
        demux = ["-f", "matroska"]
    else:
        raise ValueError("expected a self-contained MP4, MOV, WebM or Matroska clip")
    with tempfile.TemporaryDirectory(dir=root, prefix=".clock-") as tmp:
        folder = Path(tmp)
        (folder / "clip").write_bytes(data)
        input_args = ["-protocol_whitelist", "file", *demux, "-max_pixels", str(_MAX_PIXELS), "-i", "clip"]
        probe = [ffprobe, "-v", "error", "-select_streams", "v:0", "-of", "json"]
        metadata = json.loads(_run([*probe, "-show_entries",
                                    "stream=width,height,avg_frame_rate,r_frame_rate,time_base,start_pts,duration_ts,duration",
                                    *input_args], folder))
        if not metadata.get("streams"):
            raise ValueError("clip has no video stream")
        stream = metadata["streams"][0]
        timing = json.loads(_run([*probe, "-show_frames", "-show_entries",
                                  "frame=pts,best_effort_timestamp,duration,pkt_duration",
                                  *input_args], folder))
        clock = RationalClock.from_ffprobe(
            stream, timing.get("frames", ()),
            allow_cfr_inference=allow_cfr_inference,
            allow_vfr=allow_vfr,
        )
    if publish:
        publish_clock_sidecar(root, source.sha256, clock)
    return clock


def load_video_clock(
    root: Path,
    video_digest: str,
    *,
    expected_frame_count: int | None = None,
    schema_version: int = CLOCK_SCHEMA_VERSION,
) -> RationalClock | None:
    """Load and validate an existing versioned rational clock sidecar, or return None if absent."""
    rel = clock_sidecar_path(video_digest, schema_version)
    target = inside(root, root / rel)
    if not target.is_file():
        return None
    return load_clock_sidecar(
        target.read_bytes(),
        video_digest,
        expected_frame_count=expected_frame_count,
        expected_schema_version=schema_version,
    )


def _json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",",":"), sort_keys=True, allow_nan=False).encode()


def read_vidu_response(root: Path, receipt: FileRef) -> bytes:
    """Read the exact API response payload locally; signed media locators remain in protected storage."""
    record = json.loads(receipt.read_bytes(root))
    vault = CredentialStore(receipt.verify(root).parent / "protected")
    encoded = vault.get("response_b64")
    if encoded is None and record["bytes"]:
        raise ValueError("protected Vidu response is unavailable")
    raw = base64.b64decode(encoded or "", validate=True)
    if len(raw) != record["bytes"] or hashlib.sha256(raw).hexdigest() != record["body_sha256"]:
        raise LedgerConflict("Vidu wire response differs from its receipt")
    return raw


def _task(reply: dict) -> dict:
    # The flat Vidu object and a TokenHub data envelope are exercised offline.
    # Which envelope, ID type and billing fields this endpoint actually emits still require a live receipt.
    obj = reply.get("data", reply)
    if not isinstance(obj, dict):
        raise ValueError("expected a Vidu task object")
    return obj


def _task_id(value) -> str:
    return _job_id(str(value) if type(value) is int and value >= 0 else value)


def _vidu_cost(reply: dict) -> float | None:
    cost = _cost(reply)
    return _cost(_task(reply)) if cost is None else cost


def _video_url(task: dict) -> str:
    creations = task.get("creations")
    first = creations[0] if isinstance(creations,list) and creations else None
    urls = [u for u in (task.get("video_url"), first.get("url") if isinstance(first,dict) else None) if u is not None]
    if not urls or not isinstance(urls[0], str):
        raise ValueError("successful Vidu task lacks a video locator")
    return urls[0]


class TokenHubVideoBackend(_RecordedBackend):
    """Explicit Vidu model selection; the original mock-wire profile retains its identity and behaviour."""
    def __init__(self, root: Path, *, transport: httpx.BaseTransport | None = None,
                 download_hosts: tuple[str, ...] = (), model: VideoModel | None = None,
                 duration: int = 2, resolution: Literal["540p","720p","1080p"] = "540p", audio: bool = False,
                 span: tuple[int,int] | None = None, motion_program: MotionProgram | None = None,
                 min_short_side: int = 512, key_tolerance: int = 40, palette: Palette = None,
                 max_in_flight: int | None = None, api_key: str | None = None, literal_prompt: str | None = None,
                 conditioning: ConditioningProfile | None = None, ground_y: int | None = None,
                 interaction: InteractionPolicy | None = None):
        super().__init__(root)
        if model not in (None, VIDU):
            raise ValueError("unsupported TokenHub video model")
        if model is None and transport is not None and not isinstance(transport, httpx.MockTransport):
            raise ValueError("Track C video requires an in-memory MockTransport")
        if type(duration) is not int or not 1 <= duration <= 16:
            raise ValueError("Vidu duration must be an integer in 1..16 seconds")
        if resolution not in ("540p","720p","1080p") or type(audio) is not bool:
            raise ValueError("invalid Vidu resolution or audio option")
        if span is not None and (len(span)!=2 or any(type(v) is not int for v in span) or not 0<=span[0]<span[1]):
            raise ValueError("invalid half-open Vidu span")
        if type(min_short_side) is not int or min_short_side < 1 or type(key_tolerance) is not int or not 0<=key_tolerance<=255:
            raise ValueError("invalid sprite upload size or key tolerance")
        if max_in_flight is not None and (type(max_in_flight) is not int or max_in_flight<1):
            raise ValueError("max_in_flight must be a positive integer")
        if palette is not None and palette != "source":
            if isinstance(palette, str) or not palette:
                raise ValueError("expected source or a nonempty RGB palette")
            palette = tuple(color(v) for v in palette)
        if model is None and (duration!=2 or resolution!="540p" or audio or span is not None or motion_program is not None
                              or min_short_side!=512 or key_tolerance!=40 or palette is not None or max_in_flight is not None
                              or api_key is not None or literal_prompt is not None
                              or conditioning is not None or ground_y is not None):
            raise ValueError("select the Vidu model to configure its video options")
        if literal_prompt is not None and (not literal_prompt.strip() or motion_program is not None):
            raise ValueError("a literal Vidu prompt must be nonempty and independent of a compiled motion program")
        if ground_y is not None and conditioning is None:
            raise ValueError("ground_y requires an explicit Route A research conditioning profile")
        if conditioning is not None:
            conditioning = ConditioningProfile.model_validate(conditioning)
            if not isinstance(transport, httpx.MockTransport):
                raise ValueError("Route A research conditioning is restricted to offline mock/fixture transports")
            if ground_y is not None and (type(ground_y) is not int or ground_y < 0):
                raise ValueError("ground_y must be a nonnegative integer")
        self.interaction = interaction
        self.literal_prompt = literal_prompt
        self.conditioning = conditioning
        self.ground_y = ground_y
        self.model, self.duration, self.resolution, self.audio = model, duration, resolution, audio
        self.span, self.motion_program = span, motion_program
        self.min_short_side, self.key_tolerance, self.palette = min_short_side, key_tolerance, palette
        self.max_in_flight, self._api_key = max_in_flight, api_key
        self.transport = transport
        self.download_hosts = tuple(host.lower() for host in download_hosts)

    @property
    def variant(self) -> str:
        if self.model is None:
            return "tokenhub-video/mock-wire-v1"
        options = (self.duration, self.resolution, self.audio, self.span, self.min_short_side, self.key_tolerance,
                   self.palette, self.motion_program.fingerprint() if self.motion_program else None)
        if self.literal_prompt is not None:
            options += (self.literal_prompt,)
        if self.conditioning is not None:
            options += (("route-a-conditioning-v1", self.conditioning.fingerprint(), self.ground_y),)
        return f"tokenhub-video/vidu-v1/{self.model}/{hashlib.sha256(_json_bytes(options)).hexdigest()}"

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(name="tokenhub_video", supports_start_end_frames=True,
                                   outputs_transparent_alpha=False, billable=True)

    def _job_path(self, job_id: str) -> str:
        if self.model is None:
            return super()._job_path(job_id)
        # The mock server and Vidu issue IDs independently. A historical mock job may
        # legitimately have the same provider-local ID as a newly created Vidu job.
        key = hashlib.sha256(_job_id(job_id).encode()).hexdigest()
        return f"coip-vidu/jobs/{key}.json"

    def _anchors_with_plate(self, req: BackendRequest):
        start,stop = self.span or (0,req.target_frames)
        if stop > req.target_frames:
            raise ValueError("video span is outside the event")
        name,first,last_name,last = _endpoints(req,start,stop)
        refs = [(name,first)]
        if last is not None and stop-start > 1:
            refs.append((last_name,last))
        images = []
        for _, ref in refs:
            data, _ = _upload_bytes(self.root,ref)
            with Image.open(BytesIO(data)) as im:
                if im.width*im.height > _MAX_PIXELS or getattr(im,"n_frames",1)!=1:
                    raise ValueError("expected a bounded, single-frame reference")
                images.append(im.convert("RGBA"))
        if self.conditioning is not None and self.conditioning.background_mode == "neutral_studio":
            plate_contract, native_plate, plate_raw, source_palette = build_studio_plate_contract(
                images,
                ground_y=self.ground_y,
                min_short_side=self.min_short_side,
                key_tolerance=self.key_tolerance,
                allow_palette_fallback=self.conditioning.allow_palette_fallback,
                drift_bound=self.conditioning.drift_bound,
                horizon_shift_px=self.conditioning.horizon_shift_px,
                min_confidence=self.conditioning.min_confidence,
                max_pixels=_MAX_PIXELS,
            )
            matte = SpriteMatte(
                background=plate_contract.palette.wall,
                scale=plate_contract.decode_transform.scale,
                source_size=plate_contract.native_size,
                source_palette=source_palette,
                tolerance=plate_contract.keying.wall_tolerance,
            )
            return refs, images, matte, plate_contract, native_plate, plate_raw
        matte = sprite_matte(images, min_short_side=self.min_short_side, key_tolerance=self.key_tolerance)
        return refs, images, matte, None, None, None

    def _anchors(self, req: BackendRequest):
        refs, images, matte, _, _, _ = self._anchors_with_plate(req)
        return refs, images, matte

    def _output_palette(self, matte: SpriteMatte):
        return tuple("#%02x%02x%02x" % rgb for rgb in matte.source_palette) if self.palette=="source" else self.palette

    def _compile_vidu(self, req: BackendRequest) -> CompiledRequest:
        start,stop = self.span or (0,req.target_frames)
        if req.target_width * req.target_height > _MAX_PIXELS:
            raise ValueError("sprite delivery exceeds the pixel budget")
        if req.seed is not None and req.seed < 0:
            raise ValueError("expected a nonnegative Vidu seed")
        refs, _, matte, plate_contract, _, _ = self._anchors_with_plate(req)
        if self.conditioning is not None:
            grounds = (self.ground_y, plate_contract.ground_y if plate_contract else None,
                       req.choreography.stage.ground_y if req.choreography else None)
            if len({ground for ground in grounds if ground is not None}) > 1:
                raise ValueError("ground_y differs between backend, choreography and compiled plate")
        cue = phase_cue(req,self.motion_program,start,stop) if self.motion_program and req.choreography else None
        prompt = cue.text if cue else req.prompt
        if self.literal_prompt is not None:
            if req.prompt != self.literal_prompt and not req.prompt.startswith(self.literal_prompt + "\n"):
                raise ValueError("literal prompt differs from the registered event")
            prompt = self.literal_prompt
        # Detect duplicate timing cues on the final expanded wire prompt (after phase projection, CR-M1).
        if self.conditioning is not None and has_duplicate_cue(prompt, self.interaction):
            raise ValueError("compiled Vidu wire prompt contains duplicated interaction timing cue")
        if self.conditioning is not None:
            if len(prompt) > self.conditioning.max_prompt_chars:
                raise ValueError(
                    f"compiled Vidu prompt length ({len(prompt)}) exceeds limit {self.conditioning.max_prompt_chars}"
                )
        native = {"prompt":prompt}
        if req.seed is not None:
            native["seed"] = str(req.seed)
        grid = {"source_size": matte.source_size, "upload_size": [v*matte.scale for v in matte.source_size],
                "scale": matte.scale, "background": "#%02x%02x%02x" % matte.background,
                "key_tolerance": matte.tolerance, "target_grid": [req.target_width,req.target_height],
                "resolution": self.resolution, "palette_sha256": hashlib.sha256(_json_bytes(self._output_palette(matte))).hexdigest()}
        if self.conditioning is not None:
            # Bind conditioning contract into the emitted `canvas` condition so it is never dropped (CR-L1).
            grid.update(
                conditioning_sha256=self.conditioning.fingerprint(),
                background_mode=self.conditioning.background_mode,
                prompt_template=self.conditioning.prompt_template,
                research_offline=self.conditioning.research_offline,
            )
        if plate_contract is not None:
            grid.update(
                background_mode=plate_contract.mode,
                plate_contract_version=plate_contract.version,
                plate_contract_sha256=plate_contract.fingerprint(),
                native_plate_sha256=plate_contract.native_plate_sha256,
                ground_y=plate_contract.ground_y,
            )
        approx = {"canvas": (_json_bytes(grid).decode(), "opaque integer-nearest anchors; cloud output size determined by resolution"),
                  "frames": (f"span [{start},{stop}); duration={self.duration}s; audio={self.audio}; delivery={stop-start}",
                             "duration on wire; nearest-PTS sampling only in the separate sprite copy"),
                  "fps": (str(req.fps), "delivery FPS only; the native video retains its decoded clock")}
        for name,ref in refs:
            approx[name] = (ref.sha256, "verified native reference composited and enlarged for the wire")
        if req.choreography and self.literal_prompt is None:
            for name,text in (cue.expressed if cue else {"phases":prompt}).items():
                approx[name] = (text, "qualitative motion condition in the submitted text")
        return _compiled(self,req,native,approx)

    def _wire(self, compiled: CompiledRequest, endpoint: str, *, payload: dict | None = None):
        """A single control-plane exchange. Archive the body before parsing it; never archive auth headers."""
        from . import _guard_transport
        _guard_transport(self.transport)
        method = "POST" if payload is not None else "GET"
        digest = compiled.fingerprint()
        name = "post" if payload is not None else "get-"+uuid4().hex
        folder = f"coip-vidu/{digest}/wire/{name}"
        raw = _json_bytes(payload) if payload is not None else None
        request_ref = _publish(self.root, folder+"/request.json", raw) if raw is not None else None
        meta = {"method": method, "endpoint": endpoint, "compiled_sha256": digest,
                "body": request_ref.model_dump() if request_ref else None}
        _publish(self.root, folder+"/exchange.json", _json_bytes(meta))
        headers = {"Authorization":"Bearer "+self._key(), "Accept-Encoding":"identity", "Content-Type":"application/json"}
        status = None
        data = bytearray()
        complete = False
        response_headers = []
        try:
            with httpx.Client(transport=self.transport, trust_env=False, follow_redirects=False, timeout=120) as client:
                with client.stream(method,endpoint,headers=headers,content=raw) as response:
                    status = response.status_code
                    response_headers = response.headers.multi_items()
                    for chunk in response.iter_bytes():
                        remaining = (2 << 20) - len(data)
                        data.extend(chunk[:remaining])
                        if len(chunk) > remaining:
                            raise ValueError("Vidu control response exceeds the byte limit")
                    complete = True
        except httpx.HTTPError:
            raise ValueError("Vidu control transport interrupted") from None
        finally:
            # A status response can include a signed CDN URL, even in an error envelope.
            vault = CredentialStore(inside(self.root,self.root/folder/"protected"))
            vault.set("response_b64", base64.b64encode(data).decode("ascii"))
            header_bytes = _json_bytes(response_headers)
            vault.set("response_headers", header_bytes.decode())
            receipt = _publish(self.root, folder+"/response.json", _json_bytes({
                "compiled_sha256":digest,"http":status,"complete":complete,"bytes":len(data),
                "body_sha256":hashlib.sha256(data).hexdigest(),
                "headers_sha256":hashlib.sha256(header_bytes).hexdigest()}))
        if method=="POST" and status in (400,401,403,404,405,413,415,422,429):
            raise SubmissionRejected(f"Vidu declined the submission ({status})")
        if not 200 <= status < 300:
            raise ValueError(f"Vidu control HTTP {status}")
        reply = json.loads(data)
        if not isinstance(reply,dict):
            raise ValueError("expected a Vidu response object")
        return reply, receipt

    def _submit_vidu(self, compiled: CompiledRequest) -> str:
        req = compiled.request
        refs, source, matte, plate_contract, native_plate, plate_raw = self._anchors_with_plate(req)
        if plate_contract is not None:
            images = [_png(compose_anchor_on_plate(im, native_plate, scale=plate_contract.decode_transform.scale))
                      for im in source]
            plate_ref = _blob(self.root, plate_raw, "png")
            if plate_ref.sha256 != plate_contract.native_plate_sha256:
                raise LedgerConflict("published studio plate SHA-256 differs from compiled contract")
        else:
            images = [_png(opaque_anchor(im,matte)) for im in source]
            plate_ref = None
        upload = {"inputs":[ref.model_dump() for _,ref in refs],
                  "opaque_pngs":[_blob(self.root,b,"png").model_dump() for b in images],
                  "background":matte.background,"scale":matte.scale,"tolerance":matte.tolerance,
                  "palette":self._output_palette(matte)}
        if plate_contract is not None:
            upload["plate_contract"] = plate_contract.model_dump(mode="json")
            upload["plate_png"] = plate_ref.model_dump(mode="json")
        _publish(self.root, f"coip-vidu/{compiled.fingerprint()}/upload.json", _json_bytes(upload))
        action = next(c.applied for c in compiled.condition_report.conditions if c.name=="prompt")
        payload = {"model":VIDU,"images":["data:image/png;base64,"+base64.b64encode(b).decode("ascii") for b in images],
                   "prompt":action,"duration":self.duration,"resolution":self.resolution,"audio":self.audio}
        if req.seed is not None:
            payload["seed"] = req.seed
        route = "start-end-to-video" if len(images)==2 else "image-to-video"
        reply,_ = self._wire(compiled,_VIDU_API+"/"+route,payload=payload)
        return self._accept(compiled,_task_id(_task(reply).get("task_id")),_vidu_cost(reply))

    def submission_proof(self, compiled: CompiledRequest) -> FileRef:
        try:
            return super().submission_proof(compiled)
        except FileNotFoundError:
            if self.model is None:
                raise
        # Crash between the original successful HTTP exchange and registration of its job.
        self._check_backend(compiled)
        digest = compiled.fingerprint()
        ref = FileRef.capture(self.root, Path("coip-vidu")/digest/"wire/post/response.json")
        record = json.loads(ref.read_bytes(self.root))
        if record["compiled_sha256"]!=digest or not record["complete"] or not 200 <= (record["http"] or 0) < 300:
            raise ValueError("no confirmed original Vidu acceptance")
        reply = json.loads(read_vidu_response(self.root,ref))
        self._accept(compiled,_task_id(_task(reply).get("task_id")),_vidu_cost(reply))
        return super().submission_proof(compiled)

    def compile_request(self, request: BackendRequest) -> CompiledRequest:
        if self.model is not None:
            return self._compile_vidu(request)
        start_name, start, end_name, end = _endpoints(request, 0, request.target_frames)
        native = {"prompt": request.prompt, "canvas": f"{request.target_width}x{request.target_height}",
                  "frames": str(request.target_frames), "fps": str(request.fps), start_name: start.sha256}
        if end:
            native[end_name] = end.sha256
        if request.seed is not None:
            native["seed"] = str(request.seed)
        approx = {"phases": (request.prompt, "phase instructions in the mock prompt")} if request.choreography else {}
        return _compiled(self, request, native, approx)

    def _key(self) -> str:
        # Same explicit / environment / protected-store precedence as TokenHubImageBackend.
        key = self._api_key if self._api_key is not None else os.environ.get("TOKENHUB_API_KEY", "").strip()
        if self._api_key is None and not key:
            from ...settings import HarnessSettings
            key = CredentialStore(HarnessSettings.load().config_dir).get("motion_hunyuan_api_key")
        if not key:
            raise ValueError("TokenHub credential is required")
        return key

    def _ready(self) -> None:
        if self.model is not None:
            from . import _guard_transport
            _guard_transport(self.transport)
            self._key()
        elif self.transport is None:
            raise NotImplementedError("Track F: select the Vidu model explicitly for TokenHub video")

    def _inputs(self, request: BackendRequest) -> tuple[tuple[FileRef, ...], None]:
        _, first, _, last = _endpoints(request, *(self.span or (0, request.target_frames)))
        refs = (first,) if last is None else (first, last)
        return refs, None

    def _submit(self, compiled: CompiledRequest) -> str:
        if self.model is not None:
            return self._submit_vidu(compiled)
        if self.transport is None:
            raise NotImplementedError("no mock video transport")
        req = compiled.request
        _, first, _, last = _endpoints(req, 0, req.target_frames)
        body = {"prompt": req.prompt, "first_frame": _encoded_image(self.root, first),
                "width": req.target_width, "height": req.target_height, "frames": req.target_frames, "fps": req.fps}
        if last:
            body["last_frame"] = _encoded_image(self.root, last)
        if req.seed is not None:
            body["seed"] = req.seed
        reply = _json_response("POST", _MOCK_JOBS, transport=self.transport, limit=1 << 20, payload=body)
        return self._accept(compiled, _job_id(reply.get("job_id")), _cost(reply))

    @staticmethod
    def _state(reply: dict, job_id: str) -> str:
        task = _task(reply)
        for obj in (reply, task):
            if "task_id" in obj and _task_id(obj["task_id"]) != job_id:
                raise LedgerConflict("Vidu poll returned a different task")
        state = task.get("state",task.get("status"))
        if state in ("created","queueing","queued","processing","running"):
            return "pending"
        if state in ("success","succeeded"):
            return "succeeded"
        if state == "failed":
            return "failed"
        raise ValueError("unrecognized Vidu task state; retain the original job for reconciliation")

    def _vidu_clip(self, compiled: CompiledRequest, job_id: str) -> _Clip | PollResult:
        digest = compiled.fingerprint()
        terminal = f"coip-vidu/{digest}/terminal.json"
        marker = inside(self.root,self.root/terminal)
        # An explicit refresh after a failed media GET may obtain a renewed signed locator.
        # Keep the first terminal receipt and every later control GET as independent evidence.
        renew = f"coip-vidu/{digest}/media-get-interrupted.json"
        refresh_locator = inside(self.root,self.root/renew).exists()
        if not marker.exists() or refresh_locator:
            reply,receipt = self._wire(compiled,_VIDU_API+"/tasks/"+_job_id(job_id))
            if self._state(reply,job_id) == "pending":
                return self._pending(compiled,job_id,{"cost_usd":_vidu_cost(reply)})
            # Concurrent GETs may receive different signed locators for the same job.
            # Both exchanges are retained; the first terminal receipt pins this task's result.
            if not refresh_locator:
                try:
                    _publish(self.root,terminal,receipt.canonical_json().encode())
                except LedgerConflict:
                    if not marker.is_file():
                        raise
        original = receipt if refresh_locator else FileRef.model_validate_json(marker.read_bytes())
        record = json.loads(original.read_bytes(self.root))
        if (record["compiled_sha256"]!=digest or not record["complete"] or not 200 <= (record["http"] or 0) < 300):
            raise LedgerConflict("terminal Vidu response does not belong to this operation")
        reply = json.loads(read_vidu_response(self.root,original))
        status = self._state(reply,job_id)
        task = _task(reply)
        cost = _vidu_cost(reply)
        if cost is None:
            cost = self._job_cost(compiled,reply)
        failure = FailureEvidence(files=(original,),cost_usd=cost)
        if status=="failed":
            return self._save_poll(compiled,PollResult(job_id=job_id,status="failed",failure_evidence=failure))
        if status!="succeeded":
            raise LedgerConflict("cached Vidu response is not terminal")
        try:
            url = _media_url(_video_url(task), self.download_hosts)
        except ValueError:
            return self._save_poll(compiled,PollResult(job_id=job_id,status="failed",failure_evidence=failure))
        # PermissionError (untrusted host) or a transient GET leaves the recorded job recoverable.
        # As in the image adapter, this fresh client has no API credentials, cookies or redirects.
        try:
            data = _http("GET", url, transport=self.transport, limit=_MAX_BYTES)
        except _ResponseTooLarge:
            return self._save_poll(compiled,PollResult(job_id=job_id,status="failed",failure_evidence=failure))
        except (OSError,ValueError):
            _publish(self.root,renew,_json_bytes({"job_id":job_id}))
            raise
        return _Clip(source=_blob(self.root,data,"video"),cost_usd=cost)

    @staticmethod
    def validate_plate_archive(
        root: Path,
        compiled: CompiledRequest,
        *,
        require_sprites: bool = False,
        upload: dict | None = None,
    ) -> tuple[BackgroundPlateContract | None, Image.Image | None]:
        """Validate immutable studio plate contract against compiled canvas, upload.json, plate PNG, and sprites."""
        canvas_cond = next((c.applied for c in compiled.condition_report.conditions if c.name == "canvas"), None)
        if canvas_cond is None:
            return None, None
        try:
            canvas = json.loads(canvas_cond)
        except (TypeError, ValueError):
            return None, None
        if not isinstance(canvas, dict):
            return None, None
        digest = compiled.fingerprint()
        upload_path = inside(root, root / f"coip-vidu/{digest}/upload.json")
        expects_plate = "plate_contract_sha256" in canvas or canvas.get("background_mode") == "neutral_studio"
        if upload is None:
            if not expects_plate and not require_sprites and not upload_path.is_file():
                return None, None  # Reconciliation can precede the upload.
            try:
                upload = json.loads(upload_path.read_bytes())
            except (OSError, ValueError) as exc:
                raise LedgerConflict("missing or corrupt upload.json in Vidu archive") from exc
        try:
            matches = (canvas["palette_sha256"] == hashlib.sha256(_json_bytes(upload["palette"])).hexdigest()
                       and canvas["background"] == "#%02x%02x%02x" % tuple(upload["background"])
                       and canvas["key_tolerance"] == upload["tolerance"])
        except (KeyError, TypeError, ValueError) as exc:
            raise LedgerConflict("invalid Vidu upload conditions") from exc
        if not matches:
            raise LedgerConflict("sprite processing differs from the registered upload conditions")
        if not expects_plate:
            if "plate_contract" in upload or "plate_png" in upload:
                raise LedgerConflict("unexpected studio plate metadata in legacy scalar upload")
            return None, None
        try:
            if not isinstance(upload, dict) or "plate_contract" not in upload or "plate_png" not in upload:
                raise LedgerConflict("upload.json is missing studio plate_contract or plate_png")
            contract = BackgroundPlateContract.model_validate(upload["plate_contract"])
            plate_ref = FileRef.model_validate(upload["plate_png"])
        except LedgerConflict:
            raise
        except Exception as exc:
            raise LedgerConflict("corrupt studio plate contract metadata in upload.json") from exc
        if (contract.fingerprint() != canvas.get("plate_contract_sha256")
                or contract.native_plate_sha256 != canvas.get("native_plate_sha256")
                or contract.ground_y != canvas.get("ground_y")
                or contract.mode != canvas.get("background_mode")
                or contract.version != canvas.get("plate_contract_version")):
            raise LedgerConflict("studio plate contract in upload.json differs from compiled approval")
        if (plate_ref.sha256 != contract.native_plate_sha256
                or plate_ref.path != f"coip-media/{contract.native_plate_sha256}.png"):
            raise LedgerConflict("studio plate FileRef SHA-256 differs from BackgroundPlateContract")
        try:
            plate_bytes = plate_ref.read_bytes(root)
            native_plate = verify_native_plate_bytes(contract, plate_bytes)
        except Exception as exc:
            raise LedgerConflict("frozen studio plate PNG is missing, corrupt, or tampered") from exc
        if require_sprites:
            sprites_path = inside(root, root / f"coip-vidu/{digest}/sprites.json")
            if not sprites_path.is_file():
                raise LedgerConflict("missing sprites.json for studio plate archive")
            try:
                saved = SpriteVideo.model_validate_json(sprites_path.read_bytes())
            except Exception as exc:
                raise LedgerConflict("corrupt sprites.json for studio plate archive") from exc
            if saved.plate_contract_sha256 != contract.fingerprint():
                raise LedgerConflict("sprites.json plate_contract_sha256 differs from compiled studio plate")
        return contract, native_plate

    @staticmethod
    def read_archive(root: Path, compiled: CompiledRequest, *, result: BackendResult | None = None,
                     upload: dict | None = None) -> _ViduArchive:
        """Bind the exact native bytes used for playback to the Vidu receipt, including its PTS."""
        request = compiled.request
        if result is None:
            registered, result = ExperimentLedger.read_completed(inside(root, root / "ledger.db"), request.request_id)
            if registered != compiled:
                raise LedgerConflict("Vidu approval differs from the completed request")
        if (result.request_id != request.request_id or result.condition_report != compiled.condition_report
                or compiled.condition_report.backend_name != "tokenhub_video"
                or not compiled.backend_variant.startswith("tokenhub-video/vidu-v1/")):
            raise LedgerConflict("a completed Vidu request with matching conditions is required")
        digest = compiled.fingerprint()
        folder = Path("coip-vidu") / digest
        sprite_path = folder / "sprites.json"
        if result.sprite_manifest is not None and result.sprite_manifest.path != sprite_path.as_posix():
            raise LedgerConflict("sprite manifest does not belong to the registered Vidu request")
        try:
            if upload is None:
                upload = json.loads(inside(root, root / folder / "upload.json").read_bytes())
            sprite_ref = result.sprite_manifest or FileRef.capture(root, sprite_path)
            saved = SpriteVideo.model_validate_json(sprite_ref.read_bytes(root))
        except (ValueError, OSError) as exc:
            raise LedgerConflict("missing or corrupt Vidu upload or sprite manifest") from exc
        contract, plate = TokenHubVideoBackend.validate_plate_archive(root, compiled, upload=upload)
        if saved.plate_contract_sha256 != (contract.fingerprint() if contract else None):
            raise LedgerConflict("sprites.json differs from the approved background plate")
        if (saved.width, saved.height, saved.fps) != (request.target_width, request.target_height, request.fps):
            raise LedgerConflict("sprite delivery grid or clock differs from the registered request")
        if (saved.background != tuple(upload["background"]) or saved.key_tolerance != upload["tolerance"]
                or _json_bytes(saved.palette) != _json_bytes(upload["palette"])):
            raise LedgerConflict("sprite processing differs from the registered upload conditions")
        ref = saved.native_manifest
        if ref.path != f"coip-video/{digest}.json":
            raise LedgerConflict("sprite copy does not reference the registered native video")
        try:
            native = VideoFrames.model_validate_json(ref.read_bytes(root))
        except (ValueError, OSError) as exc:
            raise LedgerConflict("missing or changed native video manifest") from exc
        # Historical receipts bind frame order and dimensions, with the manifest digest in sprites.json.
        if (native.frames != result.raw_frames
                or (native.width, native.height, native.fps) != (result.width, result.height, result.fps)
                or len(native.pts_seconds) != len(native.frames)
                or any(a >= b for a, b in zip(native.pts_seconds, native.pts_seconds[1:]))):
            raise LedgerConflict("native video differs from the recorded Vidu result")
        # The original Vidu copy always uses the approved span and nearest PTS. Adaptive copies live separately.
        start, stop = saved.span
        frames = next((c.applied for c in compiled.condition_report.conditions if c.name == "frames"), None)
        if (not 0 <= start < stop <= request.target_frames or len(saved.frames) != stop - start
                or not (frames or "").startswith(f"span [{start},{stop});")
                or saved.source_indices != resample_indices(native.pts_seconds, stop - start)):
            raise LedgerConflict("sprite sampling differs from the registered Vidu timeline")
        return _ViduArchive(root, compiled, sprite_ref, saved, native, contract, plate)

    def poll(self, job_id: str) -> PollResult:
        compiled = self._bound(job_id)
        saved = self._saved_poll(compiled, job_id)
        if saved:
            if self.model is not None:
                if saved.status == "succeeded":
                    self.read_archive(self.root, compiled, result=self.normalize_output(saved, compiled))
                else:
                    self.validate_plate_archive(self.root, compiled)
            return saved
        digest = compiled.fingerprint()
        relative = f"coip-clips/{digest}.json"
        path = inside(self.root, self.root / relative)
        if path.exists():
            clip = _Clip.model_validate_json(path.read_bytes())
        elif self.model is not None:
            clip = self._vidu_clip(compiled,job_id)
            if isinstance(clip,PollResult):
                return clip
            _publish(self.root,relative,clip.canonical_json().encode())
        else:
            if self.transport is None:
                raise NotImplementedError("live TokenHub video polling is scheduled for Track F")
            reply = _json_response("GET", _MOCK_JOBS + "/" + _job_id(job_id), transport=self.transport,
                                   limit=(_MAX_BYTES * 4 // 3 + 65536))
            if reply.get("job_id") != job_id:
                raise LedgerConflict("video poll returned a different job")
            status = reply.get("status")
            if status == "pending":
                return self._pending(compiled, job_id, reply)
            cost = self._job_cost(compiled, reply)
            if status == "failed":
                return self._save_poll(compiled, PollResult(job_id=job_id, status="failed",
                                       failure_evidence=FailureEvidence(cost_usd=cost)))
            if status != "succeeded":
                raise ValueError("unrecognized mock video status")
            url, encoded = reply.get("url"), reply.get("video_b64")
            try:
                if (url is None) == (encoded is None):
                    raise ValueError("expected one video locator")
                if url is not None:
                    url = _media_url(url, self.download_hosts)
                else:
                    data = base64.b64decode(encoded, validate=True)
                    if len(data) > _MAX_BYTES:
                        raise ValueError("video exceeds the byte limit")
            except (ValueError, TypeError, binascii.Error):
                return self._save_poll(compiled, PollResult(job_id=job_id, status="failed",
                                       failure_evidence=FailureEvidence(cost_usd=cost)))
            if url is not None:
                data = _http("GET", url, transport=self.transport, limit=_MAX_BYTES)
            clip = _Clip(source=_blob(self.root, data, "video"), cost_usd=cost)
            _publish(self.root, relative, clip.canonical_json().encode())
        try:
            if self.model is None:
                batch = extract_video_frames(self.root,clip.source)
            else:
                # Preserve Track C's default decode ceiling; allow the configured real profile up to
                # 60 native fps at the selected resolution, streaming lossless PNGs to disk.
                pixels = {"540p":960*540,"720p":1280*720,"1080p":1920*1080}[self.resolution]
                slots = self.duration*60+1
                batch = extract_video_frames(self.root,clip.source,max_frames=max(600,slots),
                                             max_total_pixels=max(_TOTAL_PIXELS,pixels*slots),
                                             strict_clock=self.conditioning is not None)
        except ValueError:
            return self._save_poll(compiled, PollResult(job_id=job_id, status="failed",
                                   failure_evidence=FailureEvidence(files=(clip.source,), cost_usd=clip.cost_usd)))
        native = _publish(self.root, f"coip-video/{digest}.json", batch.canonical_json().encode())
        sprite_ref = None
        if self.model is not None:
            upload = json.loads(inside(self.root,self.root/f"coip-vidu/{digest}/upload.json").read_bytes())
            plate_contract, native_plate = self.validate_plate_archive(self.root, compiled, upload=upload)
            req = compiled.request
            span_use = self.span or (0,req.target_frames)
            anchor_refs = ()
            if plate_contract is not None:
                _, first_ref, _, last_ref = _endpoints(req, *span_use)
                anchor_refs = (first_ref,) if last_ref is None else (first_ref, last_ref)
            sprites = pixelize_video(self.root,native,grid=(req.target_width,req.target_height),
                                     span=span_use,fps=req.fps,
                                     background=tuple(upload["background"]),key_tolerance=upload["tolerance"],
                                     palette=upload["palette"],
                                     reference_images=anchor_refs,
                                     plate_contract=plate_contract,native_plate=native_plate)
            sprite_ref = _publish(self.root, f"coip-vidu/{digest}/sprites.json", sprites.canonical_json().encode())
        result = BackendResult(request_id=compiled.request.request_id, provider_job_id=job_id,
                               width=batch.width, height=batch.height, fps=batch.fps, raw_frames=batch.frames,
                               effective_indices=tuple(range(len(batch.frames))), condition_report=compiled.condition_report,
                               cost_usd=clip.cost_usd)
        if sprite_ref is not None:
            # A pre-upgrade process may have published the result just before the poll receipt.
            # Only its exact canonical bytes qualify. _success still enforces immutable publication.
            existing = inside(self.root, self.root / f"coip-results/{digest}.json")
            if not existing.is_file() or existing.read_bytes() != result.canonical_json().encode():
                result = result.model_copy(update={"sprite_manifest": sprite_ref})
        return self._success(compiled, result)

    def video_manifest(self, compiled: CompiledRequest) -> FileRef:
        return FileRef.capture(self.root, Path("coip-video") / (compiled.fingerprint() + ".json"))

    def sprite_manifest(self, compiled: CompiledRequest) -> FileRef:
        """Fixed-grid delivery frames. Native BackendResult, VideoFrames and timestamps remain original."""
        return FileRef.capture(self.root, Path("coip-vidu") / compiled.fingerprint() / "sprites.json")

    def sprite_copy(self, compiled: CompiledRequest, *, foreground_masks: Sequence[FileRef | None] | None = None,
                    palette: Sequence[str] | None = None, postprocess: SpritePostprocess | None = None) -> FileRef:
        """Reprocess the saved clip locally. Preserve the original output and its palette by default."""
        if postprocess is not None or palette == "source":
            self._check_backend(compiled)
        return self.copy_from_archive(self.root, compiled, output=self.root, foreground_masks=foreground_masks,
                                      palette=palette, postprocess=postprocess)

    @staticmethod
    def copy_from_archive(root: Path, compiled: CompiledRequest, *, output: Path,
                          foreground_masks: Sequence[FileRef | None] | None = None, mask_root: Path | None = None,
                          palette: Sequence[str] | None = None, postprocess: SpritePostprocess | None = None) -> FileRef:
        """Read the registered span and anchors; write only derived blobs and their manifest to output."""
        archive = TokenHubVideoBackend.read_archive(root, compiled)
        return archive.derive(output, foreground_masks=foreground_masks, mask_root=mask_root,
                              palette=palette, postprocess=postprocess)


@dataclass(frozen=True)
class _ViduArchive:
    root: Path
    compiled: CompiledRequest
    sprite_ref: FileRef
    sprites: SpriteVideo
    native: VideoFrames
    plate_contract: BackgroundPlateContract | None
    native_plate: Image.Image | None

    def derive(self, output: Path, *, foreground_masks, mask_root, palette, postprocess) -> FileRef:
        root, compiled, saved = self.root, self.compiled, self.sprites
        plate_contract, native_plate = self.plate_contract, self.native_plate
        folder = f"coip-vidu/{compiled.fingerprint()}"
        refs = ()
        if postprocess is not None or palette == "source" or plate_contract is not None:
            _, first, _, last = _endpoints(compiled.request, *saved.span)
            refs = (first,) if last is None else (first,last)
        copy = pixelize_video(root,saved.native_manifest,grid=(saved.width,saved.height),
                              span=saved.span,fps=saved.fps,background=saved.background,key_tolerance=saved.key_tolerance,
                              palette=saved.palette if palette is None else palette,foreground_masks=foreground_masks,
                              postprocess=postprocess,reference_images=refs,output_root=output,mask_root=mask_root,
                              plate_contract=plate_contract,native_plate=native_plate)
        return _publish(output, f"{folder}/copies/{copy.fingerprint()}.json", copy.canonical_json().encode())
