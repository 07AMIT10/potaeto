"""History queries served from the telemetry rollup tiers.

The chart endpoint used to aggregate raw ``serial_events`` rows, which keeps
only seven days of data and silently truncated anything wider than 2,000
buckets. These tests pin the rollup-backed replacement: tier selection by
window, weighted aggregation from the per-field counts, an effective bucket
that always fits the point cap, and the endpoint fallback to the legacy read.
"""

from __future__ import annotations

import dataclasses
import itertools
import sqlite3
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app.modules.telemetry.connection import connect_telemetry_db, connect_telemetry_readonly
from app.modules.telemetry.query import choose_tier, query_history, resolve_bucket
from app.modules.telemetry.rollups import rebuild_rollup
from app.modules.telemetry.schema import ensure_telemetry_schema

HISTORY_URL = "/v1/hardware/telemetry/history"
BASE_MS = 1_800_000_000_000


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


def test_query_history_rebuckets_rollup_tiers(tmp_path):
    """Requested buckets aggregate whole tier rows, not one point per tier row.

    The computed bucket must not reuse the rollup table's ``bucket_ms`` column
    name: SQLite would group by that column instead of the requested width.
    """
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    base = 1_800_000_000_000
    for minute in range(10):
        conn.execute(
            "INSERT INTO sensor_samples "
            "(ts_ms, source, temp_c, quality, extra_json) "
            "VALUES (?, 'usb', ?, 0, '{}')",
            (base + minute * 60_000, float(minute)),
        )
    conn.commit()
    rebuild_rollup(conn, "1m", since_ms=base, until_ms=base + 600_000)

    points = query_history(
        conn,
        since_s=base / 1000,
        until_s=(base + 600_000) / 1000,
        bucket_s=300,
        fields=["temp"],
    )

    assert [point["t"] for point in points] == [base // 1000, base // 1000 + 300]
    assert [point["values"]["temp"] for point in points] == [2.0, 7.0]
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


def test_resolve_bucket_never_exceeds_the_contract_maximum():
    """Even a century-long window never echoes a bucket wider than one day."""
    _, bucket = resolve_bucket(100 * 365 * 86400, 60)
    assert bucket == 86_400


def _set_source(client, source: str) -> None:
    """Switch the app's telemetry source the way Task 9 wires ``Settings``."""
    client.app.state.settings = dataclasses.replace(
        client.app.state.settings, telemetry_source=source
    )


@contextmanager
def _rollup_client(tmp_path, *, seed: bool):
    """Build a file-backed core pointed at a (optionally populated) telemetry.db."""
    from app.auth.pairing import PairingService
    from app.config import Settings
    from app.db.repositories.users import UserRepo
    from app.main import create_app

    app = create_app(Settings(db_path=str(tmp_path / "core.db"), cookie_secure=False))
    db = app.state.db
    UserRepo(db).create("rollup-user", user_id="rollup-user")
    service = PairingService(db)
    token = service.exchange(service.create_code("rollup-user"), "rollup-device").token

    telemetry_path = tmp_path / "rollup-telemetry.db"
    conn = connect_telemetry_db(telemetry_path)
    ensure_telemetry_schema(conn)
    base = BASE_MS
    if seed:
        for i in range(120):
            conn.execute(
                "INSERT INTO sensor_samples "
                "(ts_ms, source, temp_c, quality, extra_json) "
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


@pytest.fixture()
def rollup_app(tmp_path):
    """A file-backed core whose history reads a populated telemetry.db."""
    with _rollup_client(tmp_path, seed=True) as app:
        yield app


@pytest.fixture()
def empty_rollup_app(tmp_path):
    """A file-backed core whose telemetry.db has the schema but no samples."""
    with _rollup_client(tmp_path, seed=False) as app:
        yield app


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
    from app.modules.hardware import api as hardware_api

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


@pytest.mark.parametrize("mode", ["new", "dual"])
def test_endpoint_uses_rollups_for_explicit_modes(rollup_app, mode):
    """``new`` and ``dual`` both route chart reads through the rollup tiers."""
    client, headers, base = rollup_app
    _set_source(client, mode)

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
    assert res.headers["x-telemetry-source"] == "rollup"
    assert [point["values"]["temp"] for point in res.json()["points"]] == [
        49.5,
        109.5,
    ]


def test_endpoint_clamps_rollup_window_to_telemetry_retention(rollup_app):
    """An unbounded rollup request reaches back five years, not to 1970."""
    from app.modules.hardware import api as hardware_api

    client, headers, base = rollup_app
    until = (base + 120_000) / 1000
    res = client.get(
        HISTORY_URL,
        params={"since": 0, "until": until, "fields": "temp", "bucket": 60},
        headers=headers,
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["since"] == pytest.approx(
        until - hardware_api.TELEMETRY_MAX_HISTORY_WINDOW_SEC
    )
    assert body["until"] == until
    assert hardware_api.MIN_HISTORY_BUCKET <= body["bucket"]
    assert body["bucket"] <= hardware_api.MAX_HISTORY_BUCKET_S
    assert len(body["points"]) <= hardware_api.MAX_HISTORY_POINTS


def test_endpoint_widens_the_bucket_instead_of_dropping_points(rollup_app):
    """A 90-day window at 60 s is widened so the 2,000-point cap holds."""
    client, headers, base = rollup_app
    until = (base + 120_000) / 1000
    since = until - 90 * 86400
    res = client.get(
        HISTORY_URL,
        params={"since": since, "until": until, "fields": "temp", "bucket": 60},
        headers=headers,
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["since"] == since
    assert body["bucket"] > 60
    assert body["bucket"] % 60 == 0
    assert (until - since) / body["bucket"] <= 2000
    assert len(body["points"]) <= 2000


def test_cached_response_echoes_the_effective_bucket(rollup_app):
    """A cache hit must report the widened bucket, not the requested one."""
    client, headers, base = rollup_app
    until = (base + 120_000) / 1000
    params = {
        "since": until - 90 * 86400,
        "until": until,
        "fields": "temp",
        "bucket": 60,
    }

    first = client.get(HISTORY_URL, params=params, headers=headers)
    second = client.get(HISTORY_URL, params=params, headers=headers)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    widened = first.json()["bucket"]
    assert widened > 60

    cache = client.app.state.telemetry_history_cache
    entries = list(cache._entries.values())
    assert len(entries) == 1
    assert entries[0].bucket == widened


def test_endpoint_empty_rollup_tier_returns_no_points(empty_rollup_app):
    """A schema-only telemetry.db is an empty chart, not an error and not legacy."""
    client, headers, base = empty_rollup_app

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
    assert res.headers["x-telemetry-source"] == "rollup"
    assert res.json()["points"] == []
    assert res.json()["ok"] is True


@pytest.mark.parametrize("window", [3600, 24 * 3600])
def test_endpoint_falls_back_to_legacy_when_rollups_are_empty(
    empty_rollup_app, window, monkeypatch
):
    """An upgraded host keeps its chart: empty rollups, recent serial_events.

    ``create_app`` creates a schema-only ``telemetry.db`` on first boot, while
    the pre-upgrade ``serial_events`` table still holds the last week. The chart
    must serve those rows (with the legacy header) instead of an empty history
    until the backfill runs.
    """
    client, headers, _base = empty_rollup_app
    monkeypatch.delenv("POTAETO_TELEMETRY_SOURCE", raising=False)
    _set_source(client, "new")

    now = time.time()
    client.app.state.db.execute(
        "INSERT INTO serial_events (event_type, payload_json, created_at) "
        "VALUES ('telemetry', '{\"temp\": 25.5}', ?)",
        (now - 30,),
    )
    client.app.state.db.commit()

    res = client.get(
        HISTORY_URL,
        params={
            "since": now - window,
            "until": now,
            "fields": "temp",
            "bucket": 30,
        },
        headers=headers,
    )

    assert res.status_code == 200, res.text
    assert res.headers["x-telemetry-source"] == "legacy"
    body = res.json()
    assert body["points"], "the retained serial_events rows were not served"
    assert body["points"][0]["values"]["temp"] == pytest.approx(25.5)


def test_endpoint_empty_rollups_without_legacy_rows_stay_empty(
    empty_rollup_app, monkeypatch
):
    """No rollup data and no legacy rows is an empty chart, not a fallback."""
    client, headers, _base = empty_rollup_app
    monkeypatch.delenv("POTAETO_TELEMETRY_SOURCE", raising=False)
    _set_source(client, "new")

    res = client.get(
        HISTORY_URL,
        params={"since": 1_700_000_000, "until": 1_700_000_600, "fields": "temp"},
        headers=headers,
    )

    assert res.status_code == 200, res.text
    assert res.headers["x-telemetry-source"] == "rollup"
    assert res.json()["points"] == []
    assert res.json()["ok"] is True


@pytest.mark.parametrize("param", ["since", "until"])
@pytest.mark.parametrize("bad", ["nan", "inf"])
def test_history_rejects_non_finite_bounds(client, auth_headers, param, bad):
    """``?until=nan`` is a 400, not a serializer 500."""
    params = {"since": 1_700_000_000, "until": 1_700_000_600}
    params[param] = bad

    res = client.get(HISTORY_URL, params=params, headers=auth_headers)

    assert res.status_code == 400, res.text
    assert res.json()["error"]["code"] == "bad_request"


def test_degraded_fallback_clamps_to_legacy_retention(rollup_app, monkeypatch):
    """A failing rollup read re-clamps to seven days and leaves no rollup cache.

    The old fallback kept the five-year rollup clamp, ran that against the
    week-long ``serial_events`` table, and cached the truncated result under the
    rollup key for a minute.
    """
    from app.modules.hardware import api as hardware_api

    client, headers, _base = rollup_app
    now = time.time()
    client.app.state.db.execute(
        "INSERT INTO serial_events (event_type, payload_json, created_at) "
        "VALUES ('telemetry', '{\"temp\": 24.5}', ?)",
        (now - 5,),
    )
    client.app.state.db.commit()

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("telemetry.db unavailable")

    monkeypatch.setattr(hardware_api, "query_history", broken)

    requested_since = now - 5 * 365 * 86400
    res = client.get(
        HISTORY_URL,
        params={
            "since": requested_since,
            "until": now,
            "fields": "temp",
            "bucket": 60,
        },
        headers=headers,
    )

    assert res.status_code == 200, res.text
    body = res.json()
    legacy_since = now - hardware_api.MAX_HISTORY_WINDOW_SEC
    assert body["since"] == pytest.approx(legacy_since)
    assert body["until"] == pytest.approx(now)
    assert body["points"][0]["values"]["temp"] == pytest.approx(24.5)
    assert res.headers["x-telemetry-source"] == "legacy"

    cache = client.app.state.telemetry_history_cache
    rollup_key = hardware_api._history_cache_key(
        requested_since, now, 60, ("temp",), "rollup"
    )
    legacy_key = hardware_api._history_cache_key(
        body["since"], now, 60, ("temp",), "legacy"
    )
    assert rollup_key not in cache._entries, "degraded points poisoned the rollup cache"
    assert legacy_key in cache._entries


def _seed_minute_tier(path, *, days: int) -> tuple[int, int]:
    """Insert one frame every 10 s and rebuild the 1m tier for ``days``."""
    conn = connect_telemetry_db(path)
    ensure_telemetry_schema(conn)
    end_ms = BASE_MS
    start_ms = end_ms - days * 86_400_000
    rows = [
        (
            ts,
            "usb",
            20.0 + (ts // 10_000) % 10,
            45.0,
            1000.0,
            100.0,
            30.0,
            5,
            0,
            "{}",
        )
        for ts in range(start_ms, end_ms, 10_000)
    ]
    conn.executemany(
        "INSERT INTO sensor_samples "
        "(ts_ms, source, temp_c, hum_pct, press_hpa, light, sound, prox, "
        "quality, extra_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    rebuild_rollup(conn, "1m", since_ms=start_ms, until_ms=end_ms)
    conn.close()
    return start_ms, end_ms


def test_rollup_history_latency_stays_in_the_millisecond_range(tmp_path):
    """24 h/60 s and 7 d/300 s reads finish well inside the request budget."""
    path = tmp_path / "telemetry.db"
    start_ms, end_ms = _seed_minute_tier(path, days=7)
    conn = connect_telemetry_readonly(path)
    fields = ["temp", "hum", "press", "light", "sound", "prox"]

    def best_of(since_s: float, until_s: float, bucket_s: int) -> tuple[float, list]:
        samples: list[float] = []
        points: list[dict] = []
        for _ in range(3):
            began = time.perf_counter()
            points = query_history(
                conn,
                since_s=since_s,
                until_s=until_s,
                bucket_s=bucket_s,
                fields=fields,
            )
            samples.append(time.perf_counter() - began)
        return min(samples), points

    day_ms = 86_400_000
    elapsed_24h, points_24h = best_of((end_ms - day_ms) / 1000, end_ms / 1000, 60)
    elapsed_7d, points_7d = best_of(start_ms / 1000, end_ms / 1000, 300)
    conn.close()

    assert len(points_24h) == 1440
    assert [point["t"] for point in points_24h] == sorted(
        {point["t"] for point in points_24h}
    )
    day_buckets = [b["t"] - a["t"] for a, b in itertools.pairwise(points_24h)]
    assert set(day_buckets) == {60}

    # 7 d at 300 s is 2,016 buckets, so the effective width widens to 360 s.
    assert len(points_7d) == (end_ms - start_ms) // 360_000
    assert [point["t"] for point in points_7d] == sorted(
        {point["t"] for point in points_7d}
    )
    week_buckets = [b["t"] - a["t"] for a, b in itertools.pairwise(points_7d)]
    assert set(week_buckets) == {360}

    assert elapsed_24h < 0.050, f"24 h/60 s query took {elapsed_24h * 1000:.1f} ms"
    assert elapsed_7d < 0.100, f"7 d/300 s query took {elapsed_7d * 1000:.1f} ms"
