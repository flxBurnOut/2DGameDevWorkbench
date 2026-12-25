"""Local COIP study CLI. Use --root for the experiment containing the immutable input files and ledger."""
from __future__ import annotations

import argparse
import base64
from dataclasses import asdict
import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from typing import Literal
from uuid import uuid4

import httpx
from PIL import Image, ImageDraw
from pydantic import StrictBool, StrictInt, TypeAdapter, ValidationError

from ..jsonio import inside
from .backends import _blob, _publish, load_backend
from .backends.pixellab import assemble_interpolation
from .backends.tokenhub_image import ImageModel
from .backends.tokenhub_video import VIDU, Palette, VideoModel
from .contracts import (Arm, Contract, Count, FileRef, Hash, Id, InteractionEventPlan, InteractionEventSpec, Size, Track)
from .contact import ContactAnchor
from .evaluator import (Case, Clip, FrameEvidence, FrameOrigin, Landmark, Policy, Scorecard, attach_tracking,
                        case_from_receipts, compare_contact_windows, evaluate)
from .ledger import ExperimentLedger, LedgerConflict, OriginalSubmission
from .planner import PartGuide, plan_event, plan_structured_event
from .gates import GateCase
from .prompt_compiler import MotionProgram
from .report import export_dashboard
from .runner import ExperimentRunner, RunStep
from .sam_bridge import Prompt, SamBridge, split_visible
from .vlm import TokenHubVLM
from . import vidu_cli
from .vidu_export import PlateSeparationError
from .orientation import FacingConflict, check_phases


class BackendConfig(Contract):
    name: Literal["fixture","offline_video","pixellab","tokenhub_image","tokenhub_video"]
    model: ImageModel | VideoModel | None = None
    route: str | None = None
    span: tuple[int,int] | None = None
    frame_index: Count | None = None
    response_delay_frames: int | None = None
    drift_x_px: int | None = None
    download_hosts: tuple[str,...] = ()
    motion_program: FileRef | None = None
    max_in_flight: Size | None = None
    duration: StrictInt | None = None
    resolution: Literal["540p","720p","1080p"] | None = None
    audio: StrictBool | None = None
    min_short_side: Size | None = None
    key_tolerance: Count | None = None
    palette: Palette = None

    def load(self, root, hosts):
        vidu = self.name=="tokenhub_video" and self.model==VIDU
        if self.max_in_flight is not None and self.name != "pixellab" and not vidu:
            raise ValueError("max_in_flight requires PixelLab or Vidu")
        if self.model is not None and not (vidu or (self.name=="tokenhub_image" and self.model!=VIDU)):
            raise ValueError("model does not belong to the selected backend")
        if not vidu and any(v is not None for v in (self.duration,self.resolution,self.audio,self.min_short_side,
                                                    self.key_tolerance,self.palette)):
            raise ValueError("video processing options require the Vidu model")
        options = self.model_dump(exclude={"name","download_hosts","motion_program"}, exclude_none=True)
        if self.motion_program is not None:
            if self.name not in ("pixellab","tokenhub_image") and not vidu:
                raise ValueError("this backend does not accept a structured motion program")
            options["motion_program"] = MotionProgram.model_validate_json(self.motion_program.read_bytes(root))
        if self.name in ("tokenhub_image","tokenhub_video","offline_video"):
            options["download_hosts"] = (*self.download_hosts,*hosts)
        if self.name == "offline_video":
            return load_backend("tokenhub_video", root, transport=_local_video(root), **options)
        return load_backend(self.name,root,**options)


class StepConfig(Contract):
    step_id: Id
    arm: Arm
    track: Track
    backend: BackendConfig | None = None
    keyframe_at: Count | None = None
    anchors_from: tuple[str,...] = ()
    after: tuple[str,...] = ()


class Trial(Contract):
    trial_id: Id
    plan_sha256: Hash
    primary: BackendConfig
    seed: int | None = None
    max_billable_calls_per_arm: Count = 2
    steps: tuple[StepConfig,...] | None = None

    def runner(self, root: Path, ledger: ExperimentLedger, hosts=()) -> ExperimentRunner:
        steps = tuple(RunStep(**s.model_dump(exclude={"backend"}), backend=s.backend.load(root,hosts) if s.backend else None)
                      for s in self.steps) if self.steps is not None else None
        return ExperimentRunner(root,ledger,ledger.plan(self.plan_sha256),self.primary.load(root,hosts),trial_id=self.trial_id,
                                seed=self.seed,max_billable_calls_per_arm=self.max_billable_calls_per_arm,steps=steps)


