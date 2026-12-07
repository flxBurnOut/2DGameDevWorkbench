"""Measure observed native frames on the common stage. Plans define targets, never measurements."""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, replace
from fractions import Fraction
import hashlib
from io import BytesIO
import json
from math import floor, fsum, hypot
from pathlib import Path
from typing import Annotated, Literal

from PIL import Image, ImageChops
from pydantic import Field, model_validator

from .contracts import (Arm, Contract, Count, EvaluationMetrics, EvaluationReport, FileRef, Hash, Id,
                        InteractionEventPlan, Point, Rate, Text, Track)
from .frame_ops import L1Budget, align_l1, detect_static_changes, fit_l1
from .ledger import ExperimentLedger, LedgerConflict
from .pixelize import pixelize_frames
from .contact import DEFAULT_CONTACT_TOLERANCE_PX, contact_windows
from .sam_bridge import Tracking
from .backends import _blob, load_backend


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()


class Landmark(Contract):
    state: Literal["visible", "unknown", "occluded", "estimated", "inferred"]
    xy: Point | None = None
    receipt: FileRef | None = None

    @model_validator(mode="after")
    def visible_point(self):
        if self.state == "visible" and self.xy is None:
            raise ValueError("an observed visible point needs stage coordinates")
        return self


class FrameEvidence(Contract):
    image: FileRef
    effector: Landmark | None = None
    target: Landmark | None = None
    foot: Landmark | None = None
    responded: bool | None = None  # observed visual state relative to rest; null allows a measured displacement
    static_visible: FileRef | None = None  # known fixed AND visible material on the common pixel grid
    ownership_reviewed: FileRef | None = None
    foreign_pixels: FileRef | None = None
    foreground: FileRef | None = None  # optional native source-resolution foreground mask

    @model_validator(mode="after")
    def ownership(self):
        if (self.ownership_reviewed is None) != (self.foreign_pixels is None):
            raise ValueError("foreign-pixel observations need their reviewed denominator mask")
        return self


class FrameOrigin(Contract):
    kind: Literal["generated","input_anchor"]
    request_id: Id
    raw_index: Count | None = None


class Clip(Contract):
    track: Track
    request_id: Id
    result_sha256: Hash
    fps: Rate
    frames: Annotated[tuple[FrameEvidence, ...], Field(min_length=1)]
    # Explicit event-relative boundaries for native variable-duration frames, including the exclusive end.
    boundaries: tuple[float, ...] | None = None
    clock_receipt: FileRef | None = None
    static_reference: FileRef | None = None  # already registered on the shared, pixelized stage
    segment_ids: tuple[Id,...] = ()
    origins: tuple[FrameOrigin,...] = ()

    @model_validator(mode="after")
    def valid_sequence(self):
        if self.segment_ids and (self.request_id != self.segment_ids[0] or len(set(self.segment_ids)) != len(self.segment_ids)
                                 or len(self.origins) != len(self.frames)):
            raise ValueError("assembled playback needs ordered unique receipts and frame provenance")
        if self.origins and (len(self.origins) != len(self.frames) or any(
                (o.kind=="generated") != (o.raw_index is not None) or o.request_id not in (self.segment_ids or (self.request_id,))
                for o in self.origins)):
            raise ValueError("frame provenance does not match the original receipts")
        b = self.boundaries
        if b is not None and (len(b) != len(self.frames)+1 or b[0] < 0 or any(r <= l for l, r in zip(b, b[1:]))):
            raise ValueError("native frame boundaries must be ordered and include the exclusive end")
        for f in self.frames:
            if self.track == "actor" and any(v is not None for v in (f.target, f.responded, f.static_visible)):
                raise ValueError("object evidence on the actor track")
            if self.track == "prop" and (f.effector is not None or f.foot is not None):
                raise ValueError("actor evidence on the object track")
            if self.track == "merged" and f.foreign_pixels:
                raise ValueError("layer contamination requires separate observed layers")
            if f.static_visible and self.static_reference is None:
                raise ValueError("static-region evidence needs an independent reference")
        return self

    def clock(self) -> tuple[Fraction, ...]:
        if self.boundaries is not None:
            return tuple(Fraction(str(t)) for t in self.boundaries)
        rate = Fraction(str(self.fps))
        return tuple(i/rate for i in range(len(self.frames)+1))


