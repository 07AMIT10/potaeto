"""Self-journal constants.

Environment-backed configuration (public URL, YouTube OAuth, backup
destination) lives on :class:`app.config.Settings` next to the other
feature flags; the fixed retention/segmentation numbers for the journal
live here so ingest, pipeline, and nightly jobs share one source.
"""

from __future__ import annotations


class JournalSettings:
    """Fixed journal knobs (spec §6.2, §6.3, §8.2)."""

    SEGMENT_SECONDS = 30
    DISK_RESERVE_BYTES = 500 * 1024 * 1024
    OFFLOAD_TRIGGER_BYTES = 180 * 1024**3
    OFFLOAD_TRIGGER_FS_FRACTION = 0.70
    OFFLOAD_TARGET_FS_FRACTION = 0.65
    OFFLOAD_KEEP_MONTHS = 12

    ENTRY_STATES = ("receiving", "server_verified", "deleted")
    ENTRY_STATE_RECEIVING = "receiving"
    ENTRY_STATE_SERVER_VERIFIED = "server_verified"
    ENTRY_STATE_DELETED = "deleted"

    TRANSCRIPT_STATUSES = ("pending", "done", "failed")
    SUMMARY_STATUSES = ("pending", "done", "failed")
    TRANSCRIPT_PENDING = "pending"
    TRANSCRIPT_DONE = "done"
    TRANSCRIPT_FAILED = "failed"
    SUMMARY_PENDING = "pending"
    SUMMARY_DONE = "done"
    SUMMARY_FAILED = "failed"

    #: Consecutive failures before an entry's visible status flips to
    #: ``failed`` (the error is recorded on every attempt; pending
    #: entries retry every scheduler sweep).
    MAX_TRANSCRIPT_ATTEMPTS = 3
    MAX_SUMMARY_ATTEMPTS = 3
    #: A visibly failed stage is retried by the sweep once its last
    #: attempt is at least this old (1 hour), so permanent failures stay
    #: visible without being retried in a tight loop.
    FAILED_RETRY_SECONDS = 60 * 60

    MODALITIES = ("video", "audio_only")
    TOMBSTONE_KINDS = ("youtube", "backup")
    TOMBSTONE_STATES = ("pending", "done", "failed")
    BUBBLE_CATEGORIES = ("why", "how_long", "reflect", "memory", "example")
