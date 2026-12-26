"""Kokoro-82M Text-to-Speech Engine with 24kHz Studio Synthesis and Voice Blending."""

from __future__ import annotations

import ctypes
import gc
import hashlib
import inspect
import io
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import wave
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# Ask ONNX Runtime not to busy-spin between inference calls. Set before the
# runtime initializes; it only affects the TTS worker process.
os.environ.setdefault("ORT_DISABLE_SPINNING", "1")

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]

try:
    from kokoro_onnx import Kokoro
    _HAS_KOKORO_ONNX = True
except ImportError:
    Kokoro = None  # type: ignore[assignment, misc]
    _HAS_KOKORO_ONNX = False

from app.modules.voice.tts import sanitize_speech_text

logger = logging.getLogger(__name__)

SAMPLE_RATE = 24000

VOICE_PRESETS: dict[str, str] = {
    # American Female
    "af_heart": "American Female - Heart (Warm, friendly)",
    "af_bella": "American Female - Bella (Clear, upbeat)",
    "af_nicole": "American Female - Nicole (Professional)",
    "af_sarah": "American Female - Sarah (Soft)",
    "af_sky": "American Female - Sky (Gentle)",
    # American Male
    "am_adam": "American Male - Adam (Deep, authoritative)",
    "am_michael": "American Male - Michael (Conversational)",
    "am_echo": "American Male - Echo (Crisp)",
    "am_eric": "American Male - Eric (Dynamic)",
    # British Female
    "bf_emma": "British Female - Emma (Refined, clear)",
    "bf_isabella": "British Female - Isabella (Warm)",
    # British Male
    "bm_george": "British Male - George (Distinguished)",
    "bm_lewis": "British Male - Lewis (Casual)",
    # Po signature blend
    "po_signature": "0.65 * af_bella + 0.35 * af_heart",
    "po": "0.65 * af_bella + 0.35 * af_heart",
}

DEFAULT_VOICE = "0.65 * af_bella + 0.35 * af_heart"


def parse_voice_blend(voice_spec: str | dict[str, float] | None) -> dict[str, float]:
    """Parse a voice blend string or dict into a normalized mapping of voice -> weight.

    Supports:
      - Single voice preset: "af_bella" -> {"af_bella": 1.0}
      - Blend formula: "0.65 * af_bella + 0.35 * af_heart"
      - Reversed formula: "af_bella * 0.65 + af_heart * 0.35"
      - Colon syntax: "af_bella:0.65 + af_heart:0.35"
      - Preset aliases: "po" or "po_signature"
      - Direct dict: {"af_bella": 0.65, "af_heart": 0.35}
    """
    if not voice_spec:
        voice_spec = DEFAULT_VOICE

    if isinstance(voice_spec, dict):
        total = sum(voice_spec.values())
        if total > 0:
            return {k: round(v / total, 4) for k, v in voice_spec.items() if v > 0}
        return dict(voice_spec)

    voice_str = voice_spec.strip()
    if voice_str.lower().startswith("kokoro:"):
        voice_str = voice_str[len("kokoro:"):].strip()
    if voice_str.lower() in ("po", "po_signature"):
        return {"af_bella": 0.65, "af_heart": 0.35}

    # If it's a known single preset name without operators
    if voice_str in VOICE_PRESETS and "+" not in voice_str and "*" not in voice_str:
        preset_val = VOICE_PRESETS[voice_str]
        if "+" in preset_val:
            return parse_voice_blend(preset_val)
        return {voice_str: 1.0}

    # Split terms by '+'
    terms = [t.strip() for t in voice_str.split("+") if t.strip()]
    if not terms:
        return {"af_bella": 0.65, "af_heart": 0.35}

    blend: dict[str, float] = {}
    pattern = re.compile(
        r"^(?:(\d+(?:\.\d+)?)\s*\*\s*([a-zA-Z0-9_-]+)|([a-zA-Z0-9_-]+)\s*\*\s*(\d+(?:\.\d+)?)|([a-zA-Z0-9_-]+)(?:[:](\d+(?:\.\d+)?))?)$"
    )

    for term in terms:
        clean_t = term.removeprefix("kokoro:").strip()
        m = pattern.match(clean_t)
        if not m:
            clean_term = clean_t.strip()
            if clean_term:
                blend[clean_term] = blend.get(clean_term, 0.0) + 1.0
            continue
        g1, g2, g3, g4, g5, g6 = m.groups()
        if g1 and g2:  # 0.65 * af_bella
            w, name = float(g1), g2
        elif g3 and g4:  # af_bella * 0.65
            name, w = g3, float(g4)
        elif g5:  # af_bella or af_bella:0.65
            name = g5
            w = float(g6) if g6 is not None else 1.0
        else:
            name, w = clean_t, 1.0
        name = name.removeprefix("kokoro:").strip()
        blend[name] = blend.get(name, 0.0) + w

    total = sum(blend.values())
    if total > 0:
        return {k: round(v / total, 4) for k, v in blend.items() if v > 0}
    return blend


