"""Memory module descriptor: durable governed memory, graphs, and briefings."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.module_system import ModuleToolContext, PotaetoModule
from app.modules.memory import runtime
from app.modules.memory.api import router as memory_router
from app.modules.memory.api_executive import router as executive_router
from app.modules.memory.tools import MemoryTools


def _tools(ctx: ModuleToolContext) -> Mapping[str, Any]:
    return MemoryTools(ctx.db, default_scope=ctx.memory_scope).as_tool_map()


MODULE = PotaetoModule(
    id="memory",
    title="Memory",
    summary=(
        "Durable governed memory lifecycle, FTS/vector retrieval, knowledge "
        "graph, markdown indexer, memory tools, and executive briefings."
    ),
    order=10,
    depends_on=("hardware",),
    routers=(memory_router, executive_router),
    tools=_tools,
    startup=runtime.startup,
    shutdown=runtime.shutdown,
)
