#!/usr/bin/env python3
"""Replay legacy ``serial_events`` rows into ``telemetry.db``.

Thin wrapper for ops: the real work lives in
``app.telemetry.backfill``. The app database is opened read-only so an
interrupted backfill can never mutate the source, and the telemetry database is
opened with the writer pragmas because it is the only writer for that file.

Usage:
    scripts/backfill-telemetry.py [--db PATH] [--telemetry-db PATH]
                                  [--batch-size N] [--limit N] [--verify]

Environment defaults:
    POTAETO_DB_PATH             data/potaeto.db
    POTAETO_TELEMETRY_DB_PATH   <app db parent>/telemetry.db

Prints the backfill counters as JSON. With ``--verify`` the verification
report is added and the exit code is nonzero when it does not match.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parents[1] / "apps" / "orchestrator"
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

# Imported after the path setup above so the wrapper works from any directory.
from app.db.connection import connect_readonly_db
from app.telemetry.backfill import backfill_sensor_events, verify_backfill
from app.telemetry.connection import connect_telemetry_db

#: Core database default, matching ``app.config.DEFAULT_DB_PATH``.
DEFAULT_CORE_DB_PATH = Path("data/potaeto.db")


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
        help="app database path (default: $POTAETO_DB_PATH or data/potaeto.db)",
    )
    parser.add_argument(
        "--telemetry-db",
        default=None,
        help="telemetry.db path (default: $POTAETO_TELEMETRY_DB_PATH or app db parent)",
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
    args = parser.parse_args(argv)

    app_db_path = resolve_app_db_path(args.db)
    telemetry_db_path = resolve_telemetry_db_path(args.telemetry_db, app_db_path)
    if not app_db_path.is_file():
        print(f"backfill: app database not found: {app_db_path}", file=sys.stderr)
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
    except Exception as exc:  # noqa: BLE001 - the CLI reports and exits
        print(f"backfill: {exc}", file=sys.stderr)
        return 1
    finally:
        if telemetry_db is not None:
            telemetry_db.close()
        if app_db is not None:
            app_db.close()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
