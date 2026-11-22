#!/usr/bin/env python3
"""Create a pairing code in the E2E core database.

Opens a second SQLite connection to data/e2e-phone.db (the core keeps its own)
and prints a single-use code for u_local. The E2E pairing helper consumes the
code through the public /v1/auth/pair endpoint.

Usage: pair-code.py [--db PATH] [--ttl SECONDS]
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps" / "orchestrator"))

from app.auth.pairing import PairingService  # noqa: E402
from app.db.connection import connect_db  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / "data" / "e2e-phone.db"))
    parser.add_argument("--ttl", type=int, default=300)
    parser.add_argument("--user", default="u_local")
    args = parser.parse_args()

    conn: sqlite3.Connection = connect_db(Path(args.db))
    try:
        code = PairingService(conn).create_code(args.user, ttl_sec=args.ttl)
    finally:
        conn.close()
    print(code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
