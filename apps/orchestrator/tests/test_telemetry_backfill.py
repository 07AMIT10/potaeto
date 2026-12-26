import json
import sqlite3

import pytest

from app.modules.telemetry.backfill import backfill_sensor_events, verify_backfill
from app.modules.telemetry.connection import connect_telemetry_db
from app.modules.telemetry.schema import ensure_telemetry_schema


def test_backfill_copies_and_is_resumable(db, tmp_path):
    for i in range(100):
        db.execute(
            "INSERT INTO serial_events (event_type, payload_json, created_at) "
            "VALUES ('telemetry', ?, ?)",
            ('{"temp": 20.0, "hum": 50.0, "t": %d}' % i, 1_800_000_000.0 + i),  # noqa: UP031
        )
    db.commit()
    telemetry = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(telemetry)

    first = backfill_sensor_events(db, telemetry, batch_size=30)
    assert first["copied"] == 100
    again = backfill_sensor_events(db, telemetry, batch_size=30)
    assert again["copied"] == 0  # watermark prevents duplicates
    assert telemetry.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 100
    report = verify_backfill(db, telemetry)
    assert report["counts_match"] is True
    telemetry.close()


def test_backfill_limit_canonicalizes_and_verifies_averages(db, tmp_path):
    events = (
        (
            "telemetry",
            {
                "temp": 20.0,
                "hum": 40.0,
                "press": 92.0,
                "light": 10,
                "snd": 5,
                "prox": 2,
            },
        ),
        (
            "ble_telemetry",
            {
                "humidity": 60.0,
                "temperature": 24.0,
                "pressure": 1013.0,
                "a": 30,
                "sound": 9,
                "proximity": 4,
                "t": 1234,
            },
        ),
        (
            "telemetry",
            {"tempC": 22.0, "hum": 50.0, "pressHpa": 1008.0},
        ),
        ("state", {"state": 2}),
    )
    for i, (event_type, payload) in enumerate(events):
        db.execute(
            "INSERT INTO serial_events (event_type, payload_json, created_at) "
            "VALUES (?, ?, ?)",
            (event_type, json.dumps(payload), 1_800_000_000.0 + i),
        )
    db.commit()

    telemetry = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(telemetry)

    first = backfill_sensor_events(db, telemetry, batch_size=2, limit=3)
    assert first["copied"] == 3
    assert first["scanned"] == 3
    assert telemetry.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 3

    # The fourth row is a state event filtered out in SQL, so a no-limit re-run
    # scans it and still copies nothing. Resume-from-watermark is covered by
    # test_limit_one_run_resumes_exactly_where_it_stopped below.
    again = backfill_sensor_events(db, telemetry)
    assert again["copied"] == 0
    assert telemetry.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 3

    # kPa and hPa frames both land as hPa; the averages must line up.
    row = telemetry.execute(
        "SELECT device_ms FROM sensor_samples WHERE device_ms IS NOT NULL"
    ).fetchone()
    assert row["device_ms"] == 1234

    report = verify_backfill(db, telemetry)
    assert report["counts_match"] is True
    assert report["averages_match"] is True
    assert report["averages"]["temp_c"]["app"] == pytest.approx(22.0)
    assert report["averages"]["hum_pct"]["app"] == pytest.approx(50.0)
    assert report["averages"]["press_hpa"]["app"] == pytest.approx(
        (920.0 + 1013.0 + 1008.0) / 3
    )
    assert report["averages"]["press_hpa"]["telemetry"] == pytest.approx(
        (920.0 + 1013.0 + 1008.0) / 3
    )
    assert report["averages"]["light"]["app"] == pytest.approx(20.0)
    assert report["averages"]["sound"]["app"] == pytest.approx(7.0)
    assert report["averages"]["prox"]["app"] == pytest.approx(3.0)
    telemetry.close()


def _insert_event(db, event_type, payload, created_at):
    """Insert one serial_events row, JSON-encoding a mapping payload."""
    encoded = payload if isinstance(payload, str) else json.dumps(payload)
    db.execute(
        "INSERT INTO serial_events (event_type, payload_json, created_at) "
        "VALUES (?, ?, ?)",
        (event_type, encoded, created_at),
    )


