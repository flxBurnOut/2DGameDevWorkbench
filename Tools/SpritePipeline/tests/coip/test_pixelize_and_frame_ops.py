"""Offline Track B acceptance on known pixels, frame indices and the frozen M0 result."""
from __future__ import annotations

from io import BytesIO
from math import lcm
import socket

import pytest
from PIL import Image

from sprite_pipeline.coip.backends import load_backend
from sprite_pipeline.coip.contracts import FileRef, InteractionEventPlan
from sprite_pipeline.coip.frame_ops import (
    L1Budget, align_l1, detect_static_changes, fit_l1, restore_static, safe_static_mask,
    select_effective_frames, visible_rgba_equal,
)
from sprite_pipeline.coip.ledger import ExperimentLedger
from sprite_pipeline.coip.pixelize import pixelize_frames


CLEAR = (0, 0, 0, 0)
CYAN = (35, 220, 190, 255)
RED = (255, 0, 0, 255)
BLUE = (0, 0, 255, 255)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Track B attempted a network connection")
    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    monkeypatch.setattr(socket.socket, "connect_ex", unexpected)


def marker(x, y=2, *, size=(9, 5), colour=CYAN):
    frame = Image.new("RGBA", size)
    frame.putpixel((x, y), colour)
    return frame


def test_exact_equality_ignores_only_fully_hidden_rgb():
    left = marker(2, colour=(120, 1, 1, 1))
    right = left.copy()
    right.putpixel((0, 0), (90, 255, 10, 0))
    assert visible_rgba_equal(left, right)
    right.putpixel((2, 2), (121, 1, 1, 1))
    assert not visible_rgba_equal(left, right)
    right.putpixel((2, 2), (120, 1, 1, 2))
    assert not visible_rgba_equal(left, right)
    assert not visible_rgba_equal(Image.new("RGBA", (1, 2)), Image.new("RGBA", (2, 1)))


def test_indexed_transparency_and_opaque_rgb_use_the_same_visible_bytes():
    indexed = Image.new("P", (2, 1))
    indexed.putpalette([77, 22, 44, *BLUE[:3]])
    indexed.info["transparency"] = 0
    indexed.putdata([0, 1])
    equivalent = Image.new("RGBA", indexed.size)
    equivalent.putpixel((1, 0), BLUE)
    assert visible_rgba_equal(indexed, equivalent)
    assert visible_rgba_equal(Image.new("RGB", (1, 1), BLUE[:3]), Image.new("RGBA", (1, 1), BLUE))


def test_effective_indices_drop_only_identified_extra_endpoints():
    start, moving, end = marker(1), marker(2), marker(4)
    hidden = start.copy()
    hidden.putpixel((0, 0), (123, 41, 25, 0))
    raw = (hidden, start, moving, moving.copy(), end, end.copy())
    before = [image.tobytes() for image in raw]
    found = select_effective_frames(raw, 4, start_context=start, end_context=end)
    assert (found.requested_frames, found.raw_count) == (4, 6)
    assert found.effective_indices == (1, 2, 3, 4)
    assert not found.ambiguous_endpoints
    assert [image.tobytes() for image in raw] == before


def test_micro_motion_against_a_large_static_object_survives_surplus():
    context = Image.new("RGBA", (257, 91), (39, 54, 67, 255))
    first = context.copy()
    first.putpixel((117, 37), (39, 55, 67, 255))
    raw = (first, first.copy(), context)
    found = select_effective_frames(raw, 2, start_context=context)
    assert found.effective_indices == (0, 1, 2)
    # Colour locking afterwards can make the two poses look identical.
    post = pixelize_frames((context, first), context.size, palette=["#273643"])
    assert visible_rgba_equal(*post)


@pytest.mark.parametrize("requested", [3, 5])
def test_in_budget_holds_and_short_returns_are_retained(requested):
    pose = marker(2)
    found = select_effective_frames((pose, pose, pose), requested, start_context=pose, end_context=pose)
    assert found.effective_indices == (0, 1, 2)
    assert found.requested_frames == requested
    assert not found.ambiguous_endpoints


