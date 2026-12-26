"""MCP protocol tests: tool catalog, stdio subprocess and guarded Streamable HTTP."""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
from pathlib import Path

import httpx2
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp_fixtures import env_for, seed_workspace
from starlette.testclient import TestClient

from app.modules.mcp.config import load_settings
from app.modules.mcp.http import create_http_app
from app.modules.mcp.server import build_server

APP_ROOT = Path(__file__).resolve().parents[1]


def _settings(paths, **extra):
    return load_settings(
        env_for(paths, **extra), transport="http" if "POTAETO_MCP_TOKEN" in extra else "stdio"
    )


def test_build_server_registers_tools_instructions_and_resources(tmp_path):
    settings = _settings(seed_workspace(tmp_path), POTAETO_MCP_TOKEN="test-token")
    server = build_server(settings)
    assert server.name == "potaeto"
    assert server.instructions
    assert "recall" in server.instructions
    tools = asyncio.run(server.list_tools())
    by_name = {t.name: t for t in tools}
    assert set(by_name) == {
        "search",
        "recall",
        "get",
        "list",
        "timeline",
        "overview",
        "query",
    }
    for tool in tools:
        assert tool.description
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
    assert "query" in by_name["query"].description.lower()
    assert "read-only" in by_name["query"].description.lower()
    assert by_name["search"].input_schema["required"] == ["query"]
    assert by_name["recall"].input_schema["properties"]["max_chars"]["default"] == 12000
    resources = asyncio.run(server.list_resources())
    uris = {str(r.uri) for r in resources}
    assert "potaeto://overview" in uris
    assert "potaeto://sources" in uris


def test_stdio_server_handshake_tools_resources_and_errors(tmp_path):
    paths = seed_workspace(tmp_path)
    env = env_for(paths)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.modules.mcp.stdio"],
        env=env,
        cwd=str(APP_ROOT),
    )

    async def run():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                assert init.server_info.name == "potaeto"
                assert init.instructions and "recall" in init.instructions
                tools = await session.list_tools()
                assert {t.name for t in tools.tools} == {
                    "search",
                    "recall",
                    "get",
                    "list",
                    "timeline",
                    "overview",
                    "query",
                }

                recalled = await session.call_tool("recall", {"query": "Atlas module"})
                assert recalled.is_error is False
                payload = json.loads(recalled.content[0].text)
                assert payload["count"] >= 4
                assert any(i["source"] == "journal" for i in payload["items"])

                fetched = await session.call_tool("get", {"id": "j_alpha"})
                assert fetched.is_error is False
                record = json.loads(fetched.content[0].text)
                assert record["kind"] == "journal"
                assert record["record"]["id"] == "j_alpha"

                listed = await session.call_tool(
                    "list", {"source": "movement", "limit": 5}
                )
                assert listed.is_error is False
                assert json.loads(listed.content[0].text)["items"][0]["id"] == "act_walk1"

                overview = await session.call_tool("overview", {})
                assert overview.is_error is False
                assert json.loads(overview.content[0].text)["server"]["name"] == "potaeto"

                queried = await session.call_tool(
                    "query",
                    {"database": "potaeto", "sql": "SELECT id FROM notes WHERE id = 'note_atlas'"},
                )
                assert queried.is_error is False
                assert json.loads(queried.content[0].text)["rows"] == [{"id": "note_atlas"}]

                bad = await session.call_tool("get", {"id": "missing-id"})
                assert bad.is_error is True
                blocked = await session.call_tool(
                    "query", {"database": "potaeto", "sql": "SELECT * FROM settings"}
                )
                assert blocked.is_error is True

                scalar_search = await session.call_tool(
                    "search", {"query": "Atlas module", "sources": "journal"}
                )
                assert scalar_search.is_error is False
                assert json.loads(scalar_search.content[0].text)["hits"][0]["id"] == "j_alpha"
                scalar_route = await session.call_tool(
                    "get", {"id": "act_walk1", "include": "route"}
                )
                assert scalar_route.is_error is False
                assert len(json.loads(scalar_route.content[0].text)["record"]["route"]) == 3

                resources = await session.list_resources()
                uris = {str(r.uri) for r in resources.resources}
                assert "potaeto://overview" in uris
                assert "potaeto://schema" in uris
                content = await session.read_resource("potaeto://overview")
                data = json.loads(content.contents[0].text)
                assert data["server"]["read_only"] is True
                schema_content = await session.read_resource("potaeto://schema")
                schema = json.loads(schema_content.contents[0].text)
                assert "journal_entries" in schema["databases"]["potaeto"]
                assert "devices" not in schema["databases"]["potaeto"]

    asyncio.run(run())


def test_http_app_requires_token_and_refuses_non_loopback(tmp_path):
    paths = seed_workspace(tmp_path)
    with pytest.raises(ValueError):
        create_http_app(_settings(paths, POTAETO_MCP_TOKEN=""))
    bad = load_settings(
        env_for(paths, POTAETO_MCP_HOST="0.0.0.0", POTAETO_MCP_TOKEN="tok"),
        transport="stdio",
    )
    with pytest.raises(ValueError):
        create_http_app(bad)


