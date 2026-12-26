"""API and service tests for the Insights awareness layer.

The router must keep working without telemetry stores: list/name/feedback are
app-DB-only routes, and only detection needs the sensor databases. These tests
seed the app DB directly so they never depend on live telemetry.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime

import pytest

from app.modules.patterns.repo import EpisodeRepo, PatternRepo
from app.modules.patterns.service import DetectionBusy, PatternService

MILLISECONDS_PER_DAY = 86_400_000
MINUTE_MS = 60_000


def _at(hour: int, minute: int, *, day: int = 2) -> int:
    return int(
        datetime(2026, 12, day, hour, minute, tzinfo=UTC).timestamp() * 1000
    )


class _RecordingNotifier:
    """Stand-in for Task 6's notifier; records each accepted episode."""

    def __init__(self) -> None:
        self.episode_ids: list[str] = []

    def notify(self, pattern, episode, now=None):
        del now
        self.episode_ids.append(episode.id)
        return object()


def _seed_light_routine(path, *, now_ms: int, days: int = 6) -> None:
    """Seed six evening light steps into a fresh telemetry store.

    Each day has 40 flat baseline minutes, a 90-minute light step, and 20
    returned minutes, so detection sees a clean, fully covered episode with no
    gaps. The plateau cycles through three values: that keeps its median/MAD
    wide enough that the return to baseline is not also detected as a separate
    downward step, which would merge both runs into one low-quality episode.
    The routine sits at 19:40 UTC every day, including the analysis day, so a
    run at 21:20 sees a just-ended occurrence inside the notification window.
    """
    from app.modules.telemetry.connection import connect_telemetry_db
    from app.modules.telemetry.schema import ensure_telemetry_schema

    conn = connect_telemetry_db(path)
    ensure_telemetry_schema(conn)
    day_start = (now_ms // MILLISECONDS_PER_DAY) * MILLISECONDS_PER_DAY
    onset_of_day = (19 * 60 + 40) * MINUTE_MS
    plateau = (80.0, 115.0, 150.0)
    rows: list[tuple[int, int, int, float, float]] = []
    for offset in range(days):
        onset = day_start - offset * MILLISECONDS_PER_DAY + onset_of_day
        for minute in range(onset - 40 * MINUTE_MS, onset, MINUTE_MS):
            rows.append((minute, 12, 12, 10.0, 10.0))
        for index in range(90):
            value = plateau[index % len(plateau)]
            rows.append((onset + index * MINUTE_MS, 12, 12, value, value))
        for minute in range(
            onset + 90 * MINUTE_MS, onset + 110 * MINUTE_MS, MINUTE_MS
        ):
            rows.append((minute, 12, 12, 10.0, 10.0))
    conn.executemany(
        "INSERT OR REPLACE INTO telemetry_1m"
        " (bucket_ms, n, n_light, light_avg, light_max)"
        " VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def _pattern(repo: PatternRepo, **overrides):
    fields = {
        "scope": "room",
        "kind": "light_step",
        "status": "candidate",
        "signature_json": {"version": 1, "variants": []},
        "schedule_json": {},
        "confidence": 0.5,
        "occurrence_count": 6,
        "first_seen_ms": 1,
        "last_seen_ms": 2,
        "dedupe_key": "room:light_step:evening",
    }
    fields.update(overrides)
    # A missing signature would be rejected; callers override when needed.
    fields.setdefault("signature_json", {"version": 1, "variants": []})
    return repo.create(**fields)


def test_list_and_name_candidate(client, auth_headers, api_db, tmp_path, monkeypatch):
    repo = PatternRepo(api_db)
    pattern = repo.create(
        scope="room", kind="light_step", status="candidate",
        signature_json={"version": 1, "variants": []}, schedule_json={},
        confidence=0.5, occurrence_count=6, first_seen_ms=1, last_seen_ms=2,
        dedupe_key="room:light_step:evening",
    )
    listed = client.get("/v1/patterns", headers=auth_headers)
    assert listed.status_code == 200
    assert listed.json()["patterns"][0]["id"] == pattern.id
    named = client.post(
        f"/v1/patterns/{pattern.id}/name",
        json={"name": "evening lights", "notes": "desk lamp"},
        headers=auth_headers,
    )
    assert named.status_code == 200
    assert named.json()["name"] == "evening lights"
    assert named.json()["status"] == "named"


def test_unknown_pattern_is_404(client, auth_headers):
    assert client.get("/v1/patterns/p_missing", headers=auth_headers).status_code == 404


def test_feedback_requires_known_episode(client, auth_headers):
    response = client.post(
        "/v1/patterns/p1/occurrences/e_missing/feedback",
        json={"verdict": "confirmed"},
        headers=auth_headers,
    )
    assert response.status_code == 404


def test_candidates_are_listed_separately(client, auth_headers, api_db):
    repo = PatternRepo(api_db)
    candidate = _pattern(repo, dedupe_key="room:light_step:a")
    _pattern(
        repo,
        status="named",
        name="evening lights",
        dedupe_key="room:light_step:b",
    )

    response = client.get("/v1/patterns/candidates", headers=auth_headers)

    assert response.status_code == 200
    assert [item["id"] for item in response.json()["candidates"]] == [candidate.id]
    assert response.json()["candidates"][0]["summary"]


def test_patch_and_status_filter(client, auth_headers, api_db):
    repo = PatternRepo(api_db)
    pattern = _pattern(repo, dedupe_key="room:light_step:filter")

    patched = client.patch(
        f"/v1/patterns/{pattern.id}",
        json={"status": "ignored", "notes": "not a pattern"},
        headers=auth_headers,
    )

    assert patched.status_code == 200
    assert patched.json()["status"] == "ignored"
    assert patched.json()["notes"] == "not a pattern"
    filtered = client.get("/v1/patterns?status=ignored", headers=auth_headers)
    assert [item["id"] for item in filtered.json()["patterns"]] == [pattern.id]
    scoped = client.get("/v1/patterns?scope=system", headers=auth_headers)
    assert scoped.json()["patterns"] == []


def test_feedback_adjusts_confidence_and_pauses(client, auth_headers, api_db):
    pattern = _pattern(PatternRepo(api_db), status="named", confidence=0.5)
    episode = EpisodeRepo(api_db).create(
        pattern_id=pattern.id,
        scope="room",
        kind="light_step",
        start_ms=10,
        end_ms=20,
        signals_json={},
        evidence_json={},
        dedupe_key="ep:1",
    )

    first = client.post(
        f"/v1/patterns/{pattern.id}/occurrences/{episode.id}/feedback",
        json={"verdict": "rejected"},
        headers=auth_headers,
    )
    assert first.status_code == 200
    assert first.json()["status"] == "rejected"
    assert PatternRepo(api_db).get(pattern.id).confidence == 0.4

    second = client.post(
        f"/v1/patterns/{pattern.id}/occurrences/{episode.id}/feedback",
        json={"verdict": "rejected"},
        headers=auth_headers,
    )
    assert second.status_code == 200
    refreshed = PatternRepo(api_db).get(pattern.id)
    assert refreshed.confidence == 0.3
    assert refreshed.status == "paused"


def test_feedback_rejects_foreign_episode(client, auth_headers, api_db):
    pattern = _pattern(PatternRepo(api_db), status="named")
    other = _pattern(PatternRepo(api_db), dedupe_key="room:light_step:other")
    episode = EpisodeRepo(api_db).create(
        pattern_id=other.id,
        scope="room",
        kind="light_step",
        start_ms=10,
        end_ms=20,
        signals_json={},
        evidence_json={},
        dedupe_key="ep:foreign",
    )

    response = client.post(
        f"/v1/patterns/{pattern.id}/occurrences/{episode.id}/feedback",
        json={"verdict": "confirmed"},
        headers=auth_headers,
    )

    assert response.status_code == 404


def test_merge_appends_variants_and_relinks_episodes(client, auth_headers, api_db):
    repo = PatternRepo(api_db)
    primary = _pattern(
        repo,
        signature_json={"version": 1, "variants": [{"order": ["light"]}]},
        occurrence_count=3,
        first_seen_ms=100,
        last_seen_ms=200,
        dedupe_key="room:light_step:primary",
    )
    other = _pattern(
        repo,
        scope="room",
        kind="sound_episode",
        signature_json={"version": 1, "variants": [{"order": ["sound"]}]},
        occurrence_count=4,
        first_seen_ms=50,
        last_seen_ms=300,
        dedupe_key="room:sound_episode:secondary",
    )
    episode = EpisodeRepo(api_db).create(
        pattern_id=other.id,
        scope="room",
        kind="sound_episode",
        start_ms=50,
        end_ms=60,
        signals_json={},
        evidence_json={},
        dedupe_key="ep:merge",
    )

    response = client.post(
        f"/v1/patterns/{primary.id}/merge",
        json={"other_id": other.id},
        headers=auth_headers,
    )

    assert response.status_code == 200
    merged = response.json()
    assert len(merged["signature"]["variants"]) == 2
    assert merged["occurrence_count"] == 7
    assert merged["first_seen_ms"] == 50
    assert merged["last_seen_ms"] == 300
    assert repo.get(other.id).status == "merged"
    assert EpisodeRepo(api_db).get(episode.id).pattern_id == primary.id


def test_episodes_and_context_work_without_telemetry_paths(client, auth_headers, api_db):
    client.app.state.telemetry_db_path = None
    client.app.state.host_db_path = None
    episode = EpisodeRepo(api_db).create(
        scope="room",
        kind="light_step",
        start_ms=10,
        end_ms=20,
        signals_json={},
        evidence_json={},
        dedupe_key="ep:list",
    )

    episodes = client.get("/v1/episodes", headers=auth_headers)
    context = client.get("/v1/awareness/context", headers=auth_headers)

    assert episodes.status_code == 200
    assert episodes.json()["episodes"][0]["id"] == episode.id
    assert context.status_code == 200
    assert set(context.json()) >= {
        "room",
        "host",
        "episodes",
        "patterns",
        "alerts",
        "data_quality",
        "generated_at",
    }


def test_pattern_service_uses_app_user_timezone(
    client, auth_headers, monkeypatch
):
    from dataclasses import replace

    from app.modules.patterns import api as patterns_api

    captured: dict[str, object] = {}
    real_service = patterns_api.PatternService

    def spy(*args, **kwargs):
        captured.update(kwargs)
        return real_service(*args, **kwargs)

    monkeypatch.setattr(patterns_api, "PatternService", spy)
    client.app.state.settings = replace(
        client.app.state.settings,
        user_tz="America/New_York",
        awareness_max_notes_per_day=5,
        awareness_quiet_hours="01:00-02:00",
    )

    response = client.get("/v1/patterns", headers=auth_headers)

    assert response.status_code == 200
    assert captured["timezone"] == "America/New_York"
    assert captured["max_notes_per_day"] == 5
    assert captured["quiet_hours"] == "01:00-02:00"


def test_awareness_context_uses_app_user_timezone(
    client, auth_headers, monkeypatch
):
    from dataclasses import replace

    from app.modules.patterns import context as patterns_context

    captured: dict[str, object] = {}

    def fake_builder(_db, **kwargs):
        captured.update(kwargs)
        return {
            "room": None,
            "host": None,
            "episodes": [],
            "patterns": [],
            "alerts": [],
            "data_quality": {},
            "generated_at": "2026-12-02T00:00:00+00:00",
        }

    monkeypatch.setattr(
        patterns_context, "build_awareness_context", fake_builder
    )
    client.app.state.settings = replace(
        client.app.state.settings, user_tz="Europe/Berlin"
    )
    client.app.state.telemetry_db_path = None
    client.app.state.host_db_path = None

    response = client.get("/v1/awareness/context", headers=auth_headers)

    assert response.status_code == 200
    assert captured["timezone"] == "Europe/Berlin"


def test_run_requires_telemetry_paths(client, auth_headers, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "test-secret")
    client.app.state.telemetry_db_path = None
    client.app.state.host_db_path = None
    headers = {**auth_headers, "X-Admin-Secret": "test-secret"}

    response = client.post("/v1/awareness/run", headers=headers)

    assert response.status_code == 503
    assert "telemetry" in response.json()["detail"].lower()


def test_run_on_empty_stores_returns_zero_counts(
    client, auth_headers, tmp_path, monkeypatch
):
    from app.modules.telemetry.connection import connect_host_db, connect_telemetry_db
    from app.modules.telemetry.host_schema import ensure_host_schema
    from app.modules.telemetry.schema import ensure_telemetry_schema

    monkeypatch.setenv("ADMIN_SECRET", "test-secret")
    telemetry_path = tmp_path / "telemetry.db"
    host_path = tmp_path / "host.db"
    telemetry_conn = connect_telemetry_db(telemetry_path)
    ensure_telemetry_schema(telemetry_conn)
    telemetry_conn.close()
    host_conn = connect_host_db(host_path)
    ensure_host_schema(host_conn)
    host_conn.close()
    client.app.state.telemetry_db_path = telemetry_path
    client.app.state.host_db_path = host_path
    headers = {**auth_headers, "X-Admin-Secret": "test-secret"}

    response = client.post("/v1/awareness/run", headers=headers)

    assert response.status_code == 200
    assert response.json() == {
        "episodes": 0,
        "candidates": 0,
        "matched": 0,
        "notified": 0,
    }


def test_detection_guard_refuses_a_second_concurrent_run(
    api_db, tmp_path, monkeypatch
):
    service = PatternService(
        api_db,
        telemetry_db_path=tmp_path / "telemetry.db",
        host_db_path=tmp_path / "host.db",
    )
    started = threading.Event()
    release = threading.Event()

    def slow_detect(*, since_ms, until_ms):
        del since_ms, until_ms
        started.set()
        release.wait(timeout=5)
        return []

    monkeypatch.setattr(service, "_detect_drafts", slow_detect)
    errors: list[BaseException] = []

    def first_run() -> None:
        try:
            service.run_detection(now_ms=1_800_000_000_000)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion
            errors.append(exc)

    thread = threading.Thread(target=first_run)
    thread.start()
    try:
        assert started.wait(timeout=2)
        with pytest.raises(DetectionBusy, match="already running"):
            service.run_detection(now_ms=1_800_000_000_000)
    finally:
        release.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert errors == []


def test_run_returns_409_when_detection_is_already_running(
    client, auth_headers, tmp_path, monkeypatch
):
    from app.modules.patterns import service as service_module

    monkeypatch.setenv("ADMIN_SECRET", "test-secret")
    client.app.state.telemetry_db_path = tmp_path / "telemetry.db"
    client.app.state.host_db_path = tmp_path / "host.db"

    def busy(_self, *_args, **_kwargs):
        raise DetectionBusy(service_module.DETECTION_BUSY_MESSAGE)

    monkeypatch.setattr(service_module.PatternService, "run_detection", busy)
    headers = {**auth_headers, "X-Admin-Secret": "test-secret"}

    response = client.post("/v1/awareness/run", headers=headers)

    assert response.status_code == 409
    assert "already running" in response.json()["detail"]


def test_merge_twice_is_rejected(client, auth_headers, api_db):
    repo = PatternRepo(api_db)
    primary = _pattern(
        repo,
        signature_json={"version": 1, "variants": [{"order": ["light"]}]},
        occurrence_count=3,
        dedupe_key="room:light_step:primary-twice",
    )
    other = _pattern(
        repo,
        signature_json={"version": 1, "variants": [{"order": ["sound"]}]},
        occurrence_count=4,
        dedupe_key="room:sound_episode:other-twice",
    )

    first = client.post(
        f"/v1/patterns/{primary.id}/merge",
        json={"other_id": other.id},
        headers=auth_headers,
    )
    second = client.post(
        f"/v1/patterns/{primary.id}/merge",
        json={"other_id": other.id},
        headers=auth_headers,
    )

    assert first.status_code == 200
    assert second.status_code == 400
    merged = repo.get(primary.id)
    assert len(merged.signature_json["variants"]) == 2
    assert merged.occurrence_count == 7


def test_candidate_feedback_stays_candidate(client, auth_headers, api_db):
    pattern = _pattern(PatternRepo(api_db), confidence=0.1)
    episode = EpisodeRepo(api_db).create(
        pattern_id=pattern.id,
        scope="room",
        kind="light_step",
        start_ms=10,
        end_ms=20,
        signals_json={},
        evidence_json={},
        dedupe_key="ep:candidate-feedback",
    )

    response = client.post(
        f"/v1/patterns/{pattern.id}/occurrences/{episode.id}/feedback",
        json={"verdict": "rejected"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    refreshed = PatternRepo(api_db).get(pattern.id)
    assert refreshed.confidence == 0.0
    assert refreshed.status == "candidate"


def test_routes_require_a_paired_device(client):
    assert client.get("/v1/patterns").status_code == 401
    assert client.get("/v1/patterns/candidates").status_code == 401
    assert client.get("/v1/episodes").status_code == 401
    assert client.get("/v1/awareness/config").status_code == 401


def test_awareness_config_reports_enabled_settings(
    client, auth_headers, tmp_path
):
    from app.config import Settings

    client.app.state.settings = Settings(
        awareness_enabled=True,
        user_tz="Europe/Berlin",
        awareness_max_notes_per_day=5,
        awareness_quiet_hours="23:00-07:00",
        telemetry_source="legacy",
        version="9.9.9",
    )
    client.app.state.telemetry_db_path = tmp_path / "telemetry.db"

    response = client.get("/v1/awareness/config", headers=auth_headers)

    assert response.status_code == 200
    assert response.json() == {
        "enabled": True,
        "timezone": "Europe/Berlin",
        "max_notes_per_day": 5,
        "quiet_hours": "23:00-07:00",
        "telemetry_source": "legacy",
        "patterns_available": True,
        "version": "9.9.9",
    }


def test_awareness_config_reports_disabled_values(client, auth_headers):
    from app.config import Settings

    client.app.state.settings = Settings(
        awareness_enabled=False,
        user_tz="UTC",
        awareness_max_notes_per_day=1,
        awareness_quiet_hours="22:00-08:00",
        telemetry_source="new",
        version="0.1.0",
    )

    body = client.get("/v1/awareness/config", headers=auth_headers).json()

    assert body["enabled"] is False
    assert body["timezone"] == "UTC"
    assert body["max_notes_per_day"] == 1
    assert body["quiet_hours"] == "22:00-08:00"
    assert body["telemetry_source"] == "new"
    assert body["version"] == "0.1.0"


def test_awareness_config_without_telemetry_path(client, auth_headers):
    from app.config import Settings

    client.app.state.settings = Settings(awareness_enabled=True)
    client.app.state.telemetry_db_path = None

    response = client.get("/v1/awareness/config", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["patterns_available"] is False


def test_admin_run_rejects_wrong_secret(client, auth_headers, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "test-secret")

    response = client.post(
        "/v1/awareness/run",
        headers={**auth_headers, "X-Admin-Secret": "wrong-secret"},
    )

    assert response.status_code == 401


def test_notification_is_claimed_once(api_db, monkeypatch):
    now_ms = _at(21, 20)
    pattern = _pattern(PatternRepo(api_db), status="named", confidence=0.9)
    episode = EpisodeRepo(api_db).create(
        pattern_id=pattern.id,
        scope="room",
        kind="light_step",
        start_ms=now_ms - 100 * MINUTE_MS,
        end_ms=now_ms - 10 * MINUTE_MS,
        score=0.9,
        quality=0.95,
        signals_json={},
        evidence_json={},
        dedupe_key="ep:notify-once",
    )
    service = PatternService(api_db)
    notifier = _RecordingNotifier()
    monkeypatch.setattr(service, "_build_notifier", lambda: notifier)

    first = service._notify([(pattern, episode)], now_ms=now_ms)
    second = service._notify([(pattern, episode)], now_ms=now_ms)

    assert first == 1
    assert second == 0
    assert notifier.episode_ids == [episode.id]
    assert EpisodeRepo(api_db).get(episode.id).notified_at is not None


def test_run_twice_preserves_named_pattern_state(
    client, auth_headers, api_db, tmp_path, monkeypatch
):
    """The detector must never overwrite what naming and feedback earned."""
    from app.modules.telemetry.connection import connect_host_db, connect_telemetry_db
    from app.modules.telemetry.host_schema import ensure_host_schema
    from app.modules.telemetry.schema import ensure_telemetry_schema

    telemetry_path = tmp_path / "telemetry.db"
    host_path = tmp_path / "host.db"
    host_conn = connect_host_db(host_path)
    ensure_host_schema(host_conn)
    host_conn.close()
    now_ms = _at(21, 20)
    _seed_light_routine(telemetry_path, now_ms=now_ms)
    # touch the schema so both stores exist before detection opens them
    telemetry_conn = connect_telemetry_db(telemetry_path)
    ensure_telemetry_schema(telemetry_conn)
    telemetry_conn.close()

    service = PatternService(
        api_db,
        telemetry_db_path=telemetry_path,
        host_db_path=host_path,
    )
    notifier = _RecordingNotifier()
    monkeypatch.setattr(service, "_build_notifier", lambda: notifier)

    first = service.run_detection(now_ms=now_ms)
    assert first["episodes"] == 6
    assert first["candidates"] == 1
    assert first["matched"] == 0
    candidate = PatternRepo(api_db).list(status="candidate")[0]
    episodes = EpisodeRepo(api_db).list_recent(limit=100)
    assert len(episodes) == 6
    # Clustering links its evidence immediately so the candidate detail can
    # show the occurrences before the user names it.
    assert all(episode.pattern_id == candidate.id for episode in episodes)

    # A second, pre-naming run is idempotent: no duplicate rows.
    second = service.run_detection(now_ms=now_ms)
    assert second["episodes"] == 6
    assert len(PatternRepo(api_db).list()) == 1
    assert len(EpisodeRepo(api_db).list_recent(limit=100)) == 6

    named = client.post(
        f"/v1/patterns/{candidate.id}/name",
        json={"name": "evening lights", "notes": "desk lamp"},
        headers=auth_headers,
    )
    assert named.status_code == 200
    assert named.json()["confidence"] == 0.5

    # Only named patterns are matched, and detection preserves the name,
    # status, and confidence the user established.
    third = service.run_detection(now_ms=now_ms, notify=True)
    assert third["matched"] == 6
    # All six occurrences are linked, but only today's just-ended run is
    # recent enough to notify.
    assert third["notified"] == 1
    assert len(notifier.episode_ids) == 1
    named_episodes = EpisodeRepo(api_db).list_for_pattern(candidate.id)
    assert len(named_episodes) == 6
    assert all(episode.pattern_id == candidate.id for episode in named_episodes)
    refreshed = PatternRepo(api_db).get(candidate.id)
    assert refreshed.name == "evening lights"
    assert refreshed.status == "named"
    assert refreshed.confidence == 0.5
    assert refreshed.occurrence_count == 6
    assert refreshed.last_seen_ms == max(
        episode.start_ms for episode in named_episodes
    )

    feedback = client.post(
        f"/v1/patterns/{candidate.id}/occurrences/{named_episodes[0].id}/feedback",
        json={"verdict": "confirmed"},
        headers=auth_headers,
    )
    assert feedback.status_code == 200
    assert PatternRepo(api_db).get(candidate.id).confidence == 0.6

    fourth = service.run_detection(now_ms=now_ms, notify=True)
    assert fourth["episodes"] == 6
    assert fourth["candidates"] == 0
    assert fourth["notified"] == 0
    assert len(notifier.episode_ids) == 1
    assert len(EpisodeRepo(api_db).list_recent(limit=100)) == 6
    after_feedback = PatternRepo(api_db).get(candidate.id)
    assert after_feedback.confidence == 0.6
    assert after_feedback.status == "named"
    assert after_feedback.name == "evening lights"


def test_detection_links_candidate_occurrences_and_detail(
    client, auth_headers, api_db, tmp_path, monkeypatch
):
    """A candidate's detail shows the evidence clustering used to build it."""
    from app.modules.telemetry.connection import connect_host_db, connect_telemetry_db
    from app.modules.telemetry.host_schema import ensure_host_schema
    from app.modules.telemetry.schema import ensure_telemetry_schema

    telemetry_path = tmp_path / "telemetry.db"
    host_path = tmp_path / "host.db"
    host_conn = connect_host_db(host_path)
    ensure_host_schema(host_conn)
    host_conn.close()
    now_ms = _at(21, 20)
    _seed_light_routine(telemetry_path, now_ms=now_ms)
    telemetry_conn = connect_telemetry_db(telemetry_path)
    ensure_telemetry_schema(telemetry_conn)
    telemetry_conn.close()

    service = PatternService(
        api_db,
        telemetry_db_path=telemetry_path,
        host_db_path=host_path,
    )
    result = service.run_detection(now_ms=now_ms)
    assert result["candidates"] == 1

    candidate = PatternRepo(api_db).list(status="candidate")[0]
    linked = EpisodeRepo(api_db).list_for_pattern(candidate.id)
    assert len(linked) == 6
    assert all(episode.pattern_id == candidate.id for episode in linked)

    detail = client.get(
        f"/v1/patterns/{candidate.id}", headers=auth_headers
    )
    assert detail.status_code == 200
    body = detail.json()
    assert body["pattern"]["occurrence_count"] == 6
    assert {item["id"] for item in body["occurrences"]} == {
        episode.id for episode in linked
    }

    named = client.post(
        f"/v1/patterns/{candidate.id}/name",
        json={"name": "evening lights", "notes": "desk lamp"},
        headers=auth_headers,
    )
    assert named.status_code == 200
    after_name = client.get(
        f"/v1/patterns/{candidate.id}", headers=auth_headers
    ).json()
    assert after_name["pattern"]["occurrence_count"] == 6
    assert len(after_name["occurrences"]) == 6

    target = after_name["occurrences"][0]
    feedback = client.post(
        f"/v1/patterns/{candidate.id}/occurrences/{target['id']}/feedback",
        json={"verdict": "confirmed"},
        headers=auth_headers,
    )
    assert feedback.status_code == 200
    assert PatternRepo(api_db).get(candidate.id).confidence == 0.6
    assert EpisodeRepo(api_db).get(target["id"]).pattern_id == candidate.id
    after_feedback = client.get(
        f"/v1/patterns/{candidate.id}", headers=auth_headers
    ).json()
    assert len(after_feedback["occurrences"]) == 6


def test_link_unlinked_episodes_is_idempotent_and_respects_links(api_db):
    repo = PatternRepo(api_db)
    episodes = EpisodeRepo(api_db)
    pattern = _pattern(
        repo,
        status="named",
        name="evening lights",
        first_seen_ms=1_000,
        last_seen_ms=5_000,
        dedupe_key="room:light_step:repair",
    )
    other = _pattern(
        repo,
        status="named",
        name="other",
        first_seen_ms=1_000,
        last_seen_ms=5_000,
        dedupe_key="room:light_step:other-repair",
    )

    target = episodes.create(
        scope="room", kind="light_step", start_ms=2_000, end_ms=2_100,
        signals_json={}, evidence_json={}, dedupe_key="ep:repair-target",
    )
    episodes.create(
        scope="room", kind="light_step", start_ms=9_000, end_ms=9_100,
        signals_json={}, evidence_json={}, dedupe_key="ep:repair-outside",
    )
    foreign = episodes.create(
        pattern_id=other.id, scope="room", kind="light_step",
        start_ms=3_000, end_ms=3_100, signals_json={}, evidence_json={},
        dedupe_key="ep:repair-foreign",
    )
    rejected = episodes.create(
        status="rejected", scope="room", kind="light_step",
        start_ms=4_000, end_ms=4_100, signals_json={}, evidence_json={},
        dedupe_key="ep:repair-rejected",
    )
    episodes.create(
        ended=False, scope="room", kind="light_step", start_ms=4_500,
        end_ms=4_600, signals_json={}, evidence_json={},
        dedupe_key="ep:repair-open",
    )
    episodes.create(
        truncated=True, scope="room", kind="light_step", start_ms=4_700,
        end_ms=4_800, signals_json={}, evidence_json={},
        dedupe_key="ep:repair-truncated",
    )
    service = PatternService(api_db)

    assert service.link_unlinked_episodes(pattern.id) == 1
    assert service.link_unlinked_episodes(pattern.id) == 0

    assert episodes.get(target.id).pattern_id == pattern.id
    assert episodes.get(foreign.id).pattern_id == other.id
    assert episodes.get(rejected.id).pattern_id is None
    assert all(
        episode.pattern_id is None
        for episode in episodes.list_recent(limit=100)
        if episode.id != target.id and episode.id != foreign.id
    )
    with pytest.raises(LookupError):
        service.link_unlinked_episodes("p_missing")


def test_open_run_keeps_one_row_and_never_notifies(
    api_db, tmp_path, monkeypatch
):
    """Two scans of one in-progress run update a single row, with no note."""
    from app.modules.telemetry.connection import connect_host_db, connect_telemetry_db
    from app.modules.telemetry.host_schema import ensure_host_schema
    from app.modules.telemetry.schema import ensure_telemetry_schema

    telemetry_path = tmp_path / "telemetry.db"
    host_path = tmp_path / "host.db"
    host_conn = connect_host_db(host_path)
    ensure_host_schema(host_conn)
    host_conn.close()

    now_first = _at(21, 10)
    now_second = now_first + 5 * MINUTE_MS
    onset = _at(19, 40)
    conn = connect_telemetry_db(telemetry_path)
    ensure_telemetry_schema(conn)
    rows = [
        (minute, 12, 12, 10.0, 10.0)
        for minute in range(onset - 40 * MINUTE_MS, onset, MINUTE_MS)
    ]
    rows.extend(
        (minute, 12, 12, 80.0, 80.0)
        for minute in range(
            onset, now_second + 10 * MINUTE_MS, MINUTE_MS
        )
    )
    conn.executemany(
        "INSERT OR REPLACE INTO telemetry_1m"
        " (bucket_ms, n, n_light, light_avg, light_max)"
        " VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()

    signature = {
        "version": 1,
        "variants": [
            {
                "signals": [
                    {
                        "metric": "light",
                        "direction": "up",
                        "delta": 70.0,
                        "min_duration_s": 60,
                        "required": True,
                    }
                ],
                "order": ["light"],
                "duration": {"median_s": 5400},
                "time_of_day": {"median_local": "19:40", "mad_min": 0.0},
                "weekdays": [0, 1, 2, 3, 4, 5, 6],
            }
        ],
    }
    _pattern(
        PatternRepo(api_db),
        status="named",
        name="evening lights",
        confidence=0.9,
        occurrence_count=0,
        signature_json=signature,
        schedule_json={"timezone": "UTC", "days": "daily"},
        dedupe_key="room:light_step:open",
    )
    service = PatternService(
        api_db,
        telemetry_db_path=telemetry_path,
        host_db_path=host_path,
        timezone="UTC",
    )
    notifier = _RecordingNotifier()
    monkeypatch.setattr(service, "_build_notifier", lambda: notifier)

    first = service.run_detection(now_ms=now_first, notify=True)
    rows_after_first = EpisodeRepo(api_db).list_recent(limit=100)
    assert first["episodes"] == 1
    assert first["matched"] == 0
    assert first["notified"] == 0
    assert len(rows_after_first) == 1
    assert bool(rows_after_first[0].ended) is False
    assert rows_after_first[0].end_ms == now_first

    second = service.run_detection(now_ms=now_second, notify=True)
    rows_after_second = EpisodeRepo(api_db).list_recent(limit=100)
    assert second["episodes"] == 1
    assert second["matched"] == 0
    assert second["notified"] == 0
    assert len(rows_after_second) == 1
    assert rows_after_second[0].id == rows_after_first[0].id
    assert rows_after_second[0].end_ms == now_second
    assert bool(rows_after_second[0].ended) is False
    assert notifier.episode_ids == []


def test_named_history_counts_ended_only_and_advances_next_expected(api_db):
    repo = PatternRepo(api_db)
    episodes = EpisodeRepo(api_db)
    signature = {
        "version": 1,
        "variants": [
            {
                "signals": [{"metric": "light", "direction": "up"}],
                "order": ["light"],
                "time_of_day": {"median_local": "19:40", "mad_min": 0.0},
                "weekdays": [0, 1, 2, 3, 4, 5, 6],
            }
        ],
    }
    pattern = _pattern(
        repo,
        status="named",
        name="evening lights",
        occurrence_count=99,
        signature_json=signature,
        schedule_json={"timezone": "UTC", "days": "daily"},
    )
    day_one = _at(19, 40, day=1)
    first = episodes.create(
        pattern_id=pattern.id,
        scope="room",
        kind="light_step",
        start_ms=day_one,
        end_ms=day_one + 90 * MINUTE_MS,
        signals_json={},
        evidence_json={},
        dedupe_key="ep:ended-one",
    )
    open_episode = episodes.create(
        pattern_id=pattern.id,
        scope="room",
        kind="light_step",
        start_ms=_at(19, 40, day=2),
        end_ms=_at(20, 10, day=2),
        signals_json={},
        evidence_json={},
        dedupe_key="ep:open-two",
        ended=False,
    )
    service = PatternService(api_db, timezone="UTC")

    service._refresh_named_history(now_ms=_at(21, 20, day=1))
    first_refresh = repo.get(pattern.id)
    assert first_refresh.occurrence_count == 1
    assert first_refresh.last_seen_ms == first.start_ms
    assert first_refresh.next_expected_ms == _at(19, 40, day=2)

    second = episodes.create(
        pattern_id=pattern.id,
        scope="room",
        kind="light_step",
        start_ms=_at(19, 40, day=2),
        end_ms=_at(21, 10, day=2),
        signals_json={},
        evidence_json={},
        dedupe_key="ep:ended-two",
    )
    service._refresh_named_history(now_ms=_at(21, 20, day=2))
    second_refresh = repo.get(pattern.id)
    assert second_refresh.occurrence_count == 2
    assert second_refresh.last_seen_ms == second.start_ms
    assert second_refresh.next_expected_ms == _at(19, 40, day=3)
    assert open_episode.id != second.id


def test_delete_pattern_removes_its_episodes(api_db):
    pattern = _pattern(PatternRepo(api_db), status="named")
    episode = EpisodeRepo(api_db).create(
        pattern_id=pattern.id,
        scope="room",
        kind="light_step",
        start_ms=10,
        end_ms=20,
        signals_json={},
        evidence_json={},
        dedupe_key="ep:delete-with-pattern",
    )
    service = PatternService(api_db)

    service.delete_pattern(pattern.id)

    assert PatternRepo(api_db).get(pattern.id) is None
    assert EpisodeRepo(api_db).get(episode.id) is None