def _read(root, path, model):
    return model.model_validate_json(inside(root,root/path).read_bytes())


def _save(root, path, data):
    dest = inside(root,root/path)
    value = data.model_dump(mode="json") if isinstance(data,Contract) else data
    payload = json.dumps(value,ensure_ascii=False,sort_keys=True,indent=2,allow_nan=False)+"\n"
    if dest.exists():
        if json.loads(dest.read_bytes()) != json.loads(payload):
            raise LedgerConflict("destination contains different evidence; choose a fresh output name")
    else:
        _publish(root,dest.relative_to(root).as_posix(),payload.encode())
    return dest


def run_status(runner: ExperimentRunner, *, preview=False, approvals=(), poll=True) -> dict:
    rows = runner.preview() if preview else runner.advance(approvals=approvals, poll=poll)
    output = []
    for row in rows:
        backend = row.compiled.condition_report.backend_name if row.compiled else None
        hint = None
        if row.state == "authorization_required":
            hint = "核对本笔条件后，用 --approve 加本笔 approval_token 授权。"
        elif row.state == "waiting_for_capacity":
            hint = "在途作业已满，本笔尚未提交。先查询已受理作业；有空位后可用本笔原授权指纹提交。"
        elif row.state in ("reserved","unknown"):
            hint = "核对原服务的作业记录。取得原始确认凭证后使用 recover 对账；没有凭证时保留当前回执。"
        elif row.detail == "poll_interrupted":
            hint = "原作业已提交。恢复服务后再次 run 会查询原作业。"
            if backend in ("tokenhub_image","tokenhub_video"):
                hint += " 若结果是下载链接，请核对已信任的精确主机名，补配 download_hosts 或 --download-host 后恢复读取。"
        elif row.state == "submitted":
            hint = "原作业仍在处理，可再次 run 查询。"
        elif row.state == "failed":
            hint = "原失败回执与已返回样本已保留。"
        elif row.state in ("waiting_for_inputs","blocked"):
            hint = "先核对列出的前置步骤。"
        output.append({"step":row.step_id,"request_id":row.request_id,"state":row.state,"detail":row.detail,
                       "reason":row.receipt.reason if row.receipt else None,"job_id":row.receipt.job_id if row.receipt else None,
                       "approval_token":row.approval_token,"hint":hint,
                       "conditions":row.compiled.condition_report.model_dump(mode="json") if row.compiled else None})
    return {"steps":output,"usage":{arm:{**asdict(u),"total_usd":u.total_usd} for arm,u in runner.usage().items()}}


def recover(root, ledger, trial, key, path):
    statuses = trial.runner(root,ledger).preview()
    row = next((s for s in statuses if s.request_id == key),None)
    return recover_step(root,ledger,row,key,path)


def _vidu_checks(root, trial, runner, preview, approvals):
    """Check only eligible, unsubmitted coupled Vidu projections. Original receipts are always pollable."""
    configs = {s.step_id:s.backend for s in trial.steps or () if s.backend}
    reports = {}
    if not any(c.model==VIDU for c in (trial.primary,*configs.values())):
        return reports
    for row in runner.preview():
        cfg = configs.get(row.step_id,trial.primary)
        if cfg.model!=VIDU or row.receipt or not row.compiled or not (preview or row.approval_token in approvals):
            continue
        req = row.compiled.request
        if req.choreography is not None:
            program = MotionProgram.model_validate_json(cfg.motion_program.read_bytes(root)) if cfg.motion_program else None
            reports[row.step_id] = check_phases(runner.ledger.plan(req.plan_sha256),overrides={},program=program,span=cfg.span)
    return reports


def recover_step(root, ledger, row, key, path):
    if not row or row.compiled is None or row.receipt is None:
        raise ValueError("request does not belong to this trial or has no original reservation")
    ref = FileRef.capture(root,root/path)
    proof = OriginalSubmission.model_validate_json(ref.read_bytes(root))
    if (proof.request_id,proof.compiled_sha256,proof.backend_name) != (
            key,row.compiled.fingerprint(),row.compiled.condition_report.backend_name):
        raise LedgerConflict("original acknowledgement does not match this compiled request")
    if row.state in ("reserved","unknown"):
        receipt = ledger.reconcile(key,ref,root)
    elif row.receipt.job_id == proof.provider_job_id:
        receipt = row.receipt
    else:
        raise LedgerConflict("the original job or receipt state does not match")
    return {"request_id":key,"job_id":receipt.job_id,"state":receipt.state,"hint":"原始回执已核对。使用 run 查询该作业。"}


