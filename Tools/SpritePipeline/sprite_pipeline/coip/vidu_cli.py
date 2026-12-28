"""Single-operation Vidu sessions, independent of the legacy multi-arm Trial representation."""
from __future__ import annotations

import hashlib
import os
import sys
from io import BytesIO
import json
from pathlib import Path
from typing import Literal

import httpx
from PIL import Image
from pydantic import Field, model_serializer

from ..jsonio import inside
from .backends import DEFAULT_MAX_IMAGE_BYTES, _blob, _publish, _upload_bytes
from .backends import tokenhub_video
from .backends.tokenhub_image import _media_host
from .backends.tokenhub_video import (VIDU, TokenHubVideoBackend, _task, _video_url, read_vidu_response)
from .conditioning import ConditioningProfile, has_duplicate_cue
from .contracts import Contract, FileRef, Hash, Id, InteractionEventPlan, Size
from .ledger import ExperimentLedger, LedgerConflict
from .orientation import ForceGeometry, check_phases
from .prompt_compiler import MotionProgram, Primitive
from .interaction_policy import InteractionPolicy
from .runner import ExperimentRunner, RunStep
from .vidu_export import compare_exports, export_sprites


def _host(value: str) -> str:
    host = _media_host("https://" + value)
    if host != value.lower():
        raise ValueError("supply an exact trusted HTTPS hostname")
    return host


def _requires_research_offline(
    *,
    conditioning=None,
    ground_y=None,
    interaction: InteractionPolicy | None = None,
    research_offline: bool = False,
) -> bool:
    """Single centralized Route A research classification across prepare() and VideoSession.runner() (CR-H2)."""
    return bool(
        research_offline
        or conditioning is not None
        or ground_y is not None
        or (interaction is not None and interaction.sampling == "rd_variable_hold")
    )


class LocalVideoFixture(TokenHubVideoBackend):
    """A file-backed Vidu protocol simulation. Polling works across independent CLI processes."""
    def __init__(self, root, fixture: FileRef, **options):
        self.fixture = fixture
        self._live_attempts = 0
        self.call_counts = {"submit": 0, "poll": 0, "download": 0}

        def record(operation):
            sys.audit("forge.transport", operation)
            self.call_counts[operation] += 1
        media_host = "coip-fixture.invalid"

        def serve(request):
            # Re-verify fixture bytes on every simulation step so missing/corrupt fixtures cannot survive (CR-H2).
            fixture.verify(root)
            if request.url.host == media_host:
                if request.method != "GET" or "authorization" in request.headers:
                    raise ValueError("invalid local fixture download")
                record("download")
                return httpx.Response(200, content=fixture.read_bytes(root))
            if request.method == "POST":
                record("submit")
                job_id = "local-" + hashlib.sha256(request.content).hexdigest()
                return httpx.Response(200, json={"task_id":job_id, "state":"created"})
            record("poll")
            return httpx.Response(200, json={"task_id":request.url.path.rsplit("/",1)[-1], "state":"success",
                                             "video_url":f"https://{media_host}/clip", "cost_usd":0})

        super().__init__(root, transport=httpx.MockTransport(serve), api_key="offline-fixture",
                         download_hosts=(media_host,), **options)

    @property
    def transport(self):
        return self._transport

    @transport.setter
    def transport(self, value):
        if not isinstance(value, httpx.MockTransport):
            self._live_attempts += 1
            sys.audit("forge.transport", "live")
            raise PermissionError("a fixture cannot switch to a live transport")
        self._transport = value

    def accounting(self) -> dict[str, int | bool | None]:
        total = self.call_counts["submit"] + self.call_counts["poll"] + self.call_counts["download"]
        return {
            **self.call_counts,
            "total_mock_calls": total,
            "paid_calls_measured": total > 0 and isinstance(self.transport, httpx.MockTransport),
            "paid_calls": self._live_attempts if total or self._live_attempts else None,
        }

    @property
    def variant(self):
        return f"{super().variant}/local-fixture/{self.fixture.sha256}"


