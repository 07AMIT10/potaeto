#!/usr/bin/env bash
# Restore the Potaeto SQLite database from a compressed backup archive,
# including the imported raw track files when a matching archive exists.
#
# Validates the backup archives, checks database integrity and foreign key
# constraints, verifies presence of core tables, and atomically replaces
# destination database (saving any previous version to .bak). Raw tracks are
# expanded beside the database at mode 0600 only after the tarball has been
# verified; every entry must be a relative path.
#
# Usage:
#   scripts/restore.sh --backup <path.db.gz> [--dest <path.db>]
#                      [--raw-archive <path.raw.tar.gz>] [--raw-dir DIR]
#                      [--no-raw] [--dry-run]
#
# Environment defaults:
#   POTAETO_DB_PATH          /opt/potaeto/data/potaeto.db
#   POTAETO_MOVEMENT_RAW_DIR <db parent>/movement/raw
set -euo pipefail
umask 077

BACKUP=""
DEST="${POTAETO_DB_PATH:-/opt/potaeto/data/potaeto.db}"
RAW_DIR="${POTAETO_MOVEMENT_RAW_DIR:-}"
RAW_ARCHIVE=""
RAW_GIVEN=0
RESTORE_RAW=1
DRY_RUN=0

usage() {
	cat <<'EOF'
Restore the Potaeto SQLite database from a compressed backup archive.

Usage:
  scripts/restore.sh --backup <path.db.gz> [--dest <path.db>]
                     [--raw-archive <path.raw.tar.gz>] [--raw-dir DIR]
                     [--no-raw] [--dry-run]

Options:
  --backup PATH       Path to the compressed database backup (.db.gz) (required)
  --dest PATH         Destination database path (default: $POTAETO_DB_PATH or /opt/potaeto/data/potaeto.db)
  --raw-archive PATH  Raw track tarball (default: <backup>.raw.tar.gz when present)
  --raw-dir PATH      Raw track destination (default: <dest parent>/movement/raw)
  --no-raw            Skip raw track restoration even when an archive exists
  --dry-run           Validate database and raw archives without writing anything
  -h, --help          Show this help message and exit

Environment defaults:
  POTAETO_DB_PATH          /opt/potaeto/data/potaeto.db
  POTAETO_MOVEMENT_RAW_DIR <db parent>/movement/raw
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
SUCCESS=0
cleanup() {
	rm -f "$TMP_RESTORE"
	if [[ -n "$TMP_RAW" ]]; then
		rm -rf "$TMP_RAW"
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

CORE_TABLES=(users conversations messages memories approvals serial_events)
TABLES_LIST="$(run_sql "$TMP_RESTORE" "SELECT name FROM sqlite_master WHERE type='table';")"
for tbl in "${CORE_TABLES[@]}"; do
	if ! echo "$TABLES_LIST" | grep -qx "$tbl"; then
		echo "restore: error: missing core table '$tbl' in backup schema" >&2
		exit 1
	fi
done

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

if [[ "$DRY_RUN" == 1 ]]; then
	if [[ "$RESTORE_RAW" == 1 && -n "$RAW_ARCHIVE" ]]; then
		echo "restore: dry run successful (database valid, integrity ok, foreign keys ok, core tables present, $RAW_COUNT raw track files valid)"
	else
		echo "restore: dry run successful (archive valid, integrity ok, foreign keys ok, core tables present)"
	fi
	SUCCESS=1
	exit 0
fi

DEST_DIR="$(dirname "$DEST")"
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

if [[ -f "$DEST" ]]; then
	mv -f "$DEST" "$DEST.bak"
	rm -f "$DEST-wal" "$DEST-shm"
	echo "restore: existing database moved to $DEST.bak"
fi

mv -f "$TMP_RESTORE" "$DEST"

SUCCESS=1
if [[ "$RESTORE_RAW" == 1 && -n "$RAW_ARCHIVE" ]]; then
	echo "restore: database restored successfully to $DEST (with raw tracks)"
else
	echo "restore: database restored successfully to $DEST"
fi
