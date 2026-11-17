"""Hardware interfaces and serial bridges for physical actuation."""

from app.hardware.arduino import ArduinoBridge
from app.hardware.ble_bridge import BleBridge
from app.hardware.unified_bridge import (
    UnifiedRobotBridge,
    get_unified_bridge,
    set_unified_bridge,
)

__all__ = [
    "ArduinoBridge",
    "BleBridge",
    "UnifiedRobotBridge",
    "get_unified_bridge",
    "set_unified_bridge",
]
