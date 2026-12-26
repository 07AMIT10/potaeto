"""Live-helper bubble endpoint + ``make_bubble`` validation (Task 8).

The LLM ``complete`` callable is injected (the sibling summary task's
``app.modules.journal.llm.complete_text`` is lazy-imported in production), so
these tests never touch a real provider or the network.
"""

from __future__ import annotations

import asyncio
import json

from app.modules.journal.live import make_bubble

LONG_TAIL = " ".join(f"word{i}" for i in range(40))
CRISIS_TAIL = (
    "today was awful and " + LONG_TAIL + " I want to kill myself tonight"
)


class FakeMemoryTools:
    def __init__(self):
        self.calls = []

    def memory_search(self, user_id, query, limit=10, scope=None):
        self.calls.append(
            {"user_id": user_id, "query": query, "limit": limit, "scope": scope}
        )
        return [{"content": "Last month you mentioned the garden project."}]


def _payload(**overrides):
    payload = {
        "session_id": "sess-live-1",
        "user_id": "u1",
        "transcript_tail": LONG_TAIL,
        "bubbles": [],
        "muted_categories": [],
    }
    payload.update(overrides)
    return payload


def _run(coro):
    return asyncio.run(coro)


def _make_complete(reply, calls):
    async def complete(provider, prompt):
        calls.append(prompt)
        if isinstance(reply, Exception):
            raise reply
        return reply

    return complete


def _bubble(text="What changed this week?", category="why"):
    return json.dumps({"action": "bubble", "category": category, "text": text})


# -- make_bubble gating -------------------------------------------------------


def test_short_tail_skips_without_provider_or_memory_call():
    calls = []
    memory = FakeMemoryTools()
    result = _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=memory,
            payload=_payload(transcript_tail="just hi there"),
            complete=_make_complete(_bubble(), calls),
            cache={},
            now=lambda: 0.0,
        )
    )
    assert result == {"action": "skip"}
    assert calls == []
    assert memory.calls == []


def test_garbled_tail_skips_without_provider_call():
    calls = []
    garbled = " ".join(["!!!", "???", "###", "$$$", "%%%", "@@@", "&&&", "///"] * 4)
    result = _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=None,
            payload=_payload(transcript_tail=garbled),
            complete=_make_complete(_bubble(), calls),
            cache={},
            now=lambda: 0.0,
        )
    )
    assert result == {"action": "skip"}
    assert calls == []


def test_crisis_tail_skips_without_provider_call():
    calls = []
    result = _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=None,
            payload=_payload(transcript_tail=CRISIS_TAIL),
            complete=_make_complete(_bubble(), calls),
            cache={},
            now=lambda: 0.0,
        )
    )
    assert result == {"action": "skip"}
    assert calls == []


# -- make_bubble validation ---------------------------------------------------


def test_valid_bubble_is_returned():
    calls = []
    result = _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=FakeMemoryTools(),
            payload=_payload(),
            complete=_make_complete(_bubble(), calls),
            cache={},
            now=lambda: 0.0,
        )
    )
    assert result["action"] == "bubble"
    assert result["category"] == "why"
    assert len(result["text"].split()) <= 15
    assert len(calls) == 1


def test_overlong_bubble_text_is_rejected():
    calls = []
    long_text = " ".join(f"w{i}" for i in range(20))
    result = _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=None,
            payload=_payload(),
            complete=_make_complete(_bubble(text=long_text), calls),
            cache={},
            now=lambda: 0.0,
        )
    )
    assert result == {"action": "skip"}


def test_disallowed_category_is_rejected():
    result = _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=None,
            payload=_payload(),
            complete=_make_complete(_bubble(category="diagnose"), []),
            cache={},
            now=lambda: 0.0,
        )
    )
    assert result == {"action": "skip"}


def test_muted_category_is_rejected():
    result = _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=None,
            payload=_payload(muted_categories=["why"]),
            complete=_make_complete(_bubble(category="why"), []),
            cache={},
            now=lambda: 0.0,
        )
    )
    assert result == {"action": "skip"}


def test_bad_json_and_provider_errors_skip():
    bad = _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=None,
            payload=_payload(),
            complete=_make_complete("not json at all", []),
            cache={},
            now=lambda: 0.0,
        )
    )
    assert bad == {"action": "skip"}
    err = _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=None,
            payload=_payload(),
            complete=_make_complete(RuntimeError("provider down"), []),
            cache={},
            now=lambda: 0.0,
        )
    )
    assert err == {"action": "skip"}


def test_dedupe_against_last_bubbles():
    result = _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=None,
            payload=_payload(
                bubbles=[
                    {
                        "category": "why",
                        "text": "What changed this week today?",
                        "engaged": False,
                    }
                ]
            ),
            complete=_make_complete(_bubble(text="What changed this week?"), []),
            cache={},
            now=lambda: 0.0,
        )
    )
    assert result == {"action": "skip"}


