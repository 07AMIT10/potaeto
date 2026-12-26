"""User-facing movement endpoints at `/v1/movement`.

The router owns the ingest envelope and the review writes; every read and write
is scoped to the authenticated device's user. Raw samples and events are
immutable, uploads are idempotent on their client sequence, and completion is
the only place the metrics pipeline runs on capture.

Privacy rule for this module: no coordinates, place names, or notes are ever
written to the audit trail. A session delete audits the session id and device id
only.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import math
import sqlite3
import threading
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Annotated, Any, Literal

import gpxpy
import httpx
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi import status as http_status
from fastapi.responses import JSONResponse, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.api.rate_limit import enforce_rate_limit
from app.audit import audit_safely
from app.auth.dependencies import AuthContext, get_db, require_device
from app.db.repositories.base import dump_json, fetch_all, fetch_one
from app.modules.movement.repo import (
    MAX_LIST_LIMIT,
    MAX_POINTS_LIMIT,
    MAX_ROUTE_GEOMETRY_POINTS,
    MAX_ROUTE_NAME_CHARS,
    MAX_ROUTE_STEPS,
    MAX_ROUTE_WAYPOINTS,
    PlaceRepo,
    PlannedRouteRepo,
    SessionRepo,
)
from app.modules.movement import analytics
from app.modules.movement.analytics import MAX_TREND_WEEKS
from app.modules.movement.importers import detect_format, parse_gpx, parse_tcx, store_raw
from app.modules.movement.pipeline import (
    _distance_m,
    _gate_segments,
    _split_segments,
    compute,
    smooth_series,
)
from app.modules.movement.settings import MAX_ACCURACY_M, movement_settings
from app.modules.movement.types import Derived, Event, Place, PlannedRoute, Point, Session
from app.modules.movement.wearable_fusion import enrich_movement_session_from_wearables

router = APIRouter(prefix="/v1/movement", tags=["movement"])

logger = logging.getLogger(__name__)

#: One upload chunk may not exceed this many raw samples (design limit).
MAX_CHUNK_POINTS = 1000
#: One event batch may not exceed this many events; points are capped at the
#: same order of magnitude so no single body can spike the store.
MAX_EVENTS_PER_BATCH = 1_000
#: One event's serialized payload may not exceed this size on the wire.
MAX_EVENT_PAYLOAD_BYTES = 4_096
#: A completed session may not span more than one day.
MAX_SESSION_SECONDS = 24 * 60 * 60
#: Duplicate detection compares sessions that started this close together.
DEDUPE_START_WINDOW = timedelta(minutes=10)#: A duplicate must overlap by more than this fraction of the shorter session.
DEDUPE_MIN_OVERLAP = 0.5
#: Capture precedence when two sessions describe the same walk.
SOURCE_PRECEDENCE = {"tap": 3, "manual": 3, "import": 2, "auto": 1}
#: The place-label rule looks at this many of the first accepted fixes.
PLACE_FIX_COUNT = 3
#: Audit kind for a hard session delete.
DELETE_AUDIT_KIND = "movement.session.delete"
#: Largest accepted import body; larger files are rejected with 413.
MAX_IMPORT_BYTES = 5 * 1024 * 1024
#: Chart samples default to this many points and can never exceed the cap.
DEFAULT_SAMPLE_POINTS = 3_000
MAX_SAMPLE_POINTS = 10_000
#: Gated-cumulative cache bounds: sessions retained, and the largest stored
#: prefix (in points) worth caching. Larger prefixes are always recomputed.
_CUMDIST_CACHE_MAX_ENTRIES = 32
_CUMDIST_CACHE_MAX_POINTS = 20_000
#: Bulk overview routes: per-route cap (hard) and the all-routes point budget.
DEFAULT_ROUTE_POINTS_PER_ROUTE = 500
MAX_ROUTE_POINTS_PER_ROUTE = 2_000
MAX_BULK_ROUTE_POINTS = 200_000
#: A local day only counts as active at this much moving time.
ACTIVE_DAY_MOVING_S = 300
#: Samples may not carry an instant outside the epoch through 2100-01-01
#: (epoch milliseconds). The GPX exporter clamps legacy rows into the same
#: range instead of failing the export.
MAX_POINT_T_MS = 4_102_444_800_000
#: A pending import older than this is a crash leftover, not a live upload.
STALE_IMPORT_AFTER = timedelta(minutes=10)
#: Planning calls a remote router, so each device gets a smaller bucket.
ROUTE_PLAN_RATE_LIMIT = 30

SummaryPeriod = Literal["week", "month", "year", "all"]

SessionKind = Literal["walk", "run", "other"]
SessionSource = Literal["auto", "tap", "manual", "import"]
SessionStatus = Literal["pending", "recorded", "candidate", "dismissed"]
PatchedStatus = Literal["recorded", "candidate", "dismissed"]
EventKind = Literal[
    "start", "pause", "resume", "stop", "gps_gap", "auto_start", "auto_end"
]


def _utc(value: datetime) -> datetime:
    """Normalize a datetime to UTC, treating a naive value as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _iso(value: datetime) -> str:
    """Format an instant as second-precision UTC ISO-8601 text."""
    return _utc(value).isoformat(timespec="seconds")


def _parse(value: str) -> datetime:
    """Parse a stored ISO-8601 instant as UTC."""
    return _utc(datetime.fromisoformat(value))


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_404_NOT_FOUND,
        detail="movement session not found",
    )


def _bad_request(exc: ValueError) -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)
    )


class ImportInProgress(Exception):
    """A concurrent import still owns the same content hash."""


def _import_conflict() -> JSONResponse:
    """The 409 body for an import racing a live pending row."""
    return JSONResponse(
        status_code=http_status.HTTP_409_CONFLICT,
        content={
            "error": {"code": "conflict", "message": "import in progress"}
        },
    )


def _place_not_found() -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_404_NOT_FOUND,
        detail="movement place not found",
    )


def _resolve_zone(tz_name: str | None) -> tzinfo:
    """Resolve the grouping zone: query ``tz`` -> ``POTAETO_MOVEMENT_TZ`` -> host.

    The shared analytics module raises ``ValueError``; the HTTP layer answers
    an unknown zone with a 400.
    """
    try:
        return analytics.resolve_zone(tz_name)
    except ValueError as exc:
        raise _bad_request(exc) from exc


def _session_by_raw_sha(
    db: sqlite3.Connection,
    user_id: str,
    digest: str,
    *,
    include_pending: bool = False,
) -> Session | None:
    """The session already imported from these exact bytes, if any.

    The fast path skips ``pending`` rows because a crash can leave a half-derived
    row behind; the import race handler opts in so it can return whatever row
    already owns the unique ``(user_id, raw_sha256)`` key.
    """
    clause = "" if include_pending else " AND status != 'pending'"
    row = fetch_one(
        db,
        "SELECT * FROM movement_sessions WHERE user_id = ? AND raw_sha256 = ? "
        f"{clause} LIMIT 1",
        (user_id, digest),
    )
    return None if row is None else Session.from_row(row)


def _is_stale_pending(session: Session) -> bool:
    """Whether a pending import is old enough to be a crash leftover."""
    if session.status != "pending":
        return False
    return datetime.now(UTC) - _parse(session.created_at) >= STALE_IMPORT_AFTER


def _discard_pending_owner(
    db: sqlite3.Connection,
    user_id: str,
    owner: Session,
    *,
    incoming: tuple[str, str] | None = None,
) -> None:
    """Remove a crashed pending import and its orphaned raw file.

    ``incoming`` names the ``(sha256, format)`` the current import just stored.
    When the stale owner points at exactly that content-addressed file, the
    unlink is skipped: the race winner is about to rely on those same bytes.
    """
    SessionRepo(db).hard_delete(user_id, owner.id)
    if not owner.raw_sha256:
        return
    if incoming is not None and (
        owner.raw_sha256,
        owner.raw_format,
    ) == incoming:
        return
    _remove_raw(
        db,
        _raw_path(owner.raw_sha256, owner.raw_format),
        owner.raw_sha256,
    )


def _raw_path(sha256: str, raw_format: str | None) -> Path:
    """The content-addressed path of an imported file."""
    return movement_settings().raw_dir / f"{sha256}.{raw_format or 'gpx'}"


def _remove_raw(
    db: sqlite3.Connection, path: Path | None, digest: str | None = None
) -> None:
    """Remove a discarded import's raw bytes unless another session shares them.

    Raw files are content-addressed, so two owners importing identical bytes
    point at one file; deletion only happens when no row still references it.
    Removal is best-effort: a permission error must never fail the surrounding
    delete, which has already committed.
    """
    if path is None:
        return
    if digest is not None:
        still_used = fetch_one(
            db,
            "SELECT 1 FROM movement_sessions WHERE raw_sha256 = ? LIMIT 1",
            (digest,),
        )
        if still_used is not None:
            return
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("movement: could not remove raw import file %s", path)


