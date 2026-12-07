"""Track E offline acceptance: independently known pixels, native timing, genuine receipts and CLI entry points."""
from contextlib import closing
from html.parser import HTMLParser
from io import BytesIO
import json
import base64
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys

import httpx
from PIL import Image
import pytest

from sprite_pipeline.coip import cli
from sprite_pipeline.coip.backends import load_backend
from sprite_pipeline.coip.contracts import BackendResult, FileRef, InteractionEventPlan
from sprite_pipeline.coip.evaluator import (Case, Clip, FrameEvidence, Landmark, Policy, Scorecard,
                                             attach_tracking, case_from_receipts, evaluate)
from sprite_pipeline.coip.ledger import ExperimentLedger, LedgerConflict, OriginalSubmission
from sprite_pipeline.coip.report import compare_heights, export_dashboard
from sprite_pipeline.coip.runner import ExperimentRunner, RunStep
from sprite_pipeline.coip.sam_bridge import Correction, Prompt, SamBridge, restore_hidden_prop, split_visible


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network call in the Track E suite")
    monkeypatch.setattr(socket,"getaddrinfo",forbidden)
    monkeypatch.setattr(socket.socket,"connect",forbidden)
    monkeypatch.setattr(socket.socket,"connect_ex",forbidden)
    monkeypatch.delenv("TOKENHUB_API_KEY",raising=False)
    monkeypatch.delenv("PIXELLAB_API_KEY",raising=False)


SIZE = (26,18)


def image(root, name, pixels, *, mode="RGBA", size=SIZE):
    im = Image.new(mode,size)
    for xy,v in pixels.items():
        im.putpixel(xy,v)
    path = root / (name+".png")
    im.save(path)
    return FileRef.capture(root,path)


def measured(x,y):
    return Landmark(state="visible",xy=(x,y))


def specimen(root, *, y=6, actor_rate=10., prop_rate=10., actor_n=6, prop_n=6, onset=1, first_contact=2,
             sustained=False):
    """Hand at x=10, target at x=13. Ground y=15; actor is two pixels above it on frame 3."""
    white = (240,240,240,255)
    prefix = f"g{y}"
    a = image(root,"actor",{(10,6):white,(5,15):white})
    p = image(root,prefix+"-object",{(13,y):(220,100,35,255)})
    stage = dict(width=26,height=18,ground_y=15,actor_rect=(0,0,12,18),prop_rect=(12,0,14,18))
    phases = []
    for label,lo,hi,active in (("reach",0,first_contact,False),("touch",first_contact,5,True),("end",5,6,sustained)):
        if hi > lo:
            phases.append(dict(phase_id=label,label=label,start_frame=lo,end_frame=hi,contact_active=active,
                               actor_motion="move",prop_motion="respond"))
    plan = InteractionEventPlan.model_validate({"spec":dict(event_id=prefix,prompt="touch the marker",actor_image=a,
                  prop_image=p,stage_width=26,stage_height=18,fps=10.,total_frames=6,interaction_kind="touch"),
                  "choreography":dict(stage=stage,actor_effector=dict(name="hand",xy=(10,6),source="visible"),
                  prop_target=dict(name="target",xy=(13,y),source="visible"),phases=phases,
                  contact_frame=first_contact,release_frame=None if sustained else 5,keyframe_specs=[])})
    ledger = ExperimentLedger(root/"ledger.db")
    ledger.record_plan(plan,root)
    backend = load_backend("fixture",root)
    rows, keys = {}, []
    for role,rate,n in (("actor",actor_rate,actor_n),("prop",prop_rate,prop_n)):
        key = f"{prefix}-{role}"
        req = plan.for_track(request_id=key,arm="coupled_dual_track",track=role,seed=7)
        compiled = backend.compile_request(req)
        ledger.reserve(compiled,allow_new=True)
        ledger.submitted(key,"job-"+key)
        frames = []
        for i in range(n):
            if role == "actor":
                foot = 13 if i==3 else 15
                ref = image(root,key+str(i),{(10,y):white,(5,foot):(80,110,200,255)})
                frames.append(FrameEvidence(image=ref,effector=measured(10,y),foot=measured(5,foot)))
            else:
                colour = (220,100 if i<onset else 200,35,255)
                ref = image(root,key+str(i),{(13,y):colour,(17,4):white})
                frames.append(FrameEvidence(image=ref,target=measured(13,y),responded=i>=onset))
        ledger.complete(BackendResult(request_id=key,provider_job_id="job-"+key,width=26,height=18,
                fps=rate,raw_frames=tuple(f.image for f in frames),effective_indices=tuple(range(n)),
                condition_report=compiled.condition_report,cost_usd=0),root)
        rows[role] = tuple(frames)
        keys.append(key)
    case = case_from_receipts(ledger,tuple(keys),call_limit=2)
    clips = tuple(c.model_copy(update={"frames":rows[c.track]}) for c in case.clips)
    return plan,ledger,case.model_copy(update={"clips":clips,"observation_source":"independent test pixel annotations"})