class Case(Contract):
    plan_sha256: Hash
    backend_name: Id
    backend_variant: Text
    arm: Arm
    seed: int | None
    observation_source: Text
    call_limit: Count | None = None
    clips: tuple[Clip, ...]
    repair_of: Hash | None = None

    @model_validator(mode="after")
    def expected_tracks(self):
        expected = ("merged",) if self.arm == "coupled_merged" else ("actor", "prop")
        if tuple(c.track for c in self.clips) != expected:
            raise ValueError("expected the complete arm in actor/prop or merged order")
        return self

    def source_digest(self) -> str:
        return _digest((self.plan_sha256,self.backend_name,self.backend_variant,self.arm,self.seed,
                        [(c.track,c.request_id,c.result_sha256,c.segment_ids,[o.model_dump() for o in c.origins],[f.image.sha256 for f in c.frames],
                          [str(t) for t in c.clock()]) for c in self.clips]))


def attach_tracking(root: Path, clip: Clip, tracking: Tracking, *, part_id: str,
                    landmark: Literal["effector","target","foot"], stage_size: tuple[int,int],
                    reviewed_points: dict[int,Point] | None = None) -> Clip:
    """Bind native tracking evidence; only individually reviewed, visible material points become measurements."""
    if landmark not in ("effector","target","foot") or tracking.sources != tuple(f.image for f in clip.frames):
        raise ValueError("tracking must address these exact original frames and one landmark")
    tracking.verified(root)
    reviews = reviewed_points or {}
    if any(type(i) is not int or not 0 <= i < len(clip.frames) for i in reviews):
        raise ValueError("unknown reviewed frame")
    frames = []
    for i,(frame,regions) in enumerate(zip(clip.frames,tracking.frames,strict=True)):
        region = next((r for r in regions if r.id == part_id),None)
        if region is None:
            raise ValueError("unknown tracked part")
        mask = _image(root,region.mask)
        state,xy = region.state,region.centroid
        if i in reviews:
            x,y = reviews[i]
            if (state != "estimated" or not (0 <= x < mask.width and 0 <= y < mask.height)
                    or not mask.getpixel((floor(x),floor(y)))):
                raise ValueError("reviewed landmark needs visible, attributed source material")
            state,xy = "visible",(x,y)
        stage_xy = None if xy is None else (xy[0]*stage_size[0]/mask.width,xy[1]*stage_size[1]/mask.height)
        frames.append(frame.model_copy(update={landmark:Landmark(state=state,xy=stage_xy,receipt=tracking.receipt)}))
    return Clip.model_validate({**clip.model_dump(),"frames":frames})


