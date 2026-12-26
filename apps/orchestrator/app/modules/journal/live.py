"""Live-helper bubble generation (spec §7.1/§7.2).

``make_bubble`` turns the last ~1500 chars of live transcript into at
most one ≤15-word question bubble, or ``{"action": "skip"}``. Short,
garbled, or crisis input skips *before* any LLM call. Relevant memory
nodes (≤3) are fetched once per ``session_id`` and cached server-side
for ten minutes. Only transcript text ever reaches the configured
provider — audio stays on the user's host (Whisper), and no other
provider is contacted.
"""

from __future__ import annotations

import inspect
import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

CATEGORIES = ("why", "how_long", "reflect", "memory", "example")
MAX_BUBBLE_WORDS = 15
DEDUPE_OVERLAP = 0.6
MIN_TAIL_WORDS = 8
TAIL_CHARS = 1500
MEMORY_LIMIT = 3
CACHE_TTL_SEC = 600.0

_CRISIS_MARKERS = (
    "kill myself",
    "suicide",
    "suicidal",
    "end my life",
    "take my own life",
    "hurt myself",
    "harm myself",
    "self-harm",
    "self harm",
    "want to die",
    "wanna die",
    "no reason to live",
)

_WORD_RE = re.compile(r"[a-z0-9']+")

#: ``session_id -> (expires_at, nodes)`` memory cache (10-minute TTL).
_memory_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def _resolve_complete() -> Callable[..., Any]:
    """Lazy-import the sibling summary task's completion helper.

    ``app.modules.journal.llm.complete_text(provider, prompt)`` mirrors the
    ``LlmStep`` dispatch; importing lazily keeps this module loadable
    in worktrees where the summary task has not landed yet. Tests and
    the merge-time wiring inject a ``complete`` callable instead.
    """
    from app.modules.journal.llm import complete_text

    return complete_text


async def _call_complete(
    complete_fn: Callable[..., Any], provider: Any, prompt: str, model: Any
) -> Any:
    """Call ``complete_fn(provider, prompt)``, forwarding ``model`` if accepted.

    The production helper (``complete_text``) accepts ``model=``; injected
    test fakes with a two-argument signature keep working unchanged.
    """
    if model:
        try:
            params = inspect.signature(complete_fn).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_model = "model" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        result = (
            complete_fn(provider, prompt, model=model)
            if accepts_model
            else complete_fn(provider, prompt)
        )
    else:
        result = complete_fn(provider, prompt)
    if inspect.isawaitable(result):
        result = await result
    return result


def _tokens(text: str) -> set[str]:
    return set(_WORD_RE.findall(text.lower()))


