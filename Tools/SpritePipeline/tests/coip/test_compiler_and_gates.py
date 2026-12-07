"""G3/G4 offline acceptance. Only mock transports and native pixel evidence are used."""
from __future__ import annotations

import base64
from hashlib import sha256
from io import BytesIO
import json
import socket

import httpx
from PIL import Image, ImageChops
import pytest

from sprite_pipeline.coip.backends import load_backend
from sprite_pipeline.coip.backends.pixellab import ANIMATE, INTERPOLATE, assemble_interpolation
from sprite_pipeline.coip.cli import BackendConfig, main
from sprite_pipeline.coip.contact import ContactAnchor
from sprite_pipeline.coip.contracts import FileRef, InteractionEventPlan, PartPoint
from sprite_pipeline.coip.gates import (GateCase, check_contact, check_feature, check_ground, check_motion, check_subject,
                                        clean_unresolved, components)
from sprite_pipeline.coip.ledger import ExperimentLedger, SubmissionDeferred
from sprite_pipeline.coip.planner import PartGuide, plan_structured_event, snap_part
from sprite_pipeline.coip.prompt_compiler import MotionProgram, PhaseMotion, Primitive, compile_phase
from sprite_pipeline.coip.sam_bridge import split_visible
from sprite_pipeline.coip.vlm import TokenHubVLM


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("offline test attempted a network connection")
    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    monkeypatch.setattr(socket.socket, "connect_ex", unexpected)


def rect(size, *boxes):
    mask = Image.new("L", size)
    for box in boxes:
        mask.paste(255,box)
    return mask


def pixels(size, points):
    mask = Image.new("L",size)
    for xy in points:
        mask.putpixel(xy,255)
    return mask


def encoded(im):
    buffer = BytesIO()
    im.save(buffer,format="PNG")
    return buffer.getvalue()


def save(root,name,image):
    path = root/(name+".png")
    image.save(path)
    return FileRef.capture(root,path)


@pytest.fixture
def event(tmp_path):
    size = (128,128)
    a, p = Image.new("RGBA",size), Image.new("RGBA",size)
    a.paste("#116599",(3,8,42,95))
    p.paste("#c17540",(69,44,83,80))
    p.paste("#67d8da",(69,49,72,53))
    ai,pi = save(tmp_path,"actor",a),save(tmp_path,"prop",p)
    phases = [dict(phase_id=f"p{i}",label="中间",start_frame=i*4,end_frame=(i+1)*4,contact_active=i==1,
                   actor_motion="撤回 / opposing actor text",prop_motion="先停止 / opposing prop text")
              for i in range(3)]
    c = dict(stage=dict(width=128,height=128,actor_rect=(0,0,64,128),prop_rect=(64,0,64,128),ground_y=95),
             actor_effector=dict(name="effector",xy=(41,51),source="visible"),
             prop_target=dict(name="mark",xy=(73,50),source="visible"),
             prop_pivot=dict(name="joint",xy=(70,55),source="inferred"),
             phases=phases,contact_frame=4,release_frame=8,
             keyframe_specs=[dict(frame=4,actor_xy=(73,50),prop_xy=(73,50))])
    spec = dict(event_id="case",prompt="松手 [3,4) right-side hinge; release then withdraw",interaction_kind="couple",
                actor_image=ai,prop_image=pi,stage_width=128,stage_height=128,fps=10,total_frames=12)
    plan = InteractionEventPlan(spec=spec,choreography=c)
    move = lambda a,b: Primitive(kind="translate",start=a,end=b)
    hold = Primitive(kind="in_place")
    phases = (PhaseMotion(phase_id="p0",actor_part="body",actor=move((2,2),(2,1)),prop=hold),
              PhaseMotion(phase_id="p1",actor_part="effector",actor=move((2,2),(4,3)),
                          prop=Primitive(kind="hinge_swing",pivot=(70,55),end=(85,52),axis="vertical")),
              PhaseMotion(phase_id="p2",actor_part="body",actor=move((2,2),(1,2)),
                          prop=Primitive(kind="rotate_2d",pivot=(70,55),degrees=-20)))
    program = MotionProgram.bind(plan,phases)
    data = plan.model_dump(mode="json")
    keys = data["choreography"]["keyframe_specs"]
    for f in (4,7,8):
        original = keys[0] if f==4 else {"frame":f}
        for track,ref in (("actor",a),("prop",p),("merged",Image.alpha_composite(p,a))):
            image = ref.copy()
            image.putpixel((2,f),(9,8,7,255))
            original[track+"_image"] = save(tmp_path,f"{track}-{f}",image)
        if f!=4:
            keys.append(original)
    return plan,InteractionEventPlan.model_validate(data),program


def request(plan,track,key="wire"):
    return plan.for_track(request_id=key,arm="coupled_merged" if track=="merged" else "coupled_dual_track",track=track)


@pytest.mark.parametrize("kind,params,words", [
    ("translate",dict(start=(1,2),end=(3,2)),"right"),("translate",dict(start=(4,3),end=(1,1)),"left and up"),
    ("translate",dict(start=(4,3),end=(4,7)),"down"),("translate",dict(start=(4,6),end=(4,3)),"up"),
    ("rotate_2d",dict(pivot=(3,4),degrees=70),"clockwise"),("rotate_2d",dict(pivot=(3,4),degrees=-200),"counterclockwise"),
    ("rotate_2d",dict(pivot=(3,4),start=(4,4),end=(3,5)),"clockwise"),
    ("rotate_2d",dict(pivot=(3,4),start=(4,4),end=(3,3)),"counterclockwise"),
    ("hinge_swing",dict(pivot=(2,2),end=(8,1),axis="vertical"),"right"),
    ("hinge_swing",dict(pivot=(8,1),end=(1,5),axis="vertical"),"left"),
    ("hinge_swing",dict(pivot=(2,2),end=(1,8),axis="horizontal"),"down"),
    ("hinge_swing",dict(pivot=(8,8),end=(1,5),axis="horizontal"),"up"),
    ("in_place",{},"holds its pose")])