def test_one_surplus_matching_both_edges_is_ambiguous():
    start, end = marker(0), marker(5)
    raw = (start, marker(3), end)
    found = select_effective_frames(raw, 2, start_context=start, end_context=end)
    assert found.ambiguous_endpoints and found.effective_indices == (0, 1, 2)
    assert select_effective_frames(raw, 2, end_context=end).effective_indices == (0, 1)
    assert select_effective_frames(raw, 2, start_context=start).effective_indices == (1, 2)


def test_detection_does_not_grant_repair_at_occlusions_or_uncertain_boundaries():
    size = (21, 13)
    reference = Image.new("RGBA", size, BLUE)
    # A partially transparent reference is also an uncertain donor.
    reference.putpixel((3, 9), (20, 30, 40, 100))
    frame = reference.copy()
    damaged, near_hand, hand, was_hidden, uncertain, outside, weak_donor = (
        (3, 3), (7, 5), (8, 5), (13, 3), (16, 7), (11, 10), (3, 9),
    )
    for xy in (damaged, near_hand, hand, was_hidden, uncertain, outside, weak_donor):
        frame.putpixel(xy, RED)
    static = Image.new("L", size, 255)
    static.putpixel(outside, 0)
    earlier = Image.new("L", size, 255)
    earlier.putpixel(was_hidden, 0)
    now = Image.new("L", size, 255)
    now.putpixel(uncertain, 254)
    occluder = Image.new("L", size)
    occluder.putpixel(hand, 1)  # Even a low-confidence actor pixel vetoes a write.
    evidence = (earlier, now)
    before = frame.tobytes()
    changed = detect_static_changes(reference, frame, static)
    safe = safe_static_mask(static, evidence, occluder_mask=occluder)
    repaired = restore_static(reference, frame, static, evidence, occluder_mask=occluder)
    assert changed.getpixel(damaged) == safe.getpixel(damaged) == 255
    assert changed.getpixel(outside) == 0
    for xy in (near_hand, hand, was_hidden, uncertain):
        assert changed.getpixel(xy) == 255 and safe.getpixel(xy) == 0
    expected = frame.copy()
    expected.putpixel(damaged, BLUE)
    assert repaired.tobytes() == expected.tobytes()
    assert frame.tobytes() == before


def test_hidden_rgb_changes_are_neither_reported_nor_written():
    reference = Image.new("RGBA", (5, 3), (9, 8, 7, 0))
    frame = Image.new("RGBA", reference.size, (4, 3, 2, 0))
    known = Image.new("1", frame.size, 1)
    assert detect_static_changes(reference, frame, known).getbbox() is None
    assert restore_static(reference, frame, known, (known, known)).tobytes() == frame.tobytes()


@pytest.mark.parametrize("samples", [None, (), (255,), (255, None, 255), (255, 254, 255)])
def test_missing_or_inconclusive_visibility_prohibits_writes(samples):
    static = Image.new("L", (5, 3), 255)
    window = None if samples is None else tuple(
        None if sample is None else Image.new("L", static.size, sample) for sample in samples
    )
    assert safe_static_mask(static, window, guard_px=0).getbbox() is None


def test_safe_static_border_and_invalid_mask_grid():
    static = Image.new("L", (9, 5), 255)
    evidence = (static, static)
    assert safe_static_mask(static, evidence, guard_px=1).getbbox() == (1, 1, 8, 4)
    assert safe_static_mask(static, evidence, guard_px=3).getbbox() is None
    with pytest.raises(ValueError, match="same canvas"):
        safe_static_mask(static, (static, Image.new("L", (5, 9))))
    with pytest.raises(ValueError, match="guard_px"):
        safe_static_mask(static, evidence, guard_px=-1)


@pytest.mark.parametrize(("timing", "indices"), [
    (0, (0, 1, 2, 3, 4)), (1, (0, 0, 1, 2, 3)), (-1, (1, 2, 3, 4, 4)),
])
def test_l1_shifts_whole_track_and_only_retimes_boundary_holds(timing, indices):
    poses = (1, 1, 4, 5, 5)
    frames = tuple(marker(x) for x in poses)
    frames[-1].putpixel((0, 0), (123, 0, 0, 0))
    before = [im.tobytes() for im in frames]
    aligned = align_l1(frames, shift_xy_px=(1, -1), timing_shift_frames=timing, budget=L1Budget(2, 1))
    assert aligned.l1_shift_xy_px == (1, -1) and aligned.l1_timing_shift_frames == timing
    assert aligned.source_indices == indices
    for image, i in zip(aligned.frames, indices, strict=True):
        assert visible_rgba_equal(image, marker(poses[i] + 1, 1))
    assert [im.tobytes() for im in frames] == before


