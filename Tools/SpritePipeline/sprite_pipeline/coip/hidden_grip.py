"""Research alternative to a full re-render. Never overwrite a measured pixel."""
from __future__ import annotations

from itertools import groupby

import numpy as np
from PIL import Image

from .interaction_quality import alpha
from .stage_ops import place_on_canvas


def sections(result):
    """Separate invalid frames before grouping. No hold extension or extrapolation."""
    projection = result.projection_audit
    if not projection.get("grip") or "low_observability_exceeded" in result.rejection_reasons:
        return [], []
    grip = projection["grip"]
    coupling = result.recomposited_coupling_delta
    bad = (set(result.oom_frames) | set(result.appearance_error_frames)
           | set(result.bridged_low_obs_frames) | set(projection["grip_regressions"])
           | set(coupling["candidate_grasp_detach_regression_frames"]))
    poses = [projection["poses"][k] for k in result.candidate_indices]
    eligible = []
    for i in grip["held"]:
        row = grip["frames"][i]
        if (i in bad or not 0 < i < len(poses)-1 or abs(poses[i]["dx"]-row["marker_dx"]) > 1
                or abs(poses[i]["dx"]-row["hand_dx"]) > 2):
            continue
        eligible.append(i)
    # Split at discontinuities, even when both sides happen to fit the same donor.
    segments = []
    for _, group in groupby(enumerate(eligible), key=lambda x: x[1]-x[0]):
        run = []
        for _, i in group:
            if run and abs(poses[i]["dx"]-poses[run[-1]]["dx"]) > 3:
                if len(run) >= 3:
                    segments.append(run)
                run = []
            run.append(i)
        if len(run) >= 3:
            segments.append(run)
    return eligible, segments


def recover_hidden(rig, result, registered, visible, actors):
    """Add only the rigid fitting under known opaque hand pixels in the playable copy."""
    eligible, segments = sections(result)
    allowed = {i for run in segments for i in run}
    props, counts = [], []
    source = rig.parts.attachments["handle"]
    for i, (obs, delivered, actor) in enumerate(zip(registered, visible, actors, strict=True)):
        prop = delivered.measured.prop
        count = 0
        if i in allowed:
            dx = result.projection_audit["poses"][result.candidate_indices[i]]["dx"]
            fitting = place_on_canvas(source, prop.size, (dx, 0))
            # Require both observed and final actor coverage and unambiguous ownership.
            write = (alpha(fitting) & ~alpha(prop) & ~alpha(obs.measured.prop)
                     & (np.asarray(actor)[..., 3] == 255)
                     & (np.asarray(obs.measured.actor)[..., 3] == 255)
                     & (np.asarray(obs.measured.unresolved) == 0)
                     & (np.asarray(delivered.measured.unresolved) == 0))
            if write.any():
                patched = Image.composite(fitting, prop, Image.fromarray(write))
                if Image.alpha_composite(patched, actor).tobytes() != Image.alpha_composite(prop, actor).tobytes():
                    raise ValueError("hidden fitting changed visible pixels")
                prop = patched
                count = int(write.sum())
        props.append(prop)
        counts.append(count)
    return props, dict(eligible=eligible, segments=segments, added=counts,
                       added_total=sum(counts), visible_writes=0, source_mode=result.mode)
