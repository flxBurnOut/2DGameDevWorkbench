"""COIP v2 signal purification, parametric amodal prop reconstruction, and motion-gated actor de-flicker.

Read-only with respect to Pre_Calibration and Post_L1 measured tracks; every result carries
``applied_to_measured_tracks = False`` and full anti-cheating audit metrics.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from math import ceil, cos, radians, sin
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageChops, ImageFilter
from pixel_prop.quantize import oklab

from .backends.tokenhub_video import _observe_key, boundary_foreground
from .dual_track import EntityPalettes, Observation, measure_visible, project_visible, translate_observation
from .gates import color_mask, palette as extract_palette
from .pixelize import _axis_overlaps
from .prop_kinematics import PropParts, hinge_swing, split_prop, translate
from .sam_bridge import VisibleLayers, _binary
from .stage_ops import visible_mask

RGB = tuple[int, int, int]
Size = tuple[int, int]
MotionKind = Literal["translate", "rotate_2d", "hinge_swing", "in_place"]
AxisKind = Literal["vertical", "horizontal"]


# ---------------------------------------------------------------------------
# Shared numeric & image utilities
# ---------------------------------------------------------------------------

def _normalize_palette(colors: Collection[RGB] | np.ndarray) -> tuple[set[RGB], np.ndarray]:
    if isinstance(colors, np.ndarray):
        if colors.ndim != 2 or colors.shape[1] != 3 or colors.shape[0] == 0:
            raise ValueError("c_guard must be a nonempty collection of RGB triples")
        pal_set = {(int(r), int(g), int(b)) for r, g, b in colors}
    else:
        pal_set = set()
        for entry in colors:
            if len(entry) != 3:
                raise ValueError("each RGB entry in c_guard must have 3 channels")
            r, g, b = int(entry[0]), int(entry[1]), int(entry[2])
            if not (0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255):
                raise ValueError("RGB channels must be in 0..255")
            pal_set.add((r, g, b))
    if not pal_set:
        raise ValueError("c_guard must be a nonempty collection of RGB triples")
    pal_arr = np.array(sorted(pal_set), dtype=np.uint8)
    return pal_set, pal_arr


def _min_palette_dist(rgb_arr: np.ndarray, pal_arr: np.ndarray) -> np.ndarray:
    """Exact Euclidean RGB distance from each pixel (N, 3) to nearest color in pal_arr (K, 3)."""
    n = rgb_arr.shape[0]
    out = np.empty(n, dtype=np.float32)
    if n == 0:
        return out
    pal_f = pal_arr.astype(np.float32)
    chunk = 65536
    for i in range(0, n, chunk):
        pts = rgb_arr[i:i + chunk].astype(np.float32)
        d2 = np.sum((pts[:, None, :] - pal_f[None, :, :]) ** 2, axis=2)
        out[i:i + chunk] = np.sqrt(np.min(d2, axis=1))
    return out


def _mask_iou(a: np.ndarray, b: np.ndarray) -> float:
    inter = int(np.sum(a & b))
    union = int(np.sum(a | b))
    if union == 0:
        return 1.0
    return inter / union


def _max_consecutive(indices: Sequence[int]) -> int:
    if not indices:
        return 0
    ordered = sorted(set(indices))
    best = cur = 1
    for prev, nxt in zip(ordered, ordered[1:]):
        if nxt == prev + 1:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 1
    return best


def _stationary_mask(stationary: Image.Image | None, size: Size) -> Image.Image:
    if stationary is None:
        return Image.new("L", size, 0)
    if stationary.size != size:
        raise ValueError("stationary mask must share the stage size")
    if stationary.mode in ("1", "L"):
        return _binary(stationary, size)
    return visible_mask(stationary.convert("RGBA"))


def _shift_observation_exact(obs: Observation, shift_xy: tuple[int, int]) -> Observation:
    """Apply an existing L1 translation without ever refitting. Safe against border clipping."""
    dx, dy = int(shift_xy[0]), int(shift_xy[1])
    if dx == 0 and dy == 0:
        return obs
    try:
        return translate_observation(obs, (dx, dy))
    except ValueError:
        def move_safe(image: Image.Image) -> Image.Image:
            canvas = Image.new(image.mode, image.size)
            canvas.paste(image, (dx, dy))
            return canvas

        m = obs.measured
        return Observation(
            move_safe(obs.foreground),
            VisibleLayers(move_safe(m.actor), move_safe(m.prop), move_safe(m.unresolved)),
        )


# ---------------------------------------------------------------------------
# Module A: Safe HD Signal Purification & Dual-Path Hybrid Projection
# ---------------------------------------------------------------------------

def _find_conserved_bg_mask(
    hd_rgba: Image.Image,
    hd_rgb: np.ndarray,
    bg_rgb: RGB,
    tol: int,
    c_guard_arr: np.ndarray,
    guard_margin: float = 40.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Return (exterior_bg, enclosed_interior_holes_bg) boolean masks at HD resolution.

    A pixel is marked as a verified enclosed background hole iff:
    - max-channel distance to dynamic ``bg_rgb`` <= ``tol``
    - not already reachable from the exterior border
    - Euclidean distance to ``c_guard`` >= ``max(guard_margin, d_bg + 20.0)``
    """
    h, w, _ = hd_rgb.shape
    ext_fg = np.array(boundary_foreground(hd_rgba, bg_rgb, tol)) > 127
    ext_bg = ~ext_fg

    bg = np.array(bg_rgb, dtype=np.int16)
    diff = np.abs(hd_rgb.astype(np.int16) - bg[None, None, :])
    close_bg = np.max(diff, axis=2) <= tol
    cand = close_bg & (~ext_bg)
    if not np.any(cand):
        return ext_bg, np.zeros((h, w), dtype=bool)

    ys, xs = np.nonzero(cand)
    pts = hd_rgb[ys, xs]
    d_bg = np.sqrt(np.sum((pts.astype(np.float32) - bg.astype(np.float32)[None, :]) ** 2, axis=1))
    d_fg = _min_palette_dist(pts, c_guard_arr)
    safe_hole = d_fg >= np.maximum(guard_margin, d_bg + 20.0)

    holes = np.zeros((h, w), dtype=bool)
    holes[ys[safe_hole], xs[safe_hole]] = True
    return ext_bg, holes


def _narrow_band_unmix_hd(
    frame_rgb: np.ndarray,
    fg_mask: np.ndarray,
    bg_rgb: RGB,
    c_guard_arr: np.ndarray,
    *,
    band_px: int = 2,
    alpha_delete_thresh: float = 0.25,
    max_perp_err: float = 28.0,
) -> tuple[np.ndarray, np.ndarray, dict[str, int]]:
    """Narrow-band (1..band_px HD px) local-5x5 + C_guard constrained linear alpha unmixing.

    Guardrails:
    - ``alpha* < alpha_delete_thresh`` -> punch transparent (removes faint background halo)
    - ``alpha_delete_thresh <= alpha* < 0.96`` -> RGB despill only, keep alpha intact
    - Never alters interior pixels outside the narrow background-contact band.
    """
    h, w, _ = frame_rgb.shape
    bg_mask = ~fg_mask
    bg_img = Image.fromarray((bg_mask.astype(np.uint8) * 255), mode="L")
    dilated_bg = np.array(bg_img.filter(ImageFilter.MaxFilter(2 * band_px + 1))) > 127
    rim = fg_mask & dilated_bg
    pure_fg = fg_mask & (~rim)

    out_rgb = frame_rgb.copy()
    out_fg = fg_mask.copy()
    bg_f = np.array(bg_rgb, dtype=np.float32)
    pal_f = c_guard_arr.astype(np.float32)

    ys, xs = np.nonzero(rim)
    punched = 0
    despilled = 0
    skipped = 0

    for y, x in zip(ys, xs):
        obs = frame_rgb[y, x].astype(np.float32)
        d_pal = np.sqrt(np.sum((pal_f - obs[None, :]) ** 2, axis=1))
        if float(np.min(d_pal)) <= 18.0:
            skipped += 1
            continue

        y0, y1 = max(0, y - 2), min(h, y + 3)
        x0, x1 = max(0, x - 2), min(w, x + 3)
        local_mask = pure_fg[y0:y1, x0:x1]
        if np.any(local_mask):
            local_cols = np.unique(frame_rgb[y0:y1, x0:x1][local_mask], axis=0).astype(np.float32)
            # Filter local witnesses so background-contaminated colors cannot impersonate pure foreground.
            d_loc_pal = np.sqrt(np.min(np.sum((local_cols[:, None, :] - pal_f[None, :, :]) ** 2, axis=2), axis=1))
            d_loc_bg = np.sqrt(np.sum((local_cols - bg_f[None, :]) ** 2, axis=1))
            clean_local = local_cols[(d_loc_pal <= 48.0) | (d_loc_pal < d_loc_bg)]
            if len(clean_local) > 0:
                cands = np.vstack([clean_local, pal_f]) if len(clean_local) <= 12 else clean_local
            else:
                cands = pal_f
        else:
            # Thin 1-px feature with no inward pure_fg witness: constrain to C_guard.
            cands = pal_f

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

        if best_err > max_perp_err:
            skipped += 1
            continue

        if best_alpha < alpha_delete_thresh:
            out_fg[y, x] = False
            punched += 1
        elif best_alpha < 0.96:
            out_rgb[y, x] = np.clip(np.round(best_f), 0, 255).astype(np.uint8)
            despilled += 1
        else:
            skipped += 1

    return out_rgb, out_fg, dict(rim_px=int(len(ys)), punched=punched, despilled=despilled, skipped=skipped)


