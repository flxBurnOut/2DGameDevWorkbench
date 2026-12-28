"""Stage ready art as Godot 4.7 resources in a NEW directory; no provider or game edits."""
import argparse
import hashlib
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import sys
import tempfile
import unicodedata
import zipfile
from itertools import accumulate

_SPRITE_PIPELINE_ROOT = next(
    (
        parent / "Tools" / "SpritePipeline"
        for parent in Path(__file__).resolve().parents
        if (parent / "Tools" / "SpritePipeline" / "sprite_pipeline" / "event_archive.py").is_file()
    ),
    None,
)
if _SPRITE_PIPELINE_ROOT is not None:
    if str(_SPRITE_PIPELINE_ROOT) not in sys.path:
        sys.path.insert(0, str(_SPRITE_PIPELINE_ROOT))
    from sprite_pipeline.event_archive import check_measurements, check_schedule, check_zip_prefixes, merged_branch
else:
    _FALLBACK_CLOCK_KEYS = ("clock_version", "base_hz", "total_ticks", "hold_ticks", "frame_durations")

    def merged_branch(verdict):
        if verdict == "PASS_DUAL_TRACK":
            return "recomposited_dual_tracks"
        if verdict == "FALLBACK_MERGED":
            return "purified_merged_fallback"
        raise ValueError("invalid event verdict")

    def check_schedule(holder, stage, *, required=()):
        if not isinstance(holder, dict):
            raise ValueError("invalid v2 clock record")
        bounds = list(accumulate(stage["hold_ticks"], initial=0))
        expected = {key: stage[key] for key in _FALLBACK_CLOCK_KEYS}
        expected.update(
            fps=24,
            pts_seconds=stage["pts_seconds"],
            source_indices=stage["source_indices"],
            indices=stage["source_indices"],
            package_source_indices=stage["source_indices"],
            boundaries_ticks=bounds,
            start_ticks=bounds[:-1],
            end_ticks=bounds[1:],
        )
        for key, value in expected.items():
            if key not in holder and key not in required:
                continue
            got = holder.get(key)
            if isinstance(value, list):
                types = (int, float) if key == "pts_seconds" else (int,)
                valid = isinstance(got, list) and all(type(n) in types for n in got)
            else:
                valid = type(got) is int or (key == "fps" and type(got) is float)
            if not valid or got != value:
                raise ValueError(f"{key} disagrees with canonical stage clock (变拍时钟不一致)")

    def check_measurements(score, stage, verdict):
        if not isinstance(score, dict):
            raise ValueError("missing v2 measurements")
        kr = score.get("kinematic_reconstruction")
        if not isinstance(kr, dict) or kr.get("applied_to_measured_tracks") is not False:
            raise ValueError("missing or invalid kinematic_reconstruction (测量记录不一致)")
        if kr.get("package_verdict") != verdict or kr.get("merged_source") != merged_branch(verdict):
            raise ValueError("measurement branch disagrees with manifest verdict")
        if score.get("applied_to_measured_tracks") is not False:
            raise ValueError("invalid measurement ownership")
        accounts = score.get("accounts")
        if not isinstance(accounts, dict) or not all(k in accounts for k in ("Pre_Calibration", "Post_L1", "after_local_repair")):
            raise ValueError("measurements missing required accounts")
        if verdict == "FALLBACK_MERGED" and (not isinstance(score.get("reasons"), list) or not score["reasons"]):
            raise ValueError("merged delivery requires fallback reasons")
        if "interaction_quality" in score:
            quality = score["interaction_quality"]
            if not isinstance(quality, dict) or quality.get("applied_to_measured_tracks") is not False:
                raise ValueError("invalid quality measurement ownership")
        check_schedule(kr, stage, required=("package_source_indices",))
        check_schedule(kr.get("temporal_rd"), stage, required=(*_FALLBACK_CLOCK_KEYS, "boundaries_ticks"))
        sampling = kr.get("sampling")
        check_schedule(sampling, stage, required=(*_FALLBACK_CLOCK_KEYS, "indices", "fps"))
        check_schedule(sampling.get("exposure_sheet"), stage, required=(*_FALLBACK_CLOCK_KEYS, "source_indices"))
        if "exposure_sheet" in kr:
            check_schedule(kr["exposure_sheet"], stage)
        for parent in (score, score.get("interaction_quality", {})):
            check_schedule(parent, stage)
            for key in ("temporal_rd", "sampling", "exposure_sheet"):
                if key in parent:
                    check_schedule(parent[key], stage)
            child = parent.get("sampling", {})
            if "exposure_sheet" in child:
                check_schedule(child["exposure_sheet"], stage)
        audit = score.get("interaction_quality", {}).get("interruption")
        if isinstance(audit, dict):
            check_schedule(audit, stage)
            if audit.get("replay") is not None:
                check_schedule(audit["replay"], stage)

    def check_zip_prefixes(files, directories):
        for name in files | directories:
            parts = name.split("/")
            if any("/".join(parts[:i]) in files for i in range(1, len(parts))):
                raise ValueError("file/directory path collision in ZIP")

