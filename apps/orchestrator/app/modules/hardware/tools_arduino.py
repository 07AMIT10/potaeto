"""Arduino hardware tools exposed to the agent and API routers.

Provides LED control (solid, blink, breathe), sensor telemetry readout,
and preset behavioral patterns (alert, thinking, idle, success).
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Global default bridge instance, configured during orchestrator startup
# Consumers must use the unified bridge so USB and BLE share one control path.

def get_default_bridge() -> Any:
    """Deprecated: return the unified robot bridge (USB preferred, BLE fallback).

    Kept as a compatibility shim for older call sites and tests; new code should
    import :func:`app.modules.hardware.unified_bridge.get_unified_bridge` directly.
    """
    from app.modules.hardware.unified_bridge import get_unified_bridge

    return get_unified_bridge()


def set_default_bridge(bridge: Any | None) -> None:
    """Deprecated: assign the unified robot bridge."""
    from app.modules.hardware.unified_bridge import set_unified_bridge

    set_unified_bridge(bridge)


class AwaitableDict(dict[str, Any]):
    """A dictionary that can be used directly or awaited."""

    def __await__(self) -> Any:
        async def _wrap() -> AwaitableDict:
            return self

        return _wrap().__await__()


PRESET_PATTERNS: dict[str, dict[str, Any]] = {
    "alert": {"r": 255, "g": 0, "b": 0, "pattern": "blink"},
    "thinking": {"r": 0, "g": 180, "b": 255, "pattern": "breathe"},
    "idle": {"r": 0, "g": 128, "b": 0, "pattern": "breathe"},
    "success": {"r": 0, "g": 255, "b": 0, "pattern": "solid"},
}


async def arduino_led(
    r: int,
    g: int,
    b: int,
    pattern: str = "solid",
    *,
    bridge: Any | None = None,
) -> dict[str, Any]:
    """Set Arduino RGB LED color and pattern (solid, blink, breathe).

    Active-low hardware inversion is handled transparently by the bridge:
    callers provide software brightness (0 = off, 255 = full bright).
    """
    b_inst = bridge or get_default_bridge()
    if not b_inst.is_connected:
        return {"ok": False, "error": "Arduino not connected"}

    result = await b_inst.set_led(r=r, g=g, b=b, pattern=pattern)
    return result


def arduino_read(
    *,
    bridge: Any | None = None,
) -> AwaitableDict:
    """Return the latest sensor telemetry readings.

    Fields include temperature (°C), humidity (%), pressure (hPa), light,
    and 3-axis accelerometer values.
    """
    b_inst = bridge or get_default_bridge()
    if not b_inst.is_connected:
        return AwaitableDict({"ok": False, "error": "Arduino not connected"})

    latest = b_inst.latest_telemetry
    if not latest:
        return AwaitableDict({
            "ok": True,
            "connected": True,
            "temperature": None,
            "humidity": None,
            "pressure": None,
            "light": None,
            "accelerometer": None,
        })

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
    if press_val is not None and press_val < 200.0:
        press_val = round(press_val * 10.0, 1)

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

    out: dict[str, Any] = {
        "ok": True,
        "connected": True,
        "temperature": temp,
        "humidity": hum,
        "pressure": press_val,
        "light": light,
        "accelerometer": acc,
        "temp": temp,
        "hum": hum,
        "press": press_val,
        "acc": acc,
        "sound": latest.get("snd") if latest.get("snd") is not None else latest.get("sound"),
        "proximity": latest.get("prox") if latest.get("prox") is not None else latest.get("proximity"),
        "gesture": latest.get("gest") if latest.get("gest") is not None else latest.get("gesture"),
        "color_rgb": color_rgb,
        "color_hex": color_hex,
        "color_name": color_name,
        "robot_state": latest.get("s") or latest.get("robot_state"),
    }
    # Pass along extra Legacy robot state if present (state, gesture, sound, etc.)
    for key in ("state", "s", "gest", "snd", "conf", "imu", "gx", "gy", "gz", "mx", "my", "mz"):
        if key in latest and key not in out:
            out[key] = latest[key]
    return AwaitableDict(out)


async def arduino_pattern(
    name: str,
    *,
    bridge: Any | None = None,
) -> dict[str, Any]:
    """Trigger a preset behavioral pattern (e.g. alert, thinking, idle, success)."""
    b_inst = bridge or get_default_bridge()
    if not b_inst.is_connected:
        return {"ok": False, "error": "Arduino not connected"}

    preset = PRESET_PATTERNS.get(name.lower())
    if preset is None:
        available = ", ".join(sorted(PRESET_PATTERNS.keys()))
        return {
            "ok": False,
            "error": f"Unknown preset pattern: '{name}'. Available presets: {available}",
        }

    res = await b_inst.set_led(
        r=preset["r"],
        g=preset["g"],
        b=preset["b"],
        pattern=preset["pattern"],
    )
    if isinstance(res, dict) and res.get("ok"):
        res = dict(res)
        res["preset"] = name.lower()
    return res


class ArduinoTools:
    """Tool wrapper exposing Arduino operations to the agent loop."""

    def __init__(self, bridge: Any | None = None) -> None:
        self.bridge = bridge

    async def arduino_led(
        self, r: int, g: int, b: int, pattern: str = "solid"
    ) -> dict[str, Any]:
        return await arduino_led(r, g, b, pattern, bridge=self.bridge)

    def arduino_read(self) -> dict[str, Any]:
        return arduino_read(bridge=self.bridge)

    async def arduino_pattern(self, name: str) -> dict[str, Any]:
        return await arduino_pattern(name, bridge=self.bridge)

    def as_tool_map(self) -> dict[str, Any]:
        """Return the agent-facing tool dictionary."""
        return {
            "arduino_led": self.arduino_led,
            "arduino_read": self.arduino_read,
            "arduino_pattern": self.arduino_pattern,
        }
