"""Exercise the real offline video, SAM, reconstruction and delivery paths in one private root."""
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

from PIL import Image
from sprite_pipeline.coip import event_delivery, event_video
from sprite_pipeline.coip.backends.tokenhub_video import opaque_anchor, sprite_matte
from sprite_pipeline.coip.sam_bridge import SamBridge


def pair(i):
    dx = min(6, max(0, (i - 4) // 2))
    x = 2 + i // 2 if i < 4 else (4 + dx if i <= 18 else 6)
    actor, prop = (Image.new("RGBA", (32, 32)) for _ in range(2))
    actor.paste((220, 40, 40, 255), (x, 12, x + 8, 28))
    prop.paste((40, 90, 220, 255), (12 + dx, 14, 20 + dx, 28))
    return actor, prop


def publish_fixture(root, *, video_only=False):
    assert event_video.offline() and os.environ["FORGE_TEST_ISOLATED"] == "1"
    frames = [pair(i) for i in range(25)]
    merged = [Image.alpha_composite(prop, actor) for actor, prop in frames]
    anchors = {"stationary": Image.new("RGBA", merged[0].size)}
    for suffix, i in (("start", 0), ("end", -1)):
        anchors["actor-" + suffix], anchors["prop-" + suffix] = frames[i]
        anchors["merged-" + suffix] = merged[i]
    hashes = {}
    for key, image in anchors.items():
        path = root / (key + ".png")
        image.save(path)
        hashes[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    matte = sprite_matte([merged[0], merged[-1]])
    clip = root / "source.mp4"
    width, height = opaque_anchor(merged[0], matte).size
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                    "-s", f"{width}x{height}", "-framerate", "24", "-i", "pipe:0", "-an",
                    "-c:v", "libx264rgb", "-crf", "0", "-video_track_timescale", "12288", str(clip)],
                   input=b"".join(opaque_anchor(im, matte).tobytes() for im in merged), check=True, timeout=60)
    interaction = dict(version=1, contact=[0.16, 0.76], contact_first=True, sampling="rd_variable_hold")
    identity = "sam-e2e"
    preview = event_video.execute(root, "preview", identity, [
        "--first", str(root / "merged-start.png"), "--last", str(root / "merged-end.png"),
        "--prompt", "Push the crate", "--duration", "1", "--frames", "8", "--fps", "8",
        "--research-offline", "--ground-y", "28", "--mock-video", str(clip),
        "--conditioning", json.dumps(dict(research_offline=True, background_mode="legacy_scalar")),
        "--interaction", json.dumps(interaction)])
    token = preview["steps"][0]["approval_token"]
    submit = event_video.execute(root, "submit", identity, ["--approve", token])
    assert submit["steps"][0]["state"] == "submitted", submit
    poll = event_video.execute(root, "poll", identity)
    assert poll["steps"][0]["state"] == "completed", poll
    native = json.loads((root / "coip-video" / (token + ".json")).read_bytes())
    assert native["source"]["sha256"] == hashlib.sha256(clip.read_bytes()).hexdigest()
    assert len(native["frames"]) == len(frames)
    if video_only:
        print(json.dumps(dict(video_only=True, sam_tracking_calls=0, sam_receipt_verified=False)))
        return
    kin = dict(motion="translate", pivot=[16, 21], amount=6, amount_y=0, axis="vertical",
               tip_inset=0, base_on_top=True, attachments=[], effector_box=list(frames[0][0].getbbox()),
               target_box=list(frames[0][1].getbbox()), effector_part="hand", target_part="crate",
               delivery_total_ticks=24, interaction=interaction)
    record = dict(id=identity, anchors=hashes, spec=dict(actor_dx=4, actor_dy=0, size=[32, 32]),
                  preview=dict(ground=28, kinematics=kin),
                  request=dict(approval_token=token, generation=preview["generation"], expected_total_ticks=24))
    result = event_delivery.publish(root, record, replay=None)
    score = json.loads((root / "measurements.json").read_bytes())
    contract, gif, _ = event_delivery.inspect_delivery(root / "delivery.zip", measurements=score)
    assert gif == (root / "preview.gif").read_bytes()
    with ZipFile(root / "delivery.zip") as package:
        assert json.loads(package.read("stage.json")) == contract["stage"]
    receipts = [json.loads(p.read_bytes()) for p in (root / "sam-jobs").glob("track-*/output/receipt.json")]
    assert receipts and score["source"] == "sam-auto-subparts"
    for receipt in receipts:
        assert receipt["weights_sha256"] == SamBridge(root).profile["weightsSha256"]
        assert receipt["paid_calls_measured"] is True and receipt["paid_calls"] == 0
        assert receipt["network_egress_attempts"] == 0 and receipt["source_unchanged"] is True
        assert [f["sha256"] for f in receipt["source_frames"]] == [f["sha256"] for f in native["frames"]]
    kr = score["kinematic_reconstruction"]
    assert kr["sampling"]["indices"][-1] == len(frames) - 1
    assert all(len(rows) == len(frames) for rows in score["accounts"].values())
    temporal = kr["temporal_rd"]
    if contract["verdict"] == event_delivery.PASS:
        assert temporal["dual_track_feasible"] and temporal["audit"]["causal_ok"]
    else:
        assert temporal["fallback_schedule_audit"]["schedule_ok"] and score["reasons"]
    assert kr["sampling"]["indices"] == contract["stage"]["source_indices"]
    assert temporal["hold_ticks"] == contract["stage"]["hold_ticks"]
    print(json.dumps(dict(result=result, sam_tracking_calls=len(receipts),
                          sam_receipt_verified=True, hold_ticks=contract["stage"]["hold_ticks"])))


def verify_export(path):
    """Check the actual Forge bytes shared with JS import, staging and Godot."""
    with ZipFile(path) as outer:
        entry, = json.loads(outer.read("forge-assets.json"))["entries"]
        files = {}
        for descriptor in entry["files"]:
            raw = outer.read(descriptor["path"])
            assert len(raw) == descriptor["bytes"]
            assert hashlib.sha256(raw).hexdigest() == descriptor["sha256"]
            files[Path(descriptor["path"]).name] = raw
    assert len(files) == 7
    score = json.loads(files["measurements.json"])
    inner = path.with_suffix(".inner.zip")
    inner.write_bytes(files["dual-track.zip"])
    contract, gif, _ = event_delivery.inspect_delivery(inner, measurements=score)
    assert contract["format"] == "coip-dual-track-v2" and gif == files["preview.gif"]
    stage = contract["stage"]
    w, h = stage["size"]
    for account in score["accounts"].values():
        assert all(account[i]["index"] == i for i in stage["source_indices"])
    with ZipFile(BytesIO(files["dual-track.zip"])) as package:
        for role in ("actor", "prop", "merged"):
            track = json.loads(package.read(role + "/manifest.json"))
            sheet = Image.open(BytesIO(package.read(role + "/spritesheet.png"))).convert("RGBA")
            columns = sheet.width // w
            for i, ref in enumerate(track["frames"]):
                frame = Image.open(BytesIO(package.read(role + "/" + ref["path"]))).convert("RGBA")
                x, y = i % columns * w, i // columns * h
                assert frame.tobytes() == sheet.crop((x, y, x + w, y + h)).tobytes()
            with Image.open(BytesIO(package.read(role + "/preview.gif"))) as preview:
                duration = 0
                for i in range(preview.n_frames):
                    preview.seek(i)
                    duration += preview.info["duration"]
                assert duration * stage["base_hz"] == stage["total_ticks"] * 1000


if __name__ == "__main__":
    if sys.argv[1] == "--verify":
        for filename in sys.argv[2:]:
            verify_export(Path(filename))
    elif sys.argv[1] == "--video-only":
        publish_fixture(Path(sys.argv[2]).resolve(), video_only=True)
    else:
        publish_fixture(Path(sys.argv[1]).resolve())
