"""Polestar module descriptor: goals, milestones, progress, and tools."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.module_system import ModuleToolContext, PotaetoModule
from app.modules.polestar.api import router as polestar_router
from app.modules.polestar.tools import PolestarTools


def _tools(ctx: ModuleToolContext) -> Mapping[str, Any]:
    return PolestarTools(ctx.db).as_tool_map()


MODULE = PotaetoModule(
    id="polestar",
    title="Polestar",
    summary="Goal tracking with milestones, progress check-ins, timelines, and agent tools.",
    order=30,
    routers=(polestar_router,),
    tools=_tools,
)
