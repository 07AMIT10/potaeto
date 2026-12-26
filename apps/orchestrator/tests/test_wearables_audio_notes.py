"""Tests for watch voice-note transcription, chained segments, and Notes linking."""

from __future__ import annotations

import hashlib
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.auth.pairing import PairingService
from app.db.connection import run_migrations
from app.modules.notes.repo import NoteRepo
from app.db.repositories.users import UserRepo
from app.modules.wearables.repo import (
    WearableAudioRepo,
    WearableConflictError,
    WearableSessionRepo,
)
from app.modules.voice.stt import WhisperStt
from app.modules.wearables.audio_notes import (
    MAX_TRANSCRIPT_ATTEMPTS,
    MIN_VALID_CAPTURED_UTC_MS,
    drain_pending_audio_notes,
    resolve_captured_at,
    transcribe_clip_job,
)
from app.modules.wearables.config import CONFIG_SPEC, default_config
from app.modules.wearables.store import WearablesStore

PREFIX = "/v1/wearables"
USER_ID = "auth-user"


def _wav_bytes(fill: int = 0, pcm_bytes: int = 320) -> bytes:
    """Minimal valid 16-bit mono PCM RIFF/WAVE clip."""
    pcm = bytes((fill + i) % 256 for i in range(pcm_bytes))
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(pcm),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        16000,
        32000,
        2,
        16,
        b"data",
        len(pcm),
    )
    return header + pcm


