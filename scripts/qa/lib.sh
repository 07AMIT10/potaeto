#!/usr/bin/env bash
# Shared helpers for the phone/host QA scripts under scripts/qa/.
#
# Source this file; it only defines functions and defaults. It never touches a
# device or the host until a caller invokes a qa_* function.
#
# Non-negotiable rules:
#   - Never print or commit a device serial. Messages say "one device" or
#     "multiple devices"; the selected serial stays in QA_SERIAL / ANDROID_SERIAL.
#   - Never hard-code a host address. The default is loopback; override with
#     POTAETO_HOST_URL (for example https://potaeto.example.com).
#   - Never require an API key, cookie, or token. Health is the public
#     /v1/health endpoint; authenticated data is reported as "not checked".
set -u

# shellcheck disable=SC2034  # defaults are intentionally exported for callers

QA_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
QA_REPO_ROOT="$(cd "$QA_LIB_DIR/../.." && pwd)"

ADB="${ADB:-adb}"
POTAETO_PACKAGE="${POTAETO_PACKAGE:-com.potaeto.app}"
POTAETO_HOST_URL="${POTAETO_HOST_URL:-http://127.0.0.1:8010}"
POTAETO_CURL="${POTAETO_CURL:-curl}"

# Empty means "auto-detect exactly one attached device". Set it when more than
# one device is attached (or to pin a device for a run).
QA_SERIAL="${POTAETO_PHONE_SERIAL:-}"

QA_LOGCAT_PID=""
QA_FAIL_CODE="${QA_FAIL_CODE:-1}"

qa_now() {
  date -u +%Y-%m-%dT%H:%M:%SZ
}

qa_info() {
  printf 'INFO: %s\n' "$*" >&2
}

qa_warn() {
  printf 'WARN: %s\n' "$*" >&2
  qa_marker WARN "$*"
}

# Greppable marker for QA transcripts. Keep one line per event.
qa_marker() {
  local level="$1"
  shift
  printf 'QA_MARKER level=%s ts=%s msg=%s\n' "$level" "$(qa_now)" "$*" >&2
}

qa_pass() {
  printf 'PASS: %s\n' "$*"
  qa_marker PASS "$*"
}

qa_fail() {
  printf 'FAIL: %s\n' "$*" >&2
  qa_marker FAIL "$*"
  exit "${QA_FAIL_CODE:-1}"
}

# Run adb against the selected device. Before QA_SERIAL is resolved this runs
# plain `adb`, so qa_resolve_serial can enumerate devices.
qa_adb() {
  if [[ -n "${QA_SERIAL:-}" ]]; then
    "$ADB" -s "$QA_SERIAL" "$@"
  else
    "$ADB" "$@"
  fi
}

# Print attached device serials in the `device` state. Unauthorized, offline,
# and no-permission entries are ignored on purpose.
qa_device_list() {
  "$ADB" devices 2>/dev/null | awk 'NR > 1 && NF >= 2 && $2 == "device" { print $1 }'
}

