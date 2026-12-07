"""Track C acceptance: in-memory HTTP only, real SQLite receipts, PNG bytes and local ffmpeg."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
from io import BytesIO
import json
import socket
import subprocess

import httpx
from PIL import Image
import pytest

from sprite_pipeline.coip.backends import load_backend
from sprite_pipeline.coip.backends import tokenhub_video as video
from sprite_pipeline.coip.backends.pixellab import ANIMATE, INTERPOLATE, assemble_interpolation
from sprite_pipeline.coip.backends.tokenhub_video import VideoFrames, extract_video_frames
from sprite_pipeline.coip.contracts import FileRef, InteractionEventPlan
from sprite_pipeline.coip.ledger import ExperimentLedger, LedgerConflict, OriginalSubmission, SubmissionDeferred


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("a Track C test attempted a real DNS or socket operation")
    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    monkeypatch.setattr(socket.socket, "connect_ex", unexpected)
    monkeypatch.delenv("TOKENHUB_API_KEY", raising=False)
    monkeypatch.delenv("PIXELLAB_API_KEY", raising=False)


def png(i, side=128):
    image = Image.new("RGBA", (side, side))
    image.putpixel((2, 3), (i, 29, 73, 255))
    out = BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def b64(data):
    return base64.b64encode(data).decode("ascii")


def file_ref(root, name, data):
    path = root / name
    path.write_bytes(data)
    return FileRef.capture(root, path)


def make_plan(root, *, side=128, length=4, handle_y=7, keys=True):
    actor = file_ref(root, "actor.png", png(3, side))
    prop = file_ref(root, "prop.png", png(15, side))
    anchors = []
    if keys:
        merged = file_ref(root, "merged.png", png(23, side))
        end = file_ref(root, "end.png", png(94, side))
        anchors = [{"frame": 0, "merged_image": merged},
                   {"frame": length - 1, "actor_xy": (20, handle_y), "prop_xy": (20, handle_y),
                    "actor_image": end, "prop_image": prop, "merged_image": merged}]
    return InteractionEventPlan.model_validate({
        "spec": {"event_id": "interaction", "prompt": "Reach the contact point and hold.", "interaction_kind": "hold",
                 "actor_image": actor, "prop_image": prop, "stage_width": side, "stage_height": side,
                 "fps": 11.5, "total_frames": length},
        "choreography": {
            "stage": {"width": side, "height": side, "actor_rect": [0, 0, 18, 24],
                      "prop_rect": [18, 1, 21, 25], "ground_y": 26},
            "actor_effector": {"name": "tip", "xy": [9, 15], "source": "visible"},
            "prop_target": {"name": "contact", "xy": [20, handle_y], "source": "visible"},
            "prop_pivot": {"name": "axis", "xy": [31, 12], "source": "inferred"},
            "phases": [
                {"phase_id": "reach", "label": "reach", "start_frame": 0, "end_frame": 1,
                 "actor_motion": "extend", "prop_motion": "stay", "contact_active": False},
                {"phase_id": "hold", "label": "hold", "start_frame": 1, "end_frame": length,
                 "actor_motion": "maintain contact", "prop_motion": "respond", "contact_active": True}],
            "contact_frame": 1, "keyframe_specs": anchors,
        },
    })


def request(plan, key="trial", arm="coupled_dual_track", track="actor"):
    return plan.for_track(request_id=key, arm=arm, track=track, seed=31)


def ledger_for(root, plan):
    ledger = ExperimentLedger(root / "ledger.db")
    ledger.record_plan(plan, root)
    return ledger


def conditions(compiled):
    return {c.name: c for c in compiled.condition_report.conditions}


def test_registry_and_video_live_gate(tmp_path):
    p = make_plan(tmp_path)
    for name in ("fixture", "pixellab", "tokenhub_image", "tokenhub_video"):
        backend = load_backend(name, tmp_path)
        assert backend.capabilities().name == name
        assert backend.capabilities().billable == (name != "fixture")
        compiled = backend.compile_request(request(p))
        assert set(conditions(compiled)) == set(request(p).condition_names())
    video = load_backend("tokenhub_video", tmp_path)
    ledger = ledger_for(tmp_path, p)
    with pytest.raises(NotImplementedError, match="Track F"):
        video.submit(video.compile_request(request(p)), ledger, authorized=True)
    assert ledger.history("trial") == ()
    with pytest.raises(ValueError, match="MockTransport"):
        load_backend("tokenhub_video", tmp_path, transport=object())


@pytest.mark.parametrize("name", ["pixellab", "tokenhub_image"])
def test_missing_configuration_does_not_consume_request_id(tmp_path, name):
    plan = make_plan(tmp_path)
    transport = httpx.MockTransport(lambda r: pytest.fail("missing credentials reached HTTP"))
    backend = load_backend(name, tmp_path, api_key="", transport=transport)
    ledger, compiled = ledger_for(tmp_path, plan), backend.compile_request(request(plan))
    with pytest.raises(ValueError, match="credential"):
        backend.submit(compiled, ledger, authorized=True)
    assert not ledger.history("trial")


@pytest.mark.parametrize("wrong_size", [False, True])
def test_invalid_reference_is_local_input_evidence(tmp_path, wrong_size):
    data = make_plan(tmp_path).model_dump()
    if wrong_size:
        raw = png(17, 64)
    else:
        frames = [Image.new("RGBA", (128, 128), color) for color in ("red", "blue")]
        buf = BytesIO()
        frames[0].save(buf, format="PNG", save_all=True, append_images=frames[1:], duration=200)
        raw = buf.getvalue()
    data["spec"]["actor_image"] = file_ref(tmp_path, "invalid.png", raw)
    plan = InteractionEventPlan.model_validate(data)
    transport = httpx.MockTransport(lambda r: pytest.fail("invalid input reached HTTP"))
    backend = load_backend("pixellab", tmp_path, api_key="test", transport=transport)
    ledger, compiled = ledger_for(tmp_path, plan), backend.compile_request(request(plan))
    receipt = backend.submit(compiled, ledger, authorized=True)
    assert receipt.state == "failed" and receipt.reason == "invalid_input"


def test_animate_exact_wire_raw_context_and_reopen(tmp_path):
    plan = make_plan(tmp_path, keys=False)
    req = request(plan)
    calls = []
    images = [png(3), png(9), png(9), png(10), png(11)]
    def handler(http_request):
        calls.append(http_request.method)
        assert http_request.headers["Authorization"] == "Bearer unit-pixel-key"
        if http_request.method == "POST":
            body = json.loads(http_request.content)
            assert http_request.url.path == "/v2/" + ANIMATE
            assert set(body) == {"first_frame", "no_background", "action", "frame_count", "seed"}
            assert body["seed"] == 31 and body["no_background"] and body["frame_count"] == 4
            assert base64.b64decode(body["first_frame"]["base64"]) == req.actor_image.read_bytes(tmp_path)
            assert "actor layer" in body["action"]
            return httpx.Response(200, json={"background_job_id": "a-1"})
        assert http_request.url.path == "/v2/background-jobs/a-1"
        if len(calls) == 2:
            return httpx.Response(200, json={"id": "a-1", "status": "processing"})
        return httpx.Response(200, json={"id": "a-1", "status": "completed", "cost_usd": 0.03,
                              "last_response": {"images": [b64(im) for im in images], "fps": 12}})
    transport = httpx.MockTransport(handler)
    def reopen():
        return load_backend("pixellab", tmp_path, api_key="unit-pixel-key", transport=transport)
    backend, ledger = reopen(), ledger_for(tmp_path, plan)
    compiled = backend.compile_request(req)
    with pytest.raises(PermissionError):
        backend.submit(compiled, ledger)
    assert not calls and not ledger.history(req.request_id)
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: reopen().submit(compiled, ledger, authorized=True), range(3)))
    assert calls == ["POST"] and backend.submit(compiled, ledger).job_id == "a-1"
    assert conditions(compiled)["prop_image"].status == "dropped"
    assert conditions(compiled)["fps"].status == "approximated"
    assert reopen().refresh(compiled, ledger).state == "submitted"
    assert reopen().refresh(compiled, ledger).state == "completed"
    assert reopen().refresh(compiled, ledger).state == "completed" and calls == ["POST", "GET", "GET"]
    result = ledger.result(req.request_id)
    assert [ref.read_bytes(tmp_path) for ref in result.raw_frames] == images
    assert (result.effective_indices, result.fps, result.cost_usd) == ((1, 2, 3, 4), 12, 0.03)
    proof = OriginalSubmission.model_validate_json(backend.submission_proof(compiled).read_bytes(tmp_path))
    assert proof.compiled_sha256 == compiled.fingerprint() and proof.provider_job_id == "a-1"


@pytest.mark.parametrize(("side", "count"), [(64, 16), (128, 4)])
def test_interpolation_native_intermediates_and_assembled_provenance(tmp_path, side, count):
    plan = make_plan(tmp_path, side=side, length=count)
    req = request(plan)
    mids = [png(i, side) for i in range(count - 2)]
    def handler(r):
        assert r.method == "POST" and r.url.path == "/v2/interpolation-v2"
        body = json.loads(r.content)
        assert set(body) == {"start_image", "end_image", "action", "image_size"}
        assert body["image_size"] == {"width": side, "height": side}
        for name, value in (("start_image", 3), ("end_image", 94)):
            assert body[name] == {"size": body["image_size"],
                                  "image": {"type": "base64", "format": "png", "base64": b64(png(value, side))}}
        return httpx.Response(200, json={"images": [b64(im) for im in mids]})
    backend = load_backend("pixellab", tmp_path, route=INTERPOLATE, transport=httpx.MockTransport(handler), api_key="test")
    compiled, ledger = backend.compile_request(req), ledger_for(tmp_path, plan)
    assert conditions(compiled)["seed"].status == "dropped"
    assert backend.submit(compiled, ledger, authorized=True).state == "submitted"
    assert backend.refresh(compiled, ledger).state == "completed"
    result = ledger.result("trial")
    assert [r.read_bytes(tmp_path) for r in result.raw_frames] == mids and result.cost_usd is None
    playback = assemble_interpolation(tmp_path, ledger, ("trial",))
    assert [f.ref.read_bytes(tmp_path) for f in playback] == [png(3, side), *mids, png(94, side)]
    assert [f.raw_index for f in playback] == [None, *range(count - 2), None]
    assert playback[0].origin == playback[-1].origin == "input_anchor"


def test_interpolation_limits_the_compiled_action_before_reserving(tmp_path):
    backend = load_backend("pixellab", tmp_path, route=INTERPOLATE)
    plan = make_plan(tmp_path)
    req = request(plan)
    suffix = "\nRender the actor layer only."
    at_limit = req.model_copy(update={"prompt": "a" * (500 - len(suffix))})
    assert backend.capabilities().prompt_char_limit == 500
    assert len(conditions(backend.compile_request(at_limit))["prompt"].applied) == 500
    with pytest.raises(ValueError, match="500 characters"):
        backend.compile_request(at_limit.model_copy(update={"prompt": at_limit.prompt + "a"}))
    assert ledger_for(tmp_path, plan).history(req.request_id) == ()


@pytest.mark.parametrize(("side", "count", "route", "error"), [
    (96, 4, ANIMATE, "64x64"), (128, 5, ANIMATE, "even"), (64, 18, ANIMATE, "even"),
    (64, 4, INTERPOLATE, "14 or 2"), (128, 16, INTERPOLATE, "14 or 2"),
])
def test_pixel_capability_limits_precede_reservation(tmp_path, side, count, route, error):
    plan = make_plan(tmp_path, side=side, length=count)
    backend = load_backend("pixellab", tmp_path, route=route)
    with pytest.raises(ValueError, match=error):
        backend.compile_request(request(plan))


def test_missing_endpoints_prompt_limit_and_forged_condition_report(tmp_path):
    plan = make_plan(tmp_path, keys=False)
    with pytest.raises(ValueError, match="end image"):
        load_backend("pixellab", tmp_path, route=INTERPOLATE).compile_request(request(plan))
    with pytest.raises(ValueError, match="start image"):
        load_backend("pixellab", tmp_path).compile_request(request(plan, arm="coupled_merged", track="merged"))
    with pytest.raises(ValueError, match="1000"):
        load_backend("pixellab", tmp_path).compile_request(request(plan).model_copy(update={"prompt": "a"*1001}))
    with pytest.raises(ValueError, match="seed"):
        load_backend("pixellab", tmp_path).compile_request(request(plan).model_copy(update={"seed": -1}))
    backend = load_backend("pixellab", tmp_path)
    compiled = backend.compile_request(request(plan))
    fake = compiled.model_dump()
    fake["condition_report"]["conditions"][0].update(status="native", applied="never transmitted")
    with pytest.raises(LedgerConflict, match="condition report"):
        backend.submit(type(compiled).model_validate(fake), ledger_for(tmp_path, plan), authorized=True)


@pytest.mark.parametrize(("status", "state"), [(400, "failed"), (429, "failed"), (408, "unknown"), (502, "unknown"),
                                                 (307, "unknown"), (200, "unknown")])
def test_no_paid_retry_after_rejection_ambiguous_status_or_missing_receipt(tmp_path, status, state):
    plan = make_plan(tmp_path)
    calls = []
    def handler(r):
        calls.append(r.method)
        return httpx.Response(status, headers={"location": "https://other.invalid/"}, json={})
    backend = load_backend("pixellab", tmp_path, transport=httpx.MockTransport(handler), api_key="test")
    ledger, compiled = ledger_for(tmp_path, plan), backend.compile_request(request(plan))
    assert backend.submit(compiled, ledger, authorized=True).state == state
    assert backend.submit(compiled, ledger, authorized=True).state == backend.refresh(compiled, ledger).state == state
    assert calls == ["POST"]


def test_poll_identity_size_and_partial_evidence(tmp_path):
    plan = make_plan(tmp_path)
    replies = [{"id": "another", "status": "completed"}, {"id": "j", "status": "completed", "usage": {"cost_usd": 0.2},
                "last_response": {"images": [b64(png(3)), "not-base64!", b64(png(8, 64))]}}]
    def handler(r):
        if r.method == "POST":
            body = json.loads(r.content)
            assert base64.b64decode(body["last_frame"]["base64"]) == png(94)
            return httpx.Response(202, json={"background_job_id": "j"})
        return httpx.Response(200, json=replies.pop(0))
    backend = load_backend("pixellab", tmp_path, transport=httpx.MockTransport(handler), api_key="test")
    ledger, compiled = ledger_for(tmp_path, plan), backend.compile_request(request(plan))
    backend.submit(compiled, ledger, authorized=True)
    with pytest.raises(LedgerConflict, match="different job"):
        backend.refresh(compiled, ledger)
    assert ledger.history("trial")[-1].state == "submitted"
    receipt = backend.refresh(compiled, ledger)
    assert receipt.state == "failed" and receipt.failure_evidence.cost_usd == 0.2
    good, wrong_size, manifest = receipt.failure_evidence.files
    assert (good.read_bytes(tmp_path), wrong_size.read_bytes(tmp_path)) == (png(3), png(8, 64))
    evidence = json.loads(manifest.read_bytes(tmp_path))
    assert evidence["slots"] == [good.model_dump(), None, wrong_size.model_dump()]
    assert evidence["issues"] == ["invalid_image", "unexpected_canvas"]


@pytest.mark.parametrize(("arm", "track", "expected_roles"), [
    ("isolated", "actor", ["actor_image"]), ("text_only", "prop", ["prop_image"]),
    ("coupled_dual_track", "actor", ["actor_image", "prop_image", "keyframe:3:actor_image",
                                     "keyframe:3:prop_image", "keyframe:3:merged_image"]),
])
def test_tokenhub_reference_visibility_and_faithful_conditions(tmp_path, arm, track, expected_roles):
    plan = make_plan(tmp_path)
    req = request(plan, arm=arm, track=track)
    def handler(r):
        assert r.method == "POST" and r.url.host == "tokenhub.tencentmaas.com"
        assert r.url.path == "/v1/wand/si-image/generation" and r.headers["authorization"] == "Bearer unit-key"
        body = json.loads(r.content)
        assert body["model"] == "seedream-image-v5.5" and "seed" not in body
        assert (body["size"], body["background"], body["output_format"], body["response_format"]) == (
            "2K", "transparent", "png", "b64_json")
        assert len(body["prompt"]) <= 600
        assert len(body["images"]) == len(expected_roles)
        for i, (role, data) in enumerate(zip(expected_roles, body["images"], strict=True), 1):
            raw = base64.b64decode(data.split(",", 1)[1], validate=True)
            assert f"Ref{i}={role}" in body["prompt"]
            assert hashlib.sha256(raw).hexdigest() in rows[role].applied
        if arm.startswith("coupled"):
            assert rows["prop_target"].applied in body["prompt"] and rows["prop_target"].status == "approximated"
            assert "keyframe:3:actor_xy" in rows
        else:
            assert "prop_target" not in rows and "20.0, 7.0" not in body["prompt"]
        return httpx.Response(200, json={"data": [{"b64_json": b64(png(55, 96))}], "usage": {"cost_usd": 0.1}})
    backend = load_backend("tokenhub_image", tmp_path, frame_index=3, transport=httpx.MockTransport(handler), api_key="unit-key")
    compiled, ledger = backend.compile_request(req), ledger_for(tmp_path, plan)
    rows = conditions(compiled)
    assert rows["frames"].status == "approximated" and rows["seed"].status == "dropped"
    assert backend.submit(compiled, ledger, authorized=True).state == "submitted"
    assert backend.refresh(compiled, ledger).state == "completed"
    result = ledger.result("trial")
    assert (len(result.raw_frames), result.width, result.height, result.cost_usd) == (1, 96, 96, 0.1)
    assert result.raw_frames[0].read_bytes(tmp_path) == png(55, 96)


def test_cli_can_pin_and_resume_m1_hidream_keyframe(tmp_path):
    from sprite_pipeline.coip.cli import BackendConfig

    plan = make_plan(tmp_path, side=256)
    ledger, calls = ledger_for(tmp_path, plan), []
    def handler(r):
        calls.append(r.url.path)
        assert json.loads(r.content)["model"] == "hidream-image-o1-1.5-edit"
        return httpx.Response(200, content=png(7))
    options = {"transport": httpx.MockTransport(handler), "api_key": "test"}
    legacy = load_backend("tokenhub_image", tmp_path, model="hidream-image-o1-1.5-edit", **options)
    old = legacy.compile_request(request(plan))
    assert old.backend_variant == "tokenhub-wand-v1/hidream-image-o1-1.5-edit/frame-0"
    assert "Reference 1: actor_image" in conditions(old)["prompt"].applied
    assert legacy.submit(old, ledger, authorized=True).state == "submitted"
    pinned = BackendConfig(name="tokenhub_image", model="hidream-image-o1-1.5-edit").load(tmp_path, ())
    assert pinned.refresh(old, ledger).state == "completed" and ledger.result("trial").width == 128
    current = load_backend("tokenhub_image", tmp_path, **options)
    assert BackendConfig(name="tokenhub_image").load(tmp_path, ()).variant == current.variant
    with pytest.raises(LedgerConflict):
        current.submit(current.compile_request(request(plan)), ledger, authorized=True)
    assert calls == ["/v1/wand/hidream-image/images/edits"]


def door_keyframe_plan(root, handle_y=38):
    data = make_plan(root, length=16, handle_y=handle_y).model_dump()
    data["spec"]["prompt"] = "侧视角色用右手推开木门。\n保持原像素画风和脚底位置。"
    data["spec"]["interaction_kind"] = "push_open"
    motions = [
        ("reach", "伸手", "The actor extends the right forearm toward the iron handle", "The wooden door stays shut"),
        ("engage", "握住", "Fingers close firmly around the handle with the elbow bent", "The latch yields slightly"),
        ("push", "推开", "The shoulder follows the palm along the opening arc", "The door leaf rotates on its hinge"),
        ("release", "松手", "The wrist draws back and the character settles upright", "The open door comes to rest"),
    ]
    c = data["choreography"]
    c["stage"].update(actor_rect=(8, 26, 62, 80), prop_rect=(74, 10, 25, 96), ground_y=106)
    c["actor_effector"].update(name="right palm", xy=(59, 60))
    c["prop_target"].update(name="iron handle", xy=(81.1, handle_y))
    c["prop_pivot"].update(name="door hinge", xy=(92, 55))
    start, finish = c["keyframe_specs"]
    c["keyframe_specs"] = [start, dict(frame=4, actor_xy=(81.1, handle_y), prop_xy=(81.1, handle_y)),
                           {**finish, "actor_xy": (72, handle_y + 4), "prop_xy": (88.5, handle_y)}]
    c["phases"] = [dict(phase_id=key, label=label, start_frame=i*4, end_frame=(i+1)*4,
                        actor_motion=actor, prop_motion=prop, contact_active=i in (1, 2))
                   for i, (key, label, actor, prop) in enumerate(motions)]
    c.update(contact_frame=4, release_frame=12)
    return InteractionEventPlan.model_validate(data)


@pytest.mark.parametrize(("arm", "track"), [
    ("isolated", "actor"), ("isolated", "prop"), ("text_only", "actor"), ("text_only", "prop"),
    ("coupled_dual_track", "actor"), ("coupled_dual_track", "prop"), ("coupled_merged", "merged"),
])
def test_seedream_four_phase_keyframes_respect_each_arm_on_wire(tmp_path, arm, track):
    plan = door_keyframe_plan(tmp_path)
    ledger = ledger_for(tmp_path, plan)
    coupled = arm.startswith("coupled")
    for frame in (0, 4, 8, 15):
        sent = []
        def capture(req):
            sent.append(json.loads(req.content))
            return httpx.Response(200, content=png(55))
        backend = load_backend("tokenhub_image", tmp_path, frame_index=frame, api_key="test",
                               transport=httpx.MockTransport(capture))
        req = request(plan, f"still-{frame}", arm, track)
        compiled = backend.compile_request(req)
        rows = conditions(compiled)
        assert backend.submit(compiled, ledger, authorized=True).state == "submitted"
        assert backend.refresh(compiled, ledger).state == "completed"
        body, = sent
        prompt = body["prompt"]
        assert prompt == rows["prompt"].applied and len(prompt) <= 600
        assert plan.spec.prompt in prompt
        for p in plan.choreography.phases:
            expected = int(arm != "isolated" and p.start_frame <= frame < p.end_frame)
            assert prompt.count(p.actor_motion) == prompt.count(p.prop_motion) == expected

        refs = {name: getattr(req, name) for name in ("actor_image", "prop_image") if getattr(req, name)}
        if coupled:
            for k in plan.choreography.keyframe_specs:
                if k.frame == frame:
                    refs.update({f"keyframe:{frame}:{name}": getattr(k, name)
                                 for name in ("actor_image", "prop_image", "merged_image") if getattr(k, name)})
            for name in ("stage", "phases", "actor_effector", "prop_target", "prop_pivot", "contact_window"):
                assert rows[name].status == "approximated" and rows[name].applied in prompt
            for name, row in rows.items():
                if name.startswith("keyframe:"):
                    assert (row.status == "dropped") == (name.split(":")[1] != str(frame))
                    if row.status == "approximated":
                        assert row.applied in prompt
        else:
            assert set(rows).isdisjoint({"stage", "phases", "actor_effector", "prop_target", "prop_pivot", "contact_window"})
            assert len(refs) == 1 and "keyframe:" not in prompt
        assert [base64.b64decode(image.split(",")[1]) for image in body["images"]] == [
            ref.read_bytes(tmp_path) for ref in refs.values()]
        for i, name in enumerate(refs, 1):
            assert f"Ref{i}={name}" in prompt


def test_seedream_moves_the_target_only_in_coupled_arms(tmp_path):
    high, low = (door_keyframe_plan(tmp_path, y) for y in (38, 82))
    backend = load_backend("tokenhub_image", tmp_path, frame_index=15)
    for arm, track in (("isolated", "actor"), ("text_only", "actor"), ("coupled_dual_track", "actor"),
                       ("coupled_merged", "merged")):
        original, changed = (conditions(backend.compile_request(request(p, arm=arm, track=track))) for p in (high, low))
        if arm.startswith("coupled"):
            for name in ("prop_target", "keyframe:15:actor_xy", "keyframe:15:prop_xy"):
                assert original[name].applied != changed[name].applied
                assert changed[name].applied in changed["prompt"].applied
        else:
            assert original == changed


def test_seedream_preserves_multiline_user_and_current_phase_text(tmp_path):
    data = door_keyframe_plan(tmp_path).model_dump()
    data["spec"]["prompt"] += "\n[0,16) User note: preserve the paint / keep the scratches"
    data["choreography"]["phases"][1]["actor_motion"] += "\nKeep fingers curled."
    plan = InteractionEventPlan.model_validate(data)
    for arm in ("isolated", "text_only", "coupled_dual_track"):
        req = request(plan, arm=arm)
        backend = load_backend("tokenhub_image", tmp_path, frame_index=4)
        prompt = conditions(backend.compile_request(req))["prompt"].applied
        assert plan.spec.prompt in prompt
        assert ("Keep fingers curled." in prompt) == (arm != "isolated")
        assert plan.choreography.phases[-1].prop_motion not in prompt


@pytest.mark.parametrize("arm", ["isolated", "text_only", "coupled_dual_track"])
def test_seedream_rejects_excess_prompt_before_approval(tmp_path, arm):
    data = make_plan(tmp_path).model_dump()
    backend = load_backend("tokenhub_image", tmp_path)
    def compile_prompt():
        req = request(InteractionEventPlan.model_validate(data), arm=arm)
        return conditions(backend.compile_request(req))["prompt"].applied
    extra = 600 - len(compile_prompt())
    assert extra >= 0
    data["spec"]["prompt"] += "推" * extra
    assert len(compile_prompt()) == 600
    data["spec"]["prompt"] += "门"
    with pytest.raises(ValueError, match="601 characters"):
        compile_prompt()


@pytest.mark.parametrize("arm", ["text_only", "coupled_dual_track"])
def test_seedream_long_stage_only_affects_its_own_keyframes(tmp_path, arm):
    data = door_keyframe_plan(tmp_path).model_dump()
    motion = "手指张开" * 160
    data["choreography"]["phases"][-1]["actor_motion"] = motion
    req = request(InteractionEventPlan.model_validate(data), arm=arm)
    early = load_backend("tokenhub_image", tmp_path, frame_index=11).compile_request(req)
    assert motion not in conditions(early)["prompt"].applied
    with pytest.raises(ValueError, match="limit 600"):
        load_backend("tokenhub_image", tmp_path, frame_index=12).compile_request(req)


@pytest.mark.parametrize("issue", ["dimensions", "body"])
def test_seedream_invalid_reference_stops_before_post(tmp_path, monkeypatch, issue):
    from sprite_pipeline.coip.backends import tokenhub_image

    plan = make_plan(tmp_path, keys=False)
    if issue == "dimensions":
        # The parameter limits apply to reference pixels, independently of the event stage.
        data = plan.model_dump()
        data["spec"]["actor_image"] = file_ref(tmp_path, "small.png", png(2, 14)).model_dump()
        plan = InteractionEventPlan.model_validate(data)
    else:
        monkeypatch.setattr(tokenhub_image, "_SEEDREAM_BODY_LIMIT", 256)
    backend = load_backend("tokenhub_image", tmp_path, api_key="test",
                           transport=httpx.MockTransport(lambda _: pytest.fail("invalid input reached HTTP")))
    ledger, compiled = ledger_for(tmp_path, plan), backend.compile_request(request(plan))
    assert backend.submit(compiled, ledger, authorized=True).reason == "invalid_input"


@pytest.mark.parametrize("locator", [
    "http://cdn.example.test/p", "https://127.0.0.1/p", "https://cdn.localhost/p",
    "https://cdn.example.test:444/p", "https://name@cdn.example.test/p", "file:///tmp/result",
    "https://cdn.example.test/p#fragment", "https://cdn.example.test\\@evil.test/image",
])
def test_untrusted_image_download_is_never_requested(tmp_path, locator):
    plan = make_plan(tmp_path)
    calls = []
    def handler(r):
        calls.append(r.method)
        return httpx.Response(200, json={"data": [{"url": locator}], "cost_usd": 0.1})
    backend = load_backend("tokenhub_image", tmp_path, transport=httpx.MockTransport(handler), api_key="test",
                           download_hosts=("cdn.example.test",))
    compiled, ledger = backend.compile_request(request(plan)), ledger_for(tmp_path, plan)
    backend.submit(compiled, ledger, authorized=True)
    failed = backend.refresh(compiled, ledger)
    assert failed.state == "failed" and failed.failure_evidence.cost_usd == 0.1
    assert calls == ["POST"]


def test_signed_image_get_recovery_has_no_bearer_redirect_or_paid_resubmit(tmp_path):
    plan = make_plan(tmp_path)
    calls = []
    locator = "https://cdn.example.test/result.png?sig=unit-signed-locator"
    def handler(r):
        calls.append(r.method)
        if r.method == "POST":
            return httpx.Response(200, json={"request_id": "sync-img", "data": [{"url": locator}]})
        assert str(r.url) == locator
        assert "authorization" not in r.headers and "cookie" not in r.headers
        if calls.count("GET") == 1:
            raise httpx.ReadTimeout("download interrupted", request=r)
        if calls.count("GET") == 2:
            return httpx.Response(302, headers={"location": "https://elsewhere.invalid/file"})
        return httpx.Response(200, content=png(4))
    def reopen(hosts=("cdn.example.test",)):
        return load_backend("tokenhub_image", tmp_path, transport=httpx.MockTransport(handler),
                            api_key="unit-image-bearer", download_hosts=hosts)
    ledger = ledger_for(tmp_path, plan)
    compiled = reopen().compile_request(request(plan))
    assert reopen(()).submit(compiled, ledger, authorized=True).state == "submitted"
    with pytest.raises(PermissionError, match="trusted hostname"):
        reopen(("cdn.example.test.evil.test",)).refresh(compiled, ledger)
    assert calls == ["POST"]
    for file in tmp_path.rglob("*.json"):
        assert b"unit-signed-locator" not in file.read_bytes() and b"unit-image-bearer" not in file.read_bytes()
    for error in ("interrupted", "302"):
        with pytest.raises(ValueError, match=error):
            reopen().refresh(compiled, ledger)
        assert ledger.history("trial")[-1].state == "submitted"
    assert reopen().submit(compiled, ledger).job_id == "sync-img"
    assert reopen().refresh(compiled, ledger).state == "completed"
    assert calls == ["POST", "GET", "GET", "GET"]


def test_two_keyframes_and_two_segments_have_independent_receipts_and_resume(tmp_path):
    base = make_plan(tmp_path, length=7, keys=False)
    ledger = ledger_for(tmp_path, base)
    posts, gets = [], []
    def handler(r):
        if r.method == "POST":
            posts.append(r.url.path)
            if r.url.path.endswith("/generation"):
                i = len(posts)
                return httpx.Response(200, json={"request_id": f"image-{i}", "data": [{"b64_json": b64(png(i + 60))}]})
            body = json.loads(r.content)
            if len(posts) == 3:
                assert base64.b64decode(body["start_image"]["image"]["base64"]) == png(3)
                assert base64.b64decode(body["end_image"]["image"]["base64"]) == png(61)
                return httpx.Response(200, json={"background_job_id": "segment-1"})
            assert base64.b64decode(body["start_image"]["image"]["base64"]) == png(61)
            assert base64.b64decode(body["end_image"]["image"]["base64"]) == png(62)
            raise httpx.ReadTimeout("second segment may have been accepted", request=r)
        job = r.url.path.split("/")[-1]
        gets.append(job)
        return httpx.Response(200, json={"id": job, "status": "completed",
                              "last_response": {"images": [b64(png(21)), b64(png(22))]}, "usage": {"cost_usd": 0.05}})

    transport = httpx.MockTransport(handler)
    keys = []
    for i in (3, 6):
        backend = load_backend("tokenhub_image", tmp_path, frame_index=i, transport=transport, api_key="test")
        key = f"event-actor-key-{i}"
        compiled = backend.compile_request(request(base, key))
        assert backend.submit(compiled, ledger, authorized=True).state == "submitted"
        assert backend.refresh(compiled, ledger).state == "completed"
        keys.append({"frame": i, "actor_image": ledger.result(key).raw_frames[0]})
    derived = base.model_dump()
    derived["choreography"]["keyframe_specs"] = keys
    plan = InteractionEventPlan.model_validate(derived)
    assert ledger.record_plan(plan, tmp_path) != base.fingerprint()
    def segment(span):
        return load_backend("pixellab", tmp_path, span=span, route=INTERPOLATE, transport=transport, api_key="test")

    first, second = segment((0, 4)), segment((3, 7))
    c1 = first.compile_request(request(plan, "actor-0-4"))
    c2 = second.compile_request(request(plan, "actor-3-7"))
    assert first.submit(c1, ledger, authorized=True).state == "submitted"
    assert first.refresh(c1, ledger).state == "completed"
    assert second.submit(c2, ledger, authorized=True).state == "unknown"
    assert second.refresh(c2, ledger).state == "unknown"
    with pytest.raises(ValueError, match="completed"):
        assemble_interpolation(tmp_path, ledger, ("actor-0-4", "actor-3-7"))
    with pytest.raises(LedgerConflict):
        second.submit(second.compile_request(request(plan, "actor-0-4")), ledger, authorized=True)
    # Reopen on disk. No stage, including either prerequisite, has to be submitted again.
    ledger = ExperimentLedger(tmp_path / "ledger.db")
    assert first.submit(c1, ledger).state == "completed" and second.submit(c2, ledger).state == "unknown"
    proof = OriginalSubmission(request_id="actor-3-7", compiled_sha256=c2.fingerprint(),
                               backend_name="pixellab", provider_job_id="segment-2")
    ledger.reconcile("actor-3-7", file_ref(tmp_path, "original.json", proof.canonical_json().encode()), tmp_path)
    assert segment((3, 7)).refresh(c2, ledger).state == "completed"
    playback = assemble_interpolation(tmp_path, ledger, ("actor-0-4", "actor-3-7"))
    assert [f.origin for f in playback] == ["input_anchor", "generated", "generated", "input_anchor",
                                           "generated", "generated", "input_anchor"]
    assert [f.ref.read_bytes(tmp_path) for f in playback] == [png(i) for i in (3, 21, 22, 61, 21, 22, 62)]
    assert len(ledger.result("actor-0-4").raw_frames) == len(ledger.result("actor-3-7").raw_frames) == 2
    assert [r.state for r in ledger.history("actor-3-7")] == ["reserved", "unknown", "submitted", "completed"]
    assert len(posts) == 4 and gets == ["segment-1", "segment-2"]
    with pytest.raises(ValueError, match="boundary"):
        assemble_interpolation(tmp_path, ledger, ("actor-3-7", "actor-0-4"))


def test_crash_after_durable_ack_before_ledger_submission(tmp_path, monkeypatch):
    plan = make_plan(tmp_path)
    calls = []
    def handler(r):
        calls.append(r.method)
        return httpx.Response(200, content=png(58))
    def reopen():
        return load_backend("tokenhub_image", tmp_path, api_key="test", transport=httpx.MockTransport(handler))
    backend, ledger = reopen(), ledger_for(tmp_path, plan)
    compiled = backend.compile_request(request(plan))
    def crash(*args):
        raise RuntimeError("crash before ledger transition")
    monkeypatch.setattr(ledger, "submitted", crash)
    with pytest.raises(RuntimeError, match="crash"):
        backend.submit(compiled, ledger, authorized=True)
    new = ExperimentLedger(tmp_path / "ledger.db")
    assert reopen().submit(compiled, new, authorized=True).state == "reserved"
    new.reconcile("trial", reopen().submission_proof(compiled), tmp_path)
    assert reopen().refresh(compiled, new).state == "completed" and calls == ["POST"]


def test_tampered_inputs_and_results_do_not_become_new_submissions(tmp_path):
    plan, calls = make_plan(tmp_path), []
    def handler(r):
        calls.append(r.method)
        return httpx.Response(200, content=png(17))
    backend = load_backend("tokenhub_image", tmp_path, api_key="test", transport=httpx.MockTransport(handler))
    ledger = ledger_for(tmp_path, plan)
    compiled = backend.compile_request(request(plan))
    backend.submit(compiled, ledger, authorized=True)
    poll = backend.poll(ledger.history("trial")[-1].job_id)
    result = backend.normalize_output(poll, compiled)
    (tmp_path / result.raw_frames[0].path).write_bytes(png(18))
    with pytest.raises(ValueError, match="changed"):
        backend.refresh(compiled, ledger)
    other = backend.compile_request(request(plan, "other"))
    (tmp_path / plan.spec.actor_image.path).write_bytes(png(91))
    assert backend.submit(other, ledger, authorized=True).reason == "invalid_input"
    assert backend.submit(compiled, ledger).state == "submitted" and calls == ["POST"]


def test_interpolation_rejects_short_delivery_and_recovers_submit_only_usd(tmp_path):
    plan = make_plan(tmp_path)
    def handler(r):
        if r.method == "POST":
            return httpx.Response(200, json={"background_job_id": "short", "usage": {"type": "usd", "usd": 0.125}})
        return httpx.Response(200, json={"id": "short", "status": "completed", "usage": {"generations": 1},
                              "last_response": {"images": [b64(png(17))]}})
    def reopen():
        return load_backend("pixellab", tmp_path, route=INTERPOLATE, transport=httpx.MockTransport(handler), api_key="test")
    ledger = ledger_for(tmp_path, plan)
    compiled = reopen().compile_request(request(plan))
    assert reopen().submit(compiled, ledger, authorized=True).state == "submitted"
    failed = reopen().refresh(compiled, ExperimentLedger(tmp_path / "ledger.db"))
    assert failed.state == "failed" and failed.failure_evidence.cost_usd == 0.125
    partial, manifest = failed.failure_evidence.files
    assert partial.read_bytes(tmp_path) == png(17)
    assert json.loads(manifest.read_bytes(tmp_path))["issues"] == ["unexpected_intermediate_count"]
    with pytest.raises(ValueError, match="completed"):
        assemble_interpolation(tmp_path, ledger, ("trial",))


@pytest.mark.parametrize(("later_quote", "expected"), [(0.2, 0.2), (0.3, None)])
def test_pending_quotes_are_not_double_counted_or_guessed(tmp_path, later_quote, expected):
    plan = make_plan(tmp_path)
    replies = [{"background_job_id": "usage"}, {"status": "processing", "usage": {"usd": 0.2}},
               {"status": "processing", "usage": {"usd": later_quote}}, {"status": "failed"}]
    backend = load_backend("pixellab", tmp_path, api_key="test",
                           transport=httpx.MockTransport(lambda r: httpx.Response(200, json=replies.pop(0))))
    compiled, ledger = backend.compile_request(request(plan)), ledger_for(tmp_path, plan)
    backend.submit(compiled, ledger, authorized=True)
    assert backend.refresh(compiled, ledger).state == backend.refresh(compiled, ledger).state == "submitted"
    failed = backend.refresh(compiled, ledger)
    assert failed.state == "failed" and failed.failure_evidence.cost_usd == expected


def test_final_generation_units_supersede_pending_zero_dollar_quote(tmp_path):
    plan = make_plan(tmp_path)
    replies = [{"background_job_id": "generation-billed"},
               {"status": "processing", "usage": {"type": "usd", "usd": 0.0}},
               {"status": "completed", "usage": {"type": "generations", "generations": 10.0},
                "last_response": {"images": [b64(png(1)), b64(png(2))]}}]
    backend = load_backend("pixellab", tmp_path, route=INTERPOLATE, api_key="offline",
                           transport=httpx.MockTransport(lambda r: httpx.Response(200, json=replies.pop(0))))
    compiled, ledger = backend.compile_request(request(plan)), ledger_for(tmp_path, plan)
    assert backend.submit(compiled, ledger, authorized=True).state == "submitted"
    assert backend.refresh(compiled, ledger).state == "submitted"
    assert backend.refresh(compiled, ledger).state == "completed"
    assert ledger.result("trial").cost_usd is None


@pytest.mark.parametrize("reply", [
    {"data": [{"b64_json": "data:image/jpeg;base64," + b64(png(1))}]},
    {"data": [{"b64_json": b64(b"not a raster")}]},
    {"request_id": "original", "data": [{"url": "https://cdn.example.test/x", "b64_json": "bad"}]},
])
def test_invalid_media_is_a_failed_original_response(tmp_path, reply):
    plan, calls = make_plan(tmp_path), []
    def handler(r):
        calls.append(r.method)
        return httpx.Response(200, json={**reply, "cost_usd": 0.05})
    backend = load_backend("tokenhub_image", tmp_path, api_key="test", transport=httpx.MockTransport(handler))
    compiled, ledger = backend.compile_request(request(plan)), ledger_for(tmp_path, plan)
    assert backend.submit(compiled, ledger, authorized=True).state == "submitted"
    receipt = backend.refresh(compiled, ledger)
    assert receipt.state == "failed" and receipt.failure_evidence.cost_usd == 0.05 and calls == ["POST"]
    assert ledger.result("trial") is None


def test_handle_height_affects_only_coupled_visual_condition(tmp_path):
    high, low = make_plan(tmp_path, handle_y=4), make_plan(tmp_path, handle_y=21)
    backend = load_backend("tokenhub_image", tmp_path, frame_index=3)
    for arm in ("isolated", "text_only", "coupled_dual_track"):
        a, b = [conditions(backend.compile_request(request(p, arm=arm))) for p in (high, low)]
        if arm == "coupled_dual_track":
            assert a["prop_target"].applied in a["prompt"].applied
            assert b["prop_target"].applied in b["prompt"].applied
            assert a["prop_target"].applied != b["prop_target"].applied
        else:
            assert a == b


@pytest.fixture
def clip_bytes(tmp_path):
    # Real local lossless clip with a deliberate hold, native odd rectangle and noninteger fps.
    colours = [(7, 17, 23, 111), (7, 17, 23, 111), (91, 31, 22, 255)]
    pixels = b"".join(bytes(colour) * (7 * 5) for colour in colours)
    clip = tmp_path / "sample.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe", "-f", "rawvideo",
                    "-pixel_format", "rgba", "-video_size", "7x5", "-framerate", "24000/1001", "-i", "pipe:0",
                    "-c:v", "ffv1", "-threads", "1", "-pix_fmt", "bgra", str(clip)], input=pixels, check=True,
                   capture_output=True, timeout=30)
    return clip.read_bytes(), colours


def test_local_ffmpeg_preserves_frames_pixels_alpha_rate_and_pts(tmp_path, clip_bytes):
    data, colours = clip_bytes
    source = file_ref(tmp_path, "original.mkv", data)
    result = extract_video_frames(tmp_path, source)
    assert (result.width, result.height) == (7, 5)
    assert result.fps == pytest.approx(24000/1001)
    assert result.pts_seconds == pytest.approx((0, 1001/24000, 2002/24000), abs=.001)
    for frame, colour in zip(result.frames, colours, strict=True):
        with Image.open(BytesIO(frame.read_bytes(tmp_path))) as image:
            assert image.size == (7, 5) and image.tobytes() == bytes(colour) * 35
    assert result.frames[0] == result.frames[1]  # the repeated reference still occupies two time slots
    assert extract_video_frames(tmp_path, source) == result
    with pytest.raises(ValueError, match="budget"):
        extract_video_frames(tmp_path, source, max_frames=2)
    with pytest.raises(ValueError, match="self-contained"):
        extract_video_frames(tmp_path, file_ref(tmp_path, "playlist", b"#EXTM3U\nhttps://remote.invalid/media"))
    (tmp_path / source.path).write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        extract_video_frames(tmp_path, source)


def test_extract_keeps_variable_presentation_intervals(tmp_path):
    output = tmp_path / "vfr.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe", "-f", "rawvideo",
                    "-pixel_format", "rgba", "-video_size", "3x2", "-framerate", "10", "-i", "pipe:0",
                    "-vf", "setpts='if(eq(N,2),4,N)'", "-fps_mode", "vfr", "-c:v", "ffv1",
                    "-threads", "1", str(output)], input=bytes((42, 25, 19, 255))*18, capture_output=True,
                   timeout=30, check=True)
    observed = extract_video_frames(tmp_path, FileRef.capture(tmp_path, output))
    assert len(observed.frames) == 3 and observed.pts_seconds == pytest.approx((0, 0.1, 0.4), abs=.001)


def test_extract_mp4_with_trailing_index(tmp_path):
    output = tmp_path / "sample.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe", "-f", "rawvideo",
                    "-pixel_format", "rgba", "-video_size", "8x6", "-framerate", "5", "-i", "pipe:0",
                    "-c:v", "mpeg4", "-pix_fmt", "yuv420p", "-threads", "1", str(output)],
                   input=bytes((12, 23, 43, 255))*144, capture_output=True, timeout=30, check=True)
    data = output.read_bytes()
    assert data.find(b"mdat") < data.find(b"moov")
    result = extract_video_frames(tmp_path, FileRef.capture(tmp_path, output))
    assert (result.width, result.height, result.fps, len(result.frames)) == (8, 6, 5, 3)
    assert result.pts_seconds == pytest.approx((0, 0.2, 0.4))


def test_video_mock_poll_and_download_report_actual_media_and_resume_offline(tmp_path, clip_bytes, monkeypatch):
    data, _ = clip_bytes
    plan, calls = make_plan(tmp_path), []
    def handler(r):
        calls.append((r.method, r.url.host))
        if r.method == "POST":
            body = json.loads(r.content)
            assert r.url.host == "coip-video.invalid" and body["frames"] == 4 and body["fps"] == 11.5
            assert body["last_frame"].endswith(b64(png(94)))
            return httpx.Response(202, json={"job_id": "v-1"})
        if r.url.host == "media.example.test":
            assert "authorization" not in r.headers
            return httpx.Response(200, content=data)
        if len(calls) == 2:
            return httpx.Response(200, json={"job_id": "v-1", "status": "pending"})
        return httpx.Response(200, json={"job_id": "v-1", "status": "succeeded", "url": "https://media.example.test/c",
                                        "cost_usd": 0.4})
    backend = load_backend("tokenhub_video", tmp_path, transport=httpx.MockTransport(handler),
                           download_hosts=("media.example.test",))
    compiled, ledger = backend.compile_request(request(plan)), ledger_for(tmp_path, plan)
    assert backend.submit(compiled, ledger, authorized=True).state == "submitted"
    assert backend.refresh(compiled, ledger).state == "submitted"
    def unavailable(*args):
        raise RuntimeError("decoder missing")
    with monkeypatch.context() as m:
        m.setattr("sprite_pipeline.coip.backends.tokenhub_video.extract_video_frames", unavailable)
        with pytest.raises(RuntimeError, match="decoder missing"):
            backend.refresh(compiled, ledger)
    offline_backend = load_backend("tokenhub_video", tmp_path)
    assert offline_backend.submit(compiled, ledger).state == "submitted"
    assert offline_backend.refresh(compiled, ledger).state == "completed"
    result = ledger.result("trial")
    assert (result.width, result.height, result.effective_indices, result.cost_usd) == (7, 5, (0, 1, 2), 0.4)
    assert result.fps == pytest.approx(24000/1001)
    meta = VideoFrames.model_validate_json(backend.video_manifest(compiled).read_bytes(tmp_path))
    assert meta.frames == result.raw_frames and meta.source.read_bytes(tmp_path) == data
    assert len(calls) == 4 and [r[0] for r in calls].count("POST") == 1


def test_bad_video_retains_original_as_failure_evidence(tmp_path):
    plan = make_plan(tmp_path)
    def handler(r):
        if r.method == "POST":
            return httpx.Response(202, json={"job_id": "v-2"})
        return httpx.Response(200, json={"job_id": "v-2", "status": "succeeded", "video_b64": b64(b"not video"),
                                        "cost_usd": 0.25})
    backend = load_backend("tokenhub_video", tmp_path, transport=httpx.MockTransport(handler))
    compiled, ledger = backend.compile_request(request(plan)), ledger_for(tmp_path, plan)
    backend.submit(compiled, ledger, authorized=True)
    receipt = backend.refresh(compiled, ledger)
    assert receipt.state == "failed" and receipt.failure_evidence.cost_usd == 0.25
    assert receipt.failure_evidence.files[0].read_bytes(tmp_path) == b"not video"


# Track F uses the same socket/DNS guard above and the actual M0 ledger for every operation.


def vidu_backend(root, handler, **options):
    return load_backend("tokenhub_video", root, model=video.VIDU, api_key="offline-vidu-key",
                        transport=httpx.MockTransport(handler), **options)


@pytest.mark.parametrize(("arm", "path", "count"), [
    ("isolated", "image-to-video", 1), ("coupled_dual_track", "start-end-to-video", 2),
])
def test_vidu_request_evidence_and_native_routes(tmp_path, arm, path, count):
    plan = make_plan(tmp_path)
    calls = []
    raw_reply = b'{ "data": {"task_id": 1729} }\n'
    def serve(req):
        calls.append(req)
        assert str(req.url) == "https://tokenhub.tencentmaas.com/v1/wand/vidu/" + path
        assert req.headers["Authorization"] == "Bearer offline-vidu-key"
        return httpx.Response(202, content=raw_reply)

    backend = vidu_backend(tmp_path, serve)
    compiled = backend.compile_request(request(plan, arm=arm))
    ledger = ledger_for(tmp_path, plan)
    with pytest.raises(PermissionError):
        backend.submit(compiled, ledger)
    assert ledger.history("trial") == ()
    assert backend.submit(compiled, ledger, authorized=True).job_id == "1729"
    assert backend.submit(compiled, ledger, authorized=True).state == "submitted"
    req, = calls
    wire = json.loads(req.content)
    assert {k: v for k, v in wire.items() if k != "images"} == {
        "model": video.VIDU, "prompt": conditions(compiled)["prompt"].applied,
        "duration": 2, "resolution": "540p", "audio": False, "seed": 31}
    folder = tmp_path / "coip-vidu" / compiled.fingerprint()
    assert (folder / "wire/post/request.json").read_bytes() == req.content
    ref = FileRef.capture(tmp_path, folder / "wire/post/response.json")
    assert video.read_vidu_response(tmp_path, ref) == raw_reply
    matte = json.loads(conditions(compiled)["canvas"].applied)
    upload = json.loads((folder / "upload.json").read_bytes())
    expected = ["actor.png", "end.png"][:count]
    assert [f["path"] for f in upload["inputs"]] == expected
    assert matte["scale"] == upload["scale"] == 4 and matte["source_size"] == [128, 128]
    assert len(wire["images"]) == len(upload["opaque_pngs"]) == count
    assert len(backend.submission_proof(compiled).read_bytes(tmp_path)) > 0
    for uri, png_ref, original in zip(wire["images"], upload["opaque_pngs"], expected, strict=True):
        prefix, encoded = uri.split(",", 1)
        assert prefix == "data:image/png;base64"
        raw = base64.b64decode(encoded, validate=True)
        assert FileRef.model_validate(png_ref).read_bytes(tmp_path) == raw
        with Image.open(BytesIO(raw)) as received, Image.open(tmp_path / original) as native:
            assert received.format == "PNG" and received.mode == "RGB" and received.size == (512, 512)
            assert received.getpixel((0, 0)) == tuple(upload["background"]) == tuple(bytes.fromhex(matte["background"][1:]))
            for sx, sy in ((8, 12), (11, 15)):
                assert received.getpixel((sx, sy)) == native.getpixel((2, 3))[:3]
    assert all(b"offline-vidu-key" not in f.read_bytes() for f in folder.rglob("*.json"))


@pytest.mark.parametrize("bad", [
    {"duration": 0}, {"duration": 17}, {"duration": 2.0}, {"duration": True}, {"resolution": "360p"},
    {"audio": 1}, {"span": (2, 2)}, {"span": (False, 2)}, {"key_tolerance": 256},
    {"min_short_side": 0}, {"max_in_flight": 0}, {"palette": "fixed"}, {"palette": ()},
])
def test_vidu_invalid_options_are_local(tmp_path, bad):
    with pytest.raises(ValueError):
        vidu_backend(tmp_path, lambda req: pytest.fail("unexpected HTTP"), **bad)


def test_vidu_cli_profile_and_absent_key_before_reservation(tmp_path):
    from sprite_pipeline.coip.cli import BackendConfig
    for seconds, resolution in ((1, "720p"), (16, "1080p")):
        config = BackendConfig(name="tokenhub_video", model=video.VIDU, duration=seconds,
                               audio=True, resolution=resolution, span=(0, 1), max_in_flight=2,
                               min_short_side=96, key_tolerance=12, palette="source")
        backend = config.load(tmp_path, ("cdn.test",))
        assert (backend.duration, backend.resolution, backend.audio, backend.span) == (seconds, resolution, True, (0, 1))
        assert (backend.min_short_side, backend.key_tolerance, backend.palette, backend.max_in_flight) == (96, 12, "source", 2)
        assert backend.download_hosts == ("cdn.test",)
    legacy = BackendConfig(name="offline_video").load(tmp_path, ())
    assert legacy.model is None and isinstance(legacy.transport, httpx.MockTransport)
    with pytest.raises(ValueError):
        BackendConfig(name="offline_video", model=video.VIDU).load(tmp_path, ())
    with pytest.raises(ValueError):
        BackendConfig(name="tokenhub_image", duration=3).load(tmp_path, ())
    plan = make_plan(tmp_path)
    ledger = ledger_for(tmp_path, plan)
    missing = load_backend("tokenhub_video", tmp_path, model=video.VIDU, api_key="",
                           transport=httpx.MockTransport(lambda req: pytest.fail("unexpected HTTP")))
    with pytest.raises(ValueError, match="credential"):
        missing.submit(missing.compile_request(request(plan)), ledger, authorized=True)
    assert ledger.history("trial") == ()


def test_vidu_structured_phase_binding_arm_and_track_isolation(tmp_path):
    from sprite_pipeline.coip.cli import BackendConfig
    from sprite_pipeline.coip.prompt_compiler import MotionProgram, PhaseMotion, Primitive, phase_cue
    plan = make_plan(tmp_path, keys=False)
    hold = Primitive(kind="in_place")
    shift = Primitive(kind="translate", start=(4, 9), end=(15, 9))
    program = MotionProgram.bind(plan, (
        PhaseMotion(phase_id="reach", actor=shift, prop=hold, actor_part="effector"),
        PhaseMotion(phase_id="hold", actor=hold, prop=shift, actor_part="body"),
    ))
    saved = file_ref(tmp_path, "program.json", program.canonical_json().encode())
    cfg = BackendConfig(name="tokenhub_video", model=video.VIDU, motion_program=saved, span=(0, 1))
    assert cfg.load(tmp_path, ()).motion_program == program
    with pytest.raises(ValueError, match="crosses a phase"):
        vidu_backend(tmp_path, lambda r: None, motion_program=program).compile_request(request(plan))
    ledger = ledger_for(tmp_path, plan)
    for role in ("actor", "prop"):
        payloads = []
        def serve(r):
            payloads.append(json.loads(r.content))
            return httpx.Response(200, json={"task_id": "g3-" + role})
        backend = vidu_backend(tmp_path, serve, motion_program=program, span=(0, 1), duration=3,
                               resolution="720p", audio=True)
        req = request(plan, key="one-" + role, track=role)
        compiled = backend.compile_request(req)
        assert backend.submit(compiled, ledger, authorized=True).state == "submitted"
        wire, = payloads
        assert wire["duration"] == 3 and wire["audio"] and wire["resolution"] == "720p"
        assert wire["prompt"] == phase_cue(req, program, 0, 1).text == conditions(compiled)["prompt"].applied
        assert ("actor" in wire["prompt"]) == (role == "actor")
        assert ("object" in wire["prompt"]) == (role == "prop")
        assert "maintain contact" not in wire["prompt"].lower() and len(wire["images"]) == 1
        restricted = request(plan, arm="isolated", track=role)
        assert conditions(backend.compile_request(restricted))["prompt"].applied == restricted.prompt


@pytest.mark.parametrize(("reply", "state"), [
    (429, "failed"), (401, "failed"), (500, "unknown"), ("disconnect", "unknown"),
    ("invalid", "unknown"), ("missing-task-id", "unknown"),
])
def test_vidu_no_duplicate_paid_post_on_failure_or_ambiguity(tmp_path, reply, state):
    calls = []
    def serve(req):
        calls.append(req.method)
        if reply == "disconnect":
            raise httpx.ReadTimeout("simulated drop", request=req)
        if reply == "invalid":
            return httpx.Response(200, content=b"broken original response")
        if reply == "missing-task-id":
            return httpx.Response(200, json={"request_id": "not-a-job"})
        return httpx.Response(reply, json={"message": "declined or ambiguous"})

    plan = make_plan(tmp_path)
    backend = vidu_backend(tmp_path, serve)
    compiled = backend.compile_request(request(plan))
    ledger = ledger_for(tmp_path, plan)
    assert backend.submit(compiled, ledger, authorized=True).state == state
    reopened = vidu_backend(tmp_path, serve)
    assert reopened.submit(compiled, ledger, authorized=True).state == state
    assert reopened.refresh(compiled, ledger).state == state
    assert calls == ["POST"]
    rec = FileRef.capture(tmp_path, tmp_path/"coip-vidu"/compiled.fingerprint()/"wire/post/response.json")
    metadata = json.loads(rec.read_bytes(tmp_path))
    assert metadata["complete"] == (reply != "disconnect")
    raw = video.read_vidu_response(tmp_path, rec)
    assert hashlib.sha256(raw).hexdigest() == metadata["body_sha256"]
    with pytest.raises((ValueError, KeyError)):
        reopened.submission_proof(compiled)


def test_vidu_original_ack_recovers_after_crash_and_capacity_resumes(tmp_path, monkeypatch):
    calls = []
    def serve(req):
        calls.append(req.method)
        if req.method == "POST":
            return httpx.Response(202, json={"data": {"task_id": "original-" + str(calls.count("POST"))}})
        assert req.url.path.endswith("/tasks/original-1")
        return httpx.Response(200, json={"data": {"state": "failed", "cost_usd": 0.015}})
    plan = make_plan(tmp_path)
    ledger = ledger_for(tmp_path, plan)
    backend = vidu_backend(tmp_path, serve, max_in_flight=1)
    first = backend.compile_request(request(plan))
    second = backend.compile_request(request(plan, key="second"))
    def interrupted(*unused):
        raise RuntimeError("interruption before local acknowledgement")
    monkeypatch.setattr(backend, "_accept", interrupted)
    assert backend.submit(first, ledger, authorized=True).state == "unknown"
    reopened = vidu_backend(tmp_path, serve, max_in_flight=1)
    assert reopened.submit(first, ledger, authorized=True).state == "unknown"
    with pytest.raises(SubmissionDeferred):
        reopened.submit(second, ledger, authorized=True)
    assert ledger.history("second") == () and calls == ["POST"]
    ledger.reconcile("trial", reopened.submission_proof(first), tmp_path)
    result = reopened.refresh(first, ledger)
    assert result.state == "failed" and result.failure_evidence.cost_usd == 0.015
    assert json.loads(video.read_vidu_response(tmp_path, result.failure_evidence.files[0]))["data"]["state"] == "failed"
    assert reopened.submit(second, ledger, authorized=True).job_id == "original-2"
    assert calls == ["POST", "GET", "POST"]


@pytest.mark.parametrize("malformed", [
    {"task_id": "wrong", "state": "running"}, {"state": "not-documented"}, {"data": None},
])
def test_vidu_malformed_poll_leaves_original_job_recoverable(tmp_path, malformed):
    calls = []
    def serve(req):
        calls.append(req.method)
        if req.method == "POST":
            return httpx.Response(200, json={"task_id": "v-task"})
        return httpx.Response(200, json=malformed if len(calls) == 2 else {"state": "failed"})
    plan = make_plan(tmp_path)
    ledger = ledger_for(tmp_path, plan)
    backend = vidu_backend(tmp_path, serve)
    compiled = backend.compile_request(request(plan))
    backend.submit(compiled, ledger, authorized=True)
    with pytest.raises((LedgerConflict, ValueError)):
        backend.refresh(compiled, ledger)
    assert ledger.history("trial")[-1].state == "submitted"
    assert backend.refresh(compiled, ledger).state == "failed" and calls == ["POST", "GET", "GET"]


def png_bytes(image):
    out = BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


@pytest.fixture
def compressed_sprite(tmp_path):
    from PIL import ImageDraw
    plan = make_plan(tmp_path, side=32, length=7)
    source = []
    for x in (7, 8, 9, 10):
        im = Image.new("RGBA", (32, 32))
        draw = ImageDraw.Draw(im)
        draw.rectangle((x, 7, x+11, 23), fill=(255, 137, 37, 255))
        draw.rectangle((x+4, 11, x+7, 16), fill=(138, 61, 27, 255))
        source.append(im)
    spec = plan.model_dump(mode="json")
    for (key, idx, filename) in (("first", 0, "new-start.png"), ("last", -1, "new-end.png")):
        ref = file_ref(tmp_path, filename, png_bytes(source[idx])).model_dump()
        if key == "first":
            spec["spec"]["actor_image"] = ref
        else:
            spec["choreography"]["keyframe_specs"][-1]["actor_image"] = ref
    plan = InteractionEventPlan.model_validate(spec)
    matte = video.sprite_matte((source[0], source[-1]), min_short_side=128)
    shifted = tuple(c+5 if c < 128 else c-5 for c in matte.background)
    rgb_bytes = []
    for native in source:
        # Inject a small capture bias on the exterior; H.264 then adds real YUV420 edge artefacts.
        upload = video.opaque_anchor(native, matte)
        upload.paste(shifted, mask=native.getchannel("A").resize(upload.size, Image.Resampling.NEAREST).point(lambda a: 255-a))
        rgb_bytes.append(upload.tobytes())
    path = tmp_path / "lossy.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe", "-f", "rawvideo",
                    "-pixel_format", "rgb24", "-video_size", "128x128", "-framerate", "4", "-i", "pipe:0",
                    "-c:v", "libx264", "-crf", "23", "-pix_fmt", "yuv420p", "-threads", "1", str(path)],
                   input=b"".join(rgb_bytes), capture_output=True, check=True, timeout=30)
    return plan, path.read_bytes(), source, matte


@pytest.mark.parametrize(("enveloped", "final_state", "url_field"), [
    (False, "success", "video_url"), (True, "succeeded", "creations"),
])
def test_vidu_true_mp4_timestamps_palette_masks_and_credential_free_recovery(
        tmp_path, compressed_sprite, monkeypatch, enveloped, final_state, url_field):
    plan, mp4, source, matte = compressed_sprite
    sequence = iter(("created", "queueing", "queued", "processing", "running", final_state))
    calls = []
    locator = "https://media.example.test/clip?signature=fixture-signed-secret"
    def serve(req):
        calls.append((req.method, req.url.host))
        if req.url.host == "media.example.test":
            assert str(req.url) == locator
            assert "authorization" not in req.headers and "cookie" not in req.headers
            return httpx.Response(200, content=mp4)
        assert req.headers["authorization"] == "Bearer offline-vidu-key"
        if req.method == "POST":
            return httpx.Response(200, json={"task_id": "v30", "cost_usd": 0.125},
                                  headers={"set-cookie": "secret=unitcookie; Path=/"})
        assert str(req.url) == "https://tokenhub.tencentmaas.com/v1/wand/vidu/tasks/v30"
        state = next(sequence)
        reply = {"state" if enveloped else "status": state}
        if state == final_state:
            reply[url_field] = [{"url": locator}] if url_field == "creations" else locator
        return httpx.Response(200, json={"data": reply} if enveloped else reply,
                              headers={"set-cookie": "secret=unitcookie; Path=/"})

    opts = {"min_short_side": 128, "palette": "source"}
    backend = vidu_backend(tmp_path, serve, **opts)
    compiled = backend.compile_request(request(plan))
    ledger = ledger_for(tmp_path, plan)
    backend.submit(compiled, ledger, authorized=True)
    for _ in range(5):
        assert backend.refresh(compiled, ledger).state == "submitted"
    with pytest.raises(PermissionError, match="trusted hostname"):
        backend.refresh(compiled, ledger)
    assert "media.example.test" not in [h for m, h in calls]
    trusted = vidu_backend(tmp_path, serve, download_hosts=("media.example.test",), **opts)
    assert trusted.variant == backend.variant
    with monkeypatch.context() as m:
        def interrupt(*args, **kwargs):
            raise RuntimeError("decoder offline")
        m.setattr(video, "extract_video_frames", interrupt)
        with pytest.raises(RuntimeError, match="decoder offline"):
            trusted.refresh(compiled, ledger)
    assert len(calls) == 8
    # Disk-only recovery: neither a key nor a usable transport is available.
    reopened = load_backend("tokenhub_video", tmp_path, model=video.VIDU, api_key="", **opts,
                            transport=httpx.MockTransport(lambda req: pytest.fail("unexpected resubmission or GET")))
    assert reopened.submit(compiled, ledger, authorized=True).state == "submitted"
    assert reopened.refresh(compiled, ledger).state == "completed"
    assert reopened.refresh(compiled, ledger).state == "completed"
    result = ledger.result("trial")
    native_ref = reopened.video_manifest(compiled)
    native = video.VideoFrames.model_validate_json(native_ref.read_bytes(tmp_path))
    assert native.frames == result.raw_frames and native.source.read_bytes(tmp_path) == mp4
    assert (native.width, native.height, native.fps, result.cost_usd) == (128, 128, 4, 0.125)
    assert result.effective_indices == (0, 1, 2, 3) and native.pts_seconds == (0, .25, .5, .75)
    sprite_ref = reopened.sprite_manifest(compiled)
    derived = video.SpriteVideo.model_validate_json(sprite_ref.read_bytes(tmp_path))
    assert (derived.native_manifest, derived.width, derived.height, derived.fps) == (native_ref, 32, 32, plan.spec.fps)
    assert derived.span == (0, 7) and derived.source_indices == (0, 0, 1, 1, 2, 2, 3)
    assert derived.background == matte.background and derived.key_tolerance == matte.tolerance
    with Image.open(BytesIO(native.frames[0].read_bytes(tmp_path))) as decoded:
        assert decoded.getpixel((0, 0))[:3] != matte.background and decoded.getextrema()[3] == (255, 255)
    for idx, frame in zip(derived.source_indices, derived.frames, strict=True):
        with Image.open(BytesIO(frame.read_bytes(tmp_path))) as im:
            assert im.size == source[idx].size
            assert im.getchannel("A").tobytes() == source[idx].getchannel("A").tobytes()
            assert {rgba[:3] for _,rgba in im.getcolors() if rgba[3]} <= set(matte.source_palette)
    native_hashes = tuple(frame.sha256 for frame in native.frames)
    empty = file_ref(tmp_path, "sam.png", png_bytes(Image.new("L", (128,128), 0)))
    copy_ref = reopened.sprite_copy(compiled, foreground_masks=(None, empty, None, None))
    copy = video.SpriteVideo.model_validate_json(copy_ref.read_bytes(tmp_path))
    with Image.open(BytesIO(copy.frames[2].read_bytes(tmp_path))) as im:
        assert not im.getchannel("A").getbbox()
    assert copy.frames[:2] == derived.frames[:2] and copy.frames[-3:] == derived.frames[-3:]
    assert copy_ref != sprite_ref and reopened.sprite_manifest(compiled) == sprite_ref
    assert reopened.video_manifest(compiled) == native_ref
    assert tuple(hashlib.sha256(ref.read_bytes(tmp_path)).hexdigest() for ref in native.frames) == native_hashes
    with pytest.raises(ValueError, match="one mask slot"):
        reopened.sprite_copy(compiled, foreground_masks=(None,))
    bad = file_ref(tmp_path, "gray.png", png_bytes(Image.new("L", (128,128), 100)))
    # Even the evidence for a native slot not selected for playback is verified.
    with pytest.raises(ValueError, match="not binary"):
        video.pixelize_video(tmp_path, native_ref, grid=(32,32), span=(0,1), fps=12, background=matte.background,
                            key_tolerance=30, foreground_masks=(None, None, None, bad))
    wrong_grid = file_ref(tmp_path, "small.png", png_bytes(Image.new("1", (32,32), 1)))
    with pytest.raises(ValueError, match="native-sized binary region mask"):
        reopened.sprite_copy(compiled, foreground_masks=(None, wrong_grid, None, None))
    for f in tmp_path.rglob("*.json"):
        assert all(secret not in f.read_bytes() for secret in (b"offline-vidu-key", b"fixture-signed-secret", b"unitcookie"))


def test_vidu_signed_locator_renewal_and_no_redirect(tmp_path):
    plan = make_plan(tmp_path)
    calls = []
    seen = []
    def serve(req):
        calls.append((req.method, req.url.host))
        if req.method == "POST":
            return httpx.Response(200, json={"task_id":"original"})
        if req.url.host == "tokenhub.tencentmaas.com":
            assert req.url.path.endswith("/tasks/original")
            return httpx.Response(200, json={"state":"success", "video_url":
                "https://media.test/signed?token=" + str(len(seen))})
        assert req.url.host == "media.test" and "authorization" not in req.headers
        seen.append(str(req.url))
        if len(seen) == 1:
            return httpx.Response(302, headers={"location":"https://redirect.invalid/private"})
        if len(seen) == 2:
            return httpx.Response(403)
        return httpx.Response(200, content=b"original invalid video")
    backend = vidu_backend(tmp_path, serve, download_hosts=("media.test",))
    ledger = ledger_for(tmp_path, plan)
    compiled = backend.compile_request(request(plan))
    backend.submit(compiled, ledger, authorized=True)
    for code in (302, 403):
        with pytest.raises(ValueError, match=str(code)):
            backend.refresh(compiled, ledger)
        assert ledger.history("trial")[-1].state == "submitted"
    outcome = backend.refresh(compiled, ledger)
    assert outcome.state == "failed"
    assert outcome.failure_evidence.files[0].read_bytes(tmp_path) == b"original invalid video"
    assert seen == ["https://media.test/signed?token=" + str(i) for i in range(3)]
    assert sum(m == "POST" for m,h in calls) == 1 and len(calls) == 7


@pytest.mark.parametrize(("locator", "untrusted"), [
    ("https://media.test.evil.invalid/a", True), ("https://sub.media.test/a", True),
    ("http://media.test/a", False), ("https://user:password@media.test/a", False),
    ("https://media.test:8765/a", False), (None, False),
])
def test_vidu_rejects_unsafe_download_before_any_media_get(tmp_path, locator, untrusted):
    calls = []
    def serve(req):
        assert req.url.host == "tokenhub.tencentmaas.com"
        calls.append(req.method)
        return httpx.Response(200, json={"task_id": "v"} if req.method == "POST" else
                              {"state": "succeeded", "video_url": locator})
    backend = vidu_backend(tmp_path, serve, download_hosts=("media.test",))
    plan = make_plan(tmp_path)
    compiled, ledger = backend.compile_request(request(plan)), ledger_for(tmp_path, plan)
    backend.submit(compiled, ledger, authorized=True)
    if untrusted:
        with pytest.raises(PermissionError, match="trusted hostname"):
            backend.refresh(compiled, ledger)
        assert ledger.history("trial")[-1].state == "submitted"
    else:
        assert backend.refresh(compiled, ledger).state == "failed"
    assert calls == ["POST", "GET"]


def test_vidu_matte_combines_visible_palettes_and_nearest_integer_grid():
    from itertools import product
    from math import dist
    from pixel_prop.quantize import oklab
    a = Image.new("RGBA", (32, 24), (55, 66, 77, 0))
    a.putpixel((6, 4), (240, 100, 40, 255))
    a.putpixel((15, 12), (110, 65, 11, 128))
    first = video.sprite_matte((a,))
    b = a.copy()
    b.putpixel((2, 3), (*first.background, 255))
    combined = video.sprite_matte((a, b))
    assert first.background != combined.background and combined.scale == 22
    assert set(combined.source_palette) == {(240, 100, 40), (110, 65, 11), first.background}
    assert combined == video.sprite_matte((b, a))
    def separation(c):
        return min(dist(oklab(c), oklab(v)) for v in combined.source_palette)
    assert separation(combined.background) >= max(separation(c) for c in product(range(0,256,51), repeat=3))
    upload = video.opaque_anchor(a, combined)
    assert upload.mode == "RGB" and upload.size == (704, 528)
    assert upload.getpixel((6*22+21, 4*22+20)) == (240, 100, 40)
    assert (55, 66, 77) not in {c for _,c in upload.getcolors()}
    assert 0 < combined.tolerance <= min(max(abs(a-b) for a,b in zip(combined.background, swatch)) //
                                         2 for swatch in combined.source_palette)
    with pytest.raises(ValueError, match="same native canvas"):
        video.sprite_matte((a, Image.new("RGBA", (31, 24))))
    with pytest.raises(ValueError, match="no visible"):
        video.sprite_matte((Image.new("RGBA", (4, 4)),))


def test_vidu_exterior_flood_retains_interior_and_respects_diagonal_separation():
    from PIL import ImageDraw
    key = (31, 44, 79)
    frame = Image.new("RGB", (9, 9), (34, 41, 83))
    d = ImageDraw.Draw(frame)
    d.rectangle((2,2,6,6), outline=(201, 99, 12))
    frame.putpixel((2,2), key)  # Only a diagonal touches the inner island.
    mask = video.boundary_foreground(frame, key, 4)
    assert mask.getpixel((0,0)) == mask.getpixel((2,2)) == 0
    assert mask.getpixel((3,3)) == mask.getpixel((5,5)) == 255
    frame.putpixel((4,2), (31, 44, 78))
    assert video.boundary_foreground(frame, key, 4).getpixel((3,3)) == 0
    assert video.boundary_foreground(frame, key, 2).getpixel((0,0)) == 255


@pytest.mark.parametrize(("times", "length", "indices"), [
    ((7.0,), 3, (0,0,0)), ((2., 2.01, 2.05, 2.75, 3.), 3, (0,3,4)),
    ((0., 1.), 5, (0,0,0,1,1)), ((.2, .9), 1, (0,)),
])
def test_vidu_resamples_from_actual_pts(times, length, indices):
    assert video.resample_indices(times, length) == indices
    for invalid in ((), (0., 0.), (1., .9), (float("nan"),)):
        with pytest.raises(ValueError):
            video.resample_indices(invalid, length)


def test_vidu_partial_original_response_is_evidence_and_never_resubmitted(tmp_path):
    from sprite_pipeline.credential_store import CredentialStore
    prefix = b'{"task_'
    class InterruptedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield prefix
            raise httpx.ReadError("interrupted after first bytes")
    calls = []
    def serve(req):
        calls.append(req.method)
        return httpx.Response(200, stream=InterruptedStream(), headers={"X-Request-Id": "probe-123"})
    plan = make_plan(tmp_path)
    backend = vidu_backend(tmp_path, serve)
    compiled, ledger = backend.compile_request(request(plan)), ledger_for(tmp_path, plan)
    assert backend.submit(compiled, ledger, authorized=True).state == "unknown"
    assert backend.submit(compiled, ledger, authorized=True).state == "unknown" and calls == ["POST"]
    folder = tmp_path / "coip-vidu" / compiled.fingerprint() / "wire/post"
    receipt = FileRef.capture(tmp_path, folder / "response.json")
    assert video.read_vidu_response(tmp_path, receipt) == prefix
    meta = json.loads(receipt.read_bytes(tmp_path))
    assert meta["complete"] is False and meta["http"] == 200
    headers = CredentialStore(folder / "protected").get("response_headers")
    assert dict(json.loads(headers))["x-request-id"] == "probe-123"
    assert hashlib.sha256(headers.encode()).hexdigest() == meta["headers_sha256"]
    with pytest.raises(ValueError, match="no confirmed original"):
        backend.submission_proof(compiled)


def test_vidu_credential_precedence_is_shared_with_tokenhub_image(tmp_path, monkeypatch):
    from sprite_pipeline.credential_store import CredentialStore
    from sprite_pipeline.settings import HarnessSettings
    monkeypatch.setenv("SPRITE_PIPELINE_DATA_DIR", str(tmp_path / "private"))
    CredentialStore(HarnessSettings.load().config_dir).set("motion_hunyuan_api_key", "fake-store-key")
    auth = []
    def serve(req):
        auth.append(req.headers["authorization"])
        return httpx.Response(200, json={"task_id": "key-" + str(len(auth))})
    plan = make_plan(tmp_path)
    ledger = ledger_for(tmp_path, plan)
    for index, explicit in enumerate((None, None, "fake-explicit-key")):
        if index == 1:
            monkeypatch.setenv("TOKENHUB_API_KEY", "fake-env-key")
        backend = load_backend("tokenhub_video", tmp_path, model=video.VIDU, api_key=explicit,
                               transport=httpx.MockTransport(serve))
        compiled = backend.compile_request(request(plan, key="auth-" + str(index)))
        assert backend.submit(compiled, ledger, authorized=True).state == "submitted"
    assert auth == ["Bearer fake-store-key", "Bearer fake-env-key", "Bearer fake-explicit-key"]


def test_vidu_matte_can_choose_a_colour_outside_srgb_corners():
    from itertools import product
    corners = tuple(product((0, 255), repeat=3))
    im = Image.new("RGBA", (8, 1))
    im.putdata([(*rgb, 255) for rgb in corners])
    matte = video.sprite_matte((im,), min_short_side=1)
    assert matte.background not in corners and matte.background not in matte.source_palette


def test_vidu_mismatched_end_grid_stops_before_any_wire_or_reservation(tmp_path):
    plan = make_plan(tmp_path)
    data = plan.model_dump(mode="json")
    data["choreography"]["keyframe_specs"][-1]["actor_image"] = file_ref(tmp_path, "smaller.png", png(91, 32))
    plan = InteractionEventPlan.model_validate(data)
    ledger = ledger_for(tmp_path, plan)
    backend = vidu_backend(tmp_path, lambda r: pytest.fail("unexpected HTTP"))
    with pytest.raises(ValueError, match="same native canvas"):
        backend.compile_request(request(plan))
    assert ledger.history("trial") == ()


def test_vidu_and_historical_mock_keep_independent_provider_ids(tmp_path):
    plan = make_plan(tmp_path)
    ledger = ledger_for(tmp_path, plan)
    same_id = "123456"
    def legacy_reply(req):
        return httpx.Response(200, json={"job_id": same_id, "status": "failed"})
    def vidu_reply(req):
        return httpx.Response(200, json={"task_id": same_id, "state": "failed"})
    mock = load_backend("tokenhub_video", tmp_path, transport=httpx.MockTransport(legacy_reply))
    real_profile = vidu_backend(tmp_path, vidu_reply)
    previous = mock.compile_request(request(plan, key="archived-mock"))
    current = real_profile.compile_request(request(plan, key="new-vidu"))
    assert mock.submit(previous, ledger, authorized=True).job_id == same_id
    assert real_profile.submit(current, ledger, authorized=True).job_id == same_id
    assert real_profile.refresh(current, ledger).state == "failed"
    assert mock.refresh(previous, ledger).state == "failed"


def test_vidu_palette_lock_is_optional_for_local_copies(tmp_path, compressed_sprite):
    _, data, source, matte = compressed_sprite
    native = video.extract_video_frames(tmp_path, file_ref(tmp_path, "original.mp4", data))
    manifest = file_ref(tmp_path, "native.json", native.canonical_json().encode())
    options = dict(grid=source[0].size, span=(0, 1), fps=6, background=matte.background,
                   key_tolerance=matte.tolerance)
    unlocked = video.pixelize_video(tmp_path, manifest, **options)
    locked = video.pixelize_video(tmp_path, manifest, palette=("#104c87",), **options)
    with Image.open(BytesIO(unlocked.frames[0].read_bytes(tmp_path))) as raw, \
            Image.open(BytesIO(locked.frames[0].read_bytes(tmp_path))) as one:
        assert raw.getchannel("A").tobytes() == one.getchannel("A").tobytes()
        assert {c[:3] for _,c in one.getcolors() if c[3]} == {(16, 76, 135)}
        assert len({c[:3] for _,c in raw.getcolors(1024) if c[3]}) > 1
    assert unlocked.native_manifest == locked.native_manifest == manifest


# These fixtures start at the losslessly decoded PNG/PTS boundary. The H.264 test below
# also exercises that boundary through a real local encoder/decoder and a saved backend job.
def postprocess_clip(root, frames, references, pts=None):
    pts = tuple(float(i) for i in range(len(frames))) if pts is None else pts
    source = file_ref(root, "unit-native-source", b"unit fixture for presented PNGs")
    refs = [file_ref(root, f"native-{i}.png", png_bytes(im)) for i, im in enumerate(frames)]
    native = VideoFrames(source=source, width=frames[0].width, height=frames[0].height, fps=10.,
                         frames=refs, pts_seconds=pts)
    manifest = file_ref(root, "native.json", native.canonical_json().encode())
    anchors = tuple(file_ref(root, f"anchor-{i}.png", png_bytes(im)) for i, im in enumerate(references))
    return manifest, anchors


def sprite_shape(size=(24, 16), xy=(2, 5), color=(224, 114, 35)):
    from PIL import ImageDraw
    im = Image.new("RGBA", size)
    x, y = xy
    ImageDraw.Draw(im).rectangle((x, y, x+4, y+4), fill=(*color, 255))
    return im


def on_backdrop(sprite, rgb):
    base = Image.new("RGBA", sprite.size, (*rgb, 255))
    return Image.alpha_composite(base, sprite)


def test_vidu_adaptive_perimeter_uses_both_visible_palettes_and_four_connectivity(tmp_path):
    original, shifted = (10, 88, 224), (62, 104, 217)
    a = sprite_shape((24, 16), (8, 4))
    # Touch one side. The remaining perimeter, including the other three sides, still owns the key.
    a.paste((226, 80, 30, 255), (0, 0, 17, 1))
    b = a.copy()
    b.putpixel((12, 6), (122, 104, 217, 255))  # visible only in the second reference, gap = 60
    b.putpixel((20, 3), (*shifted, 0))
    frame = on_backdrop(a, shifted)
    frame.putpixel((10, 6), (*shifted, 255))  # an enclosed same-colour island
    native, anchors = postprocess_clip(tmp_path, [on_backdrop(a, original), frame], [a, b])
    args = dict(grid=a.size, span=(2, 4), fps=10., background=original, key_tolerance=40)
    old = video.pixelize_video(tmp_path, native, **args)
    new = video.pixelize_video(tmp_path, native, **args, reference_images=anchors,
                               postprocess=video.SpritePostprocess(adaptive_key=True))
    assert new.processing.reference_images == anchors
    obs = new.processing.frame_keys[1]
    assert (obs.status, obs.mask_source, obs.border_rgb, obs.palette_gap, obs.safe_tolerance) == (
        "separated", "border", shifted, 60, 30)
    assert .5 < obs.border_support < 1
    with Image.open(BytesIO(new.frames[1].read_bytes(tmp_path))) as im:
        assert im.getpixel((23,15))[3] == 0
        assert im.getpixel((10,6)) == (*shifted, 255)
        assert im.getpixel((3,0))[3] == 255
    with Image.open(BytesIO(old.frames[1].read_bytes(tmp_path))) as im:
        assert im.getpixel((23,15))[3] == 255
    assert old.processing is None and b'"processing"' not in old.canonical_json().encode()
    assert video.SpriteVideo.model_validate_json(new.canonical_json()) == new


@pytest.mark.parametrize("collision", [(0, 0, 0), (34, 182, 126)])
def test_vidu_low_separation_keeps_every_outline_pixel_and_recommends_a_mask(tmp_path, collision):
    from PIL import ImageDraw
    uploaded = (250, 32, 210)
    a = sprite_shape(color=(141, 88, 35))
    stroke = tuple(c+3 for c in collision)
    ImageDraw.Draw(a).rectangle((2,5,6,9), outline=(*stroke,255))
    frame = on_backdrop(a, collision)
    frame.putpixel((2,7), (*collision, 255))  # compressed outline indistinguishable from the exterior
    manifest, anchors = postprocess_clip(tmp_path, [on_backdrop(a,uploaded), frame], [a])
    args = dict(grid=a.size, span=(0,2), fps=4., background=uploaded, key_tolerance=32,
                reference_images=anchors, postprocess=video.SpritePostprocess(adaptive_key=True, despill=1, sampling="active"))
    saved = video.pixelize_video(tmp_path, manifest, **args)
    key = saved.processing.frame_keys[1]
    assert (key.status, key.mask_source, key.palette_gap, key.safe_tolerance) == ("low_separation", "original_alpha", 3, 1)
    assert saved.processing.selection == "foreground_unobservable" and saved.processing.native_span == (0,2)
    assert saved.processing.sam_recommended_indices == (1,)
    with Image.open(BytesIO(saved.frames[1].read_bytes(tmp_path))) as im:
        assert im.tobytes() == frame.tobytes()
    mask = file_ref(tmp_path, "ownership.png", png_bytes(a.getchannel("A")))
    fixed = video.pixelize_video(tmp_path, manifest, **args, foreground_masks=(None, mask))
    assert fixed.processing.sam_recommended_indices == ()
    assert fixed.processing.frame_keys[1].status == "low_separation" and fixed.processing.frame_keys[1].mask_source == "sam"
    with Image.open(BytesIO(fixed.frames[1].read_bytes(tmp_path))) as im:
        assert im.getpixel((2,7)) == (*collision,255) and im.getpixel((0,0))[3] == 0


def test_vidu_split_or_transparent_perimeter_does_not_guess_material_ownership(tmp_path):
    base = sprite_shape()
    opaque = Image.new("RGBA",base.size,(185,30,190,255))
    opaque.paste((15,110,205,255),(12,0,24,16))
    manifest, refs = postprocess_clip(tmp_path,[opaque,base],[base])
    derived = video.pixelize_video(tmp_path,manifest,grid=base.size,span=(0,2),fps=5.,background=(0,15,255),
                                  key_tolerance=30,reference_images=refs,postprocess=video.SpritePostprocess(adaptive_key=True))
    assert [k.status for k in derived.processing.frame_keys] == ["border_disagreement","transparent_border"]
    for ref, expected in zip(derived.frames,(opaque,base),strict=True):
        with Image.open(BytesIO(ref.read_bytes(tmp_path))) as im:
            assert im.tobytes() == expected.tobytes()


@pytest.mark.parametrize(("body","key"), [((180,60,20),(20,160,220)), ((20,160,220),(180,60,20))])
def test_vidu_despill_changes_only_a_witnessed_exterior_mix_before_palette_lock(tmp_path, body, key):
    from PIL import ImageDraw, ImageChops
    a = Image.new("RGBA",(15,15))
    ImageDraw.Draw(a).rectangle((2,2,12,12),fill=(*body,255))
    accent=(234,231,40,255)
    a.putpixel((2,6),accent)
    mixed=tuple((a+b)//2 for a,b in zip(body,key))
    frame=on_backdrop(a,key)
    for xy in ((7,2),(6,6),(8,6)): frame.putpixel(xy,(*mixed,255))
    # A SAM-declared internal hole must not create a new exterior for despilling.
    mask=a.getchannel("A")
    mask.putpixel((7,6),0)
    ownership=file_ref(tmp_path,"mask.png",png_bytes(mask))
    manifest, refs=postprocess_clip(tmp_path,[frame],[a])
    args=dict(grid=a.size,span=(0,1),fps=8.,background=key,key_tolerance=20,reference_images=refs,
              foreground_masks=(ownership,))
    def output(amount, **extra):
        v=video.pixelize_video(tmp_path,manifest,**args,postprocess=video.SpritePostprocess(adaptive_key=True,despill=amount),**extra)
        with Image.open(BytesIO(v.frames[0].read_bytes(tmp_path))) as im: return im.copy()
    plain, half, full = output(0),output(.5),output(1)
    assert plain.getpixel((7,2)) == (*mixed,255) and full.getpixel((7,2)) == (*body,255)
    assert half.getpixel((7,2))[:3] == tuple(round((x+y)/2) for x,y in zip(mixed,body))
    assert full.getpixel((2,6))==accent and full.getpixel((6,6))==(*mixed,255) and full.getpixel((8,6))==(*mixed,255)
    assert ImageChops.difference(plain.getchannel("A"),full.getchannel("A")).getbbox() is None
    assert {c[:3] for _,c in output(1,palette="source").getcolors() if c[3]} <= {body,accent[:3]}
    smaller=video.pixelize_video(tmp_path,manifest,**{**args,"grid":(5,5)},postprocess=video.SpritePostprocess(adaptive_key=True,despill=1))
    from sprite_pipeline.coip.pixelize import pixelize_frames
    with Image.open(BytesIO(smaller.frames[0].read_bytes(tmp_path))) as im:
        assert im.tobytes() == pixelize_frames((full,),(5,5))[0].tobytes()


def prepared_motion(tmp_path, positions, *, count=5, changing_colors=None, pts=None, **options):
    frames=[sprite_shape(xy=(x,5),color=changing_colors[i] if changing_colors else (222,119,30)) for i,x in enumerate(positions)]
    keys=((8,162,235),(65,26,201))
    opaque=[on_backdrop(f,keys[i%2]) for i,f in enumerate(frames)]
    manifest,refs=postprocess_clip(tmp_path,opaque,frames[:1],pts)
    result=video.pixelize_video(tmp_path,manifest,grid=frames[0].size,span=(9,9+count),fps=10.,
             background=keys[0],key_tolerance=28,reference_images=refs,
             postprocess=video.SpritePostprocess(sampling="active",**options))
    assert result.source_indices[0]==0 and result.span==(9,9+count)
    return result


def test_vidu_active_trims_leading_and_trailing_holds_without_losing_original_first_or_vfr(tmp_path):
    xs=[2]*5+[3,4,5,6,7]+[7]*7
    pts=(0.,.1,.25,.35,.45,.5,.56,.94,1.2,1.3,1.5,1.6,1.75,2.,2.15,2.2,2.8)
    result=prepared_motion(tmp_path,xs,pts=pts,adaptive_key=True)
    s=result.processing
    assert s.selection=="trimmed" and s.native_span==(4,10)
    assert result.source_indices==(0,6,7,8,9)
    assert result.source_indices[-1]==s.native_span[1]-1
    assert s.motion_from_previous[:5]==(None,0,0,0,0) and s.motion_from_previous[10:]==(0,)*7
    assert [k.border_rgb for k in s.frame_keys[::2]]==[(8,162,235)]*9
    old=VideoFrames.model_validate_json(result.native_manifest.read_bytes(tmp_path))
    assert old.pts_seconds==pts and len(old.frames)==len(xs)


@pytest.mark.parametrize(("xs","reason"), [
    ([2]*12,"static"), ([2,3,4,5,6,7,8,9],"no_stable_ends"), ([2],"static"),
])
def test_vidu_active_fallbacks_ignore_background_flicker_even_if_delivery_is_fixed(tmp_path,xs,reason):
    result=prepared_motion(tmp_path,xs)
    assert result.processing.selection==reason and result.processing.native_span==(0,len(xs))
    assert result.source_indices==video.resample_indices(range(len(xs)),5)


def test_vidu_active_retains_mid_event_hold_and_measures_color_only_motion(tmp_path):
    xs=[2,3,4]+[4]*6+[5,6]+[6]*4
    s=prepared_motion(tmp_path,xs,count=10,adaptive_key=True)
    assert s.processing.native_span==(0,11) and any(3<=i<=8 for i in s.source_indices)
    a,b=(214,60,24),(22,190,90)
    colors=[a]*4+[b]*5
    s=prepared_motion(tmp_path,[2]*len(colors),changing_colors=colors,adaptive_key=True)
    assert s.processing.selection=="trimmed" and s.processing.native_span==(3,5)


def test_vidu_new_processing_requires_verified_references_and_supports_single_delivery_slot(tmp_path):
    s=prepared_motion(tmp_path,[2]*4+[3,4,5]+[5]*4,count=1,adaptive_key=True)
    assert s.source_indices==(0,) and s.processing.native_span==(3,7)
    settings=dict(grid=(24,16),span=(0,2),fps=4.,background=(2,3,4),key_tolerance=20,
                  postprocess=video.SpritePostprocess(adaptive_key=True))
    with pytest.raises(ValueError,match="visible source"):
        video.pixelize_video(tmp_path,s.native_manifest,**settings)
    anchors=s.processing.reference_images
    (tmp_path/anchors[0].path).write_bytes(b"tampered")
    with pytest.raises(ValueError,match="changed"):
        video.pixelize_video(tmp_path,s.native_manifest,**settings,reference_images=anchors)
    for values in ({"despill":1.1},{"despill":-.1},{"motion_fraction":0},{"minimum_hold_steps":0},{"adaptive_key":1}):
        with pytest.raises(ValueError):video.SpritePostprocess(**values)



@pytest.mark.parametrize("size", [(1,1), (1,19), (31,1), (47,29)])
def test_vidu_native_scanline_ownership_matches_four_connected_reference(size):
    from random import Random
    from PIL import ImageDraw, ImageOps
    rng=Random(2026)
    for density in (0., .2, .5, .8, 1.):
        mask=Image.frombytes("L",size,bytes(255 if rng.random()<density else 0 for _ in range(size[0]*size[1])))
        expected=ImageOps.expand(mask,1,255)
        ImageDraw.floodfill(expected,(0,0),128)
        expected=expected.crop((1,1,size[0]+1,size[1]+1)).point([0]*128+[255]+[0]*127)
        assert video._exterior(mask).tobytes()==expected.tobytes()


def test_vidu_underresolved_gradual_motion_preserves_entire_timeline(tmp_path):
    # Every step is small, but the long, cumulative foreground change is real.
    colors=[(100+4*i,35,45) for i in range(16)]
    result=prepared_motion(tmp_path,[2]*16,changing_colors=colors,adaptive_key=True)
    assert result.processing.selection=="gradual_motion" and result.processing.native_span==(0,16)
    assert result.source_indices==video.resample_indices(range(16),5)


def test_vidu_compressed_mp4_local_derivations_do_not_change_or_resubmit_a_saved_job(tmp_path,compressed_sprite):
    plan,mp4,sources,matte=compressed_sprite
    calls=[]
    def serve(req):
        calls.append(req.method)
        if req.method=="POST":
            return httpx.Response(200,json={"task_id":"saved"})
        if req.url.host=="cdn.test":
            return httpx.Response(200,content=mp4)
        return httpx.Response(200,json={"state":"success","video_url":"https://cdn.test/result"})
    backend=vidu_backend(tmp_path,serve,download_hosts=("cdn.test",),min_short_side=128)
    comp,ledger=backend.compile_request(request(plan)),ledger_for(tmp_path,plan)
    backend.submit(comp,ledger,authorized=True)
    assert backend.refresh(comp,ledger).state=="completed"
    native=backend.video_manifest(comp)
    original=backend.sprite_manifest(comp)
    old=video.SpriteVideo.model_validate_json(original.read_bytes(tmp_path))
    assert old.canonical_json().encode()==original.read_bytes(tmp_path)
    reopened=load_backend("tokenhub_video",tmp_path,model=video.VIDU,min_short_side=128,api_key="",
                          transport=httpx.MockTransport(lambda r:pytest.fail("local reprocessing requested HTTP")))
    opt=video.SpritePostprocess(adaptive_key=True,despill=1.,sampling="active")
    ref=reopened.sprite_copy(comp,postprocess=opt,palette="source")
    assert ref!=original and ref==reopened.sprite_copy(comp,postprocess=opt,palette="source")
    got=video.SpriteVideo.model_validate_json(ref.read_bytes(tmp_path))
    assert set(got.palette)=={"#%02x%02x%02x"%c for c in matte.source_palette}
    assert len(got.processing.frame_keys)==4 and got.processing.selection=="no_stable_ends"
    assert got.native_manifest==native and len(got.frames)==7
    assert all(k.status=="separated" and k.safe_tolerance<=k.palette_gap//2 for k in got.processing.frame_keys)
    for i,frame in zip(got.source_indices,got.frames,strict=True):
        with Image.open(BytesIO(frame.read_bytes(tmp_path))) as im:
            assert im.getchannel("A").tobytes()==sources[i].getchannel("A").tobytes()
    assert reopened.sprite_manifest(comp)==original and reopened.video_manifest(comp)==native
    assert ledger.result("trial").raw_frames==VideoFrames.model_validate_json(native.read_bytes(tmp_path)).frames
    assert calls==["POST","GET","GET"]



def test_vidu_static_pose_with_background_tinted_rim_does_not_become_motion(tmp_path):
    from PIL import ImageDraw
    body = (200, 94, 36)
    keys = ((29, 166, 230), (65, 26, 201))
    anchor = sprite_shape(color=body)
    frames = []
    for i in range(9):
        key = keys[i%2]
        im = on_backdrop(anchor, key)
        mixed = tuple(round(.55*f + .45*b) for f,b in zip(body,key))
        ImageDraw.Draw(im).rectangle((2,5,6,9),outline=(*mixed,255))
        frames.append(im)
    manifest, refs = postprocess_clip(tmp_path,frames,[anchor])
    result = video.pixelize_video(tmp_path,manifest,grid=anchor.size,span=(0,5),fps=4.,
               background=keys[0],key_tolerance=20,reference_images=refs,
               postprocess=video.SpritePostprocess(adaptive_key=True,sampling="active"))
    assert result.processing.selection=="static" and result.processing.native_span==(0,len(frames))
    assert max(result.processing.motion_from_previous[1:])<=result.processing.options.motion_fraction
