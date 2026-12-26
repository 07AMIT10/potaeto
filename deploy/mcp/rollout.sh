#!/usr/bin/env bash
# Atomic blue/red rollout and rollback for the Potaeto MCP loopback service.
set -euo pipefail

SYSTEMCTL="${SYSTEMCTL:-systemctl}"
CURL="${CURL:-curl}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-15}"
HEALTH_INTERVAL="${HEALTH_INTERVAL:-1}"

ROLE=""
RELEASE=""
BASE="${HOME}/potaeto-mcp"
ROLLBACK=0
SKIP_HEALTH=0
PORT=""

log() { printf 'rollout.sh: %s\n' "$*" >&2; }
die() { log "error: $*"; exit 1; }

usage() {
  cat >&2 <<'EOF'
Usage:
  rollout.sh <blue|red> <release-dir> [--base <dir>] [--skip-health]
  rollout.sh <blue|red> --rollback [--base <dir>] [--skip-health]

The release directory must exist and contain an app/ directory.
EOF
}

while (($#)); do
  case "$1" in
    --base)
      (($# >= 2)) || { log "error: --base requires a directory"; usage; exit 2; }
      BASE="$2"
      shift 2
      ;;
    --base=*)
      BASE="${1#--base=}"
      shift
      ;;
    --rollback)
      ROLLBACK=1
      shift
      ;;
    --skip-health)
      SKIP_HEALTH=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --*)
      log "error: unknown option: $1"
      usage
      exit 2
      ;;
    *)
      if [[ -z "$ROLE" ]]; then
        ROLE="$1"
      elif [[ -z "$RELEASE" ]]; then
        RELEASE="$1"
      else
        log "error: unexpected argument: $1"
        usage
        exit 2
      fi
      shift
      ;;
  esac
done

if [[ -z "$ROLE" ]]; then
  log "error: role is required"
  usage
  exit 2
fi
case "$ROLE" in
  blue|red) ;;
  *)
    log "error: invalid role (expected blue or red)"
    usage
    exit 2
    ;;
esac

if ((ROLLBACK)); then
  if [[ -n "$RELEASE" ]]; then
    log "error: --rollback does not take a release directory"
    usage
    exit 2
  fi
else
  if [[ -z "$RELEASE" ]]; then
    log "error: release directory or --rollback is required"
    usage
    exit 2
  fi
fi

[[ -d "$BASE" ]] || die "base directory not found: $BASE"
BASE="$(cd -- "$BASE" && pwd -P)"
if [[ -e "$BASE/$ROLE" && ! -L "$BASE/$ROLE" ]]; then
  die "$BASE/$ROLE exists but is not a symlink"
fi

LOCK_FILE="$BASE/.$ROLE.lock"
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  die "another rollout is already in progress for $ROLE"
fi

[[ "$HEALTH_TIMEOUT" =~ ^[0-9]+$ ]] || die "HEALTH_TIMEOUT must be a non-negative integer"
[[ "$HEALTH_INTERVAL" =~ ^[0-9]+$ ]] || die "HEALTH_INTERVAL must be a positive integer"
((HEALTH_INTERVAL > 0)) || die "HEALTH_INTERVAL must be at least 1"

cleanup() {
  [[ -n "${BASE:-}" && -n "${ROLE:-}" ]] || return 0
  rm -f -- "$BASE/.$ROLE.new.$$" "$BASE/.$ROLE.previous.new.$$" 2>/dev/null || true
}
trap cleanup EXIT

