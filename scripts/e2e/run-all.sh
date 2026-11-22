#!/usr/bin/env bash
# Full on-device E2E run against the connected Android phone.
#
# Assumes: debug APK installed (see README), core reachable on 127.0.0.1:8010
# via `adb reverse`, and a fresh DB is acceptable.
#
# Usage: scripts/e2e/run-all.sh [--reset] [--skip-pair]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
PY=(uv run --project apps/orchestrator python)
SHOTS=/tmp/opencode/e2e-phone
mkdir -p "$SHOTS"

RESET=0
PAIR=1
for arg in "$@"; do
  case "$arg" in
    --reset) RESET=1 ;;
    --skip-pair) PAIR=0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

adb reverse tcp:8010 tcp:8010 >/dev/null
if curl -fsS http://127.0.0.1:8010/v1/health >/dev/null 2>&1; then
  if [[ $RESET == 1 ]]; then
    echo "core is already running; stop it before using --reset" >&2
    exit 2
  fi
else
  nohup ./scripts/e2e/start-core.sh $([[ $RESET == 1 ]] && echo --reset) \
    > "$SHOTS/core.log" 2>&1 &
  echo $! > "$SHOTS/core.pid"
  for _ in $(seq 1 40); do
    curl -fsS http://127.0.0.1:8010/v1/health >/dev/null 2>&1 && break
    sleep 0.5
  done
fi

if [[ $RESET == 1 || ! -f "$SHOTS/pair-host.json" ]]; then
  CODE="$("${PY[@]}" scripts/e2e/pair-code.py)"
  curl -fsS -X POST http://127.0.0.1:8010/v1/auth/pair \
    -H 'Content-Type: application/json' \
    -d "{\"code\":\"$CODE\",\"device_name\":\"e2e-host\"}" \
    > "$SHOTS/pair-host.json"
  echo "paired host device"
fi

"${PY[@]}" scripts/e2e/seed-library.py

./scripts/e2e/connect-devtools.sh
if [[ $PAIR == 1 ]]; then
  ./scripts/e2e/pair.sh
fi

rc=0
for t in test-notes test-polestar test-library test-remote; do
  echo "=== $t ==="
  if ! "${PY[@]}" "scripts/e2e/$t.py" | tee "$SHOTS/$t.json"; then
    rc=1
  fi
done

adb exec-out screencap -p > "$SHOTS/final-screen.png"
adb logcat -d > "$SHOTS/logcat-raw.txt"
echo "results in $SHOTS"
exit $rc