def _apply_medoid_to_full_cells(
    hd_rgba: Image.Image,
    area_projected: Image.Image,
    *,
    full_cov_thresh: float = 0.9,
) -> tuple[Image.Image, int]:
    """Replace RGB on full-coverage (>= 0.9) stage cells with center-core vector medoid.

    Only called when ``min(scale_x, scale_y) >= 3.0``. Never alters alpha or ownership.
    """
    sw, sh = hd_rgba.size
    tw, th = area_projected.size
    if min(sw / tw, sh / th) < 3.0:
        return area_projected, 0

    arr = np.array(hd_rgba.convert("RGBA"))
    out = np.array(area_projected.convert("RGBA"), copy=True)
    cols = _axis_overlaps(sw, tw)
    rows = _axis_overlaps(sh, th)
    full_area = full_cov_thresh * (sw * sh)
    medoid_cells = 0

    for ty, row in enumerate(rows):
        ys = [y for y, _ in row]
        y_ws = [h for _, h in row]
        if len(ys) < 3:
            continue
        for tx, col in enumerate(cols):
            if out[ty, tx, 3] == 0:
                continue
            xs = [x for x, _ in col]
            x_ws = [w for _, w in col]
            if len(xs) < 3:
                continue
            patch = arr[ys[0]:ys[-1] + 1, xs[0]:xs[-1] + 1]
            a_mask = patch[:, :, 3] > 0
            if not np.any(a_mask):
                continue
            w_grid = np.outer(y_ws, x_ws)
            cov_area = int(np.sum(w_grid[a_mask]))
            if cov_area < full_area:
                continue
            core = patch[1:-1, 1:-1]
            core_a = core[:, :, 3] > 0
            if not np.any(core_a):
                continue
            pts = core[core_a][:, :3].astype(np.float32)
            med = np.median(pts, axis=0)
            idx = int(np.argmin(np.sum((pts - med[None, :]) ** 2, axis=1)))
            out[ty, tx, :3] = pts[idx].astype(np.uint8)
            medoid_cells += 1

    return Image.fromarray(out, mode="RGBA"), medoid_cells


def purify_and_project_hd_frame(
    hd_frame: Image.Image,
    actor_sam: Image.Image,
    prop_sam: Image.Image,
    *,
    base_background: RGB,
    base_tolerance: int,
    c_guard: Collection[RGB] | np.ndarray,
    stage_size: Size,
    alpha_delete_thresh: float = 0.25,
    max_perp_err: float = 28.0,
) -> tuple[Observation, dict[str, Any]]:
    """Module A: Adaptive background keying, conserved interior hole punching, narrow-band
    alpha unmixing (0.25 thin-wire guardrail), and dual-path hybrid stage projection.
    """
    if len(stage_size) != 2 or any(type(v) is not int or v < 1 for v in stage_size):
        raise ValueError("stage_size requires two positive integers")
    if len(base_background) != 3 or any(
        isinstance(c, bool) or not isinstance(c, (int, np.integer)) or not 0 <= int(c) <= 255
        for c in base_background
    ):
        raise ValueError("base_background must be an RGB byte triple")
    if type(base_tolerance) is not int or not 0 <= base_tolerance <= 255:
        raise ValueError("base_tolerance must be an integer in 0..255")

    base_bg: RGB = (int(base_background[0]), int(base_background[1]), int(base_background[2]))
    c_guard_set, c_guard_arr = _normalize_palette(c_guard)

    hd = hd_frame.convert("RGBA")
    hd_arr = np.array(hd, dtype=np.uint8)
    hd_rgb = hd_arr[:, :, :3]
    hd_alpha = hd_arr[:, :, 3]
    a_bin = _binary(actor_sam, hd.size)
    p_bin = _binary(prop_sam, hd.size)
    a_raw = np.array(a_bin) > 127
    p_raw = np.array(p_bin) > 127

    # 1. Dynamic per-frame background observation (fallback cleanly if not separated)
    obs_key = _observe_key(hd, c_guard_set, base_tolerance, masked=False, adaptive=True)
    used_adaptive = obs_key.status == "separated" and obs_key.border_rgb is not None
    witness_fallback_sam_union = False

    # 2. Exterior keying + conservative enclosed interior holes
    if used_adaptive:
        bg_use: RGB = obs_key.border_rgb
        tol_use: int = int(obs_key.safe_tolerance)
        ext_bg, holes_bg = _find_conserved_bg_mask(hd, hd_rgb, bg_use, tol_use, c_guard_arr)
        fg_clean = ~(ext_bg | holes_bg)
    else:
        base_ext_fg = np.array(boundary_foreground(hd, base_bg, int(base_tolerance))) > 127
        base_ext_bg = ~base_ext_fg
        perim_total = 2 * (hd.width + hd.height) - 4
        perim_bg = (
            int(np.sum(base_ext_bg[0, :]))
            + int(np.sum(base_ext_bg[-1, :]))
            + int(np.sum(base_ext_bg[1:-1, 0]))
            + int(np.sum(base_ext_bg[1:-1, -1]))
        )
        base_border_support = perim_bg / max(1, perim_total)
        if base_border_support >= 0.5:
            bg_use = base_bg
            tol_use = int(base_tolerance)
            ext_bg, holes_bg = _find_conserved_bg_mask(hd, hd_rgb, bg_use, tol_use, c_guard_arr)
            fg_clean = ~(ext_bg | holes_bg)
        else:
            # Video background drifted away from static base_bg AND lost full separation:
            # fall back witness to SAM union instead of flooding the entire frame into unresolved.
            witness_fallback_sam_union = True
            if obs_key.border_rgb is not None and int(obs_key.safe_tolerance) >= 8:
                bg_use = obs_key.border_rgb
                tol_use = int(obs_key.safe_tolerance)
            else:
                bg_use = base_bg
                tol_use = int(base_tolerance)
            _, holes_bg = _find_conserved_bg_mask(hd, hd_rgb, bg_use, tol_use, c_guard_arr)
            fg_clean = (a_raw | p_raw) & (~holes_bg)

    # Synchronously subtract verified enclosed background holes from witness AND SAM masks
    sam_actor_holes = int(np.sum(a_raw & holes_bg))
    sam_prop_holes = int(np.sum(p_raw & holes_bg))
    a_arr = a_raw & (~holes_bg)
    p_arr = p_raw & (~holes_bg)

    # 3. Narrow-band (1..min(2, ceil(scale/2)) HD px) local-5x5 + C_guard linear alpha unmixing
    fg_union = a_arr | p_arr | fg_clean
    scale_x = hd.width / stage_size[0]
    scale_y = hd.height / stage_size[1]
    scale = min(scale_x, scale_y)
    band_px = max(1, min(2, ceil(scale / 2.0)))

    unmixed_rgb, unmixed_fg, ustats = _narrow_band_unmix_hd(
        hd_rgb,
        fg_union,
        bg_use,
        c_guard_arr,
        band_px=band_px,
        alpha_delete_thresh=alpha_delete_thresh,
        max_perp_err=max_perp_err,
    )

    punched_mask = fg_union & (~unmixed_fg)
    a_arr = a_arr & (~punched_mask)
    p_arr = p_arr & (~punched_mask)
    w_arr = fg_clean & (~punched_mask)

    clean_hd = Image.fromarray(np.dstack([unmixed_rgb, hd_alpha]), mode="RGBA")
    a_pil = Image.fromarray(a_arr.astype(np.uint8) * 255, mode="L")
    p_pil = Image.fromarray(p_arr.astype(np.uint8) * 255, mode="L")
    w_pil = Image.fromarray(w_arr.astype(np.uint8) * 255, mode="L")

    # 4. Dual-path hybrid projection: exact _area_sample for alpha & ownership;
    #    center-core vector medoid RGB only on full-coverage (>= 0.9) cells when scale >= 3.0.
    measured_hd = measure_visible(clean_hd, a_pil, p_pil, w_pil)
    proj = project_visible(measured_hd, stage_size)

    use_medoid = scale >= 3.0
    if use_medoid:
        fg_out, fg_med = _apply_medoid_to_full_cells(measured_hd.foreground, proj.foreground)
        actor_out, actor_med = _apply_medoid_to_full_cells(measured_hd.measured.actor, proj.measured.actor)
        prop_out, prop_med = _apply_medoid_to_full_cells(measured_hd.measured.prop, proj.measured.prop)
        # Preserve exact Observation RGB consistency between foreground and exclusive actor/prop planes.
        am = visible_mask(proj.measured.actor)
        pm = visible_mask(proj.measured.prop)
        fg_out = Image.composite(actor_out, fg_out, am)
        fg_out = Image.composite(prop_out, fg_out, pm)
        result_obs = Observation(
            fg_out,
            VisibleLayers(actor_out, prop_out, proj.measured.unresolved),
        )
    else:
        fg_med = actor_med = prop_med = 0
        result_obs = proj

    stats: dict[str, Any] = {
        "background_used": [int(c) for c in bg_use],
        "tolerance_used": int(tol_use),
        "adaptive_status": str(obs_key.status),
        "used_adaptive_key": bool(used_adaptive),
        "witness_fallback_sam_union": bool(witness_fallback_sam_union),
        "drift_rgb_max": int(max(abs(a - b) for a, b in zip(bg_use, base_bg))),
        "holes_punched_hd": int(np.sum(holes_bg)),
        "sam_actor_holes_punched_hd": sam_actor_holes,
        "sam_prop_holes_punched_hd": sam_prop_holes,
        "rim_px": int(ustats["rim_px"]),
        "unmix_punched_hd": int(ustats["punched"]),
        "unmix_despilled_hd": int(ustats["despilled"]),
        "unmix_skipped_hd": int(ustats["skipped"]),
        "band_px": int(band_px),
        "medoid_enabled": bool(use_medoid),
        "medoid_cells": {
            "foreground": int(fg_med),
            "actor": int(actor_med),
            "prop": int(prop_med),
        },
    }
    return result_obs, stats


