#!/usr/bin/env python3
"""Exercise the Polestar UI (goal, milestone, progress) on the phone.

Milestones have no in-app composer yet (the detail page says "Ask Potaeto to
add the first small step"), so this script adds one through the same
authenticated API the UI uses, then verifies the UI renders and completes it.
"""

from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

from cdp import CDP  # noqa: E402

SHOTS = "/tmp/opencode/e2e-phone"
GOAL_TITLE = "Run a half marathon"
GOAL_WHY = "Prove the training plan works and finish strong."
TARGET = "2026-12-31"
MILESTONE = "Run 10 km without walking"
MILESTONE_DUE = "2026-12-01"
PROGRESS = "Ran 8 km of the half marathon route"

FILL = """
(args) => {
  const [labelStart, value] = args;
  const form = document.querySelector('form[aria-label="New goal"]');
  if (!form) return {ok: false, error: 'no goal composer'};
  const label = [...form.querySelectorAll('label')]
    .find((l) => l.textContent.trim().startsWith(labelStart));
  const el = label?.querySelector('input,textarea,select');
  if (!el) return {ok: false, error: 'missing field ' + labelStart};
  const proto = Object.getPrototypeOf(el);
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  setter ? setter.call(el, value) : (el.value = value);
  el.dispatchEvent(new Event(el.tagName === 'SELECT' ? 'change' : 'input', {bubbles: true}));
  return {ok: true, value: el.value};
}
"""

FILL_PROGRESS = """
(args) => {
  const [labelStart, value] = args;
  const form = document.querySelector('form[aria-label^="Log progress"]');
  if (!form) return {ok: false, error: 'no progress composer'};
  const label = [...form.querySelectorAll('label')]
    .find((l) => l.textContent.trim().startsWith(labelStart));
  const el = label?.querySelector('input,textarea,select');
  if (!el) return {ok: false, error: 'missing field ' + labelStart};
  const proto = Object.getPrototypeOf(el);
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  setter ? setter.call(el, value) : (el.value = value);
  el.dispatchEvent(new Event(el.tagName === 'SELECT' ? 'change' : 'input', {bubbles: true}));
  return {ok: true, value: el.value};
}
"""


