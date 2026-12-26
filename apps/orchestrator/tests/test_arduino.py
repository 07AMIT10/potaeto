"""Tests for Arduino Serial Bridge, Protocol v1, and Hardware Tools."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time

import pytest

import app.modules.hardware.arduino as arduino_module
from app.modules.hardware.arduino import ArduinoBridge
from app.modules.hardware.tools_arduino import (
    ArduinoTools,
    arduino_led,
    arduino_pattern,
    arduino_read,
    set_default_bridge,
)


@pytest.mark.asyncio
async def test_arduino_bridge_command_and_ack(monkeypatch):
    """Test sending a command with pre-configured mock ACK response."""
    bridge = ArduinoBridge(port="/dev/null")
    # Simulate connection ack
    bridge.connected = True
    bridge._mock_responses["cmd_1"] = {"id": "cmd_1", "ok": True}

    res = await bridge.send_command(
        "led", {"r": 0, "g": 255, "b": 0, "pattern": "solid"}, cmd_id="cmd_1"
    )
    assert res["ok"] is True
    assert res["id"] == "cmd_1"
    assert bridge.is_connected is True


@pytest.mark.asyncio
async def test_command_formatting_and_ack_resolution():
    """Verify Protocol v1 payload structure and asynchronous line ACK resolution."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True

    async def simulate_incoming_ack(cmd_id: str):
        await asyncio.sleep(0.01)
        bridge.handle_line(json.dumps({"id": cmd_id, "ok": True, "result": "acknowledged"}))

    task = asyncio.create_task(simulate_incoming_ack("cmd_test_42"))
    res = await bridge.send_command("ping", {"foo": "bar"}, cmd_id="cmd_test_42", timeout=1.0)
    await task

    assert res["ok"] is True
    assert res["id"] == "cmd_test_42"
    assert res["result"] == "acknowledged"

    # Verify formatted payload sent to device
    assert bridge.last_sent_payload == {
        "id": "cmd_test_42",
        "v": 1,
        "cmd": "ping",
        "foo": "bar",
    }


@pytest.mark.asyncio
async def test_timeout_handling_when_no_ack_received():
    """Bridge must timeout gracefully and return structured error if no ACK arrives."""
    bridge = ArduinoBridge(port="/dev/null", timeout=0.05)
    bridge.connected = True

    res = await bridge.send_command("led", {"r": 100, "g": 100, "b": 100}, timeout=0.05)
    assert res["ok"] is False
    assert "timed out" in res["error"].lower()
    # Ensure pending future was cleaned up
    assert len(bridge._pending_commands) == 0


def test_active_low_led_mapping():
    """Verify active-low inversion: software 255 (full) -> hardware 0, software 0 -> hardware 255."""
    assert ArduinoBridge.map_led_value(255) == 0
    assert ArduinoBridge.map_led_value(0) == 255
    assert ArduinoBridge.map_led_value(128) == 127
    assert ArduinoBridge.map_led_value(None) == 255

    # Clamping behavior
    assert ArduinoBridge.map_led_value(300) == 0
    assert ArduinoBridge.map_led_value(-50) == 255