# ---------------------------------------------------------------------------
# Module B: COIP-01 Parametric Amodal Prop Reconstruction
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class KinematicPropResult:
    mode: Literal["parametric", "sam_fallback"]
    fallback_reason: str | None
    props: tuple[Image.Image, ...]
    theta_path: tuple[int | float | tuple[int, int], ...]
    vt_iou_per_frame: tuple[float, ...]
    vt_mae_per_frame: tuple[float, ...]
    mean_vt_iou: float
    min_vt_iou: float
    mean_vt_mae: float
    oom_frames: tuple[int, ...]
    max_consec_oom: int
    bridged_low_obs_frames: tuple[int, ...]
    max_consec_low_obs: int
    occlusion_hole_px_old_total: int
    occlusion_hole_px_new_total: int
    occlusion_hole_reduction: int
    recomposited_coupling_delta: dict[str, Any]
    applied_to_measured_tracks: Literal[False] = field(default=False, init=False)


def _viterbi_1d(cost_matrix: np.ndarray, *, smooth_w: float = 0.02, mono_penalty: float = 0.05) -> list[int]:
    """1D Viterbi DP over T frames x K ordered candidates."""
    t_len, k_len = cost_matrix.shape
    if t_len == 0 or k_len == 0:
        raise ValueError("empty cost matrix for 1D Viterbi")
    if k_len == 1:
        return [0] * t_len
    dp = np.zeros((t_len, k_len), dtype=np.float64)
    back = np.zeros((t_len, k_len), dtype=np.int32)
    dp[0] = cost_matrix[0]
    idx = np.arange(k_len)
    for t in range(1, t_len):
        prev = dp[t - 1]
        for k in range(k_len):
            jump = np.abs(k - idx)
            backward = np.maximum(0, idx - k)
            total = prev + smooth_w * jump + mono_penalty * backward
            best_p = int(np.argmin(total))
            dp[t, k] = cost_matrix[t, k] + total[best_p]
            back[t, k] = best_p
    path = [0] * t_len
    path[-1] = int(np.argmin(dp[-1]))
    for t in range(t_len - 2, -1, -1):
        path[t] = int(back[t + 1, path[t + 1]])
    return path


def _rotate_supersampled(
    image: Image.Image,
    pivot: tuple[int, int],
    degrees: float,
    *,
    supersample: int = 4,
) -> Image.Image:
    """RotSprite-style 4x supersampled rotation + majority-vote downsample (palette-preserving)."""
    w, h = image.size
    hi = image.resize((w * supersample, h * supersample), Image.Resampling.NEAREST)
    angle = radians(degrees % 360)
    c, s = cos(angle), sin(angle)
    px, py = (pivot[0] + 0.5) * supersample, (pivot[1] + 0.5) * supersample
    inverse = (c, s, px - c * px - s * py, -s, c, py + s * px - c * py)
    rot_hi = hi.transform(hi.size, Image.Transform.AFFINE, inverse, Image.Resampling.NEAREST)

    arr = np.array(rot_hi, dtype=np.uint8)
    blocks = (
        arr.reshape(h, supersample, w, supersample, 4)
        .transpose(0, 2, 1, 3, 4)
        .reshape(h, w, supersample * supersample, 4)
    )
    vis_cnt = np.sum(blocks[:, :, :, 3] > 0, axis=2)
    thresh = (supersample * supersample) / 2.0
    out = np.zeros((h, w, 4), dtype=np.uint8)
    ys, xs = np.nonzero(vis_cnt >= thresh)
    for y, x in zip(ys, xs):
        blk = blocks[y, x]
        cols = blk[blk[:, 3] > 0][:, :3]
        uniq, cnts = np.unique(cols, axis=0, return_counts=True)
        out[y, x, :3] = uniq[int(np.argmax(cnts))]
        out[y, x, 3] = 255
    return Image.fromarray(out, mode="RGBA")


def _build_translate_candidates(
    p0: Image.Image,
    p1: Image.Image,
    base_mask_p0: Image.Image,
    *,
    amount: int,
    amount_y: int,
    base_on_top: bool,
) -> tuple[list[tuple[int, int]], list[Image.Image]]:
    has_base = base_mask_p0.getbbox() is not None
    parts = (
        split_prop(p0, base=base_mask_p0, base_on_top=base_on_top)
        if has_base
        else split_prop(p0, base_on_top=base_on_top)
    )
    n_steps = max(abs(amount), abs(amount_y))
    deltas: list[tuple[int, int]] = []
    for s in range(0, n_steps + 1):
        dx = round(amount * s / n_steps)
        dy = round(amount_y * s / n_steps)
        pt = (int(dx), int(dy))
        if not deltas or deltas[-1] != pt:
            deltas.append(pt)
    if deltas[-1] != (amount, amount_y):
        deltas.append((amount, amount_y))

    thetas: list[tuple[int, int]] = []
    cands: list[Image.Image] = []
    for delta in deltas:
        if delta == (0, 0):
            thetas.append(delta)
            cands.append(p0.copy())
        elif delta == (amount, amount_y):
            thetas.append(delta)
            cands.append(p1.copy())
        else:
            try:
                moved = translate(parts, delta)
                thetas.append(delta)
                cands.append(moved.render())
            except ValueError:
                continue
    return thetas, cands


