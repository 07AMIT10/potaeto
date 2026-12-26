"""End-to-end proof of the Insights awareness loop on production-shape data.

The flow is the product promise: detect a recurring room routine from the
rollups, let the user name it, notice the next occurrence, deliver one
proactive note, and let feedback move confidence without a detector run
clobbering the user's decision. Every store here is a temp file, every clock is
a fixed epoch, and the timezone is UTC so the test cannot depend on the
machine's zone or on the wall-clock hour the suite happens to run at.

The seed is deliberately continuous rather than a short evening window: every
one of the 14 days carries a full 1440 minutes of ``telemetry_1m``, with light
0 everywhere except an 80 plateau from 19:40 to 21:10 and sound 12 rising to
25 for the same span. A short window leaves a gap from 23:00 to 18:50 and hides
the production failure mode: on continuous data the lights-off return sits
immediately behind the lights-on step, so an unwary merge chains the entire
fortnight into one episode and no night ever closes. With the detector's
up-only light/sound specs, direction-aware merge, and four-hour run cap, the
continuous store yields exactly one finished episode per evening. The flat
plateau is intentional: it is what a real lights-on routine looks like, and it
earns only the documented stuck discount (0.85), still above the 0.8 notify
gate.
"""

from __future__ import annotations

import json
import math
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
from app.modules.patterns.repo import EpisodeRepo, PatternRepo
from app.main import create_app
from app.modules.patterns.context import build_awareness_context, build_prompt_summary
from app.modules.patterns.jobs import ensure_pattern_jobs
from app.modules.patterns.notify import ProactiveNotifier
from app.modules.patterns.service import PatternService
from app.modules.telemetry.connection import connect_host_db, connect_telemetry_db
from app.modules.telemetry.host_schema import ensure_host_schema
from app.modules.telemetry.schema import ensure_telemetry_schema

MINUTE_MS = 60_000
DAY_MS = 86_400_000

#: 2026-11-01T00:00:00Z. A fixed, past epoch keeps the app's rollup maintenance
#: (which rebuilds the two most recent real-time minutes) from rewriting the
#: seeded store, and makes every local minute below a UTC minute.
BASE_MS = 1_793_491_200_000
SEED_DAYS = 14

#: Day 15, 12:00 UTC: after all 14 continuous days, before day 15's routine.
NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
NOW_MS = 1_794_744_000_000

ONSET_MINUTE = 19 * 60 + 40
END_MINUTE = 21 * 60 + 10

#: The design's routine: light 0 baseline, an 80 plateau; sound 12 baseline,
#: 25 during. Flat on purpose, matching a real lights-on / fan-on evening.
LIGHT_BASELINE = 0.0
LIGHT_DURING = 80.0
SOUND_BASELINE = 12.0
SOUND_DURING = 25.0

#: Secondary climate step: the room cools 0.7 C at lights-off and holds until
#: 09:00. The daily drift on the other climate metrics keeps them realistic
#: (not pinned) without crossing their own change-point thresholds.
CLIMATE_DROP_C = 0.7
CLIMATE_RETURN_MINUTE = 9 * 60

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


def _day_start_ms(day_index: int) -> int:
    """Start of the ``day_index``-th seeded day (0 is 2026-11-01)."""
    return BASE_MS + day_index * DAY_MS


def _onset_ms(day_index: int) -> int:
    return _day_start_ms(day_index) + ONSET_MINUTE * MINUTE_MS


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


def _seed_day(conn, day_start_ms: int) -> None:
    """Seed one continuous 24-hour day, all 1440 minute buckets, no gaps."""
    rows: list[tuple[object, ...]] = []
    for minute in range(24 * 60):
        if ONSET_MINUTE <= minute < END_MINUTE:
            light, sound = LIGHT_DURING, SOUND_DURING
        else:
            light, sound = LIGHT_BASELINE, SOUND_BASELINE
        rows.append(
            _room_row(day_start_ms + minute * MINUTE_MS, light=light, sound=sound)
        )
    conn.executemany(_ROOM_INSERT, rows)
    conn.commit()


def _seed_continuous(path, *, days: int = SEED_DAYS) -> None:
    """Seed ``days`` full calendar days of the evening routine, back to back."""
    conn = connect_telemetry_db(path)
    ensure_telemetry_schema(conn)
    for day_index in range(days):
        _seed_day(conn, _day_start_ms(day_index))
    conn.close()


