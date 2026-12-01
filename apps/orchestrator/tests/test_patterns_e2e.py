"""End-to-end proof of the Insights awareness loop.

The flow is the product promise: detect a recurring room routine from the
rollups, let the user name it, notice the next occurrence, deliver one
proactive note, and let feedback move confidence without a detector run
clobbering the user's decision. Every store here is a temp file, every clock is
explicit, and the timezone is UTC so the test cannot depend on the machine's
zone or on the wall-clock hour the suite happens to run at.

The plateau cycles through three values whose median is the design's 80/25.
That keeps the circular baseline's MAD wide enough that the return to 0 is not
also detected as a downward step; a flat plateau would merge the up and down
runs into one low-quality episode. The median remains exactly 80 light / 25
sound, so the asserted evidence is the routine the task describes.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from app.agent.prompts import build_system_prompt
from app.auth.pairing import PairingService
from app.config import Settings
from app.db.connection import connect_db, run_migrations
from app.db.constants import LOCAL_USER_ID, PRIMARY_ENTITY_ID
from app.db.repositories.conversations import ConversationRepo
from app.db.repositories.jobs import JobRepo
from app.db.repositories.patterns import EpisodeRepo, PatternRepo
from app.main import create_app
from app.patterns.context import build_awareness_context, build_prompt_summary
from app.patterns.jobs import ensure_pattern_jobs
from app.patterns.notify import ProactiveNotifier
from app.patterns.service import PatternService
from app.telemetry.connection import connect_host_db, connect_telemetry_db
from app.telemetry.host_schema import ensure_host_schema
from app.telemetry.schema import ensure_telemetry_schema

MINUTE_MS = 60_000
DAY_MS = 86_400_000

#: 21:16 UTC: the evening routine ended at 21:10 and six minutes back at the
#: baseline satisfy the detector's five-minute return hysteresis, so today is a
#: completed occurrence rather than an open run.
NOW = datetime(2026, 12, 1, 21, 16, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)

ONSET_MINUTE = 19 * 60 + 40
END_MINUTE = 21 * 60 + 10
SEED_START_MINUTE = 18 * 60 + 50
SEED_END_MINUTE = 23 * 60

#: Median 80 for light and 25 for sound; the spread suppresses a mirror-image
#: downward step when the routine returns to baseline.
LIGHT_CYCLE = (40.0, 80.0, 120.0)
SOUND_CYCLE = (16.65, 25.0, 33.35)

PATTERN_FIELDS = {
    "id",
    "name",
    "scope",
    "kind",
    "status",
    "confidence",
    "occurrence_count",
    "first_seen_ms",
    "last_seen_ms",
    "next_expected_ms",
    "summary",
    "signature",
    "schedule",
    "created_by",
    "notes",
    "updated_at",
}
EPISODE_FIELDS = {
    "id",
    "pattern_id",
    "scope",
    "kind",
    "start_ms",
    "end_ms",
    "score",
    "quality",
    "signals",
    "evidence",
    "status",
    "notified_at",
}


def _day_start_ms(now: datetime) -> int:
    return int(
        datetime(now.year, now.month, now.day, tzinfo=UTC).timestamp() * 1000
    )


def _room_row(
    bucket_ms: int,
    *,
    light: float,
    sound: float,
    temp: float = 27.0,
    hum: float = 50.0,
    press: float = 1013.0,
) -> tuple[object, ...]:
    """One fully covered 1m rollup: n=60 and every per-field count is 60."""
    return (
        bucket_ms,
        60,
        60,
        60,
        60,
        60,
        60,
        temp,
        temp,
        temp,
        hum,
        hum,
        hum,
        press,
        press,
        press,
        light,
        light,
        sound,
        sound,
        0.0,
        "idle",
    )


_ROOM_INSERT = """
INSERT OR REPLACE INTO telemetry_1m (
    bucket_ms, n, n_temp, n_hum, n_press, n_light, n_sound,
    temp_avg, temp_min, temp_max,
    hum_avg, hum_min, hum_max,
    press_avg, press_min, press_max,
    light_avg, light_max, sound_avg, sound_max,
    prox_avg, state_last
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _seed_telemetry(path, *, now: datetime = NOW, days: int = 14) -> None:
    """Seed ``days`` calendar days of the evening routine into a 1m store.

    Days are counted backwards from ``now``'s UTC date, so ``days=14`` includes
    today. Today is truncated at ``now`` so ``_signal_stats`` never sees a
    trailing gap that would silently discount the episode quality.
    """
    conn = connect_telemetry_db(path)
    ensure_telemetry_schema(conn)
    now_ms = int(now.timestamp() * 1000)
    day_start = _day_start_ms(now)
    rows: list[tuple[object, ...]] = []
    for offset in range(days):
        day = day_start - offset * DAY_MS
        for minute in range(SEED_START_MINUTE, SEED_END_MINUTE + 1):
            bucket_ms = day + minute * MINUTE_MS
            if bucket_ms > now_ms:
                continue
            if ONSET_MINUTE <= minute < END_MINUTE:
                index = (minute - ONSET_MINUTE) % len(LIGHT_CYCLE)
                light = LIGHT_CYCLE[index]
                sound = SOUND_CYCLE[index]
            else:
                light, sound = 0.0, 12.0
            rows.append(_room_row(bucket_ms, light=light, sound=sound))
    conn.executemany(_ROOM_INSERT, rows)
    conn.commit()
    conn.close()


def _ensure_host_store(path) -> None:
    conn = connect_host_db(path)
    ensure_host_schema(conn)
    conn.close()


def _today_onset_ms(now: datetime) -> int:
    return _day_start_ms(now) + ONSET_MINUTE * MINUTE_MS


def _prepare_flow(tmp_path):
    """Build isolated app/telemetry/host stores with one named routine."""
    app_db_path = tmp_path / "app.db"
    conn = connect_db(app_db_path)
    run_migrations(conn)
    ConversationRepo(conn).ensure_conversation(
        LOCAL_USER_ID, PRIMARY_ENTITY_ID
    )
    telemetry_path = tmp_path / "telemetry.db"
    host_path = tmp_path / "host.db"
    _ensure_host_store(host_path)
    _seed_telemetry(telemetry_path, now=NOW, days=14)
    service = PatternService(
        conn,
        telemetry_db_path=telemetry_path,
        host_db_path=host_path,
        timezone="UTC",
    )
    return conn, service, telemetry_path, host_path, app_db_path


def test_evening_light_pattern_end_to_end(tmp_path):
    conn, service, telemetry_path, _host_path, _app_db_path = _prepare_flow(
        tmp_path
    )

    # 1. Detect the routine: one candidate built from 14 clean occurrences.
    first = service.run_detection(now_ms=NOW_MS, notify=False)
    assert first == {
        "episodes": 14,
        "candidates": 1,
        "matched": 0,
        "notified": 0,
    }
    candidates = service.candidates()
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.status == "candidate"
    assert candidate.occurrence_count >= 5
    assert candidate.occurrence_count == 14
    variant = (candidate.signature_json or {})["variants"][0]
    assert variant["time_of_day"]["median_local"] == "19:40"
    assert {
        (signal["metric"], signal["direction"])
        for signal in variant["signals"]
    } == {("light", "up"), ("sound", "up")}
    assert candidate.confidence >= 0.5

    # 2. Name it. Naming is the user's signal, so confidence restarts at 0.5.
    named = service.name_pattern(
        candidate.id, "evening lights", notes="desk lamp"
    )
    assert named.status == "named"
    assert named.confidence == 0.5
    assert named.created_by == "user"

    # Today's episode is already part of the 14-day seed. Re-running the seed
    # is the plan's explicit "seed today's episode" step and must stay
    # idempotent (no duplicate episode rows).
    _seed_telemetry(telemetry_path, now=NOW, days=1)
    assert conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0] == 14

    # 3. Recur: the named pattern matches today's episode and one note lands.
    second = service.run_detection(now_ms=NOW_MS, notify=True)
    assert second["episodes"] == 14
    assert second["matched"] == 14
    assert second["notified"] == 1

    messages = conn.execute(
        "SELECT id, role, channel, content, meta_json FROM messages"
    ).fetchall()
    assert len(messages) == 1
    message = messages[0]
    assert message["role"] == "assistant"
    assert message["channel"] == "proactive"
    assert "evening lights" in message["content"]
    assert "lights on 90 min" in message["content"]
    assert "fan noise up" in message["content"]
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type = 'message'"
        ).fetchone()[0]
        == 1
    )

    today = conn.execute(
        "SELECT id, notified_at FROM episodes WHERE start_ms = ?",
        (_today_onset_ms(NOW),),
    ).fetchone()
    assert today is not None
    assert today["notified_at"] is not None
    assert json.loads(message["meta_json"])["episode_id"] == today["id"]

    # A second run must not duplicate the note or its sync row.
    third = service.run_detection(now_ms=NOW_MS, notify=True)
    assert third["notified"] == 0
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type = 'message'"
        ).fetchone()[0]
        == 1
    )

    # 4. Feedback: rejection lowers confidence, and a detector run must keep it.
    service.record_feedback(today["id"], "rejected")
    rejected = PatternRepo(conn).get(candidate.id)
    assert rejected.confidence == 0.4
    assert rejected.status == "named"
    assert rejected.name == "evening lights"

    service.run_detection(now_ms=NOW_MS, notify=False)
    preserved = PatternRepo(conn).get(candidate.id)
    assert preserved.confidence == 0.4
    assert preserved.status == "named"
    assert preserved.name == "evening lights"

    # Two confirmations move 0.4 -> 0.5 -> 0.6.
    service.record_feedback(today["id"], "confirmed")
    assert PatternRepo(conn).get(candidate.id).confidence == 0.5
    service.record_feedback(today["id"], "confirmed")
    assert PatternRepo(conn).get(candidate.id).confidence == 0.6
    assert PatternRepo(conn).get(candidate.id).status == "named"

    # 5. Quiet hours suppress a 23:30 local note.
    notifier = ProactiveNotifier(
        conn,
        user_id=LOCAL_USER_ID,
        timezone="UTC",
        quiet_hours=("22:00", "08:00"),
        max_per_day=3,
    )
    pattern = PatternRepo(conn).get(candidate.id)
    episode = EpisodeRepo(conn).get(today["id"])
    assert (
        notifier.notify(
            pattern,
            episode,
            now=datetime(2026, 12, 1, 23, 30, tzinfo=UTC),
        )
        is None
    )
    conn.close()


