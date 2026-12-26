"""Voice subsystem API endpoints for Kokoro-82M, SuperTonic 3, Piper TTS, Whisper STT, and Streaming/Duplex Voice."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import tempfile
import time
import wave
from pathlib import Path
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import (
    FileResponse,  # noqa: F401 - monkeypatched by tests to prove the route never uses it
    StreamingResponse,
)
from pydantic import BaseModel, Field

from app.auth.voice import (
    MAX_SYNTH_TEXT_CHARS,
    accept_voice_websocket,
    require_voice_http_device,
    require_voice_ws_device,
)
from app.modules.voice.duplex import DuplexSession
from app.modules.voice.kokoro_tts import (
    DEFAULT_VOICE,
    KokoroTts,
    accepts_opus,
    encode_opus,
    log_engine_report,
    wav_bytes,
    write_wav_file,
)
from app.modules.voice.parallel_tts import (
    ClausePrioritySentenceSplitter,
    ParallelStreamingTtsManager,
    compute_engine_cache_key,
)
from app.modules.voice.streaming_stt import StreamingSttManager
from app.modules.voice.streaming_tts import StreamingTtsManager
from app.modules.voice.stt import WhisperStt
from app.modules.voice.supertonic_tts import SuperTonicTts
from app.modules.voice.tts import (
    PIPER_SAMPLE_RATE,
    PiperTts,
    sanitize_speech_text,
    wav_sample_rate,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/voice", tags=["voice"])


class SynthesizeRequest(BaseModel):
    """Payload for text-to-speech synthesis."""

    text: str = Field(
        min_length=1,
        max_length=MAX_SYNTH_TEXT_CHARS,
        description="Text to synthesize to speech",
    )
    voice: str | None = Field(default=None, description="Voice identifier or blend formula")
    engine: str | None = Field(default=None, description="Voice engine: 'kokoro', 'supertonic', or 'piper'")
    steps: int | None = Field(default=None, description="Steps for SuperTonic (2 for fast, 5 for quality)")
    speed: float | None = Field(default=1.0, description="Speech rate multiplier")
    parallel: bool = Field(default=True, description="Enable parallel multi-sentence synthesis")


_tts: PiperTts | None = None
_kokoro_tts: KokoroTts | None = None
_supertonic_tts: SuperTonicTts | None = None
_parallel_managers: dict[str, ParallelStreamingTtsManager] = {}
_stt: WhisperStt | None = None
_stt_manager: StreamingSttManager | None = None
_tts_manager: StreamingTtsManager | ParallelStreamingTtsManager | None = None
_duplex_session_factory: Any = None


def get_tts() -> PiperTts:
    """Get or instantiate the Piper TTS runner."""
    global _tts
    if _tts is None:
        model_path = os.getenv("POTAETO_PIPER_MODEL", "models/en_US-lessac-medium.onnx")
        cache_dir = os.getenv("POTAETO_AUDIO_CACHE_DIR", "data/audio_cache")
        _tts = PiperTts(model_path=model_path, cache_dir=cache_dir)
    return _tts


def get_kokoro_tts() -> KokoroTts:
    """Get or instantiate the Kokoro-82M TTS runner."""
    global _kokoro_tts
    if _kokoro_tts is None:
        model_path = os.getenv("POTAETO_KOKORO_MODEL", "models/kokoro-v1.0.onnx")
        voices_path = os.getenv("POTAETO_KOKORO_VOICES", "models/voices-v1.0.bin")
        cache_dir = os.getenv("POTAETO_AUDIO_CACHE_DIR", "data/audio_cache")
        _kokoro_tts = KokoroTts(model_path=model_path, voices_path=voices_path, cache_dir=cache_dir)
    return _kokoro_tts


def get_supertonic_tts() -> SuperTonicTts:
    """Get or instantiate the SuperTonic 3 TTS runner."""
    global _supertonic_tts
    if _supertonic_tts is None:
        model_path = os.getenv("POTAETO_SUPERTONIC_MODEL", "models/supertonic-v3.onnx")
        cache_dir = os.getenv("POTAETO_AUDIO_CACHE_DIR", "data/audio_cache")
        _supertonic_tts = SuperTonicTts(model_path=model_path, cache_dir=cache_dir)
    return _supertonic_tts


def get_parallel_tts_manager(engine: str = "kokoro") -> ParallelStreamingTtsManager:
    """Get or instantiate a ParallelStreamingTtsManager for the given engine."""
    engine_key = engine.lower()
    if engine_key not in _parallel_managers:
        if engine_key == "supertonic":
            selected_engine: Any = get_supertonic_tts()
        elif engine_key == "piper":
            selected_engine = get_tts()
        else:
            selected_engine = get_kokoro_tts()
        _parallel_managers[engine_key] = ParallelStreamingTtsManager(engine=selected_engine)
    return _parallel_managers[engine_key]


def get_stt() -> WhisperStt:
    """Get or instantiate the Whisper STT runner."""
    global _stt
    if _stt is None:
        model_path = os.getenv("POTAETO_WHISPER_MODEL", "models/ggml-base.en.bin")
        _stt = WhisperStt(model_path=model_path)
    return _stt


def get_streaming_stt_manager() -> StreamingSttManager:
    """Get or instantiate the Streaming STT manager."""
    global _stt_manager
    if _stt_manager is None:
        _stt_manager = StreamingSttManager(fallback_stt_runner=get_stt())
    return _stt_manager


def get_streaming_tts_manager() -> StreamingTtsManager | ParallelStreamingTtsManager:
    """Get or instantiate the Streaming TTS manager (defaults to Parallel Kokoro-82M)."""
    global _tts_manager
    if _tts_manager is None:
        _tts_manager = ParallelStreamingTtsManager(engine=get_kokoro_tts())
    return _tts_manager


def resolve_engine(request: SynthesizeRequest, fallback_manager: Any = None) -> tuple[str, str, str]:
    """Resolve (engine_name, voice, sample_rate_str) based on request and environment."""
    voice = request.voice
    engine = request.engine

    if engine and engine.lower() in ("kokoro", "supertonic", "piper"):
        engine_name = engine.lower()
    elif voice and (voice.startswith("en_US-") or "lessac" in voice) or fallback_manager is not None and isinstance(fallback_manager, StreamingTtsManager):
        engine_name = "piper"
    elif os.getenv("POTAETO_DEFAULT_TTS_ENGINE"):
        engine_name = os.getenv("POTAETO_DEFAULT_TTS_ENGINE", "kokoro").lower()
    else:
        engine_name = "kokoro"

    if engine_name == "piper":
        resolved_voice = voice or "en_US-lessac-medium"
        sample_rate = str(PIPER_SAMPLE_RATE)
    elif engine_name == "supertonic":
        resolved_voice = voice or "default"
        sample_rate = "24000"
    else:
        engine_name = "kokoro"
        resolved_voice = voice or DEFAULT_VOICE
        sample_rate = "24000"

    return engine_name, resolved_voice, sample_rate


def _manager_engine(manager: Any) -> Any:
    """Return the concrete synthesis engine behind a streaming manager, if any."""
    if manager is None:
        return None
    return getattr(manager, "engine", None) or getattr(manager, "tts", None)


def _engine_label(engine_name: str, engine_obj: Any) -> str:
    """Human-readable identity of the engine that actually synthesizes.

    Kokoro reports ``fallback`` when neither the ONNX model nor Piper is
    available, so the ``X-TTS-Engine`` header never claims a real model when
    the caller is about to hear the synthetic tone.
    """
    identity = getattr(engine_obj, "engine_name", None)
    if isinstance(identity, str) and identity in {"kokoro", "piper", "supertonic", "fallback"}:
        return identity
    if engine_obj is None:
        return "fallback"
    if engine_name in {"kokoro", "piper", "supertonic"}:
        return engine_name
    return "fallback"


def _engine_cache_path(
    engine_obj: Any,
    text: str,
    voice: str | None,
    speed: float,
    steps: int,
) -> Path | None:
    """Return the engine's disk-cache path for this request (best-effort)."""
    try:
        clean_text = sanitize_speech_text(text).strip() or "..."
        key = compute_engine_cache_key(engine_obj, clean_text, voice, speed, steps=steps)
        cache_dir = Path(getattr(engine_obj, "cache_dir", "data/audio_cache"))
        return cache_dir / f"{key}.wav"
    except Exception:  # noqa: BLE001 - instrumentation must never break a request
        return None