def _encode_query(params: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            out[key] = "true" if value else "false"
        else:
            out[key] = str(value)
    return out


def _post_audio(
    client,
    headers: dict[str, str],
    clip_id: str,
    wav: bytes | None = None,
    **params: Any,
):
    body = _wav_bytes() if wav is None else wav
    query = {"clip_id": clip_id, **_encode_query(params)}
    return client.post(
        f"{PREFIX}/audio",
        params=query,
        content=body,
        headers={
            **headers,
            "X-Potaeto-SHA256": hashlib.sha256(body).hexdigest(),
        },
    )


class _FakeStt:
    """Deterministic STT double keyed by clip id (audio file stem)."""

    def __init__(
        self,
        text: str = "",
        *,
        error: str | None = None,
        by_clip: dict[str, str] | None = None,
    ) -> None:
        self.text = text
        self.error = error
        self.by_clip = by_clip or {}
        self.calls: list[str] = []

    def transcribe(self, audio_path: str) -> str:
        self.calls.append(audio_path)
        if self.error is not None:
            raise RuntimeError(self.error)
        return self.by_clip.get(Path(audio_path).stem, self.text)


def _use_stt(client, stt: Any) -> None:
    client.app.state.wearables_stt_factory = lambda: stt


def _seed_user_device(db, user_id: str = USER_ID) -> str:
    if UserRepo(db).get(user_id) is None:
        UserRepo(db).create(user_id, user_id=user_id)
    service = PairingService(db)
    return service.exchange(service.create_code(user_id), f"{user_id}-watch").device_id


def _seed_session(db, session_id: str, user_id: str, device_id: str) -> None:
    WearableSessionRepo(db).create(
        session_id=session_id,
        user_id=user_id,
        device_id=device_id,
        device_pseudonym="wear-edge-01",
        schema_version=1,
        app_version="0.4.0",
        firmware_fingerprint="fp",
        os_sdk=28,
        profile="eco_continuous",
        started_at="2026-12-08T11:00:00+00:00",
        tz_offset_min=0,
        anchor_utc_ms=1765195200000,
        anchor_elapsed_ns=2000,
        streams=["ppg_raw"],
        manifest={},
    )


def _captured_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat(timespec="seconds")


# -- upload cap / API contract ----------------------------------------------


def test_audio_upload_accepts_120s_and_rejects_longer(client, auth_headers):
    _use_stt(client, _FakeStt("ok"))
    accepted = _post_audio(
        client,
        auth_headers,
        "wclip_120s",
        _wav_bytes(1),
        duration_ms=120_000,
        sample_rate=16_000,
    )
    assert accepted.status_code == 201
    assert accepted.json()["duration_ms"] == 120_000

    # 120 s of 16 kHz mono PCM16 (~3.66 MiB) fits the 8 MiB store limit.
    max_pcm_bytes = 120 * 16_000 * 2
    assert 44 + max_pcm_bytes <= client.app.state.wearables_store.max_compressed_bytes

    # Watch wall-clock durations can overshoot by a small tolerance (1 s).
    tolerated = _post_audio(
        client,
        auth_headers,
        "wclip_120s_tolerance",
        _wav_bytes(3),
        duration_ms=120_500,
        sample_rate=16_000,
    )
    assert tolerated.status_code == 201
    assert tolerated.json()["duration_ms"] == 120_500

    rejected_tolerance = _post_audio(
        client,
        auth_headers,
        "wclip_120s_over_tolerance",
        _wav_bytes(4),
        duration_ms=121_001,
        sample_rate=16_000,
    )
    assert rejected_tolerance.status_code == 422


def test_audio_upload_duration_tolerance_boundary(client, auth_headers):
    _use_stt(client, _FakeStt("ok"))
    at_bound = _post_audio(
        client,
        auth_headers,
        "wclip_121s",
        _wav_bytes(5),
        duration_ms=121_000,
        sample_rate=16_000,
    )
    assert at_bound.status_code == 201
    beyond = _post_audio(
        client,
        auth_headers,
        "wclip_122s",
        _wav_bytes(6),
        duration_ms=122_000,
        sample_rate=16_000,
    )
    assert beyond.status_code == 422


def test_audio_background_transcription_creates_draft_note(
    client, api_db, auth_headers
):
    captured_ms = 1765195200000
    stt = _FakeStt("hello from the watch")
    _use_stt(client, stt)

    res = _post_audio(
        client,
        auth_headers,
        "wclip_note",
        _wav_bytes(2),
        duration_ms=1_500,
        captured_utc_ms=captured_ms,
        clock_source="trusted",
    )
    assert res.status_code == 201
    assert res.json()["transcript_status"] == "pending"

    clips = client.get(f"{PREFIX}/audio", headers=auth_headers).json()["clips"]
    clip = next(c for c in clips if c["id"] == "wclip_note")
    assert clip["transcript_status"] == "done"
    assert clip["transcript_text"] == "hello from the watch"
    assert clip["transcript_attempts"] == 1
    assert clip["transcript_error"] is None
    assert clip["transcribed_at"] is not None
    assert clip["note_id"]
    assert "rel_path" not in clip
    assert len(stt.calls) == 1

    notes = NoteRepo(api_db).list(USER_ID)
    assert len(notes) == 1
    note = notes[0]
    assert note.id == clip["note_id"]
    assert note.status == "draft"
    assert note.source == "voice"
    assert note.anchor_type == "audio"
    assert note.anchor_id == "wclip_note"
    assert note.anchor_label == "Watch Voice Note"
    assert note.tags == ["watch", "voice-note"]
    assert note.quote == "hello from the watch"
    assert "1 segment" in note.body
    assert "/v1/wearables/audio/wclip_note.wav" in note.body
    assert note.captured_at == _captured_iso(captured_ms)
    assert note.title.startswith("Watch Voice Note · ")

    overview = client.get(f"{PREFIX}/overview", headers=auth_headers).json()
    overview_clip = next(
        c for c in overview["audio_clips"] if c["id"] == "wclip_note"
    )
    assert overview_clip["note_id"] == note.id
    assert overview_clip["transcript_text"] == "hello from the watch"
    assert overview_clip["transcript_status"] == "done"


def test_chained_segments_merge_into_one_note_in_part_order(
    client, api_db, auth_headers
):
    stt = _FakeStt(
        by_clip={
            "wclip_chain_0": "first part",
            "wclip_chain_1": "second part",
        }
    )
    _use_stt(client, stt)

    first = _post_audio(
        client,
        auth_headers,
        "wclip_chain_0",
        _wav_bytes(3),
        chain_id="chain_01",
        part_index=0,
        is_final=False,
        duration_ms=60_000,
        captured_utc_ms=1765195200000,
    )
    assert first.status_code == 201
    assert first.json()["chain_id"] == "chain_01"
    assert first.json()["part_index"] == 0
    assert first.json()["is_final"] is False

    second = _post_audio(
        client,
        auth_headers,
        "wclip_chain_1",
        _wav_bytes(4),
        chain_id="chain_01",
        part_index=1,
        is_final=True,
        duration_ms=60_000,
        captured_utc_ms=1765195260000,
    )
    assert second.status_code == 201
    assert second.json()["is_final"] is True

    notes = NoteRepo(api_db).list(USER_ID)
    assert len(notes) == 1
    note = notes[0]
    assert note.anchor_type == "audio"
    assert note.anchor_id == "chain_01"
    assert note.source == "voice"
    assert note.quote == "first part second part"
    assert "2 segments" in note.body
    assert note.body.index("wclip_chain_0.wav") < note.body.index(
        "wclip_chain_1.wav"
    )

    clips = {
        c["id"]: c
        for c in client.get(f"{PREFIX}/audio", headers=auth_headers).json()["clips"]
    }
    assert clips["wclip_chain_0"]["note_id"] == note.id
    assert clips["wclip_chain_1"]["note_id"] == note.id
    assert len(stt.calls) == 2


def test_chained_segments_out_of_order_arrival_still_ordered(
    client, api_db, auth_headers
):
    stt = _FakeStt(
        by_clip={
            "wclip_oo_1": "part one text",
            "wclip_oo_0": "part zero text",
        }
    )
    _use_stt(client, stt)

    # Part 1 arrives before part 0; both belong to chain_oo.
    late = _post_audio(
        client,
        auth_headers,
        "wclip_oo_1",
        _wav_bytes(5),
        chain_id="chain_oo",
        part_index=1,
        is_final=True,
        captured_utc_ms=1765195260000,
    )
    assert late.status_code == 201
    early = _post_audio(
        client,
        auth_headers,
        "wclip_oo_0",
        _wav_bytes(6),
        chain_id="chain_oo",
        part_index=0,
        is_final=False,
        captured_utc_ms=1765195200000,
    )
    assert early.status_code == 201

    notes = NoteRepo(api_db).list(USER_ID)
    assert len(notes) == 1
    note = notes[0]
    assert note.anchor_id == "chain_oo"
    assert note.quote == "part zero text part one text"
    assert note.captured_at == _captured_iso(1765195200000)
    body_early = note.body.index("wclip_oo_0.wav")
    body_late = note.body.index("wclip_oo_1.wav")
    assert body_early < body_late
    body_lines = note.body.splitlines()
    assert body_lines[1].startswith("- Part 1:")
    assert "wclip_oo_0.wav" in body_lines[1]
    assert body_lines[2].startswith("- Part 2:")
    assert "wclip_oo_1.wav" in body_lines[2]

    clip0 = WearableAudioRepo(api_db).get("wclip_oo_0", USER_ID)
    clip1 = WearableAudioRepo(api_db).get("wclip_oo_1", USER_ID)
    assert clip0 is not None and clip1 is not None
    assert clip0["note_id"] == note.id
    assert clip1["note_id"] == note.id


def test_confirmed_note_is_not_rewritten_by_later_chain_segment(
    client, api_db, auth_headers
):
    stt = _FakeStt(
        by_clip={
            "wclip_conf_0": "first draft",
            "wclip_conf_1": "later segment",
        }
    )
    _use_stt(client, stt)
    first = _post_audio(
        client,
        auth_headers,
        "wclip_conf_0",
        _wav_bytes(21),
        chain_id="chain_conf",
        part_index=0,
        is_final=False,
        duration_ms=60_000,
    )
    assert first.status_code == 201
    notes = NoteRepo(api_db).list(USER_ID)
    assert len(notes) == 1
    confirmed = NoteRepo(api_db).confirm(
        USER_ID,
        notes[0].id,
        quote="edited quote",
        title="Edited title",
        tags=["custom"],
    )

    second = _post_audio(
        client,
        auth_headers,
        "wclip_conf_1",
        _wav_bytes(22),
        chain_id="chain_conf",
        part_index=1,
        is_final=True,
        duration_ms=60_000,
    )
    assert second.status_code == 201

    after = NoteRepo(api_db).get(USER_ID, confirmed.id)
    assert after.status == "confirmed"
    assert after.title == "Edited title"
    assert after.quote == "edited quote"
    assert after.body == confirmed.body
    assert after.tags == ["custom"]
    assert after.captured_at == confirmed.captured_at

    clips = {
        c["id"]: c
        for c in client.get(f"{PREFIX}/audio", headers=auth_headers).json()["clips"]
    }
    assert clips["wclip_conf_0"]["note_id"] == confirmed.id
    assert clips["wclip_conf_1"]["note_id"] == confirmed.id


def test_silence_transcript_is_done_without_note_or_retry(
    client, api_db, auth_headers
):
    stt = _FakeStt("   ")
    _use_stt(client, stt)

    res = _post_audio(client, auth_headers, "wclip_silent", _wav_bytes(7))
    assert res.status_code == 201

    clip = WearableAudioRepo(api_db).get("wclip_silent", USER_ID)
    assert clip is not None
    assert clip["transcript_status"] == "done"
    assert clip["transcript_text"] == ""
    assert clip["transcript_attempts"] == 1
    assert clip["note_id"] is None
    assert NoteRepo(api_db).list(USER_ID) == []
    assert len(stt.calls) == 1

    drained = drain_pending_audio_notes(
        api_db,
        client.app.state.wearables_store,
        user_id=USER_ID,
        stt=stt,
    )
    assert drained["processed"] == 0
    assert len(stt.calls) == 1


def test_chained_all_empty_segments_do_not_create_note(
    client, api_db, auth_headers
):
    stt = _FakeStt("")
    _use_stt(client, stt)

    for index in (0, 1):
        res = _post_audio(
            client,
            auth_headers,
            f"wclip_empty_{index}",
            _wav_bytes(10 + index),
            chain_id="chain_empty",
            part_index=index,
            is_final=index == 1,
        )
        assert res.status_code == 201

    assert NoteRepo(api_db).list(USER_ID) == []
    clips = client.get(f"{PREFIX}/audio", headers=auth_headers).json()["clips"]
    assert {c["transcript_status"] for c in clips} == {"done"}
    assert all(c["note_id"] is None for c in clips)


def test_transcription_retry_persists_error_and_marks_failed(
    client, api_db, auth_headers
):
    failing = _FakeStt(error="whisper unavailable")
    _use_stt(client, failing)

    res = _post_audio(client, auth_headers, "wclip_retry", _wav_bytes(8))
    assert res.status_code == 201
    store = client.app.state.wearables_store

    clip = WearableAudioRepo(api_db).get("wclip_retry", USER_ID)
    assert clip is not None
    assert clip["transcript_status"] == "pending"
    assert clip["transcript_attempts"] == 1
    assert "whisper unavailable" in clip["transcript_error"]

    for attempt in (2, 3):
        drain_pending_audio_notes(
            api_db, store, user_id=USER_ID, stt=failing
        )
        clip = WearableAudioRepo(api_db).get("wclip_retry", USER_ID)
        assert clip is not None
        assert clip["transcript_attempts"] == attempt
        assert clip["transcript_error"].endswith("whisper unavailable")
        expected_status = "pending" if attempt < MAX_TRANSCRIPT_ATTEMPTS else "failed"
        assert clip["transcript_status"] == expected_status
    assert clip["transcript_status"] == "failed"

    exhausted = drain_pending_audio_notes(
        api_db, store, user_id=USER_ID, stt=failing
    )
    assert exhausted["processed"] == 0
    assert len(failing.calls) == MAX_TRANSCRIPT_ATTEMPTS
    assert NoteRepo(api_db).list(USER_ID) == []


def test_stale_processing_claim_is_reclaimed(
    client, api_db, auth_headers
):
    failing = _FakeStt(error="worker crashed")
    _use_stt(client, failing)
    res = _post_audio(client, auth_headers, "wclip_stale", _wav_bytes(12))
    assert res.status_code == 201
    clip = WearableAudioRepo(api_db).get("wclip_stale", USER_ID)
    assert clip is not None
    assert clip["transcript_status"] == "pending"

    old_started = (datetime.now(UTC) - timedelta(minutes=20)).isoformat(
        timespec="seconds"
    )
    api_db.execute(
        "UPDATE wearable_audio_clips SET transcript_status = 'processing', "
        "transcript_started_at = ? WHERE id = ? AND user_id = ?",
        (old_started, "wclip_stale", USER_ID),
    )
    api_db.commit()

    pending = WearableAudioRepo(api_db).list_pending_transcriptions(
        user_id=USER_ID
    )
    assert {c["id"] for c in pending} == {"wclip_stale"}

    good = _FakeStt("recovered text")
    drained = drain_pending_audio_notes(
        api_db,
        client.app.state.wearables_store,
        user_id=USER_ID,
        stt=good,
    )
    assert drained["processed"] == 1
    assert drained["done"] == 1
    healed = WearableAudioRepo(api_db).get("wclip_stale", USER_ID)
    assert healed is not None
    assert healed["transcript_status"] == "done"
    assert healed["transcript_text"] == "recovered text"
    assert healed["note_id"]
    assert len(good.calls) == 1


def test_fresh_processing_claim_is_not_reclaimed(
    client, api_db, auth_headers
):
    _use_stt(client, _FakeStt("ok"))
    res = _post_audio(client, auth_headers, "wclip_fresh_proc", _wav_bytes(23))
    assert res.status_code == 201
    api_db.execute(
        "UPDATE wearable_audio_clips SET transcript_status = 'processing', "
        "transcript_started_at = ? WHERE id = ? AND user_id = ?",
        (
            datetime.now(UTC).isoformat(timespec="seconds"),
            "wclip_fresh_proc",
            USER_ID,
        ),
    )
    api_db.commit()
    repo = WearableAudioRepo(api_db)
    assert "wclip_fresh_proc" not in {
        c["id"] for c in repo.list_pending_transcriptions(user_id=USER_ID)
    }
    assert (
        repo.mark_transcript_processing("wclip_fresh_proc", USER_ID) is None
    )
    drained = drain_pending_audio_notes(
        api_db,
        client.app.state.wearables_store,
        user_id=USER_ID,
        stt=_FakeStt("unused"),
    )
    assert drained["processed"] == 0


def test_done_transcript_without_note_link_is_healed(
    client, api_db, auth_headers
):
    stt = _FakeStt("healing transcript")
    _use_stt(client, stt)
    res = _post_audio(client, auth_headers, "wclip_heal", _wav_bytes(13))
    assert res.status_code == 201
    note = NoteRepo(api_db).list(USER_ID)[0]
    # Simulate a crash between mark_transcript_done and Note materialization.
    api_db.execute(
        "UPDATE wearable_audio_clips SET note_id = NULL WHERE id = ? AND user_id = ?",
        ("wclip_heal", USER_ID),
    )
    NoteRepo(api_db).delete(USER_ID, note.id)
    api_db.commit()
    assert NoteRepo(api_db).list(USER_ID) == []

    drained = drain_pending_audio_notes(
        api_db,
        client.app.state.wearables_store,
        user_id=USER_ID,
        stt=stt,
    )
    assert drained["processed"] == 1
    assert drained["done"] == 1
    assert len(stt.calls) == 1
    healed = WearableAudioRepo(api_db).get("wclip_heal", USER_ID)
    assert healed is not None
    assert healed["transcript_status"] == "done"
    assert healed["note_id"]
    notes = NoteRepo(api_db).list(USER_ID)
    assert len(notes) == 1
    assert notes[0].quote == "healing transcript"
    assert healed["note_id"] == notes[0].id


def test_whisper_failure_records_retry_state_not_empty_done(
    client, api_db, auth_headers, tmp_path
):
    missing_bin = tmp_path / "no-such-whisper-cli"
    stt = WhisperStt(
        model_path=str(tmp_path / "no-such-model.bin"),
        whisper_bin=str(missing_bin),
    )
    _use_stt(client, stt)
    res = _post_audio(client, auth_headers, "wclip_whisper_missing", _wav_bytes(24))
    assert res.status_code == 201

    clip = WearableAudioRepo(api_db).get("wclip_whisper_missing", USER_ID)
    assert clip is not None
    assert clip["transcript_status"] == "pending"
    assert clip["transcript_attempts"] == 1
    assert clip["transcript_text"] is None
    error = clip["transcript_error"]
    assert error
    assert str(tmp_path) not in error
    assert len(error) <= 300
    assert NoteRepo(api_db).list(USER_ID) == []


def test_transcript_error_is_truncated_and_path_redacted():
    from app.modules.wearables.repo import sanitize_transcript_error

    raw = (
        "FileNotFoundError: /srv/watch/models/ggml-base.en.bin missing "
        + "x" * 600
    )
    cleaned = sanitize_transcript_error(raw)
    assert len(cleaned) <= 300
    assert "/srv/watch" not in cleaned
    assert "<path>" in cleaned
    assert "\n" not in sanitize_transcript_error("line1\nline2")
    assert sanitize_transcript_error("") == "transcription failed"


def test_stt_concurrency_semaphore_serializes_calls(
    db, tmp_path, monkeypatch
):
    monkeypatch.setenv("POTAETO_WEARABLE_STT_CONCURRENCY", "1")
    user_id = "conc-user"
    device_id = _seed_user_device(db, user_id)
    store = WearablesStore(tmp_path / "wearable-store")
    store.ensure()
    repo = WearableAudioRepo(db)
    for index in range(2):
        clip_id = f"conc_clip_{index}"
        wav = _wav_bytes(30 + index)
        rel_path, sha = store.write_audio_clip(
            user_id=user_id,
            clip_id=clip_id,
            expected_sha256=hashlib.sha256(wav).hexdigest(),
            body=wav,
        )
        repo.add(
            clip_id=clip_id,
            user_id=user_id,
            device_id=device_id,
            session_id=None,
            duration_ms=1000,
            sample_rate=16_000,
            byte_size=len(wav),
            sha256=sha,
            rel_path=rel_path,
        )

    class _SlowStt:
        def __init__(self) -> None:
            self.active = 0
            self.max_active = 0
            self.calls = 0
            self.lock = threading.Lock()

        def transcribe(self, audio_path: str) -> str:
            with self.lock:
                self.calls += 1
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            time.sleep(0.05)
            with self.lock:
                self.active -= 1
            return f"text {Path(audio_path).stem}"

    stt = _SlowStt()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                transcribe_clip_job,
                db,
                store,
                clip_id=f"conc_clip_{index}",
                user_id=user_id,
                stt=stt,
            )
            for index in range(2)
        ]
        results = [future.result(timeout=10) for future in futures]
    assert {result["status"] for result in results} == {"done"}
    assert stt.calls == 2
    assert stt.max_active == 1


