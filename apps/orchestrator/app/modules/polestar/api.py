"""Polestar endpoints at `/v1/polestar`.

Goals, weighted milestones, the progress ledger, and the Plan/Journey
timelines. Every route authenticates a paired device and scopes all reads and
writes to ``ctx.user_id``; a foreign id is reported as 404 so callers cannot
confirm that another user's row exists.
"""

from __future__ import annotations

import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field

from app.auth.dependencies import AuthContext, get_db, require_device
from app.modules.polestar.repo import (
    GOAL_STATUSES,
    HORIZONS,
    MILESTONE_STATUSES,
    PROGRESS_SOURCES,
    Goal,
    GoalDetail,
    GoalRepo,
    GoalSummary,
    Milestone,
    MilestoneRepo,
    ProgressEvent,
    ProgressRepo,
)

router = APIRouter(prefix="/v1/polestar", tags=["polestar"])

GoalStatus = Literal["active", "paused", "achieved", "abandoned"]
Horizon = Literal["life", "10y", "5y", "3y", "1y", "quarter", "custom"]
MilestoneStatus = Literal["pending", "done", "missed", "cancelled"]
ProgressSource = Literal["voice", "chat", "manual", "derived"]

# Keep the Literal aliases and the repository constants from drifting apart.
assert set(GOAL_STATUSES) == set(GoalStatus.__args__)
assert set(HORIZONS) == set(Horizon.__args__)
assert set(MILESTONE_STATUSES) == set(MilestoneStatus.__args__)
assert set(PROGRESS_SOURCES) == set(ProgressSource.__args__)


class MilestoneResponse(BaseModel):
    id: str
    goal_id: str
    user_id: str
    title: str
    due_date: str | None
    status: str
    weight: float
    completed_at: str | None
    created_at: str
    updated_at: str

    @classmethod
    def from_milestone(cls, milestone: Milestone) -> MilestoneResponse:
        return cls(
            id=milestone.id,
            goal_id=milestone.goal_id,
            user_id=milestone.user_id,
            title=milestone.title,
            due_date=milestone.due_date,
            status=milestone.status,
            weight=milestone.weight,
            completed_at=milestone.completed_at,
            created_at=milestone.created_at,
            updated_at=milestone.updated_at,
        )


class ProgressResponse(BaseModel):
    id: str
    goal_id: str
    user_id: str
    milestone_id: str | None
    occurred_on: str
    delta: float
    metric: str | None
    note: str
    note_id: str | None
    source: str
    created_at: str

    @classmethod
    def from_event(cls, event: ProgressEvent) -> ProgressResponse:
        return cls(
            id=event.id,
            goal_id=event.goal_id,
            user_id=event.user_id,
            milestone_id=event.milestone_id,
            occurred_on=event.occurred_on,
            delta=event.delta,
            metric=event.metric,
            note=event.note,
            note_id=event.note_id,
            source=event.source,
            created_at=event.created_at,
        )


class GoalResponse(BaseModel):
    id: str
    user_id: str
    title: str
    why: str
    horizon: str
    status: str
    start_date: str | None
    target_date: str | None
    achieved_at: str | None
    parent_id: str | None
    color: str | None
    icon: str | None
    created_at: str
    updated_at: str

    @classmethod
    def from_goal(cls, goal: Goal) -> GoalResponse:
        return cls(
            id=goal.id,
            user_id=goal.user_id,
            title=goal.title,
            why=goal.why,
            horizon=goal.horizon,
            status=goal.status,
            start_date=goal.start_date,
            target_date=goal.target_date,
            achieved_at=goal.achieved_at,
            parent_id=goal.parent_id,
            color=goal.color,
            icon=goal.icon,
            created_at=goal.created_at,
            updated_at=goal.updated_at,
        )


class GoalSummaryResponse(GoalResponse):
    progress_pct: float
    milestone_total: int
    milestone_done: int
    event_count: int
    last_event_on: str | None
    days_remaining: int | None
    next_milestone: MilestoneResponse | None

    @classmethod
    def from_summary(cls, summary: GoalSummary) -> GoalSummaryResponse:
        base = GoalResponse.from_goal(summary.goal)
        return cls(
            **base.model_dump(),
            progress_pct=summary.progress_pct,
            milestone_total=summary.milestone_total,
            milestone_done=summary.milestone_done,
            event_count=summary.event_count,
            last_event_on=summary.last_event_on,
            days_remaining=summary.days_remaining,
            next_milestone=(
                MilestoneResponse.from_milestone(summary.next_milestone)
                if summary.next_milestone is not None
                else None
            ),
        )


class GoalListResponse(BaseModel):
    goals: list[GoalSummaryResponse]
    count: int


