"""Opt-in, offline diagnostic for a one-way interaction during interruption."""
from __future__ import annotations

from math import isfinite
from typing import Literal

from pydantic import Field, model_validator

from ..contracts import Contract
from ..interaction_policy import InterruptionPolicy
from .evidence import AnalysisLimit, Coordinate, Evidence, Index
from .synchronization import slot_question, synchronize
from .travel import display_slot, solve


class Replay(Contract):
    """Numerical replay, without media, paths, event identity or provider calls."""

    evidence: Evidence
    policy: InterruptionPolicy = Field(default_factory=InterruptionPolicy)
    source_indices: tuple[Index, ...] = Field(min_length=8, max_length=8)
    # Progress must be verified independently on every retained native prop.
    retained_mpx: tuple[Coordinate, ...] | None = None
    excluded_indices: tuple[Index, ...] = ()
    # Up to eight sampling events and one independently witnessed contact.
    required_groups: tuple[tuple[Index, ...], ...] = Field(default=(), max_length=9)
    blocked: Literal["merged_only", "unverified_layer", "unsupported_clock",
                     "sampling_review", "unsupported_branch"] | None = None

    @model_validator(mode="after")
    def check(self):
        n = len(self.evidence.admitted)
        base = self.source_indices
        if base[0] or base[-1] != n - 1 or any(a > b for a, b in zip(base, base[1:])):
            raise ValueError("播放索引必须按顺序覆盖首尾帧")
        if any(x >= n for x in self.excluded_indices):
            raise ValueError("风险帧超出原生时间轴")
        if any(not set(base).intersection(group) or any(x >= n for x in group)
               for group in self.required_groups):
            raise ValueError("原选帧必须覆盖每个有效事件组")
        if self.retained_mpx is not None:
            if self.blocked or len(self.retained_mpx) != n:
                raise ValueError("物件图层与原生时间轴或交付分支不一致")
            if not set(self.retained_mpx).issubset(self.evidence.progress):
                raise ValueError("物件位置不在候选库中")
        return self


def unavailable(indices, reason):
    return dict(version=1, mode="shadow", status="experimental", applied_to_measured_tracks=False,
                applied_to_playback=False, source_indices=list(indices),
                decision="unavailable", reason=reason,
                synchronization=dict(action="review", reason=reason))


def clock_unsupported(
    indices,
    *,
    pts=None,
    hold_ticks=None,
    base_hz=None,
    total_ticks=None,
    clock_version=None,
    duration_seconds=None,
):
    """Gate non-1s or variable-hold / v2 clocks before invoking the legacy 1s observer (R2-M1, CR-L1).

    Always returns `status="experimental"` + `unavailable(indices, "unsupported_clock")`
    for compatibility with `asset-packages.mjs` and `client.ts`.
    """
    # Any v2 variable-clock package (even with equal holds) is outside the legacy 1s scalar observer.
    if clock_version is not None or (hold_ticks is not None and (base_hz == 24 or total_ticks in (24, 48))):
        return unavailable(indices, "unsupported_clock")
    if hold_ticks is not None:
        holds = list(hold_ticks)
        if len(holds) != 8 or any(type(h) is not int or h < 1 for h in holds) or len(set(holds)) > 1:
            return unavailable(indices, "unsupported_clock")
        ticks = sum(holds) if total_ticks is None else int(total_ticks)
        if base_hz is not None and ticks != int(base_hz):
            return unavailable(indices, "unsupported_clock")
    if duration_seconds is not None:
        # Genuine 1s 24Hz clips present as 24/24 s (1.0s) or 25/24 s (1.0417s).
        dur = float(duration_seconds)
        if not isfinite(dur) or min(abs(dur - 1.0), abs(dur - 25 / 24)) > 1e-5:
            return unavailable(indices, "unsupported_clock")
    if pts is not None:
        if len(pts) < 2:
            return unavailable(indices, "unsupported_clock")
        span = float(pts[-1]) - float(pts[0])
        step = span / max(1, len(pts) - 1)
        # Allow both 24-frame 1s clips (span=23/24 s) and 25-frame 1s clips (span=1.0 s), while rejecting 2s clips.
        if not isfinite(span) or min(abs(span - 1.0), abs(span + step - 1.0)) > 1e-5:
            return unavailable(indices, "unsupported_clock")
    return None


def analyze(replay: Replay) -> dict:
    """Compute conditional diagnostics. No issue slot is a playback instruction."""
    data, policy, base = replay.evidence, replay.policy, replay.source_indices
    n, slots = len(data.admitted), len(base)
    # A completely unobserved interaction is different from observed zero
    # forward travel. Keep the underlying readings available for review.
    if not any(data.hand_mpx[t - 1] is not None and data.hand_mpx[t] is not None
               and (data.gap_mpx[t - 1] is not None or data.gap_mpx[t] is not None)
               for t in range(1, n)):
        return dict(unavailable(base, "insufficient_observation"), replay=replay.model_dump(mode="json"))
    try:
        world = solve(data, policy, slots)
    except AnalysisLimit as exc:
        return dict(unavailable(base, str(exc)), replay=replay.model_dump(mode="json"))

    result = dict(version=1, mode="shadow", status="experimental", applied_to_measured_tracks=False,
                  applied_to_playback=False, source_indices=list(base),
                  replay=replay.model_dump(mode="json"), threshold_mpx=data.threshold)
    if world is None:
        return dict(result, decision="conflict",
                    synchronization=dict(action="review", reason="conflict"))

    a, b = world.span
    decision = "no" if a == n else "maybe" if b == n else "yes"
    first, last = (None if t == n else t for t in (a, b))
    lo, hi = (None if t == n else display_slot(t, n, slots) for t in (a, b))
    blocked = replay.blocked
    if not blocked and any(x == y for x, y in zip(base, base[1:])):
        blocked = "repeated_frame"
    if blocked or replay.retained_mpx is None:
        sync = dict(action="review", reason=blocked or "unverified_layer")
    else:
        try:
            sync = synchronize(world, data, policy, base, replay.retained_mpx,
                               replay.excluded_indices, replay.required_groups)
        except AnalysisLimit as exc:
            sync = dict(action="review", reason=str(exc))
    return dict(result, decision=decision, lower_mpx=world.prefix[-1][0],
                upper_mpx=world.prefix[-1][1], prefix_mpx=world.prefix,
                native_range=[first, last], slot_range=[lo, hi],
                slot_fixed=lo is not None and lo == hi,
                feasible_poses=[sorted(r) for r in world.conditioned],
                witnesses=world.witnesses, witness_status=world.witness_status,
                slot_question=slot_question(world, data, slots, policy.answer_error_mpx),
                synchronization=sync)
