"""Route A upstream conditioning, unified Template T compiler, immutable studio plate contract,
and shared plate-aware keying / bounded per-region drift compensation.

Strictly offline/research opt-in (R2-H4). Zero V3 imports.
"""
from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
import hashlib
from io import BytesIO
import math
from typing import TYPE_CHECKING, Annotated, Any, Literal

import numpy as np
from PIL import Image, ImageChops, ImageFilter, ImageOps
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator
from pixel_prop.quantize import oklab

from .contracts import Contract, FileRef, Hash, Size
from .frame_ops import exterior_mask
from .interaction_policy import InteractionPolicy

if TYPE_CHECKING:
    from .event_stage import EventSpec

RGB = tuple[int, int, int]
Channel = Annotated[StrictInt, Field(ge=0, le=255)]
RgbTriple = tuple[Channel, Channel, Channel]
MotionFamily = Literal["translate", "rotate_2d", "hinge_swing", "in_place"]
AxisKind = Literal["vertical", "horizontal"]
PromptTemplateMode = Literal["literal", "T", "T+hinge"]
BackgroundMode = Literal["legacy_scalar", "neutral_studio"]

DEFAULT_MAX_PROMPT_CHARS = 950
DEFAULT_STUDIO_WALL: RGB = (214, 221, 230)
DEFAULT_STUDIO_FLOOR: RGB = (185, 198, 213)
DEFAULT_STUDIO_HORIZON: RGB = (150, 167, 187)
DEFAULT_COLLISION_GAP_MIN = 16

_STUDIO_SUFFIX = (
    "Show the whole action once in a continuous full-body side view. "
    "Keep the pixel art, camera, scale, ground and plain background unchanged. "
    "No cuts, text or extra effects."
)

_TEMPLATE_T_BODY: dict[str, str] = {
    "translate": (
        "First reach and plant the hands against the object while it remains firmly at rest. "
        "Bend the knees, lean through the shoulders, then drive the load with two short planted steps. "
        "The hands and load travel together. Slow down into the final placement. "
        "Keep the load rigid and grounded. Release the hands only after it stops, then settle upright."
    ),
    "rotate_2d": (
        "Keep the base and pivot fixed. Reach and grasp the handle while the arm is still. "
        "Transfer weight through the legs and shoulder. The hand carries the handle along one smooth arc "
        "about the pivot until the mechanism locks at its final angle. "
        "Then let go and settle back into the starting stance."
    ),
    "in_place": (
        "Keep the feet and device planted. Reach with the nearer hand, bringing the palm to the target "
        "before anything activates. A slight shift of weight triggers the change on contact. "
        "Pull the hand clearly away, stand at rest and retain the new device state."
    ),
}

# Curated neutral studio fallback triplets (wall, floor, horizon), spanning light, mid, warm, cool, and dark neutral.
_NEUTRAL_FALLBACK_TRIPLETS: tuple[tuple[RGB, RGB, RGB], ...] = (
    ((214, 221, 230), (185, 198, 213), (150, 167, 187)),
    ((176, 182, 188), (146, 154, 162), (116, 126, 136)),
    ((138, 144, 150), (108, 115, 122), (80, 88, 96)),
    ((224, 219, 210), (194, 188, 176), (160, 152, 138)),
    ((192, 196, 188), (162, 168, 158), (130, 137, 126)),
    ((102, 108, 116), (76, 82, 90), (52, 58, 66)),
    ((234, 238, 242), (206, 212, 220), (174, 182, 192)),
    ((156, 150, 144), (126, 120, 114), (96, 90, 84)),
    ((120, 128, 134), (92, 100, 106), (66, 74, 80)),
    ((82, 86, 92), (58, 62, 68), (38, 42, 48)),
    ((204, 196, 206), (174, 166, 178), (142, 134, 146)),
    ((164, 176, 174), (134, 148, 146), (104, 118, 116)),
)


# ---------------------------------------------------------------------------
# Versioned Immutable Conditioning & Plate Contracts
# ---------------------------------------------------------------------------


class StudioPalette(Contract):
    """Three-region neutral studio stage palette (wall, floor, 1-px horizon)."""

    wall: RgbTriple = DEFAULT_STUDIO_WALL
    floor: RgbTriple = DEFAULT_STUDIO_FLOOR
    horizon: RgbTriple = DEFAULT_STUDIO_HORIZON
    fallback_used: StrictBool = False
    min_palette_gap_before: StrictInt | None = Field(default=None, ge=0, le=255)
    min_palette_gap_after: StrictInt | None = Field(default=None, ge=0, le=255)


class DecodeTransform(Contract):
    """Exact transform connecting native stage grid, uploaded anchor grid, and decoded frames."""

    scale: StrictInt = Field(ge=1)
    resample: Literal["nearest"] = "nearest"
    upload_size: tuple[Size, Size]
    decode_resize_mode: Literal["nearest", "box_then_nearest"] = "nearest"


class KeyingParameters(Contract):
    """Immutable plate-aware keying, drift compensation, and confidence parameters."""

    base_tolerance: StrictInt = Field(default=40, ge=0, le=255)
    wall_tolerance: StrictInt = Field(default=40, ge=0, le=255)
    floor_tolerance: StrictInt = Field(default=40, ge=0, le=255)
    horizon_tolerance: StrictInt = Field(default=40, ge=0, le=255)
    max_drift_rgb: StrictInt = Field(default=24, ge=0, le=64)
    horizon_shift_px: StrictInt = Field(default=2, ge=0, le=8)
    horizon_aa_band_px: StrictInt = Field(default=2, ge=0, le=8)
    fg_protect_ratio: float = Field(default=0.70, gt=0.0, le=1.0)
    fg_protect_radius: float = Field(default=18.0, ge=0.0, le=128.0)
    min_confidence: float = Field(default=0.50, ge=0.0, le=1.0)
    hole_guard_margin: float = Field(default=36.0, ge=0.0, le=255.0)
    hole_bg_margin: float = Field(default=18.0, ge=0.0, le=255.0)


class BackgroundPlateContract(Contract):
    """Versioned immutable contract describing the shared frozen native studio plate."""

    version: Literal[1] = 1
    mode: Literal["neutral_studio"] = "neutral_studio"
    native_size: tuple[Size, Size]
    upload_size: tuple[Size, Size]
    ground_y: StrictInt = Field(ge=0)
    palette: StudioPalette
    native_plate_sha256: Hash
    decode_transform: DecodeTransform
    keying: KeyingParameters

    @model_validator(mode="after")
    def _check_geometry(self) -> BackgroundPlateContract:
        nw, nh = self.native_size
        uw, uh = self.upload_size
        if self.ground_y > nh:
            raise ValueError("plate ground_y exceeds native canvas height")
        if (uw, uh) != self.decode_transform.upload_size:
            raise ValueError("plate upload_size differs from decode_transform.upload_size")
        if (uw, uh) != (nw * self.decode_transform.scale, nh * self.decode_transform.scale):
            raise ValueError("plate upload_size must equal native_size * decode_transform.scale")
        return self