def case_from_receipts(ledger: ExperimentLedger, request_ids: tuple[str | tuple[str,...], ...], *, call_limit: int | None = None,
                       root: Path | None = None, playback_reader=None) -> Case:
    """Start a blank observation sheet from original successful receipts and their effective frame order."""
    clips = []
    group = None
    for selection in request_ids:
        if not selection:
            raise ValueError("empty playback selection")
        key = selection if isinstance(selection,str) else selection[0]
        compiled, result = ledger.request(key), ledger.result(key)
        if result is None:
            raise ValueError("evaluation requires completed outputs")
        req = compiled.request
        variant = compiled.backend_variant
        assembled = None
        if not isinstance(selection,str):
            if root is None or playback_reader is None:
                raise ValueError("assembled playback requires its original registered segment reader")
            variant,assembled = playback_reader(root,ledger,selection)
        identity = (req.plan_sha256, compiled.condition_report.backend_name, variant, req.arm, req.seed)
        if group is not None and identity != group:
            raise ValueError("cannot mix plans, experimental arms, backend variants or seeds")
        group = identity
        if assembled is not None:
            clips.append(assembled)
            continue
        clock_ref = bounds = None
        if root is not None:
            try:
                adapter = load_backend(compiled.condition_report.backend_name,root)
            except ValueError:  # External adapters without a registered timing reader use the M0 native FPS.
                adapter = None
            reader = getattr(adapter,"video_manifest",None)
            if reader:
                clock_ref = reader(compiled)
                media = json.loads(clock_ref.read_bytes(root))
                times = media["pts_seconds"]
                if (media["frames"] != [f.model_dump() for f in result.raw_frames] or media["fps"] != result.fps
                        or (media["width"],media["height"]) != (result.width,result.height)
                        or len(times) != len(result.raw_frames) or any(b <= a for a,b in zip(times,times[1:]))):
                    raise LedgerConflict("native timing manifest differs from the original media")
                FileRef.model_validate(media["source"]).verify(root)
                start = times[result.effective_indices[0]]
                bounds = tuple(times[i]-start for i in result.effective_indices)
                bounds += (times[-1]-start+1/result.fps,)
        clips.append(Clip(track=req.track, request_id=key, result_sha256=result.fingerprint(), fps=result.fps,
                          frames=tuple(FrameEvidence(image=f) for f in result.effective_frames),
                          boundaries=bounds,clock_receipt=clock_ref))
    if not group:
        raise ValueError("no completed tracks")
    return Case(plan_sha256=group[0], backend_name=group[1], backend_variant=group[2], arm=group[3],
                seed=group[4], call_limit=call_limit, clips=tuple(sorted(clips, key=lambda c: c.track)),
                observation_source="unannotated")


class Policy(Contract):
    actor_height_px: Rate  # independently measured reference height on the shared pixel grid
    contact_tolerance_px: Annotated[float, Field(ge=0)] = DEFAULT_CONTACT_TOLERANCE_PX
    movement_threshold_px: Annotated[float, Field(gt=0)] = 1
    max_shift_px: Count = 0
    max_timing_frames: Count = 0
    palette: tuple[str, ...] | None = None
    chroma_key: str | None = None
    alpha_threshold: Annotated[int, Field(ge=1, le=255)] = 128
    min_coverage: Annotated[float, Field(ge=0, le=1)] = .5


class Sample(Contract):
    tick: Count
    start: float
    end: float
    actor_index: Count | None
    prop_index: Count | None
    actor_origin: Literal["generated","input_anchor"] | None
    prop_origin: Literal["generated","input_anchor"] | None
    effector: Point | None
    target: Point | None
    foot_y: float | None
    responded: bool | None
    static_counts: tuple[Count, Count] | None
    ownership_counts: tuple[Count, Count] | None
    image: FileRef  # composite for visual audit on this half-open interval


class ScoredPass(Contract):
    metrics: EvaluationMetrics
    samples: tuple[Sample, ...]
    generated_visible_contact_frames: Count
    generated_only_cpe: float | None


class Scorecard(Contract):
    plan: InteractionEventPlan
    case: Case
    policy: Policy
    report: EvaluationReport
    pre: ScoredPass
    post: ScoredPass
    alignment_note: Text
    repaired_case: Case | None = None
    repaired: ScoredPass | None = None

    @model_validator(mode="after")
    def bind_passes(self):
        r = self.report
        if (self.case.plan_sha256 != self.plan.fingerprint() or r.event_id != self.plan.spec.event_id
                or (r.arm, r.backend_name, r.source_sha256) != (self.case.arm, self.case.backend_name, self.case.source_digest())
                or r.pre_calibration != self.pre.metrics or r.post_l1 != self.post.metrics
                or (self.repaired_case is None) != (self.repaired is None)
                or r.after_local_repair != (self.repaired.metrics if self.repaired else None)
                or r.repaired_source_sha256 != (self.repaired_case.source_digest() if self.repaired_case else None)):
            raise ValueError("scorecard and source or pass identity disagree")
        return self


