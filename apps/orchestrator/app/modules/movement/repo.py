"""Repositories for the movement archive.

Every read and write is scoped by ``user_id``: a foreign id is indistinguishable
from a missing one (:class:`LookupError`), so an API caller can never confirm
that another user's session or place exists. Deletes follow the feature's
semantics: sessions and places are hard-deleted, and repeating a delete is a
no-op success.

Raw samples are immutable. :meth:`SessionRepo.add_points` is idempotent on
``(session_id, seq)`` so a replayed upload chunk is acknowledged without
duplicating a point or changing any total.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import UTC, date, datetime
from typing import Any

from app.db.repositories.base import BaseRepo, dump_json, new_id
from app.modules.movement.types import (
    Derived,
    Event,
    Place,
    PlannedRoute,
    Point,
    Session,
    Split,
    deg_to_e7,
)

SESSION_KINDS = ("walk", "run", "other")
SESSION_SOURCES = ("auto", "tap", "manual", "import")
SESSION_STATUSES = ("pending", "recorded", "candidate", "dismissed")
PLACE_KINDS = ("place", "home", "park", "trail", "other")
ROUTE_PROFILES = ("foot",)
EVENT_KINDS = (
    "start",
    "pause",
    "resume",
    "stop",
    "gps_gap",
    "auto_start",
    "auto_end",
)

#: Column caps keep one oversized edit from bloating the database. The pipeline
#: and tools stay well under these; the HTTP layer rejects larger bodies.
MAX_NOTE_CHARS = 4_000
MAX_ROUTE_LABEL_CHARS = 300
MAX_PLACE_NAME_CHARS = 300
MAX_LIST_LIMIT = 100
MAX_ROUTE_NAME_CHARS = 80
MAX_ROUTE_WAYPOINTS = 25
MAX_ROUTE_GEOMETRY_POINTS = 50_000
MAX_ROUTE_STEPS = 5_000
MAX_ROUTE_PAYLOAD_BYTES = 5 * 1024 * 1024
#: Complete/recompute must load a whole session (24 h at 1 Hz is 86 400).
MAX_POINTS_LIMIT = 100_000
MAX_RADIUS_M = 100_000

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class _Unset:
    """Sentinel distinguishing "leave the column alone" from "clear it"."""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "UNSET"


_UNSET = _Unset()


def _now() -> str:
    """Return the current UTC instant as ISO-8601 text (second precision)."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def _cap(value: str, limit: int) -> str:
    """Trim a text field to its column cap."""
    return value[:limit]


def _choice(value: str, allowed: tuple[str, ...], field: str) -> str:
    """Validate an enum-like column before SQLite's CHECK constraint sees it."""
    if value not in allowed:
        raise ValueError(f"{field} must be one of: {', '.join(allowed)}")
    return value


def _text(value: str, field: str, cap: int) -> str:
    """Require a non-blank string capped at ``cap`` characters."""
    if not isinstance(value, str):
        # ValueError, not TypeError: every validation failure in this module is
        # a ValueError so the HTTP layer maps it to one 400 path.
        raise ValueError(f"{field} must be text")  # noqa: TRY004
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field} must not be empty")
    return cleaned[:cap]


def _date(value: str, field: str) -> str:
    """Require a ``YYYY-MM-DD`` date string."""
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise ValueError(f"{field} must be YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid date") from exc
    return value


