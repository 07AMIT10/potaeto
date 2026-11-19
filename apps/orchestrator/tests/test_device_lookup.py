"""Shared device-token resolution used by core and the voice worker."""

from __future__ import annotations

from app.auth.device_lookup import SharedConnectionLookup, resolve_device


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
