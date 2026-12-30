"""Version 1 wire format. Coordinates are stage pixels; frame intervals are [start, end)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_serializer, model_validator

from ..jsonio import sha256_file

COIP_SCHEMA_VERSION = 1
Id = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Hash = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Count = Annotated[int, Field(ge=0, strict=True)]
Size = Annotated[int, Field(gt=0, strict=True)]
Rate = Annotated[float, Field(gt=0, strict=True)]
Ratio = Annotated[float, Field(ge=0, le=1)]
Point = tuple[float, float]
Rect = tuple[int, int, Size, Size]
Arm = Literal["isolated", "text_only", "coupled_dual_track", "coupled_merged"]
Track = Literal["actor", "prop", "merged"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False, validate_default=True,
                              revalidate_instances="always")

    def canonical_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"), allow_nan=False)

    def fingerprint(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


class FileRef(Contract):
    """Content-addressed evidence with a portable path relative to the experiment directory."""
    path: Text
    sha256: Hash

    @field_validator("path")
    @classmethod
    def portable_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if (not path.parts or path.is_absolute() or PureWindowsPath(value).drive
                or "\\" in value or ":" in value or "\0" in value or ".." in path.parts):
            raise ValueError("expected a relative experiment file path")
        return path.as_posix()

    @classmethod
    def capture(cls, root: Path, file: Path) -> Self:
        resolved = (root / file).resolve(strict=True)
        relative = resolved.relative_to(root.resolve()).as_posix()
        return cls(path=relative, sha256=sha256_file(resolved))

    def _resolve(self, root: Path) -> Path:
        file = (root / self.path).resolve(strict=True)
        file.relative_to(root.resolve())
        return file

    def verify(self, root: Path) -> Path:
        file = self._resolve(root)
        if sha256_file(file) != self.sha256:
            raise ValueError(f"file content changed: {self.path}")
        return file

    def read_bytes(self, root: Path) -> bytes:
        """Use these exact verified bytes for a provider upload or receipt parse."""
        data = self._resolve(root).read_bytes()
        if hashlib.sha256(data).hexdigest() != self.sha256:
            raise ValueError(f"file content changed: {self.path}")
        return data


class InteractionEventSpec(Contract):
    event_id: Id
    prompt: Text
    actor_image: FileRef
    prop_image: FileRef
    stage_width: Size
    stage_height: Size
    fps: Rate
    total_frames: Size
    interaction_kind: Text


class PartPoint(Contract):
    name: Text
    xy: Point
    source: Literal["visible", "inferred"]


class SharedStage(Contract):
    width: Size
    height: Size
    actor_rect: Rect
    prop_rect: Rect
    ground_y: Count

    @model_validator(mode="after")
    def ground_in_stage(self) -> Self:
        if self.ground_y > self.height:
            raise ValueError("ground_y is outside the stage")
        return self


class InteractionPhase(Contract):
    phase_id: Id
    label: Text
    start_frame: Count
    end_frame: Size
    contact_active: bool
    actor_motion: Text
    prop_motion: Text


class KeyframeSpec(Contract):
    frame: Count
    actor_xy: Point | None = None
    prop_xy: Point | None = None
    actor_image: FileRef | None = None
    prop_image: FileRef | None = None
    merged_image: FileRef | None = None

    @model_validator(mode="after")
    def has_condition(self) -> Self:
        if all(value is None for key, value in self if key != "frame"):
            raise ValueError("a keyframe must contain a point or reference")
        return self


class Choreography(Contract):
    stage: SharedStage
    actor_effector: PartPoint
    prop_target: PartPoint
    prop_pivot: PartPoint | None = None
    phases: Annotated[tuple[InteractionPhase, ...], Field(min_length=1)]
    contact_frame: Count
    release_frame: Count | None = None
    keyframe_specs: tuple[KeyframeSpec, ...] = ()

    def key_images(self) -> tuple[FileRef, ...]:
        return tuple(image for k in self.keyframe_specs for image in (k.actor_image, k.prop_image, k.merged_image)
                     if image is not None)

    @model_validator(mode="after")
    def validate_timeline(self) -> Self:
        for point in (self.actor_effector, self.prop_target, self.prop_pivot):
            if point and point.source == "visible":
                x, y = point.xy
                if not (0 <= x < self.stage.width and 0 <= y < self.stage.height):
                    raise ValueError("a visible part point must be on the shared stage")
        cursor = 0
        phase_ids = set()
        for phase in self.phases:
            if phase.phase_id in phase_ids or phase.start_frame != cursor or phase.end_frame <= cursor:
                raise ValueError("phases must have unique IDs and tile the timeline in order")
            phase_ids.add(phase.phase_id)
            cursor = phase.end_frame
        contact = [p for p in self.phases if p.contact_active]
        if not contact or self.contact_frame != contact[0].start_frame:
            raise ValueError("contact_frame must be the first contact phase start")
        release = None if self.phases[-1].contact_active else contact[-1].end_frame
        if self.release_frame != release:
            raise ValueError("release_frame must mark final release, or be null for sustained contact")
        keys = [k.frame for k in self.keyframe_specs]
        if keys != sorted(set(keys)) or (keys and keys[-1] >= cursor):
            raise ValueError("keyframes must be distinct, ordered and inside the timeline")
        return self


class InteractionEventPlan(Contract):
    coip_schema_version: Literal[1] = COIP_SCHEMA_VERSION
    spec: InteractionEventSpec
    choreography: Choreography

    @model_validator(mode="after")
    def agrees_with_spec(self) -> Self:
        c, s = self.choreography, self.spec
        if (c.stage.width, c.stage.height, c.phases[-1].end_frame) != (s.stage_width, s.stage_height, s.total_frames):
            raise ValueError("planned canvas and timeline must match the input spec")
        return self

    def for_track(self, *, request_id: str, arm: Arm, track: Track, seed: int | None = None) -> BackendRequest:
        """Project before invoking any adapter so baseline arms cannot read joint visual evidence."""
        s, c = self.spec, self.choreography
        coupled = arm in ("coupled_dual_track", "coupled_merged")
        prompt = s.prompt
        if arm != "isolated":
            prompt += "\n" + "\n".join(
                f"[{p.start_frame},{p.end_frame}) {p.label}: {p.actor_motion} / {p.prop_motion}"
                for p in c.phases
            )
        return BackendRequest(
            request_id=request_id, event_id=s.event_id, plan_sha256=self.fingerprint(), arm=arm, track=track, prompt=prompt,
            actor_image=s.actor_image if coupled or track == "actor" else None,
            prop_image=s.prop_image if coupled or track == "prop" else None,
            choreography=c if coupled else None, target_width=s.stage_width, target_height=s.stage_height,
            target_frames=s.total_frames, fps=s.fps, seed=seed,
        )


class BackendRequest(Contract):
    coip_schema_version: Literal[1] = COIP_SCHEMA_VERSION
    request_id: Id
    event_id: Id
    plan_sha256: Hash
    arm: Arm
    track: Track
    prompt: Text
    actor_image: FileRef | None = None
    prop_image: FileRef | None = None
    choreography: Choreography | None = None
    target_width: Size
    target_height: Size
    target_frames: Size
    fps: Rate
    seed: int | None = None

    @model_validator(mode="after")
    def enforce_arm(self) -> Self:
        coupled = self.arm in ("coupled_dual_track", "coupled_merged")
        if (self.track == "merged") != (self.arm == "coupled_merged"):
            raise ValueError("merged track belongs exclusively to the merged arm")
        if ((self.actor_image is not None) != (coupled or self.track == "actor")
                or (self.prop_image is not None) != (coupled or self.track == "prop")
                or (self.choreography is not None) != coupled):
            raise ValueError("references or spatial guidance do not match the experimental arm")
        if self.choreography:
            c = self.choreography
            if (c.stage.width, c.stage.height, c.phases[-1].end_frame) != (
                    self.target_width, self.target_height, self.target_frames):
                raise ValueError("requested canvas or duration does not match the choreography")
        return self

    def files(self) -> tuple[FileRef, ...]:
        images = [self.actor_image, self.prop_image]
        if self.choreography:
            images.extend(self.choreography.key_images())
        return tuple(dict.fromkeys(image for image in images if image is not None))

    def condition_names(self) -> tuple[str, ...]:
        names = ["prompt", "canvas", "fps", "frames"]
        names.extend(k for k in ("actor_image", "prop_image", "seed") if getattr(self, k) is not None)
        if self.choreography:
            names.extend(("stage", "phases", "actor_effector", "prop_target", "contact_window"))
            if self.choreography.prop_pivot:
                names.append("prop_pivot")
            for k in self.choreography.keyframe_specs:
                names.extend(f"keyframe:{k.frame}:{key}" for key, value in k if key != "frame" and value is not None)
        return tuple(names)


class BackendCapabilities(Contract):
    name: Id
    supported_canvas_sizes: tuple[tuple[Size, Size], ...] | None = None  # None = arbitrary rectangle
    min_frames: Size = 1
    max_frames: Size | None = None
    supported_frame_counts: tuple[Size, ...] | None = None
    requires_even_frames: bool = False
    supports_start_end_frames: bool
    outputs_transparent_alpha: bool
    prompt_char_limit: Size | None = None
    billable: bool

    @model_validator(mode="after")
    def frame_range(self) -> Self:
        if self.max_frames is not None and self.max_frames < self.min_frames:
            raise ValueError("empty frame range")
        if self.supported_frame_counts is not None:
            if not self.supported_frame_counts or any(
                n < self.min_frames or (self.max_frames is not None and n > self.max_frames)
                or (self.requires_even_frames and n % 2) for n in self.supported_frame_counts
            ):
                raise ValueError("discrete frame counts conflict with advertised limits")
        if self.supported_canvas_sizes == ():
            raise ValueError("expected supported canvas sizes or null for any rectangle")
        return self


class ConditionUse(Contract):
    name: Text
    status: Literal["native", "approximated", "dropped"]
    applied: Text | None = None
    reason: Text | None = None

    @model_validator(mode="after")
    def explain(self) -> Self:
        if (self.applied is None) != (self.status == "dropped"):
            raise ValueError("record what was applied; a dropped condition has no applied value")
        if self.status != "native" and self.reason is None:
            raise ValueError("a condition loss needs a reason")
        return self


class ConditionReport(Contract):
    backend_name: Id
    conditions: tuple[ConditionUse, ...]


class CompiledRequest(Contract):
    request: BackendRequest
    backend_variant: Text  # Adapter, model and settings identity; excludes credentials.
    condition_report: ConditionReport

    @model_validator(mode="after")
    def covers_every_condition(self) -> Self:
        names = [item.name for item in self.condition_report.conditions]
        if len(set(names)) != len(names) or set(names) != set(self.request.condition_names()):
            raise ValueError("report each requested condition exactly once")
        return self


class BackendResult(Contract):
    request_id: Id
    provider_job_id: Text
    width: Size
    height: Size
    fps: Rate
    raw_frames: Annotated[tuple[FileRef, ...], Field(min_length=1)]
    effective_indices: Annotated[tuple[Count, ...], Field(min_length=1)]
    condition_report: ConditionReport
    cost_usd: Annotated[float, Field(ge=0)] | None = None
    # The original sprite manifest binds the derived frames and the native video manifest.
    sprite_manifest: FileRef | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if self.sprite_manifest is None:
            data.pop("sprite_manifest", None)  # Preserve existing receipts and fingerprints.
        return data

    @model_validator(mode="after")
    def valid_indices(self) -> Self:
        indices = self.effective_indices
        if tuple(sorted(set(indices))) != indices or indices[-1] >= len(self.raw_frames):
            raise ValueError("effective indices must be an ordered subsequence of actual raw frames")
        return self

    @property
    def effective_frames(self) -> tuple[FileRef, ...]:
        return tuple(self.raw_frames[i] for i in self.effective_indices)


class FailureEvidence(Contract):
    files: tuple[FileRef, ...] = ()
    cost_usd: Annotated[float, Field(ge=0)] | None = None


class EvaluationMetrics(Contract):
    planned_contact_frames: Count
    visible_contact_frames: Count
    cpe: Annotated[float, Field(ge=0)] | None
    par: Ratio | None
    onset_offset_frames: int | None
    foot_drift_px: Annotated[float, Field(ge=0)] | None
    static_region_drift: Ratio | None
    detachment_frames: Count | None
    layer_bleed_ratio: Ratio | None
    unknown_occlusion_ratio: Ratio | None
    reach_y_px: float | None

    @model_validator(mode="after")
    def observable_contact(self) -> Self:
        if self.visible_contact_frames > self.planned_contact_frames:
            raise ValueError("visible contact count exceeds the measured window")
        if (self.cpe is None) != (self.visible_contact_frames == 0):
            raise ValueError("CPE needs visible contact evidence")
        return self


class EvaluationReport(Contract):
    coip_schema_version: Literal[1] = COIP_SCHEMA_VERSION
    event_id: Id
    backend_name: Id
    arm: Arm
    source_sha256: Hash
    pre_calibration: EvaluationMetrics
    post_l1: EvaluationMetrics
    l1_shift_xy_px: tuple[int, int]
    l1_timing_shift_frames: int
    repaired_source_sha256: Hash | None = None
    after_local_repair: EvaluationMetrics | None = None

    @model_validator(mode="after")
    def bind_repair(self) -> Self:
        if (self.after_local_repair is None) != (self.repaired_source_sha256 is None):
            raise ValueError("local repair scores require their own artifact fingerprint")
        return self
