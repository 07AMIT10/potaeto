#!/usr/bin/env bash
# Restore the Potaeto SQLite databases from compressed backup archives,
# including the imported raw track files when a matching archive exists.
#
# The app database (potaeto.db) is required. The sensor telemetry database
# (telemetry.db) and host sampler database (host.db) are restored when their
# archives exist beside the app backup or are passed explicitly; a missing
# sidecar archive is not an error, so older backups keep restoring. Every
# archive is validated, checked for integrity and foreign key violations, and
# its schema version key is verified before anything is written.
#
# Validates the backup archives, checks database integrity and foreign key
# constraints, verifies presence of core tables, and atomically replaces
# destination database (saving any previous version to .bak). Raw tracks are
# expanded beside the database at mode 0600 only after the tarball has been
# verified; every entry must be a relative path.
#
# Usage:
#   scripts/restore.sh --backup <path.db.gz> [--dest <path.db>]
#                      [--telemetry-backup <path.db.gz>]
#                      [--host-backup <path.db.gz>]
#                      [--telemetry-dest <path.db>] [--host-dest <path.db>]
#                      [--raw-archive <path.raw.tar.gz>] [--raw-dir DIR]
#                      [--no-raw] [--dry-run]
#
# Environment defaults:
#   POTAETO_DB_PATH             /opt/potaeto/data/potaeto.db
#   POTAETO_TELEMETRY_DB_PATH   <dest parent>/telemetry.db
#   POTAETO_HOST_DB_PATH        <dest parent>/host.db
#   POTAETO_MOVEMENT_RAW_DIR    <dest parent>/movement/raw
set -euo pipefail
umask 077

BACKUP=""
DEST="${POTAETO_DB_PATH:-/opt/potaeto/data/potaeto.db}"
TELEMETRY_BACKUP=""
TELEMETRY_GIVEN=0
HOST_BACKUP=""
HOST_GIVEN=0
TELEMETRY_DEST="${POTAETO_TELEMETRY_DB_PATH:-}"
HOST_DEST="${POTAETO_HOST_DB_PATH:-}"
RAW_DIR="${POTAETO_MOVEMENT_RAW_DIR:-}"
RAW_ARCHIVE=""
RAW_GIVEN=0
RESTORE_RAW=1
WEARABLES_DIR="${POTAETO_WEARABLES_DIR:-}"
WEARABLES_ARCHIVE=""
DRY_RUN=0

usage() {
	cat <<'EOF'
Restore the Potaeto SQLite databases from compressed backup archives.

Usage:
  scripts/restore.sh --backup <path.db.gz> [--dest <path.db>]
                     [--telemetry-backup <path.db.gz>]
                     [--host-backup <path.db.gz>]
                     [--telemetry-dest <path.db>] [--host-dest <path.db>]
                     [--raw-archive <path.raw.tar.gz>] [--raw-dir DIR]
                     [--no-raw] [--dry-run]

Options:
  --backup PATH            Path to the app database backup (.db.gz) (required)
  --dest PATH              App database destination (default: $POTAETO_DB_PATH or /opt/potaeto/data/potaeto.db)
  --telemetry-backup PATH  Telemetry database archive (default: telemetry-<stamp>.db.gz beside --backup)
  --host-backup PATH       Host database archive (default: host-<stamp>.db.gz beside --backup)
  --telemetry-dest PATH    Telemetry destination (default: $POTAETO_TELEMETRY_DB_PATH or <dest parent>/telemetry.db)
  --host-dest PATH         Host destination (default: $POTAETO_HOST_DB_PATH or <dest parent>/host.db)
  --raw-archive PATH       Raw track tarball (default: <backup>.raw.tar.gz when present)
  --raw-dir PATH           Raw track destination (default: <dest parent>/movement/raw)
  --no-raw                 Skip raw track restoration even when an archive exists
  --dry-run                Validate every archive without writing anything
  -h, --help               Show this help message and exit

Environment defaults:
  POTAETO_DB_PATH             /opt/potaeto/data/potaeto.db
  POTAETO_TELEMETRY_DB_PATH   <dest parent>/telemetry.db
  POTAETO_HOST_DB_PATH        <dest parent>/host.db
  POTAETO_MOVEMENT_RAW_DIR    <dest parent>/movement/raw
EOF
}