@pytest.mark.asyncio
async def test_active_low_led_wire_payload():
    """Verify that send_command transparently inverts LED values on the wire."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True
    bridge._mock_responses["cmd_led"] = {"id": "cmd_led", "ok": True}

    await bridge.send_command(
        "led",
        {"r": 255, "g": 0, "b": 64, "pattern": "breathe"},
        cmd_id="cmd_led",
    )

    sent = bridge.last_sent_payload
    assert sent is not None
    assert sent["v"] == 1
    assert sent["cmd"] == "led"
    # 255 -> 0, 0 -> 255, 64 -> 191
    assert sent["r"] == 0
    assert sent["g"] == 255
    assert sent["b"] == 191
    assert sent["pattern"] == "breathe"


def test_telemetry_event_ingestion_and_caching(db: sqlite3.Connection):
    """Telemetry line updates latest cache and records into serial_events database table."""
    bridge = ArduinoBridge(port="/dev/null", db=db)
    bridge.connected = True

    telemetry_line = json.dumps({
        "evt": "telemetry",
        "temp": 24.5,
        "hum": 50.2,
        "press": 1013.25,
        "light": 120,
        "acc": [0.0, 0.0, 9.8],
    })
    bridge.handle_line(telemetry_line)

    # Verify latest telemetry cache
    assert bridge.latest_telemetry["temp"] == 24.5
    assert bridge.latest_telemetry["hum"] == 50.2
    assert bridge.latest_telemetry["press"] == 1013.25
    assert bridge.latest_telemetry["light"] == 120
    assert bridge.latest_telemetry["acc"] == [0.0, 0.0, 9.8]

    # Verify database persistence
    rows = db.execute("SELECT event_type, payload_json FROM serial_events").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "telemetry"
    saved = json.loads(rows[0][1])
    assert saved["temp"] == 24.5
    assert saved["hum"] == 50.2


def test_serial_events_pruning_older_than_7_days(db: sqlite3.Connection):
    """Pruning deletes records older than 7 days while preserving recent records."""
    bridge = ArduinoBridge(port="/dev/null", db=db)

    now = time.time()
    old_time = now - (8 * 86400)  # 8 days ago
    recent_time = now - (2 * 86400)  # 2 days ago

    db.execute(
        "INSERT INTO serial_events (event_type, payload_json, created_at) VALUES (?, ?, ?)",
        ("telemetry", '{"old": true}', old_time),
    )
    db.execute(
        "INSERT INTO serial_events (event_type, payload_json, created_at) VALUES (?, ?, ?)",
        ("telemetry", '{"recent": true}', recent_time),
    )
    db.commit()

    # Prune with 7 day retention (default)
    deleted = bridge.prune_events(retention_seconds=7 * 86400)
    assert deleted == 1

    remaining = db.execute("SELECT payload_json FROM serial_events").fetchall()
    assert len(remaining) == 1
    assert json.loads(remaining[0][0]) == {"recent": True}


@pytest.mark.asyncio
async def test_connect_failure_logs_once_until_recovered(monkeypatch, caplog):
    """Repeated missing-port opens log one warning, not one per retry."""
    import serial_asyncio

    bridge = ArduinoBridge(port="/dev/nonexistent-potaeto-serial")

    async def fail_open(url, baudrate):  # noqa: ANN001
        raise OSError("No such file or directory")

    monkeypatch.setattr(serial_asyncio, "open_serial_connection", fail_open)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.modules.hardware.arduino"):
        assert await bridge.connect() is False
        assert await bridge.connect() is False
        assert await bridge.connect() is False

    warnings = [
        record
        for record in caplog.records
        if record.name == "app.modules.hardware.arduino"
        and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "Could not connect to Arduino serial" in warnings[0].getMessage()
    assert bridge.last_error and "Serial open failed" in bridge.last_error

    async def ok_open(url, baudrate):  # noqa: ANN001
        return asyncio.StreamReader(), _FakeWriter()

    async def fake_send_command(cmd, params=None, *, cmd_id=None, timeout=None):  # noqa: ANN001
        return {"ok": True, "v": 1}

    monkeypatch.setattr(serial_asyncio, "open_serial_connection", ok_open)
    monkeypatch.setattr(bridge, "send_command", fake_send_command)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.modules.hardware.arduino"):
        assert await bridge.connect() is True

    infos = [
        record.getMessage()
        for record in caplog.records
        if record.name == "app.modules.hardware.arduino"
        and record.levelno == logging.INFO
    ]
    assert any("Connected to Arduino" in message for message in infos)
    assert bridge.is_connected is True
    await bridge.disconnect()


@pytest.mark.asyncio
async def test_reconnect_loop_polls_cheaply_then_reconnects_when_port_appears(
    monkeypatch, caplog, tmp_path
):
    """Absent device logs once and does not open-attempt every poll."""
    import serial_asyncio

    port = tmp_path / "tty-potaeto"
    bridge = ArduinoBridge(port=str(port))
    attempts: list[str] = []

    async def fake_open(url, baudrate):  # noqa: ANN001
        attempts.append(str(url))
        if not port.exists():
            raise OSError("No such file or directory")
        return asyncio.StreamReader(), _FakeWriter()

    async def fake_send_command(cmd, params=None, *, cmd_id=None, timeout=None):  # noqa: ANN001
        return {"ok": True, "v": 1}

    async def fake_sleep(delay):
        delays.append(delay)
        if len(delays) == 3:
            port.write_text("device")
        elif bridge.is_connected:
            raise asyncio.CancelledError

    delays: list[float] = []
    monkeypatch.setattr(serial_asyncio, "open_serial_connection", fake_open)
    monkeypatch.setattr(bridge, "send_command", fake_send_command)
    monkeypatch.setattr(arduino_module.asyncio, "sleep", fake_sleep)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.modules.hardware.arduino"):
        await bridge.run_reconnect_loop(poll_interval=0.01, max_interval=0.04)

    assert bridge.is_connected is True
    assert len(attempts) == 2
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert any(
        "Connected to Arduino" in record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO
    )
    assert delays[:3] == [0.01, 0.01, 0.01]
    await bridge.disconnect()


@pytest.mark.asyncio
async def test_reconnect_loop_backs_off_capped_when_open_fails(monkeypatch, caplog, tmp_path):
    """Failed opens with a present node back off exponentially to max_interval."""
    import serial_asyncio

    port = tmp_path / "tty-potaeto"
    port.write_text("device")
    bridge = ArduinoBridge(port=str(port))
    delays: list[float] = []

    async def fail_open(url, baudrate):  # noqa: ANN001
        raise OSError("Device or resource busy")

    async def fake_sleep(delay):
        delays.append(delay)
        if len(delays) >= 5:
            raise asyncio.CancelledError

    monkeypatch.setattr(serial_asyncio, "open_serial_connection", fail_open)
    monkeypatch.setattr(arduino_module.asyncio, "sleep", fake_sleep)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.modules.hardware.arduino"):
        await bridge.run_reconnect_loop(poll_interval=0.01, max_interval=0.04)

    assert delays == [0.02, 0.04, 0.04, 0.04, 0.04]
    warnings = [
        record
        for record in caplog.records
        if record.name == "app.modules.hardware.arduino"
        and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_explicit_missing_port_does_not_fall_back(monkeypatch):
    """An explicitly configured port must never silently use another device."""
    bridge = ArduinoBridge(port="/dev/nonexistent-potaeto-serial")

    def discover(*args, **kwargs):
        raise AssertionError("explicit port must not trigger discovery")

    monkeypatch.setattr(bridge, "find_available_port", discover)
    assert await bridge.connect() is False
    assert bridge.port == "/dev/nonexistent-potaeto-serial"


@pytest.mark.asyncio
async def test_graceful_behavior_when_serial_unavailable():
    """Bridge and tools must gracefully return error dicts without crashing or hanging."""
    bridge = ArduinoBridge(port="/dev/nonexistent-potaeto-serial")

    # Connect fails gracefully
    connected = await bridge.connect()
    assert connected is False
    assert bridge.is_connected is False

    # Bridge send_command returns error dict
    res = await bridge.send_command("led", {"r": 255, "g": 0, "b": 0})
    assert res["ok"] is False
    assert "not connected" in res["error"].lower()

    # Tool calls degrade gracefully
    led_res = await arduino_led(255, 0, 0, bridge=bridge)
    assert led_res["ok"] is False
    assert "not connected" in led_res["error"].lower()

    read_res = arduino_read(bridge=bridge)
    assert read_res["ok"] is False
    assert "not connected" in read_res["error"].lower()

    pattern_res = await arduino_pattern("alert", bridge=bridge)
    assert pattern_res["ok"] is False
    assert "not connected" in pattern_res["error"].lower()


@pytest.mark.asyncio
async def test_arduino_tools_led_read_and_pattern():
    """Test high-level tools: arduino_led, arduino_read, and preset patterns."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True
    set_default_bridge(bridge)

    # Ingest telemetry
    bridge.handle_line(json.dumps({
        "evt": "telemetry",
        "temp": 22.8,
        "hum": 45.0,
        "press": 1015.0,
        "light": 300,
        "acc": [0.1, -0.1, 9.81],
    }))

    # arduino_read synchronous / awaitable usage
    readings = arduino_read(bridge=bridge)
    assert readings["ok"] is True
    assert readings["temperature"] == 22.8
    assert readings["humidity"] == 45.0
    assert readings["pressure"] == 1015.0
    assert readings["light"] == 300
    assert readings["accelerometer"] == [0.1, -0.1, 9.81]

    readings_async = await arduino_read(bridge=bridge)
    assert readings_async["temperature"] == 22.8

    # Preset patterns
    bridge._mock_responses.clear()
    # Mock any command id
    async def auto_ack_loop():
        while True:
            for cid in list(bridge._pending_commands.keys()):
                bridge.handle_line(json.dumps({"id": cid, "ok": True}))
            await asyncio.sleep(0.005)

    ack_task = asyncio.create_task(auto_ack_loop())

    try:
        # Test alert pattern
        alert_res = await arduino_pattern("alert", bridge=bridge)
        assert alert_res["ok"] is True
        assert alert_res.get("preset") == "alert"
        # Alert is red blink (software: 255, 0, 0 -> wire: 0, 255, 255)
        assert bridge.last_sent_payload["r"] == 0
        assert bridge.last_sent_payload["g"] == 255
        assert bridge.last_sent_payload["b"] == 255
        assert bridge.last_sent_payload["pattern"] == "blink"

        # Test thinking pattern
        thinking_res = await arduino_pattern("thinking", bridge=bridge)
        assert thinking_res["ok"] is True
        assert thinking_res.get("preset") == "thinking"
        assert bridge.last_sent_payload["pattern"] == "breathe"

        # Test success pattern
        success_res = await arduino_pattern("success", bridge=bridge)
        assert success_res["ok"] is True
        assert success_res.get("preset") == "success"

        # Test unknown pattern
        unknown_res = await arduino_pattern("party_disco", bridge=bridge)
        assert unknown_res["ok"] is False
        assert "unknown preset pattern" in unknown_res["error"].lower()

        # Test ArduinoTools class wrapper
        tools = ArduinoTools(bridge)
        tool_map = tools.as_tool_map()
        assert "arduino_led" in tool_map
        assert "arduino_read" in tool_map
        assert "arduino_pattern" in tool_map

        read_tool_res = tool_map["arduino_read"]()
        assert read_tool_res["temperature"] == 22.8
    finally:
        ack_task.cancel()
        set_default_bridge(None)


