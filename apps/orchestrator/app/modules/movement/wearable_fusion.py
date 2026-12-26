"""Best-effort enrichment of phone movement sessions from wearable telemetry.

Phone GPS captures track distance, duration, and elevation, while a paired
watch often records step-counter chunks and PPG heart-rate bursts for the same
window.  This module fills only ``None`` derived fields (``steps``,
``cadence_spm``, ``avg_hr``, ``max_hr``) without ever overwriting values
already provided by the phone.  Every DB and disk lookup is defensive so a
missing wearables table or chunk file never breaks ``/v1/movement/*``.
"""

from __future__ import annotations

import gzip
import json
import logging
import math
import sqlite3
import zlib
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.db.repositories.base import fetch_all
from app.modules.movement.types import Session
from app.modules.wearables import analyze_pressure_samples
from app.modules.wearables import WearablesStore

logger = logging.getLogger(__name__)

_CHUNK_READ_ERRORS = (
    OSError,
    EOFError,
    UnicodeDecodeError,
    ValueError,
    TypeError,
    zlib.error,
)

#: Safe fallback requires the single wearable session to cover >= 80% of the
#: movement window and not exceed 1.5x the movement duration.
_FALLBACK_MIN_COVERAGE = 0.80
_FALLBACK_MAX_DURATION_RATIO = 1.50


