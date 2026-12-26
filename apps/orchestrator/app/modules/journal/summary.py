"""Journal entry summarisation: transcript text -> summary -> memory.

The provider receives transcript text only, never media. A parsed
summary is ``{facts, people, open_loops, verbatim_quote, mood_language,
crisis_flag}``. Crisis rules are enforced server-side after parsing
(spec §8.1/§10.10, leak-safe by construction): crisis is
``provider_flag OR server_scan(transcript)`` — the provider flag is
never trusted alone. On crisis the verbatim quote is dropped, **no
memory is written at all** (``memory_ref=None``) regardless of scan
misses, and the stored summary retains only items that do not overlap
any crisis transcript sentence (all token counts checked; unsure
items are dropped) before being persisted via ``mark_summary``.

Failures (provider unreachable, invalid JSON, memory write failure)
leave ``summary_status="pending"`` with the error recorded via
``repo.record_summary_error`` (attempts are counted in
``journal_retry_state``; after ``JournalSettings.MAX_SUMMARY_ATTEMPTS``
consecutive failures the status flips to visible ``failed`` with the
error kept, and cooldown-due failures are retried by later sweeps) so a
later drain can retry; no memory is written on a provider/parse failure.
``mark_summary`` (Task 1) persists the summary, upserts the FTS summary
side, sets the flag, and clears retry state.
"""

from __future__ import annotations

import inspect
import json
import logging
import re
from typing import Any

from app.modules.journal.llm import complete_text
from app.modules.journal.settings import JournalSettings

logger = logging.getLogger(__name__)

_SELF = r"(?:myself|herself|himself|themselves|yourself)"
_POSSESSIVE = r"(?:my|her|his|their|your)"
# Broad server-side crisis patterns over the RAW transcript (and, as a
# second layer, over summary items). Paraphrase variants are included
# deliberately: "take her own life", "end her life", "plans to die",
# "want to disappear", … must scan positive even though they share no
# word with a canonical phrase list. False positives here only cost a
# memory write (the entry is still flagged/done); false negatives are
# backstopped by the no-memory-on-crisis rule plus sentence grounding.
_CRISIS_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"suicid",
        r"self[-\s]?harm",
        rf"\b(?:kill|killing|hurt|hurting|harm|harming|shoot|cut|cutting)\s+{_SELF}\b",
        rf"\b(?:take|taken|takes|taking|took)\s+(?:{_POSSESSIVE}\s+)?(?:own\s+)?life\b",
        r"\bown\s+life\b",
        rf"\b(?:end|ends|ending|ended)\s+(?:{_POSSESSIVE}|it)\s+(?:life|all)\b",
        r"\b(?:want|wants|wanted|wanting|plan|plans|planned|planning|intend|intends|thinking)\b[^.!?]{0,40}\b(?:die|disappear)\b",
        r"\bdie\s+tonight\b",
        r"\bno\s+reason\s+(?:to\s+live|for\s+living)\b",
        r"\bdon'?t\s+want\s+to\s+(?:live|be\s+here|be\s+alive)\b",
        r"\bdo\s+not\s+want\s+to\s+(?:live|be\s+here|be\s+alive)\b",
        r"\bbetter\s+off\s+dead\b",
        r"\boverdos",
    )
)

_TOKEN_RE = re.compile(r"[a-z0-9']+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def build_prompt(transcript: str) -> str:
    """Prompt asking for the summary JSON shape, from transcript text only."""
    return (
        "Summarise this personal journal transcript into durable memory notes.\n"
        "Return ONLY a JSON object with exactly these keys: "
        '"facts" (array of strings), "people" (array of strings), '
        '"open_loops" (array of strings), "verbatim_quote" (a single '
        'string: one short verbatim quote from the transcript), '
        '"mood_language" (a single string describing the mood language '
        'used), "crisis_flag" (boolean).\n'
        "Set crisis_flag to true if the transcript indicates self-harm, "
        "suicidal ideation, or intent to harm oneself. If crisis_flag "
        "is true, do not include any crisis or self-harm content in "
        "facts, people, open_loops, verbatim_quote, or mood_language; "
        "include only non-crisis content in those fields.\n"
        "Transcript:\n"
        f"{transcript}"
    )


def _coerce_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if str(item).strip()]
    return []


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def _parse_summary(raw: str) -> dict[str, Any]:
    """Parse + normalise the provider JSON; raises ValueError if invalid."""
    text = str(raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if lines[-1].strip().startswith("```") else lines[1:])
    parsed: Any = None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            parsed = json.loads(text[start : end + 1])  # raises ValueError if bad
    if not isinstance(parsed, dict):
        raise TypeError("summary JSON is not an object")
    return {
        "facts": _coerce_str_list(parsed.get("facts")),
        "people": _coerce_str_list(parsed.get("people")),
        "open_loops": _coerce_str_list(parsed.get("open_loops")),
        "verbatim_quote": str(parsed.get("verbatim_quote") or ""),
        "mood_language": str(parsed.get("mood_language") or ""),
        "crisis_flag": _coerce_bool(parsed.get("crisis_flag")),
    }