# Resolve QA_SERIAL. Exactly one attached device is required unless
# POTAETO_PHONE_SERIAL is set. Never prints the serial itself.
qa_resolve_serial() {
  if [[ -n "${POTAETO_PHONE_SERIAL:-}" ]]; then
    QA_SERIAL="$POTAETO_PHONE_SERIAL"
    local state
    state="$("$ADB" -s "$QA_SERIAL" get-state 2>/dev/null || true)"
    if [[ "$state" != "device" ]]; then
      printf 'ERROR: POTAETO_PHONE_SERIAL is set but that device is not in the "device" state\n' >&2
      return 1
    fi
    export ANDROID_SERIAL="$QA_SERIAL"
    return 0
  fi

  local -a devices=()
  mapfile -t devices < <(qa_device_list)
  if (( ${#devices[@]} == 0 )); then
    printf 'ERROR: no authorized adb device found (ADB=%s). Connect one device and retry.\n' "$ADB" >&2
    return 1
  fi
  if (( ${#devices[@]} > 1 )); then
    printf 'ERROR: %d adb devices are attached; set POTAETO_PHONE_SERIAL to choose one.\n' "${#devices[@]}" >&2
    return 1
  fi

  QA_SERIAL="${devices[0]}"
  export ANDROID_SERIAL="$QA_SERIAL"
  return 0
}

# Resolve the device and verify it still answers. Call this once per script.
qa_require_device() {
  qa_resolve_serial || return 1
  local state
  state="$(qa_adb get-state 2>/dev/null || true)"
  if [[ "$state" != "device" ]]; then
    printf 'ERROR: adb device is not ready (state=%s)\n' "${state:-unknown}" >&2
    return 1
  fi
  return 0
}

# Fail unless the screen is awake and the keyguard is not showing. One retry
# absorbs a slow dumpsys after a wake keyevent.
qa_assert_unlocked() {
  local power policy window
  power="$(qa_adb shell dumpsys power 2>/dev/null || true)"
  if printf '%s' "$power" | grep -qE 'mWakefulness=(Asleep|Dozing)'; then
    printf 'ERROR: screen is not awake; unlock the device and retry\n' >&2
    return 1
  fi
  policy="$(qa_adb shell dumpsys window policy 2>/dev/null || true)"
  window="$(qa_adb shell dumpsys window 2>/dev/null || true)"
  if printf '%s\n%s' "$policy" "$window" \
    | grep -qE 'mIsShowing=true|mKeyguardShowing=true|mDreamingLockscreen=true|mShowingLockscreen=true'; then
    printf 'ERROR: device is locked; unlock the device and retry\n' >&2
    return 1
  fi
  return 0
}

# Report the installed package version/timestamps. Optional
# POTAETO_EXPECT_VERSION makes a mismatch a failure. Prints no serial.
qa_package_updated() {
  local dump version code updated first
  dump="$(qa_adb shell dumpsys package "$POTAETO_PACKAGE" 2>/dev/null || true)"
  if [[ -z "$dump" ]]; then
    printf 'ERROR: package %s is not installed or dumpsys returned nothing\n' "$POTAETO_PACKAGE" >&2
    return 1
  fi
  version="$(printf '%s\n' "$dump" | awk -F= '/versionName=/{ print $2; exit }')"
  code="$(printf '%s\n' "$dump" | awk -F= '/versionCode=/{ print $2; exit }' | awk '{ print $1 }')"
  updated="$(printf '%s\n' "$dump" | awk -F= '/lastUpdateTime=/{ print $2; exit }')"
  first="$(printf '%s\n' "$dump" | awk -F= '/firstInstallTime=/{ print $2; exit }')"

  if [[ -z "$version" ]]; then
    printf 'ERROR: could not read versionName for %s\n' "$POTAETO_PACKAGE" >&2
    return 1
  fi

  printf 'package=%s version=%s version_code=%s last_update=%s first_install=%s\n' \
    "$POTAETO_PACKAGE" "$version" "${code:-unknown}" "${updated:-unknown}" "${first:-unknown}"

  if [[ -n "${POTAETO_EXPECT_VERSION:-}" && "$version" != "$POTAETO_EXPECT_VERSION" ]]; then
    printf 'ERROR: expected %s but the device has %s\n' "$POTAETO_EXPECT_VERSION" "$version" >&2
    return 1
  fi
  return 0
}

# Query the public health endpoint and print a one-line summary. Returns
# nonzero when the host is unreachable or reports a degraded database.
qa_health() {
  local url="${POTAETO_HOST_URL%/}/v1/health" body summary
  body="$("$POTAETO_CURL" -fsS --max-time "${POTAETO_HEALTH_TIMEOUT:-5}" "$url" 2>/dev/null || true)"
  if [[ -z "$body" ]]; then
    printf 'ERROR: host health request failed (%s)\n' "$url" >&2
    return 1
  fi
  summary="$(printf '%s' "$body" | python3 -c '
import json
import sys

try:
    data = json.load(sys.stdin)
except Exception:
    print("unparseable_health_json")
    raise SystemExit(1)

status = str(data.get("status", "unknown"))
db = str(data.get("db", "unknown"))
version = str(data.get("version", "unknown"))
uptime = data.get("uptime_sec", "unknown")
print(f"health={status} db={db} version={version} uptime_sec={uptime}")
if status != "ok" or db != "ok":
    raise SystemExit(2)
' 2>/dev/null)" || {
    printf 'ERROR: host health is not ok (%s)\n' "${summary:-unparseable response}" >&2
    return 1
  }
  printf '%s\n' "$summary"
  return 0
}

# Print the first host pid for the package. Empty output and return 1 when the
# app is not running.
qa_pid() {
  local pid
  pid="$(qa_adb shell pidof "$POTAETO_PACKAGE" 2>/dev/null | awk '{ print $1; exit }')"
  if [[ -z "$pid" ]]; then
    return 1
  fi
  printf '%s\n' "$pid"
}

# oom_score_adj for a pid. A cached host is ~900; a promoted foreground
# service is expected to sit near 51 on the reference device.
qa_oom_adj() {
  local pid="$1" adj
  adj="$(qa_adb shell cat "/proc/$pid/oom_score_adj" 2>/dev/null | tr -d '[:space:]')"
  if [[ ! "$adj" =~ ^-?[0-9]+$ ]]; then
    return 1
  fi
  printf '%s\n' "$adj"
}

# Parse `dumpsys activity services <package>` for KeepAliveService. Prints:
#   running=yes|no foreground=yes|no
# Returns 1 when no service record is present.
qa_fgs_state() {
  local dump
  dump="$(qa_adb shell dumpsys activity services "$POTAETO_PACKAGE" 2>/dev/null || true)"
  local parsed
  parsed="$(printf '%s\n' "$dump" | awk '
    /ServiceRecord\{/ {
      in_keepalive = ($0 ~ /KeepAliveService/)
      if (in_keepalive) seen = 1
    }
    in_keepalive && /isForeground=true/ { foreground = 1 }
    END {
      printf "running=%s foreground=%s\n", (seen ? "yes" : "no"), (foreground ? "yes" : "no")
    }
  ')"
  printf '%s\n' "$parsed"
  [[ "$parsed" == *"running=yes"* ]]
}

# Count keep-alive markers in a logcat capture. Prints key=value pairs on one
# line; never fails because a marker is absent.
qa_fgs_markers() {
  local file="$1"
  if [[ ! -f "$file" ]]; then
    printf 'requested=0 foreground=0 blocked=0 denied=0 start_failed=0 timeout=0\n'
    return 0
  fi
  awk '
    /POTAETO_KEEPALIVE start requested/ { requested++ }
    /POTAETO_KEEPALIVE start blocked/   { blocked++ }
    /POTAETO_KEEPALIVE start denied/    { denied++ }
    /POTAETO_KEEPALIVE startForeground failed/ { start_failed++ }
    /POTAETO_KEEPALIVE foreground/      { foreground++ }
    /POTAETO_KEEPALIVE short-service timeout/ { timeout++ }
    END {
      printf "requested=%d foreground=%d blocked=%d denied=%d start_failed=%d timeout=%d\n",
        requested + 0, foreground + 0, blocked + 0, denied + 0, start_failed + 0, timeout + 0
    }
  ' "$file"
}

# Start a logcat capture in the background. Call qa_logcat_stop (or install it
# in an EXIT trap) before exiting.
qa_logcat_start() {
  local out="$1"
  mkdir -p "$(dirname "$out")"
  : >"$out"
  (
    qa_adb logcat -v threadtime -T 1 >>"$out" 2>/dev/null
  ) &
  QA_LOGCAT_PID=$!
}

qa_logcat_stop() {
  if [[ -n "${QA_LOGCAT_PID:-}" ]]; then
    kill "$QA_LOGCAT_PID" 2>/dev/null || true
    wait "$QA_LOGCAT_PID" 2>/dev/null || true
    QA_LOGCAT_PID=""
  fi
}

# Capture a screenshot. The caller owns the file; screenshots can contain PII,
# so keep them outside the repository.
qa_shot() {
  local out="$1"
  mkdir -p "$(dirname "$out")"
  if ! qa_adb exec-out screencap -p >"$out" 2>/dev/null || [[ ! -s "$out" ]]; then
    rm -f "$out"
    printf 'ERROR: screenshot capture failed\n' >&2
    return 1
  fi
  printf '%s\n' "$out"
}

# Bring the app to the foreground. Prefers monkey (category launch) and falls
# back to the launcher activity resolved by the package manager.
qa_foreground_app() {
  qa_adb shell monkey -p "$POTAETO_PACKAGE" \
    -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1 || true
  if ! qa_pid >/dev/null 2>&1; then
    local component
    component="$(qa_adb shell cmd package resolve-activity --brief "$POTAETO_PACKAGE" 2>/dev/null \
      | awk 'NF { line = $0 } END { print line }')"
    if [[ "$component" == */* ]]; then
      qa_adb shell am start -n "$component" >/dev/null 2>&1 || true
    fi
  fi
  local i
  for i in $(seq 1 20); do
    if qa_pid >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.5
  done
  return 1
}

# Classify a logcat capture for the runtime checker.
#
# Usage: qa_runtime_classify <logfile> [host_pid]
# Prints one key=value summary line. Exit codes:
#   0  clean
#   2  controlled renderer recovery only (POTAETO_RENDERER_GONE, host stable)
#   3  uncontrolled app death (host LMKD kill, am_proc_died, FGS timeout)
#   4  app/JS fatal exception
#   5  renderer death without a recovery marker
#   6  renderer tile-memory limit exceeded
qa_runtime_classify() {
  local file="$1" host_pid="${2:-}" counts
  if [[ ! -f "$file" ]]; then
    printf 'ERROR: no logcat file at %s\n' "$file" >&2
    return 1
  fi

  counts="$(awk -v pkg="$POTAETO_PACKAGE" -v pid="$host_pid" '
    BEGIN { IGNORECASE = 1 }
    /POTAETO_RENDERER_GONE/ { gone++ }
    /ForegroundServiceDidNotStartInTimeException/ { fgs_timeout++ }
    /FATAL EXCEPTION/ { fatal++ }
    /E\/AndroidRuntime/ { runtime_error++ }
    /Uncaught (Error|\(in promise\))/ { js_fatal++ }
    /AwBrowserTerminator/ { browser_terminator++ }
    /[Rr]ender [Pp]rocess.*([Gg]one|[Dd]ied|[Kk]ill)/ { render_death++ }
    /tile memory limits/ { tile_limits++ }
    /am_proc_died/ {
      if (index($0, pkg) > 0) { proc_died++ }
    }
    /lowmemorykiller|lmkd/ {
      if (pid != "" && index($0, " " pid " ") > 0) { lmk_host++ }
      else if (index($0, pkg) > 0) { lmk_host++ }
      else { lmk_other++ }
    }
    END {
      printf "renderer_gone=%d browser_terminator=%d render_death=%d tile_limits=%d app_fatal=%d runtime_error=%d js_fatal=%d fgs_timeout=%d proc_died=%d lmk_host=%d lmk_other=%d\n",
        gone + 0, browser_terminator + 0, render_death + 0, tile_limits + 0, fatal + 0,
        runtime_error + 0, js_fatal + 0, fgs_timeout + 0, proc_died + 0, lmk_host + 0,
        lmk_other + 0
    }
  ' "$file")" || {
    printf 'ERROR: could not parse %s\n' "$file" >&2
    return 1
  }

  local classification rc
  local fgs proc lmk fatal runtime js gone rdeath tiles
  fgs="${counts#*fgs_timeout=}"; fgs="${fgs%% *}"
  proc="${counts#*proc_died=}"; proc="${proc%% *}"
  lmk="${counts#*lmk_host=}"; lmk="${lmk%% *}"
  fatal="${counts#*app_fatal=}"; fatal="${fatal%% *}"
  runtime="${counts#*runtime_error=}"; runtime="${runtime%% *}"
  js="${counts#*js_fatal=}"; js="${js%% *}"
  gone="${counts#*renderer_gone=}"; gone="${gone%% *}"
  rdeath="${counts#*render_death=}"; rdeath="${rdeath%% *}"
  tiles="${counts#*tile_limits=}"; tiles="${tiles%% *}"

  if (( fgs > 0 || proc > 0 || lmk > 0 || fatal > 0 || runtime > 0 || js > 0 )); then
    classification="uncontrolled_app_death"
    rc=3
    if (( fatal > 0 || runtime > 0 || js > 0 )) && (( fgs == 0 && proc == 0 && lmk == 0 )); then
      classification="app_or_js_fatal"
      rc=4
    fi
  elif (( gone > 0 )); then
    classification="controlled_renderer_recovery"
    rc=2
  elif (( rdeath > 0 )); then
    classification="renderer_death_without_recovery"
    rc=5
  elif (( tiles > 0 )); then
    classification="tile_memory_exceeded"
    rc=6
  else
    classification="clean"
    rc=0
  fi

  printf 'classification=%s %s\n' "$classification" "$counts"
  return "$rc"
}

# Quote arguments for a copy-pasteable "exact command" line.
qa_print_cmd() {
  printf '+'
  local arg
  for arg in "$@"; do
    if [[ "$arg" =~ ^[A-Za-z0-9_./:=@+-]+$ ]]; then
      printf ' %s' "$arg"
    else
      printf ' %q' "$arg"
    fi
  done
  printf '\n'
}

# Parse a positive integer option value. Prints an error and returns 2 when
# invalid, so callers can map it to their own usage exit code.
qa_require_positive_int() {
  local name="$1" value="$2"
  if [[ ! "$value" =~ ^[0-9]+$ ]] || (( 10#$value < 1 )); then
    printf 'ERROR: %s must be a whole number greater than zero\n' "$name" >&2
    return 2
  fi
  return 0
}
