#!/usr/bin/env python3
"""Drive audiobook playback on the phone and verify core state.

Covers: library browse, start playback (native Media3), mini player, full
player sheet, pause, seek while paused, resume, chapter jump, +30 s, and the
progress row the store writes. Screenshots: /tmp/opencode/e2e-phone/.
"""

from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

from cdp import CDP  # noqa: E402

SHOTS = "/tmp/opencode/e2e-phone"
WORK_TITLE = "The Half Marathon"


def wait(client: CDP, expression: str, timeout: float = 20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = client.eval(expression)
        if value:
            return value
        time.sleep(0.25)
    return None


def api(client: CDP, path: str):
    return client.eval(
        f"""
        (async () => {{
          const token = localStorage.getItem('potaeto_device_token');
          const base = localStorage.getItem('potaeto_core_url') || 'http://127.0.0.1:8010';
          const res = await fetch(base + {json.dumps(path)}, {{
            headers: {{Authorization: 'Bearer ' + token}},
            credentials: 'include',
            cache: 'no-store',
          }});
          return {{status: res.status, body: await res.json().catch(() => null)}};
        }})()
        """
    )


def player(client: CDP) -> dict:
    return (api(client, "/v1/library/player") or {}).get("body") or {}


def wait_player_state(client: CDP, predicate, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    state = {}
    while time.time() < deadline:
        state = player(client)
        if predicate(state):
            return state
        time.sleep(0.5)
    return state


def seek(client: CDP, seconds: int) -> None:
    client.eval(
        f"""
        (() => {{
          const el = document.querySelector('input[aria-label^="Seek "]');
          if (!el) return false;
          const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
          setter.call(el, String({seconds * 1000}));
          el.dispatchEvent(new Event('input', {{bubbles: true}}));
          el.dispatchEvent(new PointerEvent('pointerup', {{bubbles: true}}));
          return true;
        }})()
        """
    )


def toggle(client: CDP, label: str) -> bool:
    return bool(
        client.eval(
            "(() => { const b = [...document.querySelectorAll('button')]"
            f".find(b => b.getAttribute('aria-label') === {json.dumps(label)});"
            " if (!b) return false; b.click(); return true; })()"
        )
    )


def main() -> int:
    client = CDP(int(os.getenv("CDP_PORT", "9222")))
    summary: dict = {"feature": "library", "ok": False, "checks": {}}
    try:
        # Library list.
        client.navigate("http://tauri.localhost/library")
        if not wait(client, f"document.body.innerText.includes({json.dumps(WORK_TITLE)})"):
            raise AssertionError("work not listed: " + str(client.eval("document.body.innerText.slice(0,500)")))
        client.screenshot(f"{SHOTS}/library-list.png")
        summary["checks"]["browse"] = True

        # Reset server + local resume state so the run is repeatable.
        progress_before = api(client, "/v1/library/progress?limit=50")
        for row in (progress_before.get("body") or {}).get("progress") or []:
            if row.get("work_id") == "w_e2e_halfmarathon" and row.get("asset_id"):
                client.eval(
                    f"""(async () => {{
                      const token = localStorage.getItem('potaeto_device_token');
                      const base = localStorage.getItem('potaeto_core_url') || 'http://127.0.0.1:8010';
                      return (await fetch(base + '/v1/library/progress/' + {json.dumps(row['asset_id'])}, {{
                        method: 'DELETE', headers: {{Authorization: 'Bearer ' + token}}, credentials: 'include',
                      }})).status;
                    }})()"""
                )
        client.eval(
            "(() => { for (const k of Object.keys(localStorage)) if (k.includes('audiobook.resume')) localStorage.removeItem(k); return true; })()"
        )

        # Work detail.
        client.eval("document.querySelector('a[href^=\"/library/work\"]').click()")
        if not wait(client, "document.body.innerText.includes('Start listening')"):
            raise AssertionError("work detail did not load")
        client.screenshot(f"{SHOTS}/library-work.png")
        summary["checks"]["detail"] = True

        # Start playback.
        client.eval(
            "[...document.querySelectorAll('button')].find(b=>b.textContent.trim()==='Start listening')?.click()"
        )
        if not wait(client, "!!document.querySelector('[aria-label^=\"Open player\"]')"):
            raise AssertionError("mini player did not appear: " + str(client.eval("document.body.innerText.slice(-500)")))
        state = {}
        started = False
        deadline = time.time() + 45
        while time.time() < deadline:
            state = player(client)
            pos = state.get("position_seconds") or 0
            # The bridge reports coarse snapshots every few seconds; accept the
            # first "playing and near the start" sample and then confirm the
            # clock advances from it.
            if state.get("status") == "playing" and pos < 30:
                time.sleep(2.0)
                later = player(client)
                if (later.get("position_seconds") or 0) >= pos and later.get("status") == "playing":
                    state = later
                    started = True
                    break
            time.sleep(0.5)
        if not started:
            raise AssertionError(f"native playback did not start from the new book: {state}")
        summary["checks"]["play"] = True
        summary["startPosition"] = state.get("position_seconds")
        client.screenshot(f"{SHOTS}/library-playing.png")

        # Open the full sheet.
        client.eval("document.querySelector('[aria-label^=\"Open player\"]').click()")
        if not wait(client, "!!document.querySelector('[role=dialog][aria-label=\"Now playing\"]')"):
            raise AssertionError("player sheet did not open")
        if not wait(
            client,
            "!![...document.querySelectorAll('button')].find(b => b.getAttribute('aria-label') === 'Pause')",
        ):
            raise AssertionError(f"playback is not running in the sheet: {player(client)}")
        client.screenshot(f"{SHOTS}/player-sheet.png")
        summary["checks"]["sheet"] = True

        # Pause; position must not advance.
        if not toggle(client, "Pause"):
            raise AssertionError("pause button missing")
        time.sleep(1.0)
        paused = player(client)
        paused_pos = paused.get("position_seconds")
        time.sleep(2.0)
        still = player(client)
        if paused.get("status") != "paused" or abs((still.get("position_seconds") or 0) - (paused_pos or 0)) > 0.5:
            raise AssertionError(f"pause did not hold: {paused} -> {still}")
        summary["checks"]["pause"] = True
        summary["pausedAt"] = paused_pos
        client.screenshot(f"{SHOTS}/player-paused.png")

        # Seek while paused: stays paused at the requested spot.
        seek(client, 120)
        time.sleep(1.5)
        after_seek = player(client)
        if after_seek.get("status") != "paused":
            raise AssertionError(f"seek while paused resumed playback: {after_seek}")
        if abs((after_seek.get("position_seconds") or 0) - 120) > 2:
            raise AssertionError(f"seek landed at {after_seek.get('position_seconds')} not 120")
        summary["checks"]["seek"] = True
        summary["seekTo"] = after_seek.get("position_seconds")

        # Resume and confirm the clock moves again.
        if not toggle(client, "Play"):
            raise AssertionError("play button missing")
        resumed = wait_player_state(client, lambda s: s.get("status") == "playing" and (s.get("position_seconds") or 0) > 120.5, timeout=15)
        if resumed.get("status") != "playing" or (resumed.get("position_seconds") or 0) <= 120.5:
            raise AssertionError(f"resume failed: {resumed}")
        summary["checks"]["resume"] = True
        client.screenshot(f"{SHOTS}/player-resumed.png")

        # Jump to chapter 2 through the sheet's chapter list. The server
        # player state does not carry chapter ids from this client, so verify
        # the position here and the chapter label in the UI.
        client.eval(
            "[...document.querySelectorAll('ol[aria-label=Chapters] button')].find(b => b.textContent.includes('The wall'))?.click()"
        )
        chapter2 = wait_player_state(
            client,
            lambda s: (s.get("position_seconds") or 0) >= 150,
            timeout=20,
        )
        ui_chapter2 = wait(
            client,
            "document.body.innerText.includes('Now playing · 2. The wall')",
            timeout=10,
        )
        if (chapter2.get("position_seconds") or 0) < 150 or not ui_chapter2:
            raise AssertionError(f"chapter jump failed: {chapter2}")
        summary["checks"]["chapterJump"] = True
        summary["chapter2Position"] = chapter2.get("position_seconds")

        # +30 s.
        before_skip = chapter2.get("position_seconds") or 0
        toggle(client, "Forward 30 seconds")
        after_skip = wait_player_state(
            client,
            lambda s: (s.get("position_seconds") or 0) >= before_skip + 25,
            timeout=15,
        )
        if (after_skip.get("position_seconds") or 0) < before_skip + 25:
            raise AssertionError(f"+30 did not advance: {before_skip} -> {after_skip.get('position_seconds')}")
        summary["checks"]["skip30"] = True
        client.screenshot(f"{SHOTS}/player-chapter2.png")

        # Pause and verify the server-side progress row.
        toggle(client, "Pause")
        time.sleep(1.5)
        progress = api(client, "/v1/library/progress?limit=20")
        rows = (progress.get("body") or {}).get("progress") or []
        row = next((r for r in rows if r.get("work_id") == "w_e2e_halfmarathon"), None)
        if not row:
            raise AssertionError(f"no progress row saved: {progress}")
        summary["checks"]["progressSaved"] = True
        summary["progress"] = {
            "position_seconds": row.get("position_seconds"),
            "asset_id": row.get("asset_id"),
            "chapter_id": row.get("chapter_id"),
        }

        # A finished book must restart on Play instead of silently staying at
        # the end (Media3 keeps playWhenReady false at STATE_ENDED).
        seek(client, 297)
        if not toggle(client, "Play"):
            raise AssertionError("play button missing before end-of-book check")
        ended = False
        deadline = time.time() + 20
        while time.time() < deadline:
            native = client.eval(
                '(async()=>(await window.__TAURI_INTERNALS__.invoke("plugin:audiobook|get_state")))()'
            ) or {}
            if native.get("status") == "ended":
                ended = True
                break
            time.sleep(0.5)
        if not ended:
            raise AssertionError("book did not reach the ended state")
        summary["checks"]["ended"] = True

        if not toggle(client, "Play"):
            raise AssertionError("play button missing at end of book")
        replayed = wait_player_state(
            client,
            lambda s: s.get("status") == "playing" and (s.get("position_seconds") or 0) < 15,
            timeout=20,
        )
        if replayed.get("status") != "playing" or (replayed.get("position_seconds") or 0) >= 15:
            raise AssertionError(f"play at end did not restart: {replayed}")
        summary["checks"]["endedReplay"] = True
        client.screenshot(f"{SHOTS}/player-replay.png")
        toggle(client, "Pause")
        time.sleep(1.0)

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
