"""One composite operation per event revision, backed by the original COIP ledger."""
from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

from ..errors import ConflictError
from ..jsonio import inside, read_json, sha256_file
from . import vidu_cli
from .backends.tokenhub_video import TokenHubVideoBackend, opaque_anchor, sprite_matte
from .cli import recover_step, run_status
from .conditioning import (RouteAResearchConditioningRequest, build_studio_plate_contract,
                           compile_conditioning_prompt, compose_anchor_on_plate)
from .ledger import ExperimentLedger, LedgerConflict, readonly_uri


def offline():
    return os.getenv("FORGE_COIP_OFFLINE") == "1"


def samples():
    directory = os.getenv("FORGE_COIP_FIXTURES")
    if not offline() or not directory:
        return {}
    folder = Path(directory).resolve()
    return {p.parent.name: p.parent for p in sorted(folder.glob("*/sample.json"))
            if p.resolve().is_relative_to(folder)}


def sample_data(key, refs):
    folder = samples().get(key)
    if not folder:
        raise ValueError("离线样例未安装")
    data = read_json(folder / "sample.json")
    for name in ("actor-start.png", "prop-start.png", "prop-end.png", "clip.mp4", "dual-track.zip", "measurements.json"):
        if sha256_file(inside(folder, folder / name)) != data["hashes"][name]:
            raise ConflictError("离线样例校验失败")
    spec = dict(data["spec"], sample=key)
    for role, name in (("actor","actor-start"), ("prop","prop-start"), ("terminal","prop-end")):
        key_hash = refs.put((folder / (name + ".png")).read_bytes())
        info = refs.describe(key_hash, role)
        spec[role] = {k:info[k] for k in ("sha256","version","box","part")}
    return folder, spec


def _local_clip(root, anchors, *, fps: int = 8, duration: int = 1, include_terminal: bool = False):
    """A deterministic local camera fixture. Never used for a Vidu submission."""
    first, last = (anchors[key] for key in ("merged-start","merged-end"))
    matte = sprite_matte([first, last])
    images = [opaque_anchor(im, matte) for im in (first,last)]
    target = root / "fixture.mp4"
    total = fps * duration + (1 if include_terminal else 0)
    half = max(1, total // 2)
    rest = max(1, total - half)
    extra = ["-video_track_timescale", "12288"] if include_terminal else []
    subprocess.run(["ffmpeg","-nostdin","-v","error","-f","rawvideo","-pix_fmt","rgb24",
                    "-s",f"{images[0].width}x{images[0].height}","-framerate",str(fps),"-i","pipe:0",
                    "-an","-c:v","libx264","-pix_fmt","yuv444p",*extra,"-y",str(target)],
                   check=True, timeout=60, capture_output=True,
                   input=images[0].convert("RGB").tobytes()*half + images[1].convert("RGB").tobytes()*rest)
    return target


def _local_clip_plate(root, anchors, plate_contract, native_plate, *, fps: int = 24, duration: int = 2, include_terminal: bool = True):
    """A deterministic local studio-plate camera fixture rendered onto the single frozen plate."""
    first, last = (anchors[key] for key in ("merged-start", "merged-end"))
    scale = plate_contract.decode_transform.scale
    images = [compose_anchor_on_plate(im, native_plate, scale=scale) for im in (first, last)]
    total = fps * duration + (1 if include_terminal else 0)
    half = max(1, total // 2)
    rest = max(1, total - half)
    target = root / "fixture-studio.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
         "-s", f"{images[0].width}x{images[0].height}", "-framerate", str(fps), "-i", "pipe:0",
         "-an", "-c:v", "libx264rgb", "-crf", "0", "-video_track_timescale", "12288", "-y", str(target)],
        check=True, timeout=60, capture_output=True,
        input=images[0].convert("RGB").tobytes() * half + images[1].convert("RGB").tobytes() * rest,
    )
    return target


def execute(root, operation, identity, args=()):
    parser = argparse.ArgumentParser(exit_on_error=False)
    vidu_cli.add_commands(parser.add_subparsers())
    parsed = parser.parse_args(["vidu", operation, "--id", identity, *args])
    return vidu_cli.dispatch(root, parsed, run_status, recover_step)


