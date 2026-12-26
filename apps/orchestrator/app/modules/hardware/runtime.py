"""Hardware module runtime: history cache and robot bridge lifecycle."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from fastapi import FastAPI

from app.modules.hardware.api import HistoryCache
from app.modules.hardware.arduino import ArduinoBridge
from app.modules.hardware.ble_bridge import BleBridge
from app.modules.hardware.unified_bridge import UnifiedRobotBridge, set_unified_bridge

logger = logging.getLogger(__name__)


def configure(app: FastAPI, settings, db) -> None:
    """Attach the per-app history cache shared by hardware telemetry reads."""
    del settings, db
    app.state.telemetry_history_cache = HistoryCache()
    app.state.robot_bridge_task = None


def start_robot_bridge(
    app: FastAPI,
) -> tuple[UnifiedRobotBridge, asyncio.Task]:
    """Initialize the Unified Robot bridge (USB + BLE) and run its reconnect loop.

    Both transports receive the same telemetry writer: firmware frames arrive
    on whichever link is up, and the writer's dedupe window is what keeps a
    frame seen on both from being stored twice.
    """
    writer = app.state.telemetry_writer
    usb_bridge = ArduinoBridge(db=app.state.db, telemetry_writer=writer)
    ble_bridge = BleBridge(db=app.state.db, telemetry_writer=writer)
    app.state.arduino_bridge = usb_bridge
    unified_bridge = UnifiedRobotBridge(
        usb_bridge=usb_bridge, ble_bridge=ble_bridge, db=app.state.db
    )
    set_unified_bridge(unified_bridge)
    app.state.unified_robot_bridge = unified_bridge
    task = asyncio.create_task(
        unified_bridge.run_reconnect_loop(), name="robot-reconnect"
    )
    return unified_bridge, task


def startup(app: FastAPI) -> None:
    """Start the USB/BLE robot bridge reconnect loop."""
    _bridge, task = start_robot_bridge(app)
    app.state.robot_bridge_task = task


async def shutdown(app: FastAPI) -> None:
    """Stop reconnect attempts and disconnect the active bridges."""
    task = getattr(app.state, "robot_bridge_task", None)
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    bridge = getattr(app.state, "unified_robot_bridge", None)
    if bridge is not None:
        await bridge.disconnect()
