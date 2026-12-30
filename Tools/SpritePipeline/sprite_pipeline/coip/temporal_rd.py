"""Phase 2 Core: Exact Rational Clock, Interval-Integrated Distortion, V2 Adapter & Constrained RD DP.

Implements the Route A Improvement 2 contracts (Rev 3 §5.2, R2-H5, R2-H6, R2-M4, H11-H14, M6-M8):
  1. Exact `fractions.Fraction` presentation-interval clock (`RationalClock`), sidecar schema
     helpers (`clock_sidecar_path`, `publish_clock_sidecar`, `load_clock_sidecar`), exact
     rational endpoint mapping `b_i = M * (u_i - u_0) / (u_N - u_0)` and overlap weights `W`.
  2. Canonical premultiplied-RGBA foreground-union RGB-L1 pairwise matrix `D`, separate
     Alpha/silhouette L1 matrix `A`, `C = D W^T`, and direct numerical integration oracle
     `direct_interval_distortion_oracle`.
  3. Zero-V3-import `V2TemporalAdapter` consuming V2 observation structs (`interaction_quality.py` /
     `event_sampling.py`) across all 4 motion families (`translate`, `rotate_2d`, `hinge_swing`,
     `in_place`), preserving tri-state `unknown` contact, reversible and non-contact-first
     profiles, measured-vs-delivered evidence separation, and monotonic V2 vetoes.
  4. Exact rational millisecond bounds (`TemporalRDParams`), canonical `ExposureSheet`
     (`clock_version=1`, `base_hz=24`, positive integer `hold_ticks == frame_durations`),
     `solve_constrained_rd_dp`, `solve_cap_matched_rd`, `solve_unconstrained_rd`,
     `solve_with_honest_fallback`, independent `audit_delivered_sheet`, independent declarative
     feasibility oracle `check_declarative_feasibility`, `solve_constrained_rd_exhaustive`,
     `verify_constrained_rd_exactness`, and exact round-half-up GIF centisecond timing
     (`build_gif_delays_cs`, `build_gif_delays_ms`).

Dependencies: stdlib + numpy + PIL + existing V2 COIP modules ONLY (zero V3 imports).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction
import itertools
import json
import math
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

import numpy as np
from PIL import Image

from .interaction_policy import window_indices

CLOCK_SCHEMA_VERSION = 1
DEFAULT_BASE_HZ = 24
SUPPORTED_MOTIONS = ("translate", "rotate_2d", "hinge_swing", "in_place")
VALID_CONTACT_STATES = ("contact", "separated", "unknown")
VALID_ENDPOINT_POLICIES = ("pinned", "free")

PRE, TOUCHED, MOVING, DONE, RELEASED = range(5)

_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_NA_TOKENS = frozenset({"", "n/a", "na", "none", "null"})


# ---------------------------------------------------------------------------
# Basic Validation & Exact Rational Helpers
# ---------------------------------------------------------------------------


def _is_int(value: object) -> bool:
    return isinstance(value, (int, np.integer)) and not isinstance(value, bool)


def _require_int(value: object, name: str) -> int:
    if not _is_int(value):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    return int(value)


def _require_positive_int(value: object, name: str) -> int:
    parsed = _require_int(value, name)
    if parsed < 1:
        raise ValueError(f"{name} must be a positive integer, got {parsed}")
    return parsed


def _parse_optional_int(value: object, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} cannot be a bool")
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.lower() in _NA_TOKENS:
            return None
        if re.fullmatch(r"[+-]?[0-9]+", text):
            return int(text)
    raise ValueError(f"invalid integer for {name}: {value!r}")


def _parse_fraction(value: object, name: str, *, allow_zero: bool = False, allow_negative: bool = False) -> Fraction:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a rational number, got {value!r}")
    if isinstance(value, Fraction):
        result = value
    elif isinstance(value, (int, np.integer)):
        result = Fraction(int(value), 1)
    elif isinstance(value, (float, np.floating)):
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError(f"{name} must be finite, got {value!r}")
        result = Fraction(str(fval))
    elif isinstance(value, str):
        text = value.strip()
        if text.lower() in _NA_TOKENS:
            raise ValueError(f"{name} is missing or N/A")
        try:
            result = Fraction(text)
        except (ValueError, ZeroDivisionError) as exc:
            raise ValueError(f"invalid rational value for {name}: {value!r}") from exc
    else:
        raise ValueError(f"unsupported rational type for {name}: {type(value).__name__}")
    if not allow_negative and result < 0:
        raise ValueError(f"{name} must be nonnegative, got {result}")
    if not allow_zero and result == 0:
        raise ValueError(f"{name} must be nonzero, got {result}")
    return result


def _parse_optional_fraction(
    value: object,
    name: str,
    *,
    allow_zero: bool = False,
    allow_negative: bool = False,
) -> Fraction | None:
    if value is None:
        return None
    if isinstance(value, str) and value.strip().lower() in _NA_TOKENS:
        return None
    if isinstance(value, str) and value.strip() in ("0/0",):
        return None
    return _parse_fraction(value, name, allow_zero=allow_zero, allow_negative=allow_negative)


def _fraction_to_pair(value: Fraction) -> list[int]:
    return [int(value.numerator), int(value.denominator)]


def _pair_to_fraction(value: object, name: str, *, allow_zero: bool = False, allow_negative: bool = False) -> Fraction:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        num = _require_int(value[0], f"{name}[0]")
        den = _require_positive_int(value[1], f"{name}[1]")
        frac = Fraction(num, den)
        if not allow_negative and frac < 0:
            raise ValueError(f"{name} must be nonnegative, got {frac}")
        if not allow_zero and frac == 0:
            raise ValueError(f"{name} must be nonzero, got {frac}")
        return frac
    return _parse_fraction(value, name, allow_zero=allow_zero, allow_negative=allow_negative)


def round_half_up_fraction(value: Fraction) -> int:
    """Exact deterministic round-half-up: floor(x + 1/2) in exact rational arithmetic."""
    if not isinstance(value, Fraction):
        value = _parse_fraction(value, "value", allow_zero=True, allow_negative=True)
    # floor(a/b + 1/2) = floor((2a + b) / (2b)) using Python floor division.
    return (2 * value.numerator + value.denominator) // (2 * value.denominator)


def ms_to_max_ticks(max_ms: Fraction | int, base_hz: int | Fraction = DEFAULT_BASE_HZ) -> int:
    """Exact floor of max_ms converted to ticks at base_hz (never truncates rational ms)."""
    ms = _parse_fraction(max_ms, "max_ms", allow_zero=False, allow_negative=False)
    hz = _parse_fraction(base_hz, "base_hz", allow_zero=False, allow_negative=False)
    ratio = ms * hz / 1000
    return ratio.numerator // ratio.denominator


# ---------------------------------------------------------------------------
# 1. Exact Rational Clock, Sidecar Helpers & Interval Overlap Weights
# ---------------------------------------------------------------------------


def clock_sidecar_path(video_digest: str, schema_version: int = CLOCK_SCHEMA_VERSION) -> str:
    """Versioned source-clock sidecar path keyed by verified video SHA-256 and schema version.

    Kept strictly separate from immutable `coip-video/{digest}.json` and request-specific
    delivery mappings so Wave 2 never mutates legacy `VideoFrames` or triggers `LedgerConflict`.
    """
    if not isinstance(video_digest, str) or not _DIGEST_RE.fullmatch(video_digest):
        raise ValueError("video_digest must be a 64-character lowercase hex SHA-256 digest")
    ver = _require_positive_int(schema_version, "schema_version")
    return f"coip-video-clock/v{ver}/{video_digest}.json"


@dataclass(frozen=True)
class RationalClock:
    """Exact rational source presentation clock preserving raw integer PTS and intervals."""

    time_base: Fraction
    raw_pts_ticks: tuple[int, ...]
    raw_start_ticks: int
    raw_end_ticks: Fraction
    boundaries_seconds: tuple[Fraction, ...]
    pts_seconds: tuple[Fraction, ...]
    raw_pts_seconds: tuple[Fraction, ...]
    intervals_seconds: tuple[tuple[Fraction, Fraction], ...]
    duration_seconds: Fraction
    terminal_duration_source: str
    frame_rate: Fraction | None = None
    is_vfr: bool = False
    schema_version: int = CLOCK_SCHEMA_VERSION

    @property
    def num_frames(self) -> int:
        return len(self.raw_pts_ticks)

    @property
    def pts_floats(self) -> tuple[float, ...]:
        return tuple(float(t) for t in self.pts_seconds)

    def map_boundaries_to_ticks(self, total_ticks: int) -> tuple[Fraction, ...]:
        return map_boundaries_to_ticks(self.boundaries_seconds, total_ticks)

    def overlap_weights(self, total_ticks: int, *, exact: bool = False) -> np.ndarray | list[list[Fraction]]:
        return interval_overlap_weights(self.intervals_seconds, total_ticks, exact=exact)

    def to_sidecar_dict(self, video_digest: str) -> dict[str, Any]:
        clock_sidecar_path(video_digest, self.schema_version)
        return {
            "schema_version": int(self.schema_version),
            "video_digest": video_digest,
            "frame_count": self.num_frames,
            "time_base": _fraction_to_pair(self.time_base),
            "raw_start_ticks": int(self.raw_start_ticks),
            "raw_pts_ticks": [int(v) for v in self.raw_pts_ticks],
            "raw_end_ticks": _fraction_to_pair(self.raw_end_ticks),
            "duration_seconds": _fraction_to_pair(self.duration_seconds),
            "terminal_duration_source": self.terminal_duration_source,
            "frame_rate": _fraction_to_pair(self.frame_rate) if self.frame_rate is not None else None,
            "is_vfr": bool(self.is_vfr),
        }

    @classmethod
    def from_ffprobe(
        cls,
        stream: Mapping[str, Any],
        frames: Sequence[Mapping[str, Any]],
        *,
        allow_cfr_inference: bool = False,
        allow_vfr: bool = False,
        duration_tolerance_s: Fraction = Fraction(1, 2_000_000),
    ) -> RationalClock:
        """Build an exact RationalClock from ffprobe stream + frame metadata dicts."""
        if not isinstance(stream, Mapping):
            raise ValueError("stream metadata must be a mapping")
        if not frames:
            raise ValueError("frames sequence must be non-empty")

        tb = _parse_fraction(stream.get("time_base"), "stream.time_base")
        pts_ticks: list[int] = []
        durations_ticks: list[int | None] = []
        for idx, frame in enumerate(frames):
            if not isinstance(frame, Mapping):
                raise ValueError(f"frame[{idx}] metadata must be a mapping")
            raw_pts = frame.get("pts")
            if raw_pts is None or (isinstance(raw_pts, str) and raw_pts.strip().lower() in _NA_TOKENS):
                raw_pts = frame.get("best_effort_timestamp")
            pts_val = _parse_optional_int(raw_pts, f"frames[{idx}].pts")
            if pts_val is None:
                raise ValueError(f"frames[{idx}] is missing integer PTS")
            pts_ticks.append(pts_val)

            raw_dur = frame.get("duration")
            if raw_dur is None or (isinstance(raw_dur, str) and raw_dur.strip().lower() in _NA_TOKENS):
                raw_dur = frame.get("pkt_duration")
            durations_ticks.append(_parse_optional_int(raw_dur, f"frames[{idx}].duration"))

        start_pts = _parse_optional_int(stream.get("start_pts"), "stream.start_pts")
        duration_ts = _parse_optional_int(stream.get("duration_ts"), "stream.duration_ts")
        duration_sec = _parse_optional_fraction(
            stream.get("duration"), "stream.duration", allow_zero=True, allow_negative=True,
        )
        # Validate consistency between ffprobe's exact duration_ts and decimal stream.duration (CR-H4).
        if duration_ts is not None and duration_sec is not None:
            exact_dur_sec = Fraction(duration_ts) * tb
            if abs(duration_sec - exact_dur_sec) > duration_tolerance_s:
                raise ValueError(
                    f"contradictory stream.duration ({duration_sec}s) vs duration_ts ({exact_dur_sec}s)"
                )
        avg_rate = _parse_optional_fraction(
            stream.get("avg_frame_rate"), "stream.avg_frame_rate", allow_zero=True, allow_negative=False,
        )
        r_rate = _parse_optional_fraction(
            stream.get("r_frame_rate"), "stream.r_frame_rate", allow_zero=True, allow_negative=False,
        )
        chosen_rate = avg_rate if (avg_rate is not None and avg_rate > 0) else (r_rate if (r_rate is not None and r_rate > 0) else None)

        return build_rational_clock(
            time_base=tb,
            pts_ticks=pts_ticks,
            frame_durations_ticks=durations_ticks,
            stream_start_ticks=start_pts,
            stream_duration_ticks=duration_ts,
            # ffprobe formats stream.duration as a 6-decimal float approximation of duration_ts * time_base.
            # Prefer exact integer duration_ts whenever present after verifying tolerance agreement above.
            stream_duration_seconds=None if duration_ts is not None else duration_sec,
            cfr_frame_rate=chosen_rate,
            allow_cfr_inference=allow_cfr_inference,
            allow_vfr=allow_vfr,
        )


def build_rational_clock(
    time_base: Fraction | str | int,
    pts_ticks: Sequence[int],
    *,
    frame_durations_ticks: Sequence[int | str | None] | None = None,
    stream_start_ticks: int | str | None = None,
    stream_duration_ticks: int | str | None = None,
    stream_duration_seconds: Fraction | str | int | float | None = None,
    cfr_frame_rate: Fraction | str | int | float | None = None,
    allow_cfr_inference: bool = False,
    allow_vfr: bool = True,
) -> RationalClock:
    """Build exact presentation intervals I_i = [u_i, u_{i+1}) with strict validation.

    Final frame duration fallback chain (H11, R2-H5, M6):
      1. Valid positive `frame_durations_ticks[-1]`
      2. Verified stream end (`stream_duration_ticks` or `stream_duration_seconds`)
      3. Explicit CFR inference (ONLY when `allow_cfr_inference=True` and clip is proven CFR)
    Rejects non-monotonic, duplicate, mismatched-length, zero/negative-duration,
    contradictory metadata, and unresolved terminal durations.
    """
    tb = _parse_fraction(time_base, "time_base", allow_zero=False, allow_negative=False)
    if not isinstance(pts_ticks, Sequence) or isinstance(pts_ticks, (str, bytes)) or len(pts_ticks) == 0:
        raise ValueError("pts_ticks must be a non-empty sequence of integers")
    pts = tuple(_require_int(v, f"pts_ticks[{i}]") for i, v in enumerate(pts_ticks))
    n = len(pts)

    for i in range(1, n):
        if pts[i] <= pts[i - 1]:
            raise ValueError(
                f"pts_ticks must be strictly increasing without duplicates: "
                f"pts[{i - 1}]={pts[i - 1]} >= pts[{i}]={pts[i]}"
            )

    parsed_durs: list[int | None] | None = None
    if frame_durations_ticks is not None:
        if not isinstance(frame_durations_ticks, Sequence) or isinstance(frame_durations_ticks, (str, bytes)):
            raise ValueError("frame_durations_ticks must be a sequence")
        if len(frame_durations_ticks) != n:
            raise ValueError(
                f"frame_durations_ticks length ({len(frame_durations_ticks)}) must match pts_ticks ({n})"
            )
        parsed_durs = [_parse_optional_int(v, f"frame_durations_ticks[{i}]") for i, v in enumerate(frame_durations_ticks)]
        for i, dur in enumerate(parsed_durs):
            if dur is not None and dur <= 0:
                raise ValueError(f"frame_durations_ticks[{i}] must be positive when present, got {dur}")
        for i in range(n - 1):
            dur = parsed_durs[i]
            gap = pts[i + 1] - pts[i]
            if dur is not None and dur != gap:
                raise ValueError(
                    f"contradictory frame duration at index {i}: duration={dur} != pts_gap={gap}"
                )

    raw_start = _parse_optional_int(stream_start_ticks, "stream_start_ticks")
    if raw_start is not None and raw_start > pts[0]:
        raise ValueError(f"contradictory stream_start_ticks ({raw_start}) > first frame pts ({pts[0]})")

    stream_dur_ts = _parse_optional_int(stream_duration_ticks, "stream_duration_ticks")
    if stream_dur_ts is not None and stream_dur_ts <= 0:
        raise ValueError(f"stream_duration_ticks must be positive when present, got {stream_dur_ts}")

    stream_dur_sec = _parse_optional_fraction(
        stream_duration_seconds, "stream_duration_seconds", allow_zero=True, allow_negative=True,
    )
    if stream_dur_sec is not None and stream_dur_sec <= 0:
        raise ValueError(f"stream_duration_seconds must be positive when present, got {stream_dur_sec}")

    rate = _parse_optional_fraction(cfr_frame_rate, "cfr_frame_rate", allow_zero=True, allow_negative=True)
    if rate is not None and rate <= 0:
        raise ValueError(f"cfr_frame_rate must be positive when present, got {rate}")

    # Resolve verified stream end in raw seconds (if metadata supplies it).
    stream_origin_ticks = raw_start if raw_start is not None else pts[0]
    stream_end_from_ts: Fraction | None = (
        Fraction(stream_origin_ticks + stream_dur_ts) * tb if stream_dur_ts is not None else None
    )
    stream_end_from_sec: Fraction | None = (
        Fraction(stream_origin_ticks) * tb + stream_dur_sec if stream_dur_sec is not None else None
    )
    if stream_end_from_ts is not None and stream_end_from_sec is not None:
        if stream_end_from_ts != stream_end_from_sec:
            raise ValueError(
                f"contradictory stream end metadata: duration_ts gives {stream_end_from_ts}s "
                f"vs duration_seconds gives {stream_end_from_sec}s"
            )
    verified_stream_end_sec = stream_end_from_ts if stream_end_from_ts is not None else stream_end_from_sec
    last_pts_sec = Fraction(pts[-1]) * tb
    if verified_stream_end_sec is not None and verified_stream_end_sec <= last_pts_sec:
        raise ValueError(
            f"contradictory stream end ({verified_stream_end_sec}s) <= last frame PTS ({last_pts_sec}s)"
        )

    # Final-frame duration fallback chain:
    #   1) valid positive final frame duration
    #   2) verified stream end
    #   3) explicit CFR inference (strictly guarded against VFR)
    last_dur_ticks = parsed_durs[-1] if parsed_durs is not None else None
    terminal_source: str
    if last_dur_ticks is not None:
        raw_end_sec = Fraction(pts[-1] + last_dur_ticks) * tb
        if verified_stream_end_sec is not None and verified_stream_end_sec != raw_end_sec:
            raise ValueError(
                f"contradictory terminal metadata: last frame ends at {raw_end_sec}s "
                f"but stream ends at {verified_stream_end_sec}s"
            )
        raw_end_ticks = Fraction(pts[-1] + last_dur_ticks, 1)
        terminal_source = "frame_duration"
    elif verified_stream_end_sec is not None:
        raw_end_sec = verified_stream_end_sec
        raw_end_ticks = raw_end_sec / tb
        terminal_source = "stream_end"
    elif allow_cfr_inference:
        if rate is None:
            raise ValueError("explicit CFR inference requested without a positive cfr_frame_rate")
        inferred_dur_sec = Fraction(1, 1) / rate
        if n >= 2:
            gaps = {Fraction(pts[i + 1] - pts[i]) * tb for i in range(n - 1)}
            if len(gaps) != 1 or next(iter(gaps)) != inferred_dur_sec:
                raise ValueError(
                    "refusing CFR inference on VFR or frame-rate-mismatched timestamps"
                )
        raw_end_sec = last_pts_sec + inferred_dur_sec
        raw_end_ticks = raw_end_sec / tb
        terminal_source = "cfr_inferred"
    else:
        raise ValueError(
            "unresolved terminal frame duration: supply positive last frame duration, "
            "verified stream end, or explicit allow_cfr_inference=True on a CFR stream"
        )

    raw_pts_sec = tuple(Fraction(p) * tb for p in pts)
    origin_sec = raw_pts_sec[0]
    norm_pts_sec = tuple(t - origin_sec for t in raw_pts_sec)
    total_duration_sec = raw_end_sec - origin_sec
    if total_duration_sec <= 0:
        raise ValueError("total presentation duration must be strictly positive")

    boundaries = norm_pts_sec + (total_duration_sec,)
    intervals = tuple((boundaries[i], boundaries[i + 1]) for i in range(n))
    durations_sec = {end - start for start, end in intervals}
    is_vfr = len(durations_sec) > 1
    if is_vfr and not allow_vfr:
        raise ValueError("variable-frame-rate (VFR) clip rejected under strict CFR delivery mode")

    return RationalClock(
        time_base=tb,
        raw_pts_ticks=pts,
        raw_start_ticks=pts[0],
        raw_end_ticks=raw_end_ticks,
        boundaries_seconds=boundaries,
        pts_seconds=norm_pts_sec,
        raw_pts_seconds=raw_pts_sec,
        intervals_seconds=intervals,
        duration_seconds=total_duration_sec,
        terminal_duration_source=terminal_source,
        frame_rate=rate,
        is_vfr=is_vfr,
        schema_version=CLOCK_SCHEMA_VERSION,
    )


def serialize_clock_sidecar(
    clock: RationalClock,
    video_digest: str,
) -> bytes:
    """Canonical deterministic JSON bytes for immutable sidecar publishing."""
    payload = clock.to_sidecar_dict(video_digest)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")


def publish_clock_sidecar(root: Path, video_digest: str, clock: RationalClock):
    """Publish immutable clock sidecar via V2 `_publish`, raising `LedgerConflict` on mismatch."""
    from .backends import _publish

    rel = clock_sidecar_path(video_digest, clock.schema_version)
    return _publish(Path(root), rel, serialize_clock_sidecar(clock, video_digest))


def load_clock_sidecar(
    payload: bytes | str | Mapping[str, Any],
    expected_video_digest: str,
    *,
    expected_frame_count: int | None = None,
    expected_schema_version: int = CLOCK_SCHEMA_VERSION,
) -> RationalClock:
    """Validate and reconstruct a `RationalClock` from its versioned sidecar."""
    clock_sidecar_path(expected_video_digest, expected_schema_version)
    if isinstance(payload, (bytes, bytearray)):
        data = json.loads(payload.decode("utf-8"))
    elif isinstance(payload, str):
        data = json.loads(payload)
    elif isinstance(payload, Mapping):
        data = dict(payload)
    else:
        raise ValueError("sidecar payload must be JSON bytes, str, or mapping")

    if not isinstance(data, Mapping):
        raise ValueError("clock sidecar must decode to a JSON object")
    version = _require_positive_int(data.get("schema_version"), "schema_version")
    if version != expected_schema_version:
        raise ValueError(f"clock sidecar version mismatch: got v{version}, expected v{expected_schema_version}")
    digest = data.get("video_digest")
    if digest != expected_video_digest:
        raise ValueError(f"clock sidecar digest mismatch: got {digest!r}, expected {expected_video_digest!r}")

    pts_raw = data.get("raw_pts_ticks")
    if not isinstance(pts_raw, list) or not pts_raw:
        raise ValueError("clock sidecar missing raw_pts_ticks")
    frame_count = _require_positive_int(data.get("frame_count"), "frame_count")
    if frame_count != len(pts_raw):
        raise ValueError(f"clock sidecar frame_count ({frame_count}) != len(raw_pts_ticks) ({len(pts_raw)})")
    if expected_frame_count is not None and frame_count != expected_frame_count:
        raise ValueError(
            f"clock sidecar frame_count ({frame_count}) != expected ({expected_frame_count})"
        )

    tb = _pair_to_fraction(data.get("time_base"), "time_base")
    raw_start = _require_int(data.get("raw_start_ticks"), "raw_start_ticks")
    pts = tuple(_require_int(v, f"raw_pts_ticks[{i}]") for i, v in enumerate(pts_raw))
    if raw_start != pts[0]:
        raise ValueError("clock sidecar raw_start_ticks does not match raw_pts_ticks[0]")
    raw_end_ticks = _pair_to_fraction(data.get("raw_end_ticks"), "raw_end_ticks", allow_zero=True, allow_negative=True)
    duration_sec = _pair_to_fraction(data.get("duration_seconds"), "duration_seconds")
    rate_raw = data.get("frame_rate")
    rate = _pair_to_fraction(rate_raw, "frame_rate") if rate_raw is not None else None
    source_tag = data.get("terminal_duration_source")
    if source_tag not in ("frame_duration", "stream_end", "cfr_inferred"):
        raise ValueError(f"invalid terminal_duration_source: {source_tag!r}")

    expected_dur = (raw_end_ticks - Fraction(pts[0])) * tb
    if expected_dur != duration_sec:
        raise ValueError(
            f"clock sidecar duration_seconds ({duration_sec}) contradicts raw_end_ticks ({expected_dur})"
        )

    # Recreate inference instead of laundering an inferred endpoint through stream metadata.
    rebuilt = build_rational_clock(
        time_base=tb,
        pts_ticks=pts,
        stream_start_ticks=pts[0],
        stream_duration_seconds=None if source_tag == "cfr_inferred" else duration_sec,
        cfr_frame_rate=rate,
        allow_cfr_inference=source_tag == "cfr_inferred",
    )
    if rebuilt.raw_end_ticks != raw_end_ticks:
        raise ValueError("clock sidecar endpoint contradicts inferred CFR interval")
    if data.get("is_vfr") is not rebuilt.is_vfr:
        raise ValueError("clock sidecar is_vfr flag contradicts presentation intervals")
    return RationalClock(
        time_base=rebuilt.time_base,
        raw_pts_ticks=rebuilt.raw_pts_ticks,
        raw_start_ticks=rebuilt.raw_start_ticks,
        raw_end_ticks=raw_end_ticks,
        boundaries_seconds=rebuilt.boundaries_seconds,
        pts_seconds=rebuilt.pts_seconds,
        raw_pts_seconds=rebuilt.raw_pts_seconds,
        intervals_seconds=rebuilt.intervals_seconds,
        duration_seconds=rebuilt.duration_seconds,
        terminal_duration_source=source_tag,
        frame_rate=rate,
        is_vfr=rebuilt.is_vfr,
        schema_version=version,
    )


def _extract_boundaries(intervals_or_clock: RationalClock | Sequence[tuple[Fraction, Fraction]]) -> tuple[Fraction, ...]:
    if isinstance(intervals_or_clock, RationalClock):
        return intervals_or_clock.boundaries_seconds
    if not isinstance(intervals_or_clock, Sequence) or len(intervals_or_clock) == 0:
        raise ValueError("intervals must be a non-empty sequence of (start, end) Fraction pairs")
    boundaries: list[Fraction] = []
    for idx, pair in enumerate(intervals_or_clock):
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise ValueError(f"intervals[{idx}] must be a (start, end) pair")
        s = _parse_fraction(pair[0], f"intervals[{idx}][0]", allow_zero=True, allow_negative=True)
        e = _parse_fraction(pair[1], f"intervals[{idx}][1]", allow_zero=True, allow_negative=True)
        if e <= s:
            raise ValueError(f"intervals[{idx}] must have positive duration: [{s}, {e})")
        if idx == 0:
            boundaries.append(s)
        elif s != boundaries[-1]:
            raise ValueError(f"intervals must be contiguous: intervals[{idx - 1}][1]={boundaries[-1]} != intervals[{idx}][0]={s}")
        boundaries.append(e)
    return tuple(boundaries)


def map_boundaries_to_ticks(boundaries: Sequence[Fraction], total_ticks: int) -> tuple[Fraction, ...]:
    """Exact rational mapping b_i = M * (u_i - u_0) / (u_N - u_0) (R2-H5)."""
    m = _require_positive_int(total_ticks, "total_ticks")
    if len(boundaries) < 2:
        raise ValueError("boundaries must contain at least 2 endpoints")
    u = tuple(_parse_fraction(v, f"boundaries[{i}]", allow_zero=True, allow_negative=True) for i, v in enumerate(boundaries))
    for i in range(1, len(u)):
        if u[i] <= u[i - 1]:
            raise ValueError("boundaries must be strictly increasing")
    u0 = u[0]
    span = u[-1] - u0
    return tuple(Fraction(m) * (ui - u0) / span for ui in u)


def interval_overlap_weights_exact(
    intervals_or_clock: RationalClock | Sequence[tuple[Fraction, Fraction]],
    total_ticks: int,
) -> list[list[Fraction]]:
    """Exact M x N rational overlap weights W_{mi} = |J_m ∩ I_i| / |J_m| with exact conservation."""
    m = _require_positive_int(total_ticks, "total_ticks")
    boundaries = _extract_boundaries(intervals_or_clock)
    b = map_boundaries_to_ticks(boundaries, m)
    n = len(b) - 1
    zero = Fraction(0, 1)
    one = Fraction(1, 1)

    weights: list[list[Fraction]] = [[zero] * n for _ in range(m)]
    i = 0
    for tick in range(m):
        j_start = Fraction(tick, 1)
        j_end = Fraction(tick + 1, 1)
        while i < n and b[i + 1] <= j_start:
            i += 1
        cur = i
        row_sum = zero
        while cur < n and b[cur] < j_end:
            lo = j_start if j_start >= b[cur] else b[cur]
            hi = j_end if j_end <= b[cur + 1] else b[cur + 1]
            if hi > lo:
                w = hi - lo
                weights[tick][cur] = w
                row_sum += w
            cur += 1
        if row_sum != one:
            raise AssertionError(f"row-sum conservation failed at tick {tick}: {row_sum} != 1")

    for col in range(n):
        col_sum = sum((weights[tick][col] for tick in range(m)), zero)
        expected = b[col + 1] - b[col]
        if col_sum != expected or col_sum <= zero:
            raise AssertionError(f"column-sum conservation failed at frame {col}: {col_sum} != {expected}")
    return weights


def interval_overlap_weights(
    intervals_or_clock: RationalClock | Sequence[tuple[Fraction, Fraction]],
    total_ticks: int,
    *,
    exact: bool = False,
) -> np.ndarray | list[list[Fraction]]:
    """Compute M x N overlap weights W_{mi}; returns float64 ndarray unless `exact=True`."""
    exact_w = interval_overlap_weights_exact(intervals_or_clock, total_ticks)
    if exact:
        return exact_w
    return np.asarray([[float(v) for v in row] for row in exact_w], dtype=np.float64)


# ---------------------------------------------------------------------------
# 2. Canonical Premultiplied Masked RGB-L1 Integral Objective & Direct Oracle
# ---------------------------------------------------------------------------


def _frames_to_rgba_uint8(frames: np.ndarray | Sequence[Image.Image | np.ndarray]) -> np.ndarray:
    if isinstance(frames, np.ndarray):
        arr = frames
    else:
        converted = []
        for idx, frame in enumerate(frames):
            if isinstance(frame, Image.Image):
                converted.append(np.asarray(frame.convert("RGBA"), dtype=np.uint8))
            else:
                converted.append(np.asarray(frame))
        if not converted:
            raise ValueError("frames sequence must be non-empty")
        arr = np.stack(converted, axis=0)
    if arr.ndim != 4 or arr.shape[-1] != 4 or min(arr.shape[:3]) < 1:
        raise ValueError(f"expected (N, H, W, 4) RGBA frames, got shape {arr.shape}")
    if arr.dtype != np.uint8:
        if np.issubdtype(arr.dtype, np.integer) and int(arr.min()) >= 0 and int(arr.max()) <= 255:
            arr = arr.astype(np.uint8)
        else:
            raise ValueError(f"expected uint8 RGBA frames in [0, 255], got dtype {arr.dtype}")
    return arr


def premultiply_rgba(frames: np.ndarray | Sequence[Image.Image | np.ndarray]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Canonical premultiplied RGBA representation (R2-H6).

    Transparent pixels (`alpha == 0`) are explicitly zeroed prior to RGB L1 computation.
    Returns `(premul_rgb_f64, alpha_f64, fg_mask)` where:
      - `premul_rgb_f64`: float64 in [0.0, 255.0], shape (N, H, W, 3)
      - `alpha_f64`: float64 in [0.0, 255.0], shape (N, H, W)
      - `fg_mask`: bool (`alpha > 0`), shape (N, H, W)
    """
    rgba = _frames_to_rgba_uint8(frames)
    alpha_f64 = rgba[..., 3].astype(np.float64)
    fg = rgba[..., 3] > 0
    # Multiplication by zero clears hidden RGB. Reuse the converted float
    # buffer to avoid holding three full RGB clips simultaneously.
    premul = rgba[..., :3].astype(np.float64)
    premul *= alpha_f64[..., None] / 255.0
    return premul, alpha_f64, fg


