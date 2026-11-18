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
DEFAULT_FIELDS = ["temp", "hum", "press", "light", "sound", "prox"]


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


def _history(client, **params):
    res = client.get(HISTORY_URL, params=params)
    assert res.status_code == 200, res.text
    return res.json()


def test_history_response_shape_and_empty_window(client):
    """The response keeps the documented keys and returns no points when empty."""
    body = _history(client, since=1_700_000_000, until=1_700_000_600)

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
    client, api_db: sqlite3.Connection, window: int, bucket: int, step: int, expected_points: int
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


def test_history_aliases_and_ble_rows(client, api_db: sqlite3.Connection):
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


def test_history_skips_malformed_json(client, api_db: sqlite3.Connection):
    """Malformed payloads are filtered in SQL and never break the read."""
    start = 1_700_000_000
    for i in range(100):
        _insert(api_db, {"evt": "telemetry", "temp": 25.0}, start + i)
    for i in range(50):
        _insert(api_db, "{not valid json", start + i)
    _insert(api_db, "[1, 2, 3]", start)
    api_db.commit()

    body = _history(client, since=start, until=start + 100, fields="temp", bucket=10)

    assert body["points"]
    assert all(point["values"]["temp"] == pytest.approx(25.0) for point in body["points"])


def test_history_malformed_only_window_is_empty(client, api_db: sqlite3.Connection):
    """A window with only unparseable rows returns no points, not an error."""
    start = 1_700_000_000
    for i in range(10):
        _insert(api_db, '{"temp": ', start + i)
    api_db.commit()

    body = _history(client, since=start, until=start + 100)

    assert body["points"] == []
    assert body["ok"] is True


def test_history_non_object_payloads_are_ignored(client, api_db: sqlite3.Connection):
    """Valid JSON that is not an object cannot carry telemetry fields."""
    start = 1_700_000_000
    _insert(api_db, "[1, 2, 3]", start)
    _insert(api_db, '"telemetry"', start + 1)
    _insert(api_db, "17", start + 2)
    api_db.commit()

    body = _history(client, since=start, until=start + 100, fields="temp")

    assert body["points"] == []


def test_history_filters_event_types(client, api_db: sqlite3.Connection):
    """Only telemetry event types feed the chart."""
    start = 1_700_000_000
    _insert(api_db, {"temp": 30.0}, start, event_type="led")
    _insert(api_db, {"temp": 30.0}, start, event_type="command")
    _insert(api_db, {"temp": 22.0}, start, event_type="telemetry")
    api_db.commit()

    body = _history(client, since=start, until=start + 10, fields="temp", bucket=10)

    assert [point["values"]["temp"] for point in body["points"]] == [22.0]


def test_history_never_interpolates_requested_fields(client, api_db: sqlite3.Connection):
    """Unknown/unsafe field names are echoed but never reach the SQL text."""
    start = 1_700_000_000
    _insert(api_db, {"temp": 23.0, "ax": 9.5}, start)
    api_db.commit()

    injection = "temp,ax,payload_json);DROP TABLE serial_events;--"
    body = _history(
        client,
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
        HISTORY_URL, params={"since": start, "until": start + 10}
    )
    assert still_readable.status_code == 200


def test_history_skips_non_numeric_values(client, api_db: sqlite3.Connection):
    """Strings/booleans are not averaged as zero, matching the old normalization."""
    start = 1_700_000_000
    _insert(api_db, {"temp": "hot", "hum": True}, start)
    _insert(api_db, {"temp": 24.0, "hum": 50.0}, start + 1)
    api_db.commit()

    body = _history(client, since=start, until=start + 10, fields="temp,hum", bucket=10)

    assert len(body["points"]) == 1
    assert body["points"][0]["values"] == {
        "hum": pytest.approx(50.0),
        "temp": pytest.approx(24.0),
    }


def test_history_swaps_inverted_window(client, api_db: sqlite3.Connection):
    """A backwards window is normalized instead of returning nothing."""
    start = 1_700_000_000
    _insert(api_db, {"temp": 26.0}, start + 5)
    api_db.commit()

    body = _history(client, since=start + 100, until=start, fields="temp", bucket=10)

    assert body["since"] == start
    assert body["until"] == start + 100
    assert body["points"][0]["values"]["temp"] == pytest.approx(26.0)
