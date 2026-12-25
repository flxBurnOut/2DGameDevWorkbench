"""Pixel registration and reference bindings shared by every Forge event client."""
from __future__ import annotations

import base64
import hashlib
import math
from io import BytesIO
from PIL import UnidentifiedImageError
from typing import Annotated, Literal

import numpy as np
from PIL import Image, ImageChops, ImageDraw
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_serializer

from ..collaboration.structure_parser import PARSER_VERSION
from ..collaboration.structures import VisualStructures
from ..errors import ConflictError
from ..jsonio import inside, read_json, sha256_file
from . import prop_kinematics as motion
from .gates import check_contact, palette
from .interaction_policy import InteractionPolicy
from .interruption.markers import preview as interruption_preview
from .orientation import ForceGeometry, check_wording
from .prompt_compiler import Primitive
from .stage_ops import compose_stage, merge_layers, place_on_canvas, visible_mask


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


Box = tuple[StrictInt, StrictInt, StrictInt, StrictInt]
Channel = Annotated[StrictInt, Field(ge=0, le=255)]
RgbTriple = tuple[Channel, Channel, Channel]


class Binding(Input):
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    version: str = Field(min_length=1, max_length=160)
    box: Box
    part: str | None = Field(default=None, max_length=64)


class EventSpec(Input):
    interaction: InteractionPolicy | None = None
    actor: Binding
    prop: Binding
    terminal: Binding | None = None
    intent: str = Field(min_length=1, max_length=700)
    motion: Literal["translate", "rotate_2d", "hinge_swing", "in_place"] = "translate"
    gap: StrictInt = Field(default=4, ge=-128, le=512)
    amount: StrictInt = Field(default=12, ge=-512, le=512)
    actor_dx: StrictInt = Field(default=0, ge=-512, le=512)
    actor_dy: StrictInt = Field(default=0, ge=-512, le=512)
    moving: Box | None = None
    pivot: tuple[StrictInt, StrictInt] | None = None
    side: Literal["left", "right", "top", "stage"] = "left"
    size: tuple[StrictInt, StrictInt] = (128, 128)
    ground: StrictInt | None = None
    sample: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,47}$")
    amount_y: StrictInt = Field(default=0, ge=-512, le=512)
    axis: Literal["vertical", "horizontal"] = "vertical"
    tip_inset: StrictInt = Field(default=0, ge=0, le=128)
    base_on_top: StrictBool = True
    attachments: dict[str, Box] | None = None
    surface_reference: Binding | None = None
    approved_new_colors: list[RgbTriple] | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("approved_new_colors")
    @classmethod
    def _unique_approved_colors(cls, value):
        if value is not None and len(set(value)) != len(value):
            raise ValueError("核准的新颜色不能包含重复项")
        return value

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        # Preserve original JSON bytes and approval fingerprints when new fields keep defaults.
        if self.interaction is None:
            data.pop("interaction", None)
        if self.amount_y == 0:
            data.pop("amount_y", None)
        if self.axis == "vertical":
            data.pop("axis", None)
        if self.tip_inset == 0:
            data.pop("tip_inset", None)
        if self.base_on_top is True:
            data.pop("base_on_top", None)
        if self.attachments is None:
            data.pop("attachments", None)
        if self.surface_reference is None:
            data.pop("surface_reference", None)
        if self.approved_new_colors is None:
            data.pop("approved_new_colors", None)
        return data


def png(image: Image.Image) -> str:
    output = BytesIO()
    image.save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode("ascii")


def decode(data: bytes) -> Image.Image:
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("参考图超过 8 MB")
    try:
        with Image.open(BytesIO(data)) as im:
            if (im.format != "PNG" or im.n_frames != 1 or max(im.size) > 1024
                    or ("A" not in im.getbands() and "transparency" not in im.info)):
                raise ValueError("请选择带透明通道的单张 PNG，长边不超过 1024 px")
            rgba = im.convert("RGBA")
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
        raise ValueError("无法读取 PNG，请检查图片完整性和尺寸") from exc
    alpha = rgba.getchannel("A")
    if not alpha.getbbox() or alpha.getextrema()[0] == 255:
        raise ValueError("参考图需要可见主体和透明背景")
    if any(alpha.histogram()[1:255]):
        rgba.putalpha(alpha.point([0] * 128 + [255] * 128))
    if not rgba.getbbox():
        raise ValueError("未检测到可见主体")
    return rgba


