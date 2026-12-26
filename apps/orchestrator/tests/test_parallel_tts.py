"""Unit and integration tests for Parallel Divide-and-Conquer TTS Manager."""

from __future__ import annotations

import asyncio
import io
import time
import wave
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.modules.voice.kokoro_tts import KokoroTts
from app.modules.voice.parallel_tts import (
    ClausePrioritySentenceSplitter,
    ParallelStreamingTtsManager,
    compute_engine_cache_key,
    merge_short_units,
)
from app.modules.voice.tts import sanitize_speech_text


def test_clause_0_first_sentence_priority() -> None:
    """Clause 0 splits aggressively after 5-8 words on comma/dash for sub-300ms TTFA."""
    splitter = ClausePrioritySentenceSplitter(clause_0_min_words=5)

    # 1. First clause has >= 5 words followed by a comma
    chunks1 = splitter.push("Sure, I can help you with that right now, ")

    # Clause 0: "Sure, I can help you with that right now," (9 words -> emitted early!)
    assert len(chunks1) == 1
    assert chunks1[0] == "Sure, I can help you with that right now,"
    assert splitter.clause_0_emitted is True

    # 2. Second chunk arrives with the remainder
    chunks2 = splitter.push("and then we will examine the details.")
    assert len(chunks2) == 1
    assert chunks2[0] == "and then we will examine the details."
    assert splitter.flush() == []


def test_clause_0_does_not_split_too_early() -> None:
    """Clause 0 does not split if word count before punctuation is < min_words (e.g. < 5)."""
    splitter = ClausePrioritySentenceSplitter(clause_0_min_words=5)

    # Only 2 words before comma: "Oh yes,"
    out1 = splitter.push("Oh yes, ")
    assert out1 == []  # Not enough words yet for Clause 0

    # More words added: "we can definitely do that now. Next sentence."
    out2 = splitter.push("we can definitely do that now. Next sentence.")
    assert len(out2) >= 1
    # Full sentence up to '.'
    assert "Oh yes, we can definitely do that now." in out2[0]


def test_clause_subsequent_sentences_use_standard_boundaries() -> None:
    """After Clause 0 is emitted, subsequent sentences wait for standard boundaries (.?!)."""
    splitter = ClausePrioritySentenceSplitter(clause_0_min_words=5)

    full_text = (
        "Yes, I understand what you want to achieve, "  # Clause 0 (8 words)
        "and here is how we can do it, step by step. "   # Sentence 1: has comma, but waits for '.'!
        "Finally, this is the conclusion."              # Sentence 2
    )

    sentences = splitter.push(full_text) + splitter.flush()
    assert len(sentences) == 3
    assert sentences[0] == "Yes, I understand what you want to achieve,"
    assert sentences[1] == "and here is how we can do it, step by step."
    assert sentences[2] == "Finally, this is the conclusion."


def test_clause_splitter_abbreviations_and_decimals() -> None:
    splitter = ClausePrioritySentenceSplitter(clause_0_min_words=5)
    text = "Dr. Smith noted that 3.14 is approximate, but good enough for science."
    sentences = splitter.push(text) + splitter.flush()

    assert len(sentences) >= 1
    assert "Dr. Smith" in sentences[0]
    assert "3.14" in sentences[0]


def test_long_sentence_is_capped() -> None:
    """A single unpunctuated sentence never becomes one huge synthesis unit."""
    splitter = ClausePrioritySentenceSplitter()
    text = "This is a deliberately long sentence " * 12 + "."
    units = splitter.push(text) + splitter.flush()
    assert units
    assert max(len(u.split()) for u in units) <= 18


def test_cap_emits_incrementally_before_punctuation() -> None:
    """Long token streams emit capped units without waiting for a period."""
    splitter = ClausePrioritySentenceSplitter()
    units = splitter.push("word " * 25)
    assert units
    assert max(len(u.split()) for u in units) <= 18