def test_idempotent_audio_replay_does_not_double_note_or_transcribe(
    client, api_db, auth_headers
):
    stt = _FakeStt("only once")
    _use_stt(client, stt)
    wav = _wav_bytes(9)

    first = _post_audio(client, auth_headers, "wclip_replay", wav)
    assert first.status_code == 201

    replay = _post_audio(client, auth_headers, "wclip_replay", wav)
    assert replay.status_code == 200
    assert replay.json()["id"] == "wclip_replay"
    assert len(stt.calls) == 1

    notes = NoteRepo(api_db).list(USER_ID)
    assert len(notes) == 1
    clip = WearableAudioRepo(api_db).get("wclip_replay", USER_ID)
    assert clip is not None
    assert clip["transcript_attempts"] == 1
    assert clip["note_id"] == notes[0].id


def test_untrusted_clock_adds_clock_approx_tag_and_falls_back_to_created_at(
    client, api_db, auth_headers
):
    stt = _FakeStt("late note")
    _use_stt(client, stt)

    res = _post_audio(
        client,
        auth_headers,
        "wclip_bad_clock",
        _wav_bytes(11),
        captured_utc_ms=1000,
        clock_source="untrusted",
    )
    assert res.status_code == 201

    clip = WearableAudioRepo(api_db).get("wclip_bad_clock", USER_ID)
    assert clip is not None
    notes = NoteRepo(api_db).list(USER_ID)
    assert len(notes) == 1
    note = notes[0]
    assert "clock-approx" in note.tags
    assert note.captured_at == clip["created_at"]
    assert note.captured_at >= "2025-01-01"