def _add_day(path, day_index: int) -> None:
    """Append one more continuous day to an already seeded store."""
    conn = connect_telemetry_db(path)
    _seed_day(conn, _day_start_ms(day_index))
    conn.close()


def _climate_row(day_start_ms: int, minute: int) -> tuple[object, ...]:
    """One continuous minute with realistic climate and the overnight drop.

    Temp/hum/press follow small daily sinusoids so they are not pinned at a
    constant. At 21:10 (lights-off) the temperature steps down 0.7 C and holds
    until 09:00 the next morning, so the temp run is still beyond its baseline
    when the light run has finished. The drop is well above the 0.5 C temp
    spec even with the drift's MAD, so it is detected every night.
    """
    phase = 2 * math.pi * minute / 1440
    temp = 27.0 + 0.1 * math.sin(phase)
    hum = 50.0 + 2.0 * math.sin(phase + 0.7)
    press = 1013.0 + 1.2 * math.sin(phase + 1.3)
    if minute < CLIMATE_RETURN_MINUTE or minute >= END_MINUTE:
        temp -= CLIMATE_DROP_C
    if ONSET_MINUTE <= minute < END_MINUTE:
        light, sound = LIGHT_DURING, SOUND_DURING
    else:
        light, sound = LIGHT_BASELINE, SOUND_BASELINE
    return _room_row(
        day_start_ms + minute * MINUTE_MS,
        light=light,
        sound=sound,
        temp=temp,
        hum=hum,
        press=press,
    )


def _seed_climate_day(conn, day_start_ms: int) -> None:
    """Seed one continuous 24-hour day with the realistic climate profile."""
    conn.executemany(
        _ROOM_INSERT,
        [_climate_row(day_start_ms, minute) for minute in range(24 * 60)],
    )
    conn.commit()


def _seed_climate(path, *, days: int = SEED_DAYS, extra_minutes: int = 0) -> None:
    """Seed ``days`` climate days plus ``extra_minutes`` of the following day."""
    conn = connect_telemetry_db(path)
    ensure_telemetry_schema(conn)
    for day_index in range(days):
        _seed_climate_day(conn, _day_start_ms(day_index))
    if extra_minutes:
        conn.executemany(
            _ROOM_INSERT,
            [
                _climate_row(_day_start_ms(days), minute)
                for minute in range(extra_minutes)
            ],
        )
        conn.commit()
    conn.close()


def _add_climate_day(path, day_index: int) -> None:
    """Append one more continuous climate day to an already seeded store."""
    conn = connect_telemetry_db(path)
    _seed_climate_day(conn, _day_start_ms(day_index))
    conn.close()


def _ensure_host_store(path) -> None:
    conn = connect_host_db(path)
    ensure_host_schema(conn)
    conn.close()


def _prepare_flow(tmp_path, *, climate: bool = False, extra_minutes: int = 0):
    """Build isolated app/telemetry/host stores with a continuous 14-day seed."""
    app_db_path = tmp_path / "app.db"
    conn = connect_db(app_db_path)
    run_migrations(conn)
    ConversationRepo(conn).ensure_conversation(LOCAL_USER_ID, PRIMARY_ENTITY_ID)
    telemetry_path = tmp_path / "telemetry.db"
    host_path = tmp_path / "host.db"
    _ensure_host_store(host_path)
    if climate:
        _seed_climate(telemetry_path, days=SEED_DAYS, extra_minutes=extra_minutes)
    else:
        _seed_continuous(telemetry_path, days=SEED_DAYS)
    service = PatternService(
        conn,
        telemetry_db_path=telemetry_path,
        host_db_path=host_path,
        timezone="UTC",
    )
    return conn, service, telemetry_path, host_path, app_db_path


