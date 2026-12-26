"""Nightly YouTube offload, local pruning and YouTube tombstones (spec §8.2/§8.3).

Duck-typed seams (Task 1 supplies the real ones at merge):

* ``repo``: ``offload_candidates()``, ``mark_offloaded(entry_id, video_id)``,
  ``pending_tombstones()``, ``mark_tombstone_done(id)``. Entry dicts carry
  ``id, captured_at, duration_sec, state, offloaded_at,
  backup_verified_at, youtube_video_id``.
* ``paths``: a ``Path``/``str`` root, a mapping, or an object with a
  ``root`` attribute (``JournalPaths``). Optional duck methods used when
  present: ``entry_video_dir(entry_id, captured_at)``, ``audio_path(entry_id)``.
  Default layout under the root: ``videos/YYYY/MM/<entry_id>/``.

Invariants: ``privacyStatus="private"`` is set explicitly on every insert;
an entry is marked offloaded only after verify (processed + private +
duration match); local files are never deleted by ``drain``.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

#: Pruning trigger/target (spec §8.2; mirrors Task 1 constants).
OFFLOAD_TRIGGER_BYTES = 180 * 1024**3
OFFLOAD_TRIGGER_FS_FRACTION = 0.70
OFFLOAD_TARGET_FS_FRACTION = 0.65
OFFLOAD_KEEP_MONTHS = 12

DEFAULT_MAX_BYTES_PER_RUN = 1024**3  # 1 GiB/night pace cap (~150 MB/day needs minutes)

#: Processing poll for the drain (mirrors the smoke tool's cadence):
#: YouTube reports `uploaded` until async transcoding finishes, so a
#: single immediate verify marks nothing and loses the video id.
POLL_TIMEOUT_SEC = 180
POLL_INTERVAL_SEC = 10

_VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".m4v", ".avi"}
_MERGED_STEMS = {"complete", "merged", "entry", "video"}


class OffloadError(RuntimeError):
    """An offload step failed verification; the entry stays queued."""


class YtClient(Protocol):
    def upload_private(self, path: Path, title: str) -> str: ...

    def verify(self, video_id: str) -> dict: ...

    def delete(self, video_id: str) -> None: ...


# ------------------------------------------------------------------ config

_ENV_NAMES = {
    "journal_yt_client_id": "POTAETO_JOURNAL_YT_CLIENT_ID",
    "journal_yt_client_secret": "POTAETO_JOURNAL_YT_CLIENT_SECRET",
    "journal_yt_refresh_token": "POTAETO_JOURNAL_YT_REFRESH_TOKEN",
    "journal_backup_bucket": "POTAETO_JOURNAL_BACKUP_BUCKET",
    "journal_backup_endpoint_url": "POTAETO_JOURNAL_BACKUP_ENDPOINT_URL",
    "journal_backup_region": "POTAETO_JOURNAL_BACKUP_REGION",
    "journal_backup_access_key_id": "POTAETO_JOURNAL_BACKUP_ACCESS_KEY_ID",
    "journal_backup_secret_access_key": "POTAETO_JOURNAL_BACKUP_SECRET_ACCESS_KEY",
    "journal_backup_key_file": "POTAETO_JOURNAL_BACKUP_KEY_FILE",
}


@dataclass(frozen=True)
class JournalConfig:
    """Journal offload/backup settings (placeholders only in code/docs)."""

    journal_yt_client_id: str = ""
    journal_yt_client_secret: str = ""
    journal_yt_refresh_token: str = ""
    journal_backup_bucket: str = ""
    journal_backup_endpoint_url: str = ""
    journal_backup_region: str = ""
    journal_backup_access_key_id: str = ""
    journal_backup_secret_access_key: str = ""
    journal_backup_key_file: str = ""

    @property
    def yt_configured(self) -> bool:
        return bool(self.journal_yt_client_id and self.journal_yt_client_secret
                    and self.journal_yt_refresh_token)

    @property
    def backup_configured(self) -> bool:
        return bool(self.journal_backup_bucket and self.journal_backup_key_file)


def journal_config(source=None) -> JournalConfig:
    """Read journal config from a settings-like object/dict, else env/AppSettings.

    Tests pass fakes (dict or attribute object); production passes ``None``
    and gets ``app.config.get_settings()`` fields (Task 1) with
    ``POTAETO_JOURNAL_*`` env as fallback/override layer underneath.
    """
    values: dict[str, str] = {}
    for field, env in _ENV_NAMES.items():
        values[field] = os.environ.get(env, "").strip()
    if source is None:
        try:
            from app.config import get_settings

            source = get_settings()
        except Exception:  # noqa: BLE001 - config unavailable in isolated tests: env only
            source = None
    if isinstance(source, Mapping):
        env_by_field = _ENV_NAMES
        for field in _ENV_NAMES:
            raw = source.get(field, source.get(env_by_field[field], ""))
            if raw:
                values[field] = str(raw).strip()
    elif source is not None:
        for field in _ENV_NAMES:
            raw = getattr(source, field, "")
            if raw:
                values[field] = str(raw).strip()
    return JournalConfig(**values)


# ------------------------------------------------------------------ paths

def _as_dict(value) -> dict:
    if isinstance(value, Mapping):
        return dict(value)
    if hasattr(value, "_asdict"):
        return dict(value._asdict())
    if hasattr(value, "__dict__"):
        return dict(vars(value))
    return {}


def _root(paths) -> Path:
    if isinstance(paths, (str, Path)):
        return Path(paths).expanduser()
    if isinstance(paths, Mapping):
        for key in ("root", "journal_root", "journal_dir", "base_dir", "data_dir", "dir", "path"):
            if paths.get(key):
                return Path(str(paths[key])).expanduser()
        return Path("data") / "journal"
    for attr in ("root", "journal_root", "journal_dir", "base_dir", "data_dir"):
        value = getattr(paths, attr, None)
        if value:
            return Path(value).expanduser()
    return Path("data") / "journal"


def _subdir(paths, names: tuple[str, ...], default: str) -> Path:
    root = _root(paths)
    if isinstance(paths, Mapping):
        for name in names:
            if paths.get(name):
                return Path(str(paths[name])).expanduser()
    else:
        for name in names:
            value = getattr(paths, name, None)
            if value and not callable(value):
                return Path(value).expanduser()
    return root / default


def _videos_dir(paths) -> Path:
    return _subdir(paths, ("videos_dir", "video_dir", "videos"), "videos")


def _staging_dir(paths) -> Path:
    return _subdir(paths, ("staging_dir", "backup_staging_dir", "tmp_dir", "staging"),
                   str(Path("backup-staging")))


def _parse_captured(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, (int, float)):
        stamp = float(value)
        if stamp > 1e12:  # milliseconds
            stamp /= 1000.0
        try:
            return datetime.fromtimestamp(stamp, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _capture_title(entry: Mapping) -> str:
    """YouTube title: capture date only (never transcript text)."""
    parsed = _parse_captured(entry.get("captured_at"))
    if parsed is not None:
        return parsed.date().isoformat()
    return "Journal entry"


def _entry_video_dir(paths, entry: Mapping) -> Path:
    entry_id = str(entry.get("id", ""))
    method = getattr(paths, "entry_video_dir", None) if not isinstance(paths, Mapping) else None
    if callable(method):
        for args in ((entry_id, entry.get("captured_at")), (entry_id, _parse_captured(entry.get("captured_at"))), (entry_id,)):
            try:
                return Path(method(*args))
            except TypeError:
                continue
    videos = _videos_dir(paths)
    parsed = _parse_captured(entry.get("captured_at"))
    dated = videos / f"{parsed.year:04d}" / f"{parsed.month:02d}" / entry_id if parsed else None
    plain = videos / entry_id
    if dated is not None and dated.exists():
        return dated
    if plain.exists():
        return plain
    return dated if dated is not None else plain


def _segment_files(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir()
                  if p.is_file() and not p.name.endswith(".part") and not p.name.startswith("."))


def _explicit_path(paths, entry: Mapping, keys: tuple[str, ...]) -> Path | None:
    root = _root(paths)
    for key in keys:
        raw = entry.get(key)
        if not raw:
            continue
        candidate = Path(str(raw)).expanduser()
        if not candidate.is_absolute():
            managed = getattr(paths, "managed_path", None)
            if callable(managed):
                try:
                    candidate = Path(managed(str(raw)))
                except Exception:  # noqa: BLE001 - fall back to root-relative join
                    candidate = root / candidate
            else:
                candidate = root / candidate
        return candidate
    return None


def _ffmpeg_path() -> str | None:
    override = os.getenv("POTAETO_FFMPEG_PATH", "").strip()
    if override:
        found = shutil.which(override)
        if found:
            return found
        candidate = Path(override).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in (Path("/opt/potaeto/bin/ffmpeg"),):
        if candidate.exists():
            return str(candidate)
    try:  # Task 3 media helper, once merged
        from app.modules.journal.media import ffmpeg_path

        resolved = ffmpeg_path()
    except Exception:  # noqa: BLE001 - Task 3 media helper may not be merged yet
        return None
    # The helper falls back to bare "ffmpeg" when nothing is installed;
    # only return its result when it actually resolves/exists, or the
    # unavailable guard in callers is defeated.
    if not resolved:
        return None
    found = shutil.which(resolved)
    if found:
        return found
    candidate = Path(resolved).expanduser()
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def _ffprobe_path(ffmpeg: str) -> str | None:
    """Resolve ffprobe reusing the existing discovery chains.

    Order: `POTAETO_FFPROBE_PATH` env override (the library
    capabilities env name), the sibling of the resolved ffmpeg
    (service bin dir, e.g. `~/potaeto/bin/ffprobe` next to the
    ffmpeg `_ffmpeg_path` found there), `shutil.which`, then the
    home/`/opt` service-bin candidates `_ffmpeg_path` knows.
    """
    override = os.getenv("POTAETO_FFPROBE_PATH", "").strip()
    candidates: list[str] = []
    if override:
        candidates.append(override)
    if ffmpeg:
        candidates.append(str(Path(ffmpeg).with_name("ffprobe")))
    found = shutil.which("ffprobe")
    if found:
        candidates.append(found)
    candidates.append(str(Path.home() / "potaeto" / "bin" / "ffprobe"))
    candidates.append("/opt/potaeto/bin/ffprobe")
    for candidate in candidates:
        if not candidate:
            continue
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
        path = Path(candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def _segment_has_video(ffmpeg: str, segment: Path) -> bool:
    """True when the (first) segment carries a video stream.

    Segments are uniform per session, so probing the first decides for
    all. Any detection failure (no ffprobe, probe error, bad output)
    raises `OffloadError` — the entry stays queued rather than
    silently uploading a truncated concat.
    """
    import json

    ffprobe = _ffprobe_path(ffmpeg)
    if not ffprobe:
        raise OffloadError(
            "ffprobe unavailable to probe segment streams for upload"
        )
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "quiet", "-print_format", "json",
             "-show_streams", str(segment)],
            capture_output=True, text=True, timeout=120, check=False,
        )
    except Exception as exc:  # detection failure: fail closed
        raise OffloadError(
            f"ffprobe failed to probe segment streams: {exc}"
        ) from exc
    if proc.returncode != 0:
        raise OffloadError(
            "ffprobe failed to probe segment streams: "
            f"{(proc.stderr or '')[-500:]}"
        )
    try:
        streams = json.loads(proc.stdout or "{}").get("streams") or []
    except (TypeError, ValueError) as exc:
        raise OffloadError(
            f"ffprobe failed to probe segment streams: bad output: {exc}"
        ) from exc
    return any(
        isinstance(stream, Mapping) and stream.get("codec_type") == "video"
        for stream in streams
    )


def _remux_segment(ffmpeg: str, segment: Path, stage_out: Path) -> None:
    """Stage-1: remux one WebM segment to mp4 (stream copy).

    The remux rewrites the container, so packet timestamps (which span
    the real ~30s despite the bogus 0.001s WebM header) become correct
    mp4 durations (~30.03s, proven on the deploy host). On copy
    failure, retry this segment only with a re-encode whose codec args
    match the streams ffprobe reports for it; detection failure there
    raises `OffloadError` via `_segment_has_video`.
    """
    proc = subprocess.run(
        [ffmpeg, "-y", "-i", str(segment), "-c", "copy", str(stage_out)],
        capture_output=True, text=True, timeout=3600, check=False,
    )
    if proc.returncode == 0 and stage_out.exists():
        return
    encode_args: list[str] = []
    if _segment_has_video(ffmpeg, segment):
        encode_args += [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p",
        ]
    encode_args += ["-c:a", "aac", "-b:a", "96k"]
    retry = subprocess.run(
        [ffmpeg, "-y", "-i", str(segment), *encode_args, str(stage_out)],
        capture_output=True, text=True, timeout=3600, check=False,
    )
    if retry.returncode != 0 or not stage_out.exists():
        raise OffloadError(
            f"ffmpeg segment remux failed: {(retry.stderr or proc.stderr or '')[-500:]}"
        )


def _concat_segments(files: list[Path], dest: Path) -> Path:
    """Two-stage concat proven on the deploy host for MediaRecorder WebMs.

    Stage 1 remuxes each segment to mp4 (`-c copy`, durations become
    correct), stage 2 runs the concat demuxer with `-c copy` over the
    mp4s (3 real segments → 90.083s). Both earlier approaches failed
    live: the demuxer over raw WebMs collapses onto ~31s (bogus
    ~0.001s container headers), and the concat filter failed to
    configure output pads on ≥8 segments (avg_frame_rate mismatches).
    Audio-only segments take the same two-stage path (no lavfi video
    invention here). Output forced to `.mp4`; temp dir cleaned in all
    outcomes; `OffloadError` (stderr tail) on any ffmpeg failure so
    the entry stays queued. Monkeypatched in tests.
    """
    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        raise OffloadError("ffmpeg unavailable to concat entry segments for upload")
    if not files:
        raise OffloadError("no segments to concat for upload")
    out = dest if dest.suffix.lower() == ".mp4" else dest.with_suffix(".mp4")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="journal-concat-") as tmp:
        stage_dir = Path(tmp)
        stage_files: list[Path] = []
        for index, segment in enumerate(files):
            stage_out = stage_dir / f"seg-{index:03d}.mp4"
            _remux_segment(ffmpeg, segment, stage_out)
            stage_files.append(stage_out)
        list_file = stage_dir / "concat.txt"
        list_file.write_text(
            "".join(f"file '{p.resolve()}'\n" for p in stage_files),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
             "-c", "copy", str(out)],
            capture_output=True, text=True, timeout=3600, check=False,
        )
        if proc.returncode != 0 or not out.exists():
            raise OffloadError(f"ffmpeg concat failed: {proc.stderr[-500:]}")
    return out


def _resolve_upload_source(paths, entry: Mapping) -> tuple[Path, bool]:
    """Return (upload file, generated?) Prefer a merged/complete file."""
    explicit = _explicit_path(paths, entry, ("video_path", "merged_video_path", "media_path", "file_path", "path"))
    if explicit is not None:
        if not explicit.is_file():
            raise OffloadError(f"entry video file missing: {explicit}")
        return explicit, False
    folder = _entry_video_dir(paths, entry)
    files = _segment_files(folder)
    if not files:
        raise OffloadError(f"no local video files for entry {entry.get('id')}")
    entry_id = str(entry.get("id", "entry"))
    for path in files:
        if path.suffix.lower() in _VIDEO_EXTS and (path.stem in _MERGED_STEMS or path.stem == entry_id):
            return path, False
    if len(files) == 1:
        return files[0], False
    suffix = files[0].suffix if files[0].suffix.lower() in _VIDEO_EXTS else ".mp4"
    dest = _staging_dir(paths) / entry_id / f"merged{suffix}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    return _concat_segments(files, dest), True


def _get_entry(repo, entry_id, user_id=None):
    """Duck-typed get_entry: entries attr, then get_entry/get variants."""
    entries = getattr(repo, "entries", None)
    if isinstance(entries, Mapping) and entry_id in entries:
        return _as_dict(entries[entry_id])
    if isinstance(entries, (list, tuple)):
        for row in entries:
            data = _as_dict(row)
            if str(data.get("id")) == str(entry_id):
                return data
    for name in ("get_entry", "get"):
        method = getattr(repo, name, None)
        if not callable(method):
            continue
        for args in ((entry_id,), (user_id, entry_id), (None, entry_id)):
            try:
                result = method(*args)
            except TypeError:
                continue
            if result:
                return _as_dict(result)
    return None


# ------------------------------------------------------------------ Google client

_DURATION_RE = re.compile(
    r"P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<mins>\d+)M)?(?:(?P<secs>[\d.]+)S)?)?"
)


def _parse_iso8601_duration(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = _DURATION_RE.fullmatch(str(value).strip())
    if not match:
        return None
    parts = {k: float(v or 0) for k, v in match.groupdict().items()}
    return parts["days"] * 86400 + parts["hours"] * 3600 + parts["mins"] * 60 + parts["secs"]


def _media_body(path: Path) -> tuple[Any, Any]:
    """Build the resumable-upload media body for ``path``.

    Returns ``(media, file_handle_to_close_or_None)``. Current
    google-api-python-client (verified 2.204.1 on the deploy host)
    made ``MediaUpload`` a zero-arg base/deprecated alias —
    ``MediaUpload() takes no arguments`` — so resumable uploads go
    through ``MediaIoBaseUpload(fileobj, mimetype, resumable=True)``
    with the handle kept open by the caller. The legacy
    ``MediaUpload(str(path), …)`` construction is kept only for
    older libraries without ``MediaIoBaseUpload``. With no library
    installed at all, fall back to the path string the injected fake
    services in tests expect.
    """
    import mimetypes

    mimetype = mimetypes.guess_type(str(path))[0] or "video/webm"
    try:
        from googleapiclient.http import MediaIoBaseUpload
    except ImportError:
        try:
            from googleapiclient.http import MediaUpload
        except ImportError:
            return str(path), None  # injected fake service in tests
        return (
            MediaUpload(str(path), mimetype=mimetype, resumable=True),
            None,
        )
    file_handle = Path(path).open("rb")  # noqa: SIM115 - returned to caller, closed there
    try:
        return (
            MediaIoBaseUpload(file_handle, mimetype=mimetype, resumable=True),
            file_handle,
        )
    except Exception:
        file_handle.close()
        raise


class GoogleYtClient:
    """Real YouTube Data API v3 client (lazy: no import at construction)."""

    def __init__(self, client_id: str, client_secret: str, refresh_token: str, *, service=None):
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self._service = service

    def _yt(self):
        if self._service is None:
            try:
                from google.oauth2.credentials import Credentials
                from googleapiclient.discovery import build
            except ImportError as exc:
                raise RuntimeError(
                    "google-api-python-client is not installed; run modules/journal/docs/setup.md"
                ) from exc
            credentials = Credentials(
                token=None,
                refresh_token=self._refresh_token,
                token_uri="https://oauth2.googleapis.com/token",
                client_id=self._client_id,
                client_secret=self._client_secret,
            )
            self._service = build("youtube", "v3", credentials=credentials, cache_discovery=False)
        return self._service

    def upload_private(self, path: Path, title: str) -> str:
        path = Path(path)
        media, file_handle = _media_body(path)
        body = {
            "snippet": {"title": title, "description": "", "categoryId": "22"},
            # privacyStatus must be explicit on every insert (spec §8.2).
            "status": {"privacyStatus": "private"},
        }
        try:
            request = self._yt().videos().insert(part="snippet,status", body=body, media_body=media)
            response = None
            if hasattr(request, "next_chunk"):
                for _ in range(100000):
                    _status, response = request.next_chunk()
                    if response:
                        break
            else:
                response = request.execute()
            video_id = (response or {}).get("id")
            if not video_id:
                raise OffloadError("YouTube insert returned no video id")
            return str(video_id)
        finally:
            if file_handle is not None:
                file_handle.close()

    def verify(self, video_id: str) -> dict:
        response = self._yt().videos().list(part="status,contentDetails", id=video_id).execute()
        items = (response or {}).get("items") or []
        if not items:
            return {"status": "not_found", "privacy": None, "duration_sec": None}
        item = items[0]
        status = item.get("status") or {}
        details = item.get("contentDetails") or {}
        return {
            "status": status.get("uploadStatus", ""),
            "privacy": status.get("privacyStatus"),
            "duration_sec": _parse_iso8601_duration(details.get("duration")),
        }

    def delete(self, video_id: str) -> None:
        self._yt().videos().delete(id=video_id).execute()


# ------------------------------------------------------------------ drain

def _check_verified(info: Mapping, entry: Mapping) -> None:
    status = str(info.get("status") or info.get("uploadStatus") or "").lower()
    privacy = str(info.get("privacy") or info.get("privacyStatus") or "").lower()
    if status != "processed":
        raise OffloadError(f"verify failed: status={status or 'unknown'}")
    if privacy != "private":
        raise OffloadError(f"verify failed: privacy={privacy or 'unknown'} (must be private)")
    expected_raw = entry.get("duration_sec")
    if not expected_raw:
        # No trustworthy expected duration: never mark offloaded unverified.
        raise OffloadError("verify failed: entry has no duration_sec to match against")
    expected = float(expected_raw)
    actual = info.get("duration_sec")
    if actual is None:
        raise OffloadError("verify failed: no duration reported")
    tolerance = max(2.0, 0.05 * expected)
    if abs(float(actual) - expected) > tolerance:
        raise OffloadError(
            f"verify failed: duration {actual}s != entry {expected}s")


def _poll_until_processed(
    yt: YtClient,
    video_id: str,
    entry: Mapping,
    *,
    timeout_sec: float = POLL_TIMEOUT_SEC,
    interval_sec: float = POLL_INTERVAL_SEC,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict:
    """Poll `verify` until processed, then run the full `_check_verified`.

    Same semantics as the smoke tool's poll: a present non-private
    privacy fails fast at any status; on timeout raises `OffloadError`
    carrying the last status/privacy/duration. The caller persists the
    video id before polling, so a timeout here leaves the entry queued
    with its id recorded for the next drain's verify-only path.
    """
    started = monotonic()
    while True:
        info = yt.verify(video_id) or {}
        status = str(info.get("status") or info.get("uploadStatus") or "").lower()
        privacy = str(info.get("privacy") or info.get("privacyStatus") or "").lower()
        if privacy and privacy != "private":
            raise OffloadError(
                f"verify failed: privacy={privacy} (must be private)"
            )
        if status == "processed":
            _check_verified(info, entry)
            return info
        if monotonic() - started >= timeout_sec:
            raise OffloadError(
                f"verify failed: not processed within {timeout_sec}s "
                f"(last status={status or 'unknown'}, "
                f"privacy={privacy or 'unknown'}, "
                f"duration_sec={info.get('duration_sec')!r}): {info!r}"
            )
        sleep(interval_sec)


def drain(
    repo,
    paths,
    yt: YtClient,
    *,
    max_bytes_per_run: int = DEFAULT_MAX_BYTES_PER_RUN,
    poll_timeout_sec: float = POLL_TIMEOUT_SEC,
    poll_interval_sec: float = POLL_INTERVAL_SEC,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict:
    """Upload oldest-first; mark offloaded only after verify passes.

    Persist-then-poll: a fresh upload's video id is recorded
    (`set_youtube_video_id`) immediately after insert, before polling
    processing — a crash/timeout then resumes verify-only on the next
    drain instead of re-uploading a duplicate. Entries already
    carrying a video id take that verify-only path directly.
    """
    candidates = [_as_dict(e) for e in repo.offload_candidates()]
    candidates.sort(key=lambda e: _parse_captured(e.get("captured_at")) or datetime.max.replace(tzinfo=UTC))
    uploaded: list[str] = []
    failed: list[str] = []
    errors: list[dict] = []
    uploaded_bytes = 0
    for entry in candidates:
        entry_id = str(entry.get("id", ""))
        source: Path | None = None
        generated = False
        try:
            existing_video_id = str(entry.get("youtube_video_id") or "")
            if existing_video_id:
                _poll_until_processed(
                    yt, existing_video_id, entry,
                    timeout_sec=poll_timeout_sec,
                    interval_sec=poll_interval_sec,
                    sleep=sleep, monotonic=monotonic,
                )
                repo.mark_offloaded(entry_id, existing_video_id)
                uploaded.append(entry_id)
                continue
            source, generated = _resolve_upload_source(paths, entry)
            size = source.stat().st_size
            if uploaded_bytes > 0 and uploaded_bytes + size > max_bytes_per_run:
                break
            raw_id = yt.upload_private(source, _capture_title(entry))
            video_id = str(raw_id.get("id") or raw_id.get("video_id")) if isinstance(raw_id, Mapping) else str(raw_id)
            repo.set_youtube_video_id(entry_id, video_id)
            _poll_until_processed(
                yt, video_id, entry,
                timeout_sec=poll_timeout_sec,
                interval_sec=poll_interval_sec,
                sleep=sleep, monotonic=monotonic,
            )
            repo.mark_offloaded(entry_id, video_id)
            uploaded.append(entry_id)
            uploaded_bytes += size
        except Exception as exc:  # noqa: BLE001 - per-entry isolation: queue holds
            logger.warning("journal offload failed for %s: %s", entry_id, exc)
            failed.append(entry_id)
            errors.append({"entry_id": entry_id, "error": str(exc)})
        finally:
            if generated and source is not None:
                source.unlink(missing_ok=True)
    return {"uploaded": uploaded, "failed": failed, "errors": errors,
            "bytes_uploaded": uploaded_bytes}


# ------------------------------------------------------------------ prune

def should_prune(journal_video_bytes, fs_used_fraction) -> bool:
    """Spec §8.2 trigger: >=180 GiB journal video OR filesystem >=70% used."""
    return bool(
        (journal_video_bytes or 0) >= OFFLOAD_TRIGGER_BYTES
        or (fs_used_fraction or 0) >= OFFLOAD_TRIGGER_FS_FRACTION
    )


def _minus_months(moment: datetime, months: int) -> datetime:
    month_index = (moment.year * 12 + moment.month - 1) - months
    year, month0 = divmod(month_index, 12)
    month = month0 + 1
    days_in_month = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
                     31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]
    return moment.replace(year=year, month=month, day=min(moment.day, days_in_month))


def select_prune_candidates(entries, *, now: datetime | None = None) -> list[dict]:
    """Verified-offloaded, older than the newest 12 months, oldest first."""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    cutoff = _minus_months(moment, OFFLOAD_KEEP_MONTHS)
    picked = []
    for raw in entries:
        entry = _as_dict(raw)
        if not entry.get("offloaded_at"):
            continue
        captured = _parse_captured(entry.get("captured_at"))
        if captured is None or captured >= cutoff:
            continue
        picked.append(entry)
    picked.sort(key=lambda e: _parse_captured(e.get("captured_at")))
    return picked


def _prune_pool_entries(repo) -> list[dict]:
    """Offloaded entries per the Task 1 contract: `offloaded_candidates()`."""
    return [_as_dict(entry) for entry in repo.offloaded_candidates()]


def _entry_video_paths(paths, entry: Mapping) -> list[Path]:
    explicit = _explicit_path(paths, entry, ("video_path", "merged_video_path", "media_path", "file_path", "path"))
    if explicit is not None:
        return [explicit]
    return _segment_files(_entry_video_dir(paths, entry))


def prune_local_videos(repo, paths, *, now: datetime | None = None,
                       fs_used_fraction=None, fs_total_bytes=None,
                       journal_video_bytes=None) -> list[str]:
    """Delete local videos only under §8.2 pressure; files only, oldest first.

    Stops once the projected filesystem fraction falls to <=0.65. DB rows,
    audio and transcripts are untouched.
    """
    root = _root(paths)
    usage = None
    try:
        usage = shutil.disk_usage(root if root.exists() else root.parent)
    except OSError:
        usage = None
    if journal_video_bytes is None:
        videos = _videos_dir(paths)
        journal_video_bytes = (
            sum(p.stat().st_size for p in videos.rglob("*") if p.is_file())
            if videos.is_dir() else 0
        )
    if fs_used_fraction is None:
        fs_used_fraction = (usage.used / usage.total) if usage and usage.total else 0.0
    if not should_prune(journal_video_bytes, fs_used_fraction):
        return []
    total = fs_total_bytes or (usage.total if usage else 0)
    if not total:
        return []  # cannot project the 0.65 target safely
    projected_used = float(fs_used_fraction) * float(total)
    try:
        pool = _prune_pool_entries(repo)
    except Exception as exc:  # noqa: BLE001 - safe direction: prune never deletes blind
        logger.error("journal prune: offloaded_candidates failed, pruning nothing: %s", exc)
        return []
    pruned: list[str] = []
    for entry in select_prune_candidates(pool, now=now):
        if projected_used / float(total) <= OFFLOAD_TARGET_FS_FRACTION:
            break
        files = [p for p in _entry_video_paths(paths, entry) if p.is_file()]
        size = sum(p.stat().st_size for p in files)
        if size == 0:
            continue
        for path in files:
            path.unlink(missing_ok=True)
        try:
            _entry_video_dir(paths, entry).rmdir()
        except OSError:
            pass
        projected_used -= size
        pruned.append(str(entry.get("id", "")))
    return pruned


# ------------------------------------------------------------------ tombstones

def drain_tombstones(repo, yt: YtClient) -> dict:
    """YouTube tombstones: delete, verify gone, only then mark done.

    A tombstone whose entry was deleted before ever offloading has no
    video id and completes immediately — nothing exists to delete.
    """
    done: list[str] = []
    failed: list[str] = []
    errors: list[dict] = []
    for raw in repo.pending_tombstones():
        tombstone = _as_dict(raw)
        if str(tombstone.get("kind") or tombstone.get("type") or "") != "youtube":
            continue
        tid = str(tombstone.get("id") or tombstone.get("tombstone_id") or "")
        entry_id = str(tombstone.get("entry_id") or "")
        video_id = (tombstone.get("youtube_video_id") or tombstone.get("video_id")
                    or tombstone.get("yt_video_id"))
        if not video_id and entry_id:
            entry = _get_entry(repo, entry_id, tombstone.get("user_id"))
            video_id = (entry or {}).get("youtube_video_id")
        try:
            if not video_id:
                # Deleted before ever offloading: nothing exists remotely
                # to delete, so the tombstone completes immediately
                # instead of retrying a permanent absence forever.
                repo.mark_tombstone_done(tid)
                done.append(tid)
                continue
            try:
                yt.delete(str(video_id))
            except Exception as exc:
                if "404" not in str(exc).lower() and "not_found" not in str(exc).lower():
                    raise
            gone = False
            try:
                info = yt.verify(str(video_id)) or {}
                gone = str(info.get("status") or "").lower() in ("not_found", "deleted", "gone")
            except (LookupError, FileNotFoundError):
                gone = True
            except Exception as exc:
                if "404" in str(exc).lower():
                    gone = True
                else:
                    raise
            if not gone:
                raise OffloadError(f"video {video_id} still exists after delete")
            repo.mark_tombstone_done(tid)
            done.append(tid)
        except Exception as exc:  # noqa: BLE001 - tombstone stays pending
            logger.warning("youtube tombstone %s failed: %s", tid, exc)
            failed.append(tid)
            errors.append({"tombstone_id": tid, "error": str(exc)})
    return {"done": done, "failed": failed, "errors": errors}


# ------------------------------------------------------------------ service entry

def _journal_paths(paths_root: Path):
    try:
        from app.modules.journal.storage import JournalPaths

        return JournalPaths(paths_root)
    except Exception:  # noqa: BLE001 - Task 1 storage may not be merged yet
        return paths_root


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    cfg = journal_config()
    if not cfg.yt_configured:
        message = ("Journal YouTube offload is not configured; queue holds. "
                   "Run modules/journal/docs/setup.md first.")
        logger.warning(message)
        print(message)
        return 0
    try:
        from app.config import get_settings
        from app.db.connection import connect_db
        from app.modules.journal.repo import JournalRepo

        settings = get_settings()
        db_path = Path(str(getattr(settings, "db_path", "data/potaeto.db")))
        root = db_path.expanduser().parent / "journal" if str(db_path) != ":memory:" else Path("data/journal")
        conn = connect_db(db_path)
        try:
            repo = JournalRepo(conn)
            paths = _journal_paths(root)
            yt = GoogleYtClient(cfg.journal_yt_client_id, cfg.journal_yt_client_secret,
                                cfg.journal_yt_refresh_token)
            result = drain(repo, paths, yt)
            tombs = drain_tombstones(repo, yt)
            logger.info("journal offload: %s; tombstones: %s", result, tombs)
            print(f"journal offload uploaded={result['uploaded']} failed={result['failed']}")
            return 0
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - nightly job reports, never tracebacks silently
        logger.error("journal offload job failed: %s", exc)
        print(f"journal offload job failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
