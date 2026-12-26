"""Loopback Streamable HTTP entrypoint: ``python -m app.modules.mcp.http``.

Security is layered: the host must be loopback, every request except
``GET /healthz`` requires a matching bearer token (constant-time compare),
any browser ``Origin`` not explicitly allowlisted is rejected, and the SDK
enforces Host/Origin DNS-rebinding checks plus the request-body cap.
"""

from __future__ import annotations

import hmac
import json
import logging
import sqlite3
import sys
from typing import Any

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from app.modules.mcp.config import McpSettings, ensure_loopback, load_settings
from app.modules.mcp.db import DatabaseAdapter
from app.modules.mcp.server import build_server

logger = logging.getLogger(__name__)


class SecurityMiddleware:
    """ASGI wrapper enforcing bearer auth and strict Origin validation."""

    def __init__(self, app: Any, settings: McpSettings) -> None:
        self.app = app
        self.settings = settings
        self._allowed_origins = {o.lower() for o in settings.allowed_origins}

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        headers = Headers(scope=scope)

        host_values = headers.getlist("host")
        if len(host_values) != 1 or not _host_allowed(
            host_values[0], self.settings.host
        ):
            await _json_error(421, "invalid host")(scope, receive, send)
            return

        origin_values = headers.getlist("origin")
        if len(origin_values) > 1:
            await _json_error(403, "origin not allowed")(scope, receive, send)
            return
        origin = origin_values[0] if origin_values else None
        if origin is not None:
            normalized = origin.strip().rstrip("/").lower()
            if not normalized or normalized not in self._allowed_origins:
                await _json_error(403, "origin not allowed")(scope, receive, send)
                return

        if path == "/healthz":
            await self.app(scope, receive, send)
            return

        auth_header = headers.get("authorization", "")
        scheme, _, token = auth_header.partition(" ")
        token = token.strip()
        expected = self.settings.token
        if (
            scheme.lower() != "bearer"
            or not token
            or not expected
            or not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))
        ):
            await _json_error(
                401, "unauthorized", extra_headers={"WWW-Authenticate": "Bearer"}
            )(scope, receive, send)
            return

        await self.app(scope, receive, send)


def _json_error(status_code: int, detail: str, extra_headers: dict[str, str] | None = None):
    headers = dict(extra_headers or {})

    def responder(scope: Any, receive: Any, send: Any) -> Any:
        return JSONResponse(
            {"error": detail}, status_code=status_code, headers=headers
        )(scope, receive, send)

    return responder


def _host_allowed(value: str, bound_host: str) -> bool:
    host = str(value or "").strip().lower()
    if not host:
        return False
    ensure_loopback(bound_host)
    allowed = {
        "127.0.0.1",
        "localhost",
        "::1",
        "[::1]",
        str(bound_host).lower(),
    }
    if host in allowed:
        return True
    base, colon, port = host.rpartition(":")
    return bool(
        colon
        and port.isascii()
        and port.isdigit()
        and (base in allowed or base == f"[{bound_host.lower()}]")
    )


def _allowed_hosts(host: str) -> list[str]:
    normalized = ensure_loopback(host)
    hosts = {
        "127.0.0.1",
        "127.0.0.1:*",
        "localhost",
        "localhost:*",
        "::1",
        "[::1]",
        "[::1]:*",
        normalized,
        f"{normalized}:*",
    }
    return sorted(hosts)


def create_http_app(settings: McpSettings, adapter: DatabaseAdapter | None = None) -> Any:
    """Create the guarded Starlette/Streamable HTTP ASGI application."""
    host = ensure_loopback(settings.host)
    if not settings.token:
        raise ValueError("POTAETO_MCP_TOKEN is required for the HTTP transport")
    server = build_server(settings, adapter)
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_allowed_hosts(host),
        allowed_origins=list(settings.allowed_origins),
        validate_host=True,
        validate_origin=True,
    )
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        max_request_body_size=settings.max_request_bytes,
        transport_security=transport_security,
        host=host,
    )
    return SecurityMiddleware(app, settings)


def _check_database(adapter: DatabaseAdapter, name: str) -> bool:
    if not adapter.available(name):
        return False
    try:
        with adapter.open(name) as conn:
            conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        return True
    except (OSError, sqlite3.Error, Exception):  # noqa: BLE001 - fail closed on any read error
        return False


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.WARNING,
        format="potaeto-mcp %(levelname)s %(name)s: %(message)s",
    )
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        settings = load_settings(transport="http")
    except ValueError as exc:
        print(f"potaeto-mcp http config error: {exc}", file=sys.stderr)
        return 2
    adapter = DatabaseAdapter(settings)
    if "--check" in args:
        databases = {
            name: _check_database(adapter, name)
            for name in ("potaeto", "telemetry", "host", "papers")
        }
        status = {
            "ok": bool(databases["potaeto"]),
            "role": settings.role,
            "host": settings.host,
            "port": settings.port,
            "token_configured": bool(settings.token),
            "databases": databases,
        }
        print(json.dumps(status))
        return 0 if status["ok"] else 1
    if not settings.token:
        print(
            "potaeto-mcp http config error: POTAETO_MCP_TOKEN is required",
            file=sys.stderr,
        )
        return 2
    try:
        app = create_http_app(settings, adapter)
    except Exception as exc:  # noqa: BLE001 - startup error to stderr
        print(f"potaeto-mcp http failed to start: {exc}", file=sys.stderr)
        return 2
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level="warning",
        access_log=False,
        proxy_headers=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