def validate_box(image, box):
    l, t, r, b = box
    if not (0 <= l < r <= image.width and 0 <= t < b <= image.height):
        raise ValueError("部件框超出原图")
    mask = Image.new("L", image.size)
    ImageDraw.Draw(mask).rectangle((l, t, r-1, b-1), fill=255)
    return ImageChops.darker(mask, visible_mask(image))


class References:
    def __init__(self, service):
        self.service = service
        self.folder = service.settings.data_root / "coip" / "sources"
        self.structures = VisualStructures(service)

    def put(self, data: bytes) -> str:
        decode(data)
        key = hashlib.sha256(data).hexdigest()
        path = self.folder / (key + ".png")
        if not path.exists():
            self.folder.mkdir(parents=True, exist_ok=True)
            self.service._atomic_write_bytes(path, data)
        return key

    def lookup(self, key: str):
        path = inside(self.folder, self.folder / (key + ".png"))
        if not path.is_file() or sha256_file(path) != key:
            raise ConflictError("参考图已变化，请重新选择")
        image = decode(path.read_bytes())
        candidates = []
        for file in self.structures.root.glob("*/record.json"):
            try:
                record = read_json(file)
                if (record["source"]["sha256"] == key and record["parser_version"] == PARSER_VERSION
                        and record["version"] == 1 and record["revision"] > 0):
                    candidates.append((record["updated_at"], file.parent.name))
            except (OSError, KeyError, TypeError, ValueError):
                continue
        if not candidates:
            return image, "alpha-v1", {}, {}
        identity = max(candidates)[1]
        record = self.structures.load(identity)
        if record.get("pending") or record["state"] != "ready":
            raise ConflictError("原图结构正在更新或不可用，请重新读取")
        doc = self.structures.document(record)
        if (doc["version"] != 1 or doc["revision"] != record["revision"]
                or doc["source_sha256"] != key or record["parser_version"] != PARSER_VERSION):
            raise ConflictError("结构版本或来源不匹配")
        masks = {}
        for item in doc["masks"]:
            folder = self.structures.folder(identity)
            with Image.open(inside(folder, folder / item["file"])) as source:
                if source.size != image.size:
                    raise ConflictError("部件掩码尺寸与原图不一致")
                masks[item["id"]] = ImageChops.darker(source.convert("L").point([0]*128+[255]*128), visible_mask(image))
        parts = {}
        for part in doc["data"]["parts"]:
            pid = part["id"]
            box = masks[pid].getbbox() if pid in masks else part.get("box")
            if box and part.get("visibility") == "visible":
                parts[pid] = dict(name=part["name"], kind=part["kind"], box=(
                    math.floor(box[0]), math.floor(box[1]), math.ceil(box[2]), math.ceil(box[3])))
        return image, f"{identity}:{record['revision']}:{doc['token']}", parts, masks

    def describe(self, key, role):
        image, version, parts, _ = self.lookup(key)
        chosen = next((k for k, v in parts.items() if role == "actor" and v["kind"] == "hand"), None)
        if not chosen and role == "prop":
            chosen = next(iter(parts), None)
        box = parts[chosen]["box"] if chosen else image.getbbox()
        return dict(sha256=key, version=version, box=box, part=chosen, parts=parts,
                    width=image.width, height=image.height, png=png(image),
                    cache=version != "alpha-v1")

    def resolve(self, item: Binding):
        image, version, parts, masks = self.lookup(item.sha256)
        if item.version != version or (item.part and item.part not in parts):
            raise ConflictError("部件版本已变化，请刷新参考图并重新确认")
        mask = validate_box(image, item.box)
        if item.part in masks and item.box == parts[item.part]["box"]:
            mask = masks[item.part]
        return image, mask


def _partition(prop, masks, spec):
    attachments = {name: masks[f"attachment:{name}"] for name in (spec.attachments or ())}
    body = masks.get("body")
    if body is not None:
        for mask in attachments.values():
            body = ImageChops.subtract(body, mask)
    parts = motion.split_prop(prop, body=body, attachments=attachments, base_on_top=spec.base_on_top)
    if not parts.body.getbbox():
        raise ValueError("可动区域没有覆盖可见像素")
    return parts


def _pivot(spec, parts, offset):
    if spec.pivot:
        return (spec.pivot[0] + offset[0], spec.pivot[1] + offset[1])
    l, t, r, b = parts.body.getbbox()
    if spec.motion == "hinge_swing" and spec.axis == "horizontal":
        return (l, t if spec.amount >= 0 else b - 1)
    return (l if spec.amount >= 0 else r - 1, b - 1)


