"""Tests for Multimodal Vision and SAMP API (/v1/vision/analyze)."""

from __future__ import annotations

import base64
from io import BytesIO
import json
import httpx
import pytest
from PIL import Image

from app.modules.hardware import api_vision as vision_module
from app.modules.hardware.api_vision import build_samp_context, process_and_downsample_image
from app.modules.hardware.arduino import ArduinoBridge
from app.modules.hardware.tools_arduino import set_default_bridge


def create_test_image_bytes(width: int = 100, height: int = 100, color: tuple[int, int, int] = (255, 0, 0), fmt: str = "PNG") -> bytes:
    """Helper to generate in-memory image bytes."""
    img = Image.new("RGB", (width, height), color)
    buf = BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


@pytest.fixture(scope="module")
def image_48mp_jpeg() -> bytes:
    """A real 8000x6000 (48 MP) JPEG, ~0.5 MB on the wire.

    Grayscale keeps the fixture's transient encode buffer at 48 MB instead of
    144 MB; the endpoint converts to RGB during processing either way.
    """
    img = Image.new("L", (8000, 6000), 90)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


@pytest.fixture(scope="module")
def image_54mp_png() -> bytes:
    """A 9000x6000 (54 MP) PNG header, above the 50 MP cap."""
    img = Image.new("L", (9000, 6000), 90)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def clean_bridge(monkeypatch):
    """Ensure clean bridge state and explicit test-only mock around every test."""
    set_default_bridge(None)
    # The canned analysis is a test convenience only; production requires a
    # live provider. Individual tests delete this flag to exercise 503.
    monkeypatch.setenv("POTAETO_VISION_MOCK", "1")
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


def test_process_and_downsample_clamps_dimensions():
    """The 64–1024 downsample clamp is preserved."""
    raw = create_test_image_bytes(900, 200)
    _, _, _, _, proc_w, _ = process_and_downsample_image(raw, target_dimension=10)
    assert proc_w == 64

    raw = create_test_image_bytes(2000, 1000)
    _, _, _, _, proc_w, proc_h = process_and_downsample_image(raw, target_dimension=4000)
    assert proc_w == 1024
    assert proc_h == 512


def test_process_and_downsample_rejects_oversized_pixels(monkeypatch):
    """Images above the configured pixel cap are rejected before decode."""
    monkeypatch.setattr(vision_module, "MAX_IMAGE_PIXELS", 100)
    raw = create_test_image_bytes(20, 20)  # 400 pixels > 100
    with pytest.raises(Exception) as exc_info:
        process_and_downsample_image(raw, target_dimension=768)
    assert getattr(exc_info.value, "status_code", None) == 400
    assert "pixel limit" in getattr(exc_info.value, "detail", "")


def test_pixel_cap_accepts_48mp_and_rejects_above_50mp():
    """The guard is 50 MP: 8000x6000 is accepted, 54 MP is a 400."""
    assert vision_module.MAX_IMAGE_PIXELS == 50_000_000
    assert 8000 * 6000 <= vision_module.MAX_IMAGE_PIXELS
    assert 9000 * 6000 > vision_module.MAX_IMAGE_PIXELS


def test_process_and_downsample_accepts_48mp(image_48mp_jpeg):
    """A full-resolution 48 MP JPEG is decoded and downsampled in the core."""
    proc_bytes, mime, orig_w, orig_h, proc_w, proc_h = process_and_downsample_image(
        image_48mp_jpeg, target_dimension=1024
    )
    assert (orig_w, orig_h) == (8000, 6000)
    assert mime == "image/jpeg"
    assert max(proc_w, proc_h) <= 1024
    # 4:3 at the 1024 clamp.
    assert (proc_w, proc_h) == (1024, 768)

    with Image.open(BytesIO(proc_bytes)) as out:
        assert out.size == (1024, 768)
        assert out.mode == "RGB"


def test_process_and_downsample_rejects_above_50mp(image_54mp_png):
    """A 54 MP image is refused by the real 50 MP guard, before decode."""
    with pytest.raises(Exception) as exc_info:
        process_and_downsample_image(image_54mp_png, target_dimension=1024)
    assert getattr(exc_info.value, "status_code", None) == 400
    assert "pixel limit" in getattr(exc_info.value, "detail", "")


