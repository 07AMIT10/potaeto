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
of evidence: it discounts coverage and quality and, when the value resumes
still beyond the pre-gap baseline within 15 minutes, the same run continues
across the gap instead of starting a second episode. A sensor outage therefore
cannot turn into a clean light step or a clean loud room.

Coverage is density-weighted: every bucket contributes at most ``1`` and only
``n / median(n)`` of it when the rollup holds fewer frames than usual, so a
one-frame minute does not score like a full one. Each signal in a merged
episode carries its own coverage, density, and gap count, and the episode
quality is the worst of them. A perfectly flat run cannot be told apart from a
sensor pinned at one value, so it gets a confidence discount (but not a
disqualification: a real light step is flat too).

Runs of different signals that overlap, or sit within 15 minutes of each
other, merge into one multi-signal episode. Same-metric runs merge only when
they share a direction: an up step and a down step on the same sensor are
different behaviours, and chaining them would let one open run swallow every
following day. A run is also capped at the spec's ``max_duration_s`` (eight
hours for light, two for sound, four for climate, two for host) so a plateau
that never returns toward baseline cannot span days. The primary
(highest-scoring) run supplies the episode ``kind``; each signal keeps its own
before/during delta and its own start/end.

An episode is ``ended`` only when its *primary* run returned toward baseline
before ``until_ms``. A secondary signal that starts near the primary's end and
holds overnight (a temperature step behind lights-off, say) is capped and
recorded with its own coverage, but it cannot mark the lights episode open: the
episode's completion is defined by the run whose kind it carries. A primary
run still open at the end of the read, cut off by a data gap, or truncated at
the duration cap is ``ended=False`` so callers can distinguish a completed
routine from one still in progress. The dedupe key is ``scope:kind:start_ms``
with no end, so a growing open episode refreshes the same row instead of
forking a new one every scan.

The read starts :data:`LEAD_IN_MINUTES` before ``since_ms`` so a step that
starts just after the requested boundary still has a baseline. Detected
episodes are returned when they overlap ``[since_ms, until_ms)``, including one
already in progress at ``since_ms``.