def _claim_raw_sha(
    db: sqlite3.Connection,
    repo: SessionRepo,
    user_id: str,
    session_id: str,
    digest: str,
    raw_format: str,
) -> Session | None:
    """Attach ``digest`` to a new import row, resolving a unique-key race.

    Returns the session to answer with when another row already owns the bytes,
    or ``None`` when this row claimed them. A pending owner can only be a
    crashed import (the fast path never returns one), so it is removed and the
    claim retried once; a finished owner is returned as the dedupe result.
    """
    for attempt in range(2):
        try:
            with repo.write_transaction():
                repo.conn.execute(
                    "UPDATE movement_sessions SET raw_sha256 = ?, raw_format = ? "
                    "WHERE id = ? AND user_id = ?",
                    (digest, raw_format, session_id, user_id),
                )
            return None
        except sqlite3.IntegrityError:
            owner = _session_by_raw_sha(
                db, user_id, digest, include_pending=True
            )
            if owner is not None and owner.status == "pending":
                if not _is_stale_pending(owner):
                    # A live concurrent import owns the bytes: never delete it.
                    repo.hard_delete(user_id, session_id)
                    raise ImportInProgress from None
                _discard_pending_owner(
                    db,
                    user_id,
                    owner,
                    incoming=(digest, raw_format),
                )
                if attempt == 0:
                    continue
                # A fresh pending row appeared on the retry: report a conflict
                # rather than deleting what may be another live upload.
                repo.hard_delete(user_id, session_id)
                raise ImportInProgress from None
            repo.hard_delete(user_id, session_id)
            completed = _session_by_raw_sha(db, user_id, digest)
            if completed is not None:
                return completed
            if owner is not None:
                return owner
            raise ImportInProgress from None
    raise ImportInProgress  # pragma: no cover - loop always returns or raises


