"""COIP backend registry and shared, local provider receipt/artifact handling."""
from __future__ import annotations

import hashlib
from io import BytesIO
import json
import os
import re
import sys
import tempfile
from importlib import import_module
from pathlib import Path

import httpx
from PIL import Image

from ...jsonio import inside, sha256_file
from ...providers.base import (
    DEFAULT_MAX_IMAGE_BYTES, ImagePayloadError, NormalizedPNG, decode_base64_image, normalize_image_bytes,
)
from ..contracts import BackendRequest, BackendResult, CompiledRequest, ConditionReport, ConditionUse, FileRef
from ..ledger import ExperimentLedger, LedgerConflict, OriginalSubmission, Receipt
from .base import MotionBackend, PollResult, SubmissionRejected
from .fixture import FixtureBackend


_ADAPTERS = {
    "fixture": ("fixture", "FixtureBackend"),
    "pixellab": ("pixellab", "PixelLabBackend"),
    "tokenhub_image": ("tokenhub_image", "TokenHubImageBackend"),
    "tokenhub_video": ("tokenhub_video", "TokenHubVideoBackend"),
}


def load_backend(name: str, root: Path, **options) -> MotionBackend:
    if name not in _ADAPTERS:
        raise ValueError(f"unknown COIP animation backend: {name}")
    module, cls = _ADAPTERS[name]
    return getattr(import_module("." + module, __name__), cls)(root, **options)


def _endpoints(request: BackendRequest, start: int, stop: int) -> tuple[str, FileRef, str, FileRef | None]:
    """Look up only evidence visible to this arm and layer. stop is exclusive."""
    role = request.track + "_image"
    keys = {k.frame: getattr(k, role) for k in request.choreography.keyframe_specs} if request.choreography else {}
    first, name = keys.get(start), f"keyframe:{start}:{role}"
    if first is None and start == 0 and request.track != "merged":
        first, name = getattr(request, role), role
    if first is None:
        raise ValueError("a materialized start image for this track and span is required")
    return name, first, f"keyframe:{stop - 1}:{role}", keys.get(stop - 1)


def _compiled(backend: MotionBackend, request: BackendRequest, native: dict[str, str],
              approximated: dict[str, tuple[str, str]]) -> CompiledRequest:
    rows = []
    for name in request.condition_names():
        if name in native:
            row = ConditionUse(name=name, status="native", applied=native[name])
        elif name in approximated:
            applied, reason = approximated[name]
            row = ConditionUse(name=name, status="approximated", applied=applied, reason=reason)
        else:
            row = ConditionUse(name=name, status="dropped", reason="no wire field used for this operation")
        rows.append(row)
    return CompiledRequest(request=request, backend_variant=backend.variant,
                           condition_report=ConditionReport(backend_name=backend.capabilities().name, conditions=rows))


def _publish(root: Path, relative: str, data: bytes) -> FileRef:
    """Publish once, including under concurrent refreshes. Readers only see complete files."""
    target = inside(root, root / relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    if not target.exists():
        fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".part-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                if os.name == "nt":
                    os.rename(temporary, target)  # Windows rename is atomic and refuses replacement.
                else:
                    os.link(temporary, target)
            except FileExistsError:
                pass
        finally:
            Path(temporary).unlink(missing_ok=True)
    if sha256_file(target) != digest:
        raise LedgerConflict("an immutable provider artifact has different contents")
    return FileRef(path=relative, sha256=digest)


def _blob(root: Path, data: bytes, suffix: str) -> FileRef:
    return _publish(root, f"coip-media/{hashlib.sha256(data).hexdigest()}.{suffix}", data)


def _still(data: bytes, **limits) -> NormalizedPNG:
    image = normalize_image_bytes(data, **limits)
    with Image.open(BytesIO(data)) as source:
        if getattr(source, "n_frames", 1) != 1:
            raise ImagePayloadError("expected one still image")
    return image


def _upload_bytes(root: Path, ref: FileRef) -> tuple[bytes, str]:
    if inside(root, root / ref.path).stat().st_size > DEFAULT_MAX_IMAGE_BYTES:
        raise ImagePayloadError("reference exceeds the byte limit")
    data = ref.read_bytes(root)
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return data, "png"
    if data.startswith(b"\xff\xd8\xff"):
        return data, "jpeg"
    raise ImagePayloadError("expected a PNG or JPEG reference")


def _image_bytes(value: str | dict) -> bytes:
    """Reuse the bounded decoder, additionally binding any declared image type to its bytes."""
    encoded = value.get("base64") if isinstance(value, dict) else value
    if isinstance(value, dict) and value.get("type", "base64") != "base64":
        raise ImagePayloadError("unsupported image encoding")
    data, declared = decode_base64_image(value)
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        formats = ("png",)
    elif data.startswith(b"\xff\xd8\xff"):
        formats = ("jpeg", "jpg")
    else:
        raise ImagePayloadError("expected PNG or JPEG bytes")
    if declared and declared not in formats:
        raise ImagePayloadError("image format does not match its bytes")
    if encoded.lstrip().lower().startswith("data:"):
        media = encoded.strip().partition(",")[0].lower()
        if media not in {f"data:image/{fmt};base64" for fmt in formats}:
            raise ImagePayloadError("invalid image data URI type")
    return data


def _job_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,191}", value):
        raise ValueError("invalid provider job identity")
    return value


