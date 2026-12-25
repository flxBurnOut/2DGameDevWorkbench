"""Bounded event selection on the actual, single playback branch."""
from __future__ import annotations

from fractions import Fraction
from typing import Any, Sequence

from .backends.tokenhub_video import resample_indices
from .contact_order import order_risks
from .interaction_policy import cumulative_tick_boundaries, slot_boundaries_seconds, window_indices
from .temporal_rd import (
    DEFAULT_BASE_HZ,
    ExposureSheet,
    RationalClock,
    TemporalRDParams,
    TemporalTimeline,
    V2TemporalAdapter,
    build_interval_distortion_tables,
    check_declarative_feasibility,
    evaluate_delivered_frames_against_clip,
    solve_cap_matched_rd,
    solve_unconstrained_rd,
    solve_with_honest_fallback,
)


def choose_slots(pts, count, positions, events, risks, *, radius=1, strategy="S3",
                 allowed_at=None, hold_if_blocked=False):
    """Minimize missed events, squared displacement and native-time error on an ordered DAG."""
    uniform = resample_indices(pts, count)
    if len(positions) != len(pts) or len(events) > 8 or count < 2:
        raise ValueError("invalid sampling shape")
    if strategy not in ("S0", "S1", "S2", "S3") or (radius is not None and radius < 0):
        raise ValueError("invalid sampling policy")
    targets = [pts[0] + i*(pts[-1]-pts[0])/(count-1) for i in range(count)]
    bad = set(risks)
    if any(i < 0 or i >= len(pts) for i in [*bad, *(j for group in events.values() for j in group)]):
        raise ValueError("invalid event frame")
    bits = [sum(1 << bit for bit, group in enumerate(events.values()) if i in group)
            for i in range(len(pts))]
    step = (pts[-1]-pts[0])/max(1, len(pts)-1) or 1
    def describe(chosen, why):
        missing = [key for key, group in events.items() if not set(chosen).intersection(group)]
        errors = [round(1000*abs(pts[j]-target), 4) for j, target in zip(chosen, targets)]
        jumps = [abs(positions[j]-positions[i]) for i, j in zip(chosen, chosen[1:])
                 if positions[j] is not None and positions[i] is not None]
        return dict(indices=list(chosen), uniform=list(uniform), reason=why, missing=missing,
                    strategy=strategy, radius=radius, risks=sorted(bad), events=events,
                    selected_risks=sorted(set(chosen) & bad), max_jump=max(jumps, default=None),
                    native_error_ms=errors, playback_slots=count)
    if strategy == "S0" or len(pts) <= count:
        return describe(uniform, "uniform" if strategy == "S0" else "no_extra_frames")
    if 0 in bad or len(pts)-1 in bad:
        return describe(uniform, "unsafe_endpoint")
    if not any(p is not None for p in positions) and not events and not bad:
        return describe(uniform, "no_motion_evidence")
    states = {(0, bits[0]): (0., (0,))}
    for slot in range(1, count):
        center = uniform[slot]
        r = len(pts) if radius is None else radius
        allowed = [len(pts)-1] if slot == count-1 else range(max(slot, center-r),
                                                            min(len(pts)-count+slot, center+r)+1)
        nxt = {}
        available = [j for j in allowed if j not in bad and
                     (allowed_at is None or allowed_at(slot, j))]
        if hold_if_blocked and slot < count-1:
            for (i, covered), (cost, path) in states.items():
                if (not available or available[-1] <= i) and (allowed_at is None or allowed_at(slot, i)):
                    delay = ((pts[i] - targets[slot]) / step) ** 2
                    nxt[i, covered] = cost + delay, path + (i,)
        for j in available:
            for (i, covered), (cost, path) in states.items():
                if j <= i:
                    continue
                delta = ((pts[j] - targets[slot]) / step) ** 2
                if strategy == "S3" and positions[i] is not None and positions[j] is not None:
                    jump = abs(positions[j] - positions[i])
                    delta += jump**2 + (0.5 if not jump else 0.)
                key = j, covered | bits[j]
                value = cost + delta, path + (j,)
                if key not in nxt or value < nxt[key]:
                    nxt[key] = value
        states = nxt
    complete = states.get((len(pts)-1, (1 << len(events))-1))
    if not complete:
        return describe(uniform, "no_feasible_path")
    return describe(complete[1], "events")