class GoalDetailResponse(BaseModel):
    goal: GoalResponse
    milestones: list[MilestoneResponse]
    events: list[ProgressResponse]
    summary: GoalSummaryResponse

    @classmethod
    def from_detail(cls, detail: GoalDetail) -> GoalDetailResponse:
        return cls(
            goal=GoalResponse.from_goal(detail.goal),
            milestones=[
                MilestoneResponse.from_milestone(row) for row in detail.milestones
            ],
            events=[ProgressResponse.from_event(row) for row in detail.events],
            summary=GoalSummaryResponse.from_summary(detail.summary),
        )


class ProgressListResponse(BaseModel):
    events: list[ProgressResponse]
    count: int


class TimelineResponse(BaseModel):
    goals: list[GoalSummaryResponse]
    milestones: list[MilestoneResponse]
    events: list[ProgressResponse]


class NorthStarGoalResponse(BaseModel):
    id: str
    title: str
    progress_pct: float
    next_milestone: MilestoneResponse | None
    target_date: str | None


class PolestarSummaryResponse(BaseModel):
    active_goals: int
    milestones_due_7d: int
    events_7d: int
    goals: list[NorthStarGoalResponse]


class GoalCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    why: str = Field(default="", max_length=4_000)
    horizon: Horizon = "1y"
    start_date: str | None = None
    target_date: str | None = None
    parent_id: str | None = None
    color: str | None = Field(default=None, max_length=20)
    icon: str | None = Field(default=None, max_length=20)


class GoalUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    why: str | None = Field(default=None, max_length=4_000)
    horizon: Horizon | None = None
    status: GoalStatus | None = None
    start_date: str | None = None
    target_date: str | None = None
    parent_id: str | None = None
    color: str | None = Field(default=None, max_length=20)
    icon: str | None = Field(default=None, max_length=20)


class MilestoneCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    due_date: str | None = None
    weight: float = Field(default=1.0, gt=0, le=1_000)


class MilestoneUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    due_date: str | None = None
    weight: float | None = Field(default=None, gt=0, le=1_000)
    status: MilestoneStatus | None = None


class ProgressCreateRequest(BaseModel):
    note: str = Field(min_length=1, max_length=4_000)
    occurred_on: str | None = None
    milestone_id: str | None = None
    delta: float = 1.0
    metric: str | None = Field(default=None, max_length=40)
    source: ProgressSource = "manual"


def _not_found(exc: LookupError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="not found",
    )


def _bad_request(exc: ValueError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=str(exc),
    )


