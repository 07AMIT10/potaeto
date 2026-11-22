#!/usr/bin/env python3
"""Host-side conversational E2E for the Notes and Polestar agent tools.

The script pairs a synthetic device, drives real ``POST /v1/chat/stream`` turns
against a running core (or starts one), verifies the tool calls and the rows in
SQLite, and writes a secrets-redacted transcript.

It intentionally uses the configured real model. It does not use a canned
provider, so a missing provider key or an unavailable model is reported as a
blocking failure instead of a fabricated pass.

Typical run from the repository root (with the orchestrator dependencies
installed and provider credentials in the environment or an env file):

    python scripts/e2e-api/chat_e2e.py --start \
      --env-file /path/outside/the/repo/provider.env

Or against an already-running core on 127.0.0.1:8011:

    python scripts/e2e-api/chat_e2e.py \
      --db apps/orchestrator/data/e2e-api.db
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "apps" / "orchestrator"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

DEFAULT_BASE_URL = "http://127.0.0.1:8011"
DEFAULT_DB = CORE / "data" / "e2e-api.db"
DEFAULT_TRANSCRIPT = Path("/tmp/opencode/e2e-api/transcript.md")

NOTE_QUOTE = (
    "discipline is choosing between what you want now and what you want most."
)
NOTE_MESSAGE = f"Note that {NOTE_QUOTE}"
SHIP_MESSAGE = "Note that I should ship on Friday"
SHIP_CORRECTED = "I should ship on Monday"
GOAL_MESSAGE = "I want to run a half marathon by December 31, 2026."
MILESTONE_MESSAGE = "Add a milestone: run 10k by September 1."
MILESTONE_FOLLOW_UP = (
    "Use September 1, 2027. I understand it is after the goal target; "
    "please add it anyway."
)
PROGRESS_MESSAGE = "I ran 7k today on the half marathon goal."
SUMMARY_MESSAGE = "How am I doing on Polestar?"

HORIZONS = {"life", "10y", "5y", "3y", "1y", "quarter", "custom"}
PROGRESS_SOURCES = {"voice", "chat", "manual", "derived"}

MAX_TURNS = 15


class E2EError(RuntimeError):
    """A required step failed; the current scenario cannot continue."""


def _load_env_file(path: Path) -> None:
    """Load KEY=VALUE lines without printing any value.

    Values already present in the environment win, so an operator can override
    a test file explicitly. ``export`` prefixes and simple quotes are accepted.
    """
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = value


def _auto_env_files() -> None:
    for name in (".env.local", ".env"):
        _load_env_file(ROOT / name)


def _norm(text: str) -> str:
    """Lowercase and collapse punctuation/whitespace for tolerant comparisons."""
    return re.sub(r"[\s\"'“”‘’.,!?;:]+", " ", (text or "").lower()).strip()


def _contains(text: str, phrase: str) -> bool:
    return _norm(phrase) in _norm(text)


def _asks_confirmation(text: str) -> bool:
    low = (text or "").lower()
    return "?" in text and any(
        word in low for word in ("confirm", "save", "create", "want me", "shall i")
    )


def _asks_milestone_year(text: str) -> bool:
    low = (text or "").lower()
    return "?" in text and (
        "which year" in low
        or "what year" in low
        or "year" in low
        or re.search(r"\b20\d\d\b", text) is not None
    )


def _json_preview(value: Any, limit: int = 4_000) -> str:
    encoded = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    if len(encoded) <= limit:
        return encoded
    return encoded[: limit - 1] + "…"


@dataclass
class Turn:
    """One streamed assistant turn and its tool event sequence."""

    user_message: str
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "".join(
            event["data"].get("text", "")
            for event in self.events
            if event["type"] == "token"
        )

    def _calls(self) -> dict[str, dict[str, Any]]:
        calls: dict[str, dict[str, Any]] = {}
        for event in self.events:
            if event["type"] == "tool_call":
                data = event["data"]
                calls[str(data.get("id"))] = data
        return calls

    def calls(self, name: str | None = None) -> list[dict[str, Any]]:
        rows = [
            event["data"]
            for event in self.events
            if event["type"] == "tool_call"
            and (name is None or event["data"].get("name") == name)
        ]
        return rows

    def results(self, name: str | None = None) -> list[dict[str, Any]]:
        return [
            event["data"]
            for event in self.events
            if event["type"] == "tool_result"
            and (name is None or event["data"].get("name") == name)
        ]

    def successful_pairs(
        self, name: str
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Return ``(tool_call_data, result)`` for successful calls to ``name``."""
        calls = self._calls()
        pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for result_event in self.results(name):
            result = result_event.get("result")
            if not isinstance(result, dict) or result.get("ok") is not True:
                continue
            call = calls.get(str(result_event.get("id")))
            if call is not None:
                pairs.append((call, result))
        return pairs

    def has_call(self, name: str) -> bool:
        return bool(self.calls(name))

    @property
    def errors(self) -> list[dict[str, Any]]:
        return [
            event["data"]
            for event in self.events
            if event["type"] == "error"
        ]


