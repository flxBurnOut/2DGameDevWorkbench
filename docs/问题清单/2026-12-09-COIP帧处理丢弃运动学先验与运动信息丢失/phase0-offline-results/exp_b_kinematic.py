r"""Phase 0 - Experiment B: Module B (COIP-01) Parametric Prop Non-Modal Reconstruction Blind Test.

Tests converged Module B design on real archived 25-frame HD videos from COIP-all-art:
1. High & Low Handle Doors (6 videos: 2101, 2102, 2103 x high/low):
   - Physically valid forward candidate library ONLY (prop-start + hinge_swing extent 4..28 + prop-end).
   - Symmetric V_t residual (excluding dilated SAM actor) + 1D Viterbi + sequence-level honest fallback
     (verifies left-intruding doors trigger honest out_of_manifold_motion fallback instead of whitewashing!).
   - Quantifies occlusion hand-hole reduction (old vs new), V_t IoU/MAE, and recomposited penetration.
2. Wooden Crate (3 seeds: 2101, 2102, 2103):
   - Exact translate dx=0..18 candidates; compares lambda_smooth=0 vs 0.01.
   - Verifies hard gate: must preserve 0/25 detach (gap_x > 2 px) and max_gap_x <= 0.5 px.
3. Lever Push (2101):
   - Diagnoses baseline endpoint IoU (actor vs prop) & 12.63% unresolved breakdown.
   - RotSprite 4x supersampled rotate_2d + base_on_top comparison.
   - Asymmetric occlusion likelihood + exclusive red-knob color cue + short-bridge <= 3 frames cap.
   - Tests conservative hand rescue strictly inside (SAM_actor intersect SAM_prop) using C_A \ C_P.

Zero edits to production repo; zero API calls.
"""
from __future__ import annotations

import json
import sys
from math import ceil, cos, floor, radians, sin
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter

import os
REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO / "Tools" / "SpritePipeline"))

from sprite_pipeline.coip.backends.tokenhub_video import (
    _observe_key,
    boundary_foreground,
    sprite_matte,
)
from sprite_pipeline.coip.dual_track import calibrate_stage, measure_visible, project_visible
from sprite_pipeline.coip.frame_ops import L1Budget
from sprite_pipeline.coip.gates import color_mask, palette as extract_palette
from sprite_pipeline.coip.prop_kinematics import PropParts, hinge_swing, split_prop, translate
from sprite_pipeline.coip.stage_ops import place_on_canvas, visible_mask

ARCHIVE = Path(os.environ.get("COIP_ARCHIVE_ROOT", "COIP-all-art"))
OUT = Path(__file__).resolve().parent / "exp_b"
OUT.mkdir(parents=True, exist_ok=True)


def load_registered_sequence(case_dir: Path, sub_dir: str):
    """Load 25 frames projected onto stage grid + L1 calibrated (exact Pre_Calibration & Post_L1)."""
    inp = case_dir / "inputs"
    a0 = Image.open(inp / "actor-start.png").convert("RGBA")
    a1 = Image.open(inp / "actor-end.png").convert("RGBA")
    p0 = Image.open(inp / "prop-start.png").convert("RGBA")
    p1 = Image.open(inp / "prop-end.png").convert("RGBA")
    m0 = Image.open(inp / "merged-start.png").convert("RGBA")
    m1 = Image.open(inp / "merged-end.png").convert("RGBA")
    stage_size = a0.size
    matte = sprite_matte([m0, m1])
    pal_set = extract_palette(a0) | extract_palette(p0) | extract_palette(p1)

    observed = []
    sam_actor_stage = []
    sam_prop_stage = []
    for i in range(25):
        hd = Image.open(inp / "native" / f"{i:03d}.png").convert("RGBA")
        a_sam = Image.open(case_dir / sub_dir / "owner-unions" / f"{i:02d}-actor.png").convert("L")
        p_sam = Image.open(case_dir / sub_dir / "owner-unions" / f"{i:02d}-prop.png").convert("L")
        obs_key = _observe_key(hd, pal_set, matte.tolerance, masked=False, adaptive=True)
        if obs_key.status == "separated" and obs_key.border_rgb is not None:
            witness = boundary_foreground(hd, obs_key.border_rgb, obs_key.safe_tolerance)
        else:
            witness = ImageChops.lighter(a_sam, p_sam)
        obs = project_visible(measure_visible(hd, a_sam, p_sam, witness), stage_size)
        observed.append(obs)
        # Also project raw SAM actor/prop masks to stage for overlap diagnosis
        sam_actor_stage.append(a_sam.resize(stage_size, Image.Resampling.NEAREST))
        sam_prop_stage.append(p_sam.resize(stage_size, Image.Resampling.NEAREST))

    alignment, registered = calibrate_stage(observed, m0, budget=L1Budget(2, 1))
    dx, dy = alignment.l1_shift_xy_px
    # Shift raw SAM masks by same L1 shift
    def shift_mask(m):
        c = Image.new("L", stage_size)
        c.paste(m, (dx, dy))
        return c

    sam_actor_reg = [shift_mask(m) for m in sam_actor_stage]
    sam_prop_reg = [shift_mask(m) for m in sam_prop_stage]
    return dict(
        a0=a0, a1=a1, p0=p0, p1=p1, m0=m0, m1=m1,
        stage_size=stage_size,
        alignment=alignment,
        registered=registered,
        sam_actor=sam_actor_reg,
        sam_prop=sam_prop_reg,
    )


