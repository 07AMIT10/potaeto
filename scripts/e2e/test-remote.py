#!/usr/bin/env python3
"""Po -> phone remote-control E2E.

Enqueues transport commands from the host API (as the agent tool would) while
the phone sits on /chat and /library, then verifies the WebView applied and
acked each one. Also checks the resulting player heartbeat/state.

Requires the host pairing token produced by pair-device/pair-code (default
/tmp/opencode/e2e-phone/pair-host.json). The token is never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))

from cdp import CDP  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SHOTS = "/tmp/opencode/e2e-phone"
WORK_ID = "w_e2e_halfmarathon"
ASSET_ID = "a_e2e_halfmarathon"


class HostApi:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as res:
                return res.status, json.load(res)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def player(self) -> dict:
        return self.call("GET", "/v1/library/player")[1]

    def wait_active(self, timeout: float = 20) -> dict:
        deadline = time.time() + timeout
        state = {}
        while time.time() < deadline:
            state = self.player()
            if state.get("active"):
                return state
            time.sleep(0.5)
        raise AssertionError(f"no active player heartbeat: {state}")


def ack_row(db_path: str, command_id: str) -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT id, action, status, result_json, updated_at FROM playback_commands WHERE id = ?",
            (command_id,),
        ).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def wait_ack(db_path: str, command_id: str, timeout: float = 30) -> dict:
    deadline = time.time() + timeout
    row = {}
    while time.time() < deadline:
        row = ack_row(db_path, command_id)
        if row.get("status") in {"applied", "failed", "expired"}:
            return row
        time.sleep(0.5)
    return row


def wait_player(api: HostApi, predicate, timeout: float = 20) -> dict:
    deadline = time.time() + timeout
    state = {}
    while time.time() < deadline:
        state = api.player()
        if predicate(state):
            return state
        time.sleep(0.5)
    return state


def run_command(api: HostApi, db: str, action: str, **extra) -> dict:
    status, created = api.call("POST", "/v1/library/player/commands", {"action": action, **extra})
    if status != 201:
        raise AssertionError(f"{action} enqueue failed: {status} {created}")
    command_id = created.get("command_id")
    row = wait_ack(db, command_id)
    if row.get("status") != "applied":
        raise AssertionError(f"{action} not applied: {row}")
    return {"action": action, "id": command_id, "status": row["status"]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8010")
    parser.add_argument("--db", default=str(ROOT / "data" / "e2e-phone.db"))
    parser.add_argument(
        "--token-file", default=str(Path(SHOTS) / "pair-host.json")
    )
    args = parser.parse_args()

    token = json.loads(Path(args.token_file).read_text())["token"]
    api = HostApi(args.base, token)
    client = CDP(int(os.getenv("CDP_PORT", "9222")))
    summary: dict = {"feature": "remote-control", "ok": False, "commands": []}
    try:
        # Clear stale commands so ids in this run are unambiguous.
        conn = sqlite3.connect(args.db)
        conn.execute("DELETE FROM playback_commands WHERE user_id = 'u_local'")
        conn.commit()
        conn.close()

        # --- on /chat (bridge only, no visible player) ---
        client.navigate("http://tauri.localhost/chat")
        state = api.wait_active()
        summary["chatHeartbeat"] = True

        summary["commands"].append(
            run_command(api, args.db, "play", work_id=WORK_ID, asset_id=ASSET_ID, position_seconds=0)
        )
        playing = wait_player(api, lambda s: s.get("status") == "playing" and (s.get("position_seconds") or 0) > 0)
        if playing.get("status") != "playing":
            raise AssertionError(f"remote play did not start: {playing}")
        summary["chatPlayStatus"] = playing.get("status")
        client.screenshot(f"{SHOTS}/remote-chat-playing.png")

        summary["commands"].append(run_command(api, args.db, "pause"))
        paused = wait_player(api, lambda s: s.get("status") == "paused")
        if paused.get("status") != "paused":
            raise AssertionError(f"remote pause failed: {paused}")
        summary["chatPauseStatus"] = paused.get("status")

        summary["commands"].append(run_command(api, args.db, "resume"))
        resumed = wait_player(api, lambda s: s.get("status") == "playing")
        if resumed.get("status") != "playing":
            raise AssertionError(f"remote resume failed: {resumed}")
        summary["chatResumeStatus"] = resumed.get("status")

        # --- on /library ---
        client.navigate("http://tauri.localhost/library")
        api.wait_active()
        summary["libraryHeartbeat"] = True
        client.screenshot(f"{SHOTS}/remote-library.png")

        summary["commands"].append(run_command(api, args.db, "seek", position_seconds=60))
        seeked = wait_player(api, lambda s: abs((s.get("position_seconds") or 0) - 60) < 8, timeout=20)
        if abs((seeked.get("position_seconds") or 0) - 60) >= 8:
            raise AssertionError(f"remote seek did not land near 60: {seeked}")
        summary["librarySeekPosition"] = seeked.get("position_seconds")
        client.screenshot(f"{SHOTS}/remote-library-seek.png")

        summary["commands"].append(run_command(api, args.db, "pause"))
        paused = wait_player(api, lambda s: s.get("status") == "paused")
        if paused.get("status") != "paused":
            raise AssertionError(f"remote library pause failed: {paused}")

        # Ack rows must be applied with a JSON result object.
        rows = [ack_row(args.db, c["id"]) for c in summary["commands"]]
        summary["acks"] = [
            {"action": r.get("action"), "status": r.get("status"), "result": r.get("result_json")}
            for r in rows
        ]
        if any(r.get("status") != "applied" for r in rows):
            raise AssertionError(f"not all commands applied: {summary['acks']}")

        summary["ok"] = True
        return 0
    except Exception as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        summary["error"] = str(exc) or exc.__class__.__name__
        return 1
    finally:
        print(json.dumps(summary, indent=2))
        client.ws.close()


if __name__ == "__main__":
    raise SystemExit(main())