def test_continuous_evening_light_end_to_end(tmp_path):
    conn, service, telemetry_path, _host_path, _app_db_path = _prepare_flow(tmp_path)

    # 1. Detect from 14 continuous days. Exactly one finished episode per
    #    evening proves the lights-off return did not chain the fortnight.
    first = service.run_detection(now_ms=NOW_MS, notify=False)
    assert first == {
        "episodes": SEED_DAYS,
        "candidates": 1,
        "matched": 0,
        "notified": 0,
    }
    starts = [
        row[0]
        for row in conn.execute("SELECT start_ms FROM episodes ORDER BY start_ms")
    ]
    assert starts == [_onset_ms(day) for day in range(SEED_DAYS)]
    for row in conn.execute("SELECT evidence_json FROM episodes"):
        evidence = json.loads(row[0])
        assert evidence["gap_count"] == 0
        assert evidence["coverage"] == 1.0

    candidates = service.candidates()
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.status == "candidate"
    assert candidate.occurrence_count >= SEED_DAYS
    assert candidate.occurrence_count == SEED_DAYS
    variant = (candidate.signature_json or {})["variants"][0]
    assert variant["time_of_day"]["median_local"] == "19:40"
    assert {
        (signal["metric"], signal["direction"]) for signal in variant["signals"]
    } == {("light", "up"), ("sound", "up")}
    assert {signal["direction"] for signal in variant["signals"]} == {"up"}
    assert candidate.confidence >= 0.5

    # Name it. Naming is the user's signal, so confidence restarts at 0.5.
    named = service.name_pattern(candidate.id, "evening lights", notes="desk lamp")
    assert named.status == "named"
    assert named.confidence == 0.5
    assert named.created_by == "user"

    # 2. Day 15 arrives as another fully continuous day. While the routine is
    #    still running (20:00), it is one open episode row: not linked, not
    #    counted, not announced, and it does not fork a new row on re-scan.
    _add_day(telemetry_path, SEED_DAYS)
    open_start = _onset_ms(SEED_DAYS)
    open_now = _day_start_ms(SEED_DAYS) + 20 * 60 * MINUTE_MS
    opened = service.run_detection(now_ms=open_now, notify=True)
    assert opened["notified"] == 0
    rows = conn.execute(
        "SELECT id, ended, truncated, notified_at FROM episodes WHERE start_ms = ?",
        (open_start,),
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["ended"] == 0
    assert rows[0]["truncated"] == 0
    assert rows[0]["notified_at"] is None
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0] == 0

    rescanned = service.run_detection(now_ms=open_now + 5 * MINUTE_MS, notify=True)
    assert rescanned["notified"] == 0
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM episodes WHERE start_ms = ?",
            (open_start,),
        ).fetchone()[0]
        == 1
    )
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0

    # 3. The routine ended at 21:10. At 21:15 it is a completed occurrence
    #    inside the recency gate, so exactly one proactive note lands.
    closed_now = _day_start_ms(SEED_DAYS) + 21 * 60 * MINUTE_MS + 15 * MINUTE_MS
    closed = service.run_detection(now_ms=closed_now, notify=True)
    assert closed["notified"] == 1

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
        "SELECT id, ended, truncated, notified_at FROM episodes WHERE start_ms = ?",
        (open_start,),
    ).fetchone()
    assert today is not None
    assert today["ended"] == 1
    assert today["truncated"] == 0
    assert today["notified_at"] is not None
    assert json.loads(message["meta_json"])["episode_id"] == today["id"]

    # A second closed-run scan must not duplicate the note or its sync row.
    again = service.run_detection(now_ms=closed_now + 5 * MINUTE_MS, notify=True)
    assert again["notified"] == 0
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type = 'message'"
        ).fetchone()[0]
        == 1
    )

    # 4. Day 16 has no new episode. Running at 19:00 must not replay yesterday
    #    as a fresh note.
    next_day_now = _day_start_ms(SEED_DAYS + 1) + 19 * 60 * MINUTE_MS
    backlog = service.run_detection(now_ms=next_day_now, notify=True)
    assert backlog["notified"] == 0
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    notified = conn.execute(
        "SELECT start_ms FROM episodes WHERE notified_at IS NOT NULL"
    ).fetchall()
    assert [row[0] for row in notified] == [open_start]

    # 5. Feedback: a rejection lowers confidence and survives a detector run.
    service.record_feedback(today["id"], "rejected")
    rejected = PatternRepo(conn).get(candidate.id)
    assert rejected.confidence == 0.4
    assert rejected.status == "named"
    assert rejected.name == "evening lights"

    service.run_detection(now_ms=next_day_now, notify=False)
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

    # 6. Quiet hours suppress a 23:30 local note.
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
            now=datetime(2026, 11, 16, 23, 30, tzinfo=UTC),
        )
        is None
    )
    conn.close()


