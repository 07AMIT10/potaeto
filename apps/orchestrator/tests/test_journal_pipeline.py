"""Tests for the journal media pipeline (Task 3).

Fakes implement the real Task-1 ``JournalRepo`` / ``JournalPaths`` method
names and signatures (``app.modules.journal.repo`` /
``app.modules.journal.storage``), pinned per controller Ruling 7:

- ``get_entry(entry_id)`` dual-form (also ``get_entry(user_id, entry_id)``)
- ``list_segments(entry_id, user_id=None)``
- ``pending_transcripts(*, limit=5, user_id=None)`` (keyword-only)
- ``mark_transcript(entry_id, text, words, model_id)``
- ``record_transcript_error(entry_id, error)``
- ``set_entry_media(entry_id, audio_path=None, thumb_path=None)``
- ``JournalPaths``-shaped object: ``entry_video_dir(entry_id, captured_at)``,
  ``segment_path(entry_id, captured_at, seq, ext="webm")``,
  ``audio_path(entry_id)``, ``thumb_path(entry_id)``.

ffmpeg is absent on this host, so real extraction tests are skipped via a
``shutil.which``/custom-bin guard and pipeline tests monkeypatch the media
functions with fakes that write dummy output files.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from app.modules.journal import media, pipeline
from app.workflows.steps import STEP_REGISTRY, JournalPipelineStep, parse_step

WORDS = [
    {"start": 0.0, "end": 0.5, "text": "hello"},
    {"start": 0.5, "end": 1.1, "text": "brave"},
    {"start": 1.1, "end": 1.8, "text": "world"},
]


class FakePaths:
    """JournalPaths-shaped fake rooted at a tmp dir."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def entry_video_dir(self, entry_id: str, captured_at: Any) -> Path:
        d = self.root / "videos" / str(entry_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def segment_path(
        self, entry_id: str, captured_at: Any, seq: int, ext: str = "webm"
    ) -> Path:
        return self.entry_video_dir(entry_id, captured_at) / f"seg-{seq:03d}.{ext}"

    def audio_path(self, entry_id: str) -> Path:
        return self.root / "audio" / f"{entry_id}.opus"

    def thumb_path(self, entry_id: str) -> Path:
        return self.root / "audio" / f"{entry_id}.jpg"


class FakeRepo:
    """In-memory JournalRepo fake with the real Task-1 method signatures."""

    def __init__(self, paths: FakePaths) -> None:
        self.paths = paths
        self.entries: dict[str, dict[str, Any]] = {}
        self.segments: dict[str, list[dict[str, Any]]] = {}
        self.media_calls: list[tuple] = []

    def add_entry(self, entry: dict[str, Any], segment_paths: list[Path]) -> None:
        eid = entry["id"]
        self.entries[eid] = dict(entry)
        self.entries[eid].setdefault("transcript_status", "pending")
        self.entries[eid].setdefault("state", "server_verified")
        self.entries[eid].setdefault("transcript_version", 0)
        self.segments[eid] = [
            {
                "seq": i,
                "sha256": f"sha-{eid}-{i}",
                "path": str(p),
                "ext": p.suffix.lstrip("."),
            }
            for i, p in enumerate(segment_paths)
        ]

    def get_entry(self, *args: str, user_id: str | None = None) -> dict[str, Any] | None:
        """Dual-form like the real repo: (entry_id) or (user_id, entry_id)."""
        if len(args) == 1:
            entry_id = args[0]
        elif len(args) == 2:
            entry_id = args[1]
        else:
            raise TypeError("get_entry expects (entry_id) or (user_id, entry_id)")
        entry = self.entries.get(entry_id)
        return dict(entry) if entry is not None else None

    def list_segments(
        self, entry_id: str, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        return [dict(s) for s in self.segments.get(entry_id, [])]

    def pending_transcripts(
        self, *, limit: int = 5, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        pending = [
            dict(e)
            for e in self.entries.values()
            if e["state"] == "server_verified" and e["transcript_status"] == "pending"
        ]
        pending.sort(key=lambda e: (str(e.get("captured_at", "")), e["id"]))
        return pending[:limit]

    def mark_transcript(self, entry_id, text, words, model_id) -> None:
        e = self.entries[entry_id]
        e["transcript_text"] = text
        e["transcript_words"] = words
        e["transcript_model_id"] = model_id
        e["transcript_status"] = "done"
        e["transcript_version"] += 1

    def set_entry_media(
        self, entry_id: str, audio_path: str | None = None, thumb_path: str | None = None
    ) -> None:
        self.media_calls.append((entry_id, audio_path, thumb_path))
        self.entries[entry_id]["audio_path"] = audio_path
        self.entries[entry_id]["thumb_path"] = thumb_path

    def record_transcript_error(self, entry_id: str, error: Any) -> None:
        self.entries[entry_id]["transcript_error"] = str(error)
        # status intentionally stays "pending"


class FakeStt:
    model_id = "ggml-base.en"

    def __init__(self, fail_for: set[str] | None = None) -> None:
        self.calls = 0
        self.fail_for = fail_for or set()
        self.seen_paths: list[str] = []

    def transcribe_with_timestamps(self, audio_path: str) -> list[dict]:
        self.calls += 1
        self.seen_paths.append(audio_path)
        if any(f in audio_path for f in self.fail_for):
            raise RuntimeError("whisper boom")
        return [dict(w) for w in WORDS]


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = FakePaths(tmp_path)
    repo = FakeRepo(paths)

    def fake_extract(entry_dir, out_path):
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
    return repo, paths


def _add_video_entry(repo: FakeRepo, paths: FakePaths, entry_id: str, captured: str,
                     modality: str = "video") -> None:
    ext = "webm" if modality == "video" else "m4a"
    seg_paths = [
        paths.segment_path(entry_id, captured, 0, ext),
        paths.segment_path(entry_id, captured, 1, ext),
    ]
    for p in seg_paths:
        p.write_bytes(b"segment-bytes")
    repo.add_entry(
        {"id": entry_id, "captured_at": captured, "modality": modality}, seg_paths
    )


def test_process_entry_happy_path(env) -> None:
    repo, paths = env
    _add_video_entry(repo, paths, "e1", "2026-12-13T20:00:00")
    stt = FakeStt()

    result = pipeline.process_entry("e1", stt=stt, repo=repo)

    entry = repo.entries["e1"]
    assert result["status"] == "done"
    assert entry["transcript_status"] == "done"
    assert entry["transcript_text"] == "hello brave world"
    assert entry["transcript_words"] == WORDS
    assert entry["transcript_model_id"] == "ggml-base.en"
    assert entry["transcript_version"] == 1
    assert repo.media_calls == [
        ("e1", str(paths.audio_path("e1")), str(paths.thumb_path("e1")))
    ]
    assert Path(paths.audio_path("e1")).exists()
    assert Path(paths.thumb_path("e1")).exists()


def test_process_entry_second_call_on_done_is_noop(env) -> None:
    """Already-done entry: process_entry must not re-run STT (idempotency)."""
    repo, paths = env
    _add_video_entry(repo, paths, "e1", "2026-12-13T20:00:00")
    stt = FakeStt()

    first = pipeline.process_entry("e1", stt=stt, repo=repo)
    second = pipeline.process_entry("e1", stt=stt, repo=repo)

    assert first["status"] == "done"
    assert second["status"] == "done"
    assert second.get("skipped") is True
    assert stt.calls == 1
    assert repo.entries["e1"]["transcript_version"] == 1


def test_process_entry_stt_failure_stays_pending_with_error(env) -> None:
    repo, paths = env
    _add_video_entry(repo, paths, "e1", "2026-12-13T20:00:00")
    stt = FakeStt(fail_for={"e1"})

    result = pipeline.process_entry("e1", stt=stt, repo=repo)

    entry = repo.entries["e1"]
    assert result["status"] == "pending"
    assert "whisper boom" in result["error"]
    assert entry["transcript_status"] == "pending"
    assert "whisper boom" in entry["transcript_error"]
    assert entry["transcript_version"] == 0
    assert "transcript_text" not in entry


def test_process_entry_audio_only_skips_thumbnail(env) -> None:
    repo, paths = env
    _add_video_entry(repo, paths, "e1", "2026-12-13T20:00:00", modality="audio_only")
    stt = FakeStt()

    result = pipeline.process_entry("e1", stt=stt, repo=repo)

    assert result["status"] == "done"
    assert repo.media_calls == [("e1", str(paths.audio_path("e1")), None)]


def test_run_pending_drains_oldest_first_with_limit(env) -> None:
    repo, paths = env
    _add_video_entry(repo, paths, "newer", "2026-12-13T21:00:00")
    _add_video_entry(repo, paths, "older", "2026-12-13T20:00:00")
    _add_video_entry(repo, paths, "middle", "2026-12-13T20:30:00")
    repo.entries["middle"]["transcript_status"] = "done"  # not pending
    stt = FakeStt()

    count = pipeline.run_pending(repo, stt, limit=1)

    assert count == 1
    assert repo.entries["older"]["transcript_status"] == "done"
    assert repo.entries["newer"]["transcript_status"] == "pending"
    assert repo.entries["middle"]["transcript_status"] == "done"


def test_run_pending_continues_after_failure(env) -> None:
    repo, paths = env
    _add_video_entry(repo, paths, "bad", "2026-12-13T20:00:00")
    _add_video_entry(repo, paths, "good", "2026-12-13T21:00:00")
    stt = FakeStt(fail_for={"bad"})

    count = pipeline.run_pending(repo, stt, limit=5)

    assert count == 1
    assert repo.entries["bad"]["transcript_status"] == "pending"
    assert "whisper boom" in repo.entries["bad"]["transcript_error"]
    assert repo.entries["good"]["transcript_status"] == "done"


def test_run_pending_zero_pending_returns_zero(env) -> None:
    repo, paths = env
    _add_video_entry(repo, paths, "done1", "2026-12-13T20:00:00")
    repo.entries["done1"]["transcript_status"] = "done"
    stt = FakeStt()

    assert pipeline.run_pending(repo, stt, limit=5) == 0
    assert stt.calls == 0


def test_process_entry_get_entry_failure_records_error() -> None:
    """Reviewer minor: the get_entry-failure early return records the error."""

    class RaisingRepo:
        def __init__(self) -> None:
            self.recorded: list[tuple[str, str]] = []

        def get_entry(self, entry_id: str):
            raise RuntimeError("db exploded")

        def record_transcript_error(self, entry_id: str, error: Any) -> None:
            self.recorded.append((entry_id, str(error)))

    repo = RaisingRepo()
    result = pipeline.process_entry("e1", stt=FakeStt(), repo=repo)

    assert result["status"] == "pending"
    assert "db exploded" in result["error"]
    assert repo.recorded == [("e1", "db exploded")]


async def test_journal_pipeline_step_runs_pending_with_injected_stt(env) -> None:
    repo, paths = env
    _add_video_entry(repo, paths, "e1", "2026-12-13T20:00:00")
    step = JournalPipelineStep(limit=5, stt=FakeStt(), repo=repo)

    result = await step.execute(context={}, outputs={})

    assert result == {"type": "journal_pipeline", "processed": 1, "limit": 5}
    assert repo.entries["e1"]["transcript_status"] == "done"


def test_journal_pipeline_step_registered_and_parseable() -> None:
    assert STEP_REGISTRY["journal_pipeline"] is JournalPipelineStep
    step = parse_step({"type": "journal_pipeline", "limit": 2})
    assert isinstance(step, JournalPipelineStep)
    assert step.limit == 2
    assert JournalPipelineStep.type == "journal_pipeline"


def test_ffmpeg_path_returns_string() -> None:
    assert isinstance(media.ffmpeg_path(), str)
    assert media.ffmpeg_path().endswith("ffmpeg")


def test_extract_audio_missing_input_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        media.extract_audio(tmp_path / "nope.webm", tmp_path / "out.opus")


ffmpeg_available = bool(shutil.which("ffmpeg")) or (
    Path.home() / "potaeto" / "bin" / "ffmpeg"
).exists()
requires_ffmpeg = pytest.mark.skipif(
    not ffmpeg_available, reason="ffmpeg not available on this host"
)


async def test_pipeline_step_real_repo_real_paths_transcribes_and_summarizes(
    db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Final fix wave blocker 1: real JournalRepo + real JournalPaths (tmp).

    The step must construct paths itself (via the shared resolver from
    settings) and pass paths= to the pipeline; a real repo has no
    ``.paths`` seam, so the pre-fix step raised in _resolve_paths.
    """
    import json as _json

    from app.config import Settings
    from app.modules.journal.repo import JournalRepo
    from app.db.repositories.users import UserRepo
    from app.modules.journal.storage import JournalPaths, resolve_journal_paths
    from app.providers.base import TextResponse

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

    # Shared resolver contract: journal_dir override, db-parent, :memory: scratch.
    from types import SimpleNamespace

    assert resolve_journal_paths(SimpleNamespace(journal_dir=str(tmp_path / "custom"))).root == (
        tmp_path / "custom"
    ).resolve()
    assert resolve_journal_paths(
        SimpleNamespace(db_path=str(tmp_path / "x" / "app.db"), journal_dir_name="journal")
    ).root == (tmp_path / "x" / "journal").resolve()
    injected = JournalPaths(tmp_path / "injected")
    assert resolve_journal_paths(SimpleNamespace(db_path=":memory:"), injected) is injected
    scratch = resolve_journal_paths(Settings(db_path=":memory:"))
    assert scratch.root.name == "journal"
    assert scratch.root.parent.name.startswith("potaeto-journal-")

    UserRepo(db).create("Alex", user_id="u1")
    repo = JournalRepo(db)
    settings = Settings(db_path=str(tmp_path / "test.db"))
    paths = resolve_journal_paths(settings)
    paths.ensure()
    entry = repo.create_entry(
        "u1",
        {
            "device_id": "dev-1",
            "session_id": "sess-real-1",
            "captured_at": "2026-12-13T20:00:00+00:00",
            "modality": "video",
        },
    )
    seg = paths.segment_path(entry["id"], "2026-12-13T20:00:00+00:00", 0, "webm")
    seg.parent.mkdir(parents=True, exist_ok=True)
    seg.write_bytes(b"segment-bytes")
    repo.record_segment(
        "u1",
        entry["id"],
        0,
        "dev-1:sess-real-1:0",
        "sha-real-1",
        100,
        "webm",
        path=str(seg),
    )
    repo.complete_entry("u1", entry["id"], 60.0, 1)

    class RealProvider:
        name = "fake-real"
        default_model = "test-model"

        async def generate_text(self, request):
            payload = {
                "facts": ["Fixed the umbrella by the river"],
                "people": ["Alex"],
                "open_loops": [],
                "verbatim_quote": "umbrella by the river",
                "mood_language": "calm",
                "crisis_flag": False,
            }
            return TextResponse(content=_json.dumps(payload))

    class RealStt:
        model_id = "fake-whisper-real"

        def transcribe_with_timestamps(self, audio_path: str):
            return [
                {"start": 0.0, "end": 0.5, "text": "hello"},
                {"start": 0.5, "end": 1.0, "text": "platypus"},
            ]

    step = JournalPipelineStep(limit=5, stt=RealStt(), repo=repo)
    result = await step.execute(
        context={"memory_scope": "global", "journal_settings": settings},
        outputs={},
        db_conn=db,
        provider=RealProvider(),
    )

    assert result == {"type": "journal_pipeline", "processed": 1, "limit": 5}
    stored = repo.get_entry(entry["id"])
    assert stored["transcript_status"] == "done"
    assert stored["transcript_text"] == "hello platypus"
    assert stored["summary_status"] == "done"
    assert [e["id"] for e in repo.search("u1", "platypus")] == [entry["id"]]
    rows = db.execute(
        "SELECT id FROM memories WHERE source_ref = ?", (f"journal:{entry['id']}",)
    ).fetchall()
    assert len(rows) == 1
    assert Path(stored["audio_path"]).exists()


async def test_pipeline_step_via_db_conn_only_resolves_paths_from_db_location(
    db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prod-shaped drain: no injected repo/paths/settings, only db_conn.

    The step builds JournalRepo(db_conn) itself; paths must resolve next
    to that database file (tmp_path/journal), not the ambient default
    settings database location.
    """
    import json as _json

    from app.modules.journal.repo import JournalRepo
    from app.db.repositories.users import UserRepo
    from app.modules.journal.storage import JournalPaths
    from app.providers.base import TextResponse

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

    UserRepo(db).create("Alex", user_id="u1")
    repo = JournalRepo(db)
    paths = JournalPaths(tmp_path / "journal")
    paths.ensure()
    entry = repo.create_entry(
        "u1",
        {
            "device_id": "dev-1",
            "session_id": "sess-dbconn-1",
            "captured_at": "2026-12-13T20:00:00+00:00",
            "modality": "video",
        },
    )
    seg = paths.segment_path(entry["id"], "2026-12-13T20:00:00+00:00", 0, "webm")
    seg.parent.mkdir(parents=True, exist_ok=True)
    seg.write_bytes(b"segment-bytes")
    repo.record_segment(
        "u1", entry["id"], 0, "dev-1:sess-dbconn-1:0", "sha-dbconn-1",
        100, "webm", path=str(seg),
    )
    repo.complete_entry("u1", entry["id"], 60.0, 1)

    class DbConnProvider:
        name = "fake-dbconn"
        default_model = "test-model"

        async def generate_text(self, request):
            payload = {
                "facts": ["Fixed the umbrella by the river"],
                "people": ["Alex"],
                "open_loops": [],
                "verbatim_quote": "umbrella by the river",
                "mood_language": "calm",
                "crisis_flag": False,
            }
            return TextResponse(content=_json.dumps(payload))

    class DbConnStt:
        model_id = "fake-whisper-dbconn"

        def transcribe_with_timestamps(self, audio_path: str):
            return [{"start": 0.0, "end": 0.5, "text": "platypus"}]

    step = JournalPipelineStep(limit=5, stt=DbConnStt())
    result = await step.execute(
        context={"memory_scope": "global"}, outputs={}, db_conn=db,
        provider=DbConnProvider(),
    )

    assert result["processed"] == 1
    stored = repo.get_entry(entry["id"])
    assert stored["transcript_status"] == "done"
    assert stored["audio_path"].startswith(str(tmp_path / "journal"))
    assert Path(stored["audio_path"]).exists()


@requires_ffmpeg
def test_extract_audio_and_thumbnail_with_real_ffmpeg(tmp_path: Path) -> None:
    import subprocess
    import wave as wavemod

    wav_path = tmp_path / "seg-001.wav"
    with wavemod.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 16000)

    out_audio = media.extract_audio(wav_path, tmp_path / "entry.opus")
    assert out_audio.exists() and out_audio.stat().st_size > 0

    video = tmp_path / "seg-001.webm"
    subprocess.run(
        [media.ffmpeg_path(), "-y", "-f", "lavfi", "-i",
         "testsrc=duration=1:size=320x240:rate=5", str(video)],
        capture_output=True, check=True,
    )
    out_thumb = media.make_thumbnail(video, tmp_path / "thumb.jpg")
    assert out_thumb.exists() and out_thumb.stat().st_size > 0
    assert out_thumb.read_bytes()[:2] == b"\xff\xd8"  # JPEG magic
