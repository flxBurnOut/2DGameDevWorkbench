"""One composite operation per event revision, backed by the original COIP ledger."""
from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path

from ..errors import ConflictError
from ..jsonio import inside, read_json, sha256_file
from . import vidu_cli
from .backends.tokenhub_video import opaque_anchor, sprite_matte
from .cli import recover_step, run_status
from .ledger import ExperimentLedger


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


def _local_clip(root, anchors):
    """A deterministic local camera fixture. Never used for a Vidu submission."""
    first, last = (anchors[key] for key in ("merged-start","merged-end"))
    matte = sprite_matte([first, last])
    images = [opaque_anchor(im, matte) for im in (first,last)]
    target = root / "fixture.mp4"
    subprocess.run(["ffmpeg","-nostdin","-v","error","-f","rawvideo","-pix_fmt","rgb24",
                    "-s",f"{images[0].width}x{images[0].height}","-framerate","8","-i","pipe:0",
                    "-an","-c:v","libx264","-pix_fmt","yuv444p","-y",str(target)],
                   check=True, timeout=60, capture_output=True,
                   input=b"".join(im.convert("RGB").tobytes()*4 for im in images))
    return target


def execute(root, operation, identity, args=()):
    parser = argparse.ArgumentParser(exit_on_error=False)
    vidu_cli.add_commands(parser.add_subparsers())
    parsed = parser.parse_args(["vidu", operation, "--id", identity, *args])
    return vidu_cli.dispatch(root, parsed, run_status, recover_step)


def _orientation_args(spec, anchors, preview):
    """Give the existing wording guard a measured contact ray, never a synthetic pose."""
    pair = preview["contact"]["closest_pair"]
    if not pair or spec.motion == "in_place":
        return []
    if spec.motion == "translate":
        if not (spec.amount or spec.amount_y):
            return []
    elif not spec.amount:
        return []
    left, top, right, bottom = anchors["actor-start"].getbbox()
    x, y = pair[1]
    args = ["--actor-at", str((left+right-1)/2), str((top+bottom-1)/2), "--target-at", str(x), str(y)]
    if spec.motion == "translate":
        return args + ["--to", str(x+spec.amount), str(y+spec.amount_y)]
    px, py = preview["pivot"]
    args += ["--pivot", str(px), str(py)]
    if spec.motion == "rotate_2d":
        return args + ["--turn", str(spec.amount)]
    if spec.axis == "horizontal":
        return args + ["--hinge-axis", "horizontal", "--to", str(x), str(py+spec.amount)]
    return args + ["--hinge-axis", "vertical", "--to", str(px+spec.amount), str(y)]


def prepare(root, identity, spec, anchors, preview, replay=None):
    first, last = root/"merged-start.png", root/"merged-end.png"
    args = ["--first", str(first), "--last", str(last), "--prompt=" + spec.intent,
            "--seed", "2101", "--duration", "1", "--resolution", "540p", "--frames", "8", "--fps", "8"]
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


def current(root, identity):
    session, frozen = vidu_cli._read_job(root, identity)
    if (session.mock_video is not None) != offline():
        raise ConflictError("后端模式已切换，请在原服务恢复")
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
        ref = runner.submission_proof(step.step_id)
        recover_step(root, ledger, step, step.request_id, Path(ref.path))
    return current(root, identity)[0]