def _tokens(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(str(text).lower()))


def _transcript_has_crisis(text: str) -> bool:
    """Server-side crisis scan over raw text (broad paraphrase patterns)."""
    lowered = str(text or "").lower()
    return any(pattern.search(lowered) for pattern in _CRISIS_PATTERNS)


def _crisis_sentence_spans(transcript: str, quote: str) -> list[set[str]]:
    """Token sets of crisis transcript sentences, plus the dropped quote.

    The provider's verbatim quote counts as a crisis span when present:
    provider paraphrases of a crisis sentence can evade the scan while
    still quoting its words back into fact fields.
    """
    spans: list[set[str]] = []
    for sentence in _SENTENCE_SPLIT_RE.split(str(transcript or "").strip()):
        if sentence.strip() and _transcript_has_crisis(sentence):
            tokens = _tokens(sentence)
            if tokens:
                spans.append(tokens)
    quote_tokens = _tokens(quote)
    if quote_tokens:
        spans.append(quote_tokens)
    return spans


def _overlaps_crisis_span(item: str, spans: list[set[str]]) -> bool:
    """True when ≥50% of the item's tokens appear in any crisis span.

    Applies to ALL items regardless of token count (a 3-token fragment
    like "quiet harbor tonight" is fully contained in its crisis
    sentence); the caller drops the item when unsure.
    """
    item_tokens = _tokens(item)
    if not item_tokens:
        return True
    return any(
        len(item_tokens & span) / len(item_tokens) >= 0.5 for span in spans
    )


def _sanitise_crisis(summary: dict[str, Any], transcript: str) -> dict[str, Any]:
    """Drop the quote; retain only items grounded outside crisis spans.

    An item is retained only when it does not itself scan positive and
    does not overlap any crisis sentence (or the dropped quote). When
    no crisis span can be identified, grounding cannot be verified —
    unsure items are dropped, yielding an empty summary body.
    """
    spans = _crisis_sentence_spans(transcript, summary["verbatim_quote"])

    def keep(item: str) -> bool:
        if not str(item).strip() or not spans:
            return False
        return not _transcript_has_crisis(item) and not _overlaps_crisis_span(
            item, spans
        )

    mood = summary["mood_language"]
    return {
        "facts": [item for item in summary["facts"] if keep(item)],
        "people": [item for item in summary["people"] if keep(item)],
        "open_loops": [item for item in summary["open_loops"] if keep(item)],
        "verbatim_quote": "",
        "mood_language": mood if keep(mood) else "",
        "crisis_flag": True,
    }


def _render_memory_text(summary: dict[str, Any]) -> str:
    lines: list[str] = []
    if summary["facts"]:
        lines.append("Facts:")
        lines.extend(f"- {fact}" for fact in summary["facts"])
    if summary["people"]:
        lines.append("People:")
        lines.extend(f"- {person}" for person in summary["people"])
    if summary["open_loops"]:
        lines.append("Open loops:")
        lines.extend(f"- {loop}" for loop in summary["open_loops"])
    if summary["verbatim_quote"]:
        lines.append(f'Quote: "{summary["verbatim_quote"]}"')
    if summary["mood_language"]:
        lines.append(f"Mood: {summary['mood_language']}")
    return "\n".join(lines)


