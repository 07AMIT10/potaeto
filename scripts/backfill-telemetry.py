#!/usr/bin/env python3
"""Replay legacy ``serial_events`` rows into ``telemetry.db``.

Thin wrapper for ops: the real work lives in
``app.modules.telemetry.backfill``. The app database is opened read-only so an
interrupted backfill can never mutate the source, and the telemetry database is
opened with the writer pragmas because it is the only writer for that file.
An advisory lock next to ``telemetry.db`` keeps two runs from interleaving, and
the script refuses to run while ``potaeto-core`` is active: the core owns the
live writer, and two writers on one SQLite WAL database hit the 3.45.1
WAL-reset risk. The safe sequence is stop the core, backfill, start the core;
run on a copy of the databases if downtime is not acceptable.

Usage:
    scripts/backfill-telemetry.py [--db PATH] [--telemetry-db PATH]
                                  [--batch-size N] [--limit N] [--verify]
                                  [--allow-online]

Environment defaults:
    POTAETO_DB_PATH                    /opt/potaeto/data/potaeto.db
    POTAETO_TELEMETRY_DB_PATH          <app db parent>/telemetry.db
    POTAETO_BACKFILL_ALLOW_ONLINE=1    skip the running-core refusal

Prints the backfill counters as JSON. With ``--verify`` the verification
report is added and the exit code is nonzero when it does not match.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parents[1] / "apps" / "orchestrator"
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

# Imported after the path setup above so the wrapper works from any directory.
from app.db.connection import connect_readonly_db
from app.modules.telemetry.backfill import backfill_sensor_events, verify_backfill
from app.modules.telemetry.connection import connect_telemetry_db

#: Core database default, matching ``scripts/backup.sh`` and ``restore.sh``.
DEFAULT_CORE_DB_PATH = Path("/opt/potaeto/data/potaeto.db")

#: systemd unit that owns the live telemetry writer.
CORE_UNIT = "potaeto-core"

#: systemd states that still own (or are about to own) the database writer.
_RUNNING_STATES = {"active", "activating", "reloading", "deactivating"}


def _unit_active(scope: list[str]) -> bool:
    """Return whether ``CORE_UNIT`` is active in one systemd scope."""
    try:
        proc = subprocess.run(
            ["systemctl", *scope, "is-active", CORE_UNIT],
            capture_output=True,
            check=False,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        # No systemd (container, dev box): fall through to the lock-only guard.
        return False
    lines = proc.stdout.strip().splitlines()
    state = lines[0].strip() if lines else ""
    return state in _RUNNING_STATES


def core_is_active() -> bool:
    """Return whether the core unit is active for this user or system-wide."""
    return _unit_active(["--user"]) or _unit_active([])


def _running_core_message() -> str:
    """Explain why the backfill stopped and how to do it safely."""
    return (
        f"backfill: {CORE_UNIT} is running; refusing to add a second writer to "
        "telemetry.db.\n"
        "  Two writers on one SQLite WAL database can trigger the 3.45.1 "
        "WAL-reset bug and lose data.\n"
        "  Safe procedure:\n"
        "    1. stop the core: sudo systemctl stop potaeto-core\n"
        "       (or, for the per-user unit: systemctl --user stop potaeto-core)\n"
        "    2. run this backfill again\n"
        "    3. start the core: sudo systemctl start potaeto-core\n"
        "       (or: systemctl --user start potaeto-core)\n"
        "  Or run against a copy of the databases with --db/--telemetry-db.\n"
        "  Override deliberately with --allow-online or "
        "POTAETO_BACKFILL_ALLOW_ONLINE=1."
    )


def _allow_online(flag: bool) -> bool:
    """Combine the CLI flag with the documented environment override."""
    env_value = os.environ.get("POTAETO_BACKFILL_ALLOW_ONLINE", "").strip().lower()
    return flag or env_value in {"1", "true", "yes", "on"}


@contextmanager
def advisory_lock(path: Path) -> Iterator[None]:
    """Hold a non-blocking exclusive lock for the lifetime of the backfill.

    The lock file lives beside ``telemetry.db`` and carries the holder's pid so
    a stuck run is diagnosable. The OS releases the lock when the process dies.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(
                f"backfill: another backfill is already running (lock: {path})",
                file=sys.stderr,
            )
            raise SystemExit(1) from None
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        yield
    finally:
        os.close(fd)