def _build_hinge_candidates(
    p0: Image.Image,
    p1: Image.Image,
    stationary_mask: Image.Image,
    *,
    pivot: tuple[int, int] | None,
    amount: int,
    axis: AxisKind,
    tip_inset: int,
    base_on_top: bool,
) -> tuple[list[int], list[Image.Image]]:
    size = p0.size
    vis0 = visible_mask(p0)
    vis1 = visible_mask(p1)
    base0 = ImageChops.darker(stationary_mask, vis0)
    base1 = ImageChops.darker(stationary_mask, vis1)
    body0 = ImageChops.subtract(vis0, base0)
    body1 = ImageChops.subtract(vis1, base1)

    axis_idx = 0 if axis == "vertical" else 1
    stat_box = stationary_mask.getbbox()
    stat_span = (stat_box[axis_idx], stat_box[axis_idx + 2]) if stat_box is not None else None
    if pivot is not None:
        pivot_coord = int(pivot[axis_idx])
    else:
        if stat_span is not None:
            pivot_coord = stat_span[1] - 1 if amount >= 0 else stat_span[0]
        else:
            ref_box = body0.getbbox() or body1.getbbox()
            if ref_box is None:
                return [0, amount], [p0.copy(), p1.copy()]
            pivot_coord = ref_box[axis_idx] if amount >= 0 else ref_box[axis_idx + 2] - 1

    if stat_span is not None and (stat_span[0] - 1 <= pivot_coord <= stat_span[1]):
        hinge_lo, hinge_hi = stat_span[0], stat_span[1] - 1
    else:
        hinge_lo = hinge_hi = pivot_coord

    def body_span(body_mask: Image.Image) -> tuple[int, int] | None:
        bb = body_mask.getbbox()
        if bb is None:
            return None
        return bb[axis_idx], bb[axis_idx + 2]

    span0 = body_span(body0)
    span1 = body_span(body1)

    def signed_extent(span: tuple[int, int] | None, p_coord: int = pivot_coord) -> int:
        if span is None:
            return 0
        lo, hi = span
        far = lo if abs(p_coord - lo) > abs(hi - 1 - p_coord) else hi - 1
        return far - p_coord

    start_ext = signed_extent(span0)
    target_ext = amount if amount != 0 else signed_extent(span1)

    # Pick the widest valid donor whose moving body meets or adjoins the hinge jamb.
    donor_options: list[tuple[int, int, Image.Image, Image.Image, Image.Image, tuple[int, int]]] = []
    for img, bm, body_m, sp in ((p1, base1, body1, span1), (p0, base0, body0, span0)):
        if sp is not None and (sp[0] - 1 <= hinge_hi and hinge_lo <= sp[1]):
            if sp[0] - 1 <= pivot_coord <= sp[1]:
                donor_pivot = pivot_coord
            elif sp[0] > pivot_coord:
                donor_pivot = sp[0] - 1
            else:
                donor_pivot = sp[1]
            donor_options.append((sp[1] - sp[0], donor_pivot, img, bm, body_m, sp))
    donor_options.sort(key=lambda item: item[0], reverse=True)

    thetas: list[int] = [int(start_ext)]
    cands: list[Image.Image] = [p0.copy()]

    if donor_options and target_ext != 0:
        _, donor_pivot, donor_img, donor_base, donor_body, donor_sp = donor_options[0]
        parts = (
            split_prop(donor_img, base=donor_base, body=donor_body, base_on_top=base_on_top)
            if donor_base.getbbox()
            else split_prop(donor_img, base_on_top=base_on_top)
        )
        donor_start_ext = signed_extent(span0, donor_pivot)
        if target_ext > 0 and donor_sp[1] - 1 > donor_pivot:
            donor_target_ext = donor_sp[1] - 1 - donor_pivot
        elif target_ext < 0 and donor_sp[0] < donor_pivot:
            donor_target_ext = donor_sp[0] - donor_pivot
        else:
            donor_target_ext = target_ext
        sign = 1 if donor_target_ext > 0 else -1
        if donor_start_ext * donor_target_ext > 0 and abs(donor_start_ext) < abs(donor_target_ext):
            inter_extents = list(range(donor_start_ext + sign, donor_target_ext, sign))
        elif donor_start_ext * donor_target_ext > 0 and abs(donor_start_ext) > abs(donor_target_ext):
            inter_extents = list(range(donor_start_ext - sign, donor_target_ext, -sign))
        else:
            # Closed state sits at or opposite the opening side: sweep strictly in the valid opening sign.
            min_w = 3
            if abs(donor_target_ext) > min_w:
                inter_extents = list(range(sign * min_w, donor_target_ext, sign))
            else:
                inter_extents = []

        for ext in inter_extents:
            if ext == 0:
                continue
            try:
                swung = hinge_swing(parts, pivot=donor_pivot, extent=ext, axis=axis, tip_inset=tip_inset)
                thetas.append(int(ext))
                cands.append(swung.render())
            except ValueError:
                continue

    if target_ext != start_ext or len(cands) == 1:
        thetas.append(int(target_ext))
        cands.append(p1.copy())
    return thetas, cands


def _build_rotate_candidates(
    p0: Image.Image,
    p1: Image.Image,
    stationary_mask: Image.Image,
    *,
    pivot: tuple[int, int] | None,
    amount: int,
    base_on_top: bool,
) -> tuple[list[int], list[Image.Image], list[np.ndarray], np.ndarray, Image.Image, Image.Image]:
    p0_arr = np.array(p0, dtype=np.uint8)
    p1_arr = np.array(p1, dtype=np.uint8)
    base_m = (np.array(stationary_mask) > 127) & (p0_arr[:, :, 3] > 0)

    mov0_arr = p0_arr.copy()
    mov0_arr[base_m] = 0
    mov0 = Image.fromarray(mov0_arr, mode="RGBA")

    base_arr = p0_arr.copy()
    base_arr[~base_m] = 0
    base_img = Image.fromarray(base_arr, mode="RGBA")

    mov0_m = (p0_arr[:, :, 3] > 0) & (~base_m)
    mov1_m = (p1_arr[:, :, 3] > 0) & (~base_m)

    if pivot is not None:
        pivot_xy = (int(pivot[0]), int(pivot[1]))
    else:
        mb = mov0.getbbox() or p0.getbbox()
        if mb is None:
            pivot_xy = (0, 0)
        else:
            pivot_xy = (mb[0] if amount >= 0 else mb[2] - 1, mb[3] - 1)

    step = 2 if amount > 0 else -2
    angles = list(range(0, amount, step))
    if not angles or angles[-1] != amount:
        angles.append(int(amount))

    cands: list[Image.Image] = []
    mov_masks: list[np.ndarray] = []
    for ang in angles:
        if ang == 0:
            cands.append(p0.copy())
            mov_masks.append(mov0_m.copy())
        elif ang == amount:
            cands.append(p1.copy())
            mov_masks.append(mov1_m.copy())
        else:
            rot = _rotate_supersampled(mov0, pivot_xy, float(ang), supersample=4)
            if base_on_top:
                comp = rot.copy()
                comp.paste(base_img, (0, 0), base_img)
            else:
                comp = base_img.copy()
                comp.paste(rot, (0, 0), rot)
            cands.append(comp)
            mov_masks.append((np.array(comp)[:, :, 3] > 0) & (~base_m))
    return angles, cands, mov_masks, base_m, mov0, base_img


def _signed_coupling_gap(
    actor_im: Image.Image,
    prop_im: Image.Image,
    *,
    amount: int,
    amount_y: int,
) -> int | None:
    ab = actor_im.getbbox()
    pb = prop_im.getbbox()
    if ab is None or pb is None:
        return None
    if abs(amount) >= abs(amount_y):
        if amount >= 0:
            return int(pb[0] - (ab[2] - 1))
        return int(ab[0] - (pb[2] - 1))
    if amount_y >= 0:
        return int(pb[1] - (ab[3] - 1))
    return int(ab[1] - (pb[3] - 1))