@pytest.mark.parametrize("shift", [-1, 1])
def test_l1_cannot_hide_even_one_pixel_of_motion(shift):
    frames = (marker(1), marker(2), marker(3))
    with pytest.raises(ValueError, match="discard motion"):
        align_l1(frames, budget=L1Budget(1, 1), timing_shift_frames=shift)


@pytest.mark.parametrize(("xy", "time", "message"), [
    ((1, 1), 0, "budget"), ((0, 0), 2, "budget"), ((0.5, 0), 0, "integers"),
    ((0, 0), True, "integers"), ((-1, 0), 0, "clip"),
])
def test_l1_rejects_budget_overruns_fractional_offsets_and_clipping(xy, time, message):
    frames = (marker(0),) * 3
    with pytest.raises(ValueError, match=message):
        align_l1(frames, budget=L1Budget(1, 1), shift_xy_px=xy, timing_shift_frames=time)


@pytest.mark.parametrize(("target", "expected_xy", "expected_time"), [
    ((8, 3, 4), (2, 0), 2),  # nearest placement under a two-pixel budget
    ((2, 1, 0), (-2, 0), -1),  # only one removable static frame at the head
    ((5, 3, 2), (1, 1), 0),
    ((4.5, 1.5, 2), (0, 0), 0),  # equal residual favours the smaller intervention
])
def test_fit_l1_uses_observed_contact_with_a_fixed_budget(target, expected_xy, expected_time):
    frames = tuple(marker(x) for x in (2, 2, 4, 4, 4))
    alignment = fit_l1(frames, observed=(4, 2, 2), target=target, budget=L1Budget(2, 3))
    assert alignment.l1_shift_xy_px == expected_xy
    assert alignment.l1_timing_shift_frames == expected_time
    assert alignment.source_indices[2 + expected_time] == 2
    assert visible_rgba_equal(alignment.frames[2 + expected_time], marker(4 + expected_xy[0], 2 + expected_xy[1]))


def test_fit_l1_respects_other_poses_and_rejects_unobservable_input():
    frames = (marker(8), marker(4), marker(4))
    result = fit_l1(frames, observed=(4, 2, 1), target=(7, 3, 1), budget=L1Budget(4, 2))
    assert result.l1_shift_xy_px == (0, 1)  # moving right would crop a different pose
    with pytest.raises(ValueError, match="visible pixel"):
        fit_l1(frames, observed=(0, 0, 0), target=(5, 0, 0), budget=L1Budget(1, 1))
    with pytest.raises(ValueError, match="in-range"):
        fit_l1(frames, observed=(4, 2, 1), target=(4, 2, 3), budget=L1Budget(1, 1))


def test_l1_on_a_lossy_grid_uses_original_motion_evidence():
    raw = (marker(2, colour=(3, 221, 122, 255)), marker(2, colour=CYAN))
    grid = pixelize_frames(raw, (18, 10), palette=["#23dcbe"])
    assert visible_rgba_equal(*grid) and not visible_rgba_equal(*raw)
    budget = L1Budget(0, 1)
    with pytest.raises(ValueError, match="discard motion"):
        align_l1(grid, budget=budget, timing_shift_frames=1, pre_pixel_frames=raw)
    fitted = fit_l1(grid, observed=(4, 4, 0), target=(4, 4, 1), budget=budget, pre_pixel_frames=raw)
    assert fitted.l1_timing_shift_frames == 0 and fitted.source_indices == (0, 1)
    with pytest.raises(ValueError, match="timeline"):
        align_l1(grid, budget=budget, pre_pixel_frames=raw[:1])


