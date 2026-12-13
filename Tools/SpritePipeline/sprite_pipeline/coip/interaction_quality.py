"""Shadow quality checks. Never treat repaired layers as evidence of original interaction."""
from __future__ import annotations

import numpy as np
from PIL import Image

from .gates import components

from .contact_order import axis_gap, order_risks, source_review
from .quality_metrics import contact_band, response_checks
from .interaction_policy import window_indices


def alpha(im):
    return np.asarray(im)[..., 3] > 0


def clipped(mask, box):
    dst = np.zeros_like(mask)
    x, y, r, b = box
    dst[max(0, y):max(0, b), max(0, x):max(0, r)] = mask[max(0, y):max(0, b), max(0, x):max(0, r)]
    return dst


def bounds(mask):
    y, x = np.nonzero(mask)
    return [int(x.min()), int(y.min()), int(x.max())+1, int(y.max())+1] if x.size else None


def move_box(box, dx, dy):
    return (box[0]+dx, box[1]+dy, box[2]+dx, box[3]+dy)


def force_direction(a, b, kin):
    # Actor side and displacement sign are independent (pulling vs pushing).
    vertical = abs(kin.get("amount_y", 0)) > abs(kin.get("amount", 0))
    if kin.get("motion") == "hinge_swing":
        vertical = kin.get("axis") == "horizontal"
    if kin.get("motion") in ("rotate_2d", "in_place"):
        vertical = abs(a[1]+a[3]-b[1]-b[3]) > abs(a[0]+a[2]-b[0]-b[2])
    k = int(vertical)
    before = a[k]+a[k+2] <= b[k]+b[k+2]
    return ("down" if before else "up") if vertical else ("right" if before else "left")


def follow_effector(actor, reference, box, direction):
    """Track a small part by its own observed colors, independent of any prop pose."""
    stage, origin = actor.getbbox(), reference.getbbox()
    live = alpha(actor)
    if not stage or not origin:
        return np.zeros_like(live)
    edge = 2 if direction == "left" else 0
    projected = move_box(box, stage[edge]-origin[edge], stage[3]-origin[3])
    template = np.asarray(reference)[box[1]:box[3], box[0]:box[2]]
    support = template[..., 3] > 0
    if not support.any():
        return np.zeros_like(live)
    if support.sum() > 1024 or box == origin:
        return clipped(live, projected)
    # Displacement is measured from the actor, never from the candidate handle.
    rgb = np.asarray(actor).astype(np.int16)
    h, w = support.shape
    seeds = {projected[:2]}
    if direction in ("right", "left"):
        tip = 2 if direction == "right" else 0
        seeds.add((box[0]+stage[tip]-origin[tip], projected[1]))
    options = []
    for x, y in {(sx+u, sy+v) for sx, sy in seeds for u in range(-2, 3) for v in range(-2, 3)}:
        if x < 0 or y < 0 or x+w > live.shape[1] or y+h > live.shape[0]:
            continue
        tile = rgb[y:y+h, x:x+w]
        match = support & (tile[..., 3] > 0) & (np.abs(tile[..., :3]-template[..., :3]).max(axis=2) <= 22)
        options.append((int(match.sum()), -abs(x-projected[0])-abs(y-projected[1]), x, y))
    if not options:
        return np.zeros_like(live)
    count, _, x, y = max(options)
    if count < .5*support.sum():
        return np.zeros_like(live)
    selected = np.zeros_like(live)
    selected[y:y+h, x:x+w] = live[y:y+h, x:x+w] & support
    return selected


def attachment_mask(ref, prop, target):
    """Accept exclusive material with bounded codec drift. Reject duplicate handles."""
    inside = clipped(alpha(ref), target)
    rgb = np.asarray(ref)[..., :3].astype(np.int16)
    colors = np.unique(rgb[inside], axis=0)
    other = np.unique(rgb[alpha(ref) & ~inside], axis=0)
    live = np.asarray(prop)[..., :3].astype(np.int16)
    mask = np.zeros_like(inside)
    if len(colors) > 64:
        return mask
    for color in colors:
        # A competing material within twice the tolerance cannot identify the part.
        if len(other) and (np.abs(other-color).max(axis=1) <= 32).any():
            continue
        mask |= (np.abs(live-color).max(axis=2) <= 16)
    mask &= alpha(prop)
    if mask.sum() > 2*inside.sum():
        return np.zeros_like(mask)
    groups = components(Image.fromarray(mask), max_gap=1)
    if not groups or (len(groups) > 1 and len(groups[1]) >= max(2, .25*len(groups[0]))):
        return np.zeros_like(mask)
    result = np.zeros_like(mask)
    for x, y in groups[0]:
        result[y, x] = True
    return result