ASSETS = Path(__file__).resolve().parents[1] / "assets"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def quote(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def number(value, label, minimum=None, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    if minimum is not None and value < minimum:
        raise ValueError(f"{label} must be >= {minimum}")
    if integer and int(value) != value:
        raise ValueError(f"{label} must be an integer")
    return int(value) if integer else value


def resource_root(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", value):
        raise ValueError("resource-root must be a relative slash-separated ASCII identifier path")
    return value


def png_size(data):
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise ValueError("Expected a PNG with an IHDR header")
    width, height = struct.unpack(">II", data[16:24])
    if not width or not height or width * height > 64_000_000:
        raise ValueError("Invalid or oversized PNG dimensions")
    return width, height


def publish(output, files, report):
    output = Path(output).absolute()
    if output.exists() or output.is_symlink():
        raise ValueError(f"Output already exists; select a new staging directory: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}-", dir=output.parent))
    try:
        for name, data in files.items():
            target = temporary / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        (temporary / "handoff.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        if output.exists():
            raise ValueError("Output was created by another process")
        os.rename(temporary, output)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return {**report, "output": str(output.resolve())}


def stage_sprite(spec_path, output, namespace):
    namespace = resource_root(namespace)
    spec_path = Path(spec_path).resolve(strict=True)
    spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    if spec.get("version") != 1:
        raise ValueError("Sprite spec requires version 1")
    if spec.get("sourceFacing") not in ("right", "left"):
        raise ValueError("sourceFacing must be right or left")
    offset = spec.get("offset")
    if not isinstance(offset, list) or len(offset) != 2:
        raise ValueError("offset must explicitly supply [x,y] from the target visual contract")
    offset = [number(v, "offset") for v in offset]
    clips = spec.get("animations")
    if not isinstance(clips, list) or not clips:
        raise ValueError("Supply at least one animation")
    files, sources, ext, sub, animations, records = {}, {}, [], [], [], []
    textures, clip_names, events = {}, set(), {}
    for clip in clips:
        name = clip.get("name", "")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name) or name in clip_names:
            raise ValueError("Animation names must be unique identifiers")
        clip_names.add(name)
        fps = number(clip.get("fps"), "fps", minimum=0.001)
        if not isinstance(clip.get("loop"), bool):
            raise ValueError("Each clip requires an explicit boolean loop")
        provenance = clip.get("source")
        if not isinstance(provenance, dict) or not provenance:
            raise ValueError("Each clip requires source provenance (asset/candidate or local source identity)")
        frames = clip.get("frames")
        if not isinstance(frames, list) or not frames:
            raise ValueError("Each clip requires frames in playback order")
        refs, clip_frames, frame_size = [], [], None
        for frame in frames:
            source = Path(frame["path"])
            source = (spec_path.parent / source).resolve(strict=True) if not source.is_absolute() else source.resolve(strict=True)
            data = source.read_bytes()
            sha = digest(data)
            if frame.get("sha256", "").lower() != sha:
                raise ValueError(f"Missing or changed source SHA-256: {source}")
            width, height = png_size(data)
            sources[str(source)] = sha
            if sha not in textures:
                texture_id = f"tex_{len(textures)}"
                textures[sha] = texture_id
                relative = f"{namespace}/textures/{sha}.png"
                files[relative] = data
                ext.append(f'[ext_resource type="Texture2D" path={quote("res://" + relative)} id={quote(texture_id)}]')
            texture = f'ExtResource({quote(textures[sha])})'
            region = frame.get("region")
            if region is not None:
                if not isinstance(region, list) or len(region) != 4:
                    raise ValueError("region must be [x,y,width,height] in source pixels")
                region = [number(v, "region", minimum=0 if i < 2 else 1, integer=True) for i, v in enumerate(region)]
                x, y, w, h = region
                if x + w > width or y + h > height:
                    raise ValueError("Frame region exceeds source PNG")
                size = (w, h)
                atlas_id = f"atlas_{len(sub)}"
                sub.append(f'[sub_resource type="AtlasTexture" id={quote(atlas_id)}]\natlas = {texture}\nregion = Rect2({x}, {y}, {w}, {h})\nfilter_clip = true')
                texture = f'SubResource({quote(atlas_id)})'
            else:
                size = (width, height)
            if frame_size is not None and frame_size != size:
                raise ValueError("Frame dimensions differ inside one clip; resolve alignment in the asset pipeline")
            frame_size = size
            duration = number(frame.get("duration", 1.0), "relative frame duration", minimum=0.001)
            refs.append('{"duration": %s, "texture": %s}' % (duration, texture))
            clip_frames.append({"source": str(source), "sha256": sha, "region": region, "duration": duration})
        frame_events = clip.get("frameEvents", {})
        if not isinstance(frame_events, dict):
            raise ValueError("frameEvents must map zero-based frame indices to cue names")
        for key, cue in frame_events.items():
            if not re.fullmatch(r"0|[1-9][0-9]*", key) or int(key) >= len(frames) or not isinstance(cue, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", cue):
                raise ValueError("Invalid explicit frame event")
        if frame_events:
            events[name] = frame_events
        animations.append('{"frames": [%s], "loop": %s, "name": &%s, "speed": %s}' % (", ".join(refs), str(clip["loop"]).lower(), quote(name), fps))
        records.append({"name": name, "source": provenance, "fps": fps, "loop": clip["loop"], "size": list(frame_size), "frames": clip_frames, "frameEvents": frame_events})
    initial = spec.get("initialAnimation", clips[0]["name"])
    if initial not in clip_names:
        raise ValueError("initialAnimation is missing from animations")
    frames_path = f"{namespace}/frames.tres"
    files[frames_path] = '[gd_resource type="SpriteFrames" load_steps=%d format=3]\n\n%s\n\n%s\n\n[resource]\nanimations = [%s]\n' % (len(ext) + len(sub) + 1, "\n".join(ext), "\n\n".join(sub), ",\n".join(animations))
    files[f"{namespace}/character_visual.gd"] = (ASSETS / "character_visual.gd").read_bytes()
    files[f"{namespace}/visual.tscn"] = '\n'.join([
        '[gd_scene load_steps=3 format=3]',
        f'[ext_resource type="SpriteFrames" path={quote("res://" + frames_path)} id="frames"]',
        f'[ext_resource type="Script" path={quote("res://" + namespace + "/character_visual.gd")} id="script"]',
        '[node name="Sprite" type="AnimatedSprite2D"]',
        'texture_filter = 1', 'centered = true',
        f'offset = Vector2({offset[0]}, {offset[1]})',
        'sprite_frames = ExtResource("frames")', f'animation = &{quote(initial)}',
        'script = ExtResource("script")',
        f'source_faces_right = {str(spec["sourceFacing"] == "right").lower()}',
        f'frame_events = {quote(events)}', '',
    ])
    report = {"format": "forge-godot-sprite-handoff", "version": 1, "engine": "4.7.x", "resourceRoot": namespace,
              "spriteFrames": "res://" + frames_path, "visualScene": f"res://{namespace}/visual.tscn",
              "sourceFacing": spec["sourceFacing"], "offset": offset, "animations": records,
              "sourceFiles": sources, "engineValidated": False, "modifiesSource": False}
    return publish(output, files, report)


_REQUIRED_EVENT_FILES = frozenset({
    "preview.gif",
    "dual-track.zip",
    "measurements.json",
    "actor-start.png",
    "actor-end.png",
    "prop-start.png",
    "prop-end.png",
})
_REGISTERED_KINDS = frozenset({"character", "prop", "animation", "interactable", "event"})
_V2_CLOCK_KEYS = ("clock_version", "base_hz", "total_ticks", "hold_ticks", "frame_durations")
_V2_CANONICAL_BASE_HZ = 24
_V2_CANONICAL_TOTAL_TICKS = frozenset({24, 48})
_CAPABILITY_KEYS = (
    "dual_tracks_playable",
    "actor_track_status",
    "prop_track_status",
    "uncertainty_semantics",
    "terminal_requires_actor_restore",
)
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_MAX_ZIP_MEMBERS = 24_000
_MAX_ZIP_BYTES = 256 * 1024 * 1024
_MAX_JSON_BYTES = 32 * 1024 * 1024
_MAX_ARCHIVE_ENTRIES = 100
_CHUNK_BYTES = 65_536


def _strict_int(value, label, minimum=None, maximum=None):
    if type(value) is not int:
        raise ValueError(f"{label} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{label} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{label} must be <= {maximum}")
    return value


def _non_empty_str(value, label, max_len):
    if not isinstance(value, str) or not value or len(value) > max_len:
        raise ValueError(f"{label} must be a non-empty string (<= {max_len} chars)")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{label} contains control characters")
    return value


def _reject_host_path_like(value, label):
    if value.startswith("/") or "\\" in value or ".." in value.split("/") or re.match(r"^[A-Za-z]:", value):
        raise ValueError(f"Unsafe or host-path-like {label} rejected: {value!r}")
    return value


def _safe_rel_path(name, *, allow_dir=False):
    if not isinstance(name, str) or not name or "\\" in name or name.startswith("/"):
        raise ValueError(f"Unsafe relative archive path: {name!r}")
    if name.endswith("/"):
        if not allow_dir or name.endswith("//"):
            raise ValueError(f"Unsafe relative archive path: {name!r}")
        trimmed = name[:-1]
    else:
        trimmed = name
    if not trimmed:
        raise ValueError(f"Unsafe relative archive path: {name!r}")
    parts = trimmed.split("/")
    if any(":" in part for part in parts):
        raise ValueError(f"Drive-qualified archive path rejected: {name!r}")
    for part in parts:
        if not part or part in (".", "..") or any(ord(ch) < 32 or ord(ch) == 127 for ch in part):
            raise ValueError(f"Unsafe relative archive path: {name!r}")
    return trimmed


def _local_event_path(name):
    return re.sub(r"^event/[^/]+/", "", name)


def _hash_file_bounded(path, max_bytes):
    size = path.stat().st_size
    if size <= 0 or size > max_bytes:
        raise ValueError(f"Archive size ({size} bytes) exceeds limit ({max_bytes} bytes)")
    h = hashlib.sha256()
    read_total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_BYTES)
            if not chunk:
                break
            read_total += len(chunk)
            if read_total > max_bytes:
                raise ValueError(f"Archive exceeds byte limit ({max_bytes} bytes)")
            h.update(chunk)
    return h.hexdigest()


def _read_safe_zip(source):
    if isinstance(source, (bytes, bytearray)):
        if len(source) > _MAX_ZIP_BYTES:
            raise ValueError("ZIP archive exceeds byte limit")
        zf_input = BytesIO(source)
    else:
        path = Path(source)
        size = path.stat().st_size
        if size <= 0 or size > _MAX_ZIP_BYTES:
            raise ValueError("ZIP archive exceeds byte limit")
        zf_input = path
    try:
        zf = zipfile.ZipFile(zf_input, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Invalid ZIP archive: {exc}") from exc
    members = {}
    seen_files_folded = set()
    seen_dirs_folded = set()
    total_bytes = 0
    with zf:
        infos = zf.infolist()
        if len(infos) > _MAX_ZIP_MEMBERS:
            raise ValueError("ZIP archive exceeds member limit")
        for info in infos:
            # Validate encryption, symlink type, path safety, and collisions on ALL
            # entries (including directory entries) before skipping directories.
            if info.flag_bits & 0x1:
                raise ValueError(f"Encrypted ZIP entry rejected: {info.filename}")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError(f"Symlink ZIP entry rejected: {info.filename}")
            is_dir = info.is_dir()
            rel = _safe_rel_path(info.filename, allow_dir=is_dir)
            norm = unicodedata.normalize("NFC", rel).casefold()
            if is_dir:
                if info.file_size or info.CRC or info.compress_size > 64 or zf.read(info):
                    raise ValueError("ZIP directory contains payload")
                if norm in seen_files_folded or norm in seen_dirs_folded:
                    raise ValueError(f"Duplicate or colliding ZIP directory entry: {info.filename}")
                seen_dirs_folded.add(norm)
                continue
            if rel in members or norm in seen_files_folded or norm in seen_dirs_folded:
                raise ValueError(f"Duplicate or colliding ZIP entry: {rel}")
            if info.file_size < 0 or total_bytes + info.file_size > _MAX_ZIP_BYTES:
                raise ValueError("ZIP archive exceeds expanded byte limit")
            chunks = []
            entry_read = 0
            with zf.open(info, "r") as stream:
                while True:
                    chunk = stream.read(_CHUNK_BYTES)
                    if not chunk:
                        break
                    entry_read += len(chunk)
                    total_bytes += len(chunk)
                    if total_bytes > _MAX_ZIP_BYTES:
                        raise ValueError("ZIP archive exceeds expanded byte limit")
                    chunks.append(chunk)
            if entry_read != info.file_size:
                raise ValueError(f"ZIP entry size mismatch: {rel}")
            members[rel] = b"".join(chunks)
            seen_files_folded.add(norm)
    check_zip_prefixes(seen_files_folded, seen_dirs_folded)
    return members


def _parse_json_bytes(data, label):
    if data is None or len(data) > _MAX_JSON_BYTES:
        raise ValueError(f"Missing or oversized JSON: {label}")
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in {label}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {label}")
    return parsed


def _rgba_image(data, expected_size, label):
    from PIL import Image
    png_size(data)
    try:
        with Image.open(BytesIO(data)) as im:
            if im.format != "PNG":
                raise ValueError(f"{label} must be a PNG")
            if im.size != expected_size:
                raise ValueError(f"{label} dimensions {im.size} do not match stage {expected_size}")
            return im.convert("RGBA")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Unable to decode PNG {label}: {exc}") from exc


def _validate_spritesheet_png(data, stage_size, frame_count, label):
    from PIL import Image
    png_size(data)
    w, h = stage_size
    try:
        with Image.open(BytesIO(data)) as im:
            if im.format != "PNG":
                raise ValueError(f"{label} must be a PNG")
            sw, sh = im.size
            if sw < w or sh < h or (sw % w) != 0 or (sh % h) != 0 or (sw // w) * (sh // h) < frame_count:
                raise ValueError(
                    f"{label} dimensions {(sw, sh)} cannot hold {frame_count} frames of {stage_size}"
                )
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Unable to decode spritesheet PNG {label}: {exc}") from exc


def _validate_preview_gif(data, stage_size, label):
    from PIL import Image
    try:
        with Image.open(BytesIO(data)) as im:
            if im.format != "GIF":
                raise ValueError(f"{label} must be a valid GIF")
            if im.size != stage_size:
                raise ValueError(f"{label} GIF size {im.size} does not match stage {stage_size}")
            n_frames = getattr(im, "n_frames", 1)
            if n_frames < 1:
                raise ValueError(f"{label} GIF has no frames")
            for idx in range(n_frames):
                im.seek(idx)
                im.load()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Unable to decode preview GIF {label}: {exc}") from exc


def _validate_v2_clock(obj, count, label, expected=None):
    if not isinstance(obj, dict):
        raise ValueError(f"{label} must be an object")
    cv = _strict_int(obj.get("clock_version"), f"{label}.clock_version")
    if cv != 1:
        raise ValueError(f"Unsupported clock_version in {label}: {cv}")
    base_hz = _strict_int(obj.get("base_hz"), f"{label}.base_hz", minimum=1, maximum=240)
    if base_hz != _V2_CANONICAL_BASE_HZ:
        raise ValueError(f"{label}.base_hz must be canonical {_V2_CANONICAL_BASE_HZ} Hz, got {base_hz}")
    total_ticks = _strict_int(obj.get("total_ticks"), f"{label}.total_ticks", minimum=1)
    if total_ticks not in _V2_CANONICAL_TOTAL_TICKS:
        raise ValueError(
            f"{label}.total_ticks must be in {sorted(_V2_CANONICAL_TOTAL_TICKS)}, got {total_ticks}"
        )
    hold_ticks = obj.get("hold_ticks")
    frame_durations = obj.get("frame_durations")
    if not isinstance(hold_ticks, list) or len(hold_ticks) != count:
        raise ValueError(f"{label}.hold_ticks must have length {count}")
    if not isinstance(frame_durations, list) or len(frame_durations) != count:
        raise ValueError(f"{label}.frame_durations must have length {count}")
    parsed_holds = []
    for i, (h, d) in enumerate(zip(hold_ticks, frame_durations)):
        hv = _strict_int(h, f"{label}.hold_ticks[{i}]", minimum=1)
        dv = _strict_int(d, f"{label}.frame_durations[{i}]", minimum=1)
        if dv != hv:
            raise ValueError(f"{label}.frame_durations[{i}] ({dv}) must equal hold_ticks[{i}] ({hv})")
        parsed_holds.append(hv)
    if sum(parsed_holds) != total_ticks:
        raise ValueError(f"{label}.total_ticks ({total_ticks}) must equal sum(hold_ticks) ({sum(parsed_holds)})")
    if expected is not None:
        if base_hz != expected["base_hz"] or total_ticks != expected["total_ticks"] or parsed_holds != expected["hold_ticks"]:
            raise ValueError(f"{label} clock fields do not match stage clock")
    return {
        "clock_version": cv,
        "base_hz": base_hz,
        "total_ticks": total_ticks,
        "hold_ticks": parsed_holds,
        "frame_durations": list(parsed_holds),
    }


def _validate_measurements_consistency(score, stage, stage_clock, is_v2, playable):
    source_indices = stage["source_indices"]
    count = len(source_indices)
    iq = score.get("interaction_quality")
    kr = score.get("kinematic_reconstruction")
    audit = iq.get("interruption") if isinstance(iq, dict) else None
    if audit is not None:
        if not isinstance(audit, dict):
            raise ValueError("interaction_quality.interruption must be an object")
        if (
            audit.get("version") != 1
            or audit.get("mode") != "shadow"
            or audit.get("status") != "experimental"
            or audit.get("applied_to_playback") is not False
            or audit.get("applied_to_measured_tracks") is not False
            or not isinstance(audit.get("source_indices"), list)
        ):
            raise ValueError("Invalid interaction_quality.interruption audit metadata")
        sync = audit.get("synchronization")
        action = sync.get("action") if isinstance(sync, dict) else None
        if action != "review":
            replay_obj = audit.get("replay")
            if not (
                not is_v2
                and action in ("ask", "direct")
                and playable
                and isinstance(kr, dict)
                and kr.get("delivered_prop_mode") == "parametric"
                and audit.get("branch") == "parametric"
                and isinstance(replay_obj, dict)
                and replay_obj.get("retained_mpx") is not None
            ):
                raise ValueError("Invalid interaction_quality.interruption synchronization action")

    # Validate source_indices parity across measurements
    index_locations = []
    if isinstance(iq, dict):
        index_locations.append(("interaction_quality.source_indices", iq.get("source_indices")))
    if isinstance(kr, dict):
        index_locations.append(("kinematic_reconstruction.package_source_indices", kr.get("package_source_indices")))
    if isinstance(audit, dict):
        index_locations.append(("interaction_quality.interruption.source_indices", audit.get("source_indices")))
        if audit.get("replay") is not None:
            if not isinstance(audit.get("replay"), dict):
                raise ValueError("interaction_quality.interruption.replay must be an object")
            index_locations.append(("interaction_quality.interruption.replay.source_indices", audit["replay"].get("source_indices")))

    # Collect every measurement sub-object that may carry temporal clock or exposure sheet fields
    clock_holders = [("measurements", score)]
    for key in ("exposure_sheet", "temporal_rd"):
        if isinstance(score.get(key), dict):
            clock_holders.append((f"measurements.{key}", score[key]))
    if isinstance(kr, dict):
        clock_holders.append(("kinematic_reconstruction", kr))
        if isinstance(kr.get("sampling"), dict):
            clock_holders.append(("kinematic_reconstruction.sampling", kr["sampling"]))
            if isinstance(kr["sampling"].get("exposure_sheet"), dict):
                clock_holders.append(("kinematic_reconstruction.sampling.exposure_sheet", kr["sampling"]["exposure_sheet"]))
    if isinstance(iq, dict):
        clock_holders.append(("interaction_quality", iq))
        if isinstance(iq.get("sampling"), dict):
            clock_holders.append(("interaction_quality.sampling", iq["sampling"]))
            if isinstance(iq["sampling"].get("exposure_sheet"), dict):
                clock_holders.append(("interaction_quality.sampling.exposure_sheet", iq["sampling"]["exposure_sheet"]))

    for holder_label, holder in clock_holders:
        if "source_indices" in holder and holder_label not in ("interaction_quality",):
            index_locations.append((f"{holder_label}.source_indices", holder.get("source_indices")))
        has_clock = any(k in holder for k in _V2_CLOCK_KEYS)
        if not has_clock:
            continue
        if not is_v2:
            raise ValueError(f"coip-dual-track-v1 measurements must not carry v2 clock fields ({holder_label})")
        for key in _V2_CLOCK_KEYS:
            if key in holder and holder[key] != stage_clock[key]:
                raise ValueError(f"{holder_label}.{key} disagrees with canonical stage clock")

    for loc_label, indices in index_locations:
        if indices is not None:
            if not isinstance(indices, list) or len(indices) != count or any(type(v) is not int or v != source_indices[i] for i, v in enumerate(indices)):
                raise ValueError(f"{loc_label} disagrees with stage.source_indices")


def _build_sprite_frames_tres(namespace, anims, textures_by_sha):
    ext = []
    sha_to_id = {}
    anim_lines = []
    for anim in anims:
        refs = []
        for frame_sha, duration in anim["frames"]:
            if frame_sha not in sha_to_id:
                tex_id = f"tex_{len(sha_to_id)}"
                sha_to_id[frame_sha] = tex_id
                rel = textures_by_sha[frame_sha]
                ext.append(f'[ext_resource type="Texture2D" path={quote("res://" + rel)} id={quote(tex_id)}]')
            refs.append('{"duration": %s, "texture": ExtResource(%s)}' % (duration, quote(sha_to_id[frame_sha])))
        anim_lines.append(
            '{"frames": [%s], "loop": %s, "name": &%s, "speed": %s}'
            % (", ".join(refs), str(bool(anim["loop"])).lower(), quote(anim["name"]), anim["speed"])
        )
    header = f'[gd_resource type="SpriteFrames" load_steps={len(ext) + 1} format=3]'
    return header + "\n\n" + "\n".join(ext) + "\n\n[resource]\nanimations = [" + ",\n".join(anim_lines) + "]\n"


def _validate_archive_entry(entry):
    """Validate declarations for every kind before resolving the selected event."""
    for key in ("title", "label"):
        if key in entry:
            _non_empty_str(entry[key], f"entry.{key}", 1000)
    for key in ("metadata", "provenance"):
        if key in entry and not isinstance(entry[key], dict):
            raise ValueError(f"entry.{key} must be an object")
    if "sourceIdentity" in entry and not isinstance(entry["sourceIdentity"], dict):
        _non_empty_str(entry["sourceIdentity"], "entry.sourceIdentity", 1000)
    version = entry.get("sourceVersion")
    if version is not None and not (
        isinstance(version, str) and len(version) <= 500
        or type(version) is int
        or type(version) is float and math.isfinite(version)
    ):
        raise ValueError("Invalid entry.sourceVersion")
    files = entry.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= 22000:
        raise ValueError("Outer manifest entry requires 1..22000 files")
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("Outer file entry must be an object")
        path = _safe_rel_path(_non_empty_str(item.get("path"), "entry.file.path", 500))
        _non_empty_str(item.get("role"), f"{path}.role", 100)
        _non_empty_str(item.get("mime"), f"{path}.mime", 100)
        _strict_int(item.get("bytes"), f"{path}.bytes", minimum=0, maximum=512 * 1024 * 1024)
        if not isinstance(item.get("sha256"), str) or not _SHA256_RE.fullmatch(item["sha256"]):
            raise ValueError(f"Invalid sha256 in outer manifest for {path}")


def stage_event(archive_path, output, namespace, entry_key=None):
    from PIL import Image

    namespace = resource_root(namespace)
    archive_path = Path(archive_path).resolve(strict=True)
    archive_sha = _hash_file_bounded(archive_path, _MAX_ZIP_BYTES)
    outer_members = _read_safe_zip(archive_path)
    outer_manifest = _parse_json_bytes(outer_members.get("forge-assets.json"), "forge-assets.json")
    if outer_manifest.get("format") != "forge-asset-archive" or type(outer_manifest.get("version")) is not int or outer_manifest.get("version") != 1:
        raise ValueError("Outer archive must declare format='forge-asset-archive' and integer version=1")
    package_id = _reject_host_path_like(
        _non_empty_str(outer_manifest.get("packageId"), "forge-assets.json.packageId", 200),
        "packageId",
    )
    if not re.fullmatch(r"(?:archive:)?[A-Za-z0-9][A-Za-z0-9._-]*", package_id):
        raise ValueError("Unsafe packageId")
    _non_empty_str(outer_manifest.get("exportedAt"), "forge-assets.json.exportedAt", 100)
    entries = outer_manifest.get("entries")
    if not isinstance(entries, list) or not (1 <= len(entries) <= _MAX_ARCHIVE_ENTRIES):
        raise ValueError(f"Outer forge-assets.json must contain 1..{_MAX_ARCHIVE_ENTRIES} entries")
    seen_keys = set()
    event_entries = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Outer manifest entry must be an object")
        key_val = _non_empty_str(entry.get("key"), "entry.key", 500)
        kind_val = entry.get("kind")
        if not isinstance(kind_val, str) or kind_val not in _REGISTERED_KINDS:
            raise ValueError(f"Unregistered outer manifest entry kind: {kind_val!r}")
        if key_val in seen_keys:
            raise ValueError(f"Duplicate outer manifest entry key: {key_val}")
        seen_keys.add(key_val)
        _validate_archive_entry(entry)
        if kind_val == "event":
            event_entries.append(entry)
    if entry_key is not None:
        matched = [e for e in event_entries if e["key"] == entry_key]
        if len(matched) != 1:
            raise ValueError(f"Event entry not found in outer archive: {entry_key}")
        selected_entry = matched[0]
    else:
        if len(event_entries) != 1:
            raise ValueError(f"Expected exactly 1 event entry in outer archive, found {len(event_entries)}")
        selected_entry = event_entries[0]

    raw_entry_key = _reject_host_path_like(selected_entry["key"], "entry.key")
    entry_id = f"event-{digest(raw_entry_key.encode('utf-8'))[:16]}"

    entry_files = selected_entry.get("files")
    if not isinstance(entry_files, list) or len(entry_files) != len(_REQUIRED_EVENT_FILES):
        raise ValueError("Outer event entry must declare exactly 7 required event files")
    outer_event = {}
    seen_entry_paths = set()
    seen_local_folded = set()
    for item in entry_files:
        rel_path, expected_bytes, expected_sha = item["path"], item["bytes"], item["sha256"]
        local = _safe_rel_path(_local_event_path(rel_path))
        folded = unicodedata.normalize("NFC", local).lower()
        if rel_path in seen_entry_paths or folded in seen_local_folded:
            raise ValueError(f"Duplicate outer event file: {rel_path}")
        seen_entry_paths.add(rel_path)
        seen_local_folded.add(folded)
        raw = outer_members.get(rel_path)
        if raw is None or len(raw) != expected_bytes or digest(raw) != expected_sha:
            raise ValueError(f"Outer event file missing, size mismatch, or SHA-256 mismatch: {rel_path}")
        outer_event[local] = raw
    if set(outer_event.keys()) != _REQUIRED_EVENT_FILES:
        raise ValueError(f"Outer event entry files must match exact 7-file contract, got {sorted(outer_event.keys())}")

    inner_members = _read_safe_zip(outer_event["dual-track.zip"])
    seen_inner = {"manifest.json"}

    def get_ref(ref, prefix=""):
        if not isinstance(ref, dict) or not isinstance(ref.get("path"), str) or not isinstance(ref.get("sha256"), str):
            raise ValueError("Invalid FileRef inside dual-track.zip")
        rel = _safe_rel_path(prefix + _safe_rel_path(ref["path"]))
        if rel in seen_inner:
            raise ValueError(f"Duplicate reference inside dual-track.zip: {rel}")
        raw = inner_members.get(rel)
        if raw is None or digest(raw) != ref["sha256"].lower():
            raise ValueError(f"Missing or SHA-256 mismatched member in dual-track.zip: {rel}")
        seen_inner.add(rel)
        return raw

    contract = _parse_json_bytes(inner_members.get("manifest.json"), "dual-track.zip:manifest.json")
    score = _parse_json_bytes(outer_event["measurements.json"], "measurements.json")

    fmt = contract.get("format")
    if fmt not in ("coip-dual-track-v1", "coip-dual-track-v2"):
        raise ValueError(f"Unsupported event package format: {fmt!r}")
    is_v2 = fmt == "coip-dual-track-v2"
    verdict = contract.get("verdict")
    if verdict not in ("PASS_DUAL_TRACK", "FALLBACK_MERGED"):
        raise ValueError(f"Invalid event verdict: {verdict!r}")
    if contract.get("applied_to_measured_tracks") is not False or score.get("applied_to_measured_tracks") is not False:
        raise ValueError("applied_to_measured_tracks must be false")
    kr = score.get("kinematic_reconstruction")
    if kr is not None:
        if not isinstance(kr, dict) or kr.get("applied_to_measured_tracks") is not False:
            raise ValueError("kinematic_reconstruction.applied_to_measured_tracks must be false")
        if kr.get("package_verdict") is not None and kr.get("package_verdict") != verdict:
            raise ValueError("kinematic_reconstruction.package_verdict disagrees with manifest verdict")
    iq = score.get("interaction_quality")
    if iq is not None and (not isinstance(iq, dict) or iq.get("applied_to_measured_tracks") is not False):
        raise ValueError("interaction_quality.applied_to_measured_tracks must be false")
    if "merged_source" in contract:
        ms = contract["merged_source"]
        if ms not in ("recomposited_dual_tracks", "purified_merged_fallback", "legacy_observed_foreground"):
            raise ValueError(f"Invalid merged_source: {ms!r}")
        if ms == "recomposited_dual_tracks" and verdict != "PASS_DUAL_TRACK":
            raise ValueError("recomposited_dual_tracks requires PASS_DUAL_TRACK")
        if ms == "purified_merged_fallback" and verdict != "FALLBACK_MERGED":
            raise ValueError("purified_merged_fallback requires FALLBACK_MERGED")
    accounts = score.get("accounts")
    if not isinstance(accounts, dict) or not all(k in accounts for k in ("Pre_Calibration", "Post_L1", "after_local_repair")):
        raise ValueError("measurements.json missing required accounts")
    if verdict == "FALLBACK_MERGED":
        reasons = score.get("reasons")
        if not isinstance(reasons, list) or not reasons:
            raise ValueError("FALLBACK_MERGED requires non-empty reasons in measurements.json")

    playable = verdict == "PASS_DUAL_TRACK"
    has_any_cap = any(k in contract for k in _CAPABILITY_KEYS)
    if is_v2 and not all(k in contract for k in _CAPABILITY_KEYS):
        raise ValueError("coip-dual-track-v2 requires all explicit capability fields")
    explicit_caps = is_v2 or has_any_cap
    if explicit_caps:
        if contract.get("dual_tracks_playable") is not playable or contract.get("terminal_requires_actor_restore") is not True:
            raise ValueError("Inconsistent capability flags in manifest.json")
        if contract.get("uncertainty_semantics") != "ownership_audit_only":
            raise ValueError("uncertainty_semantics must be 'ownership_audit_only'")

    stage = _parse_json_bytes(get_ref(contract.get("S")), "stage.json")
    size = stage.get("size")
    if not isinstance(size, list) or len(size) != 2:
        raise ValueError("stage.size must be [width, height]")
    width = _strict_int(size[0], "stage.size[0]", minimum=1, maximum=1024)
    height = _strict_int(size[1], "stage.size[1]", minimum=1, maximum=1024)
    stage_size = (width, height)

    source_indices = stage.get("source_indices")
    pts_seconds = stage.get("pts_seconds")
    if not isinstance(source_indices, list) or not (1 <= len(source_indices) <= 256):
        raise ValueError("stage.source_indices must have 1..256 entries")
    count = len(source_indices)
    if not isinstance(pts_seconds, list) or len(pts_seconds) != count:
        raise ValueError("stage.pts_seconds length must match stage.source_indices")
    for i in range(count):
        si = _strict_int(source_indices[i], f"stage.source_indices[{i}]", minimum=0)
        pt = number(pts_seconds[i], f"stage.pts_seconds[{i}]", minimum=0.0)
        if i > 0:
            if is_v2:
                if si <= source_indices[i - 1] or pt <= pts_seconds[i - 1]:
                    raise ValueError("coip-dual-track-v2 requires strictly increasing source_indices and pts_seconds")
            else:
                if si < source_indices[i - 1] or pt < pts_seconds[i - 1]:
                    raise ValueError("stage source_indices and pts_seconds must be non-decreasing")
                if (si == source_indices[i - 1]) != (pt == pts_seconds[i - 1]):
                    raise ValueError("stage source_indices and pts_seconds tie mismatch")

    stage_fps = float(number(stage.get("fps"), "stage.fps", minimum=0.001))
    if stage_fps > 240.0:
        raise ValueError("stage.fps must be <= 240")
    origin_start = stage.get("actor_origin_start")
    origin_end = stage.get("actor_origin_end")
    actor_delta = stage.get("actor_delta")
    if not (isinstance(origin_start, list) and len(origin_start) == 2 and isinstance(origin_end, list) and len(origin_end) == 2 and isinstance(actor_delta, list) and len(actor_delta) == 2):
        raise ValueError("stage actor origins and actor_delta must be 2-element integer arrays")
    actor_delta = [_strict_int(actor_delta[i], f"actor_delta[{i}]") for i in range(2)]
    for i in range(2):
        s_val = _strict_int(origin_start[i], f"actor_origin_start[{i}]")
        e_val = _strict_int(origin_end[i], f"actor_origin_end[{i}]")
        if actor_delta[i] != e_val - s_val:
            raise ValueError("stage.actor_delta disagrees with actor_origin_end - actor_origin_start")

    if is_v2:
        stage_clock = _validate_v2_clock(stage, count, "stage.json")
        if contract.get("merged_source") != merged_branch(verdict):
            raise ValueError("merged_source disagrees with v2 verdict")
        if stage_fps != float(stage_clock["base_hz"]):
            raise ValueError("stage.fps must equal stage.base_hz (24) in coip-dual-track-v2")
        check_schedule(stage, stage, required=("fps",))
        check_schedule(contract, stage, required=_V2_CLOCK_KEYS)
        speed_hz = float(stage_clock["base_hz"])
        hold_ticks = list(stage_clock["hold_ticks"])
        total_ticks = stage_clock["total_ticks"]
        clock_version = stage_clock["clock_version"]
    else:
        if any(k in contract for k in _V2_CLOCK_KEYS) or any(k in stage for k in _V2_CLOCK_KEYS):
            raise ValueError("coip-dual-track-v1 must not mix coip-dual-track-v2 clock fields")
        stage_clock = None
        speed_hz = float(stage_fps)
        hold_ticks = [1] * count
        total_ticks = count
        clock_version = 0

    _validate_measurements_consistency(score, stage, stage_clock, is_v2, playable)
    if is_v2:
        check_measurements(score, stage, verdict)

    _rgba_image(get_ref(stage.get("sweep")), stage_size, "sweep.png")
    expected_playback_sweep = None
    if "sweep_regions" in stage:
        regions = stage["sweep_regions"]
        if not isinstance(regions, dict) or set(regions.keys()) != {"observed", "clean_native", "playback"} or regions.get("observed") != "sweep":
            raise ValueError("Invalid stage.sweep_regions")
        if stage["sweep"].get("path") != "sweep.png":
            raise ValueError("stage.sweep.path must be 'sweep.png' when sweep_regions is present")
        for key in ("clean_native", "playback"):
            ref = regions.get(key)
            if not isinstance(ref, dict) or ref.get("path") != f"sweep-{key}.png":
                raise ValueError(f"Invalid sweep_regions.{key}")
            raw_mask = get_ref(ref)
            png_size(raw_mask)
            with Image.open(BytesIO(raw_mask)) as mask_im:
                if mask_im.format != "PNG" or mask_im.mode != "L" or mask_im.size != stage_size:
                    raise ValueError(f"sweep-{key}.png must be 1-channel L PNG matching stage size")
                mask_bytes = mask_im.tobytes()
                if any(b not in (0, 255) for b in mask_bytes):
                    raise ValueError(f"sweep-{key}.png must be binary 0/255")
                if key == "playback":
                    expected_playback_sweep = mask_bytes

    uncertainty = contract.get("uncertainty")
    if not isinstance(uncertainty, list) or len(uncertainty) != count:
        raise ValueError("manifest.uncertainty length must match frame count")
    for i, uref in enumerate(uncertainty):
        _rgba_image(get_ref(uref), stage_size, f"uncertainty[{i}]")

    terminal_bytes = get_ref(contract.get("P_S1"))
    terminal_img = _rgba_image(terminal_bytes, stage_size, "P_S1")
    for anchor_name in ("actor-start.png", "actor-end.png", "prop-start.png", "prop-end.png"):
        _rgba_image(outer_event[anchor_name], stage_size, anchor_name)
    prop_end_img = _rgba_image(outer_event["prop-end.png"], stage_size, "prop-end.png")
    if terminal_img.tobytes() != prop_end_img.tobytes():
        raise ValueError("Terminal prop P_S1 pixels do not match outer prop-end.png")

    role_tracks = [("F_A", "actor"), ("F_P", "prop"), ("merged_comparator", "merged")]
    if "raw_observed_comparator" in contract:
        role_tracks.append(("raw_observed_comparator", "raw_observed"))

    role_frame_bytes = {}
    actual_playback_sweep = bytearray(width * height) if expected_playback_sweep is not None else None
    expected_role_format = "coip-role-playback-v2" if is_v2 else "coip-role-playback-v1"
    for key, role in role_tracks:
        ref = contract.get(key)
        if not isinstance(ref, dict) or ref.get("path") != f"{role}/manifest.json":
            raise ValueError(f"Invalid role track reference for {key}")
        track = _parse_json_bytes(get_ref(ref), f"{role}/manifest.json")
        if (
            track.get("role") != role
            or track.get("format") != expected_role_format
            or track.get("width") != width
            or track.get("height") != height
            or float(number(track.get("fps"), f"{role}.fps", minimum=0.001)) != stage_fps
            or not isinstance(track.get("frames"), list)
            or len(track["frames"]) != count
        ):
            raise ValueError(f"Invalid role manifest header for {role} (expected format {expected_role_format})")
        if is_v2:
            _validate_v2_clock(track, count, f"{role}/manifest.json", expected=stage_clock)
            check_schedule(track, stage, required=(*_V2_CLOCK_KEYS, "fps"))
        elif any(k in track for k in _V2_CLOCK_KEYS):
            raise ValueError(f"coip-dual-track-v1 role {role} must not carry v2 clock fields")

        frames_out = []
        nonempty = False
        check_plane = explicit_caps and role in ("actor", "prop")
        for i, fref in enumerate(track["frames"]):
            expected_rel = f"frames/{i + 1:04d}.png"
            if not isinstance(fref, dict) or fref.get("path") != expected_rel:
                raise ValueError(f"Out-of-order or invalid frame path in {role}: expected {expected_rel}")
            fbytes = get_ref(fref, prefix=f"{role}/")
            fimg = _rgba_image(fbytes, stage_size, f"{role}/{expected_rel}")
            alpha_bytes = fimg.getchannel("A").tobytes()
            if actual_playback_sweep is not None and role == "merged":
                for p, a in enumerate(alpha_bytes):
                    if a:
                        actual_playback_sweep[p] = 255
            if check_plane and not nonempty and any(alpha_bytes):
                nonempty = True
            frames_out.append(fbytes)
        if check_plane:
            if playable and not nonempty:
                raise ValueError(f"PASS_DUAL_TRACK {role} track cannot be empty")
            expected_status = "playable" if playable else ("diagnostic_only" if nonempty else "empty_placeholder")
            if contract.get(f"{role}_track_status") != expected_status:
                raise ValueError(f"{role}_track_status mismatch: expected {expected_status}")
        sheet_bytes = get_ref(track.get("spritesheet"), prefix=f"{role}/")
        _validate_spritesheet_png(sheet_bytes, stage_size, count, f"{role}/spritesheet.png")
        preview_bytes = get_ref(track.get("preview"), prefix=f"{role}/")
        _validate_preview_gif(preview_bytes, stage_size, f"{role}/preview.gif")
        if role == "merged" and preview_bytes != outer_event["preview.gif"]:
            raise ValueError("merged/preview.gif does not match outer preview.gif")
        role_frame_bytes[role] = frames_out

    if expected_playback_sweep is not None and bytes(actual_playback_sweep) != expected_playback_sweep:
        raise ValueError("sweep-playback.png does not match actual merged track alpha union")
    if seen_inner != set(inner_members.keys()):
        extra = sorted(set(inner_members.keys()) - seen_inner)
        raise ValueError(f"Unreferenced stray members inside dual-track.zip: {extra}")

    # Stage Godot 4.7 resources atomically under <output>/<namespace>/
    files = {}
    textures_by_sha = {}

    def register_texture(png_bytes):
        sha = digest(png_bytes)
        if sha not in textures_by_sha:
            rel = f"{namespace}/textures/{sha}.png"
            textures_by_sha[sha] = rel
            files[rel] = png_bytes
        return sha

    actor_start_sha = register_texture(outer_event["actor-start.png"])
    prop_start_sha = register_texture(outer_event["prop-start.png"])
    prop_terminal_sha = register_texture(terminal_bytes)
    merged_shas = [register_texture(b) for b in role_frame_bytes["merged"]]

    actor_anims = [{"name": "idle", "loop": False, "speed": 1.0, "frames": [(actor_start_sha, 1.0)]}]
    prop_anims = [
        {"name": "confirmed", "loop": False, "speed": 1.0, "frames": [(prop_start_sha, 1.0)]},
        {"name": "terminal", "loop": False, "speed": 1.0, "frames": [(prop_terminal_sha, 1.0)]},
    ]
    merged_anims = [{
        "name": "event",
        "loop": False,
        "speed": speed_hz,
        "frames": [(sha, float(h)) for sha, h in zip(merged_shas, hold_ticks)],
    }]

    if playable:
        # Only PASS_DUAL_TRACK wires actor/prop event frames into playable SpriteFrames.
        actor_shas = [register_texture(b) for b in role_frame_bytes["actor"]]
        prop_shas = [register_texture(b) for b in role_frame_bytes["prop"]]
        actor_anims.append({
            "name": "event",
            "loop": False,
            "speed": speed_hz,
            "frames": [(sha, float(h)) for sha, h in zip(actor_shas, hold_ticks)],
        })
        prop_anims.append({
            "name": "event",
            "loop": False,
            "speed": speed_hz,
            "frames": [(sha, float(h)) for sha, h in zip(prop_shas, hold_ticks)],
        })

    actor_frames_path = f"{namespace}/actor_frames.tres"
    prop_frames_path = f"{namespace}/prop_frames.tres"
    merged_frames_path = f"{namespace}/merged_frames.tres"
    player_script_path = f"{namespace}/coip_event_player.gd"
    event_scene_path = f"{namespace}/event.tscn"
    event_manifest_path = f"{namespace}/event_manifest.json"

    files[actor_frames_path] = _build_sprite_frames_tres(namespace, actor_anims, textures_by_sha)
    files[prop_frames_path] = _build_sprite_frames_tres(namespace, prop_anims, textures_by_sha)
    files[merged_frames_path] = _build_sprite_frames_tres(namespace, merged_anims, textures_by_sha)
    files[player_script_path] = (ASSETS / "coip_event_player.gd").read_bytes()

    hold_ticks_godot = ", ".join(str(h) for h in hold_ticks)
    base_hz_int = stage_clock["base_hz"] if is_v2 else max(1, int(round(speed_hz)))
    files[event_scene_path] = "\n".join([
        "[gd_scene load_steps=5 format=3]",
        f'[ext_resource type="Script" path={quote("res://" + player_script_path)} id="player_script"]',
        f'[ext_resource type="SpriteFrames" path={quote("res://" + prop_frames_path)} id="prop_frames"]',
        f'[ext_resource type="SpriteFrames" path={quote("res://" + actor_frames_path)} id="actor_frames"]',
        f'[ext_resource type="SpriteFrames" path={quote("res://" + merged_frames_path)} id="merged_frames"]',
        "",
        '[node name="CoipEvent" type="Node2D"]',
        'script = ExtResource("player_script")',
        f"event_format = {quote(fmt)}",
        f"verdict = {quote(verdict)}",
        f"dual_tracks_playable = {str(playable).lower()}",
        f"clock_version = {clock_version}",
        f"base_hz = {base_hz_int}",
        f"playback_fps = {repr(float(speed_hz))}",
        f"total_ticks = {total_ticks}",
        f"hold_ticks = PackedInt32Array({hold_ticks_godot})",
        f"actor_delta = Vector2i({actor_delta[0]}, {actor_delta[1]})",
        f"stage_size = Vector2i({width}, {height})",
        "auto_advance = false",
        "",
        '[node name="PropLayer" type="AnimatedSprite2D" parent="."]',
        "z_index = 0",
        "z_as_relative = true",
        "texture_filter = 1",
        "centered = false",
        'sprite_frames = ExtResource("prop_frames")',
        'animation = &"confirmed"',
        "",
        '[node name="InsertedLayer" type="Node2D" parent="."]',
        "z_index = 0",
        "z_as_relative = true",
        "",
        '[node name="ActorLayer" type="AnimatedSprite2D" parent="."]',
        "z_index = 2",
        "z_as_relative = true",
        "texture_filter = 1",
        "centered = false",
        'sprite_frames = ExtResource("actor_frames")',
        'animation = &"idle"',
        "",
        '[node name="MergedLayer" type="AnimatedSprite2D" parent="."]',
        "visible = false",
        "z_index = 0",
        "z_as_relative = true",
        "texture_filter = 1",
        "centered = false",
        'sprite_frames = ExtResource("merged_frames")',
        'animation = &"event"',
        "",
    ])

    cumulative = [0]
    acc = 0
    for h in hold_ticks:
        acc += h
        cumulative.append(acc)

    safe_archive_name = re.sub(r"[^A-Za-z0-9._-]", "_", archive_path.name)[:120] or "event-archive.zip"
    clock_report = {
        "clock_version": clock_version,
        "playback_fps": float(speed_hz),
        "total_ticks": total_ticks,
        "hold_ticks": hold_ticks,
        "frame_durations": list(hold_ticks),
        "cumulative_tick_boundaries": cumulative,
        "duration_seconds": total_ticks / float(speed_hz),
    }
    if is_v2:
        clock_report["base_hz"] = stage_clock["base_hz"]

    event_manifest = {
        "format": "forge-godot-coip-event-manifest",
        "version": 1,
        "eventFormat": fmt,
        "verdict": verdict,
        "dualTracksPlayable": playable,
        "diagnosticTracksIsolated": not playable,
        "resourceRoot": namespace,
        "packageId": package_id,
        "entryId": entry_id,
        "sourceArchiveName": safe_archive_name,
        "sourceArchiveSha256": archive_sha,
        "stageSize": [width, height],
        "actorDelta": actor_delta,
        "zOrder": {"prop": 0, "inserted": 1, "actor": 2},
        "clock": clock_report,
        "resources": {
            "eventScene": "res://" + event_scene_path,
            "playerScript": "res://" + player_script_path,
            "actorFrames": "res://" + actor_frames_path,
            "propFrames": "res://" + prop_frames_path,
            "mergedFrames": "res://" + merged_frames_path,
        },
    }
    files[event_manifest_path] = json.dumps(event_manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n"

    report = {
        "format": "forge-godot-event-handoff",
        "version": 1,
        "engine": "4.7.2",
        "resourceRoot": namespace,
        "packageId": package_id,
        "entryId": entry_id,
        "eventFormat": fmt,
        "verdict": verdict,
        "dualTracksPlayable": playable,
        "sourceArchiveName": safe_archive_name,
        "sourceArchiveSha256": archive_sha,
        "eventScene": "res://" + event_scene_path,
        "eventManifest": "res://" + event_manifest_path,
        "spriteFrames": {
            "actor": "res://" + actor_frames_path,
            "prop": "res://" + prop_frames_path,
            "merged": "res://" + merged_frames_path,
        },
        "clock": clock_report,
        "zOrder": event_manifest["zOrder"],
        "engineValidated": False,
        "modifiesSource": False,
    }
    return publish(output, files, report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("sprite")
    command.add_argument("input", help="Sprite input JSON")
    command.add_argument("--output", required=True, help="NEW staging directory, not the target game root")
    command.add_argument("--resource-root", required=True, help="Resource namespace inside the eventual game")
    event_cmd = sub.add_parser("event")
    event_cmd.add_argument("input", help="Outer 7-file Forge event archive (.zip)")
    event_cmd.add_argument("--output", required=True, help="NEW staging directory, not the target game root")
    event_cmd.add_argument("--resource-root", required=True, help="Resource namespace inside the eventual game")
    event_cmd.add_argument("--entry", default=None, help="Optional event entry key if outer archive contains multiple events")
    args = parser.parse_args()
    try:
        if args.command == "sprite":
            result = stage_sprite(args.input, args.output, args.resource_root)
        else:
            result = stage_event(args.input, args.output, args.resource_root, entry_key=args.entry)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(1, f"Asset staging failed: {exc}\n")
