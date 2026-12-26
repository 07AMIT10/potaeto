"""Pinned opencode_go multimodal/text LLM client for the paper pipeline.

Mirrors :mod:`app.modules.journal.llm`'s dedicated-role doctrine, but stricter: the
paper pipeline never falls back to the chat UI selection. Any missing
provider, expired key, or invalid model slug raises :class:`PaperModelError`
with an explicit hint (check key expiration / catalog first, slug second).

``PaperLLM`` wraps either provider interface (``stream_chat`` preferred,
legacy ``generate_text`` tolerated, callable test fakes accepted) and adds:

- multimodal user messages (data-URI images; the deployed
  ``deepseek-v4.1-flash`` accepts png/jpeg/webp/gif input),
- JSON-mode requests with robust code-fence-free parsing,
- content-addressed disk caching under ``<paper>/cache/`` keyed by model,
  prompt version, prompt bytes and image digest.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from app.modules.papers.settings import DEFAULT_MODEL, DEFAULT_PROVIDER, DEFAULT_VISION_MODEL
from app.modules.papers.storage import PaperPaths, content_cache_key

logger = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)
_UNCLOSED_FENCE_RE = re.compile(r"^\s*```(?:json|JSON)?\s*", re.IGNORECASE)
_HARD_MAX_OUTPUT_TOKENS = 16384
_TRUNCATION_REASONS = frozenset({"length", "max_tokens", "max_output_tokens"})
_RETRYABLE_CODES = frozenset({"rate_limited", "timeout", "network_error", "truncated"})


class PaperModelError(RuntimeError):
    """A loud, categorised paper-model failure (never silently degraded)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.status_code = status_code

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "status_code": self.status_code,
        }


def _model_and_provider(settings: Any, role: str) -> tuple[str, str]:
    text_model = str(getattr(settings, "paper_model", "") or "").strip() or DEFAULT_MODEL
    vision_model = (
        str(getattr(settings, "paper_vision_model", "") or "").strip()
        or DEFAULT_VISION_MODEL
    )
    provider = (
        str(getattr(settings, "paper_provider", "") or "").strip() or DEFAULT_PROVIDER
    )
    return (vision_model if role == "vision" else text_model), provider


async def resolve_paper_provider(
    registry: Any,
    settings: Any,
    *,
    role: str = "text",
) -> tuple[Any, str]:
    """Resolve the pinned ``(provider, model)`` for the paper pipeline.

    Raises :class:`PaperModelError` when the provider is missing or the model
    slug is absent from its catalog; never returns a chat-selection fallback.
    """
    model, provider_name = _model_and_provider(settings, role)
    env_name = (
        "POTAETO_PAPER_VISION_MODEL" if role == "vision" else "POTAETO_PAPER_MODEL"
    )
    if registry is None:
        raise PaperModelError(
            "provider_missing",
            f"Paper pipeline provider {provider_name!r} is not configured. "
            "Set OPENCODE_API_KEY (or OPENCODE_GO_API_KEY) and "
            "POTAETO_PAPER_PROVIDER, then retry.",
        )
    provider = None
    getter = getattr(registry, "get", None)
    if callable(getter):
        try:
            provider = getter(provider_name)
        except Exception:  # noqa: BLE001 - registry shapes vary
            provider = None
    if provider is None:
        raise PaperModelError(
            "provider_missing",
            f"Paper pipeline provider {provider_name!r} is not configured. "
            "Check OPENCODE_API_KEY / POTAETO_PAPER_PROVIDER (the paper pipeline "
            "never falls back to the chat model).",
        )

    list_models = getattr(provider, "list_models", None)
    if callable(list_models):
        try:
            models = list_models()
            if inspect.isawaitable(models):
                models = await asyncio.wait_for(models, timeout=12.0)
        except TimeoutError as exc:
            raise PaperModelError(
                "probe_timeout",
                f"Provider {provider_name!r} catalog lookup timed out while "
                f"resolving {model!r}; retry shortly.",
                retryable=True,
            ) from exc
        except Exception as exc:
            raise PaperModelError(
                "probe_failed",
                f"Provider {provider_name!r} catalog lookup failed while "
                f"resolving {model!r} ({type(exc).__name__}: {exc}).",
                retryable=True,
            ) from exc
        try:
            ids = {getattr(entry, "id", None) for entry in (models or [])}
        except TypeError:
            ids = set()
        if model not in ids:
            raise PaperModelError(
                "invalid_model",
                f"{model!r} is not a valid model ID on provider "
                f"{provider_name!r}. Check that the API key is not expired and "
                "the provider catalog first, then the configured model slug "
                f"({env_name}).",
            )
    return provider, model


