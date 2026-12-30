"""Comprehensive unit, adversarial, full-scale & oracle tests for Phase 2 Core (`temporal_rd.py`)."""
from __future__ import annotations

import ast
from fractions import Fraction
import hashlib
import itertools
from pathlib import Path

import numpy as np
import pytest

from sprite_pipeline.coip import temporal_rd as trd
from sprite_pipeline.coip.ledger import LedgerConflict


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_real_clock(num_frames: int, *, start_ticks: int = 0) -> trd.RationalClock:
    """Real Vidu/MP4 clock: time_base=1/12288, frame_duration=512 (25->25/24s, 49->49/24s)."""
    tb = Fraction(1, 12288)
    pts = [start_ticks + i * 512 for i in range(num_frames)]
    durs = [512] * num_frames
    return trd.build_rational_clock(
        tb, pts, frame_durations_ticks=durs, cfr_frame_rate=Fraction(24, 1),
    )


def _make_v2_observation(
    clock: trd.RationalClock,
    *,
    positions: list[float | None] | None = None,
    activations: list[float | None] | None = None,
    contact_statuses: list[str] | None = None,
    scopes: list[str] | None = None,
    failures: list[dict] | None = None,
) -> dict:
    n = clock.num_frames
    pos = [float(i) for i in range(n)] if positions is None else positions
    act = [None] * n if activations is None else activations
    statuses = ["adjacent"] * n if contact_statuses is None else contact_statuses
    sc = ["projected_boxes"] * n if scopes is None else scopes
    rows = []
    for i in range(n):
        rows.append({
            "index": i,
            "pts": float(clock.pts_seconds[i]),
            "scope": sc[i],
            "direction": "right",
            "contact": {
                "status": statuses[i],
                "rows": 4,
                "valid": 4 if statuses[i] != "unknown" else 0,
                "unknown": 0 if statuses[i] != "unknown" else 4,
                "shared_edge": 4 if statuses[i] == "adjacent" else 0,
                "empty_columns": 0 if statuses[i] in ("adjacent", "overlap") else (2 if statuses[i] == "separated" else None),
            },
            "position": pos[i],
            "bounds": [0, 0, 8, 8],
            "span": None,
            "activation": act[i],
            "axis_gap": 0 if statuses[i] in ("adjacent", "overlap") else (2 if statuses[i] == "separated" else None),
            "outline_gap": 0,
            "required": False,
        })
    return {
        "frames": rows,
        "failures": list(failures or []),
        "first_adjacent": next((i for i, s in enumerate(statuses) if s == "adjacent"), None),
        "response": None,
        "latency_ms": None,
        "order": {
            "contact_first": False,
            "first_possible": None,
            "first_part_edge": None,
            "before_contact": [],
            "hinge_envelope": [],
        },
        "unknown": sum(1 for s in statuses if s == "unknown"),
        "required": [],
        "unobserved": [],
    }


