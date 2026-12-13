"""Delivery-only colour, local visibility and terminal handoff checks."""
from __future__ import annotations

from io import BytesIO
from zipfile import ZipFile

import numpy as np
from PIL import Image, ImageFilter

from .quality_metrics import compare_rasters
from .temporal_ownership import shifted


def stabilize_local(originals, quantized, shifts):
    """Resolve isolated palette flips with two aligned witnesses and same-frame material."""
    result = list(quantized)
    edits = []
    for i in range(1, len(quantized)-1):
        current = np.array(quantized[i])
        before = shifted(np.asarray(quantized[i-1]), *shifts[i])
        dx, dy = shifts[i+1]
        after = shifted(np.asarray(quantized[i+1]), -dx, -dy)
        original = np.asarray(originals[i])
        stable = (before[..., 3] > 0) & (after[..., 3] > 0) & (current[..., 3] > 0)
        # No silhouette change within a one-pixel neighbourhood.
        interior = np.asarray(Image.fromarray(stable.astype(np.uint8)).filter(ImageFilter.MinFilter(3))) > 0
        agree = interior & np.all(before == after, axis=2) & np.any(current != before, axis=2)
        for y, x in zip(*np.where(agree)):
            witness = before[y, x, :3].astype(int)
            pixel = original[y, x, :3].astype(int)
            previous = current[y, x, :3].astype(int)
            if np.max(abs(pixel-witness)) > 36 or np.max(abs(pixel-previous)) < 12:
                continue
            local = current[max(0, y-1):y+2, max(0, x-1):x+2, :3]
            if np.count_nonzero(np.all(local == witness, axis=2)) < 3:
                continue
            if np.linalg.norm(pixel-witness) > np.linalg.norm(pixel-previous) + 8:
                continue
            edits.append(dict(index=i, x=int(x), y=int(y), rgb=witness.tolist()))
        # A moving edge can mix two different materials. Reject a third palette
        # color only if a high-contrast pair explains the current measured RGB.
        left, right, raw = (im[..., :3].astype(np.float32) for im in (before, after, original))
        d = right-left
        length = (d*d).sum(axis=2)
        weight = ((raw-left)*d).sum(axis=2) / np.maximum(length, 1)
        mixture = left + weight[..., None]*d
        blend = (interior & (length >= 120**2) & (weight >= .2) & (weight <= .8)
                 & (np.abs(raw-mixture).max(axis=2) <= 20)
                 & (np.abs(raw-current[..., :3]).max(axis=2) >= 36)
                 & np.any(current != before, axis=2) & np.any(current != after, axis=2))
        for y, x in zip(*np.where(blend)):
            # A real transition through a third nearby material is ambiguous.
            if any(np.all(im[y-1:y+2, x-1:x+2] == current[y, x], axis=2).any()
                   for im in (before, after)):
                continue
            witness = (after if weight[y, x] >= .5 else before)[y, x, :3]
            edits.append(dict(index=i, x=int(x), y=int(y), rgb=witness.tolist(), evidence="edge_mix"))
        # Simultaneous edits. Neighbours and witnesses always refer to the unmodified images.
        for change in reversed(edits):
            if change["index"] != i:
                break
            current[change["y"], change["x"], :3] = change["rgb"]
        result[i] = Image.fromarray(current)
    return result, edits


def local_composite(actor, prop, region, prop_front):
    """Reference compositor for registered rear fingers. Neither export plane is cut."""
    if actor.size != prop.size or actor.size != region.size or actor.size != prop_front.size:
        raise ValueError("local occlusion must use the stage grid")
    allowed = (np.asarray(region) > 0) & (np.asarray(actor)[..., 3] > 0) & (np.asarray(prop)[..., 3] > 0)
    overlap = np.asarray(prop_front) > 0
    if overlap.ndim != 2 or np.any(overlap & ~allowed):
        raise ValueError("occlusion outside the registered overlap")
    return Image.composite(Image.alpha_composite(actor, prop), Image.alpha_composite(prop, actor),
                           Image.fromarray(overlap.astype(np.uint8)*255))


def handoff(package, native, anchors, indices, *, dual):
    """Read lossless bytes back. Native penultimate, last slot transition and restore are distinct."""
    pairs = {}
    with ZipFile(package) as archive:
        def image(name):
            with Image.open(BytesIO(archive.read(name))) as decoded:
                return decoded.convert("RGBA")
        terminal = image("prop-terminal.png")
        if terminal.tobytes() != anchors["prop-end"].tobytes():
            raise ValueError("terminal pixels differ from the frozen independent prop")
        for role, seq in native.items():
            if role != "merged" and not dual:
                continue
            endpoint = anchors[role+"-end"]
            frames = [image(f"{role}/frames/{j:04}.png") for j in range(1, len(indices)+1)]
            if any(frame.tobytes() != seq[t].tobytes() for frame, t in zip(frames, indices, strict=True)):
                raise ValueError("playback pixels differ from the selected native branch")
            pairs[role] = dict(
                native_tail=compare_rasters(seq[-2], seq[-1]) if len(seq) > 1 else None,
                playback_tail=compare_rasters(frames[-2], frames[-1]) if len(frames) > 1 else None,
                restore=compare_rasters(frames[-1], endpoint))
    return dict(native_indices=list(range(max(0, len(native["merged"])-2), len(native["merged"]))),
                selected=indices[-2:], terminal_verified=True, layers=pairs)
