"""No provider requests: even the end-to-end submission uses the COIP in-memory transport."""
import base64
import hashlib
import io
import json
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
from sprite_pipeline.coip import event_delivery, event_video
from sprite_pipeline.coip.backends.tokenhub_video import TokenHubVideoBackend
from sprite_pipeline.coip.event_stage import EventSpec, stage_images
from sprite_pipeline.coip.events import Command, Events, fingerprint
from sprite_pipeline.coip.ledger import ExperimentLedger, LedgerConflict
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


def test_timing_roundtrip_and_wire(workspace):
    data = draft(workspace)
    original = EventSpec.model_validate(data).model_dump(mode="json")
    assert "interaction" not in original
    policy = dict(version=1, contact=[.2, .8], response=[.3, .6], max_delay_ms=300)
    for invalid in [dict(contact=[.4, .4]), dict(response=[.1, .3]), dict(contact=[-1, 1]),
                    dict(max_delay_ms=-1), dict(version=2), dict(send_timing=1), dict(contact_first=1)]:
        with pytest.raises(ValueError):
            EventSpec.model_validate(dict(data, interaction={**policy, **invalid}))
    base = workspace.handle(Command(operation="preview", spec=data))
    legacy = EventSpec.model_validate(dict(data, interaction=policy)).model_dump(mode="json")
    assert "contact_first" not in legacy["interaction"]
    assert "interruption" not in legacy["interaction"]
    diagnostic = dict(data, interaction=dict(policy, interruption={"physics_hz": 120}))
    observed = workspace.handle(Command(operation="preview", spec=diagnostic))
    assert observed["kinematics"]["interaction"]["interruption"]["physics_hz"] == 120
    assert not observed["constraints"]["interruption"]["references_ready"]
    assert observed["constraints"]["timing_cue"] == ""
    assert observed["start"] == base["start"] and observed["end"] == base["end"]
    for index, send in enumerate((False, True), 1):
        spec = dict(data, interaction=dict(policy, send_timing=send, contact_first=True))
        preview = workspace.handle(Command(operation="preview", spec=spec))
        assert preview["start"] == base["start"] and preview["end"] == base["end"]
        assert preview["kinematics"]["target_box"]
        assert preview["constraints"]["native_trajectory_control"] is False
        order = preview["constraints"]["contact_order"]
        assert order["sent_to_model"] is send and order["requires_source_review"]
        assert order["initial_gap_px"] == 3 and not order["registered_parts"]
        assert ("until visible contact" in preview["constraints"]["timing_cue"]) == send
        if not shutil.which("ffmpeg"):
            continue
        frozen = workspace.handle(Command(operation="freeze", id=str(index)*32, revision=0, spec=spec))
        assert frozen["spec"]["interaction"]["send_timing"] is send
        assert ("20%–80%" in str(frozen["request"]["conditions"])) == send
        assert ("until visible contact" in str(frozen["request"]["conditions"])) == send
        assert frozen["request"]["max_paid_calls"] == 0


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
@pytest.mark.parametrize("legacy", [False, True])
def test_interrupted_delivery_verifies_native_archive_before_local_recovery(workspace, monkeypatch, legacy):
    data = draft(workspace)
    row = workspace.handle(Command(operation="freeze", revision=0, spec=data))
    args = dict(id=row["id"], revision=row["revision"])
    workspace.handle(Command(operation="submit", approval=row["approval"], authorized=True, spec=data, **args))
    root = workspace.path(row)
    step, _, ledger = event_video.current(root, row["id"])
    success = TokenHubVideoBackend._success
    backends = []

    def capture(self, compiled, result):
        backends.append(self)
        if legacy:
            result = result.model_copy(update={"sprite_manifest": None})
        return success(self, compiled, result)

    monkeypatch.setattr(TokenHubVideoBackend, "_success", capture)
    # Interrupt between durable provider completion and local publication.
    assert event_video.execute(root, "poll", row["id"])["steps"][0]["state"] == "completed"
    backend, = backends
    result = ledger.result(step.request_id)
    native = root / "coip-video" / f"{step.approval_token}.json"
    folder = root / "coip-vidu" / step.approval_token
    sprites, upload = folder / "sprites.json", folder / "upload.json"
    originals = {path: path.read_bytes() for path in (native, sprites, upload)}
    if legacy:
        assert "sprite_manifest" not in result.model_dump()
    else:
        assert result.sprite_manifest.read_bytes(root) == originals[sprites]
    history = ledger.history(step.request_id)
    monkeypatch.setattr(TokenHubVideoBackend, "_submit", lambda *a: pytest.fail("unexpected resubmission"))
    monkeypatch.setattr(TokenHubVideoBackend, "_vidu_clip", lambda *a: pytest.fail("unexpected provider poll"))
    monkeypatch.setattr(event_delivery, "SamBridge", lambda root: type("Missing", (), {"weights": root / "missing.pt"})())
    for change in ("order", "pts", "matte", "sampling"):
        if change == "matte":
            values = json.loads(originals[upload])
            values["tolerance"] += 1
            atomic_write_json(upload, values)
        elif change == "sampling":
            values = json.loads(originals[sprites])
            values["source_indices"][1] = -1
            atomic_write_json(sprites, values)
        else:
            values = json.loads(originals[native])
            if change == "order":
                values["frames"].reverse()
            else:
                values["pts_seconds"] = [t * 2 for t in values["pts_seconds"]]
            atomic_write_json(native, values)
            if change == "order" or not legacy:
                # Rebind both replaceable manifests. The receipt still fixes frame order and new PTS.
                saved = json.loads(originals[sprites])
                saved["native_manifest"]["sha256"] = hashlib.sha256(native.read_bytes()).hexdigest()
                atomic_write_json(sprites, saved)
        with pytest.raises(LedgerConflict):
            backend.poll(result.provider_job_id)
        with pytest.raises(LedgerConflict):
            event_delivery.publish(root, row)
        interrupted = workspace.handle(Command(operation="recover", **args))
        assert interrupted["receipt"]["interrupted"] and not (root / "delivery.zip").exists()
        for path, original in originals.items():
            path.write_bytes(original)
    assert workspace.handle(Command(operation="recover", **args))["state"] == "completed"
    assert ledger.history(step.request_id) == history


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required for local fixture")
def test_damaged_delivery_needs_explicit_local_recovery_and_preserves_originals(workspace, monkeypatch):
    data = draft(workspace)
    data["interaction"] = dict(version=1, contact=[.2, .8], interruption={"physics_hz": 120})
    row = workspace.handle(Command(operation="freeze", revision=0, spec=data))
    args = dict(id=row["id"], revision=row["revision"])
    workspace.handle(Command(operation="submit", approval=row["approval"], authorized=True, spec=data, **args))
    monkeypatch.setattr(event_delivery, "SamBridge", lambda root: type("Missing", (), {"weights": root / "missing.pt"})())
    done = workspace.handle(Command(operation="poll", **args))
    assert done["state"] == "completed"
    root = workspace.path(row)
    ledger = ExperimentLedger(root / "ledger.db")
    history = ledger.history(row["request"]["request_id"])
    record = root.parent / "event.json"
    original_record = record.read_bytes()
    asset_id = "event:" + row["id"]
    catalog = AssetCatalog(workspace.service)
    assert any(asset["id"] == asset_id for asset in catalog.list()["assets"])
    # A changed clock in event.json must not override the stage inside the verified ZIP.
    changed = json.loads(original_record)
    changed["result"]["stage"]["fps"] += 1
    atomic_write_json(record, changed)
    assert workspace.record(row["id"])["state"] == "attention_required"
    assert workspace.handle(Command(operation="recover", **args))["state"] == "attention_required"
    changed.pop("delivery_digest")  # Older records are checked against the package on playback.
    atomic_write_json(record, changed)
    with pytest.raises(ConflictError):
        workspace.handle(Command(operation="playback", id=row["id"]))
    record.write_bytes(original_record)
    # A same-length change must invalidate a previously listed delivery after reopening.
    damaged = root / "delivery.zip"
    damaged.write_bytes(b"!" * damaged.stat().st_size)
    untouched = root / "preview.gif"
    preview_stat = untouched.stat()
    workspace = Events(workspace.service)
    monkeypatch.setattr(event_video, "execute", lambda *a: pytest.fail("local repair touched the provider"))
    for command in (Command(operation="get", id=row["id"]), Command(operation="poll", **args)):
        unavailable = workspace.handle(command)
        assert unavailable["state"] == "attention_required" and not unavailable["result"]
    assert workspace.handle(Command(operation="list"))["items"][0]["state"] == "attention_required"
    assert not any(asset["id"] == asset_id for asset in catalog.list()["assets"])
    assert record.read_bytes() == original_record

    recover = Command(operation="recover", **args)
    manifest = root / "coip-vidu" / row["request"]["approval_token"] / "sprites.json"
    original = manifest.read_bytes()
    manifest.write_bytes(original + b" ")
    assert workspace.handle(recover)["state"] == "attention_required"
    assert record.read_bytes() == original_record
    manifest.write_bytes(original)
    restored = workspace.handle(recover)
    assert restored["state"] == "completed" and restored["result"]["stage"] == done["result"]["stage"]
    assert restored["result"]["verdict"] == done["result"]["verdict"]
    assert damaged.read_bytes() == b"!" * damaged.stat().st_size
    assert untouched.stat().st_mtime_ns == preview_stat.st_mtime_ns
    assert catalog.detail(asset_id)["contentHash"] == restored["result"]["sha256"]
    assert catalog.file(asset_id, "package").read_bytes()[:2] == b"PK"
    roots = []
    monkeypatch.setattr("sprite_pipeline.coip.events.reading_frames", lambda path, *_: roots.append(path) or {})
    assert workspace.handle(Command(operation="playback", id=row["id"]))["tracks"]["merged"]
    assert roots == [root]
    assert workspace.handle(recover) == restored
    untouched.unlink()
    repaired = workspace.handle(recover)
    assert repaired["state"] == "completed" and repaired["result"]["sha256"] == restored["result"]["sha256"]
    assert catalog.file(asset_id, "preview").is_file()
    assert ledger.history(row["request"]["request_id"]) == history


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required for local fixture")
def test_recovery_requires_original_mode_and_receipt_and_never_reauthorizes(workspace, monkeypatch):
    data = draft(workspace)
    row = workspace.handle(Command(operation="freeze", revision=0, spec=data))
    args = dict(id=row["id"], revision=row["revision"])
    database = workspace.path(row) / "ledger.db"
    before = database.read_bytes()
    submit = Command(operation="submit", approval=row["approval"], authorized=True, spec=data, **args)
    original = workspace.handle(submit)
    accepted = database.read_bytes()
    recover = Command(operation="recover", **args)
    monkeypatch.setattr(TokenHubVideoBackend, "_submit", lambda *a: pytest.fail("unexpected new request"))
    submitted = workspace.record(row["id"])
    workspace.save(dict(submitted, receipt=dict(submitted["receipt"], job_id="different-job")))
    with monkeypatch.context() as changed:
        changed.setattr(event_video, "execute", lambda *a: pytest.fail("polling an unrelated job"))
        assert workspace.handle(recover)["state"] == "unknown"
    workspace.save(submitted)
    with monkeypatch.context() as changed:
        changed.delenv("FORGE_COIP_OFFLINE")
        changed.setattr(event_video, "execute", lambda *a: pytest.fail("backend mode changed"))
        with pytest.raises(ConflictError):
            workspace.handle(recover)
    database.unlink()
    assert workspace.handle(recover)["state"] == "unknown"
    assert not database.exists()
    database.write_bytes(before)
    unknown = workspace.handle(recover)
    assert unknown["state"] == "unknown" and "approval" not in unknown
    assert unknown["receipt"]["job_id"] == original["receipt"]["job_id"]
    with pytest.raises(ConflictError):
        workspace.handle(submit)
    database.write_bytes(accepted)
    monkeypatch.setattr(event_delivery, "SamBridge", lambda root: type("Missing", (), {"weights": root / "missing.pt"})())
    assert workspace.handle(recover)["state"] == "completed"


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