Everything here is pure read-only analysis; persistence lives in
``app.modules.patterns.repo`` and orchestration in
``app.modules.patterns.service``.
"""

from __future__ import annotations

import sqlite3
import statistics
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

#: Rollup tier width and the detection grid.
MINUTE_MS = 60_000

#: Baseline window before a candidate minute, and the tail left out of it so
#: the recent transition does not contaminate its own baseline.
BASELINE_MINUTES = 30
BASELINE_EXCLUDE_MINUTES = 5

#: How far before ``since_ms`` the series is read: a full baseline plus the
#: excluded tail, so an onset just after the boundary is still detectable.
LEAD_IN_MINUTES = BASELINE_MINUTES + BASELINE_EXCLUDE_MINUTES
LEAD_IN_MS = LEAD_IN_MINUTES * MINUTE_MS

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

#: Runs closer than this merge into one episode, and a run may continue across
#: a data gap up to this long when the value resumes beyond the baseline.
MERGE_GAP_MS = 15 * MINUTE_MS
MAX_RUN_GAP_MS = MERGE_GAP_MS

#: A step that never returns toward baseline is closed at this cap. Light gets
#: the widest room budget because a genuine evening session can run six hours
#: (17:00-23:00); a sound episode is a much shorter event; climate drifts are
#: bounded between sessions. Host load and thermal peaks are shorter still.
MAX_ROOM_LIGHT_RUN_S = 8 * 3600
MAX_ROOM_SOUND_RUN_S = 2 * 3600
MAX_ROOM_CLIMATE_RUN_S = 4 * 3600
MAX_HOST_RUN_S = 2 * 3600

#: Quality penalties. Coverage is already multiplicative, so these only
#: discount the cases coverage alone misses. The stuck discount is mild
#: because every genuine light step is a flat plateau too; the brief keeps a
#: clean step above the 0.8 notification gate, so the discount must as well.
GAP_PENALTY_ADJACENT = 0.6
GAP_PENALTY_INSIDE = 0.5
STUCK_PENALTY = 0.85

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
    max_duration_s: int = MAX_ROOM_LIGHT_RUN_S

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
        if self.max_duration_s <= 0:
            raise ValueError(
                f"max_duration_s must be positive, got {self.max_duration_s!r}"
            )
        if self.max_duration_s < self.min_duration_s:
            raise ValueError(
                "max_duration_s must not be shorter than min_duration_s, got"
                f" {self.max_duration_s!r} < {self.min_duration_s!r}"
            )


@dataclass(frozen=True)
class EpisodeDraft:
    """A detected occurrence, ready to be upserted as an ``episodes`` row.

    ``signals`` is keyed by metric and holds JSON numbers: ``before``,
    ``during``, ``delta``, ``start_ms``/``end_ms`` (ints) plus this signal's
    ``coverage``, ``density``, and ``gap_count`` (missing minutes).

    ``ended`` is true only when the primary run returned toward its baseline
    inside the read; an open, gap-terminated, or duration-capped primary run is
    false. Secondary signals never gate it. ``truncated`` marks the primary run
    closed by the duration cap rather than a return.
    """

    scope: str
    kind: str
    start_ms: int
    end_ms: int
    signals: dict[str, dict[str, float | int]]
    evidence: dict[str, Any]
    score: float
    quality: float
    dedupe_key: str
    ended: bool = False
    truncated: bool = False


#: Starting room thresholds from the design (validated against 28 days).
#: Light is deliberately up-only. The lights-off return is the end of the
#: evening up episode, not a separate multi-hour down episode; on continuous
#: data a down run stays "beyond" the pinned high baseline until the next
#: evening's lights-on, which used to chain a whole fortnight into one episode.
DEFAULT_ROOM_SPECS: tuple[SignalSpec, ...] = (
    SignalSpec("light", "up", 20, 180, MAX_ROOM_LIGHT_RUN_S),
    SignalSpec("sound", "up", 4, 300, MAX_ROOM_SOUND_RUN_S),
    SignalSpec("temp", "up", 0.5, 600, MAX_ROOM_CLIMATE_RUN_S),
    SignalSpec("temp", "down", 0.5, 600, MAX_ROOM_CLIMATE_RUN_S),
    SignalSpec("hum", "up", 3, 600, MAX_ROOM_CLIMATE_RUN_S),
    SignalSpec("hum", "down", 3, 600, MAX_ROOM_CLIMATE_RUN_S),
    SignalSpec("press", "up", 1, 1800, MAX_ROOM_CLIMATE_RUN_S),
    SignalSpec("press", "down", 1, 1800, MAX_ROOM_CLIMATE_RUN_S),
)

#: Starting host thresholds; sampled once a minute already.
DEFAULT_HOST_SPECS: tuple[SignalSpec, ...] = (
    SignalSpec("cpu", "up", 30, 300, MAX_HOST_RUN_S),
    SignalSpec("cpu_temp", "up", 8, 300, MAX_HOST_RUN_S),
    SignalSpec("wifi", "down", 10, 300, MAX_HOST_RUN_S),
)


@dataclass(frozen=True)
class _MetricSeries:
    """One metric's values and per-bucket sample density."""

    points: list[tuple[int, float]]
    density: dict[int, float]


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
    during_values: tuple[float, ...]
    delta: float
    score: float
    ended: bool
    truncated: bool


@dataclass(frozen=True)
class _SignalStats:
    """Per-signal quality inputs, all measured on the same episode span."""

    coverage: float
    density: float
    gap_count: int
    adjacent: bool
    inside: bool
    stuck: bool
    quality: float


def _median(values: Sequence[float]) -> float:
    return float(statistics.median(values))


