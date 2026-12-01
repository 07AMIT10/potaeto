"""History queries served from the telemetry rollup tiers.

The chart endpoint used to aggregate raw ``serial_events`` rows, which keeps
only seven days of data and silently truncated anything wider than 2,000
buckets. These tests pin the rollup-backed replacement: tier selection by
window, weighted aggregation from the per-field counts, an effective bucket
that always fits the point cap, and the endpoint fallback to the legacy read.
"""

from __future__ import annotations

import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from app.telemetry.connection import connect_telemetry_db
from app.telemetry.query import choose_tier, query_history, resolve_bucket
from app.telemetry.rollups import rebuild_rollup
from app.telemetry.schema import ensure_telemetry_schema

HISTORY_URL = "/v1/hardware/telemetry/history"


def test_tier_selection():
    assert choose_tier(3600, 60) == "raw"
    assert choose_tier(86400, 60) == "1m"
    assert choose_tier(7 * 86400, 300) == "1m"
    assert choose_tier(30 * 86400, 1800) == "1h"


def test_query_history_returns_bucketed_points(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    for i in range(120):
        conn.execute(
            "INSERT INTO sensor_samples (ts_ms, source, temp_c, quality, extra_json) "
            "VALUES (?, 'usb', ?, 0, '{}')",
            (base + i * 1000, 20.0 + i),
        )
    conn.commit()
    rebuild_rollup(conn, "1m", since_ms=base, until_ms=base + 120_000)
    points = query_history(
        conn,
        since_s=base / 1000,
        until_s=(base + 120_000) / 1000,
        bucket_s=60,
        fields=["temp"],
    )
    assert len(points) == 2
    assert points[0]["values"]["temp"] == 49.5
    assert points[1]["values"]["temp"] == 109.5
    conn.close()


def test_query_history_weights_minute_rows_by_field_coverage(tmp_path):
    """A bucket where only half the frames had pressure must not be skewed."""
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    # Minute 0: 60 frames, but only half carry a pressure reading.
    for i in range(60):
        conn.execute(
            "INSERT INTO sensor_samples "
            "(ts_ms, source, temp_c, press_hpa, quality, extra_json) "
            "VALUES (?, 'usb', ?, ?, 0, '{}')",
            (base + i * 1000, 20.0, 1000.0 if i < 30 else None),
        )
    # Minute 1: 60 frames, all with a pressure reading.
    for i in range(60):
        conn.execute(
            "INSERT INTO sensor_samples "
            "(ts_ms, source, temp_c, press_hpa, quality, extra_json) "
            "VALUES (?, 'usb', ?, ?, 0, '{}')",
            (base + 60_000 + i * 1000, 30.0, 900.0),
        )
    conn.commit()
    rebuild_rollup(conn, "1m", since_ms=base, until_ms=base + 120_000)
    rebuild_rollup(conn, "1h", since_ms=base, until_ms=base + 120_000)

    points = query_history(
        conn,
        since_s=base / 1000,
        until_s=(base + 120_000) / 1000,
        bucket_s=3600,
        fields=["temp", "press"],
    )

    assert len(points) == 1
    # Both minutes carry 60 temperature readings, so temp is the plain mean.
    assert points[0]["values"]["temp"] == pytest.approx(25.0)
    # Pressure has 30 readings at 1000 hPa and 60 at 900 hPa: weighting by
    # coverage gives 933.33..., not the 925 a frame-count average would give.
    assert points[0]["values"]["press"] == pytest.approx((30 * 1000 + 60 * 900) / 90)
    conn.close()


def test_query_history_ignores_non_finite_bounds():
    """A ``nan``/``inf`` bound returns no points instead of raising."""
    conn = sqlite3.connect(":memory:")
    points = query_history(
        conn,
        since_s=float("nan"),
        until_s=float("inf"),
        bucket_s=60,
        fields=["temp"],
    )
    assert points == []
    conn.close()


def test_resolve_bucket_caps_the_point_count():
    """A 90-day window at 60 s buckets is widened so the response fits 2,000."""
    tier, bucket = resolve_bucket(90 * 86400, 60)
    assert tier == "1m"
    assert bucket % 60 == 0
    assert 90 * 86400 / bucket <= 2000

    raw_tier, raw_bucket = resolve_bucket(6 * 3600, 5)
    assert raw_tier == "raw"
    assert raw_bucket > 5
    assert 6 * 3600 / raw_bucket <= 2000


@pytest.fixture()
def rollup_app(tmp_path):
    """A file-backed core whose history reads a populated telemetry.db."""
    from app.auth.pairing import PairingService
    from app.config import Settings
    from app.db.repositories.users import UserRepo
    from app.main import create_app

    app = create_app(Settings(db_path=str(tmp_path / "core.db"), cookie_secure=False))
    db = app.state.db
    UserRepo(db).create("rollup-user", user_id="rollup-user")
    service = PairingService(db)
    token = service.exchange(service.create_code("rollup-user"), "rollup-device").token

    telemetry_path = tmp_path / "telemetry.db"
    conn = connect_telemetry_db(telemetry_path)
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    for i in range(120):
        conn.execute(
            "INSERT INTO sensor_samples (ts_ms, source, temp_c, quality, extra_json) "
            "VALUES (?, 'usb', ?, 0, '{}')",
            (base + i * 1000, 20.0 + i),
        )
    conn.commit()
    rebuild_rollup(conn, "1m", since_ms=base, until_ms=base + 120_000)
    rebuild_rollup(conn, "1h", since_ms=base, until_ms=base + 120_000)
    conn.close()

    app.state.telemetry_db_path = str(telemetry_path)
    with TestClient(app) as client:
        yield client, {"Authorization": f"Bearer {token}"}, base


def test_endpoint_serves_history_from_rollups(rollup_app, monkeypatch):
    monkeypatch.delenv("POTAETO_TELEMETRY_SOURCE", raising=False)
    client, headers, base = rollup_app

    res = client.get(
        HISTORY_URL,
        params={
            "since": base / 1000,
            "until": (base + 120_000) / 1000,
            "fields": "temp",
            "bucket": 60,
        },
        headers=headers,
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["bucket"] == 60
    assert [point["t"] for point in body["points"]] == [
        base // 1000,
        base // 1000 + 60,
    ]
    assert [point["values"]["temp"] for point in body["points"]] == [49.5, 109.5]


def test_endpoint_keeps_long_windows_longer_than_raw_retention(rollup_app, monkeypatch):
    """Rollups may answer a month-long window that serial_events could not."""
    client, headers, base = rollup_app
    monkeypatch.delenv("POTAETO_TELEMETRY_SOURCE", raising=False)

    until = (base + 120_000) / 1000
    since = until - 30 * 86400
    res = client.get(
        HISTORY_URL,
        params={"since": since, "until": until, "fields": "temp", "bucket": 1800},
        headers=headers,
    )

    assert res.status_code == 200, res.text
    body = res.json()
    # The legacy path clamps to seven days; the rollup path keeps the request.
    # Half-hour buckets snap up to the hourly tier's own width.
    assert body["since"] == since
    assert body["bucket"] == 3600
    assert body["points"] == [
        {"t": base // 1000, "values": {"temp": pytest.approx(79.5)}}
    ]


def test_endpoint_falls_back_to_legacy_on_request(rollup_app, monkeypatch):
    """An app configured for the legacy source keeps the old serial_events read.

    ``Settings.telemetry_source`` is the app's own switch; the environment is
    mirrored here because ``get_settings`` derives the setting from it in a
    real deployment.
    """
    import dataclasses

    client, headers, _base = rollup_app
    client.app.state.settings = dataclasses.replace(
        client.app.state.settings, telemetry_source="legacy"
    )
    monkeypatch.setenv("POTAETO_TELEMETRY_SOURCE", "legacy")

    now = time.time()
    client.app.state.db.execute(
        "INSERT INTO serial_events (event_type, payload_json, created_at) "
        "VALUES ('telemetry', '{\"temp\": 22.5}', ?)",
        (now - 5,),
    )
    client.app.state.db.commit()

    res = client.get(
        HISTORY_URL,
        params={"since": now - 60, "until": now, "fields": "temp", "bucket": 10},
        headers=headers,
    )

    assert res.status_code == 200, res.text
    assert res.json()["points"][0]["values"]["temp"] == pytest.approx(22.5)


def test_endpoint_falls_back_to_legacy_on_sqlite_error(rollup_app, monkeypatch):
    """A missing/breaking telemetry.db degrades to serial_events, not a 500."""
    client, headers, _base = rollup_app
    from app.api import hardware as hardware_api

    calls: list[int] = []

    def broken(*args, **kwargs):
        calls.append(1)
        raise sqlite3.OperationalError("no such table: sensor_samples")

    monkeypatch.setattr(hardware_api, "query_history", broken)

    now = time.time()
    client.app.state.db.execute(
        "INSERT INTO serial_events (event_type, payload_json, created_at) "
        "VALUES ('telemetry', '{\"temp\": 23.5}', ?)",
        (now - 5,),
    )
    client.app.state.db.commit()

    res = client.get(
        HISTORY_URL,
        params={"since": now - 60, "until": now, "fields": "temp", "bucket": 10},
        headers=headers,
    )

    assert res.status_code == 200, res.text
    assert calls, "the rollup query was never attempted"
    assert res.json()["points"][0]["values"]["temp"] == pytest.approx(23.5)
