"""Context MCP module descriptor: read-only personal context server.

The MCP server is a standalone stdio/HTTP entry point (not mounted in the core
FastAPI app), so this descriptor carries no routers or tools.
"""

from __future__ import annotations

from app.module_system import PotaetoModule

MODULE = PotaetoModule(
    id="mcp",
    title="Context MCP",
    summary=(
        "Read-only Potaeto context server over stdio (SSH) and loopback HTTP: "
        "bounded memory/notes/journal/telemetry search and SQL allowlists."
    ),
    order=90,
)
