"""HTTP contract tests for `/v1/wearables`."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import math
import struct
import threading
import time

import pytest
from fastapi import HTTPException

from app.modules.wearables.api import _read_body_capped
from app.auth.pairing import PairingService
from app.db.repositories.users import UserRepo

PREFIX = "/v1/wearables"


class _FakeStreamingRequest:
    """Minimal Request stand-in exposing only headers and an async stream."""

    def __init__(self, parts: list[bytes]) -> None:
        self.headers: dict[str, str] = {}
        self.consumed = 0
        self._parts = parts

    async def stream(self):
        for part in self._parts:
            self.consumed += len(part)
            yield part


def _gzip_ndjson(samples: list[dict[str, object]]) -> tuple[bytes, str]:
    raw = ("\n".join(json.dumps(s) for s in samples) + "\n").encode("utf-8")
    # mtime=0: identical samples must produce identical bytes/sha across calls,
    # mirroring the watch retrying the same file. Without this the replay test
    # flakes whenever the two calls cross a 1-second gzip-mtime boundary.
    gz = gzip.compress(raw, mtime=0)
    return gz, hashlib.sha256(gz).hexdigest()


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


def _second_user_headers(db, user_id: str = "u2") -> dict[str, str]:
    UserRepo(db).create(user_id, user_id=user_id)
    service = PairingService(db)
    token = service.exchange(service.create_code(user_id), f"{user_id}-watch").token
    return {"Authorization": f"Bearer {token}"}


def _ppg_samples(
    anchor_ns: int,
    anchor_utc: int,
    *,
    n: int = 800,
    start_ns: int = 0,
    bpm: float = 75.0,
) -> list[dict[str, object]]:
    samples = []
    for i in range(n):
        t_s = i * 0.01
        val = 520_000.0 + 3500.0 * math.sin(2 * math.pi * (bpm / 60.0) * t_s)
        t_ns = anchor_ns + start_ns + i * 10_000_000
        samples.append(
            {
                "v": 1,
                "s": "ppg_raw",
                "t": t_ns,
                "u": anchor_utc + (start_ns + i * 10_000_000) // 1_000_000,
                "a": 3,
                "x": [round(val, 2)],
                "q": i,
            }
        )
    return samples


def _create_ppg_session(client, auth_headers, session_id: str) -> dict[str, object]:
    payload = _session_payload(session_id)
    payload["streams"] = ["ppg_raw"]
    assert client.post(f"{PREFIX}/sessions", json=payload, headers=auth_headers).status_code == 201
    return payload


def _put_chunk(
    client,
    auth_headers,
    session_id,
    chunk_id,
    sequence,
    samples,
    *,
    stream: str = "ppg_raw",
):
    gz, sha = _gzip_ndjson(samples)
    return client.put(
        f"{PREFIX}/sessions/{session_id}/chunks/{chunk_id}",
        content=gz,
        headers={
            **auth_headers,
            "X-Potaeto-SHA256": sha,
            "X-Potaeto-Stream": stream,
            "X-Potaeto-Sequence": str(sequence),
            "X-Potaeto-Samples": str(len(samples)),
        },
    )


def _put_ppg_chunk(client, auth_headers, session_id, chunk_id, sequence, samples):
    res = _put_chunk(client, auth_headers, session_id, chunk_id, sequence, samples)
    assert res.status_code == 201, res.text
    return res


def _get_fresh_analysis(client, auth_headers, session_id):
    """Poll GET analysis until a non-pending (fresh) summary is served."""
    for _ in range(100):
        res = client.get(f"{PREFIX}/sessions/{session_id}/analysis", headers=auth_headers)
        assert res.status_code == 200, res.text
        body = res.json()
        if not body.get("pending"):
            return body
    raise AssertionError("analysis remained pending")


def _session_payload(session_id: str = "ws_test_001") -> dict[str, object]:
    return {
        "id": session_id,
        "device_pseudonym": "wear-edge-01",
        "schema_version": 1,
        "app_version": "0.1.0",
        "firmware_fingerprint": "vendor/device/device:9/BUILD/1:user/release-keys",
        "os_sdk": 28,
        "profile": "multimodal_experiment",
        "started_at": "2026-12-08T12:00:00Z",
        "tz_offset_min": 330,
        "anchor_utc_ms": 1765195200000,
        "anchor_elapsed_ns": 5000000000,
        "streams": ["accelerometer", "ppg_raw"],
        "manifest": {"note": "contract test"},
        "battery_start": 90,
    }


def test_wearables_requires_auth(client):
    assert client.get(f"{PREFIX}/health").status_code == 401
    assert client.post(f"{PREFIX}/sessions", json=_session_payload()).status_code == 401


def test_session_chunk_upload_idempotency_and_complete(client, auth_headers):
    health = client.get(f"{PREFIX}/health", headers=auth_headers)
    assert health.status_code == 200
    assert health.json()["ok"] is True

    # Create session (201), duplicate replay (200), stream-list growth replays (200,
    # streams are descriptive metadata the watch patches after registration)
    res1 = client.post(f"{PREFIX}/sessions", json=_session_payload(), headers=auth_headers)
    assert res1.status_code == 201
    res2 = client.post(f"{PREFIX}/sessions", json=_session_payload(), headers=auth_headers)
    assert res2.status_code == 200

    grown_replay = _session_payload()
    grown_replay["streams"] = ["accelerometer"]
    grown = client.post(f"{PREFIX}/sessions", json=grown_replay, headers=auth_headers)
    assert grown.status_code == 200
    assert grown.json()["streams"] == ["accelerometer"]

    # Preserve multi-channel vector in ppg_raw chunk
    samples = [
        {
            "v": 1,
            "s": "ppg_raw",
            "t": 5010000000,
            "u": 1765195200010,
            "a": 3,
            "x": [1234.5, 678.0],
            "q": 0,
        },
        {
            "v": 1,
            "s": "ppg_raw",
            "t": 5020000000,
            "u": 1765195200020,
            "a": 3,
            "x": [1239.25, 681.5],
            "q": 1,
        },
    ]
    gz, sha = _gzip_ndjson(samples)
    put_headers = {
        **auth_headers,
        "Content-Type": "application/gzip",
        "X-Potaeto-SHA256": sha,
        "X-Potaeto-Stream": "ppg_raw",
        "X-Potaeto-Sequence": "0",
        "X-Potaeto-Samples": "2",
    }
    put1 = client.put(
        f"{PREFIX}/sessions/ws_test_001/chunks/chk_000",
        content=gz,
        headers=put_headers,
    )
    assert put1.status_code == 201
    assert put1.json()["duplicate"] is False
    assert put1.json()["chunk"]["sample_count"] == 2

    # Replay same chunk -> 200 duplicate
    put2 = client.put(
        f"{PREFIX}/sessions/ws_test_001/chunks/chk_000",
        content=gz,
        headers=put_headers,
    )
    assert put2.status_code == 200
    assert put2.json()["duplicate"] is True

    # Same chunk id with different payload -> 409
    gz_diff, sha_diff = _gzip_ndjson([{**samples[0], "x": [999.0, 1.0]}])
    conflict1 = client.put(
        f"{PREFIX}/sessions/ws_test_001/chunks/chk_000",
        content=gz_diff,
        headers={
            **put_headers,
            "X-Potaeto-SHA256": sha_diff,
            "X-Potaeto-Samples": "1",
        },
    )
    assert conflict1.status_code == 409

    # Same stream + sequence with different chunk id -> 409
    conflict2 = client.put(
        f"{PREFIX}/sessions/ws_test_001/chunks/chk_other",
        content=gz,
        headers=put_headers,
    )
    assert conflict2.status_code == 409

    # Complete session & idempotent replay
    comp = client.post(
        f"{PREFIX}/sessions/ws_test_001/complete",
        json={
            "ended_at": "2026-12-08T12:05:00Z",
            "status": "completed",
            "observed": {"ppg_raw": {"samples": 2, "hz": 100.0}},
            "battery_end": 86,
        },
        headers=auth_headers,
    )
    assert comp.status_code == 200
    assert comp.json()["status"] == "completed"
    assert comp.json()["battery_end"] == 86
    assert len(comp.json()["chunks"]) == 1

    # Conflicting completion -> 409
    comp_bad = client.post(
        f"{PREFIX}/sessions/ws_test_001/complete",
        json={"ended_at": "2026-12-08T12:06:00Z", "status": "abandoned"},
        headers=auth_headers,
    )
    assert comp_bad.status_code == 409

    # Session get returns metadata without file paths
    detail = client.get(f"{PREFIX}/sessions/ws_test_001", headers=auth_headers)
    assert detail.status_code == 200
    assert "rel_path" not in json.dumps(detail.json())


def test_chunk_validation_failures_and_cross_user_isolation(client, api_db, auth_headers):
    other_headers = _second_user_headers(api_db)
    assert (
        client.post(f"{PREFIX}/sessions", json=_session_payload("ws_u1"), headers=auth_headers).status_code
        == 201
    )

    # Cross-user access -> 404
    assert client.get(f"{PREFIX}/sessions/ws_u1", headers=other_headers).status_code == 404

    samples = [
        {"v": 1, "s": "accelerometer", "t": 100, "u": 200, "a": 3, "x": [0.1, 0.2, 9.8], "q": 0}
    ]
    gz, sha = _gzip_ndjson(samples)
    assert (
        client.put(
            f"{PREFIX}/sessions/ws_u1/chunks/chk_0",
            content=gz,
            headers={
                **other_headers,
                "X-Potaeto-SHA256": sha,
                "X-Potaeto-Stream": "accelerometer",
                "X-Potaeto-Sequence": "0",
                "X-Potaeto-Samples": "1",
            },
        ).status_code
        == 404
    )

    # Wrong SHA -> 400
    assert (
        client.put(
            f"{PREFIX}/sessions/ws_u1/chunks/chk_bad_sha",
            content=gz,
            headers={
                **auth_headers,
                "X-Potaeto-SHA256": "0" * 64,
                "X-Potaeto-Stream": "accelerometer",
                "X-Potaeto-Sequence": "0",
                "X-Potaeto-Samples": "1",
            },
        ).status_code
        == 400
    )

    # Corrupt gzip -> 400
    bad_gz = b"not-gzip-bytes"
    assert (
        client.put(
            f"{PREFIX}/sessions/ws_u1/chunks/chk_bad_gz",
            content=bad_gz,
            headers={
                **auth_headers,
                "X-Potaeto-SHA256": hashlib.sha256(bad_gz).hexdigest(),
                "X-Potaeto-Stream": "accelerometer",
                "X-Potaeto-Sequence": "0",
                "X-Potaeto-Samples": "1",
            },
        ).status_code
        == 400
    )

    # Path-like ids rejected -> 422
    assert (
        client.put(
            f"{PREFIX}/sessions/ws_u1/chunks/bad.chunk",
            content=gz,
            headers={
                **auth_headers,
                "X-Potaeto-SHA256": sha,
                "X-Potaeto-Stream": "accelerometer",
                "X-Potaeto-Sequence": "0",
                "X-Potaeto-Samples": "1",
            },
        ).status_code
        == 422
    )

    # Oversized body -> 413
    client.app.state.wearables_store.max_compressed_bytes = 10
    assert (
        client.put(
            f"{PREFIX}/sessions/ws_u1/chunks/chk_big",
            content=gz,
            headers={
                **auth_headers,
                "X-Potaeto-SHA256": sha,
                "X-Potaeto-Stream": "accelerometer",
                "X-Potaeto-Sequence": "0",
                "X-Potaeto-Samples": "1",
            },
        ).status_code
        == 413
    )


def test_chunks_rejected_after_session_sealed_but_duplicates_ack(
    client, auth_headers
):
    """A terminal session rejects new chunks; exact retries stay idempotent.

    The watch only sends /complete once its local backlog is empty, so a new
    chunk after sealing is a protocol error. An exact replay must still get a
    200 duplicate: the watch may retry a chunk whose ack was lost.
    """
    session_id = "ws_sealed_001"
    sess = _create_ppg_session(client, auth_headers, session_id)
    anchor_ns = int(sess["anchor_elapsed_ns"])
    anchor_utc = int(sess["anchor_utc_ms"])
    samples = _ppg_samples(anchor_ns, anchor_utc, n=200)
    assert _put_chunk(client, auth_headers, session_id, "chk_a", 0, samples).status_code == 201

    assert (
        client.post(
            f"{PREFIX}/sessions/{session_id}/complete",
            json={"ended_at": "2026-12-08T12:05:00Z", "status": "completed"},
            headers=auth_headers,
        ).status_code
        == 200
    )

    replay = _put_chunk(client, auth_headers, session_id, "chk_a", 0, samples)
    assert replay.status_code == 200
    assert replay.json()["duplicate"] is True

    late = _put_chunk(
        client,
        auth_headers,
        session_id,
        "chk_late",
        1,
        _ppg_samples(anchor_ns, anchor_utc, n=200, start_ns=20_000_000_000),
    )
    assert late.status_code == 409
    assert "sealed" in late.json()["detail"]
    detail = client.get(f"{PREFIX}/sessions/{session_id}", headers=auth_headers)
    assert [c["chunk_id"] for c in detail.json()["chunks"]] == ["chk_a"]
    assert list(
        client.app.state.wearables_store.root_dir.rglob("*chk_late*")
    ) == []

    # Abandoned sessions are terminal too.
    abandoned_id = "ws_sealed_002"
    _create_ppg_session(client, auth_headers, abandoned_id)
    assert (
        client.post(
            f"{PREFIX}/sessions/{abandoned_id}/complete",
            json={"ended_at": "2026-12-08T12:06:00Z", "status": "abandoned"},
            headers=auth_headers,
        ).status_code
        == 200
    )
    assert (
        _put_chunk(
            client, auth_headers, abandoned_id, "chk_after_abandon", 0,
            _ppg_samples(anchor_ns, anchor_utc, n=200),
        ).status_code
        == 409
    )


def test_chunk_size_cap_enforced_without_content_length(client, auth_headers):
    """A chunked upload with no Content-Length is capped while streaming."""
    session_id = "ws_stream_cap"
    _create_ppg_session(client, auth_headers, session_id)
    client.app.state.wearables_store.max_compressed_bytes = 64

    def _body():
        for _ in range(10):
            yield b"x" * 16

    res = client.put(
        f"{PREFIX}/sessions/{session_id}/chunks/chk_streamed",
        content=_body(),
        headers={
            **auth_headers,
            "X-Potaeto-SHA256": "0" * 64,
            "X-Potaeto-Stream": "ppg_raw",
            "X-Potaeto-Sequence": "0",
            "X-Potaeto-Samples": "1",
        },
    )
    assert res.status_code == 413
    assert res.json()["detail"] == "compressed chunk exceeds maximum size"
    assert list(
        client.app.state.wearables_store.root_dir.rglob("*chk_streamed*")
    ) == []


def test_audio_size_cap_enforced_without_content_length(client, auth_headers):
    """Audio uploads share the streaming cap instead of buffering the body."""
    client.app.state.wearables_store.max_compressed_bytes = 64

    def _body():
        for _ in range(10):
            yield b"x" * 16

    res = client.post(
        f"{PREFIX}/audio?clip_id=wclip_streamed",
        content=_body(),
        headers={**auth_headers, "X-Potaeto-SHA256": "0" * 64},
    )
    assert res.status_code == 413
    assert res.json()["detail"] == "audio clip exceeds maximum size"
    assert list(
        client.app.state.wearables_store.root_dir.rglob("*wclip_streamed*")
    ) == []


def test_read_body_capped_stops_after_limit():
    """The cap is enforced while reading, not after buffering the whole body."""
    request = _FakeStreamingRequest([b"a" * 10, b"b" * 10, b"c" * 10, b"d" * 10])
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(_read_body_capped(request, 25, detail="too large"))
    assert excinfo.value.status_code == 413
    # The fourth piece is never pulled once the third crosses the cap.
    assert request.consumed == 30

    exact = _FakeStreamingRequest([b"a" * 10, b"b" * 15])
    assert asyncio.run(_read_body_capped(exact, 25, detail="too large")) == (
        b"a" * 10 + b"b" * 15
    )


def test_analyze_requires_auth_and_is_user_scoped(client, api_db, auth_headers):
    session_id = "ws_analyze_scope"
    _create_ppg_session(client, auth_headers, session_id)

    assert client.post(f"{PREFIX}/sessions/{session_id}/analyze").status_code == 401

    other_headers = _second_user_headers(api_db)
    foreign = client.post(
        f"{PREFIX}/sessions/{session_id}/analyze", headers=other_headers
    )
    assert foreign.status_code == 404
    assert foreign.json()["detail"] == "wearable session not found"

    unknown = client.post(f"{PREFIX}/sessions/ws_missing/analyze", headers=auth_headers)
    assert unknown.status_code == 404


def test_analyze_empty_session_returns_zeroed_summary(client, auth_headers):
    """Analyzing an empty session is valid, not a 404.

    POST /analyze is async (202 pending); the resulting summary is zeroed
    (chunk_count 0, no derived HR/motion/GPS metrics). 404 stays reserved
    for missing or foreign sessions.
    """
    session_id = "ws_empty_analyze"
    _create_ppg_session(client, auth_headers, session_id)

    res = client.post(f"{PREFIX}/sessions/{session_id}/analyze", headers=auth_headers)
    assert res.status_code == 202
    assert res.json()["status"] == "pending"
    body = _get_fresh_analysis(client, auth_headers, session_id)
    assert body["session_id"] == session_id
    assert body["chunk_count"] == 0
    assert body["chunks_used"] == 0
    assert body["hr_bpm_est"] is None
    assert body["motion_rms"] is None
    assert body["marker_count"] == 0
    assert body["series"]["ppg_filtered"] == []


def test_inventory_and_command_roundtrip(client, auth_headers):
    inv = client.put(
        f"{PREFIX}/inventory",
        json={"inventory": {"os_sdk": 28, "sensors": [{"type": 65572}]}},
        headers=auth_headers,
    )
    assert inv.status_code == 200
    got = client.get(f"{PREFIX}/inventory", headers=auth_headers)
    assert got.status_code == 200
    assert got.json()["inventory"]["os_sdk"] == 28

    # Reject disallowed action (422 pydantic literal)
    bad = client.post(
        f"{PREFIX}/commands",
        json={"action": "exec_shell", "parameters": {"cmd": "id"}},
        headers=auth_headers,
    )
    assert bad.status_code == 422

    created = client.post(
        f"{PREFIX}/commands",
        json={"action": "haptic_pattern", "parameters": {"pattern_id": "attention"}},
        headers=auth_headers,
    )
    assert created.status_code == 201
    cmd_id = created.json()["id"]

    polled = client.get(f"{PREFIX}/commands?after=0", headers=auth_headers)
    assert polled.status_code == 200
    assert [c["id"] for c in polled.json()["commands"]] == [cmd_id]

    acked = client.post(
        f"{PREFIX}/commands/{cmd_id}/ack",
        json={"accepted": True, "result": {"duration_ms": 120}},
        headers=auth_headers,
    )
    assert acked.status_code == 200
    assert acked.json()["status"] == "acked"


def test_dsp_analysis_overview_pair_code_and_audio(client, auth_headers):
    import math
    import struct

    # Create session with synthetic 72 BPM PPG signal at 100 Hz (10s) + accel + markers
    sess = _session_payload("ws_dsp_001")
    sess["streams"] = ["ppg_raw", "accelerometer", "event_marker"]
    assert client.post(f"{PREFIX}/sessions", json=sess, headers=auth_headers).status_code == 201

    anchor_ns = int(sess["anchor_elapsed_ns"])
    anchor_utc = int(sess["anchor_utc_ms"])
    ppg_samples = []
    acc_samples = []
    for i in range(1000):
        t_s = i * 0.01
        t_ns = anchor_ns + i * 10_000_000
        u_ms = anchor_utc + i * 10
        # 72 BPM = 1.2 Hz pulse wave + slow respiratory baseline drift
        val = 500_000.0 + 3000.0 * math.sin(2 * math.pi * 1.2 * t_s) + 600.0 * math.sin(2 * math.pi * 0.25 * t_s)
        ppg_samples.append({"v": 1, "s": "ppg_raw", "t": t_ns, "u": u_ms, "a": 3, "x": [round(val, 2), 0.0, 128.0], "q": i})
        if i % 2 == 0:
            acc_samples.append({"v": 1, "s": "accelerometer", "t": t_ns, "u": u_ms, "a": 3, "x": [0.1, 0.2, 9.8], "q": i // 2})

    for stream_name, chunk_id, samples in [
        ("ppg_raw", "chk_ppg", ppg_samples),
        ("accelerometer", "chk_acc", acc_samples),
        ("event_marker", "chk_mk", [{"v": 1, "s": "event_marker", "t": anchor_ns + 2_000_000_000, "u": anchor_utc + 2000, "a": 3, "x": [1.0, 1.0], "q": 0}]),
    ]:
        gz, sha = _gzip_ndjson(samples)
        assert (
            client.put(
                f"{PREFIX}/sessions/ws_dsp_001/chunks/{chunk_id}",
                content=gz,
                headers={
                    **auth_headers,
                    "X-Potaeto-SHA256": sha,
                    "X-Potaeto-Stream": stream_name,
                    "X-Potaeto-Sequence": "0",
                    "X-Potaeto-Samples": str(len(samples)),
                },
            ).status_code
            == 201
        )

    done = client.post(
        f"{PREFIX}/sessions/ws_dsp_001/complete",
        json={"ended_at": "2026-12-08T12:00:10Z", "status": "completed", "battery_end": 88},
        headers=auth_headers,
    )
    assert done.status_code == 200

    analysis = client.get(f"{PREFIX}/sessions/ws_dsp_001/analysis", headers=auth_headers)
    assert analysis.status_code == 200
    a = analysis.json()
    # Gated session HR only: this short burst cannot reach tier-pass
    # (>=15 IBIs for RMSSD gating), so hr_bpm_est is None and the raw
    # estimate lives in hr_bpm_est_ppg_raw.
    assert a["hr_bpm_est"] is None
    assert 68.0 <= a["hr_bpm_est_ppg_raw"] <= 76.0
    assert a["hrv_rmssd_ms"] is None
    assert a["ibi_count"] == 0
    assert a["ibi_count_ppg_raw"] >= 8
    assert a["ppg_sqi"] >= 0.7
    assert a["marker_count"] == 1
    assert len(a["series"]["ppg_filtered"]) > 10

    pair = client.post(f"{PREFIX}/pair-code", headers=auth_headers)
    assert pair.status_code == 200
    assert len(pair.json()["code"]) == 32

    # Valid minimal WAV header upload & download
    pcm = b"\x00\x00" * 160
    wav_hdr = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ", 16, 1, 1, 16000, 32000, 2, 16, b"data", len(pcm))
    wav_bytes = wav_hdr + pcm
    wav_sha = hashlib.sha256(wav_bytes).hexdigest()
    up = client.post(
        f"{PREFIX}/audio?clip_id=wclip_01&session_id=ws_dsp_001&duration_ms=100&sample_rate=16000",
        content=wav_bytes,
        headers={**auth_headers, "X-Potaeto-SHA256": wav_sha},
    )
    assert up.status_code == 201
    dl = client.get(f"{PREFIX}/audio/wclip_01.wav", headers=auth_headers)
    assert dl.status_code == 200
    assert dl.content == wav_bytes

    ov = client.get(f"{PREFIX}/overview", headers=auth_headers)
    assert ov.status_code == 200
    ov_json = ov.json()
    assert any(s["id"] == "ws_dsp_001" and s["analytics"] is not None for s in ov_json["sessions"])
    assert len(ov_json["audio_clips"]) == 1


def test_duty_cycled_ppg_bursts_and_live_sync_reanalysis(client, auth_headers):
    import math

    # Continuous eco session with two 8s 75 BPM PPG bursts separated by a 15-minute gap
    sess = _session_payload("ws_eco_burst_001")
    sess["profile"] = "eco_continuous"
    sess["streams"] = ["accelerometer", "ppg_raw"]
    assert client.post(f"{PREFIX}/sessions", json=sess, headers=auth_headers).status_code == 201

    anchor_ns = int(sess["anchor_elapsed_ns"])
    anchor_utc = int(sess["anchor_utc_ms"])

    burst1 = []
    burst2 = []
    for i in range(800):
        t1_s = i * 0.01
        val1 = 520_000.0 + 3500.0 * math.sin(2 * math.pi * 1.25 * t1_s)
        burst1.append({"v": 1, "s": "ppg_raw", "t": anchor_ns + i * 10_000_000, "u": anchor_utc + i * 10, "a": 3, "x": [round(val1, 2)], "q": i})

        t2_offset_ns = 900_000_000_000 + i * 10_000_000  # 15 minutes later
        val2 = 520_000.0 + 3500.0 * math.sin(2 * math.pi * 1.25 * t1_s)
        burst2.append({"v": 1, "s": "ppg_raw", "t": anchor_ns + t2_offset_ns, "u": anchor_utc + t2_offset_ns // 1_000_000, "a": 3, "x": [round(val2, 2)], "q": 800 + i})

    gz1, sha1 = _gzip_ndjson(burst1)
    assert client.put(
        f"{PREFIX}/sessions/ws_eco_burst_001/chunks/chk_b1",
        content=gz1,
        headers={**auth_headers, "X-Potaeto-SHA256": sha1, "X-Potaeto-Stream": "ppg_raw", "X-Potaeto-Sequence": "0", "X-Potaeto-Samples": str(len(burst1))},
    ).status_code == 201

    # Sync #1 while recording is still active (async analyze -> poll GET)
    first_analysis = client.post(f"{PREFIX}/sessions/ws_eco_burst_001/analyze", headers=auth_headers)
    assert first_analysis.status_code == 202
    assert first_analysis.json()["status"] == "pending"
    a1 = _get_fresh_analysis(client, auth_headers, "ws_eco_burst_001")
    assert a1["chunk_count"] == 1
    assert a1["ppg_bursts"] == 1
    # 8s bursts yield <15 IBIs -> tier low -> gated hr_bpm_est is None;
    # the raw estimate is preserved in hr_bpm_est_ppg_raw.
    assert a1["hr_bpm_est"] is None
    assert 70.0 <= a1["hr_bpm_est_ppg_raw"] <= 80.0

    # Sync #2: second chunk arrives later -> cache automatically invalidates when chunk_count changes
    gz2, sha2 = _gzip_ndjson(burst2)
    assert client.put(
        f"{PREFIX}/sessions/ws_eco_burst_001/chunks/chk_b2",
        content=gz2,
        headers={**auth_headers, "X-Potaeto-SHA256": sha2, "X-Potaeto-Stream": "ppg_raw", "X-Potaeto-Sequence": "1", "X-Potaeto-Samples": str(len(burst2))},
    ).status_code == 201

    a2 = _get_fresh_analysis(client, auth_headers, "ws_eco_burst_001")
    assert a2["chunk_count"] == 2
    assert a2["ppg_bursts"] == 2
    assert a2["hr_bpm_est"] is None
    assert 70.0 <= a2["hr_bpm_est_ppg_raw"] <= 80.0

    # set_config downlink command accepted cleanly
    cfg = client.post(
        f"{PREFIX}/commands",
        json={"action": "set_config", "parameters": {"sync_interval_min": 60, "ppg_burst_interval_min": 30}, "ttl_sec": 300},
        headers=auth_headers,
    )
    assert cfg.status_code == 201
    assert cfg.json()["action"] == "set_config"

    # sync_interval_min=0 is the manual-sync-only policy and is accepted.
    manual_cfg = client.post(
        f"{PREFIX}/commands",
        json={"action": "set_config", "parameters": {"sync_interval_min": 0}},
        headers=auth_headers,
    )
    assert manual_cfg.status_code == 201
    assert manual_cfg.json()["parameters"]["sync_interval_min"] == 0

    # Every allow-listed key is accepted together.
    full_cfg = client.post(
        f"{PREFIX}/commands",
        json={
            "action": "set_config",
            "parameters": {
                "sync_interval_min": 30,
                "ppg_burst_interval_min": 0,
                "eco_store_and_forward": False,
                "active_poll_enabled": True,
                "haptics_muted": True,
                "profile": "eco_continuous",
            },
        },
        headers=auth_headers,
    )
    assert full_cfg.status_code == 201

    # Server-side allow-list: unknown keys, wrong types, out-of-range values,
    # and unknown profiles are all rejected with 400 before reaching the watch.
    for bad_params in (
        {"sync_interval_min": 60, "reboot_now": True},
        {"sync_interval_min": -1},
        {"sync_interval_min": 181},
        {"sync_interval_min": 5},  # radio guardrail: 0 or 15..180 only
        {"ppg_burst_interval_min": 121},
        {"sync_interval_min": True},
        {"eco_store_and_forward": "yes"},
        {"profile": "root_shell"},
    ):
        bad_cfg = client.post(
            f"{PREFIX}/commands",
            json={"action": "set_config", "parameters": bad_params},
            headers=auth_headers,
        )
        assert bad_cfg.status_code == 400, bad_params


def test_audio_cross_user_clip_id_conflicts_without_metadata_leak(
    client, api_db, auth_headers
):
    owner_wav = _wav_bytes(1)
    owner_sha = hashlib.sha256(owner_wav).hexdigest()
    first = client.post(
        f"{PREFIX}/audio?clip_id=wclip_shared&duration_ms=100&sample_rate=16000",
        content=owner_wav,
        headers={**auth_headers, "X-Potaeto-SHA256": owner_sha},
    )
    assert first.status_code == 201
    owner_row = first.json()
    assert owner_row["user_id"] == "auth-user"

    other_headers = _second_user_headers(api_db)
    other_wav = _wav_bytes(2)
    conflict = client.post(
        f"{PREFIX}/audio?clip_id=wclip_shared&duration_ms=100&sample_rate=16000",
        content=other_wav,
        headers={
            **other_headers,
            "X-Potaeto-SHA256": hashlib.sha256(other_wav).hexdigest(),
        },
    )
    assert conflict.status_code == 409
    # The foreign row's metadata must never appear in the error response.
    body = conflict.text
    for secret in (
        owner_row["user_id"],
        owner_row["device_id"],
        owner_row["sha256"],
        owner_row["rel_path"],
    ):
        assert secret not in body

    # The owner's clip is untouched, the other user has no clip, and no
    # second (orphaned) file was written for the rejected upload.
    download = client.get(f"{PREFIX}/audio/wclip_shared.wav", headers=auth_headers)
    assert download.status_code == 200
    assert download.content == owner_wav
    assert client.get(f"{PREFIX}/audio", headers=other_headers).json()["clips"] == []
    store_root = client.app.state.wearables_store.root_dir
    assert len(list(store_root.rglob("wclip_shared.wav"))) == 1


def test_audio_session_must_belong_to_caller(client, api_db, auth_headers):
    assert (
        client.post(
            f"{PREFIX}/sessions",
            json=_session_payload("ws_audio_owner"),
            headers=auth_headers,
        ).status_code
        == 201
    )
    other_headers = _second_user_headers(api_db)
    wav = _wav_bytes(3)
    sha = hashlib.sha256(wav).hexdigest()

    foreign = client.post(
        f"{PREFIX}/audio?clip_id=wclip_foreign_sess&session_id=ws_audio_owner",
        content=wav,
        headers={**other_headers, "X-Potaeto-SHA256": sha},
    )
    assert foreign.status_code == 404
    assert foreign.json()["error"]["code"] == "not_found"

    unknown = client.post(
        f"{PREFIX}/audio?clip_id=wclip_unknown_sess&session_id=ws_missing",
        content=wav,
        headers={**other_headers, "X-Potaeto-SHA256": sha},
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "not_found"

    assert client.get(f"{PREFIX}/audio", headers=other_headers).json()["clips"] == []
    store_root = client.app.state.wearables_store.root_dir
    assert list(store_root.rglob("wclip_foreign_sess.wav")) == []
    assert list(store_root.rglob("wclip_unknown_sess.wav")) == []


def test_audio_owner_upload_is_idempotent_and_content_conflicts(client, auth_headers):
    wav = _wav_bytes(4)
    sha = hashlib.sha256(wav).hexdigest()
    first = client.post(
        f"{PREFIX}/audio?clip_id=wclip_idem",
        content=wav,
        headers={**auth_headers, "X-Potaeto-SHA256": sha},
    )
    assert first.status_code == 201

    replay = client.post(
        f"{PREFIX}/audio?clip_id=wclip_idem",
        content=wav,
        headers={**auth_headers, "X-Potaeto-SHA256": sha},
    )
    assert replay.status_code == 200
    assert replay.json()["id"] == "wclip_idem"
    assert replay.json()["sha256"] == sha

    other_wav = _wav_bytes(5)
    conflicting = client.post(
        f"{PREFIX}/audio?clip_id=wclip_idem",
        content=other_wav,
        headers={
            **auth_headers,
            "X-Potaeto-SHA256": hashlib.sha256(other_wav).hexdigest(),
        },
    )
    assert conflicting.status_code == 409

    clips = client.get(f"{PREFIX}/audio", headers=auth_headers).json()["clips"]
    assert [c["id"] for c in clips] == ["wclip_idem"]


def test_audio_download_and_list_are_user_scoped(client, api_db, auth_headers):
    wav = _wav_bytes(6)
    sha = hashlib.sha256(wav).hexdigest()
    assert (
        client.post(
            f"{PREFIX}/audio?clip_id=wclip_private",
            content=wav,
            headers={**auth_headers, "X-Potaeto-SHA256": sha},
        ).status_code
        == 201
    )

    other_headers = _second_user_headers(api_db)
    assert (
        client.get(f"{PREFIX}/audio/wclip_private.wav", headers=other_headers).status_code
        == 404
    )
    assert client.get(f"{PREFIX}/audio", headers=other_headers).json()["clips"] == []

    mine = client.get(f"{PREFIX}/audio/wclip_private.wav", headers=auth_headers)
    assert mine.status_code == 200
    assert mine.content == wav



def test_corrupt_or_missing_chunk_is_isolated_and_invalidates_cache(
    client, auth_headers
):
    session_id = "ws_corrupt_001"
    sess = _create_ppg_session(client, auth_headers, session_id)
    anchor_ns = int(sess["anchor_elapsed_ns"])
    anchor_utc = int(sess["anchor_utc_ms"])
    _put_ppg_chunk(
        client, auth_headers, session_id, "chk_a", 0,
        _ppg_samples(anchor_ns, anchor_utc, n=800),
    )
    _put_ppg_chunk(
        client, auth_headers, session_id, "chk_b", 1,
        _ppg_samples(anchor_ns, anchor_utc, n=800, start_ns=20_000_000_000),
    )
    complete = client.post(
        f"{PREFIX}/sessions/{session_id}/complete",
        json={"ended_at": "2026-12-08T12:05:00Z", "status": "completed"},
        headers=auth_headers,
    )
    assert complete.status_code == 200

    first = client.get(f"{PREFIX}/sessions/{session_id}/analysis", headers=auth_headers)
    assert first.status_code == 200
    assert first.json()["chunks_used"] == 2
    assert first.json()["chunks_failed"] == 0

    store_root = client.app.state.wearables_store.root_dir
    chunk_files = sorted(store_root.rglob("*.ndjson.gz"))
    assert len(chunk_files) == 2
    original = chunk_files[0].read_bytes()
    chunk_files[0].write_bytes(b"this is not gzip")

    # GET (stale-cache path), POST /analyze (202) and POST /complete must all
    # survive a corrupt chunk instead of raising a 500 forever. The first GET
    # after corruption serves the previous summary marked stale+pending.
    stale = client.get(f"{PREFIX}/sessions/{session_id}/analysis", headers=auth_headers)
    assert stale.status_code == 200
    assert stale.json().get("stale") is True
    assert stale.json().get("pending") is True

    fresh = _get_fresh_analysis(client, auth_headers, session_id)
    assert fresh["chunks_failed"] == 1
    assert fresh["chunks_used"] == 1

    analyze_res = client.post(f"{PREFIX}/sessions/{session_id}/analyze", headers=auth_headers)
    assert analyze_res.status_code in (200, 202)
    complete_res = client.post(
        f"{PREFIX}/sessions/{session_id}/complete",
        json={"ended_at": "2026-12-08T12:05:00Z", "status": "completed"},
        headers=auth_headers,
    )
    assert complete_res.status_code == 200
    # The corrupt summary is cached under the corrupt file's fingerprint and
    # still serves a 200 on the next GET.
    again = _get_fresh_analysis(client, auth_headers, session_id)
    assert again["chunks_failed"] == 1

    # Restoring the file changes the content fingerprint, so the cache is
    # invalidated and the chunk is used again.
    chunk_files[0].write_bytes(original)
    fixed = _get_fresh_analysis(client, auth_headers, session_id)
    assert fixed["chunks_failed"] == 0
    assert fixed["chunks_used"] == 2

    # A file that disappears is recorded as missing, not silently skipped.
    chunk_files[1].unlink()
    missing = _get_fresh_analysis(client, auth_headers, session_id)
    assert missing["chunks_missing"] == 1
    assert missing["chunks_failed"] == 0


def test_overview_does_not_serve_stale_analytics(client, auth_headers):
    session_id = "ws_overview_001"
    sess = _create_ppg_session(client, auth_headers, session_id)
    anchor_ns = int(sess["anchor_elapsed_ns"])
    anchor_utc = int(sess["anchor_utc_ms"])
    _put_ppg_chunk(
        client, auth_headers, session_id, "chk_a", 0,
        _ppg_samples(anchor_ns, anchor_utc, n=800),
    )
    # Cache analytics for the current chunk set while the session is live.
    assert (
        client.post(
            f"{PREFIX}/sessions/{session_id}/analyze", headers=auth_headers
        ).status_code
        == 202
    )
    _get_fresh_analysis(client, auth_headers, session_id)

    def _overview_analytics():
        res = client.get(f"{PREFIX}/overview", headers=auth_headers)
        assert res.status_code == 200
        row = next(s for s in res.json()["sessions"] if s["id"] == session_id)
        return row["analytics"]

    fresh = _overview_analytics()
    assert fresh is not None
    assert fresh["chunk_count"] == 1

    # A new chunk arrives after the cached analysis: the overview must not
    # present analytics computed from the old chunk set.
    _put_ppg_chunk(
        client, auth_headers, session_id, "chk_b", 1,
        _ppg_samples(anchor_ns, anchor_utc, n=800, start_ns=20_000_000_000),
    )
    assert _overview_analytics() is None

    assert (
        client.post(
            f"{PREFIX}/sessions/{session_id}/analyze", headers=auth_headers
        ).status_code
        == 202
    )
    _get_fresh_analysis(client, auth_headers, session_id)
    refreshed = _overview_analytics()
    assert refreshed is not None
    assert refreshed["chunk_count"] == 2


def _auth_device_id(client, auth_headers) -> str:
    health = client.get(f"{PREFIX}/health", headers=auth_headers)
    assert health.status_code == 200
    return health.json()["device_id"]


def test_device_config_envelope_since_put_ack_overview_rollback(client, auth_headers):
    device_id = _auth_device_id(client, auth_headers)

    # Watch envelope: seeded defaults at revision 1.
    res = client.get(f"{PREFIX}/config", headers=auth_headers)
    assert res.status_code == 200
    body = res.json()
    assert body["device_id"] == device_id
    assert body["config_revision"] == 1
    assert body["desired_revision"] == 1
    assert body["config_schema"] == 1
    assert body["min_app_version_code"] == 4
    assert len(body["config_sha256"]) == 64
    assert body["unsupported_keys"] == []
    assert body["config"]["profile"] == "eco_continuous"
    assert body["config"]["sync_interval_min"] == 0
    assert body["config"]["ppg_burst_interval_min"] == 15
    assert body["config"]["haptics_muted"] is False
    assert body["ack_status"] == "pending"
    assert body["applied_revision"] is None

    # Unchanged short-circuit carries no config payload.
    same = client.get(f"{PREFIX}/config?since_revision=1", headers=auth_headers)
    assert same.status_code == 200
    assert same.json()["unchanged"] is True
    assert same.json()["config_revision"] == 1
    assert "config" not in same.json()

    # PUT round-trip (unknown app version -> legacy wake-hint for sync key).
    put = client.put(
        f"{PREFIX}/devices/{device_id}/config",
        json={
            "overrides": {"sync_interval_min": 30, "battery_low_pct": 20},
            "base_revision": 1,
        },
        headers=auth_headers,
    )
    assert put.status_code == 200, put.text
    assert put.json()["config_revision"] == 2
    assert put.json()["config"]["sync_interval_min"] == 30
    assert put.json()["desired_config"]["battery_low_pct"] == 20
    assert put.json()["legacy_wake_hint_enqueued"] is True

    cmds = client.get(f"{PREFIX}/commands?after=0", headers=auth_headers)
    assert cmds.status_code == 200
    hints = [c for c in cmds.json()["commands"] if c["action"] == "set_config"]
    assert len(hints) == 1
    assert hints[0]["parameters"] == {"sync_interval_min": 30}
    assert hints[0]["expires_at"] > hints[0]["issued_at"]

    got = client.get(f"{PREFIX}/devices/{device_id}/config", headers=auth_headers)
    assert got.status_code == 200
    assert got.json()["desired_revision"] == 2
    assert got.json()["desired_config"]["sync_interval_min"] == 30
    assert got.json()["spec"]["sync_interval_min"]["default"] == 0

    # Stale base_revision -> 409; guardrail -> 422; unknown key -> 400.
    stale = client.put(
        f"{PREFIX}/devices/{device_id}/config",
        json={"overrides": {"sync_interval_min": 60}, "base_revision": 1},
        headers=auth_headers,
    )
    assert stale.status_code == 409
    guardrail = client.put(
        f"{PREFIX}/devices/{device_id}/config",
        json={"overrides": {"sync_interval_min": 5}},
        headers=auth_headers,
    )
    assert guardrail.status_code == 422
    bad = client.put(
        f"{PREFIX}/devices/{device_id}/config",
        json={"overrides": {"reboot_now": True}},
        headers=auth_headers,
    )
    assert bad.status_code == 400

    # Ack flow is idempotent per revision.
    ack = client.post(
        f"{PREFIX}/config/ack",
        json={
            "revision": 2,
            "ack_status": "applied",
            "applied_config": {"sync_interval_min": 30},
            "detail": {"applied": ["sync_interval_min"]},
        },
        headers=auth_headers,
    )
    assert ack.status_code == 200, ack.text
    assert ack.json()["ack_status"] == "applied"
    assert ack.json()["applied_revision"] == 2
    replay = client.post(
        f"{PREFIX}/config/ack",
        json={"revision": 2, "ack_status": "applied"},
        headers=auth_headers,
    )
    assert replay.status_code == 200
    assert replay.json()["last_ack_at"] == ack.json()["last_ack_at"]

    # Overview surfaces desired-vs-applied status per device.
    overview = client.get(f"{PREFIX}/overview", headers=auth_headers)
    assert overview.status_code == 200
    match = next(
        c for c in overview.json()["device_configs"] if c["device_id"] == device_id
    )
    assert match == {
        "device_id": device_id,
        "desired_revision": 2,
        "applied_revision": 2,
        "ack_status": "applied",
        "updated_at": match["updated_at"],
        "last_ack_at": match["last_ack_at"],
    }
    assert match["last_ack_at"] is not None

    # Rollback to revision 1 lands as a new desired revision 3.
    rolled = client.post(
        f"{PREFIX}/devices/{device_id}/config/rollback",
        json={"revision": 1},
        headers=auth_headers,
    )
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()["desired_revision"] == 3
    assert rolled.json()["desired_config"]["sync_interval_min"] == 0
    assert rolled.json()["ack_status"] == "pending"
    assert rolled.json()["applied_revision"] == 2

    history = client.get(
        f"{PREFIX}/devices/{device_id}/config/history", headers=auth_headers
    )
    assert history.status_code == 200
    entries = history.json()["history"]
    assert [e["revision"] for e in entries] == [3, 2, 1]
    assert entries[0]["source"] == "rollback"
    assert entries[1]["source"] == "api"

    # Foreign/missing devices are 404 on every device-scoped route.
    assert client.get(
        f"{PREFIX}/devices/dev_missing/config", headers=auth_headers
    ).status_code == 404
    assert client.put(
        f"{PREFIX}/devices/dev_missing/config",
        json={"overrides": {"sync_interval_min": 30}},
        headers=auth_headers,
    ).status_code == 404
    assert client.get(
        f"{PREFIX}/devices/dev_missing/config/history", headers=auth_headers
    ).status_code == 404


def test_no_legacy_wake_hint_for_generic_config_devices(client, auth_headers):
    device_id = _auth_device_id(client, auth_headers)
    payload = _session_payload("ws_cfg_v4")
    payload["app_version"] = "0.4.0"
    assert client.post(f"{PREFIX}/sessions", json=payload, headers=auth_headers).status_code == 201

    put = client.put(
        f"{PREFIX}/devices/{device_id}/config",
        json={"overrides": {"sync_interval_min": 60}},
        headers=auth_headers,
    )
    assert put.status_code == 200, put.text
    assert put.json()["legacy_wake_hint_enqueued"] is False
    assert put.json()["legacy_command_id"] is None

    cmds = client.get(f"{PREFIX}/commands?after=0", headers=auth_headers)
    assert cmds.json()["commands"] == []


def test_complete_returns_fast_and_schedules_background_analysis(
    client, auth_headers, monkeypatch
):
    """`/complete` seals + returns SessionOut without blocking on slow DSP."""
    import app.modules.wearables.api as wearables_api
    import app.modules.wearables.rollups as rollups_mod
    from app.modules.wearables.rollups import is_analysis_pending

    session_id = "ws_complete_async"
    sess = _create_ppg_session(client, auth_headers, session_id)
    _put_ppg_chunk(
        client, auth_headers, session_id, "chk_a", 0,
        _ppg_samples(int(sess["anchor_elapsed_ns"]), int(sess["anchor_utc_ms"]), n=200),
    )

    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def blocking_stub(db, store, *, session_id, user_id):
        calls.append(session_id)
        started.set()
        release.wait(timeout=10)
        return {"session_id": session_id}

    monkeypatch.setattr(rollups_mod, "analyze_and_persist", blocking_stub)

    def _forbidden_sync(*args, **kwargs):
        raise AssertionError("/complete must not run analysis synchronously")

    monkeypatch.setattr(wearables_api, "run_analysis_sync", _forbidden_sync)

    db = client.app.state.db
    user_id = client.get(f"{PREFIX}/health", headers=auth_headers).json()["user_id"]
    try:
        began = time.monotonic()
        res = client.post(
            f"{PREFIX}/sessions/{session_id}/complete",
            json={"ended_at": "2026-12-08T12:05:00Z", "status": "completed"},
            headers=auth_headers,
        )
        elapsed = time.monotonic() - began
        assert res.status_code == 200, res.text
        assert elapsed < 5  # the stub is still blocked; sync DSP would wait it out
        assert res.json()["status"] == "completed"
        assert len(res.json()["chunks"]) == 1
        assert started.wait(timeout=5)
        assert calls == [session_id]
        assert is_analysis_pending(db, session_id=session_id, user_id=user_id) is True
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not is_analysis_pending(db, session_id=session_id, user_id=user_id):
            break
        time.sleep(0.05)
    else:
        raise AssertionError("background analysis never cleared pending")


def test_recomplete_unchanged_fingerprint_skips_changed_recomputes_async(
    client, auth_headers, monkeypatch
):
    import app.modules.wearables.rollups as rollups_mod
    from app.modules.wearables.rollups import is_analysis_pending

    session_id = "ws_complete_idem"
    sess = _create_ppg_session(client, auth_headers, session_id)
    _put_ppg_chunk(
        client, auth_headers, session_id, "chk_a", 0,
        _ppg_samples(int(sess["anchor_elapsed_ns"]), int(sess["anchor_utc_ms"]), n=200),
    )
    payload = {"ended_at": "2026-12-08T12:05:00Z", "status": "completed"}
    assert client.post(
        f"{PREFIX}/sessions/{session_id}/complete", json=payload, headers=auth_headers
    ).status_code == 200
    _get_fresh_analysis(client, auth_headers, session_id)

    db = client.app.state.db
    user_id = client.get(f"{PREFIX}/health", headers=auth_headers).json()["user_id"]
    recomputed = threading.Event()
    calls: list[str] = []

    def counting_stub(db_, store, *, session_id, user_id):
        calls.append(session_id)
        recomputed.set()
        return {"session_id": session_id}

    monkeypatch.setattr(rollups_mod, "analyze_and_persist", counting_stub)

    # Unchanged fingerprint: re-complete schedules nothing.
    assert client.post(
        f"{PREFIX}/sessions/{session_id}/complete", json=payload, headers=auth_headers
    ).status_code == 200
    time.sleep(0.3)
    assert calls == []
    assert not recomputed.is_set()

    # Changed on-disk chunk => changed fingerprint => async recompute.
    chunk_files = sorted(
        client.app.state.wearables_store.root_dir.rglob("*.ndjson.gz")
    )
    assert len(chunk_files) == 1
    chunk_files[0].write_bytes(b"changed-content-different-size")
    assert client.post(
        f"{PREFIX}/sessions/{session_id}/complete", json=payload, headers=auth_headers
    ).status_code == 200
    assert recomputed.wait(timeout=5)
    assert calls == [session_id]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not is_analysis_pending(db, session_id=session_id, user_id=user_id):
            break
        time.sleep(0.05)
    else:
        raise AssertionError("background recompute never cleared pending")


def test_wearables_json_body_cap_and_field_guards(client, auth_headers):
    big = "x" * (1024 * 1024 + 16)
    oversized_inv = client.put(
        f"{PREFIX}/inventory",
        json={"inventory": {"blob": big}},
        headers=auth_headers,
    )
    assert oversized_inv.status_code == 413, oversized_inv.text

    manifest_payload = _session_payload("ws_big_manifest")
    manifest_payload["manifest"] = {"blob": big}
    oversized_sess = client.post(
        f"{PREFIX}/sessions", json=manifest_payload, headers=auth_headers
    )
    assert oversized_sess.status_code == 413, oversized_sess.text

    # Under the 1 MiB body cap, free-form fields are capped at 256 KiB (400).
    medium = "x" * (300 * 1024)
    inv400 = client.put(
        f"{PREFIX}/inventory",
        json={"inventory": {"blob": medium}},
        headers=auth_headers,
    )
    assert inv400.status_code == 400, inv400.text

    medium_payload = _session_payload("ws_medium_manifest")
    medium_payload["manifest"] = {"blob": medium}
    sess400 = client.post(
        f"{PREFIX}/sessions", json=medium_payload, headers=auth_headers
    )
    assert sess400.status_code == 400, sess400.text

    # Normal payloads unaffected.
    ok_inv = client.put(
        f"{PREFIX}/inventory",
        json={"inventory": {"os_sdk": 28}},
        headers=auth_headers,
    )
    assert ok_inv.status_code == 200
    ok_sess = client.post(
        f"{PREFIX}/sessions", json=_session_payload("ws_small_ok"), headers=auth_headers
    )
    assert ok_sess.status_code == 201

    # Middleware is scoped to /v1/wearables: an oversized non-wearables body
    # reaches its own handler (401 here), not the 413 cap.
    other = client.post("/v1/notes", json={"title": big, "content": "x"})
    assert other.status_code != 413


def test_overview_skips_non_wearable_devices_and_exposes_server_time_ms(
    client, auth_headers, db
):
    from app.auth.pairing import hash_token

    # Add an unrelated non-wearable API device for the same user.
    db.execute(
        "INSERT INTO devices (id, user_id, name, token_hash) VALUES (?, ?, ?, ?)",
        ("d_non_wearable_qa", "u_local", "papers-qa", hash_token("tok-non-wearable-qa")),
    )
    db.commit()

    ov = client.get(f"{PREFIX}/overview", headers=auth_headers)
    assert ov.status_code == 200
    cfg_ids = {c["device_id"] for c in ov.json()["device_configs"]}
    assert "d_non_wearable_qa" not in cfg_ids

    cmds = client.get(f"{PREFIX}/commands?after=0", headers=auth_headers)
    assert cmds.status_code == 200
    assert isinstance(cmds.json().get("server_time_ms"), int)
    assert cmds.json()["server_time_ms"] > 1_735_689_600_000

    cfg = client.get(f"{PREFIX}/config?since_revision=0", headers=auth_headers)
    assert cfg.status_code == 200
    assert isinstance(cfg.json().get("server_time_ms"), int)
    assert cfg.json()["server_time_ms"] > 1_735_689_600_000


def test_implausible_anchor_warns_without_data_loss_and_negative_chunk_header_rejected(
    client, auth_headers, caplog
):
    import logging

    bad_payload = _session_payload("ws_clock_2021")
    bad_payload["anchor_utc_ms"] = 1_615_234_178_000
    bad_payload["started_at"] = "2021-03-08T20:09:38Z"
    with caplog.at_level(logging.WARNING, logger="app.modules.wearables.api"):
        res = client.post(f"{PREFIX}/sessions", json=bad_payload, headers=auth_headers)
    assert res.status_code == 201, res.text
    assert any("implausible anchor_utc_ms" in rec.message for rec in caplog.records)

    bad_chunk = client.put(
        f"{PREFIX}/sessions/ws_clock_2021/chunks/chk_neg",
        content=b"",
        headers={
            **auth_headers,
            "Content-Type": "application/gzip",
            "X-Potaeto-SHA256": "0" * 64,
            "X-Potaeto-Stream": "accelerometer",
            "X-Potaeto-Sequence": "0",
            "X-Potaeto-Samples": "0",
            "X-Potaeto-First-Utc-Ms": "-5",
        },
    )
    assert bad_chunk.status_code == 422, bad_chunk.text


def test_get_watch_config_version_upgrade_bypasses_unchanged_short_circuit(
    client, auth_headers
):
    # Legacy watch reports v3 (< MIN_APP_VERSION_CODE=4) in inventory.
    inv = client.put(
        f"{PREFIX}/inventory",
        json={"inventory": {"app_version_code": 3}},
        headers=auth_headers,
    )
    assert inv.status_code == 200

    # Same revision + same legacy capability -> short-circuits to unchanged=True.
    same_legacy = client.get(
        f"{PREFIX}/config?since_revision=1&app_version_code=3",
        headers=auth_headers,
    )
    assert same_legacy.status_code == 200
    assert same_legacy.json()["unchanged"] is True

    # Watch upgrades to v4 (>= MIN_APP_VERSION_CODE) and polls with same revision:
    # must NOT short-circuit so it immediately receives previously filtered keys.
    upgraded = client.get(
        f"{PREFIX}/config?since_revision=1&app_version_code=4",
        headers=auth_headers,
    )
    assert upgraded.status_code == 200
    body = upgraded.json()
    assert "unchanged" not in body
    assert body["desired_revision"] == 1
    assert set(body["unsupported_keys"]) == {"ppg_period_us", "light_period_us", "pressure_motion_gated"}
    assert "config" in body
    assert "ppg_period_us" not in body["config"]

    # 0.5.0 reports app_version_code=5: receives the period keys too.
    v5 = client.get(
        f"{PREFIX}/config?since_revision=1&app_version_code=5",
        headers=auth_headers,
    )
    assert v5.status_code == 200
    body5 = v5.json()
    assert "unchanged" not in body5
    assert body5["unsupported_keys"] == []
    assert body5["config"]["ppg_period_us"] == 20_000
    assert body5["config"]["light_period_us"] == 1_000_000
    assert body5["config"]["pressure_motion_gated"] is True


def test_device_id_query_param_pattern_validation(client, auth_headers):
    inv_bad = client.get(
        f"{PREFIX}/inventory?device_id=../bad", headers=auth_headers
    )
    assert inv_bad.status_code == 422

    hist_bad = client.get(
        f"{PREFIX}/commands/history?device_id=../bad", headers=auth_headers
    )
    assert hist_bad.status_code == 422



