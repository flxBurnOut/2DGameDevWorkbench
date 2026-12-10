"""No provider requests: even the end-to-end submission uses the COIP in-memory transport."""
import base64
import hashlib
import io
import shutil
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from sprite_pipeline.api_app import create_api
from sprite_pipeline.asset_catalog import AssetCatalog
from sprite_pipeline.collaboration.contracts import digest
from sprite_pipeline.collaboration.structure_parser import PARSER_VERSION
from sprite_pipeline.coip import event_video
from sprite_pipeline.coip.event_stage import EventSpec, stage_images
from sprite_pipeline.coip.events import Command, Events, fingerprint
from sprite_pipeline.coip.ledger import ExperimentLedger
from sprite_pipeline.errors import ConflictError
from sprite_pipeline.jsonio import atomic_write_json
from sprite_pipeline.service import SpritePipelineService


def sprite(color, box):
    image = Image.new("RGBA", (32, 32))
    ImageDraw.Draw(image).rectangle(box, fill=color)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_COIP_OFFLINE", "1")
    monkeypatch.delenv("FORGE_COIP_FIXTURES", raising=False)
    def forbidden(*args, **kwargs):
        raise AssertionError("Unexpected network")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    service = SpritePipelineService(tmp_path)
    return Events(service)


def ref(ws, role, color):
    data = sprite(color, (4, 6, 14, 25))
    rec = ws.handle(Command(operation="reference", role=role, png=base64.b64encode(data).decode()))
    return {k:rec[k] for k in ("sha256", "version", "box", "part")}


def draft(ws):
    return dict(actor=ref(ws, "actor", "green"), prop=ref(ws, "prop", "blue"), size=[64,48], ground=40,
                intent="The actor moves a block to the right.", amount=8, actor_dx=8, gap=2)


def test_preview_geometry_and_bad_sources(workspace):
    data = draft(workspace)
    q = workspace.handle(Command(operation="preview",spec=data))
    assert q["valid"] and q["start"] != q["end"] and q["ground"] == 40
    assert q["contact"]["distance_px"] == 3
    for diff, code in [({"gap":-1},"OVERLAP"), ({"amount":510},"BOUNDS")]:
        assert workspace.handle(Command(operation="preview",spec={**data,**diff}))["code"] == code
    with pytest.raises(ValueError):
        workspace.handle(Command(operation="reference",role="prop",png="not a PNG"))
    assert not list(workspace.root.glob("*/event.json"))


def test_shared_structure_binding_and_edits(workspace):
    data = draft(workspace)
    actor = data["actor"]
    store = workspace.refs.structures
    folder = store.folder("1"*32)
    folder.mkdir(parents=True)
    source = workspace.refs.folder / (actor["sha256"]+".png")
    shutil.copyfile(source, folder/"source.png")
    mask = Image.new("L",(32,32))
    ImageDraw.Draw(mask).rectangle((8,8,10,12),fill=255)
    mask.save(folder/"hand.png")
    record = dict(id=folder.name, state="ready", source={"sha256":actor["sha256"]}, revision=1,
                  version=1, parser_version=PARSER_VERSION, pending=None)
    doc = dict(version=1,revision=1,source_sha256=actor["sha256"],
               data={"parts":[dict(id="hand", kind="hand", name="Hand",visibility="visible")]},
               masks=[dict(id="hand",file="hand.png",sha256=hashlib.sha256((folder/"hand.png").read_bytes()).hexdigest())])
    doc["token"] = digest(doc)
    atomic_write_json(folder/"revision-1.json", doc)
    store.save_record(record)
    with pytest.raises(ConflictError):
        workspace.handle(Command(operation="preview",spec=data))
    cached = workspace.refs.describe(actor["sha256"], "actor")
    assert cached["cache"] and cached["box"] == (8,8,11,13)
    other = ref(workspace,"actor","purple")
    assert other["sha256"] != actor["sha256"] and other["version"] == "alpha-v1"
    updated = {**actor, "version":cached["version"], "part":"hand","box":[4,6,6,10]}
    preview = workspace.handle(Command(operation="preview",spec={**data,"actor":updated}))
    assert preview["contact"]["distance_px"] > 3
    (folder/"hand.png").write_bytes(b"corrupted")
    with pytest.raises(ConflictError):
        workspace.refs.describe(actor["sha256"], "actor")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required for local fixture")