def _engine_cache_hit(
    engine_obj: Any,
    text: str,
    voice: str | None,
    speed: float,
    steps: int,
) -> bool:
    """Check the engine's disk cache before synthesizing (best-effort)."""
    path = _engine_cache_path(engine_obj, text, voice, speed, steps)
    return bool(path and path.exists())


def _wav_bytes_from_path(path: str | Path) -> bytes:
    """Read a synthesized WAV and return equivalent in-memory WAV bytes."""
    try:
        with wave.open(str(path), "rb") as wf:
            frames = wf.readframes(wf.getnframes())
            return wav_bytes(frames, sample_rate=wf.getframerate())
    except (wave.Error, OSError):
        return Path(path).read_bytes()


def _tts_response_headers(
    engine_obj: Any,
    engine_label: str,
    text: str,
    cache_hit: bool,
    synth_ms: float,
) -> dict[str, str]:
    """Build cache/timing/engine headers shared by the synth and stream routes."""
    words = len(sanitize_speech_text(text).split())
    return {
        "Server-Timing": f"synth;dur={synth_ms:.1f}",
        "X-TTS-Engine": engine_label,
        "X-TTS-Cache": "hit" if cache_hit else "miss",
        "X-TTS-Words": str(words),
        "X-TTS-Model-Loaded": "1" if getattr(engine_obj, "model_loaded", False) else "0",
    }


