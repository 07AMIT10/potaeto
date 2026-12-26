"""Nightly encrypted offsite backup + backup tombstones (spec §8.3/§10.8).

Per entry: build a staging bundle (audio, transcript JSON+txt, summary
JSON, manifest with segment hashes, DB row JSON, youtube_video_id),
Fernet-encrypt it, upload to ``journal-backup/<entry_id>/<sha256>.enc``
(per-entry objects give the <=7-day purge granularity), read it back and
verify the manifest hashes, and only then ``mark_backup_verified``.

Duck-typed seams: ``repo.backup_candidates()/get_entry()/mark_backup_verified()``,
``paths`` as in ``offload`` (plus optional ``audio_path(entry_id)``), and an
S3-shaped client (boto3 interface). Free-tier S3-compatible storage only.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import shutil
import zipfile
from collections.abc import Mapping
from pathlib import Path

from app.modules.journal.offload import (
    _as_dict,
    _entry_video_dir,
    _explicit_path,
    _get_entry,
    _segment_files,
    _staging_dir,
    _subdir,
    journal_config,
)

logger = logging.getLogger(__name__)

__all__ = [
    "BackupError",
    "build_entry_bundle",
    "decrypt_bundle",
    "drain",
    "drain_tombstones",
    "encrypt_bundle",
    "journal_config",
    "make_s3_client",
    "purge_entry",
    "upload_entry_bundle",
    "verify_entry_bundle",
]


class BackupError(RuntimeError):
    """Backup verification failed; the entry must not be marked verified."""


def _object_prefix(entry_id: str) -> str:
    return f"journal-backup/{entry_id}/"


def _load_key(key_file) -> bytes:
    if isinstance(key_file, (bytes, bytearray)):
        return bytes(key_file).strip()
    path = Path(str(key_file)).expanduser()
    try:
        mode = path.stat().st_mode & 0o777
    except OSError as exc:
        raise BackupError(f"backup key file unreadable: {path}") from exc
    if mode & 0o077:
        logger.warning("backup key file %s is not mode 0600 (mode=%o); fix permissions",
                       path, mode)
    key = path.read_bytes().strip()
    if not key:
        raise BackupError(f"backup key file is empty: {path}")
    return key


def _audio_dir(paths) -> Path:
    return _subdir(paths, ("audio_dir", "audio"), "audio")


def _find_audio(paths, entry: Mapping) -> Path | None:
    explicit = _explicit_path(paths, entry, ("audio_path", "audio_file"))
    if explicit is not None:
        return explicit if explicit.is_file() else None
    method = getattr(paths, "audio_path", None) if not isinstance(paths, Mapping) else None
    if callable(method):
        try:
            candidate = Path(method(str(entry.get("id", ""))))
            if candidate.is_file():
                return candidate
        except Exception as exc:  # noqa: BLE001 - duck method, different signature
            logger.debug("paths.audio_path duck call failed: %s", exc)
    audio_dir = _audio_dir(paths)
    entry_id = str(entry.get("id", ""))
    for name in (f"{entry_id}.opus", f"{entry_id}.ogg", f"{entry_id}.wav",
                 f"{entry_id}.m4a", f"{entry_id}.mp3"):
        candidate = audio_dir / name
        if candidate.is_file():
            return candidate
    per_entry = audio_dir / entry_id
    if per_entry.is_dir():
        files = _segment_files(per_entry)
        if files:
            return files[0]
    return None


def _find_named(paths, entry: Mapping, subdir_names, default_subdir, filenames, explicit_keys) -> Path | None:
    explicit = _explicit_path(paths, entry, explicit_keys)
    if explicit is not None and explicit.is_file():
        return explicit
    folder = _subdir(paths, subdir_names, default_subdir)
    entry_id = str(entry.get("id", ""))
    for template in filenames:
        candidate = folder / template.format(entry_id=entry_id)
        if candidate.is_file():
            return candidate
    per_entry = folder / entry_id
    if per_entry.is_dir():
        for template in filenames:
            candidate = per_entry / template.format(entry_id=entry_id)
            if candidate.is_file():
                return candidate
    return None


def _entry_segments(paths, entry: Mapping) -> list[dict]:
    segments = []
    raw = entry.get("segments")
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, Mapping):
                segments.append({
                    "seq": item.get("seq"),
                    "sha256": item.get("sha256"),
                    "bytes": item.get("bytes") or item.get("nbytes"),
                    "ext": item.get("ext") or item.get("codec"),
                })
    folder = _entry_video_dir(paths, entry)
    for path in _segment_files(folder):
        segments.append({
            "seq": None,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "bytes": path.stat().st_size,
            "name": path.name,
        })
    return segments


def _jsonable(value):
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (bytes, bytearray)):
        return {"_bytes_sha256": hashlib.sha256(bytes(value)).hexdigest()}
    return str(value)


def _build_bundle_from_entry(entry: Mapping, paths) -> Path:
    entry_id = str(entry.get("id", ""))
    if not entry_id:
        raise BackupError("entry has no id")
    # Audio must exist (resolved from the entry's audio_path via the
    # JournalPaths tree, else the canonical audio location) — a bundle
    # without audio must never verify or mark the entry backed up.
    audio = _find_audio(paths, entry)
    if audio is None:
        raise BackupError(
            f"journal backup: entry {entry_id} has no audio file; refusing to bundle"
        )
    bundle = _staging_dir(paths) / entry_id
    if bundle.exists():
        shutil.rmtree(bundle)
    bundle.mkdir(parents=True, exist_ok=True)

    def add(source: Path, rel: str) -> None:
        dest = bundle / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)

    add(audio, f"audio{audio.suffix}")
    # Transcript: file(s) preferred, inline entry fields as fallback.
    transcript_json = _find_named(
        paths, entry, ("transcripts_dir", "transcript_dir", "transcripts"), "transcripts",
        ("{entry_id}.json", "transcript.json"),
        ("transcript_json_path", "transcript_words_path"),
    )
    transcript_txt = _find_named(
        paths, entry, ("transcripts_dir", "transcript_dir", "transcripts"), "transcripts",
        ("{entry_id}.txt", "transcript.txt"),
        ("transcript_txt_path", "transcript_text_path"),
    )
    # Real repo columns: transcript_text (str) and transcript_words_json
    # (a JSON string) — legacy ``transcript``/``transcript_json`` fields
    # remain as fallbacks for older fakes/fixtures.
    inline_transcript = entry.get("transcript_text")
    if not isinstance(inline_transcript, str):
        inline_transcript = entry.get("transcript")
    if transcript_txt is None and isinstance(inline_transcript, str):
        transcript_txt = bundle / "transcript.txt"
        transcript_txt.write_text(str(inline_transcript), encoding="utf-8")
    elif transcript_txt is not None:
        add(transcript_txt, "transcript.txt")
    if transcript_json is not None:
        add(transcript_json, "transcript.json")
    elif (
        entry.get("transcript_words_json") is not None
        or entry.get("transcript_json") is not None
        or entry.get("transcript_words") is not None
    ):
        raw_words = entry.get("transcript_words_json")
        if raw_words is None:
            raw_words = entry.get("transcript_json") or entry.get("transcript_words")
        if isinstance(raw_words, str):
            (bundle / "transcript.json").write_text(raw_words, encoding="utf-8")
        else:
            (bundle / "transcript.json").write_text(
                json.dumps(_jsonable(raw_words)),
                encoding="utf-8",
            )
    summary = _find_named(
        paths, entry, ("summaries_dir", "summary_dir", "summaries"), "summaries",
        ("{entry_id}.json", "summary.json"),
        ("summary_json_path", "summary_path"),
    )
    if summary is not None:
        add(summary, "summary.json")
    elif entry.get("summary_json") is not None or entry.get("summary") is not None:
        # Real rows store summary_json as a JSON string: write it as-is.
        # json.dumps() on that string would double-encode it into a JSON
        # string literal instead of the summary object.
        raw_summary = entry.get("summary_json") or entry.get("summary")
        if isinstance(raw_summary, str):
            if raw_summary:
                (bundle / "summary.json").write_text(raw_summary, encoding="utf-8")
        else:
            (bundle / "summary.json").write_text(
                json.dumps(_jsonable(raw_summary)),
                encoding="utf-8",
            )
    manifest_source = _explicit_path(paths, entry, ("manifest_path",))
    if manifest_source is not None and manifest_source.is_file():
        add(manifest_source, "source-manifest.json")
    (bundle / "entry.json").write_text(
        json.dumps(_jsonable(entry), sort_keys=True), encoding="utf-8")

    files = {}
    for path in sorted(p for p in bundle.rglob("*") if p.is_file()):
        rel = path.relative_to(bundle).as_posix()
        files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest = {
        "entry_id": entry_id,
        "captured_at": entry.get("captured_at"),
        "duration_sec": entry.get("duration_sec"),
        "youtube_video_id": entry.get("youtube_video_id"),
        "segments": _entry_segments(paths, entry),
        "files": files,
    }
    (bundle / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True), encoding="utf-8")
    return bundle


def build_entry_bundle(repo, paths, entry_id) -> Path:
    """Stage one entry's bundle under the backup-staging dir; return its path."""
    entry = _get_entry(repo, str(entry_id))
    if entry is None:
        raise BackupError(f"entry not found: {entry_id}")
    return _build_bundle_from_entry(entry, paths)


