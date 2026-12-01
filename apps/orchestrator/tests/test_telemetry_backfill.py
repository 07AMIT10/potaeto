import json

import pytest

from app.telemetry.backfill import backfill_sensor_events, verify_backfill
from app.telemetry.connection import connect_telemetry_db
from app.telemetry.schema import ensure_telemetry_schema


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

    # The state event is not telemetry, so resuming past the watermark copies
    # nothing and never duplicates the three samples already stored.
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
