"""COIP v2 signal purification, parametric amodal prop reconstruction, and motion-gated actor de-flicker.

Read-only with respect to Pre_Calibration and Post_L1 measured tracks; every result carries
``applied_to_measured_tracks = False`` and full anti-cheating audit metrics.
"""
from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from math import ceil, cos, radians, sin
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageChops, ImageFilter
from pixel_prop.quantize import oklab

from .backends.tokenhub_video import _observe_key, boundary_foreground
from .conditioning import (BackgroundPlateContract, boundary_foreground_plate,
                           find_conserved_plate_holes, narrow_band_unmix_plate)
from .dual_track import EntityPalettes, Observation, alpha_sweep, measure_visible, project_visible, translate_observation
from .gates import color_mask, palette as extract_palette
from .pixelize import _axis_overlaps
from .prop_kinematics import hinge_sweep_candidates, split_prop, translate
from .sam_bridge import VisibleLayers, _binary
from .stage_ops import visible_mask
from .temporal_ownership import restore_visible
from .render_quality import stabilize_local
from .joint_motion import solve as solve_joint_motion, solve_registered
from .hinge_contact import track as track_grip
from .hidden_grip import recover_hidden
from .hinge_rig import HingeRig, library as hinge_library

RGB = tuple[int, int, int]
Size = tuple[int, int]
MotionKind = Literal["translate", "rotate_2d", "hinge_swing", "in_place"]
AxisKind = Literal["vertical", "horizontal"]
CandidateObserver = Callable[[Sequence[Observation], Sequence[Image.Image]], None]


# ---------------------------------------------------------------------------
# Shared numeric & image utilities
# ---------------------------------------------------------------------------