def test_direction_is_compiled_from_geometry(kind,params,words):
    cue = Primitive(kind=kind,**params).sentence("The object")
    assert words in cue and cue.isascii() and not any(c in cue for c in "[](),0123456789")
    assert "right-side hinge" not in cue


@pytest.mark.parametrize("params", [dict(kind="translate",start=(1,1),end=(1,1)), dict(kind="in_place",end=(1,1)),
                                    dict(kind="rotate_2d",pivot=(1,1),start=(0,1),end=(2,1)),
                                    dict(kind="hinge_swing",axis="vertical",pivot=(1,1),end=(1,7)),
                                    dict(kind="rotate_2d",pivot=(1,1),degrees=float("nan"))])
def test_ambiguous_or_nonfinite_geometry_fails_before_rendering(params):
    with pytest.raises(ValueError):
        Primitive(**params)


@pytest.mark.parametrize("track",["actor","prop","merged"])
def test_only_current_half_open_interval_and_own_subject_are_compiled(event,track):
    _,p,g=event
    req=request(p,track)
    for start,stop in [(4,8),(4,5),(7,8)]:
        text=compile_phase(req,g,start,stop)
        assert text.isascii() and len(text)<170
        assert not any(word in text for word in ("[",")","release","withdraw","moves left","swings left","holds its pose","right-side hinge"))
        assert ("actor" in text)==(track!="prop") and ("object" in text)==(track!="actor")
        assert ("axis" in text)==(track!="actor") and ("limb" in text)==(track!="prop")
        if track!="actor":
            assert "left edge is the fixed axis" in text and "free edge swings right" in text
    assert compile_phase(req,g,8,9)!=text
    assert ("Release contact." in compile_phase(req,g,8,9))==(track!="prop")
    for span in ((3,5),(4,9),(8,8),(-1,2),(11,13)):
        with pytest.raises(ValueError):
            compile_phase(req,g,*span)


def test_binding_allows_new_pixel_anchors_but_rejects_other_geometry_and_baseline_arms(event):
    base,anchored,g=event
    assert base.fingerprint()!=anchored.fingerprint()
    assert compile_phase(request(base,"merged"),g,4,8)==compile_phase(request(anchored,"merged"),g,4,8)
    for arm in ("isolated","text_only"):
        with pytest.raises(ValueError,match="unavailable"):
            compile_phase(base.for_track(request_id="bad",arm=arm,track="actor"),g,4,8)
    changed=base.model_dump()
    changed["choreography"]["prop_target"]["xy"]=(75,49)
    with pytest.raises(ValueError,match="different event"):
        compile_phase(request(InteractionEventPlan.model_validate(changed),"prop"),g,4,8)
    with pytest.raises(ValueError,match="phase order"):
        MotionProgram.bind(base,tuple(reversed(g.phases)))


@pytest.mark.parametrize("track",["actor","prop","merged"])
@pytest.mark.parametrize("backend_name,route",[("pixellab",ANIMATE),("pixellab",INTERPOLATE),("tokenhub_image",None)])
def test_wire_uses_one_phase_and_only_own_anchors(event,tmp_path,track,backend_name,route):
    _,p,g=event
    req=request(p,track)
    ledger=ExperimentLedger(tmp_path/"ledger.db")
    ledger.record_plan(p,tmp_path)
    sent=[]
    img64=base64.b64encode(encoded(Image.new("RGBA",(128,128),"blue"))).decode()
    def handler(r):
        sent.append(json.loads(r.content))
        if backend_name=="tokenhub_image":
            return httpx.Response(200,json={"data":[{"b64_json":img64}]})
        if route==INTERPOLATE:
            return httpx.Response(200,json={"images":[img64,img64]})
        return httpx.Response(200,json={"background_job_id":"mock-job"})
    options=dict(transport=httpx.MockTransport(handler),api_key="mock-only",motion_program=g)
    settings=dict(frame_index=6) if backend_name=="tokenhub_image" else dict(route=route,span=(4,8))
    be=load_backend(backend_name,tmp_path,**settings,**options)
    compiled=be.compile_request(req)
    legacy=load_backend(backend_name,tmp_path,**settings)
    assert legacy.variant!=be.variant and g.fingerprint() in be.variant
    rows={row.name:row for row in compiled.condition_report.conditions}
    assert set(rows)==set(req.condition_names()) and rows["stage"].status=="dropped"
    assert rows["keyframe:4:actor_xy"].status=="dropped"
    for name,used in (("actor_effector",track!="prop"),("contact_window",track!="prop"),("prop_pivot",track!="actor")):
        assert (rows[name].status=="approximated")==used
        if used:
            assert rows[name].applied in rows["prompt"].applied
    with pytest.raises(PermissionError):
        be.submit(compiled,ledger)
    assert not sent
    receipt=be.submit(compiled,ledger,authorized=True)
    assert receipt.state=="submitted" and len(sent)==1
    body=sent[0]
    role=track+"_image"
    start=getattr(p.choreography.keyframe_specs[0],role)
    if backend_name=="tokenhub_image":
        assert len(body["images"])==1
        assert body["prompt"]==rows["prompt"].applied
        text=body["prompt"]
        first=body["images"][0].split(",")[1]
        assert "xy" not in text and "128" not in text
        assert rows["keyframe:7:"+role].status=="dropped"
    else:
        text=body["action"]
        assert text==rows["prompt"].applied and text==rows["phases"].applied
        first=(body["first_frame"] if route==ANIMATE else body["start_image"]["image"])["base64"]
        last=(body["last_frame"] if route==ANIMATE else body["end_image"]["image"])["base64"]
        assert sha256(base64.b64decode(last)).hexdigest()==getattr(p.choreography.keyframe_specs[1],role).sha256
    assert sha256(base64.b64decode(first)).hexdigest()==start.sha256
    assert rows["keyframe:4:"+role].status=="native"
    assert rows["keyframe:8:"+role].status=="dropped"
    assert text.isascii() and not any(term in text for term in ("[","(","withdraw","right-side","release"))
    assert ("object" in text)==(track!="actor") and ("actor" in text)==(track!="prop")
    if route==INTERPOLATE:
        be.refresh(compiled,ledger)
        frames=assemble_interpolation(tmp_path,ledger,(req.request_id,))
        assert [f.origin for f in frames]==["input_anchor","generated","generated","input_anchor"]


