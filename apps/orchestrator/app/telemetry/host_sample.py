"""60-second host sampler that writes one row to ``host.db``.

Every ``/proc`` and ``/sys`` read is best effort: a missing or unreadable file
yields ``None`` and never raises, so the timer keeps producing rows on hardware
that does not expose a given sensor. Aggregate metrics only: no process names,
window titles, keystrokes, screenshots, or audio.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.telemetry.connection import connect_host_db
from app.telemetry.host_schema import HOST_SAMPLE_COLUMNS, ensure_host_schema

#: Core database default, matching ``app.config.DEFAULT_DB_PATH``.
DEFAULT_CORE_DB_PATH = Path("data/potaeto.db")

#: State file lives next to ``host.db`` and carries the previous CPU counters.
STATE_FILENAME = "host-sample.state"

_PROC_STAT = Path("/proc/stat")
_PROC_LOADAVG = Path("/proc/loadavg")
_PROC_MEMINFO = Path("/proc/meminfo")
_PROC_UPTIME = Path("/proc/uptime")
_PROC_WIRELESS = Path("/proc/net/wireless")
_THERMAL_ROOT = Path("/sys/class/thermal")
_POWER_SUPPLY_ROOT = Path("/sys/class/power_supply")
_LID_ROOT = Path("/proc/acpi/button/lid")
_CGROUP_V2_MEMORY = Path("/sys/fs/cgroup/memory.current")
_CGROUP_V1_MEMORY = Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")

_EXTRA_JSON_INDEX = HOST_SAMPLE_COLUMNS.index("extra_json")


@dataclass(frozen=True)
class HostSampleState:
    """Previous ``/proc/stat`` counters, used to compute the CPU delta."""

    ts_ms: int
    cpu_total: int
    cpu_idle: int


def _read_text(path: Path) -> str | None:
    """Read a small text file, returning ``None`` for any failure."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    return text if isinstance(text, str) else None


def _read_float(path: Path) -> float | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        return float(text.strip())
    except ValueError:
        return None


def _read_int(path: Path) -> int | None:
    value = _read_float(path)
    return None if value is None else int(value)


def _read_cpu_counters() -> tuple[int, int] | None:
    """Return ``(total, idle+iowait)`` jiffies from the first ``/proc/stat`` line."""
    text = _read_text(_PROC_STAT)
    if text is None:
        return None
    for line in text.splitlines():
        if not line.startswith("cpu "):
            continue
        values: list[int] = []
        for field in line.split()[1:]:
            try:
                values.append(int(field))
            except ValueError:
                break
        if len(values) < 4:
            return None
        total = sum(values)
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        return total, idle
    return None


def compute_cpu_pct(
    prev: HostSampleState, *, cpu_total: int, cpu_idle: int
) -> float | None:
    """CPU busy percentage derived from the delta since ``prev``."""
    delta_total = cpu_total - prev.cpu_total
    delta_idle = cpu_idle - prev.cpu_idle
    if delta_total <= 0:
        return None
    pct = 100.0 * (1.0 - delta_idle / delta_total)
    return round(min(100.0, max(0.0, pct)), 2)


def _read_load1() -> float | None:
    text = _read_text(_PROC_LOADAVG)
    if text is None:
        return None
    fields = text.split()
    if not fields:
        return None
    try:
        return float(fields[0])
    except ValueError:
        return None


def _read_meminfo() -> tuple[float | None, float | None, float | None]:
    """Return ``(used_pct, available_mb, swap_used_mb)``."""
    text = _read_text(_PROC_MEMINFO)
    if text is None:
        return None, None, None
    values: dict[str, float] = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        if not sep:
            continue
        parts = rest.split()
        if not parts:
            continue
        try:
            values[key.strip()] = float(parts[0])
        except ValueError:
            continue

    total = values.get("MemTotal")
    available = values.get("MemAvailable")
    swap_total = values.get("SwapTotal")
    swap_free = values.get("SwapFree")

    used_pct = None
    if total and available is not None and total > 0:
        used_pct = round(100.0 * (1.0 - available / total), 2)
    avail_mb = None if available is None else round(available / 1024.0, 1)
    swap_used_mb = None
    if swap_total is not None and swap_free is not None:
        swap_used_mb = round(max(0.0, swap_total - swap_free) / 1024.0, 1)
    return used_pct, avail_mb, swap_used_mb


