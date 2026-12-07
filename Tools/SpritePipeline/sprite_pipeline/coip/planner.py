"""Plan one interaction on a shared stage from two independently supplied reference images."""
from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from io import BytesIO
from math import dist, floor, isfinite
from pathlib import Path
from typing import Literal

from pydantic import Field, StrictInt, ValidationInfo, model_validator
from PIL import Image

from .contact import ContactAnchor, validate_contact_anchors
from .contracts import (Choreography, Contract, Count, FileRef, InteractionEventPlan, InteractionEventSpec,
                        InteractionPhase, PartPoint, Point, SharedStage)
from .gates import color_mask, components, palette
from .ledger import ExperimentLedger
from .prompt_compiler import MotionProgram, PhaseMotion
from .stage_ops import part_mask, visible_mask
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


class PartGuide(Contract):
    mask: FileRef  # Region.mask from SamBridge, on the native subject grid
    offset: tuple[StrictInt,StrictInt]
    max_distance_px: float = Field(ge=0)
    swatch: FileRef | None = None  # binary source-color sample on that same grid
    rgb_tolerance: float = Field(default=0,ge=0)


def snap_part(part: PartPoint, image: Image.Image, mask: Image.Image, *, offset: tuple[int,int],
              max_distance_px: float, swatch: Image.Image | None = None, rgb_tolerance: float = 0) -> PartPoint:
    """Retain a supported subpixel landmark; project an outside point to the nearest eligible boundary."""
    if min(max_distance_px,rgb_tolerance) < 0 or not all(map(isfinite,(max_distance_px,rgb_tolerance))):
        raise ValueError("invalid snapping tolerance")
    if any(type(v) is not int for v in offset):
        raise ValueError("source placement must use integer offsets")
    region = part_mask(mask,visible_mask(image.convert("RGBA")))
    visible = region if swatch is None else color_mask(image,region,palette(image,swatch),rgb_tolerance)
    native = (part.xy[0]-offset[0],part.xy[1]-offset[1])
    cell = tuple(floor(v) for v in native)  # same containing pixel as evaluator._seen
    if 0 <= cell[0] < region.width and 0 <= cell[1] < region.height and region.getpixel(cell):
        if visible.getpixel(cell):
            return part
        # A multicoloured part may have a different colour at its centroid. The swatch
        # identifies the connected native part; it need not be the colour of that point.
        component = next(group for group in components(region) if cell in group)
        if any(visible.getpixel(xy) for xy in component):
            return part
    candidates = []
    for group in components(visible):
        edge = ((x,y) for x,y in group if any(q not in group for q in ((x-1,y),(x+1,y),(x,y-1),(x,y+1))))
        candidates.append(min((dist(native,q),q) for q in edge))
    candidates.sort()
    if not candidates or candidates[0][0] > max_distance_px:
        raise ValueError("no visible part boundary within the snap radius")
    if len(candidates)>1 and candidates[0][0] == candidates[1][0]:
        raise ValueError("equidistant part components; refine the guide")
    x,y = candidates[0][1]
    return part.model_copy(update={"xy":(x+offset[0],y+offset[1])})


class _Appearance(Contract):
    stage: SharedStage
    actor_effector: PartPoint
    prop_target: PartPoint
    prop_pivot: PartPoint | None = None

    @model_validator(mode="after")
    def registered(self, info: ValidationInfo):
        spec = (info.context or {}).get("spec")
        if spec and (self.stage.width,self.stage.height) != (spec.stage_width,spec.stage_height):
            raise ValueError("appearance canvas differs from the event")
        for part,rect in ((self.actor_effector,self.stage.actor_rect),(self.prop_target,self.stage.prop_rect),
                          (self.prop_pivot,self.stage.prop_rect)):
            if part is not None and part.source == "visible":
                x,y,w,h = rect
                px,py = part.xy
                if not (0 <= px < self.stage.width and 0 <= py < self.stage.height
                        and x <= px < x+w and y <= py < y+h):
                    raise ValueError("visible appearance point lies outside its registered subject")
        return self


class _Motion(Contract):
    phases: tuple[InteractionPhase, ...]
    contact_frame: Count
    release_frame: Count | None = None
    keyframe_specs: tuple[_Target, ...]
    primitives: tuple[PhaseMotion, ...]

    @model_validator(mode="after")
    def covers_event(self, info: ValidationInfo):
        context = info.context or {}
        if "appearance" in context:
            _bind_geometry(context["spec"],context["appearance"],self,context.get("contact_anchors", ()))
        return self


class _StructuredAnswer(Contract):
    appearance: _Appearance
    motion: _Motion

    @model_validator(mode="after")
    def covers_event(self, info: ValidationInfo):
        _bind_geometry(info.context["spec"],self.appearance,self.motion,info.context.get("contact_anchors", ()))
        return self


_GEOMETRY = """Use the two native reference images and the specified shared stage. Output the schema only.
Give one actor primitive and one object primitive per phase, in phase order. Screen x is right and y
is down. Tile the event with consecutive half-open phases. Plan paired points at first contact;
record final release or null for sustained contact. Translate uses the starting and ending point; hinge_swing uses the fixed pivot, hinge
axis and the final free-edge point; rotate_2d uses a pivot and clockwise-positive signed degrees
or two radial points; in_place has no coordinates. Use the actor's body or its effector according
to the requested action. Keep appearance observations separate from inferred motion.
The object's free-edge endpoint describes the material outline. A keyframe's prop_xy is the moving
receiving part's contact site; track its attachment through the transform. Do not substitute the
outline endpoint for that site. During a hold, the effector ends at the receiving site. Supply
paired actor_xy and prop_xy at the last frame of each manipulation. Use registered contact anchors
where supplied. If the terminal pose withdraws the limb, end the hold at release_frame and plan a
separate inactive release/withdrawal phase. A sustained hold ends with paired contact sites."""


