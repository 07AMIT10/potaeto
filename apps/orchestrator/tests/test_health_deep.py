"""Tests for the opt-in deep health contract on ``/v1/health``."""

from __future__ import annotations

import time

import pytest

from app.api import health as health_module


class FakeBridge:
    """Minimal stand-in for the unified bridge's health surface."""

    def __init__(self, *, connected: bool, last_telemetry_at: float | None) -> None:
        self.is_connected = connected
        self.last_telemetry_at = last_telemetry_at


@pytest.fixture()
def fake_bridge(monkeypatch):
    def install(*, connected: bool, last_telemetry_at: float | None) -> None:
        monkeypatch.setattr(
            health_module,
            "get_unified_bridge",
            lambda: FakeBridge(
                connected=connected, last_telemetry_at=last_telemetry_at
            ),
        )

    return install


def test_live_is_public_and_never_touches_the_database(client, monkeypatch):
    """/v1/live answers even when the database is unusable.

    The watchdog's budget is 5 s, and /v1/health probes SQLite. Liveness must
    not inherit that dependency, or a slow read still looks like "down".
    """
    from app.api import health as live_module

    class Bomb:
        def __getattr__(self, name):
            raise AssertionError(f"/v1/live touched the database: .{name}")

        def __bool__(self):
            raise AssertionError("/v1/live touched the database")

    def exploding_fetch(*args, **kwargs):
        raise AssertionError("/v1/live touched the database")

    monkeypatch.setattr(live_module, "fetch_one", exploding_fetch)
    client.app.state.db = Bomb()

    res = client.get("/v1/live")

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["version"]
    assert body["uptime_sec"] >= 0


def test_shallow_health_keeps_db_only_shape(client):
    res = client.get("/v1/health")

    assert res.status_code == 200
    body = res.json()
    assert set(body) == {"status", "version", "db", "uptime_sec"}
    assert body["status"] == "ok"
    assert body["db"] == "ok"
    assert body["version"]
    assert body["uptime_sec"] >= 0


def test_deep_health_connected_and_fresh(client, fake_bridge):
    fake_bridge(connected=True, last_telemetry_at=time.time() - 2.1)

    res = client.get("/v1/health?deep=1")

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["deep"] is True
    assert body["db"] == "ok"
    assert body["checks"]["hardware"]["connected"] is True
    age = body["checks"]["hardware"]["last_telemetry_age_s"]
    assert age is not None
    assert 2.0 <= age < 3.0
    assert body["checks"]["telegram"] == "disabled"
    assert body["checks"]["scheduler"] == "disabled"


def test_deep_health_disconnected_returns_503(client, fake_bridge):
    fake_bridge(connected=False, last_telemetry_at=None)

    res = client.get("/v1/health?deep=1")

    assert res.status_code == 503
    body = res.json()
    assert body["status"] == "degraded"
    assert body["deep"] is True
    assert body["checks"]["hardware"] == {
        "connected": False,
        "last_telemetry_age_s": None,
    }


def test_deep_health_stale_telemetry_returns_503(client, fake_bridge):
    fake_bridge(connected=True, last_telemetry_at=time.time() - 300)

    res = client.get("/v1/health?deep=1")

    assert res.status_code == 503
    body = res.json()
    assert body["status"] == "degraded"
    assert body["checks"]["hardware"]["connected"] is True
    assert body["checks"]["hardware"]["last_telemetry_age_s"] > 180


def test_deep_health_reports_running_scheduler(client, fake_bridge):
    fake_bridge(connected=True, last_telemetry_at=time.time())
    client.app.state.job_runner = object()

    body = client.get("/v1/health?deep=1").json()

    assert body["checks"]["scheduler"] == "running"