class VideoSession(Contract):
    id: Id
    plan_sha256: Hash
    source_plan_sha256: Hash | None
    literal: bool
    duration: int = Field(ge=1, le=16, default=1, strict=True)
    resolution: Literal["540p","720p","1080p"] = "540p"
    audio: bool = False
    seed: int | None = Field(default=None, ge=0)
    mock_video: FileRef | None = None
    download_hosts: tuple[str,...] = ()
    orientations: dict[str, ForceGeometry]
    motion_program: FileRef | None = None

    interaction: InteractionPolicy | None = None
    conditioning: ConditioningProfile | None = None
    ground_y: int | None = Field(default=None, ge=0)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        fields = handler(self)
        if self.interaction is None:
            fields.pop("interaction", None)
        if self.conditioning is None:
            fields.pop("conditioning", None)
        if self.ground_y is None:
            fields.pop("ground_y", None)
        return fields

    def orientation(self, root, plan):
        program = MotionProgram.model_validate_json(self.motion_program.read_bytes(root)) if self.motion_program else None
        return check_phases(plan, overrides=self.orientations, program=program, literal=self.literal)

    def runner(self, root, ledger, plan, extra_hosts=()):
        options = dict(model=VIDU, duration=self.duration, resolution=self.resolution, audio=self.audio,
                       literal_prompt=plan.spec.prompt if self.literal else None)
        if _requires_research_offline(
            conditioning=self.conditioning,
            ground_y=self.ground_y,
            interaction=self.interaction,
        ):
            if self.conditioning is None or self.conditioning.research_offline is not True or self.mock_video is None:
                raise ValueError("Route A research options (including rd_variable_hold) require research_offline=True and a local mock_video fixture")
            self.mock_video.verify(root)
            options.update(conditioning=self.conditioning, ground_y=self.ground_y, interaction=self.interaction)
        hosts = tuple(_host(v) for v in (*self.download_hosts, *extra_hosts))
        if self.mock_video:
            self.mock_video.verify(root)
            backend = LocalVideoFixture(root, self.mock_video, **options)
        else:
            backend = TokenHubVideoBackend(root, download_hosts=hosts, **options)
            if os.getenv("FORGE_TRANSPORT_LOG") and not isinstance(backend.transport, httpx.MockTransport):
                sys.audit("forge.transport", "live")
                raise PermissionError("live Vidu selection is forbidden in offline acceptance")
        # The runner already binds plan, seed and backend to its token. Bind optional check-only
        # geometry too, without adding it to a v1 plan or to the provider's prompt.
        trial_id = (self.fingerprint()
                    if self.orientations or self.motion_program or self.interaction or self.conditioning or self.ground_y is not None
                    else self.id)
        return ExperimentRunner(root, ledger, plan, backend, trial_id=trial_id, seed=self.seed,
                                steps=(RunStep("video", "coupled_merged", "merged"),), max_billable_calls_per_arm=1)


def _file(root, value):
    return (root / value).resolve(strict=True)


def _png(root, path):
    if path.stat().st_size > DEFAULT_MAX_IMAGE_BYTES:
        raise ValueError("PNG exceeds the reference image byte limit")
    data = path.read_bytes()
    with Image.open(BytesIO(data)) as im:
        if (im.format != "PNG" or im.n_frames != 1 or not ("A" in im.getbands() or "transparency" in im.info)
                or im.width*im.height > 16_777_216):
            raise ValueError("use one alpha-capable PNG on a bounded sprite grid")
        box = im.convert("RGBA").getchannel("A").getbbox()
        if box is None:
            raise ValueError("the input sprite is entirely transparent")
        return _blob(root,data,"png"), im.size, box


