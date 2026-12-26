"""Deterministic movement metrics pipeline.

The pipeline is ordered exactly as the design describes: normalise and split,
gate bad fixes, sum geodesic distance, estimate moving time, smooth the display
series, count elevation with hysteresis, derive 1 km splits, classify the
activity, then apply the capture outcome rule. Raw samples are never mutated;
every number here is recomputable from the same input and the pinned constants
in :mod:`app.modules.movement.settings`.

Pure Python on purpose: the project has no numpy/scipy and does not need them
for a per-second track.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from geographiclib.geodesic import Geodesic

from app.modules.movement.settings import (
    AUTO_CANDIDATE_CONFIDENCE,
    AUTO_DISCARD_M,
    AUTO_DISCARD_S,
    AUTO_SUSTAINED_S,
    AUTO_SUSTAINED_SPEED_MPS,
    ELEVATION_HYSTERESIS_M,
    GAP_S,
    MAX_ACCURACY_M,
    MAX_IMPLIED_SPEED_MPS,
    MAX_JUMP_M,
    MAX_JUMP_WINDOW_S,
    MOVING_RESUME_MPS,
    MOVING_RESUME_S,
    MOVING_STOP_MPS,
    MOVING_STOP_S,
    PIPELINE_VERSION,
    RUN_CADENCE_SPM,
    RUN_SPEED_MPS,
    RUN_SUSTAIN_S,
    SMOOTH_WINDOW_S,
    SPLIT_DISTANCE_M,
    TAP_MIN_S,
)
from app.modules.movement.types import Derived, Event, Point, Split

_WGS84 = Geodesic.WGS84
_TAP_SOURCES = frozenset({"tap", "manual", "import"})
_KNOWN_SOURCES = frozenset({"auto", "tap", "manual", "import"})
#: Minimum splittable distance; avoids a zero-length trailing lap.
_MIN_LAP_M = 0.5


def _distance_m(first: Point, second: Point) -> float:
    """WGS-84 geodesic distance between two points, in metres."""
    return float(_WGS84.Inverse(first.lat, first.lon, second.lat, second.lon)["s12"])


def smooth_series(series: Sequence[tuple[int, float]]) -> list[tuple[int, float]]:
    """Smooth ``(t_ms, value)`` pairs with a 21 s centred triangular window.

    The input must be ordered by timestamp. Weights fall linearly from 11 at
    the centre to 1 at ten seconds away, matching the pinned 21 s window (21
    one-second samples). Edge samples are averaged over the available part of
    the window, so the returned list has the same length and the same
    timestamps as the input.
    """
    count = len(series)
    if count == 0:
        return []

    half_s = SMOOTH_WINDOW_S // 2
    half_ms = half_s * 1000
    centre_weight = half_s + 1
    left = 0
    right = -1
    smoothed: list[tuple[int, float]] = []

    for index, (t_ms, _value) in enumerate(series):
        while left < index and series[left][0] < t_ms - half_ms:
            left += 1
        right = max(right, index)
        while right + 1 < count and series[right + 1][0] <= t_ms + half_ms:
            right += 1

        weighted = 0.0
        weight = 0.0
        for position in range(left, right + 1):
            sample_t, sample_value = series[position]
            distance_s = abs(sample_t - t_ms) / 1000.0
            sample_weight = centre_weight - distance_s
            if sample_weight <= 0:
                continue
            weighted += sample_value * sample_weight
            weight += sample_weight
        smoothed.append((t_ms, weighted / weight if weight else 0.0))
    return smoothed


def _sort_points(points: Iterable[Point]) -> list[Point]:
    """Order samples by wall clock; stable for equal timestamps."""
    return sorted(points, key=lambda point: point.t_ms)


def _split_segments(
    points: Sequence[Point],
    generated_events: list[Event] | None,
) -> list[list[Point]]:
    """Split at wall gaps and backward monotonic clocks.

    Distance is never summed across the resulting segments. A backward
    ``elapsed_ns`` opens a new segment and is reported as a synthetic
    ``gps_gap``; wall-clock order is preserved throughout.
    """
    segments: list[list[Point]] = []
    current: list[Point] = []
    previous: Point | None = None

    for point in points:
        if previous is not None:
            wall_gap_ms = point.t_ms - previous.t_ms
            reboot = (
                previous.elapsed_ns is not None
                and point.elapsed_ns is not None
                and point.elapsed_ns < previous.elapsed_ns
            )
            if wall_gap_ms > GAP_S * 1000 or reboot:
                if current:
                    segments.append(current)
                current = []
                if generated_events is not None:
                    reason = "reboot" if reboot else "gap"
                    generated_events.append(
                        Event(
                            t_ms=point.t_ms,
                            kind="gps_gap",
                            payload={
                                "reason": reason,
                                "gap_s": round(max(wall_gap_ms, 0) / 1000.0, 3),
                            },
                        )
                    )
        current.append(point)
        previous = point

    if current:
        segments.append(current)
    return segments


def _gate_segments(segments: Sequence[Sequence[Point]]) -> list[list[Point]]:
    """Drop inaccurate, too-fast, and teleporting fixes from each segment.

    Gating is relative to the last accepted fix, so a single spike removes
    itself and the following normal sample is measured from the last good
    position rather than from the spike.
    """
    accepted_segments: list[list[Point]] = []
    for segment in segments:
        accepted: list[Point] = []
        previous: Point | None = None
        for point in segment:
            if point.accuracy_m is not None and point.accuracy_m > MAX_ACCURACY_M:
                continue
            if previous is not None:
                separation = _distance_m(previous, point)
                elapsed_s = (point.t_ms - previous.t_ms) / 1000.0
                if elapsed_s <= 0:
                    if separation > 0:
                        continue
                else:
                    if separation / elapsed_s > MAX_IMPLIED_SPEED_MPS:
                        continue
                    if (
                        separation > MAX_JUMP_M
                        and elapsed_s <= MAX_JUMP_WINDOW_S
                    ):
                        continue
            accepted.append(point)
            previous = point
        accepted_segments.append(accepted)
    return accepted_segments


def _segment_intervals(segment: Sequence[Point]) -> list[tuple[Point, Point, float, float]]:
    """Return ``(start, end, distance_m, speed_mps)`` for usable intervals."""
    intervals: list[tuple[Point, Point, float, float]] = []
    for first, second in itertools.pairwise(segment):
        elapsed_s = (second.t_ms - first.t_ms) / 1000.0
        if elapsed_s <= 0:
            continue
        distance = _distance_m(first, second)
        intervals.append((first, second, distance, distance / elapsed_s))
    return intervals


def _total_distance_m(accepted_segments: Sequence[Sequence[Point]]) -> float:
    """Sum geodesic legs inside each segment, never across a gap."""
    total = 0.0
    for segment in accepted_segments:
        for first, second in itertools.pairwise(segment):
            total += _distance_m(first, second)
    return total


def _speed_series(accepted_segments: Sequence[Sequence[Point]]) -> list[tuple[int, float]]:
    """One speed sample per accepted fix, using the adjacent interval."""
    series: list[tuple[int, float]] = []
    for segment in accepted_segments:
        for index, point in enumerate(segment):
            if len(segment) < 2:
                speed = 0.0
            elif index == 0:
                elapsed_s = (segment[1].t_ms - point.t_ms) / 1000.0
                speed = (
                    _distance_m(point, segment[1]) / elapsed_s
                    if elapsed_s > 0
                    else 0.0
                )
            else:
                elapsed_s = (point.t_ms - segment[index - 1].t_ms) / 1000.0
                speed = (
                    _distance_m(segment[index - 1], point) / elapsed_s
                    if elapsed_s > 0
                    else 0.0
                )
            series.append((point.t_ms, speed))
    return series


def _sustained_s(
    series: Sequence[tuple[int, float]],
    threshold_mps: float,
) -> float:
    """Longest continuous stretch at or above ``threshold_mps``, in seconds.

    Each accepted sample represents one second of capture, so a run of N
    consecutive samples above the threshold counts as N seconds. This keeps a
    literal 60-sample minute from being classified as 59 s of motion.
    """
    best = 0.0
    run_start: int | None = None
    for t_ms, value in series:
        if value >= threshold_mps:
            if run_start is None:
                run_start = t_ms
            best = max(best, (t_ms - run_start) / 1000.0 + 1.0)
        else:
            run_start = None
    return best


def _paused_ms(
    segments: Sequence[Sequence[Point]],
    events: Sequence[Event],
) -> float:
    """Paused wall time that intersects a real segment (gaps excluded)."""
    ordered = sorted(events, key=lambda event: event.t_ms)
    pauses: list[tuple[int, int]] = []
    open_pause: int | None = None
    for event in ordered:
        if event.kind == "pause" and open_pause is None:
            open_pause = event.t_ms
        elif event.kind == "resume" and open_pause is not None:
            pauses.append((open_pause, event.t_ms))
            open_pause = None
    if open_pause is not None and segments and segments[-1]:
        pauses.append((open_pause, segments[-1][-1].t_ms))

    total_ms = 0.0
    for segment in segments:
        if not segment:
            continue
        segment_start = segment[0].t_ms
        segment_end = segment[-1].t_ms
        for pause_start, pause_end in pauses:
            overlap_start = max(pause_start, segment_start)
            overlap_end = min(pause_end, segment_end)
            if overlap_end > overlap_start:
                total_ms += overlap_end - overlap_start
    return total_ms


def _moving_time_hysteresis(accepted_segments: Sequence[Sequence[Point]]) -> float:
    """Moving seconds from 0.5/1.0 m/s hysteresis, per segment."""
    total_s = 0.0
    stop_ms = MOVING_STOP_S * 1000
    resume_ms = MOVING_RESUME_S * 1000

    for segment in accepted_segments:
        if len(segment) < 2:
            continue
        moving = True
        moving_start: int | None = segment[0].t_ms
        slow_start: int | None = None
        fast_start: int | None = None

        for first, second, _distance, speed in _segment_intervals(segment):
            if moving:
                if speed < MOVING_STOP_MPS:
                    if slow_start is None:
                        slow_start = first.t_ms
                    if second.t_ms - slow_start >= stop_ms:
                        if moving_start is not None:
                            total_s += (slow_start - moving_start) / 1000.0
                        moving = False
                        moving_start = None
                        slow_start = None
                else:
                    slow_start = None
            else:
                if speed > MOVING_RESUME_MPS:
                    if fast_start is None:
                        fast_start = first.t_ms
                    if second.t_ms - fast_start >= resume_ms:
                        moving = True
                        moving_start = fast_start
                        fast_start = None
                else:
                    fast_start = None

        if moving and moving_start is not None:
            total_s += (segment[-1].t_ms - moving_start) / 1000.0
    return total_s


def _elevation_gain(
    accepted_segments: Sequence[Sequence[Point]],
) -> tuple[float, float]:
    """Ascent/descent from smoothed elevation with 10 m hysteresis."""
    series: list[tuple[int, float]] = []
    for segment in accepted_segments:
        for point in segment:
            if point.ele_m is not None:
                series.append((point.t_ms, float(point.ele_m)))
    if len(series) < 2:
        return 0.0, 0.0

    smoothed = smooth_series(series)
    reference = smoothed[0][1]
    ascent = 0.0
    descent = 0.0
    climbing = False
    descending = False

    for _t_ms, elevation in smoothed[1:]:
        if elevation - reference >= ELEVATION_HYSTERESIS_M:
            ascent += elevation - reference
            reference = elevation
            climbing = True
            descending = False
        elif reference - elevation >= ELEVATION_HYSTERESIS_M:
            descent += reference - elevation
            reference = elevation
            descending = True
            climbing = False

    last_elevation = smoothed[-1][1]
    residual = last_elevation - reference
    if climbing and residual > 0:
        ascent += residual
    elif descending and residual < 0:
        descent += -residual
    return ascent, descent


def _splits(accepted_segments: Sequence[Sequence[Point]]) -> list[Split]:
    """Derive 1 km laps with linear time interpolation; keep the final part."""
    first_point = next(
        (segment[0] for segment in accepted_segments if segment), None
    )
    if first_point is None:
        return []

    laps: list[Split] = []
    split_start_ms = float(first_point.t_ms)
    split_start_distance = 0.0
    next_boundary = SPLIT_DISTANCE_M
    cumulative = 0.0
    last_t_ms = first_point.t_ms

    for segment in accepted_segments:
        for first, second in itertools.pairwise(segment):
            distance = _distance_m(first, second)
            if distance <= 0:
                last_t_ms = second.t_ms
                continue
            t_cursor = float(first.t_ms)
            remaining = distance
            while cumulative + remaining >= next_boundary:
                fraction = (next_boundary - cumulative) / remaining
                boundary_ms = t_cursor + (second.t_ms - t_cursor) * fraction
                laps.append(
                    Split(
                        idx=len(laps),
                        start_ms=round(split_start_ms),
                        end_ms=round(boundary_ms),
                        distance_m=next_boundary - split_start_distance,
                        duration_s=round((boundary_ms - split_start_ms) / 1000.0),
                    )
                )
                consumed = next_boundary - cumulative
                remaining -= consumed
                cumulative = next_boundary
                t_cursor = boundary_ms
                split_start_ms = boundary_ms
                split_start_distance = next_boundary
                next_boundary += SPLIT_DISTANCE_M
            cumulative += remaining
            last_t_ms = second.t_ms

    final_distance = max(0.0, cumulative - split_start_distance)
    if final_distance >= _MIN_LAP_M:
        laps.append(
            Split(
                idx=len(laps),
                start_ms=round(split_start_ms),
                end_ms=int(last_t_ms),
                distance_m=final_distance,
                duration_s=round((last_t_ms - split_start_ms) / 1000.0),
            )
        )
    return laps


def _classify(
    accepted_segments: Sequence[Sequence[Point]],
    smoothed_speed: Sequence[tuple[int, float]],
) -> tuple[str, float | None]:
    """Return ``(kind, average_cadence)`` from speed and cadence evidence."""
    cadences = [
        float(point.cadence_spm)
        for segment in accepted_segments
        for point in segment
        if point.cadence_spm is not None
    ]
    average_cadence = sum(cadences) / len(cadences) if cadences else None

    sustained = _sustained_s(smoothed_speed, RUN_SPEED_MPS)
    if sustained >= RUN_SUSTAIN_S:
        return "run", average_cadence
    if average_cadence is not None and average_cadence > RUN_CADENCE_SPM:
        return "run", average_cadence
    return "walk", average_cadence


def _time_weighted_hr(
    accepted_segments: Sequence[Sequence[Point]],
) -> tuple[int | None, int | None]:
    """Average HR weighted by each fix's share of time, plus the max."""
    weighted = 0.0
    weight = 0.0
    maximum: int | None = None
    for segment in accepted_segments:
        for index, point in enumerate(segment):
            if point.hr is None:
                continue
            maximum = point.hr if maximum is None else max(maximum, point.hr)
            seconds = 0.0
            if index > 0:
                seconds += (point.t_ms - segment[index - 1].t_ms) / 2000.0
            if index + 1 < len(segment):
                seconds += (segment[index + 1].t_ms - point.t_ms) / 2000.0
            if seconds <= 0:
                seconds = 1.0
            weighted += point.hr * seconds
            weight += seconds
    if maximum is None or weight <= 0:
        return None, None
    return round(weighted / weight), maximum


