"""WebSocket authentication: subprotocol marker, deny before accept."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse

from app.config import Settings
from app.db.connection import connect_db, run_migrations
from app.modules.voice.server import create_voice_app


def _pair(conn, name="phone"):
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo

    if UserRepo(conn).get("u1") is None:
        UserRepo(conn).create("u1", user_id="u1")
    svc = PairingService(conn)
    return svc.exchange(svc.create_code("u1"), name).token


@pytest.fixture()
def ws_db_path(tmp_path):
    return tmp_path / "voice.db"


@pytest.fixture()
def ws_token(ws_db_path):
    conn = connect_db(ws_db_path)
    run_migrations(conn)
    token = _pair(conn)
    conn.close()
    return token


@pytest.fixture()
def ws_client(ws_db_path):
    return TestClient(
        create_voice_app(Settings(db_path=str(ws_db_path), voice_auth="enforce"))
    )


def _stt_manager():
    from app.modules.voice.streaming_stt import StreamingSttManager

    mock_stt = MagicMock()
    mock_stt.transcribe.return_value = "simulated live speech"
    manager = StreamingSttManager(fallback_stt_runner=mock_stt, chunk_interval_sec=0.1)
    manager._recognizer = None
    manager._initialized = True
    return manager


def test_ws_stt_anonymous_is_denied_without_creating_session(ws_client, monkeypatch):
    import app.modules.voice.api as voice_module

    manager = MagicMock()
    monkeypatch.setattr(voice_module, "get_streaming_stt_manager", lambda: manager)
    with pytest.raises(WebSocketDenialResponse) as exc, ws_client.websocket_connect(
        "/v1/voice/stream/stt"
    ):
        pass
    assert exc.value.status_code == 401
    manager.create_session.assert_not_called()


def test_ws_stt_accepts_subprotocol_token_and_streams(ws_client, ws_token, monkeypatch):
    import app.modules.voice.api as voice_module

    monkeypatch.setattr(voice_module, "get_streaming_stt_manager", _stt_manager)
    with ws_client.websocket_connect(
        "/v1/voice/stream/stt", subprotocols=["potaeto.v1", ws_token]
    ) as ws:
        assert ws.accepted_subprotocol == "potaeto.v1"
        ws.send_bytes(b"\x00\x00" * 4000)
        assert ws.receive_json()["type"] == "partial"
        ws.send_text(json.dumps({"type": "flush"}))
        assert ws.receive_json()["type"] == "final"


def test_ws_accepts_bearer_header(ws_client, ws_token, monkeypatch):
    import app.modules.voice.api as voice_module

    monkeypatch.setattr(voice_module, "get_streaming_stt_manager", _stt_manager)
    with ws_client.websocket_connect(
        "/v1/voice/stream/stt",
        headers={"Authorization": f"Bearer {ws_token}"},
        subprotocols=["potaeto.v1"],
    ) as ws:
        assert ws.accepted_subprotocol == "potaeto.v1"


def test_ws_accepts_device_cookie(ws_client, ws_token, monkeypatch):
    import app.modules.voice.api as voice_module

    monkeypatch.setattr(voice_module, "get_streaming_stt_manager", _stt_manager)
    ws_client.cookies.set("potaeto_device", ws_token)
    with ws_client.websocket_connect(
        "/v1/voice/stream/stt", subprotocols=["potaeto.v1"]
    ) as ws:
        assert ws.accepted_subprotocol == "potaeto.v1"


@pytest.mark.parametrize(
    "subprotocols",
    [
        ["potaeto.v1", "short"],
        ["potaeto.v1"],
        ["v2", "A" * 43],
    ],
)
def test_malformed_subprotocol_is_denied(ws_client, subprotocols):
    with pytest.raises(WebSocketDenialResponse) as exc, ws_client.websocket_connect(
        "/v1/voice/stream/stt", subprotocols=subprotocols
    ):
        pass
    assert exc.value.status_code == 401


def test_ws_tts_anonymous_is_denied_without_manager(ws_client, monkeypatch):
    import app.modules.voice.api as voice_module

    factory = MagicMock()
    monkeypatch.setattr(voice_module, "get_streaming_tts_manager", factory)
    with pytest.raises(WebSocketDenialResponse), ws_client.websocket_connect(
        "/v1/voice/stream/tts"
    ):
        pass
    factory.assert_not_called()


def test_ws_duplex_anonymous_never_constructs_session(ws_client, monkeypatch):
    import app.modules.voice.api as voice_module

    factory = MagicMock()
    monkeypatch.setattr(voice_module, "_duplex_session_factory", factory)
    try:
        with pytest.raises(WebSocketDenialResponse), ws_client.websocket_connect(
            "/v1/voice/duplex"
        ):
            pass
        factory.assert_not_called()
    finally:
        voice_module._duplex_session_factory = None


def test_ws_token_in_query_string_is_ignored(ws_client, ws_token):
    with pytest.raises(WebSocketDenialResponse), ws_client.websocket_connect(
        f"/v1/voice/stream/stt?token={ws_token}"
    ):
        pass


def test_warn_mode_accepts_anonymous_websocket(ws_db_path, monkeypatch):
    import app.modules.voice.api as voice_module

    monkeypatch.setattr(voice_module, "get_streaming_stt_manager", _stt_manager)
    client = TestClient(
        create_voice_app(Settings(db_path=str(ws_db_path), voice_auth="warn"))
    )
    with client.websocket_connect("/v1/voice/stream/stt") as ws:
        assert ws.accepted_subprotocol is None


def test_open_websocket_stays_authenticated_after_revocation(
    ws_client, ws_token, ws_db_path, monkeypatch
):
    """Revocation applies to new handshakes; an accepted socket runs to close."""
    import app.modules.voice.api as voice_module

    manager = _stt_manager()
    monkeypatch.setattr(voice_module, "get_streaming_stt_manager", lambda: manager)
    with ws_client.websocket_connect(
        "/v1/voice/stream/stt", subprotocols=["potaeto.v1", ws_token]
    ) as ws:
        conn = connect_db(ws_db_path)
        conn.execute("UPDATE devices SET revoked_at = datetime('now')")
        conn.commit()
        conn.close()

        ws.send_bytes(b"\x00\x00" * 4000)
        assert ws.receive_json()["type"] == "partial"
        ws.send_text(json.dumps({"type": "flush"}))
        assert ws.receive_json()["type"] == "final"
