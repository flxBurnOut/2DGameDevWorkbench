"""A single, independently receipted multi-reference keyframe edit on TokenHub."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
from typing import Literal
from urllib.parse import urlsplit

import httpx
from PIL import Image

from ...credential_store import CredentialStore
from ...jsonio import inside
from ...providers.base import DEFAULT_MAX_IMAGE_BYTES, ImagePayloadError
from ..contracts import BackendCapabilities, BackendRequest, BackendResult, CompiledRequest, FailureEvidence, FileRef
from ..prompt_compiler import MotionProgram, phase_cue
from . import (
    _RecordedBackend, _ResponseTooLarge, _blob, _compiled, _cost, _http, _image_bytes,
    _job_id, _publish, _still, _upload_bytes,
)
from .base import PollResult


ImageModel = Literal["seedream-image-v5.5", "hidream-image-o1-1.5-edit"]
_SEEDREAM = "seedream-image-v5.5"
_ENDPOINTS = {
    _SEEDREAM: "https://tokenhub.tencentmaas.com/v1/wand/si-image/generation",
    "hidream-image-o1-1.5-edit": "https://tokenhub.tencentmaas.com/v1/wand/hidream-image/images/edits",
}
_SEEDREAM_OPTIONS = {"size": "2K", "output_format": "png", "background": "transparent",
                     "response_format": "b64_json"}
_SEEDREAM_BODY_LIMIT = 20 * 1024 * 1024
_IMAGE_LIMITS = dict(max_width=8192, max_height=8192, max_pixels=16_777_216)
_PHASE_HEADER = re.compile(r"\n\[([0-9]+),([0-9]+)\) ")


def _text_only_keyframe(prompt: str, frame: int, total: int) -> str:
    """Select from for_track's trailing text schedule without access to choreography or the other image."""
    end, stop = total, len(prompt)
    current = ""
    for header in reversed(list(_PHASE_HEADER.finditer(prompt))):
        start, until = map(int, header.groups())
        if until != end or start >= until:
            continue
        if start <= frame < end:
            current = prompt[header.start() + 1:stop]
        if start == 0:
            # Walk back only to the start of the tiled schedule. Earlier lines belong to the user.
            return prompt[:header.start()] + "\n" + current
        end, stop = start, header.start()
    return prompt  # A standalone instruction has no complete projected schedule.


def _coords(values: tuple[int | float, ...]) -> str:
    return "(" + ",".join(str(v).removesuffix(".0") for v in values) + ")"


def _media_host(value: str) -> str:
    if not isinstance(value, str) or len(value) > 8192 or "\\" in value or any(ord(c) <= 32 for c in value):
        raise ValueError("invalid media locator")
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        allowed = (url.scheme == "https" and url.port in (None, 443) and url.username is None
                   and url.password is None and not url.fragment
                   and re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", host)
                   and not host.endswith((".localhost", ".local", ".internal")))
    except ValueError:
        allowed = False
    if not allowed:
        raise ValueError("untrusted media origin")
    return host


def _media_url(value: str, hosts: tuple[str, ...]) -> str:
    """Check the exact trusted origin on each GET; never send API credentials to it."""
    if _media_host(value) not in hosts:
        raise PermissionError("media download requires an explicitly trusted hostname")
    return value


def _encoded_image(root: Path, ref: FileRef) -> str:
    data, fmt = _upload_bytes(root, ref)
    return f"data:image/{fmt};base64," + base64.b64encode(data).decode("ascii")


def _one_image(body: dict) -> tuple[str, str]:
    items = body.get("data", body.get("images"))
    if isinstance(items, dict):
        items = items.get("images")
    if not isinstance(items, list) or len(items) != 1:
        raise ValueError("expected exactly one image in the original response")
    item = items[0]
    if isinstance(item, str):
        return ("url" if "://" in item else "base64"), item
    if isinstance(item, dict):
        options = [(kind, item[key]) for kind, key in (("base64", "b64_json"), ("base64", "base64"), ("url", "url"))
                   if isinstance(item.get(key), str) and item[key]]
        if len(options) == 1:
            return options[0]
    raise ValueError("missing or ambiguous image payload")