def _image(root: Path, ref: FileRef) -> Image.Image:
    with Image.open(BytesIO(ref.read_bytes(root))) as im:
        if im.format not in ("PNG", "JPEG") or getattr(im, "n_frames", 1) != 1:
            raise ValueError("expected an original single-frame raster")
        return im.copy()


def _mask(root: Path, ref: FileRef, size) -> Image.Image:
    mask = _image(root, ref)
    if mask.mode not in ("L", "1") or mask.size != size:
        raise ValueError("observation mask does not share the stage grid")
    mask = mask.convert("L")
    if sum(mask.histogram()[1:255]):
        raise ValueError("expected an explicitly reviewed binary mask")
    return mask


def _seen(point: Landmark | None, im: Image.Image) -> Point | None:
    if not point or point.state != "visible":
        return None
    x, y = point.xy
    if not (0 <= x < im.width and 0 <= y < im.height):
        raise ValueError("observed point lies outside the stage")
    return point.xy if im.getpixel((floor(x), floor(y)))[3] else None


@dataclass(frozen=True)
class _Frame:
    image: Image.Image
    index: int
    origin: str
    effector: Point | None
    target: Point | None
    foot: Point | None
    responded: bool | None
    static: tuple[int, int] | None
    ownership: tuple[int, int] | None


@dataclass(frozen=True)
class _Layer:
    frames: tuple[_Frame, ...]
    native: tuple[Image.Image, ...]
    clock: tuple[Fraction, ...]

    def at(self, t: Fraction) -> _Frame | None:
        i = bisect_right(self.clock, t)-1
        return self.frames[i] if 0 <= i < len(self.frames) else None


def _prepare(root: Path, clip: Clip, size: tuple[int, int], policy: Policy) -> _Layer:
    for receipt in {p.receipt for f in clip.frames for p in (f.effector,f.target,f.foot) if p and p.receipt}:
        receipt.verify(root)
    native = tuple(_image(root, f.image) for f in clip.frames)
    masks = None
    if any(f.foreground is not None for f in clip.frames):
        if any(f.foreground is None for f in clip.frames):
            raise ValueError("foreground observations must cover every input frame")
        masks = tuple(_image(root, f.foreground) for f in clip.frames)
    frames = pixelize_frames(native, size, palette=policy.palette, chroma_key=policy.chroma_key,
                             foreground_masks=masks, min_coverage=policy.min_coverage, alpha_threshold=policy.alpha_threshold)
    static_ref = _image(root, clip.static_reference) if clip.static_reference else None
    prepared = []
    initial_target = _seen(clip.frames[0].target, frames[0])
    for i, (im, f) in enumerate(zip(frames, clip.frames, strict=True)):
        target = _seen(f.target, im)
        responded = f.responded
        if responded is None and initial_target is not None and target is not None:
            responded = hypot(target[0]-initial_target[0], target[1]-initial_target[1]) >= policy.movement_threshold_px
        static = owned = None
        if f.static_visible:
            roi = _mask(root, f.static_visible, size)
            changed = detect_static_changes(static_ref, im, roi)
            static = changed.histogram()[255], roi.histogram()[255]
        if f.ownership_reviewed:
            roi = _mask(root, f.ownership_reviewed, size)
            foreign = _mask(root, f.foreign_pixels, size)
            if ImageChops.subtract(foreign, roi).getbbox() or ImageChops.subtract(roi, im.getchannel("A")).getbbox():
                raise ValueError("ownership observations must be subsets of reviewed, visible pixels")
            owned = foreign.histogram()[255], roi.histogram()[255]
        origin = clip.origins[i].kind if clip.origins else "generated"
        prepared.append(_Frame(im, i, origin, _seen(f.effector, im), target, _seen(f.foot, im), responded, static, owned))
    return _Layer(tuple(prepared), native, clip.clock())