def _make_synthetic_clip(
    n: int,
    h: int = 8,
    w: int = 12,
    *,
    seed: int = 1234,
    partial_alpha: bool = False,
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    frames = np.zeros((n, h, w, 4), dtype=np.uint8)
    for i in range(n):
        x0 = min(w - 4, int(round(i * (w - 4) / max(1, n - 1))))
        frames[i, 2:6, x0:x0 + 4, 0] = np.uint8(60 + (150 * i) // max(1, n - 1))
        frames[i, 2:6, x0:x0 + 4, 1] = np.uint8(180 - (80 * i) // max(1, n - 1))
        frames[i, 2:6, x0:x0 + 4, 2] = np.uint8(90 + int(rng.integers(0, 20)))
        frames[i, 2:6, x0:x0 + 4, 3] = np.uint8(255)
        if partial_alpha:
            frames[i, 1, x0:x0 + 4, :3] = np.uint8(200)
            frames[i, 1, x0:x0 + 4, 3] = np.uint8(128)
        # Hidden RGB behind transparent pixels should be zeroed by premultiplication.
        frames[i, 0, :, :3] = rng.integers(0, 256, size=(w, 3), dtype=np.uint8)
        frames[i, 0, :, 3] = 0
    return frames


# ---------------------------------------------------------------------------
# 0. Zero V3 Module Imports Contract
# ---------------------------------------------------------------------------


def test_zero_v3_module_imports():
    source_path = Path(trd.__file__).resolve()
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    forbidden_v3 = {
        "rhythm_distiller",
        "interleaving_25d",
        "visibility_atlas",
        "pixel_restoration",
        "v3_observation",
        "pipeline_v3",
        "micro_state_machine",
        "upstream_scaffolding",
    }
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_names.update(node.module.split("."))
            for alias in node.names:
                imported_names.add(alias.name)
    assert imported_names.isdisjoint(forbidden_v3), f"Forbidden V3 import detected: {imported_names & forbidden_v3}"


# ---------------------------------------------------------------------------
# 1. Exact Rational Clock, 25/49-Frame Mapping, VFR, Malformed & Sidecar Tests
# ---------------------------------------------------------------------------


def test_real_25_and_49_frame_rational_mapping():
    clock_25 = _make_real_clock(25)
    assert clock_25.time_base == Fraction(1, 12288)
    assert clock_25.duration_seconds == Fraction(25, 24)
    assert not clock_25.is_vfr
    assert clock_25.terminal_duration_source == "frame_duration"

    b25 = clock_25.map_boundaries_to_ticks(24)
    assert b25[0] == Fraction(0, 1)
    assert b25[-1] == Fraction(24, 1)
    # 25th frame (index 24) MUST contribute exactly 24/25 delivery ticks!
    assert b25[25] - b25[24] == Fraction(24, 25)

    w25_exact = trd.interval_overlap_weights_exact(clock_25, 24)
    assert len(w25_exact) == 24 and len(w25_exact[0]) == 25
    assert all(sum(row, Fraction(0)) == Fraction(1) for row in w25_exact)
    col_sums_25 = [sum((w25_exact[m][i] for m in range(24)), Fraction(0)) for i in range(25)]
    assert all(c == Fraction(24, 25) for c in col_sums_25)
    assert col_sums_25[-1] == Fraction(24, 25)

    clock_49 = _make_real_clock(49)
    assert clock_49.duration_seconds == Fraction(49, 24)
    b49 = clock_49.map_boundaries_to_ticks(48)
    assert b49[0] == Fraction(0, 1)
    assert b49[-1] == Fraction(48, 1)
    # 49th frame (index 48) MUST contribute exactly 48/49 delivery ticks!
    assert b49[49] - b49[48] == Fraction(48, 49)

    w49_exact = trd.interval_overlap_weights_exact(clock_49, 48)
    assert len(w49_exact) == 48 and len(w49_exact[0]) == 49
    assert all(sum(row, Fraction(0)) == Fraction(1) for row in w49_exact)
    col_sums_49 = [sum((w49_exact[m][i] for m in range(48)), Fraction(0)) for i in range(49)]
    assert all(c == Fraction(48, 49) for c in col_sums_49)
    assert col_sums_49[-1] == Fraction(48, 49)


def test_ffprobe_parsing_and_fallback_chain():
    # 1) Positive final frame duration via ffprobe
    stream = {
        "time_base": "1/12288",
        "start_pts": 0,
        "duration_ts": 25 * 512,
        "avg_frame_rate": "24/1",
        "r_frame_rate": "24/1",
    }
    frames = [{"pts": i * 512, "duration": 512} for i in range(25)]
    clk = trd.RationalClock.from_ffprobe(stream, frames)
    assert clk.duration_seconds == Fraction(25, 24)
    assert clk.terminal_duration_source == "frame_duration"

    # 2) Fallback to verified stream end when final frame duration is "N/A"
    frames_na = [{"pts": i * 512, "duration": "N/A"} for i in range(25)]
    clk_stream = trd.RationalClock.from_ffprobe(stream, frames_na)
    assert clk_stream.duration_seconds == Fraction(25, 24)
    assert clk_stream.terminal_duration_source == "stream_end"

    # 3) Fallback to explicit CFR inference when both final duration and stream end absent
    stream_no_end = {"time_base": "1/12288", "avg_frame_rate": "24/1", "r_frame_rate": "24/1"}
    with pytest.raises(ValueError, match="unresolved terminal frame duration"):
        trd.RationalClock.from_ffprobe(stream_no_end, frames_na, allow_cfr_inference=False)
    clk_cfr = trd.RationalClock.from_ffprobe(stream_no_end, frames_na, allow_cfr_inference=True)
    assert clk_cfr.duration_seconds == Fraction(25, 24)
    assert clk_cfr.terminal_duration_source == "cfr_inferred"

    # 4) Refuse CFR inference on a VFR stream (M6)
    vfr_frames = [{"pts": 0, "duration": "N/A"}, {"pts": 512, "duration": "N/A"}, {"pts": 1536, "duration": "N/A"}]
    with pytest.raises(ValueError, match="refusing CFR inference"):
        trd.RationalClock.from_ffprobe(stream_no_end, vfr_frames, allow_cfr_inference=True)


def test_vfr_negative_start_single_frame_and_malformed_clocks():
    # VFR with negative start PTS: preserves raw_pts_ticks while normalizing pts_seconds[0] == 0.
    vfr = trd.build_rational_clock(
        Fraction(1, 1000),
        pts_ticks=[-200, -100, 150, 200],
        frame_durations_ticks=[100, 250, 50, 100],
    )
    assert vfr.is_vfr
    assert vfr.raw_start_ticks == -200
    assert vfr.raw_pts_ticks == (-200, -100, 150, 200)
    assert vfr.raw_pts_seconds[0] == Fraction(-1, 5)
    assert vfr.pts_seconds[0] == Fraction(0)
    assert vfr.duration_seconds == Fraction(1, 2)  # 500 ms total
    w = trd.interval_overlap_weights_exact(vfr, 10)
    assert [sum((w[m][i] for m in range(10)), Fraction(0)) for i in range(4)] == [
        Fraction(2, 1), Fraction(5, 1), Fraction(1, 1), Fraction(2, 1),
    ]

    # Single-frame edges
    single = trd.build_rational_clock(Fraction(1, 24), [0], frame_durations_ticks=[1])
    assert single.num_frames == 1 and single.duration_seconds == Fraction(1, 24)
    w_single = trd.interval_overlap_weights_exact(single, 4)
    assert all(row == [Fraction(1, 1)] for row in w_single)
    with pytest.raises(ValueError, match="unresolved terminal"):
        trd.build_rational_clock(Fraction(1, 24), [0])
    single_cfr = trd.build_rational_clock(
        Fraction(1, 24), [0], cfr_frame_rate=Fraction(24, 1), allow_cfr_inference=True,
    )
    assert single_cfr.duration_seconds == Fraction(1, 24)

    # Malformed / contradictory inputs MUST be rejected.
    with pytest.raises(ValueError):
        trd.build_rational_clock(Fraction(1, 24), [])
    with pytest.raises(ValueError, match="strictly increasing"):
        trd.build_rational_clock(Fraction(1, 24), [0, 1, 1, 2], frame_durations_ticks=[1, 1, 1, 1])
    with pytest.raises(ValueError, match="strictly increasing"):
        trd.build_rational_clock(Fraction(1, 24), [0, 2, 1], frame_durations_ticks=[2, 1, 1])
    with pytest.raises(ValueError, match="length"):
        trd.build_rational_clock(Fraction(1, 24), [0, 1, 2], frame_durations_ticks=[1, 1])
    with pytest.raises(ValueError, match="positive"):
        trd.build_rational_clock(Fraction(1, 24), [0, 1], frame_durations_ticks=[1, 0])
    with pytest.raises(ValueError, match="contradictory frame duration"):
        trd.build_rational_clock(Fraction(1, 24), [0, 1, 3], frame_durations_ticks=[2, 2, 1])
    with pytest.raises(ValueError, match="contradictory terminal metadata"):
        trd.build_rational_clock(
            Fraction(1, 24), [0, 1], frame_durations_ticks=[1, 1], stream_duration_ticks=5,
        )
    with pytest.raises(ValueError, match="contradictory stream end"):
        trd.build_rational_clock(Fraction(1, 24), [0, 2], stream_duration_ticks=2)


def test_clock_sidecar_isolation_and_ledger_conflict(tmp_path: Path):
    digest = hashlib.sha256(b"route-a-test-video").hexdigest()
    other_digest = hashlib.sha256(b"different-video").hexdigest()
    path = trd.clock_sidecar_path(digest)
    assert path == f"coip-video-clock/v1/{digest}.json"
    assert not path.startswith("coip-video/")  # Never collides with legacy VideoFrames JSON.

    clock25 = _make_real_clock(25)
    ref1 = trd.publish_clock_sidecar(tmp_path, digest, clock25)
    # Repeated identical publication is idempotent.
    ref2 = trd.publish_clock_sidecar(tmp_path, digest, clock25)
    assert ref1 == ref2

    loaded = trd.load_clock_sidecar(ref1.read_bytes(tmp_path), digest, expected_frame_count=25)
    assert loaded == clock25

    # Wrong digest, wrong frame count, and wrong schema version rejected.
    with pytest.raises(ValueError, match="digest mismatch"):
        trd.load_clock_sidecar(ref1.read_bytes(tmp_path), other_digest, expected_frame_count=25)
    with pytest.raises(ValueError, match="frame_count"):
        trd.load_clock_sidecar(ref1.read_bytes(tmp_path), digest, expected_frame_count=49)
    with pytest.raises(ValueError, match="version mismatch"):
        trd.load_clock_sidecar(ref1.read_bytes(tmp_path), digest, expected_schema_version=2)

    # Conflicting clock content for the same digest+version triggers immutable LedgerConflict!
    clock49 = _make_real_clock(49)
    with pytest.raises(LedgerConflict):
        trd.publish_clock_sidecar(tmp_path, digest, clock49)


# ---------------------------------------------------------------------------
# 2. Canonical Premultiplied RGBA Distortion & Direct Numerical Oracle (H12, R2-H6)
# ---------------------------------------------------------------------------


def test_premultiplied_alpha_conventions_empty_partial_and_hidden_rgb():
    # Frame 0: completely transparent with garbage hidden RGB
    # Frame 1: completely transparent with different hidden RGB
    # Frame 2: half-transparent white pixel (255, 255, 255, 128) at (0,0)
    # Frame 3: opaque white pixel (255, 255, 255, 255) at (0,0)
    frames = np.zeros((4, 2, 2, 4), dtype=np.uint8)
    frames[0, :, :, :3] = 250
    frames[1, :, :, :3] = 10
    frames[2, 0, 0] = [255, 255, 255, 128]
    frames[2, 1, 1] = [200, 100, 50, 0]  # hidden RGB behind alpha=0
    frames[3, 0, 0] = [255, 255, 255, 255]

    d_rgb, d_alpha = trd.build_pairwise_distortion_matrices(frames)
    # Empty union -> exact 0.0
    assert d_rgb[0, 1] == 0.0 and d_alpha[0, 1] == 0.0
    # Half-transparent white vs transparent: premul RGB = (128,128,128) vs (0,0,0), |union| = 1
    # RGB L1 = (3 * 128) / (765 * 1) = 128 / 255; Alpha L1 = 128 / 255
    assert abs(d_rgb[0, 2] - (128.0 / 255.0)) < 1e-15
    assert abs(d_alpha[0, 2] - (128.0 / 255.0)) < 1e-15
    # Half-transparent white vs opaque white: premul diff = 255 - 128 = 127 per channel
    assert abs(d_rgb[2, 3] - (127.0 / 255.0)) < 1e-15
    assert abs(d_alpha[2, 3] - (127.0 / 255.0)) < 1e-15
    # Perturbing hidden RGB on frame 2 changes nothing!
    frames_perturbed = frames.copy()
    frames_perturbed[2, 1, 1, :3] = [1, 2, 3]
    d_rgb_p, d_alpha_p = trd.build_pairwise_distortion_matrices(frames_perturbed)
    assert np.array_equal(d_rgb, d_rgb_p)
    assert np.array_equal(d_alpha, d_alpha_p)


def test_pairwise_distortion_ignores_only_globally_transparent_pixels():
    rng = np.random.default_rng(917)
    pixels = rng.integers(0, 256, size=(6, 1, 12, 4), dtype=np.uint8)
    pixels[::2, :, ::2, 3] = 0
    pixels[1::2, :, 1::2, 3] = 0
    padded = rng.integers(0, 256, size=(6, 7, 9, 4), dtype=np.uint8)
    padded[..., 3] = 0
    assert all(not matrix.any() for matrix in trd.build_pairwise_distortion_matrices(padded))
    padded[:, 1::2, 1:8:2] = pixels.reshape(6, 3, 4, 4)
    for sparse, dense in zip(trd.build_pairwise_distortion_matrices(padded),
                             trd.build_pairwise_distortion_matrices(pixels), strict=True):
        np.testing.assert_array_equal(sparse, dense)


@pytest.mark.parametrize("n,m,vfr", [(25, 24, False), (49, 48, False), (11, 16, True)])
def test_direct_interval_distortion_oracle_matches_dw_t(n: int, m: int, vfr: bool):
    frames = _make_synthetic_clip(n, h=6, w=10, seed=100 + n, partial_alpha=True)
    if vfr:
        durs = [256 if i % 3 == 0 else 512 if i % 3 == 1 else 768 for i in range(n)]
        pts = list(itertools.accumulate([0, *durs[:-1]]))
        clock = trd.build_rational_clock(Fraction(1, 12288), pts, frame_durations_ticks=durs)
    else:
        clock = _make_real_clock(n)

    tables = trd.build_interval_distortion_tables(frames, clock, m)
    indices = [0, n // 4, n // 2, (3 * n) // 4, n - 1]
    base_hold = m // len(indices)
    holds = [base_hold] * (len(indices) - 1) + [m - base_hold * (len(indices) - 1)]
    oracle = trd.direct_interval_distortion_oracle(
        frames, clock, m, source_indices=indices, hold_ticks=holds,
    )

    rgb_err = float(np.max(np.abs(tables["tick_rgb_l1"] - oracle["tick_rgb_l1"])))
    alpha_err = float(np.max(np.abs(tables["tick_alpha_l1"] - oracle["tick_alpha_l1"])))
    assert rgb_err < 1e-12, f"RGB oracle mismatch: {rgb_err}"
    assert alpha_err < 1e-12, f"Alpha oracle mismatch: {alpha_err}"

    # Verify method-independent delivered-frame evaluation matches direct oracle.
    delivered_eval = trd.evaluate_delivered_frames_against_clip(
        frames[indices], holds, frames, clock, m,
    )
    assert abs(delivered_eval["total_rgb_l1"] - oracle["sheet_total_rgb_l1"]) < 1e-12
    assert abs(delivered_eval["total_alpha_l1"] - oracle["sheet_total_alpha_l1"]) < 1e-12


# ---------------------------------------------------------------------------
# 3. V2 -> Temporal Observation Adapter (H13, R2-H6)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("motion", ["translate", "rotate_2d", "hinge_swing", "in_place"])
def test_v2_adapter_all_four_motion_families(motion: str):
    clock = _make_real_clock(12)
    adapter = trd.V2TemporalAdapter()
    statuses = ["separated", "separated", "adjacent", "adjacent", "adjacent", "adjacent",
                "adjacent", "adjacent", "adjacent", "adjacent", "separated", "separated"]
    if motion == "in_place":
        # Isolated flash at frame 2 (NOT sustained), sustained activation starting at frame 5 (frames 5 & 6 >= 0.5)
        activations = [0.0, 0.0, 0.7, 0.0, 0.2, 0.6, 0.8, 0.9, 1.0, 1.0, 1.0, 1.0]
        obs = _make_v2_observation(clock, positions=[None] * 12, activations=activations, contact_statuses=statuses)
        kin = {"motion": "in_place", "interaction": {"contact": [0.15, 0.85], "contact_first": True}}
        tl = adapter.adapt(clock, kin, obs)
        assert tl.appearance is True
        assert tl.on == 5  # Two consecutive frames >= 0.5 (isolated flash at frame 2 ignored!)
        assert tl.eligible[2] is False  # Isolated pre-onset flash filtered out
        assert tl.touch == 2
        assert tl.done == 5
        assert tl.release == 10
    else:
        positions = [0.0, 0.0, 0.0, 2.0, 4.0, 6.0, 8.0, 10.0, 10.0, 10.0, 10.0, 10.0]
        obs = _make_v2_observation(clock, positions=positions, contact_statuses=statuses)
        kin = {"motion": motion, "amount": 10}
        tl = adapter.adapt(clock, kin, obs)
        assert tl.motion == motion
        assert tl.appearance is False
        assert tl.touch == 2
        assert tl.on == 3
        assert tl.done == 7
        assert tl.release == 10
        # Default contact_first: True only for hinge_swing when omitted (contact_order.py:16)
        assert tl.contact_first is (motion == "hinge_swing")


def test_v2_adapter_unknown_preservation_and_measured_vs_delivered():
    clock = _make_real_clock(10)
    adapter = trd.V2TemporalAdapter()
    # Measured source has unknown at frames 3, 4 and silhouette_proxy at frame 8, 9 (no confirmed release!)
    src_statuses = ["separated", "adjacent", "adjacent", "unknown", "unknown",
                    "adjacent", "adjacent", "adjacent", "separated", "separated"]
    src_scopes = ["projected_boxes"] * 8 + ["silhouette_proxy", "silhouette_proxy"]
    positions = [0.0, 0.0, 2.0, 4.0, 6.0, 8.0, 10.0, 10.0, 10.0, 10.0]
    src_obs = _make_v2_observation(clock, positions=positions, contact_statuses=src_statuses, scopes=src_scopes)
    # Repaired/delivered tries to claim "adjacent" at frame 3 where measured was "unknown"
    deliv_statuses = ["separated", "adjacent", "adjacent", "adjacent", "unknown",
                      "adjacent", "adjacent", "adjacent", "separated", "separated"]
    deliv_obs = _make_v2_observation(clock, positions=positions, contact_statuses=deliv_statuses, scopes=src_scopes)

    tl = adapter.adapt(
        clock,
        {"motion": "translate", "interaction": {"contact_first": True}},
        src_obs,
        delivered_observation=deliv_obs,
    )
    # Frame 3 MUST stay unknown (repaired layer cannot fabricate contact!).
    assert tl.measured_contact_states[3] == "unknown"
    assert tl.delivered_contact_states[3] == "contact"
    assert tl.contact_states[3] == "unknown"
    assert tl.contact[3] is False and tl.separated[3] is False and tl.unknown_contact[3] is True
    # Frames 8 & 9 are silhouette_proxy -> "unknown", so release MUST be None (unknown never certifies release!).
    assert tl.contact_states[8] == "unknown" and tl.contact_states[9] == "unknown"
    assert tl.release is None


def test_v2_adapter_reversible_non_contact_first_and_policy_rejections():
    clock = _make_real_clock(10)
    adapter = trd.V2TemporalAdapter()

    # Reversible return-to-start interaction with non-contact-first profile
    positions = [0.0, 0.0, 3.0, 6.0, 10.0, 10.0, 6.0, 3.0, 0.0, 0.0]
    obs = _make_v2_observation(clock, positions=positions, contact_statuses=["unknown"] * 10)
    tl_rev = adapter.adapt(
        clock,
        {"motion": "translate", "interaction": {"reversible": True, "contact_first": False}},
        obs,
    )
    assert tl_rev.reversible is True
    assert tl_rev.contact_first is False
    assert tl_rev.touch is None
    assert tl_rev.on == 2
    assert tl_rev.done == 4  # Peak excursion at q=1.0
    assert tl_rev.q[-1] == 0.0

    # Solve DP on reversible non-contact-first timeline!
    dist = np.zeros((10, 10), dtype=np.float64)
    cost = np.ones((10, 16), dtype=np.float64)
    prob = trd.ConstrainedRDProblem(tl_rev, dist, cost, k=5, m=16, base_hz=24)
    sheet = trd.solve_constrained_rd_dp(prob)
    assert sheet is not None
    audit = trd.audit_delivered_sheet(tl_rev, sheet, dist, expected_k=5, expected_total_ticks=16)
    assert audit["causal_ok"], audit["causal_errors"]

    # Unsupported policy combinations MUST raise ValueError.
    with pytest.raises(ValueError, match="unsupported motion"):
        adapter.adapt(clock, {"motion": "telekinesis"}, obs)
    with pytest.raises(ValueError, match="unsupported policy combination"):
        adapter.adapt(
            clock,
            {"motion": "translate", "interaction": {"contact": [0.3, 0.7], "response": [0.1, 0.5], "contact_first": True}},
            obs,
        )
    with pytest.raises(ValueError, match="unsupported policy combination"):
        adapter.adapt(
            clock,
            {"motion": "translate", "interaction": {"reversible": True}},
            obs,
            require_monotone_terminal=True,
        )
    with pytest.raises(ValueError, match="unsupported policy combination"):
        adapter.adapt(
            clock,
            {"motion": "translate", "interaction": {"contact_first": False}},
            obs,
            strict_contact_before_response=True,
        )


def test_v2_monotonic_veto_cannot_be_overridden():
    clock = _make_real_clock(12)
    adapter = trd.V2TemporalAdapter()
    statuses = ["separated", "adjacent", "adjacent", "adjacent", "adjacent", "adjacent",
                "adjacent", "adjacent", "adjacent", "separated", "separated", "separated"]
    positions = [0.0, 0.0, 2.0, 4.0, 6.0, 8.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0]
    obs = _make_v2_observation(clock, positions=positions, contact_statuses=statuses)

    tl_vetoed = adapter.adapt(
        clock,
        {"motion": "translate", "interaction": {"contact_first": True, "grip": "wrapped"}},
        obs,
        v2_vetoes=["v2_endpoint_iou_below_88"],
    )
    assert "v2_wrapped_grip" in tl_vetoed.v2_vetoes
    assert "v2_endpoint_iou_below_88" in tl_vetoed.v2_vetoes

    dist = np.full((12, 12), 0.1, dtype=np.float64)
    np.fill_diagonal(dist, 0.0)
    cost = np.ones((12, 24), dtype=np.float64)
    res = trd.solve_with_honest_fallback(tl_vetoed, dist, cost, k=8, m=24, params=trd.TemporalRDParams.for_1s())
    assert res["dual_track_feasible"] is False
    assert "v2_wrapped_grip" in res["reasons"]
    assert "v2_endpoint_iou_below_88" in res["reasons"]
    assert res["sheet"].mode == "merged_fallback"


# ---------------------------------------------------------------------------
# 4. Exact Rational ms Bounds, Canonical Fixtures, Independent Auditor & Oracles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ticks,k,shared", [(24, 8, True), (48, 8, False), (48, 5, False)])
def test_merged_fallback_solves_once_on_the_delivered_reference(ticks, k, shared):
    from unittest.mock import patch
    from sprite_pipeline.coip.event_sampling import sample_branch_rd

    clock = _make_real_clock(ticks + 1)
    purified = _make_synthetic_clip(ticks + 1, partial_alpha=True)
    candidate = purified if shared else np.zeros_like(purified)
    with (
        patch.object(trd, "solve_constrained_rd_dp", wraps=trd.solve_constrained_rd_dp) as solve,
        patch.object(trd, "build_pairwise_distortion_matrices", wraps=trd.build_pairwise_distortion_matrices) as build,
    ):
        result = sample_branch_rd(
            clock, candidate, None, None, {}, {"motion": "in_place"}, k=k, total_ticks=ticks,
            fallback_frames_rgba=purified,
        )

    modes = ["constrained_rd", "cap_matched_rd"]
    if k == 5:  # Five slots cannot cover 48 ticks at the 8-tick cap.
        modes.append("unconstrained_rd")
    assert [call.kwargs["mode"] for call in solve.call_args_list] == modes
    assert build.call_count == (1 if shared else 2)
    assert not result["dual_track_feasible"] and result["fallback_schedule_audit"]["schedule_ok"]
    oracle = trd.direct_interval_distortion_oracle(
        purified, clock, ticks, source_indices=result["indices"], hold_ticks=result["hold_ticks"],
    )
    assert result["objective_cost"] == pytest.approx(oracle["sheet_total_rgb_l1"], abs=1e-12)


def test_rational_ms_bounds_and_canonical_1s_2s_fixtures():
    # Exact rational 1000/3 ms admits 8 ticks @ 24 Hz; truncated 333 ms rejects 8 ticks!
    assert trd.ms_to_max_ticks(Fraction(1000, 3), 24) == 8
    assert trd.ms_to_max_ticks(Fraction(333, 1), 24) == 7
    assert trd.ms_to_max_ticks(Fraction(250, 1), 24) == 6
    assert trd.DEFAULT_TEMPORAL_RD_PARAMS.max_hold_ms == Fraction(1000, 3)

    # Canonical 2s fixture [4,6,5,8,7,5,6,7] -> boundaries [0,4,10,15,23,30,35,41,48]
    clock49 = _make_real_clock(49)
    holds_2s = [4, 6, 5, 8, 7, 5, 6, 7]
    indices_2s = [0, 6, 12, 18, 25, 32, 40, 48]
    sheet_2s = trd.ExposureSheet.from_schedule(
        indices_2s, holds_2s, [float(clock49.pts_seconds[i]) for i in indices_2s], base_hz=24,
    )
    assert sheet_2s.clock_version == 1
    assert sheet_2s.base_hz == 24
    assert sheet_2s.total_ticks == 48
    assert sheet_2s.hold_ticks == sheet_2s.frame_durations == tuple(holds_2s)
    assert sheet_2s.boundaries_ticks == (0, 4, 10, 15, 23, 30, 35, 41, 48)

    # Canonical 1s fixture [2,4,2,4,4,2,3,3] -> boundaries [0,2,6,8,12,16,18,21,24]
    clock25 = _make_real_clock(25)
    holds_1s = [2, 4, 2, 4, 4, 2, 3, 3]
    indices_1s = [0, 3, 7, 10, 14, 18, 21, 24]
    sheet_1s = trd.ExposureSheet.from_schedule(
        indices_1s, holds_1s, [float(clock25.pts_seconds[i]) for i in indices_1s], base_hz=24,
    )
    assert sheet_1s.total_ticks == 24
    assert sheet_1s.hold_ticks == sheet_1s.frame_durations == tuple(holds_1s)
    assert sheet_1s.boundaries_ticks == (0, 2, 6, 8, 12, 16, 18, 21, 24)

    # Build a clean 49-frame timeline (touch=6 at ~5.88 ticks, release=35 at ~34.29 ticks)
    # and verify auditor admits 2s fixture under exact 1000/3 ms and REJECTS it under
    # truncated 333 ms or mismatched external K / M / endpoints / slot defects!
    statuses = ["separated"] * 6 + ["adjacent"] * 29 + ["separated"] * 14
    positions = [0.0] * 12 + [float(i - 11) for i in range(12, 32)] + [20.0] * 17
    obs49 = _make_v2_observation(clock49, positions=positions, contact_statuses=statuses)
    tl49 = trd.V2TemporalAdapter().adapt(
        clock49, {"motion": "translate", "interaction": {"contact_first": True}}, obs49,
    )
    dist49 = np.full((49, 49), 0.2, dtype=np.float64)
    np.fill_diagonal(dist49, 0.0)

    audit_ok = trd.audit_delivered_sheet(
        tl49, sheet_2s, dist49, expected_k=8, expected_total_ticks=48, params=trd.TemporalRDParams.for_2s(),
    )
    assert audit_ok["causal_ok"], audit_ok["causal_errors"]
    shifted_pts = trd.ExposureSheet.from_schedule(indices_2s, holds_2s, [t + 1 / 24 for t in sheet_2s.pts_seconds])
    bounds = dict(expected_k=8, expected_total_ticks=48)
    assert "source_pts_mismatch" in trd.audit_delivered_sheet(tl49, shifted_pts, dist49, **bounds)["causal_errors"]
    invalid = dist49.copy()
    invalid[indices_2s[0], indices_2s[1]] = np.nan
    with pytest.raises(ValueError, match="finite"):
        trd.audit_delivered_sheet(tl49, sheet_2s, invalid, **bounds)
    with pytest.raises(ValueError, match="finite"):
        trd.check_declarative_feasibility(tl49, invalid, indices_2s, holds_2s, **bounds)

    # Truncated 333 ms MUST reject the 8-tick hold!
    audit_333 = trd.audit_delivered_sheet(
        tl49, sheet_2s, dist49, expected_k=8, expected_total_ticks=48,
        params=trd.TemporalRDParams(max_hold_ms=Fraction(333, 1)),
    )
    assert not audit_333["causal_ok"]
    assert "max_hold_exceeded" in audit_333["causal_errors"]

    # Independent external K / M / base_hz / slot_valid_flags / source_gap verification
    audit_wrong_m = trd.audit_delivered_sheet(
        tl49, sheet_2s, dist49, expected_k=8, expected_total_ticks=24, params=trd.TemporalRDParams.for_2s(),
    )
    assert not audit_wrong_m["causal_ok"]
    assert "total_ticks_mismatch" in audit_wrong_m["causal_errors"]

    audit_wrong_k = trd.audit_delivered_sheet(
        tl49, sheet_2s, dist49, expected_k=6, expected_total_ticks=48, params=trd.TemporalRDParams.for_2s(),
    )
    assert not audit_wrong_k["causal_ok"]
    assert "slot_count_mismatch" in audit_wrong_k["causal_errors"]

    audit_defect = trd.audit_delivered_sheet(
        tl49, sheet_2s, dist49, expected_k=8, expected_total_ticks=48,
        params=trd.TemporalRDParams.for_2s(),
        slot_valid_flags=[True, True, False, True, True, True, True, True],
    )
    assert not audit_defect["causal_ok"]
    assert "delivered_slot_anatomical_defect" in audit_defect["causal_errors"]

    # Also verify 1s fixture [2,4,2,4,4,2,3,3] cleanly passes under TemporalRDParams.for_1s() (250 ms = 6 ticks).
    # touch=3 (u=2.88 > 2), done=14 (u=13.44), release=16 (u=15.36 < 16), slot 5 starts at tick 16 with j=18.
    statuses25 = ["separated"] * 3 + ["adjacent"] * 13 + ["separated"] * 9
    positions25 = [0.0] * 6 + [float(i - 5) for i in range(6, 16)] + [10.0] * 9
    obs25 = _make_v2_observation(clock25, positions=positions25, contact_statuses=statuses25)
    tl25 = trd.V2TemporalAdapter().adapt(
        clock25, {"motion": "translate", "interaction": {"contact_first": True}}, obs25,
    )
    dist25 = np.full((25, 25), 0.2, dtype=np.float64)
    np.fill_diagonal(dist25, 0.0)
    audit_1s = trd.audit_delivered_sheet(
        tl25, sheet_1s, dist25, expected_k=8, expected_total_ticks=24, params=trd.TemporalRDParams.for_1s(),
    )
    assert audit_1s["causal_ok"], audit_1s["causal_errors"]


@pytest.mark.parametrize("scale", [1, 2])
def test_continuous_contact_can_finish_but_not_start_on_release(scale):
    n = 24 * scale + 1
    clock = _make_real_clock(n)
    indices = [i * scale for i in (0, 3, 6, 9, 12, 16, 20, 24)]
    holds = [h * scale for h in (2, 4, 3, 3, 3, 3, 3, 3)]
    sheet = trd.ExposureSheet.from_schedule(indices, holds, [clock.pts_floats[i] for i in indices])
    states = ["adjacent" if 3 * scale <= i < 12 * scale else "separated" for i in range(n)]
    params = trd.TemporalRDParams(max_prop_step=1.0)
    dist = np.zeros((n, n))
    bounds = dict(expected_k=8, expected_total_ticks=n - 1, params=params)
    for onset in (9, 12):
        positions = [0 if i < onset * scale else 3 if i < 12 * scale else 10 for i in range(n)]
        timeline = trd.V2TemporalAdapter(params).adapt(
            clock, {"motion": "translate", "interaction": {"contact_first": True}},
            _make_v2_observation(clock, positions=positions, contact_statuses=states),
        )
        ok, reasons = trd.check_declarative_feasibility(timeline, dist, indices, holds, **bounds)
        audit = trd.audit_delivered_sheet(timeline, sheet, dist, **bounds)
        assert ok == (onset < 12)
        assert audit["causal_ok"] == ok
        assert audit["causal_errors"] == reasons


def test_reversible_response_cannot_hide_native_onset_before_displayed_touch():
    clock = _make_real_clock(8)
    timeline = trd.V2TemporalAdapter().adapt(
        clock, {"motion": "in_place", "interaction": {"contact_first": True, "reversible": True}},
        _make_v2_observation(clock, activations=[0, 1, 1, 0, 0, 1, 1, 0],
                             contact_statuses=["separated", "adjacent", "adjacent", "unknown"] + ["adjacent"] * 4),
    )
    indices = [0, 3, 4, 5, 7]
    sheet = trd.ExposureSheet.from_schedule(indices, [1, 1, 1, 2, 3], [clock.pts_floats[i] for i in indices])
    audit = trd.audit_delivered_sheet(timeline, sheet, np.zeros((8, 8)), expected_k=5, expected_total_ticks=8)
    assert audit["pre_contact_violation"] and "pre_contact_response" in audit["causal_errors"]


def test_continuous_release_before_motion_does_not_displace_a_feasible_optimum():
    clock = _make_real_clock(8)
    timeline = trd.V2TemporalAdapter().adapt(
        clock, {"motion": "in_place", "interaction": {"contact_first": False, "reversible": True, "contact": [0, 1]}},
        _make_v2_observation(clock, activations=[0] * 6 + [1, 1],
                             contact_statuses=["adjacent"] * 3 + ["separated"] * 5),
        continuous_contact=True,
    )
    cost = np.ones((8, 6))
    cost[5] = 0  # Cheap, but this separated frame precedes the response.
    problem = trd.ConstrainedRDProblem(timeline, np.zeros((8, 8)), cost, k=4, m=6)
    sheet = trd.solve_constrained_rd_dp(problem)
    assert sheet is not None and 5 not in sheet.source_indices
    assert sheet.objective_cost == trd.solve_constrained_rd_exhaustive(problem)


def test_caller_eligibility_cannot_reinstate_unsafe_frames():
    clock = _make_real_clock(6)
    timeline = trd.V2TemporalAdapter().adapt(
        clock, {"motion": "in_place"}, _make_v2_observation(clock, activations=[0, 0, 0, 1, 1, 1]),
        frame_eligible=[True, False, True, True, True, True],
    )
    allowed = [True, True, True, True, False, True]
    dist = np.zeros((6, 6))
    cost = np.ones((6, 6))
    cost[1] = 0
    result = trd.solve_dual_track_candidate(timeline, dist, cost, k=4, m=6, eligible=allowed)
    assert result["dual_track_feasible"]
    assert result["candidate_sheet"].source_indices == (0, 2, 3, 5)
    ok, reasons = trd.check_declarative_feasibility(
        timeline, dist, [0, 1, 3, 5], [1, 2, 1, 2], expected_k=4, expected_total_ticks=6, eligible=allowed,
    )
    assert not ok and "ineligible_frame" in reasons


def test_128_trial_exhaustive_exactness_and_declarative_oracle():
    report = trd.verify_constrained_rd_exactness(trials=128, seed=20261215)
    assert report["all_matched"] is True
    assert report["trials"] == 128
    assert report["feasible"] > 20
    assert report["infeasible"] > 10
    assert report["max_abs_cost_error"] < 1e-12


def test_adversarial_edge_cases_and_no_cap_relaxation():
    clock = _make_real_clock(10)
    dist = np.full((10, 10), 0.1, dtype=np.float64)
    np.fill_diagonal(dist, 0.0)
    cost = np.ones((10, 16), dtype=np.float64)

    def _tl(
        states,
        q,
        *,
        touch=1,
        on=2,
        done=6,
        release=8,
        eligible=None,
        contact_first=True,
        continuous=True,
    ):
        return trd.TemporalTimeline(
            clock=clock,
            motion="translate",
            q=tuple(q),
            valid=(True,) * 10,
            contact_states=tuple(states),
            measured_contact_states=tuple(states),
            delivered_contact_states=None,
            eligible=tuple(eligible if eligible is not None else [True] * 10),
            onset_floor=0.12,
            completion_threshold=0.82,
            appearance=False,
            reversible=False,
            contact_first=contact_first,
            contact_first_source="explicit_true" if contact_first else "explicit_false",
            continuous=continuous,
            strict=False,
            touch=touch,
            on=on,
            done=done,
            release=release,
        )

    base_states = ["separated", "contact", "contact", "contact", "contact", "contact", "contact", "contact", "separated", "separated"]
    base_q = [0.0, 0.0, 0.25, 0.45, 0.65, 0.78, 0.90, 1.0, 1.0, 1.0]

    # 1) No touch under contact_first -> infeasible
    tl_no_touch = _tl(["separated"] * 10, base_q, touch=None, release=None)
    p_no_touch = trd.ConstrainedRDProblem(tl_no_touch, dist, cost, k=5, m=16)
    assert trd.solve_constrained_rd_dp(p_no_touch) is None
    assert "missing_native_contact" in p_no_touch.errors

    # 2) Late regrasp on pinned terminal frame -> infeasible (cannot avoid terminal contact after release)
    regrasp_states = list(base_states)
    regrasp_states[9] = "contact"
    tl_regrasp = _tl(regrasp_states, base_q, release=8)
    p_regrasp = trd.ConstrainedRDProblem(tl_regrasp, dist, cost, k=5, m=16)
    assert trd.solve_constrained_rd_dp(p_regrasp) is None
    assert trd.solve_constrained_rd_exhaustive(p_regrasp) is None

    # 3) Missing release (all post-release frames are "unknown", NOT "separated") -> infeasible!
    unknown_rel_states = list(base_states)
    unknown_rel_states[8] = "unknown"
    unknown_rel_states[9] = "unknown"
    tl_missing_rel = _tl(unknown_rel_states, base_q, release=8)
    p_missing_rel = trd.ConstrainedRDProblem(tl_missing_rel, dist, cost, k=5, m=16)
    assert trd.solve_constrained_rd_dp(p_missing_rel) is None
    assert "no_eligible_release" in p_missing_rel.errors

    # 4) Sparse eligibility (< K eligible frames) -> infeasible
    sparse_elig = [True, True, False, False, False, False, False, False, False, True]
    tl_sparse = _tl(base_states, base_q, eligible=sparse_elig)
    p_sparse = trd.ConstrainedRDProblem(tl_sparse, dist, cost, k=5, m=16)
    assert trd.solve_constrained_rd_dp(p_sparse) is None
    assert "insufficient_eligible_textures" in p_sparse.errors

    # 5) Invalid pinned endpoint (frame 0 ineligible) -> infeasible
    bad_end_elig = [False] + [True] * 9
    tl_bad_end = _tl(base_states, base_q, eligible=bad_end_elig)
    p_bad_end = trd.ConstrainedRDProblem(tl_bad_end, dist, cost, k=5, m=16)
    assert trd.solve_constrained_rd_dp(p_bad_end) is None
    assert "unsafe_pinned_endpoint" in p_bad_end.errors

    # 6) Impossible hold cap (K=5, M=16, max_hold=3 ticks -> 5*3=15 < 16) -> infeasible!
    tl_ok = _tl(base_states, base_q)
    impossible_cap = trd.TemporalRDParams(max_hold_ms=Fraction(3 * 1000, 24))
    p_imp_hold = trd.ConstrainedRDProblem(tl_ok, dist, cost, k=5, m=16, params=impossible_cap)
    assert trd.solve_constrained_rd_dp(p_imp_hold) is None
    assert "infeasible_hold_cap" in p_imp_hold.errors

    # 7) Impossible source-gap cap: cap-matched RD MUST return None and NEVER auto-relax (R2-H6)!
    tight_gap = trd.TemporalRDParams(max_hold_ms=Fraction(1000, 3), max_source_gap_ms=Fraction(50, 1))
    # 10 frames at 1/24s = 41.67 ms each -> max step of 1 frame, so 5 slots can reach at most frame 4 < 9!
    assert trd.solve_cap_matched_rd(tl_ok, dist, cost, k=5, m=16, params=tight_gap) is None
    # Meanwhile unconstrained RD (ignoring caps) still succeeds.
    unc = trd.solve_unconstrained_rd(tl_ok, dist, cost, k=5, m=16, params=tight_gap)
    assert unc is not None and unc.mode == "unconstrained_rd"

    # 8) Tied optima determinism (constant cost matrix)
    tied_cost = np.full((10, 16), 0.25, dtype=np.float64)
    p_tied = trd.ConstrainedRDProblem(tl_ok, dist, tied_cost, k=5, m=16)
    s1 = trd.solve_constrained_rd_dp(p_tied)
    s2 = trd.solve_constrained_rd_dp(p_tied)
    assert s1 is not None and s1 == s2
    assert abs(s1.objective_cost - 4.0) < 1e-12


@pytest.mark.parametrize("n,m,params", [
    (24, 24, trd.TemporalRDParams.for_1s()),
    (25, 24, trd.TemporalRDParams.for_1s()),
    (48, 48, trd.TemporalRDParams.for_2s()),
    (49, 48, trd.TemporalRDParams.for_2s()),
])
def test_full_scale_24_25_48_49_frame_solves_and_baseline_separation(
    n: int, m: int, params: trd.TemporalRDParams,
):
    clock = _make_real_clock(n)
    frames = _make_synthetic_clip(n, h=8, w=12, seed=500 + n, partial_alpha=True)
    tables = trd.build_interval_distortion_tables(frames, clock, m)
    dist = tables["pairwise_rgb_l1"]
    tick_cost = tables["tick_rgb_l1"]

    t_touch = n // 6
    t_on = n // 4
    t_done = (2 * n) // 3
    t_rel = (5 * n) // 6

    statuses = [
        "contact" if t_touch <= i < t_rel else "separated"
        for i in range(n)
    ]
    q = []
    for i in range(n):
        if i < t_on:
            q.append(0.0)
        elif i < t_done:
            q.append(0.15 + 0.65 * (i - t_on) / max(1, t_done - t_on))
        else:
            q.append(1.0)
    # Introduce one defective frame inside the motion span that unconstrained/cap-matched RD
    # is free to select (by giving it artificially low cost), while constrained RD avoids it!
    defect_frame = t_on + 1
    eligible = [i != defect_frame for i in range(n)]

    # Make tick_cost strongly prefer a long hold (> max_hold) on frame 0 and the defective frame,
    # so unconstrained < cap_matched <= constrained strictly separates all three baselines!
    shaped_cost = tick_cost.copy()
    shaped_cost[0, :min(m - 7, trd.ms_to_max_ticks(params.max_hold_ms, 24) + 3)] = 0.0
    shaped_cost[defect_frame, :] = 0.0001

    tl = trd.TemporalTimeline(
        clock=clock,
        motion="translate",
        q=tuple(q),
        valid=(True,) * n,
        contact_states=tuple(statuses),
        measured_contact_states=tuple(statuses),
        delivered_contact_states=None,
        eligible=tuple(eligible),
        onset_floor=0.12,
        completion_threshold=0.82,
        appearance=False,
        reversible=False,
        contact_first=True,
        contact_first_source="explicit_true",
        continuous=True,
        strict=False,
        touch=t_touch,
        on=t_on,
        done=t_done,
        release=t_rel,
    )

    unc = trd.solve_unconstrained_rd(tl, dist, shaped_cost, k=8, m=m, params=params)
    cap = trd.solve_cap_matched_rd(tl, dist, shaped_cost, k=8, m=m, params=params)
    con_res = trd.solve_with_honest_fallback(tl, dist, shaped_cost, k=8, m=m, params=params)

    assert unc is not None and cap is not None and con_res["dual_track_feasible"] is True
    con = con_res["sheet"]

    # Strict baseline hierarchy: unconstrained <= cap-matched <= constrained
    assert unc.objective_cost <= cap.objective_cost + 1e-12
    assert cap.objective_cost <= con.objective_cost + 1e-12
    # Unconstrained exceeds hold cap while cap-matched and constrained obey it.
    max_hold = trd.ms_to_max_ticks(params.max_hold_ms, 24)
    assert max(unc.hold_ticks) > max_hold
    assert max(cap.hold_ticks) <= max_hold
    assert max(con.hold_ticks) <= max_hold
    # Cap-matched ignores eligibility/causality and picks the defective frame; constrained avoids it!
    assert defect_frame in cap.source_indices
    assert defect_frame not in con.source_indices

    # Verify declarative oracle and independent auditor both certify constrained sheet.
    dec_ok, dec_reasons = trd.check_declarative_feasibility(
        tl, dist, con.source_indices, con.hold_ticks,
        expected_k=8, expected_total_ticks=m, expected_base_hz=24, params=params,
    )
    assert dec_ok, dec_reasons
    assert con_res["audit"]["causal_ok"] is True


# ---------------------------------------------------------------------------
# 5. Cross-Language Exact Round-Half-Up GIF Timing (R2-M4, M10)
# ---------------------------------------------------------------------------


def test_gif_round_half_up_delays_and_62_5_tie_rule():
    # Exact tie at 62.5 cs MUST round half-up to 63 (not Python banker's round 62!).
    assert round(62.5) == 62
    assert trd.round_half_up_fraction(Fraction(125, 2)) == 63
    assert trd.round_half_up_fraction(Fraction(1, 2)) == 1
    assert trd.round_half_up_fraction(Fraction(5, 2)) == 3

    # Canonical 2s fixture [4,6,5,8,7,5,6,7] @ 24 Hz -> cumulative tick 15 = 62.5 cs -> 63 cs!
    holds_2s = [4, 6, 5, 8, 7, 5, 6, 7]
    delays_cs_2s = trd.build_gif_delays_cs(holds_2s, base_hz=24)
    cum_cs_2s = [0, *itertools.accumulate(delays_cs_2s)]
    assert cum_cs_2s == [0, 17, 42, 63, 96, 125, 146, 171, 200]
    assert cum_cs_2s[3] == 63  # Tick 15 -> 62.5 cs -> 63 cs
    assert delays_cs_2s == [17, 25, 21, 33, 29, 21, 25, 29]
    assert sum(delays_cs_2s) == 200
    assert trd.build_gif_delays_ms(holds_2s, base_hz=24) == [170, 250, 210, 330, 290, 210, 250, 290]
    assert trd.gif_cumulative_boundary_error_ms(holds_2s, base_hz=24) == Fraction(5, 1)

    # Canonical 1s fixture [2,4,2,4,4,2,3,3] @ 24 Hz
    holds_1s = [2, 4, 2, 4, 4, 2, 3, 3]
    delays_cs_1s = trd.build_gif_delays_cs(holds_1s, base_hz=24)
    assert sum(delays_cs_1s) == 100
    assert trd.gif_cumulative_boundary_error_ms(holds_1s, base_hz=24) <= Fraction(5, 1)


# ---------------------------------------------------------------------------
# 6. Codex Review Remediation Regression Tests (CR-H4, CR-H6, CR-M4)
# ---------------------------------------------------------------------------


def test_cr_h4_ffprobe_rejects_contradictory_stream_duration_and_vfr_when_disallowed():
    """CR-H4: Reject contradictory stream.duration vs duration_ts, and reject VFR when allow_vfr=False."""
    stream = {
        "time_base": "1/24",
        "start_pts": 0,
        "duration_ts": 5,
        "duration": "7.500000",
    }
    frames = [
        {"pts": 0, "duration": 1},
        {"pts": 1, "duration": 2},
        {"pts": 3, "duration": 2},
    ]
    with pytest.raises(ValueError, match="contradictory"):
        trd.RationalClock.from_ffprobe(stream, frames)

    consistent_vfr = {**stream, "duration": "0.208333"}
    # Default allow_vfr=False strictly rejects VFR clips on delivery path; allow_vfr=True is diagnostic-only.
    with pytest.raises(ValueError, match="VFR"):
        trd.RationalClock.from_ffprobe(consistent_vfr, frames)
    vfr_clock = trd.RationalClock.from_ffprobe(consistent_vfr, frames, allow_vfr=True)
    assert vfr_clock.is_vfr is True
    with pytest.raises(ValueError, match="VFR"):
        trd.RationalClock.from_ffprobe(consistent_vfr, frames, allow_vfr=False)


def test_cr_h6_strict_part_edge_contact_unknown_preservation_and_required_contact_non_contact_first():
    """CR-H6: Overlap is not certified contact; unknown+separated stays unknown; required contact applies even if contact_first=False."""
    clock = trd.build_rational_clock(
        Fraction(1, 12288),
        [i * 512 for i in range(25)],
        frame_durations_ticks=[512] * 25,
        cfr_frame_rate=Fraction(24, 1),
    )
    # 1) Overlap-only contact MUST NOT classify as certified "contact".
    overlap_row = {"scope": "part_edge", "contact": {"valid": True, "status": "overlap"}}
    assert trd._classify_v2_row_contact(overlap_row) == "unknown"
    # 2) Unknown measured + separated delivered MUST preserve "unknown".
    assert trd._combine_measured_and_delivered_contact("unknown", "separated") == "unknown"
    assert trd._combine_measured_and_delivered_contact("separated", "unknown") == "unknown"

    # 3) Non-contact-first timeline with required_contact_frames and all-unknown contact MUST fail DP, C4, and declarative oracle!
    n = 25
    q = tuple(0.0 if i < 6 else min(1.0, (i - 5) / 14.0) for i in range(n))
    tl = trd.TemporalTimeline(
        clock=clock,
        motion="translate",
        q=q,
        valid=(True,) * n,
        contact_states=("unknown",) * n,
        measured_contact_states=("unknown",) * n,
        delivered_contact_states=None,
        eligible=(True,) * n,
        onset_floor=0.12,
        completion_threshold=0.82,
        appearance=False,
        reversible=False,
        contact_first=False,
        contact_first_source="explicit_false",
        continuous=False,
        strict=False,
        touch=None,
        on=6,
        done=19,
        release=None,
        required_contact_frames=(5, 6, 7, 8, 9, 10, 11, 12),
    )
    dist = np.zeros((n, n), dtype=np.float64)
    tick_cost = np.zeros((n, 24), dtype=np.float64)
    params = trd.TemporalRDParams.for_1s()

    res = trd.solve_with_honest_fallback(tl, dist, tick_cost, k=8, m=24, params=params)
    assert res["dual_track_feasible"] is False
    assert "missing_required_contact_evidence" in res["reasons"]

    # Independent C4 auditor & declarative oracle agree even on an otherwise valid sheet!
    sheet = trd.ExposureSheet.from_schedule(
        source_indices=[0, 3, 6, 9, 12, 16, 20, 24],
        hold_ticks=[3] * 8,
        pts_seconds=[float(clock.pts_seconds[i]) for i in [0, 3, 6, 9, 12, 16, 20, 24]],
        base_hz=24,
        objective_cost=0.0,
    )
    audit = trd.audit_delivered_sheet(tl, sheet, dist, expected_k=8, expected_total_ticks=24, params=params)
    assert audit["causal_ok"] is False
    assert "missing_required_contact_evidence" in audit["causal_errors"]
    dec_ok, dec_reasons = trd.check_declarative_feasibility(
        tl, dist, sheet.source_indices, sheet.hold_ticks,
        expected_k=8, expected_total_ticks=24, params=params,
    )
    assert dec_ok is False
    assert "missing_required_contact_evidence" in dec_reasons


def test_cr_m4_default_source_gap_cap_and_strict_integer_declarative_oracle():
    """CR-M4: Default 1s/2s presets enforce explicit source-gap caps; declarative oracle rejects fractional holds."""
    p1 = trd.TemporalRDParams.for_1s()
    p2 = trd.TemporalRDParams.for_2s()
    assert p1.max_source_gap_ms == Fraction(375, 1)
    assert p2.max_source_gap_ms == Fraction(625, 1)

    clock = trd.build_rational_clock(
        Fraction(1, 12288),
        [i * 512 for i in range(25)],
        frame_durations_ticks=[512] * 25,
        cfr_frame_rate=Fraction(24, 1),
    )
    n = 25
    q = tuple(0.0 if i < 6 else min(1.0, (i - 5) / 14.0) for i in range(n))
    states = tuple("contact" if 5 <= i <= 18 else "separated" for i in range(n))
    tl = trd.TemporalTimeline(
        clock=clock,
        motion="translate",
        q=q,
        valid=(True,) * n,
        contact_states=states,
        measured_contact_states=states,
        delivered_contact_states=None,
        eligible=(True,) * n,
        onset_floor=0.12,
        completion_threshold=0.82,
        appearance=False,
        reversible=False,
        contact_first=True,
        contact_first_source="explicit_true",
        continuous=True,
        strict=False,
        touch=5,
        on=6,
        done=19,
        release=20,
    )
    dist = np.zeros((n, n), dtype=np.float64)
    # Tied zero cost where [0,1,2,3,4,6,7,24] has a 708ms jump (17/24 s > 375 ms).
    tick_cost = np.zeros((n, 24), dtype=np.float64)
    res = trd.solve_with_honest_fallback(tl, dist, tick_cost, k=8, m=24, params=p1)
    assert res["dual_track_feasible"] is True
    idx = res["sheet"].source_indices
    max_gap_ms = max((clock.pts_seconds[b] - clock.pts_seconds[a]) * 1000 for a, b in zip(idx, idx[1:]))
    assert max_gap_ms <= p1.max_source_gap_ms

    # Unreachable tiny source-gap cap fails preflight explicitly with infeasible_source_gap_cap.
    impossible_params = trd.TemporalRDParams(max_hold_ms=p1.max_hold_ms, max_source_gap_ms=Fraction(50, 1))
    prob = trd.ConstrainedRDProblem(tl, dist, tick_cost, 8, 24, 24, params=impossible_params)
    assert "infeasible_source_gap_cap" in prob.errors

    # Declarative oracle MUST reject fractional holds without silent int() coercion!
    valid_holds = list(res["sheet"].hold_ticks)
    frac_holds = [h + 0.5 for h in valid_holds]
    dec_ok, dec_reasons = trd.check_declarative_feasibility(
        tl, dist, idx, frac_holds,  # type: ignore[arg-type]
        expected_k=8, expected_total_ticks=24, params=p1,
    )
    assert dec_ok is False
    assert "non_integer_schedule" in dec_reasons


def test_ffprobe_roundoff_and_inferred_cfr_sidecar_provenance():
    stream = {"time_base": "1/24", "start_pts": 0, "duration_ts": 3, "duration": "0.126000"}
    frames = [{"pts": i, "duration": 1} for i in range(3)]
    with pytest.raises(ValueError, match="contradictory stream.duration"):
        trd.RationalClock.from_ffprobe(stream, frames)
    stream.update(duration="0.125000")
    assert trd.RationalClock.from_ffprobe(stream, frames).duration_seconds == Fraction(1, 8)
    clock = trd.build_rational_clock(Fraction(1, 24), [0, 1, 2],
                                     cfr_frame_rate=Fraction(24), allow_cfr_inference=True)
    digest = "a" * 64
    data = clock.to_sidecar_dict(digest)
    assert trd.load_clock_sidecar(data, digest).terminal_duration_source == "cfr_inferred"
    for changes in (dict(frame_rate=[12, 1]), dict(frame_rate=None),
                    dict(raw_end_ticks=[4, 1], duration_seconds=[1, 6]), dict(is_vfr=0)):
        with pytest.raises(ValueError):
            trd.load_clock_sidecar({**data, **changes}, digest)
