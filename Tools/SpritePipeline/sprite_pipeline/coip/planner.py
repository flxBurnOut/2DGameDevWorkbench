"""Plan one interaction on a shared stage from two independently supplied reference images."""
from __future__ import annotations

import json
from pathlib import Path

from pydantic import ValidationInfo, model_validator

from .contracts import (Choreography, Contract, Count, InteractionEventPlan, InteractionEventSpec,
                        InteractionPhase, PartPoint, Point, SharedStage)
from .ledger import ExperimentLedger
from .vlm import TokenHubVLM


_INSTRUCTIONS = """Design a single coordinated 2D actor-object interaction from the instruction and both images.
Treat the reference pictures as separate assets. Choose their placement on the specified shared stage.
Use top-left origin, x right, y down, rectangles [left, top, width, height], and absolute stage pixels.
Identify the actor's effector, the receiving part on the object, and a pivot only when applicable.
Mark what you can see as visible and an inferred joint or pivot as inferred. Describe the moving and
fixed parts, the cause of the object's response, and the final state of both subjects in the phase motions.
Let the event determine the phases. Use consecutive zero-based half-open intervals covering all frames.
contact_frame is the first active contact; release_frame is the end of the last contact interval, or
null if contact is sustained through the final frame. Use short natural-language phase descriptions.
Give intended actor and object contact-point positions at first contact and the changes at important
keyframes. These are planned targets. The application owns all files and materializes images separately.
Return only the choreography JSON according to the supplied schema."""


class _Target(Contract):
    frame: Count
    actor_xy: Point | None = None
    prop_xy: Point | None = None


class _ChoreographyReply(Contract):
    """A VLM can propose positions; a reference to an actual file can only enter through local code."""
    stage: SharedStage
    actor_effector: PartPoint
    prop_target: PartPoint
    prop_pivot: PartPoint | None = None
    phases: tuple[InteractionPhase, ...]
    contact_frame: Count
    release_frame: Count | None = None
    keyframe_specs: tuple[_Target, ...]

    def bind(self, spec: InteractionEventSpec) -> InteractionEventPlan:
        return InteractionEventPlan(spec=spec, choreography=Choreography.model_validate(self.model_dump()))

    @model_validator(mode="after")
    def validate_event(self, info: ValidationInfo):
        self.bind(info.context["spec"])  # M0 validates phase coverage, contact windows and the exact input canvas.
        if not any(k.frame == self.contact_frame and k.actor_xy is not None and k.prop_xy is not None
                   for k in self.keyframe_specs):
            raise ValueError("plan both contact-point targets at first contact")
        for part, rect in ((self.actor_effector, self.stage.actor_rect), (self.prop_target, self.stage.prop_rect),
                           (self.prop_pivot, self.stage.prop_rect)):
            if part is not None and part.source == "visible":
                x, y, width, height = rect
                if not (x <= part.xy[0] < x + width and y <= part.xy[1] < y + height):
                    raise ValueError("a visible reference part must belong to its subject's placement")
        return self


def plan_event(root: Path, spec: InteractionEventSpec, vlm: TokenHubVLM, ledger: ExperimentLedger,
               *, request_id: str, authorized: bool = False) -> InteractionEventPlan:
    """Bind a validated visual plan to the original spec and freeze it before any renderer sees a projection."""
    spec = InteractionEventSpec.model_validate(spec)
    brief = spec.model_dump(mode="json", exclude={"actor_image", "prop_image"})
    reply = vlm.complete(root, request_id=request_id, instructions=_INSTRUCTIONS,
                         text=json.dumps(brief, ensure_ascii=False, sort_keys=True),
                         images=(("Actor reference", spec.actor_image), ("Object reference", spec.prop_image)),
                         response_type=_ChoreographyReply, context={"spec": spec}, authorized=authorized)
    plan = reply.bind(spec)
    ledger.record_plan(plan, root)
    return plan