def _archive_bundle(bundle_dir: Path) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(p for p in bundle_dir.rglob("*") if p.is_file()):
            rel = path.relative_to(bundle_dir).as_posix()
            info = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o600 << 16
            archive.writestr(info, path.read_bytes())
    return buffer.getvalue()


def encrypt_bundle(bundle_dir, key_file) -> bytes:
    """Fernet-encrypt the bundle directory (key file should be mode 0600)."""
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise BackupError("cryptography is not installed; run modules/journal/docs/setup.md") from exc
    data = _archive_bundle(Path(bundle_dir))
    return Fernet(_load_key(key_file)).encrypt(data)


def decrypt_bundle(data: bytes, key_file) -> dict[str, bytes]:
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except ImportError as exc:
        raise BackupError("cryptography is not installed; run modules/journal/docs/setup.md") from exc
    try:
        plain = Fernet(_load_key(key_file)).decrypt(bytes(data))
    except InvalidToken as exc:
        raise BackupError("bundle decrypt failed (wrong key or tampered data)") from exc
    except Exception as exc:
        raise BackupError(f"bundle decrypt failed: {exc}") from exc
    try:
        with zipfile.ZipFile(io.BytesIO(plain)) as archive:
            return {name: archive.read(name) for name in archive.namelist()}
    except zipfile.BadZipFile as exc:
        raise BackupError("decrypted bundle is not a valid archive") from exc


