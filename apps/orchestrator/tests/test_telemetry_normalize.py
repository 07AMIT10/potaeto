from app.telemetry.normalize import (
    QUALITY_SENTINEL,
    canonicalize_sample,
)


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
