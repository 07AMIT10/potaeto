"""Bridge ingest wiring: telemetry frames go to the batched writer.

Both transport bridges own one decision: telemetry belongs in the batched
``telemetry.db`` writer when one is configured, while every other firmware
event keeps the legacy ``serial_events`` behaviour. The legacy path must stay
byte-for-byte identical when no writer is supplied, because the app only wires
the writer in a later task.
"""

import json

import pytest

from app.modules.hardware.arduino import ArduinoBridge
from app.modules.hardware.ble_bridge import BleBridge


class _FakeWriter:
    """Minimal stand-in recording the samples a real writer would enqueue."""

    def __init__(self):
        self.samples = []

    def submit(self, sample):
        self.samples.append(sample)
        return True


class _ExplodingWriter:
    """Writer stand-in whose sink fails on every frame."""

    def submit(self, sample):
        raise RuntimeError("queue exploded")


class _AlertSpy:
    """Stand-in alert manager recording the telemetry frames it receives."""

    def __init__(self):
        self.calls = []

    def check_telemetry(self, telemetry):
        self.calls.append(telemetry)


def _serial_event_count(db):
    return db.execute("SELECT COUNT(*) FROM serial_events").fetchone()[0]


# -- ArduinoBridge --------------------------------------------------------


def test_telemetry_goes_to_writer(db):
    writer = _FakeWriter()
    bridge = ArduinoBridge(db=db, telemetry_writer=writer)
    bridge.record_event("telemetry", {"temp": 21.5, "t": 123})
    assert len(writer.samples) == 1
    assert writer.samples[0].temp_c == 21.5
    assert _serial_event_count(db) == 0


def test_non_telemetry_still_uses_serial_events(db):
    writer = _FakeWriter()
    bridge = ArduinoBridge(db=db, telemetry_writer=writer)
    bridge.record_event("ack", {"id": "c1"})
    assert writer.samples == []
    assert _serial_event_count(db) == 1


def test_without_writer_legacy_path_is_unchanged(db):
    bridge = ArduinoBridge(db=db)
    bridge.record_event("telemetry", {"temp": 21.5})
    assert _serial_event_count(db) == 1


def test_handle_line_keeps_cache_when_writer_is_set(db):
    """Routing a frame to the writer must not skip the in-process cache."""
    writer = _FakeWriter()
    bridge = ArduinoBridge(db=db, telemetry_writer=writer)
    bridge.handle_line(
        json.dumps({"evt": "telemetry", "temp": 24.5, "hum": 50.2, "press": 1013.25})
    )

    assert bridge.latest_telemetry["temp"] == 24.5
    assert len(writer.samples) == 1
    assert writer.samples[0].hum_pct == 50.2
    assert _serial_event_count(db) == 0


# -- BleBridge ------------------------------------------------------------


def test_ble_telemetry_goes_to_writer(db):
    writer = _FakeWriter()
    bridge = BleBridge(db=db, telemetry_writer=writer)
    bridge.record_event("telemetry", {"temp": 21.5, "t": 123})
    assert len(writer.samples) == 1
    assert writer.samples[0].temp_c == 21.5
    # The prefix only records the transport in ``source``; dedupe remains
    # cross-source (keyed on device_ms alone), so BLE frames are not exempt.
    assert writer.samples[0].source == "ble"
    assert _serial_event_count(db) == 0


def test_ble_non_telemetry_still_uses_serial_events(db):
    writer = _FakeWriter()
    bridge = BleBridge(db=db, telemetry_writer=writer)
    bridge.record_event("ack", {"id": "c1"})
    assert writer.samples == []
    assert _serial_event_count(db) == 1


def test_ble_without_writer_legacy_path_is_unchanged(db):
    bridge = BleBridge(db=db)
    bridge.record_event("telemetry", {"temp": 21.5})
    rows = db.execute("SELECT event_type FROM serial_events").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "ble_telemetry"


# -- Sink robustness ------------------------------------------------------

BRIDGE_CLASSES = [
    pytest.param(ArduinoBridge, id="arduino"),
    pytest.param(BleBridge, id="ble"),
]


@pytest.mark.parametrize("bridge_cls", BRIDGE_CLASSES)
def test_writer_failure_is_contained_and_frame_dropped(db, caplog, bridge_cls):
    """A broken sink must not escape into the reader loop or the legacy table."""
    bridge = bridge_cls(db=db, telemetry_writer=_ExplodingWriter())

    with caplog.at_level("WARNING"):
        bridge.record_event("telemetry", {"temp": 21.5})

    assert "Failed to enqueue" in caplog.text
    assert _serial_event_count(db) == 0


@pytest.mark.parametrize("bridge_cls", BRIDGE_CLASSES)
def test_alert_manager_still_sees_telemetry_when_writer_is_set(
    db, monkeypatch, bridge_cls
):
    """Wiring the writer must not bypass the in-process alert manager."""
    spy = _AlertSpy()
    monkeypatch.setattr("app.modules.hardware.alerts.get_alert_manager", lambda: spy)
    writer = _FakeWriter()
    bridge = bridge_cls(db=db, telemetry_writer=writer)

    bridge.record_event("telemetry", {"temp": 21.5, "t": 123})

    assert len(spy.calls) == 1
    assert spy.calls[0]["temp"] == 21.5
    assert len(writer.samples) == 1
    assert _serial_event_count(db) == 0
