"""Negative evidence for direct manipulation. Proximity never certifies a grip."""
from __future__ import annotations


def axis_gap(a, p, direction):
    """An empty gap between visible part bounds, even when scan lines are uncertain."""
    if not a or not p:
        return None
    k = int(direction in ("up", "down"))
    return max(0, a[k]-p[k+2], p[k]-a[k+2])


def order_risks(rows, kin):
    policy = kin.get("interaction") or {}
    motion = kin.get("motion")
    direct = policy.get("contact_first", motion == "hinge_swing")
    first, last = rows[0]["position"], rows[-1]["position"]
    turning = (motion == "hinge_swing" and first is not None and last is not None
               and first * last < 0 and not policy.get("reversible")
               and all(r["span"] and min(r["span"]) == 0 for r in (rows[0], rows[-1])))
    possible, adjacent = None, None
    early, distorted = [], []
    for i, row in enumerate(rows):
        c, x = row["contact"], row["position"]
        if adjacent is None and c["status"] == "adjacent" and row["scope"] != "silhouette_proxy":
            adjacent = i
        if possible is None and (c["status"] in ("adjacent", "overlap") or c["empty_columns"] == 0):
            possible = i
        separated = c["status"] == "separated" or (row.get("axis_gap") or 0) > 0
        moved = ((row["activation"] or 0) >= .5 if motion == "in_place"
                 else x is not None and first is not None and abs(x-first) >= 1)
        if i and direct and moved and separated and possible is None:
            early.append(i)
        # A one-sided leaf flipping about its pivot cannot occupy both sides at once.
        if turning and row["span"] and (min(row["span"]) > 1 or
                                       max(row["span"]) > max(abs(first), abs(last))):
            distorted.append(i)
    return dict(contact_first=direct, first_possible=possible, first_part_edge=adjacent,
                before_contact=early, hinge_envelope=distorted)


def source_review(source, selected):
    """Read-only warnings. Do not let resampling, repair or missing parts clear a source defect."""
    if not source or not source.get("order"):
        return dict(status="unknown", warnings=[], basis="no_track_evidence")
    rows = source["frames"]
    order = source["order"]
    warnings = []

    def flag(code, indices):
        if indices:
            warnings.append(dict(code=code, frames=indices, selected=sorted(set(indices) & set(selected))))

    flag("motion_before_possible_contact", order["before_contact"])
    flag("hinge_envelope", order["hinge_envelope"])
    x = [r["position"] for r in rows]
    if x[0] is not None and x[-1] is not None and abs(x[-1]-x[0]) >= 2:
        flag("abrupt_step", [i for i in range(1, len(x)) if x[i-1] is not None and x[i] is not None
                             and abs(x[i]-x[i-1]) > .5*abs(x[-1]-x[0])])
    onset = source["response"]
    if onset is not None and rows[onset]["activation"] is not None:
        separated = (rows[onset]["contact"]["status"] == "separated" or
                     (rows[onset].get("axis_gap") or 0) > 0)
        flag("separated_at_activation", [onset] if separated else [])
    flag("lost_required_contact", [f["index"] for f in source["failures"] if f["code"] == "lost_contact"])
    return dict(status="review" if warnings else "unverified", warnings=warnings,
                basis="registered_observations", first_part_edge=order["first_part_edge"],
                response=onset, native_frames=len(rows))
