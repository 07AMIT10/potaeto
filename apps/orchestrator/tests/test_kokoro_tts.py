"""Unit and integration tests for Kokoro-82M TTS engine."""

from __future__ import annotations

import io
import sys
import threading
import time
import types
import wave
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.modules.voice.kokoro_tts import (
    KokoroTts,
    accepts_opus,
    build_session_options,
    format_voice_key,
    parse_voice_blend,
)


def test_parse_voice_blend_single_preset() -> None:
    blend = parse_voice_blend("af_bella")
    assert blend == {"af_bella": 1.0}

    blend_heart = parse_voice_blend("af_heart")
    assert blend_heart == {"af_heart": 1.0}


def test_parse_voice_blend_signature_po() -> None:
    blend_po = parse_voice_blend("po")
    assert blend_po == {"af_bella": 0.65, "af_heart": 0.35}

    blend_sig = parse_voice_blend("po_signature")
    assert blend_sig == {"af_bella": 0.65, "af_heart": 0.35}


def test_parse_voice_blend_formula_string() -> None:
    formula1 = "0.65 * af_bella + 0.35 * af_heart"
    blend1 = parse_voice_blend(formula1)
    assert blend1 == {"af_bella": 0.65, "af_heart": 0.35}

    formula2 = "af_bella * 0.7 + af_heart * 0.3"
    blend2 = parse_voice_blend(formula2)
    assert blend2 == {"af_bella": 0.7, "af_heart": 0.3}

    formula3 = "am_adam:0.5 + bf_emma:0.5"
    blend3 = parse_voice_blend(formula3)
    assert blend3 == {"am_adam": 0.5, "bf_emma": 0.5}


def test_parse_voice_blend_dict() -> None:
    raw_dict = {"af_bella": 65.0, "af_heart": 35.0}
    blend = parse_voice_blend(raw_dict)
    assert blend == {"af_bella": 0.65, "af_heart": 0.35}


def test_format_voice_key_deterministic() -> None:
    blend1 = {"af_heart": 0.35, "af_bella": 0.65}
    blend2 = {"af_bella": 0.65, "af_heart": 0.35}
    key1 = format_voice_key(blend1)
    key2 = format_voice_key(blend2)
    assert key1 == key2
    assert "0.65*af_bella" in key1
    assert "0.35*af_heart" in key1


def test_kokoro_tts_presets_list() -> None:
    presets = KokoroTts.get_presets()
    assert "af_bella" in presets
    assert "af_heart" in presets
    assert "am_adam" in presets
    assert "bf_emma" in presets
    assert "po_signature" in presets


def test_kokoro_tts_sha256_cache(tmp_path: Path) -> None:
    engine = KokoroTts(cache_dir=str(tmp_path), model_path="dummy.onnx")
    text = "Hello Potaeto voice test."
    voice = "0.65 * af_bella + 0.35 * af_heart"

    # Compute expected cache key
    cache_key = engine.compute_cache_key(text, voice, speed=1.0)
    expected_wav = tmp_path / f"{cache_key}.wav"
    assert not expected_wav.exists()

    # 1. First synthesis should create file
    wav_path = engine.synthesize(text, voice=voice, speed=1.0)
    assert Path(wav_path).exists()
    assert Path(wav_path) == expected_wav

    # Check WAV properties: 24kHz, 16-bit, Mono
    with wave.open(wav_path, "rb") as wf:
        assert wf.getframerate() == 24000
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        n_frames = wf.getnframes()
        assert n_frames > 0

    # Record modification time
    mtime1 = expected_wav.stat().st_mtime_ns

    # 2. Cache hit: second synthesis should return immediately without writing again
    wav_path2 = engine.synthesize(text, voice=voice, speed=1.0)
    assert wav_path2 == wav_path
    mtime2 = expected_wav.stat().st_mtime_ns
    assert mtime1 == mtime2