def test_freeze_cas_authorization_and_no_double_post(workspace, monkeypatch):
    data = draft(workspace)
    request = Command(operation="freeze",id="2"*32,revision=0,spec=data)
    def compete():
        try:
            return workspace.handle(request)
        except ConflictError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        pair = list(pool.map(lambda _:compete(),range(2)))
    assert pair.count(None) == 1
    row = next(r for r in pair if r)
    assert row["request"]["offline"] and row["request"]["max_paid_calls"] == 0
    args = dict(id=row["id"], revision=row["revision"])
    submit = dict(operation="submit", approval=row["approval"], authorized=True, spec=data, **args)
    for diff in ({"authorized":False},{"approval":"0"*64},{"spec":{**data,"gap":3}}):
        with pytest.raises(ConflictError):
            workspace.handle(Command(**{**submit, **diff}))
    workspace.handle(Command(operation="invalidate", **args))
    with pytest.raises(ConflictError):
        workspace.handle(Command(**submit))
    current = workspace.handle(Command(operation="freeze", spec=data, **args))
    args["revision"] = current["revision"]
    submit.update(**args,approval=current["approval"])
    real = event_video.execute
    calls = []
    def interrupt(root, action, identity, params):
        calls.append(action)
        if action == "submit":
            real(root, action, identity, params)
            raise OSError("lost return")
        return real(root,action,identity,params)
    monkeypatch.setattr(event_video,"execute",interrupt)
    assert workspace.handle(Command(**submit))["state"]=="unknown"
    assert workspace.handle(Command(operation="poll",**args))["state"]=="unknown"
    with pytest.raises(ConflictError):
        workspace.handle(Command(**submit))
    monkeypatch.setattr("sprite_pipeline.coip.event_delivery.SamBridge",lambda root: type("Missing",(),{"weights":root/"missing.pt"})())
    result = workspace.handle(Command(operation="recover",**args))
    assert calls==["submit","poll"] and result["state"]=="completed"
    assert result["result"]["verdict"]=="FALLBACK_MERGED"
    assert not result["result"]["applied_to_measured_tracks"]
    assert result["result"]["stage"]["actor_delta"]==[8,0]
    media = workspace.handle(Command(operation="playback",id=current["id"]))
    assert len(media["tracks"]["merged"])==8 and "actor" not in media["tracks"]
    assert media["measurements"]["accounts"]["Pre_Calibration"][0]["contact"]=="unknown"
    asset = AssetCatalog(workspace.service)
    saved = asset.detail(result["result"]["assetId"])
    file = asset.file(saved["id"],"package")
    assert file.read_bytes()[:2]==b"PK"
    file.write_bytes(b"tampered")
    with pytest.raises(ConflictError):
        asset.file(saved["id"],"package")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required for local fixture")
def test_no_proof_stays_unknown(workspace, monkeypatch):
    row=workspace.handle(Command(operation="freeze",revision=0,spec=draft(workspace)))
    root=workspace.path(row)
    step, _, ledger=event_video.current(root,row["id"])
    ledger.reserve(step.compiled,allow_new=True)
    ledger.unknown(step.request_id)
    row["state"]="unknown"
    workspace.save(row)
    def forbidden(*args):
        raise AssertionError("No automatic post")
    monkeypatch.setattr(event_video,"execute",forbidden)
    result=workspace.handle(Command(operation="recover",id=row["id"],revision=row["revision"]))
    assert result["state"]=="unknown" and len(ExperimentLedger(root/"ledger.db").history(step.request_id))==2


