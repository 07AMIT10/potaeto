"""One-shot text completion over an injected provider.

``complete_text`` mirrors ``LlmStep.execute`` dispatch order exactly
(``app/workflows/steps.py``): ``generate_text`` -> ``stream_chat`` ->
``chat`` -> callable. The provider is always injected by the caller;
this module never constructs one.

Model resolution differs from ``LlmStep`` only because there is no
workflow engine here: an explicit ``model=`` wins, then the provider's
``default_model`` / ``model`` / ``model_key`` attributes, then the
placeholder ``"default"``. The placeholder is only reached by direct
callers whose provider does not need (or does not expose) a model name;
a real provider that rejects it surfaces as a normal provider error for
the caller to record.

Journal calls must never forward the stored chat selection (engine
model/provider): that model may not exist on the journal provider
(deploy Finding 1, ``iceman-contributor-free is not a valid model
ID``). :func:`resolve_journal_provider` forces the dedicated journal
model/provider from settings through the provider registry instead.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any

logger = logging.getLogger(__name__)

#: Defaults mirroring ``Settings.journal_model`` / ``journal_provider`` in
#: ``app/config.py`` (kept in sync; settings always win when present).
DEFAULT_JOURNAL_MODEL = "muse-ember-1.1"
DEFAULT_JOURNAL_PROVIDER = "opencode_go"

__all__ = [
    "DEFAULT_JOURNAL_MODEL",
    "DEFAULT_JOURNAL_PROVIDER",
    "complete_text",
    "resolve_journal_provider",
]


def _resolve_model(provider: Any, model: str | None) -> str:
    for candidate in (
        model,
        getattr(provider, "default_model", None),
        getattr(provider, "model", None),
        getattr(provider, "model_key", None),
    ):
        if candidate and isinstance(candidate, str):
            return candidate
    return "default"


def _journal_model_and_provider(settings: Any) -> tuple[str, str]:
    """Journal ``(model, provider_name)`` from settings, with safe defaults.

    ``settings=None`` loads the ambient ``get_settings()`` (which already
    applies the ``POTAETO_JOURNAL_MODEL`` / ``POTAETO_JOURNAL_PROVIDER``
    env overrides and defaults); an injected settings object missing the
    fields falls back to the same defaults.
    """
    if settings is None:
        try:
            from app.config import get_settings

            settings = get_settings()
        except Exception:  # noqa: BLE001 - defaults below remain usable
            settings = None
    model = str(getattr(settings, "journal_model", "") or "").strip()
    provider = str(getattr(settings, "journal_provider", "") or "").strip()
    return model or DEFAULT_JOURNAL_MODEL, provider or DEFAULT_JOURNAL_PROVIDER


def _normalize_choices(raw: Any) -> list[Any]:
    """Coerce a registry ``select`` result into ``ProviderChoice`` items.

    Real registries return ``ProviderChoice`` objects; tolerate bare
    providers too so test fakes in either shape resolve through
    ``build_provider`` unchanged.
    """
    if raw is None:
        return []
    items = list(raw) if isinstance(raw, (list, tuple)) else [raw]
    choices: list[Any] = []
    for item in items:
        if item is None:
            continue
        if hasattr(item, "provider"):
            choices.append(item)
        else:
            from app.providers.registry import ProviderChoice

            choices.append(ProviderChoice(item))
    return choices


async def resolve_journal_provider(
    registry: Any,
    settings: Any,
    fallback_provider: Any,
    fallback_model: Any = None,
) -> tuple[Any, str]:
    """Resolve ``(provider, model)`` for journal LLM calls.

    The model is always the configured journal model
    (``settings.journal_model``, default ``muse-ember-1.1``) — never
    ``fallback_model`` (the engine/chat selection, which the journal
    provider may reject). ``fallback_model`` is accepted only so call
    sites can pass the engine pair symmetrically; it is never forwarded.

    With a real registry (``select``/``names`` present), the journal pair
    is resolved via ``app.model_selection.select_providers`` +
    ``build_provider`` so catalog/failover ordering matches startup. Any
    failure or empty resolution falls back to
    ``(fallback_provider, journal_model)``; a ``None`` registry does the
    same.
    """
    del fallback_model  # never the engine/chat model: see docstring
    journal_model, journal_provider_name = _journal_model_and_provider(settings)
    if registry is None:
        return fallback_provider, journal_model
    select = getattr(registry, "select", None)
    if not callable(select) and not callable(getattr(registry, "names", None)):
        return fallback_provider, journal_model
    try:
        from app.model_selection import select_providers
        from app.providers.registry import build_provider

        choices = _normalize_choices(
            await select_providers(
                registry, journal_model, journal_provider_name
            )
        )
        if not choices and callable(select) and not inspect.iscoroutinefunction(select):
            # Sync-select registries: select_providers awaits via wait_for
            # and degrades to registration order; call directly instead.
            try:
                raw = select(journal_model, journal_provider_name or None)
            except TypeError:
                raw = select(journal_model)
            if inspect.isawaitable(raw):
                raw = await raw
            choices = _normalize_choices(raw)
        if not choices:
            return fallback_provider, journal_model
        built = build_provider(choices)
        return (built if built is not None else fallback_provider), journal_model
    except Exception as exc:  # noqa: BLE001 - journal resolution must not strand the drain
        logger.warning(
            "journal model resolution failed (%s: %s); using fallback provider %s",
            type(exc).__name__,
            exc,
            journal_model,
        )
        return fallback_provider, journal_model


async def complete_text(
    provider: Any,
    prompt: str,
    *,
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> str:
    """Return the provider's text completion for ``prompt``.

    Dispatch order mirrors ``LlmStep``: ``generate_text`` first, then
    ``stream_chat``, then ``chat``, then a plain callable provider.
    Raises ``RuntimeError`` for a missing/unsupported provider or a
    streaming ``error`` event; provider exceptions propagate unchanged.
    """
    if provider is None:
        raise RuntimeError("an injected LLM provider is required")

    # 1. Provider with generate_text
    if callable(getattr(provider, "generate_text", None)):
        from app.providers.base import TextMessage, TextRequest

        req = TextRequest(
            model_key=_resolve_model(provider, model),
            messages=[TextMessage(role="user", content=str(prompt))],
            temperature=temperature,
            max_tokens=max_tokens,
        )
        resp = provider.generate_text(req)
        if inspect.isawaitable(resp):
            resp = await resp
        return resp.content if hasattr(resp, "content") else str(resp)

    # 2. ChatProvider with stream_chat
    if callable(getattr(provider, "stream_chat", None)):
        from app.providers.base import ChatMessage, ChatRequest

        req = ChatRequest(
            model=_resolve_model(provider, model),
            messages=[ChatMessage(role="user", content=str(prompt))],
            temperature=temperature,
            max_tokens=max_tokens,
        )
        tokens: list[str] = []
        async for event in provider.stream_chat(req):
            if event.type == "token" and event.text:
                tokens.append(event.text)
            elif event.type == "error":
                raise RuntimeError(event.message or "LLM generation error")
        return "".join(tokens)

    # 3. Provider with chat() or callable
    if callable(getattr(provider, "chat", None)):
        res = provider.chat(prompt)
        if inspect.isawaitable(res):
            res = await res
        return str(res)

    if callable(provider):
        res = provider(prompt)
        if inspect.isawaitable(res):
            res = await res
        return str(res)

    raise RuntimeError(f"Unsupported provider type: {type(provider)}")
