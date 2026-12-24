"""Offline, portable deliveries from completed Vidu receipts. An export never opens the source ledger for writing."""
from __future__ import annotations

import base64
from collections.abc import Iterable
from html import escape
import json
from pathlib import Path
import tempfile

from ..jsonio import inside
from ..processing.preview import build_gif
from ..processing.sheet_export import build_sprite_sheet
from .backends import _blob, _publish
from .backends.tokenhub_video import SpritePostprocess, SpriteVideo, TokenHubVideoBackend, VideoFrames
from .contracts import FileRef
from .ledger import ExperimentLedger, LedgerConflict


def _masks(root: Path, listing: Path, scratch: Path, native: FileRef):
    entries = json.loads(listing.read_bytes())
    if isinstance(entries,dict):
        registered = SpriteVideo.model_validate(entries)
        if registered.native_manifest != native:
            raise LedgerConflict("the saved masks belong to another native video")
        entries = entries.get("foreground_masks")
    if not isinstance(entries, list):
        raise ValueError("expected a JSON list of masks indexed by native frame")
    refs = []
    for entry in entries:
        if entry is None:
            refs.append(None)
            continue
        if isinstance(entry,str):
            data = (listing.parent/entry).read_bytes()
            refs.append(_blob(scratch,data,"png"))
        else:
            ref = FileRef.model_validate(entry)
            refs.append(_publish(scratch,ref.path,ref.read_bytes(root)))
    return tuple(refs)


def _manifest(folder):
    data = json.loads((folder/"manifest.json").read_bytes())
    if data.get("format")!="coip-vidu-sprites-v1" or not data["frames"]:
        raise ValueError("expected a COIP Vidu sprite delivery")
    for ref in [*data["frames"],data["spritesheet"],data["preview"]]:
        FileRef.model_validate(ref).verify(folder)
    return data


def _deliver(package, target, data):
    (package/"manifest.json").write_text(json.dumps(data,indent=2,ensure_ascii=False,allow_nan=False)+"\n",encoding="utf8")
    # Assemble out of view. A concurrent identical export is idempotent; never replace a previous delivery.
    if target.is_dir() and not any(target.iterdir()):
        try:
            target.rmdir()
        except OSError:
            pass
    try:
        package.rename(target)
    except OSError:
        if not target.is_dir() or not (target/"manifest.json").is_file() or _manifest(target)!=data:
            raise LedgerConflict("export destination exists or is unavailable; choose a fresh directory") from None


def write_sprite_files(
    package: Path,
    png_frames: Iterable[bytes],
    fps: float,
    *,
    priority_colors=(),
    hold_ticks: Iterable[int] | None = None,
    base_hz: int | None = None,
) -> dict:
    """Write one playback in a fresh staging directory, with hashes relative to that directory."""
    (package/"frames").mkdir(parents=True)
    files = []
    for i, data in enumerate(png_frames, 1):
        path = package/"frames"/f"{i:04}.png"
        path.write_bytes(data)
        files.append(path)
    sheet, preview = package/"spritesheet.png", package/"preview.gif"
    build_sprite_sheet(files,sheet,columns=len(files),rows=1,clean_hidden_rgb=False)
    gif = build_gif(
        files,
        preview,
        fps=fps,
        priority_colors=priority_colors,
        hold_ticks=hold_ticks,
        base_hz=base_hz,
    )
    return dict(frames=[FileRef.capture(package,f).model_dump() for f in files],
                spritesheet=FileRef.capture(package,sheet).model_dump(), preview=FileRef.capture(package,preview).model_dump(),
                gif_duration_ms=gif["duration_ms"], gif_durations_ms=gif["durations_ms"],
                gif_total_duration_ms=gif["total_duration_ms"])


class PlateSeparationError(ValueError):
    def __init__(self, indices):
        self.indices = list(indices)
        super().__init__(f"plate_low_confidence_indices={self.indices}: supply validated foreground masks before export")