def test_http_and_catalog_scope(workspace):
    client=TestClient(create_api(service=workspace.service))
    assert client.post("/v1/interaction-events",json={"operation":"list"}).json()["data"]["items"]==[]
    assert client.post("/v1/interaction-events",json={"operation":"get","id":"../other"}).status_code==422
    assert client.post("/v1/interaction-events",json={"operation":"reference","role":"actor","png":"bad!"}).status_code==422
    assert client.post("/v1/interaction-events",json={"operation":"reference","role":"prop","png":"bm90IHBuZw=="}).status_code==422


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required for local fixture")
def test_force_guard_and_reopen_after_structure_change(workspace, monkeypatch):
    data = draft(workspace)
    with pytest.raises(ValueError, match="Push"):
        workspace.handle(Command(operation="freeze",revision=0,spec={**data,"intent":"Pull the block."}))
    assert workspace.handle(Command(operation="list"))["items"] == []
    row = workspace.handle(Command(operation="freeze",revision=0,spec={**data,"intent":"Push the block."}))
    assert row["preview"]["terminal_contact"]["distance_px"] == row["preview"]["contact"]["distance_px"]
    assert row["request"]["orientation"][0]["expected_force"] == "push"
    def invalid(*args):
        raise ConflictError("structure changed")
    monkeypatch.setattr("sprite_pipeline.coip.event_stage.References.resolve", invalid)
    stale = workspace.handle(Command(operation="get",id=row["id"]))
    assert stale["state"]=="stale" and "approval" not in stale
    with pytest.raises(ConflictError):
        workspace.handle(Command(operation="submit",id=row["id"],revision=1,authorized=True,approval=row["approval"],spec=row["spec"]))
    assert not ExperimentLedger(workspace.path(row)/"ledger.db").history(row["request"]["request_id"])


def test_read_only_ledger_extended_namespace(tmp_path):
    import sqlite3
    from contextlib import closing
    from sprite_pipeline.coip.ledger import readonly_uri
    from sprite_pipeline.jsonio import windows_io_path
    file = tmp_path / "交互 #1 %.sqlite"
    with closing(sqlite3.connect(file)) as db:
        db.execute("create table probe(a integer)")
    with closing(sqlite3.connect(readonly_uri(windows_io_path(file)), uri=True)) as db:
        assert db.execute("select count(*) from probe").fetchone() == (0,)
        with pytest.raises(sqlite3.OperationalError):
            db.execute("insert into probe values (5)")


def test_event_spec_serializer_omits_defaults_and_preserves_fingerprint(workspace):
    data = draft(workspace)
    spec = EventSpec.model_validate(data)
    dumped = spec.model_dump(mode="json")
    new_keys = ("amount_y", "axis", "tip_inset", "base_on_top", "attachments", "surface_reference")
    for key in new_keys:
        assert key not in dumped
    legacy_spec = dict(
        actor={**data["actor"], "box": list(data["actor"]["box"])},
        prop={**data["prop"], "box": list(data["prop"]["box"])},
        terminal=None, intent=data["intent"], motion="translate",
        gap=2, amount=8, actor_dx=8, actor_dy=0, moving=None, pivot=None, side="left", size=[64, 48],
        ground=40, sample=None,
    )
    assert dumped == legacy_spec
    base = dict(id="a"*32, revision=1, request={"request_id": "req-1"}, anchors={"merged-start": "0"*64}, fixture=None)
    assert fingerprint({**base, "spec": dumped}) == fingerprint({**base, "spec": legacy_spec})

    extended = EventSpec.model_validate({
        **data, "amount_y": 3, "axis": "horizontal", "tip_inset": 2, "base_on_top": False,
        "attachments": {"handle": [8, 10, 10, 12]}, "surface_reference": data["prop"],
    })
    ext_dump = extended.model_dump(mode="json")
    for key in new_keys:
        assert key in ext_dump
    assert EventSpec.model_validate(ext_dump) == extended


def test_vertical_translate_preview_and_freeze(workspace):
    data = {
        **draft(workspace),
        "motion": "translate",
        "amount": 0,
        "amount_y": 3,
        "actor_dx": 0,
        "actor_dy": 3,
        "intent": "The actor lowers the block downward.",
    }
    preview = workspace.handle(Command(operation="preview", spec=data))
    assert preview["valid"] and preview["start"] != preview["end"]
    assert preview["terminal_contact"]["distance_px"] == preview["contact"]["distance_px"]
    assert preview["kinematics"]["motion"] == "translate"
    assert preview["kinematics"]["amount"] == 0 and preview["kinematics"]["amount_y"] == 3
    assert preview["kinematics"]["attachments"] == []

    spec = EventSpec.model_validate(data)
    images, stage_data = stage_images(workspace.refs, spec)
    assert set(images) == {"actor-start", "prop-start", "actor-end", "prop-end", "merged-start", "merged-end", "stationary"}
    sbox, ebox = images["prop-start"].getbbox(), images["prop-end"].getbbox()
    assert (ebox[0] - sbox[0], ebox[1] - sbox[1]) == (0, 3)

    ori = event_video._orientation_args(spec, images, stage_data)
    x, y = stage_data["contact"]["closest_pair"][1]
    assert "--to" in ori
    idx = ori.index("--to")
    assert ori[idx + 1:idx + 3] == [str(x), str(y + 3)]

    if shutil.which("ffmpeg"):
        row = workspace.handle(Command(operation="freeze", revision=0, spec=data))
        assert row["state"] == "frozen"
        assert row["spec"]["amount_y"] == 3
        assert row["preview"]["kinematics"]["amount_y"] == 3
        assert set(row["anchors"]) == set(images)


