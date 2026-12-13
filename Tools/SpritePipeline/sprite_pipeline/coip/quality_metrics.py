"""Independent, read-only measurements on registered rasters and native clocks."""
from __future__ import annotations

import math

import numpy as np
from PIL import Image


def validate_clock(pts, count):
    if (not count or len(pts) != count or
            any(type(t) not in (int, float) or not math.isfinite(t) or t < 0 for t in pts)
            or any(a >= b for a, b in zip(pts, pts[1:]))):
        raise ValueError("原片时间戳必须非负、有限、逐帧严格递增且与帧数一致")


def _mask(value, shape):
    m = np.asarray(value)
    if m.shape != shape:
        raise ValueError("measurement mask must match the stage")
    return m > 0


def compare_rasters(reference: Image.Image, candidate: Image.Image, *, support=None,
                    allowed_sweep=None, tolerance=0, background=None):
    """Score within a fixed support. Separate missing alpha from RGB on common support."""
    if reference.size != candidate.size or reference.mode != "RGBA" or candidate.mode != "RGBA":
        raise ValueError("comparison requires registered RGBA frames")
    a, b = [np.asarray(im, dtype=np.int32) for im in (reference, candidate)]
    roi = np.ones(a.shape[:2], bool) if support is None else _mask(support, a.shape[:2])
    av, bv = (a[..., 3] > 0) & roi, (b[..., 3] > 0) & roi
    common, union = av & bv, av | bv
    extra = bv & ~av
    if allowed_sweep is not None:
        extra &= ~_mask(allowed_sweep, roi.shape)
    rgb = np.abs(a[..., :3] - b[..., :3])
    wrong = common & (rgb.max(axis=2) > tolerance)
    missing = av & ~bv
    y, x = np.where(missing | wrong | extra)
    premul = np.abs(a[..., :3] * a[..., 3:] - b[..., :3] * b[..., 3:]) / 255
    return dict(
        support=int(roi.sum()), common=int(common.sum()), union=int(union.sum()),
        missing=int(missing.sum()), extra=int(extra.sum()), wrong_color=int(wrong.sum()),
        alpha_xor=int((av ^ bv).sum()),
        iou=float(common.sum() / union.sum()) if union.any() else None,
        rgb_mae=float(rgb[common].mean()) if common.any() else None,
        premultiplied_mae=float(premul[union].mean()) if union.any() else None,
        near_background=None if background is None else int(
            (bv & (np.abs(b[..., :3] - background).max(axis=2) <= tolerance)).sum()),
        bounds=[int(x.min()), int(y.min()), int(x.max())+1, int(y.max())+1] if x.size else None,
    )


def contact_band(actor, target, *, direction="right", uncertain=None, min_rows=2):
    """Half-open edges on corresponding scan lines, in the direction of applied force.

    Supply *visible parts*, not predicted hidden pixels. One touching row is ambiguous.
    """
    a, p = (np.asarray(m) > 0 for m in (actor, target))
    if a.ndim != 2 or a.shape != p.shape or direction not in ("right", "left", "down", "up"):
        raise ValueError("invalid contact masks or direction")
    u = np.zeros_like(a) if uncertain is None else _mask(uncertain, a.shape)
    if direction in ("down", "up"):
        a, p, u = a.T, p.T, u.T
    if direction in ("left", "up"):
        a, p, u = a[:, ::-1], p[:, ::-1], u[:, ::-1]
    rows = np.flatnonzero(a.any(axis=1) & p.any(axis=1))
    edge = a.shape[1] - a[rows, ::-1].argmax(axis=1)
    start = p[rows].argmax(axis=1)
    delta = start - edge
    lo = np.minimum(start, edge - 1)
    hi = np.maximum(start, edge - 1)
    uncertain_rows = np.array([u[r, l:h+1].any() for r, l, h in zip(rows, lo, hi)], dtype=bool)
    gaps = delta[~uncertain_rows]
    adjacent = int((gaps == 0).sum())
    status = "unknown"
    if len(gaps) >= min_rows:
        if adjacent >= min_rows:
            status = "adjacent"
        elif np.all(gaps > 0):
            status = "separated"
        elif np.all(gaps < 0):
            status = "overlap"
    return dict(status=status, rows=len(rows), valid=len(gaps), unknown=int(uncertain_rows.sum()),
                shared_edge=adjacent, fraction=adjacent / len(gaps) if len(gaps) else None,
                empty_columns=max(0, int(gaps.min())) if len(gaps) else None,
                max_gap=max(0, int(gaps.max())) if len(gaps) else None,
                penetration=max(0, -int(gaps.min())) if len(gaps) else None)


def response_checks(times, positions, contact, *, direction=1, reversible=False,
                    response=None, delay=None, required=None):
    """Events with missing observations remain unscored. Release never implies a grip."""
    validate_clock(times, len(positions))
    if len(contact) != len(times):
        raise ValueError("missing per-frame contact evidence")
    failures = []
    if not reversible:
        for i, (a, b) in enumerate(zip(positions, positions[1:]), 1):
            if a is not None and b is not None and (b-a)*direction < 0:
                failures.append(dict(index=i, code="reverse"))
    first = next((i for i, c in enumerate(contact) if c == "adjacent"), None)
    if required is not None:
        for i in required:
            if contact[i] == "separated":
                failures.append(dict(index=i, code="lost_contact"))
    latency = None
    if response is not None and first is not None:
        latency = round((times[response]-times[first])*1000, 6)
        if latency < 0 and all(c == "separated" for c in contact[:first]):
            failures.append(dict(index=response, code="early_response"))
        if delay is not None and latency > delay:
            failures.append(dict(index=response, code="late_response"))
    return dict(first_adjacent=first, response=response, latency_ms=latency, failures=failures)