while (($# > 0)); do
	case "$1" in
	--backup)
		BACKUP="${2:?--backup requires a path}"
		shift 2
		;;
	--dest)
		DEST="${2:?--dest requires a path}"
		shift 2
		;;
	--raw-archive)
		RAW_ARCHIVE="${2:?--raw-archive requires a path}"
		RAW_GIVEN=1
		shift 2
		;;
	--raw-dir)
		RAW_DIR="${2:?--raw-dir requires a path}"
		shift 2
		;;
	--telemetry-backup)
		TELEMETRY_BACKUP="${2:?--telemetry-backup requires a path}"
		TELEMETRY_GIVEN=1
		shift 2
		;;
	--host-backup)
		HOST_BACKUP="${2:?--host-backup requires a path}"
		HOST_GIVEN=1
		shift 2
		;;
	--telemetry-dest)
		TELEMETRY_DEST="${2:?--telemetry-dest requires a path}"
		shift 2
		;;
	--host-dest)
		HOST_DEST="${2:?--host-dest requires a path}"
		shift 2
		;;
	--no-raw)
		RESTORE_RAW=0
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
		echo "restore: unknown argument: $1" >&2
		usage >&2
		exit 2
		;;
	esac
done

if [[ -z "$BACKUP" ]]; then
	echo "restore: error: --backup <path.db.gz> is required" >&2
	usage >&2
	exit 2
fi

if [[ ! -f "$BACKUP" ]]; then
	echo "restore: error: backup file does not exist: $BACKUP" >&2
	exit 1
fi

if ! gzip -t "$BACKUP" >/dev/null 2>&1; then
	echo "restore: error: backup file is not a valid gzip file: $BACKUP" >&2
	exit 1
fi

PYTHON_BIN="${POTAETO_PYTHON:-}"
if [[ -z "$PYTHON_BIN" ]]; then
	if command -v python3 >/dev/null 2>&1; then
		PYTHON_BIN="$(command -v python3)"
	fi
fi

run_sql() {
	local db_file="$1"
	local sql="$2"
	if command -v sqlite3 >/dev/null 2>&1; then
		sqlite3 "$db_file" "$sql"
	elif [[ -n "$PYTHON_BIN" ]]; then
		"$PYTHON_BIN" - "$db_file" "$sql" <<'PY'
import sqlite3
import sys

conn = sqlite3.connect(sys.argv[1])
try:
    cursor = conn.execute(sys.argv[2])
    rows = cursor.fetchall()
    for row in rows:
        print("|".join(str(v) for v in row))
finally:
    conn.close()
PY
	else
		echo "restore: error: neither sqlite3 CLI nor python3 is available" >&2
		exit 1
	fi
}

TMPDIR="${TMPDIR:-/tmp}"
TMP_RESTORE="$(mktemp "$TMPDIR/potaeto-restore.XXXXXX.db")"
TMP_RAW=""
TMP_WEARABLES=""
TMP_TELEMETRY=""
TMP_HOST=""
SUCCESS=0
cleanup() {
	rm -f "$TMP_RESTORE" "$TMP_TELEMETRY" "$TMP_HOST"
	if [[ -n "$TMP_RAW" ]]; then
		rm -rf "$TMP_RAW"
	fi
	if [[ -n "$TMP_WEARABLES" ]]; then
		rm -rf "$TMP_WEARABLES"
	fi
}
trap cleanup EXIT

if ! gzip -dc "$BACKUP" >"$TMP_RESTORE"; then
	echo "restore: error: decompression failed for $BACKUP" >&2
	exit 1
fi

INTEGRITY_CHECK="$(run_sql "$TMP_RESTORE" "PRAGMA integrity_check;")"
if [[ "$INTEGRITY_CHECK" != "ok" ]]; then
	echo "restore: error: database integrity check failed: $INTEGRITY_CHECK" >&2
	exit 1
fi

