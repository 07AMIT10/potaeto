"""Tool-call audit rows must reflect a tool's own failure payload.

The E2E found rows marked ``succeeded`` while the result said ``ok:false``,
``exit_code:1``, or ``timed_out:true``. A row that lies about the result is
worse than no row: it hides the failure from the operator and lets the model
narrate a success it never achieved.
"""

from __future__ import annotations

import json
from typing import Any

from app.agent.loop import AgentLoop
from app.db.repositories.tool_calls import ToolCallRepo
from app.providers.base import StreamEvent


class OneToolProvider:
    """Calls one scripted tool, then answers after seeing the tool result."""

    name = "scripted"

    def __init__(self, tool_name: str, arguments: dict[str, Any]) -> None:
        self.tool_name = tool_name
        self.arguments = arguments
        self.requests = []

    async def stream_chat(self, request):
        self.requests.append(request)
        if any(message.role == "tool" for message in request.messages):
            yield StreamEvent.token("finished")
            yield StreamEvent.done("stop")
            return
        yield StreamEvent.tool_call_delta(
            0, "call_1", self.tool_name, json.dumps(self.arguments)
        )
        yield StreamEvent.done("tool_calls")


def _tool_message(provider: OneToolProvider) -> str:
    return next(
        message.content
        for message in provider.requests[-1].messages
        if message.role == "tool"
    )


async def test_ok_false_result_is_recorded_as_failed(db):
    provider = OneToolProvider("http_ping", {"url": "http://127.0.0.1/"})
    loop = AgentLoop(
        db,
        provider,
        tools={
            "http_ping": lambda url: {
                "url": url,
                "ok": False,
                "error": "SSRFError: blocked address (127.0.0.1)",
            }
        },
    )
    conversation = loop.ensure_conversation("u1", "e1")

    _ = [event async for event in loop.run(conversation, "ping the loopback", "app")]

    call = ToolCallRepo(db).list()[0]
    assert call.status == "failed"
    assert call.error_code == "ok_false"
    assert call.result_json is not None
    assert "SSRFError" in call.result_json["error"]
    assert call.finished_at
    assert "SSRFError" in _tool_message(provider)


async def test_nonzero_exit_is_recorded_as_failed(db):
    provider = OneToolProvider("run_command", {"command": "pwd"})
    loop = AgentLoop(
        db,
        provider,
        tools={
            "run_command": lambda command: {
                "exit_code": 1,
                "stdout": "",
                "stderr": "bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted",
                "timed_out": False,
            }
        },
    )
    conversation = loop.ensure_conversation("u1", "e1")

    _ = [event async for event in loop.run(conversation, "run pwd", "app")]

    call = ToolCallRepo(db).list()[0]
    assert call.status == "failed"
    assert call.error_code == "nonzero_exit"
    assert call.result_json["exit_code"] == 1
    assert "RTM_NEWADDR" in _tool_message(provider)


async def test_timed_out_result_is_recorded_as_failed(db):
    provider = OneToolProvider("arduino_led", {"r": 0, "g": 255, "b": 0})
    loop = AgentLoop(
        db,
        provider,
        tools={
            "arduino_led": lambda r, g, b: {
                "ok": False,
                "error": "Command cmd_1 timed out after 3.0s",
                "exit_code": -1,
                "timed_out": True,
            }
        },
    )
    conversation = loop.ensure_conversation("u1", "e1")

    _ = [event async for event in loop.run(conversation, "turn the LED on", "app")]

    call = ToolCallRepo(db).list()[0]
    assert call.status == "failed"
    assert call.error_code == "timed_out"
    assert "timed out" in _tool_message(provider)


async def test_bare_error_without_ok_is_recorded_as_failed(db):
    provider = OneToolProvider("robot_express", {"state": "curious"})
    loop = AgentLoop(
        db,
        provider,
        tools={
            "robot_express": lambda state: {
                "error": f"Unknown command: express ({state})"
            }
        },
    )
    conversation = loop.ensure_conversation("u1", "e1")

    _ = [event async for event in loop.run(conversation, "look curious", "app")]

    call = ToolCallRepo(db).list()[0]
    assert call.status == "failed"
    assert call.error_code == "tool_error"
    assert "Unknown command" in _tool_message(provider)


async def test_successful_result_stays_succeeded(db):
    provider = OneToolProvider("system_health", {})
    loop = AgentLoop(
        db,
        provider,
        tools={
            "system_health": lambda: {
                "cpu_temp_c": 41.0,
                "ok": True,
                "error": None,
            }
        },
    )
    conversation = loop.ensure_conversation("u1", "e1")

    _ = [event async for event in loop.run(conversation, "how is the host", "app")]

    call = ToolCallRepo(db).list()[0]
    assert call.status == "succeeded"
    assert call.error_code is None
    assert call.result_json["ok"] is True
