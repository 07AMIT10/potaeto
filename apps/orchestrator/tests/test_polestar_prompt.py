"""Polestar prompt block is offered only when the goal tools are registered."""

from __future__ import annotations

from app.agent.prompts import POLESTAR_INSTRUCTION, build_system_prompt


def test_polestar_instruction_requires_confirmation_and_honest_progress():
    assert "confirm" in POLESTAR_INSTRUCTION
    assert "never invent a goal id" in POLESTAR_INSTRUCTION
    assert "Do not inflate percentages" in POLESTAR_INSTRUCTION
    assert "goal_summary" in POLESTAR_INSTRUCTION
    assert "two or three short spoken sentences" in POLESTAR_INSTRUCTION
    assert "Dates are YYYY-MM-DD" in POLESTAR_INSTRUCTION
    assert "call `goal_list`" in POLESTAR_INSTRUCTION
    assert "next occurrence" in POLESTAR_INSTRUCTION
    assert "mention the conflict once" in POLESTAR_INSTRUCTION


def test_prompt_includes_polestar_only_when_goal_create_is_registered():
    with_goals = build_system_prompt(None, [], tool_names={"goal_create"})
    assert POLESTAR_INSTRUCTION in with_goals
    assert "life-goals system" in with_goals

    without_goals = build_system_prompt(None, [], tool_names={"memory_search"})
    assert POLESTAR_INSTRUCTION not in without_goals
    assert "life-goals system" not in without_goals


def test_prompt_never_advertises_polestar_when_tools_are_off():
    prompt = build_system_prompt(
        None,
        [],
        tools_enabled=False,
        tool_names={"goal_create"},
    )
    assert POLESTAR_INSTRUCTION not in prompt
