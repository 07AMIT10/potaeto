"""Tests for the SQL-aggregated telemetry history endpoint.

The endpoint must bucket ``serial_events`` in SQLite (``json_extract`` +
``AVG``) instead of loading every raw row into Python. These tests exercise
realistic row counts so grouping, aliases, malformed payloads, and the point
cap are all covered.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

HISTORY_URL = "/v1/hardware/telemetry/history"
ALERTS_HISTORY_URL = "/v1/hardware/sensors/alerts/history"
DEFAULT_FIELDS = ["temp", "hum", "press", "light", "sound", "prox"]
MAX_WINDOW_SECONDS = 7 * 24 * 60 * 60
MIN_BUCKET_SECONDS = 5


def _insert(
    conn: sqlite3.Connection,
    payload: dict | str,
    created_at: float,
    event_type: str = "telemetry",
) -> None:
    conn.execute(
        "INSERT INTO serial_events (event_type, payload_json, created_at) VALUES (?, ?, ?)",
        (event_type, payload if isinstance(payload, str) else json.dumps(payload), created_at),
    )


def _history(client, headers, **params):
    res = client.get(HISTORY_URL, params=params, headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


def test_history_requires_device_auth(client):
    """Telemetry history is device data; anonymous reads are rejected."""
    assert client.get(HISTORY_URL).status_code == 401


def test_alert_history_requires_device_auth(client):
    """Alert history is device data; anonymous reads are rejected."""
    assert client.get(ALERTS_HISTORY_URL).status_code == 401


@pytest.mark.parametrize("url", [HISTORY_URL, ALERTS_HISTORY_URL])
def test_history_accepts_device_token(client, auth_headers, url):
    """A paired device may read both history feeds."""
    assert client.get(url, headers=auth_headers).status_code == 200


def test_history_response_shape_and_empty_window(client, auth_headers):
    """The response keeps the documented keys and returns no points when empty."""
    body = _history(client, auth_headers, since=1_700_000_000, until=1_700_000_600)

    assert set(body) == {"points", "fields", "bucket", "since", "until", "ok"}
    assert body["points"] == []
    assert body["fields"] == DEFAULT_FIELDS
    assert body["bucket"] == 10
    assert body["since"] == 1_700_000_000
    assert body["until"] == 1_700_000_600
    assert body["ok"] is True


@pytest.mark.parametrize(
    ("window", "bucket", "step", "expected_points"),
    [
        # 1 h at 10 s buckets; a row every 5 s puts two samples in each
        # bucket so AVG actually combines values.
        (3600, 10, 5, 360),
        # 24 h at 60 s buckets.
        (24 * 3600, 60, 30, 1440),
        # 7 d at 300 s buckets -> 2016 buckets, capped at the newest 2,000.
        (7 * 24 * 3600, 300, 120, 2000),
    ],
)
def test_history_buckets_windows(
    client,
    auth_headers,
    api_db: sqlite3.Connection,
    window: int,
    bucket: int,
    step: int,
    expected_points: int,
):
    """1 h / 24 h / 7 d windows aggregate into aligned, ordered buckets."""
    start = 1_700_000_000
    start -= start % bucket
    samples: list[tuple[int, float]] = []
    for i, ts in enumerate(range(start, start + window, step), start=0):
        value = 20.0 + (i % 5) * 0.5
        _insert(api_db, {"evt": "telemetry", "temp": value}, ts)
        samples.append((ts, value))
    api_db.commit()

    body = _history(
        client,
        auth_headers,
        since=start,
        until=start + window,
        fields="temp",
        bucket=bucket,
    )

    # Independent expectation: the same averaging the old implementation did,
    # computed here from the rows we inserted.
    expected: dict[int, list[float]] = {}
    for ts, value in samples:
        expected.setdefault(ts // bucket * bucket, []).append(value)
    expected_pairs = [
        (t, round(sum(values) / len(values), 3))
        for t, values in sorted(expected.items())
    ][-2000:]

    points = body["points"]
    assert body["bucket"] == bucket
    assert len(points) == expected_points
    assert all(point["t"] % bucket == 0 for point in points)
    assert all(set(point["values"]) == {"temp"} for point in points)
    assert [(point["t"], point["values"]["temp"]) for point in points] == expected_pairs
    # The newest bucket is always present (the cap drops the oldest points).
    assert points[-1]["t"] == start + window - bucket


def test_history_aliases_and_ble_rows(client, auth_headers, api_db: sqlite3.Connection):
    """Firmware aliases normalize and BLE telemetry rows are included."""
    start = 1_700_000_000
    for i in range(300):
        _insert(
            api_db,
            {
                "evt": "telemetry",
                "tempC": 21.0 + i * 0.01,
                "humidity": 45.0,
                "pressHpa": 1008.0,
                "a": 100,
                "snd": 55,
                "proximity": 12,
            },
            start + i,
            event_type="ble_telemetry" if i % 2 else "telemetry",
        )
    api_db.commit()

    body = _history(
        client,
        auth_headers,
        since=start,
        until=start + 300,
        fields="tempC,humidity,pressHpa,a,snd,proximity",
        bucket=10,
    )

    assert body["fields"] == DEFAULT_FIELDS
    assert body["points"]
    for point in body["points"]:
        assert set(point["values"]) == set(DEFAULT_FIELDS)
        assert point["values"]["hum"] == pytest.approx(45.0)
        assert point["values"]["press"] == pytest.approx(1008.0)
        assert point["values"]["light"] == pytest.approx(100.0)
        assert point["values"]["sound"] == pytest.approx(55.0)
        assert point["values"]["prox"] == pytest.approx(12.0)


def test_history_skips_malformed_json(client, auth_headers, api_db: sqlite3.Connection):
    """Malformed payloads are filtered in SQL and never break the read."""
    start = 1_700_000_000
    for i in range(100):
        _insert(api_db, {"evt": "telemetry", "temp": 25.0}, start + i)
    for i in range(50):
        _insert(api_db, "{not valid json", start + i)
    _insert(api_db, "[1, 2, 3]", start)
    api_db.commit()

    body = _history(
        client, auth_headers, since=start, until=start + 100, fields="temp", bucket=10
    )

    assert body["points"]
    assert all(point["values"]["temp"] == pytest.approx(25.0) for point in body["points"])


def test_history_malformed_only_window_is_empty(client, auth_headers, api_db: sqlite3.Connection):
    """A window with only unparseable rows returns no points, not an error."""
    start = 1_700_000_000
    for i in range(10):
        _insert(api_db, '{"temp": ', start + i)
    api_db.commit()

    body = _history(client, auth_headers, since=start, until=start + 100)

    assert body["points"] == []
    assert body["ok"] is True


def test_history_non_object_payloads_are_ignored(client, auth_headers, api_db: sqlite3.Connection):
    """Valid JSON that is not an object cannot carry telemetry fields."""
    start = 1_700_000_000
    _insert(api_db, "[1, 2, 3]", start)
    _insert(api_db, '"telemetry"', start + 1)
    _insert(api_db, "17", start + 2)
    api_db.commit()

    body = _history(client, auth_headers, since=start, until=start + 100, fields="temp")

    assert body["points"] == []


def test_history_filters_event_types(client, auth_headers, api_db: sqlite3.Connection):
    """Only telemetry event types feed the chart."""
    start = 1_700_000_000
    _insert(api_db, {"temp": 30.0}, start, event_type="led")
    _insert(api_db, {"temp": 30.0}, start, event_type="command")
    _insert(api_db, {"temp": 22.0}, start, event_type="telemetry")
    api_db.commit()

    body = _history(client, auth_headers, since=start, until=start + 10, fields="temp", bucket=10)

    assert [point["values"]["temp"] for point in body["points"]] == [22.0]


def test_history_never_interpolates_requested_fields(client, auth_headers, api_db: sqlite3.Connection):
    """Unknown/unsafe field names are echoed but never reach the SQL text."""
    start = 1_700_000_000
    _insert(api_db, {"temp": 23.0, "ax": 9.5}, start)
    api_db.commit()

    injection = "temp,ax,payload_json);DROP TABLE serial_events;--"
    body = _history(
        client,
        auth_headers,
        since=start,
        until=start + 10,
        fields=injection,
        bucket=10,
    )

    assert body["fields"] == [
        "temp",
        "ax",
        "payload_json);DROP TABLE serial_events;--",
    ]
    assert [point["t"] for point in body["points"]] == [start]
    for point in body["points"]:
        # Only the fixed field map contributes values; the arbitrary `ax` key
        # and the injected text are dropped.
        assert set(point["values"]) == {"temp"}
        assert point["values"]["temp"] == pytest.approx(23.0)

    # The table is still there and readable.
    still_readable = client.get(
        HISTORY_URL,
        params={"since": start, "until": start + 10},
        headers=auth_headers,
    )
    assert still_readable.status_code == 200


def test_history_skips_non_numeric_values(client, auth_headers, api_db: sqlite3.Connection):
    """Strings/booleans are not averaged as zero, matching the old normalization."""
    start = 1_700_000_000
    _insert(api_db, {"temp": "hot", "hum": True}, start)
    _insert(api_db, {"temp": 24.0, "hum": 50.0}, start + 1)
    api_db.commit()

    body = _history(client, auth_headers, since=start, until=start + 10, fields="temp,hum", bucket=10)

    assert len(body["points"]) == 1
    assert body["points"][0]["values"] == {
        "hum": pytest.approx(50.0),
        "temp": pytest.approx(24.0),
    }


def test_history_swaps_inverted_window(client, auth_headers, api_db: sqlite3.Connection):
    """A backwards window is normalized instead of returning nothing."""
    start = 1_700_000_000
    _insert(api_db, {"temp": 26.0}, start + 5)
    api_db.commit()

    body = _history(client, auth_headers, since=start + 100, until=start, fields="temp", bucket=10)

    assert body["since"] == start
    assert body["until"] == start + 100
    assert body["points"][0]["values"]["temp"] == pytest.approx(26.0)


def test_history_clamps_unbounded_window_and_tiny_bucket(client, auth_headers):
    """``since=0&bucket=1`` cannot create an unbounded number of buckets."""
    until = 1_700_000_000
    body = _history(client, auth_headers, since=0, until=until, bucket=1)

    assert body["bucket"] == MIN_BUCKET_SECONDS
    assert body["since"] == until - MAX_WINDOW_SECONDS
    assert body["until"] == until


@pytest.mark.parametrize(
    ("bucket", "expected"),
    [(0, 10), (-10, 10), (1, MIN_BUCKET_SECONDS), (4, MIN_BUCKET_SECONDS)],
)
def test_history_clamps_bucket_below_minimum(client, auth_headers, bucket: int, expected: int):
    """Non-positive buckets use the default; sub-minimum buckets are raised."""
    body = _history(
        client,
        auth_headers,
        since=1_700_000_000,
        until=1_700_000_100,
        bucket=bucket,
    )
    assert body["bucket"] == expected


def test_history_keeps_long_windows_within_the_maximum(
    client, auth_headers, api_db: sqlite3.Connection
):
    """Rows older than the maximum window are excluded and reported honestly."""
    until = 1_700_000_000
    start = until - MAX_WINDOW_SECONDS
    _insert(api_db, {"temp": 10.0}, start - 3600)
    _insert(api_db, {"temp": 20.0}, start + 60)
    api_db.commit()

    body = _history(client, auth_headers, since=0, until=until, fields="temp", bucket=600)

    assert body["since"] == start
    assert [point["values"]["temp"] for point in body["points"]] == [20.0]


def test_history_memory_database_uses_shared_fetch_all(
    client, auth_headers, api_db: sqlite3.Connection, monkeypatch
):
    """In-memory databases cannot open a second handle, so use ``fetch_all``.

    File-backed cores take the lock-free read-only path (covered in
    ``test_hardware_history_perf``); this pins the test-only fallback that keeps
    the in-memory fixture readable.
    """
    from app.modules.hardware import api as hardware_api

    calls: list[str] = []
    real_fetch_all = hardware_api.fetch_all

    def spy(conn, sql, params=()):
        calls.append(sql)
        return real_fetch_all(conn, sql, params)

    monkeypatch.setattr(hardware_api, "fetch_all", spy)
    start = 1_700_000_000
    _insert(api_db, {"temp": 21.0}, start)
    api_db.commit()

    body = _history(client, auth_headers, since=start, until=start + 10, fields="temp")

    assert body["points"][0]["values"]["temp"] == pytest.approx(21.0)
    assert len(calls) == 1
    assert "GROUP BY bucket_start" in calls[0]




@pytest.mark.parametrize(
    ("payload", "expected_hpa"),
    [
        # Legacy firmware: raw kPa key.
        ({"evt": "telemetry", "pressHpa": 91.8}, 918.0),
        # table_robot_v3: already hPa.
        ({"evt": "telemetry", "pressHpa": 918}, 918.0),
        # Already-normalized payloads use the canonical `press` key.
        ({"evt": "telemetry", "press": 91.8}, 918.0),
        ({"evt": "telemetry", "press": 918}, 918.0),
    ],
)
def test_history_pressure_matches_telemetry_unit_rule(
    client, auth_headers, api_db: sqlite3.Connection, payload: dict, expected_hpa: float
):
    """History scales kPa (< 200) to hPa and leaves hPa untouched."""
    start = 1_700_000_000
    _insert(api_db, payload, start)
    api_db.commit()

    body = _history(
        client, auth_headers, since=start, until=start + 10, fields="press", bucket=10
    )

    assert len(body["points"]) == 1
    assert body["points"][0]["values"]["press"] == pytest.approx(expected_hpa)


def test_history_mixed_pressure_units_average_in_hpa(
    client, auth_headers, api_db: sqlite3.Connection
):
    """A bucket containing both firmware formats averages comparable hPa values."""
    start = 1_700_000_000
    _insert(api_db, {"evt": "telemetry", "pressHpa": 91.8}, start)
    _insert(api_db, {"evt": "telemetry", "pressHpa": 918}, start + 1)
    api_db.commit()

    body = _history(
        client, auth_headers, since=start, until=start + 10, fields="press", bucket=10
    )

    assert body["points"][0]["values"]["press"] == pytest.approx(918.0)


def test_history_pressure_scaling_leaves_other_fields_unchanged(
    client, auth_headers, api_db: sqlite3.Connection
):
    """Only pressure is unit-normalized; temperature, humidity, and light stay raw."""
    start = 1_700_000_000
    _insert(
        api_db,
        {
            "evt": "telemetry",
            "temp": 23.4,
            "hum": 48.7,
            "pressHpa": 91.8,
            "a": 250,
            "snd": 55,
            "proximity": 12,
        },
        start,
    )
    api_db.commit()

    body = _history(
        client,
        auth_headers,
        since=start,
        until=start + 10,
        fields="temp,hum,press,light,sound,prox",
        bucket=10,
    )

    assert body["points"][0]["values"] == {
        "hum": pytest.approx(48.7),
        "light": pytest.approx(250.0),
        "press": pytest.approx(918.0),
        "prox": pytest.approx(12.0),
        "sound": pytest.approx(55.0),
        "temp": pytest.approx(23.4),
    }

