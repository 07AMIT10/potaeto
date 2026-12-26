"""Batched writer for the telemetry database.

Firmware frames arrive in bursts: the USB serial bridge can emit dozens of
``telemetry`` events per second while the BLE bridge delivers them in clumps
after a notification. Writing one row per frame would mean one transaction per
frame, so :class:`TelemetryWriter` funnels every sample through a bounded queue
that a single daemon thread drains into ``sensor_samples`` with one commit per
batch.

Three failure modes are handled on the producer side, where the caller can
still observe them through :meth:`TelemetryWriter.stats`:

* **Backpressure** — a full queue drops the oldest queued frame rather than
  blocking the bridge. ``dropped`` counts those frames.
* **Duplicates** — a frame whose ``device_ms`` matches one accepted within
  ``dedupe_window_ms`` is discarded. The window is one dict shared by every
  transport: the bridges see the same firmware frame on USB and BLE, so
  deduplicating per source would store it twice. The first accepted copy wins
  and ``duplicates`` counts the rest. The drop is deliberately *not* stamped on
  a row: a discarded duplicate has no row to carry
  ``normalize.QUALITY_DUPLICATE``, so ``stats()["duplicates"]`` is the only
  record of it.
* **Batching** — up to ``batch_size`` rows are committed together, either when
  the batch fills or when ``flush_interval_s`` has elapsed since the batch
  started. Paced frames therefore cost at most one commit per interval instead
  of one commit per frame.
"""

from __future__ import annotations

import json
import queue
import sqlite3
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from app.modules.telemetry.connection import connect_telemetry_db
from app.modules.telemetry.normalize import SensorSample, canonicalize_sample
from app.modules.telemetry.schema import SENSOR_SAMPLE_COLUMNS, ensure_telemetry_schema


class _StopMarker:
    """Queued marker that wakes the writer thread on :meth:`TelemetryWriter.stop`.

    A distinct type (rather than a bare ``object()``) lets the batch collector
    narrow the queue item back to :class:`SensorSample` without a cast.
    """

    __slots__ = ()


_SENTINEL: Final = _StopMarker()

#: How many stop markers one eviction pass may step over before giving up.
_MAX_MARKERS_STEPPED: Final = 16

#: The writer owns JSON serialization of ``SensorSample.extra``.
_EXTRA_COLUMN: Final = "extra_json"

#: Every column except ``extra_json`` maps straight onto a sample attribute.
_SAMPLE_FIELDS: tuple[str, ...] = SENSOR_SAMPLE_COLUMNS[:-1]

if SENSOR_SAMPLE_COLUMNS[-1] != _EXTRA_COLUMN or not all(
    hasattr(SensorSample, column) for column in _SAMPLE_FIELDS
):  # pragma: no cover - import-time contract check
    raise RuntimeError(
        "SENSOR_SAMPLE_COLUMNS no longer matches SensorSample; "
        "update app.modules.telemetry.writer's row builder"
    )

_INSERT_SQL: Final = (
    f"INSERT INTO sensor_samples ({', '.join(SENSOR_SAMPLE_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in SENSOR_SAMPLE_COLUMNS)})"
)


def _encode_extra(extra: Mapping[str, Any]) -> str:
    """Serialize unknown firmware fields compactly and deterministically."""
    return json.dumps(extra, separators=(",", ":"), sort_keys=True)


def _row(sample: SensorSample) -> tuple[Any, ...]:
    """Flatten one sample into a row matching :data:`_INSERT_SQL`."""
    values = [getattr(sample, column) for column in _SAMPLE_FIELDS]
    values.append(_encode_extra(sample.extra))
    return tuple(values)


