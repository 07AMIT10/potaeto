"""The movement prompt block is only advertised with its sentinel tool."""

from __future__ import annotations

from app.agent.prompts import MOVEMENT_INSTRUCTION, build_system_prompt


def test_movement_instruction_is_included_with_the_route_tool():
    prompt = build_system_prompt(None, [], tool_names={"movement_route"})

    assert MOVEMENT_INSTRUCTION in prompt
    assert "never mention" in prompt
    assert "never estimate" in prompt
    assert "route card" in prompt
    assert "memory" in MOVEMENT_INSTRUCTION
    assert "medical" in MOVEMENT_INSTRUCTION
    assert "training" in MOVEMENT_INSTRUCTION
    assert "two or three short sentences" in MOVEMENT_INSTRUCTION
    assert "Never print a route card's href or URL" in MOVEMENT_INSTRUCTION
    assert "moving time" in MOVEMENT_INSTRUCTION
    assert "elapsed" in MOVEMENT_INSTRUCTION


def test_movement_instruction_is_absent_for_other_tool_sets():
    other = build_system_prompt(None, [], tool_names={"memory_search", "note_capture"})
    assert MOVEMENT_INSTRUCTION not in other

    # The whole movement tool set still gates on the sentinel route tool.
    no_sentinel = build_system_prompt(
        None, [], tool_names={"movement_list", "movement_summary"}
    )
    assert MOVEMENT_INSTRUCTION not in no_sentinel


def test_movement_instruction_is_absent_when_tools_are_disabled():
    prompt = build_system_prompt(
        None, [], tools_enabled=False, tool_names={"movement_route"}
    )
    assert MOVEMENT_INSTRUCTION not in prompt
