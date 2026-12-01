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
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.db.constants import LOCAL_USER_ID
from app.db.repositories.patterns import (
    Episode,
    EpisodeRepo,
    Pattern,
    PatternRepo,
)
from app.patterns.cluster import PatternDraft, cluster_episodes
from app.patterns.detect import (
    EpisodeDraft,
    detect_episodes,
    detect_host_episodes,
)
from app.patterns.match import (
    PAUSE_CONFIDENCE,
    apply_feedback,
    score_episode,
    should_notify,
)
from app.telemetry.connection import (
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


class DetectionUnavailable(RuntimeError):
    """Raised when a detection run has no telemetry stores to read."""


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
        return self.patterns.update(pattern_id, **fields)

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
        """Delete a pattern; linked episodes keep their history unlinked.

        Raises:
            LookupError: if the pattern does not exist.
        """
        self.patterns.require(
            self.patterns.get(pattern_id), "pattern", pattern_id
        )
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
        """
        if self.telemetry_db_path is None or self.host_db_path is None:
            raise DetectionUnavailable(
                "telemetry and host stores are not configured"
            )

        now = _now_ms() if now_ms is None else int(now_ms)
        since = now - DETECTION_WINDOW_DAYS * MILLISECONDS_PER_DAY

        drafts = self._detect_drafts(since_ms=since, until_ms=now)
        stored = self._upsert_episodes(drafts)
        candidates = cluster_episodes(
            drafts,
            now_ms=now,
            window_days=DETECTION_WINDOW_DAYS,
            timezone=self.timezone,
        )
        candidate_count = self._upsert_candidates(candidates, now_ms=now)
        matched, matches = self._match_named_patterns(drafts, stored)
        notified = self._notify(matches, now_ms=now) if notify else 0
        return {
            "episodes": len(stored),
            "candidates": candidate_count,
            "matched": matched,
            "notified": notified,
        }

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
            )
        return stored

    def _upsert_candidates(
        self, candidates: Sequence[PatternDraft], *, now_ms: int
    ) -> int:
        """Persist freshly clustered candidates without touching user state.

        Only rows that are still ``candidate`` may be refreshed by detection.
        A named, paused, ignored, or merged pattern is user-owned: re-running
        clustering must not overwrite its name, status, confidence, notes, or
        occurrence count with detector output. Named patterns are kept current
        by :meth:`_match_named_patterns` instead.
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
            self.patterns.upsert_candidate(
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
        user's correction survives the next detector run.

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
                )
            matches.append((best_pattern, stored[draft.dedupe_key]))
        self._refresh_named_history(matches)
        return matched, matches

    def _refresh_named_history(
        self, matches: Sequence[tuple[Pattern, Episode]]
    ) -> None:
        """Keep named patterns' seen range/count current without touching confidence.

        Detection may not re-derive a named pattern's signature or confidence
        (the user earned those), but it can observe new occurrences. The count
        is the number of linked non-rejected episodes, never less than the
        candidate-era count the pattern was named with, so a newly named pattern
        does not appear to lose history before its episodes are linked.
        """
        grouped: dict[str, tuple[Pattern, list[Episode]]] = {}
        for pattern, episode in matches:
            existing = grouped.get(pattern.id)
            if existing is None:
                grouped[pattern.id] = (pattern, [episode])
            else:
                existing[1].append(episode)

        for pattern, episodes in grouped.values():
            row = self.db.execute(
                "SELECT COUNT(*) FROM episodes"
                " WHERE pattern_id = ? AND status != 'rejected'",
                (pattern.id,),
            ).fetchone()
            linked_count = int(row[0]) if row is not None else 0
            occurrence_count = max(int(pattern.occurrence_count), linked_count)
            last_seen_ms = max(
                int(pattern.last_seen_ms),
                max(episode.start_ms for episode in episodes),
            )
            if (
                occurrence_count != pattern.occurrence_count
                or last_seen_ms != pattern.last_seen_ms
            ):
                self.patterns.update(
                    pattern.id,
                    occurrence_count=occurrence_count,
                    last_seen_ms=last_seen_ms,
                )

    def _notify(
        self, matches: Sequence[tuple[Pattern, Episode]], *, now_ms: int
    ) -> int:
        """Deliver notes for matched occurrences that clear every gate.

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
        cap and quiet window come from settings so an operator can tune them
        without a code change.
        """
        from app.config import get_settings
        from app.patterns.notify import ProactiveNotifier

        settings = get_settings()
        return ProactiveNotifier(
            self.db,
            user_id=LOCAL_USER_ID,
            timezone=self.timezone,
            max_per_day=settings.awareness_max_notes_per_day,
            quiet_hours=settings.awareness_quiet_hours,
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
    "DetectionUnavailable",
    "PatternService",
    "pattern_summary",
]
