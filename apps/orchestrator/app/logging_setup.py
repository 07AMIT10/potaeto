"""Application logging configuration shared by core and the voice worker."""

from __future__ import annotations

import logging
import re
import sys
from typing import Any

#: Replacement text for a secret value. Deliberately fixed (no partial value)
#: so a redacted line cannot be used to recover the credential.
REDACTED = "<redacted>"

#: Query keys whose values must never reach a log sink. Matching is
#: case-insensitive and only applies to query-string positions (the ``?`` or
#: ``&`` prefix), so unrelated text such as ``monkey=1`` is left alone.
SENSITIVE_QUERY_KEYS = (
    "access_token",
    "api_key",
    "password",
    "secret",
    "token",
    "key",
    "code",
)

_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:" + "|".join(SENSITIVE_QUERY_KEYS) + r")=)[^&#\s\"']*"
)

# Access logs should not contain headers, but a stray Authorization value in a
# hand-written record must not survive either.
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s,;\"']+"
)

#: High-frequency local probe endpoints. Their routine access lines would
#: otherwise dominate the journal (watchdog polls /v1/live every few seconds
#: and /v1/health?deep=1 every heartbeat, even when deep health is 503 because
#: optional hardware is absent). Unexpected statuses stay visible.
QUIET_ACCESS_PROBE_PATHS = frozenset(
    {"/v1/live", "/v1/health", "/v1/library/player/commands"}
)
QUIET_ACCESS_PROBE_STATUSES = frozenset({200, 503})

_ACCESS_REQUEST_RE = re.compile(r'"(GET|HEAD)\s+([^"\s]+)\s+HTTP/[^"]+"\s+(\d{3})\b')


def redact_text(value: str) -> str:
    """Return ``value`` with sensitive query values and auth headers masked."""
    value = _QUERY_SECRET_RE.sub(rf"\1{REDACTED}", value)
    return _AUTH_HEADER_RE.sub(rf"\1{REDACTED}", value)


def _redact_args(args: Any) -> Any:
    """Redact string members of a ``LogRecord.args`` value, preserving shape."""
    if isinstance(args, str):
        return redact_text(args)
    if isinstance(args, tuple):
        return tuple(
            redact_text(item) if isinstance(item, str) else item for item in args
        )
    if isinstance(args, list):
        return [
            redact_text(item) if isinstance(item, str) else item for item in args
        ]
    if isinstance(args, dict):
        return {
            key: redact_text(item) if isinstance(item, str) else item
            for key, item in args.items()
        }
    return args


class AccessLogRedactionFilter(logging.Filter):
    """Mask credentials in ``uvicorn.access`` records before they are emitted.

    Uvicorn's access logger records the full request target, query string
    included, as one of the ``%``-format arguments. The filter rewrites both
    ``record.msg`` and ``record.args`` in place so handlers format the already
    redacted line; everything else in the line is preserved.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        # Only access records are rewritten. Other loggers keep their exact
        # message even if this filter is ever attached more broadly.
        if record.name != "uvicorn.access":
            return True
        try:
            if isinstance(record.msg, str):
                record.msg = redact_text(record.msg)
            record.args = _redact_args(record.args)
        except Exception:  # noqa: BLE001 - logging must never break a request
            # A malformed record is better logged verbatim than dropped or
            # allowed to raise inside uvicorn's response path.
            return True
        return True


def install_access_log_redaction() -> None:
    """Attach the redaction filter to ``uvicorn.access`` exactly once."""
    access_logger = logging.getLogger("uvicorn.access")
    if any(
        isinstance(existing, AccessLogRedactionFilter)
        for existing in access_logger.filters
    ):
        return
    access_logger.addFilter(AccessLogRedactionFilter())


class HealthProbeAccessLogFilter(logging.Filter):
    """Drop routine uvicorn access lines for liveness/readiness probes.

    The endpoints still execute and their application errors still log; only
    the per-request access line is suppressed for expected probe responses
    (``200`` and the documented deep-health ``503`` when optional hardware is
    absent). Unexpected probe statuses such as ``500`` remain visible.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "uvicorn.access":
            return True
        try:
            method, path, status = _access_request(record)
            if method not in ("GET", "HEAD"):
                return True
            if path.split("?", 1)[0] not in QUIET_ACCESS_PROBE_PATHS:
                return True
            return status not in QUIET_ACCESS_PROBE_STATUSES
        except Exception:  # noqa: BLE001 - never drop a line because parsing failed
            return True


def _access_request(record: logging.LogRecord) -> tuple[str, str, int]:
    """Extract method, target, and status from a uvicorn access record."""
    args = record.args
    if isinstance(args, tuple) and len(args) >= 5:
        return str(args[1]).upper(), str(args[2]), int(args[4])
    if isinstance(args, dict):
        return (
            str(args.get("method", "")).upper(),
            str(args.get("path", "")),
            int(args.get("status", 0)),
        )
    message = record.getMessage()
    match = _ACCESS_REQUEST_RE.search(message)
    if not match:
        return "", "", 0
    return match.group(1).upper(), match.group(2), int(match.group(3))


def install_probe_access_log_filter() -> None:
    """Attach the quiet-probe access filter to ``uvicorn.access`` once."""
    access_logger = logging.getLogger("uvicorn.access")
    if any(
        isinstance(existing, HealthProbeAccessLogFilter)
        for existing in access_logger.filters
    ):
        return
    access_logger.addFilter(HealthProbeAccessLogFilter())


def configure_logging() -> None:
    """Make ``app.*`` INFO logs visible and scrub uvicorn access logs.

    Uvicorn configures only its own loggers; left alone, the application tree
    falls back to the last-resort handler, which drops everything below WARNING
    — the reason ``context turn …`` never reached journald. The voice worker
    needs the same setting so ``voice auth=…`` decisions are observable.

    The access-log filters are installed here because both the core
    (``create_app``) and the voice worker call this function at startup.
    """
    install_access_log_redaction()
    install_probe_access_log_filter()
    # Third-party HTTP clients log every request at INFO; application loggers
    # already surface provider failures with context. Keep those lines from
    # flooding the journal on periodic catalog refreshes.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx").propagate = True
    logging.getLogger("app").setLevel(logging.INFO)
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
    if root.getEffectiveLevel() > logging.INFO:
        root.setLevel(logging.INFO)