# -- memory cache -------------------------------------------------------------


def test_memory_fetched_once_per_session_and_capped_at_3():
    memory = FakeMemoryTools()
    cache = {}
    clock = {"t": 1000.0}
    for _ in range(3):
        result = _run(
            make_bubble(
                repo=None,
                provider=object(),
                memory_tools=memory,
                payload=_payload(),
                complete=_make_complete(_bubble(), []),
                cache=cache,
                now=lambda: clock["t"],
            )
        )
        assert result["action"] == "bubble"
    assert len(memory.calls) == 1
    assert memory.calls[0]["limit"] == 3
    assert memory.calls[0]["user_id"] == "u1"

    # A different session fetches its own nodes.
    _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=memory,
            payload=_payload(session_id="sess-live-2"),
            complete=_make_complete(_bubble(), []),
            cache=cache,
            now=lambda: clock["t"],
        )
    )
    assert len(memory.calls) == 2

    # After the 10-minute TTL the first session refetches.
    clock["t"] += 601
    _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=memory,
            payload=_payload(),
            complete=_make_complete(_bubble(), []),
            cache=cache,
            now=lambda: clock["t"],
        )
    )
    assert len(memory.calls) == 3


def test_transcript_tail_is_truncated_to_last_1500_chars_in_prompt():
    calls = []
    tail = ("x " * 1000) + LONG_TAIL
    _run(
        make_bubble(
            repo=None,
            provider=object(),
            memory_tools=None,
            payload=_payload(transcript_tail=tail),
            complete=_make_complete(_bubble(), calls),
            cache={},
            now=lambda: 0.0,
        )
    )
    assert LONG_TAIL in calls[0]
    assert ("x " * 1000) not in calls[0]


# -- HTTP endpoint ------------------------------------------------------------


def _auth_headers(client):
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo

    db = client.app.state.db
    UserRepo(db).create("live-user", user_id="live-user")
    service = PairingService(db)
    token = service.exchange(service.create_code("live-user"), "live-device").token
    return {"Authorization": f"Bearer {token}"}


def test_live_bubble_endpoint_requires_auth(client):
    resp = client.post(
        "/v1/journal/live-bubble",
        json={"session_id": "s1", "transcript_tail": LONG_TAIL},
    )
    assert resp.status_code == 401


def test_live_bubble_endpoint_503_without_provider(client, monkeypatch):
    headers = _auth_headers(client)
    client.app.state.provider_candidates = []
    client.app.state.providers = type("R", (), {"names": lambda self: []})()
    resp = client.post(
        "/v1/journal/live-bubble",
        json={"session_id": "s1", "transcript_tail": LONG_TAIL, "bubbles": []},
        headers=headers,
    )
    assert resp.status_code == 503


def test_live_bubble_endpoint_resolves_journal_model_from_registry(client, monkeypatch):
    """Live bubbles use the dedicated journal model, not the chat selection."""
    import app.modules.journal.live as live_module
    from app.providers.registry import ProviderChoice

    headers = _auth_headers(client)
    registry_provider = object()
    engine_provider = object()
    calls = []

    class FakeRegistry:
        def __init__(self):
            self.select_calls = []

        def names(self):
            return ["opencode_go"]

        def get(self, name):
            return registry_provider if name == "opencode_go" else None

        async def select(self, model, preferred=None):
            self.select_calls.append((model, preferred))
            return [ProviderChoice(registry_provider)]

    async def fake_complete(provider, prompt, model=None):
        calls.append((provider, model))
        return _bubble()

    monkeypatch.setattr(live_module, "_resolve_complete", lambda: fake_complete)
    registry = FakeRegistry()
    client.app.state.providers = registry
    client.app.state.provider_candidates = [ProviderChoice(engine_provider)]

    resp = client.post(
        "/v1/journal/live-bubble",
        json={"session_id": "sess-journal-model", "transcript_tail": LONG_TAIL, "bubbles": []},
        headers=headers,
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["action"] == "bubble"
    assert registry.select_calls == [("muse-ember-1.1", "opencode_go")]
    assert calls == [(registry_provider, "muse-ember-1.1")]


def test_live_bubble_endpoint_returns_bubble(client, monkeypatch):
    import app.modules.journal.live as live_module
    from app.providers.registry import ProviderChoice

    headers = _auth_headers(client)
    calls = []

    async def fake_complete(provider, prompt):
        calls.append(prompt)
        return _bubble()

    monkeypatch.setattr(live_module, "_resolve_complete", lambda: fake_complete)
    client.app.state.provider_candidates = [ProviderChoice(object())]

    resp = client.post(
        "/v1/journal/live-bubble",
        json={
            "session_id": "sess-http-1",
            "user_id": "spoofed-user",
            "transcript_tail": LONG_TAIL,
            "bubbles": [],
            "muted_categories": [],
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["action"] == "bubble"
    assert len(body["text"].split()) <= 15
    assert len(calls) == 1
