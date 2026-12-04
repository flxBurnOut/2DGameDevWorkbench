"""M0 offline acceptance: intent, arm isolation, raw evidence, real PNGs and durable single submission."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from threading import Event

from PIL import Image
import pytest
from pydantic import ValidationError

from sprite_pipeline.coip import COIP_SCHEMA_VERSION, InteractionEventPlan
from sprite_pipeline.coip.backends import FixtureBackend, load_backend
from sprite_pipeline.coip.backends.base import PollResult, SubmissionRejected
from sprite_pipeline.coip.contracts import (BackendCapabilities, BackendRequest, BackendResult, CompiledRequest,
                                            ConditionUse, EvaluationMetrics, EvaluationReport, FailureEvidence, FileRef)
from sprite_pipeline.coip.ledger import ExperimentLedger, LedgerConflict


@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("M0 attempted a network connection")
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    monkeypatch.setattr(socket.socket, "connect_ex", unexpected)
    monkeypatch.setattr(socket, "getaddrinfo", unexpected)


def make_image(root, name, color):
    file = root / name
    Image.new("RGBA", (3, 2), color).save(file)
    return FileRef.capture(root, file)


@pytest.fixture
def plan(tmp_path):
    actor = make_image(tmp_path, "actor.png", (255, 0, 0, 255))
    prop = make_image(tmp_path, "prop.png", (0, 220, 0, 200))
    return InteractionEventPlan.model_validate({
        "spec": {"event_id": "e1", "prompt": "Touch the indicated part, then release.", "actor_image": actor,
                 "prop_image": prop, "stage_width": 43, "stage_height": 25, "fps": 12.5,
                 "total_frames": 7, "interaction_kind": "user-defined-contact"},
        "choreography": {
            "stage": {"width": 43, "height": 25, "actor_rect": [1, 2, 17, 19], "prop_rect": [17, 1, 20, 23], "ground_y": 22},
            "actor_effector": {"name": "actor tip", "xy": [5, 14], "source": "visible"},
            "prop_target": {"name": "contact point", "xy": [23, 7], "source": "visible"},
            "prop_pivot": {"name": "estimated pivot", "xy": [29, 17], "source": "inferred"},
            "phases": [
                {"phase_id": "reach", "label": "approach", "start_frame": 0, "end_frame": 2,
                 "actor_motion": "reach", "prop_motion": "hold", "contact_active": False},
                {"phase_id": "touch", "label": "engage", "start_frame": 2, "end_frame": 5,
                 "actor_motion": "move together", "prop_motion": "respond", "contact_active": True},
                {"phase_id": "leave", "label": "release", "start_frame": 5, "end_frame": 7,
                 "actor_motion": "withdraw", "prop_motion": "stay", "contact_active": False}],
            "contact_frame": 2, "release_frame": 5,
            "keyframe_specs": [{"frame": 4, "actor_xy": [26, 7], "prop_xy": [26, 7]}],
        },
    })


def run_fixture(root, plan, key, track="actor", arm="coupled_dual_track", backend=None):
    backend = backend or load_backend("fixture", root)
    ledger = ExperimentLedger(root / "ledger.db")
    assert ledger.record_plan(plan, root) == plan.fingerprint()
    req = plan.for_track(request_id=key, arm=arm, track=track, seed=71)
    compiled = backend.compile_request(req)
    assert backend.submit(compiled, ledger).state == "submitted"
    assert backend.refresh(compiled, ledger).state == "completed"
    return ledger.result(key)


@pytest.mark.parametrize(("arm", "track"), [
    ("isolated", "actor"), ("isolated", "prop"), ("text_only", "actor"), ("text_only", "prop"),
    ("coupled_dual_track", "actor"), ("coupled_dual_track", "prop"), ("coupled_merged", "merged"),
])
def test_end_to_end_arm_roundtrip(tmp_path, plan, arm, track):
    result = run_fixture(tmp_path, plan, "run1", track, arm)
    db = ExperimentLedger(tmp_path / "ledger.db")
    compiled = db.request("run1")
    assert (COIP_SCHEMA_VERSION, compiled.request.coip_schema_version) == (1, 1)
    assert db.plan(compiled.request.plan_sha256) == plan
    assert compiled == CompiledRequest.model_validate_json(compiled.canonical_json())
    assert [e.state for e in db.history("run1")] == ["reserved", "submitted", "completed"]
    assert (result.width, result.height, result.fps, result.cost_usd) == (43, 25, 12.5, 0)
    assert len(result.raw_frames) == 7 and result.raw_frames == result.effective_frames
    assert result == BackendResult.model_validate_json(result.canonical_json())
    for frame in result.raw_frames:
        with Image.open(frame.verify(tmp_path)) as png:
            assert png.format == "PNG" and png.mode == "RGBA" and png.size == (43, 25)


def test_isolated_and_text_only_hide_other_subject_geometry(plan):
    raw = plan.model_dump(mode="json")
    raw["choreography"]["prop_target"]["xy"][1] = 17
    raw["spec"]["prop_image"]["sha256"] = "1" * 64
    other = InteractionEventPlan.model_validate(raw)
    for arm in ("isolated", "text_only"):
        a, b = [p.for_track(request_id="same", arm=arm, track="actor") for p in (plan, other)]
        assert a.plan_sha256 != b.plan_sha256
        assert a.model_dump(exclude={"plan_sha256"}) == b.model_dump(exclude={"plan_sha256"})
        assert a.files() == (plan.spec.actor_image,)
        assert a.choreography is None
        assert (a.prompt == plan.spec.prompt) == (arm == "isolated")
        invalid = a.model_dump()
        invalid["prop_image"] = plan.spec.prop_image
        with pytest.raises(ValidationError):
            BackendRequest.model_validate(invalid)
    for arm, track in (("isolated", "merged"), ("coupled_dual_track", "merged"), ("coupled_merged", "prop")):
        with pytest.raises(ValidationError):
            plan.for_track(request_id="wrong", arm=arm, track=track)


@pytest.mark.parametrize("change", ["schema", "dimensions", "gap", "overlap", "phase-id", "range", "contact",
                                    "release", "empty-key", "key-order", "nonfinite", "unknown-field"])
def test_invalid_plans_are_rejected(plan, change):
    data = plan.model_dump(mode="json")
    c = data["choreography"]
    if change == "schema": data["coip_schema_version"] = 2
    elif change == "dimensions": c["stage"]["width"] += 1
    elif change == "gap": c["phases"][1]["start_frame"] += 1
    elif change == "overlap": c["phases"][1]["start_frame"] -= 1
    elif change == "phase-id": c["phases"][0]["phase_id"] = c["phases"][1]["phase_id"]
    elif change == "range": c["phases"][-1]["end_frame"] += 1
    elif change == "contact": c["contact_frame"] = 0
    elif change == "release": c["release_frame"] = None
    elif change == "empty-key": c["keyframe_specs"] = [{"frame": 3}]
    elif change == "key-order": c["keyframe_specs"] *= 2
    elif change == "nonfinite": c["prop_target"]["xy"][0] = float("nan")
    else: c["typo"] = "bad field"
    with pytest.raises(ValidationError):
        InteractionEventPlan.model_validate(data)


def test_variable_contact_phases_and_sustained_contact(plan):
    data = plan.model_dump(mode="json")
    c = data["choreography"]
    c["phases"] = [dict(c["phases"][1], start_frame=0, end_frame=7)]
    c.update(contact_frame=0, release_frame=None)
    p = InteractionEventPlan.model_validate(data)
    assert len(p.choreography.phases) == 1 and p.choreography.release_frame is None


def test_visible_and_inferred_points_have_distinct_semantics(plan):
    data = plan.model_dump(mode="json")
    data["choreography"]["prop_pivot"]["xy"] = [-2, 7]
    assert InteractionEventPlan.model_validate(data).choreography.prop_pivot.source == "inferred"
    data["choreography"]["prop_pivot"]["source"] = "visible"
    with pytest.raises(ValidationError, match="visible"):
        InteractionEventPlan.model_validate(data)


def test_backend_reports_include_every_condition(tmp_path, plan):
    backend = FixtureBackend(tmp_path)
    req = plan.for_track(request_id="check", arm="coupled_dual_track", track="prop")
    compiled = backend.compile_request(req)
    rows = compiled.condition_report.conditions
    assert {r.name for r in rows} == set(req.condition_names())
    assert {r.status for r in rows} == {"native", "approximated", "dropped"}
    assert backend.capabilities().supported_canvas_sizes is None
    assert not backend.capabilities().billable
    for conditions in (rows[:-1], (*rows, rows[0])):
        data = compiled.model_dump()
        data["condition_report"]["conditions"] = conditions
        with pytest.raises(ValidationError, match="exactly once"):
            CompiledRequest.model_validate(data)
    with pytest.raises(ValidationError):
        ConditionUse(name="traj", status="dropped", applied="sent")
    with pytest.raises(ValidationError):
        ConditionUse(name="traj", status="approximated", applied="text only")
    with pytest.raises(ValidationError):
        BackendCapabilities(name="test", min_frames=6, supported_frame_counts=(3,),
                            supports_start_end_frames=False, outputs_transparent_alpha=False, billable=False)
    with pytest.raises(ValueError, match="unknown"):
        load_backend("unimplemented", tmp_path)


@pytest.mark.parametrize("value", ["../escape.png", "else/../../x", "C:/absolute.png", "/absolute", r"..\file", "file:stream"])
def test_file_reference_stays_in_experiment(value):
    with pytest.raises(ValidationError):
        FileRef(path=value, sha256="0" * 64)


def test_high_low_markers_and_controlled_response_delay(tmp_path, plan):
    def marker(frame):
        with Image.open(frame.verify(tmp_path)) as im:
            return im.getchannel("A").getbbox()
    high = run_fixture(tmp_path, plan, "high")
    low_data = plan.model_dump(mode="json")
    low_data["choreography"]["prop_target"]["xy"][1] = 17
    low = run_fixture(tmp_path, InteractionEventPlan.model_validate(low_data), "low")
    assert marker(high.raw_frames[2]) == (23, 7, 24, 8)
    assert marker(low.raw_frames[2]) == (23, 17, 24, 18)
    prop = run_fixture(tmp_path, plan, "prop", "prop")
    delayed = run_fixture(tmp_path, plan, "late", "prop", backend=FixtureBackend(tmp_path, response_delay_frames=2))
    assert prop.raw_frames[1].sha256 != prop.raw_frames[2].sha256
    assert delayed.raw_frames[1].sha256 == delayed.raw_frames[2].sha256
    drift = run_fixture(tmp_path, plan, "drift", backend=FixtureBackend(tmp_path, drift_x_px=3))
    assert marker(drift.raw_frames[-1])[0] - marker(high.raw_frames[-1])[0] == 3


def test_two_separate_tracks_match_same_plan_merged_fixture(tmp_path, plan):
    actor = run_fixture(tmp_path, plan, "a", "actor")
    prop = run_fixture(tmp_path, plan, "p", "prop")
    merged = run_fixture(tmp_path, plan, "m", "merged", "coupled_merged")
    for a, p, m in zip(actor.raw_frames, prop.raw_frames, merged.raw_frames, strict=True):
        with Image.open(a.verify(tmp_path)) as top, Image.open(p.verify(tmp_path)) as bottom, Image.open(m.verify(tmp_path)) as both:
            assert Image.alpha_composite(bottom, top).tobytes() == both.tobytes()


def test_pending_and_wrong_job_polls_leave_submission_recoverable(tmp_path, plan, monkeypatch):
    backend, ledger = FixtureBackend(tmp_path), ExperimentLedger(tmp_path / "ledger.db")
    ledger.record_plan(plan, tmp_path)
    compiled = backend.compile_request(plan.for_track(request_id="poll", arm="text_only", track="prop"))
    original = backend.submit(compiled, ledger)
    with monkeypatch.context() as patch:
        patch.setattr(backend, "poll", lambda job: PollResult(job_id=job, status="pending"))
        assert backend.refresh(compiled, ledger) == original
        patch.setattr(backend, "poll", lambda job: PollResult(job_id="another", status="pending"))
        with pytest.raises(LedgerConflict):
            backend.refresh(compiled, ledger)
    assert ledger.history("poll")[-1] == original
    assert backend.refresh(compiled, ledger).state == "completed"


def test_plan_and_bytes_frozen_before_submission(tmp_path, plan):
    backend = FixtureBackend(tmp_path)
    ledger = ExperimentLedger(tmp_path / "ledger.db")
    req = plan.for_track(request_id="same", arm="isolated", track="prop")
    compiled = backend.compile_request(req)
    with pytest.raises(LedgerConflict, match="record"):
        backend.submit(compiled, ledger)
    ledger.record_plan(plan, tmp_path)
    changed = BackendRequest.model_validate({**req.model_dump(), "prompt": "unplanned request"})
    with pytest.raises(LedgerConflict, match="projection"):
        backend.submit(backend.compile_request(changed), ledger)
    (tmp_path / plan.spec.prop_image.path).write_bytes(b"modified after planning")
    receipt = backend.submit(compiled, ledger)
    assert (receipt.state, receipt.reason) == ("failed", "invalid_input")
    assert ledger.plan(plan.fingerprint()) == plan
    assert not (tmp_path / "fixture-jobs").exists()


def test_single_submission_across_threads_and_restart(tmp_path, plan, monkeypatch):
    backend = FixtureBackend(tmp_path)
    ledger = ExperimentLedger(tmp_path / "ledger.db")
    ledger.record_plan(plan, tmp_path)
    compiled = backend.compile_request(plan.for_track(request_id="race", arm="isolated", track="actor"))
    real = backend._submit
    entered, release = Event(), Event()
    posts = []

    def held(c):
        posts.append(c)
        entered.set()
        assert release.wait(10)
        return real(c)
    monkeypatch.setattr(backend, "_submit", held)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(backend.submit, compiled, ledger)
        assert entered.wait(5)
        try:
            other = pool.submit(backend.submit, compiled, ExperimentLedger(ledger.file)).result(5)
            assert other.state == "reserved"
        finally:
            release.set()
        assert first.result(10).state == "submitted"
    assert backend.refresh(compiled, ledger).state == "completed"
    restarted = ExperimentLedger(ledger.file)
    assert backend.submit(compiled, restarted).state == "completed"
    assert len(posts) == 1
    different = backend.compile_request(plan.for_track(request_id="race", arm="isolated", track="actor", seed=3))
    with pytest.raises(LedgerConflict, match="different"):
        backend.submit(different, restarted)
    assert [r.state for r in restarted.history("race")] == ["reserved", "submitted", "completed"]
    with closing(sqlite3.connect(ledger.file)) as db:
        for sql in ("UPDATE requests SET digest='bad'", "DELETE FROM events", "DELETE FROM plans"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                db.execute(sql)


def test_independent_processes_compete_for_same_reservation(tmp_path, plan):
    ledger = ExperimentLedger(tmp_path / "ledger.db")
    ledger.record_plan(plan, tmp_path)
    compiled = FixtureBackend(tmp_path).compile_request(plan.for_track(request_id="two-processes", arm="isolated", track="actor"))
    input_file = tmp_path / "compiled.json"
    input_file.write_text(compiled.canonical_json(), encoding="utf-8")
    code = """
