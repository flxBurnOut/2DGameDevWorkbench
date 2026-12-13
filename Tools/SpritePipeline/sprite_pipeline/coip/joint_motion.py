"""Time-aware pose search with independent visible interaction witnesses."""
from __future__ import annotations

import numpy as np

from .interaction_quality import part_masks
from .interaction_policy import window_indices
from .quality_metrics import contact_band, validate_clock


def second_order(unary, pts, *, smooth, backward, acceleration, boundaries=(), coordinates=None,
                 transition_cost=None):
    """Exact pair-state DP. Positions progress along the ordered primitive, including reverse turns."""
    steps, count = unary.shape
    validate_clock(pts, steps)
    if not count or not np.all(np.isfinite(unary)):
        raise ValueError("expected finite candidate costs")
    if steps == 1:
        return [int(np.argmin(unary[0]))]
    if count**3 * steps > 40_000_000:
        raise ValueError("second-order state budget exceeded")
    q = np.arange(count, dtype=float) if coordinates is None else np.asarray(coordinates, float)
    if q.shape != (count,) or not np.isfinite(q).all():
        raise ValueError("invalid pose coordinates")
    dt = np.diff(pts)
    dt = dt / np.median(dt)
    displacement = q[None, :] - q[:, None]
    def transition(t):
        velocity = displacement / dt[t-1]
        penalty = smooth * np.abs(velocity) + backward * np.maximum(0, -velocity)
        if transition_cost is not None:
            penalty += transition_cost(t, dt[t-1])
        return penalty
    dp = unary[0, :, None] + unary[1, None, :] + transition(1)
    links = []
    for t in range(2, steps):
        previous = displacement / dt[t-2]
        current = displacement / dt[t-1]
        # Bound peak memory to O(K²) for each time slice, retaining pair backpointers.
        back = np.empty((count, count), dtype=np.int32)
        nxt = np.empty_like(dp)
        w = 0 if t in boundaries else acceleration
        for mid in range(count):
            acc = 2*(current[mid, None, :] - previous[:, mid, None]) / (dt[t-2]+dt[t-1])
            matrix = dp[:, mid, None] + w * np.abs(acc)
            back[mid] = np.argmin(matrix, axis=0)
            nxt[mid] = matrix[back[mid], np.arange(count)]
        dp = nxt + transition(t) + unary[t, None, :]
        links.append(back)
    path = [0] * steps
    path[-2], path[-1] = map(int, np.unravel_index(np.argmin(dp), dp.shape))
    for i in range(steps-3, -1, -1):
        path[i] = int(links[i][path[i+1], path[i+2]])
    return path


def solve_registered(costs, original, poses, evidence, pts, *, coordinates, smooth, backward,
                     contact=True, phase=True, acceleration=True):
    """Use only confirmed holds. Lock endpoints, approach, unknown and release to H5."""
    steps, count = costs.shape
    validate_clock(pts, steps)
    held = set(evidence["held"])
    rows = evidence["frames"]
    audit = dict(enabled=True, baseline=list(original), candidates=count, observed_frames=sorted(held),
                 terms=dict(contact=contact, phase=phase, acceleration=acceleration), changed=[])
    if not (contact or phase or acceleration):
        return original, dict(audit, applied=False, reason="baseline")
    if not held:
        return original, dict(audit, applied=False, reason="no_independent_evidence")
    if steps < 3 or count**3 * steps > 40_000_000:
        return original, dict(audit, applied=False, reason="state_budget_or_short_clip")
    dx = np.asarray([pose.dx for pose in poses], dtype=float)
    unary = np.array(costs, dtype=float)
    # A measured contradiction is never outweighed by the interaction prior.
    blocked = costs > costs.min(axis=1, keepdims=True) + .12
    boundaries = set()
    for i, row in enumerate(rows):
        if i and (i in held) != (i-1 in held):
            boundaries.update([i, i+1])
        if i not in held or i in (0, steps-1):
            blocked[i] = np.arange(count) != original[i]
            continue
        if contact:
            unary[i] += .035*np.minimum(4., np.abs(dx-row["hand_dx"]))
            blocked[i] |= np.abs(dx-row["marker_dx"]) > 2
        if phase and row["phase"] == "hold":
            unary[i] += .03*np.minimum(2., np.abs(dx))
        # Keeping the unmodified H5 solution always remains an option.
        blocked[i, original[i]] = False
    unary[blocked] += 1e6

    def slip(t, dt):
        if not contact or t not in held or t-1 not in held:
            return 0.
        movement = rows[t]["hand_dx"]-rows[t-1]["hand_dx"]
        return .025*np.minimum(4., np.abs(dx[None, :]-dx[:, None]-movement)/dt)

    path = second_order(unary, pts, smooth=smooth, backward=backward,
                        acceleration=.012 if acceleration else 0., coordinates=coordinates,
                        boundaries=boundaries if phase else (), transition_cost=slip)
    if any(blocked[i, k] for i, k in enumerate(path)):
        return original, dict(audit, applied=False, reason="visible_pose_conflict")
    changed = [i for i,k in enumerate(path) if original[i] != k]
    return path, dict(audit, applied=True, changed=changed, boundaries=sorted(boundaries) if phase else [])