def test_process_and_downsample_invalid_image():
    """Invalid image data raises 400 Bad Request."""
    with pytest.raises(Exception):
        process_and_downsample_image(b"not an image", target_dimension=768)


def test_vision_analyze_requires_auth(client):
    """POST /v1/vision/analyze rejects anonymous callers."""
    raw_bytes = create_test_image_bytes(80, 80)
    b64_str = base64.b64encode(raw_bytes).decode("ascii")

    res = client.post(
        "/v1/vision/analyze",
        json={"image_base64": b64_str},
    )
    assert res.status_code == 401


def test_vision_analyze_json_success(client, auth_headers):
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
        headers=auth_headers,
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


def test_vision_analyze_multipart_success(client, auth_headers):
    """POST /v1/vision/analyze with multipart/form-data upload."""
    raw_bytes = create_test_image_bytes(150, 150)

    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        data={"prompt": "Check environmental status", "include_telemetry": "true"},
        files={"file": ("test.png", raw_bytes, "image/png")},
    )

    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["dimensions"]["original_width"] == 150
    assert data["dimensions"]["original_height"] == 150


def test_vision_analyze_multipart_48mp(client, auth_headers, image_48mp_jpeg):
    """The primary multipart route accepts a 48 MP upload and bounds the output."""
    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        data={"prompt": "Describe the photo", "include_telemetry": "false", "max_dimension": "1024"},
        files={"file": ("potaeto-48mp.jpg", image_48mp_jpeg, "image/jpeg")},
    )

    assert res.status_code == 200, res.text
    data = res.json()
    assert data["ok"] is True
    assert data["provider"] == "mock-vision"
    dims = data["dimensions"]
    assert dims["original_width"] == 8000
    assert dims["original_height"] == 6000
    # Regression: the downsampled response never exceeds the 1024 clamp.
    assert dims["processed_width"] <= 1024
    assert dims["processed_height"] <= 1024
    assert (dims["processed_width"], dims["processed_height"]) == (1024, 768)


def test_vision_analyze_multipart_image_field(client, auth_headers):
    """The legacy 'image' field name still works for multipart uploads."""
    raw_bytes = create_test_image_bytes(96, 96)
    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        files={"image": ("test.png", raw_bytes, "image/png")},
    )
    assert res.status_code == 200
    assert res.json()["dimensions"]["original_width"] == 96


def test_vision_analyze_multipart_rejects_oversized_body(client, auth_headers):
    """The 8 MB request cap applies to the multipart route too (413)."""
    big = b"\xff" * (vision_module.MAX_REQUEST_BYTES + 1024)
    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        files={"file": ("big.jpg", big, "image/jpeg")},
    )
    assert res.status_code == 413


def test_vision_analyze_invalid_payload(client, auth_headers):
    """POST /v1/vision/analyze with invalid image base64 returns 400."""
    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        json={"image_base64": "invalid_base64_not_image!!!"},
    )
    assert res.status_code == 400


def test_vision_analyze_rejects_non_boolean_include_telemetry(client, auth_headers):
    """JSON include_telemetry must be a real boolean, not the string "false"."""
    raw_bytes = create_test_image_bytes(80, 80)
    b64_str = base64.b64encode(raw_bytes).decode("ascii")

    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        json={"image_base64": b64_str, "include_telemetry": "false"},
    )
    assert res.status_code == 400
    assert "include_telemetry" in res.json()["detail"]


@pytest.mark.parametrize("value", ["abc", None, 12.5, True])
def test_vision_analyze_rejects_invalid_max_dimension_json(client, auth_headers, value):
    """max_dimension accepts integers only; wrong types are 400 not 500."""
    raw_bytes = create_test_image_bytes(80, 80)
    b64_str = base64.b64encode(raw_bytes).decode("ascii")

    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        json={"image_base64": b64_str, "max_dimension": value},
    )
    assert res.status_code == 400
    assert "max_dimension" in res.json()["detail"]


def test_vision_analyze_rejects_invalid_max_dimension_multipart(client, auth_headers):
    """Multipart max_dimension must parse as an integer."""
    raw_bytes = create_test_image_bytes(80, 80)

    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        data={"max_dimension": "large"},
        files={"file": ("test.png", raw_bytes, "image/png")},
    )
    assert res.status_code == 400
    assert "max_dimension" in res.json()["detail"]