def test_kokoro_tts_synthesize_pcm(tmp_path: Path) -> None:
    engine = KokoroTts(cache_dir=str(tmp_path), model_path="dummy.onnx")
    pcm = engine.synthesize_pcm("Testing raw PCM output buffer.", voice="af_bella")

    assert isinstance(pcm, bytes)
    assert len(pcm) > 0
    # 16-bit mono -> 2 bytes per sample
    assert len(pcm) % 2 == 0
    # Samples should have non-zero variance
    samples = np.frombuffer(pcm, dtype=np.int16)
    assert np.max(np.abs(samples)) > 0


def test_kokoro_onnx_runtime_mock_branch(tmp_path: Path) -> None:
    """Test the ONNX execution path when Kokoro ONNX model is mocked."""
    engine = KokoroTts(cache_dir=str(tmp_path), model_path="dummy.onnx")

    mock_kokoro = MagicMock()
    # Mock voice style embedding
    mock_kokoro.get_voice_style.return_value = np.ones((1, 256), dtype=np.float32)
    # Mock create returning float32 samples at 24kHz
    mock_kokoro.create.return_value = (np.zeros(24000, dtype=np.float32), 24000)
    engine._kokoro = mock_kokoro

    pcm = engine.synthesize_pcm("Mock Kokoro synthesis", voice="0.65*af_bella + 0.35*af_heart")
    assert isinstance(pcm, bytes)
    assert len(pcm) == 24000 * 2  # 1 sec at 24kHz 16-bit mono
    assert mock_kokoro.create.called