def test_hinge_swing_with_attachments_and_surface_reference(workspace):
    bare = Image.new("RGBA", (32, 32))
    ImageDraw.Draw(bare).rectangle((4, 6, 15, 25), fill=(40, 90, 200, 255))
    door = bare.copy()
    handle_color = (240, 200, 30, 255)
    ImageDraw.Draw(door).rectangle((11, 14, 12, 15), fill=handle_color)

    def register(image, role):
        out = io.BytesIO()
        image.save(out, "PNG")
        rec = workspace.handle(Command(operation="reference", role=role, png=base64.b64encode(out.getvalue()).decode()))
        return {k: rec[k] for k in ("sha256", "version", "box", "part")}

    actor_ref = ref(workspace, "actor", "green")
    door_ref = register(door, "prop")
    surface_ref = register(bare, "surface_reference")
    assert surface_ref["part"] is None
    data = dict(
        actor=actor_ref,
        prop=door_ref,
        surface_reference=surface_ref,
        intent="The actor swings the hinged door panel open.",
        motion="hinge_swing",
        gap=2,
        amount=6,
        axis="vertical",
        tip_inset=1,
        moving=[4, 6, 16, 26],
        attachments={"handle": [11, 14, 13, 16]},
        size=[64, 48],
        ground=40,
    )
    preview = workspace.handle(Command(operation="preview", spec=data))
    assert preview["valid"] and preview["start"] != preview["end"]
    assert preview["kinematics"]["motion"] == "hinge_swing"
    assert preview["kinematics"]["axis"] == "vertical"
    assert preview["kinematics"]["tip_inset"] == 1
    assert preview["kinematics"]["attachments"] == ["handle"]

    spec = EventSpec.model_validate(data)
    images, stage_data = stage_images(workspace.refs, spec)
    end_pixels = images["prop-end"].load()
    handle_coords = [
        (x, y)
        for y in range(images["prop-end"].height)
        for x in range(images["prop-end"].width)
        if end_pixels[x, y] == handle_color
    ]
    assert len(handle_coords) == 4
    xs = [p[0] for p in handle_coords]
    ys = [p[1] for p in handle_coords]
    assert (max(xs) - min(xs) + 1, max(ys) - min(ys) + 1) == (2, 2)

    horiz_data = {**data, "axis": "horizontal", "amount": -6, "ground": 40}
    horiz_spec = EventSpec.model_validate(horiz_data)
    horiz_images, horiz_stage = stage_images(workspace.refs, horiz_spec)
    horiz_ori = event_video._orientation_args(horiz_spec, horiz_images, horiz_stage)
    assert "--hinge-axis" in horiz_ori and horiz_ori[horiz_ori.index("--hinge-axis") + 1] == "horizontal"
    hx, _ = horiz_stage["contact"]["closest_pair"][1]
    _, hpy = horiz_stage["pivot"]
    assert horiz_ori[horiz_ori.index("--to") + 1:horiz_ori.index("--to") + 3] == [str(hx), str(hpy - 6)]

    if shutil.which("ffmpeg"):
        row = workspace.handle(Command(operation="freeze", revision=0, spec=data))
        assert row["state"] == "frozen"
        assert row["preview"]["kinematics"]["attachments"] == ["handle"]
        assert "surface_reference" in row["spec"]
        # Mutating the surface_reference source image must invalidate the frozen record on get.
        (workspace.refs.folder / (surface_ref["sha256"] + ".png")).write_bytes(b"corrupted")
        stale = workspace.handle(Command(operation="get", id=row["id"]))
        assert stale["state"] == "stale"