def test_vision_analyze_exclude_telemetry(client, auth_headers):
    """include_telemetry=False excludes telemetry and SAMP from the response/prompt."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True
    bridge.handle_line(json.dumps({
        "evt": "telemetry",
        "temp": 41.5,
        "light": 999,
    }))
    set_default_bridge(bridge)

    raw_bytes = create_test_image_bytes(80, 80)
    b64_str = base64.b64encode(raw_bytes).decode("ascii")

    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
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
    assert "SAMP" not in data["description"]
    assert "41.5" not in data["description"]


def test_vision_analyze_multipart_exclude_telemetry(client, auth_headers):
    """Multipart include_telemetry=false disables the telemetry response."""
    raw_bytes = create_test_image_bytes(80, 80)

    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        data={"include_telemetry": "false"},
        files={"file": ("test.png", raw_bytes, "image/png")},
    )
    assert res.status_code == 200
    assert res.json()["telemetry"] is None


def test_vision_analyze_rejects_oversized_request(client, auth_headers, monkeypatch):
    """Request bodies above the configured byte cap return 413."""
    monkeypatch.setattr(vision_module, "MAX_REQUEST_BYTES", 100)
    raw_bytes = create_test_image_bytes(200, 200)
    b64_str = base64.b64encode(raw_bytes).decode("ascii")

    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        json={"image_base64": b64_str},
    )
    assert res.status_code == 413


def test_vision_analyze_rejects_oversized_pixels(client, auth_headers, monkeypatch):
    """Images above the pixel cap return 400 before decode."""
    monkeypatch.setattr(vision_module, "MAX_IMAGE_PIXELS", 100)
    raw_bytes = create_test_image_bytes(20, 20)

    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        json={"image_base64": base64.b64encode(raw_bytes).decode("ascii")},
    )
    assert res.status_code == 400
    assert "pixel limit" in res.json()["detail"]


def test_vision_analyze_returns_503_without_provider(client, auth_headers, monkeypatch):
    """No provider and no explicit mock flag is a clear 503, never fake output."""
    monkeypatch.delenv("POTAETO_VISION_MOCK", raising=False)
    raw_bytes = create_test_image_bytes(80, 80)

    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        json={"image_base64": base64.b64encode(raw_bytes).decode("ascii")},
    )
    assert res.status_code == 503
    assert "Vision analysis is not configured" in res.json()["detail"]


class FakeOpenRouterProvider:
    """Minimal OpenRouter-shaped provider for routing tests."""

    name = "openrouter"
    api_key = "test-key"
    base_url = "https://openrouter.example/api/v1"
    default_headers: dict[str, str] = {}

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            **self.default_headers,
        }


class FakeAsyncClient:
    captured: dict[str, object] = {}

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, headers=None, json=None):
        FakeAsyncClient.captured = {"url": url, "headers": headers, "json": json}
        request = httpx.Request("POST", url)
        return httpx.Response(
            200,
            request=request,
            json={
                "choices": [
                    {"message": {"content": "A red square on a desk."}}
                ]
            },
        )


def test_vision_analyze_uses_configured_openrouter_model(
    client, auth_headers, monkeypatch
):
    """The live path resolves the provider accessors and POTAETO_VISION_MODEL."""
    monkeypatch.setenv("POTAETO_VISION_MODEL", "test/vision-model")
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client.app.state.providers.register(FakeOpenRouterProvider())

    raw_bytes = create_test_image_bytes(80, 80)
    res = client.post(
        "/v1/vision/analyze",
        headers=auth_headers,
        json={"image_base64": base64.b64encode(raw_bytes).decode("ascii")},
    )

    assert res.status_code == 200
    data = res.json()
    assert data["provider"] == "openrouter"
    assert data["model"] == "test/vision-model"
    assert data["description"] == "A red square on a desk."

    captured = FakeAsyncClient.captured
    assert captured["url"] == "https://openrouter.example/api/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer test-key"
    assert captured["json"]["model"] == "test/vision-model"
    content = captured["json"]["messages"][0]["content"]
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