def _overlap(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _is_coherent(tail: str) -> bool:
    """Short/garbled tails never reach the LLM (spec §7.2)."""
    words = tail.split()
    if len(words) < MIN_TAIL_WORDS:
        return False
    alpha = sum(1 for w in words if any(ch.isalpha() for ch in w))
    return alpha / max(1, len(words)) >= 0.6


def _is_crisis(tail: str) -> bool:
    lowered = tail.lower()
    return any(marker in lowered for marker in _CRISIS_MARKERS)


def _memory_nodes(
    *,
    cache: dict[str, tuple[float, list[dict[str, Any]]]],
    now: Callable[[], float],
    session_id: str,
    user_id: str,
    memory_tools: Any,
    query: str,
) -> list[dict[str, Any]]:
    """Fetch ≤3 memory nodes once per session; cached for 10 minutes."""
    key = f"{user_id}:{session_id}"
    at = now()
    hit = cache.get(key)
    if hit is not None and hit[0] > at:
        return hit[1]
    nodes: list[dict[str, Any]] = []
    if memory_tools is not None and query.strip():
        try:
            found = memory_tools.memory_search(user_id, query, limit=MEMORY_LIMIT)
        except Exception:
            logger.warning("journal live: memory search failed", exc_info=True)
            found = []
        if isinstance(found, list):
            nodes = [n for n in found if isinstance(n, dict)][:MEMORY_LIMIT]
    cache[key] = (at + CACHE_TTL_SEC, nodes)
    return nodes


def _build_prompt(
    *,
    tail: str,
    bubbles: list[dict[str, Any]],
    muted: list[str],
    memory_nodes: list[dict[str, Any]],
) -> str:
    memory_lines = [
        f"- {str(node.get('content') or '').strip()[:300]}"
        for node in memory_nodes
        if str(node.get("content") or "").strip()
    ]
    prior = [
        f"- [{b.get('category')}] {b.get('text')} "
        f"(engaged={bool(b.get('engaged'))})"
        for b in bubbles[-6:]
        if str(b.get("text") or "").strip()
    ]
    return "\n".join(
        [
            (
                "You are a curious friend, not a therapist. From the journal "
                "transcript tail below, either return exactly one short "
                "question or gentle reflection, or skip."
            ),
            (
                'Reply with JSON only: {"action":"skip"} or '
                '{"action":"bubble","category":"why|how_long|reflect|memory|example",'
                '"text":"..."}.'
            ),
            (
                "Bubble text must be at most 15 words: one why/how/what-next "
                "question or a gentle reflection ending in a check. Reference "
                "memory only as a question, and only when the connection is "
                "clear. Never diagnose or label. Garbled or topicless "
                "transcript must skip."
            ),
            f"Muted categories (never use): {', '.join(muted) or 'none'}",
            "",
            "Recent bubbles:",
            *(prior or ["- none"]),
            "",
            "Relevant memories:",
            *(memory_lines or ["- none"]),
            "",
            "Transcript tail:",
            tail,
        ]
    )


async def make_bubble(
    *,
    repo: Any,
    provider: Any,
    memory_tools: Any,
    payload: dict[str, Any],
    complete: Callable[..., Any] | None = None,
    cache: dict[str, tuple[float, list[dict[str, Any]]]] | None = None,
    now: Callable[[], float] | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Generate one validated bubble (or ``skip``) for a live session.

    ``payload`` carries ``session_id``, ``user_id`` (from device auth —
    the endpoint overwrites any client-sent value), ``transcript_tail``,
    recent ``bubbles``, and ``muted_categories``. ``repo`` is accepted
    for contract symmetry with the summary stage; the live path needs
    no DB reads because the client carries the session context and the
    entry itself may not exist server-side yet. ``complete`` defaults
    to a lazy import of ``app.modules.journal.llm.complete_text``. ``model``
    (the dedicated journal model resolved by the endpoint) is forwarded
    to ``complete`` only when the callable accepts a ``model=`` argument.
    """
    del repo  # see docstring: no DB read on the live path
    tail = str(payload.get("transcript_tail") or "")[-TAIL_CHARS:].strip()
    if not tail or not _is_coherent(tail) or _is_crisis(tail):
        return {"action": "skip"}

    try:
        complete_fn = complete if complete is not None else _resolve_complete()
    except Exception:
        logger.warning("journal live: completion helper unavailable", exc_info=True)
        return {"action": "skip"}

    session_id = str(payload.get("session_id") or "unknown-session")
    user_id = str(payload.get("user_id") or "")
    bubbles = payload.get("bubbles") or []
    if not isinstance(bubbles, list):
        bubbles = []
    muted_raw = payload.get("muted_categories") or []
    muted = [str(m) for m in muted_raw] if isinstance(muted_raw, list) else []

    store = cache if cache is not None else _memory_cache
    clock = now if now is not None else time.monotonic
    # A compact keyword query: the tail's most recent words.
    query = " ".join(tail.split()[-12:])
    nodes = _memory_nodes(
        cache=store,
        now=clock,
        session_id=session_id,
        user_id=user_id,
        memory_tools=memory_tools,
        query=query,
    )

    prompt = _build_prompt(
        tail=tail, bubbles=bubbles, muted=muted, memory_nodes=nodes
    )
    try:
        reply = await _call_complete(complete_fn, provider, prompt, model)
    except Exception:
        logger.warning("journal live: provider call failed", exc_info=True)
        return {"action": "skip"}

    raw = str(reply).strip()
    if raw.startswith("```"):
        lines = raw.splitlines()[1:]
        raw = "\n".join(lines).rstrip("`").strip()
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {"action": "skip"}
    if not isinstance(parsed, dict) or parsed.get("action") != "bubble":
        return {"action": "skip"}
    category = str(parsed.get("category") or "")
    text = str(parsed.get("text") or "").strip()
    if category not in CATEGORIES or category in muted:
        return {"action": "skip"}
    if not text or len(text.split()) > MAX_BUBBLE_WORDS:
        return {"action": "skip"}

    new_tokens = _tokens(text)
    for prior in bubbles[-6:]:
        if not isinstance(prior, dict):
            continue
        prior_tokens = _tokens(str(prior.get("text") or ""))
        if _overlap(new_tokens, prior_tokens) > DEDUPE_OVERLAP:
            return {"action": "skip"}
    return {"action": "bubble", "category": category, "text": text}