FK_CHECK="$(run_sql "$TMP_RESTORE" "PRAGMA foreign_key_check;")"
if [[ -n "$FK_CHECK" && "$FK_CHECK" != "ok" ]]; then
	echo "restore: error: database foreign key check failed: $FK_CHECK" >&2
	exit 1
fi

CORE_TABLES=(
	users conversations messages memories approvals serial_events schema_version
)
TABLES_LIST="$(run_sql "$TMP_RESTORE" "SELECT name FROM sqlite_master WHERE type='table';")"
for tbl in "${CORE_TABLES[@]}"; do
	if ! echo "$TABLES_LIST" | grep -qx "$tbl"; then
		echo "restore: error: missing core table '$tbl' in backup schema" >&2
		exit 1
	fi
done

# Locate sibling telemetry/host archives. backup.sh writes
# telemetry-<stamp>.db.gz and host-<stamp>.db.gz next to
# potaeto-<stamp>.db.gz, so a normal restore only needs --backup. A missing
# sidecar is not an error: older backups have only the app database.
BACKUP_DIR="$(cd "$(dirname "$BACKUP")" && pwd -P)"
BACKUP_NAME="$(basename "$BACKUP")"
SIDE_STEM=""
case "$BACKUP_NAME" in
potaeto-*.db.gz)
	SIDE_STEM="${BACKUP_NAME#potaeto-}"
	SIDE_STEM="${SIDE_STEM%.db.gz}"
	;;
esac

if [[ "$TELEMETRY_GIVEN" == 0 && -n "$SIDE_STEM" ]]; then
	TELEMETRY_BACKUP="$BACKUP_DIR/telemetry-$SIDE_STEM.db.gz"
	if [[ ! -f "$TELEMETRY_BACKUP" ]]; then
		TELEMETRY_BACKUP=""
	fi
fi
if [[ "$TELEMETRY_GIVEN" == 1 && ! -f "$TELEMETRY_BACKUP" ]]; then
	echo "restore: error: telemetry database archive does not exist: $TELEMETRY_BACKUP" >&2
	exit 1
fi
if [[ "$HOST_GIVEN" == 0 && -n "$SIDE_STEM" ]]; then
	HOST_BACKUP="$BACKUP_DIR/host-$SIDE_STEM.db.gz"
	if [[ ! -f "$HOST_BACKUP" ]]; then
		HOST_BACKUP=""
	fi
fi
if [[ "$HOST_GIVEN" == 1 && ! -f "$HOST_BACKUP" ]]; then
	echo "restore: error: host database archive does not exist: $HOST_BACKUP" >&2
	exit 1
fi

DEST_DIR="$(dirname "$DEST")"
if [[ -z "$TELEMETRY_DEST" ]]; then
	TELEMETRY_DEST="$DEST_DIR/telemetry.db"
fi
if [[ -z "$HOST_DEST" ]]; then
	HOST_DEST="$DEST_DIR/host.db"
fi

# Read the schema versions this checkout expects so a sidecar from an older or
# newer build produces a warning instead of a silent mismatch. When the app
# package is not next to this script (installed layout), the check is skipped.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
expected_schema_version() {
	local module="$1" constant="$2" value="" source
	if [[ -n "$PYTHON_BIN" ]]; then
		source="$REPO_ROOT/apps/orchestrator/${module//./\/}.py"
		if [[ -f "$source" ]]; then
			value="$("$PYTHON_BIN" - "$source" "$constant" <<'PY' 2>/dev/null
import ast
import sys
path, name = sys.argv[1], sys.argv[2]
tree = ast.parse(open(path, encoding="utf-8").read())
for node in tree.body:
    value = None
    if isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id == name
        for target in node.targets
    ):
        value = node.value
    elif (
        isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == name
    ):
        value = node.value
    if value is not None:
        print(ast.literal_eval(value))
        break
PY
)" || value=""
			if [[ -z "$value" ]]; then
				echo "restore: warning: could not read $constant from $source; schema version mismatch check skipped" >&2
			fi
		fi
	fi
	printf '%s' "$value"
}
EXPECTED_TELEMETRY_VERSION="$(expected_schema_version app.modules.telemetry.schema TELEMETRY_SCHEMA_VERSION)"
EXPECTED_HOST_VERSION="$(expected_schema_version app.modules.telemetry.host_schema HOST_SCHEMA_VERSION)"

