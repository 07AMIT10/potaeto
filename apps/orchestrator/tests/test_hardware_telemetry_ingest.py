"""Bridge ingest wiring: telemetry frames go to the batched writer.

Both transport bridges own one decision: telemetry belongs in the batched
``telemetry.db`` writer when one is configured, while every other firmware
event keeps the legacy ``serial_events`` behaviour. The legacy path must stay
byte-for-byte identical when no writer is supplied, because the app only wires
the writer in a later task.
"""

import json

from app.hardware.arduino import ArduinoBridge
from app.hardware.ble_bridge import BleBridge


class _FakeWriter:
    """Minimal stand-in recording the samples a real writer would enqueue."""

    def __init__(self):
        self.samples = []

    def submit(self, sample):
        self.samples.append(sample)
        return True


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
    # BLE frames must not be mistaken for USB frames by the dedupe window.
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