from pathlib import Path
import sys
from sprite_pipeline.coip.contracts import CompiledRequest
from sprite_pipeline.coip.ledger import ExperimentLedger
db, snapshot = map(Path, sys.argv[1:])
compiled = CompiledRequest.model_validate_json(snapshot.read_bytes())
print(int(ExperimentLedger(db).reserve(compiled, allow_new=True)[1]))
"""
    jobs = [subprocess.Popen([sys.executable, "-B", "-c", code, str(ledger.file), str(input_file)],
                             cwd=Path(__file__).resolve().parents[2], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True) for _ in range(2)]
    claims = []
    for job in jobs:
        stdout, stderr = job.communicate(timeout=25)
        assert job.returncode == 0, stderr
        claims.append(stdout.strip())
    assert sorted(claims) == ["0", "1"]
    assert [row.state for row in ledger.history("two-processes")] == ["reserved"]


def test_timeout_and_original_receipt_reconciliation(tmp_path, plan, monkeypatch):
    backend = FixtureBackend(tmp_path)
    ledger = ExperimentLedger(tmp_path / "ledger.db")
    ledger.record_plan(plan, tmp_path)
    compiled = backend.compile_request(plan.for_track(request_id="lost", arm="isolated", track="actor"))
    real_submit = backend._submit
    accepted = []

    def lose_response(c):
        accepted.append(real_submit(c))
        raise TimeoutError("secret response contents")
    monkeypatch.setattr(backend, "_submit", lose_response)
    assert backend.submit(compiled, ledger).state == "unknown"
    assert backend.submit(compiled, ExperimentLedger(ledger.file)).state == "unknown"
    assert backend.refresh(compiled, ledger).state == "unknown"
    assert len(accepted) == 1 and not any("secret" in str(e) for e in ledger.history("lost"))
    with pytest.raises(LedgerConflict, match="original receipt"):
        ledger.submitted("lost", accepted[0])
    receipt_file = tmp_path / "lookup.json"
    receipt_data = dict(request_id="lost", backend_name="fixture", compiled_sha256=compiled.fingerprint(), provider_job_id=accepted[0])
    receipt_file.write_text(json.dumps({**receipt_data, "compiled_sha256": "0"*64}), encoding="utf-8")
    with pytest.raises(LedgerConflict, match="another"):
        ledger.reconcile("lost", FileRef.capture(tmp_path, receipt_file), tmp_path)
    receipt_file.write_text(json.dumps(receipt_data), encoding="utf-8")
    proof = FileRef.capture(tmp_path, receipt_file)
    assert ledger.reconcile("lost", proof, tmp_path).recovery_proof == proof
    assert ledger.reconcile("lost", proof, tmp_path).job_id == accepted[0]
    with pytest.raises(LedgerConflict):
        ledger.submitted("lost", "different")
    assert backend.refresh(compiled, ledger).state == "completed"
    assert [e.state for e in ledger.history("lost")] == ["reserved", "unknown", "submitted", "completed"]


def test_failed_job_keeps_artifacts_cost_and_rejection(tmp_path, plan, monkeypatch):
    backend = FixtureBackend(tmp_path)
    ledger = ExperimentLedger(tmp_path / "ledger.db")
    ledger.record_plan(plan, tmp_path)
    compiled = backend.compile_request(plan.for_track(request_id="partial", arm="isolated", track="actor"))
    sent = backend.submit(compiled, ledger)
    partial = make_image(tmp_path, "failed-result.png", (25, 0, 0, 255))
    failed = PollResult(job_id=sent.job_id, status="failed", failure_evidence=FailureEvidence(files=(partial,), cost_usd=None))
    monkeypatch.setattr(backend, "poll", lambda job: failed)
    assert backend.refresh(compiled, ledger).reason == "job_failed"
    assert ledger.history("partial")[-1].failure_evidence.files == (partial,)
    assert ledger.result("partial") is None
    assert backend.submit(compiled, ledger).state == "failed"
    another = backend.compile_request(plan.for_track(request_id="definite", arm="isolated", track="actor"))
    def rejected(_):
        raise SubmissionRejected("mocked explicit rejection")
    monkeypatch.setattr(backend, "_submit", rejected)
    assert backend.submit(another, ledger).reason == "provider_rejected"
    assert backend.submit(another, ledger).state == "failed"


def test_billable_guard_and_crash_after_acceptance(tmp_path, plan, monkeypatch):
    backend = FixtureBackend(tmp_path)
    ledger = ExperimentLedger(tmp_path / "ledger.db")
    ledger.record_plan(plan, tmp_path)
    compiled = backend.compile_request(plan.for_track(request_id="crash", arm="text_only", track="prop"))
    caps = backend.capabilities().model_dump()
    monkeypatch.setattr(backend, "capabilities", lambda: BackendCapabilities(**{**caps, "billable": True}))
    with pytest.raises(PermissionError):
        backend.submit(compiled, ledger)
    assert not ledger.history("crash")
    with monkeypatch.context() as inner:
        def crash(*args):
            raise OSError("simulated receipt publication failure")
        inner.setattr(ledger, "submitted", crash)
        with pytest.raises(OSError):
            backend.submit(compiled, ledger, authorized=True)
    reopened = ExperimentLedger(ledger.file)
    assert backend.submit(compiled, reopened).state == "reserved"
    assert len(list((tmp_path / "fixture-jobs").iterdir())) == 1


def test_result_binding_and_tamper_detection(tmp_path, plan):
    backend, ledger = FixtureBackend(tmp_path), ExperimentLedger(tmp_path / "ledger.db")
    ledger.record_plan(plan, tmp_path)
    compiled = backend.compile_request(plan.for_track(request_id="original", arm="coupled_merged", track="merged"))
    job = backend.submit(compiled, ledger).job_id
    result = backend.normalize_output(backend.poll(job), compiled)
    with pytest.raises(LedgerConflict):
        ledger.complete(BackendResult.model_validate({**result.model_dump(), "provider_job_id": "different"}), tmp_path)
    with pytest.raises(ValidationError):
        BackendResult.model_validate({**result.model_dump(), "effective_indices": (2, 1)})
    (tmp_path / result.raw_frames[0].path).write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        backend.refresh(compiled, ledger)
    assert ledger.history("original")[-1].state == "submitted"
    assert ledger.result("original") is None


def test_scores_separate_unknown_alignment_and_repair(plan):
    fields = dict(planned_contact_frames=3, visible_contact_frames=0, cpe=None, par=None,
                  onset_offset_frames=None, foot_drift_px=None, static_region_drift=None, detachment_frames=None,
                  layer_bleed_ratio=None, unknown_occlusion_ratio=1, reach_y_px=None)
    unknown = EvaluationMetrics(**fields)
    measured = EvaluationMetrics(**{**fields, "visible_contact_frames": 2, "cpe": .125, "unknown_occlusion_ratio": 1/3})
    report = EvaluationReport(event_id="e1", backend_name="fixture", arm="coupled_merged", source_sha256=plan.fingerprint(),
                              pre_calibration=unknown, post_l1=measured, l1_shift_xy_px=(2, -1), l1_timing_shift_frames=-1)
    assert EvaluationReport.model_validate_json(report.canonical_json()) == report
    with pytest.raises(ValidationError):
        EvaluationMetrics(**{**fields, "cpe": 0})
    with pytest.raises(ValidationError):
        EvaluationReport.model_validate({**report.model_dump(), "after_local_repair": measured})
    repaired = EvaluationReport.model_validate({**report.model_dump(), "after_local_repair": measured, "repaired_source_sha256": "b"*64})
    assert repaired.pre_calibration.cpe is None and repaired.post_l1 == report.post_l1
