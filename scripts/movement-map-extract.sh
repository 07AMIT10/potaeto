#!/usr/bin/env bash
# Extract a regional Protomaps PMTiles archive for the Movement map.
#
# The bounding box is the owner's home area, so it is never committed and never
# printed by this script. It lives in a git-ignored `.env.map` (or in the
# environment) as `MOVEMENT_MAP_BBOX=west,south,east,north`, and the extract is
# written outside the repository, under /opt/potaeto/maps by default.
#
# Usage:
#   scripts/movement-map-extract.sh [--env FILE] [--bbox W,S,E,N] [--out PATH]
#                                   [--maxzoom 0-15] [--force] [--dry-run]
#
# Environment:
#   MOVEMENT_MAP_BBOX              west,south,east,north (required)
#   MOVEMENT_MAP_OUT               default /opt/potaeto/maps/region-<build>.pmtiles
#   MOVEMENT_MAP_MAXZOOM           default 15
#   MOVEMENT_MAP_ENV               default <repo>/.env.map
#   MOVEMENT_MAP_BUILD             pinned Protomaps build date (default below)
#   MOVEMENT_MAP_SOURCE            override the full source URL (advanced)
#   MOVEMENT_MAP_DOWNLOAD_THREADS  default 8
#
# The output filename carries the build date so Caddy can serve it immutable.
# See modules/movement/docs/map.md for the Caddy rule, the self-hosted glyphs/sprites,
# and how to add a second world z0-6 source for tracks outside this extract.
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd -P)"

# Pinned daily build. Bump deliberately: the public bucket keeps about a week of
# builds plus the latest build of each patch version, so an old date eventually
# returns 404. The build date is part of the tile filename.
PROTOMAPS_BUILD="${MOVEMENT_MAP_BUILD:-20261123}"
SOURCE_URL="${MOVEMENT_MAP_SOURCE:-https://build.protomaps.com/${PROTOMAPS_BUILD}.pmtiles}"
MAP_DIR="/opt/potaeto/maps"
DATA_DIR="${POTAETO_DATA_DIR:-/opt/potaeto/data}"

ENV_FILE="${MOVEMENT_MAP_ENV:-$REPO_ROOT/.env.map}"
ENV_FILE_EXPLICIT=0
BBOX=""
OUT=""
MAXZOOM="${MOVEMENT_MAP_MAXZOOM:-15}"
MAXZOOM_SET=0
[[ -n "${MOVEMENT_MAP_MAXZOOM:-}" ]] && MAXZOOM_SET=1
FORCE=0
DRY_RUN=0

usage() {
	cat <<'EOF'
Extract a regional Protomaps PMTiles archive for the Movement map.

Usage:
  scripts/movement-map-extract.sh [--env FILE] [--bbox W,S,E,N] [--out PATH]
                                  [--maxzoom 0-15] [--force] [--dry-run]

The bounding box is private: keep it in the git-ignored .env.map, never in a
committed file. Values on the command line or in the environment win over the
file.

Options:
  --env FILE      Read MOVEMENT_MAP_* from FILE (default: <repo>/.env.map)
  --bbox W,S,E,N  Bounding box: west,south,east,north
  --out PATH      Output .pmtiles path (default: /opt/potaeto/maps/region-<build>.pmtiles)
  --maxzoom N     Highest zoom to include, 0-15 (default: MOVEMENT_MAP_MAXZOOM or 15)
  --force         Replace an existing output file
  --dry-run       Print the planned command (bbox redacted) without running it
  -h, --help      Show this help and exit
EOF
}