class Api:
    """Small authenticated client for one paired device."""

    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.turns = 0
        self._http = httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(60.0, read=180.0),
        )

    def close(self) -> None:
        self._http.close()

    def get_json(self, path: str) -> Any:
        response = self._http.get(path)
        if response.status_code != 200:
            raise E2EError(f"GET {path} -> HTTP {response.status_code}: {response.text[:500]}")
        return response.json()

    def post_json(self, path: str, payload: dict[str, Any] | None = None) -> Any:
        response = self._http.post(path, json=payload or {})
        if response.status_code not in (200, 201, 204):
            raise E2EError(f"POST {path} -> HTTP {response.status_code}: {response.text[:500]}")
        if response.status_code == 204:
            return None
        return response.json()

    def turn(self, conversation_id: str, message: str) -> Turn:
        if len(message) > 20_000:
            raise E2EError("message is unexpectedly long")
        self.turns += 1
        turn = Turn(user_message=message)
        with self._http.stream(
            "POST",
            "/v1/chat/stream",
            json={"conversation_id": conversation_id, "message": message},
        ) as response:
            if response.status_code != 200:
                response.read()
                raise E2EError(
                    f"chat stream -> HTTP {response.status_code}: {response.text[:800]}"
                )
            event_name: str | None = None
            for line in response.iter_lines():
                line = line.rstrip("\r")
                if not line:
                    event_name = None
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_name = line.split(":", 1)[1].strip()
                    continue
                if line.startswith("data:"):
                    raw = line.split(":", 1)[1].strip()
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError as exc:
                        raise E2EError(f"invalid SSE data: {raw[:200]}") from exc
                    turn.events.append({"type": event_name or "message", "data": data})
                    if event_name == "done":
                        break
        if not turn.events:
            raise E2EError("chat stream returned no SSE events")
        return turn


class Checker:
    """Collect pass/fail checks instead of aborting on the first mismatch."""

    def __init__(self, transcript: Transcript) -> None:
        self.transcript = transcript
        self.failures: list[str] = []
        self.passes = 0

    def check(self, condition: bool, label: str, detail: str = "") -> bool:
        ok = bool(condition)
        if ok:
            self.passes += 1
        else:
            self.failures.append(label)
        self.transcript.record_check(ok)
        suffix = f" — {detail}" if detail else ""
        line = f"- {'PASS' if ok else 'FAIL'}: {label}{suffix}"
        self.transcript.line(line)
        print(("PASS " if ok else "FAIL ") + label + (f" ({detail})" if detail else ""))
        return ok

    def require(self, condition: bool, label: str, detail: str = "") -> None:
        if not self.check(condition, label, detail):
            raise E2EError(label)