def _direct_plan(root, args, *, canonical_ground: int | None = None, studio_exclusive_ground: bool = False):
    if not args.first or not args.prompt.strip():
        raise ValueError("--prompt needs a nonempty description and --first PNG")
    first, (w,h), (x,y,r,b) = _png(root, _file(root,args.first))
    max_bottom = b
    frames = 8 if args.frames is None else args.frames
    fps = 8.0 if args.fps is None else args.fps
    keys = [dict(frame=0, merged_image=first)]
    if args.last:
        last, size, (_, _, _, lb) = _png(root, _file(root,args.last))
        if size != (w,h) or frames < 2:
            raise ValueError("two anchors need the same grid and at least two delivery frames")
        max_bottom = max(max_bottom, lb)
        keys.append(dict(frame=frames-1, merged_image=last))
    # v1 requires two roles even for a literal composite. Mark them unlocalized; only the original
    # text and merged anchor(s) go on the wire. Synthetic role rectangles are never orientation evidence.
    rect = (x,y,r-x,b-y)
    unknown = dict(name="unspecified in composite", xy=((x+r-1)/2,(y+b-1)/2), source="inferred")
    # Preserve exact legacy ground_y=b-1 unless studio/research canonical exclusive ground_y is active (CR-M2).
    if canonical_ground is not None:
        choreo_ground_y = canonical_ground
    elif studio_exclusive_ground:
        choreo_ground_y = min(h, max_bottom)
    else:
        choreo_ground_y = b - 1
    return InteractionEventPlan.model_validate(dict(
        spec=dict(event_id=args.id,prompt=args.prompt,actor_image=first,prop_image=first,stage_width=w,stage_height=h,
                  fps=fps,total_frames=frames,interaction_kind="composite"),
        choreography=dict(stage=dict(width=w,height=h,actor_rect=rect,prop_rect=rect,ground_y=choreo_ground_y),
            actor_effector=unknown,prop_target=unknown,contact_frame=0,keyframe_specs=keys,
            phases=[dict(phase_id="motion",label="Motion",start_frame=0,end_frame=frames,contact_active=True,
                         actor_motion=args.prompt,prop_motion="Unspecified")])))


def _frozen_plan(root, args):
    path = _file(root,args.plan)
    original = InteractionEventPlan.model_validate_json(path.read_bytes())
    src = _file(root,args.plan_root) if args.plan_root else (root if path.is_relative_to(root) else path.parent)
    for ref in set((original.spec.actor_image,original.spec.prop_image,*original.choreography.key_images())):
        if src == root:
            ref.verify(root)
        else:
            data, _ = _upload_bytes(src, ref)
            _publish(root,ref.path,data)
    spec = original.spec
    if args.frames not in (None,spec.total_frames) or args.fps not in (None,spec.fps):
        raise ValueError("use the target frame count and fps of the frozen plan")
    keys = {k.frame:k.model_dump() for k in original.choreography.keyframe_specs}
    for frame, supplied in ((0,args.first),(spec.total_frames-1,args.last)):
        existing = keys.get(frame,{}).get("merged_image")
        if supplied is None and not existing:
            if frame == 0:
                raise ValueError("the frozen plan needs a merged first image or --first")
            continue
        where = _file(root,supplied) if supplied else FileRef.model_validate(existing).verify(root)
        ref,size,_ = _png(root,where)
        if size != (spec.stage_width,spec.stage_height):
            raise ValueError("anchor dimensions differ from the frozen stage")
        if existing and existing["sha256"] != ref.sha256:
            raise LedgerConflict("supplied anchor differs from the frozen image")
        if not existing:
            keys.setdefault(frame, {"frame":frame})["merged_image"] = ref.model_dump()
    data = original.model_dump()
    data["choreography"]["keyframe_specs"] = [keys[i] for i in sorted(keys)]
    return InteractionEventPlan.model_validate(data), original.fingerprint()


