"""Mock-only asynchronous video adapter for M1, plus local lossless frame extraction."""
from __future__ import annotations

import base64
import binascii
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile

import httpx
from PIL import Image

from ...jsonio import inside
from ..contracts import (BackendCapabilities, BackendRequest, BackendResult, CompiledRequest,
                         Contract, FailureEvidence, FileRef, Rate, Size)
from ..ledger import LedgerConflict
from . import _RecordedBackend, _blob, _compiled, _cost, _endpoints, _http, _job_id, _json_response, _publish
from .base import PollResult
from .tokenhub_image import _encoded_image, _media_url


_MOCK_JOBS = "https://coip-video.invalid/jobs"
_MAX_BYTES = 96 << 20
_MAX_PIXELS = 16_777_216
_TOTAL_PIXELS = 128_000_000


class VideoFrames(Contract):
    source: FileRef
    width: Size
    height: Size
    fps: Rate  # stream rate; pts_seconds retains individual presentation times
    frames: tuple[FileRef, ...]
    pts_seconds: tuple[float, ...]


class _Clip(Contract):
    source: FileRef
    cost_usd: float | None


def _run(args: list[str], folder: Path) -> bytes:
    try:
        result = subprocess.run(args, cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, timeout=90,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("local ffmpeg/ffprobe unavailable or timed out") from exc
    if result.returncode:
        raise ValueError("local video decoder rejected the clip")
    return result.stdout


def extract_video_frames(root: Path, source: FileRef, *, max_frames: int = 600,
                         ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> VideoFrames:
    """Extract native presentation-order frames to verified PNGs without scaling or fps conversion."""
    if type(max_frames) is not int or max_frames < 1:
        raise ValueError("max_frames must be positive")
    if inside(root, root / source.path).stat().st_size > _MAX_BYTES:
        raise ValueError("clip exceeds the byte limit")
    data = source.read_bytes(root)
    if len(data) > _MAX_BYTES:
        raise ValueError("clip exceeds the byte limit")
    if data[4:8] == b"ftyp":
        demux = ["-f", "mov", "-enable_drefs", "0"]
    elif data.startswith(b"\x1a\x45\xdf\xa3"):
        demux = ["-f", "matroska"]
    else:
        raise ValueError("expected a self-contained MP4, MOV, WebM or Matroska clip")
    with tempfile.TemporaryDirectory(dir=root, prefix=".frames-") as tmp:
        folder = Path(tmp)
        (folder / "clip").write_bytes(data)  # decode precisely the bytes verified by FileRef
        input_args = ["-protocol_whitelist", "file", *demux, "-max_pixels", str(_MAX_PIXELS), "-i", "clip"]
        probe = [ffprobe, "-v", "error", "-select_streams", "v:0", "-of", "json"]
        metadata = json.loads(_run([*probe, "-show_entries", "stream=width,height,avg_frame_rate,r_frame_rate",
                                    *input_args], folder))
        if not metadata.get("streams"):
            raise ValueError("clip has no video stream")
        stream = metadata["streams"][0]
        width, height = stream["width"], stream["height"]
        if min(width, height) < 1 or width * height > _MAX_PIXELS:
            raise ValueError("video canvas exceeds decode limits")
        limit = min(max_frames, _TOTAL_PIXELS // (width * height))
        _run([ffmpeg, "-nostdin", "-v", "error", "-noautorotate", *input_args, "-map", "0:v:0", "-an", "-sn",
              "-dn", "-noautoscale", "-fps_mode", "passthrough", "-frames:v", str(limit + 1), "-threads", "1",
              "-c:v", "png", "-pix_fmt", "rgba", "%08d.png"], folder)
        files = sorted(folder.glob("*.png"))
        if not 0 < len(files) <= limit:
            raise ValueError("empty video or frame/pixel budget exceeded")
        timing = json.loads(_run([*probe, "-show_frames", "-show_entries", "frame=width,height,best_effort_timestamp_time",
                                  *input_args], folder))
        try:
            times = tuple(float(f["best_effort_timestamp_time"]) for f in timing["frames"])
            rate = stream["avg_frame_rate"]
            fps = float(Fraction(stream["r_frame_rate"] if rate in ("0/0", "0") else rate))
        except (ValueError, KeyError, ZeroDivisionError):
            raise ValueError("unusable video timestamps or frame rate") from None
        if (fps <= 0 or len(times) != len(files) or not all(map(math.isfinite, times))
                or any(right <= left for left, right in zip(times, times[1:]))):
            raise ValueError("video timing does not describe the extracted sequence")
        if any((f["width"], f["height"]) != (width, height) for f in timing["frames"]):
            raise ValueError("source canvas changed within the clip")
        frames = []
        for file in files:
            with Image.open(file) as image:
                if image.size != (width, height) or image.mode != "RGBA":
                    raise ValueError("decoded canvas changed within the clip")
                image.verify()
            frames.append(_blob(root, file.read_bytes(), "png"))
    return VideoFrames(source=source, width=width, height=height, fps=fps, frames=frames, pts_seconds=times)


class TokenHubVideoBackend(_RecordedBackend):
    """Only an injected in-memory transport can execute this provisional wire profile."""
    def __init__(self, root: Path, *, transport: httpx.MockTransport | None = None,
                 download_hosts: tuple[str, ...] = ()):
        super().__init__(root)
        if transport is not None and not isinstance(transport, httpx.MockTransport):
            raise ValueError("Track C video requires an in-memory MockTransport")
        self.transport = transport
        self.download_hosts = tuple(host.lower() for host in download_hosts)

    @property
    def variant(self) -> str:
        return "tokenhub-video/mock-wire-v1"

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(name="tokenhub_video", supports_start_end_frames=True,
                                   outputs_transparent_alpha=False, billable=True)

    def compile_request(self, request: BackendRequest) -> CompiledRequest:
        start_name, start, end_name, end = _endpoints(request, 0, request.target_frames)
        native = {"prompt": request.prompt, "canvas": f"{request.target_width}x{request.target_height}",
                  "frames": str(request.target_frames), "fps": str(request.fps), start_name: start.sha256}
        if end:
            native[end_name] = end.sha256
        if request.seed is not None:
            native["seed"] = str(request.seed)
        approx = {"phases": (request.prompt, "phase instructions in the mock prompt")} if request.choreography else {}
        return _compiled(self, request, native, approx)

    def _ready(self) -> None:
        if self.transport is None:
            raise NotImplementedError("live TokenHub video submission is scheduled for Track F")

    def _inputs(self, request: BackendRequest) -> tuple[tuple[FileRef, ...], None]:
        _, first, _, last = _endpoints(request, 0, request.target_frames)
        refs = (first,) if last is None else (first, last)
        return refs, None

    def _submit(self, compiled: CompiledRequest) -> str:
        if self.transport is None:
            raise NotImplementedError("no mock video transport")
        req = compiled.request
        _, first, _, last = _endpoints(req, 0, req.target_frames)
        body = {"prompt": req.prompt, "first_frame": _encoded_image(self.root, first),
                "width": req.target_width, "height": req.target_height, "frames": req.target_frames, "fps": req.fps}
        if last:
            body["last_frame"] = _encoded_image(self.root, last)
        if req.seed is not None:
            body["seed"] = req.seed
        reply = _json_response("POST", _MOCK_JOBS, transport=self.transport, limit=1 << 20, payload=body)
        return self._accept(compiled, _job_id(reply.get("job_id")), _cost(reply))

    def poll(self, job_id: str) -> PollResult:
        compiled = self._bound(job_id)
        saved = self._saved_poll(compiled, job_id)
        if saved:
            return saved
        digest = compiled.fingerprint()
        relative = f"coip-clips/{digest}.json"
        path = inside(self.root, self.root / relative)
        if path.exists():
            clip = _Clip.model_validate_json(path.read_bytes())
        else:
            if self.transport is None:
                raise NotImplementedError("live TokenHub video polling is scheduled for Track F")
            reply = _json_response("GET", _MOCK_JOBS + "/" + _job_id(job_id), transport=self.transport,
                                   limit=(_MAX_BYTES * 4 // 3 + 65536))
            if reply.get("job_id") != job_id:
                raise LedgerConflict("video poll returned a different job")
            status = reply.get("status")
            if status == "pending":
                return self._pending(compiled, job_id, reply)
            cost = self._job_cost(compiled, reply)
            if status == "failed":
                return self._save_poll(compiled, PollResult(job_id=job_id, status="failed",
                                       failure_evidence=FailureEvidence(cost_usd=cost)))
            if status != "succeeded":
                raise ValueError("unrecognized mock video status")
            url, encoded = reply.get("url"), reply.get("video_b64")
            try:
                if (url is None) == (encoded is None):
                    raise ValueError("expected one video locator")
                if url is not None:
                    url = _media_url(url, self.download_hosts)
                else:
                    data = base64.b64decode(encoded, validate=True)
                    if len(data) > _MAX_BYTES:
                        raise ValueError("video exceeds the byte limit")
            except (ValueError, TypeError, binascii.Error):
                return self._save_poll(compiled, PollResult(job_id=job_id, status="failed",
                                       failure_evidence=FailureEvidence(cost_usd=cost)))
            if url is not None:
                data = _http("GET", url, transport=self.transport, limit=_MAX_BYTES)
            clip = _Clip(source=_blob(self.root, data, "video"), cost_usd=cost)
            _publish(self.root, relative, clip.canonical_json().encode())
        try:
            batch = extract_video_frames(self.root, clip.source)
        except ValueError:
            return self._save_poll(compiled, PollResult(job_id=job_id, status="failed",
                                   failure_evidence=FailureEvidence(files=(clip.source,), cost_usd=clip.cost_usd)))
        _publish(self.root, f"coip-video/{digest}.json", batch.canonical_json().encode())
        return self._success(compiled, BackendResult(request_id=compiled.request.request_id, provider_job_id=job_id,
                             width=batch.width, height=batch.height, fps=batch.fps, raw_frames=batch.frames,
                             effective_indices=tuple(range(len(batch.frames))), condition_report=compiled.condition_report,
                             cost_usd=clip.cost_usd))

    def video_manifest(self, compiled: CompiledRequest) -> FileRef:
        return FileRef.capture(self.root, Path("coip-video") / (compiled.fingerprint() + ".json"))
