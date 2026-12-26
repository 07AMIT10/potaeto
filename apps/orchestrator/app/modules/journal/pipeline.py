"""Journal transcription pipeline: segments -> audio -> STT -> transcript.

Pinned to the real Task-1 ``JournalRepo`` / ``JournalPaths`` contract
(``app.modules.journal.repo`` / ``app.modules.journal.storage``):

- ``repo.get_entry(entry_id)`` — unscoped pipeline form of the dual-form
  getter; returns the entry dict or ``None``.
- ``repo.list_segments(entry_id)`` — segment dicts in seq order with
  ``seq`` / ``sha256`` / ``ext`` / ``path`` fields.
- ``repo.pending_transcripts(*, limit=5, user_id=None)`` — oldest
  ``server_verified`` entries still ``pending`` transcription.
- ``repo.set_entry_media(entry_id, audio_path, thumb_path)`` — records the
  extracted audio / thumbnail paths (``None`` leaves a side unchanged).
- ``repo.mark_transcript(entry_id, text, words, model_id)`` — stores the
  transcript, upserts FTS, sets ``transcript_status="done"`` and clears
  any recorded transcript error.
- ``repo.record_transcript_error(entry_id, error)`` — records a failure
  without advancing the status (stays ``pending`` for retry).
- ``JournalPaths`` with ``entry_video_dir(entry_id, captured_at)``,
  ``segment_path(entry_id, captured_at, seq, ext)``,
  ``audio_path(entry_id)``, ``thumb_path(entry_id)`` under
  ``<db_dir>/journal``.

Paths resolution: an explicit ``paths=`` argument wins, then
``repo.paths`` when the injected repo carries one (tests), then a real
``JournalPaths`` built from the repo's journal root attribute
(``journal_dir`` / ``root`` / ``db_dir``).

Idempotency: segment immutability is enforced repo-side
(``record_segment`` rejects the same seq with a different hash), so an
entry whose ``transcript_status`` is already ``"done"`` needs no
re-processing — ``process_entry`` returns the existing result without
re-running STT.

Failure semantics: any failure before ``mark_transcript`` succeeds leaves
``transcript_status`` untouched (``pending``) with the error recorded via
``record_transcript_error`` (attempts are counted in
``journal_retry_state``; after ``JournalSettings.MAX_TRANSCRIPT_ATTEMPTS``
consecutive failures the status flips to ``failed`` with the error kept
visible, and cooldown-due ``failed`` entries are retried again). The
failure result reflects that persisted status instead of raising, and
``process_entry`` returns a non-done result dict. Thumbnail/media recording
happens *before* ``mark_transcript`` so a thumbnail failure can never
leave a partial ``done``.

Summary stage (Task 4): ``process_entry`` accepts optional injected
``provider=``/``memory_tools=`` (and ``model=``). When both are supplied
and the transcript is ``done``, the async ``summary.summarize_entry``
runs in the same call — via ``asyncio.run`` from a sync caller, or in a
dedicated thread when a loop is already running (the DB connection is
``check_same_thread=False``). ``process_entry_async`` /
``run_pending_async`` are the awaitable forms the workflow step uses.
When provider/memory tools are omitted, the summary stays ``pending``
and Tasks 1–3 behaviour is unchanged. A summary failure never un-dones
the transcript: the result carries ``summary_status="pending"`` and the
error, and the next drain retries.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.modules.journal import media
from app.modules.journal.settings import JournalSettings

logger = logging.getLogger(__name__)

_VIDEO_SUFFIXES = {".webm", ".mp4", ".mov", ".mkv", ".avi", ".m4v"}


def _model_id(stt: Any) -> str:
    model_id = getattr(stt, "model_id", None)
    if model_id:
        return str(model_id)
    model_path = getattr(stt, "model_path", "whisper")
    name = Path(str(model_path)).name
    return name.removesuffix(".bin")


def _resolve_paths(repo: Any, paths: Any | None) -> Any:
    if paths is not None:
        return paths
    candidate = getattr(repo, "paths", None)
    if candidate is not None:
        return candidate
    from app.modules.journal.storage import JournalPaths

    root = None
    for attr in ("journal_dir", "root", "db_dir"):
        root = getattr(repo, attr, None)
        if root is not None:
            break
    if root is None:
        raise RuntimeError(
            "journal pipeline: no JournalPaths available (pass paths=, "
            "repo.paths, or a repo with a journal root)"
        )
    root_path = Path(str(root))
    if root_path.name != "journal":
        root_path = root_path / "journal"
    return JournalPaths(root_path)


def _record_error(repo: Any, entry_id: str, error: str) -> Any:
    """Best-effort ``record_transcript_error`` with retry counting."""
    try:
        try:
            return repo.record_transcript_error(
                entry_id,
                error,
                max_attempts=JournalSettings.MAX_TRANSCRIPT_ATTEMPTS,
            )
        except TypeError:
            # Minimal test fakes keep their two-argument signature.
            return repo.record_transcript_error(entry_id, error)
    except Exception:  # best effort; caller already logs the failure
        logger.exception("journal pipeline: recording transcript error failed")
        return None


def _transcript_failure_result(
    entry_id: str, error: str, updated: Any
) -> dict[str, Any]:
    """Return the failure result reflecting the persisted stage status."""
    status = "pending"
    if isinstance(updated, dict) and updated.get("transcript_status") == "failed":
        status = "failed"
    return {
        "entry_id": entry_id,
        "status": status,
        "transcript_status": status,
        "skipped": False,
        "error": error,
    }


def _segment_seq(segment: dict[str, Any], index: int) -> int:
    try:
        return int(segment.get("seq", index))
    except (TypeError, ValueError):
        return index


def _resolve_segment_paths(
    segments: list[dict[str, Any]],
    entry: dict[str, Any],
    entry_id: str,
    paths: Any,
) -> list[Path]:
    captured_at = entry.get("captured_at")
    root = getattr(paths, "root", None)
    resolved: list[Path] = []
    for index, segment in enumerate(segments):
        raw = segment.get("path")
        if raw:
            path = Path(str(raw))
            if not path.is_absolute() and root is not None:
                path = Path(root) / path
            resolved.append(path)
            continue
        seq = _segment_seq(segment, index)
        ext = str(segment.get("ext") or "webm").lstrip(".")
        resolved.append(paths.segment_path(entry_id, captured_at, seq, ext))
    return resolved


def _run_summary_sync(
    entry_id: str, *, repo: Any, provider: Any, memory_tools: Any, model: Any = None
) -> dict:
    """Drive the async summary stage to completion from sync code.

    Uses ``asyncio.run`` when no loop is running here; inside a running
    loop (e.g. a sync caller invoked from the workflow step) the
    coroutine runs on its own loop in a dedicated thread and this call
    blocks until it finishes — the step already blocks on the sync
    transcription path the same way.
    """
    from app.modules.journal.summary import summarize_entry

    async def _run() -> dict:
        return await summarize_entry(
            entry_id, repo=repo, provider=provider,
            memory_tools=memory_tools, model=model,
        )

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_run())

    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            box["result"] = asyncio.run(_run())
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller thread
            box["error"] = exc

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("result") or {}


def _record_summary_error(repo: Any, entry_id: str, error: str) -> Any:
    """Best-effort ``record_summary_error`` with retry counting."""
    try:
        try:
            return repo.record_summary_error(
                entry_id,
                error,
                max_attempts=JournalSettings.MAX_SUMMARY_ATTEMPTS,
            )
        except TypeError:
            return repo.record_summary_error(entry_id, error)
    except Exception:  # best effort; caller already logs the failure
        logger.exception("journal pipeline: recording summary error failed")
        return None


def _summary_recorded_status(updated: Any) -> str:
    if isinstance(updated, dict):
        status = str(updated.get("summary_status") or "")
        if status in (
            JournalSettings.SUMMARY_PENDING,
            JournalSettings.SUMMARY_FAILED,
        ):
            return status
    return JournalSettings.SUMMARY_PENDING


def _summary_or_pending_sync(
    entry_id: str, *, repo: Any, provider: Any, memory_tools: Any, model: Any = None
) -> dict:
    """Sync summary stage that can never raise into the transcript path."""
    try:
        return _run_summary_sync(
            entry_id, repo=repo, provider=provider,
            memory_tools=memory_tools, model=model,
        )
    except Exception as exc:  # noqa: BLE001 - summary failure stays retryable
        logger.warning("journal pipeline: summary stage failed for %s: %s", entry_id, exc)
        updated = _record_summary_error(repo, entry_id, str(exc))
        return {"summary": None, "crisis_flag": False, "memory_ref": None,
                "error": str(exc),
                "summary_status": _summary_recorded_status(updated)}


def _augment_with_summary(result: dict, summary_result: dict) -> dict:
    """Fold a summarize_entry result into a process_entry result dict."""
    result["summary_status"] = (
        summary_result.get("summary_status")
        or ("done" if summary_result.get("summary") is not None else "pending")
    )
    result["crisis_flag"] = bool(summary_result.get("crisis_flag"))
    result["memory_ref"] = summary_result.get("memory_ref")
    if summary_result.get("error"):
        result["summary_error"] = str(summary_result["error"])
    return result


def process_entry(
    entry_id: str,
    *,
    stt: Any,
    repo: Any,
    paths: Any | None = None,
    provider: Any = None,
    memory_tools: Any = None,
    model: Any = None,
) -> dict:
    """Transcribe one journal entry end-to-end (idempotent).

    Assembles the entry's segments, extracts 16 kHz mono Opus audio to
    ``JournalPaths.audio_path``, runs ``stt.transcribe_with_timestamps``,
    records a thumbnail (video entries) via ``set_entry_media``, then
    stores text + words + model id via ``mark_transcript`` (which marks
    the transcript done). An already-``done`` entry returns its existing
    result without re-running STT. On any failure the entry stays
    ``pending`` (flipping to visible ``failed`` at the configured attempt
    cap) with the error recorded, and a result dict carrying ``error``
    and the persisted status is returned instead of raising.

    When ``provider`` and ``memory_tools`` are both supplied and the
    transcript is ``done`` (including the already-done path), the
    summary stage runs in the same call and the result gains
    ``summary_status`` / ``crisis_flag`` / ``memory_ref`` (plus
    ``summary_error`` on a pending summary). When either is omitted the
    summary stays ``pending``.
    """
    try:
        entry = repo.get_entry(entry_id)
    except Exception as exc:  # noqa: BLE001 - boundary: record + report, never raise
        logger.warning("journal pipeline: get_entry(%s) failed: %s", entry_id, exc)
        updated = _record_error(repo, entry_id, str(exc))
        return _transcript_failure_result(entry_id, str(exc), updated)
    if entry is None:
        error = f"journal entry not found: {entry_id}"
        updated = _record_error(repo, entry_id, error)
        return _transcript_failure_result(entry_id, error, updated)

    resolved_id = str(entry.get("id") or entry_id)
    if entry.get("transcript_status") == "done":
        result = {
            "entry_id": resolved_id,
            "status": "done",
            "skipped": True,
            "model_id": str(entry.get("transcript_model") or _model_id(stt)),
        }
        if provider is not None and memory_tools is not None:
            _augment_with_summary(
                result,
                _summary_or_pending_sync(
                    resolved_id, repo=repo, provider=provider,
                    memory_tools=memory_tools, model=model,
                ),
            )
        return result

    try:
        segments = sorted(
            repo.list_segments(resolved_id),
            key=lambda s: _segment_seq(s, 0),
        )
        if not segments:
            raise ValueError(
                f"journal entry {resolved_id} has no segments to transcribe"
            )
        model_id = _model_id(stt)

        journal_paths = _resolve_paths(repo, paths)
        segment_paths = _resolve_segment_paths(
            segments, entry, resolved_id, journal_paths
        )

        audio_out = Path(journal_paths.audio_path(resolved_id))
        media.extract_audio(segment_paths, audio_out)

        words = stt.transcribe_with_timestamps(str(audio_out))
        if not words:
            raise RuntimeError("whisper produced no words for journal entry")
        words = sorted(words, key=lambda w: (float(w["start"]), float(w["end"])))
        text = " ".join(str(w["text"]).strip() for w in words).strip()
        text = " ".join(text.split())

        thumb_out: Path | None = None
        if str(entry.get("modality") or "") != "audio_only":
            video_segment = next(
                (p for p in segment_paths if p.suffix.lower() in _VIDEO_SUFFIXES),
                None,
            )
            if video_segment is not None:
                thumb_out = Path(journal_paths.thumb_path(resolved_id))
                media.make_thumbnail(video_segment, thumb_out)

        repo.set_entry_media(
            resolved_id, str(audio_out), str(thumb_out) if thumb_out else None
        )
        repo.mark_transcript(resolved_id, text, words, model_id)
        result = {
            "entry_id": resolved_id,
            "status": "done",
            "skipped": False,
            "model_id": model_id,
            "words": len(words),
            "audio_path": str(audio_out),
            "thumb_path": str(thumb_out) if thumb_out else None,
        }
        if provider is not None and memory_tools is not None:
            _augment_with_summary(
                result,
                _summary_or_pending_sync(
                    resolved_id, repo=repo, provider=provider,
                    memory_tools=memory_tools, model=model,
                ),
            )
        return result
    except Exception as exc:  # noqa: BLE001 - failure boundary: record + return
        logger.warning(
            "journal pipeline: entry %s transcription failed: %s", resolved_id, exc
        )
        updated = _record_error(repo, resolved_id, str(exc))
        return _transcript_failure_result(resolved_id, str(exc), updated)


async def process_entry_async(
    entry_id: str,
    *,
    stt: Any,
    repo: Any,
    paths: Any | None = None,
    provider: Any = None,
    memory_tools: Any = None,
    model: Any = None,
) -> dict:
    """Awaitable form of :func:`process_entry` (used by the workflow step).

    Transcription (ffmpeg extraction + whisper-cli) is synchronous and
    CPU-heavy, so it runs in a worker thread via ``asyncio.to_thread``.
    Running it inline would freeze the asyncio event loop for the whole
    utterance, starving /v1/live and the scheduler lease heartbeat — the
    exact path that let an external watchdog restart the core mid-whisper.
    When ``provider`` and ``memory_tools`` are supplied the summary stage is
    awaited directly instead of crossing loops.
    """
    result = await asyncio.to_thread(
        process_entry, entry_id, stt=stt, repo=repo, paths=paths
    )
    if result.get("status") != "done":
        return result
    if provider is None or memory_tools is None:
        return result
    from app.modules.journal.summary import summarize_entry

    try:
        summary_result = await summarize_entry(
            str(result["entry_id"]), repo=repo, provider=provider,
            memory_tools=memory_tools, model=model,
        )
    except Exception as exc:  # noqa: BLE001 - summary failure stays retryable
        logger.warning(
            "journal pipeline: summary stage failed for %s: %s", result["entry_id"], exc
        )
        updated = _record_summary_error(repo, str(result["entry_id"]), str(exc))
        summary_result = {"summary": None, "crisis_flag": False,
                          "memory_ref": None, "error": str(exc),
                          "summary_status": _summary_recorded_status(updated)}
    return _augment_with_summary(result, summary_result)


def _retry_before() -> str:
    """Cutoff timestamp for retrying a visibly ``failed`` stage."""
    moment = datetime.now(UTC) - timedelta(
        seconds=JournalSettings.FAILED_RETRY_SECONDS
    )
    return moment.isoformat(timespec="seconds")


def _transcript_candidates(repo: Any, limit: int) -> list[dict[str, Any]]:
    """Pending transcripts first, then cooldown-due ``failed`` retries."""
    entries = list(repo.pending_transcripts(limit=limit) or [])
    remaining = limit - len(entries)
    retry = getattr(repo, "retryable_transcripts", None)
    if remaining > 0 and callable(retry):
        try:
            extra = retry(limit=remaining, retry_before=_retry_before()) or []
        except TypeError:
            extra = []
        for entry in extra:
            if (
                entry.get("id") is not None
                and entry.get("transcript_status") == "failed"
            ):
                entries.append(entry)
    return entries[:limit]


def _pending_summary_entries(repo: Any, limit: int) -> list[dict[str, Any]]:
    """Transcribed entries awaiting summary (empty for fakes w/o it)."""
    pending_summaries = getattr(repo, "pending_summaries", None)
    if not callable(pending_summaries):
        return []
    try:
        entries = pending_summaries(limit=limit) or []
    except TypeError:
        entries = pending_summaries() or []
    return [
        entry
        for entry in entries
        if entry.get("transcript_status") == "done"
        and entry.get("summary_status") == "pending"
        and entry.get("id") is not None
    ][:limit]


def _summary_candidates(repo: Any, limit: int) -> list[dict[str, Any]]:
    """Pending summaries first, then cooldown-due ``failed`` retries."""
    entries = _pending_summary_entries(repo, limit)
    remaining = limit - len(entries)
    retry = getattr(repo, "retryable_summaries", None)
    if remaining > 0 and callable(retry):
        try:
            extra = retry(limit=remaining, retry_before=_retry_before()) or []
        except TypeError:
            extra = []
        for entry in extra:
            if (
                entry.get("id") is not None
                and entry.get("transcript_status") == "done"
                and entry.get("summary_status")
                in (JournalSettings.SUMMARY_PENDING, JournalSettings.SUMMARY_FAILED)
            ):
                entries.append(entry)
    return entries[:limit]


def _drain_pending_summaries_sync(
    repo: Any, *, provider: Any, memory_tools: Any, model: Any, limit: int
) -> int:
    """Summarise already-transcribed entries left pending by earlier drains."""
    processed = 0
    for entry in _summary_candidates(repo, limit):
        summary_result = _summary_or_pending_sync(
            str(entry["id"]), repo=repo, provider=provider,
            memory_tools=memory_tools, model=model,
        )
        if summary_result.get("summary") is not None:
            processed += 1
    return processed


async def _drain_pending_summaries_async(
    repo: Any, *, provider: Any, memory_tools: Any, model: Any, limit: int
) -> int:
    from app.modules.journal.summary import summarize_entry

    processed = 0
    for entry in _summary_candidates(repo, limit):
        try:
            summary_result = await summarize_entry(
                str(entry["id"]), repo=repo, provider=provider,
                memory_tools=memory_tools, model=model,
            )
        except Exception as exc:  # noqa: BLE001 - one failure must not abort the drain
            logger.warning(
                "journal pipeline: summary drain failed for %s: %s", entry["id"], exc
            )
            _record_summary_error(repo, str(entry["id"]), str(exc))
            continue
        if summary_result.get("summary") is not None:
            processed += 1
    return processed


def run_pending(
    repo: Any,
    stt: Any,
    limit: int = 5,
    *,
    paths: Any | None = None,
    provider: Any = None,
    memory_tools: Any = None,
    model: Any = None,
) -> int:
    """Process up to ``limit`` oldest ``server_verified`` + ``pending``
    entries, followed by cooldown-due ``failed`` retries. Returns the
    number successfully completed; zero pending returns 0. Failures are
    recorded per entry and do not abort the batch.

    With ``provider``/``memory_tools`` supplied, each transcribed entry
    is also summarised in the same pass, and any already-transcribed
    entries still awaiting a summary (or due for a failed retry) are
    drained too (counted in the return value)."""
    entries = _transcript_candidates(repo, limit)
    processed = 0
    for entry in entries[:limit]:
        # Defensive re-check in case the listing raced a concurrent drain.
        if entry.get("transcript_status") not in ("pending", "failed"):
            continue
        if entry.get("state") != "server_verified":
            continue
        entry_id = entry.get("id")
        if entry_id is None:
            continue
        result = process_entry(
            str(entry_id), stt=stt, repo=repo, paths=paths,
            provider=provider, memory_tools=memory_tools, model=model,
        )
        if result.get("status") == "done":
            processed += 1
    if provider is not None and memory_tools is not None:
        processed += _drain_pending_summaries_sync(
            repo, provider=provider, memory_tools=memory_tools,
            model=model, limit=limit,
        )
    return processed


async def run_pending_async(
    repo: Any,
    stt: Any,
    limit: int = 5,
    *,
    paths: Any | None = None,
    provider: Any = None,
    memory_tools: Any = None,
    model: Any = None,
) -> int:
    """Awaitable form of :func:`run_pending` (see its docstring)."""
    entries = _transcript_candidates(repo, limit)
    processed = 0
    for entry in entries[:limit]:
        if entry.get("transcript_status") not in ("pending", "failed"):
            continue
        if entry.get("state") != "server_verified":
            continue
        entry_id = entry.get("id")
        if entry_id is None:
            continue
        result = await process_entry_async(
            str(entry_id), stt=stt, repo=repo, paths=paths,
            provider=provider, memory_tools=memory_tools, model=model,
        )
        if result.get("status") == "done":
            processed += 1
    if provider is not None and memory_tools is not None:
        processed += await _drain_pending_summaries_async(
            repo, provider=provider, memory_tools=memory_tools,
            model=model, limit=limit,
        )
    return processed