def export_sprites(root, key, output, *, adaptive=False, despill=0., sampling="uniform", palette=None, masks=None):
    compiled, result = ExperimentLedger.read_completed(inside(root,root/"ledger.db"),key)
    if (compiled.request.request_id!=key or result.request_id!=key or compiled.condition_report.backend_name!="tokenhub_video"
            or result.condition_report!=compiled.condition_report or not compiled.backend_variant.startswith("tokenhub-video/vidu-v1/")):
        raise ValueError("a completed Vidu request with matching conditions is required")
    archive = TokenHubVideoBackend(root)
    archive.validate_plate_archive(root, compiled, require_sprites=True)
    saved_ref = archive.sprite_manifest(compiled)
    saved = SpriteVideo.model_validate_json(saved_ref.read_bytes(root))
    if saved.native_manifest != archive.video_manifest(compiled):
        raise LedgerConflict("sprite copy does not reference the registered native video")
    native = VideoFrames.model_validate_json(saved.native_manifest.read_bytes(root))
    if native.frames!=result.raw_frames or (native.width,native.height,native.fps)!=(result.width,result.height,result.fps):
        raise LedgerConflict("native video differs from the completed ledger result")
    if (saved.width,saved.height,saved.fps) != (compiled.request.target_width,compiled.request.target_height,compiled.request.fps):
        raise LedgerConflict("sprite delivery grid or clock differs from the registered request")
    opt = SpritePostprocess(adaptive_key=adaptive,despill=despill,sampling=sampling)
    options = None if opt==SpritePostprocess() else opt
    output = output.resolve()
    if root.resolve().is_relative_to(output):
        raise ValueError("select a delivery directory distinct from the source experiment")
    output.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".v-",dir=output.parent) as tmp:
        scratch = Path(tmp)
        mask_root = scratch/"masks"
        refs = _masks(root,masks,mask_root,saved.native_manifest) if masks else None
        sprites, frame_root = saved, root
        # Earlier studio archives could omit the low-confidence flag on adaptive copies.
        # Re-derive ownership from the verified native frames before exporting them.
        if saved.plate_contract_sha256 or refs is not None or palette is not None or options is not None:
            derived = archive.copy_from_archive(root,compiled,output=scratch,foreground_masks=refs,mask_root=mask_root,
                                                palette=palette,postprocess=options)
            sprites, frame_root = SpriteVideo.model_validate_json(derived.read_bytes(scratch)), scratch
        else:
            native.source.verify(root)
        failed = list(sprites.plate_low_confidence_indices or ())
        if failed:
            raise PlateSeparationError(failed)
        package = scratch/"package"
        files = write_sprite_files(package,(ref.read_bytes(frame_root) for ref in sprites.frames),sprites.fps)
        recs = list(sprites.processing.sam_recommended_indices) if sprites.processing else []
        data = dict(format="coip-vidu-sprites-v1",request_id=key,backend=compiled.backend_variant,
                    compiled_sha256=compiled.fingerprint(),native_sha256=native.source.sha256,
                    source_sprite_sha256=saved_ref.sha256,sprite_sha256=sprites.fingerprint(),
                    width=sprites.width,height=sprites.height,fps=sprites.fps,source_indices=list(sprites.source_indices),
                    pts_seconds=[native.pts_seconds[i] for i in sprites.source_indices],
                    processing=sprites.processing.model_dump(mode="json") if sprites.processing else None,
                    sam_recommended_indices=recs,palette=list(sprites.palette) if sprites.palette else None,
                    foreground_mask_sha256=[r.sha256 if r else None for r in refs] if refs is not None else None,
                    **files)
        if sprites.plate_contract_sha256:
            data["plate_low_confidence_indices"] = failed
        _deliver(package,output,data)
    return {"request_id":key,"directory":str(output),"manifest":str(output/"manifest.json"),"frames":len(sprites.frames),
            "sprite_sha256":data["sprite_sha256"],"sam_assessed":sprites.processing is not None,"sam_recommended_indices":recs,
            **({"plate_low_confidence_indices": failed} if sprites.plate_contract_sha256 else {})}


def compare_exports(folders, output):
    """Embed the checked previews and horizontal sheets so the comparison travels as one offline file."""
    cards = []
    for folder in folders:
        data = _manifest(folder)
        pics = []
        for field,media in (("preview","gif"),("spritesheet","png")):
            raw = FileRef.model_validate(data[field]).read_bytes(folder)
            uri = base64.b64encode(raw).decode("ascii")
            pics.append(f'<img alt="{field}" src="data:image/{media};base64,{uri}">')
        indices = ", ".join(map(str,data["source_indices"]))
        opts = data["processing"]["options"] if data["processing"] else {}
        mode = "adaptive" if opts.get("adaptive_key") else "fixed"
        extras = f" · despill {opts.get('despill',0):g} · {escape(opts.get('sampling','uniform'))}"
        if data["palette"]:
            extras += " · palette locked"
        sam = (", ".join(map(str,data["sam_recommended_indices"])) or "无") if data["processing"] else "未评估"
        cards.append(f'<article><h2>{escape(folder.resolve().name)}</h2><small>{escape(data["request_id"])}</small>'
                     f'{pics[0]}<p>{int(data["width"])} × {int(data["height"])} · {data["fps"]:g} fps · {mode}{extras}</p>'
                     f'{pics[1]}<p>原生帧 {escape(indices)}<br>SAM 建议帧 {escape(sam)}</p></article>')
    body = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Vidu 精灵导出对照</title><style>*{box-sizing:border-box}body{background:#111b24;color:#eaf4f7;'
            'font:16px/1.55 "Segoe UI",sans-serif;margin:clamp(16px,4vw,52px)}main{display:grid;gap:22px;'
            'grid-template-columns:repeat(auto-fit,minmax(min(280px,100%),1fr))}article{min-width:0}img{width:100%;'
            'display:block;image-rendering:pixelated;background:repeating-conic-gradient(#25333c 0 25%,#1a2530 0 50%) 0/16px 16px}'
            'img:first-of-type{margin-top:14px}small,p{color:#bacbd5;overflow-wrap:anywhere}h2{margin:0}</style>'
            '<h1>Vidu 精灵导出对照</h1><main>'+''.join(cards)+'</main></html>').encode()
    output = output.resolve()
    _publish(output.parent,output.name,body)
    return {"dashboard":str(output),"exports":len(cards)}
