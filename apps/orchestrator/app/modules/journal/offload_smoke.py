"""One-off YouTube offload smoke test (user-run acceptance, spec §10.9).

Generates one tiny test video, uploads it private via ``GoogleYtClient``,
verifies processed+private, deletes it, and verifies it is gone. With no
journal env config it exits with a clear "run modules/journal/docs/setup.md first"
message instead of a traceback::

    python -m app.modules.journal.offload_smoke
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from app.modules.journal.offload import GoogleYtClient, journal_config

_SETUP_MESSAGE = (
    "Journal YouTube smoke test is not configured. "
    "Run modules/journal/docs/setup.md first, then set POTAETO_JOURNAL_YT_CLIENT_ID, "
    "POTAETO_JOURNAL_YT_CLIENT_SECRET and POTAETO_JOURNAL_YT_REFRESH_TOKEN "
    "in the 0600 env file."
)


def _ffmpeg() -> str | None:
    """Resolve ffmpeg via the shared discovery order.

    Env override (`POTAETO_FFMPEG_PATH`, the same override the library
    capabilities honour) first, then the pipeline's
    `app.modules.journal.media.ffmpeg_path()` semantics (PATH, then
    `~/potaeto/bin/ffmpeg` — where the core host actually keeps it), then the
    `/opt/potaeto/bin/ffmpeg` template-host fallback. A candidate only
    counts when it resolves through `shutil.which` (bare names and
    executable paths) or exists as an executable file; `ffmpeg_path()`
    falling back to the bare name `"ffmpeg"` therefore yields `None`
    here when nothing is actually installed.
    """
    candidates: list[str] = []
    override = os.getenv("POTAETO_FFMPEG_PATH", "").strip()
    if override:
        candidates.append(override)
    try:  # shared pipeline discovery (~/potaeto/bin on the core host)
        from app.modules.journal.media import ffmpeg_path

        candidates.append(ffmpeg_path())
    except Exception:  # noqa: BLE001, S110 - fall through to the /opt candidate
        pass
    candidates.append("/opt/potaeto/bin/ffmpeg")
    for candidate in candidates:
        if not candidate:
            continue
        found = shutil.which(candidate)
        if found:
            return found
        path = Path(candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def generate_test_video(dest: Path) -> Path:
    """Create a 5-second 320x240 clip with a sine tone (lavfi, no inputs).

    Longer than 1s and with an audio track so YouTube reports a
    non-zero duration; the old 1s 64x64 silent clip reported 0.0s.
    """
    ffmpeg = _ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found; cannot generate the tiny smoke-test video")
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [ffmpeg, "-y",
         "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15:duration=5",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
         "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(dest)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    if proc.returncode != 0 or not dest.exists():
        raise RuntimeError(f"ffmpeg failed to generate smoke-test video: {proc.stderr[-400:]}")
    return dest


#: Smoke-tool processing poll: YouTube processing is async ("uploaded"
#: right after insert completes), so a single immediate verify races it.
#: The nightly drain intentionally keeps its no-poll semantics (an
#: unprocessed upload simply retries the next night, spec §8.2).
POLL_TIMEOUT_SEC = 180
POLL_INTERVAL_SEC = 10


def _poll_until_processed(
    yt,
    video_id: str,
    *,
    timeout_sec: float = POLL_TIMEOUT_SEC,
    interval_sec: float = POLL_INTERVAL_SEC,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict:
    """Poll `verify` until processed+private, failing fast on non-private.

    A poll that reports a (present) non-private privacy fails fast at
    any status; once processed, privacy must be exactly private.
    Raises `RuntimeError` with the last status/privacy/duration on
    timeout.
    """
    started = monotonic()
    while True:
        info = yt.verify(video_id) or {}
        status = str(info.get("status") or "").lower()
        privacy = str(info.get("privacy") or "").lower()
        if privacy and privacy != "private":
            raise RuntimeError(f"smoke upload not private: {info!r}")
        if status == "processed":
            if privacy != "private":
                raise RuntimeError(f"smoke upload not private: {info!r}")
            return info
        if monotonic() - started >= timeout_sec:
            raise RuntimeError(
                f"smoke upload not processed within {timeout_sec}s "
                f"(last status={status!r}, privacy={privacy!r}, "
                f"duration_sec={info.get('duration_sec')!r}): {info!r}"
            )
        sleep(interval_sec)


def run_smoke(
    yt,
    video_path: Path,
    *,
    poll_timeout_sec: float = POLL_TIMEOUT_SEC,
    poll_interval_sec: float = POLL_INTERVAL_SEC,
    delete_timeout_sec: float = 60.0,
    delete_poll_interval_sec: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> int:
    """Upload -> poll until processed+private -> delete -> verify gone."""
    video_id = None
    try:
        video_id = yt.upload_private(Path(video_path), "Journal offload smoke test (private)")
        _poll_until_processed(
            yt,
            video_id,
            timeout_sec=poll_timeout_sec,
            interval_sec=poll_interval_sec,
            sleep=sleep,
            monotonic=monotonic,
        )
        print(f"smoke: uploaded private video {video_id} (processed, private)")
        yt.delete(video_id)
        deadline = monotonic() + delete_timeout_sec
        while True:
            gone_info = yt.verify(video_id) or {}
            if str(gone_info.get("status") or "").lower() in (
                "not_found", "deleted", "gone"
            ):
                break
            if monotonic() >= deadline:
                raise RuntimeError(
                    f"smoke video still exists after delete: {gone_info!r}"
                )
            sleep(delete_poll_interval_sec)
        print("smoke: deleted and verified gone")
        print("PASS: YouTube offload smoke test")
        return 0
    except Exception as exc:  # noqa: BLE001 - user-run tool: message, not traceback
        print(f"smoke: FAILED: {exc}", file=sys.stderr)
        if video_id:
            try:
                yt.delete(str(video_id))
            except Exception:  # noqa: BLE001, S110 - best-effort cleanup
                pass
        return 1


def main() -> int:
    cfg = journal_config()
    if not cfg.yt_configured:
        print(_SETUP_MESSAGE, file=sys.stderr)
        return 2
    try:
        yt = GoogleYtClient(cfg.journal_yt_client_id, cfg.journal_yt_client_secret,
                            cfg.journal_yt_refresh_token)
        with tempfile.TemporaryDirectory(prefix="journal-offload-smoke-") as tmp:
            video = generate_test_video(Path(tmp) / "smoke.mp4")
            return run_smoke(yt, video)
    except Exception as exc:  # noqa: BLE001
        print(f"smoke: FAILED: {exc}", file=sys.stderr)
        print(_SETUP_MESSAGE, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