class Transcript:
    """Markdown transcript plus a raw JSON event log."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lines: list[str] = []
        self.scenarios: list[tuple[str, int, int]] = []
        self._scenario_name = ""
        self._scenario_failures = 0
        self._scenario_passes = 0
        self.turns: list[dict[str, Any]] = []

    def line(self, text: str = "") -> None:
        self.lines.append(text)

    def record_check(self, ok: bool) -> None:
        if not self._scenario_name:
            return
        if ok:
            self._scenario_passes += 1
        else:
            self._scenario_failures += 1

    def heading(self, text: str, level: int = 2) -> None:
        self.line(f"{'#' * level} {text}")
        self.line()

    class _ScenarioContext:
        def __init__(self, transcript: Transcript, name: str) -> None:
            self.transcript = transcript
            self.name = name

        def __enter__(self) -> Transcript:
            self.transcript._scenario_name = self.name
            self.transcript._scenario_passes = 0
            self.transcript._scenario_failures = 0
            self.transcript.heading(self.name, level=2)
            return self.transcript

        def __exit__(self, exc_type, exc, tb) -> None:
            transcript = self.transcript
            if exc_type is not None and exc_type is not E2EError:
                transcript.line(f"- ABORTED: unexpected error: {exc}")
            transcript.scenarios.append(
                (
                    self.name,
                    transcript._scenario_passes,
                    transcript._scenario_failures,
                )
            )
            transcript._scenario_name = ""
            transcript.line()

    def scenario(self, name: str) -> Transcript._ScenarioContext:
        return Transcript._ScenarioContext(self, name)

    def turn(self, turn: Turn) -> None:
        self.turns.append({"message": turn.user_message, "events": turn.events})
        self.line(f"**User:** {turn.user_message}")
        self.line()
        for event in turn.events:
            kind = event["type"]
            data = event["data"]
            if kind == "token":
                continue
            if kind == "tool_call":
                self.line(
                    f"**Tool call** `{data.get('name')}` "
                    f"(`{data.get('id')}`)"
                )
                self.line("```json")
                self.line(_json_preview(data.get("arguments")))
                self.line("```")
                self.line()
            elif kind == "tool_result":
                self.line(
                    f"**Tool result** `{data.get('name')}` "
                    f"(`{data.get('id')}`)"
                )
                self.line("```json")
                self.line(_json_preview(data.get("result")))
                self.line("```")
                self.line()
            elif kind == "error":
                self.line(f"**Error:** `{data.get('code')}` {data.get('message')}")
                self.line()
            elif kind == "done":
                self.line(f"**Done:** message `{data.get('message_id')}`")
                self.line()
        text = turn.text.strip()
        if text:
            self.line(f"**Assistant:** {text}")
            self.line()

    def render(self, header: str) -> str:
        body = "\n".join(self.lines)
        return f"{header}\n\n{body}\n"


def _start_core(
    *,
    db_path: Path,
    base_url: str,
    log_path: Path,
    model: str | None,
) -> subprocess.Popen[bytes]:
    if db_path.exists() and os.environ.get("POTAETO_E2E_REUSE_DB") != "1":
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(db_path) + suffix)
            if candidate.exists():
                candidate.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    port = httpx.URL(base_url).port or 80
    env = os.environ.copy()
    env["POTAETO_DB_PATH"] = str(db_path)
    env["POTAETO_COOKIE_SECURE"] = "0"
    env["POTAETO_SCHEDULER_ENABLED"] = "0"
    env["POTAETO_ARDUINO_PORT"] = "/dev/potaeto-e2e-unused"
    env["POTAETO_MEMORY_DIR"] = ""
    if model:
        env["POTAETO_MODEL"] = model
    log_file = log_path.open("wb")
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=CORE,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    process._e2e_log_file = log_file  # type: ignore[attr-defined]
    return process


def _wait_healthy(base_url: str, process: subprocess.Popen[bytes] | None) -> None:
    deadline = time.monotonic() + 45
    last_error = ""
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise E2EError(f"core exited during startup (code {process.returncode})")
        try:
            response = httpx.get(f"{base_url}/v1/health", timeout=2.0)
            if response.status_code == 200 and response.json().get("status") == "ok":
                return
            last_error = f"HTTP {response.status_code}: {response.text[:200]}"
        except Exception as exc:  # noqa: BLE001 - startup poll
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(0.5)
    raise E2EError(f"core did not become healthy at {base_url}: {last_error}")


def _stop_core(process: subprocess.Popen[bytes] | None) -> None:
    if process is None:
        return
    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
    log_file = getattr(process, "_e2e_log_file", None)
    if log_file is not None:
        log_file.close()


def _pair_user(base_url: str, db_path: Path, user_id: str) -> str:
    from app.cli import create_pairing_code

    code = create_pairing_code(db_path=db_path, user_id=user_id, ttl_sec=300)
    response = httpx.post(
        f"{base_url}/v1/auth/pair",
        json={"code": code, "device_name": "e2e-api"},
        timeout=15.0,
    )
    if response.status_code != 200:
        raise E2EError(f"pairing failed for {user_id}: HTTP {response.status_code}")
    payload = response.json()
    if payload.get("user_id") != user_id:
        raise E2EError("pairing returned the wrong user")
    token = payload.get("token")
    if not token:
        raise E2EError("pairing returned no token")
    return str(token)


def _find_goal_id(result: dict[str, Any]) -> str | None:
    goal = result.get("goal")
    if isinstance(goal, dict) and goal.get("id"):
        return str(goal["id"])
    return None


def _summary_goal_ids(result: dict[str, Any]) -> list[str]:
    summary = result.get("summary")
    if isinstance(summary, dict):
        goal = summary.get("goal")
        if isinstance(goal, dict) and goal.get("id"):
            return [str(goal["id"])]
    ids: list[str] = []
    for row in result.get("goals") or []:
        if isinstance(row, dict):
            goal = row.get("goal")
            if isinstance(goal, dict) and goal.get("id"):
                ids.append(str(goal["id"]))
    return ids


def _run_notes(
    api: Api,
    conversation_id: str,
    checker: Checker,
    transcript: Transcript,
) -> str:
    """Notes capture -> quote-back -> confirm -> search. Returns the note id."""
    with transcript.scenario("Notes: capture, quote-back, confirm, search") as tr:
        turn = api.turn(conversation_id, NOTE_MESSAGE)
        tr.turn(turn)
        pairs = turn.successful_pairs("note_capture")
        checker.require(bool(pairs), "note_capture returned a successful draft")
        call, result = pairs[-1]
        note_id = str(result.get("note_id") or "")
        checker.require(bool(note_id), "note_capture returned a note id")
        checker.check(
            _norm(str(call.get("arguments", {}).get("quote", ""))) == _norm(NOTE_QUOTE),
            "captured quote is verbatim",
        )
        checker.check(result.get("status") == "draft", "capture reports draft status")
        checker.check(_asks_confirmation(turn.text), "assistant quotes back and asks to confirm")
        checker.check("draft" in turn.text.lower(), "assistant says the note is a draft")
        checker.check(not turn.has_call("note_confirm"), "no confirm before user consent")
        checker.check(not turn.errors, "assistant turn has no stream error")
        stored = api.get_json(f"/v1/notes/{note_id}")
        checker.check(stored["status"] == "draft", "API still shows a draft before consent")
        checker.check(stored["quote"] == NOTE_QUOTE, "stored draft quote is exact")

        turn = api.turn(conversation_id, "yes, save it")
        tr.turn(turn)
        pairs = turn.successful_pairs("note_confirm")
        checker.require(bool(pairs), "note_confirm succeeded after consent")
        confirm_call, confirm_result = pairs[-1]
        checker.check(
            str(confirm_call.get("arguments", {}).get("note_id", "")) == note_id,
            "confirmation targets the captured note",
        )
        checker.check(confirm_result.get("status") == "confirmed", "tool reports confirmed")
        checker.check(not turn.has_call("note_capture"), "confirmation does not duplicate the note")
        checker.check(not turn.errors, "confirmation turn has no stream error")
        stored = api.get_json(f"/v1/notes/{note_id}")
        checker.check(stored["status"] == "confirmed", "API shows a confirmed note")
        checker.check(stored["quote"] == NOTE_QUOTE, "confirmed quote is exact")
        checker.check(bool(stored["confirmed_at"]), "confirmed_at is set")
        checker.check(
            _contains(turn.text, NOTE_QUOTE) or "saved" in turn.text.lower(),
            "assistant confirms the save in its reply",
        )

        turn = api.turn(conversation_id, "What did I note about discipline?")
        tr.turn(turn)
        pairs = turn.successful_pairs("note_search")
        checker.require(bool(pairs), "note_search succeeded for the recall question")
        search_call, search_result = pairs[-1]
        query = str(search_call.get("arguments", {}).get("query", ""))
        checker.check("discipline" in query.lower(), "search query targets the topic")
        found = {
            row.get("id"): row
            for row in search_result.get("notes") or []
            if isinstance(row, dict)
        }
        checker.check(note_id in found, "note_search returns the stored note")
        if note_id in found:
            checker.check(found[note_id].get("quote") == NOTE_QUOTE, "search result quote is exact")
        checker.check(_contains(turn.text, NOTE_QUOTE), "assistant quotes the stored note")
        checker.check(not turn.errors, "search turn has no stream error")
        return note_id


def _run_correction(
    api: Api,
    conversation_id: str,
    checker: Checker,
    transcript: Transcript,
) -> str:
    """Draft a note, correct its date, and verify the corrected artifact."""
    with transcript.scenario("Notes: correct a draft before saving") as tr:
        turn = api.turn(conversation_id, SHIP_MESSAGE)
        tr.turn(turn)
        pairs = turn.successful_pairs("note_capture")
        checker.require(bool(pairs), "note_capture succeeded for the Friday draft")
        _, result = pairs[-1]
        note_id = str(result.get("note_id") or "")
        checker.require(bool(note_id), "Friday draft has a note id")
        checker.check(result.get("quote") == "I should ship on Friday", "Friday draft quote is exact")

        turn = api.turn(conversation_id, "Change it to Monday")
        tr.turn(turn)
        confirms = turn.successful_pairs("note_confirm")
        recaptures = turn.successful_pairs("note_capture")
        checker.require(
            bool(confirms or recaptures),
            "correction went through a note tool (confirm or recapture)",
        )
        if confirms:
            call, result = confirms[-1]
            corrected_id = str(result.get("note_id") or "")
            checker.check(corrected_id == note_id, "correction updates the same note")
            checker.check(
                _norm(str(call.get("arguments", {}).get("quote", "")))
                == _norm(SHIP_CORRECTED),
                "correction passes the Monday quote to note_confirm",
            )
        else:
            _, result = recaptures[-1]
            corrected_id = str(result.get("note_id") or "")
            checker.check(result.get("quote") == SHIP_CORRECTED, "recaptured quote uses Monday")
        checker.require(bool(corrected_id), "corrected note id is present")
        stored = api.get_json(f"/v1/notes/{corrected_id}")
        checker.check(_norm(stored["quote"]) == _norm(SHIP_CORRECTED), "stored quote uses Monday")
        checker.check(
            stored["status"] == ("confirmed" if confirms else "draft"),
            "correction keeps the expected lifecycle status",
        )
        checker.check("monday" in stored["title"].lower(), "title follows the corrected date")
        checker.check(not turn.errors, "correction turn has no stream error")
        return corrected_id


def _run_polestar(
    api: Api,
    conversation_id: str,
    checker: Checker,
    transcript: Transcript,
) -> tuple[str, list[str]]:
    """Propose/confirm a goal, add a milestone, log progress, summarize."""
    note: list[str] = []
    with transcript.scenario("Polestar: propose, confirm, milestone, progress, summary") as tr:
        before = api.get_json("/v1/polestar/goals")
        checker.check(before.get("count") == 0, "no goal exists before the proposal")

        turn = api.turn(conversation_id, GOAL_MESSAGE)
        tr.turn(turn)
        checker.check(not turn.has_call("goal_create"), "first goal turn only proposes")
        checker.check(_contains(turn.text, "half marathon"), "proposal names the half marathon")
        checker.check(
            "2026-12-31" in turn.text
            or _contains(turn.text, "december 31, 2026"),
            "proposal states the target date",
        )
        checker.check(_asks_confirmation(turn.text), "proposal asks for confirmation")
        after = api.get_json("/v1/polestar/goals")
        checker.check(after.get("count") == 0, "proposal did not create a goal")

        turn = api.turn(conversation_id, "yes, create it")
        tr.turn(turn)
        pairs = turn.successful_pairs("goal_create")
        checker.require(bool(pairs), "goal_create succeeded after consent")
        call, result = pairs[-1]
        goal_id = _find_goal_id(result)
        checker.require(bool(goal_id), "goal_create returned a goal id")
        arguments = call.get("arguments", {})
        checker.check("half marathon" in str(arguments.get("title", "")).lower(), "goal title is right")
        checker.check(
            str(arguments.get("target_date")) == "2026-12-31",
            "goal target date is 2026-12-31",
        )
        checker.check(
            str(arguments.get("horizon")) in HORIZONS,
            "goal horizon is a valid enum value",
        )
        checker.check(not turn.errors, "goal creation turn has no stream error")
        goal = api.get_json(f"/v1/polestar/goals/{goal_id}")
        checker.check(goal["goal"]["target_date"] == "2026-12-31", "API stores the target date")
        checker.check(goal["goal"]["status"] == "active", "API stores an active goal")
        checker.check(_contains(turn.text, "half marathon") or goal_id in turn.text, "reply names the created goal")

        turn = api.turn(conversation_id, MILESTONE_MESSAGE)
        tr.turn(turn)
        pairs = turn.successful_pairs("milestone_add")
        clarified = False
        if not pairs:
            clarified = True
            checker.check(
                _asks_milestone_year(turn.text),
                "ambiguous milestone date gets one clarifying question",
            )
            turn = api.turn(conversation_id, MILESTONE_FOLLOW_UP)
            tr.turn(turn)
            pairs = turn.successful_pairs("milestone_add")
        checker.require(bool(pairs), "milestone_add succeeded")
        call, result = pairs[-1]
        milestone = result.get("milestone") or {}
        milestone_id = str(milestone.get("id") or "")
        checker.require(bool(milestone_id), "milestone_add returned a milestone id")
        arguments = call.get("arguments", {})
        checker.check(str(arguments.get("goal_id")) == goal_id, "milestone is attached to the goal")
        checker.check("10k" in str(arguments.get("title", "")).lower(), "milestone title is the 10k run")
        due_date = str(arguments.get("due_date") or "")
        checker.check(due_date.endswith("-09-01"), "milestone due date is September 1")
        try:
            due_is_future = date.fromisoformat(due_date) >= date.today()
        except ValueError:
            due_is_future = False
        checker.check(due_is_future, "milestone due date is not in the past")
        detail = api.get_json(f"/v1/polestar/goals/{goal_id}")
        checker.check(
            any(row["id"] == milestone_id for row in detail["milestones"]),
            "API lists the new milestone",
        )
        note.append(f"milestone clarification: {'yes' if clarified else 'no'}")

        turn = api.turn(conversation_id, PROGRESS_MESSAGE)
        tr.turn(turn)
        pairs = turn.successful_pairs("progress_log")
        checker.require(bool(pairs), "progress_log succeeded for the run")
        call, result = pairs[-1]
        event = result.get("event") or {}
        event_id = str(event.get("id") or "")
        checker.require(bool(event_id), "progress_log returned an event id")
        arguments = call.get("arguments", {})
        checker.check(str(arguments.get("goal_id")) == goal_id, "progress is attached to the goal")
        checker.check(
            _contains(str(arguments.get("note", "")), "ran 7k today"),
            "progress note uses the user's words",
        )
        checker.check(
            str(arguments.get("source")) in PROGRESS_SOURCES,
            "progress source is a valid enum value",
        )
        checker.check(not turn.errors, "progress turn has no stream error")
        detail = api.get_json(f"/v1/polestar/goals/{goal_id}")
        stored_event = next(
            (row for row in detail["events"] if row["id"] == event_id),
            None,
        )
        checker.require(stored_event is not None, "API lists the progress event")
        checker.check(
            _contains(stored_event["note"], "ran 7k today"),
            "stored progress event keeps the user's words",
        )
        checker.check(stored_event["source"] in PROGRESS_SOURCES, "stored event source is valid")

        turn = api.turn(conversation_id, SUMMARY_MESSAGE)
        tr.turn(turn)
        pairs = turn.successful_pairs("goal_summary")
        checker.require(bool(pairs), "goal_summary succeeded")
        _, result = pairs[-1]
        checker.check(goal_id in _summary_goal_ids(result), "summary includes the half-marathon goal")
        checker.check(_contains(turn.text, "half marathon"), "spoken summary names the goal")
        checker.check(
            _contains(turn.text, "10k") or "milestone" in turn.text.lower(),
            "spoken summary covers the next milestone",
        )
        checker.check(
            "progress" in turn.text.lower() or "%" in turn.text,
            "spoken summary reports progress",
        )
        checker.check(not turn.errors, "summary turn has no stream error")
        return goal_id, note


def _run_isolation(
    base_url: str,
    db_path: Path,
    *,
    user_b: str,
    note_a: str,
    goal_a: str,
    checker: Checker,
    transcript: Transcript,
) -> None:
    with transcript.scenario("Isolation: a second user cannot see or mutate user A's rows") as tr:
        token_b = _pair_user(base_url, db_path, user_b)
        api_b = Api(base_url, token_b)
        try:
            notes_b = api_b.get_json("/v1/notes")
            goals_b = api_b.get_json("/v1/polestar/goals")
            checker.check(notes_b.get("notes") == [], "user B has no notes")
            checker.check(goals_b.get("goals") == [], "user B has no goals")
            response = api_b._http.get(f"/v1/notes/{note_a}")
            checker.check(response.status_code == 404, "user B cannot read user A's note")
            response = api_b._http.post(f"/v1/notes/{note_a}/confirm")
            checker.check(response.status_code == 404, "user B cannot confirm user A's note")
            response = api_b._http.get(f"/v1/polestar/goals/{goal_a}")
            checker.check(response.status_code == 404, "user B cannot read user A's goal")
        finally:
            api_b.close()
        tr.line("- User B was paired with a separate synthetic device; no A rows were returned.")
        tr.line()


def _inspect_db(
    db_path: Path,
    *,
    user_a: str,
    note_a: str,
    goal_a: str,
    checker: Checker,
    transcript: Transcript,
) -> None:
    with transcript.scenario("Database and tool audit") as tr:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            notes = [dict(row) for row in conn.execute("SELECT * FROM notes ORDER BY rowid")]
            goals = [dict(row) for row in conn.execute("SELECT * FROM goals ORDER BY rowid")]
            milestones = [dict(row) for row in conn.execute("SELECT * FROM milestones ORDER BY rowid")]
            events = [dict(row) for row in conn.execute("SELECT * FROM progress_events ORDER BY rowid")]
            calls = [dict(row) for row in conn.execute("SELECT * FROM tool_calls ORDER BY rowid")]
        finally:
            conn.close()

        checker.check(len(notes) == 2, "two notes were stored for user A", f"got {len(notes)}")
        checker.check(all(row["user_id"] == user_a for row in notes), "all notes belong to user A")
        checker.check(any(row["id"] == note_a and row["status"] == "confirmed" for row in notes), "discipline note is confirmed")
        checker.check(len(goals) == 1, "one goal was stored for user A", f"got {len(goals)}")
        checker.check(goals and goals[0]["id"] == goal_a, "stored goal id matches the tool result")
        checker.check(goals and goals[0]["user_id"] == user_a, "goal belongs to user A")
        checker.check(len(milestones) == 1, "one milestone was stored", f"got {len(milestones)}")
        checker.check(len(events) == 1, "one progress event was stored", f"got {len(events)}")
        checker.check(
            events and "ran 7k today" in events[0]["note"],
            "progress row keeps the user's words",
        )

        names = {row["name"] for row in calls}
        expected = {
            "note_capture",
            "note_confirm",
            "note_search",
            "goal_create",
            "milestone_add",
            "progress_log",
            "goal_summary",
        }
        checker.check(expected <= names, "all expected tools were audited", f"got {sorted(names)}")
        checker.check(
            all(row["status"] == "succeeded" for row in calls),
            "no tool call failed validation",
            ", ".join(f"{row['name']}={row['status']}/{row['error_code']}" for row in calls if row["status"] != "succeeded"),
        )
        checker.check(all(row["message_id"] for row in calls), "every tool call is tied to a message")
        checker.check(
            not any(row["status"] in ("running", "pending_approval") for row in calls),
            "no tool call is stuck running or pending approval",
        )

        tr.heading("Stored notes", level=3)
        tr.line("```json")
        tr.line(_json_preview(notes, limit=8_000))
        tr.line("```")
        tr.line()
        tr.heading("Stored goals, milestones, and progress", level=3)
        tr.line("```json")
        tr.line(_json_preview({"goals": goals, "milestones": milestones, "progress_events": events}, limit=12_000))
        tr.line("```")
        tr.line()
        tr.heading("Tool audit", level=3)
        tr.line("```json")
        tr.line(
            _json_preview(
                [
                    {
                        "name": row["name"],
                        "status": row["status"],
                        "error_code": row["error_code"],
                        "arguments": json.loads(row["arguments_json"] or "{}"),
                    }
                    for row in calls
                ],
                limit=12_000,
            )
        )
        tr.line("```")
        tr.line()


def _report_provider_usage(
    api: Api,
    checker: Checker,
    transcript: Transcript,
) -> None:
    """Record which provider actually served the turns (failover-aware)."""
    with transcript.scenario("Provider usage") as tr:
        usage = api.get_json("/v1/models/usage")
        by_provider = usage.get("by_provider") or {}
        used = {
            name: stats
            for name, stats in by_provider.items()
            if int(stats.get("call_count", 0)) > 0
        }
        checker.check(bool(used), "provider usage was recorded")
        tr.line("```json")
        tr.line(_json_preview(used, limit=6_000))
        tr.line("```")
        tr.line()
        tr.line(f"- Serving provider(s): {', '.join(sorted(used)) or 'none'}")
        if "openrouter" in used and "opencode_go" not in used:
            tr.line(
                "- NOTE: `opencode_go` was configured but not used; the "
                "configured failover served this run via `openrouter`."
            )
        tr.line()


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", action="store_true", help="start a fresh core on --base-url")
    parser.add_argument("--base-url", default=os.environ.get("POTAETO_E2E_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--db", default=None, help="SQLite path (default: $POTAETO_DB_PATH or apps/orchestrator/data/e2e-api.db)")
    parser.add_argument("--model", default=None, help="override POTAETO_MODEL when starting the core")
    parser.add_argument("--user-a", default="u_e2e")
    parser.add_argument("--user-b", default="u_e2e_2")
    parser.add_argument("--env-file", action="append", default=[])
    parser.add_argument("--transcript", default=str(DEFAULT_TRANSCRIPT))
    parser.add_argument("--server-log", default="/tmp/opencode/e2e-api/server.log")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    _auto_env_files()
    for path in args.env_file:
        _load_env_file(Path(path).expanduser())

    base_url = args.base_url.rstrip("/")
    if args.db:
        db_path = Path(args.db).expanduser().resolve()
    elif os.environ.get("POTAETO_DB_PATH"):
        db_path = Path(os.environ["POTAETO_DB_PATH"]).expanduser().resolve()
    else:
        db_path = DEFAULT_DB.resolve()
    transcript_path = Path(args.transcript).expanduser()
    transcript_path.parent.mkdir(parents=True, exist_ok=True)
    server_log = Path(args.server_log).expanduser()

    transcript = Transcript(transcript_path)
    checker = Checker(transcript)
    secrets: set[str] = set()
    for key in (
        "OPENCODE_API_KEY",
        "OPENCODE_GO_API_KEY",
        "OPENROUTER_API_KEY",
        "GOOGLE_GEMINI_API_KEY",
    ):
        value = os.environ.get(key)
        if value:
            secrets.add(value)

    process: subprocess.Popen[bytes] | None = None
    api_a: Api | None = None
    header = ""
    status = 1
    turn_count = 0
    model_info: dict[str, Any] = {}
    try:
        if args.start:
            process = _start_core(
                db_path=db_path,
                base_url=base_url,
                log_path=server_log,
                model=args.model,
            )
        _wait_healthy(base_url, process)
        health = httpx.get(f"{base_url}/v1/health", timeout=5.0).json()

        token_a = _pair_user(base_url, db_path, args.user_a)
        secrets.add(token_a)
        api_a = Api(base_url, token_a)
        me = api_a.get_json("/v1/auth/me")
        checker.check(me.get("user_id") == args.user_a, "test device is paired to user A")
        conversation = api_a.get_json("/v1/chat/conversation")["id"]
        catalog = api_a.get_json("/v1/models")
        active_model = catalog.get("active_model")
        entries = catalog.get("models") or []
        entry = next(
            (
                row
                for row in entries
                if row.get("id") == active_model
            ),
            None,
        )
        checker.require(bool(active_model), "a real active model is configured")
        checker.require(entry is not None, "active model appears in the provider catalog")
        if entry is not None:
            model_info = entry
            checker.require(
                entry.get("supports_tools") is True,
                "active model advertises tool calling",
            )

        header = "\n".join(
            [
                "# Notes and Polestar chat E2E transcript",
                "",
                f"- Date: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}",
                f"- Core: {base_url}",
                f"- Model: `{active_model}` (catalog entry from `{model_info.get('provider', 'unknown')}`)",
                f"- Model context: {model_info.get('context_length')} tokens",
                f"- Model supports tools: {model_info.get('supports_tools')}",
                f"- Database: `{db_path}`",
                f"- Health: `{health.get('status')}`",
                f"- Conversation: `{conversation}`",
                f"- User A: `{args.user_a}`; User B: `{args.user_b}`",
                "- Secrets are redacted; synthetic user ids and note/goal text only.",
                "",
            ]
        )

        note_id = _run_notes(api_a, conversation, checker, transcript)
        _run_correction(api_a, conversation, checker, transcript)
        goal_id, milestone_notes = _run_polestar(api_a, conversation, checker, transcript)
        for row in milestone_notes:
            transcript.line(f"- {row}")
        transcript.line()

        _run_isolation(
            base_url,
            db_path,
            user_b=args.user_b,
            note_a=note_id,
            goal_a=goal_id,
            checker=checker,
            transcript=transcript,
        )
        _inspect_db(
            db_path,
            user_a=args.user_a,
            note_a=note_id,
            goal_a=goal_id,
            checker=checker,
            transcript=transcript,
        )
        _report_provider_usage(api_a, checker, transcript)

        turn_count = api_a.turns
        transcript.heading("Turn budget", level=2)
        transcript.line(f"- Turns used: {turn_count} (limit {MAX_TURNS})")
        checker.check(turn_count <= MAX_TURNS, "chat turn budget respected")

        status = 0 if not checker.failures else 1
    except Exception as exc:  # noqa: BLE001 - the report must capture any failure
        checker.failures.append(f"fatal: {type(exc).__name__}: {exc}")
        transcript.heading("Fatal error", level=2)
        transcript.line(f"- `{type(exc).__name__}: {exc}`")
        print(f"FATAL {type(exc).__name__}: {exc}", file=sys.stderr)
        status = 1
    finally:
        if api_a is not None:
            api_a.close()
        _stop_core(process)

        transcript.heading("Summary", level=2)
        for name, passes, failures in transcript.scenarios:
            transcript.line(f"- {name}: {passes} passed, {failures} failed")
        if checker.failures:
            transcript.heading("Failures", level=2)
            for failure in checker.failures:
                transcript.line(f"- {failure}")
        transcript.line()
        transcript.line(f"- Final: {checker.passes} passed, {len(checker.failures)} failed")
        rendered = transcript.render(header)
        for secret in secrets:
            if secret:
                rendered = rendered.replace(secret, "[REDACTED]")
        transcript_path.write_text(rendered, encoding="utf-8")
        raw_path = transcript_path.with_name(transcript_path.stem + "-events.json")
        raw_payload = json.dumps(
            {"turns": transcript.turns, "turns_used": turn_count, "model": model_info},
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        for secret in secrets:
            if secret:
                raw_payload = raw_payload.replace(secret, "[REDACTED]")
        raw_path.write_text(raw_payload + "\n", encoding="utf-8")
        print(f"transcript: {transcript_path}")
        print(f"raw events: {raw_path}")

    return status


if __name__ == "__main__":
    raise SystemExit(main())