def upload_entry_bundle(s3, bucket: str, entry_id: str, data: bytes) -> str:
    """Upload to journal-backup/<entry_id>/<sha256(encrypted)>.enc; return sha."""
    sha = hashlib.sha256(bytes(data)).hexdigest()
    s3.put_object(Bucket=bucket, Key=f"{_object_prefix(entry_id)}{sha}.enc", Body=bytes(data))
    return sha


def verify_entry_bundle(s3, bucket: str, entry_id: str, sha: str, key_file) -> bool:
    """Head + read-back: sha must match, decrypt must pass, manifest hashes must match."""
    key = f"{_object_prefix(entry_id)}{sha}.enc"
    try:
        s3.head_object(Bucket=bucket, Key=key)
    except Exception as exc:
        raise BackupError(f"backup object missing: {key}") from exc
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except Exception as exc:
        raise BackupError(f"backup object unreadable: {key}") from exc
    if hashlib.sha256(bytes(body)).hexdigest() != sha:
        raise BackupError("backup object sha256 mismatch (tampered or wrong object)")
    files = decrypt_bundle(bytes(body), key_file)
    if "manifest.json" not in files:
        raise BackupError("decrypted bundle has no manifest.json")
    try:
        manifest = json.loads(files["manifest.json"])
    except (TypeError, ValueError) as exc:
        raise BackupError("bundle manifest is not valid JSON") from exc
    if str(manifest.get("entry_id")) != str(entry_id):
        raise BackupError("bundle manifest entry_id mismatch")
    for rel, digest in (manifest.get("files") or {}).items():
        if rel not in files:
            raise BackupError(f"bundle missing file listed in manifest: {rel}")
        if hashlib.sha256(files[rel]).hexdigest() != digest:
            raise BackupError(f"bundle file hash mismatch: {rel}")
    return True


def _list_prefix(s3, bucket: str, entry_id: str) -> list[str]:
    keys = []
    token = None
    while True:
        kwargs = {"Bucket": bucket, "Prefix": _object_prefix(entry_id)}
        if token:
            kwargs["ContinuationToken"] = token
        response = s3.list_objects_v2(**kwargs)
        keys.extend(obj["Key"] for obj in response.get("Contents") or [])
        if not response.get("IsTruncated"):
            return keys
        token = response.get("NextContinuationToken")
        if not token:
            return keys


def purge_entry(s3, bucket: str, entry_id: str) -> int:
    """Delete every object under the entry prefix (tombstone drain)."""
    keys = _list_prefix(s3, bucket, entry_id)
    if not keys:
        return 0
    s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": k} for k in keys]})
    return len(keys)


def make_s3_client(config=None):
    """Build a boto3 S3 client from journal config (lazy boto3 import)."""
    cfg = journal_config(config)
    try:
        import boto3
    except ImportError as exc:
        raise BackupError("boto3 is not installed; run modules/journal/docs/setup.md") from exc
    return boto3.client(
        "s3",
        endpoint_url=cfg.journal_backup_endpoint_url or None,
        region_name=cfg.journal_backup_region or None,
        aws_access_key_id=cfg.journal_backup_access_key_id or None,
        aws_secret_access_key=cfg.journal_backup_secret_access_key or None,
    )


