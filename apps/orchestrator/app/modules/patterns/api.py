"""Pattern catalogue and awareness endpoints.

The catalogue is app-database only; detection is the one route that reads the
sensor stores, so missing telemetry paths turn into a clear 503 there and never
break list/name/feedback. Every route sits behind ``require_device``; the manual
detector run additionally reuses the fail-closed admin guard.

Responses are the compact wire contract the PWA codes against: pattern and
episode rows plus aggregated "what else changed" deltas. Raw telemetry rows are
never returned from these endpoints.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from app.api.admin import require_admin
from app.auth.dependencies import AuthContext, get_db, require_device
from app.config import get_settings
from app.modules.patterns.repo import Episode, Pattern
from app.modules.patterns.service import (
    DetectionBusy,
    DetectionUnavailable,
    PatternService,
    pattern_summary,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["patterns"])

PatternStatus = Literal["candidate", "named", "ignored", "paused", "merged"]
Verdict = Literal["confirmed", "rejected"]

_WINDOW_PATTERN = re.compile(r"^(\d+)([hd])$")
_DEFAULT_WINDOW_HOURS = 24
_DEFAULT_WINDOW = f"{_DEFAULT_WINDOW_HOURS}h"
_MAX_WINDOW_HOURS = 24 * 30


# -- response models -------------------------------------------------------


class PatternInfo(BaseModel):
    """One pattern as displayed by the catalogue."""

    id: str
    name: str | None
    scope: str
    kind: str
    status: str
    confidence: float
    occurrence_count: int
    first_seen_ms: int
    last_seen_ms: int
    next_expected_ms: int | None
    summary: str
    signature: dict[str, Any]
    schedule: dict[str, Any]
    created_by: str
    notes: str
    updated_at: str

    @classmethod
    def from_pattern(cls, pattern: Pattern) -> PatternInfo:
        return cls(
            id=pattern.id,
            name=pattern.name,
            scope=pattern.scope,
            kind=pattern.kind,
            status=pattern.status,
            confidence=pattern.confidence,
            occurrence_count=pattern.occurrence_count,
            first_seen_ms=pattern.first_seen_ms,
            last_seen_ms=pattern.last_seen_ms,
            next_expected_ms=pattern.next_expected_ms,
            summary=pattern_summary(pattern),
            signature=pattern.signature_json or {},
            schedule=pattern.schedule_json or {},
            created_by=pattern.created_by,
            notes=pattern.notes,
            updated_at=pattern.updated_at,
        )


class EpisodeInfo(BaseModel):
    """One detected occurrence, without the raw telemetry behind it."""

    id: str
    pattern_id: str | None
    scope: str
    kind: str
    start_ms: int
    end_ms: int
    score: float
    quality: float
    signals: dict[str, Any]
    evidence: dict[str, Any]
    status: str
    notified_at: str | None

    @classmethod
    def from_episode(cls, episode: Episode) -> EpisodeInfo:
        return cls(
            id=episode.id,
            pattern_id=episode.pattern_id,
            scope=episode.scope,
            kind=episode.kind,
            start_ms=episode.start_ms,
            end_ms=episode.end_ms,
            score=episode.score,
            quality=episode.quality,
            signals=episode.signals_json or {},
            evidence=episode.evidence_json or {},
            status=episode.status,
            notified_at=episode.notified_at,
        )


class WhatElseChanged(BaseModel):
    """One co-occurring metric movement in the pattern's window."""

    metric: str
    delta: float
    window: str


class PatternListResponse(BaseModel):
    patterns: list[PatternInfo]


class CandidateList(BaseModel):
    candidates: list[PatternInfo]


class PatternDetail(BaseModel):
    pattern: PatternInfo
    occurrences: list[EpisodeInfo]
    what_else_changed: list[WhatElseChanged]


class EpisodeListResponse(BaseModel):
    episodes: list[EpisodeInfo]


