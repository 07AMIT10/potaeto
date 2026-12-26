"""Two-artifact transcode pipeline for audiobooks: faststart M4B + HLS fMP4.

The service builds ffmpeg argv lists, runs them through an injected ``runner``
so tests never spawn ffmpeg, verifies the produced tree, and records variant
rows. A missing ffmpeg is a *blocked* job, not a crash: the source is still
playable and the operator can install the binary and retry.

Delivery policy (from the 12-hour audiobook research):

* AAC-LC 64 kbps mono, 44.1 kHz, loudness-normalized two-pass to
  ``-18 LUFS / LRA 11 / -3 dBTP`` with ``linear=true``.
* M4B via the ``ipod`` muxer with ``+faststart`` so ``moov`` precedes ``mdat``.
* HLS by copying the M4B audio (``-map 0:a:0`` is mandatory because the M4B
  carries a chapter text track) into 10 s fMP4 segments.
* Never ``-copyts``; always ``-avoid_negative_ts make_zero`` and assert the
  first segment's ``dts_time`` is zero.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.modules.library.repo import AssetRepo, ChapterRepo
from app.modules.library.repo_media_variants import MediaVariantRepo
from app.modules.library.capabilities import MediaCapabilities, detect_capabilities
from app.modules.library.settings import LibrarySettings, library_settings
from app.modules.library.storage import LibraryPaths

Runner = Callable[[Sequence[str]], Any]

#: Encoder/loudnorm settings that participate in the variant identity hash.
TRANSCODE_SPEC: dict[str, Any] = {
    "format": "m4b",
    "codec": "aac",
    "profile": "aac_low",
    "bitrate": "64k",
    "sample_rate": 44100,
    "channels": 1,
    "loudnorm": {"I": -18, "LRA": 11, "TP": -3, "dual_mono": True, "linear": True},
    "faststart": True,
    "hls": {"time": 10, "type": "fmp4", "playlist": "vod"},
}

AUDIO_FILTER = (
    "aformat=channel_layouts=mono,"
    "loudnorm=I=-18:LRA=11:TP=-3:dual_mono=true:linear=true"
)

_MEASURED_KEYS = (
    ("input_i", "measured_I"),
    ("input_lra", "measured_LRA"),
    ("input_tp", "measured_TP"),
    ("input_thresh", "measured_thresh"),
    ("target_offset", "offset"),
)


class TranscodeError(RuntimeError):
    """A transcode stage failed."""


class TranscodeBlocked(TranscodeError):
    """ffmpeg is not installed or cannot be executed; retry after installing it."""


class TranscodeVerificationError(TranscodeError):
    """The produced artifacts do not satisfy the delivery invariants."""


@dataclass(frozen=True)
class TranscodePlan:
    """Paths and identity for one asset's derived artifacts."""

    asset_id: str
    source_path: Path
    root_dir: Path
    m4b_path: Path
    hls_dir: Path
    playlist_path: Path
    chapters_path: Path
    params_hash: str
    chapters: tuple[dict[str, Any], ...] = ()


def _asset_id(asset: Any) -> str:
    if isinstance(asset, str):
        return asset
    try:
        return str(asset["id"])
    except (KeyError, TypeError, IndexError):
        ident = getattr(asset, "id", None)
        if ident:
            return str(ident)
    raise ValueError("asset is missing an id")


def _value(item: Any, name: str, default: Any = None) -> Any:
    """Read a field from a dict/Row/object uniformly."""
    if isinstance(item, Mapping):
        return item.get(name, default)
    try:
        return item[name]
    except (KeyError, TypeError, IndexError):
        return getattr(item, name, default)


def _normalise_chapters(chapters: Any) -> tuple[dict[str, Any], ...]:
    normalised: list[dict[str, Any]] = []
    for index, chapter in enumerate(chapters or (), start=1):
        title = _value(chapter, "title") or f"Chapter {index}"
        start = _value(chapter, "start_seconds")
        if start is None:
            start = _value(chapter, "start", 0)
        end = _value(chapter, "end_seconds")
        if end is None:
            end = _value(chapter, "end")
        duration = _value(chapter, "duration_seconds")
        start_value = float(start or 0.0)
        if end is None and duration is not None:
            end = start_value + float(duration)
        normalised.append(
            {
                "title": str(title),
                "start_seconds": start_value,
                "end_seconds": float(end) if end is not None else None,
            }
        )
    return tuple(normalised)


