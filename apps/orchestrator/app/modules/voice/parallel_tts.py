"""Parallel Divide-and-Conquer Streaming TTS Manager with Clause 0 First-Sentence Priority."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import re
import wave
from collections.abc import AsyncIterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from app.modules.voice.kokoro_tts import KokoroTts, write_wav_file
from app.modules.voice.tts import sanitize_speech_text

logger = logging.getLogger(__name__)

MAX_SYNTH_WORDS = 18
MIN_SYNTH_WORDS = 3

# Bumped when the on-disk combined-WAV format changes. v1 files were written
# with a hard-coded 16kHz header around 22.05kHz Piper frames, so they must not
# be served as-is.
PARALLEL_CACHE_VERSION = 2

_CLAUSE_END_RE = re.compile(r"[,;:—\-]+$")
_SENTENCE_END_RE = re.compile(r"""[.?!]["')\]]?$""")
_WORD_RE = re.compile(r"\S+")


def _word_tokens(text: str) -> list[re.Match[str]]:
    return list(_WORD_RE.finditer(text))


def split_capped_units(text: str, max_words: int = MAX_SYNTH_WORDS) -> list[str]:
    """Split text into units of at most ``max_words`` words.

    Prefers the last comma/semicolon/dash boundary inside each window and falls
    back to a plain word boundary, preserving punctuation in the output.
    """
    units: list[str] = []
    rest = text.strip()
    while rest:
        tokens = _word_tokens(rest)
        if not tokens:
            break
        if len(tokens) <= max_words:
            units.append(rest.strip())
            break
        window = tokens[:max_words]
        cut = len(window)
        for i in range(len(window) - 1, 0, -1):
            if _CLAUSE_END_RE.search(window[i].group(0)):
                cut = i + 1
                break
        end = window[cut - 1].end()
        units.append(rest[:end].strip())
        rest = rest[end:].lstrip()
    return [unit for unit in units if unit]


def take_capped_prefix(
    text: str, max_words: int = MAX_SYNTH_WORDS
) -> tuple[str, str]:
    """Split the first capped unit off ``text`` and return (unit, remainder)."""
    stripped = text.strip()
    tokens = _word_tokens(stripped)
    if len(tokens) <= max_words:
        return stripped, ""
    window = tokens[:max_words]
    cut = len(window)
    for i in range(len(window) - 1, 0, -1):
        if _CLAUSE_END_RE.search(window[i].group(0)):
            cut = i + 1
            break
    end = window[cut - 1].end()
    return stripped[:end].strip(), stripped[end:].lstrip()


def merge_short_units(
    units: list[str],
    max_words: int = MAX_SYNTH_WORDS,
    min_words: int = MIN_SYNTH_WORDS,
) -> list[str]:
    """Fold short *fragments* into the previous unit when under the cap.

    Complete short sentences (ending in ``.?!``) are intentionally left alone:
    merging them would combine two utterances and distort their prosody.
    """
    merged: list[str] = []
    for unit in units:
        unit_words = len(unit.split())
        if (
            merged
            and unit_words < min_words
            and not _SENTENCE_END_RE.search(unit)
            and len(merged[-1].split()) + unit_words <= max_words
        ):
            merged[-1] = f"{merged[-1]} {unit}"
        else:
            merged.append(unit)
    return merged


def _signature_accepts(fn: Any, parameter: str) -> bool:
    """True when ``fn`` explicitly declares ``parameter``."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):  # pragma: no cover - builtins may not expose a signature
        return False
    return parameter in params


def _accepted_kwargs(fn: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Filter ``kwargs`` down to parameters ``fn`` actually accepts.

    Engines have deliberately different signatures (Kokoro takes ``speed``,
    Piper does not, SuperTonic takes ``style``/``steps``). Passing an
    unsupported keyword raises ``TypeError``, which used to be swallowed and
    cached as silence. Filtering keeps every engine on its supported path.
    """
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):  # pragma: no cover - builtins may not expose a signature
        return dict(kwargs)
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return dict(kwargs)
    return {key: value for key, value in kwargs.items() if key in params}