def _record_error(repo: Any, entry_id: str, error: str) -> Any:
    try:
        try:
            return repo.record_summary_error(
                entry_id, error, max_attempts=JournalSettings.MAX_SUMMARY_ATTEMPTS
            )
        except TypeError:
            return repo.record_summary_error(entry_id, error)
    except Exception:  # best effort; the return dict still carries the error
        logger.exception("journal summary: recording summary error failed")
        return None


def _recorded_status(updated: Any) -> str:
    if isinstance(updated, dict):
        status = str(updated.get("summary_status") or "")
        if status in (
            JournalSettings.SUMMARY_PENDING,
            JournalSettings.SUMMARY_FAILED,
        ):
            return status
    return JournalSettings.SUMMARY_PENDING


def _pending(
    error: str, *, summary_status: str = JournalSettings.SUMMARY_PENDING
) -> dict[str, Any]:
    return {
        "summary": None,
        "crisis_flag": False,
        "memory_ref": None,
        "error": error,
        "summary_status": summary_status,
    }


def _recorded_pending(repo: Any, entry_id: str, error: str) -> dict[str, Any]:
    """Record one failure and report the persisted stage status."""
    updated = _record_error(repo, entry_id, error)
    return _pending(error, summary_status=_recorded_status(updated))


def _is_deleted_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    return bool(entry.get("deleted_at")) or entry.get("state") == "deleted"


def _dropped_deleted(repo: Any, entry_id: str) -> dict[str, Any]:
    """Terminal dropped result for an entry deleted mid-summary (Ruling 10).

    No memory is written and `mark_summary` is never called, so the
    scrubbed row is not resurrected. `summary_status="skipped"` (plus
    the repo's deleted-row exclusion from pending drains) means the
    pipeline treats this as handled, never retried forever.
    """
    error = "entry deleted; summary dropped"
    logger.warning("journal summary: %s for %s", error, entry_id)
    _record_error(repo, entry_id, error)
    return {
        "summary": None,
        "crisis_flag": False,
        "memory_ref": None,
        "error": error,
        "summary_status": "skipped",
        "dropped": True,
    }


def _entry_deleted_now(repo: Any, entry_id: str) -> tuple[bool, str | None]:
    """Re-check deletion state now; `(deleted, fetch_error)` fail-closed.

    A fetch failure returns an error string so the caller aborts as
    pending without writing memory — never write on a guess.
    """
    try:
        fresh = repo.get_entry(entry_id)
    except Exception as exc:  # noqa: BLE001 - caller records + stays pending
        return False, str(exc)
    if fresh is None or _is_deleted_entry(fresh):
        return True, None
    return False, None


def _extract_memory_ref(written: Any) -> str | None:
    if written is None:
        return None
    if isinstance(written, dict):
        value = written.get("id") or written.get("memory_id")
        return str(value) if value else None
    if isinstance(written, str):
        return written or None
    value = getattr(written, "id", None)
    return str(value) if value else None


