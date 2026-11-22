#!/usr/bin/env bash
# Forward the debug WebView's DevTools socket to localhost:9222.
#
# The abstract socket is named after the app's PID, so this re-forwards after
# every relaunch. Idempotent: safe to run before each CDP script.
set -euo pipefail

PORT="${CDP_PORT:-9222}"
PID="$(adb shell pidof com.potaeto.app | tr -d '\r')"
if [[ -z "$PID" ]]; then
  echo "com.potaeto.app is not running; launching it" >&2
  adb shell am start -n com.potaeto.app/.MainActivity >/dev/null
  sleep 3
  PID="$(adb shell pidof com.potaeto.app | tr -d '\r')"
fi
[[ -n "$PID" ]] || { echo "could not find app pid" >&2; exit 1; }
adb forward --remove "tcp:$PORT" >/dev/null 2>&1 || true
adb forward "tcp:$PORT" "localabstract:webview_devtools_remote_$PID" >/dev/null
echo "CDP on http://127.0.0.1:$PORT (pid $PID)"