def _escape_ffmetadata(value: str) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("=", "\\=")
        .replace(";", "\\;")
        .replace("#", "\\#")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _chapter_lines(chapters: Sequence[dict[str, Any]]) -> list[str]:
    lines = [";FFMETADATA1"]
    for chapter in chapters:
        start_ms = round(float(chapter.get("start_seconds", 0.0)) * 1000)
        end = chapter.get("end_seconds")
        end_ms = round(float(end) * 1000) if end is not None else start_ms
        if end_ms <= start_ms:
            end_ms = start_ms + 1000
        lines.extend(
            [
                "[CHAPTER]",
                "TIMEBASE=1/1000",
                f"START={start_ms}",
                f"END={end_ms}",
                f"title={_escape_ffmetadata(chapter.get('title') or 'Chapter')}",
            ]
        )
    return lines


def parse_loudnorm(stderr: Any) -> dict[str, str]:
    """Extract the JSON loudnorm block from an ffmpeg stderr stream."""
    if stderr is None:
        return {}
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else str(stderr)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(text[start : end + 1])
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, Mapping):
        return {}
    return {
        str(key): str(value)
        for key, value in data.items()
        if value is not None and str(value).upper() != "N/A"
    }


def _top_level_boxes(path: Path) -> list[str]:
    """Return MP4 top-level box types without decoding the payloads."""
    boxes: list[str] = []
    try:
        size_file = path.stat().st_size
        with path.open("rb") as handle:
            offset = 0
            while offset + 8 <= size_file:
                handle.seek(offset)
                header = handle.read(8)
                if len(header) < 8:
                    break
                size, kind = struct.unpack(">I4s", header)
                header_size = 8
                if size == 1:
                    extended = handle.read(8)
                    if len(extended) < 8:
                        break
                    size = struct.unpack(">Q", extended)[0]
                    header_size = 16
                elif size == 0:
                    size = size_file - offset
                boxes.append(kind.decode("latin1"))
                if size < header_size:
                    break
                offset += size
    except OSError:
        return boxes
    return boxes


