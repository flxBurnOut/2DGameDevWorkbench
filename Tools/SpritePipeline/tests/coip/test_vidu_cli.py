"""Exercise the public subcommands without credentials, DNS or a real provider."""
import hashlib
import json
from pathlib import Path
import socket
import subprocess

import httpx
from PIL import Image
import pytest

from sprite_pipeline.coip import cli, vidu_cli
from sprite_pipeline.coip.backends.tokenhub_video import SpriteVideo, TokenHubVideoBackend
from sprite_pipeline.coip.contracts import FileRef, InteractionEventPlan
from sprite_pipeline.coip.ledger import ExperimentLedger
from sprite_pipeline.coip.orientation import ForceGeometry, check_wording
from sprite_pipeline.coip.prompt_compiler import Primitive
from sprite_pipeline.coip.prompt_compiler import MotionProgram, PhaseMotion


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected external I/O")
    monkeypatch.setattr(socket,"getaddrinfo",forbidden)
    monkeypatch.setattr(socket.socket,"connect",forbidden)
    monkeypatch.setattr(socket.socket,"connect_ex",forbidden)
    monkeypatch.setattr(httpx.HTTPTransport,"handle_request",forbidden)
    monkeypatch.delenv("TOKENHUB_API_KEY",raising=False)


def call(root, capture, *args, code=0):
    assert cli.main(["--root",str(root),"vidu",*map(str,args)])==code
    io = capture.readouterr()
    return json.loads(io.err if code else io.out)


def inputs(directory):
    directory.mkdir(exist_ok=True)
    for i,x in enumerate((3,8)):
        im = Image.new("RGBA",(32,24))
        im.paste((230,138,46,255),(x,7,x+8,17))
        im.putpixel((x,8),(4,2,1,255))
        im.save(directory/f"{i}.png")


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    folder = tmp_path_factory.mktemp("native")
    data = []
    for x in (3,3,5,8,8):
        im = Image.new("RGB",(32,24))
        im.paste((230,138,46),(x,7,x+8,17))
        data.append(im.tobytes())
    path = folder/"native.mp4"
    subprocess.run(["ffmpeg","-nostdin","-v","error","-protocol_whitelist","pipe","-f","rawvideo",
                    "-pixel_format","rgb24","-video_size","32x24","-framerate","4","-i","pipe:0",
                    "-an","-c:v","libx264rgb","-crf","0","-threads","1",str(path)],
                   input=b"".join(data),capture_output=True,timeout=45,check=True)
    return path


@pytest.mark.parametrize("verb,target,primitive,expected,conflict",[
    ("Pull left",(5,0),dict(kind="translate",start=(5,0),end=(0,0)),"push",True),
    ("Push away to the left",(5,0),dict(kind="translate",start=(5,0),end=(0,0)),"push",False),
    ("Pull toward the actor",(5,0),dict(kind="translate",start=(5,0),end=(9,0)),"pull",False),
    ("Push towards the actor",(5,0),dict(kind="translate",start=(5,0),end=(0,0)),"push",True),
    ("Push right",(15,0),dict(kind="translate",start=(15,0),end=(20,0)),"push",False),
    ("Pull up",(10,-5),dict(kind="hinge_swing",axis="horizontal",pivot=(10,-5),end=(10,-12)),"push",True),
    ("Push downward",(10,5),dict(kind="hinge_swing",axis="horizontal",pivot=(10,5),end=(9,12)),"push",False),
    ("Pull toward the actor",(4,0),dict(kind="hinge_swing",axis="vertical",pivot=(4,0),end=(15,0)),"pull",False),
    ("Push left; turn counterclockwise",(5,0),dict(kind="rotate_2d",pivot=(5,4),degrees=-66),"push",False),
    ("Pull left",(5,0),dict(kind="rotate_2d",pivot=(5,4),degrees=-66),"push",True),
    ("Push clockwise",(5,0),dict(kind="rotate_2d",pivot=(5,4),degrees=-66),"push",True),
    ("Pull clockwise",(5,0),dict(kind="rotate_2d",pivot=(5,4),degrees=60),"pull",False),
    ("Pull anti-clockwise",(5,0),dict(kind="rotate_2d",pivot=(5,4),degrees=60),"pull",True),
    ("Do not pull. Push away, then release and pull back.",(5,0),dict(kind="translate",start=(5,0),end=(0,0)),"push",False),
    ("Pull",(5,0),dict(kind="translate",start=(5,0),end=(5,9)),None,False),
    ("Push",(5,0),dict(kind="translate",start=(5,0),end=(5.1,9)),None,False),
    ("Rotate CCW",(5,0),dict(kind="rotate_2d",pivot=(0,0),degrees=80),None,True),
    ("Pull",(10,0),dict(kind="translate",start=(10,0),end=(10,9)),None,False),
])
def test_force_is_actor_relative(verb,target,primitive,expected,conflict):
    g = ForceGeometry(actor=(10,0),target=target,motion=Primitive(**primitive))
    report = check_wording(verb,g)
    assert report["expected_force"]==expected and bool(report["corrections"])==conflict
    if expected is None:
        assert report["force_relation"] in ("orthogonal","unobservable")