def _summary_bounds(
    db: sqlite3.Connection,
    user_id: str,
    period: SummaryPeriod,
    from_date: date | None,
    to_date: date | None,
    zone: tzinfo,
) -> tuple[date, date]:
    """Resolve an explicit range, else the period's range in ``zone``.

    A backwards explicit range is the HTTP layer's 400, as before.
    """
    try:
        return analytics.summary_bounds(
            db,
            user_id,
            period,
            zone,
            from_date=from_date,
            to_date=to_date,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc


class PointIn(BaseModel):
    """One raw fix in an upload chunk."""

    #: Bounded so a client bug can never overflow the pipeline or the export.
    t_ms: int = Field(ge=0, le=MAX_POINT_T_MS)
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    ele_m: float | None = None
    accuracy_m: float | None = None
    speed_mps: float | None = None
    hr: int | None = None
    cadence_spm: float | None = None
    elapsed_ns: int | None = None


class PointsIn(BaseModel):
    """A contiguous chunk of samples starting at ``from_seq``."""

    from_seq: int = Field(default=0, ge=0)
    points: list[PointIn] = Field(default_factory=list, max_length=MAX_CHUNK_POINTS)


class PointsAck(BaseModel):
    """Acknowledgement for one chunk; replays return the same values."""

    acked_through: int
    received: int


class EventIn(BaseModel):
    """One timeline event; ``seq`` is the client's idempotency key."""

    seq: int = Field(ge=0)
    t_ms: int
    kind: EventKind
    payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _bound_payload(self) -> EventIn:
        """Reject a payload larger than storage will ever keep.

        The stored ``payload_json`` column keeps exactly what the client sent,
        so the cap lives here, serialized the same way the insert will.
        """
        size = len(dump_json(self.payload or {}).encode("utf-8"))
        if size > MAX_EVENT_PAYLOAD_BYTES:
            raise ValueError("event payload exceeds 4 KB")
        return self


class EventsIn(BaseModel):
    """A batch of timeline events."""

    events: list[EventIn] = Field(
        default_factory=list, max_length=MAX_EVENTS_PER_BATCH
    )


class EventsAck(BaseModel):
    """How many new events were stored (a replay stores none)."""

    count: int


class SessionCreate(BaseModel):
    """The pending envelope opened before any sample is uploaded."""

    id: str | None = Field(default=None, pattern=r"^act_[0-9a-z]+$")
    started_at: datetime
    ended_at: datetime | None = None
    kind: SessionKind
    source: SessionSource
    tz_offset_min: int = Field(ge=-1440, le=1440)


class SessionCreated(BaseModel):
    """Create acknowledgement, including what the server has already stored."""

    id: str
    acked_seq: int


class CompleteIn(BaseModel):
    """Close a pending session and run the pipeline."""

    ended_at: datetime
    point_count: int = Field(ge=0)
    #: Accepted for wire compatibility with the import path; unused here.
    sha256: str | None = None


class SessionPatch(BaseModel):
    """Editable, display-only fields; omitting a field leaves it unchanged."""

    note: str | None = Field(default=None, max_length=4_000)
    kind: SessionKind | None = None
    route_label: str | None = Field(default=None, max_length=300)
    status: PatchedStatus | None = None
    #: ``""`` clears the place, ``None``/omitted leaves it unchanged.
    place_id: str | None = None


class SessionResponse(BaseModel):
    """One session as returned on the wire (snake_case, SI units)."""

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
    def from_session(cls, session: Session) -> SessionResponse:
        """Build a response model from a repository row."""
        return cls(
            id=session.id,
            user_id=session.user_id,
            kind=session.kind,
            source=session.source,
            status=session.status,
            started_at=session.started_at,
            ended_at=session.ended_at,
            tz_offset_min=session.tz_offset_min,
            duration_s=session.duration_s,
            moving_s=session.moving_s,
            distance_m=session.distance_m,
            ascent_m=session.ascent_m,
            descent_m=session.descent_m,
            avg_speed_mps=session.avg_speed_mps,
            avg_pace_s_km=session.avg_pace_s_km,
            steps=session.steps,
            cadence_spm=session.cadence_spm,
            avg_hr=session.avg_hr,
            max_hr=session.max_hr,
            point_count=session.point_count,
            confidence=session.confidence,
            place_id=session.place_id,
            route_label=session.route_label,
            note=session.note,
            pipeline_ver=session.pipeline_ver,
            raw_sha256=session.raw_sha256,
            raw_format=session.raw_format,
            device_id=session.device_id,
            created_at=session.created_at,
            updated_at=session.updated_at,
        )


class LapResponse(BaseModel):
    """One derived split."""

    idx: int
    start_ms: int
    end_ms: int
    distance_m: float
    duration_s: int
    avg_hr: int | None
    ascent_m: float


class EventResponse(BaseModel):
    """One stored timeline event."""

    t_ms: int
    kind: str
    payload: dict[str, Any]


class PlaceResponse(BaseModel):
    """A named place, with decimal-degree coordinates at the wire boundary."""

    id: str
    name: str
    lat: float
    lon: float
    radius_m: int
    kind: str

    @classmethod
    def from_place(cls, place: Place) -> PlaceResponse:
        """Build a response model from a repository row."""
        return cls(
            id=place.id,
            name=place.name,
            lat=place.lat,
            lon=place.lon,
            radius_m=place.radius_m,
            kind=place.kind,
        )


class SessionDetailResponse(SessionResponse):
    """One session plus its derived laps, raw event timeline, and place."""

    laps: list[LapResponse]
    events: list[EventResponse]
    place: PlaceResponse | None

    @classmethod
    def from_session(
        cls,
        session: Session,
        *,
        laps: list[LapResponse],
        events: list[EventResponse],
        place: PlaceResponse | None,
    ) -> SessionDetailResponse:
        base = SessionResponse.from_session(session)
        return cls(
            **base.model_dump(),
            laps=laps,
            events=events,
            place=place,
        )


class SessionListResponse(BaseModel):
    """A page of sessions plus the number returned."""

    sessions: list[SessionResponse]
    count: int


class CompleteResponse(BaseModel):
    """Result of closing a session: status, row (if kept), and dedupe survivor."""

    status: str
    session: SessionResponse | None
    surviving_id: str | None = None


class LongestSummary(BaseModel):
    """The longest session in a summary window."""

    activity_id: str
    started_at: str
    moving_s: int
    distance_m: float


class SummaryResponse(BaseModel):
    """Totals for one local date range; non-recorded rows never count."""

    from_date: str
    to_date: str
    sessions: int
    active_days: int
    moving_s: int
    distance_m: float
    longest: LongestSummary | None
    candidate_count: int


class TrendWeek(BaseModel):
    """One Monday-anchored bucket in the weekly trend."""

    start_date: str
    sessions: int
    moving_s: int
    distance_m: float
    active_days: int


class TrendResponse(BaseModel):
    """Weekly buckets, oldest first."""

    weeks: list[TrendWeek]


class RecordEntry(BaseModel):
    """One personal best with the activity that holds it."""

    name: str
    value: float
    unit: str
    activity_id: str
    started_at: str


class RecordsResponse(BaseModel):
    """The personal-best set (missing categories are omitted)."""

    records: list[RecordEntry]


class SampleResponse(BaseModel):
    """One decimated chart sample."""

    t_ms: int
    lat: float
    lon: float
    ele_m: float | None
    distance_m: float
    speed_mps: float | None


class SamplesResponse(BaseModel):
    """A decimated sample series plus the effective stride."""

    samples: list[SampleResponse]
    stride: int


class PlaceCreate(BaseModel):
    """A place the owner names once and sessions are labelled against."""

    name: str = Field(min_length=1, max_length=300)
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    radius_m: int = Field(default=150, ge=1, le=100_000)
    kind: Literal["place", "home", "park", "trail", "other"] = "place"


class PlacePatch(BaseModel):
    """Editable place fields; omitting one leaves it unchanged."""

    name: str | None = Field(default=None, min_length=1, max_length=300)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lon: float | None = Field(default=None, ge=-180.0, le=180.0)
    radius_m: int | None = Field(default=None, ge=1, le=100_000)
    kind: Literal["place", "home", "park", "trail", "other"] | None = None


class PlaceListResponse(BaseModel):
    """The user's places plus the number returned."""

    places: list[PlaceResponse]
    count: int


def _acked_seq(db: sqlite3.Connection, session_id: str) -> int:
    """Highest stored sample sequence, or ``-1`` when nothing is uploaded."""
    row = fetch_one(
        db,
        "SELECT MAX(seq) FROM movement_samples WHERE session_id = ?",
        (session_id,),
    )
    value = None if row is None else row[0]
    return -1 if value is None else int(value)


def _set_ended_at(repo: SessionRepo, user_id: str, session_id: str, ended_at: str) -> None:
    """Record the completion instant without touching any derived column."""
    with repo.write_transaction():
        repo.conn.execute(
            """
            UPDATE movement_sessions SET ended_at = ?
            WHERE id = ? AND user_id = ?
            """,
            (ended_at, session_id, user_id),
        )


def _insert_events(
    repo: SessionRepo, session_id: str, events: list[EventIn]
) -> int:
    """Insert events idempotently on ``(session_id, seq)``; return the new count."""
    inserted = 0
    with repo.write_transaction():
        for event in sorted(events, key=lambda item: item.seq):
            cursor = repo.conn.execute(
                """
                INSERT OR IGNORE INTO movement_events (
                    session_id, seq, t_ms, kind, payload_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    event.seq,
                    event.t_ms,
                    event.kind,
                    dump_json(event.payload or {}),
                ),
            )
            inserted += cursor.rowcount
    return inserted


def _persist_generated_events(
    repo: SessionRepo,
    user_id: str,
    session_id: str,
    generated: list[Event],
) -> None:
    """Append pipeline-discovered gap events, skipping ones already stored.

    Completion may be replayed, so a synthetic gap must not duplicate. Raw
    events are never rewritten; only new ``(kind, t_ms)`` pairs are appended.
    """
    if not generated:
        return
    seen = {(event.kind, event.t_ms) for event in repo.list_events(user_id, session_id)}
    for event in generated:
        key = (event.kind, event.t_ms)
        if key in seen:
            continue
        repo.add_event(user_id, session_id, event)
        seen.add(key)


def _smoothed_speeds(points: list[Point]) -> list[float | None]:
    """The pipeline's 21 s smoothed speed for each sample, positionally.

    Samples without a speed stay ``None``. The smoother needs timestamp order,
    so the present values are sorted for the pass and written back to their
    original positions; the returned list always matches ``points`` in length.
    """
    indexed = [
        (index, point.t_ms, point.speed_mps)
        for index, point in enumerate(points)
        if point.speed_mps is not None
    ]
    if not indexed:
        return [None] * len(points)
    ordered = sorted(indexed, key=lambda item: item[1])
    smoothed = smooth_series([(t_ms, value) for _, t_ms, value in ordered])
    result: list[float | None] = [None] * len(points)
    for (index, _t_ms, _value), (_smoothed_t, value) in zip(ordered, smoothed):
        result[index] = value
    return result


def _gated_cumulative_distances(points: list[Point]) -> list[float]:
    """Per-point cumulative distance with pipeline gating, in stored order.

    Composes the pipeline's own segment split and fix gating: legs are
    summed only between accepted fixes inside one segment (never across a
    gap/reboot boundary), gated-out rows stay flat at the last accepted
    total, and rows before the first accepted fix are 0.0. The final value
    therefore equals the pipeline session total for tracks whose ``t_ms``
    is monotonic in stored seq order (every producer). ``_split_segments``
    and ``_gate_segments`` preserve object identity and order, so accepted
    totals are keyed by ``id`` -- identical duplicate fixes remain distinct
    positions while ``points`` is alive.
    """
    if not points:
        return []
    segments = _split_segments(points, None)
    accepted_segments = _gate_segments(segments)
    accepted_totals: dict[int, float] = {}
    total = 0.0
    for segment in accepted_segments:
        if not segment:
            continue
        accepted_totals[id(segment[0])] = total
        for first, second in itertools.pairwise(segment):
            total += _distance_m(first, second)
            accepted_totals[id(second)] = total
    cumulative: list[float] = []
    current = 0.0
    for point in points:
        accepted_total = accepted_totals.get(id(point))
        if accepted_total is not None:
            current = accepted_total
        cumulative.append(current)
    return cumulative


@dataclass(frozen=True)
class _CumdistCacheEntry:
    """One session's cached gated cumulative array.

    ``cumulative`` is the longest gated array computed for a stored prefix
    (stored points are immutable, so its values are prefix-stable: a slice
    of it equals a fresh computation over that shorter prefix). ``points``
    and ``indices`` describe the most recent decimated request served from
    it, which lets an identical repeat request skip the prefix load too.
    """

    fingerprint: tuple[int, int]
    cumulative: tuple[float, ...]
    points: tuple[Point, ...]
    indices: tuple[int, ...]


#: In-process gated-cumulative cache, keyed by ``(user_id, session_id)`` so a
#: fast-path hit can never cross the module's owner scoping. Module-level (not
#: app state) because the samples helpers are plain functions of the shared
#: connection; the lock only guards dict access -- loads and gating happen
#: outside it. Bounded by _CUMDIST_CACHE_MAX_ENTRIES with LRU eviction.
_cumdist_cache: OrderedDict[tuple[str, str], _CumdistCacheEntry] = OrderedDict()
_cumdist_cache_lock = threading.Lock()


def _clear_cumdist_cache() -> None:
    """Drop every cached entry (test isolation; no production caller)."""
    with _cumdist_cache_lock:
        _cumdist_cache.clear()


def _cumdist_cache_get(user_id: str, session_id: str) -> _CumdistCacheEntry | None:
    """Return the cached entry for this owner/session, marking it recently used."""
    key = (user_id, session_id)
    with _cumdist_cache_lock:
        entry = _cumdist_cache.get(key)
        if entry is not None:
            _cumdist_cache.move_to_end(key)
        return entry


def _cumdist_cache_put(
    user_id: str, session_id: str, entry: _CumdistCacheEntry
) -> None:
    """Store ``entry`` as most-recently used, evicting LRU entries past the cap."""
    key = (user_id, session_id)
    with _cumdist_cache_lock:
        _cumdist_cache[key] = entry
        _cumdist_cache.move_to_end(key)
        while len(_cumdist_cache) > _CUMDIST_CACHE_MAX_ENTRIES:
            _cumdist_cache.popitem(last=False)


def _cumdist_fingerprint(db: sqlite3.Connection, session_id: str) -> tuple[int, int]:
    """Cheap stored-points fingerprint: ``(point_count, max_seq)``.

    One aggregate row, obtained before any prefix load (the same ``fetch_one``
    pattern as :func:`_acked_seq`). Stored points are immutable and inserted
    with ``INSERT OR IGNORE`` by seq, so appending points during recording
    changes the count and/or the max seq and therefore this fingerprint.
    """
    row = fetch_one(
        db,
        "SELECT COUNT(*), COALESCE(MAX(seq), -1) FROM movement_samples "
        "WHERE session_id = ?",
        (session_id,),
    )
    if row is None:  # COUNT(*) always yields a row; defensive only.
        return (0, -1)
    return (int(row[0]), int(row[1]))


def _match_sample_indices(
    full_points: list[Point], points: list[Point]
) -> list[int | None]:
    """Positions of ``points`` inside ``full_points``, both in seq order.

    ``points`` is a ``seq % stride == 0`` subsequence of the stored
    sequence, so a single forward cursor matches each sample in order;
    identical consecutive fixes still advance the cursor one step each.
    ``None`` marks a sample beyond the loaded prefix.
    """
    indices: list[int | None] = []
    cursor = 0
    for point in points:
        while cursor < len(full_points) and full_points[cursor] != point:
            cursor += 1
        if cursor < len(full_points):
            indices.append(cursor)
            cursor += 1
        else:
            indices.append(None)
    return indices


def _load_stored_prefix(
    db: sqlite3.Connection,
    user_id: str,
    session_id: str,
    needed: int,
    *,
    chunk_points: int | None = None,
) -> tuple[list[Point], bool]:
    """Load the first ``needed`` stored samples in seq order.

    Returns ``(points, exhausted)`` where ``exhausted`` is True when the
    stored sequence has no rows beyond those loaded. At or below
    ``MAX_POINTS_LIMIT`` this is one bounded repository load. Beyond it,
    rows are chunk-loaded by ascending seq (``LIMIT``/``OFFSET``), so no
    prefix is ever silently truncated: ownership was already verified by
    the caller via :meth:`SessionRepo.get`.
    """
    needed = max(1, needed)
    if needed <= MAX_POINTS_LIMIT:
        loaded = SessionRepo(db).list_points(user_id, session_id, limit=needed)
        return loaded, len(loaded) < needed
    chunk_size = MAX_POINTS_LIMIT if chunk_points is None else max(1, chunk_points)
    loaded_all: list[Point] = []
    while len(loaded_all) < needed:
        rows = fetch_all(
            db,
            """
            SELECT * FROM movement_samples
            WHERE session_id = ?
            ORDER BY seq
            LIMIT ? OFFSET ?
            """,
            (session_id, chunk_size, len(loaded_all)),
        )
        if not rows:
            return loaded_all, True
        loaded_all.extend(Point.from_row(row) for row in rows)
        if len(rows) < chunk_size:
            return loaded_all, True
    return loaded_all[:needed], False


def _sample_cumulative_distances(
    db: sqlite3.Connection,
    user_id: str,
    session_id: str,
    points: list[Point],
    stride: int,
) -> list[float]:
    """Gated cumulative distance for each decimated sample.

    Only the stored prefix the returned rows can span -- ``len(points)``
    times ``stride`` rows -- is loaded (chunked beyond
    ``MAX_POINTS_LIMIT``; see :func:`_load_stored_prefix`). Segment and
    gate decisions are causal (split looks at the previous stored point,
    gating at the last accepted fix in the segment), so the gated
    cumulative over that prefix equals the full-sequence values for the
    returned rows, chunk boundaries included. If gapped seqs ever make
    the first prefix too short to contain a returned row, the prefix is
    widened and reloaded rather than guessing a value.

    The caller has already verified the session exists (``get_samples``
    does ``SessionRepo.get`` first, so a deleted session 404s before any
    cache use). A cheap ``(point_count, max_seq)`` fingerprint is taken
    before the prefix load: on a match, the longest cached cumulative for
    this session -- always computed from the first stored point -- is
    reused (its prefix slice equals a fresh computation, by causality),
    and an identical decimated ``points`` list also reuses the cached
    indices, skipping the load entirely. A changed fingerprint (points
    appended) recomputes. Prefixes over the cache size cap are computed
    but never stored.
    """
    if not points:
        return []
    fingerprint = _cumdist_fingerprint(db, session_id)
    reusable: tuple[float, ...] | None = None
    entry = _cumdist_cache_get(user_id, session_id)
    if entry is not None and entry.fingerprint == fingerprint:
        reusable = entry.cumulative
        if entry.points == tuple(points):
            return [entry.cumulative[index] for index in entry.indices]
    needed = max(1, len(points) * stride)
    while True:
        prefix, exhausted = _load_stored_prefix(db, user_id, session_id, needed)
        indices = _match_sample_indices(prefix, points)
        if all(index is not None for index in indices) or exhausted:
            break
        needed *= 2
    if any(index is None for index in indices):
        raise RuntimeError(
            "samples: returned sample missing from stored sequence"
        )
    last_index = indices[-1]
    assert last_index is not None  # narrowed by the check above
    prefix_len = last_index + 1
    if reusable is not None and len(reusable) >= prefix_len:
        cumulative: tuple[float, ...] = reusable
    else:
        cumulative = tuple(_gated_cumulative_distances(prefix[:prefix_len]))
        if prefix_len <= _CUMDIST_CACHE_MAX_POINTS:
            reusable = cumulative
    if prefix_len <= _CUMDIST_CACHE_MAX_POINTS and reusable is not None:
        narrowed: list[int] = []
        for index in indices:
            assert index is not None  # narrowed by the check above
            narrowed.append(index)
        _cumdist_cache_put(
            user_id,
            session_id,
            _CumdistCacheEntry(
                fingerprint=fingerprint,
                cumulative=reusable,
                points=tuple(points),
                indices=tuple(narrowed),
            ),
        )
    distances: list[float] = []
    for index in indices:
        assert index is not None  # narrowed by the check above
        distances.append(cumulative[index])
    return distances


def _accepted_fixes(points: list[Point]) -> list[Point]:
    """The first few fixes the pipeline would accept (accuracy gate only here)."""
    accepted: list[Point] = []
    for point in points:
        if point.accuracy_m is not None and point.accuracy_m > MAX_ACCURACY_M:
            continue
        accepted.append(point)
        if len(accepted) == PLACE_FIX_COUNT:
            break
    return accepted


def _resolve_place(
    places: PlaceRepo, user_id: str, points: list[Point]
) -> Place | None:
    """Label a session from the first accepted fixes.

    At least two of the first three accepted fixes must fall inside a place.
    Overlaps are already resolved by :meth:`PlaceRepo.nearest` (nearest centre,
    then smaller radius); the place with the most hits wins.
    """
    hits: dict[str, list[Place]] = {}
    for point in _accepted_fixes(points):
        place = places.nearest(user_id, point.lat, point.lon)
        if place is not None:
            hits.setdefault(place.id, []).append(place)

    best: tuple[tuple[int, int, str], Place] | None = None
    for matched in hits.values():
        if len(matched) < 2:
            continue
        place = matched[0]
        key = (-len(matched), place.radius_m, place.id)
        if best is None or key < best[0]:
            best = (key, place)
    return None if best is None else best[1]


def _overlap_ratio(
    start_a: datetime,
    end_a: datetime,
    start_b: datetime,
    end_b: datetime,
) -> float:
    """Intersection as a fraction of the shorter session (0 when disjoint)."""
    overlap = min(end_a, end_b) - max(start_a, start_b)
    shortest = min(end_a - start_a, end_b - start_b)
    if overlap.total_seconds() <= 0 or shortest.total_seconds() <= 0:
        return 0.0
    return overlap.total_seconds() / shortest.total_seconds()


def _duplicate_candidates(
    repo: SessionRepo,
    user_id: str,
    session: Session,
    incoming_start: datetime,
    incoming_end: datetime,
) -> list[Session]:
    """Existing recorded/candidate sessions that may describe the same walk."""
    from_date = (
        min(incoming_start, _parse(session.started_at)) - timedelta(days=1)
    ).date()
    to_date = (
        max(incoming_end, _parse(session.ended_at)) + timedelta(days=1)
    ).date()
    rows = repo.list(
        user_id,
        from_date=from_date.isoformat(),
        to_date=to_date.isoformat(),
        status="all",
        limit=MAX_LIST_LIMIT,
    )
    duplicates: list[Session] = []
    for row in rows:
        if row.id == session.id or row.status not in {"recorded", "candidate"}:
            continue
        other_start = _parse(row.started_at)
        other_end = _parse(row.ended_at)
        if abs((incoming_start - other_start).total_seconds()) > (
            DEDUPE_START_WINDOW.total_seconds()
        ):
            continue
        if (
            _overlap_ratio(incoming_start, incoming_end, other_start, other_end)
            > DEDUPE_MIN_OVERLAP
        ):
            duplicates.append(row)
    duplicates.sort(key=lambda row: row.started_at)
    return duplicates


def _incoming_wins(
    session: Session, incoming_span: timedelta, other: Session
) -> bool:
    """Capture precedence: tap > import > auto; ties keep the longer session."""
    incoming_rank = SOURCE_PRECEDENCE.get(session.source, 0)
    other_rank = SOURCE_PRECEDENCE.get(other.source, 0)
    if incoming_rank != other_rank:
        return incoming_rank > other_rank
    other_span = _parse(other.ended_at) - _parse(other.started_at)
    return incoming_span > other_span


def _was_deleted(db: sqlite3.Connection, user_id: str, session_id: str) -> bool:
    """Whether this user already deleted the session (makes DELETE idempotent)."""
    row = fetch_one(
        db,
        "SELECT 1 FROM audit_events "
        "WHERE kind = ? AND actor = ? AND subject = ? LIMIT 1",
        (DELETE_AUDIT_KIND, user_id, session_id),
    )
    return row is not None


@router.post(
    "/sessions",
    response_model=SessionCreated,
    status_code=http_status.HTTP_201_CREATED,
)
def create_session(
    payload: SessionCreate,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> SessionCreated:
    """Open a pending session envelope (idempotent on a supplied client id)."""
    ended_at = payload.ended_at or payload.started_at
    if _utc(ended_at) < _utc(payload.started_at):
        raise _bad_request(ValueError("ended_at must not be before started_at"))
    try:
        session = SessionRepo(db).create(
            ctx.user_id,
            kind=payload.kind,
            source=payload.source,
            started_at=_iso(payload.started_at),
            ended_at=_iso(ended_at),
            tz_offset_min=payload.tz_offset_min,
            device_id=ctx.device_id,
            session_id=payload.id,
        )
    except LookupError as exc:
        raise _not_found() from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return SessionCreated(id=session.id, acked_seq=_acked_seq(db, session.id))


@router.post("/sessions/{session_id}/points", response_model=PointsAck)
def upload_points(
    session_id: str,
    payload: PointsIn,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> PointsAck:
    """Store a chunk of raw samples; replaying a chunk is a no-op."""
    enforce_rate_limit(request, f"movement:{ctx.device_id}", 60)
    repo = SessionRepo(db)
    try:
        repo.get(ctx.user_id, session_id)
    except LookupError as exc:
        raise _not_found() from exc

    points = [
        Point(
            t_ms=item.t_ms,
            lat=item.lat,
            lon=item.lon,
            ele_m=item.ele_m,
            accuracy_m=item.accuracy_m,
            speed_mps=item.speed_mps,
            hr=item.hr,
            cadence_spm=item.cadence_spm,
            elapsed_ns=item.elapsed_ns,
        )
        for item in payload.points
    ]
    acked_through = repo.add_points(
        ctx.user_id, session_id, points, start_seq=payload.from_seq
    )
    return PointsAck(acked_through=acked_through, received=len(points))


@router.post("/sessions/{session_id}/events", response_model=EventsAck)
def upload_events(
    session_id: str,
    payload: EventsIn,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> EventsAck:
    """Store pause/resume/gap events, idempotent on the client ``seq``."""
    repo = SessionRepo(db)
    try:
        repo.get(ctx.user_id, session_id)
    except LookupError as exc:
        raise _not_found() from exc
    return EventsAck(count=_insert_events(repo, session_id, payload.events))


@router.post("/sessions/{session_id}/complete", response_model=CompleteResponse)
def complete_session(
    session_id: str,
    payload: CompleteIn,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> CompleteResponse:
    """Run the pipeline, dedupe, and promote (or delete) the pending session."""
    enforce_rate_limit(
        request,
        f"movement:complete:{ctx.device_id}",
        request.app.state.settings.rate_limit_movement_complete_per_min,
    )
    repo = SessionRepo(db)
    try:
        session = repo.get(ctx.user_id, session_id)
    except LookupError as exc:
        raise _not_found() from exc

    started = _parse(session.started_at)
    ended = _utc(payload.ended_at)
    if ended < started:
        raise _bad_request(ValueError("ended_at must not be before started_at"))
    if (ended - started).total_seconds() > MAX_SESSION_SECONDS:
        raise _bad_request(ValueError("session duration must not exceed 24 hours"))

    stored = repo.count_points(ctx.user_id, session_id)
    if payload.point_count != stored:
        raise _bad_request(
            ValueError("point_count does not match the uploaded samples")
        )
    points = repo.list_points(ctx.user_id, session_id)
    events = repo.list_events(ctx.user_id, session_id)

    generated: list[Event] = []
    try:
        derived = compute(
            points,
            events,
            source=session.source,
            generated_events=generated,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc

    # A dismissed session is a user decision: re-completing it refreshes the
    # numbers but never deletes it or overturns the dismissal, and it does not
    # participate in dedupe (it never counts in aggregates).
    preserve_status = session.status == "dismissed"
    if derived.status == "discard" and not preserve_status:
        repo.hard_delete(ctx.user_id, session_id)
        return CompleteResponse(status="discarded", session=None, surviving_id=None)
    if preserve_status:
        derived = replace(derived, status=None)

    # Decide the winner against every candidate before deleting anything: an
    # eager loop could remove a duplicate that would itself have survived the
    # incoming session.
    duplicates: list[Session] = []
    if not preserve_status:
        duplicates = _duplicate_candidates(
            repo, ctx.user_id, session, started, ended
        )
    incoming_span = ended - started
    beating = next(
        (
            other
            for other in duplicates
            if not _incoming_wins(session, incoming_span, other)
        ),
        None,
    )

    surviving_id: str | None = None
    orphaned_raw: list[tuple[Path, str]] = []
    # Dedupe and promotion commit together, so a crash can never delete the
    # loser and leave the winner pending.
    with repo.write_transaction():
        if beating is not None:
            repo.hard_delete(ctx.user_id, session_id)
            return CompleteResponse(
                status="discarded", session=None, surviving_id=beating.id
            )
        for other in duplicates:
            repo.hard_delete(ctx.user_id, other.id)
            if other.raw_sha256:
                orphaned_raw.append(
                    (
                        _raw_path(other.raw_sha256, other.raw_format),
                        other.raw_sha256,
                    )
                )
        if duplicates:
            surviving_id = session.id

        _set_ended_at(repo, ctx.user_id, session_id, _iso(ended))
        repo.replace_laps(ctx.user_id, session_id, derived.laps)
        _persist_generated_events(repo, ctx.user_id, session_id, generated)

        place = _resolve_place(PlaceRepo(db), ctx.user_id, points)
        if place is not None:
            repo.update(ctx.user_id, session_id, place_id=place.id)

        try:
            store = getattr(request.app.state, "wearables_store", None)
            effective_session = replace(
                session,
                ended_at=_iso(ended),
                duration_s=derived.duration_s,
                moving_s=derived.moving_s,
                ascent_m=derived.ascent_m,
                descent_m=derived.descent_m,
                steps=derived.steps,
                cadence_spm=derived.cadence_spm,
                avg_hr=derived.avg_hr,
                max_hr=derived.max_hr,
            )
            fills = enrich_movement_session_from_wearables(
                db, ctx.user_id, effective_session, store=store
            )
            if fills:
                derived = replace(derived, **fills)
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:  # pragma: no cover - defensive guard
            logger.warning("movement: wearable fusion on complete skipped: %s", exc)

        try:
            session = repo.set_derived(ctx.user_id, session_id, derived)
        except ValueError as exc:  # pragma: no cover - pipeline output validated
            raise _bad_request(exc) from exc

    # A losing duplicate's raw bytes are removed only after the commit, and
    # only when no surviving row (possibly another owner's) still shares them.
    for orphan_path, orphan_sha in orphaned_raw:
        _remove_raw(db, orphan_path, orphan_sha)

    return CompleteResponse(
        status=derived.status or session.status,
        session=SessionResponse.from_session(session),
        surviving_id=surviving_id,
    )


@router.get("/sessions", response_model=SessionListResponse)
def list_sessions(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    from_date: date | None = Query(default=None, alias="from"),  # noqa: B008 - FastAPI query idiom
    to_date: date | None = Query(default=None, alias="to"),  # noqa: B008 - FastAPI query idiom
    kind: SessionKind | None = Query(default=None),  # noqa: B008 - FastAPI query idiom
    status_filter: Literal[
        "pending", "recorded", "candidate", "dismissed", "all"
    ] | None = Query(default=None, alias="status"),
    place_id: str | None = Query(default=None),
    q: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=MAX_LIST_LIMIT),
    offset: int = Query(default=0, ge=0),
) -> SessionListResponse:
    """List sessions; the default view contains ``recorded`` rows only."""
    sessions = SessionRepo(db).list(
        ctx.user_id,
        from_date=None if from_date is None else from_date.isoformat(),
        to_date=None if to_date is None else to_date.isoformat(),
        kind=kind,
        status=status_filter,
        place_id=place_id,
        q=q,
        limit=limit,
        offset=offset,
    )
    return SessionListResponse(
        sessions=[SessionResponse.from_session(session) for session in sessions],
        count=len(sessions),
    )


@router.get("/sessions/{session_id}", response_model=SessionDetailResponse)
def get_session(
    session_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> SessionDetailResponse:
    """Fetch one session with its laps, events, and resolved place."""
    repo = SessionRepo(db)
    try:
        session = repo.get(ctx.user_id, session_id)
    except LookupError as exc:
        raise _not_found() from exc

    if session.status != "pending" and (
        session.steps is None
        or session.cadence_spm is None
        or session.avg_hr is None
        or session.max_hr is None
        or (session.ascent_m == 0.0 and session.descent_m == 0.0)
    ):
        try:
            store = getattr(request.app.state, "wearables_store", None)
            fills = enrich_movement_session_from_wearables(
                db, ctx.user_id, session, store=store
            )
            if fills:
                session = replace(session, **fills)
                try:
                    enriched_derived = Derived(
                        duration_s=session.duration_s,
                        moving_s=session.moving_s,
                        distance_m=session.distance_m,
                        ascent_m=session.ascent_m,
                        descent_m=session.descent_m,
                        avg_speed_mps=session.avg_speed_mps,
                        avg_pace_s_km=session.avg_pace_s_km,
                        steps=session.steps,
                        cadence_spm=session.cadence_spm,
                        avg_hr=session.avg_hr,
                        max_hr=session.max_hr,
                        point_count=session.point_count,
                        confidence=session.confidence,
                        pipeline_ver=session.pipeline_ver,
                    )
                    session = repo.set_derived(ctx.user_id, session_id, enriched_derived)
                except (sqlite3.Error, ValueError) as exc:
                    logger.debug(
                        "movement: wearable enrichment persistence skipped for %s: %s",
                        session_id,
                        exc,
                    )
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:  # pragma: no cover - defensive guard
            logger.warning("movement: wearable fusion on get skipped: %s", exc)

    laps = [
        LapResponse(
            idx=lap.idx,
            start_ms=lap.start_ms,
            end_ms=lap.end_ms,
            distance_m=lap.distance_m,
            duration_s=lap.duration_s,
            avg_hr=lap.avg_hr,
            ascent_m=lap.ascent_m,
        )
        for lap in repo.list_laps(ctx.user_id, session_id)
    ]
    events = [
        EventResponse(t_ms=event.t_ms, kind=event.kind, payload=event.payload or {})
        for event in repo.list_events(ctx.user_id, session_id)
    ]
    place: Place | None = None
    if session.place_id:
        try:
            place = PlaceRepo(db).get(ctx.user_id, session.place_id)
        except LookupError:
            place = None

    return SessionDetailResponse.from_session(
        session,
        laps=laps,
        events=events,
        place=None if place is None else PlaceResponse.from_place(place),
    )


@router.patch("/sessions/{session_id}", response_model=SessionResponse)
def patch_session(
    session_id: str,
    payload: SessionPatch,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> SessionResponse:
    """Edit display fields; ``place_id=""`` clears the place."""
    try:
        session = SessionRepo(db).update(
            ctx.user_id,
            session_id,
            note=payload.note,
            kind=payload.kind,
            route_label=payload.route_label,
            status=payload.status,
            place_id=payload.place_id,
        )
    except LookupError as exc:
        raise _not_found() from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return SessionResponse.from_session(session)


@router.delete(
    "/sessions/{session_id}", status_code=http_status.HTTP_204_NO_CONTENT
)
def delete_session(
    session_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> Response:
    """Hard-delete a session and its children; repeats stay successful."""
    repo = SessionRepo(db)
    try:
        session = repo.get(ctx.user_id, session_id)
    except LookupError as exc:
        # A foreign id is indistinguishable from a missing one. The audit row
        # written by the successful delete is what makes a replay a 204.
        if _was_deleted(db, ctx.user_id, session_id):
            return Response(status_code=http_status.HTTP_204_NO_CONTENT)
        raise _not_found() from exc

    repo.hard_delete(ctx.user_id, session_id)
    # Audit first: the row written here is what makes a replay a 204, so it
    # must exist even if raw-file cleanup fails afterwards.
    audit_safely(
        db,
        ctx.user_id,
        DELETE_AUDIT_KIND,
        session_id,
        {"device_id": ctx.device_id},
    )
    if session.raw_sha256:
        # Raw import bytes are content-addressed: unlink only when no other
        # session (possibly another owner's) still references them. This is
        # best-effort, outside the write lock, after the delete committed.
        _remove_raw(
            db,
            _raw_path(session.raw_sha256, session.raw_format),
            session.raw_sha256,
        )
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)


@router.post(
    "/sessions/{session_id}/recompute", response_model=SessionResponse
)
def recompute_session(
    session_id: str,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> SessionResponse:
    """Rebuild derived numbers and laps from the immutable raw samples.

    Like completion, this loads every stored sample and reruns the pipeline,
    so the per-device budget keeps one client from pinning the core's CPU.
    """
    enforce_rate_limit(
        request,
        f"movement:recompute:{ctx.device_id}",
        request.app.state.settings.rate_limit_movement_recompute_per_min,
    )
    repo = SessionRepo(db)
    try:
        session = repo.get(ctx.user_id, session_id)
    except LookupError as exc:
        raise _not_found() from exc

    points = repo.list_points(ctx.user_id, session_id)
    events = repo.list_events(ctx.user_id, session_id)
    try:
        derived = compute(points, events, source=session.source)
    except ValueError as exc:
        raise _bad_request(exc) from exc

    # Recompute never changes the lifecycle status: a dismissal stays a
    # dismissal and a recorded session is not silently demoted.
    derived = replace(derived, status=None)
    with repo.write_transaction():
        repo.replace_laps(ctx.user_id, session_id, derived.laps)

        place = _resolve_place(PlaceRepo(db), ctx.user_id, points)
        if place is not None:
            repo.update(ctx.user_id, session_id, place_id=place.id)

        try:
            session = repo.set_derived(ctx.user_id, session_id, derived)
        except ValueError as exc:  # pragma: no cover - pipeline output validated
            raise _bad_request(exc) from exc
    return SessionResponse.from_session(session)


@router.get("/summary", response_model=SummaryResponse)
def get_summary(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    period: SummaryPeriod = Query(default="week"),  # noqa: B008 - FastAPI query idiom
    from_date: date | None = Query(default=None, alias="from"),  # noqa: B008 - FastAPI query idiom
    to_date: date | None = Query(default=None, alias="to"),  # noqa: B008 - FastAPI query idiom
    tz: str | None = Query(default=None),
) -> SummaryResponse:
    """Totals over recorded sessions, grouped by the owner's local dates.

    ``from``/``to`` (inclusive) override ``period``. Only ``recorded`` rows
    count; candidate rows are reported as ``candidate_count`` and pending or
    dismissed rows never appear at all. ``longest`` is the session with the most
    time on feet (greatest ``moving_s``); its distance is reported beside it.
    """
    zone = _resolve_zone(tz)
    start, end = _summary_bounds(db, ctx.user_id, period, from_date, to_date, zone)
    block = analytics.summary_block(db, ctx.user_id, start, end, zone)
    longest = block["longest"]

    return SummaryResponse(
        from_date=block["from_date"],
        to_date=block["to_date"],
        sessions=block["sessions"],
        active_days=block["active_days"],
        moving_s=block["moving_s"],
        distance_m=block["distance_m"],
        longest=None if longest is None else LongestSummary(**longest),
        candidate_count=block["candidate_count"],
    )


@router.get("/trend", response_model=TrendResponse)
def get_trend(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    weeks: int = Query(default=12, ge=1, le=MAX_TREND_WEEKS),
    tz: str | None = Query(default=None),
) -> TrendResponse:
    """Monday-anchored weekly buckets, oldest first, with empty weeks included."""
    zone = _resolve_zone(tz)
    starts = analytics.week_starts(zone, weeks)
    buckets = analytics.weekly_buckets(db, ctx.user_id, starts, zone)

    return TrendResponse(
        weeks=[
            TrendWeek(
                start_date=start.isoformat(),
                sessions=buckets[start]["sessions"],
                moving_s=buckets[start]["moving_s"],
                distance_m=buckets[start]["distance_m"],
                active_days=len(buckets[start]["active_days"]),
            )
            for start in starts
        ]
    )


@router.get("/records", response_model=RecordsResponse)
def get_records(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    tz: str | None = Query(default=None),
) -> RecordsResponse:
    """Personal bests: longest duration, longest distance, fastest run pace."""
    # ``tz`` is accepted for parity with the other analytics routes and to
    # reject an unknown zone; record values are timezone-independent.
    _resolve_zone(tz)
    return RecordsResponse(
        records=[
            RecordEntry(**entry)
            for entry in analytics.personal_records(db, ctx.user_id)
        ]
    )


@router.get("/sessions/{session_id}/route.geojson")
def get_route_geojson(
    session_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> JSONResponse:
    """The full recorded LineString plus start/end Points (no trimming)."""
    repo = SessionRepo(db)
    try:
        repo.get(ctx.user_id, session_id)
    except LookupError as exc:
        raise _not_found() from exc

    points = repo.list_points(ctx.user_id, session_id)
    coordinates = [
        [point.lon, point.lat]
        if point.ele_m is None
        else [point.lon, point.lat, point.ele_m]
        for point in points
    ]
    features: list[dict[str, Any]] = [
        {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": coordinates},
            "properties": {
                "activity_id": session_id,
                "point_count": len(coordinates),
            },
        }
    ]
    if points:
        for role, point in (("start", points[0]), ("end", points[-1])):
            position = (
                [point.lon, point.lat]
                if point.ele_m is None
                else [point.lon, point.lat, point.ele_m]
            )
            features.append(
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": position},
                    "properties": {"role": role, "activity_id": session_id},
                }
            )

    return JSONResponse(
        content={"type": "FeatureCollection", "features": features},
        media_type="application/geo+json",
    )


@router.get("/routes.geojson")
def get_bulk_routes_geojson(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    from_date: date | None = Query(default=None, alias="from"),  # noqa: B008 - FastAPI query idiom
    to_date: date | None = Query(default=None, alias="to"),  # noqa: B008 - FastAPI query idiom
    kind: SessionKind | None = Query(default=None),  # noqa: B008 - FastAPI query idiom
    status_filter: Literal[
        "pending", "recorded", "candidate", "dismissed", "all"
    ] = Query(default="recorded", alias="status"),
    max_points_per_route: int = Query(default=DEFAULT_ROUTE_POINTS_PER_ROUTE, ge=1),
) -> JSONResponse:
    """Every matching route as one overview FeatureCollection.

    Top-level (not under ``/sessions/``) so it cannot collide with the
    ``{session_id}`` routes. Filters keep the list endpoint's semantics:
    ``recorded`` by default, local ``from``/``to`` days inclusive. Sessions
    are visited newest first; each is decimated with
    ``stride = ceil(point_count / cap)`` and elevation is dropped. Once the
    next route would push the total over ``MAX_BULK_ROUTE_POINTS`` no further
    sessions are added and ``truncated`` is set.
    """
    cap = max(1, min(MAX_ROUTE_POINTS_PER_ROUTE, max_points_per_route))
    repo = SessionRepo(db)
    features: list[dict[str, Any]] = []
    total_points = 0
    truncated = False
    offset = 0
    while not truncated:
        batch = repo.list(
            ctx.user_id,
            from_date=None if from_date is None else from_date.isoformat(),
            to_date=None if to_date is None else to_date.isoformat(),
            kind=kind,
            status=status_filter,
            limit=MAX_LIST_LIMIT,
            offset=offset,
        )
        if not batch:
            break
        for session in batch:
            # Integer ceil(session.point_count / cap), at least 1.
            stride = max(1, -(-session.point_count // cap))
            points = repo.list_points(ctx.user_id, session.id, stride=stride, limit=cap)
            if total_points + len(points) > MAX_BULK_ROUTE_POINTS:
                truncated = True
                break
            total_points += len(points)
            features.append(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[point.lon, point.lat] for point in points],
                    },
                    "properties": {
                        "activity_id": session.id,
                        "started_at": session.started_at,
                        "kind": session.kind,
                        "point_count": len(points),
                    },
                }
            )
        if truncated or len(batch) < MAX_LIST_LIMIT:
            break
        offset += len(batch)

    return JSONResponse(
        content={
            "type": "FeatureCollection",
            "features": features,
            "session_count": len(features),
            "truncated": truncated,
            "total_points": total_points,
        },
        media_type="application/geo+json",
    )


@router.get("/sessions/{session_id}/samples", response_model=SamplesResponse)
def get_samples(
    session_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    stride: int = Query(default=1, ge=1),
    max_points: int = Query(default=DEFAULT_SAMPLE_POINTS, ge=2),
) -> SamplesResponse:
    """A decimated chart series; never more than the 10 000-point cap.

    Each sample also carries ``distance_m``: cumulative pipeline-gated
    metres in stored seq order -- legs summed only between accepted fixes
    within a segment, flat at gated-out rows and across segment
    boundaries, 0.0 before the first accepted fix -- so the final value
    matches the session's pipeline distance total. Only the stored prefix
    spanning the returned rows is loaded (chunked beyond
    ``MAX_POINTS_LIMIT``). Smoothed speed keeps its existing behaviour
    over the returned (decimated) points.
    """
    repo = SessionRepo(db)
    try:
        repo.get(ctx.user_id, session_id)
    except LookupError as exc:
        raise _not_found() from exc
    cap = max(2, min(MAX_SAMPLE_POINTS, max_points))
    points = repo.list_points(
        ctx.user_id, session_id, stride=stride, limit=cap
    )
    speeds = _smoothed_speeds(points)
    distances = (
        _sample_cumulative_distances(db, ctx.user_id, session_id, points, stride)
        if points
        else []
    )
    return SamplesResponse(
        samples=[
            SampleResponse(
                t_ms=point.t_ms,
                lat=point.lat,
                lon=point.lon,
                ele_m=point.ele_m,
                distance_m=distances[index],
                speed_mps=speeds[index],
            )
            for index, point in enumerate(points)
        ],
        stride=stride,
    )


@router.get("/sessions/{session_id}/export.gpx")
def export_gpx(
    session_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> Response:
    """Privacy-safe GPX: creator only, no device, author, or extended metadata."""
    repo = SessionRepo(db)
    try:
        session = repo.get(ctx.user_id, session_id)
    except LookupError as exc:
        raise _not_found() from exc

    points = repo.list_points(ctx.user_id, session_id)
    document = gpxpy.gpx.GPX()
    document.creator = "Potaeto"
    document.time = _parse(session.started_at)
    track = gpxpy.gpx.GPXTrack()
    document.tracks.append(track)
    segment = gpxpy.gpx.GPXTrackSegment()
    track.segments.append(segment)
    for point in points:
        # A row stored before the ingest bound (or written directly) must not
        # turn the export into a 500; clamp into the same range the wire
        # enforces now.
        t_ms = min(max(point.t_ms, 0), MAX_POINT_T_MS)
        segment.points.append(
            gpxpy.gpx.GPXTrackPoint(
                latitude=point.lat,
                longitude=point.lon,
                elevation=point.ele_m,
                time=datetime.fromtimestamp(t_ms / 1000, tz=UTC),
            )
        )

    return Response(
        content=document.to_xml(),
        media_type="application/gpx+xml",
        headers={
            "Content-Disposition": f'attachment; filename="{session.id}.gpx"'
        },
    )


@router.get("/places", response_model=PlaceListResponse)
def list_places(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> PlaceListResponse:
    """List the user's named places by name."""
    places = PlaceRepo(db).list(ctx.user_id)
    return PlaceListResponse(
        places=[PlaceResponse.from_place(place) for place in places],
        count=len(places),
    )


@router.post(
    "/places",
    response_model=PlaceResponse,
    status_code=http_status.HTTP_201_CREATED,
)
def create_place(
    payload: PlaceCreate,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> PlaceResponse:
    """Name a place once; sessions are then labelled by containment."""
    try:
        place = PlaceRepo(db).create(
            ctx.user_id,
            name=payload.name,
            lat=payload.lat,
            lon=payload.lon,
            radius_m=payload.radius_m,
            kind=payload.kind,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return PlaceResponse.from_place(place)


@router.patch("/places/{place_id}", response_model=PlaceResponse)
def patch_place(
    place_id: str,
    payload: PlacePatch,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> PlaceResponse:
    """Edit a place's name, centre, radius, or kind."""
    try:
        place = PlaceRepo(db).update(
            ctx.user_id,
            place_id,
            name=payload.name,
            lat=payload.lat,
            lon=payload.lon,
            radius_m=payload.radius_m,
            kind=payload.kind,
        )
    except LookupError as exc:
        raise _place_not_found() from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return PlaceResponse.from_place(place)


@router.delete("/places/{place_id}", status_code=http_status.HTTP_204_NO_CONTENT)
def delete_place(
    place_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> Response:
    """Hard-delete a place; linked sessions keep history with a NULL place.

    Repeats stay a 204, and a foreign id is indistinguishable from a missing
    one: :meth:`PlaceRepo.delete` only ever touches the caller's own rows, so
    one owner can neither confirm nor clear another owner's place.
    """
    PlaceRepo(db).delete(ctx.user_id, place_id)
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)


@router.post("/import", response_model=SessionResponse)
async def import_track(
    file: Annotated[UploadFile, File(...)],
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> SessionResponse | JSONResponse:
    """Import a GPX/TCX file, run the pipeline, and dedupe it.

    Identical bytes are answered from ``raw_sha256`` before parsing. A
    different file that describes an already-recorded walk is resolved by the
    same overlap rule as completion; the surviving session is returned either
    way.

    Rate limited per device: one import can be 5 MB of untrusted XML plus a
    full pipeline run, so a repeat caller waits for the next window.
    """
    enforce_rate_limit(
        request,
        f"movement:import:{ctx.device_id}",
        request.app.state.settings.rate_limit_movement_import_per_min,
    )
    filename = file.filename or ""
    try:
        raw_format = detect_format(filename, file.content_type)
    except ValueError as exc:
        raise _bad_request(exc) from exc

    data = await file.read(MAX_IMPORT_BYTES + 1)
    if len(data) > MAX_IMPORT_BYTES:
        raise HTTPException(
            status_code=http_status.HTTP_413_CONTENT_TOO_LARGE,
            detail="movement import exceeds 5 MB",
        )
    if not data:
        raise _bad_request(ValueError("movement import is empty"))

    digest = hashlib.sha256(data).hexdigest()
    existing = _session_by_raw_sha(db, ctx.user_id, digest)
    if existing is not None:
        return SessionResponse.from_session(existing)
    pending = _session_by_raw_sha(db, ctx.user_id, digest, include_pending=True)
    if pending is not None:
        # Only a pending row can reach here (anything finished was returned
        # above). A fresh one is a live concurrent import; an old one is a
        # crash leftover whose row and raw file must be cleared first.
        if not _is_stale_pending(pending):
            return _import_conflict()
        _discard_pending_owner(db, ctx.user_id, pending)

    settings = movement_settings()
    raw_path: Path | None = None
    try:
        _, raw_path = store_raw(settings, data, raw_format)
        points = parse_gpx(data) if raw_format == "gpx" else parse_tcx(data)
    except ValueError as exc:
        _remove_raw(db, raw_path, digest)
        raise _bad_request(exc) from exc

    started = datetime.fromtimestamp(min(p.t_ms for p in points) / 1000, tz=UTC)
    ended = datetime.fromtimestamp(max(p.t_ms for p in points) / 1000, tz=UTC)
    if (ended - started).total_seconds() > MAX_SESSION_SECONDS:
        _remove_raw(db, raw_path, digest)
        raise _bad_request(ValueError("session duration must not exceed 24 hours"))

    repo = SessionRepo(db)
    session = repo.create(
        ctx.user_id,
        kind="walk",
        source="import",
        started_at=_iso(started),
        ended_at=_iso(ended),
        tz_offset_min=0,
        device_id=ctx.device_id,
    )
    try:
        claimed_by = _claim_raw_sha(
            db, repo, ctx.user_id, session.id, digest, raw_format
        )
    except ImportInProgress:
        _remove_raw(db, raw_path, digest)
        return _import_conflict()
    except sqlite3.IntegrityError:
        _remove_raw(db, raw_path, digest)
        raise
    if claimed_by is not None:
        _remove_raw(db, raw_path, digest)
        return SessionResponse.from_session(claimed_by)
    repo.add_points(ctx.user_id, session.id, points)
    session = repo.get(ctx.user_id, session.id)

    generated: list[Event] = []
    try:
        derived = compute(
            points, [], source="import", generated_events=generated
        )
    except ValueError as exc:
        repo.hard_delete(ctx.user_id, session.id)
        _remove_raw(db, raw_path, digest)
        raise _bad_request(exc) from exc

    if derived.status == "discard":
        repo.hard_delete(ctx.user_id, session.id)
        _remove_raw(db, raw_path, digest)
        raise _bad_request(ValueError("imported track is too short to record"))

    duplicates = _duplicate_candidates(repo, ctx.user_id, session, started, ended)
    incoming_span = ended - started
    beating = next(
        (
            other
            for other in duplicates
            if not _incoming_wins(session, incoming_span, other)
        ),
        None,
    )

    if beating is not None:
        repo.hard_delete(ctx.user_id, session.id)
        _remove_raw(db, raw_path, digest)
        return SessionResponse.from_session(beating)

    orphaned_raw: list[tuple[Path, str]] = []
    with repo.write_transaction():
        for other in duplicates:
            repo.hard_delete(ctx.user_id, other.id)
            if other.raw_sha256:
                orphaned_raw.append(
                    (
                        _raw_path(other.raw_sha256, other.raw_format),
                        other.raw_sha256,
                    )
                )
        repo.replace_laps(ctx.user_id, session.id, derived.laps)
        _persist_generated_events(repo, ctx.user_id, session.id, generated)
        place = _resolve_place(PlaceRepo(db), ctx.user_id, points)
        if place is not None:
            repo.update(ctx.user_id, session.id, place_id=place.id)
        try:
            session = repo.set_derived(ctx.user_id, session.id, derived)
        except ValueError as exc:  # pragma: no cover - pipeline output validated
            raise _bad_request(exc) from exc

    # A losing import's raw bytes are removed only after the commit, and only
    # when no surviving row (possibly another owner's) still shares them.
    for orphan_path, orphan_sha in orphaned_raw:
        _remove_raw(db, orphan_path, orphan_sha)

    return SessionResponse.from_session(session)


RouteProfile = Literal["foot"]
Longitude = Annotated[
    float, Field(ge=-180.0, le=180.0, allow_inf_nan=False, strict=True)
]
Latitude = Annotated[
    float, Field(ge=-90.0, le=90.0, allow_inf_nan=False, strict=True)
]
RoutePosition = tuple[Longitude, Latitude]


class _RouteModel(BaseModel):
    """New route models accept Python field names and emit camelCase aliases."""

    model_config = ConfigDict(populate_by_name=True)


class RouteWaypoint(_RouteModel):
    """One requested planning waypoint in decimal degrees."""

    lat: Latitude
    lon: Longitude


class RouteGeometry(_RouteModel):
    """A bounded GeoJSON LineString; positions are always ``[lon, lat]``."""

    type: Literal["LineString"]
    coordinates: list[RoutePosition] = Field(
        min_length=2, max_length=MAX_ROUTE_GEOMETRY_POINTS
    )


class RouteStep(_RouteModel):
    """One OSRM maneuver normalized for the movement client."""

    index: int = Field(ge=0)
    distance_m: float = Field(alias="distanceM", ge=0, allow_inf_nan=False, strict=True)
    duration_s: float = Field(alias="durationS", ge=0, allow_inf_nan=False, strict=True)
    name: str = Field(max_length=300)
    type: str = Field(max_length=80)
    modifier: str | None = Field(default=None, max_length=80)
    location: RoutePosition


class _SnappedWaypoint(_RouteModel):
    location: RoutePosition


class _NonFiniteJSON(ValueError):
    """A JSON number that cannot be represented as a finite float."""


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise _NonFiniteJSON
    return number


def _reject_json_constant(value: str) -> float:
    raise _NonFiniteJSON


async def _reject_non_finite_json(request: Request) -> None:
    """Reject NaN/Infinity before Pydantic puts them in a 422 response body."""
    raw = await request.body()
    if not raw:
        return
    try:
        json.loads(
            raw,
            parse_float=_finite_json_float,
            parse_constant=_reject_json_constant,
        )
    except _NonFiniteJSON as exc:
        raise HTTPException(
            status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="non-finite numbers are not supported",
        ) from exc
    except (TypeError, ValueError):
        # Ordinary malformed JSON is handled by FastAPI's request parser.
        return


def _validate_waypoint_limit(value: list[RouteWaypoint]) -> list[RouteWaypoint]:
    """Apply the configured cap without allowing it above the storage contract."""
    cap = min(MAX_ROUTE_WAYPOINTS, movement_settings().router_max_waypoints)
    if len(value) > cap:
        raise ValueError(f"waypoints must contain at most {cap} points")
    return value


class _RouteWaypointsIn(_RouteModel):
    waypoints: list[RouteWaypoint] = Field(
        min_length=2, max_length=MAX_ROUTE_WAYPOINTS
    )

    @field_validator("waypoints")
    @classmethod
    def cap_waypoints(cls, value: list[RouteWaypoint]) -> list[RouteWaypoint]:
        return _validate_waypoint_limit(value)


class RoutePlanIn(_RouteWaypointsIn):
    profile: RouteProfile = "foot"


class PlannedRouteCreate(_RouteWaypointsIn):
    name: str = Field(min_length=1, max_length=MAX_ROUTE_NAME_CHARS)
    profile: RouteProfile = "foot"
    geometry: RouteGeometry
    steps: list[RouteStep] = Field(default_factory=list, max_length=MAX_ROUTE_STEPS)
    distance_m: float = Field(alias="distanceM", ge=0, allow_inf_nan=False, strict=True)
    duration_s: int = Field(alias="durationS", ge=0, strict=True)


class PlannedRoutePatch(_RouteModel):
    name: str = Field(min_length=1, max_length=MAX_ROUTE_NAME_CHARS)


class RoutePlanResponse(_RouteModel):
    geometry: RouteGeometry
    distance_m: float = Field(alias="distanceM", ge=0)
    duration_s: int = Field(alias="durationS", ge=0)
    steps: list[RouteStep] = Field(max_length=MAX_ROUTE_STEPS)
    waypoints: list[RoutePosition] = Field(
        min_length=2, max_length=MAX_ROUTE_WAYPOINTS
    )
    provider: Literal["osrm"]


class PlannedRouteResponse(_RouteModel):
    id: str
    user_id: str = Field(alias="userId")
    name: str
    profile: RouteProfile
    waypoints: list[RouteWaypoint]
    geometry: RouteGeometry
    steps: list[RouteStep]
    distance_m: float = Field(alias="distanceM")
    duration_s: int = Field(alias="durationS")
    created_at: str = Field(alias="createdAt")
    updated_at: str = Field(alias="updatedAt")

    @classmethod
    def from_route(cls, route: PlannedRoute) -> PlannedRouteResponse:
        return cls(
            id=route.id,
            user_id=route.user_id,
            name=route.name,
            profile=route.profile,
            waypoints=[RouteWaypoint.model_validate(item) for item in route.waypoints],
            geometry=RouteGeometry.model_validate(route.geometry),
            steps=[RouteStep.model_validate(item) for item in route.steps],
            distance_m=route.distance_m,
            duration_s=route.duration_s,
            created_at=route.created_at,
            updated_at=route.updated_at,
        )


class PlannedRouteListResponse(_RouteModel):
    routes: list[PlannedRouteResponse]
    count: int


def _planned_route_not_found() -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_404_NOT_FOUND,
        detail="planned route not found",
    )


def _router_unavailable() -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_502_BAD_GATEWAY,
        detail={"code": "router_unavailable", "message": "routing service unavailable"},
    )


def _map_osrm_response(body: Any) -> RoutePlanResponse:
    """Validate and normalize an OSRM route response without exposing details."""
    if not isinstance(body, dict) or body.get("code") != "Ok":
        raise ValueError("invalid router response")
    routes = body.get("routes")
    if not isinstance(routes, list) or not routes or not isinstance(routes[0], dict):
        raise ValueError("missing router route")
    route = routes[0]

    raw_distance = route["distance"]
    raw_duration = route["duration"]
    if (
        isinstance(raw_distance, bool)
        or not isinstance(raw_distance, (int, float))
        or isinstance(raw_duration, bool)
        or not isinstance(raw_duration, (int, float))
    ):
        raise TypeError("invalid router metrics")
    distance = float(raw_distance)
    duration = float(raw_duration)
    if (
        not math.isfinite(distance)
        or distance < 0
        or not math.isfinite(duration)
        or duration < 0
    ):
        raise ValueError("invalid router metrics")

    geometry = RouteGeometry.model_validate(route["geometry"])
    raw_waypoints = body["waypoints"]
    if not isinstance(raw_waypoints, list):
        raise TypeError("invalid snapped waypoints")
    snapped = [
        _SnappedWaypoint.model_validate(item).location for item in raw_waypoints
    ]

    legs = route["legs"]
    if not isinstance(legs, list):
        raise TypeError("invalid router legs")
    steps: list[RouteStep] = []
    for leg in legs:
        if not isinstance(leg, dict) or not isinstance(leg.get("steps"), list):
            raise TypeError("invalid router steps")
        for step in leg["steps"]:
            if not isinstance(step, dict) or not isinstance(step.get("maneuver"), dict):
                raise TypeError("invalid router step")
            maneuver = step["maneuver"]
            steps.append(
                RouteStep(
                    index=len(steps),
                    distance_m=step["distance"],
                    duration_s=step["duration"],
                    name=step["name"],
                    type=maneuver["type"],
                    modifier=maneuver.get("modifier"),
                    location=maneuver["location"],
                )
            )

    return RoutePlanResponse(
        geometry=geometry,
        distance_m=distance,
        duration_s=round(duration),
        steps=steps,
        waypoints=snapped,
        provider="osrm",
    )


@router.post(
    "/routes/plan",
    response_model=RoutePlanResponse,
    dependencies=[Depends(_reject_non_finite_json)],
)
async def plan_route(
    payload: RoutePlanIn,
    request: Request,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> RoutePlanResponse:
    """Proxy a foot route through OSRM without auditing or logging coordinates."""
    enforce_rate_limit(
        request, f"movement:route-plan:{ctx.device_id}", ROUTE_PLAN_RATE_LIMIT
    )
    settings = movement_settings()
    coordinates = ";".join(
        f"{waypoint.lon},{waypoint.lat}" for waypoint in payload.waypoints
    )
    url = f"{settings.router_url.rstrip('/')}/route/v1/foot/{coordinates}"
    try:
        # Use the transport directly: AsyncClient's INFO request log includes the
        # coordinate-bearing path. The timeout extension keeps the same bound.
        router_request = httpx.Request(
            "GET",
            url,
            params={
                "overview": "full",
                "geometries": "geojson",
                "steps": "true",
            },
            # The public foot router rejects clients without an identifying
            # User-Agent (403), even though a bare curl succeeds.
            headers={
                "User-Agent": "PotaetoMovement/1.0",
                "Accept": "application/json",
            },
            extensions={"timeout": httpx.Timeout(settings.router_timeout_s).as_dict()},
        )
        async with httpx.AsyncHTTPTransport() as transport:
            response = await transport.handle_async_request(router_request)
            try:
                await response.aread()
                if not 200 <= response.status_code < 300:
                    raise ValueError("router returned a non-success status")
                return _map_osrm_response(response.json())
            finally:
                await response.aclose()
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OverflowError,
    ) as exc:
        raise _router_unavailable() from exc


@router.post(
    "/routes",
    response_model=PlannedRouteResponse,
    status_code=http_status.HTTP_201_CREATED,
    dependencies=[Depends(_reject_non_finite_json)],
)
def create_planned_route(
    payload: PlannedRouteCreate,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> PlannedRouteResponse:
    """Save a planned or client-side fallback route for the current user."""
    try:
        route = PlannedRouteRepo(db).create(
            ctx.user_id,
            name=payload.name,
            profile=payload.profile,
            waypoints=[item.model_dump(mode="json") for item in payload.waypoints],
            geometry=payload.geometry.model_dump(mode="json"),
            steps=[item.model_dump(by_alias=True, mode="json") for item in payload.steps],
            distance_m=payload.distance_m,
            duration_s=payload.duration_s,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return PlannedRouteResponse.from_route(route)


@router.get("/routes", response_model=PlannedRouteListResponse)
def list_planned_routes(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    limit: int = Query(default=50, ge=1, le=MAX_LIST_LIMIT),
) -> PlannedRouteListResponse:
    routes = PlannedRouteRepo(db).list(ctx.user_id, limit=limit)
    return PlannedRouteListResponse(
        routes=[PlannedRouteResponse.from_route(route) for route in routes],
        count=len(routes),
    )


@router.get("/routes/{route_id}", response_model=PlannedRouteResponse)
def get_planned_route(
    route_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> PlannedRouteResponse:
    try:
        route = PlannedRouteRepo(db).get(ctx.user_id, route_id)
    except LookupError as exc:
        raise _planned_route_not_found() from exc
    return PlannedRouteResponse.from_route(route)


@router.patch("/routes/{route_id}", response_model=PlannedRouteResponse)
def rename_planned_route(
    route_id: str,
    payload: PlannedRoutePatch,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> PlannedRouteResponse:
    try:
        route = PlannedRouteRepo(db).rename(ctx.user_id, route_id, payload.name)
    except LookupError as exc:
        raise _planned_route_not_found() from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return PlannedRouteResponse.from_route(route)


@router.delete("/routes/{route_id}", status_code=http_status.HTTP_204_NO_CONTENT)
def delete_planned_route(
    route_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> Response:
    """Delete idempotently, but never confirm or remove another user's route."""
    row = fetch_one(
        db, "SELECT user_id FROM movement_planned_routes WHERE id = ?", (route_id,)
    )
    if row is not None and row["user_id"] != ctx.user_id:
        raise _planned_route_not_found()
    PlannedRouteRepo(db).delete(ctx.user_id, route_id)
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)


__all__ = ["router"]

