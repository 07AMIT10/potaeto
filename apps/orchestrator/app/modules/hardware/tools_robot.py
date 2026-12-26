"""First-class agent tools for physical robot embodiment and gestures.

Exposes physical desk robot actuation tools:
- robot_nod: Pitch head nod
- robot_wave: Expressive arm wave
- robot_look_at: Target yaw/pitch orientation
- robot_express: Affective cognitive lighting/posture/sound
- robot_chime: Piezo audio melodies

Firmware honesty
----------------
The deployed compatibility firmware implements exactly two Protocol v1
commands: ``ping`` and ``led``. It has no motion, expression, or chime
commands, so the board answers ``{"ok": false, "error": "Unknown command: ..."}``.
These tools keep sending the request (a future firmware may support it) but
surface the rejection as ``ok: false`` with the supported-command list. They
never translate a rejected command into success, and the agent must not claim
that the robot nodded, waved, expressed, or chimed when the firmware refused.
"""

from __future__ import annotations

import logging
from typing import Any

from app.modules.hardware.unified_bridge import UnifiedRobotBridge, get_unified_bridge

logger = logging.getLogger(__name__)

#: Commands the compatibility sketch actually implements.
FIRMWARE_SUPPORTED_COMMANDS = ("ping", "led")
FIRMWARE_LIMITATION = (
    "The compatibility firmware implements only 'ping' and 'led'; "
    "motion, expression, and chime commands are not available."
)


def _firmware_result(result: Any) -> Any:
    """Annotate a firmware rejection so no caller can mistake it for success."""
    if not isinstance(result, dict) or result.get("ok") is not False:
        return result
    annotated = dict(result)
    if not annotated.get("error"):
        annotated["error"] = "Firmware rejected the command"
    annotated["firmware_supported_commands"] = list(FIRMWARE_SUPPORTED_COMMANDS)
    annotated["firmware_limitation"] = FIRMWARE_LIMITATION
    return annotated


async def robot_nod(
    count: int = 1,
    angle: int = 25,
    duration_ms: int = 400,
    *,
    bridge: UnifiedRobotBridge | None = None,
) -> dict[str, Any]:
    """Execute head pitch nod gesture on the physical desk robot."""
    b_inst = bridge or get_unified_bridge()
    if not b_inst.is_connected:
        return {"ok": False, "error": "Robot hardware not connected"}
    return _firmware_result(
        await b_inst.nod(count=count, angle=angle, duration_ms=duration_ms)
    )


async def robot_wave(
    count: int = 3,
    duration_ms: int = 800,
    *,
    bridge: UnifiedRobotBridge | None = None,
) -> dict[str, Any]:
    """Execute expressive arm wave gesture on the physical desk robot."""
    b_inst = bridge or get_unified_bridge()
    if not b_inst.is_connected:
        return {"ok": False, "error": "Robot hardware not connected"}
    return _firmware_result(await b_inst.wave(count=count, duration_ms=duration_ms))


async def robot_look_at(
    pan: float = 90.0,
    tilt: float = 90.0,
    duration_ms: int = 500,
    *,
    bridge: UnifiedRobotBridge | None = None,
) -> dict[str, Any]:
    """Orient the physical robot head to specified yaw (pan) and pitch (tilt) in degrees."""
    b_inst = bridge or get_unified_bridge()
    if not b_inst.is_connected:
        return {"ok": False, "error": "Robot hardware not connected"}
    return _firmware_result(
        await b_inst.look_at(pan=pan, tilt=tilt, duration_ms=duration_ms)
    )


async def robot_express(
    state: str,
    *,
    bridge: UnifiedRobotBridge | None = None,
) -> dict[str, Any]:
    """Trigger affective cognitive state expression (lighting, posture, chime) on desk robot."""
    b_inst = bridge or get_unified_bridge()
    if not b_inst.is_connected:
        return {"ok": False, "error": "Robot hardware not connected"}
    return _firmware_result(await b_inst.express(state=state))


async def robot_chime(
    melody: str = "ping",
    *,
    bridge: UnifiedRobotBridge | None = None,
) -> dict[str, Any]:
    """Play a recognizable chime on the robot piezo buzzer (startup, alert, curious, happy, success, ping)."""
    b_inst = bridge or get_unified_bridge()
    if not b_inst.is_connected:
        return {"ok": False, "error": "Robot hardware not connected"}
    return _firmware_result(await b_inst.play_chime(melody=melody))


class RobotTools:
    """Agent tool wrapper for physical robot embodiment."""

    def __init__(self, bridge: UnifiedRobotBridge | None = None) -> None:
        self.bridge = bridge

    async def robot_nod(
        self, count: int = 1, angle: int = 25, duration_ms: int = 400
    ) -> dict[str, Any]:
        return await robot_nod(count=count, angle=angle, duration_ms=duration_ms, bridge=self.bridge)

    async def robot_wave(
        self, count: int = 3, duration_ms: int = 800
    ) -> dict[str, Any]:
        return await robot_wave(count=count, duration_ms=duration_ms, bridge=self.bridge)

    async def robot_look_at(
        self, pan: float = 90.0, tilt: float = 90.0, duration_ms: int = 500
    ) -> dict[str, Any]:
        return await robot_look_at(pan=pan, tilt=tilt, duration_ms=duration_ms, bridge=self.bridge)

    async def robot_express(self, state: str) -> dict[str, Any]:
        return await robot_express(state=state, bridge=self.bridge)

    async def robot_chime(self, melody: str = "ping") -> dict[str, Any]:
        return await robot_chime(melody=melody, bridge=self.bridge)

    def as_tool_map(self) -> dict[str, Any]:
        """Return the dictionary of agent tools for registration."""
        return {
            "robot_nod": self.robot_nod,
            "robot_wave": self.robot_wave,
            "robot_look_at": self.robot_look_at,
            "robot_express": self.robot_express,
            "robot_chime": self.robot_chime,
        }
