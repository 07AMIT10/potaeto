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

import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi import status as http_status
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.api.rate_limit import enforce_rate_limit
from app.audit import audit_safely
from app.auth.dependencies import AuthContext, get_db, require_device
from app.db.repositories.base import dump_json, fetch_one
from app.db.repositories.movement import (
    MAX_LIST_LIMIT,
    PlaceRepo,
    SessionRepo,
)
from app.movement.pipeline import compute
from app.movement.settings import MAX_ACCURACY_M
from app.movement.types import Event, Place, Point, Session

router = APIRouter(prefix="/v1/movement", tags=["movement"])

#: One upload chunk may not exceed this many raw samples (design limit).
MAX_CHUNK_POINTS = 1000
#: A completed session may not span more than one day.
MAX_SESSION_SECONDS = 24 * 60 * 60
#: Duplicate detection compares sessions that started this close together.
DEDUPE_START_WINDOW = timedelta(minutes=10)
#: A duplicate must overlap by more than this fraction of the shorter session.
DEDUPE_MIN_OVERLAP = 0.5
#: Capture precedence when two sessions describe the same walk.
SOURCE_PRECEDENCE = {"tap": 3, "manual": 3, "import": 2, "auto": 1}
#: The place-label rule looks at this many of the first accepted fixes.
PLACE_FIX_COUNT = 3
#: Audit kind for a hard session delete.
DELETE_AUDIT_KIND = "movement.session.delete"

SessionKind = Literal["walk", "run", "other"]
SessionSource = Literal["auto", "tap", "manual", "import"]
SessionStatus = Literal["pending", "recorded", "candidate", "dismissed"]
PatchedStatus = Literal["recorded", "candidate", "dismissed"]
EventKind = Literal["pause", "resume", "gps_gap"]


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


class PointIn(BaseModel):
    """One raw fix in an upload chunk."""

    t_ms: int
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


class EventsIn(BaseModel):
    """A batch of timeline events."""

    events: list[EventIn] = Field(default_factory=list)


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
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> CompleteResponse:
    """Run the pipeline, dedupe, and promote (or delete) the pending session."""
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
        if duplicates:
            surviving_id = session.id

        _set_ended_at(repo, ctx.user_id, session_id, _iso(ended))
        repo.replace_laps(ctx.user_id, session_id, derived.laps)
        _persist_generated_events(repo, ctx.user_id, session_id, generated)

        place = _resolve_place(PlaceRepo(db), ctx.user_id, points)
        if place is not None:
            repo.update(ctx.user_id, session_id, place_id=place.id)

        try:
            session = repo.set_derived(ctx.user_id, session_id, derived)
        except ValueError as exc:  # pragma: no cover - pipeline output validated
            raise _bad_request(exc) from exc

    return CompleteResponse(
        status=derived.status or session.status,
        session=SessionResponse.from_session(session),
        surviving_id=surviving_id,
    )


@router.get("/sessions", response_model=SessionListResponse)
def list_sessions(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    kind: SessionKind | None = Query(default=None),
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
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> SessionDetailResponse:
    """Fetch one session with its laps, events, and resolved place."""
    repo = SessionRepo(db)
    try:
        session = repo.get(ctx.user_id, session_id)
    except LookupError as exc:
        raise _not_found() from exc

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
        repo.get(ctx.user_id, session_id)
    except LookupError as exc:
        # A foreign id is indistinguishable from a missing one. The audit row
        # written by the successful delete is what makes a replay a 204.
        if _was_deleted(db, ctx.user_id, session_id):
            return Response(status_code=http_status.HTTP_204_NO_CONTENT)
        raise _not_found() from exc

    repo.hard_delete(ctx.user_id, session_id)
    audit_safely(
        db,
        ctx.user_id,
        DELETE_AUDIT_KIND,
        session_id,
        {"device_id": ctx.device_id},
    )
    return Response(status_code=http_status.HTTP_204_NO_CONTENT)


@router.post(
    "/sessions/{session_id}/recompute", response_model=SessionResponse
)
def recompute_session(
    session_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> SessionResponse:
    """Rebuild derived numbers and laps from the immutable raw samples."""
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


__all__ = ["router"]
