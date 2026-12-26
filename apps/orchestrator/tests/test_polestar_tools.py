"""Polestar agent-tool contract, including compact payloads and safe errors."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.agent.factory import build_tool_registry
from app.db.repositories.users import UserRepo
from app.modules.polestar.tools import AGENT_NOTE_CHAR_CAP, PolestarTools


@pytest.fixture()
def tools(db):
    UserRepo(db).create("user-one", user_id="user-one")
    UserRepo(db).create("user-two", user_id="user-two")
    return PolestarTools(db)


def _date(offset: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=offset)).isoformat()


def _goal(tools: PolestarTools, **overrides) -> dict:
    body = {"title": "Ship the example project", "horizon": "quarter"}
    body.update(overrides)
    result = tools.goal_create("user-one", **body)
    assert result["ok"] is True, result
    return result["goal"]


def test_tool_map_exposes_the_polestar_contract(tools):
    assert set(tools.as_tool_map()) == {
        "goal_create",
        "goal_list",
        "goal_get",
        "goal_update",
        "milestone_add",
        "milestone_complete",
        "progress_log",
        "goal_summary",
    }


def test_goal_create_and_get(tools):
    goal = _goal(tools, why="It makes the workflow real.", target_date=_date(30))
    assert goal["id"].startswith("goal_")
    assert goal["why"] == "It makes the workflow real."

    detail = tools.goal_get("user-one", goal["id"])
    assert detail["ok"] is True
    assert detail["goal"]["id"] == goal["id"]
    assert detail["progress_pct"] == 0.0
    assert detail["milestones"] == []
    assert detail["events"] == []


def test_goal_create_reports_invalid_arguments(tools):
    assert tools.goal_create("user-one", title="")["error"] == "invalid_argument"
    assert (
        tools.goal_create("user-one", title="ok", horizon="decade")["error"]
        == "invalid_argument"
    )
    assert (
        tools.goal_create("user-one", title="ok", parent_id="goal_missing")["error"]
        == "invalid_argument"
    )


def test_goal_list_is_compact_and_includes_progress(tools):
    goal = _goal(tools, title="Listed", target_date=_date(10))
    milestone = tools.milestone_add(
        "user-one", goal["id"], "First step", due_date=_date(5)
    )["milestone"]
    tools.milestone_complete("user-one", milestone["id"])

    result = tools.goal_list("user-one")
    assert result["ok"] is True
    assert result["count"] == 1
    row = result["goals"][0]
    assert set(row) == {
        "id",
        "title",
        "horizon",
        "status",
        "target_date",
        "progress_pct",
        "next_milestone",
    }
    assert row["progress_pct"] == 100.0
    assert row["next_milestone"] is None


def test_goal_update_and_foreign_goal(tools):
    goal = _goal(tools)
    updated = tools.goal_update("user-one", goal["id"], status="achieved")
    assert updated["ok"] is True
    assert updated["goal"]["status"] == "achieved"

    missing = tools.goal_update("user-one", "goal_missing", title="Nope")
    assert missing["ok"] is False
    assert missing["error"] == "not_found"

    foreign = tools.goal_get("user-two", goal["id"])
    assert foreign == {
        "ok": False,
        "error": "not_found",
        "message": foreign["message"],
    }


def test_milestones_complete_and_validate(tools):
    goal = _goal(tools)
    result = tools.milestone_add(
        "user-one", goal["id"], "Draft", due_date=_date(3), weight=2.5
    )
    assert result["ok"] is True
    milestone = result["milestone"]
    assert milestone["weight"] == 2.5

    completed = tools.milestone_complete("user-one", milestone["id"])
    assert completed["ok"] is True
    assert completed["milestone"]["status"] == "done"

    assert (
        tools.milestone_add("user-one", goal["id"], "Bad", weight=0)["error"]
        == "invalid_argument"
    )
    assert (
        tools.milestone_complete("user-two", milestone["id"])["error"]
        == "not_found"
    )


def test_progress_log_uses_voice_by_default(tools):
    goal = _goal(tools)
    result = tools.progress_log(
        "user-one", goal["id"], "Wrote two pages.", metric="pages", delta=2
    )
    assert result["ok"] is True
    event = result["event"]
    assert event["source"] == "voice"
    assert event["note"] == "Wrote two pages."
    assert event["delta"] == 2.0

    long_note = "x" * (AGENT_NOTE_CHAR_CAP + 20)
    capped = tools.progress_log("user-one", goal["id"], long_note)["event"]
    assert len(capped["note"]) == AGENT_NOTE_CHAR_CAP + 1
    assert capped["note"].endswith("…")

    assert (
        tools.progress_log("user-one", goal["id"], "", source="voice")["error"]
        == "invalid_argument"
    )
    assert (
        tools.progress_log("user-one", goal["id"], "ok", source="invented")["error"]
        == "invalid_argument"
    )


def test_goal_summary_with_and_without_ids(tools):
    goal = _goal(tools, target_date=_date(4))
    milestone = tools.milestone_add(
        "user-one", goal["id"], "Next step", due_date=_date(2)
    )["milestone"]
    tools.progress_log("user-one", goal["id"], "Made a start.")

    summary = tools.goal_summary("user-one", goal["id"])
    assert summary["ok"] is True
    assert summary["summary"]["progress_pct"] == 0.0
    assert summary["summary"]["days_remaining"] == 4
    assert summary["summary"]["next_milestone"]["id"] == milestone["id"]
    assert [event["note"] for event in summary["events"]] == ["Made a start."]

    all_goals = tools.goal_summary("user-one")
    assert all_goals["ok"] is True
    assert all_goals["count"] == 1
    assert all_goals["goals"][0]["goal"]["id"] == goal["id"]

    missing = tools.goal_summary("user-one", "goal_missing")
    assert missing["ok"] is False
    assert missing["error"] == "not_found"


def test_tools_never_expose_another_users_rows(tools):
    goal = _goal(tools, title="Mine")

    for result in (
        tools.goal_list("user-two"),
        tools.goal_get("user-two", goal["id"]),
        tools.goal_summary("user-two", goal["id"]),
    ):
        if "goals" in result:
            assert result["goals"] == []
        else:
            assert result["ok"] is False
            assert result["error"] == "not_found"


def test_registry_registers_polestar_tools(db):
    UserRepo(db).create("user-one", user_id="user-one")
    registry = build_tool_registry(db)
    names = {tool.name for tool in registry}
    assert {
        "goal_create",
        "goal_list",
        "goal_get",
        "goal_update",
        "milestone_add",
        "milestone_complete",
        "progress_log",
        "goal_summary",
    } <= names


def test_tool_schema_exposes_polestar_enums_and_numeric_types(db):
    """A guessed horizon/source must be impossible to express."""
    from app.agent.loop import AgentLoop

    tools = PolestarTools(db)
    loop = AgentLoop(db, None)

    goal = loop._tool_schema("goal_create", tools.goal_create)
    goal_props = goal["function"]["parameters"]["properties"]
    assert goal_props["horizon"]["enum"] == [
        "life",
        "10y",
        "5y",
        "3y",
        "1y",
        "quarter",
        "custom",
    ]
    assert "one of" in goal_props["horizon"]["description"]

    progress = loop._tool_schema("progress_log", tools.progress_log)
    progress_props = progress["function"]["parameters"]["properties"]
    assert progress_props["source"]["enum"] == [
        "voice",
        "chat",
        "manual",
        "derived",
    ]
    assert progress_props["delta"]["type"] == "number"
    assert "goal_id" in progress["function"]["parameters"]["required"]
    assert "user_id" not in progress_props

    listing = loop._tool_schema("goal_list", tools.goal_list)
    assert listing["function"]["parameters"]["properties"]["status"]["enum"] == [
        "active",
        "paused",
        "achieved",
        "abandoned",
        "all",
    ]