def edited(case, track, at, **values):
    clips = []
    for c in case.clips:
        if c.track == track:
            frames = list(c.frames)
            frames[at] = frames[at].model_copy(update=values)
            c = Clip.model_validate({**c.model_dump(),"frames":frames})
        clips.append(c)
    return case.model_copy(update={"clips":tuple(clips)})


@pytest.mark.parametrize("observable",[True, False])
def test_contact_comparison_uses_all_shared_hold_ticks_and_keeps_unknowns(tmp_path,observable):
    from sprite_pipeline.coip.evaluator import compare_contact_windows
    cards=[]
    for name,first,held in (("held",1,True),("released",2,False)):
        folder=tmp_path/name
        folder.mkdir()
        plan,ledger,case=specimen(folder,first_contact=first,sustained=held)
        if not observable:
            for tick in range(first,5):
                case=edited(case,"actor",tick,effector=Landmark(state="unknown"))
        # The pose on the final frame is independently visible and moves away from the receiving point.
        case=edited(case,"actor",5,effector=measured(5,15))
        card=evaluate(folder,ledger,case,Policy(actor_height_px=12))
        assert card.pre.metrics.planned_contact_frames==(5 if held else 3)
        if observable and held:
            assert card.pre.metrics.cpe > 3/12
        elif observable:
            assert card.pre.metrics.cpe == 3/12
        cards.append(card)
    for calibration in ("pre","post"):
        paired=compare_contact_windows(*cards,calibration=calibration)
        assert paired["common_offsets"]==[0,1,2]
        assert paired["unknown_pairs"]==(0 if observable else 3)
        assert paired["paired_visible_offsets"]==([0,1,2] if observable else [])
        assert paired["right_mean_px"]==(3 if observable else None)
    for name,card in zip(("left","right"),cards):
        (tmp_path/(name+".json")).write_text(card.model_dump_json(),encoding="utf-8")
    assert cli.main(["--root",str(tmp_path),"compare-contact","left.json","right.json","--out","paired.json"])==0
    assert json.loads((tmp_path/"paired.json").read_bytes())["pre"]["left_hold_windows"]==[[1,6]]


def test_hand_calculated_metrics_and_independent_denominators(tmp_path):
    plan,ledger,case = specimen(tmp_path)
    static = image(tmp_path,"static",{(13,6):255,(17,4):255},mode="L")
    reviewed = image(tmp_path,"reviewed",{(10,6):255},mode="L")
    zero = image(tmp_path,"none",{},mode="L")
    actor,prop = case.clips
    actor = actor.model_copy(update={"frames":[f.model_copy(update={"ownership_reviewed":reviewed,
                                "foreign_pixels":reviewed if i==3 else zero}) for i,f in enumerate(actor.frames)]})
    prop = prop.model_copy(update={"frames":tuple(f.model_copy(update={"static_visible":static}) for f in prop.frames),
                                   "static_reference":prop.frames[0].image})
    case = Case.model_validate({**case.model_dump(),"clips":[actor,prop]})
    score = evaluate(tmp_path,ledger,case,Policy(actor_height_px=12,contact_tolerance_px=2))
    m = score.pre.metrics
    assert m.cpe == pytest.approx(3/12) and m.par == pytest.approx(1/6)
    assert m.detachment_frames == m.visible_contact_frames == m.planned_contact_frames == 3
    assert m.reach_y_px == 6 and m.onset_offset_frames == -1 and m.foot_drift_px == 2
    assert m.static_region_drift == pytest.approx(5/12) and m.layer_bleed_ratio == pytest.approx(1/6)
    assert m.unknown_occlusion_ratio == 0 and score.post == score.pre
    assert score.report.source_sha256 == case.source_digest() and plan.spec.total_frames == len(score.pre.samples)
    assert Scorecard.model_validate_json(score.model_dump_json()) == score


