"""Multimodal Vision and Sensor-Augmented Multimodal Prompting (SAMP) API.

Provides POST /v1/vision/analyze:
- Accepts multipart/form-data or application/json payloads.
- Validates dimensions and downsamples to max 1024x1024 (default 768x768).
- Retrieves real-time hardware telemetry from ArduinoBridge for SAMP context binding.
- Routes to a vision-capable provider (OpenRouter OpenAI vision, optional Gemini).
- Returns a clear 503 when no vision provider is configured; the canned mock is
  only available behind the explicit ``POTAETO_VISION_MOCK`` test flag.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import warnings
from collections.abc import AsyncIterator
from io import BytesIO
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from PIL import Image
from pydantic import BaseModel
from starlette.datastructures import FormData

from app.auth.dependencies import AuthContext, require_device
from app.modules.hardware.unified_bridge import get_unified_bridge

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/vision", tags=["vision"])

MAX_ALLOWED_DIMENSION = 1024
MIN_ALLOWED_DIMENSION = 64
DEFAULT_TARGET_DIMENSION = 768

#: Hard cap on the raw HTTP request body (JSON base64 or multipart upload).
MAX_REQUEST_BYTES = 8 * 1024 * 1024
#: Hard cap on decoded image pixels, checked from the header before decoding.
#: 50 MP accepts a full-resolution 8000x6000 (48 MP) phone photo while still
#: refusing anything larger before the core allocates a decode buffer.
MAX_IMAGE_PIXELS = 50_000_000

#: The free, vision-capable OpenRouter model used when ``POTAETO_VISION_MODEL``
#: is unset. Discovered from ``GET https://openrouter.ai/api/v1/models``.
DEFAULT_VISION_MODEL = "nvidia/nemotron-3.5-super-vl:free"

# Let Pillow refuse decompression bombs. The explicit header-size check below
# rejects anything above ``MAX_IMAGE_PIXELS`` before pixels are decoded; Pillow
# itself only hard-fails above twice that, so the explicit check is the guard.
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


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


def clamp_dimension(value: int) -> int:
    """Clamp a validated dimension into the supported 64–1024 range."""
    return min(max(value, MIN_ALLOWED_DIMENSION), MAX_ALLOWED_DIMENSION)


def parse_max_dimension(value: Any, *, form_value: bool = False) -> int:
    """Validate ``max_dimension`` strictly and return the clamped target.

    JSON sends real numbers; multipart sends strings. Anything else (``None``,
    booleans, floats, arbitrary strings) is a 400 instead of a 500.
    """
    if form_value and isinstance(value, str):
        stripped = value.strip()
        if not stripped or not stripped.lstrip("+-").isdigit():
            raise HTTPException(
                status_code=400,
                detail="max_dimension must be an integer between 64 and 1024",
            )
        parsed = int(stripped)
    elif isinstance(value, bool) or not isinstance(value, int):
        raise HTTPException(
            status_code=400,
            detail="max_dimension must be an integer between 64 and 1024",
        )
    else:
        parsed = value
    return clamp_dimension(parsed)


def parse_include_telemetry(value: Any, *, form_value: bool = False) -> bool:
    """Validate ``include_telemetry`` strictly.

    JSON must send a real boolean (the string ``"false"`` is truthy and used to
    leak telemetry into SAMP prompts). Multipart fields are strings, so accept
    only the unambiguous boolean spellings.
    """
    if isinstance(value, bool):
        return value
    if form_value and isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    raise HTTPException(
        status_code=400,
        detail="include_telemetry must be a boolean",
    )


def _open_image_header(raw_bytes: bytes) -> Image.Image:
    """Open an image and read its header, without decoding pixels.

    ``Image.open`` only parses the container, so this is safe for 48 MP inputs.
    Images above ``MAX_IMAGE_PIXELS`` are left to the explicit caller check;
    Pillow's own warning would fire for 50-100 MP inputs that we deliberately
    handle ourselves.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        return Image.open(BytesIO(raw_bytes))