@pytest.mark.parametrize("lang,valid", [
    ("Pull the handle", True), ("拉动把手", True), ("推动把手", False), ("Push the handle", False),
    ("不要推，拉动把手，然后松手", True),
])
def test_hinge_receiving_point_and_wording_before_freeze(workspace, lang, valid):
    def register(role, art):
        buf = io.BytesIO()
        art.save(buf, "PNG")
        rec = workspace.handle(Command(operation="reference", role=role,
                                       png=base64.b64encode(buf.getvalue()).decode()))
        return {k: rec[k] for k in ("sha256", "version", "box", "part")}

    a, p = Image.new("RGBA", (64,40)), Image.new("RGBA", (64,40))
    a.paste("blue", (2,11,9,26))
    p.paste("brown", (20,8,45,31))
    p.putpixel((26,17), (255,255,10,255))
    handle = [26,17,27,18]
    data = dict(actor=register("actor", a), prop={**register("prop", p), "box": handle},
                motion="hinge_swing", pivot=(20,30), amount=12, side="stage", gap=0,
                intent=lang, size=a.size, attachments={"handle":handle})
    preview = workspace.handle(Command(operation="preview", spec=data))
    assert preview["valid"] is valid and preview["target_end"] == (23,17)
    assert preview["orientation"]["expected_force"] == "pull"
    if not valid:
        assert preview["code"] == "ORIENTATION"
        with pytest.raises(ValueError, match="Pull"):
            workspace.handle(Command(operation="freeze", spec=data, revision=0))
        assert not workspace.root.exists() or not list(workspace.root.glob("*/event.json"))
    elif shutil.which("ffmpeg"):
        frozen = workspace.handle(Command(operation="freeze", spec=data, revision=0))
        assert frozen["request"]["orientation"][0]["expected_force"] == "pull"


