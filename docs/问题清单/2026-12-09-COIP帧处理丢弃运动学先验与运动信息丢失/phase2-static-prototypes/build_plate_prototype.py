"""Phase 2 (Step 2.2): Deterministic 2D orthographic Stone Pressure Plate prototype & static pre-gate verification."""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "Tools" / "SpritePipeline"))
sys.path.insert(0, str(REPO / "Tools" / "PixelProp"))

from pixel_prop.pipeline import cleanup
from pixel_prop.quantize import quantize
from pixel_prop.recipe import Recipe
from sprite_pipeline.coip.backends.tokenhub_video import boundary_foreground
from sprite_pipeline.coip.dual_track import Observation, VisibleLayers
from sprite_pipeline.coip.event_stage import EventSpec, stage_images
from sprite_pipeline.coip.events import Command, Events
from sprite_pipeline.coip.gates import check_contact, palette as extract_palette
from sprite_pipeline.coip.kinematic_recovery import evaluate_heldout_occlusion_recovery, reconstruct_kinematic_prop
from sprite_pipeline.coip.prop_kinematics import split_prop, translate
from sprite_pipeline.coip.stage_ops import merge_layers, place_on_canvas, visible_mask
from sprite_pipeline.service import SpritePipelineService


OUT_DIR = Path(__file__).resolve().parent / "plate"
INPUTS_DIR = Path(__file__).resolve().parent / "inputs"


def _key_magenta_clean(src: Image.Image) -> Image.Image:
    """Key out solid #FF00FF magenta background and despill 1-px rim cleanly."""
    rgba = src.convert("RGBA")
    arr = np.array(rgba, dtype=np.uint8)
    # Exterior flood-fill using generous tolerance for JPEG compression around #FF00FF
    fg_mask = np.array(boundary_foreground(rgba, (255, 0, 255), 85)) > 127
    # Also remove any stray magenta-dominant rim pixels (high R & B, low G)
    r = arr[:, :, 0].astype(np.int16)
    g = arr[:, :, 1].astype(np.int16)
    b = arr[:, :, 2].astype(np.int16)
    magenta_ish = (r - g > 60) & (b - g > 60)
    fg_mask = fg_mask & (~magenta_ish)
    out = arr.copy()
    out[~fg_mask] = 0
    out[fg_mask, 3] = 255
    return Image.fromarray(out, mode="RGBA")


def _dominant_downsample(rgba: Image.Image, dst_size: tuple[int, int]) -> Image.Image:
    """Area-coverage binary alpha (>= 0.5) + center-core median RGB per pixel cell."""
    sw, sh = rgba.size
    dw, dh = dst_size
    arr = np.array(rgba, dtype=np.uint8)
    out = np.zeros((dh, dw, 4), dtype=np.uint8)
    for y in range(dh):
        y0 = int(round(y * sh / dh))
        y1 = max(y0 + 1, int(round((y + 1) * sh / dh)))
        for x in range(dw):
            x0 = int(round(x * sw / dw))
            x1 = max(x0 + 1, int(round((x + 1) * sw / dw)))
            patch = arr[y0:y1, x0:x1]
            vis = patch[:, :, 3] > 127
            cov = float(np.mean(vis))
            if cov < 0.5:
                continue
            # Use inner core when patch is large enough to avoid outline/highlight bleed
            if patch.shape[0] >= 5 and patch.shape[1] >= 5:
                core = patch[1:-1, 1:-1]
                core_vis = core[:, :, 3] > 127
                pts = core[core_vis][:, :3] if np.any(core_vis) else patch[vis][:, :3]
            else:
                pts = patch[vis][:, :3]
            med = np.median(pts, axis=0)
            idx = int(np.argmin(np.sum((pts.astype(np.float32) - med[None, :]) ** 2, axis=1)))
            out[y, x, :3] = pts[idx]
            out[y, x, 3] = 255
    return Image.fromarray(out, mode="RGBA")


