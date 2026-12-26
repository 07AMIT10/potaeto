"""Typed values for the movement ledger.

Raw coordinates are stored as integers (degrees x 1e7) but every boundary --
repository, pipeline, tools -- speaks decimal degrees. The conversion helpers
live here so the rule stays in one place.

Nothing in this module touches the database; it only shapes rows into the
frozen values the rest of the feature passes around.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

#: Degrees -> integer scaling used by the `lat_e7` / `lon_e7` columns.
E7_SCALE = 10_000_000


def deg_to_e7(value: float) -> int:
    """Convert decimal degrees to the integer storage form (degrees x 1e7)."""
    return round(float(value) * E7_SCALE)


def e7_to_deg(value: int) -> float:
    """Convert the integer storage form back to decimal degrees."""
    return int(value) / E7_SCALE


@dataclass(frozen=True)
class Point:
    """One raw GPS sample; the immutable record of a track."""

    t_ms: int
    lat: float
    lon: float
    ele_m: float | None = None
    accuracy_m: float | None = None
    speed_mps: float | None = None
    hr: int | None = None
    cadence_spm: float | None = None
    elapsed_ns: int | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Point:
        """Build a point from a ``movement_samples`` row."""
        data = dict(row)
        return cls(
            t_ms=int(data["t_ms"]),
            lat=e7_to_deg(data["lat_e7"]),
            lon=e7_to_deg(data["lon_e7"]),
            ele_m=data["ele_m"],
            accuracy_m=data["accuracy_m"],
            speed_mps=data["speed_mps"],
            hr=data["hr"],
            cadence_spm=data["cadence_spm"],
            elapsed_ns=data["elapsed_ns"],
        )


@dataclass(frozen=True)
class Event:
    """One timeline event (start, pause, gps gap, ...) with an optional payload."""

    t_ms: int
    kind: str
    payload: dict[str, Any] | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Event:
        """Build an event from a ``movement_events`` row, decoding its payload."""
        data = dict(row)
        raw = data.get("payload_json") or "{}"
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            decoded = {}
        payload = decoded if isinstance(decoded, dict) else {}
        return cls(t_ms=int(data["t_ms"]), kind=data["kind"], payload=payload)


@dataclass(frozen=True)
class Split:
    """One derived lap / split; rebuilt by the pipeline on recompute."""

    idx: int
    start_ms: int
    end_ms: int
    distance_m: float
    duration_s: int
    avg_hr: int | None = None
    ascent_m: float = 0.0

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Split:
        """Build a split from a ``movement_laps`` row."""
        data = dict(row)
        return cls(
            idx=int(data["idx"]),
            start_ms=int(data["start_ms"]),
            end_ms=int(data["end_ms"]),
            distance_m=float(data["distance_m"]),
            duration_s=int(data["duration_s"]),
            avg_hr=data["avg_hr"],
            ascent_m=float(data["ascent_m"]),
        )


@dataclass(frozen=True)
class Derived:
    """The recomputable numbers the metrics pipeline writes onto a session.

    ``kind`` and ``status`` are also pipeline outputs; ``None`` means "leave the
    stored value alone" (for example, recompute never overturns a manual
    dismissal).
    """

    duration_s: int = 0
    moving_s: int = 0
    distance_m: float = 0.0
    ascent_m: float = 0.0
    descent_m: float = 0.0
    avg_speed_mps: float | None = None
    avg_pace_s_km: float | None = None
    steps: int | None = None
    cadence_spm: float | None = None
    avg_hr: int | None = None
    max_hr: int | None = None
    point_count: int = 0
    confidence: float | None = None
    pipeline_ver: str = "1"
    kind: str | None = None
    status: str | None = None
    #: Derived laps, rebuilt together with the columns above. Not a database
    #: field: callers write these through ``SessionRepo.replace_laps``.
    laps: list[Split] = field(default_factory=list)


@dataclass(frozen=True)
class Session:
    """One movement session row, with every column the ledger stores."""

    id: str
    user_id: str
    kind: str
    source: str
    status: str
    started_at: str
    ended_at: str
    tz_offset_min: int
    duration_s: int
    moving_s: int
    distance_m: float
    ascent_m: float
    descent_m: float
    avg_speed_mps: float | None
    avg_pace_s_km: float | None
    steps: int | None
    cadence_spm: float | None
    avg_hr: int | None
    max_hr: int | None
    point_count: int
    confidence: float | None
    place_id: str | None
    route_label: str
    note: str
    pipeline_ver: str
    raw_sha256: str | None
    raw_format: str | None
    device_id: str | None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Session:
        """Build a session from a ``movement_sessions`` row."""
        return cls(**dict(row))


@dataclass(frozen=True)
class Place:
    """One named place; coordinates are decimal degrees at this boundary."""

    id: str
    user_id: str
    name: str
    lat: float
    lon: float
    radius_m: int
    kind: str
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Place:
        """Build a place from a ``movement_places`` row."""
        data = dict(row)
        return cls(
            id=data["id"],
            user_id=data["user_id"],
            name=data["name"],
            lat=e7_to_deg(data["lat_e7"]),
            lon=e7_to_deg(data["lon_e7"]),
            radius_m=int(data["radius_m"]),
            kind=data["kind"],
            created_at=data["created_at"],
            updated_at=data["updated_at"],
        )


def _json_list(value: Any) -> list[Any]:
    """Decode a JSON array, tolerating an invalid legacy value."""
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return []
    return decoded if isinstance(decoded, list) else []


def _json_object(value: Any) -> dict[str, Any]:
    """Decode a JSON object, tolerating an invalid legacy value."""
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


@dataclass(frozen=True)
class PlannedRoute:
    """One saved walking route with JSON geometry and instructions decoded."""

    id: str
    user_id: str
    name: str
    profile: str
    waypoints: list[dict[str, Any]]
    geometry: dict[str, Any]
    steps: list[dict[str, Any]]
    distance_m: float
    duration_s: int
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> PlannedRoute:
        """Build a planned route from a ``movement_planned_routes`` row."""
        data = dict(row)
        return cls(
            id=data["id"],
            user_id=data["user_id"],
            name=data["name"],
            profile=data["profile"],
            waypoints=_json_list(data["waypoints_json"]),
            geometry=_json_object(data["geometry_json"]),
            steps=_json_list(data["steps_json"]),
            distance_m=float(data["distance_m"]),
            duration_s=int(data["duration_s"]),
            created_at=data["created_at"],
            updated_at=data["updated_at"],
        )


__all__ = [
    "E7_SCALE",
    "Derived",
    "Event",
    "Place",
    "PlannedRoute",
    "Point",
    "Session",
    "Split",
    "deg_to_e7",
    "e7_to_deg",
]
