"""Cluster recurring episodes into pattern candidates.

Clustering is a robust time-of-day group, not a classifier. Episodes below
``MIN_QUALITY`` or older than the analysis window are dropped first. The rest
are grouped by ``(scope, kind, sorted (metric, direction) pairs)`` and each
group's local start minutes-of-day are summarised with a circular median and
circular MAD, so a routine that straddles midnight (23:55 and 00:05) does not
look 24 hours apart. Direction is part of the group identity: the detector
emits both up and down steps under one kind, and merging an evening lights-on
routine with a lights-off one would make their circular spread (and MAD)
meaningless.

A group becomes a candidate only when it has at least ``min_occurrences``
episodes, spans at least two distinct local dates, and has a tight enough MAD:
60 minutes for a daily-ish routine, 90 for one whose median gap between local
dates is at least five days (a weekly routine). The relaxed weekly bound needs
room to be observed: with weekly occurrences and the default
``min_occurrences=5`` the caller must pass ``window_days >= 28`` (four gaps),
and the default 14-day window cannot reach the count.

Each candidate carries one signature variant (the group is the variant), a
schedule derived from the same circular statistics, and the episodes it was
built from. The signature shape follows the plan's matching contract::

    {"version": 1, "variants": [{
        "signals": [{"metric", "direction", "delta", "min_duration_s",
                     "required"}],
        "order": ["light", ...],
        "duration": {"median_s", "p25_s", "p75_s"},
        "time_of_day": {"median_local": "19:40", "mad_min": 0.0},
        "weekdays": [0, 1, ...],
        "preconditions": [{"metric", "before_median", "before_mad"}],
    }]}

``delta`` is a magnitude and ``direction`` carries the sign, so the matching
magnitude ratio ``min(observed/signature, signature/observed)`` stays positive
for a downward step. ``required`` is true for every signal, so a variant only
matches an episode with exactly the same signal set. That brittleness is
deliberate for now: optional signals would need a matching design change.

``min_duration_s`` records the shortest observed excursion (falling back to the
median episode duration when the detector did not keep per-signal timings).

Times are converted with the caller's timezone (``timezone``, default UTC)
rather than the host zone, so results are reproducible on any machine. An
unknown zone raises :class:`zoneinfo.ZoneInfoNotFoundError`.
``next_expected_ms`` is the next occurrence of the median local time-of-day
after ``now_ms``. It deliberately ignores weekdays, so a weekly routine reports
tomorrow rather than its next weekday; consumers must not treat it as a
scheduled instant.

Dedupe keys are
``scope:kind:sorted(metric.direction):round(median_minute / 30) % 48``. The
fold makes 23:58 and 00:02 share bucket 0 instead of forking at midnight, and
direction is in the token so an up and a down routine at the same minute cannot
overwrite each other. Candidates are ranked by
``occurrence_count * mean(score) * mean(quality)`` and capped. ``confidence`` is
``mean(score) * mean(quality)`` with a floor of 0.5, so every accepted candidate
can clear matching's notify floor; timing drift is carried by
``schedule["jitter_min"]`` instead of narrowing confidence.
"""

from __future__ import annotations

import itertools
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.modules.patterns.detect import EpisodeDraft

MINUTES_PER_DAY = 1440
MILLISECONDS_PER_DAY = 86_400_000

#: Episodes below this quality are not recurring evidence; they are gaps.
MIN_QUALITY = 0.8

#: Circular time-of-day spread limits, in minutes.
DAILY_MAD_LIMIT_MIN = 60.0
WEEKLY_MAD_LIMIT_MIN = 90.0

#: A group is "weekly" when its median local-date gap reaches this many days.
WEEKLY_MIN_GAP_DAYS = 5.0

#: A before-state counts as clean when its spread is at most this share of the
#: median signal magnitude.
CLEAN_BEFORE_FRACTION = 0.2

#: Persistence keeps candidates in 30-minute time buckets. There are 48 of
#: them, so the bucket wraps instead of forking at midnight (23:58 and 00:02
#: are the same bucket).
DEDUPE_BUCKET_MIN = 30
_DEDUPE_BUCKETS = MINUTES_PER_DAY // DEDUPE_BUCKET_MIN

#: Every accepted candidate must clear matching's ``confidence >= 0.5`` notify
#: floor; timing drift is expressed by the schedule jitter, not by confidence.
MIN_CONFIDENCE = 0.5

_DAY_FRACTIONS = {
    "daily": 1.0,
    "weekdays": 5 / 7,
    "weekends": 2 / 7,
    "mixed": 1.0,
}