def projecting_handle(prop, reference, stationary, target, pivot):
    """Evidence for a vertical door whose registered handle projects past its jamb.

    Only a narrow, material-supported overhang can explain a two-sided outline.
    Leave the original silhouette measurements and all timing checks intact.
    """
    if stationary is None or not target or len(target) != 4:
        return False
    w, h = prop.size
    if any(type(u) is not int for u in (*target, pivot)):
        return False
    x, y, r, b = target
    if not (0 <= x < r <= pivot < w and 0 <= y < b <= h):
        return False
    fixed = alpha(stationary)
    ref_panel = alpha(reference) & ~fixed
    panel_box = bounds(ref_panel)
    if not panel_box or 4*(b-y) > panel_box[3]-panel_box[1]:
        return False
    # Require visible frame material on the pivot outside the hardware band.
    axis = fixed[:, pivot].copy()
    axis[y:b] = False
    if not axis.any():
        return False
    actual = np.asarray(prop, dtype=np.int16)[axis, pivot]
    expected = np.asarray(stationary, dtype=np.int16)[axis, pivot]
    if (np.abs(actual - expected).max(axis=1) <= 32).mean() < .9:
        return False
    marker = attachment_mask(reference, prop, target)
    box = bounds(marker)
    if not box or box[1] < y or box[3] > b or box[2]-box[0] > r-x+1:
        return False
    # No second leaf, stray pixels or second handle may hide behind the exemption.
    moving = alpha(prop) & ~fixed
    left = moving[:, :pivot]
    if not left.any() or not moving[:, pivot+1:].any():
        return False
    support = np.zeros_like(moving)
    support[y:b, max(0,box[0]-1):box[2]+1] = True
    if np.any(left & ~support[:, :pivot]):
        return False
    # Every projecting column must have a brass witness within one outline pixel.
    seen = np.any(marker, axis=0)
    covered = seen.copy()
    covered[1:] |= seen[:-1]
    covered[:-1] |= seen[1:]
    return bool(np.all(covered[:pivot][left.any(axis=0)]))


def part_masks(actor, prop, anchors, kin, *, measured_effector=None):
    """Follow anchor boxes on visible support. Missing part registration stays a proxy."""
    a, p = alpha(actor), alpha(prop)
    ref_a, ref_p = anchors["actor-start"], anchors["prop-start"]
    ab, pb = ref_a.getbbox(), ref_p.getbbox()
    effector, target = kin.get("effector_box"), kin.get("target_box")
    direction = force_direction(effector or ab, target or pb, kin)
    scope = "silhouette_proxy"
    if effector and target:
        # Full silhouettes from unbound Event references cannot witness a particular grip.
        if (("effector_part" in kin and not kin["effector_part"] and tuple(effector) == ab)
                or ("target_part" in kin and not kin["target_part"] and tuple(target) == pb)):
            return a, p, direction, scope
        scope = "projected_boxes"
        a = (follow_effector(actor, ref_a, tuple(effector), direction)
             if measured_effector is None else measured_effector)
        if kin.get("motion") == "translate":
            stationary = anchors.get("stationary")
            fixed = alpha(stationary) if stationary is not None else np.zeros_like(p)
            initial, current = bounds(alpha(ref_p) & ~fixed), bounds(p & ~fixed)
            if current and initial:
                target = move_box(target, current[0]-initial[0], current[1]-initial[1])
            else:
                scope = "missing_moving_part"
                p = np.zeros_like(p)
        elif kin.get("motion") in ("rotate_2d", "hinge_swing"):
            # Only colors exclusive to the declared attachment can identify it after turning.
            p = attachment_mask(ref_p, prop, target)
            target = bounds(p)
            scope = "attachment_colors" if target else "missing_attachment"
        if target:
            p = clipped(p, target)
        if not a.any():
            scope = "missing_effector"
    return a, p, direction, scope


def source_diagnostics(frames, pts):
    # Coarse checks work even with no tracking model. Stillness can be intentional.
    repeats, changes = [], []
    prev = None
    for i, frame in enumerate(frames):
        rgb = np.asarray(frame)[..., :3]
        if prev is not None:
            diff = np.any(rgb != prev, axis=2)
            if not diff.any():
                repeats.append(i)
            changes.append(int(diff.sum()))
        prev = rgb
    return dict(pts=list(pts), frames=len(frames), repeated=repeats, changed_pixels=changes,
                peak_change_frame=int(np.argmax(changes))+1 if any(changes) else None)


def change_support(p0, p1):
    """Prefer high-contrast persistent material over codec noise and moving outlines."""
    a, b = np.asarray(p0, dtype=np.int16), np.asarray(p1, dtype=np.int16)
    return ((a[..., 3] > 0) & (b[..., 3] > 0)
            & (np.abs(a[..., :3]-b[..., :3]).max(axis=2) >= 48))


