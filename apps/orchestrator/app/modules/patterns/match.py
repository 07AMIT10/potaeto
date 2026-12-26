"""Score an episode against a pattern signature and maintain confidence.

Matching is a weighted similarity, not a classifier. Each variant in a
signature carries required signals, their order, a typical magnitude and
duration, a local time-of-day, and the local weekdays it happens on. The score
is the weighted sum of six components::

    signal overlap   0.30     all required signals present?
    order            0.10     do the signals occur in the variant's order?
    magnitude ratio  0.20     min(observed/signature, signature/observed)
    duration ratio   0.15     same ratio against the signature median
    time-of-day      0.20     Gaussian proximity, width max(mad_min, 30)
    weekday          0.05     1 inside the variant, 0.5 for mixed patterns

Required signals are all-or-nothing: when one is missing, both overlap and
order are zero. That is what "required" means, and it keeps a loud room with
no light step from ever passing as an evening-lights routine. A required
signal must also move the way the variant says: ``direction`` (``up`` /
``down``) is compared with the sign of the episode's signed delta, falling
back to ``during - before`` when the delta is absent. A signal that moves the
other way — or not at all — counts as missing and zeroes overlap, order, and
magnitude, so a lights-on routine cannot match a lights-off episode of the
same magnitude. A variant with no required signals fails closed at 0 — this
module gates user notifications, so a malformed signature must never score a
perfect match. Identical ratios use the symmetric minimum so a step four times
larger than usual is discounted exactly as far as one four times smaller,
while a downward step stays positive (direction is carried separately from the
magnitude). ``delta`` with either side zero scores 0, two zeros score 1, and a
spec with no ``delta`` at all is left out of the mean instead of being called
a mismatch.

Time-of-day is circular: 23:50 and 00:10 are 20 minutes apart, not 1420. The
spread floor of 30 minutes stops a signature observed twice at the same minute
from becoming a razor edge. Weekdays use the episode's local weekday and the
pattern's ``schedule_json["days"]`` label, so a ``mixed`` routine still earns
partial credit off-schedule instead of none; an absent ``weekdays`` key makes
no weekday claim, while an explicit empty list means never.

Confidence is the user's signal, not the detector's: silence is not
confirmation. Naming starts at 0.5, a confirmed occurrence adds 0.1, a
rejected one subtracts 0.1, the result is clamped to 0–1 and rounded to four
decimals, and a pattern below 0.35 is paused. Notifications need broad
agreement on all three axes — a strong match, clean evidence, and earned
confidence — so the gate is score >= 0.75, quality >= 0.8, confidence >= 0.5.

Everything here is pure and synchronous; persistence lives in
``app.modules.patterns.repo`` and orchestration in ``app.modules.patterns.service``.
"""

from __future__ import annotations

import itertools
import math
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from app.modules.patterns.repo import Pattern
    from app.modules.patterns.detect import EpisodeDraft

#: Component weights. They sum to 1, so the score is also the weighted share
#: of the signature the episode reproduces.
WEIGHT_SIGNALS = 0.30
WEIGHT_ORDER = 0.10
WEIGHT_MAGNITUDE = 0.20
WEIGHT_DURATION = 0.15
WEIGHT_TIME_OF_DAY = 0.20
WEIGHT_WEEKDAY = 0.05

#: Time-of-day spread floor, in minutes. Two observations at the same minute
#: should not make an edge sharp enough to reject a 31-minute-late episode.
MIN_TIME_WIDTH_MIN = 30.0

#: Weekday credit for an off-day occurrence of a routine seen on mixed days.
MIXED_WEEKDAY_SCORE = 0.5

MINUTES_PER_DAY = 1440

#: A confirmation moves confidence up by this much, a rejection down by it.
FEEDBACK_STEP = 0.1

#: Below this confidence the pattern is paused, not deleted.
PAUSE_CONFIDENCE = 0.35

#: Confidence is a probability-like value; four decimals match the repository.
CONFIDENCE_DECIMALS = 4

#: Notification gates. All three must hold.
NOTIFY_SCORE = 0.75
NOTIFY_QUALITY = 0.8
NOTIFY_CONFIDENCE = 0.5

_VERDICT_STEPS = {"confirmed": FEEDBACK_STEP, "rejected": -FEEDBACK_STEP}


