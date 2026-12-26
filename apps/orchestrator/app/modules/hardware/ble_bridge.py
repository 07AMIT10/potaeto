"""BLE Nordic UART Service (NUS) bridge for wireless robot actuation and telemetry.

Connects to Potaeto table robot over Bluetooth Low Energy using the Nordic UART
Service (NUS), handles MTU chunk reassembly, command-ACK correlation via asyncio
Futures, keepalive pings, active-low LED mapping, and auto-reconnection.
Degrades gracefully when BLE hardware or bleak is unavailable.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import uuid
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from app.db.connection import WRITE_LOCK
from app.modules.hardware.arduino import RETENTION_SECONDS_7_DAYS, ArduinoBridge
from app.modules.telemetry import canonicalize_sample

if TYPE_CHECKING:
    from app.modules.telemetry import TelemetryWriter

logger = logging.getLogger(__name__)

# Nordic UART Service (NUS) UUIDs (lowercase standard)
NUS_SERVICE_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX_CHAR_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # Client writes to peripheral
NUS_TX_CHAR_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # Peripheral notifies client

DEFAULT_DEVICE_NAME = "Potaeto-Robot"
DEFAULT_BLE_TIMEOUT_SEC = 3.0
DEFAULT_MTU_CHUNK_SIZE = 180
DEFAULT_KEEPALIVE_INTERVAL_SEC = 15.0


class BleBridge:
    """Async BLE NUS bridge for wireless Potaeto Table Robot."""

    def __init__(
        self,
        device_name: str = DEFAULT_DEVICE_NAME,
        device_address: str | None = None,
        timeout: float = DEFAULT_BLE_TIMEOUT_SEC,
        db: sqlite3.Connection | None = None,
        retention_seconds: float = RETENTION_SECONDS_7_DAYS,
        mtu_chunk_size: int = DEFAULT_MTU_CHUNK_SIZE,
        keepalive_interval: float = DEFAULT_KEEPALIVE_INTERVAL_SEC,
        telemetry_writer: TelemetryWriter | None = None,
    ) -> None:
        self.device_name = device_name
        self.device_address = device_address
        self.timeout = timeout
        self.db = db
        self.retention_seconds = retention_seconds
        self.mtu_chunk_size = mtu_chunk_size
        self.keepalive_interval = keepalive_interval
        # Optional batched telemetry sink; see ArduinoBridge.telemetry_writer.
        self.telemetry_writer = telemetry_writer

        self._connected: bool = False
        self._client: Any = None
        self._rx_buffer = bytearray()
        self._pending_commands: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._latest_telemetry: dict[str, Any] = {}
        self._mock_responses: dict[str, dict[str, Any]] = {}
        self._keepalive_task: asyncio.Task[None] | None = None
        self._last_prune_time: float = 0.0

        # Observability: mirror ArduinoBridge so /v1/hardware/status can describe
        # a BLE link as truthfully as a serial one.
        self.last_telemetry_at: float | None = None
        self.last_command_at: float | None = None
        self.last_error: str | None = None
        self.protocol_version: int | None = None

        # Debug & inspection hooks
        self.last_sent_payload: dict[str, Any] | None = None
        self.last_wire_message: str | None = None

    @property
    def is_connected(self) -> bool:
        """Whether the BLE NUS connection is currently active."""
        return self._connected

    @is_connected.setter
    def is_connected(self, value: bool) -> None:
        self._connected = bool(value)

    @property
    def connected(self) -> bool:
        """Alias for is_connected."""
        return self._connected

    @connected.setter
    def connected(self, value: bool) -> None:
        self._connected = bool(value)

    @property
    def latest_telemetry(self) -> dict[str, Any]:
        """Return a copy of the latest sensor telemetry readings."""
        return dict(self._latest_telemetry)

    # -- BLE Device Discovery --------------------------------------------

    async def discover_device(self, timeout: float = 4.0) -> str | None:
        """Scan for nearby BLE devices advertising NUS or matching robot name."""
        try:
            from bleak import BleakScanner

            devices = await BleakScanner.discover(timeout=timeout)
            for d in devices:
                name = (d.name or "").lower()
                target = self.device_name.lower()
                if target in name or "potaeto" in name or "table_robot" in name:
                    logger.info("Found robot BLE device %s (%s)", d.name, d.address)
                    return d.address
                # Match by advertised service UUID
                uuids = [u.lower() for u in (getattr(d, "metadata", {}).get("uuids", []))]
                if NUS_SERVICE_UUID in uuids:
                    logger.info("Found NUS BLE device by UUID %s (%s)", d.name, d.address)
                    return d.address
        except Exception as exc:  # noqa: BLE001
            logger.debug("BLE discovery error: %s (graceful degradation)", exc)
        return None

    # -- BLE Connection Lifecycle ----------------------------------------

    async def connect(self) -> bool:
        """Attempt to discover and connect to the robot via BLE NUS.

        Returns True on success, False if hardware is unavailable.
        Never raises exceptions to guarantee graceful degradation.
        """
        if self._connected:
            return True

        address = self.device_address
        if not address:
            address = await self.discover_device(timeout=2.0)
            if address:
                self.device_address = address

        if not address:
            self._connected = False
            self.last_error = "BLE device not found"
            return False

        try:
            from bleak import BleakClient

            client = BleakClient(address, timeout=self.timeout)
            await client.connect()
            if not client.is_connected:
                self._connected = False
                self.last_error = "BLE client did not connect"
                return False

            self._client = client
            self._connected = True
            self.last_error = None

            # Subscribe to NUS TX notifications
            await client.start_notify(NUS_TX_CHAR_UUID, self._on_nus_notification)

            # Start keepalive pings
            if self.keepalive_interval > 0:
                self._keepalive_task = asyncio.create_task(
                    self._keepalive_loop(), name="ble-keepalive"
                )

            logger.info("Connected to Robot BLE NUS at %s", address)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not connect to Robot BLE NUS at %s: %s (will degrade gracefully)",
                address,
                exc,
            )
            self._connected = False
            self._client = None
            self.last_error = f"BLE connect failed: {exc}"
            return False

    async def disconnect(self) -> None:
        """Disconnect BLE peripheral and cancel background tasks."""
        self._connected = False

        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._keepalive_task
            self._keepalive_task = None

        if self._client is not None:
            with suppress(Exception):
                await self._client.stop_notify(NUS_TX_CHAR_UUID)
            with suppress(Exception):
                await self._client.disconnect()
            self._client = None

        for cid, fut in list(self._pending_commands.items()):
            if not fut.done():
                fut.cancel()
        self._pending_commands.clear()

    async def run_reconnect_loop(self, poll_interval: float = 5.0) -> None:
        """Monitor BLE connection and attempt reconnection when disconnected."""
        while True:
            try:
                if not self._connected:
                    await self.connect()
                await asyncio.sleep(poll_interval)
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning("Error in BLE reconnect loop: %s", exc)
                await asyncio.sleep(poll_interval)

    # -- MTU Chunk Reassembly & Notification Handling --------------------

    def _on_nus_notification(self, sender: Any, data: bytearray | bytes) -> None:
        """Callback for incoming BLE NUS TX characteristic notifications."""
        self.feed_bytes(bytes(data))

    def feed_bytes(self, chunk: bytes) -> None:
        """Append raw byte chunks and process newline-delimited JSON strings."""
        if not chunk:
            return
        self._rx_buffer.extend(chunk)

        while b"\n" in self._rx_buffer or b"\r" in self._rx_buffer:
            # Find first newline
            nl_idx = -1
            for i, b in enumerate(self._rx_buffer):
                if b in (ord(b"\n"), ord(b"\r")):
                    nl_idx = i
                    break
            if nl_idx < 0:
                break

            line_bytes = bytes(self._rx_buffer[:nl_idx])
            # Drop the newline character and any immediately following cr/lf
            consume_idx = nl_idx + 1
            while consume_idx < len(self._rx_buffer) and self._rx_buffer[consume_idx] in (
                ord(b"\n"),
                ord(b"\r"),
            ):
                consume_idx += 1
            del self._rx_buffer[:consume_idx]

            line = line_bytes.decode("utf-8", errors="replace").strip()
            if line:
                self.handle_line(line)

    def handle_line(self, line: str) -> None:
        """Parse incoming JSON line from BLE and dispatch to ACK or telemetry."""
        line = line.strip()
        if not line:
            return

        try:
            msg = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            logger.debug("Ignored unparseable BLE line: %r", line)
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
            or "s_pan" in msg
            or "s_tilt" in msg
            or "s_wave" in msg
            or "robot_state" in msg
            or "ax" in msg
            or "snd" in msg
        )
        if is_telemetry:
            if "tempC" in msg and "temp" not in msg:
                msg["temp"] = msg["tempC"]
            if "pressHpa" in msg and "press" not in msg:
                msg["press"] = msg["pressHpa"]
            if "a" in msg and "light" not in msg:
                msg["light"] = msg["a"]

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
        """Send a Protocol v1 JSON command over BLE NUS and await correlated ACK."""
        if not self.is_connected:
            return {"ok": False, "error": "BLE device not connected"}

        cid = cmd_id or f"ble_cmd_{uuid.uuid4().hex[:8]}"
        payload_params = dict(params or {})

        # Active-low LED mapping
        if cmd == "led":
            payload_params = ArduinoBridge.map_led_payload(payload_params)

        payload: dict[str, Any] = {
            "id": cid,
            "v": 1,
            "cmd": cmd,
            **payload_params,
        }
        self.last_sent_payload = payload
        wire_str = json.dumps(payload, separators=(",", ":")) + "\n"
        self.last_wire_message = wire_str

        # If a mock response is pre-configured
        if cid in self._mock_responses:
            res = self._mock_responses[cid]
            self._note_command_result(res)
            return res

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_commands[cid] = fut

        if self._client is not None:
            try:
                wire_bytes = wire_str.encode("utf-8")
                # Chunk into MTU-safe payloads
                for offset in range(0, len(wire_bytes), self.mtu_chunk_size):
                    chunk = wire_bytes[offset : offset + self.mtu_chunk_size]
                    await self._client.write_gatt_char(
                        NUS_RX_CHAR_UUID, chunk, response=False
                    )
            except Exception as exc:  # noqa: BLE001
                self._pending_commands.pop(cid, None)
                self._connected = False
                self.last_error = f"BLE write failed: {exc}"
                logger.warning("Failed to write to BLE NUS: %s", exc)
                return {"ok": False, "error": f"Failed to write to BLE NUS: {exc}"}

        eff_timeout = timeout if timeout is not None else self.timeout
        try:
            res = await asyncio.wait_for(fut, timeout=eff_timeout)
            self._note_command_result(res)
            return res
        except TimeoutError:
            error = f"BLE Command {cid} timed out after {eff_timeout}s"
            self.last_error = error
            logger.warning("BLE command timeout: %s", error)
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
    ) -> dict[str, Any]:
        """Dispatch LED command over BLE."""
        return await self.send_command(
            "led",
            {"r": r, "g": g, "b": b, "pattern": pattern},
            cmd_id=cmd_id,
        )

    # -- Keepalive Ping Loop ---------------------------------------------

    async def _keepalive_loop(self) -> None:
        """Periodically ping BLE peripheral to maintain active connection."""
        while self._connected:
            try:
                await asyncio.sleep(self.keepalive_interval)
                if self._connected:
                    await self.send_command("ping", timeout=2.0)
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                logger.debug("BLE keepalive ping error: %s", exc)

    # -- Telemetry Storage & Retention -----------------------------------

    def record_event(self, event_type: str, payload: dict[str, Any]) -> None:
        """Persist a BLE telemetry reading to the database.

        When a ``telemetry_writer`` is configured, telemetry is canonicalized
        and enqueued there instead of being inserted into ``serial_events``.
        The event type is tagged with the ``ble_`` prefix so the sample records
        its transport (``source="ble"``). Dedupe stays cross-source by design:
        the writer keys on the firmware timestamp alone and keeps the first
        accepted copy, so the tag does not exempt BLE frames from it.
        """
        is_telemetry = event_type in ("telemetry", "ble_telemetry")
        if is_telemetry:
            try:
                from app.modules.hardware.alerts import get_alert_manager

                get_alert_manager().check_telemetry(telemetry=payload)
            except Exception as exc:  # noqa: BLE001 - alerting must not drop frames
                logger.debug("Alert update failed for BLE telemetry frame: %s", exc)

        if is_telemetry and self.telemetry_writer is not None:
            writer_event_type = (
                event_type if event_type.startswith("ble_") else f"ble_{event_type}"
            )
            try:
                self.telemetry_writer.submit(
                    canonicalize_sample(
                        writer_event_type,
                        payload,
                        ts_ms=int(time.time() * 1000),
                    )
                )
            except Exception as exc:  # noqa: BLE001 - ingest must not kill the reader
                logger.warning("Failed to enqueue BLE telemetry sample: %s", exc)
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
                    (f"ble_{event_type}", payload_json, now),
                )
                self.db.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to record BLE serial event: %s", exc)

    def prune_events(self, retention_seconds: float | None = None) -> int:
        """Prune BLE serial events older than retention_seconds."""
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
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to prune BLE events: %s", exc)
            return 0

    def prune_events_if_needed(self, interval_seconds: float = 3600.0) -> None:
        """Trigger pruning periodically upon telemetry ingestion."""
        now = time.time()
        if now - self._last_prune_time >= interval_seconds:
            self._last_prune_time = now
            self.prune_events()