def test_still_without_materialized_anchor_uses_only_current_layer(event,tmp_path):
    p,_,g=event
    for track,expected in (("merged",["actor_image","prop_image"]),("actor",["actor_image"]),("prop",["prop_image"])):
        req=request(p,track)
        be=load_backend("tokenhub_image",tmp_path,frame_index=5,motion_program=g)
        prompt,refs,_=be._instructions(req)
        assert list(refs)==expected and prompt.isascii()


def test_mask_and_color_guided_snapping_is_native_and_bounded():
    image=Image.new("RGBA",(14,9))
    image.paste("red",(1,1,4,5)); image.paste("green",(7,1,11,5))
    region=image.getchannel("A").convert("1")
    point=PartPoint(name="anchor",xy=(7,5),source="inferred")
    out=snap_part(point,image,region,offset=(3,2),max_distance_px=5,
                  swatch=pixels(image.size,[(8,2)]))
    assert out.xy==(10,5) and out.source=="inferred"
    tied=point.model_copy(update={"xy":(8,5)})
    with pytest.raises(ValueError,match="equidistant"):
        snap_part(tied,image,region,offset=(3,2),max_distance_px=5)
    with pytest.raises(ValueError,match="radius"):
        snap_part(point,image,region,offset=(3,2),max_distance_px=1,
                  swatch=pixels(image.size,[(8,2)]))
    with pytest.raises(ValueError,match="binary"):
        snap_part(point,image,Image.new("L",image.size,33),offset=(0,0),max_distance_px=10)


def planning_reply(plan,g):
    data=plan.choreography.model_dump(mode="json")
    appearance={name:data.pop(name) for name in ("stage","actor_effector","prop_target","prop_pivot")}
    data["keyframe_specs"]=[{k:v for k,v in row.items() if k in ("frame","actor_xy","prop_xy")}
                           for row in data["keyframe_specs"]]
    data["primitives"]=[p.model_dump(mode="json") for p in g.phases]
    return {"appearance":appearance,"motion":data}


@pytest.mark.parametrize("mode",["single","appearance_motion"])
def test_structured_planning_uses_seen_guide_and_independent_receipts(event,tmp_path,mode):
    plan,_,g=event
    payload=planning_reply(plan,g)
    guide=PartGuide(mask=save(tmp_path,"mask",rect((128,128),(69,49,72,53))),
                    swatch=save(tmp_path,"swatch",pixels((128,128),[(70,50)])),
                    max_distance_px=4,offset=(0,0))
    seen=[]
    def handler(r):
        query=json.loads(r.content)
        text=json.loads(query["messages"][1]["content"][0]["text"])
        seen.append(text)
        if mode=="single":
            answer=payload
        elif len(seen)==1:
            answer=payload["appearance"]
        else:
            answer=payload["motion"]
            assert text["registered_appearance"]["prop_target"]["xy"]==[71,50]
            answer["keyframe_specs"][0].update(actor_xy=[71,50],prop_xy=[71,50])
        return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":json.dumps(answer)}}]})
    client=TokenHubVLM(transport=httpx.MockTransport(handler))
    ledger=ExperimentLedger(tmp_path/"ledger.db")
    ids=["one"] if mode=="single" else ["one.appearance","one.motion"]
    kwargs=dict(mode=mode,request_id="one",guides={"prop_target":guide})
    if mode=="appearance_motion":
        with pytest.raises(PermissionError):
            plan_structured_event(tmp_path,plan.spec,client,ledger,authorized_ids=ids[:1],**kwargs)
        assert len(seen)==1
    result,program=plan_structured_event(tmp_path,plan.spec,client,ledger,authorized_ids=ids,**kwargs)
    assert result.choreography.prop_target.xy==(71,50)
    assert result.choreography.keyframe_specs[0].actor_xy==(71,50)
    assert len(seen)==len(ids)
    assert plan_structured_event(tmp_path,plan.spec,client,ledger,**kwargs)==(result,program)
    assert len(seen)==len(ids) and all(client.receipt(tmp_path,k).source=="mock" for k in ids)
    assert compile_phase(request(result,"merged"),program,4,8).isascii()


