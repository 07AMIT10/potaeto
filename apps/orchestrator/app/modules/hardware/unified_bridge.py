"""Unified Robot Bridge with hot-failover between USB CDC and BLE NUS.

Provides transparent fallback across physical transport channels:
1. USB Serial CDC (`/dev/potaeto-arduino`, `/dev/ttyACM0`) preferred for wired desk operation.
2. BLE Nordic UART Service (NUS) wireless connection for untethered rover/desk operation.
3. High-level actuation methods (`nod`, `wave`, `look_at`, `express`, `play_chime`, `set_led`).
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import Any

from app.modules.hardware.arduino import ArduinoBridge, is_timeout_result
from app.modules.hardware.ble_bridge import BleBridge

logger = logging.getLogger(__name__)

_global_unified_bridge: UnifiedRobotBridge | None = None


def get_unified_bridge() -> UnifiedRobotBridge:
    """Return the global UnifiedRobotBridge instance, creating a fallback if unset."""
    global _global_unified_bridge
    if _global_unified_bridge is None:
        _global_unified_bridge = UnifiedRobotBridge()
    return _global_unified_bridge


def set_unified_bridge(bridge: UnifiedRobotBridge | None) -> None:
    """Explicitly assign the active UnifiedRobotBridge instance."""
    global _global_unified_bridge
    _global_unified_bridge = bridge


class UnifiedRobotBridge:
    """Unified bridge offering transparent hot-failover between USB CDC and BLE NUS."""

    def __init__(
        self,
        usb_bridge: ArduinoBridge | None = None,
        ble_bridge: BleBridge | None = None,
        db: sqlite3.Connection | None = None,
        preferred_transport: str = "usb",
    ) -> None:
        self.db = db
        self.usb_bridge = usb_bridge if usb_bridge is not None else ArduinoBridge(db=db)
        self.ble_bridge = ble_bridge if ble_bridge is not None else BleBridge(db=db)
        self.preferred_transport = preferred_transport

    @property
    def is_connected(self) -> bool:
        """True if either USB CDC or BLE NUS is connected."""
        return self.usb_bridge.is_connected or self.ble_bridge.is_connected

    @property
    def connected(self) -> bool:
        """Alias for is_connected."""
        return self.is_connected

    @property
    def active_transport(self) -> str:
        """Current primary active transport: 'usb', 'ble', or 'none'."""
        if self.preferred_transport == "ble":
            if self.ble_bridge.is_connected:
                return "ble"
            if self.usb_bridge.is_connected:
                return "usb"
            return "none"

        if self.usb_bridge.is_connected:
            return "usb"
        if self.ble_bridge.is_connected:
            return "ble"
        return "none"

    @property
    def latest_telemetry(self) -> dict[str, Any]:
        """Aggregate latest sensor & robot telemetry from the active transport."""
        transport = self.active_transport
        data: dict[str, Any]
        if transport == "usb":
            data = dict(self.usb_bridge.latest_telemetry)
        elif transport == "ble":
            data = dict(self.ble_bridge.latest_telemetry)
        else:
            # Fall back to whichever bridge has any cached readings
            data = dict(self.usb_bridge.latest_telemetry or self.ble_bridge.latest_telemetry)

        data["transport"] = transport
        data["connected"] = self.is_connected
        return data

    @property
    def port(self) -> str | None:
        """Configured/resolved USB serial port, if the USB bridge exposes one."""
        return getattr(self.usb_bridge, "port", None)

    @property
    def _health_bridge(self) -> Any:
        """Bridge whose health fields should describe the active transport."""
        if self.active_transport == "ble":
            return self.ble_bridge
        if self.active_transport == "usb":
            return self.usb_bridge
        return self.usb_bridge or self.ble_bridge

    @property
    def last_telemetry_at(self) -> float | None:
        """Unix timestamp of the most recent telemetry frame on the active transport."""
        return getattr(self._health_bridge, "last_telemetry_at", None)

    @property
    def last_command_at(self) -> float | None:
        """Unix timestamp of the most recent acknowledged command."""
        return getattr(self._health_bridge, "last_command_at", None)

    @property
    def last_error(self) -> str | None:
        """Most recent transport/handshake error on the active transport."""
        return getattr(self._health_bridge, "last_error", None)

    @property
    def protocol_version(self) -> int | None:
        """Protocol version reported by the active transport, if known."""
        return getattr(self._health_bridge, "protocol_version", None)

    # -- Lifecycle Management --------------------------------------------

    async def connect(self) -> bool:
        """Attempt connection on both USB and BLE transports."""
        usb_ok = await self.usb_bridge.connect()
        ble_ok = await self.ble_bridge.connect()
        return usb_ok or ble_ok

    async def disconnect(self) -> None:
        """Disconnect both USB and BLE bridges."""
        await asyncio.gather(
            self.usb_bridge.disconnect(),
            self.ble_bridge.disconnect(),
            return_exceptions=True,
        )

    async def run_reconnect_loop(self, poll_interval: float = 3.0) -> None:
        """Concurrently maintain reconnection loops on both transports."""
        await asyncio.gather(
            self.usb_bridge.run_reconnect_loop(poll_interval),
            self.ble_bridge.run_reconnect_loop(poll_interval * 1.5),
            return_exceptions=True,
        )

    # -- Transparent Hot-Failover Command Dispatch -----------------------

    async def send_command(
        self,
        cmd: str,
        params: dict[str, Any] | None = None,
        *,
        cmd_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send command via active transport with automatic failover to the secondary."""
        primary_name = self.active_transport
        if primary_name == "none":
            return {
                "ok": False,
                "error": "Robot hardware not connected (USB and BLE unavailable)",
            }

        primary = self.usb_bridge if primary_name == "usb" else self.ble_bridge
        backup = self.ble_bridge if primary_name == "usb" else self.usb_bridge
        backup_name = "ble" if primary_name == "usb" else "usb"

        # Try primary transport
        res = await primary.send_command(cmd, params, cmd_id=cmd_id, timeout=timeout)
        if isinstance(res, dict) and res.get("ok"):
            res = dict(res)
            res["transport"] = primary_name
            return res

        # Primary failed; try hot-failover to backup if connected
        if backup.is_connected:
            logger.warning(
                "Primary transport %s failed for command %s (%s); failing over to %s",
                primary_name,
                cmd,
                res.get("error"),
                backup_name,
            )
            backup_res = await backup.send_command(cmd, params, cmd_id=cmd_id, timeout=timeout)
            if isinstance(backup_res, dict):
                backup_res = dict(backup_res)
                backup_res["transport"] = backup_name
                backup_res["failover"] = True
            return backup_res

        # No backup available
        if isinstance(res, dict):
            res = dict(res)
            res["transport"] = primary_name
        return res

    # -- High-Level Robot Actuation & Expression Methods -----------------

    async def nod(
        self,
        count: int = 1,
        angle: int = 25,
        duration_ms: int = 400,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Perform head pitch nod gesture."""
        return await self.send_command(
            "nod",
            {"count": count, "angle": angle, "duration_ms": duration_ms},
            timeout=timeout,
        )

    async def wave(
        self,
        count: int = 3,
        duration_ms: int = 800,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Perform expressive arm wave gesture."""
        return await self.send_command(
            "wave",
            {"count": count, "duration_ms": duration_ms},
            timeout=timeout,
        )

    async def look_at(
        self,
        pan: float | int,
        tilt: float | int,
        duration_ms: int = 500,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Orient robot head to target base yaw (pan) and pitch (tilt) angles."""
        return await self.send_command(
            "look_at",
            {"pan": int(round(pan)), "tilt": int(round(tilt)), "duration_ms": duration_ms},
            timeout=timeout,
        )

    async def express(
        self,
        state: str,
        duration_ms: int | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Set affective cognitive state (listening, thinking, speaking, alert, curious, idle)."""
        params: dict[str, Any] = {"state": state.lower()}
        if duration_ms is not None:
            params["duration_ms"] = duration_ms
        return await self.send_command("express", params, timeout=timeout)

    async def play_chime(
        self,
        melody: str = "ping",
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Play a piezo melody chime (startup, alert, curious, happy, success, ping)."""
        return await self.send_command("chime", {"melody": melody.lower()}, timeout=timeout)

    async def set_led(
        self,
        r: int,
        g: int,
        b: int,
        pattern: str = "solid",
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Set RGB affective LED lighting (active-low inversion handled transparently).

        A lost ACK is retried once: the write is idempotent, and the E2E saw
        intermittent 3 s timeouts on otherwise-healthy firmware. Only a timeout
        is retried; rejections and write failures return immediately.
        """
        params = {"r": r, "g": g, "b": b, "pattern": pattern}
        result = await self.send_command("led", params, timeout=timeout)
        if not is_timeout_result(result):
            return result

        logger.info("Retrying LED command once after an ACK timeout")
        retry = await self.send_command("led", dict(params), timeout=timeout)
        if isinstance(retry, dict):
            retry = dict(retry)
            retry["retried_after_timeout"] = True
            retry["attempts"] = 2
            retry["first_error"] = result.get("error")
        return retry
