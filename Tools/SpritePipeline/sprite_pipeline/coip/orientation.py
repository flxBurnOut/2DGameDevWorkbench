"""Read-only checks on screen-space motion. Positive angles run clockwise (screen y points down)."""
from __future__ import annotations

from math import hypot
import re

from pydantic import Field

from .contracts import Contract, InteractionEventPlan, Point
from .prompt_compiler import MotionProgram, Primitive


class ForceGeometry(Contract):
    actor: Point
    target: Point
    motion: Primitive
    target_end: Point | None = None  # receiving part witness, distinct from a hinge's free edge
    cosine_deadzone: float = Field(default=.12, ge=0, lt=1)


class FacingConflict(ValueError):
    def __init__(self, report: list[dict]):
        self.report = report
        super().__init__(" ".join(f"{r['phase']}: {hint}" for r in report for hint in r["corrections"]))


_WORD = re.compile(
    r"\b(push(?:es|ed|ing)?|pull(?:s|ed|ing)?|(?:counter|anti)[ -]?clockwise|clockwise|ccw|cw)\b"
    r"|逆时针|顺时针|推(?!测|断|理|荐|进度)|拉(?!杆|链|绳|手(?!柄)|丁)", re.I)
_NEGATED = re.compile(r"(?:\b(?:not|never|without|avoid|don't)(?:\s+(?:turning|rotating|turn|rotate))?\s+"
                      r"|(?:不|不要|禁止|避免|无需|不能|不可|别|勿|不应|不许|不是|不得)\s*)$", re.I)
_RELATIVE = re.compile(r"\b(away from|towards?)\s+(?:the\s+)?(?:actor|character|operator)\b", re.I)


def check_wording(text: str, geometry: ForceGeometry) -> dict:
    """Compare force to the actor→contact ray at engagement, not to a screen-left/right verb dictionary."""
    motion = geometry.motion
    rotation = None
    if motion.kind == "rotate_2d":
        sign = 1 if motion.turn() > 0 else -1
        rotation = "clockwise" if sign > 0 else "counterclockwise"
        rx, ry = (v - p for v, p in zip(geometry.target, motion.pivot))
        dx, dy = -sign * ry, sign * rx
    elif motion.kind == "translate":
        dx, dy = (b - a for a, b in zip(motion.start, motion.end))
    elif motion.kind == "hinge_swing":
        # This primitive encodes projected expansion normal to its hinge, not an in-plane signed turn.
        start, end = (geometry.target, geometry.target_end) if geometry.target_end is not None else (motion.pivot, motion.end)
        dx = end[0] - start[0] if motion.axis == "vertical" else 0.
        dy = end[1] - start[1] if motion.axis == "horizontal" else 0.
    else:
        dx = dy = 0.
    ax, ay = (t - a for t, a in zip(geometry.target, geometry.actor))
    denominator = hypot(ax, ay) * hypot(dx, dy)
    cosine = (ax*dx + ay*dy) / denominator if denominator else None
    verb = None
    if cosine is not None and abs(cosine) > geometry.cosine_deadzone:
        verb = "push" if cosine > 0 else "pull"
    corrections = []
    force_hint = "Push the contact point away from the actor." if verb == "push" else "Pull the contact point toward the actor."
    # A subsequent release/retraction is not the registered force applied to the object.
    force_text = re.split(r"\b(?:then\s+|and\s+then\s+)(?:release\b|let\s+go\b)|(?:然后|随后|再|后)(?:松手|松开|放手|释放)",
                          text, maxsplit=1, flags=re.I)[0]
    aliases = {"推": "push", "拉": "pull", "顺时针": "clockwise", "逆时针": "counterclockwise"}
    words = [aliases.get(m[0], m[0].lower()) for m in _WORD.finditer(force_text)
             if not _NEGATED.search(force_text[:m.start()])]
    verbs = {w[:4] for w in words if w.startswith(("push", "pull"))}
    turns = {w in ("clockwise", "cw") for w in words if not w.startswith(("push", "pull"))}
    if len(verbs) > 1 or len(turns) > 1 or "推拉" in force_text:
        return {"status": "indeterminate", "wording": "ambiguous", "expected_force": verb,
                "expected_rotation": rotation, "force_relation": "unknown", "corrections": []}
    for word in words:
        if word.startswith(("push", "pull")):
            if verb and not word.startswith(verb):
                corrections.append(force_hint)
        else:
            written = "clockwise" if word in ("clockwise", "cw") else "counterclockwise"
            if rotation and written != rotation:
                corrections.append(f"Rotate {rotation} around the pivot in screen coordinates.")
    for clause in re.split(r"[.;!?]|\bwhile\b", force_text, flags=re.I):
        if verb and verbs and any(m[0].lower().startswith(("push","pull")) for m in _WORD.finditer(clause)):
            for match in _RELATIVE.finditer(clause):
                if not _NEGATED.search(clause[:match.start()]) and (match[1].lower()=="away from") != (verb=="push"):
                    corrections.append(force_hint)
    relation = ("away" if verb=="push" else "toward") if verb else ("orthogonal" if cosine is not None else "unobservable")
    return {"cosine": cosine, "cosine_deadzone": geometry.cosine_deadzone, "force_relation":relation, "expected_force": verb,
            "expected_rotation": rotation, "corrections": list(dict.fromkeys(corrections)),
            "wording": "recognized" if words else "unrecognized",
            "status": "conflict" if corrections else (
                "checked" if (verbs and verb) or (turns and rotation) else "indeterminate")}


