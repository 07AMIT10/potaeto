"""Hardware module descriptor: sensor bridges, robot actuation, vision tools."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.module_system import ModuleAppContext, ModuleToolContext, PotaetoModule
from app.modules.hardware import runtime
from app.modules.hardware.api import router as hardware_router
from app.modules.hardware.api_robot import router as robot_router
from app.modules.hardware.api_vision import router as vision_router
from app.modules.hardware.tools_arduino import ArduinoTools
from app.modules.hardware.tools_robot import RobotTools
from app.modules.hardware.tools_vision import VisionTools


def _configure(app, ctx: ModuleAppContext) -> None:
    runtime.configure(app, ctx.settings, ctx.db)


def _tools(ctx: ModuleToolContext) -> Mapping[str, Any]:
    return {
        **ArduinoTools().as_tool_map(),
        **RobotTools().as_tool_map(),
        **VisionTools().as_tool_map(),
    }


MODULE = PotaetoModule(
    id="hardware",
    title="Hardware & Vision",
    summary=(
        "USB/BLE robot bridges, Arduino Protocol v1 actuation, telemetry "
        "history API, robot tools, and vision camera/screen capture."
    ),
    order=70,
    depends_on=("telemetry",),
    routers=(hardware_router, robot_router, vision_router),
    tools=_tools,
    configure=_configure,
    startup=runtime.startup,
    shutdown=runtime.shutdown,
)
