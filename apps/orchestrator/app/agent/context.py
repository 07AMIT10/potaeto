"""Context assembly within a dynamic token budget.

A turn's context is assembled in priority order: the pinned system prompt
(persona + retrieved memory nodes), the rolling summary, the last few history
messages, and finally the incoming user message. The total is capped at the
builder's token budget (estimated as ``chars / 4``); when history would push
the context over budget, the oldest messages are dropped first, and an
oversized memory/summary block is truncated with a visible marker.

The budget is derived from the selected model's catalog ``context_length`` by
:func:`compute_context_budget`, bounded by a configurable floor and ceiling.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.agent.prompts import build_system_prompt
from app.config import Settings
from app.db.repositories.base import fetch_one
from app.db.repositories.entities import EntityRepo
from app.db.repositories.messages import MessageRepo
from app.modules.wearables import WearableDailyRollupRepo
from app.modules.memory import MemoryService
from app.providers.base import Role, TextMessage

DEFAULT_TOKEN_BUDGET = 8_000
TOKEN_BUDGET = DEFAULT_TOKEN_BUDGET  # backwards-compatible module alias
MAX_MESSAGES_CAP = 30
MIN_MESSAGES = 10
MAX_MEMORY_NODES_CAP = 16
MIN_MEMORY_NODES = 8
#: Token headroom left for the provider's own framing and response overhead.
CONTEXT_SAFETY_TOKENS = 1024
TRUNCATION_MARKER = "\n\n[context truncated to fit the model budget]"
SUMMARY_MARKER_PREFIX = "[Summary of earlier conversation: "
SUMMARY_MARKER_SUFFIX = "]"
RECENCY_WINDOW = 10
ROLLUP_THRESHOLD_RATIO = 0.75

logger = logging.getLogger(__name__)

_ROLE_WHITELIST = frozenset({"user", "assistant", "system"})


def compute_context_budget(
    context_length: int | None,
    max_output_tokens: int | None,
    ceiling: int,
    floor: int,
) -> int:
    """Derive this turn's token budget from the model catalog window.

    ``usable`` reserves the configured output cap plus a fixed safety margin
    for provider framing, then clamps into ``[floor, ceiling]``. Providers
    without catalog metadata fall back to the historical 8k budget.
    """
    if not context_length or context_length <= 0:
        return DEFAULT_TOKEN_BUDGET
    usable = context_length - (max_output_tokens or 0) - CONTEXT_SAFETY_TOKENS
    return max(floor, min(usable, ceiling))


class ContextBuilder:
    """Build the provider-facing message list for a single turn."""

    def __init__(
        self,
        conn: sqlite3.Connection | None = None,
        *,
        token_budget: int = DEFAULT_TOKEN_BUDGET,
        max_context_tokens: int | None = None,
        memory_scope: str = "global",
        settings: Settings | None = None,
        telemetry_db_path: str | Path | None = None,
        host_db_path: str | Path | None = None,
        awareness_enabled: bool | None = None,
        wearables_awareness_enabled: bool | None = None,
    ) -> None:
        if isinstance(conn, int):
            token_budget = conn
            conn = None
        if max_context_tokens is not None:
            token_budget = max_context_tokens
        self.conn = conn
        self.token_budget = token_budget
        self.max_context_tokens = token_budget
        self.CHAR_BUDGET = token_budget * 4  # chars/4 token estimate
        self.memory_scope = memory_scope
        # One source of truth for the awareness block: the app's Settings and
        # the exact sidecar paths its lifespan opened. Tests and callers may
        # pass explicit paths without constructing a full Settings object.
        self.settings = settings
        if telemetry_db_path is None and settings is not None:
            telemetry_db_path = settings.telemetry_db_path or None
        if host_db_path is None and settings is not None:
            host_db_path = settings.host_db_path or None
        self.telemetry_db_path = telemetry_db_path or None
        self.host_db_path = host_db_path or None
        self.awareness_enabled = (
            bool(settings.awareness_enabled)
            if awareness_enabled is None and settings is not None
            else bool(awareness_enabled)
        )
        self.wearables_awareness_enabled = (
            bool(settings.wearables_awareness_enabled)
            if wearables_awareness_enabled is None and settings is not None
            else bool(wearables_awareness_enabled)
        )
        self.awareness_timezone = settings.user_tz if settings is not None else "UTC"
        # Larger models get more history and memory nodes, within sane caps.
        self.max_messages = min(
            MAX_MESSAGES_CAP, max(MIN_MESSAGES, token_budget // 1200)
        )
        self.max_memory_nodes = min(
            MAX_MEMORY_NODES_CAP, max(MIN_MEMORY_NODES, token_budget // 3000)
        )
        self.messages = MessageRepo(conn) if conn is not None else None
        self.entities = EntityRepo(conn) if conn is not None else None
        self.memory = MemoryService(conn) if conn is not None else None

    def build(
        self,
        user_id: str,
        entity_id: str,
        conversation_id: str,
        user_message: str,
        *,
        tools_enabled: bool = True,
        voice_mode: bool = False,
        tool_names: set[str] | None = None,
    ) -> list[TextMessage]:
        entity = self.entities.get(entity_id) if self.entities else None
        memories = (
            self.memory.search(
                user_id,
                user_message,
                limit=self.max_memory_nodes,
                scope=self.memory_scope,
            )
            if self.memory
            else []
        )
        system_prompt = build_system_prompt(
            entity,
            memories,
            tools_enabled=tools_enabled,
            voice_mode=voice_mode,
            tool_names=tool_names,
            awareness_summary=self._awareness_summary(user_id),
        )

        existing_summary = self._summary(conversation_id) if self.conn else None
        if existing_summary:
            system_prompt = (
                f"{system_prompt}\n\nSummary of the conversation so far:\n{existing_summary}"
            )

        history = self._history(conversation_id)
        messages = list(history)
        if user_message:
            messages.append(TextMessage(role="user", content=user_message))

        return self.build_context(
            messages=messages,
            system_prompt=system_prompt,
        )

    def build_context(
        self,
        messages: list[Any] | None = None,
        memories: list[Any] | None = None,
        system_prompt: str = "",
        *,
        user_message: str | None = None,
    ) -> list[TextMessage]:
        """Assemble context with 75% summary rollup and token budget enforcement."""
        normalized: list[TextMessage] = []
        if messages:
            for m in messages:
                msg = self._normalize_message(m)
                if msg.role == "assistant" and not (msg.content or "").strip():
                    continue
                normalized.append(msg)
        if user_message:
            normalized.append(TextMessage(role="user", content=user_message))

        full_system = (system_prompt or "").strip()
        if memories:
            mem_lines = []
            for mem in memories:
                if isinstance(mem, str):
                    mem_lines.append(f"- {mem}")
                elif hasattr(mem, "id") and hasattr(mem, "content"):
                    mem_lines.append(f"- [{mem.id}] {mem.content}")
                elif isinstance(mem, dict):
                    mid = mem.get("id", "mem")
                    cnt = mem.get("content", "")
                    mem_lines.append(f"- [{mid}] {cnt}")
            if mem_lines:
                mem_block = "Relevant memories:\n" + "\n".join(mem_lines)
                full_system = (
                    f"{full_system}\n\n{mem_block}".strip()
                    if full_system
                    else mem_block
                )

        prefix: list[TextMessage] = []
        if full_system:
            prefix.append(TextMessage(role="system", content=full_system))

        threshold_chars = int(self.token_budget * ROLLUP_THRESHOLD_RATIO) * 4
        prefix_chars = sum(len(m.content) for m in prefix)
        messages_chars = sum(len(m.content) for m in normalized)
        total_chars = prefix_chars + messages_chars

        if total_chars > threshold_chars and len(normalized) > RECENCY_WINDOW:
            older_messages = normalized[:-RECENCY_WINDOW]
            recent_messages = normalized[-RECENCY_WINDOW:]

            recent_chars = sum(len(m.content) for m in recent_messages)
            wrapper_len = len(SUMMARY_MARKER_PREFIX) + len(SUMMARY_MARKER_SUFFIX)
            avail_summary_chars = max(
                0, threshold_chars - prefix_chars - recent_chars - wrapper_len
            )

            summary_text = self._roll_up_messages(
                older_messages, max_chars=avail_summary_chars
            )
            summary_msg = TextMessage(
                role="system",
                content=f"{SUMMARY_MARKER_PREFIX}{summary_text}{SUMMARY_MARKER_SUFFIX}",
            )

            current_prefix = list(prefix)
            if prefix_chars + len(summary_msg.content) + recent_chars > threshold_chars:
                prefix_allowance = max(
                    0, threshold_chars - len(summary_msg.content) - recent_chars
                )
                if prefix_allowance < prefix_chars:
                    current_prefix = self._truncate_prefix(
                        current_prefix, prefix_allowance
                    )

            assembled = list(current_prefix) + [summary_msg] + list(recent_messages)
        else:
            assembled = list(prefix) + list(normalized)

        total_assembled = sum(len(m.content) for m in assembled)
        if total_assembled > self.CHAR_BUDGET:
            prefix_msgs = [m for m in assembled if m.role == "system"]
            hist_msgs = [m for m in assembled if m.role != "system"]
            assembled = self._apply_budget_to_assembled(prefix_msgs, hist_msgs)

        total = sum(len(m.content) for m in assembled)
        logger.info(
            "context assembled: %s chars ~%s tokens (budget %s)",
            total,
            total // 4,
            self.token_budget,
        )
        return assembled

    @staticmethod
    def _normalize_message(msg: Any) -> TextMessage:
        if isinstance(msg, TextMessage):
            return msg
        if isinstance(msg, dict):
            return TextMessage(
                role=msg.get("role", "user"),
                content=msg.get("content", ""),
            )
        return TextMessage(
            role=getattr(msg, "role", "user"),
            content=getattr(msg, "content", ""),
        )

    @staticmethod
    def _roll_up_messages(messages: list[TextMessage], max_chars: int) -> str:
        """Deterministically summarize older conversation turns."""
        if not messages:
            return ""
        entries: list[str] = []
        for msg in messages:
            role = msg.role.capitalize()
            snippet = " ".join(msg.content.strip().split())
            if len(snippet) > 80:
                snippet = snippet[:77] + "..."
            entries.append(f"{role}: {snippet}")

        header = f"{len(messages)} earlier messages: "
        body = "; ".join(entries)
        full = header + body

        if max_chars is not None and len(full) > max_chars:
            if max_chars >= len(header) + 15:
                body_avail = max_chars - len(header) - 3
                full = header + body[:body_avail] + "..."
            elif max_chars >= len(header):
                full = header[:max_chars]
            else:
                full = f"{len(messages)} earlier messages"[:max_chars]
        if not full:
            full = f"{len(messages)} earlier turns"
        return full

    def _history(self, conversation_id: str) -> list[TextMessage]:
        if self.messages is None:
            return []
        rows = self.messages.list(conversation_id)[
            -max(self.max_messages * 4, 100) :
        ]
        history: list[TextMessage] = []
        for message in rows:
            # An empty assistant row (the provider returned no text before the
            # guard) must never be replayed as context.
            if message.role == "assistant" and not (message.content or "").strip():
                continue
            role: Role = (
                cast(Role, message.role)
                if message.role in _ROLE_WHITELIST
                else "user"
            )
            history.append(TextMessage(role=role, content=message.content))
        return history

    def _summary(self, conversation_id: str) -> str | None:
        if self.conn is None:
            return None
        row = fetch_one(
            self.conn,
            "SELECT summary FROM conversation_summaries WHERE conversation_id = ?",
            (conversation_id,),
        )
        if row is None:
            return None
        summary = (row["summary"] or "").strip()
        return summary or None

    def _wearables_body_line(self, user_id: str | None) -> str:
        """One fail-open body line from the latest daily rollup, or "".

        Gated by ``wearables_awareness_enabled`` (default off, mirroring
        ``awareness_enabled``). Any repository failure is logged at debug and
        treated as "no line" so a chat turn can never fail on wearables data.
        """
        if self.conn is None or not self.wearables_awareness_enabled or not user_id:
            return ""
        try:
            rows = WearableDailyRollupRepo(self.conn).list_range(
                user_id, "0001-01-01", "9999-12-31"
            )
            if not rows:
                return ""
            row = rows[-1]  # repo order: local_date ascending
            parts: list[str] = []

            tst = row.get("sleep_tst_min")
            if isinstance(tst, (int, float)):
                total = round(float(tst))
                label = f"sleep {total // 60}h{total % 60:02d}m"
                validity = str(row.get("sleep_validity") or "")
                word = {"ok": "valid", "partial": "partial", "invalid": "invalid"}.get(
                    validity
                )
                parts.append(f"{label} ({word})" if word else label)

            steps = row.get("steps_delta")
            if isinstance(steps, (int, float)):
                n = int(steps)
                parts.append(f"steps {n / 1000:.1f}k" if n >= 1000 else f"steps {n}")

            worn = row.get("worn_min")
            if isinstance(worn, (int, float)):
                hours = float(worn) / 60.0
                text = f"{hours:.1f}".removesuffix(".0")
                parts.append(f"worn {text}h")

            body = row.get("body") if isinstance(row.get("body"), dict) else {}
            hrv = body.get("nightly_rmssd_ms")
            if not isinstance(hrv, (int, float)):
                hrv = row.get("hrv_rmssd_ms")
            if isinstance(hrv, (int, float)):
                parts.append(f"HRV {float(hrv):.0f}ms")

            if not parts:
                return ""
            try:
                local_date = date.fromisoformat(str(row.get("local_date") or ""))
            except ValueError:
                local_date = None
            try:
                zone = ZoneInfo(self.awareness_timezone)
            except (ZoneInfoNotFoundError, ValueError):
                zone = UTC  # type: ignore[assignment]
            today = datetime.now(zone).date()
            if local_date is not None and local_date == today:
                prefix = "Body (today):"
            elif local_date is not None and (today - local_date).days == 1:
                prefix = "Body (last night):"
            elif local_date is not None:
                prefix = f"Body ({local_date.isoformat()}):"
            else:
                prefix = "Body:"
            line = f"{prefix} " + " · ".join(parts)
            return line[:160]
        except Exception:
            logger.debug("wearables body line unavailable", exc_info=True)
            return ""

    def _awareness_summary(self, user_id: str | None = None) -> str:
        """Build the compact awareness block, never failing a chat turn.

        Awareness is opt-in: with the flag off (the default) this returns an
        empty string without touching the telemetry sidecars. The enable flag,
        timezone, and sidecar paths come from the app Settings passed to the
        builder, so the prompt and its tools read the same stores. Any failure
        in a corrupt store or the builder is logged at debug and treated as
        "no summary". The wearables body line is appended (or stands alone)
        under its own ``wearables_awareness_enabled`` flag.
        """
        base = ""
        if self.conn is not None and self.awareness_enabled:
            try:
                from app.modules.patterns import (
                    build_awareness_context,
                    build_prompt_summary,
                )

                context = build_awareness_context(
                    self.conn,
                    telemetry_db_path=self.telemetry_db_path,
                    host_db_path=self.host_db_path,
                    window_hours=24,
                    timezone=self.awareness_timezone,
                )
                base = build_prompt_summary(context)
            except Exception:
                logger.debug("awareness summary unavailable", exc_info=True)
                base = ""
        wear = self._wearables_body_line(user_id)
        if base and wear:
            return f"{base}\n{wear}"
        return base or wear

    def _apply_budget(
        self,
        prefix: list[TextMessage],
        history: list[TextMessage],
        user_message: str,
    ) -> list[TextMessage]:
        """Cap the whole context (prefix + history + user) at ``CHAR_BUDGET``.

        Oldest history is dropped first. If the pinned prefix (system prompt,
        memory block, summary) still cannot fit, it is truncated with a marker
        so the model knows its context was shortened.
        """
        budget = self.CHAR_BUDGET
        user_content = user_message
        if len(user_content) > budget:
            marker = "\n\n[message truncated to fit the model budget]"
            user_content = user_content[: max(0, budget - len(marker))] + marker
        user_msg = TextMessage(role="user", content=user_content)

        prefix_len = sum(len(m.content) for m in prefix)
        history_allowance = max(0, budget - len(user_content) - prefix_len)
        selected: list[TextMessage] = []
        used = 0
        # Walk newest-first and keep a contiguous block that fits.
        for message in reversed(history):
            if used + len(message.content) <= history_allowance:
                selected.append(message)
                used += len(message.content)
            else:
                break
        selected.reverse()

        prefix_allowance = max(0, budget - len(user_content) - used)
        if prefix_len > prefix_allowance:
            prefix = self._truncate_prefix(prefix, prefix_allowance)

        result = list(prefix)
        result.extend(selected)
        result.append(user_msg)
        total = sum(len(m.content) for m in result)
        logger.info(
            "context assembled: %s chars ~%s tokens (budget %s)",
            total,
            total // 4,
            self.token_budget,
        )
        return result

    def _apply_budget_to_assembled(
        self,
        prefix: list[TextMessage],
        history: list[TextMessage],
    ) -> list[TextMessage]:
        """Cap total context at CHAR_BUDGET, dropping oldest history first."""
        budget = self.CHAR_BUDGET
        prefix_len = sum(len(m.content) for m in prefix)
        history_allowance = max(0, budget - prefix_len)
        selected: list[TextMessage] = []
        used = 0
        for message in reversed(history):
            if used + len(message.content) <= history_allowance:
                selected.append(message)
                used += len(message.content)
            else:
                break
        selected.reverse()

        prefix_allowance = max(0, budget - used)
        if prefix_len > prefix_allowance:
            prefix = self._truncate_prefix(prefix, prefix_allowance)

        result = list(prefix)
        result.extend(selected)
        return result

    @staticmethod
    def _truncate_prefix(
        prefix: list[TextMessage], allowance: int
    ) -> list[TextMessage]:
        """Trim the pinned prefix to ``allowance`` chars, preserving order."""
        remaining = max(0, allowance)
        trimmed: list[TextMessage] = []
        for message in prefix:
            content = message.content
            if remaining <= 0:
                break
            if len(content) <= remaining:
                trimmed.append(message)
                remaining -= len(content)
                continue
            if remaining <= len(TRUNCATION_MARKER):
                trimmed.append(
                    TextMessage(role=message.role, content=TRUNCATION_MARKER[:remaining])
                )
            else:
                keep = remaining - len(TRUNCATION_MARKER)
                trimmed.append(
                    TextMessage(
                        role=message.role,
                        content=content[:keep] + TRUNCATION_MARKER,
                    )
                )
            remaining = 0
            break
        return trimmed