def _grip_slots(pts, positions, risks, recorded, visible):
    """A stationary hold must precede both halves of the supported pushing stroke."""
    if not recorded or not visible:
        return None
    common = sorted(set(recorded["held"]) & set(visible["held"]))
    releases = [t["release"] for t in (recorded, visible)]
    if (not common or None in releases or abs(releases[0]-releases[1]) > 1
            or recorded["first_touch"] is None or visible["first_touch"] is None):
        return None
    release = max(releases)
    marks = {i: recorded["frames"][i]["marker_dx"] for i in common
             if abs(recorded["frames"][i]["marker_dx"]-visible["frames"][i]["marker_dx"]) <= 2}
    travel = max(marks.values(), default=0)
    if travel < 4 or release <= common[-1]:
        return None
    # No late regrasp can be used as a substitute for the initial contact.
    onset = min(i for i in marks if marks[i] >= 2)
    half = min(i for i in marks if marks[i] > travel/2)
    # Reserving only the hold can turn an entire reach into one abrupt cut.
    # Retain an interior frame up to first contact when one exists.
    touch = min(recorded["first_touch"], visible["first_touch"])
    events = dict(reach_window=list(range(1, min(touch+1, common[0]))),
                  grasp=[i for i in marks if i < onset and marks[i] == 0
                         and visible["frames"][i]["marker_dx"] == 0
                         and i in visible["closed"]],
                  push=[i for i in marks if onset <= i < half and marks[i] >= 2],
                  follow=[i for i in marks if i >= half and marks[i] > travel/2],
                  release=[release])
    if not all(events.values()):
        return None
    # A full playback interval is the maximum admissible temporal displacement.
    budget = (pts[-1]-pts[0])/7
    def within(slot, i):
        return abs(pts[i]-(pts[0]+budget*slot)) <= budget+1e-6
    missing = set(range(common[0], release)) - set(marks)
    result = choose_slots(pts, 8, positions, events, risks | missing, strategy="S2",
                          radius=None, allowed_at=within)
    if result["reason"] != "events" or result["selected_risks"]:
        return None
    result["max_offset_seconds"] = budget
    return result


def _part_edge(seq, i):
    if seq is None:
        return False
    row = seq["frames"][i]
    return (row["scope"] != "silhouette_proxy" and not row["scope"].startswith("missing")
            and row["contact"]["status"] == "adjacent")


def contact_coverage(
    window,
    pts,
    indices,
    fps,
    actual,
    source,
    *,
    hold_ticks: Sequence[int] | None = None,
    base_hz: int | float | None = None,
):
    """Keep planned, observable and displayed time separate. Never count a held slot twice."""
    native = window_indices(window, pts)
    witnessed = [i for i in native if _part_edge(actual, i) and _part_edge(source, i)]
    shown = [j for j, i in enumerate(indices) if i in witnessed]
    retained = sorted({indices[j] for j in shown})
    status = ("unobservable" if not native else "no_part_evidence" if not witnessed else
              "sampling_loss" if not retained else "partial" if retained != witnessed else "covered")
    if hold_ticks is not None:
        hz = float(base_hz if base_hz is not None else fps)
        bounds = cumulative_tick_boundaries(hold_ticks)
        total = bounds[-1]
        intervals = slot_boundaries_seconds(hold_ticks, hz)
        w0, w1 = float(window[0]) * total, float(window[1]) * total
        planned = [
            slot for slot, (a, b) in enumerate(zip(bounds, bounds[1:]))
            if b > w0 and a < w1
        ]
        display = [
            dict(slot=j, frame=indices[j], source_seconds=pts[indices[j]],
                 seconds=intervals[j][0], ends=intervals[j][1],
                 start_tick=bounds[j], end_tick=bounds[j + 1], hold_ticks=int(hold_ticks[j]))
            for j in shown
        ]
    else:
        planned = window_indices(window, range(len(indices)))
        display = [
            dict(slot=j, frame=indices[j], source_seconds=pts[indices[j]],
                 seconds=j/fps, ends=(j+1)/fps)
            for j in shown
        ]
    return dict(window=list(window), planned=planned,
                native=native, witnessed=witnessed, retained=retained, status=status,
                display=display)


