"""Isolated local VisualStructure jobs. Proposed regions are not verified contact landmarks."""
from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Annotated, Literal

from PIL import Image, ImageChops, ImageOps
from pydantic import Field

from ..jsonio import atomic_write_json, inside
from .contracts import Contract, Count, FileRef, Point


_REPO = Path(__file__).resolve().parents[4]
_TOOLS = _REPO / "Tools" / "VisualStructure"
PartID = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]


class Prompt(Contract):
    id: PartID
    points: Annotated[tuple[Point, ...], Field(max_length=32)] = ()
    labels: tuple[Literal[0, 1], ...] = ()
    box: tuple[float, float, float, float] | None = None

    def check(self, size: tuple[int, int]) -> None:
        w, h = size
        if len(self.points) != len(self.labels) or not (self.points or self.box):
            raise ValueError("each part needs paired point labels or a box")
        if any(not (0 <= x < w and 0 <= y < h) for x, y in self.points):
            raise ValueError("point outside source pixels")
        if self.box:
            x, y, right, bottom = self.box
            if not (0 <= x < right <= w and 0 <= y < bottom <= h):
                raise ValueError("box outside source pixels")


class Correction(Contract):
    frame_index: Count
    part_id: PartID
    state: Literal["visible", "occluded", "unknown"]
    points: tuple[Point, ...] = ()
    labels: tuple[Literal[0, 1], ...] = ()
    box: tuple[float, float, float, float] | None = None


class Region(Contract):
    id: PartID
    mask: FileRef
    state: Literal["proposed", "estimated", "unknown", "occluded"]
    # Native visible-region centroid, never exposed as an observed effector/contact point.
    centroid: Point | None = None


class Segmentation(Contract):
    source: FileRef
    receipt: FileRef
    regions: tuple[Region, ...]


class Tracking(Contract):
    sources: tuple[FileRef, ...]
    receipt: FileRef
    frames: tuple[tuple[Region, ...], ...]

    def verified(self, root: Path) -> None:
        data = json.loads(self.receipt.read_bytes(root))
        folder = self.receipt.verify(root).parent
        if (data["operation"] != "track" or data.get("source_unchanged") is not True or data.get("paid_calls") != 0
                or data["context_excluded_from_playback"] is not True or data.get("context_frame_count") != 1
                or len(self.sources) != len(self.frames) or len(data["frames"]) != len(self.frames)
                or [f["sha256"] for f in data["source_frames"]] != [f.sha256 for f in self.sources]):
            raise ValueError("invalid tracking playback")
        for i,(source,regions,row) in enumerate(zip(self.sources,self.frames,data["frames"],strict=True)):
            if row["frame_index"] != i or row["source_sha256"] != source.sha256 or regions != _regions(
                root,folder,source,row["parts"],tuple(r.id for r in regions),"track"
            ):
                raise ValueError("tracking evidence differs from its native-frame receipt")


def _png(root: Path, ref: FileRef) -> Image.Image:
    with Image.open(BytesIO(ref.read_bytes(root))) as im:
        if im.format != "PNG" or getattr(im, "n_frames", 1) != 1 or max(im.size) > 1024:
            raise ValueError("VisualStructure requires a single native PNG up to 1024 px")
        return im.copy()


