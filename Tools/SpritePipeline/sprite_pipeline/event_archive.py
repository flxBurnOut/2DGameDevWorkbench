"""Dependency-free COIP schedule checks shared with the Godot staging CLI."""

from itertools import accumulate


CLOCK_KEYS = ("clock_version", "base_hz", "total_ticks", "hold_ticks", "frame_durations")


def merged_branch(verdict):
    if verdict == "PASS_DUAL_TRACK":
        return "recomposited_dual_tracks"
    if verdict == "FALLBACK_MERGED":
        return "purified_merged_fallback"
    raise ValueError("invalid event verdict")


def check_schedule(holder, stage, *, required=()):
    """Check every redundant declaration against an already validated v2 stage."""
    if not isinstance(holder, dict):
        raise ValueError("invalid v2 clock record")
    bounds = list(accumulate(stage["hold_ticks"], initial=0))
    expected = {key: stage[key] for key in CLOCK_KEYS}
    expected.update(fps=24, pts_seconds=stage["pts_seconds"],
                    source_indices=stage["source_indices"], indices=stage["source_indices"],
                    package_source_indices=stage["source_indices"], boundaries_ticks=bounds,
                    start_ticks=bounds[:-1], end_ticks=bounds[1:])
    for key, value in expected.items():
        if key not in holder and key not in required:
            continue
        got = holder.get(key)
        if isinstance(value, list):
            types = (int, float) if key == "pts_seconds" else (int,)
            valid = isinstance(got, list) and all(type(n) in types for n in got)
        else:
            valid = type(got) is int or (key == "fps" and type(got) is float)
        if not valid or got != value:
            raise ValueError(f"{key} disagrees with canonical stage clock (变拍时钟不一致)")


def check_interruption(score, stage, verdict):
    """Optional diagnostics are shadow-only on legacy and variable-hold tracks."""
    if not isinstance(score, dict):
        raise ValueError("invalid event measurements")
    quality = score.get("interaction_quality")
    if quality is None:
        return
    if not isinstance(quality, dict):
        raise ValueError("invalid interaction_quality")
    audit = quality.get("interruption")
    if audit is None:
        return
    if (not isinstance(audit, dict) or type(audit.get("version")) is not int or audit["version"] != 1
            or audit.get("mode") != "shadow" or audit.get("status") != "experimental"
            or audit.get("applied_to_playback") is not False or audit.get("applied_to_measured_tracks") is not False):
        raise ValueError("invalid interruption audit metadata")
    replay = audit.get("replay")
    if replay is not None and not isinstance(replay, dict):
        raise ValueError("invalid interruption replay")
    for holder in (audit, replay):
        if holder is None:
            continue
        if "hold_ticks" in stage:
            check_schedule(holder, stage, required=("source_indices",) if holder is audit else ())
        elif holder is audit or "source_indices" in holder:
            indices = holder.get("source_indices")
            if indices != stage["source_indices"] or any(type(i) is not int for i in indices):
                raise ValueError("interruption source_indices disagree with stage")
    sync = audit.get("synchronization")
    action = sync.get("action") if isinstance(sync, dict) else None
    kr = score.get("kinematic_reconstruction")
    if action != "review" and not (
        "hold_ticks" not in stage and action in ("ask", "direct") and verdict == "PASS_DUAL_TRACK"
        and isinstance(kr, dict) and kr.get("delivered_prop_mode") == "parametric"
        and audit.get("branch") == "parametric" and replay is not None and replay.get("retained_mpx") is not None
    ):
        raise ValueError("invalid interruption synchronization action")


def check_measurements(score, stage, verdict):
    if not isinstance(score, dict):
        raise ValueError("missing v2 measurements")
    kr = score.get("kinematic_reconstruction")
    if not isinstance(kr, dict) or kr.get("applied_to_measured_tracks") is not False:
        raise ValueError("missing or invalid kinematic_reconstruction (测量记录不一致)")
    if kr.get("package_verdict") != verdict or kr.get("merged_source") != merged_branch(verdict):
        raise ValueError("measurement branch disagrees with manifest verdict")
    if score.get("applied_to_measured_tracks") is not False:
        raise ValueError("invalid measurement ownership")
    accounts = score.get("accounts")
    if not isinstance(accounts, dict) or not all(k in accounts for k in ("Pre_Calibration", "Post_L1", "after_local_repair")):
        raise ValueError("measurements missing required accounts")
    if verdict == "FALLBACK_MERGED" and (not isinstance(score.get("reasons"), list) or not score["reasons"]):
        raise ValueError("merged delivery requires fallback reasons")
    if "interaction_quality" in score:
        quality = score["interaction_quality"]
        if not isinstance(quality, dict) or quality.get("applied_to_measured_tracks") is not False:
            raise ValueError("invalid quality measurement ownership")
    check_schedule(kr, stage, required=("package_source_indices",))
    check_schedule(kr.get("temporal_rd"), stage, required=(*CLOCK_KEYS, "boundaries_ticks"))
    sampling = kr.get("sampling")
    check_schedule(sampling, stage, required=(*CLOCK_KEYS, "indices", "fps"))
    check_schedule(sampling.get("exposure_sheet"), stage, required=(*CLOCK_KEYS, "source_indices"))
    if "exposure_sheet" in kr:
        check_schedule(kr["exposure_sheet"], stage)
    for parent in (score, score.get("interaction_quality", {})):
        check_schedule(parent, stage)
        for key in ("temporal_rd", "sampling", "exposure_sheet"):
            if key in parent:
                check_schedule(parent[key], stage)
        child = parent.get("sampling", {})
        if "exposure_sheet" in child:
            check_schedule(child["exposure_sheet"], stage)
    check_interruption(score, stage, verdict)


def check_zip_prefixes(files, directories):
    """A file cannot also be an ancestor, regardless of member order."""
    for name in files | directories:
        parts = name.split("/")
        if any("/".join(parts[:i]) in files for i in range(1, len(parts))):
            raise ValueError("file/directory path collision in ZIP")
