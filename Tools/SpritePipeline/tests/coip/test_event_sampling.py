import json
from zipfile import ZipFile

import numpy as np
from PIL import Image
import pytest

from sprite_pipeline.coip.dual_track import export_dual_tracks
from sprite_pipeline.coip.event_delivery import inspect_delivery, FALLBACK
from sprite_pipeline.coip.event_sampling import choose_slots
from sprite_pipeline.coip.quality_metrics import contact_band
from sprite_pipeline.coip.sam_bridge import VisibleLayers
from sprite_pipeline.processing.preview import build_gif


def test_in_place_trigger_ignores_unrelated_low_contrast_drift():
    from sprite_pipeline.coip.interaction_quality import inspect_sequence
    start = Image.new("RGBA", (10, 12))
    start.paste((35, 60, 70, 255), (4, 0, 10, 12))
    shifted = Image.new("RGBA", start.size)
    shifted.paste((42, 60, 70, 255), (4, 0, 10, 12))
    lit = shifted.copy()
    lit.paste((240, 190, 15, 255), (6, 3, 8, 6))
    actor = Image.new("RGBA", start.size)
    actor.paste("blue", (0, 2, 4, 8))
    frames = [VisibleLayers(actor, prop, Image.new("L", start.size))
              for prop in [start, shifted, shifted, lit, shifted, lit, lit]]
    anchors = {"actor-start":actor, "prop-start":start, "prop-end":lit}
    kin = dict(motion="in_place", target_box=(4,2,6,8), effector_box=(2,2,4,8),
               interaction=dict(contact=[0., .75], response=[.15,.6], max_delay_ms=350))
    row = inspect_sequence(frames, anchors, kin, [i*.1 for i in range(len(frames))])
    assert row["response"] == 5 and row["latency_ms"] == 500
    assert [f["code"] for f in row["failures"]] == ["late_response", "response_window"]


def test_native_events_and_infeasible_handoff():
    times = [i/24 for i in range(25)]
    positions = [round(i*.75) for i in range(25)]
    base = choose_slots(times, 8, positions, {"ignite": [13]}, [], strategy="S0")
    assert base["missing"] == ["ignite"]
    fitted = choose_slots(times, 8, positions, {"ignite": [13]}, [21])
    assert 13 in fitted["indices"] and 21 not in fitted["indices"] and fitted["risks"] == [21]
    assert fitted["indices"][::7] == [0, 24] and len(set(fitted["indices"])) == 8
    conflict = choose_slots(times, 8, positions, {"ignite": [13]}, [13])
    assert conflict["indices"] == base["indices"] and conflict["reason"] == "no_feasible_path"
    assert conflict["missing"] == ["ignite"]
    for r in [2, None]:
        assert 12 in choose_slots(times, 8, positions, {"handle": [12]}, [], radius=r)["indices"]
    assert choose_slots(times, 8, positions, {}, [0])["reason"] == "unsafe_endpoint"


@pytest.mark.parametrize("fps", [8, 12, 24, 60, 120])
@pytest.mark.parametrize("loop", [False, True])
def test_centisecond_clock_and_transparency(tmp_path, fps, loop):
    paths = []
    for i in range(8):
        im = Image.new("RGBA", (12, 9))
        im.putpixel((i+1, 3), (255, 126, 12, 255))
        paths.append(tmp_path/f"{i}.png")
        im.save(paths[-1])
    dest = tmp_path/"view.gif"
    info = build_gif(paths, dest, fps=fps, loop=loop)
    with Image.open(dest) as gif:
        assert ("loop" in gif.info) is loop
        times = []
        for i in range(8):
            gif.seek(i)
            times.append(gif.info["duration"])
            rgba = gif.convert("RGBA")
            assert rgba.getpixel((i+1, 3)) == (255, 126, 12, 255)
            assert np.count_nonzero(np.asarray(rgba)[..., 3]) == 1
    assert sum(times) == info["total_duration_ms"] == 10*round(800/min(fps, 100))
    if fps == 8:
        assert sorted(times) == [120]*4+[130]*4


