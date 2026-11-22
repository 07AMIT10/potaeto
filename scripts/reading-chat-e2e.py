#!/usr/bin/env python3
"""Live-model chat E2E for the reading tools.

Starts a fresh core, seeds the Sapiens work + real AZW3/m4b, imports the text
map and silence anchors, installs the synthetic Kindle lpr, then asks the real
model to "continue Sapiens from my Kindle" and "where am I?". It verifies the
tool calls, the play command position, and the spoken reply.

This is developer tooling; it does not touch a Kindle.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR / "e2e-api"))
import chat_e2e as e2e  # noqa: E402

SAPIENS_DURATION = 55122.92


def _load_anchors(path: Path) -> tuple[list[dict[str, Any]], float]:
    data = json.loads(path.read_text("utf-8"))
    if isinstance(data, list):
        return data, SAPIENS_DURATION
    if isinstance(data, dict):
        return list(data.get("anchors") or []), float(
            data.get("audio_end_seconds") or SAPIENS_DURATION
        )
    raise SystemExit("anchors must be a list or object")


def _seed_work(db_path: Path, user_id: str, audio: Path) -> str:
    from app.db.repositories.library import AssetRepo, RecordingRepo, WorkRepo

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        work_id = WorkRepo(conn).create(title="Sapiens", author="Yuval Noah Harari", user_id=user_id)
        recording_id = RecordingRepo(conn).create(work_id, source="personal", title="Sapiens")
        AssetRepo(conn).upsert(
            recording_id,
            source_kind="local",
            source_ref=str(audio.resolve()),
            mime_type="audio/mp4",
            bytes=audio.stat().st_size,
            duration_seconds=SAPIENS_DURATION,
            status="ready",
        )
        WorkRepo(conn).update(work_id, {"total_seconds": SAPIENS_DURATION, "chapter_count": 1})
        conn.commit()
        return work_id
    finally:
        conn.close()


def _put(base_url: str, token: str, path: str, payload: dict[str, Any]) -> httpx.Response:
    return httpx.put(
        f"{base_url}{path}",
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--azw3", required=True)
    ap.add_argument("--audio", required=True)
    ap.add_argument("--annotation", required=True)
    ap.add_argument("--sidecar", required=True)
    ap.add_argument("--anchors", required=True)
    ap.add_argument("--env-file", default="/tmp/opencode/e2e-api/env.sh")
    ap.add_argument("--kindleunpack", default="/tmp/opencode/kindle-tools/KindleUnpack/lib/kindleunpack.py")
    ap.add_argument("--db", default="/tmp/opencode/reading-chat/e2e.db")
    ap.add_argument("--out", default="/tmp/opencode/reading-chat")
    ap.add_argument("--base-url", default="http://127.0.0.1:8017")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    db_path = Path(args.db)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            candidate.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    if Path(args.env_file).is_file():
        e2e._load_env_file(Path(args.env_file))
    os.environ.update(
        {
            "POTAETO_DB_PATH": str(db_path),
            "POTAETO_COOKIE_SECURE": "0",
            "POTAETO_SCHEDULER_ENABLED": "0",
            "POTAETO_ARDUINO_PORT": "/dev/potaeto-reading-chat-unused",
            "POTAETO_LIBRARY_ENABLED": "1",
            "POTAETO_LIBRARY_WORKER": "0",
            "POTAETO_LIBRARY_DIR": str(out / "library"),
            "POTAETO_LIBRARY_SCAN_ROOTS": str(Path(args.azw3).resolve().parent),
            "POTAETO_MEDIA_TICKET_SECRET": "reading-chat-secret",
            "POTAETO_READING_ENABLED": "1",
            "POTAETO_READING_ROOT": str(out / "reading"),
            "POTAETO_READING_SCAN_ROOTS": str(Path(args.azw3).resolve().parent),
            "POTAETO_READING_SYNC_SECRET": "reading-chat-sync-secret",
            "POTAETO_KINDLEUNPACK": args.kindleunpack,
        }
    )

    process = None
    api = None
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))
        print(("PASS" if ok else "FAIL") + f"  {name}" + (f"  [{detail}]" if detail else ""))

    try:
        process = e2e._start_core(
            db_path=db_path,
            base_url=args.base_url,
            log_path=out / "core.log",
            model=None,
        )
        e2e._wait_healthy(args.base_url, process)
        token = e2e._pair_user(args.base_url, db_path, "u_e2e")
        # Pair once more to get the device id for the heartbeat.
        from app.cli import create_pairing_code

        code = create_pairing_code(db_path=db_path, user_id="u_e2e", ttl_sec=300)
        pair = httpx.post(
            f"{args.base_url}/v1/auth/pair",
            json={"code": code, "device_name": "reading-chat"},
            timeout=15.0,
        ).json()
        device_id = str(pair["device_id"])
        token = str(pair["token"])
        api = e2e.Api(args.base_url, token)

        work_id = _seed_work(db_path, "u_e2e", Path(args.audio))
        imported = api.post_json(
            f"/v1/reading/works/{work_id}/text",
            {"path": str(Path(args.azw3).resolve())},
        )
        check("import Sapiens AZW3", imported.get("format") == "azw3", str(imported)[:160])
        anchors, audio_end = _load_anchors(Path(args.anchors))
        anchor_resp = _put(
            args.base_url,
            token,
            f"/v1/reading/works/{work_id}/anchors",
            {"anchors": anchors, "audio_end_seconds": audio_end},
        )
        check("set anchors", anchor_resp.status_code == 200, anchor_resp.text[:160])
        kindle = api.post_json(
            f"/v1/reading/works/{work_id}/kindle",
            {"lpr": 15556, "captured_at": "2026-11-22T21:21:21Z"},
        )
        check("ingest Kindle lpr", kindle.get("ok") is True, str(kindle)[:160])
        status = api.get_json(f"/v1/reading/works/{work_id}/status")
        mapped = status.get("mapped") or {}
        check(
            "status maps lpr to 210.22s / 147.709s",
            abs(float(mapped.get("mapped_audio_seconds") or 0) - 210.22) < 2
            and abs(float(mapped.get("audio_seconds") or 0) - 147.709) < 2,
            json.dumps({k: mapped.get(k) for k in ("mapped_audio_seconds", "recall_seconds", "audio_seconds")}),
        )

        heartbeat = _put(args.base_url, token, "/v1/library/player", {"device_id": device_id})
        check("player heartbeat", heartbeat.status_code == 200, heartbeat.text[:120])
        conversation = api.get_json("/v1/chat/conversation")["id"]

        turn = api.turn(conversation, "Continue Sapiens from my Kindle.")
        (out / "turn1.json").write_text(json.dumps(turn.events, indent=2), "utf-8")
        calls = [event["data"].get("name") for event in turn.events if event["type"] == "tool_call"]
        check(
            "model calls a reading tool",
            any(name in ("reading_status", "reading_play") for name in calls),
            str(calls),
        )
        pairs = turn.successful_pairs("reading_play")
        if not pairs and turn.has_call("reading_status"):
            # Some models ask for confirmation first; give an explicit yes.
            turn = api.turn(conversation, "Yes, start it from my Kindle position.")
            (out / "turn2.json").write_text(json.dumps(turn.events, indent=2), "utf-8")
            calls += [event["data"].get("name") for event in turn.events if event["type"] == "tool_call"]
            pairs = turn.successful_pairs("reading_play")
        play_result = pairs[-1][1] if pairs else {}
        check(
            "reading_play queued at ~147.7s",
            play_result.get("ok") is True
            and play_result.get("status") == "queued"
            and abs(float(play_result.get("audio_seconds") or 0) - 147.709) < 2,
            json.dumps(play_result)[:260],
        )
        check(
            "assistant mentions Sapiens/position",
            "sapiens" in turn.text.casefold() or "2:28" in turn.text or "chapter 1" in turn.text.casefold(),
            turn.text[:220],
        )
        check("chat turn has no stream error", not turn.errors, json.dumps(turn.errors)[:200])

        status_turn = api.turn(conversation, "Where am I in Sapiens?")
        (out / "turn3.json").write_text(json.dumps(status_turn.events, indent=2), "utf-8")
        check(
            "status question calls reading_status",
            status_turn.has_call("reading_status"),
            str([event["data"].get("name") for event in status_turn.events if event["type"] == "tool_call"]),
        )
        check(
            "status reply mentions Chapter 1 / 3:30 / 2:28",
            any(token in status_turn.text for token in ("Chapter 1", "3:30", "2:28", "chapters")),
            status_turn.text[:260],
        )

        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT action, position_seconds, status, work_id FROM playback_commands "
                "WHERE user_id='u_e2e' ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        check(
            "DB has a pending play at 147.709",
            row is not None
            and row[0] == "play"
            and row[2] == "pending"
            and row[3] == work_id
            and abs(float(row[1]) - 147.709) < 2,
            str(row),
        )

        (out / "turns.json").write_text(
            json.dumps(
                {
                    "calls": calls,
                    "turn1_text": turn.text,
                    "status_text": status_turn.text,
                },
                indent=2,
            ),
            "utf-8",
        )
    finally:
        if api is not None:
            api.close()
        e2e._stop_core(process)

    failed = [row for row in checks if not row[1]]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    if failed:
        for name, _, detail in failed:
            print(f"  FAILED: {name}: {detail}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