def test_cap_prefers_a_comma_boundary() -> None:
    """The cap cuts at the last comma inside the window, preserving punctuation."""
    splitter = ClausePrioritySentenceSplitter()
    text = (
        "alpha bravo charlie delta echo foxtrot golf hotel india juliet, "
        "kilo lima mike november oscar papa quebec romeo sierra tango "
        "uniform victor whiskey xray yankee zulu."
    )
    units = splitter.push(text) + splitter.flush()
    assert max(len(u.split()) for u in units) <= 18
    # First unit ends at the comma inside the first 18-word window.
    assert units[0].endswith(",")
    assert "juliet," in units[0]


def test_short_fragment_merges_into_previous_unit() -> None:
    """A sub-3-word fragment joins the previous unit when the cap allows."""
    merged = merge_short_units(["one two three four", "ok"])
    assert merged == ["one two three four ok"]


def test_short_fragment_does_not_merge_past_the_cap() -> None:
    eighteen = " ".join(["word"] * 18)
    merged = merge_short_units([eighteen, "ok"])
    assert merged == [eighteen, "ok"]


def test_short_complete_sentences_stay_separate() -> None:
    """Two genuine short sentences keep their own prosody units."""
    splitter = ClausePrioritySentenceSplitter()
    units = splitter.push("First sentence. Second sentence.") + splitter.flush()
    assert units == ["First sentence.", "Second sentence."]


@pytest.mark.asyncio
async def test_parallel_concurrent_synthesis_and_ordered_delivery(tmp_path: Path) -> None:
    """Test that synthesis occurs concurrently across worker threads and yields in strict order."""
    engine = MagicMock()
    call_order: list[str] = []
    finish_times: dict[str, float] = {}
    start_time = time.monotonic()

    def mock_synthesize(text: str, voice: str | None = None, **kwargs) -> bytes:
        call_order.append(text)
        # S0 takes 60ms, S1 takes 20ms, S2 takes 20ms
        # In parallel, S1 finishes before S0, but yield order must STILL be S0 -> S1 -> S2!
        if "first" in text.lower():
            time.sleep(0.06)
        else:
            time.sleep(0.02)
        finish_times[text] = time.monotonic() - start_time
        return f"pcm_for_{text}".encode()

    engine.synthesize_pcm = mock_synthesize
    engine.sample_rate = 24000

    manager = ParallelStreamingTtsManager(engine=engine, max_workers=3)

    text = "This is the first clause of speech, which takes time. Second sentence here. Third sentence follows."
    received_sentences: list[str] = []

    async for s_text, chunk in manager.stream_text_chunks(text, chunk_size=1024):
        if not received_sentences or received_sentences[-1] != s_text:
            received_sentences.append(s_text)

    # 1. Concurrency check: Total execution time should be much less than serial sum (0.06 + 0.02 + 0.02 = 0.10s)
    total_elapsed = time.monotonic() - start_time
    assert total_elapsed < 0.12  # Parallel execution completed within parallel window

    # 2. Strict order check: Output MUST be in sequential order: S0, S1, S2, S3
    assert len(received_sentences) == 4
    assert "first clause" in received_sentences[0].lower()
    assert "which takes time" in received_sentences[1].lower()
    assert "second sentence" in received_sentences[2].lower()
    assert "third sentence" in received_sentences[3].lower()

    manager.shutdown(wait=True)


@pytest.mark.asyncio
async def test_parallel_streaming_interruption_barge_in(tmp_path: Path) -> None:
    """Test that setting interrupted_event immediately halts chunk delivery."""
    engine = KokoroTts(cache_dir=str(tmp_path), model_path="dummy.onnx")
    manager = ParallelStreamingTtsManager(engine=engine, max_workers=3)

    interrupted_event = asyncio.Event()
    text = "First long sentence that goes on. Second sentence here. Third sentence follows."

    yielded_chunks = 0
    async for s_text, chunk in manager.stream_text_chunks(text, interrupted_event=interrupted_event):
        yielded_chunks += 1
        # Interrupt immediately after first chunk
        interrupted_event.set()

    # Should have stopped immediately without yielding all chunks
    assert yielded_chunks == 1
    manager.shutdown(wait=True)