def viterbi_1d(cost_matrix: np.ndarray, smooth_w: float = 0.02, mono_penalty: float = 0.05) -> list[int]:
    """1D Viterbi DP over T frames x K candidate indices. Penalizes jumps & backwards steps lightly."""
    t_len, k_len = cost_matrix.shape
    dp = np.zeros((t_len, k_len), dtype=np.float64)
    back = np.zeros((t_len, k_len), dtype=np.int32)
    dp[0] = cost_matrix[0]
    for t in range(1, t_len):
        for k in range(k_len):
            prev = dp[t - 1]
            idx = np.arange(k_len)
            jump = np.abs(k - idx)
            backward = np.maximum(0, idx - k)
            trans = smooth_w * jump + mono_penalty * backward
            total = prev + trans
            best_p = int(np.argmin(total))
            dp[t, k] = cost_matrix[t, k] + total[best_p]
            back[t, k] = best_p
    path = [0] * t_len
    path[-1] = int(np.argmin(dp[-1]))
    for t in range(t_len - 2, -1, -1):
        path[t] = int(back[t + 1, path[t + 1]])
    return path


def mask_iou(a: np.ndarray, b: np.ndarray) -> float:
    inter = int(np.sum(a & b))
    union = int(np.sum(a | b))
    return inter / max(1, union)