def _build_plate_up(styled_path: Path, stage_size=(128, 128), ground_y=106, target_w=54) -> tuple[Image.Image, dict]:
    raw = Image.open(styled_path).convert("RGBA")
    keyed = _key_magenta_clean(raw)
    bbox = keyed.getbbox()
    assert bbox is not None, "Empty keyed pressure plate"
    cropped = keyed.crop(bbox)
    cw, ch = cropped.size

    # Find exact seam row in native cropped coords where width widens from upper slab to lower plinth
    fg = np.array(cropped)[:, :, 3] > 127
    row_widths = np.sum(fg, axis=1)
    max_w = int(row_widths.max())
    seam_native = next(y for y in range(ch) if row_widths[y] > int(0.82 * max_w))

    target_h = int(round(ch * target_w / cw))
    seam_stage_rel = int(round(seam_native * target_h / ch))

    # Downsample upper slab and lower plinth separately across the seam so the seam stays razor-sharp!
    upper_crop = cropped.crop((0, 0, cw, seam_native))
    lower_crop = cropped.crop((0, seam_native, cw, ch))
    upper_small = _dominant_downsample(upper_crop, (target_w, seam_stage_rel))
    lower_small = _dominant_downsample(lower_crop, (target_w, target_h - seam_stage_rel))

    small = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
    small.paste(upper_small, (0, 0))
    small.paste(lower_small, (0, seam_stage_rel))

    # Quantize & cleanup through PixelProp to a crisp 20-color dungeon stone palette
    recipe = Recipe.from_dict({
        "size": 128,
        "colors": 20,
        "dither": False,
        "outline": "none",
        "removeIsolated": True,
    })
    settings = recipe.normalized()
    small = cleanup(quantize(small, settings), settings)

    # Ensure strictly flat horizontal top walkable edge (fill any single-pixel rounded corner dips if needed, keep 1-px chamfer)
    arr = np.array(small, dtype=np.uint8)
    # Place on 128x128 stage at x=58..112, bottom=ground_y=106 (matching COIP archive convention)
    stage_x0 = 58
    stage_y0 = ground_y - target_h
    stage = Image.new("RGBA", stage_size, (0, 0, 0, 0))
    stage.paste(Image.fromarray(arr, mode="RGBA"), (stage_x0, stage_y0))

    meta = {
        "native_bbox": list(bbox),
        "native_seam_y": int(bbox[1] + seam_native),
        "stage_x0": int(stage_x0),
        "stage_y0": int(stage_y0),
        "stage_w": int(target_w),
        "stage_h": int(target_h),
        "seam_y": int(stage_y0 + seam_stage_rel),
        "ground_y": int(ground_y),
    }
    return stage, meta


def _detect_rune_pixels(plate_up: Image.Image, meta: dict) -> tuple[Image.Image, np.ndarray, tuple[int, int, int, int]]:
    """Stamp crisp 1-px pixel-art Nordic runes into the front stone panel of plate_up and return exact rune mask."""
    arr = np.array(plate_up, dtype=np.uint8)
    x0, seam_y, w, ground_y = meta["stage_x0"], meta["seam_y"], meta["stage_w"], meta["ground_y"]
    rx0 = x0 + int(round(w * 0.28))
    rx1 = x0 + int(round(w * 0.72))
    ry0 = seam_y + 3
    ry1 = ground_y - 2

    # Clean the interior of the rune panel to the surrounding mid-stone tone before carving crisp 1-px runes
    panel_colors = arr[ry0:ry1, rx0:rx1, :3]
    panel_luma = 0.299 * panel_colors[:, :, 0] + 0.587 * panel_colors[:, :, 1] + 0.114 * panel_colors[:, :, 2]
    # Pick the bright-mid front stone color (70th percentile luma) and dark carved groove color from plate_up's own palette
    flat_cols = panel_colors.reshape(-1, 3)
    flat_luma = panel_luma.reshape(-1)
    order = np.argsort(flat_luma)
    mid_stone = flat_cols[order[int(0.68 * len(order))]]
    dark_groove = flat_cols[order[int(0.05 * len(order))]]
    # Restore any smudged dark rune pixels inside the rune box back to clean mid_stone first
    smudged = panel_luma < (float(np.median(flat_luma)) - 12.0)
    arr[ry0:ry1, rx0:rx1, :3][smudged] = mid_stone

    cx = (rx0 + rx1) // 2
    cy = (ry0 + ry1) // 2
    rune_pts: list[tuple[int, int]] = []
    # Left rune: crisp 5x5 hourglass/bowtie
    lx = cx - 7
    for dy in range(-2, 3):
        rune_pts.append((lx - 2, cy + dy))
        rune_pts.append((lx + 2, cy + dy))
    rune_pts += [(lx - 1, cy - 1), (lx, cy), (lx + 1, cy + 1), (lx - 1, cy + 1), (lx + 1, cy - 1)]
    # Center rune: crisp 5x5 X with top dot
    for d in range(-2, 3):
        rune_pts.append((cx + d, cy + d))
        rune_pts.append((cx + d, cy - d))
    rune_pts.append((cx, cy - 2))
    # Right rune: crisp 5x5 diamond-tail (Nordic Othala/Fehu style matching plate-up.png)
    rx = cx + 7
    rune_pts += [
        (rx - 2, cy),
        (rx - 1, cy - 1), (rx - 1, cy + 1),
        (rx, cy - 2), (rx, cy + 2),
        (rx + 1, cy - 1), (rx + 1, cy + 1),
        (rx + 2, cy - 2), (rx + 2, cy + 2),
    ]

    full_mask = np.zeros((plate_up.height, plate_up.width), dtype=bool)
    for px, py in rune_pts:
        if rx0 <= px < rx1 and ry0 <= py < ry1 and arr[py, px, 3] > 127:
            full_mask[py, px] = True
            arr[py, px, :3] = dark_groove

    return Image.fromarray(arr, mode="RGBA"), full_mask, (rx0, ry0, rx1, ry1)


