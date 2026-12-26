"""Build an :class:`AgentLoop` from resolved provider candidates.

Both the HTTP chat route and the Telegram bot construct a loop per turn. Keeping
the selection here means they agree on failover order, the chosen model's tool
capability, and the context budget derived from its catalog window.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from app.agent.context import compute_context_budget
from app.agent.loop import AgentLoop, TurnQueue
from app.config import Settings
from app.db.repositories.approvals import ApprovalRepo
from app.module_system import ModuleToolContext, discover_modules
from app.providers.registry import (
    ProviderChoice,
    build_provider,
    first_model_info,
)
from app.tools.lens_mcp import LensResearchTools
from app.tools.monitor import MonitorTools
from app.tools.registry import ToolRegistry
from app.tools.run_command import run_command


def build_tool_registry(
    db: sqlite3.Connection,
    *,
    memory_scope: str = "global",
    allowed: set[str] | None = None,
    task_engine: Any = None,
    include_movement: bool = False,
    include_wearables: bool = False,
    include_wearables_jobs: bool = False,
    include_journal_jobs: bool = False,
    telemetry_db_path: str | Path | None = None,
    host_db_path: str | Path | None = None,
    awareness_timezone: str = "UTC",
    paper_service: Any = None,
    include_paper_jobs: bool = False,
) -> ToolRegistry:
    """Build the standard agent tool set for a connection and memory scope.

    The chat loop and the scheduler's job runner share this set: memory
    governance, host/network monitors, Lens research, Arduino controls, robot
    embodiment, vision, and the sandboxed `run_command` (approval-gated). The
    approval repo is bound to the same connection, so a scheduled tool call is
    governed exactly like a chat tool call.

    ``allowed`` restricts the result to a read-only profile's allowlist. When a
    ``task_engine`` is supplied, the background-task tools are registered too;
    without one they are omitted rather than advertised and failing.

    ``include_movement`` is opt-in and defaults to false: movement is a silent
    archive, so only an interactive chat turn may advertise its tools. The task
    engine, the job runner, and background profiles keep the default, which is
    what keeps movement out of proactive work. ``include_wearables`` follows
    the movement rule exactly: interactive chat/telegram turns only.

    ``telemetry_db_path``/``host_db_path`` add the Insights awareness tools.
    They are optional so old callers and tests keep their exact tool set; when
    neither is supplied the pattern tools are omitted entirely.
    """
    # Kernel tools always exist; feature tools come from module descriptors.
    tools: dict[str, Any] = {
        **MonitorTools(db).as_tool_map(),
        **LensResearchTools().as_tool_map(),
        "run_command": run_command,
    }
    ctx = ModuleToolContext(
        db=db,
        memory_scope=memory_scope,
        allowed=allowed,
        task_engine=task_engine,
        include_movement=include_movement,
        include_wearables=include_wearables,
        include_wearables_jobs=include_wearables_jobs,
        include_journal_jobs=include_journal_jobs,
        telemetry_db_path=telemetry_db_path,
        host_db_path=host_db_path,
        awareness_timezone=awareness_timezone,
        paper_service=paper_service,
        include_paper_jobs=include_paper_jobs,
    )
    for module in discover_modules():
        if module.tools is None:
            continue
        contributed = module.tools(ctx)
        for name, handler in contributed.items():
            if name in tools:
                raise RuntimeError(
                    f"tool {name!r} from module {module.id!r} collides with an existing tool"
                )
            tools[name] = handler
    if task_engine is not None:
        from app.tools.tasks import TaskTools

        for name, handler in TaskTools(task_engine).as_tool_map().items():
            if name in tools:
                raise RuntimeError(
                    f"task tool {name!r} collides with an existing tool"
                )
            tools[name] = handler
    if allowed is not None:
        tools = {name: fn for name, fn in tools.items() if name in allowed}
    return ToolRegistry.from_tool_map(tools, approval_repo=ApprovalRepo(db))

def choices_from_state(state: Any) -> list[ProviderChoice]:
    """Return resolved candidates, or a registration-order fallback.

    ``provider_candidates`` is populated at startup (and by the model picker).
    Tests and boot-failure paths may only have a registry, so every registered
    provider becomes a candidate with unknown catalog metadata.
    """
    choices = getattr(state, "provider_candidates", None) or []
    if choices:
        return list(choices)
    registry = getattr(state, "providers", None)
    if registry is None:
        return []
    return [
        ProviderChoice(registry.get(name))
        for name in registry.names()
        if registry.get(name) is not None
    ]


def build_agent_loop(
    db: sqlite3.Connection,
    choices: list[ProviderChoice],
    model: str,
    *,
    queue: TurnQueue | None = None,
    max_tokens: int | None = None,
    settings: Settings | None = None,
    task_engine: Any = None,
    include_movement: bool = False,
    include_wearables: bool = False,
    telemetry_db_path: str | Path | None = None,
    host_db_path: str | Path | None = None,
    paper_service: Any = None,
) -> AgentLoop:
    """Construct a loop for the selected model, honoring its catalog entry.

    ``include_movement``/``include_wearables`` are passed only by interactive
    chat turns; background agents keep the default so movement/wearables
    tools never reach scheduled work.

    When awareness is enabled the loop is given a registry built with the
    supplied telemetry/host paths, so a chat turn can call ``pattern_name`` and
    ``awareness_context``. The same settings and paths also reach the context
    builder, so the prompt summary never re-resolves a different store. Callers
    pass the app-state paths they actually opened; with awareness off the
    historical lazy registry path is unchanged.
    """
    if not choices:
        raise LookupError("no provider configured")
    resolved = settings or Settings()
    info = first_model_info(choices)
    context_budget = compute_context_budget(
        info.context_length if info else None,
        resolved.max_output_tokens,
        resolved.context_ceiling_tokens,
        resolved.context_floor_tokens,
    )
    # The app-state paths win because they are what the lifespan actually
    # opened; a direct caller that only supplied Settings still gets a usable
    # default from the same object.
    telemetry_path = telemetry_db_path or resolved.telemetry_db_path or None
    host_path = host_db_path or resolved.host_db_path or None
    tools: ToolRegistry | None = None
    if resolved.awareness_enabled:
        tools = build_tool_registry(
            db,
            memory_scope=resolved.memory_scope,
            task_engine=task_engine,
            include_movement=include_movement,
            include_wearables=include_wearables,
            telemetry_db_path=telemetry_path,
            host_db_path=host_path,
            awareness_timezone=resolved.user_tz,
            paper_service=paper_service,
        )
    return AgentLoop(
        db,
        build_provider(choices),
        model=model,
        tools=tools,
        queue=queue,
        max_tokens=max_tokens,
        context_budget=context_budget,
        memory_scope=resolved.memory_scope,
        supports_tools=None if info is None else info.supports_tools,
        task_engine=task_engine,
        include_movement=include_movement,
        include_wearables=include_wearables,
        settings=resolved,
        telemetry_db_path=telemetry_path,
        host_db_path=host_path,
        paper_service=paper_service,
    )