def _read_cpu_temp_c() -> float | None:
    """Prefer the ``x86_pkg_temp`` zone, else the first positive zone."""
    try:
        zones = sorted(_THERMAL_ROOT.glob("thermal_zone*"))
    except OSError:
        return None
    first_positive: float | None = None
    for zone in zones:
        raw = _read_float(zone / "temp")
        if raw is None or raw <= 0:
            continue
        kind = (_read_text(zone / "type") or "").strip()
        if kind == "x86_pkg_temp":
            return round(raw / 1000.0, 2)
        if first_positive is None:
            first_positive = raw
    if first_positive is None:
        return None
    return round(first_positive / 1000.0, 2)


def _read_battery() -> tuple[float | None, str | None]:
    base = _POWER_SUPPLY_ROOT / "BAT0"
    pct = _read_float(base / "capacity")
    status = _read_text(base / "status")
    state = None
    if status:
        state = status.strip().lower().replace(" ", "-") or None
    return pct, state


def _read_ac_online() -> int | None:
    online = _read_int(_POWER_SUPPLY_ROOT / "AC" / "online")
    return online if online in (0, 1) else None


def _read_lid_open() -> int | None:
    try:
        states = sorted(_LID_ROOT.glob("*/state"))
    except OSError:
        return None
    for path in states:
        text = _read_text(path)
        if text is None:
            continue
        lowered = text.lower()
        if "closed" in lowered:
            return 0
        if "open" in lowered:
            return 1
    return None


def _run(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _yes_no(value: str | None) -> int | None:
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered == "yes":
        return 1
    if lowered == "no":
        return 0
    return None


def _active_session_id() -> str | None:
    from_env = os.environ.get("XDG_SESSION_ID", "").strip()
    if from_env:
        return from_env
    if shutil.which("loginctl") is None:
        return None
    result = _run(["loginctl", "list-sessions", "--no-legend", "--no-pager"])
    if result is None or result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        fields = line.split()
        if fields:
            return fields[0]
    return None


def _read_logind() -> tuple[int | None, float | None]:
    """Return ``(session_locked, idle_s)`` from logind, best effort."""
    if shutil.which("loginctl") is None:
        return None, None
    session_id = _active_session_id()
    if session_id is None:
        return None, None
    result = _run(
        [
            "loginctl",
            "show-session",
            session_id,
            "--no-pager",
            "-p",
            "LockedHint",
            "-p",
            "IdleHint",
            "-p",
            "IdleSinceHintMonotonic",
        ]
    )
    if result is None or result.returncode != 0:
        return None, None

    props: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key.strip()] = value.strip()

    locked = _yes_no(props.get("LockedHint"))
    idle_s = None
    raw_since = props.get("IdleSinceHintMonotonic")
    if raw_since:
        try:
            since_us = int(raw_since)
        except ValueError:
            since_us = 0
        if since_us > 0:
            elapsed = time.monotonic() - since_us / 1_000_000.0
            idle_s = round(max(0.0, elapsed), 1)
    return locked, idle_s


def _read_disk() -> tuple[float | None, float | None]:
    try:
        usage = shutil.disk_usage("/")
    except OSError:
        return None, None
    if usage.total <= 0:
        return None, None
    used_pct = round(100.0 * usage.used / usage.total, 2)
    free_gb = round(usage.free / (1024.0**3), 2)
    return used_pct, free_gb


def _read_wifi_rssi_dbm() -> float | None:
    text = _read_text(_PROC_WIRELESS)
    if text is None:
        return None
    for line in text.splitlines():
        iface = line.split(":", 1)[0].strip()
        if not iface.startswith("wlp"):
            continue
        # after the iface colon: status, link quality, signal level, noise, ...
        fields = line.replace(":", " ", 1).split()
        if len(fields) < 4:
            continue
        try:
            return round(float(fields[3]), 1)
        except ValueError:
            continue
    return None


def _read_uptime_s() -> int | None:
    text = _read_text(_PROC_UPTIME)
    if text is None:
        return None
    fields = text.split()
    if not fields:
        return None
    try:
        return int(float(fields[0]))
    except ValueError:
        return None


def _read_cgroup_mem_mb() -> float | None:
    for path in (_CGROUP_V2_MEMORY, _CGROUP_V1_MEMORY):
        value = _read_float(path)
        if value is not None and value >= 0:
            return round(value / (1024.0**2), 1)
    return None