class AwarenessContext(BaseModel):
    """The agent/debug snapshot; blocks stay loose for forward compatibility."""

    room: dict[str, Any] | None
    host: dict[str, Any] | None
    episodes: list[EpisodeInfo]
    patterns: list[PatternInfo]
    alerts: list[dict[str, Any]]
    data_quality: dict[str, Any]
    generated_at: str


class AwarenessConfigResponse(BaseModel):
    """Server capabilities the phone checks before loading Patterns.

    This is deliberately a small, non-sensitive snapshot: it tells the client
    whether Insights is enabled and whether the telemetry stores exist, without
    exposing filesystem paths, credentials, or model configuration.
    """

    enabled: bool
    timezone: str
    max_notes_per_day: int
    quiet_hours: str
    telemetry_source: str
    patterns_available: bool
    version: str


class RunDetectionResponse(BaseModel):
    episodes: int
    candidates: int
    matched: int
    notified: int


class DeleteResponse(BaseModel):
    ok: bool


# -- request bodies --------------------------------------------------------


class NameRequest(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    notes: str = Field(default="", max_length=4000)


class PatternPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=300)
    status: PatternStatus | None = None
    notes: str | None = Field(default=None, max_length=4000)


class MergeRequest(BaseModel):
    other_id: str = Field(min_length=1)


class FeedbackRequest(BaseModel):
    verdict: Verdict


# -- dependencies ----------------------------------------------------------


def get_pattern_service(
    request: Request,
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> PatternService:
    """Build the service from the paths, timezone, and note policy the app uses.

    Timezone comes from ``app.state.settings`` so the manual detector, the
    scheduled jobs, and the awareness context all agree on local days. The
    notifier's daily cap and quiet window are forwarded from the same Settings,
    so an app built with custom values does not silently fall back to the
    process-wide defaults.
    """
    state = request.app.state
    settings = getattr(state, "settings", None)
    return PatternService(
        db,
        telemetry_db_path=getattr(state, "telemetry_db_path", None),
        host_db_path=getattr(state, "host_db_path", None),
        timezone=getattr(settings, "user_tz", None) or "UTC",
        max_notes_per_day=getattr(
            settings, "awareness_max_notes_per_day", None
        ),
        quiet_hours=getattr(settings, "awareness_quiet_hours", None),
    )


ServiceDep = Annotated[PatternService, Depends(get_pattern_service)]
DeviceDep = Annotated[AuthContext, Depends(require_device)]


# -- helpers ---------------------------------------------------------------


def _not_found(what: str = "pattern") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail=f"{what} not found"
    )


def _bad_request(exc: ValueError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
    )


def _parse_window(value: str) -> int:
    """Parse ``24h``/``7d`` into hours, clamping to a month."""
    match = _WINDOW_PATTERN.match(value.strip().lower())
    if match is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="window must look like '24h' or '7d'",
        )
    amount = int(match.group(1))
    hours = amount if match.group(2) == "h" else amount * 24
    return max(1, min(_MAX_WINDOW_HOURS, hours))


def _iso_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _awareness_payload(
    service: PatternService, window_hours: int
) -> AwarenessContext:
    """Prefer Task 6's context builder; fall back to a catalogue snapshot.

    The richer room/host/alerts block lands with the awareness-context task. The
    endpoint still answers with the exact same shape until then, so the PWA can
    ship and code against it.
    """
    try:
        from app.modules.patterns.context import (  # type: ignore[import-untyped]
            build_awareness_context,
        )
    except ImportError:
        return _catalogue_context(service, window_hours)
    try:
        payload = build_awareness_context(
            service.db,
            telemetry_db_path=service.telemetry_db_path,
            host_db_path=service.host_db_path,
            window_hours=window_hours,
            timezone=service.timezone,
        )
    except Exception:
        logger.warning("awareness context builder failed", exc_info=True)
        return _catalogue_context(service, window_hours)
    return AwarenessContext.model_validate(payload)


