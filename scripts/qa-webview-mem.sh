#!/usr/bin/env bash
# Host + WebView-renderer memory sampler for the renderer-memory protocol.
#
# The app process and the WebView renderer are separate processes. `dumpsys
# meminfo <package>` only reports the host, so this script samples both
# /proc/<pid>/status files and derives PMF = RssAnon + VmSwap for each.
#
# Run one pre-change baseline before applying the P0 fixes, then two post-fix
# runs from a cold start. See docs/runbooks/renderer-memory-protocol.md.
set -euo pipefail

ADB="${ADB:-adb}"
PACKAGE="${PACKAGE:-com.potaeto.app}"

PHASE="manual"
DURATION=60
INTERVAL=5
OUT=""
LOGCAT=""
ENFORCE=0

CSV_HEADER="timestamp_iso,phase,host_pid,host_rss_kb,host_anon_kb,host_swap_kb,host_pmf_kb,rend_pid,rend_rss_kb,rend_anon_kb,rend_swap_kb,rend_pmf_kb,total_pmf_kb,mem_total_kb,mem_available_kb"
LOGCAT_FILTER='POTAETO_MEM|AwBrowserTerminator|Render process|lowmemorykiller|lmkd|tile memory limits'

usage() {
  cat <<EOF
Usage: scripts/qa-webview-mem.sh [options]

Samples host-process and WebView-renderer PMF (RssAnon + VmSwap) from one
authorized Android device and writes one CSV row per sample.

Options:
  --phase NAME       Phase label written into every row (default: manual)
  --duration SEC     Sampling window in seconds (default: 60)
  --interval SEC     Seconds between samples; use 0.25 for spike windows
                     (default: 5)
  --out FILE         Append CSV to FILE. The header is written only when FILE
                     is new. Without --out the CSV goes to stdout.
  --logcat FILE      Clear FILE and capture filtered logcat in the background
                     until this script exits.
  --enforce          Exit 2 when a sample peak breaches a fixed cap.
  --help             Print this help.

Environment:
  ADB                adb binary (default: adb)
  PACKAGE            app package id (default: com.potaeto.app)

Fixed caps (computed at run time; no MB value is hard-coded):
  CAP_RENDERER = min(300 MB, 0.05 * MemTotal)
  CAP_TOTAL    = min(650 MB, 0.11 * MemTotal)   # host PMF + renderer PMF

CSV columns:
  $CSV_HEADER

Rules:
  - Run one pre-change baseline before applying the P0 fixes. That baseline is
    the first renderer measurement, not a claim of reduction.
  - A missing host or renderer PID is a hard error, never a zero row.
  - Peaks and caps are always printed to stderr. With --enforce a breach exits 2.
  - Do not relax the caps to make a run pass.
EOF
}

