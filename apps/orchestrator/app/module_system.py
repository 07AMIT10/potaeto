"""Potaeto module system: descriptors, discovery, and lifecycle hooks.

Feature modules live in ``app.modules.<id>``. Each module package exposes a
``module.py`` with a single ``MODULE: PotaetoModule`` descriptor that declares
its routers, agent tools, middleware, and lifecycle hooks. The core never keeps
a hand-maintained list of modules: :func:`discover_modules` walks
``app.modules`` and orders descriptors topologically by ``depends_on``.

Contract
--------
* ``id`` must match the package directory name.
* ``depends_on`` names must exist; cycles are rejected with a clear error.
* ``order`` is the stable tie-break for independent modules (lower runs first).
* ``configure`` runs once while building the FastAPI app and may attach
  ``app.state`` resources owned by the module.
* ``startup`` / ``shutdown`` run inside the application lifespan (sync or async).
  Shutdown runs in reverse order so dependencies outlive their dependents.
* ``routers`` may be a sequence or a callable returning one, so a module can
  mount routes conditionally on its own settings.
* ``tools`` receives a :class:`ModuleToolContext` and returns a mapping of
  agent tool name to callable. The kernel applies the profile allowlist after
  all modules contribute.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from fastapi import APIRouter, FastAPI

ToolHandler = Callable[..., Any]
MiddlewareType = type[Any]


class ModuleSystemError(RuntimeError):
    """Raised when the module catalog is malformed or inconsistent."""


@dataclass(frozen=True)
class ModuleToolContext:
    """Everything a module needs to contribute agent tools for one registry."""

    db: sqlite3.Connection
    memory_scope: str = "global"
    allowed: set[str] | None = None
    task_engine: Any = None
    include_movement: bool = False
    include_wearables: bool = False
    include_wearables_jobs: bool = False
    include_journal_jobs: bool = False
    telemetry_db_path: Any = None
    host_db_path: Any = None
    awareness_timezone: str = "UTC"
    paper_service: Any = None
    include_paper_jobs: bool = False


@dataclass(frozen=True)
class ModuleAppContext:
    """Core objects available to a module's ``configure`` hook."""

    settings: Any
    db: sqlite3.Connection


@dataclass(frozen=True)
class PotaetoModule:
    """Declarative descriptor for one feature module."""

    id: str
    title: str
    summary: str = ""
    order: int = 100
    depends_on: tuple[str, ...] = ()
    routers: Sequence[APIRouter] | Callable[[], Sequence[APIRouter]] = ()
    tools: Callable[[ModuleToolContext], Mapping[str, ToolHandler]] | None = None
    asgi_middlewares: tuple[MiddlewareType, ...] = ()
    configure: Callable[[FastAPI, ModuleAppContext], None] | None = None
    startup: Callable[[FastAPI], Any] | None = None
    shutdown: Callable[[FastAPI], Any] | None = None

    def resolved_routers(self) -> tuple[APIRouter, ...]:
        routers = self.routers() if callable(self.routers) else self.routers
        return tuple(routers)


@lru_cache(maxsize=1)
def discover_modules() -> tuple[PotaetoModule, ...]:
    """Import every ``app.modules.<id>.module`` descriptor and order it.

    Modules are returned dependencies-first. Independent modules are ordered by
    ``(order, id)`` so route mounting and startup are deterministic.
    """
    import app.modules as modules_pkg

    discovered: dict[str, PotaetoModule] = {}
    for info in pkgutil.iter_modules(modules_pkg.__path__):
        if info.name.startswith("_") or not info.ispkg:
            continue
        module_name = f"{modules_pkg.__name__}.{info.name}.module"
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name == module_name:
                raise ModuleSystemError(
                    f"module package app.modules.{info.name} has no module.py descriptor"
                ) from exc
            raise
        descriptor = getattr(module, "MODULE", None)
        if not isinstance(descriptor, PotaetoModule):
            raise ModuleSystemError(
                f"{module_name} must define MODULE: PotaetoModule"
            )
        if descriptor.id != info.name:
            raise ModuleSystemError(
                f"{module_name} declares id {descriptor.id!r}; package name is {info.name!r}"
            )
        if descriptor.id in discovered:
            raise ModuleSystemError(f"duplicate module id {descriptor.id!r}")
        discovered[descriptor.id] = descriptor
    return _toposort(discovered)


def clear_module_cache() -> None:
    """Clear the discovery cache (used by tests and module tooling)."""
    discover_modules.cache_clear()


def _toposort(modules: Mapping[str, PotaetoModule]) -> tuple[PotaetoModule, ...]:
    for module in modules.values():
        for dep in module.depends_on:
            if dep not in modules:
                raise ModuleSystemError(
                    f"module {module.id!r} depends on unknown module {dep!r}"
                )
            if dep == module.id:
                raise ModuleSystemError(f"module {module.id!r} depends on itself")

    pending = dict(modules)
    ordered: list[PotaetoModule] = []
    satisfied: set[str] = set()
    while pending:
        ready = [
            module
            for module in pending.values()
            if all(dep in satisfied for dep in module.depends_on)
        ]
        if not ready:
            cycle = ", ".join(sorted(pending))
            raise ModuleSystemError(f"module dependency cycle among: {cycle}")
        # Pick the lowest-order ready module one at a time so independent
        # modules keep their declared priority while dependencies still run
        # first (a plain batch Kahn sort would hoist late independent modules).
        chosen = min(ready, key=lambda module: (module.order, module.id))
        ordered.append(chosen)
        satisfied.add(chosen.id)
        del pending[chosen.id]
    return tuple(ordered)


async def run_hook(hook: Callable[[FastAPI], Any] | None, app: FastAPI) -> None:
    """Call a sync or async lifecycle hook and await its result if needed."""
    if hook is None:
        return
    result = hook(app)
    if inspect.isawaitable(result):
        await result


def descriptor_summary(module: PotaetoModule) -> dict[str, Any]:
    """JSON-safe descriptor metadata for tooling and diagnostics."""
    return {
        "id": module.id,
        "title": module.title,
        "summary": module.summary,
        "order": module.order,
        "depends_on": list(module.depends_on),
        "routers": len(module.resolved_routers()),
        "has_tools": module.tools is not None,
        "asgi_middlewares": [mw.__name__ for mw in module.asgi_middlewares],
        "has_configure": module.configure is not None,
        "has_startup": module.startup is not None,
        "has_shutdown": module.shutdown is not None,
    }


__all__ = [
    "MiddlewareType",
    "ModuleAppContext",
    "ModuleSystemError",
    "ModuleToolContext",
    "PotaetoModule",
    "ToolHandler",
    "clear_module_cache",
    "descriptor_summary",
    "discover_modules",
    "run_hook",
]
