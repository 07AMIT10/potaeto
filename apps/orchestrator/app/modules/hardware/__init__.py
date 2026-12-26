"""Hardware module public API."""

from app.modules.hardware.alerts import (
    EnvironmentalAlert,
    get_alert_manager,
)
from app.modules.hardware.api import HistoryCache
from app.modules.hardware.arduino import ArduinoBridge
from app.modules.hardware.ble_bridge import BleBridge
from app.modules.hardware.tools_arduino import ArduinoTools
from app.modules.hardware.tools_robot import (
    RobotTools,
    robot_chime,
    robot_express,
    robot_look_at,
    robot_nod,
    robot_wave,
)
from app.modules.hardware.tools_vision import (
    VisionTools,
    camera_snapshot,
    screen_capture,
)
from app.modules.hardware.unified_bridge import (
    UnifiedRobotBridge,
    get_unified_bridge,
    set_unified_bridge,
)

__all__ = [
    "ArduinoBridge",
    "ArduinoTools",
    "BleBridge",
    "EnvironmentalAlert",
    "HistoryCache",
    "RobotTools",
    "UnifiedRobotBridge",
    "VisionTools",
    "camera_snapshot",
    "get_alert_manager",
    "get_unified_bridge",
    "robot_chime",
    "robot_express",
    "robot_look_at",
    "robot_nod",
    "robot_wave",
    "screen_capture",
    "set_unified_bridge",
]
