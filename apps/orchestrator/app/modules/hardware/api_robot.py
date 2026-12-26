"""Robot physical embodiment endpoints: nod, wave, look_at, express, chime."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.modules.hardware.telemetry import normalize_pressure_fields
from app.modules.hardware.unified_bridge import UnifiedRobotBridge, get_unified_bridge

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/hardware", tags=["robot"])


class NodRequest(BaseModel):
    count: int = Field(default=1, ge=1, le=10, description="Number of nod cycles")
    angle: int = Field(default=25, ge=5, le=60, description="Pitch angle deviation")
    duration_ms: int = Field(default=400, ge=100, le=5000, description="Total gesture duration in ms")


class WaveRequest(BaseModel):
    count: int = Field(default=3, ge=1, le=10, description="Number of arm wave cycles")
    duration_ms: int = Field(default=800, ge=200, le=5000, description="Total wave duration in ms")


class LookAtRequest(BaseModel):
    pan: float = Field(default=90.0, ge=0.0, le=180.0, description="Base yaw/pan angle in degrees (0=right, 90=center, 180=left)")
    tilt: float = Field(default=90.0, ge=0.0, le=180.0, description="Head pitch/tilt angle in degrees (90=center)")
    duration_ms: int = Field(default=500, ge=50, le=5000, description="Interpolation duration in ms")


class ExpressRequest(BaseModel):
    state: str = Field(description="Cognitive state: listening, thinking, speaking, alert, curious, idle")
    duration_ms: int | None = Field(default=None, description="Optional state duration in ms")


class ChimeRequest(BaseModel):
    melody: str = Field(default="ping", description="Melody name: startup, alert, curious, happy, success, ping")


class RobotActionResponse(BaseModel):
    ok: bool
    error: str | None = None
    action: str | None = None
    transport: str | None = None
    details: dict[str, Any] | None = None


def get_bridge() -> UnifiedRobotBridge:
    """Return the active UnifiedRobotBridge instance."""
    return get_unified_bridge()


@router.post("/nod", response_model=RobotActionResponse)
async def robot_nod_endpoint(request: NodRequest) -> RobotActionResponse:
    """Trigger head pitch nod gesture."""
    bridge = get_bridge()
    res = await bridge.nod(
        count=request.count,
        angle=request.angle,
        duration_ms=request.duration_ms,
    )
    return RobotActionResponse(
        ok=bool(res.get("ok", False)),
        error=res.get("error"),
        action="nod",
        transport=res.get("transport", bridge.active_transport),
        details=res,
    )


@router.post("/wave", response_model=RobotActionResponse)
async def robot_wave_endpoint(request: WaveRequest) -> RobotActionResponse:
    """Trigger expressive arm wave gesture."""
    bridge = get_bridge()
    res = await bridge.wave(
        count=request.count,
        duration_ms=request.duration_ms,
    )
    return RobotActionResponse(
        ok=bool(res.get("ok", False)),
        error=res.get("error"),
        action="wave",
        transport=res.get("transport", bridge.active_transport),
        details=res,
    )


@router.post("/look_at", response_model=RobotActionResponse)
async def robot_look_at_endpoint(request: LookAtRequest) -> RobotActionResponse:
    """Orient robot head to target base yaw (pan) and pitch (tilt) angles."""
    bridge = get_bridge()
    res = await bridge.look_at(
        pan=request.pan,
        tilt=request.tilt,
        duration_ms=request.duration_ms,
    )
    return RobotActionResponse(
        ok=bool(res.get("ok", False)),
        error=res.get("error"),
        action="look_at",
        transport=res.get("transport", bridge.active_transport),
        details=res,
    )


@router.post("/express", response_model=RobotActionResponse)
async def robot_express_endpoint(request: ExpressRequest) -> RobotActionResponse:
    """Set affective cognitive state (lighting, audio, posture)."""
    bridge = get_bridge()
    res = await bridge.express(
        state=request.state,
        duration_ms=request.duration_ms,
    )
    return RobotActionResponse(
        ok=bool(res.get("ok", False)),
        error=res.get("error"),
        action="express",
        transport=res.get("transport", bridge.active_transport),
        details=res,
    )


@router.post("/chime", response_model=RobotActionResponse)
async def robot_chime_endpoint(request: ChimeRequest) -> RobotActionResponse:
    """Play piezo melody chime."""
    bridge = get_bridge()
    res = await bridge.play_chime(melody=request.melody)
    return RobotActionResponse(
        ok=bool(res.get("ok", False)),
        error=res.get("error"),
        action="chime",
        transport=res.get("transport", bridge.active_transport),
        details=res,
    )


@router.get("/status")
def robot_status_endpoint() -> dict[str, Any]:
    """Return unified robot connection status, transport, and firmware health.

    ``connected`` means a transport is open. ``last_command_at`` and
    ``protocol_version`` distinguish a responding firmware from a port that is
    merely open (for example telemetry-only firmware that never ACKs Protocol v1).
    """
    bridge = get_bridge()
    usb_bridge = getattr(bridge, "usb_bridge", None)
    ble_bridge = getattr(bridge, "ble_bridge", None)
    usb_conn = getattr(usb_bridge, "is_connected", False)
    ble_conn = getattr(ble_bridge, "is_connected", False)
    if not usb_conn and not ble_conn and bridge.is_connected:
        if bridge.active_transport == "usb":
            usb_conn = True
        elif bridge.active_transport == "ble":
            ble_conn = True

    transport = bridge.active_transport
    active_bridge = ble_bridge if transport == "ble" else usb_bridge
    if active_bridge is None:
        active_bridge = bridge

    def health(name: str) -> Any:
        """Prefer the unified bridge's aggregate property, then the active link."""
        value = getattr(bridge, name, None)
        if value is not None:
            return value
        return getattr(active_bridge, name, None)

    # A BLE link has no serial device path; reporting the (inactive) USB port
    # while BLE is active makes the UI claim a path that is not in use.
    port = (
        None
        if transport == "ble"
        else getattr(bridge, "port", None) or getattr(usb_bridge, "port", None)
    )

    return {
        "ok": True,
        "connected": bridge.is_connected,
        "transport": transport,
        "active_transport": transport,
        "usb_connected": usb_conn,
        "ble_connected": ble_conn,
        "port": port,
        "last_telemetry_at": health("last_telemetry_at"),
        "last_command_at": health("last_command_at"),
        "last_error": health("last_error"),
        "protocol_version": health("protocol_version"),
        # Same <200 -> x10 rule as /v1/hardware/telemetry and arduino_read:
        # status used to expose the raw kPa value while every other surface
        # showed hPa, so the UI card and the API disagreed by a factor of ten.
        "telemetry": normalize_pressure_fields(bridge.latest_telemetry),
    }