def test_climate_drop_does_not_open_the_light_episode(tmp_path):
    """A 0.7 C overnight drop is a secondary run, not the episode's terminus.

    This is the production shape the constant-climate seed could not reach:
    every evening the room cools at lights-off and holds until morning, so the
    temp run is still beyond its baseline when the light run ends and is then
    truncated by the climate cap. The episode must still be closed (its primary
    run ended), must still cluster, and must still notify.
    """
    conn, service, telemetry_path, _host_path, _app_db_path = _prepare_flow(
        tmp_path, climate=True, extra_minutes=12 * 60
    )

    # 1. Fourteen continuous evenings plus the next morning through the
    #    analysis instant. The extra morning is what keeps the last episode's
    #    trailing window from looking like a gap.
    first = service.run_detection(now_ms=NOW_MS, notify=False)
    assert first["candidates"] == 1

    light_rows = conn.execute(
        "SELECT start_ms, end_ms, ended, truncated, signals_json"
        " FROM episodes WHERE kind = 'light_step' ORDER BY start_ms"
    ).fetchall()
    assert len(light_rows) == SEED_DAYS
    assert [row["start_ms"] for row in light_rows] == [
        _onset_ms(day) for day in range(SEED_DAYS)
    ]
    assert all(row["ended"] == 1 for row in light_rows)
    assert all(row["truncated"] == 0 for row in light_rows)
    for row in light_rows:
        signals = json.loads(row["signals_json"])
        assert signals["light"]["delta"] > 0
        # The secondary temp step merged in, is downward, and holding
        # overnight makes it the truncated/open one that used to poison
        # ``all(run.ended)``.
        assert "temp" in signals
        assert signals["temp"]["delta"] < 0
        assert signals["temp"]["end_ms"] > signals["light"]["end_ms"]

    candidates = service.candidates()
    assert len(candidates) == 1  # no 0-candidate regression
    candidate = candidates[0]
    assert candidate.kind == "light_step"
    assert candidate.occurrence_count >= SEED_DAYS
    assert candidate.occurrence_count == SEED_DAYS
    assert candidate.first_seen_ms < candidate.last_seen_ms
    assert service.name_pattern(candidate.id, "evening lights").status == "named"

    # 2. Day 15 is another full continuous day. At 20:00 the light run is open:
    #    one row, no note, no sync change.
    _add_climate_day(telemetry_path, SEED_DAYS)
    day15 = _day_start_ms(SEED_DAYS)
    open_start = _onset_ms(SEED_DAYS)
    opened = service.run_detection(now_ms=day15 + 20 * 60 * MINUTE_MS, notify=True)
    assert opened["notified"] == 0
    rows = conn.execute(
        "SELECT ended, truncated, notified_at FROM episodes WHERE start_ms = ?",
        (open_start,),
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["ended"] == 0
    assert rows[0]["truncated"] == 0
    assert rows[0]["notified_at"] is None
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM sync_changes").fetchone()[0] == 0

    # 3. At 21:15 the light run has ended, and the primary-run fix keeps the
    #    episode closed even though the temp run is still open. The temp run
    #    is only five minutes old, below its 10-minute spec minimum, so it is
    #    not in the episode yet and carries no note: the note waits for the
    #    next scan rather than being poisoned by the secondary.
    at_2115 = service.run_detection(
        now_ms=day15 + 21 * 60 * MINUTE_MS + 15 * MINUTE_MS, notify=True
    )
    assert at_2115["notified"] == 0
    ended_row = conn.execute(
        "SELECT ended, truncated FROM episodes WHERE start_ms = ?",
        (open_start,),
    ).fetchone()
    assert ended_row["ended"] == 1
    assert ended_row["truncated"] == 0
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0

    # 4. The next scan (21:20) is still inside the 15-minute recency gate from
    #    the 21:10 lights-off, and the temp run now meets its minimum, so the
    #    complete multi-signal episode matches and exactly one note lands.
    closed = service.run_detection(
        now_ms=day15 + 21 * 60 * MINUTE_MS + 20 * MINUTE_MS, notify=True
    )
    assert closed["notified"] == 1

    messages = conn.execute("SELECT role, channel, content FROM messages").fetchall()
    assert len(messages) == 1
    message = messages[0]
    assert message["role"] == "assistant"
    assert message["channel"] == "proactive"
    assert "evening lights" in message["content"]
    assert "lights on 90 min" in message["content"]
    assert "fan noise up" in message["content"]
    assert "cooler" in message["content"]
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type = 'message'"
        ).fetchone()[0]
        == 1
    )
    notified_row = conn.execute(
        "SELECT ended, notified_at FROM episodes WHERE start_ms = ?",
        (open_start,),
    ).fetchone()
    assert notified_row["ended"] == 1
    assert notified_row["notified_at"] is not None

    # 5. Next day at 19:00 with no new episode: no backlog note.
    next_day_now = _day_start_ms(SEED_DAYS + 1) + 19 * 60 * MINUTE_MS
    backlog = service.run_detection(now_ms=next_day_now, notify=True)
    assert backlog["notified"] == 0
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    notified = conn.execute(
        "SELECT start_ms FROM episodes WHERE notified_at IS NOT NULL"
    ).fetchall()
    assert [row[0] for row in notified] == [open_start]
    conn.close()


