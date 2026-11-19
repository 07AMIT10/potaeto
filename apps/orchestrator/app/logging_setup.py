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


def configure_logging() -> None:
    """Make ``app.*`` INFO logs visible and scrub uvicorn access logs.

    Uvicorn configures only its own loggers; left alone, the application tree
    falls back to the last-resort handler, which drops everything below WARNING
    — the reason ``context turn …`` never reached journald. The voice worker
    needs the same setting so ``voice auth=…`` decisions are observable.

    The access-log filter is installed here because both the core
    (``create_app``) and the voice worker call this function at startup.
    """
    install_access_log_redaction()
    logging.getLogger("app").setLevel(logging.INFO)
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
    if root.getEffectiveLevel() > logging.INFO:
        root.setLevel(logging.INFO)
