#!/usr/bin/env bash
# Movement capture spike: 60-minute battery/survival measurement protocol.
#
# Usage:
#   bash scripts/movement-spike.sh idle|walk|reboot
#   DURATION_MIN=5 bash scripts/movement-spike.sh idle      # smoke only
#
# Environment:
#   ANDROID_SERIAL  select one attached device (otherwise the only one)
#   PKG             application id (default: com.potaeto.app)
#   ADB             adb binary (default: adb from PATH)
#   DURATION_MIN    minutes per scenario (default: 60)
#   OUT_DIR         result directory (default: $TMPDIR/potaeto-movement-spike)
#
# This script never hard-codes a device id, host, or account. It only reads
#  battery counters, logcat markers, and dumpsys state from the attached phone.
# Raw results are written outside the repository and must not be committed.
set -euo pipefail

PKG="${PKG:-com.potaeto.app}"
ADB="${ADB:-adb}"
DURATION_MIN="${DURATION_MIN:-60}"
OUT_ROOT="${OUT_DIR:-${TMPDIR:-/tmp}/potaeto-movement-spike}"
SCENARIO="${1:-}"

usage() {
  cat <<'EOF'
Usage: bash scripts/movement-spike.sh idle|walk|reboot

  idle    Arm the watcher, screen off, phone stationary for DURATION_MIN.
  walk    Arm the watcher, then walk continuously for DURATION_MIN.
  reboot  Arm, start walking, reboot at about one third of DURATION_MIN,
          then keep walking until the duration ends.

DURATION_MIN defaults to 60. Run each scenario three times (median) and copy the
numbers into modules/movement/docs/capture.md only with the matching logcat evidence.
EOF
}

case "$SCENARIO" in
  idle|walk|reboot) ;;
  -h|--help|help|"")
    usage
    exit 0
    ;;
  *)
    usage
    exit 2
    ;;
esac

adb_cmd() {
  if [[ -n "${ANDROID_SERIAL:-}" ]]; then
    "$ADB" -s "$ANDROID_SERIAL" "$@"
  else
    "$ADB" "$@"
  fi
}

die() {
  echo "spike: $*" >&2
  exit 1
}

require_device() {
  command -v "$ADB" >/dev/null 2>&1 || die "adb not found (set ADB=/path/to/adb)"
  local count
  count="$(adb_cmd devices | awk 'NR > 1 && $2 == "device" { n++ } END { print n + 0 }')"
  if [[ "$count" -eq 0 ]]; then
    die "no attached device; connect one over USB and enable USB debugging"
  fi
  if [[ "$count" -gt 1 && -z "${ANDROID_SERIAL:-}" ]]; then
    die "more than one device attached; set ANDROID_SERIAL"
  fi
}

RUN_DIR=""
LOG_FILE=""

now_ms() {
  "$ADB" shell date +%s%3N 2>/dev/null | tr -d '\r' || date +%s000
}

battery_level() {
  adb_cmd shell dumpsys battery | awk -F: '/ level:/ { gsub(/ /, "", $2); print $2; exit }'
}

battery_temp() {
  adb_cmd shell dumpsys battery | awk -F: '/ temperature:/ { gsub(/ /, "", $2); print $2; exit }'
}

# Charge counter in microamp-hours when the vendor exposes it.
charge_counter_uah() {
  local value
  value="$(adb_cmd shell cat /sys/class/power_supply/battery/charge_counter 2>/dev/null | tr -d '\r' || true)"
  if [[ ! "$value" =~ ^[0-9]+$ ]]; then
    value="$(adb_cmd shell dumpsys battery | awk -F: '/Charge counter/ { gsub(/ /, "", $2); print $2; exit }' | tr -d ' \r')"
  fi
  if [[ "$value" =~ ^[0-9]+$ ]]; then
    echo "$value"
  else
    echo ""
  fi
}

service_alive() {
  adb_cmd shell dumpsys activity services "$PKG" 2>/dev/null | grep -q "WalkRecorderService"
}

freecess_count() {
  adb_cmd logcat -d -b all -v brief 2>/dev/null |
    grep -E "Freecess.*${PKG}|FZ : ${PKG}" |
    wc -l | tr -d ' '
}

fix_flush_count() {
  adb_cmd logcat -d -b all -v brief 2>/dev/null |
    grep -c "POTAETO_MOVEMENT flushed points=" |
    tr -d ' ' || true
}

