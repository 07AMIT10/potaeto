#!/usr/bin/env bash
# Home/return stress for the short foreground-service keep-alive.
#
# Each cycle checks the POTAETO_KEEPALIVE contract:
#   POTAETO_KEEPALIVE start requested
#       -> POTAETO_KEEPALIVE foreground
#       -> host oom_score_adj rises off 0 while behind (expected ~51)
#       -> back to 0 within POTAETO_RETURN_WAIT_SEC after the app returns
#
# Then it scans that cycle's logcat for ForegroundServiceDidNotStartInTimeException,
# FATAL EXCEPTION, and am_proc_died. The app is launched first, so a force-stopped
# app is safe to start from.
#
# This script does NOT know the app's layout. --picker taps the coordinates in
# POTAETO_UPLOAD_X/POTAETO_UPLOAD_Y and cancels with Back; set them for the
# current device/theme, and expect to re-measure after a UI change.
#
# Exit codes:
#   0  every cycle passed
#   1  one or more cycles failed
#   64 bad usage
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/qa/lib.sh
source "$SCRIPT_DIR/lib.sh"

CYCLES=10
PICKER=0
OUT_DIR=""

usage() {
  cat <<'EOF'
Usage: scripts/qa/fgs-stress.sh [options]

Runs N Home/return cycles and verifies the keep-alive foreground-service state.

Options:
  --cycles N      Number of cycles (default: 10, must be > 0)
  --picker        Also tap the upload button before each Home. Requires
                  POTAETO_UPLOAD_X and POTAETO_UPLOAD_Y.
  --out-dir DIR   Keep per-cycle logcat files in DIR (default: a temp dir that
                  is removed on exit)
  --help, -h      Print this help

Environment:
  ADB                     adb binary (default: adb)
  POTAETO_PHONE_SERIAL    device serial when more than one is attached
  POTAETO_PACKAGE         app package id (default: com.potaeto.app)
  POTAETO_UPLOAD_X/Y      upload-button tap coordinates for --picker
  POTAETO_FGS_WAIT_SEC    seconds to wait for the foreground marker (default: 5)
  POTAETO_RETURN_WAIT_SEC seconds after return to wait for adj 0 (default: 3;
                          the stop is deliberately delayed by 1 s)
  POTAETO_BEHIND_ADJ_MAX  highest acceptable background oom_score_adj
                          (default: 100; the reference device sits near 51)
  POTAETO_RETURN_ADJ_MAX  highest acceptable foreground oom_score_adj (default: 0)
  POTAETO_PICKER_WAIT_SEC seconds to wait after tapping upload (default: 1)

Exit codes:
  0   all cycles passed
  1   a cycle failed, or the app died during a cycle
  64  bad usage

What this does not automate:
  - choosing the upload button. Coordinates come from the environment.
  - proving the photo picker opened. The logcat markers are authoritative; a
    mistimed tap shows up as a missing start requested marker.
  - installing or building the APK.

Record a controlled renderer recovery separately. It does not make an FGS cycle
pass or fail by itself, but it must not be hidden.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --cycles)
      [[ $# -ge 2 ]] || { printf 'ERROR: --cycles needs a value\n' >&2; exit 64; }
      CYCLES="$2"; shift 2 ;;
    --picker) PICKER=1; shift ;;
    --out-dir)
      [[ $# -ge 2 ]] || { printf 'ERROR: --out-dir needs a value\n' >&2; exit 64; }
      OUT_DIR="$2"; shift 2 ;;
    --help|-h) usage; exit 0 ;;
    *) printf 'ERROR: unknown option: %s\n' "$1" >&2; usage >&2; exit 64 ;;
  esac
done

if ! qa_require_positive_int "--cycles" "$CYCLES"; then
  exit 64
fi
[[ "$CYCLES" =~ ^[0-9]+$ ]] || exit 64

FGS_WAIT_SEC="${POTAETO_FGS_WAIT_SEC:-5}"
RETURN_WAIT_SEC="${POTAETO_RETURN_WAIT_SEC:-3}"
PICKER_WAIT_SEC="${POTAETO_PICKER_WAIT_SEC:-1}"
BEHIND_ADJ_MAX="${POTAETO_BEHIND_ADJ_MAX:-100}"
RETURN_ADJ_MAX="${POTAETO_RETURN_ADJ_MAX:-0}"
for pair in "POTAETO_FGS_WAIT_SEC:$FGS_WAIT_SEC" \
            "POTAETO_RETURN_WAIT_SEC:$RETURN_WAIT_SEC" \
            "POTAETO_PICKER_WAIT_SEC:$PICKER_WAIT_SEC"; do
  qa_require_positive_int "${pair%%:*}" "${pair#*:}" || exit 64
