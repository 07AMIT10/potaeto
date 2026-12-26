"""CORS contract for the standalone voice worker.

Caddy routes ``/v1/voice/*`` straight to the voice worker, bypassing core. The
phone WebView reads per-response TTS/audio metadata from custom headers, and a
browser only exposes headers listed in ``Access-Control-Expose-Headers``. The
worker therefore needs its own allow-list; the core middleware never sees these
requests.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.modules.voice.server import app

DEV_ORIGIN = "http://localhost:3000"

VOICE_HEADERS = (
    "X-TTS-Engine",
    "X-TTS-Cache",
    "X-TTS-Words",
    "X-TTS-Model-Loaded",
    "X-TTS-Wire",
    "X-Audio-Rate",
    "X-Audio-Channels",
    "X-Audio-Format",
)


def _client() -> TestClient:
    # Deliberately not a context manager: entering would run the lifespan and
    # load the TTS engine, which the CORS contract does not depend on.
    return TestClient(app)


def test_dev_origin_response_exposes_voice_headers():
    r = _client().get("/health", headers={"Origin": DEV_ORIGIN})

    assert r.status_code == 200
    exposed = {
        name.strip().lower()
        for name in r.headers.get("access-control-expose-headers", "").split(",")
        if name.strip()
    }
    assert {name.lower() for name in VOICE_HEADERS} <= exposed
    assert r.headers.get("access-control-allow-origin") == DEV_ORIGIN
    assert r.headers.get("access-control-allow-credentials") == "true"


def test_request_without_origin_succeeds_without_cors_headers():
    r = _client().get("/health")

    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert not [name for name in r.headers if name.lower().startswith("access-control-")]
