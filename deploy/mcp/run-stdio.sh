#!/usr/bin/env bash
# Potaeto MCP stdio wrapper for SSH forced-command use.
# stdout is reserved for the MCP stdio protocol: never write diagnostics there.
#
# Forced-command hardening: role and paths are fixed from the wrapper's own
# install location and $HOME; environment overrides are ignored so a client
# cannot redirect the interpreter or data paths via SSH SendEnv.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
BASE="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
DATA="$HOME/potaeto/data"
ROLE="blue"

# Drop caller-supplied POTAETO_* settings before exporting the fixed values.
while IFS= read -r var; do
  unset "$var" || true
done < <(compgen -e | grep '^POTAETO_' || true)

export POTAETO_MCP_ROLE="$ROLE"
export POTAETO_DB_PATH="$DATA/potaeto.db"
export POTAETO_TELEMETRY_DB_PATH="$DATA/telemetry.db"
export POTAETO_HOST_DB_PATH="$DATA/host.db"
export POTAETO_PAPERS_DB_PATH="$DATA/papers/papers.db"
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUNBUFFERED=1

cd "$BASE/$ROLE"
exec "$BASE/venv/bin/python" -m app.modules.mcp.stdio
