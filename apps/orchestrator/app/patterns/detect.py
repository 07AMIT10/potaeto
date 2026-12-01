"""Episode detection over the telemetry and host rollups.

Detection is a robust change-point scan, not a classifier. For every signal
spec it takes the last 30 minutes (excluding the most recent 5) before each
candidate minute, measures the median and the median absolute deviation
(MAD), and calls a step when the value moves past ``max(delta, 3 * MAD)``
for three consecutive minutes. Once a step starts, the onset baseline is
pinned and the run continues under hysteresis: it ends after five consecutive
minutes back within 50% of the spec delta. A run shorter than the spec's
minimum duration is dropped.

Missing minutes are never zero-filled. Absence of a rollup bucket is absence
of evidence, so it ends a run, counts towards the gap count, and lowers
episode quality. That is what keeps a sensor outage from becoming a light
step or a loud room.

Runs of different signals that overlap, or sit within 15 minutes of each
other, are merged into one multi-signal episode. The primary (highest-scoring)
run supplies the episode ``kind``; each signal keeps its own before/during
delta and its own start/end.

Everything here is pure read-only analysis; persistence lives in
``app.db.repositories.patterns`` and orchestration in
``app.patterns.service``.
"""

from __future__ import annotations

import sqlite3
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

#: Rollup tier width and the detection grid.
MINUTE_MS = 60_000

#: Baseline window before a candidate minute, and the tail left out of it so
#: the recent transition does not contaminate its own baseline.
BASELINE_MINUTES = 30
BASELINE_EXCLUDE_MINUTES = 5

#: A baseline built from fewer minutes than this is not trusted; detection
#: waits until the window refills. Five is the smallest sample for a median
#: to carry any robust meaning.
MIN_BASELINE_SAMPLES = 5

#: Consecutive beyond-threshold minutes required before a step counts.
MIN_TRIGGER_MINUTES = 3

#: MAD multiplier that adapts the threshold to a noisy baseline.
MAD_SCALE = 3.0

#: Hysteresis: a run ends after this many consecutive minutes back within
#: half the spec delta.
RETURN_FRACTION = 0.5
RETURN_MINUTES = 5

#: Runs closer than this merge into one episode.
MERGE_GAP_MS = 15 * MINUTE_MS

#: Quality penalties. Coverage is already multiplicative, so these only
#: discount the cases coverage alone misses.
GAP_PENALTY_ADJACENT = 0.6
GAP_PENALTY_INSIDE = 0.5
STUCK_PENALTY = 0.5

#: Metric -> rollup column and episode kind, per scope. Only metrics with a
#: catalogue kind are listed; an unknown metric is a programming error.
_ROOM_METRICS: dict[str, tuple[str, str]] = {
    "light": ("light_avg", "light_step"),
    "sound": ("sound_avg", "sound_episode"),
    "temp": ("temp_avg", "comfort_step"),
    "hum": ("hum_avg", "comfort_step"),
    "press": ("press_avg", "pressure_change"),
}

_HOST_METRICS: dict[str, tuple[str, str]] = {
    "cpu": ("cpu_pct", "load_window"),
    "cpu_temp": ("cpu_temp_c", "thermal_peak"),
    "wifi": ("wifi_rssi_dbm", "wifi_drop"),
}


@dataclass(frozen=True)
class SignalSpec:
    """One change-point rule: which metric, which way, how far, how long."""

    metric: str
    direction: str
    delta: float
    min_duration_s: int

    def __post_init__(self) -> None:
        if self.direction not in ("up", "down"):
            raise ValueError(
                f"direction must be 'up' or 'down', got {self.direction!r}"
            )
        if self.delta <= 0:
            raise ValueError(f"delta must be positive, got {self.delta!r}")
        if self.min_duration_s <= 0:
            raise ValueError(
                f"min_duration_s must be positive, got {self.min_duration_s!r}"
            )


