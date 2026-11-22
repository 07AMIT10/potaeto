"""The notes prompt block is only advertised when its tool is registered."""

from __future__ import annotations

from app.agent.prompts import NOTES_INSTRUCTION, build_system_prompt


def test_notes_instruction_is_included_with_the_capture_tool():
    prompt = build_system_prompt(None, [], tool_names={"note_capture"})
    assert NOTES_INSTRUCTION in prompt
    assert "note_capture" in prompt
    assert "Never claim a note is confirmed" in prompt
    assert "call `note_list` first" in prompt
    assert "update `title`" in prompt
    assert "preserve the user's capitalization" in prompt


def test_notes_instruction_absent_without_the_capture_tool():
    prompt = build_system_prompt(None, [], tool_names={"memory_search"})
    assert NOTES_INSTRUCTION not in prompt
    assert "Notes tools:" not in prompt


def test_notes_instruction_absent_when_tools_are_disabled():
    prompt = build_system_prompt(
        None, [], tools_enabled=False, tool_names={"note_capture"}
    )
    assert NOTES_INSTRUCTION not in prompt
