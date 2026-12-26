"""Durable cron scheduler backed by SQLite leases.

A worker claims a due job with one conditional ``UPDATE``; while the lease is
live any competing claim changes no rows. The worker heartbeats the lease while
the workflow runs, so a job longer than :data:`LEASE_SECONDS` is not reclaimed,
and completion is fenced on lease ownership so a stale worker cannot record a
run or advance the schedule. :class:`JobRunner` executes a leased job's
workflow steps and then completes it, recording a ``job_runs`` row and
advancing ``next_run`` from the completion time, so missed windows collapse
into a single run instead of a catch-up storm.

`croniter` parses the 5-field cron expression and `zoneinfo` resolves the
schedule's timezone; both are evaluated against the stored UTC ``next_run``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter  # type: ignore

from app.db.repositories.base import dump_json, new_id
from app.db.repositories.job_runs import JobRunRepo
from app.db.repositories.jobs import Job, JobRepo
from app.workflows.engine import WorkflowEngine

logger = logging.getLogger(__name__)

#: A step callback receives the notification text and must finish sending it.
Notify = Callable[[str], Awaitable[None]]


#: How long a claimed job stays invisible to other workers before it can be
#: reclaimed (a crashed worker must not hold a job forever).
LEASE_SECONDS = 300


class LeaseLostError(RuntimeError):
    """A run tried to complete a job whose lease it no longer owns."""


def _heartbeat_interval(lease_seconds: float) -> float:
    """Renew a third of the way through the lease.

    Two missed heartbeats still fit before another worker may reclaim the job,
    so a briefly busy event loop does not hand a running job to a peer.
    """
    return max(0.05, lease_seconds / 3)


def _pid_alive(pid: int) -> bool:
    """Best-effort liveness probe for a same-host lease owner."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