def reconstruct_kinematic_prop(
    registered: Sequence[Observation],
    *,
    a0: Image.Image,
    p0: Image.Image,
    p1: Image.Image,
    stationary: Image.Image | None,
    motion: MotionKind,
    pivot: tuple[int, int] | None,
    amount: int,
    amount_y: int = 0,
    axis: AxisKind = "vertical",
    tip_inset: int = 0,
    base_on_top: bool = True,
    oom_iou_thresh: float = 0.82,
    max_oom_ratio: float = 0.10,
    max_consec_oom: int = 2,
) -> KinematicPropResult:
    """Module B (COIP-01): Parametric non-modal prop reconstruction with whole-sequence honest fallback.

    Never performs linear brightness interpolation for ``in_place`` props, never mixes
    parametric and SAM frames per-frame, and never subtracts the prop from the actor track.
    """
    if not registered:
        raise ValueError("registered observation sequence cannot be empty")
    if motion not in ("translate", "rotate_2d", "hinge_swing", "in_place"):
        raise ValueError(f"unsupported motion primitive: {motion!r}")

    a0_rgba = a0.convert("RGBA")
    p0_rgba = p0.convert("RGBA")
    p1_rgba = p1.convert("RGBA")
    stage_size = p0_rgba.size
    if a0_rgba.size != stage_size or p1_rgba.size != stage_size:
        raise ValueError("a0, p0, p1 must share one stage size")
    if any(obs.foreground.size != stage_size for obs in registered):
        raise ValueError("registered observations must match stage size")

    n_frames = len(registered)
    old_props = tuple(obs.measured.prop for obs in registered)
    actors = [obs.measured.actor for obs in registered]

    # Guardrail: in_place or zero motion -> immediate honest fallback (zero brightness interpolation!)
    if motion == "in_place" or (amount == 0 and amount_y == 0):
        return KinematicPropResult(
            mode="sam_fallback",
            fallback_reason="in_place_no_kinematics",
            props=old_props,
            theta_path=tuple(0 for _ in range(n_frames)),
            vt_iou_per_frame=tuple(1.0 for _ in range(n_frames)),
            vt_mae_per_frame=tuple(0.0 for _ in range(n_frames)),
            mean_vt_iou=1.0,
            min_vt_iou=1.0,
            mean_vt_mae=0.0,
            oom_frames=(),
            max_consec_oom=0,
            bridged_low_obs_frames=(),
            max_consec_low_obs=0,
            occlusion_hole_px_old_total=0,
            occlusion_hole_px_new_total=0,
            occlusion_hole_reduction=0,
            recomposited_coupling_delta={
                "old_detach_gt2": 0,
                "new_detach_gt2": 0,
                "delta_detach_gt2": 0,
                "old_pen_gt2": 0,
                "new_pen_gt2": 0,
                "delta_pen_gt2": 0,
                "old_max_gap_px": None,
                "new_max_gap_px": None,
                "delta_max_gap_px": 0,
                "old_bg_intrusion_px_total": 0,
                "new_bg_intrusion_px_total": 0,
                "delta_bg_intrusion_px": 0,
                "coupling_regression": False,
            },
        )

    stat_mask = _stationary_mask(stationary, stage_size)
    base_mask_p0 = ImageChops.darker(stat_mask, visible_mask(p0_rgba))

    # Precompute per-frame unoccluded zone V_t (excluding 2 px dilated actor mask)
    vt_masks: list[np.ndarray] = []
    actor_masks: list[np.ndarray] = []
    obs_fg_vt_masks: list[np.ndarray] = []
    obs_rgbs: list[np.ndarray] = []
    for obs in registered:
        am = np.array(obs.measured.actor)[:, :, 3] > 0
        actor_masks.append(am)
        actor_dil = np.array(
            Image.fromarray(am.astype(np.uint8) * 255, mode="L").filter(ImageFilter.MaxFilter(5))
        ) > 127
        vt = ~actor_dil
        vt_masks.append(vt)
        fg_arr = np.array(obs.foreground)
        obs_fg_vt_masks.append((fg_arr[:, :, 3] > 0) & vt)
        obs_rgbs.append(fg_arr[:, :, :3].astype(np.float32))

    # Build candidate library and solve 1D Viterbi trajectory
    low_obs_frames: list[int] = []

    if motion == "translate":
        thetas, cands = _build_translate_candidates(
            p0_rgba, p1_rgba, base_mask_p0, amount=amount, amount_y=amount_y, base_on_top=base_on_top
        )
        cand_masks = [np.array(c)[:, :, 3] > 0 for c in cands]
        cand_rgbs = [np.array(c)[:, :, :3].astype(np.float32) for c in cands]
        costs = np.zeros((n_frames, len(cands)), dtype=np.float64)
        for t in range(n_frames):
            vt = vt_masks[t]
            fg_m = obs_fg_vt_masks[t]
            for k in range(len(cands)):
                cm_vt = cand_masks[k] & vt
                iou = _mask_iou(fg_m, cm_vt)
                inter = fg_m & cm_vt
                if np.any(inter):
                    rgb_err = float(np.mean(np.abs(obs_rgbs[t][inter] - cand_rgbs[k][inter]))) / 255.0
                else:
                    rgb_err = 0.0 if (not np.any(fg_m) and not np.any(cm_vt)) else 1.0
                costs[t, k] = (1.0 - iou) + 0.35 * rgb_err
        path = _viterbi_1d(costs, smooth_w=0.0, mono_penalty=0.0)

    elif motion == "hinge_swing":
        thetas, cands = _build_hinge_candidates(
            p0_rgba,
            p1_rgba,
            stat_mask,
            pivot=pivot,
            amount=amount,
            axis=axis,
            tip_inset=tip_inset,
            base_on_top=base_on_top,
        )
        cand_masks = [np.array(c)[:, :, 3] > 0 for c in cands]
        cand_rgbs = [np.array(c)[:, :, :3].astype(np.float32) for c in cands]
        costs = np.zeros((n_frames, len(cands)), dtype=np.float64)
        for t in range(n_frames):
            vt = vt_masks[t]
            fg_m = obs_fg_vt_masks[t]
            for k in range(len(cands)):
                cm_vt = cand_masks[k] & vt
                iou = _mask_iou(fg_m, cm_vt)
                inter = fg_m & cm_vt
                if np.any(inter):
                    rgb_err = float(np.mean(np.abs(obs_rgbs[t][inter] - cand_rgbs[k][inter]))) / 255.0
                else:
                    rgb_err = 0.0 if (not np.any(fg_m) and not np.any(cm_vt)) else 1.0
                costs[t, k] = (1.0 - iou) + 0.35 * rgb_err
        path = _viterbi_1d(costs, smooth_w=0.015, mono_penalty=0.04)

    else:  # rotate_2d
        thetas, cands, mov_masks, base_m, mov0, base_img = _build_rotate_candidates(
            p0_rgba, p1_rgba, stat_mask, pivot=pivot, amount=amount, base_on_top=base_on_top
        )
        cand_masks = [np.array(c)[:, :, 3] > 0 for c in cands]
        cand_rgbs = [np.array(c)[:, :, :3].astype(np.float32) for c in cands]

        actor_pal = extract_palette(a0_rgba)
        base_pal = extract_palette(base_img) if np.any(base_m) else set()
        mov_pal = extract_palette(mov0)
        competitors = actor_pal | base_pal
        excl_mov_colors = mov_pal - competitors
        full_reg = Image.new("L", stage_size, 255)
        min_obs_px = max(4, min(10, int(0.15 * max(1, int(np.sum(mov_masks[0]))))))

        costs = np.zeros((n_frames, len(cands)), dtype=np.float64)
        for t in range(n_frames):
            fg = registered[t].foreground
            fg_m = np.array(fg)[:, :, 3] > 0
            am = actor_masks[t]
            unocc = (~base_m) & (~am)
            obs_mov = fg_m & unocc
            if excl_mov_colors:
                excl_m = (
                    np.array(color_mask(fg, full_reg, excl_mov_colors, 45.0, competitors=competitors)) > 127
                ) & (~base_m)
            else:
                excl_m = np.zeros_like(fg_m)
            vis_evidence = obs_mov | excl_m
            obs_cnt = int(np.sum(vis_evidence))
            if obs_cnt < min_obs_px:
                low_obs_frames.append(t)

            for k in range(len(cands)):
                cm = mov_masks[k]
                false_pos = int(np.sum(cm & unocc & (~fg_m)))
                false_neg = int(np.sum(vis_evidence & (~cm)))
                excl_miss = int(np.sum(excl_m & (~cm)))
                denom = max(1, int(np.sum(cm & unocc)) + int(np.sum(vis_evidence)))
                costs[t, k] = (false_pos + false_neg + 1.5 * excl_miss) / denom

        path = _viterbi_1d(costs, smooth_w=0.01, mono_penalty=0.02)

    # Evaluate per-frame V_t fidelity, OOM frames, occlusion holes, and coupling deltas
    chosen_props = tuple(cands[k] for k in path)
    chosen_thetas = tuple(thetas[k] for k in path)
    low_obs_set = set(low_obs_frames)

    vt_ious: list[float] = []
    vt_maes: list[float] = []
    oom_frames: list[int] = []
    old_holes_total = 0
    old_bg_intrusion = 0
    cand_bg_intrusion = 0
    old_gaps: list[int] = []
    cand_gaps: list[int] = []

    for t in range(n_frames):
        vt = vt_masks[t]
        fg_vt = obs_fg_vt_masks[t]
        cm_vt = cand_masks[path[t]] & vt
        iou = _mask_iou(fg_vt, cm_vt)
        inter = fg_vt & cm_vt
        if np.any(inter):
            mae = float(np.mean(np.abs(obs_rgbs[t][inter] - cand_rgbs[path[t]][inter])))
        else:
            mae = 0.0 if (not np.any(fg_vt) and not np.any(cm_vt)) else 255.0
        vt_ious.append(iou)
        vt_maes.append(mae)

        if t not in low_obs_set and iou < oom_iou_thresh:
            oom_frames.append(t)

        am = actor_masks[t]
        old_pm = np.array(old_props[t])[:, :, 3] > 0
        new_pm = cand_masks[path[t]]
        old_holes_total += int(np.sum(new_pm & am & (~old_pm)))

        bg_in_vt = vt & (~fg_vt)
        old_bg_intrusion += int(np.sum(old_pm & bg_in_vt))
        cand_bg_intrusion += int(np.sum(new_pm & bg_in_vt))

        og = _signed_coupling_gap(actors[t], old_props[t], amount=amount, amount_y=amount_y)
        ng = _signed_coupling_gap(actors[t], chosen_props[t], amount=amount, amount_y=amount_y)
        if og is not None:
            old_gaps.append(og)
        if ng is not None:
            cand_gaps.append(ng)

    max_consec_oom_actual = _max_consecutive(oom_frames)
    max_consec_low_actual = _max_consecutive(low_obs_frames)
    oom_ratio = len(oom_frames) / n_frames
    low_obs_ratio = len(low_obs_frames) / n_frames

    old_detach_gt2 = sum(g > 2 for g in old_gaps)
    cand_detach_gt2 = sum(g > 2 for g in cand_gaps)
    old_pen_gt2 = sum(g < -2 for g in old_gaps)
    cand_pen_gt2 = sum(g < -2 for g in cand_gaps)
    old_max_gap = int(max(old_gaps)) if old_gaps else None
    cand_max_gap = int(max(cand_gaps)) if cand_gaps else None

    # Whole-sequence honest fallback decision (NEVER mix parametric & SAM per frame!)
    fallback_reason: str | None = None
    coupling_regression = False

    if (oom_ratio > max_oom_ratio) or (max_consec_oom_actual >= max_consec_oom):
        fallback_reason = "out_of_manifold_motion"
    elif motion == "rotate_2d" and (max_consec_low_actual > 3 or low_obs_ratio > 0.15):
        fallback_reason = "low_observability_exceeded"
    elif motion == "translate" and (cand_detach_gt2 > old_detach_gt2 or cand_pen_gt2 > old_pen_gt2):
        fallback_reason = "coupling_regression"
        coupling_regression = True

    if fallback_reason is not None:
        delivered_props = old_props
        mode: Literal["parametric", "sam_fallback"] = "sam_fallback"
        new_holes_total = old_holes_total
        hole_reduction = 0
        delivered_detach = old_detach_gt2
        delivered_pen = old_pen_gt2
        delivered_max_gap = old_max_gap
        delivered_bg_intrusion = old_bg_intrusion
    else:
        delivered_props = chosen_props
        mode = "parametric"
        new_holes_total = 0
        hole_reduction = old_holes_total
        delivered_detach = cand_detach_gt2
        delivered_pen = cand_pen_gt2
        delivered_max_gap = cand_max_gap
        delivered_bg_intrusion = cand_bg_intrusion

    coupling_delta: dict[str, Any] = {
        "old_detach_gt2": int(old_detach_gt2),
        "new_detach_gt2": int(delivered_detach),
        "delta_detach_gt2": int(delivered_detach - old_detach_gt2),
        "old_pen_gt2": int(old_pen_gt2),
        "new_pen_gt2": int(delivered_pen),
        "delta_pen_gt2": int(delivered_pen - old_pen_gt2),
        "old_max_gap_px": old_max_gap,
        "new_max_gap_px": delivered_max_gap,
        "delta_max_gap_px": (
            int(delivered_max_gap - old_max_gap)
            if (delivered_max_gap is not None and old_max_gap is not None)
            else 0
        ),
        "old_bg_intrusion_px_total": int(old_bg_intrusion),
        "new_bg_intrusion_px_total": int(delivered_bg_intrusion),
        "delta_bg_intrusion_px": int(delivered_bg_intrusion - old_bg_intrusion),
        "coupling_regression": bool(coupling_regression),
    }
    if coupling_regression:
        coupling_delta["candidate_delta_detach_gt2"] = int(cand_detach_gt2 - old_detach_gt2)
        coupling_delta["candidate_delta_pen_gt2"] = int(cand_pen_gt2 - old_pen_gt2)

    return KinematicPropResult(
        mode=mode,
        fallback_reason=fallback_reason,
        props=delivered_props,
        theta_path=chosen_thetas,
        vt_iou_per_frame=tuple(round(float(v), 6) for v in vt_ious),
        vt_mae_per_frame=tuple(round(float(v), 4) for v in vt_maes),
        mean_vt_iou=round(float(np.mean(vt_ious)), 6),
        min_vt_iou=round(float(np.min(vt_ious)), 6),
        mean_vt_mae=round(float(np.mean(vt_maes)), 4),
        oom_frames=tuple(int(i) for i in oom_frames),
        max_consec_oom=int(max_consec_oom_actual),
        bridged_low_obs_frames=tuple(int(i) for i in low_obs_frames),
        max_consec_low_obs=int(max_consec_low_actual),
        occlusion_hole_px_old_total=int(old_holes_total),
        occlusion_hole_px_new_total=int(new_holes_total),
        occlusion_hole_reduction=int(hole_reduction),
        recomposited_coupling_delta=coupling_delta,
    )


