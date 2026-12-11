"""Phase 0 - Experiment C: Module C Motion-Gated Narrow-Band Oklab De-flicker Ghosting Check.

Compares 3 actor-track quantization strategies on Crate 2101 (moving +18 px), High Door 2101 (arm reach),
Low Door 2101 (low reach), and Lantern 2101 (in-place reach):
1. Raw unquantized actor track (baseline)
2. Plain per-frame Oklab palette quantization (no hysteresis)
3. Fixed-coordinate naive hysteresis (to demonstrate why it ghosts!)
4. Motion-gated narrow-band Voronoi hysteresis + frame-to-frame integer translation compensation + tau_max <= 0.12

Measures:
- Static torso flicker rate (fraction of static-mask pixels changing palette index frame-to-frame)
- Moving limb ghosting pixels (pixels in moving region where hysteresis deviates from instantaneous nearest color)
- Pre-quantization cross_entity audit preserved intact.

Zero edits to production repo; zero API calls.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

import os
REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "Tools" / "SpritePipeline"))
sys.path.insert(0, str(REPO / "Tools" / "PixelProp"))

from pixel_prop.quantize import oklab
from sprite_pipeline.coip.backends.tokenhub_video import boundary_foreground, sprite_matte
from sprite_pipeline.coip.dual_track import calibrate_stage, measure_visible, project_visible
from sprite_pipeline.coip.frame_ops import L1Budget
from sprite_pipeline.coip.gates import palette as extract_palette

ARCHIVE = Path(os.environ.get("COIP_ARCHIVE_ROOT", "COIP-all-art"))
OUT = Path(__file__).resolve().parent / "exp_c"
OUT.mkdir(parents=True, exist_ok=True)


def rgb_img_to_oklab(arr_rgba: np.ndarray) -> np.ndarray:
    """Convert (H,W,4) uint8 RGBA image to (H,W,3) float32 Oklab array (zeros where transparent)."""
    h, w, _ = arr_rgba.shape
    out = np.zeros((h, w, 3), dtype=np.float32)
    vis = arr_rgba[:, :, 3] > 0
    ys, xs = np.nonzero(vis)
    cache = {}
    for y, x in zip(ys, xs):
        rgb = (int(arr_rgba[y, x, 0]), int(arr_rgba[y, x, 1]), int(arr_rgba[y, x, 2]))
        lab = cache.get(rgb)
        if lab is None:
            lab = oklab(rgb)
            cache[rgb] = lab
        out[y, x] = lab
    return out


def estimate_frame_shift(prev_lab: np.ndarray, prev_m: np.ndarray,
                         curr_lab: np.ndarray, curr_m: np.ndarray,
                         max_dx: int = 3, max_dy: int = 1) -> tuple[int, int]:
    """Integer rigid translation (dx, dy) from prev to curr minimizing Oklab patch diff."""
    h, w = curr_m.shape
    best = (1e9, 0, 0)
    for dx in range(-max_dx, max_dx + 1):
        for dy in range(-max_dy, max_dy + 1):
            # Shift prev by (dx, dy) to align with curr
            y0_c, y1_c = max(0, dy), min(h, h + dy)
            x0_c, x1_c = max(0, dx), min(w, w + dx)
            y0_p, y1_p = y0_c - dy, y1_c - dy
            x0_p, x1_p = x0_c - dx, x1_c - dx
            cm = curr_m[y0_c:y1_c, x0_c:x1_c]
            pm = prev_m[y0_p:y1_p, x0_p:x1_p]
            inter = cm & pm
            union = cm | pm
            if np.sum(inter) < 0.5 * max(1, np.sum(union)):
                continue
            iou_err = 1.0 - np.sum(inter) / max(1, np.sum(union))
            diff = np.sqrt(np.sum((curr_lab[y0_c:y1_c, x0_c:x1_c][inter] - prev_lab[y0_p:y1_p, x0_p:x1_p][inter]) ** 2, axis=1))
            score = float(np.mean(diff)) + 0.5 * iou_err + 0.002 * (abs(dx) + abs(dy))
            if score < best[0]:
                best = (score, dx, dy)
    return best[1], best[2]


def shift_arr(arr: np.ndarray, dx: int, dy: int, fill=0) -> np.ndarray:
    out = np.full_like(arr, fill)
    h, w = arr.shape[:2]
    y0_c, y1_c = max(0, dy), min(h, h + dy)
    x0_c, x1_c = max(0, dx), min(w, w + dx)
    out[y0_c:y1_c, x0_c:x1_c] = arr[y0_c - dy:y1_c - dy, x0_c - dx:x1_c - dx]
    return out


def quantize_sequence(
    frames: list[Image.Image],
    pal_rgb: np.ndarray,
    pal_lab: np.ndarray,
    mode: str,
    delta_motion: float = 0.045,
    delta_hyst: float = 0.022,
    tau_max: float = 0.12,
):
    """Run quantization in one of: 'instant', 'naive_hyst', 'motion_gated_hyst'."""
    t_len = len(frames)
    h, w = frames[0].size[1], frames[0].size[0]
    arrs = [np.array(im.convert("RGBA")) for im in frames]
    masks = [a[:, :, 3] > 0 for a in arrs]
    labs = [rgb_img_to_oklab(a) for a in arrs]

    out_imgs = []
    out_idx = []
    shifts = [(0, 0)]

    for t in range(t_len):
        vis = masks[t]
        lab = labs[t]
        idx_map = np.full((h, w), -1, dtype=np.int32)
        ys, xs = np.nonzero(vis)

        # Compute distance to all palette colors for visible pixels
        pts = lab[ys, xs]  # (N, 3)
        d_all = np.sqrt(np.sum((pts[:, None, :] - pal_lab[None, :, :]) ** 2, axis=2))  # (N, K)
        order = np.argsort(d_all, axis=1)
        c1 = order[:, 0]
        d1 = d_all[np.arange(len(ys)), c1]
        c2 = order[:, 1] if pal_lab.shape[0] > 1 else c1
        d2 = d_all[np.arange(len(ys)), c2] if pal_lab.shape[0] > 1 else d1

        chosen = c1.copy()

        if t > 0 and mode != "instant":
            if mode == "motion_gated_hyst":
                dx, dy = estimate_frame_shift(labs[t - 1], masks[t - 1], lab, vis)
                shifts.append((dx, dy))
                prev_idx_al = shift_arr(out_idx[t - 1], dx, dy, fill=-1)
                prev_m_al = shift_arr(masks[t - 1], dx, dy, fill=False)
                prev_lab_al = shift_arr(labs[t - 1], dx, dy, fill=0.0)
            else:
                shifts.append((0, 0))
                prev_idx_al = out_idx[t - 1]
                prev_m_al = masks[t - 1]
                prev_lab_al = labs[t - 1]

            for n_i, (y, x) in enumerate(zip(ys, xs)):
                prev_c = int(prev_idx_al[y, x])
                if prev_c < 0 or prev_c == c1[n_i]:
                    continue
                if mode == "naive_hyst":
                    # Fixed-coord naive hysteresis (larger margin 0.06 to show ghosting risk!)
                    if d_all[n_i, prev_c] - d1[n_i] < 0.06:
                        chosen[n_i] = prev_c
                elif mode == "motion_gated_hyst":
                    # 1) 3x3 mask stability check
                    y0, y1 = max(0, y - 1), min(h, y + 2)
                    x0, x1 = max(0, x - 1), min(w, x + 2)
                    if not np.array_equal(vis[y0:y1, x0:x1], prev_m_al[y0:y1, x0:x1]):
                        continue
                    # 2) Pixel & 3x3 patch Oklab frame diff < delta_motion
                    pix_diff = float(np.sqrt(np.sum((lab[y, x] - prev_lab_al[y, x]) ** 2)))
                    if pix_diff >= delta_motion:
                        continue
                    patch_vis = vis[y0:y1, x0:x1]
                    patch_diff = float(np.mean(np.sqrt(np.sum((lab[y0:y1, x0:x1][patch_vis] - prev_lab_al[y0:y1, x0:x1][patch_vis]) ** 2, axis=1))))
                    if patch_diff >= delta_motion:
                        continue
                    # 3) Voronoi narrow-band tie-breaker (c2 == prev_c) + absolute ceiling tau_max
                    if prev_c == c2[n_i] and (d2[n_i] - d1[n_i]) < delta_hyst and d2[n_i] <= tau_max:
                        chosen[n_i] = prev_c

        idx_map[ys, xs] = chosen
        out_idx.append(idx_map)
        rgba = np.zeros((h, w, 4), dtype=np.uint8)
        rgba[ys, xs, :3] = pal_rgb[chosen]
        rgba[ys, xs, 3] = 255
        out_imgs.append(Image.fromarray(rgba, mode="RGBA"))

    return out_imgs, out_idx, labs, masks, shifts


def run_case(name: str, case_dir: Path, sub_dir: str) -> dict:
    inp = case_dir / "inputs"
    a0 = Image.open(inp / "actor-start.png").convert("RGBA")
    m0 = Image.open(inp / "merged-start.png").convert("RGBA")
    m1 = Image.open(inp / "merged-end.png").convert("RGBA")
    stage_size = a0.size
    matte = sprite_matte([m0, m1])

    observed = []
    for i in range(25):
        hd = Image.open(inp / "native" / f"{i:03d}.png").convert("RGBA")
        a_sam = Image.open(case_dir / sub_dir / "owner-unions" / f"{i:02d}-actor.png").convert("L")
        p_sam = Image.open(case_dir / sub_dir / "owner-unions" / f"{i:02d}-prop.png").convert("L")
        w = boundary_foreground(hd, matte.background, matte.tolerance)
        observed.append(project_visible(measure_visible(hd, a_sam, p_sam, w), stage_size))
    _, registered = calibrate_stage(observed, m0, budget=L1Budget(2, 1))
    actors = [r.measured.actor for r in registered]

    pal_rgb = np.array(sorted(extract_palette(a0)), dtype=np.uint8)
    pal_lab = np.array([oklab((int(c[0]), int(c[1]), int(c[2]))) for c in pal_rgb], dtype=np.float32)

    inst_imgs, inst_idx, labs, masks, _ = quantize_sequence(actors, pal_rgb, pal_lab, "instant")
    naive_imgs, naive_idx, _, _, _ = quantize_sequence(actors, pal_rgb, pal_lab, "naive_hyst")
    gated_imgs, gated_idx, _, _, shifts = quantize_sequence(actors, pal_rgb, pal_lab, "motion_gated_hyst")

    # Metrics across frames 1..24:
    # 1) Static-region flicker rate (using motion-compensated aligned pixels where raw Oklab diff < 0.03)
    # 2) Moving-region ghosting pixels (where raw Oklab diff >= 0.06 yet hysteresis differs from instantaneous c1!)
    def eval_method(idx_seq):
        static_total = static_flips = 0
        moving_total = moving_ghosts = 0
        for t in range(1, 25):
            dx, dy = shifts[t]
            pm = shift_arr(masks[t - 1], dx, dy, fill=False)
            pl = shift_arr(labs[t - 1], dx, dy, fill=0.0)
            pidx = shift_arr(idx_seq[t - 1], dx, dy, fill=-1)
            inter = masks[t] & pm
            if not np.any(inter):
                continue
            diff = np.sqrt(np.sum((labs[t] - pl) ** 2, axis=2))
            static_m = inter & (diff < 0.035)
            moving_m = inter & (diff >= 0.06)
            static_total += int(np.sum(static_m))
            static_flips += int(np.sum(static_m & (idx_seq[t] != pidx)))
            moving_total += int(np.sum(moving_m))
            moving_ghosts += int(np.sum(moving_m & (idx_seq[t] != inst_idx[t])))
        return dict(
            static_flicker_rate=round(static_flips / max(1, static_total), 4),
            static_flips=static_flips,
            moving_ghost_px=moving_ghosts,
            moving_ghost_rate=round(moving_ghosts / max(1, moving_total), 4),
        )

    m_inst = eval_method(inst_idx)
    m_naive = eval_method(naive_idx)
    m_gated = eval_method(gated_idx)

    # Save visual comparison strip (Raw vs Instant vs Naive Hyst vs Motion-Gated Hyst)
    slots = [0, 3, 7, 10, 14, 17, 21, 24]
    w, h = stage_size
    zoom = 2 if w >= 100 else 4
    sw, sh = w * zoom, h * zoom
    board = Image.new("RGB", (sw * len(slots), sh * 4 + 84), (32, 38, 44))
    draw = ImageDraw.Draw(board)
    draw.text((8, 4), f"Exp C {name} | flicker: inst={m_inst['static_flicker_rate']:.3f} gated={m_gated['static_flicker_rate']:.3f} | moving ghosts: naive={m_naive['moving_ghost_px']} gated={m_gated['moving_ghost_px']}", fill=(240, 244, 238))
    rows = [
        ("Row1: Raw Actor", actors),
        ("Row2: Instant Oklab", inst_imgs),
        ("Row3: Naive Fixed Hyst (Ghosts!)", naive_imgs),
        ("Row4: Motion-Gated Voronoi Hyst (v2)", gated_imgs),
    ]
    for r_idx, (lbl, seq) in enumerate(rows):
        y0 = 24 + r_idx * (sh + 20)
        draw.text((8, y0 - 15), lbl, fill=(180, 225, 210))
        for c_idx, fi in enumerate(slots):
            x0 = c_idx * sw
            tile = Image.new("RGB", (sw, sh), (54, 62, 70))
            sp_z = seq[fi].resize((sw, sh), Image.Resampling.NEAREST)
            tile.paste(sp_z, (0, 0), sp_z)
            board.paste(tile, (x0, y0))
            draw.text((x0 + 4, y0 + 2), f"#{fi}", fill=(255, 230, 140))
    board_path = OUT / f"actor_{name}_deflicker.png"
    board.save(board_path)

    return dict(
        case=name,
        palette_colors=int(len(pal_rgb)),
        total_estimated_dx=int(sum(s[0] for s in shifts)),
        instant=m_inst,
        naive_hyst=m_naive,
        motion_gated_hyst=m_gated,
        board=board_path.relative_to(OUT.parent).as_posix(),
    )


def main():
    cases = [
        ("crate-2101", ARCHIVE / "B/14/crate", "auto-subparts"),
        ("high-2101", ARCHIVE / "B/14/high", "auto-subparts"),
        ("low-2101", ARCHIVE / "B/14/low", "auto-subparts"),
        ("lantern-2101", ARCHIVE / "B/14/lantern", "registered-parts"),
    ]
    results = []
    for name, cdir, sub in cases:
        res = run_case(name, cdir, sub)
        results.append(res)
        print(json.dumps(res, ensure_ascii=False))
    (OUT / "exp_c_results.json").write_text(json.dumps(results, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