def format_voice_key(blend: dict[str, float]) -> str:
    """Format voice blend dict into a deterministic string for cache keys."""
    sorted_items = sorted(blend.items(), key=lambda x: x[0])
    return "+".join(f"{w:.2f}*{k}" for k, w in sorted_items)


def generate_fallback_pcm(text: str, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Generate minimal valid 24kHz 16-bit mono PCM audio for testing/fallback environments."""
    words = text.split()
    duration = max(0.2, min(5.0, len(words) * 0.12))
    n_samples = int(sample_rate * duration)

    if np is not None:
        t = np.linspace(0, duration, n_samples, endpoint=False, dtype=np.float32)
        # Modulated pleasant fundamental and overtone
        waveform = 0.3 * np.sin(2 * np.pi * 261.63 * t) + 0.15 * np.sin(2 * np.pi * 523.25 * t)
        fade_len = min(int(sample_rate * 0.02), n_samples // 4)
        if fade_len > 0:
            env = np.ones(n_samples, dtype=np.float32)
            fade = np.linspace(0.0, 1.0, fade_len, dtype=np.float32)
            env[:fade_len] = fade
            env[-fade_len:] = np.flip(fade)
            waveform = waveform * env
        int_samples = (waveform * 32767.0).clip(-32768, 32767).astype(np.int16)
        return int_samples.tobytes()

    # Pure Python fallback
    samples: list[int] = []
    fade_len = min(int(sample_rate * 0.02), n_samples // 4)
    for i in range(n_samples):
        t = i / sample_rate
        val = 0.3 * math.sin(2 * math.pi * 261.63 * t) + 0.15 * math.sin(2 * math.pi * 523.25 * t)
        if i < fade_len and fade_len > 0:
            val *= i / fade_len
        elif i >= n_samples - fade_len and fade_len > 0:
            val *= (n_samples - 1 - i) / fade_len
        val = max(-1.0, min(1.0, val))
        samples.append(int(val * 32767))
    return struct.pack(f"<{len(samples)}h", *samples)


def write_wav_file(path: Path | str, pcm_bytes: bytes, sample_rate: int = SAMPLE_RATE) -> None:
    """Write raw 16-bit mono PCM bytes to a standard WAV file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)       # Mono
        wf.setsampwidth(2)      # 16-bit
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)