def collect_v2_frame_risks(
    source,
    actual,
    audit: dict[str, Any],
    kin: dict[str, Any],
    *,
    allow_hinge_panel_waiver: bool = True,
) -> dict[str, Any]:
    """Shared V2 frame-risk collector used by both legacy event sampling and RD sampling (CR-H7).

    Combines contact/part failures, parametric recovery exclusions, source & delivered
    `order_risks()` (`before_contact`, `hinge_envelope`), `in_place` pre-onset/flash risks,
    and `translate` geometry-proxy risks while preserving the independently evidenced
    `projecting_handle` exception.
    """
    risks: set[int] = set()
    if audit.get("delivered_prop_mode") == "parametric":
        fb = audit.get("fallback_audit", {})
        risks.update(fb.get("oom_frames", ()))
        risks.update(fb.get("appearance_error_frames", ()))

    early: set[int] = set()
    envelope: set[int] = set()
    motion = kin.get("motion")
    order = None
    for observation in (source, actual):
        if not observation or not observation.get("frames"):
            continue
        rows = observation["frames"]
        layer_order = observation.get("order") or order_risks(rows, kin)
        if observation is actual:
            order = layer_order
        early.update(layer_order["before_contact"])
        envelope.update(layer_order["hinge_envelope"])
        risks.update(v["index"] for v in observation.get("failures", ()))
        if motion == "in_place":
            onset = observation.get("response")
            if onset is not None or not (kin.get("interaction") or {}).get("reversible"):
                before = range(onset) if onset is not None else range(1, len(rows) - 1)
                risks.update(i for i in before if (rows[i].get("activation") or 0) >= 0.5)
        if motion == "translate" and not observation.get("required"):
            risks.update(v["index"] for v in rows[1:-1]
                         if v["contact"]["valid"] and v["contact"]["shared_edge"] < 2)

    rows = actual["frames"] if actual else ()
    explained: set[int] = set()
    if (
        allow_hinge_panel_waiver
        and source and rows
        and motion == "hinge_swing"
        and kin.get("experiments", {}).get("hinge_panel")
        and kin.get("target_box")
        and len(source["frames"]) == len(rows)
    ):
        # Require independent agreement on both layers. Never waive early motion,
        # contact failures, out-of-range extents or reconstruction warnings.
        limit = max(abs(rows[0]["position"] or 0), abs(rows[-1]["position"] or 0))

        def supported(track, i):
            row = track[i]
            if not (
                row.get("projecting_handle") is True
                and row["span"]
                and min(row["span"]) > 1
                and max(row["span"]) <= limit
            ):
                return False
            first, last = track[0]["position"], track[-1]["position"]
            x, previous = row["position"], track[i - 1]["position"]
            return (
                None not in (first, last, x, previous)
                and first < 0 < last
                and abs(x - previous) <= 0.5 * (last - first)
            )

        # An isolated match can be a stray second handle at an abrupt cut.
        evidence = {
            i
            for i in envelope
            if 0 < i < len(rows) - 1 and supported(rows, i) and supported(source["frames"], i)
        }
        explained = {i for i in evidence if i - 1 in evidence or i + 1 in evidence}

    geometry_risks = risks | (envelope - explained)
    risks.update(early)
    risks.update(envelope - explained)

    return dict(
        risks=risks,
        geometry_risks=geometry_risks,
        before_contact=early,
        hinge_envelope=sorted(envelope),
        explained=explained,
        order=order,
    )