def _draft_to_target(img: Image.Image, target: int) -> None:
    """Ask JPEG decoders for a DCT-scaled decode no smaller than ``target``.

    A 48 MP JPEG is 144 MB as raw RGB. ``draft`` lets libjpeg decode at 1/2,
    1/4, or 1/8 scale, so the full-resolution buffer never materializes. The
    chosen scale always keeps both sides >= ``target``, so the subsequent
    ``thumbnail`` still produces the exact same output dimensions.
    """
    if getattr(img, "format", None) != "JPEG":
        return
    try:
        img.draft("RGB", (target, target))
    except Exception:  # draft is an optimisation, never a failure
        logger.debug("JPEG draft downscale unavailable", exc_info=True)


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

    if len(raw_bytes) > MAX_REQUEST_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Image payload exceeds the {MAX_REQUEST_BYTES} byte limit",
        )

    try:
        img = _open_image_header(raw_bytes)
        orig_w, orig_h = img.size
    except Image.DecompressionBombError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Image exceeds the {MAX_IMAGE_PIXELS} pixel limit",
        ) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid image format: {exc}") from exc

    if orig_w * orig_h > MAX_IMAGE_PIXELS:
        raise HTTPException(
            status_code=400,
            detail=f"Image exceeds the {MAX_IMAGE_PIXELS} pixel limit",
        )

    try:
        img.verify()
        # verify() invalidates file pointer; reopen for processing
        img = _open_image_header(raw_bytes)
    except Image.DecompressionBombError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Image exceeds the {MAX_IMAGE_PIXELS} pixel limit",
        ) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid image format: {exc}") from exc

    clamped_target = clamp_dimension(target_dimension)

    # Downsample if exceeds target. The draft keeps the decode buffer small for
    # large JPEGs; thumbnail() still lands on the requested dimensions.
    if max(orig_w, orig_h) > clamped_target:
        _draft_to_target(img, clamped_target)
        try:
            img.thumbnail((clamped_target, clamped_target), Image.Resampling.LANCZOS)
        except Image.DecompressionBombError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Image exceeds the {MAX_IMAGE_PIXELS} pixel limit",
            ) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid image format: {exc}") from exc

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


def _decode_base64_image(value: str, *, detail: str) -> bytes:
    b64_str = value
    if "," in b64_str:
        b64_str = b64_str.split(",", 1)[1]
    try:
        return base64.b64decode(b64_str)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=detail) from exc


async def _read_limited_body(request: Request) -> bytes:
    """Read the request body, rejecting anything above ``MAX_REQUEST_BYTES``.

    The body is accumulated in bounded chunks instead of ``request.body()`` so a
    chunked upload without a ``Content-Length`` cannot grow the core's buffer
    past the cap. The stream is consumed exactly once; multipart parsing replays
    the bytes we already hold (see ``_parse_multipart_form``).
    """
    declared = request.headers.get("content-length")
    if declared:
        try:
            declared_bytes = int(declared)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc
        if declared_bytes > MAX_REQUEST_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Request body exceeds the {MAX_REQUEST_BYTES} byte limit",
            )

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_REQUEST_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Request body exceeds the {MAX_REQUEST_BYTES} byte limit",
            )
    return bytes(body)


async def _parse_multipart_form(request: Request, body: bytes) -> FormData:
    """Parse an already-read multipart body exactly once.

    ``request.form()`` would replay Starlette's cached body, which duplicates
    the whole upload in memory. Feeding the parser the bytes we already hold
    keeps one copy of the (max 8 MB) body; file parts above 1 MB spool to a
    temporary file, so a 48 MP JPEG never sits in memory twice.
    """
    from starlette.formparsers import MultiPartException, MultiPartParser

    async def _iter_body() -> AsyncIterator[bytes]:
        yield body
        yield b""

    parser = MultiPartParser(request.headers, _iter_body())
    try:
        return await parser.parse()
    except MultiPartException as exc:
        raise HTTPException(status_code=400, detail=f"Invalid form payload: {exc}") from exc