def test_static_witness_shrinking_hinge_and_local_alpha(workspace):
    def bind(role, raw):
        art = workspace.handle(Command(operation="reference", role=role, png=base64.b64encode(raw).decode()))
        return {key: art[key] for key in ("sha256","version","box","part")}
    a = bind("actor", sprite("green", (0,13,4,23)))
    p = bind("prop", sprite("brown", (0,8,20,26)))
    spec = dict(actor=a, prop=p, size=[32,40], intent="Swing", amount=8, motion="hinge_swing", gap=2)
    images, meta = stage_images(workspace.refs, EventSpec(**spec))
    assert images["prop-start"].getbbox()[2] - images["prop-start"].getbbox()[0] == 21
    assert images["prop-end"].getbbox()[2] - images["prop-end"].getbbox()[0] == 9
    staged = {}
    for key in ("actor", "prop"):
        buf = io.BytesIO()
        images[key + "-start"].save(buf, "PNG")
        staged[key] = bind(key, buf.getvalue())
    manual, _ = stage_images(workspace.refs, EventSpec(**{
        **spec, **staged, "side": "stage", "gap": 0, "ground": meta["ground"]}))
    for key in ("prop-start", "prop-end", "merged-start", "merged-end"):
        assert manual[key].tobytes() == images[key].tobytes()
    blocked = workspace.handle(Command(operation="preview", spec=dict(spec, amount=36)))
    assert not blocked["valid"] and blocked["code"] == "BOUNDS"
    data = dict(spec, motion="translate", moving=[10,8,14,16], amount=3, intent="pull")
    row = workspace.handle(Command(operation="preview", spec=data))
    assert row["valid"] and row["target_fixed"] and row["target_end"] is None
    assert row["orientation"]["status"] == "geometry_missing"
    terminal = Image.open(io.BytesIO(sprite("brown", (0,8,20,26)))).convert("RGBA")
    terminal.putpixel((4,7), (200,100,50,255))
    buf = io.BytesIO()
    terminal.save(buf, "PNG")
    term = {**bind("terminal", buf.getvalue()), "box":[4,7,5,8]}
    row = workspace.handle(Command(operation="preview", spec=dict(
        spec, motion="translate", amount=0, terminal=term, approved_new_colors=[[200,100,50]])))
    assert not row["valid"] and "透明位置" in row["message"]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required for local fixture")
