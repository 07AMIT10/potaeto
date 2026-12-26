"""Uvicorn access-log credential redaction."""

from __future__ import annotations

import logging

from app.logging_setup import (
    REDACTED,
    AccessLogRedactionFilter,
    HealthProbeAccessLogFilter,
    configure_logging,
    install_access_log_redaction,
)


def _access_record(msg, args=None) -> logging.LogRecord:
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=args,
        exc_info=None,
    )


def _redact(record: logging.LogRecord) -> logging.LogRecord:
    assert AccessLogRedactionFilter().filter(record) is True
    return record


def test_token_query_is_redacted_and_other_params_survive():
    record = _redact(_access_record('GET /x?token=abc&foo=1', None))

    message = record.getMessage()
    assert REDACTED in message
    assert "abc" not in message
    assert "foo=1" in message
    assert message == f"GET /x?token={REDACTED}&foo=1"


def test_uvicorn_shaped_args_are_redacted_in_place():
    record = _access_record(
        '%s - "%s %s HTTP/%s" %d',
        ("192.0.2.10:1234", "GET", "/x?token=abc&foo=1", "1.1", 200),
    )

    _redact(record)

    message = record.getMessage()
    assert message == (
        '192.0.2.10:1234 - "GET /x?token=<redacted>&foo=1 HTTP/1.1" 200'
    )
    assert "abc" not in message


def test_sensitive_keys_match_case_insensitively():
    record = _redact(
        _access_record(
            "GET /x?TOKEN=a&Access_Token=b&API_KEY=c&Secret=d&Password=e"
            "&Key=f&CODE=g&foo=1"
        )
    )

    message = record.getMessage()
    for leaked in ("=a&", "=b&", "=c&", "=d&", "=e&", "=f&", "=g&"):
        assert leaked not in message
    assert message.count(REDACTED) == 7
    assert "foo=1" in message


def test_authorization_headers_never_survive():
    # An ordinary uvicorn access line has no header section at all.
    ordinary = _redact(
        _access_record(
            '%s - "%s %s HTTP/%s" %d',
            ("192.0.2.10:1234", "GET", "/x?token=abc", "1.1", 200),
        )
    ).getMessage()
    assert "Authorization" not in ordinary

    # If a header ever reaches a record, its value is masked too.
    header = _redact(
        _access_record("GET /x Authorization: Bearer super-secret-token")
    ).getMessage()
    assert "super-secret-token" not in header
    assert header.endswith(f"Authorization: {REDACTED}")


def test_non_access_loggers_are_untouched(caplog):
    configure_logging()

    record = _access_record("token=abc")
    record.name = "app.auth.voice"
    _redact(record)
    assert record.getMessage() == "token=abc"

    access_logger = logging.getLogger("uvicorn.access")
    assert all(
        not isinstance(item, AccessLogRedactionFilter)
        for item in logging.getLogger("app").filters
    )
    assert any(
        isinstance(item, AccessLogRedactionFilter) for item in access_logger.filters
    )

    with caplog.at_level(logging.INFO, logger="app.auth.voice"):
        logging.getLogger("app.auth.voice").info("token=abc")
    assert "token=abc" in caplog.text


def test_installing_twice_is_idempotent():
    install_access_log_redaction()
    install_access_log_redaction()
    configure_logging()
    configure_logging()

    filters = [
        item
        for item in logging.getLogger("uvicorn.access").filters
        if isinstance(item, AccessLogRedactionFilter)
    ]
    assert len(filters) == 1


def test_malformed_or_non_string_args_do_not_crash():
    # Tuple args mixing None and non-strings survive untouched.
    record = _redact(_access_record("GET /x?token=abc %s %s", ("safe", None)))
    assert record.getMessage() == f"GET /x?token={REDACTED} safe None"

    # No args at all.
    record = _redact(_access_record("GET /x?token=abc"))
    assert record.getMessage() == f"GET /x?token={REDACTED}"

    # Mapping args keep their shape.
    record = _redact(
        _access_record("%(path)s %(status)s", {"path": "/x?token=abc", "status": 200})
    )
    assert record.getMessage() == f"/x?token={REDACTED} 200"

    # A non-string message is not stringified or mutated by the filter.
    record = _access_record(object())
    assert AccessLogRedactionFilter().filter(record) is True
    assert not isinstance(record.msg, str)


def test_routine_health_probe_access_lines_are_suppressed():
    filt = HealthProbeAccessLogFilter()
    template = '%s - "%s %s HTTP/%s" %d'

    for path, status in (
        ("/v1/live", 200),
        ("/v1/health", 200),
        ("/v1/health?deep=1", 503),
        ("/v1/library/player/commands", 200),
    ):
        record = _access_record(
            template, ("127.0.0.1:1234", "GET", path, "1.1", status)
        )
        assert filt.filter(record) is False

    # Other paths and unexpected probe errors stay visible.
    for path, status in (
        ("/v1/chat", 200),
        ("/v1/health", 500),
        ("/v1/health?deep=1", 500),
        ("/v1/live", 404),
    ):
        record = _access_record(
            template, ("127.0.0.1:1234", "GET", path, "1.1", status)
        )
        assert filt.filter(record) is True


def test_probe_filter_handles_plain_message_and_non_access_records():
    filt = HealthProbeAccessLogFilter()
    record = _access_record(
        '127.0.0.1:1234 - "GET /v1/live HTTP/1.1" 200 OK'
    )
    assert filt.filter(record) is False

    record = _access_record(
        '127.0.0.1:1234 - "GET /v1/health?deep=1 HTTP/1.1" 503 Service Unavailable'
    )
    assert filt.filter(record) is False

    other = _access_record('127.0.0.1:1234 - "GET /v1/live HTTP/1.1" 200 OK')
    other.name = "app.modules.hardware.arduino"
    assert filt.filter(other) is True


def test_probe_filter_installed_once_and_httpx_info_quieted():
    configure_logging()
    configure_logging()
    filters = [
        item
        for item in logging.getLogger("uvicorn.access").filters
        if isinstance(item, HealthProbeAccessLogFilter)
    ]
    assert len(filters) == 1
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