def inspect_sequence(layers, anchors, kin, pts):
    policy = kin.get("interaction") or {}
    required = window_indices(policy["contact"], pts) if policy.get("contact") else []
    stationary = anchors.get("stationary")
    p0, p1 = anchors["prop-start"], anchors["prop-end"]
    fixed = alpha(stationary) if stationary is not None else np.zeros(p0.size[::-1], bool)
    motion = kin.get("motion", "in_place")
    axis = int(kin.get("axis") == "horizontal" if motion == "hinge_swing"
               else abs(kin.get("amount_y", 0)) > abs(kin.get("amount", 0)))
    amount = kin.get("amount_y" if motion == "translate" and axis else "amount", 0)
    pivot = kin.get("pivot")
    initial = bounds(alpha(p0) & ~fixed)
    changed = change_support(p0, p1)
    rows, statuses, positions, activated = [], [], [], []
    for i, layer in enumerate(layers):
        a, p, d, scope = part_masks(layer.actor, layer.prop, anchors, kin)
        contact = contact_band(a, p, direction=d, uncertain=layer.unresolved)
        statuses.append(contact["status"] if scope != "silhouette_proxy" else "unknown")
        moving = alpha(layer.prop) & ~fixed
        box = bounds(moving)
        position, sides, color = None, None, None
        if motion == "translate" and box and initial:
            position = box[axis] - initial[axis]
        if motion == "hinge_swing" and pivot and box:
            sides = [max(0, pivot[axis]-box[axis]), max(0, box[axis+2]-1-pivot[axis])]
            position = sides[1] - sides[0]
        if motion == "rotate_2d" and pivot and box:
            y, x = np.nonzero(moving)
            position = round(float(np.degrees(np.arctan2(y.mean()-pivot[1], x.mean()-pivot[0]))), 4)
        if motion == "in_place" and changed.any():
            active = changed & alpha(layer.prop)
            if active.any():
                expected = np.asarray(p1)[active, :3].astype(int)
                old = np.asarray(p0)[active, :3].astype(int)
                now = np.asarray(layer.prop)[active, :3].astype(int)
                color = round(float((np.abs(now-expected).sum(1) + 16 < np.abs(now-old).sum(1)).sum()
                                    / changed.sum()), 6)
        positions.append(position)
        activated.append(color is not None and color >= .5)
        rows.append(dict(index=i, pts=pts[i], scope=scope, direction=d, contact=contact,
                         position=position, bounds=box, span=sides, activation=color,
                         axis_gap=axis_gap(bounds(a), bounds(p), d),
                         outline_gap=axis_gap(layer.actor.getbbox(), layer.prop.getbbox(), d),
                         required=i in required))
    if motion == "rotate_2d":
        valid = [i for i, v in enumerate(positions) if v is not None]
        angles = np.unwrap([positions[i] for i in valid], period=360)
        for i, angle in zip(valid, angles):
            positions[i] = rows[i]["position"] = float(angle)
    if motion == "in_place":
        response = next((i for i in range(len(rows)-1) if activated[i] and activated[i+1]), None)
    else:
        response = next((i for i, v in enumerate(positions) if v is not None and positions[0] is not None
                         and abs(v-positions[0]) >= 1), None)
    result = response_checks(pts, positions, statuses, direction=-1 if amount < 0 else 1,
                             reversible=policy.get("reversible", True), response=response,
                             delay=policy.get("max_delay_ms"), required=required)
    order = order_risks(rows, kin)
    if (motion == "hinge_swing" and axis == 0 and pivot and kin.get("experiments", {}).get("hinge_panel")
            and initial and initial[2] <= pivot[0] and kin.get("target_box")):
        for i in order["hinge_envelope"]:
            rows[i]["projecting_handle"] = projecting_handle(
                layers[i].prop, p0, stationary, kin["target_box"], pivot[0])
    if policy.get("contact_first") is False:
        result["failures"] = [f for f in result["failures"] if f["code"] != "early_response"]
    if policy.get("contact_first") and order["before_contact"] and not any(
            f["code"] == "early_response" for f in result["failures"]):
        first = order["before_contact"][0]
        if rows[first]["scope"] != "silhouette_proxy" and rows[first]["contact"]["status"] == "separated":
            result["failures"].append(dict(index=first, code="early_response"))
    window = policy.get("response")
    if window and response is not None and response not in window_indices(window, pts):
        result["failures"].append(dict(index=response, code="response_window"))
    return dict(**result, order=order, frames=rows, unknown=sum(v == "unknown" for v in statuses),
                required=required, unobserved=[i for i in required if statuses[i] == "unknown"])


def quality_report(source, candidate, actual, *, branch, reasons, slots, dual):
    failures = []
    for name, seq in (("source", source), ("delivered", actual)):
        if seq is not None:
            failures.extend(dict(scope=name, **v) for v in seq["failures"])
    for reason in reasons:
        failures.append(dict(scope="layers", code=reason))
    interaction = "unknown"
    if any(f["scope"] != "layers" and f["code"] != "reverse" for f in failures):
        interaction = "fail"
    elif actual and actual["required"] and all(
            seq and all(seq["frames"][i]["contact"]["status"] == "adjacent"
                        and seq["frames"][i]["scope"] != "silhouette_proxy"
                        for i in seq["required"]) for seq in (source, actual)):
        interaction = "adjacent_only"
    return dict(mode="shadow", applied_to_measured_tracks=False, source=source, candidate=candidate,
                delivered=actual, branch=branch, source_indices=slots, findings=failures,
                source_review=source_review(source, slots),
                dimensions=dict(engineering="pending_readback", layers="fail" if not dual else "legacy_gate_pass",
                                motion="fail" if any(f["code"] == "reverse" for f in failures) else "unknown",
                                interaction=interaction))