def test_geometry_fingerprint_and_legacy_recheck(workspace):
    original = workspace.handle(Command(operation="freeze", revision=0, spec=draft(workspace)))
    row = workspace.record(original["id"])
    assert row["geometry_version"] == 2
    row["preview"]["kinematics"]["amount"] += 1
    assert fingerprint(row) != row["approval"]
    workspace.save(row)
    with pytest.raises(ConflictError):
        workspace.record(original["id"])
    row.pop("geometry_version")
    row["approval"] = fingerprint(row)
    workspace.save(row)
    assert workspace.handle(Command(operation="get", id=row["id"]))["state"] == "stale"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required for local fixture")
def test_legacy_recovery_checks_derived_geometry_without_resubmitting(workspace, monkeypatch):
    frozen = workspace.handle(Command(operation="freeze", revision=0, spec=draft(workspace)))
    row = workspace.record(frozen["id"])
    row.pop("geometry_version")
    row["approval"] = fingerprint(row)
    row["state"] = "submitted"
    expected = row["preview"]["kinematics"].copy()
    row["preview"]["kinematics"]["amount"] += 1
    workspace.save(row)
    calls, published = [], []

    def completed(root, action, identity, args):
        calls.append(action)
        return {"steps": [{"request_id": row["request"]["request_id"], "state": "completed",
                           "approval_token": row["request"]["approval_token"]}]}

    def deliver(root, record, replay):
        published.append(record["preview"]["kinematics"])
        return {"local": True}

    monkeypatch.setattr(event_video, "execute", completed)
    monkeypatch.setattr("sprite_pipeline.coip.events.publish", deliver)
    cmd = Command(operation="recover", id=row["id"], revision=row["revision"])
    assert workspace.handle(cmd)["state"] == "attention_required"
    assert not published and calls == ["poll"]
    retry = workspace.record(row["id"])
    assert retry["receipt"]["state"] == "completed"
    retry["preview"].pop("kinematics")  # pre-kinematics v1 record
    workspace.save(retry)
    assert workspace.handle(cmd)["state"] == "completed"
    assert calls == ["poll", "poll"]
    assert published == [expected]
    assert "kinematics" not in workspace.record(row["id"])["preview"]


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
    # The free rim is tapered by one pixel, moving this corner inwards.
    assert horiz_ori[horiz_ori.index("--to") + 1:horiz_ori.index("--to") + 3] == [str(hx + 1), str(hpy - 6)]
    assert horiz_images["prop-end"].getpixel((hx + 1, hpy - 6))[3] == 255

    if shutil.which("ffmpeg"):
        row = workspace.handle(Command(operation="freeze", revision=0, spec=data))
        assert row["state"] == "frozen"
        assert row["preview"]["kinematics"]["attachments"] == ["handle"]
        assert "surface_reference" in row["spec"]
        # Mutating the surface_reference source image must invalidate the frozen record on get.
        (workspace.refs.folder / (surface_ref["sha256"] + ".png")).write_bytes(b"corrupted")
        stale = workspace.handle(Command(operation="get", id=row["id"]))
        assert stale["state"] == "stale"