def test_fixed_rectangular_stage_preserves_motion_one_pixel_features_and_blank_frame():
    frames = []
    for x in (4, 10):
        frame = Image.new("RGBA", (22, 14))
        frame.paste(CYAN, (x, 2, x + 2, 4))
        frame.paste(RED, (2, 10, 4, 12))  # isolated static detail, exactly one output pixel
        frame.putpixel((21, 13), (255, 255, 255, 1))
        frames.append(frame)
    frames.append(Image.new("RGBA", (22, 14), (100, 120, 150, 1)))
    before = [frame.tobytes() for frame in frames]
    result = pixelize_frames(frames, (11, 7))
    for image, x in zip(result[:2], (2, 5), strict=True):
        expected = marker(x, 1, size=(11, 7))
        expected.putpixel((1, 5), RED)
        assert image.size == (11, 7) and image.tobytes() == expected.tobytes()
    assert result[2].size == (11, 7) and result[2].getbbox() is None
    assert [frame.tobytes() for frame in frames] == before


def test_fractional_coverage_and_foreground_only_colour():
    frame = Image.new("RGBA", (3, 1))
    frame.putdata([(255, 0, 255, 1), RED, BLUE])
    image, = pixelize_frames([frame], (2, 1))
    assert image.getpixel((0, 0)) == CLEAR  # only 1/3 of this cell survives the source alpha cutoff
    assert image.getpixel((1, 0)) == (85, 0, 170, 255)
    any_coverage, = pixelize_frames([frame], (2, 1), min_coverage=0)
    assert any_coverage.getpixel((0, 0)) == RED
    frame.putdata([(23, 42, 253, 127), (5, 30, 112, 128), CLEAR])
    half, = pixelize_frames([frame.crop((0, 0, 2, 1))], (1, 1))
    assert half.getpixel((0, 0)) == (5, 30, 112, 255)