@pytest.mark.parametrize("mode",["single","appearance_motion"])
def test_cli_program_file_can_configure_real_adapters_offline(event,tmp_path,mode,capsys):
    plan,_,g=event
    (tmp_path/"spec.json").write_text(plan.spec.model_dump_json(),encoding="utf-8")
    (tmp_path/"reply.json").write_text(json.dumps(planning_reply(plan,g)),encoding="utf-8")
    assert main(["--root",str(tmp_path),"plan","spec.json","--id","p","--reply","reply.json",
                 "--program-out","motion.json","--expert-mode",mode])==0
    row=json.loads(capsys.readouterr().out)
    ref=FileRef.model_validate(row["motion_program"])
    be=BackendConfig(name="pixellab",span=(4,8),motion_program=ref).load(tmp_path,())
    assert g.fingerprint() in be.variant
    assert be.compile_request(request(event[1],"merged")).condition_report.backend_name=="pixellab"
    (tmp_path/"motion.json").write_text("{}",encoding="utf-8")
    with pytest.raises(ValueError,match="changed"):
        BackendConfig(name="tokenhub_image",motion_program=ref).load(tmp_path,())


def test_interpolation_shared_anchor_does_not_leak_neighbouring_phase(event,tmp_path):
    _,p,g=event
    data=p.model_dump(mode="json")
    ref=data["choreography"]["keyframe_specs"][0]["actor_image"]
    data["choreography"]["keyframe_specs"].extend([{"frame":1,"actor_image":ref},{"frame":2,"actor_image":ref},
                                                  {"frame":5,"actor_image":ref}])
    data["choreography"]["keyframe_specs"].sort(key=lambda k:k["frame"])
    req=request(InteractionEventPlan.model_validate(data),"actor")
    end_anchor=load_backend("pixellab",tmp_path,route=INTERPOLATE,span=(1,5),motion_program=g)
    text=next(c.applied for c in end_anchor.compile_request(req).condition_report.conditions if c.name=="prompt")
    assert "up" in text and "right" not in text
    mixed=load_backend("pixellab",tmp_path,route=INTERPOLATE,span=(2,6),motion_program=g)
    with pytest.raises(ValueError,match="crosses"):
        mixed.compile_request(req)


def test_subject_support_count_and_area_need_independent_witnesses():
    size=(27,17)
    a=rect(size,(5,3,10,10),(5,10,6,14),(8,10,9,13))
    bands={"head":rect(size,(0,3,27,7))}
    args=dict(bands=bands,area_ratios=(.75,1.25),support_depth=3)
    assert check_subject(a,a,**args).passed
    double=ImageChops.lighter(a,rect(size,(16,3,21,10),(16,10,17,14)))
    check=check_subject(a,double,**args)
    assert set(check.codes)=={"SUBJECT_EXTRA_SUPPORT","SUBJECT_BAND_AREA"}
    assert check.measurements["bands"]["head"]["ratio"]==2
    missing=a.copy()
    missing.paste(0,(8,10,9,13))
    assert check_subject(a,missing,**args).codes==("SUBJECT_MISSING_SUPPORT",)
    assert check_ground(a,double,side="left",tolerance=(1,1),support_depth=3).codes==("GROUND_IDENTITY_AMBIGUOUS",)


@pytest.mark.parametrize("delta,expected,codes",[
    ((0,0),(0,0),()),((1,2),(0,0),()),((5,-3),(0,0),("FOOT_SLIDE_X","GROUND_DRIFT_Y")),
    ((-3,0),(0,0),("FOOT_SLIDE_X",)),((0,3),(0,0),("GROUND_DRIFT_Y",)),((5,-3),(5,-3),())])
@pytest.mark.parametrize("side",["left","right"])
def test_ground_uses_actual_sole_and_planned_displacement(delta,expected,codes,side):
    a=rect((26,21),(8,3,15,10),(8,9,10,15),(13,9,15,14))
    b=Image.new("L",a.size)
    b.paste(a,delta)
    check=check_ground(a,b,side=side,tolerance=(1,2),support_depth=3,expected_delta=expected)
    assert check.codes==codes
    assert check.measurements["reference"][1]==(15 if side=="left" else 14)
    assert check_ground(a,Image.new("L",a.size),side=side,tolerance=(0,0),support_depth=2).codes==("GROUND_UNOBSERVED",)


@pytest.mark.parametrize("v,box", [((5,0),(9,7,19,12)),((-5,0),(4,7,14,12)),
                                   ((0,5),(9,7,14,17)),((0,-5),(9,2,14,12)),
                                   ((-5,5),(4,7,14,17))])
def test_motion_checks_opposite_edge_free_edge_and_translation(v,box):
    size=(25,21)
    base=rect(size,(9,7,14,12))
    opened=rect(size,box)
    args=dict(vector=v,min_progress=tuple(map(abs,v)),tolerance=(0,0))
    assert check_motion(base,opened,mode="expand",**args).passed
    opposite=check_motion(base,opened,mode="expand",**(args|{"vector":tuple(-k for k in v)}))
    assert {"MOTION_OPPOSITE","MOTION_SHORTFALL"}<=set(opposite.codes)
    shifted=Image.new("L",size)
    shifted.paste(base,v)
    assert check_motion(base,shifted,mode="translate",**args).passed
    assert "MOTION_SHORTFALL" in check_motion(base,shifted,mode="expand",**args).codes
    assert "MOTION_SHORTFALL" in check_motion(base,opened,mode="translate",**args).codes


