"""Independent visible evidence for an explicitly registered hand and door handle."""
from __future__ import annotations

import numpy as np
from PIL import Image, ImageFilter

from .gates import components
from .interaction_quality import alpha, attachment_mask, bounds, clipped


def _template(hand, rig):
    if hand.mode != "RGBA" or hand.size != rig.parts.body.size or not hand.getbbox():
        raise ValueError("expected a registered hand cutout")
    x, y, r, b = hand.getbbox()
    hx, hy, hr, hb = rig.handle
    if not (max(x,hx) < min(r,hr) and max(y,hy) < min(b,hb)) or (r-x)*(b-y) > 1024:
        raise ValueError("hand registration must meet the initial handle")
    core = np.asarray(hand.getchannel("A").filter(ImageFilter.MinFilter(3))) > 0
    colors, counts = np.unique(np.asarray(hand)[core, :3], axis=0, return_counts=True)
    colors = colors[counts >= 2]
    if not 0 < len(colors) <= 32:
        raise ValueError("missing stable hand material")
    # Discard narrow outlines. Track only the registered operating area and
    # never search around a proposed or observed handle position.
    roi = (x-(r-x), y-(b-y), r+rig.finish.dx+r-x, b+b-y)
    ref = _material(hand, colors, roi)
    if ref.sum() < 4:
        raise ValueError("hand material is not identifiable")
    return colors, roi, ref


def _material(actor, colors, roi):
    support = clipped(alpha(actor), roi)
    rgb = np.asarray(actor, dtype=np.int16)[support, :3]
    mask = np.zeros_like(support)
    mask[support] = np.logical_or.reduce([np.abs(rgb-color).max(axis=1) <= 24 for color in colors])
    return mask


def _palm(layer, template):
    colors, roi, ref = template
    matches = _material(layer.actor, colors, roi) & (np.asarray(layer.unresolved) == 0)
    groups = components(Image.fromarray(matches), max_gap=1)
    if (not groups or not .45*ref.sum() <= len(groups[0]) <= 1.6*ref.sum()
            or (len(groups) > 1 and len(groups[1]) >= .35*ref.sum())):
        return None
    pts = np.asarray(sorted(groups[0]), dtype=int)
    x, y, r, b = bounds(ref)
    if np.ptp(pts[:, 0]) > r-x+2 or np.ptp(pts[:, 1]) > b-y+2:
        return None
    return pts


def _dilate(mask):
    return np.asarray(Image.fromarray(mask.astype(np.uint8)).filter(ImageFilter.MaxFilter(3))) > 0


def _witness(layer, rig, reference, template):
    pts = _palm(layer, template)
    marker = attachment_mask(reference, layer.prop, rig.handle)
    marker &= np.asarray(layer.unresolved) == 0
    box = bounds(marker)
    hx, hy, hr, hb = rig.handle
    if (not box or marker.sum() < 4 or box[1] < hy or box[3] > hb or box[2]-box[0] > hr-hx
            or box[2] < hr-2 or box[2] > hr+rig.finish.dx+1):
        return {"evidence": "unknown", "reason": "handle"}
    if pts is None:
        return {"evidence": "unknown", "reason": "hand"}
    # Only count measured, adjacent pixels near BOTH independent materials.
    skin = np.zeros_like(marker)
    skin[pts[:, 1], pts[:, 0]] = True
    known = np.asarray(layer.unresolved) == 0
    palm = _dilate(skin) & alpha(layer.actor) & known
    metal = _dilate(marker) & alpha(layer.prop) & known
    facing = palm[:, :-1] & metal[:, 1:]
    rows = np.flatnonzero(facing.any(axis=1)).tolist()
    touches = bool(rows or (palm[1:] & metal[:-1]).any() or (palm[:-1] & metal[1:]).any())
    center = pts.mean(axis=0)
    ref_y, ref_x = np.nonzero(template[2])
    hand_dx, hand_dy = float(center[0]-ref_x.mean()), float(center[1]-ref_y.mean())
    marker_dx = box[2]-hr
    residual = marker_dx-hand_dx
    if len(rows) >= 2 and abs(hand_dy) <= 2 and abs(residual) <= 3:
        evidence = "hold"
    elif touches and abs(residual) <= 6:
        evidence = "touch"
    elif not touches and (abs(residual) > 2 or abs(hand_dy) > 2):
        y0, y1 = max(0, min(box[1], int(pts[:, 1].min()))), max(box[3], int(pts[:, 1].max())+1)
        x0, x1 = sorted([box[0], int(pts[:, 0].max())])
        # A complete background column between the two materials is a witness.
        # A narrow strip of unassigned pixels, by itself, is not.
        empty = known & ~alpha(layer.actor) & ~alpha(layer.prop)
        clear = empty[y0:y1, x0:x1+1].all(axis=0).any()
        evidence = "separate" if clear else "unknown"
    else:
        evidence = "unknown"
    return dict(evidence=evidence, hand_dx=round(hand_dx, 4), hand_dy=round(hand_dy, 4),
                marker_dx=marker_dx, residual=round(residual, 4), rows=rows)


def track(observations, rig, hand):
    """No extrapolation through missing evidence. Release needs sustained separation."""
    return track_layers([o.measured for o in observations], rig, hand)


def track_layers(layers, rig, hand):
    template = _template(hand, rig)
    reference = rig.parts.render()
    rows = [_witness(layer, rig, reference, template) for layer in layers]
    first_touch = first_hold = release = None
    held = []
    for i, row in enumerate(rows):
        e = row["evidence"]
        if release is None and e in ("hold", "touch") and first_touch is None:
            first_touch = i
        stable = any(0 <= j < len(rows) and rows[j]["evidence"] == "hold" for j in (i-1,i+1))
        if release is None and e == "hold" and stable:
            if first_hold is None:
                first_hold = i
            held.append(i)
        if (first_hold is not None and release is None and e == "separate" and i+1 < len(rows)
                and rows[i+1]["evidence"] == "separate"):
            release = i
        if release is not None:
            phase = "release" if i == release else "return"
        elif e == "unknown" or (first_hold is not None and i not in held):
            phase = "unknown"
        elif i in held:
            phase = "push" if row["marker_dx"] >= 2 else "hold"
        elif e in ("hold", "touch"):
            phase = "touch"
        else:
            phase = "approach"
        row.update(index=i, phase=phase)
    return dict(first_touch=first_touch, first_hold=first_hold, release=release, held=held,
                unknown=[r["index"] for r in rows if r["phase"] == "unknown"], frames=rows)
