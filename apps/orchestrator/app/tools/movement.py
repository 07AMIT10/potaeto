"""Agent-facing movement tools (read-only).

The loop injects ``user_id`` and hides it from the model, so every query is
scoped through :class:`SessionRepo` / :class:`PlaceRepo`: a foreign id is
indistinguishable from a missing one. The archive is silent, and these tools
are the only way movement data reaches a reply -- the system prompt never
carries a walk, a distance, or a route.

Payloads stay compact on purpose. A list row is a pointer, a note is capped, a
split table is bounded, and a route is a *card reference*, never coordinates.
Errors are returned, not raised, so a bad id does not end a turn.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, tzinfo
from datetime import time as dt_time
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.db.repositories.base import fetch_all, fetch_one
from app.db.repositories.movement import PlaceRepo, SessionRepo
from app.movement.settings import movement_settings
from app.movement.types import Session

#: Output caps: a model never needs more than this in one tool result.
LIST_ROW_CAP = 20
NOTE_CHAR_CAP = 400
SPLIT_CAP = 20
#: Weekly trend buckets are bounded the same way the HTTP surface bounds them.
MAX_TREND_WEEKS = 104
#: A local day only counts as active at this much moving time.
ACTIVE_DAY_MOVING_S = 300

#: Enum values surfaced to the model as JSON-schema enums.
MovementStatus = Literal["recorded", "candidate", "dismissed", "all"]
MovementKind = Literal["walk", "run", "other"]
SummaryPeriod = Literal["week", "month", "year", "all"]
TrendMetric = Literal["minutes", "distance", "active_days"]

_STATUSES = ("recorded", "candidate", "dismissed", "all")
_KINDS = ("walk", "run", "other")
_PERIODS = ("week", "month", "year", "all")
_METRICS = ("minutes", "distance", "active_days")


def _error(code: str, message: str) -> dict[str, Any]:
    """Return the stable tool error envelope."""
    return {"ok": False, "error": code, "message": message}


def _cap(text: str, limit: int) -> str:
    """Hard-cap a string, keeping the truncation marker inside the cap."""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _choice(value: str, allowed: tuple[str, ...], field: str) -> str:
    """Validate an enum argument, raising ``ValueError`` for the caller."""
    if value not in allowed:
        raise ValueError(f"{field} must be one of: {', '.join(allowed)}")
    return value


def _date_arg(value: str | None, field: str) -> date | None:
    """Parse an explicit ``YYYY-MM-DD`` range bound."""
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be YYYY-MM-DD") from exc


def _safe_int(value: Any, field: str) -> int:
    """Coerce a model-supplied limit/weeks value, rejecting bools."""
    if isinstance(value, bool):
        # bool is an int subclass; a flag is not a limit. ValueError matches
        # every other argument validation in this module.
        raise ValueError(f"{field} must be an integer")  # noqa: TRY004
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an integer") from exc


def _parse(value: str) -> datetime:
    """Parse a stored ISO-8601 instant as UTC."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso(value: datetime) -> str:
    """Format an instant as second-precision UTC ISO-8601 text."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


def _server_zone() -> tzinfo:
    """The host's local zone, preferring ``TZ`` then ``/etc/localtime``."""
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


def _zone(tz_name: str | None) -> tzinfo:
    """Resolve the grouping zone: argument -> env -> server local zone."""
    candidate = (tz_name or "").strip() or movement_settings().timezone.strip()
    if not candidate:
        return _server_zone()
    try:
        return ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone: {candidate}") from exc


def _local_date(value: datetime, zone: tzinfo) -> date:
    """The instant's calendar date in ``zone``."""
    return value.astimezone(zone).date()


def _local_midnight_utc(day: date, zone: tzinfo) -> datetime:
    """The UTC instant at which ``day`` starts in ``zone``."""
    return datetime.combine(day, dt_time.min, tzinfo=zone).astimezone(UTC)


def _sessions_between(
    db: sqlite3.Connection,
    user_id: str,
    status: str,
    start: date,
    end: date,
    zone: tzinfo,
) -> list[Session]:
    """Load sessions of one status whose local start date is in ``start..end``."""
    start_utc = _local_midnight_utc(start, zone)
    end_utc = _local_midnight_utc(end + timedelta(days=1), zone)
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


def _bounds(
    db: sqlite3.Connection,
    user_id: str,
    period: str,
    zone: tzinfo,
) -> tuple[date, date]:
    """Resolve a period to the explicit local-date range the tool used."""
    today = datetime.now(UTC).astimezone(zone).date()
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
    return min(_local_date(_parse(earliest), zone), today), today


