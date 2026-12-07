"""Offline contracts for registration, measured ownership, two palette levels and safe independent layers."""
import json
import socket

import pytest
from PIL import Image, ImageChops, ImageDraw

from sprite_pipeline.coip.dual_track import (EntityPalettes, PropPriors, SamplingGrid, calibrate_stage,
    export_dual_tracks, measure_visible, owner_prompts, project_visible, repair_frame)
from sprite_pipeline.coip.frame_ops import L1Budget, align_l1
from sprite_pipeline.coip.sam_bridge import VisibleLayers


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*_a,**_kw):
        raise AssertionError("dual-track operations are offline")
    monkeypatch.setattr(socket,"getaddrinfo",forbidden)
    monkeypatch.setattr(socket.socket,"connect",forbidden)


def mask(size,*rects):
    im=Image.new("L",size)
    for rect in rects:
        ImageDraw.Draw(im).rectangle(rect,fill=255)
    return im


def layer(m,rgb):
    out=Image.new("RGBA",m.size,rgb+(255,))
    return Image.composite(out,Image.new("RGBA",m.size),m)


def test_prompts_only_use_exclusive_pixels_on_rectangular_canvas():
    size=(14,8)
    a=layer(mask(size,(0,1,4,7)),(64,70,89))
    p=layer(mask(size,(4,2,12,6)),(185,72,32))
    pa,pp=owner_prompts(a,p,(70,40))
    assert pa.box==(0,5,25,40) and pp.box==(20,10,65,35)
    for prompt,other in ((pa,pp),(pp,pa)):
        positives=[xy for xy,v in zip(prompt.points,prompt.labels) if v]
        negatives=[xy for xy,v in zip(other.points,other.labels) if not v]
        assert positives==negatives and len(set(positives))==5
        for x,y in positives:
            i,j=int((x+.5)/5),int((y+.5)/5)
            assert bool(a.getpixel((i,j))[3])==(prompt.id=="actor")
            assert bool(p.getpixel((i,j))[3])==(prompt.id=="prop")
    with pytest.raises(ValueError):
        owner_prompts(a,a,size)


def test_large_grid_roundtrip_is_coordinate_only():
    g=SamplingGrid.fit((1537,531))
    assert g.working==(1024,354)
    assert g.point(g.point((1342.125,244.625)),inverse=True)==pytest.approx((1342.125,244.625))
    m=mask(g.working,(20,30,36,45))
    back=g.native_mask(m)
    assert back.size==g.native and back.getextrema()==(0,255) and sum(back.histogram()[1:255])==0


def test_measurement_keeps_overlap_and_missed_foreground():
    size=(5,1);a=mask(size,(0,0,1,0));p=mask(size,(1,0,2,0));w=mask(size,(3,0,3,0))
    rgb=Image.new("RGB",size,(72,111,84));q=measure_visible(rgb,a,p,w)
    assert q.measured.unresolved.tobytes()==bytes([0,255,0,255,0])
    rebuilt=Image.alpha_composite(q.measured.prop,q.measured.actor)
    rebuilt.paste(q.foreground,mask=q.measured.unresolved)
    assert rebuilt.tobytes()==q.foreground.tobytes()
    assert q.foreground.getpixel((4,0))[3]==0


def test_downsample_independent_material_not_half_owner_mixture():
    a=mask((4,1),(0,0,2,0));p=mask((4,1),(3,0,3,0))
    im=Image.alpha_composite(layer(a,(246,0,0)),layer(p,(0,0,200)))
    o=project_visible(measure_visible(im,a,p,Image.new("L",im.size)),(2,1))
    assert o.measured.actor.getpixel((0,0))==(246,0,0,255)
    assert o.measured.unresolved.getpixel((1,0))==255
    assert not o.measured.prop.getbbox()
    # The same tie against unassigned material cannot silently turn into an actor cell.
    empty=Image.new("L",im.size)
    unknown=project_visible(measure_visible(im,a,empty,p),(2,1)).measured
    assert unknown.unresolved.getpixel((1,0))==255 and not unknown.actor.getpixel((1,0))[3]


@pytest.mark.parametrize("kind,state,expected",[
    ("appearance","initial",(134,67,15,255)),("appearance","terminal",(252,204,20,255)),
    ("appearance","unknown",(0,0,0,0)),("geometry","initial",(0,0,0,0)),("geometry","terminal",(0,0,0,0))])
