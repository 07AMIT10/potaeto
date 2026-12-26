"""Wiring tests for telemetry settings, app state, and deep health.

The telemetry stores are owned by the core process: ``create_app`` resolves
where they live and opens the writer's connection, the lifespan starts the
batched writer thread and the rollup/prune loop, and the bridges hand frames to
that one writer. These tests pin those seams without touching real hardware.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules.patterns import runtime as patterns_runtime
from app.modules.telemetry import runtime as telemetry_runtime
from app.modules.hardware.api import _history_source
from app.config import Settings, get_settings
from app.main import create_app
from app.modules.telemetry.config import resolve_telemetry_paths


def _writer_thread_alive(writer) -> bool:
    """Whether the writer's background thread is still running.

    ``TelemetryWriter.stop`` clears its thread reference once the join
    succeeds, so a stopped writer has either no thread or a dead one.
    """
    thread = writer._thread
    return thread is not None and thread.is_alive()


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        db_path=tmp_path / "potaeto.db",
        telemetry_db_path=tmp_path / "telemetry.db",
        host_db_path=tmp_path / "host.db",
        cookie_secure=False,
    )


# -- path resolution -------------------------------------------------------


def test_resolve_paths_defaults_to_db_parent(tmp_path):
    telemetry, host = resolve_telemetry_paths(tmp_path / "potaeto.db")
    assert telemetry == tmp_path / "telemetry.db"
    assert host == tmp_path / "host.db"


def test_resolve_paths_honours_explicit_paths(tmp_path):
    telemetry, host = resolve_telemetry_paths(
        tmp_path / "potaeto.db",
        tmp_path / "elsewhere" / "sensors.db",
        tmp_path / "elsewhere" / "machine.db",
    )
    assert telemetry == tmp_path / "elsewhere" / "sensors.db"
    assert host == tmp_path / "elsewhere" / "machine.db"


def test_settings_default_to_unset_paths_and_new_source():
    settings = Settings(db_path="potaeto.db")
    # Empty means "resolve next to the core database"; the app fills it in.
    assert settings.telemetry_db_path == ""
    assert settings.host_db_path == ""
    assert settings.telemetry_source == "new"


def test_settings_read_telemetry_env(monkeypatch, tmp_path):
    monkeypatch.setenv("POTAETO_TELEMETRY_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("POTAETO_HOST_DB_PATH", str(tmp_path / "h.db"))
    monkeypatch.setenv("POTAETO_TELEMETRY_SOURCE", "legacy")
    get_settings.cache_clear()
    try:
        settings = get_settings()
    finally:
        get_settings.cache_clear()
    assert settings.telemetry_db_path == str(tmp_path / "t.db")
    assert settings.host_db_path == str(tmp_path / "h.db")
    assert settings.telemetry_source == "legacy"


# -- app state and lifespan ------------------------------------------------


def test_create_app_exposes_paths_without_starting_the_writer(tmp_path):
    app = create_app(_settings(tmp_path))

    assert app.state.telemetry_db_path == tmp_path / "telemetry.db"
    assert app.state.host_db_path == tmp_path / "host.db"
    assert app.state.telemetry_writer is not None
    # Opening the lifespan starts the thread; creating the app must not.
    assert not _writer_thread_alive(app.state.telemetry_writer)
    assert tmp_path.joinpath("telemetry.db").exists()
    app.state.telemetry_conn.close()
    app.state.db.close()


async def test_app_starts_writer_and_stops_cleanly(tmp_path):
    app = create_app(_settings(tmp_path))
    async with app.router.lifespan_context(app):
        writer = app.state.telemetry_writer
        assert writer is not None
        assert _writer_thread_alive(writer)
        assert writer.stats()["written"] == 0
    assert not _writer_thread_alive(app.state.telemetry_writer)


async def test_lifespan_catches_up_and_starts_maintenance_without_cron(
    monkeypatch, tmp_path
):
    """Telemetry maintenance is not part of the cron switch.

    ``_settings`` leaves ``scheduler_enabled`` at its default of ``False``, so
    this pins that a durable telemetry store still gets startup catch-up and a
    periodic maintenance task.
    """
    events: list[str] = []

    def fake_catch_up(_conn, **_kwargs):
        events.append("catch_up")
        return 0

    async def fake_loop(_conn, **_kwargs):
        events.append("loop")
        await asyncio.Event().wait()

    monkeypatch.setattr(telemetry_runtime, "catch_up_rollups", fake_catch_up)
    monkeypatch.setattr(telemetry_runtime, "_telemetry_maintenance_loop", fake_loop)

    app = create_app(_settings(tmp_path))
    async with app.router.lifespan_context(app):
        for _ in range(100):
            if "loop" in events:
                break
            await asyncio.sleep(0.01)
        assert events == ["catch_up", "loop"]


def test_bridges_receive_the_shared_writer(tmp_path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        state = client.app.state
        assert state.arduino_bridge.telemetry_writer is state.telemetry_writer
        assert (
            state.unified_robot_bridge.ble_bridge.telemetry_writer
            is state.telemetry_writer
        )


def test_memory_core_keeps_telemetry_stores_out_of_the_cwd(tmp_path, monkeypatch):
    """An in-memory core has no directory, so the stores get a temp home.

    Without this, every ``:memory:`` app (most of the suite) would create
    ``telemetry.db`` in whatever directory pytest happens to run from.
    """
    monkeypatch.chdir(tmp_path)
    app = create_app(Settings(db_path=":memory:", cookie_secure=False))

    telemetry_path = Path(app.state.telemetry_db_path)
    assert telemetry_path.parent != tmp_path
    assert telemetry_path.exists()
    app.state.telemetry_conn.close()
    app.state.db.close()


# -- deep health -----------------------------------------------------------


class FakeWriter:
    """Stand-in writer exposing only the stats surface health consumes."""

    def __init__(self, **stats) -> None:
        self._stats = stats
        self.stats_calls = 0

    def stats(self):
        self.stats_calls += 1
        return dict(self._stats)


class _UnusedConnection:
    """SQLite stand-in that fails loudly if the health path touches it."""

    def __getattr__(self, name: str):
        raise AssertionError(f"/v1/health used the telemetry write connection: .{name}")


def test_deep_health_reports_telemetry_stats(tmp_path):
    app = create_app(_settings(tmp_path))
    writer = FakeWriter(
        received=10, written=7, dropped=2, duplicates=1, queue_depth=3
    )
    app.state.telemetry_writer = writer
    store = app.state.telemetry_conn
    # The endpoint must never touch the long-lived write connection: replacing
    # it with a landmine turns any access into an assertion failure.
    app.state.telemetry_conn = _UnusedConnection()

    try:
        body = TestClient(app).get("/v1/health?deep=1").json()
    finally:
        store.close()
        app.state.db.close()

    telemetry = body["checks"]["telemetry"]
    assert telemetry["queue_depth"] == 3
    assert telemetry["dropped"] == 2
    assert telemetry["written"] == 7
    assert "db_path" not in telemetry
    assert telemetry["db_size_mb"] >= 0
    assert body["checks"]["host_db_size_mb"] >= 0
    assert str(tmp_path) not in str(body)
    assert writer.stats_calls == 1


def test_deep_health_survives_a_missing_telemetry_store(tmp_path):
    """Health reports the store's size without opening a write connection."""
    app = create_app(_settings(tmp_path))
    app.state.telemetry_writer = None
    app.state.telemetry_db_path = tmp_path / "missing" / "telemetry.db"

    try:
        response = TestClient(app).get("/v1/health?deep=1")
    finally:
        app.state.telemetry_conn.close()
        app.state.db.close()

    telemetry = response.json()["checks"]["telemetry"]
    assert telemetry["queue_depth"] == 0
    assert telemetry["dropped"] == 0
    assert telemetry["written"] == 0
    assert telemetry["db_size_mb"] == 0.0


