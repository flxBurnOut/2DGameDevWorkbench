"""Offline contact-marker animation. These synthetic PNGs test transport and timing, not art quality."""
from __future__ import annotations

import hashlib
import io
import re
import tempfile
from pathlib import Path
from typing import Annotated

from PIL import Image, ImageDraw
from pydantic import Field

from ..contracts import (BackendCapabilities, BackendRequest, BackendResult, CompiledRequest,
                         ConditionReport, ConditionUse, Contract, FileRef, Hash, Point)
from .base import MotionBackend, PollResult


class _FrameManifest(Contract):
    compiled_sha256: Hash
    frames: Annotated[tuple[FileRef, ...], Field(min_length=1)]


def _sample(points: dict[int, Point], frame: int) -> Point:
    """Piecewise linear motion of a diagnostic marker, never an observation of generated art."""
    times = sorted(points)
    if frame <= times[0]:
        return points[times[0]]
    for start, end in zip(times, times[1:]):
        if frame <= end:
            a, b = points[start], points[end]
            t = (frame - start) / (end - start)
            return a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
    return points[times[-1]]


class FixtureBackend(MotionBackend):
    def __init__(self, root: Path, *, response_delay_frames: int = 0, drift_x_px: int = 0):
        super().__init__(root)
        self.response_delay_frames = response_delay_frames
        self.drift_x_px = drift_x_px

    @property
    def variant(self) -> str:
        return f"markers-v1/delay={self.response_delay_frames}/drift-x={self.drift_x_px}"

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(name="fixture", supports_start_end_frames=False,
                                   outputs_transparent_alpha=True, billable=False)

    def compile_request(self, request: BackendRequest) -> CompiledRequest:
        exact = {
            "canvas": f"{request.target_width}x{request.target_height}", "fps": str(request.fps),
            "frames": str(request.target_frames), "seed": str(request.seed),
        }
        conditions = []
        for name in request.condition_names():
            if name in exact:
                use = ConditionUse(name=name, status="native", applied=exact[name])
            elif name in ("actor_image", "prop_image"):
                use = ConditionUse(name=name, status="approximated", applied="digest-based marker color",
                                   reason="fixture does not reproduce the reference appearance")
            elif name in ("actor_effector", "prop_target") or name.endswith((":actor_xy", ":prop_xy")):
                use = ConditionUse(name=name, status="approximated", applied="pixel marker coordinates",
                                   reason="positions are rounded to pixels; no articulated body")
            elif name == "contact_window":
                use = ConditionUse(name=name, status="approximated", applied=self.variant,
                                   reason="marker response uses the scripted contact and diagnostic offset")
            elif name == "stage":
                use = ConditionUse(name=name, status="approximated", applied="shared canvas coordinates",
                                   reason="the marker renderer ignores body extents and ground contact")
            else:
                use = ConditionUse(name=name, status="dropped", reason="not interpreted by the marker renderer")
            conditions.append(use)
        return CompiledRequest(request=request, backend_variant=self.variant,
                               condition_report=ConditionReport(backend_name="fixture", conditions=tuple(conditions)))

    def _render(self, request: BackendRequest):
        width, height, n = request.target_width, request.target_height, request.target_frames
        c = request.choreography
        start = c.actor_effector.xy if c else (width * .25, height * .5)
        target = c.prop_target.xy if c else (width * .7, height * .5)
        contact = c.contact_frame if c else n // 2
        actor = {0: start, contact: target}
        prop = {0: target}
        if c:
            if c.release_frame is not None:
                actor[n - 1] = start
            for k in c.keyframe_specs:
                if k.actor_xy is not None:
                    actor[k.frame] = k.actor_xy
                if k.prop_xy is not None:
                    prop[k.frame] = k.prop_xy
        for frame in range(n):
            canvas = Image.new("RGBA", (width, height))
            draw = ImageDraw.Draw(canvas)
            for role, ref in (("prop", request.prop_image), ("actor", request.actor_image)):
                if request.track not in (role, "merged"):
                    continue
                digest = hashlib.sha256(f"{role}/{ref.sha256}/{request.seed}".encode()).digest()
                time = frame - self.response_delay_frames if role == "prop" else frame
                x, y = _sample(prop if role == "prop" else actor, time)
                if role == "actor" and n > 1:
                    x += self.drift_x_px * frame / (n - 1)
                x, y = round(x), round(y)
                if role == "prop":
                    color = (digest[0], 220 if time >= contact else 75, digest[2], 255)
                    draw.rectangle((x - 2, y - 2, x + 2, y + 2), fill=color)
                else:
                    draw.point((x, y), fill=(*digest[:3], 255))
            yield canvas

    def _submit(self, compiled: CompiledRequest) -> str:
        digest = compiled.fingerprint()
        job_id = "fixture-" + digest
        jobs = self.root / "fixture-jobs"
        jobs.mkdir(parents=True, exist_ok=True)
        target = jobs / job_id
        if not target.is_dir():
            with tempfile.TemporaryDirectory(dir=jobs) as temp:
                staging = Path(temp) / "frames"
                staging.mkdir()
                frames = []
                for i, canvas in enumerate(self._render(compiled.request)):
                    name = f"{i:04d}.png"
                    buffer = io.BytesIO()
                    canvas.save(buffer, format="PNG")
                    data = buffer.getvalue()
                    (staging / name).write_bytes(data)
                    frames.append(FileRef(path=f"fixture-jobs/{job_id}/{name}", sha256=hashlib.sha256(data).hexdigest()))
                manifest = _FrameManifest(compiled_sha256=digest, frames=tuple(frames))
                (staging / "frames.json").write_text(manifest.canonical_json(), encoding="utf-8")
                try:
                    staging.rename(target)
                except OSError:
                    if not target.is_dir():
                        raise
        return job_id

    def poll(self, job_id: str) -> PollResult:
        if not re.fullmatch(r"fixture-[0-9a-f]{64}", job_id):
            raise ValueError("invalid fixture job ID")
        manifest = FileRef.capture(self.root, self.root / "fixture-jobs" / job_id / "frames.json")
        return PollResult(job_id=job_id, status="succeeded", raw_output=manifest)

    def normalize_output(self, raw: PollResult, compiled: CompiledRequest) -> BackendResult:
        if raw.status != "succeeded" or raw.job_id != "fixture-" + compiled.fingerprint():
            raise ValueError("fixture receipt does not match this request")
        manifest = _FrameManifest.model_validate_json(raw.raw_output.read_bytes(self.root))
        if manifest.compiled_sha256 != compiled.fingerprint() or len(manifest.frames) != compiled.request.target_frames:
            raise ValueError("unexpected fixture frame manifest")
        return BackendResult(request_id=compiled.request.request_id, provider_job_id=raw.job_id,
                             width=compiled.request.target_width, height=compiled.request.target_height,
                             fps=compiled.request.fps,
                             raw_frames=manifest.frames, effective_indices=tuple(range(len(manifest.frames))),
                             condition_report=compiled.condition_report, cost_usd=0)