def test_motion_reports_off_axis_and_missing_separately():
    a=rect((12,8),(3,2,6,5))
    args=dict(vector=(3,0),mode="translate",min_progress=(2,0),tolerance=(0,1))
    assert check_motion(a,rect(a.size,(6,0,9,3)),**args).codes==("MOTION_ORTHOGONAL_DRIFT",)
    assert check_motion(a,Image.new("1",a.size),**args).codes==("MOTION_UNOBSERVED",)
    with pytest.raises(ValueError,match="binary"):
        check_motion(a,Image.new("L",a.size,254),**args)


@pytest.mark.parametrize("dx,dy,extra,codes", [(2,-1,False,()),(4,-1,False,("FEATURE_X_DRIFT",)),
    (2,2,False,("FEATURE_Y_DRIFT",)),(2,-1,True,("FEATURE_COUNT",))])
def test_native_swatch_drives_count_and_centroid(dx,dy,extra,codes):
    a=Image.new("RGBA",(23,20),"#233554")
    feature=rect(a.size,(5,7,8,10))
    a.paste("#e75d61",(0,0,*a.size),feature)
    b=Image.new("RGBA",a.size,"#253359")
    b.paste("#e85c62",(5+dx,7+dy,8+dx,10+dy))
    if extra:
        b.paste("#e85c62",(18,5,21,8))
    check=check_feature(a,feature,b,search=Image.new("1",a.size,1),expected_delta=(2,-1),
                        tolerance=(1,1),rgb_tolerance=5,min_area=3)
    assert check.codes==codes and check.measurements["expected"]==[(8,7)]
    assert len(check.measurements["observed"])==1+int(extra)


def test_shared_color_is_not_evidence_and_gap_never_invents_feature_pixels():
    size=(14,7)
    a=Image.new("RGBA",size)
    a.paste("#ce5321",(2,2,9,3))
    area=a.getchannel("A")
    args=dict(search=Image.new("L",size,255),min_area=4,expected_delta=(0,0),tolerance=(0,0),rgb_tolerance=0)
    b=a.copy()
    b.putpixel((5,2),(0,0,0,0))
    assert check_feature(a,area,b,**args).codes==("FEATURE_COUNT",)
    fixed=check_feature(a,area,b,max_gap=1,**args)
    assert fixed.passed and fixed.measurements["observed_areas"]==[6]
    assert check_feature(a,area,b,other_subject=a,**args).codes==("FEATURE_UNOBSERVABLE",)
    assert [len(g) for g in components(b.getchannel("A"))]==[3,3]


def test_feature_matching_finds_a_valid_bijection_when_nearest_greedy_would_fail():
    size=(17,9)
    mask=pixels(size,[(6,5),(10,5)])
    seen=pixels(size,[(2,5),(7,5)])
    a=Image.new("RGBA",size,"red"); a.putalpha(mask)
    b=Image.new("RGBA",size,"red"); b.putalpha(seen)
    check=check_feature(a,mask,b,search=Image.new("L",size,255),min_area=1,
                        tolerance=(4,0),rgb_tolerance=0,expected_delta=(0,0))
    assert check.passed


def sam_example():
    size=(18,11)
    a=rect(size,(2,2,6,9))
    p=rect(size,(8,2,12,9))
    red,blue,shared=(210,40,50,255),(40,50,210,255),(18,18,25,255)
    frame=Image.new("RGBA",size)
    frame.paste(red,(0,0,*size),a)
    frame.paste(blue,(0,0,*size),p)
    # Two distant one-pixel exterior strokes; a seam owned by each
    # palette, an exact and near-shared dark edge, a tie, and distant debris.
    dots={(1,3):red,(12,7):blue,(6,3):red,(7,5):blue,(6,7):shared,
          (7,7):(19,18,25,255),(6,8):(125,45,130,255),(16,1):blue}
    for xy,color in dots.items(): frame.putpixel(xy,color)
    refs=[Image.new("RGBA",(3,1),c) for c in (red,blue)]
    for ref in refs: ref.putpixel((0,0),shared)
    return frame,split_visible(frame,a,p),refs


def test_sam_repair_is_conservative_and_preserves_all_three_accounts():
    frame,measured,refs=sam_example()
    frozen=[im.tobytes() for im in (frame,measured.actor,measured.prop,measured.unresolved)]
    policy=dict(isolation_px=2,seam_px=2,rgb_margin=15)
    result=clean_unresolved(frame,measured,*refs,**policy)
    assert result.applied_to_measured_tracks is False
    assert [im.tobytes() for im in (frame,measured.actor,measured.prop,measured.unresolved)]==frozen
    for name,xy in [("outline_actor",(1,3)),("outline_prop",(12,7)),("seam_actor",(6,3)),("seam_prop",(7,5))]:
        assert result.claimed_masks[name].getpixel(xy)==255
    still={(6,7),(7,7),(6,8),(16,1)}
    assert result.layers.unresolved.histogram()[255]==len(still)
    for pt in still: assert result.layers.unresolved.getpixel(pt)==255
    claims=Image.new("L",frame.size)
    for mask in result.claimed_masks.values():
        assert not ImageChops.darker(mask,claims).getbbox()
        claims=ImageChops.lighter(mask,claims)
    assert ImageChops.lighter(claims,result.layers.unresolved).tobytes()==measured.unresolved.tobytes()
    for original,repaired in [(measured.actor,result.layers.actor),(measured.prop,result.layers.prop)]:
        assert Image.composite(repaired,original,original.getchannel("A")).tobytes()==original.tobytes()
        assert repaired is not original
    again=clean_unresolved(frame,measured,*refs,**policy)
    assert again.layers.unresolved.tobytes()==result.layers.unresolved.tobytes()


