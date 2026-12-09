"""Phase 0 - Experiment A: Module A Signal Purification Offline Verification.

Tests converged Module A design on real archived 25-frame HD videos from COIP-all-art:
1. Per-frame dynamic background observation (_observe_key) vs static matte["background"].
2. Conserved interior hole punching using C_guard = palette(a0) | palette(p0) | palette(p1),
   subtracted simultaneously from witness AND SAM actor/prop masks.
3. Narrow-band (1-2 HD px) local-5x5 alpha unmixing with 0.25 thin-wire alpha guardrail
   (alpha* < 0.25 -> transparent; 0.25 <= alpha* < 1 -> RGB despill only, keep alpha for _area_sample).
4. Dual-path hybrid sampling: exact _area_sample for alpha/actor/prop/unresolved masks;
   center-core vector medoid for full-coverage (cov >= 0.9, scale >= 3) interior cells.

Zero edits to production repo; zero API calls.
"""
from __future__ import annotations

import json
import sys
from collections import deque
from math import ceil, dist
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

REPO = Path("/Users/lzy/Documents/Vibe coding project/2DGameDevWorkbench")
sys.path.insert(0, str(REPO / "Tools" / "SpritePipeline"))

from sprite_pipeline.coip.backends.tokenhub_video import (
    _observe_key,
    boundary_foreground,
    sprite_matte,
)
from sprite_pipeline.coip.dual_track import measure_visible, project_visible
from sprite_pipeline.coip.gates import palette as extract_palette
from sprite_pipeline.coip.pixelize import _axis_overlaps, pixelize_frames
from sprite_pipeline.coip.stage_ops import visible_mask

ARCHIVE = Path("/Users/lzy/Downloads/COIP-all-art")
OUT = Path("/Users/lzy/.gemini/antigravity/brain/2cef816e-0c45-4dbe-8e2f-588d6a9af01f/scratch/phase0_coip_v2/exp_a")
OUT.mkdir(parents=True, exist_ok=True)


def min_palette_dist(rgb_arr: np.ndarray, pal_arr: np.ndarray) -> np.ndarray:
    """Exact Euclidean RGB distance from each pixel (N,3) to nearest color in pal_arr (K,3)."""
    # Chunk to keep memory tiny
    n = rgb_arr.shape[0]
    out = np.empty(n, dtype=np.float32)
    pal_f = pal_arr.astype(np.float32)
    chunk = 65536
    for i in range(0, n, chunk):
        pts = rgb_arr[i:i + chunk].astype(np.float32)
        d2 = np.sum((pts[:, None, :] - pal_f[None, :, :]) ** 2, axis=2)
        out[i:i + chunk] = np.sqrt(np.min(d2, axis=1))
    return out


