"""Polestar repository contract: goals, weighted milestones, and the ledger."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.db.repositories.goals import (
    GoalRepo,
    MilestoneRepo,
    ProgressRepo,
    today,
)
from app.db.repositories.users import UserRepo


@pytest.fixture()
def repos(db):
    UserRepo(db).create("user-one", user_id="user-one")
    UserRepo(db).create("user-two", user_id="user-two")
    return GoalRepo(db), MilestoneRepo(db), ProgressRepo(db)


def _date(offset: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=offset)).isoformat()


def test_create_and_get_goal(repos):
    goals, _, _ = repos
    goal = goals.create_goal(
        "user-one",
        title="Ship the example project",
        why="It makes the workflow real.",
        horizon="quarter",
        target_date=_date(30),
    )

    assert goal.id.startswith("goal_")
    assert goal.user_id == "user-one"
    assert goal.horizon == "quarter"
    assert goal.status == "active"
    assert goal.start_date == today()
    assert goal.achieved_at is None
    assert goals.get_goal("user-one", goal.id) == goal


def test_create_rejects_empty_title_and_bad_input(repos):
    goals, _, _ = repos

    with pytest.raises(ValueError):
        goals.create_goal("user-one", title="   ")
    with pytest.raises(ValueError):
        goals.create_goal("user-one", title="x" * 301)
    with pytest.raises(ValueError):
        goals.create_goal("user-one", title="ok", horizon="decade")
    with pytest.raises(ValueError):
        goals.create_goal("user-one", title="ok", target_date="2026/01/01")
    with pytest.raises(ValueError):
        goals.create_goal("user-one", title="ok", target_date="2026-02-30")


def test_parent_must_belong_to_the_same_user(repos):
    goals, _, _ = repos
    parent = goals.create_goal("user-one", title="Parent")
    child = goals.create_goal(
        "user-one", title="Child", parent_id=parent.id
    )
    assert child.parent_id == parent.id

    other = goals.create_goal("user-two", title="Someone else's goal")
    with pytest.raises(ValueError):
        goals.create_goal("user-one", title="Nope", parent_id=other.id)


def test_list_goals_filters_status_horizon_and_achieved(repos):
    goals, _, _ = repos
    active = goals.create_goal("user-one", title="Active", horizon="1y")
    paused = goals.create_goal("user-one", title="Paused", horizon="5y")
    achieved = goals.create_goal("user-one", title="Achieved", horizon="1y")
    abandoned = goals.create_goal("user-one", title="Abandoned", horizon="1y")
    goals.update_goal("user-one", paused.id, status="paused")
    goals.update_goal("user-one", achieved.id, status="achieved")
    goals.update_goal("user-one", abandoned.id, status="abandoned")

    default_ids = {goal.id for goal in goals.list_goals("user-one")}
    assert default_ids == {active.id, paused.id}

    all_visible = {goal.id for goal in goals.list_goals("user-one", include_achieved=True)}
    assert all_visible == {active.id, paused.id, achieved.id, abandoned.id}

    assert [g.id for g in goals.list_goals("user-one", status="achieved")] == [
        achieved.id
    ]
    all_ids = {g.id for g in goals.list_goals("user-one", status="all")}
    assert all_ids == {active.id, paused.id, achieved.id, abandoned.id}
    by_horizon = goals.list_goals("user-one", horizon="5y")
    assert [g.id for g in by_horizon] == [paused.id]
    with pytest.raises(ValueError):
        goals.list_goals("user-one", status="someday")


def test_list_goals_orders_by_target_date_with_undated_last(repos):
    goals, _, _ = repos
    undated = goals.create_goal("user-one", title="Undated")
    later = goals.create_goal("user-one", title="Later", target_date=_date(60))
    sooner = goals.create_goal("user-one", title="Sooner", target_date=_date(5))

    assert [goal.id for goal in goals.list_goals("user-one")] == [
        sooner.id,
        later.id,
        undated.id,
    ]


def test_update_goal_sets_and_clears_achieved_at(repos):
    goals, _, _ = repos
    goal = goals.create_goal("user-one", title="Finish the draft")

    achieved = goals.update_goal("user-one", goal.id, status="achieved", why="Done.")
    assert achieved.status == "achieved"
    assert achieved.achieved_at is not None
    assert achieved.why == "Done."

    reopened = goals.update_goal("user-one", goal.id, status="active")
    assert reopened.achieved_at is None


def test_update_goal_rejects_foreign_id(repos):
    goals, _, _ = repos
    foreign = goals.create_goal("user-two", title="Theirs")

    with pytest.raises(LookupError):
        goals.update_goal("user-one", foreign.id, title="Mine now")
    assert goals.get_goal("user-two", foreign.id).title == "Theirs"


def test_delete_goal_is_soft_and_idempotent(repos):
    goals, _, _ = repos
    goal = goals.create_goal("user-one", title="Temporary")

    goals.delete_goal("user-one", goal.id)
    with pytest.raises(LookupError):
        goals.get_goal("user-one", goal.id)
    goals.delete_goal("user-one", goal.id)
    assert goals.list_goals("user-one") == []


def test_delete_goal_does_not_delete_another_users_goal(repos):
    goals, _, _ = repos
    foreign = goals.create_goal("user-two", title="Keep me")

    with pytest.raises(LookupError):
        goals.delete_goal("user-one", foreign.id)
    assert goals.get_goal("user-two", foreign.id).id == foreign.id


def test_weighted_progress_and_idempotent_complete(repos):
    goals, milestones, _ = repos
    goal = goals.create_goal("user-one", title="Weighted")
    first = milestones.add_milestone("user-one", goal.id, title="One", weight=1.0)
    second = milestones.add_milestone("user-one", goal.id, title="Two", weight=2.0)
    milestones.add_milestone("user-one", goal.id, title="Three", weight=3.0)

    assert goals.progress_pct("user-one", goal.id) == 0.0

    done_first = milestones.complete_milestone("user-one", first.id)
    again = milestones.complete_milestone("user-one", first.id)
    assert done_first.status == "done"
    assert again.completed_at == done_first.completed_at

    milestones.complete_milestone("user-one", second.id)
    assert goals.progress_pct("user-one", goal.id) == pytest.approx(50.0)

    summary = goals.summary("user-one", goal.id)
    assert summary.milestone_total == 3
    assert summary.milestone_done == 2
    assert summary.progress_pct == pytest.approx(50.0)


def test_deleted_milestone_leaves_the_denominator(repos):
    goals, milestones, _ = repos
    goal = goals.create_goal("user-one", title="Trim")
    kept = milestones.add_milestone("user-one", goal.id, title="Kept", weight=1.0)
    removed = milestones.add_milestone("user-one", goal.id, title="Removed", weight=3.0)
    milestones.complete_milestone("user-one", kept.id)
    milestones.delete_milestone("user-one", removed.id)

    assert goals.progress_pct("user-one", goal.id) == 100.0
    assert [m.id for m in milestones.list_milestones("user-one", goal.id)] == [kept.id]


def test_next_milestone_prefers_due_date_and_skips_done(repos):
    goals, milestones, _ = repos
    goal = goals.create_goal("user-one", title="Next")
    undated = milestones.add_milestone("user-one", goal.id, title="Undated")
    later = milestones.add_milestone(
        "user-one", goal.id, title="Later", due_date=_date(20)
    )
    sooner = milestones.add_milestone(
        "user-one", goal.id, title="Sooner", due_date=_date(3)
    )

    assert goals.next_milestone("user-one", goal.id).id == sooner.id
    milestones.complete_milestone("user-one", sooner.id)
    assert goals.next_milestone("user-one", goal.id).id == later.id
    milestones.complete_milestone("user-one", later.id)
    assert goals.next_milestone("user-one", goal.id).id == undated.id
    milestones.complete_milestone("user-one", undated.id)
    assert goals.next_milestone("user-one", goal.id) is None


def test_milestone_validation(repos):
    goals, milestones, _ = repos
    goal = goals.create_goal("user-one", title="Validate")

    with pytest.raises(ValueError):
        milestones.add_milestone("user-one", goal.id, title="")
    with pytest.raises(ValueError):
        milestones.add_milestone("user-one", goal.id, title="ok", weight=0)
    with pytest.raises(ValueError):
        milestones.add_milestone("user-one", goal.id, title="ok", weight=1_001)
    with pytest.raises(ValueError):
        milestones.add_milestone("user-one", goal.id, title="ok", due_date="soon")
    with pytest.raises(LookupError):
        milestones.add_milestone("user-one", "goal_missing", title="ok")


def test_log_list_and_delete_progress(repos):
    goals, milestones, progress = repos
    goal = goals.create_goal("user-one", title="Journey")
    milestone = milestones.add_milestone("user-one", goal.id, title="Draft")

    first = progress.log_progress(
        "user-one",
        goal.id,
        note="Wrote the first page.",
        occurred_on=_date(-1),
        metric="pages",
        delta=1,
    )
    second = progress.log_progress(
        "user-one",
        goal.id,
        note="Wrote two more pages.",
        milestone_id=milestone.id,
        source="voice",
        metric="pages",
        delta=2,
    )

    assert first.occurred_on == _date(-1)
    assert first.source == "manual"
    assert second.source == "voice"
    assert second.milestone_id == milestone.id

    events = progress.list_progress("user-one", goal.id)
    assert [event.id for event in events] == [second.id, first.id]

    summary = goals.summary("user-one", goal.id)
    assert summary.event_count == 2
    assert summary.last_event_on == today()

    progress.delete_progress("user-one", second.id)
    assert [event.id for event in progress.list_progress("user-one", goal.id)] == [
        first.id
    ]
    with pytest.raises(LookupError):
        progress.delete_progress("user-one", second.id)


def test_progress_requires_owned_goal_and_owned_milestone(repos):
    goals, milestones, progress = repos
    mine = goals.create_goal("user-one", title="Mine")
    foreign = goals.create_goal("user-two", title="Theirs")
    foreign_milestone = milestones.add_milestone(
        "user-two", foreign.id, title="Their step"
    )

    with pytest.raises(LookupError):
        progress.log_progress("user-one", foreign.id, note="Sneaky")
    with pytest.raises(ValueError):
        progress.log_progress("user-one", mine.id, note="ok", milestone_id="ms_missing")
    with pytest.raises(ValueError):
        progress.log_progress(
            "user-one", mine.id, note="ok", milestone_id=foreign_milestone.id
        )
    with pytest.raises(ValueError):
        progress.log_progress("user-one", mine.id, note="")
    with pytest.raises(ValueError):
        progress.log_progress("user-one", mine.id, note="ok", source="invented")
    with pytest.raises(ValueError):
        progress.log_progress("user-one", mine.id, note="ok", metric="x" * 41)


def test_progress_list_is_capped_and_scoped(repos):
    goals, _, progress = repos
    goal = goals.create_goal("user-one", title="Cap")
    foreign = goals.create_goal("user-two", title="Foreign")
    progress.log_progress("user-two", foreign.id, note="Not visible")

    for index in range(3):
        progress.log_progress("user-one", goal.id, note=f"Entry {index}")

    assert len(progress.list_progress("user-one", goal.id, limit=2)) == 2
    assert len(progress.list_progress("user-one", goal.id, limit=500)) == 3
    with pytest.raises(LookupError):
        progress.list_progress("user-one", foreign.id)


def test_summary_days_remaining_and_overdue(repos):
    goals, _, _ = repos
    upcoming = goals.create_goal(
        "user-one", title="Upcoming", target_date=_date(10)
    )
    overdue = goals.create_goal("user-one", title="Overdue", target_date=_date(-2))
    undated = goals.create_goal("user-one", title="Undated")

    assert goals.summary("user-one", upcoming.id).days_remaining == 10
    assert goals.summary("user-one", overdue.id).days_remaining == -2
    assert goals.summary("user-one", undated.id).days_remaining is None


def test_detail_and_timeline(repos):
    goals, milestones, progress = repos
    first = goals.create_goal("user-one", title="First", target_date=_date(10))
    second = goals.create_goal("user-one", title="Second", target_date=_date(20))
    step_one = milestones.add_milestone(
        "user-one", first.id, title="Step one", due_date=_date(5)
    )
    step_two = milestones.add_milestone(
        "user-one", second.id, title="Step two", due_date=_date(15), weight=2
    )
    progress.log_progress("user-one", first.id, note="Started.", occurred_on=_date(-1))
    milestones.complete_milestone("user-one", step_one.id)

    detail = goals.detail("user-one", first.id)
    assert detail.goal.id == first.id
    assert [row.id for row in detail.milestones] == [step_one.id]
    assert [row.note for row in detail.events] == ["Started."]
    assert detail.summary.progress_pct == 100.0

    timeline = goals.timeline("user-one")
    assert [row.goal.id for row in timeline.goals] == [first.id, second.id]
    assert [row.id for row in timeline.milestones] == [step_one.id, step_two.id]
    assert timeline.events[0].goal_id == first.id


def test_timeline_excludes_achieved_goals_by_default(repos):
    goals, milestones, progress = repos
    active = goals.create_goal("user-one", title="Active")
    achieved = goals.create_goal("user-one", title="Achieved")
    goals.update_goal("user-one", achieved.id, status="achieved")
    milestones.add_milestone("user-one", achieved.id, title="Hidden step")
    progress.log_progress("user-one", achieved.id, note="Hidden event")

    default = goals.timeline("user-one")
    assert [row.goal.id for row in default.goals] == [active.id]
    assert default.milestones == []
    assert default.events == []

    full = goals.timeline("user-one", include_achieved=True)
    assert {row.goal.id for row in full.goals} == {active.id, achieved.id}
    assert len(full.milestones) == 1
    assert len(full.events) == 1


def test_user_isolation_across_entities(repos):
    goals, milestones, progress = repos
    mine = goals.create_goal("user-one", title="Mine")
    step = milestones.add_milestone("user-one", mine.id, title="Mine step")
    event = progress.log_progress("user-one", mine.id, note="Mine note")

    with pytest.raises(LookupError):
        goals.get_goal("user-two", mine.id)
    with pytest.raises(LookupError):
        milestones.get_milestone("user-two", step.id)
    with pytest.raises(LookupError):
        progress.get_progress("user-two", event.id)
    with pytest.raises(LookupError):
        goals.progress_pct("user-two", mine.id)
    with pytest.raises(LookupError):
        goals.summary("user-two", mine.id)
    with pytest.raises(LookupError):
        milestones.complete_milestone("user-two", step.id)

    assert goals.timeline("user-two").goals == []
    assert goals.list_goals("user-two") == []