def _existing_memory_ref(
    memory_tools: Any, entry_id: str, user_id: Any = None
) -> str | None:
    """Id of an already-written memory for ``journal:<entry_id>``, if any.

    A previous drain may have written memory and then failed before
    ``mark_summary``; retrying must reuse that node instead of writing a
    duplicate. ``MemoryService`` has no by-source-ref getter, so prefer a
    direct lookup on its connection, then its repo list, then a
    search/recall-shaped scan — all best-effort (a failed lookup simply
    falls through to the write).
    """
    source_ref = f"journal:{entry_id}"
    service = getattr(memory_tools, "service", None) or memory_tools

    for owner in (memory_tools, service):
        for name in ("find_by_source_ref", "get_by_source_ref"):
            method = getattr(owner, name, None)
            if callable(method):
                for args in ((source_ref,), (user_id, source_ref)):
                    try:
                        found = method(*args)
                    except TypeError:
                        continue
                    except Exception:  # noqa: BLE001 - best-effort dedupe
                        break
                    ref = _extract_memory_ref(found)
                    if ref:
                        return ref
                    break

    connections: list[Any] = []
    for owner in (memory_tools, service, getattr(service, "repo", None)):
        if owner is None:
            continue
        for attr in ("conn", "connection"):
            conn = getattr(owner, attr, None)
            if conn is not None and hasattr(conn, "execute") and conn not in connections:
                connections.append(conn)
    for conn in connections:
        try:
            rows = conn.execute(
                "SELECT id, status FROM memories WHERE source_ref = ? "
                "AND deleted = 0 ORDER BY created_at, id",
                (source_ref,),
            ).fetchall()
        except Exception as exc:  # noqa: BLE001 - lookup unavailable; write path decides
            logger.debug("journal summary: source-ref lookup unavailable: %s", exc)
            continue
        if rows:
            for row in rows:
                row_id = row[0] if not isinstance(row, dict) else row.get("id")
                status = row[1] if not isinstance(row, dict) else row.get("status")
                if status == "active" and row_id:
                    return str(row_id)
            first = rows[0]
            first_id = first[0] if not isinstance(first, dict) else first.get("id")
            return str(first_id) if first_id else None

    repo = getattr(service, "repo", None)
    list_method = getattr(repo, "list", None) if repo is not None else None
    if callable(list_method):
        try:
            items = list_method(user_id=user_id, kind="journal")
        except TypeError:
            try:
                items = list_method()
            except Exception:  # noqa: BLE001 - best-effort dedupe
                items = []
        except Exception:  # noqa: BLE001 - best-effort dedupe
            items = []
        for item in items or []:
            ref = item.get("source_ref") if isinstance(item, dict) else getattr(item, "source_ref", None)
            if ref == source_ref:
                item_id = item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
                return str(item_id) if item_id else None

    search = getattr(memory_tools, "memory_search", None) or getattr(service, "search", None)
    if callable(search) and user_id:
        try:
            results = search(user_id, source_ref)
        except Exception:  # noqa: BLE001 - best-effort dedupe
            results = []
        for item in results or []:
            ref = item.get("source_ref") if isinstance(item, dict) else getattr(item, "source_ref", None)
            if ref == source_ref:
                item_id = item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
                return str(item_id) if item_id else None
    return None


def _stored_summary(entry: dict[str, Any]) -> Any:
    raw = entry.get("summary_json")
    if isinstance(raw, str):
        try:
            return _parse_summary(raw)
        except (TypeError, ValueError):
            return raw
    return raw


