"""Burst/daily rollups, pooled HRV, async single-flight analysis, series scan.

Pooling rule (the correctness core of Task 5): daily HRV is never an average
of per-burst RMSSDs. Each burst stores mergeable sums (``sum_ibi``,
``sum_succ_diff2``, ``succ_n``, ``sum_ibi2`` over its *within-burst* cleaned
IBIs); a day pools those sums and only then takes roots:

    RMSSD = sqrt(sum_succ_diff2 / succ_n)
    SDNN  = sqrt((sum_ibi2 - sum_ibi^2 / N) / (N - 1))     (sample SDNN, N = Σibi_n)

Successive differences never span bursts (the gap is minutes, not a beat).
Only tier-``pass`` bursts pool (legacy rows with no recorded tier are
treated as pass, as in ``app.modules.wearables.body``); non-pass bursts are excluded
entirely -- their merge sums never enter a pool, regardless of any gated
value stored on the row.

Daily rows are calendar local dates in each session's fixed tz offset
(``tz_name`` like ``UTC+05:30``). Sleep fields (Task 6, migration 0030) are
attributed to the wake local date (noon-to-noon) via each summary's
``body_by_date``; see ``app.modules.wearables.body``. When process death/reboot
splits one night into several sessions, the contiguous non-overlapping
fragments for a wake date are stitched into a single daily sleep entry
(see ``STITCH_MAX_GAP_MIN`` and ``_stitch_sleep_fragments``); overlapping
or non-contiguous candidates fall back to the single winner entry.
Session-level aggregates that have no per-day split in the summary
(chunk count/fingerprint, hardware-HR totals, pooled
motion RMS) are attributed to the session's local start date so day totals
conserve; per-date activity (steps/GPS/active/worn) and bursts split by
their own timestamps.

Async analysis is single-flight per session: an in-process per-session lock
plus the ``wearable_analysis_pending`` DB marker (migration 0029) set before
the background compute starts and cleared when it finishes. A marker older
than ``PENDING_STALE_SEC`` is treated as crashed and may be reclaimed.
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import math
import re
import sqlite3
import statistics
import threading
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.db.repositories.base import fetch_all
from app.modules.wearables.repo import (
    WearableAnalyticsRepo,
    WearableBurstRollupRepo,
    WearableChunkRepo,
    WearableDailyRollupRepo,
    WearableSession,
    WearableSessionRepo,
    _utc_iso,
)
from app.modules.wearables.body import (
    ALGORITHM_VERSION as BODY_ALGORITHM_VERSION,
)
from app.modules.wearables.body import (
    _burst_is_stationary_high_hr,
    _burst_tier,
    _is_stationary_high_hr,
    _local_iso,
    nightly_log_rmssd_from_bursts,
    resting_hr_from_bursts,
    weighted_median,
)
from app.modules.wearables.processing import (
    ROLLUP_PIPELINE_VER,
    _PpgBurstAccumulator,
    _read_chunk,
    compute_session_analysis_with_rollups,
    local_date_str,
    tz_name_for_offset,
)
from app.modules.wearables.store import WearablesStore

logger = logging.getLogger(__name__)

#: A pending marker older than this belongs to a dead worker and is reclaimable.
PENDING_STALE_SEC = 600

#: Maximum gap (minutes) between successive sleep fragments for the daily
#: rollup to stitch them into one night. Aligns with body's internal
#: off-gap limit (``SLEEP_INTERNAL_OFF_GAP_MAX_MIN``): a reboot-sized
#: capture gap up to this long is treated as downtime between fragments
#: of one night; a longer gap is not continuous sleep and is not stitched.
STITCH_MAX_GAP_MIN = 30.0

__all__ = [
    "PENDING_STALE_SEC",
    "STITCH_MAX_GAP_MIN",
    "analyze_and_persist",
    "contributing_dates",
    "is_analysis_pending",
    "local_date_for_session",
    "offset_tz_name_for_query",
    "pooled_hrv",
    "query_series",
    "recompute_daily",
    "recompute_daily_for_session",
    "recompute_dirty_days",
    "run_analysis_sync",
    "run_background_analysis",
    "session_lock",
    "trigger_background_analysis",
    "tz_name_for_offset",
]


# ---------------------------------------------------------------------------
# Pooled HRV
# ---------------------------------------------------------------------------


def pooled_hrv(merges: list[dict[str, Any]]) -> tuple[float | None, float | None]:
    """Pool merge_json dicts into (RMSSD ms, SDNN ms); never averaged RMSSDs.

    Only tier-``pass`` merges pool: a merge carrying a non-pass
    ``quality_tier`` (``low``/``reject``) is excluded entirely, sums and
    all, as is a stationary high-HR artifact merge (see
    ``app.modules.wearables.body``) -- the latter guards recomputes over rows
    stored before that gate existed. Merges with no recorded tier
    (pre-gating rows) pool as before.
    """
    filtered: list[dict[str, Any]] = []
    for m in merges:
        tier = m.get("quality_tier")
        if tier is not None and str(tier) != "pass":
            continue
        hr_value: float | None = None
        for key in ("hr_bpm_raw", "hr_bpm_gated"):
            if m.get(key) is not None:
                hr_value = float(m[key])
                break
        if _is_stationary_high_hr(
            hr_bpm=hr_value,
            acc_rms_g=m.get("acc_rms_g"),
            acc_enmo_mg=m.get("acc_enmo_mg"),
        ):
            continue
        filtered.append(m)
    merges = filtered
    sum_ibi = sum(float(m.get("sum_ibi") or 0.0) for m in merges)
    sum_succ2 = sum(float(m.get("sum_succ_diff2") or 0.0) for m in merges)
    succ_n = sum(int(m.get("succ_n") or 0) for m in merges)
    sum_ibi2 = sum(float(m.get("sum_ibi2") or 0.0) for m in merges)
    # IBI count N: prefer an explicit count, else derive succ_n + bursts.
    ibi_n = 0
    for m in merges:
        if m.get("ibi_n") is not None:
            ibi_n += int(m["ibi_n"])
        elif m.get("ibi_count") is not None:
            ibi_n += int(m["ibi_count"])
        else:
            ibi_n += int(m.get("succ_n") or 0) + (1 if int(m.get("succ_n") or 0) > 0 else 0)
    rmssd = round(math.sqrt(sum_succ2 / succ_n), 2) if succ_n > 0 else None
    sdnn: float | None = None
    if ibi_n >= 2:
        var = (sum_ibi2 - (sum_ibi * sum_ibi) / ibi_n) / (ibi_n - 1)
        sdnn = round(math.sqrt(max(0.0, var)), 2)
    return rmssd, sdnn


# ---------------------------------------------------------------------------
# Tz helpers
# ---------------------------------------------------------------------------

_TZ_OFFSET_RE = re.compile(r"^(?:UTC)?([+-])(\d{1,2})(?::?(\d{2}))?$")  # pii-scan: allow-private-ip


def offset_tz_name_for_query(tz_name: str, reference: date | None = None) -> str:
    """Resolve a query ``tz`` to the stored offset tz_name (``UTC+05:30``).

    Accepts ``UTC+05:30`` / ``+05:30`` / ``+0530`` directly, or any IANA zone
    (its offset at ``reference`` — today by default — is used; sessions only
    store fixed offsets, so DST-exact historical grouping is Task 6 scope).
    Raises ``ValueError`` for unknown zones.
    """
    candidate = (tz_name or "").strip()
    if not candidate:
        raise ValueError("unknown timezone: ''")
    m = _TZ_OFFSET_RE.match(candidate)
    if m and (":" in candidate or candidate.startswith(("UTC", "+", "-"))):
        sign = -1 if m.group(1) == "-" else 1
        minutes = sign * (int(m.group(2)) * 60 + int(m.group(3) or 0))
        return tz_name_for_offset(minutes)
    if candidate.upper() in {"UTC", "GMT", "Z"}:
        return "UTC+00:00"
    ref = reference or datetime.now(UTC).date()
    try:
        zone = ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone: {candidate!r}") from exc
    offset = datetime(ref.year, ref.month, ref.day, tzinfo=zone).utcoffset()
    minutes = int(offset.total_seconds() // 60) if offset is not None else 0
    return tz_name_for_offset(minutes)


def _parse_iso_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def local_date_for_session(session: WearableSession, utc_ms: float) -> str:
    return local_date_str(utc_ms, session.tz_offset_min)


def contributing_dates(
    session: WearableSession,
    summary: dict[str, Any] | None,
    bursts: list[dict[str, Any]],
) -> set[str]:
    """Local dates a session contributes to (its offset's calendar days)."""
    dates: set[str] = set()
    dates.add(local_date_for_session(session, session.anchor_utc_ms))
    try:
        started = _parse_iso_dt(session.started_at)
        dates.add(local_date_for_session(session, started.timestamp() * 1000))
    except ValueError:
        pass
    if session.ended_at:
        try:
            ended = _parse_iso_dt(session.ended_at)
            dates.add(local_date_for_session(session, ended.timestamp() * 1000))
        except ValueError:
            pass
    for b in bursts:
        dates.add(local_date_for_session(session, float(b["start_utc_ms"])))
    if summary:
        activity = summary.get("activity_by_date") or {}
        if isinstance(activity, dict):
            dates.update(str(d) for d in activity)
        # Task 6: sleep wake dates (noon-to-noon) can differ from the
        # calendar dates the session's samples/bursts fall on.
        body_by_date = summary.get("body_by_date") or {}
        if isinstance(body_by_date, dict):
            dates.update(str(d) for d in body_by_date)
    return dates


# ---------------------------------------------------------------------------
# Daily recompute
# ---------------------------------------------------------------------------


def _all_sessions(db: sqlite3.Connection, user_id: str) -> list[WearableSession]:
    rows = fetch_all(
        db,
        "SELECT * FROM wearable_sessions WHERE user_id = ? ORDER BY started_at, id",
        (user_id,),
    )
    return [WearableSession.from_row(r) for r in rows]


# ---------------------------------------------------------------------------
# Sleep fragment stitching (fragmented nights split across sessions)
# ---------------------------------------------------------------------------

_SLEEP_VALIDITY_RANK = {"ok": 3, "partial": 2, "invalid": 1, "none": 0}


def _sleep_winner(
    candidates: list[tuple[dict[str, Any], int]],
) -> dict[str, Any] | None:
    """Pre-stitching winner rule, preserved exactly as the fallback.

    Highest validity rank (ok > partial > invalid > none), then longest
    SPT; ties keep the earliest-collected candidate.
    """
    winner: dict[str, Any] | None = None
    winner_rank = -1
    winner_spt = 0.0
    for entry, _tz_offset_min in candidates:
        validity = str(entry.get("sleep_validity") or "none")
        rank = _SLEEP_VALIDITY_RANK.get(validity, 0)
        spt = float(entry.get("sleep_spt_min") or 0.0)
        if (
            winner is None
            or rank > winner_rank
            or (rank == winner_rank and spt > winner_spt)
        ):
            winner = entry
            winner_rank = rank
            winner_spt = spt
    return dict(winner) if winner is not None else None


def _fragment_spt_min(entry: dict[str, Any]) -> float:
    """Fragment SPT, derived from its window when not recorded."""
    spt = entry.get("sleep_spt_min")
    if spt is not None:
        return float(spt)
    return (
        float(entry["sleep_wake_utc_ms"]) - float(entry["sleep_onset_utc_ms"])
    ) / 60_000.0


def _fragment_waso_min(entry: dict[str, Any]) -> float:
    """Fragment WASO, derived as SPT - TST (body's definition) if absent."""
    waso = entry.get("waso_min")
    if waso is not None:
        return float(waso)
    return max(0.0, _fragment_spt_min(entry) - float(entry["sleep_tst_min"]))


def _fragment_awakenings(entry: dict[str, Any]) -> int:
    """Fragment awakenings; an unrecorded count contributes 0 to the sum."""
    awakenings = entry.get("awakenings")
    return int(float(awakenings)) if awakenings is not None else 0


def _is_stitchable_sleep(entry: dict[str, Any]) -> bool:
    """True when an entry carries a usable sleep window + scored TST.

    Entries with validity none/invalid have null metrics (see
    ``body._empty_sleep``), so they are never fragments -- and never block
    stitching real fragments. SPT/WASO/awakenings are derivable when a
    stored entry omits them (see the ``_fragment_*`` helpers); malformed
    numeric fields disqualify the entry instead.
    """
    try:
        onset_ms = entry.get("sleep_onset_utc_ms")
        wake_ms = entry.get("sleep_wake_utc_ms")
        tst_min = entry.get("sleep_tst_min")
        if onset_ms is None or wake_ms is None or tst_min is None:
            return False
        waso_min = entry.get("waso_min")
        return (
            float(wake_ms) > float(onset_ms)
            and _fragment_spt_min(entry) > 0
            and float(tst_min) >= 0
            and (waso_min is None or float(waso_min) >= 0)
        )
    except (TypeError, ValueError, KeyError):
        return False


def _stitch_sleep_fragments(
    fragments: list[tuple[dict[str, Any], int]],
) -> dict[str, Any] | None:
    """Merge one contiguous chain of sleep fragments, or return ``None``.

    Fragments (``(entry, tz_offset_min)`` pairs from contributor sessions)
    are sorted by onset. They stitch only when the whole sorted chain is
    non-overlapping (each ``next.onset >= prev.wake``) with every gap
    ``<= STITCH_MAX_GAP_MIN``; any overlap (the same period scored by two
    sessions) or wider gap returns ``None`` so the caller falls back to
    the winner rule.

    Merged entry: onset/wake span first onset..last wake; SPT is that
    full span (so stitch gaps are inside SPT and depress efficiency);
    TST and WASO are the sums of the fragment values and awakenings the
    sum of fragment awakenings -- a stitch gap is capture downtime, so
    its minutes count in neither TST nor WASO and it is not an awakening.
    Efficiency and midpoint are recomputed over the merged span; wear
    fraction / accel coverage are SPT-weighted means of the fragments.

    Light evidence is merged across fragments: ``light_confirmed_sleep`` is
    true when any fragment confirms lights-out dark overlap, with
    ``lights_out_utc_ms`` the earliest confirmed lights-out and
    ``lights_on_utc_ms`` the latest confirmed lights-on across the stitched
    chain (false when any fragment saw light data but none confirmed, null
    when no fragment had light data).

    Validity is always ``partial`` for a stitched entry (reason
    ``stitched_fragments`` appended to the de-duplicated fragment
    reasons): even when every fragment is independently ``ok``, the
    unobserved downtime between fragments could hide a wake period, so
    true continuity is unknown. A single fragment never reaches this
    function, so unstitched entries keep their validity exactly.
    """
    if len(fragments) < 2:
        return None
    ordered = sorted(
        fragments,
        key=lambda pair: (
            float(pair[0]["sleep_onset_utc_ms"]),
            float(pair[0]["sleep_wake_utc_ms"]),
        ),
    )
    max_gap_ms = STITCH_MAX_GAP_MIN * 60_000
    for (prev_entry, _), (next_entry, _) in itertools.pairwise(ordered):
        gap_ms = float(next_entry["sleep_onset_utc_ms"]) - float(
            prev_entry["sleep_wake_utc_ms"]
        )
        if gap_ms < 0 or gap_ms > max_gap_ms:
            return None

    first_entry, first_tz_offset_min = ordered[0]
    last_entry, last_tz_offset_min = ordered[-1]
    onset_ms = float(first_entry["sleep_onset_utc_ms"])
    wake_ms = float(last_entry["sleep_wake_utc_ms"])
    tst_min = sum(float(entry["sleep_tst_min"]) for entry, _ in ordered)
    waso_min = sum(_fragment_waso_min(entry) for entry, _ in ordered)
    spt_min = (wake_ms - onset_ms) / 60_000.0

    reason_parts: list[str] = []
    for entry, _ in ordered:
        reason = entry.get("sleep_reason")
        if reason:
            reason_str = str(reason)
            if reason_str not in reason_parts:
                reason_parts.append(reason_str)
    reason_parts.append("stitched_fragments")

    merged: dict[str, Any] = dict(first_entry)
    merged["sleep_onset_utc_ms"] = first_entry["sleep_onset_utc_ms"]
    merged["sleep_wake_utc_ms"] = last_entry["sleep_wake_utc_ms"]
    merged["sleep_tst_min"] = round(tst_min, 4)
    merged["sleep_spt_min"] = round(spt_min, 4)
    merged["sleep_efficiency"] = (
        round(100.0 * tst_min / spt_min, 4) if spt_min > 0 else None
    )
    merged["waso_min"] = round(waso_min, 4)
    merged["awakenings"] = sum(_fragment_awakenings(entry) for entry, _ in ordered)
    merged["sleep_onset_local"] = first_entry.get("sleep_onset_local") or _local_iso(
        onset_ms, first_tz_offset_min
    )
    merged["sleep_wake_local"] = last_entry.get("sleep_wake_local") or _local_iso(
        wake_ms, last_tz_offset_min
    )
    midpoint_ms = onset_ms + (wake_ms - onset_ms) // 2
    merged["sleep_midpoint_local"] = _local_iso(midpoint_ms, first_tz_offset_min)
    merged["sleep_validity"] = "partial"
    merged["sleep_reason"] = ";".join(reason_parts)
    for merged_key, fragment_key in (
        ("sleep_wear_fraction", "sleep_wear_fraction"),
        ("sleep_acc_coverage", "sleep_acc_coverage"),
    ):
        weighted_sum = 0.0
        weight_total = 0.0
        for entry, _ in ordered:
            value = entry.get(fragment_key)
            if value is None:
                continue
            weight = _fragment_spt_min(entry)
            weighted_sum += float(value) * weight
            weight_total += weight
        merged[merged_key] = (
            round(weighted_sum / weight_total, 4) if weight_total > 0 else None
        )

    # Merge ambient-light sleep evidence across every fragment instead of
    # inheriting only first_entry's fields (later fragments may carry the
    # lights-out/on confirmation).
    confirmed_values = [
        bool(entry.get("light_confirmed_sleep"))
        for entry, _ in ordered
        if entry.get("light_confirmed_sleep") is not None
    ]
    lights_out_values: list[float] = []
    lights_on_values: list[float] = []
    for entry, _ in ordered:
        for key, bucket in (
            ("lights_out_utc_ms", lights_out_values),
            ("lights_on_utc_ms", lights_on_values),
        ):
            value = entry.get(key)
            if value is None:
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(numeric):
                bucket.append(numeric)
    if any(confirmed_values):
        merged["light_confirmed_sleep"] = True
        merged["lights_out_utc_ms"] = (
            round(min(lights_out_values)) if lights_out_values else None
        )
        merged["lights_on_utc_ms"] = (
            round(max(lights_on_values)) if lights_on_values else None
        )
    elif confirmed_values:
        merged["light_confirmed_sleep"] = False
        merged["lights_out_utc_ms"] = None
        merged["lights_on_utc_ms"] = None
    else:
        merged["light_confirmed_sleep"] = None
        merged["lights_out_utc_ms"] = None
        merged["lights_on_utc_ms"] = None
    return merged


def _select_sleep_entry(
    candidates: list[tuple[dict[str, Any], int]],
) -> dict[str, Any] | None:
    """Resolve the daily sleep entry from every contributor's entry.

    0 candidates -> ``None``; 1 candidate -> that entry unchanged.
    Otherwise stitch the stitchable fragments when they form one
    contiguous non-overlapping chain; overlapping or non-contiguous
    candidates (and any chain broken by a >``STITCH_MAX_GAP_MIN`` gap)
    fall back to the historical winner selection over all candidates.
    """
    if not candidates:
        return None
    if len(candidates) == 1:
        return dict(candidates[0][0])
    stitchable = [pair for pair in candidates if _is_stitchable_sleep(pair[0])]
    merged = _stitch_sleep_fragments(stitchable)
    if merged is not None:
        return merged
    return _sleep_winner(candidates)


def recompute_daily(
    db: sqlite3.Connection, *, user_id: str, local_date: str, tz_name: str
) -> dict[str, Any] | None:
    """Rebuild one (user, local_date, tz_name) daily row from bursts+analytics.

    Deletes the row when no session contributes any more. Returns the row.
    """
    analytics = WearableAnalyticsRepo(db)
    burst_repo = WearableBurstRollupRepo(db)
    contributors = []  # (session, summary|None, bursts_today, bursts_all)
    for session in _all_sessions(db, user_id):
        if tz_name_for_offset(session.tz_offset_min) != tz_name:
            continue
        summary = analytics.get(session.id, user_id)
        bursts = burst_repo.list_for_session(session.id, user_id)
        if local_date not in contributing_dates(session, summary, bursts):
            continue
        today = [
            b for b in bursts
            if local_date_for_session(session, float(b["start_utc_ms"])) == local_date
        ]
        contributors.append((session, summary, today, bursts))

    daily_repo = WearableDailyRollupRepo(db)
    if not contributors:
        daily_repo.delete(user_id, local_date, tz_name)
        return None

    device_ids = sorted({s.device_id for s, _, _, _ in contributors})
    steps_total: int | None = None
    gps_total: float | None = None
    active_total: float | None = None
    worn_total: float | None = None
    acc_min_total: float | None = None
    chunk_count = 0
    fingerprints: list[str] = []
    hw_hr_n = 0
    hr_weighted_sum = 0.0
    hr_weight = 0.0
    hr_median_values: list[float] = []
    motion_num = 0.0
    motion_den = 0
    all_day_bursts: list[dict[str, Any]] = []
    # Every contributor burst (not just bursts starting today): the nightly
    # RMSSD window spans the previous evening, so it is recomputed from
    # burst rows across the full sleep period -- never from a session
    # summary's precomputed HR values.
    all_contributor_bursts: list[dict[str, Any]] = []
    # Task 6 body aggregates (from contributor summaries' body_by_date).
    body_activity_total: float | None = None
    body_sedentary_total: float | None = None
    body_light_total: float | None = None
    body_moderate_total: float | None = None
    body_vigorous_total: float | None = None
    body_mvpa_bout_total: float | None = None
    body_sedentary_bout_total: float | None = None
    body_sedentary_longest = 0
    sedentary_longest_seen = False
    body_reboot_resets = 0
    body_cadence_values: list[float] = []
    # Every contributor's sleep entry for this wake date, with its
    # session's tz offset. Resolved after the loop by
    # _select_sleep_entry: contiguous fragments stitch into one night,
    # anything else falls back to the historical single winner.
    sleep_candidates: list[tuple[dict[str, Any], int]] = []
    # Body-v5 per-date analytics aggregated across contributor sessions.
    body_tags: dict[str, dict[str, Any]] = {}
    body_daylight_total: float | None = None
    body_dark_windows: list[dict[str, Any]] = []
    body_dark_windows_seen = False
    body_floors_total: int | None = None
    body_elevation_gain_total: float | None = None
    body_elevation_loss_total: float | None = None
    body_pressure_medians: list[float] = []
    body_solo_hr_medians: list[tuple[float, float]] = []
    body_solo_hr_count = 0
    body_solo_hr_min_values: list[float] = []
    body_solo_hr_max_values: list[float] = []
    body_ppg_pah_weighted: list[tuple[float, float]] = []

    for session, summary, today_bursts, bursts_all in contributors:
        all_day_bursts.extend(today_bursts)
        all_contributor_bursts.extend(bursts_all)
        start_date = local_date_for_session(
            session, _parse_iso_dt(session.started_at).timestamp() * 1000
        ) if session.started_at else local_date_for_session(session, session.anchor_utc_ms)
        is_start_date = local_date == start_date
        activity = (summary or {}).get("activity_by_date") or {}
        day_activity = activity.get(local_date) if isinstance(activity, dict) else None
        if isinstance(day_activity, dict):
            if day_activity.get("steps_delta") is not None:
                steps_total = (steps_total or 0) + int(day_activity["steps_delta"])
            if day_activity.get("gps_distance_m") is not None:
                gps_total = (gps_total or 0.0) + float(day_activity["gps_distance_m"])
            if day_activity.get("active_min") is not None:
                active_total = (active_total or 0.0) + float(day_activity["active_min"])
            if day_activity.get("worn_min") is not None:
                worn_total = (worn_total or 0.0) + float(day_activity["worn_min"])
            if day_activity.get("acc_min") is not None:
                acc_min_total = (acc_min_total or 0.0) + float(day_activity["acc_min"])
        elif summary is not None and is_start_date:
            # Pre-activity summaries: fall back to session scalars on start date.
            if summary.get("steps_delta") is not None:
                steps_total = (steps_total or 0) + int(summary["steps_delta"])
            if summary.get("gps_distance_m") is not None:
                gps_total = (gps_total or 0.0) + float(summary["gps_distance_m"])
            if summary.get("active_min") is not None:
                active_total = (active_total or 0.0) + float(summary["active_min"])
            if summary.get("worn_min") is not None:
                worn_total = (worn_total or 0.0) + float(summary["worn_min"])

        # Body (Task 6): this date's entry in the session's body_by_date.
        body_by_date = (summary or {}).get("body_by_date") or {}
        body_entry = (
            body_by_date.get(local_date) if isinstance(body_by_date, dict) else None
        )
        if isinstance(body_entry, dict):
            def _add_body(
                total: float | None, key: str, entry: dict[str, Any] = body_entry
            ) -> float | None:
                value = entry.get(key)
                if value is None:
                    return total
                return (total or 0.0) + float(value)

            body_activity_total = _add_body(body_activity_total, "activity_min")
            body_sedentary_total = _add_body(body_sedentary_total, "sedentary_min")
            body_light_total = _add_body(body_light_total, "light_min")
            body_moderate_total = _add_body(body_moderate_total, "moderate_min")
            body_vigorous_total = _add_body(body_vigorous_total, "vigorous_min")
            body_mvpa_bout_total = _add_body(body_mvpa_bout_total, "mvpa_bout_min")
            body_sedentary_bout_total = _add_body(
                body_sedentary_bout_total, "sedentary_bout_min"
            )
            if body_entry.get("cadence_steps_min") is not None:
                body_cadence_values.append(float(body_entry["cadence_steps_min"]))
            body_reboot_resets += int(body_entry.get("steps_reboot_resets") or 0)
            longest = body_entry.get("sedentary_longest_bout_min")
            if longest is not None:
                sedentary_longest_seen = True
                body_sedentary_longest = max(body_sedentary_longest, int(longest))
            elif any(
                body_entry.get(key) is not None
                for key in (
                    "activity_min",
                    "sedentary_min",
                    "light_min",
                    "moderate_min",
                    "vigorous_min",
                    "acc_min",
                    "sedentary_bout_min",
                    "mvpa_bout_min",
                    "body_steps",
                )
            ):
                # Body/activity data for this date but no recorded longest
                # bout (e.g. a minimal summary entry): measured, so 0 -- not
                # null. Sleep/burst-only entries carry None activity fields
                # and fall through to null below.
                sedentary_longest_seen = True
            # Body-v5 per-date analytics: aggregate instead of dropping.
            daylight = body_entry.get("daylight_min")
            if daylight is not None:
                try:
                    body_daylight_total = (
                        (body_daylight_total or 0.0) + float(daylight)
                    )
                except (TypeError, ValueError):
                    pass
            dark_windows = body_entry.get("dark_windows")
            if isinstance(dark_windows, list):
                body_dark_windows_seen = True
                body_dark_windows.extend(
                    dict(window)
                    for window in dark_windows
                    if isinstance(window, dict)
                )
            floors = body_entry.get("floors_est")
            if floors is not None:
                try:
                    body_floors_total = (body_floors_total or 0) + int(floors)
                except (TypeError, ValueError):
                    pass
            elev_gain = body_entry.get("elevation_gain_m")
            if elev_gain is not None:
                try:
                    body_elevation_gain_total = (
                        (body_elevation_gain_total or 0.0) + float(elev_gain)
                    )
                except (TypeError, ValueError):
                    pass
            elev_loss = body_entry.get("elevation_loss_m")
            if elev_loss is not None:
                try:
                    body_elevation_loss_total = (
                        (body_elevation_loss_total or 0.0) + float(elev_loss)
                    )
                except (TypeError, ValueError):
                    pass
            pressure_median = body_entry.get("pressure_hpa_median")
            if pressure_median is not None:
                try:
                    pressure_val = float(pressure_median)
                except (TypeError, ValueError):
                    pressure_val = float("nan")
                if math.isfinite(pressure_val):
                    body_pressure_medians.append(pressure_val)
            solo_count_raw = body_entry.get("solo_hr_sample_count")
            solo_count = 0
            if solo_count_raw is not None:
                try:
                    solo_count = max(0, int(solo_count_raw))
                except (TypeError, ValueError):
                    solo_count = 0
                body_solo_hr_count += solo_count
            solo_median = body_entry.get("solo_hr_bpm_median")
            if solo_median is not None:
                try:
                    solo_val = float(solo_median)
                except (TypeError, ValueError):
                    solo_val = float("nan")
                if math.isfinite(solo_val):
                    body_solo_hr_medians.append(
                        (
                            solo_val,
                            float(solo_count) if solo_count > 0 else 1.0,
                        )
                    )
            for key, bucket in (
                ("solo_hr_bpm_min", body_solo_hr_min_values),
                ("solo_hr_bpm_max", body_solo_hr_max_values),
            ):
                raw_val = body_entry.get(key)
                if raw_val is None:
                    continue
                try:
                    numeric_val = float(raw_val)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(numeric_val):
                    bucket.append(numeric_val)
            ppg_pah_mae = body_entry.get("ppg_vs_pah_hr_mae_bpm")
            if ppg_pah_mae is not None:
                try:
                    mae_val = float(ppg_pah_mae)
                except (TypeError, ValueError):
                    mae_val = float("nan")
                if math.isfinite(mae_val):
                    body_ppg_pah_weighted.append(
                        (
                            mae_val,
                            float(solo_count) if solo_count > 0 else 1.0,
                        )
                    )
            day_tags = body_entry.get("tags")
            if isinstance(day_tags, dict):
                for label, tag in day_tags.items():
                    if not isinstance(tag, dict):
                        continue
                    agg_tag = body_tags.setdefault(
                        str(label),
                        {"count": 0, "timestamps_utc_ms": []},
                    )
                    try:
                        agg_tag["count"] = int(agg_tag["count"]) + int(
                            tag.get("count") or 0
                        )
                    except (TypeError, ValueError):
                        pass
                    raw_ts = tag.get("timestamps_utc_ms")
                    if isinstance(raw_ts, list):
                        for ts_val in raw_ts:
                            try:
                                ts_f = float(ts_val)
                            except (TypeError, ValueError):
                                continue
                            if math.isfinite(ts_f):
                                agg_tag["timestamps_utc_ms"].append(round(ts_f))
            # NOTE: the entry's precomputed nightly/resting HR values are
            # intentionally not consumed here -- daily resting and nightly
            # RMSSD are recomputed below from burst rows only, so a stale
            # session summary can never reintroduce gated-out values.
            sleep_candidates.append((dict(body_entry), session.tz_offset_min))

        if summary is not None and is_start_date:
            chunk_count += int(summary.get("chunk_count") or 0)
            if summary.get("chunk_fingerprint"):
                fingerprints.append(str(summary["chunk_fingerprint"]))
            hw_n = int(summary.get("hw_hr_n") or 0)
            hw_hr_n += hw_n
            hw_mean = summary.get("hw_hr_mean_bpm")
            if hw_mean is not None and hw_n > 0:
                hr_weighted_sum += float(hw_mean) * hw_n
                hr_weight += hw_n
            if summary.get("hw_hr_median_bpm") is not None:
                hr_median_values.append(float(summary["hw_hr_median_bpm"]))
            if summary.get("motion_rms") is not None:
                n = int(summary.get("acc_sample_count") or 0)
                if n > 0:
                    motion_num += float(summary["motion_rms"]) ** 2 * n
                    motion_den += n

    # Resolve the daily sleep entry from all collected candidates before
    # nightly RMSSD / quality use it below: stitched fragments contribute
    # their merged onset..wake window (bursts from every contributor
    # session are already pooled in all_contributor_bursts).
    sleep_entry = _select_sleep_entry(sleep_candidates)

    for b in all_day_bursts:
        # Burst HR feeds the daily hr_mean/hr_median aggregates only for
        # tier-pass bursts: a stored low/reject row's (possibly leaked,
        # pre-fix) top-level HR must never re-enter daily aggregates on
        # recompute. Hardware-HR aggregates above are unaffected (they are
        # the separate hw_hr_* session fields, not burst/resting HR).
        if _burst_tier(b) != "pass" or _burst_is_stationary_high_hr(b):
            continue
        if b.get("hr_bpm") is not None:
            w = int(b.get("ibi_count") or 0) or 1
            hr_weighted_sum += float(b["hr_bpm"]) * w
            hr_weight += w
            hr_median_values.append(float(b["hr_bpm"]))

    merges = []
    for b in all_day_bursts:
        # Pooling includes tier-pass bursts only, excluded entirely (merge
        # sums and all) -- not merely via their gated fields, so rows stored
        # before gated fields became pass-only cannot leak into pooled HRV.
        # The gated-null check additionally withholds a pass burst whose
        # RMSSD was withheld. Pre-Task-6 rows carry no tier/gated field
        # (_burst_tier defaults them to pass) and still pool.
        if _burst_tier(b) != "pass" or _burst_is_stationary_high_hr(b):
            continue
        merge = dict(b.get("merge_json") or {})
        if "quality_tier" in merge and merge.get("hrv_rmssd_ms_gated") is None:
            continue
        merge.setdefault("ibi_count", b.get("ibi_count"))
        merges.append(merge)
    rmssd, sdnn = pooled_hrv(merges)
    sqi_vals = [float(b["ppg_sqi"]) for b in all_day_bursts if b.get("ppg_sqi") is not None]
    valid_sec = sum(
        max(0.0, (float(b["end_utc_ms"]) - float(b["start_utc_ms"])) / 1000.0)
        for b in all_day_bursts
    )

    if worn_total is not None:
        coverage = min(100.0, worn_total / 1440.0 * 100.0)
    elif acc_min_total is not None:
        coverage = min(100.0, acc_min_total / 1440.0 * 100.0)
    else:
        coverage = None

    fingerprint = None
    if fingerprints:
        fingerprint = hashlib.sha256(
            "\n".join(sorted(fingerprints)).encode("utf-8")
        ).hexdigest()

    # --- Task 6 body fields -------------------------------------------------
    # Resting HR: tier-pass burst rows only (with the ENMO < 110 mg rule
    # inside resting_hr_from_bursts). No hardware-HR/session-summary
    # fallback -- hw aggregates stay in hw_hr_mean_bpm/hw_hr_n above, and
    # with no qualifying bursts resting is null with resting_hr_n == 0.
    resting_hr_bpm: float | None
    resting_hr_n: int
    resting_hr_bpm, resting_hr_n = resting_hr_from_bursts(all_day_bursts)

    # Nightly RMSSD: recomputed from burst rows inside the scored sleep
    # window (tier-pass only, via nightly_log_rmssd_from_bursts), using
    # every contributor burst -- never a session summary's precomputed
    # nightly/HR values (see the body_entry note in the contributor loop).
    nightly_log_rmssd: float | None = None
    nightly_rmssd_ms: float | None = None
    nightly_n = 0
    if sleep_entry is not None and sleep_entry.get("sleep_onset_utc_ms") is not None:
        log_val, n_val, ms_val = nightly_log_rmssd_from_bursts(
            all_contributor_bursts,
            float(sleep_entry["sleep_onset_utc_ms"]),
            float(sleep_entry.get("sleep_wake_utc_ms") or sleep_entry["sleep_onset_utc_ms"]),
        )
        nightly_log_rmssd, nightly_n, nightly_rmssd_ms = log_val, n_val, ms_val

    sleep_validity = (
        str(sleep_entry.get("sleep_validity") or "none") if sleep_entry else "none"
    )
    activity_min_value = (
        body_activity_total if body_activity_total is not None else active_total
    )
    cadence_value = (
        round(float(statistics.median(body_cadence_values)), 4)
        if body_cadence_values
        else None
    )
    burst_tiers = [_burst_tier(b) for b in all_day_bursts]
    if (
        (coverage is not None and coverage < 70.0)
        or sleep_validity in ("partial", "invalid")
        or (all_day_bursts and not any(t == "pass" for t in burst_tiers))
    ):
        quality_tier = "low"
    elif (
        steps_total is not None
        or active_total is not None
        or all_day_bursts
        or (sleep_entry is not None and sleep_entry.get("sleep_tst_min") is not None)
    ):
        quality_tier = "pass"
    else:
        quality_tier = "none"

    for agg_tag in body_tags.values():
        agg_tag["timestamps_utc_ms"].sort()
    body_dark_windows.sort(
        key=lambda window: (
            float(window.get("start_utc_ms") or 0.0),
            float(window.get("end_utc_ms") or 0.0),
        )
    )
    body_pressure_median = (
        round(float(statistics.median(body_pressure_medians)), 2)
        if body_pressure_medians
        else None
    )
    body_solo_hr_median = weighted_median(body_solo_hr_medians)
    if body_solo_hr_median is not None:
        body_solo_hr_median = round(float(body_solo_hr_median), 2)
    body_ppg_pah_mae: float | None = None
    if body_ppg_pah_weighted:
        weight_total = sum(weight for _, weight in body_ppg_pah_weighted)
        if weight_total > 0:
            body_ppg_pah_mae = round(
                sum(value * weight for value, weight in body_ppg_pah_weighted)
                / weight_total,
                2,
            )
    body_solo_hr_min = (
        round(min(body_solo_hr_min_values), 2)
        if body_solo_hr_min_values
        else None
    )
    body_solo_hr_max = (
        round(max(body_solo_hr_max_values), 2)
        if body_solo_hr_max_values
        else None
    )

    body_extras: dict[str, Any] = {
        "algorithm_version": BODY_ALGORITHM_VERSION,
        "sleep_reason": (sleep_entry or {}).get("sleep_reason"),
        "sleep_wear_fraction": (sleep_entry or {}).get("sleep_wear_fraction"),
        "sleep_acc_coverage": (sleep_entry or {}).get("sleep_acc_coverage"),
        "light_confirmed_sleep": (sleep_entry or {}).get(
            "light_confirmed_sleep"
        ),
        "lights_out_utc_ms": (sleep_entry or {}).get("lights_out_utc_ms"),
        "lights_on_utc_ms": (sleep_entry or {}).get("lights_on_utc_ms"),
        "tags": body_tags,
        "daylight_min": (
            round(body_daylight_total, 4)
            if body_daylight_total is not None
            else None
        ),
        "dark_windows": (
            body_dark_windows if body_dark_windows_seen else None
        ),
        "floors_est": body_floors_total,
        "elevation_gain_m": (
            round(body_elevation_gain_total, 2)
            if body_elevation_gain_total is not None
            else None
        ),
        "elevation_loss_m": (
            round(body_elevation_loss_total, 2)
            if body_elevation_loss_total is not None
            else None
        ),
        "pressure_hpa_median": body_pressure_median,
        "solo_hr_bpm_median": body_solo_hr_median,
        "solo_hr_sample_count": body_solo_hr_count,
        "solo_hr_bpm_min": body_solo_hr_min,
        "solo_hr_bpm_max": body_solo_hr_max,
        "ppg_vs_pah_hr_mae_bpm": body_ppg_pah_mae,
        "moderate_min": (
            round(body_moderate_total, 4) if body_moderate_total is not None else None
        ),
        "vigorous_min": (
            round(body_vigorous_total, 4) if body_vigorous_total is not None else None
        ),
        "mvpa_bout_min": (
            round(body_mvpa_bout_total, 4) if body_mvpa_bout_total is not None else None
        ),
        "sedentary_bout_min": (
            round(body_sedentary_bout_total, 4)
            if body_sedentary_bout_total is not None
            else None
        ),
        "sedentary_longest_bout_min": (
            body_sedentary_longest if sedentary_longest_seen else None
        ),
        "cadence_steps_min": cadence_value,
        "steps_reboot_resets": body_reboot_resets,
        "nightly_log_rmssd": nightly_log_rmssd,
        "nightly_rmssd_ms": nightly_rmssd_ms,
        "nightly_n": nightly_n,
        "quality_tier": quality_tier,
    }

    row: dict[str, Any] = {
        "user_id": user_id,
        "local_date": local_date,
        "tz_name": tz_name,
        "device_ids": device_ids,
        "session_count": len(contributors),
        "chunk_count": chunk_count,
        "chunk_fingerprint": fingerprint,
        "steps_delta": steps_total,
        "active_min": round(active_total, 4) if active_total is not None else None,
        "worn_min": round(worn_total, 4) if worn_total is not None else None,
        "hr_mean": round(hr_weighted_sum / hr_weight, 2) if hr_weight > 0 else None,
        "hr_median": (
            round(statistics.median(hr_median_values), 2) if hr_median_values else None
        ),
        "hw_hr_n": hw_hr_n,
        "ppg_burst_n": len(all_day_bursts),
        "ppg_valid_sec": round(valid_sec, 3) if all_day_bursts else None,
        "hrv_rmssd_ms": rmssd,
        "hrv_sdnn_ms": sdnn,
        "ppg_sqi_mean": round(sum(sqi_vals) / len(sqi_vals), 4) if sqi_vals else None,
        "ppg_sqi_min": round(min(sqi_vals), 4) if sqi_vals else None,
        "motion_rms_pooled": (
            round(math.sqrt(motion_num / motion_den), 4) if motion_den else None
        ),
        "gps_distance_m": round(gps_total, 2) if gps_total is not None else None,
        "coverage_pct": round(coverage, 2) if coverage is not None else None,
        "sleep_tst_min": (sleep_entry or {}).get("sleep_tst_min"),
        "sleep_spt_min": (sleep_entry or {}).get("sleep_spt_min"),
        "sleep_efficiency": (sleep_entry or {}).get("sleep_efficiency"),
        "waso_min": (sleep_entry or {}).get("waso_min"),
        "awakenings": (sleep_entry or {}).get("awakenings"),
        "sleep_onset_local": (sleep_entry or {}).get("sleep_onset_local"),
        "sleep_wake_local": (sleep_entry or {}).get("sleep_wake_local"),
        "sleep_midpoint_local": (sleep_entry or {}).get("sleep_midpoint_local"),
        "sleep_validity": sleep_validity,
        "activity_min": (
            round(activity_min_value, 4) if activity_min_value is not None else None
        ),
        "sedentary_min": (
            round(body_sedentary_total, 4) if body_sedentary_total is not None else None
        ),
        "light_min": (
            round(body_light_total, 4) if body_light_total is not None else None
        ),
        "resting_hr_bpm": resting_hr_bpm,
        "resting_hr_n": resting_hr_n,
        "quality_tier": quality_tier,
        "algorithm_version": BODY_ALGORITHM_VERSION,
        "body": body_extras,
        "pipeline_ver": ROLLUP_PIPELINE_VER,
        "computed_at": _utc_iso(),
    }
    daily_repo.upsert(row)
    return row


def recompute_daily_for_session(
    db: sqlite3.Connection,
    session: WearableSession,
    summary: dict[str, Any] | None,
    bursts: list[dict[str, Any]],
    *,
    also_dates: set[str] | None = None,
) -> list[str]:
    """Recompute every local date this session touches (plus ``also_dates``)."""
    tz_name = tz_name_for_offset(session.tz_offset_min)
    dates = contributing_dates(session, summary, bursts) | (also_dates or set())
    done: list[str] = []
    for local_date in sorted(dates):
        if recompute_daily(
            db, user_id=session.user_id, local_date=local_date, tz_name=tz_name
        ) is not None:
            done.append(local_date)
    return done


def recompute_dirty_days(db: sqlite3.Connection) -> dict[str, Any]:
    """Recompute days whose inputs changed since the daily row was computed.

    A day is dirty when it has no daily row, or a contributing summary/burst
    ``computed_at`` is newer than the daily ``computed_at``. Returns counts.
    """
    daily_repo = WearableDailyRollupRepo(db)
    burst_repo = WearableBurstRollupRepo(db)
    analytics = WearableAnalyticsRepo(db)
    # Every user with sessions.
    user_rows = fetch_all(
        db, "SELECT DISTINCT user_id FROM wearable_sessions ORDER BY user_id", ()
    )
    recomputed = 0
    checked = 0
    for urow in user_rows:
        user_id = str(urow["user_id"])
        by_key: dict[tuple[str, str], str] = {}  # (date, tz) -> newest input ts
        for session in _all_sessions(db, user_id):
            summary = analytics.get(session.id, user_id)
            bursts = burst_repo.list_for_session(session.id, user_id)
            newest = str((summary or {}).get("computed_at") or "")
            for b in bursts:
                newest = max(newest, str(b.get("computed_at") or ""))
            tz_name = tz_name_for_offset(session.tz_offset_min)
            for d in contributing_dates(session, summary, bursts):
                key = (d, tz_name)
                by_key[key] = max(by_key.get(key, ""), newest)
        for (local_date, tz_name), newest in sorted(by_key.items()):
            checked += 1
            existing = daily_repo.get(user_id, local_date, tz_name)
            if existing is not None and str(existing.get("computed_at") or "") >= newest:
                continue
            if recompute_daily(
                db, user_id=user_id, local_date=local_date, tz_name=tz_name
            ) is not None:
                recomputed += 1
    return {"days_checked": checked, "days_recomputed": recomputed}


# ---------------------------------------------------------------------------
# Persist one analysis (summary + bursts + affected daily rows)
# ---------------------------------------------------------------------------


def analyze_and_persist(
    db: sqlite3.Connection,
    store: WearablesStore,
    *,
    session_id: str,
    user_id: str,
) -> dict[str, Any] | None:
    """Compute one session, persist analytics + bursts, recompute its days."""
    session = WearableSessionRepo(db).get(session_id, user_id)
    if session is None:
        return None
    result = compute_session_analysis_with_rollups(
        db, store, session_id=session_id, user_id=user_id
    )
    if result is None:
        return None
    summary, bursts = result
    old_summary_snapshot = WearableAnalyticsRepo(db).get(session_id, user_id)
    written = WearableAnalyticsRepo(db).upsert(user_id=user_id, analysis=summary)
    if not written:
        # A newer chunk_count snapshot already won; don't overwrite its bursts.
        return WearableAnalyticsRepo(db).get(session_id, user_id) or summary

    burst_repo = WearableBurstRollupRepo(db)
    old_bursts = burst_repo.list_for_session(session_id, user_id)
    old_dates = {
        local_date_for_session(session, float(b["start_utc_ms"])) for b in old_bursts
    }
    # Also recompute dates only the previous summary touched (incl. Task 6
    # sleep wake dates in body_by_date, which may have no bursts/activity).
    old_dates |= contributing_dates(session, old_summary_snapshot, old_bursts)
    burst_repo.replace_for_session(
        session_id, bursts, user_id=user_id, device_id=session.device_id
    )
    recompute_daily_for_session(db, session, summary, bursts, also_dates=old_dates)
    return summary


# ---------------------------------------------------------------------------
# Single-flight async analysis
# ---------------------------------------------------------------------------

_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}


