"""HTTP authentication, CORS, cache headers, and input caps on voice routes."""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.connection import connect_db, run_migrations
from app.modules.voice.server import create_voice_app

TOKEN = "A" * 43


def _pair(conn, name="phone"):
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo

    if UserRepo(conn).get("u1") is None:
        UserRepo(conn).create("u1", user_id="u1")
    svc = PairingService(conn)
    return svc.exchange(svc.create_code("u1"), name).token


class _StubEngine:
    engine_name = "kokoro"
    sample_rate = 24000
    model_loaded = False


class _StubManager:
    sample_rate = 24000

    def __init__(self) -> None:
        self.engine = _StubEngine()

    def cache_path_for(self, text, *, voice, speed, steps):
        return Path(tempfile.gettempdir()) / "unused-voice-auth.wav"

    def synthesize_parallel_pcm(self, text, *, voice, speed, steps=None):
        return b"\x00\x00" * 8

    async def stream_text_chunks(self, text, **kwargs):
        first = text.split(".")[0].strip()
        yield f"{first}.", b"\x00\x00" * 8


def _stub_manager() -> _StubManager:
    return _StubManager()


@pytest.fixture()
def voice_db_path(tmp_path):
    return tmp_path / "voice.db"


@pytest.fixture()
def voice_db(voice_db_path):
    conn = connect_db(voice_db_path)
    run_migrations(conn)
    yield conn
    conn.close()


@pytest.fixture()
def voice_token(voice_db):
    return _pair(voice_db)


def _worker(voice_db_path, **overrides):
    settings = Settings(db_path=str(voice_db_path), voice_auth="enforce", **overrides)
    return TestClient(create_voice_app(settings))


def test_health_stays_public(voice_db_path):
    assert _worker(voice_db_path).get("/health").status_code == 200


def test_synthesize_anonymous_returns_401_before_engine_load(
    voice_db_path, tmp_path, monkeypatch
):
    import app.modules.voice.api as voice_module

    monkeypatch.setenv("POTAETO_AUDIO_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(
        voice_module,
        "get_parallel_tts_manager",
        lambda engine="kokoro": pytest.fail("engine must not load"),
    )
    r = _worker(voice_db_path).post("/v1/voice/synthesize", json={"text": "hello"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.json()["detail"] == "invalid or missing device token"
    assert "cache-control" not in r.headers
    assert list(tmp_path.glob("*.wav")) == []


def test_transcribe_anonymous_returns_401_not_400(voice_db_path, monkeypatch):
    import app.modules.voice.api as voice_module

    stt = MagicMock()
    monkeypatch.setattr(voice_module, "get_stt", stt)
    r = _worker(voice_db_path).post("/v1/voice/transcribe")
    assert r.status_code == 401  # not 400 (missing file) or 422
    stt.assert_not_called()


def test_malformed_authorization_does_not_fall_back_to_cookie(voice_db_path, voice_token):
    client = _worker(voice_db_path)
    client.cookies.set("potaeto_device", voice_token)
    r = client.post(
        "/v1/voice/synthesize",
        json={"text": "hello"},
        headers={"Authorization": "Basic abc"},
    )
    assert r.status_code == 401


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": ""},
        [("Authorization", "Bearer a"), ("Authorization", "Bearer b")],
    ],
)
def test_malformed_authorization_headers_are_rejected(voice_db_path, voice_token, headers):
    assert (
        _worker(voice_db_path)
        .post("/v1/voice/synthesize", json={"text": "hello"}, headers=headers)
        .status_code
        == 401
    )