def _extract_dts(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        for key in ("dts_time", "start_time", "pts_time"):
            if key in value and value[key] is not None:
                try:
                    return float(value[key])
                except (TypeError, ValueError):
                    return None
        return None
    for name in ("dts_time", "start_time", "pts_time"):
        found = getattr(value, name, None)
        if found is not None:
            try:
                return float(found)
            except (TypeError, ValueError):
                return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _path_field(paths: Any, name: str) -> Path:
    if isinstance(paths, Mapping):
        return Path(paths[name])
    return Path(getattr(paths, name))


class TranscodeService:
    """Plan, render, and verify delivery variants for one asset."""

    def __init__(
        self,
        db,
        settings: LibrarySettings | None = None,
        caps: MediaCapabilities | None = None,
        *,
        paths: LibraryPaths | None = None,
        probe_fn: Callable[[Path], Any] | None = None,
        runner: Runner | None = None,
    ) -> None:
        self.settings = settings or library_settings()
        self.caps = caps or detect_capabilities()
        self.paths = paths or LibraryPaths(self.settings.root)
        self.probe_fn = probe_fn
        self.runner = runner
        self.variants = MediaVariantRepo(db)
        self.assets = AssetRepo(db)
        self.chapters = ChapterRepo(db)

    # -- planning -----------------------------------------------------------

    def plan(
        self,
        asset: Any,
        source_path: str | Path,
        chapters: Any,
        settings: LibrarySettings | None = None,
        caps: MediaCapabilities | None = None,
    ) -> TranscodePlan:
        del caps  # capability differences do not change the artifact identity
        settings = settings or self.settings
        asset_id = _asset_id(asset)
        root = LibraryPaths(settings.root).managed_path(f"derived/{asset_id}")
        normalised = _normalise_chapters(chapters)
        source = Path(source_path).expanduser()
        payload = {
            "spec": TRANSCODE_SPEC,
            "source": str(source),
            "chapters": normalised,
        }
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:32]
        return TranscodePlan(
            asset_id=asset_id,
            source_path=source,
            root_dir=root,
            m4b_path=root / "book.m4b",
            hls_dir=root / "hls",
            playlist_path=root / "hls" / "index.m3u8",
            chapters_path=root / "book.chapters.txt",
            params_hash=digest,
            chapters=normalised,
        )

    # -- argv construction --------------------------------------------------

    def _ffmpeg(self) -> str:
        return (self.caps.ffmpeg_path if self.caps else None) or "ffmpeg"

    def _render_filter(self, measured: Mapping[str, Any] | None) -> str:
        parts = [AUDIO_FILTER]
        used = False
        for source_key, target_key in _MEASURED_KEYS:
            value = (measured or {}).get(source_key)
            if value is None or str(value).strip() == "":
                continue
            parts.append(f"{target_key}={value}")
            used = True
        if used:
            parts.append("print_format=summary")
        return ":".join(parts)

    def measure_argv(self, src: str | Path) -> list[str]:
        return [
            self._ffmpeg(),
            "-hide_banner",
            "-nostats",
            "-i",
            str(src),
            "-map",
            "0:a:0",
            "-af",
            (
                "aformat=channel_layouts=mono,"
                "loudnorm=I=-18:LRA=11:TP=-3:print_format=json"
            ),
            "-f",
            "null",
            "-",
        ]

    def build_m4b_argv(
        self,
        src: str | Path,
        out: str | Path,
        chapters: Any,
        cover: str | Path | None = None,
        *,
        measured: Mapping[str, Any] | None = None,
    ) -> list[str]:
        """Build the pass-2 M4B command from pass-1 loudnorm measurements."""
        out_path = Path(out)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        argv = [
            self._ffmpeg(),
            "-y",
            "-hide_banner",
            "-nostats",
            "-v",
            "error",
            "-i",
            str(src),
        ]

        next_input = 1
        cover_index: int | None = None
        chapters_index: int | None = None
        cover_path = Path(cover) if cover is not None else None
        if cover_path is not None:
            cover_index = next_input
            next_input += 1
            argv.extend(["-i", str(cover_path)])

        chapters_path: Path | None = None
        if chapters:
            if isinstance(chapters, (str, Path)):
                chapters_path = Path(chapters)
            else:
                chapters_path = out_path.with_name(f"{out_path.stem}.chapters.txt")
                chapters_path.write_text(
                    "\n".join(_chapter_lines(_normalise_chapters(chapters))) + "\n",
                    encoding="utf-8",
                )
            chapters_index = next_input
            next_input += 1
            argv.extend(["-i", str(chapters_path)])

        argv.extend(["-map", "0:a:0"])
        if cover_index is not None:
            argv.extend(
                [
                    "-map",
                    f"{cover_index}:v:0",
                    "-c:v",
                    "copy",
                    "-disposition:v:0",
                    "attached_pic",
                ]
            )
        argv.extend(["-map_metadata", "0"])
        if chapters_index is not None:
            argv.extend(["-map_chapters", str(chapters_index)])

        argv.extend(
            [
                "-af",
                self._render_filter(measured),
                "-ar",
                "44100",
                "-ac",
                "1",
                "-c:a",
                "aac",
                "-profile:a",
                "aac_low",
                "-b:a",
                "64k",
                "-f",
                "ipod",
                "-brand",
                "M4B",
                "-movflags",
                "+faststart",
                str(out_path),
            ]
        )
        return argv

    #: Backwards-friendly alias for the pass-2 command builder.
    render_argv = build_m4b_argv

    def build_hls_argv(self, m4b: str | Path, outdir: str | Path) -> list[str]:
        hls = Path(outdir)
        return [
            self._ffmpeg(),
            "-y",
            "-hide_banner",
            "-nostats",
            "-v",
            "error",
            "-i",
            str(m4b),
            "-map",
            "0:a:0",
            "-c:a",
            "copy",
            "-f",
            "hls",
            "-hls_time",
            "10",
            "-hls_playlist_type",
            "vod",
            "-hls_segment_type",
            "fmp4",
            "-hls_fmp4_init_filename",
            "init.mp4",
            "-hls_segment_filename",
            str(hls / "seg_%04d.m4s"),
            "-hls_flags",
            "independent_segments+temp_file",
            "-avoid_negative_ts",
            "make_zero",
            str(hls / "index.m3u8"),
        ]

    # -- verification -------------------------------------------------------

    def verify_plan(self, paths: Any, probe_fn: Callable[[Path], Any]) -> None:
        """Raise :class:`TranscodeVerificationError` if artifacts are invalid."""
        issues: list[str] = []
        playlist = _path_field(paths, "playlist_path")
        m4b = _path_field(paths, "m4b_path")

        segments: list[str] = []
        if not playlist.is_file():
            issues.append(f"playlist is missing: {playlist}")
        else:
            text = playlist.read_text(encoding="utf-8", errors="replace")
            if "#EXT-X-MAP" not in text:
                issues.append("playlist has no EXT-X-MAP init segment")
            if "#EXT-X-ENDLIST" not in text:
                issues.append("playlist has no EXT-X-ENDLIST")
            for line in text.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                segments.append(line)

        if not segments:
            issues.append("playlist has no media segments")
        else:
            first = Path(segments[0])
            if not first.is_absolute():
                first = playlist.parent / first
            if not first.is_file():
                issues.append(f"first segment is missing: {first}")
            else:
                dts = _extract_dts(probe_fn(first))
                if dts is None:
                    issues.append("could not probe the first segment dts_time")
                elif abs(dts) > 1e-6:
                    issues.append(
                        f"first segment dts_time must be 0 (got {dts:.6f})"
                    )

        if not m4b.is_file():
            issues.append(f"M4B is missing: {m4b}")
        else:
            boxes = _top_level_boxes(m4b)
            if "moov" not in boxes:
                issues.append("M4B has no moov box")
            elif "mdat" not in boxes:
                issues.append("M4B has no mdat box")
            elif boxes.index("moov") > boxes.index("mdat"):
                issues.append("M4B moov box must come before mdat (+faststart)")

        if issues:
            raise TranscodeVerificationError("; ".join(issues))

    def _ffprobe_dts(self, path: Path) -> float | None:
        ffprobe = self.caps.ffprobe_path if self.caps else None
        if not ffprobe:
            return None
        target = path
        temporary: Path | None = None
        init = path.parent / "init.mp4"
        # A bare fMP4 media segment has no moov; prepend the init segment so
        # ffprobe can resolve the track timescale and report packet timestamps.
        if init.is_file() and init.resolve() != path.resolve():
            try:
                with tempfile.NamedTemporaryFile(
                    prefix="potaeto-seg-", suffix=".mp4", delete=False
                ) as handle:
                    handle.write(init.read_bytes())
                    handle.write(path.read_bytes())
                    temporary = Path(handle.name)
                target = temporary
            except OSError:
                target = path
        try:
            completed = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-select_streams",
                    "a:0",
                    "-show_entries",
                    "packet=dts_time",
                    "-of",
                    "csv=p=0",
                    str(target),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink()
                except OSError:
                    pass
        for line in (completed.stdout or "").splitlines():
            value = line.strip().rstrip(",")
            if not value or value.upper() == "N/A":
                continue
            try:
                return float(value)
            except ValueError:
                continue
        return None

    def _probe_for_verify(self, path: Path) -> Any:
        return self.probe_fn(path) if self.probe_fn is not None else self._ffprobe_dts(path)

    # -- rendering ----------------------------------------------------------

    def _make_runner(self, ffmpeg: str) -> Runner:
        def run(argv: Sequence[str]) -> subprocess.CompletedProcess:
            command = [str(part) for part in argv]
            if command:
                command[0] = ffmpeg
            return subprocess.run(command, capture_output=True, text=True, check=False)

        return run

    def _run(self, runner: Runner, argv: Sequence[str]) -> Any:
        try:
            result = runner(argv)
        except FileNotFoundError as exc:
            raise TranscodeBlocked("ffmpeg is not available") from exc
        if result is None:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        returncode = getattr(result, "returncode", 0)
        if returncode not in (0, None):
            stderr = getattr(result, "stderr", "") or ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", "replace")
            detail = str(stderr).strip().splitlines()
            tail = detail[-1] if detail else "no stderr"
            raise TranscodeError(f"ffmpeg exited {returncode}: {tail[:500]}")
        return result

    def _relative(self, path: Path) -> str:
        try:
            return self.paths.relative(path)
        except ValueError:
            return str(path)

    def _duration_ms(self, plan: TranscodePlan) -> int:
        total = 0.0
        for chapter in plan.chapters:
            start = float(chapter.get("start_seconds") or 0.0)
            end = chapter.get("end_seconds")
            if end is not None:
                total += max(0.0, float(end) - start)
        return round(total * 1000)

    def _record_variants(self, plan: TranscodePlan) -> None:
        duration_ms = self._duration_ms(plan)
        m4b_bytes = plan.m4b_path.stat().st_size if plan.m4b_path.is_file() else 0
        hls_bytes = (
            sum(
                item.stat().st_size
                for item in plan.hls_dir.rglob("*")
                if item.is_file()
            )
            if plan.hls_dir.is_dir()
            else 0
        )
        self.variants.upsert(
            plan.asset_id,
            "m4b",
            self._relative(plan.m4b_path),
            "ready",
            m4b_bytes,
            duration_ms,
            plan.params_hash,
        )
        self.variants.upsert(
            plan.asset_id,
            "hls",
            self._relative(plan.playlist_path),
            "ready",
            hls_bytes,
            duration_ms,
            plan.params_hash,
        )

    def render(
        self,
        asset: Any,
        source_path: str | Path,
        chapters: Any,
        runner: Runner | None = None,
    ) -> TranscodePlan | None:
        """Render both artifacts and record variants.

        Returns ``None`` when ffmpeg is unavailable; the active transcode job
        is marked ``blocked`` first so the queue does not spin.
        """
        asset_id = _asset_id(asset)
        plan = self.plan(asset_id, source_path, chapters)

        active_runner = runner if runner is not None else self.runner
        if active_runner is None:
            ffmpeg = self.caps.ffmpeg_path if self.caps else None
            if not ffmpeg:
                self.variants.fail_active_for_asset(
                    asset_id, "ffmpeg is not available", blocked=True
                )
                return None
            active_runner = self._make_runner(ffmpeg)

        plan.root_dir.mkdir(parents=True, exist_ok=True)
        plan.hls_dir.mkdir(parents=True, exist_ok=True)

        try:
            measured_result = self._run(
                active_runner, self.measure_argv(plan.source_path)
            )
            measured = parse_loudnorm(getattr(measured_result, "stderr", None))

            self._run(
                active_runner,
                self.build_m4b_argv(
                    plan.source_path,
                    plan.m4b_path,
                    plan.chapters,
                    measured=measured,
                ),
            )
            self._run(
                active_runner,
                self.build_hls_argv(plan.m4b_path, plan.hls_dir),
            )
            self.verify_plan(plan, self._probe_for_verify)
            self._record_variants(plan)
        except TranscodeBlocked:
            self.variants.fail_active_for_asset(
                asset_id, "ffmpeg is not available", blocked=True
            )
            return None
        return plan


