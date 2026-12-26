"""The voice worker's read-only view of the shared device database."""

from __future__ import annotations

import os

import pytest

from app.auth.device_lookup import ReadOnlyDeviceLookup, VoiceAuthUnavailable
from app.config import Settings
from app.db.connection import connect_db, run_migrations
from app.modules.voice.server import create_voice_app


def _pair(conn, name: str) -> str:
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo

    if UserRepo(conn).get("u1") is None:
        UserRepo(conn).create("u1", user_id="u1")
    svc = PairingService(conn)
    return svc.exchange(svc.create_code("u1"), name).token


def _seed(path):
    conn = connect_db(path)
    run_migrations(conn)
    token = _pair(conn, "phone")
    conn.close()
    return token


def test_read_only_lookup_resolves_and_rejects_revocation(tmp_path):
    path = tmp_path / "voice.db"
    token = _seed(path)
    lookup = ReadOnlyDeviceLookup(path)
    assert lookup.resolve(token) is not None

    conn = connect_db(path)
    conn.execute("UPDATE devices SET revoked_at = datetime('now')")
    conn.commit()
    conn.close()
    assert lookup.resolve(token) is None


def test_read_only_lookup_raises_when_database_is_missing(tmp_path):
    with pytest.raises(VoiceAuthUnavailable):
        ReadOnlyDeviceLookup(tmp_path / "missing.db").resolve("A" * 43)


def test_read_only_lookup_raises_on_an_unreadable_database(tmp_path):
    path = tmp_path / "not-a-db.sqlite"
    path.write_bytes(b"not a sqlite database")
    with pytest.raises(VoiceAuthUnavailable):
        ReadOnlyDeviceLookup(path).resolve("A" * 43)


def test_read_only_lookup_handles_path_with_spaces_and_specials(tmp_path):
    path = tmp_path / "voice db #1 ?.db"
    token = _seed(path)
    assert ReadOnlyDeviceLookup(path).resolve(token) is not None


def test_replaced_database_is_reopened(tmp_path):
    live = tmp_path / "voice.db"
    old_token = _seed(live)
    # Build the lookup before the swap: a long-lived handle would keep serving
    # the old file, so this is what proves the per-request reopen.
    lookup = ReadOnlyDeviceLookup(live)
    assert lookup.resolve(old_token) is not None

    replacement = tmp_path / "replacement.db"
    new_token = _seed(replacement)

    os.replace(replacement, live)

    assert lookup.resolve(new_token) is not None
    assert lookup.resolve(old_token) is None


def test_create_voice_app_uses_a_read_only_lookup(tmp_path):
    app = create_voice_app(Settings(db_path=str(tmp_path / "voice.db"), voice_auth="enforce"))
    assert isinstance(app.state.voice_device_lookup, ReadOnlyDeviceLookup)
    assert app.state.settings.voice_auth == "enforce"


def test_create_voice_app_rejects_memory_database():
    with pytest.raises(ValueError, match="file-backed"):
        create_voice_app(Settings(db_path=":memory:"))