def _geometry(args, plan):
    if args.hinge_edge and not args.hinge_axis:
        raise ValueError("--hinge-edge requires --hinge-axis")
    if not any(v is not None for v in (args.actor_at,args.target_at,args.to,args.turn,args.pivot,args.hinge_axis,args.phase,args.cosine_deadzone)):
        return {}
    phases = [p for p in plan.choreography.phases if p.contact_active and (not args.phase or p.phase_id==args.phase)]
    if len(phases) != 1:
        raise ValueError("select exactly one contact phase with --phase (or use a frozen --motion-program)")
    c = plan.choreography
    x,y,w,h = c.stage.actor_rect
    if args.prompt is not None and (args.actor_at is None or args.target_at is None):
        raise ValueError("a composite prompt needs --actor-at and --target-at for the orientation check")
    actor = args.actor_at or (x+(w-1)/2,y+(h-1)/2)
    target = args.target_at or c.prop_target.xy
    pivot = args.pivot or (c.prop_pivot.xy if c.prop_pivot else None)
    if args.hinge_axis:
        if args.to is None or pivot is None:
            raise ValueError("--hinge-axis needs --to X Y and a pivot")
        axis = int(args.hinge_axis=="horizontal")
        edge = args.hinge_edge or (args.to if args.to[axis]!=pivot[axis] else target)
        motion = Primitive(kind="hinge_swing",pivot=pivot,axis=args.hinge_axis,end=edge)
    elif args.turn is not None:
        motion = Primitive(kind="rotate_2d",pivot=pivot,degrees=args.turn)
    elif args.to is not None and args.pivot is not None:
        motion = Primitive(kind="rotate_2d",pivot=pivot,start=target,end=args.to)
    elif args.to is not None:
        motion = Primitive(kind="translate",start=target,end=args.to)
    else:
        raise ValueError("supply --to X Y for a displacement or --turn DEGREES for a rotation")
    opt = {} if args.cosine_deadzone is None else {"cosine_deadzone":args.cosine_deadzone}
    return {phases[0].phase_id:ForceGeometry(actor=actor,target=target,motion=motion,
                                              target_end=args.to if args.hinge_axis else None,**opt)}


def _record(name):
    return "coip-vidu-cli/" + hashlib.sha256(name.encode()).hexdigest() + ".json"


def _read_job(root, name):
    data = json.loads(inside(root,root/_record(name)).read_bytes())
    session = VideoSession.model_validate(data["session"])
    if session.id != name:
        raise LedgerConflict("saved Vidu session identity differs")
    return session, data