@pytest.mark.parametrize("state", ["occluded","unknown","estimated","inferred"])
def test_unseen_contact_is_unknown_and_never_a_planned_or_interpolated_point(tmp_path,state):
    _,ledger,case = specimen(tmp_path)
    for i in (2,3,4):
        case = edited(case,"actor",i,effector=Landmark(state=state,xy=(10,6)))
    card = evaluate(tmp_path,ledger,case,Policy(actor_height_px=20,max_shift_px=2))
    assert card.pre.metrics.cpe is None and card.pre.metrics.detachment_frames is None
    assert card.pre.metrics.unknown_occlusion_ratio == 1 and card.pre.metrics.reach_y_px is None
    assert card.pre.metrics.visible_contact_frames == 0 and card.post == card.pre
    assert card.pre.metrics.static_region_drift is None and card.pre.metrics.layer_bleed_ratio is None


def test_faster_native_object_subframes_and_short_tail_are_not_clamped(tmp_path):
    _,ledger,case = specimen(tmp_path, prop_rate=20.,prop_n=10,onset=3)
    # One hidden object subframe in a tick with a visible first half.
    case = edited(case,"prop",5,target=Landmark(state="occluded"))
    score = evaluate(tmp_path,ledger,case,Policy(actor_height_px=10))
    rows = [s for s in score.pre.samples if s.tick==2]
    assert [s.prop_index for s in rows] == [4,5] and rows[1].target is None
    assert score.pre.metrics.visible_contact_frames == 2
    assert score.pre.metrics.unknown_occlusion_ratio == pytest.approx(1/3)
    assert score.pre.metrics.onset_offset_frames == -1 and score.pre.metrics.par == pytest.approx(1/5)
    assert score.pre.samples[-1].prop_index is None and score.pre.samples[-1].target is None


def test_unknown_prefix_or_no_observed_response(tmp_path):
    _,ledger,case = specimen(tmp_path,onset=3)
    case = edited(case,"prop",0,target=Landmark(state="unknown"),responded=None)
    m = evaluate(tmp_path,ledger,case,Policy(actor_height_px=10)).pre.metrics
    assert m.par is None and m.onset_offset_frames is None
    for i in range(6):
        case = edited(case,"prop",i,responded=False)
    m = evaluate(tmp_path,ledger,case,Policy(actor_height_px=10)).pre.metrics
    assert m.onset_offset_frames is None and m.par == 0


def test_two_passes_apply_real_budgeted_pixels_and_repair_is_independent(tmp_path):
    _,ledger,case = specimen(tmp_path,onset=3)
    policy = Policy(actor_height_px=10,max_shift_px=2,max_timing_frames=1)
    original = evaluate(tmp_path,ledger,case,policy)
    assert original.report.l1_shift_xy_px == (-2,0) and original.report.l1_timing_shift_frames == -1
    assert original.pre.metrics.cpe == pytest.approx(.3) and original.post.metrics.cpe == pytest.approx(.1)
    assert (original.pre.metrics.onset_offset_frames, original.post.metrics.onset_offset_frames) == (1,0)
    for passed, pos in ((original.pre,13),(original.post,11)):
        with Image.open(passed.samples[2].image.verify(tmp_path)) as im:
            assert im.getpixel((pos,6))[3] == 255
    new = image(tmp_path,"fixed",{(12,6):(220,200,35,255),(17,4):(240,240,240,255)})
    repair = edited(case,"prop",3,image=new,target=measured(12,6)).model_copy(update={"repair_of":case.source_digest()})
    scored = evaluate(tmp_path,ledger,case,policy,repaired=repair)
    assert (scored.pre,scored.post) == (original.pre,original.post)
    assert scored.repaired.metrics.cpe < scored.post.metrics.cpe
    assert scored.report.repaired_source_sha256 == repair.source_digest() != case.source_digest()
    with pytest.raises(ValueError,match="distinct"):
        evaluate(tmp_path,ledger,case,policy,repaired=case.model_copy(update={"repair_of":case.source_digest()}))