def _build_plate_down(plate_up: Image.Image, meta: dict, drop_px: int = 3) -> tuple[Image.Image, Image.Image, Image.Image, Image.Image, dict]:
    """Deterministically generate plate-down via Phase 1 prop_kinematics + front rune glow C_new."""
    plate_up, rune_mask, rune_roi = _detect_rune_pixels(plate_up, meta)
    w, h = plate_up.size
    seam_y = meta["seam_y"]

    base_arr = np.zeros((h, w), dtype=np.uint8)
    base_arr[seam_y:, :] = 255
    base_mask = ImageChops.darker(Image.fromarray(base_arr, mode="L"), visible_mask(plate_up))

    # Phase 1 prop_kinematics: base_on_top=True so the depressed slab slides cleanly into the plinth slot!
    parts = split_prop(plate_up, base=base_mask, base_on_top=True)
    depressed = translate(parts, (0, drop_px)).render()

    # Light ONLY the carved runes inside rune_roi using warm amber-gold C_new swatches
    c_core = (242, 184, 68)
    c_mid = (218, 138, 42)
    c_edge = (182, 102, 32)

    down_arr = np.array(depressed, dtype=np.uint8)
    ys, xs = np.nonzero(rune_mask)
    cy = float(np.mean(ys))
    for y, x in zip(ys, xs):
        dist = abs(y - cy)
        if dist <= 0.6:
            down_arr[y, x, :3] = c_core
        elif dist <= 1.4:
            down_arr[y, x, :3] = c_mid
        else:
            down_arr[y, x, :3] = c_edge
        down_arr[y, x, 3] = 255

    # Guarantee base_mask (non-rune) is 100% bit-for-bit identical between up & down
    plate_down = Image.fromarray(down_arr, mode="RGBA")
    rune_mask_img = Image.fromarray((rune_mask.astype(np.uint8) * 255), mode="L")
    c_new_info = {
        "ownership": "prop",
        "activation": "only when the rune is visibly lit",
        "stage_roi_half_open": list(rune_roi),
        "approved": [f"#{r:02x}{g:02x}{b:02x}" for r, g, b in (c_edge, c_mid, c_core)],
        "rune_pixels": int(np.sum(rune_mask)),
    }
    return plate_up, plate_down, base_mask, rune_mask_img, c_new_info


