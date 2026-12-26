import dataclasses
import json
import sqlite3
import time

import pytest

from app.modules.telemetry.normalize import canonicalize_sample
from app.modules.telemetry.writer import TelemetryWriter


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


def test_writer_coalesces_paced_frames_into_few_commits(tmp_path):
    # Steady ingest: one frame every 20 ms arrives far apart relative to a
    # get_nowait() drain, but well inside a 0.2 s batch window.
    writer = TelemetryWriter(
        tmp_path / "telemetry.db", batch_size=100, flush_interval_s=0.2
    )
    writer.start()
    for i in range(10):
        assert writer.submit(_sample(i))
        time.sleep(0.02)
    time.sleep(0.3)
    writer.stop()

    stats = writer.stats()
    assert stats["written"] == 10
    assert stats["batches"] < stats["written"]
    assert stats["batches"] <= 3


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
    conn = sqlite3.connect(tmp_path / "telemetry.db")
    # The oldest frame (device_ms 0) was evicted; 1 and 2 survived in order.
    assert conn.execute("SELECT device_ms FROM sensor_samples ORDER BY device_ms").fetchall() == [
        (1,),
        (2,),
    ]
    conn.close()


def test_writer_dedupes_same_device_ms_within_two_seconds(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", flush_interval_s=0.05)
    writer.start()
    writer.submit(_sample(1, device_ms=500))
    writer.submit(_sample(2, device_ms=500))
    time.sleep(0.2)
    writer.stop()
    assert writer.stats()["duplicates"] == 1
    assert writer.stats()["written"] == 1


def test_writer_dedupes_device_ms_across_transports(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", flush_interval_s=0.05)
    writer.start()
    usb = canonicalize_sample(
        "telemetry", {"temp": 21.0, "t": 700}, ts_ms=1_800_000_000_000
    )
    ble = canonicalize_sample(
        "ble_telemetry", {"temp": 21.0, "t": 700}, ts_ms=1_800_000_000_050
    )
    assert usb.source == "usb"
    assert ble.source == "ble"
    assert writer.submit(usb) is True
    assert writer.submit(ble) is False
    time.sleep(0.2)
    writer.stop()
    stats = writer.stats()
    assert stats["duplicates"] == 1
    assert stats["written"] == 1
    conn = sqlite3.connect(tmp_path / "telemetry.db")
    assert conn.execute("SELECT source, device_ms FROM sensor_samples").fetchall() == [
        ("usb", 700)
    ]
    conn.close()


def test_writer_survives_unserializable_extra(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", batch_size=10, flush_interval_s=0.05)
    writer.submit(
        canonicalize_sample(
            "telemetry",
            {"temp": 21.0, "t": 900, "blob": b"\x00\x01"},  # bytes are not JSON
            ts_ms=1_800_000_000_000,
        )
    )
    writer.start()
    time.sleep(0.2)
    # The TypeError is not a sqlite3.Error; the writer must still be running.
    assert writer.stats()["written"] == 0
    writer.submit(_sample(9))
    time.sleep(0.2)
    # Asserted before stop(): stop() flushes on the calling thread, which would
    # hide a writer thread that died on the bad frame.
    assert writer.stats()["written"] == 1
    writer.stop()
    assert writer.stats()["written"] == 1
    conn = sqlite3.connect(tmp_path / "telemetry.db")
    assert conn.execute("SELECT device_ms FROM sensor_samples").fetchall() == [(9,)]
    conn.close()


def test_failed_batch_rolls_back_partial_rows(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", batch_size=10, flush_interval_s=0.05)
    writer.submit(_sample(1))
    # source is NOT NULL, so executemany inserts row 1 and then fails on row 2.
    writer.submit(dataclasses.replace(_sample(2), source=None))
    writer.submit(_sample(3))
    writer.start()
    time.sleep(0.2)
    assert writer.stats()["written"] == 0
    writer.submit(_sample(4))
    time.sleep(0.2)
    assert writer.stats()["written"] == 1
    writer.stop()
    assert writer.stats()["written"] == 1
    conn = sqlite3.connect(tmp_path / "telemetry.db")
    # The partial batch was rolled back, not committed by the next batch.
    assert conn.execute("SELECT device_ms FROM sensor_samples").fetchall() == [(4,)]
    conn.close()


def test_flush_rolls_back_a_failed_batch(tmp_path):
    writer = TelemetryWriter(
        tmp_path / "telemetry.db", batch_size=10, flush_interval_s=60
    )
    writer.submit(_sample(1))
    # source is NOT NULL, so executemany inserts row 1 and then fails on row 2.
    writer.submit(dataclasses.replace(_sample(2), source=None))
    with pytest.raises(sqlite3.IntegrityError):
        writer.flush()

    # A later flush/stop reuses the same connection; the stranded row 1 must
    # not ride along with the next commit.
    writer.submit(_sample(4))
    assert writer.flush() == 1
    writer.stop()
    conn = sqlite3.connect(tmp_path / "telemetry.db")
    assert conn.execute("SELECT device_ms FROM sensor_samples").fetchall() == [(4,)]
    conn.close()


def test_stop_keeps_a_live_thread_and_start_refuses_to_duplicate_it(
    tmp_path, monkeypatch
):
    writer = TelemetryWriter(
        tmp_path / "telemetry.db", batch_size=100, flush_interval_s=60
    )
    writer.start()
    thread = writer._thread
    assert thread is not None
    # A join that times out leaves the worker alive; stop() must keep the
    # reference so start() cannot spawn a second writer over the same queue.
    monkeypatch.setattr(thread, "join", lambda timeout=None: None)
    monkeypatch.setattr(thread, "is_alive", lambda: True)
    writer.stop()
    assert writer._thread is thread
    writer.start()
    assert writer._thread is thread
    monkeypatch.undo()
    writer.stop()


def test_stop_closes_the_flush_connection(tmp_path):
    writer = TelemetryWriter(tmp_path / "telemetry.db", flush_interval_s=60)
    writer.submit(_sample(1))
    assert writer.flush() == 1
    assert writer._flush_conn is not None
    writer.stop()
    assert writer._flush_conn is None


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