@pytest.mark.parametrize("which", ["clock","frame","result","subject","plan","file"])
def test_stale_frame_or_ledger_evidence_rejected(tmp_path,which):
    _,ledger,case = specimen(tmp_path)
    a,p = case.clips
    if which == "clock":
        a = a.model_copy(update={"boundaries":tuple(i*.2 for i in range(7))})
    if which == "frame":
        a = a.model_copy(update={"frames":tuple(reversed(a.frames))})
    if which == "result":
        a = a.model_copy(update={"result_sha256":"f"*64})
    if which == "subject":
        case = case.model_copy(update={"seed":-5})
    if which == "plan":
        case = case.model_copy(update={"plan_sha256":"d"*64})
    if which == "file":
        (tmp_path/a.frames[0].image.path).write_bytes(b"changed")
    with pytest.raises((ValueError,LedgerConflict)):
        evaluate(tmp_path,ledger,case.model_copy(update={"clips":(a,p)}),Policy(actor_height_px=10))


def test_invalid_ownership_does_not_count_transparency_as_clean_art(tmp_path):
    _,ledger,case = specimen(tmp_path)
    roi = image(tmp_path,"reviewed",{(10,6):255},mode="L")
    foreign = image(tmp_path,"outside",{(0,0):255},mode="L")
    bad = edited(case,"actor",0,ownership_reviewed=roi,foreign_pixels=foreign)
    with pytest.raises(ValueError,match="subsets"):
        evaluate(tmp_path,ledger,bad,Policy(actor_height_px=10))
    with pytest.raises(ValueError,match="denominator"):
        FrameEvidence(image=case.clips[0].frames[0].image,foreign_pixels=foreign)


def test_comparison_measures_actual_high_low_and_rejects_unmatched_controls(tmp_path):
    _,ledger,high = specimen(tmp_path,y=4)
    _,_,low = specimen(tmp_path,y=14)
    policy = Policy(actor_height_px=11)
    a,b = (evaluate(tmp_path,ledger,c,policy) for c in (high,low))
    comparison = compare_heights(a,b)
    assert comparison["target_delta_y_px"] == 10
    assert comparison["pre_calibration"] == {"reach_delta_y_px":10,"direction_matches":True}
    unknown = evaluate(tmp_path,ledger,edited(low,"actor",2,effector=Landmark(state="unknown")),policy)
    assert compare_heights(a,unknown)["pre_calibration"]["direction_matches"] is None
    with pytest.raises(ValueError):
        compare_heights(b,a)
    with pytest.raises(ValueError,match="matched"):
        compare_heights(a,evaluate(tmp_path,ledger,low,Policy(actor_height_px=12)))


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links=[]
    def handle_starttag(self,tag,attrs):
        self.links.extend(v for k,v in attrs if k in ("src","href"))


def test_report_is_portable_replayable_and_keeps_all_three_passes(tmp_path):
    _,ledger,case = specimen(tmp_path)
    case = case.model_copy(update={"observation_source":"manual <sample> & review"})
    pixel = image(tmp_path,"changed",{(11,6):(80,120,55,255)})
    repaired = edited(case,"actor",2,image=pixel,effector=measured(11,6),foot=None)
    repaired = repaired.model_copy(update={"repair_of":case.source_digest()})
    score = evaluate(tmp_path,ledger,case,Policy(actor_height_px=10),repaired=repaired)
    page = export_dashboard(tmp_path,ledger,Path("board"),[score])
    parser = Links()
    html = page.read_text(encoding="utf-8")
    parser.feed(html)
    assert "manual &lt;sample&gt; &amp; review" in html and "局部修复" in html
    assert set(parser.links)=={"sample-01.gif","dashboard.json"}
    with Image.open(page.parent/"sample-01.gif") as gif:
        assert gif.format=="GIF" and gif.n_frames>1
        assert sum(gif.seek(i) or gif.info["duration"] for i in range(gif.n_frames)) == 600
    bundle = json.loads((page.parent/"dashboard.json").read_bytes())
    assert bundle["samples"][0]["scorecard_sha256"] == score.fingerprint()
    assert len(bundle["samples"][0]["receipts"]) == 2
    assert export_dashboard(tmp_path,ledger,Path("board"),[score])==page
    (page.parent/"sample-01.gif").write_bytes(b"wrong")
    with pytest.raises(LedgerConflict,match="different publication"):
        export_dashboard(tmp_path,ledger,Path("board"),[score])