# ---------------------------------------------------------------------------
# Module C: Motion-Gated Narrow-Band Voronoi Oklab Actor De-flicker
# ---------------------------------------------------------------------------

def _rgb_img_to_oklab(arr_rgba: np.ndarray) -> np.ndarray:
    """Convert (H, W, 4) uint8 RGBA array to (H, W, 3) float32 Oklab array (zeros where alpha == 0)."""
    h, w, _ = arr_rgba.shape
    out = np.zeros((h, w, 3), dtype=np.float32)
    vis = arr_rgba[:, :, 3] > 0
    ys, xs = np.nonzero(vis)
    cache: dict[RGB, tuple[float, float, float]] = {}
    for y, x in zip(ys, xs):
        rgb = (int(arr_rgba[y, x, 0]), int(arr_rgba[y, x, 1]), int(arr_rgba[y, x, 2]))
        lab = cache.get(rgb)
        if lab is None:
            lab = oklab(rgb)
            cache[rgb] = lab
        out[y, x] = lab
    return out


def _estimate_frame_shift(
    prev_lab: np.ndarray,
    prev_m: np.ndarray,
    curr_lab: np.ndarray,
    curr_m: np.ndarray,
    *,
    max_dx: int = 3,
    max_dy: int = 1,
) -> tuple[int, int]:
    """Integer rigid translation (dx, dy) aligning prev to curr minimizing Oklab patch diff."""
    h, w = curr_m.shape
    if not np.any(curr_m) or not np.any(prev_m):
        return 0, 0
    best = (1e9, 0, 0)
    for dx in range(-max_dx, max_dx + 1):
        for dy in range(-max_dy, max_dy + 1):
            y0_c, y1_c = max(0, dy), min(h, h + dy)
            x0_c, x1_c = max(0, dx), min(w, w + dx)
            y0_p, y1_p = y0_c - dy, y1_c - dy
            x0_p, x1_p = x0_c - dx, x1_c - dx
            cm = curr_m[y0_c:y1_c, x0_c:x1_c]
            pm = prev_m[y0_p:y1_p, x0_p:x1_p]
            inter = cm & pm
            union = cm | pm
            inter_cnt = int(np.sum(inter))
            union_cnt = int(np.sum(union))
            if union_cnt == 0 or inter_cnt < 0.5 * union_cnt:
                continue
            iou_err = 1.0 - inter_cnt / union_cnt
            diff = np.sqrt(
                np.sum((curr_lab[y0_c:y1_c, x0_c:x1_c][inter] - prev_lab[y0_p:y1_p, x0_p:x1_p][inter]) ** 2, axis=1)
            )
            score = float(np.mean(diff)) + 0.5 * iou_err + 0.002 * (abs(dx) + abs(dy))
            if score < best[0]:
                best = (score, dx, dy)
    return int(best[1]), int(best[2])


