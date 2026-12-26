"""Canonicalize firmware telemetry frames into typed sensor samples.

The firmware speaks two dialects: the USB serial bridge emits ``telemetry``
events with terse keys (``temp``, ``press``, ``snd``), while the BLE bridge
emits ``ble_telemetry`` events that may carry list-shaped IMU readings and
newer field names. :func:`canonicalize_sample` folds both into one
:class:`SensorSample` whose fields line up with
``app.modules.telemetry.schema.SENSOR_SAMPLE_COLUMNS``, so the writer never has to know
which transport a frame arrived on.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.modules.telemetry.pressure import normalize_pressure_hpa

#: Set when a frame follows a timestamp gap; assigned by the writer/rollups.
QUALITY_GAP_ADJACENT = 1
#: Set when a firmware sentinel was suppressed as a disabled sensor (the raw
#: value is meaningless). Applies to an all-zero environment block or a lone
#: ``tempC == 0``; unaffected fields keep their real readings.
QUALITY_SENTINEL = 2
#: Set when a value came only from a non-canonical alias.
QUALITY_ALIAS_ONLY = 4
#: Reserved, never emitted today. Duplicate frames are dropped by the writer
#: and counted in ``TelemetryWriter.stats()["duplicates"]``, so no stored row
#: carries this bit; a later reader must not expect it in the database.
QUALITY_DUPLICATE = 8

_STATE_NAMES: dict[int, str] = {
    0: "BOOT",
    1: "IDLE",
    2: "ALERT",
    3: "REACTING",
    4: "COOLDOWN",
    5: "WAVING",
    6: "LISTENING",
    7: "SLEEPING",
    8: "ERROR",
}

_TEMP_KEYS = ("temp", "tempC", "temperature")
_HUM_KEYS = ("hum", "humidity")
_PRESS_KEYS = ("pressHpa", "press", "pressure")
_LIGHT_KEYS = ("light", "a")
_SOUND_KEYS = ("sound", "snd")
_PROX_KEYS = ("prox", "proximity")

#: List-shaped IMU aliases mapped to the scalar fields they fill, in order.
_IMU_LIST_ALIASES: dict[str, tuple[str, ...]] = {
    "accelerometer": ("ax", "ay", "az"),
    "gyroscope": ("gx", "gy", "gz"),
    "magnetometer": ("mx", "my", "mz"),
}

_IMU_SCALAR_KEYS = ("ax", "ay", "az", "gx", "gy", "gz", "mx", "my", "mz")
#: Fields with no canonical column of their own (``s`` aliases ``state``).
_MISC_KEYS = ("t", "state", "s", "conf", "err", "gest", "imu", "r", "g", "b", "acc")

#: Payload keys this module interprets itself; everything else is preserved
#: verbatim in ``SensorSample.extra`` so new firmware fields survive.
_KNOWN_KEYS: frozenset[str] = frozenset(
    (
        *_TEMP_KEYS,
        *_HUM_KEYS,
        *_PRESS_KEYS,
        *_LIGHT_KEYS,
        *_SOUND_KEYS,
        *_PROX_KEYS,
        *_IMU_LIST_ALIASES,
        *_IMU_SCALAR_KEYS,
        *_MISC_KEYS,
    )
)


@dataclass(frozen=True, slots=True)
class SensorSample:
    """One canonicalized firmware frame.

    Field order and names follow ``SENSOR_SAMPLE_COLUMNS`` except that the
    ``extra_json`` column is held here as the decoded ``extra`` mapping; the
    writer owns JSON serialization.
    """

    ts_ms: int
    source: str
    device_ms: int | None = None
    temp_c: float | None = None
    hum_pct: float | None = None
    press_hpa: float | None = None
    light: float | None = None
    sound: float | None = None
    prox: int | None = None
    ax: float | None = None
    ay: float | None = None
    az: float | None = None
    gx: float | None = None
    gy: float | None = None
    gz: float | None = None
    mx: float | None = None
    my: float | None = None
    mz: float | None = None
    state: str | None = None
    state_code: int | None = None
    gesture: int | None = None
    confidence: int | None = None
    error_code: int | None = None
    quality: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


def _as_float(value: Any) -> float | None:
    """Return ``value`` as a finite float, or ``None`` when unusable.

    Booleans are not measurements, and neither are strings that fail to parse
    or floats that are NaN/inf.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        numeric = float(value)
    elif isinstance(value, str):
        try:
            numeric = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return numeric if math.isfinite(numeric) else None