def test_patterns_api_end_to_end_wire_contract(tmp_path):
    conn, service, telemetry_path, host_path, app_db_path = _prepare_flow(
        tmp_path
    )
    counts = service.run_detection(now_ms=NOW_MS, notify=False)
    assert counts["candidates"] == 1
    candidate = service.candidates()[0]
    conn.close()

    settings = Settings(
        db_path=app_db_path,
        telemetry_db_path=telemetry_path,
        host_db_path=host_path,
        awareness_enabled=True,
        telemetry_source="new",
        cookie_secure=False,
    )
    app = create_app(settings)

    with TestClient(app) as client:
        # Auth: both catalogue reads require a paired device.
        assert client.get("/v1/patterns").status_code == 401
        assert (
            client.get(
                "/v1/patterns",
                headers={"Authorization": "Bearer not-a-real-token"},
            ).status_code
            == 401
        )
        assert client.get("/v1/patterns/candidates").status_code == 401

        pairing = PairingService(client.app.state.db)
        token = pairing.exchange(
            pairing.create_code(LOCAL_USER_ID), "e2e-device"
        ).token
        headers = {"Authorization": f"Bearer {token}"}

        listed = client.get("/v1/patterns", headers=headers)
        assert listed.status_code == 200
        assert set(listed.json()) == {"patterns"}
        assert len(listed.json()["patterns"]) == 1
        listed_pattern = listed.json()["patterns"][0]
        assert set(listed_pattern) == PATTERN_FIELDS
        assert listed_pattern["id"] == candidate.id
        assert listed_pattern["status"] == "candidate"
        assert listed_pattern["summary"]

        candidates = client.get("/v1/patterns/candidates", headers=headers)
        assert candidates.status_code == 200
        assert set(candidates.json()) == {"candidates"}
        assert [item["id"] for item in candidates.json()["candidates"]] == [
            candidate.id
        ]

        named = client.post(
            f"/v1/patterns/{candidate.id}/name",
            json={"name": "evening lights", "notes": "desk lamp"},
            headers=headers,
        )
        assert named.status_code == 200
        assert set(named.json()) == PATTERN_FIELDS
        assert named.json()["name"] == "evening lights"
        assert named.json()["status"] == "named"
        assert named.json()["confidence"] == 0.5
        assert named.json()["created_by"] == "user"

        # Naming promotes the candidate but does not relink its history; the
        # next detector pass is what attaches the occurrences. Drive that pass
        # with the deterministic analysis instant instead of the admin route
        # (which always uses the wall clock).
        bridge = PatternService(
            client.app.state.db,
            telemetry_db_path=telemetry_path,
            host_db_path=host_path,
            timezone="UTC",
        )
        relinked = bridge.run_detection(now_ms=NOW_MS, notify=False)
        assert relinked["matched"] == 14

        detail = client.get(f"/v1/patterns/{candidate.id}", headers=headers)
        assert detail.status_code == 200
        assert set(detail.json()) == {
            "pattern",
            "occurrences",
            "what_else_changed",
        }
        assert detail.json()["pattern"]["id"] == candidate.id
        occurrences = detail.json()["occurrences"]
        assert len(occurrences) == 14
        assert set(occurrences[0]) == EPISODE_FIELDS
        assert all(
            occurrence["pattern_id"] == candidate.id
            for occurrence in occurrences
        )
        assert isinstance(detail.json()["what_else_changed"], list)

        episode_id = occurrences[0]["id"]
        feedback = client.post(
            f"/v1/patterns/{candidate.id}/occurrences/{episode_id}/feedback",
            json={"verdict": "confirmed"},
            headers=headers,
        )
        assert feedback.status_code == 200
        assert set(feedback.json()) == EPISODE_FIELDS
        assert feedback.json()["status"] == "confirmed"
        assert feedback.json()["pattern_id"] == candidate.id
        refreshed = client.get(f"/v1/patterns/{candidate.id}", headers=headers)
        assert refreshed.json()["pattern"]["confidence"] == 0.6

        assert (
            client.get("/v1/patterns/p_missing", headers=headers).status_code
            == 404
        )


