"""Papers module descriptor: paper ingestion, context graph, explainers, tools."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.module_system import ModuleAppContext, ModuleToolContext, PotaetoModule
from app.modules.papers import runtime
from app.modules.papers.api import router as papers_router
from app.modules.papers.tools import PaperJobTools, PaperTools


def _configure(app, ctx: ModuleAppContext) -> None:
    runtime.configure(app, ctx.settings, ctx.db)


def _tools(ctx: ModuleToolContext) -> Mapping[str, Any]:
    if ctx.paper_service is None:
        return {}
    tools: dict[str, Any] = dict(PaperTools(ctx.paper_service).as_tool_map())
    if ctx.include_paper_jobs:
        # Write/orchestration tools for the TaskEngine DAG and the seeded
        # consolidation job only; never advertised to interactive turns.
        tools.update(PaperJobTools(ctx.paper_service).as_job_tool_map())
    return tools


MODULE = PotaetoModule(
    id="papers",
    title="Papers",
    summary=(
        "Research paper ingestion, parsing, knowledge context, interactive "
        "explainers, calibration, and read-only/job agent tools."
    ),
    order=55,
    depends_on=("memory",),
    routers=(papers_router,),
    tools=_tools,
    configure=_configure,
    startup=runtime.startup,
    shutdown=runtime.shutdown,
)
