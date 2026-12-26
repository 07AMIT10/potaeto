"""Whisper Speech-to-Text runner using whisper-cli."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import struct
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _find_whisper_bin() -> str:
    """Locate whisper-cli: PATH first, then the service bin dir (mirrors the
    custom-binary discovery historically inline in ``transcribe``)."""
    custom_whisper = Path.home() / "potaeto/bin/whisper-cli"
    return shutil.which("whisper-cli") or (
        str(custom_whisper) if custom_whisper.exists() else "whisper-cli"
    )


def _find_ffmpeg() -> str | None:
    """Locate a runnable ffmpeg: PATH first, then the service bin dir.

    Returns ``None`` when no executable is reachable (callers fall back).
    """
    found = shutil.which("ffmpeg")
    if found:
        return found
    custom_ffmpeg = Path.home() / "potaeto/bin/ffmpeg"
    return str(custom_ffmpeg) if custom_ffmpeg.exists() else None


DEFAULT_WHISPER_TIMEOUT_S = 300.0


def _resolve_whisper_timeout_s() -> float:
    """Resolve the whisper-cli subprocess timeout (``POTAETO_WHISPER_TIMEOUT_S``).

    Defaults to 300 s; a non-positive or unparseable override is ignored with a
    warning so a stuck child cannot hang background transcription forever.
    """
    raw = os.environ.get("POTAETO_WHISPER_TIMEOUT_S")
    if raw is None or not raw.strip():
        return DEFAULT_WHISPER_TIMEOUT_S
    try:
        value = float(raw.strip())
    except ValueError:
        logger.warning(
            "Ignoring invalid POTAETO_WHISPER_TIMEOUT_S=%r (expected seconds)",
            raw,
        )
        return DEFAULT_WHISPER_TIMEOUT_S
    if value <= 0:
        logger.warning(
            "Ignoring invalid POTAETO_WHISPER_TIMEOUT_S=%r (expected > 0)",
            raw,
        )
        return DEFAULT_WHISPER_TIMEOUT_S
    return value


def _resolve_whisper_threads(threads: int | None) -> int | None:
    """Resolve the whisper-cli ``-t`` thread count.

    Explicit ``threads=`` wins; otherwise ``POTAETO_WHISPER_THREADS`` is
    honoured when it parses as a positive integer. ``None`` leaves the
    choice to whisper-cli (currently 4 threads), preserving prior behaviour.
    """
    if threads is None:
        raw = os.environ.get("POTAETO_WHISPER_THREADS")
        if raw is None or not raw.strip():
            return None
        try:
            threads = int(raw.strip())
        except ValueError:
            logger.warning(
                "Ignoring invalid POTAETO_WHISPER_THREADS=%r (expected positive integer)",
                raw,
            )
            return None
    if isinstance(threads, bool) or not isinstance(threads, int) or threads < 1:
        logger.warning("Ignoring invalid whisper thread count %r", threads)
        return None
    return threads


def _is_16k_mono_wav(path: Path | str) -> bool:
    """Check if the given file is already a 16kHz 16-bit mono WAV file."""
    try:
        with wave.open(str(path), "rb") as wf:
            return (
                wf.getnchannels() == 1
                and wf.getsampwidth() == 2
                and wf.getframerate() == 16000
            )
    except (wave.Error, OSError):
        return False


def _transcode_to_16k_mono_wav(input_path: Path | str) -> Path:
    """Transcode arbitrary audio to 16kHz 16-bit mono WAV using ffmpeg or pure Python."""
    fd, temp_name = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    temp_path = Path(temp_name)

    transcoded = False

    # 1. Try ffmpeg CLI if available (PATH or the service bin dir)
    ffmpeg_bin = _find_ffmpeg()
    if ffmpeg_bin:
        try:
            subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-i",
                    str(input_path),
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    "-c:a",
                    "pcm_s16le",
                    str(temp_path),
                ],
                capture_output=True,
                check=True,
            )
            transcoded = True
        except (subprocess.SubprocessError, OSError) as exc:
            logger.debug("ffmpeg transcoding failed: %s", exc)
            transcoded = False

    # 2. If ffmpeg is absent or failed, try wave-based transcoding if input is WAV
    if not transcoded:
        try:
            with wave.open(str(input_path), "rb") as r:
                n_channels = r.getnchannels()
                sampwidth = r.getsampwidth()
                framerate = r.getframerate()
                n_frames = r.getnframes()
                raw_data = r.readframes(n_frames)

                samples: list[int] = []
                if sampwidth == 2:
                    total_samples = n_frames * n_channels
                    fmt = f"<{total_samples}h"
                    all_samples = struct.unpack(fmt, raw_data)
                    if n_channels == 1:
                        samples = list(all_samples)
                    else:
                        for i in range(0, len(all_samples), n_channels):
                            avg = sum(all_samples[i : i + n_channels]) // n_channels
                            samples.append(avg)
                elif sampwidth == 1:
                    for i in range(0, len(raw_data), n_channels):
                        ch_vals = [(raw_data[i + c] - 128) * 256 for c in range(n_channels)]
                        samples.append(sum(ch_vals) // n_channels)
                else:
                    samples = [0] * int(16000 * 0.5)

                # Resample to 16kHz if needed
                if framerate != 16000 and samples:
                    ratio = 16000.0 / framerate
                    new_len = int(len(samples) * ratio)
                    if new_len > 0:
                        samples = [
                            samples[min(int(i / ratio), len(samples) - 1)]
                            for i in range(new_len)
                        ]

                with wave.open(str(temp_path), "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(16000)
                    fmt_out = f"<{len(samples)}h"
                    w.writeframes(struct.pack(fmt_out, *samples))
            transcoded = True
        except (wave.Error, OSError, struct.error) as exc:
            logger.debug("Wave-based transcoding fallback: %s", exc)

    # 3. Last-resort fallback: minimal 16k mono WAV
    if not transcoded:
        with wave.open(str(temp_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 8000)

    return temp_path


class WhisperStt:
    """Whisper Speech-to-Text runner."""

    def __init__(
        self,
        model_path: str = "models/ggml-base.en.bin",
        fallback_text: str = "",
        *,
        whisper_bin: str | None = None,
        threads: int | None = None,
    ) -> None:
        p = Path(model_path)
        if not p.exists():
            for alt in [
                Path("data/models/ggml-base.en.bin"),
                Path("../data/models/ggml-base.en.bin"),
                Path.home() / "potaeto/data/models/ggml-base.en.bin",
            ]:
                if alt.exists():
                    p = alt
                    break
        self.model_path = p
        self.fallback_text = fallback_text
        # Optional explicit whisper-cli binary (injection seam for tests and
        # callers that resolved the binary themselves); None = auto-discover.
        self.whisper_bin = whisper_bin
        # Optional -t thread cap for whisper-cli; None keeps the upstream
        # default (4 threads). On a 15W laptop CPU the default can pin all
        # cores via the service cgroup quota and hit Tjmax during journal
        # transcription, so operators can cap it via env without a code edit.
        self.threads = _resolve_whisper_threads(threads)
        self.timeout_s = _resolve_whisper_timeout_s()

    def _thread_args(self) -> list[str]:
        return ["-t", str(self.threads)] if self.threads is not None else []

    def transcribe(
        self, audio_file_path: str, *, raise_on_error: bool = False
    ) -> str:
        """Transcode to 16kHz mono WAV if needed and transcribe using whisper-cli.

        By default, missing/failing whisper-cli silently falls back to
        ``fallback_text`` (legacy behaviour). With ``raise_on_error=True`` a
        missing binary/model, non-zero exit, timeout, or missing output raises
        ``RuntimeError`` so durable retry pipelines can record the failure
        instead of persisting an empty ``done`` transcript. A genuinely silent
        clip whose whisper-cli run succeeded with an empty output file still
        returns ``""``.
        """
        path = Path(audio_file_path)
        if not path.exists():
            raise FileNotFoundError(f"Audio file not found: {audio_file_path}")

        temp_wav_path: Path | None = None
        if _is_16k_mono_wav(path):
            wav_path = path
        else:
            temp_wav_path = _transcode_to_16k_mono_wav(path)
            wav_path = temp_wav_path

        txt_file_1 = Path(f"{wav_path}.txt")
        txt_file_2 = Path(wav_path).with_suffix(".txt")
        whisper_bin = self.whisper_bin or _find_whisper_bin()

        result_text = ""
        try:
            proc = subprocess.run(
                [
                    whisper_bin,
                    "-m", str(self.model_path),
                    "-f", str(wav_path),
                    *self._thread_args(),
                    "-otxt",
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=self.timeout_s,
            )
            if txt_file_1.exists():
                result_text = txt_file_1.read_text(encoding="utf-8").strip()
            elif txt_file_2.exists() and txt_file_2 != wav_path:
                result_text = txt_file_2.read_text(encoding="utf-8").strip()
            elif (proc.stdout or "").strip():
                result_text = proc.stdout.strip()
            elif raise_on_error:
                raise RuntimeError("whisper-cli produced no transcript output")
            else:
                result_text = self.fallback_text
        except (FileNotFoundError, subprocess.SubprocessError, OSError) as exc:
            if raise_on_error:
                raise RuntimeError(f"whisper-cli failed: {exc}") from exc
            logger.warning(
                "whisper-cli failed or binary/model missing (%s); using fallback/mock",
                exc,
            )
            if txt_file_1.exists():
                result_text = txt_file_1.read_text(encoding="utf-8").strip()
            elif txt_file_2.exists() and txt_file_2 != wav_path:
                result_text = txt_file_2.read_text(encoding="utf-8").strip()
            else:
                result_text = self.fallback_text
        finally:
            if txt_file_1.exists():
                try:
                    txt_file_1.unlink()
                except OSError:
                    pass
            if txt_file_2.exists() and txt_file_2 != wav_path:
                try:
                    txt_file_2.unlink()
                except OSError:
                    pass
            if temp_wav_path and temp_wav_path.exists():
                try:
                    temp_wav_path.unlink()
                except OSError:
                    pass

        raw_output = result_text if raise_on_error else (result_text or self.fallback_text)
        # Clean hallucination non-speech tokens e.g. [Music], [Silence], [BLANK_AUDIO], (applause), ♪
        clean = re.sub(r"\[.*?\]|\(.*?\)|♪|🎵", "", raw_output).strip()
        # If the transcript was only hallucination tokens or blank, return empty string
        return clean

    def transcribe_with_timestamps(self, audio_path: str) -> list[dict]:
        """Transcribe and return word-level timestamps ``[{start, end, text}]``.

        Host probe (2026-12-13, dev host): no ``whisper-cli`` was reachable
        (``shutil.which("whisper-cli")`` empty and ``~/potaeto/bin/whisper-cli``
        absent), so the deployed binary's flag could NOT be verified on-host.
        This is implemented against the whisper.cpp documented JSON output
        flags ``-oj`` (JSON) / ``-ojf`` (full JSON, includes per-token
        timestamps); the parser prefers token-level words and falls back to
        splitting segment text proportionally. Re-probe on the production
        host (`whisper-cli --help` / a 5 s fixture) before relying on
        token-level granularity there.

        Unlike :meth:`transcribe` (which silently falls back to
        ``fallback_text``), failures raise: ``FileNotFoundError`` for a
        missing input file and ``RuntimeError`` for a whisper-cli failure or
        unusable JSON, so pipeline callers can record the error and retry.
        Non-WAV inputs (e.g. the journal pipeline's Opus audio) are first
        transcoded to 16 kHz mono WAV, since whisper.cpp reads WAV only.
        """
        path = Path(audio_path)
        if not path.exists():
            raise FileNotFoundError(f"Audio file not found: {audio_path}")

        temp_wav_path: Path | None = None
        if _is_16k_mono_wav(path):
            wav_path = path
        else:
            temp_wav_path = _transcode_to_16k_mono_wav(path)
            wav_path = temp_wav_path

        json_file_1 = Path(f"{wav_path}.json")
        json_file_2 = Path(wav_path).with_suffix(".json")
        whisper_bin = self.whisper_bin or _find_whisper_bin()

        try:
            try:
                proc = subprocess.run(
                    [
                        whisper_bin,
                        "-m", str(self.model_path),
                        "-f", str(wav_path),
                        *self._thread_args(),
                        "-oj",
                        "-ojf",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=self.timeout_s,
                )
            except (FileNotFoundError, subprocess.SubprocessError, OSError) as exc:
                raise RuntimeError(
                    f"whisper-cli timestamp transcription failed: {exc}"
                ) from exc

            payload: Any = None
            for json_file in (json_file_1, json_file_2):
                if json_file.exists():
                    try:
                        payload = json.loads(json_file.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError) as exc:
                        raise RuntimeError(
                            f"whisper-cli wrote unusable JSON ({json_file}): {exc}"
                        ) from exc
                    break
            if payload is None and proc.stdout and proc.stdout.strip().startswith("{"):
                try:
                    payload = json.loads(proc.stdout)
                except json.JSONDecodeError as exc:
                    raise RuntimeError(
                        f"whisper-cli stdout is not valid JSON: {exc}"
                    ) from exc
            if payload is None:
                raise RuntimeError(
                    "whisper-cli produced no JSON output for timestamp transcription"
                )
            return _extract_timestamped_words(payload)
        finally:
            for json_file in (json_file_1, json_file_2):
                if json_file.exists() and json_file != wav_path:
                    try:
                        json_file.unlink()
                    except OSError:
                        pass
            if temp_wav_path and temp_wav_path.exists():
                try:
                    temp_wav_path.unlink()
                except OSError:
                    pass


def _parse_whisper_timestamp(value: Any) -> float | None:
    """Parse a whisper.cpp timestamp (``HH:MM:SS,mmm``) or seconds value."""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    text = value.strip().replace(",", ".")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    parts = text.split(":")
    try:
        seconds = 0.0
        for part in parts:
            seconds = seconds * 60 + float(part)
        return seconds
    except ValueError:
        return None


def _entry_times(entry: dict[str, Any]) -> tuple[float, float] | None:
    """Extract ``(start, end)`` seconds from a whisper JSON entry/token.

    Prefers millisecond ``offsets`` (exact), then ``timestamps``
    (``from``/``to`` strings), then plain ``start``/``end`` seconds.
    """
    offsets = entry.get("offsets")
    if isinstance(offsets, dict):
        start = offsets.get("from")
        end = offsets.get("to")
        if isinstance(start, (int, float)) and isinstance(end, (int, float)):
            return float(start) / 1000.0, float(end) / 1000.0
    timestamps = entry.get("timestamps")
    if isinstance(timestamps, dict):
        start = _parse_whisper_timestamp(timestamps.get("from"))
        end = _parse_whisper_timestamp(timestamps.get("to"))
        if start is not None and end is not None:
            return start, end
    start = _parse_whisper_timestamp(entry.get("start"))
    end = _parse_whisper_timestamp(entry.get("end"))
    if start is not None and end is not None:
        return start, end
    return None


# Tokens that are entirely a bracketed/special marker (whisper.cpp ``-ojf``
# timestamp tokens such as ``[_TT_12]``, hallucination markers such as
# ``[Music]``, and ``<|...|>`` specials) are not words.
_MARKER_TOKEN_RE = re.compile(r"(?:\[.*\]|<\|.*\|>)", re.DOTALL)


def _clean_word(text: Any) -> str:
    cleaned = str(text or "").strip()
    # Strip sentencepiece word-start prefixes ("▁The" -> "The"); a bare
    # prefix strips to empty and is dropped below.
    cleaned = cleaned.lstrip("▁").strip()
    # Drop tokens that are entirely a marker, e.g. [_TT_12] / [Music] / [_BEG_].
    if _MARKER_TOKEN_RE.fullmatch(cleaned):
        return ""
    return cleaned


def _extract_timestamped_words(payload: Any) -> list[dict]:
    """Normalise whisper.cpp JSON into sorted ``{start, end, text}`` words.

    Handles token-level entries (full JSON ``tokens``), segment-level
    ``transcription``/``segments`` (words split proportionally to character
    length across the segment span) and OpenAI-style top-level ``words``.
    """
    words: list[dict] = []

    def add(times: tuple[float, float], raw_text: Any) -> None:
        text = _clean_word(raw_text)
        if not text:
            return
        start, end = times
        end = max(end, start)
        words.append(
            {"start": round(float(start), 3), "end": round(float(end), 3), "text": text}
        )

    if not isinstance(payload, dict):
        return words

    raw_words = payload.get("words")
    if isinstance(raw_words, list):
        for entry in raw_words:
            if not isinstance(entry, dict):
                continue
            times = _entry_times(entry)
            if times is not None:
                add(times, entry.get("word") or entry.get("text"))

    segments = payload.get("transcription") or payload.get("segments") or []
    if isinstance(segments, list):
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            tokens = segment.get("tokens")
            if isinstance(tokens, list) and tokens:
                for token in tokens:
                    if not isinstance(token, dict):
                        continue
                    times = _entry_times(token)
                    if times is not None:
                        add(times, token.get("text"))
                continue
            times = _entry_times(segment)
            seg_text = _clean_word(segment.get("text"))
            if times is None or not seg_text:
                continue
            parts = seg_text.split()
            total = sum(len(p) for p in parts) or 1
            start0, end0 = times
            cursor = start0
            span = max(end0 - start0, 0.0)
            for part in parts:
                width = span * (len(part) / total)
                add((cursor, cursor + width), part)
                cursor += width

    words.sort(key=lambda w: (w["start"], w["end"]))
    return words