def _as_int(value: Any) -> int | None:
    """Return ``value`` truncated to an int, or ``None`` when unusable."""
    numeric = _as_float(value)
    if numeric is None:
        return None
    return int(numeric)


def _first_numeric(payload: Mapping[str, Any], keys: tuple[str, ...]) -> float | None:
    """Return the first alias in ``keys`` that holds a usable number."""
    for key in keys:
        numeric = _as_float(payload.get(key))
        if numeric is not None:
            return numeric
    return None


def _first_int(payload: Mapping[str, Any], keys: tuple[str, ...]) -> int | None:
    """Return the first alias in ``keys`` that holds a usable integer."""
    for key in keys:
        numeric = _as_int(payload.get(key))
        if numeric is not None:
            return numeric
    return None


def _imu(payload: Mapping[str, Any]) -> dict[str, float | None]:
    """Return the nine IMU channels; scalar fields win over list aliases."""
    values: dict[str, float | None] = {}
    for alias, axes in _IMU_LIST_ALIASES.items():
        listed = payload.get(alias)
        listed = listed if isinstance(listed, (list, tuple)) else ()
        for index, key in enumerate(axes):
            scalar = _as_float(payload.get(key))
            if scalar is None and index < len(listed):
                scalar = _as_float(listed[index])
            values[key] = scalar
    return values


def _pressure_hpa(payload: Mapping[str, Any]) -> float | None:
    """Return the barometric reading in hPa, scaling kPa readings exactly once."""
    for key in _PRESS_KEYS:
        numeric = _as_float(payload.get(key))
        if numeric is None:
            continue
        return float(normalize_pressure_hpa(numeric))
    return None


def _source(event_type: str, source: str | None) -> str:
    """Return the transport name, honoring an explicit caller override."""
    if source is not None:
        return source
    return "ble" if event_type.startswith("ble_") else "usb"


def canonicalize_sample(
    event_type: str,
    payload: Mapping[str, Any],
    *,
    ts_ms: int,
    source: str | None = None,
) -> SensorSample:
    """Fold one firmware ``event_type`` frame into a :class:`SensorSample`.

    ``ts_ms`` is the server receive time supplied by the caller. Missing
    fields stay ``None`` rather than defaulting to zero, so downstream
    aggregation never counts a field that the firmware did not send.
    """
    temp_c = _first_numeric(payload, _TEMP_KEYS)
    hum_pct = _first_numeric(payload, _HUM_KEYS)
    press_hpa = _pressure_hpa(payload)

    quality = 0
    if temp_c == 0 and hum_pct == 0 and press_hpa == 0:
        # The firmware reports all-zero environment blocks when its I2C sensor
        # is absent; the zeros are not measurements.
        temp_c = hum_pct = press_hpa = None
        quality |= QUALITY_SENTINEL
    elif temp_c == 0:
        # A lone zero temperature is also the disabled-sensor sentinel. Keep
        # valid humidity/pressure readings from the same frame.
        temp_c = None
        quality |= QUALITY_SENTINEL

    state_code = _as_int(payload.get("state"))
    raw_state = payload.get("s")
    if isinstance(raw_state, str):
        state: str | None = raw_state
    elif state_code is not None:
        state = _STATE_NAMES.get(state_code)
    else:
        state = None

    extra = {key: value for key, value in payload.items() if key not in _KNOWN_KEYS}

    return SensorSample(
        ts_ms=ts_ms,
        source=_source(event_type, source),
        device_ms=_as_int(payload.get("t")),
        temp_c=temp_c,
        hum_pct=hum_pct,
        press_hpa=press_hpa,
        light=_first_numeric(payload, _LIGHT_KEYS),
        sound=_first_numeric(payload, _SOUND_KEYS),
        prox=_first_int(payload, _PROX_KEYS),
        state=state,
        state_code=state_code,
        gesture=_as_int(payload.get("gest")),
        confidence=_as_int(payload.get("conf")),
        error_code=_as_int(payload.get("err")),
        quality=quality,
        extra=extra,
        **_imu(payload),
    )
