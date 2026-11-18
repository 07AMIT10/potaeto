"""Piper Text-to-Speech runner with disk-based SHA-256 hash caching."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
import wave
from pathlib import Path

logger = logging.getLogger(__name__)

# Piper medium/high voices synthesize at 22.05 kHz. A model's ``.onnx.json``
# (or a previously synthesized WAV) can override this; the fallback tone uses
# the same rate so the advertised header always matches the audio.
PIPER_SAMPLE_RATE = 22050


def wav_sample_rate(path: Path | str) -> int | None:
    """Read the sample rate from a WAV file, or ``None`` when unreadable."""
    try:
        with wave.open(str(path), "rb") as wf:
            return int(wf.getframerate())
    except (wave.Error, OSError, EOFError):
        return None


def _model_sample_rate(model_path: Path) -> int | None:
    """Return ``audio.sample_rate`` from Piper's ``<model>.onnx.json`` config."""
    try:
        config = json.loads(Path(f"{model_path}.json").read_text(encoding="utf-8"))
        rate = config.get("audio", {}).get("sample_rate")
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return int(rate) if isinstance(rate, (int, float)) and rate > 0 else None


def sanitize_speech_text(text: str) -> str:
    """Sanitize text for speech synthesis by stripping emotive action tags and markdown symbols.

    Prevents TTS engines (like Piper) from speaking literal words like 'asterisk'.
    """
    # 1. Strip emotive action tags like *waves happily* or *smiles*
    cleaned = re.sub(r"(?<!\*)\*[^\s*](?:[^*\n]{0,118}[^\s*])?\*(?!\*)", "", text)
    # 2. Strip markdown headers (e.g. #, ##)
    cleaned = re.sub(r"#+\s*", "", cleaned)
    # 3. Strip bold/italic/strikethrough markers: **, __, ~~, `
    cleaned = re.sub(r"[*_~`]", "", cleaned)
    # 4. Collapse whitespace
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if cleaned else text


def _write_fallback_wav(
    path: Path | str, duration_sec: float = 0.5, sample_rate: int = PIPER_SAMPLE_RATE
) -> None:
    """Generate a minimal valid 22.05kHz 16-bit mono WAV file."""
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)  # mono
        wf.setsampwidth(2)  # 16-bit
        wf.setframerate(sample_rate)
        n_frames = int(sample_rate * duration_sec)
        wf.writeframes(b"\x00\x00" * n_frames)


class PiperTts:
    """Wraps Piper TTS CLI with SHA-256 hash caching of generated WAV files."""

    def __init__(
        self,
        model_path: str = "models/en_US-lessac-medium.onnx",
        cache_dir: str = "data/audio_cache",
    ) -> None:
        p_model = Path(model_path)
        if not p_model.exists():
            for alt in [
                Path("models/en_US-lessac-medium.onnx"),
                Path("data/models/en_US-lessac-medium.onnx"),
                Path.home() / "potaeto/data/models/en_US-lessac-medium.onnx",
                Path.home() / "potaeto/apps/orchestrator/models/en_US-lessac-medium.onnx",
            ]:
                if alt.exists():
                    p_model = alt
                    break
        self.model_path = p_model
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        # Learned from a synthesized/cached WAV so the advertised rate follows
        # what was actually written (models can be 16k, 22.05k, or custom).
        self._sample_rate: int | None = None

    @property
    def sample_rate(self) -> int:
        """Real output rate: observed WAV header, model config, then 22.05kHz."""
        if self._sample_rate:
            return self._sample_rate
        return _model_sample_rate(self.model_path) or PIPER_SAMPLE_RATE

    @staticmethod
    def compute_cache_key(text: str, voice: str) -> str:
        """Deterministic sha256 hash of `f"{voice}:{text}"`."""
        raw = f"{voice}:{text}".encode()
        return hashlib.sha256(raw).hexdigest()

    @property
    def engine_name(self) -> str:
        """Identity reported in ``X-TTS-Engine`` for the Piper synth path."""
        return "piper"

    def synthesize(self, text: str, voice: str = "en_US-lessac-medium") -> str:
        """Synthesize text to a WAV audio file, returning the file path.

        Checks if the cached WAV file already exists. If so, returns immediately.
        Otherwise, runs piper CLI synthesis or falls back to generating a valid WAV
        if the model or binary is not yet available.
        """
        cache_key = self.compute_cache_key(text, voice)
        output_file = self.cache_dir / f"{cache_key}.wav"

        # Cache hit: return immediately without invoking subprocess
        if output_file.exists():
            logger.debug("Piper TTS cache hit for key %s", cache_key)
            observed = wav_sample_rate(output_file)
            if observed:
                self._sample_rate = observed
            return str(output_file)

        logger.info("Piper TTS synthesizing key %s (voice=%s)", cache_key, voice)
        output_file.parent.mkdir(parents=True, exist_ok=True)
        speech_text = sanitize_speech_text(text)

        custom_piper = Path.home() / "potaeto/bin/piper"
        piper_bin = shutil.which("piper") or (str(custom_piper) if custom_piper.exists() else "piper")
        try:
            subprocess.run(
                [piper_bin, "-m", str(self.model_path), "-f", str(output_file)],
                input=speech_text.encode(),
                capture_output=True,
                check=True,
            )
        except (FileNotFoundError, subprocess.SubprocessError, OSError) as exc:
            logger.warning(
                "Piper synthesis failed or piper binary/model missing (%s); using fallback WAV",
                exc,
            )
            if not output_file.exists():
                _write_fallback_wav(output_file, sample_rate=self.sample_rate)

        if not output_file.exists():
            _write_fallback_wav(output_file, sample_rate=self.sample_rate)

        observed = wav_sample_rate(output_file)
        if observed:
            self._sample_rate = observed
        return str(output_file)
