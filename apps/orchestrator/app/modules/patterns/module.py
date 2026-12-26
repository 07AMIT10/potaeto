"""Patterns module descriptor: awareness episodes and pattern tools."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.module_system import ModuleToolContext, PotaetoModule
from app.modules.patterns import runtime
from app.modules.patterns.api import router as patterns_router
from app.modules.patterns.service import PatternService
from app.modules.patterns.tools import PatternTools


def _tools(ctx: ModuleToolContext) -> Mapping[str, Any]:
    # Awareness tools are only advertised when the caller supplied telemetry
    # store paths; old callers and tests without them keep the historical set.
    if ctx.telemetry_db_path is None and ctx.host_db_path is None:
        return {}
    service = PatternService(
        ctx.db,
        telemetry_db_path=ctx.telemetry_db_path,
        host_db_path=ctx.host_db_path,
        timezone=ctx.awareness_timezone,
    )
    return PatternTools(ctx.db, service, timezone=ctx.awareness_timezone).as_tool_map()


MODULE = PotaetoModule(
    id="patterns",
    title="Insights & Awareness",
    summary=(
        "Deterministic telemetry pattern detection, clustered awareness "
        "episodes, prompt summaries, and proactive note tools."
    ),
    order=80,
    depends_on=("hardware", "telemetry"),
    routers=(patterns_router,),
    tools=_tools,
    startup=runtime.startup,
    shutdown=runtime.shutdown,
)