def _mock_vision_enabled(request: Request) -> bool:
    settings = getattr(request.app.state, "settings", None)
    if bool(getattr(settings, "vision_mock", False)):
        return True
    return os.environ.get("POTAETO_VISION_MOCK", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _vision_model(request: Request) -> str:
    settings = getattr(request.app.state, "settings", None)
    configured = (getattr(settings, "vision_model", "") or "").strip()
    if not configured:
        configured = os.environ.get("POTAETO_VISION_MODEL", "").strip()
    return configured or DEFAULT_VISION_MODEL


def _get_provider(request: Request, name: str) -> Any | None:
    providers = getattr(request.app.state, "providers", None)
    if providers is None:
        return None
    getter = getattr(providers, "get", None)
    if callable(getter):
        return getter(name)
    if isinstance(providers, dict):  # defensive: older app factory shapes
        return providers.get(name)
    return None


def _provider_header_accessor(provider: Any) -> dict[str, str]:
    """Return auth/default headers using the provider's real accessors."""
    headers_fn = getattr(provider, "_headers", None)
    if callable(headers_fn):
        return dict(headers_fn())
    api_key = getattr(provider, "api_key", None) or getattr(provider, "_api_key", "")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    default_headers = (
        getattr(provider, "default_headers", None)
        or getattr(provider, "_default_headers", None)
        or {}
    )
    headers.update(default_headers)
    return headers


def _provider_base_url(provider: Any) -> str:
    base_url = getattr(provider, "base_url", None) or getattr(provider, "_base_url", "")
    return str(base_url).rstrip("/")


async def _analyze_with_openrouter(
    provider: Any,
    *,
    model: str,
    prompt: str,
    mime_type: str,
    proc_b64: str,
) -> str:
    """Call an OpenRouter-compatible vision endpoint and return its text."""
    import httpx

    base_url = _provider_base_url(provider)
    if not base_url:
        raise HTTPException(
            status_code=503,
            detail="Vision provider is misconfigured: missing base URL",
        )

    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_type};base64,{proc_b64}"},
                    },
                ],
            }
        ],
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as http_client:
            resp = await http_client.post(
                f"{base_url}/chat/completions",
                headers=_provider_header_accessor(provider),
                json=payload,
            )
    except httpx.HTTPError as exc:
        logger.warning("Vision provider request failed (%s)", exc)
        raise HTTPException(
            status_code=502,
            detail=f"Vision provider request failed: {exc}",
        ) from exc

    if resp.status_code != 200:
        logger.warning(
            "Vision provider returned HTTP %d: %s", resp.status_code, resp.text
        )
        raise HTTPException(
            status_code=502,
            detail=f"Vision provider returned HTTP {resp.status_code}",
        )

    try:
        body = resp.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=502,
            detail="Vision provider returned an invalid JSON response",
        ) from exc

    choices = body.get("choices") or []
    content = ""
    if choices:
        content = (choices[0].get("message") or {}).get("content") or ""
    if not isinstance(content, str) or not content.strip():
        raise HTTPException(
            status_code=502,
            detail="Vision provider returned an empty analysis",
        )
    return content