def test_recency_gate_blocks_a_backlog_note(tmp_path):
    """An old, un-notified occurrence must not arrive as "it happened today"."""
    conn, service, _telemetry_path, _host_path, _app_db_path = _prepare_flow(tmp_path)
    service.run_detection(now_ms=NOW_MS, notify=False)
    candidate = service.candidates()[0]
    service.name_pattern(candidate.id, "evening lights")

    # Next day at 19:00, before the routine starts. Every matched occurrence
    # (the most recent ended yesterday at 21:10) is hours outside the 15-minute
    # recency window, so the run links them but sends nothing.
    backlog_now = _day_start_ms(SEED_DAYS) + 19 * 60 * MINUTE_MS
    result = service.run_detection(now_ms=backlog_now, notify=True)

    assert result["matched"] >= SEED_DAYS - 1
    assert result["notified"] == 0
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM episodes WHERE notified_at IS NOT NULL"
        ).fetchone()[0]
        == 0
    )
    conn.close()


def test_patterns_api_end_to_end_wire_contract(tmp_path):
    conn, service, telemetry_path, host_path, app_db_path = _prepare_flow(tmp_path)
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
        token = pairing.exchange(pairing.create_code(LOCAL_USER_ID), "e2e-device").token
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
        assert relinked["matched"] == SEED_DAYS

        detail = client.get(f"/v1/patterns/{candidate.id}", headers=headers)
        assert detail.status_code == 200
        assert set(detail.json()) == {
            "pattern",
            "occurrences",
            "what_else_changed",
        }
        assert detail.json()["pattern"]["id"] == candidate.id
        occurrences = detail.json()["occurrences"]
        assert len(occurrences) == SEED_DAYS
        assert set(occurrences[0]) == EPISODE_FIELDS
        assert all(
            occurrence["pattern_id"] == candidate.id for occurrence in occurrences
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

        assert client.get("/v1/patterns/p_missing", headers=headers).status_code == 404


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


def test_shadow_run_on_continuous_fourteen_days_reports_one_candidate(tmp_path):
    """Notifications disabled: the continuous 14-day store yields one candidate."""
    conn, service, _telemetry_path, _host_path, _app_db_path = _prepare_flow(tmp_path)

    counts = service.run_detection(now_ms=NOW_MS, notify=False)

    assert counts == {
        "episodes": SEED_DAYS,
        "candidates": 1,
        "matched": 0,
        "notified": 0,
    }
    candidates = service.candidates()
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.occurrence_count == SEED_DAYS
    assert candidate.first_seen_ms < candidate.last_seen_ms
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    # One finished episode per seeded evening, zero false chains.
    starts = [
        row[0]
        for row in conn.execute("SELECT start_ms FROM episodes ORDER BY start_ms")
    ]
    assert starts == [_onset_ms(day) for day in range(SEED_DAYS)]
    assert all(
        json.loads(row[0])["gap_count"] == 0
        for row in conn.execute("SELECT evidence_json FROM episodes")
    )
    conn.close()
