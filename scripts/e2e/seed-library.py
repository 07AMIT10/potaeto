#!/usr/bin/env python3
"""Seed the E2E library with a small, deterministic audiobook.

Creates ``data/e2e-library/works/e2e/half-marathon.m4b`` (60 s sine tone when
ffmpeg is available, otherwise reuses an existing file), then inserts one work,
recording, two chapters, and a recording-level asset directly into
``data/e2e-phone.db``.

Run against a stopped core (writes use a second SQLite connection; WAL makes it
safe while the core runs, but avoiding lock races keeps the E2E run stable).

Usage: seed-library.py [--db PATH] [--library DIR] [--work-id ID]
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps" / "orchestrator"))

from app.db.connection import connect_db  # noqa: E402

FFMPEG_DIR = os.getenv("POTAETO_E2E_FFMPEG_DIR")
FFMPEG = (
    os.getenv("FFMPEG_BIN")
    or (str(Path(FFMPEG_DIR) / "ffmpeg") if FFMPEG_DIR else None)
    or shutil.which("ffmpeg")
    or "ffmpeg"
)

DURATION_SECONDS = 300.0
HALF = DURATION_SECONDS / 2

WORK_ID = "w_e2e_halfmarathon"
RECORDING_ID = "r_e2e_halfmarathon"
ASSET_ID = "a_e2e_halfmarathon"
CHAPTERS = [
    ("c_e2e_hm_1", 1, "Start line", 0.0, HALF),
    ("c_e2e_hm_2", 2, "The wall", HALF, DURATION_SECONDS),
]


def ensure_audio(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not Path(FFMPEG).is_file():
        raise SystemExit(f"ffmpeg not found at {FFMPEG}")
    subprocess.run(
        [
            str(FFMPEG),
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={int(DURATION_SECONDS)}",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-f",
            "mp4",
            "-y",
            str(path),
        ],
        check=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / "data" / "e2e-phone.db"))
    parser.add_argument("--library", default=str(ROOT / "data" / "e2e-library"))
    parser.add_argument("--user", default="u_local")
    args = parser.parse_args()

    library = Path(args.library).resolve()
    audio = library / "works" / "e2e" / "half-marathon.m4b"
    ensure_audio(audio)
    rel = audio.relative_to(library).as_posix()
    size = audio.stat().st_size

    conn: sqlite3.Connection = connect_db(Path(args.db))
    try:
        with conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO works
                    (id, user_id, title, sort_title, author, narrator, language,
                     description, source, total_seconds, chapter_count, status)
                VALUES (?, ?, ?, ?, ?, ?, 'en', ?, 'personal', 300.0, 2, 'ready')
                """,
                (
                    WORK_ID,
                    args.user,
                    "The Half Marathon",
                    "Half Marathon, The",
                    "Pace Keeper",
                    "E2E Narrator",
                    "A 5-minute test book with two chapters, generated for "
                    "on-device playback checks.",
                ),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO recordings
                    (id, work_id, source, title, narrator, language, seq,
                     total_seconds, chapter_count, status)
                VALUES (?, ?, 'personal', ?, 'E2E Narrator', 'en', 0, 300.0, 2, 'ready')
                """,
                (RECORDING_ID, WORK_ID, "The Half Marathon"),
            )
            for chapter_id, no, title, start, end in CHAPTERS:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO chapters
                        (id, recording_id, chapter_no, title, start_seconds,
                         end_seconds, duration_seconds)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (chapter_id, RECORDING_ID, no, title, start, end, end - start),
                )
            conn.execute(
                """
                INSERT OR REPLACE INTO assets
                    (id, recording_id, chapter_id, variant, seq, source_kind,
                     source_ref, mime_type, bytes, duration_seconds, status)
                VALUES (?, ?, NULL, 'original', 0, 'local', ?, 'audio/mp4', ?, 300.0, 'ready')
                """,
                (ASSET_ID, RECORDING_ID, rel, size),
            )
    finally:
        conn.close()
    print(f"seeded work={WORK_ID} asset={ASSET_ID} audio={audio} ({size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
