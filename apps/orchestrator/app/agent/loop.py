"""The bounded agent loop: context → model → tools → repeat → persist.

The loop owns the per-conversation single-flight turn queue, assembles context,
streams the provider, and executes tool calls only once their arguments are
complete. Tools are never executed inside the provider: tool-call deltas are
accumulated here and run against the tool registry after the stream ends, then
the results are fed back for the next provider turn (up to ``MAX_TOOL_TURNS``).

The tool registry is a plain ``name -> callable`` map, so later tasks (monitor,
scheduler) can register tools without changing the loop.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import sqlite3
import time
import types
import typing
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from app.agent.context import DEFAULT_TOKEN_BUDGET, ContextBuilder
from app.config import Settings
from app.db.repositories.approvals import ApprovalRepo
from app.db.repositories.base import transaction
from app.db.repositories.conversations import ConversationRepo
from app.db.repositories.messages import Message, MessageRepo
from app.db.repositories.sync import SyncRepo
from app.db.repositories.tool_calls import ToolCallRepo
from app.db.repositories.usage import UsageRepo, normalize_usage
from app.modules.memory import MemoryService
from app.providers.base import ChatMessage, ChatRequest, StreamEvent
from app.tools.registry import ApprovalRequiredError, ToolRegistry, classify_tool_result

logger = logging.getLogger(__name__)

MAX_TOOL_TURNS = 8
DEFAULT_MODEL = ""
#: Persisted instead of an empty assistant row when the provider returns no text.
EMPTY_RESPONSE_TEXT = "I couldn't generate a response. Please retry or switch models."
#: Tool results are capped before they enter the context or the audit table, so a
#: memory search cannot blow the budget on a single turn.
TOOL_RESULT_CHAR_CAP = 8_000
TRUNCATED_MARKER = "… truncated"
#: Display-only chat cards a successful tool result may carry (movement routes
#: and paper explainer references). Only the allowlisted fields are copied: a
#: card is a reference, never map/paper data.
CARD_TYPE_MOVEMENT_ROUTE = "movement_route"
CARD_TYPE_PAPER_EXPLAINER = "paper_explainer"
CARD_FIELDS = ("type", "activityId", "title", "subtitle", "href")
PAPER_CARD_FIELDS = (
    "type",
    "paperId",
    "explainerId",
    "title",
    "subtitle",
    "href",
)
CARD_FIELDS_BY_TYPE = {
    CARD_TYPE_MOVEMENT_ROUTE: CARD_FIELDS,
    CARD_TYPE_PAPER_EXPLAINER: PAPER_CARD_FIELDS,
}
MAX_CARDS_PER_TURN = 3


AgentEventType = Literal[
    "token", "tool_call", "tool_result", "done", "error", "approval_required"
]

# Parameters the loop owns and therefore hides from the model. ``user_confirmed``
# is deliberately included: only an authenticated UI/API may confirm a fact, so
# the model must not see the switch at all.
_HIDDEN_PARAMS = frozenset(
    {"user_id", "entity_id", "conversation_id", "user_confirmed", "user_message"}
)


def _model_arguments(arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Drop loop-owned parameters from model-supplied tool arguments.

    Hiding these keys from the tool schema is necessary but not sufficient: a
    model can still emit one, and accepting it would let a turn impersonate
    another user or pre-confirm a memory. The loop's context is authoritative.
    """
    return {
        key: value
        for key, value in (arguments or {}).items()
        if key not in _HIDDEN_PARAMS
    }


@dataclass(frozen=True)
class AgentEvent:
    """One streamed event for a chat client (SSE event name + JSON data)."""

    type: AgentEventType
    data: dict[str, Any] = field(default_factory=dict)


    @classmethod
    def token(cls, text: str) -> AgentEvent:
        return cls("token", {"text": text})

    @classmethod
    def tool_call(cls, call_id: str | None, name: str, arguments: dict[str, Any]) -> AgentEvent:
        return cls("tool_call", {"id": call_id, "name": name, "arguments": arguments})

    @classmethod
    def tool_result(cls, call_id: str | None, name: str, result: Any) -> AgentEvent:
        return cls("tool_result", {"id": call_id, "name": name, "result": result})

    @classmethod
    def done(cls, message_id: str) -> AgentEvent:
        return cls("done", {"message_id": message_id})

    @classmethod
    def approval_required(
        cls, approval_id: str, tool_name: str, arguments: dict[str, Any]
    ) -> AgentEvent:
        return cls(
            "approval_required",
            {
                "approval_id": approval_id,
                "tool_name": tool_name,
                "arguments": arguments,
            },
        )

    @classmethod
    def error(cls, code: str, message: str) -> AgentEvent:
        return cls("error", {"code": code, "message": message})


@dataclass
class AgentSessionResult:
    """Outcome of one bounded, non-conversational tool session.

    Used by background tasks: the loop still owns tool execution and usage
    accounting, but nothing is appended to a chat conversation.
    """

    text: str
    transcript: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)