def _normalize_palette(colors: Collection[RGB] | np.ndarray) -> tuple[set[RGB], np.ndarray]:
    if isinstance(colors, np.ndarray):
        if colors.ndim != 2 or colors.shape[1] != 3 or colors.shape[0] == 0:
            raise ValueError("c_guard must be a nonempty collection of RGB triples")
        if np.any((colors < 0) | (colors > 255)):
            raise ValueError("RGB channels must be in 0..255")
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
    # Bound the number of pixel/colour pairs even for dense reference palettes.
    chunk = max(1, min(65536, 1_048_576 // len(pal_f)))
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
    previous_key: bool | None = None,
    plate_contract: BackgroundPlateContract | None = None,
    native_plate: Image.Image | None = None,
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

    plate_res = None
    if plate_contract is not None:
        plate_contract = BackgroundPlateContract.model_validate(plate_contract)
        plate_res = boundary_foreground_plate(
            hd, plate_contract, native_plate, foreground_palette=c_guard_arr
        )
        holes_bg = find_conserved_plate_holes(
            hd_rgb,
            plate_res.exterior_bg_mask,
            plate_res.effective_plate_rgb,
            plate_res.local_tolerance_map,
            c_guard_arr,
            guard_margin=plate_contract.keying.hole_guard_margin,
            bg_margin=plate_contract.keying.hole_bg_margin,
        )
        bg_use = plate_res.wall_rgb
        tol_use = int(plate_contract.keying.wall_tolerance)
        used_adaptive = bool(plate_res.sufficient_confidence)
        witness_fallback_sam_union = False
        if plate_res.sufficient_confidence:
            fg_clean = ~(plate_res.exterior_bg_mask | holes_bg)
            background_used_source = (
                "plate_contract_drift_compensated"
                if plate_res.status == "drift_compensated"
                else "plate_contract"
            )
        elif np.any(a_raw | p_raw):
            witness_fallback_sam_union = True
            background_used_source = "plate_low_confidence_sam_fallback"
            fg_clean = (a_raw | p_raw) & (~holes_bg)
        else:
            background_used_source = "plate_low_confidence_fallback"
            fg_clean = ~(plate_res.exterior_bg_mask | holes_bg)
        obs_key = None
    else:
        # 1. Dynamic per-frame background observation (fallback cleanly if not separated)
        obs_key = _observe_key(hd, c_guard_set, base_tolerance, masked=False, adaptive=True)
        used_adaptive = obs_key.status == "separated" and obs_key.border_rgb is not None
        # Re-enter only with a 4-level safety margin. Never keep an unsafe key on exit.
        if previous_key is False and used_adaptive and obs_key.palette_gap <= max(8, base_tolerance) + 4:
            used_adaptive = False
        witness_fallback_sam_union = False
        background_used_source = "upload_background"

        # 2. Exterior keying + conservative enclosed interior holes
        if used_adaptive:
            bg_use: RGB = obs_key.border_rgb
            tol_use: int = int(obs_key.safe_tolerance)
            background_used_source = "observed_border_adaptive"
            ext_bg, holes_bg = _find_conserved_bg_mask(hd, hd_rgb, bg_use, tol_use, c_guard_arr)
            fg_clean = ~(ext_bg | holes_bg)
        else:
            base_ext_fg = np.array(boundary_foreground(hd, base_bg, int(base_tolerance))) > 127
            base_ext_bg = ~base_ext_fg
            perim_mask = np.zeros(base_ext_bg.shape, dtype=bool)
            perim_mask[0, :] = True
            perim_mask[-1, :] = True
            perim_mask[:, 0] = True
            perim_mask[:, -1] = True
            perim_total = int(np.sum(perim_mask))
            perim_bg = int(np.sum(base_ext_bg & perim_mask))
            base_border_support = perim_bg / max(1, perim_total)
            if base_border_support >= 0.5:
                bg_use = base_bg
                tol_use = int(base_tolerance)
                background_used_source = "upload_background"
                ext_bg, holes_bg = _find_conserved_bg_mask(hd, hd_rgb, bg_use, tol_use, c_guard_arr)
                fg_clean = ~(ext_bg | holes_bg)
            elif np.any(a_raw | p_raw):
                # Video background drifted away from static base_bg AND lost full separation:
                # fall back witness to SAM union instead of flooding the entire frame into unresolved.
                witness_fallback_sam_union = True
                background_used_source = "sam_union_fallback"
                if obs_key.border_rgb is not None and int(obs_key.safe_tolerance) >= 8:
                    bg_use = obs_key.border_rgb
                    tol_use = int(obs_key.safe_tolerance)
                else:
                    bg_use = base_bg
                    tol_use = int(base_tolerance)
                _, holes_bg = _find_conserved_bg_mask(hd, hd_rgb, bg_use, tol_use, c_guard_arr)
                fg_clean = (a_raw | p_raw) & (~holes_bg)
            elif obs_key.border_rgb is not None:
                # SAM-absent drifted-background fallback: key exterior using observed border color
                # with a conservative palette-safe tolerance so merged fallback never outputs opaque slabs.
                bg_use = obs_key.border_rgb
                if int(obs_key.safe_tolerance) >= 4:
                    tol_use = int(obs_key.safe_tolerance)
                    background_used_source = "observed_border_fallback"
                else:
                    gap = int(obs_key.palette_gap) if obs_key.palette_gap is not None else 8
                    tol_use = max(0, min(int(base_tolerance), gap // 2))
                    background_used_source = "observed_border_conservative"
                ext_bg, holes_bg = _find_conserved_bg_mask(hd, hd_rgb, bg_use, tol_use, c_guard_arr)
                fg_clean = ~(ext_bg | holes_bg)
            else:
                bg_use = base_bg
                tol_use = int(base_tolerance)
                background_used_source = "upload_background"
                ext_bg, holes_bg = _find_conserved_bg_mask(hd, hd_rgb, bg_use, tol_use, c_guard_arr)
                fg_clean = ~(ext_bg | holes_bg)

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

    if plate_res is not None:
        unmixed_rgb, unmixed_fg, ustats = narrow_band_unmix_plate(
            hd_rgb,
            fg_union,
            plate_res.effective_plate_rgb,
            c_guard_arr,
            band_px=band_px,
            alpha_delete_thresh=alpha_delete_thresh,
            max_perp_err=max_perp_err,
        )
    else:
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
    defended = np.zeros_like(fg_union)
    if previous_key is not None and not used_adaptive:
        # Require one SAM owner and a better match to known material than to the matte.
        possible = (a_raw ^ p_raw) & (punched_mask | holes_bg)
        colors = hd_rgb[possible]
        distance = _min_palette_dist(colors, c_guard_arr)
        if plate_res is not None:
            bg_distance = np.linalg.norm(
                colors.astype(np.float32) - plate_res.effective_plate_rgb[possible].astype(np.float32),
                axis=1,
            )
        else:
            bg_distance = np.linalg.norm(colors.astype(np.float32) - bg_use, axis=1)
        defended[possible] = (distance <= 20) & (distance + 8 < bg_distance)
        punched_mask &= ~defended
        a_arr |= defended & a_raw
        p_arr |= defended & p_raw
        unmixed_rgb[defended] = hd_rgb[defended]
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

    if plate_res is not None:
        stats: dict[str, Any] = {
            "upload_background": [int(c) for c in base_bg],
            "upload_tolerance": int(base_tolerance),
            "observed_border_rgb": [int(c) for c in plate_res.wall_rgb],
            "observed_safe_tolerance": int(plate_contract.keying.wall_tolerance),
            "observed_border_support": round(float(plate_res.border_support), 6),
            "background_used": [int(c) for c in bg_use],
            "tolerance_used": int(tol_use),
            "background_used_source": background_used_source,
            "adaptive_status": str(plate_res.status),
            "border_palette_gap": plate_contract.palette.min_palette_gap_after,
            "key_hysteresis": previous_key is not None,
            "thin_edge_preserved": int(defended.sum()),
            "raw_overlap": int((a_raw & p_raw).sum()),
            "foreground_without_sam": int((fg_clean & ~(a_raw | p_raw)).sum()),
            "used_adaptive_key": bool(used_adaptive),
            "witness_fallback_sam_union": bool(witness_fallback_sam_union),
            "drift_rgb_max": int(max(plate_res.wall_drift_max, plate_res.floor_drift_max)),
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
            "plate_mode": plate_contract.mode,
            "plate_contract_sha256": plate_contract.fingerprint(),
            "plate_keying": plate_res.diagnostics,
        }
        return result_obs, stats

    stats = {
        "upload_background": [int(c) for c in base_bg],
        "upload_tolerance": int(base_tolerance),
        "observed_border_rgb": [int(c) for c in obs_key.border_rgb] if obs_key.border_rgb is not None else None,
        "observed_safe_tolerance": int(obs_key.safe_tolerance) if obs_key.border_rgb is not None else None,
        "observed_border_support": round(float(obs_key.border_support), 6),
        "background_used": [int(c) for c in bg_use],
        "tolerance_used": int(tol_use),
        "background_used_source": background_used_source,
        "adaptive_status": str(obs_key.status),
        "border_palette_gap": obs_key.palette_gap,
        "key_hysteresis": previous_key is not None,
        "thin_edge_preserved": int(defended.sum()),
        "raw_overlap": int((a_raw & p_raw).sum()),
        "foreground_without_sam": int((fg_clean & ~(a_raw | p_raw)).sum()),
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


def purify_merged_sequence(
    hd_frames: Sequence[Image.Image],
    l1_shift_xy_px: tuple[int, int],
    *,
    a0: Image.Image,
    p0: Image.Image,
    p1: Image.Image,
    base_background: RGB,
    base_tolerance: int,
    alpha_delete_thresh: float = 0.25,
    max_perp_err: float = 28.0,
    plate_contract: BackgroundPlateContract | None = None,
    native_plate: Image.Image | None = None,
) -> tuple[list[Image.Image], dict[str, Any]]:
    """Purify merged foreground frames on a transparent stage without requiring SAM masks.

    Used when a package falls back to ``FALLBACK_MERGED`` without a SAM runtime so that
    ``merged_comparator`` and ``preview.gif`` still play cleanly on a transparent canvas.
    """
    n_frames = len(hd_frames)
    if not n_frames:
        raise ValueError("hd_frames cannot be empty")
    a0_rgba = a0.convert("RGBA")
    p0_rgba = p0.convert("RGBA")
    p1_rgba = p1.convert("RGBA")
    stage_size = a0_rgba.size
    c_guard = extract_palette(a0_rgba) | extract_palette(p0_rgba) | extract_palette(p1_rgba)
    shift = (int(l1_shift_xy_px[0]), int(l1_shift_xy_px[1]))

    foregrounds: list[Image.Image] = []
    per_frame_signal: list[dict[str, Any]] = []
    for hd in hd_frames:
        blank = Image.new("L", hd.size, 0)
        obs_stage, sig_stats = purify_and_project_hd_frame(
            hd,
            blank,
            blank,
            base_background=base_background,
            base_tolerance=base_tolerance,
            c_guard=c_guard,
            stage_size=stage_size,
            alpha_delete_thresh=alpha_delete_thresh,
            max_perp_err=max_perp_err,
            plate_contract=plate_contract,
            native_plate=native_plate,
        )
        foregrounds.append(_shift_observation_exact(obs_stage, shift).foreground)
        per_frame_signal.append(sig_stats)

    summary: dict[str, Any] = {
        "frames": int(n_frames),
        "l1_shift_xy_px": [shift[0], shift[1]],
        "upload_background": [int(c) for c in base_background],
        "upload_tolerance": int(base_tolerance),
        "adaptive_separated_frames": int(sum(1 for s in per_frame_signal if s["used_adaptive_key"])),
        "drift_frames": int(sum(1 for s in per_frame_signal if s["drift_rgb_max"] > 8)),
        "holes_punched_hd_total": int(sum(s["holes_punched_hd"] for s in per_frame_signal)),
        "sam_actor_holes_punched_hd_total": 0,
        "sam_prop_holes_punched_hd_total": 0,
        "unmix_punched_hd_total": int(sum(s["unmix_punched_hd"] for s in per_frame_signal)),
        "unmix_despilled_hd_total": int(sum(s["unmix_despilled_hd"] for s in per_frame_signal)),
        "medoid_enabled": bool(any(s["medoid_enabled"] for s in per_frame_signal)),
        "per_frame": per_frame_signal,
    }
    return foregrounds, summary


# ---------------------------------------------------------------------------
# Module B: COIP-01 Parametric Amodal Prop Reconstruction
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class KinematicPropResult:
    mode: Literal["parametric", "sam_fallback"]
    fallback_reason: str | None
    props: tuple[Image.Image, ...]
    theta_path: tuple[int | float | tuple[int, int], ...]
    vt_iou_per_frame: tuple[float | None, ...]
    vt_mae_per_frame: tuple[float | None, ...]
    mean_vt_iou: float | None
    min_vt_iou: float | None
    mean_vt_mae: float | None
    oom_frames: tuple[int, ...]
    max_consec_oom: int
    bridged_low_obs_frames: tuple[int, ...]
    max_consec_low_obs: int
    added_occluded_coverage_px_total: int
    added_occluded_coverage_per_frame: tuple[int, ...]
    candidate_added_occluded_coverage_px_total: int
    recomposited_coupling_delta: dict[str, Any]
    motion_evidence: tuple[dict[str, Any], ...] = ()
    candidate_indices: tuple[int, ...] = ()
    appearance_error_frames: tuple[int, ...] = ()
    attachments_applied_in_midframes: tuple[str, ...] = ()
    surface_reference_used_in_midframes: bool = False
    joint_search: dict[str, Any] = field(default_factory=dict)
    projection_audit: dict[str, Any] = field(default_factory=dict)
    rejection_reasons: tuple[str, ...] = ()
    recovery_accuracy: Literal["unknown"] = field(default="unknown", init=False)
    applied_to_measured_tracks: Literal[False] = field(default=False, init=False)


def _viterbi_1d(cost_matrix: np.ndarray, *, smooth_w: float = 0.02, mono_penalty: float = 0.05,
                coordinates=None) -> list[int]:
    """1D Viterbi DP over T frames x K ordered candidates."""
    t_len, k_len = cost_matrix.shape
    if t_len == 0 or k_len == 0:
        raise ValueError("empty cost matrix for 1D Viterbi")
    if k_len == 1:
        return [0] * t_len
    dp = np.zeros((t_len, k_len), dtype=np.float64)
    back = np.zeros((t_len, k_len), dtype=np.int32)
    dp[0] = cost_matrix[0]
    idx = np.arange(k_len) if coordinates is None else np.asarray(coordinates, float)
    if idx.shape != (k_len,) or not np.isfinite(idx).all():
        raise ValueError("invalid trajectory coordinates")
    for t in range(1, t_len):
        prev = dp[t - 1]
        for k in range(k_len):
            jump = np.abs(idx[k] - idx)
            backward = np.maximum(0, idx - idx[k])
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
    connected: bool = False,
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
    keep = vis_cnt >= thresh
    if connected:
        # Only reconnect subpixel necks between distinct 8-connected components.
        # A thin enclosed hole has the same component on both sides and stays open.
        from .gates import components
        groups = components(Image.fromarray(keep.astype(np.uint8)*255))
        if len(groups) > 1:
            labels = np.zeros_like(vis_cnt, dtype=int)
            for label, points in enumerate(groups, 1):
                for x, y in points:
                    labels[y, x] = label
            eligible = np.argwhere((vis_cnt >= .35 * supersample**2) & ~keep)
            for y, x in sorted(eligible, key=lambda v: -int(vis_cnt[tuple(v)])):
                nearby = labels[max(0, y-1):y+2, max(0, x-1):x+2]
                ids = np.unique(nearby[nearby > 0])
                if len(ids) >= 2:
                    keep[y, x] = True
                    labels[y, x] = ids[0]
                    for part in ids[1:]:
                        labels[labels == part] = ids[0]
    ys, xs = np.nonzero(keep)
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
    p1_bytes = p1.tobytes()
    for delta in deltas:
        if delta == (0, 0):
            thetas.append(delta)
            cands.append(p0.copy())
        elif delta == (amount, amount_y):
            try:
                moved_end = translate(parts, delta).render()
                if moved_end.tobytes() != p1_bytes:
                    # Retain the unlit translated pose before the localized-change terminal p1.
                    thetas.append(delta)
                    cands.append(moved_end)
            except ValueError:
                pass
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


def _box_mask(box: Sequence[int], size: Size) -> Image.Image:
    w, h = size
    x0, y0, x1, y1 = (int(v) for v in box)
    x0, x1 = max(0, min(w, x0)), max(0, min(w, x1))
    y0, y1 = max(0, min(h, y0)), max(0, min(h, y1))
    arr = np.zeros((h, w), dtype=np.uint8)
    if x1 > x0 and y1 > y0:
        arr[y0:y1, x0:x1] = 255
    return Image.fromarray(arr, mode="L")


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
    attachment_boxes: Mapping[str, Sequence[int]] | None = None,
    surface_reference: Image.Image | None = None,
) -> tuple[list[int], list[Image.Image], tuple[str, ...], bool]:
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
                return [0, amount], [p0.copy(), p1.copy()], (), False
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

    # Pick the widest valid donor whose moving body meets or adjoins the hinge jamb;
    # prefer p0 whenever stage-registered attachments or surface_reference are attached to p0.
    donor_options: list[tuple[int, int, int, Image.Image, Image.Image, Image.Image, tuple[int, int]]] = []
    prefer_p0 = bool(attachment_boxes) or surface_reference is not None
    for is_p0, img, bm, body_m, sp in ((True, p0, base0, body0, span0), (False, p1, base1, body1, span1)):
        if sp is not None and (sp[0] - 1 <= hinge_hi and hinge_lo <= sp[1]):
            if sp[0] - 1 <= pivot_coord <= sp[1]:
                donor_pivot = pivot_coord
            elif sp[0] > pivot_coord:
                donor_pivot = sp[0] - 1
            else:
                donor_pivot = sp[1]
            priority = 1 if (prefer_p0 and is_p0) else 0
            donor_options.append((priority, sp[1] - sp[0], donor_pivot, img, bm, body_m, sp))
    donor_options.sort(key=lambda item: (item[0], item[1]), reverse=True)

    thetas: list[int] = [int(start_ext)]
    cands: list[Image.Image] = [p0.copy()]
    applied_attachments: tuple[str, ...] = ()
    used_surface_ref = False

    if donor_options and target_ext != 0:
        _, _, donor_pivot, donor_img, donor_base, donor_body, donor_sp = donor_options[0]
        att_masks: dict[str, Image.Image] = {}
        rem_body = donor_body
        if donor_img is p0 and attachment_boxes:
            for name in sorted(attachment_boxes):
                raw_box = attachment_boxes[name]
                if len(raw_box) != 4:
                    continue
                candidate_mask = ImageChops.darker(_box_mask(raw_box, size), rem_body)
                if candidate_mask.getbbox() is not None:
                    att_masks[name] = candidate_mask
                    rem_body = ImageChops.subtract(rem_body, candidate_mask)
        if att_masks and rem_body.getbbox() is not None:
            parts = (
                split_prop(donor_img, base=donor_base, body=rem_body, attachments=att_masks, base_on_top=base_on_top)
                if donor_base.getbbox()
                else split_prop(donor_img, body=rem_body, attachments=att_masks, base_on_top=base_on_top)
            )
            applied_attachments = tuple(sorted(att_masks))
        else:
            parts = (
                split_prop(donor_img, base=donor_base, body=donor_body, base_on_top=base_on_top)
                if donor_base.getbbox()
                else split_prop(donor_img, base_on_top=base_on_top)
            )
        donor_surf_ref = surface_reference.convert("RGBA") if (donor_img is p0 and surface_reference is not None) else None
        donor_start_ext = signed_extent(span0, donor_pivot)
        if donor_img is p1 and target_ext > 0 and donor_sp[1] - 1 > donor_pivot:
            donor_target_ext = donor_sp[1] - 1 - donor_pivot
        elif donor_img is p1 and target_ext < 0 and donor_sp[0] < donor_pivot:
            donor_target_ext = donor_sp[0] - donor_pivot
        elif donor_img is p0:
            target_edge = pivot_coord + target_ext
            if target_ext > 0 and target_edge > donor_pivot:
                donor_target_ext = target_edge - donor_pivot
            elif target_ext < 0 and target_edge < donor_pivot:
                donor_target_ext = target_edge - donor_pivot
            else:
                donor_target_ext = target_ext
        else:
            donor_target_ext = target_ext
        if donor_start_ext != donor_target_ext:
            sweep = hinge_sweep_candidates(
                parts, pivot=donor_pivot, start_extent=donor_start_ext, end_extent=donor_target_ext,
                axis=axis, tip_inset=tip_inset, surface_reference=donor_surf_ref,
            )
            for ext, image in sweep:
                if ext in (donor_start_ext, donor_target_ext):
                    continue
                # The donor can adjoin the other side of a thick jamb. Keep the
                # parameter in stage-pivot coordinates for both endpoints and interiors.
                thetas.append(ext + donor_pivot - pivot_coord)
                cands.append(image)
                used_surface_ref |= donor_surf_ref is not None

    # Equal extents may have different taper, colour or attachment positions.
    # Candidate identity is its ordered index, not the signed extent alone.
    thetas.append(int(target_ext))
    cands.append(p1.copy())
    return thetas, cands, applied_attachments, used_surface_ref


def _build_rotate_candidates(
    p0: Image.Image,
    p1: Image.Image,
    stationary_mask: Image.Image,
    *,
    pivot: tuple[int, int] | None,
    amount: int,
    base_on_top: bool,
    connected: bool = False,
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
            rot = _rotate_supersampled(mov0, pivot_xy, float(ang), supersample=8 if connected else 4,
                                       connected=connected)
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
    axis_idx: int | None = None,
    actor_on_neg_side: bool | None = None,
) -> int | None:
    ab = actor_im.getbbox()
    pb = prop_im.getbbox()
    if ab is None or pb is None:
        return None
    use_x = (axis_idx == 0) if axis_idx is not None else (abs(amount) >= abs(amount_y))
    if use_x:
        on_neg = actor_on_neg_side if actor_on_neg_side is not None else (amount >= 0)
        if on_neg:
            return int(pb[0] - (ab[2] - 1))
        return int(ab[0] - (pb[2] - 1))
    on_neg = actor_on_neg_side if actor_on_neg_side is not None else (amount_y >= 0)
    if on_neg:
        return int(pb[1] - (ab[3] - 1))
    return int(ab[1] - (pb[3] - 1))


def _band_axis_empty_gap(
    actor_m: np.ndarray,
    target_m: np.ndarray,
    *,
    actor_on_neg_side: bool,
    axis_idx: int,
    band_depth: int = 4,
) -> tuple[int | None, int | None, int | None]:
    """Return (empty_gap_px, actor_lead_coord, target_near_coord) in the actor's leading effector band."""
    if not np.any(actor_m):
        return None, None, None
    ys_a, xs_a = np.nonzero(actor_m)
    coords_a = xs_a if axis_idx == 0 else ys_a
    lead = int(coords_a.max()) if actor_on_neg_side else int(coords_a.min())
    if not np.any(target_m):
        return None, lead, None

    if axis_idx == 0:
        h, w = actor_m.shape
        x_idx = np.arange(w)[None, :]
        eff_m = actor_m & ((x_idx >= lead - band_depth) if actor_on_neg_side else (x_idx <= lead + band_depth))
        eff_orth = np.unique(np.nonzero(eff_m)[0])
        if len(eff_orth) == 0:
            return None, lead, None
        sub_tgt = target_m[eff_orth, :]
        if not np.any(sub_tgt):
            return None, lead, None
        tgt_coords = np.nonzero(sub_tgt)[1]
    else:
        h, w = actor_m.shape
        y_idx = np.arange(h)[:, None]
        eff_m = actor_m & ((y_idx >= lead - band_depth) if actor_on_neg_side else (y_idx <= lead + band_depth))
        eff_orth = np.unique(np.nonzero(eff_m)[1])
        if len(eff_orth) == 0:
            return None, lead, None
        sub_tgt = target_m[:, eff_orth]
        if not np.any(sub_tgt):
            return None, lead, None
        tgt_coords = np.nonzero(sub_tgt)[0]

    near = int(tgt_coords.min()) if actor_on_neg_side else int(tgt_coords.max())
    if actor_on_neg_side:
        gap = max(0, near - lead - 1)
    else:
        gap = max(0, lead - near - 1)
    return int(gap), int(lead), int(near)


def _match_palette_mask(rgba_arr: np.ndarray, pal_arr: np.ndarray, tol: int = 16) -> np.ndarray:
    vis = rgba_arr[:, :, 3] > 0
    out = np.zeros(vis.shape, dtype=bool)
    ys, xs = np.nonzero(vis)
    if len(ys) == 0 or len(pal_arr) == 0:
        return out
    pts = rgba_arr[ys, xs, :3].astype(np.int16)
    d_inf = np.min(np.max(np.abs(pts[:, None, :] - pal_arr[None, :, :]), axis=2), axis=1)
    hit = d_inf <= tol
    out[ys[hit], xs[hit]] = True
    return out


def _band_gap_has_unresolved(
    actor_m: np.ndarray,
    unres_m: np.ndarray,
    lead: int,
    near: int,
    *,
    actor_on_neg_side: bool,
    axis_idx: int,
    band_depth: int = 4,
) -> bool:
    """Return True if unclassified foreground (unresolved) occupies the gap between hand and prop."""
    if not np.any(unres_m) or not np.any(actor_m):
        return False
    lo, hi = (lead + 1, near) if actor_on_neg_side else (near + 1, lead)
    if lo >= hi:
        return False
    h, w = actor_m.shape
    if axis_idx == 0:
        x_idx = np.arange(w)[None, :]
        eff_m = actor_m & ((x_idx >= lead - band_depth) if actor_on_neg_side else (x_idx <= lead + band_depth))
        eff_orth = np.unique(np.nonzero(eff_m)[0])
        if len(eff_orth) == 0:
            return False
        return bool(np.any(unres_m[eff_orth, lo:hi]))
    y_idx = np.arange(h)[:, None]
    eff_m = actor_m & ((y_idx >= lead - band_depth) if actor_on_neg_side else (y_idx <= lead + band_depth))
    eff_orth = np.unique(np.nonzero(eff_m)[1])
    if len(eff_orth) == 0:
        return False
    return bool(np.any(unres_m[lo:hi, eff_orth]))


def _evaluate_hinge_grasp_coupling(
    actor_masks: Sequence[np.ndarray],
    old_props: Sequence[Image.Image],
    chosen_props: Sequence[Image.Image],
    *,
    p0_rgba: Image.Image,
    stat_mask: Image.Image,
    axis: AxisKind,
    pivot: tuple[int, int] | None,
    amount: int,
    attachment_boxes: Mapping[str, Sequence[int]] | None,
    unresolved_masks: Sequence[np.ndarray] | None = None,
) -> dict[str, Any]:
    """Audit active-grasp/push hand-to-door (and registered handle) coupling without penalizing post-release."""
    n_frames = len(actor_masks)
    axis_idx = 0 if axis == "vertical" else 1
    stat_m = np.array(stat_mask) > 127
    p0_arr = np.array(p0_rgba, dtype=np.uint8)
    p0_mov = (p0_arr[:, :, 3] > 0) & (~stat_m)

    stat_box = stat_mask.getbbox()
    if pivot is not None:
        pivot_coord = int(pivot[axis_idx])
    elif stat_box is not None:
        pivot_coord = int(stat_box[axis_idx + 2] - 1 if amount >= 0 else stat_box[axis_idx])
    else:
        pb0 = Image.fromarray((p0_mov.astype(np.uint8) * 255), mode="L").getbbox()
        pivot_coord = int(pb0[axis_idx] if (pb0 is not None and amount >= 0) else (pb0[axis_idx + 2] - 1 if pb0 else 0))

    # Determine actor side relative to initial moving body
    if np.any(actor_masks[0]) and np.any(p0_mov):
        a0_coords = np.nonzero(actor_masks[0])[1 if axis_idx == 0 else 0]
        p0_coords = np.nonzero(p0_mov)[1 if axis_idx == 0 else 0]
        actor_on_neg_side = bool(float(np.mean(a0_coords)) <= float(np.mean(p0_coords)))
        lead_0 = int(a0_coords.max()) if actor_on_neg_side else int(a0_coords.min())
    else:
        actor_on_neg_side = True
        lead_0 = 0

    # Extract registered attachment/handle colors from p0 if provided
    handle_pal_set: set[RGB] = set()
    if attachment_boxes:
        for raw_box in attachment_boxes.values():
            if len(raw_box) != 4:
                continue
            bm = (np.array(_box_mask(raw_box, p0_rgba.size)) > 127) & p0_mov
            if np.any(bm):
                for rgb in p0_arr[bm][:, :3]:
                    handle_pal_set.add((int(rgb[0]), int(rgb[1]), int(rgb[2])))
    handle_pal_arr = np.array(sorted(handle_pal_set), dtype=np.int16) if handle_pal_set else None
    handle_evaluated = handle_pal_arr is not None and len(handle_pal_arr) > 0

    grasp_frames: list[int] = []
    unknown_contact_frames: list[int] = []
    regression_frames: list[int] = []
    release_frame: int | None = None
    first_contact_seen = False
    released = False
    prev_lead = lead_0
    max_obs_gap_in_grasp: int | None = None
    max_cand_gap_in_grasp: int | None = None
    contact_gap_px = 2

    for t in range(n_frames):
        am = actor_masks[t]
        old_arr = np.array(old_props[t].convert("RGBA"), dtype=np.uint8)
        cand_arr = np.array(chosen_props[t].convert("RGBA"), dtype=np.uint8)
        old_mov = (old_arr[:, :, 3] > 0) & (~stat_m)
        cand_mov = (cand_arr[:, :, 3] > 0) & (~stat_m)

        obs_gap, lead_t, obs_near = _band_axis_empty_gap(
            am, old_mov, actor_on_neg_side=actor_on_neg_side, axis_idx=axis_idx
        )
        cand_gap, _, _ = _band_axis_empty_gap(
            am, cand_mov, actor_on_neg_side=actor_on_neg_side, axis_idx=axis_idx
        )
        if lead_t is None:
            if first_contact_seen and not released:
                unknown_contact_frames.append(int(t))
            continue

        advancing = (lead_t > prev_lead) if actor_on_neg_side else (lead_t < prev_lead)
        crossed_to_open = (
            obs_near is not None
            and ((obs_near >= pivot_coord - 1) if (actor_on_neg_side and amount > 0) else (obs_near <= pivot_coord + 1) if ((not actor_on_neg_side) and amount < 0) else False)
        )

        in_contact = obs_gap is not None and obs_gap <= contact_gap_px
        if not first_contact_seen:
            if in_contact:
                first_contact_seen = True
            else:
                prev_lead = lead_t
                continue

        if not released:
            # Unobservable moving prop (or unclassified foreground inside a separation gap)
            # is strictly unknown: preserve active grasp state and resume auditing once visible.
            if obs_gap is None or obs_near is None:
                unknown_contact_frames.append(int(t))
                prev_lead = lead_t
                continue
            if (
                not in_contact
                and (obs_gap > 5 or crossed_to_open)
                and unresolved_masks is not None
                and _band_gap_has_unresolved(
                    am,
                    unresolved_masks[t],
                    lead_t,
                    obs_near,
                    actor_on_neg_side=actor_on_neg_side,
                    axis_idx=axis_idx,
                )
            ):
                unknown_contact_frames.append(int(t))
                prev_lead = lead_t
                continue

            # The panel can cross the pivot while the hand is still touching it.
            if not advancing and (obs_gap > 6 or (crossed_to_open and not in_contact)):
                released = True
                release_frame = int(t)
                prev_lead = lead_t
                continue

            if obs_gap > 5:
                unknown_contact_frames.append(int(t))
                prev_lead = lead_t
                continue

            grasp_frames.append(int(t))
            eff_cand_gap = cand_gap if cand_gap is not None else 999
            max_obs_gap_in_grasp = obs_gap if max_obs_gap_in_grasp is None else max(max_obs_gap_in_grasp, obs_gap)
            max_cand_gap_in_grasp = eff_cand_gap if max_cand_gap_in_grasp is None else max(max_cand_gap_in_grasp, eff_cand_gap)

            frame_regressed = eff_cand_gap > max(2, obs_gap + 2)
            if handle_evaluated and handle_pal_arr is not None:
                obs_hm = _match_palette_mask(old_arr, handle_pal_arr) & (~stat_m)
                cand_hm = _match_palette_mask(cand_arr, handle_pal_arr) & (~stat_m)
                obs_hg, _, _ = _band_axis_empty_gap(
                    am, obs_hm, actor_on_neg_side=actor_on_neg_side, axis_idx=axis_idx
                )
                cand_hg, _, _ = _band_axis_empty_gap(
                    am, cand_hm, actor_on_neg_side=actor_on_neg_side, axis_idx=axis_idx
                )
                if obs_hg is None:
                    unknown_contact_frames.append(int(t))
                elif cand_hg is None or cand_hg > max(2, obs_hg + 2):
                    frame_regressed = True
            if frame_regressed:
                regression_frames.append(int(t))
        prev_lead = lead_t

    return {
        "handle_coupling_evaluated": bool(handle_evaluated),
        "handle_coupling_status": (
            "evaluated_registered_attachment"
            if handle_evaluated
            else "unevaluated_unregistered_attachment"
        ),
        "grasp_frames": grasp_frames,
        "release_frame": release_frame,
        "unknown_contact_frames": sorted(set(unknown_contact_frames)),
        "candidate_grasp_detach_regression_frames": regression_frames,
        "grasp_max_obs_body_gap_px": max_obs_gap_in_grasp,
        "grasp_max_cand_body_gap_px": max_cand_gap_in_grasp,
    }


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
    attachment_boxes: Mapping[str, Sequence[int]] | None = None,
    surface_reference: Image.Image | None = None,
    oom_iou_thresh: float = 0.82,
    max_oom_ratio: float = 0.10,
    max_consec_oom: int = 2,
    max_motion_mae: float = 32.0,
    joint: Mapping[str, Any] | None = None,
    hinge_rig: HingeRig | None = None,
    rig_level: int = 4,
    grip_reference: Image.Image | None = None,
    connected_raster: bool = False,
    pts_seconds: Sequence[float] | None = None,
    on_candidates: CandidateObserver | None = None,
) -> KinematicPropResult:
    """Module B (COIP-01): Parametric non-modal prop reconstruction with whole-sequence honest fallback.

    Never performs linear brightness interpolation for ``in_place`` props, never mixes
    parametric and SAM frames per-frame, and never subtracts the prop from the actor track.
    """
    if not registered:
        raise ValueError("registered observation sequence cannot be empty")
    if hinge_rig is not None and (
            not isinstance(hinge_rig, HingeRig) or motion != "hinge_swing" or axis != "vertical"
            or not pivot or pivot[0] != hinge_rig.pivot or pivot[0]+amount != hinge_rig.finish.right
            or tip_inset or not base_on_top or attachment_boxes):
        raise ValueError("incompatible hinge registration")
    if grip_reference is not None and (hinge_rig is None or rig_level < 2):
        raise ValueError("grip reference requires rigid, registered fittings")
    if not 0 <= max_motion_mae <= 255:
        raise ValueError("max_motion_mae must be in 0..255")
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
    is_zero_motion = (amount == 0 and amount_y == 0) if motion == "translate" else (amount == 0)
    if motion == "in_place" or is_zero_motion:
        return KinematicPropResult(
            mode="sam_fallback",
            fallback_reason="in_place_no_kinematics",
            props=old_props,
            theta_path=(),
            vt_iou_per_frame=(None,) * n_frames,
            vt_mae_per_frame=(None,) * n_frames,
            mean_vt_iou=None,
            min_vt_iou=None,
            mean_vt_mae=None,
            oom_frames=(),
            max_consec_oom=0,
            bridged_low_obs_frames=(),
            max_consec_low_obs=0,
            added_occluded_coverage_px_total=0,
            added_occluded_coverage_per_frame=tuple(0 for _ in range(n_frames)),
            candidate_added_occluded_coverage_px_total=0,
            recomposited_coupling_delta={
                "coupling_check_executed": False,
                "coupling_check_mode": "not_applicable_in_place",
                "handle_coupling_evaluated": False,
                "handle_coupling_status": "not_applicable",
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
                "coupling_regression": None,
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
    projections = []
    projection_audit = {}
    low_obs_frames: list[int] = []
    applied_attachments: tuple[str, ...] = ()
    used_surface_ref = False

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
        path = _viterbi_1d(costs, smooth_w=0.005, mono_penalty=0.002)

    elif motion == "hinge_swing":
        if hinge_rig is None:
            thetas, cands, applied_attachments, used_surface_ref = _build_hinge_candidates(
                p0_rgba, p1_rgba, stat_mask, pivot=pivot, amount=amount, axis=axis,
                tip_inset=tip_inset, base_on_top=base_on_top, attachment_boxes=attachment_boxes,
                surface_reference=surface_reference)
        else:
            sweep = hinge_library(hinge_rig, registered, p0_rgba, p1_rgba, stat_mask, level=rig_level)
            projections = [pose for pose, _ in sweep]
            cands = [image for _, image in sweep]
            # Total movement of both projected edges, independent of library density.
            thetas = [pose.left + pose.right - hinge_rig.start.right - hinge_rig.pivot
                      for pose in projections]
            applied_attachments = tuple(sorted(hinge_rig.parts.attachments))
            used_surface_ref = True
            projection_audit = dict(level=rig_level, coordinate="sum_of_edge_displacements_px",
                                    poses=[dict(left=p.left, right=p.right, dx=p.dx if rig_level >= 2 else None)
                                           for p in projections])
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
        path = _viterbi_1d(costs, smooth_w=0.015, mono_penalty=0.04,
                           coordinates=thetas if projections else None)

    else:  # rotate_2d
        thetas, cands, mov_masks, base_m, mov0, base_img = _build_rotate_candidates(
            p0_rgba, p1_rgba, stat_mask, pivot=pivot, amount=amount, base_on_top=base_on_top,
            connected=connected_raster,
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

    if on_candidates is not None:
        on_candidates(registered, cands)
    joint_search = dict(enabled=False)
    grip = None
    if grip_reference is not None:
        grip = track_grip(registered, hinge_rig, grip_reference)
        projection_audit["grip"] = grip
    if joint is not None:
        if pts_seconds is None:
            raise ValueError("joint optimization needs native timestamps")
        weights = {"translate": (.005, .002), "hinge_swing": (.015, .04), "rotate_2d": (.01, .02)}
        smooth, backward = weights[motion]
        q = np.asarray(thetas, dtype=float)
        if q.ndim == 2:
            q = q[:, int(abs(amount_y) > abs(amount))]
        # Match the old per-step units, retaining signed, nonuniform hinge and angular steps.
        if projections:
            q = q-q[0]
        elif q[-1] != q[0]:
            q = (q-q[0])*(len(q)-1)/(q[-1]-q[0])
        else:
            q = np.arange(len(cands))
        if grip is not None:
            reversible = (joint.get("interaction") or {}).get("reversible")
            path, joint_search = solve_registered(
                costs, path, projections, grip, pts_seconds, smooth=smooth,
                backward=0 if reversible else backward, coordinates=q, **joint.get("joint_terms", {}))
        else:
            path, joint_search = solve_joint_motion(
                costs, path, cands, registered,
                {"actor-start": a0_rgba, "prop-start": p0_rgba, "stationary": stationary},
                joint, pts_seconds, smooth=smooth, backward=backward, coordinates=q,
                occluded=[i for i, mask in enumerate(obs_fg_vt_masks)
                          if not np.any(mask & (np.asarray(base_mask_p0) == 0))
                          and np.any(actor_masks[i])],
                **joint.get("joint_terms", {}))

    # Evaluate per-frame V_t fidelity, OOM frames, added occluded coverage, and coupling deltas
    chosen_props = tuple(cands[k] for k in path)
    chosen_thetas = tuple(thetas[k] for k in path)
    low_obs_set = set(low_obs_frames)

    vt_ious: list[float | None] = []
    vt_maes: list[float | None] = []
    motion_evidence = []
    appearance_errors = []
    stationary_pixels = np.asarray(base_mask_p0) > 0
    oom_frames: list[int] = []
    cand_added_cov_per_frame: list[int] = []
    old_bg_intrusion = 0
    cand_bg_intrusion = 0
    old_gaps: list[int] = []
    cand_gaps: list[int] = []

    coupling_axis_idx = (
        (1 if axis == "horizontal" else 0)
        if motion == "hinge_swing"
        else (0 if abs(amount) >= abs(amount_y) else 1)
    )
    a0_m_init = np.array(a0_rgba)[:, :, 3] > 0
    p0_m_init = np.array(p0_rgba)[:, :, 3] > 0
    if np.any(a0_m_init) and np.any(p0_m_init):
        a0_axis_c = np.nonzero(a0_m_init)[1 if coupling_axis_idx == 0 else 0]
        p0_axis_c = np.nonzero(p0_m_init)[1 if coupling_axis_idx == 0 else 0]
        coupling_actor_on_neg = bool(float(np.mean(a0_axis_c)) <= float(np.mean(p0_axis_c)))
    else:
        coupling_actor_on_neg = None

    for t in range(n_frames):
        vt = vt_masks[t]
        fg_vt = obs_fg_vt_masks[t]
        cm_vt = cand_masks[path[t]] & vt
        iou = _mask_iou(fg_vt, cm_vt) if np.any(fg_vt | cm_vt) else None
        inter = fg_vt & cm_vt
        if np.any(inter):
            mae = float(np.mean(np.abs(obs_rgbs[t][inter] - cand_rgbs[path[t]][inter])))
        else:
            mae = None
        vt_ious.append(iou)
        vt_maes.append(mae)

        # A large matching pedestal must not vote on the moving part. Exclude
        # unassigned pixels, but retain known empty space as negative evidence.
        reliable = vt & ~stationary_pixels & (np.asarray(registered[t].measured.unresolved) == 0)
        observed = fg_vt & reliable
        predicted = cm_vt & reliable
        shared = observed & predicted
        union_px = int(np.count_nonzero(observed | predicted))
        n_obs = int(np.count_nonzero(observed))
        n_shared = int(np.count_nonzero(shared))
        moving_iou = n_shared / union_px if union_px else None
        moving_mae = (float(np.mean(np.abs(obs_rgbs[t][shared] - cand_rgbs[path[t]][shared])))
                      if n_shared else None)
        # Two different hidden poses can project to exactly the same visible
        # pixels. Treat this as missing information, even for a large visible
        # patch. Equal costs alone (or two identical rasterizations) do not prove it.
        ambiguous = False
        k = path[t]
        if union_px and np.any(actor_masks[t]):
            for alt in np.flatnonzero(np.isclose(costs[t], costs[t, k], rtol=0, atol=1e-10)):
                if alt == k:
                    continue
                changed = (cand_masks[k] ^ cand_masks[alt]) | (
                    cand_masks[k] & cand_masks[alt] & np.any(cand_rgbs[k] != cand_rgbs[alt], axis=2))
                if np.any(changed & actor_masks[t]) and not np.any(changed & reliable):
                    ambiguous = True
                    break
        if not union_px or ambiguous:
            low_obs_set.add(t)
        if t not in low_obs_set:
            if ((iou is not None and iou < oom_iou_thresh)
                    or (moving_iou is not None and moving_iou < oom_iou_thresh)):
                oom_frames.append(t)
            if moving_mae is not None and moving_mae > max_motion_mae:
                appearance_errors.append(t)
        ranked = np.partition(costs[t], 1) if len(cands) > 1 else None
        motion_evidence.append(dict(
            observed_px=n_obs, intersection_px=n_shared, union_px=union_px,
            missed_px=n_obs - n_shared, background_intrusion_px=union_px - n_obs,
            moving_iou=round(moving_iou, 6) if moving_iou is not None else None,
            moving_mae=round(moving_mae, 4) if moving_mae is not None else None,
            low_observability=t in low_obs_set, ambiguous_projection=ambiguous,
            cost_margin=round(float(ranked[1] - ranked[0]), 6) if ranked is not None else None))

        am = actor_masks[t]
        old_pm = np.array(old_props[t])[:, :, 3] > 0
        new_pm = cand_masks[path[t]]
        cand_added_cov_per_frame.append(int(np.sum(new_pm & am & (~old_pm))))

        bg_in_vt = vt & (~fg_vt)
        old_bg_intrusion += int(np.sum(old_pm & bg_in_vt))
        cand_bg_intrusion += int(np.sum(new_pm & bg_in_vt))

        og = _signed_coupling_gap(
            actors[t],
            old_props[t],
            amount=amount,
            amount_y=amount_y,
            axis_idx=coupling_axis_idx,
            actor_on_neg_side=coupling_actor_on_neg,
        )
        # Compare candidate prop against old_props on the same exclusive (actor-unoccluded)
        # pixel space so successful amodal occlusion recovery is never misclassified as penetration.
        cand_vis_excl = Image.fromarray(((new_pm & (~am)).astype(np.uint8) * 255), mode="L")
        ng = _signed_coupling_gap(
            actors[t],
            cand_vis_excl,
            amount=amount,
            amount_y=amount_y,
            axis_idx=coupling_axis_idx,
            actor_on_neg_side=coupling_actor_on_neg,
        )
        if og is not None and ng is not None:
            old_gaps.append(og)
            cand_gaps.append(ng)

    cand_added_cov_total = int(sum(cand_added_cov_per_frame))
    max_consec_oom_actual = _max_consecutive(oom_frames)
    low_obs_frames = sorted(low_obs_set)
    max_consec_low_actual = _max_consecutive(low_obs_frames)
    oom_ratio = len(oom_frames) / n_frames

    old_detach_gt2 = sum(g > 2 for g in old_gaps)
    cand_detach_gt2 = sum(g > 2 for g in cand_gaps)
    old_pen_gt2 = sum(g < -2 for g in old_gaps)
    cand_pen_gt2 = sum(g < -2 for g in cand_gaps)
    old_max_gap = int(max(old_gaps)) if old_gaps else None
    cand_max_gap = int(max(cand_gaps)) if cand_gaps else None

    hinge_coupling: dict[str, Any] | None = None
    if motion == "hinge_swing":
        unresolved_masks = [np.array(obs.measured.unresolved) > 127 for obs in registered]
        hinge_coupling = _evaluate_hinge_grasp_coupling(
            actor_masks,
            old_props,
            chosen_props,
            p0_rgba=p0_rgba,
            stat_mask=stat_mask,
            axis=axis,
            pivot=pivot,
            amount=amount,
            attachment_boxes=attachment_boxes,
            unresolved_masks=unresolved_masks,
        )

    # Whole-sequence honest fallback decision (NEVER mix parametric & SAM per frame!)
    fallback_reason: str | None = None
    coupling_check_executed = motion in ("translate", "hinge_swing")
    has_translate_coupling_reg = motion == "translate" and (
        cand_detach_gt2 > old_detach_gt2 or cand_pen_gt2 > old_pen_gt2
    )
    has_hinge_coupling_reg = (
        motion == "hinge_swing"
        and hinge_coupling is not None
        and bool(hinge_coupling["candidate_grasp_detach_regression_frames"])
    )
    coupling_regression: bool | None = (
        bool(has_translate_coupling_reg or has_hinge_coupling_reg)
        if coupling_check_executed
        else None
    )

    rejections = []
    if (oom_ratio > max_oom_ratio) or (max_consec_oom_actual >= max_consec_oom):
        rejections.append("out_of_manifold_motion")
    if (max_consec_low_actual > 3 or len(low_obs_frames) == n_frames
            or len(low_obs_frames) > max(0 if motion == "rotate_2d" else 1, 0.15 * n_frames)):
        rejections.append("low_observability_exceeded")
    if len(appearance_errors) / n_frames > max_oom_ratio or _max_consecutive(appearance_errors) >= max_consec_oom:
        rejections.append("visible_appearance_regression")
    if has_translate_coupling_reg:
        rejections.append("coupling_regression")
    if has_hinge_coupling_reg:
        rejections.append("grasp_coupling_regression")
    if grip is not None:
        residuals = {i: round(projections[path[i]].dx-grip["frames"][i]["hand_dx"], 4)
                     for i in grip["held"]}
        failed = [i for i, err in residuals.items()
                  if abs(err) > max(2., abs(grip["frames"][i]["residual"])+.5)]
        projection_audit.update(grip_errors=[dict(index=i, residual=v) for i,v in residuals.items()],
                                grip_regressions=failed)
        if failed:
            rejections.append("registered_grip_regression")
    fallback_reason = rejections[0] if rejections else None

    if fallback_reason is not None:
        delivered_props = old_props
        mode: Literal["parametric", "sam_fallback"] = "sam_fallback"
        added_cov_per_frame = tuple(0 for _ in range(n_frames))
        added_cov_total = 0
        delivered_detach = old_detach_gt2
        delivered_pen = old_pen_gt2
        delivered_max_gap = old_max_gap
        delivered_bg_intrusion = old_bg_intrusion
    else:
        delivered_props = chosen_props
        mode = "parametric"
        added_cov_per_frame = tuple(cand_added_cov_per_frame)
        added_cov_total = cand_added_cov_total
        delivered_detach = cand_detach_gt2
        delivered_pen = cand_pen_gt2
        delivered_max_gap = cand_max_gap
        delivered_bg_intrusion = cand_bg_intrusion

    if motion == "translate":
        coupling_check_mode = "translate_bbox_gap"
        handle_coupling_evaluated = False
        handle_coupling_status = "not_applicable"
    elif motion == "hinge_swing" and hinge_coupling is not None:
        handle_coupling_evaluated = bool(hinge_coupling["handle_coupling_evaluated"])
        handle_coupling_status = str(hinge_coupling["handle_coupling_status"])
        coupling_check_mode = (
            "hinge_grasp_window_body_and_handle"
            if handle_coupling_evaluated
            else "hinge_grasp_window_moving_body_only"
        )
    else:
        coupling_check_mode = f"unevaluated_{motion}"
        handle_coupling_evaluated = False
        handle_coupling_status = "unevaluated"

    coupling_delta: dict[str, Any] = {
        "coupling_check_executed": bool(coupling_check_executed),
        "coupling_check_mode": coupling_check_mode,
        "handle_coupling_evaluated": bool(handle_coupling_evaluated),
        "handle_coupling_status": handle_coupling_status,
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
        "coupling_regression": coupling_regression,
    }
    if hinge_coupling is not None:
        coupling_delta["grasp_frames"] = list(hinge_coupling["grasp_frames"])
        coupling_delta["release_frame"] = hinge_coupling["release_frame"]
        coupling_delta["unknown_contact_frames"] = list(hinge_coupling["unknown_contact_frames"])
        coupling_delta["candidate_grasp_detach_regression_frames"] = list(
            hinge_coupling["candidate_grasp_detach_regression_frames"]
        )
        coupling_delta["grasp_max_obs_body_gap_px"] = hinge_coupling["grasp_max_obs_body_gap_px"]
        coupling_delta["grasp_max_cand_body_gap_px"] = hinge_coupling["grasp_max_cand_body_gap_px"]
    if coupling_regression is True:
        coupling_delta["candidate_delta_detach_gt2"] = int(cand_detach_gt2 - old_detach_gt2)
        coupling_delta["candidate_delta_pen_gt2"] = int(cand_pen_gt2 - old_pen_gt2)

    valid_iou = [v for v in vt_ious if v is not None]
    valid_mae = [v for v in vt_maes if v is not None]
    return KinematicPropResult(
        mode=mode,
        fallback_reason=fallback_reason,
        props=delivered_props,
        theta_path=chosen_thetas,
        vt_iou_per_frame=tuple(round(v, 6) if v is not None else None for v in vt_ious),
        vt_mae_per_frame=tuple(round(v, 4) if v is not None else None for v in vt_maes),
        mean_vt_iou=round(float(np.mean(valid_iou)), 6) if valid_iou else None,
        min_vt_iou=round(min(valid_iou), 6) if valid_iou else None,
        mean_vt_mae=round(float(np.mean(valid_mae)), 4) if valid_mae else None,
        motion_evidence=tuple(motion_evidence),
        candidate_indices=tuple(path),
        joint_search=joint_search,
        projection_audit=projection_audit,
        rejection_reasons=tuple(rejections),
        appearance_error_frames=tuple(appearance_errors),
        oom_frames=tuple(int(i) for i in oom_frames),
        max_consec_oom=int(max_consec_oom_actual),
        bridged_low_obs_frames=tuple(int(i) for i in low_obs_frames),
        max_consec_low_obs=int(max_consec_low_actual),
        added_occluded_coverage_px_total=int(added_cov_total),
        added_occluded_coverage_per_frame=added_cov_per_frame,
        candidate_added_occluded_coverage_px_total=int(cand_added_cov_total),
        recomposited_coupling_delta=coupling_delta,
        attachments_applied_in_midframes=applied_attachments,
        surface_reference_used_in_midframes=used_surface_ref,
    )


def evaluate_heldout_occlusion_recovery(
    predicted_props: Sequence[Image.Image],
    gt_props: Sequence[Image.Image],
    actor_masks: Sequence[Image.Image | np.ndarray],
    *,
    handle_colors: Collection[RGB] | None = None,
    handle_tolerance: int = 12,
) -> dict[str, Any]:
    """Evaluate occluded prop recovery strictly against independent held-out ground truth.

    Never scores a prediction against itself: separates missed occluded pixels, false
    occluded fills, RGB texture MAE on occluded overlap, unoccluded tampering, and optional
    rigid-attachment/handle centroid error & missing frames.
    """
    n = len(predicted_props)
    if not n or len(gt_props) != n or len(actor_masks) != n:
        raise ValueError("predicted_props, gt_props, and actor_masks must share equal nonempty length")

    occ_gt_total = 0
    occ_pred_total = 0
    occ_inter_total = 0
    occ_union_total = 0
    occ_missed_total = 0
    occ_false_fill_total = 0
    occ_abs_err_sum = 0.0
    occ_abs_err_count = 0
    unocc_tamper_total = 0
    unocc_gt_total = 0

    handle_set = {(int(r), int(g), int(b)) for r, g, b in handle_colors} if handle_colors else set()
    handle_arr = np.array(sorted(handle_set), dtype=np.int16) if handle_set else None
    handle_errors: list[float] = []
    missing_handle_frames = 0
    evaluated_handle_frames = 0

    for t in range(n):
        pred = np.array(predicted_props[t].convert("RGBA"), dtype=np.uint8)
        gt = np.array(gt_props[t].convert("RGBA"), dtype=np.uint8)
        if pred.shape != gt.shape:
            raise ValueError("predicted and ground-truth props must share dimensions")
        am = actor_masks[t]
        if isinstance(am, Image.Image):
            if am.mode == "RGBA":
                occ = np.array(am)[:, :, 3] > 0
            else:
                occ = np.array(am.convert("L")) > 127
        else:
            occ = np.asarray(am, dtype=bool)
        if occ.shape != pred.shape[:2]:
            raise ValueError("actor mask must share stage dimensions")

        gt_vis = gt[:, :, 3] > 0
        pred_vis = pred[:, :, 3] > 0

        gt_occ = gt_vis & occ
        pred_occ = pred_vis & occ
        inter_occ = gt_occ & pred_occ
        union_occ = gt_occ | pred_occ

        occ_gt_total += int(np.sum(gt_occ))
        occ_pred_total += int(np.sum(pred_occ))
        occ_inter_total += int(np.sum(inter_occ))
        occ_union_total += int(np.sum(union_occ))
        occ_missed_total += int(np.sum(gt_occ & (~pred_occ)))
        occ_false_fill_total += int(np.sum(pred_occ & (~gt_occ)))
        if np.any(inter_occ):
            diff = np.abs(pred[inter_occ][:, :3].astype(np.float64) - gt[inter_occ][:, :3].astype(np.float64))
            occ_abs_err_sum += float(np.sum(diff))
            occ_abs_err_count += int(diff.size)

        unocc = ~occ
        unocc_gt_total += int(np.sum(gt_vis & unocc))
        unocc_tamper_total += int(np.sum(unocc & np.any(pred != gt, axis=2)))

        if handle_arr is not None:
            def _match_handle(rgba_arr: np.ndarray, vis_m: np.ndarray) -> np.ndarray:
                ys_v, xs_v = np.nonzero(vis_m)
                out_m = np.zeros(vis_m.shape, dtype=bool)
                if len(ys_v) == 0:
                    return out_m
                pts = rgba_arr[ys_v, xs_v, :3].astype(np.int16)
                d_inf = np.min(np.max(np.abs(pts[:, None, :] - handle_arr[None, :, :]), axis=2), axis=1)
                hit = d_inf <= handle_tolerance
                out_m[ys_v[hit], xs_v[hit]] = True
                return out_m

            gt_hm = _match_handle(gt, gt_vis)
            if np.any(gt_hm):
                evaluated_handle_frames += 1
                pred_hm = _match_handle(pred, pred_vis)
                if not np.any(pred_hm):
                    missing_handle_frames += 1
                else:
                    gy, gx = np.nonzero(gt_hm)
                    py, px = np.nonzero(pred_hm)
                    err = float(np.hypot(float(np.mean(px)) - float(np.mean(gx)), float(np.mean(py)) - float(np.mean(gy))))
                    handle_errors.append(err)

    return {
        "frames": int(n),
        "occluded_gt_px": int(occ_gt_total),
        "occluded_pred_px": int(occ_pred_total),
        "occluded_missed_px": int(occ_missed_total),
        "occluded_false_fill_px": int(occ_false_fill_total),
        "occluded_union_px": int(occ_union_total),
        "occluded_intersection_px": int(occ_inter_total),
        "occluded_iou": round(occ_inter_total / occ_union_total, 6) if occ_union_total else None,
        "occluded_texture_mae": round(occ_abs_err_sum / occ_abs_err_count, 4) if occ_abs_err_count else None,
        "unoccluded_gt_px": int(unocc_gt_total),
        "unoccluded_tamper_px": int(unocc_tamper_total),
        "evaluated_handle_frames": int(evaluated_handle_frames),
        "missing_handle_frames": int(missing_handle_frames),
        "mean_handle_centroid_error_px": round(float(np.mean(handle_errors)), 4) if handle_errors else None,
        "max_handle_centroid_error_px": round(float(np.max(handle_errors)), 4) if handle_errors else None,
    }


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
            "gate_rule_violation_px": 0,
            "gate_rule_violation_rate": 0.0,
            "gate_rule_denom_px": 0,
            "hysteresis_holds_in_silhouette_motion_px": 0,
            "silhouette_motion_denom_px": 0,
            "silhouette_motion_hold_rate": 0.0,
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
    gate_denom = gate_violations = 0
    sil_motion_denom = sil_motion_holds = 0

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
        gate_m = inter & (diff >= moving_thresh)
        static_total += int(np.sum(static_m))
        static_flips_before += int(np.sum(static_m & (inst_idx[t] != p_inst)))
        static_flips_after += int(np.sum(static_m & (out_idx[t] != p_out)))
        gate_denom += int(np.sum(gate_m))
        gate_violations += int(np.sum(gate_m & (out_idx[t] != inst_idx[t])))

        # Threshold-independent geometric silhouette motion band: interior pixels adjacent
        # to local non-rigid silhouette changes after global rigid translation compensation.
        sil_change = masks[t] ^ pm
        if np.any(sil_change):
            sil_band = (
                np.array(
                    Image.fromarray(sil_change.astype(np.uint8) * 255, mode="L").filter(ImageFilter.MaxFilter(3))
                )
                > 127
            ) & inter
            sil_motion_denom += int(np.sum(sil_band))
            sil_motion_holds += int(np.sum(sil_band & (out_idx[t] != inst_idx[t])))

    stats: dict[str, Any] = {
        "static_flicker_rate_before": round(static_flips_before / max(1, static_total), 6),
        "static_flicker_rate_after": round(static_flips_after / max(1, static_total), 6),
        "static_flips_before": int(static_flips_before),
        "static_flips_after": int(static_flips_after),
        "static_total_px": int(static_total),
        "gate_rule_violation_px": int(gate_violations),
        "gate_rule_violation_rate": round(gate_violations / max(1, gate_denom), 6),
        "gate_rule_denom_px": int(gate_denom),
        "hysteresis_holds_in_silhouette_motion_px": int(sil_motion_holds),
        "silhouette_motion_denom_px": int(sil_motion_denom),
        "silhouette_motion_hold_rate": round(sil_motion_holds / max(1, sil_motion_denom), 6),
        "hysteresis_holds_px": int(hysteresis_holds),
        "palette_colors": int(len(pal_rgb)),
        "total_estimated_shift_xy": [int(sum(s[0] for s in shifts)), int(sum(s[1] for s in shifts))],
        "shifts": [[int(dx), int(dy)] for dx, dy in shifts],
    }
    return out_imgs, stats


def compare_actor_flicker_end_to_end(
    legacy_actors: Sequence[Image.Image],
    delivered_actors: Sequence[Image.Image],
    *,
    a0: Image.Image | None = None,
    static_thresh: float = 0.035,
) -> dict[str, Any]:
    """Compare end-to-end actor flicker (legacy after_local_repair -> v2 delivered) on one shared static mask.

    When ``a0`` is provided, both arms are also projected onto ``a0``'s Oklab palette on the shared
    static mask so sub-JND ±1/255 codec jitter in unquantized legacy frames is separated cleanly from
    palette-swatch flicker.
    """
    n = len(legacy_actors)
    if n != len(delivered_actors) or n == 0:
        raise ValueError("legacy_actors and delivered_actors must share equal nonempty length")
    leg_arrs = [np.array(im.convert("RGBA"), dtype=np.uint8) for im in legacy_actors]
    del_arrs = [np.array(im.convert("RGBA"), dtype=np.uint8) for im in delivered_actors]
    frame_shape = leg_arrs[0].shape[:2]
    if any(a.shape[:2] != frame_shape for a in leg_arrs) or any(a.shape[:2] != frame_shape for a in del_arrs):
        raise ValueError("legacy_actors and delivered_actors frames must share one stage size")
    leg_masks = [a[:, :, 3] > 0 for a in leg_arrs]
    del_masks = [a[:, :, 3] > 0 for a in del_arrs]
    leg_labs = [_rgb_img_to_oklab(a) for a in leg_arrs]
    del_labs = [_rgb_img_to_oklab(a) for a in del_arrs]

    pal_lab = None
    if a0 is not None:
        pal_set = extract_palette(a0.convert("RGBA"))
        if pal_set:
            pal_rgb = np.array(sorted(pal_set), dtype=np.uint8)
            pal_lab = np.array([oklab((int(c[0]), int(c[1]), int(c[2]))) for c in pal_rgb], dtype=np.float32)

    def _nearest_idx(lab_im: np.ndarray, mask: np.ndarray) -> np.ndarray:
        idx = np.full(mask.shape, -1, dtype=np.int32)
        if pal_lab is None or not np.any(mask):
            return idx
        ys, xs = np.nonzero(mask)
        pts = lab_im[ys, xs]
        d2 = np.sum((pts[:, None, :] - pal_lab[None, :, :]) ** 2, axis=2)
        idx[ys, xs] = np.argmin(d2, axis=1)
        return idx

    leg_pal_idx = [_nearest_idx(leg_labs[t], leg_masks[t]) for t in range(n)] if pal_lab is not None else None
    del_pal_idx = [_nearest_idx(del_labs[t], del_masks[t]) for t in range(n)] if pal_lab is not None else None

    shared_denom = 0
    leg_exact_flips = 0
    del_exact_flips = 0
    leg_pal_flips = 0
    del_pal_flips = 0
    for t in range(1, n):
        dx, dy = _estimate_frame_shift(del_labs[t - 1], del_masks[t - 1], del_labs[t], del_masks[t], max_dx=3, max_dy=1)
        prev_leg_m = _shift_arr(leg_masks[t - 1], dx, dy, fill=False)
        prev_del_m = _shift_arr(del_masks[t - 1], dx, dy, fill=False)
        prev_leg_rgb = _shift_arr(leg_arrs[t - 1][:, :, :3], dx, dy, fill=0)
        prev_del_rgb = _shift_arr(del_arrs[t - 1][:, :, :3], dx, dy, fill=0)
        prev_leg_lab = _shift_arr(leg_labs[t - 1], dx, dy, fill=0.0)
        prev_del_lab = _shift_arr(del_labs[t - 1], dx, dy, fill=0.0)

        shared_inter = leg_masks[t] & prev_leg_m & del_masks[t] & prev_del_m
        if not np.any(shared_inter):
            continue
        leg_diff = np.sqrt(np.sum((leg_labs[t] - prev_leg_lab) ** 2, axis=2))
        # Define the shared static mask strictly from the continuous legacy observation so
        # discrete palette jumps in delivered_actors are never filtered out of the denominator.
        shared_static = shared_inter & (leg_diff < static_thresh)
        if not np.any(shared_static):
            continue
        shared_denom += int(np.sum(shared_static))
        leg_exact_flips += int(np.sum(shared_static & np.any(leg_arrs[t][:, :, :3] != prev_leg_rgb, axis=2)))
        del_exact_flips += int(np.sum(shared_static & np.any(del_arrs[t][:, :, :3] != prev_del_rgb, axis=2)))
        if leg_pal_idx is not None and del_pal_idx is not None:
            prev_leg_p = _shift_arr(leg_pal_idx[t - 1], dx, dy, fill=-1)
            prev_del_p = _shift_arr(del_pal_idx[t - 1], dx, dy, fill=-1)
            leg_pal_flips += int(np.sum(shared_static & (leg_pal_idx[t] != prev_leg_p)))
            del_pal_flips += int(np.sum(shared_static & (del_pal_idx[t] != prev_del_p)))

    leg_exact_rate = round(leg_exact_flips / max(1, shared_denom), 6)
    del_exact_rate = round(del_exact_flips / max(1, shared_denom), 6)
    if pal_lab is not None:
        leg_pal_rate = round(leg_pal_flips / max(1, shared_denom), 6)
        del_pal_rate = round(del_pal_flips / max(1, shared_denom), 6)
        return {
            "comparison_basis": "a0_palette_projected_and_exact_rgb",
            "shared_static_denom_px": int(shared_denom),
            "legacy_flips": int(leg_pal_flips),
            "delivered_flips": int(del_pal_flips),
            "legacy_flicker_rate": leg_pal_rate,
            "delivered_flicker_rate": del_pal_rate,
            "delta_flicker_rate": round(del_pal_rate - leg_pal_rate, 6),
            "improved": bool(del_pal_flips < leg_pal_flips),
            "legacy_exact_rgb_flips": int(leg_exact_flips),
            "delivered_exact_rgb_flips": int(del_exact_flips),
            "legacy_exact_rgb_flicker_rate": leg_exact_rate,
            "delivered_exact_rgb_flicker_rate": del_exact_rate,
        }
    return {
        "comparison_basis": "exact_rgb",
        "shared_static_denom_px": int(shared_denom),
        "legacy_flips": int(leg_exact_flips),
        "delivered_flips": int(del_exact_flips),
        "legacy_flicker_rate": leg_exact_rate,
        "delivered_flicker_rate": del_exact_rate,
        "delta_flicker_rate": round(del_exact_rate - leg_exact_rate, 6),
        "improved": bool(del_exact_flips < leg_exact_flips),
    }


def evaluate_known_trajectory_ghosting(
    gt_actors: Sequence[Image.Image],
    predicted_actors: Sequence[Image.Image],
    *,
    shifts: Sequence[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Independently score stale-color lag and moving-pixel accuracy against known ground-truth trajectories."""
    n = len(gt_actors)
    if n != len(predicted_actors) or n < 2:
        raise ValueError("gt_actors and predicted_actors must share equal length >= 2")
    if shifts is not None and len(shifts) != n:
        raise ValueError("shifts must match gt_actors length")
    gt_arrs = [np.array(im.convert("RGBA"), dtype=np.uint8) for im in gt_actors]
    pred_arrs = [np.array(im.convert("RGBA"), dtype=np.uint8) for im in predicted_actors]
    frame_shape = gt_arrs[0].shape[:2]
    if any(a.shape[:2] != frame_shape for a in gt_arrs) or any(a.shape[:2] != frame_shape for a in pred_arrs):
        raise ValueError("gt_actors and predicted_actors frames must share one stage size")
    gt_masks = [a[:, :, 3] > 0 for a in gt_arrs]
    pred_masks = [a[:, :, 3] > 0 for a in pred_arrs]

    moving_denom = 0
    moving_error = 0
    stale_lag = 0
    static_denom = 0
    static_flips = 0
    static_error = 0
    vacated_transparent_denom = 0
    transparent_ghost = 0
    stale_transparent_ghost = 0

    for t in range(1, n):
        dx, dy = shifts[t] if shifts is not None else (0, 0)
        prev_gt_m = _shift_arr(gt_masks[t - 1], dx, dy, fill=False)
        prev_gt_rgb = _shift_arr(gt_arrs[t - 1][:, :, :3], dx, dy, fill=0)
        prev_pred_rgb = _shift_arr(pred_arrs[t - 1][:, :, :3], dx, dy, fill=0)
        gt_m = gt_masks[t]
        gt_rgb = gt_arrs[t][:, :, :3]
        pred_rgb = pred_arrs[t][:, :, :3]

        both_vis = gt_m & prev_gt_m
        gt_changed_color = both_vis & np.any(gt_rgb != prev_gt_rgb, axis=2)
        gt_reappeared = gt_m & (~prev_gt_m)
        gt_vacated_transparent = (~gt_m) & prev_gt_m
        known_moving = gt_changed_color | gt_reappeared
        known_static = both_vis & (~gt_changed_color)

        moving_denom += int(np.sum(known_moving))
        if np.any(known_moving):
            mismatch = known_moving & ((~pred_masks[t]) | np.any(pred_rgb != gt_rgb, axis=2))
            moving_error += int(np.sum(mismatch))
            # Stale lag: on pixels where GT changed color from prev_gt, prediction stayed equal to prev color.
            stayed_prev = gt_changed_color & pred_masks[t] & np.any(pred_rgb != gt_rgb, axis=2) & (
                np.all(pred_rgb == prev_gt_rgb, axis=2) | np.all(pred_rgb == prev_pred_rgb, axis=2)
            )
            stale_lag += int(np.sum(stayed_prev))

        vacated_transparent_denom += int(np.sum(gt_vacated_transparent))
        if np.any(gt_vacated_transparent):
            ghost_m = gt_vacated_transparent & pred_masks[t]
            transparent_ghost += int(np.sum(ghost_m))
            stale_ghost_m = ghost_m & (
                np.all(pred_rgb == prev_gt_rgb, axis=2) | np.all(pred_rgb == prev_pred_rgb, axis=2)
            )
            stale_transparent_ghost += int(np.sum(stale_ghost_m))

        static_denom += int(np.sum(known_static))
        if np.any(known_static):
            prev_pred_m = _shift_arr(pred_masks[t - 1], dx, dy, fill=False)
            static_flips += int(
                np.sum(
                    known_static
                    & (
                        (pred_masks[t] != prev_pred_m)
                        | (pred_masks[t] & np.any(pred_rgb != prev_pred_rgb, axis=2))
                    )
                )
            )
            static_error += int(
                np.sum(known_static & ((~pred_masks[t]) | np.any(pred_rgb != gt_rgb, axis=2)))
            )

    return {
        "frames": int(n),
        "moving_denom_px": int(moving_denom),
        "moving_color_error_px": int(moving_error),
        "stale_color_lag_px": int(stale_lag),
        "stale_color_lag_rate": round(stale_lag / max(1, moving_denom), 6),
        "vacated_transparent_denom_px": int(vacated_transparent_denom),
        "transparent_ghost_px": int(transparent_ghost),
        "stale_transparent_ghost_px": int(stale_transparent_ghost),
        "transparent_ghost_rate": round(transparent_ghost / max(1, vacated_transparent_denom), 6),
        "static_denom_px": int(static_denom),
        "static_flicker_px": int(static_flips),
        "static_flicker_rate": round(static_flips / max(1, static_denom), 6),
        "static_color_error_px": int(static_error),
        "metric_scope_note": (
            "stale_color_lag_px scores visible-zone color lag (gt_m == True); "
            "transparent_ghost_px / stale_transparent_ghost_px separately score opaque residual pixels "
            "left behind on vacated transparent coordinates (prev_gt_m & ~gt_m)."
        ),
    }


def build_known_trajectory_ghosting_benchmark(
    *,
    delta_motion: float = 0.045,
    delta_hyst: float = 0.022,
    tau_max: float = 0.12,
) -> dict[str, Any]:
    """Run 4 independent known-trajectory regimes + 1 deliberate stale-hold negative control."""
    c_body_a = (72, 92, 132)
    c_body_b = (78, 98, 139)  # Close palette neighbor (~0.019 Oklab) for static Voronoi jitter
    c_arm = (224, 152, 72)
    c_belt = (188, 62, 68)
    c_shadow_a = (84, 88, 96)
    c_shadow_b = (96, 100, 109)  # Low-contrast boundary (< 0.045 Oklab, ~0.031 Oklab)

    ref_arr = np.zeros((32, 32, 4), dtype=np.uint8)
    ref_arr[6:26, 8:20] = [*c_body_a, 255]
    ref_arr[6:10, 8:12] = [*c_body_b, 255]
    ref_arr[10:14, 20:24] = [*c_arm, 255]
    ref_arr[16:18, 10:18] = [*c_belt, 255]
    ref_arr[20:24, 10:18] = [*c_shadow_a, 255]
    ref_arr[24:26, 10:18] = [*c_shadow_b, 255]
    a0 = Image.fromarray(ref_arr, mode="RGBA")
    low_contrast_oklab = float(
        np.linalg.norm(np.array(oklab(c_shadow_a), dtype=np.float32) - np.array(oklab(c_shadow_b), dtype=np.float32))
    )

    def _run_regime(gt_frames: list[Image.Image], obs_frames: list[Image.Image]) -> dict[str, Any]:
        out_frames, df_stats = deflicker_actor_sequence(
            obs_frames, a0, delta_motion=delta_motion, delta_hyst=delta_hyst, tau_max=tau_max
        )
        # Baseline instantaneous quantization (delta_hyst=0 disables hysteresis holds)
        inst_frames, _ = deflicker_actor_sequence(
            obs_frames, a0, delta_motion=delta_motion, delta_hyst=0.0, tau_max=tau_max
        )
        shifts = [(0, 0)] * len(gt_frames)
        return {
            "instantaneous": evaluate_known_trajectory_ghosting(gt_frames, inst_frames, shifts=shifts),
            "motion_gated": evaluate_known_trajectory_ghosting(gt_frames, out_frames, shifts=shifts),
            "deflicker_internal": {
                "gate_rule_violation_px": df_stats["gate_rule_violation_px"],
                "hysteresis_holds_px": df_stats["hysteresis_holds_px"],
                "hysteresis_holds_in_silhouette_motion_px": df_stats["hysteresis_holds_in_silhouette_motion_px"],
                "silhouette_motion_denom_px": df_stats["silhouette_motion_denom_px"],
            },
        }

    # 1. Slow creep (1 px/frame) with static torso Voronoi jitter
    gt_slow, obs_slow = [], []
    for t in range(10):
        g = np.zeros((32, 32, 4), dtype=np.uint8)
        g[6:26, 8:20] = [*c_body_a, 255]
        g[10:14, 10 + t:14 + t] = [*c_arm, 255]
        o = g.copy()
        o[18:24, 10:16, :3] = (74, 94, 134) if (t % 2 == 0) else (76, 96, 137)
        gt_slow.append(Image.fromarray(g, mode="RGBA"))
        obs_slow.append(Image.fromarray(o, mode="RGBA"))

    # 2. Fast arm swing (4 px/frame)
    gt_fast, obs_fast = [], []
    for t in range(8):
        g = np.zeros((32, 32, 4), dtype=np.uint8)
        g[6:26, 6:14] = [*c_body_a, 255]
        x_arm = min(26, 8 + 3 * t)
        g[10:15, x_arm:min(31, x_arm + 4)] = [*c_arm, 255]
        gt_fast.append(Image.fromarray(g, mode="RGBA"))
        obs_fast.append(Image.fromarray(g.copy(), mode="RGBA"))

    # 3. Disocclusion & reappearance (belt hidden behind arm on frames 3..5, reappears on frame 6)
    gt_disocc, obs_disocc = [], []
    for t in range(9):
        g = np.zeros((32, 32, 4), dtype=np.uint8)
        g[6:26, 8:20] = [*c_body_a, 255]
        g[15:18, 10:18] = [*c_belt, 255]
        if 3 <= t <= 5:
            g[14:19, 11:17] = [*c_arm, 255]
        gt_disocc.append(Image.fromarray(g, mode="RGBA"))
        obs_disocc.append(Image.fromarray(g.copy(), mode="RGBA"))

    # 4. Low-contrast boundary transition (Oklab delta < 0.045, deliberately probing sub-threshold sensitivity!)
    gt_low, obs_low = [], []
    for t in range(8):
        g = np.zeros((32, 32, 4), dtype=np.uint8)
        g[6:26, 8:20] = [*c_shadow_a, 255]
        # Subtle shadow stripe shifts right 1 px per frame across interior (static silhouette!)
        g[10:20, 10 + t:14 + t] = [*c_shadow_b, 255]
        gt_low.append(Image.fromarray(g, mode="RGBA"))
        obs_low.append(Image.fromarray(g.copy(), mode="RGBA"))

    # Negative control 1: deliberate 1-frame stale-color hold on slow_creep moving pixels
    stale_ctrl = [gt_slow[0]] + [gt_slow[t - 1] for t in range(1, len(gt_slow))]
    neg_ctrl = evaluate_known_trajectory_ghosting(gt_slow, stale_ctrl, shifts=[(0, 0)] * len(gt_slow))

    # Negative control 2: single pixel moves to a new coordinate (old coordinate becomes transparent in GT),
    # while prediction moves the pixel AND deliberately retains an opaque ghost pixel at the old coordinate.
    vac_gt_0 = np.zeros((32, 32, 4), dtype=np.uint8)
    vac_gt_0[6:26, 8:20] = [*c_body_a, 255]
    vac_gt_0[12, 22] = [*c_arm, 255]
    vac_gt_1 = np.zeros((32, 32, 4), dtype=np.uint8)
    vac_gt_1[6:26, 8:20] = [*c_body_a, 255]
    vac_gt_1[12, 24] = [*c_arm, 255]
    vac_pred_1 = vac_gt_1.copy()
    vac_pred_1[12, 22] = [*c_arm, 255]  # Stale ghost left on vacated transparent coordinate!
    vacated_neg_ctrl = evaluate_known_trajectory_ghosting(
        [Image.fromarray(vac_gt_0, mode="RGBA"), Image.fromarray(vac_gt_1, mode="RGBA")],
        [Image.fromarray(vac_gt_0, mode="RGBA"), Image.fromarray(vac_pred_1, mode="RGBA")],
        shifts=[(0, 0), (0, 0)],
    )

    return {
        "delta_motion": float(delta_motion),
        "delta_hyst": float(delta_hyst),
        "tau_max": float(tau_max),
        "low_contrast_pair_oklab": round(low_contrast_oklab, 6),
        "regimes": {
            "slow_creep": _run_regime(gt_slow, obs_slow),
            "fast_arm_swing": _run_regime(gt_fast, obs_fast),
            "disocclusion_reappear": _run_regime(gt_disocc, obs_disocc),
            "low_contrast_boundary": _run_regime(gt_low, obs_low),
        },
        "stale_hold_negative_control": neg_ctrl,
        "vacated_pixel_ghost_negative_control": vacated_neg_ctrl,
    }


# ---------------------------------------------------------------------------
# Unified High-Level Orchestrator: run_kinematic_recovery
# ---------------------------------------------------------------------------

def _protect_contact(
    frames: Sequence[Image.Image],
    observations: Sequence[Observation],
    signals: Sequence[Mapping[str, Any]],
    shift: tuple[int, int],
    actor_reference: Image.Image,
    prop_colors: set[RGB],
    *,
    plate_contract: BackgroundPlateContract | None = None,
    native_plate: Image.Image | None = None,
) -> tuple[list[Observation], dict[str, Any]]:
    """Recover only current-frame material supported by independent adjacent observations.

    Work from the decoded frame: a SAM union can erase the very pixels we need to audit.
    Temporal propagation carries a boolean witness, never a pose, colour or texture.
    """
    size = actor_reference.size
    actor_pal = np.asarray(sorted(extract_palette(actor_reference)), dtype=np.uint8)
    prop_pal = np.asarray(sorted(prop_colors), dtype=np.uint8)
    if not actor_pal.size or not prop_pal.size:
        raise ValueError("contact audit requires visible references")

    def expand(mask, radius=1):
        image = Image.fromarray(mask.astype(np.uint8))
        return np.asarray(image.filter(ImageFilter.MaxFilter(2 * radius + 1))) != 0

    stage_plate_arr = None
    if plate_contract is not None and native_plate is not None:
        stage_plate_arr = _shift_arr(
            np.asarray(native_plate.convert("RGB").resize(size, Image.Resampling.NEAREST), dtype=np.float32),
            *shift,
        )

    decoded, owners, evidence, contested = [], [], [], []
    for hd, obs, sig in zip(frames, observations, signals, strict=True):
        rgb = _shift_arr(np.asarray(hd.convert("RGBA").resize(size, Image.Resampling.NEAREST)), *shift)
        a = np.asarray(obs.measured.actor.getchannel("A")) > 0
        p = np.asarray(obs.measured.prop.getchannel("A")) > 0
        # Restrict assignment to narrow interaction neighbourhoods. The raw image,
        # rather than membership in the foreground union, decides material support.
        near = expand(a, 8) & expand(p, 8) & (rgb[:, :, 3] > 0)
        colors = rgb[:, :, :3][near]
        da = _min_palette_dist(colors, actor_pal)
        dp = _min_palette_dist(colors, prop_pal)
        if stage_plate_arr is not None:
            db = np.linalg.norm(colors.astype(np.float32) - stage_plate_arr[near], axis=1)
        else:
            background = sig.get("observed_border_rgb") or sig["background_used"]
            db = np.linalg.norm(colors.astype(np.float32) - background, axis=1)
        witness = np.zeros_like(a)
        witness[near] = (da <= 32) & (da + 12 < dp) & (da + 16 < db)
        decoded.append(rgb)
        owners.append(a)
        contested.append(p)
        evidence.append(witness)

    supported = [a & w for a, w in zip(owners, evidence)]
    for indices in (range(1, len(frames)), range(len(frames) - 2, -1, -1)):
        for i in indices:
            j = i - indices.step
            stable = np.max(np.abs(decoded[i][:, :, :3].astype(np.int16) - decoded[j][:, :, :3]), axis=2) <= 32
            supported[i] |= supported[j] & evidence[i] & stable

    output, rows, uncertain = [], [], []
    for i, obs in enumerate(observations):
        a, p = owners[i], contested[i]
        missing = evidence[i] & ~a & ~p
        reached = a.copy()
        for _ in range(8):
            more = expand(reached) & missing & ~reached
            if not more.any():
                break
            reached |= more
        local = missing & reached
        restore = local & supported[i]
        # Do not transfer a sizeable unsupported island to either owner. Preserve
        # its visible source in the merged track and require a branch decision.
        doubtful = local & ~restore
        block = (doubtful[:-1, :-1] & doubtful[1:, :-1] &
                 doubtful[:-1, 1:] & doubtful[1:, 1:])
        if block.any():
            uncertain.append(i)
        lost = local & (np.asarray(obs.foreground.getchannel("A")) == 0)
        rows.append(dict(index=i, source_only=int(lost.sum()), restored=int(restore.sum()),
                         unconfirmed=int(doubtful.sum())))
        if not local.any():
            output.append(obs)
            continue
        fg, actor, unknown = (np.array(img) for img in
                              (obs.foreground, obs.measured.actor, obs.measured.unresolved))
        fg[lost] = decoded[i][lost]
        actor[restore] = fg[restore]
        unknown[doubtful] = 255
        unknown[restore] = 0
        output.append(Observation(Image.fromarray(fg), VisibleLayers(
            Image.fromarray(actor), obs.measured.prop, Image.fromarray(unknown))))
    return output, dict(restored_pixels=sum(r["restored"] for r in rows),
                        uncertain_frames=uncertain, per_frame=rows,
                        scope="local_actor_material", semantic_grasp="unknown")


def run_kinematic_recovery(
    hd_frames: Sequence[Image.Image],
    sam_actor_masks: Sequence[Image.Image],
    sam_prop_masks: Sequence[Image.Image],
    registered: Sequence[Observation],
    l1_shift_xy_px: tuple[int, int],
    *,
    a0: Image.Image,
    a1: Image.Image | None = None,
    p0: Image.Image,
    p1: Image.Image,
    stationary: Image.Image | None = None,
    surface_reference: Image.Image | None = None,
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
    pts_seconds: Sequence[float] | None = None,
    on_candidates: CandidateObserver | None = None,
    plate_contract: BackgroundPlateContract | None = None,
    native_plate: Image.Image | None = None,
) -> dict[str, Any]:
    """Run full COIP v2 recovery (Module A -> Module B -> Pre-Quant Audit -> Module C).

    Reuses ``l1_shift_xy_px`` directly without refitting, leaves ``registered`` (Post_L1)
    completely untouched, and reports all anti-cheating audit metrics with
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
    if surface_reference is not None:
        c_guard = c_guard | extract_palette(surface_reference.convert("RGBA"))
    shift = (int(l1_shift_xy_px[0]), int(l1_shift_xy_px[1]))

    kin = dict(kinematics or {})
    policy = kin.get("interaction") or {}
    options = {**kin.get("experiments", {}), **dict.fromkeys(policy.get("enhancements", ()), True)}
    # 1. Module A: HD signal purification + dual-path projection, reusing exact L1 shift
    purified_registered: list[Observation] = []
    per_frame_signal: list[dict[str, Any]] = []
    for i in range(n_frames):
        obs_stage, sig_stats = purify_and_project_hd_frame(
            hd_frames[i],
            sam_actor_masks[i],
            sam_prop_masks[i],
            previous_key=(bool(i and per_frame_signal[-1]["used_adaptive_key"])
                          if options.get("matte") else None),
            base_background=base_background,
            base_tolerance=base_tolerance,
            c_guard=c_guard,
            stage_size=stage_size,
            alpha_delete_thresh=alpha_delete_thresh,
            max_perp_err=max_perp_err,
            plate_contract=plate_contract,
            native_plate=native_plate,
        )
        purified_registered.append(_shift_observation_exact(obs_stage, shift))
        per_frame_signal.append(sig_stats)

    signal_purification: dict[str, Any] = {
        "frames": int(n_frames),
        "l1_shift_xy_px": [shift[0], shift[1]],
        "upload_background": [int(c) for c in base_background],
        "upload_tolerance": int(base_tolerance),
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
    attachment_boxes = kin.get("attachment_boxes")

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
        attachment_boxes=attachment_boxes,
        surface_reference=surface_reference,
        oom_iou_thresh=oom_iou_thresh,
        max_oom_ratio=max_oom_ratio,
        max_consec_oom=max_consec_oom,
        joint=kin if options.get("joint") or policy.get("solver") == "joint" else None,
        hinge_rig=kin.get("hinge_rig"),
        rig_level=kin.get("rig_level", 4),
        grip_reference=kin.get("grip_reference"),
        connected_raster=bool(options.get("raster")),
        pts_seconds=pts_seconds,
        on_candidates=on_candidates,
    )

    # Never use recovered material to infer a grasp, a motion parameter or measured
    # occlusion coverage. Its evidence only applies to the playable copy.
    prop_colors = extract_palette(p0_rgba) | extract_palette(p1_rgba)
    if surface_reference is not None:
        prop_colors |= extract_palette(surface_reference.convert("RGBA"))
    clean_native_sweep = alpha_sweep([obs.foreground for obs in purified_registered])
    delivery_obs, contact_audit = _protect_contact(
        hd_frames, purified_registered, per_frame_signal, shift, a0_rgba, prop_colors,
        plate_contract=plate_contract, native_plate=native_plate)

    writes = []
    hidden_grip = bool(options.get("hidden_grip"))
    if hidden_grip and not prop_result.projection_audit.get("grip"):
        raise ValueError("hidden grip recovery requires registered fitting and hand evidence")
    if options.get("temporal"):
        delivery_obs, writes = restore_visible(
            purified_registered, delivery_obs, a0_rgba, p0_rgba, p1_rgba, stationary,
            allow_prop=hidden_grip or prop_result.mode == "sam_fallback", a1=a1)

    # 3. Pre-quantization cross-entity audit (BEFORE Module C palette quantization!)
    pre_quant_actors = [obs.measured.actor for obs in delivery_obs]
    raw_approved = (kinematics or {}).get("approved_new_colors")
    approved_new_set: tuple[RGB, ...] = (
        tuple((int(c[0]), int(c[1]), int(c[2])) for c in raw_approved if len(c) == 3)
        if raw_approved
        else ()
    )
    entity_palettes = EntityPalettes(
        a0_rgba, p0_rgba, new=approved_new_set, tolerance=palette_tolerance
    )
    raw_change_box = (kinematics or {}).get("change_region_box")
    allowed_new_mask = (
        _box_mask(raw_change_box, stage_size)
        if (raw_change_box and len(raw_change_box) == 4)
        else Image.new("L", stage_size, 0)
    )
    pre_quant_per_frame = [
        entity_palettes.count(actor_im, visible_mask(actor_im), "actor", allowed_new_mask)
        for actor_im in pre_quant_actors
    ]
    total_px = sum(row["pixels"] for row in pre_quant_per_frame)
    total_allowed = sum(row["allowed"] for row in pre_quant_per_frame)
    total_cross = sum(row["cross_entity"] for row in pre_quant_per_frame)
    total_oop = sum(row["out_of_palette"] for row in pre_quant_per_frame)
    total_disallowed_new = sum(row["disallowed_new"] for row in pre_quant_per_frame)
    actor_cross_entity_pre_quant: dict[str, Any] = {
        "measured_before_quantization": True,
        "palette_tolerance": float(palette_tolerance),
        "total_pixels": int(total_px),
        "total_allowed": int(total_allowed),
        "total_cross_entity": int(total_cross),
        "total_out_of_palette": int(total_oop),
        "total_disallowed_new": int(total_disallowed_new),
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

    local_edits = []
    if options.get("palette"):
        deflickered_actors, local_edits = stabilize_local(
            pre_quant_actors, deflickered_actors, deflicker_stats["shifts"])
    # 5. Assemble final delivery VisibleLayers + purified foregrounds + honest audit blocks
    playable_props = prop_result.props
    coverage = list(prop_result.added_occluded_coverage_per_frame)
    local_audit = {}
    if hidden_grip:
        playable_props, local_audit = recover_hidden(
            kin["hinge_rig"], prop_result, purified_registered, delivery_obs, deflickered_actors)
        coverage = local_audit["added"]
    elif writes and prop_result.mode == "sam_fallback":
        playable_props = [o.measured.prop for o in delivery_obs]
    layers = [
        VisibleLayers(
            actor=deflickered_actors[i],
            prop=playable_props[i],
            unresolved=delivery_obs[i].measured.unresolved,
        )
        for i in range(n_frames)
    ]

    return {
        "applied_to_measured_tracks": False,
        "layers": layers,
        "purified_foregrounds": [obs.foreground for obs in delivery_obs],
        "clean_native_sweep": clean_native_sweep,
        "visible_region_fidelity": {
            "scope": "candidate" if prop_result.candidate_indices else "not_applicable",
            "measured_iou_frames": sum(v is not None for v in prop_result.vt_iou_per_frame),
            "measured_mae_frames": sum(v is not None for v in prop_result.vt_mae_per_frame),
            "motion_evidence": list(prop_result.motion_evidence),
            "mean_vt_iou": prop_result.mean_vt_iou,
            "min_vt_iou": prop_result.min_vt_iou,
            "mean_vt_mae": prop_result.mean_vt_mae,
            "vt_iou_per_frame": list(prop_result.vt_iou_per_frame),
            "vt_mae_per_frame": list(prop_result.vt_mae_per_frame),
        },
        "occlusion_coverage": {
            "added_occluded_coverage_px_total": sum(coverage),
            "added_occluded_coverage_per_frame": coverage,
            "candidate_added_occluded_coverage_px_total": prop_result.candidate_added_occluded_coverage_px_total,
            "recovery_accuracy": prop_result.recovery_accuracy,
            "note": "Real videos lack held-out ground truth behind the actor; counts added coverage under the actor mask, not verified accuracy.",
        },
        "recomposited_coupling_delta": dict(prop_result.recomposited_coupling_delta),
        "actor_cross_entity_pre_quant": actor_cross_entity_pre_quant,
        "contact_preservation": contact_audit,
        "temporal_ownership": dict(enabled=bool(options.get("temporal")), edits=writes,
                                   applied_to_measured_tracks=False),
        "fallback_audit": {
            "mode": prop_result.mode,
            **({"local_recovery": local_audit} if hidden_grip else {}),
            "fallback_reason": prop_result.fallback_reason,
            "reasons": list(prop_result.rejection_reasons) or (
                [prop_result.fallback_reason] if prop_result.fallback_reason else []),
            "joint_search": prop_result.joint_search,
            **({"projection": prop_result.projection_audit} if prop_result.projection_audit else {}),
            "motion": motion,
            "theta_path": [
                list(v) if isinstance(v, tuple) else v for v in prop_result.theta_path
            ],
            "oom_frames": list(prop_result.oom_frames),
            "candidate_indices": list(prop_result.candidate_indices),
            "appearance_error_frames": list(prop_result.appearance_error_frames),
            "max_consec_oom": prop_result.max_consec_oom,
            "bridged_low_obs_frames": list(prop_result.bridged_low_obs_frames),
            "max_consec_low_obs": prop_result.max_consec_low_obs,
            "attachments_applied_in_midframes": list(prop_result.attachments_applied_in_midframes),
            "surface_reference_used_in_midframes": prop_result.surface_reference_used_in_midframes,
        },
        "signal_purification": signal_purification,
        "actor_deflicker": deflicker_stats,
        "local_palette": dict(enabled=bool(options.get("palette")), edits=local_edits),
        "connected_raster": bool(options.get("raster") and motion == "rotate_2d"),
    }