def _binary(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    if image.mode not in ("1", "L") or image.size != size:
        raise ValueError("expected a native-sized binary region mask")
    channel = image.convert("L")
    if sum(channel.histogram()[1:255]):
        raise ValueError("region mask is not binary")
    return channel


def _regions(root: Path, folder: Path, source: FileRef, parts: list, names: tuple[str, ...],
             operation: str) -> tuple[Region, ...]:
    image = _png(root, source).convert("RGBA")
    alpha = image.getchannel("A").point([0] + [255] * 255)
    if len(parts) != len(names) or {p["id"] for p in parts} != set(names):
        raise ValueError("worker returned different parts")
    result = []
    for part in parts:
        relative = FileRef(path=part["file"], sha256=part["sha256"])
        path = relative.verify(folder)
        ref = FileRef(path=path.relative_to(root).as_posix(), sha256=relative.sha256)
        mask = _binary(_png(root, ref), image.size)
        if ImageChops.subtract(mask, alpha).getbbox() or mask.histogram()[255] != part["area"]:
            raise ValueError("worker region disagrees with visible source pixels or reported area")
        state = part["state"]
        expected = "proposed" if operation == "segment" else "estimated"
        if state not in (expected, "unknown", "occluded") or (state == expected and not mask.getbbox()):
            raise ValueError("invalid worker region state")
        result.append(Region(id=part["id"], mask=ref, state=state,
                             centroid=part.get("centroid") if state == "estimated" else None))
    return tuple(result)


class SamBridge:
    def __init__(self, root: Path, *, runtime: Path | None = None,
                 device: Literal["auto", "cpu", "cuda", "mps"] | None = None, timeout: float = 300,
                 saved_receipts: dict | None = None):
        self.root = root.resolve()
        self.runtime = runtime or _REPO / "work" / "visual-structure-runtime"
        self.weights = self.runtime / "checkpoints" / "sam2.1_hiera_tiny.pt"
        self.python = self.runtime / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.profile = json.loads((_TOOLS / "runtime-profile.json").read_text(encoding="utf-8"))
        self.device, self.timeout = device, timeout
        if saved_receipts is not None and (not isinstance(saved_receipts, dict) or set(saved_receipts) != {"segment", "track"}):
            raise ValueError("expected the original segmentation and tracking receipts")
        self.saved_receipts = saved_receipts

    def _run_worker(self, operation: str, fields: dict) -> FileRef:
        if not self.python.is_file() or not self.weights.is_file():
            raise FileNotFoundError("local VisualStructure runtime or checkpoint is unavailable")
        jobs = inside(self.root, self.root / "sam-jobs")
        jobs.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix=operation + "-", dir=jobs))
        output = folder / "output"
        job_path = folder / "job.json"
        job = dict(fields, weights=str(self.weights.resolve()),
                   weights_sha256=self.profile["weightsSha256"], output=str(output))
        # An explicit job override wins. Otherwise let the worker consult
        # FORGE_STRUCTURE_DEVICE and the local runtime configuration.
        if self.device is not None:
            job["device"] = self.device
        atomic_write_json(job_path, job)
        # Configure only our isolated worker, before Python imports torch or initializes cuBLAS.
        env = {**os.environ, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1",
               "FORGE_COIP_SAM_POLICY": "replay_v1", "CUBLAS_WORKSPACE_CONFIG": ":4096:8", "PYTHONHASHSEED": "0"}
        try:
            proc = subprocess.run([str(self.python), "-B", str(_TOOLS / "worker.py"), operation, "--job", str(job_path)],
                                  cwd=folder, env=env, capture_output=True, timeout=self.timeout, check=False,
                                  creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except subprocess.TimeoutExpired as exc:
            # Stop ordinary polling from launching another full local inference.
            raise RuntimeError(f"local {operation} timed out in {folder.name}") from exc
        if proc.returncode:
            (folder / "worker-error.log").write_bytes(proc.stderr[-8192:])
            raise RuntimeError(f"local {operation} failed, see {folder.name}/worker-error.log")
        return FileRef.capture(self.root, inside(folder, output / "receipt.json"))

    def _job(self, operation: str, fields: dict) -> tuple[Path, dict, FileRef]:
        # Reprocessing must use the exact original observation. Recompute the
        # input checks below for both fresh and restored receipts.
        if self.saved_receipts is not None:
            ref = FileRef.model_validate(self.saved_receipts[operation])
            path = ref.verify(self.root)
            if (path != self.root / ref.path or path.parent.parent.parent != self.root / "sam-jobs"
                    or not path.parent.parent.name.startswith(operation + "-")
                    or path.parent.name != "output" or path.name != "receipt.json"):
                raise ValueError("SAM receipt outside the original job")
        else:
            ref = self._run_worker(operation, fields)
        receipt = json.loads(ref.read_bytes(self.root))
        if (receipt.get("operation") != operation or receipt.get("version") != 1 or receipt.get("paid_calls") != 0
                or receipt.get("source_unchanged") is not True or receipt.get("weights_sha256") != self.profile["weightsSha256"]):
            raise ValueError("worker receipt does not match the frozen job")
        if receipt.get("device") == "cuda" and receipt.get("compute_policy") != "replay_v1":
            raise ValueError("COIP CUDA worker did not attest the requested inference policy")
        if self.saved_receipts is not None:
            if (receipt.get("paid_calls_measured") is not True or receipt.get("network_egress_attempts") != 0
                    or (operation == "segment" and [p["prompt"] for p in receipt["parts"]] != fields["parts"])
                    or (operation == "track" and receipt.get("tracking_policy") != fields["tracking_policy"])):
                raise ValueError("SAM receipt does not match the original inference inputs")
        return (self.root / ref.path).parent, receipt, ref

    def segment(self, source: FileRef, prompts: tuple[Prompt, ...], *, semantics_origin: str) -> Segmentation:
        size = _png(self.root, source).size
        names = tuple(p.id for p in prompts)
        if not 1 <= len(set(names)) == len(names) <= 32 or not semantics_origin.strip():
            raise ValueError("expected distinct part prompts with semantic provenance")
        for prompt in prompts:
            prompt.check(size)
        folder, data, receipt = self._job("segment", {"source": str(source.verify(self.root)),
                                         "source_sha256": source.sha256, "parts": [p.model_dump(mode="json") for p in prompts],
                                         "semantics_origin": semantics_origin})
        if (data.get("source_sha256") != source.sha256 or (data["width"], data["height"]) != size
                or data.get("semantics_origin") != semantics_origin):
            raise ValueError("segmentation receipt belongs to another source")
        return Segmentation(source=source, receipt=receipt,
                            regions=_regions(self.root, folder, source, data["parts"], names, "segment"))

    def track(self, reference: Segmentation, frames: tuple[FileRef, ...], fps: float,
              *, corrections: tuple[Correction, ...] = ()) -> Tracking:
        initial = json.loads(reference.receipt.read_bytes(self.root))
        size = _png(self.root, reference.source).size
        names = tuple(p.id for p in reference.regions)
        initial_dir = reference.receipt.verify(self.root).parent
        if (initial["operation"] != "segment" or initial["source_sha256"] != reference.source.sha256
                or initial["weights_sha256"] != self.profile["weightsSha256"]
                or reference.regions != _regions(self.root, initial_dir, reference.source, initial["parts"], names, "segment")):
            raise ValueError("reference masks do not match their segmentation receipt")
        if not 1 <= len(frames) <= 128 or not 0 < fps <= 240 or any(p.state != "proposed" for p in reference.regions):
            raise ValueError("tracking requires supported playback and nonempty initial visible masks")
        if any(_png(self.root, frame).size != size for frame in frames):
            raise ValueError("tracking requires the same native canvas throughout")
        seen = set()
        for c in corrections:
            pair = (c.frame_index, c.part_id)
            if pair in seen or c.frame_index >= len(frames) or c.part_id not in names:
                raise ValueError("correction must identify one actual frame and part")
            seen.add(pair)
            if c.state == "visible":
                Prompt(id=c.part_id, points=c.points, labels=c.labels, box=c.box).check(size)
        def entry(ref):
            return {"path": str(ref.verify(self.root)), "sha256": ref.sha256}
        entries = [dict(entry(ref), frame_index=i) for i, ref in enumerate(frames)]
        fields = {"reference": entry(reference.source), "frames": entries, "fps": fps,
                  "parts": [{"id": p.id, "mask_path": str(p.mask.verify(self.root)), "mask_sha256": p.mask.sha256}
                            for p in reference.regions], "tracking_policy": "manual_first_frame_v2",
                  "corrections": [dict(c.model_dump(mode="json"), origin="user_correction") for c in corrections]}
        folder, data, ref = self._job("track", fields)
        records = data["frames"]
        if (data["reference"] != fields["reference"] or data["source_frames"] != entries
                or data["reference_parts"] != fields["parts"] or data["corrections"] != fields["corrections"]
                or data["context_excluded_from_playback"] is not True or data["context_frame_count"] != 1
                or data["fps"] != fps or (data["width"], data["height"]) != size or len(records) != len(frames)):
            raise ValueError("tracking receipt differs from the requested playback")
        observations = []
        hidden = {(c.frame_index,c.part_id):c.state for c in corrections if c.state != "visible"}
        for i, (source, row) in enumerate(zip(frames, records, strict=True)):
            if row["frame_index"] != i or row["source_sha256"] != source.sha256:
                raise ValueError("tracking frame identity mismatch")
            regions = _regions(self.root, folder, source, row["parts"], names, "track")
            if any((i,p.id) in hidden and p.state != hidden[i,p.id] for p in regions):
                raise ValueError("worker lost an explicit visibility correction")
            observations.append(regions)
        return Tracking(sources=frames, receipt=ref, frames=tuple(observations))


@dataclass(frozen=True)
class VisibleLayers:
    actor: Image.Image
    prop: Image.Image
    unresolved: Image.Image


def split_visible(frame: Image.Image, actor_mask: Image.Image, prop_mask: Image.Image) -> VisibleLayers:
    """Keep exclusively attributed source pixels. Overlap and unassigned foreground remain unresolved."""
    rgba = frame.convert("RGBA")
    actor, prop = (_binary(mask, rgba.size) for mask in (actor_mask, prop_mask))
    a, p = ImageChops.subtract(actor, prop), ImageChops.subtract(prop, actor)
    empty = Image.new("RGBA", rgba.size)
    foreground = rgba.getchannel("A").point([0] + [255] * 255)
    unknown = ImageChops.subtract(foreground, ImageChops.lighter(a, p))
    return VisibleLayers(Image.composite(rgba, empty, a), Image.composite(rgba, empty, p), unknown)


def restore_hidden_prop(layers: VisibleLayers, registered_prior: Image.Image,
                        confirmed_hidden: Image.Image) -> tuple[Image.Image, Image.Image]:
    """Create a separate prop copy using explicitly verified same-state material behind an opaque actor."""
    size = layers.prop.size
    if registered_prior.size != size or layers.actor.size != size:
        raise ValueError("the donor and both visible layers must share the stage")
    donor = registered_prior.convert("RGBA")
    allowed = _binary(confirmed_hidden,size)
    for im in (layers.actor,donor):
        allowed = ImageChops.darker(allowed,im.getchannel("A").point([0]*255+[255]))
    allowed = ImageChops.darker(allowed,layers.prop.getchannel("A").point([255]+[0]*255))
    return Image.composite(donor,layers.prop,allowed), allowed