def _iso_to_ms(value: str | None) -> int | None:
    """Parse an ISO-8601 timestamp string to UTC epoch milliseconds."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return round(dt.astimezone(UTC).timestamp() * 1000)


def _read_hr_samples_from_chunk(
    path: Path,
    *,
    anchor_utc_ms: int,
    anchor_elapsed_ns: int,
    start_ms: int,
    end_ms: int,
) -> list[float]:
    """Read plausible solo ``heart_rate_bpm`` values within ``[start_ms, end_ms]``."""
    values: list[float] = []
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, dict) or "t" not in item:
                raise ValueError("chunk sample missing timestamp")
            t_ns = int(item["t"])
            sample_utc_ms = anchor_utc_ms + (t_ns - anchor_elapsed_ns) / 1_000_000.0
            if sample_utc_ms < start_ms or sample_utc_ms > end_ms:
                continue
            x = item.get("x")
            if not isinstance(x, list) or not x:
                continue
            try:
                hr = float(x[0])
            except (TypeError, ValueError):
                continue
            if math.isfinite(hr) and 35.0 <= hr <= 200.0:
                values.append(hr)
    return values


def _query_solo_hr(
    db: sqlite3.Connection,
    user_id: str,
    start_ms: int,
    end_ms: int,
    store: WearablesStore,
) -> tuple[int | None, int | None]:
    """Return ``(avg_hr, max_hr)`` from clean solo ``heart_rate_bpm`` samples.

    Requires at least 3 plausible (35..200 bpm) samples in the overlap window;
    otherwise returns ``(None, None)`` so the caller falls back to PPG bursts.
    """
    try:
        rows = fetch_all(
            db,
            "SELECT wc.session_id, wc.rel_path, ws.anchor_utc_ms, ws.anchor_elapsed_ns "
            "FROM wearable_chunks wc "
            "JOIN wearable_sessions ws ON ws.id = wc.session_id "
            "WHERE wc.user_id = ? AND wc.stream = 'heart_rate_bpm' "
            "AND (wc.last_utc_ms IS NULL OR wc.last_utc_ms >= ?) "
            "AND (wc.first_utc_ms IS NULL OR wc.first_utc_ms <= ?) "
            "ORDER BY wc.session_id, wc.sequence ASC",
            (user_id, start_ms, end_ms),
        )
    except sqlite3.Error as exc:
        logger.debug("wearable_fusion: solo HR chunk query skipped: %s", exc)
        return None, None
    if not rows:
        return None, None
    root_dir = store.root_dir
    hrs: list[float] = []
    for row in rows:
        path = root_dir / row["rel_path"]
        if not path.is_file():
            continue
        try:
            hrs.extend(
                _read_hr_samples_from_chunk(
                    path,
                    anchor_utc_ms=int(row["anchor_utc_ms"]),
                    anchor_elapsed_ns=int(row["anchor_elapsed_ns"]),
                    start_ms=start_ms,
                    end_ms=end_ms,
                )
            )
        except _CHUNK_READ_ERRORS as exc:
            logger.debug(
                "wearable_fusion: skipping unreadable HR chunk %s: %s", path, exc
            )
            continue
    if len(hrs) < 3:
        return None, None
    return round(sum(hrs) / len(hrs)), round(max(hrs))


def _read_pressure_samples_from_chunk(
    path: Path,
    *,
    anchor_utc_ms: int,
    anchor_elapsed_ns: int,
    start_ms: int,
    end_ms: int,
) -> list[tuple[float, float]]:
    """Read ``(utc_ms, pressure_hpa)`` samples within ``[start_ms, end_ms]``."""
    points: list[tuple[float, float]] = []
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, dict) or "t" not in item:
                raise ValueError("chunk sample missing timestamp")
            t_ns = int(item["t"])
            sample_utc_ms = anchor_utc_ms + (t_ns - anchor_elapsed_ns) / 1_000_000.0
            if sample_utc_ms < start_ms or sample_utc_ms > end_ms:
                continue
            x = item.get("x")
            if not isinstance(x, list) or not x:
                continue
            try:
                p_hpa = float(x[0])
            except (TypeError, ValueError):
                continue
            if math.isfinite(p_hpa):
                points.append((sample_utc_ms, p_hpa))
    return points


def _query_wearable_elevation_from_chunks(
    db: sqlite3.Connection,
    user_id: str,
    start_ms: int,
    end_ms: int,
    store: WearablesStore,
) -> tuple[float | None, float | None]:
    """Compute drift-filtered elevation directly from overlapping pressure chunks.

    Works on continuous ``eco_continuous`` sessions (``ended_at IS NULL``) and
    partial overlaps where full-session summaries cannot be attributed.
    """
    try:
        rows = fetch_all(
            db,
            "SELECT wc.session_id, wc.rel_path, ws.anchor_utc_ms, ws.anchor_elapsed_ns "
            "FROM wearable_chunks wc "
            "JOIN wearable_sessions ws ON ws.id = wc.session_id "
            "WHERE wc.user_id = ? AND wc.stream = 'pressure' "
            "AND (wc.last_utc_ms IS NULL OR wc.last_utc_ms >= ?) "
            "AND (wc.first_utc_ms IS NULL OR wc.first_utc_ms <= ?) "
            "ORDER BY wc.session_id, wc.sequence ASC",
            (user_id, start_ms, end_ms),
        )
    except sqlite3.Error as exc:
        logger.debug("wearable_fusion: pressure chunk query skipped: %s", exc)
        return None, None
    if not rows:
        return None, None
    points: list[tuple[float, float]] = []
    root_dir = store.root_dir
    for row in rows:
        path = root_dir / row["rel_path"]
        if not path.is_file():
            continue
        try:
            points.extend(
                _read_pressure_samples_from_chunk(
                    path,
                    anchor_utc_ms=int(row["anchor_utc_ms"]),
                    anchor_elapsed_ns=int(row["anchor_elapsed_ns"]),
                    start_ms=start_ms,
                    end_ms=end_ms,
                )
            )
        except _CHUNK_READ_ERRORS as exc:
            logger.debug(
                "wearable_fusion: skipping unreadable pressure chunk %s: %s",
                path,
                exc,
            )
            continue
    if len(points) < 2:
        return None, None
    result = analyze_pressure_samples(points)
    gain = result.get("elevation_gain_m")
    loss = result.get("elevation_loss_m")
    return (
        round(float(gain), 2) if gain is not None else None,
        round(float(loss), 2) if loss is not None else None,
    )


def _query_wearable_elevation(
    db: sqlite3.Connection,
    user_id: str,
    start_ms: int,
    end_ms: int,
    *,
    store: WearablesStore | None = None,
) -> tuple[float | None, float | None]:
    """Compute wearable baro elevation (gain, loss) for ``[start_ms, end_ms]``.

    Prefers raw overlapping ``pressure`` chunks (supports continuous
    ``eco_continuous`` sessions with ``ended_at IS NULL``), falling back to
    fully contained wearable session summaries when no chunks are available.
    """
    if store is not None:
        gain, loss = _query_wearable_elevation_from_chunks(
            db, user_id, start_ms, end_ms, store
        )
        if gain is not None or loss is not None:
            return gain, loss
    try:
        rows = fetch_all(
            db,
            "SELECT ws.started_at, ws.ended_at, wsa.summary_json "
            "FROM wearable_sessions ws "
            "JOIN wearable_session_analytics wsa ON wsa.session_id = ws.id "
            "WHERE ws.user_id = ? AND ws.ended_at IS NOT NULL",
            (user_id,),
        )
    except sqlite3.Error as exc:
        logger.debug("wearable_fusion: elevation query skipped: %s", exc)
        return None, None
    gain_total = 0.0
    loss_total = 0.0
    found_gain = False
    found_loss = False
    for row in rows:
        w_start = _iso_to_ms(row["started_at"])
        w_end = _iso_to_ms(row["ended_at"])
        if w_start is None or w_end is None or w_end <= w_start:
            continue
        if w_start < start_ms or w_end > end_ms:
            continue
        raw = row["summary_json"]
        if not raw:
            continue
        try:
            summary = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(summary, dict):
            continue
        gain_raw = summary.get("elevation_gain_m")
        if gain_raw is not None:
            try:
                gain_f = float(gain_raw)
            except (TypeError, ValueError):
                gain_f = float("nan")
            if math.isfinite(gain_f) and gain_f >= 0:
                gain_total += gain_f
                found_gain = True
        loss_raw = summary.get("elevation_loss_m")
        if loss_raw is not None:
            try:
                loss_f = float(loss_raw)
            except (TypeError, ValueError):
                loss_f = float("nan")
            if math.isfinite(loss_f) and loss_f >= 0:
                loss_total += loss_f
                found_loss = True
    return (
        round(gain_total, 2) if found_gain else None,
        round(loss_total, 2) if found_loss else None,
    )


def _query_pass_tier_hr(
    db: sqlite3.Connection,
    user_id: str,
    start_ms: int,
    end_ms: int,
) -> tuple[int | None, int | None]:
    """Return ``(avg_hr, max_hr)`` from pass-tier PPG bursts overlapping the window."""
    try:
        rows = fetch_all(
            db,
            "SELECT hr_bpm, merge_json FROM wearable_burst_rollups "
            "WHERE user_id = ? AND hr_bpm IS NOT NULL "
            "AND end_utc_ms >= ? AND start_utc_ms <= ?",
            (user_id, start_ms, end_ms),
        )
    except sqlite3.Error as exc:
        logger.debug("wearable_fusion: burst HR query skipped: %s", exc)
        return None, None

    hrs: list[float] = []
    for row in rows:
        merge_raw = row["merge_json"]
        tier: Any = None
        if merge_raw:
            try:
                merge = json.loads(merge_raw)
                if isinstance(merge, dict):
                    tier = merge.get("quality_tier")
            except (TypeError, ValueError):
                tier = None
        # Strictly pass-tier gated (pre-gating rows with no tier default to pass).
        if tier is not None and str(tier) != "pass":
            continue
        try:
            hr = float(row["hr_bpm"])
        except (TypeError, ValueError):
            continue
        if math.isfinite(hr) and hr > 0:
            hrs.append(hr)

    if not hrs:
        return None, None
    return round(sum(hrs) / len(hrs)), round(max(hrs))


def _read_step_samples_from_chunk(
    path: Path,
    *,
    anchor_utc_ms: int,
    anchor_elapsed_ns: int,
    start_ms: int,
    end_ms: int,
) -> list[tuple[float, float]]:
    """Read ``(utc_ms, cumulative_steps)`` samples within ``[start_ms, end_ms]``."""
    samples: list[tuple[float, float]] = []
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, dict) or "t" not in item:
                raise ValueError("chunk sample missing timestamp")
            t_ns = int(item["t"])
            sample_utc_ms = anchor_utc_ms + (t_ns - anchor_elapsed_ns) / 1_000_000.0
            if sample_utc_ms < start_ms or sample_utc_ms > end_ms:
                continue
            x = item.get("x")
            if not isinstance(x, list) or not x:
                continue
            val = float(x[0])
            if math.isfinite(val):
                samples.append((sample_utc_ms, val))
    return samples


def _steps_from_chunks(
    db: sqlite3.Connection,
    user_id: str,
    start_ms: int,
    end_ms: int,
    store: WearablesStore,
) -> int | None:
    """Compute exact step delta in ``[start_ms, end_ms]`` from stored step_counter chunks."""
    try:
        rows = fetch_all(
            db,
            "SELECT wc.session_id, wc.rel_path, ws.anchor_utc_ms, ws.anchor_elapsed_ns "
            "FROM wearable_chunks wc "
            "JOIN wearable_sessions ws ON ws.id = wc.session_id "
            "WHERE wc.user_id = ? AND wc.stream = 'step_counter' "
            "AND (wc.last_utc_ms IS NULL OR wc.last_utc_ms >= ?) "
            "AND (wc.first_utc_ms IS NULL OR wc.first_utc_ms <= ?) "
            "ORDER BY wc.session_id, wc.sequence ASC",
            (user_id, start_ms, end_ms),
        )
    except sqlite3.Error as exc:
        logger.debug("wearable_fusion: chunk query skipped: %s", exc)
        return None

    if not rows:
        return None

    samples_by_session: dict[str, list[tuple[float, float]]] = defaultdict(list)
    root_dir = store.root_dir
    for row in rows:
        path = root_dir / row["rel_path"]
        if not path.is_file():
            continue
        try:
            chunk_samples = _read_step_samples_from_chunk(
                path,
                anchor_utc_ms=int(row["anchor_utc_ms"]),
                anchor_elapsed_ns=int(row["anchor_elapsed_ns"]),
                start_ms=start_ms,
                end_ms=end_ms,
            )
        except _CHUNK_READ_ERRORS as exc:
            logger.debug("wearable_fusion: skipping unreadable chunk %s: %s", path, exc)
            continue
        if chunk_samples:
            samples_by_session[str(row["session_id"])].extend(chunk_samples)

    total_steps = 0.0
    found_window = False
    for samples in samples_by_session.values():
        if len(samples) < 2:
            continue
        samples.sort(key=lambda item: item[0])
        prev = samples[0][1]
        session_steps = 0.0
        for _, curr in samples[1:]:
            if curr >= prev:
                session_steps += curr - prev
            prev = curr
        total_steps += session_steps
        found_window = True

    if not found_window:
        return None
    return round(total_steps)


def _steps_from_session_analytics_fallback(
    db: sqlite3.Connection,
    user_id: str,
    start_ms: int,
    end_ms: int,
) -> int | None:
    """Fallback to ``wearable_session_analytics.steps_delta`` when a single
    wearable session closely spans the movement window.
    """
    m_dur_ms = end_ms - start_ms
    if m_dur_ms <= 0:
        return None

    try:
        rows = fetch_all(
            db,
            "SELECT ws.started_at, ws.ended_at, wsa.steps_delta "
            "FROM wearable_sessions ws "
            "JOIN wearable_session_analytics wsa ON wsa.session_id = ws.id "
            "WHERE ws.user_id = ? AND ws.ended_at IS NOT NULL "
            "AND wsa.steps_delta IS NOT NULL",
            (user_id,),
        )
    except sqlite3.Error as exc:
        logger.debug("wearable_fusion: analytics fallback query skipped: %s", exc)
        return None

    candidates: list[int] = []
    for row in rows:
        w_start = _iso_to_ms(row["started_at"])
        w_end = _iso_to_ms(row["ended_at"])
        if w_start is None or w_end is None or w_end <= w_start:
            continue
        w_dur_ms = w_end - w_start
        overlap_ms = max(0, min(end_ms, w_end) - max(start_ms, w_start))
        if (
            overlap_ms >= _FALLBACK_MIN_COVERAGE * m_dur_ms
            and w_dur_ms <= _FALLBACK_MAX_DURATION_RATIO * m_dur_ms
        ):
            candidates.append(int(row["steps_delta"]))

    if len(candidates) != 1:
        return None
    return candidates[0]


def enrich_movement_session_from_wearables(
    db: sqlite3.Connection,
    user_id: str,
    session: Session,
    *,
    store: WearablesStore | None = None,
) -> dict[str, Any]:
    """Return a dict of ``None`` derived fields that can be filled from wearables.

    Only returns keys whose current value on ``session`` is ``None``:
    ``avg_hr``, ``max_hr``, ``steps``, ``cadence_spm`` plus
    ``ascent_m``/``descent_m`` when both are 0.0 (no phone elevation).
    ``avg_hr``/``max_hr`` prefer clean solo ``heart_rate_bpm`` samples
    (>=3 samples in 35..200 bpm), falling back to pass-tier PPG bursts.
    """
    need_avg_hr = session.avg_hr is None
    need_max_hr = session.max_hr is None
    need_steps = session.steps is None
    need_cadence = session.cadence_spm is None
    need_elevation = (
        float(getattr(session, "ascent_m", 0.0) or 0.0) == 0.0
        and float(getattr(session, "descent_m", 0.0) or 0.0) == 0.0
    )
    if not (
        need_avg_hr
        or need_max_hr
        or need_steps
        or need_cadence
        or need_elevation
    ):
        return {}

    start_ms = _iso_to_ms(session.started_at)
    end_ms = _iso_to_ms(session.ended_at)
    if start_ms is None or end_ms is None or end_ms <= start_ms:
        return {}

    fills: dict[str, Any] = {}

    if need_avg_hr or need_max_hr:
        avg_hr: int | None = None
        max_hr: int | None = None
        if store is not None:
            avg_hr, max_hr = _query_solo_hr(
                db, user_id, start_ms, end_ms, store
            )
        if avg_hr is None and max_hr is None:
            avg_hr, max_hr = _query_pass_tier_hr(db, user_id, start_ms, end_ms)
        if need_avg_hr and avg_hr is not None:
            fills["avg_hr"] = avg_hr
        if need_max_hr and max_hr is not None:
            fills["max_hr"] = max_hr

    if need_elevation:
        ascent_m, descent_m = _query_wearable_elevation(
            db, user_id, start_ms, end_ms, store=store
        )
        if ascent_m is not None:
            fills["ascent_m"] = ascent_m
        if descent_m is not None:
            fills["descent_m"] = descent_m

    if need_steps or need_cadence:
        steps_val: int | None = session.steps
        if need_steps:
            steps_from_watch: int | None = None
            if store is not None:
                steps_from_watch = _steps_from_chunks(
                    db, user_id, start_ms, end_ms, store
                )
            if steps_from_watch is None:
                steps_from_watch = _steps_from_session_analytics_fallback(
                    db, user_id, start_ms, end_ms
                )
            if steps_from_watch is not None:
                fills["steps"] = steps_from_watch
                steps_val = steps_from_watch

        if need_cadence and steps_val is not None and steps_val >= 0:
            denom_s = (
                session.moving_s
                if session.moving_s and session.moving_s > 0
                else session.duration_s
            )
            if denom_s and denom_s > 0:
                fills["cadence_spm"] = round(steps_val / (denom_s / 60.0), 1)

    return fills