def test_limit_one_run_resumes_exactly_where_it_stopped(db, tmp_path):
    for i in range(3):
        _insert_event(db, "telemetry", {"temp": 20.0 + i}, 1_800_000_000.0 + i)
    db.commit()

    telemetry = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(telemetry)

    first = backfill_sensor_events(db, telemetry, limit=1)
    assert first["copied"] == 1
    assert first["last_id"] == 1
    assert telemetry.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 1

    second = backfill_sensor_events(db, telemetry)
    assert second["resumed_from"] == 1
    assert second["copied"] == 2
    assert telemetry.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 3

    third = backfill_sensor_events(db, telemetry)
    assert third["copied"] == 0
    assert telemetry.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 3
    telemetry.close()


def test_invalid_payload_advances_watermark_without_wedging(db, tmp_path):
    _insert_event(db, "telemetry", {"temp": 20.0}, 1_800_000_000.0)
    _insert_event(db, "telemetry", "not json at all", 1_800_000_001.0)
    _insert_event(db, "telemetry", {"temp": 22.0}, 1_800_000_002.0)
    db.commit()

    telemetry = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(telemetry)

    result = backfill_sensor_events(db, telemetry)
    assert result["copied"] == 2
    assert result["skipped"] == 1
    assert result["last_id"] == 3
    assert telemetry.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 2

    watermark = telemetry.execute(
        "SELECT value FROM telemetry_meta WHERE key = 'backfill_last_id'"
    ).fetchone()[0]
    assert watermark == "3"

    # The bad row must not make the watermark stall before it and loop forever.
    again = backfill_sensor_events(db, telemetry)
    assert again["scanned"] == 0
    assert again["copied"] == 0
    telemetry.close()


def test_failed_batch_rolls_back_samples_and_watermark(db, tmp_path):
    _insert_event(db, "telemetry", {"temp": 20.0}, 1_800_000_000.0)
    _insert_event(db, "telemetry", {"temp": 999.0}, 1_800_000_001.0)
    db.commit()

    telemetry = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(telemetry)
    telemetry.execute(
        "CREATE TRIGGER reject_hot BEFORE INSERT ON sensor_samples"
        " WHEN NEW.temp_c > 100 BEGIN SELECT RAISE(ABORT, 'too hot'); END"
    )
    telemetry.commit()

    # batch_size=1: the first (good) batch commits, the second batch aborts.
    with pytest.raises(sqlite3.IntegrityError):
        backfill_sensor_events(db, telemetry, batch_size=1)

    row = telemetry.execute(
        "SELECT value FROM telemetry_meta WHERE key = 'backfill_last_id'"
    ).fetchone()
    assert row[0] == "1"  # the failed batch did not advance the watermark
    assert telemetry.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 1

    telemetry.execute("DROP TRIGGER reject_hot")
    telemetry.commit()

    resumed = backfill_sensor_events(db, telemetry, batch_size=1)
    assert resumed["resumed_from"] == 1
    assert resumed["copied"] == 1
    assert telemetry.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 2
    telemetry.close()


def test_invalid_watermark_is_an_error_not_a_silent_reset(db, tmp_path):
    _insert_event(db, "telemetry", {"temp": 20.0}, 1_800_000_000.0)
    db.commit()

    telemetry = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(telemetry)
    telemetry.execute(
        "INSERT INTO telemetry_meta (key, value) VALUES ('backfill_last_id', 'garbage')"
    )
    telemetry.commit()

    with pytest.raises(ValueError, match="backfill_last_id"):
        backfill_sensor_events(db, telemetry)

    assert telemetry.execute("SELECT COUNT(*) FROM sensor_samples").fetchone()[0] == 0
    stored = telemetry.execute(
        "SELECT value FROM telemetry_meta WHERE key = 'backfill_last_id'"
    ).fetchone()[0]
    assert stored == "garbage"
    telemetry.close()