@pytest.mark.parametrize("words,status", [
    ("无法判断", "indeterminate"), ("切换拉杆", "indeterminate"), ("推拉把手", "indeterminate"),
    ("不要推开", "indeterminate"), ("推或拉", "indeterminate"), ("拉手柄", "checked"),
    ("禁止推，拉动把手后松开，再推回", "checked"), ("推动把手", "conflict"),
    ("Do not push", "indeterminate"), ("push or pull", "indeterminate"),
    ("Pull then release and push away", "checked"),
])
def test_wording_reports_recognition_separately_from_geometry(words, status):
    g = ForceGeometry(actor=(0, 0), target=(8, 0),
                      motion=Primitive(kind="translate", start=(8, 0), end=(3, 0)))
    report = check_wording(words, g)
    assert report["expected_force"] == "pull" and report["status"] == status
    assert bool(report["corrections"]) == (status == "conflict")


def test_orthogonal_deadzone_and_turn_witnesses():
    p = dict(kind="rotate_2d",pivot=(0,0),start=(10,0),end=(0,-10))
    g = ForceGeometry(actor=(20,0),target=(10,0),motion=Primitive(**p))
    assert check_wording("Rotate counter-clockwise",g)["expected_rotation"]=="counterclockwise"
    motion=Primitive(kind="translate",start=(0,0),end=(3,4))
    for threshold,expected in ((.6,None),(.59,"push")):
        assert check_wording("Push",ForceGeometry(actor=(-1,0),target=(0,0),motion=motion,
                             cosine_deadzone=threshold))["expected_force"]==expected


def test_hinge_uses_receiving_contact_displacement_when_available():
    # The free edge is right of the pivot but the closing contact moves left toward the actor.
    g=ForceGeometry(actor=(0,0),target=(12,0),target_end=(7,0),
                    motion=Primitive(kind="hinge_swing",pivot=(5,0),axis="vertical",end=(9,0)))
    assert check_wording("Pull it",g)["status"]=="checked"
    assert check_wording("Push it",g)["expected_force"]=="pull"


