"""Shared opt-in native-time interaction constraints for Events and Vidu previews."""
from __future__ import annotations

from decimal import Decimal
import itertools
import math
from typing import Annotated, Literal, Sequence

from pydantic import Field, StrictBool, StrictInt, field_validator, model_serializer, model_validator

from .contracts import Contract, InteractionEventPlan

Fraction = Annotated[float, Field(strict=True, ge=0, le=1)]


def cumulative_tick_boundaries(hold_ticks: Sequence[int]) -> list[int]:
    """Exact cumulative integer tick boundaries [0, h0, h0+h1, ..., sum(hold_ticks)]."""
    holds = [int(h) for h in hold_ticks]
    if not holds or any(type(h) is not int or h < 1 for h in hold_ticks):
        raise ValueError("hold_ticks must be a non-empty sequence of positive integers")
    return [0, *itertools.accumulate(holds)]


def slot_boundaries_seconds(hold_ticks: Sequence[int], base_hz: int | float) -> list[tuple[float, float]]:
    """Return per-slot `(start_seconds, end_seconds)` intervals from cumulative hold ticks."""
    if base_hz <= 0:
        raise ValueError("base_hz must be positive")
    bounds = cumulative_tick_boundaries(hold_ticks)
    return [(a / float(base_hz), b / float(base_hz)) for a, b in zip(bounds, bounds[1:])]


def window_indices(window, pts):
    """Closed normalized interval over the supplied clock, with no nearest-frame substitution."""
    if len(pts) < 2:
        return [0] if pts and window[0] == 0 else []
    start, stop = (Decimal(str(v)) for v in window)
    origin = Decimal(str(pts[0]))
    span = Decimal(str(pts[-1])) - origin
    return [i for i, t in enumerate(pts)
            if start * span <= Decimal(str(t)) - origin <= stop * span]


class InterruptionPolicy(Contract):
    """Opt in to a read-only, one-way, half-travel switch diagnostic."""

    fault_budget: Annotated[StrictInt, Field(ge=0, le=2)] = 1
    hand_error_mpx: Annotated[StrictInt, Field(ge=0, le=100_000)] = 1000
    gap_error_mpx: Annotated[StrictInt, Field(ge=0, le=100_000)] = 0
    answer_error_mpx: Annotated[StrictInt, Field(ge=0, le=100_000)] = 0
    physics_hz: Annotated[StrictInt, Field(ge=8, le=1000)] = 60
    max_lag_ms: Annotated[StrictInt, Field(ge=0, le=1000)] = 125


class InteractionPolicy(Contract):
    version: Literal[1]
    contact: tuple[Fraction, Fraction]
    response: tuple[Fraction, Fraction] | None = None
    max_delay_ms: Annotated[StrictInt, Field(ge=0, le=16000)] | None = None
    reversible: StrictBool = False
    send_timing: StrictBool = False
    contact_first: StrictBool | None = None
    interruption: InterruptionPolicy | None = None
    sampling: Literal["uniform", "events", "rd_variable_hold"] = "uniform"
    solver: Literal["baseline", "joint"] = "baseline"
    grip: Literal["actor_front", "wrapped"] = "actor_front"
    enhancements: tuple[Literal["temporal", "matte", "palette", "raster"], ...] = ()

    @model_serializer(mode="wrap")
    def preserve_legacy_approval(self, handler):
        result = handler(self)
        if self.contact_first is None:
            result.pop("contact_first", None)
        if self.interruption is None:
            result.pop("interruption", None)
        return result

    @field_validator("version", mode="before")
    @classmethod
    def exact_version(cls, value):
        if type(value) is not int:
            raise ValueError("时序版本必须为整数")
        return value

    @model_validator(mode="after")
    def check(self):
        if len(set(self.enhancements)) != len(self.enhancements):
            raise ValueError("增强选项不得重复")
        if self.contact[0] >= self.contact[1]:
            raise ValueError("接触起点必须早于终点")
        if self.response and not self.contact[0] <= self.response[0] <= self.response[1]:
            raise ValueError("响应时窗不得早于接触或逆序")
        return self

    def cue(self):
        if not self.send_timing:
            return ""
        def window(pair):
            return "–".join(f"{v*100:g}%" for v in pair)
        text = f"Maintain contact during {window(self.contact)} of the action."
        if self.contact_first:
            text += (" Keep the object in its initial state until visible contact."
                     " Show the approach, contact and response in one continuous shot."
                     " Keep the same contact point during the hold.")
        if self.response:
            text += f" Begin the object's response at {window(self.response)}."
        if self.max_delay_ms is not None:
            text += f" Respond within {self.max_delay_ms} ms of contact."
        if not self.reversible:
            text += " Do not reverse the object's motion."
        return text

    def slots(self, frames):
        active = window_indices(self.contact, range(frames))
        if not active:
            if self.sampling == "rd_variable_hold":
                a = max(0, min(frames - 1, int(math.floor(float(self.contact[0]) * frames))))
                b = max(a + 1, min(frames, int(math.ceil(float(self.contact[1]) * frames))))
                return list(range(a, b))
            raise ValueError("接触时窗未覆盖任何播放槽")
        return active

    def apply(self, plan: InteractionEventPlan, *, literal: bool):
        """Derive a fresh plan. Never alter a stored research plan or its images."""
        body = plan.model_dump()
        n = plan.spec.total_frames
        c = body["choreography"]
        if self.sampling == "rd_variable_hold":
            # Defer narrow contact-window feasibility to native-time RD observation/selection (CR-M1).
            if literal:
                a = max(0, min(n - 1, int(math.floor(float(self.contact[0]) * n))))
                b = max(a + 1, min(n, int(math.ceil(float(self.contact[1]) * n))))
                c.update(contact_frame=a, release_frame=b if b < n else None)
                c["phases"] = [
                    dict(phase_id=key, label=key, start_frame=start, end_frame=end,
                         contact_active=key == "motion", actor_motion=plan.spec.prompt,
                         prop_motion="Unspecified")
                    for key, start, end in [("approach", 0, a), ("motion", a, b), ("release", b, n)]
                    if start < end]
        else:
            active = self.slots(n)
            if literal:
                a, b = active[0], active[-1]+1
                c.update(contact_frame=a, release_frame=b if b < n else None)
                c["phases"] = [
                    dict(phase_id=key, label=key, start_frame=start, end_frame=end,
                         contact_active=key == "motion", actor_motion=plan.spec.prompt,
                         prop_motion="Unspecified")
                    for key, start, end in [("approach", 0, a), ("motion", a, b), ("release", b, n)]
                    if start < end]
            else:
                expected = [i for p in plan.choreography.phases if p.contact_active
                            for i in range(p.start_frame, p.end_frame)]
                if expected != active:
                    raise ValueError("接触时窗与研究计划的既有接触阶段不一致")
        if self.send_timing:
            body["spec"]["prompt"] += "\n" + self.cue()
        return InteractionEventPlan.model_validate(body)