# -- maintenance loop ------------------------------------------------------


async def test_maintenance_loop_rolls_up_and_prunes(monkeypatch, tmp_path):
    from app.modules.telemetry.connection import connect_telemetry_db
    from app.modules.telemetry.schema import ensure_telemetry_schema

    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    calls: list[str] = []

    def rollup(_conn):
        calls.append("rollup")
        return {}

    def prune(_conn):
        calls.append("prune")
        return {}

    monkeypatch.setattr(telemetry_runtime, "maintain_rollups", rollup)
    monkeypatch.setattr(telemetry_runtime, "prune_telemetry", prune)

    task = asyncio.create_task(
        telemetry_runtime._telemetry_maintenance_loop(
            conn, rollup_interval_s=0.01, prune_interval_s=0.02
        )
    )
    try:
        await asyncio.sleep(0.08)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        conn.close()

    assert calls.count("rollup") >= 3
    assert calls.count("prune") >= 1


def test_daily_episode_prune_removes_old_rows_once_per_day(tmp_path):
    from app.db.connection import connect_db, run_migrations
    from app.modules.patterns.repo import EpisodeRepo

    conn = connect_db(tmp_path / "potaeto.db")
    run_migrations(conn)
    try:
        now_ms = int(datetime(2026, 12, 2, 12, 0, tzinfo=UTC).timestamp() * 1000)
        day_ms = 24 * 60 * 60 * 1000
        episodes = EpisodeRepo(conn)
        old = episodes.create(
            scope="room",
            kind="light_step",
            start_ms=now_ms - 91 * day_ms,
            end_ms=now_ms - 91 * day_ms + 60_000,
            signals_json={},
            evidence_json={},
            dedupe_key="ep:old",
        )
        fresh = episodes.create(
            scope="room",
            kind="light_step",
            start_ms=now_ms - day_ms,
            end_ms=now_ms,
            signals_json={},
            evidence_json={},
            dedupe_key="ep:fresh",
        )

        assert patterns_runtime.prune_old_episodes(conn, now_ms=now_ms) == 1
        assert episodes.get(old.id) is None
        assert episodes.get(fresh.id) is not None

        # The daily branch is not due again an hour later.
        another_old = episodes.create(
            scope="room",
            kind="light_step",
            start_ms=now_ms - 100 * day_ms,
            end_ms=now_ms - 100 * day_ms + 60_000,
            signals_json={},
            evidence_json={},
            dedupe_key="ep:old-again",
        )
        assert (
            patterns_runtime.prune_old_episodes(conn, now_ms=now_ms + 3_600_000) == 0
        )
        assert episodes.get(another_old.id) is not None

        # It runs again once the persisted watermark is a day old.
        assert (
            patterns_runtime.prune_old_episodes(conn, now_ms=now_ms + day_ms + 1) == 1
        )
        assert episodes.get(another_old.id) is None
    finally:
        conn.close()