@pytest.mark.parametrize("with_last",[False,True])
def test_direct_session_lifecycle(tmp_path,capsys,clip,with_last):
    root=tmp_path/"job";inputs(tmp_path)
    text="Move through the frame with natural steps."
    opts=["preview","--id","sprite","--prompt",text,"--first",tmp_path/"0.png",
          "--seed","2101","--mock-video",clip,"--frames","4","--fps","5"]
    if with_last:
        opts+=["--last",tmp_path/"1.png"]
    show=call(root,capsys,*opts)
    assert show["orientation"][0]["status"]=="geometry_missing"
    step,=show["steps"];token=step["approval_token"];key=step["request_id"]
    assert step["state"]=="authorization_required" and show["offline_fixture"]
    assert {c["name"]:c["applied"] for c in step["conditions"]["conditions"]}["prompt"]==text
    assert call(root,capsys,*opts)==show
    ledger=ExperimentLedger(root/"ledger.db")
    assert not ledger.history(key)
    assert call(root,capsys,"poll","--id","sprite")["steps"][0]["state"]=="authorization_required"
    call(root,capsys,"submit","--id","sprite","--approve","0"*64,code=1)
    assert not ledger.history(key)
    send=["submit","--id","sprite","--approve",token]
    assert call(root,capsys,*send)["steps"][0]["state"]=="submitted"
    assert call(root,capsys,*send)["steps"][0]["state"]=="submitted"
    prefix=root/"coip-vidu"/token/"wire"
    assert list(prefix.glob("get-*"))==[]
    body=json.loads((prefix/"post/request.json").read_bytes())
    assert (body["model"],body["duration"],body["resolution"],body["audio"],body["seed"],body["prompt"])==(
        "vidu-video-q3-turbo",1,"540p",False,2101,text)
    assert len(body["images"])==1+with_last
    endpoint=json.loads((prefix/"post/exchange.json").read_bytes())["endpoint"]
    assert endpoint.endswith("/start-end-to-video" if with_last else "/image-to-video")
    assert call(root,capsys,"poll","--id","sprite")["steps"][0]["state"]=="completed"
    assert call(root,capsys,*send)["steps"][0]["state"]=="completed"
    assert [r.state for r in ledger.history(key)]==["reserved","submitted","completed"]
    assert len(ledger.result(key).raw_frames)==5 and len(list(prefix.glob("get-*")))==1

    original=json.loads((root/"coip-vidu"/token/"sprites.json").read_bytes())
    assert "processing" not in original
    before=hashes(root)
    dest=tmp_path/"fixed"
    # With all postprocess parameters omitted even the historical SpriteVideo fingerprint is identical.
    fixed=call(root,capsys,"export","--id","sprite","--out",dest)
    assert fixed["sprite_sha256"]==SpriteVideo.model_validate(original).fingerprint()
    assert call(root,capsys,"export","--request-id",key,"--out",dest)==fixed
    saved=json.loads((dest/"manifest.json").read_bytes())
    assert len(saved["frames"])==4 and saved["source_indices"]==original["source_indices"]
    with Image.open(dest/"spritesheet.png") as sheet, Image.open(dest/"preview.gif") as gif:
        assert sheet.size==(128,24) and gif.size==(32,24)
        for i,ref in enumerate(saved["frames"]):
            with Image.open(FileRef.model_validate(ref).verify(dest)) as im:
                assert sheet.crop((32*i,0,32*i+32,24)).tobytes()==im.tobytes()
    args=["export","--request-id",key,"--adaptive-key","--despill","1","--sampling","active","--palette","source"]
    active=call(root,capsys,*args,"--out",tmp_path/"active")
    assert active["sam_recommended_indices"]==list(range(5))
    act=json.loads((tmp_path/"active/manifest.json").read_bytes())
    assert act["processing"]["selection"]=="foreground_unobservable" and act["palette"]
    assert act["processing"]["options"]["despill"]==1 and act["processing"]["options"]["sampling"]=="active"
    # Conflicting re-export must not partially replace a delivery.
    keep=hashes(dest)
    call(root,capsys,*args,"--out",dest,code=1)
    assert hashes(dest)==keep
    mask=Image.new("L",(32,24),0);mask.paste(255,(3,7,16,17));mask.save(tmp_path/"mask.png")
    listing=tmp_path/"masks.json";listing.write_text(json.dumps(["mask.png"]*5))
    result=call(root,capsys,*args,"--foreground-masks",listing,"--out",tmp_path/"masked")
    assert result["sam_recommended_indices"]==[]
    masked=json.loads((tmp_path/"masked/manifest.json").read_bytes())
    assert all(k["mask_source"]=="sam" for k in masked["processing"]["frame_keys"])
    listing.write_text('["mask.png"]')
    call(root,capsys,*args,"--foreground-masks",listing,"--out",tmp_path/"bad",code=1)
    assert not (tmp_path/"bad").exists() and hashes(root)==before
    page=tmp_path/"board.html"
    call(root,capsys,"compare",dest,tmp_path/"active","--out",page)
    assert "data:image/gif;base64" in page.read_text(encoding="utf8") and "SAM 建议帧" in page.read_text(encoding="utf8")