die() {
  echo "ERROR: $*" >&2
  exit 1
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --phase)
      [[ $# -ge 2 ]] || die "--phase needs a value"
      PHASE="$2"
      shift 2
      ;;
    --duration)
      [[ $# -ge 2 ]] || die "--duration needs a value"
      DURATION="$2"
      shift 2
      ;;
    --interval)
      [[ $# -ge 2 ]] || die "--interval needs a value"
      INTERVAL="$2"
      shift 2
      ;;
    --out)
      [[ $# -ge 2 ]] || die "--out needs a value"
      OUT="$2"
      shift 2
      ;;
    --logcat)
      [[ $# -ge 2 ]] || die "--logcat needs a value"
      LOGCAT="$2"
      shift 2
      ;;
    --enforce)
      ENFORCE=1
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown option: $1" >&2
      usage >&2
      exit 64
      ;;
  esac
done

[[ "$DURATION" =~ ^[0-9]+$ ]] || die "--duration must be a whole number of seconds"
[[ "$INTERVAL" =~ ^[0-9]+([.][0-9]+)?$ ]] || die "--interval must be a number of seconds"
[[ "$DURATION" -gt 0 ]] || die "--duration must be greater than zero"
awk -v i="$INTERVAL" 'BEGIN { exit (i > 0 ? 0 : 1) }' || die "--interval must be greater than zero"

if ! "$ADB" get-state >/dev/null 2>&1; then
  die "no adb device (ADB=$ADB). Connect the authorized device and retry."
fi

adb_shell() {
  "$ADB" shell "$@" 2>/dev/null || true
}

host_pid() {
  local pid
  pid=$(adb_shell pidof "$PACKAGE" | awk '{ print $1; exit }')
  if [[ -z "$pid" ]]; then
    pid=$(adb_shell dumpsys activity processes "$PACKAGE" \
      | grep -oE 'pid=[0-9]+' | head -n1 | cut -d= -f2)
  fi
  printf '%s' "$pid"
}

app_uid() { # host pid -> uid of the app process
  adb_shell cat "/proc/$1/status" | awk '/^Uid:/{ print $2; exit }'
}

uid_proc_tag() { # uid -> "u<user>a<appid>" prefix used inside isolated names
  awk -v uid="$1" 'BEGIN {
    # Third-party app uids are 10000..19999; the dumpsys name encodes the app
    # id as uid-10000 (e.g. 10369 -> u0a369). Anything else is not an app uid.
    if (uid < 10000 || uid >= 20000) { exit }
    printf "u0a%d", uid - 10000
  }'
}

parse_isolated() { # tag <- dumpsys activity processes text on stdin
  awk -v tag="$1" '
    /ProcessRecord\{/ && /sandboxed_process/ && index($0, "/" tag "i") {
      if (match($0, /ProcessRecord\{[0-9a-f]+ [0-9]+:/)) {
        s = substr($0, RSTART, RLENGTH)
        sub(/^ProcessRecord\{[0-9a-f]+ /, "", s)
        sub(/:$/, "", s)
        print s
        exit
      }
    }'
}

renderer_pid() { # host pid -> pid of *this* app's WebView renderer
  local host="$1" uid tag pid
  # The renderer is an isolated process. Its name embeds the owning app uid
  # (e.g. .../u0a369i690), which is how it is told apart from another app's
  # WebView renderer (e.g. Chrome's .../u0a200i-9000). Bind on that tag instead
  # of trusting a package-filtered line or the global `ps` table, either of
  # which can silently resolve the wrong process.
  uid=$(app_uid "$host")
  tag=$(uid_proc_tag "$uid")
  if [[ -z "$tag" ]]; then
    return 0
  fi
  pid=$(adb_shell dumpsys activity processes "$PACKAGE" | parse_isolated "$tag")
  if [[ -z "$pid" ]]; then
    pid=$(adb_shell dumpsys activity processes | parse_isolated "$tag")
  fi
  printf '%s' "$pid"
}

read_status() { # pid -> "rss_kb anon_kb swap_kb"
  local raw
  raw=$(adb_shell cat "/proc/$1/status")
  if [[ -z "$raw" ]]; then
    return 1
  fi
  printf '%s\n' "$raw" | awk '
    /^VmRSS:/{ rss=$2 }
    /^RssAnon:/{ anon=$2 }
    /^VmSwap:/{ swap=$2 }
    END{ printf "%d %d %d\n", rss+0, anon+0, swap+0 }
  '
}

read_meminfo() { # field -> kB value
  adb_shell cat /proc/meminfo | awk -v field="$1:" '$1 == field { print $2; exit }'
}

cap_kb() { # cap_mb pct memtotal_kb
  awk -v cap_mb="$1" -v pct="$2" -v total="$3" 'BEGIN {
    by_pct = total / 1024 * pct;
    cap = (cap_mb < by_pct ? cap_mb : by_pct) * 1024;
    printf "%d", cap;
  }'
}

MEM_TOTAL_KB=$(read_meminfo MemTotal)
[[ -n "$MEM_TOTAL_KB" ]] || die "could not read MemTotal from the device"
CAP_RENDERER_KB=$(cap_kb 300 0.05 "$MEM_TOTAL_KB")
CAP_TOTAL_KB=$(cap_kb 650 0.11 "$MEM_TOTAL_KB")

HOST_PID=$(host_pid)
[[ -n "$HOST_PID" ]] || die "no host process for $PACKAGE. Start the app and retry."

REND_PID=""
for _ in 1 2 3 4 5 6 7 8 9 10; do
  REND_PID=$(renderer_pid "$HOST_PID")
  [[ -n "$REND_PID" ]] && break
  sleep 0.5
done
[[ -n "$REND_PID" ]] \
  || die "no isolated WebView renderer owned by $PACKAGE (uid-tagged process not found; open the app's WebView and retry)"

LOGCAT_PID=""
cleanup() {
  if [[ -n "$LOGCAT_PID" ]]; then
    kill "$LOGCAT_PID" 2>/dev/null || true
    wait "$LOGCAT_PID" 2>/dev/null || true
    LOGCAT_PID=""
  fi
}
trap cleanup EXIT INT TERM

if [[ -n "$LOGCAT" ]]; then
  : >"$LOGCAT"
  (
    "$ADB" logcat -v time 2>/dev/null \
      | grep -E "$LOGCAT_FILTER" >>"$LOGCAT" || true
  ) &
  LOGCAT_PID=$!
fi

if [[ -n "$OUT" ]]; then
  if [[ ! -s "$OUT" ]]; then
    printf '%s\n' "$CSV_HEADER" >>"$OUT"
  fi
else
  printf '%s\n' "$CSV_HEADER"
fi

emit_row() {
  local row="$1"
  if [[ -n "$OUT" ]]; then
    printf '%s\n' "$row" >>"$OUT"
  else
    printf '%s\n' "$row"
  fi
}

now_iso() {
  date -u +%Y-%m-%dT%H:%M:%SZ
}

HOST_PEAK=0
REND_PEAK=0
TOTAL_PEAK=0
SAMPLES=0
END_AT=$(( $(date +%s) + DURATION ))

while :; do
  if ! HOST_STATS=$(read_status "$HOST_PID"); then
    die "host process $HOST_PID disappeared during sampling"
  fi
  read -r HOST_RSS HOST_ANON HOST_SWAP <<<"$HOST_STATS"
  HOST_PMF=$(( HOST_ANON + HOST_SWAP ))

  if ! REND_STATS=$(read_status "$REND_PID"); then
    die "WebView renderer $REND_PID disappeared during sampling (renderer kill?)"
  fi
  read -r REND_RSS REND_ANON REND_SWAP <<<"$REND_STATS"
  REND_PMF=$(( REND_ANON + REND_SWAP ))

  total_pmf_kb=$(( HOST_PMF + REND_PMF ))
  mem_available_kb=$(read_meminfo MemAvailable)
  mem_available_kb=${mem_available_kb:-0}

  emit_row "$(now_iso),$PHASE,$HOST_PID,$HOST_RSS,$HOST_ANON,$HOST_SWAP,$HOST_PMF,$REND_PID,$REND_RSS,$REND_ANON,$REND_SWAP,$REND_PMF,$total_pmf_kb,$MEM_TOTAL_KB,$mem_available_kb"

  if (( HOST_PMF > HOST_PEAK )); then HOST_PEAK=$HOST_PMF; fi
  if (( REND_PMF > REND_PEAK )); then REND_PEAK=$REND_PMF; fi
  if (( total_pmf_kb > TOTAL_PEAK )); then TOTAL_PEAK=$total_pmf_kb; fi
  SAMPLES=$(( SAMPLES + 1 ))

  NOW_AT=$(date +%s)
  if (( NOW_AT >= END_AT )); then
    break
  fi
  sleep "$INTERVAL"
done

{
  echo "phase=$PHASE samples=$SAMPLES"
  echo "MemTotal=${MEM_TOTAL_KB}kB MemAvailable=${mem_available_kb}kB"
  echo "CAP_RENDERER=${CAP_RENDERER_KB}kB CAP_TOTAL=${CAP_TOTAL_KB}kB"
  echo "host_peak_pmf=${HOST_PEAK}kB"
  echo "renderer_peak_pmf=${REND_PEAK}kB"
  echo "total_peak_pmf=${TOTAL_PEAK}kB"
} >&2

BREACH=0
if (( REND_PEAK > CAP_RENDERER_KB )); then
  echo "CAP BREACH: renderer peak ${REND_PEAK}kB > CAP_RENDERER ${CAP_RENDERER_KB}kB" >&2
  BREACH=1
fi
if (( TOTAL_PEAK > CAP_TOTAL_KB )); then
  echo "CAP BREACH: total peak ${TOTAL_PEAK}kB > CAP_TOTAL ${CAP_TOTAL_KB}kB" >&2
  BREACH=1
fi

if (( BREACH == 1 && ENFORCE == 1 )); then
  exit 2
fi