def test_neighbouring_unresolved_outline_is_not_grown_and_foreign_source_is_rejected():
    im,_,refs=sam_example()
    im.putpixel((0,3),im.getpixel((1,3)))
    measured=split_visible(im,rect(im.size,(2,2,6,9)),rect(im.size,(8,2,12,9)))
    result=clean_unresolved(im,measured,*refs,isolation_px=2,seam_px=2,rgb_margin=1)
    assert all(result.layers.unresolved.getpixel((x,3)) for x in (0,1))
    wrong=im.copy();wrong.putpixel((4,4),(0,0,0,255))
    with pytest.raises(ValueError,match="original frame"):
        clean_unresolved(wrong,measured,*refs,isolation_px=2,seam_px=2,rgb_margin=1)


def test_motion_rejects_centroid_reversal_inside_unchanged_bounds():
    size=(18,9)
    tips=pixels(size,[(1,4),(15,4)])
    old=ImageChops.lighter(tips,rect(size,(10,3,15,6)))
    new=ImageChops.lighter(tips,rect(size,(2,3,6,6)))
    result=check_motion(old,new,vector=(6,0),mode="translate",min_progress=(4,0),tolerance=(1,0))
    assert {"MOTION_OPPOSITE","MOTION_SHORTFALL"}==set(result.codes)
    assert result.measurements["axes"]["x"]["signed_centroid_displacement"] < 0


def test_all_unknown_or_missing_owner_is_not_spatial_evidence():
    frame,_,refs=sam_example()
    empty=Image.new("L",frame.size)
    seen=split_visible(frame,rect(frame.size,(2,2,6,9)),empty)
    result=clean_unresolved(frame,seen,*refs,isolation_px=2,seam_px=2,rgb_margin=5)
    assert result.layers.unresolved.tobytes()==seen.unresolved.tobytes()
    assert not any(m.getbbox() for m in result.claimed_masks.values())


@pytest.mark.parametrize("defect",["interior_hole","foreign_paint"])
def test_isolated_pixels_also_need_an_exterior_reference_stroke(defect):
    size=(18,13)
    a=rect(size,(1,1,9,11))
    a.paste(0,(4,4,7,8))  # enclosed transparency, disconnected from the stage border
    p=rect(size,(14,2,17,10))
    actor,prop=Image.new("RGBA",size,"#704112"),Image.new("RGBA",size,"#1744a5")
    actor.putalpha(a);prop.putalpha(p)
    frame=Image.alpha_composite(prop,actor)
    xy=(3,5) if defect=="interior_hole" else (0,5)
    if defect=="foreign_paint":
        frame.putpixel(xy,(23,68,165,255))
    a.putpixel(xy,0)
    measured=split_visible(frame,a,p)
    result=clean_unresolved(frame,measured,actor,prop,isolation_px=2,seam_px=2,rgb_margin=10)
    assert result.layers.unresolved.getpixel(xy)==255


@pytest.mark.parametrize("misplaced,exit_code",[(False,0),(True,3)])
def test_offline_gate_command_records_a_replayable_decision(tmp_path,capsys,misplaced,exit_code):
    size=(24,17)
    a=Image.new("RGBA",size); a.paste("blue",(2,3,5,12))
    p=Image.new("RGBA",size); p.paste("green",(10,2,13,12)); p.putpixel((11,5),(255,34,90,255))
    delta=-4 if misplaced else 4
    moved=Image.new("RGBA",size); moved.paste(p,(delta,0))
    frame=Image.alpha_composite(a,moved)
    region=Image.new("L",size,255)
    case=GateCase(reference_actor=save(tmp_path,"a",a),reference_prop=save(tmp_path,"p",p),frame=save(tmp_path,"f",frame),
                  observed_actor=save(tmp_path,"oa",a.getchannel("A")),reference_motion=save(tmp_path,"pm",p.getchannel("A")),
                  observed_motion=save(tmp_path,"om",moved.getchannel("A")),feature=save(tmp_path,"feature",pixels(size,[(11,5)])),
                  feature_search=save(tmp_path,"search",region),bands={"body":save(tmp_path,"band",region)},
                  support_depth=2,area_ratios=(1,1),support_side="right",ground_tolerance=(0,0),actor_delta=(0,0),
                  vector=(4,0),motion_mode="translate",min_progress=(4,0),motion_tolerance=(0,0),
                  feature_delta=(4,0),feature_tolerance=(0,0),rgb_tolerance=0,min_feature_area=1)
    (tmp_path/"case.json").write_text(case.model_dump_json(),encoding="utf-8")
    args=["--root",str(tmp_path),"gate","case.json","--out","review.json"]
    for _ in range(2):
        assert main(args)==exit_code
        record=json.loads(capsys.readouterr().out)
        assert record==json.loads((tmp_path/"review.json").read_bytes())
        assert record["accepted"]==(not misplaced) and record["case_sha256"]==case.fingerprint()
        if misplaced:
            assert "MOTION_OPPOSITE" in record["checks"]["motion"]["codes"]
    assert not (tmp_path/"ledger.db").exists()
    assert "contact" not in case.model_dump() and set(record["checks"])=={"subject","ground","motion","feature"}
    expected_sha=sha256(json.dumps(case.model_dump(mode="json"),sort_keys=True,separators=(",",":")).encode()).hexdigest()
    assert expected_sha==case.fingerprint()
    for witness,code in (({"max_distance_px":2},"CONTACT_UNOBSERVABLE"),
                         ({"effector":case.observed_actor,"target":case.observed_motion,"max_distance_px":1},"CONTACT_TOO_FAR")):
        observed=GateCase.model_validate(case.model_dump()|{"contact":witness})
        report=observed.evaluate(tmp_path)
        assert not report["accepted"] and report["checks"]["contact"]["codes"]==(code,)
        assert observed.fingerprint()!=case.fingerprint()
    invalid=GateCase.model_validate(case.model_dump()|{"contact":{"effector":case.feature_search,"max_distance_px":1}})
    with pytest.raises(ValueError,match="visible"):
        invalid.evaluate(tmp_path)
    (tmp_path/"f.png").write_bytes(encoded(a))
    assert main(args)==1 and "changed" in capsys.readouterr().err


