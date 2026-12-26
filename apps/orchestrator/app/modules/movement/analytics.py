"""Shared movement analytics: local-day windows, summaries, and records.

``app/api/movement.py`` (the HTTP surface) and ``app/tools/movement.py`` (the
chat tools) must agree on totals and date grouping, so the timezone resolution
and every local-day window live here exactly once. Both layers wrap
:func:`resolve_zone` in their own error type; everything else is used as-is.

All comparisons are on real ``ZoneInfo`` local days — never fixed offsets — so
a session that started before or after a DST change still lands on the local
calendar day its owner lived through.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, date, datetime, timedelta, tzinfo
from datetime import time as dt_time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.db.repositories.base import fetch_all, fetch_one
from app.modules.movement.settings import movement_settings
from app.modules.movement.types import Session

#: A local day only counts as active at this much moving time.
ACTIVE_DAY_MOVING_S = 300
#: The weekly trend never builds more than two years of buckets.
MAX_TREND_WEEKS = 104


def _utc(value: datetime) -> datetime:
    """Normalize a datetime to UTC, treating a naive value as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse(value: str) -> datetime:
    """Parse a stored ISO-8601 instant as UTC."""
    return _utc(datetime.fromisoformat(value))


def _iso(value: datetime) -> str:
    """Format an instant as second-precision UTC ISO-8601 text."""
    return _utc(value).isoformat(timespec="seconds")


def server_zone() -> tzinfo:
    """The host's local zone, preferring ``TZ`` then ``/etc/localtime``.

    ``datetime.now().astimezone().tzinfo`` collapses to a fixed offset, which
    would group historical sessions on the wrong local day across a DST change.
    Reading the real zone keeps date grouping stable for any date.
    """
    candidate = os.getenv("TZ", "").strip().lstrip(":")
    if candidate:
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    try:
        with open("/etc/localtime", "rb") as handle:
            return ZoneInfo.from_file(handle)
    except (OSError, ValueError):
        return datetime.now().astimezone().tzinfo or UTC


def resolve_zone(tz_name: str | None) -> tzinfo:
    """Resolve the grouping zone: argument, ``POTAETO_MOVEMENT_TZ``, host.

    Raises:
        ValueError: if the requested zone is not a known IANA zone.
    """
    candidate = (tz_name or "").strip() or movement_settings().timezone.strip()
    if not candidate:
        return server_zone()
    try:
        return ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone: {candidate}") from exc


def local_date(value: datetime, zone: tzinfo) -> date:
    """The instant's calendar date in ``zone`` (a naive value reads as UTC)."""
    return _utc(value).astimezone(zone).date()


def local_midnight_utc(day: date, zone: tzinfo) -> datetime:
    """The UTC instant at which ``day`` starts in ``zone``."""
    return datetime.combine(day, dt_time.min, tzinfo=zone).astimezone(UTC)


def sessions_between(
    db: sqlite3.Connection,
    user_id: str,
    status: str,
    start: date,
    end: date,
    zone: tzinfo,
) -> list[Session]:
    """Load sessions of one status whose local start date is in ``start..end``."""
    start_utc = local_midnight_utc(start, zone)
    end_utc = local_midnight_utc(end + timedelta(days=1), zone)
    rows = fetch_all(
        db,
        """
        SELECT * FROM movement_sessions
        WHERE user_id = ? AND status = ? AND started_at >= ? AND started_at < ?
        ORDER BY started_at, id
        """,
        (user_id, status, _iso(start_utc), _iso(end_utc)),
    )
    return [Session.from_row(row) for row in rows]


def summary_bounds(
    db: sqlite3.Connection,
    user_id: str,
    period: str,
    zone: tzinfo,
    *,
    from_date: date | None = None,
    to_date: date | None = None,
) -> tuple[date, date]:
    """Resolve an explicit range, else the period's range in ``zone``.

    ``week`` is the owner's local Monday-through-Sunday, ``month`` and ``year``
    follow the local calendar, and ``all`` runs from the first recorded or
    candidate session through today.

    Raises:
        ValueError: if an explicit range runs backwards.
    """
    today = datetime.now(UTC).astimezone(zone).date()
    if from_date is not None or to_date is not None:
        start = from_date or to_date or today
        end = to_date or from_date or today
        if start > end:
            raise ValueError("from must not be after to")
        return start, end
    if period == "week":
        start = today - timedelta(days=today.weekday())
        return start, start + timedelta(days=6)
    if period == "month":
        start = today.replace(day=1)
        next_month = (start + timedelta(days=32)).replace(day=1)
        return start, next_month - timedelta(days=1)
    if period == "year":
        return today.replace(month=1, day=1), today.replace(month=12, day=31)
    row = fetch_one(
        db,
        "SELECT MIN(started_at) FROM movement_sessions "
        "WHERE user_id = ? AND status IN ('recorded', 'candidate')",
        (user_id,),
    )
    earliest = None if row is None else row[0]
    if earliest is None:
        return today, today
    return min(local_date(_parse(earliest), zone), today), today