@dataclass(frozen=True)
class EpisodeDraft:
    """A detected occurrence, ready to be upserted as an ``episodes`` row."""

    scope: str
    kind: str
    start_ms: int
    end_ms: int
    signals: dict[str, dict[str, float]]
    evidence: dict[str, Any]
    score: float
    quality: float
    dedupe_key: str


#: Starting room thresholds from the design (validated against 28 days).
DEFAULT_ROOM_SPECS: tuple[SignalSpec, ...] = (
    SignalSpec("light", "up", 20, 180),
    SignalSpec("light", "down", 20, 180),
    SignalSpec("sound", "up", 4, 300),
    SignalSpec("temp", "up", 0.5, 600),
    SignalSpec("temp", "down", 0.5, 600),
    SignalSpec("hum", "up", 3, 600),
    SignalSpec("hum", "down", 3, 600),
    SignalSpec("press", "up", 1, 1800),
    SignalSpec("press", "down", 1, 1800),
)

#: Starting host thresholds; sampled once a minute already.
DEFAULT_HOST_SPECS: tuple[SignalSpec, ...] = (
    SignalSpec("cpu", "up", 30, 300),
    SignalSpec("cpu_temp", "up", 8, 300),
    SignalSpec("wifi", "down", 10, 300),
)


@dataclass(frozen=True)
class _Run:
    """One signal's uninterrupted excursion above its onset baseline."""

    metric: str
    direction: str
    kind: str
    start_ms: int
    end_ms: int
    baseline: float
    mad: float
    during: float
    delta: float
    score: float


def _median(values: list[float]) -> float:
    return float(statistics.median(values))


def _baseline(
    index: dict[int, float], at_ms: int
) -> tuple[float, float] | None:
    """Return ``(median, mad)`` for the 30 minutes ending 5 minutes ago.

    Missing minutes are skipped, not zero-filled. ``None`` means too few
    samples to trust the baseline.
    """
    low = at_ms - BASELINE_MINUTES * MINUTE_MS
    high = at_ms - BASELINE_EXCLUDE_MINUTES * MINUTE_MS
    values = [
        index[minute]
        for minute in range(low, high, MINUTE_MS)
        if minute in index
    ]
    if len(values) < MIN_BASELINE_SAMPLES:
        return None
    median = _median(values)
    mad = _median([abs(value - median) for value in values])
    return median, mad


def _is_beyond(
    value: float, baseline: float, mad: float, spec: SignalSpec
) -> bool:
    """True when ``value`` clears the adaptive onset threshold."""
    threshold = max(spec.delta, MAD_SCALE * mad)
    if spec.direction == "up":
        return value - baseline > threshold
    return baseline - value > threshold


def _still_beyond(
    value: float, baseline: float, spec: SignalSpec
) -> bool:
    """Hysteresis test: stay inside 50% of the spec delta."""
    margin = RETURN_FRACTION * spec.delta
    if spec.direction == "up":
        return value - baseline > margin
    return baseline - value > margin


def _find_onset(
    points: list[tuple[int, float]],
    index: dict[int, float],
    spec: SignalSpec,
    start_index: int,
) -> int | None:
    """Return the index of the first minute of a 3-minute qualifying run."""
    streak_start: int | None = None
    streak_length = 0
    previous_ms: int | None = None
    for position in range(start_index, len(points)):
        ms, value = points[position]
        if previous_ms is None or ms - previous_ms != MINUTE_MS:
            streak_start = None
            streak_length = 0
        previous_ms = ms

        baseline = _baseline(index, ms)
        qualifies = baseline is not None and _is_beyond(
            value, baseline[0], baseline[1], spec
        )
        if not qualifies:
            streak_start = None
            streak_length = 0
            continue
        if streak_start is None:
            streak_start = position
        streak_length += 1
        if streak_length >= MIN_TRIGGER_MINUTES:
            return streak_start
    return None


