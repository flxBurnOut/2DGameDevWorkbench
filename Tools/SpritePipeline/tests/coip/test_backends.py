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
from sprite_pipeline.coip.backends.pixellab import ANIMATE, INTERPOLATE, assemble_interpolation
from sprite_pipeline.coip.backends.tokenhub_video import VideoFrames, extract_video_frames
from sprite_pipeline.coip.contracts import FileRef, InteractionEventPlan
from sprite_pipeline.coip.ledger import ExperimentLedger, LedgerConflict, OriginalSubmission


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