def _clearance(spec, prop, parts):
    """Only the footprint beyond the original alpha bounds needs extra space."""
    bounds = prop.getbbox()
    if spec.motion == "translate":
        moving = visible_mask(parts.body)
        for part in parts.attachments.values():
            moving = ImageChops.lighter(moving, visible_mask(part))
        mb = moving.getbbox()
        return tuple(min(0, mb[i] + d - bounds[i]) if d < 0 else
                     max(0, mb[i+2] + d - bounds[i+2]) for i, d in enumerate((spec.amount, spec.amount_y)))
    if spec.motion == "hinge_swing":
        i = int(spec.axis == "horizontal")
        axis = _pivot(spec, parts, (0, 0))[i]
        edge = axis + spec.amount
        extra = min(0, edge - bounds[i]) if spec.amount < 0 else max(0, edge + 1 - bounds[i+2])
        return (0, extra) if i else (extra, 0)
    return (0, 0)


def _receiving_point(spec, parts, end_parts, pivot, target):
    """Trace this exact visible pixel, without searching for a new nearest part."""
    if parts.base.getpixel(target)[3] or spec.motion == "in_place":
        return None
    if spec.motion == "translate":
        dest = (target[0] + spec.amount, target[1] + spec.amount_y)
    elif spec.motion == "hinge_swing":
        i = int(spec.axis == "horizontal")
        coord = pivot[i]
        dest = list(target)
        for name, part in parts.attachments.items():
            if part.getpixel(target)[3]:
                dest[i] += end_parts.attachments[name].getbbox()[i] - part.getbbox()[i]
                break
        else:
            bb = parts.body.getbbox()
            lo, hi = bb[i], bb[i+2] - 1
            tip = lo if abs(coord-lo) > abs(hi-coord) else hi
            dest[i] = round(motion.hinge_coordinate(target[i], coord, tip, spec.amount))
            # Project along the tapered column as well as across the hinge.
            depth = abs(spec.amount)
            inset = (2 * spec.tip_inset * abs(dest[i] - coord) + depth - 1) // (2 * depth)
            j = 1 - i
            span = bb[j+2] - bb[j]
            dest[j] = bb[j] + inset + round(
                (target[j] - bb[j]) * (span - 2 * inset - 1) / max(1, span - 1))
            if not end_parts.body.getpixel(tuple(dest))[3] or any(
                    a.getpixel(tuple(dest))[3] for a in end_parts.attachments.values()):
                return None
        dest = tuple(dest)
    else:
        return None
    if parts.base_on_top and parts.base.getpixel(dest)[3]:
        return None
    return dest if dest != target else None


def force_geometry(spec, actor, preview):
    pair = preview["contact"]["closest_pair"]
    if not pair or spec.motion == "in_place":
        return None
    target = tuple(pair[1])
    l, t, r, b = actor.getbbox()
    center = ((l + r - 1) / 2, (t + b - 1) / 2)
    end = preview.get("target_end")
    pivot = preview["pivot"]
    if spec.motion == "rotate_2d":
        if not spec.amount or preview["target_fixed"]:
            return None
        primitive = Primitive(kind="rotate_2d", pivot=pivot, degrees=spec.amount)
    elif not end:
        return None
    elif spec.motion == "translate":
        primitive = Primitive(kind="translate", start=target, end=end)
    else:
        edge = list(target)
        i = int(spec.axis == "horizontal")
        edge[i] = pivot[i] + spec.amount
        primitive = Primitive(kind="hinge_swing", axis=spec.axis, pivot=pivot, end=tuple(edge))
    return ForceGeometry(actor=center, target=target, target_end=end, motion=primitive)


