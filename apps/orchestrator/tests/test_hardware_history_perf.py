"""Regression tests for the telemetry-history read path.

Production incident: the 24 h aggregation ran on the shared connection while
holding ``WRITE_LOCK``, so ``/v1/health`` waited behind a multi-second read,
the watchdog declared the core down, and systemd restarted it. These tests pin
the three properties that prevent a repeat:

* the query runs on a dedicated read-only connection, never under the lock;
* a slow aggregation cannot delay a concurrent health probe;
* the PWA's 30 s polling reuses a short TTL cache instead of re-aggregating.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

HISTORY_URL = "/v1/hardware/telemetry/history"


def _insert(
    conn: sqlite3.Connection,
    payload: dict,
    created_at: float,
    event_type: str = "telemetry",
) -> None:
    conn.execute(
        "INSERT INTO serial_events (event_type, payload_json, created_at) VALUES (?, ?, ?)",
        (event_type, json.dumps(payload), created_at),
    )


@pytest.fixture()
def file_app(tmp_path):
    """A file-backed core so the read-only connection path is exercised.

    The shared ``client`` fixture is in-memory: a second connection cannot see
    that database, so the endpoint intentionally falls back to the shared
    handle there. Long reads in production are always file-backed.

    These are legacy-read regression tests (they seed ``serial_events`` and spy
    on the legacy fetch helper), so the app pins the legacy source; the rollup
    reader is covered by ``test_telemetry_history_rollup.py``.
    """
    from app.auth.pairing import PairingService
    from app.config import Settings
    from app.db.repositories.users import UserRepo
    from app.main import create_app

    app = create_app(
        Settings(
            db_path=str(tmp_path / "core.db"),
            cookie_secure=False,
            telemetry_source="legacy",
        )
    )
    db = app.state.db
    UserRepo(db).create("perf-user", user_id="perf-user")
    service = PairingService(db)
    token = service.exchange(service.create_code("perf-user"), "perf-device").token
    with TestClient(app) as client:
        yield client, app, {"Authorization": f"Bearer {token}"}


def test_history_uses_a_lock_free_readonly_connection(file_app, monkeypatch):
    """The aggregation opens its own ``mode=ro`` handle instead of the shared one.

    Whether ``WRITE_LOCK`` happens to be free at the instant the fetch starts is
    not asserted: another test writer may hold it briefly, and that is not this
    read's fault. The contract is structural — a dedicated read-only connection
    against the app database — which is what the spies below observe.
    """
    client, app, headers = file_app
    from app.modules.hardware import api as hardware_api
    from app.db import connection as db_connection

    now = int(time.time())
    _insert(app.state.db, {"temp": 21.0}, now - 5)
    app.state.db.commit()

    real_connect = db_connection.connect_readonly_db
    observed: dict[str, object] = {}

    def spy_connect(path, **kwargs):
        conn = real_connect(path, **kwargs)
        observed["path"] = Path(path).expanduser().resolve()
        observed["query_only"] = conn.execute("PRAGMA query_only").fetchone()[0]
        return conn

    monkeypatch.setattr(hardware_api, "connect_readonly_db", spy_connect)

    res = client.get(
        HISTORY_URL,
        params={"since": now - 60, "until": now, "fields": "temp", "bucket": 10},
        headers=headers,
    )

    assert res.status_code == 200, res.text
    assert res.json()["points"][0]["values"]["temp"] == pytest.approx(21.0)
    # FakeConnection-style spies could pass without ever opening a read-only
    # handle; require both the spy to fire and the session to be query-only.
    assert observed["query_only"] == 1
    assert observed["path"] == Path(app.state.settings.db_path).expanduser().resolve()


def test_slow_aggregation_does_not_block_health(file_app, monkeypatch):
    """A slow history read must leave ``/v1/health`` responsive.

    Health is issued from its own thread and recorded complete before the 2 s
    fetch finishes. The assertion is event-ordered, not a wall-clock threshold:
    if health queued behind the aggregation it could only finish after
    ``fetch_done`` was set.
    """
    client, app, headers = file_app
    from app.modules.hardware import api as hardware_api

    now = int(time.time())
    for i in range(100):
        _insert(app.state.db, {"temp": 20.0}, now - i)
    app.state.db.commit()

    real_fetch = hardware_api._history_fetch_rows
    started = threading.Event()
    fetch_done = threading.Event()

    def slow_fetch(*args, **kwargs):
        started.set()
        time.sleep(2.0)
        try:
            return real_fetch(*args, **kwargs)
        finally:
            fetch_done.set()

    monkeypatch.setattr(hardware_api, "_history_fetch_rows", slow_fetch)

    history_result: dict[str, int] = {}
    health_result: dict[str, object] = {}
    health_done = threading.Event()

    def run_history() -> None:
        res = client.get(
            HISTORY_URL,
            params={"since": now - 3600, "until": now, "fields": "temp"},
            headers=headers,
        )
        history_result["status"] = res.status_code

    def run_health() -> None:
        res = client.get("/v1/health")
        # Snapshot ordering at the instant health returned: the fetch must still
        # be in flight, otherwise health may have waited for it.
        health_result["response"] = res
        health_result["fetch_still_running"] = not fetch_done.is_set()
        health_done.set()

    worker = threading.Thread(target=run_history, name="slow-history")
    worker.start()
    assert started.wait(5.0), "history request never reached the aggregation"

    health_worker = threading.Thread(target=run_health, name="health-probe")
    health_worker.start()
    assert health_done.wait(5.0), "/v1/health did not complete"

    health = health_result["response"]
    assert health_result["fetch_still_running"] is True, (
        "health returned only after the slow history fetch finished"
    )
    assert health.status_code == 200
    assert health.json()["db"] == "ok"

    worker.join(timeout=10.0)
    health_worker.join(timeout=10.0)
    assert not worker.is_alive()
    assert not health_worker.is_alive()
    assert history_result["status"] == 200
    assert fetch_done.is_set()


def test_second_history_request_hits_the_cache(file_app, monkeypatch):
    """Identical and rolling-window polls run the aggregation once per minute."""
    client, app, headers = file_app
    from app.modules.hardware import api as hardware_api

    now = int(time.time())
    _insert(app.state.db, {"temp": 22.5}, now - 5)
    app.state.db.commit()

    real_fetch = hardware_api._history_fetch_rows
    calls: list[str] = []

    def counting_fetch(db_path, shared_conn, sql, params):
        calls.append(sql)
        return real_fetch(db_path, shared_conn, sql, params)

    monkeypatch.setattr(hardware_api, "_history_fetch_rows", counting_fetch)

    params = {"since": now - 3600, "until": now, "fields": "temp", "bucket": 60}
    first = client.get(HISTORY_URL, params=params, headers=headers)
    second = client.get(HISTORY_URL, params=params, headers=headers)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(calls) == 1

    # The PWA advances ``until`` by 30 s on every poll but keeps the window
    # length, bucket, and fields: that must not re-run the aggregation.
    rolling = client.get(
        HISTORY_URL,
        params={**params, "since": now + 30 - 3600, "until": now + 30},
        headers=headers,
    )
    assert rolling.status_code == 200
    assert rolling.json()["points"] == first.json()["points"]
    assert len(calls) == 1


def test_history_query_budget_aborts_a_runaway_read(file_app, monkeypatch):
    """A pathological scan is interrupted instead of pinning a worker forever."""
    _client, app, _headers = file_app
    from app.modules.hardware import api as hardware_api

    monkeypatch.setattr(hardware_api, "HISTORY_QUERY_BUDGET_SEC", 0.05)
    sql = (
        "WITH RECURSIVE cnt(x) AS ("
        "SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 1000000000"
        ") SELECT count(*) AS bucket_start FROM cnt"
    )

    began = time.perf_counter()
    with pytest.raises(sqlite3.OperationalError):
        hardware_api._history_fetch_rows(
            app.state.settings.db_path, app.state.db, sql, ()
        )
    assert time.perf_counter() - began < 5.0


def test_history_timeout_without_cache_returns_503(client, auth_headers, monkeypatch):
    """A wedged read fails fast with Retry-After instead of hanging forever."""
    from app.modules.hardware import api as hardware_api

    def timed_out(*args, **kwargs):
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(hardware_api, "_history_fetch_rows", timed_out)

    res = client.get(
        HISTORY_URL,
        params={"since": 1_700_000_000, "until": 1_700_000_100},
        headers=auth_headers,
    )

    assert res.status_code == 503
    assert res.headers["retry-after"] == "5"
    assert res.json()["error"]["code"] == "unavailable"


def test_history_timeout_serves_stale_cache(client, auth_headers, monkeypatch):
    """When the budget expires, the previous window is better than an error."""
    from app.modules.hardware import api as hardware_api

    now = int(time.time())
    params = {"since": now - 3600, "until": now, "fields": "temp", "bucket": 60}
    first = client.get(HISTORY_URL, params=params, headers=auth_headers)
    assert first.status_code == 200

    cache = client.app.state.telemetry_history_cache
    key = next(iter(cache._entries))
    entry = cache._entries[key]
    # Expire the entry past the fresh TTL but inside the stale grace window.
    cache._entries[key] = type(entry)(
        points=entry.points,
        stored_at=entry.stored_at - hardware_api.HISTORY_CACHE_TTL_SEC - 1.0,
    )

    def timed_out(*args, **kwargs):
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(hardware_api, "_history_fetch_rows", timed_out)

    stale = client.get(HISTORY_URL, params=params, headers=auth_headers)

    assert stale.status_code == 200
    assert stale.json()["points"] == first.json()["points"]
