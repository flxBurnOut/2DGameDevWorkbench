"""One PixelLab POST per ledger request. Interpolation anchors belong to playback, not raw evidence."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from io import BytesIO
import json
from pathlib import Path
import re
import sys
from typing import Literal

import httpx
from PIL import Image

from ...providers.base import ImagePayloadError
from ...providers.pixellab import poll_identity_mismatch
from ..contracts import BackendCapabilities, BackendRequest, BackendResult, CompiledRequest, FailureEvidence, FileRef
from ..frame_ops import select_effective_frames
from ..ledger import ExperimentLedger, LedgerConflict
from ..prompt_compiler import MotionProgram, PhaseCue, phase_cue
from . import (
    _RecordedBackend, _blob, _compiled, _cost, _endpoints, _image_bytes, _job_id,
    _json_response, _publish, _still, _upload_bytes,
)
from .base import PollResult


ANIMATE = "animate-with-text-v3"
INTERPOLATE = "interpolation-v2"
_API = "https://api.pixellab.ai/v2"
_SIZES = ((64, 64), (128, 128))


@dataclass(frozen=True)
class _Segment:
    start: int
    stop: int
    first: FileRef
    first_condition: str
    last: FileRef | None
    last_condition: str
    action: str
    cue: PhaseCue | None = None


def _segment(request: BackendRequest, route: str, span: tuple[int, int] | None,
             program: MotionProgram | None = None, *, receipt_action: str | None = None) -> _Segment:
    start, stop = span if span is not None else (0, request.target_frames)
    if type(start) is not int or type(stop) is not int or not 0 <= start < stop <= request.target_frames:
        raise ValueError("expected a zero-based half-open span within the event")
    size = (request.target_width, request.target_height)
    if size not in _SIZES:
        raise ValueError("this PixelLab adapter supports 64x64 and 128x128 stage images")
    count = stop - start
    if route == ANIMATE and (not 4 <= count <= 16 or count % 2):
        raise ValueError("animate-with-text-v3 requires one even span of 4..16 frames")
    if route == ANIMATE and request.seed is not None and request.seed < 0:
        raise ValueError("animate-with-text-v3 requires a nonnegative seed")
    if route == INTERPOLATE and count != (16 if size[0] == 64 else 4):
        raise ValueError("interpolation span must include two anchors plus 14 or 2 intermediates for its canvas")
    c = request.choreography
    first_name, first, last_name, last = _endpoints(request, start, stop)
    if route == INTERPOLATE and last is None:
        raise ValueError("interpolation requires a materialized end image for this track")

    action = request.prompt
    cue = None
    if receipt_action is not None:
        action = receipt_action
    elif program is not None:
        # Interpolation consumes two already drawn anchors. A shared boundary
        # image must not import the neighbouring phase's action into the inbetweens.
        active = (start+1,stop-1) if route == INTERPOLATE else (start,stop)
        cue = phase_cue(request, program, *active)
        action = cue.text
    elif c:
        if span is not None:
            timeline = "\n".join(f"[{p.start_frame},{p.end_frame}) {p.label}: {p.actor_motion} / {p.prop_motion}"
                                 for p in c.phases)
            action = action.removesuffix("\n" + timeline)
            for p in c.phases:
                if p.start_frame < stop and start < p.end_frame:
                    motion = {"actor": p.actor_motion, "prop": p.prop_motion,
                              "merged": f"{p.actor_motion} / {p.prop_motion}"}[request.track]
                    action += f"\n[{max(start, p.start_frame)},{min(stop, p.end_frame)}) {p.label}: {motion}"
        action += "\nRender " + {"actor": "the actor layer only.", "prop": "the object layer only.",
                                  "merged": "both subjects together."}[request.track]
    if len(action) > 1000:
        raise ValueError("compiled PixelLab action exceeds 1000 characters")
    return _Segment(start, stop, first, first_name, last, last_name, action, cue)


class PixelLabBackend(_RecordedBackend):
    def __init__(self, root: Path, *, route: str = ANIMATE, span: tuple[int, int] | None = None,
                 api_key: str | None = None, transport: httpx.BaseTransport | None = None,
                 motion_program: MotionProgram | None = None, max_in_flight: int = 8):
        super().__init__(root)
        if route not in (ANIMATE, INTERPOLATE):
            raise ValueError("unsupported PixelLab route")
        if type(max_in_flight) is not int or max_in_flight < 1:
            raise ValueError("max_in_flight must be a positive integer")
        self.max_in_flight = max_in_flight
        self.route, self.span = route, span
        self.motion_program = motion_program
        self._api_key, self.transport = api_key, transport

    @property
    def variant(self) -> str:
        interval = "event" if self.span is None else f"{self.span[0]}-{self.span[1]}"
        variant = f"pixellab-v1/{self.route}/{interval}"
        return f"{variant}/g3-{self.motion_program.fingerprint()}" if self.motion_program is not None else variant

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(name="pixellab", supported_canvas_sizes=_SIZES, min_frames=4,
                                   max_frames=16, requires_even_frames=True,
                                   supported_frame_counts=(4, 16) if self.route == INTERPOLATE else None,
                                   supports_start_end_frames=True, outputs_transparent_alpha=True,
                                   prompt_char_limit=500 if self.route == INTERPOLATE else 1000, billable=True)

    def compile_request(self, request: BackendRequest) -> CompiledRequest:
        s = _segment(request, self.route, self.span, self.motion_program)
        if self.route == INTERPOLATE and len(s.action) > 500:
            raise ValueError("compiled PixelLab interpolation action exceeds 500 characters")
        n = s.stop - s.start
        native = {"canvas": f"{request.target_width}x{request.target_height}", s.first_condition: s.first.sha256}
        approx = {"fps": (str(request.fps), "local playback rate; no provider fps control")}
        if s.action == request.prompt:
            native["prompt"] = s.action
        else:
            approx["prompt"] = (s.action, "action scoped to the rendered layer and interval")
        if s.last is not None:
            native[s.last_condition] = s.last.sha256
        if s.cue is not None:
            approx.update({k:(v,"qualitative condition in this phase; no numeric trajectory sent")
                           for k,v in s.cue.expressed.items()})
        elif request.choreography:
            approx["phases"] = (s.action, "timing expressed in the action text")
        if self.route == ANIMATE:
            if request.seed is not None:
                native["seed"] = str(request.seed)
            if n == request.target_frames:
                native["frames"] = str(n)
            else:
                approx["frames"] = (f"{n} frames at [{s.start},{s.stop})", "one segment of the registered event")
        else:
            approx["frames"] = (f"{n - 2} generated + 2 input anchors at [{s.start},{s.stop})",
                                "intermediate count fixed by the interpolation canvas")
        return _compiled(self, request, native, approx)

    def _key(self) -> str:
        if self._api_key is None:
            from ...settings import HarnessSettings
            key = HarnessSettings.load().pixellab_api_key
        else:
            key = self._api_key
        if not key:
            raise ValueError("PixelLab credential is required")
        return key

    def _ready(self) -> None:
        self._key()

    def _inputs(self, request: BackendRequest) -> tuple[tuple[FileRef, ...], tuple[int, int]]:
        s = _segment(request, self.route, self.span, self.motion_program)
        refs = (s.first,) if s.last is None else (s.first, s.last)
        return refs, (request.target_width, request.target_height)

    def _submit(self, compiled: CompiledRequest) -> str:
        req = compiled.request
        s = _segment(req, self.route, self.span, self.motion_program)

        def image(ref: FileRef) -> dict:
            data, fmt = _upload_bytes(self.root, ref)
            return {"type": "base64", "format": fmt, "base64": base64.b64encode(data).decode("ascii")}

        if self.route == INTERPOLATE:
            size = {"width": req.target_width, "height": req.target_height}
            body = {"start_image": {"image": image(s.first), "size": size},
                    "end_image": {"image": image(s.last), "size": size},
                    "image_size": size, "action": s.action}
        else:
            body = {"first_frame": image(s.first), "action": s.action, "frame_count": s.stop - s.start,
                    "no_background": True}
            if s.last:
                body["last_frame"] = image(s.last)
            if req.seed is not None:
                body["seed"] = req.seed
        reply = _json_response("POST", f"{_API}/{self.route}", key=self._key(), transport=self.transport,
                               limit=32 << 20, payload=body)
        if "background_job_id" in reply:
            return self._accept(compiled, _job_id(reply["background_job_id"]), _cost(reply))
        if self.route == INTERPOLATE and isinstance(reply.get("images"), list) and reply["images"]:
            job_id = "inline-" + compiled.fingerprint()
            self._images(job_id, compiled, reply["images"], _cost(reply), failed=False, fps=req.fps)
            return self._accept(compiled, job_id)
        raise ValueError("missing original PixelLab acknowledgement")

    def poll(self, job_id: str) -> PollResult:
        compiled = self._bound(job_id)
        saved = self._saved_poll(compiled, job_id)
        if saved:
            return saved
        reply = _json_response("GET", f"{_API}/background-jobs/{_job_id(job_id)}", key=self._key(),
                               limit=48 << 20, transport=self.transport)
        if poll_identity_mismatch(reply, job_id):
            raise LedgerConflict("PixelLab poll returned a different job")
        status = reply.get("status")
        if status in ("processing", "pending", "queued", "running"):
            return self._pending(compiled, job_id, reply)
        if status not in ("completed", "failed"):
            raise ValueError("unrecognized PixelLab poll status")
        last = reply.get("last_response")
        last = last if isinstance(last, dict) else {}
        return self._images(job_id, compiled, last.get("images"), self._job_cost(compiled, reply), failed=status == "failed",
                            fps=last.get("fps", compiled.request.fps))

    def _images(self, job_id: str, compiled: CompiledRequest, values: object, cost: float | None, *,
                failed: bool, fps: float) -> PollResult:
        req = compiled.request
        action = next(c.applied for c in compiled.condition_report.conditions if c.name == "prompt")
        s = _segment(req, self.route, self.span, receipt_action=action)
        size = (req.target_width, req.target_height)
        refs, frames, slots = [], [], []
        issues = ["provider_failed"] if failed else []
        valid_list = isinstance(values, list) and 0 < len(values) <= 64
        if not valid_list:
            issues.append("invalid_image_list")
        if type(fps) not in (int, float) or not 0 < fps <= sys.float_info.max:
            issues.append("invalid_fps")
        for value in values if valid_list else ():
            try:
                data = _image_bytes(value)
                im = _still(data, max_width=256, max_height=256)
            except (ImagePayloadError, TypeError):
                slots.append(None)
                issues.append("invalid_image")
                continue
            ref = _blob(self.root, data, im.source_format)
            refs.append(ref)
            slots.append(ref.model_dump())
            if (im.width, im.height) != size:
                issues.append("unexpected_canvas")
            with Image.open(BytesIO(im.data)) as opened:
                frames.append(opened.convert("RGBA"))
        if self.route == INTERPOLATE and len(refs) != s.stop - s.start - 2:
            issues.append("unexpected_intermediate_count")
        if issues:
            evidence = {"compiled_sha256": compiled.fingerprint(), "provider_job_id": job_id, "slots": slots,
                        "returned_count": len(values) if isinstance(values, list) else None, "issues": sorted(set(issues))}
            manifest = _publish(self.root, f"coip-partial/{compiled.fingerprint()}.json", json.dumps(evidence).encode())
            return self._save_poll(compiled, PollResult(job_id=job_id, status="failed",
                                   failure_evidence=FailureEvidence(files=(*refs, manifest), cost_usd=cost)))
        indices = tuple(range(len(refs)))
        if self.route == ANIMATE and len(refs) > s.stop - s.start:
            def anchor(ref: FileRef) -> Image.Image:
                with Image.open(BytesIO(ref.read_bytes(self.root))) as image:
                    return image.convert("RGBA")
            indices = select_effective_frames(frames, s.stop - s.start, start_context=anchor(s.first),
                                              end_context=anchor(s.last) if s.last else None).effective_indices
        return self._success(compiled, BackendResult(request_id=req.request_id, provider_job_id=job_id,
                             width=size[0], height=size[1], fps=fps, raw_frames=refs, effective_indices=indices,
                             condition_report=compiled.condition_report, cost_usd=cost))


@dataclass(frozen=True)
class PlaybackFrame:
    ref: FileRef
    origin: Literal["input_anchor", "generated"]
    request_id: str
    raw_index: int | None


def assemble_interpolation(root: Path, ledger: ExperimentLedger, request_ids: tuple[str, ...]) -> tuple[PlaybackFrame, ...]:
    """Build playback from completed receipts only. Adjacent spans overlap by one verified anchor."""
    playback = []
    previous = None
    for key in request_ids:
        compiled, result = ledger.request(key), ledger.result(key)
        match = re.fullmatch(r"pixellab-v1/interpolation-v2/(event|[0-9]+-[0-9]+)(/g3-[0-9a-f]{64})?",
                             compiled.backend_variant)
        if not match or compiled.condition_report.backend_name != "pixellab" or result is None:
            raise ValueError("a completed PixelLab interpolation request is required")
        span = None if match[1] == "event" else tuple(map(int, match[1].split("-")))
        req = compiled.request
        action = next(c.applied for c in compiled.condition_report.conditions if c.name == "prompt")
        s = _segment(req, INTERPOLATE, span, receipt_action=action)
        identity = (req.plan_sha256, req.arm, req.track, req.seed, result.width, result.height, result.fps, match[2])
        if previous is not None and previous != (identity, s.start, s.first.sha256):
            raise ValueError("segments must share the event, track, timing and boundary anchor")
        if len(result.raw_frames) != s.stop - s.start - 2:
            raise ValueError("incomplete original interpolation output")
        for ref in (s.first, *result.raw_frames, s.last):
            ref.verify(root)
        if not playback:
            playback.append(PlaybackFrame(s.first, "input_anchor", key, None))
        playback.extend(PlaybackFrame(ref, "generated", key, i) for i, ref in enumerate(result.raw_frames))
        playback.append(PlaybackFrame(s.last, "input_anchor", key, None))
        previous = (identity, s.stop - 1, s.last.sha256)
    if not playback:
        raise ValueError("expected at least one completed segment")
    return tuple(playback)