def prepare(root, args, status):
    # Parse interaction policy BEFORE research classification so rd_variable_hold can never escape (CR-H2).
    policy = InteractionPolicy.model_validate_json(args.interaction) if getattr(args, "interaction", None) else None
    raw_cond = getattr(args, "conditioning", None)
    raw_ground_y = getattr(args, "ground_y", None)
    research_offline = bool(getattr(args, "research_offline", False))
    conditioning = None
    ground_y = None
    if _requires_research_offline(
        conditioning=raw_cond,
        ground_y=raw_ground_y,
        interaction=policy,
        research_offline=research_offline,
    ):
        if not research_offline or not args.mock_video:
            raise ValueError("Route A research options (including rd_variable_hold) require --research-offline and a local --mock-video fixture")
        conditioning = (ConditioningProfile.model_validate_json(raw_cond)
                        if raw_cond else ConditioningProfile(research_offline=True))
        if raw_ground_y is not None:
            if type(raw_ground_y) is not int or raw_ground_y < 0:
                raise ValueError("ground_y must be a nonnegative integer")
            ground_y = raw_ground_y
        if policy is not None and policy.sampling == "rd_variable_hold" and args.duration not in (1, 2):
            raise ValueError("Route A rd_variable_hold supports only 1s or 2s delivery durations")
    studio_mode = conditioning is not None and conditioning.background_mode == "neutral_studio"
    if args.plan:
        plan, source_sha = _frozen_plan(root,args)
        if studio_mode:
            if ground_y is not None and ground_y != plan.choreography.stage.ground_y:
                raise ValueError(
                    f"ground_y ({ground_y}) disagrees with frozen plan choreography ground_y ({plan.choreography.stage.ground_y})"
                )
            if ground_y is None:
                ground_y = plan.choreography.stage.ground_y
    else:
        if args.plan_root or args.motion_program:
            raise ValueError("--plan-root and --motion-program require --plan")
        plan, source_sha = _direct_plan(
            root, args, canonical_ground=ground_y, studio_exclusive_ground=studio_mode,
        ), None
        if studio_mode and ground_y is None:
            ground_y = plan.choreography.stage.ground_y
    if ground_y is not None and ground_y > plan.spec.stage_height:
        raise ValueError("ground_y must be an integer within 0..stage_height")
    if policy:
        if conditioning is not None and policy.send_timing:
            cue_text = policy.cue()
            if cue_text and cue_text in plan.spec.prompt:
                # Prompt was already compiled with the timing cue once; apply choreography without duplicating cue().
                plan = policy.model_copy(update={"send_timing": False}).apply(plan, literal=args.prompt is not None)
            else:
                plan = policy.apply(plan, literal=args.prompt is not None)
            if has_duplicate_cue(plan.spec.prompt, policy):
                raise ValueError("interaction timing cue was composed more than once")
        else:
            plan = policy.apply(plan, literal=args.prompt is not None)
    if conditioning is not None and len(plan.spec.prompt) > conditioning.max_prompt_chars:
        raise ValueError(
            f"compiled wire prompt length ({len(plan.spec.prompt)} chars) exceeds limit {conditioning.max_prompt_chars}"
        )
    # MotionProgram serves as geometric evidence; its single-phase drawing prompt is not
    # substituted for the full-event text. A program bound to an unrelated plan is rejected.
    program = _blob(root,_file(root,args.motion_program).read_bytes(),"json") if args.motion_program else None
    fixture = _blob(root,_file(root,args.mock_video).read_bytes(),"video") if args.mock_video else None
    session = VideoSession(id=args.id,plan_sha256=plan.fingerprint(),source_plan_sha256=source_sha,
        literal=args.prompt is not None,orientations=_geometry(args,plan),duration=args.duration,resolution=args.resolution,
        audio=args.audio,seed=args.seed,motion_program=program,mock_video=fixture,interaction=policy,
        conditioning=conditioning,ground_y=ground_y,
        download_hosts=tuple(_host(v) for v in args.download_host))
    report = session.orientation(root,plan)
    if (root/_record(args.id)).exists() and _read_job(root,args.id)[0]!=session:
        raise LedgerConflict("this Vidu session is already frozen; use its original settings or a fresh --id")
    ledger = ExperimentLedger(inside(root,root/"ledger.db"))
    runner = session.runner(root,ledger,plan)
    out = status(runner,preview=True)
    step = out["steps"][0]
    if step["state"]=="unsupported":
        raise ValueError(step["detail"])
    data = dict(session=session.model_dump(mode="json"), request_id=step["request_id"], approval_token=step["approval_token"])
    _publish(root,_record(args.id),json.dumps(data,sort_keys=True,ensure_ascii=False,allow_nan=False).encode())
    end = plan.spec.total_frames - 1
    paired = end > 0 and any(k.frame==end and k.merged_image for k in plan.choreography.keyframe_specs)
    generation = {"model":VIDU,"route":"start-end-to-video" if paired else "image-to-video",
                  "duration":session.duration,"resolution":session.resolution,"audio":session.audio,"seed":session.seed,
                  "frames":plan.spec.total_frames,"fps":plan.spec.fps,"download_hosts":list(session.download_hosts)}
    if policy:
        generation.update(interaction=policy.model_dump(mode="json"), timing_cue=policy.cue(),
                          native_trajectory_control=False)
    return {**out,"id":session.id,"plan_sha256":session.plan_sha256,"source_plan_sha256":source_sha,"generation":generation,
            "offline_fixture":fixture is not None,"orientation":report,
            "next":"Use vidu submit --id ID --approve TOKEN, then vidu poll --id ID."}