emit() {
  printf '%s\n' "$*" | tee -a "$LOG_FILE"
}

section() {
  emit ""
  emit "== $* =="
}

start_markers() {
  adb_cmd shell dumpsys battery unplug >/dev/null 2>&1 || true
  adb_cmd shell dumpsys batterystats --reset >/dev/null 2>&1 || true
  START_LEVEL="$(battery_level)"
  START_CHARGE="$(charge_counter_uah)"
  START_TEMP="$(battery_temp)"
  START_MS="$(now_ms)"
  START_FREECESS="$(freecess_count)"
  START_FLUSHES="$(fix_flush_count)"
  START_ALIVE=0
  service_alive && START_ALIVE=1 || true
  section "start markers"
  emit "time_ms=$START_MS level=$START_LEVEL charge_uah=${START_CHARGE:-unavailable} temp_dc=$START_TEMP"
  emit "freecess_lines=$START_FREECESS flush_markers=$START_FLUSHES service_alive=$START_ALIVE"
  emit "duration_min=$DURATION_MIN scenario=$SCENARIO pkg=$PKG"
}

end_markers() {
  local end_level end_charge end_temp end_ms
  end_level="$(battery_level)"
  end_charge="$(charge_counter_uah)"
  end_temp="$(battery_temp)"
  end_ms="$(now_ms)"

  section "end markers"
  emit "time_ms=$end_ms level=$end_level charge_uah=${end_charge:-unavailable} temp_dc=$end_temp"

  local minutes
  minutes="$(awk -v a="$START_MS" -v b="$end_ms" 'BEGIN { d=(b-a)/60000.0; if (d < 1) d=1; printf "%.1f", d }')"
  emit "elapsed_min=$minutes level_delta=$((START_LEVEL - end_level))"

  if [[ -n "$START_CHARGE" && -n "$end_charge" ]]; then
    awk -v a="$START_CHARGE" -v b="$end_charge" -v m="$minutes" \
      'BEGIN { mah=(a-b)/1000.0; printf "charge_used_mah=%.1f rate_mah_per_hour=%.1f\n", mah, mah*60.0/m }' |
      tee -a "$LOG_FILE"
  else
    emit "charge_used_mah=unavailable (no charge_counter; use level_delta/minutes)"
  fi

  awk -v a="$START_LEVEL" -v b="$end_level" -v m="$minutes" \
    'BEGIN { printf "percent_per_hour=%.2f\n", (a-b)*60.0/m }' |
    tee -a "$LOG_FILE"

  local freecess_now flushes_now
  freecess_now="$(freecess_count)"
  flushes_now="$(fix_flush_count)"
  emit "freecess_lines_delta=$((freecess_now - START_FREECESS)) total=$freecess_now"
  emit "flush_markers_delta=$((flushes_now - START_FLUSHES)) total=$flushes_now"
  if service_alive; then emit "service_alive_at_end=yes"; else emit "service_alive_at_end=no"; fi

  section "service state"
  adb_cmd shell dumpsys activity services "$PKG" 2>/dev/null |
    grep -E "ServiceRecord|foreground|isForeground|startRequested|lastActivity|createdFromFg" |
    head -30 | tee -a "$LOG_FILE" || true

  section "standby / doze"
  {
    adb_cmd shell am get-standby-bucket "$PKG" 2>/dev/null || true
    adb_cmd shell dumpsys deviceidle whitelist 2>/dev/null | grep -F "$PKG" || true
    adb_cmd shell dumpsys deviceidle 2>/dev/null | grep -E "mState=|mLightState=" | head -4 || true
  } | tee -a "$LOG_FILE"

  section "Freecess lines (last 30)"
  adb_cmd logcat -d -b all -v brief 2>/dev/null |
    grep -E "Freecess.*${PKG}|FZ : ${PKG}" |
    tail -30 | tee -a "$LOG_FILE" || true

  section "detection / recording markers"
  adb_cmd logcat -d -b all -v brief 2>/dev/null |
    grep -E "POTAETO_MOVEMENT (armed|candidate|confirmed|auto session|auto session ended|walk ended|foreground types|upload acked|complete status)" |
    tail -60 | tee -a "$LOG_FILE" || true

  section "result"
  emit "scenario=$SCENARIO log=$LOG_FILE"
  emit "Compare against modules/movement/docs/capture.md thresholds; never edit the measured table without this log."
}