def log_tts_engine_report() -> None:
    """Log the active TTS engine identity at startup (never logs user text)."""
    log_engine_report(get_kokoro_tts())


def prewarm_tts() -> float:
    """Synthesize a one-word warm-up so the first real request is warm.

    Returns the warm-up duration in milliseconds. Failures are logged and
    swallowed: a broken engine must not block startup.
    """
    started = time.perf_counter()
    try:
        engine = get_kokoro_tts()
        engine.synthesize_pcm("Warm up.", voice=None, speed=1.0, use_cache=False)
    except Exception as exc:  # noqa: BLE001 - startup must survive engine failure
        logger.warning("TTS pre-warm failed: %s", exc)
        return 0.0
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    logger.info("TTS pre-warm complete in %.1fms", elapsed_ms)
    return elapsed_ms


@router.post("/synthesize", dependencies=[Depends(require_voice_http_device)])
def synthesize(request: SynthesizeRequest, http_request: Request) -> Response:
    """Synthesize text to speech using Kokoro, SuperTonic, or Piper TTS with SHA-256 hash caching and parallel sentence synthesis."""
    started = time.perf_counter()
    engine_name, voice, sample_rate = resolve_engine(request, fallback_manager=_tts_manager)
    speed = request.speed or 1.0
    steps = request.steps if request.steps is not None else 2
    use_parallel = request.parallel is not False
    cache_key: str | None = None
    pcm: bytes | None = None

    if use_parallel:
        parallel_mgr = get_parallel_tts_manager(engine=engine_name)
        engine_obj: Any = parallel_mgr.engine
        cache_path = parallel_mgr.cache_path_for(request.text, voice=voice, speed=speed, steps=steps)
        cache_hit = cache_path.exists()
        cache_key = cache_path.stem
        if engine_name == "supertonic":
            pcm = parallel_mgr.synthesize_parallel_pcm(
                request.text, voice=voice, speed=speed, steps=steps
            )
        else:
            pcm = parallel_mgr.synthesize_parallel_pcm(request.text, voice=voice, speed=speed)
        if pcm:
            # The manager learns the real rate from the engine/WAV header.
            sample_rate = str(parallel_mgr.sample_rate)
            content = wav_bytes(pcm, sample_rate=int(sample_rate))
        else:
            # The engine produced nothing; degrade to the direct path instead
            # of returning (or caching) an empty/silent result.
            logger.warning(
                "Parallel TTS produced no audio for engine %s; using direct synthesis", engine_name
            )
            use_parallel = False

    if not use_parallel and engine_name == "piper":
        engine_obj = get_tts()
        cache_hit = _engine_cache_hit(engine_obj, request.text, voice, speed, steps)
        wav_path = engine_obj.synthesize(request.text, voice=voice)
        cache_key = Path(wav_path).stem
        observed_rate = wav_sample_rate(wav_path)
        if observed_rate:
            sample_rate = str(observed_rate)
        content = _wav_bytes_from_path(wav_path)
    elif not use_parallel and engine_name == "supertonic":
        engine_obj = get_supertonic_tts()
        cache_path = _engine_cache_path(engine_obj, request.text, voice, speed, steps)
        cache_hit = bool(cache_path and cache_path.exists())
        if cache_path is not None:
            cache_key = cache_path.stem
        pcm = engine_obj.synthesize_pcm(
            request.text, style=voice, steps=steps, speed=speed, use_cache=True
        )
        if cache_path is not None and not cache_hit and pcm:
            write_wav_file(cache_path, pcm, sample_rate=engine_obj.sample_rate)
        sample_rate = str(engine_obj.sample_rate)
        content = wav_bytes(pcm, sample_rate=int(sample_rate))
    elif not use_parallel:
        engine_obj = get_kokoro_tts()
        cache_path = _engine_cache_path(engine_obj, request.text, voice, speed, steps)
        cache_hit = bool(cache_path and cache_path.exists())
        if cache_path is not None:
            cache_key = cache_path.stem
        pcm = engine_obj.synthesize_pcm(request.text, voice=voice, speed=speed, use_cache=True)
        if cache_path is not None and not cache_hit and pcm:
            write_wav_file(cache_path, pcm, sample_rate=engine_obj.sample_rate)
        sample_rate = str(engine_obj.sample_rate)
        content = wav_bytes(pcm, sample_rate=int(sample_rate))

    synth_ms = (time.perf_counter() - started) * 1000.0
    headers = {
        "X-Audio-Rate": sample_rate,
        "X-Audio-Channels": "1",
        "X-Audio-Format": "s16le",
    }
    headers.update(
        _tts_response_headers(
            engine_obj,
            _engine_label(engine_name, engine_obj),
            request.text,
            cache_hit,
            synth_ms,
        )
    )
    if cache_key:
        headers["ETag"] = f'W/"{cache_key}"'
    else:  # pragma: no cover - defensive fallback
        headers["ETag"] = f'W/"{hashlib.sha256(content).hexdigest()}"'
    headers["Cache-Control"] = "private, max-age=86400"

    # Optional wire compression: only when the client asks for Ogg/Opus and the
    # host has ffmpeg with libopus. WAV remains the guaranteed fallback.
    media_type = "audio/wav"
    response_body = content
    wire = "wav"
    if accepts_opus(http_request.headers.get("accept")):
        encoded = encode_opus(content)
        if encoded is not None:
            response_body = encoded
            media_type = "audio/ogg"
            wire = "opus"
    headers["X-TTS-Wire"] = wire

    return Response(content=response_body, media_type=media_type, headers=headers)