def _catalogue_context(
    service: PatternService, window_hours: int
) -> AwarenessContext:
    since_ms = int(datetime.now(UTC).timestamp() * 1000) - (
        window_hours * 3_600_000
    )
    named = [
        PatternInfo.from_pattern(pattern)
        for pattern in service.list_patterns(status="named")
    ]
    return AwarenessContext(
        room=None,
        host=None,
        episodes=[
            EpisodeInfo.from_episode(episode)
            for episode in service.recent_episodes(
                since_ms=since_ms, limit=100
            )
        ],
        patterns=named,
        alerts=[],
        data_quality={
            "telemetry_available": service.telemetry_db_path is not None,
            "host_available": service.host_db_path is not None,
            "window_hours": window_hours,
        },
        generated_at=_iso_now(),
    )


# -- catalogue routes ------------------------------------------------------


@router.get("/v1/patterns", response_model=PatternListResponse)
def list_patterns(
    ctx: DeviceDep,
    service: ServiceDep,
    status_filter: Annotated[
        PatternStatus | None, Query(alias="status")
    ] = None,
    scope: str | None = Query(default=None),
) -> PatternListResponse:
    """List patterns, newest seen first, optionally filtered."""
    del ctx
    try:
        patterns = service.list_patterns(status=status_filter, scope=scope)
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return PatternListResponse(
        patterns=[PatternInfo.from_pattern(pattern) for pattern in patterns]
    )


@router.get("/v1/patterns/candidates", response_model=CandidateList)
def list_candidates(
    ctx: DeviceDep,
    service: ServiceDep,
) -> CandidateList:
    """List unnamed candidates waiting for a name."""
    del ctx
    return CandidateList(
        candidates=[
            PatternInfo.from_pattern(pattern)
            for pattern in service.candidates()
        ]
    )


@router.get("/v1/patterns/{pattern_id}", response_model=PatternDetail)
def get_pattern(
    pattern_id: str,
    ctx: DeviceDep,
    service: ServiceDep,
) -> PatternDetail:
    """Fetch one pattern with its recent occurrences and correlated changes."""
    del ctx
    pattern = service.get_pattern(pattern_id)
    if pattern is None:
        raise _not_found()
    occurrences = service.occurrences(pattern_id)
    return PatternDetail(
        pattern=PatternInfo.from_pattern(pattern),
        occurrences=[
            EpisodeInfo.from_episode(episode) for episode in occurrences
        ],
        what_else_changed=[
            WhatElseChanged.model_validate(change)
            for change in service.what_else_changed(pattern, occurrences)
        ],
    )


@router.post("/v1/patterns/{pattern_id}/name", response_model=PatternInfo)
def name_pattern(
    pattern_id: str,
    payload: NameRequest,
    ctx: DeviceDep,
    service: ServiceDep,
) -> PatternInfo:
    """Name a candidate, promoting it to a tracked pattern."""
    del ctx
    try:
        pattern = service.name_pattern(
            pattern_id, payload.name, payload.notes
        )
    except LookupError as exc:
        raise _not_found() from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return PatternInfo.from_pattern(pattern)


@router.patch("/v1/patterns/{pattern_id}", response_model=PatternInfo)
def update_pattern(
    pattern_id: str,
    payload: PatternPatch,
    ctx: DeviceDep,
    service: ServiceDep,
) -> PatternInfo:
    """Rename, pause, ignore, or annotate a pattern."""
    del ctx
    fields = payload.model_dump(exclude_unset=True, exclude_none=True)
    try:
        pattern = service.update_pattern(pattern_id, **fields)
    except LookupError as exc:
        raise _not_found() from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return PatternInfo.from_pattern(pattern)


@router.post("/v1/patterns/{pattern_id}/merge", response_model=PatternInfo)
def merge_patterns(
    pattern_id: str,
    payload: MergeRequest,
    ctx: DeviceDep,
    service: ServiceDep,
) -> PatternInfo:
    """Absorb another pattern into this one."""
    del ctx
    try:
        pattern = service.merge_patterns(pattern_id, payload.other_id)
    except LookupError as exc:
        raise _not_found() from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return PatternInfo.from_pattern(pattern)