def _image_data_uri(image: Any) -> str:
    """Convert a Path/bytes/(mime, bytes)/data-URI into a data URI."""
    if isinstance(image, str):
        if image.startswith("data:image/"):
            return image
        path = Path(image)
        if not path.exists():
            raise PaperModelError("invalid_image", f"image file not found: {path.name}")
        data = path.read_bytes()
        suffix = path.suffix.lower()
        mime = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
        }.get(suffix)
        if mime is None:
            mime = _sniff_mime(data)
        return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    if isinstance(image, (bytes, bytearray)):
        data = bytes(image)
        return f"data:{_sniff_mime(data)};base64,{base64.b64encode(data).decode('ascii')}"
    if isinstance(image, dict) and "bytes" in image:
        data = bytes(image["bytes"])
        mime = str(image.get("mime") or _sniff_mime(data))
        return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    raise PaperModelError(
        "invalid_image", f"unsupported image input type: {type(image).__name__}"
    )


def _sniff_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _image_digest(images: list[Any] | None) -> list[str]:
    if not images:
        return []
    digests = []
    for image in images:
        uri = _image_data_uri(image)
        digests.append(hashlib.sha256(uri.encode("ascii")).hexdigest())
    return digests


def _repair_json_text(candidate: str) -> str:
    """Safely repair trailing commas and unescaped control chars inside strings."""
    out: list[str] = []
    in_string = False
    escaped = False
    length = len(candidate)
    i = 0
    while i < length:
        ch = candidate[i]
        if in_string:
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\":
                out.append(ch)
                escaped = True
            elif ch == '"':
                out.append(ch)
                in_string = False
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            elif ch == "\t":
                out.append("\\t")
            elif ord(ch) < 0x20:
                out.append(f"\\u{ord(ch):04x}")
            else:
                out.append(ch)
        else:
            if ch == '"':
                out.append(ch)
                in_string = True
            elif ch == ",":
                j = i + 1
                while j < length and candidate[j] in " \t\r\n":
                    j += 1
                if j < length and candidate[j] in "}]":
                    # Drop trailing comma before closing brace/bracket.
                    i += 1
                    continue
                out.append(ch)
            else:
                out.append(ch)
        i += 1
    return "".join(out)


def _try_decode_json(candidate: str, decoder: json.JSONDecoder) -> tuple[bool, Any]:
    try:
        return True, json.loads(candidate)
    except ValueError:
        pass
    for start, ch in enumerate(candidate):
        if ch not in "{[":
            continue
        try:
            value, _ = decoder.raw_decode(candidate[start:])
            return True, value
        except ValueError:
            continue
    return False, None


def parse_json_response(text: str) -> Any:
    """Parse a JSON object/array out of an LLM reply (with safe repair)."""
    raw = str(text or "").strip()
    if not raw:
        raise PaperModelError("invalid_json", "model returned empty JSON response")
    candidates: list[str] = []
    fence = _FENCE_RE.search(raw)
    if fence:
        candidates.append(fence.group(1).strip())
    stripped_open = _UNCLOSED_FENCE_RE.sub("", raw).strip()
    if stripped_open.endswith("```"):
        stripped_open = stripped_open[:-3].strip()
    for item in (raw, stripped_open):
        if item and item not in candidates:
            candidates.append(item)
    decoder = json.JSONDecoder()
    for candidate in candidates:
        ok, value = _try_decode_json(candidate, decoder)
        if ok:
            return value
    for candidate in candidates:
        repaired = _repair_json_text(candidate)
        if repaired != candidate:
            ok, value = _try_decode_json(repaired, decoder)
            if ok:
                return value
    raise PaperModelError(
        "invalid_json",
        "model response was not valid JSON: " + raw[:200].replace("\n", " "),
    )


def _map_provider_error(exc: Exception) -> PaperModelError:
    if isinstance(exc, PaperModelError):
        return exc
    text = str(exc)
    lower = text.lower()
    if any(
        marker in lower
        for marker in ("not a valid model", "invalid model", "model not found")
    ):
        return PaperModelError(
            "invalid_model",
            f"{text}. Check that the API key is not expired and the provider "
            "catalog first, then POTAETO_PAPER_MODEL / POTAETO_PAPER_VISION_MODEL.",
        )
    if any(marker in lower for marker in ("401", "403", "unauthorized", "expired", "api key")):
        return PaperModelError(
            "provider_auth",
            f"Provider authentication failed for the paper model: {text}. "
            "Check OPENCODE_API_KEY expiration/catalog.",
        )
    if any(marker in lower for marker in ("429", "rate limit", "too many requests")):
        return PaperModelError("rate_limited", text, retryable=True)
    if any(marker in lower for marker in ("timeout", "timed out", "network")):
        return PaperModelError("network_error", text, retryable=True)
    return PaperModelError("provider_error", text, retryable=False)


