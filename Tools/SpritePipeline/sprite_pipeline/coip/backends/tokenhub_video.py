"""TokenHub async video, native decoding and separately registered sprite playback."""
from __future__ import annotations

import base64
import binascii
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
import hashlib
from io import BytesIO
from itertools import product
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Literal
from uuid import uuid4

import httpx
from PIL import Image, ImageChops, ImageDraw, ImageOps
from pixel_prop.quantize import oklab, palette_search
from pixel_prop.recipe import color

from ...jsonio import inside
from ...credential_store import CredentialStore
from ..contracts import (BackendCapabilities, BackendRequest, BackendResult, CompiledRequest,
                         Contract, FailureEvidence, FileRef, Rate, Size)
from ..ledger import LedgerConflict
from ..pixelize import pixelize_frames
from ..prompt_compiler import MotionProgram, phase_cue
from ..sam_bridge import _binary
from . import (_RecordedBackend, _ResponseTooLarge, _blob, _compiled, _cost, _endpoints, _http,
               _job_id, _json_response, _publish, _upload_bytes)
from .base import PollResult, SubmissionRejected
from .tokenhub_image import _encoded_image, _media_url


_MOCK_JOBS = "https://coip-video.invalid/jobs"
_MAX_BYTES = 96 << 20
_MAX_PIXELS = 16_777_216
_TOTAL_PIXELS = 128_000_000
VIDU = "vidu-video-q3-turbo"
_VIDU_API = "https://tokenhub.tencentmaas.com/v1/wand/vidu"
VideoModel = Literal["vidu-video-q3-turbo"]
RGB = tuple[int, int, int]
Palette = Literal["source"] | tuple[str, ...] | None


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


# The same linear-sRGB -> LMS and cube-root LMS -> OKLab matrices as pixel_prop.quantize.oklab.
# LMS is monotone in all three sRGB coordinates. Its corner extrema therefore bound a whole
# RGB cell, including when an OKLab output coefficient is negative.
_LMS = ((.4122214708,.5363325363,.0514459929), (.2119034982,.6806995451,.1073969566),
        (.0883024619,.2817188376,.6299787005))
_LAB = ((.2104542553,.793617785,-.0040720468), (1.9779984951,-2.428592205,.4505937099),
        (.0259040371,.7827717662,-.808675766))
_LINEAR = tuple(v/255/12.92 if v/255 <= .04045 else ((v/255+.055)/1.055)**2.4 for v in range(256))