def _calibrate(layers: dict[str, _Layer], plan: InteractionEventPlan, policy: Policy, offsets=None):
    merged = "merged" in layers
    role = "merged" if merged else "prop"
    moving = layers[role]
    images = tuple(f.image for f in moving.frames)
    budget = L1Budget(policy.max_shift_px, policy.max_timing_frames)
    event_clock = tuple(i/Fraction(str(plan.spec.fps)) for i in range(plan.spec.total_frames+1))
    contact = plan.choreography.contact_frame
    actor = layers.get("actor", moving).at(event_clock[contact])
    # An onset is identifiable only after a fully observed prefix. Otherwise use the native contact sample.
    observed = next((i for i, f in enumerate(moving.frames) if f.responded is not False), None)
    has_onset = observed is not None and moving.frames[observed].responded is True
    if not has_onset:
        observed = bisect_right(moving.clock, event_clock[contact])-1
    f = moving.frames[observed] if 0 <= observed < len(images) else None
    note = "bounded stage registration"
    if offsets is not None or not f or f.target is None or actor is None or actor.effector is None:
        shift, timing = offsets or ((0, 0), 0)
        alignment = align_l1(images, budget=budget, shift_xy_px=shift, timing_shift_frames=timing, pre_pixel_frames=moving.native)
        note = "replayed original offsets" if offsets else "identity; insufficient visible registration landmarks"
    else:
        target_xy = f.target if merged else actor.effector
        timing_index = contact if has_onset and moving.clock == event_clock else observed
        alignment = fit_l1(images, observed=(*f.target, observed), target=(*target_xy, timing_index),
                           budget=budget, pre_pixel_frames=moving.native)
        if merged:
            note = "joint layer; relative placement fixed"
        if moving.clock != event_clock:
            note += "; native clocks differ, timing fixed"
    dx, dy = alignment.l1_shift_xy_px
    def placed(point):
        return None if point is None else (point[0]+dx, point[1]+dy)
    shifted = []
    for image, index in zip(alignment.frames, alignment.source_indices, strict=True):
        original = moving.frames[index]
        shifted.append(replace(original, image=image, effector=placed(original.effector), target=placed(original.target),
                               foot=placed(original.foot)))
    return {**layers, role: replace(moving, frames=tuple(shifted))}, alignment, note


def _preview(root: Path, image: Image.Image) -> FileRef:
    out = BytesIO()
    image.save(out, format="PNG")
    return _blob(root, out.getvalue(), "png")


def _ratio(samples, attr):
    counts = [(getattr(s, attr), s.end-s.start) for s in samples if getattr(s, attr) is not None]
    denominator = fsum(c[1]*duration for c, duration in counts)
    return fsum(c[0]*duration for c, duration in counts)/denominator if denominator else None


def _contact_distance(group: list[Sample]) -> tuple[float, float] | None:
    """Mean and maximum distance within one event tick; incomplete visibility has no score."""
    if not group or any(s.effector is None or s.target is None for s in group):
        return None
    distances = [hypot(s.effector[0]-s.target[0], s.effector[1]-s.target[1]) for s in group]
    duration = group[-1].end-group[0].start
    return fsum(d*(s.end-s.start) for d,s in zip(distances,group))/duration, max(distances)


def _samples_by_tick(plan: InteractionEventPlan, samples: tuple[Sample, ...] | list[Sample]) -> list[list[Sample]]:
    ticks = [[] for _ in range(plan.spec.total_frames)]
    for sample in samples:
        ticks[sample.tick].append(sample)
    return ticks


def compare_contact_windows(left: Scorecard, right: Scorecard, *, calibration: Literal["pre","post"] = "pre") -> dict:
    """Compare the complete common hold on a shared event rate, aligned at registered first contact."""
    if left.plan.spec.fps != right.plan.spec.fps or calibration not in ("pre","post"):
        raise ValueError("paired contact comparison requires a common event FPS and a pre/post pass")
    def by_offset(card):
        c = card.plan.choreography
        ticks = _samples_by_tick(card.plan, getattr(card, calibration).samples)
        return {i-c.contact_frame: _contact_distance(ticks[i]) for start,stop in contact_windows(c)
                for i in range(start,stop)}
    a, b = by_offset(left), by_offset(right)
    shared = sorted(a.keys() & b.keys())
    visible = [t for t in shared if a[t] is not None and b[t] is not None]
    def average(ticks):
        return fsum(ticks[t][0] for t in visible)/len(visible) if visible else None
    return {"calibration": calibration, "fps": left.plan.spec.fps, "alignment": "relative_to_first_planned_contact",
            "left_plan_sha256": left.plan.fingerprint(), "right_plan_sha256": right.plan.fingerprint(),
            "left_hold_windows": contact_windows(left.plan.choreography),
            "right_hold_windows": contact_windows(right.plan.choreography),
            "common_offsets": shared, "paired_visible_offsets": visible, "unknown_pairs": len(shared)-len(visible),
            "left_mean_px": average(a), "right_mean_px": average(b)}