class TurnQueue:
    """Per-conversation single-flight queue shared across HTTP requests.

    ``try_acquire``/``release`` reserve the turn slot atomically (the HTTP 409
    path); ``lock`` serializes the generator execution so direct callers (tests,
    Telegram) cannot interleave either. Reservation is synchronous, so two
    genuinely concurrent handlers see a deterministic first-wins outcome.
    """

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._active: dict[str, int] = {}

    def lock(self, conversation_id: str) -> asyncio.Lock:
        return self._locks.setdefault(conversation_id, asyncio.Lock())

    def try_acquire(self, conversation_id: str) -> bool:
        """Atomically reserve the turn slot; returns False when already active."""
        if self._active.get(conversation_id, 0) > 0:
            return False
        self._active[conversation_id] = 1
        return True

    def release(self, conversation_id: str) -> None:
        self._active.pop(conversation_id, None)

    def position(self, conversation_id: str) -> int:
        """Number of active reservations (0 = idle)."""
        return self._active.get(conversation_id, 0)


def _literal_type(values: tuple[Any, ...]) -> str:
    """Infer the JSON type of a ``Literal``'s values."""
    kinds = {type(value) for value in values}
    if kinds == {bool}:
        return "boolean"
    if kinds == {int}:
        return "integer"
    if kinds and kinds <= {int, float}:
        return "number"
    return "string"


def _json_type(annotation: Any) -> str:
    """Map a Python annotation to a JSON-schema type for tool parameters."""
    if annotation is inspect.Parameter.empty or annotation is None:
        return "string"
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        for member in typing.get_args(annotation):
            if member is type(None):
                continue
            return _json_type(member)
    if origin is typing.Literal:
        return _literal_type(typing.get_args(annotation))
    if origin is list or annotation is list:
        return "array"
    if origin is dict or annotation is dict:
        return "object"
    if annotation is bool:
        return "boolean"
    if annotation is int:
        return "integer"
    if annotation is float:
        return "number"
    return "string"


def _json_schema(annotation: Any) -> dict[str, Any]:
    """Return a JSON-schema fragment for one resolved tool annotation.

    ``Literal`` annotations become an ``enum``: the model otherwise guesses
    plausible but invalid values (``source="user"``, ``horizon="medium-term"``)
    and burns a tool turn on an avoidable validation error.
    """
    origin = typing.get_origin(annotation)
    if origin is typing.Literal:
        return {
            "type": _json_type(annotation),
            "enum": list(typing.get_args(annotation)),
        }
    if origin in (typing.Union, types.UnionType):
        members = [
            member
            for member in typing.get_args(annotation)
            if member is not type(None)
        ]
        if len(members) == 1:
            return _json_schema(members[0])
    return {"type": _json_type(annotation)}


def _call_with_context(fn: Callable[..., Any], arguments: dict[str, Any], context: dict[str, Any]) -> Any:
    """Invoke a tool, injecting loop-owned parameters the model did not supply."""
    signature = inspect.signature(fn)
    params = signature.parameters
    kwargs = dict(arguments or {})
    # Loop-owned identity always wins when the loop supplied it. Standalone
    # callers (tests, CLI) that provide no context keep their explicit user_id.
    for key in _HIDDEN_PARAMS:
        if key == "user_confirmed" or key in context:
            kwargs.pop(key, None)
    for key, value in context.items():
        if key in params and key not in kwargs:
            kwargs[key] = value
    accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if not accepts_kwargs:
        kwargs = {k: v for k, v in kwargs.items() if k in params}
    return fn(**kwargs)


def _normalize_result(result: Any) -> Any:
    if result is None or isinstance(result, (str, int, float, bool, list, dict)):
        return result
    return repr(result)


def _route_cards(result: Any) -> list[dict[str, str]]:
    """Return the display-only cards inside a tool result.

    Failed results never contribute a card, and only the allowlisted display
    fields for each known card type survive: coordinates, samples, raw paths,
    and any other key stay out of the persisted message. Unknown card types
    are ignored so only the movement/paper contracts are stored.
    """
    if not isinstance(result, dict) or result.get("ok") is not True:
        return []
    raw = result.get("cards")
    if not isinstance(raw, list):
        return []
    cards: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        card_type = item.get("type")
        fields = CARD_FIELDS_BY_TYPE.get(card_type) if isinstance(card_type, str) else None
        if fields is None:
            continue
        card = {field: str(item.get(field) or "") for field in fields}
        if card_type == CARD_TYPE_PAPER_EXPLAINER:
            href = card.get("href") or ""
            if (
                not card.get("paperId")
                or not card.get("explainerId")
                or not href.startswith("/")
                or href.startswith("//")
            ):
                continue
        cards.append(card)
    return cards


def _card_key(card: dict[str, str]) -> str:
    """Stable dedupe key for a card (activity id or paper/explainer pair)."""
    card_type = card.get("type") or ""
    if card_type == CARD_TYPE_MOVEMENT_ROUTE:
        return card.get("activityId") or ""
    if card_type == CARD_TYPE_PAPER_EXPLAINER:
        paper_id = card.get("paperId") or ""
        explainer_id = card.get("explainerId") or ""
        if paper_id or explainer_id:
            return f"paper:{paper_id}:{explainer_id}"
    return ""


