"""Voice auth configuration: mode selection and logging setup."""

from __future__ import annotations

import logging

from app.auth.voice import auth_mode
from app.config import Settings, get_settings


def test_settings_default_to_warn():
    assert Settings().voice_auth == "warn"


def test_settings_read_voice_auth_env(monkeypatch):
    monkeypatch.setenv("POTAETO_VOICE_AUTH", "enforce")
    monkeypatch.setenv("POTAETO_VOICE_MAX_UPLOAD_BYTES", "1024")
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.voice_auth == "enforce"
        assert settings.voice_max_upload_bytes == 1024
    finally:
        get_settings.cache_clear()


def test_auth_mode_defaults_to_warn_and_accepts_enforce():
    assert auth_mode(Settings()) == "warn"
    assert auth_mode(Settings(voice_auth="enforce")) == "enforce"


def test_unknown_auth_mode_enforces():
    assert auth_mode(Settings(voice_auth="sometimes")) == "enforce"


def test_configure_logging_raises_app_logger_level(caplog):
    from app.logging_setup import configure_logging

    configure_logging()
    with caplog.at_level(logging.INFO, logger="app.auth.voice"):
        logging.getLogger("app.auth.voice").info("voice auth=missing mode=warn transport=http")
    assert "voice auth=missing" in caplog.text
    assert logging.getLogger("app").getEffectiveLevel() <= logging.INFO