class TranscodeWorker:
    """Lease-based worker that drains ``transcode_jobs`` one row at a time."""

    def __init__(
        self,
        db,
        settings: LibrarySettings | None = None,
        caps: MediaCapabilities | None = None,
        *,
        service: TranscodeService | None = None,
        paths: LibraryPaths | None = None,
        probe_fn: Callable[[Path], Any] | None = None,
        runner: Runner | None = None,
        lease_owner: str | None = None,
        lease_seconds: int = 900,
    ) -> None:
        self.settings = settings or library_settings()
        self.caps = caps or detect_capabilities()
        self.service = service or TranscodeService(
            db,
            self.settings,
            self.caps,
            paths=paths,
            probe_fn=probe_fn,
            runner=runner,
        )
        self.repo = MediaVariantRepo(db)
        self.runner = runner
        self.lease_owner = lease_owner or f"transcode-{os.getpid()}"
        self.lease_seconds = lease_seconds

    def run_once(self) -> int:
        job = self.repo.claim_next(
            self.lease_owner, lease_seconds=self.lease_seconds
        )
        if job is None:
            return 0
        job_id = str(job["id"])
        asset_id = str(job["asset_id"])
        try:
            asset = self.service.assets.get(asset_id)
            if asset is None:
                raise TranscodeError(f"asset {asset_id!r} not found")
            source = self._source_path(asset)
            if not source.is_file():
                raise TranscodeError(f"source file is missing: {source}")
            chapters = self._chapters(asset)
            plan = self.service.render(
                asset, source, chapters, runner=self.runner
            )
            if plan is None:
                # render() already marked every active job for this asset blocked.
                return 1
            self.repo.finish(job_id)
        except TranscodeBlocked as exc:
            self.repo.fail(job_id, str(exc), blocked=True)
        except Exception as exc:  # noqa: BLE001 - surfaced on the job row
            self.repo.fail(job_id, str(exc) or exc.__class__.__name__)
        return 1

    def run_forever(
        self, stop: threading.Event | None = None, *, poll_seconds: float = 5.0
    ) -> None:
        while stop is None or not stop.is_set():
            if self.run_once() == 0:
                time.sleep(poll_seconds)

    def _source_path(self, asset: Any) -> Path:
        ref = str(_value(asset, "source_ref"))
        path = Path(ref).expanduser()
        if path.is_absolute():
            return path
        return self.service.paths.managed_path(ref)

    def _chapters(self, asset: Any) -> list[dict[str, Any]]:
        recording_id = _value(asset, "recording_id")
        if not recording_id:
            return []
        return [
            {
                "title": row["title"],
                "start_seconds": row["start_seconds"],
                "end_seconds": row["end_seconds"],
            }
            for row in self.service.chapters.list_for_recording(recording_id)
        ]
