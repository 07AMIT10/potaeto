"""Repositories for the Insights awareness layer.

Patterns are recurring shapes the user can name; episodes are single detected
occurrences that may be linked to a pattern. Both carry a stable ``dedupe_key``
so rerunning detection is idempotent: a second run updates the same row instead
of duplicating the physical episode or candidate.

An episode records whether detection saw it end (``ended``) and whether it was
cut off by the duration cap (``truncated``). Open runs are persisted so the
catalogue can show the activity in progress, but only ended occurrences count
toward a pattern's history or become notification candidates.

Deleting a pattern deletes its episodes in the same transaction, per the
design's privacy contract; the explicit ``delete_for_pattern`` keeps that from
depending on the foreign-key action alone.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.db.repositories.base import BaseRepo, dump_json, from_row, new_id

PATTERN_STATUSES = ("candidate", "named", "ignored", "paused", "merged")
EPISODE_STATUSES = ("detected", "confirmed", "rejected")
CREATED_BY_VALUES = ("system", "user")

#: Hard upper bound for one history read; larger ``limit`` values are clamped
#: to this, so callers page by moving ``since_ms`` instead.
MAX_LIST_LIMIT = 100

_PATTERN_JSON_FIELDS = ("signature_json", "schedule_json")
_EPISODE_JSON_FIELDS = ("signals_json", "evidence_json")

#: Update whitelists. ``id`` and ``created_at`` are immutable, and
#: ``dedupe_key`` is the upsert identity, so a rerun can neither orphan a row
#: nor rename it out from under a link.
_PATTERN_UPDATABLE = (
    "name",
    "scope",
    "kind",
    "status",
    "signature_json",
    "schedule_json",
    "confidence",
    "occurrence_count",
    "first_seen_ms",
    "last_seen_ms",
    "next_expected_ms",
    "created_by",
    "notes",
)
_EPISODE_UPDATABLE = (
    "pattern_id",
    "scope",
    "kind",
    "start_ms",
    "end_ms",
    "score",
    "quality",
    "signals_json",
    "evidence_json",
    "status",
    "notified_at",
    "ended",
    "truncated",
)


def _now() -> str:
    """Return the current UTC instant as ISO-8601 text (second precision)."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _utc_iso(value: str, field: str) -> str:
    """Normalize an ISO-8601 instant to UTC with second precision.

    ``notified_at`` is compared lexicographically, so every stored value must
    share one form. A caller's offset or microsecond precision would otherwise
    make ``notified_at >= ?`` compare the wrong instants. A naive value is
    treated as UTC.

    Raises:
        ValueError: if ``value`` is not a parseable ISO-8601 instant.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be an ISO-8601 instant")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO-8601 instant") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).replace(microsecond=0).isoformat()


def _choice(value: str, allowed: Sequence[str], field: str) -> str:
    """Validate an enum-like value before it reaches the database."""
    if value not in allowed:
        raise ValueError(f"{field} must be one of: {', '.join(allowed)}")
    return value


def _values(fields: dict[str, Any], allowed: Sequence[str]) -> dict[str, Any]:
    """Validate a patch payload against a column whitelist and encode JSON.

    ``None`` is rejected for JSON columns: ``dump_json(None)`` would store the
    literal text ``null``, which ``json.loads`` returns as ``None`` and every
    reader would then have to special-case.

    Raises:
        ValueError: if a column is not updatable or a JSON value is ``None``.
    """
    values: dict[str, Any] = {}
    for column, value in fields.items():
        if column not in allowed:
            raise ValueError(f"column {column!r} is not updatable")
        if column.endswith("_json"):
            if value is None:
                raise ValueError(f"{column} must be a JSON object, not None")
            values[column] = dump_json(value)
        else:
            values[column] = value
    return values


def _require_fields(values: dict[str, Any], names: Sequence[str]) -> None:
    missing = [name for name in names if name not in values]
    if missing:
        raise ValueError(f"missing required field(s): {', '.join(missing)}")


def _assignments(values: dict[str, Any]) -> tuple[str, list[Any]]:
    """Build a ``column = ?`` SET fragment and its positional parameters."""
    clause = ", ".join(f"{column} = ?" for column in values)
    return clause, list(values.values())


@dataclass(frozen=True)
class Pattern:
    id: str
    name: str | None
    scope: str
    kind: str
    status: str
    signature_json: dict[str, Any]
    schedule_json: dict[str, Any]
    confidence: float
    occurrence_count: int
    first_seen_ms: int
    last_seen_ms: int
    next_expected_ms: int | None
    created_by: str
    notes: str
    dedupe_key: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Episode:
    id: str
    pattern_id: str | None
    scope: str
    kind: str
    start_ms: int
    end_ms: int
    score: float
    quality: float
    signals_json: dict[str, Any]
    evidence_json: dict[str, Any]
    status: str
    notified_at: str | None
    ended: bool
    truncated: bool
    dedupe_key: str
    created_at: str


class PatternRepo(BaseRepo):
    """Recurring shapes; the user names them and the matcher links episodes."""

    table = "patterns"

    def create(
        self,
        *,
        scope: str,
        kind: str,
        signature_json: dict[str, Any],
        first_seen_ms: int,
        last_seen_ms: int,
        dedupe_key: str,
        name: str | None = None,
        status: str = "candidate",
        schedule_json: dict[str, Any] | None = None,
        confidence: float = 0.5,
        occurrence_count: int = 0,
        next_expected_ms: int | None = None,
        created_by: str = "system",
        notes: str = "",
    ) -> Pattern:
        """Insert one pattern and return it.

        ``schedule_json`` defaults to an empty schedule; JSON columns never
        store the literal ``null``.

        Raises:
            ValueError: if a JSON value is ``None`` or ``status``/``created_by``
                is not a known value.
        """
        if signature_json is None:
            raise ValueError("signature_json must be a JSON object, not None")
        _choice(status, PATTERN_STATUSES, "status")
        _choice(created_by, CREATED_BY_VALUES, "created_by")
        identifier = new_id("pat")
        now = _now()
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO patterns (
                    id, name, scope, kind, status, signature_json,
                    schedule_json, confidence, occurrence_count, first_seen_ms,
                    last_seen_ms, next_expected_ms, created_by, notes,
                    dedupe_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identifier,
                    name,
                    scope,
                    kind,
                    status,
                    dump_json(signature_json),
                    dump_json(schedule_json or {}),
                    float(confidence),
                    int(occurrence_count),
                    int(first_seen_ms),
                    int(last_seen_ms),
                    next_expected_ms,
                    created_by,
                    notes,
                    dedupe_key,
                    now,
                    now,
                ),
            )
        return self.require(self.get(identifier), "pattern", identifier)

    def get(self, pattern_id: str) -> Pattern | None:
        """Fetch one pattern by id, or ``None`` when it does not exist."""
        row = self._one("SELECT * FROM patterns WHERE id = ?", (pattern_id,))
        if row is None:
            return None
        return from_row(Pattern, row, json_fields=_PATTERN_JSON_FIELDS)

    def list(
        self, status: str | None = None, scope: str | None = None
    ) -> list[Pattern]:
        """List patterns newest-seen first, optionally filtered."""
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(_choice(status, PATTERN_STATUSES, "status"))
        if scope is not None:
            clauses.append("scope = ?")
            params.append(scope)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._all(
            f"SELECT * FROM patterns{where} ORDER BY last_seen_ms DESC, id DESC",
            params,
        )
        return [
            from_row(Pattern, row, json_fields=_PATTERN_JSON_FIELDS) for row in rows
        ]

    def update(self, pattern_id: str, **fields: Any) -> Pattern:
        """Patch the supplied columns and bump ``updated_at``.

        ``None`` clears a nullable column (such as ``name``); omit a field to
        leave it unchanged.

        Raises:
            LookupError: if the pattern does not exist.
            ValueError: if a column is not updatable or an enum value is invalid.
        """
        pattern = self.require(self.get(pattern_id), "pattern", pattern_id)
        values = _values(fields, _PATTERN_UPDATABLE)
        if "status" in values:
            _choice(str(values["status"]), PATTERN_STATUSES, "status")
        if "created_by" in values:
            _choice(str(values["created_by"]), CREATED_BY_VALUES, "created_by")
        if not values:
            return pattern

        assignments, params = _assignments(values)
        params.extend([_now(), pattern_id])
        with self.write_transaction():
            self.conn.execute(
                f"UPDATE patterns SET {assignments}, updated_at = ? WHERE id = ?",
                params,
            )
        return self.require(self.get(pattern_id), "pattern", pattern_id)

    def delete(self, pattern_id: str) -> None:
        """Hard-delete a pattern; callers delete its episodes explicitly.

        Repeating the call, or naming a missing id, is a no-op success.
        """
        with self.write_transaction():
            self.conn.execute("DELETE FROM patterns WHERE id = ?", (pattern_id,))

    def upsert_candidate(self, dedupe_key: str, **fields: Any) -> Pattern:
        """Insert or refresh a candidate keyed by ``dedupe_key``.

        A rerun updates the analysis columns (signature, schedule, counts, seen
        range) but leaves the user-owned columns -- ``name``, ``status``,
        ``created_by``, and ``notes`` -- untouched, so re-clustering cannot
        rename a pattern or resurrect an ignored one. ``first_seen_ms`` keeps
        the earliest value and ``last_seen_ms`` the latest, so a rerun cannot
        drift a candidate out of the weekly-cap window.

        Raises:
            ValueError: if a required field is missing or an enum is invalid.
        """
        values = _values(fields, _PATTERN_UPDATABLE)
        _require_fields(
            values,
            ("scope", "kind", "signature_json", "first_seen_ms", "last_seen_ms"),
        )
        record: dict[str, Any] = {
            "name": None,
            "status": "candidate",
            "schedule_json": dump_json({}),
            "confidence": 0.5,
            "occurrence_count": 0,
            "next_expected_ms": None,
            "created_by": "system",
            "notes": "",
        }
        record.update(values)
        _choice(str(record["status"]), PATTERN_STATUSES, "status")
        _choice(str(record["created_by"]), CREATED_BY_VALUES, "created_by")

        identifier = new_id("pat")
        now = _now()
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO patterns (
                    id, name, scope, kind, status, signature_json,
                    schedule_json, confidence, occurrence_count, first_seen_ms,
                    last_seen_ms, next_expected_ms, created_by, notes,
                    dedupe_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dedupe_key) DO UPDATE SET
                    scope = excluded.scope,
                    kind = excluded.kind,
                    signature_json = excluded.signature_json,
                    schedule_json = excluded.schedule_json,
                    confidence = excluded.confidence,
                    occurrence_count = excluded.occurrence_count,
                    first_seen_ms = MIN(
                        patterns.first_seen_ms, excluded.first_seen_ms
                    ),
                    last_seen_ms = MAX(patterns.last_seen_ms, excluded.last_seen_ms),
                    next_expected_ms = excluded.next_expected_ms,
                    updated_at = excluded.updated_at
                """,
                (
                    identifier,
                    record["name"],
                    record["scope"],
                    record["kind"],
                    record["status"],
                    record["signature_json"],
                    record["schedule_json"],
                    float(record["confidence"]),
                    int(record["occurrence_count"]),
                    int(record["first_seen_ms"]),
                    int(record["last_seen_ms"]),
                    record["next_expected_ms"],
                    record["created_by"],
                    record["notes"],
                    dedupe_key,
                    now,
                    now,
                ),
            )
        row = self._one("SELECT * FROM patterns WHERE dedupe_key = ?", (dedupe_key,))
        pattern = (
            from_row(Pattern, row, json_fields=_PATTERN_JSON_FIELDS)
            if row is not None
            else None
        )
        return self.require(pattern, "pattern", dedupe_key)

    def count_candidates_since(self, ts_ms: int) -> int:
        """Count candidates first seen at or after ``ts_ms`` (weekly cap)."""
        value = self._scalar(
            """
            SELECT COUNT(*) FROM patterns
             WHERE status = 'candidate' AND first_seen_ms >= ?
            """,
            (int(ts_ms),),
        )
        return int(value or 0)