def resolve_app_db_path(explicit: str | None = None) -> Path:
    """Resolve ``potaeto.db`` from an explicit path, env, or the default."""
    if explicit:
        return Path(explicit).expanduser()
    from_env = os.environ.get("POTAETO_DB_PATH", "").strip()
    return Path(from_env).expanduser() if from_env else DEFAULT_CORE_DB_PATH


def resolve_telemetry_db_path(explicit: str | None, app_db: Path) -> Path:
    """Resolve ``telemetry.db`` from an explicit path, env, or the app DB parent."""
    if explicit:
        return Path(explicit).expanduser()
    from_env = os.environ.get("POTAETO_TELEMETRY_DB_PATH", "").strip()
    return Path(from_env).expanduser() if from_env else app_db.parent / "telemetry.db"


def main(argv: list[str] | None = None) -> int:
    """Run the backfill and print its counters as JSON."""
    parser = argparse.ArgumentParser(
        prog="backfill-telemetry",
        description="Copy legacy serial_events into telemetry.db.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help=(
            "app database path (default: $POTAETO_DB_PATH or "
            "/opt/potaeto/data/potaeto.db)"
        ),
    )
    parser.add_argument(
        "--telemetry-db",
        default=None,
        help="telemetry.db path (default: $POTAETO_TELEMETRY_DB_PATH or app db parent)",
    )
    parser.add_argument(
        "--lock-file",
        default=None,
        help="advisory lock path (default: <telemetry db>.backfill.lock)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=50000,
        help="source rows committed per batch (default: 50000)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="cap the source rows scanned (for tests and smoke runs)",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="compare app and telemetry counts/averages after the backfill",
    )
    parser.add_argument(
        "--allow-online",
        action="store_true",
        help=(
            "write while potaeto-core is active (unsafe: two writers on one "
            "SQLite WAL database); also POTAETO_BACKFILL_ALLOW_ONLINE=1"
        ),
    )
    args = parser.parse_args(argv)

    app_db_path = resolve_app_db_path(args.db)
    telemetry_db_path = resolve_telemetry_db_path(args.telemetry_db, app_db_path)
    lock_path = (
        Path(args.lock_file).expanduser()
        if args.lock_file
        else telemetry_db_path.with_name(f"{telemetry_db_path.name}.backfill.lock")
    )
    if not app_db_path.is_file():
        print(f"backfill: app database not found: {app_db_path}", file=sys.stderr)
        return 1

    try:
        with advisory_lock(lock_path):
            if not _allow_online(args.allow_online) and core_is_active():
                print(_running_core_message(), file=sys.stderr)
                return 1
            app_db = None
            telemetry_db = None
            try:
                app_db = connect_readonly_db(app_db_path)
                telemetry_db = connect_telemetry_db(telemetry_db_path)
                result = backfill_sensor_events(
                    app_db,
                    telemetry_db,
                    batch_size=args.batch_size,
                    limit=args.limit,
                )
                payload: dict[str, object] = {"backfill": result}
                exit_code = 0
                if args.verify:
                    report = verify_backfill(app_db, telemetry_db)
                    payload["verify"] = report
                    if not report["ok"]:
                        exit_code = 1
                print(json.dumps(payload, indent=2, sort_keys=True))
            finally:
                if telemetry_db is not None:
                    telemetry_db.close()
                if app_db is not None:
                    app_db.close()
    except Exception as exc:  # noqa: BLE001 - the CLI reports and exits
        print(f"backfill: {exc}", file=sys.stderr)
        return 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
