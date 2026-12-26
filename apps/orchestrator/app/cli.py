"""Developer CLI for local core operations.

Release 1 pairs devices with a short-lived code, but has no public endpoint for
creating one (that would let any caller mint credentials). Operators run this
CLI on the server instead::

    cd apps/orchestrator
    python -m app.cli pair --user u_local

The code is printed once to stdout; it is single-use and expires after
``--ttl`` seconds. The database defaults to ``POTAETO_DB_PATH`` and is migrated
on demand, so the CLI works before or after the systemd service starts.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from app.auth.pairing import DEFAULT_CODE_TTL_SEC, PairingService
from app.config import DEFAULT_DB_PATH
from app.db.connection import connect_db, run_migrations
from app.db.repositories.devices import Device, DeviceRepo
from app.modules.memory import MemoryIndexer

DEFAULT_USER_ID = "u_local"
DEFAULT_MEMORY_ROOT = "~/agent-memory"


def create_pairing_code(
    *,
    db_path: str | os.PathLike[str] | None = None,
    user_id: str = DEFAULT_USER_ID,
    ttl_sec: int = DEFAULT_CODE_TTL_SEC,
) -> str:
    """Create a single-use pairing code for ``user_id`` and return it."""
    path = str(db_path or os.environ.get("POTAETO_DB_PATH", "").strip() or DEFAULT_DB_PATH)
    conn = connect_db(path)
    try:
        run_migrations(conn)
        return PairingService(conn).create_code(user_id, ttl_sec)
    finally:
        conn.close()


def index_memory(
    *,
    db_path: str | os.PathLike[str] | None = None,
    root: str | os.PathLike[str] = DEFAULT_MEMORY_ROOT,
) -> int:
    """Index the markdown memory tree and return how many nodes changed."""
    path = str(db_path or os.environ.get("POTAETO_DB_PATH", "").strip() or DEFAULT_DB_PATH)
    memory_root = Path(root).expanduser()
    conn = connect_db(path)
    try:
        run_migrations(conn)
        return MemoryIndexer(conn).reindex(memory_root)
    finally:
        conn.close()


def list_devices(
    *, db_path: str | os.PathLike[str] | None = None
) -> list[Device]:
    """Return every paired device (including revoked ones)."""
    path = str(db_path or os.environ.get("POTAETO_DB_PATH", "").strip() or DEFAULT_DB_PATH)
    conn = connect_db(path)
    try:
        run_migrations(conn)
        return DeviceRepo(conn).list()
    finally:
        conn.close()


def wearables_backfill(
    *,
    db_path: str | os.PathLike[str] | None = None,
    user_id: str | None = None,
    since: str | None = None,
    wearables_dir: str | os.PathLike[str] | None = None,
) -> dict[str, int]:
    """(Re)compute burst + daily rollups for existing wearable sessions.

    Uses the streaming compute (``analyze_and_persist``) per session, so it
    is safe to re-run: burst rows are replaced per session and daily rows are
    rebuilt from them. ``since`` (ISO date/datetime) limits to sessions
    started at/after it; ``user_id`` limits to one user (all users if unset).
    Returns counts: sessions processed, bursts written, daily rows present.
    """
    from app.db.repositories.base import fetch_all
    from app.modules.wearables import WearablesStore, analyze_and_persist

    path = str(db_path or os.environ.get("POTAETO_DB_PATH", "").strip() or DEFAULT_DB_PATH)
    if wearables_dir:
        root = Path(wearables_dir).expanduser()
    elif os.environ.get("POTAETO_WEARABLES_DIR", "").strip():
        root = Path(os.environ["POTAETO_WEARABLES_DIR"]).expanduser()
    elif path == ":memory:":
        root = Path("data") / "wearables"
    else:
        root = Path(path).expanduser().resolve().parent / "wearables"
    conn = connect_db(path)
    try:
        run_migrations(conn)
        store = WearablesStore(root)
        clauses: list[str] = []
        params: list[object] = []
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        if since:
            clauses.append("started_at >= ?")
            params.append(since)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = fetch_all(
            conn,
            f"SELECT id, user_id FROM wearable_sessions{where} ORDER BY started_at, id",
            tuple(params),
        )
        sessions = 0
        bursts = 0
        for row in rows:
            summary = analyze_and_persist(
                conn, store, session_id=str(row["id"]), user_id=str(row["user_id"])
            )
            if summary is not None:
                sessions += 1
                bursts += int(summary.get("burst_rollup_count") or 0)
        daily_row = conn.execute("SELECT COUNT(*) FROM wearable_daily_rollups").fetchone()
        daily = int(daily_row[0]) if daily_row is not None else 0
        return {"sessions": sessions, "bursts": bursts, "daily_rows": daily}
    finally:
        conn.close()


def revoke_device(
    device_id: str, *, db_path: str | os.PathLike[str] | None = None
) -> bool:
    """Revoke a device; true only when a live row changed."""
    path = str(db_path or os.environ.get("POTAETO_DB_PATH", "").strip() or DEFAULT_DB_PATH)
    conn = connect_db(path)
    try:
        run_migrations(conn)
        return DeviceRepo(conn).revoke(device_id)
    finally:
        conn.close()


#: Fields printed for a device. ``token_hash`` is deliberately absent: the
#: digest is a credential-equivalent secret and must never be displayed.
_DEVICE_FIELDS = ("id", "user_id", "name", "last_seen", "created_at", "revoked_at")


def _device_row(device: Device) -> dict[str, str | None]:
    return {field: getattr(device, field) for field in _DEVICE_FIELDS}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Local Potaeto core administration.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    pair = subparsers.add_parser("pair", help="create a device pairing code")
    pair.add_argument(
        "--user",
        default=DEFAULT_USER_ID,
        help=f"user id to pair (default: {DEFAULT_USER_ID})",
    )
    pair.add_argument(
        "--ttl",
        type=int,
        default=DEFAULT_CODE_TTL_SEC,
        help=f"code lifetime in seconds (default: {DEFAULT_CODE_TTL_SEC})",
    )
    pair.add_argument(
        "--db",
        default=None,
        help="SQLite path (default: $POTAETO_DB_PATH or data/potaeto.db)",
    )
    pair.add_argument(
        "--json",
        action="store_true",
        help="print a JSON object instead of only the code",
    )

    index = subparsers.add_parser(
        "index-memory", help="index the agent-memory markdown tree into SQLite"
    )
    index.add_argument(
        "--root",
        default=DEFAULT_MEMORY_ROOT,
        help=f"markdown memory tree (default: {DEFAULT_MEMORY_ROOT})",
    )
    index.add_argument(
        "--db",
        default=None,
        help="SQLite path (default: $POTAETO_DB_PATH or data/potaeto.db)",
    )
    index.add_argument(
        "--json",
        action="store_true",
        help="print a JSON object instead of a human-readable line",
    )

    devices = subparsers.add_parser("devices", help="list paired devices")
    devices.add_argument(
        "--db",
        default=None,
        help="SQLite path (default: $POTAETO_DB_PATH or data/potaeto.db)",
    )
    devices.add_argument(
        "--json",
        action="store_true",
        help="print JSON rows instead of tab-separated lines",
    )

    revoke = subparsers.add_parser("revoke-device", help="revoke a paired device")
    revoke.add_argument("device_id", help="device id (d_...) to revoke")
    revoke.add_argument(
        "--db",
        default=None,
        help="SQLite path (default: $POTAETO_DB_PATH or data/potaeto.db)",
    )
    revoke.add_argument(
        "--json",
        action="store_true",
        help="print a JSON object instead of a human-readable line",
    )

    backfill = subparsers.add_parser(
        "wearables-backfill",
        help="recompute burst + daily rollups for existing wearable sessions",
    )
    backfill.add_argument("--user", default=None, help="user id (default: all users)")
    backfill.add_argument(
        "--since",
        default=None,
        help="only sessions started at/after this ISO date/datetime",
    )
    backfill.add_argument(
        "--db",
        default=None,
        help="SQLite path (default: $POTAETO_DB_PATH or data/potaeto.db)",
    )
    backfill.add_argument(
        "--wearables-dir",
        default=None,
        help="chunk store root (default: $POTAETO_WEARABLES_DIR or <db dir>/wearables)",
    )
    backfill.add_argument(
        "--json",
        action="store_true",
        help="print a JSON object instead of a human-readable line",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "wearables-backfill":
        try:
            result = wearables_backfill(
                db_path=args.db,
                user_id=args.user,
                since=args.since,
                wearables_dir=args.wearables_dir,
            )
        except Exception as exc:  # noqa: BLE001 - CLI reports a clean error
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result))
        else:
            print(
                f"{result['sessions']} session(s), {result['bursts']} burst row(s), "
                f"{result['daily_rows']} daily row(s)"
            )
        return 0
    if args.command == "index-memory":
        try:
            changed = index_memory(db_path=args.db, root=args.root)
        except Exception as exc:  # noqa: BLE001 - CLI reports a clean error
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"root": str(Path(args.root).expanduser()), "changed": changed}))
        else:
            print(f"{changed} memory node(s) updated")
        return 0
    if args.command == "devices":
        try:
            devices = list_devices(db_path=args.db)
        except Exception as exc:  # noqa: BLE001 - CLI reports a clean error
            print(f"error: {exc}", file=sys.stderr)
            return 1
        rows = [_device_row(device) for device in devices]
        if args.json:
            print(json.dumps(rows))
        else:
            for row in rows:
                print("\t".join("" if row[field] is None else str(row[field]) for field in _DEVICE_FIELDS))
        return 0
    if args.command == "revoke-device":
        try:
            revoked = revoke_device(args.device_id, db_path=args.db)
        except Exception as exc:  # noqa: BLE001 - CLI reports a clean error
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if not revoked:
            print(f"device {args.device_id} not found or already revoked", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"device_id": args.device_id, "revoked": True}))
        else:
            print(f"device {args.device_id} revoked")
        return 0
    if args.command != "pair":  # pragma: no cover - argparse rejects unknown commands
        return 2
    if args.ttl <= 0:
        print("error: --ttl must be positive", file=sys.stderr)
        return 2
    try:
        code = create_pairing_code(db_path=args.db, user_id=args.user, ttl_sec=args.ttl)
    except Exception as exc:  # noqa: BLE001 - CLI reports a clean error
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"code": code, "user_id": args.user, "ttl_sec": args.ttl}))
    else:
        print(code)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess/smoke
    raise SystemExit(main())
