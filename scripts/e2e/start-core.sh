#!/usr/bin/env bash
# Start a disposable Potaeto core for on-device E2E testing.
#
# Listens on 127.0.0.1:8010 (reachable from the phone via `adb reverse`), uses
# a fresh SQLite DB plus library directory under data/, and enables the
# audiobook library rooted at the Telegram downloads folder.
#
# Usage: scripts/e2e/start-core.sh [--reset]
#   --reset  delete the E2E DB/library before starting
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ORCH="$ROOT/apps/orchestrator"
DB="$ROOT/data/e2e-phone.db"
LIB="$ROOT/data/e2e-library"
PORT="${POTAETO_E2E_PORT:-8010}"
FFMPEG_DIR="${POTAETO_E2E_FFMPEG_DIR:-}"
SCAN_ROOT="${POTAETO_LIBRARY_SCAN_ROOTS:-}"

if [[ -n "$FFMPEG_DIR" ]]; then
  PATH="$FFMPEG_DIR:$PATH"
fi
if ! command -v ffprobe >/dev/null 2>&1; then
  echo "ffprobe is not on PATH; set POTAETO_E2E_FFMPEG_DIR to the folder containing ffmpeg/ffprobe" >&2
  exit 1
fi
if [[ -z "$SCAN_ROOT" ]]; then
  echo "set POTAETO_LIBRARY_SCAN_ROOTS to the folder the library may read" >&2
  exit 1
fi

if [[ "${1:-}" == "--reset" ]]; then
  rm -f "$DB" "$DB"-wal "$DB"-shm
  rm -rf "$LIB"
  shift
fi
mkdir -p "$ROOT/data" "$LIB"

cd "$ORCH"
exec env \
  POTAETO_DB_PATH="$DB" \
  POTAETO_LIBRARY_ENABLED=1 \
  POTAETO_LIBRARY_DIR="$LIB" \
  POTAETO_LIBRARY_SCAN_ROOTS="$SCAN_ROOT" \
  POTAETO_MEDIA_TICKET_SECRET=e2e-secret \
  POTAETO_COOKIE_SECURE=0 \
  POTAETO_VOICE_AUTH=warn \
  PATH="$FFMPEG_DIR:$PATH" \
  uv run --frozen uvicorn app.main:app --host 127.0.0.1 --port "$PORT" "$@"