def find_conserved_bg_mask(
    frame_rgb: np.ndarray,
    bg_rgb: tuple[int, int, int],
    tol: int,
    c_guard: np.ndarray,
    guard_margin: float = 40.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Return (exterior_bg, interior_holes_bg) boolean masks at HD resolution.

    A pixel is a conserved background hole iff:
    - max-channel distance to dynamic bg_rgb <= tol (or Euclidean <= tol * 1.4)
    - Euclidean distance to C_guard >= max(guard_margin, dist_to_bg + 20)
    """
    h, w, _ = frame_rgb.shape
    bg = np.array(bg_rgb, dtype=np.int16)
    diff = np.abs(frame_rgb.astype(np.int16) - bg[None, None, :])
    max_ch = np.max(diff, axis=2)
    close_bg = max_ch <= tol

    # Compute exterior flood-fill using existing boundary_foreground logic
    pil_img = Image.fromarray(frame_rgb, mode="RGB")
    ext_fg = np.array(boundary_foreground(pil_img, bg_rgb, tol)) > 127
    ext_bg = ~ext_fg

    # Candidate interior hole pixels: close to bg AND not already exterior
    cand = close_bg & (~ext_bg)
    if not np.any(cand):
        return ext_bg, np.zeros((h, w), dtype=bool)

    ys, xs = np.nonzero(cand)
    pts = frame_rgb[ys, xs]
    d_bg = np.sqrt(np.sum((pts.astype(np.float32) - bg.astype(np.float32)[None, :]) ** 2, axis=1))
    d_fg = min_palette_dist(pts, c_guard)
    # Require clear separation from every legal color in C_guard
    safe_hole = (d_fg >= guard_margin) & (d_fg >= d_bg + 20.0)

    holes = np.zeros((h, w), dtype=bool)
    holes[ys[safe_hole], xs[safe_hole]] = True
    return ext_bg, holes


def narrow_band_unmix_hd(
    frame_rgb: np.ndarray,
    fg_mask: np.ndarray,
    bg_rgb: tuple[int, int, int],
    c_guard: np.ndarray,
    band_px: int = 2,
    alpha_delete_thresh: float = 0.25,
    max_perp_err: float = 28.0,
) -> tuple[np.ndarray, np.ndarray, dict]:
    """Narrow-band (1..band_px HD) local-5x5 + palette constrained linear alpha unmixing.

    Guardrail:
    - alpha* < alpha_delete_thresh (0.25) -> punch transparent (removes faint magenta halo)
    - alpha_delete_thresh <= alpha* < 0.98 -> RGB despill only (keep alpha=255 for _area_sample!)
    - Never touches interior pixels outside the 1..band_px boundary around background.
    """
    h, w, _ = frame_rgb.shape
    bg_mask = ~fg_mask
    bg_img = Image.fromarray((bg_mask.astype(np.uint8) * 255), mode="L")
    dilated_bg = np.array(bg_img.filter(ImageFilter.MaxFilter(2 * band_px + 1))) > 127
    rim = fg_mask & dilated_bg

    # Pure interior pixels (not in rim) serve as clean local 5x5 witnesses
    pure_fg = fg_mask & (~rim)
    out_rgb = frame_rgb.copy()
    out_fg = fg_mask.copy()
    bg_f = np.array(bg_rgb, dtype=np.float32)
    pal_f = c_guard.astype(np.float32)

    ys, xs = np.nonzero(rim)
    punched = 0
    despilled = 0
    skipped = 0

    for y, x in zip(ys, xs):
        obs = frame_rgb[y, x].astype(np.float32)
        # Check if already very close to a legal foreground color (don't over-edit clean rim)
        d_pal = np.sqrt(np.sum((pal_f - obs[None, :]) ** 2, axis=1))
        if np.min(d_pal) <= 18.0:
            skipped += 1
            continue

        # Gather local 5x5 pure_fg colors; if thin 1px wire has no pure_fg neighbor, fall back to C_guard
        y0, y1 = max(0, y - 2), min(h, y + 3)
        x0, x1 = max(0, x - 2), min(w, x + 3)
        local_mask = pure_fg[y0:y1, x0:x1]
        if np.any(local_mask):
            local_cols = np.unique(frame_rgb[y0:y1, x0:x1][local_mask], axis=0).astype(np.float32)
            # Filter local witnesses to those reasonably near legal palette
            cands = np.vstack([local_cols, pal_f]) if len(local_cols) <= 12 else local_cols
        else:
            # 1-px thin wire: no inward neighbor! Use legal palette C_guard
            cands = pal_f

        # Solve obs ≈ alpha * F + (1 - alpha) * bg_f  =>  obs - bg = alpha * (F - bg)
        v = cands - bg_f[None, :]
        v_norm2 = np.sum(v * v, axis=1)
        valid = v_norm2 > 100.0
        if not np.any(valid):
            skipped += 1
            continue
        v = v[valid]
        v_norm2 = v_norm2[valid]
        cands_v = cands[valid]

        u = obs - bg_f
        alpha = np.clip(np.sum(v * u[None, :], axis=1) / v_norm2, 0.0, 1.0)
        recon = bg_f[None, :] + alpha[:, None] * v
        err = np.sqrt(np.sum((obs[None, :] - recon) ** 2, axis=1))

        best_idx = int(np.argmin(err))
        best_err = float(err[best_idx])
        best_alpha = float(alpha[best_idx])
        best_f = cands_v[best_idx]

        # Only act if pixel genuinely lies on segment B -> F with low perpendicular error
        if best_err > max_perp_err:
            skipped += 1
            continue

        if best_alpha < alpha_delete_thresh:
            out_fg[y, x] = False
            punched += 1
        elif best_alpha < 0.96:
            # Strip background contamination, keep alpha intact for _area_sample
            out_rgb[y, x] = np.clip(np.round(best_f), 0, 255).astype(np.uint8)
            despilled += 1
        else:
            skipped += 1

    return out_rgb, out_fg, dict(rim_px=int(len(ys)), punched=punched, despilled=despilled, skipped=skipped)


def hybrid_project_rgb(
    hd_rgba: Image.Image,
    target_size: tuple[int, int],
    min_coverage: float = 0.5,
    full_cov_thresh: float = 0.9,
) -> Image.Image:
    """Dual-path hybrid sampling:
    - Alpha & partial-coverage cells (< 0.9): exact _area_sample (preserves 1-px lines & coverage voting).
    - Full-coverage interior cells (>= 0.9) when scale >= 3: center-core vector medoid (blocks H.264 ringing,
      never invents fake RGB colors).
    """
    sw, sh = hd_rgba.size
    tw, th = target_size
    scale_x, scale_y = sw / tw, sh / th
    use_medoid = min(scale_x, scale_y) >= 3.0

    arr = np.array(hd_rgba.convert("RGBA"))
    cols = _axis_overlaps(sw, tw)
    rows = _axis_overlaps(sh, th)
    cell_area = sw * sh
    min_area = min_coverage * cell_area
    full_area = full_cov_thresh * cell_area

    out = np.zeros((th, tw, 4), dtype=np.uint8)
    medoid_cells = 0
    area_cells = 0

    for ty, row in enumerate(rows):
        ys = [y for y, _ in row]
        y_ws = [h for _, h in row]
        for tx, col in enumerate(cols):
            xs = [x for x, _ in col]
            x_ws = [w for _, w in col]

            patch = arr[ys[0]:ys[-1] + 1, xs[0]:xs[-1] + 1]
            a_mask = patch[:, :, 3] > 0
            if not np.any(a_mask):
                continue

            w_grid = np.outer(y_ws, x_ws)
            cov_area = int(np.sum(w_grid[a_mask]))
            if cov_area < min_area:
                continue

            if use_medoid and cov_area >= full_area and len(ys) >= 3 and len(xs) >= 3:
                # Trim 1 HD pixel border on each side to form center core
                core = patch[1:-1, 1:-1]
                core_a = core[:, :, 3] > 0
                if np.any(core_a):
                    pts = core[core_a][:, :3].astype(np.float32)
                    # Vector medoid: choose actual observed pixel closest to componentwise median
                    med = np.median(pts, axis=0)
                    idx = int(np.argmin(np.sum((pts - med[None, :]) ** 2, axis=1)))
                    out[ty, tx, :3] = pts[idx].astype(np.uint8)
                    out[ty, tx, 3] = 255
                    medoid_cells += 1
                    continue

            # Exact _area_sample weighted average
            weights = w_grid[a_mask].astype(np.float64)
            rgb = patch[a_mask][:, :3].astype(np.float64)
            avg = np.round(np.sum(rgb * weights[:, None], axis=0) / np.sum(weights))
            out[ty, tx, :3] = np.clip(avg, 0, 255).astype(np.uint8)
            out[ty, tx, 3] = 255
            area_cells += 1

    return Image.fromarray(out, mode="RGBA")


def run_case(name: str, case_dir: Path, sub_dir: str, out_prefix: str) -> dict:
    inp = case_dir / "inputs"
    a0 = Image.open(inp / "actor-start.png").convert("RGBA")
    p0 = Image.open(inp / "prop-start.png").convert("RGBA")
    p1 = Image.open(inp / "prop-end.png").convert("RGBA")
    m0 = Image.open(inp / "merged-start.png").convert("RGBA")
    m1 = Image.open(inp / "merged-end.png").convert("RGBA")
    stage_size = a0.size

    matte = sprite_matte([m0, m1])
    c_guard_set = extract_palette(a0) | extract_palette(p0) | extract_palette(p1)
    c_guard = np.array(sorted(c_guard_set), dtype=np.uint8)
    pal_set = set(c_guard_set)

    bg_arr = np.array(matte.background, dtype=np.float32)

    def count_magenta_pixels(im: Image.Image) -> int:
        arr = np.array(im.convert("RGBA"))
        vis = arr[:, :, 3] > 0
        if not np.any(vis):
            return 0
        pts = arr[vis][:, :3].astype(np.float32)
        d_bg = np.sqrt(np.sum((pts - bg_arr[None, :]) ** 2, axis=1))
        d_fg = min_palette_dist(pts, c_guard)
        # Suspicious background bleed: closer to background than to any legal color, or within 90 of magenta
        return int(np.sum((d_bg < 95.0) & (d_bg < d_fg)))

    old_props, new_props = [], []
    old_merged, new_merged = [], []
    old_mag_total = new_mag_total = 0
    old_mag_per_frame, new_mag_per_frame = [], []
    old_prop_px, new_prop_px = [], []
    holes_punched_hd = 0
    unmix_punched = 0
    unmix_despilled = 0
    drift_frames = 0

    for i in range(25):
        hd = Image.open(inp / "native" / f"{i:03d}.png").convert("RGBA")
        hd_rgb = np.array(hd.convert("RGB"))
        a_sam = Image.open(case_dir / sub_dir / "owner-unions" / f"{i:02d}-actor.png").convert("L")
        p_sam = Image.open(case_dir / sub_dir / "owner-unions" / f"{i:02d}-prop.png").convert("L")

        # --- OLD BASELINE (exact event_delivery.py:142-148) ---
        old_witness = boundary_foreground(hd, matte.background, matte.tolerance)
        old_obs = project_visible(measure_visible(hd, a_sam, p_sam, old_witness), stage_size)
        old_props.append(old_obs.measured.prop)
        old_merged.append(old_obs.foreground)
        om = count_magenta_pixels(old_obs.measured.prop)
        old_mag_per_frame.append(om)
        old_mag_total += om
        old_prop_px.append(int(np.sum(np.array(old_obs.measured.prop)[:, :, 3] > 0)))

        # --- NEW MODULE A (Converged COIP v2) ---
        obs_key = _observe_key(hd, pal_set, matte.tolerance, masked=False, adaptive=True)
        bg_use = obs_key.border_rgb if (obs_key.status == "separated" and obs_key.border_rgb is not None) else matte.background
        tol_use = obs_key.safe_tolerance if obs_key.status == "separated" else matte.tolerance
        if obs_key.border_rgb is not None and max(abs(a - b) for a, b in zip(obs_key.border_rgb, matte.background)) > 8:
            drift_frames += 1

        ext_bg, holes_bg = find_conserved_bg_mask(hd_rgb, bg_use, tol_use, c_guard)
        holes_punched_hd += int(np.sum(holes_bg))
        bg_all = ext_bg | holes_bg
        fg_clean = ~bg_all

        # Synchronously punch verified background holes out of SAM actor/prop masks too!
        a_arr = (np.array(a_sam) > 127) & (~holes_bg)
        p_arr = (np.array(p_sam) > 127) & (~holes_bg)

        # Narrow-band alpha unmixing on fg_union (with 0.25 thin-wire guardrail)
        fg_union = a_arr | p_arr | fg_clean
        band_px = max(1, min(2, ceil(hd.width / stage_size[0] / 2)))
        unmixed_rgb, unmixed_fg, ustats = narrow_band_unmix_hd(
            hd_rgb, fg_union, bg_use, c_guard, band_px=band_px, alpha_delete_thresh=0.25
        )
        unmix_punched += ustats["punched"]
        unmix_despilled += ustats["despilled"]

        # Update masks where alpha* < 0.25 punched transparent
        punched_mask = fg_union & (~unmixed_fg)
        a_arr = a_arr & (~punched_mask)
        p_arr = p_arr & (~punched_mask)
        w_arr = fg_clean & (~punched_mask)

        clean_hd = Image.fromarray(np.dstack([unmixed_rgb, np.full((hd.height, hd.width), 255, dtype=np.uint8)]), mode="RGBA")
        a_pil = Image.fromarray(a_arr.astype(np.uint8) * 255, mode="L")
        p_pil = Image.fromarray(p_arr.astype(np.uint8) * 255, mode="L")
        w_pil = Image.fromarray(w_arr.astype(np.uint8) * 255, mode="L")

        measured_hd = measure_visible(clean_hd, a_pil, p_pil, w_pil)
        # Dual-path projection: exact _area_sample for masks/ownership, hybrid medoid for full-coverage RGB
        proj = project_visible(measured_hd, stage_size)
        hyb_fg = hybrid_project_rgb(measured_hd.foreground, stage_size)
        hyb_p = hybrid_project_rgb(measured_hd.measured.prop, stage_size)
        # Preserve exact ownership alpha from _area_sample (never alter coverage voting!)
        prop_a = proj.measured.prop.getchannel("A")
        new_p = Image.composite(hyb_p, Image.new("RGBA", stage_size), prop_a)
        fg_a = proj.foreground.getchannel("A")
        new_fg = Image.composite(hyb_fg, Image.new("RGBA", stage_size), fg_a)

        new_props.append(new_p)
        new_merged.append(new_fg)
        nm = count_magenta_pixels(new_p)
        new_mag_per_frame.append(nm)
        new_mag_total += nm
        new_prop_px.append(int(np.sum(np.array(new_p)[:, :, 3] > 0)))

    # Save side-by-side zoomed strip for 8 delivery frames (0, 3, 7, 10, 14, 17, 21, 24)
    slots = [0, 3, 7, 10, 14, 17, 21, 24]
    zoom = 3 if stage_size[0] >= 100 else 5
    sw, sh = stage_size[0] * zoom, stage_size[1] * zoom
    # Checkerboard background so holes & transparency are crystal clear
    board = Image.new("RGB", (sw * len(slots), sh * 2 + 44), (36, 42, 48))
    draw = ImageDraw.Draw(board)
    draw.text((8, 4), f"{name} | TOP: Old Baseline (magenta px={old_mag_total}) | BOT: Module A v2 (magenta px={new_mag_total})", fill=(235, 240, 235))
    for row_idx, seq in enumerate((old_props, new_props)):
        y0 = 24 + row_idx * (sh + 20)
        for col_idx, fi in enumerate(slots):
            x0 = col_idx * sw
            # Light/dark checker
            tile = Image.new("RGB", (sw, sh), (54, 62, 70))
            t_arr = np.array(tile)
            yy, xx = np.indices((sh, sw))
            t_arr[((yy // 8 + xx // 8) % 2) == 0] = (68, 76, 86)
            tile = Image.fromarray(t_arr)
            sp = seq[fi].resize((sw, sh), Image.Resampling.NEAREST)
            tile.paste(sp, (0, 0), sp)
            board.paste(tile, (x0, y0))
            draw.text((x0 + 4, y0 + 2), f"#{fi}", fill=(255, 230, 140))
    board_path = OUT / f"{out_prefix}_compare.png"
    board.save(board_path)

    # Also save 8x close-up of lantern crown / lever shaft on frame #0 and #24
    if "lantern" in name:
        crop_box = (72, 36, 98, 66)  # lantern crown + lamp head
        cw, ch = (crop_box[2] - crop_box[0]) * 8, (crop_box[3] - crop_box[1]) * 8
        zoom_img = Image.new("RGB", (cw * 4 + 24, ch + 30), (30, 35, 40))
        zd = ImageDraw.Draw(zoom_img)
        zd.text((6, 4), f"{name} 8x Crown Zoom: [Old #0] [New #0] [Old #24] [New #24]", fill=(240, 240, 240))
        for idx, (im, lbl) in enumerate([
            (old_props[0], "Old #0"), (new_props[0], "New #0"),
            (old_props[24], "Old #24"), (new_props[24], "New #24"),
        ]):
            cr = im.crop(crop_box).resize((cw, ch), Image.Resampling.NEAREST)
            tile = Image.new("RGB", (cw, ch), (55, 62, 70))
            tile.paste(cr, (0, 0), cr)
            zoom_img.paste(tile, (4 + idx * (cw + 6), 24))
        zoom_img.save(OUT / f"{out_prefix}_crown_8x.png")

    # Pixel survival ratio (check if thin features got eaten)
    survival = [new_prop_px[i] / max(1, old_prop_px[i]) for i in range(25)]
    return dict(
        case=name,
        stage_size=list(stage_size),
        matte_bg=list(matte.background),
        drift_frames=drift_frames,
        holes_punched_hd_total=holes_punched_hd,
        unmix_punched_hd_total=unmix_punched,
        unmix_despilled_hd_total=unmix_despilled,
        old_magenta_px_total=old_mag_total,
        new_magenta_px_total=new_mag_total,
        old_magenta_f0_f24=[old_mag_per_frame[0], old_mag_per_frame[24]],
        new_magenta_f0_f24=[new_mag_per_frame[0], new_mag_per_frame[24]],
        min_prop_px_survival=round(min(survival), 4),
        mean_prop_px_survival=round(sum(survival) / len(survival), 4),
        old_prop_px_f0_f24=[old_prop_px[0], old_prop_px[24]],
        new_prop_px_f0_f24=[new_prop_px[0], new_prop_px[24]],
        board=str(board_path),
    )


def main():
    cases = [
        ("lantern-2101", ARCHIVE / "B/14/lantern", "registered-parts", "lantern_2101"),
        ("lantern-2102", ARCHIVE / "B/18/lantern-2102/dual/lantern", "auto-subparts", "lantern_2102"),
        ("lantern-2103", ARCHIVE / "B/18/lantern-2103/dual/lantern", "auto-subparts", "lantern_2103"),
        ("lever-push-2101", ARCHIVE / "B/14/lever-push", "auto-subparts", "lever_push_2101"),
    ]
    results = []
    for name, cdir, sub, pref in cases:
        res = run_case(name, cdir, sub, pref)
        results.append(res)
        print(json.dumps(res, ensure_ascii=False))
    (OUT / "exp_a_results.json").write_text(json.dumps(results, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