def _extend_run(
    index: dict[int, float],
    spec: SignalSpec,
    *,
    onset_ms: int,
    onset_value: float,
    baseline: float,
    until_ms: int,
) -> tuple[int, float]:
    """Walk forward under hysteresis; return ``(end_ms, during_median)``."""
    last_beyond = onset_ms
    returning = 0
    during: list[float] = [onset_value]
    end_ms = onset_ms + MINUTE_MS

    ms = onset_ms
    while True:
        ms += MINUTE_MS
        if ms >= until_ms:
            end_ms = min(last_beyond + MINUTE_MS, until_ms)
            break
        value = index.get(ms)
        if value is None:
            # A missing bucket is a gap, not a zero: the run stops here.
            end_ms = last_beyond + MINUTE_MS
            break
        if _still_beyond(value, baseline, spec):
            last_beyond = ms
            returning = 0
            during.append(value)
        else:
            returning += 1
            if returning >= RETURN_MINUTES:
                end_ms = last_beyond + MINUTE_MS
                break

    # The onset minute necessarily belongs to the run; keep it even if the
    # loop stopped immediately at a gap.
    end_ms = max(end_ms, onset_ms + MINUTE_MS)
    return end_ms, _median(during)


def _detect_runs(
    series: dict[str, list[tuple[int, float]]],
    spec: SignalSpec,
    kind: str,
    *,
    until_ms: int,
) -> list[_Run]:
    """Scan one metric for every qualifying step inside the window."""
    points = series.get(spec.metric)
    if not points:
        return []
    index = dict(points)
    runs: list[_Run] = []

    position = 0
    while position < len(points):
        onset_position = _find_onset(points, index, spec, position)
        if onset_position is None:
            break
        onset_ms = points[onset_position][0]
        onset_value = points[onset_position][1]
        baseline = _baseline(index, onset_ms)
        # ``_find_onset`` only returns minutes whose baseline was trusted.
        assert baseline is not None
        median, mad = baseline

        end_ms, during = _extend_run(
            index,
            spec,
            onset_ms=onset_ms,
            onset_value=onset_value,
            baseline=median,
            until_ms=until_ms,
        )
        duration_ms = end_ms - onset_ms
        if duration_ms >= spec.min_duration_s * 1000:
            delta = during - median
            denominator = max(spec.delta, mad)
            runs.append(
                _Run(
                    metric=spec.metric,
                    direction=spec.direction,
                    kind=kind,
                    start_ms=onset_ms,
                    end_ms=end_ms,
                    baseline=median,
                    mad=mad,
                    during=during,
                    delta=delta,
                    score=min(1.0, max(0.0, abs(delta) / denominator)),
                )
            )

        # Continue after this run so a later step is not swallowed.
        position = onset_position
        while position < len(points) and points[position][0] < end_ms:
            position += 1

    return runs


def _merge_runs(runs: list[_Run]) -> list[list[_Run]]:
    """Group runs that overlap or sit within 15 minutes of each other."""
    groups: list[list[_Run]] = []
    group_end_ms: int | None = None
    for run in sorted(runs, key=lambda item: (item.start_ms, item.end_ms)):
        if groups and group_end_ms is not None and (
            run.start_ms <= group_end_ms + MERGE_GAP_MS
        ):
            groups[-1].append(run)
            group_end_ms = max(group_end_ms, run.end_ms)
        else:
            groups.append([run])
            group_end_ms = run.end_ms
    return groups