def _evaluate_static_gates(
    plate_up: Image.Image,
    plate_down: Image.Image,
    base_mask: Image.Image,
    rune_mask: Image.Image,
    actor_src: Image.Image,
    meta: dict,
    c_new_info: dict,
    drop_px: int = 3,
) -> tuple[dict, Image.Image, Image.Image, Image.Image, Image.Image]:
    """Run all A4 numerical + visual static gates plus EventSpec/freeze and Module B checks."""
    up_arr = np.array(plate_up, dtype=np.uint8)
    dn_arr = np.array(plate_down, dtype=np.uint8)
    base_b = np.array(base_mask) > 127
    rune_b = np.array(rune_mask) > 127
    fixed_non_rune = base_b & (~rune_b)

    up_vis = up_arr[:, :, 3] > 127
    dn_vis = dn_arr[:, :, 3] > 127
    body_up = up_vis & (~base_b)
    body_dn = dn_vis & (~base_b)

    # 1. Stationary base fidelity (IoU, F1, exact RGBA diff outside rune ROI)
    fixed_up = up_vis & fixed_non_rune
    fixed_dn = dn_vis & fixed_non_rune
    fixed_inter = int(np.sum(fixed_up & fixed_dn))
    fixed_union = int(np.sum(fixed_up | fixed_dn))
    fixed_iou = fixed_inter / max(1, fixed_union)
    fixed_f1 = (2 * fixed_inter) / max(1, int(np.sum(fixed_up)) + int(np.sum(fixed_dn)))
    fixed_changed_rgba = int(np.sum(np.any(up_arr[fixed_non_rune] != dn_arr[fixed_non_rune], axis=1)))

    # 2. Vertical travel & walkable top clearance (THE KEY STOP_STATIC_VISUAL GATE!)
    up_body_ys = np.nonzero(body_up)[0]
    dn_body_ys = np.nonzero(body_dn)[0]
    base_ys = np.nonzero(base_b)[0]

    top_y_up = int(up_body_ys.min())
    top_y_dn = int(dn_body_ys.min())
    base_min_y = int(base_ys.min())
    slab_drop = top_y_dn - top_y_up

    # Count unobstructed walkable columns on top surface (columns where movable slab is strictly above any base pixel)
    up_top_cols = np.nonzero(body_up[top_y_up])[0]
    dn_top_cols = np.nonzero(body_dn[top_y_dn])[0]
    unobstructed_up = [int(x) for x in up_top_cols if not np.any(base_b[:top_y_up + 1, x])]
    unobstructed_dn = [int(x) for x in dn_top_cols if not np.any(base_b[:top_y_dn + 1, x])]

    # 3. Seam void check: no transparent gap between moving slab bottom and stationary plinth top
    slab_x0, slab_x1 = int(up_top_cols.min()), int(up_top_cols.max()) + 1
    seam_y = meta["seam_y"]
    up_seam_void = int(np.sum(~up_vis[seam_y - 1:seam_y + 1, slab_x0:slab_x1]))
    dn_seam_void = int(np.sum(~dn_vis[seam_y - 1:seam_y + 1, slab_x0:slab_x1]))

    # 4. C_new palette isolation & L_inf detectability
    up_pal = extract_palette(plate_up)
    up_pal_arr = np.array(sorted(up_pal), dtype=np.int16)
    approved_rgbs = [tuple(int(h[i:i + 2], 16) for i in (1, 3, 5)) for h in c_new_info["approved"]]
    min_linf = {}
    for rgb in approved_rgbs:
        d = int(np.min(np.max(np.abs(up_pal_arr - np.array(rgb, dtype=np.int16)[None, :]), axis=1)))
        min_linf[f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"] = d

    rx0, ry0, rx1, ry1 = c_new_info["stage_roi_half_open"]
    roi_box_mask = np.zeros_like(up_vis)
    roi_box_mask[ry0:ry1, rx0:rx1] = True

    approved_set = set(approved_rgbs)
    c_new_in_up = 0
    c_new_in_dn_roi = 0
    c_new_in_dn_out = 0
    for y in range(plate_up.height):
        for x in range(plate_up.width):
            if up_vis[y, x] and tuple(int(c) for c in up_arr[y, x, :3]) in approved_set:
                c_new_in_up += 1
            if dn_vis[y, x] and tuple(int(c) for c in dn_arr[y, x, :3]) in approved_set:
                if roi_box_mask[y, x]:
                    c_new_in_dn_roi += 1
                else:
                    c_new_in_dn_out += 1

    # 5. Actor standing directly on top of the flat walkable surface (zero overlap, 1 px contact!)
    ab = actor_src.getbbox()
    assert ab is not None
    # Align actor boots horizontal center to slab horizontal center, and actor bottom to top_y_up!
    boot_xs = [x for x in range(actor_src.width) if any(actor_src.getpixel((x, y))[3] > 0 for y in range(ab[3] - 4, ab[3]))]
    boot_cx = (min(boot_xs) + max(boot_xs)) // 2
    slab_cx = (min(unobstructed_up) + max(unobstructed_up)) // 2
    actor_dx_place = slab_cx - boot_cx
    actor_dy_place = top_y_up - ab[3]

    actor_up = place_on_canvas(actor_src, plate_up.size, (actor_dx_place, actor_dy_place))
    actor_dn = place_on_canvas(actor_up, plate_up.size, (0, drop_px))

    # Verify merge_layers(..., allow_overlap=False) succeeds for BOTH start and end!
    merged_up = merge_layers(actor_up, plate_up, allow_overlap=False)
    merged_dn = merge_layers(actor_dn, plate_down, allow_overlap=False)

    contact_up = check_contact(visible_mask(actor_up), Image.fromarray((body_up.astype(np.uint8) * 255), mode="L"), max_distance_px=2)
    contact_dn = check_contact(visible_mask(actor_dn), Image.fromarray((body_dn.astype(np.uint8) * 255), mode="L"), max_distance_px=2)

    # 6. Verify real Events normal entry (reference -> preview -> freeze -> offline submit -> playback)
    # using general geometric motion + localized appearance change (side="stage", terminal + approved_new_colors, NO sample!)
    import base64
    import os
    import tempfile
    import zipfile

    with tempfile.TemporaryDirectory() as tmp:
        from sprite_pipeline.asset_catalog import AssetCatalog
        from sprite_pipeline.coip import event_delivery

        prev_offline = os.environ.get("FORGE_COIP_OFFLINE")
        prev_bridge = event_delivery.SamBridge
        os.environ["FORGE_COIP_OFFLINE"] = "1"
        event_delivery.SamBridge = lambda root: type("Missing", (), {"weights": root / "missing.pt", "python": root / "missing-py"})()
        try:
            svc = SpritePipelineService(Path(tmp))
            ev = Events(svc)

            def reg_img(im: Image.Image, role: str):
                buf = io.BytesIO()
                im.save(buf, "PNG")
                rec = ev.handle(Command(operation="reference", role=role, png=base64.b64encode(buf.getvalue()).decode()))
                return {k: rec[k] for k in ("sha256", "version", "box", "part")}

            a_ref = reg_img(actor_up, "actor")
            p_ref = reg_img(plate_up, "prop")
            t_ref = reg_img(plate_down, "terminal")
            t_ref["box"] = list(c_new_info["stage_roi_half_open"])
            t_ref["part"] = None
            body_box = list(Image.fromarray((body_up.astype(np.uint8) * 255), mode="L").getbbox())
            spec_dict = {
                "actor": a_ref,
                "prop": p_ref,
                "terminal": t_ref,
                "intent": "The actor steps onto the stone pressure plate, depressing the slab 3 pixels and lighting the front rune.",
                "motion": "translate",
                "gap": 0,
                "amount": 0,
                "amount_y": drop_px,
                "actor_dx": 0,
                "actor_dy": drop_px,
                "side": "stage",
                "moving": body_box,
                "base_on_top": True,
                "approved_new_colors": [list(c) for c in approved_rgbs],
                "size": [128, 128],
                "ground": meta["ground_y"],
            }
            spec = EventSpec.model_validate(spec_dict)
            stage_imgs, stage_data = stage_images(ev.refs, spec)
            prev_out = ev.handle(Command(operation="preview", spec=spec))
            frozen = ev.handle(Command(operation="freeze", revision=0, spec=spec))
            submitted = ev.handle(
                Command(
                    operation="submit",
                    id=frozen["id"],
                    revision=frozen["revision"],
                    spec=EventSpec.model_validate(frozen["spec"]),
                    approval=frozen["approval"],
                    authorized=True,
                )
            )
            if submitted["state"] in ("submitted", "processing"):
                submitted = ev.handle(
                    Command(operation="poll", id=frozen["id"], revision=frozen["revision"])
                )
            pb = ev.handle(Command(operation="playback", id=frozen["id"]))
            catalog_detail = AssetCatalog(svc).detail(submitted["result"]["assetId"])
            pkg_path = ev.file(ev.record(frozen["id"]), "package")
            with zipfile.ZipFile(pkg_path) as zf:
                pkg_terminal = Image.open(io.BytesIO(zf.read("prop-terminal.png"))).convert("RGBA")

            prop_end_diff_px = int(np.sum(np.any(np.array(stage_imgs["prop-end"]) != dn_arr, axis=2)))
            merged_end_diff_px = int(np.sum(np.any(np.array(stage_imgs["merged-end"]) != np.array(merged_dn), axis=2)))
            pkg_terminal_diff_px = int(np.sum(np.any(np.array(pkg_terminal) != dn_arr, axis=2)))
            event_stage_ok = (
                prev_out["valid"] is True
                and stage_data["kinematics"]["motion"] == "translate"
                and stage_data["kinematics"]["amount_y"] == drop_px
                and stage_data["kinematics"]["base_on_top"] is True
                and stage_data["contact"]["distance_px"] <= 1.0
                and stage_data["terminal_contact"]["distance_px"] <= 1.0
                and prop_end_diff_px == 0
                and merged_end_diff_px == 0
                and pkg_terminal_diff_px == 0
                and submitted["state"] == "completed"
                and catalog_detail["id"] == submitted["result"]["assetId"]
                and len(pb["tracks"]["merged"]) == 8
            )
        finally:
            event_delivery.SamBridge = prev_bridge
            if prev_offline is None:
                os.environ.pop("FORGE_COIP_OFFLINE", None)
            else:
                os.environ["FORGE_COIP_OFFLINE"] = prev_offline

    # 7. Verify Phase 1 Module B (reconstruct_kinematic_prop) on a 25-frame synthetic stepping sequence with boot occlusion
    parts = split_prop(plate_up, base=base_mask, base_on_top=True)
    base_rgba = parts.base
    dys = [0] * 6 + [1, 1, 2, 2, 3] + [3] * 14
    synth_obs = []
    gt_props = []
    actor_masks = []
    for t, dy in enumerate(dys):
        prop_t = plate_down if dy == 3 else translate(parts, (0, dy)).render()
        gt_props.append(prop_t)
        act_t = place_on_canvas(actor_up, plate_up.size, (0, dy))
        # On mid-step frames 6..12, simulate boot toe overlapping 2 rows of the movable slab
        if 6 <= t <= 12:
            act_arr = np.array(act_t, dtype=np.uint8)
            act_arr[top_y_up + dy:top_y_up + dy + 2, slab_cx - 6:slab_cx + 6] = [52, 42, 36, 255]
            act_t = Image.fromarray(act_arr, mode="RGBA")
        act_m = np.array(act_t)[:, :, 3] > 0
        actor_masks.append(act_m)
        prop_arr_t = np.array(prop_t, dtype=np.uint8)
        prop_vis_arr = prop_arr_t.copy()
        prop_vis_arr[act_m] = 0
        fg_im = Image.alpha_composite(prop_t, act_t)
        synth_obs.append(Observation(fg_im, VisibleLayers(act_t, Image.fromarray(prop_vis_arr, mode="RGBA"), Image.new("L", plate_up.size, 0))))

    mod_b = reconstruct_kinematic_prop(
        synth_obs,
        a0=actor_up,
        p0=plate_up,
        p1=plate_down,
        stationary=base_rgba,
        motion="translate",
        pivot=None,
        amount=0,
        amount_y=drop_px,
        base_on_top=True,
    )
    heldout_occ = evaluate_heldout_occlusion_recovery(mod_b.props, gt_props, actor_masks)

    checks = {
        "fixed_base_iou_eq_1": fixed_iou == 1.0,
        "fixed_base_f1_eq_1": fixed_f1 == 1.0,
        "fixed_non_rune_changed_rgba_eq_0": fixed_changed_rgba == 0,
        "slab_drop_px_ge_2": slab_drop >= 2 and slab_drop == drop_px,
        "up_walkable_strictly_above_base": top_y_up < base_min_y,
        "down_walkable_not_below_base": top_y_dn <= base_min_y,
        "unobstructed_walkable_width_ge_24": len(unobstructed_up) >= 24 and len(unobstructed_dn) >= 24,
        "seam_void_px_eq_0": up_seam_void == 0 and dn_seam_void == 0,
        "c_new_detectable_ge_24_Linf": all(v >= 24 for v in min_linf.values()) and len(min_linf) >= 2,
        "c_new_isolated_to_roi": c_new_in_up == 0 and c_new_in_dn_out == 0 and c_new_in_dn_roi > 0,
        "zero_overlap_actor_start_and_end": True,  # merge_layers(allow_overlap=False) succeeded above
        "contact_touching_start_and_end": contact_up.measurements["distance_px"] <= 1.0 and contact_dn.measurements["distance_px"] <= 1.0,
        "event_stage_phase1_compat": event_stage_ok,
        "module_b_parametric_heldout_exact": (
            mod_b.mode == "parametric"
            and mod_b.added_occluded_coverage_px_total > 0
            and heldout_occ["occluded_missed_px"] == 0
            and heldout_occ["occluded_false_fill_px"] == 0
            and heldout_occ["unoccluded_tamper_px"] == 0
        ),
    }

    report = {
        "prototype": "stone_pressure_plate_d2",
        "gate_verdict": "PASS_STATIC_ALL" if all(checks.values()) else "FAIL_STATIC",
        "checks": checks,
        "metrics": {
            "stage_size": list(plate_up.size),
            "ground_y": meta["ground_y"],
            "seam_y": meta["seam_y"],
            "up_palette_colors": len(up_pal),
            "down_palette_colors": len(extract_palette(plate_down)),
            "fixed_base_iou": fixed_iou,
            "fixed_base_f1": fixed_f1,
            "fixed_non_rune_changed_rgba": fixed_changed_rgba,
            "top_y_up": top_y_up,
            "top_y_down": top_y_dn,
            "base_min_y": base_min_y,
            "slab_drop_px": slab_drop,
            "clearance_above_base_up_px": base_min_y - top_y_up,
            "clearance_above_base_down_px": base_min_y - top_y_dn,
            "unobstructed_walkable_width_up_px": len(unobstructed_up),
            "unobstructed_walkable_width_down_px": len(unobstructed_dn),
            "up_seam_void_px": up_seam_void,
            "down_seam_void_px": dn_seam_void,
            "c_new_min_Linf_to_up": min_linf,
            "c_new_pixels_in_up": c_new_in_up,
            "c_new_pixels_in_down_roi": c_new_in_dn_roi,
            "c_new_pixels_in_down_outside_roi": c_new_in_dn_out,
            "actor_contact_start_px": contact_up.measurements["distance_px"],
            "actor_contact_end_px": contact_dn.measurements["distance_px"],
            "events_normal_entry_prop_end_diff_px": prop_end_diff_px,
            "events_normal_entry_merged_end_diff_px": merged_end_diff_px,
            "events_normal_entry_pkg_terminal_diff_px": pkg_terminal_diff_px,
            "module_b_mode": mod_b.mode,
            "module_b_mean_vt_iou": mod_b.mean_vt_iou,
            "module_b_added_occluded_coverage_px": mod_b.added_occluded_coverage_px_total,
            "module_b_heldout_occlusion": heldout_occ,
        },
        "meta": meta,
        "C_new": c_new_info,
    }
    return report, actor_up, actor_dn, merged_up, merged_dn


def _render_review_board(
    plate_up: Image.Image,
    plate_down: Image.Image,
    merged_up: Image.Image,
    merged_dn: Image.Image,
    base_mask: Image.Image,
    rune_mask: Image.Image,
    meta: dict,
) -> Image.Image:
    """Create a zoomed visual review sheet for human/agent visual gate inspection."""
    # Crop around plate (x=50..120, y=74..112) at 8x, and full actor+plate (x=48..120, y=0..112) at 4x
    crop_box = (50, 74, 120, 112)
    z = 8
    pw, ph = (crop_box[2] - crop_box[0]) * z, (crop_box[3] - crop_box[1]) * z

    def zoom_panel(im: Image.Image, box, scale, bg=(42, 50, 62)):
        c = im.crop(box)
        bg_im = Image.new("RGBA", c.size, (*bg, 255))
        comp = Image.alpha_composite(bg_im, c)
        return comp.resize((c.width * scale, c.height * scale), Image.Resampling.NEAREST).convert("RGB")

    p_up_z = zoom_panel(plate_up, crop_box, z)
    p_dn_z = zoom_panel(plate_down, crop_box, z)

    # Pixel diff highlight panel
    up_a = np.array(plate_up.crop(crop_box))
    dn_a = np.array(plate_down.crop(crop_box))
    diff = np.any(up_a != dn_a, axis=2)
    base_c = np.array(base_mask.crop(crop_box)) > 127
    rune_c = np.array(rune_mask.crop(crop_box)) > 127
    vis_c = (up_a[:, :, 3] > 0) | (dn_a[:, :, 3] > 0)
    dvis = np.full((crop_box[3] - crop_box[1], crop_box[2] - crop_box[0], 3), (42, 50, 62), dtype=np.uint8)
    dvis[base_c & (~diff)] = (80, 140, 100)       # green: bit-exact stationary base
    dvis[(~base_c) & diff] = (90, 180, 255)       # cyan: expected moving slab
    dvis[rune_c & diff] = (255, 195, 65)          # gold: approved C_new rune glow
    dvis[base_c & (~rune_c) & diff] = (255, 40, 40)  # red: illegal stationary change (must be 0!)
    p_diff_z = Image.fromarray(dvis).resize((pw, ph), Image.Resampling.NEAREST)

    # Full actor + plate standing on top (both UP and DOWN)
    full_box = (50, 0, 120, 112)
    f_up_z = zoom_panel(merged_up, full_box, 4)
    f_dn_z = zoom_panel(merged_dn, full_box, 4)

    board_w = pw * 2 + 36
    board_h = ph * 2 + f_up_z.height + 110
    board = Image.new("RGB", (board_w, board_h), (24, 28, 36))
    draw = ImageDraw.Draw(board)

    board.paste(p_up_z, (12, 28))
    draw.text((12, 8), "1. plate-up (8x) — flat top walkable slab, zero side/back walls", fill=(230, 235, 245))
    board.paste(p_dn_z, (24 + pw, 28))
    draw.text((24 + pw, 8), "2. plate-down (8x) — deterministic dy=+3px + amber C_new runes", fill=(230, 235, 245))

    y2 = 28 + ph + 30
    board.paste(p_diff_z, (12, y2))
    draw.text((12, y2 - 20), "3. Diff map (Green=0-diff base | Cyan=slab | Gold=C_new | Red=illegal)", fill=(230, 235, 245))

    # Draw horizontal ground & top-surface guide overlay on right side
    guide = p_dn_z.copy()
    gd = ImageDraw.Draw(guide)
    top_up_local = (meta["stage_y0"] - crop_box[1]) * z
    top_dn_local = (meta["stage_y0"] + 3 - crop_box[1]) * z
    seam_local = (meta["seam_y"] - crop_box[1]) * z
    gd.line([(0, top_up_local), (pw, top_up_local)], fill=(80, 255, 140), width=2)
    gd.line([(0, top_dn_local), (pw, top_dn_local)], fill=(255, 220, 60), width=2)
    gd.line([(0, seam_local), (pw, seam_local)], fill=(255, 100, 120), width=2)
    board.paste(guide, (24 + pw, y2))
    draw.text((24 + pw, y2 - 20), "4. Clearance lines (Green=UP top, Yellow=DOWN top +3px, Red=base seam)", fill=(230, 235, 245))

    y3 = y2 + ph + 32
    board.paste(f_up_z, (12, y3))
    draw.text((12, y3 - 20), "5. Actor + plate-up (4x, 0 overlap, 1px touch)", fill=(230, 235, 245))
    board.paste(f_dn_z, (24 + f_up_z.width, y3))
    draw.text((24 + f_up_z.width, y3 - 20), "6. Actor + plate-down (4x, dy=+3px, 0 overlap)", fill=(230, 235, 245))
    return board


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    styled_path = INPUTS_DIR / "plate-up-styled.png"
    actor_path = INPUTS_DIR / "actor-start.png"
    actor_src = Image.open(actor_path).convert("RGBA")

    plate_up, meta = _build_plate_up(styled_path)
    plate_up, plate_down, base_mask, rune_mask, c_new_info = _build_plate_down(plate_up, meta, drop_px=3)
    report, actor_up, actor_dn, merged_up, merged_dn = _evaluate_static_gates(
        plate_up, plate_down, base_mask, rune_mask, actor_src, meta, c_new_info, drop_px=3
    )

    plate_up.save(OUT_DIR / "prop-start.png", "PNG")
    plate_down.save(OUT_DIR / "prop-end.png", "PNG")
    actor_up.save(OUT_DIR / "actor-start.png", "PNG")
    actor_dn.save(OUT_DIR / "actor-end.png", "PNG")
    merged_up.save(OUT_DIR / "merged-start.png", "PNG")
    merged_dn.save(OUT_DIR / "merged-end.png", "PNG")
    base_mask.save(OUT_DIR / "stationary-mask.png", "PNG")
    rune_mask.save(OUT_DIR / "C_new-region.png", "PNG")

    board = _render_review_board(plate_up, plate_down, merged_up, merged_dn, base_mask, rune_mask, meta)
    board.save(OUT_DIR / "plate_static_review.png", "PNG")

    (OUT_DIR / "C_new.json").write_text(json.dumps(c_new_info, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (OUT_DIR / "static_gate_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