def build_pairwise_distortion_matrices(
    frames: np.ndarray | Sequence[Image.Image | np.ndarray],
) -> tuple[np.ndarray, np.ndarray]:
    """Compute exact symmetric N x N pairwise foreground-union premultiplied RGB L1 and Alpha L1."""
    # Pixels transparent in every frame cannot belong to any pair's foreground
    # union. Compact them out once, preserving raster order and per-pair masks.
    rgba = _frames_to_rgba_uint8(frames)
    active = rgba[..., 3].any(axis=0)
    if not active.any():
        empty = np.zeros((len(rgba), len(rgba)), dtype=np.float64)
        return empty, empty.copy()
    if not active.all():
        rgba = np.take(rgba.reshape(len(rgba), 1, -1, 4), np.flatnonzero(active), axis=2)
    premul, alpha_f64, fg = premultiply_rgba(rgba)
    n = premul.shape[0]
    rgb_dist = np.zeros((n, n), dtype=np.float64)
    alpha_dist = np.zeros((n, n), dtype=np.float64)
    for j in range(n):
        pj, aj, fj = premul[j], alpha_f64[j], fg[j]
        for i in range(j + 1, n):
            union = fj | fg[i]
            denom = int(union.sum())
            if denom == 0:
                val_rgb = 0.0
                val_alpha = 0.0
            else:
                delta = np.abs(pj - premul[i])
                rgb_sum = float((delta[..., 0] + delta[..., 1] + delta[..., 2])[union].sum(dtype=np.float64))
                alpha_sum = float(np.abs(aj - alpha_f64[i])[union].sum(dtype=np.float64))
                val_rgb = rgb_sum / (765.0 * denom)
                val_alpha = alpha_sum / (255.0 * denom)
            rgb_dist[j, i] = rgb_dist[i, j] = val_rgb
            alpha_dist[j, i] = alpha_dist[i, j] = val_alpha
    return rgb_dist, alpha_dist


