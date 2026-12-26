"""Notes module descriptor: quick notes, voice notes, and agent tools."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.module_system import ModuleToolContext, PotaetoModule
from app.modules.notes.api import router as notes_router
from app.modules.notes.tools import NoteTools


def _tools(ctx: ModuleToolContext) -> Mapping[str, Any]:
    return NoteTools(ctx.db).as_tool_map()


MODULE = PotaetoModule(
    id="notes",
    title="Notes",
    summary="Quick notes and audio notes with tags, recall, and agent tools.",
    order=20,
    routers=(notes_router,),
    tools=_tools,
)
