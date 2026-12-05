"""A single, independently receipted multi-reference keyframe edit on TokenHub."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import httpx

from ...credential_store import CredentialStore
from ...jsonio import inside
from ...providers.base import DEFAULT_MAX_IMAGE_BYTES, ImagePayloadError
from ..contracts import BackendCapabilities, BackendRequest, BackendResult, CompiledRequest, FailureEvidence, FileRef
from . import (
    _RecordedBackend, _ResponseTooLarge, _blob, _compiled, _cost, _http, _image_bytes,
    _job_id, _publish, _still, _upload_bytes,
)
from .base import PollResult


_MODEL = "hidream-image-o1-1.5-edit"
_ENDPOINT = "https://tokenhub.tencentmaas.com/v1/wand/hidream/generation"
_IMAGE_LIMITS = dict(max_width=8192, max_height=8192, max_pixels=16_777_216)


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
                 download_hosts: tuple[str, ...] = (), transport: httpx.BaseTransport | None = None):
        super().__init__(root)
        if type(frame_index) is not int or frame_index < 0:
            raise ValueError("frame_index must be a nonnegative integer")
        self.frame_index = frame_index
        self._api_key, self.transport = api_key, transport
        self.download_hosts = tuple(host.lower() for host in download_hosts)

    @property
    def variant(self) -> str:
        return f"tokenhub-wand-v1/{_MODEL}/frame-{self.frame_index}"

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(name="tokenhub_image", max_frames=1, supports_start_end_frames=False,
                                   outputs_transparent_alpha=False, billable=True)

    def _instructions(self, req: BackendRequest):
        if self.frame_index >= req.target_frames:
            raise ValueError("keyframe lies outside the event")
        refs = {name: getattr(req, name) for name in ("actor_image", "prop_image") if getattr(req, name)}
        details = {"canvas": f"Stage grid {req.target_width}x{req.target_height}",
                   "frames": f"Draw one {req.track} keyframe at frame {self.frame_index} of {req.target_frames}"}
        c = req.choreography
        if c:
            details["stage"] = f"Actor rect {c.stage.actor_rect}, object rect {c.stage.prop_rect}, ground y={c.stage.ground_y}"
            details["contact_window"] = f"Contact starts {c.contact_frame}; release {c.release_frame}"
            phase = next(p for p in c.phases if p.start_frame <= self.frame_index < p.end_frame)
            details["phases"] = f"Current phase {phase.label}: actor {phase.actor_motion}, object {phase.prop_motion}"
            for name in ("actor_effector", "prop_target", "prop_pivot"):
                part = getattr(c, name)
                if part:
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
                                details[name] = f"{field} at frame {k.frame}: {value}"
        prompt = "\n".join([req.prompt, *details.values(),
                            *(f"Reference {i}: {name}" for i, name in enumerate(refs, 1))])
        return prompt, refs, details

    def compile_request(self, request: BackendRequest) -> CompiledRequest:
        prompt, refs, details = self._instructions(request)
        native = {name: f"reference {i}: {ref.sha256}" for i, (name, ref) in enumerate(refs.items(), 1)}
        approx = {name: (value, "expressed in still-image edit text") for name, value in details.items()}
        approx["prompt"] = (prompt, "registered instruction plus frame, layer and reference roles")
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

    def _inputs(self, request: BackendRequest) -> tuple[tuple[FileRef, ...], None]:
        _, refs, _ = self._instructions(request)
        return tuple(refs.values()), None

    def _submit(self, compiled: CompiledRequest) -> str:
        prompt, refs, _ = self._instructions(compiled.request)
        images = [_encoded_image(self.root, ref) for ref in refs.values()]
        data = _http("POST", _ENDPOINT, transport=self.transport, key=self._key(), limit=32 << 20,
                     payload={"model": _MODEL, "prompt": prompt, "images": images})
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
