#!/usr/bin/env bash
# Back up the Potaeto SQLite databases with the online backup API.
#
# A live WAL database must not be copied with `cp`: the copy can miss pages
# still in the WAL. `sqlite3 .backup` (or Python's Connection.backup(), which
# uses the same API when the CLI is unavailable) takes a consistent snapshot
# while the core keeps writing.
#
# Three databases are covered: the app database, the sensor telemetry database,
# and the host sampler database. telemetry.db and host.db only exist once the
# newer core has run, so a missing one is skipped rather than failed. All
# archives stay at mode 0600.
#
# Layout and retention:
#   $DEST/daily/potaeto-<UTC timestamp>.db.gz    newest 7 kept
#   $DEST/daily/potaeto-<UTC timestamp>.raw.tar.gz   newest 7 kept (when present)
#   $DEST/daily/telemetry-<UTC timestamp>.db.gz  newest 7 kept (when present)
#   $DEST/daily/host-<UTC timestamp>.db.gz       newest 7 kept (when present)
#   $DEST/weekly/potaeto-<ISO week>.db.gz        newest 4 kept
#   $DEST/weekly/potaeto-<ISO week>.raw.tar.gz   newest 4 kept (when present)
#   $DEST/weekly/telemetry-<ISO week>.db.gz      newest 4 kept (when present)
#   $DEST/weekly/host-<ISO week>.db.gz           newest 4 kept (when present)
#
# Imported GPX/FIT/TCX originals live under <db parent>/movement/raw (or
# POTAETO_MOVEMENT_RAW_DIR). They are immutable, reference-counted evidence for
# the derived Movement numbers, so the database backup alone is not a restore.
# The raw directory is archived separately at mode 0600.
#
# The canonical agent-memory markdown tree is versioned with git, so a backup
# commits local changes when ~/agent-memory is a repository. It is never pushed
# automatically; point an origin at a private remote if off-box copies matter.
#
# Usage:
#   scripts/backup.sh [--db PATH] [--dest DIR] [--raw-dir DIR]
#                     [--telemetry-db PATH] [--host-db PATH]
#                     [--memory-dir DIR] [--no-memory-git]
#
# Environment defaults:
#   POTAETO_DB_PATH          /opt/potaeto/data/potaeto.db
#   POTAETO_BACKUP_DIR       $HOME/potaeto-backups
#   POTAETO_TELEMETRY_DB_PATH <db parent>/telemetry.db
#   POTAETO_HOST_DB_PATH      <db parent>/host.db
#   POTAETO_MOVEMENT_RAW_DIR <db parent>/movement/raw
#   POTAETO_MEMORY_DIR       $HOME/agent-memory
set -euo pipefail
# Backups contain chat history, device-token hashes, and track coordinates;
# keep them private even when created by an admin shell or cron with a
# permissive default umask.
umask 077

DB="${POTAETO_DB_PATH:-/opt/potaeto/data/potaeto.db}"
DEST="${POTAETO_BACKUP_DIR:-$HOME/potaeto-backups}"
TELEMETRY_DB="${POTAETO_TELEMETRY_DB_PATH:-}"
HOST_DB="${POTAETO_HOST_DB_PATH:-}"
RAW_DIR="${POTAETO_MOVEMENT_RAW_DIR:-}"
MEMORY_DIR="${POTAETO_MEMORY_DIR:-$HOME/agent-memory}"
MEMORY_GIT=1
DAILY_KEEP=7
WEEKLY_KEEP=4

usage() {
	cat <<'EOF'
Back up the Potaeto SQLite databases with the online backup API.

Usage:
  scripts/backup.sh [--db PATH] [--dest DIR] [--raw-dir DIR]
                    [--telemetry-db PATH] [--host-db PATH]
                    [--memory-dir DIR] [--no-memory-git]

Environment defaults:
  POTAETO_DB_PATH          /opt/potaeto/data/potaeto.db
  POTAETO_BACKUP_DIR       $HOME/potaeto-backups
  POTAETO_TELEMETRY_DB_PATH <db parent>/telemetry.db
  POTAETO_HOST_DB_PATH      <db parent>/host.db
  POTAETO_MOVEMENT_RAW_DIR <db parent>/movement/raw
  POTAETO_MEMORY_DIR       $HOME/agent-memory
EOF
}

while (($# > 0)); do
	case "$1" in
	--db)
		DB="${2:?--db needs a path}"
		shift 2
		;;
	--dest)
		DEST="${2:?--dest needs a path}"
		shift 2
		;;
	--raw-dir)
		RAW_DIR="${2:?--raw-dir needs a path}"
		shift 2
		;;
	--telemetry-db)
		TELEMETRY_DB="${2:?--telemetry-db needs a path}"
		shift 2
		;;
	--host-db)
		HOST_DB="${2:?--host-db needs a path}"
		shift 2
		;;
	--memory-dir)
		MEMORY_DIR="${2:?--memory-dir needs a path}"
		shift 2
		;;
	--no-memory-git)
		MEMORY_GIT=0
		shift
		;;
	-h | --help)
		usage
		exit 0
		;;
	*)
		echo "backup: unknown argument: $1" >&2
		exit 2
		;;
	esac
