#!/usr/bin/env python3
"""Turn an ffmpeg ``silencedetect`` log into candidate chapter anchors.

The service accepts manual anchors as JSON, either a bare list:

    [{"book_chapter_no": 1, "audio_seconds": 26.0}, ...]

or an object with ``anchors`` and an optional ``audio_end_seconds``. This
utility only proposes the pause ends; mapping them to chapter numbers is a
human/LLM step because a long book can have part and subsection pauses too.

Usage:
    python scripts/reading-anchors.py --log silences.log --min-seconds 3
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

_START_RE = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")
_END_RE = re.compile(r"silence_end:\s*(-?\d+(?:\.\d+)?)")


def parse_silences(text: str, *, min_seconds: float) -> list[dict]:
    pending_start: float | None = None
    anchors: list[dict] = []
    for line in text.splitlines():
        start = _START_RE.search(line)
        if start:
            pending_start = float(start.group(1))
            continue
        end = _END_RE.search(line)
        if not end:
            continue
        end_seconds = float(end.group(1))
        if pending_start is None:
            continue
        duration = end_seconds - pending_start
        if duration >= min_seconds:
            anchors.append(
                {
                    "audio_seconds": round(end_seconds, 3),
                    "silence_seconds": round(duration, 3),
                }
            )
        pending_start = None
    return anchors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", required=True)
    parser.add_argument("--min-seconds", type=float, default=3.0)
    parser.add_argument("--audio-end", type=float, default=None)
    parser.add_argument("--titles", default="", help="comma-separated chapter titles")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    text = Path(args.log).expanduser().read_text("utf-8", errors="replace")
    anchors = parse_silences(text, min_seconds=args.min_seconds)
    titles = [part.strip() for part in args.titles.split(",") if part.strip()]
    if titles:
        for index, anchor in enumerate(anchors):
            if index < len(titles):
                anchor["title"] = titles[index]
    payload: dict = {"anchors": anchors}
    if args.audio_end is not None:
        payload["audio_end_seconds"] = args.audio_end
    encoded = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).expanduser().write_text(encoded + "\n", "utf-8")
    else:
        print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