@router.post("/transcribe", dependencies=[Depends(require_voice_http_device)])
async def transcribe(
    request: Request,
    response: Response,
    file: Annotated[UploadFile | None, File()] = None,
    audio: Annotated[UploadFile | None, File()] = None,
) -> dict[str, str]:
    """Transcribe an uploaded audio file using Whisper STT."""
    upload = file or audio
    if upload is None:
        raise HTTPException(status_code=400, detail="Missing audio file upload")

    limit = int(request.app.state.settings.voice_max_upload_bytes)
    content = await upload.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(status_code=413, detail="audio upload exceeds limit")

    suffix = Path(upload.filename or "audio.wav").suffix or ".wav"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp_path = Path(tmp.name)
        tmp.write(content)

    response.headers["Cache-Control"] = "no-store"
    try:
        stt = get_stt()
        text = stt.transcribe(str(tmp_path))
        return {"text": text}
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


@router.websocket("/stream/stt", dependencies=[Depends(require_voice_ws_device)])
async def websocket_stt_stream(websocket: WebSocket) -> None:
    """Streaming STT WebSocket endpoint accepting 16kHz 16-bit PCM audio chunks."""
    await accept_voice_websocket(websocket)
    stt_manager = get_streaming_stt_manager()
    session = stt_manager.create_session()

    try:
        while True:
            message = await websocket.receive()
            if message.get("bytes"):
                events = session.process_chunk(message["bytes"])
                for ev in events:
                    await websocket.send_json(ev)
            elif message.get("text"):
                try:
                    payload = json.loads(message["text"])
                except json.JSONDecodeError:
                    payload = {"type": message["text"]}

                msg_type = payload.get("type", "")
                if msg_type in ("flush", "eof"):
                    events = session.finish()
                    for ev in events:
                        await websocket.send_json(ev)
                elif msg_type == "reset":
                    session.reset()
                    await websocket.send_json({"type": "reset_ack"})
    except WebSocketDisconnect:
        logger.debug("STT client disconnected from websocket")
    except (RuntimeError, OSError) as exc:
        logger.warning("Error in STT websocket stream: %s", exc)
        try:
            await websocket.send_json({"type": "error", "error": str(exc)})
        except (WebSocketDisconnect, OSError) as send_err:
            logger.debug("Could not send STT error frame: %s", send_err)


