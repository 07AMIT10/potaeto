"""Durable ingest worker for scans and uploads.

Mirrors the scheduler's lease pattern: one conditional claim, a short lease,
and idempotent stage writes. A single worker is expected, but a second one is
safe because only the claim winner runs.
"""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Callable

from app.db.repositories.base import load_json
from app.modules.library.repo import (
    AssetRepo,
    ChapterRepo,
    RecordingRepo,
    WorkRepo,
)
from app.modules.library.repo_ingest import ImportEventRepo, ImportRepo
from app.modules.library.repo_media_variants import MediaVariantRepo
from app.modules.library.capabilities import MediaCapabilities
from app.modules.library.probe import mime_for, probe_file
from app.modules.library.scan import ScanFile, ScanGroup, scan_roots
from app.modules.library.settings import LibrarySettings
from app.modules.library.storage import LibraryPaths

ProbeFn = Callable[[Path, MediaCapabilities], object]

_SLUG = re.compile(r"[^A-Za-z0-9._-]+")


def _slug(value: str) -> str:
    cleaned = _SLUG.sub("-", value).strip("-._")
    return cleaned[:80] or "chapter"


def _chapter_title(group: ScanGroup, scan_file: ScanFile) -> str:
    """Prefer the recording's own chapter number over a shared album tag.

    Chapter-per-file rips usually carry the album title in every ID3 title
    frame. When all files in the group share one title, derive the label from
    the filename number (``002.mp3`` -> ``Chapter 2``) instead.
    """
    if len(group.files) > 1:
        titles = [item.title for item in group.files]
        same_title = len(set(titles)) == 1
        numeric_titles = all(re.fullmatch(r"\D*\d+\D*", title) for title in titles)
        if same_title or numeric_titles:
            match = re.search(r"(\d+)", scan_file.path.stem)
            if match:
                return f"Chapter {int(match.group(1))}"
    return scan_file.title