def test_split_preserves_only_visible_unambiguous_source_pixels():
    im=Image.new("RGBA",(5,1),(81,29,223,113))
    a,p = Image.new("L",im.size),Image.new("L",im.size)
    a.putdata([255,255,0,0,0]); p.putdata([0,255,255,0,0])
    split=split_visible(im,a,p)
    assert split.actor.getpixel((0,0)) == split.prop.getpixel((2,0)) == im.getpixel((0,0))
    assert split.actor.getpixel((1,0))[3] == split.prop.getpixel((1,0))[3] == 0
    assert split.unresolved.tobytes() == bytes([0,255,0,255,255])
    with pytest.raises(ValueError,match="binary"):
        split_visible(im,Image.new("L",im.size,120),p)


def test_hidden_prop_fill_is_a_separate_copy_with_exact_attribution():
    im=Image.new("RGBA",(5,1),(81,29,223,255))
    im.putpixel((1,0),(88,22,31,100))
    a,p=Image.new("L",im.size),Image.new("L",im.size)
    a.putdata([255,255,0,255,0]); p.putdata([0,0,255,255,0])
    split=split_visible(im,a,p)
    donor=Image.new("RGBA",im.size,(71,83,115,255))
    fixed,applied=restore_hidden_prop(split,donor,Image.new("L",im.size,255))
    assert applied.tobytes()==bytes([255,0,0,0,0])
    assert fixed.getpixel((0,0))==donor.getpixel((0,0)) and split.prop.getpixel((0,0))[3]==0


@pytest.fixture
def worker(tmp_path,monkeypatch):
    bridge=SamBridge(tmp_path,runtime=tmp_path/"runtime")
    for f in (bridge.python,bridge.weights):
        f.parent.mkdir(parents=True,exist_ok=True)
        f.touch()
    seen=[]
    def invoke(args,**opts):
        assert Path(args[0]) == bridge.python and Path(args[2]).name=="worker.py"
        assert opts["env"]["HF_HUB_OFFLINE"]=="1"
        operation=args[3]
        job=json.loads(Path(args[-1]).read_bytes())
        seen.append((operation,job))
        dest=Path(job["output"])
        dest.mkdir()
        def records(source,sub,parts):
            with Image.open(source) as im:
                alpha=im.convert("RGBA").getchannel("A")
            results=[]
            for p in parts:
                path=dest/sub/(p["id"]+".png")
                path.parent.mkdir(exist_ok=True)
                alpha.save(path)
                ref=FileRef.capture(dest,path)
                results.append(dict(id=p["id"],file=ref.path,sha256=ref.sha256,area=alpha.histogram()[255],
                                    centroid=[10,6],state="proposed" if operation=="segment" else "estimated"))
            return results
        data=dict(version=1,operation=operation,width=SIZE[0],height=SIZE[1],weights_sha256=job["weights_sha256"],
                  source_unchanged=True,paid_calls=0)
        if operation=="segment":
            data.update(source_sha256=job["source_sha256"],semantics_origin=job["semantics_origin"],
                        parts=records(job["source"],"",job["parts"]))
        else:
            rows=[]
            for i,f in enumerate(job["frames"]):
                parts=records(f["path"],str(i),job["parts"])
                for correction in job["corrections"]:
                    if correction["frame_index"]==i:
                        parts[0].update(state=correction["state"],centroid=None)
                rows.append(dict(frame_index=i,source_sha256=f["sha256"],parts=parts))
            data.update(reference=job["reference"],source_frames=job["frames"],frames=rows,
                        reference_parts=job["parts"],context_excluded_from_playback=True,context_frame_count=1,
                        fps=job["fps"],corrections=job["corrections"])
        (dest/"receipt.json").write_text(json.dumps(data),encoding="utf-8")
        return subprocess.CompletedProcess(args,0,stdout=b"{}",stderr=b"")
    monkeypatch.setattr(subprocess,"run",invoke)
    return bridge,seen


