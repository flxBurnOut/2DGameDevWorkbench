"""Pixel registration and reference bindings shared by every Forge event client."""
from __future__ import annotations

import base64
import hashlib
import math
from io import BytesIO
from PIL import UnidentifiedImageError
from typing import Literal

from PIL import Image, ImageChops, ImageDraw
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_serializer

from ..collaboration.structure_parser import PARSER_VERSION
from ..collaboration.structures import VisualStructures
from ..errors import ConflictError
from ..jsonio import inside, read_json, sha256_file
from . import prop_kinematics as motion
from .gates import check_contact
from .stage_ops import compose_stage, merge_layers, place_on_canvas, visible_mask


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


Box = tuple[StrictInt, StrictInt, StrictInt, StrictInt]


class Binding(Input):
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    version: str = Field(min_length=1, max_length=160)
    box: Box
    part: str | None = Field(default=None, max_length=64)


class EventSpec(Input):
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
    side: Literal["left", "right"] = "left"
    size: tuple[StrictInt, StrictInt] = (128, 128)
    ground: StrictInt | None = None
    sample: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,47}$")
    amount_y: StrictInt = Field(default=0, ge=-512, le=512)
    axis: Literal["vertical", "horizontal"] = "vertical"
    tip_inset: StrictInt = Field(default=0, ge=0, le=128)
    base_on_top: StrictBool = True
    attachments: dict[str, Box] | None = None
    surface_reference: Binding | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        # Preserve original JSON bytes and approval fingerprints when new fields keep defaults.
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


def stage_images(refs: References, spec: EventSpec):
    w, h = spec.size
    if not 16 <= min(w, h) <= max(w, h) <= 512:
        raise ValueError("舞台宽高应在 16 到 512 像素之间")
    if not spec.intent.strip():
        raise ValueError("请输入交互意图")
    actor, effector = refs.resolve(spec.actor)
    prop, target = refs.resolve(spec.prop)
    prop_source_size = prop.size
    if spec.terminal and spec.motion != "in_place":
        raise ValueError("独立终态图仅用于原位状态切换")
    prop_masks = {"target": target}
    if spec.moving:
        prop_masks["body"] = validate_box(prop, spec.moving)
    if spec.attachments:
        for name, box in spec.attachments.items():
            if not name or not name.strip():
                raise ValueError("附件名称不能为空")
            prop_masks[f"attachment:{name}"] = validate_box(prop, box)
    if spec.sample:
        if actor.size != spec.size or prop.size != spec.size or spec.gap != 0:
            raise ValueError("归档参考图需在已登记的原始舞台预览")
        start = merge_layers(actor, prop)
        offsets = [(0, 0), (0, 0)]
        ground = spec.ground if spec.ground is not None else max(actor.getbbox()[3], prop.getbbox()[3])
    else:
        if spec.motion == "translate":
            stage_motion = (spec.amount, spec.amount_y)
        elif spec.motion == "hinge_swing":
            stage_motion = (spec.amount, 0) if spec.axis == "vertical" else (0, spec.amount)
        else:
            stage_motion = (0, 0)
        stage = compose_stage(actor, prop, size=spec.size, gap=spec.gap, ground_y=spec.ground,
                              motion=stage_motion, actor_side=spec.side, actor_masks={"effector": effector},
                              prop_masks=prop_masks)
        actor, prop = stage.actor.image, stage.prop.image
        effector, prop_masks = stage.actor.masks["effector"], stage.prop.masks
        offsets = [stage.actor.offset, stage.prop.offset]
        start, ground = stage.merged_start, stage.ground_y
    attachment_masks = {name: prop_masks[f"attachment:{name}"] for name in (spec.attachments or ())}
    body_mask = prop_masks.get("body")
    if body_mask is not None and attachment_masks:
        for mask in attachment_masks.values():
            body_mask = ImageChops.subtract(body_mask, mask)
    parts = motion.split_prop(prop, body=body_mask, attachments=attachment_masks or None,
                              base_on_top=spec.base_on_top)
    if not parts.body.getbbox():
        raise ValueError("可动区域没有覆盖可见像素")
    l, t, r, b = parts.body.getbbox()
    if spec.pivot:
        pivot = (spec.pivot[0]+offsets[1][0], spec.pivot[1]+offsets[1][1])
    elif spec.motion == "hinge_swing" and spec.axis == "horizontal":
        pivot = (l, t if spec.amount >= 0 else b-1)
    else:
        pivot = (l if spec.amount >= 0 else r-1, b-1)
    if not (0 <= pivot[0] < w and 0 <= pivot[1] < h):
        raise ValueError("转轴超出舞台")
    if spec.motion == "translate":
        end = motion.translate(parts, (spec.amount, spec.amount_y)).render()
    elif spec.motion == "rotate_2d":
        end = motion.rotate_2d(parts, pivot=pivot, degrees=spec.amount).render()
    elif spec.motion == "hinge_swing":
        if spec.axis not in ("vertical", "horizontal"):
            raise ValueError("铰链轴向必须是 vertical 或 horizontal")
        hinge_pivot = pivot[0] if spec.axis == "vertical" else pivot[1]
        surface_ref = None
        if spec.surface_reference:
            source, _ = refs.resolve(spec.surface_reference)
            if source.size != prop_source_size:
                raise ValueError("底面参考图须与物件初态使用同一网格")
            surface_ref = place_on_canvas(source, spec.size, offsets[1])
        end = motion.hinge_swing(parts, pivot=hinge_pivot, extent=spec.amount, axis=spec.axis,
                                 tip_inset=spec.tip_inset, surface_reference=surface_ref).render()
    else:
        end = motion.in_place(parts).render()
        if spec.terminal:
            source, _ = refs.resolve(spec.terminal)
            if source.size != prop_source_size:
                raise ValueError("终态图须与物件初态使用同一网格")
            end = place_on_canvas(source, spec.size, offsets[1])
    end_actor = place_on_canvas(actor, spec.size, (spec.actor_dx, spec.actor_dy))
    merged = merge_layers(end_actor, end)
    check = check_contact(effector, prop_masks["target"], max_distance_px=2)
    # A translated target has a corresponding mask. For other primitives a
    # deformed or hidden part cannot be inferred from the end silhouette.
    terminal_contact = None
    if spec.motion == "translate" and not spec.moving:
        final_effector = place_on_canvas(effector, spec.size, (spec.actor_dx, spec.actor_dy))
        final_target = place_on_canvas(prop_masks["target"], spec.size, (spec.amount, spec.amount_y))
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
    return ({"actor-start": actor, "prop-start": prop, "actor-end": end_actor, "prop-end": end,
             "merged-start": start, "merged-end": merged, "stationary": parts.base},
            dict(offsets=offsets, ground=ground, pivot=pivot, terminal_contact=terminal_contact,
                 kinematics=kinematics,
                 contact=dict(**check.measurements, codes=list(check.codes),
                              scope="initial", evidence="region" if spec.actor.part or spec.prop.part else "box")))


def stage_preview(refs, spec):
    try:
        images, data = stage_images(refs, spec)
    except ValueError as exc:
        msg = str(exc)
        code = "OVERLAP" if "overlap" in msg else "BOUNDS" if any(word in msg for word in (
            "clip", "ground", "exceed", "clearance", "width", "bounds", "canvas", "outside")) else "INVALID"
        return None, dict(valid=False, code=code, message=msg)
    return images, dict(valid=True, **data, start=png(images["merged-start"]), end=png(images["merged-end"]))