async def test_maintenance_loop_catches_up_when_the_watermark_stalls(
    monkeypatch, tmp_path
):
    from app.modules.telemetry.connection import connect_telemetry_db
    from app.modules.telemetry.schema import ensure_telemetry_schema

    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    calls: list[str] = []

    def rollup(_conn):
        calls.append("rollup")
        return {}

    def needs(_conn):
        calls.append("needs")
        return True

    def catch_up(_conn):
        calls.append("catch_up")
        return 0

    monkeypatch.setattr(telemetry_runtime, "maintain_rollups", rollup)
    monkeypatch.setattr(telemetry_runtime, "needs_catch_up", needs)
    monkeypatch.setattr(telemetry_runtime, "catch_up_rollups", catch_up)

    task = asyncio.create_task(
        telemetry_runtime._telemetry_maintenance_loop(
            conn, rollup_interval_s=0.01, prune_interval_s=60.0
        )
    )
    try:
        await asyncio.sleep(0.05)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        conn.close()

    assert calls[:3] == ["rollup", "needs", "catch_up"]
    assert calls.count("catch_up") >= 1


async def test_maintenance_loop_skips_catch_up_when_current(monkeypatch, tmp_path):
    from app.modules.telemetry.connection import connect_telemetry_db
    from app.modules.telemetry.schema import ensure_telemetry_schema

    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    calls: list[str] = []

    def rollup(_conn):
        calls.append("rollup")
        return {}

    def needs(_conn):
        calls.append("needs")
        return False

    def catch_up(_conn):
        calls.append("catch_up")
        return 0

    monkeypatch.setattr(telemetry_runtime, "maintain_rollups", rollup)
    monkeypatch.setattr(telemetry_runtime, "needs_catch_up", needs)
    monkeypatch.setattr(telemetry_runtime, "catch_up_rollups", catch_up)

    task = asyncio.create_task(
        telemetry_runtime._telemetry_maintenance_loop(
            conn, rollup_interval_s=0.01, prune_interval_s=60.0
        )
    )
    try:
        await asyncio.sleep(0.05)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        conn.close()

    assert "rollup" in calls
    assert "needs" in calls
    assert "catch_up" not in calls