def _resolve_rd_total_ticks(
    clock: RationalClock,
    kin: dict[str, Any],
    *,
    total_ticks: int | None,
    base_hz: int,
) -> int:
    """Resolve frozen delivery total_ticks without guessing from source duration (CR-H5)."""
    if type(base_hz) is not int or base_hz != DEFAULT_BASE_HZ:
        raise ValueError(f"RD delivery requires canonical base_hz={DEFAULT_BASE_HZ}, got {base_hz!r}")

    if total_ticks is not None:
        if type(total_ticks) is not int:
            raise ValueError(f"total_ticks must be an integer, got {total_ticks!r}")
        ticks = total_ticks
    elif kin.get("delivery_total_ticks") is not None:
        raw_ticks = kin["delivery_total_ticks"]
        if type(raw_ticks) is not int:
            raise ValueError(f"kin['delivery_total_ticks'] must be an integer, got {raw_ticks!r}")
        ticks = raw_ticks
    elif kin.get("duration_seconds") is not None:
        dur = Fraction(str(kin["duration_seconds"]))
        ticks_frac = dur * base_hz
        if ticks_frac.denominator != 1:
            raise ValueError(f"kin['duration_seconds']={dur} does not map to integral {base_hz} Hz ticks")
        ticks = int(ticks_frac)
    else:
        raise ValueError(
            "sample_branch_rd requires explicit total_ticks (24 or 48) or frozen kin['delivery_total_ticks']"
        )

    if "delivery_total_ticks" in kin and (
        type(kin["delivery_total_ticks"]) is not int or kin["delivery_total_ticks"] != ticks
    ):
        raise ValueError("delivery_total_ticks contradicts the frozen RD clock")
    if "duration_seconds" in kin and Fraction(str(kin["duration_seconds"])) * base_hz != ticks:
        raise ValueError("duration_seconds contradicts the frozen RD clock")
    if ticks not in (24, 48):
        raise ValueError(f"unsupported RD total_ticks={ticks}; expected 24 (1s) or 48 (2s)")

    dur_s = clock.duration_seconds
    if ticks == 24 and not (Fraction(1, 2) <= dur_s <= Fraction(3, 2)):
        raise ValueError(
            f"source clock duration ({float(dur_s):.4f}s) is incompatible with 24-tick (1s) RD delivery"
        )
    if ticks == 48 and not (Fraction(3, 2) < dur_s <= Fraction(5, 2)):
        raise ValueError(
            f"source clock duration ({float(dur_s):.4f}s) is incompatible with 48-tick (2s) RD delivery"
        )
    return ticks