@dataclass(frozen=True)
class PatternDraft:
    """A recurring candidate ready to be upserted as a ``patterns`` row.

    ``next_expected_ms`` is the next occurrence of the median time-of-day, not a
    weekday-aware scheduled instant; a weekly candidate reports tomorrow.
    """

    scope: str
    kind: str
    dedupe_key: str
    signature: dict[str, Any]
    schedule: dict[str, Any]
    confidence: float
    occurrence_count: int
    first_seen_ms: int
    last_seen_ms: int
    next_expected_ms: int | None
    episodes: list[EpisodeDraft]


def _median(values: Sequence[float]) -> float:
    return float(statistics.median(values))


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def _mad(values: Sequence[float]) -> float:
    """Median absolute deviation from the median."""
    median = _median(values)
    return _median([abs(value - median) for value in values])


def _percentile(values: Sequence[float], fraction: float) -> float:
    """Linear-interpolated percentile; ``fraction`` is in ``[0, 1]``."""
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * fraction
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def _circular_distance(first: float, second: float) -> float:
    """Shortest distance between two minutes-of-day, in minutes."""
    direct = abs(first - second) % MINUTES_PER_DAY
    return min(direct, MINUTES_PER_DAY - direct)


def _circular_median_minute(
    minutes: Sequence[float],
) -> tuple[float, float]:
    """Return ``(median, mad)`` for circular time-of-day data.

    The L1 location on a circle is attained at a sample point, so only the
    observed minutes are candidates. Ties resolve to the smallest minute for a
    deterministic result. ``mad`` is the median circular distance from the
    chosen median.
    """
    candidates = sorted(set(minutes))
    median = min(
        candidates,
        key=lambda candidate: (
            sum(_circular_distance(minute, candidate) for minute in minutes),
            candidate,
        ),
    )
    deviations = [_circular_distance(minute, median) for minute in minutes]
    return median, _median(deviations)


def _format_minute(minute: float) -> str:
    """Format a minute-of-day as ``HH:MM``; 1440 wraps to ``00:00``."""
    total = round(minute) % MINUTES_PER_DAY
    hours, remainder = divmod(total, 60)
    return f"{hours:02d}:{remainder:02d}"


