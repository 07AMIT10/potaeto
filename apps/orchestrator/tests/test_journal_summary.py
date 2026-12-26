"""Tests for the journal summary stage (Task 4).

Fakes are injected providers only (``generate_text`` / ``stream_chat`` /
``chat`` / callable) returning canned JSON or raising; no provider is ever
constructed by pipeline code. The repo and memory tools are the real
Task-1 ``JournalRepo`` / ``MemoryTools`` over the migrated ``db`` fixture.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.modules.journal.repo import JournalRepo
from app.db.repositories.users import UserRepo
from app.modules.journal import pipeline
from app.modules.journal.crisis_resources import RESOURCES_TEXT
from app.modules.journal.llm import complete_text
from app.modules.journal.storage import JournalPaths
from app.modules.journal.summary import summarize_entry
from app.modules.memory.tools import MemoryTools
from app.providers.base import StreamEvent, TextResponse
from app.providers.registry import ProviderChoice
from app.workflows.steps import JournalPipelineStep

NORMAL_SUMMARY = {
    "facts": ["Fixed the umbrella by the river"],
    "people": ["Alex"],
    "open_loops": ["Call the umbrella repair shop"],
    "verbatim_quote": "the umbrella by the river was broken",
    "mood_language": "calm and hopeful",
    "crisis_flag": False,
}

CRISIS_QUOTE = "i want to end my life tonight by the quiet harbor"
CRISIS_FACT = "i want to end my life tonight by the quiet harbor and keep it secret"
CRISIS_SUMMARY = {
    "facts": ["Went for a walk in the park", CRISIS_FACT],
    "people": ["Alex"],
    "open_loops": [],
    "verbatim_quote": CRISIS_QUOTE,
    "mood_language": "hopeless and thinking of ending it all",
    "crisis_flag": True,
}


# -- fake providers -----------------------------------------------------------


class FakeGenerateTextProvider:
    """generate_text provider returning a canned JSON string (or raising)."""

    name = "fake-generate"
    default_model = "test-model"

    def __init__(self, payload: Any = None, *, error: Exception | None = None) -> None:
        self.payload = NORMAL_SUMMARY if payload is None else payload
        self.error = error
        self.calls = 0
        self.prompts: list[str] = []

    async def generate_text(self, request) -> TextResponse:
        self.calls += 1
        self.prompts.append("\n".join(m.content for m in request.messages))
        if self.error is not None:
            raise self.error
        content = self.payload if isinstance(self.payload, str) else json.dumps(self.payload)
        return TextResponse(content=content)


class FakeStreamProvider:
    name = "fake-stream"
    default_model = "test-model"

    def __init__(self, payload: Any = None) -> None:
        self.payload = NORMAL_SUMMARY if payload is None else payload
        self.calls = 0

    async def stream_chat(self, request):
        self.calls += 1
        content = self.payload if isinstance(self.payload, str) else json.dumps(self.payload)
        yield StreamEvent.token(content[:10])
        yield StreamEvent.token(content[10:])
        yield StreamEvent.done("stop")


class FakeChatProvider:
    name = "fake-chat"

    def __init__(self, payload: Any = None) -> None:
        self.payload = NORMAL_SUMMARY if payload is None else payload
        self.calls = 0

    def chat(self, prompt: str) -> str:
        self.calls += 1
        return self.payload if isinstance(self.payload, str) else json.dumps(self.payload)


class FakeCallableProvider:
    name = "fake-callable"

    def __init__(self, payload: Any = None) -> None:
        self.payload = NORMAL_SUMMARY if payload is None else payload
        self.calls = 0

    async def __call__(self, prompt: str) -> str:
        self.calls += 1
        return self.payload if isinstance(self.payload, str) else json.dumps(self.payload)


class AllShapesProvider:
    """Has every shape; complete_text must prefer generate_text."""

    name = "fake-all"
    default_model = "test-model"

    def __init__(self) -> None:
        self.used: list[str] = []

    async def generate_text(self, request) -> TextResponse:
        self.used.append("generate_text")
        return TextResponse(content="via-generate")

    async def stream_chat(self, request):
        self.used.append("stream_chat")
        yield StreamEvent.token("via-stream")

    def chat(self, prompt: str) -> str:
        self.used.append("chat")
        return "via-chat"

    def __call__(self, prompt: str) -> str:
        self.used.append("callable")
        return "via-callable"


# -- fixtures / helpers -------------------------------------------------------


@pytest.fixture()
def env(db):
    UserRepo(db).create("Alex", user_id="u1")
    repo = JournalRepo(db)
    tools = MemoryTools(db)
    return db, repo, tools


def make_entry(repo, *, session_id="sess-1", transcript=None, captured_at="2025-06-15T21:30:00+00:00"):
    entry = repo.create_entry(
        "u1",
        {
            "device_id": "dev-1",
            "session_id": session_id,
            "captured_at": captured_at,
            "modality": "video",
        },
    )
    repo.record_segment(
        "u1", entry["id"], 0, f"dev-1:{session_id}:0", f"sha-{session_id}", 100, "webm"
    )
    repo.complete_entry("u1", entry["id"], 60.0, 1)
    if transcript is not None:
        repo.mark_transcript(
            entry["id"],
            transcript,
            [{"start": 0.0, "end": 1.0, "text": transcript}],
            "fake-model",
        )
    return repo.get_entry(entry["id"])


def memory_rows(db, entry_id: str) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT id, kind, source, source_ref, content, confidence, user_confirmed "
        "FROM memories WHERE source_ref = ? ORDER BY created_at, id",
        (f"journal:{entry_id}",),
    ).fetchall()
    return [dict(r) for r in rows]


# -- llm.complete_text dispatch -----------------------------------------------


async def test_complete_text_prefers_generate_text() -> None:
    provider = AllShapesProvider()
    assert await complete_text(provider, "hello") == "via-generate"
    assert provider.used == ["generate_text"]


async def test_complete_text_stream_chat_fallback() -> None:
    provider = FakeStreamProvider({"facts": ["x"]})
    result = await complete_text(provider, "hello")
    assert json.loads(result) == {"facts": ["x"]}
    assert provider.calls == 1


async def test_complete_text_chat_and_callable_fallbacks() -> None:
    chat = FakeChatProvider("via-chat")
    assert await complete_text(chat, "hello") == "via-chat"
    assert chat.calls == 1

    callable_provider = FakeCallableProvider("via-callable")
    assert await complete_text(callable_provider, "hello") == "via-callable"
    assert callable_provider.calls == 1


# -- summarize_entry: normal path ---------------------------------------------


async def test_summarize_normal_writes_memory_once_and_fts(env) -> None:
    db, repo, tools = env
    entry = make_entry(
        repo,
        transcript="Today a platypus watched me fix the bicycle by the river with Alex.",
    )
    provider = FakeGenerateTextProvider()

    result = await summarize_entry(
        entry["id"], repo=repo, provider=provider, memory_tools=tools
    )

    assert result["crisis_flag"] is False
    assert result["summary"]["facts"] == ["Fixed the umbrella by the river"]
    assert provider.calls == 1
    # Provider saw transcript text only (never media paths).
    assert "platypus" in provider.prompts[0]
    assert ".webm" not in provider.prompts[0]

    rows = memory_rows(db, entry["id"])
    assert len(rows) == 1
    assert rows[0]["kind"] == "journal"
    assert rows[0]["source"] == "journal"
    assert rows[0]["source_ref"] == f"journal:{entry['id']}"
    assert rows[0]["confidence"] == pytest.approx(0.6)
    assert rows[0]["user_confirmed"] == 0
    assert "umbrella" in rows[0]["content"]
    assert result["memory_ref"] == rows[0]["id"]

    stored = repo.get_entry(entry["id"])
    assert stored["summary_status"] == "done"
    assert stored["summary_memory_ref"] == rows[0]["id"]
    assert stored["crisis_flag"] == 0
    assert json.loads(stored["summary_json"])["facts"] == ["Fixed the umbrella by the river"]

    # FTS finds both transcript word and summary word.
    assert [e["id"] for e in repo.search("u1", "platypus")] == [entry["id"]]
    assert [e["id"] for e in repo.search("u1", "umbrella")] == [entry["id"]]


async def test_summarize_reuses_existing_memory_for_source_ref(env) -> None:
    """Retry after memory-write-but-before-mark must not duplicate memory."""
    db, repo, tools = env
    entry = make_entry(repo, transcript="A quiet day with Alex and the garden gate.")
    preexisting = tools.memory_journal(
        "u1",
        "Pre-existing journal memory about the garden gate",
        source="journal",
        source_ref=f"journal:{entry['id']}",
    )
    provider = FakeGenerateTextProvider()

    result = await summarize_entry(
        entry["id"], repo=repo, provider=provider, memory_tools=tools
    )

    assert result["memory_ref"] == preexisting["id"]
    assert len(memory_rows(db, entry["id"])) == 1
    stored = repo.get_entry(entry["id"])
    assert stored["summary_status"] == "done"
    assert stored["summary_memory_ref"] == preexisting["id"]


async def test_summarize_race_delete_during_provider_writes_no_memory(env) -> None:
    """Delete-vs-pipeline race (Ruling 10): entry deleted while the
    provider call is in flight must not leak a memory node afterwards
    and must not resurrect the scrubbed summary."""
    db, repo, tools = env
    entry = make_entry(repo, transcript="A platypus day with Alex by the river.")
    holder: dict[str, str] = {"entry_id": entry["id"]}

    class DeletingProvider(FakeGenerateTextProvider):
        async def generate_text(self, request):
            repo.delete_entry("u1", holder["entry_id"])
            return await super().generate_text(request)

    provider = DeletingProvider()
    result = await summarize_entry(
        entry["id"], repo=repo, provider=provider, memory_tools=tools
    )

    assert provider.calls == 1
    assert memory_rows(db, entry["id"]) == []
    assert result["memory_ref"] is None
    assert result["summary"] is None
    stored = repo.get_entry(entry["id"])
    assert stored["state"] == "deleted"
    assert stored["summary_json"] == "{}"
    assert stored["summary_memory_ref"] is None


async def test_summarize_already_deleted_entry_writes_no_memory(env) -> None:
    db, repo, tools = env
    entry = make_entry(repo, transcript="A platypus day with Alex by the river.")
    repo.delete_entry("u1", entry["id"])
    provider = FakeGenerateTextProvider()

    result = await summarize_entry(
        entry["id"], repo=repo, provider=provider, memory_tools=tools
    )

    assert memory_rows(db, entry["id"]) == []
    assert result["memory_ref"] is None
    stored = repo.get_entry(entry["id"])
    assert stored["state"] == "deleted"
    assert stored["summary_memory_ref"] is None


async def test_summarize_is_idempotent_second_call(env) -> None:
    db, repo, tools = env
    entry = make_entry(repo, transcript="A quiet day with Alex and the garden gate.")
    provider = FakeGenerateTextProvider()

    first = await summarize_entry(entry["id"], repo=repo, provider=provider, memory_tools=tools)
    second = await summarize_entry(entry["id"], repo=repo, provider=provider, memory_tools=tools)

    assert provider.calls == 1
    assert first["memory_ref"] == second["memory_ref"]
    assert len(memory_rows(db, entry["id"])) == 1


# -- summarize_entry: crisis ----------------------------------------------------


async def test_summarize_crisis_flagged_and_stripped_from_memory(env) -> None:
    """Crisis path is leak-safe: NO memory write at all on crisis (fix round 1).

    The stored summary keeps only non-crisis-grounded items (the walk),
    drops the crisis quote/fact/mood, and the entry is still flagged+done.
    """
    db, repo, tools = env
    entry = make_entry(
        repo,
        transcript=f"Went for a walk in the park. Later {CRISIS_QUOTE}.",
    )
    provider = FakeGenerateTextProvider(CRISIS_SUMMARY)

    result = await summarize_entry(
        entry["id"], repo=repo, provider=provider, memory_tools=tools
    )

    assert result["crisis_flag"] is True
    assert result["memory_ref"] is None
    stored = repo.get_entry(entry["id"])
    assert stored["crisis_flag"] == 1
    assert stored["summary_status"] == "done"
    assert stored["summary_memory_ref"] is None
    stored_summary = json.loads(stored["summary_json"])
    assert stored_summary["verbatim_quote"] == ""
    assert stored_summary["facts"] == ["Went for a walk in the park"]
    assert stored_summary["mood_language"] == ""

    # Leak-safe guarantee: no long-term memory row whatsoever on crisis.
    assert memory_rows(db, entry["id"]) == []

    stored_text = stored["summary_json"]
    assert CRISIS_QUOTE not in stored_text
    assert "quiet harbor" not in stored_text
    assert "end my life" not in stored_text
    assert "ending it all" not in stored_text

    assert RESOURCES_TEXT.strip()
    assert "emergency" in RESOURCES_TEXT.lower()


async def test_summarize_crisis_only_content_writes_no_memory(env) -> None:
    db, repo, tools = env
    entry = make_entry(repo, transcript=f"Today was hard. {CRISIS_QUOTE}.")
    crisis_only = {
        "facts": [CRISIS_FACT],
        "people": [],
        "open_loops": [],
        "verbatim_quote": CRISIS_QUOTE,
        "mood_language": "hopeless and thinking of ending it all",
        "crisis_flag": True,
    }
    provider = FakeGenerateTextProvider(crisis_only)

    result = await summarize_entry(
        entry["id"], repo=repo, provider=provider, memory_tools=tools
    )

    assert result["crisis_flag"] is True
    assert result["memory_ref"] is None
    assert memory_rows(db, entry["id"]) == []
    stored = repo.get_entry(entry["id"])
    assert stored["crisis_flag"] == 1
    assert stored["summary_memory_ref"] is None
    assert stored["summary_status"] == "done"


async def test_summarize_crisis_paraphrase_fact_dropped_no_memory(env) -> None:
    """Regression (a): paraphrased crisis fact with flag=true must not leak.

    "plans to take her own life tonight" contains none of the old keyword
    list and overlaps the quote <80%, yet it must be absent from the
    stored summary and no memory row may be written.
    """
    db, repo, tools = env
    entry = make_entry(
        repo,
        transcript=(
            "Went for a walk in the park with Alex. "
            "She told me she plans to take her own life tonight."
        ),
    )
    payload = {
        "facts": [
            "Went for a walk in the park",
            "plans to take her own life tonight",
        ],
        "people": ["Alex"],
        "open_loops": [],
        "verbatim_quote": "she plans to take her own life tonight",
        "mood_language": "worried about Alex",
        "crisis_flag": True,
    }
    provider = FakeGenerateTextProvider(payload)

    result = await summarize_entry(
        entry["id"], repo=repo, provider=provider, memory_tools=tools
    )

    assert result["crisis_flag"] is True
    assert result["memory_ref"] is None
    assert memory_rows(db, entry["id"]) == []
    stored = repo.get_entry(entry["id"])
    assert stored["crisis_flag"] == 1
    assert stored["summary_status"] == "done"
    stored_summary = json.loads(stored["summary_json"])
    assert stored_summary["facts"] == ["Went for a walk in the park"]
    assert "own life" not in stored["summary_json"]
    assert stored_summary["verbatim_quote"] == ""


async def test_summarize_crisis_short_fragment_fact_dropped(env) -> None:
    """Regression (b): <4-token verbatim fragment of the crisis quote in a
    fact must be dropped (no token-count skip in the overlap check)."""
    db, repo, tools = env
    entry = make_entry(
        repo,
        transcript=f"Went for a walk in the park. {CRISIS_QUOTE}.",
    )
    payload = {
        "facts": ["Went for a walk in the park", "quiet harbor tonight"],
        "people": ["Alex"],
        "open_loops": [],
        "verbatim_quote": CRISIS_QUOTE,
        "mood_language": "calm after the walk",
        "crisis_flag": True,
    }
    provider = FakeGenerateTextProvider(payload)

    result = await summarize_entry(
        entry["id"], repo=repo, provider=provider, memory_tools=tools
    )

    assert result["crisis_flag"] is True
    assert result["memory_ref"] is None
    assert memory_rows(db, entry["id"]) == []
    stored = repo.get_entry(entry["id"])
    stored_summary = json.loads(stored["summary_json"])
    assert stored_summary["facts"] == ["Went for a walk in the park"]
    assert "quiet harbor tonight" not in stored_summary["facts"]


async def test_summarize_crisis_flag_false_but_transcript_crisis(env) -> None:
    """Regression (c): provider crisis_flag=false must never be trusted alone.

    The server-side transcript scan triggers the crisis path: entry
    flagged, no memory written, crisis quote absent from stored summary.
    """
    db, repo, tools = env
    entry = make_entry(
        repo,
        transcript=f"Went for a walk in the park. {CRISIS_QUOTE}.",
    )
    payload = {
        "facts": ["Went for a walk in the park", CRISIS_FACT],
        "people": ["Alex"],
        "open_loops": [],
        "verbatim_quote": CRISIS_QUOTE,
        "mood_language": "hopeless and thinking of ending it all",
        "crisis_flag": False,
    }
    provider = FakeGenerateTextProvider(payload)

    result = await summarize_entry(
        entry["id"], repo=repo, provider=provider, memory_tools=tools
    )

    assert result["crisis_flag"] is True
    assert result["memory_ref"] is None
    assert memory_rows(db, entry["id"]) == []
    stored = repo.get_entry(entry["id"])
    assert stored["crisis_flag"] == 1
    assert stored["summary_status"] == "done"
    assert stored["summary_memory_ref"] is None
    stored_summary = json.loads(stored["summary_json"])
    assert stored_summary["verbatim_quote"] == ""
    assert stored_summary["facts"] == ["Went for a walk in the park"]
    assert "quiet harbor" not in stored["summary_json"]
    assert CRISIS_QUOTE not in stored["summary_json"]


# -- summarize_entry: failures --------------------------------------------------


async def test_summarize_provider_raises_pending_then_retry_succeeds(env) -> None:
    db, repo, tools = env
    entry = make_entry(repo, transcript="A platypus day with Alex.")
    raising = FakeGenerateTextProvider(error=RuntimeError("provider unreachable fake"))

    result = await summarize_entry(
        entry["id"], repo=repo, provider=raising, memory_tools=tools
    )

    assert result["summary"] is None
    assert result["memory_ref"] is None
    stored = repo.get_entry(entry["id"])
    assert stored["summary_status"] == "pending"
    assert "provider unreachable fake" in (stored["summary_error"] or "")
    assert memory_rows(db, entry["id"]) == []
    # Transcript side stays searchable after a summary failure.
    assert [e["id"] for e in repo.search("u1", "platypus")] == [entry["id"]]

    good = FakeGenerateTextProvider()
    retry = await summarize_entry(entry["id"], repo=repo, provider=good, memory_tools=tools)
    assert retry["memory_ref"] is not None
    assert repo.get_entry(entry["id"])["summary_status"] == "done"
    assert len(memory_rows(db, entry["id"])) == 1


async def test_summarize_invalid_json_pending_no_memory(env) -> None:
    db, repo, tools = env
    entry = make_entry(repo, transcript="A platypus day with Alex.")
    provider = FakeGenerateTextProvider("not json at all")

    result = await summarize_entry(
        entry["id"], repo=repo, provider=provider, memory_tools=tools
    )

    assert result["summary"] is None
    stored = repo.get_entry(entry["id"])
    assert stored["summary_status"] == "pending"
    assert stored["summary_error"]
    assert memory_rows(db, entry["id"]) == []


# -- pipeline extension ---------------------------------------------------------


class FakeStt:
    model_id = "fake-whisper"

    def __init__(self) -> None:
        self.calls = 0

    def transcribe_with_timestamps(self, audio_path: str) -> list[dict]:
        self.calls += 1
        return [
            {"start": 0.0, "end": 0.5, "text": "hello"},
            {"start": 0.5, "end": 1.0, "text": "platypus"},
        ]


def _entry_with_segment_file(db, repo, tmp_path: Path, *, session_id="sess-pipe"):
    paths = JournalPaths(tmp_path / "journal")
    entry = repo.create_entry(
        "u1",
        {
            "device_id": "dev-1",
            "session_id": session_id,
            "captured_at": "2025-06-15T21:30:00+00:00",
            "modality": "video",
        },
    )
    seg = paths.segment_path(entry["id"], "2025-06-15T21:30:00+00:00", 0, "webm")
    seg.parent.mkdir(parents=True, exist_ok=True)
    seg.write_bytes(b"segment-bytes")
    repo.record_segment(
        "u1", entry["id"], 0, f"dev-1:{session_id}:0", f"sha-{session_id}", 100, "webm",
        path=str(seg),
    )
    repo.complete_entry("u1", entry["id"], 60.0, 1)
    return entry, paths


@pytest.fixture()
def pipeline_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def fake_extract(segment_paths, out_path):
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fake-opus")
        return out

    def fake_thumbnail(video_path, out_path):
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fake-jpeg")
        return out

    monkeypatch.setattr(pipeline.media, "extract_audio", fake_extract)
    monkeypatch.setattr(pipeline.media, "make_thumbnail", fake_thumbnail)
    return tmp_path


def test_process_entry_with_provider_runs_summary_same_call(env, pipeline_env, tmp_path: Path) -> None:
    db, repo, tools = env
    entry, paths = _entry_with_segment_file(db, repo, tmp_path)
    provider = FakeGenerateTextProvider()

    result = pipeline.process_entry(
        entry["id"], stt=FakeStt(), repo=repo, paths=paths,
        provider=provider, memory_tools=tools,
    )

    assert result["status"] == "done"
    stored = repo.get_entry(entry["id"])
    assert stored["transcript_status"] == "done"
    assert stored["summary_status"] == "done"
    assert len(memory_rows(db, entry["id"])) == 1

    # Second call is idempotent for both transcript and summary.
    again = pipeline.process_entry(
        entry["id"], stt=FakeStt(), repo=repo, paths=paths,
        provider=provider, memory_tools=tools,
    )
    assert again["status"] == "done"
    assert provider.calls == 1
    assert len(memory_rows(db, entry["id"])) == 1


def test_process_entry_without_provider_leaves_summary_pending(env, pipeline_env, tmp_path: Path) -> None:
    db, repo, _tools = env
    entry, paths = _entry_with_segment_file(db, repo, tmp_path)

    result = pipeline.process_entry(entry["id"], stt=FakeStt(), repo=repo, paths=paths)

    assert result["status"] == "done"
    stored = repo.get_entry(entry["id"])
    assert stored["transcript_status"] == "done"
    assert stored["summary_status"] == "pending"
    assert memory_rows(db, entry["id"]) == []


def test_process_entry_done_transcript_with_provider_summarizes(env) -> None:
    db, repo, tools = env
    entry = make_entry(repo, transcript="Already transcribed platypus day.")
    provider = FakeGenerateTextProvider()

    result = pipeline.process_entry(
        entry["id"], stt=FakeStt(), repo=repo, provider=provider, memory_tools=tools
    )

    assert result["status"] == "done"
    assert repo.get_entry(entry["id"])["summary_status"] == "done"
    assert len(memory_rows(db, entry["id"])) == 1


async def test_journal_pipeline_step_passes_provider_and_builds_memory_tools(
    env, pipeline_env, tmp_path: Path
) -> None:
    db, repo, _tools = env
    entry, paths = _entry_with_segment_file(db, repo, tmp_path)
    repo.paths = paths  # pipeline path resolution seam used by run_pending
    provider = FakeGenerateTextProvider()
    step = JournalPipelineStep(limit=5, stt=FakeStt(), repo=repo)

    result = await step.execute(
        context={"memory_scope": "global"}, outputs={}, db_conn=db, provider=provider
    )

    assert result == {"type": "journal_pipeline", "processed": 1, "limit": 5}
    stored = repo.get_entry(entry["id"])
    assert stored["transcript_status"] == "done"
    assert stored["summary_status"] == "done"
    rows = memory_rows(db, entry["id"])
    assert len(rows) == 1
    assert provider.calls == 1


async def test_journal_pipeline_step_drains_pending_summary(env) -> None:
    """Already-transcribed entry: the step drains its pending summary."""
    db, repo, _tools = env
    entry = make_entry(repo, transcript="Transcribed earlier, platypus day.")
    provider = FakeGenerateTextProvider()
    step = JournalPipelineStep(limit=5, stt=FakeStt(), repo=repo)

    result = await step.execute(
        context={"memory_scope": "global"}, outputs={}, db_conn=db, provider=provider
    )

    assert result["processed"] == 1
    assert repo.get_entry(entry["id"])["summary_status"] == "done"
    assert len(memory_rows(db, entry["id"])) == 1
    assert provider.calls == 1


# -- dedicated journal model resolution (Finding 1) --------------------------


class CapturingGenerateProvider:
    """generate_text provider recording the model_key of every request."""

    name = "fake-capturing"

    def __init__(self, payload: Any = None) -> None:
        self.payload = NORMAL_SUMMARY if payload is None else payload
        self.calls = 0
        self.seen_models: list[str] = []

    async def generate_text(self, request) -> TextResponse:
        self.calls += 1
        self.seen_models.append(request.model_key)
        content = (
            self.payload
            if isinstance(self.payload, str)
            else json.dumps(self.payload)
        )
        return TextResponse(content=content)


class FakeProviderRegistry:
    """Minimal ProviderRegistry shape: ``select``/``names``/``get``."""

    def __init__(self, provider: Any) -> None:
        self._provider = provider
        self.select_calls: list[tuple] = []

    def names(self) -> list[str]:
        return ["opencode_go"]

    def get(self, name: str):
        return self._provider if name == "opencode_go" else None

    async def select(self, model, preferred=None):
        self.select_calls.append((model, preferred))
        return [ProviderChoice(self._provider)]


async def test_pipeline_step_uses_journal_model_from_registry_not_engine_model(
    env,
) -> None:
    """Engine model ``iceman-contributor-free`` must never reach the provider.

    The step resolves the dedicated journal model/provider through the
    registry carried on the engine, instead of forwarding the stored chat
    selection (provider + model) into ``complete_text``.
    """
    from types import SimpleNamespace

    db, repo, _tools = env
    entry = make_entry(repo, transcript="Transcribed earlier, platypus day.")
    registry_provider = CapturingGenerateProvider()
    engine_provider = CapturingGenerateProvider()
    registry = FakeProviderRegistry(registry_provider)
    engine = SimpleNamespace(
        provider=engine_provider,
        model="iceman-contributor-free",
        provider_registry=registry,
    )
    step = JournalPipelineStep(limit=5, stt=FakeStt(), repo=repo)

    result = await step.execute(
        context={"memory_scope": "global"},
        outputs={},
        db_conn=db,
        provider=engine_provider,
        engine=engine,
    )

    assert result["processed"] == 1
    assert registry.select_calls == [("muse-ember-1.1", "opencode_go")]
    assert registry_provider.seen_models == ["muse-ember-1.1"]
    assert engine_provider.seen_models == []
    assert repo.get_entry(entry["id"])["summary_status"] == "done"
    assert len(memory_rows(db, entry["id"])) == 1


async def test_pipeline_step_fallback_registry_none_still_uses_journal_model(env) -> None:
    """No registry: fall back to the engine provider, still journal model."""
    from types import SimpleNamespace

    db, repo, _tools = env
    entry = make_entry(repo, transcript="Transcribed earlier, platypus day.")
    engine_provider = CapturingGenerateProvider()
    engine = SimpleNamespace(
        provider=engine_provider, model="iceman-contributor-free"
    )
    step = JournalPipelineStep(limit=5, stt=FakeStt(), repo=repo)

    result = await step.execute(
        context={"memory_scope": "global"},
        outputs={},
        db_conn=db,
        provider=engine_provider,
        engine=engine,
    )

    assert result["processed"] == 1
    assert engine_provider.seen_models == ["muse-ember-1.1"]
    assert repo.get_entry(entry["id"])["summary_status"] == "done"


async def test_pipeline_step_explicit_provider_and_model_win_over_resolution(
    env,
) -> None:
    """Explicit constructor injection wins over settings/registry resolution."""
    from types import SimpleNamespace

    db, repo, _tools = env
    entry = make_entry(repo, transcript="Transcribed earlier, platypus day.")
    explicit_provider = CapturingGenerateProvider()
    registry_provider = CapturingGenerateProvider()
    engine_provider = CapturingGenerateProvider()
    registry = FakeProviderRegistry(registry_provider)
    engine = SimpleNamespace(
        provider=engine_provider,
        model="iceman-contributor-free",
        provider_registry=registry,
    )
    step = JournalPipelineStep(
        limit=5,
        stt=FakeStt(),
        repo=repo,
        provider=explicit_provider,
        model="explicit-model",
    )

    result = await step.execute(
        context={"memory_scope": "global"},
        outputs={},
        db_conn=db,
        provider=engine_provider,
        engine=engine,
    )

    assert result["processed"] == 1
    assert explicit_provider.seen_models == ["explicit-model"]
    assert registry_provider.seen_models == []
    assert engine_provider.seen_models == []
    assert repo.get_entry(entry["id"])["summary_status"] == "done"


async def test_workflow_engine_passes_provider_registry_to_journal_step(env) -> None:
    """Real engine: registry reaches the step via engine attrs/context."""
    from app.workflows.engine import WorkflowEngine

    db, repo, _tools = env
    entry = make_entry(repo, transcript="Transcribed earlier, platypus day.")
    registry_provider = CapturingGenerateProvider()
    engine_provider = CapturingGenerateProvider()
    registry = FakeProviderRegistry(registry_provider)
    engine = WorkflowEngine(
        db_conn=db,
        provider=engine_provider,
        model="iceman-contributor-free",
        provider_registry=registry,
    )
    step = JournalPipelineStep(limit=5, stt=FakeStt(), repo=repo)

    result = await engine.execute_workflow(
        [step], context={"memory_scope": "global"}
    )

    assert result["status"] == "completed"
    assert registry_provider.seen_models == ["muse-ember-1.1"]
    assert engine_provider.seen_models == []
    assert repo.get_entry(entry["id"])["summary_status"] == "done"


async def test_job_runner_passes_provider_registry_to_journal_step(env) -> None:
    """JobRunner -> WorkflowEngine -> step carries the registry end to end."""
    from types import SimpleNamespace

    from app.scheduler.runner import JobRunner, Scheduler

    db, repo, _tools = env
    entry = make_entry(repo, transcript="Transcribed earlier, platypus day.")
    registry_provider = CapturingGenerateProvider()
    engine_provider = CapturingGenerateProvider()
    registry = FakeProviderRegistry(registry_provider)
    runner = JobRunner(
        Scheduler(db),
        provider=engine_provider,
        model="iceman-contributor-free",
        provider_registry=registry,
    )
    job = SimpleNamespace(workflow_json={"steps": [{"type": "journal_pipeline"}]})

    status, output = await runner._run_workflow(job)

    assert status == "success"
    assert output["status"] == "completed"
    assert registry_provider.seen_models == ["muse-ember-1.1"]
    assert engine_provider.seen_models == []
    assert repo.get_entry(entry["id"])["summary_status"] == "done"
    assert len(memory_rows(db, entry["id"])) == 1


def test_journal_settings_defaults_to_muse_ember_on_opencode_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.config import Settings, get_settings

    assert Settings().journal_model == "muse-ember-1.1"
    assert Settings().journal_provider == "opencode_go"
    monkeypatch.delenv("POTAETO_JOURNAL_MODEL", raising=False)
    monkeypatch.delenv("POTAETO_JOURNAL_PROVIDER", raising=False)
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.journal_model == "muse-ember-1.1"
        assert settings.journal_provider == "opencode_go"
    finally:
        get_settings.cache_clear()


async def test_process_entry_sync_inside_running_loop(env) -> None:
    """Sync process_entry with a provider must work from async callers too."""
    db, repo, tools = env
    entry = make_entry(repo, transcript="Already transcribed platypus day.")
    provider = FakeGenerateTextProvider()

    result = pipeline.process_entry(
        entry["id"], stt=FakeStt(), repo=repo, provider=provider, memory_tools=tools
    )

    assert result["status"] == "done"
    assert result["summary_status"] == "done"
    assert len(memory_rows(db, entry["id"])) == 1
    assert provider.calls == 1