def summary_block(
    db: sqlite3.Connection,
    user_id: str,
    start: date,
    end: date,
    zone: tzinfo,
) -> dict[str, Any]:
    """Totals over recorded sessions in ``start..end`` plus a candidate count.

    Pending and dismissed rows never count; ``candidate`` rows are reported
    separately so the archive can show the Unsure inbox is not empty. The
    average fields are a tool-layer convenience the HTTP response ignores.
    """
    sessions = sessions_between(db, user_id, "recorded", start, end, zone)
    candidates = sessions_between(db, user_id, "candidate", start, end, zone)
    active_days = {
        local_date(_parse(session.started_at), zone)
        for session in sessions
        if session.moving_s >= ACTIVE_DAY_MOVING_S
    }
    longest = (
        max(sessions, key=lambda session: (session.moving_s, session.distance_m))
        if sessions
        else None
    )
    moving_s = sum(session.moving_s for session in sessions)
    distance_m = sum(session.distance_m for session in sessions)
    count = len(sessions)
    return {
        "from_date": start.isoformat(),
        "to_date": end.isoformat(),
        "sessions": count,
        "active_days": len(active_days),
        "moving_s": moving_s,
        "distance_m": distance_m,
        "avg_moving_s": round(moving_s / count) if count else 0,
        "avg_distance_m": round(distance_m / count, 1) if count else 0.0,
        "longest": None
        if longest is None
        else {
            "activity_id": longest.id,
            "started_at": longest.started_at,
            "moving_s": longest.moving_s,
            "distance_m": longest.distance_m,
        },
        "candidate_count": len(candidates),
    }


def week_starts(zone: tzinfo, weeks: int) -> list[date]:
    """Monday-anchored start dates for the last ``weeks`` weeks, oldest first."""
    today = datetime.now(UTC).astimezone(zone).date()
    current_monday = today - timedelta(days=today.weekday())
    return [
        current_monday - timedelta(days=7 * (weeks - 1 - index))
        for index in range(weeks)
    ]


def weekly_buckets(
    db: sqlite3.Connection,
    user_id: str,
    starts: list[date],
    zone: tzinfo,
) -> dict[date, dict[str, Any]]:
    """Monday-anchored buckets keyed by each start date, empty weeks included."""
    sessions = sessions_between(
        db, user_id, "recorded", starts[0], starts[-1] + timedelta(days=6), zone
    )
    buckets: dict[date, dict[str, Any]] = {
        start: {
            "sessions": 0,
            "moving_s": 0,
            "distance_m": 0.0,
            "active_days": set(),
        }
        for start in starts
    }
    for session in sessions:
        local = local_date(_parse(session.started_at), zone)
        bucket = buckets.get(local - timedelta(days=local.weekday()))
        if bucket is None:
            continue
        bucket["sessions"] += 1
        bucket["moving_s"] += session.moving_s
        bucket["distance_m"] += session.distance_m
        if session.moving_s >= ACTIVE_DAY_MOVING_S:
            bucket["active_days"].add(local)
    return buckets


def personal_records(
    db: sqlite3.Connection,
    user_id: str,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """The personal-best set as plain entries (missing categories are omitted).

    Only ``recorded`` rows count. ``kind`` narrows the pool to one activity;
    the fastest-run-pace entry needs at least a 1 km run with a stored pace.
    """
    rows = fetch_all(
        db,
        "SELECT * FROM movement_sessions "
        "WHERE user_id = ? AND status = 'recorded' ORDER BY started_at, id",
        (user_id,),
    )
    sessions = [Session.from_row(row) for row in rows]
    if kind is not None:
        sessions = [session for session in sessions if session.kind == kind]

    entries: list[dict[str, Any]] = []
    if sessions:
        longest_time = max(sessions, key=lambda session: session.duration_s)
        entries.append(
            {
                "name": "longest_duration",
                "value": float(longest_time.duration_s),
                "unit": "s",
                "activity_id": longest_time.id,
                "started_at": longest_time.started_at,
            }
        )
        longest_distance = max(sessions, key=lambda session: session.distance_m)
        entries.append(
            {
                "name": "longest_distance",
                "value": float(longest_distance.distance_m),
                "unit": "m",
                "activity_id": longest_distance.id,
                "started_at": longest_distance.started_at,
            }
        )
        runs = [
            session
            for session in sessions
            if session.kind == "run"
            and session.distance_m >= 1_000.0
            and session.avg_pace_s_km is not None
        ]
        if runs:
            fastest = min(runs, key=lambda session: session.avg_pace_s_km or 0.0)
            entries.append(
                {
                    "name": "fastest_run_pace",
                    "value": float(fastest.avg_pace_s_km or 0.0),
                    "unit": "s/km",
                    "activity_id": fastest.id,
                    "started_at": fastest.started_at,
                }
            )
    return entries


__all__ = [
    "ACTIVE_DAY_MOVING_S",
    "MAX_TREND_WEEKS",
    "local_date",
    "local_midnight_utc",
    "personal_records",
    "resolve_zone",
    "server_zone",
    "sessions_between",
    "summary_block",
    "summary_bounds",
    "week_starts",
    "weekly_buckets",
]
