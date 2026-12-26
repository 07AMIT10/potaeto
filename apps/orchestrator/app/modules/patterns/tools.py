"""Agent-facing awareness and pattern tools.

``pattern_name`` is the chat teaching path: the user explains a recurring event
("the cleaner comes around 7") and the tool links the best recent episode to a
named pattern. It never invents an episode or a signature: when nothing fits
the window it returns ``ok: false`` so the model can say it will watch instead.

``awareness_context`` returns the same snapshot the prompt summary is built
from, with detail the compact summary omits. ``patterns_detect`` and
``patterns_daily`` are the scheduled-job entry points; both run the real
detector with notifications enabled and return a small JSON summary.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from datetime import time as clock_time
from typing import Any
from zoneinfo import ZoneInfo

from app.modules.patterns.repo import (
    Episode,
    EpisodeRepo,
    Pattern,
    PatternRepo,
)
from app.modules.patterns.common import signal_delta, zone_or_utc
from app.modules.patterns.context import build_awareness_context
from app.modules.patterns.detect import EpisodeDraft
from app.modules.patterns.match import score_episode
from app.modules.patterns.service import (
    DetectionBusy,
    DetectionUnavailable,
    PatternService,
)

logger = logging.getLogger(__name__)

MINUTE_MS = 60_000
HOUR_MS = 3_600_000
DAY_MS = 86_400_000

#: The chat default: "the cleaner came an hour ago" still resolves.
DEFAULT_NAMING_WINDOW_HOURS = 6

#: Below this quality there is not enough clean evidence to derive a signature.
MIN_NAMING_QUALITY = 0.5

#: A candidate already describing this episode is named instead of duplicated.
MATCH_LINK_SCORE = 0.6

_RELATIVE_WINDOW = re.compile(r"^(\d+)\s*([hd])$")
_CLOCK_RANGE = re.compile(
    r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})"
)


def _zone(name: str | None) -> ZoneInfo:
    return zone_or_utc(name)


def _error(reason: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "reason": reason, **extra}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _window_bounds(
    window: str | None, *, now: datetime, zone: ZoneInfo
) -> tuple[int, int]:
    """Resolve a natural-language window to an inclusive epoch-ms range.

    Supported forms: ``2h``, ``3d``, ``today``, ``today 19:00-21:00`` and
    ``19:00-21:00``. Anything unrecognized falls back to the last six hours
    instead of failing the turn.
    """
    now_ms = int(now.timestamp() * 1000)
    text = (window or "").strip().lower()
    if not text:
        return now_ms - DEFAULT_NAMING_WINDOW_HOURS * HOUR_MS, now_ms

    relative = _RELATIVE_WINDOW.match(text)
    if relative:
        amount = max(1, int(relative.group(1)))
        span = amount * (HOUR_MS if relative.group(2) == "h" else DAY_MS)
        return now_ms - span, now_ms

    local_now = now.astimezone(zone)
    midnight = datetime.combine(local_now.date(), clock_time.min, tzinfo=zone)
    if text == "today":
        return int(midnight.timestamp() * 1000), now_ms

    match = _CLOCK_RANGE.search(text)
    if match:
        start_hour, start_minute, end_hour, end_minute = (
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
            int(match.group(4)),
        )
        if (
            0 <= start_hour <= 23
            and 0 <= end_hour <= 23
            and 0 <= start_minute <= 59
            and 0 <= end_minute <= 59
        ):
            start = midnight.replace(hour=start_hour, minute=start_minute)
            end = midnight.replace(hour=end_hour, minute=end_minute)
            if end <= start:
                end += timedelta(days=1)
            return (
                int(start.timestamp() * 1000),
                min(now_ms, int(end.timestamp() * 1000)),
            )

    return now_ms - DEFAULT_NAMING_WINDOW_HOURS * HOUR_MS, now_ms


def _draft_from_episode(episode: Episode) -> EpisodeDraft:
    """Convert a stored episode into the matcher's pure draft shape."""
    return EpisodeDraft(
        scope=episode.scope,
        kind=episode.kind,
        start_ms=episode.start_ms,
        end_ms=episode.end_ms,
        signals={
            metric: dict(payload)
            for metric, payload in (episode.signals_json or {}).items()
            if isinstance(payload, dict)
        },
        evidence=episode.evidence_json or {},
        score=episode.score,
        quality=episode.quality,
        dedupe_key=episode.dedupe_key,
    )


