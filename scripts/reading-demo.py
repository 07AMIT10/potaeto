#!/usr/bin/env python3
"""Repeatable Kindle <-> audiobook sync demo.

This is developer tooling, not a test. It imports a real AZW3, maps a real
Kindle ``lpr`` (the synthetic Sapiens sidecar uses 15556) with and without the
manual silence anchors, prints the inverse, and writes a patched sidecar to an
output directory. It never touches a mounted Kindle.

Example:

    PYTHONPATH=apps/orchestrator \
      apps/orchestrator/.venv/bin/python scripts/reading-demo.py \
        --db /tmp/opencode/reading-demo/demo.db --seed-work \
        --azw3 "/path/to/Sapiens.azw3" --audio "/path/to/Sapiens.m4b" \
        --duration 55122.92 --lpr 15556 \
        --anchors /tmp/opencode/sapiens-anchors.json \
        --audio-end 55122.92 \
        --sidecar-template /path/to/Sapiens.azw3f \
        --annotation-template /path/to/annotation_... \
        --out-dir /tmp/opencode/reading-demo
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.db.connection import connect_db, run_migrations
from app.modules.library.repo import AssetRepo, RecordingRepo, WorkRepo
from app.db.repositories.users import UserRepo
from app.modules.library.reading.kindle import (
    make_sample_sidecar,
    patch_annotation,
    patch_azw3f,
    read_azw3f_bytes,
)
from app.modules.library.reading.mapping import TextAudioMap
from app.modules.library.reading.service import ReadingService
from app.modules.library.reading.settings import ReadingSettings, reading_settings


def _seed(db, user_id: str, title: str, author: str, duration: float):
    users = UserRepo(db)
    if users.get(user_id) is None:
        users.create("Demo", user_id=user_id)
    existing = WorkRepo(db).list(user_id=user_id, q=title, limit=5)
    for row in existing:
        if str(row["title"]).casefold() == title.casefold():
            work_id = str(row["id"])
            break
    else:
        work_id = WorkRepo(db).create(
            title=title, author=author, user_id=user_id
        )
    recordings = RecordingRepo(db).list_for_work(work_id)
    if recordings:
        recording_id = str(recordings[0]["id"])
    else:
        recording_id = RecordingRepo(db).create(
            work_id, source="personal", title="Audiobook"
        )
    AssetRepo(db).upsert(
        recording_id,
        source_kind="local",
        source_ref=f"demo/{work_id}.m4b",
        mime_type="audio/mp4",
        duration_seconds=duration,
    )
    WorkRepo(db).update(work_id, {"total_seconds": duration})
    return work_id


def _load_anchors(path: Path | None) -> tuple[list[dict], float | None]:
    if path is None:
        return [], None
    data = json.loads(path.read_text("utf-8"))
    if isinstance(data, list):
        return data, None
    if isinstance(data, dict):
        return list(data.get("anchors") or []), data.get("audio_end_seconds")
    raise SystemExit("anchors file must be a JSON list or object")


def _clock(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    total = max(0, round(float(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _probe_m4b_duration(path: Path) -> float | None:
    """Read the MP4 ``mvhd`` duration without ffprobe."""
    try:
        data = path.read_bytes()
    except OSError:
        return None

    def boxes(start: int, end: int):
        offset = start
        while offset + 8 <= end:
            size = int.from_bytes(data[offset : offset + 4], "big")
            kind = data[offset + 4 : offset + 8]
            header = 8
            if size == 1:
                if offset + 16 > end:
                    return
                size = int.from_bytes(data[offset + 8 : offset + 16], "big")
                header = 16
            elif size == 0:
                size = end - offset
            if size < header or offset + size > end:
                return
            yield offset, size, kind
            offset += size

    for offset, size, kind in boxes(0, len(data)):
        if kind != b"moov":
            continue
        for child_offset, child_size, child_kind in boxes(
            offset + 8, offset + size
        ):
            if child_kind != b"mvhd":
                continue
            payload = data[child_offset + 8 : child_offset + child_size]
            version = payload[0]
            if version == 1:
                timescale = int.from_bytes(payload[20:24], "big")
                duration = int.from_bytes(payload[24:32], "big")
            else:
                timescale = int.from_bytes(payload[12:16], "big")
                duration = int.from_bytes(payload[16:20], "big")
            return duration / timescale if timescale else None
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=None, help="SQLite path (demo copy!)")
    parser.add_argument("--user-id", default="u_demo")
    parser.add_argument("--work-id", default=None)
    parser.add_argument("--seed-work", action="store_true")
    parser.add_argument("--title", default="Sapiens")
    parser.add_argument("--author", default="Harari, Yuval Noah")
    parser.add_argument("--azw3", required=True)
    parser.add_argument("--audio", default=None)
    parser.add_argument("--duration", type=float, default=None)
    parser.add_argument("--audio-end", type=float, default=None)
    parser.add_argument("--lpr", type=int, default=15556)
    parser.add_argument("--anchors", default=None)
    parser.add_argument("--epub", default=None, help="optional; not used for the map")
    parser.add_argument("--sidecar-template", default=None)
    parser.add_argument("--annotation-template", default=None)
    parser.add_argument("--out-dir", default="data/reading-demo")
    parser.add_argument("--krds", default=None, help="optional krds.py for verification")
    parser.add_argument("--timestamp-ms", type=int, default=None)
    args = parser.parse_args()

    azw3 = Path(args.azw3).expanduser().resolve()
    audio = Path(args.audio).expanduser().resolve() if args.audio else None
    duration = args.duration
    if duration is None and audio is not None:
        duration = _probe_m4b_duration(audio)
    if not duration or duration <= 0:
        raise SystemExit("pass --duration (or a readable --audio)")

    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = Path(
        args.db or (out_dir / "reading-demo.db")
    ).expanduser().resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = connect_db(str(db_path))
    run_migrations(db)

    if args.seed_work or not args.work_id:
        work_id = _seed(db, args.user_id, args.title, args.author, duration)
    else:
        work_id = args.work_id
        if WorkRepo(db).get(work_id, user_id=args.user_id) is None:
            raise SystemExit(f"work {work_id!r} not owned by {args.user_id!r}")

    kindleunpack = reading_settings().kindleunpack
    if kindleunpack is None:
        print("POTAETO_KINDLEUNPACK is not set; cannot import the AZW3", file=sys.stderr)
        return 2
    settings = ReadingSettings(
        enabled=True,
        root=out_dir / "reading",
        scan_roots=(azw3.parent,),
        kindleunpack=kindleunpack,
        kindle_template=(
            Path(args.sidecar_template).expanduser().resolve()
            if args.sidecar_template
            else None
        ),
        kindle_annotation_template=(
            Path(args.annotation_template).expanduser().resolve()
            if args.annotation_template
            else None
        ),
        recall_max_seconds=120.0,
        recall_default_seconds=45.0,
        sync_secret="demo-secret",
    )
    service = ReadingService(db, settings=settings)
    source = service.import_text(args.user_id, work_id, azw3)
    text_map = service.load_map(source)

    anchors, file_end = _load_anchors(Path(args.anchors).expanduser() if args.anchors else None)
    audio_end = args.audio_end or file_end or duration

    proportional = TextAudioMap(text_map, duration)
    anchored_map = TextAudioMap(
        text_map,
        duration,
        manual_anchors=anchors,
        audio_end_seconds=audio_end,
    )

    print("== Text source ==")
    print(f"work_id: {work_id}")
    print(f"format: {source.format}  chapters: {text_map.chapter_count}")
    print(
        f"bytes: {text_map.total_bytes}  chars: {text_map.total_chars}  "
        f"asin: {text_map.asin}"
    )
    print(f"warnings: {text_map.warnings or 'none'}")
    if args.epub:
        print("EPUB note: AZW3 rawml is authoritative; the EPUB is not used for lpr.")
    print()

    print("== Chapter spans (selected) ==")
    for chapter in text_map.chapters:
        if chapter.book_chapter_no in {1, 2} or chapter.title.lower() == "index":
            print(
                f"chapter {chapter.chapter_no} book={chapter.book_chapter_no} "
                f"narrated={chapter.narrated} bytes={chapter.start_byte}-{chapter.end_byte} "
                f"{chapter.title!r}"
            )
    print()

    print(f"== Kindle lpr {args.lpr} ==")
    card = anchored_map.lpr_to_position(args.lpr)
    print(
        f"chapter: {card['chapter_no']} ({card['chapter_title']}) "
        f"book_chapter={card['book_chapter_no']}"
    )
    print(f"chapter_fraction: {card['chapter_fraction']}")
    print(f"percent: {card['percent']}%")
    print(f"paragraph: {card['paragraph_text']}")
    print(f"previous paragraph: {card['previous_paragraph_text']}")
    print(
        f"mapped audio: {card['mapped_audio_seconds']}s "
        f"({_clock(card['mapped_audio_seconds'])})"
    )
    print(f"recall: {card['recall_seconds']}s  play from: {card['audio_seconds']}s")
    print(f"mapping method: {card['method']} confidence={card['confidence']}")
    print()

    print("== Previous paragraph detail ==")
    chapter = text_map.chapter(card["chapter_no"])
    current = None
    if chapter is not None:
        for paragraph in chapter.paragraphs:
            if paragraph.start_byte == args.lpr:
                current = paragraph
                break
    if current is not None and chapter is not None:
        index = chapter.paragraphs.index(current)
        if index > 0:
            previous = chapter.paragraphs[index - 1]
            previous_fraction = (
                (previous.start_byte - chapter.start_byte)
                / (chapter.end_byte - chapter.start_byte)
            )
            previous_audio = anchored_map.windows[chapter.chapter_no].audio_start + (
                previous_fraction
                * anchored_map.windows[chapter.chapter_no].duration
            )
            print(
                f"previous lpr: {previous.start_byte}  previous audio: "
                f"{round(previous_audio, 3)}s ({_clock(previous_audio)})"
            )
            print(f"previous text: {previous.text}")
    print()

    print("== Inverse audio_to_lpr ==")
    inverse = anchored_map.audio_to_lpr(card["mapped_audio_seconds"])
    print(f"audio_seconds: {inverse['audio_seconds']}")
    print(
        f"lpr: {inverse['lpr']}  chapter: {inverse['chapter_no']} "
        f"fraction={inverse['chapter_fraction']} percent={inverse['percent']}%"
    )
    print(f"paragraph: {inverse['paragraph_text']}")
    print(f"snapped_to_paragraph: {inverse['snapped_to_paragraph']}")
    print()

    proportional_card = proportional.lpr_to_position(args.lpr)
    print("== Proportional (no anchors) vs anchored ==")
    print(
        f"proportional mapped audio: {proportional_card['mapped_audio_seconds']}s "
        f"({_clock(proportional_card['mapped_audio_seconds'])}) "
        f"recall={proportional_card['recall_seconds']}s"
    )
    print(
        f"anchored mapped audio: {card['mapped_audio_seconds']}s "
        f"({_clock(card['mapped_audio_seconds'])}) "
        f"recall={card['recall_seconds']}s"
    )
    print(f"anchor method: {anchored_map.method} confidence={anchored_map.confidence}")
    print()

    print("== Non-narrated (Index) ==")
    index_chapter = next(
        (c for c in text_map.chapters if c.title.strip().lower() == "index"), None
    )
    if index_chapter is not None and index_chapter.start_byte is not None:
        index_lpr = index_chapter.start_byte + 1000
        index_card = anchored_map.lpr_to_position(index_lpr)
        print(f"index lpr: {index_lpr}")
        print(
            f"narrated: {index_card['narrated']} reason: {index_card['reason']} "
            f"audio: {index_card['audio_seconds']}"
        )
        print(index_card["message"])
    print()

    # Patch the return-trip sidecar to the inverse position. This is the same
    # `lpr` the sync endpoint would return for audio at the mapped time.
    target_lpr = int(inverse["lpr"])
    timestamp_ms = args.timestamp_ms or int(datetime.now(UTC).timestamp() * 1000)
    template = (
        Path(args.sidecar_template).expanduser().read_bytes()
        if args.sidecar_template
        else make_sample_sidecar(target_lpr, timestamp_ms=timestamp_ms)
    )
    patched_sidecar = patch_azw3f(template, target_lpr, timestamp_ms=timestamp_ms)
    sidecar_out = out_dir / "sapiens-patched.azw3f"
    sidecar_out.write_bytes(patched_sidecar)
    parsed = read_azw3f_bytes(patched_sidecar)
    print("== Patched sidecar ==")
    print(f"path: {sidecar_out}")
    print(f"lpr={parsed['lpr']} fpr={parsed['fpr']} lpr_time={parsed['lpr_time']}")
    print(
        "page_history: "
        + ", ".join(str(item["position"]) for item in parsed["page_history"])
    )

    annotation_template = args.annotation_template
    if annotation_template:
        annotation_text = Path(annotation_template).expanduser().read_text("utf-8")
    else:
        annotation_text = (
            "50193190="
            + json.dumps(
                {
                    "annotationData": {
                        "readingStartPosition": str(target_lpr),
                    },
                    "modificationDate": "2026-11-23T00:00:00Z",
                    "contentReference": {
                        "format": "Mobi8",
                        "guid": "Sapiens:DEMO000",
                        "asin": text_map.asin or "",
                        "type": "EBOK",
                        "version": 0,
                    },
                    "action": "Create",
                    "position": {
                        "pos": target_lpr,
                        "state": "00000000",
                        "begin": target_lpr,
                    },
                    "type": "LastPositionReadAnnotation",
                },
                separators=(",", ":"),
            )
        )
    patched_annotation = patch_annotation(
        annotation_text,
        target_lpr,
        timestamp=datetime.fromtimestamp(
            timestamp_ms / 1000, UTC
        ).isoformat(timespec="seconds").replace("+00:00", "Z"),
    )
    annotation_out = out_dir / "sapiens-patched.annotation"
    annotation_out.write_text(patched_annotation, "utf-8")
    annotation_pos = json.loads(patched_annotation.split("=", 1)[1])["position"]["pos"]
    print(f"annotation path: {annotation_out} position={annotation_pos}")
    print()

    if args.krds:
        print("== KRDS verification ==")
        process = subprocess.run(
            [sys.executable, str(Path(args.krds).expanduser()), str(sidecar_out)],
            capture_output=True,
            text=True,
            check=False,
        )
        if process.returncode != 0:
            print(process.stderr.strip())
        else:
            krds_json = Path(str(sidecar_out) + ".json")
            if krds_json.is_file():
                decoded = json.loads(krds_json.read_text("utf-8"))
                print(f"KRDS lpr={decoded['lpr']['position']} fpr={decoded['fpr']['position']}")
            else:
                print(process.stdout.strip())

    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
