#!/usr/bin/env bash
# Selftest for scripts/qa. No phone, host, or network access.
#
#   scripts/qa/selftest.sh
#
# Runs `bash -n` on every QA script and the fake-adb/fake-curl pytest suite.
# Set QA_SKIP_PYTEST=1 to run only the syntax checks.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

printf '== bash -n ==\n'
shopt -s nullglob
scripts=( "$SCRIPT_DIR"/*.sh "$REPO_ROOT/scripts/qa-webview-mem.sh" )
for script in "${scripts[@]}"; do
  bash -n "$script"
  printf 'ok  %s\n' "${script#"$REPO_ROOT"/}"
done

if [[ "${QA_SKIP_PYTEST:-0}" == "1" ]]; then
  printf '== pytest skipped (QA_SKIP_PYTEST=1) ==\n'
  exit 0
fi

if ! command -v pytest >/dev/null 2>&1 && [[ -z "${QA_PYTEST:-}" ]]; then
  printf 'ERROR: pytest is not on PATH; install the orchestrator dev extras or set QA_SKIP_PYTEST=1\n' >&2
  exit 1
fi

# Prefer an explicit override, then the orchestrator venv, then a pytest that
# can actually import the app dependencies (a stale global pytest can exist).
PYTEST=()
if [[ -n "${QA_PYTEST:-}" ]]; then
  PYTEST=( "$QA_PYTEST" )
elif [[ -x "$REPO_ROOT/apps/orchestrator/.venv/bin/pytest" ]]; then
  PYTEST=( "$REPO_ROOT/apps/orchestrator/.venv/bin/pytest" )
elif python3 -c 'import pytest, fastapi' >/dev/null 2>&1; then
  PYTEST=( python3 -m pytest )
elif command -v pytest >/dev/null 2>&1 && pytest --version >/dev/null 2>&1; then
  PYTEST=( pytest )
else
  printf 'ERROR: no working pytest with the orchestrator dependencies; set QA_PYTEST or QA_SKIP_PYTEST=1\n' >&2
  exit 1
fi

printf '== pytest (fake adb/curl) ==\n'
cd "$REPO_ROOT/apps/orchestrator"
"${PYTEST[@]}" -q tests/test_qa_scripts.py
