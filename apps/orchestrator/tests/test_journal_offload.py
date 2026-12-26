"""Nightly YouTube offload, pruning and tombstones (Task 10).

Fakes only: a duck-typed repo, a fake YtClient and a fake Google service.
No real network, credentials or hosts are involved.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

from app.modules.journal import offload
from app.modules.journal.offload import (
    OFFLOAD_TRIGGER_BYTES,
    GoogleYtClient,
    drain,
    drain_tombstones,
    journal_config,
    prune_local_videos,
    select_prune_candidates,
    should_prune,
)

GiB = 1024**3


def _entry(entry_id, captured_at, *, offloaded_at=None, youtube_video_id=None,
           duration_sec=60, state="server_verified"):
    return {
        "id": entry_id,
        "captured_at": captured_at,
        "duration_sec": duration_sec,
        "state": state,
        "offloaded_at": offloaded_at,
        "backup_verified_at": None,
        "youtube_video_id": youtube_video_id,
    }


class FakeRepo:
    def __init__(self, entries, tombstones=()):
        self.entries = {e["id"]: dict(e) for e in entries}
        self.tombstones = [dict(t) for t in tombstones]
        self.done_tombstones = []
        self.youtube_id_calls: list[tuple] = []
        self.events: list[tuple] = []

    def offload_candidates(self):
        rows = [e for e in self.entries.values()
                if e["state"] == "server_verified" and e["offloaded_at"] is None]
        return sorted(rows, key=lambda e: e["captured_at"])

    def offloaded_candidates(self):
        return [e for e in self.entries.values() if e["offloaded_at"]]

    def set_youtube_video_id(self, entry_id, video_id):
        self.youtube_id_calls.append((entry_id, video_id))
        self.events.append(("set_youtube_video_id", entry_id, video_id))
        self.entries[entry_id]["youtube_video_id"] = video_id
        return dict(self.entries[entry_id])

    def mark_offloaded(self, entry_id, video_id):
        self.events.append(("mark_offloaded", entry_id, video_id))
        self.entries[entry_id]["offloaded_at"] = "2026-01-01T00:00:00+00:00"
        self.entries[entry_id]["youtube_video_id"] = video_id

    def pending_tombstones(self):
        return [t for t in self.tombstones if t["id"] not in self.done_tombstones]

    def mark_tombstone_done(self, tombstone_id):
        self.done_tombstones.append(tombstone_id)


class FakeYt:
    """In-memory YtClient. `durations` maps uploaded path -> duration_sec."""

    def __init__(self, *, fail_upload=(), bad_verify=(), durations=None):
        self.videos = {}
        self.uploads = []  # (path, title, video_id)
        self.deleted = []
        self.fail_upload = set(fail_upload)
        self.bad_verify = set(bad_verify)
        self.durations = durations or {}
        self._n = 0

    def upload_private(self, path, title):
        path = Path(path)
        if str(path) in self.fail_upload or path.name in self.fail_upload:
            raise RuntimeError("quota exceeded (fake)")
        self._n += 1
        video_id = f"yt-{self._n}"
        self.videos[video_id] = {
            "status": "processed", "privacy": "private",
            "duration_sec": self.durations.get(str(path), 60),
        }
        self.uploads.append((path, title, video_id))
        return video_id

    def verify(self, video_id):
        if video_id not in self.videos:
            return {"status": "not_found", "privacy": None, "duration_sec": None}
        info = dict(self.videos[video_id])
        if video_id in self.bad_verify:
            info["privacy"] = "public"
        return info

    def delete(self, video_id):
        self.deleted.append(video_id)
        self.videos.pop(video_id, None)


class _PollingYtClient:
    """Fake YtClient whose verify walks a per-video status sequence."""

    def __init__(self, sequences=None, *, privacy="private", duration_sec=60):
        self.sequences = {k: list(v) for k, v in (sequences or {}).items()}
        self.privacy = privacy
        self.duration_sec = duration_sec
        self.uploads: list[tuple] = []
        self.verify_calls = 0
        self.deleted: list[str] = []
        self._n = 0

    def upload_private(self, path, title):
        self._n += 1
        video_id = f"yt-{self._n}"
        self.uploads.append((Path(path), title, video_id))
        return video_id

    def verify(self, video_id):
        self.verify_calls += 1
        if video_id in self.deleted:
            return {"status": "not_found", "privacy": None, "duration_sec": None}
        seq = self.sequences.get(video_id) or ["processed"]
        status = seq.pop(0) if len(seq) > 1 else seq[0]
        return {
            "status": status,
            "privacy": self.privacy,
            "duration_sec": self.duration_sec,
        }

    def delete(self, video_id):
        self.deleted.append(video_id)


def _write_video(root: Path, entry: dict, name="001.webm", data=b"x" * 100) -> Path:
    captured = entry["captured_at"]
    day = datetime.fromisoformat(captured) if isinstance(captured, str) else captured
    folder = root / "videos" / f"{day.year:04d}" / f"{day.month:02d}" / entry["id"]
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


def _ts(days_ago):
    return (datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
            - timedelta(days=days_ago)).isoformat()


# ---------------------------------------------------------------- config

def test_journal_config_from_dict_object_and_env(monkeypatch):
    cfg = journal_config({"journal_yt_client_id": "cid", "journal_backup_bucket": "bkt"})
    assert cfg.journal_yt_client_id == "cid"
    assert cfg.journal_backup_bucket == "bkt"
    assert cfg.journal_backup_key_file == ""

    class Obj:
        journal_yt_refresh_token = "tok"

    monkeypatch.setenv("POTAETO_JOURNAL_BACKUP_REGION", "example-region-1")
    cfg = journal_config(Obj())
    assert cfg.journal_yt_refresh_token == "tok"
    assert cfg.journal_backup_region == "example-region-1"


# ---------------------------------------------------------------- drain

def test_drain_uploads_oldest_first_and_marks_after_verify(tmp_path):
    root = tmp_path / "journal"
    newer = _entry("e-new", _ts(1), duration_sec=60)
    older = _entry("e-old", _ts(5), duration_sec=60)
    for e in (newer, older):
        _write_video(root, e)
    repo = FakeRepo([newer, older])
    yt = FakeYt(durations={})
    result = drain(repo, root, yt, max_bytes_per_run=10 * GiB)
    assert [u[2] for u in yt.uploads]  # something uploaded
    assert [t for _, t, _ in yt.uploads] == ["2026-12-08", "2026-12-12"]
    assert result["uploaded"] == ["e-old", "e-new"]
    assert repo.entries["e-old"]["youtube_video_id"] == "yt-1"
    assert repo.entries["e-new"]["youtube_video_id"] == "yt-2"


def test_drain_verify_failure_stays_queued_and_local_file_intact(tmp_path):
    root = tmp_path / "journal"
    entry = _entry("e1", _ts(2), duration_sec=60)
    video = _write_video(root, entry)
    repo = FakeRepo([entry])
    yt = FakeYt(bad_verify={"yt-1"})
    result = drain(repo, root, yt, max_bytes_per_run=10 * GiB)
    assert result["uploaded"] == []
    assert result["failed"] == ["e1"]
    assert repo.entries["e1"]["offloaded_at"] is None
    # Persist-then-poll: the uploaded id survives the failed verify so
    # the next drain verifies instead of re-uploading.
    assert repo.entries["e1"]["youtube_video_id"] == "yt-1"
    assert video.exists()


def test_drain_duration_mismatch_stays_queued(tmp_path):
    root = tmp_path / "journal"
    entry = _entry("e1", _ts(2), duration_sec=600)
    _write_video(root, entry)
    repo = FakeRepo([entry])
    yt = FakeYt(durations={"": 60})  # default duration 60 != 600
    result = drain(repo, root, yt, max_bytes_per_run=10 * GiB)
    assert result["failed"] == ["e1"]
    assert repo.entries["e1"]["offloaded_at"] is None


def test_drain_missing_entry_duration_stays_queued(tmp_path):
    """No expected duration -> verify must fail, never mark offloaded."""
    root = tmp_path / "journal"
    entry = _entry("e1", _ts(2), duration_sec=None)
    video = _write_video(root, entry)
    repo = FakeRepo([entry])
    yt = FakeYt()  # verify reports processed+private+60s, but entry has no duration
    result = drain(repo, root, yt, max_bytes_per_run=10 * GiB)
    assert result["uploaded"] == []
    assert result["failed"] == ["e1"]
    assert repo.entries["e1"]["offloaded_at"] is None
    assert repo.entries["e1"]["youtube_video_id"] == "yt-1"
    assert video.exists()


def test_prune_noops_when_offloaded_candidates_raises(tmp_path):
    """Safe direction: pool lookup failure -> prune nothing, files intact."""
    root = tmp_path / "journal"
    entry = _entry("e-old", _ts(800), offloaded_at="x", youtube_video_id="v")
    video = _write_video(root, entry)

    class BrokenRepo(FakeRepo):
        def offloaded_candidates(self):
            raise RuntimeError("db unavailable (fake)")

    repo = BrokenRepo([entry])
    pruned = prune_local_videos(
        repo, root, now=datetime(2026, 12, 13, tzinfo=UTC),
        fs_used_fraction=0.80, fs_total_bytes=1000, journal_video_bytes=180 * GiB,
    )
    assert pruned == []
    assert video.exists()


def test_drain_upload_failure_stays_queued(tmp_path):
    root = tmp_path / "journal"
    entry = _entry("e1", _ts(2))
    video = _write_video(root, entry)
    repo = FakeRepo([entry])
    yt = FakeYt(fail_upload={video.name})
    result = drain(repo, root, yt, max_bytes_per_run=10 * GiB)
    assert result["failed"] == ["e1"]
    assert video.exists()


def test_drain_respects_max_bytes_per_run(tmp_path):
    root = tmp_path / "journal"
    entries = [_entry(f"e{i}", _ts(10 - i)) for i in range(3)]
    for e in entries:
        _write_video(root, e, data=b"x" * 100)
    repo = FakeRepo(entries)
    yt = FakeYt()
    result = drain(repo, root, yt, max_bytes_per_run=150)
    assert result["uploaded"] == ["e0"]  # oldest only: 100B, next would exceed
    assert repo.entries["e1"]["offloaded_at"] is None
    assert repo.entries["e2"]["offloaded_at"] is None


def test_drain_persists_video_id_then_polls_until_processed(tmp_path):
    root = tmp_path / "journal"
    entry = _entry("e1", _ts(2), duration_sec=60)
    _write_video(root, entry)
    repo = FakeRepo([entry])
    yt = _PollingYtClient({"yt-1": ["uploaded", "uploaded", "processed"]})
    clock = _FakeClock()

    result = drain(
        repo, root, yt, max_bytes_per_run=10 * GiB,
        sleep=clock.sleep, monotonic=clock.monotonic,
    )

    assert result["uploaded"] == ["e1"]
    assert result["failed"] == []
    assert clock.sleeps == [10, 10]
    assert repo.youtube_id_calls == [("e1", "yt-1")]
    assert repo.events == [
        ("set_youtube_video_id", "e1", "yt-1"),
        ("mark_offloaded", "e1", "yt-1"),
    ]
    assert repo.entries["e1"]["offloaded_at"] is not None


def test_drain_poll_timeout_persists_id_then_next_drain_verifies_only(tmp_path):
    root = tmp_path / "journal"
    entry = _entry("e1", _ts(2), duration_sec=60)
    _write_video(root, entry)
    repo = FakeRepo([entry])
    yt = _PollingYtClient({"yt-1": ["uploaded"]})
    clock = _FakeClock()

    first = drain(
        repo, root, yt, max_bytes_per_run=10 * GiB,
        poll_timeout_sec=30, poll_interval_sec=10,
        sleep=clock.sleep, monotonic=clock.monotonic,
    )

    assert first["uploaded"] == []
    assert first["failed"] == ["e1"]
    assert "uploaded" in first["errors"][0]["error"]
    assert repo.entries["e1"]["youtube_video_id"] == "yt-1"
    assert repo.entries["e1"]["offloaded_at"] is None
    assert len(yt.uploads) == 1

    # Next drain: video already uploaded -> verify-only, ZERO inserts.
    yt2 = _PollingYtClient({"yt-1": ["processed"]})
    clock2 = _FakeClock()
    second = drain(
        repo, root, yt2, max_bytes_per_run=10 * GiB,
        sleep=clock2.sleep, monotonic=clock2.monotonic,
    )

    assert second["uploaded"] == ["e1"]
    assert second["failed"] == []
    assert yt2.uploads == []
    assert repo.entries["e1"]["offloaded_at"] is not None
    assert repo.youtube_id_calls == [("e1", "yt-1")]  # still only the first write


def test_drain_non_private_poll_fails_fast_but_persists_id(tmp_path):
    root = tmp_path / "journal"
    entry = _entry("e1", _ts(2), duration_sec=60)
    _write_video(root, entry)
    repo = FakeRepo([entry])
    yt = _PollingYtClient({"yt-1": ["processed"]}, privacy="public")
    clock = _FakeClock()

    result = drain(
        repo, root, yt, max_bytes_per_run=10 * GiB,
        sleep=clock.sleep, monotonic=clock.monotonic,
    )

    assert result["uploaded"] == []
    assert result["failed"] == ["e1"]
    assert yt.verify_calls == 1  # fail fast, no polling on
    assert clock.sleeps == []
    assert repo.entries["e1"]["youtube_video_id"] == "yt-1"
    assert repo.entries["e1"]["offloaded_at"] is None


def test_youtube_tombstone_without_video_completes_immediately():
    entry = _entry("e1", _ts(2), youtube_video_id=None)
    repo = FakeRepo(
        [entry],
        tombstones=[{
            "id": "t1", "entry_id": "e1", "kind": "youtube",
            "youtube_video_id": None,
        }],
    )
    yt = FakeYt()

    result = drain_tombstones(repo, yt)

    assert result["done"] == ["t1"]
    assert result["failed"] == []
    assert yt.deleted == []
    assert repo.done_tombstones == ["t1"]


def test_drain_multi_segment_uses_concat_hook(tmp_path, monkeypatch):
    root = tmp_path / "journal"
    entry = _entry("e1", _ts(2))
    _write_video(root, entry, name="001.webm")
    _write_video(root, entry, name="002.webm")
    seen = {}

    def fake_concat(files, dest):
        seen["files"] = [p.name for p in files]
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(b"merged")
        return Path(dest)

    monkeypatch.setattr(offload, "_concat_segments", fake_concat)
    repo = FakeRepo([entry])
    yt = FakeYt()
    result = drain(repo, root, yt, max_bytes_per_run=10 * GiB)
    assert result["uploaded"] == ["e1"]
    assert seen["files"] == ["001.webm", "002.webm"]
    assert yt.uploads[0][0].name == "merged.webm"


# ------------------------------------------- two-stage remux+concat (fix)


class _FakeConcatRunner:
    """Fake subprocess.run: ffprobe answers, stage-1 remuxes (copy,
    optionally failing per segment), stage-2 demuxer concat."""

    class _Proc:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def __init__(
        self,
        *,
        probe_streams=None,
        probe_rc=0,
        copy_fail_for=(),
        stage2_rc=0,
        stage2_stderr="concat boom",
    ):
        self.probe_streams = probe_streams or []
        self.probe_rc = probe_rc
        self.copy_fail_for = {Path(p).name for p in copy_fail_for}
        self.stage2_rc = stage2_rc
        self.stage2_stderr = stage2_stderr
        self.cmds: list[list[str]] = []
        self.probe_calls = 0
        self.list_texts: list[str] = []
        self.timeouts: list = []

    def __call__(self, cmd, **kwargs):
        import json as _json

        cmd = [str(c) for c in cmd]
        if cmd[0] == "ffprobe":
            self.probe_calls += 1
            return self._Proc(
                returncode=self.probe_rc,
                stdout=_json.dumps({"streams": self.probe_streams}),
                stderr="bogus file" if self.probe_rc else "",
            )
        self.cmds.append(cmd)
        self.timeouts.append(kwargs.get("timeout"))
        if "-f" in cmd and cmd[cmd.index("-f") + 1] == "concat":
            list_path = cmd[cmd.index("-i") + 1]
            self.list_texts.append(Path(list_path).read_text(encoding="utf-8"))
            if self.stage2_rc == 0:
                Path(cmd[-1]).write_bytes(b"merged")
            return self._Proc(returncode=self.stage2_rc, stderr=self.stage2_stderr)
        src = cmd[cmd.index("-i") + 1]
        is_copy = "copy" in cmd
        if is_copy and Path(src).name in self.copy_fail_for:
            return self._Proc(returncode=1, stderr="copy boom")
        Path(cmd[-1]).parent.mkdir(parents=True, exist_ok=True)
        Path(cmd[-1]).write_bytes(b"stage1")
        return self._Proc()

    def stage2_cmd(self):
        return self.cmds[-1]


def _install_concat_fakes(monkeypatch, runner):
    monkeypatch.setattr(offload, "_ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(offload, "_ffprobe_path", lambda ffmpeg: "ffprobe")
    monkeypatch.setattr(offload.subprocess, "run", runner)
    return runner


_AV_STREAMS = [{"codec_type": "video"}, {"codec_type": "audio"}]
_AUDIO_ONLY_STREAMS = [{"codec_type": "audio"}]


def test_concat_segments_two_stage_remux_then_demuxer_copy(tmp_path, monkeypatch):
    """Proven on the core host: per-segment `-c copy` remux to mp4 (durations
    become correct ~30.03s each), then concat DEMUXER `-c copy` over
    the mp4s. No filter graph, no probe on the happy path."""
    seg1 = tmp_path / "001.webm"
    seg2 = tmp_path / "002.webm"
    seg1.write_bytes(b"one")
    seg2.write_bytes(b"two")
    runner = _install_concat_fakes(monkeypatch, _FakeConcatRunner())

    result = offload._concat_segments([seg1, seg2], tmp_path / "merged.webm")

    assert len(runner.cmds) == 3  # 2 stage-1 remuxes + stage-2 concat
    assert runner.probe_calls == 0  # copy succeeded: no stream detection
    stage1_0, stage1_1, stage2 = runner.cmds
    assert stage1_0 == [
        "ffmpeg", "-y", "-i", str(seg1), "-c", "copy", stage1_0[-1],
    ]
    assert stage1_0[-1].endswith("seg-000.mp4")
    assert stage1_1[stage1_1.index("-i") + 1] == str(seg2)
    assert stage1_1[-1].endswith("seg-001.mp4")
    assert stage1_0[-1][:-len("seg-000.mp4")] == stage1_1[-1][:-len("seg-001.mp4")]
    assert stage2[:8] == ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", stage2[7]]
    assert stage2[stage2.index("-c") + 1] == "copy"
    assert stage2[-1] == str(tmp_path / "merged.mp4")
    listed = runner.list_texts[0].splitlines()
    assert [Path(line.split("'")[1]).name for line in listed] == [
        "seg-000.mp4", "seg-001.mp4",
    ]
    assert all("libx264" not in cmd and "-filter_complex" not in cmd for cmd in runner.cmds)
    assert runner.timeouts == [3600, 3600, 3600]
    assert result == tmp_path / "merged.mp4"
    assert result.exists()
    # Temp dir (stage-1 mp4s + list) cleaned up on success.
    assert not Path(stage1_0[-1]).parent.exists()


def test_concat_segments_copy_failure_retries_reencode_av(tmp_path, monkeypatch):
    """Stage-1 copy failure for one segment retries THAT segment with
    re-encode args appropriate to its streams (video present here)."""
    seg1 = tmp_path / "001.webm"
    seg2 = tmp_path / "002.webm"
    seg1.write_bytes(b"one")
    seg2.write_bytes(b"two")
    runner = _install_concat_fakes(
        monkeypatch,
        _FakeConcatRunner(probe_streams=_AV_STREAMS, copy_fail_for={"001.webm"}),
    )

    result = offload._concat_segments([seg1, seg2], tmp_path / "merged.mp4")

    assert runner.probe_calls == 1  # only the failed segment is probed
    assert len(runner.cmds) == 4  # copy-fail, re-encode, copy seg2, stage2
    retry = runner.cmds[1]
    assert retry[retry.index("-i") + 1] == str(seg1)
    assert "copy" not in retry
    assert retry[retry.index("-c:v") + 1] == "libx264"
    assert retry[retry.index("-c:a") + 1] == "aac"
    assert runner.cmds[2][runner.cmds[2].index("-c") + 1] == "copy"  # seg2 copy
    assert result.exists()


def test_concat_segments_copy_failure_reencode_audio_only(tmp_path, monkeypatch):
    """Audio-only segment whose remux copy fails: retry re-encodes audio
    only (no video codec args) — same two-stage flow, no lavfi video."""
    seg1 = tmp_path / "001.webm"
    seg2 = tmp_path / "002.webm"
    seg1.write_bytes(b"one")
    seg2.write_bytes(b"two")
    runner = _install_concat_fakes(
        monkeypatch,
        _FakeConcatRunner(
            probe_streams=_AUDIO_ONLY_STREAMS, copy_fail_for={"002.webm"}
        ),
    )

    result = offload._concat_segments([seg1, seg2], tmp_path / "merged.mp4")

    assert runner.probe_calls == 1
    retry = runner.cmds[2]  # copy seg1, copy-fail seg2, re-encode seg2
    assert retry[retry.index("-i") + 1] == str(seg2)
    assert "-c:v" not in retry and "libx264" not in retry
    assert retry[retry.index("-c:a") + 1] == "aac"
    assert "lavfi" not in " ".join(" ".join(c) for c in runner.cmds)
    assert result.exists()


def test_concat_segments_stage2_failure_raises_and_cleans_up(tmp_path, monkeypatch):
    import pytest as _pytest

    seg1 = tmp_path / "001.webm"
    seg2 = tmp_path / "002.webm"
    seg1.write_bytes(b"one")
    seg2.write_bytes(b"two")
    runner = _install_concat_fakes(
        monkeypatch, _FakeConcatRunner(stage2_rc=1, stage2_stderr="concat boom tail")
    )

    with _pytest.raises(offload.OffloadError, match="concat boom tail"):
        offload._concat_segments([seg1, seg2], tmp_path / "merged.mp4")

    stage1_out = runner.cmds[0][-1]
    assert not Path(stage1_out).parent.exists()  # temp dir cleaned on failure


def test_concat_segments_probe_failure_on_retry_raises(tmp_path, monkeypatch):
    """Copy fails AND stream detection fails -> OffloadError, no blind
    re-encode guess (entry stays queued)."""
    import pytest as _pytest

    seg1 = tmp_path / "001.webm"
    seg2 = tmp_path / "002.webm"
    seg1.write_bytes(b"one")
    seg2.write_bytes(b"two")
    _install_concat_fakes(
        monkeypatch,
        _FakeConcatRunner(probe_rc=1, copy_fail_for={"001.webm"}),
    )

    with _pytest.raises(offload.OffloadError, match="ffprobe"):
        offload._concat_segments([seg1, seg2], tmp_path / "merged.mp4")


def test_ffmpeg_path_helper_bare_fallback_is_not_returned(tmp_path, monkeypatch):
    """media.ffmpeg_path() falls back to bare "ffmpeg" when nothing is
    installed; _ffmpeg_path must not report that as available."""
    from app.modules.journal import media as journal_media

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.delenv("POTAETO_FFMPEG_PATH", raising=False)
    monkeypatch.setattr(journal_media, "ffmpeg_path", lambda: "ffmpeg")
    assert offload._ffmpeg_path() is None


def test_ffmpeg_path_env_override_and_helper_path(tmp_path, monkeypatch):
    from app.modules.journal import media as journal_media

    helper_bin = _dummy_executable(tmp_path / "potaeto" / "bin" / "ffmpeg")
    override_bin = _dummy_executable(tmp_path / "custom" / "ffmpeg")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.setattr(journal_media, "ffmpeg_path", lambda: str(helper_bin))
    monkeypatch.delenv("POTAETO_FFMPEG_PATH", raising=False)
    assert offload._ffmpeg_path() == str(helper_bin)

    monkeypatch.setenv("POTAETO_FFMPEG_PATH", str(override_bin))
    assert offload._ffmpeg_path() == str(override_bin)


def _ffprobe_for(ffmpeg: str):
    import shutil as _shutil

    sibling = Path(ffmpeg).with_name("ffprobe")
    if sibling.is_file():
        return str(sibling)
    return _shutil.which("ffprobe")


def test_concat_segments_real_ffmpeg_restarting_timestamps(tmp_path):
    """Regression for the live bug: three separately-encoded WebMs
    (independent invocations, timestamps/headers restart like
    MediaRecorder segments) must filter-concat to the SUM of their
    durations, not collapse to ~the first segment."""
    import shutil as _shutil
    import subprocess as _subprocess

    ffmpeg = offload._ffmpeg_path()
    ffprobe = _ffprobe_for(ffmpeg) if ffmpeg else None
    if not ffmpeg or not ffprobe or not _shutil.which("ffmpeg"):
        import pytest as _pytest

        _pytest.skip("ffmpeg/ffprobe not available on this host")

    def _segment(dest, seconds, freq):
        _subprocess.run(
            [ffmpeg, "-y",
             "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=15:duration={seconds}",
             "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
             "-c:v", "libvpx-vp9", "-b:v", "200k",
             "-c:a", "libopus", "-shortest", str(dest)],
            capture_output=True, text=True, timeout=120, check=True,
        )
        return dest

    segments = [
        _segment(tmp_path / "seg-000.webm", 2, 440),
        _segment(tmp_path / "seg-001.webm", 3, 660),
        _segment(tmp_path / "seg-002.webm", 2, 880),
    ]
    merged = offload._concat_segments(segments, tmp_path / "merged.webm")

    probe = _subprocess.run(
        [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", str(merged)],
        capture_output=True, text=True, timeout=60, check=True,
    )
    import json as _json

    duration = float(_json.loads(probe.stdout)["format"]["duration"])
    assert abs(duration - 7.0) <= 0.6


# ---------------------------------------------------------------- prune

def test_should_prune_truth_table():
    assert should_prune(179 * GiB, 0.69) is False
    assert should_prune(180 * GiB, 0.50) is True
    assert should_prune(OFFLOAD_TRIGGER_BYTES, 0.10) is True
    assert should_prune(0, 0.70) is True
    assert should_prune(0, 0.699) is False
    assert should_prune(179 * GiB, 0.70) is True


def test_select_prune_candidates_excludes_newest_12_months():
    now = datetime(2026, 12, 13, tzinfo=UTC)
    entries = [
        _entry("recent", _ts(30), offloaded_at="x", youtube_video_id="v"),
        _entry("old", _ts(400), offloaded_at="x", youtube_video_id="v"),
        _entry("not-offloaded", _ts(500)),
        _entry("older", _ts(800), offloaded_at="x", youtube_video_id="v"),
    ]
    picked = select_prune_candidates(entries, now=now)
    assert [e["id"] for e in picked] == ["older", "old"]


def test_prune_deletes_files_only_and_stops_at_target(tmp_path):
    root = tmp_path / "journal"
    now = datetime(2026, 12, 13, tzinfo=UTC)
    entries = [
        _entry("e-old-1", _ts(800), offloaded_at="x", youtube_video_id="v1"),
        _entry("e-old-2", _ts(700), offloaded_at="x", youtube_video_id="v2"),
        _entry("e-recent", _ts(10), offloaded_at="x", youtube_video_id="v3"),
    ]
    videos = {e["id"]: _write_video(root, e, data=b"x" * 100) for e in entries}
    audio = root / "audio" / "e-old-1.opus"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"audio")
    repo = FakeRepo(entries)
    total = 1000
    pruned = prune_local_videos(
        repo, root, now=now, fs_used_fraction=0.80, fs_total_bytes=total,
        journal_video_bytes=180 * GiB,
    )
    # 800/1000 used; freeing 100 bytes projects 0.70 (>0.65), freeing the
    # second 100 projects 0.60 (<=0.65) -> both old entries go, recent stays.
    assert pruned == ["e-old-1", "e-old-2"]
    assert not videos["e-old-1"].exists()
    assert not videos["e-old-2"].exists()
    assert videos["e-recent"].exists()
    assert audio.exists()  # audio/transcripts/DB rows untouched
    assert "e-old-1" in repo.entries


def test_prune_noop_below_trigger(tmp_path):
    root = tmp_path / "journal"
    entry = _entry("e-old", _ts(800), offloaded_at="x", youtube_video_id="v")
    video = _write_video(root, entry)
    repo = FakeRepo([entry])
    pruned = prune_local_videos(
        repo, root, now=datetime(2026, 12, 13, tzinfo=UTC),
        fs_used_fraction=0.50, fs_total_bytes=1000, journal_video_bytes=10 * GiB,
    )
    assert pruned == []
    assert video.exists()


# ---------------------------------------------------------------- tombstones

def test_youtube_tombstone_done_only_after_verified_gone():
    entry = _entry("e1", _ts(2), offloaded_at="x", youtube_video_id="yt-9")
    repo = FakeRepo([entry], tombstones=[
        {"id": "t1", "entry_id": "e1", "kind": "youtube", "youtube_video_id": "yt-9"},
        {"id": "t2", "entry_id": "e1", "kind": "backup"},
    ])
    yt = FakeYt()
    yt.videos["yt-9"] = {"status": "processed", "privacy": "private", "duration_sec": 60}
    result = drain_tombstones(repo, yt)
    assert result["done"] == ["t1"]
    assert repo.done_tombstones == ["t1"]
    assert yt.deleted == ["yt-9"]


def test_youtube_tombstone_not_done_when_video_still_exists():
    entry = _entry("e1", _ts(2), offloaded_at="x", youtube_video_id="yt-9")
    repo = FakeRepo([entry], tombstones=[
        {"id": "t1", "entry_id": "e1", "kind": "youtube", "youtube_video_id": "yt-9"},
    ])

    class LyingYt(FakeYt):
        def delete(self, video_id):  # delete silently fails server-side
            self.deleted.append(video_id)

    yt = LyingYt()
    yt.videos["yt-9"] = {"status": "processed", "privacy": "private", "duration_sec": 60}
    result = drain_tombstones(repo, yt)
    assert result["done"] == []
    assert repo.done_tombstones == []


# ---------------------------------------------------------------- Google client

class _Req:
    def __init__(self, response):
        self._response = response

    def execute(self):
        return self._response

    def next_chunk(self):
        return (None, self._response)


class _Videos:
    def __init__(self, service):
        self.service = service

    def insert(self, *, part, body, media_body=None):
        self.service.insert_calls.append(
            {"part": part, "body": body, "media_body": media_body}
        )
        return _Req({"id": "vid-1"})

    def list(self, *, part, id):
        self.service.list_calls.append({"part": part, "id": id})
        return _Req(self.service.list_response)

    def delete(self, *, id):
        self.service.delete_calls.append(id)
        return _Req({})


class _FakeService:
    def __init__(self, list_response):
        self.list_response = list_response
        self.insert_calls = []
        self.list_calls = []
        self.delete_calls = []

    def videos(self):
        return _Videos(self)


def test_google_client_sets_private_explicitly_and_parses_duration(tmp_path):
    video = tmp_path / "clip.webm"
    video.write_bytes(b"fake")
    service = _FakeService({"items": [{
        "status": {"uploadStatus": "processed", "privacyStatus": "private"},
        "contentDetails": {"duration": "PT1H2M3S"},
    }]})
    client = GoogleYtClient("cid", "secret", "refresh", service=service)
    video_id = client.upload_private(video, "2026-12-13")
    assert video_id == "vid-1"
    body = service.insert_calls[0]["body"]
    assert body["status"]["privacyStatus"] == "private"
    assert body["snippet"]["title"] == "2026-12-13"
    info = client.verify("vid-1")
    assert info == {"status": "processed", "privacy": "private", "duration_sec": 3723.0}
    client.delete("vid-1")
    assert service.delete_calls == ["vid-1"]


class _FakeMediaIoBaseUpload:
    instances: ClassVar[list] = []

    def __init__(self, fileobj, mimetype=None, resumable=False, **kwargs):
        self.fileobj = fileobj
        self.mimetype = mimetype
        self.resumable = resumable
        self.kwargs = kwargs
        self.data = fileobj.read()
        fileobj.seek(0)
        _FakeMediaIoBaseUpload.instances.append(self)


class _FakeLegacyMediaUpload:
    instances: ClassVar[list] = []

    def __init__(self, path, mimetype=None, resumable=False, **kwargs):
        self.path = path
        self.mimetype = mimetype
        self.resumable = resumable
        self.kwargs = kwargs
        _FakeLegacyMediaUpload.instances.append(self)


def _install_fake_google_http(monkeypatch, **attrs):
    import sys
    import types

    module = types.ModuleType("googleapiclient.http")
    for name, value in attrs.items():
        setattr(module, name, value)
    monkeypatch.setitem(sys.modules, "googleapiclient.http", module)
    return module


def test_google_client_upload_uses_media_io_base_upload(tmp_path, monkeypatch):
    """Current google-api-python-client: MediaUpload() takes no args, so
    resumable uploads must go through MediaIoBaseUpload(fileobj, …)
    with the handle kept open through the insert/next_chunk loop."""
    _FakeMediaIoBaseUpload.instances = []
    _install_fake_google_http(
        monkeypatch, MediaIoBaseUpload=_FakeMediaIoBaseUpload
    )
    video = tmp_path / "clip.webm"
    payload = b"fake-video-bytes-for-resumable-upload"
    video.write_bytes(payload)
    service = _FakeService({"items": []})
    client = GoogleYtClient("cid", "secret", "refresh", service=service)

    assert client.upload_private(video, "2026-12-13") == "vid-1"

    assert len(_FakeMediaIoBaseUpload.instances) == 1
    media = _FakeMediaIoBaseUpload.instances[0]
    assert media.data == payload
    assert media.mimetype == "video/webm"
    assert media.resumable is True
    assert service.insert_calls[0]["media_body"] is media
    assert service.insert_calls[0]["body"]["status"]["privacyStatus"] == "private"
    assert media.fileobj.closed  # handle closed after the upload finishes


def test_google_client_upload_falls_back_to_legacy_media_upload(tmp_path, monkeypatch):
    """Older library without MediaIoBaseUpload: legacy MediaUpload(path)."""
    _FakeLegacyMediaUpload.instances = []
    _install_fake_google_http(
        monkeypatch, MediaUpload=_FakeLegacyMediaUpload
    )
    video = tmp_path / "clip.mov"
    video.write_bytes(b"legacy-bytes")
    service = _FakeService({"items": []})
    client = GoogleYtClient("cid", "secret", "refresh", service=service)

    assert client.upload_private(video, "2026-12-13") == "vid-1"

    assert len(_FakeLegacyMediaUpload.instances) == 1
    media = _FakeLegacyMediaUpload.instances[0]
    assert media.path == str(video)
    assert media.mimetype == "video/quicktime"
    assert media.resumable is True
    assert service.insert_calls[0]["media_body"] is media


def test_google_client_verify_missing_is_not_found():
    service = _FakeService({"items": []})
    client = GoogleYtClient("cid", "secret", "refresh", service=service)
    assert client.verify("gone")["status"] == "not_found"


def test_google_client_optional_service_importable_without_google_libs():
    # Construction must not require googleapiclient (lazy service build).
    client = GoogleYtClient("cid", "secret", "refresh")
    assert client._service is None


# ---------------------------------------------------------------- smoke

def test_smoke_missing_config_message(tmp_path, monkeypatch, capsys):
    from app.modules.journal import offload_smoke

    for key in list(__import__("os").environ):
        if key.startswith("POTAETO_JOURNAL_"):
            monkeypatch.delenv(key, raising=False)
    code = offload_smoke.main()
    out = capsys.readouterr()
    assert code != 0
    assert "modules/journal/docs/setup.md" in (out.out + out.err)
    assert "Traceback" not in (out.out + out.err)


def _dummy_executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_smoke_ffmpeg_discovery_uses_media_home_bin(tmp_path, monkeypatch):
    from app.modules.journal import offload_smoke

    fake = _dummy_executable(tmp_path / "potaeto" / "bin" / "ffmpeg")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.delenv("POTAETO_FFMPEG_PATH", raising=False)
    assert offload_smoke._ffmpeg() == str(fake)


def test_smoke_ffmpeg_env_override_wins(tmp_path, monkeypatch):
    from app.modules.journal import offload_smoke

    _dummy_executable(tmp_path / "potaeto" / "bin" / "ffmpeg")
    override = _dummy_executable(tmp_path / "custom" / "ffmpeg")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.setenv("POTAETO_FFMPEG_PATH", str(override))
    assert offload_smoke._ffmpeg() == str(override)


def test_smoke_ffmpeg_none_when_nothing_exists(tmp_path, monkeypatch):
    from app.modules.journal import offload_smoke

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.delenv("POTAETO_FFMPEG_PATH", raising=False)
    assert offload_smoke._ffmpeg() is None


class _FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class _PollingYt:
    """Verify-sequence fake: uploaded polls, then processed, then gone."""

    def __init__(self, statuses, *, privacy="private"):
        self._statuses = list(statuses)
        self._privacy = privacy
        self.verify_calls = 0
        self.poll_calls = 0
        self.deleted: list[str] = []
        self._gone = False

    def upload_private(self, path, title):
        return "yt-smoke"

    def verify(self, video_id):
        self.verify_calls += 1
        if self._gone:
            return {"status": "not_found", "privacy": None, "duration_sec": None}
        self.poll_calls += 1
        status = self._statuses.pop(0) if self._statuses else "uploaded"
        return {"status": status, "privacy": self._privacy, "duration_sec": 5.0}

    def delete(self, video_id):
        self.deleted.append(video_id)
        self._gone = True


def test_smoke_polls_until_processed_then_deletes(tmp_path):
    from app.modules.journal import offload_smoke

    video = tmp_path / "smoke.mp4"
    video.write_bytes(b"tiny")
    yt = _PollingYt(["uploaded", "uploaded", "processed"])
    clock = _FakeClock()

    code = offload_smoke.run_smoke(
        yt, video, sleep=clock.sleep, monotonic=clock.monotonic
    )

    assert code == 0
    assert yt.poll_calls == 3  # uploaded, uploaded, processed
    assert clock.sleeps == [10, 10]  # ~10s cadence, no real waiting
    assert yt.deleted == ["yt-smoke"]


def test_smoke_poll_timeout_reports_last_status(tmp_path, capsys):
    from app.modules.journal import offload_smoke

    video = tmp_path / "smoke.mp4"
    video.write_bytes(b"tiny")
    yt = _PollingYt([])  # never processes
    clock = _FakeClock()

    code = offload_smoke.run_smoke(
        yt,
        video,
        poll_timeout_sec=30,
        poll_interval_sec=10,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert code == 1
    assert yt.poll_calls == 4  # t=0,10,20,30 with a 30s timeout
    out = capsys.readouterr()
    assert "not processed within 30s" in (out.out + out.err)
    assert "uploaded" in (out.out + out.err)
    assert "private" in (out.out + out.err)


def test_smoke_poll_fails_fast_on_non_private(tmp_path):
    from app.modules.journal import offload_smoke

    video = tmp_path / "smoke.mp4"
    video.write_bytes(b"tiny")
    yt = _PollingYt(["uploaded"], privacy="public")
    clock = _FakeClock()

    code = offload_smoke.run_smoke(
        yt,
        video,
        poll_timeout_sec=180,
        poll_interval_sec=10,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert code == 1
    assert yt.poll_calls == 1  # fail fast, no further polling
    assert clock.sleeps == []


def test_smoke_generate_test_video_5s_with_audio(tmp_path, monkeypatch):
    from app.modules.journal import offload_smoke

    captured: dict = {}

    class _Proc:
        returncode = 0
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        Path(cmd[-1]).write_bytes(b"clip")
        return _Proc()

    monkeypatch.setattr(offload_smoke, "_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(offload_smoke.subprocess, "run", fake_run)

    dest = offload_smoke.generate_test_video(tmp_path / "smoke.mp4")

    assert dest.exists()
    joined = " ".join(captured["cmd"])
    assert "testsrc2=size=320x240" in joined
    assert "duration=5" in joined
    assert "sine=" in joined
    assert "libx264" in joined
    assert "aac" in joined


def test_smoke_run_with_fake_yt(tmp_path):
    from app.modules.journal import offload_smoke

    video = tmp_path / "smoke.mp4"
    video.write_bytes(b"tiny")
    yt = FakeYt()
    assert offload_smoke.run_smoke(yt, video) == 0
    assert yt.deleted == ["yt-1"]  # smoke deletes its test video


def test_smoke_polls_until_delete_is_visible(tmp_path):
    from app.modules.journal import offload_smoke

    class _DelayedDeleteYt:
        def __init__(self):
            self.deleted = False
            self.after_delete_polls = 0

        def upload_private(self, path, title):
            return "yt-delayed"

        def verify(self, video_id):
            if self.deleted:
                self.after_delete_polls += 1
                if self.after_delete_polls >= 2:
                    return {"status": "not_found", "privacy": None, "duration_sec": None}
            return {"status": "processed", "privacy": "private", "duration_sec": 5.0}

        def delete(self, video_id):
            self.deleted = True

    video = tmp_path / "smoke.mp4"
    video.write_bytes(b"tiny")
    yt = _DelayedDeleteYt()
    clock = _FakeClock()
    code = offload_smoke.run_smoke(
        yt, video, sleep=clock.sleep, monotonic=clock.monotonic
    )
    assert code == 0
    assert clock.sleeps == [2.0]
