#!/usr/bin/env python3
"""Pair the Android app through its real /pair UI over the WebView DevTools.

Reads the single-use code from argv (or $POTAETO_E2E_PAIR_CODE), clicks
through the home screen, fills both fields with React-compatible input events,
submits the form, and waits for /chat. Never prints the code or the token.

Exit codes: 0 paired, 2 UI timeout/error with the visible alert text.
"""

from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

from cdp import CDP  # noqa: E402

DEVICE_NAME = os.getenv("POTAETO_E2E_DEVICE_NAME", "e2e-phone")
TIMEOUT_SECONDS = 25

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


def wait(client: CDP, expression: str, timeout: float = TIMEOUT_SECONDS):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = client.eval(expression)
        if last:
            return last
        time.sleep(0.25)
    return last


def set_input(client: CDP, selector: str, value: str) -> dict:
    expression = f"({SET_VALUE})([{json.dumps(selector)}, {json.dumps(value)}])"
    return client.eval(expression) or {"ok": False}


def main() -> int:
    code = (sys.argv[1] if len(sys.argv) > 1 else os.getenv("POTAETO_E2E_PAIR_CODE", "")).strip()
    if not code:
        print("missing pairing code", file=sys.stderr)
        return 2

    client = CDP(int(os.getenv("CDP_PORT", "9222")))
    try:
        # Start from the home screen and follow the real link.
        client.eval("location.pathname !== '/' && (location.href = '/')")
        time.sleep(0.5)
        if client.eval("location.pathname") != "/pair":
            clicked = client.eval(
                """
                (() => {
                  const link = [...document.querySelectorAll('a')]
                    .find((a) => a.getAttribute('href') === '/pair');
                  if (!link) return false;
                  link.click();
                  return true;
                })()
                """
            )
            if not clicked:
                client.eval("location.href = '/pair'")
        wait(client, "location.pathname === '/pair'")

        wait(client, "!!document.querySelector('#code')")
        result = set_input(client, "#code", code)
        if not result.get("ok"):
            print(f"could not fill code: {result}", file=sys.stderr)
            return 2
        result = set_input(client, "#device_name", DEVICE_NAME)
        if not result.get("ok"):
            print(f"could not fill device name: {result}", file=sys.stderr)
            return 2

        client.eval(
            """
            (() => {
              const form = document.querySelector('#code')?.closest('form');
              if (!form) return false;
              form.querySelector('button[type=submit]')?.click();
              return true;
            })()
            """
        )

        paired = wait(
            client,
            "(() => { const t = localStorage.getItem('potaeto_device_token');"
            " return t ? {path: location.pathname, tokenLength: t.length} : null; })()",
            timeout=20,
        )
        if not paired:
            alert = client.eval(
                "document.querySelector('[role=alert]')?.innerText || document.body.innerText.slice(0, 300)"
            )
            print(f"pairing did not complete: {alert}", file=sys.stderr)
            return 2

        # Give the redirect a beat, then confirm /chat rendered.
        wait(client, "location.pathname === '/chat'", timeout=15)
        print(json.dumps({"paired": True, "path": client.eval("location.pathname"), "device": DEVICE_NAME}))
        return 0
    finally:
        client.ws.close()


if __name__ == "__main__":
    raise SystemExit(main())