def test_stone_pressure_plate_normal_entry_parity_and_localized_change_guards(workspace, monkeypatch):
    import json
    import zipfile
    from pathlib import Path
    import numpy as np

    plate_dir = Path(__file__).resolve().parent / "fixtures" / "stone_pressure_plate"
    actor_start = Image.open(plate_dir / "actor-start.png").convert("RGBA")
    prop_start = Image.open(plate_dir / "prop-start.png").convert("RGBA")
    prop_end = Image.open(plate_dir / "prop-end.png").convert("RGBA")
    merged_end = Image.open(plate_dir / "merged-end.png").convert("RGBA")
    stationary_mask = Image.open(plate_dir / "stationary-mask.png").convert("L")
    c_new = json.loads((plate_dir / "C_new.json").read_text(encoding="utf-8"))
    approved = [
        [int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16)]
        for h in c_new["approved"]
    ]
    body_mask = Image.fromarray(
        ((np.array(prop_start)[:, :, 3] > 0) & (np.array(stationary_mask) < 128)).astype(np.uint8) * 255,
        mode="L",
    )
    moving_box = list(body_mask.getbbox())

    def register(image: Image.Image, role: str) -> dict:
        buf = io.BytesIO()
        image.save(buf, "PNG")
        rec = workspace.handle(
            Command(operation="reference", role=role, png=base64.b64encode(buf.getvalue()).decode())
        )
        return {k: rec[k] for k in ("sha256", "version", "box", "part")}

    a_ref = register(actor_start, "actor")
    p_ref = register(prop_start, "prop")
    t_ref = register(prop_end, "terminal")
    t_ref["box"] = list(c_new["stage_roi_half_open"])
    t_ref["part"] = None

    base_spec = {
        "actor": a_ref,
        "prop": p_ref,
        "terminal": t_ref,
        "intent": "Actor steps onto stone pressure plate, dropping slab 3 px and lighting front rune.",
        "motion": "translate",
        "gap": 0,
        "amount": 0,
        "amount_y": 3,
        "actor_dx": 0,
        "actor_dy": 3,
        "side": "stage",
        "moving": moving_box,
        "base_on_top": True,
        "approved_new_colors": approved,
        "size": [128, 128],
        "ground": 106,
    }

    preview = workspace.handle(Command(operation="preview", spec=base_spec))
    assert preview["valid"] is True
    assert preview["contact"]["distance_px"] == 1.0
    assert preview["terminal_contact"]["distance_px"] == 1.0
    assert preview["kinematics"]["approved_new_colors"] == approved
    assert preview["kinematics"]["change_region_box"] == list(c_new["stage_roi_half_open"])

    images, _ = stage_images(workspace.refs, EventSpec.model_validate(base_spec))
    assert images["prop-end"].tobytes() == prop_end.tobytes()
    assert images["merged-end"].tobytes() == merged_end.tobytes()

    # Negative test 1: 漏亮 (unlit translated terminal with 0 approved new pixels inside ROI)
    unlit_arr = np.array(prop_end, dtype=np.uint8)
    rx0, ry0, rx1, ry1 = c_new["stage_roi_half_open"]
    unlit_arr[ry0:ry1, rx0:rx1] = np.array(prop_start, dtype=np.uint8)[ry0:ry1, rx0:rx1]
    t_unlit = register(Image.fromarray(unlit_arr, mode="RGBA"), "terminal")
    t_unlit["box"] = list(c_new["stage_roi_half_open"])
    t_unlit["part"] = None
    miss_glow = workspace.handle(Command(operation="preview", spec={**base_spec, "terminal": t_unlit}))
    assert miss_glow["valid"] is False

    # Negative test 2: 越界改色 (unapproved color inside ROI + approved glow outside ROI)
    bad_color_arr = np.array(prop_end, dtype=np.uint8)
    bad_color_arr[ry0 + 1, rx0 + 1, :3] = (0, 255, 0)
    t_bad_col = register(Image.fromarray(bad_color_arr, mode="RGBA"), "terminal")
    t_bad_col["box"] = list(c_new["stage_roi_half_open"])
    t_bad_col["part"] = None
    assert workspace.handle(Command(operation="preview", spec={**base_spec, "terminal": t_bad_col}))["valid"] is False

    oob_arr = np.array(prop_end, dtype=np.uint8)
    oob_arr[ry0, rx0 - 2, :3] = tuple(approved[0])
    t_oob = register(Image.fromarray(oob_arr, mode="RGBA"), "terminal")
    t_oob["box"] = list(c_new["stage_roi_half_open"])
    t_oob["part"] = None
    assert workspace.handle(Command(operation="preview", spec={**base_spec, "terminal": t_oob}))["valid"] is False

    # Negative test 3: 擅改底座 (unauthorized base pixel tampered outside change region)
    tamper_arr = np.array(prop_end, dtype=np.uint8)
    tamper_arr[102, 62, :3] = (200, 30, 30)
    t_tamper = register(Image.fromarray(tamper_arr, mode="RGBA"), "terminal")
    t_tamper["box"] = list(c_new["stage_roi_half_open"])
    t_tamper["part"] = None
    assert workspace.handle(Command(operation="preview", spec={**base_spec, "terminal": t_tamper}))["valid"] is False

    # Test top placement support as well
    top_preview = workspace.handle(
        Command(
            operation="preview",
            spec={
                "actor": ref(workspace, "actor", "green"),
                "prop": ref(workspace, "prop", "red"),
                "intent": "Step from top.",
                "motion": "translate",
                "gap": 1,
                "amount": 0,
                "amount_y": 2,
                "actor_dx": 0,
                "actor_dy": 2,
                "side": "top",
                "size": [48, 48],
                "ground": 44,
            },
        )
    )
    assert top_preview["valid"] is True

    # Legacy default EventSpec serialization non-regression (no approved_new_colors key emitted when None)
    legacy_spec = EventSpec.model_validate(draft(workspace)).model_dump(mode="json")
    assert "approved_new_colors" not in legacy_spec
    assert legacy_spec["side"] == "left"

    # Full normal Events flow: freeze -> offline submit -> playback + AssetCatalog + P_S1 exact byte match
    if shutil.which("ffmpeg"):
        monkeypatch.setenv("FORGE_COIP_OFFLINE", "1")
        monkeypatch.setattr(
            "sprite_pipeline.coip.event_delivery.SamBridge",
            lambda root: type("Missing", (), {"weights": root / "missing.pt", "python": root / "missing-py"})(),
        )
        frozen = workspace.handle(Command(operation="freeze", revision=0, spec=base_spec))
        assert frozen["state"] == "frozen"
        done = workspace.handle(
            Command(
                operation="submit",
                id=frozen["id"],
                revision=frozen["revision"],
                spec=EventSpec.model_validate(frozen["spec"]),
                approval=frozen["approval"],
                authorized=True,
            )
        )
        if done["state"] in ("submitted", "processing"):
            done = workspace.handle(
                Command(operation="poll", id=frozen["id"], revision=frozen["revision"])
            )
        assert done["state"] == "completed"
        pb = workspace.handle(Command(operation="playback", id=frozen["id"]))
        assert len(pb["tracks"]["merged"]) == 8
        assert "raw_observed" in pb.get("comparators", {})
        saved = AssetCatalog(workspace.service).detail(done["result"]["assetId"])
        assert saved["id"] == done["result"]["assetId"]
        pkg_path = workspace.file(workspace.record(frozen["id"]), "package")
        with zipfile.ZipFile(pkg_path) as zf:
            p_s1 = Image.open(io.BytesIO(zf.read("prop-terminal.png"))).convert("RGBA")
        assert p_s1.tobytes() == prop_end.tobytes()