def _collect_cards(
    cards: list[dict[str, str]], result: Any
) -> list[dict[str, str]]:
    """Merge one tool result's cards into the turn's list, capped and deduped.

    A turn can call ``movement_get`` and ``movement_route`` for the same
    activity, or search twice for the same paper; the type-specific id dedupes
    before the three-card cap applies.
    """
    seen = {_card_key(card) for card in cards if _card_key(card)}
    for card in _route_cards(result):
        if len(cards) >= MAX_CARDS_PER_TURN:
            break
        key = _card_key(card)
        if key and key in seen:
            continue
        cards.append(card)
        if key:
            seen.add(key)
    return cards


def _utc_iso() -> str:
    """Return a UTC ISO-8601 timestamp for tool-audit rows."""
    return datetime.now(UTC).isoformat()


def _truncate_text(text: str, cap: int = TOOL_RESULT_CHAR_CAP) -> str:
    """Cap ``text`` at ``cap`` chars, leaving a visible truncation marker."""
    if len(text) <= cap:
        return text
    keep = max(0, cap - len(TRUNCATED_MARKER))
    return text[:keep] + TRUNCATED_MARKER


def _cap_tool_result(result: Any) -> str:
    """Serialize a tool result to JSON no larger than ``TOOL_RESULT_CHAR_CAP``."""
    return _truncate_text(json.dumps(result, default=str))


def _message_chars(message: ChatMessage) -> int:
    """Approximate the provider-facing size of one chat message."""
    chars = len(message.content or "")
    if message.tool_calls:
        chars += len(json.dumps(message.tool_calls, default=str))
    return chars


def _audit_payload(result: Any) -> dict[str, Any]:
    """Wrap a tool result for ``result_json`` and cap it at a sane size."""
    payload: dict[str, Any]
    if isinstance(result, dict):
        payload = result
    else:
        payload = {"result": result}
    encoded = json.dumps(payload, default=str)
    if len(encoded) <= TOOL_RESULT_CHAR_CAP:
        return payload
    return {
        "_truncated": True,
        "_original_chars": len(encoded),
        "_preview": _truncate_text(encoded),
    }


def _failure_detail(result: dict[str, Any], error_code: str) -> str:
    """Return the most useful human/model-facing reason for a failed payload."""
    for key in ("error", "detail", "message"):
        value = result.get(key)
        if value:
            return str(value).strip()
    stderr = result.get("stderr")
    if stderr:
        return str(stderr).strip()
    if result.get("timed_out") is True:
        return "tool timed out before returning a result"
    exit_code = result.get("exit_code")
    if exit_code not in (None, 0):
        return f"tool exited with code {exit_code}"
    if result.get("ok") is False:
        return "tool reported ok:false"
    return f"tool reported {error_code}"


def _classify_result(result: Any) -> tuple[Any, str, str | None]:
    """Normalize a tool result and derive its audit status and error code.

    The model and the audit table both receive the annotated payload, so a
    failure shape without an ``error`` field still carries readable text.
    """
    result = _normalize_result(result)
    status, error_code = classify_tool_result(result)
    if status != "failed":
        return result, status, None
    if isinstance(result, dict) and not result.get("error"):
        result = {
            **result,
            "error": _failure_detail(result, error_code or "failed"),
        }
    return result, status, error_code