def test_resolve_captured_at_thresholds():
    created = "2026-12-01T00:00:00+00:00"
    valid_ms = 1765195200000
    assert (
        resolve_captured_at({"captured_utc_ms": valid_ms, "created_at": created})
        == _captured_iso(valid_ms)
    )
    assert (
        resolve_captured_at(
            {
                "captured_utc_ms": MIN_VALID_CAPTURED_UTC_MS - 1,
                "created_at": created,
            }
        )
        == created
    )
    assert (
        resolve_captured_at({"captured_utc_ms": 10**30, "created_at": created})
        == created
    )
    # An untrusted watch clock is ignored even when the numeric timestamp
    # looks plausible.
    assert (
        resolve_captured_at(
            {
                "captured_utc_ms": valid_ms,
                "clock_source": "untrusted",
                "created_at": created,
            }
        )
        == created
    )
    # A timestamp absurdly far in the future falls back to server created_at.
    future_ms = int(datetime.now(UTC).timestamp() * 1000) + 48 * 60 * 60 * 1000
    assert (
        resolve_captured_at(
            {"captured_utc_ms": future_ms, "created_at": created}
        )
        == created
    )
    recent_ms = int(datetime.now(UTC).timestamp() * 1000) - 60_000
    assert (
        resolve_captured_at(
            {
                "captured_utc_ms": recent_ms,
                "clock_source": "trusted",
                "created_at": created,
            }
        )
        == _captured_iso(recent_ms)
    )


