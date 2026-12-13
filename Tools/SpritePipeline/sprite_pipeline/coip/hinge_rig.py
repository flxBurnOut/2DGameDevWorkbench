"""Opt-in registered, vertical hinge study. All coordinates are native pixels.

The visible interval can straddle a thick jamb in a generated transition.
It describes a projection, never a recovered 3D angle. Only the fixed donor
can supply texture. No observed RGB is pasted into the candidate library.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageChops

from .interaction_quality import alpha, attachment_mask, bounds
from .prop_kinematics import PropParts, _registered_surface, hinge_swing, hinge_sweep_candidates
from .stage_ops import place_on_canvas


class _InfeasiblePose(ValueError):
    """Skip a geometric impossibility, never discard a donor validation error."""


@dataclass(frozen=True, order=True)
class Projection:
    left: int
    right: int  # inclusive, including the jamb
    dx: int     # translation of the rigid fittings, independent of panel width


@dataclass(frozen=True)
class HingeRig:
    """Registered inputs supplied explicitly by the author, never guessed from a box."""
    parts: PropParts
    surface: Image.Image
    pivot: int
    finish: Projection
    middle: Projection | None = None

    @property
    def start(self):
        x = self.parts.body.getbbox()[0]
        return Projection(x, self.parts.base.getbbox()[2]-1, 0)

    @property
    def handle(self):
        return self.parts.attachments["handle"].getbbox()

    def panel(self):
        return PropParts(self.parts.base, _registered_surface(self.parts, self.surface), {})

    def render(self, pose: Projection) -> Image.Image:
        """Use the same renderer for authoring a keyframe and reconstructing it."""
        return _render(self, self.panel(), pose)


def _render(rig, panel, pose):
    first, last, pivot = rig.start, rig.finish, rig.pivot
    if not (first.left <= pose.left <= pivot and first.right <= pose.right <= last.right
            and 0 <= pose.dx <= last.dx):
        raise _InfeasiblePose("outside registered sweep")
    if pose == first:
        return rig.parts.render()
    body = Image.new("RGBA", panel.body.size)
    for edge in (pose.left, pose.right):
        if edge == pivot or edge == first.right:
            continue
        projected = hinge_swing(panel, pivot=pivot, extent=edge-pivot)
        body = Image.alpha_composite(body, projected.body)
    if not body.getbbox():
        raise _InfeasiblePose("no projected leaf")
    image = Image.alpha_composite(body, panel.base)
    support = image.getchannel("A")
    for part in rig.parts.attachments.values():
        translated = place_on_canvas(part, image.size, (pose.dx, 0))
        if not ImageChops.darker(support, translated.getchannel("A")).getbbox():
            raise _InfeasiblePose("floating fitting")
        image = Image.alpha_composite(image, translated)
    return image


def visible_interval(prop, rig):
    # Vote only on complete rows outside the fittings. Reject a second leaf
    # separated by background and partial objects entering from the side.
    ref = rig.parts.base
    x, top, r, b = ref.getbbox()
    m = alpha(prop)
    keep = np.zeros(m.shape[0], dtype=bool)
    keep[top:b] = True
    for part in rig.parts.attachments.values():
        _, y0, _, y1 = part.getbbox()
        keep[max(0, y0-1):y1+1] = False
    fixed = np.asarray(ref, dtype=np.int16)[keep, x:r]
    observed = np.asarray(prop, dtype=np.int16)[keep, x:r]
    if len(fixed) < 4 or (np.abs(observed-fixed).max(axis=2) <= 32).mean() < .9:
        return None
    rows = Counter()
    for row in m[keep]:
        xs = np.flatnonzero(row)
        if len(xs) and xs[-1]-xs[0]+1 == len(xs):
            rows[int(xs[0]), int(xs[-1])] += 1
    if not rows:
        return None
    interval, hits = rows.most_common(1)[0]
    # At subpixel edges different scan lines can round to adjacent columns.
    # Require a unique majority AND a tight one-pixel cluster.
    support = sum(n for (lo, hi), n in rows.items()
                  if abs(lo-interval[0]) <= 1 and abs(hi-interval[1]) <= 1)
    if hits * 2 <= len(fixed) or support < .9*len(fixed):
        return None
    return interval


def _observed(rig, observations):
    reference = rig.parts.render()
    target = rig.handle
    first = bounds(attachment_mask(reference, reference, target))
    if not first:
        return
    intervals = [visible_interval(o.measured.prop, rig) for o in observations]
    for i, (o, interval) in enumerate(zip(observations, intervals, strict=True)):
        if not interval or i == 0 or i == len(intervals)-1:
            continue
        if not all(other and max(abs(a-b) for a,b in zip(interval, other)) <= 3
                   for other in (intervals[i-1], intervals[i+1])):
            continue
        marker = attachment_mask(reference, o.measured.prop, target)
        box = bounds(marker)
        if (box is None or marker.sum() < 4 or box[1] < target[1] or box[3] > target[3]
                or box[2]-box[0] > target[2]-target[0]):
            continue
        for offset in (0, -1, 1):
            yield Projection(*interval, box[2]-first[2]+offset)


def library(rig: HingeRig, observations, p0, p1, stationary, *, level=4):
    """C1 separated donors, C2 rigid fittings, C3 declared waypoint, C4 visible support."""
    if type(level) is not int or level not in (1, 2, 3, 4):
        raise ValueError("unknown projection level")
    if ("handle" not in rig.parts.attachments or not rig.parts.body.getbbox()
            or not rig.parts.base.getbbox() or rig.parts.base.getbbox()[0] != rig.pivot
            or rig.parts.body.getbbox()[2] != rig.pivot or rig.finish.left != rig.pivot
            or rig.finish.dx <= 0 or rig.finish.right <= rig.start.right
            or not np.array_equal(alpha(rig.parts.base), np.asarray(stationary) > 0)):
        raise ValueError("expected a registered vertical door opening to the right")
    panel = rig.panel()
    first, last = rig.start, rig.finish
    if last.right-first.left+1 > 256:
        raise ValueError("registered sweep exceeds pose budget")
    if (not np.array_equal(rig.parts.render(), p0) or
            not np.array_equal(_render(rig, panel, last), p1)):
        raise ValueError("rig does not reproduce the registered endpoints")
    if level == 1:
        sweep = hinge_sweep_candidates(rig.parts, pivot=rig.pivot, start_extent=first.left-rig.pivot,
                                       end_extent=last.right-rig.pivot, surface_reference=rig.surface)
        inside = [(Projection(min(rig.pivot, rig.pivot+t), max(first.right, rig.pivot+t), 0), img)
                  for t, img in sweep if first.left-rig.pivot < t < last.right-rig.pivot]
        return [(first, p0.copy()), *inside, (last, p1.copy())]
    poses = {first, last}
    for left in range(first.left+1, rig.pivot):
        poses.add(Projection(left, first.right, left-first.left))
    for right in range(first.right+1, last.right):
        poses.add(Projection(rig.pivot, right, last.dx+right-last.right))
    if level >= 3 and rig.middle is not None:
        _render(rig, panel, rig.middle)
        delta = rig.middle.dx
        if not 0 < delta < last.dx:
            raise ValueError("intermediate fitting must lie between endpoints")
        for i in range(1, delta+1):
            poses.add(Projection(round(first.left + i*(rig.middle.left-first.left)/delta),
                                 round(first.right + i*(rig.middle.right-first.right)/delta), i))
    if level >= 4:
        poses.update(_observed(rig, observations))
    if len(poses) > 256:
        raise ValueError("registered sweep exceeds pose budget")
    results = []
    for pose in sorted(poses, key=lambda v: (v.left+v.right, v.dx, v.left)):
        if pose not in (first, last) and (pose.left, pose.right) in (
                (first.left, first.right), (last.left, last.right)):
            continue
        try:
            image = _render(rig, panel, pose)
        except _InfeasiblePose:
            continue
        results.append((pose, image))
    return results