def score_episode(pattern: Pattern, episode: EpisodeDraft, *, timezone: str) -> float:
    """Score ``episode`` against the best variant of ``pattern``, in 0–1.

    A signature with no variants scores 0: there is nothing to match.
    ``timezone`` decides the episode's local minute and weekday; an unknown
    zone raises :class:`zoneinfo.ZoneInfoNotFoundError`.
    """
    return best_variant_score(pattern, episode, timezone=timezone)


def best_variant_score(
    pattern: Pattern, episode: EpisodeDraft, *, timezone: str
) -> float:
    """Score every variant in the signature and return the highest."""
    variants = _variants(pattern)
    if not variants:
        return 0.0
    tz = ZoneInfo(timezone)
    starts = _local_datetime(episode.start_ms, tz)
    minutes = starts.hour * 60 + starts.minute
    duration_s = max(0.0, (episode.end_ms - episode.start_ms) / 1000.0)
    days_label = (pattern.schedule_json or {}).get("days")
    return max(
        _score_variant(
            variant, episode, minutes, starts.weekday(), duration_s, days_label
        )
        for variant in variants
    )


def _variants(pattern: Pattern) -> list[dict[str, Any]]:
    raw = (pattern.signature_json or {}).get("variants") or []
    return [variant for variant in raw if isinstance(variant, dict)]


def _signals(episode: EpisodeDraft) -> dict[str, dict[str, Any]]:
    return {
        metric: dict(payload)
        for metric, payload in episode.signals.items()
        if isinstance(payload, dict)
    }


def _required(variant: dict[str, Any]) -> list[dict[str, Any]]:
    """Required signal specs, defaulting ``required`` to true."""
    return [
        spec
        for spec in variant.get("signals") or []
        if isinstance(spec, dict) and spec.get("metric") and spec.get("required", True)
    ]


def _direction_matches(spec: dict[str, Any], signal: dict[str, Any]) -> bool:
    """True when the observed signed delta agrees with the spec's direction.

    A spec without a ``direction`` makes no claim. A malformed direction, or
    an episode with no signed delta to compare, fails closed. A flat episode
    delta only matches a flat spec.
    """
    direction = spec.get("direction")
    if direction is None:
        return True
    if direction not in ("up", "down"):
        return False
    observed = _observed_delta(signal)
    if observed is None:
        return False
    if observed == 0.0:
        expected = _number(spec.get("delta"))
        return expected is None or expected == 0.0
    return (observed > 0) == (direction == "up")


def _observed_delta(signal: dict[str, Any]) -> float | None:
    """Signed change of one episode signal, deriving ``during - before``."""
    delta = _number(signal.get("delta"))
    if delta is not None:
        return delta
    before = _number(signal.get("before"))
    during = _number(signal.get("during"))
    if before is None or during is None:
        return None
    return during - before


def _score_variant(
    variant: dict[str, Any],
    episode: EpisodeDraft,
    minute_of_day: int,
    weekday: int,
    duration_s: float,
    days_label: str | None,
) -> float:
    signals = _signals(episode)
    required = _required(variant)
    if not required:
        # Fail closed: a malformed variant with no required signals would
        # otherwise score a perfect match for any episode.
        return 0.0
    present = all(
        spec["metric"] in signals and _direction_matches(spec, signals[spec["metric"]])
        for spec in required
    )

    overlap = 1.0 if present else 0.0
    order = _order_score(variant, signals) if present else 0.0
    magnitude = _magnitude_score(required, signals) if present else 0.0
    duration = _duration_score(variant, duration_s)
    time_of_day = _time_of_day_score(variant, minute_of_day)
    day = _weekday_score(variant, weekday, days_label)

    score = (
        WEIGHT_SIGNALS * overlap
        + WEIGHT_ORDER * order
        + WEIGHT_MAGNITUDE * magnitude
        + WEIGHT_DURATION * duration
        + WEIGHT_TIME_OF_DAY * time_of_day
        + WEIGHT_WEEKDAY * day
    )
    return min(1.0, max(0.0, score))


def _order_score(variant: dict[str, Any], signals: dict[str, dict[str, Any]]) -> float:
    """Share of adjacent pairs that keep the variant's relative order.

    Only signals that recorded a start time are ordered; a detector that omits
    per-signal timings still matches (a single signal is trivially in order).
    """
    order = [
        metric
        for metric in variant.get("order") or []
        if isinstance(metric, str) and metric in signals
    ]
    timed = [
        metric
        for metric in order
        if _number(signals[metric].get("start_ms")) is not None
    ]
    if len(timed) < 2:
        return 1.0
    rank = {metric: index for index, metric in enumerate(order)}
    observed = sorted(
        timed,
        key=lambda metric: (
            _number(signals[metric]["start_ms"]) or 0.0,
            rank[metric],
        ),
    )
    pairs = list(itertools.pairwise(observed))
    kept = sum(1 for earlier, later in pairs if rank[earlier] < rank[later])
    return kept / len(pairs)