# -- repository / migration / config ----------------------------------------


def test_audio_repo_chain_columns_and_transcript_helpers(db):
    user_id = "repo-user"
    device_id = _seed_user_device(db, user_id)
    _seed_session(db, "ws_audio_notes", user_id, device_id)
    repo = WearableAudioRepo(db)

    clip0, created0 = repo.add(
        clip_id="repo_clip_0",
        user_id=user_id,
        device_id=device_id,
        session_id="ws_audio_notes",
        duration_ms=60_000,
        sample_rate=16_000,
        byte_size=44,
        sha256="a" * 64,
        rel_path="u/repo_clip_0.wav",
        chain_id="chain_repo",
        part_index=0,
        is_final=False,
        captured_utc_ms=1765195200000,
        clock_source="trusted",
    )
    clip1, created1 = repo.add(
        clip_id="repo_clip_1",
        user_id=user_id,
        device_id=device_id,
        session_id="ws_audio_notes",
        duration_ms=60_000,
        sample_rate=16_000,
        byte_size=44,
        sha256="b" * 64,
        rel_path="u/repo_clip_1.wav",
        chain_id="chain_repo",
        part_index=1,
        is_final=True,
        captured_utc_ms=1765195260000,
        clock_source="untrusted",
    )
    assert created0 and created1
    assert clip0["is_final"] is False
    assert clip1["is_final"] is True
    assert clip0["transcript_status"] == "pending"
    assert clip0["transcript_attempts"] == 0

    listed = repo.list_for_user(user_id)
    assert {c["id"] for c in listed} == {"repo_clip_0", "repo_clip_1"}
    assert all("rel_path" not in c for c in listed)
    assert repo.list_by_chain("other-user", "chain_repo") == []
    chain = repo.list_by_chain(user_id, "chain_repo")
    assert [c["id"] for c in chain] == ["repo_clip_0", "repo_clip_1"]
    assert chain[0]["captured_utc_ms"] == 1765195200000
    assert chain[1]["clock_source"] == "untrusted"

    pending = repo.list_pending_transcriptions(user_id=user_id)
    assert {c["id"] for c in pending} == {"repo_clip_0", "repo_clip_1"}

    claimed = repo.mark_transcript_processing("repo_clip_0", user_id)
    assert claimed is not None and claimed["transcript_status"] == "processing"
    assert repo.mark_transcript_processing("repo_clip_0", user_id) is None
    done = repo.mark_transcript_done(
        "repo_clip_0", user_id, transcript_text="hello"
    )
    assert done["transcript_status"] == "done"
    assert done["transcript_text"] == "hello"
    assert done["transcript_attempts"] == 1
    assert done["transcribed_at"] is not None

    failed = repo.mark_transcript_failed(
        "repo_clip_1", user_id, error="boom", max_attempts=3
    )
    assert failed["transcript_status"] == "pending"
    assert failed["transcript_attempts"] == 1
    assert failed["transcript_error"] == "boom"
    repo.mark_transcript_failed("repo_clip_1", user_id, error="boom2", max_attempts=3)
    failed = repo.mark_transcript_failed(
        "repo_clip_1", user_id, error="boom3", max_attempts=3
    )
    assert failed["transcript_status"] == "failed"
    assert failed["transcript_attempts"] == 3
    assert failed["transcript_error"] == "boom3"

    changed = repo.attach_note_id(user_id, "note_xyz", chain_id="chain_repo")
    assert changed == 2
    assert all(c["note_id"] == "note_xyz" for c in repo.list_by_chain(user_id, "chain_repo"))

    with pytest.raises(WearableConflictError):
        repo.check_upload(clip_id="repo_clip_0", user_id="other-user", sha256="a" * 64)