def check_phases(plan: InteractionEventPlan, *, overrides: dict[str, ForceGeometry],
                 program: MotionProgram | None = None, literal: bool = False,
                 span: tuple[int,int] | None = None) -> list[dict]:
    """Use phase-local witnesses; missing geometry is visible to callers and never inferred from the verb."""
    c = plan.choreography
    motions = {}
    anchors = {k.frame: k.prop_xy for k in c.keyframe_specs if k.prop_xy is not None}
    if program is not None:
        program.check(plan.for_track(request_id="geometry", arm="coupled_merged", track="merged"))
        motions = {p.phase_id: p.prop for p in program.phases}
        anchors.update((v.frame, v.target_xy) for v in program.contact_anchors)
    x, y, w, h = c.stage.actor_rect
    result = []
    for phase in c.phases:
        if not phase.contact_active or (span and (span[0]>=phase.end_frame or span[1]<=phase.start_frame)):
            continue
        geometry = overrides.get(phase.phase_id)
        if geometry is None and not literal:
            start = anchors.get(phase.start_frame)
            if start is None and phase.start_frame == c.contact_frame:
                start = c.prop_target.xy
            end = anchors.get(phase.end_frame - 1)
            motion = motions.get(phase.phase_id)
            if motion is None and start is not None and end is not None and start != end:
                if c.prop_pivot is None:
                    motion = Primitive(kind="translate", start=start, end=end)
                else:
                    # Collinear witnesses do not determine the sense of a half or full turn.
                    px, py = c.prop_pivot.xy
                    if (start[0]-px)*(end[1]-py) != (start[1]-py)*(end[0]-px):
                        motion = Primitive(kind="rotate_2d", pivot=(px,py), start=start, end=end)
            if start is not None and motion is not None:
                geometry = ForceGeometry(actor=(x+(w-1)/2, y+(h-1)/2), target=start, motion=motion, target_end=end)
        words = plan.spec.prompt if literal else " ".join((phase.label, phase.actor_motion, phase.prop_motion))
        row = check_wording(words, geometry) if geometry else {
            "status":"geometry_missing", "corrections":[], "hint":"Supply the actor, target and motion to check force direction."}
        result.append({"phase":phase.phase_id, **row})
    if overrides.keys() - {r["phase"] for r in result}:
        raise ValueError("orientation geometry must belong to a contact phase of this plan")
    if any(r["corrections"] for r in result):
        raise FacingConflict(result)
    return result
