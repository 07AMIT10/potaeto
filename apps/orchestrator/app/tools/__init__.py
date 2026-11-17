"""Agent tool implementations."""

from app.tools.lens_mcp import (
    LensMcpClient,
    LensMcpError,
    LensResearchTools,
    LensSidecarUnavailableError,
    get_default_lens_client,
    get_default_lens_tools,
    lens_fetch,
    lens_research,
    lens_verify,
    set_default_lens_client,
)
from app.tools.monitor import MonitorTools
from app.tools.registry import ApprovalRequiredError, ToolDefinition, ToolRegistry
from app.tools.robot import (
    RobotTools,
    robot_chime,
    robot_express,
    robot_look_at,
    robot_nod,
    robot_wave,
)
from app.tools.run_command import run_command, run_sandboxed_command
from app.tools.vision import (
    VisionTools,
    camera_snapshot,
    screen_capture,
)

__all__ = [
    "ApprovalRequiredError",
    "LensMcpClient",
    "LensMcpError",
    "LensResearchTools",
    "LensSidecarUnavailableError",
    "MonitorTools",
    "RobotTools",
    "ToolDefinition",
    "ToolRegistry",
    "VisionTools",
    "camera_snapshot",
    "get_default_lens_client",
    "get_default_lens_tools",
    "lens_fetch",
    "lens_research",
    "lens_verify",
    "robot_chime",
    "robot_express",
    "robot_look_at",
    "robot_nod",
    "robot_wave",
    "run_command",
    "run_sandboxed_command",
    "screen_capture",
    "set_default_lens_client",
]
