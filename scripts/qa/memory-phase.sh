#!/usr/bin/env bash
# Thin wrapper around scripts/qa-webview-mem.sh.
#
# It resolves one device, maps POTAETO_PACKAGE to the sampler's PACKAGE, exports
# ANDROID_SERIAL (so adb picks the same device), prints the exact command, and
# runs the sampler unchanged. Sampling, CSV columns, caps, and exit codes all
# belong to the sampler; this script adds no UI automation and no cap changes.
#
# Exit codes (from scripts/qa-webview-mem.sh):
#   0  completed; caps met, or breached without --enforce
#   1  setup/sampling error (no device, PID, or renderer)
#   2  cap breach with --enforce
#   3  uncontrolled app death
#   64 bad wrapper usage (the sampler was not run)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/qa/lib.sh
source "$SCRIPT_DIR/lib.sh"

SAMPLER="$QA_REPO_ROOT/scripts/qa-webview-mem.sh"

PHASE="manual"
DURATION="60"
INTERVAL="5"
OUT=""
LOGCAT=""
ALLOW_RECOVERY=0
ENFORCE=0
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: scripts/qa/memory-phase.sh [options]

Runs scripts/qa-webview-mem.sh for one phase, with the device resolved once and
the exact command printed first.

Options:
  --phase NAME       Phase label (default: manual)
  --duration SEC     Sampling window (default: 60)
  --interval SEC     Seconds between samples (default: 5; use 0.25 for spikes)
  --out FILE         Append CSV to FILE (header written only when new)
  --logcat FILE      Capture filtered logcat to FILE
  --allow-recovery   Accept a controlled renderer recreation (post-fix runs)
  --enforce          Exit 2 when a cap is breached
  --dry-run          Print the command and exit without sampling
  --help, -h         Print this help

Environment:
  ADB                   adb binary (default: adb)
  POTAETO_PHONE_SERIAL  device serial when more than one is attached
  POTAETO_PACKAGE       app package id (default: com.potaeto.app)

Notes:
  - The serial is never printed. ANDROID_SERIAL is exported for the sampler.
  - Keep CSV/logcat files outside the repository.
  - A pre-change baseline must NOT use --allow-recovery.
  - UI phases (picker, 48 MP, chat) are still driven manually; this wrapper only
    samples while you drive them.
EOF
}

die_usage() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 64
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --phase)
      [[ $# -ge 2 ]] || die_usage "--phase needs a value"
      PHASE="$2"; shift 2 ;;
    --duration)
      [[ $# -ge 2 ]] || die_usage "--duration needs a value"
      DURATION="$2"; shift 2 ;;
    --interval)
      [[ $# -ge 2 ]] || die_usage "--interval needs a value"
      INTERVAL="$2"; shift 2 ;;
    --out)
      [[ $# -ge 2 ]] || die_usage "--out needs a value"
      OUT="$2"; shift 2 ;;
    --logcat)
      [[ $# -ge 2 ]] || die_usage "--logcat needs a value"
      LOGCAT="$2"; shift 2 ;;
    --allow-recovery) ALLOW_RECOVERY=1; shift ;;
    --enforce) ENFORCE=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --help|-h) usage; exit 0 ;;
    *) die_usage "unknown option: $1" ;;
  esac
done

[[ -n "$PHASE" ]] || die_usage "--phase must not be empty"
qa_require_positive_int "--duration" "$DURATION" || exit 64
if [[ ! "$INTERVAL" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
  die_usage "--interval must be a number of seconds"
fi
awk -v i="$INTERVAL" 'BEGIN { exit (i > 0 ? 0 : 1) }' || die_usage "--interval must be greater than zero"
[[ -x "$SAMPLER" || -f "$SAMPLER" ]] || die_usage "sampler not found at $SAMPLER"

qa_require_device || qa_fail "no usable adb device"
export ANDROID_SERIAL="$QA_SERIAL"
export ADB PACKAGE="$POTAETO_PACKAGE"

args=( "$SAMPLER" --phase "$PHASE" --duration "$DURATION" --interval "$INTERVAL" )
[[ -n "$OUT" ]] && args+=( --out "$OUT" )
[[ -n "$LOGCAT" ]] && args+=( --logcat "$LOGCAT" )
(( ALLOW_RECOVERY == 1 )) && args+=( --allow-recovery )
(( ENFORCE == 1 )) && args+=( --enforce )

printf '== memory phase: %s ==\n' "$PHASE"
printf '# one device selected; serial intentionally not printed\n'
qa_print_cmd env "ADB=$ADB" "PACKAGE=$POTAETO_PACKAGE" "${args[@]}"

if (( DRY_RUN == 1 )); then
  printf 'DRY RUN: sampler not executed\n'
  exit 0
fi

set +e
"${args[@]}"
rc=$?
set -e
printf '== sampler exit=%d phase=%s ==\n' "$rc" "$PHASE"
exit "$rc"
