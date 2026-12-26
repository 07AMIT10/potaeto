#!/usr/bin/env python3
"""Exercise the Notes UI on the paired phone and verify the core agrees.

Covers: overflow-menu navigation, manual draft creation, confirmation, the
Confirmed tab, and search. Screenshots land in /tmp/opencode/e2e-phone/.
Prints a JSON summary (no tokens).
"""

from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

from cdp import CDP  # noqa: E402

SHOTS = "/tmp/opencode/e2e-phone"
TITLE = "E2E note from phone"
QUOTE = "The half marathon starts with a single step."
BODY = "Captured on the test phone during the phone E2E pass."
TAGS = "e2e, phone"
ANCHOR = "Polestar"

SET_VALUE = """
(args) => {
  const [selector, value] = args;
  const el = document.querySelector(selector);
  if (!el) return {ok: false, error: 'missing ' + selector};
  const proto = Object.getPrototypeOf(el);
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  setter ? setter.call(el, value) : (el.value = value);
  el.dispatchEvent(new Event('input', {bubbles: true, cancelable: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return {ok: true, value: el.value};
}
"""


def set_input(client: CDP, selector: str, value: str) -> dict:
    return client.eval(f"({SET_VALUE})([{json.dumps(selector)}, {json.dumps(value)}])") or {}


def wait(client: CDP, expression: str, timeout: float = 15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = client.eval(expression)
        if value:
            return value
        time.sleep(0.25)
    return None


def open_notes(client: CDP) -> None:
    client.eval("location.pathname !== '/chat' && (location.href='/chat')")
    wait(client, "!!document.querySelector('[data-testid=header-overflow-btn]')")
    client.eval(
        "document.querySelector('[data-testid=header-overflow-btn]').click()"
    )
    wait(client, "!!document.querySelector('a[href=\"/notes\"]')")
    client.eval("document.querySelector('a[href=\"/notes\"]').click()")
    assert wait(client, "location.pathname === '/notes' && !!document.querySelector('#note-composer-quote')")


def main() -> int:
    client = CDP(int(os.getenv("CDP_PORT", "9222")))
    summary: dict = {"feature": "notes", "ok": False}
    try:
        open_notes(client)
        client.screenshot(f"{SHOTS}/notes-empty.png")

        for selector, value in [
            ("#note-composer-title", TITLE),
            ("#note-composer-quote", QUOTE),
            ("#note-composer-body", BODY),
            ("#note-composer-tags", TAGS),
            ("#note-composer-anchor", ANCHOR),
        ]:
            result = set_input(client, selector, value)
            if not result.get("ok"):
                raise AssertionError(f"could not fill {selector}: {result}")

        client.eval("document.querySelector('#note-composer-quote').closest('form').querySelector('button[type=submit]').click()")
        if not wait(client, f"document.body.innerText.includes({json.dumps(QUOTE)}) && document.body.innerText.includes('Draft')"):
            raise AssertionError("draft did not appear: " + str(client.eval("document.body.innerText.slice(0,600)")))
        client.screenshot(f"{SHOTS}/notes-draft.png")
        summary["draftVisible"] = True

        # The note id comes from the confirm button's aria-label.
        note_id = client.eval(
            "(() => { const b=[...document.querySelectorAll('button')].find(b=>b.getAttribute('aria-label')?.startsWith('Confirm note '));"
            " return b ? b.getAttribute('aria-label').replace('Confirm note ','') : null; })()"
        )
        if not note_id:
            raise AssertionError("no confirm button for the new draft")
        summary["noteId"] = note_id

        client.eval(
            "(() => { const b=[...document.querySelectorAll('button')].find(b=>b.getAttribute('aria-label')?.startsWith('Confirm note ')); b?.click(); return !!b; })()"
        )
        # Drafts tab refreshes without the confirmed note.
        gone = wait(
            client,
            f"!document.body.innerText.includes({json.dumps(QUOTE)})",
            timeout=15,
        )
        if not gone:
            raise AssertionError("confirmed note still in Drafts: " + str(client.eval("document.body.innerText.slice(0,600)")))

        # Confirmed tab shows it.
        client.eval(
            "[...document.querySelectorAll('[role=tab]')].find(t=>t.textContent.startsWith('Confirmed'))?.click()"
        )
        if not wait(client, f"document.body.innerText.includes({json.dumps(QUOTE)}) && document.body.innerText.includes('Confirmed')"):
            raise AssertionError("confirmed tab does not list the note")
        client.screenshot(f"{SHOTS}/notes-confirmed.png")
        summary["confirmedVisible"] = True
        summary["tagsVisible"] = bool(
            client.eval("document.body.innerText.includes('#e2e') && document.body.innerText.includes('#phone')")
        )
        summary["anchorVisible"] = bool(client.eval("document.body.innerText.includes('Polestar')"))

        # Search narrows to the note; a miss shows the empty state.
        set_input(client, "#notes-search", "single step")
        if not wait(client, f"document.body.innerText.includes({json.dumps(QUOTE)})"):
            raise AssertionError("search did not find the note")
        set_input(client, "#notes-search", "zzz-no-such-note")
        if not wait(client, "document.body.innerText.includes('Nothing matches')"):
            raise AssertionError("search miss did not show the empty state")
        client.screenshot(f"{SHOTS}/notes-search-miss.png")
        set_input(client, "#notes-search", "single step")
        if not wait(client, f"document.body.innerText.includes({json.dumps(QUOTE)})"):
            raise AssertionError("search did not recover")
        client.screenshot(f"{SHOTS}/notes-search-hit.png")
        summary["search"] = True

        # Server truth: the authenticated API returns the confirmed note.
        api = client.eval(
            """
            (async () => {
              const token = localStorage.getItem('potaeto_device_token');
              const base = localStorage.getItem('potaeto_core_url') || 'http://127.0.0.1:8010';
              const res = await fetch(base + '/v1/notes?status=confirmed&q=single%20step', {
                headers: {Authorization: 'Bearer ' + token},
                credentials: 'include',
              });
              const body = await res.json();
              const ids = (body.notes ?? []).map((n) => n.id);
              const note = (body.notes ?? []).find((n) => n.title === 'E2E note from phone') ?? null;
              return {status: res.status, count: body.notes?.length ?? -1,
                      ids,
                      note: note ? {id: note.id, status: note.status, tags: note.tags, title: note.title} : null};
            })()
            """
        )
        summary["api"] = api
        if not api or api.get("status") != 200 or api.get("count", 0) < 1:
            raise AssertionError(f"API verification failed: {api}")
        if not any(note == note_id for note in (api.get("ids") or [])):
            raise AssertionError("API search did not include the phone-created note")

        summary["ok"] = True
        return 0
    except Exception as exc:  # noqa: BLE001
        summary["error"] = str(exc)
        return 1
    finally:
        print(json.dumps(summary, indent=2))
        client.ws.close()


if __name__ == "__main__":
    raise SystemExit(main())