def session_lock(session_id: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(session_id)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[session_id] = lock
        return lock


def _pending_is_fresh(pending_at: str | None) -> bool:
    if not pending_at:
        return False
    try:
        age = (datetime.now(UTC) - _parse_iso_dt(pending_at)).total_seconds()
    except (ValueError, OverflowError, TypeError):
        # A corrupt timestamp can never prove freshness; treat the marker as
        # stale so a crashed/foreign worker's marker is reclaimable.
        return False
    return age < PENDING_STALE_SEC


def is_analysis_pending(
    db: sqlite3.Connection, *, session_id: str, user_id: str
) -> bool:
    if session_lock(session_id).locked():
        # The session may not exist under this user; the lock check is only a
        # fast path and callers verify ownership separately.
        return WearableSessionRepo(db).get(session_id, user_id) is not None
    pending_at = WearableSessionRepo(db).get_analysis_pending_at(session_id, user_id)
    return _pending_is_fresh(pending_at)


def run_background_analysis(
    db: sqlite3.Connection,
    store: WearablesStore,
    *,
    session_id: str,
    user_id: str,
) -> bool:
    """Run the compute iff this call wins the single-flight lock.

    Safe to schedule multiple times (e.g. two queued BackgroundTasks): only
    the winner computes, the rest return ``False`` immediately. The DB
    pending marker is set for the duration and cleared afterwards; a fresh
    foreign marker (another process) also coalesces unless it is stale.
    Returns True when this call did the compute.
    """
    lock = session_lock(session_id)
    if not lock.acquire(blocking=False):
        return False
    session = WearableSessionRepo(db).get(session_id, user_id)
    pending_at = (
        WearableSessionRepo(db).get_analysis_pending_at(session_id, user_id)
        if session is not None
        else None
    )
    if session is None or _pending_is_fresh(pending_at):
        lock.release()
        return False
    try:
        WearableSessionRepo(db).set_analysis_pending(
            session_id, user_id, True, at=_utc_iso()
        )
    except Exception:
        lock.release()
        raise
    try:
        analyze_and_persist(db, store, session_id=session_id, user_id=user_id)
    except Exception:
        logger.exception("wearables: background analysis failed for %s", session_id)
    finally:
        try:
            WearableSessionRepo(db).set_analysis_pending(session_id, user_id, False)
        except Exception:
            logger.exception("wearables: clearing pending marker failed")
        lock.release()
    return True


def _db_file_path(db: sqlite3.Connection) -> str | None:
    try:
        rows = fetch_all(db, "PRAGMA database_list", ())
    except sqlite3.Error:
        return None
    for row in rows:
        # PRAGMA database_list columns: seq, name, file
        if row[1] == "main" and row[2]:
            return str(row[2])
    return None


def trigger_background_analysis(
    db: sqlite3.Connection,
    store: WearablesStore,
    *,
    session_id: str,
    user_id: str,
) -> bool:
    """Spawn a daemon thread for the compute unless one is already running.

    The HTTP layer prefers ``BackgroundTasks`` + :func:`run_background_analysis`
    (response first, then threadpool). This thread variant is for non-request
    callers; on a file-backed DB the thread opens its own connection so it
    can safely outlive the request that spawned it.
    """
    if is_analysis_pending(db, session_id=session_id, user_id=user_id):
        return False
    file_path = _db_file_path(db)

    def _run() -> None:
        if file_path:
            from app.db.connection import connect_db

            conn = connect_db(file_path)
            try:
                run_background_analysis(
                    conn, store, session_id=session_id, user_id=user_id
                )
            finally:
                conn.close()
        else:
            run_background_analysis(
                db, store, session_id=session_id, user_id=user_id
            )

    threading.Thread(
        target=_run, name=f"wearables-analyze-{session_id}", daemon=True
    ).start()
    return True


def run_analysis_sync(
    db: sqlite3.Connection,
    store: WearablesStore,
    *,
    session_id: str,
    user_id: str,
) -> dict[str, Any] | None:
    """Compute inline under the single-flight lock (first-view / complete)."""
    lock = session_lock(session_id)
    with lock:
        try:
            WearableSessionRepo(db).set_analysis_pending(
                session_id, user_id, True, at=_utc_iso()
            )
        except Exception:
            logger.exception("wearables: setting pending marker failed")
        try:
            return analyze_and_persist(
                db, store, session_id=session_id, user_id=user_id
            )
        finally:
            try:
                WearableSessionRepo(db).set_analysis_pending(
                    session_id, user_id, False
                )
            except Exception:
                logger.exception("wearables: clearing pending marker failed")


# ---------------------------------------------------------------------------
# Multi-session series scan
# ---------------------------------------------------------------------------


class _BucketPicker:
    """PPG accumulator picker that averages into fixed UTC buckets."""

    def __init__(self, anchor_utc_ms: int, bucket_ms: int) -> None:
        self.anchor_utc_ms = anchor_utc_ms
        self.bucket_ms = bucket_ms
        self.buckets: dict[int, tuple[float, int]] = {}

    def feed(self, t_s: float, val: float) -> None:
        utc_ms = self.anchor_utc_ms + round(t_s * 1000)
        bucket = (utc_ms // self.bucket_ms) * self.bucket_ms
        total, n = self.buckets.get(bucket, (0.0, 0))
        self.buckets[bucket] = (total + val, n + 1)


def query_series(
    db: sqlite3.Connection,
    store: WearablesStore,
    *,
    user_id: str,
    stream: str,
    from_dt: datetime,
    to_dt: datetime,
    bucket_s: int | None = None,
    max_points: int = 2000,
) -> dict[str, Any]:
    """Bucketed series over ``[from_dt, to_dt]`` across the user's sessions.

    Cost (documented): this re-scans chunk files streaming, one chunk at a
    time, for every session overlapping the range — O(samples in overlapping
    sessions), bounded memory. Stored per-session series are capped at a few
    hundred points and single-session, so they cannot serve multi-day ranges.
    ``ppg_filtered`` re-runs the burst filter over in-range samples only:
    bursts cut at the range edges are filtered as truncated bursts.
    The bucket widens (like telemetry ``resolve_bucket``) so the point count
    never exceeds ``max_points``.
    """
    if stream not in {"hr_bpm", "ppg_filtered", "acc_mag"}:
        raise ValueError(f"unsupported stream: {stream!r}")
    if to_dt <= from_dt:
        raise ValueError("to must be after from")
    window_s = (to_dt - from_dt).total_seconds()
    requested = int(bucket_s) if bucket_s else 1
    needed = math.ceil(window_s / max(1, max_points)) if window_s > 0 else 1
    effective_bucket_s = max(requested, needed, 1)
    bucket_ms = effective_bucket_s * 1000
    from_ms = int(from_dt.timestamp() * 1000)
    to_ms = int(to_dt.timestamp() * 1000)

    buckets: dict[int, tuple[float, int]] = {}

    def _add(utc_ms: int, val: float) -> None:
        if utc_ms < from_ms or utc_ms >= to_ms:
            return
        b = (utc_ms // bucket_ms) * bucket_ms
        total, n = buckets.get(b, (0.0, 0))
        buckets[b] = (total + val, n + 1)

    from_iso = from_dt.astimezone(UTC).isoformat(timespec="seconds")
    to_iso = to_dt.astimezone(UTC).isoformat(timespec="seconds")
    sessions = _all_sessions(db, user_id)
    for session in sessions:
        if session.started_at > to_iso:
            continue
        if session.ended_at is not None and session.ended_at < from_iso:
            continue
        chunks = WearableChunkRepo(db).list(session.id, user_id)
        if stream == "ppg_filtered":
            picker = _BucketPicker(int(session.anchor_utc_ms), bucket_ms)
            acc = _PpgBurstAccumulator(picker, emit_filtered=True)
            for chunk in chunks:
                if chunk.stream != "ppg_raw":
                    continue
                status, buffer, _c = _read_chunk(store.root_dir, chunk)
                if status != "used" or not buffer:
                    continue
                for t_ns, x_val in buffer:
                    vec = x_val or []
                    if vec:
                        acc.feed(
                            (int(t_ns) - int(session.anchor_elapsed_ns)) / 1e9,
                            float(vec[0]),
                        )
            acc.finalize()
            for b, (total, n) in picker.buckets.items():
                if from_ms <= b < to_ms and n:
                    prev_total, prev_n = buckets.get(b, (0.0, 0))
                    buckets[b] = (prev_total + total, prev_n + n)
            continue
        wanted = "heart_rate_bpm" if stream == "hr_bpm" else "accelerometer"
        for chunk in chunks:
            if chunk.stream != wanted:
                continue
            status, buffer, _c = _read_chunk(store.root_dir, chunk)
            if status != "used" or not buffer:
                continue
            for t_ns, x_val in buffer:
                vec = x_val or []
                utc_ms = int(session.anchor_utc_ms) + (
                    (int(t_ns) - int(session.anchor_elapsed_ns)) // 1_000_000
                )
                if stream == "hr_bpm":
                    if vec and float(vec[0]) > 0:
                        _add(utc_ms, float(vec[0]))
                elif len(vec) >= 3:
                    _add(
                        utc_ms,
                        math.sqrt(vec[0] ** 2 + vec[1] ** 2 + vec[2] ** 2),
                    )

    points = [
        {
            "t": b // 1000,
            "t_ms": b,
            "value": round(total / n, 4),
        }
        for b, (total, n) in sorted(buckets.items())
        if n
    ][:max_points]
    return {
        "stream": stream,
        "from": from_dt.astimezone(UTC).isoformat(timespec="seconds"),
        "to": to_dt.astimezone(UTC).isoformat(timespec="seconds"),
        "bucket_s": effective_bucket_s,
        "bucket": effective_bucket_s,
        "max_points": max_points,
        "points": points,
        "series": points,
    }