def test_invalid_first_expert_cannot_start_motion(event,tmp_path):
    plan,_,g=event
    payload=planning_reply(plan,g)["appearance"]
    payload["stage"]["width"]+=1
    calls=[]
    def handler(r):
        calls.append(r.url.path)
        return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":json.dumps(payload)}}]})
    client=TokenHubVLM(transport=httpx.MockTransport(handler))
    kwargs=dict(request_id="split",mode="appearance_motion",authorized_ids=("split.appearance","split.motion"))
    with pytest.raises(RuntimeError):
        plan_structured_event(tmp_path,plan.spec,client,ExperimentLedger(tmp_path/"test.db"),**kwargs)
    assert len(calls)==1 and client.receipt(tmp_path,"split.motion") is None


@pytest.mark.parametrize("offset,limit,code", [
    ((0,0),0,()), ((-2,0),2,()), ((0,2),1.99,("CONTACT_TOO_FAR",)),
    ((3,-4),5,()), ((-3,4),4.999,("CONTACT_TOO_FAR",)),
])
def test_contact_uses_observed_part_surfaces_on_the_native_grid(offset,limit,code):
    # The far end stretches the centroid; the closest visible pixels determine contact.
    a = pixels((32,24), [(12,10),(2,21)])
    xy = (12+offset[0],10+offset[1])
    b = pixels(a.size,[xy]).convert("1")
    result = check_contact(a,b,max_distance_px=limit)
    assert result.codes==code and result.measurements["closest_pair"]==((12,10),xy)
    assert result.measurements["distance_px"]==pytest.approx((offset[0]**2+offset[1]**2)**0.5)


def test_contact_missing_observations_are_unknown_and_masks_must_be_registered():
    empty = Image.new("L",(9,7))
    valid = pixels(empty.size,[(3,5)])
    for a,b,missing in ((None,None,["effector","target"]),(empty,valid,["effector"]),(valid,None,["target"])):
        result = check_contact(a,b,max_distance_px=20)
        assert result.codes==("CONTACT_UNOBSERVABLE",)
        assert result.measurements["unobserved"]==missing and result.measurements["distance_px"] is None
    for wrong in (Image.new("L",(3,2)), Image.new("L",empty.size,100), Image.new("RGBA",empty.size)):
        with pytest.raises(ValueError):
            check_contact(valid,wrong,max_distance_px=1)
    for tolerance in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            check_contact(valid,valid,max_distance_px=tolerance)


@pytest.mark.parametrize("start,end,expected", [
    ((0,3),(40,1),"right"), ((40,1),(0,3),"left"), ((4,33),(2,1),"up"),
    ((2,1),(4,33),"down"), ((0,0),(4,2),"right and down"), ((0,0),(1,1),"right and down"),
    ((5,6),(4,6),"left"), ((0,0),(20,6),"right and down"),
])
def test_deadzone_only_removes_small_orthogonal_jitter(start,end,expected):
    cue=Primitive(kind="translate",start=start,end=end)
    assert cue.sentence("It")==f"It moves {expected}."
    if start==(0,3):
        assert cue.sentence("It",deadzone_px=0)=="It moves right and up."


def test_snap_keeps_fractional_interior_and_radius_zero_on_a_non_square_grid():
    im=Image.new("RGBA",(17,9))
    im.paste("orange",(3,2,11,8))
    mask=im.getchannel("A")
    p=PartPoint(name="driver",xy=(9.25,4.875),source="visible")
    assert snap_part(p,im,mask,offset=(4,1),max_distance_px=0,swatch=mask)==p
    assert snap_part(p.model_copy(update={"xy":(17.5,4)}),im,mask,offset=(4,1),max_distance_px=4).xy==(14,4)


def test_interior_of_multicolour_part_and_separate_unsampled_component():
    im=Image.new("RGBA",(22,12))
    im.paste("blue",(2,2,9,9));im.paste("orange",(2,2,9,3));im.paste("blue",(15,3,20,8))
    swatch=pixels(im.size,[(4,2)]);region=im.getchannel("A")
    point=PartPoint(name="axis",xy=(6.25,6.75),source="visible")
    assert snap_part(point,im,region,offset=(0,0),swatch=swatch,max_distance_px=0)==point
    with pytest.raises(ValueError,match="radius"):
        snap_part(point.model_copy(update={"xy":(16,4)}),im,region,offset=(0,0),swatch=swatch,max_distance_px=1)