def compute_engine_cache_key(
    engine: Any,
    clean_text: str,
    voice: str | dict[str, float] | None = None,
    speed: float = 1.0,
    **kwargs: Any,
) -> str:
    """Return the disk-cache key an engine will use for this request.

    Engines expose different ``compute_cache_key`` signatures (Kokoro takes
    speed, Piper does not, SuperTonic takes a style id and step count). Inspect
    the signature instead of guessing so the cache-hit header is truthful.
    """
    if hasattr(engine, "compute_cache_key"):
        try:
            key_fn = engine.compute_cache_key
            params = inspect.signature(key_fn).parameters
            if "style_id" in params:
                steps = kwargs.get("steps", 2)
                style_cfg = engine.load_style(voice) if hasattr(engine, "load_style") else None
                style_id = (
                    style_cfg.get("style_name", "default") if isinstance(style_cfg, dict) else "default"
                )
                return str(key_fn(clean_text, style_id, steps, speed))
            if "speed" in params:
                return str(key_fn(clean_text, voice, speed))
            return str(key_fn(clean_text, voice))
        except Exception:  # noqa: BLE001 - fall back to a deterministic key
            logger.debug("Falling back to generic cache key for %s", type(engine).__name__)
    v_str = str(voice or "default")
    return hashlib.sha256(f"{v_str}:{speed:.2f}:{clean_text}".encode()).hexdigest()


class ClausePrioritySentenceSplitter:
    """Incremental sentence splitter with Clause 0 First-Sentence Priority.

    To achieve sub-300ms Time-To-First-Audio (TTFA):
    - Clause 0 (the first segment) splits aggressively after 5-8 words upon hitting
      any punctuation boundary (',', ';', ':', '-', '.', '?', '!', or newline).
    - Subsequent sentences split on standard sentence boundaries ('.', '?', '!', or newline).
    - Avoids premature splitting on common abbreviations (Dr., Mr., etc.) and decimals.
    """

    def __init__(self, clause_0_min_words: int = 5, clause_0_max_words: int = 12) -> None:
        self.buffer = ""
        self.clause_0_emitted = False
        self.clause_0_min_words = clause_0_min_words
        self.clause_0_max_words = clause_0_max_words
        self.sentence_count = 0

    def _drain_capped(self) -> list[str]:
        """Emit one capped unit from the buffer when more than the cap is pending.

        Only fires once the buffer ends on a word or clause boundary so an
        in-flight token is never cut in half.
        """
        if not self.buffer or len(self.buffer.split()) <= MAX_SYNTH_WORDS:
            return []
        tail = self.buffer[-1]
        if not (tail.isspace() or tail in ".?!,;:—-"):
            return []
        unit, rest = take_capped_prefix(self.buffer)
        if not unit:
            return []
        self.buffer = rest
        return [unit]

    def push(self, chunk: str) -> list[str]:
        """Push an incoming text chunk and return any completed sentences/clauses."""
        if not chunk:
            return []

        self.buffer += chunk
        sentences: list[str] = []
        start_idx = 0

        while True:
            if not self.clause_0_emitted:
                # Clause 0: match sentence endings (.?!) OR clause boundaries (,:;-) OR newlines
                match = re.search(
                    r'(?:([.?!]+)(?:\s+|$)|([,;:\-—]+)(?:\s+|$)|([\r\n]+))',
                    self.buffer[start_idx:],
                )
                if not match:
                    capped = self._drain_capped()
                    if capped:
                        sentences.extend(capped)
                        self.clause_0_emitted = True
                        self.sentence_count += len(capped)
                        continue
                    break

                term = match.group(1) or match.group(2) or match.group(3)
                match_start = start_idx + match.start()
                match_end = start_idx + match.end()
                cand = self.buffer[: match_start + len(term)].strip()
                rest = self.buffer[match_end:]

                # Check abbreviations and decimals for '.'
                if match.group(1) and "." in match.group(1):
                    if re.search(r"\b(Mr|Mrs|Ms|Dr|Prof|Sr|Jr|vs|etc|e\.g|i\.e)\.$", cand, re.IGNORECASE):
                        start_idx = match_end
                        continue
                    if re.search(r"\d+\.$", cand) and re.match(r"^\d+", rest):
                        start_idx = match_end
                        continue

                # Clause boundary punctuation (comma, semicolon, dash, colon)
                if match.group(2):
                    words = cand.split()
                    if len(words) < self.clause_0_min_words:
                        # Not enough words yet for Clause 0 early emit
                        start_idx = match_end
                        continue

                # Valid Clause 0 boundary!
                if cand:
                    units = split_capped_units(cand)
                    sentences.extend(units)
                    self.clause_0_emitted = True
                    self.sentence_count += len(units)
                self.buffer = rest
                start_idx = 0

            else:
                # Subsequent sentences: standard punctuation (.?!) or newlines
                match = re.search(r'(?:([.?!]+)(?:\s+|$)|([\r\n]+))', self.buffer[start_idx:])
                if not match:
                    # Fallback: if buffer is getting very long (> 20 words) with a comma, split to avoid huge chunks
                    comma_match = re.search(r'([,;:\-—]+)(?:\s+|$)', self.buffer[start_idx:])
                    if comma_match:
                        match_start = start_idx + comma_match.start()
                        match_end = start_idx + comma_match.end()
                        cand = self.buffer[: match_start + len(comma_match.group(1))].strip()
                        if len(cand.split()) >= 15:
                            units = split_capped_units(cand)
                            sentences.extend(units)
                            self.sentence_count += len(units)
                            self.buffer = self.buffer[match_end:]
                            start_idx = 0
                            continue
                    capped = self._drain_capped()
                    if capped:
                        sentences.extend(capped)
                        self.sentence_count += len(capped)
                        continue
                    break

                term = match.group(1) or match.group(2)
                match_start = start_idx + match.start()
                match_end = start_idx + match.end()
                cand = self.buffer[: match_start + len(term)].strip()
                rest = self.buffer[match_end:]

                if match.group(1):
                    if re.search(r"\b(Mr|Mrs|Ms|Dr|Prof|Sr|Jr|vs|etc|e\.g|i\.e)\.$", cand, re.IGNORECASE):
                        start_idx = match_end
                        continue
                    if re.search(r"\d+\.$", cand) and re.match(r"^\d+", rest):
                        start_idx = match_end
                        continue

                if cand:
                    units = split_capped_units(cand)
                    sentences.extend(units)
                    self.sentence_count += len(units)
                self.buffer = rest
                start_idx = 0

        return merge_short_units(sentences)

    def flush(self) -> list[str]:
        """Flush and return any remaining text in the buffer as final units."""
        rem = self.buffer.strip()
        self.buffer = ""
        if rem:
            self.clause_0_emitted = True
            units = merge_short_units(split_capped_units(rem))
            self.sentence_count += len(units)
            return units
        return []

    def reset(self) -> None:
        """Reset splitter state."""
        self.buffer = ""
        self.clause_0_emitted = False
        self.sentence_count = 0