def _floor_minute(value: int) -> int:
    return (value // MINUTE_MS) * MINUTE_MS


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


def _still_beyond(value: float, baseline: float, spec: SignalSpec) -> bool:
    """Hysteresis test: stay inside 50% of the spec delta."""
    margin = RETURN_FRACTION * spec.delta
    if spec.direction == "up":
        return value - baseline > margin
    return baseline - value > margin


def _find_onset(
    points: Sequence[tuple[int, float]],
    index: dict[int, float],
    spec: SignalSpec,
    start_index: int,
) -> int | None:
    """Return the index of the first minute of a qualifying run."""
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
        if streak_length >= MIN_TRIGGER_MINUTES and streak_start is not None:
            return streak_start
    return None


def _find_resume(
    index: dict[int, float], from_ms: int, until_ms: int
) -> int | None:
    """Return the first present bucket after ``from_ms`` inside the gap cap."""
    limit = min(until_ms, from_ms + MAX_RUN_GAP_MS)
    minute = from_ms
    while minute <= limit:
        if minute in index:
            return minute
        minute += MINUTE_MS
    return None


def _extend_run(
    index: dict[int, float],
    spec: SignalSpec,
    *,
    onset_ms: int,
    onset_value: float,
    baseline: float,
    mad: float,
    until_ms: int,
) -> tuple[int, float, tuple[float, ...], bool, bool]:
    """Walk forward under hysteresis across gaps, bounded by a duration cap.

    Returns ``(end_ms, during_median, during_values, ended, truncated)``. A
    missing bucket ends the run unless the value resumes within
    :data:`MAX_RUN_GAP_MS` still beyond the onset threshold relative to the
    pinned baseline, in which case the same run continues and the gap is
    recorded by quality.

    ``ended`` is true only when hysteresis saw the value return toward the
    baseline. A run still beyond at ``until_ms`` is open, and one that reaches
    ``spec.max_duration_s`` while still beyond is truncated; both report
    ``ended=False`` so a plateau cannot masquerade as a completed episode.
    """
    last_beyond = onset_ms
    returning = 0
    ended = False
    truncated = False
    during: list[float] = [onset_value]
    cap_ms = onset_ms + spec.max_duration_s * 1000

    ms = onset_ms + MINUTE_MS
    while ms < until_ms:
        if ms >= cap_ms:
            truncated = True
            break
        value = index.get(ms)
        if value is None:
            resume_ms = _find_resume(index, ms, until_ms)
            if resume_ms is not None:
                if resume_ms >= cap_ms:
                    truncated = True
                    break
                resumed = index[resume_ms]
                if _is_beyond(resumed, baseline, mad, spec):
                    last_beyond = resume_ms
                    returning = 0
                    during.append(resumed)
                    ms = resume_ms + MINUTE_MS
                    continue
            # A missing bucket is a gap, not a zero: the run stops here.
            break
        if _still_beyond(value, baseline, spec):
            last_beyond = ms
            returning = 0
            during.append(value)
        else:
            returning += 1
            if returning >= RETURN_MINUTES:
                ended = True
                break
        ms += MINUTE_MS

    end_ms = last_beyond + MINUTE_MS
    if not ended:
        end_ms = min(end_ms, until_ms)
    if truncated:
        end_ms = min(end_ms, cap_ms)
    # The onset minute necessarily belongs to the run; keep it even if the
    # loop stopped immediately at a gap.
    end_ms = max(end_ms, onset_ms + MINUTE_MS)
    return end_ms, _median(during), tuple(during), ended, truncated


def _detect_runs(
    series: dict[str, _MetricSeries],
    spec: SignalSpec,
    kind: str,
    *,
    until_ms: int,
) -> list[_Run]:
    """Scan one metric for every qualifying step inside the window."""
    checked = series.get(spec.metric)
    if checked is None or not checked.points:
        return []
    points = checked.points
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
        if baseline is None:  # pragma: no cover - _find_onset contract
            position = onset_position + 1
            continue
        median, mad = baseline

        end_ms, during, during_values, ended, truncated = _extend_run(
            index,
            spec,
            onset_ms=onset_ms,
            onset_value=onset_value,
            baseline=median,
            mad=mad,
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
                    during_values=during_values,
                    delta=delta,
                    score=min(1.0, max(0.0, abs(delta) / denominator)),
                    ended=ended,
                    truncated=truncated,
                )
            )

        # Continue after this run so a later step is not swallowed.
        position = onset_position
        while position < len(points) and points[position][0] < end_ms:
            position += 1

    return runs


