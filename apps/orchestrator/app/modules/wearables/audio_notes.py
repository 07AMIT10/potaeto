"""Background Whisper transcription and Notes integration for watch voice notes.

Watch voice notes are uploaded as 16 kHz mono PCM16 WAV clips (up to 120 s per
segment) and optionally grouped by ``chain_id`` + ``part_index`` for seamless
multi-segment recordings. Transcription runs off the FastAPI event loop via
:func:`run_background_audio_transcription` / :func:`transcribe_clip_job`,
reusing :class:`app.modules.voice.stt.WhisperStt` and persisting retry state on
``wearable_audio_clips``.

Non-empty transcripts are materialized idempotently into the user's Notes
section (:class:`NoteRepo`) with ``source="voice"``, ``anchor_type="audio"``,
and ``anchor_id=(chain_id or clip_id)``. All segments in a chain share one
Note ordered by ``part_index ASC``.
"""

from __future__ import annotations

import inspect
import logging
import os
import sqlite3
import threading
import weakref
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.db.repositories.base import fetch_all, transaction
from app.modules.notes import NoteRepo
from app.modules.wearables.repo import WearableAudioRepo

logger = logging.getLogger(__name__)

MAX_TRANSCRIPT_ATTEMPTS = 3
MAX_ATTEMPTS = MAX_TRANSCRIPT_ATTEMPTS

# 2025-01-01T00:00:00Z — anything earlier indicates an unsynced watch RTC.
MIN_VALID_CAPTURED_UTC_MS = 1_735_689_600_000
# Timestamps further than this in the future are rejected as a broken clock.
MAX_FUTURE_CAPTURED_SKEW_MS = 24 * 60 * 60 * 1000

WATCH_NOTE_TAGS = ("watch", "voice-note")

# Serialize Whisper process launches across concurrent note uploads. A sync
# burst can upload many clips at once; without a cap each background task would
# spawn its own whisper-cli process. Override with
# ``POTAETO_WEARABLE_STT_CONCURRENCY`` (default 1).
DEFAULT_STT_CONCURRENCY = 1
_STT_SEMAPHORE_GUARD = threading.Lock()
_STT_SEMAPHORE: threading.BoundedSemaphore | None = None
_STT_SEMAPHORE_LIMIT: int | None = None

_LOCKS_GUARD = threading.Lock()
# Weak entries: the lock stays alive only while a thread is using/waiting on
# it, so per-clip/per-chain dicts cannot grow without bound over the process
# lifetime.
_CLIP_LOCKS: weakref.WeakValueDictionary[str, threading.Lock] = (
    weakref.WeakValueDictionary()
)
_CHAIN_LOCKS: weakref.WeakValueDictionary[tuple[str, str], threading.Lock] = (
    weakref.WeakValueDictionary()
)


def _resolve_stt_concurrency() -> int:
    raw = os.environ.get("POTAETO_WEARABLE_STT_CONCURRENCY")
    if raw is not None and raw.strip():
        try:
            value = int(raw.strip())
        except ValueError:
            logger.warning(
                "Ignoring invalid POTAETO_WEARABLE_STT_CONCURRENCY=%r", raw
            )
        else:
            if value >= 1:
                return value
            logger.warning(
                "Ignoring invalid POTAETO_WEARABLE_STT_CONCURRENCY=%r", raw
            )
    return DEFAULT_STT_CONCURRENCY


def _stt_semaphore() -> threading.BoundedSemaphore:
    global _STT_SEMAPHORE, _STT_SEMAPHORE_LIMIT
    limit = _resolve_stt_concurrency()
    with _STT_SEMAPHORE_GUARD:
        if _STT_SEMAPHORE is None or _STT_SEMAPHORE_LIMIT != limit:
            _STT_SEMAPHORE = threading.BoundedSemaphore(limit)
            _STT_SEMAPHORE_LIMIT = limit
        return _STT_SEMAPHORE


def _accepts_raise_on_error(func: Any) -> bool:
    """Whether ``func`` accepts ``raise_on_error=`` (strict STT mode)."""
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        p.name == "raise_on_error" or p.kind == inspect.Parameter.VAR_KEYWORD
        for p in params
    )


def _run_stt(runner: Any, audio_path: str) -> str:
    """Invoke STT under the shared concurrency cap, preferring strict mode."""
    transcribe = runner.transcribe
    with _stt_semaphore():
        if _accepts_raise_on_error(transcribe):
            return transcribe(audio_path, raise_on_error=True)
        return transcribe(audio_path)


