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
import tempfile
import unicodedata
import zipfile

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
_V2_CLOCK_KEYS = ("clock_version", "base_hz", "total_ticks", "hold_ticks", "frame_durations")
_CAPABILITY_KEYS = (
    "dual_tracks_playable",
    "actor_track_status",
    "prop_track_status",
    "uncertainty_semantics",
    "terminal_requires_actor_restore",
)
_MAX_ZIP_MEMBERS = 24_000
_MAX_ZIP_BYTES = 256 * 1024 * 1024
_MAX_JSON_BYTES = 32 * 1024 * 1024


def _strict_int(value, label, minimum=None, maximum=None):
    if type(value) is not int:
        raise ValueError(f"{label} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{label} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{label} must be <= {maximum}")
    return value


def _safe_rel_path(name):
    if not isinstance(name, str) or not name or "\\" in name or name.startswith("/") or name.endswith("/"):
        raise ValueError(f"Unsafe relative archive path: {name!r}")
    parts = name.split("/")
    for part in parts:
        if not part or part in (".", "..") or any(ord(ch) < 32 or ord(ch) == 127 for ch in part):
            raise ValueError(f"Unsafe relative archive path: {name!r}")
    return name


def _local_event_path(name):
    return re.sub(r"^event/[^/]+/", "", name)


