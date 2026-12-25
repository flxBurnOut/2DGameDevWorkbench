import hashlib
import importlib.util
from io import BytesIO
from itertools import accumulate
import json
import os
from pathlib import Path
import tempfile
import unittest
import zipfile

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
SKILL = Path(os.environ.get("WORKBENCH_ENGINEERING_SKILL", ROOT / ".agents/skills/forge-game-engineering"))
SPEC = importlib.util.spec_from_file_location("stage_assets", SKILL / "scripts/stage_assets.py")
stage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stage)
FIXTURES = Path(os.environ["WORKBENCH_ENGINEERING_FIXTURES"])


def _png_bytes(color, size=(16, 16)):
    buf = BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _sheet_bytes(frames, size=(16, 16)):
    w, h = size
    sheet = Image.new("RGBA", (w * len(frames), h), (0, 0, 0, 0))
    for i, raw in enumerate(frames):
        with Image.open(BytesIO(raw)) as im:
            sheet.paste(im.convert("RGBA"), (i * w, 0))
    buf = BytesIO()
    sheet.save(buf, format="PNG")
    return buf.getvalue()


def _gif_bytes(frames, durations_ms):
    imgs = []
    for raw in frames:
        with Image.open(BytesIO(raw)) as im:
            imgs.append(im.convert("RGBA"))
    buf = BytesIO()
    imgs[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=imgs[1:],
        duration=durations_ms,
        loop=0,
        disposal=2,
    )
    return buf.getvalue()


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _zip_bytes(entries):
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _build_outer_event_archive(
    dest,
    *,
    fmt="coip-dual-track-v2",
    verdict="PASS_DUAL_TRACK",
    clock_version=1,
    base_hz=24,
    hold_ticks=None,
    frame_durations=None,
    total_ticks=None,
    stage_fps=None,
    role_format_override=None,
    source_indices=None,
    pts_seconds=None,
    measurement_patch=None,
    mutate_manifest=None,
    mutate_measurements=None,
    prop_end_mismatch=False,
    drop_outer_file=None,
    stray_inner_file=False,
    role_clock_override=None,
    bad_outer_sha=False,
    add_symlink=False,
    add_bad_dir=False,
    add_drive_path=False,
    omit_package_id=False,
    omit_exported_at=False,
    entry_key="event/test-event-12345678",
    fake_gif=False,
    undersized_sheet=False,
):
    is_v2 = fmt == "coip-dual-track-v2"
    if hold_ticks is None:
        hold_ticks = [4, 6, 5, 8, 7, 5, 6, 7] if is_v2 else [1] * 8
    if frame_durations is None:
        frame_durations = list(hold_ticks)
    if total_ticks is None:
        total_ticks = sum(hold_ticks)
    if stage_fps is None:
        stage_fps = base_hz if is_v2 else 8
    count = len(hold_ticks)

    png_actor = _png_bytes((255, 0, 0, 255))
    png_prop = _png_bytes((0, 0, 255, 255))
    png_merged = _png_bytes((255, 128, 0, 255))
    png_p0 = _png_bytes((0, 255, 255, 255))
    png_p1 = _png_bytes((255, 0, 255, 255))
    png_other = _png_bytes((12, 34, 56, 255))

    durations_ms = [max(20, int(round(1000.0 * h / float(stage_fps)))) for h in hold_ticks]

    inner = {}
    role_refs = {}
    merged_gif = None
    for role, img_bytes in (("actor", png_actor), ("prop", png_prop), ("merged", png_merged)):
        frames = []
        frame_raws = []
        for i in range(count):
            rel = f"frames/{i + 1:04d}.png"
            inner[f"{role}/{rel}"] = img_bytes
            frames.append({"path": rel, "sha256": _sha(img_bytes)})
            frame_raws.append(img_bytes)
        sheet = img_bytes if undersized_sheet else _sheet_bytes(frame_raws)
        gif_bytes = b"GIF89a" if fake_gif else _gif_bytes(frame_raws, durations_ms)
        if role == "merged":
            merged_gif = gif_bytes
        inner[f"{role}/spritesheet.png"] = sheet
        inner[f"{role}/preview.gif"] = gif_bytes
        default_role_fmt = "coip-role-playback-v2" if is_v2 else "coip-role-playback-v1"
        rm = {
            "format": role_format_override[role] if role_format_override and role in role_format_override else default_role_fmt,
            "role": role,
            "width": 16,
            "height": 16,
            "fps": stage_fps,
            "frames": frames,
            "spritesheet": {"path": "spritesheet.png", "sha256": _sha(sheet)},
            "preview": {"path": "preview.gif", "sha256": _sha(gif_bytes)},
        }
        if is_v2:
            rm.update(
                role_clock_override[role]
                if role_clock_override and role in role_clock_override
                else {
                    "clock_version": clock_version,
                    "base_hz": base_hz,
                    "total_ticks": total_ticks,
                    "hold_ticks": hold_ticks,
                    "frame_durations": frame_durations,
                }
            )
        rm_bytes = json.dumps(rm).encode("utf-8")
        inner[f"{role}/manifest.json"] = rm_bytes
        role_refs[role] = {"path": f"{role}/manifest.json", "sha256": _sha(rm_bytes)}

    uncertainty = []
    for i in range(count):
        rel = f"uncertainty/{i + 1:04d}.png"
        inner[rel] = png_p0
        uncertainty.append({"path": rel, "sha256": _sha(png_p0)})
    inner["prop-terminal.png"] = png_p1
    inner["sweep.png"] = png_p0

    stage_obj = {
        "size": [16, 16],
        "fps": stage_fps,
        "source_indices": list(source_indices) if source_indices is not None else [i * 6 for i in range(count)],
        "pts_seconds": list(pts_seconds) if pts_seconds is not None else [(i * 6) / 24.0 for i in range(count)],
        "actor_origin_start": [0, 0],
        "actor_origin_end": [8, -4],
        "actor_delta": [8, -4],
        "sweep": {"path": "sweep.png", "sha256": _sha(png_p0)},
    }
    if is_v2:
        stage_obj.update({
            "clock_version": clock_version,
            "base_hz": base_hz,
            "total_ticks": total_ticks,
            "hold_ticks": hold_ticks,
            "frame_durations": frame_durations,
        })
    stage_bytes = json.dumps(stage_obj).encode("utf-8")
    inner["stage.json"] = stage_bytes

    is_pass = verdict == "PASS_DUAL_TRACK"
    manifest_obj = {
        "format": fmt,
        "verdict": verdict,
        "applied_to_measured_tracks": False,
        "merged_source": "recomposited_dual_tracks" if is_pass else "purified_merged_fallback",
        "dual_tracks_playable": is_pass,
        "actor_track_status": "playable" if is_pass else "diagnostic_only",
        "prop_track_status": "playable" if is_pass else "diagnostic_only",
        "uncertainty_semantics": "ownership_audit_only",
        "terminal_requires_actor_restore": True,
        "F_A": role_refs["actor"],
        "F_P": role_refs["prop"],
        "merged_comparator": role_refs["merged"],
        "uncertainty": uncertainty,
        "P_S1": {"path": "prop-terminal.png", "sha256": _sha(png_p1)},
        "S": {"path": "stage.json", "sha256": _sha(stage_bytes)},
    }
    if is_v2:
        manifest_obj.update({
            "clock_version": clock_version,
            "base_hz": base_hz,
            "total_ticks": total_ticks,
            "hold_ticks": hold_ticks,
            "frame_durations": frame_durations,
        })
    inner["manifest.json"] = json.dumps(manifest_obj).encode("utf-8")
    if stray_inner_file:
        inner["stray.txt"] = b"unreferenced"

    dual_zip = _zip_bytes(inner)
    meas_obj = {
        "applied_to_measured_tracks": False,
        "accounts": {"Pre_Calibration": [], "Post_L1": [], "after_local_repair": []},
        "reasons": [] if is_pass else ["endpoint silhouette IoU below 0.88"],
    }
    if is_v2:
        clock = {key: stage_obj[key] for key in ("clock_version", "base_hz", "total_ticks", "hold_ticks", "frame_durations")}
        indices = stage_obj["source_indices"]
        meas_obj["kinematic_reconstruction"] = dict(
            applied_to_measured_tracks=False, package_verdict=verdict, package_source_indices=indices,
            merged_source=manifest_obj["merged_source"],
            temporal_rd=dict(**clock, boundaries_ticks=list(accumulate(hold_ticks, initial=0))),
            sampling=dict(**clock, fps=stage_fps, indices=indices, exposure_sheet=dict(**clock, source_indices=indices)))
        if mutate_measurements:
            mutate_measurements(meas_obj["kinematic_reconstruction"])
    if measurement_patch:
        meas_obj.update(measurement_patch)
    meas_bytes = json.dumps(meas_obj).encode("utf-8")

    prefix = "event/test-event-12345678/"
    outer_files = [
        ("dual-track.zip", dual_zip, "package", "application/zip"),
        ("preview.gif", merged_gif, "preview", "image/gif"),
        ("measurements.json", meas_bytes, "measurements", "application/json"),
        ("actor-start.png", png_actor, "anchor", "image/png"),
        ("actor-end.png", png_actor, "anchor", "image/png"),
        ("prop-start.png", png_p0, "anchor", "image/png"),
        ("prop-end.png", png_other if prop_end_mismatch else png_p1, "anchor", "image/png"),
    ]
    if drop_outer_file:
        outer_files = [row for row in outer_files if row[0] != drop_outer_file]

    manifest_entries = []
    outer_map = {}
    for name, data, role, mime in outer_files:
        full = prefix + name
        outer_map[full] = data
        manifest_entries.append({
            "path": full,
            "role": role,
            "bytes": len(data),
            "mime": mime,
            "sha256": ("0" * 64) if (bad_outer_sha and name == "preview.gif") else _sha(data),
        })
    outer_manifest = {
        "format": "forge-asset-archive",
        "version": 1,
        "entries": [{
            "key": entry_key,
            "kind": "event",
            "title": "test-event",
            "files": manifest_entries,
        }],
    }
    if not omit_package_id:
        outer_manifest["packageId"] = "pkg-stage-test"
    if not omit_exported_at:
        outer_manifest["exportedAt"] = "2026-12-22T00:00:00Z"
    if mutate_manifest:
        mutate_manifest(outer_manifest)
    outer_map["forge-assets.json"] = json.dumps(outer_manifest).encode("utf-8")

    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in outer_map.items():
            zf.writestr(name, data)
        if add_symlink:
            info = zipfile.ZipInfo("event/test-event-12345678/link")
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, b"../outside")
        if add_bad_dir:
            info = zipfile.ZipInfo("../escape/")
            zf.writestr(info, b"")
        if add_drive_path:
            zf.writestr("C:evil/file.txt", b"drive")
    return dest


class StagingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=FIXTURES)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.spec = json.loads((FIXTURES / "sprite.json").read_text(encoding="utf-8"))
        self.before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in FIXTURES.iterdir() if p.is_file()}

    def tearDown(self):
        for name, sha in self.before.items():
            self.assertEqual(hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest(), sha)

    def sprite(self, spec=None):
        path = self.root / "input.json"
        path.write_text(json.dumps(spec or self.spec), encoding="utf-8")
        return stage.stage_sprite(path, self.root / "out", "Assets/Hero")

    def bad_sprite(self, edit, pattern):
        edit(self.spec)
        with self.assertRaisesRegex(ValueError, pattern):
            self.sprite()
        self.assertFalse((self.root / "out").exists())

    def test_ordered_frames_atlas_and_real_pngs_preserved(self):
        report = self.sprite()
        self.assertEqual(report["animations"][0]["frames"][0]["region"], [32, 0, 32, 32])
        self.assertEqual(report["animations"][0]["frames"][1]["region"], [0, 32, 32, 32])
        self.assertEqual(report["animations"][1]["frames"][1]["duration"], 2)
        self.assertFalse(report["engineValidated"])
        out = self.root / "out"
        self.assertFalse((out / "project.godot").exists())
        copied = list((out / "Assets/Hero/textures").glob("*.png"))
        self.assertEqual({hashlib.sha256(p.read_bytes()).hexdigest() for p in copied}, set(report["sourceFiles"].values()))

    def test_changed_source_rejected(self):
        self.bad_sprite(lambda s: s["animations"][0]["frames"][0].update(sha256="0" * 64), "SHA-256")

    def test_geometry_not_guessed(self):
        self.bad_sprite(lambda s: s["animations"][0]["frames"][0].update(region=[50, 0, 32, 32]), "exceeds")

    def test_inconsistent_frame_size_rejected(self):
        self.bad_sprite(lambda s: s["animations"][0]["frames"][0].update(region=[32, 0, 16, 16]), "dimensions differ")

    def test_loop_must_be_explicit(self):
        self.bad_sprite(lambda s: s["animations"][0].pop("loop"), "explicit boolean")

    def test_unknown_fps_not_invented(self):
        self.bad_sprite(lambda s: s["animations"][0].pop("fps"), "finite number")

    def test_no_empty_or_duplicate_animation(self):
        for change in (lambda s: s["animations"][0].update(frames=[]), lambda s: s["animations"][1].update(name="attack")):
            with self.subTest():
                self.spec = json.loads((FIXTURES / "sprite.json").read_text(encoding="utf-8"))
                self.bad_sprite(change, "frames|unique")

    def test_invalid_trigger_and_namespace_rejected(self):
        self.bad_sprite(lambda s: s["animations"][0].update(frameEvents={"99": "damage"}), "frame event")
        with self.assertRaises(ValueError):
            stage.resource_root("../game")

    def test_existing_target_untouched(self):
        out = self.root / "out"
        out.mkdir()
        marker = out / "project.godot"
        marker.write_text("user project", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.sprite()
        self.assertEqual(marker.read_text(), "user project")

    def test_event_v2_pass_staging_and_exact_durations(self):
        archive = _build_outer_event_archive(self.root / "pass-v2.zip")
        out = self.root / "event-pass-out"
        report = stage.stage_event(archive, out, "Assets/PassEvent")
        self.assertEqual(report["format"], "forge-godot-event-handoff")
        self.assertEqual(report["engine"], "4.7.2")
        self.assertEqual(report["packageId"], "pkg-stage-test")
        self.assertRegex(report["entryId"], r"^event-[a-f0-9]{16}$")
        self.assertEqual(report["eventFormat"], "coip-dual-track-v2")
        self.assertEqual(report["verdict"], "PASS_DUAL_TRACK")
        self.assertEqual(report["clock"]["hold_ticks"], [4, 6, 5, 8, 7, 5, 6, 7])
        self.assertEqual(report["clock"]["cumulative_tick_boundaries"], [0, 4, 10, 15, 23, 30, 35, 41, 48])
        self.assertAlmostEqual(report["clock"]["duration_seconds"], 2.0)
        self.assertEqual(report["zOrder"], {"prop": 0, "inserted": 1, "actor": 2})
        self.assertTrue((out / "Assets/PassEvent/coip_event_player.gd").is_file())
        self.assertTrue((out / "Assets/PassEvent/event.tscn").is_file())
        self.assertTrue((out / "Assets/PassEvent/event_manifest.json").is_file())
        self.assertTrue((out / "handoff.json").is_file())
        prop_tres = (out / "Assets/PassEvent/prop_frames.tres").read_text(encoding="utf-8")
        self.assertIn('"speed": 24.0', prop_tres)
        self.assertIn('"duration": 8.0', prop_tres)
        handoff_text = (out / "handoff.json").read_text(encoding="utf-8")
        self.assertNotIn("/Users/", handoff_text)
        self.assertNotIn("entryKey", handoff_text)

    def test_event_v2_fallback_isolates_diagnostic_tracks(self):
        archive = _build_outer_event_archive(self.root / "fallback-v2.zip", verdict="FALLBACK_MERGED")
        out = self.root / "event-fb-out"
        report = stage.stage_event(archive, out, "Assets/FallbackEvent")
        self.assertEqual(report["verdict"], "FALLBACK_MERGED")
        self.assertFalse(report["dualTracksPlayable"])
        actor_tres = (out / "Assets/FallbackEvent/actor_frames.tres").read_text(encoding="utf-8")
        prop_tres = (out / "Assets/FallbackEvent/prop_frames.tres").read_text(encoding="utf-8")
        merged_tres = (out / "Assets/FallbackEvent/merged_frames.tres").read_text(encoding="utf-8")
        self.assertNotIn('&"event"', actor_tres)
        self.assertNotIn('&"event"', prop_tres)
        self.assertIn('&"event"', merged_tres)

    def test_event_v1_backward_compatible_and_fractional_fps_staging(self):
        for label, fps, expected_dur in (("int8", 8, 1.0), ("frac7_5", 7.5, 8.0 / 7.5), ("frac0_5", 0.5, 16.0)):
            with self.subTest(case=label):
                archive = _build_outer_event_archive(self.root / f"pass-v1-{label}.zip", fmt="coip-dual-track-v1", stage_fps=fps)
                out = self.root / f"event-v1-{label}-out"
                report = stage.stage_event(archive, out, f"Assets/PassEventV1_{label}")
                self.assertEqual(report["eventFormat"], "coip-dual-track-v1")
                self.assertEqual(report["clock"]["hold_ticks"], [1] * 8)
                self.assertAlmostEqual(report["clock"]["playback_fps"], float(fps))
                self.assertAlmostEqual(report["clock"]["duration_seconds"], expected_dur)
                scene_text = (out / f"Assets/PassEventV1_{label}/event.tscn").read_text(encoding="utf-8")
                self.assertIn(f"playback_fps = {repr(float(fps))}", scene_text)
                prop_tres = (out / f"Assets/PassEventV1_{label}/prop_frames.tres").read_text(encoding="utf-8")
                self.assertIn(f'"speed": {float(fps)}', prop_tres)

    def test_nested_drive_directory_payload_and_reverse_prefix(self):
        for members in ({"event/C:/": b""}, {"event/": b"payload"},
                        {"a/b": b"b", "A": b"a"}, {"A": b"a", "a/b": b"b"}):
            with self.subTest(members=members), self.assertRaises(ValueError):
                stage._read_safe_zip(_zip_bytes(members))

    def test_outer_schema_applies_to_every_entry_and_rejects_host_provenance(self):
        def with_other(patch):
            def mutate(manifest):
                other = dict(manifest["entries"][0], kind="prop", key="prop")
                manifest["entries"].append({**other, **patch})
            return mutate

        for index, patch in enumerate([
            lambda m: m.update(packageId="file:///Users/sample/private"),
            lambda m: m["entries"][0].update(title=False),
            *(with_other(p) for p in (dict(files=[{}]), dict(label=[]), dict(sourceIdentity=0),
                                      dict(metadata=[]), dict(provenance=None), dict(sourceVersion=False))),
            lambda m: m["entries"][0]["files"][1].update(bytes=True),
        ]):
            with self.subTest(index=index):
                bad = _build_outer_event_archive(self.root / "bad.zip", mutate_manifest=patch)
                with self.assertRaises(ValueError):
                    stage.stage_event(bad, self.root / "rejected", "Assets/Event")
                self.assertFalse((self.root / "rejected").exists())

    def test_nested_schedule_and_branch_mutations_are_rejected(self):
        for mutate in (
            lambda kr: kr.pop("merged_source"),
            lambda kr: kr["temporal_rd"].update(clock_version=True),
            lambda kr: kr["temporal_rd"].update(boundaries_ticks=[0, 48]),
            lambda kr: kr["sampling"].update(indices=[0]),
            lambda kr: kr["sampling"].update(fps=12),
            lambda kr: kr["sampling"]["exposure_sheet"].update(total_ticks=24),
        ):
            bad = _build_outer_event_archive(self.root / "bad.zip", mutate_measurements=mutate)
            with self.assertRaises(ValueError):
                stage.stage_event(bad, self.root / "rejected", "Assets/Event")

    def test_malformed_event_archives_rejected_atomically(self):
        cases = [
            ("unknown_clock_version", {"clock_version": 2}, "clock_version"),
            ("mismatched_durations", {"frame_durations": [4, 6, 5, 8, 7, 5, 6, 6]}, "frame_durations"),
            ("bad_total_ticks", {"total_ticks": 47}, "total_ticks"),
            ("noncanonical_total_ticks_36", {"total_ticks": 36, "hold_ticks": [4, 4, 5, 5, 5, 5, 4, 4], "frame_durations": [4, 4, 5, 5, 5, 5, 4, 4]}, "total_ticks"),
            ("noncanonical_base_hz_12", {"base_hz": 12, "stage_fps": 12}, "base_hz"),
            ("mixed_v1_role_in_v2", {"role_format_override": {"actor": "coip-role-playback-v1"}}, "coip-role-playback-v2"),
            ("repeated_source_indices_in_v2", {"source_indices": [0, 6, 6, 18, 24, 30, 36, 42], "pts_seconds": [0.0, 0.25, 0.25, 0.75, 1.0, 1.25, 1.5, 1.75]}, "strictly increasing"),
            ("contradictory_measurement_holds", {"measurement_patch": {"kinematic_reconstruction": {"applied_to_measured_tracks": False, "sampling": {"hold_ticks": [6, 4, 5, 8, 7, 5, 6, 7]}}}}, "disagrees with canonical stage clock"),
            ("fps_base_hz_mismatch", {"stage_fps": 8}, "stage.fps"),
            ("role_clock_mismatch", {"role_clock_override": {"prop": {"clock_version": 1, "base_hz": 24, "total_ticks": 48, "hold_ticks": [6, 4, 5, 8, 7, 5, 6, 7], "frame_durations": [6, 4, 5, 8, 7, 5, 6, 7]}}}, "do not match stage clock"),
            ("terminal_pixel_mismatch", {"prop_end_mismatch": True}, "prop-end.png"),
            ("missing_outer_file", {"drop_outer_file": "prop-start.png"}, "7 required"),
            ("bad_outer_sha", {"bad_outer_sha": True}, "SHA-256"),
            ("stray_inner_member", {"stray_inner_file": True}, "stray"),
            ("symlink_rejected", {"add_symlink": True}, "Symlink"),
            ("traversal_dir_entry_rejected", {"add_bad_dir": True}, "Unsafe relative archive path"),
            ("drive_qualified_path_rejected", {"add_drive_path": True}, "Drive-qualified"),
            ("missing_package_id", {"omit_package_id": True}, "packageId"),
            ("missing_exported_at", {"omit_exported_at": True}, "exportedAt"),
            ("host_path_entry_key_rejected", {"entry_key": "/Users/sample/private/demo"}, "host-path-like"),
            ("fake_6byte_gif_rejected", {"fake_gif": True}, "GIF"),
            ("undersized_sheet_rejected", {"undersized_sheet": True}, "cannot hold"),
        ]
        for idx, (label, kwargs, pattern) in enumerate(cases):
            with self.subTest(case=label):
                bad_zip = _build_outer_event_archive(self.root / f"bad-{idx}.zip", **kwargs)
                out = self.root / f"bad-out-{idx}"
                with self.assertRaisesRegex(ValueError, pattern):
                    stage.stage_event(bad_zip, out, f"Assets/Bad{idx}")
                self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