def _local_datetime(start_ms: int, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(start_ms / 1000, tz=tz)


def _signal_delta(signal: dict[str, float | int]) -> float:
    """Signed magnitude of one signal's change, with a before/during fallback."""
    delta = signal.get("delta")
    if delta is not None:
        return float(delta)
    before = signal.get("before")
    during = signal.get("during")
    if before is not None and during is not None:
        return float(during) - float(before)
    return 0.0


def _signal_directions(
    episode: EpisodeDraft,
) -> tuple[tuple[str, str], ...]:
    """Sorted ``(metric, direction)`` pairs that identify the group.

    A flat (zero) delta groups as ``up``; the detector only emits signals that
    actually moved, so this is only a defensive default.
    """
    pairs = [
        (metric, "down" if _signal_delta(payload) < 0 else "up")
        for metric, payload in episode.signals.items()
    ]
    return tuple(sorted(pairs))


def _signal_stats(
    group: Sequence[EpisodeDraft],
    metric: str,
    *,
    direction: str,
    fallback_duration_s: float,
) -> tuple[dict[str, Any], float, dict[str, Any] | None]:
    """Summarise one metric across the group.

    ``direction`` comes from the group key, so every member agrees on it and
    the magnitude can stay positive. Returns the signature signal entry, its
    median start offset from the episode start (for ``order``), and a
    precondition when the before-state is clean.
    """
    deltas: list[float] = []
    offsets: list[float] = []
    durations_s: list[float] = []
    befores: list[float] = []
    before_for_all = True

    for episode in group:
        signal = episode.signals.get(metric) or {}
        deltas.append(_signal_delta(signal))

        start = signal.get("start_ms")
        end = signal.get("end_ms")
        if start is not None and end is not None:
            offsets.append(float(start) - episode.start_ms)
            if end > start:
                durations_s.append((float(end) - float(start)) / 1000.0)
        else:
            offsets.append(0.0)

        before = signal.get("before")
        if before is None:
            before_for_all = False
        else:
            befores.append(float(before))

    magnitudes = [abs(delta) for delta in deltas]
    magnitude = _median(magnitudes)

    observed_duration_s = min(durations_s) if durations_s else fallback_duration_s
    min_duration_s = max(1, round(observed_duration_s))

    entry: dict[str, Any] = {
        # Matching treats every signal as required, so a variant only matches
        # an episode with exactly this metric set. That is brittle by design
        # until optional signals are added to the matching contract.
        "metric": metric,
        "direction": direction,
        "delta": float(round(magnitude, 4)),
        "min_duration_s": min_duration_s,
        "required": True,
    }

    precondition: dict[str, Any] | None = None
    if before_for_all and befores:
        spread = max(befores) - min(befores)
        clean_limit = max(1e-9, CLEAN_BEFORE_FRACTION * magnitude)
        if spread <= clean_limit:
            precondition = {
                "metric": metric,
                "before_median": round(_median(befores), 4),
                "before_mad": round(_mad(befores), 4),
            }

    return entry, _median(offsets), precondition


def _weekday_set(group: Sequence[EpisodeDraft], tz: ZoneInfo) -> list[int]:
    return sorted(
        {_local_datetime(episode.start_ms, tz).weekday() for episode in group}
    )


def _days_label(weekdays: Sequence[int]) -> str:
    present = set(weekdays)
    if present == set(range(7)):
        return "daily"
    if present <= set(range(5)):
        return "weekdays"
    if present <= {5, 6}:
        return "weekends"
    return "mixed"


def _is_weekly(group: Sequence[EpisodeDraft], tz: ZoneInfo) -> bool:
    """True when distinct local dates are at least weekly apart on median.

    With weekly occurrences and the default ``min_occurrences=5``, a caller
    needs ``window_days >= 28`` to give this branch enough observations.
    """
    dates = sorted({_local_datetime(episode.start_ms, tz).date() for episode in group})
    gaps = [
        float((later - earlier).days) for earlier, later in itertools.pairwise(dates)
    ]
    return bool(gaps) and _median(gaps) >= WEEKLY_MIN_GAP_DAYS


def _next_expected_ms(now_ms: int, median_minute: float, tz: ZoneInfo) -> int:
    """Next local occurrence of ``median_minute`` strictly after ``now_ms``.

    This is time-of-day only. It ignores the variant's weekdays, so for a
    weekly routine it returns tomorrow rather than the next matching weekday;
    it must not be treated as a scheduled instant.
    """
    now_local = _local_datetime(now_ms, tz)
    total_minute = round(median_minute) % MINUTES_PER_DAY
    hour, minute = divmod(total_minute, 60)
    candidate = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate.timestamp() * 1000 <= now_ms:
        candidate += timedelta(days=1)
    return round(candidate.timestamp() * 1000)


def _dedupe(group: Sequence[EpisodeDraft]) -> list[EpisodeDraft]:
    """Keep the first episode per detector dedupe key, preserving order."""
    seen: set[str] = set()
    unique: list[EpisodeDraft] = []
    for episode in group:
        if episode.dedupe_key in seen:
            continue
        seen.add(episode.dedupe_key)
        unique.append(episode)
    return unique


def _dedupe_key(
    scope: str,
    kind: str,
    directions: Mapping[str, str],
    median_minute: float,
) -> str:
    bucket = round(median_minute / DEDUPE_BUCKET_MIN) % _DEDUPE_BUCKETS
    tokens = [f"{metric}.{directions[metric]}" for metric in sorted(directions)]
    return f"{scope}:{kind}:{'+'.join(tokens)}:{bucket}"


def _build_candidate(
    group: Sequence[EpisodeDraft],
    *,
    now_ms: int,
    window_days: int,
    tz: ZoneInfo,
    timezone: str,
) -> PatternDraft | None:
    """Build one candidate, or ``None`` when its timing is too loose."""
    locals_ = [_local_datetime(episode.start_ms, tz) for episode in group]
    if len({local.date() for local in locals_}) < 2:
        return None
    minutes = [local.hour * 60 + local.minute for local in locals_]
    median_minute, mad_min = _circular_median_minute(minutes)

    limit = WEEKLY_MAD_LIMIT_MIN if _is_weekly(group, tz) else DAILY_MAD_LIMIT_MIN
    if mad_min > limit:
        return None

    episodes = sorted(group, key=lambda item: (item.start_ms, item.dedupe_key))
    count = len(episodes)
    scope = episodes[0].scope
    kind = episodes[0].kind
    directions = dict(_signal_directions(episodes[0]))
    metrics = sorted(directions)

    duration_s = [(episode.end_ms - episode.start_ms) / 1000.0 for episode in episodes]
    median_duration_s = _median(duration_s)

    signals: list[dict[str, Any]] = []
    offsets: list[tuple[float, str]] = []
    preconditions: list[dict[str, Any]] = []
    for metric in metrics:
        entry, offset, precondition = _signal_stats(
            episodes,
            metric,
            direction=directions[metric],
            fallback_duration_s=median_duration_s,
        )
        signals.append(entry)
        offsets.append((offset, metric))
        if precondition is not None:
            preconditions.append(precondition)

    order = [metric for _offset, metric in sorted(offsets)]
    signals.sort(key=lambda entry: order.index(entry["metric"]))

    weekdays = _weekday_set(episodes, tz)
    variant: dict[str, Any] = {
        "signals": signals,
        "order": order,
        "duration": {
            "median_s": round(median_duration_s),
            "p25_s": round(_percentile(duration_s, 0.25)),
            "p75_s": round(_percentile(duration_s, 0.75)),
        },
        "time_of_day": {
            "median_local": _format_minute(median_minute),
            "mad_min": round(mad_min, 1),
        },
        "weekdays": weekdays,
    }
    if preconditions:
        variant["preconditions"] = preconditions

    days = _days_label(weekdays)
    expected_span_min = 2 * mad_min
    window_start = max(0.0, median_minute - expected_span_min)
    window_end = min(float(MINUTES_PER_DAY), median_minute + expected_span_min)
    expected_days = window_days * _DAY_FRACTIONS[days]
    coverage = min(1.0, count / expected_days) if expected_days > 0 else 0.0

    mean_score = sum(episode.score for episode in episodes) / count
    mean_quality = sum(episode.quality for episode in episodes) / count
    confidence = min(1.0, max(MIN_CONFIDENCE, mean_score * mean_quality))

    return PatternDraft(
        scope=scope,
        kind=kind,
        signature={"version": 1, "variants": [variant]},
        schedule={
            "timezone": timezone,
            "expected_window": {
                "start_local": _format_minute(window_start),
                "end_local": _format_minute(window_end),
                "start_minute": round(window_start),
                "end_minute": round(window_end),
            },
            "days": days,
            "jitter_min": round(mad_min, 1),
            "typical_duration_min": round(median_duration_s / 60, 1),
            "coverage": round(coverage, 3),
        },
        confidence=round(confidence, 4),
        occurrence_count=count,
        first_seen_ms=episodes[0].start_ms,
        last_seen_ms=episodes[-1].start_ms,
        next_expected_ms=_next_expected_ms(now_ms, median_minute, tz),
        episodes=episodes,
        dedupe_key=_dedupe_key(scope, kind, directions, median_minute),
    )


def cluster_episodes(
    episodes: Sequence[EpisodeDraft],
    *,
    now_ms: int,
    min_occurrences: int = 5,
    window_days: int = 14,
    max_candidates: int = 5,
    timezone: str = "UTC",
) -> list[PatternDraft]:
    """Cluster episodes into at most ``max_candidates`` recurring candidates.

    Episodes with ``quality < 0.8`` or starting before
    ``now_ms - window_days * 86400000`` are ignored. Surviving episodes are
    grouped by scope, kind, and sorted ``(metric, direction)`` pairs; duplicates
    (same detector dedupe key) count once. A group needs ``min_occurrences``
    members, at least two distinct local dates, and a circular MAD within 60
    minutes (90 when its median local-date gap is at least five days, which
    needs a longer ``window_days``; see the module docstring).

    ``timezone`` is an IANA zone name used for every local conversion; it
    defaults to UTC so results do not depend on the host machine's zone. This is
    an extension to the plan's signature, kept backward compatible.

    Candidates are ranked by ``occurrence_count * mean(score) * mean(quality)``
    and truncated to ``max_candidates``. ``confidence`` is the mean score times
    mean quality with a 0.5 floor, so an accepted candidate can always clear the
    matching notify floor; ``schedule["jitter_min"]`` carries the timing drift.

    Raises:
        zoneinfo.ZoneInfoNotFoundError: if ``timezone`` is not a known zone.
    """
    tz = ZoneInfo(timezone)
    minimum = max(1, int(min_occurrences))
    cutoff_ms = now_ms - int(window_days) * MILLISECONDS_PER_DAY

    groups: dict[tuple[str, str, tuple[tuple[str, str], ...]], list[EpisodeDraft]] = {}
    eligible = sorted(
        (
            episode
            for episode in episodes
            if episode.quality >= MIN_QUALITY and episode.start_ms >= cutoff_ms
        ),
        key=lambda episode: (episode.start_ms, episode.dedupe_key),
    )
    for episode in eligible:
        key = (
            episode.scope,
            episode.kind,
            _signal_directions(episode),
        )
        groups.setdefault(key, []).append(episode)

    ranked: list[tuple[float, PatternDraft]] = []
    for group in groups.values():
        unique = _dedupe(group)
        if len(unique) < minimum:
            continue
        candidate = _build_candidate(
            unique,
            now_ms=now_ms,
            window_days=max(0, int(window_days)),
            tz=tz,
            timezone=timezone,
        )
        if candidate is None:
            continue
        strength = (
            candidate.occurrence_count
            * _mean([episode.score for episode in unique])
            * _mean([episode.quality for episode in unique])
        )
        ranked.append((strength, candidate))

    ranked.sort(
        key=lambda item: (
            -item[0],
            item[1].first_seen_ms,
            item[1].dedupe_key,
        )
    )
    return [candidate for _strength, candidate in ranked[: max(0, max_candidates)]]


__all__ = ["PatternDraft", "cluster_episodes"]
