"""Library module descriptor: audiobooks, playback, imports, and reading sync."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.module_system import ModuleToolContext, PotaetoModule
from app.modules.library import lifecycle
from app.modules.library.reading.settings import reading_settings
from app.modules.library.settings import library_settings
from app.modules.library.tools import LibraryTools
from app.modules.library.tools_reading import ReadingTools


def _tools(ctx: ModuleToolContext) -> Mapping[str, Any]:
    tools: dict[str, Any] = {}
    if library_settings().enabled:
        tools.update(LibraryTools(ctx.db).as_tool_map())
    if reading_settings().enabled:
        tools.update(ReadingTools(ctx.db).as_tool_map())
    return tools


MODULE = PotaetoModule(
    id="library",
    title="Library & Reading",
    summary=(
        "Audiobook library ingestion, transcoding, HLS/range playback, "
        "media tickets, and Kindle reading sync."
    ),
    order=25,
    routers=lifecycle.configured_routers,
    tools=_tools,
    startup=lifecycle.startup,
    shutdown=lifecycle.shutdown,
)