def test_unknown_missing_and_revoked_tokens_share_one_body(voice_db_path, voice_db, voice_token):
    client = _worker(voice_db_path)
    body = client.post("/v1/voice/synthesize", json={"text": "x"}).json()
    unknown = client.post(
        "/v1/voice/synthesize",
        json={"text": "x"},
        headers={"Authorization": f"Bearer {'B' * 43}"},
    )
    voice_db.execute("UPDATE devices SET revoked_at = datetime('now')")
    voice_db.commit()
    revoked = client.post(
        "/v1/voice/synthesize",
        json={"text": "x"},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert unknown.status_code == revoked.status_code == 401
    assert unknown.json() == revoked.json() == body


def test_revoked_device_is_rejected_but_other_device_still_works(
    voice_db_path, voice_db, monkeypatch
):
    import app.modules.voice.api as voice_module
    from app.auth.tokens import hash_token

    monkeypatch.setattr(
        voice_module, "get_parallel_tts_manager", lambda engine="kokoro": _stub_manager()
    )
    a = _pair(voice_db, "phone-a")
    b = _pair(voice_db, "phone-b")
    voice_db.execute(
        "UPDATE devices SET revoked_at = datetime('now') WHERE token_hash = ?",
        (hash_token(a),),
    )
    voice_db.commit()
    client = _worker(voice_db_path)
    assert (
        client.post(
            "/v1/voice/synthesize",
            json={"text": "hi"},
            headers={"Authorization": f"Bearer {a}"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/voice/synthesize",
            json={"text": "hi"},
            headers={"Authorization": f"Bearer {b}"},
        ).status_code
        == 200
    )


def test_synthesize_with_bearer_returns_private_audio(voice_db_path, voice_token, monkeypatch):
    import app.modules.voice.api as voice_module

    monkeypatch.setattr(
        voice_module, "get_parallel_tts_manager", lambda engine="kokoro": _stub_manager()
    )
    r = _worker(voice_db_path).post(
        "/v1/voice/synthesize",
        json={"text": "hello"},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert r.status_code == 200
    assert r.headers["content-type"] == "audio/wav"
    assert r.headers["cache-control"] == "private, max-age=86400"


def test_synthesize_with_cookie_returns_200(voice_db_path, voice_token, monkeypatch):
    import app.modules.voice.api as voice_module

    monkeypatch.setattr(
        voice_module, "get_parallel_tts_manager", lambda engine="kokoro": _stub_manager()
    )
    client = _worker(voice_db_path)
    client.cookies.set("potaeto_device", voice_token)
    assert client.post("/v1/voice/synthesize", json={"text": "hello"}).status_code == 200


def test_transcribe_with_bearer_returns_text(voice_db_path, voice_token, monkeypatch):
    import app.modules.voice.api as voice_module

    stt = MagicMock()
    stt.transcribe.return_value = "hello from audio"
    monkeypatch.setattr(voice_module, "get_stt", lambda: stt)
    r = _worker(voice_db_path).post(
        "/v1/voice/transcribe",
        files={"file": ("a.wav", b"RIFF0000", "audio/wav")},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert r.status_code == 200
    assert r.json() == {"text": "hello from audio"}
    assert r.headers["cache-control"] == "no-store"


def test_oversized_transcribe_upload_is_413_before_stt(
    voice_db_path, voice_token, monkeypatch
):
    import app.modules.voice.api as voice_module

    stt = MagicMock()
    monkeypatch.setattr(voice_module, "get_stt", lambda: stt)
    client = _worker(voice_db_path, voice_max_upload_bytes=16)
    r = client.post(
        "/v1/voice/transcribe",
        files={"file": ("a.wav", b"x" * 32, "audio/wav")},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert r.status_code == 413
    stt.assert_not_called()


def test_oversized_synth_text_is_422_before_engine(voice_db_path, voice_token, monkeypatch):
    import app.modules.voice.api as voice_module

    monkeypatch.setattr(
        voice_module,
        "get_parallel_tts_manager",
        lambda engine="kokoro": pytest.fail("engine must not load"),
    )
    r = _worker(voice_db_path).post(
        "/v1/voice/synthesize",
        json={"text": "a" * 4001},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert r.status_code == 422


def test_stream_tts_post_requires_device(voice_db_path):
    assert (
        _worker(voice_db_path)
        .post("/v1/voice/stream/tts", json={"text": "hello"})
        .status_code
        == 401
    )


def test_stream_tts_auth_is_checked_once(voice_db_path, voice_token, monkeypatch):
    import app.modules.voice.api as voice_module

    monkeypatch.setattr(
        voice_module,
        "get_parallel_tts_manager",
        lambda engine="kokoro": _stub_manager(),
    )

    calls: list[int] = []

    class _CountingLookup:
        def __init__(self, inner):
            self.inner = inner

        def resolve(self, token):
            calls.append(1)
            return self.inner.resolve(token)

    app = create_voice_app(Settings(db_path=str(voice_db_path), voice_auth="enforce"))
    app.state.voice_device_lookup = _CountingLookup(app.state.voice_device_lookup)
    r = TestClient(app).post(
        "/v1/voice/stream/tts",
        json={"text": "One. Two. Three."},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert r.status_code == 200
    assert r.headers["cache-control"] == "private"
    assert len(calls) == 1


def test_core_mounted_voice_router_requires_device(tmp_path):
    from app.main import create_app

    app = create_app(
        Settings(
            db_path=str(tmp_path / "core.db"),
            cookie_secure=False,
            voice_auth="enforce",
        )
    )
    client = TestClient(app)
    assert client.post("/v1/voice/synthesize", json={"text": "hi"}).status_code == 401


def test_cors_preflight_is_unauthenticated(voice_db_path):
    r = _worker(voice_db_path).options(
        "/v1/voice/synthesize",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert r.headers["access-control-allow-credentials"] == "true"
    assert "authorization" in r.headers["access-control-allow-headers"].lower()


def test_disallowed_origin_gets_no_cors_headers(voice_db_path):
    r = _worker(voice_db_path).post(
        "/v1/voice/synthesize",
        json={"text": "x"},
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 401
    assert "access-control-allow-origin" not in r.headers


def test_tauri_origin_is_allowed(voice_db_path):
    r = _worker(voice_db_path).options(
        "/v1/voice/synthesize",
        headers={
            "Origin": "tauri://localhost",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "tauri://localhost"


def test_bearer_denial_log_does_not_contain_the_token(voice_db_path, voice_db, caplog):
    import logging

    caplog.set_level(logging.INFO, logger="app.auth.voice")
    token = "Z" * 43
    r = _worker(voice_db_path).post(
        "/v1/voice/synthesize",
        json={"text": "x"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 401
    assert "auth=invalid" in caplog.text
    assert token not in caplog.text


def test_warn_mode_allows_anonymous_and_logs_missing(voice_db_path, caplog):
    import logging

    caplog.set_level(logging.INFO, logger="app.auth.voice")
    client = TestClient(
        create_voice_app(Settings(db_path=str(voice_db_path), voice_auth="warn"))
    )
    r = client.post("/v1/voice/transcribe")
    assert r.status_code == 400  # handler reached; auth did not block
    assert "auth=missing" in caplog.text
    assert "mode=warn" in caplog.text


def test_warn_mode_logs_ok_without_the_token(voice_db_path, voice_token, caplog, monkeypatch):
    import logging

    import app.modules.voice.api as voice_module

    caplog.set_level(logging.INFO, logger="app.auth.voice")
    monkeypatch.setattr(
        voice_module,
        "get_parallel_tts_manager",
        lambda engine="kokoro": _stub_manager(),
    )
    client = TestClient(
        create_voice_app(Settings(db_path=str(voice_db_path), voice_auth="warn"))
    )
    r = client.post(
        "/v1/voice/synthesize",
        json={"text": "hello"},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert r.status_code == 200
    assert "auth=ok" in caplog.text
    assert voice_token not in caplog.text


def test_missing_database_fails_closed_with_503(tmp_path):
    client = TestClient(
        create_voice_app(Settings(db_path=str(tmp_path / "missing.db"), voice_auth="enforce"))
    )
    r = client.post(
        "/v1/voice/synthesize",
        json={"text": "x"},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert r.status_code == 503
    assert r.headers["retry-after"] == "5"
    assert "cache-control" not in r.headers