@pytest.mark.asyncio
async def test_parallel_stream_tokens(tmp_path: Path) -> None:
    """Test token streaming generator with simulated LLM stream."""
    engine = KokoroTts(cache_dir=str(tmp_path), model_path="dummy.onnx")
    manager = ParallelStreamingTtsManager(engine=engine, max_workers=3)

    async def token_generator():
        tokens = [
            "Sure, ", "I ", "can ", "help ", "you ", "with ", "that, ",
            "and ", "we ", "can ", "proceed ", "right ", "away.",
        ]
        for t in tokens:
            yield t
            await asyncio.sleep(0.005)

    sentences_received: list[str] = []
    chunks_count = 0
    async for s_text, chunk in manager.stream_tokens(token_generator()):
        chunks_count += 1
        if not sentences_received or sentences_received[-1] != s_text:
            sentences_received.append(s_text)

    assert chunks_count > 0
    assert len(sentences_received) >= 2
    assert "Sure, I can help you with that," in sentences_received[0]
    manager.shutdown(wait=True)


@pytest.mark.asyncio
async def test_first_chunk_yields_before_later_sentences() -> None:
    """The first sentence is synthesized before later ones are submitted."""
    engine = MagicMock()
    finish_times: dict[str, float] = {}

    def mock_synthesize(text: str, voice: str | None = None, **kwargs) -> bytes:
        time.sleep(0.06 if "First" in text else 0.02)
        finish_times[text] = time.monotonic()
        return b"\x00\x00" * 64

    engine.synthesize_pcm = mock_synthesize
    engine.sample_rate = 24000
    manager = ParallelStreamingTtsManager(engine=engine, max_workers=3)

    first_chunk_at: float | None = None
    sentences: list[str] = []
    async for sentence, _chunk in manager.stream_text_chunks(
        "First sentence here. Second sentence follows."
    ):
        if first_chunk_at is None:
            first_chunk_at = time.monotonic()
        if not sentences or sentences[-1] != sentence:
            sentences.append(sentence)

    assert first_chunk_at is not None
    second_text = next(text for text in finish_times if "Second" in text)
    # The slow first sentence still finishes before the second sentence starts/finishes.
    assert first_chunk_at < finish_times[second_text]
    assert "First" in sentences[0]
    manager.shutdown(wait=True)


@pytest.mark.asyncio
async def test_closing_the_stream_cancels_pending_sentences() -> None:
    """Closing the async generator cancels work that has not finished."""
    engine = MagicMock()

    def mock_synthesize(text: str, voice: str | None = None, **kwargs) -> bytes:
        time.sleep(0.01 if "Alpha" in text else 0.4)
        return b"\x00\x00" * 64

    engine.synthesize_pcm = mock_synthesize
    engine.sample_rate = 24000
    manager = ParallelStreamingTtsManager(engine=engine, max_workers=3)

    stream = manager.stream_text_chunks("Alpha one. Beta two. Gamma three.")
    first_sentence, first_chunk = await stream.__anext__()
    assert "Alpha" in first_sentence
    assert first_chunk

    await stream.aclose()

    assert manager.last_cancelled_futures > 0
    manager.shutdown(wait=False)


@pytest.mark.asyncio
async def test_disconnect_callback_stops_stream_and_cancels_pending() -> None:
    """A disconnected request stops before later sentences and cancels them."""
    engine = MagicMock()

    def mock_synthesize(text: str, voice: str | None = None, **kwargs) -> bytes:
        time.sleep(0.2)
        return b"\x00\x00" * 64

    engine.synthesize_pcm = mock_synthesize
    engine.sample_rate = 24000
    manager = ParallelStreamingTtsManager(engine=engine, max_workers=3)

    calls = {"count": 0}

    async def is_disconnected() -> bool:
        calls["count"] += 1
        return calls["count"] > 2

    received: list[str] = []
    async for sentence, _chunk in manager.stream_text_chunks(
        "Alpha one. Beta two. Gamma three.", is_disconnected=is_disconnected
    ):
        if not received or received[-1] != sentence:
            received.append(sentence)

    assert len(received) == 1
    assert "Alpha" in received[0]
    assert manager.last_cancelled_futures > 0
    manager.shutdown(wait=False)