class ConditioningProfile(Contract):
    """Explicit offline research conditioning profile bound into Vidu compilation and sessions."""

    version: Literal[1] = 1
    research_offline: Literal[True] = True
    prompt_template: PromptTemplateMode = "T"
    background_mode: BackgroundMode = "neutral_studio"
    max_prompt_chars: StrictInt = Field(default=DEFAULT_MAX_PROMPT_CHARS, ge=1, le=DEFAULT_MAX_PROMPT_CHARS)
    allow_palette_fallback: StrictBool = True
    drift_bound: StrictInt = Field(default=24, ge=0, le=64)
    horizon_shift_px: StrictInt = Field(default=2, ge=0, le=8)
    min_confidence: float = Field(default=0.50, ge=0.0, le=1.0)


class RouteAResearchConditioningOptions(Contract):
    """User-facing Route A offline research conditioning options."""

    version: Literal[1] = 1
    prompt_template: PromptTemplateMode = "T"
    background_mode: BackgroundMode = "neutral_studio"
    duration: StrictInt = Field(default=2, ge=1, le=16)
    seed: StrictInt | None = Field(default=2101, ge=0)
    ground_y: StrictInt | None = Field(default=None, ge=0)
    max_prompt_chars: StrictInt = Field(default=DEFAULT_MAX_PROMPT_CHARS, ge=1, le=DEFAULT_MAX_PROMPT_CHARS)
    allow_palette_fallback: StrictBool = True
    drift_bound: StrictInt = Field(default=24, ge=0, le=64)
    horizon_shift_px: StrictInt = Field(default=2, ge=0, le=8)
    min_confidence: float = Field(default=0.50, ge=0.0, le=1.0)

    def to_profile(self) -> ConditioningProfile:
        return ConditioningProfile(
            research_offline=True,
            prompt_template=self.prompt_template,
            background_mode=self.background_mode,
            max_prompt_chars=self.max_prompt_chars,
            allow_palette_fallback=self.allow_palette_fallback,
            drift_bound=self.drift_bound,
            horizon_shift_px=self.horizon_shift_px,
            min_confidence=self.min_confidence,
        )


def _load_event_spec_model():
    from .event_stage import EventSpec
    return EventSpec


