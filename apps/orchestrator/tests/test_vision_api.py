"""Tests for Multimodal Vision and SAMP API (/v1/vision/analyze)."""

from __future__ import annotations

import base64
from io import BytesIO
import json
import pytest
from PIL import Image

from app.api.vision import build_samp_context, process_and_downsample_image
from app.hardware.arduino import ArduinoBridge
from app.tools.arduino import set_default_bridge


def create_test_image_bytes(width: int = 100, height: int = 100, color: tuple[int, int, int] = (255, 0, 0), fmt: str = "PNG") -> bytes:
    """Helper to generate in-memory image bytes."""
    img = Image.new("RGB", (width, height), color)
    buf = BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def clean_bridge():
    """Ensure clean bridge state around every test."""
    set_default_bridge(None)
    yield
    set_default_bridge(None)


def test_build_samp_context_formatting():
    """Verify build_samp_context includes all available sensors in SAMP format."""
    telemetry = {
        "temp": 24.5,
        "hum": 48.2,
        "press": 1013.2,
        "light": 350,
        "sound": 45,
        "proximity": 10,
        "color_hex": "#f59e0b",
        "color_name": "amber",
        "robot_state": "curious",
        "accelerometer": [0.01, -0.05, 9.81],
    }
    context = build_samp_context(telemetry)
    assert "[Sensor Telemetry (SAMP)]" in context
    assert "- Temperature: 24.5°C" in context
    assert "- Humidity: 48.2%" in context
    assert "- Barometric Pressure: 1013.2 hPa" in context
    assert "- Ambient Light: 350 lux" in context
    assert "- Sound Level: 45 dB" in context
    assert "- Proximity: 10" in context
    assert "#f59e0b" in context
    assert "- Robot/Mascot State: curious" in context
    assert "Accelerometer: x=0.01, y=-0.05, z=9.81" in context


def test_build_samp_context_empty():
    """Verify build_samp_context handles empty telemetry gracefully."""
    context = build_samp_context({})
    assert "No active hardware sensors detected" in context


def test_process_and_downsample_image_small():
    """Image within bounds retains its dimensions."""
    raw = create_test_image_bytes(200, 150)
    proc_bytes, mime, orig_w, orig_h, proc_w, proc_h = process_and_downsample_image(raw, target_dimension=768)
    assert orig_w == 200
    assert orig_h == 150
    assert proc_w == 200
    assert proc_h == 150
    assert mime == "image/jpeg"
    assert len(proc_bytes) > 0


def test_process_and_downsample_image_large():
    """Image larger than target is downsampled maintaining aspect ratio."""
    raw = create_test_image_bytes(1600, 1200)
    proc_bytes, mime, orig_w, orig_h, proc_w, proc_h = process_and_downsample_image(raw, target_dimension=768)
    assert orig_w == 1600
    assert orig_h == 1200
    assert proc_w <= 768
    assert proc_h <= 768
    # 4:3 aspect ratio: 768x576
    assert proc_w == 768
    assert proc_h == 576


def test_process_and_downsample_invalid_image():
    """Invalid image data raises 400 Bad Request."""
    with pytest.raises(Exception):
        process_and_downsample_image(b"not an image", target_dimension=768)


def test_vision_analyze_json_success(client):
    """POST /v1/vision/analyze with JSON base64 image and SAMP telemetry."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True
    bridge.handle_line(json.dumps({
        "evt": "telemetry",
        "temp": 22.8,
        "hum": 45.0,
        "press": 1014.0,
        "light": 280,
    }))
    set_default_bridge(bridge)

    raw_bytes = create_test_image_bytes(120, 80)
    b64_str = base64.b64encode(raw_bytes).decode("ascii")

    res = client.post(
        "/v1/vision/analyze",
        json={
            "image_base64": f"data:image/png;base64,{b64_str}",
            "prompt": "Identify objects on the desk.",
            "include_telemetry": True,
        },
    )

    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert "description" in data
    assert data["dimensions"]["original_width"] == 120
    assert data["dimensions"]["original_height"] == 80
    assert data["telemetry"] is not None
    assert data["telemetry"]["temp"] == 22.8


def test_vision_analyze_multipart_success(client):
    """POST /v1/vision/analyze with multipart/form-data upload."""
    raw_bytes = create_test_image_bytes(150, 150)

    res = client.post(
        "/v1/vision/analyze",
        data={"prompt": "Check environmental status", "include_telemetry": "true"},
        files={"file": ("test.png", raw_bytes, "image/png")},
    )

    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["dimensions"]["original_width"] == 150
    assert data["dimensions"]["original_height"] == 150


def test_vision_analyze_invalid_payload(client):
    """POST /v1/vision/analyze with invalid image base64 returns 400."""
    res = client.post(
        "/v1/vision/analyze",
        json={"image_base64": "invalid_base64_not_image!!!"},
    )
    assert res.status_code == 400


def test_vision_analyze_exclude_telemetry(client):
    """POST /v1/vision/analyze with include_telemetry=False excludes telemetry."""
    raw_bytes = create_test_image_bytes(80, 80)
    b64_str = base64.b64encode(raw_bytes).decode("ascii")

    res = client.post(
        "/v1/vision/analyze",
        json={
            "image_base64": b64_str,
            "prompt": "Color check",
            "include_telemetry": False,
        },
    )

    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["telemetry"] is None