def test_concurrency_setting_is_shared_by_pixellab_routes_but_not_other_backends(event,tmp_path):
    _,p,g=event
    ledger=ExperimentLedger(tmp_path/"routes.db")
    ledger.record_plan(p,tmp_path)
    animation=load_backend("pixellab",tmp_path,span=(4,8),motion_program=g)
    compiled=animation.compile_request(request(p,"actor","drawing"))
    ledger.reserve(compiled,allow_new=True)
    def no_submission(r):
        pytest.fail("full queue should never dispatch")
    interpolator=load_backend("pixellab",tmp_path,span=(4,8),route=INTERPOLATE,motion_program=g,
                              api_key="mock",transport=httpx.MockTransport(no_submission),max_in_flight=1)
    second=interpolator.compile_request(request(p,"prop","pending"))
    with pytest.raises(SubmissionDeferred):
        interpolator.submit(second,ledger,authorized=True)
    assert not ledger.history("pending")
    other=load_backend("tokenhub_image",tmp_path,frame_index=4,motion_program=g)
    independent=other.compile_request(request(p,"merged","other"))
    assert ledger.reserve(independent,allow_new=True,max_in_flight=1)[1]
    assert BackendConfig(name="pixellab",max_in_flight=3).load(tmp_path,()).max_in_flight==3
    with pytest.raises(ValueError):
        BackendConfig(name="pixellab",max_in_flight=0)


@pytest.mark.parametrize("mode",["single","appearance_motion"])
def test_structured_planner_checks_registered_attachment_before_rendering(event,tmp_path,mode):
    plan,_,legacy=event
    reply=planning_reply(plan,legacy)
    motion=reply["motion"];step=motion["primitives"][1]
    target=(81,49);witness=ContactAnchor(frame=7,target_xy=target,tolerance_px=0)
    motion["keyframe_specs"].append({"frame":7,"prop_xy":target,"actor_xy":target})
    step["actor"]["end"]=step["prop"]["end"]  # the model substituted the free edge
    sent=[]
    def chat(r):
        payload=json.loads(r.content);text=json.loads(payload["messages"][1]["content"][0]["text"])
        assert text["registered_contact_anchors"][0]["target_xy"]==list(target)
        sent.append(r.method)
        key="appearance" if payload["messages"][0]["content"].startswith("Identify stage") else "motion"
        body=reply if mode=="single" else reply[key]
        return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":{"content":json.dumps(body)}}]})
    client=TokenHubVLM(transport=httpx.MockTransport(chat))
    ledger=ExperimentLedger(tmp_path/"motion.db")
    def run(name):
        ids=(name,) if mode=="single" else (name+".appearance",name+".motion")
        return plan_structured_event(tmp_path,plan.spec,client,ledger,request_id=name,mode=mode,
                                     contact_anchors=(witness,),authorized_ids=ids)
    with pytest.raises(RuntimeError):
        run("edge")
    billed=len(sent)
    with pytest.raises(RuntimeError):
        run("edge")
    assert len(sent)==billed==(1 if mode=="single" else 2)
    step["actor"]["end"]=target
    planned,program=run("attachment")
    assert program.contact_anchors==(witness,) and planned.choreography.keyframe_specs[-1].prop_xy==target


def test_end_pose_free_edge_and_receiving_attachment_have_distinct_roles(event):
    base,_,legacy=event
    data=base.model_dump(mode="json")
    c=data["choreography"];c["release_frame"]=None;c["phases"][-1]["contact_active"]=True
    end=base.spec.total_frames-1
    target=(83,50)
    c["keyframe_specs"].append({"frame":end,"prop_xy":target,"actor_xy":target,"merged_image":base.spec.actor_image})
    held=InteractionEventPlan.model_validate(data)
    last=PhaseMotion(phase_id="p2",actor_part="effector",actor=Primitive(kind="translate",start=(63,50),end=target),
                     prop=Primitive(kind="hinge_swing",axis="vertical",pivot=(70,51),end=(100,50)))
    phases=(*legacy.phases[:-1],last)
    witness=ContactAnchor(frame=end,target_xy=target,effector_xy=target,tolerance_px=1,
                          pose_hashes=(base.spec.actor_image.sha256,))
    bind=lambda pose,primitives=phases:MotionProgram.bind(held,primitives,contact_anchors=(pose,))
    good=bind(witness)
    assert "Keep the contact points together." in compile_phase(request(held,"merged"),good,8,12)
    assert MotionProgram.model_validate_json(good.model_dump_json())==good
    assert "contact_anchors" not in legacy.model_dump(mode="json")
    with pytest.raises(ValueError,match="pose image"):
        MotionProgram.bind(held,phases)
    with pytest.raises(ValueError,match="pose image"):
        bind(witness.model_copy(update={"pose_hashes":(base.spec.prop_image.sha256,)}))
    with pytest.raises(ValueError,match="registered pose"):
        bind(witness.model_copy(update={"effector_xy":(40,70)}))
    with pytest.raises(ValueError,match="registered position"):
        bind(witness.model_copy(update={"target_xy":last.prop.end}))
    alias=last.model_copy(update={"actor":Primitive(kind="translate",start=(63,50),end=last.prop.end)})
    with pytest.raises(ValueError,match="effector"):
        bind(witness,(*legacy.phases[:-1],alias))
    # An attachment actually registered on the free edge is a legitimate case.
    on_edge=last.model_copy(update={"prop":last.prop.model_copy(update={"end":target})})
    assert bind(witness,(*legacy.phases[:-1],on_edge)).phases[-1].prop.end==target
    assert "Release contact." in compile_phase(request(base,"actor"),legacy,8,10)
    assert "Remain out of contact." in compile_phase(request(base,"actor"),legacy,10,12)
    assert "contact" not in compile_phase(request(base,"prop"),legacy,8,12).lower()
    with pytest.raises(ValueError,match="boundary"):
        compile_phase(request(base,"merged"),legacy,6,10)