def _snap_appearance(root, spec, appearance, guides):
    def image(ref):
        with Image.open(BytesIO(ref.read_bytes(root))) as im:
            return im.copy()
    updates = {}
    for name,guide in guides.items():
        if name not in ("actor_effector","prop_target","prop_pivot") or getattr(appearance,name) is None:
            raise ValueError("part guide needs an identified appearance part")
        source = spec.actor_image if name == "actor_effector" else spec.prop_image
        updates[name] = snap_part(getattr(appearance,name),image(source),image(guide.mask),offset=guide.offset,
                                  max_distance_px=guide.max_distance_px,rgb_tolerance=guide.rgb_tolerance,
                                  swatch=image(guide.swatch) if guide.swatch else None)
    return _Appearance.model_validate(appearance.model_dump() | updates,context={"spec":spec})


def _bind_geometry(spec, appearance, motion, contact_anchors=()):
    fields = appearance.model_dump() | motion.model_dump(exclude={"primitives"})
    plan = _ChoreographyReply.model_validate(fields,context={"spec":spec}).bind(spec)
    if plan.choreography.release_frame is None and not any(
        k.frame == spec.total_frames - 1 and k.actor_xy is not None and k.prop_xy is not None
        for k in plan.choreography.keyframe_specs
    ):
        raise ValueError("plan paired terminal contact sites for a sustained hold")
    return plan, MotionProgram.bind(plan,motion.primitives,contact_anchors=contact_anchors)


def _resnap_motion(motion, before, after):
    """Relink only coordinates exactly referencing a corrected source landmark."""
    def mapping(names):
        points = {}
        for name in names:
            p,q = getattr(before,name),getattr(after,name)
            if p is not None:
                if p.xy in points and points[p.xy] != q.xy:
                    raise ValueError("coincident guide points have inconsistent snapped positions")
                points[p.xy] = q.xy
        return points
    obj = mapping(("prop_target","prop_pivot"))
    actor = mapping(("actor_effector","prop_target"))  # a paired grip may reference the object target
    data = motion.model_dump()
    for k in data["keyframe_specs"]:
        for name,points in (("actor_xy",actor),("prop_xy",obj)):
            k[name] = points.get(k[name],k[name])
    for phase in data["primitives"]:
        for name,points in (("actor",actor),("prop",obj)):
            cue = phase[name]
            # A hinge's free edge is not a reference contact landmark, even if the coordinates coincide.
            fields = ("pivot",) if cue["kind"] == "hinge_swing" else ("start","end","pivot")
            for field in fields:
                cue[field] = points.get(cue[field],cue[field])
    return _Motion.model_validate(data)


def plan_structured_event(root: Path, spec: InteractionEventSpec, vlm: TokenHubVLM, ledger: ExperimentLedger,
                          *, request_id: str, mode: Literal["single","appearance_motion"] = "single",
                          guides: Mapping[str,PartGuide] | None = None, authorized_ids: Collection[str] = (),
                          motion_vlm: TokenHubVLM | None = None,
                          contact_anchors: tuple[ContactAnchor, ...] = ()) -> tuple[InteractionEventPlan, MotionProgram]:
    """Create an ordinary v1 plan plus its geometry companion, with one receipt per expert invocation."""
    spec = InteractionEventSpec.model_validate(spec)
    guides = guides or {}
    validate_contact_anchors(contact_anchors, frames=spec.total_frames, width=spec.stage_width, height=spec.stage_height)
    brief = {"event":spec.model_dump(mode="json",exclude={"actor_image","prop_image"}),
             "guides":{k:v.model_dump(mode="json") for k,v in guides.items()}}
    if contact_anchors:
        brief["registered_contact_anchors"] = [a.model_dump(exclude={"pose_hashes"}) for a in contact_anchors]
    images = (("Actor reference",spec.actor_image),("Object reference",spec.prop_image))
    def call(client, key, instructions, prompt, schema, **context):
        return client.complete(root,request_id=key,instructions=instructions,
                               text=json.dumps(prompt,sort_keys=True,ensure_ascii=False),images=images,
                               response_type=schema,context={"spec":spec,"contact_anchors":contact_anchors,**context},
                               authorized=key in authorized_ids)
    if mode == "single":
        answer = call(vlm,request_id,_GEOMETRY,brief,_StructuredAnswer)
        appearance = _snap_appearance(root,spec,answer.appearance,guides)
        motion = _resnap_motion(answer.motion,answer.appearance,appearance) if guides else answer.motion
    elif mode == "appearance_motion":
        before = call(vlm,request_id+".appearance","Identify stage placement, visible effectors and inferred pivots.",
                      brief,_Appearance)
        appearance = _snap_appearance(root,spec,before,guides)
        motion = call(motion_vlm or vlm,request_id+".motion",_GEOMETRY,
                      {**brief,"registered_appearance":appearance.model_dump(mode="json")},_Motion,appearance=appearance)
    else:
        raise ValueError("unsupported structured planning mode")
    plan, program = _bind_geometry(spec,appearance,motion,contact_anchors)
    ledger.record_plan(plan,root)
    return plan, program