def test_migration_0034_preserves_legacy_audio_rows_and_adds_indexes(db):
    assert db.execute(
        "SELECT COUNT(*) FROM schema_version WHERE version = 34"
    ).fetchone()[0] == 1
    columns = {
        row[1] for row in db.execute("PRAGMA table_info(wearable_audio_clips)")
    }
    assert {
        "chain_id",
        "part_index",
        "is_final",
        "captured_utc_ms",
        "clock_source",
        "transcript_text",
        "transcript_status",
        "transcript_attempts",
        "transcript_error",
        "transcribed_at",
        "note_id",
    } <= columns

    user_id = "mig-user"
    user_repo = UserRepo(db)
    device_id = _seed_user_device(db, user_id)
    assert user_repo.get(user_id) is not None

    # Rebuild the pre-0034 table shape with an existing clip row, then let
    # run_migrations upgrade it exactly as a real deployed database would.
    db.execute("DROP TABLE wearable_audio_clips")
    db.execute(
        """
        CREATE TABLE wearable_audio_clips (
            id          TEXT PRIMARY KEY,
            user_id     TEXT NOT NULL REFERENCES users(id),
            device_id   TEXT NOT NULL REFERENCES devices(id),
            session_id  TEXT REFERENCES wearable_sessions(id) ON DELETE SET NULL,
            duration_ms INTEGER NOT NULL,
            sample_rate INTEGER NOT NULL,
            byte_size   INTEGER NOT NULL,
            sha256      TEXT NOT NULL,
            rel_path    TEXT NOT NULL,
            created_at  TEXT NOT NULL
        )
        """
    )
    db.execute(
        "CREATE INDEX idx_wearable_audio_user "
        "ON wearable_audio_clips(user_id, created_at DESC)"
    )
    db.execute(
        "INSERT INTO wearable_audio_clips ("
        "id, user_id, device_id, session_id, duration_ms, sample_rate, "
        "byte_size, sha256, rel_path, created_at"
        ") VALUES (?, ?, ?, NULL, 1000, 16000, 44, ?, ?, ?)",
        (
            "legacy_clip",
            user_id,
            device_id,
            "c" * 64,
            "legacy/legacy_clip.wav",
            "2025-12-01T00:00:00+00:00",
        ),
    )
    db.execute("DELETE FROM schema_version WHERE version = 34")
    db.commit()

    run_migrations(db)
    row = db.execute(
        "SELECT * FROM wearable_audio_clips WHERE id = 'legacy_clip'"
    ).fetchone()
    assert row is not None
    assert row["user_id"] == user_id
    assert row["duration_ms"] == 1000
    assert row["sha256"] == "c" * 64
    assert row["rel_path"] == "legacy/legacy_clip.wav"
    assert row["chain_id"] is None
    assert row["part_index"] == 0
    assert row["is_final"] == 1
    # Pre-0034 rows are historical: mark done/empty so they are never
    # auto-transcribed or turned into notes on upgrade.
    assert row["transcript_status"] == "done"
    assert row["transcript_text"] == ""
    assert row["transcript_attempts"] == 0
    assert row["transcript_error"] is None
    assert row["note_id"] is None
    assert row["transcript_started_at"] is None
    assert WearableAudioRepo(db).list_pending_transcriptions(
        user_id=user_id
    ) == []
    # New rows still default to pending.
    new_clip, _ = WearableAudioRepo(db).add(
        clip_id="new_after_migration",
        user_id=user_id,
        device_id=device_id,
        session_id=None,
        duration_ms=1000,
        sample_rate=16_000,
        byte_size=44,
        sha256="d" * 64,
        rel_path="legacy/new_after_migration.wav",
    )
    assert new_clip["transcript_status"] == "pending"

    indexes = {
        row[1] for row in db.execute("PRAGMA index_list(wearable_audio_clips)")
    }
    assert {
        "idx_wearable_audio_user",
        "idx_wearable_audio_chain",
        "idx_wearable_audio_transcript_pending",
    } <= indexes

    # Rollback-reapply is safe and keeps existing rows.
    db.execute("DELETE FROM schema_version WHERE version = 34")
    db.commit()
    run_migrations(db)
    assert db.execute(
        "SELECT COUNT(*) FROM wearable_audio_clips WHERE id = 'legacy_clip'"
    ).fetchone()[0] == 1