@router.post("/analyze", response_model=VisionAnalyzeResponse)
async def analyze_image(
    request: Request,
    _ctx: Annotated[AuthContext, Depends(require_device)],
) -> VisionAnalyzeResponse:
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

    raw_body = await _read_limited_body(request)

    if "multipart/form-data" in content_type:
        # The body was already read (and capped) above, so the form parser is
        # fed those bytes instead of re-reading the request. File parts larger
        # than 1 MB spool to disk and the 8 MB cap bounds the whole body, so
        # the multipart route is safe as the primary upload path. Close the
        # form before the (slow) provider call so the spool is released
        # promptly.
        try:
            form = await _parse_multipart_form(request, raw_body)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid form payload: {exc}") from exc

        try:
            file_item = form.get("file") or form.get("image")
            if file_item and hasattr(file_item, "read"):
                raw_bytes = await file_item.read()
                if len(raw_bytes) > MAX_REQUEST_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Image payload exceeds the {MAX_REQUEST_BYTES} byte limit",
                    )
            elif "image_base64" in form:
                raw_bytes = _decode_base64_image(
                    str(form["image_base64"]),
                    detail="Invalid base64 encoding in form",
                )
            else:
                raise HTTPException(
                    status_code=400,
                    detail="Missing 'file', 'image', or 'image_base64' in form body",
                )

            if "prompt" in form and form["prompt"]:
                prompt_value = form["prompt"]
                if not isinstance(prompt_value, str):
                    raise HTTPException(status_code=400, detail="prompt must be a string")
                prompt = prompt_value
            if "include_telemetry" in form:
                include_telemetry = parse_include_telemetry(
                    form["include_telemetry"], form_value=True
                )
            if "max_dimension" in form:
                max_dimension = parse_max_dimension(form["max_dimension"], form_value=True)
        finally:
            await form.close()
    else:
        try:
            body = json.loads(raw_body) if raw_body else None
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON request body: {exc}") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")

        b64_str = body.get("image_base64", "")
        if not b64_str or not isinstance(b64_str, str):
            raise HTTPException(status_code=400, detail="Missing 'image_base64' in JSON body")
        raw_bytes = _decode_base64_image(
            b64_str,
            detail="Invalid base64 payload",
        )

        if "prompt" in body:
            if not isinstance(body["prompt"], str):
                raise HTTPException(status_code=400, detail="prompt must be a string")
            prompt = body["prompt"]
        if "include_telemetry" in body:
            include_telemetry = parse_include_telemetry(body["include_telemetry"])
        if "max_dimension" in body:
            max_dimension = parse_max_dimension(body["max_dimension"])

    # Process and downsample image
    proc_bytes, mime_type, orig_w, orig_h, proc_w, proc_h = process_and_downsample_image(
        raw_bytes, target_dimension=max_dimension
    )
    proc_b64 = base64.b64encode(proc_bytes).decode("ascii")

    # Fetch hardware telemetry only when SAMP is requested.
    telemetry_data: dict[str, Any] = {}
    if include_telemetry:
        bridge = get_unified_bridge()
        if not bridge or not bridge.latest_telemetry:
            bridge = getattr(request.app.state, "arduino_bridge", None) or bridge
        if bridge:
            telemetry_data = dict(bridge.latest_telemetry or {})

    samp_block = build_samp_context(telemetry_data) if (include_telemetry and telemetry_data) else ""
    augmented_prompt = f"{prompt}\n\nContext:\n{samp_block}" if samp_block else prompt

    vision_model = _vision_model(request)
    description = ""
    chosen_provider_name = ""
    failure: HTTPException | None = None

    # OpenRouter is the registered vision-capable provider in production.
    openrouter_provider = _get_provider(request, "openrouter")
    if openrouter_provider is not None:
        try:
            description = await _analyze_with_openrouter(
                openrouter_provider,
                model=vision_model,
                prompt=augmented_prompt,
                mime_type=mime_type,
                proc_b64=proc_b64,
            )
            chosen_provider_name = "openrouter"
        except HTTPException as exc:
            failure = exc

    # Optional Gemini provider if one is registered on a custom app state.
    if not description:
        gemini_provider = _get_provider(request, "gemini")
        if gemini_provider is not None and getattr(gemini_provider, "_client", None):
            try:
                from google.genai import types as genai_types

                client = gemini_provider._client
                part = genai_types.Part.from_bytes(data=proc_bytes, mime_type=mime_type)
                gemini_model = vision_model if "gemini" in vision_model else "gemini-2.5-flash"
                res = client.models.generate_content(
                    model=gemini_model,
                    contents=[part, augmented_prompt],
                )
                description = getattr(res, "text", "") or ""
                if description:
                    chosen_provider_name = "gemini"
                    vision_model = gemini_model
            except Exception as exc:  # noqa: BLE001 - provider failure is non-fatal
                logger.warning("Gemini multimodal analysis failed (%s)", exc)

    # Explicit test-only mock. Production never invents an analysis.
    if not description and _mock_vision_enabled(request):
        chosen_provider_name = "mock-vision"
        samp_line = ""
        if include_telemetry and telemetry_data:
            samp_line = (
                " SAMP: Sensors: "
                f"{telemetry_data.get('temp', 22.5)}°C, "
                f"{telemetry_data.get('light', 300)} lux."
            )
        description = (
            f"[Vision Analysis] Identified image ({proc_w}x{proc_h}, {mime_type}). "
            f"Prompt: {prompt}.{samp_line}"
        )

    if not description:
        if failure is not None:
            raise failure
        raise HTTPException(
            status_code=503,
            detail=(
                "Vision analysis is not configured: no vision-capable provider. "
                "Configure OPENROUTER_API_KEY and POTAETO_VISION_MODEL."
            ),
        )

    return VisionAnalyzeResponse(
        ok=True,
        description=description,
        telemetry=telemetry_data if include_telemetry and telemetry_data else None,
        provider=chosen_provider_name,
        model=vision_model,
        dimensions=VisionDimensions(
            original_width=orig_w,
            original_height=orig_h,
            processed_width=proc_w,
            processed_height=proc_h,
        ),
    )
