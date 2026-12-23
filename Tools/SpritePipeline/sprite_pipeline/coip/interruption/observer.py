"""Capture only pre-repair evidence. Compare delivered RGBA after package readback."""
from __future__ import annotations

import logging

import numpy as np
from PIL import Image, ImageFilter

from . import Evidence, InterruptionPolicy, Replay, analyze, clock_unsupported, unavailable
from .evidence import AnalysisLimit, MAX_FRAMES, MAX_POSES
from .markers import measure

_LOG = logging.getLogger(__name__)


def _rgba(image):
    pixels = np.array(image.convert("RGBA"), copy=True)
    pixels[pixels[..., 3] == 0] = 0
    return pixels


def _cost(bank, foreground):
    """One silhouette mismatch costs 1, RGB distance at most 0.35, scaled by 76500."""
    a, b = bank[..., 3] > 0, foreground[..., 3] > 0
    diff = np.abs(bank[..., :3].astype(np.int16) - foreground[..., :3])
    return np.where(a & b, 35 * diff.sum(axis=2, dtype=np.int64), 76500 * (a ^ b))


def _admitted(fixed, optional):
    """Pairwise regret bound with the SAME ownership switch for each unknown pixel."""
    gap = fixed[:, None] - fixed[None, :]
    for j in range(0, optional.shape[1], 128):
        v = optional[:, j:j + 128]
        gap += np.minimum(0, v[:, None, :] - v[None, :, :]).sum(axis=2)
    return np.flatnonzero(gap.max(axis=1) <= 0).tolist()


def _support(pixels, purified):
    changing = (pixels != pixels[:1]).any(axis=(0, 3))
    bank = pixels[:, changing]
    if len(purified) * bank.shape[0] * bank.shape[1] > 40_000_000:
        raise AnalysisLimit("raster_limit")
    budget = 40_000_000
    rows = []
    for frame in purified:
        actor = frame.measured.actor.getchannel("A").filter(ImageFilter.MaxFilter(5))
        keep = np.asarray(actor)[changing] == 0
        unknown = np.asarray(frame.measured.unresolved)[changing] > 0
        budget -= len(bank) ** 2 * int((keep & unknown).sum())
        if budget < 0:
            raise AnalysisLimit("raster_limit")
        cost = _cost(bank, np.asarray(frame.foreground)[changing])
        fixed = cost[:, keep & ~unknown].sum(axis=1)
        rows.append(_admitted(fixed, cost[:, keep & unknown]))
    return rows


def _retained(pixels, progress, layers):
    """Exact comparison over the full canvas, including alpha. Never use the fitted path."""
    by_pixels = {}
    for rgba, x in zip(pixels, progress):
        by_pixels.setdefault(rgba.tobytes(), set()).add(x)
    verified = []
    for layer in layers:
        candidates = by_pixels.get(_rgba(layer.prop).tobytes(), set())
        if len(candidates) != 1:
            return None
        verified.append(next(iter(candidates)))
    return verified


def _disagreement(pixels, allowed, purified):
    """A conditional preview statistic only. All four channels must agree."""
    counts = []
    for indices, frame in zip(allowed, purified):
        rasters = pixels[indices]
        disputed = (rasters != rasters[:1]).any(axis=(0, 3))
        covered = np.asarray(frame.measured.actor)[..., 3] == 255
        counts.append(dict(total=int(disputed.sum()), behind_actor=int((disputed & covered).sum())))
    return counts


class InterruptionObserver:
    """Short-lived references, never serialized into the reconstruction audit."""

    def __init__(self):
        self.bank = ()
        self.purified = ()

    def __call__(self, purified, candidates):
        self.bank = tuple(candidates)
        self.purified = tuple(purified)

    def report(self, frames, shift, actor, prop, kin, pts, sampling, branch, layers):
        indices = sampling["indices"]
        gated = clock_unsupported(
            indices,
            pts=pts,
            hold_ticks=sampling.get("hold_ticks"),
            base_hz=sampling.get("base_hz"),
            total_ticks=sampling.get("total_ticks"),
            clock_version=sampling.get("clock_version"),
            duration_seconds=sampling.get("clock_duration_seconds"),
        )
        if gated is not None:
            return gated
        try:
            return self._report(frames, shift, actor, prop, kin, pts, sampling, branch, layers)
        except AnalysisLimit as exc:
            return unavailable(indices, str(exc))
        except Exception:
            # A failed optional observation must never block an already
            # verified delivery, or turn a failed check into a negative result.
            _LOG.exception("COIP interruption observation failed")
            return unavailable(indices, "observation_failed")

    def _report(self, frames, shift, actor, prop, kin, pts, sampling, branch, layers):
        interaction = kin["interaction"]
        policy = InterruptionPolicy.model_validate(interaction["interruption"])
        n = len(pts)
        if kin.get("motion") == "in_place":
            raise AnalysisLimit("unsupported_motion")
        if not self.bank or len(self.purified) != n:
            raise AnalysisLimit("missing_bank")
        if (not 8 <= n <= MAX_FRAMES or len(self.bank) > MAX_POSES
                or max(len(self.bank), n) * actor.width * actor.height > 8_000_000):
            raise AnalysisLimit("raster_limit")
        # ffprobe writes best_effort_timestamp_time to six decimals.
        if any(abs(t - pts[0] - i / (n - 1)) > 1e-6 for i, t in enumerate(pts)):
            raise AnalysisLimit("unsupported_clock")
        positions, hands, gaps = measure(frames, shift, actor, prop, kin, self.bank)
        pixels = np.stack([_rgba(image) for image in self.bank])
        if ((pixels[..., 3] != 0) & (pixels[..., 3] != 255)).any():
            raise AnalysisLimit("nonbinary_bank")
        data = Evidence(position_mpx=positions, hand_mpx=hands, gap_mpx=gaps,
                        admitted=_support(pixels, self.purified))
        blocked = None
        progress = None
        if branch == "merged_only":
            blocked = "merged_only"
        elif branch != "parametric":
            blocked = "unsupported_branch"
        elif sampling.get("missing") or sampling.get("selected_risks"):
            blocked = "sampling_review"
        else:
            progress = _retained(pixels, data.progress, layers)
            if progress is None:
                blocked = "unverified_layer"
        groups = list(sampling.get("events", {}).values())
        groups.append(sampling.get("contact_coverage", {}).get("witnessed", ()))
        selected = set(sampling["indices"])
        required = [g for g in groups if selected.intersection(g)]
        replay = Replay(evidence=data, policy=policy, source_indices=sampling["indices"],
                        retained_mpx=progress, blocked=blocked,
                        excluded_indices=sampling.get("risks", ()), required_groups=required)
        report = analyze(replay)
        report.update(sensor="light_glove_red_marker_v1", branch=branch, pts_seconds=list(pts),
                      registration=list(shift), sampling_needs_review=bool(sampling.get("needs_review")),
                      missing_hand_frames=[i for i, h in enumerate(hands) if h is None],
                      missing_gap_frames=[i for i, g in enumerate(gaps) if g is None])
        if "feasible_poses" in report:
            report["disputed_rgba_pixels"] = _disagreement(pixels, report["feasible_poses"],
                                                           self.purified)
        return report
