"""Movement settings and the pinned metrics-pipeline constants.

The thresholds here are the contract for ``pipeline_ver``: changing any of them
is a version bump, because recompute must reproduce the same numbers from the
same raw samples. Values are SI (metres, seconds, m/s) everywhere.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.config import get_settings

#: Version written onto every derived row. Bump when a pinned constant changes.
PIPELINE_VERSION = "1"

#: Centred triangular smoother width, in seconds (21 samples at 1 Hz).
SMOOTH_WINDOW_S = 21

#: Above this implied speed a sample is treated as a GPS jump, never as motion.
MAX_IMPLIED_SPEED_MPS = 12.0
#: A wall-clock gap longer than this starts a new segment and is never bridged.
GAP_S = 30
#: Distance/time pair that also rejects a teleport inside a short window.
MAX_JUMP_M = 100.0
MAX_JUMP_WINDOW_S = 5.0
#: Samples reporting worse horizontal accuracy are excluded from distance.
MAX_ACCURACY_M = 30.0

#: Moving-time hysteresis: stop below 0.5 m/s for 5 s, resume above 1.0 m/s
#: for 3 s.
MOVING_STOP_MPS = 0.5
MOVING_RESUME_MPS = 1.0
MOVING_STOP_S = 5
MOVING_RESUME_S = 3

#: GPS-only elevation hysteresis (there is no barometer in v1).
ELEVATION_HYSTERESIS_M = 10.0

#: Splits are one kilometre, with a final partial lap kept.
SPLIT_DISTANCE_M = 1000.0

#: Classification thresholds.
RUN_SPEED_MPS = 2.5
RUN_CADENCE_SPM = 150.0
RUN_SUSTAIN_S = 60
WALK_SPEED_MPS = 2.0
WALK_CADENCE_SPM = 135.0

#: Automatic outcome rule.
AUTO_DISCARD_S = 300
AUTO_DISCARD_M = 1000.0
AUTO_CANDIDATE_CONFIDENCE = 0.6
AUTO_SUSTAINED_SPEED_MPS = 2_000 / 3_600  # 2 km/h
AUTO_SUSTAINED_S = 60

#: Explicit (tap / manual / import) outcome rule.
TAP_MIN_S = 60

#: Default on-disk layout, relative to the database directory.
MOVEMENT_RAW_DIR = Path("movement") / "raw"
#: Identifier of the self-hosted map style served by the core.
MOVEMENT_TILE_STYLE = "movement"
#: Server-side OSRM-compatible foot router used by the planning proxy.
MOVEMENT_ROUTER_URL = "https://routing.openstreetmap.de/routed-foot"
MOVEMENT_ROUTER_TIMEOUT_S = 8
MOVEMENT_ROUTER_MAX_WAYPOINTS = 25


def _default_raw_dir() -> Path:
    """Resolve the raw-import directory beside the configured database."""
    db_path = get_settings().db_path
    if str(db_path) == ":memory:":
        return (Path.cwd() / MOVEMENT_RAW_DIR).resolve()
    return (Path(db_path).expanduser().parent / MOVEMENT_RAW_DIR).resolve()


@dataclass(frozen=True)
class MovementSettings:
    """Runtime knobs for the movement archive.

    ``raw_dir`` is the only filesystem location the feature writes to; imported
    bytes are content-addressed there and never rewritten.
    """

    raw_dir: Path = MOVEMENT_RAW_DIR
    tile_style: str = MOVEMENT_TILE_STYLE
    timezone: str = ""
    router_url: str = MOVEMENT_ROUTER_URL
    router_timeout_s: float = MOVEMENT_ROUTER_TIMEOUT_S
    router_max_waypoints: int = MOVEMENT_ROUTER_MAX_WAYPOINTS


@lru_cache(maxsize=1)
def movement_settings() -> MovementSettings:
    """Load movement settings from the environment (cached)."""
    raw = os.getenv("POTAETO_MOVEMENT_RAW_DIR", "").strip()
    raw_dir = Path(raw).expanduser().resolve() if raw else _default_raw_dir()
    return MovementSettings(
        raw_dir=raw_dir,
        tile_style=os.getenv("POTAETO_MOVEMENT_TILE_STYLE", MOVEMENT_TILE_STYLE),
        timezone=os.getenv("POTAETO_MOVEMENT_TZ", "").strip(),
        router_url=os.getenv("POTAETO_MOVEMENT_ROUTER_URL", "").strip()
        or MOVEMENT_ROUTER_URL,
        router_timeout_s=float(
            os.getenv("POTAETO_MOVEMENT_ROUTER_TIMEOUT_S", MOVEMENT_ROUTER_TIMEOUT_S)
        ),
        router_max_waypoints=int(
            os.getenv("POTAETO_MOVEMENT_ROUTER_MAX_WAYPOINTS", MOVEMENT_ROUTER_MAX_WAYPOINTS)
        ),
    )


__all__ = [
    "AUTO_CANDIDATE_CONFIDENCE",
    "AUTO_DISCARD_M",
    "AUTO_DISCARD_S",
    "AUTO_SUSTAINED_S",
    "AUTO_SUSTAINED_SPEED_MPS",
    "ELEVATION_HYSTERESIS_M",
    "GAP_S",
    "MAX_ACCURACY_M",
    "MAX_IMPLIED_SPEED_MPS",
    "MAX_JUMP_M",
    "MAX_JUMP_WINDOW_S",
    "MOVEMENT_RAW_DIR",
    "MOVEMENT_ROUTER_MAX_WAYPOINTS",
    "MOVEMENT_ROUTER_TIMEOUT_S",
    "MOVEMENT_ROUTER_URL",
    "MOVEMENT_TILE_STYLE",
    "MOVING_RESUME_MPS",
    "MOVING_RESUME_S",
    "MOVING_STOP_MPS",
    "MOVING_STOP_S",
    "PIPELINE_VERSION",
    "RUN_CADENCE_SPM",
    "RUN_SPEED_MPS",
    "RUN_SUSTAIN_S",
    "SMOOTH_WINDOW_S",
    "SPLIT_DISTANCE_M",
    "TAP_MIN_S",
    "WALK_CADENCE_SPM",
    "WALK_SPEED_MPS",
    "MovementSettings",
    "movement_settings",
]