def _shift_arr(arr: np.ndarray, dx: int, dy: int, fill: Any = 0) -> np.ndarray:
    out = np.full_like(arr, fill)
    if dx == 0 and dy == 0:
        out[:] = arr
        return out
    h, w = arr.shape[:2]
    y0_c, y1_c = max(0, dy), min(h, h + dy)
    x0_c, x1_c = max(0, dx), min(w, w + dx)
    if y0_c < y1_c and x0_c < x1_c:
        out[y0_c:y1_c, x0_c:x1_c] = arr[y0_c - dy:y1_c - dy, x0_c - dx:x1_c - dx]
    return out


def deflicker_actor_sequence(
    actors: Sequence[Image.Image],
    a0: Image.Image,
    *,
    delta_motion: float = 0.045,
    delta_hyst: float = 0.022,
    tau_max: float = 0.12,
) -> tuple[list[Image.Image], dict[str, Any]]:
    """Module C: Motion-gated Voronoi narrow-band Oklab de-flickering for actor sprites.

    Performs frame-to-frame integer translation estimation (|dx|<=3, |dy|<=1), 3x3 mask
    stability check, single-pixel & 3x3 patch Oklab motion gating (< delta_motion), and
    Voronoi narrow-band tie-breaking (prev_c == c2, d2 - d1 < delta_hyst, d2 <= tau_max).
    """
    pal_set = extract_palette(a0.convert("RGBA"))
    if not pal_set:
        raise ValueError("actor reference a0 must contain visible pixels")
    if not actors:
        return [], {
            "static_flicker_rate_before": 0.0,
            "static_flicker_rate_after": 0.0,
            "static_flips_before": 0,
            "static_flips_after": 0,
            "static_total_px": 0,
            "moving_ghost_px": 0,
            "moving_ghost_rate": 0.0,
            "moving_total_px": 0,
            "hysteresis_holds_px": 0,
            "palette_colors": int(len(pal_set)),
            "total_estimated_shift_xy": [0, 0],
            "shifts": [],
        }

    w, h = actors[0].size
    if any(im.size != (w, h) for im in actors):
        raise ValueError("all actor frames must share the same dimensions")

    pal_rgb = np.array(sorted(pal_set), dtype=np.uint8)
    pal_lab = np.array([oklab((int(c[0]), int(c[1]), int(c[2]))) for c in pal_rgb], dtype=np.float32)

    arrs = [np.array(im.convert("RGBA"), dtype=np.uint8) for im in actors]
    masks = [a[:, :, 3] > 0 for a in arrs]
    labs = [_rgb_img_to_oklab(a) for a in arrs]

    out_imgs: list[Image.Image] = []
    out_idx: list[np.ndarray] = []
    inst_idx: list[np.ndarray] = []
    shifts: list[tuple[int, int]] = [(0, 0)]
    hysteresis_holds = 0

    for t in range(len(actors)):
        vis = masks[t]
        lab = labs[t]
        idx_map = np.full((h, w), -1, dtype=np.int32)
        inst_map = np.full((h, w), -1, dtype=np.int32)
        ys, xs = np.nonzero(vis)

        if len(ys) == 0:
            if t > 0:
                shifts.append((0, 0))
            out_idx.append(idx_map)
            inst_idx.append(inst_map)
            out_imgs.append(Image.new("RGBA", (w, h), (0, 0, 0, 0)))
            continue

        pts = lab[ys, xs]
        d_all = np.sqrt(np.sum((pts[:, None, :] - pal_lab[None, :, :]) ** 2, axis=2))
        order = np.argsort(d_all, axis=1)
        row_arange = np.arange(len(ys))
        c1 = order[:, 0]
        d1 = d_all[row_arange, c1]
        c2 = order[:, 1] if pal_lab.shape[0] > 1 else c1
        d2 = d_all[row_arange, c2] if pal_lab.shape[0] > 1 else d1

        inst_map[ys, xs] = c1
        chosen = c1.copy()

        if t > 0:
            dx, dy = _estimate_frame_shift(labs[t - 1], masks[t - 1], lab, vis, max_dx=3, max_dy=1)
            shifts.append((dx, dy))
            prev_idx_al = _shift_arr(out_idx[t - 1], dx, dy, fill=-1)
            prev_m_al = _shift_arr(masks[t - 1], dx, dy, fill=False)
            prev_lab_al = _shift_arr(labs[t - 1], dx, dy, fill=0.0)

            for n_i, (y, x) in enumerate(zip(ys, xs)):
                prev_c = int(prev_idx_al[y, x])
                if prev_c < 0 or prev_c == c1[n_i]:
                    continue
                y0, y1 = max(0, y - 1), min(h, y + 2)
                x0, x1 = max(0, x - 1), min(w, x + 2)
                if not np.array_equal(vis[y0:y1, x0:x1], prev_m_al[y0:y1, x0:x1]):
                    continue
                pix_diff = float(np.sqrt(np.sum((lab[y, x] - prev_lab_al[y, x]) ** 2)))
                if pix_diff >= delta_motion:
                    continue
                patch_vis = vis[y0:y1, x0:x1]
                patch_diff = float(
                    np.mean(
                        np.sqrt(
                            np.sum(
                                (lab[y0:y1, x0:x1][patch_vis] - prev_lab_al[y0:y1, x0:x1][patch_vis]) ** 2,
                                axis=1,
                            )
                        )
                    )
                )
                if patch_diff >= delta_motion:
                    continue
                if prev_c == c2[n_i] and (d2[n_i] - d1[n_i]) < delta_hyst and d2[n_i] <= tau_max:
                    chosen[n_i] = prev_c
                    hysteresis_holds += 1

        idx_map[ys, xs] = chosen
        out_idx.append(idx_map)
        inst_idx.append(inst_map)

        rgba = np.zeros((h, w, 4), dtype=np.uint8)
        rgba[ys, xs, :3] = pal_rgb[chosen]
        rgba[ys, xs, 3] = 255
        out_imgs.append(Image.fromarray(rgba, mode="RGBA"))

    # Compute audit statistics: before (instantaneous Oklab) vs after (motion-gated Voronoi hysteresis)
    static_thresh = min(0.035, delta_motion)
    moving_thresh = max(0.06, delta_motion)
    static_total = static_flips_before = static_flips_after = 0
    moving_total = moving_ghosts = 0

    for t in range(1, len(actors)):
        dx, dy = shifts[t]
        pm = _shift_arr(masks[t - 1], dx, dy, fill=False)
        pl = _shift_arr(labs[t - 1], dx, dy, fill=0.0)
        p_inst = _shift_arr(inst_idx[t - 1], dx, dy, fill=-1)
        p_out = _shift_arr(out_idx[t - 1], dx, dy, fill=-1)
        inter = masks[t] & pm
        if not np.any(inter):
            continue
        diff = np.sqrt(np.sum((labs[t] - pl) ** 2, axis=2))
        static_m = inter & (diff < static_thresh)
        moving_m = inter & (diff >= moving_thresh)
        static_total += int(np.sum(static_m))
        static_flips_before += int(np.sum(static_m & (inst_idx[t] != p_inst)))
        static_flips_after += int(np.sum(static_m & (out_idx[t] != p_out)))
        moving_total += int(np.sum(moving_m))
        moving_ghosts += int(np.sum(moving_m & (out_idx[t] != inst_idx[t])))

    stats: dict[str, Any] = {
        "static_flicker_rate_before": round(static_flips_before / max(1, static_total), 6),
        "static_flicker_rate_after": round(static_flips_after / max(1, static_total), 6),
        "static_flips_before": int(static_flips_before),
        "static_flips_after": int(static_flips_after),
        "static_total_px": int(static_total),
        "moving_ghost_px": int(moving_ghosts),
        "moving_ghost_rate": round(moving_ghosts / max(1, moving_total), 6),
        "moving_total_px": int(moving_total),
        "hysteresis_holds_px": int(hysteresis_holds),
        "palette_colors": int(len(pal_rgb)),
        "total_estimated_shift_xy": [int(sum(s[0] for s in shifts)), int(sum(s[1] for s in shifts))],
        "shifts": [[int(dx), int(dy)] for dx, dy in shifts],
    }
    return out_imgs, stats


# ---------------------------------------------------------------------------
# Unified High-Level Orchestrator: run_kinematic_recovery
# ---------------------------------------------------------------------------

