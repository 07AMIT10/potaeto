#!/usr/bin/env bash
# Runtime logcat window check for the app host and WebView renderer.
#
# Scans for:
#   AwBrowserTerminator | Render process | FATAL EXCEPTION
#   ForegroundServiceDidNotStartInTimeException
#   POTAETO_RENDERER_GONE | lowmemorykiller | lmkd | tile memory limits
#
# A renderer death followed by POTAETO_RENDERER_GONE with a stable host PID is
# a controlled recovery (exit 0 unless --strict-recovery). An app-process death,
# a renderer death without a recovery marker, or an app/JS fatal is a failure.
#
# Exit codes:
#   0  clean, or an accepted controlled renderer recovery
#   2  controlled recovery found and --strict-recovery was set
#   3  uncontrolled app death (host pid changed/lost, LMKD kill, FGS timeout)
#   4  app or JS fatal exception
#   5  renderer death without POTAETO_RENDERER_GONE
#   6  renderer tile-memory limit exceeded
#   64 bad usage
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/qa/lib.sh
source "$SCRIPT_DIR/lib.sh"

DURATION=""
INPUT_LOG=""
OUT_LOG=""
STRICT_RECOVERY=0
HOST_PID_ENV="${POTAETO_HOST_PID:-}"

usage() {
  cat <<'EOF'
Usage: scripts/qa/runtime-check.sh [options]

Scans a live logcat window, or an existing capture, for uncontrolled app death
and renderer recovery. Prints counts and a classification; never dumps raw
logcat (it can contain chat/camera content).

Options:
  --duration SEC     Capture live logcat for SEC seconds (default: snapshot the
                     last 3000 lines)
  --logcat FILE      Analyze an existing capture instead of using a device
  --out FILE         Keep the live capture at FILE (default: a temp file)
  --host-pid PID     Host PID for an offline --logcat analysis
  --strict-recovery  Exit 2 on a controlled renderer recovery
  --help, -h         Print this help

Environment:
  ADB                  adb binary (default: adb)
  POTAETO_PHONE_SERIAL device serial when more than one is attached
  POTAETO_PACKAGE      app package id (default: com.potaeto.app)
  POTAETO_HOST_PID     host PID for offline analysis (same as --host-pid)

Exit codes:
  0   clean, or a controlled renderer recovery was accepted
  2   controlled recovery found with --strict-recovery
  3   uncontrolled app death
  4   app or JS fatal exception
  5   renderer death without a recovery marker
  6   renderer tile-memory limit exceeded
  64  bad usage

Limitations:
  - logcat is device-wide. Run it while only this app is under test; unrelated
    system FATAL lines are still classified as failures.
  - "controlled" means the marker is present and the host PID stayed the same.
    It is recorded, never hidden.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --duration)
      [[ $# -ge 2 ]] || { printf 'ERROR: --duration needs a value\n' >&2; exit 64; }
      DURATION="$2"; shift 2 ;;
    --logcat)
      [[ $# -ge 2 ]] || { printf 'ERROR: --logcat needs a value\n' >&2; exit 64; }
      INPUT_LOG="$2"; shift 2 ;;
    --out)
      [[ $# -ge 2 ]] || { printf 'ERROR: --out needs a value\n' >&2; exit 64; }
      OUT_LOG="$2"; shift 2 ;;
    --host-pid)
      [[ $# -ge 2 ]] || { printf 'ERROR: --host-pid needs a value\n' >&2; exit 64; }
      HOST_PID_ENV="$2"; shift 2 ;;
    --strict-recovery) STRICT_RECOVERY=1; shift ;;
    --help|-h) usage; exit 0 ;;
    *) printf 'ERROR: unknown option: %s\n' "$1" >&2; usage >&2; exit 64 ;;
  esac
done

if [[ -n "$DURATION" ]]; then
  qa_require_positive_int "--duration" "$DURATION" || exit 64
fi
if [[ -n "$INPUT_LOG" && -n "$DURATION" ]]; then
  printf 'ERROR: --logcat and --duration are mutually exclusive\n' >&2
  exit 64
fi
if [[ -n "$HOST_PID_ENV" && ! "$HOST_PID_ENV" =~ ^[0-9]+$ ]]; then
  printf 'ERROR: --host-pid must be a number\n' >&2
  exit 64
fi

WORK_FILE=""
cleanup() {
  qa_logcat_stop
  if [[ -n "$WORK_FILE" && -z "$OUT_LOG" ]]; then
    rm -f "$WORK_FILE"
  fi
}
trap cleanup EXIT INT TERM

PID_START="${HOST_PID_ENV:-}"
PID_END=""
PID_STABLE="unknown"

if [[ -n "$INPUT_LOG" ]]; then
  if [[ ! -f "$INPUT_LOG" || ! -s "$INPUT_LOG" ]]; then
    printf 'ERROR: --logcat file is missing or empty: %s\n' "$INPUT_LOG" >&2
    exit 64
  fi
  WORK_FILE="$INPUT_LOG"
  qa_info "analyzing existing capture"
else
  qa_require_device || qa_fail "no usable adb device"
  PID_START="$(qa_pid || true)"
  if [[ -z "$PID_START" ]]; then
    qa_fail "$POTAETO_PACKAGE is not running; start it before runtime-check"
  fi

  if [[ -n "$OUT_LOG" ]]; then
    WORK_FILE="$OUT_LOG"
    mkdir -p "$(dirname "$WORK_FILE")"
    : >"$WORK_FILE"
  else
    WORK_FILE="$(mktemp "${TMPDIR:-/tmp}/potaeto-runtime.XXXXXX")"
  fi

  if [[ -n "$DURATION" ]]; then
    qa_info "capturing logcat for ${DURATION}s (host pid $PID_START)"
    qa_logcat_start "$WORK_FILE"
    deadline=$(( $(date +%s) + DURATION ))
    while :; do
      now_pid="$(qa_pid || true)"
      if [[ -z "$now_pid" ]]; then
        PID_END=""
        PID_STABLE="no"
        break
      fi
      if [[ "$now_pid" != "$PID_START" ]]; then
        PID_END="$now_pid"
        PID_STABLE="no"
        break
      fi
      if (( $(date +%s) >= deadline )); then
        break
      fi
      sleep 1
    done
    qa_logcat_stop
  else
    qa_info "scanning the last 3000 logcat lines (host pid $PID_START)"
    qa_adb logcat -d -v threadtime -t 3000 >"$WORK_FILE" 2>/dev/null || true
  fi

  PID_END="$(qa_pid || true)"
  if [[ -z "$PID_END" ]]; then
    PID_STABLE="no"
  elif [[ "$PID_END" != "$PID_START" ]]; then
    PID_STABLE="no"
  elif [[ "$PID_STABLE" != "no" ]]; then
    PID_STABLE="yes"
  fi
fi

if [[ ! -s "$WORK_FILE" ]]; then
  printf 'ERROR: logcat capture is empty\n' >&2
  exit 1
fi

# qa_runtime_classify returns 0/2/3/4/5 and prints one summary line.
set +e
report="$(qa_runtime_classify "$WORK_FILE" "$PID_START")"
classify_rc=$?
set -e

printf 'runtime host_pid_start=%s host_pid_end=%s host_pid_stable=%s\n' \
  "${PID_START:-unknown}" "${PID_END:-unknown}" "$PID_STABLE"
printf '%s\n' "$report"

if [[ "$PID_STABLE" == "no" ]]; then
  printf 'RESULT FAIL uncontrolled_app_death (host pid changed or disappeared)\n' >&2
  qa_marker FAIL "runtime-check host_pid_stable=no pid_start=${PID_START:-unknown} pid_end=${PID_END:-unknown}"
  exit 3
fi

case "$classify_rc" in
  0)
    printf 'RESULT PASS clean\n'
    qa_pass "runtime-check clean"
    ;;
  2)
    if (( STRICT_RECOVERY == 1 )); then
      printf 'RESULT FAIL controlled_renderer_recovery (--strict-recovery)\n' >&2
      qa_marker FAIL "runtime-check controlled_recovery strict=yes"
      exit 2
    fi
    printf 'RESULT PASS controlled_renderer_recovery (host pid stable; record the recovery count)\n'
    qa_pass "runtime-check controlled recovery accepted"
    ;;
  3)
    printf 'RESULT FAIL uncontrolled_app_death\n' >&2
    qa_marker FAIL "runtime-check uncontrolled_app_death"
    exit 3
    ;;
  4)
    printf 'RESULT FAIL app_or_js_fatal\n' >&2
    qa_marker FAIL "runtime-check app_or_js_fatal"
    exit 4
    ;;
  5)
    printf 'RESULT FAIL renderer_death_without_recovery\n' >&2
    qa_marker FAIL "runtime-check renderer_death_without_recovery"
    exit 5
    ;;
  6)
    printf 'RESULT FAIL tile_memory_exceeded\n' >&2
    qa_marker FAIL "runtime-check tile_memory_exceeded"
    exit 6
    ;;
  *)
    printf 'ERROR: could not classify the capture\n' >&2
    exit 1
    ;;
esac
