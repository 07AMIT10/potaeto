"""Multimodal Vision and Sensor-Augmented Multimodal Prompting (SAMP) API.

Provides POST /v1/vision/analyze:
- Accepts multipart/form-data or application/json payloads.
- Validates dimensions and downsamples to max 1024x1024 (default 768x768).
- Retrieves real-time hardware telemetry from ArduinoBridge for SAMP context binding.
- Routes to active provider (Gemini multimodal part, OpenRouter OpenAI vision, or local mock).
"""

from __future__ import annotations

import base64
import logging
from io import BytesIO
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from PIL import Image

from app.hardware.unified_bridge import get_unified_bridge

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/vision", tags=["vision"])

MAX_ALLOWED_DIMENSION = 1024
DEFAULT_TARGET_DIMENSION = 768


class VisionDimensions(BaseModel):
    original_width: int
    original_height: int
    processed_width: int
    processed_height: int


class VisionAnalyzeResponse(BaseModel):
    ok: bool = True
    description: str
    telemetry: dict[str, Any] | None = None
    provider: str
    model: str
    dimensions: VisionDimensions


def build_samp_context(telemetry: dict[str, Any]) -> str:
    """Format Arduino telemetry into a Sensor-Augmented Multimodal Prompt (SAMP) block."""
    if not telemetry:
        return "[Sensor Telemetry: No active hardware sensors detected]"

    parts = ["[Sensor Telemetry (SAMP)]"]
    temp = (
        telemetry.get("temp")
        if telemetry.get("temp") is not None
        else telemetry.get("tempC", telemetry.get("temperature"))
    )
    if temp is not None:
        parts.append(
            f"- Temperature: {temp:.1f}°C"
            if isinstance(temp, (int, float))
            else f"- Temperature: {temp}°C"
        )

    hum = telemetry.get("hum") if telemetry.get("hum") is not None else telemetry.get("humidity")
    if hum is not None:
        parts.append(
            f"- Humidity: {hum:.1f}%"
            if isinstance(hum, (int, float))
            else f"- Humidity: {hum}%"
        )

    press = telemetry.get("press") if telemetry.get("press") is not None else telemetry.get("pressure")
    if press is not None:
        parts.append(
            f"- Barometric Pressure: {press:.1f} hPa"
            if isinstance(press, (int, float))
            else f"- Barometric Pressure: {press} hPa"
        )

    light = telemetry.get("light") if telemetry.get("light") is not None else telemetry.get("lux")
    if light is not None:
        parts.append(f"- Ambient Light: {light} lux")

    sound = telemetry.get("sound")
    if sound is not None:
        parts.append(f"- Sound Level: {sound} dB")

    prox = telemetry.get("proximity")
    if prox is not None:
        parts.append(f"- Proximity: {prox}")

    color_hex = telemetry.get("color_hex")
    color_name = telemetry.get("color_name")
    if color_hex or color_name:
        parts.append(f"- Surface Color: {color_name or ''} ({color_hex or ''})".strip())

    robot_state = telemetry.get("robot_state")
    if robot_state:
        parts.append(f"- Robot/Mascot State: {robot_state}")

    accel = telemetry.get("accelerometer") or telemetry.get("accel")
    if accel and isinstance(accel, (list, tuple)) and len(accel) >= 3:
        try:
            parts.append(f"- Accelerometer: x={float(accel[0]):.2f}, y={float(accel[1]):.2f}, z={float(accel[2]):.2f}")
        except (ValueError, TypeError):
            parts.append(f"- Accelerometer: {accel}")

    return "\n".join(parts)


def process_and_downsample_image(
    raw_bytes: bytes,
    target_dimension: int = DEFAULT_TARGET_DIMENSION,
) -> tuple[bytes, str, int, int, int, int]:
    """Validate, orient, and downsample image maintaining aspect ratio.

    Returns:
        (processed_bytes, mime_type, orig_w, orig_h, proc_w, proc_h)
    """
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty image payload provided")

    try:
        img = Image.open(BytesIO(raw_bytes))
        img.verify()
        # verify() invalidates file pointer; reopen for processing
        img = Image.open(BytesIO(raw_bytes))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid image format: {exc}") from exc

    orig_w, orig_h = img.size
    clamped_target = min(max(target_dimension, 64), MAX_ALLOWED_DIMENSION)

    # Downsample if exceeds target
    if max(orig_w, orig_h) > clamped_target:
        img.thumbnail((clamped_target, clamped_target), Image.Resampling.LANCZOS)

    proc_w, proc_h = img.size

    # Convert to RGB JPEG for standard transmission
    buf = BytesIO()
    if img.mode in ("RGBA", "LA", "P"):
        rgb = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "RGBA":
            rgb.paste(img, mask=img.split()[3])
        elif img.mode == "LA":
            rgb.paste(img, mask=img.split()[1])
        else:
            rgb.paste(img.convert("RGB"))
        rgb.save(buf, format="JPEG", quality=85)
    else:
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.save(buf, format="JPEG", quality=85)

    processed_bytes = buf.getvalue()
    return processed_bytes, "image/jpeg", orig_w, orig_h, proc_w, proc_h