def sample_branch_rd(
    clock: RationalClock,
    frames_rgba,
    source_obs,
    actual_obs,
    audit: dict[str, Any],
    kin: dict[str, Any],
    *,
    k: int = 8,
    total_ticks: int | None = None,
    base_hz: int = DEFAULT_BASE_HZ,
    params: TemporalRDParams | None = None,
    v2_vetoes: Sequence[str] = (),
    frame_eligible: Sequence[bool] | None = None,
    fallback_frames_rgba=None,
) -> dict[str, Any]:
    """Opt-in Phase 2 constrained RD variable-hold sampling on the rational presentation clock."""
    if clock.is_vfr:
        raise ValueError("Route A RD sampling does not accept variable-frame-rate (VFR) clocks")
    pts = list(clock.pts_floats)
    ticks = _resolve_rd_total_ticks(clock, kin, total_ticks=total_ticks, base_hz=base_hz)
    rd_params = params if params is not None else (
        TemporalRDParams.for_2s() if ticks >= 48 else TemporalRDParams.for_1s()
    )
    uniform = resample_indices(pts, k)

    # Combine V2 geometry/order/contact/recovery exclusions monotonically into frame_eligible (CR-H7).
    n = clock.num_frames
    elig = [True] * n if frame_eligible is None else [bool(v) for v in frame_eligible]
    risk_info = collect_v2_frame_risks(
        source_obs, actual_obs, audit, kin, allow_hinge_panel_waiver=True,
    )
    risks: set[int] = set(risk_info["risks"])
    for r in risks:
        if 0 <= r < n:
            elig[r] = False

    tables = build_interval_distortion_tables(frames_rgba, clock, ticks)
    dist = tables["pairwise_rgb_l1"]
    tick_cost = tables["tick_rgb_l1"]

    effective_vetoes = list(v2_vetoes)
    if source_obs is None and "missing_source_observation" not in effective_vetoes:
        effective_vetoes.append("missing_source_observation")
    if actual_obs is None and "missing_delivered_observation" not in effective_vetoes:
        effective_vetoes.append("missing_delivered_observation")

    if source_obs is None:
        timeline = TemporalTimeline(
            clock=clock,
            motion=str(kin.get("motion", "in_place")),
            q=(0.0,) * n,
            valid=(False,) * n,
            contact_states=("unknown",) * n,
            measured_contact_states=("unknown",) * n,
            delivered_contact_states=None,
            eligible=tuple(elig),
            onset_floor=rd_params.geometric_onset_floor,
            completion_threshold=rd_params.completion_threshold,
            appearance=str(kin.get("motion", "in_place")) == "in_place",
            reversible=bool((kin.get("interaction") or {}).get("reversible", False)),
            contact_first=False,
            contact_first_source="merged_only_no_source_obs",
            continuous=False,
            strict=False,
            touch=None,
            on=None,
            done=None,
            release=None,
            v2_vetoes=tuple(dict.fromkeys(effective_vetoes)),
        )
    else:
        adapter = V2TemporalAdapter(rd_params)
        timeline = adapter.adapt(
            clock,
            kin,
            source_obs,
            delivered_observation=actual_obs,
            frame_eligible=elig,
            v2_vetoes=effective_vetoes,
        )

    solved = solve_with_honest_fallback(
        timeline, dist, tick_cost, k=k, m=ticks, base_hz=base_hz, params=rd_params, eligible=timeline.eligible,
    )

    cand_sheet = solved["candidate_sheet"]
    cand_indices = list(cand_sheet.source_indices) if cand_sheet is not None else None
    cand_holds = list(cand_sheet.hold_ticks) if cand_sheet is not None else None
    cand_reasons = list(solved["reasons"])
    cand_audit = solved["audit"]
    window = (kin.get("interaction") or {}).get("contact")

    cand_report: dict[str, Any] | None = None
    contact_ok = True
    if window is not None and cand_sheet is not None:
        if source_obs is not None and actual_obs is not None:
            cand_report = contact_coverage(
                window, pts, cand_indices, float(cand_sheet.base_hz), actual_obs, source_obs,
                hold_ticks=cand_holds, base_hz=cand_sheet.base_hz,
            )
            contact_ok = bool(cand_report["retained"]) and cand_report["status"] not in (
                "unobservable",
                "no_part_evidence",
                "sampling_loss",
            )
        else:
            contact_ok = False
        if not contact_ok and "missing_required_contact_coverage" not in cand_reasons:
            cand_reasons.append("missing_required_contact_coverage")

    candidate_passed = (
        bool(solved["dual_track_feasible"])
        and bool((cand_audit or {}).get("causal_ok"))
        and contact_ok
    )

    rejected_candidate_diagnostics: dict[str, Any] | None = None
    fallback_schedule_audit: dict[str, Any] | None = None
    final_report: dict[str, Any] | None = cand_report
    missing: list[str] = []

    if candidate_passed:
        sheet = cand_sheet
        indices = cand_indices
        holds = cand_holds
        final_reasons: list[str] = []
        final_audit = cand_audit
        fallback_mode = None
        delivered_distortion = evaluate_delivered_frames_against_clip(
            [frames_rgba[i] for i in indices], holds, frames_rgba, clock, ticks,
        )
    else:
        # CR-H8: Keep rejected candidate diagnostics separate and re-solve fallback against
        # the independent purified merged reference (never rejected dual-track pixels).
        rejected_candidate_diagnostics = {
            "candidate_indices": cand_indices,
            "candidate_hold_ticks": cand_holds,
            "candidate_objective_cost": float(cand_sheet.objective_cost) if cand_sheet is not None else None,
            "candidate_reasons": sorted(set(cand_reasons)),
            "candidate_audit": cand_audit,
            "candidate_contact_coverage": cand_report,
        }
        merged_ref = fallback_frames_rgba if fallback_frames_rgba is not None else frames_rgba
        fb_tables = build_interval_distortion_tables(merged_ref, clock, ticks)
        fb_dist = fb_tables["pairwise_rgb_l1"]
        fb_tick_cost = fb_tables["tick_rgb_l1"]

        fb_raw = solve_cap_matched_rd(
            timeline, fb_dist, fb_tick_cost, k, ticks, base_hz=base_hz, params=rd_params,
        )
        fallback_mode = "cap_matched_merged"
        enforce_caps = True
        if fb_raw is None:
            fb_raw = solve_unconstrained_rd(
                timeline, fb_dist, fb_tick_cost, k, ticks, base_hz=base_hz, params=rd_params,
            )
            fallback_mode = "unconstrained_merged"
            enforce_caps = False
        if fb_raw is None:
            raise ValueError("No feasible merged fallback exposure sheet exists")

        sheet = ExposureSheet.from_schedule(
            source_indices=fb_raw.source_indices,
            hold_ticks=fb_raw.hold_ticks,
            pts_seconds=fb_raw.pts_seconds,
            base_hz=fb_raw.base_hz,
            objective_cost=fb_raw.objective_cost,
            mode="merged_fallback",
        )
        fb_ok, fb_violations = check_declarative_feasibility(
            timeline,
            fb_dist,
            sheet.source_indices,
            sheet.hold_ticks,
            expected_k=k,
            expected_total_ticks=ticks,
            expected_base_hz=base_hz,
            params=rd_params,
            health=False,
            causal=False,
            merged=True,
            endpoint_policy="pinned",
            enforce_hold_cap=enforce_caps,
            enforce_source_gap=enforce_caps,
        )
        if not fb_ok:
            raise ValueError(f"Merged fallback exposure sheet failed schedule audit: {fb_violations}")
        fallback_schedule_audit = {
            "mode": fallback_mode,
            "schedule_ok": True,
            "violations": [],
            "expected_k": k,
            "expected_total_ticks": ticks,
            "expected_base_hz": base_hz,
        }
        indices = list(sheet.source_indices)
        holds = list(sheet.hold_ticks)
        final_reasons = sorted(set(cand_reasons or ["infeasible_causal_sheet"]))
        final_audit = None
        if window is not None:
            # Rebuild coverage against actual=None so merged fallback never claims dual-track witnesses.
            final_report = contact_coverage(
                window, pts, indices, float(sheet.base_hz), None, source_obs,
                hold_ticks=holds, base_hz=sheet.base_hz,
            )
            missing.append("contact")
        delivered_distortion = evaluate_delivered_frames_against_clip(
            [merged_ref[i] for i in indices], holds, merged_ref, clock, ticks,
        )

    result: dict[str, Any] = dict(
        indices=indices,
        uniform=list(uniform),
        hold_ticks=holds,
        frame_durations=list(sheet.frame_durations),
        start_ticks=list(sheet.start_ticks),
        end_ticks=list(sheet.end_ticks),
        boundaries_ticks=list(sheet.boundaries_ticks),
        base_hz=sheet.base_hz,
        fps=sheet.base_hz,
        total_ticks=sheet.total_ticks,
        clock_version=sheet.clock_version,
        clock_duration_seconds=float(clock.duration_seconds),
        objective_cost=sheet.objective_cost,
        delivered_distortion=delivered_distortion,
        reason="rd_variable_hold" if candidate_passed else "rd_temporal_fallback",
        dual_track_feasible=bool(candidate_passed),
        temporal_reasons=final_reasons,
        temporal_audit=final_audit,
        fallback_mode=fallback_mode,
        fallback_schedule_audit=fallback_schedule_audit,
        rejected_candidate_diagnostics=rejected_candidate_diagnostics,
        missing=missing,
        strategy="rd_variable_hold",
        radius=None,
        risks=sorted(risks),
        before_contact=sorted(risk_info["before_contact"]),
        hinge_envelope=list(risk_info["hinge_envelope"]),
        events={},
        selected_risks=sorted(set(indices) & risks),
        playback_slots=k,
        held_slots=[],
        needs_review=not bool(candidate_passed),
        sheet=sheet,
    )
    if risk_info["explained"]:
        result["projecting_handle"] = sorted(risk_info["explained"])
    if final_report is not None:
        result["contact_coverage"] = final_report
    return result