def wav_bytes(pcm_bytes: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Wrap raw 16-bit mono PCM bytes in a WAV container held in memory.

    Used by the HTTP layer so a synthesized reply can be returned without
    re-reading the cached file from disk.
    """
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buffer.getvalue()


def build_session_options() -> Any:
    """Build tuned ONNX Runtime session options for low-latency inference.

    Two to four intra-op threads, one inter-op thread, and no spinning keep the
    TTS worker responsive without starving the rest of the orchestrator. Returns
    ``None`` when onnxruntime is not installed.
    """
    try:
        import onnxruntime as ort
    except ImportError:
        return None
    try:
        options = ort.SessionOptions()
        cpu_count = os.cpu_count() or 2
        options.intra_op_num_threads = max(2, min(4, max(2, cpu_count // 2)))
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        options.add_session_config_entry("session.inter_op.allow_spinning", "0")
        return options
    except Exception as exc:  # noqa: BLE001 - tuning is best-effort
        logger.debug("Could not build ONNX session options: %s", exc)
        return None


def _env_idle_unload_seconds() -> float:
    """Read the idle unload timeout (seconds); 0 disables idle unloading."""
    raw = os.getenv("POTAETO_TTS_IDLE_UNLOAD_SECONDS", "").strip()
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Invalid POTAETO_TTS_IDLE_UNLOAD_SECONDS=%r; idle unload disabled", raw)
        return 0.0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return value


def _release_process_memory() -> None:
    """Return freed heap pages to the OS after unloading the ONNX session.

    ONNX Runtime allocates model weights in the process heap; CPython's
    ``del`` + ``gc.collect()`` releases the objects but glibc keeps most of
    the arena mapped until ``malloc_trim(0)`` is called.
    """
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def accepts_opus(accept_header: str | None) -> bool:
    """True when the client explicitly accepts Ogg/Opus audio."""
    if not accept_header:
        return False
    lowered = accept_header.lower()
    return "audio/ogg" in lowered or "audio/opus" in lowered


def encode_opus(wav_data: bytes, bitrate: str = "32k") -> bytes | None:
    """Encode WAV bytes to Ogg/Opus with ffmpeg, or return None when unavailable."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None

    with tempfile.TemporaryDirectory(prefix="tts-opus-") as tmp:
        source = Path(tmp) / "in.wav"
        target = Path(tmp) / "out.ogg"
        try:
            source.write_bytes(wav_data)
            result = subprocess.run(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(source),
                    "-c:a",
                    "libopus",
                    "-b:a",
                    bitrate,
                    "-f",
                    "ogg",
                    str(target),
                ],
                capture_output=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Opus encoding failed (%s); keeping WAV", exc)
            return None

        if result.returncode != 0 or not target.exists():
            logger.warning(
                "Opus encoding failed (ffmpeg exit %s); keeping WAV", result.returncode
            )
            return None
        return target.read_bytes()


class KokoroTts:
    """Kokoro-82M Text-to-Speech Engine with 24kHz Studio Synthesis and Voice Blending."""

    def __init__(
        self,
        model_path: str = "models/kokoro-v1.0.onnx",
        voices_path: str = "models/voices-v1.0.bin",
        cache_dir: str = "data/audio_cache",
        idle_unload_seconds: float | None = None,
    ) -> None:
        p_model = Path(model_path)
        if not p_model.exists():
            home = Path.home()
            for alt in [
                Path("models/kokoro-v1.0.onnx"),
                Path("data/models/kokoro-v1.0.onnx"),
                home / "potaeto/data/models/kokoro-v1.0.onnx",
                home / "potaeto/apps/orchestrator/models/kokoro-v1.0.onnx",
            ]:
                if alt.exists():
                    p_model = alt
                    break

        p_voices = Path(voices_path)
        if not p_voices.exists():
            home = Path.home()
            for alt in [
                Path("models/voices-v1.0.bin"),
                Path("data/models/voices-v1.0.bin"),
                home / "potaeto/data/models/voices-v1.0.bin",
                home / "potaeto/apps/orchestrator/models/voices-v1.0.bin",
            ]:
                if alt.exists():
                    p_voices = alt
                    break

        self.model_path = p_model
        self.voices_path = p_voices
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.sample_rate = SAMPLE_RATE
        self._kokoro: Any = None
        self._voice_lock = threading.Lock()
        self._voice_cache: dict[str, Any] = {}
        self.kokoro_available = False
        self.session_options = build_session_options()
        if idle_unload_seconds is None:
            self.idle_unload_seconds = _env_idle_unload_seconds()
        else:
            value = float(idle_unload_seconds)
            self.idle_unload_seconds = value if math.isfinite(value) and value > 0 else 0.0
        self._load_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._active_syntheses = 0
        self._last_used = time.monotonic()
        self._idle_timer: threading.Timer | None = None
        self._reload_allowed = False
        init_started = time.perf_counter()
        with self._load_lock:
            self._reload_allowed = self._load_engine_locked()
        self.load_ms = (time.perf_counter() - init_started) * 1000.0

    @property
    def model_loaded(self) -> bool:
        """True when the Kokoro ONNX model is resident in this process."""
        return self._kokoro is not None

    @property
    def engine_name(self) -> str:
        """Identity of the engine that will synthesize audio.

        ``kokoro`` when the ONNX model is loaded (or configured to reload after
        an idle unload), ``piper`` when the Piper binary and model are present,
        otherwise ``fallback`` (synthetic test tone).
        """
        if self.model_loaded or self._reload_allowed:
            return "kokoro"
        if self._piper_ready():
            return "piper"
        return "fallback"

    def _piper_ready(self) -> bool:
        """Cheap check for a usable Piper binary and model on disk."""
        try:
            from app.modules.voice.tts import PiperTts

            custom_piper = Path.home() / "potaeto/bin/piper"
            has_binary = shutil.which("piper") is not None or custom_piper.exists()
            return bool(has_binary and PiperTts().model_path.exists())
        except Exception:  # noqa: BLE001 - availability probe must never raise
            return False

    def _create_kokoro(self) -> Any:
        """Instantiate the Kokoro ONNX runtime when the package and files exist."""
        if not (_HAS_KOKORO_ONNX and self.model_path.exists() and self.voices_path.exists()):
            logger.info("kokoro-onnx not available or model files missing; fallback active")
            return None
        try:
            kokoro_params = inspect.signature(Kokoro.__init__).parameters
            if self.session_options is not None and "session_options" in kokoro_params:
                return Kokoro(
                    str(self.model_path),
                    str(self.voices_path),
                    session_options=self.session_options,
                )
            return Kokoro(str(self.model_path), str(self.voices_path))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to initialize kokoro-onnx runtime: %s; using fallback", exc)
            return None

    def _load_engine_locked(self) -> bool:
        """Load the ONNX session; caller holds ``_load_lock``."""
        engine = self._create_kokoro()
        if engine is None:
            self._kokoro = None
            self.kokoro_available = False
            return False
        self._kokoro = engine
        self.kokoro_available = True
        logger.info("Kokoro-82M ONNX engine initialized successfully (voice styles cached on demand)")
        return True

    def _ensure_model(self) -> None:
        """Reload the ONNX session after an idle unload, serialized across workers."""
        if self._kokoro is not None:
            return
        with self._load_lock:
            if self._kokoro is not None:
                return
            if not self._reload_allowed:
                return
            if not self._load_engine_locked():
                self._reload_allowed = False

    def _cancel_idle_timer_locked(self) -> None:
        """Cancel any pending idle-unload timer; caller holds ``_state_lock``."""
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            timer.cancel()

    def _schedule_idle_timer_locked(self, delay: float | None = None) -> None:
        """Schedule idle unloading after the configured timeout; holds ``_state_lock``."""
        self._cancel_idle_timer_locked()
        if self.idle_unload_seconds <= 0 or self._kokoro is None or self._active_syntheses > 0:
            return
        timeout = self.idle_unload_seconds if delay is None else max(0.0, delay)
        timer = threading.Timer(timeout, self._on_idle_timer)
        timer.daemon = True
        timer.name = "kokoro-idle-unload"
        self._idle_timer = timer
        timer.start()

    def _detach_engine_locked(self) -> bool:
        """Drop the ONNX engine and cached voice arrays; caller holds the state lock."""
        engine = self._kokoro
        if engine is None:
            return False
        self._kokoro = None
        self.kokoro_available = False
        self._cancel_idle_timer_locked()
        voices = getattr(engine, "voices", None)
        close = getattr(voices, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:  # noqa: BLE001 - best-effort file handle cleanup
                logger.debug("Could not close Kokoro voices file handle: %s", exc)
        del engine
        with self._voice_lock:
            self._voice_cache.clear()
        self._last_used = time.monotonic()
        return True

    def _on_idle_timer(self) -> None:
        """Timer callback: unload the engine only if playback stayed idle."""
        with self._load_lock:
            with self._state_lock:
                if self._idle_timer is not threading.current_thread():
                    return
                self._idle_timer = None
                if self._kokoro is None or self._active_syntheses > 0:
                    return
                remaining = self.idle_unload_seconds - (time.monotonic() - self._last_used)
                if remaining > 0.01:
                    self._schedule_idle_timer_locked(remaining)
                    return
                if not self._detach_engine_locked():
                    return
            logger.info("Kokoro ONNX engine unloaded after %.0fs idle", self.idle_unload_seconds)
            _release_process_memory()

    def unload(self) -> bool:
        """Unload the ONNX model and voice cache now when no synthesis is active."""
        with self._load_lock:
            with self._state_lock:
                self._cancel_idle_timer_locked()
                if self._active_syntheses > 0 or not self._detach_engine_locked():
                    return False
            logger.info("Kokoro ONNX engine unloaded")
            _release_process_memory()
        return True

    @contextmanager
    def _inference_guard(self) -> Iterator[None]:
        """Mark an active synthesis and schedule idle unloading once work ends."""
        with self._state_lock:
            self._active_syntheses += 1
            self._cancel_idle_timer_locked()
        try:
            self._ensure_model()
            yield
        finally:
            with self._state_lock:
                self._active_syntheses = max(0, self._active_syntheses - 1)
                if self._active_syntheses == 0:
                    self._last_used = time.monotonic()
                    self._schedule_idle_timer_locked()

    def get_voice_style(self, name: str) -> Any:
        """Retrieve voice style numpy array from in-memory cache thread-safely."""
        if name in self._voice_cache:
            return self._voice_cache[name].copy()
        with self._voice_lock:
            if name in self._voice_cache:
                return self._voice_cache[name].copy()
            if self._kokoro is not None and hasattr(self._kokoro, "get_voice_style"):
                try:
                    arr = np.array(self._kokoro.get_voice_style(name))
                    self._voice_cache[name] = arr
                    return arr.copy()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to fetch voice style %s: %s", name, exc)
        return None

    @staticmethod
    def get_presets() -> list[str]:
        """Return available voice presets."""
        return sorted(VOICE_PRESETS.keys())

    @staticmethod
    def compute_cache_key(text: str, voice_spec: str | dict[str, float] | None, speed: float = 1.0) -> str:
        """Deterministic sha256 hash of f'kokoro:{voice_key}:{speed:.2f}:{text}'."""
        blend = parse_voice_blend(voice_spec)
        voice_key = format_voice_key(blend)
        clean_text = sanitize_speech_text(text).strip()
        raw = f"kokoro:{voice_key}:{speed:.2f}:{clean_text}".encode()
        return hashlib.sha256(raw).hexdigest()

    def synthesize(
        self,
        text: str,
        voice: str | dict[str, float] | None = None,
        speed: float = 1.0,
    ) -> str:
        """Synthesize text to a 24kHz 16-bit mono WAV audio file, returning the file path.

        Checks SHA-256 disk cache first. If hit, returns path immediately.
        Otherwise synthesizes audio using Kokoro-82M or fallback, writes WAV, and caches it.
        """
        clean_text = sanitize_speech_text(text).strip()
        if not clean_text:
            clean_text = "..."

        cache_key = self.compute_cache_key(clean_text, voice, speed)
        output_file = self.cache_dir / f"{cache_key}.wav"

        if output_file.exists():
            logger.debug("Kokoro TTS cache hit for key %s", cache_key)
            return str(output_file)

        pcm_bytes = self.synthesize_pcm(clean_text, voice=voice, speed=speed, use_cache=False)
        write_wav_file(output_file, pcm_bytes, sample_rate=self.sample_rate)
        return str(output_file)

    def synthesize_pcm(
        self,
        text: str,
        voice: str | dict[str, float] | None = None,
        speed: float = 1.0,
        use_cache: bool = True,
    ) -> bytes:
        """Synthesize text directly to raw 24kHz 16-bit mono PCM bytes."""
        clean_text = sanitize_speech_text(text).strip()
        if not clean_text:
            return b""

        if use_cache:
            cache_key = self.compute_cache_key(clean_text, voice, speed)
            output_file = self.cache_dir / f"{cache_key}.wav"
            if output_file.exists():
                try:
                    with wave.open(str(output_file), "rb") as wf:
                        return wf.readframes(wf.getnframes())
                except (wave.Error, OSError):
                    pass

        blend = parse_voice_blend(voice)

        # Kokoro ONNX synthesis (reloads lazily after an idle unload)
        if np is not None:
            with self._inference_guard():
                if self._kokoro is not None:
                    try:
                        # If single voice without blending
                        if len(blend) == 1 and next(iter(blend.values())) >= 0.99:
                            voice_name = next(iter(blend.keys()))
                            style = self.get_voice_style(voice_name)
                            if style is not None:
                                samples, _sr = self._kokoro.create(clean_text, voice=style, speed=speed, lang="en-us")
                            else:
                                samples, _sr = self._kokoro.create(clean_text, voice=voice_name, speed=speed, lang="en-us")
                        else:
                            # Voice style blending with on-demand cached styles
                            blended_style = None
                            for v_name, weight in blend.items():
                                style = self.get_voice_style(v_name)
                                if style is None and self._kokoro is not None:
                                    style = self._kokoro.get_voice_style(v_name)
                                if style is not None:
                                    if blended_style is None:
                                        blended_style = weight * style
                                    else:
                                        blended_style += weight * style
                            voice_input = blended_style if blended_style is not None else DEFAULT_VOICE
                            samples, _sr = self._kokoro.create(clean_text, voice=voice_input, speed=speed, lang="en-us")

                        int_samples = (samples * 32767.0).clip(-32768, 32767).astype(np.int16)
                        pcm = int_samples.tobytes()
                        return pcm
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Kokoro ONNX inference failed (%s); using Piper fallback", exc)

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


def log_engine_report(engine: KokoroTts) -> None:
    """Emit the one-line TTS engine report used at startup.

    Deliberately logs paths and timings only — never synthesized text or voice
    content.
    """
    logger.info(
        "tts engine=%s kokoro_available=%s model=%s voices=%s load_ms=%.1f",
        engine.engine_name,
        str(engine.kokoro_available).lower(),
        engine.model_path,
        engine.voices_path,
        engine.load_ms,
    )
