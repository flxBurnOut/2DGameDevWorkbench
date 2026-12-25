"""Raw cue profile used by the one-way experiment.

A light glove and red/pink work patch must be registered in the two reference
boxes. No selected pose, ownership mask, repaired track, or frame label is a
source of hand motion. Unsupported artwork is left for human review.
"""
from __future__ import annotations

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from ..gates import check_contact, components
from ..interaction_quality import attachment_mask, bounds
from .evidence import AnalysisLimit


def _open(mask):
    """Require a two-by-two core to keep a thin highlight out of the glove."""
    blocks = mask[:-1, :-1] & mask[:-1, 1:] & mask[1:, :-1] & mask[1:, 1:]
    result = np.zeros_like(mask)
    for i in (0, 1):
        for j in (0, 1):
            result[i:i + blocks.shape[0], j:j + blocks.shape[1]] |= blocks
    return result


def _expand(mask, radius=1):
    image = Image.fromarray(mask.astype(np.uint8))
    return np.asarray(image.filter(ImageFilter.MaxFilter(2 * radius + 1))) > 0


def _distance(rgb, seeds):
    return np.minimum.reduce([np.linalg.norm(rgb - c, axis=2) for c in seeds])


def _segment(rgb, start, end):
    direction = end - start
    scale = max(1, direction @ direction)
    t = np.clip(((rgb - start) @ direction) / scale, 0, 1)
    return np.linalg.norm(rgb - (start + t[..., None] * direction), axis=2)


def _background(rgb, border):
    bg = np.median(rgb[border], axis=0)
    distance = np.linalg.norm(rgb - bg, axis=2)
    spread = np.percentile(distance[border], 99)
    # Flood the four-connected background from all four borders at once.
    mask = np.pad(distance <= max(30, spread + 8), 1, constant_values=True)
    # Pillow's pixel access in floodfill requires a writable image.
    image = Image.fromarray(mask.astype(np.uint8)).copy()
    ImageDraw.floodfill(image, (0, 0), 2)
    outside = np.asarray(image)[1:-1, 1:-1] == 2
    return bg, distance, ~outside & (distance > max(28, spread + 6)), _expand(outside) & ~outside


def _region(shape, box, pad_y):
    x, y, r, b = box
    mask = np.zeros(shape, dtype=bool)
    mask[max(0, y - pad_y):b + pad_y, max(0, x - 4):r + 4] = True
    return mask


def _parts(mask, dims, min_px, fill):
    for group in components(Image.fromarray(mask)):
        if len(group) < min_px:
            continue
        x, y = zip(*group)
        w, h = max(x) - min(x) + 1, max(y) - min(y) + 1
        if w > dims[0] + 6 or h > dims[1] + 6 or len(group) < fill * w * h:
            continue
        if min(w, h) == 1 and max(w, h) > max(dims) + 3:
            continue
        part = np.zeros_like(mask)
        part[y, x] = True
        yield part, len(group), len(group) / (w * h), sum(x) / len(x)


def _measure(rgb, border, white, red, outline, glove_region, target_region,
             glove_dims, target_dims, full, direction):
    bg, dist, live, fringe = _background(rgb, border)
    high, low = rgb.max(axis=2), rgb.min(axis=2)
    light = glove_region & live & (low >= 170) & (high - low <= 55) & (_distance(rgb, white) <= 50)
    hands = list(_parts(_open(light), glove_dims, 4, .30))
    if not hands:
        return None, None
    compact = [row for row in hands if row[1] >= full]
    hand = (max(compact, key=lambda r: (direction * r[3], r[1])) if compact
            else max(hands, key=lambda r: r[1]))[0]
    hand = _expand(hand) & light
    center = int(round(float(np.nonzero(hand)[1].mean()) * 1000))

    r, g, b = rgb.transpose(2, 0, 1)
    d = _distance(rgb, red)
    # Reject codec fringe between the keyed background and dark outlines.
    shadow = np.minimum(_segment(rgb, outline, bg), _segment(rgb, np.zeros(3), bg))
    paint = (target_region & live & (~fringe | (d < shadow)) & (d < dist - 10)
             & (d <= 52) & (r - np.maximum(g, b) >= 25) & (np.abs(g - b) <= 45))
    targets = list(_parts(paint, target_dims, 3, .20))
    if not targets:
        return center, None
    target = max(targets, key=lambda row: row[1:3])[0].copy()
    nearby = _expand(target, 2)
    for patch, *_ in targets:
        if (nearby & patch).any():
            target |= patch
    gap = check_contact(Image.fromarray(hand), Image.fromarray(target),
                        max_distance_px=4).measurements["distance_px"]
    return center, round(gap * 1000)