done
[[ "$BEHIND_ADJ_MAX" =~ ^-?[0-9]+$ ]] || { printf 'ERROR: POTAETO_BEHIND_ADJ_MAX must be an integer\n' >&2; exit 64; }
[[ "$RETURN_ADJ_MAX" =~ ^-?[0-9]+$ ]] || { printf 'ERROR: POTAETO_RETURN_ADJ_MAX must be an integer\n' >&2; exit 64; }

if (( PICKER == 1 )); then
  if [[ -z "${POTAETO_UPLOAD_X:-}" || -z "${POTAETO_UPLOAD_Y:-}" ]]; then
    printf 'ERROR: --picker needs POTAETO_UPLOAD_X and POTAETO_UPLOAD_Y (no layout is hard-coded)\n' >&2
    exit 64
  fi
  if [[ ! "$POTAETO_UPLOAD_X" =~ ^[0-9]+$ || ! "$POTAETO_UPLOAD_Y" =~ ^[0-9]+$ ]]; then
    printf 'ERROR: POTAETO_UPLOAD_X/Y must be positive integers\n' >&2
    exit 64
  fi
fi

qa_require_device || qa_fail "no usable adb device"

WORK_DIR="${OUT_DIR:-$(mktemp -d "${TMPDIR:-/tmp}/potaeto-fgs.XXXXXX")}"
mkdir -p "$WORK_DIR"
cleanup() {
  qa_logcat_stop
  if [[ -z "$OUT_DIR" ]]; then
    rm -rf "$WORK_DIR"
  fi
}
trap cleanup EXIT INT TERM

# Dump logcat since the last clear to a file.
capture_log() {
  local file="$1"
  qa_adb logcat -d -v threadtime >"$file" 2>/dev/null || true
}

# Wait for both keep-alive markers, polling logcat. Prints the marker summary.
wait_for_promotion() {
  local file="$1" deadline markers requested foreground
  deadline=$(( $(date +%s) + FGS_WAIT_SEC ))
  while :; do
    capture_log "$file"
    markers="$(qa_fgs_markers "$file")"
    requested="${markers#*requested=}"; requested="${requested%% *}"
    foreground="${markers#*foreground=}"; foreground="${foreground%% *}"
    if (( requested > 0 && foreground > 0 )); then
      printf '%s\n' "$markers"
      return 0
    fi
    if (( $(date +%s) >= deadline )); then
      printf '%s\n' "$markers"
      return 1
    fi
    sleep 0.25
  done
}

# Poll oom_score_adj until it is <= max, or the deadline passes.
wait_for_adj() {
  local pid="$1" max="$2" timeout="$3" deadline adj
  deadline=$(( $(date +%s) + timeout ))
  while :; do
    adj="$(qa_oom_adj "$pid" || true)"
    if [[ -n "$adj" ]] && (( adj <= max )); then
      printf '%s\n' "$adj"
      return 0
    fi
    if (( $(date +%s) >= deadline )); then
      printf '%s\n' "${adj:-unknown}"
      return 1
    fi
    sleep 0.25
  done
}

FAILURES=0
PROMOTION_MARKER=""
APP_PID=""

qa_info "cycles=$CYCLES picker=$PICKER work_dir=$WORK_DIR"
qa_foreground_app || qa_fail "could not launch $POTAETO_PACKAGE"
sleep 1
APP_PID="$(qa_pid || true)"
[[ -n "$APP_PID" ]] || qa_fail "no host pid after launch"

# Start from a clean foreground state. A foreground keep-alive here means a
# previous run left the app half-backgrounded. onResume schedules the stop 1 s
# after launch, so allow a short settle window before failing.
fgs=""
for _ in 1 2 3 4 5 6; do
  fgs="$(qa_fgs_state || true)"
  [[ "$fgs" == *"foreground=yes"* ]] || break
  sleep 0.5
done
if [[ "$fgs" == *"foreground=yes"* ]]; then
  qa_fail "KeepAliveService is already foreground before cycle 1; return the app to the foreground and retry"
fi