def sample_branch(pts, actual, audit, kin, *, source=None):
    result = _select_branch(pts, actual, audit, kin, source=source)
    window = (kin.get("interaction") or {}).get("contact")
    if window is not None:
        report = contact_coverage(window, pts, result["indices"], 8., actual, source)
        result["contact_coverage"] = report
        if not report["retained"]:
            if "contact" not in result["missing"]:
                result["missing"].append("contact")
            result["needs_review"] = True
    return result


def _select_branch(pts, actual, audit, kin, *, source=None):
    enabled = ((kin.get("interaction") or {}).get("sampling") == "events"
               or kin.get("experiments", {}).get("sampling"))
    if actual is None:
        result = choose_slots(pts, 8, [None]*len(pts), {}, [], strategy="S0")
        result["reason"] = "merged_without_part_evidence"
        return result
    rows = actual["frames"]
    positions = [v["position"] for v in rows]
    events = {}
    motion = kin.get("motion")
    required = actual["required"]
    missing_contact = False
    if required:
        valid = [i for i in required if _part_edge(actual, i) and _part_edge(source, i)]
        if valid:
            events["contact"] = [valid[0]]
            events["hold"] = [valid[-1]]
        elif enabled:
            missing_contact = True
    risk_info = collect_v2_frame_risks(
        source, actual, audit, kin, allow_hinge_panel_waiver=bool(enabled),
    )
    risks = set(risk_info["risks"])
    geometry_risks = set(risk_info["geometry_risks"])
    early = set(risk_info["before_contact"])
    explained = set(risk_info["explained"])
    order = risk_info["order"]
    # Without part evidence prefer the uniform pose. Smoothness alone must never
    # promote an unverified hinge/lever transition over the original time slot.
    proxy_turn = motion in ("hinge_swing", "rotate_2d") and not events
    if order["contact_first"] and order["first_possible"] is not None:
        # Don't jump from approach straight to release by skipping a brief reach.
        # A silhouette edge is only a timing witness, never proof of a grip.
        reach = []
        for i in range(order["first_possible"], len(rows)):
            if rows[i]["contact"]["status"] == "separated" or (rows[i].get("axis_gap") or 0) > 0:
                break
            if rows[i]["contact"]["status"] == "adjacent":
                reach.append(i)
        if reach:
            events["reach"] = reach
    onset, tick = None, None
    phase_clock = bool(enabled and kin.get("experiments", {}).get("phase_clock"))
    onset_radius = 2
    if motion == "in_place" and actual["response"] is not None:
        onset = actual["response"]
        # An eight-frame export starts slots at j/8 s, not at j/7 of the clip.
        target = pts[onset] - pts[0]
        if phase_clock and pts[-1] > pts[0]:
            # The eight-slot package plays for one second even for a longer source.
            # Preserve source phase and keep the absolute timing difference below.
            target /= pts[-1] - pts[0]
            onset_radius = max(2, (len(pts)-1 + 11)//12)
        tick = min(range(8), key=lambda j: abs(j/8 - target))
        events["activation"] = [i for i in range(onset, len(rows))
                                if (rows[i]["activation"] or 0) >= .5]
        risks.update(i for i in range(onset) if (rows[i]["activation"] or 0) >= .5)
    elif motion == "in_place" and not (kin.get("interaction") or {}).get("reversible"):
        # An isolated flash without a sustained activation is not a valid onset.
        risks.update(i for i in range(1, len(rows)-1) if (rows[i]["activation"] or 0) >= .5)
    if motion == "translate" or (motion in ("hinge_swing", "rotate_2d") and not proxy_turn):
        start, end = positions[0], positions[-1]
        if start is not None and end is not None and start != end:
            middle = [i for i, x in enumerate(positions) if x is not None and .1 < (x-start)/(end-start) < .9]
            if middle:
                events["transition"] = middle
        if motion == "translate" and not required:
            # Geometry proxy only. No claim that a push was prescribed for this frame.
            risks.update(v["index"] for v in rows[1:-1]
                         if v["contact"]["valid"] and v["contact"]["shared_edge"] < 2)
    strategy = ("S2" if proxy_turn or onset is not None else "S3") if enabled else "S0"

    centers = resample_indices(pts, 8)

    def consistent(slot, i):
        if onset is None:
            return True
        if slot < tick:
            return i < onset
        if slot == tick:
            center = centers[slot]
            if 0 < slot < 7 and abs(onset-center) <= onset_radius and onset not in risks:
                return i == onset
            return i in events["activation"]
        return i >= onset

    def select(required_events, *, check_clock=True):
        return choose_slots(pts, 8, positions, required_events, risks, strategy=strategy,
                            radius=onset_radius if onset is not None else 1, hold_if_blocked=True,
                            allowed_at=consistent if check_clock else None)

    result = select(events)
    if enabled and result["reason"] == "no_feasible_path":
        # Preserve hard vetoes even if a positive event or playback tick is impossible.
        fallback = select({}, check_clock=False)
        if fallback["reason"] == "events":
            result = fallback
            result.update(reason="infeasible_events", events=events,
                          missing=[k for k, v in events.items() if not set(result["indices"]).intersection(v)])
    if enabled and result["reason"] == "unsafe_endpoint" and len(pts) > 8:
        # Fixed endpoints remain visible and flagged, but must not disable protection inside.
        internal = risks - {0, len(pts)-1}
        reason = "unsafe_endpoint"
        if len(pts)-1 in early and order["first_possible"] is None:
            # The specified hand never reached the object. A different limb may
            # have moved. Keep every contradiction in the review, but do not
            # freeze the entire clip around an impossible part constraint.
            outline = next((i for i, row in enumerate(rows) if row.get("outline_gap") == 0), None)
            if outline is not None:
                internal -= {i for i in early if i >= outline and i not in geometry_risks}
                reason = "unverified_part_contact"
        safe = choose_slots(pts, 8, positions, {}, internal, strategy="S2", hold_if_blocked=True)
        result.update(safe, reason=reason, risks=sorted(risks), events=events,
                      selected_risks=sorted(set(safe["indices"]) & risks),
                      missing=[k for k, v in events.items() if not set(safe["indices"]).intersection(v)])
    if missing_contact:
        result["missing"].append("contact")
        if result["reason"] == "events":
            result["reason"] = "missing_contact_evidence"
    if (enabled and motion == "hinge_swing" and kin.get("experiments", {}).get("grip_timing")
            and proxy_turn and not required and len(pts) > 8):
        recorded = audit["fallback_audit"].get("projection", {}).get("grip")
        alternative = None if early else _grip_slots(
            pts, positions, risks, recorded, actual.get("visible_grip"))
        if alternative:
            result = alternative
            result["grip_timing"] = "confirmed_order"
        else:
            result["grip_timing"] = "insufficient_or_infeasible"
    chosen = result["indices"]
    if explained:
        result["projecting_handle"] = sorted(explained)
    held = [s for s in range(1, len(chosen)) if chosen[s] == chosen[s-1]]
    result.update(before_contact=sorted(early), hinge_envelope=order["hinge_envelope"], held_slots=held,
                  needs_review=bool(held or result["selected_risks"] or result["missing"]
                                    or result["reason"] == "infeasible_events" or proxy_turn))
    if onset is not None:
        lit = next((j for j, i in enumerate(chosen) if (rows[i]["activation"] or 0) >= .5), None)
        result.update(activation_index=onset, activation_slot=lit, target_slot=tick,
                      activation_error_ms=round(1000*(lit/8 - pts[onset] + pts[0]), 3)
                      if lit is not None else None)
        if phase_clock:
            result.update(source_span_ms=round(1000*(pts[-1]-pts[0]), 3),
                          activation_phase_error_ms=round(1000*(lit/8 - target), 3)
                          if lit is not None else None)
    return result
