"""Movement module descriptor: walk archive, analytics, routes, and tools."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.module_system import ModuleToolContext, PotaetoModule
from app.modules.movement.api import router as movement_router
from app.modules.movement.tools import MovementTools


def _tools(ctx: ModuleToolContext) -> Mapping[str, Any]:
    # Movement is a silent archive: only an interactive chat turn may
    # advertise its tools. Background agents keep the default (empty).
    if not ctx.include_movement:
        return {}
    return MovementTools(ctx.db).as_tool_map()


MODULE = PotaetoModule(
    id="movement",
    title="Movement",
    summary=(
        "Private tap-to-start and automatic walk capture, GPX/TCX import, "
        "metrics pipeline, planned routes, and self-hosted maps."
    ),
    order=50,
    depends_on=("wearables",),
    routers=(movement_router,),
    tools=_tools,
)
