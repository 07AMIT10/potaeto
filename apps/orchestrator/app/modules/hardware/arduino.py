"""Arduino Nano 33 BLE Sense Rev2 serial bridge and Protocol v1 handler.

Manages the serial connection lifecycle to `/dev/potaeto-arduino` at 115200 baud,
handles command dispatch with unique IDs, correlates ACKs via asyncio Futures,
ingests telemetry into SQLite, transparently maps active-low RGB LEDs,
and degrades gracefully when hardware is unavailable.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
import uuid
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from app.db.connection import WRITE_LOCK
from app.modules.telemetry import canonicalize_sample

if TYPE_CHECKING:
    from app.modules.telemetry import TelemetryWriter

logger = logging.getLogger(__name__)

DEFAULT_PORT = "/dev/potaeto-arduino"
PORT_ENV_VAR = "POTAETO_ARDUINO_PORT"
DEFAULT_BAUDRATE = 115200
DEFAULT_TIMEOUT_SEC = 3.0
HANDSHAKE_TIMEOUT_SEC = 1.0
DEFAULT_RECONNECT_INTERVAL_SEC = 3.0
MAX_RECONNECT_INTERVAL_SEC = 60.0
RETENTION_SECONDS_7_DAYS = 7 * 86400.0


def is_timeout_result(result: Any) -> bool:
    """True when a command result is the bridge's own ACK timeout."""
    return (
        isinstance(result, dict)
        and result.get("ok") is False
        and "timed out" in str(result.get("error", "")).lower()
    )