def _outcome(
    source: str,
    *,
    duration_s: int,
    distance_m: float,
    confidence: float,
    sustained_s: float,
) -> str:
    """Apply the capture outcome rule; ``discard`` is transient."""
    if source in _TAP_SOURCES:
        return "recorded" if duration_s >= TAP_MIN_S else "discard"
    if duration_s < AUTO_DISCARD_S and distance_m < AUTO_DISCARD_M:
        return "discard"
    if confidence < AUTO_CANDIDATE_CONFIDENCE:
        return "candidate"
    if sustained_s < AUTO_SUSTAINED_S:
        return "candidate"
    return "recorded"


def compute(
    points: list[Point],
    events: list[Event],
    *,
    source: str = "auto",
    generated_events: list[Event] | None = None,
) -> Derived:
    """Run the ordered metrics pipeline over one session's raw samples.

    Args:
        points: Raw samples in any order; wall-clock order is restored.
        events: Start/pause/resume/gap events. Explicit pause/resume wins over
            the motion estimate.
        source: Capture provenance (``auto``, ``tap``, ``manual``, ``import``).
            ``tap``/``manual``/``import`` follow the explicit-intent rule.
        generated_events: Optional collector for synthetic ``gps_gap`` events
            discovered from wall gaps or a backward monotonic clock. Raw events
            are never modified.

    Returns:
        The derived session numbers. ``status`` may be the transient
        ``"discard"``; callers must delete rather than persist that value.

    Raises:
        ValueError: if ``source`` is not a known capture source.
    """
    if source not in _KNOWN_SOURCES:
        raise ValueError(f"unknown movement source: {source}")

    event_list = list(events)
    ordered = _sort_points(points)
    if not ordered:
        status = _outcome(
            source,
            duration_s=0,
            distance_m=0.0,
            confidence=0.0,
            sustained_s=0.0,
        )
        return Derived(
            kind="walk",
            status=status,
            confidence=0.0,
            pipeline_ver=PIPELINE_VERSION,
        )

    duration_s = round((ordered[-1].t_ms - ordered[0].t_ms) / 1000.0)
    segments = _split_segments(ordered, generated_events)
    accepted_segments = _gate_segments(segments)
    accepted_count = sum(len(segment) for segment in accepted_segments)
    confidence = accepted_count / len(ordered)

    distance_m = _total_distance_m(accepted_segments)
    speed_series = _speed_series(accepted_segments)
    smoothed_speed = smooth_series(speed_series)

    has_explicit_pause = any(
        event.kind in {"pause", "resume"} for event in event_list
    )
    if has_explicit_pause:
        # Elapsed time minus time outside segments (gaps/reboots) minus pauses
        # that fall inside a segment. Explicit events must not turn a GPS gap
        # into moving time.
        covered_ms = sum(
            segment[-1].t_ms - segment[0].t_ms
            for segment in segments
            if len(segment) >= 2
        )
        moving_s = round(
            (covered_ms - _paused_ms(segments, event_list)) / 1000.0
        )
    else:
        moving_s = round(_moving_time_hysteresis(accepted_segments))
    moving_s = max(0, min(duration_s, moving_s))

    ascent_m, descent_m = _elevation_gain(accepted_segments)
    kind, cadence_spm = _classify(accepted_segments, smoothed_speed)
    sustained_s = _sustained_s(smoothed_speed, AUTO_SUSTAINED_SPEED_MPS)
    status = _outcome(
        source,
        duration_s=duration_s,
        distance_m=distance_m,
        confidence=confidence,
        sustained_s=sustained_s,
    )
    avg_hr, max_hr = _time_weighted_hr(accepted_segments)
    laps = _splits(accepted_segments)

    avg_speed = distance_m / moving_s if moving_s > 0 else None
    avg_pace = moving_s / (distance_m / 1000.0) if distance_m > 0 else None

    return Derived(
        duration_s=duration_s,
        moving_s=moving_s,
        distance_m=distance_m,
        ascent_m=ascent_m,
        descent_m=descent_m,
        avg_speed_mps=avg_speed,
        avg_pace_s_km=avg_pace,
        steps=None,
        cadence_spm=cadence_spm,
        avg_hr=avg_hr,
        max_hr=max_hr,
        point_count=len(ordered),
        confidence=confidence,
        pipeline_ver=PIPELINE_VERSION,
        kind=kind,
        status=status,
        laps=laps,
    )


@dataclass(frozen=True)
class MovementPipeline:
    """Object wrapper around :func:`compute` for API-layer injection."""

    def compute(
        self,
        points: list[Point],
        events: list[Event],
        *,
        source: str = "auto",
        generated_events: list[Event] | None = None,
    ) -> Derived:
        """Delegate to the module-level pipeline."""
        return compute(
            points,
            events,
            source=source,
            generated_events=generated_events,
        )


__all__ = [
    "MovementPipeline",
    "compute",
    "smooth_series",
]