def _cost(body: dict) -> float | None:
    usage = body.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    value = body.get("cost_usd", usage.get("cost_usd", usage.get("usd")))
    return value if type(value) in (int, float) and 0 <= value <= sys.float_info.max else None


class _ResponseTooLarge(ValueError):
    pass


def _guard_transport(transport):
    import os
    if os.getenv("FORGE_COIP_OFFLINE") == "1" and not isinstance(transport, httpx.MockTransport):
        sys.audit("forge.transport", "live")
        raise PermissionError("live provider transport blocked in offline mode")


def _http(method: str, url: str, *, transport: httpx.BaseTransport | None, limit: int,
          key: str | None = None, payload: dict | None = None, timeout: float = 120) -> bytes:
    """One bounded exchange. CDN downloads use a fresh client without credentials or cookies."""
    _guard_transport(transport)
    headers = {"Accept-Encoding": "identity"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        with httpx.Client(transport=transport, timeout=timeout, trust_env=False, follow_redirects=False) as client:
            with client.stream(method, url, headers=headers, json=payload) as response:
                if method == "POST" and response.status_code in (400, 401, 403, 404, 405, 413, 415, 422, 429):
                    raise SubmissionRejected(f"provider declined submission ({response.status_code})")
                if not response.is_success:
                    raise ValueError(f"provider HTTP {response.status_code}")
                length = response.headers.get("content-length")
                if length is not None:
                    if not length.isascii() or not length.isdigit():
                        raise ValueError("invalid provider response length")
                    if len(length) > 20 or int(length) > limit:
                        raise _ResponseTooLarge("provider response exceeds the byte limit")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("expected the requested identity transfer encoding")
                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(data) + len(chunk) > limit:
                        raise _ResponseTooLarge("provider response exceeds the byte limit")
                    data.extend(chunk)
    except (httpx.HTTPError, httpx.InvalidURL):
        raise ValueError("provider transport interrupted") from None
    return bytes(data)


def _json_response(method: str, url: str, **options) -> dict:
    data = _http(method, url, **options)
    try:
        body = json.loads(data)
    except (UnicodeError, ValueError):
        raise ValueError("invalid provider JSON") from None
    if not isinstance(body, dict):
        raise ValueError("expected a provider response object")
    return body


class _RecordedBackend(MotionBackend):
    """Bind the original job to its frozen projection across restarts and M0 reconciliation."""

    def _ready(self) -> None:
        """Check local credentials or transport for a new submission only."""
        raise NotImplementedError

    def _inputs(self, request: BackendRequest) -> tuple[tuple[FileRef, ...], tuple[int, int] | None]:
        """References actually uploaded, and the required input grid when the provider has one."""
        raise NotImplementedError

    def submit(self, compiled: CompiledRequest, ledger: ExperimentLedger, *, authorized: bool = False) -> Receipt:
        self._check_backend(compiled)
        try:
            existing, _ = ledger.reserve(compiled, allow_new=False)
        except PermissionError:
            if authorized is not True:
                raise
        else:
            return existing
        if self.compile_request(compiled.request) != compiled:
            raise LedgerConflict("condition report differs from the conditions compiled for this operation")
        self._ready()
        try:
            refs, size = self._inputs(compiled.request)
            for ref in set(refs):
                data, _ = _upload_bytes(self.root, ref)
                width, height = size or (8192, 8192)
                image = _still(data, max_width=width, max_height=height, max_pixels=16_777_216)
                if size and (image.width, image.height) != size:
                    raise ImagePayloadError("reference must already be on the requested grid")
        except (OSError, ValueError, Image.DecompressionBombError):
            receipt, owner = ledger.reserve(compiled, allow_new=True, max_in_flight=self.max_in_flight)
            return ledger.failed(compiled.request.request_id, "invalid_input") if owner else receipt
        # M0 takes the exclusive paid reservation. The wire encoder reads the
        # same content-addressed bytes again, so a changed file cannot be sent.
        return super().submit(compiled, ledger, authorized=True)

    def _job_path(self, job_id: str) -> str:
        key = self.capabilities().name + "/" + _job_id(job_id)
        return f"coip-jobs/{hashlib.sha256(key.encode()).hexdigest()}.json"

    def _bind(self, compiled: CompiledRequest, job_id: str) -> None:
        _publish(self.root, self._job_path(job_id), compiled.canonical_json().encode())

    def _accept(self, compiled: CompiledRequest, job_id: str, cost: float | None = None) -> str:
        self._bind(compiled, job_id)
        digest = compiled.fingerprint()
        proof = OriginalSubmission(request_id=compiled.request.request_id, compiled_sha256=digest,
                                   backend_name=self.capabilities().name, provider_job_id=job_id)
        _publish(self.root, f"coip-acks/{digest}.json", proof.canonical_json().encode())
        self._record_quote(compiled, cost)
        return job_id

    def _record_quote(self, compiled: CompiledRequest, cost: float | None) -> None:
        if cost is not None:
            data = json.dumps({"cost_usd": float(cost)}).encode()
            relative = f"coip-usage/{compiled.fingerprint()}/{hashlib.sha256(data).hexdigest()}.json"
            _publish(self.root, relative, data)

    def _pending(self, compiled: CompiledRequest, job_id: str, reply: dict) -> PollResult:
        self._record_quote(compiled, _cost(reply))
        return PollResult(job_id=job_id, status="pending")

    def _job_cost(self, compiled: CompiledRequest, reply: dict) -> float | None:
        cost = _cost(reply)
        usage = reply.get("usage")
        # A terminal charge in generations supersedes provisional USD quotes from processing polls.
        if cost is not None or (isinstance(usage, dict) and usage.get("type") == "generations"):
            return cost
        folder = inside(self.root, self.root / "coip-usage" / compiled.fingerprint())
        quotes = {_cost(json.loads(inside(self.root, path).read_bytes())) for path in folder.glob("*.json")}
        # Repeated status updates are quotes for one job, never separate charges.
        return quotes.pop() if len(quotes) == 1 else None

    def submission_proof(self, compiled: CompiledRequest) -> FileRef:
        """For ledger.reconcile after a crash between a durable acknowledgement and ledger.submitted."""
        return FileRef.capture(self.root, Path("coip-acks") / (compiled.fingerprint() + ".json"))

    def _bound(self, job_id: str) -> CompiledRequest:
        file = inside(self.root, self.root / self._job_path(job_id))
        compiled = CompiledRequest.model_validate_json(file.read_bytes())
        self._check_backend(compiled)
        return compiled

    def refresh(self, compiled: CompiledRequest, ledger: ExperimentLedger) -> Receipt:
        self._check_backend(compiled)
        receipt, _ = ledger.reserve(compiled, allow_new=False)
        if receipt.state == "submitted":
            # An external original receipt can recover a lost POST response.
            self._bind(compiled, receipt.job_id)
            return super().refresh(compiled, ledger)
        return receipt

    def _save_poll(self, compiled: CompiledRequest, poll: PollResult) -> PollResult:
        _publish(self.root, f"coip-polls/{compiled.fingerprint()}.json", poll.canonical_json().encode())
        return poll

    def _saved_poll(self, compiled: CompiledRequest, job_id: str) -> PollResult | None:
        path = inside(self.root, self.root / "coip-polls" / (compiled.fingerprint() + ".json"))
        if not path.exists():
            return None
        poll = PollResult.model_validate_json(path.read_bytes())
        if poll.job_id != job_id:
            raise LedgerConflict("saved poll refers to another job")
        return poll

    def _success(self, compiled: CompiledRequest, result: BackendResult) -> PollResult:
        manifest = _publish(self.root, f"coip-results/{compiled.fingerprint()}.json", result.canonical_json().encode())
        return self._save_poll(compiled, PollResult(job_id=result.provider_job_id, status="succeeded", raw_output=manifest))

    def normalize_output(self, raw: PollResult, compiled: CompiledRequest) -> BackendResult:
        if (raw.status != "succeeded" or raw.raw_output.path != f"coip-results/{compiled.fingerprint()}.json"
                or self._bound(raw.job_id) != compiled):
            raise LedgerConflict("output does not belong to the original compiled request")
        result = BackendResult.model_validate_json(raw.raw_output.read_bytes(self.root))
        if (result.provider_job_id != raw.job_id or result.request_id != compiled.request.request_id
                or result.condition_report != compiled.condition_report):
            raise LedgerConflict("provider result identity mismatch")
        return result


__all__ = ["FixtureBackend", "MotionBackend", "load_backend"]