def test_sam_worker_receipts_bind_tracking_to_frames_and_only_reviewed_points_score(tmp_path,worker):
    _,ledger,case=specimen(tmp_path)
    actor,prop=case.clips
    sources=tuple(f.image for f in actor.frames)
    bridge,seen=worker
    parts=bridge.segment(sources[0],(Prompt(id="hand",points=((10,6),),labels=(1,)),),semantics_origin="verified test point")
    track=bridge.track(parts,sources,10,corrections=(Correction(frame_index=3,part_id="hand",state="occluded"),))
    assert [s for s,_ in seen]==["segment","track"] and track.frames[3][0].centroid is None
    observed=attach_tracking(tmp_path,actor,track,part_id="hand",landmark="effector",stage_size=SIZE,reviewed_points={2:(10,6)})
    card=evaluate(tmp_path,ledger,case.model_copy(update={"clips":(observed,prop)}),Policy(actor_height_px=10))
    assert [observed.frames[i].effector.state for i in (2,3,4)]==["visible","occluded","estimated"]
    assert card.pre.metrics.visible_contact_frames==1 and card.pre.metrics.cpe==pytest.approx(.3)
    with pytest.raises(ValueError,match="visible"):
        attach_tracking(tmp_path,actor,track,part_id="hand",landmark="effector",stage_size=SIZE,reviewed_points={3:(10,6)})
    with pytest.raises(ValueError,match="exact"):
        attach_tracking(tmp_path,prop,track,part_id="hand",landmark="target",stage_size=SIZE)
    (tmp_path/track.frames[0][0].mask.path).write_bytes(b"changed")
    with pytest.raises(ValueError,match="changed"):
        track.verified(tmp_path)


def test_sam_rejects_outside_prompt_and_missing_local_runtime(tmp_path,worker):
    bridge,seen=worker
    ref=image(tmp_path,"source",{(1,1):(200,100,10,255)})
    with pytest.raises(ValueError,match="outside"):
        bridge.segment(ref,(Prompt(id="tip",points=((40,4),),labels=(1,)),),semantics_origin="manual")
    with pytest.raises(FileNotFoundError,match="local"):
        SamBridge(tmp_path,runtime=tmp_path/"absent").segment(ref,(Prompt(id="tip",box=(0,0,2,2)),),semantics_origin="manual")
    assert seen==[]


def test_cli_download_allowlist_authorization_and_resume_only_get(tmp_path):
    # Keep this at the real runner/adapter boundary where allowlist errors become poll_interrupted.
    plan,ledger,_=specimen(tmp_path)
    original=plan.spec.actor_image.read_bytes(tmp_path)
    calls=[]
    def handler(r):
        calls.append(r.method)
        if r.method=="POST":
            return httpx.Response(200,json={"request_id":"receipt","data":[{"url":"https://cdn.example.test/p?sig=private"}]})
        assert "authorization" not in r.headers
        return httpx.Response(200,content=original)
    def runner(hosts):
        backend=load_backend("tokenhub_image",tmp_path,transport=httpx.MockTransport(handler),api_key="test",download_hosts=hosts)
        return ExperimentRunner(tmp_path,ledger,plan,backend,trial_id="recover-media",steps=(
            RunStep("key","isolated","actor",keyframe_at=0),))
    r=runner(())
    row,=cli.run_status(r)["steps"]
    assert row["state"]=="authorization_required" and "--approve" in row["hint"] and not calls
    row,=cli.run_status(r,approvals=(row["approval_token"],))["steps"]
    assert row["state"]=="submitted" and "download_hosts" in row["hint"] and calls==["POST"]
    assert "private" not in json.dumps(row)
    row,=cli.run_status(runner(("cdn.example.test",)))["steps"]
    assert row["state"]=="completed" and calls==["POST","GET"]


def test_cli_reconcile_needs_original_proof_in_same_trial(tmp_path,monkeypatch,capsys):
    plan,ledger,_=specimen(tmp_path)
    posts=[]
    def lost(r):
        posts.append(r.method)
        raise httpx.ReadTimeout("lost",request=r)
    backend=load_backend("tokenhub_image",tmp_path,api_key="test",transport=httpx.MockTransport(lost))
    monkeypatch.setattr(cli.BackendConfig,"load",lambda *_:backend)
    trial=cli.Trial(trial_id="lost",plan_sha256=plan.fingerprint(),primary=cli.BackendConfig(name="tokenhub_image"),
                    steps=(cli.StepConfig(step_id="key",arm="isolated",track="prop",keyframe_at=0),))
    (tmp_path/"trial.json").write_text(trial.model_dump_json())
    base=["--root",str(tmp_path)]
    assert cli.main(base+["run","trial.json","--preview"])==0
    r=json.loads(capsys.readouterr().out)["steps"][0]
    assert cli.main(base+["run","trial.json","--approve",r["approval_token"]])==0
    u=json.loads(capsys.readouterr().out)["steps"][0]
    assert u["state"]=="unknown" and "recover" in u["hint"] and posts==["POST"]
    proof=OriginalSubmission(request_id=u["request_id"],compiled_sha256=u["approval_token"],
                             backend_name="tokenhub_image",provider_job_id="original-job")
    path=tmp_path/"proof.json"
    path.write_text(proof.model_copy(update={"request_id":"other"}).model_dump_json())
    cmd=base+["recover","trial.json",u["request_id"],"proof.json"]
    assert cli.main(cmd)==1 and "error" in json.loads(capsys.readouterr().err)
    path.write_text(proof.model_dump_json())
    assert cli.main(cmd)==cli.main(cmd)==0 and posts==["POST"]
    assert ledger.history(u["request_id"])[-1].recovery_proof==FileRef.capture(tmp_path,path)


