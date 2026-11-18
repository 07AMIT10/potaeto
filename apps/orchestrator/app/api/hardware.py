"""Hardware API endpoints for Arduino telemetry and LED control."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.hardware.alerts import EnvironmentalAlert, get_alert_manager
from app.hardware.arduino import ArduinoBridge
from app.tools.arduino import get_default_bridge
from app.tools.monitor import _cpu_temp_c

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/hardware", tags=["hardware"])


class TelemetryResponse(BaseModel):
    connected: bool
    temperature: float | None = None
    humidity: float | None = None
    pressure: float | None = None
    light: float | int | None = None
    accelerometer: list[float] | None = None
    sound: int | float | None = None
    proximity: int | None = None
    gesture: int | str | None = None
    gyroscope: list[float] | None = None
    magnetometer: list[float] | None = None
    color_rgb: list[int] | None = None
    color_hex: str | None = None
    color_name: str | None = None
    robot_state: str | None = None
    s_pan: int | float | None = None
    s_tilt: int | float | None = None
    s_wave: int | float | None = None
    is_waving: bool | None = None
    transport: str | None = None
    raw: dict[str, Any] | None = None
    last_telemetry_at: float | None = None
    last_error: str | None = None
    protocol_version: int | None = None
    ok: bool = True


class LedControlRequest(BaseModel):
    r: int = Field(ge=0, le=255, description="Red channel (0-255)")
    g: int = Field(ge=0, le=255, description="Green channel (0-255)")
    b: int = Field(ge=0, le=255, description="Blue channel (0-255)")
    pattern: str | None = Field(default="solid", description="LED pattern: solid, breathe, blink")


class LedControlResponse(BaseModel):
    ok: bool
    error: str | None = None


class AlertsResponse(BaseModel):
    alerts: list[EnvironmentalAlert]
    active_count: int
    smoothed_values: dict[str, float]
    ok: bool = True


def get_bridge() -> Any:
    """Return the active ArduinoBridge or UnifiedRobotBridge instance."""
    from app.hardware.unified_bridge import get_unified_bridge
    unified = get_unified_bridge()
    if unified.is_connected or unified.usb_bridge.is_connected or unified.ble_bridge.is_connected:
        return unified
    return get_default_bridge()


@router.get("/telemetry", response_model=TelemetryResponse)
def get_telemetry() -> TelemetryResponse:
    """Return latest sensor data (temperature, humidity, pressure, light, accelerometer, connected)."""
    bridge = get_bridge()
    connected = bridge.is_connected
    latest = bridge.latest_telemetry

    temp = (
        latest.get("temp")
        if latest.get("temp") is not None
        else latest.get("tempC", latest.get("temperature"))
    )
    hum = latest.get("hum") if latest.get("hum") is not None else latest.get("humidity")
    press = (
        latest.get("press")
        if latest.get("press") is not None
        else latest.get("pressHpa", latest.get("pressure"))
    )
    light = latest.get("light") if latest.get("light") is not None else latest.get("a")
    acc = latest.get("accelerometer")
    if acc is None:
        if "ax" in latest and "ay" in latest and "az" in latest:
            acc = [float(latest["ax"]), float(latest["ay"]), float(latest["az"])]
        elif "acc" in latest:
            acc = (
                latest["acc"]
                if isinstance(latest["acc"], list)
                else [float(latest["acc"]), 0.0, 0.0]
            )

    press_val = float(press) if press is not None else None
    # If pressure is in kPa (~90-110 kPa), convert to standard hPa (~900-1100 hPa)
    if press_val is not None and press_val < 200.0:
        press_val = round(press_val * 10.0, 1)

    # Color processing from APDS-9960 RGBA channels
    r_raw = latest.get("r")
    g_raw = latest.get("g")
    b_raw = latest.get("b")
    a_raw = latest.get("a") if latest.get("a") is not None else light

    color_rgb: list[int] | None = None
    color_hex: str | None = None
    color_name: str | None = None
    if (
        r_raw is not None
        and g_raw is not None
        and b_raw is not None
        and a_raw is not None
        and float(a_raw) > 0
    ):
        a_f = float(a_raw)
        nr = min(255, max(0, int(round((float(r_raw) / a_f) * 255))))
        ng = min(255, max(0, int(round((float(g_raw) / a_f) * 255))))
        nb = min(255, max(0, int(round((float(b_raw) / a_f) * 255))))
        color_rgb = [nr, ng, nb]
        color_hex = f"#{nr:02x}{ng:02x}{nb:02x}"
        max_c, min_c = max(nr, ng, nb), min(nr, ng, nb)
        if max_c - min_c < 20:
            color_name = "Neutral / Ambient White"
        elif nr == max_c and nr > ng + 15 and nr > nb + 15:
            color_name = "Warm / Reddish"
        elif ng == max_c and ng > nr + 15 and ng > nb + 15:
            color_name = "Greenish"
        elif nb == max_c and nb > nr + 15 and nb > ng + 15:
            color_name = "Bluish"
        else:
            color_name = "Ambient Mixed"

    # Gyroscope [gx, gy, gz]
    gyro = latest.get("gyroscope")
    if gyro is None and "gx" in latest and "gy" in latest and "gz" in latest:
        gyro = [float(latest["gx"]), float(latest["gy"]), float(latest["gz"])]

    # Magnetometer [mx, my, mz]
    mag = latest.get("magnetometer")
    if mag is None and "mx" in latest and "my" in latest and "mz" in latest:
        mag = [float(latest["mx"]), float(latest["my"]), float(latest["mz"])]

    snd = latest.get("snd") if latest.get("snd") is not None else latest.get("sound")
    prox = latest.get("prox") if latest.get("prox") is not None else latest.get("proximity")
    gest = latest.get("gest") if latest.get("gest") is not None else latest.get("gesture")
    robot_st = latest.get("s") or latest.get("robot_state")

    return TelemetryResponse(
        connected=connected,
        temperature=float(temp) if temp is not None else None,
        humidity=float(hum) if hum is not None else None,
        pressure=press_val,
        light=light,
        accelerometer=acc if isinstance(acc, list) else None,
        sound=snd,
        proximity=prox,
        gesture=gest,
        gyroscope=gyro if isinstance(gyro, list) else None,
        magnetometer=mag if isinstance(mag, list) else None,
        color_rgb=color_rgb,
        color_hex=color_hex,
        color_name=color_name,
        robot_state=str(robot_st) if robot_st is not None else None,
        s_pan=latest.get("s_pan"),
        s_tilt=latest.get("s_tilt"),
        s_wave=latest.get("s_wave"),
        is_waving=latest.get("is_waving"),
        transport=latest.get("transport"),
        raw=latest if latest else None,
        last_telemetry_at=getattr(bridge, "last_telemetry_at", None),
        last_error=getattr(bridge, "last_error", None),
        protocol_version=getattr(bridge, "protocol_version", None),
        ok=True,
    )


@router.post("/led", response_model=LedControlResponse)
async def set_led(request: LedControlRequest) -> LedControlResponse:
    """Accept RGB and optional pattern, call bridge to set LED color."""
    bridge = get_bridge()
    pattern = request.pattern or "solid"
    result = await bridge.set_led(r=request.r, g=request.g, b=request.b, pattern=pattern)
    return LedControlResponse(
        ok=bool(result.get("ok", False)),
        error=result.get("error"),
    )


@router.get("/sensors/alerts", response_model=AlertsResponse)
def get_sensor_alerts() -> AlertsResponse:
    """Return active environmental alerts and smoothed metrics."""
    manager = get_alert_manager()
    bridge = get_bridge()
    telemetry = getattr(bridge, "latest_telemetry", {}) if bridge else {}
    cpu_temp = _cpu_temp_c()
    alerts = manager.check_telemetry(telemetry=telemetry, cpu_temp=cpu_temp)
    return AlertsResponse(
        alerts=alerts,
        active_count=len(alerts),
        smoothed_values=manager.get_smoothed_values(),
        ok=True,
    )
