"""Tests for BLE NUS Bridge, MTU Chunk Reassembly, and Wire Protocol."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import pytest

from app.hardware.ble_bridge import (
    NUS_RX_CHAR_UUID,
    NUS_SERVICE_UUID,
    NUS_TX_CHAR_UUID,
    BleBridge,
)


@pytest.mark.asyncio
async def test_ble_bridge_initialization():
    """Verify default BLE bridge properties and NUS service UUIDs."""
    bridge = BleBridge(device_name="Potaeto-DeskRobot")
    assert bridge.device_name == "Potaeto-DeskRobot"
    assert bridge.is_connected is False
    assert bridge.connected is False
    assert bridge.latest_telemetry == {}
    assert NUS_SERVICE_UUID == "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
    assert NUS_RX_CHAR_UUID == "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
    assert NUS_TX_CHAR_UUID == "6e400003-b5a3-f393-e0a9-e50e24dcca9e"


@pytest.mark.asyncio
async def test_ble_mtu_chunk_reassembly():
    """Test reassembly of fragmented BLE MTU notification chunks into a complete message."""
    bridge = BleBridge()
    bridge.connected = True

    cmd_id = "ble_test_mtu_1"
    fut = asyncio.get_running_loop().create_future()
    bridge._pending_commands[cmd_id] = fut

    # Fragmented JSON message arriving across 3 BLE notifications
    part1 = b'{"id":"ble_test'
    part2 = b'_mtu_1","ok":'
    part3 = b'true,"result":"packet_assembled"}\n'

    bridge.feed_bytes(part1)
    assert not fut.done()
    bridge.feed_bytes(part2)
    assert not fut.done()
    bridge.feed_bytes(part3)
    assert fut.done()

    res = await fut
    assert res["id"] == cmd_id
    assert res["ok"] is True
    assert res["result"] == "packet_assembled"


@pytest.mark.asyncio
async def test_ble_command_formatting_and_ack_resolution():
    """Verify Protocol v1 payload generation and ACK resolution over BLE."""
    bridge = BleBridge()
    bridge.connected = True

    async def reply_ack():
        await asyncio.sleep(0.01)
        ack = json.dumps({"id": "ble_cmd_99", "ok": True, "action": "nod", "v": 1}) + "\n"
        bridge.feed_bytes(ack.encode("utf-8"))

    task = asyncio.create_task(reply_ack())
    res = await bridge.send_command(
        "nod", {"count": 2, "angle": 30}, cmd_id="ble_cmd_99", timeout=1.0
    )
    await task

    assert res["ok"] is True
    assert res["id"] == "ble_cmd_99"
    assert res["action"] == "nod"
    assert bridge.last_sent_payload == {
        "id": "ble_cmd_99",
        "v": 1,
        "cmd": "nod",
        "count": 2,
        "angle": 30,
    }


@pytest.mark.asyncio
async def test_ble_active_low_led_inversion():
    """Verify active-low LED mapping across BLE NUS commands."""
    bridge = BleBridge()
    bridge.connected = True
    bridge._mock_responses["ble_led_1"] = {"id": "ble_led_1", "ok": True}

    await bridge.send_command(
        "led",
        {"r": 255, "g": 0, "b": 128, "pattern": "breathe"},
        cmd_id="ble_led_1",
    )
    assert bridge.last_sent_payload == {
        "id": "ble_led_1",
        "v": 1,
        "cmd": "led",
        "r": 0,    # Inverted 255 -> 0
        "g": 255,  # Inverted 0 -> 255
        "b": 127,  # Inverted 128 -> 127
        "pattern": "breathe",
    }


@pytest.mark.asyncio
async def test_ble_telemetry_ingestion_and_sqlite_persistence():
    """Verify telemetry parsing, field normalization, and DB event logging over BLE."""
    db = sqlite3.connect(":memory:")
    db.execute(
        """CREATE TABLE serial_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at REAL NOT NULL
        )"""
    )
    db.commit()

    bridge = BleBridge(db=db)
    bridge.connected = True

    telemetry_line = json.dumps({
        "evt": "telemetry",
        "s_pan": 110,
        "s_tilt": 75,
        "s_wave": 40,
        "robot_state": "listening",
        "tempC": 23.4,
        "hum": 52.1,
        "pressHpa": 1012.8,
    }) + "\n"

    bridge.feed_bytes(telemetry_line.encode("utf-8"))

    latest = bridge.latest_telemetry
    assert latest["s_pan"] == 110
    assert latest["s_tilt"] == 75
    assert latest["s_wave"] == 40
    assert latest["robot_state"] == "listening"
    assert latest["temp"] == 23.4
    assert latest["press"] == 1012.8

    # Verify database insertion
    cur = db.execute("SELECT event_type, payload_json FROM serial_events")
    rows = cur.fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "ble_telemetry"
    saved = json.loads(rows[0][1])
    assert saved["s_pan"] == 110
    assert saved["robot_state"] == "listening"


@pytest.mark.asyncio
async def test_ble_timeout_handling():
    """BLE bridge should time out gracefully when peripheral does not respond."""
    bridge = BleBridge(timeout=0.05)
    bridge.connected = True

    res = await bridge.send_command("ping", timeout=0.05)
    assert res["ok"] is False
    assert "timed out" in res["error"].lower()
    assert len(bridge._pending_commands) == 0


@pytest.mark.asyncio
async def test_ble_offline_error():
    """BLE bridge returns immediate structured error when disconnected."""
    bridge = BleBridge()
    bridge.connected = False

    res = await bridge.send_command("ping")
    assert res["ok"] is False
    assert "not connected" in res["error"].lower()


@pytest.mark.asyncio
async def test_ble_disconnect_cleanup():
    """Disconnecting BLE bridge cancels pending futures and cleans up state."""
    bridge = BleBridge()
    bridge.connected = True

    fut = asyncio.get_running_loop().create_future()
    bridge._pending_commands["pending_cmd"] = fut

    await bridge.disconnect()
    assert bridge.is_connected is False
    assert fut.cancelled()
    assert len(bridge._pending_commands) == 0