@router.websocket("/stream/tts", dependencies=[Depends(require_voice_ws_device)])
async def websocket_tts_stream(websocket: WebSocket) -> None:
    """Streaming TTS WebSocket endpoint with Clause 0 Priority and barge-in support."""
    await accept_voice_websocket(websocket)
    splitter = ClausePrioritySentenceSplitter()
    interrupted_event = asyncio.Event()
    sentence_idx = 0
    active_worker_task: asyncio.Task[None] | None = None
    engine_name = "kokoro"
    voice = DEFAULT_VOICE

    async def synthesize_and_stream(sentences: list[str]) -> None:
        nonlocal sentence_idx
        try:
            manager = get_streaming_tts_manager()
            for s in sentences:
                if interrupted_event.is_set():
                    break
                await websocket.send_json({
                    "type": "sentence_start",
                    "sentence_index": sentence_idx,
                    "text": s,
                })
                pcm_bytes = await asyncio.to_thread(manager.synthesize_sentence_pcm, s, voice)
                if interrupted_event.is_set():
                    break

                chunk_size = 2048
                for offset in range(0, len(pcm_bytes), chunk_size):
                    if interrupted_event.is_set():
                        break
                    chunk = pcm_bytes[offset : offset + chunk_size]
                    await websocket.send_bytes(chunk)
                    await asyncio.sleep(0)

                if interrupted_event.is_set():
                    break

                await websocket.send_json({
                    "type": "sentence_end",
                    "sentence_index": sentence_idx,
                })
                sentence_idx += 1
        except asyncio.CancelledError:
            pass
        except (RuntimeError, OSError) as exc:
            logger.warning("Error during sentence streaming: %s", exc)

    try:
        while True:
            message = await websocket.receive()
            if message.get("text"):
                try:
                    payload = json.loads(message["text"])
                except json.JSONDecodeError:
                    payload = {"type": "prompt", "text": message["text"]}

                msg_type = payload.get("type", "prompt")
                if payload.get("engine"):
                    engine_name = payload["engine"]
                    voice = DEFAULT_VOICE if engine_name == "kokoro" else (payload.get("voice") or "en_US-lessac-medium")
                if payload.get("voice"):
                    voice = payload["voice"]

                if msg_type == "barge_in":
                    logger.info("Received barge_in from client: interrupting TTS playback")
                    interrupted_event.set()
                    if active_worker_task and not active_worker_task.done():
                        active_worker_task.cancel()
                        try:
                            await active_worker_task
                        except (asyncio.CancelledError, OSError, RuntimeError) as task_err:
                            logger.debug("Active worker cancelled: %s", task_err)
                    splitter.reset()
                    await websocket.send_json({"type": "interrupted"})
                    interrupted_event.clear()

                elif msg_type == "prompt":
                    if active_worker_task and not active_worker_task.done():
                        interrupted_event.set()
                        active_worker_task.cancel()
                        try:
                            await active_worker_task
                        except (asyncio.CancelledError, OSError, RuntimeError) as task_err:
                            logger.debug("Previous worker cancelled: %s", task_err)
                        interrupted_event.clear()

                    prompt_text = payload.get("text", "")
                    sentences = splitter.push(prompt_text) + splitter.flush()
                    active_worker_task = asyncio.create_task(synthesize_and_stream(sentences))
                    await active_worker_task
                    if not interrupted_event.is_set():
                        await websocket.send_json({"type": "done"})

                elif msg_type == "text":
                    chunk_text = payload.get("text", "")
                    sentences = splitter.push(chunk_text)
                    if sentences:
                        active_worker_task = asyncio.create_task(synthesize_and_stream(sentences))
                        await active_worker_task

                elif msg_type == "flush":
                    sentences = splitter.flush()
                    if sentences:
                        active_worker_task = asyncio.create_task(synthesize_and_stream(sentences))
                        await active_worker_task
                    if not interrupted_event.is_set():
                        await websocket.send_json({"type": "done"})

    except WebSocketDisconnect:
        logger.debug("TTS client disconnected from websocket")
    except (RuntimeError, OSError) as exc:
        logger.warning("Error in TTS websocket stream: %s", exc)
    finally:
        if active_worker_task and not active_worker_task.done():
            active_worker_task.cancel()