class AgentLoop:
    """Binds a provider, memory, and a tool registry into one conversation turn."""

    def __init__(
        self,
        db: sqlite3.Connection,
        provider: Any,
        memory: MemoryService | None = None,
        tools: dict[str, Callable[..., Any]] | ToolRegistry | None = None,
        *,
        model: str = DEFAULT_MODEL,
        queue: TurnQueue | None = None,
        supports_tools: bool | None = None,
        max_tokens: int | None = None,
        context_budget: int | None = None,
        memory_scope: str = "global",
        approval_repo: ApprovalRepo | None = None,
        task_engine: Any = None,
        include_movement: bool = False,
        include_wearables: bool = False,
        settings: Settings | None = None,
        telemetry_db_path: str | Path | None = None,
        host_db_path: str | Path | None = None,
        paper_service: Any = None,
    ) -> None:
        self.db = db
        self.provider = provider
        self.memory = memory if memory is not None else MemoryService(db)
        self.approval_repo = (
            approval_repo if approval_repo is not None else ApprovalRepo(db)
        )
        # The scope must be known before the tools are built: a bare
        # ``memory_search`` call must see the same project nodes as context.
        self.memory_scope = memory_scope
        self.task_engine = task_engine
        self.include_movement = include_movement
        self.include_wearables = include_wearables
        # Awareness config is shared by the lazy tool registry and the context
        # builder, so the prompt and tools never resolve different stores.
        self.settings = settings
        self.telemetry_db_path = telemetry_db_path
        self.host_db_path = host_db_path
        self.paper_service = paper_service
        if isinstance(tools, ToolRegistry):
            self.registry = tools
            if self.registry.approval_repo is None:
                self.registry.approval_repo = self.approval_repo
            self.tools = self.registry.as_tool_map()
        else:
            if tools is None:
                # The factory imports this module, so the reuse must be lazy.
                from app.agent.factory import build_tool_registry

                awareness_on = bool(
                    self.settings is not None
                    and self.settings.awareness_enabled
                )
                self.registry = build_tool_registry(
                    db,
                    memory_scope=self.memory_scope,
                    task_engine=self.task_engine,
                    include_movement=self.include_movement,
                    include_wearables=self.include_wearables,
                    telemetry_db_path=(
                        self.telemetry_db_path if awareness_on else None
                    ),
                    host_db_path=self.host_db_path if awareness_on else None,
                    awareness_timezone=(
                        self.settings.user_tz
                        if self.settings is not None
                        else "UTC"
                    ),
                    paper_service=self.paper_service,
                )
                # Keep an injected approval repo authoritative (tests and hosts
                # may supply their own); otherwise the factory's repo stands.
                self.registry.approval_repo = self.approval_repo
                self.tools = self.registry.as_tool_map()
            else:
                self.tools = dict(tools)
                self.registry = ToolRegistry.from_tool_map(
                    self.tools, approval_repo=self.approval_repo
                )
        self.model = model
        # A cap must be sent explicitly: OpenRouter interprets a missing
        # ``max_tokens`` as the model maximum and can reject the request.
        self.max_tokens = max_tokens
        self.context_budget = context_budget
        self.queue = queue if queue is not None else TurnQueue()
        # Unknown (None) stays permissive: providers without catalog metadata
        # still receive tools. A catalog that says ``False`` omits them.
        self.tools_enabled = supports_tools is not False
        self.messages = MessageRepo(db)
        self.conversations = ConversationRepo(db)
        self.sync = SyncRepo(db)
        self.usage = UsageRepo(db)
        self.tool_calls = ToolCallRepo(db)

    def ensure_conversation(self, user_id: str, entity_id: str) -> str:
        """Return the shared (user, entity) conversation id, creating it if absent."""
        return self.conversations.ensure_conversation(user_id, entity_id).id

    def queued_position(self, conversation_id: str) -> int:
        """Number of active reservations (0 = idle)."""
        return self.queue.position(conversation_id)

    def try_acquire_turn(self, conversation_id: str) -> bool:
        """Reserve the turn slot atomically; False means a turn is already active."""
        return self.queue.try_acquire(conversation_id)

    def release_turn(self, conversation_id: str) -> None:
        """Release a previously acquired turn slot."""
        self.queue.release(conversation_id)

    async def run(
        self,
        conversation_id: str,
        user_message: str,
        channel: str = "app",
        *,
        client_message_id: str | None = None,
        voice_mode: bool = False,
    ) -> AsyncIterator[AgentEvent]:
        """Stream one turn, serialized per conversation via the turn queue.

        ``client_message_id`` (a client-generated ULID) is used as the persisted
        user-message id when supplied, so a retried chat request or a sync push
        of the same message does not create a second row.

        ``voice_mode`` marks a hands-free/voice turn whose reply will be spoken
        aloud; it only changes the system prompt, never stored history.
        """
        lock = self.queue.lock(conversation_id)
        async with lock:
            async for event in self._run_turn(
                conversation_id, user_message, channel, client_message_id, voice_mode
            ):
                yield event

    async def run_session(
        self,
        *,
        system_prompt: str,
        user_message: str,
        max_turns: int = 6,
        user_id: str = "local-user",
        entity_id: str = "",
        conversation_id: str = "task-agent",
    ) -> AgentSessionResult:
        """Run one bounded tool session without touching any conversation.

        This is the background-task entry point: a fresh ``AgentLoop`` is bound
        to a task-specific registry and prompt, the model may call tools for at
        most ``max_turns`` rounds, and the final assistant text is returned as
        the report. Provider failures raise; they never degrade into a fake
        summary. Tool failures stay in the transcript as structured evidence.
        """
        started = time.perf_counter()
        messages = [
            ChatMessage(role="system", content=system_prompt),
            ChatMessage(role="user", content=user_message),
        ]
        transcript: list[dict[str, Any]] = []
        usage_totals: dict[str, Any] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost": 0.0,
            "allowance": {},
        }
        tool_schemas = self._tool_schemas() if self.tools_enabled else None
        final_text = ""
        turns = 0
        tool_call_count = 0

        for turn in range(max_turns + 1):
            turns = turn + 1
            request = ChatRequest(
                model=self.model,
                messages=messages,
                tools=tool_schemas,
                max_tokens=self.max_tokens,
            )
            turn_text: list[str] = []
            tool_deltas: dict[int, dict[str, Any]] = {}
            error_event: StreamEvent | None = None

            async for event in self.provider.stream_chat(request):
                if event.type == "token":
                    turn_text.append(event.text or "")
                elif event.type == "tool_call_delta":
                    index = event.index if event.index is not None else 0
                    acc = tool_deltas.setdefault(
                        index, {"id": None, "name": None, "args": ""}
                    )
                    if event.id is not None:
                        acc["id"] = event.id
                    if event.name is not None:
                        acc["name"] = event.name
                    if event.args is not None:
                        acc["args"] = event.args
                elif event.type == "done":
                    if event.usage is not None:
                        tokens_in, tokens_out, cost, allowance = normalize_usage(
                            event.usage
                        )
                        usage_totals["prompt_tokens"] += tokens_in
                        usage_totals["completion_tokens"] += tokens_out
                        usage_totals["cost"] += cost
                        if allowance:
                            usage_totals["allowance"] = allowance
                    break
                elif event.type == "error":
                    error_event = event
                    break

            if error_event is not None:
                raise RuntimeError(
                    f"{error_event.code or 'provider_error'}: "
                    f"{error_event.message or 'provider error'}"
                )

            if turn_text:
                transcript.append({"type": "assistant", "text": "".join(turn_text)})

            tool_calls = self._complete_tool_calls(tool_deltas)
            if tool_calls and turn < max_turns:
                messages.append(self._assistant_tool_message(tool_calls))
                for call in tool_calls:
                    transcript.append(
                        {
                            "type": "tool_call",
                            "id": call["id"],
                            "name": call["name"],
                            "arguments": call["arguments"],
                        }
                    )
                    result = await self._execute_tool(
                        call["name"],
                        call["arguments"],
                        user_id=user_id,
                        entity_id=entity_id,
                        conversation_id=conversation_id,
                        message_id=None,
                        user_message=user_message,
                    )
                    transcript.append(
                        {
                            "type": "tool_result",
                            "id": call["id"],
                            "name": call["name"],
                            "result": result,
                        }
                    )
                    tool_call_count += 1
                    messages.append(
                        ChatMessage(
                            role="tool",
                            content=_cap_tool_result(result),
                            tool_call_id=call["id"],
                        )
                    )
                    messages = self._fit_messages(messages, self._char_budget())
                continue

            final_text = "".join(turn_text).strip()
            break

        if not final_text:
            raise RuntimeError(
                "agent produced no report text within the tool-turn limit"
            )

        usage = {
            "prompt_tokens": usage_totals["prompt_tokens"],
            "completion_tokens": usage_totals["completion_tokens"],
            "cost": round(usage_totals["cost"], 6),
            "allowance": usage_totals["allowance"],
            "turns": turns,
            "tool_calls": tool_call_count,
            "provider": self._provider_name(),
            "model": self.model or "unknown",
        }
        self._record_usage(usage_totals, started, success=True, task_type="task")
        return AgentSessionResult(text=final_text, transcript=transcript, usage=usage)

    async def _run_turn(
        self,
        conversation_id: str,
        user_message: str,
        channel: str,
        client_message_id: str | None,
        voice_mode: bool = False,
    ) -> AsyncIterator[AgentEvent]:
        started = time.perf_counter()
        conversation = self.conversations.get(conversation_id)
        if conversation is None:
            yield AgentEvent.error("not_found", f"conversation {conversation_id!r} not found")
            return
        user_id = conversation.user_id
        entity_id = conversation.entity_id

        # 1. Assemble context (history excludes the incoming message).
        context = ContextBuilder(
            self.db,
            token_budget=self.context_budget or DEFAULT_TOKEN_BUDGET,
            memory_scope=self.memory_scope,
            settings=self.settings,
            telemetry_db_path=self.telemetry_db_path,
            host_db_path=self.host_db_path,
        ).build(
            user_id,
            entity_id,
            conversation_id,
            user_message,
            tools_enabled=self.tools_enabled,
            voice_mode=voice_mode,
            tool_names=set(self.tools),
        )
        chat_messages = [ChatMessage(role=m.role, content=m.content) for m in context]

        # 2. Persist the user's message (after context is built, before the loop).
        user_message_row = self._persist_user_message(
            conversation_id, user_id, user_message, channel, client_message_id
        )

        # 3. Bounded tool-call loop.
        tool_schemas = self._tool_schemas() if self.tools_enabled else None
        final_text = ""
        # Display-only cards (movement routes, paper explainers) surfaced by
        # tools this turn; they persist on the assistant row so a reload shows
        # the same card.
        turn_cards: list[dict[str, str]] = []
        # A tool-using turn makes several provider calls; sum their usage.
        usage_totals: dict[str, Any] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost": 0.0,
            "allowance": {},
        }
        for turn in range(MAX_TOOL_TURNS + 1):
            char_budget = self._char_budget()
            assembled = sum(_message_chars(m) for m in chat_messages)
            logger.info(
                "context turn %s: %s chars ~%s tokens (budget %s)",
                turn + 1,
                assembled,
                assembled // 4,
                char_budget,
            )
            if assembled > char_budget:
                logger.warning(
                    "context turn %s exceeds the budget: %s > %s chars",
                    turn + 1,
                    assembled,
                    char_budget,
                )
            request = ChatRequest(
                model=self.model,
                messages=chat_messages,
                tools=tool_schemas,
                max_tokens=self.max_tokens,
            )
            turn_text: list[str] = []
            tool_deltas: dict[int, dict[str, Any]] = {}
            error_event: StreamEvent | None = None

            try:
                async for event in self.provider.stream_chat(request):
                    if event.type == "token":
                        text = event.text or ""
                        turn_text.append(text)
                        yield AgentEvent.token(text)
                    elif event.type == "tool_call_delta":
                        index = event.index if event.index is not None else 0
                        acc = tool_deltas.setdefault(
                            index, {"id": None, "name": None, "args": ""}
                        )
                        if event.id is not None:
                            acc["id"] = event.id
                        if event.name is not None:
                            acc["name"] = event.name
                        if event.args is not None:
                            acc["args"] = event.args  # parser sends the accumulated args
                    elif event.type == "done":
                        if event.usage is not None:
                            tokens_in, tokens_out, cost, allowance = normalize_usage(
                                event.usage
                            )
                            usage_totals["prompt_tokens"] += tokens_in
                            usage_totals["completion_tokens"] += tokens_out
                            usage_totals["cost"] += cost
                            if allowance:
                                usage_totals["allowance"] = allowance
                        break
                    elif event.type == "error":
                        error_event = event
                        break
            except Exception as exc:  # noqa: BLE001 - provider failure is surfaced, not fatal
                yield AgentEvent.error("loop_error", str(exc))
                return

            if error_event is not None:
                yield AgentEvent.error(
                    error_event.code or "provider_error",
                    error_event.message or "provider error",
                )
                return

            tool_calls = self._complete_tool_calls(tool_deltas)

            if tool_calls and turn < MAX_TOOL_TURNS:
                chat_messages.append(self._assistant_tool_message(tool_calls))
                approval_interrupted = False
                for call in tool_calls:
                    yield AgentEvent.tool_call(call["id"], call["name"], call["arguments"])
                    try:
                        result = await self._execute_tool(
                            call["name"],
                            call["arguments"],
                            user_id=user_id,
                            entity_id=entity_id,
                            conversation_id=conversation_id,
                            message_id=user_message_row.id,
                            user_message=user_message,
                        )
                    except ApprovalRequiredError as exc:
                        yield AgentEvent.approval_required(
                            exc.approval_id, exc.tool_name, exc.arguments
                        )
                        approval_interrupted = True
                        break
                    yield AgentEvent.tool_result(call["id"], call["name"], result)
                    turn_cards = _collect_cards(turn_cards, result)
                    chat_messages.append(
                        ChatMessage(
                            role="tool",
                            content=_cap_tool_result(result),
                            tool_call_id=call["id"],
                        )
                    )
                    # Tool bodies can be large even after the per-result cap;
                    # drop the oldest history/tool turns so the next provider
                    # request still fits the model window.
                    chat_messages = self._fit_messages(
                        chat_messages, self._char_budget()
                    )
                if approval_interrupted:
                    self._record_usage(usage_totals, started, success=True)
                    return
                continue

            final_text = "".join(turn_text)
            break

        # 4. Guard against an empty completion before persisting. The provider
        # can return ``done`` with no tokens or only tool-call deltas (the
        # 2026-11-11 turn stored a zero-length assistant row and 310k tokens in).
        empty_response = not final_text.strip()
        if empty_response:
            logger.warning(
                "provider %s model %s returned an empty completion",
                self._provider_name(),
                self.model or "unknown",
            )
            final_text = EMPTY_RESPONSE_TEXT

        # 5. Persist the assistant message and mark a summary as due.
        message = self._append_with_change(
            conversation_id,
            user_id,
            "assistant",
            final_text,
            channel,
            meta={"cards": turn_cards} if turn_cards else None,
        )
        self._trigger_summary(conversation_id, message.id)

        # 6. Record token/cost usage from the provider's terminal event. This
        # is accounting only: a failure here must not lose a completed turn.
        self._record_usage(usage_totals, started, success=not empty_response)

        if empty_response:
            yield AgentEvent.error(
                "empty_response", "The model returned no text."
            )
        yield AgentEvent.done(message.id)

    def _provider_name(self) -> str:
        """Return the provider that actually served the turn (failover-aware)."""
        return str(
            getattr(self.provider, "last_name", None)
            or getattr(self.provider, "name", "")
            or "unknown"
        )

    def _record_usage(
        self,
        usage: dict[str, Any] | None,
        started: float,
        *,
        success: bool = True,
        task_type: str = "chat",
    ) -> None:
        """Persist provider usage for budget/allowance accounting."""
        tokens_in, tokens_out, cost, allowance = normalize_usage(usage)
        try:
            self.usage.record(
                self._provider_name(),
                self.model or "unknown",
                task_type=task_type,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost=cost,
                allowance=allowance,
                success=success,
                latency_ms=int((time.perf_counter() - started) * 1000),
            )
        except Exception:  # noqa: BLE001 - accounting never breaks a turn
            return

    # -- context fitting ------------------------------------------------

    def _char_budget(self) -> int:
        """Provider-facing char budget: the context token budget × 4."""
        return (self.context_budget or DEFAULT_TOKEN_BUDGET) * 4

    def _fit_messages(
        self, chat_messages: list[ChatMessage], char_budget: int
    ) -> list[ChatMessage]:
        """Trim ``chat_messages`` to ``char_budget`` chars, oldest first.

        The system prompt(s) and the current (last) user message are pinned:
        they are never dropped, even when they alone exceed the budget. The
        remaining messages are dropped from the oldest end, keeping an assistant
        tool-call message together with the tool results that answer it so the
        provider never sees an orphaned ``tool`` message.
        """
        if not chat_messages or char_budget <= 0:
            return chat_messages
        sizes = [_message_chars(m) for m in chat_messages]
        total = sum(sizes)
        if total <= char_budget:
            return chat_messages

        last_user = max(
            (i for i, m in enumerate(chat_messages) if m.role == "user"),
            default=None,
        )
        pinned = {i for i, m in enumerate(chat_messages) if m.role == "system"}
        if last_user is not None:
            pinned.add(last_user)

        # Group the droppable messages into atomic units: an assistant
        # tool-call message plus the contiguous tool results it produced.
        units: list[list[int]] = []
        index = 0
        while index < len(chat_messages):
            if index in pinned:
                index += 1
                continue
            message = chat_messages[index]
            unit = [index]
            if message.role == "assistant" and message.tool_calls:
                follow = index + 1
                while (
                    follow < len(chat_messages)
                    and chat_messages[follow].role == "tool"
                    and follow not in pinned
                ):
                    unit.append(follow)
                    follow += 1
            units.append(unit)
            index = unit[-1] + 1

        used = sum(sizes[i] for i in pinned)
        keep = set(pinned)
        # Newest units win; stop at the first one that no longer fits so the
        # surviving history stays contiguous.
        for unit in reversed(units):
            cost = sum(sizes[i] for i in unit)
            if used + cost > char_budget:
                break
            keep.update(unit)
            used += cost

        fitted = [m for i, m in enumerate(chat_messages) if i in keep]
        logger.warning(
            "context trimmed: %s -> %s chars (budget %s, %s message(s) dropped)",
            total,
            used,
            char_budget,
            len(chat_messages) - len(fitted),
        )
        return fitted

    # -- tool execution -------------------------------------------------

    def _complete_tool_calls(self, tool_deltas: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
        """Parse the accumulated per-index tool-call deltas into concrete calls."""
        calls: list[dict[str, Any]] = []
        for index in sorted(tool_deltas):
            delta = tool_deltas[index]
            name = delta.get("name")
            if not name:
                continue
            arguments: Any = {}
            raw = (delta.get("args") or "").strip()
            if raw:
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    parsed = {"_raw": raw}
                arguments = parsed if isinstance(parsed, dict) else {"_value": parsed}
            calls.append(
                {
                    "id": delta.get("id") or f"call_{index}",
                    "name": name,
                    "arguments": arguments,
                }
            )
        return calls

    def _assistant_tool_message(self, tool_calls: list[dict[str, Any]]) -> ChatMessage:
        return ChatMessage(
            role="assistant",
            content="",
            tool_calls=[
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {
                        "name": call["name"],
                        "arguments": json.dumps(call["arguments"], default=str),
                    },
                }
                for call in tool_calls
            ],
        )

    async def _execute_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        user_id: str,
        entity_id: str,
        conversation_id: str,
        message_id: str | None = None,
        user_message: str = "",
    ) -> Any:
        arguments = _model_arguments(arguments)
        audit_id = self._start_tool_audit(name, arguments, message_id)
        # Defaults describe an execution that never returns: if the client
        # disconnects mid-tool the ``finally`` still closes the audit row
        # instead of leaving it ``running`` forever.
        status = "cancelled"
        error_code: str | None = "cancelled"
        result: Any = {"error": "cancelled", "message": f"tool {name!r} was cancelled"}
        try:
            context = {
                "user_id": user_id,
                "entity_id": entity_id,
                "conversation_id": conversation_id,
                "user_message": user_message,
            }
            if hasattr(self, "registry") and self.registry and name in self.registry:
                try:
                    tool_def = self.registry.get(name)
                    if tool_def and inspect.iscoroutinefunction(tool_def.handler):
                        result = await self.registry.execute_async(
                            name,
                            arguments,
                            **context,
                        )
                    else:
                        result = await asyncio.to_thread(
                            self.registry.execute,
                            name,
                            arguments,
                            **context,
                        )
                        if inspect.isawaitable(result):
                            result = await result
                except ApprovalRequiredError as exc:
                    status = "pending_approval"
                    error_code = "approval_required"
                    if audit_id is not None:
                        try:
                            self.tool_calls.update(
                                audit_id,
                                status="pending_approval",
                                approval_id=exc.approval_id,
                                error_code="approval_required",
                            )
                        except Exception:
                            logger.exception(
                                "failed to record pending approval for %s", audit_id
                            )
                    raise
                except Exception as exc:  # noqa: BLE001 - a tool error is a structured result
                    result = {"error": type(exc).__name__, "message": str(exc)}
                    status, error_code = "failed", type(exc).__name__
                    return result
                result, status, error_code = _classify_result(result)
                return result

            fn = self.tools.get(name)
            if fn is None:
                result = {"error": "unknown_tool", "message": f"unknown tool {name!r}"}
                status, error_code = "failed", "unknown_tool"
                return result
            try:
                # Tools are synchronous callables and some (``http_ping``) block
                # on network I/O. Run them in the threadpool so a slow monitor
                # never stalls the SSE stream; the DB write lock serializes
                # memory writes.
                if inspect.iscoroutinefunction(fn):
                    result = await _call_with_context(fn, arguments, context)
                else:
                    result = await asyncio.to_thread(
                        _call_with_context, fn, arguments, context
                    )
                    if inspect.isawaitable(result):
                        result = await result
            except ApprovalRequiredError as exc:
                status = "pending_approval"
                error_code = "approval_required"
                if audit_id is not None:
                    try:
                        self.tool_calls.update(
                            audit_id,
                            status="pending_approval",
                            approval_id=exc.approval_id,
                            error_code="approval_required",
                        )
                    except Exception:
                        logger.exception(
                            "failed to record pending approval for %s", audit_id
                        )
                raise
            except Exception as exc:  # noqa: BLE001 - a tool error is a structured result
                result = {"error": type(exc).__name__, "message": str(exc)}
                status, error_code = "failed", type(exc).__name__
                return result
            result, status, error_code = _classify_result(result)
            return result
        finally:
            self._finish_tool_audit(
                audit_id, status=status, result=result, error_code=error_code
            )

    # -- tool-call audit ------------------------------------------------

    def _start_tool_audit(
        self,
        name: str,
        arguments: dict[str, Any],
        message_id: str | None,
    ) -> str | None:
        """Insert a ``running`` tool_calls row; auditing must not break a turn."""
        try:
            call = self.tool_calls.create(
                name,
                message_id=message_id,
                arguments=arguments,
                status="running",
            )
            self.tool_calls.update(call.id, started_at=_utc_iso())
            return call.id
        except Exception:  # tool audit is best-effort
            logger.exception("failed to record tool call %s", name)
            return None

    def _finish_tool_audit(
        self,
        audit_id: str | None,
        *,
        status: str,
        result: Any,
        error_code: str | None = None,
    ) -> None:
        if audit_id is None:
            return
        if status == "pending_approval":
            return
        try:
            self.tool_calls.finish(
                audit_id,
                status=status,
                result=_audit_payload(result),
                error_code=error_code,
            )
        except Exception:  # tool audit is best-effort
            logger.exception("failed to finish tool call audit %s", audit_id)

    # -- tool schema ----------------------------------------------------

    def _tool_schemas(self) -> list[dict[str, Any]]:
        return [self._tool_schema(name, fn) for name, fn in self.tools.items()]

    def _tool_schema(self, name: str, fn: Callable[..., Any]) -> dict[str, Any]:
        signature = inspect.signature(fn)
        # Tool modules use ``from __future__ import annotations``, which leaves
        # annotations as strings. Resolve them so ints/numbers and Literal enums
        # reach the model as real schema constraints instead of all strings.
        try:
            hints = typing.get_type_hints(fn)
        except Exception:  # noqa: BLE001 - a bad annotation must not hide the tool
            hints = {}
        properties: dict[str, Any] = {}
        required: list[str] = []
        for pname, param in signature.parameters.items():
            if pname == "self" or pname in _HIDDEN_PARAMS:
                continue
            schema = _json_schema(hints.get(pname, param.annotation))
            description = pname
            if "enum" in schema:
                allowed = ", ".join(str(value) for value in schema["enum"])
                description = f"{pname} (one of: {allowed})"
            properties[pname] = {**schema, "description": description}
            if param.default is inspect.Parameter.empty:
                required.append(pname)
        doc = (inspect.getdoc(fn) or "").strip().split("\n")[0]
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": doc,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            },
        }

    # -- persistence ----------------------------------------------------

    def _persist_user_message(
        self,
        conversation_id: str,
        user_id: str,
        content: str,
        channel: str,
        client_message_id: str | None,
    ) -> Message:
        """Persist the incoming user message, idempotently by client id.

        When the client supplied a message id, reuse the existing row if one is
        already present (a retried chat request or a sync push of the same
        message), so the same logical message is never stored twice. Such a row
        already has its change-log entry, so no second one is recorded.
        """
        if client_message_id:
            existing = self.messages.get(client_message_id)
            if existing is not None:
                return existing
        return self._append_with_change(
            conversation_id,
            user_id,
            "user",
            content,
            channel,
            message_id=client_message_id or None,
        )

    def _append_with_change(
        self,
        conversation_id: str,
        user_id: str,
        role: str,
        content: str,
        channel: str,
        *,
        message_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> Message:
        """Append a message and its ``sync_changes`` row in one transaction.

        Chat turns persist directly (there is no client push operation), so the
        change row is written here instead. Without it a streamed turn would
        never appear in ``GET /v1/sync`` and could not reach another device.
        The payload is the message row, matching what ``SyncRepo._push_message``
        records, so ``pull()`` applies both paths identically.

        ``meta`` carries display-only card references for an assistant reply.
        """
        with self.sync.write_transaction():
            message = self.messages.append(
                conversation_id,
                user_id,
                role,
                content,
                channel,
                meta=meta,
                message_id=message_id,
            )
            self.sync.record_change("message", message.id, "insert", asdict(message))
        return message

    def _trigger_summary(self, conversation_id: str, message_id: str) -> None:
        """Record that a summary is due without blocking the turn on a model call.

        A later summarizer consumes ``conversation_summaries.last_message_id`` to
        know which messages it still needs to roll up.
        """
        with transaction(self.db):
            self.db.execute(
                """
                INSERT INTO conversation_summaries (
                    conversation_id, summary, last_message_id, updated_at
                ) VALUES (?, '', ?, datetime('now'))
                ON CONFLICT(conversation_id) DO UPDATE SET
                    last_message_id = excluded.last_message_id,
                    updated_at = excluded.updated_at
                """,
                (conversation_id, message_id),
            )
