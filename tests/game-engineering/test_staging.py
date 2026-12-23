import hashlib
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
import zipfile

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("stage_assets", ROOT / ".agents/skills/forge-game-engineering/scripts/stage_assets.py")
stage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stage)
FIXTURES = Path(os.environ["WORKBENCH_ENGINEERING_FIXTURES"])


def _png_bytes(color, size=(16, 16)):
    buf = BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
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
    prop_end_mismatch=False,
    drop_outer_file=None,
    stray_inner_file=False,
    role_clock_override=None,
    bad_outer_sha=False,
    add_symlink=False,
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
    gif_bytes = b"GIF89a"

    inner = {}
    role_refs = {}
    for role, img_bytes in (("actor", png_actor), ("prop", png_prop), ("merged", png_merged)):
        frames = []
        for i in range(count):
            rel = f"frames/{i + 1:04d}.png"
            inner[f"{role}/{rel}"] = img_bytes
            frames.append({"path": rel, "sha256": _sha(img_bytes)})
        inner[f"{role}/spritesheet.png"] = img_bytes
        inner[f"{role}/preview.gif"] = gif_bytes
        rm = {
            "format": "coip-role-playback-v2" if is_v2 else "coip-role-playback-v1",
            "role": role,
            "width": 16,
            "height": 16,
            "fps": stage_fps,
            "frames": frames,
            "spritesheet": {"path": "spritesheet.png", "sha256": _sha(img_bytes)},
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
        "source_indices": [i * 6 for i in range(count)],
        "pts_seconds": [(i * 6) / 24.0 for i in range(count)],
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
    meas_bytes = json.dumps({
        "applied_to_measured_tracks": False,
        "accounts": {"Pre_Calibration": [], "Post_L1": [], "after_local_repair": []},
        "reasons": [] if is_pass else ["endpoint silhouette IoU below 0.88"],
    }).encode("utf-8")

    prefix = "event/test-event-12345678/"
    outer_files = [
        ("dual-track.zip", dual_zip, "package", "application/zip"),
        ("preview.gif", gif_bytes, "preview", "image/gif"),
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
    outer_map["forge-assets.json"] = json.dumps({
        "format": "forge-asset-archive",
        "version": 1,
        "packageId": "pkg-stage-test",
        "exportedAt": "2026-12-22T00:00:00Z",
        "entries": [{
            "key": "event/test-event-12345678",
            "kind": "event",
            "title": "test-event",
            "files": manifest_entries,
        }],
    }).encode("utf-8")

    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in outer_map.items():
            zf.writestr(name, data)
        if add_symlink:
            info = zipfile.ZipInfo("event/test-event-12345678/link")
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, b"../outside")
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

    def test_event_v1_backward_compatible_staging(self):
        archive = _build_outer_event_archive(self.root / "pass-v1.zip", fmt="coip-dual-track-v1")
        out = self.root / "event-v1-out"
        report = stage.stage_event(archive, out, "Assets/PassEventV1")
        self.assertEqual(report["eventFormat"], "coip-dual-track-v1")
        self.assertEqual(report["clock"]["hold_ticks"], [1] * 8)
        self.assertAlmostEqual(report["clock"]["duration_seconds"], 1.0)

    def test_malformed_event_archives_rejected_atomically(self):
        cases = [
            ("unknown_clock_version", {"clock_version": 2}, "clock_version"),
            ("mismatched_durations", {"frame_durations": [4, 6, 5, 8, 7, 5, 6, 6]}, "frame_durations"),
            ("bad_total_ticks", {"total_ticks": 47}, "total_ticks"),
            ("fps_base_hz_mismatch", {"stage_fps": 8}, "stage.fps"),
            ("role_clock_mismatch", {"role_clock_override": {"prop": {"clock_version": 1, "base_hz": 24, "total_ticks": 48, "hold_ticks": [6, 4, 5, 8, 7, 5, 6, 7], "frame_durations": [6, 4, 5, 8, 7, 5, 6, 7]}}}, "do not match stage clock"),
            ("terminal_pixel_mismatch", {"prop_end_mismatch": True}, "prop-end.png"),
            ("missing_outer_file", {"drop_outer_file": "prop-start.png"}, "7 required"),
            ("bad_outer_sha", {"bad_outer_sha": True}, "SHA-256"),
            ("stray_inner_member", {"stray_inner_file": True}, "stray"),
            ("symlink_rejected", {"add_symlink": True}, "Symlink"),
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
