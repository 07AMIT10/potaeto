"""Full-Duplex Conversational Voice Engine and Turn-Taking Manager.

Provides:
- TurnTakingController: FSM and overlap classifier (barge-in vs backchannel)
- TruncatedContextLedger: Accurate context truncation on interruption
- DuplexSession: Bidirectional coordinator for continuous audio streaming, STT, and TTS
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import struct
import time
from collections.abc import AsyncIterator, Callable
from enum import Enum
from typing import Any, Literal

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]

from fastapi import WebSocket, WebSocketDisconnect

from app.modules.voice.parallel_tts import (
    ClausePrioritySentenceSplitter,
    ParallelStreamingTtsManager,
)
from app.modules.voice.streaming_stt import StreamingSttManager, StreamingSttSession
from app.modules.voice.streaming_tts import StreamingTtsManager

logger = logging.getLogger(__name__)

BACKCHANNEL_WORDS = frozenset({
    "uh-huh",
    "uh huh",
    "yeah",
    "yep",
    "yes",
    "right",
    "mhm",
    "mm-hmm",
    "mmhmm",
    "cool",
    "ok",
    "okay",
    "got it",
    "sure",
    "hmm",
    "ah",
    "i see",
})


def compute_pcm_rms(pcm_bytes: bytes) -> float:
    """Compute the root mean square (RMS) amplitude of 16-bit little-endian PCM audio."""
    if not pcm_bytes or len(pcm_bytes) < 2:
        return 0.0

    if np is not None:
        count = len(pcm_bytes) // 2
        samples = np.frombuffer(pcm_bytes[: count * 2], dtype=np.int16).astype(np.float32)
        if len(samples) == 0:
            return 0.0
        return float(np.sqrt(np.mean(samples**2)))

    count = len(pcm_bytes) // 2
    fmt = f"<{count}h"
    samples = struct.unpack(fmt, pcm_bytes[: count * 2])
    if not samples:
        return 0.0
    sum_sq = sum(s * s for s in samples)
    return (sum_sq / count) ** 0.5


class TurnState(str, Enum):
    """Conversational turn states for full-duplex interaction."""

    IDLE = "IDLE"
    USER_TALKING = "USER_TALKING"
    PO_TALKING = "PO_TALKING"
    DUAL_TALK = "DUAL_TALK"


class TurnTakingController:
    """FSM and overlap classifier for full-duplex conversational turn-taking.

    States:
      - IDLE: Neither user nor Po is speaking.
      - USER_TALKING: User is speaking, Po is silent/listening.
      - PO_TALKING: Po is speaking/streaming audio, user is silent.
      - DUAL_TALK: Overlap state where user speaks while Po is talking.

    Classifies overlap into:
      - BACKCHANNEL: Short feedback tokens ('uh-huh', 'yeah', 'cool', etc.) or duration < 350ms.
        Po continues speaking smoothly without halting.
      - BARGE_IN: Substantive speech, commands ('wait', 'stop'), or prolonged audio (> 350ms).
        Triggers instant audio halt and LLM context truncation (<30ms).
    """

    def __init__(
        self,
        backchannel_vocab: frozenset[str] | set[str] | None = None,
        backchannel_max_duration_ms: float = 350.0,
    ) -> None:
        self.state: TurnState = TurnState.IDLE
        self.backchannel_vocab: frozenset[str] = (
            frozenset(backchannel_vocab) if backchannel_vocab is not None else BACKCHANNEL_WORDS
        )
        self.backchannel_max_duration_ms = backchannel_max_duration_ms
        self.overlap_start_time: float | None = None
        self.accumulated_overlap_ms: float = 0.0

    def transition_to(self, new_state: TurnState) -> None:
        """Transition controller to a new turn state."""
        if self.state == new_state:
            return
        logger.debug("TurnState transition: %s -> %s", self.state, new_state)
        if new_state == TurnState.DUAL_TALK:
            self.overlap_start_time = time.monotonic()
            self.accumulated_overlap_ms = 0.0
        elif self.state == TurnState.DUAL_TALK and new_state != TurnState.DUAL_TALK:
            self.overlap_start_time = None
            self.accumulated_overlap_ms = 0.0
        self.state = new_state

    def classify_overlap(
        self,
        text: str = "",
        duration_ms: float = 0.0,
    ) -> Literal["BACKCHANNEL", "BARGE_IN"]:
        """Differentiate BACKCHANNEL from BARGE_IN."""
        clean = re.sub(r"[^\w\s-]", "", text.strip().lower())
        words = clean.split()

        if clean:
            # Check if clean text or all individual tokens match backchannel vocab
            if clean in self.backchannel_vocab or (words and all(w in self.backchannel_vocab for w in words)):
                if duration_ms <= 1200.0:  # Allow natural backchannel timing when vocabulary matches
                    return "BACKCHANNEL"
            return "BARGE_IN"

        # If text is not yet resolved, rely on acoustic duration
        if duration_ms < self.backchannel_max_duration_ms:
            return "BACKCHANNEL"

        return "BARGE_IN"

    def on_user_speech_start(self) -> None:
        """Invoked when user speech onset is detected."""
        if self.state == TurnState.PO_TALKING:
            self.transition_to(TurnState.DUAL_TALK)
        elif self.state == TurnState.IDLE:
            self.transition_to(TurnState.USER_TALKING)

    def on_po_speech_start(self) -> None:
        """Invoked when Po begins synthesizing/streaming speech."""
        self.transition_to(TurnState.PO_TALKING)

    def on_po_speech_end(self) -> None:
        """Invoked when Po completes all sentences."""
        if self.state != TurnState.DUAL_TALK:
            self.transition_to(TurnState.IDLE)


class TruncatedContextLedger:
    """Maintains conversation dialogue history with precise barge-in truncation.

    Tracks words and sentences delivered over the audio stream. On barge-in,
    precisely truncates the assistant's turn in conversation context to what
    was spoken before interruption ('... [interrupted]'), ensuring the LLM doesn't
    hallucinate that the user heard the unspoken part.
    """

    def __init__(self) -> None:
        self.history: list[dict[str, Any]] = []
        self._current_assistant_turn: dict[str, Any] | None = None
        self._completed_sentences: list[str] = []
        self._current_sentence: str = ""
        self._current_sentence_bytes_sent: int = 0
        self._current_sentence_total_bytes: int = 0

    def record_user_turn(self, text: str) -> None:
        """Append a user utterance turn to conversation history."""
        self.history.append({"role": "user", "content": text.strip()})

    def start_assistant_turn(self, initial_text: str = "") -> None:
        """Begin a new assistant turn."""
        self._completed_sentences = []
        self._current_sentence = ""
        self._current_sentence_bytes_sent = 0
        self._current_sentence_total_bytes = 0
        self._current_assistant_turn = {
            "role": "assistant",
            "content": initial_text,
            "interrupted": False,
        }
        self.history.append(self._current_assistant_turn)

    def start_sentence(self, sentence_text: str, total_pcm_bytes: int) -> None:
        """Record the start of a synthesized sentence being streamed."""
        self._current_sentence = sentence_text.strip()
        self._current_sentence_total_bytes = max(1, total_pcm_bytes)
        self._current_sentence_bytes_sent = 0

    def record_pcm_chunk(self, chunk_len: int) -> None:
        """Record delivered PCM bytes for the active sentence."""
        self._current_sentence_bytes_sent += chunk_len

    def finish_sentence(self) -> None:
        """Record successful completion of current sentence playback."""
        if self._current_sentence:
            self._completed_sentences.append(self._current_sentence)
        self._current_sentence = ""
        self._current_sentence_bytes_sent = 0
        self._current_sentence_total_bytes = 0

    def finish_assistant_turn(self, full_text: str | None = None) -> str:
        """Finalize assistant turn when all sentences completed normally."""
        if self._current_assistant_turn is None:
            return ""
        if full_text is not None and full_text.strip():
            final_content = full_text.strip()
        elif self._completed_sentences:
            final_content = " ".join(self._completed_sentences).strip()
        else:
            final_content = self._current_assistant_turn.get("content", "").strip()

        self._current_assistant_turn["content"] = final_content
        self._current_assistant_turn["interrupted"] = False
        res = final_content
        self._current_assistant_turn = None
        self._completed_sentences = []
        self._current_sentence = ""
        return res

    def truncate_on_barge_in(self) -> str:
        """Truncate active assistant turn to exactly what was delivered before interruption."""
        if self._current_assistant_turn is None:
            if self.history and self.history[-1].get("role") == "assistant":
                turn = self.history[-1]
                if not turn.get("interrupted"):
                    turn["interrupted"] = True
                    text = turn.get("content", "")
                    turn["content"] = f"{text}... [interrupted]".strip()
                return turn["content"]
            return "... [interrupted]"

        spoken_parts: list[str] = list(self._completed_sentences)

        if self._current_sentence and self._current_sentence_total_bytes > 0:
            ratio = min(1.0, max(0.0, self._current_sentence_bytes_sent / self._current_sentence_total_bytes))
            words = self._current_sentence.split()
            if words:
                words_delivered = int(round(ratio * len(words)))
                if words_delivered > 0:
                    spoken_parts.append(" ".join(words[:words_delivered]))

        if spoken_parts:
            delivered_text = " ".join(spoken_parts).strip()
            truncated = f"{delivered_text}... [interrupted]"
        else:
            truncated = "... [interrupted]"

        self._current_assistant_turn["content"] = truncated
        self._current_assistant_turn["interrupted"] = True
        result = truncated
        self._current_assistant_turn = None
        self._completed_sentences = []
        self._current_sentence = ""
        return result

    def get_history(self) -> list[dict[str, Any]]:
        """Return shallow copy of all conversation turns."""
        return list(self.history)


class DuplexSession:
    """Coordinates bidirectional full-duplex audio, streaming STT, turn-taking, and Piper TTS."""

    def __init__(
        self,
        stt_manager: StreamingSttManager | None = None,
        tts_manager: StreamingTtsManager | ParallelStreamingTtsManager | None = None,
        llm_generate: (
            Callable[[str, list[dict[str, Any]], asyncio.Event], AsyncIterator[str]] | None
        ) = None,
        voice: str = "0.65 * af_bella + 0.35 * af_heart",
        aec_enabled: bool = True,
        silence_energy_threshold: float = 300.0,
        playback_energy_threshold: float = 700.0,
        backchannel_max_duration_ms: float = 350.0,
        engine: str = "kokoro",
        sample_rate: int | None = None,
    ) -> None:
        self.stt_manager = stt_manager or StreamingSttManager()
        self.tts_manager = tts_manager or ParallelStreamingTtsManager()
        self.engine = engine
        self.sample_rate = sample_rate or getattr(self.tts_manager, "sample_rate", 24000)
        self.stt_session: StreamingSttSession = self.stt_manager.create_session()
        self.turn_controller = TurnTakingController(
            backchannel_max_duration_ms=backchannel_max_duration_ms
        )
        self.ledger = TruncatedContextLedger()
        self.llm_generate = llm_generate
        self.voice = voice
        self.aec_enabled = aec_enabled
        self.silence_energy_threshold = silence_energy_threshold
        self.playback_energy_threshold = playback_energy_threshold
        self.backchannel_max_duration_ms = backchannel_max_duration_ms

        self.interrupted_event = asyncio.Event()
        self.active_llm_task: asyncio.Task[None] | None = None
        self.active_tts_task: asyncio.Task[None] | None = None
        self.outbound_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self.is_active = True
        self._overlap_duration_ms = 0.0

    async def send_json(self, payload: dict[str, Any]) -> None:
        """Enqueue a JSON control/event message for outbound delivery."""
        await self.outbound_queue.put(("json", payload))

    async def send_bytes(self, payload: bytes) -> None:
        """Enqueue binary audio PCM chunk for outbound delivery."""
        await self.outbound_queue.put(("bytes", payload))

    def purge_outbound_audio(self) -> int:
        """Purge all pending binary audio chunks from outbound queue immediately."""
        retained: list[tuple[str, Any]] = []
        purged_bytes = 0
        while not self.outbound_queue.empty():
            try:
                item = self.outbound_queue.get_nowait()
                if item[0] == "bytes":
                    purged_bytes += len(item[1])
                else:
                    retained.append(item)
            except asyncio.QueueEmpty:
                break
        for item in retained:
            self.outbound_queue.put_nowait(item)
        return purged_bytes

    async def handle_barge_in(self, reason: str = "barge_in") -> None:
        """Immediately halt Po speech and truncate conversation context."""
        logger.info("Barge-in halt triggered: reason=%s", reason)
        self.interrupted_event.set()

        if self.active_tts_task and not self.active_tts_task.done():
            self.active_tts_task.cancel()
        if self.active_llm_task and not self.active_llm_task.done():
            self.active_llm_task.cancel()

        # Sub-10ms buffer purge
        self.purge_outbound_audio()
        truncated_text = self.ledger.truncate_on_barge_in()

        await self.send_json({
            "type": "barge_in_halt",
            "reason": reason,
        })
        await self.send_json({
            "type": "context_truncated",
            "truncated_text": truncated_text,
            "text": truncated_text,
        })

        self.turn_controller.transition_to(TurnState.USER_TALKING)

    async def handle_user_utterance(self, user_text: str) -> None:
        """Process finalized user text, record in ledger, and initiate Po speech."""
        user_text = user_text.strip()
        if not user_text:
            return

        self.ledger.record_user_turn(user_text)

        self.interrupted_event.clear()
        if self.active_tts_task and not self.active_tts_task.done():
            self.active_tts_task.cancel()
        if self.active_llm_task and not self.active_llm_task.done():
            self.active_llm_task.cancel()

        self.turn_controller.on_po_speech_start()
        self.active_tts_task = asyncio.create_task(self._synthesize_and_stream_response(user_text))

    async def _default_llm_generate(self, user_prompt: str) -> AsyncIterator[str]:
        """Default conversational generator for offline/test environments."""
        response = (
            f"Po received: {user_prompt}. "
            "We can build a real-time duplex service with instant barge-in. "
            "Simultaneous talking and listening is now enabled."
        )
        for word in response.split(" "):
            if self.interrupted_event.is_set():
                break
            yield word + " "
            await asyncio.sleep(0.01)

    async def _stream_one_sentence(self, sentence: str, sentence_index: int) -> None:
        """Synthesize and stream a single sentence to raw PCM frames."""
        if self.interrupted_event.is_set() or not sentence.strip():
            return

        await self.send_json({
            "type": "po_speaking_start",
            "sentence_index": sentence_index,
            "text": sentence,
            "sample_rate": self.sample_rate,
        })

        pcm_bytes = await asyncio.to_thread(
            self.tts_manager.synthesize_sentence_pcm,
            sentence,
            self.voice,
        )

        if self.interrupted_event.is_set():
            return

        self.ledger.start_sentence(sentence, len(pcm_bytes))

        chunk_size = 2048
        for offset in range(0, len(pcm_bytes), chunk_size):
            if self.interrupted_event.is_set():
                break
            chunk = pcm_bytes[offset : offset + chunk_size]
            await self.send_bytes(chunk)
            self.ledger.record_pcm_chunk(len(chunk))
            await asyncio.sleep(0.002)

        if self.interrupted_event.is_set():
            return

        self.ledger.finish_sentence()
        await self.send_json({
            "type": "po_speaking_end",
            "sentence_index": sentence_index,
        })

    async def _synthesize_and_stream_response(self, user_prompt: str) -> None:
        """Stream sentence-clause TTS from LLM response tokens with Clause 0 priority."""
        try:
            self.ledger.start_assistant_turn()
            splitter = ClausePrioritySentenceSplitter()
            sentence_index = 0

            llm_iter = (
                self.llm_generate(user_prompt, self.ledger.get_history(), self.interrupted_event)
                if self.llm_generate is not None
                else self._default_llm_generate(user_prompt)
            )

            async for token in llm_iter:
                if self.interrupted_event.is_set():
                    break
                completed_sentences = splitter.push(token)
                for sentence in completed_sentences:
                    if self.interrupted_event.is_set():
                        break
                    await self._stream_one_sentence(sentence, sentence_index)
                    sentence_index += 1

            if not self.interrupted_event.is_set():
                remaining_sentences = splitter.flush()
                for sentence in remaining_sentences:
                    if self.interrupted_event.is_set():
                        break
                    await self._stream_one_sentence(sentence, sentence_index)
                    sentence_index += 1

            if not self.interrupted_event.is_set():
                self.ledger.finish_assistant_turn()
                self.turn_controller.on_po_speech_end()
        except asyncio.CancelledError:
            logger.debug("TTS stream response cancelled")
        except (RuntimeError, OSError) as exc:
            logger.warning("Error in _synthesize_and_stream_response: %s", exc)

    async def process_client_bytes(self, pcm_bytes: bytes) -> None:
        """Process incoming 16kHz 16-bit mono PCM bytes from client microphone."""
        if not pcm_bytes:
            return

        rms = compute_pcm_rms(pcm_bytes)
        chunk_duration_ms = (len(pcm_bytes) / 32000.0) * 1000.0

        speech_threshold = (
            self.playback_energy_threshold
            if self.turn_controller.state in (TurnState.PO_TALKING, TurnState.DUAL_TALK)
            else self.silence_energy_threshold
        )
        is_speech = rms >= speech_threshold

        if is_speech:
            if self.turn_controller.state == TurnState.PO_TALKING:
                self.turn_controller.on_user_speech_start()
                self._overlap_duration_ms = 0.0

            if self.turn_controller.state == TurnState.DUAL_TALK:
                self._overlap_duration_ms += chunk_duration_ms
                if self._overlap_duration_ms >= self.backchannel_max_duration_ms:
                    logger.info("Prolonged overlap (>%.0fms) -> barge-in", self._overlap_duration_ms)
                    await self.handle_barge_in(reason="barge_in_prolonged_audio")
            elif self.turn_controller.state == TurnState.IDLE:
                self.turn_controller.on_user_speech_start()

        events = self.stt_session.process_chunk(pcm_bytes)
        for ev in events:
            ev_type = ev.get("type")
            ev_text = ev.get("text", "")
            if ev_type == "partial":
                if self.turn_controller.state == TurnState.DUAL_TALK:
                    decision = self.turn_controller.classify_overlap(
                        text=ev_text,
                        duration_ms=self._overlap_duration_ms,
                    )
                    if decision == "BACKCHANNEL":
                        logger.info("Backchannel classified during Po speech: '%s'", ev_text)
                        self.turn_controller.transition_to(TurnState.PO_TALKING)
                        self._overlap_duration_ms = 0.0
                        await self.send_json({
                            "type": "backchannel_detected",
                            "text": ev_text,
                            "duration_ms": self._overlap_duration_ms,
                        })
                    else:
                        logger.info("Barge-in speech classified during Po speech: '%s'", ev_text)
                        await self.handle_barge_in(reason="barge_in_speech")
                        await self.send_json({
                            "type": "transcript_partial",
                            "text": ev_text,
                        })
                else:
                    await self.send_json({
                        "type": "transcript_partial",
                        "text": ev_text,
                    })

            elif ev_type == "final":
                await self.send_json({
                    "type": "transcript_final",
                    "text": ev_text,
                })
                await self.handle_user_utterance(ev_text)

    async def process_client_text(self, text_msg: str) -> None:
        """Process incoming JSON text message from client."""
        try:
            payload = json.loads(text_msg)
        except json.JSONDecodeError:
            payload = {"type": text_msg}

        msg_type = payload.get("type", "")

        if msg_type == "config":
            if "voice" in payload:
                self.voice = payload["voice"]
            if "engine" in payload:
                self.engine = payload["engine"]
            if "sample_rate" in payload:
                self.sample_rate = int(payload["sample_rate"])
            if "aec_enabled" in payload:
                self.aec_enabled = bool(payload["aec_enabled"])

        elif msg_type == "user_touch_interrupt":
            logger.info("User touch interrupt received from client")
            await self.handle_barge_in(reason="user_touch")

        elif msg_type == "prompt":
            prompt_text = payload.get("text", "")
            if prompt_text:
                await self.handle_user_utterance(prompt_text)

        elif msg_type in ("flush", "eof"):
            events = self.stt_session.finish()
            for ev in events:
                if ev.get("type") == "final":
                    await self.send_json({"type": "transcript_final", "text": ev["text"]})
                    await self.handle_user_utterance(ev["text"])

        elif msg_type == "reset":
            self.stt_session.reset()
            await self.send_json({"type": "reset_ack"})

        elif msg_type == "ping":
            await self.send_json({"type": "pong"})

    async def run(self, websocket: WebSocket) -> None:
        """Run bidirectional full-duplex session loop with client WebSocket."""
        self.is_active = True

        async def send_loop() -> None:
            try:
                while self.is_active:
                    kind, payload = await self.outbound_queue.get()
                    if kind == "close":
                        break
                    if kind == "bytes":
                        await websocket.send_bytes(payload)
                    elif kind == "json":
                        await websocket.send_json(payload)
                    self.outbound_queue.task_done()
            except (WebSocketDisconnect, asyncio.CancelledError):
                pass
            except (RuntimeError, OSError) as exc:
                logger.debug("Duplex send_loop exited: %s", exc)

        async def receive_loop() -> None:
            try:
                while self.is_active:
                    msg = await websocket.receive()
                    if msg.get("type") == "websocket.disconnect":
                        break
                    if msg.get("bytes"):
                        await self.process_client_bytes(msg["bytes"])
                    elif msg.get("text"):
                        await self.process_client_text(msg["text"])
            except (WebSocketDisconnect, asyncio.CancelledError):
                pass
            except (RuntimeError, OSError) as exc:
                logger.debug("Duplex receive_loop exited: %s", exc)
            finally:
                self.is_active = False

        send_task = asyncio.create_task(send_loop())
        recv_task = asyncio.create_task(receive_loop())

        try:
            await recv_task
        finally:
            self.is_active = False
            await self.close()
            send_task.cancel()
            try:
                await send_task
            except asyncio.CancelledError:
                pass

    async def close(self) -> None:
        """Clean up active tasks and resources."""
        self.is_active = False
        self.interrupted_event.set()
        if self.active_tts_task and not self.active_tts_task.done():
            self.active_tts_task.cancel()
        if self.active_llm_task and not self.active_llm_task.done():
            self.active_llm_task.cancel()
        await self.outbound_queue.put(("close", None))