def hashes(folder):
    return {p.relative_to(folder):hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("rejected",[True,False])
def test_failed_and_unknown_never_resubmit(tmp_path,capsys,clip,monkeypatch,rejected):
    from sprite_pipeline.coip.backends.base import SubmissionRejected
    inputs(tmp_path);seen=[]
    def stop(self,compiled):
        seen.append(compiled.fingerprint())
        raise (SubmissionRejected() if rejected else TimeoutError())
    monkeypatch.setattr(vidu_cli.LocalVideoFixture,"_submit",stop)
    row=call(tmp_path,capsys,"preview","--id","one","--first","0.png","--prompt","Move.","--mock-video",clip)["steps"][0]
    args=["submit","--id","one","--approve",row["approval_token"]]
    expected="failed" if rejected else "unknown"
    for _ in range(2):
        assert call(tmp_path,capsys,*args)["steps"][0]["state"]==expected
        assert call(tmp_path,capsys,"poll","--id","one")["steps"][0]["state"]==expected
    assert seen==[row["approval_token"]]
    call(tmp_path,capsys,"export","--id","one","--out","unused",code=1)
    assert not (tmp_path/"unused").exists()


def frozen_plan(src, verb):
    first,last=(FileRef.capture(src,src/f"{i}.png") for i in range(2))
    steps=[dict(phase_id=label.lower(),label=label,start_frame=a,end_frame=b,contact_active=k,
                actor_motion=motion,prop_motion=prop) for label,a,b,k,motion,prop in (
        ("Reach",0,2,False,"Pull the arm back.","Wait."),
        (verb,2,6,True,f"{verb} it to the left.","Rotate counterclockwise."),
        ("Release",6,8,False,"Pull the hand back.","Hold."))]
    return InteractionEventPlan.model_validate(dict(spec=dict(event_id="item",prompt="Operate the fixture.",
        actor_image=first,prop_image=last,stage_width=32,stage_height=24,fps=8,total_frames=8,interaction_kind="rotation"),
        choreography=dict(stage=dict(width=32,height=24,actor_rect=(18,2,10,18),prop_rect=(4,4,12,15),ground_y=20),
          actor_effector=dict(name="hand",xy=(18,11),source="visible"),prop_target=dict(name="cap",xy=(13,6),source="visible"),
          prop_pivot=dict(name="axis",xy=(10,16),source="visible"),phases=steps,contact_frame=2,release_frame=6,
          keyframe_specs=[dict(frame=0,merged_image=first),dict(frame=7,merged_image=last)])))


def test_interaction_timing_on_frozen_plan_and_session_identity(tmp_path, capsys, clip):
    src = tmp_path/"inputs"
    inputs(src)
    plan = frozen_plan(src, "Push")
    frozen = src/"plan.json"
    frozen.write_text(plan.canonical_json(), encoding="utf8")
    opts = ["preview", "--id", "timed", "--plan", frozen, "--plan-root", src,
            "--mock-video", clip, "--turn", "-66"]
    policy = dict(version=1, contact=[.25,.75], response=[.35,.6], send_timing=True, contact_first=True)
    root = tmp_path/"job"
    show = call(root, capsys, *opts, "--interaction", json.dumps(policy))
    assert show["source_plan_sha256"] == plan.fingerprint()
    assert show["plan_sha256"] != plan.fingerprint()
    assert "25%–75%" in str(show["steps"][0]["conditions"])
    assert "until visible contact" in str(show["steps"][0]["conditions"])
    assert show["generation"]["native_trajectory_control"] is False
    assert frozen.read_text(encoding="utf8") == plan.canonical_json()
    assert call(root, capsys, *opts, "--interaction", json.dumps(policy)) == show
    result = call(root, capsys, *opts, "--interaction", json.dumps(dict(policy, sampling="events")), code=1)
    assert "approval_token" not in str(result)
    call(tmp_path/"bad", capsys, *opts, "--interaction", json.dumps(dict(policy, contact=[0., 1.])), code=1)


def test_frozen_lever_preflight_does_not_modify_plan_or_issue_token_on_conflict(tmp_path,capsys):
    src=tmp_path/"inputs";inputs(src);job=tmp_path/"job"
    args=["preview","--id","lever","--turn","-66","--plan",src/"plan.json","--plan-root",src,
          "--download-host","cdn.example.com"]
    for verb in ("Pull","Push"):
        plan=frozen_plan(src,verb)
        file=src/"plan.json";file.write_text(plan.canonical_json(),encoding="utf8");orig=hashes(src)
        result=call(job,capsys,*args,code=3 if verb=="Pull" else 0)
        if verb=="Pull":
            assert result["orientation"][0]["corrections"]==["Push the contact point away from the actor."]
            assert "approval_token" not in result and not (job/"ledger.db").exists()
        else:
            assert result["plan_sha256"]==result["source_plan_sha256"]==plan.fingerprint()
            assert result["orientation"][0]["expected_rotation"]=="counterclockwise"
            assert "steps" in result and not result["offline_fixture"]
        assert hashes(src)==orig
    call(job,capsys,*args,"--first",src/"1.png",code=1)
    call(job,capsys,*args,"--frames","6",code=1)
    call(job,capsys,*args,"--download-host","https://example.org/bad",code=1)


def test_literal_guard_and_live_mock_tokens_are_separate(tmp_path,capsys,clip):
    inputs(tmp_path)
    options=["preview","--id","try","--first","0.png","--actor-at","25","10","--target-at","10","10","--to","2","10"]
    err=call(tmp_path,capsys,*options,"--prompt","Pull left",code=3)
    assert err["orientation"][0]["expected_force"]=="push"
    opts=[*options,"--prompt","Push away left."]
    live=call(tmp_path,capsys,*opts)
    # No simulation token may authorize a live request, even with identical trial ID and image references.
    other=tmp_path/"other";inputs(other)
    mock=call(other,capsys,*opts,"--mock-video",clip)
    tk=mock["steps"][0]["approval_token"]
    assert tk!=live["steps"][0]["approval_token"]
    call(tmp_path,capsys,"submit","--id","try","--approve",tk,code=1)
    assert not ExperimentLedger(tmp_path/"ledger.db").history(live["steps"][0]["request_id"])


def test_legacy_trial_fingerprint():
    trial=cli.Trial(trial_id="legacy",plan_sha256="a"*64,primary=cli.BackendConfig(name="offline_video"))
    assert trial.fingerprint()=="3e6e67b9acf4c457e569cfebf1f2a73957408343f19f2c9289ff61682a0664b7"


def test_host_permission_only_resumes_media_get(tmp_path,capsys,clip,monkeypatch):
    inputs(tmp_path)
    methods=[]
    def serve(req):
        methods.append((req.method,req.url.host))
        if req.url.host=="media.example.com":
            assert req.method=="GET" and "authorization" not in req.headers and "cookie" not in req.headers
            return httpx.Response(200,content=clip.read_bytes())
        if req.method=="POST":
            return httpx.Response(200,json={"task_id":"recorded-job","state":"created"})
        return httpx.Response(200,json={"task_id":"recorded-job","state":"success",
                                        "creations":[{"url":"https://media.example.com/result?temporary=private-fixture"}]})
    def backend(root,**options):
        return TokenHubVideoBackend(root,transport=httpx.MockTransport(serve),api_key="test-only",**options)
    monkeypatch.setattr(vidu_cli,"TokenHubVideoBackend",backend)
    r=call(tmp_path,capsys,"preview","--id","host","--prompt","Move.","--first","0.png")
    assert r["generation"]["route"]=="image-to-video" and methods==[]
    call(tmp_path,capsys,"submit","--id","host","--approve",r["steps"][0]["approval_token"])
    blocked=call(tmp_path,capsys,"poll","--id","host")["steps"][0]
    assert blocked["download_host"]=="media.example.com" and blocked["detail"]=="poll_interrupted"
    assert "private-fixture" not in json.dumps(blocked)
    assert call(tmp_path,capsys,"poll","--id","host","--download-host","media.example.com")["steps"][0]["state"]=="completed"
    assert methods==[("POST","tokenhub.tencentmaas.com"),("GET","tokenhub.tencentmaas.com"),("GET","media.example.com")]


def test_bound_program_checks_only_registered_contact_phase(tmp_path,capsys):
    src=tmp_path/"src";inputs(src)
    for verb in ("Pull","Push"):
        plan=frozen_plan(src,verb)
        phases=tuple(PhaseMotion(phase_id=p.phase_id,actor=Primitive(kind="in_place"),actor_part="body",
                         prop=Primitive(kind="rotate_2d",pivot=(10,16),degrees=-66) if p.contact_active else Primitive(kind="in_place"))
                     for p in plan.choreography.phases)
        program=MotionProgram.bind(plan,phases)
        (src/"program.json").write_text(program.canonical_json(),encoding="utf8")
        (src/"plan.json").write_text(plan.canonical_json(),encoding="utf8")
        r=call(tmp_path/"job",capsys,"preview","--id","program","--plan",src/"plan.json","--motion-program",src/"program.json",
               code=3 if verb=="Pull" else 0)
        assert len(r["orientation"])==1 and r["orientation"][0]["expected_force"]=="push"
        if verb=="Push":
            assert r["plan_sha256"]==plan.fingerprint() and r["generation"]["route"]=="start-end-to-video"


def test_filling_missing_anchor_preserves_source_and_reports_derived_plan(tmp_path,capsys):
    src=tmp_path/"src";inputs(src);original=frozen_plan(src,"Push").model_dump()
    original["choreography"]["keyframe_specs"]=[]
    plan=InteractionEventPlan.model_validate(original)
    (src/"p.json").write_text(plan.canonical_json(),encoding="utf8")
    before=hashes(src)
    r=call(tmp_path/"job",capsys,"preview","--id","add","--plan",src/"p.json","--first",src/"0.png","--last",src/"1.png")
    assert r["source_plan_sha256"]==plan.fingerprint()!=r["plan_sha256"] and hashes(src)==before
    assert r["orientation"][0]["status"]=="geometry_missing"


def test_export_rejects_changed_original_sprite_sampling_and_palette(tmp_path, capsys, clip):
    inputs(tmp_path)
    row, = call(tmp_path, capsys, "preview", "--id", "clock", "--first", "0.png",
                "--prompt", "Move.", "--mock-video", clip, "--frames", "4")["steps"]
    token = row["approval_token"]
    call(tmp_path, capsys, "submit", "--id", "clock", "--approve", token)
    assert call(tmp_path, capsys, "poll", "--id", "clock")["steps"][0]["state"] == "completed"
    path = tmp_path / "coip-vidu" / token / "sprites.json"
    original = json.loads(path.read_bytes())
    assert original["source_indices"] == [0, 1, 3, 4]
    for change in ({"span": [1, 4]}, {"frames": original["frames"][:-1]}, {"palette": ["#abcdef"]},
                   {"frames": original["frames"][::-1]},
                   {"source_indices": [0, 1, 2, 4]}, {"source_indices": [0, 1, 3, 5]}):
        path.write_text(json.dumps({**original, **change}))
        error = call(tmp_path, capsys, "export", "--id", "clock", "--out", "output", code=1)
        assert "sprite" in error["error"] and not (tmp_path / "output").exists()


def test_upgrade_resumes_only_byte_identical_legacy_result_before_saved_poll(tmp_path, capsys, clip, monkeypatch):
    inputs(tmp_path)
    row, = call(tmp_path, capsys, "preview", "--id", "upgrade", "--first", "0.png",
                "--prompt", "Move.", "--mock-video", clip)["steps"]
    token = row["approval_token"]
    call(tmp_path, capsys, "submit", "--id", "upgrade", "--approve", token)
    result_path = tmp_path / "coip-results" / f"{token}.json"
    poll_path = tmp_path / "coip-polls" / f"{token}.json"
    poll = ("poll", "--id", "upgrade")

    def crash_before_poll(self, compiled, result):
        legacy = result.model_copy(update={"sprite_manifest": None})
        result_path.parent.mkdir(exist_ok=True)
        result_path.write_bytes(legacy.canonical_json().encode())
        raise OSError("interrupted after writing a pre-upgrade receipt")

    with monkeypatch.context() as patch:
        patch.setattr(TokenHubVideoBackend, "_success", crash_before_poll)
        assert call(tmp_path, capsys, *poll)["steps"][0]["detail"] == "poll_interrupted"
    original = result_path.read_bytes()
    monkeypatch.setattr(TokenHubVideoBackend, "_vidu_clip", lambda *a: pytest.fail("repeated provider call"))
    result_path.write_bytes(original + b"\n")
    assert "immutable provider artifact" in call(tmp_path, capsys, *poll, code=1)["error"]
    assert not poll_path.exists() and result_path.read_bytes() == original + b"\n"
    result_path.write_bytes(original)
    assert call(tmp_path, capsys, *poll)["steps"][0]["state"] == "completed"
    assert poll_path.exists() and result_path.read_bytes() == original


def test_saved_sam_manifest_and_original_ack_recovery(tmp_path,capsys,clip,monkeypatch):
    inputs(tmp_path)
    row=call(tmp_path,capsys,"preview","--id","recover","--first","0.png","--prompt","Move.","--mock-video",clip)["steps"][0]
    submit=vidu_cli.LocalVideoFixture._submit
    def interrupt_after_ack(self,compiled):
        submit(self,compiled)
        raise TimeoutError()
    monkeypatch.setattr(vidu_cli.LocalVideoFixture,"_submit",interrupt_after_ack)
    assert call(tmp_path,capsys,"submit","--id","recover","--approve",row["approval_token"])["steps"][0]["state"]=="unknown"
    proof=Path("coip-acks")/(row["approval_token"]+".json")
    assert call(tmp_path,capsys,"recover","--id","recover","--proof",proof)["state"]=="submitted"
    assert call(tmp_path,capsys,"poll","--id","recover")["steps"][0]["state"]=="completed"
    manifest_path=tmp_path/"coip-vidu"/row["approval_token"]/"sprites.json"
    manifest=json.loads(manifest_path.read_bytes())
    Image.new("L",(32,24),255).save(tmp_path/"observed.png")
    maskref=FileRef.capture(tmp_path,Path("observed.png"))
    manifest["foreground_masks"]=[maskref.model_dump()]*5
    listing=tmp_path/"sam.json";listing.write_text(json.dumps(manifest))
    args=["export","--id","recover","--adaptive-key","--foreground-masks","sam.json","--out","delivery"]
    response=call(tmp_path,capsys,*args)
    assert response["sam_recommended_indices"]==[]
    assert json.loads((tmp_path/"delivery/manifest.json").read_bytes())["foreground_mask_sha256"]==[maskref.sha256]*5
    manifest["native_manifest"]["sha256"]="0"*64
    listing.write_text(json.dumps(manifest))
    assert "another native video" in call(tmp_path,capsys,*args,code=1)["error"]


def test_legacy_run_checks_numeric_target_witnesses_before_approval(tmp_path,capsys):
    inputs(tmp_path);full=frozen_plan(tmp_path,"Pull").model_dump(mode="json")
    full["choreography"]["keyframe_specs"][1:1]=[{"frame":2,"prop_xy":(13,6)},{"frame":5,"prop_xy":(4,8)}]
    plan=InteractionEventPlan.model_validate(full)
    ledger=ExperimentLedger(tmp_path/"ledger.db");ledger.record_plan(plan,tmp_path)
    trial=cli.Trial(trial_id="frozen",plan_sha256=plan.fingerprint(),primary=cli.BackendConfig(name="tokenhub_video",model="vidu-video-q3-turbo"),
                    steps=(cli.StepConfig(step_id="step",arm="coupled_merged",track="merged"),))
    (tmp_path/"trial.json").write_text(trial.canonical_json())
    raw,=trial.runner(tmp_path,ledger).preview()
    for opts in (["--preview"],["--approve",raw.approval_token]):
        assert cli.main(["--root",str(tmp_path),"run","trial.json",*opts])==3
        assert json.loads(capsys.readouterr().err)["orientation"][0]["expected_force"]=="push"
        assert not ledger.history(raw.request_id)
