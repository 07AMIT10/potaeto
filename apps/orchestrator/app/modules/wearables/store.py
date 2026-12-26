"""Atomic disk storage and gzip/NDJSON validation for wearable chunks."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import os
import re
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path

#: Strict identifier pattern: safe path segments without traversal or dots.
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
#: Strict stream name pattern (e.g., accelerometer, gyroscope, ppg_raw).
SAFE_STREAM_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: SHA-256 hex digest pattern.
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

DEFAULT_MAX_COMPRESSED_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
_DECOMPRESS_BLOCK = 64 * 1024


class ChunkValidationError(ValueError):
    """Raised when a chunk fails SHA-256, gzip, or NDJSON schema validation."""


class ChunkTooLargeError(ValueError):
    """Raised when compressed or uncompressed bytes exceed configured bounds."""


@dataclass(frozen=True)
class StoredChunk:
    rel_path: str
    sha256: str
    compressed_bytes: int
    uncompressed_bytes: int
    sample_count: int
    first_elapsed_ns: int | None
    last_elapsed_ns: int | None
    first_utc_ms: int | None
    last_utc_ms: int | None


def validate_identifier(value: str, label: str) -> str:
    if not SAFE_ID_RE.match(value):
        raise ValueError(f"invalid {label}")
    return value


def validate_stream_name(value: str) -> str:
    if not SAFE_STREAM_RE.match(value):
        raise ValueError("invalid stream name")
    return value


def _bounded_gunzip(raw_gz: bytes, max_uncompressed_bytes: int) -> bytes:
    """Decompress gzip bytes up to ``max_uncompressed_bytes``, failing on bombs/corruption."""
    if not raw_gz:
        raise ChunkValidationError("empty gzip payload")
    out = io.BytesIO()
    total = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw_gz), mode="rb") as gz:
            while True:
                piece = gz.read(_DECOMPRESS_BLOCK)
                if not piece:
                    break
                total += len(piece)
                if total > max_uncompressed_bytes:
                    raise ChunkTooLargeError("uncompressed chunk exceeds maximum size")
                out.write(piece)
    except ChunkTooLargeError:
        raise
    except (OSError, EOFError, zlib.error) as exc:
        raise ChunkValidationError(f"corrupt gzip payload: {exc}") from exc
    return out.getvalue()


def _validate_ndjson_samples(
    raw_text: bytes,
    *,
    expected_stream: str,
    expected_samples: int,
) -> tuple[int, int | None, int | None, int | None, int | None]:
    """Verify every NDJSON line matches schema v1 and preserves finite vectors."""
    try:
        text = raw_text.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ChunkValidationError("chunk is not valid UTF-8") from exc

    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) != expected_samples:
        raise ChunkValidationError(
            f"sample count mismatch: header={expected_samples} actual={len(lines)}"
        )

    first_ns: int | None = None
    last_ns: int | None = None
    first_utc: int | None = None
    last_utc: int | None = None

    for idx, line in enumerate(lines):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ChunkValidationError(f"invalid JSON at line {idx + 1}") from exc
        if not isinstance(obj, dict):
            raise ChunkValidationError(f"line {idx + 1} must be a JSON object")

        if obj.get("v") != 1:
            raise ChunkValidationError(f"unsupported sample schema at line {idx + 1}")
        if obj.get("s") != expected_stream:
            raise ChunkValidationError(f"stream mismatch at line {idx + 1}")

        t_ns = obj.get("t")
        u_ms = obj.get("u")
        acc = obj.get("a")
        vec = obj.get("x")
        seq = obj.get("q")

        if isinstance(t_ns, bool) or not isinstance(t_ns, int):
            raise ChunkValidationError(f"invalid monotonic timestamp at line {idx + 1}")
        if isinstance(u_ms, bool) or not isinstance(u_ms, int):
            raise ChunkValidationError(f"invalid utc timestamp at line {idx + 1}")
        if isinstance(acc, bool) or not isinstance(acc, int):
            raise ChunkValidationError(f"invalid accuracy at line {idx + 1}")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ChunkValidationError(f"invalid sequence at line {idx + 1}")
        if not isinstance(vec, list) or not vec:
            raise ChunkValidationError(f"invalid values vector at line {idx + 1}")
        for val in vec:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ChunkValidationError(f"non-numeric value at line {idx + 1}")
            if not math.isfinite(float(val)):
                raise ChunkValidationError(f"non-finite value at line {idx + 1}")

        if first_ns is None:
            first_ns = t_ns
            first_utc = u_ms
        last_ns = t_ns
        last_utc = u_ms

    return len(lines), first_ns, last_ns, first_utc, last_utc


class WearablesStore:
    """Content-verified, user-isolated disk store for compressed wearable chunks."""

    def __init__(
        self,
        root: str | Path,
        *,
        max_compressed_bytes: int = DEFAULT_MAX_COMPRESSED_BYTES,
        max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
    ) -> None:
        self.root = Path(root)
        self.max_compressed_bytes = int(max_compressed_bytes)
        self.max_uncompressed_bytes = int(max_uncompressed_bytes)

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def root_dir(self) -> Path:
        return self.root

    @staticmethod
    def _user_bucket(user_id: str) -> str:
        return hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:16]

    def relative_path(
        self, user_id: str, session_id: str, stream: str, chunk_id: str
    ) -> str:
        validate_identifier(session_id, "session_id")
        validate_stream_name(stream)
        validate_identifier(chunk_id, "chunk_id")
        bucket = self._user_bucket(user_id)
        return f"{bucket}/{session_id}/{stream}/{chunk_id}.ndjson.gz"

    def path_for(
        self, user_id: str, session_id: str, stream: str, chunk_id: str
    ) -> Path:
        rel = self.relative_path(user_id, session_id, stream, chunk_id)
        target = (self.root / rel).resolve()
        root_resolved = self.root.resolve()
        if not target.is_relative_to(root_resolved):
            raise ValueError("path escapes wearables root")
        return target

    def write_chunk(
        self,
        *,
        user_id: str,
        session_id: str,
        stream: str,
        chunk_id: str,
        expected_sha256: str,
        expected_samples: int,
        body: bytes,
    ) -> StoredChunk:
        """Verify SHA-256, gzip, and NDJSON lines, then atomically write mode 0600."""
        normalized_sha = expected_sha256.strip().lower()
        if not SHA256_HEX_RE.match(normalized_sha):
            raise ChunkValidationError("X-Potaeto-SHA256 must be 64 lowercase hex chars")
        if expected_samples < 0:
            raise ChunkValidationError("X-Potaeto-Samples must be non-negative")
        if len(body) > self.max_compressed_bytes:
            raise ChunkTooLargeError("compressed chunk exceeds maximum size")

        actual_sha = hashlib.sha256(body).hexdigest()
        if actual_sha != normalized_sha:
            raise ChunkValidationError("SHA-256 mismatch")

        uncompressed = _bounded_gunzip(body, self.max_uncompressed_bytes)
        sample_count, first_ns, last_ns, first_utc, last_utc = _validate_ndjson_samples(
            uncompressed,
            expected_stream=validate_stream_name(stream),
            expected_samples=expected_samples,
        )

        rel_path = self.relative_path(user_id, session_id, stream, chunk_id)
        dest = self.path_for(user_id, session_id, stream, chunk_id)
        dest.parent.mkdir(parents=True, exist_ok=True)

        # Idempotent storage: if the verified exact file is already present, leave it intact.
        if dest.exists():
            existing_sha = hashlib.sha256(dest.read_bytes()).hexdigest()
            if existing_sha == actual_sha:
                return StoredChunk(
                    rel_path=rel_path,
                    sha256=actual_sha,
                    compressed_bytes=len(body),
                    uncompressed_bytes=len(uncompressed),
                    sample_count=sample_count,
                    first_elapsed_ns=first_ns,
                    last_elapsed_ns=last_ns,
                    first_utc_ms=first_utc,
                    last_utc_ms=last_utc,
                )

        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{chunk_id}.", suffix=".partial", dir=str(dest.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, dest)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        return StoredChunk(
            rel_path=rel_path,
            sha256=actual_sha,
            compressed_bytes=len(body),
            uncompressed_bytes=len(uncompressed),
            sample_count=sample_count,
            first_elapsed_ns=first_ns,
            last_elapsed_ns=last_ns,
            first_utc_ms=first_utc,
            last_utc_ms=last_utc,
        )

    def write_audio_clip(
        self,
        *,
        user_id: str,
        clip_id: str,
        expected_sha256: str,
        body: bytes,
    ) -> tuple[str, str]:
        """Verify WAV header + SHA-256 and atomically store bounded voice-note clip."""
        validate_identifier(clip_id, "clip_id")
        normalized_sha = expected_sha256.strip().lower()
        if not SHA256_HEX_RE.match(normalized_sha):
            raise ChunkValidationError("X-Potaeto-SHA256 must be 64 lowercase hex chars")
        if len(body) < 44 or len(body) > self.max_compressed_bytes:
            raise ChunkTooLargeError("audio clip size out of bounds")
        if body[:4] != b"RIFF" or body[8:12] != b"WAVE":
            raise ChunkValidationError("audio clip must be a valid RIFF/WAVE file")
        actual_sha = hashlib.sha256(body).hexdigest()
        if actual_sha != normalized_sha:
            raise ChunkValidationError("SHA-256 mismatch")

        bucket = self._user_bucket(user_id)
        rel_path = f"{bucket}/audio/{clip_id}.wav"
        dest = (self.root / rel_path).resolve()
        if not dest.is_relative_to(self.root.resolve()):
            raise ValueError("path escapes wearables root")
        dest.parent.mkdir(parents=True, exist_ok=True)

        if dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest() == actual_sha:
            return rel_path, actual_sha

        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{clip_id}.", suffix=".partial", dir=str(dest.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, dest)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return rel_path, actual_sha