async def test_maintenance_loop_waits_for_a_running_worker_on_cancel(
    monkeypatch, tmp_path
):
    """Cancellation must not close the shared connection under a live query."""
    import threading

    from app.modules.telemetry.connection import connect_telemetry_db
    from app.modules.telemetry.schema import ensure_telemetry_schema

    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow_rollup(_conn):
        started.set()
        release.wait(timeout=5)
        finished.set()
        return {}

    monkeypatch.setattr(telemetry_runtime, "maintain_rollups", slow_rollup)

    task = asyncio.create_task(
        telemetry_runtime._telemetry_maintenance_loop(
            conn, rollup_interval_s=0.01, prune_interval_s=60.0
        )
    )
    try:
        while not started.is_set():
            await asyncio.sleep(0.005)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
    finally:
        release.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        conn.close()

    assert finished.is_set()


async def test_maintenance_loop_logs_failures_and_keeps_running(
    monkeypatch, caplog, tmp_path
):
    from app.modules.telemetry.connection import connect_telemetry_db
    from app.modules.telemetry.schema import ensure_telemetry_schema

    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)

    def boom(_conn):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(telemetry_runtime, "maintain_rollups", boom)
    monkeypatch.setattr(telemetry_runtime, "prune_telemetry", boom)

    task = asyncio.create_task(
        telemetry_runtime._telemetry_maintenance_loop(
            conn, rollup_interval_s=0.01, prune_interval_s=0.02
        )
    )
    try:
        await asyncio.sleep(0.05)
        assert not task.done()
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        conn.close()

    assert any(
        "telemetry maintenance" in record.getMessage() for record in caplog.records
    )


# -- history source selection ----------------------------------------------

HISTORY_URL = "/v1/hardware/telemetry/history"


def _history_client(tmp_path: Path, *, source: str) -> tuple[FastAPI, dict]:
    """Build a file-backed app whose history source is ``source``.

    The core DB, telemetry store, and host store all live under ``tmp_path`` so
    the history read opens a real read-only connection.
    """
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo

    app = create_app(
        Settings(
            db_path=tmp_path / "potaeto.db",
            telemetry_db_path=tmp_path / "telemetry.db",
            host_db_path=tmp_path / "host.db",
            telemetry_source=source,
            cookie_secure=False,
        )
    )
    UserRepo(app.state.db).create("history-user", user_id="history-user")
    service = PairingService(app.state.db)
    token = service.exchange(service.create_code("history-user"), "history-device").token
    return app, {"Authorization": f"Bearer {token}"}


def _seed_rollup(app, now_s: float, *, temp_c: float) -> None:
    """Write one minute of samples and roll them into ``telemetry_1m``."""
    from app.modules.telemetry.rollups import rebuild_rollup

    base_ms = int((now_s - 3600) * 1000) // 60_000 * 60_000
    conn = app.state.telemetry_conn
    conn.executemany(
        "INSERT INTO sensor_samples "
        "(ts_ms, source, temp_c, quality, extra_json) VALUES (?, 'usb', ?, 0, '{}')",
        [(base_ms + sample * 1000, temp_c) for sample in range(60)],
    )
    conn.commit()
    rebuild_rollup(conn, "1m", since_ms=base_ms, until_ms=base_ms + 60_000)


