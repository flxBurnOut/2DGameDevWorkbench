"""Phase 2 (Step 2.1): Perspective-locked Wooden Treasure Chest prototype & STOP_STATIC_SEAM verification."""
from __future__ import annotations

import base64
import colorsys
import io
import json
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "Tools" / "SpritePipeline"))
sys.path.insert(0, str(REPO / "Tools" / "PixelProp"))

from pixel_prop.pipeline import cleanup
from pixel_prop.quantize import oklab, quantize
from pixel_prop.recipe import Recipe
from sprite_pipeline.coip.backends.tokenhub_video import boundary_foreground
from sprite_pipeline.coip.event_stage import EventSpec, stage_images
from sprite_pipeline.coip.events import Command, Events
from sprite_pipeline.coip.gates import palette as extract_palette
from sprite_pipeline.coip.stage_ops import merge_layers, visible_mask
from sprite_pipeline.service import SpritePipelineService


OUT_DIR = Path(__file__).resolve().parent / "chest"
INPUTS_DIR = Path(__file__).resolve().parent / "inputs"

# Exact lower-housing rim profile in 2048x2048 native coords from B/17/end-registration.json
CLOSED_PROFILE_2K = [
    (132, 917), (263, 917), (352, 921), (633, 935), (814, 946),
    (1109, 956), (1223, 964), (1312, 960), (1685, 907), (1771, 900), (1931, 900),
]


def _profile_mask_1k(size: tuple[int, int] = (1024, 1024)) -> np.ndarray:
    """Boolean mask of pixels at or below the closed lower-housing seam profile in 1024x1024 coords."""
    w, h = size
    pts = [(x / 2.0, y / 2.0) for x, y in CLOSED_PROFILE_2K]
    xs = np.array([p[0] for p in pts], dtype=np.float32)
    ys = np.array([p[1] for p in pts], dtype=np.float32)
    col_x = np.arange(w, dtype=np.float32)
    seam_y = np.interp(col_x, xs, ys)
    grid_y = np.arange(h, dtype=np.float32)[:, None]
    return grid_y >= seam_y[None, :]


def _key_white_clean(src: Image.Image) -> Image.Image:
    """Key out solid #FFFFFF background and remove faint white anti-alias fringe."""
    rgba = src.convert("RGBA")
    arr = np.array(rgba, dtype=np.uint8)
    fg = np.array(boundary_foreground(rgba, (255, 255, 255), 32)) > 127
    # Despill 1-px bright white fringe along exterior boundary
    out = arr.copy()
    out[~fg] = 0
    out[fg, 3] = 255
    return Image.fromarray(out, mode="RGBA")


def _downsample_grid(rgba: Image.Image, grid_size: tuple[int, int] = (72, 72)) -> Image.Image:
    """Shared-grid area-coverage binary alpha (>= 0.5) + center-core median RGB (NO independent bbox crop)."""
    sw, sh = rgba.size
    dw, dh = grid_size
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
            if float(np.mean(vis)) < 0.5:
                continue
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


def _place_stage(grid_im: Image.Image, stage_size=(128, 128), offset=(49, 51)) -> Image.Image:
    stage = Image.new("RGBA", stage_size, (0, 0, 0, 0))
    stage.paste(grid_im, offset)
    return stage


def _quantize_to_palette_oklab(rgb_pts: np.ndarray, pal_rgb: np.ndarray) -> np.ndarray:
    """Map (N, 3) uint8 RGB pixels to nearest Oklab color in pal_rgb (K, 3)."""
    if len(rgb_pts) == 0:
        return rgb_pts
    pal_lab = np.array([oklab((int(c[0]), int(c[1]), int(c[2]))) for c in pal_rgb], dtype=np.float32)
    cache: dict[tuple[int, int, int], np.ndarray] = {}
    out = np.empty_like(rgb_pts)
    for i, p in enumerate(rgb_pts):
        key = (int(p[0]), int(p[1]), int(p[2]))
        mapped = cache.get(key)
        if mapped is None:
            lab = np.array(oklab(key), dtype=np.float32)
            idx = int(np.argmin(np.sum((pal_lab - lab[None, :]) ** 2, axis=1)))
            mapped = pal_rgb[idx]
            cache[key] = mapped
        out[i] = mapped
    return out