def _quality(
    index: dict[int, float],
    *,
    start_ms: int,
    end_ms: int,
    since_ms: int,
) -> tuple[float, int, bool, bool, bool]:
    """Return ``(coverage, gap_count, adjacent, inside, stuck)``.

    Coverage counts minutes with a real value over the baseline-plus-episode
    window (clamped to the requested range). A missing minute is a gap.
    """
    window_start = max(since_ms, start_ms - BASELINE_MINUTES * MINUTE_MS)
    # Align to the UTC minute grid the rollups use, so a caller's arbitrary
    # ``since_ms`` cannot shift every lookup by a partial minute.
    window_start = (window_start // MINUTE_MS) * MINUTE_MS
    window_end = max(end_ms, window_start + MINUTE_MS)

    missing: list[int] = []
    present = 0
    expected = 0
    for minute in range(window_start, window_end, MINUTE_MS):
        expected += 1
        if index.get(minute) is None:
            missing.append(minute)
        else:
            present += 1

    coverage = 1.0 if expected == 0 else min(1.0, present / expected)

    inside = any(start_ms <= minute < end_ms for minute in missing)
    adjacent_window_start = start_ms - MERGE_GAP_MS
    adjacent_window_end = end_ms + MERGE_GAP_MS
    adjacent = any(
        adjacent_window_start <= minute < start_ms
        or end_ms <= minute < adjacent_window_end
        for minute in missing
    )

    gap_count = 0
    previous_missing = False
    for minute in range(window_start, window_end, MINUTE_MS):
        is_missing = index.get(minute) is None
        if is_missing and not previous_missing:
            gap_count += 1
        previous_missing = is_missing

    values = [
        index[minute]
        for minute in range(window_start, window_end, MINUTE_MS)
        if minute in index
    ]
    stuck = len(values) >= 2 and min(values) == max(values)
    return coverage, gap_count, adjacent, inside, stuck


def _build_episode(
    group: list[_Run],
    series: dict[str, list[tuple[int, float]]],
    *,
    scope: str,
    since_ms: int,
) -> EpisodeDraft:
    """Collapse one group of runs into a single episode draft."""
    primary = max(
        group,
        key=lambda run: (run.score, abs(run.delta), -run.start_ms),
    )
    start_ms = min(run.start_ms for run in group)
    end_ms = max(run.end_ms for run in group)

    # One entry per metric: the strongest run wins when both directions of
    # the same metric landed in the group.
    signals: dict[str, dict[str, float]] = {}
    baselines: dict[str, float] = {}
    mads: dict[str, float] = {}
    for run in sorted(
        group, key=lambda item: (-item.score, -abs(item.delta), item.start_ms)
    ):
        if run.metric in signals:
            continue
        signals[run.metric] = {
            "before": run.baseline,
            "during": run.during,
            "delta": run.delta,
            "start_ms": float(run.start_ms),
            "end_ms": float(run.end_ms),
        }
        baselines[run.metric] = run.baseline
        mads[run.metric] = run.mad

    index = dict(series.get(primary.metric, []))
    coverage, gap_count, adjacent, inside, stuck = _quality(
        index,
        start_ms=start_ms,
        end_ms=end_ms,
        since_ms=since_ms,
    )

    gap_penalty = 1.0
    if inside:
        gap_penalty = GAP_PENALTY_INSIDE
    elif adjacent:
        gap_penalty = GAP_PENALTY_ADJACENT
    stuck_penalty = STUCK_PENALTY if stuck else 1.0
    quality = min(1.0, max(0.0, coverage * gap_penalty * stuck_penalty))

    evidence: dict[str, Any] = {
        "baseline": baselines,
        "mad": mads,
        "coverage": coverage,
        "gap_count": gap_count,
        "adjacent_gap": adjacent,
        "inside_gap": inside,
        "stuck": stuck,
        "primary_metric": primary.metric,
    }

    return EpisodeDraft(
        scope=scope,
        kind=primary.kind,
        start_ms=start_ms,
        end_ms=end_ms,
        signals=signals,
        evidence=evidence,
        score=primary.score,
        quality=quality,
        dedupe_key=f"{scope}:{primary.kind}:{start_ms}:{end_ms}",
    )


def _read_room_series(
    conn: sqlite3.Connection, *, since_ms: int, until_ms: int
) -> dict[str, list[tuple[int, float]]]:
    """Read ``telemetry_1m`` averages, skipping null metrics per bucket."""
    columns = [column for column, _kind in _ROOM_METRICS.values()]
    metric_names = list(_ROOM_METRICS)
    rows = conn.execute(
        f"SELECT bucket_ms, {', '.join(columns)} FROM telemetry_1m"
        " WHERE bucket_ms >= ? AND bucket_ms < ?"
        " ORDER BY bucket_ms",
        (since_ms, until_ms),
    ).fetchall()

    series: dict[str, list[tuple[int, float]]] = {
        metric: [] for metric in metric_names
    }
    for row in rows:
        bucket_ms = int(row[0])
        for offset, metric in enumerate(metric_names, start=1):
            value = row[offset]
            if value is not None:
                series[metric].append((bucket_ms, float(value)))
    return series


def _read_host_series(
    conn: sqlite3.Connection, *, since_ms: int, until_ms: int
) -> dict[str, list[tuple[int, float]]]:
    """Aggregate raw host samples into 1-minute buckets per metric."""
    metric_names = list(_HOST_METRICS)
    selected = ", ".join(
        f"AVG({column})" for column, _kind in _HOST_METRICS.values()
    )
    rows = conn.execute(
        f"""
        SELECT (ts_ms / ?) * ? AS bucket_ms, {selected}
          FROM host_samples
         WHERE ts_ms >= ? AND ts_ms < ?
         GROUP BY (ts_ms / ?)
         ORDER BY bucket_ms
        """,
        (
            MINUTE_MS,
            MINUTE_MS,
            since_ms,
            until_ms,
            MINUTE_MS,
        ),
    ).fetchall()

    series: dict[str, list[tuple[int, float]]] = {
        metric: [] for metric in metric_names
    }
    for row in rows:
        bucket_ms = int(row[0])
        for offset, metric in enumerate(metric_names, start=1):
            value = row[offset]
            if value is not None:
                series[metric].append((bucket_ms, float(value)))
    return series


def _metric_kinds(scope: str) -> dict[str, tuple[str, str]]:
    if scope == "room":
        return _ROOM_METRICS
    if scope == "system":
        return _HOST_METRICS
    raise ValueError(f"unknown scope {scope!r}; expected 'room' or 'system'")


def detect_episodes(
    conn: sqlite3.Connection,
    *,
    since_ms: int,
    until_ms: int,
    specs: Sequence[SignalSpec] | None = None,
    scope: str = "room",
) -> list[EpisodeDraft]:
    """Detect episodes in ``[since_ms, until_ms)`` from rollups.

    ``scope="room"`` reads ``telemetry_1m``; ``scope="system"`` reads
    ``host_samples`` aggregated to 1-minute buckets. Both connections are
    expected to be read-only; nothing here writes.

    Raises:
        ValueError: if ``scope`` is unknown or a spec names a metric that
            does not belong to the scope.
    """
    if until_ms <= since_ms:
        return []

    metrics = _metric_kinds(scope)
    selected_specs = (
        specs
        if specs is not None
        else (DEFAULT_ROOM_SPECS if scope == "room" else DEFAULT_HOST_SPECS)
    )
    for spec in selected_specs:
        if spec.metric not in metrics:
            raise ValueError(
                f"metric {spec.metric!r} has no {scope} signal definition"
            )

    if scope == "room":
        series = _read_room_series(conn, since_ms=since_ms, until_ms=until_ms)
    else:
        series = _read_host_series(conn, since_ms=since_ms, until_ms=until_ms)

    runs: list[_Run] = []
    for spec in selected_specs:
        _column, kind = metrics[spec.metric]
        runs.extend(_detect_runs(series, spec, kind, until_ms=until_ms))

    episodes = [
        _build_episode(group, series, scope=scope, since_ms=since_ms)
        for group in _merge_runs(runs)
    ]
    return sorted(episodes, key=lambda episode: episode.start_ms)


def detect_host_episodes(
    conn: sqlite3.Connection, *, since_ms: int, until_ms: int
) -> list[EpisodeDraft]:
    """Detect host episodes (load, thermal, wifi) from ``host_samples``."""
    return detect_episodes(
        conn,
        since_ms=since_ms,
        until_ms=until_ms,
        specs=DEFAULT_HOST_SPECS,
        scope="system",
    )


__all__ = [
    "DEFAULT_HOST_SPECS",
    "DEFAULT_ROOM_SPECS",
    "EpisodeDraft",
    "SignalSpec",
    "detect_episodes",
    "detect_host_episodes",
]
