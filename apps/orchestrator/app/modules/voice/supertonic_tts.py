"""SuperTonic 3 Text-to-Speech Engine with Character-Level Flow-Matching and Style Embeddings."""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import wave
from pathlib import Path
from typing import Any

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]

try:
    import onnxruntime as ort
    _HAS_ONNXRUNTIME = True
except ImportError:
    ort = None  # type: ignore[assignment]
    _HAS_ONNXRUNTIME = False

try:
    import supertonic
    _HAS_SUPERTONIC_PKG = True
except ImportError:
    supertonic = None  # type: ignore[assignment]
    _HAS_SUPERTONIC_PKG = False

from app.modules.voice.kokoro_tts import generate_fallback_pcm, write_wav_file
from app.modules.voice.tts import sanitize_speech_text

logger = logging.getLogger(__name__)

SAMPLE_RATE = 24000

DEFAULT_STYLE: dict[str, Any] = {
    "style_name": "default",
    "tonality": "neutral_expressive",
    "energy": 1.0,
    "pitch_shift": 0.0,
    "steps": 2,
    "style_vector": [0.0] * 64,
}


def load_style_file(style_path_or_dict: str | Path | dict[str, Any] | None) -> dict[str, Any]:
    """Load and parse custom voice style JSON for tonality matching."""
    if style_path_or_dict is None:
        return dict(DEFAULT_STYLE)

    if isinstance(style_path_or_dict, dict):
        merged = dict(DEFAULT_STYLE)
        merged.update(style_path_or_dict)
        return merged

    path = Path(style_path_or_dict)
    if path.exists() and path.is_file():
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            merged = dict(DEFAULT_STYLE)
            merged.update(data)
            return merged
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("Failed to parse style JSON from %s: %s; using default style", path, exc)
            return dict(DEFAULT_STYLE)

    # If given a style name string rather than a file path
    merged = dict(DEFAULT_STYLE)
    merged["style_name"] = str(style_path_or_dict)
    return merged