def wait(client: CDP, expression: str, timeout: float = 20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = client.eval(expression)
        if value:
            return value
        time.sleep(0.25)
    return None


def api(client: CDP, method: str, path: str, body: dict | None = None):
    payload = json.dumps(body) if body is not None else "null"
    return client.eval(
        f"""
        (async () => {{
          const token = localStorage.getItem('potaeto_device_token');
          const base = localStorage.getItem('potaeto_core_url') || 'http://127.0.0.1:8010';
          const res = await fetch(base + {json.dumps(path)}, {{
            method: {json.dumps(method)},
            headers: {{Authorization: 'Bearer ' + token, 'Content-Type': 'application/json'}},
            body: {payload} === null ? null : JSON.stringify({payload}),
            credentials: 'include',
          }});
          const text = await res.text();
          let parsed = null; try {{ parsed = JSON.parse(text); }} catch (e) {{}}
          return {{status: res.status, body: parsed}};
        }})()
        """
    )


def open_polestar(client: CDP) -> None:
    if client.eval("location.pathname") != "/chat":
        client.navigate("http://tauri.localhost/chat")
    assert wait(client, "!!document.querySelector('[data-testid=header-overflow-btn]')")
    client.eval("document.querySelector('[data-testid=header-overflow-btn]').click()")
    assert wait(client, "!!document.querySelector('a[href=\"/polestar\"]')")
    client.eval("document.querySelector('a[href=\"/polestar\"]').click()")
    assert wait(
        client,
        "location.pathname === '/polestar' && !!document.querySelector('section[aria-label=\"Goals\"]')",
    )


def main() -> int:
    client = CDP(int(os.getenv("CDP_PORT", "9222")))
    summary: dict = {"feature": "polestar", "ok": False}
    try:
        open_polestar(client)
        client.screenshot(f"{SHOTS}/polestar-before.png")

        # Create the goal through the real composer.
        if client.eval(f"document.body.innerText.includes({json.dumps(GOAL_TITLE)})"):
            # Reuse a goal from an earlier run; the detail link is per-card, so
            # fetch the id from the API instead of guessing.
            goals = api(client, "GET", "/v1/polestar/goals?limit=100")
            goal = next((g for g in goals["body"]["goals"] if g["title"] == GOAL_TITLE), None)
            if not goal:
                raise AssertionError("goal title present but API lacks it")
            goal_id = goal["id"]
            summary["reusedGoal"] = True
        else:
            client.eval(
                "[...document.querySelectorAll('button')].find(b => b.textContent.trim() === 'New goal')?.click()"
            )
            assert wait(client, "!!document.querySelector('form[aria-label=\"New goal\"]')")
            for label, value in [
                ("Title", GOAL_TITLE),
                ("Why", GOAL_WHY),
                ("Horizon", "custom"),
                ("Target date", TARGET),
            ]:
                result = client.eval(f"({FILL})([{json.dumps(label)}, {json.dumps(value)}])")
                if not result or not result.get("ok"):
                    raise AssertionError(f"could not fill {label}: {result}")
            client.eval(
                "document.querySelector('form[aria-label=\"New goal\"] button[type=submit]').click()"
            )
            if not wait(client, f"document.body.innerText.includes({json.dumps(GOAL_TITLE)})"):
                raise AssertionError("created goal did not appear: " + str(client.eval("document.body.innerText.slice(0,700)")))
            goals = api(client, "GET", "/v1/polestar/goals?limit=100")
            goal = next((g for g in goals["body"]["goals"] if g["title"] == GOAL_TITLE), None)
            if not goal:
                raise AssertionError("created goal not returned by API")
            goal_id = goal["id"]

        summary["goalId"] = goal_id
        summary["goalTargetDate"] = goal.get("target_date")
        summary["goalHorizon"] = goal.get("horizon")
        client.screenshot(f"{SHOTS}/polestar-goal-created.png")

        # Add a milestone through the API (no UI composer exists yet), then
        # verify the detail page renders it.
        detail = api(client, "GET", f"/v1/polestar/goals/{goal_id}")
        milestone = next(
            (m for m in detail["body"].get("milestones", []) if m["title"] == MILESTONE),
            None,
        )
        if milestone is None:
            created = api(
                client,
                "POST",
                f"/v1/polestar/goals/{goal_id}/milestones",
                {"title": MILESTONE, "due_date": MILESTONE_DUE, "weight": 2},
            )
            if created["status"] != 201:
                raise AssertionError(f"milestone create failed: {created}")
            milestone = created["body"]
        summary["milestoneId"] = milestone["id"]

        client.navigate(f"http://tauri.localhost/polestar/goal?id={goal_id}")
        if not wait(client, f"document.body.innerText.includes({json.dumps(MILESTONE)})"):
            raise AssertionError("detail page does not show the milestone")
        if not wait(client, "document.body.innerText.includes('Milestones')"):
            raise AssertionError("milestone section missing")
        client.screenshot(f"{SHOTS}/polestar-goal-detail.png")
        summary["milestoneVisible"] = True

        # Log progress through the detail-page composer.
        client.eval(
            "[...document.querySelectorAll('button')].find(b => b.textContent.trim() === 'Log progress')?.click()"
        )
        assert wait(client, "!!document.querySelector('form[aria-label^=\"Log progress\"]')")
        for label, value in [
            ("What happened?", PROGRESS),
            ("Amount", "8"),
            ("Unit", "km"),
            ("Milestone", milestone["id"]),
        ]:
            result = client.eval(
                f"({FILL_PROGRESS})([{json.dumps(label)}, {json.dumps(value)}])"
            )
            if not result or not result.get("ok"):
                raise AssertionError(f"could not fill progress {label}: {result}")
        client.eval(
            "document.querySelector('form[aria-label^=\"Log progress\"] button[type=submit]').click()"
        )
        if not wait(client, f"document.body.innerText.includes({json.dumps(PROGRESS)})"):
            # One transient detail 404 was observed on the phone while the core
            # was busy; a reload resolves it. Retry once before failing.
            time.sleep(1)
            if client.eval("document.body.innerText.includes('not found')"):
                client.navigate(f"http://tauri.localhost/polestar/goal?id={goal_id}")
                wait(client, f"document.body.innerText.includes({json.dumps(PROGRESS)})")
        if not client.eval(f"document.body.innerText.includes({json.dumps(PROGRESS)})"):
            raise AssertionError("progress event not rendered: " + str(client.eval("document.body.innerText.slice(0,900)")))
        client.screenshot(f"{SHOTS}/polestar-progress-logged.png")
        summary["progressVisible"] = True

        # Complete the milestone (idempotent if a previous run already did).
        if client.eval(
            "[...document.querySelectorAll('button')].some(b => b.textContent.trim() === 'Mark done')"
        ):
            client.eval(
                "[...document.querySelectorAll('button')].find(b => b.textContent.trim() === 'Mark done').click()"
            )
            if not wait(
                client,
                "![...document.querySelectorAll('button')].some(b => b.textContent.trim() === 'Mark done')",
            ):
                raise AssertionError("milestone did not switch to done")
        if not client.eval("document.body.innerText.includes('· Done')"):
            raise AssertionError("milestone status is not Done")
        client.screenshot(f"{SHOTS}/polestar-milestone-done.png")
        summary["milestoneDone"] = True

        # Goals / Plan / Journey tabs.
        client.navigate("http://tauri.localhost/polestar")
        assert wait(client, f"document.body.innerText.includes({json.dumps(GOAL_TITLE)})")
        client.eval(
            "[...document.querySelectorAll('[role=tab]')].find(t => t.textContent.trim() === 'Plan')?.click()"
        )
        if not wait(
            client,
            f"document.body.innerText.includes({json.dumps(MILESTONE)})"
            " && /today/i.test(document.body.innerText)",
        ):
            raise AssertionError("Plan tab missing the milestone/today marker")
        client.screenshot(f"{SHOTS}/polestar-plan.png")
        summary["plan"] = True

        client.eval(
            "[...document.querySelectorAll('[role=tab]')].find(t => t.textContent.trim() === 'Journey')?.click()"
        )
        if not wait(client, f"document.body.innerText.includes({json.dumps(PROGRESS)})"):
            raise AssertionError("Journey tab missing the progress event")
        client.screenshot(f"{SHOTS}/polestar-journey.png")
        summary["journey"] = True

        # API + derived state.
        final = api(client, "GET", f"/v1/polestar/goals/{goal_id}")
        body = final["body"]
        summary["api"] = {
            "status": final["status"],
            "milestones": len(body.get("milestones", [])),
            "done": sum(1 for m in body.get("milestones", []) if m["status"] == "done"),
            "events": len(body.get("events", [])),
            "progressPct": body.get("summary", {}).get("progress_pct"),
        }
        if final["status"] != 200 or summary["api"]["done"] < 1 or summary["api"]["events"] < 1:
            raise AssertionError(f"API verification failed: {summary['api']}")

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
