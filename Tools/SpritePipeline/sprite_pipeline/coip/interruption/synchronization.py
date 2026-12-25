"""Preview a permanent switch jointly with source images and a retained RGBA layer."""
from __future__ import annotations

from fractions import Fraction
from functools import lru_cache
from math import ceil

from ..interaction_policy import InterruptionPolicy
from .evidence import AnalysisLimit, Evidence
from .travel import Span, Travel, combine, display_slot


def question(rows, positions, decide, error: int):
    """Find a single binary reading for which *both* answers admit a plan.

    Feasibility is hereditary on subsets of paths. For each time, find the
    largest feasible prefix and suffix of distinct coordinates. Their first
    excluded coordinates bound the cut. Their midpoint maximizes symmetric
    error tolerance. Equality at the error limit is deliberately rejected.
    """
    best = None
    for t, row in enumerate(rows):
        groups = {}
        for q, span in row.items():
            x = positions[q]
            groups[x] = combine((groups[x], span)) if x in groups else span
        xs = sorted(groups)
        if len(xs) < 2:
            continue

        def first_blocked(coords):
            joined = None
            for x in coords:
                joined = groups[x] if joined is None else combine((joined, groups[x]))
                if decide(joined) is None:
                    return x
            raise ValueError("A direct decision must precede a question")

        alpha, beta = first_blocked(xs), first_blocked(reversed(xs))
        gap = alpha - beta
        if gap <= 2 * error or (best is not None and gap <= best["strict_error_mpx"] * 2):
            continue
        # Cover every reading error strictly below gap/2, not just the
        # configured error. A true pose may occur on both branches.
        twice_cut = alpha + beta
        below = combine(groups[x] for x in xs if x < alpha)
        above = combine(groups[x] for x in xs if x > beta)
        no, yes = decide(below), decide(above)
        if no is not None and yes is not None:
            best = dict(frame=t, comparator=">=", cut_mpx=twice_cut / 2, strict_error_mpx=gap / 2,
                        no=no, yes=yes)
    return best


def slot_question(world: Travel, data: Evidence, slots: int, error: int):
    """Can one edge reading settle the source slot, including never?"""
    def fixed(span):
        a, b = (display_slot(t, len(world.prefix), slots) for t in span)
        return dict(slot=None if a == slots else a) if a == b else None

    if fixed(world.span) is not None or "slot" in world.witnesses:
        return None
    return question(world.conditioned, data.progress, fixed, error)


def _peak(progress, indices):
    return max(abs(progress[i] - progress[j]) for i, j in zip(indices, indices[1:]))


def _selection(domains, progress, base, cap, radius, bits, required, budget):
    """Minimize total movement, then edited slots, at a fixed maximum shift."""
    costs = {(-1, 0): (0, 0, ())}
    for center, candidates in zip(base, domains):
        after = {}
        for x in candidates:
            d = abs(center - x)
            if d > radius:
                continue
            budget[0] -= len(costs)
            if budget[0] < 0:
                raise AnalysisLimit("schedule_limit")
            for (y, seen), prev in costs.items():
                if y >= x or (y >= 0 and abs(progress[x] - progress[y]) > cap):
                    continue
                # Two paths ending at x may have covered different critical
                # events. Keep both until their remaining obligations match.
                key = x, seen | bits[x]
                cost = prev[0] + d, prev[1] + int(d > 0), prev[2] + (x,)
                if key not in after or cost < after[key]:
                    after[key] = cost
        if not after:
            return None
        costs = after
    return costs.get((len(progress) - 1, required))


def synchronize(world: Travel, data: Evidence, policy: InterruptionPolicy,
                base: tuple[int, ...], progress: tuple[int, ...], excluded=(), groups=()):
    """One second of equally spaced native PTS and a fixed display rate.

    For every feasible crossing a..b, the issue tick must be in [b,a+lag].
    Before that slot both the chosen source frame and its retained prop must
    be pre-switch for every path. Afterwards both must be post-switch.
    """
    n, slots = len(progress), len(base)
    hz = policy.physics_hz
    marks = [Fraction(ceil(Fraction(k * hz, slots)), hz) for k in range(slots)]
    lag = Fraction(policy.max_lag_ms, 1000)
    threshold = data.threshold
    cap = _peak(progress, base)
    blocked = set(excluded)
    bits = [sum(1 << j for j, group in enumerate(groups) if x in group) for x in range(n)]
    required = (1 << len(groups)) - 1
    budget = [4_000_000]  # Shared across both possible answers and all candidate cuts.
    calls = 0

    @lru_cache(maxsize=None)
    def decide(span: Span):
        nonlocal calls
        calls += 1
        if calls > 512:
            raise AnalysisLimit("schedule_limit")
        a, b = span
        if a < n and b == n:
            return None
        start, stop = Fraction(a, n - 1), Fraction(b, n - 1)
        best = None
        for issue in ([slots] if a == n else range(slots)):
            if issue < slots and not stop <= Fraction(issue, slots) <= marks[issue] <= start + lag:
                continue
            domains = []
            for k in range(slots):
                domains.append([x for x, p in enumerate(progress) if x not in blocked
                                and (k > 0 or x == 0) and (k < slots - 1 or x == n - 1)
                                and ((x < a and p < threshold) if k < issue
                                     else (x >= b and p >= threshold))])
            if not all(domains):
                continue
            # Minimax first. Keeping only the cheapest prefix while the
            # maximum is still free can discard the optimal continuation.
            lo, hi = -1, n - 1
            selection = _selection(domains, progress, base, cap, hi, bits, required, budget)
            if selection is None:
                continue
            while lo + 1 < hi:
                mid = (lo + hi) // 2
                path = _selection(domains, progress, base, cap, mid, bits, required, budget)
                if path is None:
                    lo = mid
                else:
                    hi, selection = mid, path
            total, edits, path = selection
            choice = hi, total, edits, issue, path
            if best is None or choice < best:
                best = choice
        if best is None:
            return None
        radius, _, edits, issue, path = best
        fire = issue < slots
        return dict(native_range=[a, b] if fire else [None, None], issue_slot=issue if fire else None,
                    physics_tick=int(marks[issue] * hz) if fire else None,
                    worst_lag_ms=str((marks[issue] - start) * 1000) if fire else "0",
                    indices=list(path), changed_slots=edits, max_shift=radius,
                    peak_jump_mpx=_peak(progress, path))

    direct = decide(world.span)
    meta = dict(original_peak_jump_mpx=cap, excluded_indices=sorted(blocked))
    if direct is not None:
        return dict(meta, action="direct", plan=direct)
    ask = question(world.conditioned, data.progress, decide, policy.answer_error_mpx)
    if ask is not None:
        return dict(meta, action="ask", question=ask)
    return dict(meta, action="review", reason="no_safe_schedule")