def test_cli_plan_uses_mock_and_returns_same_original_plan_on_reopen(tmp_path,capsys):
    original,ledger,_=specimen(tmp_path)
    (tmp_path/"spec.json").write_text(original.spec.canonical_json())
    reply=original.choreography.model_dump(mode="json")
    reply["keyframe_specs"]=[{"frame":2,"actor_xy":[13,6],"prop_xy":[13,6]}]
    (tmp_path/"reply.json").write_text(json.dumps(reply))
    cmd=["--root",str(tmp_path),"plan","spec.json","--id","offline-model","--reply","reply.json"]
    assert cli.main(cmd)==0
    result=json.loads(capsys.readouterr().out)
    assert result["receipt"]["source"]=="mock" and ledger.plan(result["plan_sha256"]).spec==original.spec
    assert cli.main(cmd)==0 and json.loads(capsys.readouterr().out)==result


def test_interpolation_cli_scores_complete_playback_and_generated_only_frames(tmp_path,monkeypatch):
    original,ledger,_=specimen(tmp_path)
    a=image(tmp_path,"anchor",{(10,6):(90,19,80,255),(11,6):(200,91,77,255)},size=(128,128))
    g=image(tmp_path,"middle",{(5,6):(90,19,80,255),(13,6):(200,91,77,255)},size=(128,128))
    data=original.model_dump()
    data["spec"].update(stage_width=128,stage_height=128,total_frames=7,actor_image=a,prop_image=a)
    c=data["choreography"]
    c["stage"].update(width=128,height=128)
    c.update(contact_frame=0,release_frame=None,phases=[dict(c["phases"][1],start_frame=0,end_frame=7)],
             keyframe_specs=[dict(frame=i,merged_image=a) for i in (0,3,6)])
    plan=InteractionEventPlan.model_validate(data)
    ledger.record_plan(plan,tmp_path)
    posts=[]
    encoded=base64.b64encode(g.read_bytes(tmp_path)).decode()
    def handler(r):
        posts.append(r.method)
        return httpx.Response(200,json={"images":[encoded,encoded],"cost_usd":0.03})
    def adapter(cfg,root,hosts):
        return load_backend("pixellab",root,api_key="test",transport=httpx.MockTransport(handler),
                            route=cfg.route,span=cfg.span)
    monkeypatch.setattr(cli.BackendConfig,"load",adapter)
    configs=[cli.BackendConfig(name="pixellab",route="interpolation-v2",span=s) for s in ((0,4),(3,7))]
    steps=tuple(cli.StepConfig(step_id=f"s{i}",arm="coupled_merged",track="merged",backend=b)
                for i,b in enumerate(configs))
    trial=cli.Trial(trial_id="segments",plan_sha256=plan.fingerprint(),primary=configs[0],steps=steps)
    runner=trial.runner(tmp_path,ledger)
    runner.advance(approvals=[s.approval_token for s in runner.preview()])
    case=cli.trial_case(tmp_path,ledger,trial,"coupled_merged")
    assert posts==["POST","POST"] and len(case.clips[0].segment_ids)==2
    for i,o in enumerate(case.clips[0].origins):
        x,y=(5,13) if o.kind=="generated" else (10,11)
        case=edited(case,"merged",i,effector=measured(x,6),target=measured(y,6))
    score=evaluate(tmp_path,ledger,case,Policy(actor_height_px=10),playback_reader=cli.segment_playback)
    assert score.pre.metrics.cpe==pytest.approx(.5) and score.pre.generated_only_cpe==pytest.approx(.8)
    assert (score.pre.metrics.visible_contact_frames,score.pre.generated_visible_contact_frames)==(7,4)
    page=export_dashboard(tmp_path,ledger,Path("interpolated"),[score],playback_reader=cli.segment_playback)
    assert len(json.loads((page.parent/"dashboard.json").read_bytes())["samples"][0]["receipts"])==2
    with pytest.raises(ValueError,match="complete event"):
        cli.segment_playback(tmp_path,ledger,(case.clips[0].segment_ids[0],))