def test_malformed_serial_lines_do_not_crash():
    """Corrupt, incomplete, or non-JSON serial lines must be ignored safely."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True

    # None of these should raise
    bridge.handle_line("")
    bridge.handle_line("    ")
    bridge.handle_line("{incomplete json")
    bridge.handle_line("null")
    bridge.handle_line("[1, 2, 3]")
    bridge.handle_line("random garbage string \x00\xff")
    assert bridge.latest_telemetry == {}


def test_legacy_table_robot_telemetry_normalization(db: sqlite3.Connection):
    """Verify Legacy table_robot_v2 JSON line is parsed, normalized, and saved to DB."""
    bridge = ArduinoBridge(port="/dev/null", db=db)
    bridge.connected = True

    legacy_line = json.dumps({
        "t": 123456,
        "state": 1,
        "s": "IDLE",
        "conf": 85,
        "imu": 1,
        "snd": 42,
        "prox": 12,
        "gest": 0,
        "r": 10,
        "g": 20,
        "b": 30,
        "a": 150,
        "ax": 0.05,
        "ay": -0.02,
        "az": 0.98,
        "gx": 1.5,
        "gy": -2.5,
        "gz": 0.25,
        "tempC": 26.4,
        "hum": 48.2,
        "pressHpa": 1012.8,
        "err": 0,
    })
    bridge.handle_line(legacy_line)

    latest = bridge.latest_telemetry
    assert latest["tempC"] == 26.4
    assert latest["temp"] == 26.4
    assert latest["pressHpa"] == 1012.8
    assert latest["press"] == 1012.8
    assert latest["light"] == 150
    assert latest["accelerometer"] == [0.05, -0.02, 0.98]
    assert latest["gx"] == 1.5
    assert latest["gy"] == -2.5
    assert latest["gz"] == 0.25
    assert latest["s"] == "IDLE"

    # Verify tool read mapping
    res = arduino_read(bridge=bridge)
    assert res["ok"] is True
    assert res["connected"] is True
    assert res["temperature"] == 26.4
    assert res["pressure"] == 1012.8
    assert res["light"] == 150
    assert res["accelerometer"] == [0.05, -0.02, 0.98]
    assert res["s"] == "IDLE"
    assert res["state"] == 1


def test_find_available_port_fallback():
    """Verify find_available_port handles missing devices gracefully."""
    port = ArduinoBridge.find_available_port("/dev/nonexistent_mock_port")
    assert port is not None


def test_port_env_override(monkeypatch):
    """POTAETO_ARDUINO_PORT overrides the canonical symlink at construction time."""
    monkeypatch.setenv("POTAETO_ARDUINO_PORT", "/dev/ttyACM1")
    bridge = ArduinoBridge()
    assert bridge.port == "/dev/ttyACM1"


def test_port_explicit_argument_beats_env(monkeypatch):
    """An explicit port argument wins over the environment override."""
    monkeypatch.setenv("POTAETO_ARDUINO_PORT", "/dev/ttyACM1")
    bridge = ArduinoBridge(port="/dev/ttyACM9")
    assert bridge.port == "/dev/ttyACM9"


@pytest.mark.asyncio
async def test_connect_sends_handshake(monkeypatch):
    """connect() opens the port and sends a ping handshake with a short timeout."""
    bridge = ArduinoBridge(port="/dev/null")
    sent: list[tuple[str, dict | None, float | None]] = []

    async def fake_open_serial_connection(url, baudrate):  # noqa: ANN001
        return asyncio.StreamReader(), _FakeWriter()

    async def fake_send_command(cmd, params=None, *, cmd_id=None, timeout=None):  # noqa: ANN001
        sent.append((cmd, params, timeout))
        bridge.protocol_version = 1
        bridge.last_command_at = time.time()
        return {"ok": True, "id": cmd_id, "result": "pong"}

    import serial_asyncio

    monkeypatch.setattr(serial_asyncio, "open_serial_connection", fake_open_serial_connection)
    monkeypatch.setattr(bridge, "send_command", fake_send_command)

    assert await bridge.connect() is True
    assert bridge.is_connected is True
    assert sent and sent[0][0] == "ping"
    assert sent[0][2] is not None and sent[0][2] <= 2.0
    assert bridge.last_error is None
    assert bridge.protocol_version == 1
    await bridge.disconnect()


@pytest.mark.asyncio
async def test_handshake_timeout_records_error_but_keeps_port_open(monkeypatch):
    """A failed handshake sets last_error yet leaves the port open for retries."""
    bridge = ArduinoBridge(port="/dev/null")

    async def fake_open_serial_connection(url, baudrate):  # noqa: ANN001
        return asyncio.StreamReader(), _FakeWriter()

    async def fake_send_command(cmd, params=None, *, cmd_id=None, timeout=None):  # noqa: ANN001
        return {"ok": False, "error": "Command cmd_x timed out after 1.0s"}

    import serial_asyncio

    monkeypatch.setattr(serial_asyncio, "open_serial_connection", fake_open_serial_connection)
    monkeypatch.setattr(bridge, "send_command", fake_send_command)

    assert await bridge.connect() is True
    assert bridge.is_connected is True
    assert bridge.last_error is not None
    assert "timed out" in bridge.last_error.lower()
    await bridge.disconnect()


class _FakeWriter:
    """Minimal StreamWriter stand-in for connect() tests."""

    def write(self, data: bytes) -> None:
        return None

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:
        return None


def test_telemetry_updates_last_seen_without_clearing_command_error():
    """Telemetry timestamps the frame but does not mask a command/handshake error."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.last_error = "Handshake failed: command timed out after 1.0s"

    bridge.handle_line(json.dumps({"evt": "telemetry", "v": 1, "tempC": 21.0, "hum": 40.0}))

    assert bridge.last_telemetry_at is not None
    assert bridge.last_telemetry_at <= time.time()
    assert bridge.protocol_version == 1
    # A telemetry-only firmware still streams frames without understanding commands.
    assert bridge.last_error == "Handshake failed: command timed out after 1.0s"