def _summary_block(
    db: sqlite3.Connection,
    user_id: str,
    start: date,
    end: date,
    zone: tzinfo,
) -> dict[str, Any]:
    """Totals over recorded sessions plus a separate candidate count.

    Pending, candidate, and dismissed rows never enter a total. ``candidate``
    rows are only counted so the model can say the Unsure list has something
    waiting when the owner asks about it.
    """
    sessions = _sessions_between(db, user_id, "recorded", start, end, zone)
    candidates = _sessions_between(db, user_id, "candidate", start, end, zone)
    active_days = {
        _local_date(_parse(session.started_at), zone)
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


def _place_map(db: sqlite3.Connection, user_id: str) -> dict[str, str]:
    """Place id -> display name for one owner (coordinates stay in the DB)."""
    return {place.id: place.name for place in PlaceRepo(db).list(user_id)}


def _place_pointer(
    db: sqlite3.Connection, user_id: str, place_id: str | None
) -> dict[str, Any] | None:
    """A place reference by name, never its coordinates."""
    if not place_id:
        return None
    try:
        place = PlaceRepo(db).get(user_id, place_id)
    except LookupError:
        return None
    return {"id": place.id, "name": place.name, "kind": place.kind}


def _kind_word(kind: str) -> str:
    return {"walk": "Walk", "run": "Run"}.get(kind, "Activity")


def _distance_text(distance_m: float) -> str:
    return f"{distance_m / 1000.0:.2f} km"


def _duration_text(moving_s: int) -> str:
    minutes = round(moving_s / 60)
    if minutes < 1:
        return "<1 min"
    return f"{minutes} min"


def _card(session: Session, place_name: str | None) -> dict[str, Any]:
    """Build the chat card reference for one activity (no map data)."""
    title = place_name or session.route_label or _kind_word(session.kind)
    day = _parse(session.started_at).date().isoformat()
    parts = [
        day,
        _distance_text(session.distance_m),
        f"{_duration_text(session.moving_s)} moving",
    ]
    if round(session.duration_s / 60) > round(session.moving_s / 60):
        parts.append(f"{_duration_text(session.duration_s)} elapsed")
    subtitle = " · ".join(parts)
    return {
        "type": "movement_route",
        "activityId": session.id,
        "title": title,
        "subtitle": subtitle,
        "href": f"/movement/session?id={session.id}",
    }


def _split_dict(split) -> dict[str, Any]:
    return {
        "idx": split.idx,
        "distance_m": split.distance_m,
        "duration_s": split.duration_s,
        "avg_hr": split.avg_hr,
        "ascent_m": split.ascent_m,
    }


class MovementTools:
    """Read-only wrapper around the movement repositories for one agent."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.sessions = SessionRepo(conn)
        self.places = PlaceRepo(conn)

    # -- list / get -----------------------------------------------------

    def movement_list(
        self,
        user_id: str,
        from_date: str | None = None,
        to_date: str | None = None,
        kind: MovementKind | None = None,
        place: str | None = None,
        status: MovementStatus = "recorded",
        limit: int = 10,
    ) -> dict[str, Any]:
        """List compact activity rows (id, date, kind, duration, distance, labels)."""
        try:
            status_value = _choice(status, _STATUSES, "status")
            kind_value = None if kind is None else _choice(kind, _KINDS, "kind")
            safe_limit = max(1, min(LIST_ROW_CAP, _safe_int(limit, "limit")))
            place_id = None
            if place and place.strip():
                wanted = place.strip().casefold()
                place_id = next(
                    (
                        row.id
                        for row in self.places.list(user_id)
                        if row.name.casefold() == wanted
                    ),
                    "__no_such_place__",
                )
            sessions = self.sessions.list(
                user_id,
                from_date=from_date,
                to_date=to_date,
                kind=kind_value,
                status=status_value,
                place_id=place_id,
                # ``all`` means every non-pending state; ask for the widest page
                # so filtering pending rows cannot silently shorten a full page.
                limit=100 if status_value == "all" else safe_limit,
            )
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        if status_value == "all":
            sessions = [row for row in sessions if row.status != "pending"]
        sessions = sessions[:safe_limit]
        names = _place_map(self.conn, user_id)
        return {
            "ok": True,
            "activities": [
                {
                    "id": session.id,
                    "date": session.started_at,
                    "kind": session.kind,
                    "duration_s": session.duration_s,
                    "distance_m": session.distance_m,
                    "place": names.get(session.place_id or ""),
                    "route_label": session.route_label,
                    "status": session.status,
                }
                for session in sessions
            ],
            "count": len(sessions),
        }

    def movement_get(self, user_id: str, activity_id: str) -> dict[str, Any]:
        """Fetch one activity with its splits, note, place, and route card.

        Works for any non-pending status. Raw points are never returned.
        """
        try:
            session = self.sessions.get(user_id, activity_id)
        except LookupError:
            return _error("not_found", "activity not found")
        if session.status == "pending":
            return _error("not_found", "activity not found")

        place = _place_pointer(self.conn, user_id, session.place_id)
        counts: dict[str, int] = {}
        for event in self.sessions.list_events(user_id, activity_id):
            counts[event.kind] = counts.get(event.kind, 0) + 1
        splits = self.sessions.list_laps(user_id, activity_id)[:SPLIT_CAP]

        return {
            "ok": True,
            "activity": {
                "id": session.id,
                "kind": session.kind,
                "status": session.status,
                "source": session.source,
                "started_at": session.started_at,
                "ended_at": session.ended_at,
                "duration_s": session.duration_s,
                "moving_s": session.moving_s,
                "distance_m": session.distance_m,
                "ascent_m": session.ascent_m,
                "descent_m": session.descent_m,
                "avg_speed_mps": session.avg_speed_mps,
                "avg_pace_s_km": session.avg_pace_s_km,
                "steps": session.steps,
                "cadence_spm": session.cadence_spm,
                "place": place,
                "route_label": session.route_label,
                "note": _cap(session.note, NOTE_CHAR_CAP),
                "event_flags": counts,
            },
            "splits": [_split_dict(split) for split in splits],
            "cards": [_card(session, None if place is None else place["name"])],
        }

    # -- analytics ------------------------------------------------------

    def movement_summary(
        self,
        user_id: str,
        period: SummaryPeriod = "week",
        tz: str | None = None,
    ) -> dict[str, Any]:
        """Totals for a period with explicit dates and a candidate count."""
        try:
            period_value = _choice(period, _PERIODS, "period")
            zone = _zone(tz)
            start, end = _bounds(self.conn, user_id, period_value, zone)
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        return {
            "ok": True,
            "summary": _summary_block(self.conn, user_id, start, end, zone),
        }

    def movement_compare(
        self,
        user_id: str,
        from_a: str,
        to_a: str,
        from_b: str,
        to_b: str,
        tz: str | None = None,
    ) -> dict[str, Any]:
        """Compare two explicit ranges; deltas are ``B - A``."""
        try:
            zone = _zone(tz)
            start_a = _date_arg(from_a, "from_a")
            end_a = _date_arg(to_a, "to_a")
            start_b = _date_arg(from_b, "from_b")
            end_b = _date_arg(to_b, "to_b")
            if None in (start_a, end_a, start_b, end_b):
                raise ValueError("from and to dates are required")
            if start_a > end_a or start_b > end_b:
                raise ValueError("from must not be after to")
        except ValueError as exc:
            return _error("invalid_argument", str(exc))

        a = _summary_block(self.conn, user_id, start_a, end_a, zone)
        b = _summary_block(self.conn, user_id, start_b, end_b, zone)
        return {
            "ok": True,
            "a": a,
            "b": b,
            "deltas": {
                "sessions": b["sessions"] - a["sessions"],
                "moving_s": b["moving_s"] - a["moving_s"],
                "distance_m": round(b["distance_m"] - a["distance_m"], 3),
                "active_days": b["active_days"] - a["active_days"],
            },
        }

    def movement_trend(
        self,
        user_id: str,
        weeks: int = 12,
        metric: TrendMetric = "minutes",
        tz: str | None = None,
    ) -> dict[str, Any]:
        """Monday-anchored weekly buckets, oldest first, with empty weeks kept."""
        try:
            metric_value = _choice(metric, _METRICS, "metric")
            safe_weeks = max(1, min(MAX_TREND_WEEKS, _safe_int(weeks, "weeks")))
            zone = _zone(tz)
        except ValueError as exc:
            return _error("invalid_argument", str(exc))

        today = datetime.now(UTC).astimezone(zone).date()
        current_monday = today - timedelta(days=today.weekday())
        starts = [
            current_monday - timedelta(days=7 * (safe_weeks - 1 - index))
            for index in range(safe_weeks)
        ]
        sessions = _sessions_between(
            self.conn,
            user_id,
            "recorded",
            starts[0],
            starts[-1] + timedelta(days=6),
            zone,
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
            local = _local_date(_parse(session.started_at), zone)
            bucket = buckets.get(local - timedelta(days=local.weekday()))
            if bucket is None:
                continue
            bucket["sessions"] += 1
            bucket["moving_s"] += session.moving_s
            bucket["distance_m"] += session.distance_m
            if session.moving_s >= ACTIVE_DAY_MOVING_S:
                bucket["active_days"].add(local)

        rows: list[dict[str, Any]] = []
        for start in starts:
            bucket = buckets[start]
            if metric_value == "minutes":
                value = round(bucket["moving_s"] / 60.0, 1)
            elif metric_value == "distance":
                value = round(bucket["distance_m"], 1)
            else:
                value = len(bucket["active_days"])
            rows.append(
                {
                    "start_date": start.isoformat(),
                    "sessions": bucket["sessions"],
                    "moving_s": bucket["moving_s"],
                    "distance_m": bucket["distance_m"],
                    "active_days": len(bucket["active_days"]),
                    "value": value,
                }
            )
        return {"ok": True, "metric": metric_value, "weeks": rows}

    def movement_records(
        self,
        user_id: str,
        kind: MovementKind | None = None,
    ) -> dict[str, Any]:
        """Personal bests with the activity id and date that hold each one."""
        try:
            kind_value = None if kind is None else _choice(kind, _KINDS, "kind")
        except ValueError as exc:
            return _error("invalid_argument", str(exc))

        rows = fetch_all(
            self.conn,
            "SELECT * FROM movement_sessions "
            "WHERE user_id = ? AND status = 'recorded' ORDER BY started_at, id",
            (user_id,),
        )
        sessions = [Session.from_row(row) for row in rows]
        if kind_value is not None:
            sessions = [session for session in sessions if session.kind == kind_value]

        records: list[dict[str, Any]] = []
        if sessions:
            longest = max(sessions, key=lambda session: session.duration_s)
            records.append(
                {
                    "name": "longest_duration",
                    "value": float(longest.duration_s),
                    "unit": "s",
                    "activity_id": longest.id,
                    "started_at": longest.started_at,
                }
            )
            farthest = max(sessions, key=lambda session: session.distance_m)
            records.append(
                {
                    "name": "longest_distance",
                    "value": float(farthest.distance_m),
                    "unit": "m",
                    "activity_id": farthest.id,
                    "started_at": farthest.started_at,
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
                records.append(
                    {
                        "name": "fastest_run_pace",
                        "value": float(fastest.avg_pace_s_km or 0.0),
                        "unit": "s/km",
                        "activity_id": fastest.id,
                        "started_at": fastest.started_at,
                    }
                )
        return {"ok": True, "records": records}

    def movement_places(self, user_id: str) -> dict[str, Any]:
        """Named places with recorded-visit counts (never coordinates)."""
        counts = {
            row["place_id"]: {
                "visits": int(row["visits"]),
                "last_visit": row["last_visit"],
            }
            for row in fetch_all(
                self.conn,
                """
                SELECT place_id, COUNT(*) AS visits, MAX(started_at) AS last_visit
                FROM movement_sessions
                WHERE user_id = ? AND status = 'recorded' AND place_id IS NOT NULL
                GROUP BY place_id
                """,
                (user_id,),
            )
        }
        places = self.places.list(user_id)
        return {
            "ok": True,
            "places": [
                {
                    "id": place.id,
                    "name": place.name,
                    "kind": place.kind,
                    "radius_m": place.radius_m,
                    "visit_count": counts.get(place.id, {}).get("visits", 0),
                    "last_visit": counts.get(place.id, {}).get("last_visit"),
                }
                for place in places
            ],
            "count": len(places),
        }

    def movement_route(self, user_id: str, activity_id: str) -> dict[str, Any]:
        """Return the chat card for one activity; the card carries no map data."""
        try:
            session = self.sessions.get(user_id, activity_id)
        except LookupError:
            return _error("not_found", "activity not found")
        if session.status == "pending":
            return _error("not_found", "activity not found")
        place = _place_pointer(self.conn, user_id, session.place_id)
        return {
            "ok": True,
            "activity_id": session.id,
            "cards": [_card(session, None if place is None else place["name"])],
        }

    def as_tool_map(self) -> dict[str, Callable[..., Any]]:
        """Return the eight read-only movement tool names."""
        names = (
            "movement_list",
            "movement_get",
            "movement_summary",
            "movement_compare",
            "movement_trend",
            "movement_records",
            "movement_places",
            "movement_route",
        )
        return {name: getattr(self, name) for name in names}


__all__ = ["MovementTools"]
