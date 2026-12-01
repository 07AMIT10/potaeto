"""API and service tests for the Insights awareness layer.

The router must keep working without telemetry stores: list/name/feedback are
app-DB-only routes, and only detection needs the sensor databases. These tests
seed the app DB directly so they never depend on live telemetry.
"""

from __future__ import annotations

from app.db.repositories.patterns import EpisodeRepo, PatternRepo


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
    from app.telemetry.connection import connect_host_db, connect_telemetry_db
    from app.telemetry.host_schema import ensure_host_schema
    from app.telemetry.schema import ensure_telemetry_schema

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