def segment_playback(root, ledger, ids):
    """Delegate interpolation assembly to Track C. The evaluator receives a complete, proven playback clock."""
    playback = assemble_interpolation(root,ledger,ids)
    requests = [ledger.request(k) for k in ids]
    results = [ledger.result(k) for k in ids]
    req = requests[0].request
    if len(playback) != req.target_frames:
        raise ValueError("segment receipts do not cover the complete event")
    digest = hashlib.sha256(json.dumps([r.fingerprint() for r in results]).encode()).hexdigest()
    return (" + ".join(r.backend_variant for r in requests),
            Clip(track=req.track,request_id=ids[0],segment_ids=ids,result_sha256=digest,fps=results[0].fps,
                 frames=tuple(FrameEvidence(image=f.ref) for f in playback),
                 origins=tuple(FrameOrigin(kind=f.origin,raw_index=f.raw_index,request_id=f.request_id) for f in playback)))


def trial_case(root, ledger, trial, arm):
    """Select completed event tracks, excluding prerequisite stills and retaining interpolation origins."""
    runner = trial.runner(root,ledger)
    rows = runner.preview()
    configs = {s.step_id:s for s in trial.steps or ()}
    chosen = {}
    for row in rows:
        config = configs.get(row.step_id)
        role_arm = config.arm if config else (row.compiled.request.arm if row.compiled else row.step_id.rsplit("-",1)[0])
        if role_arm != arm or (config and config.keyframe_at is not None):
            continue
        if row.state != "completed":
            raise ValueError(f"step {row.step_id} is {row.state}; the complete arm is required")
        cfg = config.backend if config and config.backend else trial.primary
        if cfg.name == "tokenhub_image":
            raise ValueError("a prerequisite still alone is not an event playback")
        track = row.compiled.request.track
        chosen.setdefault(track,[]).append((row,cfg))
    selections = []
    for entries in chosen.values():
        if all(cfg.name=="pixellab" and cfg.route=="interpolation-v2" for _,cfg in entries):
            selections.append(tuple(r.request_id for r,_ in entries))
        elif len(entries) == 1:
            row,cfg = entries[0]
            if cfg.span is not None and cfg.span != (0,row.compiled.request.target_frames):
                raise ValueError("partial draw span is missing a complete event clock")
            selections.append(row.request_id)
        else:
            raise ValueError("multiple draws require an unambiguous full-event playback")
    return case_from_receipts(ledger,tuple(selections),call_limit=trial.max_billable_calls_per_arm,root=root,
                              playback_reader=segment_playback)


# These colours belong exclusively to the synthetic CLI drill. Real assets require independent observations.
_HAND, _SOLE = (245,73,148), (63,171,223)
_REST, _ACTIVE = (159,93,49), (250,193,85)


def _mark(im, colours):
    positions = [(x,y) for y in range(im.height) for x in range(im.width)
                 if (p:=im.getpixel((x,y)))[3] and p[:3] in colours]
    if not positions:
        return None
    xs,ys = zip(*positions)
    return (min(xs)+max(xs))//2,(min(ys)+max(ys))//2


def _pose(size, hand=None, handle=None, *, active=False, sole=None):
    im = Image.new("RGBA",size)
    draw = ImageDraw.Draw(im)
    if handle is not None:
        x,y = handle
        if size[0] >= 32 and size[1] >= 16:
            left,top,right,bottom = int(size[0]*.64),3,size[0]-5,size[1]-5
            draw.rectangle((left,top,right,bottom),fill=(68,53,48,255),outline=(115,88,67,255))
            draw.rectangle((left+2+int(active),top+2,right-2,bottom-2),fill=(103,78,57,255))
        draw.rectangle((x-2,y-2,x+2,y+2),fill=(*(_ACTIVE if active else _REST),255))
    if sole is not None:
        sx,sy = sole
        draw.rectangle((sx-2,sy-18,sx+3,sy-13),fill=(151,164,193,255))
        draw.rectangle((sx-3,sy-12,sx+3,sy-5),fill=(73,100,143,255))
        draw.line((sx-2,sy-5,sx-3,sy-1),fill=(79,96,123,255),width=2)
        draw.line((sx+2,sy-5,sx,sy-1),fill=(79,96,123,255),width=2)
        if hand is not None:
            draw.line((sx+2,sy-11,*hand),fill=(147,152,182,255),width=2)
        draw.point(sole,fill=(*_SOLE,255))
    if hand is not None:
        draw.point(hand,fill=(*_HAND,255))
    return im


