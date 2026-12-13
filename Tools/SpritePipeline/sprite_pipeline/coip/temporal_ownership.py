"""Conservative delivery-only edits. Never use an earlier edit as a temporal vote."""
from __future__ import annotations

import numpy as np
from PIL import Image, ImageFilter

from .dual_track import Observation
from .gates import palette
from .sam_bridge import VisibleLayers


def expand(mask):
    return np.asarray(Image.fromarray(mask.astype(np.uint8)).filter(ImageFilter.MaxFilter(3))) > 0


def shifted(arr, dx, dy):
    h, w = arr.shape[:2]
    out = np.zeros_like(arr)
    if abs(dx) < w and abs(dy) < h:
        out[max(0, dy):min(h, h+dy), max(0, dx):min(w, w+dx)] = (
            arr[max(0, -dy):min(h, h-dy), max(0, -dx):min(w, w-dx)])
    return out


def nearest(rgb, colors):
    # No pairwise image-sized color matrix.
    return np.array([np.sqrt(((colors - point) ** 2).sum(axis=1).min()) for point in rgb])


def registered_shift(previous, current):
    options = []
    for dx in range(-3, 4):
        for dy in range(-2, 3):
            ref = shifted(previous, dx, dy)
            # Count clipped pixels as unmatched.
            inter = int((ref & current).sum())
            total = int(previous.sum() + current.sum()) - inter
            options.append((inter / max(1, total), -abs(dx)-abs(dy), dx, dy))
    score, _, dx, dy = max(options)
    return (dx, dy) if score >= .65 else None


def anchor_support(a0, a1, member, fg, *, terminal):
    """Only identical, translated endpoint material can witness a long dropout."""
    if a1 is None or not member.any():
        return None
    first, last = a0.getbbox(), a1.getbbox()
    if not first or not last or not np.array_equal(np.asarray(a0.crop(first)), np.asarray(a1.crop(last))):
        return None
    y, x = np.where(member)
    ref = np.asarray(a1)
    if not terminal:
        dx = round((int(x.min())+int(x.max())+1-last[0]-last[2])/2)
        dy = int(y.max())+1-last[3]
        delta = registered_shift(shifted(ref[..., 3] > 0, dx, dy), member)
        if delta is None:
            return None
        ref = shifted(ref, dx+delta[0], dy+delta[1])
    support = ref[..., 3] > 0
    common = support & member
    match = np.abs(ref[..., :3].astype(np.int16)-fg[..., :3]).max(axis=2) <= 12
    if (common.sum() < .75*(support | member).sum() or
            (common & match).sum() < .65*common.sum()):
        return None
    return support & match


def restore_visible(observations, protected, a0, p0, p1, stationary, *, allow_prop, a1=None):
    """Restore current colors with independent frozen witnesses, without temporal recursion."""
    refs = [np.asarray(sorted(colors), dtype=np.float32)
            for colors in (palette(a0), palette(p0) | palette(p1))]
    if not all(v.size for v in refs):
        raise ValueError("visible references required")
    raw = [(np.asarray(v.measured.actor), np.asarray(v.measured.prop)) for v in observations]
    static = np.asarray(stationary)[..., 3] > 0 if stationary is not None else np.zeros(a0.size[::-1], bool)
    static &= np.all(np.asarray(p0) == np.asarray(p1), axis=2)
    output, records = [], []
    for i, obs in enumerate(protected):
        terminal = i == len(raw)-1
        if i == 0 or (terminal and a1 is None):
            output.append(obs)
            continue
        layer = obs.measured
        unknown = np.array(layer.unresolved)
        fg = np.asarray(obs.foreground)
        images = [np.array(layer.actor), np.array(layer.prop)]
        present = [im[..., 3] > 0 for im in images]
        raw_missing = np.asarray(observations[i].measured.unresolved) > 0
        # Restrict work to current visible evidence. Exclude real openings and hidden fills.
        unowned = raw_missing & (unknown > 0) & (fg[..., 3] > 0) & ~present[0] & ~present[1]
        proposed, witnesses = [], []
        for owner in (0, 1):
            member = raw[i][owner][..., 3] > 0
            votes = np.full((*member.shape, 2), -1, dtype=int)
            witnesses.append(votes)
            near = expand(member)
            # Only reassess mislabeled prop material with strong actor evidence away from static hardware.
            misowned = (present[1] & ~static & near) if owner == 0 and allow_prop else np.zeros_like(member)
            candidates = near & (unowned | misowned)
            if owner == 1 and (not allow_prop or terminal):
                candidates[:] = False
            if not candidates.any():
                proposed.append(np.zeros_like(member))
                continue
            rgb = fg[candidates, :3].astype(np.float32)
            own, other = nearest(rgb, refs[owner]), nearest(rgb, refs[1-owner])
            # At the exact endpoint both registered anchors must still agree below.
            margin = 10 if terminal else 16
            candidates[candidates] = (own <= 24) & (own+margin < other)
            if not terminal:
                for side, sign in enumerate((-1, 1)):
                    for distance in range(1, 4):
                        j = i + sign*distance
                        if not 0 <= j < len(raw) or not (candidates & (votes[..., side] == -1)).any():
                            break
                        neighbor = raw[j][owner]
                        delta = registered_shift(neighbor[..., 3] > 0, member)
                        if delta is None:
                            break
                        aligned = shifted(neighbor, *delta)
                        if owner == 1:
                            aligned[static] = neighbor[static]
                        valid = (aligned[..., 3] > 0) & (
                            np.abs(aligned[..., :3].astype(np.int16)-fg[..., :3]).max(axis=2) <= 20)
                        # Longer votes are limited to unowned material. A conflicting
                        # visible observation must not be skipped to find a better match.
                        if distance > 1:
                            valid &= unowned & (a1 is not None) & ~static
                        take = candidates & valid & (votes[..., side] == -1)
                        votes[take, side] = j
                        votes[(aligned[..., 3] > 0) & (votes[..., side] == -1), side] = -2
            accepted = (votes >= 0).all(axis=2)
            if owner == 0 and (candidates & ~accepted & unowned).any():
                support = anchor_support(a0, a1, member, fg, terminal=terminal)
                if support is not None:
                    anchored = candidates & ~accepted & unowned & support & ~static
                    votes[anchored] = -1
                    accepted |= anchored
            candidates &= accepted
            if owner == 1:
                # Do not lock visible stationary material across a moving silhouette.
                swept = np.zeros_like(static)
                for j in (i-1, i, i+1):
                    swept |= raw[j][0][..., 3] > 0
                candidates &= ~((static & expand(swept)) | present[0])
            proposed.append(candidates)
        for owner, mask in enumerate(proposed):
            mask = mask & ~proposed[1-owner]
            if not mask.any():
                continue
            images[owner][mask] = fg[mask]
            images[1-owner][mask] = 0
            unknown[mask] = 0
            for y, x in zip(*np.where(mask)):
                records.append(dict(index=i, x=int(x), y=int(y), source="current_foreground",
                                    from_owner="prop" if present[1][y, x] else "unresolved",
                                    to_owner=("actor", "prop")[owner],
                                    witnesses=(witnesses[owner][y, x].tolist()
                                               if witnesses[owner][y, x, 0] >= 0 else []),
                                    evidence=("native" if witnesses[owner][y, x, 0] >= 0
                                              else "matching_actor_anchors")))
        output.append(Observation(obs.foreground, VisibleLayers(
            Image.fromarray(images[0]), Image.fromarray(images[1]), Image.fromarray(unknown))))
    return output, records
