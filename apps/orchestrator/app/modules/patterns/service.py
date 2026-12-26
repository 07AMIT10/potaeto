"""Orchestration for the Insights awareness layer.

The service is the only place that combines the four pure building blocks:
detection reads the telemetry/host stores, clustering turns recurring episodes
into candidates, matching links new episodes to the patterns the user named, and
feedback moves confidence. The repositories own persistence, the algorithms own
their maths, and this module sequences them without duplicating either.

Detection is idempotent: episodes and candidates carry a ``dedupe_key`` and are
upserted, so a rerun refreshes measurements instead of creating duplicates.
Only ``named`` patterns are matched; candidates and ignored/paused patterns are
never notified. Missing telemetry stores are not an error for catalogue reads --
list/name/feedback work against the core database alone -- but detection needs
both stores and fails loudly when they are not configured.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.db.constants import LOCAL_USER_ID
from app.modules.patterns.repo import (
    Episode,
    EpisodeRepo,
    Pattern,
    PatternRepo,
)
from app.modules.patterns.cluster import PatternDraft, cluster_episodes
from app.modules.patterns.common import zone_or_utc
from app.modules.patterns.detect import (
    EpisodeDraft,
    detect_episodes,
    detect_host_episodes,
)
from app.modules.patterns.match import (
    PAUSE_CONFIDENCE,
    apply_feedback,
    score_episode,
    should_notify,
)
from app.modules.telemetry import (
    connect_host_readonly,
    connect_telemetry_readonly,
)

logger = logging.getLogger(__name__)

#: How much history one detection run analyses. Detection adds its own 35-minute
#: lead-in, so an onset just after the boundary still has a baseline.
DETECTION_WINDOW_DAYS = 14
MILLISECONDS_PER_DAY = 86_400_000

#: The design caps new candidates at five per rolling week. Existing candidates
#: keep refreshing; the cap only gates rows the user has never seen.
MAX_NEW_CANDIDATES_PER_WEEK = 5
CANDIDATE_CAP_WINDOW_MS = 7 * MILLISECONDS_PER_DAY

#: An episode is linked (and shown as a "possible" occurrence) from a partial
#: match; notification still requires the stricter ``should_notify`` gates.
MATCH_LINK_SCORE = 0.6

#: Only an occurrence that ended inside this window may produce a note. A
#: backlog episode (first boot, a long outage, a day with no new occurrence)
#: stays visible in the catalogue but must not arrive as "it happened today".
NOTIFY_RECENCY_MS = 15 * 60_000

#: Readable labels for the episode kinds the detector emits.
_KIND_LABELS = {
    "light_step": "light step",
    "sound_episode": "sound episode",
    "comfort_step": "comfort change",
    "pressure_change": "pressure change",
    "load_window": "load window",
    "thermal_peak": "thermal peak",
    "wifi_drop": "wifi drop",
}

#: Metric -> rollup column, for the "what else changed" correlation block.
_ROOM_METRICS: tuple[tuple[str, str], ...] = (
    ("light", "light_avg"),
    ("sound", "sound_avg"),
    ("temp", "temp_avg"),
    ("hum", "hum_avg"),
    ("press", "press_avg"),
)
_HOST_METRICS: tuple[tuple[str, str], ...] = (
    ("cpu", "cpu_pct"),
    ("cpu_temp", "cpu_temp_c"),
    ("wifi", "wifi_rssi_dbm"),
)


#: One detection run at a time per process. Detection reads two stores and can
#: touch thousands of rows; running a second scan concurrently would duplicate
#: work and race the per-episode notification claim. The lock is process-wide
#: because every request/job shares the same app database and telemetry stores.
_DETECTION_LOCK = threading.Lock()

#: The stable error text callers (tools/API) can surface to the user.
DETECTION_BUSY_MESSAGE = "detection already running"


class DetectionUnavailable(RuntimeError):
    """Raised when a detection run has no telemetry stores to read."""


class DetectionBusy(RuntimeError):
    """Raised when a detection run is already in progress in this process."""


def _now_ms() -> int:
    return int(time.time() * 1000)


def _iso_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).replace(
        microsecond=0
    ).isoformat()


def pattern_summary(pattern: Pattern) -> str:
    """Build the one-line human summary the catalogue cards display."""
    variants = (pattern.signature_json or {}).get("variants") or []
    variant = variants[0] if variants and isinstance(variants[0], dict) else {}
    schedule = pattern.schedule_json or {}
    time_of_day = variant.get("time_of_day") or {}
    median_local = time_of_day.get("median_local")

    parts = [_KIND_LABELS.get(pattern.kind, pattern.kind.replace("_", " "))]
    if isinstance(median_local, str) and median_local:
        parts.append(f"around {median_local}")
    days = schedule.get("days")
    if isinstance(days, str) and days and days != "mixed":
        parts.append(days)
    duration = schedule.get("typical_duration_min")
    if isinstance(duration, (int, float)) and duration:
        parts.append(f"~{duration:g} min")
    if pattern.occurrence_count:
        parts.append(f"seen {pattern.occurrence_count} times")
    return ", ".join(parts)


class PatternService:
    """Sequence detection, clustering, matching, and user corrections."""

    def __init__(
        self,
        db: sqlite3.Connection,
        *,
        telemetry_db_path: str | Path | None = None,
        host_db_path: str | Path | None = None,
        timezone: str | None = None,
        max_notes_per_day: int | None = None,
        quiet_hours: str | tuple[str, str] | None = None,
    ) -> None:
        self.db = db
        self.telemetry_db_path = (
            Path(telemetry_db_path).expanduser()
            if telemetry_db_path
            else None
        )
        self.host_db_path = (
            Path(host_db_path).expanduser() if host_db_path else None
        )
        # UTC by default so results do not depend on the host machine's zone.
        self.timezone = timezone or "UTC"
        # ``None`` means "read the process settings" (the historical default),
        # while an explicit value lets the API pass the app-state Settings.
        self.max_notes_per_day = max_notes_per_day
        self.quiet_hours = quiet_hours
        self.patterns = PatternRepo(db)
        self.episodes = EpisodeRepo(db)

    # -- catalogue ---------------------------------------------------------

    def list_patterns(
        self, status: str | None = None, scope: str | None = None
    ) -> list[Pattern]:
        """List patterns newest-seen first, optionally filtered."""
        return self.patterns.list(status=status, scope=scope)

    def candidates(self) -> list[Pattern]:
        """List unnamed candidates waiting for the user."""
        return self.patterns.list(status="candidate")

    def get_pattern(self, pattern_id: str) -> Pattern | None:
        """Fetch one pattern, or ``None`` when it does not exist."""
        return self.patterns.get(pattern_id)

    def get_episode(self, episode_id: str) -> Episode | None:
        """Fetch one episode, or ``None`` when it does not exist."""
        return self.episodes.get(episode_id)

    def recent_episodes(
        self, *, since_ms: int | None = None, limit: int = 50
    ) -> list[Episode]:
        """List recent episodes newest-start first."""
        return self.episodes.list_recent(limit=limit, since_ms=since_ms)

    def occurrences(self, pattern_id: str, limit: int = 50) -> list[Episode]:
        """List one pattern's linked occurrences, newest first."""
        return self.episodes.list_for_pattern(pattern_id, limit=limit)

    # -- user actions ------------------------------------------------------

    def name_pattern(
        self, pattern_id: str, name: str, notes: str = ""
    ) -> Pattern:
        """Promote a candidate to a named pattern.

        Naming is the user's signal, so a candidate restarts at confidence 0.5
        instead of inheriting detector confidence. Renaming an already-named
        pattern keeps its earned confidence.

        Raises:
            LookupError: if the pattern does not exist.
        """
        pattern = self.patterns.require(
            self.patterns.get(pattern_id), "pattern", pattern_id
        )
        fields: dict[str, Any] = {
            "name": name,
            "status": "named",
            "created_by": "user",
            "notes": notes,
        }
        if pattern.status == "candidate":
            fields["confidence"] = 0.5
        updated = self.patterns.update(pattern_id, **fields)
        # Repair occurrences clustered before candidates were linked. Naming is
        # the first moment a candidate becomes user-visible in detail, and the
        # range/scope/kind guard keeps this from touching another pattern's
        # rows. Repeating it is a no-op.
        self.link_unlinked_episodes(pattern_id)
        return updated

    def link_unlinked_episodes(self, pattern_id: str) -> int:
        """Link matching unlinked episodes to ``pattern_id`` and return the count.

        Repair path for candidates created before clustering linked its
        episodes, and a safety net for a named pattern whose rows were left
        orphaned. Only completed (``ended``, not ``truncated``), non-rejected
        episodes with the same scope/kind and a start inside the pattern's
        ``first_seen_ms..last_seen_ms`` are eligible; already linked or
        rejected rows are never touched, so a user correction survives.

        Raises:
            LookupError: if the pattern does not exist.
        """
        pattern = self.patterns.require(
            self.patterns.get(pattern_id), "pattern", pattern_id
        )
        with self.episodes.write_transaction():
            cursor = self.db.execute(
                "UPDATE episodes SET pattern_id = ?"
                " WHERE pattern_id IS NULL"
                " AND ended = 1 AND truncated = 0 AND status != 'rejected'"
                " AND scope = ? AND kind = ?"
                " AND start_ms >= ? AND start_ms <= ?",
                (
                    pattern.id,
                    pattern.scope,
                    pattern.kind,
                    int(pattern.first_seen_ms),
                    int(pattern.last_seen_ms),
                ),
            )
            return cursor.rowcount

    def update_pattern(self, pattern_id: str, **fields: Any) -> Pattern:
        """Rename, pause, ignore, or annotate a pattern.

        Raises:
            LookupError: if the pattern does not exist.
            ValueError: if a field is not updatable or an enum is invalid.
        """
        self.patterns.require(
            self.patterns.get(pattern_id), "pattern", pattern_id
        )
        return self.patterns.update(pattern_id, **fields)

    def merge_patterns(self, primary_id: str, other_id: str) -> Pattern:
        """Absorb ``other_id`` into ``primary_id``, keeping both signatures.

        The other pattern's variants are appended, its occurrences are relinked
        to the primary, and it is marked ``merged`` instead of deleted so the
        merge can be audited. Counting both occurrence totals and taking the
        outer seen range keeps the merged pattern's history honest.

        Merging is one-shot: a repeated merge would append the same variants a
        second time and double the count, so an already-merged pattern on either
        side is rejected.

        Raises:
            LookupError: if either pattern does not exist.
            ValueError: if both ids are the same or either is already merged.
        """
        if primary_id == other_id:
            raise ValueError("cannot merge a pattern into itself")
        primary = self.patterns.require(
            self.patterns.get(primary_id), "pattern", primary_id
        )
        other = self.patterns.require(
            self.patterns.get(other_id), "pattern", other_id
        )
        if primary.status == "merged":
            raise ValueError("primary pattern is already merged")
        if other.status == "merged":
            raise ValueError("pattern is already merged")
        primary_variants = list(
            (primary.signature_json or {}).get("variants") or []
        )
        other_variants = list((other.signature_json or {}).get("variants") or [])
        signature = {
            "version": (primary.signature_json or {}).get("version", 1),
            "variants": primary_variants + other_variants,
        }
        first_seen = min(primary.first_seen_ms, other.first_seen_ms)
        last_seen = max(primary.last_seen_ms, other.last_seen_ms)
        count = int(primary.occurrence_count) + int(other.occurrence_count)
        with self.patterns.write_transaction():
            self.patterns.update(
                primary_id,
                signature_json=signature,
                occurrence_count=count,
                first_seen_ms=first_seen,
                last_seen_ms=last_seen,
            )
            self.patterns.update(other_id, status="merged")
            self.db.execute(
                "UPDATE episodes SET pattern_id = ? WHERE pattern_id = ?",
                (primary_id, other_id),
            )
        return self.patterns.require(
            self.patterns.get(primary_id), "pattern", primary_id
        )

    def delete_pattern(self, pattern_id: str) -> None:
        """Delete a pattern and its linked episodes in one transaction.

        The design's privacy contract says deleting a pattern deletes its
        occurrences, so the two deletes share a transaction rather than leaving
        orphaned rows behind.

        Raises:
            LookupError: if the pattern does not exist.
        """
        self.patterns.require(
            self.patterns.get(pattern_id), "pattern", pattern_id
        )
        with self.patterns.write_transaction():
            self.episodes.delete_for_pattern(pattern_id)
            self.patterns.delete(pattern_id)

    def record_feedback(self, episode_id: str, verdict: str) -> Episode:
        """Apply a user verdict to an occurrence and its pattern's confidence.

        A confirmation adds 0.1 and a rejection subtracts it (clamped to 0-1);
        falling below the pause floor pauses the pattern, and a later
        confirmation above it resumes a paused pattern. Ignored and merged
        patterns keep their status. A candidate also keeps ``candidate`` below
        the pause floor: comments on a candidate are evidence, but only naming
        promotes it, and naming resets confidence to 0.5 anyway.

        Raises:
            LookupError: if the episode does not exist.
            ValueError: if the verdict is not ``confirmed`` or ``rejected``.
        """
        episode = self.episodes.require(
            self.episodes.get(episode_id), "episode", episode_id
        )
        updated = self.episodes.set_status(episode_id, verdict)
        if episode.pattern_id is None:
            return updated

        pattern = self.patterns.get(episode.pattern_id)
        if pattern is None:
            return updated
        confidence = apply_feedback(pattern.confidence, verdict)
        status = pattern.status
        # Only named/paused patterns participate in the pause/resume lifecycle.
        # Ignored, merged, and candidate patterns keep their user-owned status.
        if status in ("named", "paused"):
            if confidence < PAUSE_CONFIDENCE:
                status = "paused"
            elif status == "paused":
                status = "named"
        self.patterns.update(
            pattern.id, confidence=confidence, status=status
        )
        return updated

    def what_else_changed(
        self, pattern: Pattern, occurrences: Sequence[Episode]
    ) -> list[dict[str, Any]]:
        """Metrics that moved alongside the pattern's latest occurrence.

        Reads aggregated rollups/buckets, never raw sensor rows, and returns an
        empty list when the telemetry stores are absent (the catalogue must keep
        working without them).
        """
        if not occurrences:
            return []
        latest = occurrences[0]
        start_ms, end_ms = latest.start_ms, latest.end_ms
        if end_ms <= start_ms:
            end_ms = start_ms + 60_000

        if pattern.scope == "room":
            changes = self._metric_deltas(
                self.telemetry_db_path,
                table="telemetry_1m",
                time_column="bucket_ms",
                metrics=_ROOM_METRICS,
                connect=connect_telemetry_readonly,
                start_ms=start_ms,
                end_ms=end_ms,
            )
        else:
            changes = self._metric_deltas(
                self.host_db_path,
                table="host_samples",
                time_column="ts_ms",
                metrics=_HOST_METRICS,
                connect=connect_host_readonly,
                start_ms=start_ms,
                end_ms=end_ms,
            )

        own_metrics = self._signature_metrics(pattern)
        changes = [
            change for change in changes if change["metric"] not in own_metrics
        ]
        changes.sort(key=lambda change: -abs(change["delta"]))
        return changes[:5]

    # -- detection ---------------------------------------------------------

    def run_detection(
        self, now_ms: int | None = None, *, notify: bool = False
    ) -> dict[str, int]:
        """Detect, cluster, persist, and match one analysis window.

        Args:
            now_ms: Analysis end instant in epoch milliseconds; defaults to now.
            notify: Also deliver proactive notes for notify-worthy matches.

        Returns:
            Counts for episodes upserted, candidates upserted, episodes linked
            to a named pattern, and notes actually delivered.

        Persistence is per-row rather than one run-level transaction: a
        14-day scan can touch thousands of rows, and holding the app's write
        lock for the whole scan would stall chat and sync writes. Every write is
        keyed by a stable ``dedupe_key`` (or id), so a failure mid-run leaves
        the store consistent and the next run converges to the same result.

        Raises:
            DetectionUnavailable: when either telemetry store is not configured.
            DetectionBusy: when another detection run is already in progress in
                this process.
        """
        if self.telemetry_db_path is None or self.host_db_path is None:
            raise DetectionUnavailable(
                "telemetry and host stores are not configured"
            )

        # A non-blocking process-wide guard: scheduled and manual runs can
        # arrive together, and the second one should decline immediately rather
        # than queue a duplicate 14-day scan behind the first.
        if not _DETECTION_LOCK.acquire(blocking=False):
            raise DetectionBusy(DETECTION_BUSY_MESSAGE)

        try:
            now = _now_ms() if now_ms is None else int(now_ms)
            since = now - DETECTION_WINDOW_DAYS * MILLISECONDS_PER_DAY

            drafts = self._detect_drafts(since_ms=since, until_ms=now)
            stored = self._upsert_episodes(drafts)
            # Only completed episodes are recurring evidence. An open run is
            # kept in its one row for the catalogue, but it must not inflate a
            # candidate or a pattern's occurrence count while it is still in
            # progress.
            closed = [
                draft for draft in drafts if draft.ended and not draft.truncated
            ]
            candidates = cluster_episodes(
                closed,
                now_ms=now,
                window_days=DETECTION_WINDOW_DAYS,
                timezone=self.timezone,
            )
            candidate_count = self._upsert_candidates(
                candidates, stored=stored, now_ms=now
            )
            matched, matches = self._match_named_patterns(drafts, stored)
            self._refresh_named_history(now_ms=now)
            notified = self._notify(matches, now_ms=now) if notify else 0
            return {
                "episodes": len(stored),
                "candidates": candidate_count,
                "matched": matched,
                "notified": notified,
            }
        finally:
            _DETECTION_LOCK.release()

    def _detect_drafts(
        self, *, since_ms: int, until_ms: int
    ) -> list[EpisodeDraft]:
        """Read both stores read-only; a missing/corrupt store means no data."""
        drafts: list[EpisodeDraft] = []
        drafts.extend(
            self._read_store(
                self.telemetry_db_path,
                connect_telemetry_readonly,
                "telemetry",
                lambda conn: detect_episodes(
                    conn, since_ms=since_ms, until_ms=until_ms, scope="room"
                ),
            )
        )
        drafts.extend(
            self._read_store(
                self.host_db_path,
                connect_host_readonly,
                "host",
                lambda conn: detect_host_episodes(
                    conn, since_ms=since_ms, until_ms=until_ms
                ),
            )
        )
        return drafts

    @staticmethod
    def _read_store(
        path: Path | None,
        connect: Callable[[str | Path], sqlite3.Connection],
        label: str,
        detect: Callable[[sqlite3.Connection], list[EpisodeDraft]],
    ) -> list[EpisodeDraft]:
        if path is None or not path.exists():
            return []
        try:
            conn = connect(path)
        except (OSError, sqlite3.Error) as exc:
            logger.warning("patterns: cannot open %s store: %s", label, exc)
            return []
        try:
            return detect(conn)
        except (OSError, sqlite3.Error) as exc:
            # A fresh/partially built store has no rollup tables yet. Treat it
            # as "no data" rather than failing the scheduled detector run.
            logger.warning("patterns: cannot read %s store: %s", label, exc)
            return []
        finally:
            conn.close()

    def _upsert_episodes(
        self, drafts: Sequence[EpisodeDraft]
    ) -> dict[str, Episode]:
        stored: dict[str, Episode] = {}
        for draft in drafts:
            stored[draft.dedupe_key] = self.episodes.upsert(
                draft.dedupe_key,
                scope=draft.scope,
                kind=draft.kind,
                start_ms=draft.start_ms,
                end_ms=draft.end_ms,
                signals_json=draft.signals,
                evidence_json=draft.evidence,
                score=draft.score,
                quality=draft.quality,
                ended=draft.ended,
                truncated=draft.truncated,
            )
        return stored

    def _upsert_candidates(
        self,
        candidates: Sequence[PatternDraft],
        *,
        stored: dict[str, Episode],
        now_ms: int,
    ) -> int:
        """Persist freshly clustered candidates and link their occurrences.

        Only rows that are still ``candidate`` may be refreshed by detection.
        A named, paused, ignored, or merged pattern is user-owned: re-running
        clustering must not overwrite its name, status, confidence, notes, or
        occurrence count with detector output. Named patterns are kept current
        by :meth:`_match_named_patterns` instead.

        Every episode a candidate was built from is linked to that candidate so
        the user can see the evidence before naming it. The link is conditional
        on the episode being unlinked (or already on this candidate), so an
        occurrence claimed by a named pattern or corrected by the user is never
        reassigned.
        """
        existing = {
            pattern.dedupe_key: pattern for pattern in self.patterns.list()
        }
        weekly_count = self.patterns.count_candidates_since(
            now_ms - CANDIDATE_CAP_WINDOW_MS
        )
        added_new = 0
        upserted = 0
        for candidate in candidates:
            current = existing.get(candidate.dedupe_key)
            if current is not None and current.status != "candidate":
                continue
            is_new = current is None
            if (
                is_new
                and weekly_count + added_new >= MAX_NEW_CANDIDATES_PER_WEEK
            ):
                continue
            pattern = self.patterns.upsert_candidate(
                candidate.dedupe_key,
                scope=candidate.scope,
                kind=candidate.kind,
                signature_json=candidate.signature,
                schedule_json=candidate.schedule,
                confidence=candidate.confidence,
                occurrence_count=candidate.occurrence_count,
                first_seen_ms=candidate.first_seen_ms,
                last_seen_ms=candidate.last_seen_ms,
                next_expected_ms=candidate.next_expected_ms,
            )
            self.episodes.link_pattern(
                pattern.id,
                [
                    stored[draft.dedupe_key].id
                    for draft in candidate.episodes
                    if draft.dedupe_key in stored
                ],
            )
            upserted += 1
            if is_new:
                added_new += 1
        return upserted

    def _match_named_patterns(
        self,
        drafts: Sequence[EpisodeDraft],
        stored: dict[str, Episode],
    ) -> tuple[int, list[tuple[Pattern, Episode]]]:
        """Link each episode to its best named pattern, if any is close enough.

        Only ``named`` patterns participate; paused, ignored, and merged ones
        stay out of matching. A rejected occurrence is never relinked, so a
        user's correction survives the next detector run. An open or truncated
        run is not an occurrence yet: it stays persisted and can later resolve
        into the same row, but this pass neither links nor announces it.

        A previously linked episode whose score now falls below the link floor
        keeps its old ``pattern_id``: telemetry gaps can lower a score without
        the occurrence becoming a different behaviour, and unlinking would erase
        the user's history. It simply stops being a fresh match/notification.
        """
        named = self.patterns.list(status="named")
        if not named:
            return 0, []
        by_scope: dict[str, list[Pattern]] = {}
        for pattern in named:
            by_scope.setdefault(pattern.scope, []).append(pattern)

        matched = 0
        matches: list[tuple[Pattern, Episode]] = []
        for draft in drafts:
            if not draft.ended or draft.truncated:
                continue
            episode = stored.get(draft.dedupe_key)
            if episode is None or episode.status == "rejected":
                continue
            best_pattern: Pattern | None = None
            best_score = 0.0
            for pattern in by_scope.get(draft.scope, ()):
                try:
                    score = float(
                        score_episode(
                            pattern, draft, timezone=self.timezone
                        )
                    )
                except (TypeError, ValueError):
                    continue
                if score > best_score:
                    best_pattern, best_score = pattern, score
            if best_pattern is None or best_score < MATCH_LINK_SCORE:
                continue
            matched += 1
            if (
                episode.pattern_id != best_pattern.id
                or abs(episode.score - best_score) > 1e-9
            ):
                stored[draft.dedupe_key] = self.episodes.upsert(
                    draft.dedupe_key,
                    pattern_id=best_pattern.id,
                    scope=draft.scope,
                    kind=draft.kind,
                    start_ms=draft.start_ms,
                    end_ms=draft.end_ms,
                    signals_json=draft.signals,
                    evidence_json=draft.evidence,
                    score=best_score,
                    quality=draft.quality,
                    ended=draft.ended,
                    truncated=draft.truncated,
                )
            matches.append((best_pattern, stored[draft.dedupe_key]))
        return matched, matches

    def _refresh_named_history(self, *, now_ms: int) -> None:
        """Recompute every named pattern's history from its linked episodes.

        Detection may not re-derive a named pattern's signature or confidence
        (the user earned those), but it can observe occurrences. Only linked
        episodes that actually ended count; an open or duration-capped run rows
        in the catalogue without inflating the total. The pass runs for every
        named pattern, not only ones matched this time, so ``next_expected_ms``
        advances even on a day with no new occurrence.
        """
        for pattern in self.patterns.list(status="named"):
            row = self.db.execute(
                "SELECT COUNT(*), MAX(start_ms) FROM episodes"
                " WHERE pattern_id = ? AND status != 'rejected'"
                " AND ended = 1 AND truncated = 0",
                (pattern.id,),
            ).fetchone()
            linked_count = int(row[0] or 0) if row is not None else 0
            linked_last_ms = (
                int(row[1]) if row is not None and row[1] is not None else 0
            )
            last_seen_ms = max(int(pattern.last_seen_ms), linked_last_ms)
            next_expected_ms = self._next_expected_for(pattern, now_ms=now_ms)
            if (
                linked_count != pattern.occurrence_count
                or last_seen_ms != pattern.last_seen_ms
                or next_expected_ms != pattern.next_expected_ms
            ):
                self.patterns.update(
                    pattern.id,
                    occurrence_count=linked_count,
                    last_seen_ms=last_seen_ms,
                    next_expected_ms=next_expected_ms,
                )

    def _next_expected_for(self, pattern: Pattern, *, now_ms: int) -> int | None:
        """Next occurrence of the pattern's stored local time-of-day.

        The schedule and signature are the source of truth the user named, so
        this recomputes from them instead of carrying a stale value forward.
        A pattern without a parseable ``median_local`` keeps its old value.
        """
        variants = (pattern.signature_json or {}).get("variants") or []
        variant = variants[0] if variants and isinstance(variants[0], dict) else {}
        time_of_day = variant.get("time_of_day") or {}
        median_local = time_of_day.get("median_local")
        if not isinstance(median_local, str) or not median_local:
            return pattern.next_expected_ms
        hour_text, _, minute_text = median_local.partition(":")
        try:
            hour, minute = int(hour_text), int(minute_text or 0)
        except ValueError:
            return pattern.next_expected_ms
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return pattern.next_expected_ms

        zone_name = (pattern.schedule_json or {}).get("timezone") or self.timezone
        zone = zone_or_utc(zone_name if isinstance(zone_name, str) else None)
        now_local = datetime.fromtimestamp(now_ms / 1000, tz=zone)
        candidate = now_local.replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        if candidate.timestamp() * 1000 <= now_ms:
            candidate += timedelta(days=1)
        return round(candidate.timestamp() * 1000)

    def _notify(
        self, matches: Sequence[tuple[Pattern, Episode]], *, now_ms: int
    ) -> int:
        """Deliver notes for matched occurrences that clear every gate.

        An occurrence must have actually ended and ended recently. Without the
        recency window, the first run after a naming (or a long outage) would
        announce a backlog entry from days ago as if it just happened.

        Claiming happens before delivery with a conditional update, so two
        detection runs that overlap in time (or see the same episode twice)
        cannot both send: only the run whose ``UPDATE ... WHERE notified_at IS
        NULL`` affects a row calls the notifier. A notifier that declines (quiet
        hours, daily cap) releases the claim so a later run can retry.
        """
        notifier = self._build_notifier()
        if notifier is None:
            return 0

        unique: dict[str, tuple[Pattern, Episode]] = {}
        for pattern, episode in matches:
            unique.setdefault(episode.id, (pattern, episode))

        claimed_at = _iso_utc(now_ms)
        # Gates and the claim both describe the analysis instant, not the
        # wall-clock instant the run happens to execute at. This keeps a
        # scheduled run deterministic when a caller passes an explicit
        # ``now_ms`` (and stops a 21:00 note from being suppressed because the
        # worker happened to run at 22:05).
        moment = datetime.fromtimestamp(now_ms / 1000, tz=UTC)
        notified = 0
        # Newest first: one run can match many historical occurrences (first
        # boot, a telemetry backfill, or a long outage), and the one-note-per-
        # pattern-per-day gate means only the first is announced. Announce the
        # most recent occurrence, not the oldest one in the backlog.
        ordered = sorted(
            unique.values(), key=lambda item: item[1].start_ms, reverse=True
        )
        for pattern, episode in ordered:
            if episode.status == "rejected":
                continue
            if not episode.ended or episode.truncated:
                continue
            if episode.end_ms < now_ms - NOTIFY_RECENCY_MS:
                continue
            if not should_notify(
                episode.score, episode.quality, pattern.confidence
            ):
                continue
            if not self._claim_notification(episode.id, claimed_at):
                continue
            try:
                message = notifier.notify(pattern, episode, now=moment)
            except Exception:
                self._release_notification(episode.id, claimed_at)
                raise
            if message is None:
                self._release_notification(episode.id, claimed_at)
                continue
            notified += 1
        return notified

    def _claim_notification(self, episode_id: str, at: str) -> bool:
        """Atomically mark an episode notified if nobody else has."""
        with self.episodes.write_transaction():
            cursor = self.db.execute(
                "UPDATE episodes SET notified_at = ?"
                " WHERE id = ? AND notified_at IS NULL",
                (at, episode_id),
            )
            return cursor.rowcount == 1

    def _release_notification(self, episode_id: str, at: str) -> None:
        """Undo a claim when no note was actually sent."""
        with self.episodes.write_transaction():
            self.db.execute(
                "UPDATE episodes SET notified_at = NULL"
                " WHERE id = ? AND notified_at = ?",
                (episode_id, at),
            )

    def _build_notifier(self) -> Any | None:
        """Build the proactive notifier bound to the local owner.

        The claim in :meth:`_notify` is still the single delivery authority: the
        notifier only fills the message and records the final instant. The note
        cap and quiet window are explicit service configuration when supplied
        (the API passes the app-state Settings); direct callers fall back to the
        process settings.
        """
        from app.config import get_settings
        from app.modules.patterns.notify import ProactiveNotifier

        max_per_day = self.max_notes_per_day
        quiet_hours = self.quiet_hours
        if max_per_day is None or quiet_hours is None:
            settings = get_settings()
            if max_per_day is None:
                max_per_day = settings.awareness_max_notes_per_day
            if quiet_hours is None:
                quiet_hours = settings.awareness_quiet_hours
        return ProactiveNotifier(
            self.db,
            user_id=LOCAL_USER_ID,
            timezone=self.timezone,
            max_per_day=max_per_day,
            quiet_hours=quiet_hours,
        )

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _signature_metrics(pattern: Pattern) -> set[str]:
        metrics: set[str] = set()
        for variant in (pattern.signature_json or {}).get("variants") or []:
            if not isinstance(variant, dict):
                continue
            for signal in variant.get("signals") or []:
                if isinstance(signal, dict) and signal.get("metric"):
                    metrics.add(str(signal["metric"]))
        return metrics

    @staticmethod
    def _metric_deltas(
        path: Path | None,
        *,
        table: str,
        time_column: str,
        metrics: Sequence[tuple[str, str]],
        connect: Callable[[str | Path], sqlite3.Connection],
        start_ms: int,
        end_ms: int,
    ) -> list[dict[str, Any]]:
        """First-to-last delta per metric inside ``[start_ms, end_ms)``."""
        if path is None or not path.exists():
            return []
        columns = [column for _metric, column in metrics]
        try:
            conn = connect(path)
        except (OSError, sqlite3.Error):
            return []
        try:
            rows = conn.execute(
                f"SELECT {time_column}, {', '.join(columns)} FROM {table}"
                f" WHERE {time_column} >= ? AND {time_column} < ?"
                f" ORDER BY {time_column}",
                (int(start_ms), int(end_ms)),
            ).fetchall()
        except (OSError, sqlite3.Error):
            return []
        finally:
            conn.close()

        minutes = max(1, round((end_ms - start_ms) / 60_000))
        window = f"{minutes} min"
        changes: list[dict[str, Any]] = []
        for position, (metric, _column) in enumerate(metrics, start=1):
            values = [
                float(row[position])
                for row in rows
                if row[position] is not None
            ]
            if len(values) < 2:
                continue
            delta = values[-1] - values[0]
            if abs(delta) < 1e-9:
                continue
            changes.append(
                {
                    "metric": metric,
                    "delta": round(delta, 4),
                    "window": window,
                }
            )
        return changes


__all__ = [
    "DETECTION_BUSY_MESSAGE",
    "DetectionBusy",
    "DetectionUnavailable",
    "PatternService",
    "pattern_summary",
]