def test_synthesize_reports_engine_and_cache(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The synthesize route reports engine identity, timing, and cache state."""
    monkeypatch.setenv("POTAETO_AUDIO_CACHE_DIR", str(tmp_path))
    import app.modules.voice.api as voice_module

    voice_module._kokoro_tts = None
    voice_module._tts_manager = None
    voice_module._parallel_managers.clear()

    payload = {"text": "Hello there", "voice": "af_bella"}
    try:
        first = client.post("/v1/voice/synthesize", json=payload)
        assert first.status_code == 200
        assert first.headers["X-TTS-Engine"] in {"kokoro", "piper", "supertonic", "fallback"}
        assert "Server-Timing" in first.headers
        assert "synth;dur=" in first.headers["Server-Timing"]
        assert first.headers["X-TTS-Words"] == "2"
        assert first.headers["X-TTS-Model-Loaded"] in {"0", "1"}
        assert first.headers["X-TTS-Cache"] in {"hit", "miss"}

        second = client.post("/v1/voice/synthesize", json=payload)
        assert second.status_code == 200
        assert second.headers["X-TTS-Cache"] == "hit"
    finally:
        voice_module._kokoro_tts = None
        voice_module._tts_manager = None
        voice_module._parallel_managers.clear()


def test_synthesize_returns_bytes_without_rereading_the_wav(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route returns the in-memory WAV and advertises cache metadata."""
    monkeypatch.setenv("POTAETO_AUDIO_CACHE_DIR", str(tmp_path))
    import app.modules.voice.api as voice_module

    voice_module._kokoro_tts = None
    voice_module._tts_manager = None
    voice_module._parallel_managers.clear()
    file_response_calls: list[str] = []
    monkeypatch.setattr(
        "app.modules.voice.api.FileResponse",
        lambda *args, **kwargs: file_response_calls.append("file"),
    )

    try:
        response = client.post(
            "/v1/voice/synthesize",
            json={"text": "Hello", "engine": "kokoro"},
        )
        assert response.status_code == 200
        assert file_response_calls == []
        assert response.content[:4] == b"RIFF"
        assert response.headers["cache-control"] == "private, max-age=86400"
        assert response.headers["etag"]
    finally:
        voice_module._kokoro_tts = None
        voice_module._tts_manager = None
        voice_module._parallel_managers.clear()


def test_prewarm_synthesizes_once_and_swallows_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.modules.voice.api as voice_module

    calls: list[str] = []

    class WarmEngine:
        def synthesize_pcm(self, text: str, **_: object) -> bytes:
            calls.append(text)
            return b"\x00\x00"

    monkeypatch.setattr(voice_module, "get_kokoro_tts", lambda: WarmEngine())
    voice_module.prewarm_tts()
    assert len(calls) == 1

    class BrokenEngine:
        def synthesize_pcm(self, text: str, **_: object) -> bytes:
            raise RuntimeError("engine unavailable")

    monkeypatch.setattr(voice_module, "get_kokoro_tts", lambda: BrokenEngine())
    voice_module.prewarm_tts()  # must not raise


def test_accepts_opus() -> None:
    assert accepts_opus("audio/ogg")
    assert accepts_opus("audio/opus, audio/wav;q=0.5")
    assert not accepts_opus("audio/wav")
    assert not accepts_opus(None)


def test_build_session_options_tunes_onnx_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeOptions:
        def __init__(self) -> None:
            self.intra_op_num_threads = 0
            self.inter_op_num_threads = 0
            self.entries: dict[str, str] = {}

        def add_session_config_entry(self, key: str, value: str) -> None:
            self.entries[key] = value

    monkeypatch.setitem(sys.modules, "onnxruntime", types.SimpleNamespace(SessionOptions=FakeOptions))
    options = build_session_options()

    assert options is not None
    assert 2 <= options.intra_op_num_threads <= 4
    assert options.inter_op_num_threads == 1
    assert options.entries["session.intra_op.allow_spinning"] == "0"
    assert options.entries["session.inter_op.allow_spinning"] == "0"


def test_synthesize_falls_back_to_wav_when_ffmpeg_is_absent(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An Opus-accepting client still gets WAV when ffmpeg is unavailable."""
    monkeypatch.setenv("POTAETO_AUDIO_CACHE_DIR", str(tmp_path))
    import app.modules.voice.api as voice_module

    voice_module._kokoro_tts = None
    voice_module._tts_manager = None
    voice_module._parallel_managers.clear()
    monkeypatch.setattr("app.modules.voice.kokoro_tts.shutil.which", lambda _name: None)

    try:
        response = client.post(
            "/v1/voice/synthesize",
            json={"text": "Hello opus fallback", "engine": "kokoro"},
            headers={"Accept": "audio/ogg, audio/*;q=0.9"},
        )
        assert response.status_code == 200
        assert response.headers["content-type"] == "audio/wav"
        assert response.headers["x-tts-wire"] == "wav"
        assert response.content[:4] == b"RIFF"
    finally:
        voice_module._kokoro_tts = None
        voice_module._tts_manager = None
        voice_module._parallel_managers.clear()


def test_voice_api_synthesize_kokoro(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test POST /v1/voice/synthesize with Kokoro engine and 24kHz rate header."""
    monkeypatch.setenv("POTAETO_AUDIO_CACHE_DIR", str(tmp_path))
    import app.modules.voice.api as voice_module
    voice_module._kokoro_tts = None

    response = client.post(
        "/v1/voice/synthesize",
        json={
            "text": "Hello Kokoro synthesis test",
            "engine": "kokoro",
            "voice": "0.65 * af_bella + 0.35 * af_heart",
        },
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["x-audio-rate"] == "24000"
    assert response.content[:4] == b"RIFF"

    with wave.open(io.BytesIO(response.content), "rb") as wf:
        assert wf.getframerate() == 24000
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2


def _fake_kokoro() -> MagicMock:
    fake = MagicMock()
    fake.create.return_value = (np.zeros(240, dtype=np.float32), 24000)
    fake.get_voice_style.return_value = np.ones((1, 256), dtype=np.float32)
    fake.voices = MagicMock()
    return fake


def test_kokoro_idle_unload_timer_releases_and_reloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Idle timeout unloads the session, clears styles, and reloads on demand."""
    import app.modules.voice.kokoro_tts as kokoro_module

    created: list[MagicMock] = []
    released: list[bool] = []

    def fake_create(self: KokoroTts) -> MagicMock:
        engine = _fake_kokoro()
        created.append(engine)
        return engine

    monkeypatch.setattr(KokoroTts, "_create_kokoro", fake_create)
    monkeypatch.setattr(kokoro_module, "_release_process_memory", lambda: released.append(True))

    engine = KokoroTts(
        cache_dir=str(tmp_path),
        model_path="dummy.onnx",
        voices_path="dummy.bin",
        idle_unload_seconds=0.05,
    )
    try:
        assert engine.model_loaded
        assert engine._voice_cache == {}

        first = engine.synthesize_pcm("Hello idle unload.", voice="af_bella", use_cache=False)
        assert len(first) > 0
        assert len(created) == 1
        assert set(engine._voice_cache) == {"af_bella"}

        deadline = time.monotonic() + 5.0
        while engine.model_loaded and time.monotonic() < deadline:
            time.sleep(0.01)

        assert not engine.model_loaded
        assert engine._voice_cache == {}
        assert created[0].voices.close.called
        assert released
        assert engine.engine_name == "kokoro"

        second = engine.synthesize_pcm("Reloaded after idle.", voice="af_bella", use_cache=False)
        assert len(second) > 0
        assert len(created) == 2
        assert engine.model_loaded
    finally:
        engine.unload()


def test_kokoro_idle_unload_disabled_by_default_and_env_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.modules.voice.kokoro_tts as kokoro_module

    monkeypatch.setattr(kokoro_module, "_release_process_memory", lambda: None)
    monkeypatch.setattr(KokoroTts, "_create_kokoro", lambda self: _fake_kokoro())

    monkeypatch.delenv("POTAETO_TTS_IDLE_UNLOAD_SECONDS", raising=False)
    engine = KokoroTts(
        cache_dir=str(tmp_path),
        model_path="dummy.onnx",
        voices_path="dummy.bin",
    )
    try:
        assert engine.idle_unload_seconds == 0.0
        engine.synthesize_pcm("Disabled idle unload.", voice="af_bella", use_cache=False)
        assert engine._idle_timer is None
        assert engine.model_loaded
        assert engine.unload() is True
        assert not engine.model_loaded
        assert engine.unload() is False
    finally:
        engine.unload()

    monkeypatch.setenv("POTAETO_TTS_IDLE_UNLOAD_SECONDS", "1800")
    configured = KokoroTts(
        cache_dir=str(tmp_path),
        model_path="dummy.onnx",
        voices_path="dummy.bin",
    )
    try:
        assert configured.idle_unload_seconds == 1800.0
    finally:
        configured.unload()

    monkeypatch.setenv("POTAETO_TTS_IDLE_UNLOAD_SECONDS", "not-a-number")
    invalid = KokoroTts(
        cache_dir=str(tmp_path),
        model_path="dummy.onnx",
        voices_path="dummy.bin",
    )
    try:
        assert invalid.idle_unload_seconds == 0.0
    finally:
        invalid.unload()


def test_kokoro_unload_deferred_while_synthesis_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.modules.voice.kokoro_tts as kokoro_module

    monkeypatch.setattr(kokoro_module, "_release_process_memory", lambda: None)
    started = threading.Event()
    release = threading.Event()
    fake = _fake_kokoro()

    def blocking_create(*args: object, **kwargs: object) -> tuple[np.ndarray, int]:
        started.set()
        assert release.wait(timeout=5.0)
        return np.zeros(240, dtype=np.float32), 24000

    fake.create.side_effect = blocking_create
    monkeypatch.setattr(KokoroTts, "_create_kokoro", lambda self: fake)

    engine = KokoroTts(
        cache_dir=str(tmp_path),
        model_path="dummy.onnx",
        voices_path="dummy.bin",
        idle_unload_seconds=0,
    )
    results: list[bytes] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(engine.synthesize_pcm("Slow sentence.", voice="af_bella", use_cache=False))
        except BaseException as exc:  # noqa: BLE001 - test records any failure
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert started.wait(timeout=2.0)
        assert engine.unload() is False
        assert engine.model_loaded
        release.set()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert not errors
        assert results and len(results[0]) > 0
        assert engine.unload() is True
        assert not engine.model_loaded
        assert engine._voice_cache == {}
    finally:
        release.set()
        thread.join(timeout=1.0)
        engine.unload()