def build_pairwise_rgb_l1_matrix(frames: np.ndarray | Sequence[Image.Image | np.ndarray]) -> np.ndarray:
    return build_pairwise_distortion_matrices(frames)[0]


def build_pairwise_alpha_l1_matrix(frames: np.ndarray | Sequence[Image.Image | np.ndarray]) -> np.ndarray:
    return build_pairwise_distortion_matrices(frames)[1]


def build_interval_distortion_tables(
    frames: np.ndarray | Sequence[Image.Image | np.ndarray],
    intervals_or_clock: RationalClock | Sequence[tuple[Fraction, Fraction]],
    total_ticks: int,
) -> dict[str, np.ndarray]:
    """Build W (M x N), pairwise D/A (N x N), and interval-integrated cost C = D W^T (N x M)."""
    w = interval_overlap_weights(intervals_or_clock, total_ticks, exact=False)
    if w.shape[1] != len(frames):
        raise ValueError(f"clock frame count ({w.shape[1]}) != frames length ({len(frames)})")
    d_rgb, d_alpha = build_pairwise_distortion_matrices(frames)
    return {
        "weights": w,
        "pairwise_rgb_l1": d_rgb,
        "pairwise_alpha_l1": d_alpha,
        "tick_rgb_l1": d_rgb @ w.T,
        "tick_alpha_l1": d_alpha @ w.T,
    }


def build_interval_cost_matrix(
    frames: np.ndarray | Sequence[Image.Image | np.ndarray],
    intervals_or_clock: RationalClock | Sequence[tuple[Fraction, Fraction]],
    total_ticks: int,
) -> np.ndarray:
    """Return N x M interval-integrated premultiplied RGB L1 cost matrix C = D W^T."""
    return build_interval_distortion_tables(frames, intervals_or_clock, total_ticks)["tick_rgb_l1"]


def _direct_pair_error(frame_a: np.ndarray, frame_b: np.ndarray) -> tuple[float, float]:
    """Direct single-pair premultiplied RGB L1 and Alpha L1 (no shared matrix factorization)."""
    # Gather the union in raster order before converting to float64. A zero
    # alpha still cancels any hidden RGB on the other frame's foreground.
    union = np.flatnonzero(frame_a[..., 3] | frame_b[..., 3])
    count = len(union)
    if count == 0:
        return 0.0, 0.0
    a = np.take(frame_a.reshape(-1, 4), union, axis=0).astype(np.float64)
    b = np.take(frame_b.reshape(-1, 4), union, axis=0).astype(np.float64)
    delta = np.abs(a[:, :3] * (a[:, 3:] / 255.0) - b[:, :3] * (b[:, 3:] / 255.0))
    rgb_l1 = float((delta[:, 0] + delta[:, 1] + delta[:, 2]).sum(dtype=np.float64)) / (765.0 * count)
    alpha_l1 = float(np.abs(a[:, 3] - b[:, 3]).sum(dtype=np.float64)) / (255.0 * count)
    return rgb_l1, alpha_l1