def _signature_from_episode(
    episode: Episode, *, timezone: str, zone: ZoneInfo
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build a one-variant signature and schedule from a single occurrence.

    Weekdays are deliberately omitted: one observation makes no weekday claim,
    so the pattern still matches on other days (full weekday credit).
    """
    duration_s = max(1, round((episode.end_ms - episode.start_ms) / 1000))
    offset_metrics: list[tuple[float, str, dict[str, Any]]] = []
    for metric, raw in (episode.signals_json or {}).items():
        payload = raw if isinstance(raw, dict) else {}
        delta = signal_delta(payload) or 0.0
        start = payload.get("start_ms", episode.start_ms)
        end = payload.get("end_ms", episode.end_ms)
        try:
            signal_duration = max(1, round((float(end) - float(start)) / 1000))
        except (TypeError, ValueError):
            signal_duration = duration_s
        try:
            offset = float(start) - episode.start_ms
        except (TypeError, ValueError):
            offset = 0.0
        entry = {
            "metric": metric,
            "direction": "down" if delta < 0 else "up",
            "delta": round(abs(delta), 4),
            "min_duration_s": signal_duration,
            "required": True,
        }
        offset_metrics.append((offset, metric, entry))

    offset_metrics.sort(key=lambda item: (item[0], item[1]))
    signals = [entry for _offset, _metric, entry in offset_metrics]
    order = [metric for _offset, metric, _entry in offset_metrics]
    local_start = datetime.fromtimestamp(episode.start_ms / 1000, tz=zone)
    variant: dict[str, Any] = {
        "signals": signals,
        "order": order,
        "duration": {
            "median_s": duration_s,
            "p25_s": duration_s,
            "p75_s": duration_s,
        },
        "time_of_day": {
            "median_local": local_start.strftime("%H:%M"),
            "mad_min": 0.0,
        },
    }
    schedule = {
        "timezone": timezone,
        "days": "mixed",
        "jitter_min": 0.0,
        "typical_duration_min": round(duration_s / 60, 1),
        "coverage": 1.0,
    }
    return {"version": 1, "variants": [variant]}, schedule


class PatternTools:
    """The four awareness tools, bound to one connection and service."""

    def __init__(
        self,
        db: sqlite3.Connection,
        service: PatternService | None = None,
        *,
        timezone: str | None = None,
    ) -> None:
        self.db = db
        self.service = service or PatternService(db, timezone=timezone)
        self.timezone = timezone or self.service.timezone
        self.zone = _zone(self.timezone)
        self.patterns = PatternRepo(db)
        self.episodes = EpisodeRepo(db)

    # -- teaching ----------------------------------------------------------

    def pattern_name(
        self, name: str, window: str | None = None, notes: str = ""
    ) -> dict[str, Any]:
        """Name a recurring event the user just explained.

        Finds the best recent episode in ``window`` (default six hours), names
        a matching candidate or creates a named pattern from the episode's
        signature, links the occurrence, and returns a one-line confirmation.
        """
        cleaned = (name or "").strip()
        if not cleaned:
            return _error("name is required")

        now = datetime.now(UTC)
        since_ms, until_ms = _window_bounds(window, now=now, zone=self.zone)
        candidates = [
            episode
            for episode in self.episodes.list_recent(
                limit=100, since_ms=since_ms
            )
            if episode.status != "rejected"
            and episode.start_ms <= until_ms
            and episode.end_ms >= since_ms
        ]
        if not candidates:
            return _error("no episode in that window")

        best = max(
            candidates,
            key=lambda episode: (
                episode.quality,
                episode.score,
                episode.start_ms,
            ),
        )
        if best.quality < MIN_NAMING_QUALITY:
            return _error(
                "episode quality is too low to learn a pattern",
                episode_id=best.id,
                quality=best.quality,
            )

        if best.pattern_id:
            linked = self.patterns.get(best.pattern_id)
            if linked is not None and linked.status == "named":
                local_start = datetime.fromtimestamp(
                    best.start_ms / 1000, tz=self.zone
                )
                return {
                    "ok": True,
                    "pattern_id": linked.id,
                    "created": False,
                    "episode_id": best.id,
                    "name": linked.name,
                    "message": (
                        f"That episode is already part of '{linked.name or linked.kind}'"
                        f" ({local_start:%H:%M}); I left the pattern as it was."
                    ),
                }

        draft = _draft_from_episode(best)
        matched = self._best_candidate(draft)
        if matched is not None:
            pattern = self.service.name_pattern(matched.id, cleaned, notes)
            created = False
        else:
            pattern = self._create_named(best, cleaned, notes)
            created = True

        self._link(pattern, best)
        local_start = datetime.fromtimestamp(best.start_ms / 1000, tz=self.zone)
        return {
            "ok": True,
            "pattern_id": pattern.id,
            "created": created,
            "episode_id": best.id,
            "name": pattern.name,
            "message": (
                f"Saved '{cleaned}' from the {local_start:%H:%M} episode; "
                "I'll recognise it next time."
            ),
        }

    def _best_candidate(self, draft: EpisodeDraft) -> Pattern | None:
        best: Pattern | None = None
        best_score = 0.0
        for candidate in self.patterns.list(status="candidate"):
            try:
                score = float(
                    score_episode(candidate, draft, timezone=self.timezone)
                )
            except (TypeError, ValueError):
                continue
            if score > best_score:
                best, best_score = candidate, score
        if best is None or best_score < MATCH_LINK_SCORE:
            return None
        return best

    def _create_named(
        self, episode: Episode, name: str, notes: str
    ) -> Pattern:
        signature, schedule = _signature_from_episode(
            episode, timezone=self.timezone, zone=self.zone
        )
        dedupe_key = f"named:{episode.dedupe_key}"
        existing = next(
            (
                pattern
                for pattern in self.patterns.list()
                if pattern.dedupe_key == dedupe_key
            ),
            None,
        )
        if existing is not None:
            return self.service.name_pattern(existing.id, name, notes)
        return self.patterns.create(
            scope=episode.scope,
            kind=episode.kind,
            status="named",
            name=name,
            signature_json=signature,
            schedule_json=schedule,
            confidence=0.5,
            occurrence_count=1,
            first_seen_ms=episode.start_ms,
            last_seen_ms=episode.start_ms,
            created_by="user",
            notes=notes,
            dedupe_key=dedupe_key,
        )

    def _link(self, pattern: Pattern, episode: Episode) -> None:
        if episode.pattern_id == pattern.id:
            return
        with self.episodes.write_transaction():
            self.db.execute(
                "UPDATE episodes SET pattern_id = ? WHERE id = ?",
                (pattern.id, episode.id),
            )

    # -- context -----------------------------------------------------------

    def awareness_context(self, window: str = "24h") -> dict[str, Any]:
        """Return the detailed awareness snapshot for ``window``."""
        hours = 24
        match = _RELATIVE_WINDOW.match((window or "").strip().lower())
        if match:
            amount = max(1, int(match.group(1)))
            hours = amount if match.group(2) == "h" else amount * 24
        return build_awareness_context(
            self.db,
            telemetry_db_path=self.service.telemetry_db_path,
            host_db_path=self.service.host_db_path,
            window_hours=hours,
            timezone=self.timezone,
        )

    # -- scheduled job entry points ----------------------------------------

    async def patterns_detect(self) -> dict[str, Any]:
        """Run detection and matching now, delivering eligible notes.

        Detection reads two stores and can touch thousands of rows, so the tool
        is a coroutine that runs the service in a worker thread. A workflow or
        the chat loop keeps serving requests while the scan runs.
        """
        return await self._run_detection("detect")

    async def patterns_daily(self) -> dict[str, Any]:
        """Daily sweep over the same detector; the window already covers a day."""
        return await self._run_detection("daily")

    async def _run_detection(self, label: str) -> dict[str, Any]:
        try:
            counts = await asyncio.to_thread(
                self.service.run_detection, notify=True
            )
        except DetectionBusy as exc:
            return _error(str(exc), run=label)
        except DetectionUnavailable as exc:
            return _error(str(exc), run=label)
        except sqlite3.Error as exc:
            logger.warning("patterns %s run failed: %s", label, exc)
            return _error(f"telemetry store unavailable: {exc}", run=label)
        return {"ok": True, "run": label, **counts}

    def as_tool_map(self) -> dict[str, Any]:
        """Return the tool names mapped to their callables."""
        return {
            "pattern_name": self.pattern_name,
            "awareness_context": self.awareness_context,
            "patterns_detect": self.patterns_detect,
            "patterns_daily": self.patterns_daily,
        }


__all__ = ["PatternTools"]