class ArduinoBridge:
    """Async serial bridge to Arduino Nano 33 BLE Sense Rev2."""

    def __init__(
        self,
        port: str | None = None,
        baudrate: int = DEFAULT_BAUDRATE,
        timeout: float = DEFAULT_TIMEOUT_SEC,
        db: sqlite3.Connection | None = None,
        retention_seconds: float = RETENTION_SECONDS_7_DAYS,
        telemetry_writer: TelemetryWriter | None = None,
    ) -> None:
        # An explicit port wins; otherwise honour POTAETO_ARDUINO_PORT before
        # falling back to the canonical udev symlink.
        explicit_port = port or os.environ.get(PORT_ENV_VAR)
        self.port = explicit_port or DEFAULT_PORT
        self._explicit_port = bool(explicit_port)
        self.baudrate = baudrate
        self.timeout = timeout
        self.db = db
        self.retention_seconds = retention_seconds
        # Optional batched telemetry sink. When set, telemetry frames bypass
        # serial_events so they land in the canonical telemetry database.
        self.telemetry_writer = telemetry_writer

        self._connected: bool = False
        self._connect_failure_logged: bool = False
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task[None] | None = None
        self._pending_commands: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._latest_telemetry: dict[str, Any] = {}
        self._mock_responses: dict[str, dict[str, Any]] = {}
        self._last_prune_time: float = 0.0

        # Observability: distinguish "port open" from "firmware responding".
        self.last_telemetry_at: float | None = None
        self.last_command_at: float | None = None
        self.last_error: str | None = None
        self.protocol_version: int | None = None

        # Debug/inspection hooks for tests and observability
        self.last_sent_payload: dict[str, Any] | None = None
        self.last_wire_message: str | None = None

    @property
    def is_connected(self) -> bool:
        """Whether the serial connection is currently open and active."""
        return self._connected

    @property
    def connected(self) -> bool:
        """Alias for is_connected (read/write for mock testing)."""
        return self._connected

    @connected.setter
    def connected(self, value: bool) -> None:
        self._connected = bool(value)

    @is_connected.setter
    def is_connected(self, value: bool) -> None:
        self._connected = bool(value)

    @property
    def latest_telemetry(self) -> dict[str, Any]:
        """Return a copy of the latest sensor telemetry readings."""
        return dict(self._latest_telemetry)

    # -- Active-low RGB LED mapping --------------------------------------

    @staticmethod
    def map_led_value(val: float | None) -> int:
        """Invert 0..255 brightness for active-low hardware LEDs.

        On Arduino Nano 33 BLE Sense Rev2:
        - 0: Full brightness (active-low driven to GND).
        - 255: Off (driven to VCC).
        Software callers provide standard 0 (off) .. 255 (full bright).
        """
        if val is None:
            return 255
        try:
            clamped = max(0, min(255, int(val)))
        except (ValueError, TypeError):
            clamped = 0
        return 255 - clamped

    @classmethod
    def map_led_payload(cls, params: dict[str, Any]) -> dict[str, Any]:
        """Map RGB parameters from software brightness (0=off) to active-low hardware values."""
        mapped = dict(params)
        for key in ("r", "g", "b"):
            if key in mapped:
                mapped[key] = cls.map_led_value(mapped[key])
        if "pattern" not in mapped:
            mapped["pattern"] = "solid"
        return mapped

    # -- Serial Port Resolution & Discovery ------------------------------

    @classmethod
    def find_available_port(cls, preferred: str | None = None) -> str | None:
        """Find the Arduino port by looking for preferred, USB VID/PID, or ACM devices.

        Search order:
        1. If preferred port exists as a character device / file, use it.
        2. Check for canonical /dev/potaeto-arduino symlink.
        3. Scan serial.tools.list_ports.comports() for Arduino VID (0x2341) or Nano 33 BLE description.
        4. Scan /dev/serial/by-id/* for Arduino devices.
        5. Fall back to /dev/ttyACM* or /dev/ttyUSB*.
        6. Return preferred or DEFAULT_PORT fallback.
        """
        import glob
        import os

        if preferred and os.path.exists(preferred):
            return preferred

        if os.path.exists(DEFAULT_PORT):
            return DEFAULT_PORT

        try:
            import serial.tools.list_ports

            ports = serial.tools.list_ports.comports()
            # 1. Match by VID: Arduino is 0x2341 (9025)
            for p in ports:
                vid = getattr(p, "vid", None)
                if vid == 0x2341:
                    return p.device

            # 2. Match by description / manufacturer
            for p in ports:
                desc = (p.description or "").lower()
                mfg = (getattr(p, "manufacturer", None) or "").lower()
                if "arduino" in desc or "arduino" in mfg or "nano 33" in desc:
                    return p.device
        except Exception:
            pass

        # 3. Check /dev/serial/by-id
        by_id_matches = glob.glob("/dev/serial/by-id/*Arduino*") + glob.glob(
            "/dev/serial/by-id/*Nano*"
        )
        if by_id_matches:
            return by_id_matches[0]

        # 4. Fall back to /dev/ttyACM* (standard CDC ACM on Linux)
        acm = sorted(glob.glob("/dev/ttyACM*"))
        if acm:
            return acm[0]

        usb = sorted(glob.glob("/dev/ttyUSB*"))
        if usb:
            return usb[0]

        return preferred or DEFAULT_PORT

    def _port_maybe_present(self) -> bool:
        """Cheaply check whether any serial candidate exists before opening.

        The reconnect loop uses this to poll for a plugged-in board at the
        base interval without repeatedly attempting (and failing) to open a
        missing device node.
        """
        import glob
        import os

        if os.path.exists(self.port):
            return True
        if self._explicit_port:
            return False
        return bool(
            glob.glob("/dev/serial/by-id/*Arduino*")
            or glob.glob("/dev/serial/by-id/*Nano*")
            or glob.glob("/dev/ttyACM*")
            or glob.glob("/dev/ttyUSB*")
        )

    def _log_connect_failure(self, target_port: str, exc: Exception) -> None:
        """Log the transition into an unavailable state once per down period."""
        if self._connect_failure_logged:
            logger.debug(
                "Arduino serial still unavailable on %s: %s", target_port, exc
            )
            return
        self._connect_failure_logged = True
        logger.warning(
            "Could not connect to Arduino serial on %s: %s "
            "(will degrade gracefully; retrying with backoff)",
            target_port,
            exc,
        )

    # -- Serial Lifecycle ------------------------------------------------

    async def connect(self) -> bool:
        """Attempt to open the serial port non-blockingly, then probe the firmware.

        Returns True when the port opens. A handshake timeout records
        ``last_error`` but keeps the port open, because telemetry-only firmware
        still streams sensor data even when it cannot ACK Protocol v1 commands.
        Never raises exceptions to ensure graceful degradation.
        """
        if self._connected:
            return True

        target_port = self.port
        if not os.path.exists(target_port) and not self._explicit_port:
            candidate = self.find_available_port(self.port)
            if candidate and os.path.exists(candidate):
                target_port = candidate
                self.port = candidate

        try:
            import serial_asyncio

            reader, writer = await serial_asyncio.open_serial_connection(
                url=target_port, baudrate=self.baudrate
            )
            self._reader = reader
            self._writer = writer
            self._connected = True
            self._connect_failure_logged = False
            self._read_task = asyncio.create_task(
                self._reader_loop(), name=f"arduino-reader-{target_port}"
            )
            logger.info("Connected to Arduino on %s (%d baud)", target_port, self.baudrate)
        except Exception as exc:  # noqa: BLE001 - graceful degradation on missing hardware
            self._connected = False
            self.last_error = f"Serial open failed: {exc}"
            self._log_connect_failure(target_port, exc)
            return False

        await self._handshake()
        return True

    async def _handshake(self) -> None:
        """Send a short-timeout ping and record firmware responsiveness.

        A port that opens but never ACKs the ping is reported as an error so the
        status/UI can distinguish it from a healthy connection.
        """
        res = await self.send_command(
            "ping",
            timeout=min(self.timeout, HANDSHAKE_TIMEOUT_SEC),
        )
        if res.get("ok"):
            self.last_error = None
            if self.protocol_version is None:
                version = res.get("v")
                if isinstance(version, int):
                    self.protocol_version = version
            logger.info(
                "Arduino handshake OK on %s (protocol v%s)",
                self.port,
                self.protocol_version,
            )
            return

        error = str(res.get("error") or "no response")
        self.last_error = f"Handshake failed: {error}"
        logger.warning(
            "Arduino port %s is open but firmware did not answer the ping: %s",
            self.port,
            error,
        )

    async def run_reconnect_loop(
        self,
        poll_interval: float = DEFAULT_RECONNECT_INTERVAL_SEC,
        max_interval: float = MAX_RECONNECT_INTERVAL_SEC,
    ) -> None:
        """Maintain the serial connection with capped exponential backoff.

        While no candidate device node exists, only a cheap existence check is
        performed at ``poll_interval`` so plugging in the board still reconnects
        promptly. Failed opens while a node exists back off exponentially up to
        ``max_interval``. Logging is transition-based in ``connect()`` so an
        absent board produces one warning instead of one per poll.
        """
        delay = poll_interval
        while True:
            try:
                if not self._connected:
                    present = self._port_maybe_present()
                    if present or not self._connect_failure_logged:
                        connected = await self.connect()
                        if connected:
                            delay = poll_interval
                        elif present:
                            delay = min(
                                max(delay * 2, poll_interval), max_interval
                            )
                        else:
                            # Device node absent: keep watching cheaply.
                            delay = poll_interval
                    else:
                        delay = poll_interval
                else:
                    delay = poll_interval
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning("Error in Arduino reconnect loop: %s", exc)
                await asyncio.sleep(delay)

    async def disconnect(self) -> None:
        """Safely close the serial connection and cancel reader loops."""
        self._connected = False
        if self._read_task is not None and not self._read_task.done():
            self._read_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._read_task
            self._read_task = None

        if self._writer is not None:
            with suppress(Exception):
                self._writer.close()
                await self._writer.wait_closed()
            self._writer = None
        self._reader = None

        # Cancel any pending command futures
        for cid, fut in list(self._pending_commands.items()):
            if not fut.done():
                fut.cancel()
        self._pending_commands.clear()

    async def _reader_loop(self) -> None:
        """Background coroutine continuously reading newline-terminated JSON."""
        try:
            while self._connected and self._reader is not None:
                line_bytes = await self._reader.readline()
                if not line_bytes:
                    logger.info("Arduino serial port reached EOF on %s", self.port)
                    break
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if line:
                    self.handle_line(line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - serial reader loop failure
            logger.warning("Error in Arduino serial reader loop: %s", exc)
        finally:
            self._connected = False

    # -- Protocol v1 Message Handling ------------------------------------

    def handle_line(self, line: str) -> None:
        """Parse one incoming line and dispatch to ACK future or telemetry cache."""
        line = line.strip()
        if not line:
            return

        try:
            msg = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            logger.debug("Ignored unparseable serial line: %r", line)
            return

        if not isinstance(msg, dict):
            return

        # 1. Correlate command ACK by ID
        cid = msg.get("id")
        if cid and cid in self._pending_commands:
            fut = self._pending_commands[cid]
            if not fut.done():
                fut.set_result(msg)
        if cid:
            # Any well-formed ACK means the firmware is answering.
            self.last_command_at = time.time()
            self.last_error = None
            version = msg.get("v")
            if isinstance(version, int):
                self.protocol_version = version

        # 2. Telemetry ingestion
        is_telemetry = (
            msg.get("evt") == "telemetry"
            or ("temp" in msg and "hum" in msg)
            or ("tempC" in msg and "hum" in msg)
            or "ax" in msg
            or "snd" in msg
            or "acc" in msg
            or "state" in msg
        )
        if is_telemetry:
            # Normalize fields for Legacy / Protocol v1 compatibility:
            if "tempC" in msg and "temp" not in msg:
                msg["temp"] = msg["tempC"]
            if "pressHpa" in msg and "press" not in msg:
                msg["press"] = msg["pressHpa"]
            if "a" in msg and "light" not in msg:
                msg["light"] = msg["a"]
            if "ax" in msg and "ay" in msg and "az" in msg and "accelerometer" not in msg:
                msg["accelerometer"] = [msg["ax"], msg["ay"], msg["az"]]

            self._latest_telemetry = msg
            evt_type = msg.get("evt", "telemetry")
            self.last_telemetry_at = time.time()
            # Telemetry proves the sensor stream works, not that commands are
            # understood: keep any handshake/command error until an ACK clears it.
            version = msg.get("v")
            if isinstance(version, int):
                self.protocol_version = version
            self.record_event(evt_type, msg)
            self.prune_events_if_needed()

    # -- Command Dispatch ------------------------------------------------

    async def send_command(
        self,
        cmd: str,
        params: dict[str, Any] | None = None,
        *,
        cmd_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send a Protocol v1 JSON command and await its correlated ACK."""
        if not self.is_connected:
            return {"ok": False, "error": "Arduino not connected"}

        cid = cmd_id or f"cmd_{uuid.uuid4().hex[:8]}"
        payload_params = dict(params or {})

        # Active-low LED mapping:
        # Software passes 0 (off) .. 255 (full bright);
        # Hardware expects inverted values.
        if cmd == "led":
            payload_params = self.map_led_payload(payload_params)

        payload: dict[str, Any] = {
            "id": cid,
            "v": 1,
            "cmd": cmd,
            **payload_params,
        }
        self.last_sent_payload = payload
        wire_str = json.dumps(payload, separators=(",", ":")) + "\n"
        self.last_wire_message = wire_str

        # If a mock response is pre-configured (testing aid)
        if cid in self._mock_responses:
            res = self._mock_responses[cid]
            self._note_command_result(res)
            return res

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_commands[cid] = fut

        if self._writer is not None:
            try:
                self._writer.write(wire_str.encode("utf-8"))
                await self._writer.drain()
            except Exception as exc:  # noqa: BLE001 - serial write error
                self._pending_commands.pop(cid, None)
                self._connected = False
                self.last_error = f"Serial write failed: {exc}"
                logger.warning("Failed to write to Arduino serial: %s", exc)
                return {"ok": False, "error": f"Failed to write to serial: {exc}"}

        eff_timeout = timeout if timeout is not None else self.timeout
        try:
            res = await asyncio.wait_for(fut, timeout=eff_timeout)
            self._note_command_result(res)
            return res
        except TimeoutError:
            error = f"Command {cid} timed out after {eff_timeout}s"
            self.last_error = error
            logger.warning("Arduino command timeout: %s", error)
            return {"ok": False, "error": error}
        finally:
            self._pending_commands.pop(cid, None)

    def _note_command_result(self, res: dict[str, Any]) -> None:
        """Record command responsiveness for status/telemetry consumers."""
        if not isinstance(res, dict):
            return
        self.last_command_at = time.time()
        version = res.get("v")
        if isinstance(version, int):
            self.protocol_version = version
        if res.get("ok"):
            self.last_error = None

    async def set_led(
        self,
        r: int,
        g: int,
        b: int,
        pattern: str = "solid",
        *,
        cmd_id: str | None = None,
        retry_on_timeout: bool = True,
    ) -> dict[str, Any]:
        """Dispatch an LED command, retrying once after an ACK timeout.

        LED writes are idempotent: the same colour/pattern is applied again, so
        one retry is safe. The E2E saw intermittent 3 s ACK timeouts (telemetry
        kept flowing) that a second attempt acknowledged. Only a timeout is
        retried; firmware rejections and write errors are returned immediately.
        """
        params = {"r": r, "g": g, "b": b, "pattern": pattern}
        result = await self.send_command("led", params, cmd_id=cmd_id)
        if not retry_on_timeout or not is_timeout_result(result):
            return result

        logger.info("Retrying LED command once after an ACK timeout")
        retry = await self.send_command("led", dict(params))
        if isinstance(retry, dict):
            retry = dict(retry)
            retry["retried_after_timeout"] = True
            retry["attempts"] = 2
            retry["first_error"] = result.get("error")
        return retry

    # -- Telemetry Storage & Retention -----------------------------------

    def record_event(self, event_type: str, payload: dict[str, Any]) -> None:
        """Persist a serial event or telemetry reading to the database.

        Telemetry also feeds the environmental alert manager immediately, so
        alerts accumulate even when nobody polls ``/sensors/alerts``. When a
        ``telemetry_writer`` is configured, telemetry is canonicalized and
        enqueued there instead of being inserted into ``serial_events``.
        """
        is_telemetry = event_type in ("telemetry", "ble_telemetry")
        if is_telemetry:
            try:
                from app.modules.hardware.alerts import get_alert_manager

                get_alert_manager().check_telemetry(telemetry=payload)
            except Exception as exc:  # noqa: BLE001 - alerting must not drop frames
                logger.debug("Alert update failed for telemetry frame: %s", exc)

        if is_telemetry and self.telemetry_writer is not None:
            try:
                self.telemetry_writer.submit(
                    canonicalize_sample(
                        event_type,
                        payload,
                        ts_ms=int(time.time() * 1000),
                    )
                )
            except Exception as exc:  # noqa: BLE001 - ingest must not kill the reader
                logger.warning("Failed to enqueue telemetry sample: %s", exc)
            return

        if self.db is None:
            return

        now = time.time()
        payload_json = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        try:
            with WRITE_LOCK:
                self.db.execute(
                    "INSERT INTO serial_events (event_type, payload_json, created_at) "
                    "VALUES (?, ?, ?)",
                    (event_type, payload_json, now),
                )
                self.db.commit()
        except Exception as exc:  # noqa: BLE001 - telemetry DB write
            logger.warning("Failed to record serial event: %s", exc)

    def prune_events(self, retention_seconds: float | None = None) -> int:
        """Prune serial events older than retention_seconds (default 7 days)."""
        if self.db is None:
            return 0

        retention = (
            retention_seconds
            if retention_seconds is not None
            else self.retention_seconds
        )
        cutoff = time.time() - retention
        try:
            with WRITE_LOCK:
                cur = self.db.execute(
                    "DELETE FROM serial_events WHERE created_at < ?",
                    (cutoff,),
                )
                self.db.commit()
                return cur.rowcount
        except Exception as exc:  # noqa: BLE001 - serial event pruning
            logger.warning("Failed to prune serial events: %s", exc)
            return 0

    def prune_events_if_needed(self, interval_seconds: float = 3600.0) -> None:
        """Trigger pruning periodically (default every 1 hour) upon event ingestion."""
        now = time.time()
        if now - self._last_prune_time >= interval_seconds:
            self._last_prune_time = now
            self.prune_events()