class TelemetryWriter:
    """Queue-backed batch writer for ``telemetry.db``.

    :meth:`start` spawns the writer thread, :meth:`submit` and
    :meth:`submit_payload` enqueue frames from any thread, and :meth:`stop`
    drains what is left before returning. ``stats`` is a snapshot, not a live
    view.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        queue_size: int = 4096,
        batch_size: int = 500,
        flush_interval_s: float = 1.0,
        dedupe_window_ms: int = 2000,
    ) -> None:
        if queue_size <= 0:
            raise ValueError("queue_size must be positive")
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        if flush_interval_s <= 0:
            raise ValueError("flush_interval_s must be positive")
        if dedupe_window_ms < 0:
            raise ValueError("dedupe_window_ms must not be negative")

        self._db_path = Path(db_path).expanduser()
        self._queue: queue.Queue[SensorSample | _StopMarker] = queue.Queue(
            maxsize=queue_size
        )
        self._batch_size = batch_size
        self._flush_interval_s = flush_interval_s
        self._dedupe_window_ms = dedupe_window_ms

        # Set by stop(); the writer thread exits after it drains the queue.
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Guards the stats counters and the dedupe window.
        self._lock = threading.Lock()
        # Serializes batch commits between the writer thread and flush().
        self._write_lock = threading.Lock()
        self._flush_conn: sqlite3.Connection | None = None
        # ``device_ms -> ts_ms`` of frames accepted recently, across all
        # transports: the same firmware frame arrives on USB and BLE.
        self._seen: dict[int, int] = {}
        self._stats: dict[str, int | float] = {
            "received": 0,
            "written": 0,
            "dropped": 0,
            "duplicates": 0,
            "batches": 0,
            "last_flush_ms": 0.0,
        }

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Spawn the daemon writer thread.

        Refuses to spawn a second thread while one is alive. That matters after
        a :meth:`stop` whose join timed out: the old thread is still draining
        and a second writer would double-commit the same queue.
        """
        if self._thread is not None:
            if self._thread.is_alive():
                return
            self._thread = None
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="telemetry-writer",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Ask the writer to finish, then drain anything it left behind.

        The stop flag alone would leave a thread blocked in ``Queue.get`` for a
        whole flush interval, so a sentinel wakes it immediately. After the
        join, whatever is still queued is committed from the calling thread:
        that covers a writer thread that died on a database error and one that
        is still busy after ``timeout``.
        """
        self._stop.set()
        try:
            self._queue.put_nowait(_SENTINEL)
        except queue.Full:
            # The writer is mid-commit and the queue is at capacity. Wait for
            # the slot it is about to free (bounded, so a wedged writer cannot
            # hang shutdown) instead of silently skipping the wake-up.
            try:
                self._queue.put(_SENTINEL, timeout=min(timeout, 1.0))
            except queue.Full:
                pass

        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            # Keep the reference while it is alive so start() cannot spawn a
            # second writer over the same queue.
            if not thread.is_alive():
                self._thread = None
        try:
            self.flush()
        except Exception as exc:  # noqa: BLE001 - shutdown must still return
            print(f"telemetry-writer: flush on stop failed: {exc}", file=sys.stderr)
        finally:
            self._close_flush_connection()

    # -- producer side -----------------------------------------------------

    def submit(self, sample: SensorSample) -> bool:
        """Enqueue one sample.

        Returns ``False`` when the frame duplicates one already accepted within
        the dedupe window, or when the queue holds nothing but stop markers and
        a slot cannot be freed. A full queue otherwise never blocks: the oldest
        queued frame is dropped and counted instead.
        """
        with self._lock:
            self._stats["received"] += 1
            if self._is_duplicate(sample):
                self._stats["duplicates"] += 1
                return False

        while True:
            try:
                self._queue.put_nowait(sample)
                return True
            except queue.Full:
                if not self._evict_oldest_sample():
                    # Only stop markers are queued; those are never dropped.
                    with self._lock:
                        self._stats["dropped"] += 1
                    return False
                with self._lock:
                    self._stats["dropped"] += 1

    def _evict_oldest_sample(self) -> bool:
        """Free one queue slot by dropping the oldest queued sample.

        Stop markers met on the way are put straight back at the tail, so a
        concurrent :meth:`stop` keeps its wake-up signal. Re-queueing also
        guarantees forward progress through the deque. Returns ``False`` when
        only markers were queued and nothing safe could be evicted.
        """
        for _ in range(_MAX_MARKERS_STEPPED):
            try:
                item = self._queue.get_nowait()
            except queue.Empty:  # pragma: no cover - raced with the writer
                return False
            if isinstance(item, _StopMarker):
                try:
                    self._queue.put_nowait(item)
                except queue.Full:  # pragma: no cover - transient
                    return False
                continue
            return True
        return False  # pragma: no cover - a queue full of stop markers

    def submit_payload(
        self,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        ts_ms: int | None = None,
    ) -> bool:
        """Canonicalize one bridge payload and enqueue it.

        ``ts_ms`` defaults to the server receive time, matching what the
        bridges pass to :func:`canonicalize_sample`.
        """
        received_ms = int(time.time() * 1000) if ts_ms is None else int(ts_ms)
        return self.submit(canonicalize_sample(event_type, payload, ts_ms=received_ms))

    def _is_duplicate(self, sample: SensorSample) -> bool:
        """Record ``sample`` in the dedupe window; ``True`` if already seen.

        Callers must hold ``self._lock``. The key is ``device_ms`` alone: the
        USB and BLE bridges both receive the same firmware frame, so a
        per-source window would let the second transport through and store the
        frame twice. The first accepted copy wins.

        Frames without a firmware timestamp cannot be compared, so they are
        always accepted. The window is pruned against the sample's own receive
        time, not the wall clock, so replaying an archived stream behaves the
        same as live traffic.
        """
        device_ms = sample.device_ms
        if device_ms is None:
            return False

        window = self._dedupe_window_ms
        stale = [
            key
            for key, seen_ms in self._seen.items()
            if abs(sample.ts_ms - seen_ms) > window
        ]
        for key in stale:
            del self._seen[key]

        previous = self._seen.get(device_ms)
        if previous is not None and abs(sample.ts_ms - previous) <= window:
            return True
        self._seen[device_ms] = sample.ts_ms
        return False

    # -- writer side -------------------------------------------------------

    def flush(self) -> int:
        """Drain queued frames from the calling thread. Returns rows committed.

        Shutdown-and-tests only, not a hot path: the writer thread is the
        normal consumer, and a live producer could keep this loop fed forever.
        Each call therefore stops after one queue capacity worth of rows, which
        is every frame a stopped writer can have left behind.

        A failing batch propagates, but only after its implicit transaction is
        rolled back: this connection is reused by the next ``flush``/``stop``,
        so a stranded partial row would otherwise be committed later as part of
        a different batch.
        """
        written = 0
        conn: sqlite3.Connection | None = None
        while written < self._queue.maxsize:
            batch = self._take_batch(block=False)
            if not batch:
                return written
            if conn is None:
                conn = self._flush_connection()
            try:
                self._write_batch(conn, batch)
            except Exception:
                self._discard_pending(conn)
                raise
            written += len(batch)
        return written

    def stats(self) -> dict[str, int | float]:
        """Return a copy of the counters plus the current queue depth."""
        with self._lock:
            snapshot: dict[str, int | float] = dict(self._stats)
        snapshot["queue_depth"] = self._queue.qsize()
        return snapshot

    def _run(self) -> None:
        """Writer thread body: own connection, schema once, drain until stop."""
        conn: sqlite3.Connection | None = None
        try:
            conn = connect_telemetry_db(self._db_path)
            ensure_telemetry_schema(conn)
            while True:
                batch = self._take_batch(block=True)
                if batch:
                    self._commit(conn, batch)
                if not self._stop.is_set():
                    continue
                # Commit frames that arrived while the last batch was writing,
                # so a caller never has to wait on stop() to see them.
                while True:
                    leftover = self._take_batch(block=False)
                    if not leftover:
                        break
                    self._commit(conn, leftover)
                return
        except Exception as exc:  # noqa: BLE001 - telemetry must not kill the app
            print(f"telemetry-writer: {exc}", file=sys.stderr)
        finally:
            if conn is not None:
                conn.close()

    def _take_batch(self, *, block: bool) -> list[SensorSample]:
        """Collect up to ``batch_size`` samples within one flush interval.

        With ``block`` the collector waits for the first item and then keeps
        waiting, bounded by what is left of the interval measured from the start
        of the batch. Draining with ``get_nowait()`` after the first item would
        make every frame its own batch under steady ingest (one commit per
        frame); a bounded wait lets paced frames coalesce into one commit per
        interval while still returning as soon as ``batch_size`` is reached.

        Without ``block`` (the :meth:`flush` path) only what is already queued is
        taken, so draining never sleeps. A sentinel ends the batch immediately
        in both modes, which is what makes ``stop`` responsive.
        """
        batch: list[SensorSample] = []
        deadline = time.monotonic() + self._flush_interval_s
        while len(batch) < self._batch_size:
            try:
                if block:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    item = self._queue.get(timeout=remaining)
                else:
                    item = self._queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, _StopMarker):
                break
            batch.append(item)
        return batch

    def _commit(self, conn: sqlite3.Connection, batch: list[SensorSample]) -> None:
        """Write a batch, surviving any failure instead of killing the thread.

        The catch is deliberately broad: a non-serializable ``extra`` raises
        ``TypeError`` from the row builder, which is not a ``sqlite3.Error``.
        Either way the batch is lost, but the thread keeps running so the next
        batch still lands; losing telemetry forever because one frame was odd
        would be the worse trade.

        ``executemany`` leaves an implicit transaction open when it fails
        partway, so the rollback is what stops the next commit from persisting
        the partial batch.
        """
        try:
            self._write_batch(conn, batch)
        except Exception as exc:  # noqa: BLE001 - the writer must outlive a bad row
            self._discard_pending(conn)
            print(
                f"telemetry-writer: dropped a batch of {len(batch)}: {exc}",
                file=sys.stderr,
            )

    def _discard_pending(self, conn: sqlite3.Connection) -> None:
        """Roll back a batch that failed partway, leaving the connection clean.

        Shared by the writer thread (which then logs and keeps going) and by
        :meth:`flush` (which re-raises), because both reuse their connection for
        the next batch. Without it the implicit transaction ``executemany``
        opened would be committed along with the following batch.
        """
        with self._write_lock:
            try:
                conn.rollback()
            except sqlite3.Error:  # pragma: no cover - connection already bad
                pass

    def _write_batch(self, conn: sqlite3.Connection, batch: list[SensorSample]) -> None:
        """Insert one batch and commit it exactly once."""
        started = time.monotonic()
        with self._write_lock:
            conn.executemany(_INSERT_SQL, [_row(sample) for sample in batch])
            conn.commit()
        elapsed_ms = (time.monotonic() - started) * 1000.0
        with self._lock:
            self._stats["written"] += len(batch)
            self._stats["batches"] += 1
            self._stats["last_flush_ms"] = round(elapsed_ms, 3)

    def _flush_connection(self) -> sqlite3.Connection:
        """Lazily open the caller-thread connection used by :meth:`flush`."""
        with self._write_lock:
            if self._flush_conn is None:
                conn = connect_telemetry_db(self._db_path)
                ensure_telemetry_schema(conn)
                self._flush_conn = conn
            return self._flush_conn

    def _close_flush_connection(self) -> None:
        """Close the caller-thread connection opened by :meth:`flush`, if any."""
        with self._write_lock:
            conn = self._flush_conn
            self._flush_conn = None
        if conn is None:
            return
        try:
            conn.close()
        except sqlite3.Error:  # pragma: no cover - close on a broken handle
            pass