def run_kinematic_recovery(
    hd_frames: Sequence[Image.Image],
    sam_actor_masks: Sequence[Image.Image],
    sam_prop_masks: Sequence[Image.Image],
    registered: Sequence[Observation],
    l1_shift_xy_px: tuple[int, int],
    *,
    a0: Image.Image,
    p0: Image.Image,
    p1: Image.Image,
    stationary: Image.Image | None = None,
    kinematics: Mapping[str, Any] | None = None,
    base_background: RGB,
    base_tolerance: int,
    alpha_delete_thresh: float = 0.25,
    max_perp_err: float = 28.0,
    oom_iou_thresh: float = 0.82,
    max_oom_ratio: float = 0.10,
    max_consec_oom: int = 2,
    delta_motion: float = 0.045,
    delta_hyst: float = 0.022,
    tau_max: float = 0.12,
    palette_tolerance: float = 32.0,
) -> dict[str, Any]:
    """Run full COIP v2 recovery (Module A -> Module B -> Pre-Quant Audit -> Module C).

    Reuses ``l1_shift_xy_px`` directly without refitting, leaves ``registered`` (Post_L1)
    completely untouched, and reports all 5 anti-cheating audit metrics with
    ``applied_to_measured_tracks = False``.
    """
    n_frames = len(hd_frames)
    if not n_frames:
        raise ValueError("hd_frames cannot be empty")
    if not (len(sam_actor_masks) == len(sam_prop_masks) == len(registered) == n_frames):
        raise ValueError("hd_frames, SAM masks, and registered observations must have equal length")

    a0_rgba = a0.convert("RGBA")
    p0_rgba = p0.convert("RGBA")
    p1_rgba = p1.convert("RGBA")
    stage_size = a0_rgba.size
    if p0_rgba.size != stage_size or p1_rgba.size != stage_size:
        raise ValueError("a0, p0, p1 must share the stage size")

    c_guard = extract_palette(a0_rgba) | extract_palette(p0_rgba) | extract_palette(p1_rgba)
    shift = (int(l1_shift_xy_px[0]), int(l1_shift_xy_px[1]))

    # 1. Module A: HD signal purification + dual-path projection, reusing exact L1 shift
    purified_registered: list[Observation] = []
    per_frame_signal: list[dict[str, Any]] = []
    for i in range(n_frames):
        obs_stage, sig_stats = purify_and_project_hd_frame(
            hd_frames[i],
            sam_actor_masks[i],
            sam_prop_masks[i],
            base_background=base_background,
            base_tolerance=base_tolerance,
            c_guard=c_guard,
            stage_size=stage_size,
            alpha_delete_thresh=alpha_delete_thresh,
            max_perp_err=max_perp_err,
        )
        purified_registered.append(_shift_observation_exact(obs_stage, shift))
        per_frame_signal.append(sig_stats)

    signal_purification: dict[str, Any] = {
        "frames": int(n_frames),
        "l1_shift_xy_px": [shift[0], shift[1]],
        "adaptive_separated_frames": int(sum(1 for s in per_frame_signal if s["used_adaptive_key"])),
        "drift_frames": int(sum(1 for s in per_frame_signal if s["drift_rgb_max"] > 8)),
        "holes_punched_hd_total": int(sum(s["holes_punched_hd"] for s in per_frame_signal)),
        "sam_actor_holes_punched_hd_total": int(sum(s["sam_actor_holes_punched_hd"] for s in per_frame_signal)),
        "sam_prop_holes_punched_hd_total": int(sum(s["sam_prop_holes_punched_hd"] for s in per_frame_signal)),
        "unmix_punched_hd_total": int(sum(s["unmix_punched_hd"] for s in per_frame_signal)),
        "unmix_despilled_hd_total": int(sum(s["unmix_despilled_hd"] for s in per_frame_signal)),
        "medoid_enabled": bool(any(s["medoid_enabled"] for s in per_frame_signal)),
        "per_frame": per_frame_signal,
    }

    # 2. Module B: Parametric amodal prop reconstruction with whole-sequence honest fallback
    kin = dict(kinematics) if kinematics is not None else {}
    motion: MotionKind = kin.get("motion", "in_place")
    raw_pivot = kin.get("pivot")
    pivot: tuple[int, int] | None = (
        (int(raw_pivot[0]), int(raw_pivot[1])) if raw_pivot is not None else None
    )
    amount = int(kin.get("amount", 0))
    amount_y = int(kin.get("amount_y", 0))
    axis: AxisKind = kin.get("axis", "vertical")
    tip_inset = int(kin.get("tip_inset", 0))
    base_on_top = bool(kin.get("base_on_top", True))

    prop_result = reconstruct_kinematic_prop(
        purified_registered,
        a0=a0_rgba,
        p0=p0_rgba,
        p1=p1_rgba,
        stationary=stationary,
        motion=motion,
        pivot=pivot,
        amount=amount,
        amount_y=amount_y,
        axis=axis,
        tip_inset=tip_inset,
        base_on_top=base_on_top,
        oom_iou_thresh=oom_iou_thresh,
        max_oom_ratio=max_oom_ratio,
        max_consec_oom=max_consec_oom,
    )

    # 3. Pre-quantization cross-entity audit (BEFORE Module C palette quantization!)
    pre_quant_actors = [obs.measured.actor for obs in purified_registered]
    entity_palettes = EntityPalettes(a0_rgba, p0_rgba, tolerance=palette_tolerance)
    blank_new = Image.new("L", stage_size, 0)
    pre_quant_per_frame = [
        entity_palettes.count(actor_im, visible_mask(actor_im), "actor", blank_new)
        for actor_im in pre_quant_actors
    ]
    total_px = sum(row["pixels"] for row in pre_quant_per_frame)
    total_allowed = sum(row["allowed"] for row in pre_quant_per_frame)
    total_cross = sum(row["cross_entity"] for row in pre_quant_per_frame)
    total_oop = sum(row["out_of_palette"] for row in pre_quant_per_frame)
    actor_cross_entity_pre_quant: dict[str, Any] = {
        "measured_before_quantization": True,
        "palette_tolerance": float(palette_tolerance),
        "total_pixels": int(total_px),
        "total_allowed": int(total_allowed),
        "total_cross_entity": int(total_cross),
        "total_out_of_palette": int(total_oop),
        "cross_entity_rate": round(total_cross / max(1, total_px), 6),
        "per_frame": pre_quant_per_frame,
    }

    # 4. Module C: Motion-gated Voronoi narrow-band Oklab de-flicker on actor track
    deflickered_actors, deflicker_stats = deflicker_actor_sequence(
        pre_quant_actors,
        a0_rgba,
        delta_motion=delta_motion,
        delta_hyst=delta_hyst,
        tau_max=tau_max,
    )

    # 5. Assemble final delivery VisibleLayers + all 5 anti-cheating audit blocks
    layers = [
        VisibleLayers(
            actor=deflickered_actors[i],
            prop=prop_result.props[i],
            unresolved=purified_registered[i].measured.unresolved,
        )
        for i in range(n_frames)
    ]

    return {
        "applied_to_measured_tracks": False,
        "layers": layers,
        "visible_region_fidelity": {
            "mean_vt_iou": prop_result.mean_vt_iou,
            "min_vt_iou": prop_result.min_vt_iou,
            "mean_vt_mae": prop_result.mean_vt_mae,
            "vt_iou_per_frame": list(prop_result.vt_iou_per_frame),
            "vt_mae_per_frame": list(prop_result.vt_mae_per_frame),
        },
        "occlusion_hole_reduction": {
            "old_hole_px_total": prop_result.occlusion_hole_px_old_total,
            "new_hole_px_total": prop_result.occlusion_hole_px_new_total,
            "reduced_px_total": prop_result.occlusion_hole_reduction,
        },
        "recomposited_coupling_delta": dict(prop_result.recomposited_coupling_delta),
        "actor_cross_entity_pre_quant": actor_cross_entity_pre_quant,
        "fallback_audit": {
            "mode": prop_result.mode,
            "fallback_reason": prop_result.fallback_reason,
            "motion": motion,
            "theta_path": [
                list(v) if isinstance(v, tuple) else v for v in prop_result.theta_path
            ],
            "oom_frames": list(prop_result.oom_frames),
            "max_consec_oom": prop_result.max_consec_oom,
            "bridged_low_obs_frames": list(prop_result.bridged_low_obs_frames),
            "max_consec_low_obs": prop_result.max_consec_low_obs,
        },
        "signal_purification": signal_purification,
        "actor_deflicker": deflicker_stats,
    }