def test_ack_updates_last_command_at():
    """A correlated ACK records last_command_at and clears last_error."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True
    bridge.last_error = "previous failure"

    async def scenario() -> None:
        async def ack() -> None:
            await asyncio.sleep(0.01)
            bridge.handle_line(json.dumps({"id": "cmd_ping", "ok": True, "v": 1}))

        task = asyncio.create_task(ack())
        res = await bridge.send_command("ping", cmd_id="cmd_ping", timeout=1.0)
        await task
        assert res["ok"] is True

    asyncio.run(scenario())
    assert bridge.last_command_at is not None
    assert bridge.protocol_version == 1
    assert bridge.last_error is None


def test_command_timeout_records_last_error():
    """A command timeout is surfaced through last_error."""
    bridge = ArduinoBridge(port="/dev/null", timeout=0.01)
    bridge.connected = True

    res = asyncio.run(bridge.send_command("led", {"r": 1, "g": 2, "b": 3}))
    assert res["ok"] is False
    assert bridge.last_error is not None
    assert "timed out" in bridge.last_error.lower()


# -- Telemetry history & continuous alerts ---------------------------------


def _insert_telemetry(conn: sqlite3.Connection, payload: dict, created_at: float) -> None:
    conn.execute(
        "INSERT INTO serial_events (event_type, payload_json, created_at) VALUES (?, ?, ?)",
        ("telemetry", json.dumps(payload), created_at),
    )


def test_history_buckets_aliases_and_filters(
    client, auth_headers, api_db: sqlite3.Connection
):
    """History normalizes aliases, averages into buckets, and honours fields."""
    now = int(time.time())
    for i in range(100):
        _insert_telemetry(
            api_db,
            {
                "evt": "telemetry",
                "tempC": 20.0 + i * 0.1,
                "hum": 40.0,
                "pressHpa": 1013.0,
                "a": 100 + i,
            },
            now + i,
        )
    api_db.commit()

    body = client.get(
        "/v1/hardware/telemetry/history",
        params={
            "since": now - 5,
            "until": now + 200,
            "fields": "temp,hum,press,light",
            "bucket": 10,
        },
        headers=auth_headers,
    ).json()

    assert body["fields"] == ["temp", "hum", "press", "light"]
    assert body["bucket"] == 10
    assert body["points"], "expected bucketed points"
    assert len(body["points"]) <= 2000
    assert all(point["t"] % 10 == 0 for point in body["points"])
    timestamps = [point["t"] for point in body["points"]]
    assert timestamps == sorted(timestamps)
    for point in body["points"]:
        assert set(point["values"]) <= {"temp", "hum", "press", "light"}
        assert point["values"]["hum"] == 40.0
        assert point["values"]["press"] == 1013.0


def test_history_caps_points_at_2000(client, auth_headers, api_db: sqlite3.Connection):
    """A dense window is capped at 2,000 points instead of returning raw rows."""
    now = int(time.time())
    # bucket=1 is clamped to 5 s, so a >10,000 s window is needed for >2,000
    # buckets. One row per second keeps the raw sample count realistic.
    for i in range(12_000):
        _insert_telemetry(api_db, {"evt": "telemetry", "temp": 20.0 + (i % 5)}, now - 12000 + i)
    api_db.commit()

    body = client.get(
        "/v1/hardware/telemetry/history",
        params={"since": now - 12100, "until": now + 10, "fields": "temp", "bucket": 1},
        headers=auth_headers,
    ).json()

    assert body["bucket"] == 5
    assert len(body["points"]) == 2000


def test_history_is_empty_without_rows(client, auth_headers):
    """No history returns an empty points list, not a fake flat line."""
    body = client.get(
        "/v1/hardware/telemetry/history", headers=auth_headers
    ).json()
    assert body["points"] == []
    assert body["ok"] is True


def test_alert_manager_updates_on_ingest(db: sqlite3.Connection):
    """Ingested telemetry feeds the alert manager without an explicit /alerts read."""
    from app.modules.hardware.alerts import get_alert_manager

    manager = get_alert_manager()
    manager.reset()
    bridge = ArduinoBridge(port="/dev/null", db=db)

    bridge.handle_line(json.dumps({"evt": "telemetry", "v": 1, "tempC": 36.0, "hum": 40.0}))

    history = manager.get_history()
    assert any(alert.metric == "temperature" for alert in history)
    manager.reset()


def test_alerts_history_endpoint(client, auth_headers):
    """The alerts history endpoint returns recent alert entries."""
    from app.modules.hardware.alerts import get_alert_manager

    manager = get_alert_manager()
    manager.reset()
    manager.update({"temperature": 40.0, "sound": 90.0})

    body = client.get(
        "/v1/hardware/sensors/alerts/history", headers=auth_headers
    ).json()

    assert body["ok"] is True
    assert body["count"] >= 1
    assert {alert["metric"] for alert in body["alerts"]} >= {"temperature"}
    manager.reset()


def test_firmware_telemetry_reads_real_sensors():
    """The sketch must emit sensor reads, not placeholder constants."""
    from pathlib import Path

    sketch = (
        Path(__file__).resolve().parents[3]
        / "firmware"
        / "table_robot_v3"
        / "table_robot_v3.ino"
    ).read_text(encoding="utf-8")

    # Real drivers are wired in.
    for call in (
        "HTS.readTemperature",
        "HTS.readHumidity",
        "BARO.readPressure",
        "APDS.readColor",
        "APDS.readProximity",
        "IMU.readAcceleration",
        "IMU.readGyroscope",
        "PDM.begin",
    ):
        assert call in sketch

    # Legacy-compatible field names stay on the wire.
    for field in ('"tempC"', '"hum"', '"pressHpa"', '"snd"', '"prox"', '"ax"', '"gx"', '"t"'):
        assert field in sketch

    # The old placeholder constants must be gone.
    for placeholder in ('t["tempC"] = 24.5', 't["hum"] = 45.0', 't["pressHpa"] = 1013.2'):
        assert placeholder not in sketch
    assert 't["sound"] = 42' not in sketch
