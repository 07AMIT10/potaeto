import dataclasses

from app.modules.telemetry.normalize import (
    QUALITY_SENTINEL,
    SensorSample,
    canonicalize_sample,
)
from app.modules.telemetry.schema import SENSOR_SAMPLE_COLUMNS


def test_canonicalizes_a_real_frame():
    payload = {
        "a": 85,
        "ax": -0.015,
        "ay": -0.154,
        "az": 0.98,
        "conf": 0,
        "err": 0,
        "gest": -1,
        "hum": 70.2,
        "light": 85,
        "mx": 26.0,
        "my": 37.0,
        "mz": -52.0,
        "press": 92.0,
        "pressHpa": 92.0,
        "prox": 244,
        "s": "SLEEPING",
        "snd": 45,
        "state": 7,
        "t": 862619792,
        "temp": 27.7,
        "tempC": 27.7,
    }
    sample = canonicalize_sample("telemetry", payload, ts_ms=1_800_000_000_000)
    assert sample.source == "usb"
    assert sample.device_ms == 862619792
    assert sample.temp_c == 27.7
    assert sample.hum_pct == 70.2
    assert sample.press_hpa == 920.0  # 92 kPa -> 920 hPa, once
    assert sample.light == 85
    assert sample.sound == 45
    assert sample.prox == 244
    assert sample.state == "SLEEPING"
    assert sample.state_code == 7
    assert sample.quality == 0


def test_hpa_passthrough_is_not_scaled_twice():
    sample = canonicalize_sample(
        "telemetry", {"pressHpa": 917.0, "temp": 20.0}, ts_ms=1
    )
    assert sample.press_hpa == 917.0


def test_all_zero_environment_is_a_sentinel():
    sample = canonicalize_sample(
        "telemetry",
        {"tempC": 0, "hum": 0, "pressHpa": 0, "temp": 0, "press": 0},
        ts_ms=1,
    )
    assert sample.temp_c is None
    assert sample.hum_pct is None
    assert sample.press_hpa is None
    assert sample.quality & QUALITY_SENTINEL


def test_lone_zero_temp_is_a_sentinel_without_dropping_other_fields():
    sample = canonicalize_sample(
        "telemetry",
        {"tempC": 0, "hum": 70.2, "pressHpa": 917.0},
        ts_ms=1,
    )
    assert sample.temp_c is None
    assert sample.hum_pct == 70.2
    assert sample.press_hpa == 917.0
    assert sample.quality & QUALITY_SENTINEL


def test_ble_event_uses_ble_source():
    sample = canonicalize_sample("ble_telemetry", {"temp": 20.0}, ts_ms=1)
    assert sample.source == "ble"


def test_list_aliases_and_unknown_fields():
    payload = {
        "accelerometer": [-0.1, 0.2, 0.98],
        "gyroscope": [0.1, 0.2, 0.3],
        "magnetometer": [1.0, 2.0, 3.0],
        "custom_new_field": "keep me",
    }
    sample = canonicalize_sample("telemetry", payload, ts_ms=1)
    assert (sample.ax, sample.ay, sample.az) == (-0.1, 0.2, 0.98)
    assert (sample.gx, sample.gy, sample.gz) == (0.1, 0.2, 0.3)
    assert (sample.mx, sample.my, sample.mz) == (1.0, 2.0, 3.0)
    assert sample.extra == {"custom_new_field": "keep me"}


def test_missing_fields_are_none_not_zero():
    sample = canonicalize_sample("telemetry", {}, ts_ms=1)
    assert sample.temp_c is None
    assert sample.sound is None
    assert sample.prox is None
    assert sample.extra == {}


def test_numeric_state_maps_to_canonical_name():
    sample = canonicalize_sample("telemetry", {"state": 6}, ts_ms=1)
    assert sample.state == "LISTENING"
    assert sample.state_code == 6


def test_numeric_state_seven_maps_to_sleeping():
    sample = canonicalize_sample("telemetry", {"state": 7}, ts_ms=1)
    assert sample.state == "SLEEPING"
    assert sample.state_code == 7


def test_absent_state_stays_none():
    sample = canonicalize_sample("telemetry", {"temp": 20.0}, ts_ms=1)
    assert sample.state is None
    assert sample.state_code is None


def test_explicit_source_override_wins():
    sample = canonicalize_sample(
        "ble_telemetry", {"temp": 20.0}, ts_ms=1, source="test"
    )
    assert sample.source == "test"


def test_fields_align_with_insert_columns():
    field_names = [
        f.name for f in dataclasses.fields(SensorSample) if f.name != "extra"
    ]
    column_names = [c for c in SENSOR_SAMPLE_COLUMNS if c != "extra_json"]
    assert field_names == column_names