done

if [[ ! -f "$DB" ]]; then
	echo "backup: database not found: $DB" >&2
	exit 1
fi
if [[ -z "$RAW_DIR" ]]; then
	RAW_DIR="$(cd "$(dirname "$DB")" && pwd -P)/movement/raw"
fi
DB_DIR="$(cd "$(dirname "$DB")" && pwd -P)"
if [[ -z "$TELEMETRY_DB" ]]; then
	TELEMETRY_DB="$DB_DIR/telemetry.db"
fi
if [[ -z "$HOST_DB" ]]; then
	HOST_DB="$DB_DIR/host.db"
fi
if [[ "$DEST" == *"'"* ]]; then
	# The .backup command takes a single-quoted SQL string.
	echo "backup: destination path must not contain a single quote: $DEST" >&2
	exit 2
fi

PYTHON_BIN="${POTAETO_PYTHON:-}"
if [[ -z "$PYTHON_BIN" ]]; then
	if command -v python3 >/dev/null 2>&1; then
		PYTHON_BIN="$(command -v python3)"
	else
		echo "backup: python3 is required for gzip/integrity checks" >&2
		exit 1
	fi
fi
if ! command -v gzip >/dev/null 2>&1; then
	echo "backup: gzip is required" >&2
	exit 1
fi

DAILY="$DEST/daily"
WEEKLY="$DEST/weekly"
mkdir -p "$DAILY" "$WEEKLY"

# Serialize overlapping cron/manual runs. The lock file is not a backup.
if command -v flock >/dev/null 2>&1; then
	exec 9>"$DEST/.backup.lock"
	if ! flock -n 9; then
		echo "backup: another backup is already running" >&2
		exit 1
	fi
fi

STAMP="$(date -u +%Y%m%dT%H%M%S%NZ)"
TARGET="$DAILY/potaeto-$STAMP.db.gz"
STAGE="$(mktemp "$DEST/.backup.XXXXXX.db")"
TMP_GZ="$TARGET.tmp"
VERIFY_DB="$(mktemp "$DEST/.verify.XXXXXX.db")"
RAW_TARGET=""
RAW_TMP=""
RAW_WEEKLY=""
SIDECAR_TARGETS=()
SIDECAR_WEEKLY=()
SIDECAR_TMP=()
SUCCESS=0
cleanup() {
	rm -f "$STAGE" "$TMP_GZ" "$VERIFY_DB" "$RAW_TMP"
	rm -f ${SIDECAR_TMP[@]+"${SIDECAR_TMP[@]}"}
	# Do not leave a partial/corrupt archive behind after a failed run.
	if [[ "$SUCCESS" != 1 ]]; then
		rm -f "$TARGET" "$TARGET.tmp" "$RAW_TARGET" "$RAW_WEEKLY"
		local f
		for f in ${SIDECAR_TARGETS[@]+"${SIDECAR_TARGETS[@]}"}; do
			rm -f "$f" "$f.tmp"
		done
		rm -f ${SIDECAR_WEEKLY[@]+"${SIDECAR_WEEKLY[@]}"}
	fi
}
trap cleanup EXIT

# Take a consistent snapshot, never a raw copy of a live WAL database.
snapshot_db() {
	local src="$1" stage="$2"
	if command -v sqlite3 >/dev/null 2>&1; then
		sqlite3 "$src" ".timeout 5000" ".backup '$stage'"
	else
		# Same online-backup API as `.backup`, for boxes without the CLI.
		"$PYTHON_BIN" - "$src" "$stage" <<'PY'
import sqlite3
import sys

source = sqlite3.connect(sys.argv[1], timeout=5.0)
destination = sqlite3.connect(sys.argv[2])
try:
    source.backup(destination)
finally:
    destination.close()
    source.close()
PY
	fi
}

verify_db_file() {
	local path="$1"
	"$PYTHON_BIN" - "$path" <<'PY'
import sqlite3
import sys

connection = sqlite3.connect(sys.argv[1])
try:
    result = connection.execute("PRAGMA integrity_check").fetchone()
finally:
    connection.close()
if result is None or result[0] != "ok":
    raise SystemExit(f"backup: integrity check failed: {result}")
PY
}

# 1. Consistent snapshot, never a raw copy of a live WAL database.
snapshot_db "$DB" "$STAGE"

# 2. Compress atomically, then prove the archive is readable.
gzip -c "$STAGE" >"$TMP_GZ"
mv -f "$TMP_GZ" "$TARGET"
gzip -t "$TARGET"

# 3. Verify the snapshot can be restored and is internally consistent.
gzip -dc "$TARGET" >"$VERIFY_DB"
verify_db_file "$VERIFY_DB"
rm -f "$VERIFY_DB"

# 4. Keep one snapshot per ISO week, refreshed by later runs in that week.
WEEK="$(date -u +%G-W%V)"
cp -f "$TARGET" "$WEEKLY/potaeto-$WEEK.db.gz"

