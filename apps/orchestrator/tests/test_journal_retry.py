"""Journal pipeline retry/terminal-failure and non-blocking drain tests."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from app.modules.journal.repo import JournalRepo
from app.db.repositories.users import UserRepo
from app.modules.journal import pipeline
from app.modules.journal.settings import JournalSettings
from app.modules.journal.storage import JournalPaths
from app.modules.journal.summary import summarize_entry
from app.modules.memory.tools import MemoryTools
from app.providers.base import TextResponse
from app.workflows.steps import JournalPipelineStep

NORMAL_SUMMARY = {
    "facts": ["Fixed the umbrella by the river"],
    "people": ["Alex"],
    "open_loops": [],
    "verbatim_quote": "umbrella by the river",
    "mood_language": "calm",
    "crisis_flag": False,
}


class CountingStt:
    model_id = "fake-whisper"

    def __init__(self, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    def transcribe_with_timestamps(self, audio_path: str) -> list[dict[str, Any]]:
        self.calls += 1
        if self.fail:
            raise RuntimeError(f"whisper boom {self.calls}")
        return [{"start": 0.0, "end": 1.0, "text": "hello"}]


class FakeProvider:
    name = "fake-provider"
    default_model = "test-model"

    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    async def generate_text(self, request) -> TextResponse:
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider down")
        return TextResponse(content=json.dumps(NORMAL_SUMMARY))


@pytest.fixture()
def journal_env(db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    UserRepo(db).create("Alex", user_id="u1")
    repo = JournalRepo(db)
    paths = JournalPaths(tmp_path / "journal")
    paths.ensure()
    repo.paths = paths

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
    return db, repo, paths


def _make_entry(
    repo: JournalRepo,
    paths: JournalPaths,
    *,
    session_id: str = "sess-retry",
    captured_at: str = "2026-12-14T20:00:00+00:00",
) -> str:
    entry = repo.create_entry(
        "u1",
        {
            "device_id": "dev-1",
            "session_id": session_id,
            "captured_at": captured_at,
            "modality": "video",
        },
    )
    seg = paths.segment_path(entry["id"], captured_at, 0, "webm")
    seg.parent.mkdir(parents=True, exist_ok=True)
    seg.write_bytes(b"segment-bytes")
    repo.record_segment(
        "u1", entry["id"], 0, f"dev-1:{session_id}:0", f"sha-{session_id}",
        100, "webm", path=str(seg),
    )
    repo.complete_entry("u1", entry["id"], 60.0, 1)
    return entry["id"]


async def test_process_entry_async_keeps_event_loop_responsive(journal_env) -> None:
    """Blocking ffmpeg/whisper work must not freeze /v1/live or heartbeats."""
    _db, repo, paths = journal_env
    entry_id = _make_entry(repo, paths)
    started = threading.Event()
    release = threading.Event()

    class BlockingStt:
        model_id = "blocking-whisper"

        def transcribe_with_timestamps(self, audio_path: str):
            started.set()
            if not release.wait(2.0):
                raise RuntimeError("event loop was blocked during transcription")
            return [{"start": 0.0, "end": 1.0, "text": "hello"}]

    task = asyncio.create_task(
        pipeline.process_entry_async(
            entry_id, stt=BlockingStt(), repo=repo, paths=paths
        )
    )
    for _ in range(200):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    assert started.is_set(), "transcription never started"

    # While STT is blocked in a worker thread, the event loop schedules work.
    await asyncio.wait_for(asyncio.sleep(0.05), timeout=0.5)
    release.set()
    result = await asyncio.wait_for(task, timeout=2.0)

    assert result["status"] == "done"
    assert repo.get_entry(entry_id)["transcript_status"] == "done"


async def test_pipeline_step_without_provider_keeps_event_loop_responsive(
    journal_env,
) -> None:
    _db, repo, paths = journal_env
    entry_id = _make_entry(repo, paths)
    started = threading.Event()
    release = threading.Event()

    class BlockingStt:
        model_id = "blocking-whisper"

        def transcribe_with_timestamps(self, audio_path: str):
            started.set()
            if not release.wait(2.0):
                raise RuntimeError("event loop was blocked during transcription")
            return [{"start": 0.0, "end": 1.0, "text": "hello"}]

    step = JournalPipelineStep(limit=5, stt=BlockingStt(), repo=repo)
    task = asyncio.create_task(step.execute(context={}, outputs={}))
    for _ in range(200):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    assert started.is_set(), "transcription never started"
    await asyncio.wait_for(asyncio.sleep(0.05), timeout=0.5)
    release.set()
    result = await asyncio.wait_for(task, timeout=2.0)

    assert result["processed"] == 1
    assert repo.get_entry(entry_id)["transcript_status"] == "done"


def test_transcript_retry_marks_failed_then_retries_after_cooldown(
    journal_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, repo, paths = journal_env
    entry_id = _make_entry(repo, paths)
    failing = CountingStt(fail=True)

    for attempt in range(1, JournalSettings.MAX_TRANSCRIPT_ATTEMPTS + 1):
        result = pipeline.process_entry(
            entry_id, stt=failing, repo=repo, paths=paths
        )
        stored = repo.get_entry(entry_id)
        assert f"whisper boom {attempt}" in (stored["transcript_error"] or "")
        if attempt < JournalSettings.MAX_TRANSCRIPT_ATTEMPTS:
            assert stored["transcript_status"] == "pending"
            assert result["status"] == "pending"
        else:
            assert stored["transcript_status"] == "failed"
            assert result["status"] == "failed"

    # Freshly failed entries stay visibly failed and are not retried inside
    # the cooldown window.
    good = CountingStt()
    assert pipeline.run_pending(repo, good, limit=5, paths=paths) == 0
    assert good.calls == 0
    assert repo.get_entry(entry_id)["transcript_status"] == "failed"

    monkeypatch.setattr(JournalSettings, "FAILED_RETRY_SECONDS", 0)
    assert pipeline.run_pending(repo, good, limit=5, paths=paths) == 1
    assert good.calls == 1
    stored = repo.get_entry(entry_id)
    assert stored["transcript_status"] == "done"
    assert stored["transcript_error"] is None
    retry_row = db.execute(
        "SELECT 1 FROM journal_retry_state WHERE entry_id = ? AND stage = 'transcript'",
        (entry_id,),
    ).fetchone()
    assert retry_row is None


async def test_summary_retry_marks_failed_then_retries_after_cooldown(
    journal_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, repo, paths = journal_env
    entry_id = _make_entry(repo, paths)
    repo.mark_transcript(entry_id, "hello transcript", [], "fake-whisper")
    tools = MemoryTools(db)
    bad = FakeProvider(fail=True)

    for attempt in range(1, JournalSettings.MAX_SUMMARY_ATTEMPTS + 1):
        result = await summarize_entry(
            entry_id, repo=repo, provider=bad, memory_tools=tools
        )
        stored = repo.get_entry(entry_id)
        assert "provider down" in (stored["summary_error"] or "")
        if attempt < JournalSettings.MAX_SUMMARY_ATTEMPTS:
            assert stored["summary_status"] == "pending"
            assert result["summary_status"] == "pending"
        else:
            assert stored["summary_status"] == "failed"
            assert result["summary_status"] == "failed"

    good = FakeProvider()
    assert await pipeline.run_pending_async(
        repo, CountingStt(), limit=5, paths=paths,
        provider=good, memory_tools=tools,
    ) == 0
    assert good.calls == 0
    assert repo.get_entry(entry_id)["summary_status"] == "failed"

    monkeypatch.setattr(JournalSettings, "FAILED_RETRY_SECONDS", 0)
    processed = await pipeline.run_pending_async(
        repo, CountingStt(), limit=5, paths=paths,
        provider=good, memory_tools=tools,
    )
    assert processed == 1
    assert good.calls == 1
    stored = repo.get_entry(entry_id)
    assert stored["summary_status"] == "done"
    assert stored["summary_error"] is None
    assert stored["summary_memory_ref"] is not None
    memory = db.execute(
        "SELECT id FROM memories WHERE source_ref = ?", (f"journal:{entry_id}",)
    ).fetchone()
    assert memory is not None


async def test_sweep_drains_pending_transcript_and_pending_summary(journal_env) -> None:
    db, repo, paths = journal_env
    pending_id = _make_entry(repo, paths, session_id="sess-pending")
    transcribed_id = _make_entry(
        repo, paths, session_id="sess-summary",
        captured_at="2026-12-15T20:00:00+00:00",
    )
    repo.mark_transcript(transcribed_id, "already transcribed", [], "whisper")
    provider = FakeProvider()
    tools = MemoryTools(db)

    processed = await pipeline.run_pending_async(
        repo, CountingStt(), limit=5, paths=paths,
        provider=provider, memory_tools=tools,
    )

    assert processed == 2
    assert provider.calls == 2
    for entry_id in (pending_id, transcribed_id):
        stored = repo.get_entry(entry_id)
        assert stored["transcript_status"] == "done"
        assert stored["summary_status"] == "done"