while (($# > 0)); do
	case "$1" in
	--env)
		ENV_FILE="${2:?--env needs a path}"
		ENV_FILE_EXPLICIT=1
		shift 2
		;;
	--bbox)
		BBOX="${2:?--bbox needs west,south,east,north}"
		shift 2
		;;
	--out)
		OUT="${2:?--out needs a path}"
		shift 2
		;;
	--maxzoom)
		MAXZOOM="${2:?--maxzoom needs a number}"
		MAXZOOM_SET=1
		shift 2
		;;
	--force)
		FORCE=1
		shift
		;;
	--dry-run)
		DRY_RUN=1
		shift
		;;
	-h | --help)
		usage
		exit 0
		;;
	*)
		echo "map-extract: unknown argument: $1" >&2
		usage >&2
		exit 2
		;;
	esac
done

# Read one KEY=VALUE out of the env file without sourcing it, so a malformed
# file cannot execute anything. Only the known MOVEMENT_MAP_* keys are read.
read_env_value() {
	local key="$1" file="$2" line value
	[[ -f "$file" ]] || return 0
	line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$file" | tail -n 1 || true)"
	[[ -n "$line" ]] || return 0
	value="${line#*=}"
	value="${value%$'\r'}"
	# Strip trailing inline comments only when they follow whitespace, then one
	# layer of matching quotes.
	value="${value%%[[:space:]]#*}"
	value="${value%"${value##*[![:space:]]}"}"
	if [[ "$value" == \"*\" && "$value" == *\" ]]; then
		value="${value:1:${#value}-2}"
	elif [[ "$value" == \'*\' && "$value" == *\' ]]; then
		value="${value:1:${#value}-2}"
	fi
	printf '%s' "$value"
}

if [[ "$ENV_FILE_EXPLICIT" == 1 && ! -f "$ENV_FILE" ]]; then
	echo "map-extract: env file not found: $ENV_FILE" >&2
	exit 1
fi
if [[ -z "$BBOX" ]]; then
	BBOX="$(read_env_value MOVEMENT_MAP_BBOX "$ENV_FILE")"
fi
if [[ -z "$OUT" ]]; then
	OUT="$(read_env_value MOVEMENT_MAP_OUT "$ENV_FILE")"
fi
if [[ "$MAXZOOM_SET" != 1 ]]; then
	FROM_ENV="$(read_env_value MOVEMENT_MAP_MAXZOOM "$ENV_FILE")"
	if [[ -n "$FROM_ENV" ]]; then
		MAXZOOM="$FROM_ENV"
	fi
fi
if [[ -z "$OUT" ]]; then
	OUT="$MAP_DIR/region-${PROTOMAPS_BUILD}.pmtiles"
fi

if [[ -z "$BBOX" ]]; then
	echo "map-extract: MOVEMENT_MAP_BBOX is unset." >&2
	echo "map-extract: put 'MOVEMENT_MAP_BBOX=west,south,east,north' in $ENV_FILE" >&2
	echo "map-extract: the bbox is private and must never be committed." >&2
	exit 1
fi

# west,south,east,north with real numbers, valid ranges, and a non-zero span.
BBOX_RE='^[-+]?[0-9]{1,3}(\.[0-9]+)?,[-+]?[0-9]{1,2}(\.[0-9]+)?,[-+]?[0-9]{1,3}(\.[0-9]+)?,[-+]?[0-9]{1,2}(\.[0-9]+)?$'
if [[ ! "$BBOX" =~ $BBOX_RE ]]; then
	echo "map-extract: MOVEMENT_MAP_BBOX must look like west,south,east,north" >&2
	echo "map-extract: expected four comma-separated decimal degrees, west<east and south<north" >&2
	exit 1
fi
IFS=',' read -r BBOX_WEST BBOX_SOUTH BBOX_EAST BBOX_NORTH <<<"$BBOX"
if ! awk -v w="$BBOX_WEST" -v s="$BBOX_SOUTH" -v e="$BBOX_EAST" -v n="$BBOX_NORTH" 'BEGIN {
		exit !(w >= -180 && w <= 180 && e >= -180 && e <= 180 &&
		       s >= -90 && s <= 90 && n >= -90 && n <= 90 && w < e && s < n)
	}'; then
	echo "map-extract: bbox is out of range or empty (need west<east, south<north)" >&2
	exit 1
fi

if [[ ! "$MAXZOOM" =~ ^[0-9]{1,2}$ ]] || ((MAXZOOM > 15)); then
	echo "map-extract: maxzoom must be an integer from 0 to 15" >&2
	exit 1
fi

# Resolve paths without requiring the file to exist yet.
resolve_path() {
	if command -v realpath >/dev/null 2>&1; then
		realpath -m -- "$1"
	else
		python3 - "$1" <<'PY'
import os
import sys
print(os.path.abspath(sys.argv[1]))
PY
	fi
}

if [[ "$OUT" != *.pmtiles ]]; then
	echo "map-extract: output must end in .pmtiles: $OUT" >&2
	exit 1
fi
ABS_OUT="$(resolve_path "$OUT")"
ABS_REPO="$(resolve_path "$REPO_ROOT")"
ABS_DATA="$(resolve_path "$DATA_DIR")"
case "$ABS_OUT" in
"$ABS_REPO" | "$ABS_REPO"/*)
	echo "map-extract: refusing to write inside the repository: $OUT" >&2
	echo "map-extract: tiles belong under $MAP_DIR, outside the git tree." >&2
	exit 1
	;;
"$ABS_DATA" | "$ABS_DATA"/*)
	echo "map-extract: refusing to write inside the core data directory: $OUT" >&2
	echo "map-extract: tiles belong under $MAP_DIR, outside the writable data dir." >&2
	exit 1
	;;
esac
if [[ -e "$ABS_OUT" && "$FORCE" != 1 ]]; then
	echo "map-extract: output already exists: $ABS_OUT (use --force to replace)" >&2
	exit 1
fi

THREADS="${MOVEMENT_MAP_DOWNLOAD_THREADS:-8}"
if [[ ! "$THREADS" =~ ^[0-9]+$ ]] || ((THREADS < 1)); then
	echo "map-extract: MOVEMENT_MAP_DOWNLOAD_THREADS must be a positive integer" >&2
	exit 1
fi

if [[ "$DRY_RUN" == 1 ]]; then
	echo "map-extract: would run:"
	echo "  pmtiles extract $SOURCE_URL $ABS_OUT --bbox=<from .env.map> --maxzoom=$MAXZOOM --download-threads=$THREADS"
	echo "map-extract: after extraction it would run 'pmtiles verify' and 'pmtiles show'."
	exit 0
fi

if ! command -v pmtiles >/dev/null 2>&1; then
	echo "map-extract: the pmtiles CLI is required." >&2
	echo "map-extract: install it from https://docs.protomaps.com/pmtiles/cli" >&2
	exit 1
fi

OUT_DIR="$(dirname "$ABS_OUT")"
mkdir -p "$OUT_DIR"
TMP_OUT="$ABS_OUT.partial"
cleanup() {
	rm -f "$TMP_OUT"
}
trap cleanup EXIT

# Extract to a sibling partial file, then rename, so Caddy never serves a
# half-written archive under the immutable versioned name.
EXTRACT_ARGS=(
	extract "$SOURCE_URL" "$TMP_OUT"
	"--bbox=$BBOX"
	"--maxzoom=$MAXZOOM"
	"--download-threads=$THREADS"
)
echo "map-extract: extracting build $PROTOMAPS_BUILD to $ABS_OUT (z0-$MAXZOOM)"
pmtiles "${EXTRACT_ARGS[@]}"

pmtiles verify "$TMP_OUT"
pmtiles show "$TMP_OUT"
chmod 640 "$TMP_OUT"
mv -f "$TMP_OUT" "$ABS_OUT"

echo "map-extract: wrote $ABS_OUT ($(du -h "$ABS_OUT" | cut -f1))"
echo "map-extract: point the style's <build> placeholder at $PROTOMAPS_BUILD, e.g."
echo "  sed 's/<build>/$PROTOMAPS_BUILD/' deploy/map/style.json > $OUT_DIR/style.json"
