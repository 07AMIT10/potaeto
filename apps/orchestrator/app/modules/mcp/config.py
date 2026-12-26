"""MCP server settings loaded from the environment.

Defaults mirror the core layout: the primary database lives at
``POTAETO_DB_PATH`` (default ``data/potaeto.db``) and its sibling stores
(``telemetry.db``, ``host.db``, ``papers/papers.db``) are derived from its
directory unless explicitly overridden. The HTTP transport is fail-closed:
it only accepts loopback bind addresses and requires a bearer token.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_DB_PATH = "data/potaeto.db"
DEFAULT_HTTP_PORT = 8020
DEFAULT_MAX_ROWS = 200
DEFAULT_MAX_REQUEST_BYTES = 256 * 1024
DEFAULT_QUERY_TIMEOUT_S = 2.0

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class McpSettings:
    """Resolved runtime settings for the MCP server."""

    db_path: Path
    telemetry_db_path: Path
    host_db_path: Path
    papers_db_path: Path
    role: str = "local"
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = DEFAULT_HTTP_PORT
    token: str = ""
    allowed_origins: tuple[str, ...] = ()
    query_timeout_s: float = DEFAULT_QUERY_TIMEOUT_S
    max_rows: int = DEFAULT_MAX_ROWS
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES
    user_tz: str = "UTC"
    version: str = "0.1.0"


def ensure_loopback(host: str) -> str:
    """Return a normalized loopback host or raise ``ValueError``."""
    cleaned = str(host or "").strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    normalized = cleaned.lower()
    if normalized not in _LOOPBACK_HOSTS:
        raise ValueError(
            "POTAETO_MCP_HOST must be a loopback address (127.0.0.1, ::1, localhost)"
        )
    return normalized


def load_settings(
    environ: Mapping[str, str] | None = None,
    *,
    transport: str = "stdio",
) -> McpSettings:
    """Build settings from environment variables (process env by default)."""
    env = os.environ if environ is None else environ

    db_path = Path(_env(env, "POTAETO_DB_PATH", DEFAULT_DB_PATH)).expanduser()
    db_dir = db_path.parent
    telemetry_db_path = Path(
        _env(env, "POTAETO_TELEMETRY_DB_PATH", str(db_dir / "telemetry.db"))
    ).expanduser()
    host_db_path = Path(
        _env(env, "POTAETO_HOST_DB_PATH", str(db_dir / "host.db"))
    ).expanduser()
    papers_db_path = Path(
        _env(env, "POTAETO_PAPERS_DB_PATH", str(db_dir / "papers" / "papers.db"))
    ).expanduser()

    role = _safe_role(env.get("POTAETO_MCP_ROLE", "local"))
    if env.get("POTAETO_MCP_ROLE") and role != str(env.get("POTAETO_MCP_ROLE")).strip().lower():
        raise ValueError("POTAETO_MCP_ROLE contains invalid characters")
    host = (env.get("POTAETO_MCP_HOST") or "127.0.0.1").strip()
    if transport == "http":
        host = ensure_loopback(host)
    port = _env_int(env, "POTAETO_MCP_PORT", DEFAULT_HTTP_PORT, 1, 65_535)
    token = (env.get("POTAETO_MCP_TOKEN") or "").strip()
    origins = tuple(
        item.strip().rstrip("/")
        for item in (env.get("POTAETO_MCP_ALLOWED_ORIGINS") or "").split(",")
        if item.strip()
    )
    query_timeout_s = _env_float(
        env, "POTAETO_MCP_QUERY_TIMEOUT_S", DEFAULT_QUERY_TIMEOUT_S, 0.05, 60.0
    )
    max_rows = _env_int(env, "POTAETO_MCP_MAX_ROWS", DEFAULT_MAX_ROWS, 1, 1000)
    max_request_bytes = _env_int(
        env,
        "POTAETO_MCP_MAX_REQUEST_BYTES",
        DEFAULT_MAX_REQUEST_BYTES,
        1024,
        16 * 1024 * 1024,
    )
    user_tz = _valid_timezone(env.get("POTAETO_USER_TZ")) or _system_timezone()
    version = (env.get("POTAETO_MCP_VERSION") or "0.1.0").strip()

    return McpSettings(
        db_path=db_path,
        telemetry_db_path=telemetry_db_path,
        host_db_path=host_db_path,
        papers_db_path=papers_db_path,
        role=role,
        transport=transport,
        host=host,
        port=port,
        token=token,
        allowed_origins=origins,
        query_timeout_s=query_timeout_s,
        max_rows=max_rows,
        max_request_bytes=max_request_bytes,
        user_tz=user_tz,
        version=version,
    )


def _env(env: Mapping[str, str], key: str, default: str) -> str:
    value = (env.get(key) or "").strip()
    return value or default


def _safe_role(value: str) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return "local"
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in "-_")
    if cleaned != raw or len(cleaned) > 32:
        return ""
    return cleaned


def _env_int(env: Mapping[str, str], key: str, default: int, lo: int, hi: int) -> int:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{key} must be an integer") from exc
    if value < lo or value > hi:
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return value


def _env_float(
    env: Mapping[str, str], key: str, default: float, lo: float, hi: float
) -> float:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{key} must be a number") from exc
    if math.isnan(value) or value in (float("inf"), float("-inf")):
        raise ValueError(f"{key} must be finite")
    if value < lo or value > hi:
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return value


def _valid_timezone(name: str | None) -> str | None:
    candidate = str(name or "").strip()
    if not candidate:
        return None
    try:
        ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return candidate


def _system_timezone() -> str:
    """Best-effort IANA zone for the host, falling back to UTC."""
    candidates = [os.environ.get("TZ")]
    try:
        candidates.append(Path("/etc/timezone").read_text().strip())
    except OSError:
        pass
    try:
        target = Path("/etc/localtime").resolve()
        parts = target.parts
        if "zoneinfo" in parts:
            index = parts.index("zoneinfo")
            candidates.append("/".join(parts[index + 1 :]))
    except (OSError, ValueError):
        pass
    for candidate in candidates:
        validated = _valid_timezone(candidate)
        if validated:
            return validated
    return "UTC"