# Validate a telemetry/host archive completely before writing anything:
# gzip integrity, database integrity, foreign keys, required tables, and the
# meta-table schema version. Sets PREPARED_TMP and SIDE_VERSION for the caller;
# a command substitution would run in a subshell and lose those values.
PREPARED_TMP=""
SIDE_VERSION=""
prepare_sidecar() {
	local label="$1" archive="$2" meta_table="$3" expected_version="$4"
	shift 4
	local tmp integrity fk tables version tbl
	PREPARED_TMP=""
	SIDE_VERSION=""
	tmp="$(mktemp "$TMPDIR/potaeto-$label.XXXXXX.db")"
	if ! gzip -dc "$archive" >"$tmp"; then
		echo "restore: error: decompression failed for $archive" >&2
		rm -f "$tmp"
		return 1
	fi
	integrity="$(run_sql "$tmp" "PRAGMA integrity_check;")" || integrity=""
	if [[ "$integrity" != "ok" ]]; then
		echo "restore: error: $label database integrity check failed: ${integrity:-<no result>}" >&2
		rm -f "$tmp"
		return 1
	fi
	fk="$(run_sql "$tmp" "PRAGMA foreign_key_check;")" || fk=""
	if [[ -n "$fk" && "$fk" != "ok" ]]; then
		echo "restore: error: $label database foreign key check failed: $fk" >&2
		rm -f "$tmp"
		return 1
	fi
	tables="$(run_sql "$tmp" "SELECT name FROM sqlite_master WHERE type='table';")" || tables=""
	for tbl in "$@"; do
		if ! echo "$tables" | grep -qx "$tbl"; then
			echo "restore: error: missing core table '$tbl' in $label backup schema" >&2
			rm -f "$tmp"
			return 1
		fi
	done
	version="$(run_sql "$tmp" "SELECT value FROM $meta_table WHERE key='schema_version';" 2>/dev/null)" || version=""
	if [[ ! "$version" =~ ^[0-9]+$ ]]; then
		echo "restore: error: $label database has no valid schema_version in $meta_table" >&2
		rm -f "$tmp"
		return 1
	fi
	if [[ -n "$expected_version" && "$version" != "$expected_version" ]]; then
		echo "restore: warning: $label schema_version $version differs from this checkout's $expected_version" >&2
	fi
	PREPARED_TMP="$tmp"
	SIDE_VERSION="$version"
	return 0
}

TELEMETRY_VERSION=""
HOST_VERSION=""
if [[ -n "$TELEMETRY_BACKUP" ]]; then
	prepare_sidecar telemetry "$TELEMETRY_BACKUP" telemetry_meta "$EXPECTED_TELEMETRY_VERSION" sensor_samples
	TMP_TELEMETRY="$PREPARED_TMP"
	TELEMETRY_VERSION="$SIDE_VERSION"
else
	echo "restore: no telemetry database archive beside $BACKUP (app database only for telemetry)"
fi
if [[ -n "$HOST_BACKUP" ]]; then
	prepare_sidecar host "$HOST_BACKUP" host_meta "$EXPECTED_HOST_VERSION" host_samples
	TMP_HOST="$PREPARED_TMP"
	HOST_VERSION="$SIDE_VERSION"
else
	echo "restore: no host database archive beside $BACKUP (app database only for host)"
fi

# Locate the raw track archive that belongs to this database snapshot. Backups
# write both as `<name>.db.gz` and `<name>.raw.tar.gz` in the same directory.
if [[ "$RESTORE_RAW" == 1 && "$RAW_GIVEN" == 0 ]]; then
	case "$BACKUP" in
	*.db.gz) RAW_ARCHIVE="${BACKUP%.db.gz}.raw.tar.gz" ;;
	*) RAW_ARCHIVE="$BACKUP.raw.tar.gz" ;;
	esac
	if [[ ! -f "$RAW_ARCHIVE" ]]; then
		RAW_ARCHIVE=""
		echo "restore: no raw track archive beside $BACKUP (database only)"
	fi