@router.delete("/v1/patterns/{pattern_id}", response_model=DeleteResponse)
def delete_pattern(
    pattern_id: str,
    ctx: DeviceDep,
    service: ServiceDep,
) -> DeleteResponse:
    """Delete a pattern and every occurrence linked to it."""
    del ctx
    try:
        service.delete_pattern(pattern_id)
    except LookupError as exc:
        raise _not_found() from exc
    return DeleteResponse(ok=True)


@router.post(
    "/v1/patterns/{pattern_id}/occurrences/{episode_id}/feedback",
    response_model=EpisodeInfo,
)
def record_feedback(
    pattern_id: str,
    episode_id: str,
    payload: FeedbackRequest,
    ctx: DeviceDep,
    service: ServiceDep,
) -> EpisodeInfo:
    """Confirm or reject one occurrence of a pattern."""
    del ctx
    pattern = service.get_pattern(pattern_id)
    if pattern is None:
        raise _not_found()
    episode = service.get_episode(episode_id)
    if episode is None or episode.pattern_id != pattern_id:
        raise _not_found("episode")
    try:
        updated = service.record_feedback(episode_id, payload.verdict)
    except LookupError as exc:
        raise _not_found("episode") from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return EpisodeInfo.from_episode(updated)


# -- awareness routes ------------------------------------------------------


@router.get("/v1/episodes", response_model=EpisodeListResponse)
def list_episodes(
    ctx: DeviceDep,
    service: ServiceDep,
    since: int | None = Query(default=None, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
) -> EpisodeListResponse:
    """List recent episodes newest first (epoch-millisecond ``since``)."""
    del ctx
    return EpisodeListResponse(
        episodes=[
            EpisodeInfo.from_episode(episode)
            for episode in service.recent_episodes(
                since_ms=since, limit=limit
            )
        ]
    )


@router.get("/v1/awareness/config", response_model=AwarenessConfigResponse)
def awareness_config(
    ctx: DeviceDep,
    request: Request,
) -> AwarenessConfigResponse:
    """Report whether Insights is usable on this server.

    The phone calls this before any catalogue route so an older production
    core (no Insights endpoints) or a server with the feature switched off
    gets a clear message instead of a cascade of 404s.
    """
    del ctx
    state = request.app.state
    settings = getattr(state, "settings", None) or get_settings()
    return AwarenessConfigResponse(
        enabled=settings.awareness_enabled,
        timezone=settings.user_tz,
        max_notes_per_day=settings.awareness_max_notes_per_day,
        quiet_hours=settings.awareness_quiet_hours,
        telemetry_source=settings.telemetry_source,
        patterns_available=getattr(state, "telemetry_db_path", None)
        is not None,
        version=settings.version,
    )


@router.get("/v1/awareness/context", response_model=AwarenessContext)
def awareness_context(
    ctx: DeviceDep,
    service: ServiceDep,
    window: str = Query(default=_DEFAULT_WINDOW),
) -> AwarenessContext:
    """Return the compact room/host/pattern snapshot for the agent."""
    del ctx
    return _awareness_payload(service, _parse_window(window))


@router.post(
    "/v1/awareness/run",
    response_model=RunDetectionResponse,
    dependencies=[Depends(require_admin)],
)
def run_awareness(
    ctx: DeviceDep,
    service: ServiceDep,
) -> RunDetectionResponse:
    """Run detection and matching now (admin-only)."""
    del ctx
    try:
        counts = service.run_detection(notify=True)
    except DetectionBusy as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except DetectionUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"telemetry store unavailable: {exc}",
        ) from exc
    return RunDetectionResponse(**counts)


__all__ = [
    "AwarenessConfigResponse",
    "AwarenessContext",
    "CandidateList",
    "EpisodeInfo",
    "PatternDetail",
    "PatternInfo",
    "PatternListResponse",
    "get_pattern_service",
    "router",
]