@router.post("/analyze", response_model=VisionAnalyzeResponse)
async def analyze_image(request: Request) -> VisionAnalyzeResponse:
    """Analyze image with Sensor-Augmented Multimodal Prompting (SAMP).

    Accepts:
    - multipart/form-data with 'file' or 'image' file upload and optional 'prompt', 'include_telemetry'
    - application/json with 'image_base64' and optional 'prompt', 'include_telemetry'
    """
    content_type = request.headers.get("content-type", "").lower()
    raw_bytes: bytes = b""
    prompt: str = "Describe what you see in detail."
    include_telemetry: bool = True
    max_dimension: int = DEFAULT_TARGET_DIMENSION

    if "multipart/form-data" in content_type:
        form = await request.form()
        file_item = form.get("file") or form.get("image")
        if file_item and hasattr(file_item, "read"):
            raw_bytes = await file_item.read()
        elif "image_base64" in form:
            b64_str = str(form["image_base64"])
            if "," in b64_str:
                b64_str = b64_str.split(",", 1)[1]
            try:
                raw_bytes = base64.b64decode(b64_str)
            except Exception as exc:
                raise HTTPException(status_code=400, detail="Invalid base64 encoding in form") from exc

        if "prompt" in form and form["prompt"]:
            prompt = str(form["prompt"])
        if "include_telemetry" in form:
            val = form["include_telemetry"]
            if isinstance(val, str):
                include_telemetry = val.lower() in ("true", "1", "yes")
            else:
                include_telemetry = bool(val)
        if "max_dimension" in form:
            try:
                max_dimension = int(form["max_dimension"])  # type: ignore[arg-type]
            except (ValueError, TypeError):
                max_dimension = DEFAULT_TARGET_DIMENSION
    else:
        # Assume JSON
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON request body: {exc}") from exc

        b64_str = body.get("image_base64", "")
        if not b64_str:
            raise HTTPException(status_code=400, detail="Missing 'image_base64' in JSON body")

        if "," in b64_str:
            b64_str = b64_str.split(",", 1)[1]

        try:
            raw_bytes = base64.b64decode(b64_str)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid base64 payload: {exc}") from exc

        prompt = body.get("prompt", prompt)
        include_telemetry = body.get("include_telemetry", include_telemetry)
        max_dimension = body.get("max_dimension", max_dimension)

    # Process and downsample image
    proc_bytes, mime_type, orig_w, orig_h, proc_w, proc_h = process_and_downsample_image(
        raw_bytes, target_dimension=max_dimension
    )
    proc_b64 = base64.b64encode(proc_bytes).decode("ascii")

    # Fetch hardware telemetry for SAMP
    telemetry_data: dict[str, Any] = {}
    bridge = get_unified_bridge()
    if not bridge or not bridge.latest_telemetry:
        bridge = getattr(request.app.state, "arduino_bridge", None) or bridge
    if bridge:
        telemetry_data = bridge.latest_telemetry

    samp_block = build_samp_context(telemetry_data) if (include_telemetry and telemetry_data) else ""
    augmented_prompt = f"{prompt}\n\nContext:\n{samp_block}" if samp_block else prompt

    # Provider routing
    state = request.app.state
    providers = getattr(state, "providers", None)
    active_model = getattr(state, "model", "") or "gemini-2.5-flash"
    chosen_provider_name = "mock"
    description: str = ""

    # Check for Gemini provider
    gemini_provider = providers.get("gemini") if providers else None
    openrouter_provider = providers.get("openrouter") if providers else None

    if gemini_provider and getattr(gemini_provider, "_client", None):
        try:
            from google.genai import types as genai_types

            client = gemini_provider._client
            part = genai_types.Part.from_bytes(data=proc_bytes, mime_type=mime_type)
            res = client.models.generate_content(
                model=active_model if "gemini" in active_model else "gemini-2.5-flash",
                contents=[part, augmented_prompt],
            )
            description = getattr(res, "text", "") or ""
            chosen_provider_name = "gemini"
        except Exception as exc:
            logger.warning("Gemini multimodal analysis failed (%s); trying fallback", exc)

    # Check OpenRouter provider if Gemini didn't answer
    if not description and openrouter_provider and getattr(openrouter_provider, "api_key", None):
        try:
            import httpx

            url = f"{openrouter_provider.base_url.rstrip('/')}/chat/completions"
            headers = {
                "Authorization": f"Bearer {openrouter_provider.api_key}",
                "Content-Type": "application/json",
                **openrouter_provider.default_headers,
            }
            payload = {
                "model": active_model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": augmented_prompt},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:{mime_type};base64,{proc_b64}"
                                },
                            },
                        ],
                    }
                ],
            }
            async with httpx.AsyncClient(timeout=30.0) as http_client:
                resp = await http_client.post(url, headers=headers, json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    choices = data.get("choices", [])
                    if choices:
                        msg = choices[0].get("message", {})
                        description = msg.get("content", "")
                        chosen_provider_name = "openrouter"
                else:
                    logger.warning("OpenRouter vision request returned HTTP %d: %s", resp.status_code, resp.text)
        except Exception as exc:
            logger.warning("OpenRouter vision analysis failed (%s); falling back to mock", exc)

    # Local mock / testing fallback if no live external provider responded
    if not description:
        chosen_provider_name = "mock-vision"
        telemetry_summary = (
            f"Sensors: {telemetry_data.get('temp', 22.5)}°C, {telemetry_data.get('light', 300)} lux"
            if telemetry_data
            else "No sensor telemetry"
        )
        description = (
            f"[Vision Analysis] Identified image ({proc_w}x{proc_h}, {mime_type}). "
            f"Prompt: {prompt}. SAMP: {telemetry_summary}."
        )

    return VisionAnalyzeResponse(
        ok=True,
        description=description,
        telemetry=telemetry_data if include_telemetry else None,
        provider=chosen_provider_name,
        model=active_model,
        dimensions=VisionDimensions(
            original_width=orig_w,
            original_height=orig_h,
            processed_width=proc_w,
            processed_height=proc_h,
        ),
    )