def _magnitude_score(
    required: list[dict[str, Any]], signals: dict[str, dict[str, Any]]
) -> float:
    """Mean symmetric ratio between observed and signature magnitudes.

    Specs without a numeric ``delta`` cannot be compared and are skipped; if
    none is comparable the magnitude component fails closed at 0.
    """
    if not required:
        return 1.0
    ratios: list[float] = []
    for spec in required:
        expected = _number(spec.get("delta"))
        if expected is None:
            continue
        observed = _number(signals[spec["metric"]].get("delta")) or 0.0
        ratios.append(_ratio(abs(observed), abs(expected)))
    if not ratios:
        return 0.0
    return sum(ratios) / len(ratios)


def _duration_score(variant: dict[str, Any], duration_s: float) -> float:
    """Symmetric ratio against the signature's median duration."""
    duration = variant.get("duration") or {}
    expected = _number(duration.get("median_s"))
    if expected is None:
        return 1.0
    return _ratio(duration_s, abs(expected))


def _time_of_day_score(variant: dict[str, Any], minute_of_day: int) -> float:
    """Gaussian proximity to the variant's local median, on a 24h circle."""
    time_of_day = variant.get("time_of_day") or {}
    expected = _parse_minute(time_of_day.get("median_local"))
    if expected is None:
        return 1.0
    width = max(_number(time_of_day.get("mad_min")) or 0.0, MIN_TIME_WIDTH_MIN)
    delta = abs(minute_of_day - expected)
    distance = min(delta, MINUTES_PER_DAY - delta)
    return math.exp(-0.5 * (distance / width) ** 2)


def _weekday_score(
    variant: dict[str, Any], weekday: int, days_label: str | None
) -> float:
    """Full credit on a listed weekday, partial for mixed routines, else none.

    An absent ``weekdays`` key means the variant makes no weekday claim; an
    explicit empty list means it can never fire, so it earns no credit.
    """
    weekdays = variant.get("weekdays")
    if weekdays is None:
        return 1.0
    if weekday in {int(day) for day in weekdays}:
        return 1.0
    return MIXED_WEEKDAY_SCORE if days_label == "mixed" else 0.0


def _ratio(observed: float, expected: float) -> float:
    """``min(observed/expected, expected/observed)`` clamped to 0–1."""
    if expected == 0.0 or observed == 0.0:
        return 1.0 if observed == expected else 0.0
    return min(1.0, min(observed / expected, expected / observed))


def _parse_minute(text: Any) -> float | None:
    """Parse ``"HH:MM"`` into minutes since local midnight."""
    if not isinstance(text, str) or ":" not in text:
        return None
    hour_text, minute_text = text.split(":", 1)
    try:
        hour, minute = int(hour_text), int(minute_text)
    except ValueError:
        return None
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    return hour * 60 + minute


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _local_datetime(start_ms: int, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(start_ms / 1000, tz=tz)


def apply_feedback(confidence: float, verdict: str) -> float:
    """Move confidence by a user verdict, clamped to 0–1.

    ``confirmed`` adds 0.1 and ``rejected`` subtracts it. Any other verdict is
    a programming error: the API only accepts those two.
    """
    try:
        step = _VERDICT_STEPS[verdict.strip().lower()]
    except (AttributeError, KeyError):
        raise ValueError(
            f"verdict must be 'confirmed' or 'rejected', got {verdict!r}"
        ) from None
    moved = min(1.0, max(0.0, float(confidence) + step))
    return round(moved, CONFIDENCE_DECIMALS)


def pattern_status_after(confidence: float) -> str:
    """``paused`` once confidence falls below 0.35, otherwise ``named``."""
    return "paused" if confidence < PAUSE_CONFIDENCE else "named"


def should_notify(score: float, quality: float, confidence: float) -> bool:
    """True only when the match is strong, clean, and trusted enough."""
    return (
        score >= NOTIFY_SCORE
        and quality >= NOTIFY_QUALITY
        and confidence >= NOTIFY_CONFIDENCE
    )
