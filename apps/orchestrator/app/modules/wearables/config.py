"""Server-side spec for wearable device configuration.

This module is the single validator for the desired-state config stored in
``wearable_device_configs`` (migration 0028). Every key declares its type,
bounds, default (which mirrors the watch's current behaviour so a seeded
device behaves exactly as an unconfigured one), scope (``capture`` keys are
sent to the watch; ``server`` keys stay on the server), and the minimum app
version code that understands the key.

Hard guardrails (never overridable): radio intervals are 0 (manual) or
15..180 minutes, PPG burst duty cycle <= 10%, FIFO latency buffers at most
3000 events at the stated period, the critical battery threshold sits below
the low threshold, and at least one of accel/step-counter capture stays on.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

CONFIG_SCHEMA = 1
#: App version code of the first build understanding the generic config
#: transport (0.4.0). Older builds only receive legacy ``set_config`` hints.
MIN_APP_VERSION_CODE = 4

ALLOWED_CAPTURE_PROFILES = frozenset(
    {
        "eco_continuous",
        "imu_50hz",
        "imu_hr",
        "ppg_exp_65572",
        "multimodal_exp",
        "gps_imu",
    }
)

#: Keys understood by pre-generic-config builds via the legacy ``set_config``
#: command (mirrors the watch's set_config handler).
LEGACY_SET_CONFIG_KEYS = frozenset(
    {
        "sync_interval_min",
        "ppg_burst_interval_min",
        "eco_store_and_forward",
        "active_poll_enabled",
        "haptics_muted",
        "profile",
    }
)

#: Subset of keys forwarded as a legacy wake-hint when a config PUT targets a
#: device that cannot fetch the generic config yet.
LEGACY_WAKE_HINT_KEYS = (
    "sync_interval_min",
    "ppg_burst_interval_min",
    "eco_store_and_forward",
    "active_poll_enabled",
    "haptics_muted",
    "profile",
)

PPG_MAX_DUTY_CYCLE = 0.10
FIFO_MAX_EVENTS = 3000
RADIO_INTERVAL_MIN_ACTIVE = 15
RADIO_INTERVAL_MAX = 180

#: Assumed sampling period (microseconds) for the step-counter FIFO check:
#: step events accumulate at roughly one per second.
STEP_EVENT_PERIOD_US = 1_000_000


class ConfigValidationError(ValueError):
    """A config payload failed type/range/enum validation (HTTP 400)."""


class ConfigGuardrailError(ConfigValidationError):
    """A config payload violated a hard battery/radio guardrail (HTTP 422)."""


@dataclass(frozen=True)
class ConfigKeySpec:
    """Spec table entry for one config key."""

    type: str  # "bool" | "int" | "enum" | "string_or_null"
    default: Any
    scope: str  # "capture" | "server"
    min_version_code: int
    minimum: int | None = None
    maximum: int | None = None
    choices: tuple[str, ...] | None = None
    radio_interval: bool = False
    allow_zero: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "default": self.default,
            "scope": self.scope,
            "min_version_code": self.min_version_code,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "choices": list(self.choices) if self.choices is not None else None,
            "radio_interval": self.radio_interval,
            "allow_zero": self.allow_zero,
        }


def _bool(default: bool, *, scope: str = "capture", min_version_code: int = 4) -> ConfigKeySpec:
    return ConfigKeySpec(
        type="bool", default=default, scope=scope, min_version_code=min_version_code
    )


def _int(
    default: int,
    minimum: int,
    maximum: int,
    *,
    scope: str = "capture",
    min_version_code: int = 4,
    radio_interval: bool = False,
    allow_zero: bool = False,
) -> ConfigKeySpec:
    return ConfigKeySpec(
        type="int",
        default=default,
        scope=scope,
        min_version_code=min_version_code,
        minimum=minimum,
        maximum=maximum,
        radio_interval=radio_interval,
        allow_zero=allow_zero,
    )


CONFIG_SPEC: dict[str, ConfigKeySpec] = {
    "profile": ConfigKeySpec(
        type="enum",
        default="eco_continuous",
        scope="capture",
        min_version_code=1,
        choices=tuple(sorted(ALLOWED_CAPTURE_PROFILES)),
    ),
    "sync_interval_min": _int(
        0, 0, RADIO_INTERVAL_MAX, min_version_code=1, radio_interval=True
    ),
    "ppg_burst_interval_min": _int(15, 0, 120, min_version_code=1),
    "ppg_burst_duration_sec": _int(15, 5, 60),
    "heart_rate_enabled": _bool(True),
    "ppg_raw_enabled": _bool(True),
    "ppg_burst_enabled": _bool(True),
    # Raw-PPG sampling period (microseconds). 20 ms = 50 Hz; 100 Hz was
    # overkill for HR/HRV and doubled optical sample volume.
    "ppg_period_us": _int(20_000, 10_000, 1_000_000, min_version_code=5),
    # Default off: on PixArt PAH8011, registering TYPE_HEART_RATE alongside
    # raw PPG (SENSOR_DELAY_FASTEST) suppresses firmware HR output (0 samples
    # across all concurrent bursts), whereas solo TYPE_HEART_RATE locks in ~14s.
    "ppg_burst_include_hr": _bool(False),
    "solo_hr_burst_enabled": _bool(True),
    # Occasional cross-check (every 2 h, the spec max), not a follow-up to
    # every PPG burst.
    "solo_hr_burst_interval_min": _int(120, 0, 120),
    "solo_hr_burst_duration_sec": _int(15, 15, 60),
    "solo_hr_interleave_after_ppg": _bool(False),
    "fifo_batching_enabled": _bool(True),
    "accel_enabled": _bool(True),
    "accel_period_us": _int(40_000, 10_000, 1_000_000),
    # 120 s = 3000 events at 25 Hz (the reserved-FIFO guardrail cap); the
    # accelerometer is non-wakeup, so the AP only wakes on the 5-min flush.
    "accel_fifo_latency_us": _int(120_000_000, 0, 600_000_000),
    "step_counter_enabled": _bool(True),
    "step_fifo_latency_us": _int(60_000_000, 0, 3_000_000_000),
    "light_enabled": _bool(True),
    "light_period_us": _int(1_000_000, 100_000, 60_000_000, min_version_code=5),
    "light_fifo_latency_us": _int(60_000_000, 0, 600_000_000),
    "pressure_enabled": _bool(True),
    "pressure_period_us": _int(2_000_000, 100_000, 10_000_000),
    "pressure_fifo_latency_us": _int(60_000_000, 0, 600_000_000),
    # The BMP280 HAL clamps <1 Hz back to 1 Hz, so the app parks pressure
    # after 3 min without motion and resumes on the next motion/step.
    "pressure_motion_gated": _bool(True, min_version_code=5),
    "motion_gated_imu_enabled": _bool(False),
    "gyro_period_us": _int(40_000, 10_000, 1_000_000),
    "rotation_vector_enabled": _bool(False),
    "magnetometer_enabled": _bool(False),
    "sync_wifi_prompt_mode": _bool(False),
    "offbody_enabled": _bool(True),
    "wrist_gating_enabled": _bool(True),
    "wrist_off_readings_to_confirm": _int(2, 1, 10),
    "wrist_off_confirm_sec": _int(60, 0, 3600),
    "wrist_on_readings_to_confirm": _int(3, 1, 10),
    "wrist_check_interval_min": _int(10, 1, 180),
    "command_poll_interval_min": _int(
        0, 0, RADIO_INTERVAL_MAX, radio_interval=True
    ),
    "eco_store_and_forward": _bool(True, min_version_code=1),
    "active_poll_enabled": _bool(False, min_version_code=1),
    "haptics_muted": _bool(False, min_version_code=1),
    "location_enabled": _bool(False),
    "battery_saver_enabled": _bool(True),
    "battery_low_pct": _int(15, 1, 100),
    "battery_critical_pct": _int(8, 0, 100),
    "storage_min_free_mb": _int(50, 50, 500),
    # Watch clamp: 0 (disabled) or 10..600 seconds. ``minimum`` is the
    # smallest non-zero value; ``allow_zero`` carries the 0 exception.
    "chunk_max_duration_sec": _int(0, 10, 600, allow_zero=True),
    "analysis_hr_enabled": _bool(True, scope="server"),
    "analysis_hrv_enabled": _bool(True, scope="server"),
    "analysis_activity_enabled": _bool(True, scope="server"),
    "analysis_steps_enabled": _bool(True, scope="server"),
    "analysis_sleep_enabled": _bool(False, scope="server"),
    "analysis_respiration_enabled": _bool(False, scope="server"),
    "analysis_energy_enabled": _bool(False, scope="server"),
    "retention_days": _int(0, 0, 3650, scope="server"),
    "timezone": ConfigKeySpec(
        type="string_or_null",
        default=None,
        scope="server",
        min_version_code=4,
        maximum=64,
    ),
}

CAPTURE_KEYS = frozenset(
    key for key, spec in CONFIG_SPEC.items() if spec.scope == "capture"
)
SERVER_KEYS = frozenset(
    key for key, spec in CONFIG_SPEC.items() if spec.scope == "server"
)


def config_spec_dict() -> dict[str, dict[str, Any]]:
    """JSON-serializable copy of the spec table (for dashboard metadata)."""
    return {key: spec.to_dict() for key, spec in CONFIG_SPEC.items()}


def default_config() -> dict[str, Any]:
    """Full default config (mirrors current watch behaviour)."""
    return {key: spec.default for key, spec in CONFIG_SPEC.items()}


def validate_config_value(key: str, value: Any) -> None:
    """Validate one value against its spec entry. Raises ValueError."""
    spec = CONFIG_SPEC.get(key)
    if spec is None:
        raise ConfigValidationError(f"unsupported config key: {key}")
    if spec.type == "bool":
        if not isinstance(value, bool):
            raise ConfigValidationError(f"{key} must be a boolean")
    elif spec.type == "int":
        # bool is an int subclass; True must not pass as 1.
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigValidationError(f"{key} must be an integer")
        if spec.allow_zero and value == 0:
            return
        if (
            spec.minimum is not None
            and spec.maximum is not None
            and not spec.minimum <= value <= spec.maximum
        ):
            if spec.allow_zero:
                raise ConfigValidationError(
                    f"{key} must be 0 or between {spec.minimum} and {spec.maximum}"
                )
            raise ConfigValidationError(
                f"{key} must be between {spec.minimum} and {spec.maximum}"
            )
    elif spec.type == "enum":
        if not isinstance(value, str) or (
            spec.choices is not None and value not in spec.choices
        ):
            raise ConfigValidationError(f"unsupported capture profile: {value!r}")
    elif spec.type == "string_or_null":
        if value is None:
            return
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > (spec.maximum or 64)
            or any(ch.isspace() for ch in value)
        ):
            raise ConfigValidationError(f"{key} must be a string or null")
    else:  # pragma: no cover - spec table is internal
        raise ConfigValidationError(f"{key} has unsupported spec type {spec.type!r}")


def _check_radio_interval(key: str, value: Any) -> None:
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value != 0
        and not RADIO_INTERVAL_MIN_ACTIVE <= value <= RADIO_INTERVAL_MAX
    ):
        raise ConfigGuardrailError(
            f"{key} must be 0 (manual) or between "
            f"{RADIO_INTERVAL_MIN_ACTIVE} and {RADIO_INTERVAL_MAX} minutes"
        )


def validate_partial_config(params: dict[str, Any]) -> None:
    """Validate a partial overrides payload (keys, types, ranges, enums)."""
    if not isinstance(params, dict):
        raise ConfigValidationError("config overrides must be an object")
    unknown = sorted(set(params) - set(CONFIG_SPEC))
    if unknown:
        raise ConfigValidationError(
            f"unsupported config parameter(s): {', '.join(unknown)}"
        )
    for key, value in params.items():
        validate_config_value(key, value)
    for key, spec in CONFIG_SPEC.items():
        if spec.radio_interval and key in params:
            _check_radio_interval(key, params[key])


def validate_legacy_set_config(params: dict[str, Any]) -> None:
    """Validate a legacy ``set_config`` command payload.

    Delegates to the spec table for every overlapping key so the command
    allow-list and the desired-state config can never drift apart. The sync
    interval additionally follows the radio guardrail (0 or 15..180).
    """
    if not isinstance(params, dict):
        raise ConfigValidationError("set_config parameters must be an object")
    unknown = sorted(set(params) - LEGACY_SET_CONFIG_KEYS)
    if unknown:
        raise ConfigValidationError(
            f"unsupported set_config parameter(s): {', '.join(unknown)}"
        )
    for key, value in params.items():
        validate_config_value(key, value)
    if "sync_interval_min" in params:
        _check_radio_interval("sync_interval_min", params["sync_interval_min"])


def validate_effective_config(config: dict[str, Any]) -> None:
    """Validate a full merged config, including cross-field guardrails."""
    if not isinstance(config, dict):
        raise ConfigValidationError("config must be an object")
    unknown = sorted(set(config) - set(CONFIG_SPEC))
    if unknown:
        raise ConfigValidationError(
            f"unsupported config parameter(s): {', '.join(unknown)}"
        )
    for key, value in config.items():
        validate_config_value(key, value)

    for key, spec in CONFIG_SPEC.items():
        if spec.radio_interval and key in config:
            _check_radio_interval(key, config[key])

    low = config.get("battery_low_pct")
    critical = config.get("battery_critical_pct")
    if isinstance(low, int) and isinstance(critical, int) and critical >= low:
        raise ConfigGuardrailError(
            "battery_critical_pct must be less than battery_low_pct"
        )

    if config.get("ppg_burst_enabled"):
        interval = config.get("ppg_burst_interval_min")
        duration = config.get("ppg_burst_duration_sec")
        if (
            isinstance(interval, int)
            and isinstance(duration, int)
            and interval > 0
            and duration > 0
        ):
            duty = duration / (interval * 60)
            if duty > PPG_MAX_DUTY_CYCLE:
                raise ConfigGuardrailError(
                    "ppg burst duty cycle must not exceed 10% "
                    f"(got {duty:.1%} from {duration}s every {interval} min)"
                )

    accel_period = config.get("accel_period_us")
    accel_latency = config.get("accel_fifo_latency_us")
    if (
        isinstance(accel_period, int)
        and isinstance(accel_latency, int)
        and accel_period > 0
        and accel_latency > FIFO_MAX_EVENTS * accel_period
    ):
        raise ConfigGuardrailError(
            "accel_fifo_latency_us buffers more than 3000 events "
            "at accel_period_us"
        )
    step_latency = config.get("step_fifo_latency_us")
    if isinstance(step_latency, int) and (
        step_latency > FIFO_MAX_EVENTS * STEP_EVENT_PERIOD_US
    ):
        raise ConfigGuardrailError(
            "step_fifo_latency_us buffers more than 3000 events"
        )
    pressure_period = config.get("pressure_period_us")
    pressure_latency = config.get("pressure_fifo_latency_us")
    if (
        isinstance(pressure_period, int)
        and isinstance(pressure_latency, int)
        and pressure_period > 0
        and pressure_latency > FIFO_MAX_EVENTS * pressure_period
    ):
        raise ConfigGuardrailError(
            "pressure_fifo_latency_us buffers more than 3000 events "
            "at pressure_period_us"
        )

    if config.get("accel_enabled") is False and config.get("step_counter_enabled") is False:
        raise ConfigGuardrailError(
            "at least one of accel_enabled or step_counter_enabled must be enabled"
        )


def canonical_config_json(config: dict[str, Any]) -> str:
    return json.dumps(config, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def config_sha256(config: dict[str, Any]) -> str:
    """SHA-256 of the canonical JSON encoding of a config dict."""
    return hashlib.sha256(canonical_config_json(config).encode("utf-8")).hexdigest()


def filter_config_for_version(
    config: dict[str, Any], app_version_code: int | None
) -> tuple[dict[str, Any], list[str]]:
    """Restrict a config to capture-scope keys the device build understands.

    When the device's app version is not determinable, all capture keys are
    included and the unsupported list is empty. Server-scope keys are never
    sent to the watch.
    """
    filtered: dict[str, Any] = {}
    unsupported: list[str] = []
    for key, spec in CONFIG_SPEC.items():
        if spec.scope != "capture" or key not in config:
            continue
        if app_version_code is None or spec.min_version_code <= app_version_code:
            filtered[key] = config[key]
        else:
            unsupported.append(key)
    return filtered, unsupported


_VERSION_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def parse_app_version_code(value: Any) -> int | None:
    """Best-effort app version code from an int or version string.

    ``0.4.0`` maps to 4 (the build-number convention the 0.4.0 watch build
    reports); ``1.2.x`` maps well above the generic-config threshold.
    Returns None when nothing usable is present.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 and float(value).is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.isdigit():
            return int(text)
        match = _VERSION_RE.match(text)
        if match is None:
            return None
        major = int(match.group(1))
        minor = int(match.group(2) or 0)
        if major == 0:
            return minor
        return major * 100 + minor
    return None


_INVENTORY_VERSION_KEYS = (
    "app_version_code",
    "version_code",
    "versionCode",
    "appVersionCode",
    "app_version",
    "version_name",
    "version",
)


def app_version_code_from_inventory(inventory: dict[str, Any]) -> int | None:
    """Extract a determinable app version code from an inventory payload."""
    if not isinstance(inventory, dict):
        return None
    for key in _INVENTORY_VERSION_KEYS:
        code = parse_app_version_code(inventory.get(key))
        if code is not None:
            return code
    return None


def legacy_wake_hint_params(overrides: dict[str, Any]) -> dict[str, Any]:
    """Legacy ``set_config`` subset of an overrides payload (wake-hint)."""
    subset: dict[str, Any] = {}
    for key in LEGACY_WAKE_HINT_KEYS:
        if key not in overrides:
            continue
        value = overrides[key]
        if key == "sync_interval_min" and not (
            value == 0 or (isinstance(value, int) and value >= RADIO_INTERVAL_MIN_ACTIVE)
        ):
            continue
        subset[key] = value
    return subset
