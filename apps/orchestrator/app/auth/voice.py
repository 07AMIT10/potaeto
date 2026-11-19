"""Voice auth mode selection (``POTAETO_VOICE_AUTH``).

``warn`` is the rollout mode: credentials are checked and the outcome is
logged, but a missing or invalid token does not block the request. ``enforce``
rejects. Only the exact value ``warn`` selects warn mode; anything else,
including a typo, fails closed to ``enforce``.
"""

from __future__ import annotations

WARN = "warn"
ENFORCE = "enforce"


def auth_mode(settings: object) -> str:
    """Return ``"warn"`` or ``"enforce"`` for the configured mode."""
    value = getattr(settings, "voice_auth", "")
    normalized = str(value or "").strip().lower()
    return WARN if normalized == WARN else ENFORCE