#: Timestamps are stored in SQLite's canonical UTC text form, which also sorts
#: lexicographically for the `next_run <= now` predicates.
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def _to_db(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime(_TIME_FORMAT)


def _parse_db(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _normalize_now(now: datetime | str | None) -> str:
    """Coerce a scheduler clock reading into the stored UTC text form."""
    if now is None:
        return _to_db(datetime.now(UTC))
    if isinstance(now, str):
        return _to_db(_parse_db(now))
    return _to_db(now)


def _load_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone: {name!r}") from exc


def _clean_schedule(schedule: str) -> str:
    """Strip a cron expression and require the 5-field form used everywhere."""
    schedule = schedule.strip()
    if len(schedule.split()) != 5:
        raise ValueError(f"invalid cron schedule: {schedule!r} (expected 5 fields)")
    return schedule


def _next_after(moment: datetime, schedule: str, zone: ZoneInfo) -> datetime:
    """Return the first cron occurrence strictly after `moment`, in UTC."""
    local = moment.astimezone(zone)
    try:
        following = croniter(schedule, local).get_next(datetime)
    except (KeyError, ValueError) as exc:
        raise ValueError(f"invalid cron schedule: {schedule!r}") from exc
    return following.astimezone(UTC)


def _encode_output(output: Any) -> str | None:
    if output is None:
        return None
    return output if isinstance(output, str) else dump_json(output)


def preview_next_runs(schedule: str, timezone: str, *, count: int = 3) -> list[str]:
    """Return the next `count` occurrences as ISO-8601 strings in `timezone`.

    Each value carries the schedule zone's UTC offset, so the client can render
    it without knowing the zone. An invalid cron expression or timezone raises
    ``ValueError`` (the API maps that to 422).
    """
    schedule = _clean_schedule(schedule)
    zone = _load_zone(timezone)
    iterator = croniter(schedule, datetime.now(zone))
    try:
        occurrences = [iterator.get_next(datetime) for _ in range(count)]
    except (KeyError, ValueError) as exc:
        raise ValueError(f"invalid cron schedule: {schedule!r}") from exc
    return [occurrence.isoformat() for occurrence in occurrences]


class Scheduler:
    """Create due jobs, claim them atomically, and record their completion."""

    def __init__(
        self,
        db: sqlite3.Connection,
        *,
        owner: str | None = None,
        lease_seconds: float = LEASE_SECONDS,
    ) -> None:
        self.db = db
        self.jobs = JobRepo(db)
        self.owner = (
            owner or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        )
        self.lease_seconds = lease_seconds

    def create_job(
        self,
        name: str,
        schedule: str,
        timezone: str,
        workflow_json: dict[str, Any],
        *,
        enabled: bool = True,
    ) -> Job:
        """Persist a job and compute its first timezone-aware `next_run`."""
        schedule = _clean_schedule(schedule)
        zone = _load_zone(timezone)
        next_run = _next_after(datetime.now(UTC), schedule, zone)
        return self.jobs.create(
            name,
            schedule=schedule,
            timezone=timezone,
            workflow=workflow_json,
            enabled=enabled,
            next_run=_to_db(next_run) if enabled else None,
            misfire_policy="run_once",
        )

    def update_job(
        self,
        job_id: str,
        *,
        name: str | None = None,
        schedule: str | None = None,
        timezone: str | None = None,
        workflow_json: dict[str, Any] | None = None,
        enabled: bool | None = None,
    ) -> Job:
        """Edit a job, revalidating its schedule and managing its lease.

        A disabled job keeps `next_run` empty, and re-enabling recomputes it from
        the current time rather than the last stored occurrence, so an old window
        never fires on enable. A schedule or timezone change also recomputes.

        Only a reschedule or an enable/disable toggle invalidates a live lease:
        renaming a job or editing its workflow must not make a running job
        claimable again while its worker is still executing it.
        """
        job = self.jobs.require(self.jobs.get(job_id), "job", job_id)
        fields: dict[str, Any] = {}
        if name is not None:
            fields["name"] = name
        if workflow_json is not None:
            fields["workflow_json"] = workflow_json

        effective_schedule = job.schedule
        effective_timezone = job.timezone
        if schedule is not None:
            effective_schedule = _clean_schedule(schedule)
            fields["schedule"] = effective_schedule
        if timezone is not None:
            effective_timezone = timezone
            fields["timezone"] = effective_timezone

        was_enabled = bool(job.enabled)
        will_be_enabled = was_enabled if enabled is None else bool(enabled)
        if enabled is not None:
            fields["enabled"] = 1 if will_be_enabled else 0

        # Validate eagerly: a disabled job's edited cron must still be rejected
        # before it is stored, even though no `next_run` is written for it.
        upcoming: str | None = None
        if effective_schedule:
            zone = _load_zone(effective_timezone) if effective_timezone else ZoneInfo("UTC")
            upcoming = _to_db(_next_after(datetime.now(UTC), effective_schedule, zone))

        reschedule = (
            schedule is not None or timezone is not None or was_enabled != will_be_enabled
        )
        if reschedule:
            # The schedule moved or the job was switched off: any in-flight run
            # no longer owns the occurrence being rescheduled.
            fields["lease_owner"] = None
            fields["lease_until"] = None
        if not will_be_enabled:
            fields["next_run"] = None
        elif reschedule:
            if upcoming is None or not effective_timezone:
                raise ValueError("cannot schedule a job without a cron schedule and timezone")
            fields["next_run"] = upcoming

        return self.jobs.update(job_id, **fields)

    def delete_job(self, job_id: str) -> None:
        """Delete a job and its run history in one transaction.

        `job_runs.job_id` is a plain foreign key (no cascade), so the runs must
        be removed first or the delete fails.
        """
        with self.jobs.write_transaction():
            self.jobs.require(self.jobs.get(job_id), "job", job_id)
            JobRunRepo(self.db).delete_for_job(job_id)
            self.db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))

    def _release_dead_local_leases(self) -> None:
        """Drop leases owned by a dead process on this host.

        Lease expiry already recovers a crashed worker after
        :data:`LEASE_SECONDS`; clearing a same-host owner whose PID is gone
        lets a restarted service resume a due job immediately instead of
        idling for the remaining lease window. Owners on other hosts rely on
        expiry (their PID namespace is not ours).
        """
        host = socket.gethostname()
        with self.jobs.write_transaction():
            rows = self.db.execute(
                "SELECT DISTINCT lease_owner FROM jobs WHERE lease_owner IS NOT NULL"
            ).fetchall()
            dead: list[str] = []
            for row in rows:
                owner = str(row["lease_owner"] or "")
                parts = owner.split(":")
                if len(parts) < 3 or parts[0] != host:
                    continue
                try:
                    pid = int(parts[1])
                except ValueError:
                    continue
                if pid == os.getpid():
                    continue
                if not _pid_alive(pid):
                    dead.append(owner)
            for owner in dead:
                self.db.execute(
                    "UPDATE jobs SET lease_owner = NULL, lease_until = NULL "
                    "WHERE lease_owner = ?",
                    (owner,),
                )
            if dead:
                logger.warning(
                    "scheduler: reclaimed %d lease(s) from dead local owner(s)",
                    len(dead),
                )

    def release_lease(self, job_id: str) -> bool:
        """Release this owner's lease without recording a run.

        Used when an in-flight workflow is cancelled (shutdown/restart):
        the occurrence stays due so the next worker retries immediately.
        """
        with self.jobs.write_transaction():
            released = self.db.execute(
                "UPDATE jobs SET lease_owner = NULL, lease_until = NULL "
                "WHERE id = ? AND lease_owner = ?",
                (job_id, self.owner),
            )
            return released.rowcount == 1

    def lease_due(self, now: datetime | str | None = None) -> list[Job]:
        """Claim every enabled job due at `now`, returning only won claims."""
        self._release_dead_local_leases()
        now_text = _normalize_now(now)
        lease_until = _to_db(
            _parse_db(now_text) + timedelta(seconds=self.lease_seconds)
        )
        leased: list[Job] = []
        # The conditional UPDATE is the single-flight gate: after another worker
        # wins the row, `lease_until` is live and this WHERE clause matches zero.
        with self.jobs.write_transaction():
            candidates = self.db.execute(
                """
                SELECT id FROM jobs
                WHERE enabled = 1 AND next_run IS NOT NULL AND next_run <= ?
                  AND (lease_until IS NULL OR lease_until < ?)
                ORDER BY next_run, id
                """,
                (now_text, now_text),
            ).fetchall()
            for row in candidates:
                claimed = self.db.execute(
                    """
                    UPDATE jobs SET lease_owner = ?, lease_until = ?
                    WHERE id = ? AND (lease_until IS NULL OR lease_until < ?)
                    """,
                    (self.owner, lease_until, row["id"], now_text),
                )
                if claimed.rowcount != 1:
                    continue
                job = self.jobs.get(row["id"])
                if job is not None:
                    leased.append(job)
        return leased

    def lease_job(self, job_id: str, now: datetime | str | None = None) -> Job | None:
        """Claim one due job; `None` means not due, disabled, or already leased."""
        self._release_dead_local_leases()
        now_text = _normalize_now(now)
        lease_until = _to_db(
            _parse_db(now_text) + timedelta(seconds=self.lease_seconds)
        )
        with self.jobs.write_transaction():
            claimed = self.db.execute(
                """
                UPDATE jobs SET lease_owner = ?, lease_until = ?
                WHERE id = ? AND enabled = 1 AND next_run IS NOT NULL
                  AND next_run <= ?
                  AND (lease_until IS NULL OR lease_until < ?)
                """,
                (self.owner, lease_until, job_id, now_text, now_text),
            )
            if claimed.rowcount != 1:
                return None
            return self.jobs.get(job_id)

    def claim_job(self, job_id: str, now: datetime | str | None = None) -> Job | None:
        """Claim an enabled job for a manual run, even before it is due.

        The lease guard is identical to :meth:`lease_due`; only the due-time
        predicate is dropped, so "run now" still cannot double-run a job the
        worker already holds (and never claims a disabled job).
        """
        self._release_dead_local_leases()
        now_text = _normalize_now(now)
        lease_until = _to_db(
            _parse_db(now_text) + timedelta(seconds=self.lease_seconds)
        )
        with self.jobs.write_transaction():
            claimed = self.db.execute(
                """
                UPDATE jobs SET lease_owner = ?, lease_until = ?
                WHERE id = ? AND enabled = 1
                  AND (lease_until IS NULL OR lease_until < ?)
                """,
                (self.owner, lease_until, job_id, now_text),
            )
            if claimed.rowcount != 1:
                return None
            return self.jobs.get(job_id)

    def renew_lease(self, job_id: str, now: datetime | str | None = None) -> bool:
        """Extend the lease this owner holds; `False` means it is no longer ours.

        Only the current owner can renew, so an expired lease that another
        worker already reclaimed cannot be stolen back. A run whose lease is
        still ours but technically past `lease_until` (nobody reclaimed it) may
        safely extend, which keeps a slow but healthy workflow alive.
        """
        now_text = _normalize_now(now)
        lease_until = _to_db(
            _parse_db(now_text) + timedelta(seconds=self.lease_seconds)
        )
        with self.jobs.write_transaction():
            renewed = self.db.execute(
                """
                UPDATE jobs SET lease_until = ?
                WHERE id = ? AND lease_owner = ?
                """,
                (lease_until, job_id, self.owner),
            )
            return renewed.rowcount == 1

    def complete(
        self,
        job_id: str,
        status: str,
        output: Any,
        *,
        advance_next_run: bool = True,
    ) -> Job:
        """Record a run, release the lease, and advance `next_run` into the future.

        A manual run of a job that is not yet due passes
        ``advance_next_run=False``: the run is recorded, but the pending scheduled
        occurrence is preserved instead of being consumed by the manual trigger.

        Completion is fenced by the lease: only the worker that owns the job may
        record the run or advance `next_run`. A stale worker (its lease expired
        and was reclaimed, or an edit invalidated it) raises
        :class:`LeaseLostError` without touching `job_runs` or the schedule.
        """
        with self.jobs.write_transaction():
            job = self.jobs.require(self.jobs.get(job_id), "job", job_id)
            if job.lease_owner != self.owner:
                raise LeaseLostError(
                    f"job {job_id!r} is leased by {job.lease_owner!r}, "
                    f"not {self.owner!r}"
                )
            finished_at = datetime.now(UTC)
            next_run: str | None = job.next_run if not advance_next_run else None
            # Surface the failure reason in its own column so the history view
            # does not have to parse the output payload.
            error: str | None = None
            if status == "error" and isinstance(output, dict):
                raw_error = output.get("error")
                error = None if raw_error is None else str(raw_error)
            if advance_next_run and job.schedule and job.timezone:
                # Re-run the schedule from the later of "now" and the occurrence
                # just completed: a missed window fires once, then advances.
                base = finished_at
                if job.next_run:
                    base = max(base, _parse_db(job.next_run))
                next_run = _to_db(
                    _next_after(base, job.schedule, _load_zone(job.timezone))
                )
            self.db.execute(
                """
                INSERT INTO job_runs (id, job_id, status, started_at, finished_at, output, error)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id("jr"),
                    job_id,
                    status,
                    # For a scheduled run this names the occurrence it covers; a
                    # manual run has no scheduled occurrence, so it starts now.
                    job.next_run if advance_next_run else _to_db(finished_at),
                    _to_db(finished_at),
                    _encode_output(output),
                    error,
                ),
            )
            self.db.execute(
                """
                UPDATE jobs
                SET last_run = ?, next_run = ?, lease_owner = NULL, lease_until = NULL,
                    attempt_count = attempt_count + 1
                WHERE id = ?
                """,
                (_to_db(finished_at), next_run, job_id),
            )
        return self.jobs.require(self.jobs.get(job_id), "job", job_id)


class JobRunner:
    """Execute due jobs one at a time, under the scheduler's lease.

    Executes jobs via WorkflowEngine to run full step pipelines under durable
    governance, recording status and output in ``job_runs``.
    """

    def __init__(
        self,
        scheduler: Scheduler,
        notify: Notify | None = None,
        *,
        engine: WorkflowEngine | None = None,
        registry: Any = None,
        provider: Any = None,
        telegram_bot: Any = None,
        model: str | None = None,
        heartbeat_seconds: float | None = None,
        provider_registry: Any = None,
        providers: Any = None,
    ) -> None:
        self.scheduler = scheduler
        self.notify = notify
        self.engine = engine
        self.registry = registry
        self.provider = provider
        self.telegram_bot = telegram_bot or notify
        #: Active model handed to the workflow engine so scheduled ``llm``
        #: steps run on the user's selection instead of a placeholder.
        self.model = model or None
        #: Provider registry handed to the workflow engine alongside the
        #: built provider/model, so steps that must re-resolve a model
        #: (journal pipeline) can do so. ``providers`` is an alias.
        self.provider_registry = (
            provider_registry if provider_registry is not None else providers
        )
        self.providers = self.provider_registry
        self.heartbeat_seconds = heartbeat_seconds

    def _release_lease_quietly(self, job_id: str) -> None:
        try:
            self.scheduler.release_lease(job_id)
        except Exception:  # noqa: BLE001 - shutdown path must not mask cancel
            logger.exception("scheduler: releasing lease for job %s failed", job_id)

    async def run_once(self, now: datetime | str | None = None) -> list[Job]:
        """Lease and execute every job due at `now`; return the completed jobs."""
        completed: list[Job] = []
        for job in self.scheduler.lease_due(now):
            try:
                status, output = await self._execute(job)
            except asyncio.CancelledError:
                # Shutdown/restart mid-run: release the lease so the due
                # occurrence is immediately retryable by the next process.
                self._release_lease_quietly(job.id)
                raise
            except Exception as exc:  # noqa: BLE001 - always release the lease
                status, output = (
                    "error",
                    {
                        "error": f"{type(exc).__name__}: {exc}",
                        "steps": [],
                    },
                )
            try:
                completed.append(self.scheduler.complete(job.id, status, output))
            except LeaseLostError:
                # Another worker owns the job now (lease expired or an edit
                # invalidated it): never record or advance on its behalf.
                logger.warning(
                    "scheduler: lost the lease for job %s before completion", job.id
                )
        return completed

    async def run_forever(self, interval_sec: float = 30) -> None:
        """Poll until cancelled; one failing run never kills the worker."""
        while True:
            try:
                await self.run_once()
            except Exception:  # a bad job must not stop the loop
                logger.exception("scheduler: job run failed")
            await asyncio.sleep(interval_sec)

    async def run_job_now(self, job_id: str) -> Job:
        """Execute `job_id` immediately under the scheduler's lease.

        The lease is the single-flight gate: a job the worker already holds is
        returned untouched instead of being executed twice. A job that is not yet
        due is claimed anyway, but its pending scheduled occurrence is preserved.
        Disabled jobs are rejected so "run now" cannot bypass the enable switch.
        """
        job = self.scheduler.jobs.require(
            self.scheduler.jobs.get(job_id), "job", job_id
        )
        if not job.enabled:
            raise ValueError(f"job {job_id!r} is disabled")

        now_text = _normalize_now(None)
        was_due = job.next_run is not None and job.next_run <= now_text
        claimed = (
            self.scheduler.lease_job(job_id)
            if was_due
            else self.scheduler.claim_job(job_id)
        )
        if claimed is None:
            # Another worker holds a live lease; never double-run the job.
            return self.scheduler.jobs.require(
                self.scheduler.jobs.get(job_id), "job", job_id
            )
        try:
            status, output = await self._execute(claimed)
        except asyncio.CancelledError:
            self._release_lease_quietly(job_id)
            raise
        except Exception as exc:  # noqa: BLE001 - always release the lease
            status, output = (
                "error",
                {"error": f"{type(exc).__name__}: {exc}", "steps": []},
            )
        advance = claimed.next_run is not None and claimed.next_run <= now_text
        try:
            return self.scheduler.complete(
                job_id, status, output, advance_next_run=advance
            )
        except LeaseLostError:
            # The lease expired and moved on (or an edit invalidated it) while
            # this manual run executed: report the job untouched instead of
            # double-recording another worker's occurrence.
            logger.warning(
                "scheduler: lost the lease for job %s during run-now", job_id
            )
            return self.scheduler.jobs.require(
                self.scheduler.jobs.get(job_id), "job", job_id
            )

    async def _heartbeat(self, job_id: str) -> None:
        """Renew `lease_until` for as long as this worker executes the job."""
        interval = (
            self.heartbeat_seconds
            if self.heartbeat_seconds is not None
            else _heartbeat_interval(self.scheduler.lease_seconds)
        )
        while True:
            await asyncio.sleep(interval)
            try:
                renewed = self.scheduler.renew_lease(job_id)
            except Exception:  # a transient DB error must not kill the workflow
                logger.exception("scheduler: heartbeat failed for job %s", job_id)
                return
            if not renewed:
                # The lease is gone; let the run finish and completion fence it.
                logger.warning("scheduler: heartbeat lost the lease for job %s", job_id)
                return

    async def _execute(self, job: Job) -> tuple[str, dict[str, Any]]:
        heartbeat = asyncio.create_task(self._heartbeat(job.id))
        try:
            return await self._run_workflow(job)
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat

    async def _run_workflow(self, job: Job) -> tuple[str, dict[str, Any]]:
        workflow = job.workflow_json
        if not isinstance(workflow, dict):
            return "error", {"error": "workflow_json must be an object", "steps": []}
        steps = workflow.get("steps", [])
        if not isinstance(steps, list):
            return "error", {"error": "'steps' must be a list", "steps": []}

        engine = self.engine or WorkflowEngine(
            registry=self.registry,
            db_conn=self.scheduler.db,
            provider=self.provider,
            telegram_bot=self.telegram_bot or self.notify,
            model=self.model,
            provider_registry=self.provider_registry,
        )
        if (
            self.engine is not None
            and self.provider_registry is not None
            and getattr(engine, "provider_registry", None) is None
        ):
            try:
                engine.provider_registry = self.provider_registry
                engine.providers = self.provider_registry
            except Exception:  # noqa: BLE001 - pre-built engines stay usable
                logger.debug("scheduler: could not set engine provider registry")
        res = await engine.execute_workflow(steps)
        status = "success" if res["status"] == "completed" else "error"
        return status, res