def _merge_runs(runs: list[_Run]) -> list[list[_Run]]:
    """Group runs that overlap or sit within 15 minutes of each other.

    Chaining is transitive: A-B and B-C may all land in one group even when
    A and C are more than 15 minutes apart, because the group end is carried
    forward as each run is absorbed.

    Merge eligibility is direction-aware per metric. Runs of different metrics
    merge freely, but an up and a down step on the *same* sensor never do: on
    continuous data the lights-off down run sits right behind the lights-on up
    run, and merging them would chain a whole fortnight of evenings together.
    """
    groups: list[list[_Run]] = []
    group_end_ms: int | None = None
    group_directions: dict[str, set[str]] = {}
    for run in sorted(runs, key=lambda item: (item.start_ms, item.end_ms)):
        known = group_directions.get(run.metric)
        opposite = known is not None and run.direction not in known
        if (
            groups
            and group_end_ms is not None
            and not opposite
            and run.start_ms <= group_end_ms + MERGE_GAP_MS
        ):
            groups[-1].append(run)
            group_end_ms = max(group_end_ms, run.end_ms)
            group_directions.setdefault(run.metric, set()).add(run.direction)
        else:
            groups.append([run])
            group_end_ms = run.end_ms
            group_directions = {run.metric: {run.direction}}
    return groups


def _signal_stats(
    series: _MetricSeries,
    *,
    start_ms: int,
    end_ms: int,
    until_ms: int,
    data_start_ms: int,
    during_values: tuple[float, ...],
) -> _SignalStats:
    """Measure coverage, density, gaps, and stuck for one signal in one pass.

    The window is the 30-minute baseline plus the episode, plus up to 15
    minutes after the episode when the read reaches that far, so a trailing
    outage is observable instead of being cut off at ``end_ms``.
    """
    window_start = _floor_minute(
        max(data_start_ms, start_ms - BASELINE_MINUTES * MINUTE_MS)
    )
    window_end = end_ms
    if until_ms > end_ms:
        window_end = min(until_ms, end_ms + MERGE_GAP_MS)
    window_end = max(window_end, window_start + MINUTE_MS)

    expected = 0
    density_total = 0.0
    present = 0
    gap_count = 0
    adjacent = False
    inside = False
    for minute in range(window_start, window_end, MINUTE_MS):
        expected += 1
        bucket_density = series.density.get(minute)
        if bucket_density is None:
            gap_count += 1
            if start_ms <= minute < end_ms:
                inside = True
            elif (
                start_ms - MERGE_GAP_MS <= minute < start_ms
                or end_ms <= minute < end_ms + MERGE_GAP_MS
            ):
                adjacent = True
            continue
        density_total += bucket_density
        present += 1

    coverage = min(1.0, density_total / expected) if expected else 1.0
    density = density_total / present if present else 0.0
    stuck = (
        len(during_values) >= 2 and min(during_values) == max(during_values)
    )

    gap_penalty = 1.0
    if inside:
        gap_penalty = GAP_PENALTY_INSIDE
    elif adjacent:
        gap_penalty = GAP_PENALTY_ADJACENT
    stuck_penalty = STUCK_PENALTY if stuck else 1.0
    quality = min(1.0, max(0.0, coverage * gap_penalty * stuck_penalty))
    return _SignalStats(
        coverage=coverage,
        density=density,
        gap_count=gap_count,
        adjacent=adjacent,
        inside=inside,
        stuck=stuck,
        quality=quality,
    )