def direct_interval_distortion_oracle(
    frames: np.ndarray | Sequence[Image.Image | np.ndarray],
    intervals_or_clock: RationalClock | Sequence[tuple[Fraction, Fraction]],
    total_ticks: int,
    *,
    source_indices: Sequence[int] | None = None,
    hold_ticks: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Direct sub-interval numerical integration oracle (never constructs D W^T).

    Integrates d(C_j, C(t)) over every exact rational sub-interval J_m ∩ I_i directly.
    When `source_indices` and `hold_ticks` are also given, integrates the delivered sheet
    directly over [0, M] for independent cross-checking.
    """
    rgba = _frames_to_rgba_uint8(frames)
    m = _require_positive_int(total_ticks, "total_ticks")
    boundaries = _extract_boundaries(intervals_or_clock)
    b = map_boundaries_to_ticks(boundaries, m)
    n = len(b) - 1
    if rgba.shape[0] != n:
        raise ValueError(f"clock frame count ({n}) != frames length ({rgba.shape[0]})")
    if source_indices is not None or hold_ticks is not None:
        if source_indices is None or hold_ticks is None:
            raise ValueError("source_indices and hold_ticks must both be supplied with equal length")
        validate_exposure_sheet(source_indices, hold_ticks, len(source_indices), m, n, endpoint_policy="free")

    tick_rgb = np.zeros((n, m), dtype=np.float64)
    tick_alpha = np.zeros((n, m), dtype=np.float64)
    for tick in range(m):
        j_lo = Fraction(tick, 1)
        j_hi = Fraction(tick + 1, 1)
        overlapping: list[tuple[int, float]] = []
        for i in range(n):
            lo = j_lo if j_lo >= b[i] else b[i]
            hi = j_hi if j_hi <= b[i + 1] else b[i + 1]
            if hi > lo:
                overlapping.append((i, float(hi - lo)))
        for j in range(n):
            acc_rgb = 0.0
            acc_alpha = 0.0
            for i, dt in overlapping:
                er, ea = _direct_pair_error(rgba[j], rgba[i])
                acc_rgb += dt * er
                acc_alpha += dt * ea
            tick_rgb[j, tick] = acc_rgb
            tick_alpha[j, tick] = acc_alpha

    result: dict[str, Any] = {
        "tick_rgb_l1": tick_rgb,
        "tick_alpha_l1": tick_alpha,
    }
    if source_indices is not None and hold_ticks is not None:
        sheet_rgb = 0.0
        sheet_alpha = 0.0
        cursor = Fraction(0, 1)
        for idx, hold in zip(source_indices, hold_ticks):
            seg_lo = cursor
            seg_hi = cursor + Fraction(int(hold), 1)
            for i in range(n):
                lo = seg_lo if seg_lo >= b[i] else b[i]
                hi = seg_hi if seg_hi <= b[i + 1] else b[i + 1]
                if hi > lo:
                    dt = float(hi - lo)
                    er, ea = _direct_pair_error(rgba[int(idx)], rgba[i])
                    sheet_rgb += dt * er
                    sheet_alpha += dt * ea
            cursor = seg_hi
        result["sheet_total_rgb_l1"] = sheet_rgb
        result["sheet_mean_rgb_l1"] = sheet_rgb / float(m)
        result["sheet_total_alpha_l1"] = sheet_alpha
        result["sheet_mean_alpha_l1"] = sheet_alpha / float(m)
    return result


def evaluate_delivered_frames_against_clip(
    delivered_frames: np.ndarray | Sequence[Image.Image | np.ndarray],
    hold_ticks: Sequence[int],
    reference_frames: np.ndarray | Sequence[Image.Image | np.ndarray],
    intervals_or_clock: RationalClock | Sequence[tuple[Fraction, Fraction]],
    total_ticks: int,
) -> dict[str, float]:
    """Fixed method-independent continuous-time evaluation of delivered PNGs against a reference clip."""
    deliv = _frames_to_rgba_uint8(delivered_frames)
    ref = _frames_to_rgba_uint8(reference_frames)
    m = _require_positive_int(total_ticks, "total_ticks")
    holds = [_require_positive_int(h, f"hold_ticks[{i}]") for i, h in enumerate(hold_ticks)]
    if len(holds) != deliv.shape[0] or sum(holds) != m:
        raise ValueError("delivered_frames / hold_ticks do not match total_ticks")
    if deliv.shape[1:] != ref.shape[1:]:
        raise ValueError(f"delivered canvas {deliv.shape[1:]} != reference canvas {ref.shape[1:]}")
    boundaries = _extract_boundaries(intervals_or_clock)
    b = map_boundaries_to_ticks(boundaries, m)
    n = len(b) - 1
    if ref.shape[0] != n:
        raise ValueError(f"clock frame count ({n}) != reference_frames length ({ref.shape[0]})")

    total_rgb = 0.0
    total_alpha = 0.0
    cursor = Fraction(0, 1)
    for slot, hold in enumerate(holds):
        seg_lo = cursor
        seg_hi = cursor + Fraction(hold, 1)
        for i in range(n):
            lo = seg_lo if seg_lo >= b[i] else b[i]
            hi = seg_hi if seg_hi <= b[i + 1] else b[i + 1]
            if hi > lo:
                dt = float(hi - lo)
                er, ea = _direct_pair_error(deliv[slot], ref[i])
                total_rgb += dt * er
                total_alpha += dt * ea
        cursor = seg_hi
    return {
        "total_rgb_l1": total_rgb,
        "mean_rgb_l1": total_rgb / float(m),
        "total_alpha_l1": total_alpha,
        "mean_alpha_l1": total_alpha / float(m),
    }


# ---------------------------------------------------------------------------
# 3. Zero-V3-Import V2 -> Temporal Observation Adapter (H13, R2-H6)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TemporalRDParams:
    """Exact rational ms timing bounds & kinematic thresholds (H14, R2-H6, CR-M4)."""

    max_hold_ms: Fraction = Fraction(1000, 3)  # Exact 333 1/3 ms -> admits 8 ticks @ 24 Hz (2s fixture)
    max_source_gap_ms: Fraction | None = Fraction(625, 1)  # Explicit source-gap cap (ms) in presentation time
    max_source_gap_ticks: Fraction | None = None  # Optional mapped delivery tick domain
    timing_tolerance_ms: Fraction | None = None  # Delivery time domain (ms); None -> ceil(M/K) ticks
    max_jump: float = 0.51
    max_reverse: float = 0.19
    max_prop_step: float = 0.82
    geometric_onset_floor: float = 0.12
    appearance_onset_threshold: float = 0.50
    completion_threshold: float = 0.82
    appearance_completion_threshold: float = 0.50

    def __post_init__(self) -> None:
        max_hold = _parse_fraction(self.max_hold_ms, "max_hold_ms", allow_zero=False, allow_negative=False)
        object.__setattr__(self, "max_hold_ms", max_hold)
        if self.max_source_gap_ms is not None:
            gap_ms = _parse_fraction(self.max_source_gap_ms, "max_source_gap_ms", allow_zero=False, allow_negative=False)
            object.__setattr__(self, "max_source_gap_ms", gap_ms)
        if self.max_source_gap_ticks is not None:
            gap_t = _parse_fraction(self.max_source_gap_ticks, "max_source_gap_ticks", allow_zero=False, allow_negative=False)
            object.__setattr__(self, "max_source_gap_ticks", gap_t)
        if self.timing_tolerance_ms is not None:
            tol_ms = _parse_fraction(self.timing_tolerance_ms, "timing_tolerance_ms", allow_zero=True, allow_negative=False)
            object.__setattr__(self, "timing_tolerance_ms", tol_ms)
        for name in (
            "max_jump", "max_reverse", "max_prop_step",
            "geometric_onset_floor", "appearance_onset_threshold",
            "completion_threshold", "appearance_completion_threshold",
        ):
            val = float(getattr(self, name))
            if not math.isfinite(val) or val < 0.0:
                raise ValueError(f"{name} must be finite and nonnegative, got {val!r}")

    @classmethod
    def for_1s(cls, **overrides: Any) -> TemporalRDParams:
        """Preset for 1s clips (250 ms = 6 ticks @ 24 Hz; 375 ms = 9 native frames source-gap cap)."""
        defaults: dict[str, Any] = {
            "max_hold_ms": Fraction(250, 1),
            "max_source_gap_ms": Fraction(375, 1),
        }
        defaults.update(overrides)
        return cls(**defaults)

    @classmethod
    def for_2s(cls, **overrides: Any) -> TemporalRDParams:
        """Preset for 2s clips (333 1/3 ms = 8 ticks @ 24 Hz; 625 ms = 15 native frames source-gap cap)."""
        defaults: dict[str, Any] = {
            "max_hold_ms": Fraction(1000, 3),
            "max_source_gap_ms": Fraction(625, 1),
        }
        defaults.update(overrides)
        return cls(**defaults)


DEFAULT_TEMPORAL_RD_PARAMS = TemporalRDParams()


@dataclass(frozen=True)
class TemporalTimeline:
    """Zero-V3 observation timeline constructed from V2 COIP observations."""

    clock: RationalClock
    motion: str
    q: tuple[float, ...]
    valid: tuple[bool, ...]
    contact_states: tuple[str, ...]  # Each in {"contact", "separated", "unknown"}
    measured_contact_states: tuple[str, ...]
    delivered_contact_states: tuple[str, ...] | None
    eligible: tuple[bool, ...]
    onset_floor: float
    completion_threshold: float
    appearance: bool
    reversible: bool
    contact_first: bool
    contact_first_source: str
    continuous: bool
    strict: bool
    touch: int | None
    on: int | None
    done: int | None
    release: int | None
    max_delay_ms: Fraction | None = None
    required_contact_frames: tuple[int, ...] = ()
    response_window_frames: tuple[int, ...] | None = None
    v2_vetoes: tuple[str, ...] = ()
    source_errors: tuple[str, ...] = ()
    evidence_provenance: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.motion not in SUPPORTED_MOTIONS:
            raise ValueError(f"unsupported motion family: {self.motion!r}")
        n = self.clock.num_frames
        if not (len(self.q) == len(self.valid) == len(self.contact_states) == len(self.eligible) == n):
            raise ValueError("timeline array lengths must all equal clock.num_frames")
        if len(self.measured_contact_states) != n:
            raise ValueError("measured_contact_states length must equal clock.num_frames")
        if self.delivered_contact_states is not None and len(self.delivered_contact_states) != n:
            raise ValueError("delivered_contact_states length must equal clock.num_frames")
        for idx, state in enumerate(self.contact_states):
            if state not in VALID_CONTACT_STATES:
                raise ValueError(f"invalid contact state at frame {idx}: {state!r}")
        for idx, state in enumerate(self.measured_contact_states):
            if state not in VALID_CONTACT_STATES:
                raise ValueError(f"invalid measured contact state at frame {idx}: {state!r}")
        if self.delivered_contact_states is not None:
            for idx, state in enumerate(self.delivered_contact_states):
                if state not in VALID_CONTACT_STATES:
                    raise ValueError(f"invalid delivered contact state at frame {idx}: {state!r}")
        for name, val in (("touch", self.touch), ("on", self.on), ("done", self.done), ("release", self.release)):
            if val is not None and (not _is_int(val) or not 0 <= int(val) < n):
                raise ValueError(f"{name} index out of range: {val!r}")

    @property
    def num_frames(self) -> int:
        return self.clock.num_frames

    @property
    def contact(self) -> tuple[bool, ...]:
        return tuple(s == "contact" for s in self.contact_states)

    @property
    def separated(self) -> tuple[bool, ...]:
        return tuple(s == "separated" for s in self.contact_states)

    @property
    def unknown_contact(self) -> tuple[bool, ...]:
        return tuple(s == "unknown" for s in self.contact_states)

    def is_moved(self, frame_index: int) -> bool:
        if not self.valid[frame_index]:
            return False
        if self.appearance:
            return float(self.q[frame_index]) >= self.onset_floor
        return float(self.q[frame_index]) > self.onset_floor

    def is_completed(self, frame_index: int) -> bool:
        if not self.valid[frame_index]:
            return False
        return float(self.q[frame_index]) >= self.completion_threshold

    def mapped_ticks(self, total_ticks: int) -> tuple[Fraction, ...]:
        """Exact rational start coordinate b_i for each source frame i in [0, N-1]."""
        return self.clock.map_boundaries_to_ticks(total_ticks)[:-1]


def _classify_v2_row_contact(row: Mapping[str, Any]) -> str:
    """Map one V2 `inspect_sequence` frame row to strict tri-state part-edge contact (CR-H6).

    - `silhouette_proxy` or `missing_*` scopes NEVER certify contact or separation -> `"unknown"`.
    - Only confirmed `"adjacent"` part-edge status certifies `"contact"` (matching `_part_edge()`).
    - `"overlap"` and `"unknown"` NEVER collapse into `"contact"` or `"separated"`.
    """
    scope = str(row.get("scope", "silhouette_proxy"))
    if scope == "silhouette_proxy" or scope.startswith("missing"):
        return "unknown"
    contact_info = row.get("contact")
    if not isinstance(contact_info, Mapping):
        return "unknown"
    status = str(contact_info.get("status", "unknown"))
    if status == "adjacent":
        return "contact"
    if status == "separated":
        return "separated"
    return "unknown"


def _combine_measured_and_delivered_contact(measured: str, delivered: str) -> str:
    """Preserve measured vs delivered evidence distinction (event_sampling.py:115-134, CR-H6).

    Repaired/delivered pixels can NEVER invent contact OR separation where measured was unknown.
    """
    if measured == "contact" and delivered == "contact":
        return "contact"
    if measured == "separated" and delivered == "separated":
        return "separated"
    return "unknown"


class V2TemporalAdapter:
    """Zero-V3-import adapter from V2 COIP observations (`inspect_sequence` / `kin`) to `TemporalTimeline`.

    Covers all 4 V2 motion families (`translate`, `rotate_2d`, `hinge_swing`, `in_place`),
    enforces monotonic veto-only semantics, preserves tri-state `unknown` contact, supports
    reversible and non-contact-first profiles, and rejects unsupported policy combinations.
    """

    def __init__(self, params: TemporalRDParams = DEFAULT_TEMPORAL_RD_PARAMS) -> None:
        self.params = params

    def adapt(
        self,
        clock: RationalClock,
        kin: Mapping[str, Any],
        source_observation: Mapping[str, Any],
        *,
        delivered_observation: Mapping[str, Any] | None = None,
        frame_eligible: Sequence[bool] | None = None,
        v2_vetoes: Sequence[str] = (),
        strict_contact_before_response: bool = False,
        continuous_contact: bool | None = None,
        require_monotone_terminal: bool | None = None,
    ) -> TemporalTimeline:
        if not isinstance(clock, RationalClock):
            raise ValueError("clock must be a RationalClock instance")
        if not isinstance(kin, Mapping):
            raise ValueError("kin must be a mapping")
        if not isinstance(source_observation, Mapping) or "frames" not in source_observation:
            raise ValueError("source_observation must be a V2 inspect_sequence dict with 'frames'")

        motion = str(kin.get("motion", "in_place"))
        if motion not in SUPPORTED_MOTIONS:
            raise ValueError(f"unsupported motion family {motion!r}; expected one of {SUPPORTED_MOTIONS}")

        src_rows = source_observation["frames"]
        n = clock.num_frames
        if len(src_rows) != n:
            raise ValueError(f"source_observation frames ({len(src_rows)}) != clock frames ({n})")

        deliv_rows = None
        if delivered_observation is not None:
            if not isinstance(delivered_observation, Mapping) or "frames" not in delivered_observation:
                raise ValueError("delivered_observation must be a V2 inspect_sequence dict with 'frames'")
            deliv_rows = delivered_observation["frames"]
            if len(deliv_rows) != n:
                raise ValueError(f"delivered_observation frames ({len(deliv_rows)}) != clock frames ({n})")

        if frame_eligible is not None and len(frame_eligible) != n:
            raise ValueError(f"frame_eligible length ({len(frame_eligible)}) != clock frames ({n})")

        policy = kin.get("interaction") or {}
        if not isinstance(policy, Mapping):
            raise ValueError("kin['interaction'] must be a mapping when provided")

        # Validate policy windows & reject unsupported/contradictory combinations (R2-H6).
        contact_window = policy.get("contact")
        response_window = policy.get("response")
        if contact_window is not None:
            if not isinstance(contact_window, (list, tuple)) or len(contact_window) != 2:
                raise ValueError("policy.contact must be a 2-element normalized window")
            c0 = _parse_fraction(contact_window[0], "policy.contact[0]", allow_zero=True)
            c1 = _parse_fraction(contact_window[1], "policy.contact[1]", allow_zero=True)
            if not (Fraction(0) <= c0 < c1 <= Fraction(1)):
                raise ValueError(f"invalid policy.contact window: {contact_window!r}")
        if response_window is not None:
            if not isinstance(response_window, (list, tuple)) or len(response_window) != 2:
                raise ValueError("policy.response must be a 2-element normalized window")
            r0 = _parse_fraction(response_window[0], "policy.response[0]", allow_zero=True)
            r1 = _parse_fraction(response_window[1], "policy.response[1]", allow_zero=True)
            if not (Fraction(0) <= r0 <= r1 <= Fraction(1)):
                raise ValueError(f"invalid policy.response window: {response_window!r}")

        explicit_contact_first = policy.get("contact_first")
        if explicit_contact_first is not None and not isinstance(explicit_contact_first, bool):
            raise ValueError("policy.contact_first must be a bool or None")
        if explicit_contact_first is None:
            contact_first = motion == "hinge_swing"
            contact_first_source = "default_hinge_swing" if contact_first else "default_non_contact_first"
        elif explicit_contact_first:
            contact_first = True
            contact_first_source = "explicit_true"
        else:
            contact_first = False
            contact_first_source = "explicit_false"

        if contact_first and contact_window is not None and response_window is not None:
            if _parse_fraction(response_window[0], "policy.response[0]", allow_zero=True) < _parse_fraction(
                contact_window[0], "policy.contact[0]", allow_zero=True
            ):
                raise ValueError("unsupported policy combination: response starts before contact under contact_first=True")

        reversible = bool(policy.get("reversible", False))
        if require_monotone_terminal is True and reversible:
            raise ValueError("unsupported policy combination: reversible=True with require_monotone_terminal=True")
        if strict_contact_before_response and not contact_first:
            raise ValueError("unsupported policy combination: strict_contact_before_response=True with contact_first=False")
        if continuous_contact is True and not contact_first and contact_window is None:
            raise ValueError("unsupported policy combination: continuous_contact=True without contact_first or contact window")

        raw_max_delay = policy.get("max_delay_ms")
        max_delay_ms: Fraction | None = None
        if raw_max_delay is not None:
            max_delay_ms = _parse_fraction(raw_max_delay, "policy.max_delay_ms", allow_zero=True, allow_negative=False)

        # Preserve measured vs delivered contact evidence (strict tri-state).
        measured_states = tuple(_classify_v2_row_contact(r) for r in src_rows)
        delivered_states = tuple(_classify_v2_row_contact(r) for r in deliv_rows) if deliv_rows is not None else None
        if delivered_states is not None:
            contact_states = tuple(
                _combine_measured_and_delivered_contact(m_s, d_s)
                for m_s, d_s in zip(measured_states, delivered_states)
            )
        else:
            contact_states = measured_states

        # Primary kinematics rows: use delivered_observation if present for prop geometry,
        # while never letting repaired pixels erase measured source failures/vetoes.
        eval_rows = deliv_rows if deliv_rows is not None else src_rows
        appearance = motion == "in_place"

        q_list: list[float] = []
        valid_list: list[bool] = []
        source_errors: list[str] = []
        veto_list: list[str] = list(dict.fromkeys(str(v) for v in v2_vetoes))

        if str(policy.get("grip", "actor_front")) == "wrapped":
            if "v2_wrapped_grip" not in veto_list:
                veto_list.append("v2_wrapped_grip")

        if appearance:
            activations = [row.get("activation") for row in eval_rows]
            for val in activations:
                if val is None or not math.isfinite(float(val)):
                    valid_list.append(False)
                    q_list.append(0.0)
                else:
                    valid_list.append(True)
                    q_list.append(float(val))
            onset_floor = float(self.params.appearance_onset_threshold)
            completion_threshold = float(self.params.appearance_completion_threshold)
            # Two consecutive appearance observations for sustained response (interaction_quality.py:269-270).
            activated = [valid_list[i] and q_list[i] >= onset_floor for i in range(n)]
            on = next((i for i in range(n - 1) if activated[i] and activated[i + 1]), None)
        else:
            positions = [row.get("position") for row in eval_rows]
            for val in positions:
                if val is None or not math.isfinite(float(val)):
                    valid_list.append(False)
                else:
                    valid_list.append(True)
            onset_floor = float(self.params.geometric_onset_floor)
            completion_threshold = float(self.params.completion_threshold)
            p_start = float(positions[0]) if valid_list[0] else None
            p_end = float(positions[-1]) if valid_list[-1] else None
            if p_start is None:
                q_list = [0.0] * n
                on = None
                source_errors.append("missing_start_prop_state")
            else:
                net_span = (p_end - p_start) if p_end is not None else 0.0
                if abs(net_span) >= 1e-6:
                    scale = net_span
                else:
                    # Reversible return-to-start or zero-net-travel: normalize by peak excursion.
                    deltas = [
                        (abs(float(positions[i]) - p_start), float(positions[i]) - p_start)
                        for i in range(n) if valid_list[i]
                    ]
                    best_abs, best_signed = max(deltas, key=lambda pair: pair[0], default=(0.0, 0.0))
                    if best_abs >= 1.0:
                        scale = best_signed
                        if not reversible:
                            source_errors.append("no_net_terminal_travel")
                    else:
                        scale = 0.0
                        source_errors.append("no_prop_travel")
                if scale == 0.0:
                    q_list = [0.0] * n
                    on = None
                else:
                    q_list = [
                        (float(positions[i]) - p_start) / scale if valid_list[i] else 0.0
                        for i in range(n)
                    ]
                    on = next(
                        (
                            i for i in range(n)
                            if valid_list[i]
                            and abs(float(positions[i]) - p_start) >= 1.0
                            and q_list[i] > onset_floor
                        ),
                        None,
                    )

        # Collect V2 monotonic vetoes from source_observation / delivered_observation failures.
        obs_to_check = [source_observation] + ([delivered_observation] if delivered_observation is not None else [])
        for obs in obs_to_check:
            for failure in obs.get("failures", ()):
                code = str(failure.get("code", ""))
                if code == "early_response" and contact_first:
                    if "native_pre_contact_response" not in source_errors:
                        source_errors.append("native_pre_contact_response")
                elif code == "reverse" and not reversible:
                    if "v2_prop_reversal" not in veto_list:
                        veto_list.append("v2_prop_reversal")
                elif code == "lost_contact":
                    if "v2_lost_required_contact" not in veto_list:
                        veto_list.append("v2_lost_required_contact")
                elif code == "late_response":
                    if "v2_late_response" not in veto_list:
                        veto_list.append("v2_late_response")
                elif code == "response_window":
                    if "v2_response_window_violation" not in veto_list:
                        veto_list.append("v2_response_window_violation")

        # Identify touch, done, and independently evidenced release.
        touch = next((i for i, s in enumerate(contact_states) if s == "contact"), None)

        if contact_first and on is not None:
            if touch is None or on < touch:
                if "native_pre_contact_response" not in source_errors:
                    source_errors.append("native_pre_contact_response")

        done: int | None = None
        if on is not None:
            done = next(
                (i for i in range(on, n) if valid_list[i] and q_list[i] >= completion_threshold),
                None,
            )
            if done is None and reversible:
                # For reversible motion, peak excursion frame >= onset_floor serves as apex.
                candidates = [i for i in range(on, n) if valid_list[i]]
                if candidates:
                    best = max(candidates, key=lambda idx: q_list[idx])
                    if (q_list[best] >= onset_floor if appearance else q_list[best] > onset_floor):
                        done = best

        # Independently evidenced release: strictly confirmed `"separated"` after touch
        # (and at/after done when non-reversible and done is known). NEVER inferred from `"unknown"`.
        release: int | None = None
        if touch is not None:
            search_start = done if (done is not None and done > touch and not reversible) else (touch + 1)
            release = next(
                (i for i in range(search_start, n) if contact_states[i] == "separated"),
                None,
            )

        pts_floats = list(clock.pts_floats)
        required_frames = tuple(window_indices(contact_window, pts_floats)) if contact_window is not None else ()
        response_frames = tuple(window_indices(response_window, pts_floats)) if response_window is not None else None

        # Eligibility: combine caller's V2 frame_eligible with isolated pre-onset flash filtering for in_place.
        elig = [True] * n if frame_eligible is None else [bool(v) for v in frame_eligible]
        if appearance and not reversible:
            if on is not None:
                for i in range(on):
                    if valid_list[i] and q_list[i] >= onset_floor:
                        elig[i] = False
            else:
                for i in range(1, n - 1):
                    if valid_list[i] and q_list[i] >= onset_floor:
                        elig[i] = False

        # Continuous contact default: True when contact_first and a contact window or sustained grip exists.
        if continuous_contact is None:
            continuous = bool(contact_first and (contact_window is not None or motion in ("translate", "rotate_2d", "hinge_swing")))
        else:
            continuous = bool(continuous_contact)

        provenance = {
            "measured_unknown_count": sum(s == "unknown" for s in measured_states),
            "delivered_unknown_count": (
                sum(s == "unknown" for s in delivered_states) if delivered_states is not None else None
            ),
            "effective_unknown_count": sum(s == "unknown" for s in contact_states),
            "has_delivered_observation": delivered_observation is not None,
        }

        return TemporalTimeline(
            clock=clock,
            motion=motion,
            q=tuple(q_list),
            valid=tuple(valid_list),
            contact_states=contact_states,
            measured_contact_states=measured_states,
            delivered_contact_states=delivered_states,
            eligible=tuple(elig),
            onset_floor=onset_floor,
            completion_threshold=completion_threshold,
            appearance=appearance,
            reversible=reversible,
            contact_first=contact_first,
            contact_first_source=contact_first_source,
            continuous=continuous,
            strict=bool(strict_contact_before_response),
            touch=touch,
            on=on,
            done=done,
            release=release,
            max_delay_ms=max_delay_ms,
            required_contact_frames=required_frames,
            response_window_frames=response_frames,
            v2_vetoes=tuple(veto_list),
            source_errors=tuple(source_errors),
            evidence_provenance=provenance,
        )


# ---------------------------------------------------------------------------
# 4. Canonical ExposureSheet, Constrained RD DP, Independent Auditor & Oracles
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExposureSheet:
    """Canonical variable-hold exposure sheet (H16, R2-H7).

    Invariants:
      - `clock_version == 1`
      - `base_hz` is a positive integer (canonical 24)
      - `hold_ticks == frame_durations` (positive integers, NEVER normalized floats)
      - `sum(hold_ticks) == total_ticks`
      - `start_ticks` / `end_ticks` / `boundaries_ticks` are exact cumulative integer tick positions
    """

    source_indices: tuple[int, ...]
    hold_ticks: tuple[int, ...]
    start_ticks: tuple[int, ...]
    end_ticks: tuple[int, ...]
    boundaries_ticks: tuple[int, ...]
    pts_seconds: tuple[float, ...]
    base_hz: int
    total_ticks: int
    objective_cost: float
    frame_durations: tuple[int, ...]
    clock_version: int = CLOCK_SCHEMA_VERSION
    mode: str = "constrained_rd"

    def __post_init__(self) -> None:
        if _require_positive_int(self.clock_version, "clock_version") != CLOCK_SCHEMA_VERSION:
            raise ValueError(f"clock_version must be {CLOCK_SCHEMA_VERSION}")
        hz = _require_positive_int(self.base_hz, "base_hz")
        m = _require_positive_int(self.total_ticks, "total_ticks")
        indices = tuple(_require_int(v, "source_indices") for v in self.source_indices)
        holds = tuple(_require_positive_int(v, "hold_ticks") for v in self.hold_ticks)
        durations = tuple(_require_positive_int(v, "frame_durations") for v in self.frame_durations)
        if not indices or len(indices) != len(holds) or holds != durations:
            raise ValueError("hold_ticks and frame_durations must be equal non-empty positive integer tuples")
        if sum(holds) != m:
            raise ValueError(f"sum(hold_ticks)={sum(holds)} != total_ticks={m}")
        if any(b <= a for a, b in zip(indices, indices[1:])) or any(j < 0 for j in indices):
            raise ValueError("source_indices must be strictly increasing nonnegative integers")
        expected_starts = tuple(itertools.accumulate((0, *holds[:-1])))
        expected_ends = tuple(itertools.accumulate(holds))
        expected_bounds = (0, *expected_ends)
        if tuple(self.start_ticks) != expected_starts:
            raise ValueError("start_ticks do not match cumulative hold_ticks")
        if tuple(self.end_ticks) != expected_ends:
            raise ValueError("end_ticks do not match cumulative hold_ticks")
        if tuple(self.boundaries_ticks) != expected_bounds:
            raise ValueError("boundaries_ticks do not match cumulative hold_ticks")
        if len(self.pts_seconds) != len(indices) or not all(math.isfinite(float(t)) for t in self.pts_seconds):
            raise ValueError("pts_seconds must match source_indices with finite floats")
        if not math.isfinite(float(self.objective_cost)):
            raise ValueError("objective_cost must be finite")
        object.__setattr__(self, "base_hz", hz)
        object.__setattr__(self, "total_ticks", m)
        object.__setattr__(self, "source_indices", indices)
        object.__setattr__(self, "hold_ticks", holds)
        object.__setattr__(self, "frame_durations", durations)
        object.__setattr__(self, "start_ticks", expected_starts)
        object.__setattr__(self, "end_ticks", expected_ends)
        object.__setattr__(self, "boundaries_ticks", expected_bounds)
        object.__setattr__(self, "pts_seconds", tuple(float(t) for t in self.pts_seconds))
        object.__setattr__(self, "objective_cost", float(self.objective_cost))

    @classmethod
    def from_schedule(
        cls,
        source_indices: Sequence[int],
        hold_ticks: Sequence[int],
        pts_seconds: Sequence[float],
        *,
        base_hz: int = DEFAULT_BASE_HZ,
        objective_cost: float = 0.0,
        mode: str = "constrained_rd",
    ) -> ExposureSheet:
        holds = tuple(_require_positive_int(v, f"hold_ticks[{i}]") for i, v in enumerate(hold_ticks))
        starts = tuple(itertools.accumulate((0, *holds[:-1])))
        ends = tuple(itertools.accumulate(holds))
        return cls(
            source_indices=tuple(_require_int(v, f"source_indices[{i}]") for i, v in enumerate(source_indices)),
            hold_ticks=holds,
            start_ticks=starts,
            end_ticks=ends,
            boundaries_ticks=(0, *ends),
            pts_seconds=tuple(float(t) for t in pts_seconds),
            base_hz=_require_positive_int(base_hz, "base_hz"),
            total_ticks=sum(holds),
            objective_cost=float(objective_cost),
            frame_durations=holds,
            clock_version=CLOCK_SCHEMA_VERSION,
            mode=mode,
        )

    def to_stage_clock(self) -> dict[str, Any]:
        return {
            "clock_version": self.clock_version,
            "base_hz": self.base_hz,
            "total_ticks": self.total_ticks,
            "hold_ticks": list(self.hold_ticks),
            "frame_durations": list(self.frame_durations),
            "start_ticks": list(self.start_ticks),
            "boundaries_ticks": list(self.boundaries_ticks),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.to_stage_clock(),
            "source_indices": list(self.source_indices),
            "end_ticks": list(self.end_ticks),
            "pts_seconds": list(self.pts_seconds),
            "objective_cost": float(self.objective_cost),
            "mode": self.mode,
        }


def validate_exposure_sheet(
    indices: Sequence[int],
    holds: Sequence[int],
    expected_k: int,
    expected_m: int,
    num_source_frames: int,
    *,
    endpoint_policy: str = "pinned",
) -> None:
    if endpoint_policy not in VALID_ENDPOINT_POLICIES:
        raise ValueError(f"invalid endpoint_policy: {endpoint_policy!r}")
    if not (
        len(indices) == len(holds) == expected_k
        and all(_is_int(d) and int(d) >= 1 for d in holds)
        and all(_is_int(j) and 0 <= int(j) < num_source_frames for j in indices)
        and sum(int(d) for d in holds) == expected_m
        and all(int(b) > int(a) for a, b in zip(indices, indices[1:]))
    ):
        raise ValueError("invalid exposure sheet structure")
    if endpoint_policy == "pinned" and (int(indices[0]) != 0 or int(indices[-1]) != num_source_frames - 1):
        raise ValueError("pinned endpoint policy requires indices[0] == 0 and indices[-1] == N - 1")


def _compute_slack_ticks(k: int, m: int, base_hz: int, params: TemporalRDParams) -> Fraction:
    if params.timing_tolerance_ms is not None:
        return params.timing_tolerance_ms * Fraction(base_hz, 1000)
    return Fraction(math.ceil(Fraction(m, k)), 1)


def _compute_delay_ticks(
    timeline: TemporalTimeline,
    u_ticks: Sequence[Fraction],
    m: int,
    base_hz: int,
    slack_ticks: Fraction,
) -> Fraction:
    if timeline.on is not None and timeline.touch is not None:
        base_delay = max(Fraction(0, 1), u_ticks[timeline.on] - u_ticks[timeline.touch]) + slack_ticks
    else:
        base_delay = Fraction(m, 1)
    if timeline.max_delay_ms is not None:
        policy_delay = timeline.max_delay_ms * Fraction(base_hz, 1000)
        return min(base_delay, policy_delay)
    return base_delay


def _transition_exceeds_source_gap(
    clock: RationalClock,
    u_ticks: Sequence[Fraction],
    i: int,
    j: int,
    params: TemporalRDParams,
) -> bool:
    if params.max_source_gap_ms is not None:
        gap_ms = (clock.pts_seconds[j] - clock.pts_seconds[i]) * 1000
        if gap_ms > params.max_source_gap_ms:
            return True
    if params.max_source_gap_ticks is not None:
        if (u_ticks[j] - u_ticks[i]) > params.max_source_gap_ticks:
            return True
    return False


class ConstrainedRDProblem:
    """Exact variable-hold exposure-sheet RD problem with rational timing bounds and V2 causality."""

    def __init__(
        self,
        timeline: TemporalTimeline,
        distances: np.ndarray,
        tick_cost: np.ndarray,
        k: int,
        m: int,
        base_hz: int = DEFAULT_BASE_HZ,
        *,
        params: TemporalRDParams = DEFAULT_TEMPORAL_RD_PARAMS,
        eligible: Sequence[bool] | None = None,
        health: bool = True,
        causal: bool = True,
        merged: bool = False,
        endpoint_policy: str = "pinned",
        extra_ineligible: Sequence[int] = (),
        blocked_transitions: Sequence[tuple[int, int]] = (),
        enforce_hold_cap: bool = True,
        enforce_source_gap: bool = True,
    ) -> None:
        if not isinstance(timeline, TemporalTimeline):
            raise ValueError("timeline must be a TemporalTimeline")
        if endpoint_policy not in VALID_ENDPOINT_POLICIES:
            raise ValueError(f"invalid endpoint_policy: {endpoint_policy!r}")

        self.t = timeline
        self.par = params
        self.n = timeline.num_frames
        self.k = _require_positive_int(k, "k")
        self.m = _require_positive_int(m, "m")
        self.hz = _require_positive_int(base_hz, "base_hz")
        if not 2 <= self.k <= min(self.n, self.m):
            raise ValueError(f"require 2 <= K <= min(M, N); got K={self.k}, M={self.m}, N={self.n}")

        self.health = bool(health)
        self.causal = bool(causal)
        self.merged = bool(merged)
        self.endpoint_policy = endpoint_policy
        self.enforce_hold_cap = bool(enforce_hold_cap)
        self.enforce_source_gap = bool(enforce_source_gap)

        self.tick_cost = np.asarray(tick_cost, dtype=np.float64)
        self.distances = np.asarray(distances, dtype=np.float64)
        if self.tick_cost.shape != (self.n, self.m) or not np.isfinite(self.tick_cost).all():
            raise ValueError(f"expected finite ({self.n}, {self.m}) tick_cost, got {self.tick_cost.shape}")
        if self.distances.shape != (self.n, self.n) or not np.isfinite(self.distances).all():
            raise ValueError(f"expected finite ({self.n}, {self.n}) distances, got {self.distances.shape}")
        self.prefix = np.pad(self.tick_cost.cumsum(axis=1), ((0, 0), (1, 0))).tolist()

        if eligible is not None and len(eligible) != self.n:
            raise ValueError(f"eligible length ({len(eligible)}) != N ({self.n})")
        # Caller restrictions may exclude further frames, never undo a V2 veto.
        self.base_eligible = tuple(
            safe and (eligible is None or bool(eligible[i])) for i, safe in enumerate(timeline.eligible)
        )
        forbidden = {int(idx) for idx in extra_ineligible}
        self.allowed = tuple((not self.health or v) and i not in forbidden for i, v in enumerate(self.base_eligible))
        self.blocked = frozenset((int(a), int(b)) for a, b in blocked_transitions)

        # Exact rational hold cap and timing coordinates.
        self.max_hold_ticks = ms_to_max_ticks(params.max_hold_ms, self.hz) if self.enforce_hold_cap else self.m
        self.u_ticks = timeline.mapped_ticks(self.m)
        if len(self.u_ticks) != self.n:
            raise ValueError("clock boundaries must define one interval per source frame")
        self.slack_ticks = _compute_slack_ticks(self.k, self.m, self.hz, params)
        self.delay_ticks = _compute_delay_ticks(timeline, self.u_ticks, self.m, self.hz, self.slack_ticks)

        # For integer x, x < r iff x < ceil(r), and x > r iff x > floor(r).
        # Compute these exact bounds once for all candidate hold lengths.
        self._delay_floor = math.floor(self.delay_ticks)
        if timeline.touch is not None:
            touch = self.u_ticks[timeline.touch]
            self._touch_floor = math.floor(touch)
            self._latest_pre_end = math.floor(touch + self.slack_ticks)
        if timeline.release is not None:
            self._release_ceil = math.ceil(self.u_ticks[timeline.release])

        # Required contact coverage set (enforced independently of contact_first, CR-H6).
        self.requires_contact_coverage = bool(self.causal and timeline.required_contact_frames)
        self.required_contact_set = frozenset(
            i for i in timeline.required_contact_frames if timeline.contact[i]
        )

        # Preflight mathematical feasibility checks (H14, R2-H6, CR-H6, CR-M4).
        errors: list[str] = []
        if self.causal:
            errors.extend(timeline.v2_vetoes)
            errors.extend(timeline.source_errors)
        if self.max_hold_ticks < 1 or self.k * self.max_hold_ticks < self.m:
            errors.append("infeasible_hold_cap")
        if self.endpoint_policy == "pinned" and (not self.allowed[0] or not self.allowed[-1]):
            errors.append("unsafe_pinned_endpoint")
        if sum(self.allowed) < self.k:
            errors.append("insufficient_eligible_textures")
        if self.requires_contact_coverage:
            if not self.required_contact_set:
                errors.append("missing_required_contact_evidence")
            elif not any(self.allowed[i] for i in self.required_contact_set):
                errors.append("no_eligible_required_contact")
        if self.causal and timeline.contact_first:
            if timeline.touch is None:
                errors.append("missing_native_contact")
            elif not any(
                self.allowed[i] and timeline.contact[i]
                for i in range(timeline.touch, timeline.release if timeline.release is not None else self.n)
            ):
                errors.append("no_eligible_initial_contact")
        if self.causal and timeline.on is None:
            errors.append("missing_native_response")
        if self.causal and timeline.done is None:
            errors.append("missing_native_completion")
        if self.causal and timeline.release is not None:
            if not any(
                self.allowed[i] and timeline.separated[i] and not timeline.contact[i]
                for i in range(timeline.release, self.n)
            ):
                errors.append("no_eligible_release")

        # Precompute legal forward edges.
        self.next: dict[int, list[int]] = {}
        for i in range(-1, self.n):
            candidates: list[int] = []
            if i < 0:
                targets = [0] if self.endpoint_policy == "pinned" else list(range(self.n))
            else:
                targets = list(range(i + 1, self.n))
            for j in targets:
                if not self.allowed[j]:
                    continue
                if i >= 0:
                    if (i, j) in self.blocked:
                        continue
                    if self.enforce_source_gap and _transition_exceeds_source_gap(
                        timeline.clock, self.u_ticks, i, j, params
                    ):
                        continue
                    if self.causal and not self.merged:
                        if float(self.distances[i, j]) > params.max_jump:
                            continue
                        if timeline.valid[i] and timeline.valid[j]:
                            dq = float(timeline.q[j] - timeline.q[i])
                            if not timeline.reversible and dq < -params.max_reverse:
                                continue
                            if not timeline.appearance and dq > params.max_prop_step:
                                continue
                candidates.append(j)
            self.next[i] = candidates

        # Preflight reachability check under pinned endpoints & source-gap caps (CR-M4).
        if not errors and self.endpoint_policy == "pinned":
            reachable: set[int] = {0}
            for _ in range(self.k - 1):
                nxt_reach: set[int] = set()
                for u in reachable:
                    nxt_reach.update(self.next[u])
                reachable = nxt_reach
                if not reachable:
                    break
            if (self.n - 1) not in reachable:
                if self.enforce_source_gap and (
                    params.max_source_gap_ms is not None or params.max_source_gap_ticks is not None
                ):
                    errors.append("infeasible_source_gap_cap")
                else:
                    errors.append("infeasible_transition_graph")

        self.errors = tuple(dict.fromkeys(errors))

        self._transition_cache: dict[tuple[int, int, int, int], tuple[int, int] | None] = {}

    def durations(self, slot_index: int, elapsed_ticks: int) -> range:
        remaining = self.k - slot_index - 1
        lo = 1
        hi = self.m - elapsed_ticks - remaining
        if remaining == 0:
            lo = max(lo, self.m - elapsed_ticks)
        return range(lo, min(hi, self.max_hold_ticks) + 1)

    def delta(self, phase: int, timer: int, j: int, m: int) -> tuple[int, int] | None:
        if not self.causal:
            return PRE, -1
        t = self.t
        if not t.valid[j]:
            return None
        c = t.contact_states[j] == "contact"
        sep = t.contact_states[j] == "separated"
        moved = t.is_moved(j)
        final = t.is_completed(j)
        m_frac = Fraction(m, 1)

        # Late regrasp or unconfirmed release is always forbidden once j >= release.
        if t.release is not None and j >= t.release:
            if c or not sep:
                return None

        if phase == PRE:
            if t.contact_first:
                if c:
                    if t.touch is None or (t.release is not None and j >= t.release):
                        return None
                    if abs(m_frac - self.u_ticks[t.touch]) > self.slack_ticks:
                        return None
                    phase, timer = TOUCHED, m
                elif moved or (t.on is not None and j >= t.on):
                    return None
            else:
                # Non-contact-first profile: may transition directly PRE -> MOVING without prior touch.
                if moved:
                    if t.on is None or j < t.on or abs(m_frac - self.u_ticks[t.on]) > self.slack_ticks:
                        return None
                    phase, timer = MOVING, -1
                elif c and t.touch is not None and (t.release is None or j < t.release):
                    if abs(m_frac - self.u_ticks[t.touch]) <= self.slack_ticks:
                        phase, timer = TOUCHED, m

        if phase == TOUCHED:
            if t.contact_first:
                if (t.continuous and not c) or Fraction(m - timer, 1) > self.delay_ticks:
                    return None
                if moved:
                    if (
                        t.on is None
                        or j < t.on
                        or abs(m_frac - self.u_ticks[t.on]) > self.slack_ticks
                        or (timer == m and t.strict)
                        or (t.release is not None and j >= t.release and t.continuous)
                    ):
                        return None
                    phase, timer = MOVING, -1
            else:
                if moved:
                    if t.on is None or j < t.on or abs(m_frac - self.u_ticks[t.on]) > self.slack_ticks:
                        return None
                    phase, timer = MOVING, -1

        if phase == MOVING:
            if not t.reversible and not moved:
                return None
            if t.continuous and t.contact_first and not c:
                # Allowed only if simultaneously completing and releasing on a confirmed separated frame.
                if not (final and t.done is not None and j >= t.done and t.release is not None and j >= t.release and sep):
                    return None
            if final and t.done is not None and j >= t.done:
                phase = DONE

        if phase in (DONE, RELEASED):
            if not t.reversible and not final:
                return None
            if t.release is not None and j >= t.release:
                if not sep or c:
                    return None
                phase = RELEASED
            elif t.continuous and t.contact_first and t.release is not None and j < t.release and not c:
                return None

        # Even without contact-first ordering, a continuous hold cannot release
        # while still waiting for motion. Completion on this slot is sufficient.
        if t.continuous and t.release is not None and j >= t.release and phase != RELEASED:
            return None
        return phase, timer

    def advance(self, phase: int, timer: int, j: int, m: int, d: int) -> tuple[int, int] | None:
        if not self.causal:
            return PRE, -1
        key = (phase, timer, j, m)
        if key not in self._transition_cache:
            self._transition_cache[key] = self.delta(phase, timer, j, m)
        state = self._transition_cache[key]
        if state is None:
            return None
        t = self.t
        if t.continuous and t.contact_first and t.release is not None and t.touch is not None:
            if m < self._release_ceil and m + d > self._touch_floor:
                if t.contact_states[j] != "contact":
                    return None
        if state[0] == TOUCHED and t.contact_first and m + d - state[1] > self._delay_floor:
            return None
        if state[0] == PRE and t.contact_first and t.touch is not None:
            if m + d > self._latest_pre_end:
                return None
        return state

    def accepts(self, state: tuple[int, int]) -> bool:
        if not self.causal:
            return True
        expected = RELEASED if self.t.release is not None else DONE
        return state[0] == expected


_DPState = tuple[int, int, int, int, int]  # (elapsed_ticks, last_frame, phase, timer, req_contact_covered)


def solve_constrained_rd_dp(problem: ConstrainedRDProblem, *, mode: str = "constrained_rd") -> ExposureSheet | None:
    """Exact factored sparse DP minimizing interval-integrated distortion under hard constraints."""
    p = problem
    if p.errors:
        return None
    init_cov = 0 if p.requires_contact_coverage else 1
    frontier: dict[_DPState, float] = {(0, -1, PRE, -1, init_cov): 0.0}
    parents: list[dict[_DPState, _DPState]] = []

    for slot in range(p.k):
        remaining = p.k - slot - 1
        incoming: dict[_DPState, tuple[float, _DPState]] = {}
        for prev, score in frontier.items():
            m_cur, i, phase, timer, req_cov = prev
            for j in p.next[i]:
                if j >= p.n - remaining:
                    break
                if remaining == 0 and p.endpoint_policy == "pinned" and j != p.n - 1:
                    continue
                next_cov = 1 if (req_cov or j in p.required_contact_set) else 0
                if remaining == 0 and next_cov == 0:
                    continue
                key = (m_cur, j, phase, timer, next_cov)
                best = incoming.get(key)
                if best is None or score < best[0] or (score == best[0] and prev < best[1]):
                    incoming[key] = (score, prev)

        nxt: dict[_DPState, float] = {}
        back: dict[_DPState, _DPState] = {}
        for (m_cur, j, phase, timer, next_cov), (score, prev) in incoming.items():
            prefix = p.prefix[j]
            for d in p.durations(slot, m_cur):
                if m_cur + d + remaining * p.max_hold_ticks < p.m:
                    continue
                state = p.advance(phase, timer, j, m_cur, d)
                if state is None or (remaining == 0 and not p.accepts(state)):
                    continue
                n_key = (m_cur + d, j, state[0], state[1], next_cov)
                value = score + (prefix[m_cur + d] - prefix[m_cur])
                cur_best = nxt.get(n_key)
                if cur_best is None or value < cur_best or (value == cur_best and prev < back[n_key]):
                    nxt[n_key] = value
                    back[n_key] = prev
        if not nxt:
            return None
        frontier = nxt
        parents.append(back)

    best_end = min(frontier, key=lambda st: (frontier[st], st))
    optimum = frontier[best_end]
    indices: list[int] = []
    holds: list[int] = []
    cur = best_end
    for back in reversed(parents):
        prev = back[cur]
        indices.append(cur[1])
        holds.append(cur[0] - prev[0])
        cur = prev
    indices.reverse()
    holds.reverse()

    validate_exposure_sheet(indices, holds, p.k, p.m, p.n, endpoint_policy=p.endpoint_policy)
    if max(holds) > p.max_hold_ticks:
        raise AssertionError(f"max hold {max(holds)} exceeds cap {p.max_hold_ticks}")
    realized = float(p.tick_cost[np.repeat(indices, holds), np.arange(p.m)].sum(dtype=np.float64))
    if abs(realized - optimum) >= 1e-11:
        raise AssertionError(f"DP optimum {optimum} != realized tick cost {realized}")

    return ExposureSheet.from_schedule(
        source_indices=indices,
        hold_ticks=holds,
        pts_seconds=[float(p.t.clock.pts_seconds[idx]) for idx in indices],
        base_hz=p.hz,
        objective_cost=realized,
        mode=mode,
    )


def solve_unconstrained_rd(
    timeline: TemporalTimeline,
    distances: np.ndarray,
    tick_cost: np.ndarray,
    k: int,
    m: int,
    *,
    base_hz: int = DEFAULT_BASE_HZ,
    params: TemporalRDParams = DEFAULT_TEMPORAL_RD_PARAMS,
    endpoint_policy: str = "pinned",
) -> ExposureSheet | None:
    """Unconstrained RD baseline: ignores causal constraints, health, hold cap, and source-gap cap."""
    problem = ConstrainedRDProblem(
        timeline,
        distances,
        tick_cost,
        k,
        m,
        base_hz,
        params=params,
        health=False,
        causal=False,
        merged=True,
        endpoint_policy=endpoint_policy,
        enforce_hold_cap=False,
        enforce_source_gap=False,
    )
    return solve_constrained_rd_dp(problem, mode="unconstrained_rd")


def solve_cap_matched_rd(
    timeline: TemporalTimeline,
    distances: np.ndarray,
    tick_cost: np.ndarray,
    k: int,
    m: int,
    *,
    base_hz: int = DEFAULT_BASE_HZ,
    params: TemporalRDParams = DEFAULT_TEMPORAL_RD_PARAMS,
    endpoint_policy: str = "pinned",
    blocked_transitions: Sequence[tuple[int, int]] = (),
) -> ExposureSheet | None:
    """Cap-matched RD baseline: enforces identical hold/gap caps WITHOUT causal constraints.

    Strictly NEVER auto-relaxes hold or source-gap caps (R2-H6). Returns None if infeasible.
    """
    problem = ConstrainedRDProblem(
        timeline,
        distances,
        tick_cost,
        k,
        m,
        base_hz,
        params=params,
        health=False,
        causal=False,
        merged=True,
        endpoint_policy=endpoint_policy,
        blocked_transitions=blocked_transitions,
        enforce_hold_cap=True,
        enforce_source_gap=True,
    )
    return solve_constrained_rd_dp(problem, mode="cap_matched_rd")


def audit_delivered_sheet(
    timeline: TemporalTimeline,
    sheet: ExposureSheet,
    distances: np.ndarray,
    *,
    expected_k: int,
    expected_total_ticks: int,
    expected_base_hz: int = DEFAULT_BASE_HZ,
    endpoint_policy: str = "pinned",
    params: TemporalRDParams = DEFAULT_TEMPORAL_RD_PARAMS,
    slot_valid_flags: Sequence[bool] | None = None,
    health: bool = True,
    blocked_transitions: Sequence[tuple[int, int]] = (),
) -> dict[str, Any]:
    """Independent C4 delivered-slot auditor with EXTERNAL expected K, M, base_hz and bounds (H14, R2-H6).

    NEVER infers K or M from the candidate sheet.
    """
    if not isinstance(timeline, TemporalTimeline):
        raise ValueError("timeline must be a TemporalTimeline")
    if not isinstance(sheet, ExposureSheet):
        raise ValueError("sheet must be an ExposureSheet")
    if endpoint_policy not in VALID_ENDPOINT_POLICIES:
        raise ValueError(f"invalid endpoint_policy: {endpoint_policy!r}")

    exp_k = _require_positive_int(expected_k, "expected_k")
    exp_m = _require_positive_int(expected_total_ticks, "expected_total_ticks")
    exp_hz = _require_positive_int(expected_base_hz, "expected_base_hz")
    dist = np.asarray(distances, dtype=np.float64)
    n = timeline.num_frames
    if dist.shape != (n, n) or not np.isfinite(dist).all():
        raise ValueError(f"expected finite ({n}, {n}) distances matrix, got {dist.shape}")

    reasons: list[str] = list(timeline.v2_vetoes) + list(timeline.source_errors)
    transitions: list[tuple[int, int, str]] = []
    blocked = {(int(a), int(b)) for a, b in blocked_transitions}

    indices = sheet.source_indices
    holds = sheet.hold_ticks
    starts = sheet.start_ticks

    if sheet.clock_version != CLOCK_SCHEMA_VERSION:
        reasons.append("invalid_clock_version")
    if sheet.base_hz != exp_hz:
        reasons.append("base_hz_mismatch")
    if len(indices) != exp_k or len(holds) != exp_k:
        reasons.append("slot_count_mismatch")
    if sheet.total_ticks != exp_m or sum(holds) != exp_m:
        reasons.append("total_ticks_mismatch")
    if holds != sheet.frame_durations:
        reasons.append("frame_durations_mismatch")
    if any(j < 0 or j >= n for j in indices) or any(b <= a for a, b in zip(indices, indices[1:])):
        reasons.append("invalid_source_indices")
    if endpoint_policy == "pinned" and (not indices or indices[0] != 0 or indices[-1] != n - 1):
        reasons.append("invalid_endpoints")

    if slot_valid_flags is not None and len(slot_valid_flags) != len(indices):
        raise ValueError("slot_valid_flags length must match delivered slot count")

    max_hold_ticks = ms_to_max_ticks(params.max_hold_ms, exp_hz)
    u_ticks = timeline.mapped_ticks(exp_m)
    slack_ticks = _compute_slack_ticks(exp_k, exp_m, exp_hz, params)
    delay_ticks = _compute_delay_ticks(timeline, u_ticks, exp_m, exp_hz, slack_ticks)

    touch_at: int | None = None
    onset_at: int | None = None
    completion_at: int | None = None
    release_at: int | None = None
    pre_contact = "native_pre_contact_response" in reasons

    for slot, (j, m_cur, d) in enumerate(zip(indices, starts, holds)):
        if Fraction(d * 1000, exp_hz) > params.max_hold_ms:
            reasons.append("max_hold_exceeded")
        if j < 0 or j >= n:
            continue
        if sheet.pts_seconds[slot] != float(timeline.clock.pts_seconds[j]):
            reasons.append("source_pts_mismatch")
        if health and not timeline.eligible[j]:
            reasons.append("ineligible_delivered_slot")
        if slot_valid_flags is not None and not bool(slot_valid_flags[slot]):
            reasons.append("delivered_slot_anatomical_defect")
        if not timeline.valid[j]:
            reasons.append("unknown_prop_state")

        if slot > 0:
            prev_j = indices[slot - 1]
            if 0 <= prev_j < n:
                if (prev_j, j) in blocked:
                    transitions.append((prev_j, j, "blocked_transition"))
                if _transition_exceeds_source_gap(timeline.clock, u_ticks, prev_j, j, params):
                    transitions.append((prev_j, j, "excess_source_gap"))
                if float(dist[prev_j, j]) > params.max_jump:
                    transitions.append((prev_j, j, "jump_limit"))
                if timeline.valid[prev_j] and timeline.valid[j]:
                    dq = float(timeline.q[j] - timeline.q[prev_j])
                    if not timeline.reversible and dq < -params.max_reverse:
                        transitions.append((prev_j, j, "prop_reversal"))
                    if not timeline.appearance and dq > params.max_prop_step:
                        transitions.append((prev_j, j, "prop_step"))

        c = timeline.contact[j]
        sep = timeline.separated[j]
        if c:
            if timeline.release is not None and j >= timeline.release:
                reasons.append("late_regrasp")
            elif touch_at is None:
                touch_at = m_cur

        moved = timeline.is_moved(j)
        terminal = timeline.is_completed(j)

        if timeline.contact_first and touch_at is None and timeline.on is not None and j >= timeline.on:
            pre_contact = True
            reasons.append("pre_contact_response")
        if moved and onset_at is None:
            onset_at = m_cur
            if timeline.contact_first:
                if touch_at is None or (timeline.strict and touch_at == onset_at):
                    pre_contact = True
                    reasons.append("displayed_response_without_prior_touch")
                if timeline.continuous and timeline.release is not None and j >= timeline.release:
                    reasons.append("onset_at_or_after_release")
            if timeline.on is None or j < timeline.on:
                reasons.append("unconfirmed_response")

        was_completed = completion_at is not None
        if timeline.done is not None and j >= timeline.done and terminal and onset_at is not None:
            if completion_at is None:
                completion_at = m_cur

        if not timeline.reversible:
            if onset_at is not None and not moved:
                reasons.append("lost_response")
            if completion_at is not None and not terminal:
                reasons.append("lost_completion")

        if timeline.release is not None and j >= timeline.release:
            if sep and not c:
                if release_at is None:
                    release_at = m_cur
            else:
                reasons.append("unconfirmed_release")

        if timeline.continuous and timeline.contact_first:
            inside_window = (
                timeline.release is not None
                and timeline.touch is not None
                and Fraction(m_cur, 1) < u_ticks[timeline.release]
                and Fraction(m_cur + d, 1) > u_ticks[timeline.touch]
            )
            at_simultaneous_done_release = (
                timeline.release is not None
                and j >= timeline.release
                and completion_at is not None
                and sep
            )
            still_in_contact_span = (
                (not was_completed and not at_simultaneous_done_release)
                or (timeline.release is not None and j < timeline.release)
            )
            needed = touch_at is not None and still_in_contact_span
            if (inside_window or needed) and not c:
                reasons.append("required_contact_gap")

    if timeline.required_contact_frames:
        witnessed_req = {i for i in timeline.required_contact_frames if timeline.contact[i]}
        if not witnessed_req:
            reasons.append("missing_required_contact_evidence")
        elif not any(j in witnessed_req for j in indices):
            reasons.append("missing_required_contact_coverage")
    if timeline.contact_first:
        if touch_at is None:
            reasons.append("missing_initial_touch")
        elif timeline.touch is None or abs(Fraction(touch_at, 1) - u_ticks[timeline.touch]) > slack_ticks:
            reasons.append("touch_window")
    if onset_at is None:
        reasons.append("missing_response")
    elif timeline.on is None or abs(Fraction(onset_at, 1) - u_ticks[timeline.on]) > slack_ticks:
        reasons.append("response_window")
    if timeline.contact_first and touch_at is not None and onset_at is not None:
        if Fraction(onset_at - touch_at, 1) > delay_ticks:
            reasons.append("response_delay")
    if completion_at is None:
        reasons.append("missing_terminal_progress")
    if timeline.release is not None and release_at is None:
        reasons.append("missing_release")
    if release_at is not None and completion_at is not None and release_at < completion_at and timeline.continuous:
        reasons.append("premature_release")

    reasons.extend(code for _, _, code in transitions)
    unique_errors = sorted(set(reasons))
    return {
        "causal_ok": len(unique_errors) == 0,
        "pre_contact_violation": pre_contact,
        "causal_errors": unique_errors,
        "v2_vetoes": list(timeline.v2_vetoes),
        "m_touch": touch_at,
        "m_on": onset_at,
        "m_done": completion_at,
        "m_release": release_at,
        "invalid_transitions": transitions,
        "expected_k": exp_k,
        "expected_total_ticks": exp_m,
        "expected_base_hz": exp_hz,
        "max_hold_ticks_allowed": max_hold_ticks,
    }


def solve_dual_track_candidate(
    timeline: TemporalTimeline,
    distances: np.ndarray,
    tick_cost: np.ndarray,
    k: int,
    m: int,
    *,
    base_hz: int = DEFAULT_BASE_HZ,
    params: TemporalRDParams = DEFAULT_TEMPORAL_RD_PARAMS,
    eligible: Sequence[bool] | None = None,
    endpoint_policy: str = "pinned",
    extra_ineligible: Sequence[int] = (),
    blocked_transitions: Sequence[tuple[int, int]] = (),
) -> dict[str, Any]:
    """Solve and audit only the dual candidate. Its pixels may not be the merged reference."""
    problem = ConstrainedRDProblem(
        timeline,
        distances,
        tick_cost,
        k,
        m,
        base_hz,
        params=params,
        eligible=eligible,
        health=True,
        causal=True,
        merged=False,
        endpoint_policy=endpoint_policy,
        extra_ineligible=extra_ineligible,
        blocked_transitions=blocked_transitions,
        enforce_hold_cap=True,
        enforce_source_gap=True,
    )
    sheet = solve_constrained_rd_dp(problem, mode="constrained_rd")
    if sheet is not None:
        audit = audit_delivered_sheet(
            timeline,
            sheet,
            distances,
            expected_k=k,
            expected_total_ticks=m,
            expected_base_hz=base_hz,
            endpoint_policy=endpoint_policy,
            params=params,
            health=True,
            slot_valid_flags=tuple(problem.allowed[j] for j in sheet.source_indices),
            blocked_transitions=blocked_transitions,
        )
        failure_reasons = list(audit["causal_errors"])
    else:
        failure_reasons = list(problem.errors) or ["infeasible_causal_sheet"]
        audit = None
    return {
        "candidate_sheet": sheet,
        "dual_track_feasible": audit is not None and audit["causal_ok"],
        "reasons": sorted(set(failure_reasons)),
        "audit": audit,
    }


def solve_merged_fallback(
    timeline: TemporalTimeline,
    distances: np.ndarray,
    tick_cost: np.ndarray,
    k: int,
    m: int,
    *,
    base_hz: int = DEFAULT_BASE_HZ,
    params: TemporalRDParams = DEFAULT_TEMPORAL_RD_PARAMS,
    endpoint_policy: str = "pinned",
    blocked_transitions: Sequence[tuple[int, int]] = (),
) -> tuple[ExposureSheet, str]:
    """Schedule the actual merged reference after rejecting the dual candidate."""
    # Honest fallback: prefer cap-matched merged sheet; if caps themselves make merged infeasible,
    # fall back to unconstrained merged sheet while recording the exact fallback_mode.
    fallback_sheet = solve_cap_matched_rd(
        timeline,
        distances,
        tick_cost,
        k,
        m,
        base_hz=base_hz,
        params=params,
        endpoint_policy=endpoint_policy,
        blocked_transitions=blocked_transitions,
    )
    fallback_mode = "cap_matched_merged"
    if fallback_sheet is None:
        fallback_sheet = solve_unconstrained_rd(
            timeline,
            distances,
            tick_cost,
            k,
            m,
            base_hz=base_hz,
            params=params,
            endpoint_policy=endpoint_policy,
        )
        fallback_mode = "unconstrained_merged"
    if fallback_sheet is None:
        raise ValueError("No feasible merged fallback exposure sheet exists")

    return replace(fallback_sheet, mode="merged_fallback"), fallback_mode


def solve_with_honest_fallback(
    timeline: TemporalTimeline,
    distances: np.ndarray,
    tick_cost: np.ndarray,
    k: int,
    m: int,
    *,
    base_hz: int = DEFAULT_BASE_HZ,
    params: TemporalRDParams = DEFAULT_TEMPORAL_RD_PARAMS,
    eligible: Sequence[bool] | None = None,
    endpoint_policy: str = "pinned",
    extra_ineligible: Sequence[int] = (),
    blocked_transitions: Sequence[tuple[int, int]] = (),
) -> dict[str, Any]:
    """Solve both branches against a common reference, preserving all dual-track vetoes."""
    result = solve_dual_track_candidate(
        timeline, distances, tick_cost, k, m, base_hz=base_hz, params=params, eligible=eligible,
        endpoint_policy=endpoint_policy, extra_ineligible=extra_ineligible, blocked_transitions=blocked_transitions,
    )
    sheet, mode = result["candidate_sheet"], None
    if not result["dual_track_feasible"]:
        sheet, mode = solve_merged_fallback(
            timeline, distances, tick_cost, k, m, base_hz=base_hz, params=params,
            endpoint_policy=endpoint_policy, blocked_transitions=blocked_transitions,
        )
    return {**result, "sheet": sheet, "fallback_mode": mode}


# ---------------------------------------------------------------------------
# 5. Independent Declarative Feasibility Oracle & Exhaustive Exactness Oracle
# ---------------------------------------------------------------------------


def check_declarative_feasibility(
    timeline: TemporalTimeline,
    distances: np.ndarray,
    indices: Sequence[int],
    holds: Sequence[int],
    *,
    expected_k: int,
    expected_total_ticks: int,
    expected_base_hz: int = DEFAULT_BASE_HZ,
    params: TemporalRDParams = DEFAULT_TEMPORAL_RD_PARAMS,
    eligible: Sequence[bool] | None = None,
    health: bool = True,
    causal: bool = True,
    merged: bool = False,
    endpoint_policy: str = "pinned",
    extra_ineligible: Sequence[int] = (),
    blocked_transitions: Sequence[tuple[int, int]] = (),
    enforce_hold_cap: bool = True,
    enforce_source_gap: bool = True,
) -> tuple[bool, list[str]]:
    """Independent declarative constraint feasibility oracle (shares ZERO DP transition code).

    Evaluates all structural, rational-time, eligibility, transition, and causal timeline
    invariants directly over the full delivered schedule `(indices, holds)`.
    """
    violations: list[str] = []
    n = timeline.num_frames
    distances = np.asarray(distances, dtype=np.float64)
    if distances.shape != (n, n) or not np.isfinite(distances).all():
        raise ValueError(f"expected finite ({n}, {n}) distances matrix, got {distances.shape}")
    # Strictly reject non-integer / fractional / bool indices or holds without int() coercion (CR-M4).
    if any(not _is_int(v) for v in indices) or any(not _is_int(v) for v in holds):
        return False, ["non_integer_schedule"]
    idx_list = [int(v) for v in indices]
    hold_list = [int(v) for v in holds]

    if len(idx_list) != expected_k or len(hold_list) != expected_k:
        return False, ["slot_count_mismatch"]
    if any(h < 1 for h in hold_list) or sum(hold_list) != expected_total_ticks:
        return False, ["invalid_holds"]
    if any(j < 0 or j >= n for j in idx_list) or any(b <= a for a, b in zip(idx_list, idx_list[1:])):
        return False, ["invalid_source_indices"]
    if endpoint_policy == "pinned" and (idx_list[0] != 0 or idx_list[-1] != n - 1):
        violations.append("invalid_endpoints")

    # Independent rational hold bound check.
    if enforce_hold_cap:
        for h in hold_list:
            if Fraction(h * 1000, expected_base_hz) > params.max_hold_ms:
                violations.append("max_hold_exceeded")
                break

    # Eligibility / health.
    if eligible is not None and len(eligible) != n:
        raise ValueError(f"eligible length ({len(eligible)}) != N ({n})")
    forbidden = {int(v) for v in extra_ineligible}
    for j in idx_list:
        if j in forbidden or (health and (not timeline.eligible[j] or (eligible is not None and not eligible[j]))):
            violations.append("ineligible_frame")
            break

    # Independent rational mapping & pairwise transition checks (zero shared DP helper calls, CR-M4).
    b_raw = timeline.clock.boundaries_seconds
    span_sec = b_raw[-1] - b_raw[0]
    u_ticks = tuple(Fraction(expected_total_ticks) * (b_raw[i] - b_raw[0]) / span_sec for i in range(n))
    blocked = {(int(a), int(b)) for a, b in blocked_transitions}
    for a, b in zip(idx_list, idx_list[1:]):
        if (a, b) in blocked:
            violations.append("blocked_transition")
        if enforce_source_gap:
            if params.max_source_gap_ms is not None:
                if (timeline.clock.pts_seconds[b] - timeline.clock.pts_seconds[a]) * 1000 > params.max_source_gap_ms:
                    violations.append("excess_source_gap")
            if params.max_source_gap_ticks is not None:
                if (u_ticks[b] - u_ticks[a]) > params.max_source_gap_ticks:
                    violations.append("excess_source_gap")
        if causal and not merged:
            if float(distances[a, b]) > params.max_jump:
                violations.append("jump_limit")
            if timeline.valid[a] and timeline.valid[b]:
                dq = float(timeline.q[b] - timeline.q[a])
                if not timeline.reversible and dq < -params.max_reverse:
                    violations.append("prop_reversal")
                if not timeline.appearance and dq > params.max_prop_step:
                    violations.append("prop_step")

    if not causal:
        return (len(violations) == 0), sorted(set(violations))

    # V2 vetoes & native source errors.
    violations.extend(timeline.v2_vetoes)
    violations.extend(timeline.source_errors)

    if any(not timeline.valid[j] for j in idx_list):
        violations.append("invalid_prop_observation")

    # Required contact coverage (independent of contact_first, CR-H6).
    if timeline.required_contact_frames:
        witnessed_req = {i for i in timeline.required_contact_frames if timeline.contact[i]}
        if not witnessed_req:
            violations.append("missing_required_contact_evidence")
        elif not any(j in witnessed_req for j in idx_list):
            violations.append("missing_required_contact_coverage")

    starts = list(itertools.accumulate([0, *hold_list[:-1]]))
    ends = list(itertools.accumulate(hold_list))
    if params.timing_tolerance_ms is not None:
        slack_ticks = params.timing_tolerance_ms * Fraction(expected_base_hz, 1000)
    else:
        slack_ticks = Fraction((expected_total_ticks + expected_k - 1) // expected_k, 1)
    if timeline.on is not None and timeline.touch is not None:
        base_delay = max(Fraction(0, 1), u_ticks[timeline.on] - u_ticks[timeline.touch]) + slack_ticks
    else:
        base_delay = Fraction(expected_total_ticks, 1)
    delay_ticks = (
        min(base_delay, timeline.max_delay_ms * Fraction(expected_base_hz, 1000))
        if timeline.max_delay_ms is not None else base_delay
    )

    # Late regrasp / release separation check.
    if timeline.release is not None:
        for j in idx_list:
            if j >= timeline.release:
                if timeline.contact[j]:
                    violations.append("late_regrasp")
                if not timeline.separated[j]:
                    violations.append("unconfirmed_release")

    # Identify first touch (strictly before release if release exists).
    s_touch = next(
        (
            s for s, j in enumerate(idx_list)
            if timeline.contact[j] and (timeline.release is None or j < timeline.release)
        ),
        None,
    )
    # Identify first response onset.
    s_on = next((s for s, j in enumerate(idx_list) if timeline.is_moved(j)), None)

    if timeline.contact_first:
        if timeline.touch is None or s_touch is None:
            violations.append("missing_initial_touch")
        else:
            if abs(Fraction(starts[s_touch], 1) - u_ticks[timeline.touch]) > slack_ticks:
                violations.append("touch_window")
            # No pre-touch slot may have moved or reached native onset frame.
            for s in range(s_touch):
                if timeline.is_moved(idx_list[s]) or (timeline.on is not None and idx_list[s] >= timeline.on):
                    violations.append("pre_contact_response")
    if timeline.on is None or s_on is None:
        violations.append("missing_response")
    else:
        if idx_list[s_on] < timeline.on:
            violations.append("unconfirmed_response")
        if abs(Fraction(starts[s_on], 1) - u_ticks[timeline.on]) > slack_ticks:
            violations.append("response_window")
        if timeline.contact_first:
            if s_touch is None or s_on < s_touch:
                violations.append("response_before_touch")
            else:
                if timeline.strict and s_on == s_touch:
                    violations.append("strict_same_slot_touch_onset")
                if Fraction(starts[s_on] - starts[s_touch], 1) > delay_ticks:
                    violations.append("response_delay")
            if timeline.continuous and timeline.release is not None and idx_list[s_on] >= timeline.release:
                violations.append("onset_at_or_after_release")
        if not timeline.reversible:
            if any(not timeline.is_moved(idx_list[s]) for s in range(s_on, expected_k)):
                violations.append("lost_response")

    # Completion (must occur at or after onset and at or after native done).
    s_done: int | None = None
    if s_on is not None and timeline.done is not None:
        s_done = next(
            (s for s in range(s_on, expected_k) if idx_list[s] >= timeline.done and timeline.is_completed(idx_list[s])),
            None,
        )
    if s_done is None:
        violations.append("missing_terminal_progress")
    else:
        if not timeline.reversible:
            if any(not timeline.is_completed(idx_list[s]) for s in range(s_done, expected_k)):
                violations.append("lost_completion")

    # Release attainment.
    if timeline.release is not None:
        if s_done is None:
            violations.append("missing_release")
        else:
            s_rel = next(
                (
                    s for s in range(s_done, expected_k)
                    if idx_list[s] >= timeline.release and timeline.separated[idx_list[s]] and not timeline.contact[idx_list[s]]
                ),
                None,
            )
            if s_rel is None:
                violations.append("missing_release")
            if timeline.continuous and any(idx_list[s] >= timeline.release for s in range(s_done)):
                violations.append("premature_release")

    # Continuous contact over the contact phase & mapped native contact span.
    if timeline.continuous and timeline.contact_first:
        if s_touch is not None:
            # From s_touch through s_done (or until release if release exists):
            for s in range(s_touch, expected_k):
                j = idx_list[s]
                if timeline.release is not None and j >= timeline.release and s_done is not None and s >= s_done:
                    break
                if timeline.release is None and s_done is not None and s > s_done:
                    break
                if not timeline.contact[j]:
                    violations.append("required_contact_gap")
                    break
        if timeline.touch is not None and timeline.release is not None:
            for s in range(expected_k):
                if Fraction(starts[s], 1) < u_ticks[timeline.release] and Fraction(ends[s], 1) > u_ticks[timeline.touch]:
                    if not timeline.contact[idx_list[s]]:
                        violations.append("required_contact_gap_window")
                        break

    return (len(violations) == 0), sorted(set(violations))


def solve_constrained_rd_exhaustive(problem: ConstrainedRDProblem) -> float | None:
    """Exhaustive brute-force oracle using the INDEPENDENT declarative feasibility oracle."""
    p = problem
    if p.endpoint_policy == "pinned":
        index_iter = (
            (0, *inner, p.n - 1)
            for inner in itertools.combinations(range(1, p.n - 1), p.k - 2)
        )
    else:
        index_iter = itertools.combinations(range(p.n), p.k)

    optimum: float | None = None
    for indices in index_iter:
        for cuts in itertools.combinations(range(1, p.m), p.k - 1):
            edges = (0, *cuts, p.m)
            holds = tuple(edges[s + 1] - edges[s] for s in range(p.k))
            feasible, _ = check_declarative_feasibility(
                p.t,
                p.distances,
                indices,
                holds,
                expected_k=p.k,
                expected_total_ticks=p.m,
                expected_base_hz=p.hz,
                params=p.par,
                eligible=p.base_eligible,
                health=p.health,
                causal=p.causal,
                merged=p.merged,
                endpoint_policy=p.endpoint_policy,
                extra_ineligible=tuple(
                    i for i in range(p.n)
                    if not p.allowed[i] and (not p.health or p.base_eligible[i])
                ),
                blocked_transitions=tuple(p.blocked),
                enforce_hold_cap=p.enforce_hold_cap,
                enforce_source_gap=p.enforce_source_gap,
            )
            if not feasible:
                continue
            cost = 0.0
            for j, start, end in zip(indices, edges, edges[1:]):
                cost += float(p.tick_cost[j, start:end].sum(dtype=np.float64))
            if optimum is None or cost < optimum:
                optimum = cost
    return optimum


def verify_constrained_rd_exactness(trials: int = 128, seed: int = 20261215) -> dict[str, Any]:
    """Cross-check DP against exhaustive enumeration AND independent declarative oracle."""
    rng = np.random.default_rng(seed)
    counts = {
        mode: {"feasible": 0, "infeasible": 0}
        for mode in ("causal_contact_first", "causal_non_contact_first", "causal_reversible", "cap_matched", "unconstrained")
    }
    max_error = 0.0

    for trial in range(trials):
        mode_idx = trial % 5
        n = int(rng.integers(5, 9))
        k = int(rng.integers(2, min(n, 5) + 1))
        m = int(rng.integers(k, 10))
        base_hz = 24
        cap_min = max(1, math.ceil(m / k)) if rng.random() < 0.8 else 1
        cap_ticks = int(rng.integers(cap_min, m + 1))
        max_hold_ms = Fraction(cap_ticks * 1000, base_hz)

        # Build exact rational VFR/CFR clock.
        tb = Fraction(1, 12288)
        durs = [int(rng.choice([256, 512, 768])) for _ in range(n)]
        pts_ticks = list(itertools.accumulate([0, *durs[:-1]]))
        clock = build_rational_clock(tb, pts_ticks, frame_durations_ticks=durs)

        touch = int(rng.integers(0, 2))
        on = int(rng.integers(max(1, touch), n - 2))
        done = int(rng.integers(on + 1, n - 1))
        release = done + 1 if rng.random() < 0.45 else None

        states = []
        for idx in range(n):
            if touch <= idx < (release if release is not None else n):
                if touch < idx < done and rng.random() < 0.20:
                    states.append("unknown" if rng.random() < 0.5 else "separated")
                else:
                    states.append("contact")
            elif release is not None and idx >= release:
                states.append("separated" if rng.random() < 0.85 else "unknown")
            else:
                states.append("separated" if rng.random() < 0.7 else "unknown")

        appearance = bool(rng.integers(0, 2))
        q = [0.0] * n
        lo_q = 0.52 if appearance else 0.35
        for idx in range(on, done):
            q[idx] = float(rng.uniform(lo_q, 0.78))
        for idx in range(done, n):
            q[idx] = float(rng.uniform(0.82, 1.0))

        reversible = mode_idx == 2
        if reversible and done + 1 < n and rng.random() < 0.6:
            q[-1] = float(rng.uniform(0.0, 0.3))

        strict = bool(rng.integers(0, 2)) if mode_idx in (0, 2) else False
        contact_first = mode_idx in (0, 2)
        continuous = bool(rng.integers(0, 2)) if contact_first else False
        valid = tuple(bool(v) for v in (rng.random(n) > 0.03))
        eligible = [bool(v) for v in (rng.random(n) > 0.15)]
        if rng.random() < 0.90:
            eligible[0] = True
            eligible[-1] = True

        distances = rng.uniform(0.0, 0.55, (n, n))
        np.fill_diagonal(distances, 0.0)
        blocked = [(i, j) for i, j in itertools.combinations(range(n), 2) if rng.random() < 0.06]
        v2_vetoes = ("v2_wrapped_grip",) if trial % 23 == 0 else ()
        source_errors = ("native_pre_contact_response",) if trial % 19 == 0 else ()

        timeline = TemporalTimeline(
            clock=clock,
            motion="in_place" if appearance else "translate",
            q=tuple(q),
            valid=valid,
            contact_states=tuple(states),
            measured_contact_states=tuple(states),
            delivered_contact_states=None,
            eligible=tuple(eligible),
            onset_floor=0.50 if appearance else 0.12,
            completion_threshold=0.50 if appearance else 0.82,
            appearance=appearance,
            reversible=reversible,
            contact_first=contact_first,
            contact_first_source="explicit_true" if contact_first else "explicit_false",
            continuous=continuous,
            strict=strict,
            touch=touch if contact_first else (touch if rng.random() < 0.5 else None),
            on=on,
            done=done,
            release=release,
            v2_vetoes=v2_vetoes,
            source_errors=source_errors,
        )

        gap_ms = Fraction(int(rng.integers(80, 400)), 1) if rng.random() < 0.35 else None
        params = TemporalRDParams(max_hold_ms=max_hold_ms, max_source_gap_ms=gap_ms)
        cost = rng.random((n, m))
        if trial % 7 == 0:
            # Force exact tied optima.
            cost = np.round(cost, 1)

        if mode_idx in (0, 1, 2):
            mode_name = ("causal_contact_first", "causal_non_contact_first", "causal_reversible")[mode_idx]
            problem = ConstrainedRDProblem(
                timeline, distances, cost, k, m, base_hz, params=params,
                health=True, causal=True, merged=False, blocked_transitions=blocked,
                enforce_hold_cap=True, enforce_source_gap=True,
            )
        elif mode_idx == 3:
            mode_name = "cap_matched"
            problem = ConstrainedRDProblem(
                timeline, distances, cost, k, m, base_hz, params=params,
                health=False, causal=False, merged=True, blocked_transitions=blocked,
                enforce_hold_cap=True, enforce_source_gap=True,
            )
        else:
            mode_name = "unconstrained"
            problem = ConstrainedRDProblem(
                timeline, distances, cost, k, m, base_hz, params=params,
                health=False, causal=False, merged=True, blocked_transitions=(),
                enforce_hold_cap=False, enforce_source_gap=False,
            )

        oracle_cost = solve_constrained_rd_exhaustive(problem)
        actual_sheet = solve_constrained_rd_dp(problem)
        if (actual_sheet is None) != (oracle_cost is None):
            raise AssertionError(
                f"feasibility mismatch on trial {trial} ({mode_name}): "
                f"dp={actual_sheet is not None}, oracle={oracle_cost is not None}, errors={problem.errors}"
            )
        counts[mode_name]["infeasible" if actual_sheet is None else "feasible"] += 1
        if actual_sheet is not None and oracle_cost is not None:
            err = abs(actual_sheet.objective_cost - oracle_cost)
            max_error = max(max_error, err)
            if err >= 1e-11:
                raise AssertionError(f"cost mismatch on trial {trial}: dp={actual_sheet.objective_cost}, oracle={oracle_cost}")
            dec_ok, dec_reasons = check_declarative_feasibility(
                timeline, distances, actual_sheet.source_indices, actual_sheet.hold_ticks,
                expected_k=k, expected_total_ticks=m, expected_base_hz=base_hz, params=params,
                health=problem.health, causal=problem.causal, merged=problem.merged,
                endpoint_policy=problem.endpoint_policy, blocked_transitions=tuple(problem.blocked),
                enforce_hold_cap=problem.enforce_hold_cap, enforce_source_gap=problem.enforce_source_gap,
            )
            if not dec_ok:
                raise AssertionError(f"DP sheet failed declarative oracle on trial {trial}: {dec_reasons}")
            if problem.causal:
                audit = audit_delivered_sheet(
                    timeline, actual_sheet, distances,
                    expected_k=k, expected_total_ticks=m, expected_base_hz=base_hz,
                    params=params, health=True, blocked_transitions=tuple(problem.blocked),
                )
                if not audit["causal_ok"]:
                    raise AssertionError(f"DP sheet failed independent auditor on trial {trial}: {audit['causal_errors']}")

    if max_error >= 1e-11:
        raise AssertionError(f"max_abs_cost_error={max_error} >= 1e-11")
    feasible = sum(c["feasible"] for c in counts.values())
    return {
        "trials": trials,
        "seed": seed,
        "feasible": feasible,
        "infeasible": trials - feasible,
        "by_mode": counts,
        "all_matched": True,
        "max_abs_cost_error": max_error,
    }


# ---------------------------------------------------------------------------
# 6. Cross-Language Exact Round-Half-Up GIF Centisecond Timing (R2-M4, M10)
# ---------------------------------------------------------------------------


def build_gif_delays_cs(
    hold_ticks: Sequence[int],
    base_hz: int | Fraction = DEFAULT_BASE_HZ,
) -> list[int]:
    """Build exact GIF centisecond delays using cumulative round-half-up boundaries (R2-M4).

    Formula:
      cs_boundary(H_i) = floor(100 * H_i / base_hz + 1/2)
      delay_cs[i] = cs_boundary(H_{i+1}) - cs_boundary(H_i)

    For base_hz=24 and the 2s fixture [4,6,5,8,7,5,6,7], cumulative tick 15 gives
    exact 62.5 cs -> deterministically rounds half-up to 63 cs, bounding cumulative
    boundary error to <= 5 ms.
    """
    if not hold_ticks:
        raise ValueError("hold_ticks must be non-empty")
    holds = [_require_positive_int(h, f"hold_ticks[{i}]") for i, h in enumerate(hold_ticks)]
    hz = _parse_fraction(base_hz, "base_hz", allow_zero=False, allow_negative=False)
    boundaries = [0, *itertools.accumulate(holds)]
    cs_bounds = [round_half_up_fraction(Fraction(100 * tick, 1) / hz) for tick in boundaries]
    delays = [b - a for a, b in zip(cs_bounds, cs_bounds[1:])]
    if any(d < 1 for d in delays):
        raise ValueError(f"GIF centisecond delay underflow (< 1 cs) for hold_ticks={holds}, base_hz={hz}")
    return delays


def build_gif_delays_ms(
    hold_ticks: Sequence[int],
    base_hz: int | Fraction = DEFAULT_BASE_HZ,
) -> list[int]:
    """Return GIF frame durations in milliseconds (exact 10 ms * centiseconds)."""
    return [10 * cs for cs in build_gif_delays_cs(hold_ticks, base_hz)]


def gif_cumulative_boundary_error_ms(
    hold_ticks: Sequence[int],
    base_hz: int | Fraction = DEFAULT_BASE_HZ,
) -> Fraction:
    """Exact maximum cumulative boundary error in milliseconds between GIF cs timing and exact ticks."""
    delays_ms = build_gif_delays_ms(hold_ticks, base_hz)
    hz = _parse_fraction(base_hz, "base_hz", allow_zero=False, allow_negative=False)
    holds = [int(h) for h in hold_ticks]
    cum_ticks = [0, *itertools.accumulate(holds)]
    cum_gif_ms = [0, *itertools.accumulate(delays_ms)]
    max_err = Fraction(0, 1)
    for tick, gif_ms in zip(cum_ticks, cum_gif_ms):
        exact_ms = Fraction(1000 * tick, 1) / hz
        err = abs(Fraction(gif_ms, 1) - exact_ms)
        if err > max_err:
            max_err = err
    return max_err


__all__ = [
    "CLOCK_SCHEMA_VERSION",
    "DEFAULT_BASE_HZ",
    "DEFAULT_TEMPORAL_RD_PARAMS",
    "DONE",
    "ExposureSheet",
    "MOVING",
    "PRE",
    "RELEASED",
    "RationalClock",
    "SUPPORTED_MOTIONS",
    "TOUCHED",
    "TemporalRDParams",
    "TemporalTimeline",
    "V2TemporalAdapter",
    "VALID_CONTACT_STATES",
    "VALID_ENDPOINT_POLICIES",
    "ConstrainedRDProblem",
    "audit_delivered_sheet",
    "build_gif_delays_cs",
    "build_gif_delays_ms",
    "build_interval_cost_matrix",
    "build_interval_distortion_tables",
    "build_pairwise_alpha_l1_matrix",
    "build_pairwise_distortion_matrices",
    "build_pairwise_rgb_l1_matrix",
    "build_rational_clock",
    "check_declarative_feasibility",
    "clock_sidecar_path",
    "direct_interval_distortion_oracle",
    "evaluate_delivered_frames_against_clip",
    "gif_cumulative_boundary_error_ms",
    "interval_overlap_weights",
    "interval_overlap_weights_exact",
    "load_clock_sidecar",
    "map_boundaries_to_ticks",
    "ms_to_max_ticks",
    "premultiply_rgba",
    "publish_clock_sidecar",
    "round_half_up_fraction",
    "serialize_clock_sidecar",
    "solve_cap_matched_rd",
    "solve_constrained_rd_dp",
    "solve_constrained_rd_exhaustive",
    "solve_dual_track_candidate",
    "solve_merged_fallback",
    "solve_unconstrained_rd",
    "solve_with_honest_fallback",
    "validate_exposure_sheet",
    "verify_constrained_rd_exactness",
]