class RouteAResearchConditioningRequest(BaseModel):
    """Explicit versioned offline/research request wrapper isolating Route A from EventSpec HTTP."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    schema_version: Literal["route-a-research-conditioning-v1"] = "route-a-research-conditioning-v1"
    research_offline: Literal[True] = True
    spec: Any
    conditioning: RouteAResearchConditioningOptions = Field(default_factory=RouteAResearchConditioningOptions)

    @field_validator("spec", mode="before")
    @classmethod
    def _validate_spec(cls, value: Any) -> Any:
        event_spec_cls = _load_event_spec_model()
        if isinstance(value, event_spec_cls):
            return value
        return event_spec_cls.model_validate(value)

    @model_validator(mode="after")
    def _validate_compatibility(self) -> RouteAResearchConditioningRequest:
        if self.conditioning.prompt_template == "T+hinge" and self.spec.motion != "hinge_swing":
            raise ValueError("prompt_template='T+hinge' requires EventSpec.motion == 'hinge_swing'")
        if self.conditioning.ground_y is not None and self.conditioning.ground_y > self.spec.size[1]:
            raise ValueError("conditioning.ground_y exceeds EventSpec stage height")
        return self


# ---------------------------------------------------------------------------
# Unified Template T Prompt Compiler (All 4 Motion Families + Single cue())
# ---------------------------------------------------------------------------


def _normalize_intent(intent: str) -> str:
    text = " ".join(intent.strip().split())
    if not text:
        raise ValueError("Missing interaction intent")
    if text[-1] not in ".!?。！？":
        text += "."
    return text


def _hinge_template_body(
    *,
    axis: AxisKind,
    pivot: tuple[int, int] | Sequence[int] | None,
    amount: int | None,
    target: tuple[int, int] | Sequence[int] | None = None,
    target_end: tuple[int, int] | Sequence[int] | None = None,
) -> str:
    if axis not in ("vertical", "horizontal"):
        raise ValueError("hinge_swing conditioning requires axis 'vertical' or 'horizontal'")
    if pivot is None or len(pivot) != 2:
        raise ValueError("hinge_swing conditioning requires registered pivot (x, y)")
    if amount is None or int(amount) == 0:
        raise ValueError("hinge_swing conditioning requires nonzero projected extent")
    px, py = int(pivot[0]), int(pivot[1])
    extent = int(amount)
    if axis == "vertical":
        direction = "rightward" if extent > 0 else "leftward"
    else:
        direction = "downward" if extent > 0 else "upward"
    endpoint_clause = ""
    if target is not None and target_end is not None and len(target) == 2 and len(target_end) == 2:
        tx, ty = int(target[0]), int(target[1])
        ex, ey = int(target_end[0]), int(target_end[1])
        endpoint_clause = f" Guide the grip point from ({tx},{ty}) to ({ex},{ey})."
    return (
        f"Keep the {axis} hinge fixed at ({px},{py}). "
        f"Reach and grip the free edge while the hinged leaf stays still. "
        f"Swing the leaf {direction} across the {axis} hinge by {abs(extent)} px "
        f"from the start endpoint to the final endpoint without detaching the pivot.{endpoint_clause} "
        f"Release the hand clearly after it settles, then return to rest."
    )


def compile_conditioning_prompt(
    intent: str,
    motion: MotionFamily,
    *,
    template: PromptTemplateMode = "T",
    interaction: InteractionPolicy | None = None,
    pivot: tuple[int, int] | Sequence[int] | None = None,
    axis: AxisKind = "vertical",
    amount: int | None = None,
    target: tuple[int, int] | Sequence[int] | None = None,
    target_end: tuple[int, int] | Sequence[int] | None = None,
    max_chars: int = DEFAULT_MAX_PROMPT_CHARS,
) -> str:
    """Compile the final wire prompt ONCE before freeze and enforce <= max_chars (950).

    Combines Template T (for translate / rotate_2d / hinge_swing / in_place) with
    ``interaction.cue()`` exactly once when ``interaction.send_timing`` is True.
    """
    if type(max_chars) is not int or not 1 <= max_chars <= DEFAULT_MAX_PROMPT_CHARS:
        raise ValueError(f"max_chars must be an integer in 1..{DEFAULT_MAX_PROMPT_CHARS}")
    if motion not in ("translate", "rotate_2d", "hinge_swing", "in_place"):
        raise ValueError(f"Unsupported motion family: {motion!r}")
    if template == "T+hinge" and motion != "hinge_swing":
        raise ValueError("template='T+hinge' requires motion='hinge_swing'")

    if template == "literal":
        base = " ".join(intent.strip().split())
        if not base:
            raise ValueError("Missing interaction intent")
    else:
        normalized = _normalize_intent(intent)
        if motion == "hinge_swing":
            body = _hinge_template_body(
                axis=axis, pivot=pivot, amount=amount, target=target, target_end=target_end
            )
        else:
            body = _TEMPLATE_T_BODY[motion]
        base = f"{normalized} {body} {_STUDIO_SUFFIX}"

    cue_text = interaction.cue() if (interaction is not None and interaction.send_timing) else ""
    if cue_text:
        if cue_text in base:
            final = base
        else:
            final = f"{base}\n{cue_text}"
    else:
        final = base

    if len(final) > max_chars:
        raise ValueError(
            f"Compiled wire prompt length ({len(final)} chars) exceeds maximum {max_chars} chars"
        )
    return final


def has_duplicate_cue(prompt: str, interaction: InteractionPolicy | None) -> bool:
    """Return True if an active interaction timing cue appears more than once in prompt."""
    if interaction is None or not interaction.send_timing:
        return False
    cue_text = interaction.cue()
    return bool(cue_text) and prompt.count(cue_text) > 1


# ---------------------------------------------------------------------------
# Frozen Native Neutral Studio Plate & Palette-Collision Avoidance
# ---------------------------------------------------------------------------


def _visible_colors(image: Image.Image) -> set[RGB]:
    rgba = image.convert("RGBA")
    colors = rgba.getcolors(rgba.width * rgba.height)
    if colors is None:
        arr = np.asarray(rgba, dtype=np.uint8)
        vis = arr[arr[:, :, 3] > 0, :3]
        if len(vis) == 0:
            return set()
        uniq = np.unique(vis, axis=0)
        return {(int(r), int(g), int(b)) for r, g, b in uniq}
    return {px[:3] for _, px in colors if px[3] > 0}


def _palette_gap_linf(rgb: RGB, palette: Collection[RGB]) -> int:
    if not palette:
        return 255
    return min(max(abs(a - b) for a, b in zip(rgb, swatch)) for swatch in palette)


def _palette_gap_oklab(rgb: RGB, palette_labs: Sequence[tuple[float, float, float]]) -> float:
    if not palette_labs:
        return 1.0
    lab = oklab(rgb)
    return min(math.dist(lab, other) for other in palette_labs)


def _triplet_separation(
    triplet: tuple[RGB, RGB, RGB],
    palette: Collection[RGB],
    palette_labs: Sequence[tuple[float, float, float]],
) -> tuple[int, float]:
    min_linf = min(_palette_gap_linf(c, palette) for c in triplet)
    min_ok = min(_palette_gap_oklab(c, palette_labs) for c in triplet)
    return min_linf, min_ok


def select_studio_palette(
    source_palette: Collection[RGB],
    *,
    allow_palette_fallback: bool = True,
    collision_gap_min: int = DEFAULT_COLLISION_GAP_MIN,
) -> StudioPalette:
    """Select default studio palette or deterministic collision-avoiding neutral fallback."""
    pal = tuple(sorted({(int(r), int(g), int(b)) for r, g, b in source_palette}))
    pal_labs = tuple(oklab(c) for c in pal)
    default_triplet = (DEFAULT_STUDIO_WALL, DEFAULT_STUDIO_FLOOR, DEFAULT_STUDIO_HORIZON)
    default_gap, _ = _triplet_separation(default_triplet, pal, pal_labs)
    if default_gap >= collision_gap_min or not allow_palette_fallback:
        return StudioPalette(
            wall=DEFAULT_STUDIO_WALL,
            floor=DEFAULT_STUDIO_FLOOR,
            horizon=DEFAULT_STUDIO_HORIZON,
            fallback_used=False,
            min_palette_gap_before=default_gap,
            min_palette_gap_after=default_gap,
        )

    best_score = (-1, -1.0)
    best_triplet = default_triplet
    # Search curated neutral studio triplets plus a deterministic neutral gray sweep.
    candidates: list[tuple[RGB, RGB, RGB]] = list(_NEUTRAL_FALLBACK_TRIPLETS)
    for base_v in range(56, 240, 12):
        w_v = min(250, base_v + 16)
        f_v = max(12, base_v - 14)
        h_v = max(4, base_v - 42)
        for dr, dg, db in ((0, 0, 0), (-4, 0, 6), (5, 1, -5), (-3, 4, -2)):
            cand = (
                (max(0, min(255, w_v + dr)), max(0, min(255, w_v + dg)), max(0, min(255, w_v + db))),
                (max(0, min(255, f_v + dr)), max(0, min(255, f_v + dg)), max(0, min(255, f_v + db))),
                (max(0, min(255, h_v + dr)), max(0, min(255, h_v + dg)), max(0, min(255, h_v + db))),
            )
            candidates.append(cand)

    for triplet in candidates:
        gap_linf, gap_ok = _triplet_separation(triplet, pal, pal_labs)
        score = (gap_linf, round(gap_ok, 6))
        if score > best_score:
            best_score = score
            best_triplet = triplet

    # If the entire neutral manifold is densely occupied, construct a safe shifted studio triad.
    if best_score[0] < collision_gap_min:
        for r in (20, 80, 140, 200, 245):
            for g in (20, 80, 140, 200, 245):
                for b in (20, 80, 140, 200, 245):
                    wall = (r, g, b)
                    floor = (max(0, r - 24), max(0, g - 20), max(0, b - 16))
                    horizon = (max(0, r - 52), max(0, g - 44), max(0, b - 36))
                    triplet = (wall, floor, horizon)
                    gap_linf, gap_ok = _triplet_separation(triplet, pal, pal_labs)
                    score = (gap_linf, round(gap_ok, 6))
                    if score > best_score:
                        best_score = score
                        best_triplet = triplet

    return StudioPalette(
        wall=best_triplet[0],
        floor=best_triplet[1],
        horizon=best_triplet[2],
        fallback_used=best_triplet != default_triplet,
        min_palette_gap_before=default_gap,
        min_palette_gap_after=best_score[0],
    )


def resolve_ground_y(anchors: Sequence[Image.Image], ground_y: int | None = None) -> int:
    """Resolve canonical exclusive ground_y (0 <= ground_y <= height) across all anchors."""
    if not anchors:
        raise ValueError("at least one anchor image is required")
    size = anchors[0].size
    if any(im.size != size for im in anchors):
        raise ValueError("all anchors must share the same native stage size")
    _, h = size
    if ground_y is not None:
        if type(ground_y) is not int or not 0 <= ground_y <= h:
            raise ValueError(f"ground_y ({ground_y!r}) must be an integer in 0..{h}")
        return ground_y
    bottoms = []
    for im in anchors:
        bbox = im.convert("RGBA").getchannel("A").getbbox()
        if bbox is None:
            raise ValueError("anchor image contains no visible pixels")
        bottoms.append(int(bbox[3]))
    return max(bottoms)


def render_studio_plate(size: tuple[int, int], ground_y: int, palette: StudioPalette) -> Image.Image:
    """Render a frozen native RGB studio plate for any rectangular stage and boundary ground_y."""
    w, h = size
    if type(w) is not int or type(h) is not int or w < 1 or h < 1:
        raise ValueError("studio plate dimensions must be positive integers")
    if type(ground_y) is not int or not 0 <= ground_y <= h:
        raise ValueError(f"ground_y must satisfy 0 <= ground_y <= {h}")
    arr = np.empty((h, w, 3), dtype=np.uint8)
    if ground_y > 0:
        arr[: min(ground_y, h), :, :] = palette.wall
    if 0 <= ground_y < h:
        arr[ground_y, :, :] = palette.horizon
    if ground_y + 1 < h:
        arr[ground_y + 1 :, :, :] = palette.floor
    return Image.fromarray(arr, mode="RGB")


def _png_bytes(image: Image.Image) -> bytes:
    buf = BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def compose_anchor_on_plate(anchor: Image.Image, native_plate: Image.Image, *, scale: int) -> Image.Image:
    """Composite a native RGBA anchor onto a copy of the single frozen native plate and nearest-upscale."""
    if anchor.size != native_plate.size:
        raise ValueError("anchor size differs from the frozen native plate")
    if type(scale) is not int or scale < 1:
        raise ValueError("scale must be a positive integer")
    rgba = anchor.convert("RGBA")
    canvas = native_plate.convert("RGB").copy()
    canvas.paste(rgba.convert("RGB"), mask=rgba.getchannel("A"))
    if scale == 1:
        return canvas
    return canvas.resize((canvas.width * scale, canvas.height * scale), Image.Resampling.NEAREST)


def build_studio_plate_contract(
    anchors: Sequence[Image.Image],
    *,
    ground_y: int | None = None,
    min_short_side: int = 512,
    key_tolerance: int = 40,
    allow_palette_fallback: bool = True,
    drift_bound: int = 24,
    horizon_shift_px: int = 2,
    min_confidence: float = 0.50,
    max_pixels: int = 16_777_216,
) -> tuple[BackgroundPlateContract, Image.Image, bytes, tuple[RGB, ...]]:
    """Build one immutable BackgroundPlateContract and frozen native studio plate shared by all anchors."""
    if not anchors or any(im.size != anchors[0].size for im in anchors):
        raise ValueError("anchors must be nonempty and share the same native canvas")
    w, h = anchors[0].size
    if min(w, h) < 1:
        raise ValueError("empty native canvas")
    if type(min_short_side) is not int or min_short_side < 1:
        raise ValueError("min_short_side must be a positive integer")
    if type(key_tolerance) is not int or not 0 <= key_tolerance <= 255:
        raise ValueError("key_tolerance must be an integer in 0..255")

    scale = max(1, (min_short_side + min(w, h) - 1) // min(w, h))
    if w * h * scale * scale > max_pixels:
        raise ValueError("scaled studio anchor exceeds pixel budget")

    source_palette = tuple(sorted(set().union(*(_visible_colors(im) for im in anchors))))
    if not source_palette:
        raise ValueError("no visible colours in the supplied anchor images")

    resolved_ground = resolve_ground_y(anchors, ground_y)
    studio_pal = select_studio_palette(source_palette, allow_palette_fallback=allow_palette_fallback)
    native_plate = render_studio_plate((w, h), resolved_ground, studio_pal)
    plate_raw = _png_bytes(native_plate)
    plate_sha = hashlib.sha256(plate_raw).hexdigest()

    upload_size = (w * scale, h * scale)
    decode_transform = DecodeTransform(
        scale=scale,
        resample="nearest",
        upload_size=upload_size,
        decode_resize_mode="nearest",
    )

    # Region tolerances remain bounded by key_tolerance; foreground palette protection protects near-wall pixels.
    wall_gap = _palette_gap_linf(studio_pal.wall, source_palette)
    floor_gap = _palette_gap_linf(studio_pal.floor, source_palette)
    horizon_gap = _palette_gap_linf(studio_pal.horizon, source_palette)
    wall_tol = min(key_tolerance, max(8, wall_gap // 2)) if wall_gap > 0 else min(key_tolerance, 8)
    floor_tol = min(key_tolerance, max(8, floor_gap // 2)) if floor_gap > 0 else min(key_tolerance, 8)
    horizon_tol = min(max(key_tolerance, 36), max(12, horizon_gap // 2 + 8))

    keying = KeyingParameters(
        base_tolerance=key_tolerance,
        wall_tolerance=wall_tol,
        floor_tolerance=floor_tol,
        horizon_tolerance=horizon_tol,
        max_drift_rgb=drift_bound,
        horizon_shift_px=horizon_shift_px,
        min_confidence=min_confidence,
    )
    contract = BackgroundPlateContract(
        native_size=(w, h),
        upload_size=upload_size,
        ground_y=resolved_ground,
        palette=studio_pal,
        native_plate_sha256=plate_sha,
        decode_transform=decode_transform,
        keying=keying,
    )
    return contract, native_plate, plate_raw, source_palette


def verify_native_plate_bytes(contract: BackgroundPlateContract, plate_bytes: bytes) -> Image.Image:
    """Verify frozen native plate bytes against contract SHA-256, dimensions, and rendered pixels."""
    actual_sha = hashlib.sha256(plate_bytes).hexdigest()
    if actual_sha != contract.native_plate_sha256:
        raise ValueError("frozen studio plate SHA-256 differs from BackgroundPlateContract")
    with Image.open(BytesIO(plate_bytes)) as im:
        if im.format != "PNG" or im.mode != "RGB" or im.size != contract.native_size:
            raise ValueError("frozen studio plate image does not match contract dimensions or format")
        loaded = im.copy()
    expected = render_studio_plate(contract.native_size, contract.ground_y, contract.palette)
    if loaded.tobytes() != expected.tobytes():
        raise ValueError("frozen studio plate pixels do not match contract palette and ground_y")
    return loaded


# ---------------------------------------------------------------------------
# Shared Plate-Aware Keying, Bounded Per-Region Drift, Holes & Unmixing
# ---------------------------------------------------------------------------


def _exterior_mask_bool(candidate_bg: np.ndarray) -> np.ndarray:
    """4-connected exterior component of a boolean candidate-background mask."""
    return np.asarray(exterior_mask(Image.fromarray(candidate_bg.astype(np.uint8) * 255))) == 255


def _max_channel_delta(delta: np.ndarray) -> np.ndarray:
    return np.maximum(delta[..., 0], np.maximum(delta[..., 1], delta[..., 2]))


def _min_palette_l2(pts: np.ndarray, pal_f: np.ndarray) -> np.ndarray:
    """Exact nearest RGB distance, using bounded pixel-by-colour planes."""
    n = pts.shape[0]
    out = np.empty(n, dtype=np.float32)
    if n == 0:
        return out
    chunk = max(1, min(65536, 1_048_576 // max(1, len(pal_f))))
    for i in range(0, n, chunk):
        block = pts[i : i + chunk].astype(np.float32)
        d2 = (block[:, None, 0] - pal_f[None, :, 0]) ** 2
        for channel in (1, 2):
            d2 += (block[:, None, channel] - pal_f[None, :, channel]) ** 2
        out[i : i + chunk] = np.sqrt(np.min(d2, axis=1))
    return out


def _point_to_segment_distance(pts: np.ndarray, a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Euclidean distance from each RGB point (N, 3) to closed segment [a, b]."""
    ab = b - a
    denom = float(np.dot(ab, ab))
    if denom < 1e-6:
        return np.linalg.norm(pts - a[None, :], axis=1)
    t = np.clip(np.sum((pts - a[None, :]) * ab[None, :], axis=1) / denom, 0.0, 1.0)
    proj = a[None, :] + t[:, None] * ab[None, :]
    return np.linalg.norm(pts - proj, axis=1)