def stage_images(refs: References, spec: EventSpec):
    w, h = spec.size
    if not 16 <= min(w, h) <= max(w, h) <= 512:
        raise ValueError("舞台宽高应在 16 到 512 像素之间")
    if not spec.intent.strip():
        raise ValueError("请输入交互意图")
    actor, effector = refs.resolve(spec.actor)
    prop, target = refs.resolve(spec.prop)
    prop_source_size = prop.size
    if spec.approved_new_colors is not None and spec.terminal is None:
        raise ValueError("声明核准的新颜色时须提供终态参考图与变化区域")
    if spec.approved_new_colors is not None and spec.motion == "in_place":
        raise ValueError("原位切换无需声明局部改色核准色")
    if spec.terminal and spec.motion != "in_place" and not spec.approved_new_colors:
        raise ValueError("几何运动叠加局部外观变化须声明核准的新颜色")
    prop_masks = {"target": target}
    if spec.moving:
        prop_masks["body"] = validate_box(prop, spec.moving)
    if spec.attachments:
        for name, box in spec.attachments.items():
            if not name or not name.strip():
                raise ValueError("附件名称不能为空")
            prop_masks[f"attachment:{name}"] = validate_box(prop, box)
    if spec.sample or spec.side == "stage":
        if actor.size != spec.size or prop.size != spec.size or spec.gap != 0:
            raise ValueError("归档或原画布配准参考图需与舞台同尺寸且间距为 0")
        start = merge_layers(actor, prop)
        offsets = [(0, 0), (0, 0)]
        ground = spec.ground if spec.ground is not None else max(actor.getbbox()[3], prop.getbbox()[3])
        if not 0 <= ground <= h:
            raise ValueError("地平线超出舞台范围")
    else:
        stage_motion = _clearance(spec, prop, _partition(prop, prop_masks, spec))
        stage = compose_stage(actor, prop, size=spec.size, gap=spec.gap, ground_y=spec.ground,
                              motion=stage_motion, actor_side=spec.side, actor_masks={"effector": effector},
                              prop_masks=prop_masks)
        actor, prop = stage.actor.image, stage.prop.image
        effector, prop_masks = stage.actor.masks["effector"], stage.prop.masks
        offsets = [stage.actor.offset, stage.prop.offset]
        start, ground = stage.merged_start, stage.ground_y
    attachment_masks = {name: prop_masks[f"attachment:{name}"] for name in (spec.attachments or ())}
    parts = _partition(prop, prop_masks, spec)
    pivot = _pivot(spec, parts, offsets[1])
    if not (0 <= pivot[0] < w and 0 <= pivot[1] < h):
        raise ValueError("转轴超出舞台")
    surface_ref = None
    end_parts = None
    if spec.motion == "translate":
        end = motion.translate(parts, (spec.amount, spec.amount_y)).render()
    elif spec.motion == "rotate_2d":
        end = motion.rotate_2d(parts, pivot=pivot, degrees=spec.amount).render()
    elif spec.motion == "hinge_swing":
        if spec.axis not in ("vertical", "horizontal"):
            raise ValueError("铰链轴向必须是 vertical 或 horizontal")
        hinge_pivot = pivot[0] if spec.axis == "vertical" else pivot[1]
        if spec.surface_reference:
            source, _ = refs.resolve(spec.surface_reference)
            if source.size != prop_source_size:
                raise ValueError("底面参考图须与物件初态使用同一网格")
            surface_ref = place_on_canvas(source, spec.size, offsets[1])
        end_parts = motion.hinge_swing(parts, pivot=hinge_pivot, extent=spec.amount, axis=spec.axis,
                                      tip_inset=spec.tip_inset, surface_reference=surface_ref)
        end = end_parts.render()
    else:
        end = motion.in_place(parts).render()
        if spec.terminal:
            source, _ = refs.resolve(spec.terminal)
            if source.size != prop_source_size:
                raise ValueError("终态图须与物件初态使用同一网格")
            end = place_on_canvas(source, spec.size, offsets[1])
    appearance_region_box = None
    if spec.terminal and spec.motion != "in_place":
        source, part_region_src = refs.resolve(spec.terminal)
        if source.size != prop_source_size:
            raise ValueError("终态图须与物件初态使用同一网格")
        terminal_stage = place_on_canvas(source, spec.size, offsets[1])
        if spec.terminal.part:
            region_src = part_region_src
        else:
            rl, rt, rr, rb = spec.terminal.box
            region_src = Image.new("L", source.size, 0)
            ImageDraw.Draw(region_src).rectangle((rl, rt, rr - 1, rb - 1), fill=255)
        change_region = place_on_canvas(region_src, spec.size, offsets[1])
        approved_set = {(int(cr), int(cg), int(cb)) for cr, cg, cb in (spec.approved_new_colors or ())}
        initial_pal = palette(prop)
        if approved_set & initial_pal:
            raise ValueError("核准的新颜色不能与物件初态已有颜色重复")
        geom_arr = np.array(end.convert("RGBA"), dtype=np.uint8)
        term_arr = np.array(terminal_stage.convert("RGBA"), dtype=np.uint8)
        geom_vis = geom_arr[:, :, 3] > 0
        term_vis = term_arr[:, :, 3] > 0
        diff_mask = (term_vis != geom_vis) | (
            term_vis & np.any(term_arr[:, :, :3] != geom_arr[:, :, :3], axis=2)
        )
        reg_b = np.array(change_region) > 127
        base_b = np.array(visible_mask(parts.base)) > 127
        if np.any(diff_mask & (~reg_b) & base_b):
            raise ValueError("终态图在登记变化区域外擅自修改了固定底座像素")
        if np.any(diff_mask & (~reg_b)):
            raise ValueError("终态图在登记变化区域外存在越界改色或几何不一致")
        changed_in_reg = diff_mask & reg_b
        if np.any(term_vis & ~geom_vis):
            raise ValueError("局部改色不能在几何终态的透明位置增加可见像素")
        if not np.any(changed_in_reg):
            raise ValueError("登记的变化区域内未检测到核准新增色（漏亮）")
        changed_rgba = term_arr[changed_in_reg]
        changed_on_base = base_b[changed_in_reg]
        for px, on_base in zip(changed_rgba, changed_on_base):
            rgb = (int(px[0]), int(px[1]), int(px[2]))
            if int(px[3]) != 255 or rgb not in approved_set:
                if on_base:
                    raise ValueError("变化区域内不得将固定底座改为未核准颜色或透明")
                raise ValueError("变化区域内仅允许使用已核准的新颜色")
        observed_new = {(int(px[0]), int(px[1]), int(px[2])) for px in changed_rgba}
        if observed_new != approved_set:
            raise ValueError("登记的变化区域存在漏亮，未覆盖全部核准新增色")
        end = terminal_stage
        appearance_region_box = list(change_region.getbbox()) if change_region.getbbox() else None
    end_actor = place_on_canvas(actor, spec.size, (spec.actor_dx, spec.actor_dy))
    merged = merge_layers(end_actor, end)
    check = check_contact(effector, prop_masks["target"], max_distance_px=2)
    # A translated target has a deterministic final mask even when only a moving slab translates.
    terminal_contact = None
    if spec.motion == "translate":
        final_effector = place_on_canvas(effector, spec.size, (spec.actor_dx, spec.actor_dy))
        if not spec.moving:
            final_target = place_on_canvas(prop_masks["target"], spec.size, (spec.amount, spec.amount_y))
        else:
            moving_vis = visible_mask(parts.body)
            for att_im in parts.attachments.values():
                moving_vis = ImageChops.lighter(moving_vis, visible_mask(att_im))
            target_body = ImageChops.darker(prop_masks["target"], moving_vis)
            target_base = ImageChops.darker(prop_masks["target"], visible_mask(parts.base))
            moved_target = place_on_canvas(target_body, spec.size, (spec.amount, spec.amount_y))
            if spec.base_on_top:
                moved_target = ImageChops.subtract(moved_target, visible_mask(parts.base))
            final_target = ImageChops.lighter(moved_target, target_base)
        last = check_contact(final_effector, final_target, max_distance_px=2)
        terminal_contact = dict(**last.measurements, codes=list(last.codes))
    kinematics = dict(
        motion=spec.motion,
        pivot=list(pivot),
        amount=spec.amount,
        amount_y=spec.amount_y,
        axis=spec.axis,
        tip_inset=spec.tip_inset,
        base_on_top=spec.base_on_top,
        attachments=sorted(spec.attachments) if spec.attachments else [],
    )
    if spec.interaction:
        if spec.interaction.sampling != "rd_variable_hold":
            spec.interaction.slots(8)
        kinematics.update(interaction=spec.interaction.model_dump(mode="json"),
                          effector_box=list(effector.getbbox()), target_box=list(prop_masks["target"].getbbox()),
                          effector_part=spec.actor.part, target_part=spec.prop.part)
    if attachment_masks:
        kinematics["attachment_boxes"] = {
            name: list(mask.getbbox()) for name, mask in attachment_masks.items() if mask.getbbox()
        }
    if spec.approved_new_colors is not None:
        kinematics["approved_new_colors"] = [list(c) for c in spec.approved_new_colors]
        if appearance_region_box is not None:
            kinematics["change_region_box"] = appearance_region_box
    images = {
        "actor-start": actor,
        "prop-start": prop,
        "actor-end": end_actor,
        "prop-end": end,
        "merged-start": start,
        "merged-end": merged,
        "stationary": parts.base,
    }
    if surface_ref is not None:
        images["surface-reference"] = surface_ref
    pair = check.measurements["closest_pair"]
    target = pair[1] if pair else None
    target_end = _receiving_point(spec, parts, end_parts, pivot, target) if target else None
    return (images,
            dict(offsets=offsets, ground=ground, pivot=pivot, terminal_contact=terminal_contact,
                  target_end=target_end, target_fixed=bool(target and parts.base.getpixel(target)[3]),
                 kinematics=kinematics,
                 contact=dict(**check.measurements, codes=list(check.codes),
                              scope="initial", evidence="region" if spec.actor.part or spec.prop.part else "box")))


