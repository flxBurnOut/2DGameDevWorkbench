"""Compile one structured motion phase into generator-independent English on the native grid."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from math import dist, isfinite
from typing import Literal, Self

from pydantic import model_serializer, model_validator

from .contact import DEFAULT_CONTACT_TOLERANCE_PX, ContactAnchor, contact_windows, validate_contact_anchors
from .contracts import BackendRequest, Contract, Hash, Id, InteractionEventPlan, Point


class Primitive(Contract):
    kind: Literal["translate", "rotate_2d", "hinge_swing", "in_place"]
    start: Point | None = None
    end: Point | None = None
    pivot: Point | None = None
    axis: Literal["horizontal", "vertical"] | None = None
    degrees: float | None = None  # positive clockwise in screen coordinates

    @model_validator(mode="after")
    def geometry(self) -> Self:
        supplied = {key for key in ("start","end","pivot","axis","degrees") if getattr(self,key) is not None}
        if self.kind == "rotate_2d":
            if supplied not in ({"pivot","degrees"}, {"pivot","start","end"}):
                raise ValueError("rotation requires a pivot and either a signed angle or two radial witnesses")
            if not self.turn():
                raise ValueError("ambiguous turn; supply a nonzero signed angle")
        else:
            expected = {"in_place":set(), "translate":{"start","end"}, "hinge_swing":{"end","pivot","axis"}}
            if supplied != expected[self.kind]:
                raise ValueError(f"invalid geometry fields for {self.kind}")
            if self.kind == "translate" and self.start == self.end:
                raise ValueError("zero translation; use in_place")
            if self.kind == "hinge_swing":
                i = int(self.axis == "horizontal")
                if self.end[i] == self.pivot[i]:
                    raise ValueError("free edge must separate from the axis")
        return self

    def turn(self) -> float:
        if self.degrees is not None:
            return self.degrees
        px,py = self.pivot
        return (self.start[0]-px)*(self.end[1]-py) - (self.start[1]-py)*(self.end[0]-px)

    def sentence(self, subject: str, *, deadzone_px: float = 2.0) -> str:
        if not isfinite(deadzone_px) or deadzone_px < 0:
            raise ValueError("expected a finite nonnegative directional dead zone")
        if self.kind == "in_place":
            return f"{subject} holds its pose."
        if self.kind == "rotate_2d":
            sense = "clockwise" if self.turn() > 0 else "counterclockwise"
            return f"{subject} turns {sense} around its fixed pivot."
        if self.kind == "translate":
            dx,dy = self.end[0]-self.start[0], self.end[1]-self.start[1]
            # Only suppress a minor component: even a one-pixel diagonal or axial move is meaningful.
            noise = min(deadzone_px, max(abs(dx), abs(dy)) / 4)
            directions = []
            if abs(dx) > noise:
                directions.append("right" if dx > 0 else "left")
            if abs(dy) > noise:
                directions.append("down" if dy > 0 else "up")
            return f"{subject} moves {' and '.join(directions)}."
        if self.axis == "vertical":
            edge, direction = ("left","right") if self.end[0] > self.pivot[0] else ("right","left")
        else:
            edge, direction = ("top","down") if self.end[1] > self.pivot[1] else ("bottom","up")
        return f"{subject}'s {edge} edge is the fixed axis. Its free edge swings {direction}."


class PhaseMotion(Contract):
    phase_id: Id
    actor: Primitive
    prop: Primitive
    actor_part: Literal["body", "effector"]


def _binding(req: BackendRequest) -> str:
    # Materializing anchors in the runner creates a derived v1 plan. Bind every
    # non-image condition and both original references, allowing only that enrichment.
    if req.choreography is None:
        raise ValueError("joint pixel motion is unavailable to isolated and text-only arms")
    geometry = req.choreography.model_dump(mode="json", exclude={"keyframe_specs"})
    geometry["points"] = [(k.frame,k.actor_xy,k.prop_xy) for k in req.choreography.keyframe_specs
                          if k.actor_xy is not None or k.prop_xy is not None]
    binding = [req.event_id,req.prompt,req.actor_image.model_dump(),req.prop_image.model_dump(),req.fps,geometry]
    return hashlib.sha256(json.dumps(binding,sort_keys=True,separators=(",",":")).encode()).hexdigest()


class MotionProgram(Contract):
    """Versioned companion to the unchanged v1 plan. Requests and ledger identities carry its fingerprint."""
    version: Literal[1] = 1
    binding: Hash
    phases: tuple[PhaseMotion, ...]
    contact_anchors: tuple[ContactAnchor, ...] = ()

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if not self.contact_anchors:
            data.pop("contact_anchors", None)  # retain pre-existing program and adapter identities
        return data

    @classmethod
    def bind(cls, plan: InteractionEventPlan, phases: tuple[PhaseMotion, ...], *,
             contact_anchors: tuple[ContactAnchor, ...] = ()) -> Self:
        req = plan.for_track(request_id="binding",arm="coupled_merged",track="merged")
        program = cls(binding=_binding(req), phases=phases, contact_anchors=contact_anchors)
        program.check(req)
        return program

    def check(self, req: BackendRequest) -> None:
        if _binding(req) != self.binding:
            raise ValueError("motion program belongs to different event conditions")
        if [p.phase_id for p in self.phases] != [p.phase_id for p in req.choreography.phases]:
            raise ValueError("motion primitives must cover exactly the v1 phase order")
        self._check_contact_geometry(req)

    def _check_contact_geometry(self, req: BackendRequest) -> None:
        c = req.choreography
        keys = {k.frame: k for k in c.keyframe_specs}
        anchors = {a.frame: a for a in self.contact_anchors}
        validate_contact_anchors(self.contact_anchors, frames=req.target_frames, width=c.stage.width, height=c.stage.height)
        for phase, motion in zip(c.phases, self.phases, strict=True):
            end = phase.end_frame - 1
            if (phase.contact_active and motion.actor_part == "effector"
                    and motion.actor.kind == "translate" and motion.prop.kind == "hinge_swing"
                    and dist(motion.actor.end, motion.prop.end) <= DEFAULT_CONTACT_TOLERANCE_PX and end not in anchors):
                raise ValueError("coincident effector and free-edge endpoints need an independent receiving-part witness")
            for frame in keys.keys() | anchors.keys():
                if not phase.start_frame <= frame <= end:
                    continue
                key, witness = keys.get(frame), anchors.get(frame)
                target = key.prop_xy if key else None
                hand = key.actor_xy if key else None
                tolerance = witness.tolerance_px if witness else DEFAULT_CONTACT_TOLERANCE_PX
                if witness:
                    if target is not None and dist(target, witness.target_xy) > tolerance:
                        raise ValueError("planned contact part differs from its registered position")
                    if hand is not None and witness.effector_xy is not None and dist(hand, witness.effector_xy) > tolerance:
                        raise ValueError("planned effector differs from the registered pose")
                    target = witness.target_xy
                    hand = witness.effector_xy if witness.effector_xy is not None else hand
                if frame == end and motion.actor_part == "effector" and motion.actor.kind == "translate":
                    if hand is not None and dist(motion.actor.end, hand) > tolerance:
                        raise ValueError("effector primitive ends away from its planned or observed contact point")
                    if phase.contact_active and target is not None and dist(motion.actor.end, target) > tolerance:
                        raise ValueError("held effector must end on the receiving part, not the object's free edge")
                if phase.contact_active and hand is not None and target is not None and dist(hand, target) > tolerance:
                    raise ValueError("holding requires coincident contact sites; register a release phase for withdrawal")
                if key and req.track != "prop":
                    pose = key.merged_image if req.track == "merged" else key.actor_image
                    sustained_end = phase.contact_active and frame == req.target_frames - 1
                    if pose and (sustained_end or (witness and witness.pose_hashes)):
                        if not witness or pose.sha256 not in witness.pose_hashes:
                            raise ValueError("contact pose image needs observed contact sites bound to that pose")


@dataclass(frozen=True)
class PhaseCue:
    text: str
    expressed: dict[str,str]


def phase_cue(req: BackendRequest, program: MotionProgram, start: int, stop: int) -> PhaseCue:
    """Compile only a fully contained half-open window. Cross-phase requests require separate operations."""
    program.check(req)
    if type(start) is not int or type(stop) is not int or not 0 <= start < stop <= req.target_frames:
        raise ValueError("invalid active window")
    for phase, motion in zip(req.choreography.phases,program.phases,strict=True):
        if phase.start_frame <= start < phase.end_frame:
            if stop > phase.end_frame:
                raise ValueError("motion request crosses a phase boundary; choose one active span")
            text = []
            expressed = {}
            if req.track != "prop":
                subject = "The actor" if motion.actor_part == "body" else "The actor's contact limb"
                text.append(motion.actor.sentence(subject))
                if motion.actor_part == "effector":
                    expressed["actor_effector"] = subject
            if req.track != "actor":
                text.append(motion.prop.sentence("The object"))
                pivot = req.choreography.prop_pivot
                if pivot is not None and motion.prop.pivot == pivot.xy:
                    expressed["prop_pivot"] = text[-1]
            contact = None
            if req.track != "prop":
                if phase.contact_active:
                    contact = "Keep the contact points together." if req.track == "merged" else "Maintain contact."
                elif any(end == phase.start_frame for _, end in contact_windows(req.choreography)):
                    contact = "Release contact." if start == phase.start_frame else "Remain out of contact."
            if contact:
                text.append(contact)
                expressed["contact_window"] = text[-1]
            action = " ".join(text)
            return PhaseCue(action, {**expressed,"phases":action})
    raise ValueError("no active phase in the registered event")


def compile_phase(req: BackendRequest, program: MotionProgram, start: int, stop: int) -> str:
    return phase_cue(req,program,start,stop).text
