"""HTTP contract for `/v1/notes`."""

from __future__ import annotations

from app.auth.pairing import PairingService
from app.db.repositories.users import UserRepo


def _second_headers(db, user_id: str = "u2") -> dict[str, str]:
    UserRepo(db).create(user_id, user_id=user_id)
    service = PairingService(db)
    token = service.exchange(service.create_code(user_id), f"{user_id}-device").token
    return {"Authorization": f"Bearer {token}"}


def test_requires_device_auth(client):
    assert client.get("/v1/notes").status_code == 401
    assert client.post("/v1/notes", json={"quote": "hello"}).status_code == 401


def test_create_draft_and_read_it_back(client, auth_headers):
    created = client.post(
        "/v1/notes",
        json={"quote": "the exact words", "title": "Idea"},
        headers=auth_headers,
    )
    assert created.status_code == 201
    body = created.json()
    assert body["status"] == "draft"
    assert body["quote"] == "the exact words"
    assert body["title"] == "Idea"
    assert body["source"] == "manual"
    assert body["tags"] == []
    assert body["confirmed_at"] is None
    note_id = body["id"]

    fetched = client.get(f"/v1/notes/{note_id}", headers=auth_headers)
    assert fetched.status_code == 200
    assert fetched.json()["id"] == note_id


def test_create_validates_payload(client, auth_headers):
    empty = client.post("/v1/notes", json={"quote": ""}, headers=auth_headers)
    assert empty.status_code == 422

    missing = client.post("/v1/notes", json={}, headers=auth_headers)
    assert missing.status_code == 422

    bad_source = client.post(
        "/v1/notes",
        json={"quote": "hello", "source": "email"},
        headers=auth_headers,
    )
    assert bad_source.status_code == 422

    whitespace = client.post("/v1/notes", json={"quote": "   "}, headers=auth_headers)
    assert whitespace.status_code == 400


def test_list_filters_search_and_counts(client, auth_headers):
    first = client.post(
        "/v1/notes",
        json={"quote": "buy oat milk", "source": "voice"},
        headers=auth_headers,
    ).json()
    second = client.post(
        "/v1/notes",
        json={"quote": "plan the trip", "body": "ferry tickets", "source": "manual"},
        headers=auth_headers,
    ).json()
    client.post(f"/v1/notes/{second['id']}/confirm", headers=auth_headers)

    listing = client.get("/v1/notes", headers=auth_headers)
    assert listing.status_code == 200
    payload = listing.json()
    assert [note["id"] for note in payload["notes"]] == [second["id"], first["id"]]
    assert payload["counts"] == {"draft": 1, "confirmed": 1, "archived": 0}

    drafts = client.get("/v1/notes?status=draft", headers=auth_headers).json()
    assert [note["id"] for note in drafts["notes"]] == [first["id"]]

    confirmed = client.get("/v1/notes?status=confirmed", headers=auth_headers).json()
    assert [note["id"] for note in confirmed["notes"]] == [second["id"]]

    all_statuses = client.get("/v1/notes?status=all", headers=auth_headers).json()
    assert len(all_statuses["notes"]) == 2

    voice = client.get("/v1/notes?source=voice", headers=auth_headers).json()
    assert [note["id"] for note in voice["notes"]] == [first["id"]]

    searched = client.get("/v1/notes?q=ferry", headers=auth_headers).json()
    assert [note["id"] for note in searched["notes"]] == [second["id"]]


def test_list_query_validation(client, auth_headers):
    assert client.get("/v1/notes?status=pending", headers=auth_headers).status_code == 422
    assert client.get("/v1/notes?limit=0", headers=auth_headers).status_code == 422
    assert client.get("/v1/notes?limit=101", headers=auth_headers).status_code == 422
    assert client.get("/v1/notes?offset=-1", headers=auth_headers).status_code == 422


def test_counts_route_is_not_shadowed_by_note_id(client, auth_headers):
    client.post("/v1/notes", json={"quote": "one"}, headers=auth_headers)
    response = client.get("/v1/notes/counts", headers=auth_headers)
    assert response.status_code == 200
    assert response.json() == {"draft": 1, "confirmed": 0, "archived": 0}