def plate_frames(depth, lifted=False):
    # Deliberately independent of production movement and projection code.
    for i in range(13):
        dy = min(depth, max(0, i-3))
        y = 18+dy
        feet = []
        for x in (5, 14):
            boot = np.zeros((27, 25), bool)
            gap = max(0, 3-i, i-10) + int(lifted and i == 6 and x == 14)
            boot[y-gap-4:y-gap, x:x+5] = True
            feet.append(boot)
        slab = np.zeros_like(boot)
        slab[y:y+2, 2:23] = True
        prop = Image.new("RGBA", (25, 27))
        prop.paste((96, 80, 64, 255), (2, y, 23, y+2))
        if i >= 6:
            prop.paste((247, 183, 21, 255), (11, 23, 14, 25))
        yield i, feet, slab, prop


@pytest.mark.parametrize("depth", [1, 2, 3])
@pytest.mark.parametrize("lifted", [False, True])
def test_independent_boot_support(depth, lifted):
    violations = []
    for i, feet, slab, prop in plate_frames(depth, lifted):
        assert prop.getbbox()[1] == 18 + min(depth, max(0, i-3))
        assert bool(prop.getpixel((11, 23))[3]) == (i >= 6)
        for side, foot in enumerate(feet):
            score = contact_band(foot, slab, direction="down")
            if 3 <= i <= 10 and score["status"] != "adjacent":
                violations.append((i, side, score["empty_columns"]))
    assert violations == ([(6, 1, 1)] if lifted else [])


def test_prop_and_merged_previews_reserve_their_own_highlights(tmp_path):
    from sprite_pipeline.coip import dual_track
    from unittest.mock import patch
    blank = Image.new("RGBA", (8, 8))
    prop, actor = blank.copy(), blank.copy()
    prop.paste("gold", (1, 1, 5, 5))
    actor.paste("green", (1, 1, 4, 4))
    merged = Image.alpha_composite(prop, actor)
    row = VisibleLayers(actor, prop, blank.getchannel("A"))
    focus = np.zeros((8, 8), bool)
    focus[2, 2] = True
    with patch.object(dual_track, "write_sprite_files", wraps=dual_track.write_sprite_files) as writer:
        export_dual_tracks(tmp_path/"split", [row]*3, [merged]*3, prop, native_size=prop.size,
                           source_indices=[0, 2, 7], pts_seconds=[0., .25, .75], fps=8,
                           ground_y=5, actor_origins=((0, 0), (1, 0)), sweep=row.unresolved,
                           verdict="PASS_DUAL_TRACK", color_focus=focus)
    colors = {call.args[0].name: call.kwargs["priority_colors"] for call in writer.call_args_list}
    assert colors == dict(actor=[], prop=[prop.getpixel((2, 2))[:3]],
                          merged=[actor.getpixel((2, 2))[:3]])


def test_fallback_track_flags_and_legacy_readback(tmp_path):
    blank = Image.new("RGBA", (8, 8))
    prop = blank.copy()
    prop.paste("blue", (1, 1, 3, 4))
    row = VisibleLayers(blank, prop, blank.getchannel("A"))
    out = tmp_path/"playback"
    export_dual_tracks(out, [row]*3, [prop]*3, prop, native_size=prop.size,
                       source_indices=[0, 2, 7], pts_seconds=[0., .25, .75], fps=8,
                       ground_y=5, actor_origins=((0, 0), (1, 0)), sweep=row.unresolved,
                       verdict=FALLBACK)
    manifest = json.loads((out/"manifest.json").read_text())
    assert manifest["actor_track_status"] == "empty_placeholder"
    assert manifest["prop_track_status"] == "diagnostic_only"
    def inspect(data):
        archive = tmp_path/"pack.zip"
        with ZipFile(archive, "w") as z:
            for f in out.rglob("*"):
                if f.is_file():
                    z.writestr(f.relative_to(out).as_posix(), json.dumps(data) if f == out/"manifest.json" else f.read_bytes())
        return inspect_delivery(archive, playback=True)
    assert list(inspect(manifest)[2]["tracks"]) == ["merged"]
    for invalid in [dict(dual_tracks_playable=True), dict(actor_track_status="diagnostic_only"),
                    dict(prop_track_status="playable"), dict(uncertainty_semantics="subtract")]:
        with pytest.raises(ValueError):
            inspect({**manifest, **invalid})
    for key in ("dual_tracks_playable", "actor_track_status", "prop_track_status",
                "uncertainty_semantics", "terminal_requires_actor_restore"):
        manifest.pop(key)
    assert list(inspect(manifest)[2]["tracks"]) == ["merged"]
