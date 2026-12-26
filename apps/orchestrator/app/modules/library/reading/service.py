"""Reading-sync service: import text, ingest positions, plan, and payloads.

The service is the only layer that reads the map cache and resolves audio
durations. The API and agent tools stay thin, and neither ever writes to the
Kindle: ``to_kindle`` returns a base64 sidecar plus annotation text for a USB
watcher or the Kindle-side scriptlet to apply.
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.modules.library.repo import (
    AssetRepo,
    ChapterRepo,
    RecordingRepo,
    WorkRepo,
)
from app.modules.library.repo_listening import ProgressRepo as ListeningProgressRepo
from app.modules.library.repo_reading import (
    ReadingProgress,
    ReadingProgressRepo,
    ReadingTextSource,
    TextSourceRepo,
)
from app.modules.library.reading.kindle import (
    parse_annotation,
    patch_payload,
    read_azw3f_bytes,
)
from app.modules.library.reading.mapping import TextAudioMap
from app.modules.library.reading.settings import ReadingSettings, reading_settings
from app.modules.library.reading.text import (
    TextMap,
    extract_text_source,
    read_text_map,
    text_format_for_path,
    write_text_map,
)

_MAX_ANCHORS = 500


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _clock(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    total = max(0, round(float(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class ReadingService:
    """User-scoped reading state for one work."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        settings: ReadingSettings | None = None,
        manual_anchors: list[dict[str, Any]] | None = None,
        audio_end_seconds: float | None = None,
    ) -> None:
        self.conn = conn
        self.settings = settings or reading_settings()
        self.sources = TextSourceRepo(conn)
        self.progress = ReadingProgressRepo(conn)
        self.works = WorkRepo(conn)
        self.recordings = RecordingRepo(conn)
        self.assets = AssetRepo(conn)
        self.chapters = ChapterRepo(conn)
        self.listening = ListeningProgressRepo(conn)
        self._anchors_override = manual_anchors
        self._audio_end_override = audio_end_seconds

    # -- ownership / paths ---------------------------------------------

    def _work(self, user_id: str, work_id: str) -> sqlite3.Row:
        work = self.works.get(work_id, user_id=user_id)
        if work is None:
            raise LookupError("work_not_found")
        return work

    def _roots(self) -> list[Path]:
        roots = [Path(root).expanduser().resolve() for root in self.settings.scan_roots]
        root = Path(self.settings.root).expanduser().resolve()
        if root not in roots:
            roots.append(root)
        return roots

    def _resolve_import_path(self, path: str | Path) -> tuple[Path, Path]:
        raw = Path(path).expanduser()
        roots = self._roots()
        candidates: list[Path] = []
        if raw.is_absolute():
            candidates.append(raw)
        else:
            candidates.extend(root / raw for root in roots)
        for candidate in candidates:
            try:
                resolved = candidate.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if not resolved.is_file():
                continue
            if text_format_for_path(resolved) is None:
                continue
            for root in roots:
                try:
                    resolved.relative_to(root)
                except ValueError:
                    continue
                return resolved, root
        raise ValueError("text path is outside the configured reading roots")

    def _cache_path(self, work_id: str, fmt: str) -> tuple[str, Path]:
        relative = f"{work_id}/{fmt}/map.json"
        return relative, Path(self.settings.root).expanduser().resolve() / relative

    # -- import ---------------------------------------------------------

    def import_text(
        self, user_id: str, work_id: str, path: str | Path
    ) -> ReadingTextSource:
        """Extract and cache a text map. Idempotent on ``(user, work, format)``."""
        work = self._work(user_id, work_id)
        resolved, root = self._resolve_import_path(path)
        fmt = text_format_for_path(resolved)
        if fmt is None:
            raise ValueError("unsupported text format")
        if fmt in {"azw3", "mobi"} and not self.settings.azw3_enabled:
            raise ValueError(
                "AZW3/MOBI extraction is disabled (set POTAETO_KINDLEUNPACK)"
            )
        try:
            text_map = extract_text_source(resolved, work_id=work_id, kindhint=fmt)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"text extraction failed ({type(exc).__name__})") from exc

        text_map.format = fmt
        if not text_map.title:
            text_map.title = str(work["title"] or "")
        if not text_map.author:
            text_map.author = str(work["author"] or "")

        relative_source = resolved.relative_to(root).as_posix()
        cache_relative, cache_absolute = self._cache_path(work_id, fmt)
        write_text_map(cache_absolute, text_map)
        return self.sources.upsert(
            user_id,
            work_id,
            format=fmt,
            source_path=relative_source,
            cache_path=cache_relative,
            title=text_map.title,
            author=text_map.author,
            asin=text_map.asin,
            total_chars=text_map.total_chars,
            total_bytes=text_map.total_bytes,
            chapter_count=text_map.chapter_count,
        )

    def get_text_source(
        self, user_id: str, work_id: str, *, format: str | None = None
    ) -> ReadingTextSource | None:
        self._work(user_id, work_id)
        return self.sources.get(user_id, work_id, format=format)

    def load_map(self, source: ReadingTextSource) -> TextMap:
        path = Path(self.settings.root).expanduser().resolve() / source.cache_path
        if not path.is_file():
            raise LookupError("text_map_missing")
        try:
            return read_text_map(path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise LookupError("text_map_unreadable") from exc

    # -- anchors --------------------------------------------------------

    def _anchors_path(self, work_id: str) -> Path:
        return (
            Path(self.settings.root).expanduser().resolve()
            / work_id
            / "anchors.json"
        )

    def set_anchors(
        self,
        user_id: str,
        work_id: str,
        anchors: list[dict[str, Any]],
        *,
        audio_end_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Persist manual chapter anchors (silence-detected starts)."""
        self._work(user_id, work_id)
        cleaned = self._clean_anchors(anchors)
        payload: dict[str, Any] = {"anchors": cleaned}
        if audio_end_seconds is not None:
            payload["audio_end_seconds"] = max(0.0, float(audio_end_seconds))
        destination = self._anchors_path(work_id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        fd, temporary = tempfile.mkstemp(
            prefix=".anchors.", dir=destination.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        return {"anchors": cleaned, "audio_end_seconds": audio_end_seconds}

    def get_anchors(
        self, user_id: str, work_id: str
    ) -> tuple[list[dict[str, Any]], float | None]:
        self._work(user_id, work_id)
        path = self._anchors_path(work_id)
        if not path.is_file():
            return [], None
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return [], None
        if isinstance(data, list):
            return self._clean_anchors(data), None
        anchors = data.get("anchors") if isinstance(data, dict) else []
        end = data.get("audio_end_seconds") if isinstance(data, dict) else None
        return self._clean_anchors(anchors or []), (
            float(end) if end is not None else None
        )

    @staticmethod
    def _clean_anchors(anchors: Any) -> list[dict[str, Any]]:
        if anchors is None:
            return []
        if not isinstance(anchors, list):
            raise ValueError("anchors must be a list")  # noqa: TRY004
        if len(anchors) > _MAX_ANCHORS:
            raise ValueError(f"at most {_MAX_ANCHORS} anchors are accepted")
        cleaned: list[dict[str, Any]] = []
        for item in anchors:
            if not isinstance(item, dict):
                raise ValueError("each anchor must be an object")  # noqa: TRY004
            seconds = item.get("audio_seconds", item.get("seconds"))
            try:
                value = float(seconds)
            except (TypeError, ValueError) as exc:
                raise ValueError("anchor audio_seconds must be a number") from exc
            if value < 0:
                raise ValueError("anchor audio_seconds must be non-negative")
            anchor: dict[str, Any] = {"audio_seconds": value}
            for key in ("chapter_no", "book_chapter_no"):
                if item.get(key) is not None:
                    try:
                        anchor[key] = int(item[key])
                    except (TypeError, ValueError) as exc:
                        raise ValueError(f"anchor {key} must be an integer") from exc
            if item.get("title"):
                anchor["title"] = str(item["title"])
            cleaned.append(anchor)
        return cleaned

    # -- audio duration -------------------------------------------------

    def audio_duration(self, user_id: str, work_id: str) -> float:
        """Resolve duration from work, recording, or asset; never ffprobe."""
        work = self._work(user_id, work_id)
        work_seconds = float(work["total_seconds"] or 0)
        if work_seconds > 0:
            return work_seconds
        best = 0.0
        for recording in self.recordings.list_for_work(work_id):
            best = max(best, float(recording["total_seconds"] or 0))
            for asset in self.assets.list_for_recording(str(recording["id"])):
                best = max(best, float(asset["duration_seconds"] or 0))
        return best

    def _chapter_offset_seconds(self, asset_id: str | None) -> float:
        """Offset of a chapter-per-file asset inside its recording."""
        if not asset_id:
            return 0.0
        asset = self.assets.get(asset_id)
        if asset is None or not asset["chapter_id"]:
            return 0.0
        chapter = self.chapters.get(str(asset["chapter_id"]))
        if chapter is None:
            return 0.0
        row = self.conn.execute(
            """
            SELECT COALESCE(SUM(COALESCE(duration_seconds, 0)), 0) AS offset
              FROM chapters
             WHERE recording_id = ? AND chapter_no < ?
            """,
            (str(chapter["recording_id"]), int(chapter["chapter_no"])),
        ).fetchone()
        offset = float(row["offset"] or 0) if row is not None else 0.0
        if offset <= 0:
            offset = float(chapter["start_seconds"] or 0)
        return max(0.0, offset)

    def effective_audio(
        self, user_id: str, work_id: str
    ) -> dict[str, Any] | None:
        """Return the audio position the return trip should trust.

        An explicit ``reading_progress`` audio row is authoritative (manual or
        ingested by ``POST /audio``). Otherwise fall back to the phone/library
        player's ``listening_progress`` row, which is what real playback writes.
        Chapter-per-file assets are converted from asset-local seconds to
        book seconds by adding the preceding chapters' durations.
        """
        self._work(user_id, work_id)
        explicit = self.progress.get(user_id, work_id, "audio")
        duration = self.audio_duration(user_id, work_id)
        if explicit is not None:
            percent = explicit.percent
            if percent is None and duration > 0:
                percent = _clamp(
                    explicit.position_value / duration * 100.0, 0.0, 100.0
                )
            return {
                "position_seconds": round(float(explicit.position_value), 3),
                "raw_position_seconds": round(float(explicit.position_value), 3),
                "chapter_offset_seconds": 0.0,
                "duration_seconds": round(duration, 3) if duration > 0 else None,
                "percent": round(percent, 3) if percent is not None else None,
                "captured_at": explicit.captured_at,
                "device_id": explicit.device_id,
                "asset_id": None,
                "chapter_id": None,
                "source": "reading_progress",
            }

        row = self.listening.latest_for_work(user_id, work_id)
        if row is None:
            return None
        offset = self._chapter_offset_seconds(str(row["asset_id"]))
        position = max(0.0, float(row["position_seconds"])) + offset
        timestamp = row["client_updated_at"] or row["updated_at"]
        parsed = _parse_timestamp(str(timestamp)) if timestamp else None
        captured_at = (
            parsed.replace(microsecond=0).isoformat()
            if parsed is not None
            else (str(timestamp) if timestamp else None)
        )
        row_duration = float(row["duration_seconds"] or 0)
        effective_duration = duration if duration > 0 else row_duration
        percent = (
            _clamp(position / effective_duration * 100.0, 0.0, 100.0)
            if effective_duration > 0
            else None
        )
        return {
            "position_seconds": round(position, 3),
            "raw_position_seconds": round(float(row["position_seconds"]), 3),
            "chapter_offset_seconds": round(offset, 3),
            "duration_seconds": (
                round(effective_duration, 3) if effective_duration > 0 else None
            ),
            "percent": round(percent, 3) if percent is not None else None,
            "captured_at": captured_at,
            "device_id": row["device_id"],
            "asset_id": row["asset_id"],
            "chapter_id": row["chapter_id"],
            "source": "library",
        }

    def _map(
        self,
        user_id: str,
        work_id: str,
        *,
        source: ReadingTextSource | None = None,
        text_map: TextMap | None = None,
        duration: float | None = None,
        anchors: list[dict[str, Any]] | None = None,
        audio_end_seconds: float | None = None,
    ) -> TextAudioMap:
        source = source or self.sources.get(user_id, work_id)
        if source is None:
            raise LookupError("no_text_source")
        text_map = text_map or self.load_map(source)
        if duration is None:
            duration = self.audio_duration(user_id, work_id)
        if anchors is None:
            anchors = self._anchors_override
            audio_end_seconds = self._audio_end_override
            if anchors is None:
                anchors, stored_end = self.get_anchors(user_id, work_id)
                if audio_end_seconds is None:
                    audio_end_seconds = stored_end
        return TextAudioMap(
            text_map,
            duration,
            manual_anchors=anchors,
            audio_end_seconds=audio_end_seconds,
            recall_max_seconds=self.settings.recall_max_seconds,
            recall_default_seconds=self.settings.recall_default_seconds,
        )

    def map_for(
        self,
        user_id: str,
        work_id: str,
        *,
        source: ReadingTextSource | None = None,
        duration: float | None = None,
    ) -> TextAudioMap:
        """Public mapping accessor used by the sync endpoint and demo."""
        self._work(user_id, work_id)
        return self._map(
            user_id, work_id, source=source, duration=duration
        )

    # -- ingest ---------------------------------------------------------

    def ingest_kindle(
        self,
        user_id: str,
        work_id: str,
        *,
        lpr: int | None = None,
        percent: float | None = None,
        annotation_json: str | dict[str, Any] | None = None,
        sidecar_b64: str | None = None,
        captured_at: str | None = None,
        device_id: str | None = None,
    ) -> ReadingProgress:
        """Store a Kindle position from an lpr, percent, sidecar, or annotation."""
        self._work(user_id, work_id)
        raw: dict[str, Any] = {}
        sidecar_lpr: int | None = None
        if sidecar_b64:
            try:
                payload = base64.b64decode(sidecar_b64, validate=True)
            except (ValueError, base64.binascii.Error) as exc:
                raise ValueError("sidecar_b64 is not valid base64") from exc
            try:
                parsed = read_azw3f_bytes(payload)
            except ValueError as exc:
                raise ValueError("sidecar_b64 is not a readable .azw3f") from exc
            sidecar_lpr = parsed.get("lpr")
            raw["sidecar"] = {
                "lpr": parsed.get("lpr"),
                "fpr": parsed.get("fpr"),
                "lpr_time": parsed.get("lpr_time"),
            }
            if lpr is None:
                lpr = sidecar_lpr

        annotation = None
        if annotation_json is not None:
            try:
                annotation = parse_annotation(annotation_json)
            except (ValueError, json.JSONDecodeError) as exc:
                raise ValueError("annotation_json is not a readable annotation") from exc
            if annotation:
                raw["annotation"] = {
                    "type": annotation.get("type"),
                    "guid": (annotation.get("contentReference") or {}).get("guid"),
                    "asin": (annotation.get("contentReference") or {}).get("asin"),
                }
                if lpr is None:
                    position = annotation.get("position") or {}
                    candidate = position.get("pos", position.get("begin"))
                    if candidate is not None:
                        try:
                            lpr = int(candidate)
                        except (TypeError, ValueError):
                            lpr = None

        if lpr is None and percent is None:
            raise ValueError("lpr, percent, sidecar_b64, or annotation_json is required")
        if lpr is not None:
            lpr = int(lpr)
            if lpr < 0:
                raise ValueError("lpr must be non-negative")
        if percent is not None:
            percent = _clamp(float(percent), 0.0, 100.0)

        source = self.sources.get(user_id, work_id)
        chapter_no = None
        chapter_fraction = None
        mapped_percent = percent
        if source is not None:
            try:
                text_map = self.load_map(source)
                duration = self.audio_duration(user_id, work_id)
                mapping = TextAudioMap(
                    text_map,
                    max(0.0, duration),
                    recall_max_seconds=self.settings.recall_max_seconds,
                    recall_default_seconds=self.settings.recall_default_seconds,
                )
                if lpr is not None and text_map.has_bytes:
                    card = mapping.lpr_to_position(lpr)
                elif percent is not None:
                    card = mapping.percent_to_position(percent)
                else:
                    card = None
                if card is not None:
                    chapter_no = card.get("chapter_no")
                    chapter_fraction = card.get("chapter_fraction")
                    if mapped_percent is None:
                        mapped_percent = card.get("percent")
            except (LookupError, ValueError):
                pass

        captured = _parse_timestamp(captured_at) if captured_at else None
        captured_value = (
            captured.replace(microsecond=0).isoformat() if captured else _now()
        )
        if lpr is not None:
            return self.progress.upsert(
                user_id,
                work_id,
                source="kindle",
                position_kind="lpr",
                position_value=float(lpr),
                chapter_no=chapter_no,
                chapter_fraction=chapter_fraction,
                percent=mapped_percent,
                captured_at=captured_value,
                device_id=device_id,
                raw=raw,
            )
        return self.progress.upsert(
            user_id,
            work_id,
            source="kindle",
            position_kind="percent",
            position_value=float(percent if percent is not None else 0.0),
            chapter_no=chapter_no,
            chapter_fraction=chapter_fraction,
            percent=mapped_percent,
            captured_at=captured_value,
            device_id=device_id,
            raw=raw,
        )

    def ingest_audio(
        self,
        user_id: str,
        work_id: str,
        audio_seconds: float,
        *,
        captured_at: str | None = None,
        device_id: str | None = None,
    ) -> ReadingProgress:
        self._work(user_id, work_id)
        value = max(0.0, float(audio_seconds))
        duration = self.audio_duration(user_id, work_id)
        percent = (
            _clamp(value / duration * 100.0, 0.0, 100.0) if duration > 0 else None
        )
        captured = _parse_timestamp(captured_at) if captured_at else None
        return self.progress.upsert(
            user_id,
            work_id,
            source="audio",
            position_kind="audio_seconds",
            position_value=value,
            percent=percent,
            captured_at=(
                captured.replace(microsecond=0).isoformat() if captured else _now()
            ),
            device_id=device_id,
            raw={},
        )

    # -- status ---------------------------------------------------------

    def status(self, user_id: str, work_id: str) -> dict[str, Any]:
        work = self._work(user_id, work_id)
        source = self.sources.get(user_id, work_id)
        kindle = self.progress.get(user_id, work_id, "kindle")
        audio = self.effective_audio(user_id, work_id)
        duration = self.audio_duration(user_id, work_id)
        text_map = None
        mapping = None
        mapped: dict[str, Any] | None = None
        map_error = None
        if source is not None:
            try:
                text_map = self.load_map(source)
            except LookupError as exc:
                map_error = str(exc)
        if text_map is not None:
            mapping = TextAudioMap(
                text_map,
                max(0.0, duration),
                manual_anchors=(
                    self._anchors_override
                    if self._anchors_override is not None
                    else self.get_anchors(user_id, work_id)[0]
                ),
                audio_end_seconds=(
                    self._audio_end_override
                    if self._audio_end_override is not None
                    else self.get_anchors(user_id, work_id)[1]
                ),
                recall_max_seconds=self.settings.recall_max_seconds,
                recall_default_seconds=self.settings.recall_default_seconds,
            )
            if kindle is not None:
                try:
                    if kindle.position_kind == "lpr" and text_map.has_bytes:
                        mapped = mapping.lpr_to_position(kindle.position_value)
                    elif kindle.position_kind == "percent":
                        mapped = mapping.percent_to_position(kindle.position_value)
                    elif kindle.position_kind == "char_offset":
                        char_percent = (
                            kindle.position_value / max(1, text_map.total_chars) * 100.0
                        )
                        mapped = mapping.percent_to_position(char_percent)
                except ValueError:
                    mapped = None

        now = datetime.now(UTC)
        stale = False
        stale_seconds = None
        kindle_captured = _parse_timestamp(kindle.captured_at) if kindle else None
        if kindle_captured is not None:
            stale_seconds = max(0.0, (now - kindle_captured).total_seconds())
            stale = stale_seconds > self.settings.stale_after_seconds

        audio_payload = None
        if audio is not None:
            audio_payload = {
                "position_seconds": audio["position_seconds"],
                "raw_position_seconds": audio["raw_position_seconds"],
                "chapter_offset_seconds": audio["chapter_offset_seconds"],
                "duration_seconds": audio["duration_seconds"],
                "percent": audio["percent"],
                "captured_at": audio["captured_at"],
                "device_id": audio["device_id"],
                "asset_id": audio["asset_id"],
                "chapter_id": audio["chapter_id"],
                "source": audio["source"],
            }
        kindle_payload = None
        if kindle is not None:
            kindle_payload = {
                "position_kind": kindle.position_kind,
                "position": kindle.position_value,
                "lpr": int(kindle.position_value)
                if kindle.position_kind == "lpr"
                else None,
                "percent": round(kindle.percent, 3)
                if kindle.percent is not None
                else None,
                "chapter_no": kindle.chapter_no,
                "chapter_fraction": kindle.chapter_fraction,
                "captured_at": kindle.captured_at,
                "stale": stale,
                "stale_seconds": round(stale_seconds, 0)
                if stale_seconds is not None
                else None,
            }

        message = "No text source has been imported for this work."
        if source is not None and map_error:
            message = "The cached text map is missing; import the book again."
        elif source is not None and kindle is None:
            message = "Import works, but no Kindle position has been synced yet."
        elif source is not None and mapping is not None and mapped is not None:
            if mapped.get("reason") == "not_narrated":
                message = str(mapped.get("message"))
            elif mapped.get("mapped_audio_seconds") is not None:
                message = (
                    f"Kindle {mapped.get('percent', 0):.1f}% in "
                    f"{mapped.get('chapter_title', '')!r} maps to "
                    f"{_clock(mapped.get('mapped_audio_seconds'))}; next play "
                    f"starts at {_clock(mapped.get('audio_seconds'))} "
                    f"(one paragraph earlier)."
                )
                if stale:
                    message += " The Kindle position is older than a day; it may be stale."
            else:
                message = str(mapped.get("message") or message)

        return {
            "work": {
                "id": str(work["id"]),
                "title": str(work["title"]),
                "author": str(work["author"] or ""),
            },
            "has_text": source is not None,
            "text": (
                {
                    "format": source.format,
                    "title": source.title,
                    "author": source.author,
                    "chapter_count": source.chapter_count,
                    "total_chars": source.total_chars,
                    "total_bytes": source.total_bytes,
                    "has_byte_space": bool(text_map and text_map.has_bytes),
                    "warnings": list(text_map.warnings) if text_map else [],
                }
                if source is not None
                else None
            ),
            "kindle": kindle_payload,
            "audio": audio_payload,
            "mapped": mapped,
            "mapping": (
                {
                    "method": mapping.method,
                    "confidence": mapping.confidence,
                    "narrated_chapters": len(mapping.text_map.chapters)
                    if mapping.method == "proportional"
                    else len(
                        [c for c in mapping.text_map.chapters if c.narrated]
                    ),
                    "audio_duration": round(duration, 3) if duration > 0 else None,
                }
                if mapping is not None
                else None
            ),
            "audio_duration_seconds": round(duration, 3) if duration > 0 else None,
            "stale": stale,
            "last_synced_at": kindle.captured_at if kindle else None,
            "confidence": mapping.confidence if mapping is not None else None,
            "message": message,
        }

    # -- planning -------------------------------------------------------

    def plan(
        self, user_id: str, work_id: str, direction: str = "auto"
    ) -> dict[str, Any]:
        normalized = (direction or "auto").strip().lower()
        if normalized in {"audio", "play", "to_audio"}:
            normalized = "to_audio"
        elif normalized in {"kindle", "write", "to_kindle"}:
            normalized = "to_kindle"
        elif normalized != "auto":
            raise ValueError("direction must be auto, to_audio, or to_kindle")

        status = self.status(user_id, work_id)
        source = self.sources.get(user_id, work_id)
        kindle = self.progress.get(user_id, work_id, "kindle")
        audio = self.effective_audio(user_id, work_id)
        duration = self.audio_duration(user_id, work_id)

        if normalized == "auto":
            kindle_time = _parse_timestamp(kindle.captured_at) if kindle else None
            audio_time = (
                _parse_timestamp(str(audio["captured_at"]))
                if audio and audio.get("captured_at")
                else None
            )
            if kindle_time is not None and (audio_time is None or kindle_time > audio_time):
                normalized = "to_audio"
            elif audio_time is not None:
                normalized = "to_kindle"
            else:
                return self._none_plan(
                    "auto",
                    "No Kindle or audio position has been synced for this work.",
                    status,
                )

        if source is None:
            return self._none_plan(
                normalized,
                "No text source has been imported for this work.",
                status,
                reason="no_text_source",
            )
        if duration <= 0:
            return self._none_plan(
                normalized,
                "No audio duration is known for this work (add a recording/asset).",
                status,
                reason="no_audio",
            )

        try:
            mapping = self._map(
                user_id, work_id, source=source, duration=duration
            )
        except LookupError:
            return self._none_plan(
                normalized, "The cached text map is missing; import again.", status
            )

        if normalized == "to_audio":
            if kindle is None:
                return self._none_plan(
                    "to_audio",
                    "No Kindle position has been synced yet.",
                    status,
                    reason="no_kindle_progress",
                )
            if kindle.position_kind == "lpr" and mapping.has_byte_space:
                card = mapping.lpr_to_position(kindle.position_value)
            elif kindle.position_kind == "percent":
                card = mapping.percent_to_position(kindle.position_value)
            elif kindle.position_kind == "char_offset":
                char_percent = (
                    kindle.position_value / max(1, mapping.text_map.total_chars) * 100.0
                )
                card = mapping.percent_to_position(char_percent)
            else:
                return self._none_plan(
                    "to_audio",
                    "This Kindle position cannot be mapped to text for this source.",
                    status,
                    reason="unsupported_position",
                )
            if card.get("reason") == "not_narrated":
                return self._none_plan(
                    "to_audio",
                    str(card.get("message")),
                    status,
                    reason="not_narrated",
                    mapped=card,
                )
            if card.get("audio_seconds") is None:
                return self._none_plan(
                    "to_audio",
                    str(card.get("message") or "No audio time is available."),
                    status,
                    reason="no_audio_window",
                    mapped=card,
                )
            return {
                "ok": True,
                "direction": "to_audio",
                "action": "play_audio",
                "status": "ready",
                "work": status["work"],
                "audio_seconds": card["audio_seconds"],
                "mapped_audio_seconds": card["mapped_audio_seconds"],
                "recall_seconds": card["recall_seconds"],
                "lpr": card.get("lpr"),
                "percent": card.get("percent"),
                "chapter_no": card.get("chapter_no"),
                "book_chapter_no": card.get("book_chapter_no"),
                "chapter_title": card.get("chapter_title"),
                "chapter_fraction": card.get("chapter_fraction"),
                "paragraph_text": card.get("paragraph_text"),
                "previous_paragraph_text": card.get("previous_paragraph_text"),
                "confidence": card.get("confidence"),
                "mapping_method": card.get("method"),
                "mapped_from": "kindle",
                "message": str(card.get("message")),
            }

        audio_seconds = (
            float(audio["position_seconds"]) if audio is not None else None
        )
        if audio_seconds is None:
            return self._none_plan(
                "to_kindle",
                "No audio position has been synced yet.",
                status,
                reason="no_audio_progress",
            )
        sidecar_template, annotation_template, template_error = self._templates()
        payload = patch_payload(
            status["work"],
            mapping.text_map,
            audio_seconds,
            sidecar_template=sidecar_template,
            annotation_template=annotation_template,
            audio_duration=duration,
            manual_anchors=(
                self._anchors_override
                if self._anchors_override is not None
                else self.get_anchors(user_id, work_id)[0]
            ),
            audio_end_seconds=(
                self._audio_end_override
                if self._audio_end_override is not None
                else self.get_anchors(user_id, work_id)[1]
            ),
            recall_max_seconds=self.settings.recall_max_seconds,
            recall_default_seconds=self.settings.recall_default_seconds,
        )
        if template_error:
            payload["template_error"] = template_error
        return {
            "ok": True,
            "direction": "to_kindle",
            "action": "write_kindle",
            "status": "ready",
            "work": status["work"],
            "audio_seconds": round(float(audio_seconds), 3),
            "mapped_audio_seconds": round(float(audio_seconds), 3),
            "recall_seconds": 0.0,
            "lpr": payload.get("lpr"),
            "percent": payload.get("percent"),
            "chapter_no": payload.get("chapter_no"),
            "book_chapter_no": payload.get("book_chapter_no"),
            "chapter_title": payload.get("chapter_title"),
            "chapter_fraction": payload.get("chapter_fraction"),
            "paragraph_text": payload.get("paragraph_text"),
            "previous_paragraph_text": None,
            "confidence": mapping.confidence,
            "mapping_method": mapping.method,
            "mapped_from": "audio",
            "manual_location": payload.get("manual_location", False),
            "needs_template": payload.get("needs_template", True),
            "sidecar_b64": payload.get("sidecar_b64"),
            "annotation": payload.get("annotation"),
            "applied": False,
            "message": str(payload.get("message")),
        }

    @staticmethod
    def _none_plan(
        direction: str,
        message: str,
        status: dict[str, Any],
        *,
        reason: str | None = None,
        mapped: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "direction": direction,
            "action": "none",
            "status": reason or "none",
            "reason": reason,
            "work": status.get("work"),
            "audio_seconds": None,
            "mapped_audio_seconds": None,
            "recall_seconds": 0.0,
            "lpr": None,
            "percent": None,
            "chapter_no": None,
            "book_chapter_no": None,
            "chapter_title": None,
            "chapter_fraction": None,
            "paragraph_text": None,
            "previous_paragraph_text": None,
            "confidence": status.get("confidence"),
            "mapping_method": (status.get("mapping") or {}).get("method"),
            "mapped": mapped,
            "message": message,
        }

    # -- payload --------------------------------------------------------

    def _templates(self) -> tuple[bytes | None, str | None, str | None]:
        sidecar = None
        annotation = None
        error = None
        if self.settings.kindle_template is not None:
            path = Path(self.settings.kindle_template)
            if path.is_file():
                try:
                    sidecar = path.read_bytes()
                    read_azw3f_bytes(sidecar)
                except (OSError, ValueError):
                    error = "configured sidecar template is not a readable .azw3f"
                    sidecar = None
            else:
                error = "configured sidecar template is missing"
        if self.settings.kindle_annotation_template is not None:
            path = Path(self.settings.kindle_annotation_template)
            if path.is_file():
                try:
                    annotation = path.read_text("utf-8")
                    parse_annotation(annotation)
                except (OSError, ValueError):
                    annotation = None
        return sidecar, annotation, error

    def to_kindle(
        self, user_id: str, work_id: str, audio_seconds: float | None = None
    ) -> dict[str, Any]:
        """Build the return-trip payload from an audio position (never writes)."""
        self._work(user_id, work_id)
        source = self.sources.get(user_id, work_id)
        if source is None:
            raise LookupError("no_text_source")
        duration = self.audio_duration(user_id, work_id)
        if duration <= 0:
            raise ValueError("no_audio_duration")
        if audio_seconds is None:
            audio = self.effective_audio(user_id, work_id)
            if audio is None:
                raise ValueError("no_audio_progress")
            audio_seconds = float(audio["position_seconds"])
        value = max(0.0, float(audio_seconds))
        text_map = self.load_map(source)
        sidecar_template, annotation_template, template_error = self._templates()
        anchors = (
            self._anchors_override
            if self._anchors_override is not None
            else self.get_anchors(user_id, work_id)[0]
        )
        audio_end = (
            self._audio_end_override
            if self._audio_end_override is not None
            else self.get_anchors(user_id, work_id)[1]
        )
        payload = patch_payload(
            {"id": work_id},
            text_map,
            value,
            sidecar_template=sidecar_template,
            annotation_template=annotation_template,
            audio_duration=duration,
            manual_anchors=anchors,
            audio_end_seconds=audio_end,
            recall_max_seconds=self.settings.recall_max_seconds,
            recall_default_seconds=self.settings.recall_default_seconds,
        )
        payload["source_format"] = source.format
        payload["audio_seconds"] = round(value, 3)
        if template_error:
            payload["template_error"] = template_error
        return payload

    # -- discovery ------------------------------------------------------

    def works(
        self, user_id: str, q: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        rows = self.works.list(
            user_id=user_id,
            q=(q or "").strip() or None,
            limit=max(1, min(int(limit), 50)),
        )
        cards: list[dict[str, Any]] = []
        for row in rows:
            work_id = str(row["id"])
            source = self.sources.get(user_id, work_id)
            kindle = self.progress.get(user_id, work_id, "kindle")
            audio = self.effective_audio(user_id, work_id)
            cards.append(
                {
                    "id": work_id,
                    "title": row["title"],
                    "author": row["author"],
                    "total_seconds": row["total_seconds"],
                    "chapter_count": row["chapter_count"],
                    "has_text": source is not None,
                    "text_format": source.format if source else None,
                    "kindle_percent": (
                        round(kindle.percent, 3)
                        if kindle and kindle.percent is not None
                        else None
                    ),
                    "audio_seconds": (
                        audio["position_seconds"] if audio else None
                    ),
                    "audio_source": audio["source"] if audio else None,
                }
            )
        return cards

    def capabilities(self) -> dict[str, Any]:
        return {
            "enabled": self.settings.enabled,
            "azw3_extraction": self.settings.azw3_enabled,
            "sidecar_template": self.settings.template_enabled,
            "annotation_template": self.settings.kindle_annotation_template
            is not None,
            "recall_max_seconds": self.settings.recall_max_seconds,
            "recall_default_seconds": self.settings.recall_default_seconds,
            "stale_after_seconds": self.settings.stale_after_seconds,
            "anchors_supported": True,
        }