def stage_preview(refs, spec):
    try:
        images, data = stage_images(refs, spec)
        geometry = force_geometry(spec, images["actor-start"], data)
        report = check_wording(spec.intent, geometry) if geometry else {
            "status": "geometry_missing", "corrections": []}
        data["orientation"] = report
        data["constraints"] = dict(
            anchors=["merged-start", "merged-end"], prompt="literal_intent",
            local=["placement", "motion", "orientation"], planning="manual_or_bound_structure",
            contact_timing="unspecified", delivery="frozen_kinematics")
        if spec.interaction:
            data["constraints"].update(
                contact_timing=spec.interaction.model_dump(mode="json"),
                prompt="intent_with_timing" if spec.interaction.send_timing else "literal_intent",
                timing_cue=spec.interaction.cue(), native_trajectory_control=False)
            if spec.interaction.interruption is not None:
                data["constraints"]["interruption"] = interruption_preview(
                    images["actor-start"], images["prop-start"], data["kinematics"])
            if spec.interaction.contact_first:
                data["constraints"]["contact_order"] = dict(
                    sequence=["approach", "contact", "response"],
                    initial_gap_px=data["contact"]["distance_px"],
                    registered_parts=bool(spec.actor.part and spec.prop.part),
                    sent_to_model=spec.interaction.send_timing,
                    requires_source_review=True)
        if report["corrections"]:
            return images, dict(valid=False, code="ORIENTATION", **data,
                                message="动作方向与受力部件不一致。" + " ".join(report["corrections"]))
    except ValueError as exc:
        msg = str(exc)
        code = "OVERLAP" if "overlap" in msg else "BOUNDS" if any(word in msg for word in (
            "clip", "ground", "exceed", "clearance", "width", "bounds", "canvas", "outside")) else "INVALID"
        return None, dict(valid=False, code=code, message=msg)
    return images, dict(valid=True, **data, start=png(images["merged-start"]), end=png(images["merged-end"]))


