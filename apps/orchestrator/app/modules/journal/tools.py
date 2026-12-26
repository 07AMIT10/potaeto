"""Internal journal job tools (scheduler job runner only).

Mirrors the wearables ``wearables_rollup`` doctrine: the seeded
missed-day job needs a callable that exists in the background registry,
while interactive turns never advertise it. The tool performs the
check-and-send itself (see ``app.modules.journal.reminders``) because a plain
``notify`` step cannot branch on whether yesterday was captured.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)

#: Sends one text to the allowlisted Telegram chats; False = unavailable.
JournalSend = Callable[[str], Awaitable[bool] | bool]


async def _default_telegram_send(text: str) -> bool:
    """Send via the configured bot; False when Telegram is not configured."""
    from app.config import get_settings

    telegram = get_settings().telegram
    if not telegram.enabled:
        return False

    def _send_all() -> bool:
        from app.telegram.client import TelegramClient

        client = TelegramClient(telegram.bot_token)
        try:
            for chat_id in telegram.allowed_chat_ids:
                client.send_message(int(chat_id), text)
        finally:
            client.close()
        return True

    return await asyncio.to_thread(_send_all)


class JournalTools:
    """Job-runner-only journal tools bound to a DB connection."""

    def __init__(
        self, db: sqlite3.Connection, send: JournalSend | None = None
    ) -> None:
        self.db = db
        self._send = send

    async def journal_missed_day(self) -> dict[str, Any]:
        """Internal job tool: one next-morning nudge after a missed day.

        Registered only for the scheduler job runner (never interactive).
        Lazy import avoids a cycle (reminders imports scheduler plumbing).
        """
        from app.modules.journal.reminders import run_journal_missed_day_check

        send = self._send or _default_telegram_send
        return await run_journal_missed_day_check(self.db, send=send)

    def as_job_tool_map(self) -> dict[str, Callable[..., Any]]:
        """Return only the internal missed-day tool for the job runner."""
        return {"journal_missed_day": self.journal_missed_day}


__all__ = ["JournalTools"]