def _orientation_args(spec, anchors, preview):
    """Give the existing wording guard a measured contact ray, never a synthetic pose."""
    from .event_stage import force_geometry
    geometry = force_geometry(spec, anchors["actor-start"], preview)
    if geometry is None:
        return []
    x, y = preview["contact"]["closest_pair"][1]
    args = ["--actor-at", *map(str, geometry.actor), "--target-at", str(x), str(y)]
    if spec.motion == "translate":
        return args + ["--to", *map(str, preview["target_end"])]
    args += ["--pivot", *map(str, preview["pivot"])]
    if spec.motion == "rotate_2d":
        return args + ["--turn", str(spec.amount)]
    return args + ["--hinge-axis", spec.axis, "--hinge-edge", *map(str, geometry.motion.end),
                   "--to", *map(str, preview["target_end"])]


def prepare(root, identity, spec, anchors, preview, replay=None):
    first, last = root/"merged-start.png", root/"merged-end.png"
    args = ["--first", str(first), "--last", str(last), "--prompt=" + spec.intent,
            "--seed", "2101", "--duration", "1", "--resolution", "540p", "--frames", "8", "--fps", "8"]
    if spec.interaction:
        args.extend(["--interaction", spec.interaction.canonical_json()])
    args.extend(_orientation_args(spec, anchors, preview))
    if offline():
        clip = replay/"clip.mp4" if replay else _local_clip(root, anchors)
        args.extend(["--mock-video", str(clip)])
    else:
        args.extend(["--download-host", "aigc-output-video-1326893053.cos.ap-guangzhou.myqcloud.com"])
    result = execute(root, "preview", identity, args)
    step, = result["steps"]
    if step["state"] != "authorization_required":
        raise ConflictError("作业已绑定另一份回执，请读取原任务")
    return dict(request_id=step["request_id"], approval_token=step["approval_token"],
                generation=result["generation"], conditions=step["conditions"], orientation=result["orientation"],
                offline=result["offline_fixture"], max_paid_calls=0 if offline() else 1,
                estimated_tokens=0 if offline() else 21875)


def prepare_research(root, identity, request: RouteAResearchConditioningRequest, anchors, preview,
                     *, fixture_video: Path | None = None, replay=None):
    """Explicit versioned offline/research preparation entrypoint isolated from live HTTP/CLI."""
    if not offline():
        raise PermissionError("Route A research conditioning is restricted to FORGE_COIP_OFFLINE=1")
    if not isinstance(request, RouteAResearchConditioningRequest):
        request = RouteAResearchConditioningRequest.model_validate(request)
    if request.research_offline is not True:
        raise ValueError("Route A research conditioning requires research_offline=True")
    spec = request.spec
    opts = request.conditioning
    if spec.interaction is not None and spec.interaction.sampling == "rd_variable_hold" and opts.duration not in (1, 2):
        raise ValueError("Route A rd_variable_hold research requests only support 1s or 2s delivery duration")
    ground_y = opts.ground_y if opts.ground_y is not None else preview["ground"]
    if type(preview["ground"]) is not int or ground_y != preview["ground"]:
        raise ValueError("ground_y disagrees with frozen preview")
    if type(ground_y) is not int or not 0 <= ground_y <= spec.size[1]:
        raise ValueError("ground_y must be an integer within 0..stage_height")
    pair = preview["contact"]["closest_pair"]
    target = tuple(pair[1]) if pair else None
    compiled_prompt = compile_conditioning_prompt(
        spec.intent,
        spec.motion,
        template=opts.prompt_template,
        interaction=spec.interaction,
        pivot=preview["pivot"],
        axis=spec.axis,
        amount=spec.amount,
        target=target,
        target_end=preview.get("target_end"),
        max_chars=opts.max_prompt_chars,
    )
    profile = opts.to_profile()
    plate_contract = None
    native_plate = None
    if opts.background_mode == "neutral_studio":
        plate_contract, native_plate, _, _ = build_studio_plate_contract(
            [anchors["merged-start"], anchors["merged-end"]],
            ground_y=ground_y,
            allow_palette_fallback=opts.allow_palette_fallback,
            drift_bound=opts.drift_bound,
            horizon_shift_px=opts.horizon_shift_px,
            min_confidence=opts.min_confidence,
        )
    frozen = preview.get("research_conditioning") or {}
    declared = (frozen.get("options") or {}).get("ground_y")
    if declared is not None and (type(declared) is not int or declared != ground_y):
        raise ValueError("ground_y disagrees with frozen research options")
    preview_plate = frozen.get("plate_contract")
    if preview_plate is not None and (plate_contract is None or preview_plate != plate_contract.model_dump(mode="json")):
        raise ValueError("studio plate disagrees with frozen preview")
    if fixture_video is not None:
        clip = Path(fixture_video).resolve(strict=True)
    elif replay is not None:
        clip = Path(replay) / "clip.mp4"
    elif plate_contract is not None:
        clip = _local_clip_plate(
            root, anchors, plate_contract, native_plate,
            fps=24, duration=opts.duration, include_terminal=True,
        )
    else:
        # Match requested research duration on a 24 Hz 25/49-frame clock (CR-H5).
        clip = _local_clip(root, anchors, fps=24, duration=opts.duration, include_terminal=True)
    first, last = root / "merged-start.png", root / "merged-end.png"
    args = [
        "--first", str(first), "--last", str(last), "--prompt=" + compiled_prompt,
        "--duration", str(opts.duration), "--resolution", "540p", "--frames", "8", "--fps", "8",
        "--research-offline", "--conditioning", profile.canonical_json(), "--ground-y", str(ground_y),
        "--mock-video", str(clip),
    ]
    if opts.seed is not None:
        args.extend(["--seed", str(opts.seed)])
    if spec.interaction:
        args.extend(["--interaction", spec.interaction.canonical_json()])
    args.extend(_orientation_args(spec, anchors, preview))
    result = execute(root, "preview", identity, args)
    step, = result["steps"]
    if step["state"] != "authorization_required":
        raise ConflictError("作业已绑定另一份回执，请读取原任务")
    return dict(
        request_id=step["request_id"],
        approval_token=step["approval_token"],
        generation=result["generation"],
        conditions=step["conditions"],
        orientation=result["orientation"],
        compiled_prompt=compiled_prompt,
        conditioning=profile.model_dump(mode="json"),
        ground_y=ground_y,
        expected_total_ticks=opts.duration * 24 if opts.duration in (1, 2) else None,
        plate_contract=plate_contract.model_dump(mode="json") if plate_contract is not None else None,
        offline=result["offline_fixture"],
        max_paid_calls=0,
        estimated_tokens=0,
    )