def test_hidden_material_requires_right_state_and_unchanged_geometry(kind,state,expected):
    size=(11,5);am=mask(size,(5,1,5,3));pm=mask(size,(1,1,8,3));base=mask(size,(1,1,2,3))
    actor=layer(am,(10,170,200));p0=layer(pm,(134,67,15));p1=p0.copy();p1.putpixel((5,2),(252,204,20,255))
    obs=measure_visible(Image.alpha_composite(p0,actor),am,ImageChops.subtract(pm,am),pm)
    original=obs.measured.prop.tobytes()
    out=repair_frame(obs,actor,PropPriors(p0,p1,kind,pm if kind=="appearance" else base),
                     state=state,confirmed_hidden=pm,visibility_window=[],sweep=am)
    assert out.layers.prop.getpixel((5,2))==expected
    assert obs.measured.prop.tobytes()==original and not out.applied_to_measured_tracks
    assert not out.lock.getbbox()


def test_moving_piece_cannot_ghost_even_when_its_colour_reoccurs():
    size=(12,6);pm=mask(size,(2,3,8,4));am=mask(size,(5,3,5,4));base=mask(size,(2,3,2,4))
    p0=layer(pm,(110,40,30));p1=layer(mask(size,(2,3,2,4),(8,1,9,4)),(110,40,30));actor=layer(am,(5,20,230))
    obs=measure_visible(Image.alpha_composite(p0,actor),am,ImageChops.subtract(pm,am),pm)
    out=repair_frame(obs,actor,PropPriors(p0,p1,"geometry",base),state="initial",confirmed_hidden=pm,
                     visibility_window=[pm,pm],sweep=am,guard_px=0)
    assert not out.layers.prop.getpixel((5,3))[3] and not out.hole_fill.getbbox()


def test_tiered_palette_does_not_forgive_cross_owner_or_early_colours():
    size=(11,1);red=(240,24,33);blue=(35,90,240);amber=(248,190,19);green=(45,232,65)
    rgb=Image.new("RGB",size);rgb.putdata((blue,red,amber,amber,green,red,red,red,red,red,red))
    am=mask(size,(0,0,0,0),(5,0,6,0));pm=mask(size,(1,0,5,0));w=mask(size,(10,0,10,0))
    obs=measure_visible(rgb,am,pm,w); rules=EntityPalettes(layer(am,red),layer(pm,blue),new=[amber])
    # Visible prop behind an actor is also scored independently in the second tier.
    after=obs.measured.prop.copy();after.putpixel((5,0),red+(255,))
    delivered=VisibleLayers(obs.measured.actor,after,obs.measured.unresolved)
    good=rules.inspect(obs,delivered,contact_boundary=mask(size,(5,0,5,0)),allowed_new=mask(size,(2,0,2,0)))
    assert good["visible_ownership"]["actor"]["cross_entity"]==1
    p=good["visible_ownership"]["prop"]
    assert (p["allowed"],p["cross_entity"],p["out_of_palette"],p["disallowed_new"])==(1,1,1,1)
    assert good["visible_ownership"]["contact"]["allowed"]==1
    assert good["visible_ownership"]["unassigned"]["unassigned"]==1
    assert good["independent_tracks"]["prop"]["cross_entity"]==2
    early=rules.inspect(obs,delivered,contact_boundary=w,allowed_new=Image.new("L",size))
    assert early["independent_tracks"]["prop"]["disallowed_new"]==2
    assert early["visible_ownership"]["contact"]["pixels"]==0


def test_three_accounts_and_lock_guard_have_zero_oracle_errors():
    size=(17,11);pm=mask(size,(1,1,15,9));am=mask(size,(7,2,8,8));unknown=mask(size,(12,3,12,7))
    role=layer(am,(42,75,142));clean=layer(pm,(101,65,41));noisy=layer(pm,(105,67,44))
    raw=Image.alpha_composite(noisy,role);sam=ImageChops.subtract(ImageChops.subtract(pm,am),unknown)
    obs=measure_visible(raw,am,sam,pm)
    before=obs.measured.prop.tobytes();l1=align_l1([obs.measured.prop],budget=L1Budget(1,0))
    sweep=mask(size,(6,0,9,10));hist=mask(size,(1,1,13,9))
    fix=repair_frame(obs,role,PropPriors(clean,clean,"geometry",pm),state="initial",confirmed_hidden=Image.new("L",size),
                     visibility_window=[hist,sam],sweep=sweep,guard_px=1)
    oracle_unsafe=mask(size,(5,0,10,10),(11,2,13,8),(14,0,16,10))
    assert fix.static_writes.getbbox() and not ImageChops.darker(fix.static_writes,oracle_unsafe).getbbox()
    assert obs.measured.prop.tobytes()==before==l1.frames[0].tobytes()
    assert fix.layers.prop.tobytes()!=before
    for xy in [(7,4),(12,4),(15,4)]:
        assert fix.layers.prop.getpixel(xy)==obs.measured.prop.getpixel(xy)
    assert sum(m.histogram()[255] for m in fix.claims.values())+fix.cleaned.unresolved.histogram()[255]==obs.measured.unresolved.histogram()[255]