def test_pattern_jobs_context_and_prompt_wiring(db, tmp_path):
    # Scheduled jobs: two, idempotent, next_run in the future.
    created = ensure_pattern_jobs(db, timezone="UTC")
    assert len(created) == 2
    jobs = JobRepo(db).list()
    assert {job.name for job in jobs} == {"Patterns detect", "Patterns daily"}
    for job in jobs:
        assert job.next_run is not None
        upcoming = datetime.fromisoformat(job.next_run)
        if upcoming.tzinfo is None:
            upcoming = upcoming.replace(tzinfo=UTC)
        assert upcoming.astimezone(UTC) > datetime.now(UTC)
    assert ensure_pattern_jobs(db, timezone="UTC") == []
    assert len(JobRepo(db).list()) == 2

    # Context: a recent room/host reading plus today's episode and named
    # pattern. Seeded relative to the real clock because the context window is
    # "the last N hours", unlike detection's fixed analysis instant.
    now_ms = int(time.time() * 1000)
    telemetry_path = tmp_path / "telemetry.db"
    host_path = tmp_path / "host.db"
    telemetry = connect_telemetry_db(telemetry_path)
    ensure_telemetry_schema(telemetry)
    for offset in (1, 2):
        telemetry.execute(
            _ROOM_INSERT,
            _room_row(
                now_ms - offset * MINUTE_MS,
                light=0.0,
                sound=1.5,
                temp=27.1 - offset * 0.05,
                hum=74.0,
            ),
        )
    telemetry.commit()
    telemetry.close()

    host = connect_host_db(host_path)
    ensure_host_schema(host)
    host.execute(
        """
        INSERT INTO host_samples (
            ts_ms, cpu_pct, load1, mem_used_pct, mem_avail_mb, cpu_temp_c,
            disk_used_pct, ac_online, session_locked, wifi_rssi_dbm
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (now_ms - MINUTE_MS, 12.5, 0.4, 81.0, 1400.0, 63.0, 25.0, 1, 0, -48),
    )
    host.commit()
    host.close()

    start_ms = now_ms - 30 * MINUTE_MS
    pattern = PatternRepo(db).create(
        scope="room",
        kind="light_step",
        status="named",
        name="evening lights",
        signature_json={
            "version": 1,
            "variants": [
                {
                    "signals": [],
                    "order": [],
                    "duration": {"median_s": 5400},
                    "time_of_day": {"median_local": "19:40", "mad_min": 5},
                    "weekdays": [0, 1, 2],
                }
            ],
        },
        schedule_json={"days": "daily", "typical_duration_min": 90},
        confidence=0.6,
        occurrence_count=3,
        first_seen_ms=start_ms - DAY_MS,
        last_seen_ms=start_ms,
        dedupe_key="e2e:context",
    )
    EpisodeRepo(db).create(
        pattern_id=pattern.id,
        scope="room",
        kind="light_step",
        start_ms=start_ms,
        end_ms=start_ms + 20 * MINUTE_MS,
        score=1.0,
        quality=1.0,
        signals_json={
            "light": {
                "before": 0.0,
                "during": 80.0,
                "delta": 80.0,
                "start_ms": start_ms,
                "end_ms": start_ms + 20 * MINUTE_MS,
            }
        },
        evidence_json={"coverage": 1.0, "gap_count": 0},
        dedupe_key="e2e:context:episode",
    )

    context = build_awareness_context(
        db,
        telemetry_db_path=telemetry_path,
        host_db_path=host_path,
        window_hours=1,
        timezone="UTC",
    )
    assert context["room"] is not None
    assert context["host"] is not None
    assert context["episodes"]
    assert [item["id"] for item in context["patterns"]] == [pattern.id]

    summary = build_prompt_summary(context)
    assert "Room:" in summary
    assert "Host:" in summary
    assert "evening lights" in summary

    prompt = build_system_prompt(
        None,
        [],
        tool_names={"pattern_name"},
        awareness_summary=summary,
    )
    assert "Current situation:" in prompt
    assert "Room:" in prompt


def test_shadow_run_on_fourteen_days_reports_one_candidate(tmp_path):
    """Notifications disabled: the synthetic 14-day store yields one candidate."""
    conn, service, _telemetry_path, _host_path, _app_db_path = _prepare_flow(
        tmp_path
    )

    counts = service.run_detection(now_ms=NOW_MS, notify=False)

    assert counts == {
        "episodes": 14,
        "candidates": 1,
        "matched": 0,
        "notified": 0,
    }
    candidates = service.candidates()
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.occurrence_count == 14
    assert candidate.first_seen_ms < candidate.last_seen_ms
    assert (
        conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    )
    conn.close()


def test_named_pattern_with_no_new_occurrence_does_not_notify(tmp_path):
    """A day with no new episode must not announce yesterday's occurrence."""
    conn, service, _telemetry_path, _host_path, _app_db_path = _prepare_flow(
        tmp_path
    )
    service.run_detection(now_ms=NOW_MS, notify=False)
    candidate = service.candidates()[0]
    service.name_pattern(candidate.id, "evening lights")

    counts = service.run_detection(now_ms=NOW_MS + DAY_MS, notify=True)

    assert counts["matched"] >= 13
    assert counts["notified"] == 0
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM episodes WHERE notified_at IS NOT NULL"
        ).fetchone()[0]
        == 0
    )
    conn.close()
