"""Registered contact semantics on the shared native stage, independent of the renderer."""
from __future__ import annotations

from pydantic import Field

from .contracts import Choreography, Contract, Count, Hash, Point


DEFAULT_CONTACT_TOLERANCE_PX = 2.0


class ContactAnchor(Contract):
    """Independent evidence for a frame, e.g. target on a transformed attachment, hand on an end pose."""
    frame: Count
    target_xy: Point
    effector_xy: Point | None = None
    tolerance_px: float = Field(ge=0)
    pose_hashes: tuple[Hash, ...] = ()  # actual actor/merged images observed at this point


def validate_contact_anchors(anchors: tuple[ContactAnchor, ...], *, frames: int, width: int, height: int) -> None:
    if len({a.frame for a in anchors}) != len(anchors):
        raise ValueError("duplicate registered contact frame")
    for a in anchors:
        points = (a.target_xy,) if a.effector_xy is None else (a.target_xy, a.effector_xy)
        if a.frame >= frames or any(not (0 <= x < width and 0 <= y < height) for x,y in points):
            raise ValueError("registered contact witness outside the event or stage")
        if a.pose_hashes and a.effector_xy is None:
            raise ValueError("a registered pose requires an observed effector")


def contact_windows(choreography: Choreography) -> tuple[tuple[int, int], ...]:
    """All and only planned holding intervals. Adjacent active phases form one continuous hold."""
    windows: list[tuple[int, int]] = []
    for phase in choreography.phases:
        if phase.contact_active:
            if windows and windows[-1][1] == phase.start_frame:
                windows[-1] = windows[-1][0], phase.end_frame
            else:
                windows.append((phase.start_frame, phase.end_frame))
    return tuple(windows)