def test_http_healthz_auth_origin_and_body_limit(tmp_path):
    paths = seed_workspace(tmp_path)
    settings = load_settings(
        env_for(
            paths,
            POTAETO_MCP_TOKEN="test-token",
            POTAETO_MCP_ALLOWED_ORIGINS="http://allowed.example",
            POTAETO_MCP_MAX_REQUEST_BYTES="1024",
        ),
        transport="http",
    )
    app = create_http_app(settings)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["role"] == "local"
        assert body["db_ok"] is True
        assert "token" not in json.dumps(body).lower()
        assert "test-token" not in json.dumps(body)
        bad_origin = client.get("/healthz", headers={"Origin": "http://evil.example"})
        assert bad_origin.status_code == 403
        bad_host = client.get("/healthz", headers={"Host": "evil.example"})
        assert bad_host.status_code == 421

        assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401
        wrong = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Authorization": "Bearer wrong"},
        )
        assert wrong.status_code == 401
        assert wrong.headers.get("www-authenticate") == "Bearer"

        evil = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={
                "Authorization": "Bearer test-token",
                "Origin": "http://evil.example",
            },
        )
        assert evil.status_code == 403

        allowed_origin = client.post(
            "/mcp",
            content=b"x" * 5000,
            headers={
                "Authorization": "Bearer test-token",
                "Origin": "http://allowed.example",
                "Content-Type": "application/json",
            },
        )
        assert allowed_origin.status_code == 413

        too_big = client.post(
            "/mcp",
            content=b"{" + b" " * 5000 + b"}",
            headers={
                "Authorization": "Bearer test-token",
                "Content-Type": "application/json",
            },
        )
        assert too_big.status_code == 413


def test_streamable_http_mcp_client_end_to_end(tmp_path):
    paths = seed_workspace(tmp_path)
    settings = load_settings(
        env_for(paths, POTAETO_MCP_TOKEN="test-token"),
        transport="http",
    )
    app = create_http_app(settings)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    async def run():
        config = uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning", access_log=False
        )
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve())
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started
        try:
            headers = {"Authorization": "Bearer test-token"}
            async with httpx2.AsyncClient(headers=headers) as client:
                async with streamable_http_client(
                    f"http://127.0.0.1:{port}/mcp", http_client=client
                ) as (read, write):
                    async with ClientSession(read, write) as session:
                        init = await session.initialize()
                        assert init.server_info.name == "potaeto"
                        tools = await session.list_tools()
                        assert len(tools.tools) == 7
                        res = await session.call_tool("search", {"query": "Atlas module"})
                        assert res.is_error is False
                        data = json.loads(res.content[0].text)
                        assert data["count"] >= 4
                        overview = await session.call_tool("overview", {})
                        assert overview.is_error is False
            # Without the bearer token the endpoint rejects the request.
            async with httpx2.AsyncClient() as anon:
                response = await anon.post(
                    f"http://127.0.0.1:{port}/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                )
                assert response.status_code == 401
        finally:
            server.should_exit = True
            await task

    asyncio.run(run())


def test_http_check_cli_validates_database_and_settings(tmp_path):
    paths = seed_workspace(tmp_path)
    env = env_for(paths, POTAETO_MCP_HOST="127.0.0.1")
    env["PATH"] = "/usr/local/bin:/usr/bin:/bin"
    ok = subprocess.run(
        [sys.executable, "-m", "app.modules.mcp.http", "--check"],
        cwd=str(APP_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr
    body = json.loads(ok.stdout)
    assert body["ok"] is True
    assert body["databases"]["potaeto"] is True
    assert body["token_configured"] is False

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database")
    bad_env = dict(env)
    bad_env["POTAETO_DB_PATH"] = str(corrupt)
    bad = subprocess.run(
        [sys.executable, "-m", "app.modules.mcp.http", "--check"],
        cwd=str(APP_ROOT),
        env=bad_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 1
    assert json.loads(bad.stdout)["ok"] is False

    for key, value in (("POTAETO_MCP_PORT", "not-a-port"), ("POTAETO_MCP_ROLE", "../evil")):
        invalid_env = dict(env)
        invalid_env[key] = value
        invalid = subprocess.run(
            [sys.executable, "-m", "app.modules.mcp.http", "--check"],
            cwd=str(APP_ROOT),
            env=invalid_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert invalid.returncode == 2


def test_corrupt_database_tool_call_returns_clean_error(tmp_path):
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database")
    paths = {
        "db_path": corrupt,
        "telemetry_db_path": tmp_path / "missing_t.db",
        "host_db_path": tmp_path / "missing_h.db",
        "papers_db_path": tmp_path / "missing_p.db",
    }
    settings = load_settings(env_for(paths), transport="stdio")
    server = build_server(settings)

    async def call():
        return await server.call_tool("search", {"query": "anything"})

    result = asyncio.run(call())
    # Either a clean error result or an empty degraded result is acceptable;
    # no unexpected exception or traceback should escape.
    assert result is not None
    if getattr(result, "is_error", False):
        assert result.content
    else:
        assert "hits" in json.loads(result.content[0].text)
