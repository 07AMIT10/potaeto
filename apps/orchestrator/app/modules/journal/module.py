"""Self Journal module descriptor: capture vault, transcription, summaries."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.module_system import ModuleToolContext, PotaetoModule
from app.modules.journal import runtime
from app.modules.journal.api import router as journal_router
from app.modules.journal.tools import JournalTools


def _tools(ctx: ModuleToolContext) -> Mapping[str, Any]:
    # Job-runner-only doctrine: the seeded next-morning nudge job needs this
    # callable; interactive turns never advertise it.
    if not ctx.include_journal_jobs:
        return {}
    return JournalTools(ctx.db).as_job_tool_map()


MODULE = PotaetoModule(
    id="journal",
    title="Self Journal",
    summary=(
        "Private daily video/audio journal: device-first vault sync, "
        "transcription, summaries, reminders, and backup/offload."
    ),
    order=40,
    depends_on=("library", "memory"),
    routers=(journal_router,),
    tools=_tools,
    startup=runtime.startup,
)