def checked_session(root, identity, request=None, receipt=None):
    session, frozen = vidu_cli._read_job(root, identity)
    if (session.mock_video is not None) != offline() or (request and request["offline"] != offline()):
        raise ConflictError("后端模式已切换，请在原服务恢复")
    if request and any(request[key] != frozen[key] for key in ("request_id", "approval_token")):
        raise LedgerConflict("原始回执与冻结请求不一致")
    # Opening ExperimentLedger creates a database. A missing receipt must stay missing on recovery.
    database = inside(root, root / "ledger.db")
    if not database.is_file():
        raise LedgerConflict("缺少原始事件账本")
    if receipt and receipt.get("job_id"):
        # Check the original job before polling, even when the restored ledger is older than event.json.
        with closing(sqlite3.connect(readonly_uri(database), uri=True)) as db:
            latest = db.execute(
                """SELECT e.state, e.job_id FROM events e JOIN requests r ON r.id=e.request_id
                   WHERE r.id=? AND r.digest=? ORDER BY e.seq DESC LIMIT 1""",
                (frozen["request_id"], frozen["approval_token"]),
            ).fetchone()
        if (not latest or latest[1] != receipt["job_id"] or receipt.get("request_id") != frozen["request_id"]
                or receipt.get("state") == "completed" and latest[0] != "completed"):
            raise LedgerConflict("原始作业与账本回执不一致")
    return session, frozen


def current(root, identity):
    session, frozen = checked_session(root, identity)
    ledger = ExperimentLedger(root / "ledger.db")
    runner = session.runner(root, ledger, ledger.plan(session.plan_sha256))
    step, = runner.preview()
    if (step.request_id,step.approval_token) != (frozen["request_id"],frozen["approval_token"]):
        raise ConflictError("原始回执与冻结请求不一致")
    return step, runner, ledger


def reconcile(root, identity):
    """The client never chooses the proof path or provider job ID."""
    step, runner, ledger = current(root, identity)
    if step.state in ("reserved", "unknown"):
        if not step.compiled:
            return None
        TokenHubVideoBackend.validate_plate_archive(root, step.compiled)
        ref = runner.submission_proof(step.step_id)
        recover_step(root, ledger, step, step.request_id, Path(ref.path))
    return current(root, identity)[0]