def _metrics(plan: InteractionEventPlan, policy: Policy, samples: list[Sample]):
    c, n = plan.choreography, plan.spec.total_frames
    ticks = _samples_by_tick(plan, samples)
    contact = [i for start, stop in contact_windows(c) for i in range(start, stop)]
    distances, generated, detached = [], [], 0
    for i in contact:
        group = ticks[i]
        distance = _contact_distance(group)
        if distance is None:
            continue
        mean, peak = distance
        distances.append(mean)
        if all(s.actor_origin == s.prop_origin == "generated" for s in group):
            generated.append(distances[-1])
        detached += peak > policy.contact_tolerance_px
    early = ticks[:c.contact_frame]
    early_states = [True if any(s.responded is True for s in group)
                    else None if any(s.responded is None for s in group) else False for group in early]
    first_change = next((s for s in samples if s.responded is not False), None)
    onset = first_change.tick-c.contact_frame if first_change and first_change.responded is True else None
    feet = [abs(s.foot_y-c.stage.ground_y) for s in samples if s.foot_y is not None]
    hand = ticks[c.contact_frame][0].effector
    effective = sum(all(s.prop_index is not None for s in group) for group in ticks)
    metrics = EvaluationMetrics(planned_contact_frames=len(contact), visible_contact_frames=len(distances),
                cpe=fsum(distances)/(len(distances)*policy.actor_height_px) if distances else None,
                detachment_frames=detached if distances else None, unknown_occlusion_ratio=1-len(distances)/len(contact),
                par=early_states.count(True)/effective if effective and None not in early_states else None, onset_offset_frames=onset,
                foot_drift_px=max(feet) if feet else None, static_region_drift=_ratio(samples, "static_counts"),
                layer_bleed_ratio=_ratio(samples, "ownership_counts"), reach_y_px=hand[1] if hand is not None else None)
    return metrics, len(generated), fsum(generated)/(len(generated)*policy.actor_height_px) if generated else None


def _score(root: Path, plan: InteractionEventPlan, layers: dict[str, _Layer], policy: Policy) -> ScoredPass:
    s = plan.spec
    rate = Fraction(str(s.fps))
    end = s.total_frames/rate
    edges = {i/rate for i in range(s.total_frames+1)}
    for layer in layers.values():
        edges.update(t for t in layer.clock if 0 <= t <= end)
    edges = sorted(edges)
    empty = Image.new("RGBA", (s.stage_width, s.stage_height))
    samples = []
    for lo, hi in zip(edges, edges[1:]):
        if "merged" in layers:
            a = p = layers["merged"].at(lo)
            canvas = a.image if a else empty
            owned = None
        else:
            a, p = layers["actor"].at(lo), layers["prop"].at(lo)
            canvas = Image.alpha_composite(p.image if p else empty, a.image if a else empty)
            parts = [f.ownership for f in (a,p) if f and f.ownership is not None]
            owned = tuple(map(sum, zip(*parts))) if parts else None
        samples.append(Sample(tick=int(lo*rate), start=float(lo), end=float(hi), actor_index=a.index if a else None,
                       prop_index=p.index if p else None, actor_origin=a.origin if a else None,prop_origin=p.origin if p else None,
                       effector=a.effector if a else None, target=p.target if p else None,
                       foot_y=a.foot[1] if a and a.foot else None, responded=p.responded if p else None,
                       static_counts=p.static if p else None, ownership_counts=owned, image=_preview(root,canvas)))
    metrics,n,cpe = _metrics(plan,policy,samples)
    return ScoredPass(metrics=metrics,samples=samples,generated_visible_contact_frames=n,generated_only_cpe=cpe)