def touched_rows(actor, prop, direction, unresolved=None):
    """A contact witness is a facing edge pair on a known, visible scan line."""
    a, p = actor, prop
    u = np.asarray(unresolved) > 0 if unresolved is not None else np.zeros_like(a)
    if direction in ("up", "down"):
        a, p, u = a.T, p.T, u.T
    if direction in ("left", "up"):
        a, p, u = a[:, ::-1], p[:, ::-1], u[:, ::-1]
    rows = np.flatnonzero(a.any(axis=1) & p.any(axis=1))
    edge = a.shape[1]-a[rows, ::-1].argmax(axis=1)
    touching = rows[edge == p[rows].argmax(axis=1)]
    return {int(r) for r in touching if not u[r, p[r].argmax()-1:p[r].argmax()+1].any()}


def solve(costs, original, candidates, observations, anchors, kin, pts, *, smooth, backward,
          contact=True, phase=True, acceleration=True, coordinates=None, occluded=None):
    """Use measured actor pixels and pose-dependent receiving parts. No actor writes."""
    steps, count = costs.shape
    validate_clock(pts, steps)
    policy = kin.get("interaction") or {}
    audit = dict(enabled=True, baseline=list(original), candidates=count, observed_frames=[], part_witnesses=[],
                 terms=dict(contact=contact, phase=phase, acceleration=acceleration))
    if not (contact or phase or acceleration):
        return original, dict(audit, applied=False, reason="baseline")
    if steps < 3 or count**3 * steps > 40_000_000:
        return original, dict(audit, applied=False, reason="state_budget_or_short_clip")
    cost = np.array(costs, dtype=float)
    contacts, phases = np.zeros_like(cost), np.zeros_like(cost)
    start, end = policy.get("contact", (0, 1))
    active = set(window_indices((start, end), pts))
    response = policy.get("response")
    # Preserve sparse and ambiguous observations for the original rejection checks.
    boundaries = []
    span = pts[-1]-pts[0]
    time = [(t-pts[0])/span for t in pts]
    for i, t in enumerate(time):
        if phase and i and ((i-1 in active) != (i in active)):
            boundaries.extend([i, i+1])
        if phase and policy:
            if t < (response[0] if response else start):
                phases[i] = .1*np.arange(count)/max(1, count-1)
            elif response and t > response[1]:
                phases[i, 0] = .03
        if not (contact and i in active and kin.get("target_box") and kin.get("effector_box")):
            continue
        frame = observations[i].measured
        a, p, direction, scope = part_masks(frame.actor, frame.prop, anchors, kin)
        observed = contact_band(a, p, direction=direction, uncertain=frame.unresolved)
        if (observed["status"] != "adjacent" or scope.startswith("missing")
                or scope == "silhouette_proxy"):
            continue
        confidence = observed["shared_edge"]/max(1, observed["rows"])
        witnessed = touched_rows(a, p, direction, frame.unresolved)
        if len(witnessed) < 2:
            continue
        audit["observed_frames"].append(i)
        audit["part_witnesses"].append(dict(index=i, scope=scope, direction=direction,
                                            rows=sorted(witnessed), confidence=confidence))
        for k, pose in enumerate(candidates):
            _, target, _, _ = part_masks(frame.actor, pose, anchors, kin, measured_effector=a)
            geometry = contact_band(a, target, direction=direction)
            # A candidate must not evade a reliable observation by losing its handle.
            loss = 1.
            if geometry["valid"] >= 2:
                matching = witnessed & touched_rows(a, target, direction)
                slip = 1 - len(matching)/len(witnessed)
                loss = min(1., .25*(geometry["empty_columns"] + geometry["penetration"])
                           + max(slip, confidence - geometry["fraction"]))
            contacts[i, k] = .12 * confidence * loss
    # Do not use a smooth trajectory to overrule a strong visible contradiction.
    joint = cost + phases + contacts
    joint[cost > cost.min(axis=1, keepdims=True)+.12] += 10
    if occluded is not None:
        # Acceleration alone may bridge missing evidence, never anticipate a visible turn.
        # A declared window without part evidence cannot override a visible pose either.
        flexible = set(occluded) | set(audit["observed_frames"])
        locked = [i for i in range(steps) if i not in flexible or i in (0, steps-1)]
        forbidden = np.arange(count)[None, :] != np.asarray(original)[locked, None]
        joint[locked] += forbidden * 1e6
        audit["occluded"] = sorted(occluded)
        if not flexible:
            return original, dict(audit, applied=False, reason="no_independent_evidence", changed=[])
    path = second_order(joint, pts, smooth=smooth,
                        backward=0 if policy.get("reversible") else backward,
                        acceleration=.012 if acceleration else 0., boundaries=boundaries,
                        coordinates=coordinates)
    # Anchors limit the solution, never fabricate agreement on a rejected frame.
    if occluded is not None and any(path[i] != original[i] for i in locked):
        return original, dict(audit, applied=False, reason="visible_pose_conflict", proposal=path)
    if path[0] != original[0] or path[-1] != original[-1]:
        return original, dict(audit, applied=False, reason="anchor_conflict", proposal=path)
    rows = []
    for t, k in enumerate(path):
        sorted_cost = np.sort(joint[t])
        rows.append(dict(index=t, pose=k, visible=float(cost[t,k]), contact=float(contacts[t,k]),
                         phase=float(phases[t,k]), unary_margin=float(sorted_cost[1]-sorted_cost[0])
                         if count > 1 else None))
    return path, dict(audit, applied=True, changed=[i for i, k in enumerate(path) if original[i] != k],
                      chosen=rows, boundaries=sorted(set(boundaries)))
