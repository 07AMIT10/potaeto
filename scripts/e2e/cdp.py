#!/usr/bin/env python3
"""Tiny Chrome DevTools Protocol client for the Potaeto Android WebView.

The debug APK exposes the Tauri WebView over the abstract socket
``webview_devtools_remote_<pid>``. ``scripts/e2e/connect-devtools.sh`` forwards
it to 127.0.0.1:9222; this client then evaluates JS, navigates, and captures
screenshots on the phone.

Examples:
  cdp.py eval 'document.body.innerText'
  cdp.py navigate http://tauri.localhost/pair
  cdp.py screenshot /tmp/opencode/e2e-phone/pair.png
  cdp.py eval-file /tmp/probe.js
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
import urllib.request

from websockets.sync.client import connect

DEFAULT_PORT = 9222


def target(port: int) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
        pages = json.load(r)
    for page in pages:
        if page.get("type") == "page":
            return page
    raise SystemExit("no WebView page target found (is the app running?)")


class CDP:
    def __init__(self, port: int = DEFAULT_PORT) -> None:
        self.port = port
        page = target(port)
        self.ws = connect(page["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024)
        self.next_id = 0

    def reconnect(self) -> None:
        """Re-attach to the page after a full document navigation."""
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001 - already closed by the navigation
            pass
        page = target(self.port)
        self.ws = connect(page["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024)

    def call(self, method: str, params: dict | None = None, timeout: float = 30.0):
        self.next_id += 1
        msg_id = self.next_id
        self.ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        while True:
            raw = self.ws.recv(timeout=timeout)
            msg = json.loads(raw)
            if msg.get("id") == msg_id:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    def eval(self, expression: str, await_promise: bool = True):
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": True,
                "userGesture": True,
            },
        )
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            raise RuntimeError(details.get("exception", {}).get("description") or details)
        return result.get("result", {}).get("value")

    def navigate(self, url: str) -> None:
        self.call("Page.navigate", {"url": url})
        import time

        time.sleep(1.0)
        self.reconnect()
        for _ in range(100):
            state = self.eval("document.readyState", await_promise=False)
            if state == "complete":
                return
            time.sleep(0.1)

    def screenshot(self, path: str) -> None:
        data = self.call("Page.captureScreenshot", {"format": "png"})
        with open(path, "wb") as fh:
            fh.write(base64.b64decode(data["data"]))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("command", choices=["eval", "eval-file", "navigate", "screenshot", "url"])
    parser.add_argument("arg", nargs="?")
    args = parser.parse_args()

    client = CDP(args.port)
    try:
        if args.command == "eval":
            value = client.eval(args.arg or "undefined")
            print(json.dumps(value, indent=2) if not isinstance(value, str) else value)
        elif args.command == "eval-file":
            with open(args.arg or "", encoding="utf-8") as fh:
                value = client.eval(fh.read())
            print(json.dumps(value, indent=2) if not isinstance(value, str) else value)
        elif args.command == "navigate":
            client.navigate(args.arg or "")
            print(client.eval("location.href", await_promise=False))
        elif args.command == "screenshot":
            client.screenshot(args.arg or "/tmp/opencode/e2e-phone/screen.png")
            print(args.arg)
        elif args.command == "url":
            print(client.eval("location.href", await_promise=False))
    finally:
        client.ws.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