@lru_cache(maxsize=16)
def _contrast_key(palette: tuple[RGB, ...]) -> RGB:
    """Maximize nearest-swatch OKLab distance over the entire byte sRGB cube, with deterministic ties."""
    if not palette:
        raise ValueError("no visible colours in the supplied reference images")
    labs = [oklab(rgb) for rgb in palette]
    nearest = palette_search(labs)
    def sample(rgb):
        lab = oklab(rgb)
        witness = labs[nearest(lab)]
        return math.dist(lab, witness), witness
    best, winner = max((sample(rgb)[0], rgb) for rgb in product((0,64,128,192,255), repeat=3))

    @lru_cache(maxsize=8192)
    def lms(rgb):
        linear = tuple(_LINEAR[v] for v in rgb)
        return tuple(sum(a*b for a,b in zip(row,linear))**(1/3) for row in _LMS)

    def search(lo, hi):
        nonlocal best, winner
        mid = tuple((a+b)//2 for a,b in zip(lo,hi))
        distance, witness = sample(mid)
        if (distance, mid) > (best, winner):
            best, winner = distance, mid
        if lo == hi:
            return
        # The nearest-swatch distance anywhere here is at most its distance to this
        # one witness. Prune only if even that upper bound cannot beat the incumbent.
        low, high = lms(lo), lms(hi)
        sq = 0.
        for coeff, point in zip(_LAB, witness):
            lower = sum(k*(a if k>=0 else b) for k,a,b in zip(coeff,low,high))
            upper = sum(k*(b if k>=0 else a) for k,a,b in zip(coeff,low,high))
            sq += max(abs(lower-point), abs(upper-point))**2
        if sq + 1e-14 < best*best:
            return
        axis = max(range(3), key=lambda i: hi[i]-lo[i])
        left, right = list(hi), list(lo)
        left[axis], right[axis] = mid[axis], mid[axis]+1
        search(lo, tuple(left))
        search(tuple(right), hi)
    search((0,0,0), (255,255,255))
    return winner


@dataclass(frozen=True)
class SpriteMatte:
    background: RGB
    scale: int
    source_size: tuple[int, int]
    source_palette: tuple[RGB, ...]
    tolerance: int


def sprite_matte(images: Sequence[Image.Image], *, min_short_side: int = 512, key_tolerance: int = 40) -> SpriteMatte:
    """One palette, integer scale and compression tolerance shared by all supplied anchors."""
    if type(min_short_side) is not int or min_short_side < 1 or type(key_tolerance) is not int or not 0 <= key_tolerance <= 255:
        raise ValueError("expected a positive upload size and a byte RGB key tolerance")
    if not images or any(im.size != images[0].size for im in images):
        raise ValueError("video anchors must share the same native canvas")
    w,h = images[0].size
    if min(w,h) < 1:
        raise ValueError("empty video canvas")
    scale = max(1, (min_short_side + min(w,h)-1)//min(w,h))
    if w*h*scale**2 > _MAX_PIXELS:
        raise ValueError("video anchor exceeds the upload pixel budget")
    colours = tuple(sorted({rgba[:3] for im in images for _,rgba in im.convert("RGBA").getcolors(w*h) if rgba[3]}))
    background = _contrast_key(colours)
    separation = min(max(abs(a-b) for a,b in zip(background,swatch)) for swatch in colours)
    if not separation:
        raise ValueError("no distinct background colour exists in the input gamut")
    return SpriteMatte(background, scale, (w,h), colours, min(key_tolerance, separation//2))


def opaque_anchor(image: Image.Image, matte: SpriteMatte) -> Image.Image:
    if image.size != matte.source_size:
        raise ValueError("anchor canvas differs from the registered matte")
    rgba = image.convert("RGBA")
    out = Image.new("RGB", rgba.size, matte.background)
    out.paste(rgba.convert("RGB"), mask=rgba.getchannel("A"))
    return out.resize(tuple(v*matte.scale for v in out.size), Image.Resampling.NEAREST)


def boundary_foreground(frame: Image.Image, background: RGB, tolerance: int) -> Image.Image:
    """4-connected exterior key, using inclusive maximum per-channel sRGB error on decoded pixels."""
    if type(tolerance) is not int or not 0 <= tolerance <= 255:
        raise ValueError("invalid RGB key tolerance")
    rgba = frame.convert("RGBA")
    delta = ImageChops.difference(rgba.convert("RGB"), Image.new("RGB", frame.size, background))
    r,g,b = delta.split()
    close = ImageChops.lighter(r, ImageChops.lighter(g,b)).point([255]*(tolerance+1) + [0]*(255-tolerance))
    close = ImageChops.lighter(close, rgba.getchannel("A").point([255]+[0]*255))
    padded = ImageOps.expand(close, border=1, fill=255)
    ImageDraw.floodfill(padded, (0,0), 128)
    # Unreached key-colour islands enclosed by the sprite retain foreground ownership.
    return padded.crop((1,1,frame.width+1,frame.height+1)).point([255]*128+[0]+[255]*127)


def resample_indices(pts_seconds: Sequence[float], count: int) -> tuple[int, ...]:
    """Nearest presentation time on an inclusive uniform grid. Ties choose the earlier native frame."""
    if type(count) is not int or count < 1 or not pts_seconds or not all(map(math.isfinite, pts_seconds)):
        raise ValueError("expected at least one finite timestamp and a positive target count")
    pts = [Fraction(str(v)) for v in pts_seconds]
    if any(b<=a for a,b in zip(pts,pts[1:])):
        raise ValueError("presentation timestamps must strictly increase")
    step = (pts[-1]-pts[0])/max(count-1,1)
    indices = []
    for i in range(count):
        t = pts[0]+i*step
        j = bisect_left(pts,t)
        indices.append(j-1 if j and t-pts[j-1] <= pts[j]-t else j)
    return tuple(indices)


class SpriteVideo(Contract):
    """Delivery copy on the event clock; all frames trace back to an unchanged native decode."""
    native_manifest: FileRef
    width: Size
    height: Size
    fps: Rate
    span: tuple[int, int]
    frames: tuple[FileRef, ...]
    source_indices: tuple[int, ...]
    background: RGB
    key_tolerance: int
    palette: tuple[str, ...] | None
    foreground_masks: tuple[FileRef | None, ...] | None


def _png(image: Image.Image) -> bytes:
    out = BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def pixelize_video(root: Path, native_manifest: FileRef, *, grid: tuple[int,int], span: tuple[int,int],
                   fps: float, background: RGB, key_tolerance: int, palette: Sequence[str] | None = None,
                   foreground_masks: Sequence[FileRef | None] | None = None) -> SpriteVideo:
    """Offline derivation. Optional binary SAM masks index the native PTS slots, including repeated images."""
    native = VideoFrames.model_validate_json(native_manifest.read_bytes(root))
    native.source.verify(root)
    start,stop = span
    if type(start) is not int or type(stop) is not int or not 0 <= start < stop or not math.isfinite(fps) or fps <= 0:
        raise ValueError("invalid sprite playback clock")
    if len(background)!=3 or any(type(c) is not int or not 0<=c<=255 for c in background):
        raise ValueError("expected a byte RGB background")
    if type(key_tolerance) is not int or not 0 <= key_tolerance <= 255:
        raise ValueError("invalid RGB key tolerance")
    if len(native.frames) != len(native.pts_seconds):
        raise ValueError("native frame and timestamp counts differ")
    if foreground_masks is not None and len(foreground_masks) != len(native.frames):
        raise ValueError("one mask slot per original video timestamp is required")
    native_size = (native.width, native.height)
    if (len(grid) != 2 or any(type(v) is not int or v < 1 for v in grid)
            or math.prod(grid) > _MAX_PIXELS):
        raise ValueError("invalid sprite delivery grid")
    indices = resample_indices(native.pts_seconds, stop-start)
    def read_mask(ref: FileRef) -> Image.Image:
        with Image.open(BytesIO(ref.read_bytes(root))) as source:
            return _binary(source, native_size)
    if foreground_masks is not None:
        # The manifest records every supplied mask, including timestamps skipped in delivery.
        for i in set(range(len(native.frames))).difference(indices):
            if foreground_masks[i] is not None:
                read_mask(foreground_masks[i])
    rendered = {}
    for i in dict.fromkeys(indices):
        with Image.open(BytesIO(native.frames[i].read_bytes(root))) as decoded:
            if decoded.size != (native.width,native.height):
                raise ValueError("decoded frame differs from the registered native grid")
            frame = decoded.convert("RGBA")
        mask_ref = foreground_masks[i] if foreground_masks is not None else None
        if mask_ref is None:
            mask = boundary_foreground(frame, background, key_tolerance)
        else:
            mask = read_mask(mask_ref)
        sprite, = pixelize_frames((frame,), grid, foreground_masks=(mask,), palette=palette)
        rendered[i] = _blob(root, _png(sprite), "png")
    return SpriteVideo(native_manifest=native_manifest, width=grid[0], height=grid[1], fps=fps, span=span,
                       frames=tuple(rendered[i] for i in indices), source_indices=indices, background=background,
                       key_tolerance=key_tolerance, palette=tuple(palette) if palette is not None else None,
                       foreground_masks=tuple(foreground_masks) if foreground_masks is not None else None)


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
                         ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                         max_total_pixels: int = _TOTAL_PIXELS) -> VideoFrames:
    """Extract native presentation-order frames to verified PNGs without scaling or fps conversion."""
    if any(type(n) is not int or n < 1 for n in (max_frames, max_total_pixels)):
        raise ValueError("frame and pixel budgets must be positive integers")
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
        limit = min(max_frames, max_total_pixels // (width * height))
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


def _json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",",":"), sort_keys=True, allow_nan=False).encode()


def read_vidu_response(root: Path, receipt: FileRef) -> bytes:
    """Read the exact API response payload locally; signed media locators remain in protected storage."""
    record = json.loads(receipt.read_bytes(root))
    vault = CredentialStore(receipt.verify(root).parent / "protected")
    encoded = vault.get("response_b64")
    if encoded is None and record["bytes"]:
        raise ValueError("protected Vidu response is unavailable")
    raw = base64.b64decode(encoded or "", validate=True)
    if len(raw) != record["bytes"] or hashlib.sha256(raw).hexdigest() != record["body_sha256"]:
        raise LedgerConflict("Vidu wire response differs from its receipt")
    return raw


def _task(reply: dict) -> dict:
    # The flat Vidu object and a TokenHub data envelope are exercised offline.
    # Which envelope, ID type and billing fields this endpoint actually emits still require a live receipt.
    obj = reply.get("data", reply)
    if not isinstance(obj, dict):
        raise ValueError("expected a Vidu task object")
    return obj


def _task_id(value) -> str:
    return _job_id(str(value) if type(value) is int and value >= 0 else value)


def _vidu_cost(reply: dict) -> float | None:
    cost = _cost(reply)
    return _cost(_task(reply)) if cost is None else cost


def _video_url(task: dict) -> str:
    creations = task.get("creations")
    first = creations[0] if isinstance(creations,list) and creations else None
    urls = [u for u in (task.get("video_url"), first.get("url") if isinstance(first,dict) else None) if u is not None]
    if not urls or not isinstance(urls[0], str):
        raise ValueError("successful Vidu task lacks a video locator")
    return urls[0]


class TokenHubVideoBackend(_RecordedBackend):
    """Explicit Vidu model selection; the original mock-wire profile retains its identity and behaviour."""
    def __init__(self, root: Path, *, transport: httpx.BaseTransport | None = None,
                 download_hosts: tuple[str, ...] = (), model: VideoModel | None = None,
                 duration: int = 2, resolution: Literal["540p","720p","1080p"] = "540p", audio: bool = False,
                 span: tuple[int,int] | None = None, motion_program: MotionProgram | None = None,
                 min_short_side: int = 512, key_tolerance: int = 40, palette: Palette = None,
                 max_in_flight: int | None = None, api_key: str | None = None):
        super().__init__(root)
        if model not in (None, VIDU):
            raise ValueError("unsupported TokenHub video model")
        if model is None and transport is not None and not isinstance(transport, httpx.MockTransport):
            raise ValueError("Track C video requires an in-memory MockTransport")
        if type(duration) is not int or not 1 <= duration <= 16:
            raise ValueError("Vidu duration must be an integer in 1..16 seconds")
        if resolution not in ("540p","720p","1080p") or type(audio) is not bool:
            raise ValueError("invalid Vidu resolution or audio option")
        if span is not None and (len(span)!=2 or any(type(v) is not int for v in span) or not 0<=span[0]<span[1]):
            raise ValueError("invalid half-open Vidu span")
        if type(min_short_side) is not int or min_short_side < 1 or type(key_tolerance) is not int or not 0<=key_tolerance<=255:
            raise ValueError("invalid sprite upload size or key tolerance")
        if max_in_flight is not None and (type(max_in_flight) is not int or max_in_flight<1):
            raise ValueError("max_in_flight must be a positive integer")
        if palette is not None and palette != "source":
            if isinstance(palette, str) or not palette:
                raise ValueError("expected source or a nonempty RGB palette")
            palette = tuple(color(v) for v in palette)
        if model is None and (duration!=2 or resolution!="540p" or audio or span is not None or motion_program is not None
                              or min_short_side!=512 or key_tolerance!=40 or palette is not None or max_in_flight is not None
                              or api_key is not None):
            raise ValueError("select the Vidu model to configure its video options")
        self.model, self.duration, self.resolution, self.audio = model, duration, resolution, audio
        self.span, self.motion_program = span, motion_program
        self.min_short_side, self.key_tolerance, self.palette = min_short_side, key_tolerance, palette
        self.max_in_flight, self._api_key = max_in_flight, api_key
        self.transport = transport
        self.download_hosts = tuple(host.lower() for host in download_hosts)

    @property
    def variant(self) -> str:
        if self.model is None:
            return "tokenhub-video/mock-wire-v1"
        options = (self.duration, self.resolution, self.audio, self.span, self.min_short_side, self.key_tolerance,
                   self.palette, self.motion_program.fingerprint() if self.motion_program else None)
        return f"tokenhub-video/vidu-v1/{self.model}/{hashlib.sha256(_json_bytes(options)).hexdigest()}"

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(name="tokenhub_video", supports_start_end_frames=True,
                                   outputs_transparent_alpha=False, billable=True)

    def _job_path(self, job_id: str) -> str:
        if self.model is None:
            return super()._job_path(job_id)
        # The mock server and Vidu issue IDs independently. A historical mock job may
        # legitimately have the same provider-local ID as a newly created Vidu job.
        key = hashlib.sha256(_job_id(job_id).encode()).hexdigest()
        return f"coip-vidu/jobs/{key}.json"

    def _anchors(self, req: BackendRequest):
        start,stop = self.span or (0,req.target_frames)
        if stop > req.target_frames:
            raise ValueError("video span is outside the event")
        name,first,last_name,last = _endpoints(req,start,stop)
        refs = [(name,first)]
        if last is not None and stop-start > 1:
            refs.append((last_name,last))
        images = []
        for _, ref in refs:
            data, _ = _upload_bytes(self.root,ref)
            with Image.open(BytesIO(data)) as im:
                if im.width*im.height > _MAX_PIXELS or getattr(im,"n_frames",1)!=1:
                    raise ValueError("expected a bounded, single-frame reference")
                images.append(im.convert("RGBA"))
        matte = sprite_matte(images, min_short_side=self.min_short_side, key_tolerance=self.key_tolerance)
        return refs, images, matte

    def _output_palette(self, matte: SpriteMatte):
        return tuple("#%02x%02x%02x" % rgb for rgb in matte.source_palette) if self.palette=="source" else self.palette

    def _compile_vidu(self, req: BackendRequest) -> CompiledRequest:
        start,stop = self.span or (0,req.target_frames)
        if req.target_width * req.target_height > _MAX_PIXELS:
            raise ValueError("sprite delivery exceeds the pixel budget")
        if req.seed is not None and req.seed < 0:
            raise ValueError("expected a nonnegative Vidu seed")
        refs,_,matte = self._anchors(req)
        cue = phase_cue(req,self.motion_program,start,stop) if self.motion_program and req.choreography else None
        prompt = cue.text if cue else req.prompt
        native = {"prompt":prompt}
        if req.seed is not None:
            native["seed"] = str(req.seed)
        grid = {"source_size": matte.source_size, "upload_size": [v*matte.scale for v in matte.source_size],
                "scale": matte.scale, "background": "#%02x%02x%02x" % matte.background,
                "key_tolerance": matte.tolerance, "target_grid": [req.target_width,req.target_height],
                "resolution": self.resolution, "palette_sha256": hashlib.sha256(_json_bytes(self._output_palette(matte))).hexdigest()}
        approx = {"canvas": (_json_bytes(grid).decode(), "opaque integer-nearest anchors; cloud output size determined by resolution"),
                  "frames": (f"span [{start},{stop}); duration={self.duration}s; audio={self.audio}; delivery={stop-start}",
                             "duration on wire; nearest-PTS sampling only in the separate sprite copy"),
                  "fps": (str(req.fps), "delivery FPS only; the native video retains its decoded clock")}
        for name,ref in refs:
            approx[name] = (ref.sha256, "verified native reference composited and enlarged for the wire")
        if req.choreography:
            for name,text in (cue.expressed if cue else {"phases":prompt}).items():
                approx[name] = (text, "qualitative motion condition in the submitted text")
        return _compiled(self,req,native,approx)

    def _wire(self, compiled: CompiledRequest, endpoint: str, *, payload: dict | None = None):
        """A single control-plane exchange. Archive the body before parsing it; never archive auth headers."""
        method = "POST" if payload is not None else "GET"
        digest = compiled.fingerprint()
        name = "post" if payload is not None else "get-"+uuid4().hex
        folder = f"coip-vidu/{digest}/wire/{name}"
        raw = _json_bytes(payload) if payload is not None else None
        request_ref = _publish(self.root, folder+"/request.json", raw) if raw is not None else None
        meta = {"method": method, "endpoint": endpoint, "compiled_sha256": digest,
                "body": request_ref.model_dump() if request_ref else None}
        _publish(self.root, folder+"/exchange.json", _json_bytes(meta))
        headers = {"Authorization":"Bearer "+self._key(), "Accept-Encoding":"identity", "Content-Type":"application/json"}
        status = None
        data = bytearray()
        complete = False
        response_headers = []
        try:
            with httpx.Client(transport=self.transport, trust_env=False, follow_redirects=False, timeout=120) as client:
                with client.stream(method,endpoint,headers=headers,content=raw) as response:
                    status = response.status_code
                    response_headers = response.headers.multi_items()
                    for chunk in response.iter_bytes():
                        remaining = (2 << 20) - len(data)
                        data.extend(chunk[:remaining])
                        if len(chunk) > remaining:
                            raise ValueError("Vidu control response exceeds the byte limit")
                    complete = True
        except httpx.HTTPError:
            raise ValueError("Vidu control transport interrupted") from None
        finally:
            # A status response can include a signed CDN URL, even in an error envelope.
            vault = CredentialStore(inside(self.root,self.root/folder/"protected"))
            vault.set("response_b64", base64.b64encode(data).decode("ascii"))
            header_bytes = _json_bytes(response_headers)
            vault.set("response_headers", header_bytes.decode())
            receipt = _publish(self.root, folder+"/response.json", _json_bytes({
                "compiled_sha256":digest,"http":status,"complete":complete,"bytes":len(data),
                "body_sha256":hashlib.sha256(data).hexdigest(),
                "headers_sha256":hashlib.sha256(header_bytes).hexdigest()}))
        if method=="POST" and status in (400,401,403,404,405,413,415,422,429):
            raise SubmissionRejected(f"Vidu declined the submission ({status})")
        if not 200 <= status < 300:
            raise ValueError(f"Vidu control HTTP {status}")
        reply = json.loads(data)
        if not isinstance(reply,dict):
            raise ValueError("expected a Vidu response object")
        return reply, receipt

    def _submit_vidu(self, compiled: CompiledRequest) -> str:
        req = compiled.request
        refs, source, matte = self._anchors(req)
        images = [_png(opaque_anchor(im,matte)) for im in source]
        upload = {"inputs":[ref.model_dump() for _,ref in refs],
                  "opaque_pngs":[_blob(self.root,b,"png").model_dump() for b in images],
                  "background":matte.background,"scale":matte.scale,"tolerance":matte.tolerance,
                  "palette":self._output_palette(matte)}
        _publish(self.root, f"coip-vidu/{compiled.fingerprint()}/upload.json", _json_bytes(upload))
        action = next(c.applied for c in compiled.condition_report.conditions if c.name=="prompt")
        payload = {"model":VIDU,"images":["data:image/png;base64,"+base64.b64encode(b).decode("ascii") for b in images],
                   "prompt":action,"duration":self.duration,"resolution":self.resolution,"audio":self.audio}
        if req.seed is not None:
            payload["seed"] = req.seed
        route = "start-end-to-video" if len(images)==2 else "image-to-video"
        reply,_ = self._wire(compiled,_VIDU_API+"/"+route,payload=payload)
        return self._accept(compiled,_task_id(_task(reply).get("task_id")),_vidu_cost(reply))

    def submission_proof(self, compiled: CompiledRequest) -> FileRef:
        try:
            return super().submission_proof(compiled)
        except FileNotFoundError:
            if self.model is None:
                raise
        # Crash between the original successful HTTP exchange and registration of its job.
        self._check_backend(compiled)
        digest = compiled.fingerprint()
        ref = FileRef.capture(self.root, Path("coip-vidu")/digest/"wire/post/response.json")
        record = json.loads(ref.read_bytes(self.root))
        if record["compiled_sha256"]!=digest or not record["complete"] or not 200 <= (record["http"] or 0) < 300:
            raise ValueError("no confirmed original Vidu acceptance")
        reply = json.loads(read_vidu_response(self.root,ref))
        self._accept(compiled,_task_id(_task(reply).get("task_id")),_vidu_cost(reply))
        return super().submission_proof(compiled)

    def compile_request(self, request: BackendRequest) -> CompiledRequest:
        if self.model is not None:
            return self._compile_vidu(request)
        start_name, start, end_name, end = _endpoints(request, 0, request.target_frames)
        native = {"prompt": request.prompt, "canvas": f"{request.target_width}x{request.target_height}",
                  "frames": str(request.target_frames), "fps": str(request.fps), start_name: start.sha256}
        if end:
            native[end_name] = end.sha256
        if request.seed is not None:
            native["seed"] = str(request.seed)
        approx = {"phases": (request.prompt, "phase instructions in the mock prompt")} if request.choreography else {}
        return _compiled(self, request, native, approx)

    def _key(self) -> str:
        # Same explicit / environment / protected-store precedence as TokenHubImageBackend.
        key = self._api_key if self._api_key is not None else os.environ.get("TOKENHUB_API_KEY", "").strip()
        if self._api_key is None and not key:
            from ...settings import HarnessSettings
            key = CredentialStore(HarnessSettings.load().config_dir).get("motion_hunyuan_api_key")
        if not key:
            raise ValueError("TokenHub credential is required")
        return key

    def _ready(self) -> None:
        if self.model is not None:
            self._key()
        elif self.transport is None:
            raise NotImplementedError("Track F: select the Vidu model explicitly for TokenHub video")

    def _inputs(self, request: BackendRequest) -> tuple[tuple[FileRef, ...], None]:
        _, first, _, last = _endpoints(request, *(self.span or (0, request.target_frames)))
        refs = (first,) if last is None else (first, last)
        return refs, None

    def _submit(self, compiled: CompiledRequest) -> str:
        if self.model is not None:
            return self._submit_vidu(compiled)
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

    @staticmethod
    def _state(reply: dict, job_id: str) -> str:
        task = _task(reply)
        for obj in (reply, task):
            if "task_id" in obj and _task_id(obj["task_id"]) != job_id:
                raise LedgerConflict("Vidu poll returned a different task")
        state = task.get("state",task.get("status"))
        if state in ("created","queueing","queued","processing","running"):
            return "pending"
        if state in ("success","succeeded"):
            return "succeeded"
        if state == "failed":
            return "failed"
        raise ValueError("unrecognized Vidu task state; retain the original job for reconciliation")

    def _vidu_clip(self, compiled: CompiledRequest, job_id: str) -> _Clip | PollResult:
        digest = compiled.fingerprint()
        terminal = f"coip-vidu/{digest}/terminal.json"
        marker = inside(self.root,self.root/terminal)
        # An explicit refresh after a failed media GET may obtain a renewed signed locator.
        # Keep the first terminal receipt and every later control GET as independent evidence.
        renew = f"coip-vidu/{digest}/media-get-interrupted.json"
        refresh_locator = inside(self.root,self.root/renew).exists()
        if not marker.exists() or refresh_locator:
            reply,receipt = self._wire(compiled,_VIDU_API+"/tasks/"+_job_id(job_id))
            if self._state(reply,job_id) == "pending":
                return self._pending(compiled,job_id,{"cost_usd":_vidu_cost(reply)})
            # Concurrent GETs may receive different signed locators for the same job.
            # Both exchanges are retained; the first terminal receipt pins this task's result.
            if not refresh_locator:
                try:
                    _publish(self.root,terminal,receipt.canonical_json().encode())
                except LedgerConflict:
                    if not marker.is_file():
                        raise
        original = receipt if refresh_locator else FileRef.model_validate_json(marker.read_bytes())
        record = json.loads(original.read_bytes(self.root))
        if (record["compiled_sha256"]!=digest or not record["complete"] or not 200 <= (record["http"] or 0) < 300):
            raise LedgerConflict("terminal Vidu response does not belong to this operation")
        reply = json.loads(read_vidu_response(self.root,original))
        status = self._state(reply,job_id)
        task = _task(reply)
        cost = _vidu_cost(reply)
        if cost is None:
            cost = self._job_cost(compiled,reply)
        failure = FailureEvidence(files=(original,),cost_usd=cost)
        if status=="failed":
            return self._save_poll(compiled,PollResult(job_id=job_id,status="failed",failure_evidence=failure))
        if status!="succeeded":
            raise LedgerConflict("cached Vidu response is not terminal")
        try:
            url = _media_url(_video_url(task), self.download_hosts)
        except ValueError:
            return self._save_poll(compiled,PollResult(job_id=job_id,status="failed",failure_evidence=failure))
        # PermissionError (untrusted host) or a transient GET leaves the recorded job recoverable.
        # As in the image adapter, this fresh client has no API credentials, cookies or redirects.
        try:
            data = _http("GET", url, transport=self.transport, limit=_MAX_BYTES)
        except _ResponseTooLarge:
            return self._save_poll(compiled,PollResult(job_id=job_id,status="failed",failure_evidence=failure))
        except (OSError,ValueError):
            _publish(self.root,renew,_json_bytes({"job_id":job_id}))
            raise
        return _Clip(source=_blob(self.root,data,"video"),cost_usd=cost)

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
        elif self.model is not None:
            clip = self._vidu_clip(compiled,job_id)
            if isinstance(clip,PollResult):
                return clip
            _publish(self.root,relative,clip.canonical_json().encode())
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
            if self.model is None:
                batch = extract_video_frames(self.root,clip.source)
            else:
                # Preserve Track C's default decode ceiling; allow the configured real profile up to
                # 60 native fps at the selected resolution, streaming lossless PNGs to disk.
                pixels = {"540p":960*540,"720p":1280*720,"1080p":1920*1080}[self.resolution]
                slots = self.duration*60+1
                batch = extract_video_frames(self.root,clip.source,max_frames=max(600,slots),
                                             max_total_pixels=max(_TOTAL_PIXELS,pixels*slots))
        except ValueError:
            return self._save_poll(compiled, PollResult(job_id=job_id, status="failed",
                                   failure_evidence=FailureEvidence(files=(clip.source,), cost_usd=clip.cost_usd)))
        native = _publish(self.root, f"coip-video/{digest}.json", batch.canonical_json().encode())
        if self.model is not None:
            upload = json.loads(inside(self.root,self.root/f"coip-vidu/{digest}/upload.json").read_bytes())
            canvas = json.loads(next(c.applied for c in compiled.condition_report.conditions if c.name=="canvas"))
            if (canvas["palette_sha256"] != hashlib.sha256(_json_bytes(upload["palette"])).hexdigest()
                    or canvas["background"] != "#%02x%02x%02x" % tuple(upload["background"])
                    or canvas["key_tolerance"] != upload["tolerance"]):
                raise LedgerConflict("sprite processing differs from the registered upload conditions")
            req = compiled.request
            sprites = pixelize_video(self.root,native,grid=(req.target_width,req.target_height),
                                     span=self.span or (0,req.target_frames),fps=req.fps,
                                     background=tuple(upload["background"]),key_tolerance=upload["tolerance"],
                                     palette=upload["palette"])
            _publish(self.root,f"coip-vidu/{digest}/sprites.json",sprites.canonical_json().encode())
        return self._success(compiled, BackendResult(request_id=compiled.request.request_id, provider_job_id=job_id,
                             width=batch.width, height=batch.height, fps=batch.fps, raw_frames=batch.frames,
                             effective_indices=tuple(range(len(batch.frames))), condition_report=compiled.condition_report,
                             cost_usd=clip.cost_usd))

    def video_manifest(self, compiled: CompiledRequest) -> FileRef:
        return FileRef.capture(self.root, Path("coip-video") / (compiled.fingerprint() + ".json"))

    def sprite_manifest(self, compiled: CompiledRequest) -> FileRef:
        """Fixed-grid delivery frames. Native BackendResult, VideoFrames and timestamps remain original."""
        return FileRef.capture(self.root, Path("coip-vidu") / compiled.fingerprint() / "sprites.json")

    def sprite_copy(self, compiled: CompiledRequest, *, foreground_masks: Sequence[FileRef | None],
                    palette: Sequence[str] | None = None) -> FileRef:
        """Apply native SAM ownership locally on an independent copy. Keep the original delivery palette by default."""
        saved = SpriteVideo.model_validate_json(self.sprite_manifest(compiled).read_bytes(self.root))
        copy = pixelize_video(self.root,saved.native_manifest,grid=(saved.width,saved.height),
                              span=saved.span,fps=saved.fps,background=saved.background,key_tolerance=saved.key_tolerance,
                              palette=saved.palette if palette is None else palette,foreground_masks=foreground_masks)
        return _publish(self.root, f"coip-vidu/{compiled.fingerprint()}/copies/{copy.fingerprint()}.json",
                        copy.canonical_json().encode())
