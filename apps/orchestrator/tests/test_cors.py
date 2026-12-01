"""CORS contract for the WebView voice client.

The phone shell reads per-response TTS/audio metadata from custom headers. A
browser only exposes headers listed in ``Access-Control-Expose-Headers``, so a
missing allow-list is invisible in logs but breaks the client.
"""

from __future__ import annotations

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


def test_dev_origin_response_exposes_voice_headers(client):
    r = client.get("/v1/health", headers={"Origin": DEV_ORIGIN})

    assert r.status_code == 200
    exposed = {
        name.strip().lower()
        for name in r.headers.get("access-control-expose-headers", "").split(",")
        if name.strip()
    }
    # The two headers the phone actually reads (engine label and stream rate).
    assert "x-tts-engine" in exposed
    assert "x-audio-rate" in exposed
    # And every custom header the voice routes set.
    assert {name.lower() for name in VOICE_HEADERS} <= exposed


def test_dev_origin_response_exposes_telemetry_source(client):
    r = client.get("/v1/health", headers={"Origin": DEV_ORIGIN})

    assert r.status_code == 200
    exposed = {
        name.strip().lower()
        for name in r.headers.get("access-control-expose-headers", "").split(",")
        if name.strip()
    }
    # Hardware history reads say whether the rollups or the legacy table
    # answered; the cross-origin client must be able to read that header.
    assert "x-telemetry-source" in exposed


def test_request_without_origin_succeeds_without_cors_headers(client):
    r = client.get("/v1/health")

    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert "access-control-allow-origin" not in r.headers
    assert "access-control-expose-headers" not in r.headers


def test_credentials_never_pair_with_wildcard_origin(client):
    r = client.get("/v1/health", headers={"Origin": DEV_ORIGIN})

    assert r.status_code == 200
    assert r.headers.get("access-control-allow-credentials") == "true"
    # TestClient resolves the allow-origin regex, so the wildcard must not leak
    # through when credentials are enabled (browsers reject that combination).
    assert r.headers.get("access-control-allow-origin") != "*"
