"""Telemetry module descriptor: durable sensor + host stores and maintenance."""

from __future__ import annotations

from app.module_system import ModuleAppContext, PotaetoModule
from app.modules.telemetry import runtime


def _configure(app, ctx: ModuleAppContext) -> None:
    runtime.configure(app, ctx.settings, ctx.db)


MODULE = PotaetoModule(
    id="telemetry",
    title="Telemetry",
    summary=(
        "Single-writer sensor and host telemetry stores, rollup maintenance, "
        "retention pruning, and normalized read helpers."
    ),
    order=5,
    configure=_configure,
    startup=runtime.startup,
    shutdown=runtime.shutdown,
)
