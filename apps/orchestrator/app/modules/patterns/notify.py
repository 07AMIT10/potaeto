"""Proactive notes for high-confidence named-pattern occurrences.

A note is written as a normal assistant message with ``channel="proactive"``,
so every client sees it on the next sync pull and the agent loop never mistakes
it for a user turn. Quiet hours, the daily cap, and the matcher's notification
gates all have to pass; declining a note leaves the occurrence visible in the
Patterns section instead.

The message append, its ``sync_changes`` row, and the episode's ``notified_at``
share one transaction: a crash cannot leave a delivered message without the
sync record that makes it visible.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import asdict
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from app.db.constants import LOCAL_USER_ID, PRIMARY_ENTITY_ID
from app.db.repositories.conversations import ConversationRepo
from app.db.repositories.messages import Message, MessageRepo
from app.modules.patterns.repo import (
    Episode,
    EpisodeRepo,
    Pattern,
    PatternRepo,
)
from app.db.repositories.sync import SyncRepo
from app.modules.patterns.common import signal_delta, zone_or_utc
from app.modules.patterns.match import should_notify

logger = logging.getLogger(__name__)

#: More than three unsolicited notes a day is noise, per the design.
DEFAULT_MAX_PER_DAY = 3
DEFAULT_QUIET_HOURS = ("22:00", "08:00")

#: A pattern needs three confirmed occurrences before the note drops its hedge.
CONFIRMED_FOR_NATURAL_PHRASING = 3

#: Keep one note readable; the detail lives in the Patterns section.
MAX_SIGNAL_PHRASES = 3


def _zone(name: str | None) -> ZoneInfo:
    zone = zone_or_utc(name)
    if name and zone.key != name:
        logger.warning("proactive notes: unknown timezone %r, using UTC", name)
    return zone


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_hhmm(value: str) -> int:
    hour_text, _, minute_text = value.strip().partition(":")
    hour = int(hour_text)
    minute = int(minute_text or 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"invalid clock time: {value!r}")
    return hour * 60 + minute


def _quiet_window(value: str | tuple[str, str] | list[str]) -> tuple[int, int] | None:
    if isinstance(value, str):
        start_text, _, end_text = value.partition("-")
        pair = (start_text, end_text) if end_text else DEFAULT_QUIET_HOURS
    else:
        try:
            pair = (str(value[0]), str(value[1]))
        except (IndexError, TypeError):
            pair = DEFAULT_QUIET_HOURS
    try:
        start, end = _parse_hhmm(pair[0]), _parse_hhmm(pair[1])
    except (TypeError, ValueError):
        # A malformed operator setting must not silently disable the quiet
        # window (which would make notes arrive at night). Fall back to the
        # documented default and leave a warning in the log.
        logger.warning(
            "proactive notes: invalid quiet hours %r; using %r",
            value,
            DEFAULT_QUIET_HOURS,
        )
        start, end = (
            _parse_hhmm(DEFAULT_QUIET_HOURS[0]),
            _parse_hhmm(DEFAULT_QUIET_HOURS[1]),
        )
    if start == end:
        return None
    return start, end


def _in_quiet_hours(local: datetime, window: tuple[int, int] | None) -> bool:
    if window is None:
        return False
    start, end = window
    minute = local.hour * 60 + local.minute
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def _signal_minutes(
    payload: dict[str, Any], episode: Episode
) -> int | None:
    start, end = payload.get("start_ms"), payload.get("end_ms")
    if start is not None and end is not None:
        try:
            minutes = round((float(end) - float(start)) / 60_000)
        except (TypeError, ValueError):
            minutes = 0
        if minutes > 0:
            return minutes
    fallback = round((episode.end_ms - episode.start_ms) / 60_000)
    return fallback if fallback > 0 else None


def _signal_phrases(episode: Episode) -> list[str]:
    """Human phrases for the signals that moved, strongest first."""
    phrases: list[tuple[float, str]] = []
    for metric, raw in (episode.signals_json or {}).items():
        payload = raw if isinstance(raw, dict) else {}
        delta = signal_delta(payload)
        if delta is None or abs(delta) < 1e-9:
            continue
        up = delta > 0
        if metric == "light":
            minutes = _signal_minutes(payload, episode)
            phrase = "lights on" if up else "lights off"
            if minutes:
                phrase = f"{phrase} {minutes} min"
        elif metric == "sound":
            phrase = "fan noise up" if up else "sound quieted"
        elif metric == "temp":
            phrase = "warmer" if up else "cooler"
        elif metric == "hum":
            phrase = "more humid" if up else "drier"
        elif metric == "press":
            phrase = "pressure up" if up else "pressure down"
        elif metric == "cpu":
            phrase = "load up" if up else "load down"
        elif metric == "cpu_temp":
            phrase = "hotter" if up else "cooler"
        elif metric == "wifi":
            phrase = "wifi stronger" if up else "wifi dropped"
        else:
            phrase = f"{metric.replace('_', ' ')} {'up' if up else 'down'}"
        phrases.append((abs(delta), phrase))
    phrases.sort(key=lambda item: item[0], reverse=True)
    return [phrase for _delta, phrase in phrases[:MAX_SIGNAL_PHRASES]]


def _display_name(pattern: Pattern) -> str:
    name = (pattern.name or "").strip()
    if not name:
        name = pattern.kind.replace("_", " ")
    return name


class ProactiveNotifier:
    """Append at most ``max_per_day`` pattern notes during waking hours."""

    def __init__(
        self,
        db: sqlite3.Connection,
        *,
        user_id: str = LOCAL_USER_ID,
        timezone: str = "UTC",
        max_per_day: int = DEFAULT_MAX_PER_DAY,
        quiet_hours: str | tuple[str, str] = DEFAULT_QUIET_HOURS,
        entity_id: str = PRIMARY_ENTITY_ID,
    ) -> None:
        self.db = db
        self.user_id = user_id
        self.entity_id = entity_id
        self.timezone = timezone
        self.zone = _zone(timezone)
        self.max_per_day = int(max_per_day)
        self.quiet_hours = _quiet_window(quiet_hours)
        self.messages = MessageRepo(db)
        self.conversations = ConversationRepo(db)
        self.sync = SyncRepo(db)
        self.patterns = PatternRepo(db)
        self.episodes = EpisodeRepo(db)

    def notify(
        self,
        pattern: Pattern,
        episode: Episode,
        *,
        now: datetime | None = None,
    ) -> Message | None:
        """Deliver one note, or ``None`` when a gate declines it.

        The caller may already have claimed ``notified_at`` with a conditional
        update (the service does, so overlapping runs cannot double-send); this
        method only records the final instant and fills the message.
        """
        moment = _as_utc(now)
        local = moment.astimezone(self.zone)

        # Re-read both rows: a caller may hold a stale copy from before a
        # rejection/pause, and the stored state is the delivery authority.
        pattern = self.patterns.get(pattern.id) or pattern
        episode = self.episodes.get(episode.id) or episode

        if pattern.status != "named":
            return None
        if episode.status == "rejected":
            return None
        if not should_notify(
            episode.score, episode.quality, pattern.confidence
        ):
            return None
        if _in_quiet_hours(local, self.quiet_hours):
            return None
        if self.max_per_day <= 0:
            return None
        if (
            self._pattern_notified_today(
                pattern.id, local, exclude_episode_id=episode.id
            )
            >= 1
        ):
            return None
        if (
            self._notified_today(local, exclude_episode_id=episode.id)
            >= self.max_per_day
        ):
            return None

        content = self._render(pattern, episode, local)
        iso_now = moment.replace(microsecond=0).isoformat()
        meta = {
            "source": "patterns",
            "kind": "pattern_note",
            "pattern_id": pattern.id,
            "episode_id": episode.id,
        }
        with self.episodes.write_transaction():
            conversation = self.conversations.ensure_conversation(
                self.user_id, self.entity_id
            )
            message = self.messages.append(
                conversation.id,
                self.user_id,
                "assistant",
                content,
                channel="proactive",
                meta=meta,
            )
            self.sync.record_change("message", message.id, "insert", asdict(message))
            self.episodes.mark_notified(episode.id, iso_now)
        return message

    # -- gates -------------------------------------------------------------

    def _notified_today(
        self, local: datetime, *, exclude_episode_id: str | None = None
    ) -> int:
        """Count notes delivered since local midnight, excluding this claim."""
        return self._count_notified(
            local, pattern_id=None, exclude_episode_id=exclude_episode_id
        )

    def _pattern_notified_today(
        self,
        pattern_id: str,
        local: datetime,
        *,
        exclude_episode_id: str | None = None,
    ) -> int:
        """One note per named pattern per local day, per the design."""
        return self._count_notified(
            local,
            pattern_id=pattern_id,
            exclude_episode_id=exclude_episode_id,
        )

    def _count_notified(
        self,
        local: datetime,
        *,
        pattern_id: str | None,
        exclude_episode_id: str | None,
    ) -> int:
        midnight = datetime.combine(
            date(local.year, local.month, local.day), time.min, tzinfo=self.zone
        )
        cutoff = midnight.astimezone(UTC).isoformat()
        clauses = ["notified_at >= ?"]
        params: list[Any] = [cutoff]
        if pattern_id is not None:
            clauses.append("pattern_id = ?")
            params.append(pattern_id)
        if exclude_episode_id is not None:
            # The service claims this episode before calling notify; the claim
            # must not count against its own cap.
            clauses.append("id != ?")
            params.append(exclude_episode_id)
        row = self.db.execute(
            "SELECT COUNT(*) FROM episodes WHERE " + " AND ".join(clauses),
            params,
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def _confirmed_count(self, pattern: Pattern) -> int:
        try:
            row = self.db.execute(
                "SELECT COUNT(*) FROM episodes"
                " WHERE pattern_id = ? AND status = 'confirmed'",
                (pattern.id,),
            ).fetchone()
        except sqlite3.Error:
            return 0
        return int(row[0]) if row is not None else 0

    # -- phrasing ----------------------------------------------------------

    def _render(
        self, pattern: Pattern, episode: Episode, local_now: datetime
    ) -> str:
        name = _display_name(pattern)
        try:
            start = datetime.fromtimestamp(episode.start_ms / 1000, tz=self.zone)
            if start.date() == local_now.date():
                when_text = f"today around {start.strftime('%H:%M')}"
            else:
                # "on Dec 1 around 19:42": a backlog or late-arriving note must
                # name its real local day, never claim it happened today.
                when_text = (
                    f"on {start.strftime('%b')} {start.day}"
                    f" around {start.strftime('%H:%M')}"
                )
        except (OSError, OverflowError, ValueError):
            when_text = "earlier"
        signals = _signal_phrases(episode)
        detail = f" — {', '.join(signals)}" if signals else ""

        confirmed = self._confirmed_count(pattern)
        if confirmed < CONFIRMED_FOR_NATURAL_PHRASING:
            return (
                f"Looks like the {name} pattern happened {when_text}"
                f"{detail}. (Matched your '{name}' pattern.)"
            )
        natural = name[:1].upper() + name[1:]
        return f"{natural} came {when_text}{detail}."


__all__ = ["ProactiveNotifier"]
