def test_health_is_public(client):
    r = client.get("/v1/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_health_reports_db_and_version(client):
    body = client.get("/v1/health").json()
    assert body["db"] == "ok"
    assert body["version"]
    assert body["uptime_sec"] >= 0


def test_unknown_route_returns_json_error(client):
    r = client.get("/v1/nope")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"


def test_http_errors_use_json_envelope(client):
    r = client.get("/v1/auth/me")
    assert r.status_code == 401
    body = r.json()
    assert body["error"]["code"] == "unauthorized"
    # Task 3's auth client still reads the legacy detail field.
    assert body["detail"]


def test_interactive_docs_and_schema_are_disabled(client):
    """Release 1 authenticates every endpoint except pairing/health."""
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404
    assert client.get("/openapi.json").status_code == 404


class _CatalogProvider:
    name = "fake"

    async def list_models(self):
        from app.providers.base import ModelInfo

        return [
            ModelInfo(
                provider="fake",
                id="model-a",
                name="Model A",
                context_length=128000,
                max_output_tokens=4096,
                supports_tools=True,
                pricing={"input": 0.1},
                retention="zero",
                released_at="2026-10-01",
                featured=True,
            )
        ]

    async def stream_chat(self, request):  # pragma: no cover - catalog tests only
        if False:
            yield None


def _use_catalog_provider(client):
    from app.providers.registry import ProviderRegistry

    registry = ProviderRegistry()
    registry.register(_CatalogProvider())
    client.app.state.providers = registry
    client.app.state.model = "model-a"


def test_model_catalog_requires_auth(client):
    assert client.get("/v1/models").status_code == 401


def test_model_catalog_exposes_capabilities_without_keys(client, paired_device):
    _use_catalog_provider(client)
    headers = {"Authorization": f"Bearer {paired_device.token}"}

    response = client.get("/v1/models", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["active_model"] == "model-a"
    model = body["models"][0]
    assert model["provider"] == "fake"
    assert model["context_length"] == 128000
    assert model["supports_tools"] is True
    assert model["retention"] == "zero"
    assert model["pricing"] == {"input": 0.1}
    assert model["released_at"] == "2026-10-01"
    assert model["featured"] is True
    assert "api_key" not in response.text


def test_model_picker_persists_and_applies_the_choice(client, paired_device, api_db):
    _use_catalog_provider(client)
    headers = {"Authorization": f"Bearer {paired_device.token}"}

    response = client.post(
        "/v1/models/active",
        json={"model": "model-b", "provider": "fake"},
        headers=headers,
    )
    assert response.status_code == 200
    assert client.app.state.model == "model-b"

    row = api_db.execute(
        "SELECT value_json FROM settings WHERE key = 'active_model'"
    ).fetchone()
    assert "model-b" in row["value_json"]


def test_model_picker_rejects_an_unknown_provider(client, paired_device):
    _use_catalog_provider(client)
    response = client.post(
        "/v1/models/active",
        json={"model": "model-b", "provider": "nope"},
        headers={"Authorization": f"Bearer {paired_device.token}"},
    )
    assert response.status_code == 400


def test_memory_api_requires_auth(client):
    assert client.get("/v1/memory").status_code == 401


def test_memory_api_lifecycle(client, paired_device, api_db):
    from app.modules.memory.service import MemoryService

    headers = {"Authorization": f"Bearer {paired_device.token}"}
    service = MemoryService(api_db)
    m = service.add(
        user_id=paired_device.user_id,
        entity_id=None,
        kind="fact",
        content="Candidate preference",
        source="web",
        source_ref=None,
        confidence=0.5,
        scope="global",
        sensitivity="normal",
        user_confirmed=False,
    )

    # 1. List memories
    r = client.get("/v1/memory", headers=headers)
    assert r.status_code == 200
    mems = r.json()["memories"]
    assert any(item["id"] == m.id for item in mems)

    # 2. Confirm candidate
    r_conf = client.post(f"/v1/memory/{m.id}/confirm", headers=headers)
    assert r_conf.status_code == 200
    assert r_conf.json()["user_confirmed"] is True
    assert service.recall(m.id).user_confirmed == 1

    # 3. Supersede memory
    r_sup = client.post(
        f"/v1/memory/{m.id}/supersede",
        json={"content": "Confirmed preference superseded"},
        headers=headers,
    )
    assert r_sup.status_code == 200
    new_id = r_sup.json()["by"]
    assert new_id != m.id
    assert service.recall(m.id).status == "superseded"
    assert service.recall(new_id).status == "active"

    # 4. Retract memory
    r_ret = client.post(f"/v1/memory/{new_id}/retract", headers=headers)
    assert r_ret.status_code == 200
    assert service.recall(new_id).status == "retracted"

    # 5. List with filter
    r_active = client.get("/v1/memory?status=active", headers=headers)
    assert r_active.status_code == 200
    active_ids = [item["id"] for item in r_active.json()["memories"]]
    assert m.id not in active_ids
    assert new_id not in active_ids


def _memory_auth_headers(paired_device):
    return {"Authorization": f"Bearer {paired_device.token}"}


def _add_memory(api_db, user_id: str, content: str = "Alex likes tea"):
    from app.modules.memory.service import MemoryService

    return MemoryService(api_db).add(
        user_id=user_id,
        entity_id=None,
        kind="fact",
        content=content,
        source="user",
        source_ref=None,
        confidence=0.9,
        scope="global",
        sensitivity="normal",
        user_confirmed=True,
    )


def test_restore_endpoint(client, paired_device, api_db):
    from app.modules.memory.service import MemoryService

    headers = _memory_auth_headers(paired_device)
    m = _add_memory(api_db, paired_device.user_id)
    assert client.post(f"/v1/memory/{m.id}/retract", headers=headers).status_code == 200

    res = client.post(f"/v1/memory/{m.id}/restore", headers=headers)
    assert res.status_code == 200
    assert res.json() == {"status": "active", "id": m.id, "valid_to": None}
    assert MemoryService(api_db).recall(m.id).status == "active"


def test_restore_endpoint_preserves_expired_state(client, paired_device, api_db):
    from app.modules.memory.service import MemoryService

    headers = _memory_auth_headers(paired_device)
    m = MemoryService(api_db).add(
        user_id=paired_device.user_id,
        content="Alex used Provider C",
        source="user",
        valid_to="2000-01-01 00:00:00",
    )
    client.post(f"/v1/memory/{m.id}/retract", headers=headers)

    res = client.post(f"/v1/memory/{m.id}/restore", headers=headers)
    assert res.status_code == 200
    assert res.json()["status"] == "active"
    assert res.json()["valid_to"] == "2000-01-01 00:00:00"
    restored = MemoryService(api_db).recall(m.id)
    assert restored.valid_to == "2000-01-01 00:00:00"


def test_restore_endpoint_rejects_another_users_memory(client, paired_device, api_db):
    """Restore is scoped to the authenticated user and does not leak existence."""
    from app.db.repositories.users import UserRepo
    from app.modules.memory.service import MemoryService

    UserRepo(api_db).create("u2", user_id="u2")
    other = _add_memory(api_db, "u2", content="Another user's private fact")
    MemoryService(api_db).retract(other.id)

    headers = _memory_auth_headers(paired_device)
    res = client.post(f"/v1/memory/{other.id}/restore", headers=headers)

    assert res.status_code == 404
    assert res.json()["detail"] == "memory not found"
    assert MemoryService(api_db).recall(other.id).status == "retracted"


def test_memory_search_excludes_an_expired_restored_memory(client, paired_device, api_db):
    """`/v1/memory/search` must not return an active-but-expired restored memory."""
    from app.modules.memory.service import MemoryService

    service = MemoryService(api_db)
    expired = service.add(
        user_id=paired_device.user_id,
        content="Alex used Provider C",
        source="user",
        valid_to="2000-01-01 00:00:00",
    )
    current = service.add(
        user_id=paired_device.user_id,
        content="Alex uses Provider D",
        source="user",
        valid_to="2999-01-01 00:00:00",
    )
    service.retract(expired.id)
    service.restore(expired.id)

    res = client.get("/v1/memory/search?q=Provider", headers=_memory_auth_headers(paired_device))
    assert res.status_code == 200
    ids = [item["id"] for item in res.json()["memories"]]
    assert current.id in ids
    assert expired.id not in ids


def test_restore_endpoint_conflicts_when_not_retracted(client, paired_device, api_db):
    headers = _memory_auth_headers(paired_device)
    m = _add_memory(api_db, paired_device.user_id)

    res = client.post(f"/v1/memory/{m.id}/restore", headers=headers)
    assert res.status_code == 409


def test_restore_endpoint_missing_memory_is_404(client, paired_device):
    headers = _memory_auth_headers(paired_device)
    res = client.post("/v1/memory/mem_missing/restore", headers=headers)
    assert res.status_code == 404
