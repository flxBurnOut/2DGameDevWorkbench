"""Track D acceptance: in-memory TokenHub, real projected requests, SQLite receipts and local pixels."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
from io import BytesIO
import json
import socket
import sqlite3
import subprocess
from threading import Event

import httpx
from PIL import Image
import pytest

from sprite_pipeline.coip.backends import load_backend
from sprite_pipeline.coip.backends.pixellab import assemble_interpolation
from sprite_pipeline.coip.contracts import FileRef, InteractionEventPlan, InteractionEventSpec
from sprite_pipeline.coip.ledger import ExperimentLedger, LedgerConflict, OriginalSubmission, SubmissionDeferred
from sprite_pipeline.coip.planner import plan_event
from sprite_pipeline.coip.runner import ExperimentRunner, RunStep
from sprite_pipeline.coip.vlm import TokenHubVLM, VLMCallError
from sprite_pipeline.settings import HarnessSettings


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("a Track D test reached a real socket or DNS resolver")
    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    monkeypatch.setattr(socket.socket, "connect_ex", unexpected)
    monkeypatch.delenv("TOKENHUB_API_KEY", raising=False)
    monkeypatch.delenv("PIXELLAB_API_KEY", raising=False)


def raster(size, xy, color):
    im = Image.new("RGBA", size)
    im.putpixel(xy, (*color, 255))
    out = BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def save(root, name, data):
    path = root / name
    path.write_bytes(data)
    return FileRef.capture(root, path)


def spec_for(root, *, y=7, size=(37, 27), frames=9, kind="release"):
    w, h = size
    return InteractionEventSpec(event_id=f"event-{y}", prompt="Transfer pressure to the marked part.",
                                actor_image=save(root, "actor.png", raster(size, (4, 6), (190, 17, 11))),
                                prop_image=save(root, f"object-{y}.png", raster(size, (w-4, y), (16, 204, 21))),
                                stage_width=w, stage_height=h, fps=11.5, total_frames=frames, interaction_kind=kind)


def draft(spec, y=7):
    w, h, n = spec.stage_width, spec.stage_height, spec.total_frames
    contact = n // 3
    release = n-1 if spec.interaction_kind == "release" else None
    def phase(label, start, end, active, actor, prop):
        return dict(phase_id=label, label=label, start_frame=start, end_frame=end,
                    contact_active=active, actor_motion=actor, prop_motion=prop)
    phases = [phase("approach", 0, contact, False, "extend toward the mark", "remain still"),
              phase("press", contact, release or n, True, "maintain pressure", "yield at contact")]
    if release:
        phases.append(phase("release", release, n, False, "withdraw", "hold the final state"))
    return dict(stage=dict(width=w, height=h, actor_rect=[0, 0, w//2, h], prop_rect=[w//2, 0, w-w//2, h],
                           ground_y=h-1), actor_effector=dict(name="effector", xy=[4, 6], source="visible"),
                prop_target=dict(name="mark", xy=[w-4, y], source="visible"),
                prop_pivot=dict(name="pivot", xy=[w+2, y], source="inferred"), phases=phases,
                contact_frame=contact, release_frame=release,
                keyframe_specs=[dict(frame=contact, actor_xy=[w-4, y], prop_xy=[w-4, y])])


def chat_reply(data):
    return {"id": "offline-answer-1", "model": "model-snapshot-1", "usage": {"prompt_tokens": 321,
            "completion_tokens": 281, "usd": 0.02, "extra": "not-a-receipt-field"},
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(data)}}]}


def plan_and_ledger(root, spec):
    ledger = ExperimentLedger(root / "motion.db")
    client = TokenHubVLM(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=chat_reply(draft(spec)))))
    return plan_event(root, spec, client, ledger, request_id="plan-" + spec.event_id, authorized=True), ledger


def on_stage(root, plan):
    """Supply an actual merged start for generators whose merged arm requires one."""
    s = plan.spec
    with Image.open(BytesIO(s.prop_image.read_bytes(root))) as prop, Image.open(BytesIO(s.actor_image.read_bytes(root))) as actor:
        combined = Image.alpha_composite(prop.convert("RGBA"), actor.convert("RGBA"))
        out = BytesIO()
        combined.save(out, "PNG")
    ref = save(root, "merged-start.png", out.getvalue())
    data = plan.model_dump()
    data["choreography"]["keyframe_specs"] = [{"frame": 0, "merged_image": ref}, *data["choreography"]["keyframe_specs"]]
    return InteractionEventPlan.model_validate(data)


def states(rows):
    return {row.step_id: row.state for row in rows}


def grants(rows):
    return {row.approval_token for row in rows if row.state == "authorization_required"}


def test_pixellab_queue_resumes_only_never_sent_slots_and_reuses_frozen_receipts(tmp_path,monkeypatch):
    plan,ledger=plan_and_ledger(tmp_path,spec_for(tmp_path,size=(128,128),frames=8))
    jobs=[]
    finish=set()
    frames=[base64.b64encode(raster((128,128),(i+1,9),(100,90,80))).decode() for i in range(8)]
    def provider(request):
        if request.method=="POST":
            jobs.append(f"job-{len(jobs)}")
            return httpx.Response(200,json={"background_job_id":jobs[-1]})
        job=request.url.path.split("/")[-1]
        return httpx.Response(200,json={"id":job,"status":"completed" if job in finish else "processing",
                                        "last_response":{"images":frames}})
    def reopen():
        backend=load_backend("pixellab",tmp_path,api_key="mock",transport=httpx.MockTransport(provider))
        return ExperimentRunner(tmp_path,ExperimentLedger(ledger.file),plan,backend,trial_id="tier",
                                max_billable_calls_per_arm=5,
                                steps=[RunStep(f"s{i}","isolated" if i%2 else "text_only","actor" if i%2 else "prop")
                                       for i in range(10)])
    study=reopen()
    rows=study.advance(approvals=grants(study.preview()))
    assert [r.state for r in rows]==["submitted"]*8+["waiting_for_capacity"]*2
    assert len(jobs)==8 and not any(ledger.history(r.request_id) for r in rows[8:])
    assert sum(a.reserved_slots for a in study.usage().values())==8
    # Read-only polling when full, across a reopen. A freed slot alone cannot authorize a POST.
    finish.add(jobs[0])
    assert reopen().advance()[0].state=="completed" and len(jobs)==8
    rows=reopen().advance(approvals={rows[8].approval_token,rows[9].approval_token})
    assert [r.state for r in rows[8:]]==["submitted","waiting_for_capacity"] and len(jobs)==9
    finish.update(jobs)
    restart=reopen()
    rows=restart.advance(approvals={rows[9].approval_token})
    assert len(jobs)==10 and rows[-1].state=="submitted"
    # Once registered, even an updated compiler cannot change the original conditions during GET recovery.
    monkeypatch.setattr(type(restart._steps["s0"].backend),"compile_request",lambda *_:pytest.fail("recompiled sent job"))
    finish.update(jobs)
    assert all(r.state=="completed" for r in restart.advance()) and len(jobs)==10


def test_atomic_provider_capacity_counts_reserved_and_unknown_across_connections_and_routes(tmp_path):
    plan,ledger=plan_and_ledger(tmp_path,spec_for(tmp_path,size=(128,128),frames=8))
    started,finish=Event(),Event()
    sends=[]
    def service(request):
        sends.append(request.method)
        started.set()
        assert finish.wait(5)
        raise httpx.ReadTimeout("ambiguous",request=request)
    def adapter(span):
        return load_backend("pixellab",tmp_path,span=span,api_key="mock",max_in_flight=1,
                            transport=httpx.MockTransport(service))
    first,second=adapter((0,4)),adapter((0,8))
    def request(key,be):
        return be.compile_request(plan.for_track(request_id=key,arm="isolated",track="actor"))
    one,two=request("one",first),request("two",second)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending=pool.submit(first.submit,one,ledger,authorized=True)
        try:
            assert started.wait(5) and ledger.history("one")[-1].state=="reserved"
            with pytest.raises(SubmissionDeferred):
                second.submit(two,ExperimentLedger(ledger.file),authorized=True)
        finally:
            finish.set()
        assert pending.result().state=="unknown"
    assert first.submit(one,ledger,authorized=True).state=="unknown"
    with pytest.raises(SubmissionDeferred):
        second.submit(two,ledger,authorized=True)
    assert not ledger.history("two") and sends==["POST"]
    ledger.failed("one","provider_rejected")
    assert first.submit(one,ledger,authorized=True).state=="failed"
    with pytest.raises(PermissionError):
        second.submit(two,ledger)
    assert second.submit(two,ledger,authorized=True).state=="unknown" and sends==["POST","POST"]


@pytest.mark.parametrize("kind, phases", [("release", 3), ("sustain", 2)])
def test_plan_reads_both_actual_images_and_changes_with_target_height(tmp_path, kind, phases):
    ledger = ExperimentLedger(tmp_path / "motion.db")
    observed = []
    controls = []
    def handler(r):
        assert r.url == "https://tokenhub.tencentmaas.com/v1/chat/completions"
        body = json.loads(r.content)
        assert body["model"] == "kimi-k3.1-pro" and body["max_completion_tokens"] == 8000
        assert body["response_format"] == {"type": "json_object"} and not body["stream"]
        assert {"max_tokens", "reasoning_split", "reasoning_effort"}.isdisjoint(body)
        contents = body["messages"][1]["content"]
        assert [contents[i]["text"] for i in (1, 3)] == ["Actor reference", "Object reference"]
        images = [base64.b64decode(contents[i]["image_url"]["url"].split(",", 1)[1]) for i in (2, 4)]
        assert images == [spec.actor_image.read_bytes(tmp_path), spec.prop_image.read_bytes(tmp_path)]
        with Image.open(BytesIO(images[1])) as im:
            y = im.getbbox()[1]
        assert spec.prompt == json.loads(contents[0]["text"])["prompt"]
        assert b"actor.png" not in r.content and b"object-" not in r.content
        observed.append(y)
        reply = chat_reply(draft(spec, y))
        reply["choices"][0]["message"]["reasoning_content"] = "Intermediate reasoning, not a JSON answer."
        return httpx.Response(200, json=reply)
    vlm = TokenHubVLM(transport=httpx.MockTransport(handler))
    for handle in (5, 20):
        spec = spec_for(tmp_path, y=handle, kind=kind)
        key = f"plan-{handle}"
        plan = plan_event(tmp_path, spec, vlm, ledger, request_id=key, authorized=True)
        c = plan.choreography
        assert plan.spec == spec and (c.stage.width, c.stage.height, spec.fps) == (37, 27, 11.5)
        assert len(c.phases) == phases and (c.release_frame is None) == (kind == "sustain")
        assert c.prop_pivot.source == "inferred" and c.prop_target.source == "visible"
        assert c.keyframe_specs[0].actor_xy == c.prop_target.xy == (33, handle)
        assert ledger.plan(plan.fingerprint()) == plan
        assert plan_event(tmp_path, spec, vlm, ledger, request_id=key) == plan
        study = ExperimentRunner(tmp_path, ledger, plan, load_backend("fixture", tmp_path), trial_id=key, seed=17,
                                 steps=(RunStep("coupled", "coupled_dual_track", "actor"),
                                        RunStep("control", "isolated", "actor")))
        coupled, control = study.advance()
        frame = ledger.result(coupled.request_id).raw_frames[c.contact_frame]
        with Image.open(BytesIO(frame.read_bytes(tmp_path))) as im:
            assert im.getbbox() == (33, handle, 34, handle+1)
        controls.append([ref.sha256 for ref in ledger.result(control.request_id).raw_frames])
        receipt = vlm.receipt(tmp_path, key)
        assert receipt.model == "kimi-k3.1-pro"
        assert (receipt.state, receipt.source, receipt.cost_usd, receipt.completion_tokens) == ("completed", "mock", 0.02, 281)
        assert receipt.provider_id == "offline-answer-1" and receipt.output_sha256
    assert observed == [5, 20] and controls[0] == controls[1]


def test_explicit_kimi_replays_original_plan_with_new_default(tmp_path):
    spec = spec_for(tmp_path)
    ledger = ExperimentLedger(tmp_path / "motion.db")
    calls = []
    def provider(req):
        body = json.loads(req.content)
        calls.append(body["model"])
        assert body["max_completion_tokens"] == 8000 and "reasoning_split" not in body
        assert body["response_format"] == {"type": "json_object"}
        return httpx.Response(200, json=chat_reply(draft(spec)))
    transport = httpx.MockTransport(provider)
    original = TokenHubVLM({"model": "kimi-k3.1-pro"}, transport=transport)
    saved = plan_event(tmp_path, spec, original, ledger, request_id="m1", authorized=True)
    assert plan_event(tmp_path, spec, TokenHubVLM(transport=transport), ledger, request_id="m1") == saved
    with pytest.raises(LedgerConflict):
        plan_event(tmp_path, spec, TokenHubVLM({"model": "glm-5.3-flash"}, transport=transport),
                   ledger, request_id="m1", authorized=True)
    assert plan_event(tmp_path, spec, original, ledger, request_id="m1") == saved
    assert calls == ["kimi-k3.1-pro"]


def test_retired_m4_cannot_reserve_or_send_a_new_live_request(tmp_path, monkeypatch):
    spec = spec_for(tmp_path)
    client = TokenHubVLM({"model": "minimax-m4"}, api_key="offline-test")
    monkeypatch.setattr(client, "_post", lambda *_: pytest.fail("unexpected request"))
    with pytest.raises(ValueError, match="replay-only"):
        plan_event(tmp_path, spec, client, ExperimentLedger(tmp_path / "motion.db"),
                   request_id="retired", authorized=True)
    assert client.receipt(tmp_path, "retired") is None


@pytest.mark.parametrize("tag,newline", [("json", "\n"), ("JSON", "\r\n"), ("", "\n")])
def test_minimax_single_json_fence_replays_exact_original_answer(tmp_path, tag, newline):
    spec = spec_for(tmp_path)
    ledger = ExperimentLedger(tmp_path / "motion.db")
    payload = draft(spec)
    payload["phases"][0]["label"] = "用户原文包含 ``` 标点"
    content = newline.join(["", f"```{tag}", json.dumps(payload, ensure_ascii=False, indent=2), "```", " "])
    calls = []
    def handler(req):
        calls.append(req.method)
        reply = chat_reply(None)
        reply["choices"][0]["message"].update(content=content, reasoning_content="private reasoning")
        return httpx.Response(200, json=reply)
    def client():
        return TokenHubVLM({"model": "minimax-m4"}, transport=httpx.MockTransport(handler))
    plan = plan_event(tmp_path, spec, client(), ledger, request_id="fenced", authorized=True)
    assert plan.choreography.phases[0].label == payload["phases"][0]["label"]
    assert plan_event(tmp_path, spec, client(), ledger, request_id="fenced") == plan
    assert calls == ["POST"]
    receipt = client().receipt(tmp_path, "fenced")
    assert receipt.state == "completed" and receipt.output_sha256 == hashlib.sha256(content.encode()).hexdigest()
    with sqlite3.connect(tmp_path / "coip-vlm.sqlite3") as db:
        assert db.execute("SELECT output FROM outcomes WHERE id='fenced'").fetchone() == (content,)


@pytest.mark.parametrize("case", [
    "prefix", "suffix", "inside-prose", "two-blocks", "nested", "unterminated", "other-tag",
    "nested-duplicate", "non-json-number", "invalid-schema", "kimi-json-mode",
])
def test_json_fence_never_repairs_invalid_answers_or_retries(tmp_path, case):
    spec = spec_for(tmp_path)
    payload = draft(spec)
    if case == "invalid-schema":
        payload["contact_frame"] = str(payload["contact_frame"])
    raw = json.dumps(payload)
    if case == "nested-duplicate":
        raw = raw.replace('"stage": {', '"stage": {"width": 1,', 1)
    if case == "non-json-number":
        raw = raw.replace('"xy": [4, 6]', '"xy": [NaN, 6]', 1)
    block = f"```json\n{raw}\n```"
    content = {"prefix": "Here it is.\n" + block, "suffix": block + "\nDone.",
               "inside-prose": f"```json\nResult: {raw}\n```", "two-blocks": block + "\n" + block,
               "nested": f"```json\n{block}\n```", "unterminated": f"```json\n{raw}",
               "other-tag": f"```python\n{raw}\n```"}.get(case, block)
    calls = []
    def handler(req):
        calls.append(req.method)
        reply = chat_reply(None)
        reply["choices"][0]["message"]["content"] = content
        return httpx.Response(200, json=reply)
    profile = {"model": "kimi-k3.1-pro" if case == "kimi-json-mode" else "minimax-m4"}
    vlm = TokenHubVLM(profile, transport=httpx.MockTransport(handler))
    ledger = ExperimentLedger(tmp_path / "motion.db")
    for _ in range(2):
        with pytest.raises(VLMCallError) as exc:
            plan_event(tmp_path, spec, vlm, ledger, request_id="bad-fence", authorized=True)
        assert (exc.value.receipt.state, exc.value.receipt.reason) == ("failed", "invalid_structured_output")
    assert calls == ["POST"]


def test_inherit_workbench_coordinator_custom_model_and_options(tmp_path):
    settings = HarnessSettings.load(tmp_path)
    profile = {"provider": "tokenhub", "model": "custom-vision", "supports_images": True,
               "token_parameter": "max_tokens", "reasoning_effort": "low", "max_output_tokens": 3072}
    (settings.config_dir / "open_motion_models.json").write_text(json.dumps({"roles": {"coordinator": profile}}))
    spec = spec_for(tmp_path)
    def handler(req):
        body = json.loads(req.content)
        assert req.headers["Authorization"] == "Bearer unit-test-credential"
        assert body["model"] == "custom-vision" and body["max_tokens"] == 3072 and body["reasoning_effort"] == "low"
        assert "max_completion_tokens" not in body and "temperature" not in body
        return httpx.Response(200, json=chat_reply(draft(spec)))
    client = TokenHubVLM(settings=settings, api_key="unit-test-credential", transport=httpx.MockTransport(handler))
    plan_event(tmp_path, spec, client, ExperimentLedger(tmp_path/"motion.db"), request_id="model", authorized=True)
    raw = (tmp_path / "coip-vlm.sqlite3").read_bytes()
    assert b"custom-vision" in raw
    assert all(value not in raw for value in (b"unit-test-credential", b"data:image", b"not-a-receipt-field"))


@pytest.mark.parametrize("profile", [
    {"model": "unverified-model"}, {"model": "unverified-model", "supports_images": False},
    {"model": "glm-5.2", "supports_images": True}, {"model": "glm-5.3", "supports_images": True},
    {"provider": "openai", "model": "custom", "supports_images": True},
    {"model": "glm-5.3-flash", "reasoning_effort": "medium"},
    {"model": "kimi-k3.1-pro", "token_parameter": "max_tokens"},
    {"model": "minimax-m4", "token_parameter": "max_completion_tokens"},
    {"model": "minimax-m4", "reasoning_effort": "low"},
])
def test_reject_unverified_or_incompatible_profile(profile):
    with pytest.raises(ValueError):
        TokenHubVLM(profile)


@pytest.mark.parametrize("change", ["stage", "gap", "release", "visible", "wrong_subject", "target", "file", "extra"])
def test_invalid_geometry_or_model_file_claim_never_becomes_a_plan(tmp_path, change):
    spec = spec_for(tmp_path)
    answer = draft(spec)
    if change == "stage":
        answer["stage"]["height"] += 1
    elif change == "gap":
        answer["phases"][1]["start_frame"] += 1
    elif change == "release":
        answer["release_frame"] = None
    elif change in ("visible", "wrong_subject"):
        answer["prop_target"]["xy"] = [-1, 6] if change == "visible" else [3, 6]
    elif change == "target":
        del answer["keyframe_specs"][0]["actor_xy"]
    elif change == "file":
        answer["keyframe_specs"][0]["merged_image"] = spec.actor_image.model_dump()
    else:
        answer["spec"] = spec.model_dump()
    calls = []
    def mock(r):
        calls.append(r.method)
        return httpx.Response(200, json=chat_reply(answer))
    vlm = TokenHubVLM(transport=httpx.MockTransport(mock))
    ledger = ExperimentLedger(tmp_path / "motion.db")
    for _ in range(2):
        with pytest.raises(VLMCallError) as error:
            plan_event(tmp_path, spec, vlm, ledger, request_id="bad", authorized=True)
        assert (error.value.receipt.state, error.value.receipt.reason) == ("failed", "invalid_structured_output")
    with sqlite3.connect(ledger.file) as db:
        assert db.execute("SELECT count(*) FROM plans").fetchone() == (0,)
    assert calls == ["POST"]


@pytest.mark.parametrize(("failure", "state"), [("timeout", "unknown"), (503, "unknown"), (400, "failed"),
                                                ("length", "failed"), ("refusal", "failed"), ("non-json", "failed"),
                                                ("duplicate-json-key", "failed")])
def test_vlm_terminal_or_ambiguous_request_is_never_reposted(tmp_path, failure, state):
    spec = spec_for(tmp_path)
    ledger = ExperimentLedger(tmp_path / "motion.db")
    calls = []
    def mock(req):
        calls.append(req.method)
        if failure == "timeout":
            raise httpx.ReadTimeout("private provider text", request=req)
        if isinstance(failure, int):
            return httpx.Response(failure, content=b"private provider text")
        reply = chat_reply(draft(spec))
        if failure == "length":
            reply["choices"][0]["finish_reason"] = "length"
        elif failure == "refusal":
            reply["choices"][0]["message"]["refusal"] = "private provider text"
        elif failure == "duplicate-json-key":
            message = reply["choices"][0]["message"]
            message["content"] = '{"contact_frame":0,' + message["content"][1:]
        else:
            reply["choices"][0]["message"]["content"] = "private provider text"
        return httpx.Response(200, json=reply)
    for _ in range(2):
        client = TokenHubVLM(transport=httpx.MockTransport(mock))
        with pytest.raises(VLMCallError) as error:
            plan_event(tmp_path, spec, client, ledger, request_id="same", authorized=True)
        assert error.value.receipt.state == state
    assert calls == ["POST"] and b"private provider text" not in (tmp_path / "coip-vlm.sqlite3").read_bytes()


def test_local_vlm_preflight_does_not_spend_or_consume_id(tmp_path):
    spec = spec_for(tmp_path)
    ledger = ExperimentLedger(tmp_path / "motion.db")
    client = TokenHubVLM(api_key="", transport=httpx.MockTransport(lambda _: pytest.fail("unexpected request")))
    with pytest.raises(PermissionError):
        plan_event(tmp_path, spec, client, ledger, request_id="p")
    with pytest.raises(ValueError, match="credential"):
        plan_event(tmp_path, spec, client, ledger, request_id="p", authorized=True)
    (tmp_path / spec.actor_image.path).write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        plan_event(tmp_path, spec, client, ledger, request_id="p", authorized=True)
    assert client.receipt(tmp_path, "p") is None


def test_concurrent_vlm_and_reopen_same_or_conflicting_identity(tmp_path):
    spec = spec_for(tmp_path)
    ledger = ExperimentLedger(tmp_path / "motion.db")
    started, finish = Event(), Event()
    calls = []
    def handler(req):
        calls.append(req.method)
        started.set()
        assert finish.wait(5)
        return httpx.Response(200, json=chat_reply(draft(spec)))
    client = TokenHubVLM(transport=httpx.MockTransport(handler))
    def plan(s, c=client):
        return plan_event(tmp_path, s, c, ledger, request_id="concurrent", authorized=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(plan, spec)
        try:
            assert started.wait(5)
            with pytest.raises(VLMCallError) as error:
                plan(spec)
            assert error.value.receipt.state == "reserved"
        finally:
            finish.set()
        original = future.result()
    assert plan(spec) == original
    with pytest.raises(LedgerConflict):
        plan(spec.model_copy(update={"prompt": "a different event"}))
    with pytest.raises(LedgerConflict):
        plan(spec, TokenHubVLM({"model": "glm-5.3-flash"}, transport=httpx.MockTransport(handler)))
    assert calls == ["POST"]


def test_saved_structured_answer_is_bound_to_its_original_hash(tmp_path):
    spec = spec_for(tmp_path)
    plan, ledger = plan_and_ledger(tmp_path, spec)
    key = "plan-" + spec.event_id
    with sqlite3.connect(tmp_path / "coip-vlm.sqlite3") as db:
        db.execute("UPDATE outcomes SET output=? WHERE id=?", (json.dumps(draft(spec, 15)), key))
    client = TokenHubVLM(transport=httpx.MockTransport(lambda _: pytest.fail("replay submitted")))
    with pytest.raises(LedgerConflict, match="original receipt"):
        plan_event(tmp_path, spec, client, ledger, request_id=key)
    assert ledger.plan(plan.fingerprint()) == plan


def test_same_frozen_plan_on_fixture_and_second_backend_all_four_arms(tmp_path):
    plan, ledger = plan_and_ledger(tmp_path, spec_for(tmp_path, size=(128, 128), frames=4))
    plan = on_stage(tmp_path, plan)
    fixture = load_backend("fixture", tmp_path)
    posts, gets = [], []
    original = plan.spec.actor_image.read_bytes(tmp_path)
    originals = [base64.b64encode(original).decode("ascii")] * 4
    def provider(req):
        if req.method == "POST":
            posts.append(json.loads(req.content))
            return httpx.Response(200, json={"background_job_id": f"draw-{len(posts)}"})
        job = req.url.path.split("/")[-1]
        gets.append(job)
        return httpx.Response(200, json={"id": job, "status": "completed", "last_response": {"images": originals}})
    second = load_backend("pixellab", tmp_path, transport=httpx.MockTransport(provider), api_key="offline")
    def study(backend):
        return ExperimentRunner(tmp_path, ledger, plan, backend, trial_id="same-comparison", seed=34)
    local = study(fixture).advance()
    runner = study(second)
    preview = runner.advance()
    assert len(preview) == 7 and {p.state for p in preview} == {"authorization_required"} and not posts
    first = runner.advance(approvals={preview[0].approval_token})
    assert first[0].state == "completed" and len(posts) == len(gets) == 1
    assert all(p.state == "authorization_required" for p in first[1:])
    final = study(second).advance(approvals=grants(first))
    assert len(posts) == len(gets) == 7 and {r.state for r in (*local, *final)} == {"completed"}
    assert len({row.request_id for row in (*local, *final)}) == 14
    for a, b, body in zip(local, final, posts, strict=True):
        req = b.compiled.request
        assert a.compiled.request.model_dump(exclude={"request_id"}) == req.model_dump(exclude={"request_id"})
        assert req.plan_sha256 == plan.fingerprint() and req.seed == 34
        assert {c.name for c in b.compiled.condition_report.conditions} == set(req.condition_names())
        assert b.compiled.condition_report == ledger.result(b.request_id).condition_report
        assert a.compiled.condition_report != b.compiled.condition_report
        assert ledger.result(a.request_id).cost_usd == 0 and ledger.result(b.request_id).cost_usd is None
        assert [r.state for r in ledger.history(b.request_id)] == ["reserved", "submitted", "completed"]
        assert all(ref.verify(tmp_path) for ref in ledger.result(b.request_id).raw_frames)
        if req.arm in ("isolated", "text_only"):
            assert req.choreography is None
            ref = req.actor_image if req.track == "actor" else req.prop_image
            assert (req.actor_image is None) != (req.prop_image is None)
            assert base64.b64decode(body["first_frame"]["base64"]) == ref.read_bytes(tmp_path)
            assert "last_frame" not in body
            assert (req.prompt == plan.spec.prompt) == (req.arm == "isolated")
            assert body["action"] == req.prompt
        else:
            assert req.choreography == plan.choreography and req.actor_image and req.prop_image
    assert states(study(second).advance()) == states(final) and len(posts) == len(gets) == 7
    assert all(s.total_usd == 0 and s.reserved_slots == 0 for s in study(fixture).usage().values())
    for arm, usage in study(second).usage().items():
        expected = 1 if arm == "coupled_merged" else 2
        assert usage.call_limit == 2 and usage.declared_slots == usage.reserved_slots == usage.unpriced_slots == expected
        assert usage.total_usd is None


def test_generating_two_keys_then_two_segments_has_four_scoped_approvals_and_recoverable_receipts(tmp_path):
    plan, ledger = plan_and_ledger(tmp_path, spec_for(tmp_path, size=(128, 128), frames=7))
    posts, gets = [], []
    images = [raster((128, 128), (i+1, 7), (10, 11, 12)) for i in range(4)]
    def provider(r):
        if r.method == "GET":
            job = r.url.path.split("/")[-1]
            gets.append(job)
            return httpx.Response(200, json={"id": job, "status": "completed", "usage": {"usd": 0.05},
                    "last_response": {"images": [base64.b64encode(data).decode() for data in images[2:]]}})
        posts.append(r.url.path)
        if len(posts) <= 2:
            assert r.url.path.endswith("/generation")
            return httpx.Response(200, json={"request_id": f"key-{len(posts)}", "usage": {"usd": 0.03},
                    "data": [{"b64_json": base64.b64encode(images[len(posts)-1]).decode()}]})
        assert r.url.path.endswith("/interpolation-v2")
        body = json.loads(r.content)
        if len(posts) == 3:
            assert base64.b64decode(body["end_image"]["image"]["base64"]) == images[0]
            return httpx.Response(200, json={"background_job_id": "first"})
        assert base64.b64decode(body["start_image"]["image"]["base64"]) == images[0]
        assert base64.b64decode(body["end_image"]["image"]["base64"]) == images[1]
        raise httpx.ReadTimeout("mock lost the second acknowledgement", request=r)
    transport = httpx.MockTransport(provider)

    def reopen():
        def adapter(name, **options):
            return load_backend(name, tmp_path, api_key="offline", transport=transport, **options)
        arm = "coupled_dual_track"
        key_steps = [RunStep(f"k{i}", arm, "actor", adapter("tokenhub_image", frame_index=i), keyframe_at=i)
                     for i in (3, 6)]
        first = adapter("pixellab", route="interpolation-v2", span=(0, 4))
        second = adapter("pixellab", route="interpolation-v2", span=(3, 7))
        last = load_backend("fixture", tmp_path)
        steps = (*key_steps, RunStep("s1", arm, "actor", first, anchors_from=("k3", "k6")),
                 RunStep("s2", arm, "actor", second, anchors_from=("k3", "k6"), after=("s1",)),
                 RunStep("dependent", arm, "prop", last, after=("s2",)))
        return ExperimentRunner(tmp_path, ExperimentLedger(ledger.file), plan, first, trial_id="segmented", seed=9,
                                steps=steps, max_billable_calls_per_arm=4)

    runner = reopen()
    p = runner.preview()
    assert states(p) == dict(k3="authorization_required", k6="authorization_required",
                             s1="waiting_for_inputs", s2="waiting_for_inputs", dependent="waiting_for_inputs")
    first = runner.advance(approvals=[p[0].approval_token])
    assert first[0].state == "completed" and len(posts) == 1
    assert not ledger.history(p[1].request_id)
    reopen().advance(approvals=[p[1].approval_token])
    p = reopen().preview()
    assert p[2].state == "authorization_required" and len(posts) == 2
    assert not ledger.history(p[2].request_id)
    assert p[2].compiled.request.plan_sha256 != plan.fingerprint()
    derived = ledger.plan(p[2].compiled.request.plan_sha256)
    assert [k.frame for k in derived.choreography.keyframe_specs] == [plan.choreography.contact_frame, 3, 6]
    assert tuple(r.read_bytes(tmp_path) for r in derived.choreography.key_images()) == tuple(images[:2])
    assert not plan.choreography.key_images()
    p = reopen().advance(approvals=[p[2].approval_token])
    assert p[2].state == "completed" and p[3].state == "waiting_for_inputs"
    p = reopen().preview()
    assert p[3].compiled.request.plan_sha256 == derived.fingerprint()
    p = reopen().advance(approvals=[p[3].approval_token])
    assert p[3].state == "unknown" and len(posts) == 4 and gets == ["first"]
    pending = reopen().usage()["coupled_dual_track"]
    assert pending.reserved_slots == 4 and pending.unpriced_slots == 1 and pending.total_usd is None
    assert pending.known_usd == pytest.approx(0.11)
    assert reopen().advance(approvals=grants(p))[4].state == "blocked"
    assert len({r.request_id for r in p[:4]}) == 4
    row = p[3]
    proof = OriginalSubmission(request_id=row.request_id, compiled_sha256=row.approval_token,
                               backend_name="pixellab", provider_job_id="second")
    ledger.reconcile(row.request_id, save(tmp_path, "original.json", proof.canonical_json().encode()), tmp_path)
    assert reopen().advance()[3].state == "completed"
    final = reopen().advance()
    assert {r.state for r in final} == {"completed"}
    assert [r.state for r in ledger.history(row.request_id)] == ["reserved", "unknown", "submitted", "completed"]
    assert len(posts) == 4 and gets == ["first", "second"]
    assert [ledger.result(r.request_id).cost_usd for r in final] == [0.03, 0.03, 0.05, 0.05, 0]
    assert reopen().usage()["coupled_dual_track"].total_usd == pytest.approx(0.16)
    playback = assemble_interpolation(tmp_path, ledger, tuple(r.request_id for r in final[2:4]))
    assert [f.origin for f in playback].count("input_anchor") == 3 and len(playback) == 7


@pytest.mark.parametrize("invalid", ["duplicate", "track", "arm", "forward", "cross", "baseline",
                                     "not_key", "out_of_range", "over_budget"])
def test_reject_invalid_design_before_submission(tmp_path, invalid):
    spec = spec_for(tmp_path)
    plan, ledger = plan_and_ledger(tmp_path, spec)
    backend = load_backend("tokenhub_image", tmp_path, api_key="offline",
                           transport=httpx.MockTransport(lambda _: pytest.fail("unexpected request")))
    arm = "coupled_dual_track"
    key = RunStep("key", arm, "actor", keyframe_at=0)
    child = RunStep("draw", arm, "actor", anchors_from=("key",))
    cases = {"duplicate": (key, key), "track": (RunStep("a", arm, "merged"),),
             "arm": (RunStep("a", "no_arm", "actor"),), "forward": (child, key),
             "cross": (key, RunStep("draw", "text_only", "actor", after=("key",))),
             "baseline": (RunStep("key", "isolated", "actor", keyframe_at=0),
                          RunStep("draw", "isolated", "prop", anchors_from=("key",))),
             "not_key": (RunStep("key", arm, "prop"), child),
             "out_of_range": (RunStep("x", arm, "actor", keyframe_at=spec.total_frames),),
             "over_budget": (key, child)}
    with pytest.raises(ValueError):
        ExperimentRunner(tmp_path, ledger, plan, backend, trial_id="budget", steps=cases[invalid],
                         max_billable_calls_per_arm=1 if invalid == "over_budget" else 2)
    with sqlite3.connect(ledger.file) as db:
        assert db.execute("SELECT count(*) FROM requests").fetchone()[0] == 0


def test_frozen_budget_design_and_fingerprints_survive_restarts(tmp_path):
    plan, ledger = plan_and_ledger(tmp_path, spec_for(tmp_path))
    backend = load_backend("tokenhub_image", tmp_path, api_key="offline",
                           transport=httpx.MockTransport(lambda _: pytest.fail("a stale approval reached the wire")))
    step = RunStep("only", "isolated", "actor")
    def reopen(**options):
        args = dict(trial_id="bound", steps=(step,), max_billable_calls_per_arm=1, seed=4)
        return ExperimentRunner(tmp_path, ledger, plan, backend, **{**args, **options})
    before = reopen().preview()
    assert before[0].approval_token == reopen().preview()[0].approval_token
    for kwargs in ({"seed": 5}, {"max_billable_calls_per_arm": 2}, {"steps": (RunStep("new", "isolated", "actor"),)}):
        with pytest.raises(LedgerConflict):
            reopen(**kwargs)
    with pytest.raises(PermissionError):
        reopen(trial_id="new-trial").advance(approvals=[before[0].approval_token])
    with pytest.raises(PermissionError):
        reopen().advance(approvals=[before[0].request_id])
    assert not ledger.history(before[0].request_id)


def test_missing_merged_anchor_reported_before_any_generation(tmp_path):
    plan, ledger = plan_and_ledger(tmp_path, spec_for(tmp_path, size=(128, 128), frames=4))
    backend = load_backend("pixellab", tmp_path, api_key="offline",
                           transport=httpx.MockTransport(lambda _: pytest.fail("no drawing was approved")))
    rows = ExperimentRunner(tmp_path, ledger, plan, backend, trial_id="missing-anchor").advance()
    assert rows[-1].state == "unsupported" and "start image" in rows[-1].detail
    assert all(r.state == "authorization_required" for r in rows[:-1])
    assert all(not ledger.history(r.request_id) for r in rows)


def test_failed_or_wrong_size_keyframe_blocks_drawing_and_retains_original(tmp_path):
    plan, ledger = plan_and_ledger(tmp_path, spec_for(tmp_path))
    atom = raster((20, 20), (0, 0), (1, 2, 3))
    calls = []
    def handler(req):
        calls.append(req.method)
        return httpx.Response(200, json={"request_id": "key", "data": [{"b64_json": base64.b64encode(atom).decode()}]})
    backend = load_backend("tokenhub_image", tmp_path, api_key="offline", transport=httpx.MockTransport(handler))
    fixture = load_backend("fixture", tmp_path)
    arm = "coupled_dual_track"
    runner = ExperimentRunner(tmp_path, ledger, plan, fixture, trial_id="shape",
                              steps=(RunStep("key", arm, "prop", backend, keyframe_at=0),
                                     RunStep("animation", arm, "actor", anchors_from=("key",))))
    r = runner.advance(approvals=grants(runner.preview()))
    assert r[0].state == "completed" and ledger.result(r[0].request_id).raw_frames[0].read_bytes(tmp_path) == atom
    assert runner.advance()[1].state == "unsupported" and calls == ["POST"]
    assert ledger.history(r[1].request_id) == ()


def test_poll_disconnect_and_definitive_failure_do_not_admit_dependent_step(tmp_path):
    plan, ledger = plan_and_ledger(tmp_path, spec_for(tmp_path, size=(128, 128), frames=4))
    calls = []
    def handler(req):
        calls.append(req.method)
        if req.method == "POST":
            return httpx.Response(200, json={"background_job_id": "server-id"})
        if len(calls) == 2:
            raise httpx.ReadTimeout("mock poll interrupted", request=req)
        return httpx.Response(200, json={"id": "server-id", "status": "failed", "usage": {"usd": .12}})
    backend = load_backend("pixellab", tmp_path, api_key="offline", transport=httpx.MockTransport(handler))
    steps = (RunStep("first", "text_only", "prop"), RunStep("second", "text_only", "actor", after=("first",)))
    runner = ExperimentRunner(tmp_path, ledger, plan, backend, trial_id="failed", steps=steps)
    preview = runner.preview()
    row = runner.advance(approvals=grants(preview))[0]
    assert row.state == "submitted" and row.detail == "poll_interrupted"
    row = runner.advance()[0]
    assert row.state == "failed" and row.receipt.failure_evidence.cost_usd == .12
    assert states(runner.advance()) == {"first": "failed", "second": "blocked"}
    assert calls == ["POST", "GET", "GET"] and not ledger.history(preview[1].request_id)
    assert runner.usage()["text_only"].total_usd == .12


def test_concurrent_runner_cannot_spend_the_same_approval_twice(tmp_path):
    plan, ledger = plan_and_ledger(tmp_path, spec_for(tmp_path))
    started, finish = Event(), Event()
    calls = []
    def handler(req):
        calls.append(req.method)
        started.set()
        assert finish.wait(5)
        return httpx.Response(200, content=plan.spec.actor_image.read_bytes(tmp_path))
    def open_run():
        backend = load_backend("tokenhub_image", tmp_path, api_key="offline", transport=httpx.MockTransport(handler))
        return ExperimentRunner(tmp_path, ExperimentLedger(ledger.file), plan, backend, trial_id="concurrent-render",
                                steps=(RunStep("key", "isolated", "actor", keyframe_at=0),),
                                max_billable_calls_per_arm=1)
    runner = open_run()
    approvals = grants(runner.preview())
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(runner.advance, approvals=approvals)
        try:
            assert started.wait(5)
            assert open_run().advance(approvals=approvals)[0].state == "reserved"
        finally:
            finish.set()
        assert future.result()[0].state == "completed"
    assert open_run().advance(approvals=approvals)[0].state == "completed" and calls == ["POST"]


def test_paid_merged_keyframe_bootstraps_a_reusable_stage_plan(tmp_path):
    plan, ledger = plan_and_ledger(tmp_path, spec_for(tmp_path, size=(128, 128), frames=4))
    output = raster((128, 128), (40, 71), (4, 90, 22))
    calls = []
    def handler(req):
        body = json.loads(req.content)
        calls.append(req.method)
        refs = [base64.b64decode(uri.split(",")[1]) for uri in body["images"]]
        assert refs == [plan.spec.actor_image.read_bytes(tmp_path), plan.spec.prop_image.read_bytes(tmp_path)]
        return httpx.Response(200, content=output)
    image = load_backend("tokenhub_image", tmp_path, api_key="offline", transport=httpx.MockTransport(handler))
    draw = load_backend("pixellab", tmp_path, api_key="offline",
                        transport=httpx.MockTransport(lambda _: pytest.fail("drawing approval leaked from keyframe")))
    prep = ExperimentRunner(tmp_path, ledger, plan, draw, trial_id="prepare-stage", steps=(
        RunStep("stage", "coupled_merged", "merged", image, keyframe_at=0),
        RunStep("draw", "coupled_merged", "merged", anchors_from=("stage",))))
    prep.advance(approvals=grants(prep.preview()))
    ready = prep.advance()[1]
    assert ready.state == "authorization_required" and len(calls) == 1
    shared = ledger.plan(ready.compiled.request.plan_sha256)
    assert shared.choreography.keyframe_specs[0].merged_image.read_bytes(tmp_path) == output
    for backend in (draw, load_backend("fixture", tmp_path)):
        rows = ExperimentRunner(tmp_path, ledger, shared, backend, trial_id="compare-stage").preview()
        assert len(rows) == 7 and all(row.compiled.request.plan_sha256 == shared.fingerprint() for row in rows)
        assert rows[0].compiled.request.choreography is None
        assert rows[-1].compiled.request.choreography == shared.choreography
    assert len(calls) == 1 and ledger.history(ready.request_id) == ()


def test_same_rectangular_plan_runs_on_fixture_and_mock_video(tmp_path):
    plan, ledger = plan_and_ledger(tmp_path, spec_for(tmp_path, frames=3))
    plan = on_stage(tmp_path, plan)
    s = plan.spec
    clip = tmp_path / "three-frames.mkv"
    colours = [(20, 11, 6, 255), (20, 11, 6, 255), (55, 47, 17, 255)]
    pixels = b"".join(bytes(c) * (s.stage_width * s.stage_height) for c in colours)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe", "-f", "rawvideo",
                    "-pixel_format", "rgba", "-video_size", f"{s.stage_width}x{s.stage_height}",
                    "-framerate", "23/2", "-i", "pipe:0", "-threads", "1", "-pix_fmt", "bgra",
                    "-c:v", "ffv1", str(clip)], input=pixels, check=True, capture_output=True, timeout=30)
    calls = []
    def handler(req):
        calls.append(req.method)
        if req.method == "POST":
            body = json.loads(req.content)
            assert (body["width"], body["height"], body["frames"], body["fps"]) == (37, 27, 3, 11.5)
            return httpx.Response(202, json={"job_id": "rectangular"})
        return httpx.Response(200, json={"job_id": "rectangular", "status": "succeeded",
                                         "video_b64": base64.b64encode(clip.read_bytes()).decode()})
    steps = (RunStep("joint", "coupled_merged", "merged"),)
    for backend in (load_backend("fixture", tmp_path),
                    load_backend("tokenhub_video", tmp_path, transport=httpx.MockTransport(handler))):
        runner = ExperimentRunner(tmp_path, ledger, plan, backend, trial_id="rectangular", seed=4, steps=steps)
        row, = runner.advance(approvals=grants(runner.preview()))
        assert row.state == "completed" and row.compiled.request.plan_sha256 == plan.fingerprint()
        result = ledger.result(row.request_id)
        assert (result.width, result.height, result.fps, len(result.raw_frames)) == (37, 27, 11.5, 3)
        assert runner.advance()[0].receipt == row.receipt
    assert calls == ["POST", "GET"]
    for ref, colour in zip(result.raw_frames, colours, strict=True):
        with Image.open(BytesIO(ref.read_bytes(tmp_path))) as frame:
            assert frame.getpixel((0, 0)) == colour