def _seed_legacy(app, now_s: float, *, temp_c: float) -> None:
    """Write one legacy ``serial_events`` telemetry row."""
    app.state.db.execute(
        "INSERT INTO serial_events (event_type, payload_json, created_at) "
        "VALUES ('telemetry', ?, ?)",
        (f'{{"temp": {temp_c}}}', now_s - 5),
    )
    app.state.db.commit()


def test_history_uses_legacy_source_from_settings(tmp_path, monkeypatch):
    """``Settings(telemetry_source="legacy")`` reads ``serial_events``.

    The environment says ``new`` on purpose: the app's settings must win, or a
    test/dev run could not describe its own source.
    """
    monkeypatch.setenv("POTAETO_TELEMETRY_SOURCE", "new")
    app, headers = _history_client(tmp_path, source="legacy")
    now = time.time()
    _seed_rollup(app, now, temp_c=99.0)
    _seed_legacy(app, now, temp_c=22.5)

    try:
        with TestClient(app) as client:
            response = client.get(
                HISTORY_URL,
                params={
                    "since": now - 86400,
                    "until": now,
                    "fields": "temp",
                    "bucket": 60,
                },
                headers=headers,
            )
            assert response.status_code == 200, response.text
            body = response.json()
    finally:
        if app.state.telemetry_conn is not None:
            app.state.telemetry_conn.close()
        app.state.db.close()

    temps = [point["values"]["temp"] for point in body["points"]]
    assert temps and all(temp == pytest.approx(22.5) for temp in temps)


def test_history_uses_rollups_from_settings(tmp_path, monkeypatch):
    """``Settings(telemetry_source="new")`` reads the seeded ``telemetry_1m``.

    The environment says ``legacy`` on purpose: the rollup store wins because
    the app setting says so, and the decoy ``serial_events`` row is ignored.
    """
    monkeypatch.setenv("POTAETO_TELEMETRY_SOURCE", "legacy")
    app, headers = _history_client(tmp_path, source="new")
    now = time.time()
    _seed_rollup(app, now, temp_c=99.0)
    _seed_legacy(app, now, temp_c=22.5)

    try:
        with TestClient(app) as client:
            response = client.get(
                HISTORY_URL,
                params={
                    "since": now - 86400,
                    "until": now,
                    "fields": "temp",
                    "bucket": 60,
                },
                headers=headers,
            )
            assert response.status_code == 200, response.text
            body = response.json()
    finally:
        if app.state.telemetry_conn is not None:
            app.state.telemetry_conn.close()
        app.state.db.close()

    temps = [point["values"]["temp"] for point in body["points"]]
    assert temps == [pytest.approx(99.0)]


@pytest.mark.parametrize(
    ("env_source", "use_rollups"),
    [("legacy", False), ("new", True), ("  LEGACY  ", False), ("", True)],
)
def test_history_source_falls_back_to_the_environment(
    monkeypatch, env_source, use_rollups
):
    """Without ``app.state.settings`` the env switch still chooses the reader.

    A bare ``Request`` (middleware, scripts, older routing) carries no settings
    object, so ``POTAETO_TELEMETRY_SOURCE`` must decide; the value is trimmed
    and lowercased, and an unset variable falls back to ``new``.
    """
    if env_source:
        monkeypatch.setenv("POTAETO_TELEMETRY_SOURCE", env_source)
    else:
        monkeypatch.delenv("POTAETO_TELEMETRY_SOURCE", raising=False)

    telemetry_path = Path("/var/lib/potaeto/telemetry.db")
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(telemetry_db_path=telemetry_path))
    )

    path, rollups = _history_source(request)

    assert path == str(telemetry_path)
    assert rollups is use_rollups


def test_history_source_disabled_without_a_store(monkeypatch):
    """No configured telemetry path means legacy, whatever the source says."""
    monkeypatch.setenv("POTAETO_TELEMETRY_SOURCE", "new")
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

    assert _history_source(request) == (None, False)
