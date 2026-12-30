"""COIP-29..32: test observation contracts without invoking a generator."""
import hashlib
import io
import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from PIL import Image
from sprite_pipeline.coip import event_delivery as ed, dual_track as dual
from sprite_pipeline.coip.event_sampling import contact_coverage, sample_branch
from sprite_pipeline.coip.interaction_policy import InteractionPolicy, window_indices
from sprite_pipeline.coip.sam_bridge import SamBridge, VisibleLayers
from sprite_pipeline.coip import sam_bridge


def test_policy_is_worker_scoped(tmp_path,monkeypatch):
    bridge=SamBridge(tmp_path,runtime=tmp_path/"sam")
    for f in (bridge.python,bridge.weights):
        f.parent.mkdir(parents=True,exist_ok=True)
        f.touch()
    def run(args,**kwargs):
        env=kwargs["env"]
        assert env["FORGE_COIP_SAM_POLICY"]=="replay_v1"
        assert env["CUBLAS_WORKSPACE_CONFIG"]==":4096:8" and env["PYTHONHASHSEED"]=="0"
        folder=kwargs["cwd"]/"output"
        folder.mkdir()
        (folder/"receipt.json").write_text(json.dumps(dict(version=1,operation="track",
            device="cuda",weights_sha256=bridge.profile["weightsSha256"],paid_calls=0,source_unchanged=True)))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(sam_bridge.subprocess,"run",run)
    monkeypatch.delenv("FORGE_COIP_SAM_POLICY",raising=False)
    with pytest.raises(ValueError,match="attest"):
        bridge._job("track",{})
    assert "FORGE_COIP_SAM_POLICY" not in sam_bridge.os.environ


def observed(times,window,scope="projected_boxes"):
    rows=[dict(index=i,position=0,scope=scope,activation=None,span=None,
               contact=dict(status="adjacent",empty_columns=0,valid=4,shared_edge=4))
          for i in range(len(times))]
    return dict(frames=rows,required=window_indices(window,times),response=None,failures=[])


@pytest.mark.parametrize("clock", [tuple(i/24 for i in range(25)),tuple(i/48 for i in range(49))])
def test_empty_contact_support_in_uniform_and_event_sampling(clock):
    pts=list(clock)
    w=(.28,.29)
    assert InteractionPolicy(version=1,contact=w).slots(8)==[2]
    seq=observed(pts,w)
    for strategy in ("uniform","events"):
        k=dict(motion="translate",interaction=dict(contact=w,sampling=strategy))
        for actual in (None,seq):
            result=sample_branch(pts,actual,dict(delivered_prop_mode="sam_fallback"),k,source=seq)
            assert result["needs_review"] and "contact" in result["missing"]
            assert result["contact_coverage"]["status"]=="unobservable"
            assert result["contact_coverage"]["native"]==[]


def test_source_witness_and_actual_time_not_repeated_coverage():
    pts=[1.,1.1,1.2,1.4,1.8]
    w=(.125,.5)
    a=observed(pts,w)
    assert a["required"]==[1,2,3]
    def result(indices,src):
        return contact_coverage(w,pts,indices,8,a,src)
    assert result([0,4],a)["status"]=="sampling_loss"
    for src in (None,observed(pts,w,"silhouette_proxy"),observed(pts,w,"missing_effector")):
        assert result([0,1,4],src)["status"]=="no_part_evidence"
    out=result([0,1,1,3,4],a)
    assert "display_contact" not in out
    assert out["status"]=="partial" and out["retained"]==[1,3]
    assert out["display"][1]==dict(frame=1,slot=2,source_seconds=1.1,seconds=.25,ends=.375)
    assert result([0,1,2,3,4],a)["status"]=="covered"