@router.post("/stream/tts", dependencies=[Depends(require_voice_http_device)])
async def stream_tts_post(request: SynthesizeRequest, http_request: Request) -> StreamingResponse:
    """Sentence-streaming HTTP endpoint yielding raw PCM audio chunks."""
    setup_started = time.perf_counter()
    engine_name, voice, sample_rate = resolve_engine(request, fallback_manager=_tts_manager)
    request_id = http_request.headers.get("X-Request-Id")

    if engine_name == "piper":
        # Piper streams through its own manager; never reuse a Kokoro manager
        # and mislabel the audio. Tests may inject a legacy Piper manager.
        manager: Any = (
            _tts_manager
            if isinstance(_tts_manager, StreamingTtsManager)
            else get_parallel_tts_manager(engine="piper")
        )
    elif engine_name == "kokoro":
        manager = get_parallel_tts_manager(engine="kokoro")
    elif engine_name == "supertonic":
        manager = get_parallel_tts_manager(engine="supertonic")
    else:
        manager = get_streaming_tts_manager()

    # Header time is before synthesis, so take the rate from the engine object
    # (Piper resolves it from its model config or a previously written WAV).
    engine_rate = getattr(_manager_engine(manager), "sample_rate", None)
    if isinstance(engine_rate, int) and engine_rate > 0:
        sample_rate = str(engine_rate)

    speed = request.speed if request.speed is not None else 1.0

    async def pcm_generator():
        stream_kwargs: dict[str, Any] = {"voice": voice}
        if isinstance(manager, ParallelStreamingTtsManager):
            stream_kwargs["is_disconnected"] = http_request.is_disconnected
            stream_kwargs["speed"] = speed
        try:
            async for _sentence, chunk in manager.stream_text_chunks(request.text, **stream_kwargs):
                yield chunk
        finally:
            if request_id:
                logger.debug("stream/tts request %s closed", request_id)

    headers = {
        "X-Audio-Rate": str(sample_rate),
        "X-Audio-Channels": "1",
        "X-Audio-Format": "s16le",
        "X-TTS-Engine": _engine_label(engine_name, _manager_engine(manager)),
        "Server-Timing": f"tts_setup;dur={(time.perf_counter() - setup_started) * 1000.0:.1f}",
        "Cache-Control": "private",
    }
    if request_id:
        headers["X-Request-Id"] = request_id

    return StreamingResponse(
        pcm_generator(),
        media_type="audio/pcm",
        headers=headers,
    )


@router.websocket("/duplex", dependencies=[Depends(require_voice_ws_device)])
async def websocket_duplex_stream(websocket: WebSocket) -> None:
    """Full-Duplex Conversational Voice WebSocket endpoint.

    Bidirectional audio/control connection supporting:
    - 16kHz 16-bit mono PCM input streaming
    - Real-time STT (Sherpa Zipformer / Whisper fallback)
    - Sub-30ms Barge-In interruption handling
    - Backchannel classification ("uh-huh", "yeah" -> nod, don't halt)
    - Truncated conversation context ledger
    - Downstream parallel sentence-streamed 24kHz Kokoro/SuperTonic TTS PCM chunks
    """
    await accept_voice_websocket(websocket)
    stt_manager = get_streaming_stt_manager()
    tts_manager = get_streaming_tts_manager()

    if _duplex_session_factory is not None:
        session = _duplex_session_factory(stt_manager=stt_manager, tts_manager=tts_manager)
    else:
        session = DuplexSession(
            stt_manager=stt_manager,
            tts_manager=tts_manager,
        )

    await session.run(websocket)
