#!/usr/bin/env bash
# One-shot phone + host preflight for a QA run.
#
# Verifies only facts that can be read without a secret:
#   - exactly one authorized adb device (or POTAETO_PHONE_SERIAL)
#   - screen awake and unlocked
#   - package installed, with version and update timestamp
#   - public /v1/health responds and reports status=ok, db=ok
#   - app host pid resolves
#   - KeepAliveService is not left in the foreground
#
# Active model and DB schema are authenticated/host-only. They are reported as
# "not checked" rather than guessed; this script never asks for a cookie or key.
#
# Exit codes:
#   0  every check passed
#   1  at least one check failed
#   64 bad usage
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/qa/lib.sh
source "$SCRIPT_DIR/lib.sh"

usage() {
  cat <<'EOF'
Usage: scripts/qa/phone-check.sh [options]

Read-only preflight for a phone QA run. Does not launch, tap, or install.

Options:
  --allow-fgs   Do not fail when KeepAliveService is currently foreground
  --help, -h    Print this help

Environment:
  ADB                   adb binary (default: adb)
  POTAETO_PHONE_SERIAL  device serial; required when more than one is attached
  POTAETO_PACKAGE       app package id (default: com.potaeto.app)
  POTAETO_HOST_URL      host base URL (default: http://127.0.0.1:8010)
  POTAETO_EXPECT_VERSION  fail when the installed version differs
  POTAETO_CURL          curl binary (default: curl)

Exit codes:
  0   all checks passed
  1   one or more checks failed
  64  bad usage

What this does not check:
  - the active model (GET /v1/models is authenticated; no secret is used here)
  - the DB schema (host-only; run the host-side check separately)
EOF
}

ALLOW_FGS=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --allow-fgs) ALLOW_FGS=1; shift ;;
    --help|-h) usage; exit 0 ;;
    *) printf 'ERROR: unknown option: %s\n' "$1" >&2; usage >&2; exit 64 ;;
  esac
done

FAILURES=0
check_pass() { printf 'PASS  %s\n' "$*"; }
check_fail() { printf 'FAIL  %s\n' "$*" >&2; FAILURES=$((FAILURES + 1)); }

printf '== phone preflight (%s) ==\n' "$(qa_now)"
printf 'package=%s host=%s\n' "$POTAETO_PACKAGE" "$POTAETO_HOST_URL"

# Device resolution is fatal: nothing else can run without it.
if ! qa_require_device; then
  qa_fail "no usable adb device"
fi
check_pass "device ready (exactly one selected)"

if qa_assert_unlocked; then
  check_pass "screen awake and unlocked"
else
  check_fail "screen awake/unlocked"
fi

if package_line="$(qa_package_updated)"; then
  check_pass "package installed: $package_line"
else
  check_fail "package installed"
fi

if health_line="$(qa_health)"; then
  check_pass "host health: $health_line"
else
  check_fail "host health"
fi

printf 'SKIP  active model: authenticated endpoint; no secret used\n'
printf 'SKIP  db schema: host-only; not visible from the device\n'

if pid="$(qa_pid)"; then
  check_pass "app host pid resolves (pid=$pid)"
  adj="$(qa_oom_adj "$pid" || true)"
  if [[ -n "$adj" ]]; then
    if (( adj <= 0 )); then
      check_pass "host oom_score_adj=$adj (foreground)"
    else
      check_fail "host oom_score_adj=$adj (expected 0 while foreground)"
    fi
  else
    check_fail "host oom_score_adj readable"
  fi
else
  check_fail "app host pid (start $POTAETO_PACKAGE and retry)"
fi

fgs="$(qa_fgs_state || true)"
printf 'INFO  keep-alive service: %s\n' "${fgs:-running=unknown foreground=unknown}"
if [[ "$fgs" == *"foreground=yes"* && "$ALLOW_FGS" -eq 0 ]]; then
  check_fail "KeepAliveService is foreground before the run (use --allow-fgs to accept)"
else
  check_pass "KeepAliveService is not foreground"
fi

printf '== result: %d failure(s) ==\n' "$FAILURES"
if (( FAILURES > 0 )); then
  qa_marker FAIL "preflight failures=$FAILURES"
  exit 1
fi
qa_pass "preflight clean"
