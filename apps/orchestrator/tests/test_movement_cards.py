"""Route cards persist on the assistant message's ``meta_json``.

A movement tool result carries small card references (no coordinates). The loop
copies at most three of them onto the assistant row it appends, so a reload or a
second device shows the same card without re-running the tool.
"""

from __future__ import annotations

import json

from app.agent.loop import AgentLoop
from app.db.repositories.messages import MessageRepo
from app.providers.base import StreamEvent

CARD = {
    "type": "movement_route",
    "activityId": "act_1",
    "title": "Morning loop",
    "subtitle": "2026-11-22 · 4.20 km · 52 min",
    "href": "/movement/session?id=act_1",
}


class ToolProvider:
    """Calls one movement tool, then answers from the result."""

    name = "tool"

    def __init__(self, tool: str = "movement_get", arguments: dict | None = None) -> None:
        self.tool = tool
        self.arguments = arguments if arguments is not None else {"activity_id": "act_1"}

    async def stream_chat(self, request):
        if any(message.role == "tool" for message in request.messages):
            yield StreamEvent.token("You walked 4.2 km on Sunday.")
            yield StreamEvent.done("stop")
            return
        yield StreamEvent.tool_call_delta(
            0, "call_1", self.tool, json.dumps(self.arguments)
        )
        yield StreamEvent.done("tool_calls")


class PlainProvider:
    """A turn that never touches a tool."""

    name = "plain"

    async def stream_chat(self, request):
        yield StreamEvent.token("Hello.")
        yield StreamEvent.done("stop")


def _movement_tool(result: dict):
    def movement_get(user_id: str, activity_id: str = "") -> dict:
        assert user_id == "u1"
        return result

    return {"movement_get": movement_get}


async def _run_turn(db, provider, result: dict | None = None) -> dict:
    tools = {} if result is None else _movement_tool(result)
    loop = AgentLoop(db, provider, tools=tools)
    conversation_id = loop.ensure_conversation("u1", "e1")
    events = [event async for event in loop.run(conversation_id, "show me Sunday", "app")]
    assert events[-1].type == "done"
    message = MessageRepo(db).last(conversation_id)
    assert message is not None and message.role == "assistant"
    return message.meta_json


async def test_successful_movement_tool_persists_the_card(db):
    meta = await _run_turn(
        db,
        ToolProvider(),
        {
            "ok": True,
            # Extra keys (coordinates, raw points) must never reach the message.
            "cards": [{**CARD, "lat": 12.9, "points": [[1, 2]]}],
            "samples": [[12.9, 77.5]],
        },
    )

    assert meta == {"cards": [CARD]}


async def test_failed_movement_tool_persists_no_card(db):
    meta = await _run_turn(
        db,
        ToolProvider(),
        {"ok": False, "error": "not_found", "message": "activity not found", "cards": [CARD]},
    )

    assert meta == {}


async def test_turn_without_a_movement_tool_keeps_empty_meta(db):
    meta = await _run_turn(db, PlainProvider())

    assert meta == {}


async def test_at_most_three_cards_per_turn(db):
    cards = [{**CARD, "activityId": f"act_{index}", "href": f"/x?id=act_{index}"} for index in range(5)]
    meta = await _run_turn(db, ToolProvider(), {"ok": True, "cards": cards})

    assert len(meta["cards"]) == 3
    assert meta["cards"][0]["activityId"] == "act_0"
    assert meta["cards"][-1]["activityId"] == "act_2"
