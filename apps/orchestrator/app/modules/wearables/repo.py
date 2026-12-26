"""SQLite repositories for wearable sessions, chunks, inventories, and commands."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.db.repositories.base import (
    dump_json,
    fetch_all,
    fetch_one,
    load_json,
    new_id,
    transaction,
)
from app.modules.wearables.config import (
    ALLOWED_CAPTURE_PROFILES,  # noqa: F401  (re-exported; canonical home is config.py)
    CONFIG_SPEC,
    LEGACY_SET_CONFIG_KEYS,
    MIN_APP_VERSION_CODE,
    ConfigValidationError,
    app_version_code_from_inventory,
    config_sha256,
    default_config,
    filter_config_for_version,
    parse_app_version_code,
    validate_effective_config,
    validate_legacy_set_config,
    validate_partial_config,
)

TERMINAL_SESSION_STATUSES = frozenset({"completed", "abandoned"})
ALLOWED_COMMAND_ACTIONS = frozenset(
    {"haptic_pattern", "show_prompt", "dismiss_prompt", "stop_session", "set_config"}
)
ALLOWED_HAPTIC_PATTERNS = frozenset(
    {"ack_short", "attention", "urgent", "confirm_prompt"}
)
# Mirrors the watch's set_config handler (Uploader.kt) and the clamps in
# Prefs.kt: only these keys are understood, ints are bounded, booleans are
# strict, and `profile` must be one of Collector.PROFILE_*. The bounds now
# live in the shared spec table (app.modules.wearables.config) so the legacy command
# and the desired-state config validate identically where keys overlap.
SET_CONFIG_INT_RANGES: dict[str, tuple[int, int]] = {
    key: (spec.minimum, spec.maximum)  # type: ignore[dict-item]
    for key, spec in CONFIG_SPEC.items()
    if key in LEGACY_SET_CONFIG_KEYS and spec.type == "int"
}
SET_CONFIG_BOOL_KEYS = frozenset(
    key
    for key, spec in CONFIG_SPEC.items()
    if key in LEGACY_SET_CONFIG_KEYS and spec.type == "bool"
)
SET_CONFIG_KEYS = LEGACY_SET_CONFIG_KEYS
MAX_LIST_LIMIT = 100
DEFAULT_COMMAND_TTL_SEC = 60
#: A `processing` transcript claim older than this is treated as abandoned
#: (worker crash/restart) and may be reclaimed by the next drain pass.
TRANSCRIPT_PROCESSING_STALE_SECONDS = 10 * 60
MAX_TRANSCRIPT_ERROR_CHARS = 300

#: Absolute POSIX/Windows/tilde filesystem paths in persisted error strings.
_ABS_PATH_RE = re.compile(
    r"(?:~|(?<![\w/.]))/(?!/)[^\s'\"`]+|[A-Za-z]:\\[^\s'\"`]+"
)


def sanitize_transcript_error(
    error: Any, *, max_chars: int = MAX_TRANSCRIPT_ERROR_CHARS
) -> str:
    """One-line, path-redacted, length-capped transcription error for storage."""
    text = str(error or "").strip()
    if not text:
        return "transcription failed"
    text = _ABS_PATH_RE.sub("<path>", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "transcription failed"
    cap = max(1, int(max_chars))
    if len(text) > cap:
        if cap <= 3:
            text = text[:cap]
        else:
            text = text[: cap - 3] + "..."
    return text


def _validate_set_config(params: dict[str, Any]) -> None:
    """Reject set_config payloads the watch would ignore or silently clamp.

    Delegates to the shared spec (``app.modules.wearables.config``): unknown keys,
    wrong types (bool is not an int), out-of-range ints, and unknown profiles
    raise ValueError so they map to HTTP 400 as before. ``sync_interval_min``
    additionally rejects 1..14 via the radio guardrail.
    """
    validate_legacy_set_config(params)


def _utc_iso(value: datetime | None = None) -> str:
    dt = datetime.now(UTC) if value is None else value.astimezone(UTC)
    return dt.isoformat(timespec="seconds")


def _parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class WearableConflictError(Exception):
    """Raised when an idempotent wearable call replays with conflicting data."""


class WearableNotFoundError(LookupError):
    """Raised when a wearable record is missing or belongs to another user."""


@dataclass(frozen=True)
class WearableSession:
    id: str
    user_id: str
    device_id: str
    device_pseudonym: str
    schema_version: int
    app_version: str
    firmware_fingerprint: str
    os_sdk: int | None
    profile: str
    status: str
    started_at: str
    ended_at: str | None
    tz_offset_min: int
    anchor_utc_ms: int
    anchor_elapsed_ns: int
    streams: list[Any]
    manifest: dict[str, Any]
    observed: dict[str, Any]
    battery_start: int | None
    battery_end: int | None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> WearableSession:
        streams = load_json(row["streams_json"])
        manifest = load_json(row["manifest_json"])
        observed = load_json(row["observed_json"])
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            device_id=row["device_id"],
            device_pseudonym=row["device_pseudonym"],
            schema_version=row["schema_version"],
            app_version=row["app_version"],
            firmware_fingerprint=row["firmware_fingerprint"],
            os_sdk=row["os_sdk"],
            profile=row["profile"],
            status=row["status"],
            started_at=row["started_at"],
            ended_at=row["ended_at"],
            tz_offset_min=row["tz_offset_min"],
            anchor_utc_ms=row["anchor_utc_ms"],
            anchor_elapsed_ns=row["anchor_elapsed_ns"],
            streams=streams if isinstance(streams, list) else [],
            manifest=manifest if isinstance(manifest, dict) else {},
            observed=observed if isinstance(observed, dict) else {},
            battery_start=row["battery_start"],
            battery_end=row["battery_end"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


@dataclass(frozen=True)
class WearableChunk:
    session_id: str
    chunk_id: str
    user_id: str
    stream: str
    sequence: int
    sample_count: int
    byte_size: int
    uncompressed_bytes: int
    sha256: str
    first_elapsed_ns: int | None
    last_elapsed_ns: int | None
    first_utc_ms: int | None
    last_utc_ms: int | None
    rel_path: str
    received_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> WearableChunk:
        return cls(
            session_id=row["session_id"],
            chunk_id=row["chunk_id"],
            user_id=row["user_id"],
            stream=row["stream"],
            sequence=row["sequence"],
            sample_count=row["sample_count"],
            byte_size=row["byte_size"],
            uncompressed_bytes=row["uncompressed_bytes"],
            sha256=row["sha256"],
            first_elapsed_ns=row["first_elapsed_ns"],
            last_elapsed_ns=row["last_elapsed_ns"],
            first_utc_ms=row["first_utc_ms"],
            last_utc_ms=row["last_utc_ms"],
            rel_path=row["rel_path"],
            received_at=row["received_at"],
        )


@dataclass(frozen=True)
class WearableCommand:
    id: str
    user_id: str
    device_id: str
    sequence: int
    action: str
    parameters: dict[str, Any]
    issued_at: str
    expires_at: str
    status: str
    result: dict[str, Any] | None
    acked_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> WearableCommand:
        params = load_json(row["parameters_json"])
        res = load_json(row["result_json"]) if row["result_json"] is not None else None
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            device_id=row["device_id"],
            sequence=row["sequence"],
            action=row["action"],
            parameters=params if isinstance(params, dict) else {},
            issued_at=row["issued_at"],
            expires_at=row["expires_at"],
            status=row["status"],
            result=res if isinstance(res, dict) else None,
            acked_at=row["acked_at"],
        )


class WearableSessionRepo:
    """User- and device-scoped repository for wearable capture sessions."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def get(self, session_id: str, user_id: str) -> WearableSession | None:
        row = fetch_one(
            self.conn,
            "SELECT * FROM wearable_sessions WHERE id = ? AND user_id = ?",
            (session_id, user_id),
        )
        return None if row is None else WearableSession.from_row(row)

    def list(
        self,
        user_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
        from_at: str | None = None,
        to_at: str | None = None,
        status: str | None = None,
    ) -> list[WearableSession]:
        capped = max(1, min(int(limit), MAX_LIST_LIMIT))
        where, params = self._list_filters(
            user_id, from_at=from_at, to_at=to_at, status=status
        )
        rows = fetch_all(
            self.conn,
            f"SELECT * FROM wearable_sessions WHERE {where} "
            "ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, capped, max(0, int(offset))),
        )
        return [WearableSession.from_row(row) for row in rows]

    def count(
        self,
        user_id: str,
        *,
        from_at: str | None = None,
        to_at: str | None = None,
        status: str | None = None,
    ) -> int:
        where, params = self._list_filters(
            user_id, from_at=from_at, to_at=to_at, status=status
        )
        row = fetch_one(
            self.conn,
            f"SELECT COUNT(*) AS n FROM wearable_sessions WHERE {where}",
            params,
        )
        return int(row["n"]) if row is not None else 0

    @staticmethod
    def _list_filters(
        user_id: str,
        *,
        from_at: str | None,
        to_at: str | None,
        status: str | None,
    ) -> tuple[str, tuple[Any, ...]]:
        clauses = ["user_id = ?"]
        params: list[Any] = [user_id]
        if from_at:
            clauses.append("started_at >= ?")
            params.append(from_at)
        if to_at:
            clauses.append("started_at <= ?")
            params.append(to_at)
        if status:
            clauses.append("status = ?")
            params.append(status)
        return " AND ".join(clauses), tuple(params)

    def set_analysis_pending(
        self, session_id: str, user_id: str, pending: bool, at: str | None = None
    ) -> None:
        """DB-side single-flight marker for async analysis (migration 0029).

        Stored in ``wearable_analysis_pending`` (one row per in-flight
        session); clearing deletes the row.
        """
        with transaction(self.conn):
            if pending:
                self.conn.execute(
                    "INSERT INTO wearable_analysis_pending (session_id, user_id, pending_at) "
                    "VALUES (?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET "
                    "pending_at = excluded.pending_at, user_id = excluded.user_id",
                    (session_id, user_id, at or _utc_iso()),
                )
            else:
                self.conn.execute(
                    "DELETE FROM wearable_analysis_pending "
                    "WHERE session_id = ? AND user_id = ?",
                    (session_id, user_id),
                )

    def get_analysis_pending_at(
        self, session_id: str, user_id: str
    ) -> str | None:
        """Pending-marker timestamp for a session, or None when idle."""
        row = fetch_one(
            self.conn,
            "SELECT pending_at FROM wearable_analysis_pending "
            "WHERE session_id = ? AND user_id = ?",
            (session_id, user_id),
        )
        return None if row is None else str(row["pending_at"])

    def create(
        self,
        *,
        session_id: str,
        user_id: str,
        device_id: str,
        device_pseudonym: str,
        schema_version: int,
        app_version: str,
        firmware_fingerprint: str,
        os_sdk: int | None,
        profile: str,
        started_at: str,
        tz_offset_min: int,
        anchor_utc_ms: int,
        anchor_elapsed_ns: int,
        streams: list[Any],
        manifest: dict[str, Any],
        battery_start: int | None = None,
    ) -> tuple[WearableSession, bool]:
        """Register a session idempotently. Returns ``(session, created)``."""
        streams_json = dump_json(streams)
        manifest_json = dump_json(manifest)
        now = _utc_iso()

        with transaction(self.conn):
            existing_row = self.conn.execute(
                "SELECT * FROM wearable_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if existing_row is not None:
                if existing_row["user_id"] != user_id:
                    raise WearableNotFoundError("wearable session not found")
                existing = WearableSession.from_row(existing_row)
                if not _session_immutable_matches(
                    existing,
                    device_id=device_id,
                    schema_version=schema_version,
                    started_at=started_at,
                    anchor_utc_ms=anchor_utc_ms,
                    anchor_elapsed_ns=anchor_elapsed_ns,
                ):
                    raise WearableConflictError(
                        "session already exists with conflicting metadata"
                    )
                # Streams/manifest are descriptive, not identity: burst patching
                # legitimately grows the stream list after first registration.
                # Refresh them on replay instead of conflicting.
                if (
                    dump_json(existing.streams) != streams_json
                    or dump_json(existing.manifest) != manifest_json
                ):
                    self.conn.execute(
                        "UPDATE wearable_sessions SET streams_json = ?, "
                        "manifest_json = ?, updated_at = ? WHERE id = ?",
                        (streams_json, manifest_json, now, session_id),
                    )
                    existing = WearableSession.from_row(
                        self.conn.execute(
                            "SELECT * FROM wearable_sessions WHERE id = ?",
                            (session_id,),
                        ).fetchone()
                    )
                return existing, False

            self.conn.execute(
                """
                INSERT INTO wearable_sessions (
                    id, user_id, device_id, device_pseudonym, schema_version,
                    app_version, firmware_fingerprint, os_sdk, profile, status,
                    started_at, ended_at, tz_offset_min, anchor_utc_ms,
                    anchor_elapsed_ns, streams_json, manifest_json,
                    observed_json, battery_start, battery_end,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'recording', ?, NULL, ?, ?, ?, ?, ?, '{}', ?, NULL, ?, ?)
                """,
                (
                    session_id,
                    user_id,
                    device_id,
                    device_pseudonym,
                    schema_version,
                    app_version,
                    firmware_fingerprint,
                    os_sdk,
                    profile,
                    started_at,
                    tz_offset_min,
                    anchor_utc_ms,
                    anchor_elapsed_ns,
                    streams_json,
                    manifest_json,
                    battery_start,
                    now,
                    now,
                ),
            )
            created_row = self.conn.execute(
                "SELECT * FROM wearable_sessions WHERE id = ? AND user_id = ?",
                (session_id, user_id),
            ).fetchone()
            assert created_row is not None
            return WearableSession.from_row(created_row), True

    def complete(
        self,
        *,
        session_id: str,
        user_id: str,
        ended_at: str,
        status: str,
        observed: dict[str, Any],
        battery_end: int | None = None,
    ) -> WearableSession:
        """Seal a session idempotently."""
        if status not in TERMINAL_SESSION_STATUSES:
            raise ValueError(f"invalid terminal status: {status}")
        now = _utc_iso()
        observed_json = dump_json(observed)

        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT * FROM wearable_sessions WHERE id = ? AND user_id = ?",
                (session_id, user_id),
            ).fetchone()
            if row is None:
                raise WearableNotFoundError("wearable session not found")
            existing = WearableSession.from_row(row)
            if existing.status in TERMINAL_SESSION_STATUSES:
                if existing.ended_at != ended_at or existing.status != status:
                    raise WearableConflictError(
                        "session already completed with different state"
                    )
                return existing

            self.conn.execute(
                """
                UPDATE wearable_sessions
                SET status = ?, ended_at = ?, observed_json = ?,
                    battery_end = COALESCE(?, battery_end), updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    status,
                    ended_at,
                    observed_json,
                    battery_end,
                    now,
                    session_id,
                    user_id,
                ),
            )
            updated = self.conn.execute(
                "SELECT * FROM wearable_sessions WHERE id = ? AND user_id = ?",
                (session_id, user_id),
            ).fetchone()
            assert updated is not None
            return WearableSession.from_row(updated)


def _session_immutable_matches(
    existing: WearableSession,
    *,
    device_id: str,
    schema_version: int,
    started_at: str,
    anchor_utc_ms: int,
    anchor_elapsed_ns: int,
) -> bool:
    # Identity only. Streams/manifest/pseudonym are refreshed on replay in
    # create(): the watch legitimately patches burst streams into the
    # manifest after registration, and re-pairing changes the pseudonym.
    return (
        existing.device_id == device_id
        and existing.schema_version == schema_version
        and existing.started_at == started_at
        and existing.anchor_utc_ms == anchor_utc_ms
        and existing.anchor_elapsed_ns == anchor_elapsed_ns
    )


class WearableChunkRepo:
    """Repository for idempotent chunk receipts."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def get(
        self, session_id: str, chunk_id: str, user_id: str
    ) -> WearableChunk | None:
        row = fetch_one(
            self.conn,
            "SELECT * FROM wearable_chunks WHERE session_id = ? AND chunk_id = ? AND user_id = ?",
            (session_id, chunk_id, user_id),
        )
        return None if row is None else WearableChunk.from_row(row)

    def get_by_stream_seq(
        self, session_id: str, stream: str, sequence: int, user_id: str
    ) -> WearableChunk | None:
        row = fetch_one(
            self.conn,
            "SELECT * FROM wearable_chunks WHERE session_id = ? AND stream = ? AND sequence = ? AND user_id = ?",
            (session_id, stream, sequence, user_id),
        )
        return None if row is None else WearableChunk.from_row(row)

    def list(self, session_id: str, user_id: str) -> list[WearableChunk]:
        rows = fetch_all(
            self.conn,
            "SELECT * FROM wearable_chunks WHERE session_id = ? AND user_id = ? "
            "ORDER BY stream, sequence, chunk_id",
            (session_id, user_id),
        )
        return [WearableChunk.from_row(row) for row in rows]

    def add(
        self,
        *,
        session_id: str,
        chunk_id: str,
        user_id: str,
        stream: str,
        sequence: int,
        sample_count: int,
        byte_size: int,
        uncompressed_bytes: int,
        sha256: str,
        first_elapsed_ns: int | None,
        last_elapsed_ns: int | None,
        first_utc_ms: int | None,
        last_utc_ms: int | None,
        rel_path: str,
    ) -> tuple[WearableChunk, bool]:
        """Record a chunk receipt. Returns ``(chunk, created)`` or raises conflict."""
        now = _utc_iso()
        with transaction(self.conn):
            sess = self.conn.execute(
                "SELECT user_id, status FROM wearable_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if sess is None or sess["user_id"] != user_id:
                raise WearableNotFoundError("wearable session not found")

            by_id = self.conn.execute(
                "SELECT * FROM wearable_chunks WHERE session_id = ? AND chunk_id = ?",
                (session_id, chunk_id),
            ).fetchone()
            if by_id is not None:
                if by_id["user_id"] != user_id:
                    raise WearableNotFoundError("wearable chunk not found")
                existing = WearableChunk.from_row(by_id)
                if (
                    existing.sha256 != sha256
                    or existing.stream != stream
                    or existing.sequence != sequence
                ):
                    raise WearableConflictError(
                        "chunk id already exists with different payload or stream metadata"
                    )
                return existing, False

            # Re-check inside the transaction: /complete may have sealed the
            # session after the endpoint's pre-flight status check.
            if sess["status"] in TERMINAL_SESSION_STATUSES:
                raise WearableConflictError(
                    "wearable session is sealed; late chunks are not accepted"
                )

            by_seq = self.conn.execute(
                "SELECT * FROM wearable_chunks WHERE session_id = ? AND stream = ? AND sequence = ?",
                (session_id, stream, sequence),
            ).fetchone()
            if by_seq is not None:
                raise WearableConflictError(
                    "stream sequence already acknowledged under another chunk id"
                )

            self.conn.execute(
                """
                INSERT INTO wearable_chunks (
                    session_id, chunk_id, user_id, stream, sequence,
                    sample_count, byte_size, uncompressed_bytes, sha256,
                    first_elapsed_ns, last_elapsed_ns, first_utc_ms,
                    last_utc_ms, rel_path, received_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    chunk_id,
                    user_id,
                    stream,
                    sequence,
                    sample_count,
                    byte_size,
                    uncompressed_bytes,
                    sha256,
                    first_elapsed_ns,
                    last_elapsed_ns,
                    first_utc_ms,
                    last_utc_ms,
                    rel_path,
                    now,
                ),
            )
            inserted = self.conn.execute(
                "SELECT * FROM wearable_chunks WHERE session_id = ? AND chunk_id = ?",
                (session_id, chunk_id),
            ).fetchone()
            assert inserted is not None
            return WearableChunk.from_row(inserted), True


class WearableInventoryRepo:
    """Stores the latest app-reported capability & sensor inventory per device."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def upsert(
        self, *, device_id: str, user_id: str, inventory: dict[str, Any]
    ) -> dict[str, Any]:
        now = _utc_iso()
        payload_json = dump_json(inventory)
        with transaction(self.conn):
            self.conn.execute(
                """
                INSERT INTO wearable_inventories (device_id, user_id, inventory_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    user_id = excluded.user_id,
                    inventory_json = excluded.inventory_json,
                    updated_at = excluded.updated_at
                WHERE wearable_inventories.user_id = excluded.user_id
                """,
                (device_id, user_id, payload_json, now),
            )
        return {"device_id": device_id, "updated_at": now, "inventory": inventory}

    def get(self, device_id: str, user_id: str) -> dict[str, Any] | None:
        row = fetch_one(
            self.conn,
            "SELECT * FROM wearable_inventories WHERE device_id = ? AND user_id = ?",
            (device_id, user_id),
        )
        if row is None:
            return None
        parsed = load_json(row["inventory_json"])
        return {
            "device_id": row["device_id"],
            "updated_at": row["updated_at"],
            "inventory": parsed if isinstance(parsed, dict) else {},
        }

    def list_for_user(self, user_id: str) -> list[dict[str, Any]]:
        rows = fetch_all(
            self.conn,
            "SELECT * FROM wearable_inventories WHERE user_id = ? ORDER BY updated_at DESC",
            (user_id,),
        )
        out = []
        for row in rows:
            parsed = load_json(row["inventory_json"])
            out.append(
                {
                    "device_id": row["device_id"],
                    "updated_at": row["updated_at"],
                    "inventory": parsed if isinstance(parsed, dict) else {},
                }
            )
        return out


class WearableCommandRepo:
    """Allow-listed downlink command queue for wearable feedback/control."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def enqueue(
        self,
        *,
        user_id: str,
        device_id: str,
        action: str,
        parameters: dict[str, Any] | None = None,
        ttl_sec: int = DEFAULT_COMMAND_TTL_SEC,
    ) -> WearableCommand:
        if action not in ALLOWED_COMMAND_ACTIONS:
            raise ValueError(f"unsupported wearable command action: {action}")
        params = dict(parameters or {})
        if action == "haptic_pattern":
            pattern = str(params.get("pattern_id", "")).strip()
            if pattern not in ALLOWED_HAPTIC_PATTERNS:
                raise ValueError(f"unsupported haptic pattern_id: {pattern!r}")
        elif action == "set_config":
            _validate_set_config(params)
        ttl = max(5, min(int(ttl_sec), 300))
        now_dt = datetime.now(UTC)
        issued_at = _utc_iso(now_dt)
        expires_at = _utc_iso(now_dt + timedelta(seconds=ttl))

        with transaction(self.conn):
            dev = self.conn.execute(
                "SELECT id, user_id, revoked_at FROM devices WHERE id = ?",
                (device_id,),
            ).fetchone()
            if dev is None or dev["user_id"] != user_id or dev["revoked_at"] is not None:
                raise WearableNotFoundError("target wearable device not found")

            seq_row = self.conn.execute(
                "SELECT COALESCE(MAX(sequence), 0) AS max_seq FROM wearable_commands WHERE device_id = ?",
                (device_id,),
            ).fetchone()
            next_seq = int(seq_row["max_seq"]) + 1
            cmd_id = new_id("wcmd")
            self.conn.execute(
                """
                INSERT INTO wearable_commands (
                    id, user_id, device_id, sequence, action, parameters_json,
                    issued_at, expires_at, status, result_json, acked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL)
                """,
                (
                    cmd_id,
                    user_id,
                    device_id,
                    next_seq,
                    action,
                    dump_json(params),
                    issued_at,
                    expires_at,
                ),
            )
            created = self.conn.execute(
                "SELECT * FROM wearable_commands WHERE id = ?",
                (cmd_id,),
            ).fetchone()
            assert created is not None
            return WearableCommand.from_row(created)

    def poll_pending(
        self,
        *,
        device_id: str,
        user_id: str,
        after_sequence: int = 0,
        limit: int = 20,
    ) -> list[WearableCommand]:
        now_dt = datetime.now(UTC)
        now_iso = _utc_iso(now_dt)
        capped = max(1, min(int(limit), 50))
        with transaction(self.conn):
            # Mark stale pending commands expired cleanly on poll.
            pending_rows = self.conn.execute(
                """
                SELECT * FROM wearable_commands
                WHERE device_id = ? AND user_id = ? AND status = 'pending'
                ORDER BY sequence ASC
                """,
                (device_id, user_id),
            ).fetchall()
            expired_ids: list[str] = []
            active: list[WearableCommand] = []
            for row in pending_rows:
                cmd = WearableCommand.from_row(row)
                if _parse_iso(cmd.expires_at) <= now_dt:
                    expired_ids.append(cmd.id)
                elif cmd.sequence > after_sequence and len(active) < capped:
                    active.append(cmd)
            if expired_ids:
                placeholders = ",".join("?" for _ in expired_ids)
                self.conn.execute(
                    f"UPDATE wearable_commands SET status = 'expired', acked_at = ? "
                    f"WHERE id IN ({placeholders}) AND status = 'pending'",
                    (now_iso, *expired_ids),
                )
        return active

    def ack(
        self,
        *,
        command_id: str,
        device_id: str,
        user_id: str,
        accepted: bool,
        result: dict[str, Any] | None = None,
    ) -> WearableCommand:
        target_status = "acked" if accepted else "rejected"
        now_iso = _utc_iso()
        with transaction(self.conn):
            row = self.conn.execute(
                "SELECT * FROM wearable_commands WHERE id = ? AND device_id = ? AND user_id = ?",
                (command_id, device_id, user_id),
            ).fetchone()
            if row is None:
                raise WearableNotFoundError("wearable command not found")
            existing = WearableCommand.from_row(row)
            if existing.status in ("acked", "rejected"):
                if existing.status != target_status:
                    raise WearableConflictError(
                        "command already finalized with different outcome"
                    )
                return existing
            if existing.status == "expired":
                raise WearableConflictError("command already expired")

            self.conn.execute(
                """
                UPDATE wearable_commands
                SET status = ?, result_json = ?, acked_at = ?
                WHERE id = ? AND device_id = ? AND user_id = ?
                """,
                (
                    target_status,
                    dump_json(result or {}),
                    now_iso,
                    command_id,
                    device_id,
                    user_id,
                ),
            )
            updated = self.conn.execute(
                "SELECT * FROM wearable_commands WHERE id = ?",
                (command_id,),
            ).fetchone()
            assert updated is not None
            return WearableCommand.from_row(updated)

    def expire_stale_pending(self, *, user_id: str | None = None) -> int:
        """Transition expired pending commands across all (or one user's) devices."""
        now_dt = datetime.now(UTC)
        now_iso = _utc_iso(now_dt)
        with transaction(self.conn):
            if user_id:
                rows = self.conn.execute(
                    "SELECT id, expires_at FROM wearable_commands "
                    "WHERE user_id = ? AND status = 'pending'",
                    (user_id,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT id, expires_at FROM wearable_commands "
                    "WHERE status = 'pending'",
                ).fetchall()
            expired_ids = [
                str(r["id"]) for r in rows if _parse_iso(str(r["expires_at"])) <= now_dt
            ]
            if expired_ids:
                placeholders = ",".join("?" for _ in expired_ids)
                self.conn.execute(
                    f"UPDATE wearable_commands SET status = 'expired', acked_at = ? "
                    f"WHERE id IN ({placeholders}) AND status = 'pending'",
                    (now_iso, *expired_ids),
                )
            return len(expired_ids)

    def list_history(
        self,
        *,
        user_id: str,
        device_id: str | None = None,
        limit: int = 30,
    ) -> list[WearableCommand]:
        # Expire overdue commands (including on abandoned/re-paired device IDs)
        # so history does not report them as pending indefinitely.
        self.expire_stale_pending(user_id=user_id)
        capped = max(1, min(int(limit), 100))
        if device_id:
            rows = fetch_all(
                self.conn,
                "SELECT * FROM wearable_commands WHERE user_id = ? AND device_id = ? "
                "ORDER BY issued_at DESC, sequence DESC LIMIT ?",
                (user_id, device_id, capped),
            )
        else:
            rows = fetch_all(
                self.conn,
                "SELECT * FROM wearable_commands WHERE user_id = ? "
                "ORDER BY issued_at DESC, sequence DESC LIMIT ?",
                (user_id, capped),
            )
        return [WearableCommand.from_row(row) for row in rows]


class WearableAnalyticsRepo:
    """Stores derived PPG/HR/IMU/GPS summary analytics per completed session."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def upsert(self, *, user_id: str, analysis: dict[str, Any]) -> bool:
        """Persist an analysis snapshot unless a newer one is already stored.

        ``chunk_count`` only grows within a session, so a snapshot computed
        from fewer chunks is stale by definition. Concurrent ``/analyze`` and
        ``/complete`` computations can finish out of order; comparing inside
        the write transaction keeps the older result from overwriting the
        newer one. Returns True when the row was written.
        """
        session_id = analysis["session_id"]
        incoming_count = int(analysis.get("chunk_count") or 0)
        with transaction(self.conn):
            existing_row = self.conn.execute(
                "SELECT summary_json FROM wearable_session_analytics WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if existing_row is not None:
                existing = load_json(existing_row["summary_json"])
                stored_count = (
                    int(existing.get("chunk_count") or 0)
                    if isinstance(existing, dict)
                    else 0
                )
                if stored_count > incoming_count:
                    return False
            self.conn.execute(
                """
                INSERT INTO wearable_session_analytics (
                    session_id, user_id, computed_at, hr_bpm_est, hrv_rmssd_ms,
                    hrv_sdnn_ms, ibi_count, ppg_sqi, motion_rms, gps_distance_m,
                    steps_delta, marker_count, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    computed_at = excluded.computed_at,
                    hr_bpm_est = excluded.hr_bpm_est,
                    hrv_rmssd_ms = excluded.hrv_rmssd_ms,
                    hrv_sdnn_ms = excluded.hrv_sdnn_ms,
                    ibi_count = excluded.ibi_count,
                    ppg_sqi = excluded.ppg_sqi,
                    motion_rms = excluded.motion_rms,
                    gps_distance_m = excluded.gps_distance_m,
                    steps_delta = excluded.steps_delta,
                    marker_count = excluded.marker_count,
                    summary_json = excluded.summary_json
                """,
                (
                    session_id,
                    user_id,
                    analysis["computed_at"],
                    analysis.get("hr_bpm_est"),
                    analysis.get("hrv_rmssd_ms"),
                    analysis.get("hrv_sdnn_ms"),
                    int(analysis.get("ibi_count") or 0),
                    analysis.get("ppg_sqi"),
                    analysis.get("motion_rms"),
                    analysis.get("gps_distance_m"),
                    analysis.get("steps_delta"),
                    int(analysis.get("marker_count") or 0),
                    dump_json(analysis),
                ),
            )
        return True

    def get(self, session_id: str, user_id: str) -> dict[str, Any] | None:
        row = fetch_one(
            self.conn,
            "SELECT summary_json FROM wearable_session_analytics WHERE session_id = ? AND user_id = ?",
            (session_id, user_id),
        )
        if row is None:
            return None
        parsed = load_json(row["summary_json"])
        return parsed if isinstance(parsed, dict) else None

    def list_for_user(self, user_id: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = fetch_all(
            self.conn,
            """
            SELECT session_id, computed_at, hr_bpm_est, hrv_rmssd_ms, hrv_sdnn_ms,
                   ibi_count, ppg_sqi, motion_rms, gps_distance_m, steps_delta,
                   marker_count, summary_json
            FROM wearable_session_analytics
            WHERE user_id = ?
            ORDER BY computed_at DESC
            LIMIT ?
            """,
            (user_id, max(1, min(int(limit), 100))),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            summary = load_json(item.pop("summary_json"))
            # chunk_count lets callers detect analytics computed from an older
            # chunk set without shipping the (large) summary itself.
            item["chunk_count"] = (
                summary.get("chunk_count") if isinstance(summary, dict) else None
            )
            out.append(item)
        return out


def _audio_row_to_dict(
    row: sqlite3.Row, *, include_rel_path: bool = True
) -> dict[str, Any]:
    data = dict(row)
    if "is_final" in data:
        data["is_final"] = bool(data["is_final"])
    if not include_rel_path:
        data.pop("rel_path", None)
    return data


class WearableAudioRepo:
    """Stores metadata for opt-in bounded voice notes uploaded from watch."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def check_upload(
        self, *, clip_id: str, user_id: str, sha256: str
    ) -> dict[str, Any] | None:
        """Pre-flight an upload before any bytes are written.

        The clip id is a global primary key, so an id owned by another user is a
        conflict: its metadata is never returned. For the caller's own id, an
        identical hash is an idempotent replay (return the existing row) and a
        different hash is a conflict.
        """
        row = fetch_one(
            self.conn,
            "SELECT * FROM wearable_audio_clips WHERE id = ?",
            (clip_id,),
        )
        if row is None:
            return None
        if row["user_id"] != user_id:
            raise WearableConflictError("audio clip id already in use")
        existing = _audio_row_to_dict(row)
        if existing["sha256"] != sha256:
            raise WearableConflictError(
                "audio clip id already exists with different content"
            )
        return existing

    def add(
        self,
        *,
        clip_id: str,
        user_id: str,
        device_id: str,
        session_id: str | None,
        duration_ms: int,
        sample_rate: int,
        byte_size: int,
        sha256: str,
        rel_path: str,
        chain_id: str | None = None,
        part_index: int = 0,
        is_final: bool = True,
        captured_utc_ms: int | None = None,
        clock_source: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Record clip metadata. Returns ``(clip, created)`` or raises conflict."""
        now = _utc_iso()
        norm_chain = chain_id.strip() or None if isinstance(chain_id, str) else None
        norm_clock = (
            clock_source.strip() or None if isinstance(clock_source, str) else None
        )
        norm_part = max(0, int(part_index))
        is_final_int = 1 if is_final else 0
        with transaction(self.conn):
            if session_id is not None:
                sess = self.conn.execute(
                    "SELECT user_id FROM wearable_sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if sess is None or sess["user_id"] != user_id:
                    raise WearableNotFoundError("wearable session not found")

            existing_row = self.conn.execute(
                "SELECT * FROM wearable_audio_clips WHERE id = ?",
                (clip_id,),
            ).fetchone()
            if existing_row is not None:
                if existing_row["user_id"] != user_id:
                    raise WearableConflictError("audio clip id already in use")
                existing = _audio_row_to_dict(existing_row)
                if existing["sha256"] != sha256:
                    raise WearableConflictError(
                        "audio clip id already exists with different content"
                    )
                return existing, False

            try:
                self.conn.execute(
                    """
                    INSERT INTO wearable_audio_clips (
                        id, user_id, device_id, session_id, duration_ms,
                        sample_rate, byte_size, sha256, rel_path, created_at,
                        chain_id, part_index, is_final, captured_utc_ms, clock_source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clip_id,
                        user_id,
                        device_id,
                        session_id,
                        duration_ms,
                        sample_rate,
                        byte_size,
                        sha256,
                        rel_path,
                        now,
                        norm_chain,
                        norm_part,
                        is_final_int,
                        captured_utc_ms,
                        norm_clock,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                # A session deleted between the ownership check and the insert
                # must surface as 404, never as an uncaught 500.
                if session_id is not None:
                    raise WearableNotFoundError("wearable session not found") from exc
                raise

            inserted = self.conn.execute(
                "SELECT * FROM wearable_audio_clips WHERE id = ? AND user_id = ?",
                (clip_id, user_id),
            ).fetchone()
            assert inserted is not None
            return _audio_row_to_dict(inserted), True

    create = add

    def get(self, clip_id: str, user_id: str) -> dict[str, Any] | None:
        row = fetch_one(
            self.conn,
            "SELECT * FROM wearable_audio_clips WHERE id = ? AND user_id = ?",
            (clip_id, user_id),
        )
        return None if row is None else _audio_row_to_dict(row)

    def list_for_user(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = fetch_all(
            self.conn,
            "SELECT id, user_id, device_id, session_id, duration_ms, sample_rate, "
            "byte_size, sha256, created_at, chain_id, part_index, is_final, "
            "captured_utc_ms, clock_source, transcript_text, transcript_status, "
            "transcript_attempts, transcript_started_at, transcript_error, "
            "transcribed_at, note_id "
            "FROM wearable_audio_clips "
            "WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, max(1, min(int(limit), 50))),
        )
        return [_audio_row_to_dict(r, include_rel_path=False) for r in rows]

    def list_by_chain(self, user_id: str, chain_id: str) -> list[dict[str, Any]]:
        rows = fetch_all(
            self.conn,
            "SELECT * FROM wearable_audio_clips "
            "WHERE user_id = ? AND chain_id = ? "
            "ORDER BY part_index ASC, created_at ASC, id ASC",
            (user_id, chain_id),
        )
        return [_audio_row_to_dict(r) for r in rows]

    def list_pending_transcriptions(
        self,
        *,
        user_id: str | None = None,
        limit: int = 20,
        max_attempts: int = 3,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 100))
        attempts_cap = max(1, int(max_attempts))
        stale_cutoff = _utc_iso(
            datetime.now(UTC)
            - timedelta(seconds=TRANSCRIPT_PROCESSING_STALE_SECONDS)
        )
        # Pending work, abandoned `processing` claims past the stale cutoff,
        # and `done` clips whose non-empty transcript never got linked to a
        # Note (crash between mark_done and _upsert_note_for_clips). Healing
        # is idempotent and does not re-run STT, so it is not gated on
        # attempts (a clip that succeeded on its final attempt must still heal).
        where = (
            "((transcript_status = 'pending' AND transcript_attempts < ?) "
            "OR (transcript_status = 'processing' AND transcript_attempts < ? "
            "AND (transcript_started_at IS NULL OR transcript_started_at < ?)) "
            "OR (transcript_status = 'done' "
            "AND COALESCE(transcript_text, '') != '' AND note_id IS NULL))"
        )
        if user_id is not None:
            rows = fetch_all(
                self.conn,
                "SELECT * FROM wearable_audio_clips "
                f"WHERE user_id = ? AND {where} "
                "ORDER BY created_at ASC, id ASC LIMIT ?",
                (user_id, attempts_cap, attempts_cap, stale_cutoff, capped),
            )
        else:
            rows = fetch_all(
                self.conn,
                "SELECT * FROM wearable_audio_clips "
                f"WHERE {where} "
                "ORDER BY created_at ASC, id ASC LIMIT ?",
                (attempts_cap, attempts_cap, stale_cutoff, capped),
            )
        return [_audio_row_to_dict(r) for r in rows]

    def mark_transcript_processing(
        self, clip_id: str, user_id: str
    ) -> dict[str, Any] | None:
        now = _utc_iso()
        stale_cutoff = _utc_iso(
            datetime.now(UTC)
            - timedelta(seconds=TRANSCRIPT_PROCESSING_STALE_SECONDS)
        )
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE wearable_audio_clips "
                "SET transcript_status = 'processing', transcript_started_at = ? "
                "WHERE id = ? AND user_id = ? AND ("
                "transcript_status = 'pending' OR ("
                "transcript_status = 'processing' AND "
                "(transcript_started_at IS NULL OR transcript_started_at < ?)"
                "))",
                (now, clip_id, user_id, stale_cutoff),
            )
            if self.conn.execute("SELECT changes()").fetchone()[0] == 0:
                return None
            row = self.conn.execute(
                "SELECT * FROM wearable_audio_clips WHERE id = ? AND user_id = ?",
                (clip_id, user_id),
            ).fetchone()
            return None if row is None else _audio_row_to_dict(row)

    def mark_transcript_done(
        self,
        clip_id: str,
        user_id: str,
        *,
        transcript_text: str,
        transcribed_at: str | None = None,
    ) -> dict[str, Any]:
        ts = transcribed_at or _utc_iso()
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE wearable_audio_clips "
                "SET transcript_text = ?, transcript_status = 'done', "
                "transcript_error = NULL, transcribed_at = ?, "
                "transcript_attempts = transcript_attempts + 1 "
                "WHERE id = ? AND user_id = ?",
                (str(transcript_text), ts, clip_id, user_id),
            )
            if self.conn.execute("SELECT changes()").fetchone()[0] == 0:
                raise WearableNotFoundError("audio clip not found")
            row = self.conn.execute(
                "SELECT * FROM wearable_audio_clips WHERE id = ? AND user_id = ?",
                (clip_id, user_id),
            ).fetchone()
            assert row is not None
            return _audio_row_to_dict(row)

    def mark_transcript_failed(
        self,
        clip_id: str,
        user_id: str,
        *,
        error: str,
        max_attempts: int = 3,
    ) -> dict[str, Any]:
        err_text = sanitize_transcript_error(error)
        with transaction(self.conn):
            existing = self.conn.execute(
                "SELECT transcript_attempts FROM wearable_audio_clips "
                "WHERE id = ? AND user_id = ?",
                (clip_id, user_id),
            ).fetchone()
            if existing is None:
                raise WearableNotFoundError("audio clip not found")
            attempts = int(existing["transcript_attempts"] or 0) + 1
            status_val = "failed" if attempts >= max(1, int(max_attempts)) else "pending"
            self.conn.execute(
                "UPDATE wearable_audio_clips "
                "SET transcript_attempts = ?, transcript_status = ?, "
                "transcript_error = ?, transcript_started_at = NULL "
                "WHERE id = ? AND user_id = ?",
                (attempts, status_val, err_text, clip_id, user_id),
            )
            row = self.conn.execute(
                "SELECT * FROM wearable_audio_clips WHERE id = ? AND user_id = ?",
                (clip_id, user_id),
            ).fetchone()
            assert row is not None
            return _audio_row_to_dict(row)

    def attach_note_id(
        self,
        user_id: str,
        note_id: str,
        *,
        clip_id: str | None = None,
        chain_id: str | None = None,
    ) -> int:
        if not chain_id and not clip_id:
            raise ValueError("either clip_id or chain_id is required")
        with transaction(self.conn):
            if chain_id and clip_id:
                self.conn.execute(
                    "UPDATE wearable_audio_clips SET note_id = ? "
                    "WHERE user_id = ? AND (chain_id = ? OR id = ?)",
                    (note_id, user_id, chain_id, clip_id),
                )
            elif chain_id:
                self.conn.execute(
                    "UPDATE wearable_audio_clips SET note_id = ? "
                    "WHERE user_id = ? AND chain_id = ?",
                    (note_id, user_id, chain_id),
                )
            else:
                self.conn.execute(
                    "UPDATE wearable_audio_clips SET note_id = ? "
                    "WHERE user_id = ? AND id = ?",
                    (note_id, user_id, clip_id),
                )
            return int(self.conn.execute("SELECT changes()").fetchone()[0])


CONFIG_SOURCES = frozenset({"seed", "api", "rollback", "system"})
ACK_STATUSES = frozenset({"pending", "applied", "pending_restart", "rejected"})
DEVICE_ACK_STATUSES = frozenset({"applied", "pending_restart", "rejected"})


@dataclass(frozen=True)
class WearableDeviceConfig:
    """One desired-state config row (``wearable_device_configs``)."""

    device_id: str
    user_id: str
    desired_revision: int
    desired_schema: int
    overrides: dict[str, Any]
    desired_config: dict[str, Any]
    ack_status: str
    applied_revision: int | None
    applied_config: dict[str, Any] | None
    ack_detail: dict[str, Any] | None
    min_app_version_code: int
    last_ack_at: str | None
    updated_at: str
    updated_by: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> WearableDeviceConfig:
        overrides = load_json(row["overrides_json"])
        desired = load_json(row["desired_config_json"])
        applied = (
            load_json(row["applied_config_json"])
            if row["applied_config_json"] is not None
            else None
        )
        detail = (
            load_json(row["ack_detail_json"])
            if row["ack_detail_json"] is not None
            else None
        )
        return cls(
            device_id=row["device_id"],
            user_id=row["user_id"],
            desired_revision=int(row["desired_revision"]),
            desired_schema=int(row["desired_schema"]),
            overrides=overrides if isinstance(overrides, dict) else {},
            desired_config=desired if isinstance(desired, dict) else {},
            ack_status=row["ack_status"],
            applied_revision=(
                int(row["applied_revision"])
                if row["applied_revision"] is not None
                else None
            ),
            applied_config=applied if isinstance(applied, dict) else None,
            ack_detail=detail if isinstance(detail, dict) else None,
            min_app_version_code=int(row["min_app_version_code"]),
            last_ack_at=row["last_ack_at"],
            updated_at=row["updated_at"],
            updated_by=row["updated_by"],
        )

    def status_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "desired_revision": self.desired_revision,
            "applied_revision": self.applied_revision,
            "ack_status": self.ack_status,
            "updated_at": self.updated_at,
            "last_ack_at": self.last_ack_at,
        }


@dataclass(frozen=True)
class WearableConfigHistoryEntry:
    """One immutable config revision snapshot (``wearable_config_history``)."""

    id: str
    user_id: str
    device_id: str
    revision: int
    config: dict[str, Any]
    changed_keys: list[str]
    source: str
    note: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> WearableConfigHistoryEntry:
        config = load_json(row["config_json"])
        changed = load_json(row["changed_keys_json"])
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            device_id=row["device_id"],
            revision=int(row["revision"]),
            config=config if isinstance(config, dict) else {},
            changed_keys=(
                [str(k) for k in changed] if isinstance(changed, list) else []
            ),
            source=row["source"],
            note=row["note"],
            created_at=row["created_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "device_id": self.device_id,
            "revision": self.revision,
            "config": self.config,
            "changed_keys": self.changed_keys,
            "source": self.source,
            "note": self.note,
            "created_at": self.created_at,
        }


class WearableConfigRepo:
    """Desired-state wearable config: seed, merge, ack, history, rollback."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # -- ownership ---------------------------------------------------------
    def _require_device(self, *, user_id: str, device_id: str) -> sqlite3.Row:
        row = fetch_one(
            self.conn,
            "SELECT id, user_id, revoked_at FROM devices WHERE id = ?",
            (device_id,),
        )
        if row is None or row["user_id"] != user_id or row["revoked_at"] is not None:
            raise WearableNotFoundError("wearable device not found")
        return row

    def _load_locked(self, device_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM wearable_device_configs WHERE device_id = ?",
            (device_id,),
        ).fetchone()

    # -- seeding -----------------------------------------------------------
    def ensure_seeded(
        self, *, user_id: str, device_id: str, updated_by: str | None = None
    ) -> WearableDeviceConfig:
        """Create the revision-1 defaults row (and history) if absent."""
        with transaction(self.conn):
            self._require_device(user_id=user_id, device_id=device_id)
            existing = self._load_locked(device_id)
            if existing is not None:
                if existing["user_id"] != user_id:
                    raise WearableNotFoundError("wearable device not found")
                return WearableDeviceConfig.from_row(existing)
            return self._seed_locked(
                user_id=user_id,
                device_id=device_id,
                updated_by=updated_by or user_id,
            )

    def _seed_locked(
        self, *, user_id: str, device_id: str, updated_by: str | None
    ) -> WearableDeviceConfig:
        now = _utc_iso()
        desired = default_config()
        self.conn.execute(
            """
            INSERT INTO wearable_device_configs (
                device_id, user_id, desired_revision, desired_schema,
                overrides_json, desired_config_json, ack_status,
                applied_revision, applied_config_json, ack_detail_json,
                min_app_version_code, last_ack_at, updated_at, updated_by
            ) VALUES (?, ?, 1, 1, '{}', ?, 'pending', NULL, NULL, NULL, ?, NULL, ?, ?)
            """,
            (
                device_id,
                user_id,
                dump_json(desired),
                MIN_APP_VERSION_CODE,
                now,
                updated_by,
            ),
        )
        self._insert_history_locked(
            user_id=user_id,
            device_id=device_id,
            revision=1,
            config=desired,
            changed_keys=sorted(desired),
            source="seed",
            note=None,
            now=now,
        )
        row = self._load_locked(device_id)
        assert row is not None
        return WearableDeviceConfig.from_row(row)

    def _insert_history_locked(
        self,
        *,
        user_id: str,
        device_id: str,
        revision: int,
        config: dict[str, Any],
        changed_keys: list[str],
        source: str,
        note: str | None,
        now: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO wearable_config_history (
                id, user_id, device_id, revision, config_json,
                changed_keys_json, source, note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id("wcfgh"),
                user_id,
                device_id,
                revision,
                dump_json(config),
                dump_json(list(changed_keys)),
                source,
                note,
                now,
            ),
        )

    def _load_or_seed_locked(
        self, *, user_id: str, device_id: str, updated_by: str | None = None
    ) -> WearableDeviceConfig:
        existing = self._load_locked(device_id)
        if existing is not None:
            if existing["user_id"] != user_id:
                raise WearableNotFoundError("wearable device not found")
            return WearableDeviceConfig.from_row(existing)
        return self._seed_locked(
            user_id=user_id, device_id=device_id, updated_by=updated_by or user_id
        )

    # -- reads -------------------------------------------------------------
    def get(
        self, *, user_id: str, device_id: str
    ) -> WearableDeviceConfig | None:
        """Return the raw config row without seeding (None if never seeded)."""
        self._require_device(user_id=user_id, device_id=device_id)
        row = fetch_one(
            self.conn,
            "SELECT * FROM wearable_device_configs "
            "WHERE device_id = ? AND user_id = ?",
            (device_id, user_id),
        )
        return None if row is None else WearableDeviceConfig.from_row(row)

    def last_reported_app_version_code(
        self, *, user_id: str, device_id: str
    ) -> int | None:
        """Determinable app version: inventory first, then latest session."""
        inv = fetch_one(
            self.conn,
            "SELECT inventory_json FROM wearable_inventories "
            "WHERE device_id = ? AND user_id = ?",
            (device_id, user_id),
        )
        if inv is not None:
            parsed = load_json(inv["inventory_json"])
            code = app_version_code_from_inventory(
                parsed if isinstance(parsed, dict) else {}
            )
            if code is not None:
                return code
        sess = fetch_one(
            self.conn,
            "SELECT app_version FROM wearable_sessions "
            "WHERE device_id = ? AND user_id = ? AND app_version <> '' "
            "ORDER BY started_at DESC, created_at DESC, id DESC LIMIT 1",
            (device_id, user_id),
        )
        if sess is not None:
            return parse_app_version_code(sess["app_version"])
        return None

    def get_effective(
        self,
        user_id: str,
        device_id: str,
        *,
        app_version_code: int | None = None,
    ) -> dict[str, Any]:
        """Merged desired config envelope for the watch/dashboard.

        Capture-scope keys unknown to the device's determinable app version
        are filtered out of ``config`` (and listed in ``unsupported_keys``);
        when no version is determinable all capture keys are included.
        ``config_sha256`` covers the filtered capture config.
        """
        config = self.ensure_seeded(user_id=user_id, device_id=device_id)
        version_code = (
            app_version_code
            if app_version_code is not None
            else self.last_reported_app_version_code(
                user_id=user_id, device_id=device_id
            )
        )
        filtered, unsupported = filter_config_for_version(
            config.desired_config, version_code
        )
        return {
            "device_id": config.device_id,
            "user_id": config.user_id,
            "config_revision": config.desired_revision,
            "desired_revision": config.desired_revision,
            "applied_revision": config.applied_revision,
            "config_schema": config.desired_schema,
            "desired_schema": config.desired_schema,
            "config_sha256": config_sha256(filtered),
            "min_app_version_code": config.min_app_version_code,
            "app_version_code": version_code,
            "config": filtered,
            "desired_config": config.desired_config,
            "overrides": config.overrides,
            "unsupported_keys": unsupported,
            "ack_status": config.ack_status,
            "applied_config": config.applied_config,
            "ack_detail": config.ack_detail,
            "last_ack_at": config.last_ack_at,
            "updated_at": config.updated_at,
            "updated_by": config.updated_by,
        }

    def list_statuses(self, user_id: str) -> list[dict[str, Any]]:
        """Status list for every seeded device config owned by the user."""
        rows = fetch_all(
            self.conn,
            "SELECT * FROM wearable_device_configs WHERE user_id = ? "
            "ORDER BY device_id",
            (user_id,),
        )
        return [WearableDeviceConfig.from_row(r).status_dict() for r in rows]

    def history(
        self, *, user_id: str, device_id: str, limit: int = 50
    ) -> list[WearableConfigHistoryEntry]:
        """Newest-first revision snapshots for a device."""
        self.ensure_seeded(user_id=user_id, device_id=device_id)
        capped = max(1, min(int(limit), MAX_LIST_LIMIT))
        rows = fetch_all(
            self.conn,
            "SELECT * FROM wearable_config_history "
            "WHERE device_id = ? AND user_id = ? "
            "ORDER BY revision DESC LIMIT ?",
            (device_id, user_id, capped),
        )
        return [WearableConfigHistoryEntry.from_row(row) for row in rows]

    # -- writes ------------------------------------------------------------
    def _apply_candidate_locked(
        self,
        *,
        current: WearableDeviceConfig,
        user_id: str,
        merged_overrides: dict[str, Any],
        candidate: dict[str, Any],
        source: str,
        note: str | None,
        updated_by: str | None,
    ) -> WearableDeviceConfig:
        """Bump the revision iff the candidate changes the effective config."""
        if candidate == current.desired_config:
            return current
        changed = sorted(
            key
            for key in candidate
            if key not in current.desired_config
            or candidate[key] != current.desired_config[key]
        )
        now = _utc_iso()
        new_revision = current.desired_revision + 1
        self.conn.execute(
            """
            UPDATE wearable_device_configs
            SET desired_revision = ?, overrides_json = ?, desired_config_json = ?,
                ack_status = 'pending', updated_at = ?, updated_by = ?
            WHERE device_id = ? AND user_id = ? AND desired_revision = ?
            """,
            (
                new_revision,
                dump_json(merged_overrides),
                dump_json(candidate),
                now,
                updated_by or user_id,
                current.device_id,
                user_id,
                current.desired_revision,
            ),
        )
        if self.conn.execute("SELECT changes()").fetchone()[0] != 1:
            raise WearableConflictError("wearable config changed concurrently")
        self._insert_history_locked(
            user_id=user_id,
            device_id=current.device_id,
            revision=new_revision,
            config=candidate,
            changed_keys=changed,
            source=source,
            note=note,
            now=now,
        )
        row = self._load_locked(current.device_id)
        assert row is not None
        return WearableDeviceConfig.from_row(row)

    def put(
        self,
        *,
        user_id: str,
        device_id: str,
        overrides: dict[str, Any],
        base_revision: int | None = None,
        source: str = "api",
        note: str | None = None,
        updated_by: str | None = None,
        force_aggressive: bool = False,
    ) -> WearableDeviceConfig:
        """Merge partial overrides; bump revision only on effective change.

        ``force_aggressive`` is accepted for forward compatibility but never
        bypasses the hard guardrails in ``app.modules.wearables.config``.
        """
        del force_aggressive  # hard guardrails are never overridable
        if source not in CONFIG_SOURCES:
            raise ConfigValidationError(f"unsupported config source: {source}")
        validate_partial_config(overrides)
        with transaction(self.conn):
            self._require_device(user_id=user_id, device_id=device_id)
            current = self._load_or_seed_locked(
                user_id=user_id, device_id=device_id, updated_by=updated_by
            )
            if base_revision is not None:
                if isinstance(base_revision, bool) or not isinstance(base_revision, int):
                    raise ConfigValidationError("base_revision must be an integer")
                if base_revision != current.desired_revision:
                    raise WearableConflictError(
                        "stale base_revision: config is at revision "
                        f"{current.desired_revision}"
                    )
            merged_overrides = {**current.overrides, **dict(overrides)}
            candidate = {**default_config(), **merged_overrides}
            validate_effective_config(candidate)
            return self._apply_candidate_locked(
                current=current,
                user_id=user_id,
                merged_overrides=merged_overrides,
                candidate=candidate,
                source=source,
                note=note,
                updated_by=updated_by,
            )

    def rollback(
        self,
        *,
        user_id: str,
        device_id: str,
        revision: int,
        note: str | None = None,
        updated_by: str | None = None,
    ) -> WearableDeviceConfig:
        """Restore a historical snapshot as a brand-new revision."""
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise ConfigValidationError("revision must be a positive integer")
        with transaction(self.conn):
            self._require_device(user_id=user_id, device_id=device_id)
            current = self._load_or_seed_locked(
                user_id=user_id, device_id=device_id, updated_by=updated_by
            )
            hist = self.conn.execute(
                "SELECT * FROM wearable_config_history "
                "WHERE device_id = ? AND user_id = ? AND revision = ?",
                (device_id, user_id, revision),
            ).fetchone()
            if hist is None:
                raise WearableNotFoundError("wearable config revision not found")
            target = WearableConfigHistoryEntry.from_row(hist).config
            candidate = {**default_config(), **target}
            validate_effective_config(candidate)
            merged_overrides = {
                key: value
                for key, value in candidate.items()
                if value != CONFIG_SPEC[key].default
            }
            return self._apply_candidate_locked(
                current=current,
                user_id=user_id,
                merged_overrides=merged_overrides,
                candidate=candidate,
                source="rollback",
                note=note or f"rollback to revision {revision}",
                updated_by=updated_by,
            )

    def _history_config_locked(
        self, *, user_id: str, device_id: str, revision: int
    ) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT config_json FROM wearable_config_history "
            "WHERE device_id = ? AND user_id = ? AND revision = ?",
            (device_id, user_id, revision),
        ).fetchone()
        if row is None:
            return None
        parsed = load_json(row["config_json"])
        return parsed if isinstance(parsed, dict) else None

    def ack(
        self,
        *,
        user_id: str,
        device_id: str,
        revision: int,
        ack_status: str | None = None,
        status: str | None = None,
        applied_config: dict[str, Any] | None = None,
        ack_detail: dict[str, Any] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> WearableDeviceConfig:
        """Record a device ack idempotently per (device, revision).

        Replaying the same outcome for the same revision returns the stored
        row unchanged; a conflicting outcome for an already-applied revision
        raises ``WearableConflictError``. An ack for an older revision than
        the current desired config records the applied evidence without
        disturbing the pending state of the newer revision.
        """
        outcome = ack_status or status
        if outcome not in DEVICE_ACK_STATUSES:
            raise ConfigValidationError(
                "ack_status must be one of applied, pending_restart, rejected"
            )
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise ConfigValidationError("revision must be a positive integer")
        if applied_config is not None and not isinstance(applied_config, dict):
            raise ConfigValidationError("applied_config must be an object")
        detail_payload = ack_detail if ack_detail is not None else (detail or {})
        if not isinstance(detail_payload, dict):
            raise ConfigValidationError("ack detail must be an object")

        with transaction(self.conn):
            self._require_device(user_id=user_id, device_id=device_id)
            current = self._load_or_seed_locked(user_id=user_id, device_id=device_id)

            if revision > current.desired_revision:
                raise WearableConflictError("unknown wearable config revision")

            if revision < current.desired_revision:
                if current.applied_revision is not None and revision <= current.applied_revision:
                    return current
                # Non-applied acks for superseded revisions must not clobber
                # ack_detail_json/last_ack_at belonging to the newer desired_revision.
                if outcome != "applied":
                    return current
                now = _utc_iso()
                new_applied_revision = revision
                new_applied_config = (
                    applied_config
                    if applied_config is not None
                    else self._history_config_locked(
                        user_id=user_id, device_id=device_id, revision=revision
                    )
                )
                self.conn.execute(
                    """
                    UPDATE wearable_device_configs
                    SET applied_revision = ?, applied_config_json = ?,
                        ack_detail_json = ?, last_ack_at = ?, updated_at = ?
                    WHERE device_id = ? AND user_id = ?
                    """,
                    (
                        new_applied_revision,
                        dump_json(new_applied_config) if new_applied_config is not None else None,
                        dump_json(detail_payload),
                        now,
                        now,
                        device_id,
                        user_id,
                    ),
                )
                row = self._load_locked(device_id)
                assert row is not None
                return WearableDeviceConfig.from_row(row)

            # revision == desired_revision
            if (
                outcome != "applied"
                and current.ack_status == "applied"
                and current.applied_revision == revision
            ):
                raise WearableConflictError(
                    "config revision already applied with a different outcome"
                )
            if outcome == "applied":
                if (
                    current.ack_status == "applied"
                    and current.applied_revision == revision
                ):
                    return current
                new_applied_revision: int | None = revision
                new_applied_config = (
                    applied_config
                    if applied_config is not None
                    else current.desired_config
                )
            elif outcome == "pending_restart":
                if current.ack_status == "pending_restart":
                    return current
                new_applied_revision = current.applied_revision
                new_applied_config = (
                    applied_config
                    if applied_config is not None
                    else current.applied_config
                )
            else:  # rejected
                if current.ack_status == "rejected":
                    return current
                new_applied_revision = current.applied_revision
                new_applied_config = (
                    applied_config
                    if applied_config is not None
                    else current.applied_config
                )

            now = _utc_iso()
            self.conn.execute(
                """
                UPDATE wearable_device_configs
                SET ack_status = ?, applied_revision = ?, applied_config_json = ?,
                    ack_detail_json = ?, last_ack_at = ?, updated_at = ?
                WHERE device_id = ? AND user_id = ?
                """,
                (
                    outcome,
                    new_applied_revision,
                    dump_json(new_applied_config) if new_applied_config is not None else None,
                    dump_json(detail_payload),
                    now,
                    now,
                    device_id,
                    user_id,
                ),
            )
            row = self._load_locked(device_id)
            assert row is not None
            return WearableDeviceConfig.from_row(row)


# ---------------------------------------------------------------------------
# Burst + daily rollups (migration 0029)
# ---------------------------------------------------------------------------

_BURST_COLUMNS = (
    "session_id",
    "user_id",
    "device_id",
    "start_utc_ms",
    "end_utc_ms",
    "hr_bpm",
    "hrv_rmssd_ms",
    "hrv_sdnn_ms",
    "ibi_count",
    "ibi_count_raw",
    "ppg_sqi",
    "fs_hz",
    "n_samples",
    "source",
    "merge_json",
    "pipeline_ver",
    "computed_at",
)


def _burst_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    merge = load_json(out.get("merge_json"))
    out["merge_json"] = merge if isinstance(merge, dict) else {}
    return out


class WearableBurstRollupRepo:
    """Per-burst rollup rows keyed by (session_id, start_utc_ms)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def upsert_many(
        self,
        rows: list[dict[str, Any]],
        *,
        user_id: str | None = None,
        device_id: str | None = None,
    ) -> int:
        """Idempotently upsert burst dicts; returns rows written."""
        if not rows:
            return 0
        now = _utc_iso()
        params = []
        for r in rows:
            merge = r.get("merge_json") or {}
            params.append(
                (
                    r["session_id"],
                    r.get("user_id") or user_id,
                    r.get("device_id") or device_id,
                    int(r["start_utc_ms"]),
                    int(r["end_utc_ms"]),
                    r.get("hr_bpm"),
                    r.get("hrv_rmssd_ms"),
                    r.get("hrv_sdnn_ms"),
                    int(r.get("ibi_count") or 0),
                    int(r.get("ibi_count_raw") or 0),
                    r.get("ppg_sqi"),
                    r.get("fs_hz"),
                    int(r.get("n_samples") or 0),
                    r.get("source") or "ppg",
                    dump_json(merge) if not isinstance(merge, str) else merge,
                    r.get("pipeline_ver") or "rollup-v1",
                    r.get("computed_at") or now,
                )
            )
        cols = ", ".join(_BURST_COLUMNS)
        placeholders = ", ".join("?" for _ in _BURST_COLUMNS)
        updates = ", ".join(
            f"{c} = excluded.{c}" for c in _BURST_COLUMNS if c not in ("session_id", "start_utc_ms")
        )
        with transaction(self.conn):
            self.conn.executemany(
                f"INSERT INTO wearable_burst_rollups ({cols}) VALUES ({placeholders}) "
                f"ON CONFLICT(session_id, start_utc_ms) DO UPDATE SET {updates}",
                params,
            )
        return len(params)

    def replace_for_session(
        self,
        session_id: str,
        rows: list[dict[str, Any]],
        *,
        user_id: str,
        device_id: str,
    ) -> int:
        """Atomically replace one session's bursts with a fresh compute."""
        with transaction(self.conn):
            self.conn.execute(
                "DELETE FROM wearable_burst_rollups WHERE session_id = ? AND user_id = ?",
                (session_id, user_id),
            )
            # Nested transaction joins the outer one (shared connection lock).
            return self.upsert_many(rows, user_id=user_id, device_id=device_id)

    def list_for_session(self, session_id: str, user_id: str) -> list[dict[str, Any]]:
        rows = fetch_all(
            self.conn,
            "SELECT * FROM wearable_burst_rollups WHERE session_id = ? AND user_id = ? "
            "ORDER BY start_utc_ms",
            (session_id, user_id),
        )
        return [_burst_row_to_dict(r) for r in rows]

    def list_for_user(
        self, user_id: str, *, from_ms: int | None = None, to_ms: int | None = None
    ) -> list[dict[str, Any]]:
        clauses = ["user_id = ?"]
        params: list[Any] = [user_id]
        if from_ms is not None:
            clauses.append("start_utc_ms >= ?")
            params.append(from_ms)
        if to_ms is not None:
            clauses.append("start_utc_ms < ?")
            params.append(to_ms)
        rows = fetch_all(
            self.conn,
            "SELECT * FROM wearable_burst_rollups WHERE "
            + " AND ".join(clauses)
            + " ORDER BY start_utc_ms, session_id",
            tuple(params),
        )
        return [_burst_row_to_dict(r) for r in rows]


_DAILY_COLUMNS = (
    "user_id",
    "local_date",
    "tz_name",
    "device_ids_json",
    "session_count",
    "chunk_count",
    "chunk_fingerprint",
    "steps_delta",
    "active_min",
    "worn_min",
    "hr_mean",
    "hr_median",
    "hw_hr_n",
    "ppg_burst_n",
    "ppg_valid_sec",
    "hrv_rmssd_ms",
    "hrv_sdnn_ms",
    "ppg_sqi_mean",
    "ppg_sqi_min",
    "motion_rms_pooled",
    "gps_distance_m",
    "coverage_pct",
    # Body analytics v1 (migration 0030).
    "sleep_tst_min",
    "sleep_spt_min",
    "sleep_efficiency",
    "waso_min",
    "awakenings",
    "sleep_onset_local",
    "sleep_wake_local",
    "sleep_midpoint_local",
    "sleep_validity",
    "activity_min",
    "sedentary_min",
    "light_min",
    "resting_hr_bpm",
    "resting_hr_n",
    "quality_tier",
    "algorithm_version",
    "body_json",
    "pipeline_ver",
    "computed_at",
)


def _daily_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    devices = load_json(out.get("device_ids_json"))
    out["device_ids"] = devices if isinstance(devices, list) else []
    body = load_json(out.get("body_json"))
    out["body"] = body if isinstance(body, dict) else {}
    return out


class WearableDailyRollupRepo:
    """Per-user calendar-day rollups keyed by (user, local_date, tz_name)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def upsert(self, row: dict[str, Any]) -> None:
        devices = row.get("device_ids")
        if devices is None:
            devices = load_json(row.get("device_ids_json")) or []
        values = []
        for col in _DAILY_COLUMNS:
            if col == "device_ids_json":
                values.append(
                    dump_json(devices) if not isinstance(devices, str) else devices
                )
            elif col == "body_json":
                body_val = row.get("body_json")
                if body_val is None and isinstance(row.get("body"), dict):
                    body_val = dump_json(row["body"])
                values.append(body_val if body_val is not None else "{}")
            elif col == "resting_hr_n":
                values.append(int(row.get(col) or 0))
            else:
                values.append(row.get(col))
        cols = ", ".join(_DAILY_COLUMNS)
        placeholders = ", ".join("?" for _ in _DAILY_COLUMNS)
        updates = ", ".join(
            f"{c} = excluded.{c}"
            for c in _DAILY_COLUMNS
            if c not in ("user_id", "local_date", "tz_name")
        )
        with transaction(self.conn):
            self.conn.execute(
                f"INSERT INTO wearable_daily_rollups ({cols}) VALUES ({placeholders}) "
                f"ON CONFLICT(user_id, local_date, tz_name) DO UPDATE SET {updates}",
                values,
            )

    def delete(self, user_id: str, local_date: str, tz_name: str) -> None:
        with transaction(self.conn):
            self.conn.execute(
                "DELETE FROM wearable_daily_rollups "
                "WHERE user_id = ? AND local_date = ? AND tz_name = ?",
                (user_id, local_date, tz_name),
            )

    def get(self, user_id: str, local_date: str, tz_name: str) -> dict[str, Any] | None:
        row = fetch_one(
            self.conn,
            "SELECT * FROM wearable_daily_rollups "
            "WHERE user_id = ? AND local_date = ? AND tz_name = ?",
            (user_id, local_date, tz_name),
        )
        return None if row is None else _daily_row_to_dict(row)

    def list_range(
        self,
        user_id: str,
        from_date: str,
        to_date: str,
        tz_name: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["user_id = ?", "local_date >= ?", "local_date <= ?"]
        params: list[Any] = [user_id, from_date, to_date]
        if tz_name:
            clauses.append("tz_name = ?")
            params.append(tz_name)
        rows = fetch_all(
            self.conn,
            "SELECT * FROM wearable_daily_rollups WHERE "
            + " AND ".join(clauses)
            + " ORDER BY local_date, tz_name",
            tuple(params),
        )
        return [_daily_row_to_dict(r) for r in rows]
