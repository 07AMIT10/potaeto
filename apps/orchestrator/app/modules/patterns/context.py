"""Cheap, read-only awareness snapshot for the agent prompt and chat tool.

The builder reads the latest rollup/episode rows, never raw telemetry scans on
the request path. Both sensor stores are optional: a missing, empty, or
partially built store degrades to an empty block so a chat turn can never fail
because telemetry is unavailable.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.modules.patterns.repo import Episode, EpisodeRepo, Pattern, PatternRepo
from app.modules.patterns.common import zone_or_utc
from app.modules.patterns.service import pattern_summary
from app.modules.telemetry import (
    connect_host_readonly,
    connect_telemetry_readonly,
)

logger = logging.getLogger(__name__)

MINUTE_MS = 60_000
DEFAULT_WINDOW_HOURS = 24

#: Room light is the APDS clear channel, not lux: only a near-zero reading is
#: safely called "off". Sound is the firmware level index.
LIGHT_OFF_MAX = 5.0
LIGHT_ON_MIN = 20.0
SOUND_QUIET_MAX = 3.0
SOUND_LOUD_MIN = 10.0

_KIND_LABELS = {
    "light_step": "light step",
    "sound_episode": "sound episode",
    "comfort_step": "comfort change",
    "pressure_change": "pressure change",
    "load_window": "load window",
    "thermal_peak": "thermal peak",
    "wifi_drop": "wifi drop",
}


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).isoformat()


def _zone(name: str | None) -> ZoneInfo:
    return zone_or_utc(name)


def _open_store(path: str | Path | None, connect) -> sqlite3.Connection | None:
    """Open a read-only sidecar, or ``None`` when it is missing/unreadable."""
    if path is None:
        return None
    resolved = Path(path).expanduser()
    if not resolved.exists():
        return None
    try:
        return connect(resolved)
    except (OSError, sqlite3.Error):
        logger.debug("awareness: cannot open store %s", resolved, exc_info=True)
        return None


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (table,),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _age_min(now_ms: int, at_ms: int) -> float:
    return round(max(0.0, (now_ms - int(at_ms)) / MINUTE_MS), 1)


def _room_state(
    conn: sqlite3.Connection | None, *, now_ms: int
) -> dict[str, Any] | None:
    """Latest minute bucket plus the gap to the bucket before it."""
    if conn is None or not _has_table(conn, "telemetry_1m"):
        return None
    try:
        rows = conn.execute(
            "SELECT * FROM telemetry_1m ORDER BY bucket_ms DESC LIMIT 2"
        ).fetchall()
    except sqlite3.Error:
        logger.debug("awareness: room read failed", exc_info=True)
        return None
    if not rows:
        return None
    latest = rows[0]
    previous_gap = None
    if len(rows) > 1:
        previous_gap = round(
            (int(latest["bucket_ms"]) - int(rows[1]["bucket_ms"])) / MINUTE_MS, 1
        )
    return {
        "temp_c": latest["temp_avg"],
        "hum_pct": latest["hum_avg"],
        "press_hpa": latest["press_avg"],
        "light": latest["light_avg"],
        "sound": latest["sound_avg"],
        "state": latest["state_last"],
        "bucket_ms": int(latest["bucket_ms"]),
        "age_min": _age_min(now_ms, latest["bucket_ms"]),
        "previous_gap_min": previous_gap,
    }


def _host_state(
    conn: sqlite3.Connection | None, *, now_ms: int
) -> dict[str, Any] | None:
    if conn is None or not _has_table(conn, "host_samples"):
        return None
    try:
        row = conn.execute(
            "SELECT * FROM host_samples ORDER BY ts_ms DESC LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        logger.debug("awareness: host read failed", exc_info=True)
        return None
    if row is None:
        return None
    return {
        "ts_ms": int(row["ts_ms"]),
        "age_min": _age_min(now_ms, row["ts_ms"]),
        "cpu_pct": row["cpu_pct"],
        "load1": row["load1"],
        "mem_used_pct": row["mem_used_pct"],
        "mem_avail_mb": row["mem_avail_mb"],
        "cpu_temp_c": row["cpu_temp_c"],
        "disk_used_pct": row["disk_used_pct"],
        "wifi_rssi_dbm": row["wifi_rssi_dbm"],
        "battery_pct": row["battery_pct"],
        "ac_online": row["ac_online"],
        "lid_open": row["lid_open"],
        "session_locked": row["session_locked"],
    }


def _coverage(
    conn: sqlite3.Connection | None,
    *,
    table: str,
    column: str,
    since_ms: int,
    expected_minutes: int,
    distinct_minutes: bool,
) -> dict[str, Any]:
    expected = max(0, int(expected_minutes))
    if conn is None or not _has_table(conn, table):
        return {"coverage": 0.0, "gaps": expected, "present_minutes": 0}
    try:
        expression = (
            f"COUNT(DISTINCT {column} / {MINUTE_MS})"
            if distinct_minutes
            else "COUNT(*)"
        )
        present = int(
            conn.execute(
                f"SELECT {expression} FROM {table} WHERE {column} >= ?",
                (int(since_ms),),
            ).fetchone()[0]
            or 0
        )
    except sqlite3.Error:
        logger.debug("awareness: coverage read failed for %s", table, exc_info=True)
        return {"coverage": 0.0, "gaps": expected, "present_minutes": 0}
    return {
        "coverage": round(min(1.0, present / expected), 3) if expected else 0.0,
        "gaps": max(0, expected - present),
        "present_minutes": present,
    }


def _episode_dict(episode: Episode) -> dict[str, Any]:
    return {
        "id": episode.id,
        "pattern_id": episode.pattern_id,
        "scope": episode.scope,
        "kind": episode.kind,
        "start_ms": episode.start_ms,
        "end_ms": episode.end_ms,
        "score": episode.score,
        "quality": episode.quality,
        "signals": episode.signals_json or {},
        "evidence": episode.evidence_json or {},
        "status": episode.status,
        "notified_at": episode.notified_at,
        "ended": bool(episode.ended),
        "truncated": bool(episode.truncated),
    }


def _pattern_dict(pattern: Pattern) -> dict[str, Any]:
    return {
        "id": pattern.id,
        "name": pattern.name,
        "scope": pattern.scope,
        "kind": pattern.kind,
        "status": pattern.status,
        "confidence": pattern.confidence,
        "occurrence_count": pattern.occurrence_count,
        "first_seen_ms": pattern.first_seen_ms,
        "last_seen_ms": pattern.last_seen_ms,
        "next_expected_ms": pattern.next_expected_ms,
        "summary": pattern_summary(pattern),
        "signature": pattern.signature_json or {},
        "schedule": pattern.schedule_json or {},
        "created_by": pattern.created_by,
        "notes": pattern.notes,
        "updated_at": pattern.updated_at,
    }


def _active_alerts() -> list[dict[str, Any]]:
    try:
        from app.modules.hardware import get_alert_manager

        return [
            alert.model_dump(mode="json")
            for alert in get_alert_manager().get_active_alerts()
        ]
    except Exception:
        logger.debug("awareness: alerts unavailable", exc_info=True)
        return []


def build_awareness_context(
    db: sqlite3.Connection,
    *,
    telemetry_db_path: str | Path | None,
    host_db_path: str | Path | None,
    window_hours: int = DEFAULT_WINDOW_HOURS,
    timezone: str = "UTC",
) -> dict[str, Any]:
    """Return the compact room/host/episode/pattern snapshot.

    Read-only and exception-free: every sidecar read degrades to ``None`` or an
    empty list. ``window_hours`` is clamped to a sane 1..720 hours.
    """
    hours = max(1, min(24 * 30, int(window_hours or DEFAULT_WINDOW_HOURS)))
    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)
    since_ms = now_ms - hours * 3_600_000
    expected_minutes = hours * 60

    room: dict[str, Any] | None = None
    host: dict[str, Any] | None = None
    room_quality = _coverage(
        None,
        table="telemetry_1m",
        column="bucket_ms",
        since_ms=since_ms,
        expected_minutes=expected_minutes,
        distinct_minutes=False,
    )
    host_quality = _coverage(
        None,
        table="host_samples",
        column="ts_ms",
        since_ms=since_ms,
        expected_minutes=expected_minutes,
        distinct_minutes=True,
    )

    telemetry = _open_store(telemetry_db_path, connect_telemetry_readonly)
    try:
        if telemetry is not None:
            room = _room_state(telemetry, now_ms=now_ms)
            room_quality = _coverage(
                telemetry,
                table="telemetry_1m",
                column="bucket_ms",
                since_ms=since_ms,
                expected_minutes=expected_minutes,
                distinct_minutes=False,
            )
    finally:
        if telemetry is not None:
            telemetry.close()

    host_conn = _open_store(host_db_path, connect_host_readonly)
    try:
        if host_conn is not None:
            host = _host_state(host_conn, now_ms=now_ms)
            host_quality = _coverage(
                host_conn,
                table="host_samples",
                column="ts_ms",
                since_ms=since_ms,
                expected_minutes=expected_minutes,
                distinct_minutes=True,
            )
    finally:
        if host_conn is not None:
            host_conn.close()

    episodes: list[dict[str, Any]] = []
    patterns: list[dict[str, Any]] = []
    try:
        episodes = [
            _episode_dict(episode)
            for episode in EpisodeRepo(db).list_recent(
                limit=100, since_ms=since_ms
            )
        ]
        patterns = [
            _pattern_dict(pattern)
            for pattern in PatternRepo(db).list(status="named")
        ]
    except (sqlite3.Error, ValueError):
        logger.debug("awareness: catalogue read failed", exc_info=True)

    return {
        "room": room,
        "host": host,
        "episodes": episodes,
        "patterns": patterns,
        "alerts": _active_alerts(),
        "data_quality": {
            "window_hours": hours,
            "telemetry_available": telemetry_db_path is not None
            and Path(telemetry_db_path).expanduser().exists(),
            "host_available": host_db_path is not None
            and Path(host_db_path).expanduser().exists(),
            "room": room_quality,
            "host": host_quality,
        },
        "generated_at": _iso_utc(now),
        "timezone": timezone,
    }


# -- prompt summary --------------------------------------------------------


def _num(value: Any, spec: str) -> str | None:
    if value is None:
        return None
    try:
        return format(float(value), spec)
    except (TypeError, ValueError):
        return None


def _room_phrase(room: dict[str, Any] | None) -> str:
    if not room:
        return "Room: no recent data."
    parts: list[str] = []
    temp = _num(room.get("temp_c"), ".1f")
    if temp is not None:
        parts.append(f"{temp}\N{DEGREE SIGN}C")
    hum = _num(room.get("hum_pct"), ".0f")
    if hum is not None:
        parts.append(f"{hum}% RH")
    light = room.get("light")
    if isinstance(light, (int, float)):
        if light <= LIGHT_OFF_MAX:
            parts.append("light off")
        elif light >= LIGHT_ON_MIN:
            parts.append("light on")
    sound = room.get("sound")
    if isinstance(sound, (int, float)):
        if sound <= SOUND_QUIET_MAX:
            parts.append("sound quiet")
        elif sound >= SOUND_LOUD_MIN:
            parts.append("sound loud")
    age = room.get("age_min")
    if isinstance(age, (int, float)):
        parts.append(f"last reading {age:g} min ago")
    return "Room: " + (", ".join(parts) if parts else "no recent data.")


def _host_phrase(host: dict[str, Any] | None) -> str:
    if not host:
        return "Host: no recent data."
    parts: list[str] = []
    temp = _num(host.get("cpu_temp_c"), ".0f")
    if temp is not None:
        parts.append(f"{temp}\N{DEGREE SIGN}C CPU")
    mem = _num(host.get("mem_used_pct"), ".0f")
    if mem is not None:
        parts.append(f"{mem}% memory")
    disk = _num(host.get("disk_used_pct"), ".0f")
    if disk is not None:
        parts.append(f"disk {disk}%")
    if host.get("ac_online") is not None:
        parts.append("AC on" if host["ac_online"] else "on battery")
    if host.get("session_locked") is not None:
        parts.append("screen locked" if host["session_locked"] else "screen active")
    age = host.get("age_min")
    if isinstance(age, (int, float)):
        parts.append(f"last sample {age:g} min ago")
    return "Host: " + (", ".join(parts) if parts else "no recent data.")


def _episode_label(episode: dict[str, Any], patterns: list[dict[str, Any]]) -> str:
    pattern_id = episode.get("pattern_id")
    for pattern in patterns:
        if pattern.get("id") == pattern_id and pattern.get("name"):
            return str(pattern["name"])
    kind = str(episode.get("kind") or "episode")
    return _KIND_LABELS.get(kind, kind.replace("_", " "))


def _completed_episode_phrase(
    episode: dict[str, Any],
    patterns: list[dict[str, Any]],
    zone: ZoneInfo,
) -> str | None:
    try:
        start = datetime.fromtimestamp(episode["start_ms"] / 1000, tz=zone)
        end = datetime.fromtimestamp(episode["end_ms"] / 1000, tz=zone)
    except (KeyError, OSError, OverflowError, ValueError, TypeError):
        return None
    if start.date() == end.date():
        span = f"{start:%H:%M}-{end:%H:%M}"
    else:
        span = f"{start:%b %d %H:%M}-{end:%b %d %H:%M}"
    return f"last episode {span} ({_episode_label(episode, patterns)})"


def _open_episode_phrase(
    episode: dict[str, Any],
    patterns: list[dict[str, Any]],
    zone: ZoneInfo,
) -> str | None:
    """Describe a run without an observed return. Never claims an end time."""
    try:
        start = datetime.fromtimestamp(episode["start_ms"] / 1000, tz=zone)
    except (KeyError, OSError, OverflowError, ValueError, TypeError):
        return None
    label = _episode_label(episode, patterns)
    if start.date() == datetime.now(zone).date():
        stamp = f"{start:%H:%M}"
    else:
        stamp = f"{start:%b %d %H:%M}"
    if episode.get("truncated"):
        return f"{label} started at {stamp} (truncated, end unknown)"
    return f"{label} started at {stamp} and is still in progress"


def _last_episode_phrase(
    episodes: list[dict[str, Any]],
    patterns: list[dict[str, Any]],
    zone: ZoneInfo,
) -> str | None:
    """Summarise the latest completed episode and any newer open run.

    ``ended``/``truncated`` distinguish history from a run that is still
    happening; an open latest run is labelled "in progress" and never gets an
    end time, so the agent cannot mistake it for a finished occurrence.
    """
    if not episodes:
        return None
    latest = episodes[0]
    if latest.get("ended") is True and not latest.get("truncated"):
        return _completed_episode_phrase(latest, patterns, zone)

    open_phrase = _open_episode_phrase(latest, patterns, zone)
    completed = [
        episode
        for episode in episodes[1:]
        if episode.get("ended") is True and not episode.get("truncated")
    ]
    if completed:
        last_completed = max(completed, key=lambda item: item.get("start_ms", 0))
        completed_phrase = _completed_episode_phrase(last_completed, patterns, zone)
        if completed_phrase:
            if open_phrase:
                return f"{completed_phrase}; {open_phrase}"
            return completed_phrase
    return open_phrase


def _recency(last_seen_ms: Any, zone: ZoneInfo, now: datetime) -> str:
    try:
        seen = datetime.fromtimestamp(int(last_seen_ms) / 1000, tz=zone)
    except (TypeError, OSError, OverflowError, ValueError):
        return ""
    days = (now.astimezone(zone).date() - seen.astimezone(zone).date()).days
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    return f"{days} days ago"


def build_prompt_summary(context: dict[str, Any]) -> str:
    """Render the 2-3 line ``Current situation`` summary.

    A block with no data is omitted; the Room and Host lines are always present
    so the agent knows the difference between "nothing happened" and "no data".
    """
    zone = _zone(context.get("timezone"))
    now = datetime.now(UTC)
    room_line = _room_phrase(context.get("room"))
    host_line = _host_phrase(context.get("host"))
    last = _last_episode_phrase(
        context.get("episodes") or [], context.get("patterns") or [], zone
    )
    if last:
        room_line = f"{room_line} {last}."

    lines = [room_line, host_line]

    patterns = context.get("patterns") or []
    if patterns:
        rendered: list[str] = []
        for pattern in patterns[:5]:
            name = pattern.get("name")
            if not name:
                continue
            when = _recency(pattern.get("last_seen_ms"), zone, now)
            rendered.append(f"{name} ({when})" if when else str(name))
        if rendered:
            lines.append("Known patterns: " + ", ".join(rendered) + ".")
    return "\n".join(lines)


__all__ = ["build_awareness_context", "build_prompt_summary"]