env_value() {
  local env_file="$1" key="$2" value=""
  [[ -r "$env_file" ]] || return 0
  value="$(sed -n "s/^[[:space:]]*${key}[[:space:]]*=[[:space:]]*//p" "$env_file" | tail -n 1 | tr -d '\r')"
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"
  if ((${#value} >= 2)) && [[ "${value:0:1}" == '"' && "${value: -1}" == '"' ]]; then
    value="${value:1:${#value}-2}"
  elif ((${#value} >= 2)) && [[ "${value:0:1}" == "'" && "${value: -1}" == "'" ]]; then
    value="${value:1:${#value}-2}"
  fi
  printf '%s' "$value"
}

resolve_port() {
  local default_port=8020
  local env_file="$BASE/instances/$ROLE.env"
  local other_role other_file other_port port="" env_role=""

  if [[ "$ROLE" == "red" ]]; then
    default_port=8021
    other_role="blue"
  else
    other_role="red"
  fi
  other_file="$BASE/instances/$other_role.env"

  if [[ -e "$env_file" ]]; then
    local mode
    mode="$(stat -c '%a' "$env_file" 2>/dev/null || true)"
    [[ "$mode" == "600" ]] || die "instance env file must be mode 600: $env_file"
    env_role="$(env_value "$env_file" POTAETO_MCP_ROLE)"
    [[ "$env_role" == "$ROLE" ]] || die "POTAETO_MCP_ROLE in $env_file must be $ROLE"
    port="$(env_value "$env_file" POTAETO_MCP_PORT)"
  fi
  if [[ -z "$port" ]]; then
    port="$default_port"
  fi
  if [[ ! "$port" =~ ^[1-9][0-9]{0,4}$ ]] || ((port < 1 || port > 65535)); then
    die "invalid POTAETO_MCP_PORT in $env_file"
  fi
  # Reject the same port used by the other colour instance.
  if [[ -r "$other_file" ]]; then
    other_port="$(env_value "$other_file" POTAETO_MCP_PORT)"
    [[ -z "$other_port" || "$other_port" != "$port" ]] || die "blue and red must not share POTAETO_MCP_PORT ($port)"
  fi
  PORT="$port"
}

restart_service() {
  "$SYSTEMCTL" --user restart "potaeto-mcp@$ROLE.service"
}

service_active() {
  "$SYSTEMCTL" --user is-active --quiet "potaeto-mcp@$ROLE.service"
}

health_check() {
  local url="http://127.0.0.1:${PORT}/healthz"
  local deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
  local body=""

  while true; do
    if body="$("$CURL" -fsS --max-time 2 "$url" 2>/dev/null)" &&
      grep -Eq '"status"[[:space:]]*:[[:space:]]*"ok"' <<<"$body" &&
      grep -Eq "\"role\"[[:space:]]*:[[:space:]]*\"${ROLE}\"" <<<"$body" &&
      grep -Eq '"db_ok"[[:space:]]*:[[:space:]]*true' <<<"$body"; then
      return 0
    fi
    if (($(date +%s) >= deadline)); then
      return 1
    fi
    sleep "$HEALTH_INTERVAL"
  done
}

switch_role_link() {
  local target="$1"
  local link="$BASE/$ROLE"
  local tmp="$BASE/.$ROLE.new.$$"

  rm -f -- "$tmp" 2>/dev/null || true
  ln -s -- "$target" "$tmp" || return 1
  if ! mv -Tf -- "$tmp" "$link"; then
    rm -f -- "$tmp" 2>/dev/null || true
    return 1
  fi
  [[ -L "$link" && "$(readlink -- "$link")" == "$target" ]]
}

restore_link() {
  local target="$1"
  if [[ -n "$target" ]]; then
    switch_role_link "$target"
  else
    rm -f -- "$BASE/$ROLE"
  fi
}

set_previous() {
  local target="$1"
  local prev_file="$BASE/.$ROLE.previous"
  local tmp="$BASE/.$ROLE.previous.new.$$"

  if [[ -n "$target" && -d "$target" ]]; then
    rm -f -- "$tmp" 2>/dev/null || true
    ln -s -- "$target" "$tmp"
    mv -Tf -- "$tmp" "$prev_file"
  else
    rm -f -- "$prev_file"
  fi
}

rollout_release() {
  local release_dir="$1"
  local release_abs prev

  [[ -d "$release_dir" ]] || die "release directory not found: $release_dir"
  release_abs="$(cd -- "$release_dir" && pwd -P)"
  [[ -d "$release_abs/app" ]] || die "release directory must contain app/: $release_abs"
  case "$release_abs" in
    "$BASE/releases/"*) ;;
    *) die "release directory must be under $BASE/releases: $release_abs" ;;
  esac

  prev="$(readlink -- "$BASE/$ROLE" 2>/dev/null || true)"
  switch_role_link "$release_abs" || die "failed to switch $BASE/$ROLE to $release_abs"

  if ! restart_service || ! service_active; then
    log "error: service restart/active check failed; restoring previous $ROLE release"
    restore_link "$prev" || true
    restart_service || log "warning: restart after restore also failed"
    exit 1
  fi

  if ((!SKIP_HEALTH)) && ! health_check; then
    log "error: health check failed for $ROLE on port $PORT; restoring previous release"
    restore_link "$prev" || true
    restart_service || log "warning: restart after restore also failed"
    exit 1
  fi

  set_previous "$prev" || die "failed to record previous release for $ROLE"
  log "rolled out $release_abs to $ROLE"
}

rollback_release() {
  local prev_file="$BASE/.$ROLE.previous"
  local prev_target current

  if [[ ! -L "$prev_file" ]]; then
    die "no previous release recorded for $ROLE (missing $prev_file)"
  fi
  prev_target="$(readlink -- "$prev_file" 2>/dev/null || true)"
  [[ -n "$prev_target" ]] || die "previous release pointer for $ROLE is empty"
  [[ -d "$prev_target" ]] || die "previous release directory no longer exists: $prev_target"

  current="$(readlink -- "$BASE/$ROLE" 2>/dev/null || true)"
  switch_role_link "$prev_target" || die "failed to switch $BASE/$ROLE to $prev_target"

  if ! restart_service || ! service_active; then
    log "error: service restart/active check failed during rollback; restoring current release"
    restore_link "$current" || true
    restart_service || log "warning: restart after restore also failed"
    exit 1
  fi

  if ((!SKIP_HEALTH)) && ! health_check; then
    log "error: health check failed for $ROLE on port $PORT during rollback; restoring current release"
    restore_link "$current" || true
    restart_service || log "warning: restart after restore also failed"
    exit 1
  fi

  set_previous "$current" || die "failed to record previous release for $ROLE"
  log "rolled back $ROLE to $prev_target"
}

resolve_port
if ((ROLLBACK)); then
  rollback_release
else
  rollout_release "$RELEASE"
fi
