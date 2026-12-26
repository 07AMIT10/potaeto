"""Shared telemetry unit normalization for hardware API responses.

The Legacy firmware reports pressure in kPa (for example ``91.7``), while the
Potaeto Protocol v1 firmware reports hPa (``917.0``). Every read path applies
the same heuristic: a value below :data:`PRESSURE_KPA_THRESHOLD` is kPa and is
multiplied by ten. Values already in hPa are left untouched so a frame is never
scaled twice.

This module deliberately depends on nothing inside :mod:`app.modules.hardware` or
:mod:`app.modules.telemetry.normalize`, so parsing telemetry never drags in the serial
and BLE bridges that consume it.
"""

from __future__ import annotations

from typing import Any

#: Values below this are assumed to be kPa. Real weather pressure is ~870-1090
#: hPa, so no legitimate hPa reading falls under 200.
PRESSURE_KPA_THRESHOLD = 200.0
PRESSURE_KPA_SCALE = 10.0
#: Firmware aliases that carry the barometric reading.
PRESSURE_FIELDS = ("press", "pressHpa", "pressure")


def normalize_pressure_hpa(value: Any) -> Any:
    """Return ``value`` in hPa, scaling kPa readings by ten.

    Non-numeric values and ``None`` pass through unchanged; the caller keeps
    ownership of type conversion.
    """
    if isinstance(value, bool) or value is None:
        return value
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return value
    if numeric < PRESSURE_KPA_THRESHOLD:
        return round(numeric * PRESSURE_KPA_SCALE, 1)
    return value


def normalize_pressure_fields(telemetry: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``telemetry`` with every pressure alias in hPa."""
    normalized = dict(telemetry)
    for key in PRESSURE_FIELDS:
        if key in normalized:
            normalized[key] = normalize_pressure_hpa(normalized[key])
    return normalized