def evaluate(root: Path, ledger: ExperimentLedger, case: Case, policy: Policy, *, repaired: Case | None = None,
             playback_reader=None) -> Scorecard:
    """Validate provenance, score actual pixels, then replay one common-budget calibration on a copy."""
    expected = case_from_receipts(ledger, tuple(c.segment_ids or c.request_id for c in case.clips),root=root,
                                  playback_reader=playback_reader)
    identity = ("plan_sha256", "backend_name", "backend_variant", "arm", "seed")
    if case.repair_of or any(getattr(expected, k) != getattr(case, k) for k in identity):
        raise LedgerConflict("observation sheet belongs to another original run")
    for source, actual in zip(expected.clips, case.clips, strict=True):
        if (source.result_sha256 != actual.result_sha256 or source.fps != actual.fps or source.clock() != actual.clock()
                or (source.clock_receipt,source.segment_ids,source.origins) != (actual.clock_receipt,actual.segment_ids,actual.origins)
                or [f.image for f in source.frames] != [f.image for f in actual.frames]):
            raise LedgerConflict("observations no longer address the original effective frames")
    plan = ledger.plan(case.plan_sha256)
    size = plan.spec.stage_width, plan.spec.stage_height
    layers = {c.track: _prepare(root,c,size,policy) for c in case.clips}
    for clip in case.clips:
        for key in clip.segment_ids or (clip.request_id,):
            result = ledger.result(key)
            for omitted in set(result.raw_frames)-set(result.effective_frames):
                omitted.verify(root)
            if any(im.size != (result.width,result.height) for im in layers[clip.track].native):
                raise LedgerConflict("native frame dimensions differ from their original receipt")
    pre = _score(root,plan,layers,policy)
    moved, alignment, note = _calibrate(layers,plan,policy)
    shift, timing = alignment.l1_shift_xy_px, alignment.l1_timing_shift_frames
    post = _score(root,plan,moved,policy) if shift != (0,0) or timing else pre
    repair_pass = None
    if repaired:
        if (repaired.repair_of != case.source_digest() or any(getattr(case,k) != getattr(repaired,k) for k in identity)
                or repaired.source_digest() == case.source_digest()
                or any((a.request_id,a.segment_ids,a.origins,a.result_sha256,a.clock(),a.clock_receipt)
                       != (b.request_id,b.segment_ids,b.origins,b.result_sha256,b.clock(),b.clock_receipt)
                       for a,b in zip(case.clips, repaired.clips, strict=True))):
            raise ValueError("repair needs distinct media, original parent identity and the same playback clock")
        repairs = {c.track: _prepare(root,c,size,policy) for c in repaired.clips}
        if all(a.image.tobytes() == b.image.tobytes() for role in layers
               for a,b in zip(layers[role].frames, repairs[role].frames, strict=True)):
            raise ValueError("repair did not change the evaluated pixels")
        repaired_layers, _, _ = _calibrate(repairs,plan,policy,(shift,timing))
        repair_pass = _score(root,plan,repaired_layers,policy)
    report = EvaluationReport(event_id=plan.spec.event_id, arm=case.arm, backend_name=case.backend_name,
                  source_sha256=case.source_digest(), pre_calibration=pre.metrics, post_l1=post.metrics,
                  l1_shift_xy_px=shift, l1_timing_shift_frames=timing,
                  repaired_source_sha256=repaired.source_digest() if repaired else None,
                  after_local_repair=repair_pass.metrics if repair_pass else None)
    return Scorecard(plan=plan, case=case, policy=policy, report=report, pre=pre, post=post, alignment_note=note,
                     repaired_case=repaired, repaired=repair_pass)
