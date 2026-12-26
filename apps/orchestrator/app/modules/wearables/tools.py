"""Agent-facing wearables tools (read-only).

Mirror of :class:`app.modules.movement.tools.MovementTools`: the loop injects
``user_id`` and hides it from the model, access is interactive-only (see
``app.agent.factory``), and every query is scoped through the wearables
repositories so a foreign id is indistinguishable from a missing one.

Payloads stay compact scalars only. Daily rows expose rollup aggregates plus a
whitelisted slice of ``body_json`` essentials; session rows expose status and
analytics scalars. Manifests, streams, chunk lists, raw series, and GPS
coordinates never reach a tool result. Errors are returned, not raised, so a
bad date or metric does not end a turn.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any, Literal

from app.modules.wearables.repo import (
    WearableAnalyticsRepo,
    WearableDailyRollupRepo,
    WearableSessionRepo,
)

#: Output caps: a model never needs more than this in one tool result.
MAX_SUMMARY_DAYS = 31
MAX_TREND_WEEKS = 12
LIST_CAP = 20

WearablesTrendMetric = Literal[
    "sleep_tst_min",
    "resting_hr_bpm",
    "hrv_rmssd_ms",
    "steps_delta",
    "activity_min",
    "sleep_efficiency",
    "sedentary_min",
    "light_min",
    "worn_min",
    "coverage_pct",
    "hrv_sdnn_ms",
]

_METRICS = (
    "sleep_tst_min",
    "resting_hr_bpm",
    "hrv_rmssd_ms",
    "steps_delta",
    "activity_min",
    "sleep_efficiency",
    "sedentary_min",
    "light_min",
    "worn_min",
    "coverage_pct",
    "hrv_sdnn_ms",
)

#: Sleep metrics whose values are meaningless without the night's validity:
#: a partial/invalid night must not flow into a trend silently.
_SLEEP_METRICS = ("sleep_tst_min", "sleep_efficiency")

#: ``body_json`` keys safe to surface, in display order. Everything else in the
#: stored body (raw extras, per-epoch detail) stays in the database.
_BODY_ESSENTIALS = (
    "cadence_steps_min",
    "moderate_min",
    "vigorous_min",
    "mvpa_bout_min",
    "sedentary_bout_min",
    "sedentary_longest_bout_min",
    "steps_reboot_resets",
    "nightly_rmssd_ms",
    "nightly_log_rmssd",
    "nightly_n",
    "sleep_reason",
    "sleep_wear_fraction",
    "sleep_acc_coverage",
)

#: Analytics scalars safe to surface from a session summary. The stored
#: summary also carries series arrays and GPS detail; only these keys leave.
_ANALYTICS_SCALARS = (
    "computed_at",
    "chunk_count",
    "hr_bpm_est",
    "hrv_rmssd_ms",
    "hrv_sdnn_ms",
    "ibi_count",
    "ppg_sqi",
    "motion_rms",
    "gps_distance_m",
    "steps_delta",
    "marker_count",
)


def _error(code: str, message: str) -> dict[str, Any]:
    """Return the stable tool error envelope."""
    return {"ok": False, "error": code, "message": message}


def _choice(value: str, allowed: tuple[str, ...], field: str) -> str:
    """Validate an enum argument, raising ``ValueError`` for the caller."""
    if value not in allowed:
        raise ValueError(f"{field} must be one of: {', '.join(allowed)}")
    return value


def _safe_int(value: Any, field: str) -> int:
    """Coerce a model-supplied days/weeks/limit value, rejecting bools."""
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer")  # noqa: TRY004
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an integer") from exc


def _date_arg(value: str | None, field: str) -> date | None:
    """Parse an explicit ``YYYY-MM-DD`` argument."""
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be YYYY-MM-DD") from exc


def _activity_min(row: dict[str, Any]) -> Any:
    """Body activity minutes, falling back to the pre-Task-6 active column."""
    if row.get("activity_min") is not None:
        return row["activity_min"]
    return row.get("active_min")


def _summary_row(row: dict[str, Any]) -> dict[str, Any]:
    """One compact per-day row for ``wearables_summary``."""
    return {
        "date": row.get("local_date"),
        "tz_name": row.get("tz_name"),
        "steps_delta": row.get("steps_delta"),
        "active_min": row.get("active_min"),
        "activity_min": _activity_min(row),
        "sedentary_min": row.get("sedentary_min"),
        "sleep_tst_min": row.get("sleep_tst_min"),
        "sleep_validity": row.get("sleep_validity"),
        "resting_hr_bpm": row.get("resting_hr_bpm"),
        "hrv_rmssd_ms": row.get("hrv_rmssd_ms"),
        "worn_min": row.get("worn_min"),
        "coverage_pct": row.get("coverage_pct"),
    }


def _body_essentials(row: dict[str, Any]) -> dict[str, Any]:
    """Whitelisted ``body_json`` essentials; nightly values only when present."""
    body = row.get("body") if isinstance(row.get("body"), dict) else {}
    out: dict[str, Any] = {}
    for key in _BODY_ESSENTIALS:
        if key == "nightly_n":
            # "n when present": a zero count is still a recorded measurement,
            # but omit it when the body never carried nightly pooling at all.
            if body.get("nightly_rmssd_ms") is not None or body.get("nightly_n"):
                out[key] = body.get(key)
            continue
        if body.get(key) is not None:
            out[key] = body[key]
    return out


def _metric_value(row: dict[str, Any], metric: str) -> Any:
    if metric == "activity_min":
        return _activity_min(row)
    return row.get(metric)


class WearablesTools:
    """Read-only wrapper around the wearables repositories for one agent."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.daily = WearableDailyRollupRepo(conn)
        self.sessions = WearableSessionRepo(conn)
        self.analytics = WearableAnalyticsRepo(conn)

    # -- helpers ----------------------------------------------------------

    def _all_daily(self, user_id: str) -> list[dict[str, Any]]:
        """Every daily row for one user, oldest first (repo order)."""
        return self.daily.list_range(user_id, "0001-01-01", "9999-12-31")

    def _latest_by_date(self, user_id: str) -> dict[str, dict[str, Any]]:
        """Local date -> newest rollup row (one tz wins per date)."""
        by_date: dict[str, dict[str, Any]] = {}
        for row in self._all_daily(user_id):
            key = str(row.get("local_date") or "")
            current = by_date.get(key)
            if current is None or str(row.get("computed_at") or "") >= str(
                current.get("computed_at") or ""
            ):
                by_date[key] = row
        return by_date

    # -- summary / trend ----------------------------------------------------

    def wearables_summary(self, user_id: str, days: int = 7) -> dict[str, Any]:
        """Per-day rollup rows for the most recent stored days, oldest first."""
        try:
            safe_days = max(1, min(MAX_SUMMARY_DAYS, _safe_int(days, "days")))
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        by_date = self._latest_by_date(user_id)
        dates = sorted(by_date)[-safe_days:]
        return {
            "ok": True,
            "days": [_summary_row(by_date[d]) for d in dates],
            "count": len(dates),
        }

    def wearables_trend(
        self,
        user_id: str,
        metric: WearablesTrendMetric = "sleep_tst_min",
        weeks: int = 12,
    ) -> dict[str, Any]:
        """Daily series for one metric over the last ``weeks`` stored days.

        The window ends at the latest stored date and keeps every calendar
        day (``value`` is ``None`` where no rollup exists), oldest first.
        Sleep-metric rows also carry ``sleep_validity``/``quality_tier``.
        """
        try:
            metric_value = _choice(metric, _METRICS, "metric")
            safe_weeks = max(1, min(MAX_TREND_WEEKS, _safe_int(weeks, "weeks")))
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        by_date = self._latest_by_date(user_id)
        if not by_date:
            return {"ok": True, "metric": metric_value, "days": []}
        latest = date.fromisoformat(max(by_date))
        start = latest - timedelta(days=safe_weeks * 7 - 1)
        rows: list[dict[str, Any]] = []
        for offset in range(safe_weeks * 7):
            day = start + timedelta(days=offset)
            row = by_date.get(day.isoformat())
            entry: dict[str, Any] = {
                "date": day.isoformat(),
                "value": None if row is None else _metric_value(row, metric_value),
            }
            if metric_value in _SLEEP_METRICS:
                entry["sleep_validity"] = (
                    None if row is None else row.get("sleep_validity")
                )
                entry["quality_tier"] = None if row is None else row.get("quality_tier")
            rows.append(entry)
        return {"ok": True, "metric": metric_value, "days": rows}

    # -- single day -----------------------------------------------------------

    def wearables_daily(self, user_id: str, date: str | None = None) -> dict[str, Any]:
        """One day's detail, or the latest stored day when ``date`` is omitted.

        A foreign or unknown date is indistinguishable from a missing one.
        """
        try:
            parsed = _date_arg(date, "date")
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        by_date = self._latest_by_date(user_id)
        if parsed is not None:
            row = by_date.get(parsed.isoformat())
        elif by_date:
            row = by_date[max(by_date)]
        else:
            row = None
        if row is None:
            return _error("not_found", "day not found")
        return {
            "ok": True,
            "day": {
                "date": row.get("local_date"),
                "tz_name": row.get("tz_name"),
                "steps_delta": row.get("steps_delta"),
                "active_min": row.get("active_min"),
                "activity_min": _activity_min(row),
                "sedentary_min": row.get("sedentary_min"),
                "light_min": row.get("light_min"),
                "worn_min": row.get("worn_min"),
                "coverage_pct": row.get("coverage_pct"),
                "sleep": {
                    "tst_min": row.get("sleep_tst_min"),
                    "spt_min": row.get("sleep_spt_min"),
                    "efficiency": row.get("sleep_efficiency"),
                    "waso_min": row.get("waso_min"),
                    "awakenings": row.get("awakenings"),
                    "onset_local": row.get("sleep_onset_local"),
                    "wake_local": row.get("sleep_wake_local"),
                    "midpoint_local": row.get("sleep_midpoint_local"),
                    "validity": row.get("sleep_validity"),
                },
                "resting_hr_bpm": row.get("resting_hr_bpm"),
                "resting_hr_n": row.get("resting_hr_n"),
                "hrv_rmssd_ms": row.get("hrv_rmssd_ms"),
                "hrv_sdnn_ms": row.get("hrv_sdnn_ms"),
                "hr_mean": row.get("hr_mean"),
                "quality_tier": row.get("quality_tier"),
                "algorithm_version": row.get("algorithm_version"),
                "body": _body_essentials(row),
            },
        }

    # -- sessions ---------------------------------------------------------------

    def wearables_sessions(self, user_id: str, limit: int = 10) -> dict[str, Any]:
        """Recent sessions with status and analytics scalars only.

        No manifest dumps, stream/chunk lists, raw series, or GPS coordinates:
        the stored session summary is reduced to whitelisted scalar fields.
        """
        try:
            safe_limit = max(1, min(LIST_CAP, _safe_int(limit, "limit")))
        except ValueError as exc:
            return _error("invalid_argument", str(exc))
        sessions = self.sessions.list(user_id, limit=safe_limit)
        rows: list[dict[str, Any]] = []
        for session in sessions:
            summary = self.analytics.get(session.id, user_id) or {}
            scalars = {
                key: summary[key]
                for key in _ANALYTICS_SCALARS
                if isinstance(summary.get(key), (int, float, str))
                and not isinstance(summary.get(key), bool)
            }
            rows.append(
                {
                    "id": session.id,
                    "status": session.status,
                    "profile": session.profile,
                    "started_at": session.started_at,
                    "ended_at": session.ended_at,
                    "app_version": session.app_version,
                    "tz_offset_min": session.tz_offset_min,
                    "analytics": scalars,
                }
            )
        return {"ok": True, "sessions": rows, "count": len(rows)}

    def wearables_rollup(self) -> dict[str, Any]:
        """Internal job tool: recompute dirty daily rollups + nightly memories.

        Registered only for the scheduler job runner (never interactive):
        the read tools above are interactive-only by doctrine, so the
        seeded nightly job cannot call them. Lazy import avoids a cycle
        (jobs imports scheduler/memory plumbing).
        """
        from app.modules.wearables.jobs import run_wearables_daily_rollups

        result = run_wearables_daily_rollups(self.db)
        return {"ok": True, "rollup": result}

    def as_tool_map(self) -> dict[str, Callable[..., Any]]:
        """Return the four read-only wearables tool names."""
        names = (
            "wearables_summary",
            "wearables_trend",
            "wearables_daily",
            "wearables_sessions",
        )
        return {name: getattr(self, name) for name in names}

    def as_job_tool_map(self) -> dict[str, Callable[..., Any]]:
        """Return only the internal rollup tool for the job runner registry."""
        return {"wearables_rollup": self.wearables_rollup}


__all__ = ["WearablesTools"]