def _clip_lock(clip_id: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _CLIP_LOCKS.get(clip_id)
        if lock is None:
            lock = threading.Lock()
            _CLIP_LOCKS[clip_id] = lock
        return lock


def _chain_lock(user_id: str, chain_key: str) -> threading.Lock:
    key = (user_id, chain_key)
    with _LOCKS_GUARD:
        lock = _CHAIN_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CHAIN_LOCKS[key] = lock
        return lock


def _default_stt() -> Any:
    """Resolve the shared WhisperStt runner."""
    try:
        from app.modules.voice import get_stt

        return get_stt()
    except Exception:  # noqa: BLE001 - pragma: no cover - defensive fallback
        from app.modules.voice import WhisperStt

        model_path = os.getenv("POTAETO_WHISPER_MODEL", "models/ggml-base.en.bin")
        return WhisperStt(model_path=model_path)


def _resolve_stt(
    *,
    stt: Any = None,
    stt_factory: Callable[[], Any] | None = None,
) -> Any:
    if stt is not None:
        return stt
    if stt_factory is not None:
        return stt_factory()
    return _default_stt()


def _parse_iso_utc(value: str | None) -> datetime:
    if value:
        try:
            dt = datetime.fromisoformat(value)
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def resolve_captured_at(clip: dict[str, Any]) -> str:
    """Derive ISO-8601 UTC captured_at from captured_utc_ms if valid, else created_at."""
    clock_source = str(clip.get("clock_source") or "").strip().lower()
    raw_ms = clip.get("captured_utc_ms")
    if (
        clock_source != "untrusted"
        and raw_ms is not None
        and not isinstance(raw_ms, bool)
    ):
        try:
            ms = int(raw_ms)
        except (TypeError, ValueError):
            ms = 0
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        if (
            MIN_VALID_CAPTURED_UTC_MS <= ms <= now_ms + MAX_FUTURE_CAPTURED_SKEW_MS
        ):
            try:
                return datetime.fromtimestamp(ms / 1000.0, tz=UTC).isoformat(
                    timespec="seconds"
                )
            except (OverflowError, OSError, ValueError):
                pass
    created_at = str(clip.get("created_at") or "").strip()
    return created_at or datetime.now(UTC).isoformat(timespec="seconds")


def format_note_title(captured_at: str) -> str:
    """Format a clean human-readable title for a watch voice note."""
    dt = _parse_iso_utc(captured_at)
    return f"Watch Voice Note · {dt.strftime('%Y-%m-%d %H:%M')} UTC"


def build_note_body(clips: list[dict[str, Any]]) -> str:
    """Build markdown metadata and download links for all segments in a chain."""
    total_sec = (
        sum(max(0, int(c.get("duration_ms") or 0)) for c in clips) / 1000.0
    )
    count = len(clips)
    lines = [
        f"Watch voice note ({count} segment{'s' if count != 1 else ''}, {total_sec:.1f}s total)"
    ]
    session_id = next((c.get("session_id") for c in clips if c.get("session_id")), None)
    if session_id:
        lines.append(f"Session: `{session_id}`")
    for clip in clips:
        part_num = int(clip.get("part_index") or 0) + 1
        dur_sec = max(0, int(clip.get("duration_ms") or 0)) / 1000.0
        rate = int(clip.get("sample_rate") or 16_000)
        lines.append(
            f"- Part {part_num}: /v1/wearables/audio/{clip['id']}.wav ({dur_sec:.1f}s, {rate} Hz)"
        )
    return "\n".join(lines)


def _upsert_note_for_clips(
    db: sqlite3.Connection,
    *,
    user_id: str,
    anchor_id: str,
    clips: list[dict[str, Any]],
) -> str | None:
    """Create or update one cohesive Note for the transcribed segments in a chain."""
    if not clips:
        return None
    non_empty = [
        str(c.get("transcript_text") or "").strip()
        for c in clips
        if str(c.get("transcript_text") or "").strip()
    ]
    if not non_empty:
        # Never create empty draft noise when all transcribed parts are silence.
        return None

    quote = " ".join(non_empty)
    captured_at = resolve_captured_at(clips[0])
    title = format_note_title(captured_at)
    body = build_note_body(clips)
    tags = list(WATCH_NOTE_TAGS)
    if any(c.get("clock_source") == "untrusted" for c in clips):
        tags.append("clock-approx")

    note_repo = NoteRepo(db)
    existing = None
    existing_note_id = next((c.get("note_id") for c in clips if c.get("note_id")), None)
    if existing_note_id:
        try:
            candidate = note_repo.get(user_id, str(existing_note_id))
            if candidate.status != "archived":
                existing = candidate
        except LookupError:
            existing = None
    if existing is None:
        anchored = note_repo.list_for_anchor(user_id, "audio", anchor_id, limit=1)
        if anchored:
            existing = anchored[0]

    if existing is not None:
        if existing.status == "confirmed":
            # Confirmed notes are user-curated: never rewrite their content
            # when a later chain segment finishes; only ensure clip linkage.
            note = existing
        else:
            note = note_repo.update(
                user_id,
                existing.id,
                title=title,
                quote=quote,
                body=body,
                tags=tags,
                anchor_type="audio",
                anchor_id=anchor_id,
                anchor_label="Watch Voice Note",
            )
            if note.captured_at != captured_at:
                # Out-of-order arrival can create the note from a later segment;
                # keep captured_at anchored to the chain's first segment.
                with transaction(db):
                    db.execute(
                        "UPDATE notes SET captured_at = ? "
                        "WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
                        (captured_at, note.id, user_id),
                    )
    else:
        note = note_repo.create_draft(
            user_id,
            quote=quote,
            title=title,
            body=body,
            source="voice",
            anchor_type="audio",
            anchor_id=anchor_id,
            anchor_label="Watch Voice Note",
            tags=tags,
            captured_at=captured_at,
        )

    chain_id = clips[0].get("chain_id")
    WearableAudioRepo(db).attach_note_id(
        user_id,
        note.id,
        chain_id=str(chain_id) if chain_id else None,
        clip_id=None if chain_id else str(clips[0]["id"]),
    )
    return note.id


def transcribe_clip_job(
    db: sqlite3.Connection,
    store: Any,
    *,
    clip_id: str,
    user_id: str,
    stt: Any = None,
    stt_factory: Callable[[], Any] | None = None,
    max_attempts: int = MAX_TRANSCRIPT_ATTEMPTS,
) -> dict[str, Any]:
    """Synchronously transcribe one clip and create/update its Note.

    Designed to run inside a worker thread. Never raises unhandled exceptions.
    """
    try:
        with _clip_lock(clip_id):
            audio_repo = WearableAudioRepo(db)
            clip = audio_repo.get(clip_id, user_id)
            if clip is None:
                return {"clip_id": clip_id, "status": "skipped", "reason": "not_found"}

            if clip["transcript_status"] == "done":
                note_id = clip.get("note_id")
                if note_id is None and str(clip.get("transcript_text") or "").strip():
                    # Heal a prior run that stored the transcript but crashed
                    # before materializing its Note. Idempotent by anchor.
                    chain_id = clip.get("chain_id")
                    anchor_id = str(chain_id or clip_id)
                    with _chain_lock(user_id, anchor_id):
                        clips = (
                            audio_repo.list_by_chain(user_id, str(chain_id))
                            if chain_id
                            else [clip]
                        )
                        note_id = _upsert_note_for_clips(
                            db, user_id=user_id, anchor_id=anchor_id, clips=clips
                        )
                return {
                    "clip_id": clip_id,
                    "status": "done",
                    "transcript_text": clip.get("transcript_text") or "",
                    "note_id": note_id,
                    "skipped": True,
                }

            claimed = audio_repo.mark_transcript_processing(clip_id, user_id)
            if claimed is None:
                return {
                    "clip_id": clip_id,
                    "status": clip["transcript_status"],
                    "note_id": clip.get("note_id"),
                    "skipped": True,
                }

            root = store.root_dir.resolve()
            audio_path = (store.root_dir / str(claimed["rel_path"])).resolve()
            if not audio_path.is_file() or not audio_path.is_relative_to(root):
                updated = audio_repo.mark_transcript_failed(
                    clip_id,
                    user_id,
                    error="audio file missing",
                    max_attempts=max_attempts,
                )
                return {
                    "clip_id": clip_id,
                    "status": updated["transcript_status"],
                    "error": updated["transcript_error"],
                    "note_id": updated.get("note_id"),
                }

            try:
                runner = _resolve_stt(stt=stt, stt_factory=stt_factory)
                raw_text = _run_stt(runner, str(audio_path))
            except Exception as exc:  # noqa: BLE001 - persist error state for retry
                logger.warning(
                    "wearables audio transcription failed for %s: %s", clip_id, exc
                )
                updated = audio_repo.mark_transcript_failed(
                    clip_id,
                    user_id,
                    error=str(exc) or exc.__class__.__name__,
                    max_attempts=max_attempts,
                )
                return {
                    "clip_id": clip_id,
                    "status": updated["transcript_status"],
                    "error": updated["transcript_error"],
                    "note_id": updated.get("note_id"),
                }

            clean_text = str(raw_text or "").strip()
            updated = audio_repo.mark_transcript_done(
                clip_id, user_id, transcript_text=clean_text
            )

            chain_id = updated.get("chain_id")
            anchor_id = str(chain_id or clip_id)
            with _chain_lock(user_id, anchor_id):
                clips = (
                    audio_repo.list_by_chain(user_id, str(chain_id))
                    if chain_id
                    else [updated]
                )
                note_id = _upsert_note_for_clips(
                    db, user_id=user_id, anchor_id=anchor_id, clips=clips
                )

            return {
                "clip_id": clip_id,
                "status": "done",
                "transcript_text": clean_text,
                "note_id": note_id,
            }
    except Exception as exc:
        logger.exception(
            "wearables audio transcription job crashed for %s", clip_id
        )
        return {"clip_id": clip_id, "status": "error", "error": str(exc)}


def drain_pending_audio_notes(
    db: sqlite3.Connection,
    store: Any,
    *,
    user_id: str | None = None,
    limit: int = 20,
    stt: Any = None,
    stt_factory: Callable[[], Any] | None = None,
    max_attempts: int = MAX_TRANSCRIPT_ATTEMPTS,
) -> dict[str, Any]:
    """Process queued pending watch voice notes in creation order."""
    repo = WearableAudioRepo(db)
    pending = repo.list_pending_transcriptions(
        user_id=user_id, limit=limit, max_attempts=max_attempts
    )
    results: list[dict[str, Any]] = []
    done_count = 0
    failed_count = 0
    pending_count = 0
    for clip in pending:
        res = transcribe_clip_job(
            db,
            store,
            clip_id=str(clip["id"]),
            user_id=str(clip["user_id"]),
            stt=stt,
            stt_factory=stt_factory,
            max_attempts=max_attempts,
        )
        results.append(res)
        st = res.get("status")
        if st == "done":
            done_count += 1
        elif st == "failed":
            failed_count += 1
        elif st == "pending":
            pending_count += 1
    return {
        "processed": len(results),
        "done": done_count,
        "failed": failed_count,
        "pending": pending_count,
        "results": results,
    }


def _db_file_path(db: sqlite3.Connection) -> str | None:
    try:
        rows = fetch_all(db, "PRAGMA database_list", ())
    except sqlite3.Error:
        return None
    for row in rows:
        if row[1] == "main" and row[2]:
            return str(row[2])
    return None


def run_background_audio_transcription(
    db: sqlite3.Connection,
    store: Any,
    *,
    clip_id: str,
    user_id: str,
    stt: Any = None,
    stt_factory: Callable[[], Any] | None = None,
    max_attempts: int = MAX_TRANSCRIPT_ATTEMPTS,
) -> dict[str, Any]:
    """Run clip transcription on a fresh connection when DB is file-backed."""
    try:
        file_path = _db_file_path(db)
        if file_path:
            from app.db.connection import connect_db

            conn = connect_db(file_path)
            try:
                return transcribe_clip_job(
                    conn,
                    store,
                    clip_id=clip_id,
                    user_id=user_id,
                    stt=stt,
                    stt_factory=stt_factory,
                    max_attempts=max_attempts,
                )
            finally:
                conn.close()
        return transcribe_clip_job(
            db,
            store,
            clip_id=clip_id,
            user_id=user_id,
            stt=stt,
            stt_factory=stt_factory,
            max_attempts=max_attempts,
        )
    except Exception as exc:
        logger.exception(
            "wearables audio background runner crashed for %s", clip_id
        )
        return {"clip_id": clip_id, "status": "error", "error": str(exc)}


def run_background_audio_drain(
    db: sqlite3.Connection,
    store: Any,
    *,
    user_id: str | None = None,
    limit: int = 20,
    stt: Any = None,
    stt_factory: Callable[[], Any] | None = None,
    max_attempts: int = MAX_TRANSCRIPT_ATTEMPTS,
) -> dict[str, Any] | None:
    """Run one pending-transcription drain pass on a fresh connection.

    Returns ``None`` when the database is not file-backed (in-memory tests and
    one-off runs) or when the pass fails. Safe to call repeatedly from a
    periodic background loop; failures are logged and never raised.
    """
    try:
        file_path = _db_file_path(db)
        if not file_path:
            return None
        from app.db.connection import connect_db

        conn = connect_db(file_path)
        try:
            return drain_pending_audio_notes(
                conn,
                store,
                user_id=user_id,
                limit=limit,
                stt=stt,
                stt_factory=stt_factory,
                max_attempts=max_attempts,
            )
        finally:
            conn.close()
    except Exception:
        logger.exception("wearables audio background drain failed")
        return None