def _swatches(image, box):
    x, y, r, b = box
    crop = np.asarray(image)[y:b, x:r]
    return crop[crop[..., 3] > 0, :3].astype(float)


def _dims(mask):
    x, y, r, b = bounds(mask)
    return r - x, b - y


def _profile(actor, prop, kin):
    if (kin.get("interaction") or {}).get("reversible") or kin.get("motion") not in (
            "translate", "hinge_swing", "rotate_2d"):
        raise AnalysisLimit("unsupported_motion")
    if kin["motion"] == "translate" and kin.get("amount", 0) <= 0:
        raise AnalysisLimit("unsupported_motion")
    if actor.width * actor.height > 262144:
        raise AnalysisLimit("raster_limit")
    hand_box, target_box = kin.get("effector_box"), kin.get("target_box")
    if (not hand_box or not target_box or tuple(hand_box) == actor.getbbox()
            or tuple(target_box) == prop.getbbox()):
        raise AnalysisLimit("missing_parts")
    a, p = _swatches(actor, hand_box), _swatches(prop, target_box)
    white = np.unique(a[(a.min(axis=1) >= 200) & (np.ptp(a, axis=1) <= 40)], axis=0)
    red = np.unique(p[p[:, 0] - p[:, 1:].max(axis=1) >= 40], axis=0)
    colors = np.concatenate([a, p])
    dark = colors[colors.max(axis=1) <= 60]
    outline = np.median(dark, axis=0) if len(dark) else np.zeros(3)
    if not 0 < len(white) <= 16 or not 0 < len(red) <= 16:
        raise AnalysisLimit("indistinct_parts")
    glove = attachment_mask(actor, actor, hand_box) & (_distance(np.asarray(actor)[..., :3], white) <= 10)
    patch = attachment_mask(prop, prop, target_box) & (_distance(np.asarray(prop)[..., :3], red) <= 10)
    actor_pixels = np.asarray(actor)
    shared = (actor_pixels[..., 3] > 0) & (_distance(actor_pixels[..., :3], red) <= 16)
    if _open(glove).sum() < 4 or patch.sum() < 3 or shared.any():
        raise AnalysisLimit("indistinct_parts")
    return white, red, outline, glove, patch


def preview(actor, prop, kin):
    """Warn about known reference limitations before any video request."""
    try:
        _profile(actor, prop, kin)
    except AnalysisLimit as exc:
        return dict(status="experimental", references_ready=False, reason=str(exc))
    return dict(status="experimental", references_ready=True)


def _border(shape):
    border = np.ones(shape, dtype=bool)
    h, w = max(1, min(12, shape[0] // 10)), max(1, min(6, shape[1] // 20))
    border[h:-h, w:-w] = False
    return border


def registered_frame(frame, size, shift):
    """Use the identical raw source projection for measurement and visual review."""
    raw = frame.resize(size, Image.Resampling.NEAREST).convert("RGB")
    if tuple(shift) == (0, 0):
        return raw
    bg = tuple(map(int, np.median(np.asarray(raw)[_border(size[::-1])], axis=0)))
    aligned = Image.new("RGB", size, bg)
    aligned.paste(raw, tuple(shift))
    return aligned


def measure(frames, shift, actor, prop, kin, bank):
    white, red, outline, glove, patch = _profile(actor, prop, kin)
    hand_box, target_box = kin["effector_box"], kin["target_box"]
    positions = []
    sweep = np.zeros_like(patch)
    for image in bank:
        mark = attachment_mask(prop, image, target_box) & (_distance(np.asarray(image)[..., :3], red) <= 10)
        if mark.sum() < 3:
            raise AnalysisLimit("missing_marker")
        sweep |= mark
        positions.append(int(np.nonzero(mark)[1].max()) * 1000)
    if positions[0] >= positions[-1] or any(a > b for a, b in zip(positions, positions[1:])):
        raise AnalysisLimit("unsupported_motion")

    shape = glove.shape
    target_region = _region(shape, bounds(sweep), 4)
    glove_region = _region(shape, bounds(sweep | glove), 6)
    border = _border(shape)
    direction = 1 if hand_box[0] + hand_box[2] <= target_box[0] + target_box[2] else -1
    full = max(10, int(.35 * _open(glove).sum()))
    hands, gaps = [], []
    for frame in frames:
        raw = registered_frame(frame, actor.size, shift)
        x, gap = _measure(np.asarray(raw, dtype=float), border, white, red, outline,
                          glove_region, target_region, _dims(glove), _dims(patch), full, direction)
        hands.append(x)
        gaps.append(gap)
    return positions, hands, gaps
