"""Tests for Unified Robot Bridge and Hot-Failover across USB CDC and BLE NUS."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.modules.hardware.arduino import ArduinoBridge
from app.modules.hardware.ble_bridge import BleBridge
from app.modules.hardware.unified_bridge import UnifiedRobotBridge, set_unified_bridge


class MockBridge:
    """Mock bridge simulating either USB or BLE transport for testing."""

    def __init__(self, name: str, connected: bool = False, succeed: bool = True) -> None:
        self.name = name
        self.connected = connected
        self.succeed = succeed
        self.latest_telemetry_data: dict[str, Any] = {}
        self.last_command: tuple[str, dict[str, Any] | None] | None = None

    @property
    def is_connected(self) -> bool:
        return self.connected

    @property
    def latest_telemetry(self) -> dict[str, Any]:
        return dict(self.latest_telemetry_data)

    async def send_command(
        self,
        cmd: str,
        params: dict[str, Any] | None = None,
        *,
        cmd_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self.last_command = (cmd, params)
        if not self.connected:
            return {"ok": False, "error": f"{self.name} not connected"}
        if not self.succeed:
            return {"ok": False, "error": f"{self.name} write failure"}
        return {"ok": True, "id": cmd_id or "mock_id", "cmd": cmd, "result": "mock_ack"}


class TimeoutThenSuccessBridge(MockBridge):
    """Fails the first LED ACK with a timeout, then acknowledges."""

    def __init__(self, name: str) -> None:
        super().__init__(name, connected=True, succeed=True)
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def send_command(self, cmd, params=None, *, cmd_id=None, timeout=None):
        self.calls.append((cmd, params))
        if len(self.calls) == 1:
            return {"ok": False, "error": "Command cmd_1 timed out after 3.0s"}
        return {"ok": True, "action": "led", "id": "cmd_2", "v": 1}


@pytest.mark.asyncio
async def test_unified_set_led_retries_once_after_timeout():
    """The API/tool path uses the unified bridge, so the retry lives there too."""
    usb = TimeoutThenSuccessBridge("usb")
    unified = UnifiedRobotBridge(
        usb_bridge=usb, ble_bridge=MockBridge("ble", connected=False)  # type: ignore[arg-type]
    )

    res = await unified.set_led(255, 0, 0)

    assert res["ok"] is True
    assert res["retried_after_timeout"] is True
    assert res["attempts"] == 2
    assert res["first_error"].startswith("Command cmd_1 timed out")
    assert len(usb.calls) == 2
    assert usb.calls[0] == usb.calls[1]
    assert usb.calls[0][0] == "led"


@pytest.mark.asyncio
async def test_unified_set_led_does_not_retry_rejections():
    """A firmware rejection is not a timeout and must be returned immediately."""
    usb = MockBridge("usb", connected=True, succeed=False)
    unified = UnifiedRobotBridge(
        usb_bridge=usb, ble_bridge=MockBridge("ble", connected=False)  # type: ignore[arg-type]
    )

    res = await unified.set_led(255, 0, 0)

    assert res["ok"] is False
    assert "write failure" in res["error"]
    assert "retried_after_timeout" not in res


@pytest.mark.asyncio
async def test_unified_bridge_active_transport_priority():
    """USB CDC is prioritized when both are connected; BLE takes over if USB drops."""
    usb = MockBridge("usb", connected=False)
    ble = MockBridge("ble", connected=False)
    unified = UnifiedRobotBridge(usb_bridge=usb, ble_bridge=ble)  # type: ignore[arg-type]

    # Neither connected
    assert unified.is_connected is False
    assert unified.active_transport == "none"

    # Only BLE connected
    ble.connected = True
    assert unified.is_connected is True
    assert unified.active_transport == "ble"

    # Both connected: USB has priority
    usb.connected = True
    assert unified.is_connected is True
    assert unified.active_transport == "usb"

    # USB drops: transparently falls back to BLE
    usb.connected = False
    assert unified.is_connected is True
    assert unified.active_transport == "ble"


@pytest.mark.asyncio
async def test_hot_failover_from_usb_to_ble():
    """Verify hot-failover: if USB fails during command dispatch, failover to BLE."""
    usb = MockBridge("usb", connected=True, succeed=False)  # USB is connected but fails to write
    ble = MockBridge("ble", connected=True, succeed=True)   # BLE is healthy
    unified = UnifiedRobotBridge(usb_bridge=usb, ble_bridge=ble)  # type: ignore[arg-type]

    res = await unified.send_command("nod", {"count": 2})

    assert res["ok"] is True
    assert res["transport"] == "ble"
    assert res["failover"] is True
    # Verify BLE received the command
    assert ble.last_command == ("nod", {"count": 2})


@pytest.mark.asyncio
async def test_hot_failover_from_ble_to_usb():
    """Verify hot-failover from BLE to USB when BLE is primary and fails."""
    usb = MockBridge("usb", connected=True, succeed=True)
    ble = MockBridge("ble", connected=True, succeed=False)
    unified = UnifiedRobotBridge(usb_bridge=usb, ble_bridge=ble, preferred_transport="ble")  # type: ignore[arg-type]

    assert unified.active_transport == "ble"

    res = await unified.send_command("wave", {"count": 3})

    assert res["ok"] is True
    assert res["transport"] == "usb"
    assert res["failover"] is True
    assert usb.last_command == ("wave", {"count": 3})


@pytest.mark.asyncio
async def test_neither_transport_connected():
    """Returns structured error when both USB and BLE are offline."""
    usb = MockBridge("usb", connected=False)
    ble = MockBridge("ble", connected=False)
    unified = UnifiedRobotBridge(usb_bridge=usb, ble_bridge=ble)  # type: ignore[arg-type]

    res = await unified.send_command("ping")
    assert res["ok"] is False
    assert "not connected" in res["error"].lower()


@pytest.mark.asyncio
async def test_latest_telemetry_aggregation():
    """Verify telemetry includes active transport tag and merged sensor values."""
    usb = MockBridge("usb", connected=True)
    usb.latest_telemetry_data = {"s_pan": 90, "s_tilt": 85, "temp": 24.1}
    ble = MockBridge("ble", connected=False)

    unified = UnifiedRobotBridge(usb_bridge=usb, ble_bridge=ble)  # type: ignore[arg-type]

    t = unified.latest_telemetry
    assert t["transport"] == "usb"
    assert t["connected"] is True
    assert t["s_pan"] == 90
    assert t["temp"] == 24.1

    # Switch to BLE
    usb.connected = False
    ble.connected = True
    ble.latest_telemetry_data = {"s_pan": 120, "s_tilt": 70, "robot_state": "speaking"}

    t_ble = unified.latest_telemetry
    assert t_ble["transport"] == "ble"
    assert t_ble["s_pan"] == 120
    assert t_ble["robot_state"] == "speaking"


@pytest.mark.asyncio
async def test_health_fields_follow_active_transport():
    """Status health fields come from the active transport, not a stale USB link."""
    usb = MockBridge("usb", connected=True)
    usb.port = "/dev/ttyACM1"
    usb.last_telemetry_at = 100.0
    usb.last_command_at = 101.0
    usb.last_error = None
    usb.protocol_version = 1
    ble = MockBridge("ble", connected=False)
    ble.last_telemetry_at = 50.0
    ble.last_command_at = 51.0
    ble.last_error = "old ble error"
    ble.protocol_version = 1

    unified = UnifiedRobotBridge(usb_bridge=usb, ble_bridge=ble)  # type: ignore[arg-type]

    assert unified.port == "/dev/ttyACM1"
    assert unified.last_telemetry_at == 100.0
    assert unified.last_command_at == 101.0
    assert unified.last_error is None
    assert unified.protocol_version == 1

    usb.connected = False
    ble.connected = True
    assert unified.last_telemetry_at == 50.0
    assert unified.last_error == "old ble error"


@pytest.mark.asyncio
async def test_high_level_actuation_actions():
    """Test nod, wave, look_at, express, play_chime, and set_led action methods."""
    usb = MockBridge("usb", connected=True, succeed=True)
    unified = UnifiedRobotBridge(usb_bridge=usb)  # type: ignore[arg-type]

    # 1. Nod
    r_nod = await unified.nod(count=2, angle=30, duration_ms=450)
    assert r_nod["ok"] is True
    assert usb.last_command == ("nod", {"count": 2, "angle": 30, "duration_ms": 450})

    # 2. Wave
    r_wave = await unified.wave(count=4, duration_ms=900)
    assert r_wave["ok"] is True
    assert usb.last_command == ("wave", {"count": 4, "duration_ms": 900})

    # 3. Look At
    r_look = await unified.look_at(pan=115, tilt=75, duration_ms=600)
    assert r_look["ok"] is True
    assert usb.last_command == ("look_at", {"pan": 115, "tilt": 75, "duration_ms": 600})

    # 4. Express
    r_exp = await unified.express(state="curious", duration_ms=800)
    assert r_exp["ok"] is True
    assert usb.last_command == ("express", {"state": "curious", "duration_ms": 800})

    # 5. Play Chime
    r_chime = await unified.play_chime("happy")
    assert r_chime["ok"] is True
    assert usb.last_command == ("chime", {"melody": "happy"})

    # 6. Set LED
    r_led = await unified.set_led(r=0, g=255, b=128, pattern="breathe")
    assert r_led["ok"] is True
    assert usb.last_command == ("led", {"r": 0, "g": 255, "b": 128, "pattern": "breathe"})


def test_ble_telemetry_populates_unified_health_fields():
    """BLE frames make the active link's health fields observable."""
    usb = ArduinoBridge(port="/dev/ttyACM0")
    usb.connected = False
    ble = BleBridge()
    ble.connected = True
    unified = UnifiedRobotBridge(usb_bridge=usb, ble_bridge=ble)

    assert unified.active_transport == "ble"
    assert unified.last_telemetry_at is None
    assert unified.protocol_version is None

    ble.feed_bytes(b'{"evt":"telemetry","v":1,"temp":22.5,"hum":40}\n')

    assert unified.is_connected is True
    assert unified.last_telemetry_at is not None
    assert unified.protocol_version == 1
    assert unified.last_error is None


def test_status_endpoint_reports_ble_health_and_no_serial_port():
    """BLE status carries BLE health and does not advertise an idle USB path."""
    from app.modules.hardware.api_robot import robot_status_endpoint

    usb = MockBridge("usb", connected=False)
    usb.port = "/dev/ttyACM0"
    usb.last_telemetry_at = 100.0
    usb.last_command_at = 101.0
    usb.protocol_version = 1
    ble = MockBridge("ble", connected=True)
    ble.last_telemetry_at = 1760000000.0
    ble.last_command_at = 1760000001.0
    ble.protocol_version = 2
    ble.last_error = None

    unified = UnifiedRobotBridge(usb_bridge=usb, ble_bridge=ble)  # type: ignore[arg-type]
    set_unified_bridge(unified)
    try:
        body = robot_status_endpoint()
    finally:
        set_unified_bridge(None)

    assert body["connected"] is True
    assert body["transport"] == "ble"
    assert body["usb_connected"] is False
    assert body["ble_connected"] is True
    assert body["port"] is None
    assert body["last_telemetry_at"] == 1760000000.0
    assert body["last_command_at"] == 1760000001.0
    assert body["protocol_version"] == 2
    assert body["last_error"] is None