def advance(root, args, status, recover_step):
    session, record = _read_job(root,args.id)
    ledger = ExperimentLedger(inside(root,root/"ledger.db"))
    plan = ledger.plan(session.plan_sha256)
    runner = session.runner(root,ledger,plan,args.download_host)
    step, = runner.preview()
    if step.request_id != record["request_id"] or step.approval_token != record["approval_token"]:
        raise LedgerConflict("operation no longer matches the frozen preview")

    def verify_archive(completed):
        if step.compiled is None:
            raise LedgerConflict("missing compiled Vidu approval")
        if completed:
            tokenhub_video.TokenHubVideoBackend.read_archive(root, step.compiled)
        else:
            tokenhub_video.TokenHubVideoBackend.validate_plate_archive(root, step.compiled, require_sprites=False)

    def verified_status(**options):
        result = status(runner, **options)
        if result["steps"][0]["state"] == "completed" and step.state != "completed":
            verify_archive(True)
        return result

    if step.state == "completed" or (args.action == "recover" and step.state in ("reserved", "unknown", "submitted")):
        verify_archive(step.state == "completed")
    if args.action=="recover":
        result = recover_step(root,ledger,step,step.request_id,args.proof)
        if result["state"] == "completed" and step.state != "completed":
            verify_archive(True)
        result["hint"] = "原始回执已核对。使用 vidu poll --id ID 查询原作业。"
        return result
    if args.action=="submit":
        if args.approve != step.approval_token:
            raise PermissionError("approval does not match this Vidu preview")
        if step.receipt is None:
            session.orientation(root,plan)
        out = verified_status(approvals=(args.approve,), poll=False)
        if out["steps"][0]["state"]=="submitted":
            out["steps"][0]["hint"] = "使用 vidu poll --id ID 单独查询已受理的作业。"
        elif out["steps"][0]["state"] in ("reserved","unknown"):
            out["steps"][0]["hint"] = "核对原作业。取得原受理凭证后，用 vidu recover --id ID --proof FILE 对账。"
        return out
    if step.state!="submitted":
        return verified_status(preview=True)
    out = verified_status()
    row = out["steps"][0]
    if row["state"]=="completed":
        row["hint"] = "使用 vidu export --id ID --out DIR 导出透明精灵。"
    if row["detail"]=="poll_interrupted":
        terminal = root/"coip-vidu"/step.approval_token/"terminal.json"
        if terminal.is_file():
            receipt = FileRef.model_validate_json(inside(root,terminal).read_bytes())
            reply = _task(json.loads(read_vidu_response(root,receipt)))
            if reply.get("state",reply.get("status")) in ("success","succeeded"):
                host = _media_host(_video_url(reply))
                row["download_host"] = host
                if host not in {*session.download_hosts,*(_host(h) for h in args.download_host)}:
                    row["hint"] = "核对下载域名后使用 vidu poll --id ID --download-host HOST 继续原作业。"
                else:
                    row["hint"] = "已受理作业的结果读取中断。恢复后使用 vidu poll --id ID 查询原作业。"
    return out


