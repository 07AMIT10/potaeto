"""Wearables module descriptor: Wear OS edge-node backend + middleware."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.module_system import ModuleAppContext, ModuleToolContext, PotaetoModule
from app.modules.wearables import runtime
from app.modules.wearables.api import router as wearables_router
from app.modules.wearables.middleware import WearablesJsonBodyCapMiddleware
from app.modules.wearables.tools import WearablesTools


def _configure(app, ctx: ModuleAppContext) -> None:
    runtime.configure(app, ctx.settings, ctx.db)


def _tools(ctx: ModuleToolContext) -> Mapping[str, Any]:
    tools: dict[str, Any] = {}
    if ctx.include_wearables:
        # Interactive chat/telegram turns only: wearable reads are opt-in.
        tools.update(WearablesTools(ctx.db).as_tool_map())
    if ctx.include_wearables_jobs:
        # Job-runner-only internal recompute tool. The interactive read tools
        # stay out of background registries (silent-archive doctrine).
        tools.update(WearablesTools(ctx.db).as_job_tool_map())
    return tools


MODULE = PotaetoModule(
    id="wearables",
    title="Wearables",
    summary=(
        "Wear OS edge-node sessions, chunk uploads, body analytics, downlink "
        "commands/config, voice notes, and the dashboard API."
    ),
    order=60,
    depends_on=("memory", "notes", "voice"),
    routers=(wearables_router,),
    tools=_tools,
    asgi_middlewares=(WearablesJsonBodyCapMiddleware,),
    configure=_configure,
    startup=runtime.startup,
    shutdown=runtime.shutdown,
)
