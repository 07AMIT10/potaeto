"""Shared device-token resolution used by core and the voice worker."""

from __future__ import annotations

import statistics
import time

from app.auth.device_lookup import SharedConnectionLookup, resolve_device
from app.db.connection import connect_db, run_migrations


def _pair(conn, name: str = "phone") -> str:
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo

    UserRepo(conn).create("u1", user_id="u1")
    svc = PairingService(conn)
    return svc.exchange(svc.create_code("u1"), name).token


def test_resolve_device_returns_identity_for_active_token(db):
    token = _pair(db)
    identity = resolve_device(db, token)
    assert identity is not None
    assert identity.user_id == "u1"
    assert identity.device_id.startswith("d_")


def test_resolve_device_returns_none_for_unknown_token(db):
    _pair(db)
    assert resolve_device(db, "A" * 43) is None


def test_resolve_device_returns_none_for_revoked_device(db):
    token = _pair(db)
    db.execute("UPDATE devices SET revoked_at = datetime('now')")
    db.commit()
    assert resolve_device(db, token) is None


def test_shared_connection_lookup_matches_resolve_device(db):
    token = _pair(db)
    assert SharedConnectionLookup(db).resolve(token) == resolve_device(db, token)


def test_read_only_lookup_p99_stays_under_the_ci_budget(tmp_path):
    from app.auth.device_lookup import ReadOnlyDeviceLookup

    path = tmp_path / "latency.db"
    conn = connect_db(path)
    run_migrations(conn)
    token = _pair(conn)
    conn.close()

    lookup = ReadOnlyDeviceLookup(path)
    samples = []
    for _ in range(200):
        started = time.perf_counter()
        assert lookup.resolve(token) is not None
        samples.append((time.perf_counter() - started) * 1000.0)
    samples.sort()
    p99 = samples[int(len(samples) * 0.99) - 1]
    # Production budget is p50 < 0.5 ms / p99 < 2 ms. CI keeps a wide guard
    # against catastrophic regressions (file lock, full scan, reconnect storm).
    assert statistics.median(samples) < 5.0
    assert p99 < 50.0