class PaperLLM:
    """Pinned paper text/vision client with JSON parsing and disk caching."""

    def __init__(
        self,
        *,
        provider: Any,
        model: str,
        vision_provider: Any | None = None,
        vision_model: str | None = None,
        timeout_sec: float = 60.0,
        max_output_tokens: int = 8192,
        reasoning_effort: str | None = "none",
        max_retries: int = 2,
        retry_base_delay_sec: float = 0.5,
    ) -> None:
        if provider is None:
            raise PaperModelError("provider_missing", "paper text provider is missing")
        self.provider = provider
        self.model = model
        self.vision_provider = vision_provider or provider
        self.vision_model = vision_model or model
        self.timeout_sec = float(timeout_sec or 60.0)
        self.max_output_tokens = int(max_output_tokens or 8192)
        self.reasoning_effort = (
            reasoning_effort.strip().lower() if isinstance(reasoning_effort, str) else None
        ) or None
        self.max_retries = max(0, min(3, int(max_retries)))
        self.retry_base_delay_sec = max(0.0, float(retry_base_delay_sec))
        self.last_finish_reason: str | None = None

    # ── low-level provider dispatch ───────────────────────────────────

    def _effective_reasoning_effort(self, reasoning_effort: str | None) -> str | None:
        if isinstance(reasoning_effort, str) and reasoning_effort.strip():
            return reasoning_effort.strip().lower()
        return self.reasoning_effort

    async def _call_provider(
        self,
        provider: Any,
        model: str,
        *,
        prompt: str,
        system: str | None = None,
        images: list[Any] | None = None,
        json_mode: bool = False,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
        reasoning_effort: str | None = None,
    ) -> str:
        from app.providers.base import (
            ChatMessage,
            ChatRequest,
            TextMessage,
            TextRequest,
        )

        requested_tokens = (
            int(max_tokens) if max_tokens is not None else self.max_output_tokens
        )
        current_limit = max(1, min(_HARD_MAX_OUTPUT_TOKENS, requested_tokens))
        image_uris = [_image_data_uri(img) for img in (images or [])]
        response_format = {"type": "json_object"} if json_mode else None
        effort = self._effective_reasoning_effort(reasoning_effort)

        async def run_once(limit: int) -> str:
            stream_chat = getattr(provider, "stream_chat", None)
            if callable(stream_chat):
                messages = []
                if system:
                    messages.append(ChatMessage(role="system", content=system))
                messages.append(
                    ChatMessage(role="user", content=prompt, images=image_uris or None)
                )
                request = ChatRequest(
                    model=model,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=limit,
                    response_format=response_format,
                    reasoning_effort=effort,
                )
                tokens: list[str] = []
                finish_reason: str | None = None
                async for event in stream_chat(request):
                    event_type = getattr(event, "type", None)
                    if event_type == "token" and getattr(event, "text", None):
                        tokens.append(str(event.text))
                    elif event_type in ("done", "stop", "finish"):
                        reason = getattr(event, "finish_reason", None) or getattr(
                            event, "stop_reason", None
                        )
                        if reason is not None:
                            finish_reason = str(reason).strip()
                    elif event_type == "error":
                        raise _map_provider_error(
                            RuntimeError(
                                f"{getattr(event, 'code', '') or ''} "
                                f"{getattr(event, 'message', '') or 'provider error'}"
                            )
                        )
                self.last_finish_reason = finish_reason
                if finish_reason and finish_reason.lower() in _TRUNCATION_REASONS:
                    logger.warning(
                        "papers: model %s truncated output (finish_reason=%s, max_tokens=%d)",
                        model,
                        finish_reason,
                        limit,
                    )
                    if json_mode:
                        raise PaperModelError(
                            "truncated",
                            f"paper model output truncated (finish_reason={finish_reason!r}, "
                            f"max_tokens={limit})",
                            retryable=True,
                        )
                return "".join(tokens)

            generate_text = getattr(provider, "generate_text", None)
            if callable(generate_text):
                if image_uris:
                    raise PaperModelError(
                        "vision_unsupported",
                        f"provider for model {model!r} does not support image input",
                    )
                msgs = []
                if system:
                    msgs.append(TextMessage(role="system", content=system))
                msgs.append(TextMessage(role="user", content=prompt))
                response = generate_text(
                    TextRequest(
                        model_key=model,
                        messages=msgs,
                        temperature=temperature,
                        max_tokens=limit,
                    )
                )
                if inspect.isawaitable(response):
                    response = await response
                reason = getattr(response, "finish_reason", None) or getattr(
                    response, "stop_reason", None
                )
                self.last_finish_reason = str(reason).strip() if reason is not None else None
                if (
                    self.last_finish_reason
                    and self.last_finish_reason.lower() in _TRUNCATION_REASONS
                ):
                    logger.warning(
                        "papers: model %s truncated output (finish_reason=%s, max_tokens=%d)",
                        model,
                        self.last_finish_reason,
                        limit,
                    )
                    if json_mode:
                        raise PaperModelError(
                            "truncated",
                            f"paper model output truncated "
                            f"(finish_reason={self.last_finish_reason!r}, max_tokens={limit})",
                            retryable=True,
                        )
                return str(getattr(response, "content", response) or "")

            chat = getattr(provider, "chat", None)
            if callable(chat):
                if image_uris:
                    raise PaperModelError(
                        "vision_unsupported",
                        f"provider for model {model!r} does not support image input",
                    )
                response = chat(f"{system}\n\n{prompt}" if system else prompt)
                if inspect.isawaitable(response):
                    response = await response
                return str(response)

            if callable(provider):
                response = provider(prompt)
                if inspect.isawaitable(response):
                    response = await response
                return str(response)
            raise PaperModelError(
                "provider_invalid", "paper provider exposes no chat interface"
            )

        last_error: PaperModelError | None = None
        for attempt in range(self.max_retries + 1):
            try:
                return await asyncio.wait_for(
                    run_once(current_limit), timeout=timeout or self.timeout_sec
                )
            except TimeoutError as exc:
                last_error = PaperModelError(
                    "timeout",
                    f"paper model call timed out after {timeout or self.timeout_sec}s",
                    retryable=True,
                )
                last_error.__cause__ = exc
            except PaperModelError as exc:
                if not exc.retryable or exc.code not in _RETRYABLE_CODES:
                    raise
                last_error = exc
            except Exception as exc:
                mapped = _map_provider_error(exc)
                if not mapped.retryable or mapped.code not in _RETRYABLE_CODES:
                    raise mapped from exc
                last_error = mapped

            if attempt >= self.max_retries:
                raise last_error
            if last_error.code == "truncated" and current_limit < _HARD_MAX_OUTPUT_TOKENS:
                current_limit = min(
                    _HARD_MAX_OUTPUT_TOKENS,
                    max(current_limit + 1024, int(current_limit * 1.5)),
                )
            delay = min(4.0, self.retry_base_delay_sec * (2**attempt))
            if delay > 0:
                await asyncio.sleep(delay)
        raise last_error or PaperModelError("provider_error", "paper model call failed")

    # ── public API ────────────────────────────────────────────────────

    async def complete_text(
        self,
        prompt: str,
        *,
        system: str | None = None,
        images: list[Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
        reasoning_effort: str | None = None,
    ) -> str:
        if images:
            return await self._call_provider(
                self.vision_provider,
                self.vision_model,
                prompt=prompt,
                system=system,
                images=images,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=timeout,
                reasoning_effort=reasoning_effort,
            )
        return await self._call_provider(
            self.provider,
            self.model,
            prompt=prompt,
            system=system,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            reasoning_effort=reasoning_effort,
        )

    async def complete_json(
        self,
        prompt: str,
        *,
        system: str | None = None,
        images: list[Any] | None = None,
        temperature: float | None = 0.0,
        max_tokens: int | None = None,
        timeout: float | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        text = await self._call_provider(
            self.vision_provider if images else self.provider,
            self.vision_model if images else self.model,
            prompt=prompt,
            system=system,
            images=images,
            json_mode=True,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            reasoning_effort=reasoning_effort,
        )
        parsed = parse_json_response(text)
        if isinstance(parsed, list):
            return {"items": parsed}
        if not isinstance(parsed, dict):
            return {"value": parsed}
        return parsed

    async def vision_text(
        self,
        prompt: str,
        images: list[Any],
        *,
        system: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
        reasoning_effort: str | None = None,
    ) -> str:
        if not images:
            raise PaperModelError("missing_image", "vision call requires at least one image")
        return await self._call_provider(
            self.vision_provider,
            self.vision_model,
            prompt=prompt,
            system=system,
            images=images,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            reasoning_effort=reasoning_effort,
        )

    async def vision_json(
        self,
        prompt: str,
        images: list[Any],
        *,
        system: str | None = None,
        temperature: float | None = 0.0,
        max_tokens: int | None = None,
        timeout: float | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        if not images:
            raise PaperModelError("missing_image", "vision call requires at least one image")
        text = await self._call_provider(
            self.vision_provider,
            self.vision_model,
            prompt=prompt,
            system=system,
            images=images,
            json_mode=True,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            reasoning_effort=reasoning_effort,
        )
        parsed = parse_json_response(text)
        if isinstance(parsed, list):
            return {"items": parsed}
        if not isinstance(parsed, dict):
            return {"value": parsed}
        return parsed

    # ── content-addressed disk cache helpers ──────────────────────────

    def _cache_key(
        self,
        *,
        prompt: str,
        system: str | None,
        images: list[Any] | None,
        tag: str,
        extra: Any,
        temperature: float | None = None,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
    ) -> str:
        image_digests = _image_digest(images)
        effort = self._effective_reasoning_effort(reasoning_effort)
        effective_max_tokens = (
            max(1, min(_HARD_MAX_OUTPUT_TOKENS, int(max_tokens)))
            if max_tokens is not None
            else max(1, min(_HARD_MAX_OUTPUT_TOKENS, self.max_output_tokens))
        )
        return content_cache_key(
            "papers-llm-v2",
            self.vision_model if images else self.model,
            effort or "default",
            temperature if temperature is not None else "default",
            effective_max_tokens,
            tag,
            extra,
            system or "",
            prompt,
            image_digests,
        )

    async def cached_json(
        self,
        prompt: str,
        *,
        cache: PaperPaths | None = None,
        paper_id: str | None = None,
        cache_tag: str = "",
        cache_extra: Any = None,
        system: str | None = None,
        images: list[Any] | None = None,
        temperature: float | None = 0.0,
        max_tokens: int | None = None,
        timeout: float | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        """Return cached JSON for the same prompt/model/image, or call and store."""
        key = self._cache_key(
            prompt=prompt,
            system=system,
            images=images,
            tag=cache_tag,
            extra=cache_extra,
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
        )
        if cache is not None and paper_id:
            hit = cache.read_cache(paper_id, key)
            if isinstance(hit, dict) and hit.get("__cached__"):
                value = hit.get("value")
                if isinstance(value, dict) and value:
                    return value
        value = await self.complete_json(
            prompt,
            system=system,
            images=images,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            reasoning_effort=reasoning_effort,
        )
        if (
            cache is not None
            and paper_id
            and isinstance(value, dict)
            and bool(value)
        ):
            try:
                json.dumps(value)
                cache.write_cache(
                    paper_id, key, {"__cached__": True, "value": value}
                )
            except (OSError, TypeError, ValueError):
                logger.debug("papers: cache write failed for %s", key[:12])
        return value

    async def probe(self) -> dict[str, Any]:
        started = time.monotonic()
        await self.complete_text(
            "Reply with exactly: OK", max_tokens=8, temperature=0.0, timeout=20.0
        )
        return {
            "ok": True,
            "model": self.model,
            "vision_model": self.vision_model,
            "latency_ms": int((time.monotonic() - started) * 1000),
        }


async def build_paper_llm(
    settings: Any,
    registry: Any,
    *,
    probe: bool = False,
) -> PaperLLM:
    """Resolve both pinned roles through the provider registry (loudly)."""
    text_provider, text_model = await resolve_paper_provider(
        registry, settings, role="text"
    )
    vision_model_cfg, _ = _model_and_provider(settings, "vision")
    if vision_model_cfg == text_model:
        vision_provider, vision_model = text_provider, text_model
    else:
        vision_provider, vision_model = await resolve_paper_provider(
            registry, settings, role="vision"
        )
    llm = PaperLLM(
        provider=text_provider,
        model=text_model,
        vision_provider=vision_provider,
        vision_model=vision_model,
        timeout_sec=float(getattr(settings, "paper_llm_timeout_sec", 60.0) or 60.0),
        max_output_tokens=int(
            getattr(settings, "paper_max_output_tokens", 8192) or 8192
        ),
        reasoning_effort=str(
            getattr(settings, "paper_reasoning_effort", "none") or "none"
        ),
    )
    if probe:
        await llm.probe()
    return llm


async def probe_paper_llm(llm: PaperLLM) -> dict[str, Any]:
    return await llm.probe()


__all__ = [
    "PaperLLM",
    "PaperModelError",
    "build_paper_llm",
    "parse_json_response",
    "probe_paper_llm",
    "resolve_paper_provider",
]