def _build_episode(
    group: list[_Run],
    series: dict[str, _MetricSeries],
    *,
    scope: str,
    data_start_ms: int,
    until_ms: int,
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
    signals: dict[str, dict[str, float | int]] = {}
    baselines: dict[str, float] = {}
    mads: dict[str, float] = {}
    stats: dict[str, _SignalStats] = {}
    for run in sorted(
        group, key=lambda item: (-item.score, -abs(item.delta), item.start_ms)
    ):
        if run.metric in signals:
            continue
        signal_stats = _signal_stats(
            series[run.metric],
            start_ms=start_ms,
            end_ms=end_ms,
            until_ms=until_ms,
            data_start_ms=data_start_ms,
            during_values=run.during_values,
        )
        signals[run.metric] = {
            "before": run.baseline,
            "during": run.during,
            "delta": run.delta,
            "start_ms": run.start_ms,
            "end_ms": run.end_ms,
            "coverage": signal_stats.coverage,
            "density": signal_stats.density,
            "gap_count": signal_stats.gap_count,
        }
        baselines[run.metric] = run.baseline
        mads[run.metric] = run.mad
        stats[run.metric] = signal_stats

    coverage = min(item.coverage for item in stats.values())
    quality = min(item.quality for item in stats.values())
    evidence: dict[str, Any] = {
        "baseline": baselines,
        "mad": mads,
        "coverage": coverage,
        "gap_count": max(item.gap_count for item in stats.values()),
        "adjacent_gap": any(item.adjacent for item in stats.values()),
        "inside_gap": any(item.inside for item in stats.values()),
        "stuck": any(item.stuck for item in stats.values()),
        "primary_metric": primary.metric,
        "signals": {
            metric: {
                "coverage": item.coverage,
                "density": item.density,
                "gap_count": item.gap_count,
                "adjacent_gap": item.adjacent,
                "inside_gap": item.inside,
                "stuck": item.stuck,
            }
            for metric, item in stats.items()
        },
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
        # No ``end_ms``: an open episode grows with every scan, and a stable
        # key lets persistence update that row instead of inserting a new one.
        dedupe_key=f"{scope}:{primary.kind}:{start_ms}",
        # Completion belongs to the primary run. A secondary signal that opens
        # near the primary's end (and may hold or truncate overnight) is
        # recorded in ``signals``/``evidence`` but must not mark the primary
        # routine unfinished; otherwise a temp step behind lights-off would
        # suppress every lights candidate.
        ended=primary.ended,
        truncated=primary.truncated,
    )


def _to_series(
    rows: Iterable[Any],
    metric_names: Sequence[str],
    *,
    value_index: Callable[[int], int],
    count_index: Callable[[int], int],
) -> dict[str, list[tuple[int, float, int]]]:
    """Turn SQL rows into ``(bucket, value, sample_count)`` per metric."""
    series: dict[str, list[tuple[int, float, int]]] = {
        metric: [] for metric in metric_names
    }
    for row in rows:
        bucket_ms = int(row[0])
        for position, metric in enumerate(metric_names):
            value = row[value_index(position)]
            if value is None:
                continue
            count = row[count_index(position)]
            series[metric].append(
                (bucket_ms, float(value), max(0, int(count or 0)))
            )
    return series


def _build_series(
    raw: dict[str, list[tuple[int, float, int]]],
) -> dict[str, _MetricSeries]:
    """Attach a per-bucket density, relative to the metric's usual count.

    ``median_n`` is the median frame/sample count of the buckets that carried
    a value for that metric; a bucket with fewer frames scores proportionally
    lower. It is computed per read, not hardcoded, so it follows the sensor's
    actual cadence.
    """
    series: dict[str, _MetricSeries] = {}
    for metric, samples in raw.items():
        counts = [count for _bucket, _value, count in samples if count > 0]
        median_n = _median(counts) if counts else 0.0
        density: dict[int, float] = {}
        points: list[tuple[int, float]] = []
        for bucket_ms, value, count in samples:
            points.append((bucket_ms, value))
            if median_n <= 0:
                density[bucket_ms] = 1.0
            else:
                density[bucket_ms] = min(1.0, max(0.0, count / median_n))
        series[metric] = _MetricSeries(points=points, density=density)
    return series


def _read_room_series(
    conn: sqlite3.Connection, *, since_ms: int, until_ms: int
) -> dict[str, _MetricSeries]:
    """Read ``telemetry_1m`` averages and frame counts, skipping null values."""
    metric_names = list(_ROOM_METRICS)
    columns = [column for column, _kind in _ROOM_METRICS.values()]
    rows = conn.execute(
        f"SELECT bucket_ms, {', '.join(columns)}, n FROM telemetry_1m"
        " WHERE bucket_ms >= ? AND bucket_ms < ?"
        " ORDER BY bucket_ms",
        (since_ms, until_ms),
    ).fetchall()
    raw = _to_series(
        rows,
        metric_names,
        value_index=lambda position: 1 + position,
        count_index=lambda _position: 1 + len(metric_names),
    )
    return _build_series(raw)


def _read_host_series(
    conn: sqlite3.Connection, *, since_ms: int, until_ms: int
) -> dict[str, _MetricSeries]:
    """Aggregate raw host samples into 1-minute buckets per metric."""
    metric_names = list(_HOST_METRICS)
    aggregates = ", ".join(
        f"AVG({column}), COUNT({column})"
        for column, _kind in _HOST_METRICS.values()
    )
    rows = conn.execute(
        f"""
        SELECT (ts_ms / ?) * ? AS bucket_ms, {aggregates}
          FROM host_samples
         WHERE ts_ms >= ? AND ts_ms < ?
         GROUP BY (ts_ms / ?)
         ORDER BY bucket_ms
        """,
        (MINUTE_MS, MINUTE_MS, since_ms, until_ms, MINUTE_MS),
    ).fetchall()
    raw = _to_series(
        rows,
        metric_names,
        value_index=lambda position: 1 + 2 * position,
        count_index=lambda position: 2 + 2 * position,
    )
    return _build_series(raw)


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
    """Detect episodes overlapping ``[since_ms, until_ms)`` from rollups.

    ``scope="room"`` reads ``telemetry_1m``; ``scope="system"`` reads
    ``host_samples`` aggregated to 1-minute buckets. Both connections are
    expected to be read-only; nothing here writes.

    The series is read from ``since_ms - 35 minutes`` so a step starting just
    after the boundary has a full baseline, and an episode already in progress
    at the boundary is still found. Only episodes whose span overlaps the
    requested range are returned.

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

    data_start_ms = _floor_minute(since_ms - LEAD_IN_MS)
    if scope == "room":
        series = _read_room_series(
            conn, since_ms=data_start_ms, until_ms=until_ms
        )
    else:
        series = _read_host_series(
            conn, since_ms=data_start_ms, until_ms=until_ms
        )

    runs: list[_Run] = []
    for spec in selected_specs:
        _column, kind = metrics[spec.metric]
        runs.extend(_detect_runs(series, spec, kind, until_ms=until_ms))

    episodes = [
        _build_episode(
            group,
            series,
            scope=scope,
            data_start_ms=data_start_ms,
            until_ms=until_ms,
        )
        for group in _merge_runs(runs)
    ]
    overlapping = [
        episode
        for episode in episodes
        if episode.start_ms < until_ms and episode.end_ms > since_ms
    ]
    return sorted(overlapping, key=lambda episode: episode.start_ms)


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