def add_commands(sub):
    video = sub.add_parser("vidu",help="preview, approve, poll and export one Vidu sprite clip")
    action = video.add_subparsers(dest="action",required=True)
    p = action.add_parser("preview",help="freeze a single job and inspect its wire conditions without a POST")
    p.add_argument("--id",required=True)
    inputs = p.add_mutually_exclusive_group(required=True)
    p.add_argument("--interaction", help="versioned JSON contact/response policy, timing text only if opted in")
    inputs.add_argument("--prompt",help="verbatim instruction for the supplied composite PNG")
    inputs.add_argument("--plan",type=Path,help="frozen v1 event JSON; its merged anchors can be reused")
    p.add_argument("--plan-root",type=Path,help="source experiment for relative FileRefs in an external plan")
    p.add_argument("--first",type=Path,help="first transparent PNG, relative to --root or absolute")
    p.add_argument("--last",type=Path,help="optional same-grid final transparent PNG")
    p.add_argument("--frames",type=int,help="delivery slots (default 8, or frozen plan)")
    p.add_argument("--fps",type=float,help="delivery clock (default 8, or frozen plan)")
    p.add_argument("--duration",type=int,default=1,help="video length in seconds (default 1)")
    p.add_argument("--resolution",choices=("540p","720p","1080p"),default="540p")
    p.add_argument("--audio",action="store_true")
    p.add_argument("--seed",type=int)
    p.add_argument("--download-host",action="append",default=[],metavar="HOST")
    p.add_argument("--mock-video",type=Path,help="local video fixture instead of a cloud job; distinct approval identity")
    p.add_argument("--motion-program",type=Path,help="bound per-phase geometry for the preflight check")
    p.add_argument("--phase",help="contact phase for explicit geometry (default: the sole contact phase)")
    for flag in ("actor-at","target-at","pivot"):
        p.add_argument("--"+flag,nargs=2,type=float,metavar=("X","Y"))
    movement = p.add_mutually_exclusive_group()
    movement.add_argument("--to",nargs=2,type=float,metavar=("X","Y"))
    movement.add_argument("--turn",type=float,help="signed in-plane degrees, positive clockwise in screen coordinates")
    p.add_argument("--hinge-axis",choices=("horizontal","vertical"),help="use projected hinge expansion with --pivot and --to")
    p.add_argument("--hinge-edge",nargs=2,type=float,metavar=("X","Y"),
                   help="separate free edge from the receiving part endpoint specified by --to")
    p.add_argument("--cosine-deadzone",type=float,help="ignore radial force near perpendicular (default 0.12)")
    p.add_argument("--research-offline",action="store_true",
                   help="explicit offline gate required for Route A research conditioning")
    p.add_argument("--conditioning",help="versioned JSON Route A offline conditioning profile; requires --research-offline and --mock-video")
    p.add_argument("--ground-y",type=int,help="canonical exclusive stage ground_y for Route A studio plate conditioning")
    for cmd,desc in (("submit","send one approved POST"),("poll","read the original job once"),
                     ("recover","reconcile an original acknowledgement without a POST")):
        a = action.add_parser(cmd,help=desc)
        a.add_argument("--id",required=True)
        a.add_argument("--download-host",action="append",default=[],metavar="HOST")
        if cmd=="submit":
            a.add_argument("--approve",required=True,metavar="APPROVAL_TOKEN")
        if cmd=="recover":
            a.add_argument("--proof",type=Path,required=True,help="original submission proof in this experiment")
    export = action.add_parser("export",help="locally export or re-export a completed Vidu receipt")
    key = export.add_mutually_exclusive_group(required=True)
    key.add_argument("--id")
    key.add_argument("--request-id",help="original ledger request ID, including archived experiments")
    export.add_argument("--out",type=Path,required=True,help="delivery directory; may be outside the source experiment")
    export.add_argument("--adaptive-key",action="store_true")
    export.add_argument("--despill",type=float,default=0.,help="outer-edge correction strength in [0,1]")
    export.add_argument("--sampling",choices=("uniform","active"),default="uniform")
    export.add_argument("--palette",choices=("source",))
    export.add_argument("--foreground-masks",type=Path,help="saved SAM SpriteVideo or one JSON entry per native PTS: null, PNG path or FileRef")
    comp = action.add_parser("compare",help="make an offline comparison page from exported delivery directories")
    comp.add_argument("exports",nargs="+",type=Path)
    comp.add_argument("--out",type=Path,required=True,help="HTML filename")


def dispatch(root, args, status, recover_step):
    if args.action=="compare":
        return compare_exports([root/p for p in args.exports],root/args.out)
    if args.action=="export":
        key = _read_job(root,args.id)[1]["request_id"] if args.id else args.request_id
        return export_sprites(root,key,root/args.out,adaptive=args.adaptive_key,despill=args.despill,
                              sampling=args.sampling,palette=args.palette,
                              masks=_file(root,args.foreground_masks) if args.foreground_masks else None)
    if args.action=="preview":
        return prepare(root,args,status)
    return advance(root,args,status,recover_step)
