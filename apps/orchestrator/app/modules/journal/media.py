"""Media extraction for journal entries (ffmpeg audio + thumbnail).

ffmpeg is discovered the same way ``app.modules.voice.stt`` discovers whisper-cli:
``shutil.which`` first, then the service bin dir (``~/potaeto/bin/ffmpeg``),
falling back to the bare name ``"ffmpeg"``.

Host note (2026-12-13): no ffmpeg was reachable on the dev host used for
this task; extraction commands follow the standard ffmpeg CLI and the
real-ffmpeg tests skip when no binary is found.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

_MEDIA_SUFFIXES = {
    ".webm",
    ".mp4",
    ".mov",
    ".mkv",
    ".avi",
    ".m4a",
    ".mp3",
    ".ogg",
    ".opus",
    ".wav",
    ".flac",
}


def ffmpeg_path() -> str:
    """Return the ffmpeg binary path: PATH, then ``~/potaeto/bin/ffmpeg``."""
    custom_ffmpeg = Path.home() / "potaeto/bin/ffmpeg"
    return shutil.which("ffmpeg") or (
        str(custom_ffmpeg) if custom_ffmpeg.exists() else "ffmpeg"
    )


def _run_ffmpeg(cmd: list[str], action: str) -> None:
    try:
        subprocess.run(cmd, capture_output=True, text=True, check=True)
    except (FileNotFoundError, subprocess.SubprocessError, OSError) as exc:
        detail = ""
        if isinstance(exc, subprocess.CalledProcessError):
            detail = (exc.stderr or "").strip()[-500:]
        raise RuntimeError(f"ffmpeg {action} failed: {exc} {detail}".strip()) from exc


def _audio_codec_args(out_path: Path) -> list[str]:
    """16 kHz mono codec args for the output container (Opus ~64 kbps)."""
    suffix = out_path.suffix.lower()
    base = ["-vn", "-ar", "16000", "-ac", "1"]
    if suffix == ".wav":
        return [*base, "-c:a", "pcm_s16le"]
    if suffix in {".m4a", ".aac"}:
        return [*base, "-c:a", "aac", "-b:a", "64k"]
    if suffix == ".opus":
        return [*base, "-c:a", "libopus", "-b:a", "64k", "-f", "opus"]
    return [*base, "-c:a", "libopus", "-b:a", "64k"]


def _resolve_inputs(entry_dir: Path | str | Sequence[Path | str], out: Path) -> list[Path]:
    """Resolve ``entry_dir`` (file, directory or sequence of files) to inputs."""
    if isinstance(entry_dir, (list, tuple)):
        inputs = [Path(p) for p in entry_dir]
    else:
        source = Path(entry_dir)
        if source.is_dir():
            resolved_out_name = out.name
            inputs = sorted(
                p
                for p in source.iterdir()
                if p.is_file()
                and p.suffix.lower() in _MEDIA_SUFFIXES
                and p.name != resolved_out_name
                and not p.name.lower().startswith(("thumb", "audio"))
            )
        else:
            inputs = [source]
    if not inputs:
        raise FileNotFoundError(f"no media segments found at {entry_dir!r}")
    for path in inputs:
        if not path.exists():
            raise FileNotFoundError(f"media segment not found: {path}")
    return inputs


def extract_audio(
    entry_dir: Path | str | Sequence[Path | str], out_path: Path | str
) -> Path:
    """Extract 16 kHz mono audio (Opus ~64 kbps) for an entry to ``out_path``.

    ``entry_dir`` may be a single media file, a directory of segment files
    (scanned in name order, which matches zero-padded sequence order), or an
    explicit sequence of segment files. Multiple inputs are concatenated
    with the ffmpeg concat demuxer. Returns the output path.
    """
    out = Path(out_path)
    inputs = _resolve_inputs(entry_dir, out)
    out.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = ffmpeg_path()
    codec_args = _audio_codec_args(out)

    if len(inputs) == 1:
        _run_ffmpeg(
            [ffmpeg, "-y", "-i", str(inputs[0]), *codec_args, str(out)],
            "audio extraction",
        )
        return out

    list_fd, list_name = tempfile.mkstemp(
        suffix=".txt", prefix="journal-concat-", dir=str(out.parent)
    )
    list_path = Path(list_name)
    try:
        with open(list_fd, "w", encoding="utf-8") as fh:
            for path in inputs:
                escaped = str(path.resolve()).replace("'", "'\\''")
                fh.write(f"file '{escaped}'\n")
        _run_ffmpeg(
            [
                ffmpeg, "-y", "-f", "concat", "-safe", "0",
                "-i", str(list_path), *codec_args, str(out),
            ],
            "audio extraction",
        )
    finally:
        try:
            list_path.unlink()
        except OSError:
            pass
    return out


def make_thumbnail(video_path: Path | str, out_path: Path | str) -> Path:
    """Write a JPEG thumbnail (<=480px wide) from a clear frame of the video.

    Seeks ~1 s in first (intro/black frames are common at t=0); falls back
    to the first frame when the seek yields nothing. Returns the out path.
    """
    src = Path(video_path)
    if not src.exists():
        raise FileNotFoundError(f"video file not found: {video_path}")
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = ffmpeg_path()
    scale_filter = r"scale=min(480\,iw):-2"

    attempts = [
        [ffmpeg, "-y", "-ss", "1", "-i", str(src),
         "-frames:v", "1", "-vf", scale_filter, "-q:v", "3", str(out)],
        [ffmpeg, "-y", "-i", str(src),
         "-frames:v", "1", "-vf", scale_filter, "-q:v", "3", str(out)],
    ]
    last_error: Exception | None = None
    for cmd in attempts:
        try:
            _run_ffmpeg(cmd, "thumbnail extraction")
            if out.exists() and out.stat().st_size > 0:
                return out
            last_error = RuntimeError("ffmpeg produced an empty thumbnail")
        except RuntimeError as exc:
            last_error = exc
    raise RuntimeError(f"ffmpeg thumbnail extraction failed: {last_error}")