def _resolve_bucket_key(bucket, key_file, config, s3_factory):
    cfg = journal_config(config)
    bucket = bucket or cfg.journal_backup_bucket or getattr(s3_factory, "bucket", "")
    key_file = key_file or cfg.journal_backup_key_file or getattr(s3_factory, "key_file", "")
    return bucket, key_file


def _make_client(s3_factory, config=None):
    try:
        return s3_factory()
    except TypeError:
        return s3_factory(config)


def drain(repo, paths, s3_factory, *, bucket=None, key_file=None, config=None) -> dict:
    """Back up candidates oldest-first; mark verified only after read-back."""
    bucket, key_file = _resolve_bucket_key(bucket, key_file, config, s3_factory)
    if not bucket:
        raise BackupError("journal backup bucket not configured (see modules/journal/docs/setup.md)")
    if not key_file:
        raise BackupError("journal backup key file not configured (see modules/journal/docs/setup.md)")
    s3 = _make_client(s3_factory, config)
    backed_up: list[str] = []
    failed: list[str] = []
    errors: list[dict] = []
    for raw in repo.backup_candidates():
        entry = _as_dict(raw)
        entry_id = str(entry.get("id", ""))
        bundle: Path | None = None
        try:
            bundle = _build_bundle_from_entry(entry, paths)
            data = encrypt_bundle(bundle, key_file)
            sha = upload_entry_bundle(s3, bucket, entry_id, data)
            verify_entry_bundle(s3, bucket, entry_id, sha, key_file)
            repo.mark_backup_verified(entry_id)
            backed_up.append(entry_id)
        except Exception as exc:  # noqa: BLE001 - per-entry isolation
            logger.warning("journal backup failed for %s: %s", entry_id, exc)
            failed.append(entry_id)
            errors.append({"entry_id": entry_id, "error": str(exc)})
        finally:
            if bundle is not None:
                shutil.rmtree(bundle, ignore_errors=True)
    return {"backed_up": backed_up, "failed": failed, "errors": errors}


def drain_tombstones(repo, s3, *, bucket: str) -> dict:
    """Backup tombstones: purge prefix, confirm empty, only then mark done."""
    done: list[str] = []
    failed: list[str] = []
    errors: list[dict] = []
    for raw in repo.pending_tombstones():
        tombstone = _as_dict(raw)
        if str(tombstone.get("kind") or tombstone.get("type") or "") != "backup":
            continue
        tid = str(tombstone.get("id") or tombstone.get("tombstone_id") or "")
        entry_id = str(tombstone.get("entry_id") or "")
        try:
            purge_entry(s3, bucket, entry_id)
            remaining = _list_prefix(s3, bucket, entry_id)
            if remaining:
                raise BackupError(f"backup prefix not empty after purge: {remaining[:3]}")
            repo.mark_tombstone_done(tid)
            done.append(tid)
        except Exception as exc:  # noqa: BLE001 - tombstone stays pending
            logger.warning("backup tombstone %s failed: %s", tid, exc)
            failed.append(tid)
            errors.append({"tombstone_id": tid, "error": str(exc)})
    return {"done": done, "failed": failed, "errors": errors}


def main() -> int:
    """Nightly backup job: tombstones -> backup drain -> prune (spec §8.3 order)."""
    logging.basicConfig(level=logging.INFO)
    cfg = journal_config()
    if not cfg.backup_configured:
        message = ("Journal backup is not configured; queue holds. "
                   "Run modules/journal/docs/setup.md first.")
        logger.warning(message)
        print(message)
        return 0
    try:
        from app.config import get_settings
        from app.db.connection import connect_db
        from app.modules.journal.repo import JournalRepo
        from app.modules.journal.offload import _journal_paths, prune_local_videos

        settings = get_settings()
        db_path = Path(str(getattr(settings, "db_path", "data/potaeto.db")))
        root = db_path.expanduser().parent / "journal" if str(db_path) != ":memory:" else Path("data/journal")
        conn = connect_db(db_path)
        try:
            repo = JournalRepo(conn)
            paths = _journal_paths(root)
            s3 = make_s3_client(cfg)
            tombs = drain_tombstones(repo, s3, bucket=cfg.journal_backup_bucket)
            result = drain(repo, paths, lambda: s3,
                           bucket=cfg.journal_backup_bucket,
                           key_file=cfg.journal_backup_key_file)
            pruned = prune_local_videos(repo, paths)
            logger.info("journal backup: %s; tombstones: %s; pruned: %s", result, tombs, pruned)
            print(f"journal backup backed_up={result['backed_up']} failed={result['failed']} pruned={pruned}")
            return 0
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.error("journal backup job failed: %s", exc)
        print(f"journal backup job failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