def collect_host_sample(
    *, now_ms: int | None = None, state: HostSampleState | None = None
) -> dict[str, Any]:
    """Collect one host sample as a mapping keyed by ``HOST_SAMPLE_COLUMNS``."""
    ts_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)

    counters = _read_cpu_counters()
    cpu_pct = None
    if state is not None and counters is not None:
        cpu_pct = compute_cpu_pct(
            state, cpu_total=counters[0], cpu_idle=counters[1]
        )

    mem_used_pct, mem_avail_mb, swap_used_mb = _read_meminfo()
    battery_pct, battery_state = _read_battery()
    session_locked, idle_s = _read_logind()
    disk_used_pct, disk_free_gb = _read_disk()

    return {
        "ts_ms": ts_ms,
        "cpu_pct": cpu_pct,
        "load1": _read_load1(),
        "mem_used_pct": mem_used_pct,
        "mem_avail_mb": mem_avail_mb,
        "swap_used_mb": swap_used_mb,
        "cpu_temp_c": _read_cpu_temp_c(),
        "battery_pct": battery_pct,
        "battery_state": battery_state,
        "ac_online": _read_ac_online(),
        "lid_open": _read_lid_open(),
        "session_locked": session_locked,
        "idle_s": idle_s,
        "disk_used_pct": disk_used_pct,
        "disk_free_gb": disk_free_gb,
        "wifi_rssi_dbm": _read_wifi_rssi_dbm(),
        "uptime_s": _read_uptime_s(),
        "cgroup_mem_mb": _read_cgroup_mem_mb(),
        "extra_json": "{}",
    }


def write_host_sample(conn: sqlite3.Connection, sample: Mapping[str, Any]) -> None:
    """Insert one host sample using the frozen column order and commit."""
    values: list[Any] = [sample.get(column) for column in HOST_SAMPLE_COLUMNS]
    extra = values[_EXTRA_JSON_INDEX]
    if extra is None:
        values[_EXTRA_JSON_INDEX] = "{}"
    elif not isinstance(extra, str):
        values[_EXTRA_JSON_INDEX] = json.dumps(extra, sort_keys=True)
    placeholders = ", ".join("?" for _ in HOST_SAMPLE_COLUMNS)
    columns = ", ".join(HOST_SAMPLE_COLUMNS)
    conn.execute(
        f"INSERT INTO host_samples ({columns}) VALUES ({placeholders})", values
    )
    conn.commit()


def load_state(path: Path) -> HostSampleState | None:
    """Load the previous CPU counters, returning ``None`` if unusable."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
        return HostSampleState(
            ts_ms=int(data["ts_ms"]),
            cpu_total=int(data["cpu_total"]),
            cpu_idle=int(data["cpu_idle"]),
        )
    except (OSError, ValueError, TypeError, KeyError):
        return None


def save_state(path: Path, state: HostSampleState) -> None:
    """Atomically persist the previous CPU counters."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "ts_ms": int(state.ts_ms),
            "cpu_total": int(state.cpu_total),
            "cpu_idle": int(state.cpu_idle),
        }
    )
    tmp_path = path.with_name(f".{path.name}.tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, path)


def resolve_db_path(explicit: str | Path | None = None) -> Path:
    """Resolve ``host.db`` from an explicit path, env, or the core DB parent."""
    if explicit:
        return Path(explicit).expanduser()
    host_env = os.environ.get("POTAETO_HOST_DB_PATH", "").strip()
    if host_env:
        return Path(host_env).expanduser()
    core_env = os.environ.get("POTAETO_DB_PATH", "").strip()
    core_path = Path(core_env).expanduser() if core_env else DEFAULT_CORE_DB_PATH
    return core_path.parent / "host.db"


def main(argv: list[str] | None = None) -> int:
    """Collect and persist one host sample. Returns a process exit code."""
    parser = argparse.ArgumentParser(
        prog="host-sample",
        description="Write one host sample to host.db.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="host.db path (default: $POTAETO_HOST_DB_PATH or $POTAETO_DB_PATH parent)",
    )
    args = parser.parse_args(argv)

    db_path = resolve_db_path(args.db)
    state_path = db_path.parent / STATE_FILENAME
    try:
        state = load_state(state_path)
        conn = connect_host_db(db_path)
        try:
            ensure_host_schema(conn)
            sample = collect_host_sample(state=state)
            write_host_sample(conn, sample)
        finally:
            conn.close()
        counters = _read_cpu_counters()
        if counters is not None:
            save_state(
                state_path,
                HostSampleState(
                    ts_ms=int(sample["ts_ms"]),
                    cpu_total=counters[0],
                    cpu_idle=counters[1],
                ),
            )
    except Exception as exc:  # noqa: BLE001 - the timer logs and retries
        print(f"host-sample: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