@router.get("/goals", response_model=GoalListResponse)
def list_goals(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    status_filter: Annotated[GoalStatus | Literal["all"] | None, Query(alias="status")] = None,
    horizon: Annotated[Horizon | None, Query()] = None,
    include_achieved: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> GoalListResponse:
    """List the authenticated user's goals with derived progress."""
    repo = GoalRepo(db)
    try:
        goals = repo.list_goals(
            ctx.user_id,
            status=status_filter,
            horizon=horizon,
            include_achieved=include_achieved,
            limit=limit,
            offset=offset,
        )
        summaries = [repo.summary(ctx.user_id, goal.id) for goal in goals]
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return GoalListResponse(
        goals=[GoalSummaryResponse.from_summary(row) for row in summaries],
        count=len(summaries),
    )


@router.post("/goals", response_model=GoalResponse, status_code=status.HTTP_201_CREATED)
def create_goal(
    req: GoalCreateRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> GoalResponse:
    """Create one goal for the authenticated user."""
    repo = GoalRepo(db)
    try:
        goal = repo.create_goal(
            ctx.user_id,
            title=req.title,
            why=req.why,
            horizon=req.horizon,
            target_date=req.target_date,
            start_date=req.start_date,
            parent_id=req.parent_id,
            color=req.color,
            icon=req.icon,
        )
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return GoalResponse.from_goal(goal)


@router.get("/goals/{goal_id}", response_model=GoalDetailResponse)
def get_goal(
    goal_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> GoalDetailResponse:
    """Return one goal with milestones, recent events, and its summary."""
    try:
        detail = GoalRepo(db).detail(ctx.user_id, goal_id)
    except LookupError as exc:
        raise _not_found(exc) from exc
    return GoalDetailResponse.from_detail(detail)


@router.patch("/goals/{goal_id}", response_model=GoalResponse)
def update_goal(
    goal_id: str,
    req: GoalUpdateRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> GoalResponse:
    """Patch the supplied goal fields."""
    repo = GoalRepo(db)
    try:
        goal = repo.update_goal(ctx.user_id, goal_id, **req.model_dump())
    except LookupError as exc:
        raise _not_found(exc) from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return GoalResponse.from_goal(goal)


@router.delete("/goals/{goal_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_goal(
    goal_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> Response:
    """Soft delete a goal."""
    try:
        GoalRepo(db).delete_goal(ctx.user_id, goal_id)
    except LookupError as exc:
        raise _not_found(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/goals/{goal_id}/milestones",
    response_model=MilestoneResponse,
    status_code=status.HTTP_201_CREATED,
)
def add_milestone(
    goal_id: str,
    req: MilestoneCreateRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> MilestoneResponse:
    """Add a weighted milestone to one of the user's goals."""
    try:
        milestone = MilestoneRepo(db).add_milestone(
            ctx.user_id,
            goal_id,
            title=req.title,
            due_date=req.due_date,
            weight=req.weight,
        )
    except LookupError as exc:
        raise _not_found(exc) from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return MilestoneResponse.from_milestone(milestone)


@router.patch("/milestones/{milestone_id}", response_model=MilestoneResponse)
def update_milestone(
    milestone_id: str,
    req: MilestoneUpdateRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> MilestoneResponse:
    """Patch the supplied milestone fields."""
    try:
        milestone = MilestoneRepo(db).update_milestone(
            ctx.user_id, milestone_id, **req.model_dump()
        )
    except LookupError as exc:
        raise _not_found(exc) from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return MilestoneResponse.from_milestone(milestone)


@router.post(
    "/milestones/{milestone_id}/complete", response_model=MilestoneResponse
)
def complete_milestone(
    milestone_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> MilestoneResponse:
    """Mark a milestone done (idempotent)."""
    try:
        milestone = MilestoneRepo(db).complete_milestone(ctx.user_id, milestone_id)
    except LookupError as exc:
        raise _not_found(exc) from exc
    return MilestoneResponse.from_milestone(milestone)


@router.delete("/milestones/{milestone_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_milestone(
    milestone_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> Response:
    """Soft delete a milestone."""
    try:
        MilestoneRepo(db).delete_milestone(ctx.user_id, milestone_id)
    except LookupError as exc:
        raise _not_found(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/goals/{goal_id}/progress",
    response_model=ProgressResponse,
    status_code=status.HTTP_201_CREATED,
)
def log_progress(
    goal_id: str,
    req: ProgressCreateRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> ProgressResponse:
    """Append a progress event in the user's own words."""
    try:
        event = ProgressRepo(db).log_progress(
            ctx.user_id,
            goal_id,
            note=req.note,
            occurred_on=req.occurred_on,
            milestone_id=req.milestone_id,
            delta=req.delta,
            metric=req.metric,
            source=req.source,
        )
    except LookupError as exc:
        raise _not_found(exc) from exc
    except ValueError as exc:
        raise _bad_request(exc) from exc
    return ProgressResponse.from_event(event)


@router.get("/goals/{goal_id}/progress", response_model=ProgressListResponse)
def list_progress(
    goal_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> ProgressListResponse:
    """List a goal's progress events, newest first."""
    try:
        events = ProgressRepo(db).list_progress(
            ctx.user_id, goal_id, limit=limit, offset=offset
        )
    except LookupError as exc:
        raise _not_found(exc) from exc
    return ProgressListResponse(
        events=[ProgressResponse.from_event(event) for event in events],
        count=len(events),
    )


@router.delete("/progress/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_progress(
    event_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> Response:
    """Hard delete one ledger event the user owns."""
    try:
        ProgressRepo(db).delete_progress(ctx.user_id, event_id)
    except LookupError as exc:
        raise _not_found(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/timeline", response_model=TimelineResponse)
def get_timeline(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    include_achieved: bool = Query(default=False),
) -> TimelineResponse:
    """Return goals, milestones, and ledger events for the Plan/Journey."""
    timeline = GoalRepo(db).timeline(ctx.user_id, include_achieved=include_achieved)
    return TimelineResponse(
        goals=[GoalSummaryResponse.from_summary(row) for row in timeline.goals],
        milestones=[
            MilestoneResponse.from_milestone(row) for row in timeline.milestones
        ],
        events=[ProgressResponse.from_event(row) for row in timeline.events],
    )


@router.get("/summary", response_model=PolestarSummaryResponse)
def get_summary(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> PolestarSummaryResponse:
    """Small North Star payload: active goals, due milestones, recent events."""
    goals_repo = GoalRepo(db)
    active = goals_repo.list_goals(ctx.user_id, status="active")
    top = [goals_repo.summary(ctx.user_id, goal.id) for goal in active[:3]]
    return PolestarSummaryResponse(
        active_goals=len(active),
        milestones_due_7d=len(MilestoneRepo(db).due_within(ctx.user_id, days=7)),
        events_7d=ProgressRepo(db).count_since(ctx.user_id, days=7),
        goals=[
            NorthStarGoalResponse(
                id=row.goal.id,
                title=row.goal.title,
                progress_pct=row.progress_pct,
                next_milestone=(
                    MilestoneResponse.from_milestone(row.next_milestone)
                    if row.next_milestone is not None
                    else None
                ),
                target_date=row.goal.target_date,
            )
            for row in top
        ],
    )