class EpisodeRepo(BaseRepo):
    """Detected occurrences; ``dedupe_key`` makes reruns idempotent."""

    table = "episodes"

    def create(
        self,
        *,
        scope: str,
        kind: str,
        start_ms: int,
        end_ms: int,
        signals_json: dict[str, Any],
        evidence_json: dict[str, Any],
        dedupe_key: str,
        pattern_id: str | None = None,
        score: float = 0.0,
        quality: float = 1.0,
        status: str = "detected",
        notified_at: str | None = None,
        ended: bool = True,
        truncated: bool = False,
    ) -> Episode:
        """Insert one episode and return it.

        ``ended`` defaults to true for callers that only persist completed
        occurrences; the detector passes its own flag so an open run can be
        stored without counting as history.

        Raises:
            ValueError: if a JSON value is ``None`` or ``status`` is not a
                known value.
        """
        if signals_json is None:
            raise ValueError("signals_json must be a JSON object, not None")
        if evidence_json is None:
            raise ValueError("evidence_json must be a JSON object, not None")
        if notified_at is not None:
            notified_at = _utc_iso(notified_at, "notified_at")
        _choice(status, EPISODE_STATUSES, "status")
        identifier = new_id("ep")
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO episodes (
                    id, pattern_id, scope, kind, start_ms, end_ms, score,
                    quality, signals_json, evidence_json, status, notified_at,
                    ended, truncated, dedupe_key, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identifier,
                    pattern_id,
                    scope,
                    kind,
                    int(start_ms),
                    int(end_ms),
                    float(score),
                    float(quality),
                    dump_json(signals_json),
                    dump_json(evidence_json),
                    status,
                    notified_at,
                    int(bool(ended)),
                    int(bool(truncated)),
                    dedupe_key,
                    _now(),
                ),
            )
        return self.require(self.get(identifier), "episode", identifier)

    def get(self, episode_id: str) -> Episode | None:
        """Fetch one episode by id, or ``None`` when it does not exist."""
        row = self._one("SELECT * FROM episodes WHERE id = ?", (episode_id,))
        if row is None:
            return None
        return from_row(Episode, row, json_fields=_EPISODE_JSON_FIELDS)

    def list_recent(
        self, limit: int = 100, since_ms: int | None = None
    ) -> list[Episode]:
        """List episodes newest-start first, optionally from ``since_ms``.

        ``limit`` is clamped to :data:`MAX_LIST_LIMIT` (100); a larger request
        gets 100 rows, so page with ``since_ms`` for older history.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if since_ms is not None:
            clauses.append("start_ms >= ?")
            params.append(int(since_ms))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(MAX_LIST_LIMIT, int(limit))))
        rows = self._all(
            f"""
            SELECT * FROM episodes{where}
             ORDER BY start_ms DESC, id DESC
             LIMIT ?
            """,
            params,
        )
        return [
            from_row(Episode, row, json_fields=_EPISODE_JSON_FIELDS) for row in rows
        ]

    def list_for_pattern(self, pattern_id: str, limit: int = 50) -> list[Episode]:
        """List one pattern's linked occurrences, newest first.

        ``limit`` is clamped to :data:`MAX_LIST_LIMIT` (100).
        """
        safe_limit = max(1, min(MAX_LIST_LIMIT, int(limit)))
        rows = self._all(
            """
            SELECT * FROM episodes
             WHERE pattern_id = ?
             ORDER BY start_ms DESC, id DESC
             LIMIT ?
            """,
            (pattern_id, safe_limit),
        )
        return [
            from_row(Episode, row, json_fields=_EPISODE_JSON_FIELDS) for row in rows
        ]

    def link_pattern(
        self, pattern_id: str, episode_ids: Sequence[str], *, chunk_size: int = 500
    ) -> int:
        """Link unlinked episodes to ``pattern_id`` and return the row count.

        Only rows that are still unlinked, or already point at ``pattern_id``,
        are updated. An episode linked to a different pattern -- including one
        the user merged or corrected -- is left untouched, so detection can
        safely re-run over an existing candidate without stealing occurrences.

        The whole batch runs in one transaction. Large batches are chunked only
        to keep the SQL ``IN`` list within SQLite's variable limit; the chunks
        still commit or roll back together.

        Raises:
            ValueError: if ``chunk_size`` is not positive.
        """
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        identifiers = list(dict.fromkeys(episode_ids))
        if not identifiers:
            return 0
        linked = 0
        with self.write_transaction():
            for start in range(0, len(identifiers), chunk_size):
                chunk = identifiers[start : start + chunk_size]
                placeholders = ", ".join("?" for _ in chunk)
                cursor = self.conn.execute(
                    f"UPDATE episodes SET pattern_id = ?"
                    f" WHERE id IN ({placeholders})"
                    f" AND (pattern_id IS NULL OR pattern_id = ?)",
                    (pattern_id, *chunk, pattern_id),
                )
                linked += cursor.rowcount
        return linked

    def delete_for_pattern(self, pattern_id: str) -> int:
        """Delete every episode linked to ``pattern_id`` and return the count.

        The caller pairs this with :meth:`PatternRepo.delete` inside one
        transaction, so a pattern and its occurrences cannot disappear
        separately.
        """
        with self.write_transaction():
            cursor = self.conn.execute(
                "DELETE FROM episodes WHERE pattern_id = ?", (pattern_id,)
            )
            return cursor.rowcount

    def prune_before(self, cutoff_iso: str, *, batch_size: int = 5000) -> int:
        """Delete episodes starting before ``cutoff_iso`` and return the count.

        Retention runs on the fixed ``episodes`` table only. Rows are removed in
        bounded batches, each in its own transaction, so a long prune releases
        the write lock between batches instead of blocking chat or sync writes
        for the whole delete.

        Raises:
            ValueError: if ``cutoff_iso`` is not a parseable ISO-8601 instant or
                ``batch_size`` is not positive.
        """
        cutoff = _utc_iso(cutoff_iso, "cutoff_iso")
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        cutoff_ms = int(datetime.fromisoformat(cutoff).timestamp() * 1000)

        # ``DELETE ... LIMIT`` is not available in every SQLite build, so batch
        # by a unique key selected through a limited subquery instead.
        sql = (
            "DELETE FROM episodes WHERE id IN ("
            "SELECT id FROM episodes WHERE start_ms < ? "
            "ORDER BY start_ms, id LIMIT ?)"
        )
        total = 0
        while True:
            with self.write_transaction():
                cursor = self.conn.execute(sql, (cutoff_ms, batch_size))
            deleted = cursor.rowcount
            if deleted <= 0:
                return total
            total += deleted

    def upsert(self, dedupe_key: str, **fields: Any) -> Episode:
        """Insert or refresh an episode keyed by ``dedupe_key``.

        A rerun refreshes the measured columns, including ``end_ms`` for an
        open run that keeps growing. ``status`` and ``notified_at`` are
        preserved so a confirmed episode cannot be reset to ``detected`` (and
        notified twice), and a previously linked ``pattern_id`` survives a
        rerun that omits the link. ``ended``/``truncated`` follow the new
        detection pass so a run can transition from open to complete.

        Raises:
            ValueError: if a required field is missing or ``status`` is invalid.
        """
        values = _values(fields, _EPISODE_UPDATABLE)
        _require_fields(
            values,
            ("scope", "kind", "start_ms", "end_ms", "signals_json", "evidence_json"),
        )
        record: dict[str, Any] = {
            "pattern_id": None,
            "score": 0.0,
            "quality": 1.0,
            "status": "detected",
            "notified_at": None,
            "ended": True,
            "truncated": False,
        }
        record.update(values)
        _choice(str(record["status"]), EPISODE_STATUSES, "status")
        if record["notified_at"] is not None:
            record["notified_at"] = _utc_iso(
                str(record["notified_at"]), "notified_at"
            )

        identifier = new_id("ep")
        with self.write_transaction():
            self.conn.execute(
                """
                INSERT INTO episodes (
                    id, pattern_id, scope, kind, start_ms, end_ms, score,
                    quality, signals_json, evidence_json, status, notified_at,
                    ended, truncated, dedupe_key, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dedupe_key) DO UPDATE SET
                    pattern_id = COALESCE(excluded.pattern_id, episodes.pattern_id),
                    scope = excluded.scope,
                    kind = excluded.kind,
                    start_ms = excluded.start_ms,
                    end_ms = excluded.end_ms,
                    score = excluded.score,
                    quality = excluded.quality,
                    signals_json = excluded.signals_json,
                    evidence_json = excluded.evidence_json,
                    ended = excluded.ended,
                    truncated = excluded.truncated
                """,
                (
                    identifier,
                    record["pattern_id"],
                    record["scope"],
                    record["kind"],
                    int(record["start_ms"]),
                    int(record["end_ms"]),
                    float(record["score"]),
                    float(record["quality"]),
                    record["signals_json"],
                    record["evidence_json"],
                    record["status"],
                    record["notified_at"],
                    int(bool(record["ended"])),
                    int(bool(record["truncated"])),
                    dedupe_key,
                    _now(),
                ),
            )
        row = self._one("SELECT * FROM episodes WHERE dedupe_key = ?", (dedupe_key,))
        episode = (
            from_row(Episode, row, json_fields=_EPISODE_JSON_FIELDS)
            if row is not None
            else None
        )
        return self.require(episode, "episode", dedupe_key)

    def set_status(self, episode_id: str, status: str) -> Episode:
        """Set an episode's feedback status and return it.

        Raises:
            LookupError: if the episode does not exist.
            ValueError: if ``status`` is not a known value.
        """
        _choice(status, EPISODE_STATUSES, "status")
        self.require(self.get(episode_id), "episode", episode_id)
        with self.write_transaction():
            self.conn.execute(
                "UPDATE episodes SET status = ? WHERE id = ?", (status, episode_id)
            )
        return self.require(self.get(episode_id), "episode", episode_id)

    def mark_notified(self, episode_id: str, at: str) -> None:
        """Record when the proactive note for this episode was sent.

        ``at`` is normalized to UTC with second precision so
        :meth:`count_notified_since` can compare stored values lexicographically.

        Raises:
            LookupError: if the episode does not exist.
            ValueError: if ``at`` is not a parseable ISO-8601 instant.
        """
        notified_at = _utc_iso(at, "at")
        with self.write_transaction():
            cursor = self.conn.execute(
                "UPDATE episodes SET notified_at = ? WHERE id = ?",
                (notified_at, episode_id),
            )
            if cursor.rowcount == 0:
                raise LookupError(f"episode {episode_id!r} not found")

    def count_notified_since(self, iso_ts: str) -> int:
        """Count episodes notified at or after an ISO-8601 instant (daily cap).

        The cutoff is normalized to the same UTC form used by
        :meth:`mark_notified`.

        Raises:
            ValueError: if ``iso_ts`` is not a parseable ISO-8601 instant.
        """
        cutoff = _utc_iso(iso_ts, "iso_ts")
        value = self._scalar(
            "SELECT COUNT(*) FROM episodes WHERE notified_at >= ?", (cutoff,)
        )
        return int(value or 0)


__all__ = [
    "CREATED_BY_VALUES",
    "EPISODE_STATUSES",
    "PATTERN_STATUSES",
    "Episode",
    "EpisodeRepo",
    "Pattern",
    "PatternRepo",
]