@pytest.mark.parametrize("ticks", [24, 48])
def test_rd_display_contact_is_independent_of_native_retention(ticks):
    pts = [i / 24 for i in range(ticks + 1)]
    window = (.5, .55)
    mid = ticks // 2
    indices = [0, ticks // 8, ticks // 4, 3 * ticks // 8, mid - 1, mid, 3 * ticks // 4, ticks]
    actual, source = observed(pts, window), observed(pts, window)
    for row in source["frames"]:
        if row["index"] not in (mid - 1, mid):
            row["contact"]["status"] = "separated"

    def report():
        return contact_coverage(window, pts, indices, 24, actual, source, hold_ticks=[ticks // 8] * 8)

    # Slot 4 displays a pose from before the native window. Slot 5 retains the
    # only native witness but starts after the display window has closed.
    full = report()
    assert full["status"] == "covered" and full["retained"] == [mid]
    assert [d["slot"] for d in full["display"]] == [5]
    assert full.pop("display_contact") == dict(
        slots=[4], seconds=pytest.approx(.05 * ticks / 24), window_fraction=1.,
    )
    source["frames"][mid - 1]["contact"]["status"] = "separated"
    empty = report()
    assert empty.pop("display_contact") == dict(slots=[], seconds=0., window_fraction=0.)
    assert empty == full


def test_rd_display_contact_clips_holds_and_requires_both_observations():
    pts = [i / 24 for i in range(25)]
    window = (.25, .5)
    seq = observed(pts, window)

    def report(actual, source):
        return contact_coverage(window, pts, [0, 6, 9, 12, 24], 8, actual, source,
                                hold_ticks=[6, 2, 5, 5, 6], base_hz=24)["display_contact"]

    # The first pose ends exactly at the boundary. The third is held one tick past it.
    actual = observed(pts, window)
    actual["frames"][6]["scope"] = "silhouette_proxy"
    assert report(actual, seq) == dict(slots=[2], seconds=4 / 24, window_fraction=4 / 6)
    assert report(None, seq) is None
    assert report(seq, None) is None


@pytest.mark.parametrize("verdict",[ed.PASS,ed.FALLBACK])
def test_separate_sweeps_and_wrong_rehashed_playback(tmp_path,verdict):
    size=(12,8)
    actor=Image.new("RGBA",size)
    actor.putpixel((2,4),(1,1,1,255))
    prop=Image.new("RGBA",size)
    prop.putpixel((6,4),(42,47,75,255))
    blank=Image.new("L",size)
    layers=[VisibleLayers(actor,prop,blank)]*2
    merged=[Image.alpha_composite(prop,actor) for _ in layers]
    merged[1].putpixel((8,3),(251,3,70,128))
    if verdict==ed.PASS:
        moved=actor.copy()
        moved.putpixel((8,3),(251,3,70,128))
        layers[1]=VisibleLayers(moved,prop,blank)
    clean=dual.alpha_sweep(merged)
    clean.putpixel((9,3),255)
    dest=tmp_path/"export"
    dual.export_dual_tracks(dest,layers,merged,prop,native_size=size,source_indices=[0,4],
        pts_seconds=[0.,.5],fps=8.,ground_y=6,actor_origins=((2,4),(2,4)),
        sweep=Image.new("L",size,255),clean_native_sweep=clean,verdict=verdict)
    files={p.relative_to(dest).as_posix():p.read_bytes() for p in dest.rglob("*") if p.is_file()}
    def read():
        out=io.BytesIO()
        with ZipFile(out,"w") as z:
            for name,value in files.items():
                z.writestr(name,value)
        file=tmp_path/"stage.zip"
        file.write_bytes(out.getvalue())
        return ed.inspect_delivery(file)[0]
    assert read()["verdict"]==verdict
    assert ed._count(Image.open(dest/"sweep-playback.png"))==3
    assert ed._count(Image.open(dest/"sweep-clean_native.png"))==4
    assert ed._count(Image.open(dest/"sweep.png"))==96
    stage=json.loads(files["stage.json"])
    manifest=json.loads(files["manifest.json"])
    wrong=files["sweep-clean_native.png"]
    files["sweep-playback.png"]=wrong
    stage["sweep_regions"]["playback"]["sha256"]=hashlib.sha256(wrong).hexdigest()
    files["stage.json"]=json.dumps(stage).encode()
    manifest["S"]["sha256"]=hashlib.sha256(files["stage.json"]).hexdigest()
    files["manifest.json"]=json.dumps(manifest).encode()
    with pytest.raises(ValueError,match="播放扫掠"):
        read()