class TokenHubImageBackend(_RecordedBackend):
    def __init__(self, root: Path, *, frame_index: int = 0, api_key: str | None = None,
                 model: ImageModel = _SEEDREAM,
                 download_hosts: tuple[str, ...] = (), transport: httpx.BaseTransport | None = None,
                 motion_program: MotionProgram | None = None):
        super().__init__(root)
        if model not in _ENDPOINTS:
            raise ValueError("unsupported TokenHub keyframe model")
        self.model = model
        if type(frame_index) is not int or frame_index < 0:
            raise ValueError("frame_index must be a nonnegative integer")
        self.frame_index = frame_index
        self.motion_program = motion_program
        self._api_key, self.transport = api_key, transport
        self.download_hosts = tuple(host.lower() for host in download_hosts)

    @property
    def variant(self) -> str:
        version = "v2" if self.model == _SEEDREAM else "v1"
        variant = f"tokenhub-wand-{version}/{self.model}/frame-{self.frame_index}"
        return f"{variant}/g3-{self.motion_program.fingerprint()}" if self.motion_program is not None else variant

    def capabilities(self) -> BackendCapabilities:
        seedream = self.model == _SEEDREAM
        return BackendCapabilities(name="tokenhub_image", max_frames=1, supports_start_end_frames=False,
                                   outputs_transparent_alpha=seedream, prompt_char_limit=600 if seedream else 5000,
                                   billable=True)

    def _phase_edit(self, req: BackendRequest):
        frame = self.frame_index
        cue = phase_cue(req,self.motion_program,frame,frame+1)
        # Prefer a composed anchor to duplicating its subjects. Never read a future frame.
        roles = ("actor","prop","merged") if req.track == "merged" else (req.track,)
        latest = {}
        for role in roles:
            field = role+"_image"
            ref = getattr(req,field,None)
            if ref is not None:
                latest[role] = (-1,field,ref)
            for k in req.choreography.keyframe_specs:
                anchor = getattr(k,field)
                if k.frame <= frame and anchor is not None:
                    latest[role] = (k.frame,f"keyframe:{k.frame}:{field}",anchor)
        if "merged" in latest:
            if latest["merged"][0] >= max(latest[r][0] for r in ("actor","prop")):
                latest = {"merged":latest["merged"]}
            else:
                del latest["merged"]
        refs = {name:ref for _,name,ref in latest.values()}
        layer = {"merged":"both subjects together","actor":"only the actor","prop":"only the object"}[req.track]
        still = f"Draw one still of {layer}."
        labels = " Actor reference first, object reference second." if len(refs) == 2 else ""
        return f"{cue.text} {still}{labels}", refs, {**cue.expressed,"frames":still}

    def _instructions(self, req: BackendRequest):
        if self.frame_index >= req.target_frames:
            raise ValueError("keyframe lies outside the event")
        if self.motion_program is not None:
            return self._phase_edit(req)
        refs = {name: getattr(req, name) for name in ("actor_image", "prop_image") if getattr(req, name)}
        compact = self.model == _SEEDREAM
        brief = req.prompt
        if compact:
            if req.arm == "text_only":
                brief = _text_only_keyframe(brief, self.frame_index, req.target_frames)
            layer = {"actor": "actor only", "prop": "object only", "merged": "actor and object"}[req.track]
            details = {"canvas": f"Grid {req.target_width}x{req.target_height}px",
                       "frames": f"Frame {self.frame_index}/{req.target_frames}, draw {layer}"}
        else:
            details = {"canvas": f"Stage grid {req.target_width}x{req.target_height}",
                       "frames": f"Draw one {req.track} keyframe at frame {self.frame_index} of {req.target_frames}"}
        c = req.choreography
        if c:
            phase = next(p for p in c.phases if p.start_frame <= self.frame_index < p.end_frame)
            if compact:
                # Remove only the exact suffix added by for_track; preserve even a multiline event brief.
                timeline = {p.phase_id: f"[{p.start_frame},{p.end_frame}) {p.label}: {p.actor_motion} / {p.prop_motion}"
                            for p in c.phases}
                brief = brief.removesuffix("\n" + "\n".join(timeline.values()))
                details["phases"] = timeline[phase.phase_id]
                details["stage"] = (f"xywh actor{_coords(c.stage.actor_rect)} object{_coords(c.stage.prop_rect)} "
                                    f"ground={c.stage.ground_y}")
                release = "held at end" if c.release_frame is None else str(c.release_frame)
                contact = "on" if phase.contact_active else "off"
                details["contact_window"] = f"Contact {contact}; first={c.contact_frame} release={release}"
            else:
                details["stage"] = f"Actor rect {c.stage.actor_rect}, object rect {c.stage.prop_rect}, ground y={c.stage.ground_y}"
                details["contact_window"] = f"Contact starts {c.contact_frame}; release {c.release_frame}"
                details["phases"] = f"Current phase {phase.label}: actor {phase.actor_motion}, object {phase.prop_motion}"
            for name in ("actor_effector", "prop_target", "prop_pivot"):
                part = getattr(c, name)
                if part:
                    if compact:
                        details[name] = f"{name}={part.name}{_coords(part.xy)} {part.source}"
                    else:
                        details[name] = f"{name}: {part.name} at {part.xy} ({part.source})"
            for k in c.keyframe_specs:
                if k.frame == self.frame_index:
                    for field in ("actor_image", "prop_image", "merged_image", "actor_xy", "prop_xy"):
                        value = getattr(k, field)
                        if value is not None:
                            name = f"keyframe:{k.frame}:{field}"
                            if isinstance(value, FileRef):
                                refs[name] = value
                            else:
                                details[name] = (f"{field}={_coords(value)}" if compact
                                                 else f"{field} at frame {k.frame}: {value}")
        labels = [f"Ref{i}={name}" if compact else f"Reference {i}: {name}" for i, name in enumerate(refs, 1)]
        prompt = "\n".join([brief, *details.values(), *labels])
        return prompt, refs, details

    def compile_request(self, request: BackendRequest) -> CompiledRequest:
        prompt, refs, details = self._instructions(request)
        if self.model == _SEEDREAM and len(prompt) > 600:
            raise ValueError(f"Seedream keyframe prompt is {len(prompt)} characters (limit 600); shorten the event or phase descriptions")
        native = {name: f"reference {i}: {ref.sha256}" for i, (name, ref) in enumerate(refs.items(), 1)}
        approx = {name: (value, "expressed in still-image edit text") for name, value in details.items()}
        approx["prompt"] = (prompt, "registered instruction plus frame, layer and reference roles")
        if self.model == _SEEDREAM and "phases" in details:
            approx["phases"] = (details["phases"], "only the phase at the requested frame is expressed in text")
        return _compiled(self, request, native, approx)

    def _key(self) -> str:
        key = self._api_key if self._api_key is not None else os.environ.get("TOKENHUB_API_KEY", "").strip()
        if self._api_key is None and not key:
            from ...settings import HarnessSettings
            key = CredentialStore(HarnessSettings.load().config_dir).get("motion_hunyuan_api_key")
        if not key:
            raise ValueError("TokenHub credential is required")
        return key

    def _ready(self) -> None:
        self._key()

    def _payload(self, prompt: str, images: list[str]) -> dict:
        payload = {"model": self.model, "prompt": prompt, "images": images}
        if self.model == _SEEDREAM:
            payload.update(_SEEDREAM_OPTIONS)
        return payload

    def _inputs(self, request: BackendRequest) -> tuple[tuple[FileRef, ...], None]:
        prompt, refs, _ = self._instructions(request)
        seedream = self.model == _SEEDREAM
        if not 1 <= len(refs) <= (10 if seedream else 6) or (not seedream and len(prompt) > 5000):
            raise ImagePayloadError("unsupported number of references or prompt length")
        # Count the exact compact JSON body, including repeated references and base64 expansion.
        envelope = json.dumps(self._payload(prompt, [""] * len(refs)), ensure_ascii=False, separators=(",", ":"))
        wire_bytes = len(envelope.encode("utf-8"))
        for ref in refs.values():
            path = inside(self.root, self.root / ref.path)
            with Image.open(path) as image:
                w, h = image.size
                fmt = image.format.lower()
            if seedream:
                if min(w, h) <= 14 or max(w, h) > 16 * min(w, h):
                    raise ImagePayloadError("Seedream reference dimensions are outside the input limits")
                wire_bytes += len(f"data:image/{fmt};base64,") + 4 * ((path.stat().st_size + 2) // 3)
            elif not (16384 < w * h < 16777216 and max(w, h) < 4 * min(w, h)):
                raise ImagePayloadError("HiDream reference dimensions are outside the input limits")
        if seedream and wire_bytes > _SEEDREAM_BODY_LIMIT:
            raise ImagePayloadError("Seedream request body exceeds 20 MiB")
        return tuple(refs.values()), None

    def _submit(self, compiled: CompiledRequest) -> str:
        prompt, refs, _ = self._instructions(compiled.request)
        images = [_encoded_image(self.root, ref) for ref in refs.values()]
        data = _http("POST", _ENDPOINTS[self.model], transport=self.transport, key=self._key(), limit=32 << 20,
                     timeout=300, payload=self._payload(prompt, images))
        # The synchronous API does not necessarily issue a pollable job ID.
        # A local receipt is created only after the actual response arrives.
        digest = compiled.fingerprint()
        job_id = "inline-" + digest
        if data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
            self._finish_image(compiled, job_id, data, None)
        else:
            body = json.loads(data)
            if not isinstance(body, dict):
                raise ValueError("missing original image response")
            if body.get("request_id") is not None:
                job_id = _job_id(body["request_id"])
            cost = _cost(body)
            try:
                kind, value = _one_image(body)
            except ValueError:
                if job_id == "inline-" + digest:
                    raise
                self._failed_image(compiled, job_id, cost)
                return self._accept(compiled, job_id)
            if kind == "url":
                try:
                    _media_host(value)
                except ValueError:
                    self._failed_image(compiled, job_id, cost)
                else:
                    # Persist the original acknowledgement even if a CDN allowlist
                    # still needs configuring. No GET occurs during submission.
                    self._locator(compiled).set("media_url", value)
                    _publish(self.root, f"coip-links/{digest}/pending.json", json.dumps({"cost_usd": cost}).encode())
            else:
                try:
                    decoded = _image_bytes(value)
                except ImagePayloadError:
                    self._failed_image(compiled, job_id, cost)
                else:
                    self._finish_image(compiled, job_id, decoded, cost)
        return self._accept(compiled, job_id)

    def _locator(self, compiled: CompiledRequest) -> CredentialStore:
        folder = inside(self.root, self.root / "coip-links" / compiled.fingerprint())
        return CredentialStore(folder)

    def _failed_image(self, compiled: CompiledRequest, job_id: str, cost: float | None) -> PollResult:
        return self._save_poll(compiled, PollResult(job_id=job_id, status="failed",
                               failure_evidence=FailureEvidence(cost_usd=cost)))

    def _finish_image(self, compiled: CompiledRequest, job_id: str, data: bytes, cost: float | None) -> PollResult:
        try:
            im = _still(data, **_IMAGE_LIMITS)
        except ImagePayloadError:
            return self._failed_image(compiled, job_id, cost)
        ref = _blob(self.root, data, im.source_format)
        return self._success(compiled, BackendResult(request_id=compiled.request.request_id,
                             provider_job_id=job_id, width=im.width, height=im.height, fps=compiled.request.fps,
                             raw_frames=(ref,), effective_indices=(0,), condition_report=compiled.condition_report,
                             cost_usd=cost))

    def poll(self, job_id: str) -> PollResult:
        compiled = self._bound(job_id)
        saved = self._saved_poll(compiled, job_id)
        if saved:
            return saved
        store = self._locator(compiled)
        url = store.get("media_url")
        if url is None:
            saved = self._saved_poll(compiled, job_id)
            if saved:
                return saved
            raise ValueError("original synchronous image or download receipt is unavailable")
        cost = json.loads((store.config_dir / "pending.json").read_bytes())["cost_usd"]
        try:
            data = _http("GET", _media_url(url, self.download_hosts), transport=self.transport, limit=DEFAULT_MAX_IMAGE_BYTES)
        except _ResponseTooLarge:
            poll = self._failed_image(compiled, job_id, cost)
        else:
            poll = self._finish_image(compiled, job_id, data, cost)
        store.set("media_url", None)
        return poll
