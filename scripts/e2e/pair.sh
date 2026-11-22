#!/usr/bin/env bash
# Pair the debug APK with the E2E core through the real /pair UI.
#
# Creates a single-use code in data/e2e-phone.db, attaches to the WebView's
# DevTools socket, fills the form, and waits for /chat. Prints only a success
# line; the code and device token stay out of stdout.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PY=(uv run --project apps/orchestrator python)
"${PY[@]}" scripts/e2e/cdp.py url >/dev/null 2>&1 || {
  echo "WebView DevTools is not reachable; starting the app" >&2
  adb shell am start -n com.potaeto.app/.MainActivity >/dev/null
  sleep 4
}

./scripts/e2e/connect-devtools.sh >/dev/null

if "${PY[@]}" scripts/e2e/cdp.py eval \
  "(async()=>{const t=localStorage.getItem('potaeto_device_token');if(!t)return false;const b=localStorage.getItem('potaeto_core_url')||'http://127.0.0.1:8010';try{const r=await fetch(b+'/v1/auth/me',{headers:{Authorization:'Bearer '+t},cache:'no-store'});return r.ok;}catch(e){return false;}})()" \
  | grep -qx true; then
  echo "phone already paired and the token is valid"
  exit 0
fi

# Stale token after a core reset: drop it so the pair form is used again.
"${PY[@]}" scripts/e2e/cdp.py eval \
  "(()=>{localStorage.removeItem('potaeto_device_token');return true;})()" >/dev/null

CODE="$("${PY[@]}" scripts/e2e/pair-code.py)"
POTAETO_E2E_PAIR_CODE="$CODE" "${PY[@]}" scripts/e2e/pair-device.py
