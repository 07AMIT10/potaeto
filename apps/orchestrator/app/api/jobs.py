"""Scheduled job definitions at `/v1/jobs`.

Creating or editing a job validates the cron expression, the timezone, and the
workflow steps; executing workflows is the worker's job, except for the explicit
"run now" trigger. Every route requires a paired device, and every per-job route
returns 404 for an unknown id.

A job's run history lives in ``job_runs``; the list and detail responses carry
the latest run's status/error so the Crons tab can show "last run" without a
second request.
"""

from __future__ import annotations

import sqlite3
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from app.auth.dependencies import AuthContext, get_db, require_device
from app.db.repositories.job_runs import JobRun, JobRunRepo
from app.db.repositories.jobs import Job, JobRepo
from app.scheduler.runner import Scheduler, preview_next_runs
from app.workflows.steps import parse_step

router = APIRouter(prefix="/v1/jobs", tags=["jobs"])


def _validate_workflow(workflow: dict[str, Any]) -> None:
    """Reject a workflow the engine could not execute, before it is stored."""
    steps = workflow.get("steps", [])
    if not isinstance(steps, list):
        raise TypeError("workflow 'steps' must be a list")
    for index, step in enumerate(steps):
        try:
            parse_step(step)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"step {index}: {exc}") from exc


def _latest(db: sqlite3.Connection, job_id: str) -> JobRun | None:
    return JobRunRepo(db).latest_for_job(job_id)


class JobResponse(BaseModel):
    id: str
    name: str
    schedule: str | None
    timezone: str | None
    workflow: dict[str, Any]
    enabled: bool
    last_run: str | None
    next_run: str | None
    attempt_count: int
    created_at: str
    last_run_status: str | None = None
    last_run_error: str | None = None

    @classmethod
    def from_job(cls, job: Job, latest: JobRun | None = None) -> JobResponse:
        return cls(
            id=job.id,
            name=job.name,
            schedule=job.schedule,
            timezone=job.timezone,
            workflow=job.workflow_json or {},
            enabled=bool(job.enabled),
            last_run=job.last_run,
            next_run=job.next_run,
            attempt_count=job.attempt_count,
            created_at=job.created_at,
            last_run_status=None if latest is None else latest.status,
            last_run_error=None if latest is None else latest.error,
        )


class JobRunResponse(BaseModel):
    id: str
    job_id: str
    status: str
    started_at: str | None
    finished_at: str | None
    output: str | None
    error: str | None

    @classmethod
    def from_run(cls, run: JobRun) -> JobRunResponse:
        return cls(
            id=run.id,
            job_id=run.job_id,
            status=run.status,
            started_at=run.started_at,
            finished_at=run.finished_at,
            output=run.output,
            error=run.error,
        )


class JobListResponse(BaseModel):
    jobs: list[JobResponse]


class JobRunListResponse(BaseModel):
    runs: list[JobRunResponse]


class CreateJobRequest(BaseModel):
    name: str = Field(min_length=1)
    schedule: str = Field(min_length=1)
    timezone: str = Field(default="UTC", min_length=1)
    workflow: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class UpdateJobRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1)
    schedule: str | None = Field(default=None, min_length=1)
    timezone: str | None = Field(default=None, min_length=1)
    workflow: dict[str, Any] | None = None
    enabled: bool | None = None


class SchedulePreviewRequest(BaseModel):
    schedule: str = Field(min_length=1)
    timezone: str = Field(default="UTC", min_length=1)


class SchedulePreviewResponse(BaseModel):
    next_runs: list[str]


def _require_job(db: sqlite3.Connection, job_id: str) -> Job:
    job = JobRepo(db).get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job {job_id!r} not found")
    return job


def _job_runner(request: Request):
    """Return the app's runner, building it on demand when polling is off."""
    state = request.app.state
    runner = getattr(state, "job_runner", None)
    if runner is None:
        factory = getattr(state, "job_runner_factory", None)
        runner = factory() if factory is not None else None
        state.job_runner = runner
    return runner


@router.get("", response_model=JobListResponse)
def list_jobs(
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> JobListResponse:
    """Return every job definition, in creation order."""
    repo = JobRepo(db)
    return JobListResponse(
        jobs=[JobResponse.from_job(job, _latest(db, job.id)) for job in repo.list()]
    )


@router.post("", response_model=JobResponse, status_code=status.HTTP_201_CREATED)
def create_job(
    req: CreateJobRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> JobResponse:
    """Create a cron job; an invalid schedule, timezone, or step is a 422."""
    try:
        _validate_workflow(req.workflow)
        job = Scheduler(db).create_job(
            req.name, req.schedule, req.timezone, req.workflow, enabled=req.enabled
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JobResponse.from_job(job, _latest(db, job.id))


@router.post("/preview", response_model=SchedulePreviewResponse)
def preview_schedule(
    req: SchedulePreviewRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
) -> SchedulePreviewResponse:
    """Preview the next three occurrences of a cron expression."""
    try:
        return SchedulePreviewResponse(
            next_runs=preview_next_runs(req.schedule, req.timezone)
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/{job_id}", response_model=JobResponse)
def get_job(
    job_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> JobResponse:
    """Return one job definition and its latest run outcome."""
    return JobResponse.from_job(_require_job(db, job_id), _latest(db, job_id))


@router.patch("/{job_id}", response_model=JobResponse)
def update_job(
    job_id: str,
    req: UpdateJobRequest,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> JobResponse:
    """Edit a job; an invalid schedule, timezone, or step is a 422."""
    _require_job(db, job_id)
    if req.workflow is not None:
        try:
            _validate_workflow(req.workflow)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        job = Scheduler(db).update_job(
            job_id,
            name=req.name,
            schedule=req.schedule,
            timezone=req.timezone,
            workflow_json=req.workflow,
            enabled=req.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return JobResponse.from_job(job, _latest(db, job_id))


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_job(
    job_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> None:
    """Delete a job and its run history; 404 when it does not exist."""
    try:
        Scheduler(db).delete_job(job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{job_id}/run", response_model=JobResponse)
async def run_job_now(
    request: Request,
    job_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
) -> JobResponse:
    """Execute a job immediately, respecting any live lease.

    A concurrent scheduled run (or a second "run now") is not duplicated: the
    job is returned untouched and the history shows the run that did happen.
    """
    _require_job(db, job_id)
    runner = _job_runner(request)
    if runner is None:
        raise HTTPException(status_code=503, detail="job runner is unavailable")
    try:
        job = await runner.run_job_now(job_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JobResponse.from_job(job, _latest(db, job_id))


@router.get("/{job_id}/runs", response_model=JobRunListResponse)
def list_job_runs(
    job_id: str,
    ctx: Annotated[AuthContext, Depends(require_device)],
    db: Annotated[sqlite3.Connection, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> JobRunListResponse:
    """Return a job's run history, newest first."""
    _require_job(db, job_id)
    runs = JobRunRepo(db).list_for_job(job_id, limit=limit, offset=offset)
    return JobRunListResponse(
        runs=[JobRunResponse.from_run(run) for run in runs]
    )
