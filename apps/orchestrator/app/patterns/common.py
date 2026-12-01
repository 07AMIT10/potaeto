"""Shared helpers for the Insights pattern modules.

Time-zone and signal-delta handling is identical in the context builder, the
notifier, and the chat tools. Keeping one implementation means a bad zone or a
before/during-only signal cannot be interpreted two different ways.
"""

from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def zone_or_utc(name: str | None) -> ZoneInfo:
    """Return an IANA zone, falling back to UTC for an unknown name."""
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def signal_delta(payload: dict[str, Any]) -> float | None:
    """Signed change for one episode signal, with a before/during fallback.

    Returns ``None`` when the payload carries no usable number; callers decide
    whether that means "ignore" or "no change".
    """
    delta = payload.get("delta")
    if delta is not None:
        try:
            return float(delta)
        except (TypeError, ValueError):
            return None
    before, during = payload.get("before"), payload.get("during")
    if before is not None and during is not None:
        try:
            return float(during) - float(before)
        except (TypeError, ValueError):
            return None
    return None


__all__ = ["signal_delta", "zone_or_utc"]
