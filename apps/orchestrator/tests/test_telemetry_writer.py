import json
import sqlite3
import time

from app.telemetry.normalize import canonicalize_sample
from app.telemetry.writer import TelemetryWriter


def _sample(i: int, *, device_ms: int | None = None):
    return canonicalize_sample(
        "telemetry",
        {"temp": 20.0 + i / 100, "snd": 10, "t": device_ms if device_ms is not None else i},
        ts_ms=1_800_000_000_000 + i * 10,
    )


def test_writer_batches_and_flushes(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", batch_size=10, flush_interval_s=0.05)
    writer.start()
    for i in range(25):
        assert writer.submit(_sample(i))
    time.sleep(0.3)
    writer.stop()
    assert writer.stats()["written"] == 25
    conn = __import__("sqlite3").connect(tmp_path / "telemetry.db")
    assert conn.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 25
    conn.close()


def test_writer_flushes_on_stop(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", batch_size=100, flush_interval_s=60)
    writer.start()
    for i in range(5):
        writer.submit(_sample(i))
    writer.stop()
    assert writer.stats()["written"] == 5


def test_writer_drops_oldest_when_queue_is_full(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", queue_size=2, batch_size=100, flush_interval_s=60)
    for i in range(3):
        writer.submit(_sample(i))
    writer.start()
    writer.stop()
    stats = writer.stats()
    assert stats["dropped"] == 1
    assert stats["written"] == 2


def test_writer_dedupes_same_device_ms_within_two_seconds(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", flush_interval_s=0.05)
    writer.start()
    writer.submit(_sample(1, device_ms=500))
    writer.submit(_sample(2, device_ms=500))
    time.sleep(0.2)
    writer.stop()
    assert writer.stats()["duplicates"] == 1
    assert writer.stats()["written"] == 1


def test_submit_payload_serializes_extra_and_reports_stats(tmp_path):
    writer = TelemetryWriter(
        tmp_path / "telemetry.db", batch_size=10, flush_interval_s=0.05
    )
    writer.start()
    assert writer.submit_payload(
        "ble_telemetry",
        {"temp": 21.5, "snd": 7, "t": 42, "rssi": -61, "fw": "1.4"},
        ts_ms=1_800_000_000_500,
    )
    time.sleep(0.2)
    writer.stop()

    stats = writer.stats()
    assert stats["received"] == 1
    assert stats["written"] == 1
    assert stats["batches"] >= 1
    assert stats["queue_depth"] == 0
    assert isinstance(stats["last_flush_ms"], float)

    conn = sqlite3.connect(tmp_path / "telemetry.db")
    row = conn.execute(
        "SELECT source, device_ms, temp_c, sound, extra_json FROM sensor_samples"
    ).fetchone()
    conn.close()
    assert row[0] == "ble"
    assert row[1] == 42
    assert row[2] == 21.5
    assert row[3] == 7.0
    assert json.loads(row[4]) == {"fw": "1.4", "rssi": -61}

