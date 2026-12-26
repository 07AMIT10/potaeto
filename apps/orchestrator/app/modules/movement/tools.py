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

import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime, tzinfo
from typing import Any, Literal

from app.db.repositories.base import fetch_all
from app.modules.movement.repo import PlaceRepo, SessionRepo
from app.modules.movement import analytics
from app.modules.movement.types import Session

#: Output caps: a model never needs more than this in one tool result.
LIST_ROW_CAP = 20
NOTE_CHAR_CAP = 400
SPLIT_CAP = 20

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


def _zone(tz_name: str | None) -> tzinfo:
    """Resolve the grouping zone: argument -> env -> server local zone.

    The shared analytics module raises ``ValueError`` for an unknown zone,
    which is this module's own argument-error contract.
    """
    return analytics.resolve_zone(tz_name)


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
            start, end = analytics.summary_bounds(self.conn, user_id, period_value, zone)
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        return {
            "ok": True,
            "summary": analytics.summary_block(self.conn, user_id, start, end, zone),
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

        a = analytics.summary_block(self.conn, user_id, start_a, end_a, zone)
        b = analytics.summary_block(self.conn, user_id, start_b, end_b, zone)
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
            safe_weeks = max(
                1, min(analytics.MAX_TREND_WEEKS, _safe_int(weeks, "weeks"))
            )
            zone = _zone(tz)
        except ValueError as exc:
            return _error("invalid_argument", str(exc))

        starts = analytics.week_starts(zone, safe_weeks)
        buckets = analytics.weekly_buckets(self.conn, user_id, starts, zone)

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
        return {
            "ok": True,
            "records": analytics.personal_records(
                self.conn, user_id, kind=kind_value
            ),
        }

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