@dataclass(frozen=True)
class PlateKeyingResult:
    foreground_mask: Image.Image
    exterior_bg_mask: np.ndarray
    effective_plate_rgb: np.ndarray
    local_tolerance_map: np.ndarray
    confidence: float
    sufficient_confidence: bool
    status: Literal["separated", "drift_compensated", "horizon_displaced", "low_confidence", "excessive_drift"]
    wall_rgb: RGB
    floor_rgb: RGB
    horizon_rgb: RGB
    wall_drift_max: int
    floor_drift_max: int
    horizon_shift_px: int
    border_support: float
    diagnostics: dict[str, Any]


def _clamp_rgb_drift(observed: np.ndarray, expected: RGB, max_drift: int) -> tuple[RGB, int, int]:
    exp = np.array(expected, dtype=np.int16)
    obs = np.round(observed).astype(np.int16)
    diff = obs - exp
    raw_max = int(np.max(np.abs(diff)))
    clamped = np.clip(diff, -max_drift, max_drift)
    used = np.clip(exp + clamped, 0, 255)
    return (int(used[0]), int(used[1]), int(used[2])), raw_max, int(np.max(np.abs(clamped)))


def boundary_foreground_plate(
    frame: Image.Image,
    contract: BackgroundPlateContract,
    native_plate: Image.Image | None = None,
    *,
    foreground_palette: Collection[RGB] | np.ndarray | None = None,
) -> PlateKeyingResult:
    """Plate-aware 4-connected exterior keying with bounded per-region drift compensation,
    horizon displacement & anti-aliasing handling, foreground palette protection, and confidence scoring.
    """
    rgba = frame.convert("RGBA")
    arr = np.asarray(rgba, dtype=np.uint8)
    rgb = arr[:, :, :3]
    alpha = arr[:, :, 3]
    dh, dw = rgb.shape[:2]
    nw, nh = contract.native_size

    if native_plate is not None and native_plate.size != contract.native_size:
        raise ValueError("native_plate dimensions differ from BackgroundPlateContract")

    scale_y = dh / nh
    key_cfg = contract.keying
    pal = contract.palette

    # Expected horizon band in decoded coordinates
    has_horizon = 0 <= contract.ground_y < nh
    has_wall = contract.ground_y > 0
    has_floor = contract.ground_y + 1 < nh
    exp_h_start = int(math.floor(contract.ground_y * scale_y)) if has_horizon else dh
    exp_h_end = int(math.ceil((contract.ground_y + 1) * scale_y)) if has_horizon else dh
    exp_h_end = max(exp_h_start + (1 if has_horizon else 0), min(dh, exp_h_end))
    exp_h_center = 0.5 * (exp_h_start + exp_h_end - 1) if has_horizon else float(dh)

    max_shift_hd = (
        0 if key_cfg.horizon_shift_px == 0
        else max(1, int(math.ceil(key_cfg.horizon_shift_px * max(1.0, scale_y))))
    )
    aa_band_hd = (
        0 if key_cfg.horizon_aa_band_px == 0
        else max(1, int(math.ceil(key_cfg.horizon_aa_band_px * max(1.0, scale_y * 0.5))))
    )

    # Sample left and right border strips to estimate bounded per-region drift & horizon position
    border_w = max(1, min(4, dw // 16))
    left_strip = rgb[:, :border_w, :].astype(np.int16)
    right_strip = rgb[:, dw - border_w :, :].astype(np.int16)
    edges = np.concatenate((left_strip, right_strip), axis=1)  # (dh, 2*border_w, 3)
    row_spread = np.ptp(edges, axis=1).max(axis=1)
    row_alpha_ok = (alpha[:, :border_w].min(axis=1) > 0) & (alpha[:, dw - border_w :].min(axis=1) > 0)
    clean_rows = (row_spread <= 28) & row_alpha_ok
    row_med = np.median(edges, axis=1)  # (dh, 3)

    # 1. Wall drift estimation
    wall_raw_drift = 0
    wall_used_drift = 0
    wall_rgb = pal.wall
    wall_sample_count = 0
    if has_wall:
        wall_end_safe = max(1, exp_h_start - max_shift_hd - aa_band_hd)
        w_rows = np.zeros(dh, dtype=bool)
        w_rows[:wall_end_safe] = True
        w_clean = clean_rows & w_rows
        wall_sample_count = int(np.sum(w_clean))
        if wall_sample_count > 0:
            obs_wall = np.median(row_med[w_clean], axis=0)
            wall_rgb, wall_raw_drift, wall_used_drift = _clamp_rgb_drift(
                obs_wall, pal.wall, key_cfg.max_drift_rgb
            )

    # 2. Floor drift estimation
    floor_raw_drift = 0
    floor_used_drift = 0
    floor_rgb = pal.floor
    floor_sample_count = 0
    if has_floor:
        floor_start_safe = min(dh - 1, exp_h_end + max_shift_hd + aa_band_hd)
        f_rows = np.zeros(dh, dtype=bool)
        f_rows[floor_start_safe:] = True
        f_clean = clean_rows & f_rows
        floor_sample_count = int(np.sum(f_clean))
        if floor_sample_count > 0:
            obs_floor = np.median(row_med[f_clean], axis=0)
            floor_rgb, floor_raw_drift, floor_used_drift = _clamp_rgb_drift(
                obs_floor, pal.floor, key_cfg.max_drift_rgb
            )

    # 3. Horizon displacement detection
    horizon_rgb = pal.horizon
    horizon_shift_px = 0
    horizon_excessive_shift = False
    obs_h_start, obs_h_end = exp_h_start, exp_h_end
    if has_horizon and has_wall and has_floor:
        exp_h_arr = np.array(pal.horizon, dtype=np.float32)
        obs_w_arr = np.array(wall_rgb, dtype=np.float32)
        obs_f_arr = np.array(floor_rgb, dtype=np.float32)
        # Search clean border rows across the full stage height so large horizon displacements are detected
        candidates = np.flatnonzero(clean_rows[1:-1]) + 1
        medians = row_med.astype(np.float32)
        # The codec may blur away the horizon. Preserve the float64
        # transition score and all ties within one level of the best row.
        d_hor = np.linalg.norm(medians[candidates] - exp_h_arr, axis=1)
        d_above = np.linalg.norm(medians[candidates - 1] - obs_w_arr, axis=1).astype(np.float64)
        d_below = np.linalg.norm(medians[candidates + 1] - obs_f_arr, axis=1).astype(np.float64)
        scores = np.minimum(d_hor, 0.5 * (d_above + d_below) + 6.0)
        best_score = scores.min(initial=np.inf)
        if best_score <= max(36.0, float(key_cfg.horizon_tolerance) * 1.3):
            near_best = candidates[scores <= best_score + 1.0]
            best_center = float(np.median(near_best))
            best_y = int(round(best_center))
            raw_shift = 0 if abs(best_center - exp_h_center) <= 0.5 else int(round(best_center - exp_h_center))
            if abs(raw_shift) > max_shift_hd:
                horizon_excessive_shift = True
                horizon_shift_px = raw_shift
                clamped_shift = max(-max_shift_hd, min(max_shift_hd, raw_shift))
            else:
                horizon_shift_px = raw_shift
                clamped_shift = raw_shift
            obs_h_start = max(0, min(dh - 1, exp_h_start + clamped_shift))
            obs_h_end = max(obs_h_start + 1, min(dh, exp_h_end + clamped_shift))
            if clean_rows[best_y] and abs(raw_shift) <= max_shift_hd:
                horizon_rgb, _, _ = _clamp_rgb_drift(row_med[best_y], pal.horizon, key_cfg.max_drift_rgb)

    # 4. Every row has one colour and tolerance. Keep one column per
    # frame and expose full-resolution read-only views to consumers.
    effective_plate = np.empty((dh, 1, 3), dtype=np.uint8)
    tol_map = np.empty((dh, 1), dtype=np.int16)
    if obs_h_start > 0:
        effective_plate[:obs_h_start, :, :] = wall_rgb
        tol_map[:obs_h_start, :] = key_cfg.wall_tolerance
    if has_horizon and obs_h_start < obs_h_end:
        effective_plate[obs_h_start:obs_h_end, :, :] = horizon_rgb
        tol_map[obs_h_start:obs_h_end, :] = key_cfg.horizon_tolerance
    if obs_h_end < dh:
        effective_plate[obs_h_end:, :, :] = floor_rgb
        tol_map[obs_h_end:, :] = key_cfg.floor_tolerance

    # 5. Pixel-wise distance to effective plate + horizon AA band
    diff_i16 = np.abs(np.subtract(rgb, effective_plate, dtype=np.int16))
    d_bg_linf = _max_channel_delta(diff_i16)
    d_bg_l2 = np.sqrt(np.einsum("ijk,ijk->ij", diff_i16, diff_i16, dtype=np.float32))
    bg_candidate = (d_bg_linf <= tol_map) | (alpha == 0)

    # Horizon anti-aliasing band: admit pixels lying cleanly along wall-horizon-floor transitions
    if has_horizon:
        band_lo = max(0, obs_h_start - aa_band_hd)
        band_hi = min(dh, obs_h_end + aa_band_hd)
        if band_hi > band_lo:
            band_pts = rgb[band_lo:band_hi, :, :].reshape(-1, 3).astype(np.float32)
            w_f = np.array(wall_rgb, dtype=np.float32)
            h_f = np.array(horizon_rgb, dtype=np.float32)
            f_f = np.array(floor_rgb, dtype=np.float32)
            seg_d = np.minimum(
                _point_to_segment_distance(band_pts, w_f, h_f),
                np.minimum(
                    _point_to_segment_distance(band_pts, h_f, f_f),
                    _point_to_segment_distance(band_pts, w_f, f_f),
                ),
            ).reshape(band_hi - band_lo, dw)
            aa_thresh = min(18.0, max(10.0, float(key_cfg.horizon_tolerance) * 0.45))
            aa_hit = seg_d <= aa_thresh
            bg_candidate[band_lo:band_hi, :] |= aa_hit
            # Record effective background distance in horizon band as min(d_bg_l2, seg_d)
            d_bg_l2[band_lo:band_hi, :] = np.minimum(d_bg_l2[band_lo:band_hi, :], seg_d)

    # 6. Foreground palette protection (protects near-wall/near-floor sprites like H01 at 6 levels)
    protected_px = 0
    if foreground_palette is not None:
        if isinstance(foreground_palette, np.ndarray):
            pal_arr = foreground_palette.astype(np.float32)
        else:
            pal_list = sorted({(int(r), int(g), int(b)) for r, g, b in foreground_palette})
            pal_arr = np.array(pal_list, dtype=np.float32) if pal_list else np.empty((0, 3), dtype=np.float32)
        if len(pal_arr) > 0:
            # A protected swatch must be closer than the plate. By the
            # triangle inequality its distance from the plate is at most
            # twice the pixel's L2 drift, hence less than 4 times its L∞ drift.
            plate_colors = np.asarray([wall_rgb, horizon_rgb, floor_rgb], dtype=np.float32)
            gap = _min_palette_l2(plate_colors, pal_arr).min()
            check_mask = bg_candidate & (alpha > 0) & (d_bg_l2 >= 3.0) & (4 * d_bg_linf >= gap)
            ys, xs = np.nonzero(check_mask)
            if len(ys) > 0:
                pts = rgb[ys, xs]
                d_fg = _min_palette_l2(pts, pal_arr)
                d_bg = d_bg_l2[ys, xs]
                # Protect pixel if it clearly matches a known foreground swatch better than the local plate.
                # Require d_bg >= 3.0 so an exact background pixel with a distant/near swatch is not flipped,
                # while a sprite pixel 6 levels from the wall (d_fg ~ 0..3, d_bg ~ 10.4) is strictly protected.
                protect = (
                    (d_fg <= key_cfg.fg_protect_radius)
                    & (d_fg < d_bg * key_cfg.fg_protect_ratio)
                )
                if np.any(protect):
                    bg_candidate[ys[protect], xs[protect]] = False
                    protected_px = int(np.sum(protect))

    # 7. 4-connected exterior flood fill
    exterior_bg = _exterior_mask_bool(bg_candidate)
    fg_mask_bool = ~exterior_bg

    # 8. Confidence & status assessment (incl. foreground-survival & unresolved palette collision guard, CR-M3)
    perim = np.zeros((dh, dw), dtype=bool)
    perim[0, :] = True
    perim[-1, :] = True
    perim[:, 0] = True
    perim[:, -1] = True
    border_support = float(np.sum(exterior_bg & perim) / max(1, int(np.sum(perim))))

    fg_pixel_count = int(np.sum(fg_mask_bool))
    unresolved_palette_collision = (
        pal.min_palette_gap_after is not None and pal.min_palette_gap_after < 3
    )

    max_raw_drift = max(wall_raw_drift, floor_raw_drift)
    excessive_drift = max_raw_drift > key_cfg.max_drift_rgb
    global_excessive_drift = (
        wall_raw_drift > key_cfg.max_drift_rgb and floor_raw_drift > key_cfg.max_drift_rgb
    )
    drift_penalty = 0.0
    if excessive_drift:
        drift_penalty = min(0.65, (max_raw_drift - key_cfg.max_drift_rgb) / 48.0)
    horizon_penalty = 0.45 if (horizon_excessive_shift and not global_excessive_drift) else 0.0
    if fg_pixel_count == 0:
        # Complete foreground loss MUST NEVER be certified as confident separation (CR-M3).
        confidence = 0.0
        status: Literal["separated", "drift_compensated", "horizon_displaced", "low_confidence", "excessive_drift"] = "low_confidence"
    else:
        collision_penalty = 0.35 if unresolved_palette_collision else 0.0
        confidence = max(0.0, min(1.0, border_support - drift_penalty - horizon_penalty - collision_penalty))
        if global_excessive_drift and (confidence < key_cfg.min_confidence or max_raw_drift > key_cfg.max_drift_rgb + 12):
            status = "excessive_drift"
        elif horizon_excessive_shift:
            status = "horizon_displaced"
        elif excessive_drift and (confidence < key_cfg.min_confidence or max_raw_drift > key_cfg.max_drift_rgb + 12):
            status = "excessive_drift"
        elif confidence < key_cfg.min_confidence or unresolved_palette_collision:
            status = "low_confidence"
        elif max(wall_used_drift, floor_used_drift) > 0 or horizon_shift_px != 0:
            status = "drift_compensated"
        else:
            status = "separated"

    sufficient = (
        fg_pixel_count > 0
        and not unresolved_palette_collision
        and (confidence >= key_cfg.min_confidence)
        and (status in ("separated", "drift_compensated"))
    )
    fg_img = Image.fromarray(fg_mask_bool.astype(np.uint8) * 255, mode="L")

    diagnostics = {
        "wall_rgb_expected": list(pal.wall),
        "wall_rgb_used": list(wall_rgb),
        "floor_rgb_expected": list(pal.floor),
        "floor_rgb_used": list(floor_rgb),
        "horizon_rgb_expected": list(pal.horizon),
        "horizon_rgb_used": list(horizon_rgb),
        "wall_raw_drift_max": int(wall_raw_drift),
        "floor_raw_drift_max": int(floor_raw_drift),
        "wall_used_drift_max": int(wall_used_drift),
        "floor_used_drift_max": int(floor_used_drift),
        "horizon_shift_px": int(horizon_shift_px),
        "horizon_excessive_shift": bool(horizon_excessive_shift),
        "border_support": round(border_support, 6),
        "confidence": round(confidence, 6),
        "sufficient_confidence": bool(sufficient),
        "status": status,
        "fg_protected_px": int(protected_px),
        "wall_border_rows": int(wall_sample_count),
        "floor_border_rows": int(floor_sample_count),
    }
    return PlateKeyingResult(
        foreground_mask=fg_img,
        exterior_bg_mask=exterior_bg,
        effective_plate_rgb=np.broadcast_to(effective_plate, (dh, dw, 3)),
        local_tolerance_map=np.broadcast_to(tol_map, (dh, dw)),
        confidence=confidence,
        sufficient_confidence=sufficient,
        status=status,
        wall_rgb=wall_rgb,
        floor_rgb=floor_rgb,
        horizon_rgb=horizon_rgb,
        wall_drift_max=wall_raw_drift,
        floor_drift_max=floor_raw_drift,
        horizon_shift_px=horizon_shift_px,
        border_support=border_support,
        diagnostics=diagnostics,
    )


def find_conserved_plate_holes(
    hd_rgb: np.ndarray,
    exterior_bg: np.ndarray,
    effective_plate_rgb: np.ndarray,
    local_tol_map: np.ndarray,
    c_guard_arr: np.ndarray,
    *,
    guard_margin: float = 36.0,
    bg_margin: float = 18.0,
) -> np.ndarray:
    """Return conservative enclosed interior background holes relative to the per-pixel plate."""
    h, w, _ = hd_rgb.shape
    diff = np.abs(np.subtract(hd_rgb, effective_plate_rgb, dtype=np.int16))
    close_bg = _max_channel_delta(diff) <= local_tol_map
    cand = close_bg & (~exterior_bg)
    if not np.any(cand):
        return np.zeros((h, w), dtype=bool)
    ys, xs = np.nonzero(cand)
    pts = hd_rgb[ys, xs]
    bg_pts = effective_plate_rgb[ys, xs].astype(np.float32)
    d_bg = np.sqrt(np.sum((pts.astype(np.float32) - bg_pts) ** 2, axis=1))
    d_fg = _min_palette_l2(pts, c_guard_arr.astype(np.float32))
    safe_hole = d_fg >= np.maximum(guard_margin, d_bg + bg_margin)
    holes = np.zeros((h, w), dtype=bool)
    holes[ys[safe_hole], xs[safe_hole]] = True
    return holes


def narrow_band_unmix_plate(
    frame_rgb: np.ndarray,
    fg_mask: np.ndarray,
    effective_plate_rgb: np.ndarray,
    c_guard_arr: np.ndarray,
    *,
    band_px: int = 2,
    alpha_delete_thresh: float = 0.25,
    max_perp_err: float = 28.0,
) -> tuple[np.ndarray, np.ndarray, dict[str, int]]:
    """Plate-aware narrow-band linear alpha unmixing using per-pixel studio plate RGB."""
    bg_img = Image.fromarray((~fg_mask).astype(np.uint8) * 255)
    dilated_bg = np.asarray(bg_img.filter(ImageFilter.MaxFilter(2 * band_px + 1))) > 127
    rim = fg_mask & dilated_bg
    pure_fg = fg_mask & ~rim
    out_rgb, out_fg = frame_rgb.copy(), fg_mask.copy()
    pal_f = c_guard_arr.astype(np.float32)
    ys, xs = np.nonzero(rim)
    rim_px = len(ys)
    needs_unmix = _min_palette_l2(frame_rgb[ys, xs], pal_f) > 18.0
    ys, xs = ys[needs_unmix], xs[needs_unmix]

    punched = despilled = 0
    # Scale the batch to the palette, keeping at least one complete fit.
    batch = max(1, 131072 // (len(pal_f) + 25))
    for start in range(0, len(ys), batch):
        y, x = ys[start:start + batch], xs[start:start + batch]
        obs = frame_rgb[y, x].astype(np.float32)
        bg = effective_plate_rgb[y, x].astype(np.float32)
        local, clean = _local_witnesses(frame_rgb, pure_fg, y, x, bg, pal_f)
        # Sorted local witnesses win ties. More than 12 clean local colours
        # exclude the palette entirely, as in the single-pixel fit.
        use_palette = clean.sum(axis=1) <= 12
        valid = np.concatenate((clean, np.broadcast_to(use_palette[:, None], (len(y), len(pal_f)))), axis=1)
        candidates = np.concatenate((local, np.broadcast_to(pal_f, (len(y), *pal_f.shape))), axis=1)
        v = candidates - bg[:, None]
        norm2 = np.sum(v * v, axis=2)
        valid &= norm2 > 100.0
        u = obs - bg
        alpha = np.sum(v * u[:, None], axis=2) / np.where(valid, norm2, 1.0)
        np.clip(alpha, 0.0, 1.0, out=alpha)
        recon = bg[:, None] + alpha[..., None] * v
        err = np.sqrt(np.sum((obs[:, None] - recon) ** 2, axis=2))
        err[~valid] = np.inf
        idx = np.arange(len(y)), err.argmin(axis=1)
        # The original decisions compare the float32 fit as Python floats.
        fit = valid[idx] & (err[idx].astype(np.float64) <= max_perp_err)
        best_alpha = alpha[idx].astype(np.float64)
        remove = fit & (best_alpha < alpha_delete_thresh)
        restore = fit & ~remove & (best_alpha < 0.96)
        out_fg[y[remove], x[remove]] = False
        best_rgb = candidates[idx]
        out_rgb[y[restore], x[restore]] = np.clip(np.round(best_rgb[restore]), 0, 255).astype(np.uint8)
        punched += int(remove.sum())
        despilled += int(restore.sum())

    return out_rgb, out_fg, dict(rim_px=rim_px, punched=punched, despilled=despilled,
                                 skipped=rim_px - punched - despilled)


def _local_witnesses(frame_rgb, pure_fg, y, x, bg, palette):
    """Unique pure colours in each clipped 5x5 window, in RGB order."""
    offsets = np.arange(-2, 3)
    yy = np.clip(y[:, None, None] + offsets[:, None], 0, frame_rgb.shape[0] - 1)
    xx = np.clip(x[:, None, None] + offsets, 0, frame_rgb.shape[1] - 1)
    local = frame_rgb[yy, xx].reshape(len(y), 25, 3)
    pure = pure_fg[yy, xx].reshape(len(y), 25)
    # Sort pure samples first within each colour. Repeated edge coordinates
    # from clipping disappear along with any other duplicate witnesses.
    order = np.lexsort((~pure, local[..., 2], local[..., 1], local[..., 0]), axis=1)
    local = np.take_along_axis(local, order[..., None], axis=1).astype(np.float32)
    clean = np.take_along_axis(pure, order, axis=1)
    clean[:, 1:] &= np.any(local[:, 1:] != local[:, :-1], axis=2)
    rows, cols = np.nonzero(clean)
    points = local[rows, cols]
    d_pal = _min_palette_l2(points, palette)
    d_bg = np.sqrt(np.sum((points - bg[rows]) ** 2, axis=1))
    clean[rows, cols] = (d_pal <= 48.0) | (d_pal < d_bg)
    return local, clean


def despill_edge_plate(
    frame: Image.Image,
    mask: Image.Image,
    effective_plate_rgb: np.ndarray,
    palette: set[RGB],
    strength: float,
) -> Image.Image:
    """Plate-aware rim despill: undo witnessed mixture toward per-pixel studio plate on exterior rim."""
    owned = ImageChops.multiply(frame.getchannel("A"), mask).point([0] * 128 + [255] * 128)
    outside = exterior_mask(ImageOps.invert(owned))
    rim = ImageChops.darker(owned, outside.filter(ImageFilter.MaxFilter(3)))
    inside_px = ImageChops.subtract(owned, rim).load()
    source = frame.load()
    corrected = frame.copy()
    dest = corrected.load()
    w, h = frame.size
    edge = rim.tobytes()
    at = edge.find(b"\xff")
    while at >= 0:
        x, y = at % w, at // w
        at = edge.find(b"\xff", at + 1)
        rgb = source[x, y][:3]
        if rgb in palette:
            continue
        background = (
            int(effective_plate_rgb[y, x, 0]),
            int(effective_plate_rgb[y, x, 1]),
            int(effective_plate_rgb[y, x, 2]),
        )
        best = None
        for yy in range(max(0, y - 1), min(h, y + 2)):
            for xx in range(max(0, x - 1), min(w, x + 2)):
                if not inside_px[xx, yy]:
                    continue
                witness = source[xx, yy][:3]
                line = tuple(b - f for b, f in zip(background, witness))
                shift = tuple(c - f for c, f in zip(rgb, witness))
                length = sum(v * v for v in line)
                dot = sum(v * d for v, d in zip(line, shift))
                if not 0 < dot < length:
                    continue
                fraction = dot / length
                error = sum((d - fraction * v) ** 2 for d, v in zip(shift, line))
                if error > 0.0625 * sum(d * d for d in shift):
                    continue
                candidate = (error, fraction, line)
                if best is None or candidate < best:
                    best = candidate
        if best is not None:
            _, fraction, line = best
            value = tuple(max(0, min(255, round(c - strength * fraction * v))) for c, v in zip(rgb, line))
            dest[x, y] = (*value, source[x, y][3])
    return corrected