def test_report_includes_unscored_failed_sibling_and_detects_budget_tampering(tmp_path):
    plan,ledger,_=specimen(tmp_path)
    good=load_backend("fixture",tmp_path)
    bad=load_backend("tokenhub_image",tmp_path,api_key="test",
                     transport=httpx.MockTransport(lambda _:httpx.Response(422)))
    steps=(RunStep("actor","isolated","actor"),RunStep("prop","isolated","prop"),
           RunStep("other","text_only","actor",bad,keyframe_at=0))
    runner=ExperimentRunner(tmp_path,ledger,plan,good,trial_id="with-failure",steps=steps)
    rows=runner.advance(approvals=[runner.preview()[-1].approval_token])
    assert rows[-1].state=="failed"
    case=case_from_receipts(ledger,tuple(r.request_id for r in rows[:2]),call_limit=2)
    score=evaluate(tmp_path,ledger,case,Policy(actor_height_px=10))
    board=export_dashboard(tmp_path,ledger,Path("with-failure"),[score])
    design=json.loads((board.parent/"dashboard.json").read_bytes())["trials"][0]
    assert design["steps"][-1]["state"]=="failed" and design["steps"][-1]["reason"]=="provider_rejected"
    edited_score=evaluate(tmp_path,ledger,case.model_copy(update={"call_limit":100}),Policy(actor_height_px=10))
    with pytest.raises(LedgerConflict,match="budget"):
        export_dashboard(tmp_path,ledger,Path("wrong-limit"),[edited_score])


def test_actual_cli_drill_and_separate_subcommands(tmp_path):
    def run(*args):
        # Each call opens the same on-disk ledger in a new interpreter, without importing the CLI in the driver.
        done=subprocess.run([sys.executable,"-B","-m","sprite_pipeline.coip.cli","--root",str(tmp_path),*args],
                            check=True,capture_output=True,encoding="utf-8",timeout=120)
        return json.loads(done.stdout)
    manifest=run("demo","--out","board")
    assert (manifest["measured_cases"],manifest["matched_pairs"],manifest["external_calls"],manifest["paid_calls"])==(16,8,0,0)
    data=json.loads((tmp_path/"board/dashboard.json").read_bytes())
    assert len(data["samples"])==16 and len(data["comparisons"])==8
    assert len(data["trials"])==4 and sum(len(t["steps"]) for t in data["trials"])==28
    for pair in data["comparisons"]:
        coupled=pair["arm"].startswith("coupled")
        assert pair["pre_calibration"]["direction_matches"] is coupled
        assert pair["pre_calibration"]["reach_delta_y_px"]==(15 if coupled else 0)
    assert len(list((tmp_path/"board").glob("*.gif")))==24
    prefix="demo/high-fixture-"
    preview=run("run",prefix+"trial.json","--preview")
    assert len(preview["steps"])==7 and {s["state"] for s in preview["steps"]}=={"completed"}
    arm="coupled_dual_track"
    run("eval","--trial",prefix+"trial.json","--arm",arm,"--template","--out","blank.json")
    blank=Case.model_validate_json((tmp_path/"blank.json").read_bytes())
    assert all(f.effector is None and f.target is None for c in blank.clips for f in c.frames)
    run("eval","--case",prefix+arm+"-case.json","--policy","demo/policy.json","--out","copy.json")
    assert json.loads((tmp_path/"copy.json").read_bytes())==json.loads((tmp_path/(prefix+arm+"-score.json")).read_bytes())
    one=run("report","copy.json","--out","single")
    two=run("compare","copy.json","demo/low-fixture-"+arm+"-score.json","--out","pair")
    assert Path(one["dashboard"]).is_file() and Path(two["dashboard"]).is_file()
    with closing(sqlite3.connect(tmp_path/"ledger.db")) as db:
        assert db.execute("SELECT count(*) FROM requests").fetchone()==(28,)