def _timestamp(value: str, field: str) -> str:
    """Require a non-blank ISO-8601 instant and return it unchanged."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required")
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be ISO-8601") from exc
    return value


def _finite(value: Any, field: str) -> float:
    """Coerce a finite number, rejecting bools and NaN/inf."""
    if isinstance(value, bool):
        # ValueError, not TypeError: every validation failure in this module is
        # a ValueError so the HTTP layer maps it to one 400 path.
        raise ValueError(f"{field} must be a number")  # noqa: TRY004
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number")
    return number


def _latitude(value: Any) -> float:
    number = _finite(value, "lat")
    if not -90.0 <= number <= 90.0:
        raise ValueError("lat must be between -90 and 90")
    return number


def _longitude(value: Any) -> float:
    number = _finite(value, "lon")
    if not -180.0 <= number <= 180.0:
        raise ValueError("lon must be between -180 and 180")
    return number


def _route_name(value: Any) -> str:
    """Require a non-blank route name of at most 80 characters."""
    if not isinstance(value, str):
        raise ValueError("name must be text")  # noqa: TRY004 - repository contract
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= MAX_ROUTE_NAME_CHARS:
        raise ValueError(f"name must be between 1 and {MAX_ROUTE_NAME_CHARS} characters")
    return cleaned


def _route_waypoints(value: Any) -> list[dict[str, float]]:
    """Validate ordered ``{lat, lon}`` waypoints and return a clean copy."""
    if not isinstance(value, (list, tuple)) or not 2 <= len(value) <= MAX_ROUTE_WAYPOINTS:
        raise ValueError(f"waypoints must contain between 2 and {MAX_ROUTE_WAYPOINTS} points")
    cleaned: list[dict[str, float]] = []
    for waypoint in value:
        if not isinstance(waypoint, dict) or "lat" not in waypoint or "lon" not in waypoint:
            raise ValueError("each waypoint must contain lat and lon")
        cleaned.append(
            {"lat": _latitude(waypoint["lat"]), "lon": _longitude(waypoint["lon"])}
        )
    return cleaned


def _route_geometry(value: Any) -> dict[str, Any]:
    """Validate a bounded GeoJSON LineString with finite ``[lon, lat]`` pairs."""
    if not isinstance(value, dict) or value.get("type") != "LineString":
        raise ValueError("geometry must be a GeoJSON LineString")
    coordinates = value.get("coordinates")
    if not isinstance(coordinates, (list, tuple)) or not (
        2 <= len(coordinates) <= MAX_ROUTE_GEOMETRY_POINTS
    ):
        raise ValueError(
            f"geometry must have between 2 and {MAX_ROUTE_GEOMETRY_POINTS} positions"
        )
    cleaned: list[list[float]] = []
    for position in coordinates:
        if not isinstance(position, (list, tuple)) or len(position) != 2:
            raise ValueError("geometry positions must be [lon, lat] pairs")
        cleaned.append([_longitude(position[0]), _latitude(position[1])])
    return {"type": "LineString", "coordinates": cleaned}


def _route_steps(value: Any) -> list[dict[str, Any]]:
    """Require a bounded JSON array of instruction objects."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or len(value) > MAX_ROUTE_STEPS:
        raise ValueError(f"steps must contain at most {MAX_ROUTE_STEPS} instructions")
    if any(not isinstance(step, dict) for step in value):
        raise ValueError("each step must be an object")
    return list(value)


def _route_duration(value: Any) -> int:
    """Require an integer duration without coercing floats or booleans."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("duration_s must be a non-negative integer")
    return value


def _route_json(value: Any, field: str) -> str:
    """Serialize strict JSON so NaN/Infinity never reach SQLite's JSON CHECK."""
    try:
        return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must contain valid JSON values") from exc


def _radius(value: Any) -> int:
    if isinstance(value, bool):
        # ValueError, not TypeError: every validation failure in this module is
        # a ValueError so the HTTP layer maps it to one 400 path.
        raise ValueError("radius_m must be a positive integer")  # noqa: TRY004
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("radius_m must be a positive integer") from exc
    if number <= 0 or number > MAX_RADIUS_M:
        raise ValueError(f"radius_m must be between 1 and {MAX_RADIUS_M}")
    return number


