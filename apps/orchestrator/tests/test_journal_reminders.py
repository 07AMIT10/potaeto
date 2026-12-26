"""Reminder workflow builder + scheduler seeding + ICS/settings (Task 9).

Synthetic only: example.com is the public-origin fixture and no real
Telegram/calendar delivery happens — the workflow dict and the jobs table
are the contract under test.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.db.repositories.jobs import JobRepo
from app.modules.journal.repo import JournalRepo
from app.db.repositories.users import UserRepo
from app.modules.journal.reminders import (
    MISSED_DAY_JOB_KEY,
    MISSED_DAY_NUDGE_TEXT,
    MISSED_DAY_TOOL,
    PHONE_DEEP_LINK,
    REMINDER_JOB_KEY,
    build_daily_workflow,
    build_missed_day_workflow,
    build_reminder_text,
    reminder_cron,
    run_journal_missed_day_check,
    seed_journal_missed_day_job,
    seed_journal_reminder_job,
    sync_journal_missed_day_job,
    sync_journal_reminder_job,
)

PREFIX = "/v1/journal"
PUBLIC_URL = "https://journal.example.com"
SETTINGS = {"reminder_time": "21:30", "timezone": "America/New_York"}


def _jobs(db):
    return [j for j in JobRepo(db).list() if j.idempotency_key == REMINDER_JOB_KEY]


# -- workflow builder -------------------------------------------------------


def test_workflow_notify_step_contains_both_links():
    workflow = build_daily_workflow(SETTINGS, PUBLIC_URL)
    steps = workflow["steps"]
    assert len(steps) == 1
    step = steps[0]
    assert step["type"] == "notify"
    assert step["channel"] == "telegram"
    assert PHONE_DEEP_LINK in step["text"]
    assert f"{PUBLIC_URL}/journal/record" in step["text"]
    assert step["text"] == build_reminder_text(PUBLIC_URL)


def test_workflow_omits_laptop_link_without_public_url():
    text = build_reminder_text("")
    assert PHONE_DEEP_LINK in text
    assert "/journal/record" in text  # phone link carries the path
    assert "laptop" not in text.lower()


def test_public_url_trailing_slash_is_normalized():
    text = build_reminder_text(f"{PUBLIC_URL}/")
    assert f"{PUBLIC_URL}/journal/record" in text
    assert f"{PUBLIC_URL}//journal/record" not in text


def test_reminder_cron_matches_local_time():
    assert reminder_cron(SETTINGS) == "30 21 * * *"
    assert reminder_cron({"reminder_time": "06:05", "timezone": "UTC"}) == "5 6 * * *"


def test_builder_rejects_bad_time_and_timezone():
    with pytest.raises(ValueError):
        build_daily_workflow({"reminder_time": "24:00", "timezone": "UTC"}, PUBLIC_URL)
    with pytest.raises(ValueError):
        build_daily_workflow({"reminder_time": "21:30", "timezone": "Not/AZone"}, PUBLIC_URL)


def test_builder_accepts_camel_case_settings():
    workflow = build_daily_workflow(
        {"reminderTime": "07:15", "timezone": "Europe/London"}, PUBLIC_URL
    )
    assert workflow["steps"][0]["type"] == "notify"


def test_missed_day_copy_is_compassionate_and_silent_after_one_nudge():
    assert "streak" in MISSED_DAY_NUDGE_TEXT.lower()
    assert "silence" in MISSED_DAY_NUDGE_TEXT.lower()


# -- scheduler seeding (patterns/wearables shape) ---------------------------


def test_seed_creates_disabled_job_once(db):
    created = seed_journal_reminder_job(db, SETTINGS, PUBLIC_URL)
    assert len(created) == 1
    seeded = _jobs(db)
    assert len(seeded) == 1
    job = seeded[0]
    assert job.enabled == 0
    assert job.next_run is None
    assert job.schedule == "30 21 * * *"
    assert job.timezone == "America/New_York"
    assert job.workflow_json["steps"][0]["type"] == "notify"

    # Seeding again is a no-op and never duplicates or rewrites the row.
    assert seed_journal_reminder_job(db, SETTINGS, PUBLIC_URL) == []
    assert len(_jobs(db)) == 1


def test_seed_never_touches_an_enabled_job(db):
    sync_journal_reminder_job(db, SETTINGS, PUBLIC_URL)
    enabled = _jobs(db)[0]
    seed_journal_reminder_job(db, {"reminder_time": "06:00", "timezone": "UTC"}, PUBLIC_URL)
    after = _jobs(db)[0]
    assert after.enabled == 1
    assert after.schedule == enabled.schedule
    assert after.timezone == enabled.timezone


def test_sync_enables_and_updates_schedule_timezone_workflow(db):
    seed_journal_reminder_job(db, SETTINGS, PUBLIC_URL)
    sync_journal_reminder_job(
        db, {"reminder_time": "06:05", "timezone": "Europe/London"}, PUBLIC_URL
    )
    jobs = _jobs(db)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.enabled == 1
    assert job.schedule == "5 6 * * *"
    assert job.timezone == "Europe/London"
    assert job.next_run  # computed, in stored UTC text form
    assert f"{PUBLIC_URL}/journal/record" in job.workflow_json["steps"][0]["text"]


def test_sync_creates_enabled_job_when_missing(db):
    created = sync_journal_reminder_job(db, SETTINGS, PUBLIC_URL)
    assert len(created) == 1
    assert _jobs(db)[0].enabled == 1


# -- settings API wiring ----------------------------------------------------


def _use_public_url(client):
    client.app.state.settings = dataclasses.replace(
        client.app.state.settings, journal_public_url=PUBLIC_URL
    )


def test_settings_defaults(client, auth_headers):
    resp = client.get(f"{PREFIX}/settings", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["reminder_time"] == "21:30"
    assert body["timezone"]  # system-tz fallback is a valid IANA name


def test_put_settings_enables_reminder_job(client, auth_headers, api_db):
    _use_public_url(client)
    resp = client.put(
        f"{PREFIX}/settings",
        json={"reminder_time": "06:05", "timezone": "Europe/London"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    jobs = _jobs(api_db)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.enabled == 1
    assert job.schedule == "5 6 * * *"
    assert job.timezone == "Europe/London"
    text = job.workflow_json["steps"][0]["text"]
    assert PHONE_DEEP_LINK in text
    assert f"{PUBLIC_URL}/journal/record" in text


# -- ICS feed (landed in Task 2; verified here against saved settings) ------


def test_ics_dtstart_carries_settings_timezone(client, auth_headers):
    client.put(
        f"{PREFIX}/settings",
        json={"reminder_time": "21:30", "timezone": "America/New_York"},
        headers=auth_headers,
    )
    token = client.post(
        f"{PREFIX}/settings/reminder-token/rotate", headers=auth_headers
    ).json()["token"]
    resp = client.get(f"{PREFIX}/reminder.ics?token={token}")
    assert resp.status_code == 200
    assert "DTSTART;TZID=America/New_York:" in resp.text
    assert "T213000" in resp.text


# -- Android manifest / intent wiring (no device in CI; assert the contract) --

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_android_manifest_declares_record_deep_link_and_exact_alarm():
    manifest = (
        REPO_ROOT / "src-tauri/gen/android/app/src/main/AndroidManifest.xml"
    ).read_text()
    assert 'android:name="android.permission.SCHEDULE_EXACT_ALARM"' in manifest
    assert 'android:scheme="potaeto"' in manifest
    assert 'android:host="journal"' in manifest
    assert 'android:pathPrefix="/record"' in manifest
    assert "android.intent.action.VIEW" in manifest


def test_main_activity_translates_intent_to_record_hash():
    main = (
        REPO_ROOT
        / "src-tauri/gen/android/app/src/main/java/com/potaeto/app/MainActivity.kt"
    ).read_text()
    assert "#/journal/record" in main
    assert "onNewIntent" in main
    # Cold-start race fix: delivery is re-triggered from onCreate (after
    # the pending flag is set) and onResume, not only onWebViewCreate.
    assert main.count("scheduleJournalRecordRoute()") >= 4
    receiver = (
        REPO_ROOT
        / "src-tauri/plugins/tauri-plugin-journal/android/src/main/java/com/potaeto/journal/JournalBootReceiver.kt"
    ).read_text()
    assert "potaeto://journal/record" in receiver


# -- missed-day next-morning nudge (spec §9) -------------------------------
#
# Stored reminder tz is America/New_York (EDT, UTC-4 in June). NOW is
# 2026-06-16T12:00Z = 08:00 EDT on Jun 16, so "yesterday" is Jun 15 EDT.

NOW_EDT_MORNING = datetime(2026, 6, 16, 12, 0, tzinfo=UTC)


def _missed_jobs(db):
    return [j for j in JobRepo(db).list() if j.idempotency_key == MISSED_DAY_JOB_KEY]


def _user_with_settings(db, uid="u1", tz="America/New_York"):
    UserRepo(db).create(uid, user_id=uid)
    repo = JournalRepo(db)
    repo.set_settings(uid, {"reminder_time": "21:30", "timezone": tz})
    return repo


def _entry(repo, uid, entry_id, captured_at):
    return repo.create_entry(
        uid,
        {
            "entry_id": entry_id,
            "device_id": "dev-1",
            "session_id": f"sess-{entry_id}",
            "captured_at": captured_at,
            "tz_offset_min": -240,
            "modality": "video",
        },
    )


async def test_missed_day_fires_once_then_noops_same_day(db):
    _user_with_settings(db)
    sent: list[str] = []

    async def send(text):
        sent.append(text)
        return True

    first = await run_journal_missed_day_check(db, now=NOW_EDT_MORNING, send=send)
    assert first["sent"] == 1
    assert sent == [MISSED_DAY_NUDGE_TEXT]

    second = await run_journal_missed_day_check(db, now=NOW_EDT_MORNING, send=send)
    assert second["sent"] == 0
    assert sent == [MISSED_DAY_NUDGE_TEXT]  # idempotent per day: no double-send


async def test_missed_day_no_fire_when_entry_captured_yesterday(db):
    repo = _user_with_settings(db)
    _entry(repo, "u1", "j_yesterday", "2026-06-15T20:00:00-04:00")
    sent: list[str] = []

    async def send(text):
        sent.append(text)
        return True

    result = await run_journal_missed_day_check(db, now=NOW_EDT_MORNING, send=send)
    assert result["sent"] == 0
    assert sent == []


async def test_missed_day_timezone_edge_uses_stored_tz_not_utc(db):
    # 23:30 EDT on Jun 15 is already Jun 16 in UTC, but it is still
    # "yesterday" in the stored reminder tz — must count, no nudge.
    repo = _user_with_settings(db)
    _entry(repo, "u1", "j_late", "2026-06-15T23:30:00-04:00")
    sent: list[str] = []

    async def send(text):
        sent.append(text)
        return True

    result = await run_journal_missed_day_check(db, now=NOW_EDT_MORNING, send=send)
    assert result["sent"] == 0
    assert sent == []


async def test_missed_day_entry_today_does_not_cover_yesterday(db):
    # Only an entry at 01:00 EDT today (Jun 16): yesterday Jun 15 was
    # missed, so the nudge fires.
    repo = _user_with_settings(db)
    _entry(repo, "u1", "j_today", "2026-06-16T01:00:00-04:00")
    sent: list[str] = []

    async def send(text):
        sent.append(text)
        return True

    result = await run_journal_missed_day_check(db, now=NOW_EDT_MORNING, send=send)
    assert result["sent"] == 1
    assert sent == [MISSED_DAY_NUDGE_TEXT]


async def test_missed_day_send_failure_releases_claim_for_retry(db):
    _user_with_settings(db)
    attempts = {"n": 0}

    async def flaky(text):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("telegram down")
        return True

    with pytest.raises(RuntimeError):
        await run_journal_missed_day_check(db, now=NOW_EDT_MORNING, send=flaky)
    result = await run_journal_missed_day_check(db, now=NOW_EDT_MORNING, send=flaky)
    assert result["sent"] == 1
    assert attempts["n"] == 2


def test_missed_day_workflow_is_single_internal_tool_step():
    workflow = build_missed_day_workflow()
    assert workflow["steps"] == [
        {"type": "tool", "tool": MISSED_DAY_TOOL, "arguments": {}}
    ]


def test_missed_day_seed_disabled_then_sync_enables(db):
    seed_journal_missed_day_job(db, SETTINGS, PUBLIC_URL)
    seeded = _missed_jobs(db)
    assert len(seeded) == 1
    assert seeded[0].enabled == 0
    assert seeded[0].next_run is None
    assert seeded[0].schedule == "0 8 * * *"

    assert seed_journal_missed_day_job(db, SETTINGS, PUBLIC_URL) == []
    assert len(_missed_jobs(db)) == 1

    sync_journal_missed_day_job(
        db, {"reminder_time": "06:05", "timezone": "Europe/London"}, PUBLIC_URL
    )
    jobs = _missed_jobs(db)
    assert len(jobs) == 1
    assert jobs[0].enabled == 1
    assert jobs[0].timezone == "Europe/London"
    assert jobs[0].schedule == "0 8 * * *"
    assert jobs[0].next_run


def test_put_settings_enables_missed_day_job_too(client, auth_headers, api_db):
    _use_public_url(client)
    resp = client.put(
        f"{PREFIX}/settings",
        json={"reminder_time": "06:05", "timezone": "Europe/London"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    jobs = _missed_jobs(api_db)
    assert len(jobs) == 1
    assert jobs[0].enabled == 1
    assert jobs[0].timezone == "Europe/London"


async def test_journal_tool_fires_once_via_job_tool_map(db):
    from app.modules.journal.tools import JournalTools

    _user_with_settings(db)
    sent: list[str] = []

    async def send(text):
        sent.append(text)
        return True

    tools = JournalTools(db, send=send)
    result = await tools.journal_missed_day()
    assert result["sent"] == 1
    assert sent == [MISSED_DAY_NUDGE_TEXT]
    # The job map carries only the internal tool, like wearables_rollup.
    assert set(tools.as_job_tool_map()) == {MISSED_DAY_TOOL}


def test_factory_registers_missed_day_tool_only_for_job_runner(db):
    from app.agent.factory import build_tool_registry

    plain = build_tool_registry(db)
    assert MISSED_DAY_TOOL not in plain
    jobs = build_tool_registry(db, include_journal_jobs=True)
    assert MISSED_DAY_TOOL in jobs


def test_token_rotation_invalidates_old_token(client, auth_headers):
    first = client.post(
        f"{PREFIX}/settings/reminder-token/rotate", headers=auth_headers
    ).json()["token"]
    assert client.get(f"{PREFIX}/reminder.ics?token={first}").status_code == 200
    second = client.post(
        f"{PREFIX}/settings/reminder-token/rotate", headers=auth_headers
    ).json()["token"]
    assert second != first
    assert client.get(f"{PREFIX}/reminder.ics?token={first}").status_code == 401
    assert client.get(f"{PREFIX}/reminder.ics?token={second}").status_code == 200


# -- pipeline job seeding (final fix wave, blocker 1) --------------------------


def test_seed_pipeline_job_enabled_quarter_hour_once(db):
    from app.modules.journal.reminders import (
        PIPELINE_JOB_KEY,
        build_pipeline_workflow,
        seed_journal_pipeline_job,
    )

    created = seed_journal_pipeline_job(db, SETTINGS)
    assert len(created) == 1
    jobs = [j for j in JobRepo(db).list() if j.idempotency_key == PIPELINE_JOB_KEY]
    assert len(jobs) == 1
    job = jobs[0]
    assert job.enabled == 1
    assert job.schedule == "*/15 * * * *"
    assert job.timezone == "America/New_York"
    assert job.next_run
    assert job.workflow_json == build_pipeline_workflow()
    assert job.workflow_json["steps"] == [{"type": "journal_pipeline"}]

    # Re-seed never modifies/duplicates the existing (possibly edited) job.
    assert seed_journal_pipeline_job(db, {"timezone": "UTC"}) == []
    jobs2 = [j for j in JobRepo(db).list() if j.idempotency_key == PIPELINE_JOB_KEY]
    assert len(jobs2) == 1
    assert jobs2[0].id == job.id
    assert jobs2[0].schedule == "*/15 * * * *"
    assert jobs2[0].enabled == 1


def test_boot_seeds_enabled_pipeline_job_when_scheduler_on():
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app

    app = create_app(Settings(db_path=":memory:", scheduler_enabled=True))
    with TestClient(app):
        jobs = [
            j
            for j in JobRepo(app.state.db).list()
            if j.idempotency_key == "journal.pipeline.v1"
        ]
        assert len(jobs) == 1
        assert jobs[0].enabled == 1
        assert jobs[0].schedule == "*/15 * * * *"
        assert jobs[0].workflow_json["steps"][0]["type"] == "journal_pipeline"