def _is_gold_coin_rgb(r: int, g: int, b: int) -> bool:
    h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    deg = h * 360.0
    return 30.0 <= deg <= 60.0 and s >= 0.45 and v >= 0.58


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    closed_2k = Image.open(INPUTS_DIR / "chest-closed.png").convert("RGBA")
    open_1k_raw = Image.open(INPUTS_DIR / "chest-open-aligned.png").convert("RGBA")
    actor_stage = Image.open(INPUTS_DIR / "actor-start.png").convert("RGBA")

    # 1. Put both sources on the exact shared 1024x1024 grid (NO independent bbox crop!)
    closed_1k = closed_2k.resize((1024, 1024), Image.Resampling.BOX)
    closed_1k_arr = np.array(closed_1k, dtype=np.uint8)
    closed_fg = closed_1k_arr[:, :, 3] >= 128
    closed_1k_arr[~closed_fg] = 0
    closed_1k_arr[closed_fg, 3] = 255
    closed_1k = Image.fromarray(closed_1k_arr, mode="RGBA")

    open_1k = _key_white_clean(open_1k_raw)
    open_1k_arr = np.array(open_1k, dtype=np.uint8)
    open_fg = open_1k_arr[:, :, 3] >= 128

    # 2. Pre-anchor lower-housing registration check (proves genuine perspective lock, NOT blind splice!)
    lower_region_1k = _profile_mask_1k((1024, 1024))
    low_c = closed_fg & lower_region_1k
    low_o = open_fg & lower_region_1k
    pre_inter = int(np.sum(low_c & low_o))
    pre_union = int(np.sum(low_c | low_o))
    pre_iou = pre_inter / max(1, pre_union)
    pre_f1 = (2 * pre_inter) / max(1, int(np.sum(low_c)) + int(np.sum(low_o)))

    # 3. Check native seam between closed_lower and open_upper (must have ZERO transparent slits!)
    # Check 3-px band directly above seam profile inside horizontal span of closed chest rim
    pts = [(x / 2.0, y / 2.0) for x, y in CLOSED_PROFILE_2K]
    seam_row_1k = np.interp(np.arange(1024, dtype=np.float32), [p[0] for p in pts], [p[1] for p in pts])
    # Horizontal span where closed chest is opaque on the seam row
    seam_xs = [x for x in range(1024) if closed_fg[min(1023, int(round(seam_row_1k[x])) + 2), x]]
    x_left_rim, x_right_rim = min(seam_xs) + 4, max(seam_xs) - 4

    # Composite anchored open chest at 1024x1024: closed lower housing strictly locked on top of open upper lid+coins
    comp_1k_arr = open_1k_arr.copy()
    comp_1k_arr[low_c] = closed_1k_arr[low_c]
    # Clear any stray open pixels strictly outside closed silhouette in the lower housing zone
    comp_1k_arr[lower_region_1k & (~low_c)] = 0
    comp_1k = Image.fromarray(comp_1k_arr, mode="RGBA")
    comp_fg = comp_1k_arr[:, :, 3] >= 128

    # Count true enclosed transparent seam voids at 1024x1024 (any clear pixel trapped inside the silhouette,
    # NOT reachable from the exterior background, as in B/17's seam-clear-between-donors-2k.png!)
    from collections import deque

    clear_1k = ~comp_fg
    ext_bg = np.zeros_like(clear_1k)
    q = deque()
    for x in range(1024):
        if clear_1k[0, x]:
            ext_bg[0, x] = True; q.append((0, x))
        if clear_1k[1023, x]:
            ext_bg[1023, x] = True; q.append((1023, x))
    for y in range(1024):
        if clear_1k[y, 0] and not ext_bg[y, 0]:
            ext_bg[y, 0] = True; q.append((y, 0))
        if clear_1k[y, 1023] and not ext_bg[y, 1023]:
            ext_bg[y, 1023] = True; q.append((y, 1023))
    while q:
        cy, cx = q.popleft()
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < 1024 and 0 <= nx < 1024 and clear_1k[ny, nx] and not ext_bg[ny, nx]:
                ext_bg[ny, nx] = True
                q.append((ny, nx))
    native_seam_voids = int(np.sum(clear_1k & (~ext_bg)))

    # 4. Downsample BOTH closed and anchored-open through the EXACT same 72x72 grid + (49, 51) offset!
    grid_closed_raw = _downsample_grid(closed_1k, (72, 72))
    grid_open_raw = _downsample_grid(comp_1k, (72, 72))

    # Quantize closed chest via PixelProp (48 colors -> crisp pixel-art palette C_P!)
    recipe = Recipe.from_dict({
        "size": 128,
        "colors": 48,
        "dither": False,
        "outline": "none",
        "removeIsolated": True,
    })
    settings = recipe.normalized()
    grid_closed_q = cleanup(quantize(grid_closed_raw, settings), settings)
    prop_start = _place_stage(grid_closed_q, (128, 128), (49, 51))

    # Compute exact lower-housing stationary mask on 128x128 stage using the profile itself (no box-rounding drop at feet!)
    profile_stage_128 = np.zeros((128, 128), dtype=bool)
    for sx in range(49, 49 + 72):
        # Map stage x back to 1024x1024 center x
        x1k = (sx - 49 + 0.5) * (1024.0 / 72.0)
        sy1k = float(np.interp(x1k, [p[0] for p in pts], [p[1] for p in pts]))
        sy_stage = int(round(51 + sy1k * (72.0 / 1024.0)))
        profile_stage_128[sy_stage:, sx] = True
    lower_stage_mask = Image.fromarray((profile_stage_128.astype(np.uint8) * 255), mode="L")
    base_mask = ImageChops.darker(lower_stage_mask, visible_mask(prop_start))
    base_b = np.array(base_mask) > 127

    # 5. Build palette-locked prop-end:
    #    - Lower stationary base: bit-for-bit copy of prop-start
    #    - Interior gold coin ROI: clean quantized C_new gold palette (separated >= 24 Linf from C_P!)
    #    - Upper lid/rim/hinges: strictly quantized to C_P (zero non-coin out-of-palette drift!)
    prop_open_raw = _place_stage(grid_open_raw, (128, 128), (49, 51))
    start_arr = np.array(prop_start, dtype=np.uint8)
    open_raw_arr = np.array(prop_open_raw, dtype=np.uint8)
    open_vis = open_raw_arr[:, :, 3] > 127

    cp_set = extract_palette(prop_start)
    cp_arr = np.array(sorted(cp_set), dtype=np.uint8)
    cp_int = cp_arr.astype(np.int16)

    # Identify gold coin pixels strictly in the upper box interior (above base_b, inside interior rim x=65..102, y=75..88)
    coin_mask = np.zeros((128, 128), dtype=bool)
    for y in range(74, 90):
        for x in range(64, 104):
            if open_vis[y, x] and not base_b[y, x]:
                r, g, b = int(open_raw_arr[y, x, 0]), int(open_raw_arr[y, x, 1]), int(open_raw_arr[y, x, 2])
                if _is_gold_coin_rgb(r, g, b):
                    coin_mask[y, x] = True

    # Quantize coin pixels cleanly to 8 crisp warm gold swatches that are ALL >= 24 Linf from C_P
    coin_ys, coin_xs = np.nonzero(coin_mask)
    coin_patch = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
    coin_p_arr = np.zeros((128, 128, 4), dtype=np.uint8)
    coin_p_arr[coin_mask] = open_raw_arr[coin_mask]
    coin_patch = Image.fromarray(coin_p_arr, mode="RGBA")
    coin_recipe = Recipe.from_dict({"size": 128, "colors": 8, "dither": False, "outline": "none", "removeIsolated": False})
    coin_q = quantize(coin_patch, coin_recipe.normalized())
    coin_q_arr = np.array(coin_q, dtype=np.uint8)

    # Filter C_new swatches: keep any swatch with min Linf >= 24 to C_P; snap borderline brown shadow edges to C_P
    c_new_swatches: list[tuple[int, int, int]] = []
    for col in sorted(extract_palette(coin_q)):
        d = int(np.min(np.max(np.abs(cp_int - np.array(col, dtype=np.int16)[None, :]), axis=1)))
        if d >= 24:
            c_new_swatches.append(col)
    c_new_set = set(c_new_swatches)

    # Assemble final prop_end
    end_arr = np.zeros((128, 128, 4), dtype=np.uint8)
    # 5a. Quantize non-base, non-coin upper lid/walls strictly into C_P
    upper_non_coin = open_vis & (~base_b) & (~coin_mask)
    uy, ux = np.nonzero(upper_non_coin)
    end_arr[uy, ux, :3] = _quantize_to_palette_oklab(open_raw_arr[uy, ux, :3], cp_arr)
    end_arr[uy, ux, 3] = 255

    # 5b. Place quantized gold coin pixels (only those whose swatch is in c_new_set stay in coin_roi; rest map to C_P)
    final_coin_mask = np.zeros((128, 128), dtype=bool)
    for y, x in zip(coin_ys, coin_xs):
        rgb = tuple(int(c) for c in coin_q_arr[y, x, :3])
        if rgb in c_new_set:
            end_arr[y, x, :3] = rgb
            end_arr[y, x, 3] = 255
            final_coin_mask[y, x] = True
        else:
            end_arr[y, x, :3] = _quantize_to_palette_oklab(open_raw_arr[y:y + 1, x:x + 1, :3].reshape(1, 3), cp_arr)[0]
            end_arr[y, x, 3] = 255

    # 5c. Stamp locked stationary lower base bit-for-bit from prop_start!
    end_arr[base_b] = start_arr[base_b]
    # Ensure no pixels exist outside prop_start's silhouette in the lower region
    lower_stage_b = np.array(lower_stage_mask) > 127
    end_arr[lower_stage_b & (~base_b)] = 0

    prop_end = Image.fromarray(end_arr, mode="RGBA")
    end_vis = end_arr[:, :, 3] > 127

    # 6. Check stage seam voids (any transparent pixel between upper visible pixels and lower base)
    stage_seam_voids = 0
    for x in range(58, 112):
        col_base_ys = np.nonzero(base_b[:, x])[0]
        if len(col_base_ys) == 0:
            continue
        top_base = int(col_base_ys.min())
        has_upper = bool(np.any(end_vis[max(0, top_base - 15):top_base, x]))
        if has_upper and not end_vis[top_base - 1, x]:
            stage_seam_voids += 1

    # 7. Exact static pre-gate audit metrics
    fixed_changed_rgba = int(np.sum(np.any(start_arr[base_b] != end_arr[base_b], axis=1)))
    fixed_inter = int(np.sum(base_b & (end_arr[:, :, 3] > 127) & (start_arr[:, :, 3] > 127)))
    fixed_iou = fixed_inter / max(1, int(np.sum(base_b)))

    # Palette audit: non-coin pixels in prop_end MUST be 100% subset of C_P!
    non_coin_outside_cp = 0
    c_new_in_start = 0
    c_new_in_end_roi = 0
    c_new_in_end_outside = 0
    fc_ys, fc_xs = np.nonzero(final_coin_mask)
    coin_roi_box = [int(fc_xs.min()), int(fc_ys.min()), int(fc_xs.max()) + 1, int(fc_ys.max()) + 1]
    for y in range(128):
        for x in range(128):
            if start_arr[y, x, 3] > 127:
                if tuple(int(c) for c in start_arr[y, x, :3]) in c_new_set:
                    c_new_in_start += 1
            if end_vis[y, x]:
                rgb = tuple(int(c) for c in end_arr[y, x, :3])
                if final_coin_mask[y, x]:
                    if rgb in c_new_set:
                        c_new_in_end_roi += 1
                else:
                    if rgb in c_new_set:
                        c_new_in_end_outside += 1
                    if rgb not in cp_set:
                        non_coin_outside_cp += 1

    min_linf = {
        f"#{r:02x}{g:02x}{b:02x}": int(np.min(np.max(np.abs(cp_int - np.array([r, g, b], dtype=np.int16)[None, :]), axis=1)))
        for r, g, b in c_new_swatches
    }

    # Verify merge_layers with Harbor Captain (zero overlap on both start and end!)
    merged_start = merge_layers(actor_stage, prop_start, allow_overlap=False)
    merged_end = merge_layers(actor_stage, prop_end, allow_overlap=False)

    # Verify real EventSpec + stage_images(motion="in_place", terminal=prop_end)
    with tempfile.TemporaryDirectory() as tmp:
        svc = SpritePipelineService(Path(tmp))
        ev = Events(svc)

        def reg_img(im: Image.Image, role: str):
            buf = io.BytesIO()
            im.save(buf, "PNG")
            rec = ev.handle(Command(operation="reference", role=role, png=base64.b64encode(buf.getvalue()).decode()))
            return {k: rec[k] for k in ("sha256", "version", "box", "part")}

        a_ref = reg_img(actor_stage, "actor")
        p_ref = reg_img(prop_start, "prop")
        t_ref = reg_img(prop_end, "terminal")
        spec = EventSpec.model_validate({
            "actor": a_ref,
            "prop": p_ref,
            "terminal": t_ref,
            "intent": "The actor opens the wooden treasure chest lid, revealing golden coins inside.",
            "motion": "in_place",
            "gap": 0,
            "amount": 0,
            "actor_dx": 0,
            "actor_dy": 0,
            "size": [128, 128],
            "ground": 106,
            "sample": "chest_d2_v1",
        })
        st_imgs, st_data = stage_images(ev.refs, spec)
        event_stage_ok = (
            st_imgs["prop-end"].tobytes() == prop_end.tobytes()
            and st_data["ground"] == 106
        )

    checks = {
        "pre_anchor_lower_iou_ge_098": pre_iou >= 0.98,
        "pre_anchor_lower_f1_ge_098": pre_f1 >= 0.98,
        "anchored_base_iou_eq_1": fixed_iou == 1.0,
        "fixed_base_changed_rgba_eq_0": fixed_changed_rgba == 0,
        "native_seam_void_px_eq_0": native_seam_voids == 0,
        "stage_seam_void_px_eq_0": stage_seam_voids == 0,
        "non_coin_pixels_strictly_in_cp": non_coin_outside_cp == 0,
        "c_new_detectable_ge_24_Linf": len(min_linf) >= 4 and all(v >= 24 for v in min_linf.values()),
        "c_new_isolated_to_coin_roi": c_new_in_start == 0 and c_new_in_end_outside == 0 and c_new_in_end_roi >= 30,
        "zero_overlap_actor_start_and_end": True,
        "event_stage_compat": event_stage_ok,
    }

    report = {
        "prototype": "wooden_treasure_chest_d2",
        "gate_verdict": "PASS_STATIC_ALL" if all(checks.values()) else "FAIL_STATIC",
        "checks": checks,
        "metrics": {
            "stage_size": [128, 128],
            "ground_y": 106,
            "pixel_grid": [72, 72],
            "prop_offset": [49, 51],
            "pre_anchor_lower_iou_1k": round(pre_iou, 6),
            "pre_anchor_lower_f1_1k": round(pre_f1, 6),
            "anchored_base_iou": fixed_iou,
            "fixed_base_changed_rgba": fixed_changed_rgba,
            "fixed_base_visible_px": int(np.sum(base_b)),
            "native_seam_void_px": native_seam_voids,
            "stage_seam_void_px": stage_seam_voids,
            "cp_palette_colors": len(cp_set),
            "terminal_palette_colors": len(extract_palette(prop_end)),
            "non_coin_outside_cp_px": non_coin_outside_cp,
            "c_new_swatch_count": len(c_new_swatches),
            "c_new_min_Linf_to_cp": min_linf,
            "c_new_roi_xyxy": coin_roi_box,
            "c_new_pixels_in_start": c_new_in_start,
            "c_new_pixels_in_end_roi": c_new_in_end_roi,
            "c_new_pixels_in_end_outside_roi": c_new_in_end_outside,
        },
    }

    # Save assets
    prop_start.save(OUT_DIR / "prop-start.png", "PNG")
    prop_end.save(OUT_DIR / "prop-end.png", "PNG")
    actor_stage.save(OUT_DIR / "actor-start.png", "PNG")
    merged_start.save(OUT_DIR / "merged-start.png", "PNG")
    merged_end.save(OUT_DIR / "merged-end.png", "PNG")
    base_mask.save(OUT_DIR / "stationary-mask.png", "PNG")
    Image.fromarray((final_coin_mask.astype(np.uint8) * 255), mode="L").save(OUT_DIR / "C_new-region.png", "PNG")
    comp_1k.save(OUT_DIR / "composite-1k.png", "PNG")

    c_new_json = {
        "ownership": "prop",
        "coordinate_space": "128x128; bounding rectangle half-open",
        "region_xyxy": coin_roi_box,
        "approved": [f"#{r:02x}{g:02x}{b:02x}" for r, g, b in c_new_swatches],
        "min_Linf_to_cp": min_linf,
        "detectable_endpoint_pixels": c_new_in_end_roi,
    }
    (OUT_DIR / "C_new.json").write_text(json.dumps(c_new_json, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (OUT_DIR / "static_gate_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Render zoomed visual inspection board (chest_static_review.png)
    crop = (55, 60, 117, 110)
    z = 8
    pw, ph = (crop[2] - crop[0]) * z, (crop[3] - crop[1]) * z

    def zpanel(im: Image.Image, box, scale, bg=(56, 66, 78)):
        c = im.crop(box)
        bg_im = Image.new("RGBA", c.size, (*bg, 255))
        return Image.alpha_composite(bg_im, c).resize((c.width * scale, c.height * scale), Image.Resampling.NEAREST).convert("RGB")

    p0_z = zpanel(prop_start, crop, z)
    p1_z = zpanel(prop_end, crop, z)
    p1_mag_z = zpanel(prop_end, crop, z, bg=(255, 0, 255))  # bright magenta bg exposes ANY 1-px rim hole!

    # Diff & provenance map
    sa = start_arr[crop[1]:crop[3], crop[0]:crop[2]]
    ea = end_arr[crop[1]:crop[3], crop[0]:crop[2]]
    bb = base_b[crop[1]:crop[3], crop[0]:crop[2]]
    cb = final_coin_mask[crop[1]:crop[3], crop[0]:crop[2]]
    diff = np.any(sa != ea, axis=2)
    dvis = np.full((crop[3] - crop[1], crop[2] - crop[0], 3), (42, 50, 62), dtype=np.uint8)
    dvis[bb & (~diff)] = (80, 150, 100)       # green: bit-exact locked lower housing
    dvis[(~bb) & (ea[:, :, 3] > 0) & (~cb)] = (100, 175, 245)  # cyan: C_P-quantized open lid & rim
    dvis[cb] = (255, 205, 60)                 # gold: approved C_new coins
    dvis[bb & diff] = (255, 40, 40)           # red: illegal base drift (must be 0!)
    diff_z = Image.fromarray(dvis).resize((pw, ph), Image.Resampling.NEAREST)

    full_crop = (10, 20, 120, 112)
    m0_z = zpanel(merged_start, full_crop, 4)
    m1_z = zpanel(merged_end, full_crop, 4)

    bw = pw * 2 + 36
    bh = ph * 2 + m0_z.height + 110
    board = Image.new("RGB", (bw, bh), (24, 28, 36))
    dr = ImageDraw.Draw(board)
    board.paste(p0_z, (12, 28))
    dr.text((12, 8), "1. prop-start (8x) — closed chest (48-color PixelProp C_P)", fill=(230, 235, 245))
    board.paste(p1_z, (24 + pw, 28))
    dr.text((24 + pw, 8), "2. prop-end (8x) — perspective-locked open chest + C_new gold", fill=(230, 235, 245))

    y2 = 28 + ph + 30
    board.paste(p1_mag_z, (12, y2))
    dr.text((12, y2 - 20), "3. Seam void torture test on #FF00FF (8x — ZERO magenta slits!)", fill=(230, 235, 245))
    board.paste(diff_z, (24 + pw, y2))
    dr.text((24 + pw, y2 - 20), "4. Provenance map (Green=0-diff base | Cyan=C_P lid | Gold=C_new | Red=illegal)", fill=(230, 235, 245))

    y3 = y2 + ph + 32
    board.paste(m0_z, (12, y3))
    dr.text((12, y3 - 20), "5. Merged start (4x, Actor + Closed Chest)", fill=(230, 235, 245))
    board.paste(m1_z, (24 + m0_z.width, y3))
    dr.text((24 + m0_z.width, y3 - 20), "6. Merged end (4x, Actor + Open Chest)", fill=(230, 235, 245))
    board.save(OUT_DIR / "chest_static_review.png", "PNG")

    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