fi
if [[ "$RESTORE_RAW" == 1 && "$RAW_GIVEN" == 1 && ! -f "$RAW_ARCHIVE" ]]; then
	echo "restore: error: raw track archive does not exist: $RAW_ARCHIVE" >&2
	exit 1
fi

# Validate the tarball completely before touching the destination: gzip
# integrity, a readable listing, relative entries only, then a trial
# extraction into a private temp directory. Files are later installed at 0600.
validate_raw_archive() {
	local archive="$1" listing entry
	if ! gzip -t "$archive" >/dev/null 2>&1; then
		echo "restore: error: raw track archive is not a valid gzip file: $archive" >&2
		return 1
	fi
	if ! listing="$(tar -tzf "$archive")"; then
		echo "restore: error: raw track archive is unreadable: $archive" >&2
		return 1
	fi
	if [[ -z "${listing//[$'\n']/}" ]]; then
		echo "restore: error: raw track archive is empty: $archive" >&2
		return 1
	fi
	while IFS= read -r entry; do
		[[ -z "$entry" || "$entry" == "." || "$entry" == "./" ]] && continue
		case "$entry" in
		/*)
			echo "restore: error: raw track archive has an absolute path: $entry" >&2
			return 1
			;;
		.. | ../* | */.. | */../*)
			echo "restore: error: raw track archive escapes its directory: $entry" >&2
			return 1
			;;
		esac
	done <<<"$listing"
	TMP_RAW="$(mktemp -d "$TMPDIR/potaeto-raw.XXXXXX")"
	if ! tar -xzf "$archive" -C "$TMP_RAW" --no-same-owner --no-same-permissions; then
		echo "restore: error: raw track archive failed to extract: $archive" >&2
		return 1
	fi
	if find "$TMP_RAW" -type l -print -quit | grep -q .; then
		echo "restore: error: raw track archive contains a symlink: $archive" >&2
		return 1
	fi
	if find "$TMP_RAW" ! -type f ! -type d -print -quit | grep -q .; then
		echo "restore: error: raw track archive contains a non-file entry: $archive" >&2
		return 1
	fi
	return 0
}

RAW_COUNT=0
if [[ "$RESTORE_RAW" == 1 && -n "$RAW_ARCHIVE" ]]; then
	if ! validate_raw_archive "$RAW_ARCHIVE"; then
		exit 1
	fi
	RAW_COUNT="$(find "$TMP_RAW" -type f | wc -l | tr -d ' ')"
fi

if [[ "$RESTORE_RAW" == 1 ]]; then
	case "$BACKUP" in
	*.db.gz) WEARABLES_ARCHIVE="${BACKUP%.db.gz}.wearables.tar.gz" ;;
	*) WEARABLES_ARCHIVE="$BACKUP.wearables.tar.gz" ;;
	esac
	if [[ ! -f "$WEARABLES_ARCHIVE" ]]; then
		WEARABLES_ARCHIVE=""
	fi
fi

WEARABLES_COUNT=0
if [[ "$RESTORE_RAW" == 1 && -n "$WEARABLES_ARCHIVE" ]]; then
	SAVED_TMP_RAW="$TMP_RAW"
	TMP_RAW=""
	if ! validate_raw_archive "$WEARABLES_ARCHIVE"; then
		TMP_RAW="$SAVED_TMP_RAW"
		exit 1
	fi
	TMP_WEARABLES="$TMP_RAW"
	TMP_RAW="$SAVED_TMP_RAW"
	WEARABLES_COUNT="$(find "$TMP_WEARABLES" -type f | wc -l | tr -d ' ')"
fi

if [[ "$DRY_RUN" == 1 ]]; then
	SIDE_SUMMARY=""
	if [[ -n "$TELEMETRY_BACKUP" ]]; then
		SIDE_SUMMARY+=", telemetry schema_version $TELEMETRY_VERSION verified"
	fi
	if [[ -n "$HOST_BACKUP" ]]; then
		SIDE_SUMMARY+=", host schema_version $HOST_VERSION verified"
	fi
	if [[ "$RESTORE_RAW" == 1 && -n "$RAW_ARCHIVE" ]]; then
		echo "restore: dry run successful (database valid, integrity ok, foreign keys ok, core tables present$SIDE_SUMMARY, $RAW_COUNT raw track files valid)"
	else
		echo "restore: dry run successful (archive valid, integrity ok, foreign keys ok, core tables present$SIDE_SUMMARY)"
	fi
	SUCCESS=1
	exit 0
fi

mkdir -p "$DEST_DIR"

# Install the validated raw files beside the database, never overwriting the
# destination with tar's own modes. This happens before the database swap:
# raw files are content-addressed and idempotent, so a failure here leaves the
# live database untouched.
if [[ "$RESTORE_RAW" == 1 && -n "$RAW_ARCHIVE" ]]; then
	RAW_DEST="${RAW_DIR:-$DEST_DIR/movement/raw}"
	mkdir -p "$RAW_DEST"
	chmod 700 "$RAW_DEST"
	TMP_RAW_PREFIX="$TMP_RAW/"
	while IFS= read -r -d '' src; do
		rel="${src#"$TMP_RAW_PREFIX"}"
		install -D -m 600 -- "$src" "$RAW_DEST/$rel"
	done < <(find "$TMP_RAW" -type f -print0)
	echo "restore: $RAW_COUNT raw track files restored to $RAW_DEST (mode 0600)"
fi

if [[ "$RESTORE_RAW" == 1 && -n "$WEARABLES_ARCHIVE" ]]; then
	WEARABLES_DEST="${WEARABLES_DIR:-$DEST_DIR/wearables}"
	mkdir -p "$WEARABLES_DEST"
	chmod 700 "$WEARABLES_DEST"
	TMP_W_PREFIX="$TMP_WEARABLES/"
	while IFS= read -r -d '' src; do
		rel="${src#"$TMP_W_PREFIX"}"
		install -D -m 600 -- "$src" "$WEARABLES_DEST/$rel"
	done < <(find "$TMP_WEARABLES" -type f -print0)
	echo "restore: $WEARABLES_COUNT wearable chunk files restored to $WEARABLES_DEST (mode 0600)"
fi

# Sidecar databases are installed before the app database swap, while the live
# app database is still in place. If a sidecar install fails, the app restore
# has not started and the operator can re-run; the sidecars keep their own
# .bak files, so a half-swapped sidecar set is recoverable too.
install_sidecar() {
	local src="$1" dest="$2" label="$3" version="$4"
	local dir
	dir="$(dirname "$dest")"
	mkdir -p "$dir"
	if [[ -f "$dest" ]]; then
		mv -f "$dest" "$dest.bak"
		rm -f "$dest-wal" "$dest-shm"
		echo "restore: existing $label database moved to $dest.bak"
	fi
	mv -f "$src" "$dest"
	chmod 600 "$dest"
	echo "restore: $label database restored successfully to $dest (schema_version $version, mode 0600)"
}
if [[ -n "$TELEMETRY_BACKUP" ]]; then
	install_sidecar "$TMP_TELEMETRY" "$TELEMETRY_DEST" telemetry "$TELEMETRY_VERSION"
	TMP_TELEMETRY=""
fi
if [[ -n "$HOST_BACKUP" ]]; then
	install_sidecar "$TMP_HOST" "$HOST_DEST" host "$HOST_VERSION"
	TMP_HOST=""
fi

if [[ -f "$DEST" ]]; then
	mv -f "$DEST" "$DEST.bak"
	rm -f "$DEST-wal" "$DEST-shm"
	echo "restore: existing database moved to $DEST.bak"
fi

mv -f "$TMP_RESTORE" "$DEST"
chmod 600 "$DEST"

SUCCESS=1
if [[ "$RESTORE_RAW" == 1 && -n "$RAW_ARCHIVE" ]]; then
	echo "restore: database restored successfully to $DEST (with raw tracks)"
else
	echo "restore: database restored successfully to $DEST"
fi