def test_wearable_config_expansion_keys_defaults_and_ranges():
    expected_defaults = {
        "solo_hr_burst_enabled": True,
        "solo_hr_burst_interval_min": 120,
        "solo_hr_burst_duration_sec": 15,
        "solo_hr_interleave_after_ppg": False,
        "light_enabled": True,
        "light_fifo_latency_us": 60_000_000,
        "pressure_enabled": True,
        "pressure_period_us": 2_000_000,
        "pressure_fifo_latency_us": 60_000_000,
        "motion_gated_imu_enabled": False,
        "gyro_period_us": 40_000,
        "rotation_vector_enabled": False,
        "magnetometer_enabled": False,
        "sync_wifi_prompt_mode": False,
    }
    expected_ranges = {
        "solo_hr_burst_interval_min": (0, 120),
        "solo_hr_burst_duration_sec": (15, 60),
        "light_fifo_latency_us": (0, 600_000_000),
        "pressure_period_us": (100_000, 10_000_000),
        "pressure_fifo_latency_us": (0, 600_000_000),
        "gyro_period_us": (10_000, 1_000_000),
        "ppg_period_us": (10_000, 1_000_000),
        "light_period_us": (100_000, 60_000_000),
    }
    defaults = default_config()
    for key, value in expected_defaults.items():
        spec = CONFIG_SPEC[key]
        assert spec.default == value
        assert spec.scope == "capture"
        assert spec.min_version_code == 4
        assert defaults[key] == value
    for key, (minimum, maximum) in expected_ranges.items():
        spec = CONFIG_SPEC[key]
        assert spec.minimum == minimum
        assert spec.maximum == maximum

    # 0.5.0 capture keys: period knobs added with the battery cadence pass.
    for key, value in {
        "ppg_period_us": 20_000,
        "light_period_us": 1_000_000,
        "pressure_motion_gated": True,
    }.items():
        spec = CONFIG_SPEC[key]
        assert spec.default == value
        assert spec.scope == "capture"
        assert spec.min_version_code == 5
        assert defaults[key] == value