for (( cycle = 1; cycle <= CYCLES; cycle++ )); do
  log="$WORK_DIR/cycle-$cycle.log"
  qa_adb logcat -c >/dev/null 2>&1 || true
  cycle_ok=1

  APP_PID="$(qa_pid || true)"
  if [[ -z "$APP_PID" ]]; then
    printf 'cycle=%d/%d result=FAIL reason=app_not_running\n' "$cycle" "$CYCLES"
    FAILURES=$((FAILURES + 1))
    break
  fi

  if (( PICKER == 1 )); then
    qa_adb shell input tap "$POTAETO_UPLOAD_X" "$POTAETO_UPLOAD_Y" >/dev/null 2>&1 || true
    sleep "$PICKER_WAIT_SEC"
    # Cancel the system picker; the app resumes and the keep-alive should still
    # be promoted while it is covered.
    qa_adb shell input keyevent KEYCODE_BACK >/dev/null 2>&1 || true
    sleep 0.5
    qa_foreground_app >/dev/null 2>&1 || true
  fi

  # Home: the Activity pauses and requests the keep-alive.
  qa_adb shell input keyevent KEYCODE_HOME >/dev/null 2>&1 || true

  if ! markers="$(wait_for_promotion "$log")"; then
    printf 'cycle=%d/%d result=FAIL reason=missing_foreground_marker %s\n' "$cycle" "$CYCLES" "$markers"
    cycle_ok=0
  else
    PROMOTION_MARKER="$markers"
  fi

  APP_PID="$(qa_pid || true)"
  if [[ -z "$APP_PID" ]]; then
    printf 'cycle=%d/%d result=FAIL reason=app_died_after_home\n' "$cycle" "$CYCLES"
    FAILURES=$((FAILURES + 1))
    break
  fi

  behind_adj="$(qa_oom_adj "$APP_PID" || true)"
  if [[ -z "$behind_adj" ]]; then
    printf 'cycle=%d/%d result=FAIL reason=oom_score_adj_unreadable\n' "$cycle" "$CYCLES"
    cycle_ok=0
  elif (( behind_adj <= 0 )); then
    printf 'cycle=%d/%d result=FAIL reason=no_promotion adj=%s\n' "$cycle" "$CYCLES" "$behind_adj"
    cycle_ok=0
  elif (( behind_adj > BEHIND_ADJ_MAX )); then
    printf 'cycle=%d/%d result=FAIL reason=adj_too_high adj=%s max=%s\n' \
      "$cycle" "$CYCLES" "$behind_adj" "$BEHIND_ADJ_MAX"
    cycle_ok=0
  fi

  behind_fgs="$(qa_fgs_state || true)"
  if [[ "$behind_fgs" != *"foreground=yes"* ]]; then
    printf 'cycle=%d/%d result=FAIL reason=fgs_not_foreground state=%s\n' \
      "$cycle" "$CYCLES" "${behind_fgs:-unknown}"
    cycle_ok=0
  fi

  # Return to the app. The stop is delayed 1 s, so allow that window.
  qa_foreground_app >/dev/null 2>&1 || true
  if ! return_adj="$(wait_for_adj "$APP_PID" "$RETURN_ADJ_MAX" "$RETURN_WAIT_SEC")"; then
    printf 'cycle=%d/%d result=FAIL reason=adj_not_restored adj=%s max=%s\n' \
      "$cycle" "$CYCLES" "$return_adj" "$RETURN_ADJ_MAX"
    cycle_ok=0
  fi

  capture_log "$log"
  if grep -qE 'ForegroundServiceDidNotStartInTimeException|FATAL EXCEPTION|am_proc_died.*'"${POTAETO_PACKAGE//./\\.}"'|POTAETO_KEEPALIVE (start blocked|start denied|startForeground failed)' "$log"; then
    printf 'cycle=%d/%d result=FAIL reason=fatal_or_fgs_error see=%s\n' "$cycle" "$CYCLES" "$log"
    cycle_ok=0
  fi

  if (( cycle_ok == 1 )); then
    printf 'cycle=%d/%d result=PASS adj_behind=%s adj_return=%s markers="%s"\n' \
      "$cycle" "$CYCLES" "$behind_adj" "$return_adj" "$PROMOTION_MARKER"
  else
    FAILURES=$((FAILURES + 1))
  fi
done

printf '== summary: cycles=%d failures=%d work_dir=%s ==\n' "$CYCLES" "$FAILURES" "$WORK_DIR"
if (( FAILURES > 0 )); then
  qa_marker FAIL "fgs-stress failures=$FAILURES cycles=$CYCLES"
  exit 1
fi
qa_pass "fgs-stress clean cycles=$CYCLES"
