"""Unit and integration tests for Full-Duplex Voice subsystem:

- TurnTakingController (States, Overlap classifier: Barge-in vs Backchannel)
- TruncatedContextLedger (Spoken delivery tracking, text truncation)
- DuplexSession (Bidirectional stream coordinator, buffer purge)
- WebSocket /v1/voice/duplex (Lifecycle, barge-in cutoff, backchannel tolerance)
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.modules.voice.duplex import (
    DuplexSession,
    TruncatedContextLedger,
    TurnState,
    TurnTakingController,
    compute_pcm_rms,
)
from app.modules.voice.kokoro_tts import KokoroTts
from app.modules.voice.parallel_tts import ParallelStreamingTtsManager
from app.modules.voice.streaming_tts import StreamingTtsManager
from app.modules.voice.tts import PiperTts
from fastapi.testclient import TestClient

# ---------------------------------------------------------------------------
# 1. TruncatedContextLedger Tests
# ---------------------------------------------------------------------------


def test_truncated_context_ledger_clips_text_on_interruption() -> None:
    ledger = TruncatedContextLedger()

    # User starts dialogue
    ledger.record_user_turn("What should we build today?")
    history = ledger.get_history()
    assert len(history) == 1
    assert history[0]["role"] == "user"
    assert history[0]["content"] == "What should we build today?"

    # Assistant turn begins
    ledger.start_assistant_turn()

    # Sentence 0 finishes completely (100% delivered)
    s0 = "We can build a real-time duplex service."
    ledger.start_sentence(s0, total_pcm_bytes=32000)
    ledger.record_pcm_chunk(32000)
    ledger.finish_sentence()

    # Sentence 1 starts and is interrupted at ~50%
    s1 = "It allows simultaneous talking and listening."
    ledger.start_sentence(s1, total_pcm_bytes=30000)
    ledger.record_pcm_chunk(15000)

    # User barges in!
    truncated = ledger.truncate_on_barge_in()

    # Must contain full sentence 0, partial sentence 1, and "... [interrupted]"
    assert "We can build a real-time duplex service." in truncated
    assert "... [interrupted]" in truncated
    assert "talking" in truncated or "simultaneous" in truncated

    # Assistant turn in history should be updated and marked interrupted
    history = ledger.get_history()
    assert len(history) == 2
    assert history[1]["role"] == "assistant"
    assert history[1]["interrupted"] is True
    assert history[1]["content"] == truncated


def test_truncated_context_ledger_zero_bytes_interruption() -> None:
    ledger = TruncatedContextLedger()
    ledger.record_user_turn("Hello")
    ledger.start_assistant_turn()
    ledger.start_sentence("Never got spoken.", total_pcm_bytes=20000)
    # Interrupted with 0 bytes delivered
    truncated = ledger.truncate_on_barge_in()
    assert truncated == "... [interrupted]"
    history = ledger.get_history()
    assert history[-1]["content"] == "... [interrupted]"
    assert history[-1]["interrupted"] is True


def test_truncated_context_ledger_normal_completion() -> None:
    ledger = TruncatedContextLedger()
    ledger.record_user_turn("Hi")
    ledger.start_assistant_turn()
    ledger.start_sentence("Hello there.", total_pcm_bytes=10000)
    ledger.record_pcm_chunk(10000)
    ledger.finish_sentence()

    final = ledger.finish_assistant_turn()
    assert final == "Hello there."
    history = ledger.get_history()
    assert history[-1]["content"] == "Hello there."
    assert history[-1]["interrupted"] is False


# ---------------------------------------------------------------------------
# 2. TurnTakingController Tests
# ---------------------------------------------------------------------------


def test_turn_taking_controller_states() -> None:
    controller = TurnTakingController()
    assert controller.state == TurnState.IDLE

    # User begins speaking
    controller.on_user_speech_start()
    assert controller.state == TurnState.USER_TALKING

    # Po begins speaking
    controller.on_po_speech_start()
    assert controller.state == TurnState.PO_TALKING

    # User speaks while Po is talking -> DUAL_TALK overlap
    controller.on_user_speech_start()
    assert controller.state == TurnState.DUAL_TALK

    # Po finishes speaking -> back to IDLE
    controller.transition_to(TurnState.IDLE)
    assert controller.state == TurnState.IDLE


def test_turn_taking_controller_backchannel_classification() -> None:
    controller = TurnTakingController()

    # Backchannel words should be classified as BACKCHANNEL
    assert controller.classify_overlap("uh-huh", duration_ms=200.0) == "BACKCHANNEL"
    assert controller.classify_overlap("yeah", duration_ms=150.0) == "BACKCHANNEL"
    assert controller.classify_overlap("yep", duration_ms=100.0) == "BACKCHANNEL"
    assert controller.classify_overlap("right", duration_ms=250.0) == "BACKCHANNEL"
    assert controller.classify_overlap("mhm", duration_ms=180.0) == "BACKCHANNEL"
    assert controller.classify_overlap("cool", duration_ms=220.0) == "BACKCHANNEL"
    assert controller.classify_overlap("ok", duration_ms=120.0) == "BACKCHANNEL"
    assert controller.classify_overlap("got it", duration_ms=300.0) == "BACKCHANNEL"

    # Brief audio blip (<350ms) without resolved text
    assert controller.classify_overlap("", duration_ms=150.0) == "BACKCHANNEL"


def test_turn_taking_controller_barge_in_classification() -> None:
    controller = TurnTakingController()

    # Command and substantive words must be classified as BARGE_IN
    assert controller.classify_overlap("wait", duration_ms=100.0) == "BARGE_IN"
    assert controller.classify_overlap("stop talking", duration_ms=200.0) == "BARGE_IN"
    assert controller.classify_overlap("tell me about hardware", duration_ms=300.0) == "BARGE_IN"
    assert controller.classify_overlap("no, actually", duration_ms=250.0) == "BARGE_IN"

    # Sustained voice (>350ms) without backchannel match is BARGE_IN
    assert controller.classify_overlap("", duration_ms=400.0) == "BARGE_IN"


# ---------------------------------------------------------------------------
# 3. Audio RMS Utility & Buffer Purge
# ---------------------------------------------------------------------------


def test_compute_pcm_rms() -> None:
    # Silence: all zeros
    silence = b"\x00\x00" * 320
    assert compute_pcm_rms(silence) == 0.0

    # Non-zero audio
    audio = b"\x10\x00\x20\x00\xf0\xff" * 100
    rms = compute_pcm_rms(audio)
    assert rms > 0.0


@pytest.mark.asyncio
async def test_duplex_session_purge_outbound_audio(tmp_path: Path) -> None:
    tts = PiperTts(cache_dir=str(tmp_path), model_path="dummy.onnx")
    tts_mgr = StreamingTtsManager(tts=tts)
    session = DuplexSession(tts_manager=tts_mgr)

    # Queue mixed messages: some audio bytes, some JSON
    await session.send_json({"type": "msg1"})
    await session.send_bytes(b"\x00\x00" * 1000)
    await session.send_bytes(b"\x00\x00" * 2000)
    await session.send_json({"type": "msg2"})
    await session.send_bytes(b"\x00\x00" * 500)

    # Purge
    purged_bytes = session.purge_outbound_audio()
    assert purged_bytes == 7000

    # Remaining items should only be JSON
    remaining = []
    while not session.outbound_queue.empty():
        remaining.append(await session.outbound_queue.get())

    assert len(remaining) == 2
    assert remaining[0] == ("json", {"type": "msg1"})
    assert remaining[1] == ("json", {"type": "msg2"})


# ---------------------------------------------------------------------------
# 4. WebSocket /v1/voice/duplex Full Lifecycle Tests
# ---------------------------------------------------------------------------


def test_duplex_lifecycle(client: TestClient, tmp_path: Path) -> None:
    tts = PiperTts(cache_dir=str(tmp_path), model_path="dummy.onnx")
    tts_mgr = StreamingTtsManager(tts=tts)

    import app.modules.voice.api as voice_module

    voice_module._tts_manager = tts_mgr

    with client.websocket_connect("/v1/voice/duplex") as ws:
        # 1. Send configuration
        ws.send_text(json.dumps({"type": "config", "voice": "en_US-lessac-medium", "aec_enabled": True}))

        # 2. Trigger user turn via prompt
        ws.send_text(json.dumps({"type": "prompt", "text": "What is Potaeto?"}))

        # 3. Receive po_speaking_start
        speaking_started = False
        pcm_chunks_received = 0
        speaking_ended = False

        for _ in range(50):
            frame = ws.receive()
            if frame.get("bytes"):
                pcm_chunks_received += 1
            elif frame.get("text"):
                msg = json.loads(frame["text"])
                if msg.get("type") == "po_speaking_start":
                    speaking_started = True
                elif msg.get("type") == "po_speaking_end":
                    speaking_ended = True
                    break

        assert speaking_started is True
        assert pcm_chunks_received > 0
        assert speaking_ended is True


def test_barge_in_interruption_cuts_off_synthesis_and_streaming(client: TestClient, tmp_path: Path) -> None:
    tts = PiperTts(cache_dir=str(tmp_path), model_path="dummy.onnx")
    tts_mgr = StreamingTtsManager(tts=tts)

    import app.modules.voice.api as voice_module

    voice_module._tts_manager = tts_mgr

    with client.websocket_connect("/v1/voice/duplex") as ws:
        # Start Po speaking with multiple sentences
        ws.send_text(json.dumps({
            "type": "prompt",
            "text": "First long sentence that goes on. Second sentence here. Third sentence follows.",
        }))

        # Wait for speaking start and at least one audio chunk
        first_speaking_started = False
        while True:
            frame = ws.receive()
            if frame.get("text"):
                msg = json.loads(frame["text"])
                if msg.get("type") == "po_speaking_start":
                    first_speaking_started = True
            elif frame.get("bytes") and first_speaking_started:
                # First audio delivered, immediately barge in!
                ws.send_text(json.dumps({"type": "user_touch_interrupt"}))
                break

        # Expect barge_in_halt and context_truncated
        barge_in_received = False
        context_truncated_received = False
        truncated_text = ""

        for _ in range(20):
            frame = ws.receive()
            if frame.get("text"):
                msg = json.loads(frame["text"])
                if msg.get("type") == "barge_in_halt":
                    barge_in_received = True
                elif msg.get("type") == "context_truncated":
                    context_truncated_received = True
                    truncated_text = msg.get("truncated_text", "")
                    break

        assert barge_in_received is True
        assert context_truncated_received is True
        assert "[interrupted]" in truncated_text


def test_backchannel_tolerance_po_continues_talking(client: TestClient, tmp_path: Path) -> None:
    tts = PiperTts(cache_dir=str(tmp_path), model_path="dummy.onnx")
    tts_mgr = StreamingTtsManager(tts=tts)

    import app.modules.voice.api as voice_module

    # Custom session factory to simulate backchannel classification during overlap
    class TestDuplexSession(DuplexSession):
        async def process_client_text(self, text_msg: str) -> None:
            try:
                payload = json.loads(text_msg)
            except json.JSONDecodeError:
                payload = {"type": text_msg}

            if payload.get("type") == "simulate_backchannel":
                # Simulates STT classifying "uh-huh" during Po speech
                self.turn_controller.transition_to(TurnState.PO_TALKING)
                await self.send_json({
                    "type": "backchannel_detected",
                    "text": "uh-huh",
                    "duration_ms": 180.0,
                })
                return

            await super().process_client_text(text_msg)

    voice_module._duplex_session_factory = lambda stt_manager, tts_manager: TestDuplexSession(
        stt_manager=stt_manager, tts_manager=tts_manager
    )
    voice_module._tts_manager = tts_mgr

    try:
        with client.websocket_connect("/v1/voice/duplex") as ws:
            ws.send_text(json.dumps({"type": "prompt", "text": "Hello Po, please tell me a story."}))

            backchannel_seen = False
            po_ended = False

            while True:
                frame = ws.receive()
                if frame.get("text"):
                    msg = json.loads(frame["text"])
                    if msg.get("type") == "po_speaking_start":
                        # Send backchannel "uh-huh" while Po is talking
                        ws.send_text(json.dumps({"type": "simulate_backchannel"}))
                    elif msg.get("type") == "backchannel_detected":
                        backchannel_seen = True
                    elif msg.get("type") == "po_speaking_end":
                        po_ended = True
                        break

            # Backchannel acknowledged and Po completed speech without halting
            assert backchannel_seen is True
            assert po_ended is True
    finally:
        voice_module._duplex_session_factory = None


def test_duplex_lifecycle_kokoro_24khz(client: TestClient, tmp_path: Path) -> None:
    """Test full-duplex conversational voice with 24kHz Kokoro and ParallelStreamingTtsManager."""
    kokoro = KokoroTts(cache_dir=str(tmp_path), model_path="dummy.onnx")
    parallel_mgr = ParallelStreamingTtsManager(engine=kokoro)

    import app.modules.voice.api as voice_module

    voice_module._tts_manager = parallel_mgr

    with client.websocket_connect("/v1/voice/duplex") as ws:
        ws.send_text(json.dumps({
            "type": "config",
            "engine": "kokoro",
            "voice": "0.65 * af_bella + 0.35 * af_heart",
            "sample_rate": 24000,
        }))

        ws.send_text(json.dumps({"type": "prompt", "text": "Testing Kokoro 24kHz duplex."}))

        speaking_started = False
        sample_rate_verified = False
        pcm_chunks_received = 0
        speaking_ended = False

        for _ in range(50):
            frame = ws.receive()
            if frame.get("bytes"):
                pcm_chunks_received += 1
            elif frame.get("text"):
                msg = json.loads(frame["text"])
                if msg.get("type") == "po_speaking_start":
                    speaking_started = True
                    if msg.get("sample_rate") == 24000:
                        sample_rate_verified = True
                elif msg.get("type") == "po_speaking_end":
                    speaking_ended = True
                    break

        assert speaking_started is True
        assert sample_rate_verified is True
        assert pcm_chunks_received > 0
        assert speaking_ended is True
