"""Query tokenization, snippets, clipping and date-bound helpers."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_TERMS = 16
MAX_PHRASES = 8

_QUOTED_RE = re.compile(r'"([^"]+)"')
_WORD_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Conversational filler plus product words that rarely carry retrieval signal.
# When a query consists only of these, callers fall back to the raw words so
# searching for e.g. "potaeto" still searches.
STOPWORDS = frozenset(
    {
        "a", "about", "above", "after", "again", "against", "all", "am", "an",
        "and", "any", "are", "as", "at", "be", "because", "been", "before",
        "being", "below", "between", "both", "but", "by", "can", "could", "did",
        "do", "does", "doing", "down", "during", "each", "few", "for", "from",
        "further", "had", "has", "have", "having", "he", "her", "here", "hers",
        "herself", "him", "himself", "his", "how", "i", "if", "in", "into", "is",
        "it", "its", "itself", "just", "me", "more", "most", "my", "myself",
        "no", "nor", "not", "now", "of", "off", "on", "once", "only", "or",
        "other", "our", "ours", "ourselves", "out", "over", "own", "potaeto",
        "really", "remember", "said", "same", "say", "saying", "she", "should",
        "so", "some", "such", "talked", "tell", "telling", "than", "that",
        "the", "their", "theirs", "them", "themselves", "then", "there", "these",
        "they", "this", "those", "through", "to", "told", "too", "under",
        "until", "up", "very", "was", "we", "were", "what", "when", "where",
        "which", "while", "who", "whom", "why", "will", "with", "would", "you",
        "your", "yours", "yourself", "yourselves", "mentioned", "recall",
        "show", "last", "week", "month", "year", "today", "yesterday",
        "recent", "recently", "please", "us", "let", "lets", "let's",
        "what's", "whats", "yesterday's", "i'm", "it's", "that's", "there's",
        "here's", "give", "list",
    }
)


@dataclass
class QueryTerms:
    """Structured user query: quoted phrases plus content terms."""

    raw: str
    terms: list[str] = field(default_factory=list)
    phrases: list[str] = field(default_factory=list)

    @property
    def words(self) -> list[str]:
        """All unique words for naive substring matching/snippets."""
        seen: dict[str, None] = {}
        for phrase in self.phrases:
            for word in _WORD_RE.findall(phrase.lower()):
                seen.setdefault(word, None)
        for term in self.terms:
            for word in _WORD_RE.findall(term.lower()):
                seen.setdefault(word, None)
        return list(seen)

    @property
    def empty(self) -> bool:
        return not self.terms and not self.phrases


def tokenize_query(raw: str) -> QueryTerms:
    """Tokenize a natural-language query safely for FTS and LIKE matching."""
    text = str(raw or "").strip()
    if not text:
        return QueryTerms(raw=text)

    phrases: list[str] = []
    for match in _QUOTED_RE.findall(text):
        cleaned = " ".join(str(match).split()).strip()
        if cleaned and _WORD_RE.search(cleaned):
            phrases.append(cleaned[:120])
        if len(phrases) >= MAX_PHRASES:
            break

    remainder = _QUOTED_RE.sub(" ", text)
    original_words = [_normalize_word(w) for w in _WORD_RE.findall(remainder)]
    phrase_words = {
        w.lower() for phrase in phrases for w in _WORD_RE.findall(phrase)
    }
    raw_words = [_normalize_word(w) for w in _WORD_RE.findall(text)]

    terms: list[str] = []
    seen: set[str] = set()
    for word in original_words:
        if word in STOPWORDS or word in phrase_words or word in seen:
            continue
        seen.add(word)
        terms.append(word)
        if len(terms) >= MAX_TERMS:
            break

    if not terms and not phrases:
        # Every word was filler (or punctuation only): search the raw words.
        for word in raw_words:
            if word in seen:
                continue
            seen.add(word)
            terms.append(word)
            if len(terms) >= MAX_TERMS:
                break

    return QueryTerms(raw=text, terms=terms, phrases=phrases)


def _normalize_word(word: str) -> str:
    cleaned = str(word or "").lower().replace("\u2019", "'")
    if cleaned.endswith("'s") and len(cleaned) > 2:
        cleaned = cleaned[:-2]
    return cleaned


def _escape_fts_phrase(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def build_fts_query(tokens: QueryTerms, mode: str = "any") -> str:
    """Build a safe FTS5 MATCH expression from tokenized input."""
    parts: list[str] = []
    for phrase in tokens.phrases:
        parts.append(_escape_fts_phrase(phrase))
    for term in tokens.terms:
        parts.append(f'"{term.replace(chr(34), chr(34) * 2)}"*')
    if not parts:
        return ""
    joiner = " AND " if str(mode).lower() == "all" else " OR "
    return joiner.join(parts)


def clip(text: Any, max_chars: int) -> str:
    """Bound a string to ``max_chars`` characters, adding an ellipsis if cut."""
    value = "" if text is None else str(text)
    limit = max(1, int(max_chars))
    if len(value) <= limit:
        return value
    if limit == 1:
        return value[:1]
    return value[: limit - 1] + "…"


def _collapse_ws(text: Any) -> str:
    return " ".join(str(text or "").split())


def _normalize_words(terms: Sequence[str] | QueryTerms | str) -> list[str]:
    if isinstance(terms, QueryTerms):
        return [term.lower() for term in terms.words]
    if isinstance(terms, str):
        return [terms.lower().strip()] if terms.strip() else []
    out: list[str] = []
    for item in terms:
        value = str(item or "").strip().lower()
        if value:
            out.append(value)
    return out


def snippet(text: Any, terms: Sequence[str] | QueryTerms | str, width: int = 240) -> str:
    """Return a bounded excerpt centered on the earliest term match."""
    clean = _collapse_ws(text)
    if not clean:
        return ""
    width = max(16, int(width))
    words = _normalize_words(terms)
    lowered = clean.casefold()
    best_idx: int | None = None
    best_len = 0
    for word in words:
        idx = lowered.find(word)
        if idx >= 0 and (best_idx is None or idx < best_idx):
            best_idx = idx
            best_len = len(word)
    if best_idx is None:
        return clip(clean, width)
    if len(clean) <= width:
        return clean
    lead = max(0, (width - best_len) // 2)
    start = max(0, best_idx - lead)
    end = min(len(clean), start + max(width - 2, best_len))
    if end - start < max(width - 2, best_len):
        start = max(0, end - max(width - 2, best_len))
    out = clean[start:end]
    if start > 0:
        out = "…" + out
    if end < len(clean):
        out = out + "…"
    return out


def _zone(tz_name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(str(tz_name or "UTC"))
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def parse_bound(
    value: str | datetime | None, end: bool = False, tz_name: str = "UTC"
) -> str | None:
    """Normalize a since/until bound into a canonical UTC SQLite timestamp.

    Date-only values cover the whole local day in ``tz_name`` (default UTC);
    ``end=True`` selects 23:59:59.999999 so the bound is inclusive. Timestamps
    with offsets (or naive timestamps, assumed UTC) are normalized to UTC.
    Returns ``None`` when empty.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
    raw = str(value).strip()
    if not raw:
        return None
    if _DATE_ONLY_RE.match(raw):
        try:
            day = date.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError(f"invalid date/time: {value!r}") from exc
        t = time(23, 59, 59, 999999) if end else time(0, 0, 0, 0)
        local_dt = datetime.combine(day, t, tzinfo=_zone(tz_name))
        return local_dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
    iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(f"invalid date/time: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def parse_stored_dt(value: Any, epoch_ms: bool = False) -> datetime | None:
    """Parse stored timestamps (ISO variants, date-only, or epoch ms)."""
    if value is None or value == "":
        return None
    if epoch_ms or (isinstance(value, (int, float)) and not isinstance(value, bool)):
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
        if not epoch_ms:
            # Heuristic for epoch numbers: milliseconds when clearly too large.
            epoch_ms = abs(num) > 1e11
        seconds = num / 1000.0 if epoch_ms else num
        try:
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    raw = str(value).strip()
    if not raw:
        return None
    if _DATE_ONLY_RE.match(raw):
        try:
            day = date.fromisoformat(raw)
        except ValueError:
            return None
        return datetime.combine(day, time(0, 0, 0), tzinfo=UTC)
    iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def date_matches(
    value: Any,
    since: str | None,
    until: str | None,
    *,
    epoch_ms: bool = False,
    tz_name: str = "UTC",
) -> bool:
    """Return True when ``value`` falls inside [since, until] (inclusive)."""
    if since is None and until is None:
        return True
    dt = parse_stored_dt(value, epoch_ms=epoch_ms)
    if dt is None:
        return False
    since_c = parse_bound(since, tz_name=tz_name) if since else None
    until_c = parse_bound(until, end=True, tz_name=tz_name) if until else None
    if since_c is not None:
        lo = datetime.fromisoformat(since_c).replace(tzinfo=UTC)
        if dt < lo:
            return False
    if until_c is not None:
        hi = datetime.fromisoformat(until_c).replace(tzinfo=UTC)
        if dt > hi:
            return False
    return True


def sql_time_filter(
    column: str,
    since: str | None,
    until: str | None,
    *,
    epoch_ms: bool = False,
    tz_name: str = "UTC",
) -> tuple[str, list[Any]]:
    """Build a SQLite predicate for mixed-format timestamp columns.

    ISO columns use ``julianday(column)`` so ``T``/space/``Z``/offset variants
    compare correctly; epoch-ms columns compare numerically.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if epoch_ms:
        if since:
            dt = datetime.fromisoformat(
                parse_bound(since, tz_name=tz_name) or ""
            ).replace(tzinfo=UTC)
            params.append(int(dt.timestamp() * 1000))
            clauses.append(f"{column} >= ?")
        if until:
            dt = datetime.fromisoformat(
                parse_bound(until, end=True, tz_name=tz_name) or ""
            ).replace(tzinfo=UTC)
            params.append(int(dt.timestamp() * 1000))
            clauses.append(f"{column} <= ?")
        return " AND ".join(clauses), params
    if since:
        params.append(parse_bound(since, tz_name=tz_name))
        clauses.append(f"julianday({column}) >= julianday(?)")
    if until:
        params.append(parse_bound(until, end=True, tz_name=tz_name))
        clauses.append(f"julianday({column}) <= julianday(?)")
    return " AND ".join(clauses), params


def local_date_bound(
    value: str | None, tz_name: str = "UTC", *, end: bool = False
) -> str | None:
    """Map a since/until bound to a local YYYY-MM-DD for local_date columns."""
    if value is None or not str(value).strip():
        return None
    raw = str(value).strip()
    if _DATE_ONLY_RE.match(raw):
        return raw
    dt = parse_stored_dt(raw)
    if dt is None:
        return raw[:10]
    return dt.astimezone(_zone(tz_name)).date().isoformat()


def term_hits(text: Any, terms: Iterable[str]) -> int:
    """Count how many terms appear in text (case-insensitive)."""
    lowered = _collapse_ws(text).casefold()
    return sum(1 for term in terms if str(term).lower() in lowered)