def test_synthesize_parallel_multi_sentence(tmp_path: Path) -> None:
    """Test synthesize_parallel divides sentences, synthesizes in parallel, and writes combined WAV."""
    engine = KokoroTts(cache_dir=str(tmp_path), model_path="dummy.onnx")
    manager = ParallelStreamingTtsManager(engine=engine, max_workers=3)

    text = (
        "Welcome to Potaeto system. Here is the second sentence about speech parallelization. "
        "And here is the final concluding sentence."
    )
    wav_path = manager.synthesize_parallel(text)
    assert Path(wav_path).exists()
    assert Path(wav_path).stat().st_size > 0

    # Repeat call should hit cache immediately
    cached_wav = manager.synthesize_parallel(text)
    assert cached_wav == wav_path

    manager.shutdown(wait=True)


def test_api_synthesize_with_parallel_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """POST /v1/voice/synthesize with parallel=True synthesizes multi-sentence audio successfully."""
    from fastapi.testclient import TestClient

    import app.modules.voice.api as voice_module
    from app.modules.voice.server import app as voice_app

    monkeypatch.setenv("POTAETO_AUDIO_CACHE_DIR", str(tmp_path))
    voice_module._parallel_managers.clear()

    client = TestClient(voice_app)
    text = "First clause for testing. Second sentence follows. Third sentence completes the test."

    response = client.post(
        "/v1/voice/synthesize",
        json={"text": text, "voice": "kokoro:af_bella", "parallel": True},
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["x-audio-rate"] == "24000"
    assert response.content[:4] == b"RIFF"
    with wave.open(io.BytesIO(response.content), "rb") as wf:
        assert wf.getframerate() == 24000


class _PiperLikeEngine:
    """Piper-shaped engine: ``synthesize(text, voice)`` with no ``speed`` param."""

    sample_rate = 16000

    def __init__(self, cache_dir: Path, frames: int = 1600) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.frames = frames
        self.calls: list[tuple[str, str]] = []

    def synthesize(self, text: str, voice: str = "en_US-lessac-medium") -> str:
        self.calls.append((text, voice))
        path = self.cache_dir / f"piper-{abs(hash((text, voice)))}.wav"
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(self.sample_rate)
            wf.writeframes(b"\x01\x00" * self.frames)
        return str(path)


class _ExplodingEngine:
    """Engine whose every synthesis path raises."""

    sample_rate = 24000

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def synthesize_pcm(self, text: str, **kwargs: object) -> bytes:
        raise RuntimeError("engine unavailable")

    def synthesize_sentence_pcm(self, text: str, voice: str | None = None) -> bytes:
        raise RuntimeError("engine unavailable")

    def synthesize(self, text: str, voice: str | None = None) -> str:
        raise RuntimeError("engine unavailable")


def test_piper_like_engine_does_not_receive_unsupported_speed(tmp_path: Path) -> None:
    """Parallel synthesis filters kwargs so ``speed`` never reaches ``PiperTts.synthesize``."""
    engine = _PiperLikeEngine(tmp_path)
    manager = ParallelStreamingTtsManager(engine=engine)

    pcm = manager.synthesize_parallel_pcm(
        "First sentence for piper. Second sentence for piper.", speed=1.25
    )

    assert pcm
    assert len(engine.calls) == 2
    # Two 1600-frame sentences plus the inter-sentence pause; no 200ms silence.
    assert len(pcm) >= engine.frames * 2 * 2
    manager.shutdown(wait=True)


def test_piper_like_parallel_result_is_cached_as_real_audio(tmp_path: Path) -> None:
    """A successful Piper-shaped result is cached and reused instead of silent poison."""
    engine = _PiperLikeEngine(tmp_path)
    manager = ParallelStreamingTtsManager(engine=engine)
    text = "Cache me once. Cache me twice."

    first = manager.synthesize_parallel_pcm(text, speed=1.0)
    # The engine writes one WAV per sentence and the manager writes the
    # combined cache into the same directory. Pick the largest file (the
    # combined cache); the old ``[0]`` depended on filesystem order.
    cached_paths = list(tmp_path.glob("*.wav"))
    assert cached_paths
    combined = max(cached_paths, key=lambda path: path.stat().st_size)
    with wave.open(str(combined), "rb") as wf:
        cached_frames = wf.readframes(wf.getnframes())
    assert cached_frames == first

    calls_before = len(engine.calls)
    second = manager.synthesize_parallel_pcm(text, speed=1.0)
    assert second == first
    assert len(engine.calls) == calls_before

    wav_path = manager.synthesize_parallel(text, speed=1.0)
    assert Path(wav_path).exists()
    manager.shutdown(wait=True)


def test_failed_synthesis_is_not_cached(tmp_path: Path) -> None:
    """A total engine failure returns no audio and never writes a cache entry."""
    engine = _ExplodingEngine(tmp_path)
    manager = ParallelStreamingTtsManager(engine=engine)

    assert manager.synthesize_parallel_pcm("Nothing works here.") == b""
    assert manager.synthesize_parallel("Nothing works here.") == ""
    assert list(tmp_path.glob("*.wav")) == []
    manager.shutdown(wait=True)


def test_stream_text_chunks_passes_speed_to_piper_like_engine(tmp_path: Path) -> None:
    """Streaming keeps working for engines without ``synthesize_pcm``."""
    engine = _PiperLikeEngine(tmp_path)
    manager = ParallelStreamingTtsManager(engine=engine)

    received: list[bytes] = []

    async def run() -> None:
        async for _sentence, chunk in manager.stream_text_chunks(
            "Stream one sentence. Stream another sentence.", speed=1.1
        ):
            received.append(chunk)

    asyncio.run(run())
    assert received
    assert len(engine.calls) == 2
    manager.shutdown(wait=True)


def _reset_voice_singletons(voice_module: object) -> None:
    voice_module._tts = None  # type: ignore[attr-defined]
    voice_module._kokoro_tts = None  # type: ignore[attr-defined]
    voice_module._supertonic_tts = None  # type: ignore[attr-defined]
    voice_module._parallel_managers.clear()  # type: ignore[attr-defined]


def test_api_synthesize_piper_parallel_advertises_the_real_wav_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parallel Piper audio is 22.05kHz and its WAV header must say so."""
    from fastapi.testclient import TestClient

    import app.modules.voice.api as voice_module
    from app.modules.voice.server import app as voice_app

    monkeypatch.setenv("POTAETO_AUDIO_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("POTAETO_PIPER_MODEL", "dummy.onnx")
    _reset_voice_singletons(voice_module)
    try:
        client = TestClient(voice_app)
        response = client.post(
            "/v1/voice/synthesize",
            json={
                "text": "First Piper clause here. Second Piper clause here.",
                "engine": "piper",
                "parallel": True,
            },
        )
        assert response.status_code == 200
        assert response.headers["x-audio-rate"] == "22050"
        with wave.open(io.BytesIO(response.content), "rb") as wf:
            assert wf.getframerate() == 22050
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
    finally:
        _reset_voice_singletons(voice_module)


def test_api_synthesize_piper_non_parallel_advertises_the_real_wav_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The direct Piper path reports the rate of the WAV it actually returns."""
    from fastapi.testclient import TestClient

    import app.modules.voice.api as voice_module
    from app.modules.voice.server import app as voice_app

    monkeypatch.setenv("POTAETO_AUDIO_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("POTAETO_PIPER_MODEL", "dummy.onnx")
    _reset_voice_singletons(voice_module)
    try:
        client = TestClient(voice_app)
        response = client.post(
            "/v1/voice/synthesize",
            json={"text": "Direct Piper sentence.", "engine": "piper", "parallel": False},
        )
        assert response.status_code == 200
        assert response.headers["x-audio-rate"] == "22050"
        with wave.open(io.BytesIO(response.content), "rb") as wf:
            assert wf.getframerate() == 22050
    finally:
        _reset_voice_singletons(voice_module)


def test_api_synthesize_supertonic_parallel_uses_24khz(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SuperTonic keeps its 24kHz rate on the parallel path."""
    from fastapi.testclient import TestClient

    import app.modules.voice.api as voice_module
    from app.modules.voice.server import app as voice_app

    monkeypatch.setenv("POTAETO_AUDIO_CACHE_DIR", str(tmp_path))
    _reset_voice_singletons(voice_module)
    try:
        client = TestClient(voice_app)
        response = client.post(
            "/v1/voice/synthesize",
            json={
                "text": "First SuperTonic clause. Second SuperTonic clause.",
                "engine": "supertonic",
                "parallel": True,
            },
        )
        assert response.status_code == 200
        assert response.headers["x-audio-rate"] == "24000"
        with wave.open(io.BytesIO(response.content), "rb") as wf:
            assert wf.getframerate() == 24000
    finally:
        _reset_voice_singletons(voice_module)


def test_unversioned_parallel_cache_with_a_bad_header_is_ignored(tmp_path: Path) -> None:
    """Combined WAVs written by the old 16kHz-header build must not be reused."""
    engine = _PiperLikeEngine(tmp_path)
    manager = ParallelStreamingTtsManager(engine=engine)
    text = "Stale cache sentence."
    stale_key = compute_engine_cache_key(engine, text, None, 1.0)
    stale_path = tmp_path / f"{stale_key}.wav"
    with wave.open(str(stale_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x01\x00" * 100)

    pcm = manager.synthesize_parallel_pcm(text, speed=1.0)

    assert len(pcm) > 100 * 2
    with wave.open(str(manager.cache_path_for(text, speed=1.0)), "rb") as wf:
        assert wf.getframerate() == engine.sample_rate
    manager.shutdown(wait=True)
# ---------------------------------------------------------------------------
# Speech sanitizer: emojis and visual-only symbols never reach the engine
# ---------------------------------------------------------------------------


def test_sanitize_speech_text_strips_emojis_between_words() -> None:
    assert sanitize_speech_text("Hello 👋 there") == "Hello there"
    assert sanitize_speech_text("Family 👨‍👩‍👧‍👦 time") == "Family time"


def test_sanitize_speech_text_strips_emoji_before_punctuation() -> None:
    assert sanitize_speech_text("Great job ✅🎉!") == "Great job!"
    assert sanitize_speech_text("Done 👍. Next ❤️?") == "Done. Next?"


def test_sanitize_speech_text_strips_visual_only_symbols() -> None:
    assert sanitize_speech_text("Next → step") == "Next step"
    assert sanitize_speech_text("Box ┌───┐ here") == "Box here"


def test_sanitize_speech_text_preserves_normal_punctuation() -> None:
    spoken = "Wait... really? Yes! (2 of 3) — 50% done; fine, thanks."
    assert sanitize_speech_text(spoken) == spoken


def test_sanitize_speech_text_emoji_only_synthesizes_nothing() -> None:
    assert sanitize_speech_text("👋🎉") == ""


def test_sanitize_speech_text_unaffected_by_new_rules() -> None:
    # Existing markdown/action-tag behaviour is unchanged.
    assert sanitize_speech_text("Hello *waves* there") == "Hello there"
    assert sanitize_speech_text("### Status: `ok`") == "Status: ok"
    assert sanitize_speech_text("*yawns*") == "*yawns*"
