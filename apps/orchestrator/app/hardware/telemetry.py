"""Compatibility alias for the pressure helpers now in :mod:`app.telemetry.pressure`.

The logic used to live here, but importing it pulled :mod:`app.telemetry.normalize`
through this package's ``__init__`` and back into the serial/BLE bridges, which
formed an import cycle. The helpers are transport-agnostic, so they moved to
:mod:`app.telemetry.pressure`; this module re-exports them unchanged for
existing importers (``app/api/robot.py``, ``app/api/hardware.py``, tests).
"""

from __future__ import annotations

from app.telemetry.pressure import (
    PRESSURE_FIELDS,
    PRESSURE_KPA_SCALE,
    PRESSURE_KPA_THRESHOLD,
    normalize_pressure_fields,
    normalize_pressure_hpa,
)

__all__ = [
    "PRESSURE_FIELDS",
    "PRESSURE_KPA_SCALE",
    "PRESSURE_KPA_THRESHOLD",
    "normalize_pressure_fields",
    "normalize_pressure_hpa",
]
