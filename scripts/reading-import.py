#!/usr/bin/env python3
"""Register a real book's text map and silence anchors for Kindle sync.

The audiobook work/asset must already exist in the Potaeto library (import the
m4b via `/library` or the scan API). This script only adds the text side:

  - extracts the AZW3/EPUB chapter/paragraph map with KindleUnpack (AZW3) or
    the EPUB reader;
  - stores it under POTAETO_READING_ROOT;
  - optionally stores the manual chapter anchors.

Run it on the host against the same DB/config as the core. It is local admin
tooling; it does not use HTTP auth.

Example:
  PYTHONPATH=apps/orchestrator apps/orchestrator/.venv/bin/python \\
    scripts/reading-import.py \\
      --db data/potaeto.db --title Sapiens \\
      --azw3 "/path/to/Sapiens.azw3" \\
      --anchors /tmp/sapiens-anchors.json \\
      --kindleunpack /path/to/kindleunpack.py
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--user", default="u_local")
    parser.add_argument("--work-id")
    parser.add_argument("--title")
    parser.add_argument("--azw3", required=True)
    parser.add_argument("--anchors")
    parser.add_argument("--kindleunpack", default=os.environ.get("POTAETO_KINDLEUNPACK", ""))
    parser.add_argument("--reading-root", default=os.environ.get("POTAETO_READING_ROOT", "data/reading"))
    parser.add_argument("--scan-root", default="")
    args = parser.parse_args()

    source = Path(args.azw3).expanduser().resolve()
    if not source.is_file():
        raise SystemExit(f"book not found: {source}")
    os.environ["POTAETO_READING_ROOT"] = str(Path(args.reading_root).expanduser().resolve())
    os.environ["POTAETO_READING_SCAN_ROOTS"] = (
        args.scan_root or str(source.parent)
    )
    if args.kindleunpack:
        os.environ["POTAETO_KINDLEUNPACK"] = args.kindleunpack

    from app.db.connection import connect_db, run_migrations
    from app.modules.library.repo import WorkRepo
    from app.modules.library.reading.service import ReadingService

    conn = connect_db(args.db)
    conn.row_factory = sqlite3.Row
    run_migrations(conn)
    work_id = args.work_id
    if not work_id:
        if not args.title:
            raise SystemExit("--work-id or --title is required")
        matches = WorkRepo(conn).list(user_id=args.user, q=args.title, limit=10)
        exact = [row for row in matches if str(row["title"]).casefold() == args.title.casefold()]
        if len(exact) == 1:
            work_id = str(exact[0]["id"])
        elif len(matches) == 1:
            work_id = str(matches[0]["id"])
        elif not matches:
            raise SystemExit(f"no library work matches {args.title!r}; import the audiobook first")
        else:
            raise SystemExit(
                "multiple works match; pass --work-id: "
                + ", ".join(f"{row['id']} {row['title']}" for row in matches[:5])
            )

    service = ReadingService(conn)
    text = service.import_text(args.user, work_id, str(source))
    print(f"text source: {text.id} format={text.format} chapters={text.chapter_count}")
    if args.anchors:
        data = json.loads(Path(args.anchors).expanduser().read_text("utf-8"))
        if isinstance(data, list):
            anchors = data
            audio_end = None
        elif isinstance(data, dict):
            anchors = list(data.get("anchors") or [])
            audio_end = data.get("audio_end_seconds")
        else:
            raise SystemExit("anchors must be a JSON list or object")
        service.set_anchors(args.user, work_id, anchors, audio_end_seconds=audio_end)
        print(f"anchors: {len(anchors)}")
    status = service.status(args.user, work_id)
    print(json.dumps({"work_id": work_id, "status": status}, indent=2))
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
