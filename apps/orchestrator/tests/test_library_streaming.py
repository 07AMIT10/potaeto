"""Tests for local and remote Range streaming."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.modules.library.streaming import (
    local_media_response,
    media_type_for,
    remote_media_response,
)


def test_media_type_map():
    assert media_type_for("a.mp3") == "audio/mpeg"
    assert media_type_for("a.m4b") == "audio/mp4"
    assert media_type_for("a.opus") == "audio/ogg"
    assert media_type_for("a.unknown") == "application/octet-stream"


def _local_client(path):
    app = FastAPI()

    @app.api_route("/m", methods=["GET", "HEAD"])
    def _media():
        return local_media_response(path, "audio/mpeg")

    return TestClient(app)


def test_local_range_returns_206(tmp_path):
    path = tmp_path / "a.mp3"
    path.write_bytes(bytes(range(256)) * 8)
    client = _local_client(path)
    response = client.get("/m", headers={"Range": "bytes=0-1023"})
    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 0-1023/2048"
    assert len(response.content) == 1024


def test_local_suffix_range(tmp_path):
    path = tmp_path / "a.mp3"
    path.write_bytes(bytes(range(256)) * 8)
    response = _local_client(path).get("/m", headers={"Range": "bytes=-256"})
    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 1792-2047/2048"
    assert len(response.content) == 256


def test_local_unsatisfiable_range(tmp_path):
    path = tmp_path / "a.mp3"
    path.write_bytes(b"x" * 2048)
    response = _local_client(path).get("/m", headers={"Range": "bytes=999999-"})
    assert response.status_code == 416


def test_local_head_has_length(tmp_path):
    path = tmp_path / "a.mp3"
    path.write_bytes(b"x" * 2048)
    response = _local_client(path).head("/m")
    assert response.status_code == 200
    assert response.headers["content-length"] == "2048"


def _request(range_header: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/r",
            "headers": [(b"range", range_header.encode())],
            "query_string": b"",
        }
    )


async def test_remote_forwards_range_and_strips_cookies():
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["range"] == "bytes=0-1023"
        return httpx.Response(
            206,
            headers={
                "Content-Type": "audio/mpeg",
                "Content-Length": "1024",
                "Content-Range": "bytes 0-1023/2048",
                "Accept-Ranges": "bytes",
                "Set-Cookie": "session=secret",
            },
            content=b"x" * 1024,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        response = await remote_media_response(
            "https://example.org/a.mp3", _request("bytes=0-1023"), http
        )
        assert response.status_code == 206
        assert response.headers["content-range"] == "bytes 0-1023/2048"
        assert "set-cookie" not in response.headers
        body = b"".join([chunk async for chunk in response.body_iterator])
        assert len(body) == 1024


async def test_remote_404_becomes_410():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b"gone")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(HTTPException) as exc:
            await remote_media_response(
                "https://example.org/a.mp3", _request("bytes=0-1"), http
            )
        assert exc.value.status_code == 410