def _read_safe_zip(source):
    try:
        zf = zipfile.ZipFile(BytesIO(source) if isinstance(source, (bytes, bytearray)) else source, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Invalid ZIP archive: {exc}") from exc
    members = {}
    folded = set()
    total_bytes = 0
    with zf:
        infos = zf.infolist()
        if len(infos) > _MAX_ZIP_MEMBERS:
            raise ValueError("ZIP archive exceeds member limit")
        for info in infos:
            if info.is_dir():
                continue
            if info.flag_bits & 0x1:
                raise ValueError(f"Encrypted ZIP entry rejected: {info.filename}")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError(f"Symlink ZIP entry rejected: {info.filename}")
            rel = _safe_rel_path(info.filename)
            norm = unicodedata.normalize("NFC", rel).lower()
            if rel in members or norm in folded:
                raise ValueError(f"Duplicate or colliding ZIP entry: {rel}")
            if info.file_size < 0 or total_bytes + info.file_size > _MAX_ZIP_BYTES:
                raise ValueError("ZIP archive exceeds expanded byte limit")
            data = zf.read(info)
            if len(data) != info.file_size:
                raise ValueError(f"ZIP entry size mismatch: {rel}")
            total_bytes += len(data)
            if total_bytes > _MAX_ZIP_BYTES:
                raise ValueError("ZIP archive exceeds expanded byte limit")
            members[rel] = data
            folded.add(norm)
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


def _validate_v2_clock(obj, count, label, expected=None):
    if not isinstance(obj, dict):
        raise ValueError(f"{label} must be an object")
    cv = _strict_int(obj.get("clock_version"), f"{label}.clock_version")
    if cv != 1:
        raise ValueError(f"Unsupported clock_version in {label}: {cv}")
    base_hz = _strict_int(obj.get("base_hz"), f"{label}.base_hz", minimum=1, maximum=240)
    total_ticks = _strict_int(obj.get("total_ticks"), f"{label}.total_ticks", minimum=1)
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


def stage_event(archive_path, output, namespace, entry_key=None):
    from PIL import Image

    namespace = resource_root(namespace)
    archive_path = Path(archive_path).resolve(strict=True)
    archive_bytes = archive_path.read_bytes()
    archive_sha = digest(archive_bytes)
    outer_members = _read_safe_zip(archive_bytes)
    outer_manifest = _parse_json_bytes(outer_members.get("forge-assets.json"), "forge-assets.json")
    if outer_manifest.get("format") != "forge-asset-archive" or outer_manifest.get("version") != 1:
        raise ValueError("Outer archive must declare format='forge-asset-archive' and version=1")
    entries = outer_manifest.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("Outer forge-assets.json must contain non-empty entries")
    seen_keys = set()
    event_entries = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("key"), str) or not entry["key"]:
            raise ValueError("Each outer manifest entry requires a non-empty string key")
        if entry["key"] in seen_keys:
            raise ValueError(f"Duplicate outer manifest entry key: {entry['key']}")
        seen_keys.add(entry["key"])
        if entry.get("kind") == "event":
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

    entry_files = selected_entry.get("files")
    if not isinstance(entry_files, list) or len(entry_files) != len(_REQUIRED_EVENT_FILES):
        raise ValueError("Outer event entry must declare exactly 7 required event files")
    outer_event = {}
    seen_entry_paths = set()
    seen_local_folded = set()
    for item in entry_files:
        if not isinstance(item, dict):
            raise ValueError("Outer event file entry must be an object")
        rel_path = _safe_rel_path(item.get("path"))
        local = _safe_rel_path(_local_event_path(rel_path))
        folded = unicodedata.normalize("NFC", local).lower()
        if rel_path in seen_entry_paths or folded in seen_local_folded:
            raise ValueError(f"Duplicate outer event file: {rel_path}")
        seen_entry_paths.add(rel_path)
        seen_local_folded.add(folded)
        raw = outer_members.get(rel_path)
        expected_bytes = _strict_int(item.get("bytes"), f"{rel_path}.bytes", minimum=0)
        expected_sha = item.get("sha256")
        if raw is None or len(raw) != expected_bytes or not isinstance(expected_sha, str) or digest(raw) != expected_sha.lower():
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
            if si < source_indices[i - 1] or pt < pts_seconds[i - 1]:
                raise ValueError("stage source_indices and pts_seconds must be non-decreasing")
            if (si == source_indices[i - 1]) != (pt == pts_seconds[i - 1]):
                raise ValueError("stage source_indices and pts_seconds tie mismatch")

    stage_fps = number(stage.get("fps"), "stage.fps", minimum=0.001)
    if stage_fps > 240:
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
        if stage_fps != stage_clock["base_hz"]:
            raise ValueError("stage.fps must equal stage.base_hz in coip-dual-track-v2")
        for key in _V2_CLOCK_KEYS:
            if key in contract and contract[key] != stage_clock[key]:
                raise ValueError(f"manifest.json.{key} disagrees with stage.json.{key}")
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
    for key, role in role_tracks:
        ref = contract.get(key)
        if not isinstance(ref, dict) or ref.get("path") != f"{role}/manifest.json":
            raise ValueError(f"Invalid role track reference for {key}")
        track = _parse_json_bytes(get_ref(ref), f"{role}/manifest.json")
        allowed_role_formats = ("coip-role-playback-v2", "coip-role-playback-v1") if is_v2 else ("coip-role-playback-v1",)
        if (
            track.get("role") != role
            or track.get("format") not in allowed_role_formats
            or track.get("width") != width
            or track.get("height") != height
            or number(track.get("fps"), f"{role}.fps", minimum=0.001) != stage_fps
            or not isinstance(track.get("frames"), list)
            or len(track["frames"]) != count
        ):
            raise ValueError(f"Invalid role manifest header for {role}")
        if is_v2:
            _validate_v2_clock(track, count, f"{role}/manifest.json", expected=stage_clock)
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
        get_ref(track.get("spritesheet"), prefix=f"{role}/")
        preview_bytes = get_ref(track.get("preview"), prefix=f"{role}/")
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
    base_hz_int = int(round(speed_hz))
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

    event_manifest = {
        "format": "forge-godot-coip-event-manifest",
        "version": 1,
        "eventFormat": fmt,
        "verdict": verdict,
        "dualTracksPlayable": playable,
        "diagnosticTracksIsolated": not playable,
        "resourceRoot": namespace,
        "entryKey": selected_entry["key"],
        "sourceArchiveName": archive_path.name,
        "sourceArchiveSha256": archive_sha,
        "stageSize": [width, height],
        "actorDelta": actor_delta,
        "zOrder": {"prop": 0, "inserted": 1, "actor": 2},
        "clock": {
            "clock_version": clock_version,
            "base_hz": base_hz_int if is_v2 else speed_hz,
            "total_ticks": total_ticks,
            "hold_ticks": hold_ticks,
            "frame_durations": list(hold_ticks),
            "cumulative_tick_boundaries": cumulative,
            "duration_seconds": total_ticks / speed_hz,
        },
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
        "engine": "4.7.x",
        "resourceRoot": namespace,
        "eventFormat": fmt,
        "verdict": verdict,
        "dualTracksPlayable": playable,
        "entryKey": selected_entry["key"],
        "sourceArchiveName": archive_path.name,
        "sourceArchiveSha256": archive_sha,
        "eventScene": "res://" + event_scene_path,
        "eventManifest": "res://" + event_manifest_path,
        "spriteFrames": {
            "actor": "res://" + actor_frames_path,
            "prop": "res://" + prop_frames_path,
            "merged": "res://" + merged_frames_path,
        },
        "clock": event_manifest["clock"],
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