def test_patch_updates_only_given_fields(client, auth_headers):
    note = client.post(
        "/v1/notes",
        json={"quote": "old", "title": "keep", "tags": ["one"]},
        headers=auth_headers,
    ).json()

    patched = client.patch(
        f"/v1/notes/{note['id']}",
        json={"quote": "new", "tags": ["two"]},
        headers=auth_headers,
    )
    assert patched.status_code == 200
    body = patched.json()
    assert body["quote"] == "new"
    assert body["title"] == "keep"
    assert body["tags"] == ["two"]
    assert body["status"] == "draft"


def test_confirm_archive_and_delete(client, auth_headers):
    note = client.post("/v1/notes", json={"quote": "confirm me"}, headers=auth_headers).json()
    note_id = note["id"]

    confirmed = client.post(f"/v1/notes/{note_id}/confirm", headers=auth_headers)
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "confirmed"
    confirmed_at = confirmed.json()["confirmed_at"]
    assert confirmed_at is not None

    again = client.post(f"/v1/notes/{note_id}/confirm", headers=auth_headers)
    assert again.status_code == 200
    assert again.json()["confirmed_at"] == confirmed_at

    archived = client.post(f"/v1/notes/{note_id}/archive", headers=auth_headers)
    assert archived.status_code == 200
    assert archived.json()["status"] == "archived"

    deleted = client.delete(f"/v1/notes/{note_id}", headers=auth_headers)
    assert deleted.status_code == 204
    assert client.get(f"/v1/notes/{note_id}", headers=auth_headers).status_code == 404
    assert client.delete(f"/v1/notes/{note_id}", headers=auth_headers).status_code == 204


def test_confirm_accepts_corrections(client, auth_headers):
    note = client.post("/v1/notes", json={"quote": "their words"}, headers=auth_headers).json()
    corrected = client.post(
        f"/v1/notes/{note['id']}/confirm",
        json={"quote": "their corrected words", "tags": ["quote"]},
        headers=auth_headers,
    )
    assert corrected.status_code == 200
    assert corrected.json()["quote"] == "their corrected words"
    assert corrected.json()["tags"] == ["quote"]
    assert corrected.json()["status"] == "confirmed"


def test_unknown_ids_return_404(client, auth_headers):
    assert client.get("/v1/notes/note_missing", headers=auth_headers).status_code == 404
    assert (
        client.patch(
            "/v1/notes/note_missing", json={"title": "x"}, headers=auth_headers
        ).status_code
        == 404
    )
    assert (
        client.post("/v1/notes/note_missing/confirm", headers=auth_headers).status_code
        == 404
    )
    assert (
        client.post("/v1/notes/note_missing/archive", headers=auth_headers).status_code
        == 404
    )


def test_user_isolation(client, api_db, auth_headers):
    note = client.post(
        "/v1/notes", json={"quote": "private to the owner"}, headers=auth_headers
    ).json()
    other = _second_headers(api_db)

    assert client.get(f"/v1/notes/{note['id']}", headers=other).status_code == 404
    assert client.get("/v1/notes", headers=other).json()["notes"] == []
    assert (
        client.patch(
            f"/v1/notes/{note['id']}", json={"title": "stolen"}, headers=other
        ).status_code
        == 404
    )
    assert (
        client.post(f"/v1/notes/{note['id']}/confirm", headers=other).status_code == 404
    )
    assert (
        client.post(f"/v1/notes/{note['id']}/archive", headers=other).status_code == 404
    )
    # Delete is idempotent and never confirms whether a foreign id exists.
    assert client.delete(f"/v1/notes/{note['id']}", headers=other).status_code == 204

    owner_view = client.get(f"/v1/notes/{note['id']}", headers=auth_headers)
    assert owner_view.status_code == 200
    assert owner_view.json()["quote"] == "private to the owner"
    assert owner_view.json()["title"] == ""