@pytest.mark.parametrize("size", [(3, 2), (8, 2), (2, 7), (10, 6)])
def test_area_resampling_matches_integer_subcell_oracle(size):
    # A common lattice makes the source and destination pixel boundaries exact.
    # This tiny exhaustive oracle is independent of the production overlap code.
    source = Image.new("RGBA", (5, 3))
    source.putdata([(x * 51, y * 85, (x + y) * 31, 0 if (x + y) % 4 == 0 else 255)
                    for y in range(3) for x in range(5)])
    lattice = (lcm(source.width, size[0]), lcm(source.height, size[1]))
    fine = source.resize(lattice, Image.Resampling.NEAREST)
    cw, ch = lattice[0] // size[0], lattice[1] // size[1]
    expected = []
    for y in range(size[1]):
        for x in range(size[0]):
            cell = [fine.getpixel((x * cw + i, y * ch + j)) for j in range(ch) for i in range(cw)]
            valid = [p for p in cell if p[3]]
            if valid and 2 * len(valid) >= len(cell):
                rgb = tuple((sum(p[c] for p in valid) + len(valid) // 2) // len(valid) for c in range(3))
                expected.append((*rgb, 255))
            else:
                expected.append(CLEAR)
    image, = pixelize_frames([source], size)
    assert image.tobytes() == bytes(channel for pixel in expected for channel in pixel)


def test_chroma_key_external_mask_and_opaque_input():
    source = Image.new("RGB", (5, 1), (0, 255, 0))
    source.putdata([(0, 255, 0), (0, 254, 0), RED[:3], BLUE[:3], CYAN[:3]])
    opaque, = pixelize_frames([source], source.size)
    assert opaque.getchannel("A").getextrema() == (255, 255)
    mask = Image.new("L", source.size)
    mask.putdata([255, 255, 127, 128, 0])
    cut, = pixelize_frames([source], source.size, chroma_key="#00ff00", foreground_masks=[mask])
    expected = Image.new("RGBA", source.size)
    expected.putdata([CLEAR, (0, 254, 0, 255), CLEAR, BLUE, CLEAR])
    assert cut.tobytes() == expected.tobytes()


def test_shared_palette_includes_colours_beyond_256_and_maps_off_palette():
    colours = [(i % 256, i // 256, 19) for i in range(300)]
    palette = ["#%02x%02x%02x" % rgb for rgb in colours]
    source = Image.new("RGB", (100, 3))
    source.putdata(colours)
    changed = source.copy()
    changed.putpixel((0, 0), (255, 255, 255))
    native, remapped = pixelize_frames((source, changed), source.size, palette=palette)
    assert native.tobytes() == source.convert("RGBA").tobytes()
    assert remapped.getpixel((0, 0))[:3] in colours
    assert remapped.tobytes()[4:] == native.tobytes()[4:]
    assert pixelize_frames([changed], source.size, palette=palette)[0].tobytes() == remapped.tobytes()


@pytest.mark.parametrize("options", [
    {"palette": []}, {"palette": ["green"]}, {"chroma_key": "green"},
    {"alpha_threshold": 0}, {"min_coverage": float("nan")}, {"min_coverage": 1.1},
    {"foreground_masks": []}, {"foreground_masks": [None]},
    {"foreground_masks": [Image.new("L", (1, 1))]}, {"foreground_masks": [Image.new("RGB", (9, 5))]},
])
def test_pixelize_rejects_invalid_options(options):
    with pytest.raises(ValueError):
        pixelize_frames([marker(1)], (7, 3), **options)


def test_invalid_grids_and_empty_sequences():
    with pytest.raises(ValueError, match="at least one"):
        select_effective_frames([], 2)
    with pytest.raises(ValueError, match="requested_frames"):
        select_effective_frames([marker(1)], 0)
    with pytest.raises(ValueError, match="target_size"):
        pixelize_frames([marker(1)], (0, 3))
    with pytest.raises(ValueError, match="share"):
        pixelize_frames([marker(1), marker(1, size=(7, 5))], (7, 3))


def test_m0_fixture_raw_evidence_to_fixed_grid_and_calibrated_copy(tmp_path):
    actor, prop = tmp_path / "actor.png", tmp_path / "prop.png"
    marker(1).save(actor)
    marker(4, colour=RED).save(prop)
    plan = InteractionEventPlan.model_validate({
        "spec": {"event_id": "touch", "prompt": "Touch and hold.", "interaction_kind": "contact",
                 "actor_image": FileRef.capture(tmp_path, actor), "prop_image": FileRef.capture(tmp_path, prop),
                 "stage_width": 27, "stage_height": 15, "fps": 9.5, "total_frames": 5},
        "choreography": {
            "stage": {"width": 27, "height": 15, "actor_rect": [0, 1, 11, 12],
                      "prop_rect": [11, 2, 12, 11], "ground_y": 13},
            "actor_effector": {"name": "tip", "xy": [3, 6], "source": "visible"},
            "prop_target": {"name": "target", "xy": [12, 7], "source": "visible"},
            "phases": [{"phase_id": "contact", "label": "hold", "start_frame": 0, "end_frame": 5,
                        "contact_active": True, "actor_motion": "hold", "prop_motion": "hold"}],
            "contact_frame": 0,
        },
    })
    ledger = ExperimentLedger(tmp_path / "ledger.db")
    ledger.record_plan(plan, tmp_path)
    backend = load_backend("fixture", tmp_path)
    request = plan.for_track(request_id="offline-actor", arm="coupled_dual_track", track="actor", seed=9)
    compiled = backend.compile_request(request)
    assert backend.submit(compiled, ledger).state == "submitted"
    assert backend.refresh(compiled, ledger).state == "completed"
    result = ledger.result(request.request_id)
    fingerprint = result.fingerprint()
    raw = []
    for ref in result.raw_frames:
        with Image.open(BytesIO(ref.read_bytes(tmp_path))) as frame:
            raw.append(frame.convert("RGBA"))
    selection = select_effective_frames(raw, request.target_frames)
    assert selection.effective_indices == result.effective_indices
    grid = pixelize_frames([raw[i] for i in selection.effective_indices], (result.width, result.height))
    calibrated = align_l1(grid, shift_xy_px=(1, 0), budget=L1Budget(1, 0))
    assert len(calibrated.frames) == 5 and result.fps == 9.5
    assert calibrated.frames[0].getbbox() == (13, 7, 14, 8)
    assert grid[0].getbbox() == (12, 7, 13, 8)
    assert ledger.result(request.request_id).fingerprint() == fingerprint
    for ref in result.raw_frames:
        ref.read_bytes(tmp_path)  # re-check the hash of every original file after processing