class SuperTonicTts:
    """SuperTonic 3 Flow-Matching Character-Level Text-to-Speech Engine.

    Supports:
    - 2-step (fast mode, RTF ~0.17)
    - 5-step (quality mode, RTF ~0.31)
    - Custom voice style JSON embeddings for tonality matching
    - SHA-256 disk caching of 24kHz 16-bit mono WAV files
    """

    def __init__(
        self,
        model_path: str = "models/supertonic-v3.onnx",
        styles_dir: str = "models/styles",
        cache_dir: str = "data/audio_cache",
    ) -> None:
        self.model_path = Path(model_path)
        self.styles_dir = Path(styles_dir)
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.sample_rate = SAMPLE_RATE
        self._session: Any = None
        self._init_engine()

    def _init_engine(self) -> None:
        """Initialize Supertonic pipeline or ONNX runtime inference session if available."""
        self._supertonic: Any = None
        if _HAS_SUPERTONIC_PKG and supertonic is not None:
            try:
                self._supertonic = supertonic.TTS(auto_download=False)
                if hasattr(self._supertonic, "sample_rate"):
                    self.sample_rate = self._supertonic.sample_rate
                logger.info("SuperTonic 3 official pipeline initialized (sr=%d)", self.sample_rate)
            except Exception as exc:  # noqa: BLE001
                logger.info("SuperTonic official package init deferred/skipped: %s", exc)
                self._supertonic = None

        if self._supertonic is None and _HAS_ONNXRUNTIME and self.model_path.exists():
            try:
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 2
                self._session = ort.InferenceSession(str(self.model_path), opts)
                logger.info("SuperTonic 3 ONNX engine loaded from %s", self.model_path)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to load SuperTonic ONNX session: %s; fallback active", exc)
                self._session = None
        elif self._supertonic is None:
            logger.info("SuperTonic ONNX model or runtime not available; fallback active")
            self._session = None

    def load_style(self, style_path_or_dict: str | Path | dict[str, Any] | None) -> dict[str, Any]:
        """Load and return custom voice style configuration."""
        return load_style_file(style_path_or_dict)

    @property
    def engine_name(self) -> str:
        """``supertonic`` when a model loaded, otherwise the synthetic fallback."""
        return "supertonic" if (self._supertonic is not None or self._session is not None) else "fallback"

    @staticmethod
    def compute_cache_key(
        text: str,
        style_id: str,
        steps: int = 2,
        speed: float = 1.0,
    ) -> str:
        """Deterministic SHA-256 hash of synthesis parameters."""
        clean_text = sanitize_speech_text(text).strip()
        raw = f"supertonic:{style_id}:{steps}:{speed:.2f}:{clean_text}".encode()
        return hashlib.sha256(raw).hexdigest()

    def synthesize(
        self,
        text: str,
        style: str | Path | dict[str, Any] | None = None,
        steps: int = 2,
        speed: float = 1.0,
    ) -> str:
        """Synthesize text to a 24kHz 16-bit mono WAV audio file, returning the file path."""
        clean_text = sanitize_speech_text(text).strip()
        if not clean_text:
            clean_text = "..."

        style_cfg = self.load_style(style)
        style_id = style_cfg.get("style_name", "default")
        # Ensure steps is valid (typically 2 for fast, 5 for quality)
        steps = 5 if steps >= 5 else 2

        cache_key = self.compute_cache_key(clean_text, style_id, steps, speed)
        output_file = self.cache_dir / f"{cache_key}.wav"

        if output_file.exists():
            logger.debug("SuperTonic TTS cache hit for key %s", cache_key)
            return str(output_file)

        pcm_bytes = self.synthesize_pcm(
            clean_text,
            style=style_cfg,
            steps=steps,
            speed=speed,
            use_cache=False,
        )
        write_wav_file(output_file, pcm_bytes, sample_rate=self.sample_rate)
        return str(output_file)

    def synthesize_pcm(
        self,
        text: str,
        style: str | Path | dict[str, Any] | None = None,
        steps: int = 2,
        speed: float = 1.0,
        use_cache: bool = True,
    ) -> bytes:
        """Synthesize text directly to raw 24kHz 16-bit mono PCM bytes."""
        clean_text = sanitize_speech_text(text).strip()
        if not clean_text:
            return b""

        style_cfg = self.load_style(style)
        style_id = style_cfg.get("style_name", "default")
        steps = 5 if steps >= 5 else 2

        if use_cache:
            cache_key = self.compute_cache_key(clean_text, style_id, steps, speed)
            output_file = self.cache_dir / f"{cache_key}.wav"
            if output_file.exists():
                try:
                    with wave.open(str(output_file), "rb") as wf:
                        return wf.readframes(wf.getnframes())
                except (wave.Error, OSError):
                    pass

        # 1. If official SuperTonic pipeline is active
        if self._supertonic is not None and np is not None:
            try:
                clean_style = style_id.upper().strip()
                if clean_style.startswith("SUPERTONIC:"):
                    clean_style = clean_style[len("SUPERTONIC:"):].strip()
                if clean_style in ("EXPRESSIVE", "DEFAULT", ""):
                    clean_style = "F1"

                if Path(clean_style).exists():
                    style_obj = self._supertonic.get_voice_style_from_path(clean_style)
                elif clean_style in getattr(self._supertonic, "voice_style_names", []):
                    style_obj = self._supertonic.get_voice_style(clean_style)
                else:
                    style_obj = self._supertonic.get_voice_style("F1")

                total_steps = 4 if steps <= 2 else 8
                audio, _ = self._supertonic.synthesize(
                    clean_text,
                    voice_style=style_obj,
                    total_steps=total_steps,
                    speed=speed,
                )
                audio_samples = audio.squeeze()
                int_samples = (audio_samples * 32767.0).clip(-32768, 32767).astype(np.int16)
                return int_samples.tobytes()
            except Exception as exc:  # noqa: BLE001
                logger.warning("SuperTonic official pipeline failed (%s); checking ONNX session", exc)

        # 2. If ONNX session is active
        if self._session is not None and np is not None:
            try:
                # Character-level tokens
                chars = np.array([ord(c) for c in clean_text], dtype=np.int64)[None, :]
                style_vec = np.array(style_cfg.get("style_vector", [0.0] * 64), dtype=np.float32)[None, :]
                step_val = np.array([steps], dtype=np.int64)

                inputs = {
                    "text_chars": chars,
                    "style_vector": style_vec,
                    "steps": step_val,
                }
                # Filter inputs to matching model input names
                model_inputs = {inp.name: inputs[inp.name] for inp in self._session.get_inputs() if inp.name in inputs}
                outputs = self._session.run(None, model_inputs)
                audio_samples = outputs[0].squeeze()
                int_samples = (audio_samples * 32767.0).clip(-32768, 32767).astype(np.int16)
                return int_samples.tobytes()
            except Exception as exc:  # noqa: BLE001
                logger.warning("SuperTonic ONNX inference failed (%s); using Piper fallback", exc)

        # Fallback to Piper TTS runner if real Piper binary and model are available
        try:
            from app.modules.voice.tts import PiperTts
            piper = PiperTts()
            custom_piper = Path.home() / "potaeto/bin/piper"
            has_piper = (
                (shutil.which("piper") is not None or custom_piper.exists())
                and piper.model_path.exists()
            )
            if has_piper:
                wav_path = piper.synthesize(clean_text)
                with wave.open(wav_path, "rb") as wf:
                    frames = wf.readframes(wf.getnframes())
                    if frames and any(b != 0 for b in frames):
                        return frames
        except Exception as exc:  # noqa: BLE001
            logger.warning("Piper fallback failed (%s); using fallback PCM", exc)

        return generate_fallback_pcm(clean_text, sample_rate=self.sample_rate)
