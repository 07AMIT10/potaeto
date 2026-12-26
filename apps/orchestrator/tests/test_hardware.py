"""Tests for Hardware Telemetry and LED Control API routes."""

from __future__ import annotations

import asyncio
import json

import pytest

from app.modules.hardware.arduino import ArduinoBridge
from app.modules.hardware.tools_arduino import set_default_bridge


@pytest.fixture(autouse=True)
def clean_bridge():
    """Ensure clean bridge state around every test."""
    set_default_bridge(None)
    yield
    set_default_bridge(None)


def test_get_telemetry_requires_auth(client):
    """GET /v1/hardware/telemetry rejects anonymous callers."""
    res = client.get("/v1/hardware/telemetry")
    assert res.status_code == 401


def test_get_telemetry_disconnected(client, auth_headers):
    """GET /v1/hardware/telemetry reports connected=False when no hardware is attached."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = False
    set_default_bridge(bridge)

    res = client.get("/v1/hardware/telemetry", headers=auth_headers)
    assert res.status_code == 200
    data = res.json()
    assert data["connected"] is False
    assert data["temperature"] is None
    assert data["humidity"] is None
    assert data["pressure"] is None
    assert data["light"] is None
    assert data["accelerometer"] is None
    assert data["ok"] is True


def test_get_telemetry_with_sensor_readings(client, auth_headers):
    """GET /v1/hardware/telemetry returns parsed sensor values when bridge has readings."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True
    bridge.handle_line(json.dumps({
        "evt": "telemetry",
        "temp": 23.4,
        "hum": 48.7,
        "press": 1012.8,
        "light": 250,
        "acc": [0.05, -0.02, 9.81],
    }))
    set_default_bridge(bridge)

    res = client.get("/v1/hardware/telemetry", headers=auth_headers)
    assert res.status_code == 200
    data = res.json()
    assert data["connected"] is True
    assert data["temperature"] == 23.4
    assert data["humidity"] == 48.7
    assert data["pressure"] == 1012.8
    assert data["light"] == 250
    assert data["accelerometer"] == [0.05, -0.02, 9.81]
    assert data["ok"] is True


def test_set_led_disconnected(client):
    """POST /v1/hardware/led returns ok=False when device is disconnected."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = False
    set_default_bridge(bridge)

    res = client.post("/v1/hardware/led", json={"r": 0, "g": 255, "b": 0, "pattern": "solid"})
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is False
    assert "not connected" in data["error"].lower()


def test_set_led_success(client):
    """POST /v1/hardware/led forwards color and reports an ACKed command."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True

    # Intercept command and immediately ACK
    async def mock_send(cmd, params=None, **kwargs):
        return {"id": "mock_cmd", "ok": True}

    bridge.send_command = mock_send
    set_default_bridge(bridge)

    res = client.post("/v1/hardware/led", json={"r": 255, "g": 128, "b": 0, "pattern": "breathe"})
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["acked"] is True
    assert data["error"] is None


def test_set_led_timeout_is_not_reported_as_success(client):
    """An ACK timeout is an error, never a false success."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True

    async def mock_send(cmd, params=None, **kwargs):
        return {"ok": False, "error": "Command cmd_1 timed out after 3.0s"}

    bridge.send_command = mock_send
    set_default_bridge(bridge)

    res = client.post("/v1/hardware/led", json={"r": 0, "g": 255, "b": 0})
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is False
    assert data["acked"] is False
    assert "timed out" in data["error"].lower()


@pytest.mark.asyncio
async def test_set_led_retries_once_after_ack_timeout():
    """A lost LED ACK is retried exactly once; the colour write is idempotent."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True
    calls: list[tuple[str, dict]] = []

    async def mock_send(command, params=None, **kwargs):
        calls.append((command, dict(params or {})))
        if len(calls) == 1:
            return {"ok": False, "error": "Command cmd_1 timed out after 3.0s"}
        return {"ok": True, "action": "led", "id": "cmd_2", "v": 1}

    bridge.send_command = mock_send

    result = await bridge.set_led(255, 0, 0)

    assert result["ok"] is True
    assert result["retried_after_timeout"] is True
    assert result["attempts"] == 2
    assert "timed out" in result["first_error"].lower()
    assert len(calls) == 2
    assert calls[0] == calls[1]
    assert calls[0][0] == "led"


@pytest.mark.asyncio
async def test_set_led_does_not_retry_non_timeout_errors():
    """A firmware rejection is not a transient timeout and must not be retried."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True
    calls: list[str] = []

    async def mock_send(command, params=None, **kwargs):
        calls.append(command)
        return {"ok": False, "error": "Unknown pattern: pulse"}

    bridge.send_command = mock_send

    result = await bridge.set_led(255, 0, 0, pattern="pulse")

    assert result["ok"] is False
    assert "Unknown pattern" in result["error"]
    assert len(calls) == 1
    assert "retried_after_timeout" not in result


@pytest.mark.asyncio
async def test_set_led_stops_after_one_retry_when_both_time_out():
    """One retry only: a second timeout is reported as a failure, not looped."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True
    calls: list[str] = []

    async def mock_send(command, params=None, **kwargs):
        calls.append(command)
        return {"ok": False, "error": "Command cmd_x timed out after 3.0s"}

    bridge.send_command = mock_send

    result = await bridge.set_led(0, 0, 0)

    assert result["ok"] is False
    assert result["attempts"] == 2
    assert result["retried_after_timeout"] is True
    assert "timed out" in result["error"].lower()
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_set_led_success_is_not_retried():
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True
    calls: list[str] = []

    async def mock_send(command, params=None, **kwargs):
        calls.append(command)
        return {"ok": True, "action": "led", "v": 1}

    bridge.send_command = mock_send

    result = await bridge.set_led(0, 255, 0)

    assert result["ok"] is True
    assert len(calls) == 1
    assert "retried_after_timeout" not in result


def test_set_led_validation_errors(client):
    """POST /v1/hardware/led returns 422 for out-of-range RGB values."""
    res = client.post("/v1/hardware/led", json={"r": 300, "g": 0, "b": 0})
    assert res.status_code == 422

    res_negative = client.post("/v1/hardware/led", json={"r": -10, "g": 0, "b": 0})
    assert res_negative.status_code == 422