# 5. Archive the immutable imported tracks when any exist. They live beside the
#    database, outside git, and are the only original copy of imported GPX/
#    TCX/FIT bytes. Archive the directory contents so restore can expand them
#    into <db parent>/movement/raw.
if [[ -d "$RAW_DIR" ]] && [[ -n "$(find "$RAW_DIR" -mindepth 1 -maxdepth 1 -type f -print -quit)" ]]; then
	RAW_TARGET="$DAILY/potaeto-$STAMP.raw.tar.gz"
	RAW_TMP="$RAW_TARGET.tmp"
	tar -czf "$RAW_TMP" -C "$RAW_DIR" .
	gzip -t "$RAW_TMP"
	tar -tzf "$RAW_TMP" >/dev/null
	chmod 600 "$RAW_TMP"
	mv -f "$RAW_TMP" "$RAW_TARGET"
	RAW_WEEKLY="$WEEKLY/potaeto-$WEEK.raw.tar.gz"
	cp -f "$RAW_TARGET" "$RAW_WEEKLY"
fi

# 6. Secondary databases: telemetry.db (sensor samples + rollups) and host.db
#    (host samples + rollups). Either file may not exist yet when the older
#    core has never run; skip it rather than failing the whole backup. Each
#    snapshot gets the same integrity check, mode 0600, and daily/weekly
#    retention as the app database.
backup_sidecar() {
	local label="$1" src="$2"
	if [[ ! -f "$src" ]]; then
		echo "backup: skipping missing $label database at $src"
		return 0
	fi
	local target="$DAILY/$label-$STAMP.db.gz"
	local weekly="$WEEKLY/$label-$WEEK.db.gz"
	local stage verify
	stage="$(mktemp "$DEST/.$label.XXXXXX.db")"
	verify="$(mktemp "$DEST/.$label-verify.XXXXXX.db")"
	SIDECAR_TARGETS+=("$target")
	SIDECAR_WEEKLY+=("$weekly")
	SIDECAR_TMP+=("$stage" "$verify")
	snapshot_db "$src" "$stage"
	gzip -c "$stage" >"$target.tmp"
	mv -f "$target.tmp" "$target"
	chmod 600 "$target"
	gzip -t "$target"
	gzip -dc "$target" >"$verify"
	verify_db_file "$verify"
	rm -f "$stage" "$verify"
	cp -f "$target" "$weekly"
	chmod 600 "$weekly"
	echo "backup: $target ($(du -h "$target" | cut -f1), integrity ok)"
}
backup_sidecar telemetry "$TELEMETRY_DB"
backup_sidecar host "$HOST_DB"

# 7. Retention: newest 7 daily, newest 4 weekly, per archive kind.
prune() {
	local dir="$1" keep="$2" pattern="$3"
	local -a files=()
	mapfile -d '' -t files < <(
		find "$dir" -maxdepth 1 -type f -name "$pattern" -print0 | sort -z -r
	)
	local i
	for ((i = keep; i < ${#files[@]}; i++)); do
		rm -f -- "${files[$i]}"
	done
}
prune "$DAILY" "$DAILY_KEEP" 'potaeto-*.db.gz'
prune "$WEEKLY" "$WEEKLY_KEEP" 'potaeto-*.db.gz'
prune "$DAILY" "$DAILY_KEEP" 'potaeto-*.raw.tar.gz'
prune "$WEEKLY" "$WEEKLY_KEEP" 'potaeto-*.raw.tar.gz'
prune "$DAILY" "$DAILY_KEEP" 'telemetry-*.db.gz'
prune "$WEEKLY" "$WEEKLY_KEEP" 'telemetry-*.db.gz'
prune "$DAILY" "$DAILY_KEEP" 'host-*.db.gz'
prune "$WEEKLY" "$WEEKLY_KEEP" 'host-*.db.gz'
SUCCESS=1

echo "backup: $TARGET ($(du -h "$TARGET" | cut -f1), integrity ok)"
if [[ -n "$RAW_TARGET" ]]; then
	echo "backup: $RAW_TARGET ($(du -h "$RAW_TARGET" | cut -f1), $(tar -tzf "$RAW_TARGET" | grep -c .) entries)"
else
	echo "backup: no imported raw tracks at $RAW_DIR"
fi

# 8. agent-memory is canonical in git; commit local changes (never push).
if [[ "$MEMORY_GIT" == 1 && -d "$MEMORY_DIR/.git" ]]; then
	if ! git -C "$MEMORY_DIR" add -A; then
		echo "backup: warning: agent-memory git add failed" >&2
	elif git -C "$MEMORY_DIR" diff --cached --quiet; then
		echo "agent-memory: no local changes"
	elif git -C "$MEMORY_DIR" commit -m "backup: $STAMP" >/dev/null; then
		echo "agent-memory: committed local changes"
	else
		echo "backup: warning: agent-memory commit failed" >&2
	fi
fi