# Export alias for drop-in compatibility
SentenceSplitter = ClausePrioritySentenceSplitter


class ParallelStreamingTtsManager:
    """Multi-worker parallel streaming TTS manager with strictly ordered chunk delivery.

    Features:
    - Splits text with Clause 0 First-Sentence Priority (TTFA < 300ms).
    - Dispatches multi-sentence synthesis concurrently across a ThreadPoolExecutor.
    - Yields audio chunks in strictly ordered sequential order (Sentence 0 -> Sentence 1 -> Sentence 2).
    - Instant barge-in / cancellation support via asyncio.Event.
    """

    def __init__(
        self,
        engine: Any = None,
        max_workers: int = 3,
        sample_rate: int = 24000,
    ) -> None:
        self.engine = engine if engine is not None else KokoroTts()
        self.max_workers = max_workers
        self.sample_rate = getattr(self.engine, "sample_rate", sample_rate)
        self.cache_dir = Path(getattr(self.engine, "cache_dir", "data/audio_cache"))
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.executor = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="parallel_tts",
        )
        self.cancelled_futures = 0
        self.last_cancelled_futures = 0

    def synthesize_sentence_pcm(self, text: str, voice: str | None = None, **kwargs: Any) -> bytes:
        """Synthesize a single sentence to raw PCM bytes using the configured engine."""
        clean_text = sanitize_speech_text(text).strip()
        if not clean_text:
            return b""

        # 1. Native synthesize_pcm method
        if hasattr(self.engine, "synthesize_pcm"):
            try:
                synth_pcm = self.engine.synthesize_pcm
                call_kwargs = _accepted_kwargs(synth_pcm, kwargs)
                if voice is not None:
                    if _signature_accepts(synth_pcm, "voice"):
                        call_kwargs.setdefault("voice", voice)
                    elif hasattr(self.engine, "load_style"):
                        call_kwargs.setdefault("style", voice)
                return self.engine.synthesize_pcm(clean_text, **call_kwargs)
            except Exception as exc:  # noqa: BLE001
                logger.warning("engine.synthesize_pcm failed (%s); trying fallback", exc)

        # 2. Legacy synthesize_sentence_pcm method (e.g. StreamingTtsManager)
        if hasattr(self.engine, "synthesize_sentence_pcm"):
            try:
                synth_sentence = self.engine.synthesize_sentence_pcm
                call_kwargs = _accepted_kwargs(synth_sentence, kwargs)
                if _signature_accepts(synth_sentence, "voice"):
                    call_kwargs.setdefault("voice", voice or "en_US-lessac-medium")
                return synth_sentence(clean_text, **call_kwargs)
            except Exception as exc:  # noqa: BLE001
                logger.warning("engine.synthesize_sentence_pcm failed: %s", exc)

        # 3. File-based synthesize method returning WAV path (e.g. PiperTts)
        if hasattr(self.engine, "synthesize"):
            try:
                synth = self.engine.synthesize
                call_kwargs = _accepted_kwargs(synth, kwargs)
                if voice is not None and _signature_accepts(synth, "voice"):
                    call_kwargs["voice"] = voice
                wav_path = synth(clean_text, **call_kwargs)
                with wave.open(str(wav_path), "rb") as wf:
                    frames = wf.readframes(wf.getnframes())
                    # The WAV header is the ground truth for file-based engines
                    # (Piper can be 16k, 22.05k, or a custom rate).
                    self.sample_rate = wf.getframerate()
                    return frames
            except Exception as exc:  # noqa: BLE001
                logger.warning("engine.synthesize failed: %s", exc)

        # Never fabricate silence here: callers must be able to tell that
        # synthesis failed so they never cache a fake engine result.
        return b""

    def cache_path_for(
        self,
        text: str,
        voice: str | dict[str, float] | None = None,
        speed: float = 1.0,
        **kwargs: Any,
    ) -> Path:
        """Return the cache file path this manager would use for the text."""
        clean_text = sanitize_speech_text(text).strip() or "..."
        key = compute_engine_cache_key(self.engine, clean_text, voice, speed, **kwargs)
        return self.cache_dir / f"v{PARALLEL_CACHE_VERSION}-{key}.wav"

    def is_cached(
        self,
        text: str,
        voice: str | dict[str, float] | None = None,
        speed: float = 1.0,
        **kwargs: Any,
    ) -> bool:
        """True when a previous request already wrote this text to the cache."""
        try:
            return self.cache_path_for(text, voice=voice, speed=speed, **kwargs).exists()
        except Exception:  # noqa: BLE001 - probes must never break synthesis
            return False

    def _render_combined_pcm(
        self,
        clean_text: str,
        voice: str | dict[str, float] | None,
        speed: float,
        **kwargs: Any,
    ) -> bytes:
        """Split, synthesize (in parallel when multiple sentences), and join PCM."""
        splitter = ClausePrioritySentenceSplitter()
        sentences = splitter.push(clean_text) + splitter.flush()
        if not sentences:
            sentences = [clean_text]

        if len(sentences) == 1:
            return self.synthesize_sentence_pcm(sentences[0], voice=voice, speed=speed, **kwargs)

        futures = [
            self.executor.submit(
                self.synthesize_sentence_pcm,
                sentence,
                voice=voice,
                speed=speed,
                **kwargs,
            )
            for sentence in sentences
        ]

        pcm_chunks: list[bytes] = []
        pause_bytes = b"\x00\x00" * int(self.sample_rate * 0.04)  # 40ms natural clause pause
        for i, fut in enumerate(futures):
            chunk = fut.result()
            if chunk:
                if i > 0 and pcm_chunks:
                    pcm_chunks.append(pause_bytes)
                pcm_chunks.append(chunk)

        return b"".join(pcm_chunks)

    def synthesize_parallel_pcm(
        self,
        text: str,
        voice: str | dict[str, float] | None = None,
        speed: float = 1.0,
        **kwargs: Any,
    ) -> bytes:
        """Synthesize multi-sentence text and return combined raw PCM bytes.

        The WAV file is still written to the disk cache for future hits, but the
        HTTP layer receives the bytes directly instead of re-reading the file.
        """
        clean_text = sanitize_speech_text(text).strip()
        if not clean_text:
            clean_text = "..."

        cache_key = compute_engine_cache_key(self.engine, clean_text, voice, speed, **kwargs)
        output_file = self.cache_dir / f"v{PARALLEL_CACHE_VERSION}-{cache_key}.wav"
        if output_file.exists():
            try:
                with wave.open(str(output_file), "rb") as wf:
                    self.sample_rate = wf.getframerate()
                    return wf.readframes(wf.getnframes())
            except (wave.Error, OSError):
                pass

        combined_pcm = self._render_combined_pcm(clean_text, voice, speed, **kwargs)
        if not combined_pcm:
            # Never poison the cache with fabricated/silent output.
            logger.warning("Parallel TTS produced no audio; skipping cache write")
            return b""
        write_wav_file(output_file, combined_pcm, sample_rate=self.sample_rate)
        return combined_pcm

    def synthesize_parallel(
        self,
        text: str,
        voice: str | dict[str, float] | None = None,
        speed: float = 1.0,
        **kwargs: Any,
    ) -> str:
        """Synthesize multi-sentence text in parallel, returning the combined WAV path.

        1. Checks full-text SHA-256 disk cache for an instant hit.
        2. Splits text using ClausePrioritySentenceSplitter.
        3. Renders the combined PCM (concurrently when multiple sentences).
        4. Writes the combined WAV file to cache.
        """
        clean_text = sanitize_speech_text(text).strip()
        if not clean_text:
            clean_text = "..."

        cache_key = compute_engine_cache_key(self.engine, clean_text, voice, speed, **kwargs)
        output_file = self.cache_dir / f"v{PARALLEL_CACHE_VERSION}-{cache_key}.wav"
        if output_file.exists():
            logger.debug("synthesize_parallel cache hit for key %s", cache_key)
            return str(output_file)

        combined_pcm = self._render_combined_pcm(clean_text, voice, speed, **kwargs)
        if not combined_pcm:
            logger.warning("Parallel TTS produced no audio; skipping cache write")
            return ""
        write_wav_file(output_file, combined_pcm, sample_rate=self.sample_rate)
        return str(output_file)

    async def stream_text_chunks(
        self,
        text: str,
        voice: str | None = None,
        chunk_size: int = 2048,
        interrupted_event: asyncio.Event | None = None,
        is_disconnected: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[tuple[str, bytes]]:
        """Split text, synthesize concurrently in the thread pool, yield in order.

        The first sentence is submitted (and awaited) on its own; the remaining
        sentences are submitted only after it has produced audio, so later work
        can never delay the first chunk. Yields ``(sentence_text, pcm_chunk)``
        tuples preserving exact sentence order.

        ``is_disconnected`` is an optional awaitable callback (usually
        ``Request.is_disconnected``) checked before and after each sentence. On
        interruption or client disconnect every unfinished future is cancelled.
        """
        splitter = ClausePrioritySentenceSplitter()
        sentences = splitter.push(text) + splitter.flush()

        if not sentences:
            return

        self.last_cancelled_futures = 0
        futures: list[tuple[str, Future[bytes]]] = []

        def submit(sentence: str) -> Future[bytes]:
            fut = self.executor.submit(self.synthesize_sentence_pcm, sentence, voice, **kwargs)
            futures.append((sentence, fut))
            return fut

        async def disconnected() -> bool:
            if is_disconnected is None:
                return False
            try:
                return bool(await is_disconnected())
            except Exception:  # noqa: BLE001 - disconnect probes are best-effort
                return False

        def stopped() -> bool:
            return bool(interrupted_event and interrupted_event.is_set())

        try:
            if stopped() or await disconnected():
                return

            # Priority lane: the first sentence alone, then the rest.
            first_sentence = sentences[0]
            first_future = submit(first_sentence)
            first_pcm = await asyncio.wrap_future(first_future)

            # The first sentence is done; now the rest may run concurrently.
            for sentence in sentences[1:]:
                submit(sentence)

            if stopped() or await disconnected():
                return

            for offset in range(0, len(first_pcm), chunk_size):
                if stopped():
                    return
                yield first_sentence, first_pcm[offset : offset + chunk_size]
                await asyncio.sleep(0)

            for sentence, future in futures[1:]:
                if stopped() or await disconnected():
                    logger.info("Parallel TTS stopped before sentence %r", sentence)
                    return

                pcm_bytes = await asyncio.wrap_future(future)

                if stopped() or await disconnected():
                    return

                for offset in range(0, len(pcm_bytes), chunk_size):
                    if stopped():
                        return
                    yield sentence, pcm_bytes[offset : offset + chunk_size]
                    await asyncio.sleep(0)
        finally:
            cancelled = 0
            for _sentence, future in futures:
                if not future.done():
                    # Running thread-pool work cannot be interrupted, but the
                    # future is abandoned so no audio from it is delivered.
                    future.cancel()
                    cancelled += 1
            self.last_cancelled_futures = cancelled
            self.cancelled_futures += cancelled

    async def stream_tokens(
        self,
        token_iterator: AsyncIterator[str],
        voice: str | None = None,
        chunk_size: int = 2048,
        interrupted_event: asyncio.Event | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[tuple[str, bytes]]:
        """Stream LLM tokens concurrently, yielding chunks in strictly ordered sequence."""
        splitter = ClausePrioritySentenceSplitter()
        queue: asyncio.Queue[tuple[str, Future[bytes]] | None] = asyncio.Queue()
        producer_done = asyncio.Event()

        async def producer() -> None:
            try:
                async for token in token_iterator:
                    if interrupted_event and interrupted_event.is_set():
                        break
                    sentences = splitter.push(token)
                    for s in sentences:
                        fut = self.executor.submit(self.synthesize_sentence_pcm, s, voice, **kwargs)
                        await queue.put((s, fut))

                if not (interrupted_event and interrupted_event.is_set()):
                    flushed = splitter.flush()
                    for s in flushed:
                        fut = self.executor.submit(self.synthesize_sentence_pcm, s, voice, **kwargs)
                        await queue.put((s, fut))
            finally:
                await queue.put(None)
                producer_done.set()

        producer_task = asyncio.create_task(producer())

        try:
            while True:
                if interrupted_event and interrupted_event.is_set():
                    break

                item = await queue.get()
                if item is None:
                    break

                s, fut = item
                if interrupted_event and interrupted_event.is_set():
                    fut.cancel()
                    break

                pcm_bytes = await asyncio.wrap_future(fut)

                if interrupted_event and interrupted_event.is_set():
                    break

                for offset in range(0, len(pcm_bytes), chunk_size):
                    if interrupted_event and interrupted_event.is_set():
                        break
                    chunk = pcm_bytes[offset : offset + chunk_size]
                    yield s, chunk
                    await asyncio.sleep(0)

                queue.task_done()
        finally:
            if not producer_task.done():
                producer_task.cancel()
                try:
                    await producer_task
                except asyncio.CancelledError:
                    pass

    def shutdown(self, wait: bool = False) -> None:
        """Shutdown the internal ThreadPoolExecutor."""
        self.executor.shutdown(wait=wait)


def synthesize_parallel(
    text: str,
    voice: str | dict[str, float] | None = None,
    speed: float = 1.0,
    engine: Any = None,
    **kwargs: Any,
) -> str:
    """Convenience helper to synthesize text using ParallelStreamingTtsManager."""
    manager = ParallelStreamingTtsManager(engine=engine)
    try:
        return manager.synthesize_parallel(text, voice=voice, speed=speed, **kwargs)
    finally:
        manager.shutdown(wait=False)