def _decode_uri(uri):
    with Image.open(BytesIO(base64.b64decode(uri.split(",",1)[1],validate=True))) as im:
        return im.convert("RGBA")


def _local_video(root):
    """Mock the second adapter at its wire boundary, using only the actual transmitted conditions."""
    def handler(req):
        jobs = inside(root,root/"offline-video-jobs")
        jobs.mkdir(exist_ok=True)
        if req.method == "GET":
            job = req.url.path.rsplit("/",1)[-1]
            data = inside(jobs,jobs/(job+".mkv")).read_bytes()
            return httpx.Response(200,json={"job_id":job,"status":"succeeded","cost_usd":0,
                                            "video_b64":base64.b64encode(data).decode()})
        wire = json.loads(req.content)
        first = _decode_uri(wire["first_frame"])
        last = _decode_uri(wire["last_frame"]) if wire.get("last_frame") else first
        size, n, rate = (wire["width"],wire["height"]),wire["frames"],wire["fps"]
        if not 1 <= n <= 128 or max(size) > 512 or first.size != size or last.size != size:
            return httpx.Response(422)
        a,p,sole = _mark(first,[_HAND]),_mark(first,[_REST,_ACTIVE]),_mark(first,[_SOLE])
        if a is None and p is None:
            return httpx.Response(422)  # This offline transport renders diagnostic markers only.
        goal = _mark(last,[_HAND]) if wire.get("last_frame") else (round(.7*size[0]),size[1]//2)
        pg = _mark(last,[_REST,_ACTIVE]) if p else None
        contact, response = max(1,n//3), min(n-1,n//3+2)
        def interpolate(start,end,t):
            if start is None:
                return None
            return tuple(round(x+(y-x)*t) for x,y in zip(start,end or start))
        frames = [_pose(size,interpolate(a,goal,min(1,i/contact)),interpolate(p,pg,float(i>=response)),
                        active=i>=response,sole=sole).tobytes() for i in range(n)]
        job = uuid4().hex
        subprocess.run(["ffmpeg","-nostdin","-v","error","-protocol_whitelist","pipe","-f","rawvideo",
                        "-pixel_format","rgba","-video_size",f"{size[0]}x{size[1]}","-framerate",str(rate),
                        "-i","pipe:0","-c:v","ffv1","-threads","1","-pix_fmt","bgra",str(jobs/(job+".mkv"))],
                       input=b"".join(frames),capture_output=True,timeout=45,check=True)
        return httpx.Response(202,json={"job_id":job})
    return httpx.MockTransport(handler)


def _media(root,im):
    out = BytesIO()
    im.save(out,format="PNG")
    return _blob(root,out.getvalue(),"png")


def _demo_planner(req):
    content = json.loads(req.content)["messages"][1]["content"]
    brief = json.loads(content[0]["text"])
    a,p = (_decode_uri(content[i]["image_url"]["url"]) for i in (2,4))
    hand,handle,sole = _mark(a,[_HAND]),_mark(p,[_REST]),_mark(a,[_SOLE])
    w,h = a.size
    n = brief["total_frames"]
    t = n//3
    phases = [("reach",0,t,False,"reach forward","hold position"),("contact",t,t+2,True,"grip","begin opening"),
              ("hold",t+2,n,True,"maintain grip","remain open")]
    draft = dict(stage=dict(width=w,height=h,actor_rect=(0,0,w//2,h),prop_rect=(w//2,0,w-w//2,h),ground_y=sole[1]),
                 actor_effector=dict(name="hand",xy=hand,source="visible"),prop_target=dict(name="handle",xy=handle,source="visible"),
                 contact_frame=t,phases=[dict(phase_id=name,label=name,start_frame=s,end_frame=e,contact_active=c,
                 actor_motion=am,prop_motion=pm) for name,s,e,c,am,pm in phases],release_frame=None,
                 keyframe_specs=[dict(frame=t,actor_xy=handle,prop_xy=handle),
                                 dict(frame=n-1,actor_xy=(handle[0]+2,handle[1]),prop_xy=(handle[0]+2,handle[1]))])
    return httpx.Response(200,json={"usage":{"usd":0},"choices":[{"finish_reason":"stop","message":{"role":"assistant",
                                          "content":json.dumps(draft)}}]})


def _diagnostic_observations(root,case,plan):
    clips = []
    if case.backend_name == "fixture":
        def code(role,ref):
            return hashlib.sha256(f"{role}/{ref.sha256}/{case.seed}".encode()).digest()
        ac,pc = code("actor",plan.spec.actor_image),code("prop",plan.spec.prop_image)
        hand,rest,active,sole = tuple(ac[:3]),(pc[0],75,pc[2]),(pc[0],220,pc[2]),None
    else:
        hand,rest,active,sole = _HAND,_REST,_ACTIVE,_SOLE
    for clip in case.clips:
        observations=[]
        for f in clip.frames:
            with Image.open(BytesIO(f.image.read_bytes(root))) as source:
                im = source.convert("RGBA")
            def point(colours):
                xy = _mark(im,colours)
                if xy is None:
                    return Landmark(state="unknown")
                return Landmark(state="visible",xy=xy) if im.getpixel(xy)[:3] in colours else Landmark(state="occluded")
            has_a,has_p = clip.track != "prop",clip.track != "actor"
            response = None
            if has_p and _mark(im,[rest,active]) is not None:
                response = _mark(im,[active]) is not None
            observations.append(FrameEvidence(image=f.image,effector=point([hand]) if has_a else None,
                                target=point([rest,active]) if has_p else None,foot=point([sole]) if sole and has_a else None,
                                responded=response))
        clips.append(clip.model_copy(update={"frames":tuple(observations)}))
    return case.model_copy(update={"clips":tuple(clips),"observation_source":"离线诊断标记的实得像素"})


def _sam_probe(root: Path, ledger: ExperimentLedger, card: Scorecard) -> dict:
    """Check an actual merged output using isolated SAM and independently decoded visible diagnostic points."""
    clip, = card.case.clips
    frames = tuple(f.image for f in clip.frames)
    stage = card.plan.choreography.stage
    first = clip.frames[0]
    if not first.effector or not first.target or first.effector.state!="visible" or first.target.state!="visible":
        raise ValueError("the diagnostic probe needs actual visible first-frame landmarks")
    def prompt(name,rect,point):
        x,y,w,h = rect
        return Prompt(id=name,box=(x,y,x+w,y+h),points=(point,),labels=(1,))
    prompts = (prompt("actor",stage.actor_rect,first.effector.xy),prompt("prop",stage.prop_rect,first.target.xy))
    bridge = SamBridge(root)
    seg = bridge.segment(frames[0],prompts,semantics_origin="synthetic part labels and visible first-frame markers")
    audit = {"segment":seg.receipt.model_dump(),"source_frames":[f.model_dump() for f in frames]}
    if any(r.state=="unknown" for r in seg.regions):
        return {**audit,"state":"unknown","reason":"empty first-frame segmentation"}
    track = bridge.track(seg,frames,clip.fps)
    audit["track"] = track.receipt.model_dump()
    audit["device"] = json.loads(track.receipt.read_bytes(root))["device"]
    marks = {"actor":{},"prop":{}}
    split_frames = []
    for i,regions in enumerate(track.frames):
        masks = {}
        for r in regions:
            with Image.open(BytesIO(r.mask.read_bytes(root))) as mask:
                masks[r.id] = mask.convert("L") if r.state=="estimated" else Image.new("L",mask.size)
            pt = clip.frames[i].effector if r.id=="actor" else clip.frames[i].target
            if pt and pt.state=="visible" and masks[r.id].getpixel(tuple(map(int,pt.xy))):
                marks[r.id][i] = pt.xy
        with Image.open(BytesIO(frames[i].read_bytes(root))) as im:
            layers = split_visible(im,masks["actor"],masks["prop"])
        split_frames.append({name:_media(root,getattr(layers,name)).model_dump() for name in ("actor","prop","unresolved")})
    for part,field in (("actor","effector"),("prop","target")):
        clip = attach_tracking(root,clip,track,part_id=part,landmark=field,
                               stage_size=(stage.width,stage.height),reviewed_points=marks[part])
    case = card.case.model_copy(update={"clips":(clip,),"observation_source":"SAM 可见区域与独立诊断标记交叉核对"})
    score = evaluate(root,ledger,case,card.policy)
    folder = Path("sam-audit")/track.receipt.sha256[:16]
    _save(root,folder/"tracking.json",track)
    _save(root,folder/"split.json",split_frames)
    _save(root,folder/"case.json",case)
    _save(root,folder/"score.json",score)
    page = export_dashboard(root,ledger,folder/"dashboard",[score])
    return {**audit,"state":"completed","split_frames":len(split_frames),"visible_contact_frames":score.pre.metrics.visible_contact_frames,
            "planned_contact_frames":score.pre.metrics.planned_contact_frames,"dashboard":str(page)}


def demo(root: Path, ledger: ExperimentLedger, destination: Path, *, sam: bool = False):
    size,n = (56,36),12
    hand,sole = (11,19),(8,30)
    actor = _pose(size,hand=hand,sole=sole)
    actor_ref = _media(root,actor)
    policy = Policy(actor_height_px=actor.getchannel("A").getbbox()[3]-actor.getchannel("A").getbbox()[1],
                    max_shift_px=2,max_timing_frames=2)
    _save(root,"demo/policy.json",policy)
    cards, ids = [], {}
    for label,y in (("high",9),("low",24)):
        target, end = (39,y),(41,y)
        prop = _pose(size,handle=target)
        spec = InteractionEventSpec(event_id="door-"+label,prompt="Push the door open and keep hold of the handle.",
                        actor_image=actor_ref,prop_image=_media(root,prop),stage_width=size[0],stage_height=size[1],
                        fps=12,total_frames=n,interaction_kind="push-and-hold")
        _save(root,f"demo/{label}-spec.json",spec)
        vlm = TokenHubVLM(transport=httpx.MockTransport(_demo_planner))
        raw = plan_event(root,spec,vlm,ledger,request_id="diagnostic-plan-"+label,authorized=True)
        data = raw.model_dump()
        keys = {k["frame"]:k for k in data["choreography"]["keyframe_specs"]}
        keys[0] = dict(frame=0, merged_image=_media(root,Image.alpha_composite(prop,actor)))
        keys[n-1].update(actor_image=_media(root,_pose(size,hand=end,sole=sole)),
                         prop_image=_media(root,_pose(size,handle=end,active=True)),
                         merged_image=_media(root,_pose(size,hand=end,handle=end,active=True,sole=sole)))
        data["choreography"]["keyframe_specs"] = [k for _,k in sorted(keys.items())]
        plan = InteractionEventPlan.model_validate(data)
        ledger.record_plan(plan,root)
        for name in ("fixture","offline_video"):
            trial = Trial(trial_id="door-"+label,plan_sha256=plan.fingerprint(),primary=BackendConfig(name=name),seed=37)
            _save(root,f"demo/{label}-{name}-trial.json",trial)
            runner = trial.runner(root,ledger)
            # Both alternatives above are local test transports. Each eligible simulated job gets its own token.
            approvals = {r.approval_token for r in runner.preview() if r.state=="authorization_required"}
            status = run_status(runner,approvals=approvals)
            if any(r["state"] != "completed" for r in status["steps"]):
                raise RuntimeError("offline exercise stopped before evaluation: "+str([(r["step"],r["state"]) for r in status["steps"]]))
            for arm in ("isolated","text_only","coupled_dual_track","coupled_merged"):
                case = _diagnostic_observations(root,trial_case(root,ledger,trial,arm),plan)
                score = evaluate(root,ledger,case,policy)
                _save(root,f"demo/{label}-{name}-{arm}-case.json",case)
                _save(root,f"demo/{label}-{name}-{arm}-score.json",score)
                ids[label,name,arm] = len(cards)
                cards.append(score)
    pairs = tuple((index,ids["low",name,arm]) for (label,name,arm),index in ids.items() if label=="high")
    page = export_dashboard(root,ledger,destination,cards,pairs)
    output = {"dashboard":str(page),"measured_cases":len(cards),"matched_pairs":len(pairs),
            "sources":["fixture","TokenHub video MockTransport + local FFmpeg"],"external_calls":0,"paid_calls":0}
    if sam:
        output["sam"] = _sam_probe(root,ledger,cards[ids["high","offline_video","coupled_merged"]])
    return output


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",required=True,type=Path,help="experiment directory containing input files and ledger.db")
    sub = parser.add_subparsers(dest="command",required=True)
    vidu_cli.add_commands(sub)
    plan = sub.add_parser("plan",help="compile and register one paired-reference event")
    plan.add_argument("spec",type=Path)
    plan.add_argument("--id",required=True)
    plan.add_argument("--reply",type=Path,help="local mock choreography JSON")
    plan.add_argument("--profile",type=Path,help="public TokenHub model profile JSON")
    plan.add_argument("--authorize-plan",action="store_true")
    plan.add_argument("--program-out",type=Path,help="also freeze per-phase pixel motion for G3 backends")
    plan.add_argument("--expert-mode",choices=("single","appearance_motion"),default="single")
    plan.add_argument("--part-guides",type=Path,help="registered native mask and swatch references by part")
    plan.add_argument("--contact-anchors",type=Path,help="registered contact sites and optional pose image hashes by frame")
    plan.add_argument("--authorize-expert",action="append",default=[],metavar="REQUEST_ID")
    run = sub.add_parser("run",help="preview or advance a frozen trial once")
    run.add_argument("trial",type=Path)
    run.add_argument("--preview",action="store_true")
    run.add_argument("--approve",action="append",default=[],metavar="COMPILED_SHA256")
    run.add_argument("--download-host",action="append",default=[],metavar="TRUSTED_HOST")
    run.add_argument("--out",type=Path,help="save a run-status snapshot, including blocked and failed steps")
    rec = sub.add_parser("recover",help="bind an original acknowledgement; submits no jobs")
    rec.add_argument("trial",type=Path)
    rec.add_argument("request_id")
    rec.add_argument("proof",type=Path,help="original M0 proof JSON relative to the experiment")
    ev = sub.add_parser("eval",help="export an observation template or evaluate an annotated arm")
    source = ev.add_mutually_exclusive_group(required=True)
    source.add_argument("--trial",type=Path)
    source.add_argument("--case",type=Path)
    ev.add_argument("--arm",choices=("isolated","text_only","coupled_dual_track","coupled_merged"))
    ev.add_argument("--template",action="store_true")
    ev.add_argument("--repair-case",type=Path)
    ev.add_argument("--policy",type=Path)
    ev.add_argument("--out",type=Path,required=True)
    gate = sub.add_parser("gate",help="measure one native frame offline; exit 3 if rejected")
    gate.add_argument("case",type=Path)
    gate.add_argument("--out",type=Path,required=True)
    paired = sub.add_parser("compare-contact",help="compare complete shared hold windows of two saved scorecards offline")
    paired.add_argument("left",type=Path)
    paired.add_argument("right",type=Path)
    paired.add_argument("--out",type=Path,required=True)
    for name in ("report","compare"):
        p = sub.add_parser(name,help="publish checked scorecards" if name=="report" else "compare high/low scorecard pairs in order")
        p.add_argument("scorecards",nargs="+",type=Path)
        p.add_argument("--out",type=Path,required=True)
    drill = sub.add_parser("demo",help="run the complete offline high/low, two-backend diagnostic exercise")
    drill.add_argument("--out",type=Path,default=Path("dashboard"))
    drill.add_argument("--sam",action="store_true",help="also segment, track and inspect actual merged video frames with the local SAM runtime")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command == "vidu":
            output = vidu_cli.dispatch(root, args, run_status, recover_step)
            print(json.dumps(output,ensure_ascii=False,allow_nan=False))
            return 0
        root.mkdir(parents=True,exist_ok=True)
        if args.command == "gate":
            result = _read(root,args.case,GateCase).evaluate(root)
            _save(root,args.out,result)
            print(json.dumps(result,allow_nan=False))
            return 0 if result["accepted"] else 3
        if args.command == "compare-contact":
            left, right = (_read(root, path, Scorecard) for path in (args.left, args.right))
            output = {p: compare_contact_windows(left, right, calibration=p) for p in ("pre","post")}
            _save(root,args.out,output)
            print(json.dumps(output,allow_nan=False))
            return 0
        ledger = ExperimentLedger(inside(root,root/"ledger.db"))
        if args.command == "plan":
            profile = json.loads(inside(root,root/args.profile).read_bytes()) if args.profile else None
            transport = None
            if args.reply:
                result = json.loads(inside(root,root/args.reply).read_bytes())
                def local_reply(request):
                    answer = result
                    if args.expert_mode == "appearance_motion":
                        instructions = json.loads(request.content)["messages"][0]["content"]
                        answer = result["appearance" if instructions.startswith("Identify stage placement") else "motion"]
                    return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":json.dumps(answer)}}]})
                transport = httpx.MockTransport(local_reply)
            client = TokenHubVLM(profile,transport=transport)
            spec = _read(root,args.spec,InteractionEventSpec)
            if args.program_out:
                ids = [args.id] if args.expert_mode=="single" else [args.id+".appearance",args.id+".motion"]
                authorized = set(args.authorize_expert)
                if args.reply:
                    authorized.update(ids)
                if args.authorize_plan and args.expert_mode=="single":
                    authorized.add(args.id)
                raw = json.loads(inside(root,root/args.part_guides).read_bytes()) if args.part_guides else {}
                guides = {name:PartGuide.model_validate(g) for name,g in raw.items()}
                anchors = (TypeAdapter(tuple[ContactAnchor, ...]).validate_json(inside(root,root/args.contact_anchors).read_bytes())
                           if args.contact_anchors else ())
                value, program = plan_structured_event(root,spec,client,ledger,request_id=args.id,
                                     mode=args.expert_mode,guides=guides,authorized_ids=authorized,contact_anchors=anchors)
                path = _save(root,args.program_out,program)
                output = {"plan_sha256":value.fingerprint(),"motion_program":FileRef.capture(root,path).model_dump(),
                          "receipts":[client.receipt(root,key).model_dump(mode="json") for key in ids]}
            else:
                if args.part_guides or args.contact_anchors or args.expert_mode!="single" or args.authorize_expert:
                    raise ValueError("expert planning options require --program-out")
                value = plan_event(root,spec,client,ledger,request_id=args.id,
                                   authorized=args.authorize_plan or args.reply is not None)
                output = {"plan_sha256":value.fingerprint(),"receipt":client.receipt(root,args.id).model_dump(mode="json")}
        elif args.command == "run":
            if args.preview and args.approve:
                raise ValueError("preview accepts no submission approvals")
            trial = _read(root,args.trial,Trial)
            runner = trial.runner(root,ledger,args.download_host)
            orientation = _vidu_checks(root,trial,runner,args.preview,args.approve)
            output = run_status(runner,preview=args.preview,approvals=args.approve)
            if orientation:
                output["orientation"] = orientation
            if args.out:
                _save(root,args.out,output)
        elif args.command == "recover":
            output = recover(root,ledger,_read(root,args.trial,Trial),args.request_id,args.proof)
        elif args.command == "eval":
            if args.trial and not args.arm:
                raise ValueError("select --arm for the trial")
            case = trial_case(root,ledger,_read(root,args.trial,Trial),args.arm) if args.trial else _read(root,args.case,Case)
            value = case
            if not args.template:
                if not args.policy:
                    raise ValueError("set --policy with the measured reference actor height")
                value = evaluate(root,ledger,case,_read(root,args.policy,Policy),
                                 repaired=_read(root,args.repair_case,Case) if args.repair_case else None,
                                 playback_reader=segment_playback)
            output = {"file":str(_save(root,args.out,value)),"source_sha256":case.source_digest()}
        elif args.command in ("report","compare"):
            cards = [_read(root,f,Scorecard) for f in args.scorecards]
            if args.command == "compare" and len(cards)%2:
                raise ValueError("supply high and low scorecards in pairs")
            pairs = tuple((i,i+1) for i in range(0,len(cards),2)) if args.command=="compare" else ()
            output = {"dashboard":str(export_dashboard(root,ledger,args.out,cards,pairs,playback_reader=segment_playback))}
        else:
            output = demo(root,ledger,args.out,sam=args.sam)
        print(json.dumps(output,ensure_ascii=False,allow_nan=False))
        return 0
    except PlateSeparationError as exc:
        print(json.dumps({"error": str(exc), "plate_low_confidence_indices": exc.indices,
                          "sam_recommended_indices": exc.indices}), file=sys.stderr)
        return 1
    except FacingConflict as exc:
        print(json.dumps({"error":str(exc),"orientation":exc.report}, ensure_ascii=False), file=sys.stderr)
        return 3
    except ValidationError as exc:
        error = [{"field":v["loc"],"type":v["type"]} for v in exc.errors(include_input=False)]
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        error = str(exc)
    print(json.dumps({"error":error},ensure_ascii=False),file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
