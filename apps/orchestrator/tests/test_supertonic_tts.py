"""Unit and integration tests for SuperTonic 3 Flow-Matching TTS engine."""

from __future__ import annotations

import io
import json
import wave
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest
from app.modules.voice.supertonic_tts import (
    SuperTonicTts,
    load_style_file,
)
from fastapi.testclient import TestClient


def test_load_style_from_dict() -> None:
    custom_dict = {"style_name": "po_warm", "energy": 1.2, "tonality": "expressive"}
    style = load_style_file(custom_dict)
    assert style["style_name"] == "po_warm"
    assert style["energy"] == 1.2
    assert style["tonality"] == "expressive"
    assert "style_vector" in style


def test_load_style_from_json_file(tmp_path: Path) -> None:
    style_file = tmp_path / "po_custom_style.json"
    data = {
        "style_name": "po_tonal_sample",
        "energy": 0.95,
        "pitch_shift": 0.05,
        "style_vector": [0.1, -0.2, 0.3],
    }
    style_file.write_text(json.dumps(data), encoding="utf-8")

    loaded = load_style_file(style_file)
    assert loaded["style_name"] == "po_tonal_sample"
    assert loaded["energy"] == 0.95
    assert loaded["style_vector"] == [0.1, -0.2, 0.3]


def test_supertonic_compute_cache_key() -> None:
    key_2step = SuperTonicTts.compute_cache_key("Sample text", "po_warm", steps=2, speed=1.0)
    key_5step = SuperTonicTts.compute_cache_key("Sample text", "po_warm", steps=5, speed=1.0)
    key_diff_text = SuperTonicTts.compute_cache_key("Different text", "po_warm", steps=2, speed=1.0)

    # Different steps must produce different cache keys
    assert key_2step != key_5step
    assert key_2step != key_diff_text
    assert len(key_2step) == 64  # SHA-256


def test_supertonic_synthesize_and_cache(tmp_path: Path) -> None:
    engine = SuperTonicTts(cache_dir=str(tmp_path), model_path="dummy.onnx")
    text = "SuperTonic flow matching test sentence."

    # 1. Synthesize 2-step fast mode
    wav_path = engine.synthesize(text, steps=2)
    assert Path(wav_path).exists()

    with wave.open(wav_path, "rb") as wf:
        assert wf.getframerate() == 24000
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getnframes() > 0

    # 2. Check cache hit
    mtime = Path(wav_path).stat().st_mtime_ns
    wav_path_cached = engine.synthesize(text, steps=2)
    assert wav_path_cached == wav_path
    assert Path(wav_path).stat().st_mtime_ns == mtime

    # 3. Synthesize 5-step quality mode (creates separate cached file)
    wav_path_5step = engine.synthesize(text, steps=5)
    assert wav_path_5step != wav_path
    assert Path(wav_path_5step).exists()


def test_supertonic_synthesize_pcm(tmp_path: Path) -> None:
    engine = SuperTonicTts(cache_dir=str(tmp_path), model_path="dummy.onnx")
    pcm = engine.synthesize_pcm("Testing SuperTonic raw PCM byte output.", steps=2)

    assert isinstance(pcm, bytes)
    assert len(pcm) > 0
    assert len(pcm) % 2 == 0
    samples = np.frombuffer(pcm, dtype=np.int16)
    assert np.max(np.abs(samples)) > 0


def test_supertonic_onnx_runtime_mock_branch(tmp_path: Path) -> None:
    """Test the ONNX execution branch when ONNX runtime session is mocked."""
    engine = SuperTonicTts(cache_dir=str(tmp_path), model_path="dummy.onnx")

    mock_sess = MagicMock()
    mock_inp1 = MagicMock()
    mock_inp1.name = "text_chars"
    mock_inp2 = MagicMock()
    mock_inp2.name = "style_vector"
    mock_inp3 = MagicMock()
    mock_inp3.name = "steps"
    mock_sess.get_inputs.return_value = [mock_inp1, mock_inp2, mock_inp3]

    # Return 24000 float32 samples
    mock_sess.run.return_value = [np.zeros((1, 24000), dtype=np.float32)]
    engine._session = mock_sess

    pcm = engine.synthesize_pcm("Flow-matching ONNX test", steps=5)
    assert isinstance(pcm, bytes)
    assert len(pcm) == 24000 * 2
    assert mock_sess.run.called


def test_voice_api_synthesize_supertonic(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test POST /v1/voice/synthesize with SuperTonic engine and 24kHz rate header."""
    monkeypatch.setenv("POTAETO_AUDIO_CACHE_DIR", str(tmp_path))
    import app.modules.voice.api as voice_module
    voice_module._supertonic_tts = None

    response = client.post(
        "/v1/voice/synthesize",
        json={
            "text": "Hello SuperTonic synthesis test",
            "engine": "supertonic",
            "steps": 2,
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