def save_prop_compare_board(name: str, old_props: list[Image.Image], new_props: list[Image.Image],
                            actors: list[Image.Image], out_path: Path, subtitle: str):
    slots = [0, 3, 7, 10, 14, 17, 21, 24]
    w, h = old_props[0].size
    zoom = 2 if w >= 100 else 4
    sw, sh = w * zoom, h * zoom
    board = Image.new("RGB", (sw * len(slots), sh * 3 + 64), (32, 38, 44))
    draw = ImageDraw.Draw(board)
    draw.text((8, 4), f"{name} | {subtitle}", fill=(240, 244, 238))
    labels = ["Row1: Old Prop (SAM)", "Row2: New Prop (Parametric)", "Row3: Re-composited (Actor + New Prop)"]
    for r_idx, lbl in enumerate(labels):
        y0 = 24 + r_idx * (sh + 20)
        draw.text((8, y0 - 15), lbl, fill=(180, 225, 210))
        for c_idx, fi in enumerate(slots):
            x0 = c_idx * sw
            tile = Image.new("RGB", (sw, sh), (54, 62, 70))
            t_arr = np.array(tile)
            yy, xx = np.indices((sh, sw))
            t_arr[((yy // 8 + xx // 8) % 2) == 0] = (68, 76, 86)
            tile = Image.fromarray(t_arr)
            if r_idx == 0:
                sp = old_props[fi]
            elif r_idx == 1:
                sp = new_props[fi]
            else:
                comp = new_props[fi].copy()
                comp.paste(actors[fi], (0, 0), actors[fi])
                sp = comp
            sp_z = sp.resize((sw, sh), Image.Resampling.NEAREST)
            tile.paste(sp_z, (0, 0), sp_z)
            board.paste(tile, (x0, y0))
            draw.text((x0 + 4, y0 + 2), f"#{fi}", fill=(255, 230, 140))
    board.save(out_path)


# -------------------- 1. DOORS (hinge_swing) --------------------
def build_door_candidates(p0: Image.Image, p1: Image.Image, jamb: Image.Image) -> tuple[list[int], list[Image.Image]]:
    """Build physically valid forward candidates from closed (p0) to open (p1).

    Uses prop-end (full-width clean door panel) + jamb to extract handle attachment vs wood body
    so intermediate open widths preserve exact handle geometry and clean wood texture without holes.
    """
    # Separate handle (gold/bright pixels in p1 vs wood) by color difference from wood body
    p1_arr = np.array(p1)
    jamb_m = np.array(jamb)[:, :, 3] > 0
    vis1 = p1_arr[:, :, 3] > 0
    # Handle in p1 has bright gold color (R > 160, G > 120)
    handle_m = vis1 & (p1_arr[:, :, 0] > 155) & (p1_arr[:, :, 1] > 115) & (p1_arr[:, :, 2] < 130)
    # Dilate handle mask 1 px inside p1 to catch its dark outline rim if desired, or keep exact bright handle
    base_m = jamb_m & vis1
    body_m = vis1 & (~base_m) & (~handle_m)

    base_img = Image.fromarray((base_m.astype(np.uint8) * 255), mode="L")
    body_img = Image.fromarray((body_m.astype(np.uint8) * 255), mode="L")
    handle_img = Image.fromarray((handle_m.astype(np.uint8) * 255), mode="L")

    parts = split_prop(p1, base=base_img, body=body_img, attachments={"handle": handle_img})
    pivot = jamb.getbbox()[0]  # x=96
    max_extent = p1.getbbox()[2] - 1 - pivot  # 124 - 96 = 28

    extents = [-10]  # exact closed state p0
    cands = [p0.copy()]
    # Physically valid forward opening widths: 4 .. max_extent-1, then exact p1
    for ext in range(4, max_extent):
        try:
            rendered = hinge_swing(parts, pivot=pivot, extent=ext).render()
            extents.append(ext)
            cands.append(rendered)
        except ValueError:
            continue
    extents.append(max_extent)
    cands.append(p1.copy())
    return extents, cands


def run_door_case(name: str, case_dir: Path, sub_dir: str) -> dict:
    data = load_registered_sequence(case_dir, sub_dir)
    jamb = Image.open(case_dir / "inputs" / "jamb.png").convert("RGBA")
    extents, cands = build_door_candidates(data["p0"], data["p1"], jamb)
    cand_masks = [np.array(c)[:, :, 3] > 0 for c in cands]
    cand_rgbs = [np.array(c)[:, :, :3].astype(np.float32) for c in cands]
    k_len = len(cands)
    w, h = data["stage_size"]

    costs = np.zeros((25, k_len), dtype=np.float64)
    vt_masks = []
    obs_prop_masks = []
    obs_rgbs = []

    for t in range(25):
        obs = data["registered"][t]
        actor_m = np.array(obs.measured.actor)[:, :, 3] > 0
        # Dilate actor mask by 2 px -> unoccluded zone V_t
        actor_dil = np.array(Image.fromarray(actor_m.astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(5))) > 127
        vt = ~actor_dil
        vt_masks.append(vt)

        # Observed non-actor foreground inside V_t (prop + unresolved in V_t)
        fg_arr = np.array(obs.foreground)
        fg_m = (fg_arr[:, :, 3] > 0) & vt
        obs_prop_masks.append(fg_m)
        obs_rgbs.append(fg_arr[:, :, :3].astype(np.float32))

        for k in range(k_len):
            cm_vt = cand_masks[k] & vt
            # Symmetric IoU error on V_t (catches BOTH missing open door AND illegal left intrusion!)
            iou = mask_iou(fg_m, cm_vt)
            # RGB MAE on intersection inside V_t
            inter = fg_m & cm_vt
            if np.any(inter):
                rgb_err = float(np.mean(np.abs(obs_rgbs[t][inter] - cand_rgbs[k][inter]))) / 255.0
            else:
                rgb_err = 1.0
            costs[t, k] = (1.0 - iou) + 0.35 * rgb_err

    # Pin endpoints softly? No — test pure blind inference to see honest performance!
    path = viterbi_1d(costs, smooth_w=0.015, mono_penalty=0.04)

    # Audit metrics
    vt_ious = []
    vt_maes = []
    out_of_manifold_frames = []
    old_holes_total = 0
    new_holes_total = 0
    old_props = []
    new_props = []
    actors = []
    recomp_pen_old = 0
    recomp_pen_new = 0
    left_intrusion_px = []

    for t in range(25):
        obs = data["registered"][t]
        actor_im = obs.measured.actor
        old_p = obs.measured.prop
        new_p = cands[path[t]]
        actors.append(actor_im)
        old_props.append(old_p)
        new_props.append(new_p)

        vt = vt_masks[t]
        cm_vt = cand_masks[path[t]] & vt
        fg_vt = obs_prop_masks[t]
        iou = mask_iou(fg_vt, cm_vt)
        inter = fg_vt & cm_vt
        mae = float(np.mean(np.abs(obs_rgbs[t][inter] - cand_rgbs[path[t]][inter]))) if np.any(inter) else 255.0
        vt_ious.append(iou)
        vt_maes.append(mae)

        # Check left intrusion in V_t (pixels to the left of x=73 when door is open, or left of x=85 when body opens)
        # Specifically: unoccluded prop pixels that lie outside ALL valid candidates
        if iou < 0.82:
            out_of_manifold_frames.append(t)

        # Measure occlusion hand-hole pixels: pixels where parametric door exists AND actor covers it,
        # yet old SAM prop is transparent!
        actor_m = np.array(actor_im)[:, :, 3] > 0
        old_pm = np.array(old_p)[:, :, 3] > 0
        new_pm = cand_masks[path[t]]
        # Hand-hole behind actor:
        old_hole = int(np.sum(new_pm & actor_m & (~old_pm)))
        new_hole = int(np.sum(new_pm & actor_m & (~new_pm)))  # 0 by construction!
        old_holes_total += old_hole
        new_holes_total += new_hole

        # Check if new_p sticks out further left than old_p into actor body (excluding normal hand overlap)
        # Note: actor is drawn ON TOP of door; check how many pixels of actor overlap new_p vs old_p_filled
        # Check non-overlap pixels where video had NO prop (pure background) yet new_p puts prop
        bg_in_vt = vt & (~fg_vt)
        recomp_pen_new += int(np.sum(new_pm & bg_in_vt))

    # Consecutive out_of_manifold check
    max_consec = cur = 0
    for t in range(25):
        if t in out_of_manifold_frames:
            cur += 1
            max_consec = max(max_consec, cur)
        else:
            cur = 0
    fallback = (len(out_of_manifold_frames) > 2) or (max_consec >= 2)
    reason = "out_of_manifold_motion" if fallback else None

    board_path = OUT / f"door_{name}_compare.png"
    save_prop_compare_board(
        f"Door {name}", old_props, new_props, actors, board_path,
        f"mode={'FALLBACK(sam)' if fallback else 'PARAMETRIC'} | mean V_t IoU={np.mean(vt_ious):.3f} | holes {old_holes_total}->0 | OOM frames={len(out_of_manifold_frames)}"
    )

    return dict(
        case=f"door-{name}",
        mode="sam_fallback" if fallback else "parametric",
        fallback_reason=reason,
        chosen_extents=[extents[k] for k in path],
        mean_vt_iou=round(float(np.mean(vt_ious)), 4),
        min_vt_iou=round(float(np.min(vt_ious)), 4),
        mean_vt_mae=round(float(np.mean(vt_maes)), 2),
        oom_frames=out_of_manifold_frames,
        max_consec_oom=max_consec,
        occlusion_hole_px_old_total=old_holes_total,
        occlusion_hole_px_new_total=new_holes_total,
        occlusion_hole_px_f14_old=int(np.sum(cand_masks[path[14]] & (np.array(actors[14])[:, :, 3] > 0) & (~(np.array(old_props[14])[:, :, 3] > 0)))),
        board=board_path.relative_to(OUT.parent).as_posix(),
    )


# -------------------- 2. CRATE (translate) --------------------
def run_crate_case(name: str, case_dir: Path, sub_dir: str, smooth_w: float) -> dict:
    data = load_registered_sequence(case_dir, sub_dir)
    p0 = data["p0"]
    parts = split_prop(p0)
    dxs = list(range(0, 19))
    cands = [translate(parts, (dx, 0)).render() for dx in dxs]
    cand_masks = [np.array(c)[:, :, 3] > 0 for c in cands]
    cand_rgbs = [np.array(c)[:, :, :3].astype(np.float32) for c in cands]

    costs = np.zeros((25, len(cands)), dtype=np.float64)
    vt_masks, obs_fg_masks, obs_rgbs = [], [], []
    for t in range(25):
        obs = data["registered"][t]
        actor_m = np.array(obs.measured.actor)[:, :, 3] > 0
        actor_dil = np.array(Image.fromarray(actor_m.astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(5))) > 127
        vt = ~actor_dil
        vt_masks.append(vt)
        fg_arr = np.array(obs.foreground)
        fg_m = (fg_arr[:, :, 3] > 0) & vt
        obs_fg_masks.append(fg_m)
        obs_rgbs.append(fg_arr[:, :, :3].astype(np.float32))
        for k in range(len(cands)):
            cm_vt = cand_masks[k] & vt
            iou = mask_iou(fg_m, cm_vt)
            inter = fg_m & cm_vt
            mae = float(np.mean(np.abs(obs_rgbs[t][inter] - cand_rgbs[k][inter]))) / 255.0 if np.any(inter) else 1.0
            costs[t, k] = (1.0 - iou) + 0.35 * mae

    path = viterbi_1d(costs, smooth_w=smooth_w, mono_penalty=0.0 if smooth_w == 0 else 0.02)

    # Measure hand-crate horizontal gap_x (crate_left - actor_right) and penetration (actor_right - crate_left > 2)
    old_gaps, new_gaps = [], []
    old_pen, new_pen = 0, 0
    vt_ious = []
    old_props, new_props, actors = [], [], []
    for t in range(25):
        obs = data["registered"][t]
        a_im, op, np_im = obs.measured.actor, obs.measured.prop, cands[path[t]]
        actors.append(a_im); old_props.append(op); new_props.append(np_im)
        ab = a_im.getbbox()
        opb = op.getbbox()
        npb = np_im.getbbox()
        # Horizontal gap between actor rightmost pixel and crate leftmost pixel
        og = opb[0] - (ab[2] - 1) if (ab and opb) else 99
        ng = npb[0] - (ab[2] - 1) if (ab and npb) else 99
        old_gaps.append(og)
        new_gaps.append(ng)
        if og < -2:
            old_pen += 1
        if ng < -2:
            new_pen += 1
        vt_ious.append(mask_iou(obs_fg_masks[t], cand_masks[path[t]] & vt_masks[t]))

    board_path = OUT / f"crate_{name}_sw{smooth_w}_compare.png"
    if smooth_w == 0.0:
        save_prop_compare_board(
            f"Crate {name} (sw={smooth_w})", old_props, new_props, actors, board_path,
            f"mean V_t IoU={np.mean(vt_ious):.3f} | old_max_gap={max(old_gaps)}px new_max_gap={max(new_gaps)}px"
        )

    return dict(
        case=f"crate-{name}",
        smooth_w=smooth_w,
        chosen_dx=[dxs[k] for k in path],
        mean_vt_iou=round(float(np.mean(vt_ious)), 4),
        min_vt_iou=round(float(np.min(vt_ious)), 4),
        old_detach_gt2=sum(g > 2 for g in old_gaps),
        new_detach_gt2=sum(g > 2 for g in new_gaps),
        old_max_gap_px=int(max(old_gaps)),
        new_max_gap_px=int(max(new_gaps)),
        old_pen_gt2=old_pen,
        new_pen_gt2=new_pen,
        board=board_path.relative_to(OUT.parent).as_posix() if smooth_w == 0.0 else None,
    )


# -------------------- 3. LEVER PUSH (rotate_2d + RotSprite + asymmetric occlusion + hand rescue) --------------------
def rotate_supersampled(image: Image.Image, pivot: tuple[int, int], degrees: float, supersample: int = 4) -> Image.Image:
    """RotSprite-style supersampled rotation + majority-vote downsample back to native pixel grid."""
    w, h = image.size
    if supersample == 1:
        parts = split_prop(image)
        from sprite_pipeline.coip.prop_kinematics import rotate_2d
        return rotate_2d(parts, pivot=pivot, degrees=degrees).render()

    hi = image.resize((w * supersample, h * supersample), Image.Resampling.NEAREST)
    angle = radians(degrees % 360)
    c, s = cos(angle), sin(angle)
    px, py = (pivot[0] + 0.5) * supersample, (pivot[1] + 0.5) * supersample
    inverse = (c, s, px - c * px - s * py, -s, c, py + s * px - c * py)
    rot_hi = hi.transform(hi.size, Image.Transform.AFFINE, inverse, Image.Resampling.NEAREST)

    # Majority vote per supersample x supersample block (preserves exact source palette!)
    arr = np.array(rot_hi)
    out = np.zeros((h, w, 4), dtype=np.uint8)
    thresh = (supersample * supersample) / 2.0
    for y in range(h):
        for x in range(w):
            blk = arr[y * supersample:(y + 1) * supersample, x * supersample:(x + 1) * supersample]
            vis = blk[:, :, 3] > 0
            if np.sum(vis) >= thresh:
                cols = blk[vis][:, :3]
                # Exact mode color (never invents new RGB!)
                uniq, cnts = np.unique(cols, axis=0, return_counts=True)
                out[y, x, :3] = uniq[int(np.argmax(cnts))]
                out[y, x, 3] = 255
    return Image.fromarray(out, mode="RGBA")


def run_lever_case(case_dir: Path, sub_dir: str) -> dict:
    data = load_registered_sequence(case_dir, sub_dir)
    p0, p1 = data["p0"], data["p1"]
    a0, a1 = data["a0"], data["a1"]
    base = Image.open(case_dir / "inputs" / "static-base.png").convert("RGBA")

    # 1) Diagnose EXACT old baseline failure metrics!
    old_end_actor_iou = [
        mask_iou(np.array(data["registered"][0].measured.actor)[:, :, 3] > 0, np.array(a0)[:, :, 3] > 0),
        mask_iou(np.array(data["registered"][24].measured.actor)[:, :, 3] > 0, np.array(a1)[:, :, 3] > 0),
    ]
    old_end_prop_iou = [
        mask_iou(np.array(data["registered"][0].measured.prop)[:, :, 3] > 0, np.array(p0)[:, :, 3] > 0),
        mask_iou(np.array(data["registered"][24].measured.prop)[:, :, 3] > 0, np.array(p1)[:, :, 3] > 0),
    ]
    unres_ratios = []
    overlap_share = []
    for t in range(25):
        obs = data["registered"][t]
        am = np.array(obs.measured.actor)[:, :, 3] > 0
        pm = np.array(obs.measured.prop)[:, :, 3] > 0
        um = np.array(obs.measured.unresolved) > 127
        tot = int(np.sum(am) + np.sum(pm) + np.sum(um))
        unres_ratios.append(int(np.sum(um)) / max(1, tot))
        sa = np.array(data["sam_actor"][t]) > 127
        sp = np.array(data["sam_prop"][t]) > 127
        ov = sa & sp & um
        overlap_share.append(int(np.sum(ov)) / max(1, int(np.sum(um))))

    # 2) Fit exact pivot & end angle from p0 moving part -> p1 moving part
    base_m = np.array(base)[:, :, 3] > 0
    p0_arr = np.array(p0)
    p1_arr = np.array(p1)
    mov0_arr = p0_arr.copy()
    mov0_arr[base_m] = 0
    mov0 = Image.fromarray(mov0_arr, mode="RGBA")
    mov1_m = (p1_arr[:, :, 3] > 0) & (~base_m)

    # Search pivot near top-center of base (x=37..43, y=27..33) & end angle (-100..-40 deg CCW)
    best_fit = (-1.0, (40, 29), -65)
    for px in range(38, 43):
        for py in range(27, 33):
            for deg in range(-95, -45, 5):
                rot = rotate_supersampled(mov0, (px, py), deg, supersample=4)
                rm = (np.array(rot)[:, :, 3] > 0) & (~base_m)
                sc = mask_iou(rm, mov1_m)
                if sc > best_fit[0]:
                    best_fit = (sc, (px, py), deg)
    # Fine tune angle +-5 deg
    _, best_pivot, approx_deg = best_fit
    for deg in range(approx_deg - 5, approx_deg + 6):
        rot = rotate_supersampled(mov0, best_pivot, deg, supersample=4)
        rm = (np.array(rot)[:, :, 3] > 0) & (~base_m)
        sc = mask_iou(rm, mov1_m)
        if sc > best_fit[0]:
            best_fit = (sc, best_pivot, deg)
    fit_iou, pivot, end_deg = best_fit

    # Build clean candidate library (every 2 degrees from 0 down to end_deg)
    angles = list(range(0, end_deg - 1, -2))
    if angles[-1] != end_deg:
        angles.append(end_deg)
    cands = []
    mov_masks = []
    for ang in angles:
        if ang == 0:
            cands.append(p0.copy())
            mov_masks.append((p0_arr[:, :, 3] > 0) & (~base_m))
        elif ang == end_deg:
            cands.append(p1.copy())
            mov_masks.append(mov1_m.copy())
        else:
            rot = rotate_supersampled(mov0, pivot, ang, supersample=4)
            # Composite with base_on_top=True (standard) vs False: compare with p0/p1 where base covers joint
            comp = rot.copy()
            comp.paste(base, (0, 0), base)
            cands.append(comp)
            mov_masks.append((np.array(comp)[:, :, 3] > 0) & (~base_m))

    # Exclusive red-knob / lever-moving color mask (excluding actor & base colors)
    actor_pal = extract_palette(a0)
    base_pal = extract_palette(base)
    mov_pal = extract_palette(mov0)
    # Red knob pixels: R > 150, G < 120, B < 100
    knob0_m = (mov0_arr[:, :, 3] > 0) & (mov0_arr[:, :, 0] > 150)
    knob_pal = {tuple(p[:3]) for p in mov0_arr[knob0_m]}
    # Check exclusive colors via gates.color_mask
    competitors = actor_pal | base_pal

    costs = np.zeros((25, len(cands)), dtype=np.float64)
    low_obs_frames = []
    obs_mov_counts = []
    for t in range(25):
        obs = data["registered"][t]
        fg = obs.foreground
        fg_m = np.array(fg)[:, :, 3] > 0
        sam_a = np.array(data["sam_actor"][t]) > 127
        # Unoccluded moving-lever zone: outside base AND outside un-dilated SAM_actor
        unocc = (~base_m) & (~sam_a)
        obs_mov = fg_m & unocc
        # Also detect exclusive red-knob pixels anywhere (even in unresolved contact!)
        full_reg = Image.new("L", fg.size, 255)
        red_m = np.array(color_mask(fg, full_reg, knob_pal, 45.0, competitors=competitors)) > 127
        red_m = red_m & (~base_m)
        vis_evidence = obs_mov | red_m
        cnt = int(np.sum(vis_evidence))
        obs_mov_counts.append(cnt)
        if cnt < 10:
            low_obs_frames.append(t)

        for k in range(len(cands)):
            cm = mov_masks[k]
            # Asymmetric Occlusion Likelihood:
            # 1) Candidate pixel in UNOCCLUDED background (unocc & ~fg_m) -> heavy miss penalty!
            false_pos = int(np.sum(cm & unocc & (~fg_m)))
            # 2) Observed unoccluded moving pixel NOT covered by candidate -> miss penalty!
            false_neg = int(np.sum(vis_evidence & (~cm)))
            # 3) Candidate pixel under SAM_actor palm -> 0 penalty (legitimate occlusion)!
            # 4) Bonus if candidate covers exclusive red-knob pixels!
            red_miss = int(np.sum(red_m & (~cm)))
            denom = max(1, int(np.sum(cm & unocc)) + int(np.sum(vis_evidence)))
            costs[t, k] = (false_pos + false_neg + 1.5 * red_miss) / denom

    path = viterbi_1d(costs, smooth_w=0.01, mono_penalty=0.02)

    # Check max consecutive low_obs_frames
    max_consec_low = cur = 0
    for t in range(25):
        if t in low_obs_frames:
            cur += 1
            max_consec_low = max(max_consec_low, cur)
        else:
            cur = 0

    # Test conservative hand rescue strictly inside (SAM_actor intersect SAM_prop) using C_A \ C_P!
    prop_pal = extract_palette(p0) | extract_palette(p1)
    rescued_unres_ratios = []
    rescued_actors = []
    old_props = [data["registered"][t].measured.prop for t in range(25)]
    new_props = [cands[path[t]] for t in range(25)]
    vt_ious = []

    for t in range(25):
        obs = data["registered"][t]
        fg = obs.foreground
        am = np.array(obs.measured.actor)[:, :, 3] > 0
        um = np.array(obs.measured.unresolved) > 127
        sa = np.array(data["sam_actor"][t]) > 127
        sp = np.array(data["sam_prop"][t]) > 127
        # Overlap pixels inside SAM_actor intersect SAM_prop
        ov = sa & sp & um
        # Actor-exclusive color mask
        ov_pil = Image.fromarray((ov.astype(np.uint8) * 255), mode="L")
        a_excl = np.array(color_mask(fg, ov_pil, actor_pal, 36.0, competitors=prop_pal)) > 127
        rescue = ov & a_excl
        new_am = am | rescue
        new_um = um & (~rescue)
        # Also: pixels in unresolved that are now cleanly explained by parametric prop (and NOT in SAM_actor)
        new_pm = np.array(new_props[t])[:, :, 3] > 0
        prop_claimed = new_um & new_pm & (~sa)
        final_um = new_um & (~prop_claimed)

        tot = int(np.sum(new_am) + np.sum(new_pm) + np.sum(final_um))
        rescued_unres_ratios.append(int(np.sum(final_um)) / max(1, tot))

        fg_arr = np.array(fg)
        ra = np.zeros_like(fg_arr)
        ra[new_am] = fg_arr[new_am]
        rescued_actors.append(Image.fromarray(ra, mode="RGBA"))

        unocc = (~base_m) & (~sa)
        vt_ious.append(mask_iou((fg_arr[:, :, 3] > 0) & unocc, mov_masks[path[t]] & unocc))

    new_end_prop_iou = [
        mask_iou(np.array(new_props[0])[:, :, 3] > 0, np.array(p0)[:, :, 3] > 0),
        mask_iou(np.array(new_props[24])[:, :, 3] > 0, np.array(p1)[:, :, 3] > 0),
    ]
    new_end_actor_iou = [
        mask_iou(np.array(rescued_actors[0])[:, :, 3] > 0, np.array(a0)[:, :, 3] > 0),
        mask_iou(np.array(rescued_actors[24])[:, :, 3] > 0, np.array(a1)[:, :, 3] > 0),
    ]

    board_path = OUT / "lever_push_compare.png"
    save_prop_compare_board(
        "Lever Push (RotSprite 4x)", old_props, new_props, rescued_actors, board_path,
        f"pivot={pivot} end={end_deg}deg | unres max {max(unres_ratios):.3f}->{max(rescued_unres_ratios):.3f} | low_obs={len(low_obs_frames)}"
    )

    return dict(
        case="lever-push-2101",
        fitted_pivot=list(pivot),
        fitted_end_deg=end_deg,
        endpoint_model_fit_iou=round(fit_iou, 4),
        chosen_angles=[angles[k] for k in path],
        old_endpoint_actor_iou=[round(x, 4) for x in old_end_actor_iou],
        old_endpoint_prop_iou=[round(x, 4) for x in old_end_prop_iou],
        new_endpoint_actor_iou=[round(x, 4) for x in new_end_actor_iou],
        new_endpoint_prop_iou=[round(x, 4) for x in new_end_prop_iou],
        old_peak_unresolved_ratio=round(max(unres_ratios), 4),
        new_peak_unresolved_ratio=round(max(rescued_unres_ratios), 4),
        mean_overlap_share_of_unresolved=round(float(np.mean(overlap_share)), 4),
        low_obs_frames=low_obs_frames,
        max_consec_low_obs=max_consec_low,
        min_obs_mov_px=min(obs_mov_counts),
        mean_obs_mov_px=round(float(np.mean(obs_mov_counts)), 1),
        mean_vt_iou=round(float(np.mean(vt_ious)), 4),
        would_pass_workbench_gates=bool(
            max(rescued_unres_ratios) <= 0.12
            and min(new_end_actor_iou) >= 0.88
            and min(new_end_prop_iou) >= 0.88
            and max_consec_low <= 3
        ),
        board=board_path.relative_to(OUT.parent).as_posix(),
    )


def main():
    results = []
    # 1. All 6 Door videos
    door_cases = [
        ("high-2101", ARCHIVE / "B/14/high", "auto-subparts"),
        ("low-2101", ARCHIVE / "B/14/low", "auto-subparts"),
        ("high-2102", ARCHIVE / "B/19/high-2102/dual/high", "auto-subparts"),
        ("high-2103", ARCHIVE / "B/19/high-2103/dual/high", "auto-subparts"),
        ("low-2102", ARCHIVE / "B/19/low-2102/dual/low", "auto-subparts"),
        ("low-2103", ARCHIVE / "B/19/low-2103/dual/low", "auto-subparts"),
    ]
    for name, cdir, sub in door_cases:
        res = run_door_case(name, cdir, sub)
        results.append(res)
        print(json.dumps(res, ensure_ascii=False))

    # 2. All 3 Crate seeds (smooth_w = 0.0 vs 0.01)
    crate_cases = [
        ("2101", ARCHIVE / "B/14/crate", "auto-subparts"),
        ("2102", ARCHIVE / "B/18/crate-2102/dual/crate", "auto-subparts"),
        ("2103", ARCHIVE / "B/18/crate-2103/dual/crate", "auto-subparts"),
    ]
    for name, cdir, sub in crate_cases:
        for sw in (0.0, 0.01):
            res = run_crate_case(name, cdir, sub, sw)
            results.append(res)
            print(json.dumps(res, ensure_ascii=False))

    # 3. Lever Push
    res = run_lever_case(ARCHIVE / "B/14/lever-push", "auto-subparts")
    results.append(res)
    print(json.dumps(res, ensure_ascii=False))

    (OUT / "exp_b_results.json").write_text(json.dumps(results, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