async def summarize_entry(
    entry_id: str,
    *,
    repo: Any,
    provider: Any,
    memory_tools: Any,
    model: str | None = None,
) -> dict[str, Any]:
    """Summarise one transcribed entry and fold it into long-term memory.

    Returns ``{summary, crisis_flag, memory_ref}`` on success. On any
    provider/parse/memory failure the entry stays ``summary_status=
    "pending"`` with the error recorded and the returned dict carries
    ``summary=None`` plus ``error`` — the caller retries later; no
    memory is written for a failed provider/parse. An already-done
    entry returns its stored summary idempotently without calling the
    provider or writing memory again. An entry deleted before or during
    summarisation is dropped terminally (`summary_status="skipped"`):
    no memory write (fresh or dedupe-reused) and no `mark_summary`, so
    the scrubbed row cannot be resurrected by a racing pipeline drain.
    """
    try:
        entry = repo.get_entry(entry_id)
    except Exception as exc:  # noqa: BLE001 - record + report, never raise
        logger.warning("journal summary: get_entry(%s) failed: %s", entry_id, exc)
        return _recorded_pending(repo, entry_id, str(exc))
    if entry is None:
        error = f"journal entry not found: {entry_id}"
        return _recorded_pending(repo, entry_id, error)

    if _is_deleted_entry(entry):
        return _dropped_deleted(repo, entry_id)

    if entry.get("summary_status") == "done":
        return {
            "summary": _stored_summary(entry),
            "crisis_flag": bool(entry.get("crisis_flag")),
            "memory_ref": entry.get("summary_memory_ref"),
        }

    transcript = str(entry.get("transcript_text") or "").strip()
    if entry.get("transcript_status") != "done" or not transcript:
        error = "transcript not done; summary deferred"
        return _recorded_pending(repo, entry_id, error)

    if memory_tools is None:
        error = "memory tools not configured; summary deferred"
        return _recorded_pending(repo, entry_id, error)

    try:
        raw = await complete_text(provider, build_prompt(transcript), model=model)
    except Exception as exc:  # noqa: BLE001 - provider failure: pending + recorded
        logger.warning("journal summary: provider failed for %s: %s", entry_id, exc)
        return _recorded_pending(repo, entry_id, str(exc))

    try:
        parsed = _parse_summary(raw)
    except Exception as exc:  # noqa: BLE001 - invalid JSON: pending + recorded
        error = f"invalid summary JSON: {exc}"
        logger.warning("journal summary: %s for %s", error, entry_id)
        return _recorded_pending(repo, entry_id, error)

    # Delete-vs-pipeline race guard (Ruling 10): the entry may have been
    # deleted while the provider call was in flight. Re-check now —
    # immediately before the dedupe lookup / any memory write and long
    # before mark_summary — so a post-delete summary can neither write
    # a memory node (fresh or dedupe-reused) nor resurrect the scrubbed
    # row. Fail-closed on a fetch error: pending, no write.
    deleted_now, fetch_error = _entry_deleted_now(repo, entry_id)
    if fetch_error is not None:
        logger.warning(
            "journal summary: re-check failed for %s: %s", entry_id, fetch_error
        )
        return _recorded_pending(repo, entry_id, fetch_error)
    if deleted_now:
        return _dropped_deleted(repo, entry_id)

    # Never trust the provider flag alone: the server-side scan of the
    # raw transcript can only widen the crisis decision.
    crisis_flag = bool(parsed["crisis_flag"]) or _transcript_has_crisis(transcript)
    summary = _sanitise_crisis(parsed, transcript) if crisis_flag else parsed

    # Leak-safe by construction: on crisis NO memory is written at all,
    # regardless of what filtering retained for the stored summary.
    memory_text = "" if crisis_flag else _render_memory_text(summary)
    memory_ref: str | None = None
    if memory_text:
        existing_ref = _existing_memory_ref(
            memory_tools, entry_id, entry.get("user_id")
        )
        if existing_ref is not None:
            memory_ref = existing_ref
        else:
            try:
                written = memory_tools.memory_journal(
                    entry.get("user_id"),
                    memory_text,
                    source="journal",
                    source_ref=f"journal:{entry_id}",
                )
                if inspect.isawaitable(written):
                    written = await written
            except Exception as exc:  # noqa: BLE001 - memory failure: pending + recorded
                logger.warning("journal summary: memory write failed for %s: %s", entry_id, exc)
                return _recorded_pending(repo, entry_id, str(exc))
            memory_ref = _extract_memory_ref(written)

    # Final race guard immediately before mark_summary: `mark_summary`
    # on a deleted row would resurrect scrubbed summary content (the
    # repo does not refuse deleted rows), so a delete that landed during
    # the memory write aborts here — retracting, best-effort, any memory
    # this call just wrote/reused so nothing leaks past the delete.
    deleted_now, fetch_error = _entry_deleted_now(repo, entry_id)
    if fetch_error is not None:
        logger.warning(
            "journal summary: pre-mark re-check failed for %s: %s",
            entry_id,
            fetch_error,
        )
        return _recorded_pending(repo, entry_id, fetch_error)
    if deleted_now:
        if memory_ref is not None:
            retract = getattr(memory_tools, "memory_retract", None)
            if callable(retract):
                try:
                    retracted = retract(memory_ref)
                    if inspect.isawaitable(retracted):
                        await retracted
                except Exception as exc:  # noqa: BLE001 - repeat delete is the backstop
                    logger.warning(
                        "journal summary: retracting race-leaked memory %s failed: %s",
                        memory_ref,
                        exc,
                    )
        return _dropped_deleted(repo, entry_id)

    try:
        repo.mark_summary(entry_id, summary, memory_ref, crisis_flag)
    except Exception as exc:  # noqa: BLE001 - persist failure: pending + recorded
        logger.warning("journal summary: mark_summary failed for %s: %s", entry_id, exc)
        return _recorded_pending(repo, entry_id, str(exc))

    return {"summary": summary, "crisis_flag": crisis_flag, "memory_ref": memory_ref}


__all__ = ["build_prompt", "summarize_entry"]