wait_scenario() {
  local total_seconds=$((DURATION_MIN * 60))
  local interval=$((15 * 60))
  [[ "$interval" -gt "$total_seconds" ]] && interval="$total_seconds"
  local waited=0
  while [[ "$waited" -lt "$total_seconds" ]]; do
    local chunk=$((total_seconds - waited))
    [[ "$chunk" -gt "$interval" ]] && chunk="$interval"
    sleep "$chunk"
    waited=$((waited + chunk))
    local alive="no"
    service_alive && alive="yes" || true
    emit "check elapsed_min=$((waited / 60)) service_alive=$alive level=$(battery_level)"
  done
}

prompt_arm() {
  emit "On the phone: Movement → Recording setup → enable “Detect walks automatically”."
  emit "Then turn the screen off and leave the app in Recents."
  read -r -p "Press Enter once the “Watching for a walk” notification is visible... " _
  if ! service_alive; then
    emit "WARNING: WalkRecorderService not found in dumpsys; arming may have failed."
  fi
}

run_reboot() {
  local reboot_after=$(( (DURATION_MIN * 60) / 3 ))
  [[ "$reboot_after" -lt 60 ]] && reboot_after=60
  emit "Walking now. The phone will reboot in about $((reboot_after / 60)) minute(s)."
  sleep "$reboot_after"

  section "reboot"
  local pre_reboot_ms
  pre_reboot_ms="$(now_ms)"
  adb_cmd reboot
  emit "reboot_requested_at_ms=$pre_reboot_ms"

  adb_cmd wait-for-device
  local boot_start
  boot_start="$(date +%s)"
  while true; do
    local booted
    booted="$(adb_cmd shell getprop sys.boot_completed 2>/dev/null | tr -d '\r' || true)"
    [[ "$booted" == "1" ]] && break
    sleep 5
  done
  local boot_ms
  boot_ms="$(( $(date +%s) - boot_start ))"
  emit "boot_completed_after_s=$boot_ms"

  local resume_start resume_s="timeout"
  resume_start="$(date +%s)"
  while [[ $(( $(date +%s) - resume_start )) -lt 180 ]]; do
    if service_alive; then
      resume_s="$(( $(date +%s) - boot_start ))"
      break
    fi
    sleep 5
  done
  emit "watcher_visible_after_boot_s=$resume_s"

  section "post-reboot markers"
  adb_cmd logcat -d -b all -v brief 2>/dev/null |
    grep -E "POTAETO_MOVEMENT (re-arm|watchdog|sticky restart|resuming|finalizing|recording|auto session)|PotaetoMovementBoot" |
    tail -40 | tee -a "$LOG_FILE" || true

  local remaining=$(( DURATION_MIN * 60 - reboot_after ))
  [[ "$remaining" -gt 0 ]] && sleep "$remaining"
}

main() {
  require_device
  mkdir -p "$OUT_ROOT"
  RUN_DIR="$OUT_ROOT/$(date +%Y%m%d-%H%M%S)-$SCENARIO"
  mkdir -p "$RUN_DIR"
  LOG_FILE="$RUN_DIR/measurement.txt"
  : >"$LOG_FILE"

  emit "Potaeto movement spike — $SCENARIO"
  emit "device=$(adb_cmd shell getprop ro.product.model 2>/dev/null | tr -d '\r')"
  emit "android=$(adb_cmd shell getprop ro.build.version.release 2>/dev/null | tr -d '\r')"
  emit "sdk=$(adb_cmd shell getprop ro.build.version.sdk 2>/dev/null | tr -d '\r')"
  emit "pkg=$PKG duration_min=$DURATION_MIN out=$RUN_DIR"

  section "sensor sanity"
  adb_cmd shell dumpsys sensorservice 2>/dev/null |
    grep -iE "step counter|step detector|significant motion" | head -10 | tee -a "$LOG_FILE" || true

  prompt_arm
  start_markers

  case "$SCENARIO" in
    idle)
      emit "Put the phone down, screen off, charger unplugged."
      wait_scenario
      ;;
    walk)
      emit "Walk continuously until the script finishes. Screen off, app backgrounded."
      wait_scenario
      ;;
    reboot)
      run_reboot
      ;;
  esac

  end_markers
  emit ""
  emit "Done. Median of three runs goes into modules/movement/docs/capture.md."
}

main "$@"