class LibraryIngestWorker:
    def __init__(
        self,
        db,
        settings: LibrarySettings,
        caps: MediaCapabilities,
        *,
        paths: LibraryPaths | None = None,
        probe_fn=probe_file,
        lease_owner: str | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.caps = caps
        self.paths = paths or LibraryPaths(settings.root)
        self.probe_fn = probe_fn
        self.lease_owner = lease_owner or f"library-{os.getpid()}"
        self.imports = ImportRepo(db)
        self.events = ImportEventRepo(db)
        self.works = WorkRepo(db)
        self.recordings = RecordingRepo(db)
        self.chapters = ChapterRepo(db)
        self.assets = AssetRepo(db)
        self.transcodes = MediaVariantRepo(db)

    def run_once(self) -> int:
        row = self.imports.claim_next(self.lease_owner)
        if row is None:
            return 0
        import_id = row["id"]
        try:
            if row["kind"] == "scan":
                self._run_scan(row)
            elif row["kind"] == "upload":
                self._run_upload(row)
            elif row["kind"] == "librivox":
                self._run_librivox(row)
            else:
                raise ValueError(f"unknown import kind: {row['kind']}")
        except Exception as exc:  # noqa: BLE001 - recorded on the import row
            self.events.append(import_id, "error", {"error": str(exc)})
            self.imports.fail(import_id, str(exc), retry=False)
        return 1

    def run_forever(self, stop: threading.Event | None = None, *, poll_seconds: float = 2.0) -> None:
        while stop is None or not stop.is_set():
            if self.run_once() == 0:
                time.sleep(poll_seconds)

    def _run_scan(self, row) -> None:
        import_id = row["id"]
        params = load_json(row["params_json"]) or {}
        raw_roots = params.get("roots") or [str(p) for p in self.settings.scan_roots]
        roots = [Path(p) for p in raw_roots]
        self.imports.set_stage(import_id, "scanning", progress=5)
        self.events.append(import_id, "stage", {"stage": "scanning"})
        plan = scan_roots(roots, caps=self.caps, probe_fn=self.probe_fn)
        for group in plan.groups:
            self._persist_group(group, row["user_id"], import_id)
        counts = {
            "groups": len(plan.groups),
            "chapters": sum(len(group.files) for group in plan.groups),
            "skipped": len(plan.skipped),
        }
        self.imports.finish(import_id, counts=counts)
        self.events.append(import_id, "done", counts)

    def _persist_group(
        self, group: ScanGroup, user_id: str, import_id: str | None = None
    ) -> str:
        # A rescan of the same folder must not create a second work. The first
        # file's asset identifies the recording that already owns these paths;
        # reuse it (and its work) when it belongs to the requesting user.
        work_id: str | None = None
        recording_id: str | None = None
        if group.files:
            existing = self.assets.find_by_source("local", str(group.files[0].path))
            if existing is not None:
                recording = self.recordings.get(existing["recording_id"])
                if recording is not None:
                    work = self.works.get(recording["work_id"], user_id=user_id)
                    if work is not None:
                        work_id = work["id"]
                        recording_id = recording["id"]
                        self.works.update(
                            work_id,
                            {
                                "title": group.title,
                                "author": group.author,
                                "narrator": group.narrator,
                            },
                        )
                        self.recordings.update(
                            recording_id,
                            {"title": group.title, "narrator": group.narrator},
                        )

        if work_id is None or recording_id is None:
            work_id = self.works.create(
                user_id=user_id,
                title=group.title,
                author=group.author,
                narrator=group.narrator,
                source="personal",
            )
            recording_id = self.recordings.create(
                work_id, source="personal", title=group.title, narrator=group.narrator
            )
        chapter_ids = self.chapters.replace_for_recording(
            recording_id,
            [
                {
                    "title": _chapter_title(group, scan_file),
                    "start_seconds": 0,
                    "end_seconds": scan_file.duration_seconds,
                }
                for scan_file in group.files
            ],
        )
        total = 0.0
        asset_ids: list[str] = []
        for index, (scan_file, chapter_id) in enumerate(zip(group.files, chapter_ids)):
            try:
                size = scan_file.path.stat().st_size
            except OSError:
                size = 0
            asset_ids.append(
                self.assets.upsert(
                    recording_id,
                    chapter_id=chapter_id,
                    source_kind="local",
                    source_ref=str(scan_file.path),
                    mime_type=mime_for(scan_file.path),
                    bytes=size,
                    duration_seconds=scan_file.duration_seconds,
                    seq=index,
                )
            )
            total += scan_file.duration_seconds
        if len(asset_ids) == 1:
            self._enqueue_transcode(asset_ids[0], "scan", import_id)
        self.recordings.update_totals(recording_id, total, len(group.files))
        self.works.update(
            work_id, {"total_seconds": total, "chapter_count": len(group.files)}
        )
        return work_id

    def _enqueue_transcode(
        self, asset_id: str, kind: str, import_id: str | None = None
    ) -> None:
        """Queue a derivative without letting a queue error block the import."""
        try:
            self.transcodes.enqueue(asset_id, params={"kind": kind})
        except Exception as exc:  # noqa: BLE001 - recorded, import still succeeds
            if import_id is not None:
                self.events.append(
                    import_id, "transcode_error", {"error": str(exc)}
                )

    def _run_upload(self, row) -> None:
        import_id = row["id"]
        params = load_json(row["params_json"]) or {}
        staged = Path(str(params.get("staged_path", "")))
        incoming = (self.paths.root / "incoming").resolve()
        if not staged.exists():
            raise FileNotFoundError("staged upload is missing")
        if not staged.resolve().is_relative_to(incoming):
            raise ValueError("staged upload is outside the incoming directory")

        title = str(params.get("title") or staged.stem)
        author = params.get("author")
        probe = self.probe_fn(staged, self.caps)

        work_id = self.works.create(
            title=title, author=author, source="personal", user_id=row["user_id"]
        )
        recording_id = self.recordings.create(
            work_id, source="personal", title=title
        )
        ext = staged.suffix.lower()
        rel_path = f"works/{work_id}/001-{_slug(title)}{ext}"
        destination = self.paths.managed_path(rel_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged, destination)

        duration = float(getattr(probe, "duration_seconds", 0.0) or 0.0)
        chapter_ids = self.chapters.replace_for_recording(
            recording_id,
            [
                {
                    "title": title,
                    "start_seconds": 0,
                    "end_seconds": duration,
                }
            ],
        )
        asset_id = self.assets.upsert(
            recording_id,
            chapter_id=chapter_ids[0],
            source_kind="local",
            source_ref=rel_path,
            mime_type=mime_for(destination),
            bytes=destination.stat().st_size,
            duration_seconds=duration,
            sha256=params.get("sha256"),
            seq=0,
        )
        self._enqueue_transcode(asset_id, "upload", import_id)
        self.recordings.update_totals(recording_id, duration, 1)
        self.works.update(work_id, {"total_seconds": duration, "chapter_count": 1})
        counts = {"groups": 1, "chapters": 1}
        self.imports.finish(import_id, work_id=work_id, counts=counts)
        self.events.append(import_id, "done", counts)

    def _run_librivox(self, row) -> None:
        import httpx

        from app.modules.library.ingest.librivox import LibriVoxClient, LibriVoxImportAdapter

        import_id = row["id"]
        params = load_json(row["params_json"]) or {}
        remote_id = row["remote_id"] or params.get("remote_id")
        if not remote_id:
            raise ValueError("librivox import is missing a remote_id")
        self.imports.set_stage(import_id, "fetching", progress=10)
        self.events.append(import_id, "stage", {"stage": "fetching"})
        with httpx.Client() as http:
            client = LibriVoxClient(
                http,
                base_url=self.settings.librivox_api_base,
                timeout=self.settings.librivox_timeout_sec,
            )
            work_id = LibriVoxImportAdapter(self.db, client).import_book(
                str(remote_id), user_id=row["user_id"]
            )
        counts = {"work_id": work_id}
        self.imports.finish(import_id, work_id=work_id, counts=counts)
        self.events.append(import_id, "done", counts)