def test_deliveries_keep_shared_clock_standalone_endpoint_and_no_overwrite(tmp_path):
    size=(12,7);a=mask(size,(1,2,3,5));p=mask(size,(7,2,10,5))
    roles=VisibleLayers(layer(a,(220,30,19)),layer(p,(75,85,122)),Image.new("L",size))
    endpoint=layer(p,(252,177,22));merged=Image.alpha_composite(roles.prop,roles.actor)
    args=dict(native_size=(120,70),source_indices=[0,2],pts_seconds=[0,.5],fps=4,ground_y=6,
              actor_origins=((1,2),(3,2)),sweep=a,verdict="FALLBACK_MERGED")
    path=export_dual_tracks(tmp_path/"new",[roles]*2,[merged]*2,endpoint,**args)
    manifest=json.loads(path.read_bytes());stage=json.loads((path.parent/manifest["S"]["path"]).read_bytes())
    assert stage["actor_delta"]==[2,0] and stage["source_indices"]==[0,2]
    assert Image.open(path.parent/manifest["P_S1"]["path"]).tobytes()==endpoint.tobytes()
    for field in ("F_A","F_P","merged_comparator"):
        ref=path.parent/manifest[field]["path"];files=json.loads(ref.read_bytes())
        assert len(files["frames"])==2 and (ref.parent/files["preview"]["path"]).is_file()
    with pytest.raises(FileExistsError):
        export_dual_tracks(path.parent,[roles]*2,[merged]*2,endpoint,**args)


def test_static_veto_protects_persistent_wrong_ownership_and_outside_new_material():
    size=(7,5)
    pm=mask(size,(0,0,6,4));empty=Image.new("L",size)
    blue=(24,85,172);red=(193,77,61);gold=(239,187,34)
    prop=layer(pm,blue);terminal=prop.copy();terminal.putpixel((5,2),gold+(255,))
    actor=layer(mask(size,(0,0,0,1)),red)
    actual=prop.copy();actual.putpixel((2,2),red+(255,));actual.putpixel((3,2),(26,86,173,255))
    obs=measure_visible(actual,empty,pm,pm)
    rules=EntityPalettes(actor,prop,new=[gold],tolerance=4)
    args=dict(confirmed_hidden=empty,visibility_window=[pm,pm],sweep=empty,guard_px=0,palettes=rules)
    priors=PropPriors(prop,terminal,"appearance",pm)
    fix=repair_frame(obs,actor,priors,state="terminal",allowed_new=empty,**args)
    assert fix.static_writes.getpixel((3,2)) and not fix.lock.getpixel((2,2)) and not fix.lock.getpixel((5,2))
    assert fix.layers.prop.getpixel((2,2))==actual.getpixel((2,2))
    with pytest.raises(ValueError,match="active"):
        repair_frame(obs,actor,priors,state="initial",allowed_new=pm,**args)


def test_l1_fits_only_first_composite_and_moves_both_roles_and_uncertainty_together():
    size=(16,6)
    a=mask(size,(3,1,5,3));p=mask(size,(8,0,11,4));w=mask(size,(6,3,6,3))
    raw=measure_visible(Image.new("RGB",size,(19,34,83)),a,p,w)
    original=raw.foreground.tobytes()
    first=Image.new("RGBA",size);first.paste(raw.foreground,(1,0))
    reg,(moved,)=calibrate_stage([raw],first,budget=L1Budget(2,1))
    assert reg.l1_shift_xy_px==(1,0) and reg.l1_timing_shift_frames==0
    assert moved.measured.unresolved.getbbox()==(7,3,8,4)
    assert moved.measured.actor.getbbox()==(4,1,7,4) and moved.measured.prop.getbbox()==(9,0,13,5)
    assert moved.foreground.tobytes()==first.tobytes() and raw.foreground.tobytes()==original


def test_exact_phase_only_colour_is_not_licensed_by_a_nearby_old_swatch():
    m=mask((2,1),(0,0,1,0));base=(95,78,64);new=(104,79,64)
    src=layer(m,new);palette=EntityPalettes(layer(m,(20,32,48)),layer(m,base),new=[new],tolerance=32)
    assert palette.count(src,m,"prop",Image.new("L",m.size))["disallowed_new"]==2
    assert palette.count(src,m,"prop",m)["allowed"]==2