def _confidence(value: Any) -> float | None:
    if value is None:
        return None
    number = _finite(value, "confidence")
    if not 0.0 <= number <= 1.0:
        raise ValueError("confidence must be between 0 and 1")
    return number


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres on the WGS-84 mean radius."""
    radius = 6_371_008.8
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = phi2 - phi1
    d_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    )
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


class SessionRepo(BaseRepo):
    """Stores movement sessions and their immutable raw children."""

    table = "movement_sessions"

    def create(
        self,
        user_id: str,
        *,
        kind: str,
        source: str,
        started_at: str,
        ended_at: str,
        tz_offset_min: int,
        device_id: str | None = None,
        status: str = "pending",
        confidence: float | None = None,
        session_id: str | None = None,
    ) -> Session:
        """Insert a session and return it.

        A client-supplied ``session_id`` makes creation idempotent: replaying the
        same envelope returns the existing row unchanged. Derived columns start
        at zero until the pipeline writes them.

        Raises:
            LookupError: if ``session_id`` belongs to another user.
            ValueError: if an enum, timestamp, or confidence value is invalid.
        """
        kind_value = _choice(kind, SESSION_KINDS, "kind")
        source_value = _choice(source, SESSION_SOURCES, "source")
        status_value = _choice(status, SESSION_STATUSES, "status")
        started = _timestamp(started_at, "started_at")
        ended = _timestamp(ended_at, "ended_at")
        confidence_value = _confidence(confidence)

        identifier = session_id or new_id("act")
        now = _now()
        with self.write_transaction():
            # Probe inside the write transaction so two concurrent same-id
            # creates serialize instead of both trying to insert.
            if session_id is not None:
                existing = self._one(
                    "SELECT user_id FROM movement_sessions WHERE id = ?",
                    (session_id,),
                )
                if existing is not None:
                    if existing["user_id"] != user_id:
                        raise LookupError(f"session {session_id!r} not found")
                    return self.get(user_id, session_id)
            try:
                self.conn.execute(
                    """
                    INSERT INTO movement_sessions (
                        id, user_id, kind, source, status, started_at, ended_at,
                        tz_offset_min, duration_s, moving_s, distance_m, ascent_m,
                        descent_m, point_count, confidence, pipeline_ver, device_id,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, 0, ?, '1', ?, ?, ?)
                    """,
                    (
                        identifier,
                        user_id,
                        kind_value,
                        source_value,
                        status_value,
                        started,
                        ended,
                        int(tz_offset_min),
                        confidence_value,
                        device_id,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError:
                # Another connection won the same-id race; return its row.
                if session_id is None:
                    raise
                existing = self._one(
                    "SELECT user_id FROM movement_sessions WHERE id = ?",
                    (session_id,),
                )
                if existing is None or existing["user_id"] != user_id:
                    raise
                return self.get(user_id, session_id)
        return self.get(user_id, identifier)

    def get(self, user_id: str, session_id: str) -> Session:
        """Fetch one session owned by ``user_id``.

        Raises:
            LookupError: if the session is missing or owned by another user.
        """
        row = self._one(
            "SELECT * FROM movement_sessions WHERE id = ? AND user_id = ?",
            (session_id, user_id),
        )
        if row is None:
            raise LookupError(f"session {session_id!r} not found")
        return Session.from_row(row)

    def list(
        self,
        user_id: str,
        *,
        from_date: str | None = None,
        to_date: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        place_id: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Session]:
        """List sessions newest first.

        ``status`` defaults to ``recorded`` so pending captures, candidates, and
        dismissed rows never leak into an unfiltered view. Pass ``status="all"``
        to include every state. Dates are inclusive ``YYYY-MM-DD`` values.
        """
        clauses = ["s.user_id = ?"]
        params: list[Any] = [user_id]

        if status is None:
            clauses.append("s.status = 'recorded'")
        elif status != "all":
            clauses.append("s.status = ?")
            params.append(_choice(status, SESSION_STATUSES, "status"))
        if kind:
            clauses.append("s.kind = ?")
            params.append(_choice(kind, SESSION_KINDS, "kind"))
        if place_id:
            clauses.append("s.place_id = ?")
            params.append(place_id)
        if from_date:
            clauses.append("s.started_at >= ?")
            params.append(_date(from_date, "from_date"))
        if to_date:
            # Exclusive at the next midnight keeps the filter index-friendly and
            # the end date inclusive of its whole day.
            clauses.append("s.started_at < date(?, '+1 day')")
            params.append(_date(to_date, "to_date"))

        join = ""
        if q and q.strip():
            escaped = (
                q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            pattern = f"%{escaped}%"
            join = (
                " LEFT JOIN movement_places p"
                " ON p.id = s.place_id AND p.user_id = s.user_id"
            )
            clauses.append(
                "(s.note LIKE ? ESCAPE '\\' OR s.route_label LIKE ? ESCAPE '\\' "
                "OR p.name LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern])

        safe_limit = max(1, min(MAX_LIST_LIMIT, int(limit)))
        safe_offset = max(0, int(offset))
        params.extend([safe_limit, safe_offset])

        rows = self._all(
            f"""
            SELECT s.* FROM movement_sessions s{join}
            WHERE {' AND '.join(clauses)}
            ORDER BY s.started_at DESC, s.id DESC
            LIMIT ? OFFSET ?
            """,
            params,
        )
        return [Session.from_row(row) for row in rows]

    def update(
        self,
        user_id: str,
        session_id: str,
        *,
        note: str | None = None,
        kind: str | None = None,
        route_label: str | None = None,
        status: str | None = None,
        place_id: str | None | _Unset = _UNSET,
    ) -> Session:
        """Patch the supplied session fields and bump ``updated_at``.

        ``None`` means "leave unchanged". Clearing is explicit: ``note=""`` and
        ``route_label=""`` store an empty string, and ``place_id=""`` removes the
        place. Omitting ``place_id`` (or passing ``None``) keeps it.

        Raises:
            LookupError: if the session or the target place is missing/foreign.
            ValueError: if an enum value is invalid.
        """
        session = self.get(user_id, session_id)
        values: dict[str, Any] = {}

        if note is not None:
            values["note"] = _cap(note, MAX_NOTE_CHARS)
        if kind is not None:
            values["kind"] = _choice(kind, SESSION_KINDS, "kind")
        if route_label is not None:
            values["route_label"] = _cap(route_label, MAX_ROUTE_LABEL_CHARS)
        if status is not None:
            values["status"] = _choice(status, SESSION_STATUSES, "status")
        if not isinstance(place_id, _Unset):
            if place_id == "":
                values["place_id"] = None
            elif place_id is None:
                # ``None`` means "leave unchanged"; only "" clears the place.
                pass
            elif not isinstance(place_id, str):
                raise ValueError("place_id must be text")
            else:
                PlaceRepo(self.conn).get(user_id, place_id)
                values["place_id"] = place_id

        if not values:
            return session

        assignments = [f"{column} = ?" for column in values]
        params = list(values.values())
        assignments.append("updated_at = ?")
        params.append(_now())
        params.extend([session_id, user_id])
        with self.write_transaction():
            self.conn.execute(
                f"UPDATE movement_sessions SET {', '.join(assignments)} "
                "WHERE id = ? AND user_id = ?",
                params,
            )
        return self.get(user_id, session_id)

    def set_derived(self, user_id: str, session_id: str, derived: Derived) -> Session:
        """Write the pipeline's derived numbers without touching user fields.

        ``kind`` and ``status`` are also pipeline outputs (classification and
        outcome), so they are written only when the caller supplies them;
        ``None`` leaves the stored value untouched.

        Raises:
            LookupError: if the session is missing or owned by another user.
            ValueError: if a supplied kind/status is not a known value.
        """
        self.get(user_id, session_id)
        values = {
            "duration_s": int(derived.duration_s),
            "moving_s": int(derived.moving_s),
            "distance_m": float(derived.distance_m),
            "ascent_m": float(derived.ascent_m),
            "descent_m": float(derived.descent_m),
            "avg_speed_mps": derived.avg_speed_mps,
            "avg_pace_s_km": derived.avg_pace_s_km,
            "steps": derived.steps,
            "cadence_spm": derived.cadence_spm,
            "avg_hr": derived.avg_hr,
            "max_hr": derived.max_hr,
            "point_count": int(derived.point_count),
            "confidence": _confidence(derived.confidence),
            "pipeline_ver": str(derived.pipeline_ver),
        }
        if derived.kind is not None:
            values["kind"] = _choice(derived.kind, SESSION_KINDS, "kind")
        if derived.status is not None:
            values["status"] = _choice(derived.status, SESSION_STATUSES, "status")
        assignments = [f"{column} = ?" for column in values]
        params = list(values.values())
        assignments.append("updated_at = ?")
        params.append(_now())
        params.extend([session_id, user_id])
        with self.write_transaction():
            self.conn.execute(
                f"UPDATE movement_sessions SET {', '.join(assignments)} "
                "WHERE id = ? AND user_id = ?",
                params,
            )
        return self.get(user_id, session_id)

    def add_points(
        self,
        user_id: str,
        session_id: str,
        points: list[Point],
        *,
        start_seq: int = 0,
    ) -> int:
        """Insert a chunk of raw samples and return the acknowledged max seq.

        Points are keyed by ``(session_id, seq)``, so re-sending a chunk is a
        no-op. ``point_count`` is refreshed from the table, never incremented, so
        a replay cannot inflate it.

        Raises:
            LookupError: if the session is missing or owned by another user.
        """
        self.get(user_id, session_id)
        if not points:
            return start_seq - 1

        rows = [
            (
                session_id,
                start_seq + index,
                int(point.t_ms),
                point.elapsed_ns,
                deg_to_e7(point.lat),
                deg_to_e7(point.lon),
                point.ele_m,
                point.accuracy_m,
                point.speed_mps,
                point.hr,
                point.cadence_spm,
            )
            for index, point in enumerate(points)
        ]
        with self.write_transaction():
            self.conn.executemany(
                """
                INSERT OR IGNORE INTO movement_samples (
                    session_id, seq, t_ms, elapsed_ns, lat_e7, lon_e7, ele_m,
                    accuracy_m, speed_mps, hr, cadence_spm
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            total = self._scalar(
                "SELECT COUNT(*) FROM movement_samples WHERE session_id = ?",
                (session_id,),
            )
            self.conn.execute(
                """
                UPDATE movement_sessions SET point_count = ?, updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (int(total or 0), _now(), session_id, user_id),
            )
        return start_seq + len(points) - 1

    def list_points(
        self,
        user_id: str,
        session_id: str,
        *,
        stride: int = 1,
        limit: int = MAX_POINTS_LIMIT,
    ) -> list[Point]:
        """Return a session's samples in seq order, optionally decimated.

        A ``stride`` of 2 returns seqs 0, 2, 4, ... -- enough for charts without
        shipping the whole track.

        Raises:
            LookupError: if the session is missing or owned by another user.
        """
        self.get(user_id, session_id)
        safe_stride = max(1, int(stride))
        safe_limit = max(1, min(MAX_POINTS_LIMIT, int(limit)))
        rows = self._all(
            """
            SELECT * FROM movement_samples
            WHERE session_id = ? AND seq % ? = 0
            ORDER BY seq
            LIMIT ?
            """,
            (session_id, safe_stride, safe_limit),
        )
        return [Point.from_row(row) for row in rows]

    def count_points(self, user_id: str, session_id: str) -> int:
        """Count raw samples stored for one owned session."""
        self.get(user_id, session_id)
        value = self._scalar(
            "SELECT COUNT(*) FROM movement_samples WHERE session_id = ?",
            (session_id,),
        )
        return int(value or 0)

    def replace_laps(self, user_id: str, session_id: str, laps: list[Split]) -> None:
        """Replace every derived lap for a session (recompute is a rebuild).

        Raises:
            LookupError: if the session is missing or owned by another user.
        """
        self.get(user_id, session_id)
        rows = [
            (
                session_id,
                int(lap.idx),
                int(lap.start_ms),
                int(lap.end_ms),
                float(lap.distance_m),
                int(lap.duration_s),
                lap.avg_hr,
                float(lap.ascent_m),
            )
            for lap in laps
        ]
        with self.write_transaction():
            self.conn.execute(
                "DELETE FROM movement_laps WHERE session_id = ?", (session_id,)
            )
            self.conn.executemany(
                """
                INSERT INTO movement_laps (
                    session_id, idx, start_ms, end_ms, distance_m, duration_s,
                    avg_hr, ascent_m
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def list_laps(self, user_id: str, session_id: str) -> list[Split]:
        """Return a session's derived splits in lap order."""
        self.get(user_id, session_id)
        rows = self._all(
            "SELECT * FROM movement_laps WHERE session_id = ? ORDER BY idx",
            (session_id,),
        )
        return [Split.from_row(row) for row in rows]

    def add_event(self, user_id: str, session_id: str, event: Event) -> None:
        """Append one timeline event, assigning the next seq under the write lock.

        Raises:
            LookupError: if the session is missing or owned by another user.
            ValueError: if the event kind is unknown.
        """
        self.get(user_id, session_id)
        kind = _choice(event.kind, EVENT_KINDS, "kind")
        with self.write_transaction():
            next_seq = self._scalar(
                "SELECT COALESCE(MAX(seq), -1) + 1 FROM movement_events "
                "WHERE session_id = ?",
                (session_id,),
            )
            self.conn.execute(
                """
                INSERT INTO movement_events (session_id, seq, t_ms, kind, payload_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    int(next_seq or 0),
                    int(event.t_ms),
                    kind,
                    dump_json(event.payload or {}),
                ),
            )

    def list_events(self, user_id: str, session_id: str) -> list[Event]:
        """Return a session's timeline events in seq order."""
        self.get(user_id, session_id)
        rows = self._all(
            "SELECT * FROM movement_events WHERE session_id = ? ORDER BY seq",
            (session_id,),
        )
        return [Event.from_row(row) for row in rows]

    def hard_delete(self, user_id: str, session_id: str) -> None:
        """Delete a session with its samples, events, and laps.

        Repeating the call (or naming a foreign id) is a no-op success.
        """
        with self.write_transaction():
            owned = self._one(
                "SELECT id FROM movement_sessions WHERE id = ? AND user_id = ?",
                (session_id, user_id),
            )
            if owned is None:
                return
            for table in ("movement_samples", "movement_events", "movement_laps"):
                self.conn.execute(
                    f"DELETE FROM {table} WHERE session_id = ?", (session_id,)
                )
            self.conn.execute(
                "DELETE FROM movement_sessions WHERE id = ? AND user_id = ?",
                (session_id, user_id),
            )


class PlaceRepo(BaseRepo):
    """Named places; the only labels the archive applies to a route."""

    table = "movement_places"

    def get(self, user_id: str, place_id: str) -> Place:
        """Fetch one place owned by ``user_id``.

        Raises:
            LookupError: if the place is missing or owned by another user.
        """
        row = self._one(
            "SELECT * FROM movement_places WHERE id = ? AND user_id = ?",
            (place_id, user_id),
        )
        if row is None:
            raise LookupError(f"place {place_id!r} not found")
        return Place.from_row(row)

    def create(
        self,
        user_id: str,
        *,
        name: str,
        lat: float,
        lon: float,
        radius_m: int = 150,
        kind: str = "place",
    ) -> Place:
        """Insert a named place and return it.

        Raises:
            ValueError: if the name is blank or a coordinate/radius/kind is bad.
        """
        clean_name = _text(name, "name", MAX_PLACE_NAME_CHARS)
        latitude = _latitude(lat)
        longitude = _longitude(lon)
        clean_radius = _radius(radius_m)
        clean_kind = _choice(kind, PLACE_KINDS, "kind")
        place_id = new_id("plc")
        now = _now()
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO movement_places (
                    id, user_id, name, lat_e7, lon_e7, radius_m, kind,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    place_id,
                    user_id,
                    clean_name,
                    deg_to_e7(latitude),
                    deg_to_e7(longitude),
                    clean_radius,
                    clean_kind,
                    now,
                    now,
                ),
            )
        return self.get(user_id, place_id)

    def list(self, user_id: str) -> list[Place]:
        """List the user's places by name."""
        rows = self._all(
            """
            SELECT * FROM movement_places
            WHERE user_id = ?
            ORDER BY name COLLATE NOCASE, id
            """,
            (user_id,),
        )
        return [Place.from_row(row) for row in rows]

    def update(
        self,
        user_id: str,
        place_id: str,
        *,
        name: str | None = None,
        lat: float | None = None,
        lon: float | None = None,
        radius_m: int | None = None,
        kind: str | None = None,
    ) -> Place:
        """Patch the supplied place fields and bump ``updated_at``.

        Raises:
            LookupError: if the place is missing or owned by another user.
            ValueError: if a supplied value is invalid.
        """
        place = self.get(user_id, place_id)
        values: dict[str, Any] = {}
        if name is not None:
            values["name"] = _text(name, "name", MAX_PLACE_NAME_CHARS)
        if lat is not None:
            values["lat_e7"] = deg_to_e7(_latitude(lat))
        if lon is not None:
            values["lon_e7"] = deg_to_e7(_longitude(lon))
        if radius_m is not None:
            values["radius_m"] = _radius(radius_m)
        if kind is not None:
            values["kind"] = _choice(kind, PLACE_KINDS, "kind")

        if not values:
            return place

        assignments = [f"{column} = ?" for column in values]
        params = list(values.values())
        assignments.append("updated_at = ?")
        params.append(_now())
        params.extend([place_id, user_id])
        with self.write_transaction():
            self.conn.execute(
                f"UPDATE movement_places SET {', '.join(assignments)} "
                "WHERE id = ? AND user_id = ?",
                params,
            )
        return self.get(user_id, place_id)

    def delete(self, user_id: str, place_id: str) -> None:
        """Hard-delete a place; sessions keep their history with ``place_id`` NULL.

        Repeating the call (or naming a foreign id) is a no-op success.
        """
        with self.write_transaction():
            self.conn.execute(
                """
                UPDATE movement_sessions SET place_id = NULL, updated_at = ?
                WHERE place_id = ? AND user_id = ?
                """,
                (_now(), place_id, user_id),
            )
            self.conn.execute(
                "DELETE FROM movement_places WHERE id = ? AND user_id = ?",
                (place_id, user_id),
            )

    def nearest(self, user_id: str, lat: float, lon: float) -> Place | None:
        """Return the nearest place whose radius contains the point, else ``None``.

        Overlaps resolve to the nearest centre, then to the smaller radius, as
        the design's place-label rule requires. Distance is great-circle.
        """
        latitude = _latitude(lat)
        longitude = _longitude(lon)
        best: Place | None = None
        best_key: tuple[float, int, str] | None = None
        for row in self._all(
            "SELECT * FROM movement_places WHERE user_id = ?", (user_id,)
        ):
            place = Place.from_row(row)
            distance = _haversine_m(latitude, longitude, place.lat, place.lon)
            if distance > place.radius_m:
                continue
            key = (distance, place.radius_m, place.id)
            if best_key is None or key < best_key:
                best, best_key = place, key
        return best


class PlannedRouteRepo(BaseRepo):
    """Saved walking routes; every operation is scoped to the owning user."""

    table = "movement_planned_routes"

    def create(
        self,
        user_id: str,
        *,
        name: str,
        profile: str = "foot",
        waypoints: list[dict[str, Any]],
        geometry: dict[str, Any],
        steps: list[dict[str, Any]] | None = None,
        distance_m: float,
        duration_s: int,
    ) -> PlannedRoute:
        """Validate and insert a planned route, returning the stored row.

        Raises:
            ValueError: if a name, profile, coordinate, metric, or payload is invalid.
        """
        clean_name = _route_name(name)
        clean_profile = _choice(profile, ROUTE_PROFILES, "profile")
        clean_waypoints = _route_waypoints(waypoints)
        clean_geometry = _route_geometry(geometry)
        clean_steps = _route_steps(steps)
        clean_distance = _finite(distance_m, "distance_m")
        if clean_distance < 0:
            raise ValueError("distance_m must be non-negative")
        clean_duration = _route_duration(duration_s)

        waypoints_json = _route_json(clean_waypoints, "waypoints")
        geometry_json = _route_json(clean_geometry, "geometry")
        steps_json = _route_json(clean_steps, "steps")
        payload_bytes = sum(
            len(value.encode("utf-8"))
            for value in (waypoints_json, geometry_json, steps_json)
        )
        if payload_bytes > MAX_ROUTE_PAYLOAD_BYTES:
            raise ValueError(
                f"route payload must not exceed {MAX_ROUTE_PAYLOAD_BYTES} bytes"
            )

        route_id = new_id("rte")
        now = _now()
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO movement_planned_routes (
                    id, user_id, name, profile, waypoints_json, geometry_json,
                    steps_json, distance_m, duration_s, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    route_id,
                    user_id,
                    clean_name,
                    clean_profile,
                    waypoints_json,
                    geometry_json,
                    steps_json,
                    clean_distance,
                    clean_duration,
                    now,
                    now,
                ),
            )
        return self.get(user_id, route_id)

    def get(self, user_id: str, route_id: str) -> PlannedRoute:
        """Fetch one route owned by ``user_id`` or raise ``LookupError``."""
        row = self._one(
            "SELECT * FROM movement_planned_routes WHERE id = ? AND user_id = ?",
            (route_id, user_id),
        )
        if row is None:
            raise LookupError(f"planned route {route_id!r} not found")
        return PlannedRoute.from_row(row)

    def list(self, user_id: str, *, limit: int = 50) -> list[PlannedRoute]:
        """List the user's routes newest first, capped at 100 rows."""
        safe_limit = max(1, min(MAX_LIST_LIMIT, int(limit)))
        rows = self._all(
            """
            SELECT * FROM movement_planned_routes
            WHERE user_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (user_id, safe_limit),
        )
        return [PlannedRoute.from_row(row) for row in rows]

    def rename(self, user_id: str, route_id: str, name: str) -> PlannedRoute:
        """Rename an owned route and bump ``updated_at``."""
        self.get(user_id, route_id)
        clean_name = _route_name(name)
        with self.write_transaction():
            self.conn.execute(
                "UPDATE movement_planned_routes SET name = ?, updated_at = ? "
                "WHERE id = ? AND user_id = ?",
                (clean_name, _now(), route_id, user_id),
            )
        return self.get(user_id, route_id)

    def delete(self, user_id: str, route_id: str) -> None:
        """Hard-delete an owned route; missing and foreign ids are no-ops."""
        with self.write_transaction():
            self.conn.execute(
                "DELETE FROM movement_planned_routes WHERE id = ? AND user_id = ?",
                (route_id, user_id),
            )


__all__ = [
    "EVENT_KINDS",
    "MAX_ROUTE_GEOMETRY_POINTS",
    "MAX_ROUTE_NAME_CHARS",
    "MAX_ROUTE_PAYLOAD_BYTES",
    "MAX_ROUTE_STEPS",
    "MAX_ROUTE_WAYPOINTS",
    "PLACE_KINDS",
    "ROUTE_PROFILES",
    "SESSION_KINDS",
    "SESSION_SOURCES",
    "SESSION_STATUSES",
    "PlaceRepo",
    "PlannedRouteRepo",
    "SessionRepo",
]