def canonical_ground_y(preview_or_ground, height: int) -> int:
    """Return the unified exclusive ground_y coordinate in [0, height]."""
    value = preview_or_ground["ground"] if isinstance(preview_or_ground, dict) else preview_or_ground
    if type(value) is not int or not 0 <= value <= height:
        raise ValueError(f"canonical ground_y ({value!r}) must be an integer in 0..{height}")
    return value


def stage_research_preview(refs: References, request):
    """Offline/research-only stage preview with unified Template T prompt and frozen studio plate."""
    from .conditioning import (RouteAResearchConditioningRequest, build_studio_plate_contract,
                               compile_conditioning_prompt)

    if not isinstance(request, RouteAResearchConditioningRequest):
        request = RouteAResearchConditioningRequest.model_validate(request)
    if request.research_offline is not True:
        raise ValueError("Route A research preview requires research_offline=True")
    opts = request.conditioning
    spec = request.spec
    if opts.ground_y is not None:
        # Resolve canonical exclusive ground_y BEFORE stage placement (CR-M2).
        canonical_ground_y(opts.ground_y, spec.size[1])
        spec = spec.model_copy(update={"ground": opts.ground_y})
    images, preview = stage_preview(refs, spec)
    if not preview.get("valid") or not images:
        return images, preview
    ground_y = canonical_ground_y(preview["ground"], spec.size[1])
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
    plate_contract = None
    if opts.background_mode == "neutral_studio":
        plate_contract, _, _, _ = build_studio_plate_contract(
            [images["merged-start"], images["merged-end"]],
            ground_y=ground_y,
            allow_palette_fallback=opts.allow_palette_fallback,
            drift_bound=opts.drift_bound,
            horizon_shift_px=opts.horizon_shift_px,
            min_confidence=opts.min_confidence,
        )
    enriched = dict(
        preview,
        ground=ground_y,
        research_conditioning=dict(
            schema_version=request.schema_version,
            options=opts.model_dump(mode="json"),
            compiled_prompt=compiled_prompt,
            plate_contract=plate_contract.model_dump(mode="json") if plate_contract is not None else None,
        ),
    )
    return images, enriched