def test_event_stage_bounds_dirty_transparent_rgb_and_in_place_colors(workspace):
    """Regression: side=stage validates ground bounds, localized diff ignores alpha=0 RGB, in_place rejects approved_new_colors."""
    def encode_png(im: Image.Image) -> str:
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def bind_ref(item: dict) -> dict:
        return {k: item[k] for k in ("sha256", "version", "box", "part")}

    actor = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    ImageDraw.Draw(actor).rectangle((4, 10, 10, 24), fill=(50, 90, 200, 255))
    prop = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    ImageDraw.Draw(prop).rectangle((16, 16, 24, 24), fill=(150, 110, 70, 255))

    # Build a translated terminal with approved color inside ROI AND dirty RGB (255,255,255,0) outside ROI
    term = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    ImageDraw.Draw(term).rectangle((18, 16, 26, 24), fill=(150, 110, 70, 255))
    term.putpixel((22, 20), (240, 200, 40, 255))
    term.putpixel((2, 2), (255, 255, 255, 0))

    a_ref = workspace.handle(Command(operation="reference", role="actor", png=encode_png(actor)))
    p_ref = workspace.handle(Command(operation="reference", role="prop", png=encode_png(prop)))
    t_ref = workspace.handle(Command(operation="reference", role="terminal", png=encode_png(term)))

    # 1) Dirty RGB behind alpha=0 must pass localized appearance validation
    valid_spec = EventSpec.model_validate({
        "actor": bind_ref(a_ref),
        "prop": bind_ref(p_ref),
        "terminal": {**bind_ref(t_ref), "box": [22, 20, 23, 21], "part": None},
        "intent": "push and glow",
        "motion": "translate",
        "gap": 0,
        "amount": 2,
        "side": "stage",
        "size": [32, 32],
        "ground": 25,
        "approved_new_colors": [[240, 200, 40]],
    })
    images, meta = stage_images(workspace.refs, valid_spec)
    assert meta["ground"] == 25 and images["prop-end"].getpixel((22, 20)) == (240, 200, 40, 255)

    # 2) Out-of-bounds ground with side=stage must be rejected before freeze/submit
    for bad_ground in (-5, 33):
        bad_spec = EventSpec.model_validate({
            "actor": bind_ref(a_ref),
            "prop": bind_ref(p_ref),
            "intent": "push",
            "motion": "translate",
            "gap": 0,
            "amount": 2,
            "side": "stage",
            "size": [32, 32],
            "ground": bad_ground,
        })
        with pytest.raises(ValueError, match="地平线"):
            stage_images(workspace.refs, bad_spec)

    # 3) in_place with approved_new_colors must be rejected cleanly
    bad_in_place = EventSpec.model_validate({
        "actor": bind_ref(a_ref),
        "prop": bind_ref(p_ref),
        "terminal": bind_ref(t_ref),
        "intent": "light",
        "motion": "in_place",
        "gap": 0,
        "side": "stage",
        "size": [32, 32],
        "approved_new_colors": [[240, 200, 40]],
    })
    with pytest.raises(ValueError, match="原位切换"):
        stage_images(workspace.refs, bad_in_place)

